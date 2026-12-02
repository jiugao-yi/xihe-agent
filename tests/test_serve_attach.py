"""serve's `attach` contract: the reconnect-resync handshake.

A reconnecting desktop sends `attach` to resume a detached turn's stream.
The ack (`attached{running}`) is what lets the desktop distinguish the two
outcomes: running=true → keep the local pending bubble (deltas resume onto
it); running=false → the turn settled while we were away, no complete is
coming, so refetch to replace the stale bubble. Without the ack the desktop
had to refetch unconditionally, which wiped live bubbles — the missing
正在思考… indicator bug.
"""
import asyncio

from serve import ServeApp

from tests.test_serve_first_run import FakeCtx, FakeWs


def _make_app():
    return ServeApp(FakeCtx({"api_key": "sk-x", "model": "m"}), version="test")


def _ack(ws):
    return [e for e in ws.sent if e.get("type") == "attached"]


def test_attach_idle_conv_acks_not_running():
    app = _make_app()
    ws = FakeWs()
    adopted = asyncio.run(app._handle_attach(ws, {"conv": "c1", "session_key": "agent:main:serve:dm:c1", "type": "attach"}))
    assert adopted is False
    ack = _ack(ws)[0]
    assert ack["type"] == "attached" and ack["conv"] == "c1"
    assert ack["session_key"] == "agent:main:serve:dm:c1" and ack["running"] is False


def test_attach_running_conv_acks_running():
    app = _make_app()
    # Active turns key by session_key (the conversation identity)
    key = "agent:main:serve:dm:c1"
    agent = object()
    app._tc.register_active_agent(key, agent)
    try:
        ws = FakeWs()
        adopted = asyncio.run(app._handle_attach(
            ws, {"conv": "c1", "session_key": key, "type": "attach"}))
        assert adopted is True
        ack = _ack(ws)[0]
        assert ack["type"] == "attached" and ack["session_key"] == key and ack["running"] is True
    finally:
        # turn_control is module-global: a leaked registration poisons other
        # tests' `no active agents` asserts (xdist worker reuse).
        app._tc.unregister_active_agent(key, agent)


def test_attach_empty_conv_id_is_silent_noop():
    app = _make_app()
    ws = FakeWs()
    adopted = asyncio.run(app._handle_attach(ws, {"conv": "", "type": "attach"}))
    assert adopted is False
    assert ws.sent == []
