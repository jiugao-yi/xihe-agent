"""Todo tool — task checklist management for the agent.

Storage: the todos table in sessions.db, reached through the todo_store
module (this face never touches the db). Stale rows are swept by
delete_session.
"""

import logging
from core.session import todo_store

from tools import registry, tool_error, tool_result

logger = logging.getLogger(__name__)


def _check_todo() -> bool:
    return True


def _todo(args: dict, **kw) -> str:
    action = args.get("action", "list")
    session_key = (kw.get("context") or {}).get("session_key") or ""
    if action == "list":
        return _list_todos(session_key)
    elif action == "add":
        return _add_todo(session_key, args)
    elif action == "update":
        return _update_todo(session_key, args)
    elif action == "delete":
        return _delete_todo(session_key, args)
    else:
        return tool_error(f"Unknown action: {action}. Use: list, add, update, delete")


def _list_todos(session_key: str) -> str:
    items = todo_store.get_items(session_key)
    return tool_result(items=items, count=len(items))


def _add_todo(session_key: str, args: dict) -> str:
    title = args.get("title", "")
    if not title:
        return tool_error("title is required")
    item = todo_store.add_item(session_key, title,
                                  description=args.get("description", ""),
                                  priority=args.get("priority", "medium"))
    return tool_result(success=True, item=item)


def _update_todo(session_key: str, args: dict) -> str:
    item_id = args.get("id", "")
    if not item_id:
        return tool_error("id is required")
    fields = {}
    if args.get("status"):
        fields["status"] = args["status"]
    for k in ("title", "description", "priority"):
        if k in args:
            fields[k] = args[k]
    if not fields:
        # 无字段可改:回当前态(success)而非误报 not found
        for it in todo_store.get_items(session_key):
            if it["id"] == item_id:
                return tool_result(success=True, item=it,
                                   note="no fields to update")
        return tool_error(f"Item not found: {item_id}")
    item = todo_store.update_item(session_key, item_id, fields)
    if item is None:
        return tool_error(f"Item not found: {item_id}")
    return tool_result(success=True, item=item)


def _delete_todo(session_key: str, args: dict) -> str:
    item_id = args.get("id", "")
    if not item_id:
        return tool_error("id is required")
    if not todo_store.delete_item(session_key, item_id):
        return tool_error(f"Item not found: {item_id}")
    return tool_result(success=True, deleted=item_id)


registry.register(
    name="todo",
    schema={
        "type": "function",
        "function": {
            "name": "todo",
            "description": (
                "Manage task checklists for multi-step tasks. Create the "
                "checklist BEFORE starting (3+ steps). Update only at real "
                "state changes — an item completed, or the plan itself "
                "shifts; do NOT toggle in_progress per micro-step (each todo "
                "call costs a full model iteration). Keep per-step thinking "
                "short — act via tool calls, not extended deliberation. To "
                "continue a stalled task: list todos, do the next pending "
                "item."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "add", "update", "delete"],
                        "description": "Action to perform (default: list)",
                    },
                    "title": {"type": "string", "description": "Item title (for add)"},
                    "description": {"type": "string", "description": "Item description"},
                    "id": {"type": "string", "description": "Item ID (for update/delete)"},
                    "status": {
                        "type": "string",
                        "enum": ["pending", "in_progress", "completed"],
                        "description": "Item status",
                    },
                    "priority": {
                        "type": "string",
                        "enum": ["low", "medium", "high"],
                        "description": "Item priority (default: medium)",
                    },
                },
                "required": ["action"],
            },
        },
    },
    handler=lambda args, **kw: _todo(args, **kw),
    check_fn=_check_todo,
    toolset="base",
)
