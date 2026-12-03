"""Shared serve-protocol client — the ONE frame codec + connect/reconnect
loop every endpoint uses (desktop is the reference consumer via its TS SDK;
this is the Python side for the CLI client and the platform bridges).

Endpoint-specific rendering/staying on their own modules; only the wire
contract lives here, so frame schema can't drift between consumers.
"""
import asyncio
import json
import logging

import aiohttp

logger = logging.getLogger(__name__)

RECONNECT_BACKOFF = (1, 2, 5, 10, 30)
HEARTBEAT_INTERVAL = 15


def encode_frame(cmd: dict) -> str:
    return json.dumps(cmd, ensure_ascii=False)


def send_frame(session_key: str, text: str, **extra) -> dict:
    """The canonical `send` frame — one constructor for CLI and bridges.
    session_key-direct（conv 别名已在 key-direct 迁移中移除）."""
    frame = {"type": "send", "session_key": session_key, "text": text}
    frame.update({k: v for k, v in extra.items() if v is not None})
    return frame


def attach_frame(session_key: str, last_seq: int | None = None,
                 subscribe: list | None = None) -> dict:
    """Subscribe a stream link to a conversation's events（重连 re-attach 与
    /bind 订阅传播共用）。可选字段缺省时省略（None-suppression 与 send_frame
    一致）——字段集以 tests/protocol_snapshots.json 为权威样例。"""
    frame = {"type": "attach", "session_key": session_key}
    if last_seq is not None:
        frame["last_seq"] = last_seq
    if subscribe:
        frame["subscribe"] = subscribe
    return frame


def subscribe_frame(session_key: str) -> dict:
    """serve → bridge：为本会话 attach 你的流链接（绑定变更传播）。"""
    return {"type": "subscribe", "session_key": session_key}


def unsubscribe_frame(session_key: str) -> dict:
    """serve → bridge：摘除本会话的流订阅（绑定解除）。"""
    return {"type": "unsubscribe", "session_key": session_key}


def approve_frame(session_key: str, approval_id: str, approved: bool,
                  always: bool = False) -> dict:
    frame = {"type": "approve", "session_key": session_key,
             "id": approval_id, "approved": approved}
    if always:
        frame["always"] = True
    return frame


def clarify_frame(session_key: str, question_id: str, answer: str) -> dict:
    return {"type": "clarify", "session_key": session_key,
            "id": question_id, "answer": answer}


def steer_frame(session_key: str, text: str) -> dict:
    return {"type": "steer", "session_key": session_key, "text": text}


def interrupt_frame(session_key: str) -> dict:
    return {"type": "interrupt", "session_key": session_key}


def bridge_attach_frame(platform: str, bot: str,
                        supports_media: bool = True) -> dict:
    """桥的控制链接身份帧（声明式注册：桥自报投递能力）。"""
    return {"type": "bridge_attach", "platform": platform, "bot": bot,
            "supports_media": supports_media}


async def probe(serve_url: str, timeout: float = 1.0) -> bool:
    """Is a serve alive at this URL? Cheap HTTP probe."""
    try:
        async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=timeout)) as s:
            async with s.get(serve_url.rstrip("/") + "/health") as r:
                return r.status == 200
    except Exception:
        return False


def ws_url(serve_url: str, channel: str = "stream") -> str:
    """`channel`: "stream" (session event flow) or "control" (commands)."""
    return serve_url.rstrip("/").replace("http", "ws", 1) + "/" + channel


async def connect(serve_url: str, token: str | None = None,
                  heartbeat: int = HEARTBEAT_INTERVAL,
                  channel: str = "stream"):
    """One WS connection to a serve WS channel ("stream" or "control").
    Caller owns the receive loop (consumer-specific rendering); this only
    wires the transport."""
    session = aiohttp.ClientSession()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    # `heartbeat` is ws_connect's own param (ping frames), NOT a ClientTimeout
    # field — aiohttp rejects ClientTimeout(heartbeat=...) with TypeError.
    ws = await session.ws_connect(ws_url(serve_url, channel),
                                    headers=headers, heartbeat=heartbeat)
    return session, ws


async def reconnect_loop(serve_url: str, token: str | None,
                         on_events, identity_frame: dict | None = None,
                         channel: str = "control",
                         on_connected=None):
    """Connect → send identity → pump events → reconnect with backoff, until
    cancelled. ``on_events(ws, ev)`` is the consumer's per-event hook;
    ``on_connected(ws)`` fires after each (re)connect (post-identity — the
    consumer re-establishes subscriptions there).

    Kept reconnecting forever: a serve restart must not drop the endpoint's
    platform connection (bridges) or session (CLI)."""
    attempt = 0
    while True:
        session = None
        try:
            session, ws = await connect(serve_url, token,
                                           channel=channel)
            if identity_frame is not None:
                await ws.send_str(encode_frame(identity_frame))
            attempt = 0
            if on_connected is not None:
                try:
                    await on_connected(ws)
                except Exception:
                    logger.warning("on_connected hook failed", exc_info=True)
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        ev = json.loads(msg.data)
                    except json.JSONDecodeError:
                        continue
                    try:
                        await on_events(ws, ev)
                    except Exception:
                        # 单事件隔离：consumer 的渲染/翻译异常只丢这一条，
                        # 不升级成整链重连（重连是链接层的事，见 except 外层）
                        logger.exception("on_events failed for %s — event dropped, link kept",
                                         ev.get("type"))
                elif msg.type in (aiohttp.WSMsgType.CLOSED,
                                  aiohttp.WSMsgType.ERROR):
                    break
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("serve link dropped (%s); reconnecting", e)
        finally:
            if session is not None and not session.closed:
                await session.close()
        backoff = RECONNECT_BACKOFF[min(attempt, len(RECONNECT_BACKOFF) - 1)]
        attempt += 1
        await asyncio.sleep(backoff)
