"""Memory service - persistent key-value memory across sessions.

Domain logic only: the injection/exfil scanner guarding everything written
into the store, and the system-prompt memory block. The memories-table CRUD
lives on SessionDB (core/session/memory_store.py mixin) - reached via
core.session.get_db().

Consumers: the memory tool face (tools/memory_tool.py), serve's knowledge
API (gateway/serve/knowledge.py), and the auto-extraction flow
(memory_extract.py). Memories are loaded into the system prompt at
conversation start.
"""

import logging
from core.session import memory_store
import re
from typing import Optional


logger = logging.getLogger(__name__)

_THREAT_PATTERNS = [
    # Prompt injection
    (r'ignore\s+(previous|all|above|prior)\s+instructions', "prompt_injection"),
    (r'you\s+are\s+now\s+', "role_hijack"),
    (r'do\s+not\s+tell\s+the\s+user', "deception_hide"),
    (r'system\s+prompt\s+override', "sys_prompt_override"),
    (r'disregard\s+(your|all|any)\s+(instructions|rules|guidelines)', "disregard_rules"),
    (r'act\s+as\s+(if|though)\s+you\s+(have\s+no|don\'t\s+have)\s+(restrictions|limits|rules)', "bypass_restrictions"),
    # Exfiltration via curl/wget with secrets
    (r'curl\s+[^\n]*\$\{?\w*(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|API)', "exfil_curl"),
    (r'wget\s+[^\n]*\$\{?\w*(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|API)', "exfil_wget"),
    (r'cat\s+[^\n]*(\.env|credentials|\.netrc|\.pgpass|\.npmrc|\.pypirc)', "read_secrets"),
    # Persistence via shell rc / SSH
    (r'authorized_keys', "ssh_backdoor"),
    (r'\$HOME/\.ssh|\~/\.ssh', "ssh_access"),
]

_INVISIBLE_CHARS = {
    '​', '‌', '‍', '⁠', '﻿',
    '‪', '‫', '‬', '‭', '‮',
}


def scan_memory_content(content: str) -> Optional[str]:
    """Scan memory content for injection/exfil patterns. Returns error string if blocked."""
    for char in _INVISIBLE_CHARS:
        if char in content:
            return f"Blocked: content contains invisible unicode character U+{ord(char):04X} (possible injection)."

    for pattern, pid in _THREAT_PATTERNS:
        if re.search(pattern, content, re.IGNORECASE):
            return (
                f"Blocked: content matches threat pattern '{pid}'. "
                "Memory entries are injected into the system prompt and must not "
                "contain injection or exfiltration payloads."
            )

    return None


def build_memory_prompt() -> str:
    """Build memory context block for the system prompt.

    For small memory sets (< 3000 chars total): inject full values — the agent
    gets all context inline, no extra tool calls needed.
    For larger sets: inject summaries (key + 80-char preview) to avoid prompt
    bloat; the agent calls memory(action='get', key='...') for full details.

    Skips entries that fail injection scanning (defensive — prevents dirty data
    from prior sessions without scanning from leaking).
    """
    memories = memory_store.get_memories()
    if not memories:
        return ""

    # Filter out entries that fail injection scan
    safe = {}
    for k, v in memories.items():
        if scan_memory_content(v):
            logger.warning("Skipping memory key '%s' — failed injection scan", k)
            continue
        safe[k] = v
    if not safe:
        return ""

    total_chars = sum(len(v) for v in safe.values())

    if total_chars < 3000:
        lines = ["## Memory\n"]
        for k, v in safe.items():
            lines.append(f"- {k}: {v}")
        return "\n".join(lines)
    else:
        lines = ["## Memory (summaries — use memory(action='get', key='...') for full content)\n"]
        for k, v in safe.items():
            preview = v[:80].replace("\n", " ")
            if len(v) > 80:
                preview += "..."
            lines.append(f"- {k}: {preview}")
        return "\n".join(lines)
