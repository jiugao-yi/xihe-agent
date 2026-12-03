"""serve composition root: the ServeApp shell + assembly + entry point.

ServeApp — the mixin-composition shell with the shared state — lives HERE,
next to run_serve that composes and runs the process (reading "how serve is
put together" shouldn't hop files). Business handlers live in business-module
mixins (system / conversations / admin / browser), each owning its add_routes."""

import asyncio
import logging
import threading

from aiohttp import web

# AccessLogger moved from aiohttp.helpers to aiohttp.web_log in 3.10; the
# helpers re-export was removed in 3.14. Try the new home first, fall back so
# this still imports on older aiohttp (internal mirror / other machines).
try:
    from aiohttp.web_log import AccessLogger
except ImportError:  # aiohttp < 3.10 kept it in helpers
    from aiohttp.helpers import AccessLogger

from serve import (admin, browser, commands, conversations, knowledge, system,
                              terminal, timing, platforms_admin, control)
from serve._common import _PLATFORM
from serve.admin import AdminMixin
from serve.browser import BrowserMixin
from serve.commands import CommandsMixin
from serve.conversations import ChatMixin
from serve.system import SystemMixin
from serve.platforms_admin import PlatformsMixin
from serve.control import ControlMixin

logger = logging.getLogger(__name__)


def _capabilities(toolsets) -> list[str]:
    """High-level capability descriptor advertised to the desktop.

    The desktop UI branches on these flags (capability-driven), never on the
    engine name. Scoped to the MAIN agent's resolved roster (``toolsets`` from
    config.yaml top-level keys, None = unrestricted) and filtered through the
    same ``check_fn`` gates ``XiheAgent`` applies — a slim main roster must not
    advertise browser/mcp flags the main agent can't actually call.
    """
    caps = ["text", "streaming", "tools", "interrupt", "sessions", "thoughts",
            "approvals"]
    try:
        from tools import registry
        schemas = registry.get_schemas(
            toolsets=set(toolsets) if toolsets is not None else None)
        names = {
            (s.get("function") or {}).get("name") or s.get("name") or ""
            for s in schemas
        }
        if any(n.startswith("browser") for n in names):
            caps.append("browser")
        if "vision_analyze" in names or "image_ocr" in names:
            caps.append("vision")
        if "image_generation" in names:
            caps.append("image_generation")
        if any(n.startswith("mcp_") for n in names):
            caps.append("mcp")
    except Exception:
        # capability flags silently degrade the desktop UI — leave a trace
        logger.debug("capability probe failed", exc_info=True)
    return caps


class ServeApp(SystemMixin, AdminMixin, BrowserMixin, ChatMixin, ControlMixin,
               PlatformsMixin, CommandsMixin):
    """Mixin-composition shell: shared state only. Business behavior comes
    from the business mixins; _source/_turn_lock live on ChatMixin."""

    def __init__(self, shared_ctx, version: str):
        self.ctx = shared_ctx
        self.config = shared_ctx.config
        self.version = version
        # session_key → active XiheAgent — turn_control's registry (shared
        # with cron turns: approve/clarify/interrupt route to whichever turn
        # owns the session, whatever entrypoint started it). Kept as an
        # attribute alias for the mixin call sites.
        from core.agent import turn_control
        self._tc = turn_control
        # conv_id → asyncio.Lock (the dict itself is event-loop-thread only;
        # the lock guards the await span) — see ChatMixin._turn_lock.
        self._turn_locks: dict[str, asyncio.Lock] = {}
        # conv_ids with a turn actually running (queued-behind-lock sends are
        # NOT here — the flag flips only once the turn starts draining). Feeds
        # list_sessions' `running` field so the desktop sidebar can badge
        # in-flight conversations. Event-loop thread only, no lock.
        self._running_convs: set[str] = set()
        # session_key → set of WebSocketResponse — THE event delivery table.
        # Every event an active turn emits fans out to the conversation's
        # subscribers: the sending client (registered at turn_start), other
        # windows, the CLI client, the platform bridge, re-attached clients.
        # Control frames (interrupt/steer/approve) route by conv_id via
        # _active, not through this table. Event-loop thread only.
        self._subscribers: dict[str, set] = {}
        # Fanout send-failure counts per subscriber socket — a half-open
        # zombie (client gone, TCP still ESTABLISHED) never reports closed;
        # repeated fanout failures evict it (else the set grows forever).
        self._sub_fails: dict = {}
        # Event replay ring state (A-only delivery): per-conv seq counters,
        # bounded rings, touch times for idle sweep.
        self._event_seqs: dict = {}
        self._event_rings: dict = {}
        self._ring_touch: dict = {}
        self._seq_lock = __import__('threading').Lock()
        # Every live desktop WS (app-level, one per client — all conversations
        # multiplex over it). Push events (cron_result …) broadcast here and
        # the client routes by conv_id; subscriber groups above hold the
        # per-conversation turn-event routing.
        self._live_sockets: set = set()
        # Capabilities cached per registry version — /health is polled every
        # few seconds, and background MCP discovery registers tools after the
        # port opens, so a compute-once cache would permanently miss "mcp".
        self._caps: list[str] | None = None
        self._caps_ver = -1
        # 桥注册表（platform → control 链接）与桥协议状态——bridge_attach
        # 写入，control 链接断开时摘除。集中声明（M5：Mixin 不懒建状态）。
        self._bridge_links: dict[str, object] = {}
        self._ws_platform: dict[int, str] = {}
        # 桥掉线期间的终态事件积压（complete/error，重连补投）
        self._bridge_backlog: dict[str, list] = {}

    def capabilities(self) -> list[str]:
        from tools import registry
        if self._caps is None or self._caps_ver != registry.version():
            self._caps = _capabilities(self.ctx.main_toolsets)
            self._caps_ver = registry.version()
        return self._caps

# CORS — the Electron renderer (file/app origin) fetches REST cross-origin to
# http://127.0.0.1:<port>. WS doesn't enforce same-origin, so only REST needs it.

async def _on_response_prepare(request, response):
    if isinstance(response, web.WebSocketResponse):
        return  # WS upgrades don't go through here; skip defensively
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"


async def _options(request):
    return web.Response(status=204)


async def _kill_local_channels(app):
    """Resident processes (the `process` tool) must not outlive the supervisor
    that owns them — serve dying would otherwise orphan the web backends the
    user believes are managed."""
    from core.services import local_tap as _local_tap

    _local_tap.stop_all()


class _ServeAccessLogger(AccessLogger):
    """Access logger that drops the desktop's ``/health`` liveness polls.

    The desktop's ServeSupervisor GETs /health every few seconds for readiness
    + steady-state liveness (see ``serve.ts``), so those INFO lines otherwise
    dominate agent-serve.log as near-identical noise. Every other endpoint
    (/sessions, /mcp, /skills, /cron) is rare and worth keeping for
    diagnostics — only /health is suppressed. The browser panel polls
    /browser/status every 5s and re-snaps every frame during a width-handle
    drag, so both join the suppression list.
    """

    def log(self, request, response, time):
        if request.path.startswith(("/health", "/browser/status", "/browser/snap")):
            return
        super().log(request, response, time)


def run_serve(config: dict, host: str = "127.0.0.1", port: int = 7788,
              version: str = "0.0.0"):
    """Entry point for the ``xihe serve`` subcommand."""
    from core.context import SharedContext

    # (config.yaml is seeded by the CLI entry point BEFORE load_config — see
    # cmd_serve; seeding here would be too late for this process's config.)
    if not config.get("api_key"):
        logger.warning("serve: api_key not set — chat turns will fail until "
                       "config.yaml is filled in and serve is restarted")

    from core.agent.mock_client import mock_enabled
    if mock_enabled(config):
        logger.warning("LLM mock mode ENABLED — all model responses are fake "
                       "(scripts + reactive fallback)")

    shared_ctx = SharedContext(config)
    # One explicit process bootstrap (tools + MCP + specialists + cron; the
    # scheduler lock yields to a gateway on the same agent_home).
    from core.context import bootstrap_process
    bootstrap_process(shared_ctx)
    app_obj = ServeApp(shared_ctx, version=version)

    # The hub's conversation channel, registered ONCE into the delivery
    # registry — one registry serves both cron delivery (scheduler routes
    # by platform name) and agent-initiated sends (deliver_to_conversation's
    # hub-native fallback). "serve" is the conversation platform name;
    # "desktop" is the legacy cron-target alias. All sends are durable-first:
    # the row lands in the conversation, then the WS broadcast follows
    # (cron_result / assistant_push events).
    from core.protocols import delivery
    from serve.channels import DesktopChannel
    _desktop_channel = DesktopChannel(app_obj)
    delivery.register_channel("serve", _desktop_channel)
    delivery.register_channel("desktop", _desktop_channel)

    async def _capture_send_loop(_app):
        delivery.set_loop(asyncio.get_running_loop())

    aio = web.Application()
    aio.on_startup.append(_capture_send_loop)
    aio.on_response_prepare.append(_on_response_prepare)
    aio.on_shutdown.append(_kill_local_channels)
    aio.router.add_route("OPTIONS", "/{tail:.*}", _options)
    system.add_routes(aio.router, app_obj)
    conversations.add_routes(aio.router, app_obj)
    commands.add_routes(aio.router, app_obj)
    admin.add_routes(aio.router, app_obj)
    browser.add_routes(aio.router, app_obj)
    platforms_admin.add_routes(aio.router, app_obj)
    control.add_routes(aio.router, app_obj)
    timing.add_routes(aio.router, app_obj)
    knowledge.add_routes(aio.router)
    terminal.add_routes(aio.router)

    logger.info("xihe serve listening on http://%s:%d (platform=%s, toolsets=%s)",
                host, port, _PLATFORM, shared_ctx.main_toolsets)
    banner = (f"xihe serve → http://{host}:{port}\n"
          f"  ws   /stream                              (send/interrupt → streaming events)\n"
          f"  get  /health /sessions /convs/{{conv_id}}/messages\n"
          f"  get  /mcp /skills /cron /specialists /store   (管理面板/商店)\n"
          f"  get  /memory /kbs /kbs/page; put/del /memory  (记忆/知识库)\n"
          f"  get  /ssh/live; ws /ssh/live/stream; post /ssh/live/connect  (终端面板)\n"
          f"  get  /local/live; ws /local/live/stream; post /local/live/stop  (agent 本地命令/常驻进程)\n"
          f"  post /convs/{{conv_id}}/reset /convs/{{conv_id}}/title\n"
          f"  post /store/install /store/uninstall /store/mount /store/refresh\n"
          f"  get  /browser/status                        (浏览器面板)\n"
          f"  post /browser/launch /browser/snap /browser/hide /browser/show /browser/release /browser/appearance /browser/restart\n"
          f"  put  /specialists/{{slug}}               (专家 agents 编辑)\n"
          f"  del  /specialists/{{slug}} /convs/{{conv_id}}")
    if mock_enabled(config):
        banner += (f"  ⚠ LLM mock 已启用 — 所有模型应答均为假数据（脚本+兜底），"
                   f"勿用于真实任务\n")
    print(banner)
    web.run_app(aio, host=host, port=port, print=None,
                access_log_class=_ServeAccessLogger)
