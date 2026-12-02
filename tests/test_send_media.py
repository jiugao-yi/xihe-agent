"""L1 — delivery infrastructure: channel registration + chat routing.

The send tools are a thin face over core.protocols.delivery (this is the
backbone); these tests pin its routing contract: bound chats route to
their owning channel, unbound chats fall back to the sole channel, no
channel → explicit failure. The gateway-era pending-media bucket was
deleted with the old bot — "current chat" delivers immediately through
the same routing.
"""
import pytest

from core.protocols import delivery


class _FakeChannel:
    def __init__(self, name, supports_media=True):
        self.name = name
        self.supports_media = supports_media
        self.sent = []

    async def send(self, chat_id, message, **kw):
        self.sent.append(("text", chat_id, message))
        return True


@pytest.fixture(autouse=True)
def _clean_registry():
    with delivery._channels_lock:
        delivery._channels.clear()
    yield
    with delivery._channels_lock:
        delivery._channels.clear()


def test_registration_and_single_channel_fallback():
    ch = _FakeChannel("serve")
    delivery.register_channel("serve", ch)
    assert delivery.has_channel()
    # unbound chat + sole channel → routes there
    assert delivery.channel_for_chat("any-chat") is ch


def test_bound_chat_routes_to_owning_channel():
    wecom = _FakeChannel("wecom")
    serve = _FakeChannel("serve")
    delivery.register_channel("wecom", wecom)
    delivery.register_channel("serve", serve)
    from core.session import conv_bindings
    conv_bindings.set_binding("wecom", "chatA", "agent:main:cli:dm:work")
    assert delivery.channel_for_chat("chatA") is wecom
    assert delivery.channel_for_chat("other") is None  # two channels, no owner
    conv_bindings.set_binding("wecom", "chatA", None)


def test_deliver_routes_and_reports():
    ch = _FakeChannel("serve")
    delivery.register_channel("serve", ch)
    ok, error = delivery.deliver("chat1", "text", message="hello")
    assert ok and error is None
    assert ch.sent == [("text", "chat1", "hello")]


def test_deliver_without_channel_fails_explicitly():
    ok, error = delivery.deliver("chat1", "text", message="x")
    assert not ok and "No delivery channel" in error


def test_deliver_missing_capability():
    class _TextOnly:
        supports_media = False

        async def send(self, chat_id, message, **kw):
            return True

    delivery.register_channel("serve", _TextOnly())
    ok, error = delivery.deliver("chat1", "image", image_path="/x.png")
    assert not ok and "does not support" in error


def test_deliver_to_chat_routes_by_platform_name():
    """cron 语义：显式 (platform, chat_id) 按注册名路由；未注册 → 失败。"""
    wecom, serve = _FakeChannel("wecom"), _FakeChannel("serve")
    delivery.register_channel("wecom", wecom)
    delivery.register_channel("serve", serve)
    ok, error = delivery.deliver_to_chat("wecom", "g1", "text", message="m")
    assert ok and error is None
    assert wecom.sent == [("text", "g1", "m")]
    assert serve.sent == []
    ok, error = delivery.deliver_to_chat("feishu", "f1", "text", message="m")
    assert not ok and "No channel registered" in error


def test_media_capability_flag():
    delivery.register_channel("serve", _FakeChannel("serve", supports_media=False))
    assert delivery.has_channel()
    assert not delivery.channel_supports_media()
