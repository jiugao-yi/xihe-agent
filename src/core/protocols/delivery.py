"""Delivery infrastructure — outbound channels to chats.

The routing backbone for agent-initiated sends (tools: send_image /
send_file; scheduler cron delivery). Delivery CONSUMERS register
themselves: the serve hub registers its conversation channel at boot,
platform bridges register on attach — whoever can carry a message to a
chat owns the registration. Callers never know who registered what.

Routing entry points:
- deliver_to_conversation: session-keyed, ALL endpoints (serve face +
  every binding) — the tool face;
- deliver_to_chat: explicit (platform, chat_id) — cron's fixed targets.
"""
import asyncio
import logging
import threading

logger = logging.getLogger(__name__)

_channels_lock = threading.Lock()
_channels: dict[str, object] = {}

# The event loop delivery crosses from (tool worker threads / scheduler
# threads). set by the process that owns the loop (serve startup).
_main_loop: asyncio.AbstractEventLoop | None = None


def set_loop(loop) -> None:
    global _main_loop
    _main_loop = loop


def register_channel(name: str, channel) -> None:
    """Register a delivery channel under a routing name (the endpoint's
    platform namespace). Bridges register on attach; serve registers its
    conversation channel at boot. Re-registration replaces (reconnect)."""
    with _channels_lock:
        _channels[str(name)] = channel


def channel_supports_media() -> bool:
    with _channels_lock:
        return any(bool(getattr(c, "supports_media", False))
                   for c in _channels.values())


def run_via_loop(coro, timeout: float = 30.0):
    """Run an async coroutine from a sync worker thread via the main event
    loop (the one set_loop registered; a running loop in the current thread
    as fallback). The single cross-thread bridge — the send tools and the
    scheduler share this one."""
    loop = _main_loop
    if loop is not None and loop.is_running():
        return asyncio.run_coroutine_threadsafe(coro, loop).result(
            timeout=timeout)
    try:
        current = asyncio.get_running_loop()
    except RuntimeError:
        current = None
    if current is not None and current.is_running():
        return asyncio.run_coroutine_threadsafe(coro, current).result(
            timeout=timeout)
    return asyncio.run(coro)


_KIND_METHOD = {
    "text": ("send", ("message",)),
    "image": ("send_image", ("image_path", "caption", "turn_id")),
    "document": ("send_document", ("file_path", "caption", "turn_id")),
}


def kind_dispatch(kind: str):
    """The single kind→(method, payload-fields) table. The delivery contract
    (tools), the bridge protocol encoder (serve BridgeChannel) and the
    decoder (gateway Bridge._deliver) all read THIS table — frame fields are
    the payload names, by construction."""
    try:
        return _KIND_METHOD[kind]
    except KeyError:
        raise ValueError(f"unknown deliver kind {kind!r}") from None


def deliver_to_chat(platform: str, chat_id: str, kind: str, **payload):
    """Deliver to an explicitly addressed (platform, chat_id) — cron's
    delivery targets. Routes by the platform's registered channel name.
    Returns (ok, error)."""
    with _channels_lock:
        channel = _channels.get(str(platform))
    if channel is None:
        return False, f"No channel registered for '{platform}'"
    return _deliver_via(channel, str(chat_id), kind, **payload)


def deliver_to_conversation(session_key: str, kind: str, **payload):
    """Deliver to a conversation's CURRENT chats — ALL endpoints bound to
    it, resolved from the conversation itself:

    - every conv_bindings entry under this session_key names an owning
      channel (platform) and that chat's id — each bound bridge carries
      the delivery to its platform (same multi-endpoint semantics as the
      turn-event fanout: text replies reach every bound chat, so pushed
      media must too);
    - no binding → the conversation is native to the hub's own endpoint
      (serve/desktop): the "serve" channel handles it, addressing the
      conversation by session_key.

    This is the ONLY address resolution for agent-initiated sends — tools
    never carry a chat_id; the binding table is the single source of
    "which chats is this conversation happening in".

    turn_id is injected HERE (from session_ctx) so every channel lands
    pushed rows inside the calling turn without knowing turn attribution
    exists — a channel signature never carries it."""
    from core.session import conv_bindings
    from core.support.session_ctx import current_turn_id
    payload.setdefault("turn_id", current_turn_id())
    with _channels_lock:
        channels = dict(_channels)
    # Targets = the hub's own serve face PLUS every bound endpoint (same
    # semantics as cron's _conversation_targets): the conversation runs ON
    # the hub, so its desktop/CLI view must always see pushed deliverables —
    # a wecom binding must not starve it (observed: chart pushed to wecom
    # only, desktop history/live never saw it).
    targets = [{"platform": "serve", "chat_id": str(session_key)}]
    for row in conv_bindings.find_bindings_by_session(session_key):
        targets.append({"platform": row["platform"],
                        "chat_id": str(row["chat_id"])})
    seen, ordered = set(), []
    for t in targets:
        k = (t["platform"], t["chat_id"])
        if k not in seen:
            seen.add(k)
            ordered.append(t)
    if len(ordered) > 1 or any(t["platform"] != "serve" for t in ordered):
        failures = []
        delivered = False
        for t in ordered:
            channel = channels.get(t["platform"])
            if channel is None:
                failures.append(f"{t['platform']} not connected")
                continue
            ok, err = _deliver_via(channel, t["chat_id"], kind, **payload)
            if ok:
                delivered = True
            else:
                failures.append(f"{t['platform']}: {err}")
        if not delivered and failures:
            return False, "; ".join(failures)
        # Partial delivery (some endpoints up, some down) counts as ok —
        # same policy as cron's multi-target push (failures logged, the
        # run succeeds). Caller-visible error text only when NOTHING landed.
        return True, None
    channel = channels.get("serve")
    if channel is None:
        return False, "No delivery channel available for this conversation"
    return _deliver_via(channel, session_key, kind, **payload)


def _deliver_card(channel, chat_id: str, card: dict):
    """Send an interactive card through a channel that supports cards
    (bridge channels carry a `deliver_card` frame to the platform).
    Returns (ok, error)."""
    method = getattr(channel, "send_card", None)
    if method is None:
        return False, "channel does not support cards"
    try:
        result = run_via_loop(method(chat_id, card))
        ok = bool(result) if result is not None else True
        return ok, None if ok else (getattr(result, "error", None) or
                                    "channel reported failure")
    except Exception as e:
        logger.exception("card delivery to %s failed", chat_id)
        return False, str(e)


def _deliver_via(channel, chat_id: str, kind: str, **payload):
    method_name, arg_names = kind_dispatch(kind)
    method = getattr(channel, method_name, None)
    if method is None:
        return False, f"Current endpoint does not support sending {kind}"

    try:
        coro = method(chat_id, **{k: payload[k] for k in arg_names
                                  if k in payload})
        result = run_via_loop(coro)
        ok = bool(result) if result is not None else True
        return ok, None if ok else (getattr(result, "error", None) or
                                    "channel reported failure")
    except Exception as e:
        logger.exception("delivery to %s (%s) failed", chat_id, kind)
        return False, str(e)
