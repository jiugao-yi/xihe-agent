"""memories - subject-partitioned user assets."""
from core.session._base import get_db
from core.session._types import _now


def get_memories(subject_id: str = "local") -> dict:
    rows = get_db().execute(
        "SELECT key, value FROM memories WHERE subject_id = ? ORDER BY key",
        (subject_id,)).fetchall()
    return {r["key"]: r["value"] for r in rows}


def set_memories(data: dict, subject_id: str = "local") -> None:
    db = get_db()
    with db.transaction():
        db.execute("DELETE FROM memories WHERE subject_id = ?", (subject_id,))
        now = _now()
        for k, v in data.items():
            db.execute(
                "INSERT INTO memories (subject_id, key, value, created_at) VALUES (?, ?, ?, ?)",
                (subject_id, k, str(v), now))


def upsert_memory(key: str, value: str, subject_id: str = "local") -> None:
    db = get_db()
    with db.transaction():
        db.execute(
            "INSERT INTO memories (subject_id, key, value, created_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(subject_id, key) DO UPDATE SET value = excluded.value",
            (subject_id, key, value, _now()))


def delete_memory(key: str, subject_id: str = "local") -> bool:
    db = get_db()
    with db.transaction():
        cur = db.execute(
            "DELETE FROM memories WHERE subject_id = ? AND key = ?",
            (subject_id, key))
    return cur.rowcount > 0


def rename_memory(old_key: str, new_key: str, value: str,
                  subject_id: str = "local") -> None:
    """Key rename as ONE transaction — delete+upsert across two separate
    transactions loses the value if the process dies in between."""
    db = get_db()
    with db.transaction():
        db.execute("DELETE FROM memories WHERE subject_id = ? AND key = ?",
                   (subject_id, old_key))
        db.execute(
            "INSERT INTO memories (subject_id, key, value, created_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(subject_id, key) DO UPDATE SET value = excluded.value",
            (subject_id, new_key, value, _now()))
