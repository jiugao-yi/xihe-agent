"""Packaging-mode detection: source checkout vs PyInstaller frozen bundle.

The shipped ``xihe`` is deliberately ONE bundle (see ``scripts/build-cli.sh``):
the same executable serves ``chat`` / ``serve`` / ``gateway`` / ``cron``, because
``gateway/cli/client.py`` falls back to ``ensure_serve`` when no endpoint is up —
a client that can start a server must carry the server runtime. That decision
makes "am I frozen?" a runtime fact with user-visible consequences, not a build
detail:

Advice that is correct in a source checkout (``pip install ...``) is a dead end
inside the bundle, where there is no writable site-packages the user can reach.
Capability hints therefore compose :func:`pip_hint` instead of hard-coding a pip
command, so the same sentence stays true in both modes.
"""

import sys
from typing import Optional


def is_frozen() -> bool:
    """True when running from a PyInstaller bundle (onedir or onefile)."""
    return bool(getattr(sys, "frozen", False))


def bundle_root() -> Optional[str]:
    """The extraction/resource root of a frozen build, ``None`` from source."""
    if not is_frozen():
        return None
    return getattr(sys, "_MEIPASS", None)


def pip_hint(package: str, *, extra: str = "", note: str = "") -> str:
    """The remedy clause for a missing optional dependency.

    Returns only the clause (no leading sentence), so callers keep their own
    wording and language::

        "No browser available. " + pip_hint("playwright", extra="playwright install chromium")

    ``extra`` is the follow-up command after a successful pip install;
    ``note`` is an optional parenthetical about the degraded path.
    """
    suffix = f"（{note}）" if note else ""
    if is_frozen():
        follow = f" && {extra}" if extra else ""
        return (
            f"打包版未内置 {package}，且无法在可执行体内 pip 补装；"
            f"请改用源码安装（pip install -e .{follow}）{suffix}"
        )
    install = f"pip install {package}" + (f" && {extra}" if extra else "")
    return f"{install}{suffix}"
