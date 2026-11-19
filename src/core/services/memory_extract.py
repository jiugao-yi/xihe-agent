"""Memory extraction — distill durable facts from recent conversation turns.

Background flow (daemon thread, failures never block the turn): the agent's
semantic layer only — user inputs and assistant final replies, taken as a
recent WINDOW (the last ~8k chars of turns), never the current turn alone.
A preference stated two turns ago must still be seen by the extractor at
trigger time. Tool calls (names, args, results) never enter the extraction
channel: they are execution traces, and results can carry file contents /
business data, which would widen the exposure surface of memories.json
(injected into every system prompt).

Turn count and window both derive from the persisted session history, so
interval triggering survives process restarts and works identically for
CLI (long-lived agent) and gateway/serve (fresh agent per message).
Explicit user requests ("记住 X") and the interval trigger share this one
pipeline; only the trigger differs.
"""

import json
import logging
import threading
from typing import Any

from core.services import memory_store
from core.session import INTERNAL_USER_PREFIX

logger = logging.getLogger(__name__)

_EXTRACTION_PROMPT = """你是一个记忆提炼助手。你的任务是从最近几轮对话中提取值得长期记住的信息。

输入信息（最近对话的语义层：用户输入与助手最终回复）：
{transcript}

已存在的记忆 key：{existing_keys}

提取规则：
1. 只提取用户偏好、习惯、约定、工具怪癖、环境事实
2. 不提取：任务进度、临时状态、本次查询本身（那些走会话历史查询）
3. 每条记忆用简洁的 key（中文）标识，value 不超过 200 字
4. category 仅限：preference（偏好）/ habit（习惯）/ convention（约定）/ tool_quirk（工具怪癖）/ environment_fact（环境事实）
5. 路径/目录不是约定：对话里出现的工作目录、输出目录、文件路径只反映当次任务在哪干活，
   不得提取为全局记忆——除非用户明确把它说成偏好（例如"以后所有文档都放 X"、"默认存到 X"）。
   助手自选的落盘路径、用户未纠正都不构成约定。

输出格式（JSON 数组）：
[{{"key": "记忆标题", "value": "记忆内容", "category": "category名", "confidence": 0.95, "reason": "为什么值得记住"}}]

注意：
- 只输出 JSON 数组，不要其他文字
- 如果没有值得提炼的内容，输出空数组 []
- 置信度 ≥ 0.8 才值得存入；< 0.8 的请丢弃
- key 不要与已存在的 key 重复（已存在：{existing_keys}）
"""

_MAX_WINDOW_CHARS = 32_000  # ~8k tokens of semantic transcript, tail window
_CONFIDENCE_FLOOR = 0.8

EXPLICIT_KEYWORDS = ("记住", "记下来", "收录", "存到记忆", "写入记忆")


def _is_semantic_user_text(content: str) -> bool:
    c = (content or "").strip()
    return bool(c) and not c.startswith(INTERNAL_USER_PREFIX)


def semantic_turns(messages: list[dict],
                   max_chars: int = _MAX_WINDOW_CHARS) -> list[tuple[str, str]]:
    """Pair the semantic layer of a message list into (user, assistant) turns,
    tail-windowed to ``max_chars`` (oldest pairs dropped first).

    Skips tool rows (execution traces), internal nudges, and empty texts.
    Consecutive user texts (mid-turn steers) join into one user side.
    Works on the model's view — a compaction summary row participates as
    user-side semantics.
    """
    turns: list[tuple[str, str]] = []
    pending_users: list[str] = []

    for m in messages:
        role = m.get("role")
        content = (m.get("content") or "").strip()
        if not content:
            continue
        if role == "user":
            if _is_semantic_user_text(content):
                pending_users.append(content)
        elif role == "assistant":
            # assistant text may open the window (post-compaction head) —
            # user side then stays empty
            turns.append(("\n".join(pending_users), content))
            pending_users = []

    # tail window
    out: list[tuple[str, str]] = []
    used = 0
    for user_side, assistant_side in reversed(turns):
        cost = len(user_side) + len(assistant_side)
        if used + cost > max_chars and out:
            break
        out.append((user_side, assistant_side))
        used += cost
    out.reverse()
    return out


def extract_and_persist(turns: list[tuple[str, str]], aux: Any) -> None:
    """Extract durable facts from a semantic turn window and write them.

    Runs the LLM call + save in a background daemon thread; never raises.
    ``turns`` comes from semantic_turns() on the caller's (turn) thread.
    """
    if not turns:
        return

    def _bg():
        try:
            transcript = "\n\n".join(
                f"用户: {u}\n助手: {a}" for u, a in turns)
            existing_keys = list(memory_store.load_memories().keys())
            items = _extract_items(transcript, existing_keys, aux)
            if items:
                saved = _persist_items(items)
                logger.info("memory extraction turn done: %d item(s) saved", saved)
            else:
                logger.info("memory extraction turn done: nothing to save")
        except Exception:
            logger.exception("memory extraction background thread failed")

    threading.Thread(target=_bg, daemon=True).start()


def _extract_items(transcript: str, existing_keys: list[str],
                   aux: Any) -> list[dict]:
    """Call the LLM to extract memory items from a transcript; keep only items
    with confidence ≥ 0.8 and non-empty key/value. Never raises."""
    prompt = _EXTRACTION_PROMPT.format(
        transcript=transcript,
        existing_keys=", ".join(existing_keys) if existing_keys else "（无）",
    )

    try:
        response = aux.call_llm(
            task="memory_extraction",
            messages=[{"role": "user", "content": prompt}],
            max_tokens=2000,
            timeout=30,
            json_object=True,
        )
    except Exception as e:
        logger.warning("memory extraction LLM call failed: %s", e)
        return []

    if not response:
        logger.warning("memory extraction LLM returned no response")
        return []

    from core.agent.auxiliary_client import extract_content_or_reasoning
    content = extract_content_or_reasoning(response)

    try:
        items = json.loads(content)
    except json.JSONDecodeError:
        logger.warning("memory extraction JSON parse failed: %.200s", content)
        return []

    if not isinstance(items, list):
        logger.warning("memory extraction output not a list: %.200s", content)
        return []

    filtered = [
        item for item in items
        if isinstance(item, dict)
        and item.get("confidence", 0) >= _CONFIDENCE_FLOOR
        and item.get("key", "").strip()
        and item.get("value", "").strip()
    ]
    logger.info("memory extraction: %d raw item(s), %d passed filter",
                len(items), len(filtered))
    return filtered


def _persist_items(items: list[dict]) -> int:
    """Write items through the store's save transaction. Returns count saved.

    Confidence was filtered upstream; this layer enforces the injection scan
    and content sanity (the same gate the tool face applies to model saves).
    """
    saved = 0
    for item in items:
        key = item["key"].strip()
        value = item["value"].strip()
        if not key or not value or len(value) < 5:
            continue

        scan_error = memory_store.scan_memory_content(value)
        if scan_error:
            logger.warning("memory extraction blocked '%s': %s", key, scan_error)
            continue

        try:
            memory_store.upsert_key(key, value)
        except TimeoutError:
            logger.warning("memory extraction save skipped for '%s': lock contention", key)
            continue
        saved += 1
        logger.info(
            "memory extracted: key=%s category=%s confidence=%s reason=%s",
            key, item.get("category"), item.get("confidence"), item.get("reason"),
        )

    return saved
