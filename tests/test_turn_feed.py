"""L1 — TurnFeed 跨端降级（live=False）：静默累积、定稿两条纯文本。

事故：企微 stream 消息必须带新鲜回复上下文（40008 才能原地更新）；跨端
turn 没有上下文，流式每帧都被降级成一条独立纯文本——一条回复刷成 N 条
气泡。live=False 静默累积，定稿时过程+回复各发一条。
"""
import asyncio

from gateway.turn_feed import TurnFeed


class _PlainAdapter:
    """纯文本适配器桩——无 send_stream / edit_message（企微跨端场景）。"""

    def __init__(self):
        self.sent = []

    async def send(self, chat_id, content, **kw):
        self.sent.append((chat_id, content))
        return None


def test_cross_endpoint_feed_silently_accumulates_and_settles_once():
    a = _PlainAdapter()
    feed = TurnFeed(a, "chat-1", reply_req_id=None, live=False)
    feed.on_thought("先写文件再汇总")
    feed.on_tool_start("write_file", '{"path": "a.txt"}')
    feed.on_text("[m")
    feed.on_text("ock] 已收到：1")
    feed.start()
    # live=False 不起刷新循环——期间的 delta 绝不出站
    assert feed._task is None
    assert a.sent == []

    asyncio.run(feed.settle_complete())

    # 定稿恰两条：过程（工具+思考摘要）在前、完整回复在后
    assert len(a.sent) == 2
    chat_id, proc = a.sent[0]
    assert chat_id == "chat-1"
    assert "write_file" in proc and "先写文件再汇总" in proc
    assert a.sent[1][1] == "[mock] 已收到：1"
