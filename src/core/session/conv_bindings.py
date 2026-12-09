"""conv_bindings — endpoint chat_id → session_key routing.

Passive endpoints (wecom/feishu chats) can only be addressed by their
platform-local chat_id, and a user may re-point a chat at any conversation
(/bind). This is the single translation layer those endpoints go through;
conversational endpoints (desktop conv, CLI) address conversations directly
and never touch this table.
"""
from core.session._base import get_db
from core.session._types import _now


def get_binding(platform: str, chat_id: str) -> str | None:
    """The session_key this chat is routed to, or None (natural derivation)."""
    row = get_db().execute(
        "SELECT session_key FROM conv_bindings WHERE platform = ? AND chat_id = ?",
        (platform, chat_id)).fetchone()
    return row["session_key"] if row else None


def set_binding(platform: str, chat_id: str, session_key: str | None) -> None:
    """Point a chat at a conversation (None/empty = unbind, natural derivation)."""
    if not session_key:
        get_db().execute(
            "DELETE FROM conv_bindings WHERE platform = ? AND chat_id = ?",
            (platform, chat_id))
        get_db().commit()
        return
    now = _now()
    get_db().execute(
        "INSERT INTO conv_bindings (chat_id, platform, session_key, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(platform, chat_id) DO UPDATE SET "
        "session_key=excluded.session_key, updated_at=excluded.updated_at",
        (chat_id, platform, session_key, now, now))
    get_db().commit()


def list_bindings(platform: str | None = None) -> list[dict]:
    """All bindings (optionally one platform) — for status display and
    bidirectional visibility ("this chat is bound to conversation X")."""
    if platform:
        rows = get_db().execute(
            "SELECT chat_id, platform, session_key, updated_at FROM conv_bindings "
            "WHERE platform = ? ORDER BY updated_at DESC", (platform,)).fetchall()
    else:
        rows = get_db().execute(
            "SELECT chat_id, platform, session_key, updated_at FROM conv_bindings "
            "ORDER BY updated_at DESC").fetchall()
    return [dict(r) for r in rows]


def find_binding_by_session(session_key: str) -> dict | None:
    """The binding row (chat_id, platform) whose conversation IS this
    session_key — delivery's "which chat is this conversation in" lookup."""
    row = get_db().execute(
        "SELECT chat_id, platform, session_key FROM conv_bindings "
        "WHERE session_key = ? LIMIT 1",
        (session_key,)).fetchone()
    return dict(row) if row else None


def find_bindings_by_session(session_key: str) -> list[dict]:
    """ALL binding rows (chat_id, platform) pointing at this session_key —
    a conversation can be bound to several endpoint chats simultaneously;
    cron result fan-out delivers to each one."""
    rows = get_db().execute(
        "SELECT chat_id, platform, session_key FROM conv_bindings "
        "WHERE session_key = ?",
        (session_key,)).fetchall()
    return [dict(r) for r in rows]
