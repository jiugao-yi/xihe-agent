"""Full-text search over session messages (FTS5 with LIKE fallback)."""
import logging
import sqlite3

from core.session._base import get_db

logger = logging.getLogger(__name__)


def search(query: str, limit: int = 5) -> list[dict]:
    """Full-text search across all session messages.

    Uses FTS5 for fast, ranked search when available.
    Falls back to LIKE for databases created before FTS5 was added.
    """
    # Try FTS5 first. The sessions join keys on the conversation
    # (session_key) so pre-reset rounds are searchable too; the
    # session_id disjunct covers rows written before that column
    # existed (NULL key).
    try:
        rows = get_db().execute(
            "SELECT m.session_id, m.role, snippet(messages_fts, 1, '>>>', '<<<', '...', 20) AS snippet, "
            "s.platform "
            "FROM messages_fts fts "
            "JOIN messages m ON m.id = fts.message_id "
            "JOIN sessions s ON m.session_key = s.session_key "
            "                OR m.session_id = s.session_id "
            "WHERE messages_fts MATCH ? "
            "ORDER BY fts.rank "
            "LIMIT ?",
            (query, limit),
        ).fetchall()
        return [
            {"session_id": r["session_id"], "role": r["role"],
             "content": r["snippet"][:500] if r["snippet"] else "",
             "platform": r["platform"]}
            for r in rows
        ]
    except (sqlite3.OperationalError, Exception) as e:
        logger.debug("FTS5 search failed, falling back to LIKE: %s", e)

    # LIKE fallback
    try:
        rows = get_db().execute(
            "SELECT m.session_id, m.role, m.content, s.platform "
            "FROM messages m JOIN sessions s ON m.session_key = s.session_key "
            "                OR m.session_id = s.session_id "
            "WHERE m.content LIKE ? ORDER BY m.created_at DESC, m.ord DESC LIMIT ?",
            (f"%{query}%", limit),
        ).fetchall()
        return [
            {"session_id": r["session_id"], "role": r["role"],
             "content": r["content"][:200], "platform": r["platform"]}
            for r in rows
        ]
    except Exception as e:
        logger.debug("Search failed: %s", e)
        return []
