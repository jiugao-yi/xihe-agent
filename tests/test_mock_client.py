"""Runtime mock client (core/agent/mock_client.py): turn state machine,
response shapes, script hot reload, and the two injection seams.

The mock's cursor is derived from the message list per call — the interleaved-
conversations test is the regression guard for that invariant (one client
instance serves every concurrent serve conversation).
"""
import json
import os

from core.agent.mock_client import MockChatClient, mock_enabled

SC = [{"match": "创建",
       "turns": [
           {"tool_calls": [{"name": "write_file",
                            "arguments": {"path": "a.txt", "content": "hi"}}]},
           {"content": "done {tool_result}"},
       ]}]


def _client(scenarios=None, **mock_kw):
    cfg = {"mock": {"enabled": True, "scenarios": scenarios or [], **mock_kw}}
    return MockChatClient(cfg)


def _create(client, messages, stream=False):
    kwargs = {"model": "glm-test", "messages": messages}
    if stream:
        kwargs["stream"] = True
    return client.chat.completions.create(**kwargs)


def _user(text):
    return [{"role": "user", "content": text}]


def _cont(user_text, steps):
    """A mid-turn message list: user message + one assistant/tool pair per
    consumed scripted step (mirrors what the loop appends)."""
    msgs = [{"role": "user", "content": user_text}]
    for i, (name, result) in enumerate(steps):
        tid = f"t{i}"
        msgs.append({"role": "assistant", "content": None, "tool_calls": [
            {"id": tid, "type": "function",
             "function": {"name": name, "arguments": "{}"}}]})
        msgs.append({"role": "tool", "content": result, "tool_call_id": tid})
    return msgs


def _tc_name(response):
    return response.choices[0].message.tool_calls[0].function.name


# ---------------------------------------------------------------- state machine

def test_scripted_steps_advance_per_call():
    c = _client(SC)
    r1 = _create(c, _user("请创建文件"))
    assert _tc_name(r1) == "write_file"
    assert r1.choices[0].message.content is None

    r2 = _create(c, _cont("请创建文件", [("write_file", "wrote a.txt")]))
    msg = r2.choices[0].message
    assert msg.content == "done wrote a.txt"
    assert msg.tool_calls is None


def test_midturn_steer_rematches_on_steer_text():
    c = _client(SC)
    msgs = _cont("请创建文件", [("write_file", "wrote a.txt")])
    msgs.append({"role": "user", "content": "改成 b.txt"})
    # the steer text becomes the new match target; unmatched -> echo fallback
    r = _create(c, msgs)
    assert r.choices[0].message.content.startswith("[mock]")
    assert "改成 b.txt" in r.choices[0].message.content


def test_exhausted_script_falls_back_to_tool_summary():
    c = _client(SC)
    _create(c, _user("创建文件"))
    _create(c, _cont("创建文件", [("write_file", "wrote a.txt")]))
    # one more tool round past the script -> summarize and finish
    r = _create(c, _cont("创建文件", [("write_file", "wrote a.txt"),
                                     ("write_file", "second")]))
    msg = r.choices[0].message
    assert msg.content.startswith("[mock] 工具执行完成")
    assert "second" in msg.content
    assert msg.tool_calls is None


def test_no_match_echo_fallback():
    c = _client(SC)
    r = _create(c, _user("随便聊聊天气"))
    assert r.choices[0].message.content.startswith("[mock]")
    assert "随便聊聊天气" in r.choices[0].message.content


def test_catchall_used_only_when_nothing_else_matched():
    c = _client(SC + [{"turns": [{"content": "catchall-hit"}]}])
    assert _tc_name(_create(c, _user("创建文件"))) == "write_file"
    assert _create(c, _user("other")).choices[0].message.content == "catchall-hit"


def test_interleaved_conversations_keep_independent_cursors():
    c = _client([{"match": "alpha", "turns": [{"tool_calls": [{"name": "a1"}]},
                                              {"tool_calls": [{"name": "a2"}]}]},
                 {"match": "beta", "turns": [{"tool_calls": [{"name": "b1"}]},
                                             {"tool_calls": [{"name": "b2"}]}]}])
    assert _tc_name(_create(c, _user("alpha task"))) == "a1"
    assert _tc_name(_create(c, _user("beta task"))) == "b1"
    # beta's progress must not advance alpha's cursor (shared client instance)
    assert _tc_name(_create(c, _cont("alpha task", [("a1", "ok")]))) == "a2"
    assert _tc_name(_create(c, _cont("beta task", [("b1", "ok")]))) == "b2"


def test_substring_match_case_insensitive():
    c = _client([{"match": "Hello", "turns": [{"content": "hit"}]}])
    assert _create(c, _user("say hello world")).choices[0].message.content == "hit"


def test_regex_match():
    c = _client([{"match": r"^approv\w+", "regex": True,
                  "turns": [{"content": "reg-hit"}]}])
    assert _create(c, _user("APPROVAL flow")).choices[0].message.content == "reg-hit"


# ----------------------------------------------------------------- empty guard

def test_empty_scripted_content_degrades_to_fallback():
    c = _client([{"turns": [{"content": "   "}]}])
    r = _create(c, _user("hi"))
    assert r.choices[0].message.content.startswith("[mock]")


# ------------------------------------------------------------------- tool ids

def test_tool_call_ids_unique_across_calls():
    c = _client([{"turns": [{"tool_calls": [{"name": "t"}]}]}])
    ids = []
    for _ in range(2):
        r = _create(c, _user("x"))
        ids.append(r.choices[0].message.tool_calls[0].id)
    assert ids[0] != ids[1]
    assert ids[0].startswith("call_mock_")


# ---------------------------------------------------------------- placeholders

def test_user_message_placeholder_truncated():
    c = _client([{"turns": [{"content": "u={user_message}"}]}])
    r = _create(c, _user("x" * 300))
    assert "x" * 200 in r.choices[0].message.content
    assert "x" * 201 not in r.choices[0].message.content


def test_tool_result_placeholder():
    c = _client([{"match": "创建",
                  "turns": [{"tool_calls": [{"name": "write_file",
                                             "arguments": {"path": "a.txt"}}]},
                            {"content": "t={tool_result}"}]}])
    # 非 JSON 工具结果原样透传（换行保留）
    r = _create(c, _cont("创建文件", [("write_file", "line1\nline2  folded")]))
    assert "t=line1\nline2  folded" in r.choices[0].message.content


def test_tool_result_placeholder_json_full_text():
    """JSON 工具结果全量展开：text 正文原样（含换行），其余字段摘要行。"""
    import json as _json
    payload = _json.dumps({"text": "一.10. OCR 识别\n第二行文本", "lines": [
        {"text": "一.10. OCR 识别", "confidence": 0.83}] * 9, "count": 9},
        ensure_ascii=False)
    c = _client([{"match": "识别",
                  "turns": [{"tool_calls": [{"name": "image_ocr"}]},
                            {"content": "识别完成：\n{tool_result}"}]}])
    r = _create(c, _cont("识别图片", [("image_ocr", payload)]))
    body = r.choices[0].message.content
    assert "一.10. OCR 识别\n第二行文本" in body          # 正文原样
    assert "count=9" in body                              # 标量字段摘要
    assert "lines=[9 项]" in body                         # 数组只报项数
    assert "confidence" not in body                       # 数组内容不展开


def test_tool_result_placeholder_clip():
    """超 _TOOL_RESULT_LIMIT 截断并标注——台词不会把企微 4000 静默丢尾放大成
    无声丢内容：mock 层先截并给提示。"""
    import json as _json
    long_text = "x" * 5000
    payload = _json.dumps({"text": long_text, "count": 1}, ensure_ascii=False)
    c = _client([{"match": "读",
                  "turns": [{"tool_calls": [{"name": "read_file"}]},
                            {"content": "{tool_result}"}]}])
    r = _create(c, _cont("读取", [("read_file", payload)]))
    body = r.choices[0].message.content
    assert len(body) < 5200
    assert body.endswith("（截断，完整内容见工具卡片）")


# -------------------------------------------------------------------- shapes

def test_streaming_content_split_with_usage_tail():
    c = _client([{"turns": [{"content": "abcdefgh"}]}], stream_chunks=4)
    chunks = list(_create(c, _user("hi"), stream=True))
    deltas = [ch.choices[0].delta.content for ch in chunks if ch.choices]
    assert len([d for d in deltas if d]) == 4
    assert "".join(deltas) == "abcdefgh"
    assert chunks[-1].choices == []
    assert chunks[-1].usage.prompt_tokens == 10


def test_streaming_tool_call_deltas_indexed():
    c = _client([{"turns": [{"tool_calls": [{"name": "t1", "arguments": {"a": 1}},
                                            {"name": "t2"}]}]}])
    chunks = _create(c, _user("hi"), stream=True)
    tc_deltas = [tc for ch in chunks if ch.choices
                 for tc in (ch.choices[0].delta.tool_calls or [])]
    assert [tc.index for tc in tc_deltas] == [0, 1]
    assert tc_deltas[0].id.startswith("call_mock_")
    assert json.loads(tc_deltas[0].function.arguments)["a"] == 1


def test_streaming_reasoning_deltas():
    c = _client([{"turns": [{"content": "answer", "reasoning": "thinking..."}]}])
    chunks = _create(c, _user("hi"), stream=True)
    reasoning = [ch.choices[0].delta.reasoning_content for ch in chunks if ch.choices]
    assert "".join(r for r in reasoning if r) == "thinking..."


def test_calls_record_bounded():
    c = _client()
    for _ in range(40):
        _create(c, _user("hi"))
    assert len(c.calls) == 32
    assert c.calls[-1]["branch"].startswith("fallback=")


# --------------------------------------------------------------- script file

def test_script_file_hot_reload(tmp_path):
    f = tmp_path / "script.yaml"
    f.write_text("scenarios:\n"
                 "  - match: 'a'\n"
                 "    turns:\n"
                 "      - content: v1\n", encoding="utf-8")
    c = _client([], script_file=str(f))
    assert _create(c, _user("aaa")).choices[0].message.content == "v1"

    f.write_text("scenarios:\n"
                 "  - match: 'a'\n"
                 "    turns:\n"
                 "      - content: v2\n", encoding="utf-8")
    st = os.stat(f)
    os.utime(f, (st.st_atime + 5, st.st_mtime + 5))
    assert _create(c, _user("aaa")).choices[0].message.content == "v2"


def test_script_file_broken_yaml_keeps_previous(tmp_path):
    f = tmp_path / "script.yaml"
    f.write_text("scenarios:\n"
                 "  - match: 'a'\n"
                 "    turns:\n"
                 "      - content: v1\n", encoding="utf-8")
    c = _client([], script_file=str(f))
    assert _create(c, _user("aaa")).choices[0].message.content == "v1"

    f.write_text("scenarios: [broken", encoding="utf-8")
    st = os.stat(f)
    os.utime(f, (st.st_atime + 5, st.st_mtime + 5))
    assert _create(c, _user("aaa")).choices[0].message.content == "v1"


def test_malformed_scenarios_skipped_not_raised():
    c = _client(["not-a-dict", {"turns": "no"}, {"tool_calls": "x"},
                 {"turns": [{"tool_calls": [{"arguments": "{}"}]}]},
                 {"turns": [{"content": "ok"}]}])
    r = _create(c, _user("hi"))
    assert r.choices[0].message.content == "ok"


def test_script_file_wins_over_inline(tmp_path):
    f = tmp_path / "script.yaml"
    f.write_text("scenarios:\n"
                 "  - match: 'a'\n"
                 "    turns:\n"
                 "      - content: from-file\n", encoding="utf-8")
    c = _client([{"match": "a", "turns": [{"content": "from-inline"}]}],
                script_file=str(f))
    assert _create(c, _user("aaa")).choices[0].message.content == "from-file"


# ------------------------------------------------------------------ injection

def _mock_config(fake_config):
    cfg = dict(fake_config)
    cfg["mock"] = {"enabled": True}
    return cfg


def test_shared_context_injects_mock_and_cuts_aux(fake_config):
    from core.context import SharedContext
    from core.agent.mock_client import MockChatClient as M
    ctx = SharedContext(_mock_config(fake_config))
    assert isinstance(ctx.llm_client, M)
    assert not ctx.aux.is_available()


def test_agent_fallback_injects_mock_and_cuts_aux(fake_config):
    from core.agent import XiheAgent
    from core.agent.mock_client import MockChatClient as M
    agent = XiheAgent(config=_mock_config(fake_config),
                      is_subagent=True, system_prompt_override="T.")
    assert isinstance(agent.llm_client, M)
    assert not agent.aux.is_available()


def test_agent_fallback_without_mock_builds_real_client(fake_config, monkeypatch):
    from core.agent import agent as agent_mod
    from core.agent import XiheAgent

    sentinel = object()
    monkeypatch.setattr(agent_mod, "OpenAI", lambda **kw: sentinel)
    agent = XiheAgent(config=fake_config, is_subagent=True,
                      system_prompt_override="T.")
    assert agent.llm_client is sentinel


def test_mock_enabled_helper():
    assert mock_enabled({"mock": {"enabled": True}})
    assert not mock_enabled({"mock": {"enabled": False}})
    assert not mock_enabled({})
    assert not mock_enabled(None)

def test_reasoning_only_step_gets_fallback_content():
    """reasoning-only 剧本步必须补兜底内容：loop 的空响应判定只读 content，
    reasoning-only 会让 nudge（user 消息）把游标归零、同一步无限重发，
    三连空后终局"连续返回空响应"——刚重置会话第一条消息即死的回归。"""
    c = _client([{"turns": [{"reasoning": "只思考不回答"}]}])
    r = _create(c, _user("随便什么"))
    msg = r.choices[0].message
    assert msg.reasoning_content == "只思考不回答"
    assert (msg.content or "").strip()  # 兜底内容保证 loop 有可执行输出


def test_reasoning_placeholder_replaced():
    """reasoning 与 content 同走占位符替换（{user_message} 等）。"""
    c = _client([{"turns": [{"reasoning": "输入是：{user_message}",
                             "content": "收到：{user_message}"}]}])
    r = _create(c, _user("你好世界"))
    msg = r.choices[0].message
    assert "你好世界" in msg.reasoning_content
    assert "你好世界" in msg.content
