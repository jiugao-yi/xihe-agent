"""Inbound delivery sink — live notification face for hub-native deliveries.

Push persistence lives in the CONVERSATION STREAM: send_image/send_file are
tool calls, so their rows (and meta.deliveries — the render-side record the
history fold turns into bubble attachments) persist through the agent loop's
normal rewrite path. Nothing lands here.

What remains: the best-effort LIVE broadcast — fanout events (per-key
subscribers, seq'd, replay-ring backed) so open conversations show the
delivered media immediately instead of waiting for a refetch. The bridge
channel ignores these event types (its platform delivery rides the
deliver-frame path), so no double-push.
"""

import asyncio
import logging

from core.session import message_store, session_store

logger = logging.getLogger(__name__)


def _persist_text(session_key: str, message: str) -> bool:
    entry = session_store.get_entry(str(session_key))
    if entry is None:
        return False  # unknown conversation — nothing to land on
    message_store.append_message(entry.session_id, "assistant", message)
    return True


async def broadcast_text(app, session_key: str, text: str) -> None:
    """Live cron-result notification — fanout (subscribed streams, replay
    ring) PLUS every app-level WS: a conversation listed in the sidebar but
    never opened this session has no subscriber, yet the user still needs
    the completion notification. Persistence (land_text) is the durable
    contract; this is the live surface."""
    ev = {"type": "cron_result", "session_key": str(session_key),
          "text": text}
    await app._fanout(str(session_key), ev)
    await _notify_all_apps(app, ev, str(session_key))


async def broadcast_attachment(app, session_key: str, kind: str, path: str,
                               caption: str) -> None:
    ev = {"type": "assistant_push", "session_key": str(session_key),
          "kind": kind, "path": str(path),
          "caption": caption or ""}
    await app._fanout(str(session_key), ev)
    await _notify_all_apps(app, ev, str(session_key))


async def _notify_all_apps(app, ev: dict, session_key: str = "") -> None:
    """App-level delivery for notification-type events: every connected
    desktop client gets a copy even without a subscription for this key.
    Sockets already subscribed to the key get the precise fanout copy —
    sending them this copy too made the LIVE path deliver twice (replay
    dedup only covers reconnects), doubling assistant_push attachments."""
    subs = app._subscribers.get(session_key, set()) if session_key else set()
    for ws in list(getattr(app, "_app_sockets", set())):
        if ws in subs:
            continue
        await app._safe_send(ws, dict(ev))


async def land_text(app, session_key: str, message: str,
                    turn_id: str = "") -> bool:
    """persist + broadcast for cron text results. The row lands in the
    conversation (messages = user/agent stream — a cron result is the job's
    REPLY to the user, same standing as an agent reply), then the live event
    rides the fanout. (0082 review finding: broadcast-only + replay guard
    made disconnected clients lose the result entirely.)"""
    loop = asyncio.get_running_loop()
    ok = await loop.run_in_executor(
        None, _persist_text, str(session_key), message)
    if not ok:
        return False
    await broadcast_text(app, session_key, message)
    return True


async def land_attachment(app, session_key: str, kind: str, path: str,
                          caption: str, turn_id: str = "") -> bool:
    """Broadcast-only now — persistence is the tool-row's meta.deliveries
    (written by rewrite_messages from the handler's _delivery marker). The
    turn_id parameter remains in the channel contract (BridgeChannel forwards
    whatever the delivery layer injects) but is not consumed here."""
    await broadcast_attachment(app, session_key, kind, path, caption)
    return True
