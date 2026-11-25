"""Budget warning regression (2026-11 review): the 70%/90% nudge used to be
embedded in the persisted tool-result JSON, so the row replayed into every
later turn as a standing "no more tool calls" instruction. The contract now:
the nudge rides the API view (folded by _prepare_api_messages) and never
reaches session history.
"""

import json
from core.session import message_store, session_store

from core.session import SessionDB, SessionSource
from tests.fakes import FakeChatClient


def test_warning_rides_api_view_but_not_history(make_agent):
    client = FakeChatClient(never_finish=True)
    agent = make_agent(client)
    src = SessionSource(platform="cli", chat_id="t_budget", chat_type="dm")

    agent.chat(source=src, user_message="loop forever", max_iterations=10)

    # Iteration 7 runs at progress 0.7 ≥ 0.7 → the nudge fires and must be
    # visible to the API calls of iterations 8+ (the loop keeps running to
    # the cap, so those calls happen).
    assert agent._last_exit_reason == "max_iterations"

    # The model saw the nudge in its API request…
    saw_warning = any(
        any("BUDGET" in str(m.get("content")) for m in call["messages"])
        for call in client.calls
    )
    assert saw_warning

    # …but the persisted history is clean: no warning in any tool row's
    # content, and no _budget_warning key survives a reload.
    db = SessionDB(config={})
    sid = session_store.get_or_create_session(src)
    rows = message_store.load_context_messages(sid)
    assert rows, "history was persisted"
    for m in rows:
        content = str(m.get("content", ""))
        assert "BUDGET" not in content, content
        assert "_budget_warning" not in m


def test_strip_handles_both_embedded_and_top_level_forms():
    from core.agent.agent import _strip_budget_warnings

    rows = [
        {"role": "tool", "content": json.dumps({"ok": 1, "_budget_warning": "[BUDGET: old]"})},
        {"role": "tool", "content": json.dumps({"ok": 2}), "_budget_warning": "[BUDGET: new]"},
        {"role": "tool", "content": json.dumps({"ok": 3})},
    ]
    _strip_budget_warnings(rows)
    assert json.loads(rows[0]["content"]) == {"ok": 1}
    assert "_budget_warning" not in rows[1]
    assert json.loads(rows[1]["content"]) == {"ok": 2}
    assert json.loads(rows[2]["content"]) == {"ok": 3}
