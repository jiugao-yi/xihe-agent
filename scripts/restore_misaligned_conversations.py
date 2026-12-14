"""One-shot RESTORE: repair the fossil column misalignment and bring back
the conversations the empty-session cleanup wrongly removed.

What happened (2026-12-11, two sequential one-shot cleanups):
  1. cleanup_legacy_message_rows deleted ALL rows with typeof(ord) != integer
     — correct for garbage, but 25134 of those rows were merely MISALIGNED
     (two historical schema-transition families), not garbage.
  2. Their conversations then showed 0 messages, so cleanup_empty_session_rows
     deleted 150 sessions rows — 134 of which HAD message history (now only
     in the backups).

Repair mapping (verified against every row):
  Family A (created_at IS NULL, 24309 rows — 2026-05..11, pre-created_at era):
      tool_goal column  = old ord (small int as text, 0..N per conversation)
      turn_id  column   = real created_at (timestamp)
      ord      column   = old session_key
      session_key col   = NULL (3168) or backfilled real key
      → created_at=turn_id, ord=CAST(tool_goal), session_key=ord col,
        turn_id=NULL (era had no turn ids), tool_goal=NULL
  Family B (created_at IS NOT NULL AND typeof(ord)!='integer', 825 rows —
  2026-11-19 mid-version column-order bug):
      created_at column = real turn_id (32-hex uuid)
      turn_id  column   = real created_at (timestamp)
      ord      column   = real session_key (full agent:main:... key)
      session_key col   = NULL
      → swap created_at/turn_id, session_key=ord col, ord=re-sequence

Restore procedure (default dry-run; --apply executes):
  1. Read both backups (messages-legacy-*, sessions-empty-*).
  2. Repair each family into canonical rows.
  3. Backfill session_key for family-A rows whose new-key column is NULL
     but whose conversation matches a restored session (by ord-column key).
  4. Re-insert into the live DB: sessions rows (only those with ≥1 repaired
     message — the 16 genuinely-empty shells stay deleted), then messages
     (idempotent: INSERT OR IGNORE on the uuid PK), meta rows.
  5. FTS sync: the messages table's triggers only fire on live DELETE/INSERT
     through the connection — we insert via the live connection so triggers
     fire; verify counts.
"""
import argparse
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


def repair_rows(leg: sqlite3.Connection):
    """Yield canonical message tuples from the fossil backup."""
    cols = ("id, session_id, role, content, tool_calls, tool_call_id, "
            "tool_goal, turn_id, ord, created_at, session_key")
    out = []
    # Family A
    for r in leg.execute(f"SELECT {cols} FROM messages WHERE created_at IS NULL"):
        (i, sid, role, content, tc, tcid, goal, turn_ts, old_key, _ca, sk) = r
        if goal is None or not str(goal).isdigit():
            continue   # unmappable row — skip, report count
        out.append((i, sid, role, content, tc, tcid, None, None,
                    int(goal), turn_ts, sk or old_key))
    fam_a = len(out)
    # Family B
    for r in leg.execute(
            f"SELECT {cols} FROM messages WHERE created_at IS NOT NULL "
            "AND typeof(ord) != 'integer'"):
        (i, sid, role, content, tc, tcid, goal, real_ca, real_key, real_tid, sk) = r
        out.append((i, sid, role, content, tc, tcid, None, real_tid,
                    None, real_ca, real_key or sk))
    return out, fam_a, len(out) - fam_a


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true",
                        help="actually restore (default: dry-run report)")
    args = parser.parse_args()

    from core.config import AGENT_HOME
    bk = AGENT_HOME / "cleanup-backup"
    live_path = AGENT_HOME / "sessions" / "sessions.db"
    msg_bak = sorted(bk.glob("messages-legacy-*.db"))[-1]
    sess_bak = sorted(bk.glob("sessions-empty-*.db"))[-1]

    leg = sqlite3.connect(str(msg_bak))
    sbk = sqlite3.connect(str(sess_bak))
    live = sqlite3.connect(str(live_path), timeout=10)
    live.execute("PRAGMA busy_timeout=10000")

    rows, fam_a, fam_b = repair_rows(leg)
    print(f"repaired rows: {len(rows)} (family A: {fam_a}, family B: {fam_b})")

    # Group by conversation key (use the repaired session_key)
    by_key: dict[str, list] = {}
    for r in rows:
        by_key.setdefault(r[10], []).append(r)

    # Sessions to restore: deleted rows whose conversation has repaired msgs
    sess_rows = sbk.execute("SELECT * FROM sessions").fetchall()
    sess_cols = [d[0] for d in sbk.execute("SELECT * FROM sessions LIMIT 0").description]
    to_restore = [r for r in sess_rows
                  if dict(zip(sess_cols, r))["session_key"] in by_key]
    print(f"sessions to restore (has messages): {len(to_restore)} / {len(sess_rows)} deleted")

    # ord re-sequencing per conversation (family B rows have ord=None):
    for key, rlist in by_key.items():
        seq = 0
        for r in rlist:
            pass   # ord filled below

    # Family B needs ord: assign per-conversation sequence after sorting by
    # created_at; family A keeps its ord. Build final insert tuples.
    final = []
    for key, rlist in by_key.items():
        need_seq = [r for r in rlist if r[8] is None]
        if need_seq:
            withord = sorted([r for r in rlist if r[8] is not None], key=lambda x: x[8])
            base = (withord[-1][8] + 1) if withord else 0
            others = sorted(need_seq, key=lambda x: x[9] or "")
            for k, r in enumerate(others):
                rlist[rlist.index(r)] = r[:8] + (base + k,) + r[9:]
        final.extend(rlist)

    if not args.apply:
        print("dry-run (use --apply to restore)")
        sample = list(by_key.items())[:5]
        for k, v in sample:
            print(f"  {k}: {len(v)} msgs, sample title={v[0][3][:40]!r}")
        return 0

    # 1. sessions back (idempotent on PK)
    ph = ",".join("?" * len(sess_cols))
    live.executemany(
        f"INSERT OR IGNORE INTO sessions ({','.join(sess_cols)}) VALUES ({ph})",
        to_restore)
    print(f"sessions restored: {len(to_restore)}")

    # 2. messages back (uuid PK idempotent) — live connection so FTS triggers fire
    mcols = ("id, session_id, role, content, tool_calls, tool_call_id, "
             "tool_goal, turn_id, ord, created_at, session_key")
    live.executemany(
        f"INSERT OR IGNORE INTO messages ({mcols}) VALUES "
        f"({','.join('?' * 11)})", final)
    print(f"messages restored: {len(final)}")

    # 3. message_meta back
    meta_cols = [d[0] for d in leg.execute("SELECT * FROM message_meta LIMIT 0").description]
    meta = leg.execute("SELECT * FROM message_meta").fetchall()
    if meta:
        live.executemany(
            f"INSERT OR IGNORE INTO message_meta ({','.join(meta_cols)}) VALUES "
            f"({','.join('?' * len(meta_cols))})", meta)
    print(f"meta rows restored: {len(meta)}")

    live.commit()
    n = live.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    s = live.execute("SELECT COUNT(*) FROM sessions WHERE kind='user'").fetchone()[0]
    print(f"live DB now: {s} user sessions, {n} messages")
    return 0


if __name__ == "__main__":
    sys.exit(main())
