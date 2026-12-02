"""Gateway-as-bridge entry — `xihe gateway` under the hub-and-spoke model.

The gateway process keeps its platform connection (wecom WSS / feishu SDK)
but no longer assembles the agent core: it connects to the local serve hub
(spawning one if none is running), registers its platform(s), and translates
messages ↔ serve frames. serve owns turns, tools, memory — this process is
the platform endpoint only.

Registration is config-driven: `platforms.<name>` (plus `enabled`, default
true) decides which bridges run; `xihe gateway --platform feishu` narrows to
one. When serve is unreachable it is spawned here (detached — serve is no
process's child; whoever starts first brings it up) and awaited readiness.
"""
import asyncio
import logging
import os
import signal
import subprocess
import sys

from core.config import load_config, seed_default_config, AGENT_HOME, \
    api_key_missing_message
from core.services.diagnostics import (platform_missing_fields,
                                        platform_config_missing_message)

logger = logging.getLogger("gateway.bridge")

SERVE_READY_TIMEOUT = 30.0
PROBE_INTERVAL = 0.5


def _serve_url(config: dict) -> str:
    platforms = config.get("platforms") or {}
    serve_cfg = platforms.get("serve") or {}
    return os.environ.get("XIHE_SERVE_URL") or \
        serve_cfg.get("url") or "http://127.0.0.1:7788"


async def _probe(url: str, timeout: float = 1.0) -> bool:
    from core.protocols.serve_client import probe
    return await probe(url, timeout=timeout)


async def _ensure_serve(url: str) -> bool:
    """Serve reachable? If not, spawn `xihe serve` (detached) and wait for
    readiness. Returns False only on timeout — the caller keeps retrying its
    serve link either way (the bridge survives serve restarts)."""
    if await _probe(url):
        return True
    logger.info("serve not reachable at %s; spawning one", url)
    try:
        # Detached: serve outlives this process — whoever starts first owns
        # bringing the hub up, nobody owns shutting it down.
        subprocess.Popen(
            [sys.executable, "-m", "app.main", "serve"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            cwd=os.getcwd(),
        )
    except Exception:
        logger.exception("serve spawn failed; will keep retrying the link")
        return False
    deadline = asyncio.get_event_loop().time() + SERVE_READY_TIMEOUT
    while asyncio.get_event_loop().time() < deadline:
        if await _probe(url):
            logger.info("serve is up at %s", url)
            return True
        await asyncio.sleep(PROBE_INTERVAL)
    logger.warning("serve did not become ready in %ss; bridge will keep "
                   "retrying its serve link", SERVE_READY_TIMEOUT)
    return False


def run_gateway(args):
    """Entry point for the gateway subcommand — bridge mode with embedded
    fallback."""
    from core.logging_config import setup_logging
    from gateway.platforms import create_adapter

    config = load_config(getattr(args, "config", None))
    seeded = seed_default_config(getattr(args, "config", None))
    if not config.get("api_key"):
        print(api_key_missing_message(getattr(args, "config", None),
                                      seeded=seeded), file=sys.stderr)
        return 1

    setup_logging(level=logging.INFO, also_file=True,
                  log_file=AGENT_HOME / "agent-gateway.log")

    from core.agent.mock_client import mock_enabled
    if mock_enabled(config):
        logger.warning("LLM mock mode ENABLED — all model responses are fake "
                       "(scripts + reactive fallback)")

    platform_name = getattr(args, "platform", None) or \
        config.get("platform", "wecom")
    platform_config = (config.get("platforms") or {}).get(platform_name, {})
    if isinstance(platform_config, dict) and \
            not platform_config.get("enabled", True):
        logger.error("platform %s is disabled (platforms.%s.enabled=false)",
                     platform_name, platform_name)
        return 2

    missing = platform_missing_fields(platform_name, platform_config)
    if missing:
        print(platform_config_missing_message(platform_name, missing),
              file=sys.stderr)
        return 2

    adapter = create_adapter(platform_name, platform_config)
    if adapter is None:
        logger.error("unknown platform: %s", platform_name)
        return 2

    # The platform's SPECIALIZED bridge (timeline translation, cards) — the
    # base Bridge drops approval/clarify/turn events, so a generic instance
    # leaves platform users with no approval channel at all.
    from gateway.bridge import Bridge
    if platform_name == "wecom":
        from gateway.wecom_bridge import WecomBridge
        bridge_cls = WecomBridge
    elif platform_name == "feishu":
        from gateway.feishu_bridge import FeishuBridge
        bridge_cls = FeishuBridge
    else:
        bridge_cls = Bridge
    bridge = bridge_cls(adapter, _serve_url(config))

    async def _run():
        await _ensure_serve(_serve_url(config))
        stop = asyncio.Event()

        async def _bridge_done(*_):
            stop.set()

        # Bridge.run until platform link or serve-side task fails; Ctrl+C
        # stops it cleanly (adapter stop + serve link close).
        task = asyncio.create_task(bridge.run())
        task.add_done_callback(_bridge_done)

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                asyncio.get_event_loop().add_signal_handler(sig, stop.set)
            except NotImplementedError:
                pass  # Windows
        try:
            await stop.wait()
        except KeyboardInterrupt:
            pass
        finally:
            await bridge.shutdown()
            if not task.done():
                task.cancel()
        logger.info("gateway bridge (%s) stopped. Goodbye.", platform_name)
        return 0

    return asyncio.run(_run())
