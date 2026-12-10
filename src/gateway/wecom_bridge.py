"""WeCom bridge — one bot process, hub-and-spoke endpoint.

The platform side is the existing WeComAdapter (WSS + aibot_subscribe,
protocol details in platforms/wecom.py). The hub side is the Bridge base's
serve WS client. This subclass renders serve's turn events through a
TurnFeed (two streamed WeCom messages per turn: process + reply; 4000-char
degradation, no code-block rendering — the gateway contract from CLAUDE.md),
and wecom cards for approval/clarify stay on the adapter's card protocol.
"""
import logging
import time

from gateway.bridge import Bridge

logger = logging.getLogger(__name__)


class WecomBridge(Bridge):
    name = "wecom"

    def __init__(self, adapter, serve_url, token=None):
        super().__init__(adapter, serve_url, token)
        self._feeds = {}       # chat_id → TurnFeed (the active turn's renderer)
        self._reply_ids = {}   # chat_id → reply_req_id for the active turn
                               # (the CURRENT trigger message's req_id — the
                               # old bot keyed by msg_id; one req_id serves one
                               # reply, reusing a stale one is WeCom 40008)
        self._last_msg = {}    # chat_id → the trigger message's msg_id
        # (chat_id, group, reason) → last notify ts — 组裁决一次结算 N 个成员，
        # N 条同文 resolved 事件只提示一次（成员单独裁决相隔远，各提示）。
        self._resolved_seen: dict = {}

    async def _on_serve_event(self, ev: dict) -> None:
        # Settled-turn replay (serve marks events after the last complete) is
        # history — rendering it would re-run feed settles and double-deliver
        # old replies. An ACTIVE turn's events (no replay flag) render live
        # even when they arrive inside a replay batch.
        if ev.get("replay"):
            return
        etype = ev.get("type")
        chat_id = self._chat_for_event(ev)
        if not chat_id:
            return
        if etype == "turn_start":
            # A turn started on the hub: one TurnFeed renders it as TWO
            # streamed messages (process, then reply). The reply context is
            # the TRIGGER message's req_id — one req_id serves one reply
            # (stale reuse is WeCom 40008), resolved by the msg_id that
            # started this turn from the adapter's own table.
            from gateway.turn_feed import TurnFeed
            reply = self._reply_ids.get(chat_id)
            msg_id = self._last_msg.get(chat_id)
            if msg_id and hasattr(self._adapter, "_reply_req_ids"):
                by_msg = self._adapter._reply_req_ids.get(msg_id)
                if by_msg:
                    reply = by_msg
            # Cross-endpoint echo: a turn started by ANOTHER endpoint (CLI/
            # desktop) — render the triggering user message in this chat so
            # both sides see the same conversation. Own turns skip (the
            # user's inbound message is already in the chat physically).
            origin = str(ev.get("origin") or "")
            text = str(ev.get("text") or "").strip()
            if origin and origin != self._adapter.name and text:
                await self._send(chat_id, f"👤 {text}")
            # 流式原地更新（stream 消息）必须带新鲜回复上下文（40008）：
            # 跨端 turn 没有——静默累积、定稿一次发（live=False），否则每帧
            # 降级一条纯文本，一条回复刷成 N 条气泡。飞书类 edit 传输不受此限。
            live = (origin == self._adapter.name
                    or hasattr(self._adapter, "edit_message"))
            # Replace NOT overwrite: a same-chat turn_start under a live
            # feed (e.g. /bind re-pointed the chat mid-turn) must settle
            # the old feed first — a bare assignment leaks its task and its
            # complete would settle the NEW feed instead (wrong timeline,
            # process frames keep streaming to a dead stream_id).
            old = self._feeds.pop(chat_id, None)
            if old is not None:
                try:
                    await old.settle_complete()
                except Exception:
                    logger.warning("bridge %s: superseded feed settle failed",
                                   self.name, exc_info=True)
            feed = TurnFeed(self._adapter, chat_id, reply, live=live)
            self._feeds[chat_id] = feed
            feed.start()
        elif etype == "thought_delta":
            feed = self._feeds.get(chat_id)
            if feed is not None:
                feed.on_thought(ev.get("text") or "")
        elif etype == "text_delta":
            feed = self._feeds.get(chat_id)
            if feed is not None:
                feed.on_text(ev.get("text") or "")
        elif etype == "tool_call":
            feed = self._feeds.get(chat_id)
            if feed is not None:
                feed.on_tool_start(
                    str(ev.get("name") or ""), str(ev.get("args") or ""),
                    by=ev.get("by"), tool_goal=ev.get("tool_goal"))
        elif etype == "tool_result":
            feed = self._feeds.get(chat_id)
            if feed is not None:
                feed.on_tool_result(
                    str(ev.get("name") or ""), str(ev.get("result") or ""),
                    float(ev.get("elapsed") or 0),
                    by=ev.get("by"), tool_goal=ev.get("tool_goal"))
        elif etype == "complete":
            # The feed's own settle carries the final streamed reply — the
            # bridge never double-sends text for a fed turn.
            feed = self._feeds.pop(chat_id, None)
            if feed is not None:
                await feed.settle_complete()
                await feed.wait_done()
                return
            await super()._on_serve_event(ev)
        elif etype == "session_reset":
            # Cross-endpoint reset (desktop button / CLI): show the divider
            # in this chat. Own /reset's confirmation is already sent.
            origin = str(ev.get("origin") or "")
            if origin and origin != self._adapter.name:
                await self._send(chat_id, "⟲ 上下文已重置")
        elif etype == "error":
            # Settle the feed like complete does — a bare pop leaks the live
            # flush loop (it re-sends process frames forever until restart).
            feed = self._feeds.pop(chat_id, None)
            if feed is not None:
                try:
                    await feed.settle_complete()
                except Exception:
                    logger.warning("wecom: error-settle failed", exc_info=True)
            await super()._on_serve_event(ev)
        elif etype == "approval_request":
            await self._push_approval_card(chat_id, ev)
        elif etype == "approval_resolved":
            # 组裁决 → N 条同文 resolved 事件：按 (chat, group, reason) 的
            # 2 秒窗折叠成一条提示。
            g = ev.get("group")
            if g:
                key = (chat_id, str(g), str(ev.get("reason") or ""))
                now = time.monotonic()
                last = self._resolved_seen.get(key)
                self._resolved_seen = {k: t for k, t in self._resolved_seen.items()
                                       if now - t < 2}
                if last is not None and now - last < 2:
                    return
                self._resolved_seen[key] = now
            await self._send(chat_id, f"✅ 审批已有结果：{ev.get('reason') or ''}")
        elif etype == "clarify_request":
            await self._push_clarify_card(chat_id, ev)
        else:
            await super()._on_serve_event(ev)

    async def _deliver_card(self, ev: dict) -> bool:
        """Cron approval cards (deliver_card frames) ride the same summary
        registration as the event path, so the click's 5s window flips the
        card face in place."""
        spec = ev.get("card") or {}
        if spec.get("kind") == "approval":
            task_id = str(spec.get("task_id") or "")
            self._approval_card_summaries[task_id] = str(spec.get("summary") or "")
            ok = await super()._deliver_card(ev)
            if not ok:
                self._approval_card_summaries.pop(task_id, None)
            return ok
        return await super()._deliver_card(ev)

    async def _push_approval_card(self, chat_id: str, ev: dict) -> None:
        """The hub's approval_request as a WeCom button card. Clicks come
        back through _on_card_event → approve frame → hub resolves the
        active turn (serve or cron, same registry); the card face flips in
        place via the click's 5s update window."""
        from core.support.approvals import encode_task_id
        from gateway.platforms.wecom import build_approval_card
        summary = f"[{ev.get('name') or ''}] {ev.get('summary') or ''}"
        members = ev.get("members") or []
        if len(members) > 1:
            lines = [f"  - {m.get('summary') or m.get('name') or '?'}"
                     for m in members]
            summary += f"\n共 {len(members)} 项待批（裁决作用于全部）：\n" + "\n".join(lines)
        task_id = encode_task_id("approval", str(ev.get("id")))
        self._approval_card_summaries[task_id] = summary
        card = build_approval_card(summary, task_id)
        ok = await self._adapter.send_card(chat_id, card)
        if not ok:
            self._approval_card_summaries.pop(task_id, None)
            # No card path = no confirm channel the user can reach in time —
            # fall back to text instructions (y/n/a rides steer resolution).
            await self._send(chat_id,
                             f"⚠️ 需要人工确认\n{summary}\n"
                             "回复 y 批准本次 / n 拒绝 / a 总是允许")

    async def _push_clarify_card(self, chat_id: str, ev: dict) -> None:
        """The hub's clarify_request as a WeCom vote card. Option ids o1/o2/
        … map back to the option TEXTS on submit (the hub's answer is the
        text the model reads, never the id)."""
        from core.support.approvals import encode_task_id
        from gateway.platforms.wecom import build_clarify_card
        qid = str(ev.get("id"))
        options = [str(o) for o in (ev.get("options") or [])]
        if not options:
            await self._send(chat_id,
                             f"{ev.get('question') or ''}\n（请直接回复文本）")
            return
        self._clarify_options[qid] = options
        card = build_clarify_card(str(ev.get("question") or ""), options,
                                  encode_task_id("clarify", qid))
        ok = await self._adapter.send_card(chat_id, card)
        if not ok:
            lines = [str(ev.get("question") or "")]
            lines += [f"{i+1}. {o}" for i, o in enumerate(options)]
            lines.append("（回复编号或原文）")
            await self._send(chat_id, "\n".join(lines))

    async def _send(self, chat_id: str, text: str) -> None:
        try:
            await self._adapter.send(chat_id, text)
        except Exception:
            logger.exception("bridge %s: text send failed", self.name)

    async def _on_platform_message(self, event) -> None:
        # The inbound payload's headers.req_id is the stream-reply context
        # (a stream send WITHOUT it is WeCom errcode 40008 — wiki 0016).
        # Same extraction the adapter's own queue path uses.
        raw = getattr(event, "raw", None) or {}
        logger.info("bridge %s: inbound chat=%r msg_id=%r raw_keys=%s",
                    self.name, event.chat_id, getattr(event, "msg_id", None),
                    sorted(raw.keys()) if isinstance(raw, dict) else type(raw).__name__)
        headers = raw.get("headers") if isinstance(raw, dict) else None
        req_id = str(headers.get("req_id") or "") if isinstance(headers, dict) else ""
        if req_id:
            self._reply_ids[str(event.chat_id)] = req_id
            self._last_msg[str(event.chat_id)] = str(event.msg_id or "")
        else:
            self._reply_ids.pop(str(event.chat_id), None)
            logger.warning("bridge %s: no reply req_id in inbound payload "
                           "(chat=%s, raw keys=%s)",
                           self.name, event.chat_id,
                           sorted((raw or {}).keys()) if isinstance(raw, dict) else type(raw).__name__)
        # Bounded: one entry per chat, but chats themselves are unbounded —
        # trim the oldest half past a cap (the same eviction the old adapter
        # had; reply ids are only meaningful for a turn's span anyway).
        if len(self._reply_ids) > 200:
            keep = list(self._reply_ids.items())[-100:]
            self._reply_ids = dict(keep)
        await super()._on_platform_message(event)


def main() -> None:
    from gateway.bridge import run_bridge
    run_bridge(WecomBridge, "wecom")


if __name__ == "__main__":
    main()
