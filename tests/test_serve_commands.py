"""L0/L1 — the serve-side slash-command executor (serve/commands.py).

The dispatch contract: structured results {handled, reply, action, reset} —
handled:false means the caller sends the raw text to the agent instead
(/login, unknown /cmd); action carries caller-local UI ops (/clear /quit);
reset marks a conversation reset the endpoint must fan out as session_reset.
Store-backed commands run against the isolated DB (conftest.isolate_db).
"""
import pytest

from core.session import conv_bindings, session_store
from gateway.intent import is_stop_intent
from serve.commands import handle_command


def _ctx(**kw):
    base = {"config": {"model": "glm-test", "models": {}},
            "session_key": "agent:main:cli:dm:t1", "origin": "cli"}
    base.update(kw)
    return base


# ---- dispatch contract (pure) ----------------------------------------------

def test_ping_pong():
    r = handle_command("/ping", _ctx())
    assert r == {"handled": True, "reply": "pong", "action": None, "reset": False}


def test_clear_and_quit_are_actions_not_text():
    assert handle_command("/clear", _ctx())["action"] == "clear"
    r = handle_command("/quit", _ctx())
    assert r["action"] == "quit"
    # action-carrying results never leak the sentinel text to the agent
    assert not r["reply"]


def test_unknown_command_penetrates_to_agent():
    # Not handled → the caller sends the raw text as a turn (unified
    # bridge/CLI semantics). Only /-prefixed text reaches the executor.
    r = handle_command("/definitely-not-a-command", _ctx())
    assert r["handled"] is False


def test_login_penetrates_with_args_usage_without():
    assert handle_command("/login wiki", _ctx())["handled"] is False
    r = handle_command("/login", _ctx())
    assert r["handled"] is True and "Usage" in r["reply"]


def test_help_lists_core_commands():
    r = handle_command("/help", _ctx())
    for line in ("/model", "/resume", "/stop", "/compress"):
        assert line in r["reply"]


# ---- store-backed commands (isolated DB) -----------------------------------

def test_reset_marks_result_for_fanout():
    sk = "agent:main:cli:dm:t-reset"
    session_store.get_or_create_session_by_key(sk)
    r = handle_command("/reset", _ctx(session_key=sk))
    assert r["reset"] is True and "已重置" in r["reply"]
    # Unknown session → no reset marker, honest reply
    r = handle_command("/reset", _ctx(session_key="agent:main:cli:dm:ghost"))
    assert r["reset"] is False and "不存在" in r["reply"]


def test_stop_without_active_turn():
    r = handle_command("/stop", _ctx())
    assert r["handled"] and "没有正在运行" in r["reply"]


def test_model_switch_persists_per_session():
    session_store.get_or_create_session_by_key("agent:main:cli:dm:t1")
    cfg = {"model": "glm-test",
           "models": {"glm-test": {}, "glm-alt": {"context_length": 200000}}}
    r = handle_command("/model glm-alt", _ctx(config=cfg))
    assert r["handled"] and "Switched to glm-alt" in r["reply"]
    assert session_store.get_session_model("agent:main:cli:dm:t1") == "glm-alt"


def test_bind_requires_gateway_identity():
    r = handle_command("/bind", _ctx())
    assert "网关平台" in r["reply"]
    key = session_store.get_or_create_session_by_key("agent:main:cli:dm:target")
    r = handle_command("/bind 1", _ctx(chat_id="wecom-1", platform="wecom"))
    # no sessions listed yet? target now exists → pick by index
    assert r["handled"]
    assert conv_bindings.get_binding("wecom", "wecom-1") == "agent:main:cli:dm:target"
    r = handle_command("/unbind", _ctx(chat_id="wecom-1", platform="wecom"))
    assert conv_bindings.get_binding("wecom", "wecom-1") is None


def test_title_set_and_read():
    sk = "agent:main:cli:dm:t-title"
    session_store.get_or_create_session_by_key(sk)
    r = handle_command("/title 我的会话", _ctx(session_key=sk))
    assert "Title set" in r["reply"]
    r = handle_command("/title", _ctx(session_key=sk))
    assert "我的会话" in r["reply"]


# ---- stop intent (gateway/intent.py) ---------------------------------------

@pytest.mark.parametrize("text", ["/stop", "/cancel", "停", "停止", "取消",
                                  "stop", "never mind", "算了。"])
def test_stop_intent_hits(text):
    assert is_stop_intent(text)


@pytest.mark.parametrize("text", ["停止监控", "how do I stop a service",
                                  "不要停下来", "", "继续"])
def test_stop_intent_misses(text):
    assert not is_stop_intent(text)
