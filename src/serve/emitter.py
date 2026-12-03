"""Emitter — the thread-safe bridge from the agent's sync worker-thread
callbacks to the WebSocket event queue (drained by turns.py)."""

import logging
import queue
import re
import threading
import time
from collections import OrderedDict

from serve._common import _WS_ARGS_LIMIT, _WS_RESULT_LIMIT

logger = logging.getLogger("serve.emitter")

# Sentinel pushed onto the emitter queue when the worker thread finishes.
_DONE = object()

# Live full-args ring: tool_call events carry a 500-char slice + an id; the
# full copy waits here for GET /toolargs (the desktop fetches on expand).
# Bounded — a turn's tool calls are transient, history turns read the trace
# endpoint instead (full args straight from sessions.db).
_ARGS_RING_CAP = 400
_args_ring: "OrderedDict[int, dict]" = OrderedDict()
_args_ring_lock = threading.Lock()
_args_ring_seq = 0


def put_tool_args(name: str, full_args: str) -> int:
    """Ring the full args; returns the id the tool_call event carries."""
    global _args_ring_seq
    with _args_ring_lock:
        _args_ring_seq += 1
        i = _args_ring_seq
        _args_ring[i] = {"id": i, "name": name, "args": full_args}
        while len(_args_ring) > _ARGS_RING_CAP:
            _args_ring.popitem(last=False)
    return i


def get_tool_args(i: int) -> "dict | None":
    with _args_ring_lock:
        return _args_ring.get(int(i))

_DELTA_INTERVAL_S = 0.2   # max coalescing latency added to a streamed delta
_DELTA_CHARS = 160        # flush a buffer early once it grows past this

# 规范化连续换行：超过2个换行压缩为1个（避免模型输出多余空行污染显示）
_NEWLINE_RE = re.compile(r'\n{3,}')


def _normalize_newlines(text: str) -> str:
    """压缩连续换行：3个及以上换行压缩为1个。"""
    return _NEWLINE_RE.sub('\n', text)


class Emitter:
    """Thread-safe bridge: the agent's sync worker-thread callbacks → WebSocket.

    The agent fires ``stream_delta_callback`` / ``tool_call_*`` synchronously
    from a worker thread (see ``gateway.turn_feed``). We push JSON events
    onto a stdlib ``queue.Queue``; the asyncio WS handler drains it. This keeps
    the hot path lock-free (``queue.Queue`` is thread-safe) and the event loop
    responsive.

    Deltas are COALESCED: one WS frame per model chunk floods the client (and
    used to re-render the desktop transcript per chunk — the long-turn freeze),
    so consecutive same-(type,by) chunks buffer and flush as ONE frame at most
    every ``_DELTA_INTERVAL_S`` / at ``_DELTA_CHARS``. Every non-delta event
    flushes first, so ordering against tool calls holds; a small flusher thread
    bounds latency through quiet stretches (no event to trigger the next flush).
    """

    def __init__(self, q: "queue.Queue", turn_id: str, conv_id: str, session_key: str):
        self._q = q
        self._turn_id = turn_id
        self._conv_id = conv_id
        self._session_key = session_key
        self._lock = threading.Lock()
        # (event_type, by) → buffered chunks; guarded by _lock
        self._pending: dict = {}
        self._last_flush = 0.0
        self._flusher = None
        # model tool_call_id → args-ring id: lets the tool_result frame echo
        # the tool_call frame's id for exact client-side pairing. Per-turn
        # Emitter, so the map dies with the turn (no unbounded growth).
        self._call_ring: dict[str, int] = {}
        # Live span events buffered for the same flush cadence as deltas —
        # one span_frames frame per tick instead of one frame per event.
        self._span_buffer: list = []

    def on_delta(self, text, **kw) -> None:
        # ``text is None`` is the agent's segment-boundary sentinel (fired before
        # tool dispatch, agent.py) — flush what's buffered so the phase change
        # reads promptly, then drop (the following ``tool_call`` carries it).
        if text is None:
            with self._lock:
                self._flush_locked()
            return
        # 规范化连续换行：3个及以上换行压缩为1个
        original_text = text
        text = _normalize_newlines(text)
        kind = kw.get("kind", "content")
        by = kw.get("by")
        etype = "thought_delta" if kind == "reasoning" else "text_delta"
        # DEBUG: 追踪多余换行符的来源（归一化之前检查，否则永远看不到原始文本）
        if etype == "text_delta" and re.search(r'\n{2,}', original_text):
            logger.debug(
                "[newline-debug] conv=%s text_delta with consecutive newlines (BEFORE normalize): "
                "prefix=%r len=%d",
                self._conv_id, original_text[:500], len(original_text))
        with self._lock:
            chunks = self._pending.setdefault((etype, by), [])
            chunks.append(text)
            buffered = sum(len(c) for c in chunks)
            if (buffered >= _DELTA_CHARS
                    or time.monotonic() - self._last_flush >= _DELTA_INTERVAL_S):
                self._flush_locked()
            elif self._flusher is None or not self._flusher.is_alive():
                self._flusher = threading.Thread(
                    target=self._flush_loop, daemon=True,
                    name=f"ws-delta-flush-{self._turn_id[:8]}")
                self._flusher.start()

    def _flush_loop(self) -> None:
        while True:
            time.sleep(0.05)
            with self._lock:
                if not self._pending and not self._span_buffer:
                    return
                if time.monotonic() - self._last_flush >= _DELTA_INTERVAL_S:
                    self._flush_locked()

    def _flush_locked(self) -> None:
        """Emit + clear all buffered deltas and span frames. Caller holds ``_lock``."""
        for (etype, by), chunks in self._pending.items():
            text = "".join(chunks)
            if not text:
                continue
            # DEBUG: 记录 flush 出去的文本（归一化后）
            if etype == "text_delta" and text:
                logger.debug(
                    "[newline-debug] conv=%s flush text_delta: len=%d chunks=%d prefix=%r",
                    self._conv_id, len(text), len(chunks), text[:200])
            event = {"type": etype, "session_key": self._session_key, "text": text}
            if by:
                event["by"] = by
            event["turn_id"] = self._turn_id
            self._q.put(event)
        self._pending.clear()
        if self._span_buffer:
            frames = [self._build_span_frame(ev) for ev in self._span_buffer]
            self._span_buffer.clear()
            self._q.put({"type": "span_frames", "session_key": self._session_key,
                         "turn_id": self._turn_id, "frames": frames})
        self._last_flush = time.monotonic()

    @staticmethod
    def _build_span_frame(ev: dict) -> dict:
        frame = {"phase": ev["phase"], "seq": ev["seq"]}
        if ev["phase"] == "start":
            frame.update({"parent_seq": ev.get("parent_seq"), "kind": ev["kind"],
                          "name": ev.get("name"), "started_at": ev.get("started_at")})
            if ev.get("tool_goal"):
                frame["tool_goal"] = ev["tool_goal"]
        else:
            frame["duration_ms"] = ev.get("duration_ms")
        if ev.get("by"):
            frame["by"] = ev["by"]
        return frame

    def _emit(self, event: dict) -> None:
        with self._lock:
            # Non-delta event: flush buffered deltas first so the order the
            # client reconstructs stays true.
            self._flush_locked()
            event.setdefault("turn_id", self._turn_id)
            self._q.put(event)

    def on_tool_start(self, name: str, args: str, by: str = None,
                      tool_call_id: str = None, tool_goal: str = None) -> None:
        # `args` arrives FULL from the agent — slice for the wire, ring the
        # full copy for GET /toolargs (desktop fetches on expand). The ring
        # id rides both the tool_call and its tool_result frame so the desktop
        # pairs them exactly — parallel same-name tools don't cross-match.
        i = put_tool_args(name, args)
        if tool_call_id:
            self._call_ring[tool_call_id] = i
        event = {"type": "tool_call", "session_key": self._session_key,
                 "name": name, "args": args[:_WS_ARGS_LIMIT], "id": i}
        if tool_goal:
            event["tool_goal"] = tool_goal
        if by:
            event["by"] = by
        self._emit(event)

    def on_tool_result(self, name: str, result: str, elapsed: float,
                       by: str = None, tool_call_id: str = None,
                       tool_goal: str = None) -> None:
        # Carries the tool's actual output (truncated), not the input summary.
        # `id` echoes the tool_call frame's ring id — the desktop pairs on it
        # exactly (parallel same-name tools don't cross-match). tool_goal rides the
        # tool_call frame only; this param exists for gateway consumers.
        text = result if isinstance(result, str) else str(result)
        if len(text) > _WS_RESULT_LIMIT:
            text = text[:_WS_RESULT_LIMIT]
            truncated = True
        else:
            truncated = False
        event = {"type": "tool_result", "session_key": self._session_key,
                 "name": name, "result": text,
                 "elapsed": round(float(elapsed), 3), "truncated": truncated}
        ring_id = self._call_ring.pop(tool_call_id, None) if tool_call_id else None
        if ring_id is not None:
            event["id"] = ring_id
        if by:
            event["by"] = by
        self._emit(event)

    def on_approval_request(self, info: dict) -> None:
        event = {"type": "approval_request", "session_key": self._session_key,
                 "id": info.get("id"), "name": info.get("tool"),
                 "summary": info.get("summary")}
        # Raw args (pre-truncated by the caller) — desktop approval cards
        # render a change preview from them; absent for older cores.
        if info.get("args"):
            event["args"] = info["args"]
        # 并发同规则聚组：id 是组 id，members 带全量成员（solo 恒 1 条）。
        # 第二个成员加入时同组 id 整卡重推，消费端按 id 幂等 upsert。
        if info.get("members"):
            event["members"] = info["members"]
        self._emit(event)

    def on_approval_result(self, info: dict, approved: bool, reason: str) -> None:
        # The desktop optimistically settles the card on its own button click;
        # this event covers every other resolution path (timeout / interrupt /
        # the other client's reply). group=组 id（聚组时同组多成员各发一条，
        # 文本通道按 group 去重提示）。
        event = {"type": "approval_resolved", "session_key": self._session_key,
                 "id": info.get("id"), "approved": bool(approved),
                 "reason": reason}
        if info.get("group"):
            event["group"] = info["group"]
        self._emit(event)

    def on_clarify_request(self, info: dict) -> None:
        self._emit({"type": "clarify_request", "session_key": self._session_key,
                    "id": info.get("id"), "question": info.get("question"),
                    "options": info.get("options") or []})

    def on_clarify_result(self, info: dict) -> None:
        # {id, status, answer} — the desktop settles its card; status
        # "answered" carries the user's answer text.
        self._emit({"type": "clarify_resolved", "session_key": self._session_key,
                    "id": info.get("id"), "status": info.get("status"),
                    "answer": info.get("answer")})

    def on_turn_trace(self, record: dict) -> None:
        # Compact live timing event; the full span tree loads lazily via
        # GET /convs/{conv_id}/timing/{turn_id} (same pattern as tool trace).
        self._emit({"type": "turn_trace", "session_key": self._session_key,
                    "turn_id": record.get("turn_id"),
                    "total_ms": record.get("total_ms"),
                    "status": record.get("status"),
                    "attribution": record.get("attribution")})

    def on_span_event(self, ev: dict) -> None:
        # Live span events — buffered and flushed on the delta cadence (one
        # span_frames frame per tick). Attached subagent subtrees skip the
        # wire (they land post-hoc at child finish).
        if ev.get("attach"):
            return
        with self._lock:
            self._span_buffer.append(ev)
            if len(self._span_buffer) >= 8:
                self._flush_locked()
            elif self._flusher is None or not self._flusher.is_alive():
                self._flusher = threading.Thread(
                    target=self._flush_loop, daemon=True,
                    name=f"ws-span-flush-{self._turn_id[:8]}")
                self._flusher.start()

    def finish(self) -> None:
        with self._lock:
            self._flush_locked()
        self._q.put(_DONE)
