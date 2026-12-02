"""L1 — CLI client link (gateway/cli/client.py): ReplClient turn loop
contract. The WS frames are faked; no serve process involved."""

import asyncio

from gateway.cli.client import ReplClient


class _Kind:
    """Self-referential frame-kind sentinel: `msg.type.TEXT` is itself, so
    the production check `msg.type != msg.type.TEXT` treats it as TEXT."""
    TEXT = None


_Kind.TEXT = _Kind()


class _Msg:
    def __init__(self, data, kind=None):
        self.type = kind if kind is not None else _Kind.TEXT
        self.data = data


class _WS:
    def __init__(self, frames):
        self._frames = frames

    def __aiter__(self):
        async def _gen():
            for f in self._frames:
                yield f
        return _gen()


class _Sink:
    async def send_str(self, s):
        pass


def _client(frames) -> ReplClient:
    rc = ReplClient.__new__(ReplClient)  # only _turn is under test
    rc.session_key = "agent:main:cli:dm:t"
    rc._stream_ws = _WS(frames)
    rc._control_ws = _Sink()
    return rc


def test_turn_skips_replayed_events():
    """attach 重放的定稿 turn 事件（replay:true）既不渲染也不终结本轮——
    /resume 切到有历史的会话时，旧 complete 不得顶替新回复。"""
    rc = _client([
        _Msg('{"type": "complete", "text": "旧回复", "replay": true}'),
        _Msg('{"type": "text_delta", "text": "新"}'),
        _Msg('{"type": "complete", "text": "新回复"}'),
    ])
    seen = []
    final = asyncio.run(rc._turn("hi", seen.append))
    assert final == "新回复"
    # 旧回复的 complete 被跳过；本轮事件（含自己的终态）正常回调
    assert [e["type"] for e in seen] == ["text_delta", "complete"]


def test_turn_terminal_on_live_complete():
    rc = _client([
        _Msg('{"type": "text_delta", "text": "a"}'),
        _Msg('{"type": "complete", "text": "a完"}'),
    ])
    seen = []
    final = asyncio.run(rc._turn("hi", seen.append))
    assert final == "a完"
    assert len(seen) == 2
