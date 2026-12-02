"""Serve process bootstrap for endpoint processes (gateway bridge, CLI).

The hub is spawned by whoever needs it first — detached, so serve outlives
the endpoint that started it and nobody owns shutting it down.
"""
import asyncio
import logging
import os
import subprocess
import sys

logger = logging.getLogger(__name__)

SERVE_READY_TIMEOUT = 30.0
PROBE_INTERVAL = 0.5


def serve_url(config: dict) -> str:
    platforms = config.get("platforms") or {}
    serve_cfg = platforms.get("serve") or {}
    return os.environ.get("XIHE_SERVE_URL") or \
        serve_cfg.get("url") or "http://127.0.0.1:7788"


async def ensure_serve(url: str, config_path: "str | None" = None) -> bool:
    """Serve reachable? If not, spawn `xihe serve` (detached) and wait for
    readiness. Returns False only on timeout — the caller keeps retrying its
    serve link either way (endpoints survive serve restarts).

    ``config_path`` is forwarded so an instance (`xihe --config X chat`)
    spawns ITS serve — otherwise the child would read the default
    agent_home and the endpoint would talk to a different hub."""
    from core.protocols.serve_client import probe
    if await probe(url):
        return True
    logger.info("serve not reachable at %s; spawning one", url)
    try:
        cmd = [sys.executable, "-m", "app.main", "serve"]
        if config_path:
            cmd += ["--config", config_path]
        subprocess.Popen(
            cmd,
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
        if await probe(url):
            logger.info("serve is up at %s", url)
            return True
        await asyncio.sleep(PROBE_INTERVAL)
    logger.warning("serve did not become ready in %ss; endpoint will keep "
                   "retrying its serve link", SERVE_READY_TIMEOUT)
    return False
