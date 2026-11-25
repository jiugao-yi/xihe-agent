"""L1: message_store.truncate_messages_from — the rollback primitive behind the
desktop's 重新发送 (POST /convs/{id}/truncate)."""

from core.session import SessionSource, session_store, message_store


def test_truncate_drops_from_given_row_inclusive():
    source = SessionSource(platform="serve", chat_id="c1", user_id="u", chat_type="dm")
    session_key = session_store.build_key(source)
    session_id = session_store.get_or_create_session(source)
    for role, text in (("user", "q1"), ("assistant", "a1"),
                       ("user", "q2"), ("assistant", "a2")):
        message_store.append_message(session_id, role, text)

    rows = message_store.load_messages_with_id(session_id)
    assert [r["role"] for r in rows] == ["user", "assistant", "user", "assistant"]

    deleted = message_store.truncate_messages_from(session_key, session_id, rows[2]["id"])
    assert deleted == 2
    rest = message_store.load_messages_with_id(session_id)
    assert [r["content"] for r in rest] == ["q1", "a1"]


def test_truncate_first_user_message_empties_session():
    source = SessionSource(platform="serve", chat_id="c2", user_id="u", chat_type="dm")
    session_key = session_store.build_key(source)
    session_id = session_store.get_or_create_session(source)
    message_store.append_message(session_id, "user", "q1")
    message_store.append_message(session_id, "assistant", "a1")

    first = message_store.load_messages_with_id(session_id)[0]
    assert message_store.truncate_messages_from(session_key, session_id, first["id"]) == 2
    assert message_store.load_messages_with_id(session_id) == []
    # other sessions untouched
    other = SessionSource(platform="serve", chat_id="c3", user_id="u", chat_type="dm")
    other_id = session_store.get_or_create_session(other)
    message_store.append_message(other_id, "user", "keep")
    message_store.truncate_messages_from(session_key, session_id, first["id"])
    assert len(message_store.load_messages_with_id(other_id)) == 1
