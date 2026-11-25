"""Per-turn token usage persistence (message_meta.usage).

The annotation must survive transcript persistence across turns — history is
append-only and re-appending loaded rows (which carry ``_usage`` from
message_meta) writes nothing new, so usage written onto a completed turn's
final assistant row stays durable without re-persistence.
"""
import json
from core.session import message_store, session_store

from core.session import SessionDB, SessionSource


def _mk_db():
    return SessionDB(config={})


def _seed_turn(db) -> str:
    sid = session_store.get_or_create_session(SessionSource(platform="serve", chat_id="c1"))
    message_store.append_message(sid, "user", "hi")
    message_store.append_message(sid, "assistant", "hello")
    return sid


def test_set_last_assistant_usage_targets_newest_assistant_row():
    db = _mk_db()
    sid = session_store.get_or_create_session(SessionSource(platform="serve", chat_id="c1"))
    message_store.append_message(sid, "assistant", "old turn")
    message_store.append_message(sid, "user", "next question")
    message_store.append_message(sid, "assistant", "new turn")

    message_store.set_last_assistant_usage(sid, {"prompt": 10, "completion": 5,
                                      "total": 15, "calls": 1})

    rows = message_store.load_messages_with_id(sid)
    with_usage = [m for m in rows if m.get("usage")]
    assert len(with_usage) == 1
    assert with_usage[0]["content"] == "new turn"
    assert with_usage[0]["usage"]["total"] == 15


def test_usage_survives_next_turn_append():
    """Usage rides the row in message_meta; appends of new rows leave it alone."""
    db = _mk_db()
    sid = _seed_turn(db)
    message_store.set_last_assistant_usage(sid, {"prompt": 100, "completion": 40,
                                      "total": 140, "calls": 2})

    loaded = message_store.load_messages(sid)
    assert loaded[-1]["_usage"]["total"] == 140

    loaded.append({"role": "user", "content": "again"})
    loaded.append({"role": "assistant", "content": "sure"})
    message_store.rewrite_messages(sid, loaded)

    rows = message_store.load_messages_with_id(sid)
    usage_rows = [m for m in rows if m.get("usage")]
    assert len(usage_rows) == 1
    assert usage_rows[0]["content"] == "hello"


def test_load_messages_usage_stays_internal_and_json():
    db = _mk_db()
    sid = _seed_turn(db)
    message_store.set_last_assistant_usage(sid, {"prompt": 1, "completion": 2,
                                      "total": 3, "calls": 1})
    loaded = message_store.load_messages(sid)
    assert loaded[-1]["_usage"] == {"prompt": 1, "completion": 2,
                                    "total": 3, "calls": 1}
    # nothing non-underscore beyond the OpenAI shape leaks into the model path
    # (_id is the stable row anchor; _prepare_api_messages strips underscore keys)
    assert set(loaded[-1]) <= {"role", "content", "tool_calls", "tool_call_id",
                               "_usage", "_reasoning", "_id"}


def test_append_without_usage_column_data_is_fine():
    """Messages lacking _usage (e.g. a fresh in-memory list) write no meta row."""
    db = _mk_db()
    sid = session_store.get_or_create_session(SessionSource(platform="serve", chat_id="c2"))
    message_store.rewrite_messages(sid, [{"role": "user", "content": "x"}])
    rows = db.execute(
        "SELECT mt.usage FROM messages m LEFT JOIN message_meta mt "
        "ON mt.message_id = m.id WHERE m.session_id = ?", (sid,)).fetchall()
    assert [tuple(r) for r in rows] == [(None,)]


def test_reshape_history_folds_usage():
    from gateway.serve.conversations import _reshape_history

    rows = [
        {"id": 1, "role": "user", "content": "hi"},
        {"id": 2, "role": "assistant", "tool_calls": [{"id": "t1"}]},
        {"id": 3, "role": "tool", "tool_call_id": "t1", "content": "r"},
        {"id": 4, "role": "assistant", "content": "done",
         "usage": {"prompt": 7, "completion": 3, "total": 10, "calls": 1}},
    ]
    out = _reshape_history(rows)
    assert len(out) == 2
    assert out[1]["usage"]["total"] == 10
    # turns without usage don't carry the key at all
    rows2 = [
        {"id": 1, "role": "user", "content": "hi"},
        {"id": 2, "role": "assistant", "content": "old"},
    ]
    assert "usage" not in _reshape_history(rows2)[1]
