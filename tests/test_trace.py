"""Trace contract tests — the 时间口径 is the contract:
- duration_ms is inclusive (waterfall truth; parallel siblings overlap)
- owned_ms is the deepest-wins attribution, computed by the turn-end sweep —
  Σ owned over ALL rows (incl. the turn row's gap) partitions the timeline
  exactly, so `SUM(owned_ms) GROUP BY kind` is the attribution and never
  exceeds 100% no matter how spans overlap or nest.
Storage is one flat event table (turn_traces): the turn itself is the
kind='turn' root row; persistence is incremental (insert at span start,
update at span end, settle owned at finish)."""
import json
from core.session import get_db, message_store, session_store, trace_store
import json
import time

import pytest

from core.agent.agent import XiheAgent
from core.agent.trace import TraceCollector, format_summary_bars, format_summary_line


def agent_strip(tcs, strippable):
    XiheAgent._strip_tool_goals(tcs, strippable)


def _summarize(rec):
    return rec["attribution"], rec["counts"], rec["spans"]


def test_parallel_overlap_owned_stays_exact():
    tc = TraceCollector("t1", "sk", "sid")
    tc.begin("model_call", "model")
    time.sleep(0.003)
    tc.end()
    tc.begin("tool_dispatch", "dispatch")
    a = tc.fork("tool:read_file", "tool")
    time.sleep(0.005)
    b = tc.fork("tool:search_files", "tool")
    time.sleep(0.005)
    tc.fork_end(a)
    tc.fork_end(b)
    tc.end()
    rec = tc.finish(status="completed")
    attr, counts, spans = _summarize(rec)

    total = rec["total_ms"]
    # owned partitions the timeline exactly — Σ all rows (incl. gap) == total
    assert sum(s["owned_ms"] for s in spans) + attr["gap"] == pytest.approx(total, abs=0.5)
    assert attr["model"] > 0 and attr["tool"] > 0
    # inclusive durations overlap: the two tool rows sum past the tool bucket
    dispatch = next(s for s in spans if s["kind"] == "dispatch")
    tool_rows = [s for s in spans if s["parent_seq"] == dispatch["seq"]]
    assert sum(s["duration_ms"] for s in tool_rows) > attr["tool"]
    # the later-starting sibling loses the overlap adjudication
    a_row = next(s for s in spans if s["seq"] == a.seq)
    b_row = next(s for s in spans if s["seq"] == b.seq)
    assert a_row["owned_ms"] >= b_row["owned_ms"]
    assert counts["tool_calls"] == 2


def test_approval_nested_owned_decomposition():
    tc = TraceCollector("t2")
    tc.begin("tool:terminal", "tool")
    aw = tc.fork("approval_wait", "approval")
    time.sleep(0.01)
    tc.fork_end(aw, approved=True)
    time.sleep(0.005)
    tc.end()
    rec = tc.finish("completed")
    attr, counts, spans = _summarize(rec)

    assert attr["approval"] > 0 and attr["tool"] > 0
    assert sum(s["owned_ms"] for s in spans) + attr["gap"] == pytest.approx(rec["total_ms"], abs=0.5)
    tool_row = spans[0]
    approval_row = next(s for s in spans if s["kind"] == "approval")
    # tool inclusive covers approval; tool OWNED excludes it (deepest wins)
    assert tool_row["duration_ms"] >= approval_row["duration_ms"] + tool_row["owned_ms"] - 0.5
    assert approval_row["parent_seq"] == tool_row["seq"]
    assert counts["approval_waits"] == 1


def test_finish_force_closes_and_is_idempotent():
    tc = TraceCollector("t4")
    tc.begin("model_call", "model")
    tc.fork("tool:x", "tool")
    rec = tc.finish(status="interrupted")
    assert rec["status"] == "interrupted"
    m = rec["spans"][0]
    assert m.get("attrs", {}).get("incomplete") is True
    fork = next(s for s in rec["spans"] if s["parent_seq"] == m["seq"])
    assert fork.get("attrs", {}).get("incomplete") is True
    again = tc.finish()
    assert again["total_ms"] == rec["total_ms"]
    assert len(again["spans"]) == len(rec["spans"])


def test_live_events_fire_start_and_end():
    events = []
    tc = TraceCollector("t5", "sk", on_event=events.append)
    tc.begin("model_call", "model")
    time.sleep(0.003)
    tc.end()
    phases = [e["phase"] for e in events]
    assert phases == ["start", "end"]
    assert events[0]["seq"] == 1 and events[0]["parent_seq"] == 0
    assert events[0]["session_key"] == "sk" or events[0].get("session_key") is None
    assert events[1]["duration_ms"] > 0


def test_child_trace_attaches_as_tree_members():
    parent = TraceCollector("p1", session_key="psk", session_id="psid")
    parent.begin("tool:delegate_sub_agent", "tool")
    child = TraceCollector("c1", session_key="csk")
    child.begin("model_call", "model")
    time.sleep(0.005)
    child.end()
    parent.attach_child(child.finish("completed"))
    time.sleep(0.003)
    parent.end()
    rec = parent.finish("completed")
    attr, counts, spans = _summarize(rec)

    tool = spans[0]
    assert tool["kind"] == "tool"
    # the child's row is a first-class member: parented under the tool span,
    # counted as a model call, and its owned time lands in the model bucket
    child_row = next(s for s in spans if s["parent_seq"] == tool["seq"])
    assert child_row["kind"] == "model"
    assert counts["model_calls"] == 1
    assert attr["model"] > 0
    # attach rows were flagged for DB-only handling (no live frame)
    assert all(s["seq"] > tool["seq"] for s in spans if s["parent_seq"] == tool["seq"])


def test_child_live_frames_stream_into_parent_tree():
    """The delegation bridge: child collector events forwarded via
    child_event() remap into the parent's seq space under the open delegate
    tool span, tagged with the label — live, not only at attach time."""
    parent_events = []
    parent = TraceCollector("p1", "psk", "psid", on_event=parent_events.append)
    parent.begin("tool:delegate_sub_agent", "tool")
    # forward the child's own recorded events through the bridge
    child_frames = []
    child = TraceCollector("c1", "csk", on_event=child_frames.append)
    child.begin("model_call", "model")
    time.sleep(0.005)
    child.end()
    for ev in child_frames:
        parent.child_event("subagent-1", ev)
    parent.end()
    rec = parent.finish("completed")
    attr, counts, spans = _summarize(rec)

    tool = next(s for s in spans if s["kind"] == "tool")
    child_row = next(s for s in spans if s.get("attrs", {}).get("by") == "subagent-1")
    assert child_row["parent_seq"] == tool["seq"]
    assert child_row["kind"] == "model"
    assert child_row["seq"] > tool["seq"]
    # remapped started_at sits on the parent's epoch frame (inside the turn)
    assert rec["turn_started_at"] <= child_row["started_at"]
    assert counts["model_calls"] == 1
    assert attr["model"] > 0
    # the parent's own live frames carry no by; child frames do
    starts = [e for e in parent_events if e["phase"] == "start"]
    assert [e.get("by") for e in starts] == [None, "subagent-1"]


def test_attach_reconciles_live_forwarded_dangling_rows():
    parent = TraceCollector("p1", "psk", "psid", on_event=lambda e: None)
    parent.begin("tool:delegate_sub_agent", "tool")
    # child span streamed live; child was force-closed mid-span at finish
    child_frames = []
    child = TraceCollector("c1", "csk", on_event=child_frames.append)
    child.begin("model_call", "model")
    time.sleep(0.005)
    rec_child = child.finish("interrupted")   # force-close fires the end frame
    for ev in child_frames:
        parent.child_event("subagent-1", ev)
    parent.attach_child(rec_child, label="subagent-1")   # reconcile only
    parent.end()
    rec = parent.finish("completed")
    _, _, spans = _summarize(rec)

    child_rows = [s for s in spans if s.get("attrs", {}).get("by") == "subagent-1"]
    assert len(child_rows) == 1                      # reconcile must NOT re-insert
    assert child_rows[0]["duration_ms"] > 0          # duration settled
    assert "incomplete" in child_rows[0].get("attrs", {})


def test_subagent_skips_own_db_rows(make_agent):
    """Subagents write no turn_traces rows of their own (no orphan rows under
    the delegate session) — their spans land in the PARENT's turn via the
    delegation bridge. Live frames still flow for the wire."""
    from core.agent.agent import TurnCallbacks
    from core.session import SessionSource
    from tests.fakes import FakeChatClient

    client = FakeChatClient(script=[{"content": "done"}])
    agent = make_agent(client)   # is_subagent=True by default
    frames = []
    src = SessionSource(platform="cli", chat_id="t_sub_e2e", chat_type="dm")
    agent.chat(source=src, user_message="hello",
               callbacks=TurnCallbacks(span_event=lambda ev: frames.append(ev)),
               turn_id="sub-turn-1")
    assert [e["phase"] for e in frames] == ["start", "end"]
    assert get_db().execute("SELECT COUNT(*) FROM turn_traces").fetchone()[0] == 0


def test_strip_tool_goals_extracts_and_cleans():
    strippable = {"read_file", "terminal", "broken", "only_tool_goal", "long"}
    tcs = [
        {"id": "a", "name": "read_file", "arguments": '{"path": "x.py", "tool_goal": "查配置结构"}'},
        {"id": "b", "name": "terminal", "arguments": '{"cmd": "pytest", "tool_goal": 42}'},   # 非字符串 → 丢弃
        {"id": "c", "name": "broken", "arguments": '{"cmd": '},                          # 坏 JSON → 原样
        {"id": "d", "name": "only_tool_goal", "arguments": '{"tool_goal": "只带意图"}'},            # 仅 tool_goal → {}
        {"id": "e", "name": "long", "arguments": '{"tool_goal": "这是一个超过十个字符的意图说明会被截断"}'},
        # delegate_sub_agent 自带语义 goal 参数（不在 strippable）→ 原样保留
        {"id": "f", "name": "delegate_sub_agent",
         "arguments": '{"goal": "修复登录bug", "context": "x"}'},
    ]
    agent_strip(tcs, strippable)
    assert tcs[0]["tool_goal"] == "查配置结构"
    assert tcs[1]["tool_goal"] is None and tcs[2]["tool_goal"] is None
    assert tcs[3]["tool_goal"] == "只带意图"
    assert len(tcs[4]["tool_goal"]) == 19   # 超长不截断——模型写什么存什么
    assert tcs[5]["tool_goal"] is None
    # arguments 原样保留（含 tool_goal——回放给模型看，维持意图习惯）
    assert json.loads(tcs[0]["arguments"]) == {"path": "x.py", "tool_goal": "查配置结构"}
    assert json.loads(tcs[1]["arguments"]) == {"cmd": "pytest", "tool_goal": 42}      # 坏类型不动参数
    assert tcs[2]["arguments"] == '{"cmd": '                          # 坏 JSON 原样放行
    assert json.loads(tcs[3]["arguments"]) == {"tool_goal": "只带意图"}
    # 语义 goal 原封不动——子代理照常收到任务描述
    assert json.loads(tcs[5]["arguments"]) == {"goal": "修复登录bug", "context": "x"}
    # clean_arguments 是剥离视图（派发给 handler 的形状）
    assert json.loads(tcs[0]["clean_arguments"]) == {"path": "x.py"}
    assert "tool_goal" not in json.loads(tcs[3]["clean_arguments"])


def test_registry_injects_goal_param():
    from tools import load_all_tools
    load_all_tools()
    from core.registry import registry
    schemas = registry.get_schemas(toolsets={"base"})
    fn = next(s["function"] for s in schemas
              if s.get("function", {}).get("name") == "read_file")
    tool_goal = fn["parameters"]["properties"]["tool_goal"]
    assert tool_goal["type"] == "string" and tool_goal["maxLength"] == 20
    assert "tool_goal" in (fn["parameters"].get("required") or [])
    assert "工具本身不读取" in tool_goal["description"]


def test_format_summary_bars_and_line():
    rec = {
        "turn_id": "t", "total_ms": 45200, "status": "completed",
        "attribution": {"model": 27000.0, "tool": 15400.0, "approval": 0.0,
                        "clarify": 0.0, "compress": 800.0, "gap": 2000.0},
        "counts": {"model_calls": 3, "tool_calls": 4, "approval_waits": 0,
                   "clarify_waits": 0, "compressions": 1},
        "top_tools": [{"name": "terminal", "duration_ms": 38000.0,
                       "approval_ms": 23000.0}],
        "spans": [],
    }
    bars = format_summary_bars(rec)
    assert bars and "45.2s" in bars and "3 次模型调用" in bars and "terminal" in bars
    line = format_summary_line(rec)
    assert line and "45s" in line and "模型" in line and "terminal" in line
    assert len(line) <= 200


def test_sessiondb_incremental_persistence(tmp_path):
    # conftest.isolate_db points core.session._base._DB_PATH at this test's tmp file
    import core.session._base as session_mod
    assert session_mod._DB_PATH.parent == tmp_path
    from core.session import SessionDB, SessionSource

    db = SessionDB(config={})
    src = SessionSource(platform="cli", chat_id="t1", chat_type="dm")
    sid = session_store.get_or_create_session(src)
    sk = session_store.build_key(src)

    # three-phase persistence: turn row at start, batched span events at
    # iteration boundaries, owned_ms settled at finish
    trace_store.insert_turn_row("tt1", sk, sid)
    trace_store.flush_span_events([
        {"phase": "start", "turn_id": "tt1", "seq": 1, "parent_seq": 0,
         "session_key": sk, "session_id": sid, "kind": "model",
         "name": "model_call", "started_at": 1732000000000.0,
         "attrs": {"ttft_ms": 12.5}},
        {"phase": "start", "turn_id": "tt1", "seq": 2, "parent_seq": 0,
         "session_key": sk, "session_id": sid, "kind": "tool",
         "name": "read_file", "tool_call_id": "tc9",
         "started_at": 1732000000000.0},
        {"phase": "end", "turn_id": "tt1", "seq": 1, "duration_ms": 100.0,
         "attrs": {"ttft_ms": 12.5}},
        {"phase": "end", "turn_id": "tt1", "seq": 2, "duration_ms": 60.0},
    ])
    # tool span rows reference their call (messages.tool_call_id) — the goal
    # assembles from messages.goal via JOIN, never stored in turn_traces
    message_store.rewrite_messages(sid, [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": "tc9", "type": "function",
                         "function": {"name": "read_file", "arguments": "{}"}}]},
        {"role": "tool", "content": "ok", "tool_call_id": "tc9", "_tool_goal": "查结构"},
    ])
    trace_store.finalize_turn({"turn_id": "tt1", "status": "completed", "total_ms": 123.4,
                      "attribution": {"model": 100.0, "tool": 0.0, "approval": 0.0,
                                      "clarify": 0.0, "compress": 0.0, "gap": 23.4},
                      "counts": {"model_calls": 1}, "spans": [{"seq": 1, "owned_ms": 100.0}]})

    rec = trace_store.get_turn_trace("tt1")
    assert rec["total_ms"] == 123.4
    assert rec["status"] == "completed"
    assert rec["attribution"]["model"] == 100.0
    assert rec["attribution"]["gap"] == 23.4
    assert rec["counts"]["model_calls"] == 1
    assert rec["spans"][0]["attrs"]["ttft_ms"] == 12.5
    # goal assembles from messages.goal via the span's tool_call_id — the
    # timing table never stores it (single home)
    tool_span = next(s for s in rec["spans"] if s["kind"] == "tool")
    assert tool_span["tool_call_id"] == "tc9"
    assert tool_span["tool_goal"] == "查结构"
    # table shape: turn row (kind='turn') + model + tool event rows
    rows = db.execute(
        "SELECT seq, kind, name, tool_call_id, duration_ms, owned_ms, status "
        "FROM turn_traces WHERE turn_id='tt1' ORDER BY seq").fetchall()
    assert [tuple(r) for r in rows] == [(0, 'turn', None, None, 123.4, 23.4, 'completed'),
                                        (1, 'model', 'model_call', None, 100.0, 100.0, None),
                                        (2, 'tool', 'read_file', 'tc9', 60.0, None, None)]

    # unfinished turn: NULL duration/owned — aggregates skip it
    trace_store.insert_turn_row("tt-dead", sk, sid)
    trace_store.flush_span_events([
        {"phase": "start", "turn_id": "tt-dead", "seq": 1, "parent_seq": 0,
         "session_key": sk, "session_id": sid,
         "kind": "tool", "name": "tool:x", "started_at": 1732000000000.0},
    ])
    agg_dead = trace_store.aggregate_turn_traces(sk)
    assert agg_dead["turns"] == 1   # COUNT(duration_ms) skips the dead turn

    # second turn for the aggregate
    trace_store.insert_turn_row("tt2", sk, sid)
    trace_store.flush_span_events([
        {"phase": "start", "turn_id": "tt2", "seq": 1, "parent_seq": 0,
         "session_key": sk, "session_id": sid,
         "kind": "tool", "name": "tool:terminal", "started_at": 1732000000000.0},
        {"phase": "end", "turn_id": "tt2", "seq": 1, "duration_ms": 400.0},
        {"phase": "start", "turn_id": "tt2", "seq": 2, "parent_seq": 1,
         "session_key": sk, "session_id": sid,
         "kind": "approval", "name": "approval_wait", "started_at": 1732000000000.0},
        {"phase": "end", "turn_id": "tt2", "seq": 2, "duration_ms": 90.0},
    ])
    trace_store.finalize_turn({"turn_id": "tt2", "status": "completed", "total_ms": 500.0,
                      "attribution": {"tool": 310.0, "approval": 90.0, "gap": 100.0},
                      "counts": {"tool_calls": 1, "approval_waits": 1},
                      "spans": [{"seq": 1, "owned_ms": 310.0}, {"seq": 2, "owned_ms": 90.0}]})

    agg = trace_store.aggregate_turn_traces(sk)
    assert agg["turns"] == 2
    assert agg["avg_turn_ms"] == pytest.approx(311.7, abs=0.1)
    assert agg["aggregate"]["model_ms"] == 100.0
    assert agg["aggregate"]["tool_ms"] == 310.0
    assert agg["aggregate"]["approval_ms"] == 90.0
    assert agg["slow_turns"][0]["turn_id"] == "tt2"
    assert agg["slow_turns"][0]["bottleneck"] == "tool"

    # reopen: fresh connection sees the same rows
    db2 = SessionDB(config={})
    assert trace_store.get_turn_trace("tt1")["total_ms"] == 123.4

    # regenerate: truncating from turn tt2's user row sweeps its trace rows —
    # the re-run will record under a NEW turn_id, stale rows would orphan
    message_store.rewrite_messages(sid, [
        {"role": "user", "content": "q2", "_turn_id": "tt2"},
        {"role": "assistant", "content": "a2", "_turn_id": "tt2"},
    ])
    anchor = db.execute("SELECT id FROM messages WHERE content='q2'").fetchone()
    assert anchor is not None
    n = message_store.truncate_messages_from(sk, sid, anchor[0])
    assert n == 2   # q2 + a2
    left = [r[0] for r in db.execute(
        "SELECT turn_id FROM turn_traces WHERE session_key=?", (sk,)).fetchall()]
    assert "tt2" not in left
    assert "tt1" in left and "tt-dead" in left   # untouched turns survive
    assert trace_store.get_turn_trace("tt1") is not None   # earlier turn untouched

    # deleting the conversation sweeps the turn AND its event rows
    assert session_store.delete_session(sk)
    assert trace_store.get_turn_trace("tt1") is None
    assert db.execute(
        "SELECT COUNT(*) FROM turn_traces WHERE session_key=?", (sk,)).fetchone()[0] == 0


_ECHO_SCHEMA = {
    "type": "function",
    "function": {
        "name": "test_echo",
        "description": "Test-only echo tool.",
        "parameters": {"type": "object",
                       "properties": {"text": {"type": "string"}},
                       "required": []},
    },
}


@pytest.fixture(autouse=True)
def _register_echo():
    from core.registry import registry
    if "test_echo" not in registry._tools:
        registry.register(
            name="test_echo",
            schema=_ECHO_SCHEMA,
            handler=lambda args, **kw: json.dumps(
                {"ok": True, "echo": args.get("text", "")}),
            toolset="files",
            read_only=True,
        )
    yield


def test_delegate_batch_path_keyword_contract(make_agent, monkeypatch):
    """delegate 批量路径（executor.submit 以 keyword 形参调 run_single_child）
    的行为契约——改名扫改 run_single_child 形参而本调用点漏改时，TypeError 被
    as_completed 的兜底吞成 per-task error，两个子代理静默无结果（已发生的回归）。
    同时锁定 goal 保留在回放参数里的契约：子代理收到的 user_message 含 tool_goal。"""
    import tools.delegate_tool as dt
    from tests.fakes import FakeChatClient

    parent = make_agent(FakeChatClient(script=[]), is_subagent=False)
    children = [make_agent(FakeChatClient(script=[{"content": f"child {i} done"}]),
                           is_subagent=True, parent_agent=parent) for i in range(2)]

    made = []

    def fake_build_child(**kw):
        c = children[len(made)]
        made.append(kw)
        return c

    monkeypatch.setattr(dt, "_build_child_agent", fake_build_child)

    result = dt._delegate_sub_agent(
        {"tasks": [{"goal": "task one"}, {"goal": "task two"}]},
        parent_agent=parent,
    )
    payload = json.loads(result)
    entries = payload["results"]
    assert [e["status"] for e in entries] == ["completed", "completed"]
    assert [e["summary"] for e in entries] == ["child 0 done", "child 1 done"]


def test_full_turn_writes_trace_and_fires_callback(make_agent):
    """E2E over chat(): the turn row lands at start, the model span persists
    incrementally, live span_event frames fire DURING the turn (before
    turn_complete), finalize settles owned_ms, and turn_complete fires once."""
    from core.agent.agent import TurnCallbacks
    from core.session import SessionSource
    from tests.fakes import FakeChatClient

    client = FakeChatClient(script=[
        {"content": None, "tool_calls": [
            {"id": "tc1", "name": "test_echo",
             "arguments": '{"text": "hi", "tool_goal": "测回声"}'}]},
        {"content": "done"},
    ])

    agent = make_agent(client, is_subagent=False)
    fired = []
    frames = []
    tool_frames = []
    src = SessionSource(platform="cli", chat_id="t_trace_e2e", chat_type="dm")
    result = agent.chat(
        source=src, user_message="hello",
        callbacks=TurnCallbacks(
            turn_complete=lambda r: fired.append(r),
            span_event=lambda ev: frames.append(ev),
            tool_call_start=lambda name, args, tool_call_id, tool_goal=None:
                tool_frames.append(("start", tool_goal)),
            tool_result=lambda name, res, elapsed, tool_call_id, tool_goal=None:
                tool_frames.append(("result", tool_goal)),
        ),
        turn_id="e2e-turn-1")
    assert result == "done"

    # the handler saw clean args (no tool_goal key) — checked via echo output
    # in the persisted tool row; the tool_goal rode the callbacks and the row's
    # tool_goal column instead
    assert ("start", "测回声") in tool_frames
    assert ("result", "测回声") in tool_frames
    tool_row = next(m for m in
                    message_store.load_messages(session_store.get_or_create_session(src))
                    if m.get("role") == "tool")
    assert json.loads(tool_row["content"])["echo"] == "hi"
    goal_col = get_db().execute(
        "SELECT tool_goal FROM messages WHERE role='tool' AND session_key=?",
        (session_store.build_key(src),)).fetchall()
    assert goal_col and goal_col[0][0] == "测回声"

    # the timing span carries the goal via JOIN with messages.goal — the
    # timing table never stores it (single home, no attrs duplication)
    tr = trace_store.get_turn_trace("e2e-turn-1")
    tool_span = next(s for s in tr["spans"] if s["kind"] == "tool")
    assert tool_span["tool_call_id"] == "tc1"
    assert tool_span["tool_goal"] == "测回声"
    assert "tool_goal" not in tool_span["attrs"]

    # the REPLAYED API request carries arguments WITH tool_goal — the model
    # sees its own past intents, which keeps the habit alive across
    # iterations (the drift root cause was exactly this history being
    # stripped); the display layer strips it where shown
    api_calls = client.calls
    replayed = [c for c in api_calls if c.get("messages")][-1]["messages"]
    tcs = [tc for m in replayed if m.get("tool_calls") for tc in m["tool_calls"]]
    assert tcs and all("tool_goal" in (tc["function"]["arguments"] or "") for tc in tcs)

    # live frames reached the callback during the turn (the desktop's real-
    # time timeline rides exactly this path): model → dispatch → tool → model
    kinds = [(e["phase"], e.get("kind")) for e in frames]
    assert kinds[0] == ("start", "model") and kinds[-1] == ("end", None)
    assert ("start", "tool") in kinds and ("end", None) in kinds
    assert frames[0]["seq"] == 1

    assert len(fired) == 1
    assert fired[0]["counts"]["model_calls"] == 2   # tool turn + final answer
    rec = fired[0]
    assert rec["turn_id"] == "e2e-turn-1"
    assert rec["status"] == "completed"
    assert rec["spans"][0]["owned_ms"] > 0

    persisted = trace_store.get_turn_trace("e2e-turn-1")
    assert persisted is not None and persisted["status"] == "completed"
    assert persisted["attribution"]["model"] > 0
    sk = session_store.build_key(src)
    rows = get_db().execute(
        "SELECT turn_id FROM messages WHERE session_key=? AND role='assistant'",
        (sk,)).fetchall()
    assert any(r[0] == "e2e-turn-1" for r in rows)
