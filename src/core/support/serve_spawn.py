"""Serve process bootstrap for endpoint processes (gateway bridge, CLI).

The hub is spawned by whoever needs it first — detached, so serve outlives
the endpoint that started it and nobody owns shutting it down. When several
endpoints notice the gap at once (a desktop restart killed the serve for a
couple of seconds), each spawning its own would double-bind the port and
10048-loop — the yield window below has the first-mover win and the rest
adopt.
"""
import asyncio
import logging
import os
import random
import subprocess
import sys

logger = logging.getLogger(__name__)

SERVE_READY_TIMEOUT = 30.0
PROBE_INTERVAL = 0.5
# Yield window before spawning: a desktop restart's backoff re-spawns within
# ~2s, so another endpoint that noticed the gap finds the serve back and
# adopts it instead of racing a second bind (the 2026-12-17 loop: desktop
# restart + CLI watchdog both spawned, 52 kill cycles on port 7788).
YIELD_MIN_S, YIELD_MAX_S = 2.0, 5.0


def serve_url(config: dict) -> str:
    platforms = config.get("platforms") or {}
    serve_cfg = platforms.get("serve") or {}
    return os.environ.get("XIHE_SERVE_URL") or \
        serve_cfg.get("url") or "http://127.0.0.1:7788"


async def absence_watchdog(serve_url: str, config_path: "str | None",
                           stop: "asyncio.Event | None" = None,
                           interval: float = 10.0, threshold: int = 3) -> None:
    """Endpoint-side serve liveness loop: while the endpoint lives, watch for
    a serve that has been absent ~interval*threshold and nobody restored —
    then escalate to ensure_serve (which itself yields for concurrent
    restorers before spawning). One implementation for CLI and gateway; the
    copies had drifted in comments/imports and would drift in behavior."""
    from core.protocols.serve_client import probe
    misses = 0
    while stop is None or not stop.is_set():
        await asyncio.sleep(interval)
        if await probe(serve_url):
            misses = 0
            continue
        misses += 1
        if misses >= threshold:
            logger.warning("serve absent for ~%ds — escalating to "
                           "ensure_serve (no endpoint spawned one)",
                           int(interval * threshold))
            await ensure_serve(serve_url, config_path)
            misses = 0


async def ensure_serve(url: str, config_path: "str | None" = None) -> bool:
    """Serve reachable? If not, yield for a possible concurrent restorer,
    then spawn `xihe serve` (detached) if still absent and wait for
    readiness. Returns False only on timeout — the caller keeps retrying its
    serve link either way (endpoints survive serve restarts).

    ``config_path`` is forwarded so an instance (`xihe --config X chat`)
    spawns ITS serve — otherwise the child would read the default
    agent_home and the endpoint would talk to a different hub."""
    from core.protocols.serve_client import probe
    if await probe(url):
        return True
    yield_s = random.uniform(YIELD_MIN_S, YIELD_MAX_S)
    logger.info("serve not reachable at %s; yielding %.1fs for a concurrent "
                "restorer before spawning", url, yield_s)
    await asyncio.sleep(yield_s)
    if await probe(url):
        logger.info("serve restored by another endpoint at %s — adopting", url)
        return True
    logger.info("serve still absent at %s; spawning one", url)
    try:
        # Bind host/port from the TARGET URL, not config defaults — when the
        # URL came from XIHE_SERVE_URL / platforms.serve.url (non-7788), a
        # default-bind child would listen on 7788 while the endpoint probes
        # the configured port forever.
        from urllib.parse import urlparse
        u = urlparse(url)
        cmd = [sys.executable, "-m", "app.main", "serve",
               "--host", u.hostname or "127.0.0.1",
               "--port", str(u.port or 7788)]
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
