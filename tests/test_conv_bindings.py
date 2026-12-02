import asyncio
"""L1 — cross-endpoint conversation convergence (0060 Phase 0 core).

Covers: conv_bindings routing (chat_id → session_key), the bot-side
binding-aware source resolution (a bound chat runs AS the bound conversation),
store list/derive with the slimmed sessions table (no platform columns —
endpoint namespace from the key segment), and reset-with-source.
"""
import pytest

from core.session import (SessionSource, conv_bindings,
                          message_store, session_store)




def _src(platform="wecom", chat_id="chatA", chat_type="dm"):
    return SessionSource(platform=platform, chat_id=chat_id,
                         chat_type=chat_type, user_id=None)


def test_binding_routes_chat_to_conversation():
    key = session_store.build_key(_src(platform="cli", chat_id="work"))
    session_store.get_or_create_session(_src(platform="cli", chat_id="work"))

    assert conv_bindings.get_binding("wecom", "chatA") is None
    conv_bindings.set_binding("wecom", "chatA", key)
    assert conv_bindings.get_binding("wecom", "chatA") == key

    # re-point = switch; unbind returns to natural derivation
    key2 = session_store.build_key(_src(platform="cli", chat_id="other"))
    conv_bindings.set_binding("wecom", "chatA", key2)
    assert conv_bindings.get_binding("wecom", "chatA") == key2
    conv_bindings.set_binding("wecom", "chatA", None)
    assert conv_bindings.get_binding("wecom", "chatA") is None


def test_binding_scoped_by_platform():
    key = session_store.build_key(_src(platform="cli", chat_id="work"))
    conv_bindings.set_binding("wecom", "chatA", key)
    # same chat_id on another platform is a different chat
    assert conv_bindings.get_binding("feishu", "chatA") is None


def test_binding_persists_across_rows():
    key = session_store.build_key(_src(platform="cli", chat_id="work"))
    conv_bindings.set_binding("wecom", "chatA", key)
    rows = conv_bindings.list_bindings("wecom")
    assert rows and rows[0]["session_key"] == key
    assert conv_bindings.list_bindings("feishu") == []


def test_slimmed_entry_has_no_origin_and_survives_reset():
    src = _src(platform="serve", chat_id="convX")
    key = session_store.build_key(src)
    sid = session_store.get_or_create_session(src)
    session_store.set_session_title(sid, "调研")

    entry = session_store.get_entry(key)
    assert not hasattr(entry, "origin")

    # reset rebuilds from the CALLER's source (no archived origin)
    new_sid = session_store.reset_session(key)
    assert new_sid and new_sid != sid
    assert session_store.get_session_title(new_sid) == "调研"


def test_get_or_create_by_key_roundtrip():
    src = _src(platform="cli", chat_id="work")
    key = session_store.build_key(src)
    sid = session_store.get_or_create_session(src)
    # key-direct entry converges on the same row/round
    assert session_store.get_or_create_session_by_key(key) == sid


def test_bridge_resolves_bound_chat_to_foreign_conversation():
    """Bridge-side resolution: a bound wecom chat's traffic addresses the
    bound conversation's key; an unbound chat derives naturally from its own
    source. (The hub never resolves — the bridge hands it the key.)"""
    from gateway.bridge import Bridge

    cli_key = session_store.build_key(_src(platform="cli", chat_id="work"))
    session_store.get_or_create_session(_src(platform="cli", chat_id="work"))
    conv_bindings.set_binding("wecom", "chatA", cli_key)

    class _Event:
        chat_id = "chatA"

        def to_session_source(self, platform):
            return _src(platform=platform, chat_id="chatA")

    class _Adapter:
        name = "wecom"

    bridge = Bridge.__new__(Bridge)   # skip __init__ (no serve link needed)
    bridge._adapter = _Adapter()
    assert asyncio.run(bridge._resolve_session_key(_Event())) == cli_key

    # unbound chat: natural derivation, no surprise
    conv_bindings.set_binding("wecom", "chatA", None)
    assert asyncio.run(bridge._resolve_session_key(_Event())) == session_store.build_key(
        _src(platform="wecom", chat_id="chatA"))


def test_list_sessions_lists_every_endpoint():
    session_store.get_or_create_session(_src(platform="cli", chat_id="a"))
    session_store.get_or_create_session(_src(platform="serve", chat_id="b"))
    all_rows = session_store.list_sessions(limit=10)
    # One hub, one history — no endpoint filter, both namespaces present
    assert any(r["session_key"].startswith("agent:main:cli:dm:a") for r in all_rows)
    assert any(r["session_key"].startswith("agent:main:serve:dm:b") for r in all_rows)
    # slimmed row: no platform/chat_id columns leak
    assert all("platform" not in r and "chat_id" not in r for r in all_rows)


def test_history_converges_through_binding():
    """Writing through the bound source lands in the bound conversation's
    transcript — the actual multi-endpoint sharing contract."""
    cli_src = _src(platform="cli", chat_id="work")
    cli_key = session_store.build_key(cli_src)
    sid = session_store.get_or_create_session(cli_src)
    message_store.append_message(sid, "user", "hello from cli")
    # a wecom message resolved through the binding lands in the SAME round
    from gateway.bridge import Bridge

    class _Event:
        chat_id = "chatA"

        def to_session_source(self, platform):
            return _src(platform=platform, chat_id="chatA")

    class _Adapter:
        name = "wecom"

    bridge = Bridge.__new__(Bridge)
    bridge._adapter = _Adapter()
    conv_bindings.set_binding("wecom", "chatA", cli_key)
    key = asyncio.run(bridge._resolve_session_key(_Event()))
    entry = session_store.get_entry(key)
    assert entry is not None and entry.session_id == sid
    msgs = message_store.load_transcript_bubbles(key)
    assert any("hello from cli" in (m.get("content") or "")
               for m in msgs)
