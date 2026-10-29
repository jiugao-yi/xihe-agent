"""Shared skills index scanning — used by both prompts.py (system prompt)
and skills_tool.py (skills_list/skill_view tools)."""

from pathlib import Path
from typing import Optional

from core.config import AGENT_HOME

# Bundled skills live next to the tools package, not in core/
BUNDLED_SKILLS_DIR = Path(__file__).parent.parent.parent / "skills"
USER_SKILLS_DIR = AGENT_HOME / "skills"

_EXCLUDED = {".git", "__pycache__"}


def parse_skill_frontmatter(content: str) -> tuple[str, str]:
    """Extract (name, description) from SKILL.md frontmatter.

    Falls back to directory name and first body line if YAML parse fails.
    """
    name, description = "", ""

    if content.startswith("---"):
        end = content.find("\n---", 3)
        if end != -1:
            fm_text = content[3:end].strip()
            try:
                import yaml
                fm = yaml.safe_load(fm_text) or {}
                if isinstance(fm, dict):
                    name = str(fm.get("name", "")).strip()
                    description = str(fm.get("description", "")).strip()
            except ImportError:
                for line in fm_text.split("\n"):
                    if line.startswith("name:"):
                        name = line.split(":", 1)[1].strip().strip('"').strip("'")
                    elif line.startswith("description:"):
                        description = line.split(":", 1)[1].strip().strip('"').strip("'")

    if not description:
        body_start = content.find("\n---", 3) + 4 if content.startswith("---") else 0
        body = content[body_start:].strip()
        for line in body.split("\n"):
            line = line.strip()
            if line and not line.startswith("#"):
                description = line
                break

    return name, description


def scan_skills_index() -> dict[str, list[tuple[str, str]]]:
    """Scan skill directories. Returns {category: [(name, description), ...]}.

    User skills override bundled skills with the same name.
    """
    skills_by_category: dict[str, list[tuple[str, str]]] = {}
    seen_names: set[str] = set()

    for skills_dir in (BUNDLED_SKILLS_DIR, USER_SKILLS_DIR):
        if not skills_dir.exists():
            continue
        for skill_md in skills_dir.rglob("SKILL.md"):
            if any(p in _EXCLUDED for p in skill_md.parts):
                continue
            try:
                content = skill_md.read_text(encoding="utf-8")[:4000]
            except Exception:
                continue

            name, description = parse_skill_frontmatter(content)
            if not name:
                name = skill_md.parent.name

            if name in seen_names:
                continue
            seen_names.add(name)

            try:
                rel = skill_md.relative_to(skills_dir)
                parts = rel.parts
                category = parts[0] if len(parts) >= 3 else "general"
            except ValueError:
                category = "general"

            if len(description) > 200:
                description = description[:197] + "..."

            skills_by_category.setdefault(category, []).append((name, description))

    return skills_by_category


def dir_cache_key(skills_dir: Path) -> Optional[float]:
    """Cheap cache key: max mtime of all SKILL.md files in a skills dir."""
    if not skills_dir.exists():
        return None
    try:
        mtimes = [f.stat().st_mtime for f in skills_dir.rglob("SKILL.md")]
        return max(mtimes) if mtimes else 0.0
    except Exception:
        return None
