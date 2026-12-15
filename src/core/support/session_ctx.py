"""Session-key binding for the current dispatch.

The agent loop sets this before every tool call so affinity tools (the
browser lease) can attribute ops to a conversation without threading kwargs
through every handler. Thread-isolated: pool workers each set their own value
at task start, and reused threads are overwritten before every dispatch.
"""
import contextvars

_current_session: contextvars.ContextVar[str] = contextvars.ContextVar(
    "current_session_key", default="")
_current_turn: contextvars.ContextVar[str] = contextvars.ContextVar(
    "current_turn_id", default="")


def set_current_session(session_key: str, turn_id: str = "") -> None:
    _current_session.set(session_key or "")
    _current_turn.set(turn_id or "")


def current_session_key() -> str:
    return _current_session.get()


def current_turn_id() -> str:
    """The running turn's id — lets delivery-channel persistence stamp
    pushed rows into the caller's turn (otherwise they land turn_id-less
    and split the history fold into a spurious second bubble)."""
    return _current_turn.get()
