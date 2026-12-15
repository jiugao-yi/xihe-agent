"""L1 — message_meta 列形态审计（列位错位的常驻回归防线）。

0082 批次在真实库里发现四族化石（历史写入路径把值写进语义错误的列：
reasoning↔usage 互换、turn_id 装思考文本、usage 装附件数组、children 装
时间戳、attachments/approval 互换——总计数千行）。修复后本测试把
【写入路径的各列落位】钉成契约：rewrite 落一批已知形态的行，逐列断言
"该列的值长它该有的样子"。任何 future INSERT 参数序/列名错位在这里当场爆。

谓词设计（对真实库 2852 行验证过零误报）：
- turn_id: 32 位小写 hex（uuid.hex）
- reasoning: 非空时不以 '{' 开头（不是 JSON 对象——它是思考文本快照）
- usage: JSON 对象且含 "prompt" 键（token 记账）
- attachments / children / deliveries: JSON 数组
- approval: JSON 对象（含 decision）
- created_at: ISO 时间戳（2 开头的年份）
"""
import json

import pytest

from core.session import message_store, session_store
from core.session import SessionDB, SessionSource

_HEX = set("0123456789abcdef")


def _mk_db():
    return SessionDB(config={})


def _src(conv="shape1"):
    return SessionSource(platform="serve", chat_id=conv, user_id="u", chat_type="dm")


def _assert_column_shapes(db):
    """全表逐列形态断言 — 一个 helper 供多测试复用（单行断言失败时带 id 定位）。"""
    rows = db.execute(
        "SELECT mm.message_id, mm.turn_id, mm.reasoning, mm.usage, mm.attachments, "
        "mm.children, mm.approval, mm.deliveries, mm.created_at "
        "FROM message_meta mm").fetchall()
    assert rows, "meta 行为空——写入路径根本没落 meta"
    for r in rows:
        mid = r["message_id"][:8]
        tid = r["turn_id"]
        if tid is not None:
            assert len(tid) == 32 and all(ch in _HEX for ch in tid), \
                f"{mid}: meta.turn_id 装了非 uuid 值: {tid[:60]!r}"
        reason = r["reasoning"]
        if reason is not None:
            assert not reason.startswith("{"), \
                f"{mid}: meta.reasoning 装了 JSON 对象（usage/其他列的值）: {reason[:60]!r}"
        usage = r["usage"]
        if usage is not None:
            data = json.loads(usage)
            assert isinstance(data, dict) and "prompt" in data, \
                f"{mid}: meta.usage 不是 token 记账对象: {usage[:60]!r}"
        for col in ("attachments", "children", "deliveries"):
            val = r[col]
            if val is not None:
                assert val.startswith("["), \
                    f"{mid}: meta.{col} 不是 JSON 数组: {val[:60]!r}"
        approval = r["approval"]
        if approval is not None:
            data = json.loads(approval)
            assert isinstance(data, dict) and "decision" in data, \
                f"{mid}: meta.approval 不是决议对象: {approval[:60]!r}"
        created = r["created_at"]
        if created is not None:
            assert created[:2] == "20", \
                f"{mid}: meta.created_at 不是 ISO 时间戳: {created[:60]!r}"


def test_column_shapes_after_full_feature_batch():
    """一次 rewrite 落齐所有 meta 特征的行（reasoning/usage/attachments/
    approval/deliveries/children），逐列断言落位。任何 INSERT 列名↔参数
    错位在本测试当场爆——这是 0082 四族化石的常驻防线。"""
    db = _mk_db()
    tool_result = json.dumps({
        "exit_code": 0, "output": "done",
        "approval_record": {"decision": "approved", "summary": "危险操作",
                            "reason": "用户批准"},
        "_delivery": {"kind": "image", "path": "/tmp/chart.png",
                      "caption": "柱状图"},
    })
    message_store.rewrite_messages(sid := session_store.get_or_create_session(_src()), [
        {"role": "user", "content": "画图", "_attachments":
            [{"name": "in.png", "path": "/tmp/in.png", "size": 5}]},
        {"role": "assistant", "content": "我来画。", "_reasoning": "先加载可视化 skill"},
        {"role": "assistant", "tool_calls": [
            {"id": "t1", "type": "function",
             "function": {"name": "send_image", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t1", "content": tool_result},
        {"role": "assistant", "tool_calls": [
            {"id": "t2", "type": "function",
             "function": {"name": "delegate_sub_agent", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t2", "content": json.dumps(
            {"session_key": "agent:main:delegate:dm:sub", "label": "sub-1"},
        ), "_children": [{"session_key": "agent:main:delegate:dm:sub",
                          "label": "sub-1"}]},
        {"role": "assistant", "content": "画好了", "_usage":
            {"prompt": 100, "completion": 20, "total": 120, "calls": 2}},
    ])
    _assert_column_shapes(db)
    # 各特征确实落在【自己的列】（不是恰好没炸，而是值对）
    raw = {r["role"] + str(i): r for i, r in enumerate(db.execute(
        "SELECT m.role, mm.turn_id, mm.reasoning, mm.usage, mm.attachments, "
        "mm.children, mm.approval, mm.deliveries FROM messages m "
        "JOIN message_meta mm ON mm.message_id = m.id ORDER BY m.ord").fetchall())}
    tool_rows = [r for k, r in raw.items() if r["role"] == "tool"]
    # approval 记录在 approval 列（第一个 tool 行）
    assert json.loads(tool_rows[0]["approval"])["decision"] == "approved"
    # delivery 记录在 deliveries 列
    assert json.loads(tool_rows[0]["deliveries"])[0]["path"] == "/tmp/chart.png"
    # children 指针在 children 列（第二个 tool 行）
    assert json.loads(tool_rows[1]["children"])[0]["label"] == "sub-1"
    # 用户附件在 attachments 列（user 行）；多条同 role 行跳过 meta 空的
    user_rows = [r for k, r in raw.items()
                 if r["role"] == "user" and r["attachments"]]
    assert json.loads(user_rows[0]["attachments"])[0]["name"] == "in.png"
    # reasoning/usage 各自归位（assistant 多行，过滤出有值的）
    asst = [r for k, r in raw.items() if r["role"] == "assistant"]
    assert any(r["reasoning"] == "先加载可视化 skill" for r in asst)
    usage_rows = [r for r in asst if r["usage"]]
    assert any(json.loads(r["usage"])["total"] == 120 for r in usage_rows)


def test_no_delivery_record_leaks_into_model_view():
    """投递记录（_delivery）是渲染面数据：rewrite 剥进 meta.deliveries 后，
    模型面向的 load_messages 必须干净——content 无 _delivery 键、行不消失
    （tool 配对完整）。0082 曾因投递行泄漏模型上下文打补丁，此测试钉死。"""
    db = _mk_db()
    message_store.rewrite_messages(
        session_store.get_or_create_session(_src()), [
        {"role": "user", "content": "发图"},
        {"role": "assistant", "tool_calls": [
            {"id": "t1", "type": "function",
             "function": {"name": "send_image", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t1", "content": json.dumps(
            {"success": True, "image_path": "/tmp/a.png",
             "_delivery": {"kind": "image", "path": "/tmp/a.png",
                           "caption": "图"}})},
    ])
    loaded = message_store.load_messages(
        session_store.get_or_create_session(_src()))
    # tool 行保留（OpenAI 配对完整），但 content 无 _delivery 键
    tool_row = loaded[2]
    data = json.loads(tool_row["content"])
    assert "_delivery" not in data
    assert data["success"] is True
    # 配对完整：assistant tool_calls 与 tool 行 1:1
    assert loaded[1]["tool_calls"][0]["id"] == "t1"
    assert tool_row["tool_call_id"] == "t1"


def test_delivery_meta_renders_as_bubble_attachments():
    """渲染面（load_transcript → fold 的输入）：tool 行的 meta.deliveries
    带回 transcript 行——serve _reshape_history 据此把图挂到轮气泡。"""
    message_store.rewrite_messages(
        session_store.get_or_create_session(_src()), [
        {"role": "user", "content": "发图"},
        {"role": "assistant", "tool_calls": [
            {"id": "t1", "type": "function",
             "function": {"name": "send_image", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t1", "content": json.dumps(
            {"success": True,
             "_delivery": {"kind": "image", "path": "/tmp/a.png",
                           "caption": "我的图"}})},
    ])
    shown = message_store.load_transcript(session_store.build_key(_src()))
    tool_row = shown[2]
    assert tool_row["deliveries"][0]["path"] == "/tmp/a.png"
    assert tool_row["deliveries"][0]["caption"] == "我的图"


def test_created_at_never_backfilled_with_uuid():
    """0082 化石族：created_at 曾被写入 uuid/message_id。rewrite 的回写
    （meta created_at）必须始终是 ISO 时间戳——失败形态：写入了行 id。"""
    db = _mk_db()
    sid = session_store.get_or_create_session(_src())
    message_store.rewrite_messages(sid, [
        {"role": "user", "content": "q", "_reasoning": "r"},
    ])
    _assert_column_shapes(db)
    raw = db.execute(
        "SELECT mm.created_at, m.id FROM message_meta mm "
        "JOIN messages m ON m.id = mm.message_id").fetchone()
    assert raw["created_at"][:2] == "20"
    assert raw["created_at"] != raw["id"]
