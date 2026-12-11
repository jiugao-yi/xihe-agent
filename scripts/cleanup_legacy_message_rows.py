"""One-shot cleanup of legacy (pre-schema-stabilization) message rows.

Historical context: the messages table's column semantics changed over the
project's life. Rows written before the schema stabilized (2026-05 era: `ord`
carried the session_key; `created_at` column didn't exist yet) and a brief
mid-November column-order bug window sit forever in the DB as dead rows of
long-gone conversations (test_e2e, old crons, exploration sessions). The
CURRENT write path is correct — this script only removes the fossils.

Invariants defining a legacy row (verified 2026-12-11, current path sane):
  - `ord` is NOT an integer (every current-path row stores an integer
    per-conversation sequence number).

What it does:
  1. Backs up the rows to be deleted (+ their message_meta) into a
     timestamped SQLite file under AGENT_HOME/cleanup-backup/ (restorable
     via ATTACH + INSERT SELECT).
  2. Deletes the rows + their meta in one transaction (FTS triggers keep
     the search index in sync — no manual FTS cleanup needed).
  3. VACUUM to actually return the space.

Dry-run by default; `--apply` performs the deletion. Idempotent: re-running
after an apply deletes 0.
"""
import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

LEGACY_WHERE = "typeof(ord) != 'integer'"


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

    rows = db.execute(f"SELECT rowid, id FROM messages WHERE {LEGACY_WHERE}").fetchall()
    ids = [r["id"] for r in rows]
    print(f"legacy rows found: {len(rows)} / total {db.execute('SELECT COUNT(*) FROM messages').fetchone()[0]}")
    if not ids:
        print("nothing to clean — DB already consistent")
        return 0

    if not args.apply:
        print("dry-run (use --apply to delete)")
        for r in rows[:5]:
            d = db.execute("SELECT role, substr(session_key,-30) AS sk, substr(content,1,40) AS c "
                           "FROM messages WHERE id = ?", (r["id"],)).fetchone()
            print(f"  sample: {dict(d)}")
        return 0

    # 1. Backup: same-schema sidecar DB holding exactly the doomed rows.
    backup_dir = AGENT_HOME / "cleanup-backup"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = backup_dir / f"messages-legacy-{stamp}.db"
    bak = sqlite3.connect(str(backup_path))
    # Build backup tables from the SOURCE's actual DDL (a CTAS against the
    # fresh backup DB would reference tables that don't exist there yet).
    for table in ("messages", "message_meta"):
        ddl = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
            (table,)).fetchone()[0]
        bak.execute(ddl)
    src_rows = db.execute(f"SELECT * FROM messages WHERE {LEGACY_WHERE}").fetchall()
    cols = [d[0] for d in db.execute(f"SELECT * FROM messages WHERE {LEGACY_WHERE}").description]
    ph = ",".join("?" * len(cols))
    bak.executemany(f"INSERT INTO messages VALUES ({ph})",
                    [tuple(r) for r in src_rows])
    meta = db.execute(
        f"SELECT * FROM message_meta WHERE message_id IN "
        f"({','.join('?' * len(ids))})", ids).fetchall()
    meta_cols = [d[0] for d in db.execute(
        "SELECT * FROM message_meta WHERE 0").description]
    bak.executemany(f"INSERT INTO message_meta VALUES ({','.join('?' * len(meta_cols))})",
                    [tuple(r) for r in meta])
    bak.commit()
    bak.close()
    print(f"backup written: {backup_path} ({len(src_rows)} rows, {len(meta)} meta)")

    # 2. Delete in one transaction (meta first — same discipline as
    # delete_session; FTS triggers fire on the messages DELETE).
    with db:
        db.execute(
            f"DELETE FROM message_meta WHERE message_id IN "
            f"({','.join('?' * len(ids))})", ids)
        db.execute(f"DELETE FROM messages WHERE {LEGACY_WHERE}")
    print(f"deleted: {len(ids)} legacy rows")

    # 3. Reclaim space (2.5w dead rows are most of this DB's mass).
    before = src.stat().st_size
    db.execute("VACUUM")
    after = src.stat().st_size
    print(f"vacuum: {before // 1024}KB -> {after // 1024}KB")
    remaining = db.execute(
        f"SELECT COUNT(*) FROM messages WHERE {LEGACY_WHERE}").fetchone()[0]
    print(f"remaining legacy rows: {remaining} (0 = clean)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
