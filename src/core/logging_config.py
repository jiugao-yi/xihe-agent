"""Logging configuration — console + optional file, with customizable format."""

import logging
import sys
from pathlib import Path
from typing import Optional, Union

from core.config import AGENT_HOME, load_config

CONSOLE_FORMAT = "%(asctime)s [%(name)s] %(levelname)s: %(message)s"
FILE_FORMAT = "%(asctime)s [%(name)s] %(levelname)s: %(message)s"
DATE_FORMAT = "%H:%M:%S"

_LEVEL_NAMES = {"debug": logging.DEBUG, "info": logging.INFO,
                "warning": logging.WARNING, "error": logging.ERROR}


def configured_level() -> Optional[int]:
    """The unified ``logging.level`` config key as a python level, or None.

    None (unset / unrecognized) means "not configured" — each entrypoint keeps
    its own defaults and payload recording stays off. Read live by callers
    (load_config is cached); setup_logging applies it at startup, the LLM
    payload hook applies it per call.
    """
    cfg = load_config().get("logging") or {}
    return _LEVEL_NAMES.get(str(cfg.get("level", "")).strip().lower())


def setup_logging(level: int = logging.WARNING, also_file: bool = False,
                  log_file: Optional[Union[str, Path]] = None,
                  file_level: Optional[int] = None) -> None:
    """Configure logging — always works regardless of call order.

    A ``logging.level`` key in config.yaml (debug|info|warning|error) overrides
    both console and file levels for every entrypoint — the one unified knob;
    unset keeps each entrypoint's own defaults.

    Args:
        level: Console (and default) log level.
        also_file: Also write to a log file.
        log_file: Custom log file path. Defaults to ~/.xihe-agent/<entrypoint
            log> — each entrypoint passes its own name (serve → agent-serve.log,
            gateway → agent-gateway.log, CLI → cli.log): one writer per file
            keeps RotatingFileHandler's rename-rollover single-process-safe
            (shared-file rollover deadlocks on Windows, WinError 32).
        file_level: File-handler level (defaults to ``level``). Set lower than
            ``level`` (e.g. INFO with level=WARNING) to capture detail in the
            file while keeping the console quiet — root is lowered to the more
            verbose of the two so records still reach the handlers.
    """
    cfg_level = configured_level()
    if cfg_level is not None:
        level = file_level = cfg_level
    file_level = file_level or level
    root = logging.getLogger()
    root.setLevel(min(level, file_level))  # don't drop records before handlers
    root.handlers.clear()

    console = logging.StreamHandler(sys.stderr)
    console.setLevel(level)
    console.setFormatter(logging.Formatter(CONSOLE_FORMAT, datefmt=DATE_FORMAT))
    root.addHandler(console)

    if also_file:
        path = Path(log_file) if log_file else AGENT_HOME / "agent.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        # Rotating, not bare: gateway/serve log every tool call at INFO
        # and run for weeks — unbounded log growth once ate the disk.
        # Single-writer-per-file by entrypoint (see log_file docstring);
        # two instances of the SAME entrypoint sharing one AGENT_HOME may
        # still interleave at rollover — lost lines beat silent growth.
        # delay=True avoids empty log files on short runs.
        from logging.handlers import RotatingFileHandler
        fh = RotatingFileHandler(path, encoding="utf-8",
                                 maxBytes=10 * 1024 * 1024, backupCount=3,
                                 delay=True)
        fh.setLevel(file_level)
        fh.setFormatter(logging.Formatter(FILE_FORMAT))
        root.addHandler(fh)

    # Silence chatty third-party loggers that flood the log at INFO:
    # - httpx/httpcore: logs EVERY HTTP request (e.g. MCP streamable-http poll
    #   every 30s) — noise, real errors still surface at WARNING+.
    # - mcp.client.*: stream disconnect/reconnect INFO spam.
    # - anyio/openai/urllib3: similar per-request/per-loop INFO noise.
    for noisy in ("httpx", "httpcore", "mcp", "anyio", "openai", "urllib3",
                  "asyncio", "websockets"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
