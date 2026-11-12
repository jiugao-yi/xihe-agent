"""L1 — gateway StreamConsumer process frame / reply separation.

``on_delta`` receives kind="reasoning"/"content" deltas plus tool callbacks.
Flat platform messages (WeCom/Feishu) can't fold thinking, so the live frame
is a compact feed — one gist line per thinking run, emoji lines per tool —
and the first content delta replaces the whole body with the reply.
"""
import asyncio

from gateway.stream_consumer import StreamConsumer, StreamConsumerConfig


class _FakeAdapter:
    """Records every stream update; no real platform."""

    def __init__(self):
        self.updates: list[tuple[str, bool]] = []

    async def send_stream(self, chat_id, content, stream_id, finish=False,
                          reply_req_id=None):
        self.updates.append((content, finish))
        from gateway.platforms.base import SendResult
        return SendResult(success=True)


def _run(consumer, seconds=0.15):
    async def run():
        task = asyncio.create_task(consumer.run())
        await asyncio.sleep(seconds)
        consumer.finish()
        await asyncio.wait_for(task, timeout=5.0)

    asyncio.run(run())


def test_process_frame_shows_compact_feed_then_reply_replaces_it():
    adapter = _FakeAdapter()
    c = StreamConsumer(adapter, chat_id="c1",
                       config=StreamConsumerConfig(edit_interval=0.05))
    c.on_delta("User asks about db compare. First search the docs.\n"
               "then read the feature file", kind="reasoning")
    c.on_tool_start("search_files", '{"query": "db compare"}')
    c.on_tool_result("search_files", '{"success": true, "count": 30}', 0.2)
    _run(c, seconds=0.2)

    # feed lines present while processing: gist folded to one line, tool lines
    assert any("处理中" in t and "💭" in t and "🔍 search_files" in t
               for t, _ in adapter.updates)
    feed_update = next(t for t, _ in adapter.updates if "💭" in t)
    assert feed_update.count("💭") == 1  # whole thinking run = one line
    assert "✅" in feed_update

    c.on_delta("库对比功能概览…", kind="content")
    _run(c)
    last = adapter.updates[-1][0]
    assert "库对比功能概览" in last
    assert "💭" not in last and "处理中" not in last


def test_reasoning_gist_is_first_line_and_bounded():
    adapter = _FakeAdapter()
    c = StreamConsumer(adapter, chat_id="c1",
                       config=StreamConsumerConfig(edit_interval=0.05))
    long_thought = ("first actionable line\n" + "detail " * 500)
    c.on_delta(long_thought, kind="reasoning")
    c.on_delta(None)  # boundary flushes the gist
    _run(c)
    feed_update = next((t for t, _ in adapter.updates if "💭" in t), "")
    assert "first actionable line" in feed_update
    assert "detail detail" not in feed_update  # tail dropped, not scrolled


def test_tool_result_gist_bounded():
    adapter = _FakeAdapter()
    c = StreamConsumer(adapter, chat_id="c1",
                       config=StreamConsumerConfig(edit_interval=0.05))
    c.on_tool_start("read_file", '{"path": "docs/db-compare.md"}')
    c.on_tool_result("read_file", "# 数据库对比（DB Compare）\n" + "body " * 200, 0.1)
    _run(c)
    feed_update = next((t for t, _ in adapter.updates if "✅" in t), "")
    assert "数据库对比" in feed_update
    assert "body body" not in feed_update


def test_feed_is_capped_to_last_lines():
    adapter = _FakeAdapter()
    c = StreamConsumer(adapter, chat_id="c1",
                       config=StreamConsumerConfig(edit_interval=0.05))
    for i in range(20):
        c.on_tool_start("read_file", '{"path": "f%d.md"}' % i)
    _run(c)
    feed_update = next((t for t, _ in adapter.updates if "f19" in t), "")
    assert "f19" in feed_update
    assert "f0.md" not in feed_update  # old lines dropped


def test_final_finished_message_contains_only_content():
    adapter = _FakeAdapter()
    c = StreamConsumer(adapter, chat_id="c1",
                       config=StreamConsumerConfig(edit_interval=0.05))
    c.on_delta("hidden reasoning run", kind="reasoning")
    c.on_tool_start("read_file", '{"path": "x.md"}')
    c.on_delta("the actual reply", kind="content")
    _run(c)

    finished = [t for t, fin in adapter.updates if fin]
    assert finished, "a finish=True update must land"
    assert finished[-1] == "the actual reply"


def test_oversize_reply_closes_with_tail_window():
    """WeCom stream: content is REPLACE-per-frame and capped — previews are
    lossy chunks and the closing frame carries the tail window with
    finish=True (pre-fix this path never sent finish at all → the message
    was stuck "generating")."""
    adapter = _FakeAdapter()
    c = StreamConsumer(adapter, chat_id="c1",
                       config=StreamConsumerConfig(max_message_length=600))
    reply = ("A" * 420) + "\n\n" + ("B" * 420) + "\n\ntail-marker"
    c.on_delta(reply, kind="content")
    _run(c)

    previews = [t for t, fin in adapter.updates if not fin]
    assert previews, "oversize reply must stream capped previews"
    assert all(len(t) <= 500 for t in previews)
    finished = [t for t, fin in adapter.updates if fin]
    assert finished and finished[-1] == reply[-500:]  # capped tail window
    assert "tail-marker" in finished[-1]


def test_oversize_reply_edit_transport_sends_full_body():
    """Edit transport (no send_stream): the final edit must carry the FULL
    pre-split original — chunk previews replace each other, so anything not
    re-sent in the closing edit is lost from the delivered message."""
    class _EditAdapter:
        def __init__(self):
            self.bodies = []

        async def send(self, chat_id, content, reply_to_msg_id=None):
            from gateway.platforms.base import SendResult
            self.bodies.append(content)
            return SendResult(success=True, message_id="m1")

        async def edit_message(self, chat_id, message_id, content):
            from gateway.platforms.base import SendResult
            self.bodies.append(content)
            return SendResult(success=True)

    adapter = _EditAdapter()
    c = StreamConsumer(adapter, chat_id="c1",
                       config=StreamConsumerConfig(max_message_length=600))
    reply = ("A" * 420) + "\n\n" + ("B" * 420) + "\n\ntail-marker"
    c.on_delta(reply, kind="content")
    _run(c)

    assert adapter.bodies[-1] == reply  # head intact — nothing lost
    assert "tail-marker" in adapter.bodies[-1]


def test_process_only_turn_closes_with_frozen_body():
    """Process-only turn (no content phase): the frame must CLOSE with the
    terminal body — an open frame hangs "generating" forever in WeCom; the
    frozen body drops the reasoning gist (intermediate noise once the reply
    exists) and keeps the tool record (2026-11 review)."""
    adapter = _FakeAdapter()
    c = StreamConsumer(adapter, chat_id="c1",
                       config=StreamConsumerConfig(edit_interval=0.05))
    c.on_tool_start("terminal", '{"command": "Clear-RecycleBin -Force"}')
    _run(c)

    finished = [t for t, fin in adapter.updates if fin]
    assert finished, "process-only turn must close its frame"
    assert finished[-1].startswith("🧠 执行过程")  # terminal header
    assert "处理中" not in finished[-1]
    assert "terminal" in finished[-1]              # feed kept as-is (desktop parity)


def test_pure_content_has_no_process_frame():
    adapter = _FakeAdapter()
    c = StreamConsumer(adapter, chat_id="c1",
                       config=StreamConsumerConfig(edit_interval=0.05))
    c.on_delta("just a reply", kind="content")
    _run(c)

    full = "".join(t for t, _ in adapter.updates)
    assert "just a reply" in full
    assert "处理中" not in full


def test_content_delivered_flag_tracks_real_content():
    adapter = _FakeAdapter()
    c = StreamConsumer(adapter, chat_id="c1",
                       config=StreamConsumerConfig(edit_interval=0.05))
    assert not c.content_delivered
    c.on_delta("some thinking", kind="reasoning")
    c.on_tool_start("read_file", '{"path": "x.md"}')
    assert not c.content_delivered
    c.on_delta("real text", kind="content")
    assert c.content_delivered


def test_events_after_content_are_dropped():
    # once the reply is streaming, later process events must not splice in
    adapter = _FakeAdapter()
    c = StreamConsumer(adapter, chat_id="c1",
                       config=StreamConsumerConfig(edit_interval=0.05))
    c.on_delta("first reply", kind="content")
    c.on_delta(None)
    c.on_delta("more hidden thinking", kind="reasoning")
    c.on_tool_start("read_file", '{"path": "late.md"}')
    c.on_delta(" continued reply", kind="content")
    _run(c)

    last = adapter.updates[-1][0]
    assert "first reply" in last
    assert "continued reply" in last
    assert "hidden thinking" not in last
    assert "late.md" not in last


def test_cut_freezes_message_and_continuation_opens_a_new_one():
    # approval flow: pre-approval feed lands on stream A; cut() freezes it
    # (no finish); post-approval events open stream B, which carries the
    # final reply. Nothing after the cut may reuse stream A.
    class _IdAdapter(_FakeAdapter):
        def __init__(self):
            super().__init__()
            self.ids = []

        async def send_stream(self, chat_id, content, stream_id, finish=False,
                              reply_req_id=None):
            self.updates.append((content, finish))
            self.ids.append(stream_id)
            from gateway.platforms.base import SendResult
            return SendResult(success=True)

    adapter = _IdAdapter()

    async def drive():
        c = StreamConsumer(adapter, chat_id="c1",
                           config=StreamConsumerConfig(edit_interval=0.05))
        task = asyncio.create_task(c.run())
        c.on_tool_start("terminal", '{"command": "dir"}')
        await asyncio.sleep(0.12)      # pre-cut frame delivered
        # from a thread like the tool thread that fires the approval callback;
        # cut() blocks until the old segment's flush has actually been sent
        await asyncio.to_thread(c.cut)
        # ordering barrier: by the time cut() returns (i.e. before the approval
        # card could be sent), the frozen frame is already on the platform
        assert adapter.ids[-1] == adapter.ids[0]
        assert "terminal" in adapter.updates[-1][0]
        c.on_tool_start("write_file", '{"path": "a.txt"}')
        c.on_delta("final answer", kind="content")
        c.finish()
        await asyncio.wait_for(task, timeout=5.0)

    asyncio.run(drive())

    frozen_id = adapter.ids[0]
    assert "terminal" in adapter.updates[0][0]
    assert adapter.updates[0][1] is False          # pre-cut live preview
    # The cut's closing flush: same stream, finish=True — the frozen frame is
    # finished (an unfinished frame would hang "generating" forever in WeCom).
    assert "terminal" in adapter.updates[1][0]
    assert adapter.updates[1][1] is True
    assert adapter.ids[1] == frozen_id
    # cut flushes the pending body once on the old stream, then rotates the id:
    # only that flush may follow the pre-cut update
    assert frozen_id not in adapter.ids[2:], "old stream must stay dead"
    assert "final answer" in adapter.updates[-1][0]
    assert adapter.updates[-1][1] is True          # final finish on the new stream
    assert adapter.ids[-1] != frozen_id
