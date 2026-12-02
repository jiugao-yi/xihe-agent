"""CLI client mode — the CLI as a serve WS endpoint.

`xihe chat` is a thin client: sends are WS ``send`` frames (ReplClient keeps
the dual-channel link alive across turns), slash commands forward to serve's
POST /command, conversation switching reuses the same conversations the
desktop sees. Rendering lives in cli.py — this module is transport only.
The wire contract comes from core.protocols.serve_client (shared with the
bridges — one codec).
"""
import asyncio
import json
import logging
import threading

from core.protocols.serve_client import encode_frame, probe, send_frame

logger = logging.getLogger(__name__)

DEFAULT_SERVE = "http://127.0.0.1:7788"

_TERMINALS = ("complete", "error")


async def _create_conv() -> str | None:
    """POST /convs — the server is the sole issuer of session_keys."""
    import aiohttp
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(DEFAULT_SERVE + "/convs", json={}) as r:
                if r.status != 201:
                    return None
                data = await r.json()
                return data.get("session_key")
    except Exception:
        return None


def create_conversation() -> str | None:
    try:
        return asyncio.run(_create_conv())
    except Exception:
        return None


async def _fetch_sessions() -> list:
    import aiohttp
    async with aiohttp.ClientSession() as s:
        async with s.get(DEFAULT_SERVE + "/sessions") as r:
            if r.status != 200:
                return []
            data = await r.json()
            return data.get("sessions") or []


def list_sessions() -> list:
    """GET /sessions — the serve-side conversation list (all endpoints).
    The /resume UI renders from this in client mode; [] on any failure
    (caller falls back to the embedded store read)."""
    try:
        return asyncio.run(_fetch_sessions())
    except Exception:
        return []


def serve_reachable(serve_url: str = DEFAULT_SERVE) -> bool:
    try:
        return asyncio.run(probe(serve_url))
    except Exception:
        return False


async def _fetch_health(serve_url: str):
    import aiohttp
    async with aiohttp.ClientSession() as s:
        async with s.get(serve_url.rstrip("/") + "/health") as r:
            if r.status != 200:
                return None
            return await r.json()


def health(serve_url: str = DEFAULT_SERVE):
    """GET /health → {version, model, capabilities}; None on any failure."""
    try:
        return asyncio.run(_fetch_health(serve_url))
    except Exception:
        return None


async def _post_command(serve_url: str, body: dict):
    import aiohttp
    # /compress runs an aux-LLM compression — far longer than a probe.
    timeout = aiohttp.ClientTimeout(total=120)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.post(serve_url.rstrip("/") + "/command", json=body) as r:
            if r.status != 200:
                logger.warning("/command returned HTTP %d", r.status)
                return None
            return await r.json()


def run_command(text: str, session_key: str,
                serve_url: str = DEFAULT_SERVE):
    """Forward one slash command to serve's executor. Returns
    {handled, reply, action} or None when serve is unreachable (the caller
    answers with a not-ready note — never a local fallback)."""
    try:
        return asyncio.run(_post_command(serve_url, {
            "command": text, "session_key": session_key, "origin": "cli"}))
    except Exception:
        logger.warning("POST /command failed", exc_info=True)
        return None


# ---- interactive REPL client (persistent dual-channel link) ----------------

class ReplClient:
    """The CLI REPL over serve — the same client mode one-shot uses, but the
    WS link persists across turns. Steer/interrupt/approval replies ride
    control frames; the event stream renders turn timelines.

    Single turn at a time (the REPL's own loop serializes turns). Not a
    thread pool: one asyncio loop owns both sockets for the REPL's
    lifetime."""

    def __init__(self, session_key: str, serve_url: str = DEFAULT_SERVE):
        self.session_key = session_key
        self.serve_url = serve_url
        self._loop = None
        self._stream_ws = None
        self._control_ws = None
        self._pending: "dict[str, dict]" = {}    # turn_id → settled terminal

    def connect(self) -> bool:
        """Open the dual channel. Returns False on failure (the caller
        falls back to embedded mode)."""
        try:
            self._loop = asyncio.new_event_loop()
            threading.Thread(target=self._loop.run_forever, daemon=True).start()
            fut = asyncio.run_coroutine_threadsafe(self._connect(), self._loop)
            return fut.result(timeout=8)
        except Exception as e:
            logger.warning("REPL client connect failed: %s", e)
            return False

    async def _connect(self) -> bool:
        from core.protocols.serve_client import connect
        s1, self._stream_ws = await connect(self.serve_url, channel="stream")
        s2, self._control_ws = await connect(self.serve_url, channel="control")
        self._s1, self._s2 = s1, s2
        await self._stream_ws.send_str(encode_frame({
            "type": "attach", "session_key": self.session_key}))
        return True

    def turn(self, text: str, on_event=None, plan: bool = False) -> "str | None":
        """Run one turn; blocks until its terminal. on_event(ev) mirrors
        _Renderer.on_event for live rendering. plan=True starts a read-only
        planning turn (serve auto-launches execution on plan approval)."""
        fut = asyncio.run_coroutine_threadsafe(
            self._turn(text, on_event, plan), self._loop)
        try:
            return fut.result(timeout=600)
        except Exception as e:
            logger.warning("client turn failed: %s", e)
            return None

    async def _turn(self, text: str, on_event, plan: bool = False):
        from core.protocols.serve_client import send_frame
        await self._control_ws.send_str(encode_frame(
            send_frame(self.session_key, text, session_key=self.session_key,
                       plan=True if plan else None)))
        async for msg in self._stream_ws:
            if msg.type != msg.type.TEXT:
                return None
            try:
                ev = json.loads(msg.data)
            except json.JSONDecodeError:
                continue
            # Replayed history (attach catch-up) is not this turn: a settled
            # turn's complete must neither render nor terminal-resolve here,
            # or /resume onto a conversation with history returns the OLD
            # reply. Active-turn replay (unmarked) flows normally.
            if ev.get("replay"):
                continue
            if on_event:
                on_event(ev)
            if ev.get("type") in _TERMINALS:
                return ev.get("text") or ""

    def command(self, text: str):
        """Forward a slash command to serve's executor (POST /command).
        Returns {handled, reply, action} or None when serve is unreachable."""
        return run_command(text, self.session_key, self.serve_url)

    def send_control(self, frame: dict) -> None:
        """A control frame out-of-band (steer / interrupt / approve /
        clarify replies from the REPL loop)."""
        try:
            fut = asyncio.run_coroutine_threadsafe(
                self._control_ws.send_str(encode_frame(frame)), self._loop)
            fut.result(timeout=5)
        except Exception:
            logger.warning("control frame send failed", exc_info=True)

    def steer(self, text: str) -> None:
        self.send_control({"type": "steer", "session_key": self.session_key,
                           "text": text})

    def interrupt(self) -> None:
        self.send_control({"type": "interrupt",
                           "session_key": self.session_key})

    def switch_session(self, session_key: str) -> None:
        """Re-point the link at another conversation (CLI /resume). Turns
        address the new key; the stream socket re-attaches so the new
        conversation's events (including a mid-turn one) render here."""
        async def _sw():
            self.session_key = session_key
            await self._stream_ws.send_str(encode_frame(
                {"type": "attach", "session_key": session_key}))
        try:
            asyncio.run_coroutine_threadsafe(_sw(), self._loop).result(timeout=5)
        except Exception:
            logger.warning("client switch_session(%s) failed", session_key,
                           exc_info=True)

    def close(self) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._loop.stop)
