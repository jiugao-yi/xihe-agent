"""Contract (2026-11 review): sandbox-issued file writes hit the approval
gate as a DETERMINISTIC DENY — no interactive card (a card can't outwait the
script's budget and a parked ask would hog the conversation's single
mid-turn slot), while deny rules still enforce via the parent's config and
the hint points the model at the main write_file/patch surface. The pre-fix
dispatch was gate-free (silent approval bypass).
"""

import json

from tools import load_all_tools, registry

load_all_tools()


class _Parent:
    cwd = None
    config = {"approvals": {"mode": "manual", "ask": ["write_file"]}}
    _approval_shared = {"session_key": "t-deny"}

    def request_approval(self, *a, **k):
        # A card here is the bug this test pins: sandbox asks must resolve
        # through the deny stub, never park on the mid-turn slot.
        raise AssertionError("sandbox must never open an interactive approval card")


def test_sandbox_write_is_denied_without_card():
    result = json.loads(registry.dispatch("execute_code", json.dumps({
        "code": "from agent_tools import write_file\nprint(write_file('x.txt', 'hi'))",
        "enabled_tools": ["write_file"],
        "timeout": 60,
    }), parent_agent=_Parent()))

    assert result.get("status") == "success", result
    assert "沙箱内不弹审批卡" in result["output"]
