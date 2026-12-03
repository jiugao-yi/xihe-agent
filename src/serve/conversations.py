"""The conversation business (ServeApp's ChatMixin): the /stream turn engine
(send/attach/interrupt/steer/approve, the worker→WS drain loop, the
detached-turn grace window) plus the history endpoints (/sessions, /convs/*,
/toolresult). ``_reshape_history`` is the fold the desktop transcript is
built from; Emitter (emitter.py) is the queue the turn worker fills."""

import asyncio
from core.session import message_store, session_store, trace_store
import json
import logging
import queue
import re
import uuid
from pathlib import Path

from aiohttp import web

from serve._common import (
    _DEFAULT_USER,
    _WS_ARGS_LIMIT,
    _WS_REASONING_LIMIT,
    _WS_RESULT_LIMIT,
)
from serve.emitter import Emitter, _DONE

logger = logging.getLogger(__name__)


def _ws_approval_key(cwd) -> str:
    """工作空间会话的审批记忆桶。规范化（正斜杠 + 小写——Windows 盘符大小写
    不敏感）保证同一工作空间永远落同一个桶。"""
    norm = str(cwd).replace("\\", "/").rstrip("/")
    return f"ws:{norm.lower()}"


# @引用的模式：@后跟无空白路径片段（来自桌面 @ 选择器；用户手打也兼容）。
_MENTION_RE = re.compile(r"(?<![\w@])@([\w./\\\-]+)")


def _mention_metadata(text: str, cwd: str) -> list:
    """把消息里的 `@rel/path` 引用翻译成附件形元数据（mention: true，
    不做视觉描述）。落库走 attachments 通道：content 保持用户原文，
    提示块由 agent 的 _attachment_hint 在 API 边界注入——重发/重新生成
    重新展开，不会像"前置进 text"那样块套块（0054 的教训）。"""
    out: list = []
    seen: set = set()

    def _sub(m: "re.Match[str]") -> str:
        rel = m.group(1).replace("\\", "/")
        if rel in seen:
            return m.group(0)
        seen.add(rel)
        out.append({
            "name": rel.rsplit("/", 1)[-1],
            "path": str(Path(cwd) / rel),
            "mention": True,
        })
        return m.group(0)

    _MENTION_RE.sub(_sub, text)
    return out


def _reshape_history(rows: list, marks: dict = None) -> list:
    """Fold a raw OpenAI message stream into per-bubble chat history.

    The model-facing stream interleaves assistant tool-call frames and tool
    result frames (role='tool') between the user's message and the assistant's
    final text. The desktop shows ONE assistant bubble per turn (the final
    text) with tool calls collapsed under it. This fold:

      * emits one {role:'user'} bubble per real user message;
      * aggregates each turn's assistant text into one {role:'assistant'}
        bubble, counting tool calls and remembering the first assistant row id
        as a stable anchor for lazy trace fetch (set for every assistant turn,
        not just tool-bearing ones, so reasoning-only turns are fetchable);
      * drops role='system' and role='tool' rows (the latter are tool results,
        folded into the bubble's tool count, not shown as their own bubbles).

    Each item: {role, content, id, tools, has_reasoning, usage} where ``id`` is
    a serve row id (assistant: the turn's anchor row; user: its own row — the
    desktop's resend addresses truncation by it), ``tools`` is the number of tool
    calls in that turn, ``has_reasoning`` flags whether any assistant row
    carried persisted reasoning (so the desktop shows a 思考 badge before
    lazy-load), and ``usage`` carries the turn's token usage (set on the turn's
    final assistant row; last-wins during the fold) for cost badges.

    ``incomplete`` marks a turn that never closed with a final plain-text
    assistant row — interrupted mid-loop, or the process died mid-turn (a
    killed serve folds its tool calls into an ordinary-looking bubble; without
    the flag the desktop can't tell a finished reply from a severed one).

    ``marks`` ({session_id: reason}) labels reset boundaries: when the round
    tag (row session_id) changes mid-stream, the first folded item of the new
    round carries ``round_start: True`` + ``reset_reason`` — the client draws
    a divider there.
    """
    out: list = []
    cur = None  # in-flight assistant turn: {content, tools, anchor, has_reasoning, usage, settled}
    marks = marks or {}
    prev_sid = None
    pending = None  # stashed (round_start, reason) awaiting the next emitted item

    def flush():
        nonlocal cur
        if cur is not None:
            item = {
                "role": "assistant",
                "content": cur["content"],
                "id": cur["anchor"],
                "tools": cur["tools"],
                "has_reasoning": cur["has_reasoning"],
            }
            if cur.get("turn_id"):
                item["turn_id"] = cur["turn_id"]
            if cur.get("ts"):
                item["ts"] = cur["ts"]
            if cur.get("usage"):
                item["usage"] = cur["usage"]
            if not cur.get("settled"):
                item["incomplete"] = True
            rr = cur.get("round_reason")
            if rr is not None:
                item["round_start"] = True
                if rr:
                    item["reset_reason"] = rr
            out.append(item)
            cur = None

    for m in rows:
        sid = m.get("session_id")
        if sid is not None:
            if prev_sid is not None and sid != prev_sid:
                pending = marks.get(sid, "")  # "" = boundary with no recorded reason
            prev_sid = sid
        role = m.get("role")
        if role == "tool":
            # Tool result — belongs to the current assistant turn; folded in,
            # never emitted as its own bubble.
            if cur is None:
                cur = {"content": "", "tools": 0, "anchor": None, "has_reasoning": False}
                if pending is not None:
                    cur["round_reason"] = pending
                    pending = None
            continue
        if role == "user":
            # Agent-internal nudges (empty-response recovery) ride the history
            # as user rows the model must see, but must not render as chat
            # bubbles — after a reload they'd read as the user's own words
            # closing the turn.
            if (m.get("content") or "").startswith("[系统提示]"):
                continue
            # A real user message starts a new turn: close any in-flight
            # assistant bubble, then emit the user bubble.
            flush()
            item = {"role": "user", "content": m.get("content") or "",
                    "id": m.get("id"), "tools": 0,
                    **({"ts": m["created_at"]} if m.get("created_at") else {}),
                    **({"attachments": m["attachments"]} if m.get("attachments") else {})}
            if pending is not None:
                item["round_start"] = True
                if pending:
                    item["reset_reason"] = pending
                pending = None
            out.append(item)
            continue
        if role == "assistant":
            tool_calls = m.get("tool_calls") or []
            content = m.get("content")
            if not tool_calls and not content:
                continue  # bare keepalive / protocol noise
            if cur is not None and cur.get("settled") and not tool_calls:
                # Previous turn already closed with a final reply; a new
                # no-tool-calls assistant row is a SEPARATE turn (cron push /
                # server-injected message) — flush before folding it in, or
                # every cron result merges into one giant bubble.
                flush()
            if cur is None:
                # Anchor on the first assistant row of the turn so even
                # reasoning-only turns (no tools) can lazy-load their trace.
                cur = {"content": "", "tools": 0, "anchor": m.get("id"),
                       "has_reasoning": False, "settled": False,
                       "ts": m.get("created_at"),
                       "turn_id": m.get("turn_id")}
                if pending is not None:
                    cur["round_reason"] = pending
                    pending = None
            if tool_calls:
                cur["tools"] += len(tool_calls)
            else:
                # A no-tool-calls row is the loop's natural end (the reply) —
                # UNLESS it carries the interrupt marker (agent.py persists
                # partial text with it on mid-generation Stop): the turn is
                # incomplete and the desktop must show 未完成 + 继续.
                if isinstance(content, str) and "[被中断" in content:
                    pass  # keep settled=False
                else:
                    cur["settled"] = True
                if not cur.get("ts") and m.get("created_at"):
                    cur["ts"] = m["created_at"]
            if m.get("reasoning"):
                cur["has_reasoning"] = True
            if isinstance(content, str) and content:
                # Strip the interrupt marker from display (the model still
                # sees it in history; the desktop just shows the clean text).
                clean = content.replace("\n\n[被中断，以上为部分输出]", "")
                cur["content"] += clean
            if m.get("usage"):
                cur["usage"] = m["usage"]
            continue
        # Unknown role: flush + pass through minimally.
        flush()
        out.append({"role": role, "content": m.get("content") or "",
                    "id": None, "tools": 0})
    flush()
    return out


class _NotifyQueue(queue.Queue):
    """queue.Queue + 放入回调：worker 线程 put 后经 call_soon_threadsafe 唤醒
    asyncio 侧排空循环（事件驱动，替代 20ms 忙等轮询）。回调在 worker 线程
    执行——只做 set，不做任何 await。"""

    def __init__(self, notify):
        super().__init__()
        self._notify = notify

    def put(self, item, block=True, timeout=None):
        super().put(item, block=block, timeout=timeout)
        self._notify()

    def put_nowait(self, item):
        super().put_nowait(item)
        self._notify()


class ChatMixin:
    """Mixin into ServeApp — state lives in ServeApp.__init__ (server.py)."""

    # 上传根目录：按对话隔离，serve 不会清理（用户自己删，或整个 conv 删除
    # 时随之留在磁盘）。文件名带时间戳防覆盖。
    _UPLOAD_ROOT = None  # resolved lazily — AGENT_HOME import is cheap but explicit

    def _upload_dir(self, session_key: str) -> Path:
        from core.config import AGENT_HOME
        # Directory name = the key's tail segment: full keys embed colons,
        # which are illegal in Windows paths.
        tail = session_key.rsplit(":", 1)[-1] if ":" in session_key else session_key
        d = Path(AGENT_HOME) / "uploads" / tail
        d.mkdir(parents=True, exist_ok=True)
        return d

    async def upload_attachment(self, request):
        """POST /convs/{conv_id}/upload (multipart) → {"path", "name", "size"}.

        桌面上传附件的唯一入口：文件落 AGENT_HOME/uploads/<conv_id>/，返回
        服务器端绝对路径 + 原始文件名，随 send 帧的 attachments 字段回传。
        大小上限 _MAX_UPLOAD_MB；扩展名不限（安全边界在工具层——读取走
        read_file 的既有规则）。
        """
        conv_id = request.match_info["conv"]
        _MAX_UPLOAD_MB = 50
        reader = await request.multipart()
        field = await reader.next()
        if field is None or field.name != "file":
            return web.json_response(
                {"error": "expected a multipart field named 'file'"}, status=400)
        # 客户端 filename 可能带 URL 编码的分隔符（aiohttp 传 ../ 为
        # ..%2F..%2F），先解码再取 basename，双重防路径穿越。
        import urllib.parse as _up
        name = _up.unquote(field.filename or "attachment")
        name = str(Path(name).name) or "attachment"
        data = bytearray()
        while True:
            chunk = await field.read_chunk(1 << 16)
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > _MAX_UPLOAD_MB << 20:
                return web.json_response(
                    {"error": f"file exceeds {_MAX_UPLOAD_MB}MB limit"}, status=413)
        import time as _time
        dest = self._upload_dir(conv_id) / \
            f"{_time.strftime('%Y%m%d_%H%M%S')}_{name}"
        dest.write_bytes(bytes(data))
        logger.info("serve upload: conv=%s name=%s size=%d", conv_id, name, len(data))
        return web.json_response(
            {"path": str(dest), "name": name, "size": len(data)})

    def _normalize_attachments(self, attachments: list) -> list | None:
        """附件元数据整理（不做视觉预描述——统一交 agent 自行判断是否调
        用视觉/OCR：图片与文本一视同仁，hint 只陈述路径事实）。返回持久化
        用的 attachments 数组；无附件返回 None。消息文本不在此拼接：content
        保持用户原文，提示块由 agent 在 API 边界注入（_attachment_hint）。"""
        out = []
        for a in attachments:
            p = str(a.get("path"))
            item = {"name": str(a.get("name") or Path(p).name),
                    "path": p, "size": a.get("size")}
            if a.get("mention"):
                item["mention"] = True
            out.append(item)
        return out or None

    def _turn_lock(self, conv_id: str) -> asyncio.Lock:
        """conv_id → asyncio.Lock: serializes overlapping turns on one
        conversation (prevents history corruption / interleaved replies).
        Event-loop thread only — dict mutation needs no extra lock; the
        asyncio.Lock guards the await span.

        Cross-endpoint convergence: a bridge chat and a desktop conv bound
        to the same conversation share ONE lock — the key is the lock, the
        conv_id is an alias. `send` resolves the conversation's session_key
        and locks by it, so turns from any endpoint queue behind each other.
        Event-loop thread only."""
        lock = self._turn_locks.get(conv_id)
        if lock is None:
            lock = asyncio.Lock()
            self._turn_locks[conv_id] = lock
        return lock

    def _conv_turn_lock(self, session_key: str) -> asyncio.Lock:
        """Lock for a conversation, keyed by session_key — the ONE
        conversation identity every endpoint converges on. Turns from any
        endpoint (desktop conv, bound bridge chat) queue behind each other."""
        return self._turn_lock("key:" + session_key)

    # A detached turn (its socket died) gets this long for the client to
    # reconnect + `attach` before it's interrupted; the desktop retries every
    # 3s, so a healthy reconnect lands well inside the window. heartbeat=60
    # also widens aiohttp's pong deadline to 30s — a busy machine can stall
    # the browser process longer than the old 15s window without the socket
    # being torn down at all.
    _GRACE_SECONDS = 60

    async def stream(self, request):
        ws = web.WebSocketResponse(heartbeat=self._GRACE_SECONDS)
        await ws.prepare(request)
        await self._safe_send(ws, {
            "type": "hello", "version": self.version, "mode": "serve",
            "model": self.config.get("model"),
            "capabilities": self.capabilities(),
        })
        self._live_sockets.add(ws)
        started_convs = set()
        try:
            async for msg in ws:
                if msg.type == web.WSMsgType.TEXT:
                    try:
                        cmd = json.loads(msg.data)
                    except json.JSONDecodeError:
                        await self._safe_send(ws, {"type": "error", "code": "invalid_json",
                                                   "message": "invalid json"})
                        continue
                    ctype = cmd.get("type")
                    if ctype == "attach":
                        if await self._handle_attach(ws, cmd):
                            started_convs.add(str(cmd.get("conv") or ""))
                    elif ctype == "unsubscribe":
                        # 绑定变更（/unbind）：摘除该 socket 在此会话的订阅，
                        # 旧会话的 turn 不再推给这个端点
                        key = str(cmd.get("session_key") or "")
                        subs = self._subscribers.get(key)
                        if subs is not None:
                            subs.discard(ws)
                            if not subs:
                                self._subscribers.pop(key, None)
                elif msg.type == web.WSMsgType.ERROR:
                    logger.warning("serve ws error: %s", ws.exception())
        finally:
            # Client gone: DON'T kill its turns outright. A pong-timeout /
            # transient dropout is far more common than a deliberate close,
            # and the desktop reconnects within seconds — the turn keeps
            # running (results persist to the session) and the drain loop
            # resumes streaming if the client re-attaches. Only interrupt
            # turns nobody re-attached to within the grace window.
            self._drop_subscriber(ws)
            self._live_sockets.discard(ws)
            # Turns nobody is watching any more get the grace interrupt:
            # the judgment is "no subscriber for the conversation", not
            # "the primary socket died" — another endpoint still viewing
            # keeps the turn alive.
            for conv_id in started_convs:
                self._schedule_grace(conv_id)
        return ws

    async def _handle_attach(self, ws, cmd) -> bool:
        """Reconnected client adopts a detached turn's event stream (see
        _GRACE_SECONDS). Returns True when the socket was registered as the
        conv's stream target (caller tracks it for disconnect cleanup).

        ``subscribe``: additional session_keys this connection wants event
        fan-out for (multi-endpoint viewing — other windows, CLI client, the
        platform bridge). Subscribers are pure viewers; control frames still
        route by conv_id.

        Acks with ``attached{running}`` either way: ``running=false`` tells
        the client any local pending bubble is for a turn that already
        settled — no complete is coming, so it should refetch instead of
        waiting on a dead bubble."""
        conv_id = str(cmd.get("conv") or "")
        # attach carries the key when the client knows it (bridge traffic),
        # else derive from the conv (desktop)
        key = str(cmd.get("session_key") or "")
        running = self._tc.has_active(key)
        adopted = bool((key or conv_id) and running)
        # Reattach = subscribe: the conversation's events fan out to this
        # socket again (same routing as every other endpoint watching it).
        # The default target is the SESSION KEY (fanout routes by key); a
        # conv-only attach (legacy desktop frames) also subscribes the conv
        # alias — send-side turn_start may still address it pre-migration.
        default_sub = key or conv_id
        for sub in (cmd.get("subscribe") or ([default_sub] if default_sub else [])):
            sub = str(sub)
            if sub:
                self._subscribers.setdefault(sub, set()).add(ws)
        # Replay the events the caller hasn't seen (A-only delivery: attach
        # mid-turn/reconnect resumes from last_seq instead of refetching the
        # transcript — the user row, thinking and partial reply all arrive as
        # replayed events, in order).
        last_seq = int(cmd.get("last_seq") or 0)
        replayed = 0
        if key:
            for ev in self._replay_since(key, last_seq):
                await self._safe_send(ws, ev)
                replayed += 1
        if conv_id or key:
            await self._safe_send(ws, {"type": "attached", "conv": conv_id,
                                       "session_key": key,
                                       "running": adopted,
                                       "seq": self._event_seqs.get(key, 0)})
        if replayed:
            logger.info("serve: replayed %d events to reattach (key=%s, after seq=%d)",
                        replayed, key, last_seq)
        return adopted

    async def _fanout(self, session_key: str, item) -> None:
        """Push a turn event to this session_key's subscribers (the sending
        client, other windows / CLI client / the platform bridge, re-attached
        clients). A dead subscriber is dropped from the set, not fussed over.

        Every event carries a per-conversation seq and lands in the replay
        ring — an endpoint that attaches mid-turn (or reconnects) asks for
        everything past its last seen seq and gets the missed events
        replayed instead of querying the transcript."""
        seq = self._next_seq(session_key)
        item["seq"] = seq
        self._replay_add(session_key, seq, item)
        subs = self._subscribers.get(session_key)
        if not subs:
            logger.info("TRACE fanout: %s to %s — NO subscribers",
                        item.get("type"), session_key)
            return
        logger.info("TRACE fanout: %s to %s — %d subscriber(s)",
                    item.get("type"), session_key, len(subs))
        for sock in list(subs):
            if sock.closed:
                subs.discard(sock)
                if not subs:
                    self._subscribers.pop(session_key, None)
                continue
            await self._safe_send(sock, item)

    # ---- event replay ring (A-only: missed events replay, no refetch) ----

    def _next_seq(self, session_key: str) -> int:
        with self._seq_lock:
            n = self._event_seqs.get(session_key, 0) + 1
            self._event_seqs[session_key] = n
            return n

    def _replay_add(self, session_key: str, seq: int, item: dict) -> None:
        with self._seq_lock:
            ring = self._event_rings.setdefault(session_key, [])
            ring.append((seq, dict(item)))
            if len(ring) > 400:  # bounded: the live window, not history
                del ring[:len(ring) - 400]
            # settled conversations' rings die on a timer (grace-aligned);
            # 全量扫描惰性化——事件高频时（每 delta 一次 add）不做每次全扫
            import time as _t
            self._ring_touch[session_key] = _t.monotonic()
            if len(self._ring_touch) > 32:
                stale = [k for k, t in self._ring_touch.items()
                         if _t.monotonic() - t > 600]
                for k in stale:
                    self._event_rings.pop(k, None)
                    self._event_seqs.pop(k, None)
                    self._ring_touch.pop(k, None)

    def _replay_since(self, session_key: str, last_seq: int) -> list:
        """Replay missed events. Events AFTER the last complete (an ACTIVE
        turn in flight) are NOT marked replay — the client renders them like
        live events (its TurnFeed starts from the replayed turn_start).
        Settled turns' events carry replay=true — consuming endpoints that
        render live turns only (bridge) skip them; transcript-rendering
        endpoints (desktop) still apply them."""
        with self._seq_lock:
            ring = self._event_rings.get(session_key) or []
            out = [dict(ev) for seq, ev in ring if seq > last_seq]
        last_complete = -1
        for ev in out:
            if ev.get("type") in ("complete", "error"):
                last_complete = ev.get("seq", last_complete)
        for ev in out:
            if ev.get("seq", 0) <= last_complete:
                ev["replay"] = True
        return out

    def _drop_subscriber(self, ws) -> None:
        """Remove a closed connection from every key it subscribed to."""
        for key in list(self._subscribers):
            self._subscribers[key].discard(ws)
            if not self._subscribers[key]:
                self._subscribers.pop(key, None)

    async def _handle_send(self, ws, cmd):
        conv_id = str(cmd.get("conv") or "")
        text = cmd.get("text") or ""
        # 附件（桌面 /upload 先落盘，这里整理 path/size 元数据）；@ 引用稍后
        # 并入同一通道。content 恒为用户原文——面向模型的路径提示块由 agent
        # 在 API 边界注入（_attachment_hint），图片与文本统一由 agent 按需
        # 决定读取方式。
        attachments = [a for a in (cmd.get("attachments") or [])
                       if isinstance(a, dict) and a.get("path")]
        if not str(text).strip() and not attachments:
            await self._safe_send(ws, {"type": "error", "code": "empty_text", "message": "empty text"})
            return
        # 附件元数据（纯内存整理，无 LLM——视觉统一交 agent 按需判断）。
        att_meta = None
        if attachments:
            att_meta = self._normalize_attachments(attachments)

        # Protocol-strict: every send carries a session_key (all endpoints
        # create conversations via POST /convs first — the server is the sole
        # key issuer). A keyless send is a protocol violation → explicit
        # error, never a silent derivation.
        frame_key = str(cmd.get("session_key") or "")
        if not frame_key:
            await self._safe_send(ws, {
                "type": "error", "code": "missing_session_key",
                "message": "send requires session_key (create the "
                           "conversation via POST /convs first)"})
            return
        source = None    # key-direct: the endpoint resolved the conversation
        session_key = frame_key
        turn_id = uuid.uuid4().hex

        async with self._conv_turn_lock(session_key):
            # Turn actually running now (not queued) — feeds list_sessions'
            # running flag. Cleared in the finally below.
            self._running_convs.add(session_key)
            # Event routing is ATTACH-driven only (the CQRS contract): this
            # control link receives turn ERRORS directly (below), never the
            # event stream. The sending endpoint attaches its stream link
            # right before the send — but attach and send travel DIFFERENT
            # connections, so the attach can land here first. Wait briefly
            # for the subscription before fanning turn_start, or the whole
            # turn's events stream into the void (same wait the bridge's
            # first-message path has).
            if not self._subscribers.get(session_key):
                for _ in range(30):  # ≤3s
                    if self._subscribers.get(session_key):
                        break
                    await asyncio.sleep(0.1)
                else:
                    logger.warning(
                        "serve: send for %s with no stream subscriber after "
                        "3s — events persist, nothing streams", session_key)
            start_item = {
                "type": "turn_start", "turn_id": turn_id,
                "session_key": session_key,
                # The triggering user message + the initiating endpoint —
                # endpoints OTHER than the sender render the message from
                # this (the sender showed it locally); cross-endpoint
                # viewing stays coherent. [:1000] 是传输硬顶（触发消息预览），
                # 全文以转写本为准——见 CLAUDE.md 截断契约。
                "text": str(text or "")[:1000],
                "attachments": att_meta or None,
                "origin": str(cmd.get("origin") or ""),
                "auto_reset": session_store.pending_auto_reset_key(session_key),
            }
            await self._fanout(session_key, start_item)
            # `auto_reset` predicts (same policy check get_or_create_session
            # runs moments later) that this send crosses a reset boundary —
            # the client flags its optimistically-appended user bubble with a
            # round divider right away instead of waiting for a refetch.

            # The turn's cwd resolves from the conversation's WORKSPACE
            # BINDING (sessions.workspace_id → workspaces.workdir) — the
            # binding is server truth, so every endpoint (desktop, CLI,
            # bridge resuming the same conversation) lands in the same
            # workspace. A cwd on the frame is a legacy/desktop fallback for
            # conversations not yet bound. Unbound → agent.cwd=None → tools
            # fall back to the process cwd (unchanged behaviour).
            cwd = self._conv_workspace_dir(session_key) or cmd.get("cwd")
            if cwd and not Path(str(cwd)).is_dir():
                logger.warning("serve: ignoring non-existent cwd %r", cwd)
                cwd = None
            # @-file references (desktop's @ picker): `@rel/path` tokens ride
            # the ATTACHMENT pipeline as path-only metadata — the hint block
            # is API-boundary-injected, so the persisted user row stays the
            # literal input (re-sends/regenerates re-expand cleanly, no
            # block-stacking; the 0054 lesson re-applied). The model decides
            # how to consume each (read_file / vision / OCR).
            if cwd:
                mentions = _mention_metadata(str(text), str(cwd))
                if mentions:
                    attachments = (attachments or []) + mentions
                    att_meta = self._normalize_attachments(attachments)
            # Plan mode (desktop toggle): read-only planning turn; a user
            # approval on the plan's clarify card auto-launches the execution
            # turn.
            plan_requested = bool(cmd.get("plan"))
            # 绑定工作空间的对话（带 cwd）把审批记忆换到工作空间桶：同空间
            # 所有对话共享"批准且不再询问"；未绑定的维持按对话。
            approval_key = _ws_approval_key(cwd) if cwd else None
            # Agent construction can raise (e.g. openai>=2 refuses
            # OpenAI(api_key="") at __init__) — that must reach the client as
            # an error event, not die inside the fire-and-forget turn task
            # and leave the desktop waiting on turn_start forever.
            from core.agent.agent import TurnCallbacks
            from core.agent.turn_runner import AgentTurnParams, AgentTurnRunner
            loop = asyncio.get_running_loop()
            drained = asyncio.Event()
            q = _NotifyQueue(lambda: loop.call_soon_threadsafe(drained.set))
            emitter = Emitter(q, turn_id, conv_id, session_key)
            try:
                params = AgentTurnParams(
                    session_key=session_key,
                    text=str(text), cwd=cwd,
                    attachments=att_meta,
                    plan=plan_requested,
                    regenerate=bool(cmd.get("regenerate")),
                    approval_key=approval_key,
                    turn_id=turn_id)
                runner = AgentTurnRunner(
                    self.ctx, params,
                    TurnCallbacks(
                        stream_delta=emitter.on_delta,
                        tool_call_start=emitter.on_tool_start,
                        tool_result=emitter.on_tool_result,
                        approval_request=emitter.on_approval_request,
                        approval_result=emitter.on_approval_result,
                        clarify_request=emitter.on_clarify_request,
                        clarify_result=emitter.on_clarify_result,
                        turn_complete=emitter.on_turn_trace,
                        span_event=emitter.on_span_event,
                    ))
                agent = runner.agent
            except Exception as e:
                logger.exception("serve: agent creation failed (conv=%s)", conv_id)
                msg = ("api_key 未配置：请在桌面「设置」页填写模型连接并保存，然后点击「重启 xihe」"
                       if not self.config.get("api_key")
                       else f"创建 agent 失败：{e}")
                await self._safe_send(ws, {"type": "error", "turn_id": turn_id, "session_key": session_key, "message": msg,
                                           "code": ("api_key_missing"
                                                    if not self.config.get("api_key")
                                                    else "agent_create_failed")})
                # The lock's finally (turn cleanup) is below this early return —
                # drop the running flag HERE or this conv badges as running
                # until the process restarts.
                self._running_convs.discard(session_key)
                return
            self._tc.register_active_agent(session_key, agent)

            def _worker():
                try:
                    result = runner.run()
                    return result.text, result.exit_reason, result.usage, result.error
                except Exception as e:
                    logger.exception("serve turn failed (conv=%s)", conv_id)
                    return None, None, {}, str(e)
                finally:
                    emitter.finish()
            fut = loop.run_in_executor(None, _worker)
            try:
                # Drain emitter → WS while the worker runs — 事件驱动（worker
                # put 经 call_soon_threadsafe 唤醒，无轮询）。The target socket
                # is re-resolved per item: `attach` from a reconnected client
                # swaps it mid-turn, and a dead socket only DETACHES — events
                # are dropped but the turn keeps running (it persists to the
                # session) and dies at the grace deadline if nobody
                # re-attaches. Keep draining even while detached so the
                # worker's queue can never back up.
                done_draining = False
                while not done_draining:
                    await drained.wait()
                    drained.clear()
                    while True:
                        try:
                            item = q.get_nowait()
                        except queue.Empty:
                            break
                        if item is _DONE:
                            done_draining = True
                            break
                        await self._fanout(session_key, item)
                # Flush anything enqueued between the last get_nowait and _DONE
                # (ordering: _DONE is the worker's final action, so once the
                # worker is done all real events are already queued).
                while True:
                    try:
                        item = q.get_nowait()
                    except queue.Empty:
                        break
                    if item is _DONE:
                        continue
                    await self._fanout(session_key, item)

                final, exit_reason, usage, err = await fut
                if err:
                    terminal = {"type": "error", "turn_id": turn_id, "session_key": session_key, "message": err,
                                "code": "turn_failed"}
                else:
                    # Tag interrupted turns so the desktop can render a stop
                    # indicator, and api failures (chat() returns "API error:
                    # …" instead of raising) so they render as errors, not
                    # normal replies.
                    terminal = {"type": "complete", "turn_id": turn_id, "session_key": session_key, "text": final or ""}
                    if exit_reason in ("interrupted", "api_error", "api_timeout"):
                        terminal["reason"] = exit_reason
                    if usage:
                        terminal["usage"] = usage
                # Nobody subscribed (the bridge dropped mid-turn and no other
                # endpoint watched): park the terminal for the bridge's
                # reconnect — the platform user is owed the answer. Desktop
                # viewers instead refetch the transcript on reattach.
                if not self._subscribers.get(session_key):
                    self._bridge_backlog_add(session_key, terminal)
                await self._fanout(session_key, terminal)
            finally:
                self._running_convs.discard(session_key)
                # Steers that landed during final generation (after the last
                # iteration boundary) were never read. The agent is fresh per
                # turn so they can't leak into the next turn — drop + log so a
                # "my steer did nothing" report stays diagnosable. (The gateway
                # instead re-queues, because a messaging steer is a real user
                # message that must be answered; a desktop redirect arriving
                # too late is just moot.)
                _leftover = agent._drain_steer()
                if _leftover:
                    logger.info("conv=%s: dropped %d late steer(s)", conv_id, len(_leftover))
                self._tc.unregister_active_agent(session_key, agent)
                # The turn's sending client leaves the subscriber group (it
                # registered in turn_start); other endpoints keep watching.
                subs = self._subscribers.get(session_key)
                if subs is not None:
                    subs.discard(ws)
                    if not subs:
                        self._subscribers.pop(session_key, None)
                self._schedule_grace(conv_id)

    def _schedule_grace(self, conv_id: str) -> None:
        """Arm the grace timer for a possibly-unwatched conv. The check at
        fire time is "any subscriber for this conv's session still connected"
        — another endpoint watching the conversation keeps the turn alive."""
        asyncio.get_running_loop().call_later(
            self._GRACE_SECONDS, self._grace_interrupt, conv_id)

    def _grace_interrupt(self, conv_id: str) -> None:
        # Fires on the event loop. Skip convs someone still watches — the
        # turn must run to completion for its viewers.
        session_key = str(conv_id)
        subs = self._subscribers.get(session_key)
        if not subs or all(ws.closed for ws in subs):
            logger.info("serve: conv=%s not watched within %ss; interrupting",
                        conv_id, self._GRACE_SECONDS)
            self._interrupt_key(session_key)

    def _interrupt_key(self, session_key: str):
        if not session_key:
            return
        agent = self._tc.active_agent(session_key)
        if agent:
            try:
                agent.interrupt()
            except Exception:
                logger.warning("interrupt failed for session=%s", session_key)

    def _approve(self, cmd: dict) -> None:
        """Resolve the active turn's pending approval (card buttons).
        always=True pairs with approval ("本会话不再询问")."""
        session_key = str(cmd.get("session_key") or "")
        if not session_key:
            return
        approval_id, approved = cmd.get("id"), bool(cmd.get("approved"))
        always = bool(cmd.get("always"))
        agent = self._tc.active_agent(session_key)
        if agent:
            try:
                if not agent.resolve_approval(str(approval_id) if approval_id else None,
                                              approved, always=always):
                    logger.info("approve for %s matched no pending approval "
                                "(id=%s)", session_key, approval_id)
            except Exception:
                logger.warning("approve failed for %s", session_key, exc_info=True)

    def _clarify(self, cmd: dict) -> None:
        """Resolve the active turn's pending clarify (card option click /
        free-text submit)."""
        session_key = str(cmd.get("session_key") or "")
        if not session_key:
            return
        question_id, answer = cmd.get("id"), str(cmd.get("answer") or "")
        agent = self._tc.active_agent(session_key)
        if agent:
            try:
                if not agent.resolve_clarification(
                        str(question_id) if question_id else None, answer):
                    logger.info("clarify for %s matched no pending question "
                                "(id=%s)", session_key, question_id)
            except Exception:
                logger.warning("clarify failed for %s", session_key, exc_info=True)

    def _conv_workspace_dir(self, session_key: str) -> "str | None":
        """The workspace directory bound to a conversation (server truth:
        sessions.workspace_id → workspaces.workdir). None = unbound."""
        entry = session_store.get_entry(session_key)
        if entry is None or not entry.workspace_id:
            return None
        from core.session import workspace_store
        ws = workspace_store.get_workspace(entry.workspace_id)
        return str(ws["workdir"]) if ws else None

    async def _safe_send(self, ws, obj) -> bool:
        """Send a JSON frame. Returns False if the client is gone, so the caller
        can stop streaming instead of pushing to a dead socket."""
        try:
            if ws.closed:
                return False
            await ws.send_json(obj)
            return True
        except Exception as e:
            logger.debug("serve ws send failed: %s", e)
            return False

    async def create_conv(self, request):
        """POST /convs — the ONE conversation-creation entry.

        The server is the sole issuer of session_keys: every endpoint
        (desktop / CLI / bridge) creates conversations through this call and
        receives the key; no client constructs or derives keys anymore.
        Optional body: {title} (else a placeholder until the first turn's
        auto-title), {workspace_id} (initial workspace binding), {cwd}
        (the bound workspace's dir, threaded into turns as agent cwd).
        """
        try:
            body = await request.json()
        except Exception:
            body = {}
        title = str((body or {}).get("title") or "").strip()[:120] or None
        cwd = (body or {}).get("cwd")
        workspace_id = (body or {}).get("workspace_id")

        def work():
            conv = uuid.uuid4().hex
            # The key keeps the canonical agent:main:{ns}:dm:{conv} shape —
            # every consumer parses it (list_sessions' namespace filter, CLI
            # /resume's segment split, the desktop's endpointOfKey); a bare
            # uuid would be invisible to all of them.
            session_key = f"agent:main:serve:dm:{conv}"
            session_id = session_store.get_or_create_session_by_key(session_key)
            if title:
                session_store.set_session_title(session_id, title)
            if workspace_id:
                session_store.set_session_workspace(session_key,
                                                    str(workspace_id))
            return {"session_key": session_key, "title": title,
                    "session_id": session_id}

        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(None, work)
        result["cwd"] = cwd
        return web.json_response(result, status=201)

    async def list_sessions(self, request):
        # One hub, one history: the list carries EVERY endpoint's
        # conversations (the key's namespace segment tells them apart).
        # ?workspace=<id> scopes to that workspace's conversations.
        workspace_id = (request.query.get("workspace") or "").strip() or None
        loop = asyncio.get_running_loop()
        rows = await loop.run_in_executor(
            None, lambda: session_store.list_sessions(
                limit=100, workspace_id=workspace_id))
        return web.json_response({"sessions": [
            {
                # conv_id = the session_key itself: the desktop routes rows
                # by this id and keeps its own local uuid separately; the
                # conversation identity IS the key (no tail-segment parsing).
                "session_key": r.get("session_key"),
                "title": r.get("title"),
                "updated_at": r.get("updated_at"),
                "msg_count": r.get("msg_count", 0),
                "workspace_id": r.get("workspace_id"),
                "running": r.get("session_key") in self._running_convs,
            }
            for r in rows
        ]})

    # ---- workspaces (user-maintained conversation grouping) ---------------

    async def list_workspaces(self, request):
        from core.session import workspace_store
        loop = asyncio.get_running_loop()
        rows = await loop.run_in_executor(
            None, workspace_store.list_workspaces)
        return web.json_response({"workspaces": rows})

    async def put_workspace(self, request):
        """PUT /workspaces/{id} — upsert by id (the desktop issues ids and
        re-announces its registry; serve mirrors — workspaces are user data,
        serve is their durable home)."""
        from core.session import workspace_store
        try:
            body = await request.json()
        except Exception:
            body = {}
        wid = str(request.match_info["wid"])
        name = str((body or {}).get("name") or "").strip()[:120]
        workdir = str((body or {}).get("workdir") or "").strip()
        if not name or not workdir:
            return web.json_response(
                {"ok": False, "error": "name and workdir are required"},
                status=400)
        loop = asyncio.get_running_loop()
        row = await loop.run_in_executor(
            None, lambda: workspace_store.upsert_workspace(wid, name, workdir))
        return web.json_response({"ok": True, "workspace": row})

    async def delete_workspace(self, request):
        from core.session import workspace_store
        wid = str(request.match_info["wid"])
        loop = asyncio.get_running_loop()
        removed = await loop.run_in_executor(
            None, lambda: workspace_store.delete_workspace(wid))
        return web.json_response({"ok": bool(removed)})

    async def set_conv_workspace(self, request):
        """POST /convs/{key}/workspace {workspace_id | null} — the user
        re-binds a conversation (or clears the binding)."""
        session_key = str(request.match_info["conv"])
        try:
            body = await request.json()
        except Exception:
            body = {}
        workspace_id = (body or {}).get("workspace_id")
        if workspace_id is not None:
            workspace_id = str(workspace_id).strip() or None

        def work():
            entry = session_store.get_entry(session_key)
            if entry is None:
                return None
            session_store.set_session_workspace(session_key, workspace_id)
            return True

        loop = asyncio.get_running_loop()
        ok = await loop.run_in_executor(None, work)
        if ok is None:
            return web.json_response({"ok": False, "reason": "no session"},
                                     status=404)
        return web.json_response({"ok": True, "workspace_id": workspace_id})

    async def get_messages(self, request):
        conv_id = request.match_info["conv"]

        def work():
            session_key = str(conv_id)
            # Cross-round transcript: the conversation view keeps pre-reset
            # history; the agent's own context still loads the current round
            # only (load_messages on the live session_id).
            rows = message_store.load_transcript_bubbles(session_key)
            marks = session_store.reset_marks(session_key)
            # Compaction records per round: the desktop renders a "compacted,
            # expand for originals" card at each boundary (raw rows are always
            # present in this response — the record just marks where the model
            # sees a summary).
            compactions: list[dict] = []
            entry = session_store.get_entry(session_key)
            sids = {r.get("session_id") for r in rows}
            if entry:
                sids.add(entry.session_id)
            for sid in sids:
                if not sid:
                    continue
                for c in message_store.compactions_for_session(sid):
                    compactions.append({
                        "session_id": sid,
                        "head_end_id": c["head_end_id"],
                        "tail_start_id": c["tail_start_id"],
                        "summary": c["summary"],
                        "created_at": c["created_at"],
                    })
            # A reset whose new round has no messages yet: flag it so the
            # client draws a trailing divider right after the reset, instead
            # of the divider only appearing with the next message. Only when
            # a reset MARK actually exists for the current round — an empty
            # message list otherwise (a brand-new conversation) is NOT a
            # pending reset.
            pending_reset = None
            if entry and entry.session_id in marks \
                    and all(r.get("session_id") != entry.session_id for r in rows):
                pending_reset = marks.get(entry.session_id, "")
            # Compact per-turn timing summary (the kind='turn' rows): lets the
            # desktop show a timing card on every recorded turn — including
            # tool-less ones, whose trace panel never mounts to trigger the
            # lazy load. Full spans/attribution lazy-load from
            # /timing/{turn_id} on card expand.
            timings = {t["turn_id"]: t
                       for t in trace_store.list_turn_traces(session_key, limit=500)}
            messages = _reshape_history(rows, marks)
            for it in messages:
                t = timings.get(it.get("turn_id")) if it.get("turn_id") else None
                if t:
                    it["timing"] = {"total_ms": t["total_ms"], "status": t["status"]}
            return {"conv": conv_id,
                    "messages": messages,
                    "pending_reset": pending_reset,
                    "compactions": compactions}

        # SQLite reads + the fold run off-loop: a long transcript must not stall
        # WS streaming (all turns share one event loop).
        loop = asyncio.get_running_loop()
        return web.json_response(await loop.run_in_executor(None, work))

    async def get_trace(self, request):
        """Lazy-fetch one turn's tool-call trace by its anchor row id (uuid).

        The desktop renders assistant bubbles collapsed; expanding one calls
        this with that turn's anchor id (the first tool-bearing assistant row,
        attached to the bubble by ``_reshape_history``) to pull the tool calls
        without paying for them on every history load.
        """
        conv_id = request.match_info["conv"]
        anchor_id = (request.match_info.get("msg_id") or "").strip()
        if not anchor_id:
            return web.json_response({"trace": []})

        def work():
            session_key = str(conv_id)
            entry = session_store.get_entry(session_key)
            if not entry:
                return {"trace": []}
            rows = message_store.load_transcript(session_key)
            start = None
            for i, m in enumerate(rows):
                if m.get("id") == anchor_id:
                    start = i
                    break
            trace: list = []
            if start is not None:
                # Walk the turn (anchor → next user message) in row order, emitting
                # reasoning (thought) and tool-call items interleaved as they
                # occurred during the turn. Tool results (role='tool') are paired
                # back to their call by tool_call_id in a second pass. A turn may
                # span several assistant/tool round-trips.
                results_by_id: dict[str, dict] = {}
                ordered: list = []  # ("thought", text) | ("tool", tcid, name, args)
                for m in rows[start:]:
                    role = m.get("role")
                    if role == "user":
                        break
                    if role == "tool":
                        tcid = m.get("tool_call_id")
                        if tcid:
                            results_by_id[tcid] = m
                    elif role == "assistant":
                        reasoning = m.get("reasoning")
                        if reasoning:
                            text = reasoning
                            if len(text) > _WS_REASONING_LIMIT:
                                text = text[:_WS_REASONING_LIMIT]
                            ordered.append(("thought", text))
                        for tc in (m.get("tool_calls") or []):
                            fn = tc.get("function") or {}
                            # tool_goal 在 args 里是给模型回看的历史——展示时剥掉，
                            # 意图由行上的 tool_goal 字段单独呈现，不重复
                            try:
                                a = json.loads(fn.get("arguments") or "{}")
                                if isinstance(a, dict):
                                    a.pop("tool_goal", None)
                                arg_str = json.dumps(a, ensure_ascii=False)
                            except (ValueError, TypeError):
                                arg_str = fn.get("arguments", "") or ""
                            ordered.append(("tool", tc.get("id"), fn.get("name", "tool"),
                                            arg_str))
                def _child_events(session_key: str, label: str) -> list:
                    """Drill into a subagent's session: its reasoning + tool
                    calls as trace events tagged by=<label>, so a REFRESHED
                    conversation renders the same grouped subagent view the
                    live stream showed. Nested delegation drills one level
                    only (its children's rows appear as plain tool events)."""
                    try:
                        crows = message_store.load_transcript(session_key)
                    except Exception:
                        return []
                    out: list = []
                    for cm in crows:
                        role = cm.get("role")
                        if role == "assistant":
                            r = cm.get("reasoning")
                            if r:
                                text = r[:_WS_REASONING_LIMIT]
                                out.append({"kind": "thought", "text": text,
                                            "by": label})
                            for ctc in (cm.get("tool_calls") or []):
                                fn = (ctc.get("function") or {})
                                try:
                                    a = json.loads(fn.get("arguments") or "{}")
                                    if isinstance(a, dict):
                                        a.pop("tool_goal", None)
                                    arg_str = json.dumps(a, ensure_ascii=False)
                                except (ValueError, TypeError):
                                    arg_str = fn.get("arguments", "") or ""
                                out.append({
                                    "kind": "tool",
                                    "id": ctc.get("id"),
                                    "name": fn.get("name", "tool"),
                                    "args": arg_str[:_WS_ARGS_LIMIT],
                                    "status": "done", "by": label,
                                    **({"tool_goal": cm["tool_goal"]} if cm.get("tool_goal") else {}),
                                })
                        elif role == "tool":
                            # Pair a result to the last tool event by id.
                            tcid = cm.get("tool_call_id")
                            for ev in reversed(out):
                                if ev.get("kind") == "tool" and ev.get("id") == tcid:
                                    result = cm.get("content")
                                    if isinstance(result, str):
                                        ev["result"] = result[:_WS_RESULT_LIMIT]
                                        ev["truncated"] = len(result) > _WS_RESULT_LIMIT
                                    break
                    return out

                for item in ordered:
                    if item[0] == "thought":
                        trace.append({"kind": "thought", "text": item[1]})
                        continue
                    child_pending: list = []
                    _, tcid, name, args = item
                    te = {"kind": "tool", "name": name, "args": args, "status": "done"}
                    row = results_by_id.get(tcid)
                    if row is not None:
                        # 审批决议在 message_meta（持久化时从 result JSON 剥离）——
                        # 给桌面渲染审批徽章；content 保持纯工具输出。tool_goal 直接
                        # 在工具行上（messages.tool_goal，模型声明的调用意图）。
                        if row.get("tool_goal"):
                            te["tool_goal"] = row["tool_goal"]
                        rec = row.get("approval")
                        if isinstance(rec, dict):
                            te["approval"] = rec
                        result = row.get("content")
                        if isinstance(result, str):
                            truncated = len(result) > _WS_RESULT_LIMIT
                            te["result"] = result[:_WS_RESULT_LIMIT] if truncated else result
                            te["truncated"] = truncated
                            # Subagent drill-down: the tool row's meta.children
                            # holds [{session_key,label}] pointers (written at
                            # persist time from the dispatch sink — never inside
                            # the result JSON the model sees). Children's events
                            # follow the tool row at ITS position in the main
                            # round (the delegation point), ordered by task
                            # sequence: the label carries the dispatch order
                            # (subagent-1/2/3), while the sink appends on
                            # completion — sort restores intent over racing.
                            def _task_seq(p: dict) -> tuple:
                                tail = str(p.get("label") or "").rsplit("-", 1)[-1]
                                return (0, int(tail)) if tail.isdigit() else (1, 0)
                            for ptr in sorted(
                                    (p for p in row.get("children") or []
                                     if isinstance(p, dict) and p.get("session_key")),
                                    key=_task_seq):
                                child_pending.extend(
                                    _child_events(ptr["session_key"],
                                                  ptr.get("label") or ""))
                    trace.append(te)
                    if child_pending:
                        trace.extend(child_pending)
            return {"trace": trace}

        loop = asyncio.get_running_loop()
        return web.json_response(await loop.run_in_executor(None, work))

    async def toolresult_full(self, request):
        """Full content of a spilled tool result. Only paths inside the
        tool_result_storage side-store dir are honored — the path arrives
        from a client, so an escape attempt is rejected, not read."""
        from core.support.tool_result_storage import _STORAGE_DIR
        raw = request.query.get("path", "")

        def work():
            p = Path(raw).resolve()
            root = Path(_STORAGE_DIR).resolve()
            if root not in p.parents:
                return None
            return p.read_text(encoding="utf-8", errors="replace")

        loop = asyncio.get_running_loop()
        try:
            content = await loop.run_in_executor(None, work)
        except OSError:
            return web.json_response({"ok": False, "reason": "read-failed"})
        if content is None:
            return web.json_response({"ok": False, "reason": "path-rejected"})
        return web.json_response({"ok": True, "content": content, "chars": len(content)})

    async def toolargs_full(self, request):
        """Full args of a LIVE tool call, by the id its tool_call event
        carried. Serves the in-memory ring (bounded) — history turns get
        full args via the trace endpoint straight from sessions.db."""
        from serve.emitter import get_tool_args
        raw = request.query.get("id", "")
        try:
            entry = get_tool_args(int(raw))
        except (TypeError, ValueError):
            entry = None
        if entry is None:
            return web.json_response(
                {"ok": False, "reason": "unknown-or-evicted"}, status=404)
        return web.json_response({"ok": True, **entry})

    async def reset_session(self, request):
        conv_id = request.match_info["conv"]

        # DB writes run off-loop: SQLite busy_timeout can stall a caller up
        # to 5s, which must not freeze /health and WS streaming.
        def work():
            session_key = str(conv_id)
            new_id = session_store.reset_session(session_key)
            return {"session_key": session_key, "new_id": new_id}

        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(None, work)
        if result["new_id"]:
            # Broadcast so every subscribed endpoint draws the round divider
            # live (cross-endpoint resets are otherwise invisible until a
            # refetch).
            await self._fanout(result["session_key"], {
                "type": "session_reset", "session_key": result["session_key"],
                "origin": str(request.query.get("origin") or "")})
        return web.json_response({"session_key": result["session_key"],
                                  "reset": bool(result["new_id"])})

    async def delete_session(self, request):
        conv_id = request.match_info["conv"]

        def work():
            session_key = str(conv_id)
            deleted = session_store.delete_session(session_key)
            return {"session_key": session_key,
                    "deleted": bool(deleted)}

        loop = asyncio.get_running_loop()
        return web.json_response(await loop.run_in_executor(None, work))

    async def truncate_conv(self, request):
        """Roll a conversation back: delete the given user row and everything
        after it (desktop 重新发送/重新生成). If the target is in a previous
        round (after reset), switches to that round and cleans up newer rounds.
        Refused while a turn is running on that conversation — truncating under
        a live turn corrupts its history rewrite."""
        conv_id = request.match_info["conv"]
        try:
            body = await request.json()
        except Exception:
            body = {}
        from_id = str((body or {}).get("from_msg_id") or "").strip()
        if not from_id:
            return web.json_response({"ok": False, "reason": "from_msg_id required"},
                                     status=400)
        if self._turn_lock(conv_id).locked():
            return web.json_response({"ok": False, "reason": "turn in progress"},
                                     status=409)

        def work():
            session_key = str(conv_id)
            # switch_session_for_rollback handles cross-round truncation
            return session_store.switch_session_for_rollback(session_key, from_id)

        # The turn lock spans the executor hop: without it a send could start a
        # turn mid-truncate (the old sync version was atomic only by running on
        # the loop). Returns 0 for: unknown session OR known session but
        # from_id not found. Both cases surface as 404 "message not found".
        loop = asyncio.get_running_loop()
        async with self._turn_lock(conv_id):
            deleted = await loop.run_in_executor(None, work)
        if deleted == 0:
            return web.json_response({"ok": False, "reason": "message not found"},
                                     status=404)
        return web.json_response({"ok": True, "deleted": deleted})

    async def set_title(self, request):
        """Rename a conversation's session title.

        A serve session is created lazily on first send, so renaming one that
        has no session yet (entry is None) returns ok:false so the client keeps
        its local placeholder instead of pretending success.
        """
        conv_id = request.match_info["conv"]
        try:
            body = await request.json()
        except Exception:
            body = {}
        title = str((body or {}).get("title") or "").strip()
        if not title:
            return web.json_response({"ok": False, "reason": "empty title"}, status=400)
        title = title[:120]

        def work():
            session_key = str(conv_id)
            entry = session_store.get_entry(session_key)
            if not entry:
                return None
            session_store.set_session_title(entry.session_id, title)
            return {"title": title, "ok": True}

        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(None, work)
        if result is None:
            return web.json_response({"ok": False, "reason": "no session"}, status=404)
        return web.json_response(result)


def add_routes(router, app):
    """The conversation business's routes. ``app`` is the ServeApp instance —
    every handler here is a ChatMixin method on it."""
    router.add_get("/stream", app.stream)
    router.add_get("/sessions", app.list_sessions)
    router.add_post("/convs", app.create_conv)
    router.add_get("/convs/{conv}/messages", app.get_messages)
    router.add_get("/convs/{conv}/trace/{msg_id}", app.get_trace)
    router.add_post("/convs/{conv}/reset", app.reset_session)
    router.add_post("/convs/{conv}/truncate", app.truncate_conv)
    router.add_post("/convs/{conv}/title", app.set_title)
    router.add_post("/convs/{conv}/upload", app.upload_attachment)
    router.add_post("/convs/{conv}/workspace", app.set_conv_workspace)
    router.add_delete("/convs/{conv}", app.delete_session)
    router.add_get("/toolresult", app.toolresult_full)
    router.add_get("/toolargs", app.toolargs_full)
    router.add_get("/workspaces", app.list_workspaces)
    router.add_put("/workspaces/{wid}", app.put_workspace)
    router.add_delete("/workspaces/{wid}", app.delete_workspace)
