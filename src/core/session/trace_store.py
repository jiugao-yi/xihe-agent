"""turn_traces - the timing event table and its aggregates."""
import json
from typing import Optional

from core.session._base import get_db
from core.session._types import _now

# The kind taxonomy's single source: bucket folding AND the count-key map.
# The collector (core/agent/trace.py) imports these from here — the aggregates
# that consume them are store-side.
_BUCKETS = ("model", "tool", "approval", "clarify", "compress")
_TOOL_LIKE = ("tool", "dispatch")

COUNT_KEY_BY_KIND = {
    "model": "model_calls",
    "tool": "tool_calls",
    "approval": "approval_waits",
    "clarify": "clarify_waits",
    "compress": "compressions",
}


def bucket_for(kind: str) -> str | None:
    """kind → attribution bucket; 'dispatch' folds into 'tool'; the turn root
    and subturn wrappers own no bucket (the root's owned time IS the gap)."""
    if kind in _BUCKETS:
        return kind
    if kind in _TOOL_LIKE:
        return "tool"
    return None


_TRACE_KEYS = ("id", "turn_id", "seq", "parent_seq", "session_key",
               "session_id", "kind", "name", "tool_call_id", "started_at",
               "duration_ms", "owned_ms", "status", "attrs_json", "created_at")
_TRACE_COLS = ", ".join(_TRACE_KEYS)


def _turn_row(r) -> dict:
    """The kind='turn' row → the API-shape summary (no attribution here —
    that's assembled per turn from the event rows)."""
    d = dict(zip(_TRACE_KEYS, r))
    return {"turn_id": d["turn_id"], "session_key": d["session_key"],
            "session_id": d["session_id"], "created_at": d["created_at"],
            "status": d["status"], "total_ms": d["duration_ms"],
            "turn_started_at": d["started_at"]}


def insert_turn_row(turn_id: str, session_key: str,
                    session_id: str | None = None,
                    started_at: float | None = None) -> None:
    """The kind='turn' root row lands at turn START — a killed turn is
    visible in the table as a row with NULL duration/status."""
    db = get_db()
    with db.transaction():
        db.execute(
            "INSERT OR IGNORE INTO turn_traces (turn_id, seq, parent_seq, "
            "session_key, session_id, kind, name, started_at, created_at) "
            "VALUES (?, 0, NULL, ?, ?, 'turn', NULL, ?, ?)",
            (turn_id, session_key, session_id, started_at, _now()))


def flush_span_events(events: list[dict]) -> None:
    """Persist a batch of buffered span events (phase=start/end payloads
    from the collector) in ONE transaction — per-event commits would
    serialize every DB writer in the process."""
    if not events:
        return
    db = get_db()
    with db.transaction():
        for ev in events:
            if ev["phase"] == "start":
                attrs = ev.get("attrs")
                db.execute(
                    "INSERT OR IGNORE INTO turn_traces (turn_id, seq, parent_seq, "
                    "session_key, session_id, kind, name, tool_call_id, started_at, duration_ms, attrs_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (ev["turn_id"], ev["seq"], ev.get("parent_seq"),
                     ev.get("session_key"), ev.get("session_id"),
                     ev["kind"], ev.get("name"), ev.get("tool_call_id"),
                     ev.get("started_at"), ev.get("duration_ms"),
                     json.dumps(attrs, ensure_ascii=False) if attrs else None))
            else:
                # the end event carries the span's FINAL attrs (tool_goal
                # etc. attach at close) — replace the start-time attrs
                db.execute(
                    "UPDATE turn_traces SET duration_ms = ?, attrs_json = ? "
                    "WHERE turn_id = ? AND seq = ?",
                    (ev.get("duration_ms"),
                     json.dumps(ev.get("attrs"), ensure_ascii=False) if ev.get("attrs") else None,
                     ev["turn_id"], ev["seq"]))


def finalize_turn(record: dict) -> None:
    """Turn-end settlement: the turn row gains total/status/gap(owned);
    every event row gains its sweep-computed owned_ms. Rows of a turn
    that never finished keep NULL duration/owned forever — aggregates
    skip them via SQL NULL semantics."""
    spans = record.get("spans") or []
    gap = (record.get("attribution") or {}).get("gap")
    db = get_db()
    with db.transaction():
        db.execute(
            "UPDATE turn_traces SET duration_ms = ?, status = ?, owned_ms = ? "
            "WHERE turn_id = ? AND seq = 0",
            (record.get("total_ms"), record.get("status"), gap,
             record.get("turn_id")))
        for s in spans:
            db.execute(
                "UPDATE turn_traces SET owned_ms = ? WHERE turn_id = ? AND seq = ?",
                (s.get("owned_ms"), record.get("turn_id"), s["seq"]))


def get_turn_trace(turn_id: str) -> Optional[dict]:
    rows = get_db().execute(
        f"SELECT {_TRACE_COLS} FROM turn_traces WHERE turn_id = ? "
        "ORDER BY seq", (turn_id,)).fetchall()
    if not rows:
        return None
    turn = _turn_row(rows[0])
    attribution = {k: 0.0 for k in
                   ("model", "tool", "approval", "clarify", "compress", "gap")}
    counts = {v: 0 for v in COUNT_KEY_BY_KIND.values()}
    spans = []
    refs: set[str] = set()
    for r in rows:
        d = dict(zip(_TRACE_KEYS, r))
        kind = d["kind"]
        if kind == "turn":
            attribution["gap"] = d["owned_ms"] or 0.0
            continue
        bucket = bucket_for(kind)
        if bucket:
            attribution[bucket] += d["owned_ms"] or 0.0
        count_key = COUNT_KEY_BY_KIND.get(kind)
        if count_key:
            counts[count_key] += 1
        if d["tool_call_id"]:
            refs.add(d["tool_call_id"])
        spans.append({
            "seq": d["seq"], "parent_seq": d["parent_seq"], "name": d["name"],
            "kind": kind, "started_at": d["started_at"],
            "duration_ms": d["duration_ms"], "owned_ms": d["owned_ms"],
            "tool_call_id": d["tool_call_id"],
            "attrs": json.loads(d["attrs_json"]) if d["attrs_json"] else {}})
    # call intents live on messages.tool_goal (single home) — one query covers
    # subagent rows too (tool_call_id is globally unique)
    if refs:
        ph = ",".join("?" * len(refs))
        goal_by_id = dict(get_db().execute(
            f"SELECT tool_call_id, tool_goal FROM messages WHERE tool_call_id IN ({ph}) "
            "AND tool_goal IS NOT NULL", list(refs)).fetchall())
        for s in spans:
            if s.get("tool_call_id") in goal_by_id:
                s["tool_goal"] = goal_by_id[s["tool_call_id"]]
    turn["attribution"] = {k: round(v, 1) for k, v in attribution.items()}
    turn["counts"] = counts
    turn["spans"] = spans
    return turn


def list_turn_traces(session_key: str,
                     limit: int = 200) -> list[dict]:
    rows = get_db().execute(
        f"SELECT {_TRACE_COLS} FROM turn_traces "
        "WHERE kind = 'turn' AND session_key = ? "
        "ORDER BY created_at DESC LIMIT ?", (session_key, limit)).fetchall()
    return [_turn_row(r) for r in rows]


def aggregate_turn_traces(session_key: str) -> dict:
    """Session-level timing aggregate — plain SQL over the event rows:
    buckets are SUM(owned_ms) GROUP BY kind, gap is the turn rows' own
    owned time. Unfinished turns (NULL duration/owned) drop out."""
    db = get_db()
    stat = db.execute(
        "SELECT COUNT(duration_ms), AVG(duration_ms) FROM turn_traces "
        "WHERE kind = 'turn' AND session_key = ?", (session_key,)).fetchone()
    if not stat or not stat[0]:
        return {"turns": 0}
    buckets = db.execute(
        "SELECT kind, SUM(owned_ms) FROM turn_traces "
        "WHERE session_key = ? AND seq > 0 GROUP BY kind",
        (session_key,)).fetchall()
    gap = db.execute(
        "SELECT SUM(owned_ms) FROM turn_traces "
        "WHERE kind = 'turn' AND session_key = ?", (session_key,)).fetchone()[0]
    slow = db.execute(
        f"SELECT {_TRACE_COLS} FROM turn_traces "
        "WHERE kind = 'turn' AND session_key = ? AND duration_ms IS NOT NULL "
        "ORDER BY duration_ms DESC LIMIT 5", (session_key,)).fetchall()
    tids = [r["turn_id"] for r in slow]
    aggregate = {"model_ms": 0.0, "tool_ms": 0.0, "approval_ms": 0.0,
                 "clarify_ms": 0.0, "compress_ms": 0.0,
                 "gap_ms": round(gap or 0.0, 1)}
    for k, v in buckets:
        b = bucket_for(k)
        if b:
            aggregate[f"{b}_ms"] = round(aggregate[f"{b}_ms"] + (v or 0.0), 1)
    per: dict[str, dict] = {}
    if tids:
        ph = ",".join("?" * len(tids))
        grouped = db.execute(
            "SELECT turn_id, kind, SUM(owned_ms) FROM turn_traces "
            f"WHERE session_key = ? AND seq > 0 AND turn_id IN ({ph}) "
            "GROUP BY turn_id, kind", [session_key] + tids).fetchall()
        for tid, k, v in grouped:
            b = bucket_for(k)
            if b:
                per.setdefault(tid, {})
                per[tid][b] = (per[tid].get(b) or 0.0) + (v or 0.0)
    slow_turns = []
    for r in slow:
        d = _turn_row(r)
        non_gap = {k: v for k, v in per.get(d["turn_id"], {}).items()
                   if k != "gap" and v}
        b = max(non_gap, key=non_gap.get) if non_gap else None
        slow_turns.append({"turn_id": d["turn_id"], "total_ms": d["total_ms"],
                           "status": d["status"], "created_at": d["created_at"],
                           "bottleneck": b, "bottleneck_ms": non_gap.get(b)})
    return {
        "turns": stat[0],
        "avg_turn_ms": round(stat[1] or 0, 1),
        "aggregate": aggregate,
        "slow_turns": slow_turns,
    }
