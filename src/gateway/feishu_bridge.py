"""Feishu bridge — one bot process, hub-and-spoke endpoint.

Same shape as the wecom bridge: platform side is the existing
FeishuAdapter, hub side is the Bridge base. Outbound rendering rides
TurnFeed's edit transport (feishu adapters expose send + edit_message).
"""
import logging

from gateway.bridge import Bridge

logger = logging.getLogger(__name__)


class FeishuBridge(Bridge):
    name = "feishu"

    def __init__(self, adapter, serve_url, token=None):
        super().__init__(adapter, serve_url, token)
        self._feeds = {}       # chat_id → TurnFeed (the active turn's renderer)

    async def _on_serve_event(self, ev: dict) -> None:
        if ev.get("replay"):
            # Settled-turn replay is history — rendering it would re-settle
            # feeds and double-deliver old replies (same rule as wecom).
            return
        etype = ev.get("type")
        chat_id = self._chat_for_event(ev)
        if not chat_id:
            return
        if etype == "turn_start":
            from gateway.turn_feed import TurnFeed
            # Replace NOT overwrite (same rationale as wecom): settle the
            # superseded feed or its complete settles the NEW one and its
            # task leaks.
            old = self._feeds.pop(chat_id, None)
            if old is not None:
                try:
                    await old.settle_complete()
                except Exception:
                    logger.warning("feishu: superseded feed settle failed",
                                   exc_info=True)
            feed = TurnFeed(self._adapter, chat_id)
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
            # The feed's own settle carries the final reply (edit transport:
            # the last edit IS the final content) — no bridge-side resend.
            feed = self._feeds.pop(chat_id, None)
            if feed is not None:
                await feed.settle_complete()
                await feed.wait_done()
                return
            await super()._on_serve_event(ev)
        elif etype == "session_reset":
            origin = str(ev.get("origin") or "")
            if origin and origin != self._adapter.name:
                await self._adapter.send(chat_id, "⟲ 上下文已重置")
        elif etype == "error":
            self._feeds.pop(chat_id, None)
            await super()._on_serve_event(ev)
        elif etype == "approval_resolved":
            # Text/card verdicts need a visible ack on feishu too (the
            # wecom bridge does this; without it a y-reply shows nothing
            # until the turn's own reply arrives).
            await self._adapter.send(
                chat_id, f"✅ 审批已有结果：{ev.get('reason') or ''}")
        elif etype == "clarify_resolved":
            await self._adapter.send(chat_id, "✅ 已收到你的回答")
        else:
            await super()._on_serve_event(ev)


def main() -> None:
    from gateway.bridge import run_bridge
    run_bridge(FeishuBridge, "feishu")


if __name__ == "__main__":
    main()
