"""Reset-round contracts: a conversation's transcript and title survive a
round switch (reset), while the agent context stays scoped to the current
round. Delete/truncate are conversation-scoped (all rounds)."""

from core.session import SessionDB, SessionSource, fts, get_db, message_store, session_store


def _src(conv="c1"):
    return SessionSource(platform="serve", chat_id=conv, user_id="desktop", chat_type="dm")


def test_reset_preserves_title_and_model():
    db = SessionDB({})
    key = session_store.build_key(_src())
    sid = session_store.get_or_create_session(_src())
    session_store.set_session_title(sid, "调研")
    session_store.set_session_model(key, "glm-flash")

    new_sid = session_store.reset_session(session_store.build_key(_src()))

    assert new_sid and new_sid != sid
    # INSERT OR REPLACE here used to wipe both columns on every reset
    assert session_store.get_session_title(new_sid) == "调研"
    assert session_store.get_session_model(key) == "glm-flash"


def test_transcript_spans_reset_rounds():
    db = SessionDB({})
    key = session_store.build_key(_src())
    sid1 = session_store.get_or_create_session(_src())
    message_store.rewrite_messages(sid1, [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
    ])

    sid2 = session_store.reset_session(session_store.build_key(_src()))
    message_store.rewrite_messages(sid2, [{"role": "user", "content": "q2"}])

    rows = message_store.load_transcript(key)
    assert [r["content"] for r in rows] == ["q1", "a1", "q2"]
    # the model's context is per-round, not per-conversation
    assert [m["content"] for m in message_store.load_messages(sid2)] == ["q2"]


def test_delete_removes_all_rounds():
    db = SessionDB({})
    key = session_store.build_key(_src())
    sid1 = session_store.get_or_create_session(_src())
    message_store.rewrite_messages(sid1, [{"role": "user", "content": "q1"}])
    sid2 = session_store.reset_session(session_store.build_key(_src()))
    message_store.rewrite_messages(sid2, [{"role": "user", "content": "q2"}])

    assert session_store.delete_session(key) is True

    assert message_store.load_transcript(key) == []
    assert session_store.get_entry(key) is None
    assert session_store.reset_marks(key) == {}


def test_reset_marks_persist_reasons():
    key = session_store.build_key(_src())
    sid1 = session_store.get_or_create_session(_src())
    assert session_store.reset_marks(key) == {}  # the first round is creation, not a reset

    sid2 = session_store.reset_session(session_store.build_key(_src()))
    assert session_store.reset_marks(key) == {sid2: "manual"}


def test_auto_reset_marks_reason(monkeypatch):
    from datetime import datetime, timedelta
    from core.session._base import SessionDB as _Exec
    import core.session._base as session_base
    # reset policy 来自实例 config —— 注入带 idle 策略的单例
    monkeypatch.setattr(session_base, "_instance",
                        _Exec({"session": {"default_reset": "idle"}}))
    key = session_store.build_key(_src())
    sid1 = session_store.get_or_create_session(_src())
    # _now() truncates to seconds — rewind the timestamp past the 24h idle
    # deadline instead of relying on wall-clock time.
    entry = session_store.get_entry(key)
    db = get_db()
    db.execute(
        "UPDATE sessions SET updated_at = ? WHERE session_key = ?",
        ((datetime.fromisoformat(entry.updated_at) - timedelta(minutes=1500)).isoformat(),
         key))
    db.commit()

    sid2 = session_store.get_or_create_session(_src())

    assert sid2 != sid1
    assert session_store.reset_marks(key) == {sid2: "idle"}


def test_pending_auto_reset_prediction(monkeypatch):
    from datetime import datetime, timedelta
    from core.session._base import SessionDB as _Exec
    import core.session._base as session_base
    monkeypatch.setattr(session_base, "_instance",
                        _Exec({"session": {"default_reset": "idle"}}))
    src = _src()
    assert session_store.pending_auto_reset(src) is None  # no entry yet → nothing to reset

    sid = session_store.get_or_create_session(src)
    assert session_store.pending_auto_reset(src) is None  # inside the idle window

    key = session_store.build_key(src)
    db = get_db()
    db.execute(
        "UPDATE sessions SET updated_at = ? WHERE session_key = ?",
        ((datetime.fromisoformat(
            session_store.get_entry(key).updated_at) - timedelta(minutes=1500)).isoformat(),
         key))
    db.commit()
    assert session_store.pending_auto_reset(src) == "idle"

    sid2 = session_store.get_or_create_session(src)  # the predicted reset fires
    assert sid2 != sid
    assert session_store.reset_marks(session_store.build_key(src)) == {sid2: "idle"}


def test_reshape_marks_round_boundaries():
    from serve.conversations import _reshape_history

    rows = [
        {"id": 1, "role": "user", "content": "q1", "session_id": "A",
         "created_at": "2026-09-15T10:00:00"},
        {"id": 2, "role": "assistant", "content": "a1", "session_id": "A"},
        {"id": 3, "role": "user", "content": "q2", "session_id": "B"},
        {"id": 4, "role": "assistant", "content": "a2", "session_id": "B"},
    ]
    out = _reshape_history(rows, {"B": "manual"})
    assert "round_start" not in out[0]
    assert out[2]["round_start"] is True
    assert out[2]["reset_reason"] == "manual"

    # a boundary without a recorded reason still flags the round
    out2 = _reshape_history(rows)
    assert out2[2]["round_start"] is True
    assert "reset_reason" not in out2[2]


def test_truncate_spans_rounds():
    db = SessionDB({})
    key = session_store.build_key(_src())
    sid1 = session_store.get_or_create_session(_src())
    message_store.rewrite_messages(sid1, [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
    ])
    sid2 = session_store.reset_session(session_store.build_key(_src()))
    message_store.rewrite_messages(sid2, [{"role": "user", "content": "q2"}])
    q1_id = message_store.load_transcript(key)[0]["id"]

    deleted = message_store.truncate_messages_from(key, sid2, q1_id)

    assert deleted == 3
    assert message_store.load_transcript(key) == []


def test_search_spans_reset_rounds():
    db = SessionDB({})
    key = session_store.build_key(_src())
    sid1 = session_store.get_or_create_session(_src())
    message_store.rewrite_messages(sid1, [{"role": "user", "content": "唯一标记词 zebra"}])
    sid2 = session_store.reset_session(session_store.build_key(_src()))
    message_store.rewrite_messages(sid2, [{"role": "user", "content": "current round"}])

    hits = fts.search("zebra")

    assert any("zebra" in (h["content"] or "") for h in hits)


def test_old_integer_key_schema_rejected(tmp_path, monkeypatch):
    """The pre-uuid messages table (integer autoincrement pk, no ord column)
    is incompatible with current read/write paths — opening it must fail
    loudly (a schema mismatch surfaces as SQL errors), never half-work."""
    import sqlite3
    import core.session._base as session_mod
    import pytest

    monkeypatch.setattr(session_mod, "_DB_PATH", tmp_path / "old.db")
    conn = sqlite3.connect(tmp_path / "old.db")
    conn.executescript("""
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
            role TEXT NOT NULL, content TEXT, tool_calls TEXT, tool_call_id TEXT,
            created_at TEXT);
    """)
    conn.commit()
    conn.close()

    with pytest.raises(Exception):
        session_mod.SessionDB()
