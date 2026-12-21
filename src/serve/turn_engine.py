"""The turn engine — the ONE module that owns a conversation turn's full
lifecycle: the /stream and /control WS endpoints, the send-frame → agent-turn
orchestration (_handle_send and its _send_* phases), event fan-out and the
replay ring, the bridge protocol, mid-turn approve/clarify/interrupt/steer,
the slash-command executor's serving shell, and uploads.

Why one module: these three used to be three mixins (conversations/control/
commands) that each reached into the others' private methods — a three-way
coupling ring that no tooling (IDE find-usages, import graphs) could trace.
They are one domain: "run turns and deliver their events". The history/CRUD
endpoints (GET /convs/*, /sessions, workspaces) stay in conversations.py —
pure store views, no turn-engine coupling.

Layout: module-level helpers first (frame/attachment/mention plumbing), then
TurnEngineMixin in reading order of a turn's life: connections (stream/
control/attach) → fan-out & replay → the send pipeline → mid-turn commands
(approve/clarify/interrupt/steer) → the bridge protocol → slash commands →
uploads. add_routes at the bottom.
"""

import asyncio
from core.session import session_store
import json
import logging
import queue
from pathlib import Path

from aiohttp import web

from serve._common import _WS_TURN_TEXT_LIMIT
from serve.conversations import (
    _mention_metadata,
    _ws_approval_key,
    _SendFrame,
    _NotifyQueue,
    emitter_callbacks,
)
from serve.emitter import Emitter, _DONE

logger = logging.getLogger(__name__)


# ---- /stream: the event-plane WS ----------------------------------------

# A detached turn (its socket died) gets this long for the client to
# reconnect + `attach` before it's interrupted; the desktop retries every
# 3s, so a healthy reconnect lands well inside the window. heartbeat=60
# also widens aiohttp's pong deadline to 30s — a busy machine can stall
# the browser process longer than the old 15s window without the socket
# being torn down at all.
_GRACE_SECONDS = 60
# Per-frame send timeout on subscriber sockets: one stalled consumer (zero
# TCP window) must not backpressure the shared event loop.
_SEND_TIMEOUT_S = 10


async def _serve_ws_router(app, ws):
    """The /stream frame loop: attach (subscribe + replay) and unsubscribe.
    Returns the set of session_keys this connection started watching (for
    the caller's disconnect cleanup). The key (not the legacy `conv` alias)
    is what subscriptions/fanout/grace-interrupt all address — collecting
    the alias made the disconnect grace dead code for every real client."""
    started_convs = set()
    async for msg in ws:
        if msg.type == web.WSMsgType.TEXT:
            try:
                cmd = json.loads(msg.data)
            except json.JSONDecodeError:
                await app._safe_send(ws, {"type": "error", "code": "invalid_json",
                                          "message": "invalid json"})
                continue
            ctype = cmd.get("type")
            if ctype == "attach":
                if await app._handle_attach(ws, cmd):
                    started_convs.add(str(cmd.get("session_key")
                                           or cmd.get("conv") or ""))
            elif ctype == "unsubscribe":
                # 绑定变更（/unbind）：摘除该 socket 在此会话的订阅，
                # 旧会话的 turn 不再推给这个端点
                key = str(cmd.get("session_key") or "")
                subs = app._subscribers.get(key)
                if subs is not None:
                    subs.discard(ws)
                    if not subs:
                        app._subscribers.pop(key, None)
        elif msg.type == web.WSMsgType.ERROR:
            logger.warning("serve ws error: %s", ws.exception())
    return started_convs


class TurnEngineMixin:
    """Mixin into ServeApp — the turn lifecycle. State lives in
    ServeApp.__init__ (server.py)."""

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

    async def stream(self, request):
        ws = web.WebSocketResponse(heartbeat=_GRACE_SECONDS)
        await ws.prepare(request)
        await self._safe_send(ws, {
            "type": "hello", "version": self.version, "channel": "stream",
            "model": self.config.get("model"),
            "capabilities": self.capabilities(),
        })
        self._app_sockets.add(ws)
        try:
            started_convs = await _serve_ws_router(self, ws)
        finally:
            # Client gone: DON'T kill its turns outright. A pong-timeout /
            # transient dropout is far more common than a deliberate close,
            # and the desktop reconnects within seconds — the turn keeps
            # running (results persist to the session) and the drain loop
            # resumes streaming if the client re-attaches. Only interrupt
            # turns nobody re-attached to within the grace window.
            self._drop_subscriber(ws)
            self._app_sockets.discard(ws)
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
        # replayed events, in order). A failed send stops the replay AND
        # unsubscribes: the client just added above is undeliverable (gone or
        # stalled) — continuing would burn up to N×timeout on a dead socket.
        last_seq = int(cmd.get("last_seq") or 0)
        replayed = 0
        if key:
            for ev in self._replay_since(key, last_seq):
                if not await self._safe_send(ws, ev):
                    self._drop_subscriber(ws)
                    logger.warning("serve: replay to stalled subscriber "
                                   "aborted (key=%s, after seq=%d)",
                                   key, last_seq)
                    return False
                replayed += 1
        if conv_id or key:
            # `missed` = the caller's last_seq is BEHOND the ring's reach
            # (eviction by the 400-cap / the 600s sweep): replay can't
            # reconstruct what happened — attached clients force a
            # transcript refetch instead of silently rendering stale views.
            with self._seq_lock:
                ring = self._event_rings.get(key) or []
                gap = bool(key and last_seq > 0 and ring
                           and last_seq < ring[0][0] - 1)
                gap = gap or bool(key and last_seq > 0 and not ring
                                  and last_seq < self._event_seqs.get(key, 0))
            await self._safe_send(ws, {
                "type": "attached", "conv": conv_id,
                "session_key": key,
                "running": adopted,
                "seq": self._event_seqs.get(key, 0),
                "missed": gap,
            })
        if replayed:
            logger.info("serve: replayed %d events to reattach (key=%s, after seq=%d)",
                        replayed, key, last_seq)
        return adopted

    # ---- event fan-out + replay ring (A-only: missed events replay) ----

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
            logger.debug("TRACE fanout: %s to %s — NO subscribers",
                        item.get("type"), session_key)
            return
        logger.debug("TRACE fanout: %s to %s — %d subscriber(s)",
                    item.get("type"), session_key, len(subs))
        for sock in list(subs):
            if sock.closed:
                subs.discard(sock)
                if not subs:
                    self._subscribers.pop(session_key, None)
                continue
            if not await self._safe_send(sock, item):
                # undeliverable (gone or stalled) — stop streaming to it
                subs.discard(sock)
                if not subs:
                    self._subscribers.pop(session_key, None)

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
                    # _event_seqs STAYS: it is the conversation's monotonic
                    # counter — dropping it made the attached ack's
                    # gap check (last_seq < seq) always false, so a client
                    # reconnecting after the sweep neither got replay NOR
                    # the missed flag.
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

    async def _safe_send(self, ws, obj) -> bool:
        """Send a JSON frame. Returns False if the client is gone (or too slow
        to drain — a stalled TCP window would otherwise backpressure the ONE
        event loop every conversation shares), so the caller can stop
        streaming instead of pushing to a dead socket."""
        try:
            if ws.closed:
                return False
            await asyncio.wait_for(ws.send_json(obj), timeout=_SEND_TIMEOUT_S)
            return True
        except Exception as e:
            logger.debug("serve ws send failed/timeout: %s", e)
            return False

    # ---- the send pipeline (one turn per `send` control frame) ----------

    async def _handle_send(self, ws, cmd):
        """Run one conversation turn for a `send` control frame.

        The phase-order is this method's body — parse the frame, wait for a
        stream subscriber, fan turn_start, then run the agent turn on a
        worker thread while draining the emitter queue onto the /stream
        sockets, and close with an end event.
        """
        frame = await self._send_parse_frame(ws, cmd)
        if frame is None:
            return
        key = frame.session_key
        async with self._conv_turn_lock(key):
            self._running_convs.add(key)
            try:
                await self._send_wait_subscriber(key)
                att_meta = await self._send_publish_start(frame)
                cwd = await self._send_resolve_cwd(key, cmd)
                if cwd:
                    self._send_fold_mentions(frame, cwd)
                    att_meta = self._normalize_attachments(frame.attachments)
                approval_key = _ws_approval_key(cwd) if cwd else None
                try:
                    runner, emitter = self._send_build_runner(
                        frame, att_meta, cwd, approval_key)
                except Exception as e:
                    await self._send_agent_create_error(ws, frame, e)
                    return
                agent = runner.agent
                self._tc.register_active_agent(key, agent)
                try:
                    await self._send_run_turn(frame, runner, emitter)
                finally:
                    await self._send_cleanup(frame, agent)
            finally:
                self._running_convs.discard(key)
                # Grace targets the SESSION KEY: frame.conv_id is the bridge
                # chat_id on bridge_send frames — _grace_interrupt looks up
                # subscribers/interrupts by session_key and would no-op.
                self._schedule_grace(key)

    async def _send_parse_frame(self, ws, cmd) -> "_SendFrame | None":
        """Validate the send frame; None (error already sent) = abort. The
        attachments pass normalizes path/size metadata (desktop /upload
        pre-staged them); content stays the user's literal text — the
        model-facing path hint block is injected at the agent's API boundary.
        Protocol-strict: every send carries a session_key (all endpoints
        create conversations via POST /convs first — the server is the sole
        key issuer). A keyless send is a protocol violation → explicit
        error, never a silent derivation."""
        conv_id = str(cmd.get("conv") or "")
        text = cmd.get("text") or ""
        attachments = [a for a in (cmd.get("attachments") or [])
                       if isinstance(a, dict) and a.get("path")]
        if not str(text).strip() and not attachments:
            await self._safe_send(ws, {"type": "error", "code": "empty_text",
                                       "message": "empty text"})
            return None
        frame_key = str(cmd.get("session_key") or "")
        if not frame_key:
            await self._safe_send(ws, {
                "type": "error", "code": "missing_session_key",
                "message": "send requires session_key (create the "
                           "conversation via POST /convs first)"})
            return None
        return _SendFrame(ws, conv_id, frame_key, text, attachments,
                          str(cmd.get("origin") or ""),
                          bool(cmd.get("plan")), bool(cmd.get("regenerate")))

    async def _send_wait_subscriber(self, session_key: str) -> None:
        """Event routing is ATTACH-driven only (the CQRS contract): this
        control link receives turn ERRORS directly (below), never the event
        stream. The sending endpoint attaches its stream link right before
        the send — but attach and send travel DIFFERENT connections, so the
        attach can land here first. Wait briefly for the subscription before
        fanning turn_start, or the whole turn's events stream into the void
        (same wait the bridge's first-message path has)."""
        if self._subscribers.get(session_key):
            return
        for _ in range(30):  # ≤3s
            if self._subscribers.get(session_key):
                break
            await asyncio.sleep(0.1)
        else:
            logger.warning(
                "serve: send for %s with no stream subscriber after 3s — "
                "events persist, nothing streams", session_key)

    async def _send_publish_start(self, frame: "_SendFrame"):
        """Fan the turn_start event; returns the attachment metadata to
        persist. `auto_reset` predicts (same policy check
        get_or_create_session runs moments later) that this send crosses a
        reset boundary — the client flags its optimistically-appended user
        bubble with a round divider right away instead of waiting for a
        refetch. Endpoints OTHER than the sender render the message from
        this frame (the sender showed it locally); cross-endpoint viewing
        stays coherent."""
        att_meta = None
        if frame.attachments:
            att_meta = self._normalize_attachments(frame.attachments)
        loop = asyncio.get_running_loop()
        auto_reset = await loop.run_in_executor(
            None, session_store.pending_auto_reset_key, frame.session_key)
        start_item = {
            "type": "turn_start", "turn_id": frame.turn_id,
            "session_key": frame.session_key,
            "text": frame.text[:_WS_TURN_TEXT_LIMIT],
            "attachments": att_meta or None,
            "origin": frame.origin,
            "auto_reset": auto_reset,
            # The conversation's activity clock, as seen by the SERVER: the
            # sidebar's sort key. Riding the event (not pulled via /sessions)
            # keeps every live view in phase without snapshot races.
            "activity_at": session_store.now_iso(),
        }
        await self._fanout(frame.session_key, start_item)
        return att_meta

    async def _send_resolve_cwd(self, session_key: str, cmd: dict) -> "str | None":
        """The turn's cwd resolves ONLY from the conversation's WORKSPACE
        BINDING (sessions.workspace_id → workspaces.workdir) — the binding is
        the single source, so every endpoint (desktop, CLI, bridge resuming
        the same conversation) lands in the same workspace. Unbound →
        agent.cwd=None → tools fall back to AGENT_HOME/default_workspace.
        DB reads run off-loop: a busy sessions.db (5s busy_timeout) must not
        freeze WS streaming for every conversation (same rule as the CRUD
        endpoints)."""
        loop = asyncio.get_running_loop()
        cwd = await loop.run_in_executor(None, self._conv_workspace_dir,
                                         session_key)
        if cwd and not Path(str(cwd)).is_dir():
            logger.warning("serve: ignoring non-existent workspace dir %r", cwd)
            cwd = None
        return cwd

    def _send_fold_mentions(self, frame: "_SendFrame", cwd: str) -> None:
        """@-file references (desktop's @ picker): `@rel/path` tokens ride
        the ATTACHMENT pipeline as path-only metadata — the hint block is
        API-boundary-injected, so the persisted user row stays the literal
        input (re-sends/regenerates re-expand cleanly, no block-stacking;
        the 0054 lesson re-applied). The model decides how to consume each
        (read_file / vision / OCR)."""
        mentions = _mention_metadata(frame.text, cwd)
        if mentions:
            frame.attachments = (frame.attachments or []) + mentions

    def _send_build_runner(self, frame: "_SendFrame", att_meta, cwd,
                           approval_key) -> "tuple":
        """Assemble (AgentTurnRunner, Emitter) for the turn. Plan mode
        (desktop toggle) runs a read-only planning turn; a user approval on
        the plan's clarify card auto-launches the execution turn.
        绑定工作空间的对话（带 cwd）把审批记忆换到工作空间桶：同空间
        所有对话共享"批准且不再询问"；未绑定的维持按对话。"""
        from core.agent.turn_runner import AgentTurnParams, AgentTurnRunner
        loop = asyncio.get_running_loop()
        drained = asyncio.Event()
        q = _NotifyQueue(self._send_wake_drain(loop, drained))
        emitter = Emitter(q, frame.turn_id, frame.conv_id, frame.session_key)
        emitter._drain = (q, drained, loop)

        # title_updated: the auto-title background thread fires AFTER the
        # turn's end event (aux LLM takes seconds) — fanout via call_soon_
        # threadsafe so it lands on the event loop's ring/subscribers, not
        # the (already-drained) turn emitter queue. TWO pushes per first
        # turn: provisional (opening line, ~1s) then refined (LLM result).
        session_key = frame.session_key

        def _emit_title(session_id: str, title: str, provisional: bool) -> None:
            def _fan():
                asyncio.ensure_future(self._fanout(session_key, {
                    "type": "title_updated", "session_key": session_key,
                    "session_id": session_id, "title": title,
                    "provisional": provisional}))
            try:
                loop.call_soon_threadsafe(_fan)
            except RuntimeError:
                pass   # loop closed (serve shutdown mid-title)

        cb = emitter_callbacks(emitter)
        cb.title_done = _emit_title
        params = AgentTurnParams(
            session_key=frame.session_key,
            text=frame.text, cwd=cwd,
            attachments=att_meta,
            plan=frame.plan,
            regenerate=frame.regenerate,
            approval_key=approval_key,
            turn_id=frame.turn_id)
        runner = AgentTurnRunner(self.ctx, params, cb)
        return runner, emitter

    @staticmethod
    def _send_wake_drain(loop: asyncio.AbstractEventLoop,
                         drained: asyncio.Event):
        """The thread→loop bridge as a named function: the worker thread's
        queue put wakes the event loop's drain loop (event-driven, no
        polling). Runs on the WORKER thread — only sets, never awaits."""
        def _wake():
            loop.call_soon_threadsafe(drained.set)
        return _wake

    async def _send_agent_create_error(self, ws, frame: "_SendFrame",
                                       exc: Exception) -> None:
        """Agent construction can raise (e.g. openai>=2 refuses
        OpenAI(api_key="") at __init__) — that must reach the client as an
        error event, not die inside the fire-and-forget turn task and leave
        the desktop waiting on turn_start forever. The end event goes through
        the SAME fanout as a normal turn end: turn_start was already fanned
        (subscribe, ring) — direct-sending only the sender would leave every
        OTHER subscriber and the replay ring waiting on a turn that will
        never produce one."""
        logger.exception("serve: agent creation failed (conv=%s)",
                         frame.conv_id)
        no_key = not self.config.get("api_key")
        msg = ("api_key 未配置：请在桌面「设置」页填写模型连接并保存，然后点击「重启 xihe」"
               if no_key else f"创建 agent 失败：{exc}")
        end_event = {
            "type": "error", "turn_id": frame.turn_id,
            "session_key": frame.session_key, "message": msg,
            "code": "api_key_missing" if no_key else "agent_create_failed"}
        # Ring + other subscribers via fanout; the sender may NOT be a
        # subscriber (it never attached a stream link — the no-subscriber
        # warning path), so it also gets the direct frame. Subscribed
        # senders see it twice at the protocol level; the desktop's
        # error handling is end-idempotent (patchPending settles).
        await self._fanout(frame.session_key, end_event)
        await self._safe_send(ws, end_event)

    async def _send_run_turn(self, frame: "_SendFrame", runner,
                             emitter: "Emitter"):
        """Run the agent turn on a worker thread while draining the emitter
        queue onto the /stream sockets; emit the end event.

        The target socket is re-resolved per item: `attach` from a
        reconnected client swaps it mid-turn, and a dead socket only
        DETACHES — events are dropped but the turn keeps running (it
        persists to the session) and dies at the grace deadline if nobody
        re-attaches. Keep draining even while detached so the worker's
        queue can never back up.
        """
        q, drained, loop = emitter._drain

        def _run_turn_worker():
            try:
                result = runner.run()
                return result.text, result.exit_reason, result.usage, \
                    result.error
            except Exception as e:
                logger.exception("serve turn failed (conv=%s)", frame.conv_id)
                return None, None, {}, str(e)
            finally:
                emitter.finish()

        fut = loop.run_in_executor(None, _run_turn_worker)
        # Drain emitter → WS while the worker runs — 事件驱动（worker put
        # 经 call_soon_threadsafe 唤醒，无轮询）。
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
                await self._fanout(frame.session_key, item)
        # Flush anything enqueued between the last get_nowait and _DONE
        # (ordering: _DONE is the worker's final action, so once the worker
        # is done all real events are already queued).
        while True:
            try:
                item = q.get_nowait()
            except queue.Empty:
                break
            if item is _DONE:
                continue
            await self._fanout(frame.session_key, item)

        final, exit_reason, usage, err = await fut
        activity_at = session_store.now_iso()
        if err:
            end_event = {"type": "error", "turn_id": frame.turn_id,
                        "session_key": frame.session_key, "message": err,
                        "code": "turn_failed", "activity_at": activity_at}
        else:
            # Tag interrupted turns so the desktop can render a stop
            # indicator, and api failures (chat() returns "API error: …"
            # instead of raising) so they render as errors, not normal
            # replies.
            end_event = {"type": "complete", "turn_id": frame.turn_id,
                        "session_key": frame.session_key,
                        "text": final or "", "activity_at": activity_at}
            if exit_reason in ("interrupted", "api_error", "api_timeout"):
                end_event["reason"] = exit_reason
            if usage:
                end_event["usage"] = usage
            # The turn's user-row id — the desktop back-annotates its
            # optimistic user bubble so the finished turn is immediately
            # deletable/resendable without a refetch.
            try:
                from core.session import message_store as _ms
                uid = await asyncio.get_running_loop().run_in_executor(
                    None, _ms.user_row_id_for_turn,
                    frame.session_key, frame.turn_id)
                if uid:
                    end_event["user_msg_id"] = uid
            except Exception:
                logger.debug("user_msg_id lookup failed", exc_info=True)
        # The platform user is owed the answer when their BRIDGE is offline
        # (dropped mid-turn) — park the end event for its reconnect. Only
        # conversations BOUND to a platform chat are owed (conv_bindings is
        # platform-side truth; native desktop/CLI convs have no bridge to
        # flush to — parking those would leak content to whatever bridge
        # connects next and grow the backlog unboundedly). Liveness is the
        # bridge's CONTROL LINK (registry membership is not liveness —
        # channels register on attach and stay registered across reconnects).
        from core.session import conv_bindings
        loop = asyncio.get_running_loop()
        binding = await loop.run_in_executor(
            None, conv_bindings.find_binding_by_session, frame.session_key)
        if binding:
            bridge_ws = self._bridge_links.get(str(binding["platform"]))
            if bridge_ws is None or bridge_ws.closed:
                self._bridge_backlog_add(frame.session_key, end_event)
        await self._fanout(frame.session_key, end_event)
        return end_event

    async def _send_cleanup(self, frame: "_SendFrame", agent) -> None:
        """Post-turn teardown: the agent is fresh per turn so steers can't
        leak into the next turn — drop + log so a "my steer did nothing"
        report stays diagnosable. (The gateway instead re-queues, because a
        messaging steer is a real user message that must be answered; a
        desktop redirect arriving too late is just moot.)"""
        self._tc.unregister_active_agent(frame.session_key, agent)
        leftover = agent._drain_steer()
        if leftover:
            logger.info("conv=%s: dropped %d late steer(s)",
                        frame.conv_id, len(leftover))
        # The turn's sending client leaves the subscriber group (it
        # registered in turn_start); other endpoints keep watching.
        subs = self._subscribers.get(frame.session_key)
        if subs is not None:
            subs.discard(frame.ws)
            if not subs:
                self._subscribers.pop(frame.session_key, None)

    # ---- detached-turn grace + interrupt ---------------------------------

    def _schedule_grace(self, conv_id: str) -> None:
        """Arm the grace timer for a possibly-unwatched conv. The check at
        fire time is "any subscriber for this conv's session still connected"
        — another endpoint watching the conversation keeps the turn alive."""
        asyncio.get_running_loop().call_later(
            _GRACE_SECONDS, self._grace_interrupt, conv_id)

    def _grace_interrupt(self, conv_id: str) -> None:
        # Fires on the event loop. Skip convs someone still watches — the
        # turn must run to completion for its viewers.
        session_key = str(conv_id)
        subs = self._subscribers.get(session_key)
        if not subs or all(ws.closed for ws in subs):
            logger.info("serve: conv=%s not watched within %ss; interrupting",
                        conv_id, _GRACE_SECONDS)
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

    def _conv_workspace_dir(self, session_key: str) -> "str | None":
        """The workspace directory bound to a conversation (server truth:
        sessions.workspace_id → workspaces.workdir). None = unbound."""
        entry = session_store.get_entry(session_key)
        if entry is None or not entry.workspace_id:
            return None
        from core.session import workspace_store
        ws = workspace_store.get_workspace(entry.workspace_id)
        return str(ws["workdir"]) if ws else None

    # ---- mid-turn commands: approve / clarify ----------------------------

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

    # ---- /control: the command-plane WS ----------------------------------

    async def control(self, request):
        ws = web.WebSocketResponse(heartbeat=60)
        await ws.prepare(request)
        await self._safe_send(ws, {
            "type": "hello", "version": self.version, "channel": "control",
        })
        try:
            async for msg in ws:
                if msg.type == web.WSMsgType.TEXT:
                    try:
                        cmd = json.loads(msg.data)
                    except json.JSONDecodeError:
                        await self._safe_send(ws, {
                            "type": "error", "code": "invalid_json",
                            "message": "invalid json"})
                        continue
                    await self._dispatch_control(ws, cmd)
                elif msg.type == web.WSMsgType.ERROR:
                    logger.warning("serve control ws error: %s", ws.exception())
        finally:
            # A control-link death unregisters the bridge it carried; the
            # event-flow link (if any) drops separately via _drop_subscriber.
            platform = getattr(self, "_ws_platform", {}).pop(id(ws), None)
            if platform:
                self._bridge_links.pop(platform, None)
        return ws

    async def _dispatch_control(self, ws, cmd) -> None:
        ctype = cmd.get("type")
        if ctype == "send":
            # Dispatch as a background task so this read loop keeps pulling
            # frames (an interrupt must not sit unread behind a whole turn).
            asyncio.create_task(self._handle_send(ws, cmd))
        elif ctype == "bridge_send":
            asyncio.create_task(self._handle_bridge_send(ws, cmd))
        elif ctype == "bridge_attach":
            self._register_bridge(ws, cmd)
        elif ctype == "interrupt":
            self._interrupt_cmd(cmd)
        elif ctype == "steer":
            await self._steer_cmd(ws, cmd)
        elif ctype == "approve":
            # Card verdicts from EVERY endpoint ride the control link (CQRS:
            # stream = events, control = commands) — desktop buttons, bridge
            # card clicks, the CLI REPL all land here.
            self._approve(cmd)
        elif ctype == "clarify":
            self._clarify(cmd)
        elif ctype == "bridge_interrupt":
            key = self._bridge_session_key(cmd)
            if key:
                from core.agent.turn_control import interrupt_session
                interrupt_session(key)
        elif ctype == "bridge_steer":
            key = self._bridge_session_key(cmd)
            if not key:
                return
            from core.agent.turn_control import steer_session
            if not steer_session(key, str(cmd.get("text") or "")):
                # No active turn: steer fell through — treat as a fresh send
                # so the message starts a turn instead of vanishing.
                await self._handle_bridge_send(ws, cmd)
        else:
            await self._safe_send(ws, {"type": "error", "code": "unknown_command",
                                       "message": f"unknown command {ctype!r}"})

    # ---- interrupt / steer (session_key direct) --------------------------

    def _active_agent(self, session_key: str):
        return self._tc.active_agent(session_key)

    def _interrupt_cmd(self, cmd) -> None:
        key = self._frame_key(cmd)
        if key:
            from core.agent.turn_control import interrupt_session
            interrupt_session(key)

    def _frame_key(self, cmd) -> str:
        """The frame's session_key — every endpoint records it (from the
        creation API / turn_start) and sends it on control frames."""
        return str(cmd.get("session_key") or "")

    async def _steer_cmd(self, ws, cmd) -> None:
        key = self._frame_key(cmd)
        text = str(cmd.get("text") or "")
        if not key or not text.strip():
            return
        # A bare y/n while an approval is pending is the user's verdict,
        # not a steer for the model (desktop steering semantics).
        agent = self._active_agent(key)
        if agent is not None:
            from core.support.approvals import try_resolve_steer
            from core.support.interaction import try_resolve_clarify
            if try_resolve_steer(agent, text):
                return
            if try_resolve_clarify(agent, text):
                return
        from core.agent.turn_control import steer_session
        if not steer_session(key, text):
            # No active turn: the steer text is a real user message — run it
            # as a fresh turn instead of dropping it.
            await self._handle_send(ws, {
                "type": "send", "session_key": key,
                "text": str(cmd.get("text") or ""),
            })

    # ---- bridge protocol --------------------------------------------------

    def _register_bridge(self, ws, cmd) -> None:
        """A platform bridge identified itself on the control link. Remember
        the link (event fan-out and deliver frames use it); the bridge
        re-sends bridge_attach on every reconnect. State declared in
        ServeApp.__init__."""
        platform = str(cmd.get("platform") or "")
        bot = str(cmd.get("bot") or platform)
        self._bridge_links[platform] = ws
        self._ws_platform[id(ws)] = platform
        logger.info("serve: bridge attached (platform=%s, bot=%s)", platform, bot)

        # The bridge IS the delivery channel for its platform's chats: agent
        # send tools route through the delivery registry to this channel,
        # which pushes a deliver frame over the bridge link — the bridge
        # process performs the platform send.
        from core.protocols import delivery
        from serve.channels import BridgeChannel

        # Registration is DECLARATION-DRIVEN (endpoint-initiated): the
        # bridge's attach frame states its delivery capability; serve records
        # it, never decides it.
        delivery.register_channel(platform, BridgeChannel(
            self, platform, media=bool(cmd.get("supports_media", True))))
        # Flush end events that landed while this bridge's link was down — a
        # reconnect must not lose the chat's pending deliverables (the
        # platform user is waiting on an answer that already finished).
        # The bridge's control frame handler only consumes `deliver` frames —
        # the parked end event is WRAPPED into one (kind=text, chat resolved
        # from the conversation's binding; parked entries are bound
        # conversations by construction, see _send_run_turn). Binding reads
        # go off-loop (async task, executor hop) — a busy DB must not stall
        # this control-frame handler.
        backlog = self._bridge_backlog
        if backlog:
            asyncio.ensure_future(self._flush_bridge_backlog(ws, platform))

    async def _flush_bridge_backlog(self, ws, platform: str) -> None:
        """Deliver parked end events to a reconnected bridge (see
        _register_bridge — called as a background task so the control-frame
        handler doesn't await DB reads)."""
        from core.session import conv_bindings
        backlog = self._bridge_backlog
        pending = list(backlog.items())
        backlog.clear()
        loop = asyncio.get_running_loop()
        for key, events in pending:
            if ws.closed:
                for ev in events:
                    backlog.setdefault(key, []).append(ev)
                break
            binding = await loop.run_in_executor(
                None, conv_bindings.find_binding_by_session, key)
            chat_id = str(binding["chat_id"]) if binding else ""
            if not chat_id:
                logger.warning("serve: backlog flush: no binding for %s — "
                               "dropping %d event(s)", key, len(events))
                continue
            logger.info("serve: flushing %d backlog events for %s to bridge %s",
                        len(events), key, platform)
            for ev in events:
                text = str(ev.get("text") or ev.get("message") or "")
                if not text:
                    logger.warning("serve: backlog flush: end event without "
                                   "text for %s — dropped", key)
                    continue
                await self._safe_send(ws, {"type": "deliver", "chat_id": chat_id,
                                           "kind": "text", "message": text})

    def _bridge_backlog_add(self, session_key: str, ev: dict) -> None:
        """Queue an end event for a conversation whose bridge was not
        subscribed when the turn settled. Bounded: only complete/error
        (deliverables), and one event per key (a newer event supersedes)."""
        self._bridge_backlog[session_key] = [ev]

    def _bridge_platform_of(self, ws) -> str:
        """The platform of the bridge that owns this control link."""
        return str(getattr(self, "_ws_platform", {}).get(id(ws)) or "")

    def _bridge_session_key(self, cmd) -> str | None:
        """The opaque conversation key a bridge frame carries — resolved
        BRIDGE-side (the endpoint owns platform identity semantics; serve
        never parses platform/chat_id)."""
        key = str(cmd.get("session_key") or "")
        return key or None

    async def _handle_bridge_send(self, ws, cmd) -> None:
        """A platform chat message routed through the hub. The frame carries
        the opaque session_key (bridge resolved it) — make sure the bridge's
        STREAM link is subscribed for that conversation's events (the control
        link carries commands only — CQRS), then run the turn."""
        session_key = self._bridge_session_key(cmd)
        if not session_key:
            logger.warning("serve: bridge frame without session_key: %s",
                           cmd.get("type"))
            return
        text = str(cmd.get("text") or "")
        if not text.strip():
            return
        chat_id = str(cmd.get("chat_id") or "")

        # The bridge's TEXT answers to pending approval/clarify must reach
        # the WAITING turn — the turn lock is held while it waits, so
        # routing this text into _handle_send would queue it behind the
        # turn (the verdict only "arrives" after the timeout already denied
        # it). Fold FIRST, same as _steer_cmd's three-stage resolve.
        agent = self._active_agent(session_key)
        if agent is not None:
            from core.support.approvals import try_resolve_steer
            from core.support.interaction import try_resolve_clarify
            if try_resolve_steer(agent, text):
                return
            if try_resolve_clarify(agent, text):
                return

        # If the bridge's stream link isn't subscribed for this conv yet (new
        # binding since its last connect), ask it to attach and wait for the
        # subscription to land — the turn's first event (turn_start) must not
        # fan out into the void.
        if not self._subscribers.get(session_key):
            from core.protocols.serve_client import subscribe_frame
            await self._safe_send(ws, subscribe_frame(session_key))
            for _ in range(50):  # ≤5s
                if self._subscribers.get(session_key):
                    break
                await asyncio.sleep(0.1)
            else:
                logger.warning("serve: bridge stream attach for %s never "
                               "landed; events will not stream", session_key)
        await self._handle_send(ws, {
            "type": "send",
            "conv": chat_id or session_key,
            "session_key": session_key,
            "text": text,
            "origin": self._bridge_platform_of(ws),
        })

    # ---- slash commands (POST /command) ----------------------------------

    async def command(self, request):
        from serve.commands import handle_command
        try:
            body = await request.json()
        except Exception:
            body = {}
        text = str((body or {}).get("command") or "").strip()
        session_key = str((body or {}).get("session_key") or "")
        if not text or not session_key:
            return web.json_response(
                {"error": "command and session_key are required"}, status=400)
        origin = str((body or {}).get("origin") or "serve")
        ctx = {
            "config": self.config,
            "session_key": session_key,
            "chat_id": str((body or {}).get("chat_id") or ""),
            "platform": str((body or {}).get("platform") or ""),
            "compressor": self.ctx.compressor,
            "origin": origin,
            # /compress must not rewrite history under a live turn
            "turn_busy": self._conv_turn_lock(session_key).locked(),
        }
        # DB writes (+ /compress's aux LLM call) run off-loop: a stalled
        # command must not freeze WS streaming (same rule as reset_session).
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(None, handle_command, text, ctx)
        # /bind /unbind 改绑后同步桥的流订阅（订阅挂在桥的 STREAM 链接上，
        # 靠 bridge_attach/重连时按绑定重建——绑定变更必须显式推送）。
        platform = str(ctx.get("platform") or "")
        ws = self._bridge_links.get(platform) if platform else None
        if ws is not None:
            from core.protocols.serve_client import (
                subscribe_frame, unsubscribe_frame)
            for key in ctx.get("bridge_subscribe") or []:
                await self._safe_send(ws, subscribe_frame(key))
            for key in ctx.get("bridge_unsubscribe") or []:
                await self._safe_send(ws, unsubscribe_frame(key))
        if result.get("reset"):
            await self._fanout(session_key, {
                "type": "session_reset", "session_key": session_key,
                "origin": origin})
        return web.json_response({
            "handled": bool(result.get("handled")),
            "reply": result.get("reply"),
            "action": result.get("action"),
        })

    # ---- uploads -----------------------------------------------------------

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
        # Disk write off-loop: a 50MB write can stall the event loop for
        # seconds (all conversations' streams freeze with it).
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, dest.write_bytes, bytes(data))
        logger.info("serve upload: conv=%s name=%s size=%d", conv_id, name, len(data))
        return web.json_response(
            {"path": str(dest), "name": name, "size": len(data)})


def add_routes(router, app):
    """The turn engine's routes. ``app`` is the ServeApp instance — every
    handler here is a TurnEngineMixin method on it."""
    router.add_get("/stream", app.stream)
    router.add_get("/control", app.control)
    router.add_post("/command", app.command)
    router.add_post("/convs/{conv}/upload", app.upload_attachment)
