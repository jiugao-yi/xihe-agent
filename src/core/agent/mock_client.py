"""Runtime mock LLM client — scripted scenarios + reactive fallback.

Lets the real app (chat / serve / gateway) run end-to-end without real model
calls: tools execute, sessions persist, WS frames flow — only the responses
are fake. Enabled via the ``mock:`` config section; injected at the two
``llm_client`` seams (``SharedContext.__init__`` and the ``XiheAgent``
fallback, which also covers delegate/specialist children).

Turn selection is derived from the request's message list on every call, never
stored on the instance: one client is shared across all concurrent serve
conversations, so instance state would bleed across turns.
"""
import itertools
import json
import logging
import re
import time
from collections import deque
from math import ceil
from pathlib import Path
from types import SimpleNamespace

logger = logging.getLogger(__name__)


def mock_enabled(config: dict | None) -> bool:
    return bool(((config or {}).get("mock") or {}).get("enabled"))


def tool_call_ns(tc: dict) -> SimpleNamespace:
    """Non-streaming tool_call object: loop reads .id / .function.name / .function.arguments."""
    return SimpleNamespace(
        id=tc["id"],
        function=SimpleNamespace(name=tc["name"], arguments=tc.get("arguments", "{}")),
    )


def tool_call_delta_ns(tc: dict, index: int) -> SimpleNamespace:
    """Streaming tool_call delta: loop accumulates by .index, reads .id / .function.*."""
    return SimpleNamespace(
        index=index,
        id=tc["id"],
        function=SimpleNamespace(name=tc["name"], arguments=tc.get("arguments", "{}")),
    )


def usage_ns(prompt_tokens: int = 10, completion_tokens: int = 5) -> SimpleNamespace:
    return SimpleNamespace(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)


def _delta_chunk(content=None, tool_calls=None, reasoning=None) -> SimpleNamespace:
    delta = SimpleNamespace(content=content, tool_calls=tool_calls, reasoning_content=reasoning)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)


def _split_text(text: str, n: int) -> list[str]:
    if not text:
        return []
    n = max(1, min(n, len(text)))
    size = ceil(len(text) / n)
    return [text[i:i + size] for i in range(0, len(text), size)]


def _int_or(value, default: int, where: str) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        logger.warning("mock %s: expected int, got %r — using %d", where, value, default)
        return default


def _normalize_scenarios(raw, where: str) -> list[dict]:
    """Validate scenario entries; malformed ones are warned and skipped, never raise."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        logger.warning("mock %s: scenarios must be a list, got %s — ignored",
                       where, type(raw).__name__)
        return []
    out = []
    for i, sc in enumerate(raw):
        turns = sc.get("turns") if isinstance(sc, dict) else None
        if not isinstance(turns, list):
            logger.warning("mock %s: scenario #%d must be a mapping with a turns list — skipped",
                           where, i)
            continue
        malformed = any(
            not isinstance(t, dict)
            or any(not isinstance(tc, dict) or not tc.get("name")
                   for tc in (t.get("tool_calls") or []))
            for t in turns)
        if malformed:
            logger.warning("mock %s: scenario #%d has malformed turns/tool_calls "
                           "(mapping with a name required) — skipped", where, i)
            continue
        out.append(sc)
    return out


def _resolve_refs_in(value, resolver, msgs):
    """Recursively apply a string resolver to every string in a nested
    dict/list value — JSON escapes stay intact (values, not serialized text)."""
    if isinstance(value, str):
        return resolver(value, msgs)
    if isinstance(value, dict):
        return {k: _resolve_refs_in(v, resolver, msgs) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_refs_in(v, resolver, msgs) for v in value]
    return value


class MockChatClient:
    """``openai.OpenAI`` stand-in driven by the ``mock:`` config section.

    ``scenarios`` match the *last user message* of each turn (substring, or
    regex with ``regex: true``; empty/absent match = catch-all, used only when
    nothing else matched). Within a turn the script advances one step per
    call — the cursor is the count of assistant messages appended since the
    last user message. Past the script, or with no match: reactive fallback
    (summarize the last tool result, or echo the user message) and finish.
    """

    def __init__(self, config: dict | None):
        mock = ((config or {}).get("mock") or {})
        self._inline = _normalize_scenarios(mock.get("scenarios"), "mock.scenarios")
        self._script_file = str(mock.get("script_file") or "")
        if self._inline and self._script_file:
            logger.warning("mock: both scenarios and script_file set — script_file wins")
        self._stream_chunks = max(1, _int_or(mock.get("stream_chunks"), 3, "stream_chunks"))
        self._stream_delay_ms = max(0, _int_or(mock.get("stream_delay_ms"), 0, "stream_delay_ms"))
        self._ttft_delay_ms = max(0, _int_or(mock.get("ttft_delay_ms"), 0, "ttft_delay_ms"))
        self._prefix = str(mock.get("fallback_prefix") or "[mock]")
        # GIL makes next() atomic — unique ids across concurrent conversations
        self._id_seq = itertools.count(1)
        self.calls: deque = deque(maxlen=32)
        self._file_cache: tuple[float, list] | None = None

        owner = self

        class _Completions:
            def create(_self, **kwargs):  # noqa: N805 (matches SDK calling style)
                return owner._create(**kwargs)

        class _Chat:
            def __init__(_self):
                _self.completions = _Completions()

        self.chat = _Chat()

    # ------------------------------------------------------------------ scripts

    def _scenarios(self) -> list[dict]:
        if self._script_file:
            return self._load_script_file()
        return self._inline

    def _load_script_file(self) -> list[dict]:
        path = Path(self._script_file).expanduser()
        if not path.is_absolute():
            from core.config import AGENT_HOME
            path = AGENT_HOME / path
        try:
            mtime = path.stat().st_mtime
        except OSError as e:
            logger.warning("mock script_file %s unreadable (%s) — no scripts loaded", path, e)
            return []
        if self._file_cache and self._file_cache[0] == mtime:
            return self._file_cache[1]
        try:
            import yaml
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            scenarios = _normalize_scenarios(
                data.get("scenarios") if isinstance(data, dict) else None, str(path))
            logger.info("mock script loaded: %s (%d scenarios)", path, len(scenarios))
        except Exception as e:
            if self._file_cache:
                logger.warning("mock script reload failed (%s) — keeping previous script", e)
                return self._file_cache[1]
            logger.warning("mock script_file %s failed to parse (%s) — no scripts loaded", path, e)
            return []
        # mtime-keyed hot reload: scripts can be edited while serve/gateway runs
        self._file_cache = (mtime, scenarios)
        return scenarios

    @staticmethod
    def _match(scenarios: list[dict], turn_text: str) -> dict | None:
        catchall = None
        for sc in scenarios:
            pat = str(sc.get("match") or "")
            if not pat:
                if catchall is None:
                    catchall = sc
                continue
            if sc.get("regex"):
                try:
                    if re.search(pat, turn_text, re.IGNORECASE):
                        return sc
                except re.error as e:
                    logger.warning("mock scenario match %r invalid regex (%s)", pat, e)
            elif pat.lower() in turn_text.lower():
                return sc
        return catchall

    # ------------------------------------------------------------------- create

    def _create(self, **kwargs):
        if self._ttft_delay_ms:
            time.sleep(self._ttft_delay_ms / 1000.0)
        msgs = kwargs.get("messages") or []
        last_role = msgs[-1].get("role") if msgs else None
        last_user_idx = max((i for i, m in enumerate(msgs) if m.get("role") == "user"),
                            default=-1)
        turn_text = self._msg_text(msgs[last_user_idx]) if last_user_idx >= 0 else ""
        cursor = sum(1 for m in msgs[last_user_idx + 1:] if m.get("role") == "assistant")

        scenario = self._match(self._scenarios(), turn_text)
        turns = scenario.get("turns", []) if scenario else []
        if scenario is not None and cursor < len(turns):
            turn = turns[cursor]
            branch = f"scenario={scenario.get('match') or '*'} step={cursor + 1}/{len(turns)}"
        else:
            turn = None
            branch = "fallback=tool_summary" if last_role == "tool" else "fallback=echo"

        content, tcs, reasoning = self._emission(turn, msgs, turn_text, last_role)
        usage = usage_ns()
        self.calls.append({"model": kwargs.get("model"), "messages": len(msgs),
                           "last_role": last_role, "branch": branch,
                           "stream": bool(kwargs.get("stream"))})
        logger.info("mock llm call: %s | model=%s msgs=%d stream=%s",
                    branch, kwargs.get("model"), len(msgs), bool(kwargs.get("stream")))
        if kwargs.get("stream"):
            return self._build_stream(content, tcs, reasoning, usage)
        return self._build_response(content, tcs, reasoning, usage)

    @staticmethod
    def _msg_text(msg: dict | None) -> str:
        if not msg:
            return ""
        c = msg.get("content")
        if isinstance(c, str):
            return c
        if isinstance(c, list):  # multimodal parts — keep the text parts
            return " ".join(p.get("text", "") for p in c if isinstance(p, dict))
        return str(c or "")

    def _emission(self, turn, msgs, turn_text: str, last_role):
        """Returns (content, tool_calls, reasoning). Never an empty terminal
        turn: an empty response trips the loop's nudge/retry machinery, which
        the mock would re-match into a loop."""
        reasoning = None
        tcs_raw = None
        content = None
        if turn is not None:
            reasoning = turn.get("reasoning") or None
            if isinstance(reasoning, str):
                reasoning = self._placeholders(reasoning, msgs, turn_text)
            tcs_raw = turn.get("tool_calls")
            c = turn.get("content")
            content = self._placeholders(c, msgs, turn_text) if isinstance(c, str) else c
        tcs = self._normalize_tool_calls(tcs_raw, msgs)
        # reasoning 不算可执行输出：loop 的空响应判定只读 content/tool_calls，
        # reasoning-only 步会触发 nudge——而 nudge 是 user 消息，游标（最后一条
        # user 之后的 assistant 行数）随之归零，同一剧本步被无限重发（空响应
        # 三连 → 终局警告）。reasoning-only 步一并补兜底内容。
        if not tcs and not (isinstance(content, str) and content.strip()):
            content = self._fallback_content(msgs, turn_text, last_role)
        return content, tcs, reasoning

    def _fallback_content(self, msgs, turn_text: str, last_role) -> str:
        if last_role == "tool":
            return f"{self._prefix} 工具执行完成。结果摘要：{self._snippet(self._last_tool_text(msgs))}"
        return f"{self._prefix} 已收到消息（未匹配脚本）：{self._snippet(turn_text, 120)}"

    @staticmethod
    def _last_tool_text(msgs) -> str:
        for m in reversed(msgs):
            if m.get("role") == "tool":
                return MockChatClient._msg_text(m)
        return ""

    # {tool_result} 展开后的单条上限。投递层截断现状：桌面/CLI 透传不裁剪；
    # WeCom send/stream 每条 content[:4000] 静默丢尾（无引用无提示）。对齐
    # 4000 保证了最紧的端不无声丢内容；超顶在此截断并标注。
    _TOOL_RESULT_LIMIT = 4000

    def _tool_digest(self, text: str) -> str:
        """{tool_result} 占位符的展开：把工具结果 JSON 解析成可读文本全量
        呈现（text/answer 等正文原样含换行，其余字段一行摘要），单条受
        _TOOL_RESULT_LIMIT 硬顶。非 JSON 原样。"""
        text = (text or "").strip()
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return self._clip(text)
        if isinstance(data, dict):
            err = data.get("error")
            if err:
                return self._clip(f"失败：{err}")
            ans = data.get("answer")
            if ans:
                # clarify 的 answer = 用户选择项内容，原样呈现
                return self._clip(str(ans))
            body = data.get("text")
            if body:
                # 文本型工具（image_ocr / vision_analyze 等）的主结果
                parts = [str(body)]
                for k, v in data.items():
                    if k in ("text", "answer"):
                        continue
                    if isinstance(v, (bool, int, float)):
                        parts.append(f"{k}={v}")
                    elif isinstance(v, str) and v.strip():
                        parts.append(f"{k}={self._snippet(v, 80)}")
                    elif isinstance(v, list):
                        parts.append(f"{k}=[{len(v)} 项]")
                return self._clip("\n".join(str(p) for p in parts))
            parts = []
            for k, v in data.items():
                if isinstance(v, (bool, int, float)):
                    parts.append(f"{k}={v}")
                elif isinstance(v, str) and v.strip():
                    parts.append(f"{k}={self._snippet(v, 80)}")
                elif isinstance(v, list):
                    parts.append(f"{k}=[{len(v)} 项]")
            if parts:
                return self._clip("\n".join(str(p) for p in parts))
        return "完成"

    def _clip(self, text: str) -> str:
        """Hard cap for one {tool_result} expansion (see _TOOL_RESULT_LIMIT).
        Preserves newlines — this renders as the model's speech, multi-line
        is the readable form for OCR/vision text."""
        if len(text) <= self._TOOL_RESULT_LIMIT:
            return text
        return text[: self._TOOL_RESULT_LIMIT] + "\n…（截断，完整内容见工具卡片）"

    @staticmethod
    def _snippet(text, limit: int = 200) -> str:
        return " ".join(str(text).split())[:limit]

    def _placeholders(self, content: str, msgs, turn_text: str) -> str:
        # plain replace — no str.format, so scripted braces can't evaluate
        content = content.replace("{tool_result}", self._tool_digest(self._last_tool_text(msgs)))
        content = content.replace("{user_message}", self._snippet(turn_text))
        content = self._tool_field_refs(content, msgs)
        return content

    _FIELD_REF_RE = re.compile(r"\{tool_result\.(\w+)\}")

    def _tool_field_refs(self, content: str, msgs) -> str:
        """{tool_result.field} — reference one field of the last tool result
        (parsed from its JSON). Chains a tool's output into the NEXT tool's
        arguments — e.g. send_image(image_path="{tool_result.path}") after
        image_render, whose output filename is tool-generated (timestamped)
        and unknowable at script-authoring time. Unresolvable refs are
        replaced with an empty string (the tool's own arg validation then
        names the problem)."""
        raw = self._last_tool_text(msgs)
        try:
            data = json.loads(raw) if raw else None
        except (json.JSONDecodeError, ValueError):
            data = None

        def _sub(m):
            if isinstance(data, dict) and m.group(1) in data:
                return str(data[m.group(1)])
            return ""

        return self._FIELD_REF_RE.sub(_sub, content)

    def _normalize_tool_calls(self, raw, msgs=None) -> list[dict]:
        if not raw:
            return []
        out = []
        for tc in raw:
            args = tc.get("arguments", "{}")
            if isinstance(args, dict):
                # {tool_result.field} refs resolve inside argument values too
                # (the send_image-after-image_render chaining case). Values
                # only — a text-level replace over serialized JSON would
                # unfold JSON escapes (Windows backslash paths break re-parse).
                if msgs is not None:
                    args = _resolve_refs_in(args, self._tool_field_refs, msgs)
                args = json.dumps(args, ensure_ascii=False)
            # pre-serialized strings pass verbatim — a script can emit truncated
            # JSON on purpose to exercise the dispatch self-heal path
            out.append({"id": f"call_mock_{next(self._id_seq):06d}",
                        "name": tc["name"], "arguments": args})
        return out

    # ------------------------------------------------------------------- shapes

    @staticmethod
    def _build_response(content, tcs, reasoning, usage):
        tool_calls = [tool_call_ns(tc) for tc in tcs] if tcs else None
        message = SimpleNamespace(content=content, tool_calls=tool_calls,
                                  reasoning_content=reasoning)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=usage)

    def _build_stream(self, content, tcs, reasoning, usage):
        chunks = []
        for piece in _split_text(reasoning or "", self._stream_chunks):
            chunks.append(_delta_chunk(reasoning=piece))
        if tcs:
            delta_tcs = [tool_call_delta_ns(tc, i) for i, tc in enumerate(tcs)]
            chunks.append(_delta_chunk(tool_calls=delta_tcs))
        for piece in _split_text(content or "", self._stream_chunks):
            chunks.append(_delta_chunk(content=piece))
        # trailing usage-only chunk (empty choices) — matches include_usage
        chunks.append(SimpleNamespace(choices=[], usage=usage))

        def _paced():
            # stream_delay_ms：相邻 delta 的停顿——没有它所有块瞬间到齐，
            # 桌面的渐进渲染与整段直出无从区分（ttft_delay_ms 只模拟首字延迟）。
            for i, ch in enumerate(chunks):
                if i and self._stream_delay_ms:
                    time.sleep(self._stream_delay_ms / 1000.0)
                yield ch
        return _paced()
