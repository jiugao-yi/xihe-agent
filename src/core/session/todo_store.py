"""todos - per-conversation task checklists (atomic per-item ops)."""
from core.session._base import get_db
from core.session._types import _now


def get_items(session_key: str) -> list[dict]:
    rows = get_db().execute(
        "SELECT todo_id, title, description, priority, status FROM todos "
        "WHERE session_key = ? ORDER BY seq",
        (session_key,)).fetchall()
    return [{"id": r["todo_id"], "title": r["title"], "description": r["description"],
             "priority": r["priority"], "status": r["status"]} for r in rows]


def add_item(session_key: str, title: str,
             description: str = "", priority: str = "medium") -> dict:
    """Atomic add. seq/id are computed INSIDE the INSERT (single statement):
    threads are serialized by the executor's lock, and serve + a CLI sharing
    one AGENT_HOME are separate processes — two SELECT-then-INSERT steps could
    both read the same MAX(seq) and collide on the PK. SQLite serializes
    write transactions, so one INSERT...SELECT is cross-process safe."""
    now = _now()
    db = get_db()
    with db.transaction():
        cur = db.execute(
            "INSERT INTO todos (session_key, todo_id, seq, title, "
            "description, priority, status, created_at, updated_at) "
            "SELECT ?, 'todo_' || (COALESCE(MAX(seq), 0) + 1), "
            "COALESCE(MAX(seq), 0) + 1, ?, ?, ?, 'pending', ?, ? "
            "FROM todos WHERE session_key = ?",
            (session_key, title, description, priority, now, now, session_key))
        row = db.execute(
            "SELECT todo_id FROM todos WHERE rowid = ?",
            (cur.lastrowid,)).fetchone()
    return {"id": row["todo_id"], "title": title,
            "description": description, "priority": priority,
            "status": "pending"}


def update_item(session_key: str, item_id: str,
                fields: dict) -> dict | None:
    """Atomic field update; None = item not found. Only keys present in
    ``fields`` are written."""
    if not fields:
        return None
    db = get_db()
    with db.transaction():
        row = db.execute(
            "SELECT todo_id, title, description, priority, status FROM todos "
            "WHERE session_key = ? AND todo_id = ?",
            (session_key, item_id)).fetchone()
        if row is None:
            return None
        item = {"id": row["todo_id"], "title": row["title"],
                "description": row["description"], "priority": row["priority"],
                "status": row["status"]}
        for k, v in fields.items():
            item[k] = v
        db.execute(
            "UPDATE todos SET title = ?, description = ?, priority = ?, "
            "status = ?, updated_at = ? WHERE session_key = ? AND todo_id = ?",
            (item["title"], item["description"], item["priority"],
             item["status"], _now(), session_key, item_id))
    return item


def delete_item(session_key: str, item_id: str) -> bool:
    db = get_db()
    with db.transaction():
        cur = db.execute(
            "DELETE FROM todos WHERE session_key = ? AND todo_id = ?",
            (session_key, item_id))
    return cur.rowcount > 0
