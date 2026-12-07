"""GET /platforms — bridge REGISTRY (hub side, registration-based).

Bridges are independent processes (`xihe gateway`) that connect and
register via the `bridge_attach` WS frame; nobody spawns or supervises
them here. This endpoint only reports registration state — POST/DELETE
lifecycle management was removed when the direction flipped: a bridge
process owns its own lifetime (Ctrl+C on `xihe gateway`).
"""
import logging

from aiohttp import web

logger = logging.getLogger(__name__)


def add_routes(router, app):
    router.add_get("/platforms", app.list_platforms)


class PlatformsMixin:
    """Mixin into ServeApp — the registry is _bridge_links (turn_engine's bridge protocol writes it)."""

    async def list_platforms(self, request):
        cfg = self.config.get("platforms") or {}
        links = getattr(self, "_bridge_links", {})
        out = []
        for name, pcfg in cfg.items():
            if name == "serve":
                continue
            ws = links.get(name)
            online = ws is not None and not ws.closed
            out.append({
                "name": name,
                "online": online,
                "enabled": bool(pcfg.get("enabled", True))
                           if isinstance(pcfg, dict) else True,
            })
        for name in links:
            if name not in cfg:
                out.append({"name": name, "online": True, "enabled": True})
        return web.json_response({"platforms": out})
