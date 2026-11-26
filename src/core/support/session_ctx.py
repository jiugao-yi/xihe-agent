"""Session-key binding for the current dispatch.

The agent loop sets this before every tool call so affinity tools (the
browser lease) can attribute ops to a conversation without threading kwargs
through every handler. Thread-isolated: pool workers each set their own value
at task start, and reused threads are overwritten before every dispatch.
"""
import contextvars

_current_session: contextvars.ContextVar[str] = contextvars.ContextVar(
    "current_session_key", default="")


def set_current_session(session_key: str) -> None:
    _current_session.set(session_key or "")


def current_session_key() -> str:
    return _current_session.get()
