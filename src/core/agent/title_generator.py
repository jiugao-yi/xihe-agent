"""Auto-generate short session titles from the user's first message.

Generated *before* the model replies so a title lands on the session even if
that first turn is interrupted, errors out, or hits the iteration cap. Runs on
a daemon thread so it never adds latency to the user-facing reply.
"""

import logging
import re
import threading
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# Upfront path: only the user's opening message is available yet.
_TITLE_PROMPT_UPFRONT = (
    "Generate a short, descriptive title for a conversation that "
    "starts with the following user message. The title should capture the main "
    "topic or intent, not a fragment of it. "
    "Use the same language as the message: if the message is Chinese, the title "
    "must be 4-12 Chinese characters; if English, 3-7 words. "
    "Never output a single character/word, a number, or a quoted fragment of the "
    "message. "
    "Return ONLY the title text, nothing else. No quotes, no punctuation at the "
    "end, no prefixes."
)

# Exchange path (kept for callers that also have the assistant reply): a
# slightly better title is possible once the first response is in.
_TITLE_PROMPT_EXCHANGE = (
    "Generate a short, descriptive title for a conversation that "
    "starts with the following exchange. The title should capture the main "
    "topic or intent, not a fragment of it. "
    "Use the same language as the message: if the message is Chinese, the title "
    "must be 4-12 Chinese characters; if English, 3-7 words. "
    "Never output a single character/word, a number, or a quoted fragment of the "
    "message. "
    "Return ONLY the title text, nothing else. No quotes, no punctuation at the "
    "end, no prefixes."
)


def _truncate_at_sentence(text: str, limit: int) -> str:
    """Cut at a sentence boundary instead of mid-sentence when over the limit."""
    if len(text) <= limit:
        return text
    snippet = text[:limit]
    # Prefer the last sentence-ending punctuation or newline within the snippet.
    cut = max(snippet.rfind(p) for p in ("。", "！", "？", "！", "？", "\n", ".", "!", "?"))
    if cut < limit // 2:
        # No usable boundary in the back half — cut at the last space/word gap.
        cut = max(snippet.rfind(" "), snippet.rfind("，"), snippet.rfind(","))
    return snippet[:cut].rstrip() if cut >= limit // 2 else snippet.rstrip()


def _is_degenerate_title(title: str) -> bool:
    """Reject model outputs like '十', 'Xi', 'In', '今日' — reasoning-model
    fragments (CoT ate the budget, content got a 1-2 char remnant). The old
    `< 2 chars` gate let exactly-2-char fragments through; the prompt asks
    for 4-12 CJK chars / 3-7 words, so anything shorter than that floor is
    degenerate regardless of what the model meant."""
    t = title.strip()
    if len(t) < 2:
        return True
    stripped = re.sub(r"[\W\d_]+", "", t, flags=re.UNICODE)
    if not stripped:
        return True
    cjk = sum(1 for c in stripped if "一" <= c <= "鿿")
    latin = sum(1 for c in stripped if c.isascii() and c.isalpha())
    # Floor of the title prompt: 4+ CJK chars OR 4+ latin letters total —
    # anything under is a fragment ("Xi", "今日", "查API"), never a title.
    return cjk < 4 and latin < 4


def generate_title(user_message: str, assistant_response: str = "",
                   aux: Optional[Any] = None,
                   timeout: Optional[float] = None) -> Optional[str]:
    """Generate a session title.

    With only ``user_message`` (the default — assistant_response empty) the
    title is derived from the opening message alone (upfront path). With both,
    it is derived from the first exchange (exchange path). Returns the title
    string or None on failure.
    """
    if aux is None:
        return None
    user_snippet = _truncate_at_sentence(user_message, 500) if user_message else ""
    assistant_snippet = assistant_response[:500] if assistant_response else ""
    if assistant_snippet:
        prompt = _TITLE_PROMPT_EXCHANGE
        body = f"User: {user_snippet}\n\nAssistant: {assistant_snippet}"
    else:
        prompt = _TITLE_PROMPT_UPFRONT
        body = user_snippet

    messages = [
        {"role": "system", "content": prompt},
        {"role": "user", "content": body},
    ]

    try:
        # Reasoning models (title falls back to the main model when no
        # auxiliary.title.model is configured) spend most of the budget on CoT
        # before the short title lands in content. 48 left content empty → raw-msg
        # fallback; needs headroom + a longer timeout than the 10s default.
        response = aux.call_llm(
            task="title",
            messages=messages,
            max_tokens=512,
            temperature=0.3,
            timeout=timeout or 30,
        )
        if not response:
            return None
        # Content only, never reasoning_content — a reasoning model can leave
        # content empty and put its "title" in the reasoning scratchpad, which
        # would pollute the title with "1. **分析请求：** ..." draft text.
        msg = response.choices[0].message
        title = (getattr(msg, "content", None) or "").strip()
        if not title:
            return None
        title = title.strip('"\'')
        if title.lower().startswith("title:"):
            title = title[6:].strip()
        if _is_degenerate_title(title):
            logger.info("Discarding degenerate generated title: %r", title)
            return None
        if len(title) > 80:
            title = title[:77] + "..."
        return title if title else None
    except Exception as e:
        logger.debug("Title generation failed: %s", e)
        return None


def maybe_auto_title(session_id: str, user_message: str,
                     aux: Any,
                     conversation_history: Optional[list] = None,
                     on_done: Optional[Callable[[str, str, bool], None]] = None) -> None:
    """Fire-and-forget title generation on the session's first user message.

    Gate: this is the session's first user message (the loaded history contains
    no user turn yet) and no title is set yet.

    Two title_updated pushes fire in sequence (both best-effort, background
    thread):
    1. **provisional** — the opening line, immediately (~1s): the sidebar
       shows something meaningful while the aux LLM runs (the aux call is
       non-streamed and often lands AFTER the main response finished
       streaming — the user-visible gap this closes).
    2. **refined** — the LLM-generated title, when it lands and improves on
       the provisional one.

    ``on_done(session_id, title, provisional)`` — serve wires it to
    title_updated events; clients replace only provisional/untitled titles.
    """
    if not session_id or not user_message:
        return
    # First user message ⇔ history (before this turn) has no user turn yet.
    prior_user_count = sum(
        1 for m in (conversation_history or []) if m.get("role") == "user"
    )
    if prior_user_count > 0:
        return

    thread = threading.Thread(
        target=_auto_title_thread,
        args=(session_id, user_message, aux, on_done),
        daemon=True,
        name="auto-title",
    )
    thread.start()


def _auto_title_thread(session_id: str,
                       user_message: str, aux: Any,
                       on_done: Optional[Callable[[str, str, bool], None]]) -> None:
    """Background thread: provisional title immediately, refined title when
    the aux LLM returns."""
    try:
        from core.session import session_store
        existing = session_store.get_session_title(session_id)
        if existing:
            return
    except Exception:
        return

    def _emit(title: str, provisional: bool) -> None:
        if on_done:
            try:
                on_done(session_id, title, provisional)
            except Exception:
                logger.debug("auto-title on_done failed", exc_info=True)

    # 1. Provisional: the opening line, immediately — no LLM round-trip.
    temp = (user_message or "").strip().split("\n", 1)[0].strip()
    temp = _truncate_at_sentence(temp, 30) if temp else ""
    if _is_degenerate_title(temp or ""):
        temp = ""
    if temp:
        try:
            session_store.set_session_title(session_id, temp)
            logger.debug("Provisional session title: %s", temp)
            _emit(temp, True)
        except Exception as e:
            logger.debug("Failed to set provisional title: %s", e)
            temp = ""

    # 2. Refined: the aux LLM's title, when it lands. Equal to the
    # provisional → no second content push, but STILL emit (provisional
    # false) so clients clear their titleProvisional flag — a stuck flag
    # would let some future title event clobber the settled title.
    title = generate_title(user_message, "", aux)
    if not title:
        return
    if title == temp:
        _emit(temp, False)
        return

    try:
        session_store.set_session_title(session_id, title)
        logger.debug("Auto-generated session title: %s", title)
        _emit(title, False)
    except Exception as e:
        logger.debug("Failed to set auto-generated title: %s", e)
