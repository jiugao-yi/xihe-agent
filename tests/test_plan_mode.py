"""Harness plan mode (core/agent/turn_layers.py + XiheAgent.chat(plan_mode)):
the roster is physically restricted to the base read-only floor for the turn
and restored afterwards. The plan is the turn's final reply, returned straight
to the user — nothing is persisted and no execution turn is launched; saving
and execution happen only when the user asks for them in a follow-up message.
"""

import json
from core.session import message_store, session_store


class TestPlanTurn:
    def test_plan_turn_restricts_tools_and_restores(self, make_agent):
        from tests.fakes import FakeChatClient

        client = FakeChatClient(script=[{"content": "plan body"}])
        # Plan mode is a main-agent feature — clarify is subagent_blocked.
        agent = make_agent(client, enabled_toolsets=["files", "terminal"],
                           is_subagent=False)
        from core.session import SessionSource
        src = SessionSource(platform="cli", chat_id="t-plan")

        result = agent.chat("plan something", source=src, plan_mode=True)

        # The API call saw ONLY the base read floor (+ clarify): no write/exec.
        sent = {t["function"]["name"] for t in client.calls[0].get("tools") or []}
        assert "read_file" in sent and "clarify" in sent
        assert "write_file" not in sent and "terminal" not in sent
        assert "plan body" in result
        # Roster restored after the turn.
        assert agent.enabled_toolsets >= {"files", "terminal", "base"}

    def test_plan_layer_in_prompt(self, make_agent):
        from tests.fakes import FakeChatClient

        client = FakeChatClient(script=[{"content": "ok"}])
        agent = make_agent(client, enabled_toolsets=["files"])
        from core.session import SessionSource
        src = SessionSource(platform="cli", chat_id="t-plan2")

        agent.chat("x", source=src, plan_mode=True)
        sys_text = json.dumps(client.calls[0].get("messages") or [], ensure_ascii=False)
        assert "PLAN MODE" in sys_text

    def test_normal_turn_unaffected(self, make_agent):
        from tests.fakes import FakeChatClient

        client = FakeChatClient(script=[{"content": "hi"}])
        agent = make_agent(client, enabled_toolsets=["files", "terminal"])
        from core.session import SessionSource
        src = SessionSource(platform="cli", chat_id="t-norm")

        agent.chat("hello", source=src)
        sent = {t["function"]["name"] for t in client.calls[0].get("tools") or []}
        assert "write_file" in sent and "terminal" in sent

    def test_plan_layer_text_never_persisted(self, make_agent):
        from tests.fakes import FakeChatClient

        client = FakeChatClient(script=[{"content": "my plan"}])
        agent = make_agent(client, enabled_toolsets=["files"], is_subagent=False)
        from core.session import SessionSource
        src = SessionSource(platform="cli", chat_id="t-hist")

        agent.chat("plan x", source=src, plan_mode=True)
        sid = session_store.get_or_create_session(src)
        rows = message_store.load_messages(sid)
        assert not any("PLAN MODE" in (r.get("content") or "") for r in rows)
