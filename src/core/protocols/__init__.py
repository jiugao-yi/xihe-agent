"""Serve protocol — the client half of the hub contract.

Frame codec, dual-channel connect/reconnect, probe. Shared by every
endpoint (CLI client, platform bridges); imports no endpoint — the
protocol is neutral ground between the hub (serve/) and its clients.
"""
from core.protocols.delivery import (register_channel,
    unregister_channel, deliver, deliver_to_chat, deliver_to_conversation,
    channel_for_chat, kind_dispatch, set_loop, has_channel,
    channel_supports_media, run_via_loop)
from core.protocols.serve_client import (encode_frame, send_frame, probe,
                                         connect, reconnect_loop, ws_url)
