"""Session search tool — search across historical conversation transcripts."""

import logging
from core.session import fts

from tools import registry, tool_error, tool_result

logger = logging.getLogger(__name__)


def _session_search(args: dict, **kw) -> str:
    query = args.get("query", "")
    if not query:
        return tool_error("query is required")
    limit = int(args.get("limit", 5))

    results = fts.search(query, limit=limit)
    if not results:
        return tool_result(results=[], message="No matching sessions found")

    return tool_result(results=results, count=len(results))


registry.register(
    name="session_search",
    schema={
        "type": "function",
        "function": {
            "name": "session_search",
            "description": (
                "Search past conversation sessions for relevant context. "
                "Use when the user references something from a previous conversation."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query"},
                    "limit": {"type": "integer", "description": "Max results (default: 5)"},
                },
                "required": ["query"],
            },
        },
    },
    handler=lambda args, **kw: _session_search(args, **kw),
    toolset="memory",
    read_only=True,
)
