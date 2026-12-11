"""One-shot cleanup of empty (zero-message) session rows.

Sessions whose conversations never happened: startup-created rows (the old
desktop/CLI paths created the row on 新对话/launch before any message —
fixed 2026-12-11 by lazy materialization), abandoned wecom bindings from the
pre-key-direct era. A session row with 0 messages cannot be resumed into
anything meaningful and shows up in lists as an unresumable placeholder.

Boundary: kind='user' rows ONLY (cron/delegate transcripts are machine data
with their own lifecycle). conv_bindings rows pointing at deleted keys are
swept in the same transaction (dangling bindings are read-side harmless but
pure litter).

Dry-run by default; `--apply` deletes. Backs up the doomed rows (+ their
conv_bindings) to AGENT_HOME/cleanup-backup/ first. Idempotent.
"""
import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

EMPTY_WHERE = (
    "s.kind = 'user' AND NOT EXISTS ("
    "SELECT 1 FROM messages m WHERE m.session_key = s.session_key "
    "OR m.session_id = s.session_id)")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true",
                        help="actually delete (default: dry-run report only)")
    args = parser.parse_args()

    from core.config import AGENT_HOME
    src = AGENT_HOME / "sessions" / "sessions.db"
    if not src.exists():
        print(f"DB not found: {src}")
        return 1
    db = sqlite3.connect(str(src), timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=10000")

    rows = db.execute(f"SELECT s.session_key FROM sessions s WHERE {EMPTY_WHERE}").fetchall()
    keys = [r["session_key"] for r in rows]
    print(f"empty session rows: {len(keys)}")
    if not keys:
        print("nothing to clean")
        return 0

    if not args.apply:
        print("dry-run (use --apply to delete)")
        for r in db.execute(
                f"SELECT session_key, title, created_at FROM sessions s WHERE {EMPTY_WHERE} LIMIT 5"):
            print(f"  sample: {dict(r)}")
        return 0

    backup_dir = AGENT_HOME / "cleanup-backup"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = backup_dir / f"sessions-empty-{stamp}.db"
    bak = sqlite3.connect(str(backup_path))
    for table in ("sessions", "conv_bindings"):
        ddl = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
            (table,)).fetchone()[0]
        bak.execute(ddl)
    ph = ",".join("?" * len(keys))
    sess = db.execute(f"SELECT * FROM sessions s WHERE {EMPTY_WHERE}").fetchall()
    bak.executemany("INSERT INTO sessions VALUES "
                    f"({','.join('?' * len(sess[0]))})" if sess else "",
                    [tuple(r) for r in sess])
    bindings = db.execute(
        f"SELECT * FROM conv_bindings WHERE session_key IN ({ph})", keys).fetchall()
    if bindings:
        bak.executemany(
            f"INSERT INTO conv_bindings VALUES ({','.join('?' * len(bindings[0]))})",
            [tuple(r) for r in bindings])
    bak.commit()
    bak.close()
    print(f"backup written: {backup_path} ({len(sess)} sessions, {len(bindings)} bindings)")

    with db:
        db.execute(f"DELETE FROM conv_bindings WHERE session_key IN ({ph})", keys)
        db.execute("DELETE FROM sessions WHERE " + EMPTY_WHERE.replace("s.", "sessions."))
    print(f"deleted: {len(keys)} empty session rows")
    remaining = db.execute(
        f"SELECT COUNT(*) FROM sessions s WHERE {EMPTY_WHERE}").fetchone()[0]
    print(f"remaining empty rows: {remaining} (0 = clean)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
