"""sessions - rounds, reset, titles, model overrides, deletion."""
import json
import logging
import uuid
from datetime import datetime
from typing import Optional

from core.session._base import get_db
from core.session._types import (SessionSource, SessionEntry, build_session_key,
                                 load_reset_policy, _now, _now_dt)

logger = logging.getLogger(__name__)


def build_key(source: SessionSource) -> str:
    """Build a deterministic session key from a SessionSource."""
    session_cfg = get_db().config.get("session", {}) or {}
    return build_session_key(
        source,
        group_sessions_per_user=session_cfg.get("group_sessions_per_user", True),
        thread_sessions_per_user=session_cfg.get("thread_sessions_per_user", False),
    )


def get_entry(session_key: str) -> Optional[SessionEntry]:
    """The SessionEntry for a key, or None."""
    row = get_db().execute(
        "SELECT session_key, session_id, platform, chat_id, user_id, chat_type, "
        "origin, was_auto_reset, auto_reset_reason, created_at, updated_at "
        "FROM sessions WHERE session_key = ?",
        (session_key,)).fetchone()
    if row is None:
        return None
    origin = None
    if row["origin"]:
        try:
            origin = SessionSource.from_dict(json.loads(row["origin"]))
        except (json.JSONDecodeError, KeyError):
            origin = SessionSource(platform=row["platform"] or "",
                                   chat_id=row["chat_id"] or "",
                                   user_id=row["user_id"],
                                   chat_type=row["chat_type"] or "dm")
    return SessionEntry(
        session_key=row["session_key"],
        session_id=row["session_id"],
        created_at=row["created_at"] or "",
        updated_at=row["updated_at"] or "",
        origin=origin,
        chat_type=row["chat_type"] or "dm",
        was_auto_reset=bool(row["was_auto_reset"]),
        auto_reset_reason=row["auto_reset_reason"])


def _key_for_sid(session_id: str) -> Optional[str]:
    """Reverse-lookup the owning session_key of a live session_id (message
    writes stamp the key so the transcript survives round switches)."""
    row = get_db().execute(
        "SELECT session_key FROM sessions WHERE session_id = ?",
        (session_id,)).fetchone()
    return row["session_key"] if row else None


def _save_entry(entry: SessionEntry) -> None:
    """Persist a SessionEntry.

    On conflict (reset creating a new round under the same key) only the
    round-scoped columns change — title/model belong to the conversation,
    not the round, and INSERT OR REPLACE here used to wipe them on every
    reset.
    """
    origin_json = json.dumps(entry.origin.to_dict(), ensure_ascii=False) if entry.origin else None
    get_db().execute(
        "INSERT INTO sessions "
        "(session_key, session_id, platform, chat_id, user_id, chat_type, "
        "origin, was_auto_reset, auto_reset_reason, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(session_key) DO UPDATE SET "
        "session_id=excluded.session_id, updated_at=excluded.updated_at, "
        "was_auto_reset=excluded.was_auto_reset, "
        "auto_reset_reason=excluded.auto_reset_reason",
        (
            entry.session_key, entry.session_id,
            entry.origin.platform if entry.origin else None,
            entry.origin.chat_id if entry.origin else None,
            entry.origin.user_id if entry.origin else None,
            entry.chat_type,
            origin_json,
            int(entry.was_auto_reset),
            entry.auto_reset_reason,
            entry.created_at, entry.updated_at,
        ),
    )
    get_db().commit()


def get_or_create_session(source: SessionSource) -> str:
    """Return session_id for source, creating a new one if expired or missing.

    The session_key is generated deterministically from source via build_session_key().
    """
    session_key = build_key(source)
    now = _now()
    now_dt = _now_dt()

    entry = get_entry(session_key)
    if entry:
        policy = load_reset_policy(
            get_db().config,
            platform=source.platform,
            chat_type=source.chat_type,
        )
        reset_reason = policy.should_reset(
            datetime.fromisoformat(entry.updated_at) if entry.updated_at else now_dt,
            now_dt,
        )
        if reset_reason:
            return _create_session(
                session_key, source,
                was_auto_reset=True, auto_reset_reason=reset_reason,
            )

        entry.updated_at = now
        get_db().execute(
            "UPDATE sessions SET updated_at = ? WHERE session_key = ?",
            (now, session_key),
        )
        get_db().commit()
        return entry.session_id

    return _create_session(session_key, source)


def _create_session(
    session_key: str,
    source: SessionSource,
    was_auto_reset: bool = False,
    auto_reset_reason: Optional[str] = None,
) -> str:
    session_id = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
    now = _now()
    prior_round = get_entry(session_key)

    entry = SessionEntry(
        session_key=session_key,
        session_id=session_id,
        created_at=now,
        updated_at=now,
        origin=source,
        chat_type=source.chat_type,
        was_auto_reset=was_auto_reset,
        auto_reset_reason=auto_reset_reason,
    )
    _save_entry(entry)
    if prior_round is not None:
        # Round switch (auto or manual reset): persist why, so the
        # transcript can label this boundary.
        get_db().execute(
            "INSERT OR REPLACE INTO reset_marks "
            "(session_id, session_key, reason, created_at) VALUES (?, ?, ?, ?)",
            (session_id, session_key, auto_reset_reason or "manual", now),
        )
        get_db().commit()
    return session_id


def reset_marks(session_key: str) -> dict[str, str]:
    """{session_id: reason} for every reset that created a round of this
    conversation — the per-boundary labels for transcript dividers."""
    rows = get_db().execute(
        "SELECT session_id, reason FROM reset_marks WHERE session_key = ?",
        (session_key,),
    ).fetchall()
    return {r["session_id"]: r["reason"] for r in rows}


def pending_auto_reset(source: SessionSource) -> Optional[str]:
    """The reset reason the NEXT get_or_create_session would apply, or
    None. Lets a caller flag an incoming round switch just before it
    happens (serve turn_start) using the same policy check instead of a
    copy of it."""
    entry = get_entry(build_key(source))
    if not entry:
        return None
    policy = load_reset_policy(
        get_db().config, platform=source.platform, chat_type=source.chat_type)
    updated = (datetime.fromisoformat(entry.updated_at)
               if entry.updated_at else _now_dt())
    return policy.should_reset(updated, _now_dt())


def reset_session(session_key: str) -> Optional[str]:
    """Force-create a new session for this key."""
    entry = get_entry(session_key)
    if not entry or not entry.origin:
        return None
    return _create_session(session_key, entry.origin)


def switch_session_for_rollback(session_key: str, from_id: str) -> int:
    """Switch to the session containing from_id and truncate from there.

    Used by resend/regenerate: if the target message is in a previous round
    (after a reset), we switch back to that round and clean up newer rounds.

    Returns the number of deleted rows.
    """
    from core.session import message_store

    entry = get_entry(session_key)
    if not entry:
        return 0

    # Find which session the target message belongs to
    row = get_db().execute(
        "SELECT session_id FROM messages WHERE id = ?",
        (from_id,),
    ).fetchone()
    if not row:
        logger.warning("switch_session_for_rollback: message %s not found", from_id)
        return 0
    target_session_id = row["session_id"]

    # If already in the target session, just truncate
    if target_session_id == entry.session_id:
        return message_store.truncate_messages_from(session_key, entry.session_id, from_id)

    # Find all rounds newer than target (to delete)
    newer_rounds = get_db().execute(
        "SELECT session_id FROM reset_marks "
        "WHERE session_key = ? AND created_at > ("
        "  SELECT created_at FROM reset_marks WHERE session_id = ?"
        ") ORDER BY created_at DESC",
        (session_key, target_session_id),
    ).fetchall()
    newer_session_ids = [r["session_id"] for r in newer_rounds]

    # Delete messages from newer rounds
    deleted_count = 0
    if newer_session_ids:
        ph = ",".join("?" * len(newer_session_ids))
        dead = get_db().execute(
            f"SELECT id FROM messages WHERE session_id IN ({ph})",
            newer_session_ids,
        ).fetchall()
        if dead:
            dead_ids = [d["id"] for d in dead]
            ph2 = ",".join("?" * len(dead_ids))
            get_db().execute(f"DELETE FROM messages WHERE id IN ({ph2})", dead_ids)
            message_store.delete_meta(dead_ids)
            # Clean up compactions whose anchors reference deleted messages
            dead_set = set(dead_ids)
            for comp in message_store.compactions_for_session_key(session_key):
                if (comp["session_id"] in newer_session_ids
                        or comp["head_end_id"] in dead_set
                        or comp["tail_start_id"] in dead_set):
                    message_store.delete_compaction(comp["id"])
            deleted_count += len(dead_ids)

    # Delete reset_marks for newer rounds
    if newer_session_ids:
        ph = ",".join("?" * len(newer_session_ids))
        get_db().execute(f"DELETE FROM reset_marks WHERE session_id IN ({ph})", newer_session_ids)

    # Switch to target session
    entry.session_id = target_session_id
    _save_entry(entry)

    # Delete target session's messages after from_id
    deleted = message_store.truncate_messages_from(session_key, target_session_id, from_id)
    return deleted_count + deleted


def delete_session(session_key: str) -> bool:
    """Delete a conversation: the ``sessions`` row and the messages of ALL
    its rounds (keyed rows across resets). The FTS triggers on ``messages``
    keep the full-text index in sync on DELETE; message_meta rows are
    swept explicitly (foreign_keys is off, CASCADE would not fire).
    """
    from core.session import message_store

    entry = get_entry(session_key)
    if not entry:
        return False
    session_id = entry.session_id
    # One transaction for the whole delete — INCLUDING the dead-id snapshot
    # (taken outside the span, an interleaved append's meta row would
    # survive the sweep as a ghost). Per-statement locking let an
    # interleaved append land AFTER the DELETEs, leaving ghost rows in a
    # conversation the store just reported deleted.
    db = get_db()
    with db.transaction():
        dead = db.execute(
            "SELECT id FROM messages WHERE session_key = ? OR session_id = ?",
            (session_key, session_id)).fetchall()
        # rounds of this conversation = all session_ids the messages carried —
        # captured BEFORE the delete (compactions sweep depends on it).
        rounds = [r["session_id"] for r in db.execute(
            "SELECT DISTINCT session_id FROM messages WHERE session_key = ? "
            "OR session_id = ?", (session_key, session_id)).fetchall()]
        db.execute(
            "DELETE FROM messages WHERE session_key = ? OR session_id = ?",
            (session_key, session_id))
        message_store.delete_meta([d["id"] for d in dead])
        db.execute("DELETE FROM reset_marks WHERE session_key = ?", (session_key,))
        db.execute("DELETE FROM sessions WHERE session_key = ?", (session_key,))
        if rounds:
            ph = ",".join("?" * len(rounds))
            db.execute(f"DELETE FROM compactions WHERE session_id IN ({ph})", rounds)
        db.execute("DELETE FROM turn_traces WHERE session_key = ?", (session_key,))
        db.execute("DELETE FROM todos WHERE session_key = ?", (session_key,))
    return True


def get_session_title(session_id: str) -> Optional[str]:
    row = get_db().execute(
        "SELECT title FROM sessions WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    return row["title"] if row and row["title"] else None


def set_session_title(session_id: str, title: str) -> None:
    get_db().execute(
        "UPDATE sessions SET title = ? WHERE session_id = ?",
        (title, session_id),
    )
    get_db().commit()


def get_session_model(session_key: str) -> Optional[str]:
    """Return the per-session model override (keyed by session_key), or None."""
    row = get_db().execute(
        "SELECT model FROM sessions WHERE session_key = ?",
        (session_key,),
    ).fetchone()
    return row["model"] if row and row["model"] else None


def set_session_model(session_key: str, model: str) -> None:
    """Persist a per-session model override so /model switching survives
    gateway per-message agent recreation."""
    get_db().execute(
        "UPDATE sessions SET model = ? WHERE session_key = ?",
        (model, session_key),
    )
    get_db().commit()


def get_last_prompt_tokens(session_key: str) -> int:
    row = get_db().execute(
        "SELECT last_prompt_tokens FROM sessions WHERE session_key = ?",
        (session_key,)).fetchone()
    return row["last_prompt_tokens"] if row and row["last_prompt_tokens"] else 0


def set_last_prompt_tokens(session_key: str, tokens: int) -> None:
    get_db().execute(
        "UPDATE sessions SET last_prompt_tokens = ? WHERE session_key = ?",
        (tokens, session_key))
    get_db().commit()


def list_sessions(limit: int = 50, platform: Optional[str] = None,
                  user_id: Optional[str] = None,
                  include_internal: bool = False) -> list[dict]:
    """List sessions, most-recently-updated first.

    Returns dicts: session_key, session_id, platform, chat_id, title,
    updated_at, msg_count. Optional *platform* and *user_id* filters
    (None = no filter; user_id=None avoids the SQL NULL-trap on purpose).

    By default hides internal agent-run sessions (cron jobs, delegate
    subagents) — they're transcripts, not user conversations to browse or
    resume. Pass ``include_internal=True`` to include them.
    """
    clauses: list[str] = []
    params: list[object] = []
    if platform:
        clauses.append("s.platform = ?")
        params.append(platform)
    if user_id:
        clauses.append("s.user_id = ?")
        params.append(user_id)
    if not include_internal:
        clauses.append("s.platform NOT IN ('cron', 'delegate')")
    where = ("WHERE " + " AND ".join(clauses) + " ") if clauses else ""
    params.append(limit)
    sql = (
        "SELECT s.session_key, s.session_id, s.platform, s.chat_id, s.title, "
        "s.updated_at, "
        "(SELECT COUNT(*) FROM messages m "
        " WHERE m.session_key = s.session_key OR m.session_id = s.session_id) AS msg_count "
        "FROM sessions s " + where + "ORDER BY s.updated_at DESC LIMIT ?"
    )
    rows = get_db().execute(sql, tuple(params)).fetchall()
    return [dict(r) for r in rows]   # sqlite3.Row is a mapping
