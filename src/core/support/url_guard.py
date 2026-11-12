"""Outbound URL safety guard — the one place that decides which hosts a
model-driven request may reach. Blocks cloud metadata endpoints (the genuine
SSRF target: prompt-injection-driven credential theft); private/internal IPs
are allowed by design (this agent's job is to call internal services).

Shared by http_tool (request guard) and web_tools (extract/crawl guard) —
tool modules must not import each other's guards.
"""

import ipaddress
import re
import socket
from urllib.parse import urlsplit

_METADATA_HOSTS = (
    "169.254.169.254", "metadata.google.internal",
    "169.254.170.2", "169.254.170.3",            # ECS task metadata
    "::ffff:169.254.169.254",                    # IPv4-mapped IPv6 bypass
)
_METADATA_HOST_RE = re.compile(r"(169\.254\.169\.254|metadata\.google\.internal)", re.I)

BLOCKED_MESSAGE = (
    "BLOCKED: cloud metadata endpoint (SSRF guard). "
    "Fetching instance metadata is not allowed."
)


def is_metadata_url(url: str) -> bool:
    return bool(_METADATA_HOST_RE.search(url)) or any(h in url for h in _METADATA_HOSTS)


def resolves_to_metadata(url: str) -> bool:
    """True when the URL's host resolves to a link-local (169.254.0.0/16)
    address — covers integer spellings like http://2852039166/ that the
    literal-text guard can't see (getaddrinfo maps them to 169.254.169.254)."""
    try:
        host = (urlsplit(url).hostname or "").strip("[]")
        if not host:
            return False
        for info in socket.getaddrinfo(host, None):
            addr = ipaddress.ip_address(str(info[4][0]).split("%")[0])
            if addr.version == 4 and addr.is_link_local:
                return True
            if addr.version == 6 and (
                    addr.is_link_local
                    or (addr.ipv4_mapped is not None and addr.ipv4_mapped.is_link_local)):
                return True
    except (socket.gaierror, OSError, ValueError):
        return False
    return False


def is_blocked_url(url: str) -> bool:
    return is_metadata_url(url) or resolves_to_metadata(url)
