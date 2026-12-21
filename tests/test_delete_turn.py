"""L1 — delete_turn_span（历史对话按轮删除的 store 原语）行为契约：

- 最小删除单元 = 一轮完整交互：user 行 + 其 assistant/tool 行，到下一条
  真实 user 行之前；之后的轮次保留（与 truncate 的本质差异）
- 内部 nudge 行（[系统提示] 前缀）不作为轮边界——它归属所跟随的轮
- 末轮删除 = 删到结尾（等效 truncate from）
- meta/trace 级联清扫；未知 id 返回 0
"""
from core.session import message_store, session_store
from core.session import SessionDB, SessionSource

from core.session._types import INTERNAL_USER_PREFIX


def _mk_db():
    return SessionDB(config={})


def _src(conv="c1"):
    return SessionSource(platform="serve", chat_id=conv, user_id="u", chat_type="dm")


def _seed_rounds(sid, n_rounds=3, with_nudge_in_round=1):
    """n 轮对话；第 with_nudge_in_round 轮里插一条内部 nudge user 行。"""
    rows = []
    for r in range(1, n_rounds + 1):
        rows.append({"role": "user", "content": f"q{r}"})
        if r == with_nudge_in_round:
            rows.append({"role": "user", "content": INTERNAL_USER_PREFIX + "nudge"})
        rows.append({"role": "assistant", "content": f"a{r}"})
        rows.append({"role": "assistant", "content": "", "tool_calls": "[]",
                     "tool_call_id": "t1"})
        rows.append({"role": "tool", "tool_call_id": "t1", "content": "res"})
    message_store.rewrite_messages(sid, rows)


def _ids(sid):
    return [m["id"] for m in message_store.load_messages_with_id(sid)]


def test_delete_middle_turn_keeps_later_turns():
    db = _mk_db()
    sid = session_store.get_or_create_session(_src())
    _seed_rounds(sid, n_rounds=3)
    ids = _ids(sid)
    key = session_store.build_key(_src())
    # 第 1 轮的 user 行是 rows[0]（q1）——删它，第 2/3 轮必须活着
    q1 = ids[0]
    deleted = message_store.delete_turn_span(key, q1)
    # 第 1 轮 = q1 + nudge + a1 + toolcall行 + tool结果 = 5 行
    assert deleted == 5
    remaining = message_store.load_messages(sid)
    contents = [m["content"] for m in remaining if m.get("content")]
    assert "q2" in contents and "q3" in contents
    assert "q1" not in contents and "a1" not in contents
    # nudge 行随轮删除
    assert not any((c or "").startswith(INTERNAL_USER_PREFIX) for c in contents)


def test_delete_turn_with_nudge_bounded_by_next_real_user():
    """nudge 在轮中段：span 终点 = 下一条真实 user 行，nudge 不当边界。"""
    db = _mk_db()
    sid = session_store.get_or_create_session(_src())
    _seed_rounds(sid, n_rounds=2, with_nudge_in_round=1)
    ids = _ids(sid)
    key = session_store.build_key(_src())
    deleted = message_store.delete_turn_span(key, ids[0])
    assert deleted == 5  # q1+nudge+a1+toolcall+tool，到 q2 之前为止
    remaining = message_store.load_messages(sid)
    assert [m["content"] for m in remaining if m.get("content")][0] == "q2"


def test_delete_last_turn_deletes_to_end():
    db = _mk_db()
    sid = session_store.get_or_create_session(_src())
    _seed_rounds(sid, n_rounds=2, with_nudge_in_round=0)
    ids = _ids(sid)
    key = session_store.build_key(_src())
    # 每轮 4 行（q,a,toolcall,tool）：第 2 轮 user 行 = ids[4]
    q2 = ids[4]
    deleted = message_store.delete_turn_span(key, q2)
    assert deleted == 4  # q2,a2,toolcall,tool —— 无后续轮，删到结尾
    remaining = [m["content"] for m in message_store.load_messages(sid) if m.get("content")]
    assert remaining == ["q1", "a1", "res"]  # 第 1 轮完整保留（q,a,tool结果）


def test_delete_span_cleans_meta():
    db = _mk_db()
    sid = session_store.get_or_create_session(_src())
    message_store.rewrite_messages(sid, [
        {"role": "user", "content": "q1", "_attachments":
            [{"name": "x", "path": "/tmp/x", "size": 1}]},
        {"role": "assistant", "content": "a1", "_reasoning": "r"},
        {"role": "user", "content": "q2"},
        {"role": "assistant", "content": "a2"},
    ])
    ids = _ids(sid)
    key = session_store.build_key(_src())
    assert message_store.delete_turn_span(key, ids[0]) == 2
    # 被删轮的 meta（attachments/reasoning）随之清扫；q2/a2 轮无 meta
    orphans = db.execute("SELECT count(*) FROM message_meta").fetchone()[0]
    assert orphans == 0
    remaining = message_store.load_messages(sid)
    assert [m["content"] for m in remaining] == ["q2", "a2"]


def test_delete_turn_unknown_id_returns_zero():
    db = _mk_db()
    sid = session_store.get_or_create_session(_src())
    _seed_rounds(sid, n_rounds=1, with_nudge_in_round=0)
    key = session_store.build_key(_src())
    assert message_store.delete_turn_span(key, "nonexistent") == 0
    assert len(message_store.load_messages(sid)) == 4
