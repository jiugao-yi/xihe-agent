"""L1 — delivery infrastructure: channel registration + routing.

The send tools are a thin face over core.protocols.delivery (this is the
backbone); these tests pin its routing contract:
- deliver_to_conversation: session-keyed, serve face ALWAYS + every bound
  endpoint (multi-endpoint semantics matching the turn-event fanout);
- deliver_to_chat: explicit (platform, chat_id) — cron's fixed targets;
- channel_supports_media: capability flag feeding send-tool check_fn gating.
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

    async def send_image(self, chat_id, image_path, caption=None, turn_id=None):
        self.sent.append(("image", chat_id, image_path))
        return True


@pytest.fixture(autouse=True)
def _clean_registry():
    with delivery._channels_lock:
        delivery._channels.clear()
    yield
    with delivery._channels_lock:
        delivery._channels.clear()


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
    assert not delivery.channel_supports_media()
    delivery.register_channel("wecom", _FakeChannel("wecom"))
    assert delivery.channel_supports_media()


def test_deliver_missing_capability():
    class _TextOnly:
        supports_media = False

        async def send(self, chat_id, message, **kw):
            return True

    delivery.register_channel("serve", _TextOnly())
    ok, error = delivery.deliver_to_chat("serve", "chat1", "image",
                                         image_path="/x.png")
    assert not ok and "does not support" in error


def _bind(platform, chat_id, key):
    from core.session import conv_bindings
    conv_bindings.set_binding(platform, chat_id, key)


def _unbind(platform, chat_id):
    from core.session import conv_bindings
    conv_bindings.set_binding(platform, chat_id, None)


def test_deliver_to_conversation_serve_face_only_when_unbound():
    serve = _FakeChannel("serve")
    delivery.register_channel("serve", serve)
    ok, error = delivery.deliver_to_conversation(
        "agent:main:serve:dm:conv1", "text", message="hello")
    assert ok and error is None
    # The conversation lives ON the hub → the serve face is addressed by
    # session_key itself, and it's the only target with no bindings.
    assert serve.sent == [("text", "agent:main:serve:dm:conv1", "hello")]


def test_deliver_to_conversation_multi_endpoint():
    """serve face ALWAYS + every binding — a wecom binding must not starve
    the desktop view (observed regression: chart pushed to wecom only)."""
    serve = _FakeChannel("serve")
    wecom = _FakeChannel("wecom")
    delivery.register_channel("serve", serve)
    delivery.register_channel("wecom", wecom)
    _bind("wecom", "WR1", "agent:main:serve:dm:conv2")
    ok, error = delivery.deliver_to_conversation(
        "agent:main:serve:dm:conv2", "image", image_path="/x.png")
    assert ok and error is None
    # serve face lands the row (DesktopChannel → inbound; here the fake just
    # records) AND the bridge carries it to the platform.
    assert ("image", "agent:main:serve:dm:conv2", "/x.png") in serve.sent
    assert ("image", "WR1", "/x.png") in wecom.sent
    _unbind("wecom", "WR1")


def test_deliver_to_conversation_partial_failure_still_ok():
    serve = _FakeChannel("serve")
    delivery.register_channel("serve", serve)
    # wecom named in bindings but its channel not registered → serve face
    # still delivers; partial failure doesn't fail the call.
    _bind("wecom", "WR2", "agent:main:serve:dm:conv3")
    ok, error = delivery.deliver_to_conversation(
        "agent:main:serve:dm:conv3", "text", message="m")
    assert ok and error is None
    assert serve.sent == [("text", "agent:main:serve:dm:conv3", "m")]
    _unbind("wecom", "WR2")


def test_deliver_to_conversation_all_fail_reported():
    """No serve channel registered + binding to an unregistered platform →
    everything failed → explicit error (nothing landed anywhere)."""
    _bind("wecom", "WR3", "agent:main:serve:dm:conv4")
    ok, error = delivery.deliver_to_conversation(
        "agent:main:serve:dm:conv4", "text", message="m")
    assert not ok and "not connected" in error
    _unbind("wecom", "WR3")
