"""Delivery infrastructure — outbound channels to chats.

The routing backbone for agent-initiated sends (tools: send_message /
send_image / send_file; scheduler cron delivery). Delivery CONSUMERS
register themselves: the serve hub registers its conversation channel at
boot, platform bridges register on attach — whoever can carry a message to
a chat owns the registration. Callers (the send tools) only know
"deliver(chat_id, kind, payload)" and never who registered what.

Routing: conv_bindings (channel, chat_id) names the channel that owns a
chat; unbound chats fall back to the sole registered channel (the
single-endpoint case — e.g. the gateway-only era and tests). No channel →
explicit failure surfaced to the caller.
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


def unregister_channel(name: str) -> None:
    with _channels_lock:
        _channels.pop(str(name), None)


def has_channel() -> bool:
    with _channels_lock:
        return bool(_channels)


def channel_supports_media() -> bool:
    with _channels_lock:
        return any(bool(getattr(c, "supports_media", False))
                   for c in _channels.values())


def channel_for_chat(chat_id: str):
    """The channel that owns a chat: a conv_bindings entry under
    (channel-name, chat_id) names the owner; unbound chats fall back to the
    sole registered channel. None when nothing can deliver."""
    from core.session import conv_bindings
    with _channels_lock:
        names = list(_channels.keys())
        for name in names:
            if conv_bindings.get_binding(name, str(chat_id)):
                return _channels[name]
        if len(names) == 1:
            return _channels[names[0]]
        return None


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
    "image": ("send_image", ("image_path", "caption")),
    "document": ("send_document", ("file_path", "caption")),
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


def deliver(chat_id: str, kind: str, **payload):
    """Deliver to a chat through its owning channel. Blocking (meant for
    sync tool handlers / scheduler threads — crosses to the channel's async
    send via run_via_loop). Returns (ok, error)."""
    channel = channel_for_chat(chat_id)
    if channel is None:
        return False, "No delivery channel available for this chat"
    return _deliver_via(channel, chat_id, kind, **payload)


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
    """Deliver to a conversation's CURRENT chat — the address of the chat
    the turn is running in, resolved from the conversation itself:

    - a conv_bindings entry pointing at this session_key names the owning
      channel (platform) and that chat's id — the bridge that bound it
      carries the delivery;
    - no binding → the conversation is native to the hub's own endpoint
      (serve/desktop): the "serve" channel handles it, addressing the
      conversation by session_key.

    This is the ONLY address resolution for agent-initiated sends — tools
    never carry a chat_id; the binding table is the single source of
    "which chat is this conversation happening in"."""
    from core.session import conv_bindings
    with _channels_lock:
        channels = dict(_channels)
    row = conv_bindings.find_binding_by_session(session_key)
    if row is not None:
        channel = channels.get(row["platform"])
        if channel is None:
            return False, (f"the channel owning this conversation "
                           f"({row['platform']}) is not connected")
        return _deliver_via(channel, str(row["chat_id"]), kind, **payload)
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
