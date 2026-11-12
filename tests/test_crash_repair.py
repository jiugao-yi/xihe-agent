"""Crash-recovery regression coverage (2026-11 review): the suite documented
``_repair_dangling_tool_calls`` as a tested invariant ("Don't strip these")
but never asserted it. An interrupted turn leaves assistant tool_calls without
results — the OpenAI-compatible API rejects that history on resume unless the
repair appends error results.
"""

from core.agent.agent import XiheAgent


def _turn_with_dangling_call():
    return [
        {"role": "user", "content": "run the tool"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_1", "type": "function",
             "function": {"name": "test_echo", "arguments": "{}"}},
        ]},
        # The turn died here — no tool result row ever persisted.
        {"role": "user", "content": "next message"},
    ]


def test_repair_appends_error_result_for_unanswered_call():
    repaired = XiheAgent._repair_dangling_tool_calls(_turn_with_dangling_call())
    tool_rows = [m for m in repaired if m.get("role") == "tool"]
    assert any(m.get("tool_call_id") == "call_1" for m in tool_rows), \
        "dangling tool_call left unanswered — API would reject the history"


def test_repair_leaves_answered_calls_alone():
    msgs = _turn_with_dangling_call()
    msgs.insert(2, {"role": "tool", "tool_call_id": "call_1", "content": '{"ok": true}'})
    repaired = XiheAgent._repair_dangling_tool_calls(msgs)
    tool_rows = [m for m in repaired if m.get("role") == "tool"]
    assert len(tool_rows) == 1  # no synthetic duplicate injected


def test_repair_covers_parallel_tool_calls():
    msgs = [
        {"role": "user", "content": "run two"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_a", "type": "function",
             "function": {"name": "test_echo", "arguments": "{}"}},
            {"id": "call_b", "type": "function",
             "function": {"name": "test_echo", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "call_a", "content": '{"ok": 1}'},
        # call_b's result was lost in the crash
    ]
    repaired = XiheAgent._repair_dangling_tool_calls(msgs)
    answered = {m.get("tool_call_id") for m in repaired if m.get("role") == "tool"}
    assert {"call_a", "call_b"} <= answered
