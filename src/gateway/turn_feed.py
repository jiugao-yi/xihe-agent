"""TurnFeed — the bridge's two-stage turn renderer (WeCom + Feishu).

One turn = exactly TWO platform messages, each streamed (the transport
refreshes the same message: WeCom stream frames on one stream id with
finish=True settling; Feishu edits a first-sent message):

  Stage 1 (process): thinking gists + tool lines accumulate and refresh the
    "🧠 执行过程" message; settles the moment reply text starts.
  Stage 2 (reply): the reply text accumulates and refreshes the reply
    message; settles on turn complete.

State per stage is an independent accumulator — no cross-stage phase
machine, no already_sent bookkeeping (each stage KNOWS whether it has sent),
no finish-order races: events arrive, the stage owning them flushes on its
own cadence, and the settle points are explicit event boundaries
(first text delta / complete).
"""
import asyncio
import json
import logging
import re
import time
import uuid

logger = logging.getLogger(__name__)

# --- display helpers (lifted from the old consumer) -------------------------

_PROCESS_HEADER = "🧠 执行过程"
_REASONING_GIST = 80
_FEED_LINES = 10
_MAX_MESSAGE = 4000
_EDIT_INTERVAL = 0.5

_TOOL_EMOJI = (
    ("search", "🔍"), ("find", "🔍"), ("kbs", "🔍"),
    ("read", "📖"), ("view", "📖"),
    ("terminal", "⌨️"), ("execute", "⌨️"), ("sandbox", "⌨️"),
    ("browser", "🌐"), ("navigate", "🌐"),
    ("write", "✏️"), ("edit", "✏️"), ("save", "✏️"),
    ("agent", "🤝"), ("delegate", "🤝"),
)


def _tool_emoji(name: str) -> str:
    n = name.lower()
    for key, emoji in _TOOL_EMOJI:
        if key in n:
            return emoji
    return "🔧"


def _gist(text: str, limit: int = _REASONING_GIST) -> str:
    for line in text.splitlines():
        s = line.strip()
        if s:
            return s[:limit] + ("…" if len(s) > limit else "")
    return ""


def _arg_gist(args_summary: str) -> str:
    m = re.search(r':\s*"([^"\\]{2,40})"', args_summary or "")
    if m:
        return m.group(1)
    m = re.search(r'"([^"\\]{2,40})"', args_summary or "")
    return m.group(1) if m else (args_summary or "")[:40]


def _result_gist(result: str) -> str:
    """工具结果摘要。工具结果是 JSON 串：error 字段 → ❌ + 错误摘录（工具
    失败显示 ✅ + 整块 JSON 是观测到的最差渲染）；其余取首行。"""
    text = (result or "").strip()
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        data = None
    if isinstance(data, dict):
        err = data.get("error")
        if err:
            s = " ".join(str(err).split())
            return "❌ " + s[:60] + ("…" if len(s) > 60 else "")
    for line in text.splitlines():
        s = line.strip()
        if s:
            return "✅ " + s[:57] + ("…" if len(s) > 57 else "")
    return ""


# --- the feed ----------------------------------------------------------------

class TurnFeed:
    """One turn's two-stage WeCom stream. The bridge feeds it serve events
    (sync intake); this owns the async flush loop and the two settle
    boundaries (first text delta settles stage 1, complete settles stage 2)."""

    def __init__(self, adapter, chat_id: str, reply_req_id=None, live: bool = True):
        self._adapter = adapter
        self.chat_id = chat_id
        self.reply = reply_req_id
        # live=False（跨端 turn 且平台流式原地更新不可用，如企微的 stream
        # 必须带新鲜回复上下文）：不做逐帧刷新——每帧 40008 降级一条纯文本，
        # 一条回复刷成 N 条气泡。静默累积，定稿时一次性发过程+回复两条。
        self._live = live
        # Transport: stream frames (wecom) when the adapter speaks
        # send_stream; message edits (feishu) via send + edit_message.
        self._use_stream = hasattr(adapter, "send_stream")
        self._edit_ids: dict = {}    # stage → sent message_id (edit transport)
        # stage 1 (process)
        self._proc_lines: list = []
        self._pending_gist = ""
        self._proc_sent = False
        self._proc_settled = False
        self._proc_stream = f"s-{uuid.uuid4().hex[:8]}"
        # stage 2 (reply)
        self._reply_text = ""
        self._last_body = ""
        self._reply_stream = f"s-{uuid.uuid4().hex[:8]}"
        # loop
        self._last_flush = time.monotonic()
        self._done = asyncio.Event()
        self._task = None

    # ---- event intake (sync, called by the bridge) -------------------------

    def on_thought(self, text: str) -> None:
        if text:
            self._pending_gist += text

    def on_tool_start(self, name: str, args: str, by=None, tool_goal=None) -> None:
        self._flush_gist()
        tag = f"[{by}] " if by else ""
        gist = f"{name}({_arg_gist(args)})"
        if tool_goal:
            gist += f" · {tool_goal}"
        self._proc_lines.append(f"{tag}{_tool_emoji(name)} {gist}")

    def on_tool_result(self, name: str, result: str, elapsed: float,
                       by=None, tool_goal=None) -> None:
        self._flush_gist()
        self._proc_lines.append(_result_gist(result))  # 摘要自带 ✅/❌

    def on_text(self, text: str) -> None:
        self._reply_text += text

    def start(self) -> None:
        if self._live:
            self._task = asyncio.ensure_future(self._run())

    async def settle_complete(self) -> None:
        """Turn done — stop the flush loop IMMEDIATELY (a cadence tick during
        the wait would emit another preview frame: preview+settle on the same
        stream = two bubbles when WeCom's merge window misses) and send the
        final frame inline, synchronously ordered."""
        self._done.set()
        if self._task:
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout=1.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
        if not self._live:
            # 静默模式：过程先落一条，回复随后一条——定稿序与流式一致
            await self._settle_stage1()
        if self._reply_text:
            await self._send(self._reply_text, self._reply_stream, finish=True)
        if not self._proc_settled:
            await self._settle_stage1()

    async def wait_done(self, timeout: float = 10.0) -> None:
        try:
            await asyncio.wait_for(self._done.wait(), timeout)
            if self._task:
                await asyncio.shield(self._task)
        except asyncio.TimeoutError:
            logger.warning("turn feed settle timeout (chat=%s)", self.chat_id)

    # ---- internals ------------------------------------------------------------

    def _flush_gist(self) -> None:
        if self._pending_gist.strip():
            self._proc_lines.append(f"💭 {_gist(self._pending_gist)}")
        self._pending_gist = ""

    def _proc_body(self) -> str:
        return "\n".join([_PROCESS_HEADER, *self._proc_lines[-_FEED_LINES:]])

    async def _send(self, content: str, stream_id: str, finish: bool) -> None:
        content = content.strip()
        if not content:
            return
        try:
            if not self._live:
                await self._adapter.send(self.chat_id, content[:_MAX_MESSAGE])
                return
            if self._use_stream:
                await self._adapter.send_stream(
                    chat_id=self.chat_id, content=content[:_MAX_MESSAGE],
                    stream_id=stream_id, finish=finish,
                    reply_req_id=self.reply)
            else:
                # Edit transport: first frame sends (captures the message id),
                # every later frame edits that message. "finish" is nothing
                # to send — the last edit already carries the final content.
                mid = self._edit_ids.get(stream_id)
                if mid is None:
                    result = await self._adapter.send(
                        self.chat_id, content[:_MAX_MESSAGE],
                        reply_to_msg_id=self.reply)
                    if result is not None and getattr(result, "message_id", ""):
                        self._edit_ids[stream_id] = result.message_id
                else:
                    await self._adapter.edit_message(
                        self.chat_id, mid, content[:_MAX_MESSAGE])
        except Exception:
            logger.warning("feed send failed (chat=%s finish=%s)",
                           self.chat_id, finish, exc_info=True)

    async def _settle_stage1(self) -> None:
        """The explicit stage-1 boundary (first reply text): settle the
        process message with finish=True."""
        self._flush_gist()
        if self._proc_lines and not self._proc_settled:
            self._proc_settled = True
            # never flushed live → one settling frame carries everything
            await self._send(self._proc_body(), self._proc_stream, finish=True)
            self._proc_sent = True

    async def _run(self) -> None:
        try:
            while not self._done.is_set():
                await asyncio.sleep(0.2)
                if time.monotonic() - self._last_flush < _EDIT_INTERVAL:
                    continue
                self._last_flush = time.monotonic()
                if self._reply_text:
                    # stage 1 settle fires once, right at the boundary
                    if not self._proc_settled:
                        await self._settle_stage1()
                    if self._reply_text != self._last_body:
                        await self._send(self._reply_text, self._reply_stream,
                                         finish=False)
                        self._last_body = self._reply_text
                elif self._proc_lines:
                    await self._send(self._proc_body(), self._proc_stream,
                                     finish=False)
                    self._proc_sent = True
            # (settle now happens synchronously in settle_complete — the loop
            #  is stopped before it, so no cadence tick races the final frame)
        except asyncio.CancelledError:
            pass
