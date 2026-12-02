"""Serve-side delivery channels — the hub's entries in the delivery registry.

One channel per outbound face the HUB itself owns:
- DesktopChannel: conversations native to serve's own endpoint (desktop /
  CLI / cron hub-native) — lands the message in the conversation and
  broadcasts over every live WS.
- BridgeChannel: a platform bridge's execution proxy INSIDE the hub — a
  send becomes a `deliver` frame on the bridge's WS link; the bridge
  process performs the actual platform send.

Both implement the delivery channel contract (send / send_image /
send_document / send_card; supports_media). The bridge-side counterparts
(gateway/bridge.py) are the other END of the frame protocol, in the other
process — no shared base class across that boundary, only the shared kind
table (core.protocols.delivery.kind_dispatch).
"""
import asyncio
import logging
from pathlib import Path

from core.session import message_store, session_store

logger = logging.getLogger(__name__)


class DesktopChannel:
    """The hub's own-endpoint channel: cron results, agent-initiated sends
    and file pushes land in the conversation natively. Registered under
    both "serve" (the conversation platform name) and "desktop" (the
    legacy cron-target alias).

    Durable-first: the row is APPENDED to the conversation first —
    persistence IS the delivery contract. The live WS event is a
    best-effort bonus broadcast to every connected desktop client (they
    are app-level connections multiplexing all conversations); each
    client routes by session_key.
    """

    def __init__(self, app):
        self._app = app

    # The desktop channel CAN carry media: send_image/send_file land the
    # file as an attachments-bearing assistant row — the chat panel renders
    # the image inline from its local path.
    supports_media = True

    async def send(self, conv_id: str, message: str) -> bool:
        def _persist():
            session_key = str(conv_id)
            entry = session_store.get_entry(session_key)
            if entry is None:
                return False  # unknown conversation — nothing to land on
            message_store.append_message(entry.session_id, "assistant", message)
            return True

        loop = asyncio.get_running_loop()
        ok = await loop.run_in_executor(None, _persist)
        if not ok:
            return False
        for ws in list(self._app._live_sockets):
            await self._app._safe_send(ws, {
                "type": "cron_result", "session_key": str(conv_id),
                "text": message,
            })
        return True

    async def send_image(self, conv_id: str, image_path: str,
                         caption: "str | None" = None) -> bool:
        return await self._push_attachment(conv_id, image_path, caption,
                                           kind="image")

    async def send_document(self, conv_id: str, file_path: str,
                            caption: "str | None" = None) -> bool:
        return await self._push_attachment(conv_id, file_path, caption,
                                           kind="file")

    async def _push_attachment(self, conv_id: str, path: str,
                               caption: "str | None", kind: str) -> bool:
        """Durable-first like send(): the attachment row lands in the
        conversation, then every live client gets an assistant_push event
        (the chat panel renders images from the local path)."""
        def _persist():
            session_key = str(conv_id)
            entry = session_store.get_entry(session_key)
            if entry is None:
                return False
            mid = message_store.append_message_with_attachments(
                session_key, "assistant", caption or "",
                [{"name": Path(path).name, "path": str(path), "kind": kind}])
            return mid is not None

        loop = asyncio.get_running_loop()
        ok = await loop.run_in_executor(None, _persist)
        if not ok:
            return False
        for ws in list(self._app._live_sockets):
            await self._app._safe_send(ws, {
                "type": "assistant_push", "session_key": str(conv_id),
                "kind": kind, "path": str(path),
                "caption": caption or "",
            })
        return True


class BridgeChannel:
    """A platform bridge's delivery proxy inside the hub: a send becomes a
    `deliver` frame on the bridge's WS link; the bridge process performs
    the actual platform send. Frame fields come from delivery's kind
    table — they are the payload names, by construction."""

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

    async def send(self, chat_id, message, reply_to_msg_id=None):
        return await self._frame(chat_id, "text", message=message)

    async def send_image(self, chat_id, image_path, caption=None,
                         reply_to_msg_id=None):
        return await self._frame(chat_id, "image", image_path=image_path,
                                 caption=caption)

    async def send_document(self, chat_id, file_path, caption=None,
                            reply_to_msg_id=None):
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
        return await self._app._safe_send(target, {
            "type": "deliver_card", "chat_id": str(chat_id),
            "card": card})
