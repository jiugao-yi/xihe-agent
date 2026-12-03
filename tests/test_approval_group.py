"""L1 — 审批聚组：并发同规则 ask 聚成一张组卡（一份组裁决 + 逐成员覆盖）。

request_approval 阻塞在工具线程上真等（MidturnHub），等待线程 + request_cb
捕获 payload 的方式与 test_cronjob_approval 的 roundtrip 一致。
"""
import threading
import time

import pytest

from core.support.approvals import try_resolve_steer


@pytest.fixture
def agent(make_agent):
    from tests.fakes import FakeChatClient
    a = make_agent(FakeChatClient())
    a.config["approvals"] = {"timeout": 10}
    return a


class _Capture:
    """request_cb 捕获组 payload；每条 append 都同步完成（hub 在工具线程
    内同步调 on_request），等待方按条数轮询即可。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.payloads = []

    def __call__(self, info):
        with self.lock:
            self.payloads.append(info)

    def wait_len(self, n, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self.lock:
                if len(self.payloads) >= n:
                    return True
            time.sleep(0.02)
        return False


def _ask(agent, box, key, summary, bucket):
    box[key] = agent.request_approval("write_file", summary, bucket=bucket)


def _start_two(agent, cap, bucket_a, bucket_b):
    box = {}
    t1 = threading.Thread(target=_ask,
                          args=(agent, box, "a", "审批规则：write mock-a.txt", bucket_a))
    t1.start()
    assert cap.wait_len(1)
    t2 = threading.Thread(target=_ask,
                          args=(agent, box, "b", "审批规则：write mock-b.txt", bucket_b))
    t2.start()
    assert cap.wait_len(2)
    return box, t1, t2


def test_same_rule_asks_join_one_group(agent):
    """同 bucket 的并发 ask 聚一张组卡：同组 id、成员全量、组裁决全批生效。"""
    cap = _Capture()
    agent._approval_shared["request_cb"] = cap
    agent._approval_shared["result_cb"] = lambda *a: None
    box, t1, t2 = _start_two(agent, cap, "ask:write_file", "ask:write_file")

    group_ids = {p["id"] for p in cap.payloads}
    assert len(group_ids) == 1
    last = cap.payloads[-1]
    assert len(last["members"]) == 2
    assert [m["summary"] for m in last["members"]] == [
        "审批规则：write mock-a.txt", "审批规则：write mock-b.txt"]

    gid = last["id"]
    assert agent.resolve_approval(gid, True) is True
    t1.join(5)
    t2.join(5)
    assert box["a"][0] is True and box["b"][0] is True
    assert not agent._approval_shared["groups"]  # 全员结算后组摘除


def test_member_id_resolves_only_that_member(agent):
    """桌面逐行覆盖：成员 id 裁决只落该成员，两个成员可各给各的决议。"""
    cap = _Capture()
    agent._approval_shared["request_cb"] = cap
    agent._approval_shared["result_cb"] = lambda *a: None
    box, t1, t2 = _start_two(agent, cap, "ask:write_file", "ask:write_file")

    members = cap.payloads[-1]["members"]
    assert agent.resolve_approval(members[0]["id"], True) is True
    assert agent.resolve_approval(members[1]["id"], False) is True
    t1.join(5)
    t2.join(5)
    assert box["a"][0] is True and box["b"][0] is False


def test_different_buckets_open_separate_cards(agent):
    """不同规则（bucket 不同）不聚组：两张独立卡，各自裁决。"""
    cap = _Capture()
    agent._approval_shared["request_cb"] = cap
    agent._approval_shared["result_cb"] = lambda *a: None
    box, t1, t2 = _start_two(agent, cap, "ask:write_file", "danger:cmd")

    assert len({p["id"] for p in cap.payloads}) == 2
    assert all(len(p["members"]) == 1 for p in cap.payloads)
    for p in cap.payloads:
        assert agent.resolve_approval(p["id"], True) is True
    t1.join(5)
    t2.join(5)
    assert box["a"][0] is True and box["b"][0] is True


def test_steer_yes_folds_onto_whole_group(agent):
    """文本 y/n/a 走 pending_approval 的组视图：一份裁决作用整组。"""
    cap = _Capture()
    agent._approval_shared["request_cb"] = cap
    agent._approval_shared["result_cb"] = lambda *a: None
    box, t1, t2 = _start_two(agent, cap, "ask:write_file", "ask:write_file")

    view = agent.pending_approval
    assert view["id"] == cap.payloads[-1]["id"]
    assert len(view["members"]) == 2
    assert try_resolve_steer(agent, "y") is True
    t1.join(5)
    t2.join(5)
    assert box["a"][0] is True and box["b"][0] is True


def test_group_reopens_fresh_after_all_settled(agent):
    """组全员结算后摘除——之后到来的同规则 ask 开新卡，不并入已出结果的组。"""
    cap = _Capture()
    agent._approval_shared["request_cb"] = cap
    agent._approval_shared["result_cb"] = lambda *a: None
    box, t1, _t2 = _start_two(agent, cap, "ask:write_file", "ask:write_file")
    old_gid = cap.payloads[-1]["id"]
    assert agent.resolve_approval(old_gid, True) is True
    t1.join(5)
    # t2 的等待线程也已被组裁决唤醒并退出
    time.sleep(0.2)

    box2 = {}
    t3 = threading.Thread(target=_ask,
                          args=(agent, box2, "c", "审批规则：write mock-c.txt",
                                "ask:write_file"))
    t3.start()
    assert cap.wait_len(3)
    new_gid = cap.payloads[-1]["id"]
    assert new_gid != old_gid
    assert agent.resolve_approval(new_gid, False) is True
    t3.join(5)
    assert box2["c"][0] is False
