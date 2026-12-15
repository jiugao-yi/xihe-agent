"""Path resolution against the invoking agent's working directory.

Centralised here so every tool resolves user-supplied relative paths the same
way, instead of each handler calling ``Path(path).expanduser().resolve()``
(which silently uses the *process* cwd). The registry's ``dispatch`` rewrites
declared path params via :func:`resolve_path` before a tool's handler runs, and
``terminal`` / ``delegate`` reuse :func:`agent_base_dir` directly.

NOTE: cwd is a *default base for relative paths*, NOT a sandbox. Absolute paths
pass through unchanged — the model can still address any directory with an
absolute path. Sandboxing (confining tools to the workspace) is a separate,
later concern.

The unbound fallback is AGENT_HOME/default_workspace — a stable, configured
location. It must NEVER be the process cwd: serve is spawned by whichever
endpoint starts first, so its process cwd is an accident, not a decision.
"""

import logging
import os
from pathlib import Path
from typing import Any, Optional, Union

logger = logging.getLogger(__name__)


_DEFAULT_DIR: "Path | None" = None   # memoized — the mkdir must not run on
                                     # every read-side agent_base_dir call


def default_workspace_dir() -> Path:
    """Where unbound conversations resolve relative paths (see module NOTE)."""
    global _DEFAULT_DIR
    if _DEFAULT_DIR is not None:
        return _DEFAULT_DIR
    from core.config import AGENT_HOME
    path = AGENT_HOME / "default_workspace"
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        # memoize the failure fallback too — agent_base_dir is a hot path;
        # re-trying mkdir (and re-warning) per call would flood logs
        logger.warning("default workspace dir unusable: %s", path, exc_info=True)
        _DEFAULT_DIR = Path.home()
        return _DEFAULT_DIR
    _DEFAULT_DIR = path
    return path


def agent_base_dir(parent_agent: Optional[Any]) -> Path:
    """Absolute working directory for *parent_agent*.

    ``parent_agent.cwd`` is the real source — set by ``XiheAgent`` from the
    cwd threaded through serve (the conversation's workspace binding).
    No agent / no cwd → :func:`default_workspace_dir`.
    """
    candidates = []
    if parent_agent is not None:
        candidates.append(getattr(parent_agent, "cwd", None))
    for candidate in candidates:
        if not candidate:
            continue
        try:
            p = Path(os.path.expanduser(str(candidate))).resolve()
        except Exception:
            continue
        if p.is_absolute():
            return p
    return default_workspace_dir()


def child_cwd_hint(parent_agent: Optional[Any]) -> Optional[str]:
    """CWD a child/specialist agent should run in: agent_base_dir plus an
    is_dir() guard, so a child never inherits a non-existent directory."""
    base = agent_base_dir(parent_agent)
    return str(base) if base.is_dir() else None


def resolve_path(path: Union[str, os.PathLike],
                 parent_agent: Optional[Any]) -> Path:
    """Resolve a user-supplied path against the agent's working directory.

    * Absolute paths pass through unchanged (cwd is a default base, not a
      sandbox).
    * Relative paths resolve against :func:`agent_base_dir`.
    """
    p = Path(str(path)).expanduser()
    if p.is_absolute():
        return p
    return (agent_base_dir(parent_agent) / p).resolve()


def session_artifacts_dir(session_key: str, family: str) -> Path:
    """Per-conversation artifact directory under AGENT_HOME.

    Conversation-scoped outputs (rendered charts, tool screenshots, scratch
    work) live under ``AGENT_HOME/<family>/<key tail>/`` so a conversation's
    artifacts are addressable as a unit. The tail is the conv_id/chat_id
    segment of the session key — stable across turns and resets (the full
    key is NOT used: its colons are illegal in Windows path names).

    ``family`` is the tool family dir (charts / screenshots / scratch).
    Falls back to ``<family>/_unbound/`` when no key is set (slash-command
    agents, cron jobs).
    """
    from core.config import AGENT_HOME
    key = (session_key or "").strip()
    tail = key.rsplit(":", 1)[-1] if ":" in key else key
    if not tail or ":" in tail or not tail.replace("-", "").replace("_", "").isalnum():
        tail = "_unbound"
    d = Path(AGENT_HOME) / family / tail
    d.mkdir(parents=True, exist_ok=True)
    return d

