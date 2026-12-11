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
        "SELECT session_key, session_id, was_auto_reset, auto_reset_reason, "
        "kind, created_at, updated_at, workspace_id "
        "FROM sessions WHERE session_key = ?",
        (session_key,)).fetchone()
    if row is None:
        return None
    return SessionEntry(
        session_key=row["session_key"],
        session_id=row["session_id"],
        created_at=row["created_at"] or "",
        updated_at=row["updated_at"] or "",
        was_auto_reset=bool(row["was_auto_reset"]),
        auto_reset_reason=row["auto_reset_reason"],
        kind=row["kind"] or "user",
        workspace_id=row["workspace_id"])


def set_session_workspace(session_key: str, workspace_id: "str | None") -> None:
    """Bind/unbind a conversation to a workspace (user-maintained binding;
    None clears). Dangling ids are the reader's business (delete keeps rows)."""
    get_db().execute(
        "UPDATE sessions SET workspace_id = ? WHERE session_key = ?",
        (workspace_id, session_key))
    get_db().commit()


def session_key_of(session_id: str) -> Optional[str]:
    """Reverse-lookup the owning session_key of a live session_id (message
    writes stamp the key so the transcript survives round switches).
    Public face: consumers outside the store (e.g. the auto-title callback
    translating session_id → conversation key)."""
    row = get_db().execute(
        "SELECT session_key FROM sessions WHERE session_id = ?",
        (session_id,)).fetchone()
    return row["session_key"] if row else None


def now_iso() -> str:
    """The store's canonical timestamp format (datetime.now().isoformat(),
    local clock, no Z) — the same shape as sessions.updated_at. serve emits
    it on activity events so clients sort on one consistent format."""
    from core.session._types import _now
    return _now()


def _key_for_sid(session_id: str) -> Optional[str]:
    return session_key_of(session_id)


def _save_entry(entry: SessionEntry, commit: bool = True) -> None:
    """Persist a SessionEntry.

    On conflict (reset creating a new round under the same key) only the
    round-scoped columns change — title/model belong to the conversation,
    not the round, and INSERT OR REPLACE here used to wipe them on every
    reset.

    ``commit=False`` for callers inside db.transaction(): a bare commit()
    here would land the outer body's partial writes mid-body (the depth
    counter only guards nested transaction() spans, not stray commits).
    """
    get_db().execute(
        "INSERT INTO sessions "
        "(session_key, session_id, "
        "was_auto_reset, auto_reset_reason, kind, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(session_key) DO UPDATE SET "
        "session_id=excluded.session_id, updated_at=excluded.updated_at, "
        "was_auto_reset=excluded.was_auto_reset, "
        "auto_reset_reason=excluded.auto_reset_reason",
        (
            entry.session_key, entry.session_id,
            int(entry.was_auto_reset),
            entry.auto_reset_reason,
            entry.kind or 'user',
            entry.created_at, entry.updated_at,
        ),
    )
    if commit:
        get_db().commit()


def get_or_create_session(source: SessionSource) -> str:
    """Return session_id for source, creating a new one if expired or missing.

    The session_key is generated deterministically from source via build_session_key().
    """
    return get_or_create_session_by_key(build_key(source))


def get_or_create_session_by_key(session_key: str, kind: "str | None" = None) -> str:
    """Key-direct entry: ensure the conversation's row exists (creating it if
    missing — no Source needed, rows carry no origin) and return the current
    round's session_id, applying the (unified) reset policy on existing rows.

    This is the path for endpoints that already resolved the conversation
    (conv_bindings routing, cross-endpoint resume): the key IS the
    conversation; no source is ever reverse-derived from it."""
    now = _now()
    now_dt = _now_dt()

    entry = get_entry(session_key)
    if entry:
        policy = load_reset_policy(get_db().config)
        reset_reason = policy.should_reset(
            datetime.fromisoformat(entry.updated_at) if entry.updated_at else now_dt,
            now_dt,
        )
        if reset_reason:
            return _create_session(
                session_key,
                was_auto_reset=True, auto_reset_reason=reset_reason,
                kind=kind,
            )

        entry.updated_at = now
        get_db().execute(
            "UPDATE sessions SET updated_at = ? WHERE session_key = ?",
            (now, session_key),
        )
        get_db().commit()
        return entry.session_id

    return _create_session(session_key, kind=kind)


def session_kind(session_key: str) -> str:
    """The session's kind FALLBACK, derived from the key's namespace segment
    — used when the caller didn't declare it (legacy entrypoints) and for
    backfilling rows predating the kind column. New rows get their kind from
    the conversation's initiator (chat(session_kind=...) → creation stamp)."""
    seg = str(session_key).split(":")[2] if session_key.count(":") >= 3 else ""
    if seg == "cron":
        return "cron"
    if seg == "delegate":
        return "delegate"
    if seg in ("agent",):  # specialist/subagent clean-room sessions
        return "subagent"
    if str(session_key).startswith("agent:main:"):
        return "user"
    # Non-canonical legacy shapes — machine leftovers by construction.
    return "cron"


def _create_session(
    session_key: str,
    was_auto_reset: bool = False,
    auto_reset_reason: Optional[str] = None,
    kind: "str | None" = None,
) -> str:
    session_id = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
    now = _now()
    prior_round = get_entry(session_key)

    entry = SessionEntry(
        session_key=session_key,
        session_id=session_id,
        created_at=now,
        updated_at=now,
        was_auto_reset=was_auto_reset,
        auto_reset_reason=auto_reset_reason,
        kind=kind or session_kind(session_key),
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


def pending_auto_reset_key(session_key: str) -> Optional[str]:
    """Key-direct variant of pending_auto_reset."""
    entry = get_entry(session_key)
    if not entry:
        return None
    policy = load_reset_policy(get_db().config)
    updated = (datetime.fromisoformat(entry.updated_at)
               if entry.updated_at else _now_dt())
    return policy.should_reset(updated, _now_dt())


def pending_auto_reset(source: SessionSource) -> Optional[str]:
    """The reset reason the NEXT get_or_create_session would apply, or
    None. Lets a caller flag an incoming round switch just before it
    happens (serve turn_start) using the same policy check instead of a
    copy of it."""
    entry = get_entry(build_key(source))
    if not entry:
        return None
    policy = load_reset_policy(get_db().config)
    updated = (datetime.fromisoformat(entry.updated_at)
               if entry.updated_at else _now_dt())
    return policy.should_reset(updated, _now_dt())


def reset_session(session_key: str) -> Optional[str]:
    """Force-create a new round for this conversation (key-direct — no
    source needed; rows carry no origin)."""
    if get_entry(session_key) is None:
        return None
    return _create_session(session_key)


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

    # Multi-round rollback: rounds sweep + round switch + final truncate form
    # ONE destructive write — a mid-body failure must not leave partial
    # deletes uncommitted on the shared connection (the next unrelated
    # commit() would land them). truncate_messages_from opens its own
    # transaction; SessionDB.transaction() is depth-counted reentrant, so
    # the nested exit defers commit to THIS outer exit.
    db = get_db()
    with db.transaction():
        # Find all rounds newer than target (to delete)
        newer_rounds = db.execute(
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
            dead = db.execute(
                f"SELECT id FROM messages WHERE session_id IN ({ph})",
                newer_session_ids,
            ).fetchall()
            if dead:
                dead_ids = [d["id"] for d in dead]
                ph2 = ",".join("?" * len(dead_ids))
                db.execute(f"DELETE FROM messages WHERE id IN ({ph2})", dead_ids)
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
            db.execute(f"DELETE FROM reset_marks WHERE session_id IN ({ph})",
                       newer_session_ids)

        # Switch to target session
        entry.session_id = target_session_id
        _save_entry(entry, commit=False)   # outer transaction owns the commit

        # Delete target session's messages after from_id
        deleted = message_store.truncate_messages_from(
            session_key, target_session_id, from_id)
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


def list_sessions(limit: int = 50, workspace_id: "str | None" = None,
                  include_internal: bool = False) -> list[dict]:
    """List sessions, most-recently-updated first — every endpoint's
    conversations (one hub, one history). ``workspace_id`` filters to one
    workspace's conversations (None = all, including unbound).

    Returns dicts: session_key, session_id, title, updated_at, msg_count,
    workspace_id.

    By default lists only USER conversations (kind = 'user'): machine
    transcripts (cron rounds, delegates, subagent clean-rooms) are data, not
    UI objects. The canonical-shape LIKE stays as a legacy guard — rows
    predating the kind column that a backfill missed still don't surface.
    Pass ``include_internal=True`` to include everything.
    """
    clauses: list[str] = []
    params: list[object] = []
    if workspace_id is not None:
        clauses.append("s.workspace_id = ?")
        params.append(str(workspace_id))
    if not include_internal:
        clauses.append("s.kind = 'user'")
        clauses.append("s.session_key LIKE 'agent:main:%'")
    where = ("WHERE " + " AND ".join(clauses) + " ") if clauses else ""
    params.append(limit)
    sql = (
        "SELECT s.session_key, s.session_id, s.title, s.updated_at, s.workspace_id, s.kind, "
        "(SELECT COUNT(*) FROM messages m "
        " WHERE m.session_key = s.session_key OR m.session_id = s.session_id) AS msg_count "
        "FROM sessions s " + where + "ORDER BY s.updated_at DESC LIMIT ?"
    )
    rows = get_db().execute(sql, tuple(params)).fetchall()
    return [dict(r) for r in rows]   # sqlite3.Row is a mapping
