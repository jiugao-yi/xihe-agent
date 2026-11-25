"""ContextCompressor per-session summary isolation.

SharedContext shares one compressor across every chat — the progressive
summary (PREVIOUS SUMMARY) must be scoped per session or chat A's compaction
prompt carries chat B's summary. Source of truth: the compactions table via
the store functions (stubbed here in memory).
"""
from types import SimpleNamespace

import pytest

from core.agent.compressor import ContextCompressor
from core.session import message_store, session_store


class FakeAux:
    def __init__(self):
        self.prompts = []

    def call_llm(self, task, messages, max_tokens):
        self.prompts.append(messages[0]["content"])
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=f"summary#{len(self.prompts)}"))])


def _msgs(n=20):
    out = [{"role": "system", "content": "s", "_id": "m0"},
           {"role": "user", "content": "hi", "_id": "m1"}]
    for i in range(n):
        out.append({"role": "assistant", "content": f"answer {i} " * 50,
                    "_id": f"a{i}"})
        out.append({"role": "user", "content": f"next {i}", "_id": f"u{i}"})
    return out


@pytest.fixture
def fake_stores(monkeypatch):
    """In-memory session entries + compactions, stubbed at the store layer."""
    entries = {"chat:A": SimpleNamespace(session_id="sid:A"),
               "chat:B": SimpleNamespace(session_id="sid:B")}
    compactions: dict[str, list] = {}
    monkeypatch.setattr(session_store, "get_entry", lambda key: entries.get(key))
    monkeypatch.setattr(message_store, "add_compaction",
                        lambda sid, head_end_id, tail_start_id, summary,
                        summary_role="user":
                        compactions.setdefault(sid, []).append(
                            {"id": f"c{len(compactions)}", "summary": summary}))
    monkeypatch.setattr(message_store, "latest_compaction",
                        lambda sid: compactions.get(sid)[-1]
                        if compactions.get(sid) else None)
    return compactions


def test_previous_summary_isolated_per_session(fake_stores):
    aux = FakeAux()
    c = ContextCompressor(context_length=4000, threshold_percent=0.05,
                          aux=aux)

    c.compress(_msgs(), session_key="chat:A", session_id="sid:A")
    assert "PREVIOUS SUMMARY" not in aux.prompts[0]

    c.compress(_msgs(), session_key="chat:B", session_id="sid:B")
    # B's first compaction must NOT see A's summary
    assert "PREVIOUS SUMMARY" not in aux.prompts[1]

    c.compress(_msgs(), session_key="chat:A", session_id="sid:A")
    # A's second compaction resumes from A's own summary only
    assert "summary#1" in aux.prompts[2]
    assert "summary#2" not in aux.prompts[2]
