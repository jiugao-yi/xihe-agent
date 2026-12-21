"""The conversation business (ServeApp's ChatMixin): the history/CRUD
endpoints — /sessions, /convs create/read/reset/truncate/title, workspaces,
/toolresult, and the trace folds. ``_reshape_history`` is the fold the
desktop transcript is built from. The turn lifecycle (send pipeline, fanout,
WS endpoints, bridge, commands) lives in turn_engine.py, which imports this
module's module-level helpers (_mention_metadata, _ws_approval_key,
_SendFrame, _NotifyQueue, emitter_callbacks)."""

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
    _WS_ARGS_LIMIT,
    _WS_REASONING_LIMIT,
    _WS_RESULT_LIMIT,
)
from serve.emitter import Emitter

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
                "msg_id": cur["anchor"],
                "tools": cur["tools"],
                "has_reasoning": cur["has_reasoning"],
            }
            if cur.get("turn_id"):
                item["turn_id"] = cur["turn_id"]
            if cur.get("ts"):
                item["ts"] = cur["ts"]
            if cur.get("usage"):
                item["usage"] = cur["usage"]
            if cur.get("attachments"):
                item["attachments"] = cur["attachments"]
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
            # never emitted as its own bubble. Its meta.deliveries (send_image/
            # send_file landing records — handler-injected, rewrite-stripped)
            # are the render-side media the bubble must show.
            if cur is None:
                cur = {"content": "", "tools": 0, "anchor": None, "has_reasoning": False}
                if pending is not None:
                    cur["round_reason"] = pending
                    pending = None
            if m.get("deliveries"):
                merged = cur.get("attachments") or []
                # name = path tail — the desktop bubble renders the filename
                # (same shape as the live assistant_push payload).
                recs = [dict(rec,
                             name=(rec.get("path") or "").replace("\\", "/").split("/")[-1],
                             desc=rec.get("caption") or None)
                        for rec in m["deliveries"]]
                for r in recs:
                    r.pop("caption", None)
                cur["attachments"] = merged + recs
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
                    "msg_id": m.get("id"), "tools": 0,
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
                    "msg_id": None, "tools": 0})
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


def emitter_callbacks(emitter: "Emitter"):
    """The Emitter→TurnCallbacks wiring, in one place: the field-by-field
    correspondence between agent.py's TurnCallbacks contract and Emitter's
    on_* methods is visible here and nowhere else."""
    from core.agent.agent import TurnCallbacks
    return TurnCallbacks(
        stream_delta=emitter.on_delta,
        tool_call_start=emitter.on_tool_start,
        tool_result=emitter.on_tool_result,
        approval_request=emitter.on_approval_request,
        approval_result=emitter.on_approval_result,
        clarify_request=emitter.on_clarify_request,
        clarify_result=emitter.on_clarify_result,
        turn_complete=emitter.on_turn_trace,
        span_event=emitter.on_span_event,
    )


class _SendFrame:
    """A validated `send` control frame — what _handle_send runs a turn with.

    Built by _send_parse_frame; the protocol checks have already passed
    (non-empty text/attachments, session_key present — the server is the
    sole key issuer)."""

    def __init__(self, ws, conv_id, session_key, text, attachments, origin,
                 plan, regenerate):
        self.ws = ws
        self.conv_id = conv_id
        self.session_key = session_key
        self.text = str(text)
        self.attachments = attachments
        self.origin = origin
        self.plan = plan
        self.regenerate = regenerate
        self.turn_id = uuid.uuid4().hex


class ChatMixin:
    """Mixin into ServeApp — state lives in ServeApp.__init__ (server.py)."""


    async def create_conv(self, request):
        """POST /convs — the ONE conversation-creation entry.

        The server is the sole issuer of session_keys: every endpoint
        (desktop / CLI / bridge) creates conversations through this call and
        receives the key; no client constructs or derives keys anymore.
        Optional body: {title} (else a placeholder until the first turn's
        auto-title), {workspace_id} (initial workspace binding — the ONLY
        way to give a conversation a cwd; unbound turns resolve relative
        paths against AGENT_HOME/default_workspace).
        """
        try:
            body = await request.json()
        except Exception:
            body = {}
        title = str((body or {}).get("title") or "").strip()[:120] or None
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
            # updated_at rides the response: the client's sidebar sorts by
            # it and MUST use the server's format (local-time, no Z) — a
            # client-minted UTC ISO string sorts BELOW every server row.
            entry = session_store.get_entry(session_key)
            return {"session_key": session_key, "title": title,
                    "session_id": session_id,
                    "updated_at": entry.updated_at if entry else None}

        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(None, work)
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
        re-binds a conversation (or clears the binding). The session row is
        created if missing (endpoints bind BEFORE the first send — the row
        otherwise only materializes when the first message lands)."""
        session_key = str(request.match_info["conv"])
        try:
            body = await request.json()
        except Exception:
            body = {}
        workspace_id = (body or {}).get("workspace_id")
        if workspace_id is not None:
            workspace_id = str(workspace_id).strip() or None

        def work():
            # Bind creates the row (endpoints bind before the first send —
            # the row otherwise only materializes when a message lands);
            # unbind of a missing conversation stays a 404, no phantom row.
            if workspace_id:
                session_store.get_or_create_session_by_key(session_key)
            elif session_store.get_entry(session_key) is None:
                return None
            session_store.set_session_workspace(session_key, workspace_id)
            return True

        loop = asyncio.get_running_loop()
        ok = await loop.run_in_executor(None, work)
        if not ok:
            return web.json_response({"ok": False, "reason": "no session"},
                                     status=404)
        return web.json_response({"ok": True, "workspace_id": workspace_id})

    async def get_conv_workspace(self, request):
        """GET /convs/{key}/workspace — this conversation's binding (single
        row; /sessions list is capped, not a lookup path). 404 = no such
        conversation (caller treats as unbound-but-unknown)."""
        session_key = str(request.match_info["conv"])

        def work():
            entry = session_store.get_entry(session_key)
            if entry is None:
                return None
            return {"workspace_id": entry.workspace_id or None}

        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(None, work)
        if result is None:
            return web.json_response({"ok": False, "reason": "no session"},
                                     status=404)
        return web.json_response({"ok": True, **result})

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
        """DELETE /convs/{conv} — held under the conversation's turn lock for
        the whole delete (deleting under a live turn corrupts its history
        rewrite, same rule as truncate; HOLDING beats a check-then-act guard —
        the check alone leaves a dispatch-between-check-and-delete window)."""
        conv_id = request.match_info["conv"]

        def work():
            session_key = str(conv_id)
            deleted = session_store.delete_session(session_key)
            return {"session_key": session_key,
                    "deleted": bool(deleted)}

        loop = asyncio.get_running_loop()
        # 409 first (cheap), then the hold spans the executor hop
        if self._conv_turn_lock(conv_id).locked():
            return web.json_response({"ok": False, "reason": "turn in progress"},
                                     status=409)
        async with self._conv_turn_lock(conv_id):
            return web.json_response(
                await loop.run_in_executor(None, work))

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
        # conv_id here IS the session_key (every client addresses conversations
        # key-direct) — same lock family as _handle_send, or the 409 guard and
        # the hold below guard a DIFFERENT lock than the turn actually takes.
        if self._conv_turn_lock(conv_id).locked():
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
        async with self._conv_turn_lock(conv_id):
            deleted = await loop.run_in_executor(None, work)
        if deleted == 0:
            return web.json_response({"ok": False, "reason": "message not found"},
                                     status=404)
        return web.json_response({"ok": True, "deleted": deleted})

    async def delete_turn(self, request):
        """POST /convs/{conv}/deleteturn — remove ONE turn (the user row
        `user_msg_id`, its assistant/tool rows, up to the next real user row):
        the user+agent exchange is the minimal delete unit. Unlike truncate,
        later turns survive. Same turn-lock rule as truncate/delete."""
        conv_id = request.match_info["conv"]
        try:
            body = await request.json()
        except Exception:
            body = {}
        user_msg_id = str((body or {}).get("user_msg_id") or "").strip()
        if not user_msg_id:
            return web.json_response({"ok": False, "reason": "user_msg_id required"},
                                      status=400)
        if self._conv_turn_lock(conv_id).locked():
            return web.json_response({"ok": False, "reason": "turn in progress"},
                                     status=409)

        def work():
            from core.session.message_store import delete_turn_span
            return delete_turn_span(str(conv_id), user_msg_id)

        loop = asyncio.get_running_loop()
        async with self._conv_turn_lock(conv_id):
            deleted = await loop.run_in_executor(None, work)
        if deleted == 0:
            return web.json_response({"ok": False, "reason": "message not found"},
                                     status=404)
        return web.json_response({"ok": True, "deleted": deleted})

    async def regenerate_title(self, request):
        """Regenerate a conversation's title from its first exchange via the
        auxiliary LLM. Unlike auto-title (first turn only), this works on any
        conversation that has at least one user message. Fallback: the first
        line of the opening message when the LLM yields nothing usable."""
        from core.agent.title_generator import generate_title
        conv_id = request.match_info["conv"]

        def work():
            entry = session_store.get_entry(str(conv_id))
            if not entry:
                return None
            msgs = message_store.load_messages(entry.session_id)
            first_user = next((m["content"] for m in msgs
                               if m.get("role") == "user"
                               and (m.get("content") or "").strip()), "")
            if not first_user:
                return {"error": "no user message"}
            first_assistant = next((m["content"] for m in msgs
                                    if m.get("role") == "assistant"
                                    and (m.get("content") or "").strip()), "")
            title = generate_title(first_user, first_assistant, self.ctx.aux)
            if not title:
                title = first_user.strip().split("\n", 1)[0][:30]
            if not title:
                return {"error": "no user message"}
            session_store.set_session_title(entry.session_id, title[:120])
            return {"title": title[:120], "ok": True}

        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(None, work)
        if result is None:
            return web.json_response({"ok": False, "reason": "no session"},
                                     status=404)
        if "error" in result:
            return web.json_response({"ok": False,
                                      "reason": result["error"]}, status=400)
        return web.json_response(result)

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
    router.add_get("/sessions", app.list_sessions)
    router.add_post("/convs", app.create_conv)
    router.add_get("/convs/{conv}/messages", app.get_messages)
    router.add_get("/convs/{conv}/workspace", app.get_conv_workspace)
    router.add_get("/convs/{conv}/trace/{msg_id}", app.get_trace)
    router.add_post("/convs/{conv}/reset", app.reset_session)
    router.add_post("/convs/{conv}/truncate", app.truncate_conv)
    router.add_post("/convs/{conv}/deleteturn", app.delete_turn)
    router.add_post("/convs/{conv}/title", app.set_title)
    router.add_post("/convs/{conv}/title/regenerate", app.regenerate_title)
    router.add_post("/convs/{conv}/workspace", app.set_conv_workspace)
    router.add_delete("/convs/{conv}", app.delete_session)
    router.add_get("/toolresult", app.toolresult_full)
    router.add_get("/toolargs", app.toolargs_full)
    router.add_get("/workspaces", app.list_workspaces)
    router.add_put("/workspaces/{wid}", app.put_workspace)
    router.add_delete("/workspaces/{wid}", app.delete_workspace)
