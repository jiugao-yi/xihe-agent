"""Serve-side delivery channels — the hub's entries in the delivery registry.

One channel per outbound face the HUB itself owns:
- DesktopChannel: conversations native to serve's own endpoint (desktop /
  CLI / cron hub-native) — routes into the inbound sink (serve.inbound),
  which persists the row and broadcasts to live clients.
- BridgeChannel: a platform bridge's execution proxy INSIDE the hub — a
  send becomes a `deliver` frame on the bridge's WS link; the bridge
  process performs the actual platform send.

Both are PROTOCOL TRANSLATORS ONLY — neither touches the message store.
Hub-native persistence (row shapes, turn attribution) lives in
serve.inbound; a bridge's platform persists on its own server. Both
implement the delivery channel contract via the shared ``DeliveryChannel``
base (send / send_image / send_document / send_card; supports_media). The
bridge-side counterparts (gateway/bridge.py) are the other END of the
frame protocol, in the other process — no shared base class across that
boundary, only the shared kind table (core.protocols.delivery.kind_dispatch).
"""
import asyncio
import logging

logger = logging.getLogger(__name__)


class DeliveryChannel:
    """Base for the hub's outbound delivery faces.

    The contract (what the delivery registry and the send tools rely on):
    ``send / send_image / send_document`` keyed by kind_dispatch's payload
    table, ``send_card`` for interactive cards, ``supports_media`` as the
    media-capability declaration feeding send-tool check_fn gating.

    ``turn_id`` rides every send signature — injected by the delivery layer
    (session_ctx) so hub-native persistence can attribute pushed rows to
    the calling turn; protocol-translator channels (bridge) forward or drop
    it, persistence channels land it. ``send_card`` is deliberately NOT on
    the base: scheduler's capability probe is hasattr-based, a base default
    would make every channel claim card support it doesn't have.
    Subclasses stay pure translators of their face: no storage imports,
    no row shapes."""

    supports_media = False

    async def send(self, chat_id, message, **kw) -> bool:
        raise NotImplementedError

    async def send_image(self, chat_id, image_path, caption=None, **kw) -> bool:
        raise NotImplementedError

    async def send_document(self, chat_id, file_path, caption=None, **kw) -> bool:
        raise NotImplementedError



class DesktopChannel(DeliveryChannel):
    """The hub's own-endpoint channel: cron results, agent-initiated sends
    and file pushes route into serve.inbound — the sink persists the row
    (durable-first: persistence IS the delivery contract) and broadcasts a
    live event to every connected desktop client (best-effort bonus; each
    client routes by session_key).

    Registered under both "serve" (the conversation platform name) and
    "desktop" (the legacy cron-target alias)."""

    def __init__(self, app):
        self._app = app

    # The desktop channel CAN carry media: send_image/send_file land as
    # attachments-bearing assistant rows (the chat panel renders images
    # inline from their local path).
    supports_media = True

    async def send(self, conv_id: str, message: str,
                   turn_id: "str | None" = None) -> bool:
        # cron text result: persist + broadcast. The result row must land in
        # the conversation (cron/output holds the raw file, but the user reads
        # the chat) — a disconnected client's replay then finds the row in
        # history; live clients get the fanout event. (0082 review: dropping
        # persistence made replayed events the only copy, and the replay
        # guard ate those too.)
        from serve import inbound
        return await inbound.land_text(self._app, str(conv_id), message,
                                       turn_id=turn_id or "")

    async def send_image(self, conv_id: str, image_path: str,
                         caption: "str | None" = None,
                         turn_id: "str | None" = None) -> bool:
        from serve import inbound
        return await inbound.land_attachment(
            self._app, str(conv_id), "image", image_path,
            caption or "", turn_id=turn_id or "")

    async def send_document(self, conv_id: str, file_path: str,
                            caption: "str | None" = None,
                            turn_id: "str | None" = None) -> bool:
        from serve import inbound
        return await inbound.land_attachment(
            self._app, str(conv_id), "document", file_path,
            caption or "", turn_id=turn_id or "")


class BridgeChannel(DeliveryChannel):
    """A platform bridge's delivery proxy inside the hub: a send becomes a
    `deliver` frame on the bridge's WS link; the bridge process performs the
    actual platform send. Frame fields come from delivery's kind table —
    they are the payload names, by construction."""

    def __init__(self, app, name: str, media: bool):
        self._app = app
        self._name = name
        self.supports_media = media  # the bridge's own declaration

    async def _frame(self, chat_id, kind: str, **payload) -> bool:
        from core.protocols import delivery
        _, arg_names = delivery.kind_dispatch(kind)
        frame = {"type": "deliver", "kind": kind}
        frame.update({k: payload[k] for k in arg_names if k in payload})
        target = self._app._bridge_links.get(self._name)
        if target is None or target.closed:
            logger.warning("deliver to %s: bridge %s not connected",
                           chat_id, self._name)
            return False
        frame["chat_id"] = str(chat_id)
        return await self._app._safe_send(target, frame)

    async def send(self, chat_id, message, reply_to_msg_id=None,
                   turn_id=None):
        return await self._frame(chat_id, "text", message=message)

    async def send_image(self, chat_id, image_path, caption=None,
                         reply_to_msg_id=None, turn_id=None):
        return await self._frame(chat_id, "image", image_path=image_path,
                                 caption=caption)

    async def send_document(self, chat_id, file_path, caption=None,
                            reply_to_msg_id=None, turn_id=None):
        return await self._frame(chat_id, "document", file_path=file_path,
                                 caption=caption)

    async def send_card(self, chat_id, card):
        # Interactive cards (approval/clarify) are their own frame —
        # not a _KIND_METHOD delivery kind (those are one-way
        # deliverables; cards carry a click-back contract).
        target = self._app._bridge_links.get(self._name)
        if target is None or target.closed:
            logger.warning("card to %s: bridge %s not connected",
                           chat_id, self._name)
            return False
        frame = {"type": "deliver_card", "chat_id": str(chat_id), "card": card}
        return await self._app._safe_send(target, frame)
