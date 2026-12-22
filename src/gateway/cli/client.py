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
import time
from pathlib import Path

from core.protocols.serve_client import (
    attach_frame,
    encode_frame,
    interrupt_frame,
    probe,
    send_frame,
    steer_frame,
)

logger = logging.getLogger(__name__)

DEFAULT_SERVE = "http://127.0.0.1:7788"

_TERMINALS = ("complete", "error")


async def _fetch_sessions(serve_url: str) -> list:
    import aiohttp
    async with aiohttp.ClientSession() as s:
        async with s.get(serve_url.rstrip("/") + "/sessions") as r:
            if r.status != 200:
                return []
            data = await r.json()
            return data.get("sessions") or []


def list_sessions(serve_url: str = DEFAULT_SERVE) -> list:
    """GET /sessions — the serve-side conversation list (all endpoints).
    The /resume UI renders from this in client mode; [] on any failure
    (caller falls back to the embedded store read). serve_url MUST be the
    resolved instance url (serve_url(config)), never the hardcoded default —
    an instance CLI would otherwise list (and /resume into) ANOTHER hub's
    conversations."""
    try:
        return asyncio.run(_fetch_sessions(serve_url))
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


async def _bind_launch_dir(serve_url: str, session_key: str, launch_dir: str) -> bool:
    """Bind the conversation to a workspace whose workdir IS the CLI launch
    dir. The workspace's identity is its FILE PATH, not its id: an existing
    registry row with the same path (the desktop's, a previous CLI run's) is
    REUSED — the deterministic cli-<hash> id is only minted when no row
    matches. An EXISTING binding on the conversation (ANY workspace, not
    just this dir's — e.g. a reused -s session) wins: only conversations
    with no binding yet take the launch dir. All checks read serve's truth
    (the CLI's local AGENT_HOME may be a different instance).
    Returns False on failure — the turn still runs, just unbound (relative
    paths then resolve against the default workspace, never the process
    cwd); the caller surfaces that to the terminal user."""
    # normalize (resolve + case-insensitive on Windows): one registry row per
    # directory, not per spelling
    norm = str(Path(launch_dir).resolve())
    url = serve_url.rstrip("/")
    try:
        import aiohttp
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            # First binding is sticky: a conversation already bound (to any
            # workspace) keeps its binding — skip before anything else.
            # Single-row lookup (the /sessions list is capped, not a lookup).
            async with s.get(f"{url}/convs/{session_key}/workspace") as r:
                if r.status == 200:
                    if ((await r.json()).get("workspace_id")):
                        return True
            # Path-keyed lookup: reuse any row whose workdir denotes the same
            # directory (compare resolved, case-insensitive).
            async with s.get(f"{url}/workspaces") as r:
                if r.status == 200:
                    rows = (await r.json()).get("workspaces") or []
                    hit = next((w for w in rows if _same_dir(w.get("workdir"),
                                                             launch_dir)), None)
                    if hit is not None:
                        wid = str(hit["id"])
                    else:
                        import hashlib
                        wid = "cli-" + hashlib.sha1(
                            norm.casefold().encode("utf-8")).hexdigest()[:12]
                        # name = the dir's basename (c:/a/b → "b") — the full
                        # path stays visible in the desktop's hover tooltip
                        async with s.put(f"{url}/workspaces/{wid}",
                                         json={"name": Path(norm).name or norm,
                                               "workdir": norm}) as r:
                            if r.status != 200:
                                logger.warning("workspace upsert HTTP %d — turn "
                                               "runs unbound", r.status)
                                return False
                else:
                    logger.warning("workspace list HTTP %d — turn runs unbound",
                                   r.status)
                    return False
            async with s.post(f"{url}/convs/{session_key}/workspace",
                              json={"workspace_id": wid}) as r:
                if r.status != 200:
                    logger.warning("conv workspace bind HTTP %d — turn runs "
                                   "unbound", r.status)
                    return False
        return True
    except Exception:
        logger.warning("launch-dir binding failed — turn runs unbound",
                       exc_info=True)
        return False


def _same_dir(a: "str | None", b: "str | None") -> bool:
    """Same-directory comparison for the path-keyed workspace lookup:
    resolved + case-insensitive (Windows drives), separators normalized."""
    if not a or not b:
        return False
    try:
        pa = Path(str(a)).expanduser().resolve()
        pb = Path(str(b)).expanduser().resolve()
    except Exception:
        return False
    return str(pa).casefold() == str(pb).casefold()


# ---- interactive REPL client (persistent dual-channel link) ----------------

class ReplClient:
    """The CLI REPL over serve — the same client mode one-shot uses, but the
    WS link persists across turns. Steer/interrupt/approval replies ride
    control frames; the event stream renders turn timelines.

    Both channels run the bridge's own ``reconnect_loop`` (shared serve_client
    SDK — one wire codec, one reconnect policy): forever, with backoff, re-
    sending the attach frame on every (re)connect. Stream events route through
    ``_dispatch``: the active turn eats them; idle events go to
    ``on_idle_event`` so cross-endpoint turns / resets render while the REPL
    sits at the prompt. Single turn at a time; one asyncio loop owns both
    sockets for the REPL's lifetime."""

    def __init__(self, session_key: str, serve_url: str = DEFAULT_SERVE,
                 config_path: str | None = None,
                 launch_dir: "str | None" = None):
        self.session_key = session_key
        self.serve_url = serve_url
        self._config_path = config_path   # 缺位升级 ensure_serve 用（实例隔离）
        # New sessions only: the launch dir becomes the conversation's cwd on
        # the first send (lazy — binding at startup would pile up empty rows).
        # None (resume of an existing conversation) = keep its binding as-is.
        self._launch_dir = launch_dir
        self._launch_dir_bound = False
        self._loop = None
        self._stream_ws = None
        self._control_ws = None
        self._links_task = None
        # attach 帧常驻（dict 原地改 key）——reconnect_loop 每次 (re)connect
        # 重发，serve 重启后自动落回当前会话；switch_session 改它即换目标。
        self._attach_frame = attach_frame(session_key)
        # Active turn's consumer (queue putter, set by _turn); None = idle.
        self._turn_sink = None
        self.on_idle_event = None   # CLI sets the idle renderer
        # 未决审批的组 id（approval_request 记下 / resolved·complete 清掉）——
        # 主提示符下的 y/n/a 直答路由到它（轮次结束后的补答入口）。
        self.pending_approval_id: "str | None" = None
        # 未决澄清的问题 id + 选项列表——主提示符下的文本直答它（turn 被
        # 澄清阻塞时，新消息会排在轮次锁后面永远无响应，必须折成答案投回
        # 去）。纯数字输入映射为对应选项原文（与提示的"编号或原文回复"一致）。
        self.pending_clarify: "tuple[str, list] | None" = None
        # 本端已投过裁决的审批 id——resolved 事件带 _self 标记，渲染层据此
        # 不回显（自己点的，工具结果行已可见；别的端裁决的要回显）。
        self.self_resolved_ids: set = set()

    def mark_self_verdict(self, approval_id: "str | None") -> None:
        if approval_id:
            self.self_resolved_ids.add(approval_id)

    def connect(self) -> bool:
        """Open the dual channel (reconnect loops run forever in background).
        Returns False when the first connection doesn't come up in time."""
        try:
            self._loop = asyncio.new_event_loop()
            threading.Thread(target=self._loop.run_forever, daemon=True).start()
            self._links_task = asyncio.run_coroutine_threadsafe(
                self._run_links(), self._loop)
            deadline = time.time() + 8
            while time.time() < deadline:
                if self._stream_ws is not None:
                    return True
                time.sleep(0.1)
            logger.warning("REPL client first connect timed out")
            return False
        except Exception as e:
            logger.warning("REPL client connect failed: %s", e)
            return False

    async def _run_links(self):
        """Dual reconnect loops — same machinery the bridge runs (identity
        frame on every connect = re-attach the current session)."""
        from core.protocols.serve_client import reconnect_loop

        async def _on_stream(ws):
            self._stream_ws = ws

        async def _on_control(ws):
            self._control_ws = ws

        async def _on_stream_events(ws, ev):
            self._dispatch(ev)

        async def _no_control_events(ws, ev):
            pass    # CLI reads no control frames (hello/error ignored)

        # 缺位升级：serve 死透且无人拉起（连续 ~30s 探活失败）→ 升级为
        # owner 走 ensure_serve（探活优先，只在真缺位时 spawn）——单 CLI
        # 场景的自愈兜底，与 gateway 的 watchdog 同语义。
        async def _absence_watchdog():
            misses = 0
            while True:
                await asyncio.sleep(10)
                from core.protocols.serve_client import probe
                if await probe(self.serve_url):
                    misses = 0
                    continue
                misses += 1
                if misses >= 3:
                    from core.support.serve_spawn import ensure_serve
                    logger.warning("serve absent for ~30s — escalating to "
                                   "ensure_serve (no endpoint spawned one)")
                    await ensure_serve(self.serve_url, self._config_path)
                    misses = 0

        await asyncio.gather(
            reconnect_loop(self.serve_url, None, _on_stream_events,
                           identity_frame=self._attach_frame,
                           channel="stream", on_connected=_on_stream),
            reconnect_loop(self.serve_url, None, _no_control_events,
                           channel="control", on_connected=_on_control),
            _absence_watchdog(),
        )

    def _dispatch(self, ev: dict) -> None:
        """Route one stream event: the active turn eats it; idle events go to
        the renderer (cross-endpoint activity while at the prompt). Replayed
        history — attach catch-up of settled turns — drops at this single
        chokepoint: it must neither render nor terminal-resolve anything."""
        if ev.get("replay"):
            return
        etype = ev.get("type")
        # 未决审批追踪：跨 turn_sink/on_idle 两条路都要记（审批请求可能在
        # turn 中到达，其决议可能在 turn 结束后才来）。
        if etype == "approval_request":
            self.pending_approval_id = ev.get("id")
        elif etype == "approval_resolved":
            self.pending_approval_id = None
            key = ev.get("group") or ev.get("id")
            if key in self.self_resolved_ids:
                self.self_resolved_ids.discard(key)
                ev["_self"] = True
        elif etype == "clarify_request":
            self.pending_clarify = (ev.get("id"), ev.get("options") or [])
        elif etype in ("complete", "error"):
            self.pending_approval_id = None
            self.pending_clarify = None
            self.self_resolved_ids.clear()
        sink = self._turn_sink
        if sink is not None:
            sink(ev)
        elif self.on_idle_event is not None:
            try:
                self.on_idle_event(ev)
            except Exception:
                logger.warning("idle event render failed", exc_info=True)

    def _link_dead(self) -> bool:
        ws = self._stream_ws
        return ws is None or bool(getattr(ws, "closed", False))

    def turn(self, text: str, on_event=None, plan: bool = False) -> "str | None":
        """Run one turn; blocks until its terminal. on_event(ev) mirrors
        _Renderer.on_event for live rendering. plan=True starts a read-only
        planning turn (serve auto-launches execution on plan approval).

        The 600s timeout CANCELS the _turn task (its finally clears the
        sink — an abandoned coroutine would otherwise await a queue nobody
        fills, forever). A timeout is NOT a link failure: the turn keeps
        running on serve (approvals can hold a turn open for a long while)
        — tell the user that, don't print a misleading "link failed"."""
        fut = asyncio.run_coroutine_threadsafe(
            self._turn(text, on_event, plan), self._loop)
        try:
            return fut.result(timeout=600)
        except asyncio.TimeoutError:
            fut.cancel()
            try:
                fut.result(timeout=5)
            except Exception:
                pass
            logger.warning("client turn timed out after 600s (turn may still "
                           "run on serve; approve/deny there or /stop)")
            return None
        except Exception as e:
            logger.warning("client turn failed: %s", e)
            return None

    async def _turn(self, text: str, on_event, plan: bool = False):
        from core.protocols.serve_client import send_frame
        q: "asyncio.Queue" = asyncio.Queue()
        self._turn_sink = q.put_nowait
        try:
            if self._launch_dir and not self._launch_dir_bound:
                self._launch_dir_bound = True   # once, even on failure
                bound = await _bind_launch_dir(self.serve_url, self.session_key,
                                               self._launch_dir)
                if not bound:
                    note = (f"[提示] 未能将启动目录绑定为工作空间（{self._launch_dir}），"
                            "本会话相对路径将落在默认工作空间。")
                    q.put_nowait({"type": "text_delta", "text": note + "\n\n"})
            await self._control_ws.send_str(encode_frame(
                send_frame(self.session_key, text,
                           plan=True if plan else None)))
            while True:
                ev = await q.get()
                if on_event:
                    on_event(ev)
                if ev.get("type") in _TERMINALS:
                    return ev.get("text") or ""
        finally:
            self._turn_sink = None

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
        self.send_control(steer_frame(self.session_key, text))

    def interrupt(self) -> None:
        self.send_control(interrupt_frame(self.session_key))

    def switch_session(self, session_key: str) -> bool:
        """Re-point the link at another conversation (CLI /resume). The
        attach frame's key updates in place — the reconnect loop lands the
        new conversation on every (re)connect — plus an immediate attach on
        the live stream ws. False = the link can't carry it right now (the
        background loop still lands the new attach once it heals)."""
        self.session_key = session_key
        self._attach_frame["session_key"] = session_key

        async def _sw():
            ws = self._stream_ws
            if ws is None or ws.closed:
                return False
            await ws.send_str(encode_frame(
                attach_frame(session_key)))
            return True

        try:
            return bool(asyncio.run_coroutine_threadsafe(
                _sw(), self._loop).result(timeout=5))
        except Exception:
            logger.warning("client switch_session(%s) re-attach failed — "
                           "reconnect loop will land it", session_key,
                           exc_info=True)
            return False

    def close(self) -> None:
        if self._links_task is not None:
            self._links_task.cancel()
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._loop.stop)
