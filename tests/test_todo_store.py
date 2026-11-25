# -*- coding: utf-8 -*-
"""todos 表存储契约：todo 工具面经 SessionDB 行操作（替代 todos.json），
delete_session 清扫 + 会话隔离。存储经 set_db 注入——tool 面不认识 agent。"""
import json
from core.session import session_store, todo_store, trace_store
from types import SimpleNamespace

import pytest

import tools.todo_tool as tt
from core.session import SessionSource, get_db


@pytest.fixture
def todo_db():
    """conftest.isolate_db 已把 _DB_PATH 指向 tmp 并重置单例——get_db() 即本测实例。"""
    return get_db()


def _kw(session_key):
    return {"context": {"session_key": session_key}}


def test_todo_add_list_update_delete_roundtrip(todo_db):
    sk = "agent:main:cli:dm:t1"
    kw = _kw(sk)

    added = json.loads(tt._todo({"action": "add", "title": "写设计"},
                                **kw))
    assert added["success"] is True
    updated = json.loads(tt._todo(
        {"action": "update", "id": added["item"]["id"],
         "status": "completed"}, **kw))
    assert updated["item"]["status"] == "completed"

    listed = json.loads(tt._todo({"action": "list"}, **kw))
    assert listed["count"] == 1
    assert listed["items"][0]["status"] == "completed"

    # 中间删除后再 add：seq/id 取 MAX(seq)+1，不得与残留行冲突（事故回归）
    a2 = json.loads(tt._todo({"action": "add", "title": "第二项"}, **kw))
    json.loads(tt._todo({"action": "delete", "id": a2["item"]["id"]}, **kw))
    a3 = json.loads(tt._todo({"action": "add", "title": "第三项"}, **kw))
    assert a3["success"] is True
    assert json.loads(tt._todo({"action": "list"}, **kw))["count"] == 2

    deleted = json.loads(tt._todo(
        {"action": "delete", "id": added["item"]["id"]}, **kw))
    assert deleted["success"] is True
    json.loads(tt._todo({"action": "delete", "id": a3["item"]["id"]}, **kw))
    assert json.loads(tt._todo({"action": "list"}, **kw))["count"] == 0


def test_todo_lists_scoped_by_session(todo_db):
    sk1 = "agent:main:cli:dm:a"
    sk2 = "agent:main:cli:dm:b"
    tt._todo({"action": "add", "title": "A 的清单"},
             **_kw(sk1))
    tt._todo({"action": "add", "title": "B 的清单"},
             **_kw(sk2))
    a = json.loads(tt._todo({"action": "list"}, **_kw(sk1)))
    b = json.loads(tt._todo({"action": "list"}, **_kw(sk2)))
    assert a["items"][0]["title"] == "A 的清单"
    assert b["items"][0]["title"] == "B 的清单"


def test_delete_session_sweeps_todos(todo_db):
    import core.session._base as session_mod
    from core.session import SessionDB, SessionSource

    db = SessionDB(config={})
    src = SessionSource(platform="cli", chat_id="sweep", chat_type="dm")
    sid = session_store.get_or_create_session(src)
    sk = session_store.build_key(src)
    trace_store.insert_turn_row("t-sweep", sk, sid)
    trace_store.flush_span_events([{"phase": "start", "turn_id": "t-sweep", "seq": 1,
                           "parent_seq": 0, "session_key": sk, "session_id": sid,
                           "kind": "tool", "name": "tool:x", "started_at": 0.0}])
    todo_store.add_item(sk, "t")
    assert db.execute("SELECT COUNT(*) FROM todos WHERE session_key=?",
                       (sk,)).fetchone()[0] == 1

    session_store.delete_session(sk)
    assert db.execute("SELECT COUNT(*) FROM todos WHERE session_key=?",
                       (sk,)).fetchone()[0] == 0
