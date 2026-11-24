"""Turn timing trace — per-event span rows + wall-clock attribution.

One turn = one span tree collected by TraceCollector inside the agent loop,
stored as ONE flat event table (session.turn_traces): the turn itself is the
kind='turn' root row (seq 0), every model call / tool call / approval wait /
compression is its own row discriminated by kind.

Two time scopes per row, never mixed (设计文档 3.6 时间口径):

- ``duration_ms`` — inclusive wall-clock, drives the waterfall (parallel
  siblings legitimately overlap)
- ``owned_ms`` — deepest-wins wall-clock attribution, computed by the sweep
  at turn finish; owned intervals partition the timeline exactly, so
  ``SUM(owned_ms) GROUP BY kind`` IS the attribution and always sums to the
  turn total. Overlapping siblings are adjudicated deterministically
  (earliest-start wins the overlap) — render both columns as-is.

seq/parent_seq are assigned at CREATION time (creation order is DFS order),
so live span events and the final persisted rows share one identity.

The collector is append-only under one lock, safe for the parallel tool-pool
threads (``fork``/``fork_end`` never touch the sequential span stack).
``on_event`` (optional) fires on span start/end — the agent wires it to the
WS bridge AND the incremental DB persistence.
"""

import logging
import threading
import time
from contextlib import contextmanager
from datetime import datetime

logger = logging.getLogger(__name__)

# Wall-clock attribution buckets. "dispatch" folds into "tool" (pool
# scheduling gaps between sibling forks); "subturn" rows would ride their
# tool span. The turn root owns everything no span covers (= gap).
_BUCKETS = ("model", "tool", "approval", "clarify", "compress")
_TOOL_LIKE = ("tool", "dispatch")

# The kind taxonomy's single source: bucket folding AND the count-key map.
# session.py's SQL-side reconstruction imports these (function-level, cycle-safe).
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


def timing_threshold() -> int:
    """Render-side noise gate (ms). 0 = print every turn's summary."""
    from core.config import load_config
    try:
        return int((load_config().get("trace") or {}).get(
            "timing_threshold_ms", 10000))
    except Exception:
        return 10000


def should_show(record: dict) -> bool:
    total = record.get("total_ms") or 0
    return total >= timing_threshold()


def format_summary_bars(record: dict, bar_width: int = 22) -> str | None:
    """CLI timing table — inclusive tool rows nested under the tools bar."""
    total = record.get("total_ms") or 0
    if total <= 0:
        return None
    attr = record.get("attribution") or {}
    counts = record.get("counts") or {}
    rows = [
        ("model", "model", ""), ("tool", "tools", ""),
        ("approval", "approval", ""), ("clarify", "clarify", ""),
        ("compress", "compress", ""), ("gap", "gap", ""),
    ]
    lines = [f"⏱ Turn {total / 1000:.1f}s — "
             f"{counts.get('model_calls', 0)} 次模型调用, "
             f"{counts.get('tool_calls', 0)} 次工具调用"]
    for key, label, _ in rows:
        ms = attr.get(key) or 0
        pct = ms / total * 100
        bar = "█" * max(0, min(bar_width, int(round(bar_width * ms / total))))
        lines.append(f"  {label:<9s}{ms / 1000:6.1f}s  {bar:<{bar_width}s}{pct:5.1f}%")
        if key == "tool":
            for t in (record.get("top_tools") or [])[:4]:
                extra = ""
                ap = t.get("approval_ms")
                if ap:
                    extra = f" (审批 {ap / 1000:.1f}s)"
                lines.append(f"      {t['name']}  {t['duration_ms'] / 1000:.1f}s{extra}")
    return "\n".join(lines)


def format_summary_line(record: dict) -> str | None:
    """Gateway tail line — top-3 attribution buckets + biggest tool, ≤200 chars."""
    total = record.get("total_ms") or 0
    if total <= 0:
        return None
    attr = record.get("attribution") or {}
    named = [("模型", "model"), ("工具", "tool"), ("审批等待", "approval"),
             ("澄清等待", "clarify"), ("压缩", "compress")]
    items = [(label, attr.get(k) or 0) for label, k in named]
    items = [x for x in items if x[1] > 250]
    items.sort(key=lambda x: -x[1])
    parts = [f"{label} {ms / 1000:.0f}s" for label, ms in items[:3]]
    tt = (record.get("top_tools") or [])
    if tt and (attr.get("tool") or 0) > 500:
        t0 = tt[0]
        parts.append(f"{t0['name']} {t0['duration_ms'] / 1000:.0f}s")
    if not parts:
        return None
    line = f"⏱本轮 {total / 1000:.0f}s：" + " · ".join(parts)
    return line[:200]


def _now() -> float:
    # perf_counter, NOT monotonic — Windows monotonic is GetTickCount64 with
    # ~15.6ms granularity, so spans inside one tick come out zero-width and
    # end events collide with starts; perf_counter is QPC (sub-microsecond).
    return time.perf_counter() * 1000.0


class Span:
    __slots__ = ("name", "kind", "start", "end", "attrs", "children",
                 "seq", "parent_seq", "owned", "ref", "tool_goal")

    def __init__(self, name: str, kind: str, start: float,
                 seq: int = 0, parent_seq: int | None = None,
                 ref: str | None = None, tool_goal: str | None = None):
        self.name = name
        self.kind = kind
        self.start = start            # perf_counter ms — duration clock
        self.end: float | None = None
        self.attrs: dict = {}
        self.children: list = []
        self.seq = seq
        self.parent_seq = parent_seq
        self.owned: float = 0.0
        self.ref = ref                # tool spans: the call's tool_call_id
        self.tool_goal = tool_goal    # tool spans: the model's display intent


class TraceCollector:
    """Collects one turn's span tree. ``begin``/``end`` are SEQUENTIAL-scoped
    (main turn thread, stack discipline); ``fork``/``fork_end`` attach a child
    under the current top without touching the stack — the parallel tool pool
    calls them from worker threads. ``finish`` force-closes whatever the exit
    path left open (interrupt / timeout / cancelled are normal exits),
    sweeps owned_ms per span, and returns the record.

    ``on_event`` (optional) fires AFTER each span start/end with the row
    payload — the agent routes it to the live WS bridge and incremental DB
    persistence. Fired outside the collector lock."""

    def __init__(self, turn_id: str, session_key: str | None = None,
                 session_id: str | None = None,
                 on_event=None):
        self.turn_id = turn_id
        self.session_key = session_key
        self.session_id = session_id
        self.on_event = on_event
        self.status: str | None = None
        self.root = Span("turn", "turn", _now(), seq=0, parent_seq=None)
        # Single epoch anchor: every span's wall-clock timestamp derives as
        # epoch0 + (perf_start - root_start). Durations stay on perf_counter
        # (immune to NTP jumps); timestamps stay consistent (one anchor, no
        # per-span clock reads that could reorder under a time step).
        self.epoch0 = time.time() * 1000.0
        self._stack: list[Span] = [self.root]
        self._spans: list[Span] = []         # creation order (== DFS order), root excluded
        self._seq = 0                        # root holds seq 0
        # Live subagent forwarding state: per-label child-seq → parent Span,
        # and child turn_id → label (attach-time reconciliation lookup).
        self._live_children: dict[str, dict[int, Span]] = {}
        self._live_child_turns: dict[str, str] = {}
        self._end_fired: set[int] = set()    # seqs whose end frame already went out
        self._lock = threading.Lock()
        self._finished = False

    def _epoch(self, sp: Span) -> float:
        return round(self.epoch0 + (sp.start - self.root.start), 1)

    def _fire_end(self, sp: Span) -> None:
        """The single end-frame emission point — once per span, so reconcile
        paths and the finish sweep can't double-fire. Carries the span's FINAL
        attrs (tool_goal etc. are attached at close time, after start fired).
        seq 0 is the turn row (settled via turn_trace, never an end frame) —
        a detached span must not UPDATE it."""
        if sp.seq == 0 or sp.seq in self._end_fired or sp.end is None:
            return
        self._end_fired.add(sp.seq)
        self._fire({"phase": "end", "turn_id": self.turn_id, "seq": sp.seq,
                    "duration_ms": round(sp.end - sp.start, 1),
                    "attrs": dict(sp.attrs),
                    "by": sp.attrs.get("by")})

    # ---- event payload + dispatch (outside the lock) ----------------------

    def _start_event(self, sp: Span, attach: bool = False) -> dict:
        ev = {"phase": "start", "turn_id": self.turn_id,
              "session_key": self.session_key, "session_id": self.session_id,
              "seq": sp.seq, "parent_seq": sp.parent_seq,
              "kind": sp.kind, "name": sp.name,
              "started_at": self._epoch(sp)}
        if sp.ref:
            ev["tool_call_id"] = sp.ref
        if sp.tool_goal:
            ev["tool_goal"] = sp.tool_goal
        if attach:
            ev["attach"] = True
            ev["duration_ms"] = round((sp.end if sp.end is not None else sp.start) - sp.start, 1)
        if sp.attrs:
            ev["attrs"] = sp.attrs
        return ev

    def _fire(self, ev: dict) -> None:
        if not self.on_event:
            return
        try:
            self.on_event(ev)
        except Exception:
            logger.warning("span event hook failed", exc_info=True)

    # ---- sequential spans (main thread) ----------------------------------

    def begin(self, name: str, kind: str, ref: str | None = None,
              tool_goal: str | None = None, **attrs) -> Span:
        ev = None
        sp = None
        with self._lock:
            if not self._finished:
                sp = Span(name, kind, _now(),
                          seq=self._seq + 1, parent_seq=self._stack[-1].seq,
                          ref=ref, tool_goal=tool_goal)
                sp.attrs = dict(attrs)
                self._seq = sp.seq
                self._stack[-1].children.append(sp)
                self._stack.append(sp)
                self._spans.append(sp)
                ev = self._start_event(sp)
        if ev:
            self._fire(ev)
        return sp if sp is not None else Span(name, kind, _now())

    def end(self, **attrs) -> None:
        sp = None
        with self._lock:
            if len(self._stack) > 1:
                sp = self._stack.pop()
                sp.end = _now()
                sp.attrs.update(attrs)
        if sp is not None:
            self._fire_end(sp)

    @contextmanager
    def span(self, name: str, kind: str, **attrs):
        """Timed region for sequential call sites — close-on-exception owned
        here, so a fourth compression site is one `with` line, not a copied
        try/finally. The span closes via close_span (which also fires the
        end frame once)."""
        sp = self.begin(name, kind, **attrs)
        try:
            yield sp
        finally:
            self.close_span(sp)

    def close_span(self, sp: Span, **attrs) -> None:
        """Close a span opened by begin() or fork() — whichever matches how
        it was opened (stack top → pop; otherwise fork-style). Idempotent."""
        with self._lock:
            if sp.end is not None:
                return
            sp.end = _now()
            sp.attrs.update(attrs)
            if len(self._stack) > 1 and self._stack[-1] is sp:
                self._stack.pop()
        self._fire_end(sp)

    # ---- parallel forks (tool-pool threads) ------------------------------

    def fork(self, name: str, kind: str, ref: str | None = None,
             tool_goal: str | None = None, **attrs) -> Span:
        ev = None
        sp = None
        with self._lock:
            if not self._finished:
                sp = Span(name, kind, _now(),
                          seq=self._seq + 1, parent_seq=self._stack[-1].seq,
                          ref=ref, tool_goal=tool_goal)
                sp.attrs = dict(attrs)
                self._seq = sp.seq
                self._stack[-1].children.append(sp)
                self._spans.append(sp)
                ev = self._start_event(sp)
        if ev:
            self._fire(ev)
        return sp if sp is not None else Span(name, kind, _now())

    def fork_end(self, sp: Span, **attrs) -> None:
        with self._lock:
            if sp.end is None:
                sp.end = _now()
                sp.attrs.update(attrs)
        self._fire_end(sp)

    # ---- child-agent hand-up ---------------------------------------------
    # A subagent (delegate/specialist) runs with is_subagent=True: it writes
    # no turn_traces rows of its own. Its collector events stream LIVE through
    # child_event() (delegation bridges them here), remapping child-space
    # seq/parent into this turn's tree under the open delegate tool span and
    # tagging rows with the delegation label — the desktop draws the
    # subagent's timeline while it runs. attach_child() at child finish only
    # reconciles ends for labels that streamed live; the full conversion
    # below is the fallback for subtrees that never streamed.

    def child_event(self, label: str, ev: dict) -> None:
        label = label or "subagent"
        events: list[dict] = []
        touched: list[Span] = []
        with self._lock:
            if self._finished:
                return
            if ev["phase"] == "start":
                cmap = self._live_children.setdefault(label, {})
                self._live_child_turns[ev["turn_id"]] = label
                parent = cmap.get(ev.get("parent_seq")) \
                    if ev.get("parent_seq") is not None else None
                if parent is None:
                    # child root rows (parent_seq 0 = the child's turn row)
                    # hang under the delegate tool span currently open
                    parent = (self._find_tool_span(self.root, open_only=True)
                              or self._find_tool_span(self.root, open_only=False)
                              or self.root)
                sp = Span(ev.get("name"), ev["kind"],
                          self.root.start + (ev.get("started_at") or self._epoch(self.root)) - self.epoch0,
                          seq=self._seq + 1, parent_seq=parent.seq)
                sp.attrs = dict(ev.get("attrs") or {})
                sp.attrs["by"] = label
                self._seq = sp.seq
                parent.children.append(sp)
                self._spans.append(sp)
                cmap[ev["seq"]] = sp
                events.append(self._start_event(sp))
            else:
                sp = (self._live_children.get(label) or {}).get(ev["seq"])
                if sp is not None and sp.end is None:
                    sp.end = sp.start + (ev.get("duration_ms") or 0.0)
                    sp.attrs.setdefault("by", label)
                    touched.append(sp)
        for e in events:
            if e["phase"] == "start":
                e["by"] = label
            self._fire(e)
        for sp in touched:
            self._fire_end(sp)

    def attach_child(self, record: dict, label: str | None = None) -> None:
        label = (label or self._live_child_turns.get(record.get("turn_id"))
                 or record.get("label") or "subagent")
        events: list[dict] = []
        touched: list[Span] = []
        with self._lock:
            live_map = self._live_children.pop(label, None)
            if live_map is not None:
                # Streamed live: reconcile ends/attrs the frames may have
                # missed (child force-closed mid-span), never re-insert.
                self._live_child_turns.pop(record.get("turn_id"), None)
                for r in record.get("spans") or []:
                    sp = live_map.get(r["seq"])
                    if sp is None:
                        continue
                    sp.attrs.update(r.get("attrs") or {})
                    sp.attrs.setdefault("by", label)
                    if sp.end is None:
                        if r.get("duration_ms") is not None:
                            sp.end = sp.start + r["duration_ms"]
                        else:
                            sp.end = _now()
                            sp.attrs.setdefault("incomplete", True)
                        touched.append(sp)
            else:
                target = self._find_tool_span(self.root, open_only=True)
                if target is None:
                    target = self._find_tool_span(self.root, open_only=False)
                if target is None:
                    logger.warning("child trace attach: no tool span open, "
                                   "dropping %s subtree", label)
                    return
                # Map the child's epoch timestamps back onto this collector's
                # perf frame: child epoch0 anchors the offset.
                child_epoch0 = record.get("turn_started_at") or self._epoch(self.root)
                base = self.root.start + (child_epoch0 - self.epoch0)
                seq_map: dict[int, Span] = {}
                for r in record.get("spans") or []:
                    sp = Span(r["name"], r["kind"],
                              base + (r.get("started_at") or child_epoch0) - child_epoch0)
                    sp.end = sp.start + (r.get("duration_ms") or 0.0)
                    sp.attrs = dict(r.get("attrs") or {})
                    sp.attrs.setdefault("by", label)
                    parent = seq_map.get(r.get("parent_seq"), target) \
                        if r.get("parent_seq") is not None else target
                    parent.children.append(sp)
                    self._seq += 1
                    sp.seq = self._seq
                    sp.parent_seq = parent.seq
                    self._spans.append(sp)
                    seq_map[r["seq"]] = sp
                    events.append(self._start_event(sp, attach=True))
        for ev in events:
            self._fire(ev)
        for sp in touched:
            self._fire_end(sp)

    @staticmethod
    def _find_tool_span(sp: Span, open_only: bool) -> Span | None:
        best = None
        if sp.kind in _TOOL_LIKE and (sp.end is None if open_only else True):
            best = sp
        for c in sp.children:
            found = TraceCollector._find_tool_span(c, open_only)
            if found is not None:
                # deepest open span wins (approval etc. can't contain it)
                if best is None or found.start >= best.start:
                    best = found
        return best

    # ---- finish + record --------------------------------------------------

    def finish(self, status: str | None = None) -> dict:
        """Close all open spans (idempotent), sweep owned_ms per span, return
        the record. Force-closed spans fire their end frame here — live
        consumers would otherwise spin forever on rows that never settle."""
        events: list[Span] = []
        with self._lock:
            now = _now()
            self.status = status
            if not self._finished:
                self._finished = True
                while len(self._stack) > 1:
                    sp = self._stack.pop()
                    sp.end = now
                    sp.attrs.setdefault("incomplete", True)
                self._close_dangling(self.root, now)
                self.root.end = now
                self._sweep_owned()
                for sp in self._spans:
                    if sp.attrs.get("incomplete"):
                        events.append(sp)
        for sp in events:
            self._fire_end(sp)
        return self._build_record()

    def _close_dangling(self, sp: Span, now: float) -> None:
        # Force-close forked spans whose worker died without fork_end —
        # otherwise they report duration 0 and the waterfall breaks.
        for c in sp.children:
            if c.end is None:
                c.end = now
                c.attrs.setdefault("incomplete", True)
            self._close_dangling(c, now)

    def _sweep_owned(self) -> None:
        """Deepest-wins sweep: every instant of the turn goes to the deepest
        active span (root included — its owned time is exactly the gap)."""
        events: list[tuple] = []

        def walk(sp: Span, depth: int) -> None:
            end = sp.end if sp.end is not None else sp.start
            events.append((sp.start, 1, depth, sp))
            events.append((end, -1, depth, sp))
            for c in sp.children:
                walk(c, depth + 1)

        walk(self.root, 0)
        # starts (+1) before ends (-1) at the same timestamp — a zero-width
        # span must add before its own remove; ties at the same depth resolve
        # to the earliest-added span (deterministic "first-start wins")
        events.sort(key=lambda e: (e[0], -e[1]))

        active: list[tuple] = []
        prev: float | None = None
        for t, delta, depth, sp in events:
            if prev is not None and t > prev and active:
                deepest = max(d for d, _ in active)
                owner = next(s for d, s in active if d == deepest)
                owner.owned += t - prev
            if delta == 1:
                active.append((depth, sp))
            else:
                active.remove((depth, sp))
            prev = t

    def _build_record(self) -> dict:
        total = (self.root.end if self.root.end is not None else self.root.start) - self.root.start
        counts = {"model_calls": 0, "tool_calls": 0, "approval_waits": 0,
                  "clarify_waits": 0, "compressions": 0}
        top_tools: list[dict] = []
        for sp in self._spans:
            if sp.kind == "model":
                counts["model_calls"] += 1
            elif sp.kind == "tool" and sp.end is not None:
                counts["tool_calls"] += 1
                entry = {"name": sp.name,
                         "duration_ms": round((sp.end - sp.start), 1)}
                for c in sp.children:
                    if c.kind == "approval" and c.end is not None:
                        entry["approval_ms"] = round(c.end - c.start, 1)
                top_tools.append(entry)
            elif sp.kind == "approval":
                counts["approval_waits"] += 1
            elif sp.kind == "clarify":
                counts["clarify_waits"] += 1
            elif sp.kind == "compress":
                counts["compressions"] += 1
        top_tools.sort(key=lambda t: t["duration_ms"], reverse=True)

        attribution = {b: 0.0 for b in _BUCKETS}
        for sp in self._spans:
            bucket = bucket_for(sp.kind)
            if bucket and sp.owned:
                attribution[bucket] += sp.owned
        attribution["gap"] = self.root.owned
        attribution = {k: round(v, 1) for k, v in attribution.items()}

        return {
            "turn_id": self.turn_id,
            "session_key": self.session_key,
            "session_id": self.session_id,
            "status": self.status,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "turn_started_at": round(self.epoch0, 1),
            "total_ms": round(total, 1),
            "attribution": attribution,
            "counts": counts,
            "top_tools": top_tools[:8],
            "spans": [{
                "seq": sp.seq, "parent_seq": sp.parent_seq,
                "name": sp.name, "kind": sp.kind,
                "started_at": self._epoch(sp),
                "duration_ms": round((sp.end if sp.end is not None else sp.start) - sp.start, 1),
                "owned_ms": round(sp.owned, 1),
                **({"tool_call_id": sp.ref} if sp.ref else {}),
                **({"attrs": sp.attrs} if sp.attrs else {}),
            } for sp in self._spans],
        }
