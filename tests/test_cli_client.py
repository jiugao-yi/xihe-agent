"""L1 — CLI client link (gateway/cli/client.py): _turn 与事件路由契约。

双通道重连本体是共享 SDK 的 reconnect_loop（与桥同一机制，桥侧套件覆盖）；
这里只测 ReplClient 的路由层：turn 等待消费、replay 单点过滤、空闲分发。
"""

import asyncio

from gateway.cli.client import ReplClient


class _Sink:
    async def send_str(self, s):
        pass


def _client() -> ReplClient:
    rc = ReplClient.__new__(ReplClient)  # 仅 _turn/_dispatch 在测
    rc.session_key = "agent:main:cli:dm:t"
    rc._control_ws = _Sink()
    rc._turn_sink = None
    rc.on_idle_event = None
    rc.self_resolved_ids = set()
    rc._launch_dir = None
    rc._launch_dir_bound = False
    return rc


def _drive_turn(rc, events):
    """以 pump 的方式驱动 _turn：起协程任务，等它装好 sink 后逐条 _dispatch。"""
    seen = []

    async def drive():
        task = asyncio.create_task(rc._turn("hi", seen.append))
        await asyncio.sleep(0)   # 让 _turn 先装好 sink 并发出 send 帧
        for ev in events:
            rc._dispatch(ev)
        return await task, seen

    return asyncio.run(drive())


def test_turn_skips_replayed_events():
    """/resume 到有定稿历史的会话：attach 重放的旧 complete（replay:true）
    既不渲染也不终结本轮——路由层单点过滤后 _turn 只见本轮事件，旧回复
    不得顶替新回复。"""
    rc = _client()
    final, seen = _drive_turn(rc, [
        {"type": "complete", "text": "旧回复", "replay": True},
        {"type": "text_delta", "text": "新"},
        {"type": "complete", "text": "新回复"},
    ])
    assert final == "新回复"
    assert [e["type"] for e in seen] == ["text_delta", "complete"]


def test_turn_terminal_on_live_complete():
    rc = _client()
    final, seen = _drive_turn(rc, [
        {"type": "text_delta", "text": "a"},
        {"type": "complete", "text": "a完"},
    ])
    assert final == "a完"
    assert len(seen) == 2


def test_idle_events_reach_idle_callback():
    """空闲（无活动 turn）时跨端事件喂 idle 渲染回调——CLI 对其他端发起的
    对话不再失明；replay 历史同样在此丢弃。"""
    rc = _client()
    seen = []
    rc.on_idle_event = seen.append
    rc._dispatch({"type": "turn_start", "text": "桌面问的", "origin": "desktop"})
    rc._dispatch({"type": "text_delta", "text": "答"})
    rc._dispatch({"type": "complete", "text": "答完", "replay": True})
    assert [e["type"] for e in seen] == ["turn_start", "text_delta"]
