"""Dedicated LLM payload log — one rotating file recording request/response.

Recording follows the unified ``logging.level`` config key (see
core.logging_config.configured_level): debug records every call (request +
status; failures also carry the response body), info records failed calls
only, warning (default/unset) records nothing.

File: AGENT_HOME/llm-payload.log, single writer per file (same convention as
the per-entrypoint logs; two xihe processes on one AGENT_HOME may interleave
at rollover — accepted). Authorization headers are never written. 2xx bodies
are NOT read: the hook fires before the SDK consumes the body, and buffering
an SSE stream stalls streaming — error bodies are tiny and safe to read.
"""

import json
import logging
import threading
from logging.handlers import RotatingFileHandler

import httpx

from core.config import AGENT_HOME
from core.logging_config import configured_level

_PAYLOAD_FILE = AGENT_HOME / "llm-payload.log"
# Bodies carry the full conversation history — cap per side and mark cuts.
_REQUEST_LIMIT = 100_000
_RESPONSE_LIMIT = 20_000
_MAX_BYTES = 20 * 1024 * 1024

logger = logging.getLogger(__name__)
_lock = threading.Lock()
_payload_logger: logging.Logger | None = None


def _get_payload_logger() -> logging.Logger:
    global _payload_logger
    with _lock:
        if _payload_logger is None:
            lg = logging.getLogger("llm.payload")
            lg.setLevel(logging.DEBUG)
            lg.propagate = False  # payloads must not leak into the main logs
            handler = RotatingFileHandler(_PAYLOAD_FILE, encoding="utf-8",
                                          maxBytes=_MAX_BYTES, backupCount=2,
                                          delay=True)
            handler.setFormatter(logging.Formatter(
                "%(asctime)s %(levelname)s %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S"))
            lg.addHandler(handler)
            _payload_logger = lg
        return _payload_logger


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n...(truncated, total {len(text)} chars)"


def _on_response(response: httpx.Response) -> None:
    """httpx response hook — records the call when logging.level says so."""
    try:
        lvl = configured_level()
        if lvl is None or lvl > logging.INFO:
            return  # warning 及以上：不记报文
        failed = response.status_code >= 400
        if not failed and lvl > logging.DEBUG:
            return  # info：只记失败调用；debug：全记
        request = response.request
        header = f"{response.status_code} {request.method} {request.url}"
        body = request.content.decode("utf-8", errors="replace") if request.content else ""
        try:
            meta = json.loads(body)
            header += f" model={meta.get('model')}"
            if meta.get("stream"):
                header += " stream=true (2xx response body is SSE, not recorded)"
        except Exception:
            pass
        parts = [header, "--- request ---", _clip(body, _REQUEST_LIMIT)]
        if failed:
            response.read()  # error bodies are tiny; never read() 2xx (SSE)
            parts += ["--- response ---", _clip(response.text, _RESPONSE_LIMIT)]
        rec = _get_payload_logger()
        if failed:
            rec.error("\n".join(parts))
            logger.warning("LLM API call failed (%s -> %s), payload logged to %s",
                           request.url, response.status_code, _PAYLOAD_FILE)
        else:
            rec.info("\n".join(parts))
    except Exception:
        logger.warning("LLM payload logging failed", exc_info=True)


def llm_http_client(timeout: httpx.Timeout) -> httpx.Client:
    """Build the httpx.Client the OpenAI SDK should use, with the payload hook."""
    return httpx.Client(timeout=timeout, event_hooks={"response": [_on_response]})
