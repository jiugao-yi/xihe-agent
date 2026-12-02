"""workspaces — the user's workspace registry.

A workspace = a named working directory; conversations bind to one (the
binding is the agent's cwd + the desktop's tree scope). The binding lives
on the sessions row (workspace_id FK); this module owns the registry.
"""
import uuid

from core.session._base import get_db
from core.session._types import _now


def list_workspaces() -> list[dict]:
    rows = get_db().execute(
        "SELECT id, name, workdir, created_at, updated_at FROM workspaces "
        "ORDER BY updated_at DESC").fetchall()
    return [dict(r) for r in rows]


def get_workspace(workspace_id: str) -> "dict | None":
    row = get_db().execute(
        "SELECT id, name, workdir, created_at, updated_at FROM workspaces "
        "WHERE id = ?", (str(workspace_id),)).fetchone()
    return dict(row) if row else None


def upsert_workspace(workspace_id: str, name: str, workdir: str) -> dict:
    """Create or update by id (the id IS the identity — the desktop issues
    it and re-announces its workspaces on boot; serve mirrors)."""
    wid = str(workspace_id)
    now = _now()
    get_db().execute(
        "INSERT INTO workspaces (id, name, workdir, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET "
        "name=excluded.name, workdir=excluded.workdir, updated_at=excluded.updated_at",
        (wid, str(name or ""), str(workdir or ""), now, now))
    get_db().commit()
    return {"id": wid, "name": name, "workdir": workdir}


def delete_workspace(workspace_id: str) -> bool:
    """Delete the registry row. Conversations keep their (now dangling)
    workspace_id — reads treat a dangling id as unbound; the desktop
    clears bindings explicitly."""
    cur = get_db().execute(
        "DELETE FROM workspaces WHERE id = ?", (str(workspace_id),))
    get_db().commit()
    return cur.rowcount > 0
