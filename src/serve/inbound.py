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

import logging

logger = logging.getLogger(__name__)


async def broadcast_text(app, session_key: str, text: str) -> None:
    """Best-effort live refresh — rides the turn-event fanout (per-key
    subscribers, seq'd, replay-ring backed): a desktop client that re-attaches
    after a disconnect gets the pushed event replayed like any other event.
    Durable truth for cron results is cron/output/ (per-job markdown files);
    the conversation bubble is a courtesy copy."""
    await app._fanout(str(session_key), {
        "type": "cron_result", "session_key": str(session_key),
        "text": text,
    })


async def broadcast_attachment(app, session_key: str, kind: str, path: str,
                               caption: str) -> None:
    await app._fanout(str(session_key), {
        "type": "assistant_push", "session_key": str(session_key),
        "kind": kind, "path": str(path),
        "caption": caption or "",
    })


async def land_attachment(app, session_key: str, kind: str, path: str,
                          caption: str, turn_id: str = "") -> bool:
    """Broadcast-only now — persistence is the tool-row's meta.deliveries
    (written by rewrite_messages from the handler's _delivery marker). The
    turn_id parameter remains in the channel contract (BridgeChannel forwards
    whatever the delivery layer injects) but is not consumed here."""
    await broadcast_attachment(app, session_key, kind, path, caption)
    return True
