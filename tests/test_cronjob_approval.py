"""L1 — cron 审批接线：任务名记忆桶、审批卡投递与入站折批复、无通道回退。

`_execute_job` 的调度/落盘周边全部打桩，只验证审批维度的接线。
"""
import threading
import time

import pytest

import core.support.approvals as _approvals
import core.services.scheduler as cron


@pytest.fixture(autouse=True)
def _clean_active(monkeypatch):
    monkeypatch.setattr(cron, "_active_sessions", {})
    monkeypatch.setattr(cron, "_active_agents", {})
    monkeypatch.setattr(cron, "_cancel_flags", set())
    yield


class _StubAdapter:
    name = "wecom"

    def __init__(self):
        self.sent = []
        self.cards = []

    async def send(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))

    async def send_card(self, chat_id, spec):
        self.cards.append((chat_id, spec))
        return True


class _FakeCronAgent:
    def __init__(self):
        self.kwargs = None

    def chat(self, **kw):
        self.kwargs = kw
        return "done"


def _stub_execute_env(monkeypatch, agent):
    monkeypatch.setattr(cron, "_get_agent", lambda: agent)
    monkeypatch.setattr(cron, "_save_job_output", lambda *a: None)
    monkeypatch.setattr(cron, "_mark_job_run", lambda *a, **k: None)
    monkeypatch.setattr(cron, "_deliver_result", lambda *a: None)


def test_execute_job_keys_approval_memory_by_job_name(monkeypatch):
    # 记忆桶按任务名（非 job_id、非每次运行的时间戳）——同任务跨运行共享
    fake = _FakeCronAgent()
    _stub_execute_env(monkeypatch, fake)
    cron._execute_job({"id": "j-123", "name": "nightly-clean", "prompt": "hi"})
    assert fake.kwargs["approval_key"] == "cron_job:nightly-clean"
    # 无投递通道（无 adapter）：不接回调，维持无人值守即拒
    assert "approval_request_callback" not in fake.kwargs


def test_execute_job_with_channel_wires_callbacks(monkeypatch):
    fake = _FakeCronAgent()
    _stub_execute_env(monkeypatch, fake)
    from core.protocols import delivery as _dlv
    _dlv.register_channel("wecom", _StubAdapter())
    job = {"id": "j-1", "name": "deploy", "prompt": "hi",
           "session_key": "agent:main:serve:dm:chat-9",
           "deliver": "wecom:chat-9"}
    cron._execute_job(job)
    # chat() takes a TurnCallbacks object now (the flat approval_*_callback
    # kwargs were removed from its signature — passing them raises TypeError
    # and the job died before its prompt ran).
    cb = fake.kwargs.get("callbacks")
    assert cb is not None
    assert cb.approval_request is not None
    assert cb.approval_result is not None


def test_no_delivery_channel_returns_no_callbacks(monkeypatch):
    from core.protocols import delivery as _dlv
    _dlv.register_channel("wecom", _StubAdapter())
    # deliver=local：没有确认通道，不弹卡
    assert cron._make_approval_callbacks(
        {"id": "j1", "name": "x", "deliver": "local"}, object()) == (None, None)


def test_card_via_bridge_channel_is_generic_spec(monkeypatch):
    """卡片走桥通道时，core 传出的是通用 spec（kind/summary/task_id）——
    平台卡 JSON 由端点渲染，core 不 import gateway。"""
    from core.protocols import delivery

    class _CardChannel:
        name = "wecom"

        def __init__(self):
            self.specs = []

        async def send_card(self, chat_id, spec):
            self.specs.append((chat_id, spec))
            return True

    ch = _CardChannel()
    monkeypatch.setattr(delivery, "_channels", {"wecom": ch})
    job = {"id": "j-1", "name": "deploy", "prompt": "x",
           "session_key": "agent:main:serve:dm:chat-9",
           "deliver": "wecom:chat-9"}
    req, _res = cron._make_approval_callbacks(job, object())
    req({"id": "a1", "summary": "rm -rf /tmp/x"})

    chat_id, spec = ch.specs[0]
    assert chat_id == "chat-9"
    assert spec["kind"] == "approval"
    assert "deploy" in spec["summary"]
    assert spec["task_id"].startswith("approval-")
    # 平台渲染字段不得出现在 spec 里
    assert "card_type" not in spec and "button_list" not in spec


def test_approval_card_roundtrip_reply_resolves_agent(monkeypatch, make_agent):
    """端到端：卡投到 deliver 聊天 → 文本 a 折批复（steer 路径，serve 对
    注册的 cron agent 调 try_resolve_steer）→ 决议回投。"""
    from tests.fakes import FakeChatClient
    from core.agent import turn_control
    class _TextOnlyChannel:
        name = "wecom"

        def __init__(self):
            self.sent = []

        async def send(self, chat_id, text, **kw):
            self.sent.append((chat_id, text))
            return True

    adapter = _TextOnlyChannel()
    from core.protocols import delivery as _dlv
    _dlv.register_channel("wecom", adapter)
    agent = make_agent(FakeChatClient())
    agent.config["approvals"] = {"timeout": 5}
    job = {"id": "j-1", "name": "deploy", "prompt": "x",
           "session_key": "agent:main:serve:dm:chat-9",
           "deliver": "wecom:chat-9"}
    req, res = cron._make_approval_callbacks(job, agent)
    assert req is not None
    agent._approval_shared["request_cb"] = req
    agent._approval_shared["result_cb"] = res

    box = {}
    t = threading.Thread(
        target=lambda: box.update(
            zip(("approved", "reason", "always"),
                agent.request_approval("terminal", "危险命令：rm -rf /tmp/x"))))
    t.start()
    deadline = time.time() + 5
    while not adapter.sent and time.time() < deadline:
        time.sleep(0.02)
    # 纯文本通道：卡降级为文本，指引（任务名 + y/n/a）随文本走
    assert adapter.sent and "deploy" in adapter.sent[0][1] and "总是允许" in adapter.sent[0][1]
    # 入站整词回复折批复：serve 的 _steer_cmd 对注册的 cron agent 走
    # try_resolve_steer（turn_control 注册是 _execute_job 的职责——这里
    # 手工注册模拟该状态）
    turn_control.register_active_agent("agent:main:cron:dm:chat-9", agent)
    assert _approvals.try_resolve_steer(agent, "a") is True
    turn_control.unregister_active_agent("agent:main:cron:dm:chat-9", agent)
    t.join(5)
    assert box["approved"] is True and box["always"] is True
    # 决议回投
    assert any("已批准" in m[1] for m in adapter.sent[1:])


def test_card_delivery_failure_denies_immediately(monkeypatch, make_agent):
    """卡片发不出去（通道挂了）= 没有确认通道：立即拒绝，不空等超时。"""
    from tests.fakes import FakeChatClient

    class _DeadAdapter(_StubAdapter):
        async def send_card(self, chat_id, spec):
            raise RuntimeError("connection gone")

    from core.protocols import delivery as _dlv
    _dlv.register_channel("wecom", _DeadAdapter())
    agent = make_agent(FakeChatClient())
    agent.config["approvals"] = {"timeout": 5}
    job = {"id": "j-1", "name": "deploy", "prompt": "x",
           "session_key": "agent:main:serve:dm:chat-9",
           "deliver": "wecom:chat-9"}
    req, res = cron._make_approval_callbacks(job, agent)
    agent._approval_shared["request_cb"] = req
    agent._approval_shared["result_cb"] = res

    approved, reason, _ = agent.request_approval("terminal", "危险命令：rm -rf /tmp/x")
    assert approved is False
    assert "发送失败" in reason
    assert not _approvals._pending_external


def test_interrupt_job_run_breaks_approval_wait(monkeypatch, make_agent):
    """删除/暂停任务时打断执行：挂在审批等待上的任务立即解除，不等超时。"""
    from tests.fakes import FakeChatClient
    agent = make_agent(FakeChatClient())
    agent.config["approvals"] = {"timeout": 30}
    agent._approval_shared["request_cb"] = lambda info: None
    agent._approval_shared["result_cb"] = lambda *a: None
    cron._active_agents["j-1"] = agent

    box = {}
    t = threading.Thread(
        target=lambda: box.update(
            approved=agent.request_approval("terminal", "危险命令")[0]))
    t.start()
    time.sleep(0.3)
    cron._interrupt_job_run("j-1")
    t.join(5)
    assert box["approved"] is False
