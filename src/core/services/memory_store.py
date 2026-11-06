"""Memory store — persistent key-value memory across sessions.

Substrate for the memory subsystem: the memories.json file, its two-layer
lock (thread + cross-process), the injection/exfil scanner that guards
everything written into the store, and the system-prompt memory block.

Consumers: the memory tool face (tools/memory_tool.py), serve's knowledge
API (gateway/serve/knowledge.py), and the auto-extraction flow
(memory_extract.py). Memories are loaded into the system prompt at
conversation start.
"""

import json
import logging
import os
import re
import shutil
import threading
from typing import Optional, Tuple

from core.config import AGENT_HOME
from core.support.process_lock import CrossProcessLock

logger = logging.getLogger(__name__)

MEMORIES_FILE = AGENT_HOME / "memories.json"
# save/delete 是跨进程 load-modify-save：serve/gateway/CLI 共享一个
# AGENT_HOME 时必须串行。threading.Lock 先挡同进程（CrossProcessLock 同进程
# 两个 handle 也互斥，裸用会自等到超时）；读路径不进锁，靠 save_memories
# 的原子 replace 保证读者只见完整文件。
_MEMORY_LOCK = threading.Lock()
_MEMORY_CROSS_LOCK = AGENT_HOME / "memories.lock"
# Module constant so tests can shorten the contended-timeout wait without
# losing the "contention degrades to controlled error" coverage.
_CROSS_LOCK_TIMEOUT = 10.0


def with_memory_lock(fn):
    """Run fn() inside the two-layer memory lock. Raises TimeoutError on
    cross-process contention (>10s) — the caller maps it to its own error
    surface (tool_error for the tool face, skip+log for extraction)."""
    try:
        with _MEMORY_LOCK, CrossProcessLock(_MEMORY_CROSS_LOCK, timeout=_CROSS_LOCK_TIMEOUT):
            return fn()
    except TimeoutError:
        logger.warning("memory cross-process lock contention (>10s)")
        raise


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


def load_memories_checked() -> Tuple[dict, Optional[str]]:
    """Load memories, surfacing corruption instead of hiding it.

    Returns (data, error): a parse failure yields ({}, message) so write
    callers can refuse to clobber a corrupt store ({} + one save would
    silently wipe every memory).
    """
    if not MEMORIES_FILE.exists():
        return {}, None
    try:
        data = json.loads(MEMORIES_FILE.read_text(encoding="utf-8"))
        return (data if isinstance(data, dict) else {}, None)
    except Exception as e:
        return {}, f"memories.json 解析失败: {e}"


def load_memories() -> dict:
    return load_memories_checked()[0]


def save_memories(data: dict):
    MEMORIES_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = MEMORIES_FILE.parent / (MEMORIES_FILE.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, MEMORIES_FILE)


def backup_memories():
    if MEMORIES_FILE.exists():
        # name + ".bak", not with_suffix — "memories.json".with_suffix() is a trap
        shutil.copy2(MEMORIES_FILE, MEMORIES_FILE.parent / (MEMORIES_FILE.name + ".bak"))


def upsert_key(key: str, value: str) -> None:
    """Locked load-modify-save of one key. Raises TimeoutError on contention."""
    def _tx():
        memories = load_memories()
        memories[key] = value
        save_memories(memories)
    with_memory_lock(_tx)


def delete_key(key: str) -> bool:
    """Locked delete. Returns True when the key existed. Raises TimeoutError."""
    def _tx():
        memories = load_memories()
        if key not in memories:
            return False
        del memories[key]
        save_memories(memories)
        return True
    return with_memory_lock(_tx)


def build_memory_prompt() -> str:
    """Build memory context block for the system prompt.

    For small memory sets (< 3000 chars total): inject full values — the agent
    gets all context inline, no extra tool calls needed.
    For larger sets: inject summaries (key + 80-char preview) to avoid prompt
    bloat; the agent calls memory(action='get', key='...') for full details.

    Skips entries that fail injection scanning (defensive — prevents dirty data
    from prior sessions without scanning from leaking).
    """
    memories = load_memories()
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
