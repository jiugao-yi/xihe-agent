"""WS /control — the command plane of the serve protocol.

Channel split (CQRS-shaped): /stream carries session-affine event flow
(subscription + turn timelines + approval-card answers), /control carries
commands — turn starts, interrupts, steers, and the whole bridge protocol.
Commands are independent request-shaped frames; no in-stream ordering
requirement, so they live apart from the event flow they trigger.

The bridge blocks moved here from ChatMixin verbatim (delivery-channel
registration, backlog, bridge_send routing) — bridge semantics are control-
plane concerns; only their RESULTING events belong on /stream.
"""
import asyncio
import json
import logging

from aiohttp import web

from core.session import session_store

logger = logging.getLogger(__name__)


def add_routes(router, app):
    router.add_get("/control", app.control)


class ControlMixin:
    """Mixin into ServeApp — the /control WS endpoint. Shares ServeApp state
    (bridge links, subscribers, turn locks) with ChatMixin; only the command
    entry lives here."""

    async def control(self, request):
        ws = web.WebSocketResponse(heartbeat=60)
        await ws.prepare(request)
        await self._safe_send(ws, {
            "type": "hello", "version": self.version, "mode": "control",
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

    # ---- interrupt / steer (session_key direct) -------------------------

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

    # ---- bridge protocol (moved from ChatMixin) --------------------------

    def _register_bridge(self, ws, cmd) -> None:
        """A platform bridge identified itself on the control link. Remember
        the link (event fan-out and deliver frames use it); the bridge
        re-sends bridge_attach on every reconnect."""
        platform = str(cmd.get("platform") or "")
        bot = str(cmd.get("bot") or platform)
        self._bridge_links: dict[str, object] = getattr(self, "_bridge_links", {})
        self._bridge_links[platform] = ws
        self._ws_platform: dict[int, str] = getattr(self, "_ws_platform", {})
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
        # Flush events that landed while this bridge's link was down — a
        # reconnect must not lose the chat's pending deliverables (the
        # platform user is waiting on an answer that already finished).
        backlog = getattr(self, "_bridge_backlog", None)
        if backlog:
            pending = list(backlog.items())
            backlog.clear()
            for key, events in pending:
                if ws.closed:
                    for ev in events:
                        backlog.setdefault(key, []).append(ev)
                    break
                logger.info("serve: flushing %d backlog events for %s to bridge %s",
                            len(events), key, platform)
                for ev in events:
                    asyncio.ensure_future(self._safe_send(ws, ev))

    def _bridge_backlog_add(self, session_key: str, ev: dict) -> None:
        """Queue a terminal event for a conversation whose bridge was not
        subscribed when the turn settled. Bounded: only complete/error
        (deliverables), and one event per key (a newer terminal supersedes)."""
        self._bridge_backlog: dict[str, list] = getattr(self, "_bridge_backlog", {})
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

        # If the bridge's stream link isn't subscribed for this conv yet (new
        # binding since its last connect), ask it to attach and wait for the
        # subscription to land — the turn's first event (turn_start) must not
        # fan out into the void.
        if not self._subscribers.get(session_key):
            await self._safe_send(ws, {
                "type": "subscribe", "session_key": session_key})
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
