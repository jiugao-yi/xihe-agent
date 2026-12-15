"""Media send tools — the agent's delivery face for rich-media output
(send_image / send_file).

The ONLY real scenario: the turn's deliverable is a file/image and the
conversation's channel can carry it — the tools deliver to the CURRENT
conversation, address-free. Which chats that is gets resolved inside
delivery (all bound endpoints + the hub face) — the model never sees,
holds, or guesses an address. Plain-text replies are the turn result
itself; there is no send_message (double-delivery of text).
"""
import logging
from pathlib import Path

from core.protocols import delivery
from tools import registry, tool_result, tool_error

logger = logging.getLogger(__name__)


def _check_media_send() -> bool:
    return delivery.channel_supports_media()


def _resolve_path(value: str, parent_agent=None) -> str | None:
    """Local paths resolve against the agent base dir (absolute/URL pass
    through); None = not found. Unbound fallback = default workspace — never
    the process cwd (an accident of who started the process)."""
    if value.startswith(("http://", "https://")):
        return value
    from core.support.paths import resolve_path
    p = resolve_path(value, parent_agent)
    if not p.exists():
        return None
    return str(p)


def _send_image(args: dict, **kw) -> str:
    context = kw.get("context", {}) or {}
    session_key = context.get("session_key", "")
    image_path = args.get("image_path", "")
    caption = args.get("caption", "")

    if not image_path:
        return tool_error("image_path is required")
    resolved = _resolve_path(image_path, kw.get("parent_agent"))
    if resolved is None:
        return tool_error(f"File not found: {image_path}")
    image_path = resolved
    if not session_key:
        return tool_error("conversation context missing (session_key)")

    # turn_id rides automatically: delivery injects it from session_ctx so
    # the pushed row lands inside the calling turn (history-fold integrity).
    ok, error = delivery.deliver_to_conversation(
        session_key, "image", image_path=image_path, caption=caption)
    if not ok:
        return tool_error(f"Failed to send image: {error}")
    logger.info("Image delivered to conversation %s: %s", session_key, image_path)
    # _delivery rides the result JSON so rewrite_messages strips it into
    # meta.deliveries (render-side record — the model's API view is cleaned
    # by the same strip, see message_store).
    return tool_result(success=True, image_path=image_path,
                       _delivery={"kind": "image", "path": image_path,
                                  "caption": caption})


def _send_file(args: dict, **kw) -> str:
    context = kw.get("context", {}) or {}
    session_key = context.get("session_key", "")
    file_path = args.get("file_path", "")
    caption = args.get("caption", "")

    if not file_path:
        return tool_error("file_path is required")
    resolved = _resolve_path(file_path, kw.get("parent_agent"))
    if resolved is None:
        return tool_error(f"File not found: {file_path}")
    file_path = resolved
    if not session_key:
        return tool_error("conversation context missing (session_key)")

    ok, error = delivery.deliver_to_conversation(
        session_key, "document", file_path=file_path, caption=caption)
    if not ok:
        return tool_error(f"Failed to send file: {error}")
    return tool_result(success=True, file_path=file_path,
                       _delivery={"kind": "document", "path": file_path,
                                  "caption": caption})


registry.register(
    name="send_image",
    schema={
        "type": "function",
        "function": {
            "name": "send_image",
            "description": (
                "Deliver an image to the CURRENT conversation. "
                "Supports local file paths or URLs."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "image_path": {
                        "type": "string",
                        "description": "Local file path or URL of the image to send"
                    },
                    "caption": {
                        "type": "string",
                        "description": "Optional caption for the image"
                    },
                },
                "required": ["image_path"],
            },
        },
    },
    handler=lambda args, **kw: _send_image(args, **kw),
    path_params=("image_path",),
    check_fn=_check_media_send,
    toolset="communication",
    subagent_blocked=True,
)

registry.register(
    name="send_file",
    schema={
        "type": "function",
        "function": {
            "name": "send_file",
            "description": (
                "Deliver a local file (document/archive/office doc/audio/video/any "
                "non-image file) to the CURRENT conversation as an attachment. "
                "For images prefer send_image (inline preview); for rendered "
                "charts/diagrams prefer image_render + send_image."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "Absolute or cwd-relative path of the local file to send"
                    },
                    "caption": {
                        "type": "string",
                        "description": "Optional caption / one-line description of the file"
                    },
                },
                "required": ["file_path"],
            },
        },
    },
    handler=lambda args, **kw: _send_file(args, **kw),
    path_params=("file_path",),
    check_fn=_check_media_send,
    toolset="communication",
    subagent_blocked=True,
)
