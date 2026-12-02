"""CLI client mode — the CLI as a serve WS endpoint (0060 Phase 2).

When a local serve is reachable, `xihe chat` runs as a thin client: sends
are WS ``send`` frames, the reply renders from the live event stream, and
conversation switching reuses the same conversations the desktop sees.
When serve is not reachable, the caller falls back to the embedded mode
(the in-process agent loop) — offline capability and single-machine tests
keep working.

Rendering-only by design: no agent, no DB, no tools. The wire contract
comes from core.protocols.serve_client (shared with the bridges — one codec).
"""
import asyncio
import json
import logging
import sys
import threading

from core.protocols.serve_client import encode_frame, probe, send_frame

logger = logging.getLogger(__name__)

DEFAULT_SERVE = "http://127.0.0.1:7788"

_TERMINALS = ("complete", "error")


class _Renderer:
    """Terminal rendering of serve events — the CLI's view of a turn."""

    def __init__(self):
        self.final: str | None = None

    def on_event(self, ev: dict) -> None:
        etype = ev.get("type")
        if etype == "text_delta":
            text = ev.get("text") or ""
            if text:
                sys.stdout.write(text)
                sys.stdout.flush()
        elif etype == "thought_delta":
            text = ev.get("text") or ""
            if text:
                sys.stdout.write(text)
                sys.stdout.flush()
        elif etype == "tool_call":
            print(f"\n  ⚙ {ev.get('name') or ''}", file=sys.stderr, flush=True)
        elif etype == "complete":
            final = ev.get("text") or ""
            if final:
                print()  # newline after streamed text
                print(final)
            self.final = final
        elif etype == "error":
            print(f"\n⚠ {ev.get('message') or 'error'}", file=sys.stderr)
            self.final = ""


async def run_client(session_key: str, message: str,
                     serve_url: str = DEFAULT_SERVE) -> str | None:
    """One turn over the serve WS: send a message, render the streamed
    reply, return the final text (None on link failure — caller decides
    whether to fall back)."""
    from core.protocols.serve_client import connect

    renderer = _Renderer()
    stream_session = control_session = None
    try:
        # Dual channel: subscribe on /stream for the conversation's events,
        # fire the send on /control (commands), render what streams back.
        stream_session, stream_ws = await connect(serve_url, channel="stream")
        await stream_ws.send_str(encode_frame({
            "type": "attach", "session_key": session_key}))
        control_session, control_ws = await connect(serve_url,
                                                     channel="control")
        await control_ws.send_str(encode_frame(send_frame(
            session_key, message, session_key=session_key)))
        async for msg in stream_ws:
            if msg.type == msg.type.TEXT:
                try:
                    import json
                    ev = json.loads(msg.data)
                except json.JSONDecodeError:
                    continue
                renderer.on_event(ev)
                if ev.get("type") in _TERMINALS:
                    return renderer.final
            elif msg.type in (msg.type.CLOSED, msg.type.ERROR):
                break
        return None
    except (OSError, asyncio.TimeoutError) as e:
        logger.debug("serve link failed: %s", e)
        return None
    finally:
        for s in (stream_session, control_session):
            if s is not None and not s.closed:
                await s.close()


def chat_via_serve(session_key: str, message: str,
                   serve_url: str = DEFAULT_SERVE) -> str | None:
    """Synchronous entry for the CLI REPL: one turn through serve.
    Returns the final text, or None when the link failed (fallback signal)."""
    try:
        return asyncio.run(run_client(session_key, message, serve_url))
    except Exception as e:
        logger.debug("client-mode turn failed: %s", e)
        return None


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


def serve_reachable(serve_url: str = DEFAULT_SERVE) -> bool:
    try:
        return asyncio.run(probe(serve_url))
    except Exception:
        return False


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

    def turn(self, text: str, on_event=None) -> "str | None":
        """Run one turn; blocks until its terminal. on_event(ev) mirrors
        _Renderer.on_event for live rendering."""
        fut = asyncio.run_coroutine_threadsafe(
            self._turn(text, on_event), self._loop)
        try:
            return fut.result(timeout=600)
        except Exception as e:
            logger.warning("client turn failed: %s", e)
            return None

    async def _turn(self, text: str, on_event):
        from core.protocols.serve_client import send_frame
        await self._control_ws.send_str(encode_frame(
            send_frame(self.session_key, text, session_key=self.session_key)))
        async for msg in self._stream_ws:
            if msg.type != msg.type.TEXT:
                return None
            try:
                ev = json.loads(msg.data)
            except json.JSONDecodeError:
                continue
            if on_event:
                on_event(ev)
            if ev.get("type") in _TERMINALS:
                return ev.get("text") or ""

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

    def close(self) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._loop.stop)
