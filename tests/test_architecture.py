"""Architecture guardrails — invariants the codebase must not regress.

- Core must not import tools at module level: importing a tool module
  registers it (side effect), so a module-level import in core would fire
  registration during any core import, breaking the bootstrap order
  (load_all_tools is called explicitly by entrypoints).
"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
CORE = SRC / "core"


def _module_level_imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    mods = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            mods += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            mods.append(node.module)
    return mods


def test_core_never_imports_tools_at_module_level():
    offenders = []
    for py in CORE.rglob("*.py"):
        for mod in _module_level_imports(py):
            # core.support is the sanctioned tool-package-free seam; anything
            # else touching `tools` at module level is a violation.
            if mod == "tools" or mod.startswith("tools."):
                offenders.append(f"{py.relative_to(SRC)}: import {mod}")
    assert not offenders, "core must not import tools at module level:\n" + \
        "\n".join(offenders)
