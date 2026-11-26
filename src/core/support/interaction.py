"""Mid-turn user interaction — the wait skeleton shared by business flows.

Approvals and clarify both block a tool thread on a human answer mid-turn.
Their business (verdict semantics, memory rules, answer shaping) lives in
their own layers — approvals.py / clarify_tool.py plus the per-flow glue in
XiheAgent. This module owns only the wait: one pending clarify slot plus
id-keyed coexisting approval asks (see MidturnHub), event + interrupt
polling + deadline, resolved by any inbound channel.
"""

import logging
import threading
import time
import uuid
from typing import Callable, Optional

logger = logging.getLogger(__name__)


class MidturnQuestion:
    """One pending question. ``status`` ends as one of:
    answered / timeout / interrupted / busy / no_callback / callback_error."""

    __slots__ = ("id", "kind", "payload", "answer", "status", "reason", "event")

    def __init__(self, kind: str, payload: dict) -> None:
        self.id = uuid.uuid4().hex
        self.kind = kind
        self.payload = payload
        self.answer: object | None = None
        self.status = "pending"
        self.reason = ""
        self.event = threading.Event()


class MidturnHub:
    """Per-agent hub for mid-turn questions. Two stores with different
    exclusivity: clarify keeps THE single slot (its inbound answer is bare
    text resolved without an id, so two pending clarifies could never be
    told apart); approvals are id-keyed cards and may COEXIST — parallel
    read groups and delegate children each park their own ask without
    racing for one slot (the loser used to be answered 'busy' and reported
    to the model as a user veto it never saw)."""

    def __init__(self, is_interrupted: Callable[[], bool]) -> None:
        self._is_interrupted = is_interrupted
        self._lock = threading.Lock()
        self._pending: Optional[MidturnQuestion] = None
        self._approvals: dict[str, MidturnQuestion] = {}

    @property
    def pending(self) -> Optional[dict]:
        """Shallow view for routing layers: {id, kind, **payload} or None.
        Prefers the clarify slot, else the oldest pending approval.
        Kind-specific routers use approval_view()/clarify_view() instead —
        this collapsed view hides whichever kind is not preferred."""
        with self._lock:
            q = self._pending
            if q is None and self._approvals:
                q = next(iter(self._approvals.values()))
            if q is None:
                return None
            return {"id": q.id, "kind": q.kind, **q.payload}

    def approval_view(self) -> Optional[dict]:
        """Oldest pending APPROVAL only — kind-exact view for approval
        routers (never masked by a co-parked clarify)."""
        with self._lock:
            if not self._approvals:
                return None
            q = next(iter(self._approvals.values()))
            return {"id": q.id, "kind": q.kind, **q.payload}

    def clarify_view(self) -> Optional[dict]:
        """The pending CLARIFY only — kind-exact view for clarify routers."""
        with self._lock:
            q = self._pending
            if q is None or q.kind != "clarify":
                return None
            return {"id": q.id, "kind": q.kind, **q.payload}

    def request(self, kind: str, payload: dict,
                on_request: Optional[Callable[[dict], None]],
                timeout: float) -> MidturnQuestion:
        """Block the calling tool thread until the question resolves.

        ``on_request`` delivers the ask to the user's channel ({**payload, id});
        None (headless cron / unwired mode) or a raise resolves immediately
        with no_callback / callback_error — the business layer decides what
        that means (approvals deny, clarify goes unanswered). Approvals
        coexist; a second clarify while one is pending is 'busy'.
        """
        q = MidturnQuestion(kind, payload)
        with self._lock:
            if kind != "approval" and self._pending is not None:
                q.status, q.reason = "busy", "已有另一个待处理问题"
                return q
            if kind == "approval":
                self._approvals[q.id] = q
            else:
                self._pending = q

        if on_request is None:
            q.status, q.reason = "no_callback", "无人值守环境（无用户通道）"
            self._release(q)
            return q
        try:
            on_request({**payload, "id": q.id})
        except Exception:
            logger.warning("midturn %s request callback failed", kind, exc_info=True)
            q.status, q.reason = "callback_error", "问题通知发送失败"
            self._release(q)
            return q
        except BaseException:
            # CancelledError 等 BaseException（loop 停机取消跨线程 future）：
            # 释放已插入的条目再上抛，否则它在 _approvals 里永驻为僵尸最老条目。
            self._release(q)
            raise

        deadline = time.monotonic() + timeout
        while True:
            if q.event.wait(timeout=0.3):
                q.status = "answered"
                break
            if self._is_interrupted():
                q.status, q.reason = "interrupted", "被停止指令打断"
                break
            if time.monotonic() >= deadline:
                q.status, q.reason = "timeout", "超时未回答"
                break
        # A resolve that raced this break (event set between the last poll and
        # the deadline check) still counts as answered — the verdict reached
        # the question even though the waiter already committed to timeout.
        if q.event.is_set():
            q.status = "answered"
        self._release(q)
        return q

    def resolve(self, question_id: Optional[str] = None,
                answer: Optional[object] = None) -> bool:
        """Deliver the user's answer (serve frame / gateway inbound / CLI
        input). An explicit id targets one question (approval cards carry
        theirs); None targets ONLY the pending clarify — an id-less answer
        must never land on an approval whose waiter expects a dict (use
        resolve_oldest_approval for that). Returns True when the answer
        reached a still-waiting question."""
        with self._lock:
            if question_id:
                q = None
                if self._pending is not None and self._pending.id == question_id:
                    q = self._pending
                elif question_id in self._approvals:
                    q = self._approvals[question_id]  # answered in place —
                    # the requesting thread's _release removes it
            else:
                q = self._pending
                # None-resolve (bare text) NEVER lands on an approval — its
                # waiter expects a dict verdict; use resolve_oldest_approval.
                if q is not None and q.kind != "clarify":
                    q = None
            if q is None or q.event.is_set():
                return False
            q.answer, q.reason = answer, ""
            q.event.set()
            return True

    def resolve_oldest_approval(self, answer: Optional[object]) -> bool:
        """Deliver a verdict to the OLDEST pending approval (id-less y/n/a
        from text channels). Returns False when none is waiting."""
        with self._lock:
            if not self._approvals:
                return False
            q = next(iter(self._approvals.values()))
            if q.event.is_set():
                return False
            q.answer, q.reason = answer, ""
            q.event.set()
            return True

    def _release(self, q: MidturnQuestion) -> None:
        with self._lock:
            if self._pending is q:
                self._pending = None
            self._approvals.pop(q.id, None)


# Clarify ask/route: the mechanism behind the clarify tool face.

_STOP_AND_ASK = (
    "Stop and ask the user this question in your reply. "
    "Do not proceed with other tools until they answer."
)


def ask_clarify(question: str = "", options: list = None, reason: str = "",
                multi_select: bool = False, parent_agent=None, **_kw) -> str:
    """Ask the user a clarification question and wait for the answer mid-turn
    (first-class interaction over the same MidturnHub skeleton approvals use).
    Falls back to the tell-the-model-to-ask path when no agent / no user
    channel is available (headless cron). Returns the tool-result JSON string.
    """
    from core.registry import tool_error, tool_result

    if not isinstance(question, str) or not question.strip():
        return tool_error("question must be a non-empty string")
    question = question.strip()

    options = options or []
    if not isinstance(options, list):
        return tool_error("options must be a list of strings")
    # The schema says strings; coerce anyway — model-provided args can drift.
    options = list(dict.fromkeys(
        str(o).strip() for o in options if str(o).strip()))[:10]

    if parent_agent is not None and hasattr(parent_agent, "request_clarification"):
        status, answer = parent_agent.request_clarification(
            question, options, multi_select=bool(multi_select))
        if status == "answered":
            logger.info("Clarification answered: %s", (answer or "")[:80])
            return tool_result({
                "action": "clarify", "status": "answered",
                "answer": answer,
                "instruction": "The user answered. Continue with their answer.",
            })
        logger.info("Clarification unanswered (%s)", status)
        if status == "busy":
            # A second clarify in one concurrent batch: the question never
            # reached the user — 'unanswered/stop-and-ask' would make the
            # model believe it was seen.
            return tool_result({
                "action": "clarify", "status": "not_delivered", "reason": answer,
                "question": question, "options": options,
                "instruction": "这次追问没有投递给用户(已有另一条澄清在等待回答)。"
                               "不要假设用户看到了它;等用户回复当前澄清后,"
                               "确有必要再追问。",
            })
        return tool_result({
            "action": "clarify", "status": "unanswered", "reason": answer,
            "question": question, "options": options,
            "instruction": _STOP_AND_ASK,
        })

    # Headless (no agent / no user channel): the model is the only reader —
    # without this it may treat the result as data and keep calling tools.
    result = {"action": "clarify", "question": question,
              "instruction": _STOP_AND_ASK}
    if options:
        result["options"] = options
    if reason and isinstance(reason, str):
        result["reason"] = reason.strip()
    return tool_result(result)


def try_resolve_clarify(agent, text: str) -> bool:
    """Route an inbound mid-turn message as the pending clarify answer
    (gateway steer path / CLI mid-turn input). Whole text is the answer —
    option clicks arrive as the option text, free typing as typed."""
    pending = getattr(agent, "pending_clarify", None)
    if not pending or not str(text).strip():
        return False
    return agent.resolve_clarification(None, str(text))
