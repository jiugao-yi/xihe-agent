"""Memory tool face — read/write faces over the core memory store.

Schemas + thin handlers only; the store (file, locks, injection scan) and
the auto-extraction flow live in core/services (memory_store.py /
memory_extract.py).
"""

import json
import logging

from tools import registry, tool_error, tool_result
from core.services import memory_store

logger = logging.getLogger(__name__)


def _check_memory() -> bool:
    return True


def _memory_read(args: dict, **kw) -> str:
    action = args.get("action", "list")
    key = args.get("key", "")
    memories = memory_store.load_memories()

    if action == "get":
        if not key:
            return tool_error("key is required for get")
        val = memories.get(key)
        if val is None:
            return tool_error(f"Key not found: {key}")
        return tool_result(key=key, value=val)

    elif action == "list":
        return tool_result(memories=memories, count=len(memories))

    elif action == "search":
        query = args.get("query", key).lower()
        if not query:
            return tool_error("query or key is required for search")
        results = {k: v for k, v in memories.items() if query in k.lower() or query in str(v).lower()}
        return tool_result(results=results, count=len(results))

    else:
        return tool_error(f"Unknown action: {action}. Use: get, list, search (save/delete: memory_manage)")


def _memory_manage(args: dict, **kw) -> str:
    action = args.get("action", "")
    key = args.get("key", "")
    value = args.get("value", "")

    if action == "save":
        if not key:
            return tool_error("key is required for save")
        scan_error = memory_store.scan_memory_content(value)
        if scan_error:
            return tool_error(scan_error)
        try:
            memory_store.upsert_key(key, value)
        except TimeoutError:
            return tool_error("memory 文件正被其他 xihe 进程占用，请稍后重试")
        logger.info("Memory saved: %s", key)
        return tool_result(success=True, action="save", key=key)

    elif action == "delete":
        if not key:
            return tool_error("key is required for delete")
        try:
            existed = memory_store.delete_key(key)
        except TimeoutError:
            return tool_error("memory 文件正被其他 xihe 进程占用，请稍后重试")
        if not existed:
            return tool_error(f"Key not found: {key}")
        return tool_result(success=True, action="delete", key=key)

    else:
        return tool_error(f"Unknown action: {action}. Use: save, delete (reads: memory)")


registry.register(
    name="memory",
    schema={
        "type": "function",
        "function": {
            "name": "memory",
            "description": (
                "Read persistent memory across sessions — user preferences, environment "
                "details, tool quirks, durable facts. Memory is loaded every session. "
                "Read-only (get/list/search); saving and deleting go through memory_manage."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["get", "list", "search"],
                        "description": "Action to perform (default: list)",
                    },
                    "key": {"type": "string", "description": "Memory key"},
                    "query": {"type": "string", "description": "Search query (for search action)"},
                },
                "required": ["action"],
            },
        },
    },
    handler=lambda args, **kw: _memory_read(args, **kw),
    check_fn=_check_memory,
    read_only=True,
    toolset="base",
)

registry.register(
    name="memory_manage",
    schema={
        "type": "function",
        "function": {
            "name": "memory_manage",
            "description": (
                "Write persistent memory: save durable facts (preferences, conventions, "
                "tool quirks) with memory_manage(action='save'), or delete stale entries. "
                "Do NOT save task progress or temporary state."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["save", "delete"],
                        "description": "Action to perform",
                    },
                    "key": {"type": "string", "description": "Memory key"},
                    "value": {"type": "string", "description": "Value to save (for save action)"},
                },
                "required": ["action"],
            },
        },
    },
    handler=lambda args, **kw: _memory_manage(args, **kw),
    check_fn=_check_memory,
    toolset="memory",
)
