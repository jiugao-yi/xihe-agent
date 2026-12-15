"""Platform bridge processes — the hub-and-spoke thin endpoints (0060).

A bridge = one platform bot per process: it holds the platform's WS
connection (wecom WSS / feishu SDK), translates inbound messages into
serve's WS protocol (``send`` frames), and turns serve's event stream back
into platform delivery (text/cards/media via the adapter). The serve
process spawns and supervises bridges (``POST /platforms``); serve restarts
are survived — the bridge keeps its platform connection and reconnects.

Deliberately thin: protocol translation, platform connection management,
and entry semantics only. Turns, queues, agents, and singletons all live
in serve. Everything here must be answerable by "would this be rewritten
when swapping wecom for feishu".
"""
import asyncio
import json
import logging
import os
import re
import signal

import aiohttp

from core.protocols.serve_client import (
    approve_frame,
    attach_frame,
    bridge_attach_frame,
    clarify_frame,
    reconnect_loop,
)

logger = logging.getLogger(__name__)

RECONNECT_BACKOFF = (1, 2, 5, 10, 30)
HEARTBEAT_INTERVAL = 15


def _card_spec_fallback_text(spec: dict) -> str:
    """Text face of an interaction the platform can't render as a card."""
    if spec.get("kind") == "clarify":
        return f"{spec.get('question') or ''}\n（请直接回复文本）"
    return ("⚠️ 需要人工确认\n"
            f"{spec.get('summary') or ''}\n"
            "回复 y 批准本次 / n 拒绝 / a 总是允许")


class Bridge:
    """One platform bot ↔ serve hub connection.

    Subclasses (WecomBridge etc.) provide the adapter instance and any
    platform-specific event translation (timeline frames, cards). This base
    owns the serve WS client loop: connect → authenticate → subscribe →
    forward inbound → translate outbound events → reconnect on loss.
    """

    name = "bridge"

    def __init__(self, adapter, serve_url: str, token: str | None = None):
        self._adapter = adapter          # BasePlatformAdapter — platform side
        self._serve_url = serve_url.rstrip("/")  # http(s)://host:port
        self._token = token
        self._ws = None          # stream-channel link (events)
        self._control_ws = None  # control-channel link (commands)
        self._session = None
        self._stop = asyncio.Event()
        self._connected = asyncio.Event()
        # chat_id → serve conv routing: a bridge represents its platform's
        # chats; each chat maps to a serve conversation key (conv_bindings
        # on the hub side decides which). Chat→conv is resolved by the hub:
        # inbound sends carry chat_id, the hub routes via conv_bindings.
        self._subscribed_keys: set[str] = set()
        # Card-click translation state: clarify card_id → option texts (ids
        # o1/o2/… map back); approval task_id → summary (the in-place card
        # face update needs the original summary for the terminal card).
        # Subclass card pushers populate these; _on_card_event consumes.
        self._clarify_options: dict[str, list] = {}
        self._approval_card_summaries: dict[str, str] = {}

    # ---- lifecycle ----------------------------------------------------

    async def run(self) -> None:
        """Main loop: platform side + serve side, both until stopped."""
        platform_task = asyncio.create_task(self._run_platform())
        serve_task = asyncio.create_task(self._run_serve())
        done, pending = await asyncio.wait(
            [platform_task, serve_task],
            return_when=asyncio.FIRST_EXCEPTION)
        for t in pending:
            t.cancel()
        for t in done:
            exc = t.exception()
            if exc:
                logger.exception("bridge %s: task failed", self.name)
        await self.shutdown()

    async def shutdown(self) -> None:
        self._stop.set()
        try:
            await self._adapter.stop()
        except Exception:
            logger.exception("bridge %s: adapter stop failed", self.name)
        # The serve link (session+ws) is owned by serve_client's reconnect
        # loop; closing the ws makes the loop exit at its next receive.
        if self._ws and not self._ws.closed:
            await self._ws.close()

    async def _run_platform(self) -> None:
        """Start the platform adapter; inbound messages route to serve."""
        def on_platform_message(event):
            return asyncio.ensure_future(self._on_platform_message(event))
        self._adapter.set_interrupt_handler(
            lambda ev: asyncio.ensure_future(self._send_control(ev, "interrupt")))
        # NO steer handler in bridge mode: every inbound message must reach
        # _on_platform_message (req_id capture) and go out as bridge_send —
        # a claiming steer handler here made the adapter skip the queue
        # entirely, starving the reply context (WeCom 40008). Mid-turn
        # injection becomes turn-queue serialization (same-session sends
        # wait for the running turn — the old gateway's queue behavior).
        if hasattr(self._adapter, "set_card_event_handler"):
            self._adapter.set_card_event_handler(
                lambda task_id, key, req_id, chat_id, ids:
                asyncio.ensure_future(self._on_card_event(
                    task_id, key, req_id, chat_id, ids)))
        self._adapter._on_message = on_platform_message
        while not self._stop.is_set():
            ok = await self._adapter.start()
            if ok:
                logger.info("bridge %s: platform connected", self.name)
                return
            await asyncio.sleep(5)

    async def _run_serve(self) -> None:
        """Dual-channel serve link, each with reconnect + backoff.

        /control — commands and the bridge protocol (bridge_attach /
        bridge_send / deliver frames); commands are independent frames, no
        ordering requirement.
        /stream  — session-affine events (turn timelines for subscribed
        conversations); the event hook translates them into platform
        delivery.

        Both keep retrying forever — a serve restart must not kill the
        platform connection. The loops come from the shared serve_client
        SDK (one wire codec for CLI and bridges); only the hooks are
        bridge-specific."""
        from core.protocols.serve_client import (
            reconnect_loop, bridge_attach_frame, attach_frame,
            approve_frame, clarify_frame)

        async def _on_events(ws, ev):
            self._ws = ws
            self._connected.set()
            logger.debug("TRACE bridge %s: serve event %s key=%s",
                        self.name, ev.get("type"),
                        (ev.get("session_key") or "")[-16:])
            try:
                await self._on_serve_event(ev)
            except Exception:
                logger.exception("bridge %s: serve event translation failed",
                                 self.name)

        self._connected.clear()
        await asyncio.gather(
            reconnect_loop(
                self._serve_url, self._token, self._on_control_frame,
                identity_frame=bridge_attach_frame(
                    self._adapter.name, self.name,
                    supports_media=bool(getattr(
                        self._adapter, "supports_media", True))),
                channel="control"),
            reconnect_loop(
                self._serve_url, self._token, _on_events,
                channel="stream",
                # Re-attach every bound conv's events after a stream
                # reconnect (the hub's subscriber table died with the link).
                on_connected=self._resubscribe_all))

    async def _resubscribe_all(self, ws=None) -> None:
        """(Re)attach the stream link for every conversation this platform's
        chats are bound to — after a serve restart the hub's subscriber table
        starts empty, and idle convs wouldn't stream until their next send.
        The ws comes from the reconnect hook (this fires BEFORE the event
        loop processes hello, so self._ws is still the DEAD link — using it
        silently attached nothing)."""
        from core.session import conv_bindings
        target = ws if ws is not None else self._ws
        if target is None or target.closed:
            return
        try:
            rows = conv_bindings.list_bindings(self._adapter.name)
        except Exception:
            logger.warning("bridge %s: binding scan failed", self.name,
                           exc_info=True)
            return
        n = 0
        for row in rows:
            if row.get("session_key"):
                await self._attach_stream(str(row["session_key"]), target)
                n += 1
        logger.info("bridge %s: resubscribed %d conv(s)", self.name, n)

    async def _on_control_frame(self, ws, ev) -> None:
        """Control-channel frames for this bridge: `deliver` is the agent's
        send tools routing media/messages through us to the platform;
        `deliver_card` is an interactive card (approval/clarify) whose
        button clicks come back as platform card events; `subscribe` /
        `unsubscribe` are the hub re-pointing our STREAM subscriptions after
        a binding change (/bind /unbind) — event routing is attach-driven,
        the control link never carries the event stream."""
        self._control_ws = ws
        if ev.get("type") == "deliver":
            await self._deliver(ev)
        elif ev.get("type") == "deliver_card":
            await self._deliver_card(ev)
        elif ev.get("type") == "subscribe":
            await self._attach_stream(str(ev.get("session_key") or ""))
        elif ev.get("type") == "unsubscribe":
            await self._detach_stream(str(ev.get("session_key") or ""))

    async def _attach_stream(self, session_key: str, ws=None) -> None:
        """Attach the bridge's stream link for a conversation's events (the
        serve-side subscribe registry then routes fan-out to this link)."""
        target = ws if ws is not None else self._ws
        if not session_key or target is None or target.closed:
            return
        try:
            await target.send_str(json.dumps(attach_frame(
                session_key, subscribe=[session_key])))
        except Exception:
            logger.warning("bridge %s: stream attach failed for %s",
                           self.name, session_key, exc_info=True)

    async def _detach_stream(self, session_key: str) -> None:
        """Drop the bridge's stream subscription for a conversation (the hub
        asked after /unbind — the old session's turns must stop reaching this
        chat). The unsubscribe frame rides the STREAM link (subscriptions live
        on the stream socket serve-side)."""
        target = self._ws
        if not session_key or target is None or target.closed:
            return
        try:
            await target.send_str(json.dumps({
                "type": "unsubscribe", "session_key": session_key}))
        except Exception:
            logger.warning("bridge %s: stream unsubscribe failed for %s",
                           self.name, session_key, exc_info=True)

    # ---- inbound: platform → serve -------------------------------------

    async def _send_to_serve(self, cmd: dict) -> bool:
        """A command frame to serve's CONTROL channel. Waits for that link
        (bounded — an indefinitely-down serve must not accumulate unbounded
        pending coroutines per inbound platform message). Returns False when
        the link never came up or the send failed; the caller replies
        not-ready to the user — a message must NEVER vanish silently."""
        try:
            await asyncio.wait_for(self._connected.wait(), timeout=30)
        except asyncio.TimeoutError:
            logger.warning("bridge %s: serve control link down 30s — %s dropped",
                           self.name, cmd.get("type"))
            return False
        # _connected tracks the STREAM link; the control link can be half-dead
        # independently (serve restart window) — a send on it raises, which
        # used to escape to the ensure_future caller and vanish with no reply
        # and no log. Send failures are the same "not ready" outcome as the
        # timeout: surfaced to the user, never silent.
        try:
            await self._control_ws.send_str(json.dumps(cmd, ensure_ascii=False))
        except Exception:
            logger.warning("bridge %s: control send failed (%s) — serve link "
                           "mid-restart?", self.name, cmd.get("type"),
                           exc_info=True)
            return False
        return True

    async def _resolve_session_key(self, event) -> "str | None":
        """The conversation this chat's traffic belongs to — resolved on the
        BRIDGE side (the endpoint owns platform identity semantics; the hub
        only sees opaque session keys). conv_bindings decides; natural
        derivation from the event's own source otherwise."""
        chat_id = str(event.chat_id or "")
        if not chat_id:
            return None
        # Unbound chat's first message = a NEW conversation: create it via
        # POST /convs (the server is the sole key issuer) and record the
        # binding so subsequent traffic converges on it. Falling back to
        # local derivation only when the hub call fails.
        from core.session import conv_bindings, session_store
        bound = conv_bindings.get_binding(self._adapter.name, chat_id)
        if bound:
            return bound
        key = await asyncio.to_thread(self._create_conversation)
        if key:
            conv_bindings.set_binding(self._adapter.name, chat_id, key)
            return key
        return session_store.build_key(
            event.to_session_source(self._adapter.name))

    async def _on_platform_message(self, event) -> None:
        """Translate a platform message into serve's ``bridge_send`` frame.

        Slash commands forward to the hub's POST /command — serve is the only
        kernel holder, so turn_control / the tool registry / the scheduler
        answers truthfully only there. A command the hub doesn't recognize
        (handled:false) falls through to the agent as a normal message. The
        chat's session_key is resolved HERE — serve never sees platform/
        chat_id semantics, only the opaque conversation key (chat_id rides
        the /command body only so /bind can bind it). Media rides the text
        (the agent's attachment pipeline handles it)."""
        try:
            await self._on_platform_message_inner(event)
        except Exception:
            # This runs via ensure_future — an escaped exception would die
            # unobserved: no reply, no log, the message silently vanishes.
            logger.exception("bridge %s: inbound message handling failed",
                             self.name)
            try:
                await self._send_to_chat(
                    event.chat_id, "⚠️ 消息处理异常，请稍后重试")
            except Exception:
                pass

    async def _on_platform_message_inner(self, event) -> None:
        session_key = await self._resolve_session_key(event)
        if not session_key:
            return
        text = event.text or ""
        if text.startswith("/"):
            result = await self._post_command({
                "command": text,
                "session_key": session_key,
                "chat_id": str(event.chat_id or ""),
                "platform": self._adapter.name,
                "origin": self._adapter.name,
            })
            if result is None:
                await self._send_to_chat(
                    event.chat_id,
                    "⏳ serve 未就绪，命令未执行（桥会自动重连并拉起 serve）")
                return
            if result.get("handled"):
                reply = result.get("reply")
                if reply:
                    await self._send_to_chat(event.chat_id, reply)
                return
            # handled:false → the text flows to the agent below
        media_urls = getattr(event, "media_urls", None) or []
        if media_urls:
            parts = [text] if text else []
            parts.extend(f"[图片路径: {u}，请按需用你可用的图片工具处理]"
                         for u in media_urls)
            text = "\n".join(parts)
        if not await self._send_to_serve({
            "type": "bridge_send",
            "bridge": self.name,
            "session_key": session_key,
            "chat_id": str(event.chat_id or ""),
            "text": text,
            "msg_id": str(event.msg_id or ""),
        }):
            await self._send_to_chat(
                event.chat_id,
                "⏳ serve 未就绪，消息未投递（桥会自动重连并拉起 serve）")

    async def _send_control(self, event, kind: str) -> bool:
        """Out-of-band control (interrupt) routed to the hub — the hub owns
        the turn, so the interrupt decision lives there. Returns True when a
        control frame was actually sent; a lost interrupt is TOLD to the user
        (they asked to stop, silence would mean "it stopped")."""
        session_key = await self._resolve_session_key(event)
        if not session_key:
            return False
        ok = await self._send_to_serve({
            "type": "bridge_" + kind,
            "bridge": self.name,
            "session_key": session_key,
            "text": event.text or "",
        })
        if not ok:
            await self._send_to_chat(
                event.chat_id, "⚠️ 中断指令未送达（serve 链路中断），任务可能仍在运行")
        return ok

    def _create_conversation(self) -> str | None:
        """POST /convs on the hub — returns the server-issued session_key.
        Synchronous (called from the message path before the send frame);
        the hub is local so the round-trip is cheap."""
        import json as _json
        import urllib.request
        try:
            headers = {"Content-Type": "application/json"}
            if self._token:
                headers["Authorization"] = f"Bearer {self._token}"
            req = urllib.request.Request(
                self._serve_url.rstrip("/") + "/convs",
                data=b"{}", method="POST",
                headers=headers)
            with urllib.request.urlopen(req, timeout=5) as r:
                if r.status == 201:
                    return _json.loads(r.read()).get("session_key")
        except Exception:
            logger.warning("bridge %s: POST /convs failed; deriving key locally",
                           self.name, exc_info=True)
        return None

    async def _post_command(self, body: dict) -> "dict | None":
        """POST /command on the hub (the serve-side command executor).
        Returns the result dict, or None when serve is unreachable — the
        caller answers with a not-ready note and NEVER falls back to local
        execution (a command's truthful answer only exists on the hub)."""
        import aiohttp
        try:
            headers = {"Content-Type": "application/json"}
            if self._token:
                headers["Authorization"] = f"Bearer {self._token}"
            # /compress runs an aux-LLM compression — far longer than a probe.
            timeout = aiohttp.ClientTimeout(total=120)
            async with aiohttp.ClientSession(timeout=timeout) as s:
                async with s.post(self._serve_url.rstrip("/") + "/command",
                                  json=body, headers=headers) as r:
                    if r.status == 200:
                        return await r.json()
                    logger.warning("bridge %s: /command returned HTTP %d",
                                   self.name, r.status)
        except Exception:
            logger.warning("bridge %s: POST /command failed", self.name,
                           exc_info=True)
        return None

    # ---- outbound: serve → platform ------------------------------------

    async def _on_serve_event(self, ev: dict) -> None:
        """Translate one serve event into platform delivery. Default handles
        the generic set; subclasses override for platform specifics (timeline
        frames, cards)."""
        etype = ev.get("type")
        chat_id = self._chat_for_event(ev)
        if etype == "complete":
            text = str(ev.get("text") or "").strip()
            # Only send when the stream transport didn't already deliver it —
            # the consumer's already_sent flag is exactly that (its final
            # stream frame carried the full reply). Double-send here was a
            # duplicate-message source in bridge mode.
            consumer = getattr(self, "_consumers", {}).get(chat_id)
            already = bool(consumer and consumer.already_sent)
            if text and not already:
                await self._adapter.send(chat_id, text)
        elif etype == "error":
            await self._adapter.send(chat_id, f"⚠️ {ev.get('message') or 'turn failed'}")

    async def _deliver(self, ev: dict) -> None:
        """Execute a `deliver` frame from the hub on the platform. Decoding is
        data-driven off delivery's kind table — frame fields are the payload
        names by construction, so encoder/decoder cannot drift apart.

        One field rename at the boundary: the table's text field is `message`
        (the hub-channel naming), platform adapters take `content`."""
        from core.protocols.delivery import kind_dispatch
        chat_id = str(ev.get("chat_id") or "")
        kind = str(ev.get("kind") or "")
        if not chat_id:
            return
        try:
            method_name, arg_names = kind_dispatch(kind)
        except ValueError as e:
            logger.warning("bridge %s: %s", self.name, e)
            return
        method = getattr(self._adapter, method_name, None)
        if method is None:
            logger.warning("bridge %s: adapter has no %s", self.name, method_name)
            return
        kwargs = {k: ev.get(k) for k in arg_names}
        if "message" in kwargs:
            kwargs["content"] = kwargs.pop("message")
        # turn_id is hub-side bookkeeping (row stamping on the DesktopChannel);
        # platform adapters have no use for it — strip before the adapter call.
        kwargs.pop("turn_id", None)
        await method(chat_id, **kwargs)

    async def _deliver_card(self, ev: dict) -> bool:
        """Execute a `deliver_card` frame. The payload is a GENERIC
        interaction spec ({kind, summary/question, task_id}) — the hub never
        builds platform card JSON; ``adapter.build_card`` renders it here.
        task_id encodes the interaction id; its button click arrives as a
        platform card event and routes back to the hub as an approve/clarify
        frame (see _on_card_event). Returns True when the card was sent."""
        chat_id = str(ev.get("chat_id") or "")
        spec = ev.get("card") or {}
        if not chat_id or not hasattr(self._adapter, "send_card"):
            return False
        build = getattr(self._adapter, "build_card", None)
        card = build(spec) if build else None
        if card is None:
            logger.warning("bridge %s: adapter cannot render card kind=%r — "
                           "text fallback", self.name, spec.get("kind"))
            await self._send(chat_id, _card_spec_fallback_text(spec))
            return False
        result = await self._adapter.send_card(chat_id, card)
        if isinstance(result, bool):
            return result
        return bool(getattr(result, "success", False))

    async def _on_card_event(self, task_id: str, event_key: str,
                             event_req_id: str, chat_id: str,
                             selected_ids: list) -> None:
        """A platform card button click. The card was pushed by the hub
        (deliver_card) — its verdict goes BACK to the hub as an
        approve/clarify frame; the hub's active-agent registry resolves it
        (serve turn or cron turn, same entry). Where the platform supports
        it the card face flips to its terminal state in place (WeCom's
        update-card 5s window), so the user sees the outcome on the card
        itself."""
        from core.support.approvals import _parse_task_id
        kind, card_id = _parse_task_id(task_id)
        if kind is None:
            logger.warning("bridge %s: card task_id not a routed kind: %r",
                           self.name, task_id)
            return
        session_key = self._session_key_for_chat(chat_id)
        if not session_key:
            # 改绑/解绑后点旧卡：binding 已不再指向 pending 审批所在的会话
            logger.warning("bridge %s: card click for %s (chat=%s) has no "
                           "bound session — verdict not routed", self.name,
                           task_id, chat_id)
            return
        if kind == "approval":
            await self._flip_approval_card(event_req_id, task_id, event_key)
            if not await self._send_to_serve(approve_frame(
                    session_key, card_id,
                    approved=event_key == "y", always=event_key == "a")):
                # The verdict frame didn't reach serve: the pending approval
                # will time out fail-closed (deny). Say so — the user already
                # saw the card flip, silence would read as "approved".
                await self._send_to_chat(
                    chat_id, "⚠️ 裁决未送达（serve 链路中断），审批将按超时拒绝处理")
        elif kind == "clarify":
            answer = self._clarify_answer(card_id, selected_ids, event_key)
            if answer is None:
                await self._send_to_chat(
                    chat_id, "⚠️ 这张澄清卡已失效（桥重启过），请直接回复文字作答")
                return
            if not await self._send_to_serve(clarify_frame(
                    session_key, card_id, answer)):
                await self._send_to_chat(
                    chat_id, "⚠️ 答案未送达（serve 链路中断），请稍后重试")

    async def _flip_approval_card(self, event_req_id: str, task_id: str,
                                  event_key: str) -> None:
        """Update the clicked approval card's face in place (WeCom
        aibot_respond_update_msg — valid only within the 5s window after
        the click, hence fired BEFORE the hub round-trip). Best-effort: a
        failure just means the card keeps its pre-click face; the verdict
        text from the result callback still lands in the chat."""
        if not hasattr(self._adapter, "update_card") or not event_req_id:
            return
        try:
            from gateway.platforms.wecom import build_approval_result_card
            summary = self._approval_card_summaries.pop(task_id, "")
            await self._adapter.update_card(
                event_req_id, build_approval_result_card(summary, event_key,
                                                         task_id=task_id))
        except Exception:
            logger.debug("bridge %s: card face update failed", self.name,
                         exc_info=True)

    # Button keys that are CONTROL gestures, never answers: any path that
    # would submit one of these as the clarify answer must refuse instead.
    _CONTROL_KEYS = {"submit", "ok", "confirm", "确定", "提交"}

    def _clarify_answer(self, card_id: str, selected_ids: list,
                        event_key: str) -> "str | None":
        """Map the card's option ids (o1/o2/…) back to the option TEXTS the
        model reads. Unknown ids (free-text submit) pass through as-is.

        None = cannot answer meaningfully. Two real paths hit it:
        (a) the option table is gone (bridge restarted — memory-only) and
        the ids can't be mapped, (b) nothing selected and the click is a
        control key. In both, submitting the literal key would feed the
        model garbage; the caller tells the user instead."""
        options = self._clarify_options.pop(card_id, None)
        ids = [str(i) for i in (selected_ids or []) if str(i).strip()]
        key = str(event_key or "")
        if not options:
            # No table: ids can't be mapped back to texts. A control key
            # click is meaningless; a free-text submit IS the answer.
            if key.lower() in self._CONTROL_KEYS:
                return None
            return key
        if not ids:
            # Table present, nothing selected: only free text is a valid
            # answer; a control-key click means "submitted empty".
            if key.lower() in self._CONTROL_KEYS:
                return None
            return key
        out = []
        for i in ids:
            m = re.match(r"o(\d+)$", i)
            idx = int(m.group(1)) - 1 if m else -1
            out.append(options[idx] if 0 <= idx < len(options) else i)
        return ",".join(out)

    async def _send_to_chat(self, chat_id: str, text: str) -> None:
        """Plain text to a platform chat (command replies)."""
        try:
            await self._adapter.send(str(chat_id), text)
        except Exception:
            logger.warning("bridge %s: command reply send failed",
                           self.name, exc_info=True)

    def _session_key_for_chat(self, chat_id: str) -> "str | None":
        """The conversation bound to a platform chat (binding table — the
        same resolution inbound messages use)."""
        from core.session import conv_bindings
        return conv_bindings.get_binding(self._adapter.name, str(chat_id))

    def _chat_for_event(self, ev: dict) -> str:
        """The platform chat an outbound event targets. Events carry the
        session_key only — the binding table reverse-resolves it to this
        platform's chat_id. The key-tail fallback covers unbound
        naturally-derived keys (their tail IS the chat id)."""
        chat_id = str(ev.get("chat_id") or "")
        if chat_id:
            return chat_id
        key = str(ev.get("session_key") or "")
        from core.session import conv_bindings
        row = conv_bindings.find_binding_by_session(key)
        if row is not None and row.get("platform") == self._adapter.name:
            return str(row.get("chat_id"))
        return key.rsplit(":", 1)[-1]


def run_bridge(bridge_cls, platform: str) -> None:
    """Process entry: build the bridge from config and run it.

    Reads serve URL + platform config the same way every entrypoint does
    (config.yaml single source). Called by ``xihe bridge <platform>`` or by
    serve's supervisor spawn.
    """
    from core.config import load_config
    from gateway.platforms import create_adapter

    cfg = load_config()
    platforms = cfg.get("platforms") or {}
    pcfg = platforms.get(platform) or {}
    serve_cfg = platforms.get("serve") or {}
    serve_url = os.environ.get("XIHE_SERVE_URL") or serve_cfg.get("url") or "http://127.0.0.1:7788"
    adapter = create_adapter(platform, pcfg)
    if adapter is None:
        raise SystemExit(f"unknown platform: {platform}")
    bridge = bridge_cls(adapter, serve_url, token=serve_cfg.get("token"))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    stop = {"loop": loop}

    def _sig(*_):
        loop.call_soon_threadsafe(stop["loop"].stop)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _sig)
        except (NotImplementedError, RuntimeError):
            pass  # Windows
    try:
        loop.run_until_complete(bridge.run())
    finally:
        loop.close()
