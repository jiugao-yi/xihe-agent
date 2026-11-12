"""Clarify tool face — schema + thin handler over core.support.interaction
(the ask/wait/route machinery shared with any tool that needs a mid-turn ask,
e.g. ssh_connect's password prompt)."""

from core.support.interaction import ask_clarify, try_resolve_clarify
from tools import registry


def _clarify(question: str = "", options: list = None, reason: str = "",
             multi_select: bool = False, **kw) -> str:
    return ask_clarify(question=question, options=options, reason=reason,
                       multi_select=multi_select, **kw)


registry.register(
    name="clarify",
    schema={
        "type": "function",
        "function": {
            "name": "clarify",
            "description": (
                "Ask the user a clarification or confirmation question mid-turn. "
                "On messaging channels options render as an interactive card — "
                "never claim cards are unavailable. Set multi_select for "
                "pick-which-items questions."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "The clarification question to ask the user"},
                    "options": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Suggested answer options (optional)",
                    },
                    "multi_select": {
                        "type": "boolean",
                        "description": ("Allow multiple options to be selected (answers joined "
                                        "with '；'). Default false — single choice."),
                    },
                    "reason": {"type": "string", "description": "Why clarification is needed (optional)"},
                },
                "required": ["question"],
            },
        },
    },
    handler=lambda args, **kw: _clarify(
        question=args.get("question", ""), options=args.get("options"),
        reason=args.get("reason", ""),
        multi_select=bool(args.get("multi_select")), **kw),
    toolset="communication",
    subagent_blocked=True,
    read_only=True,
)
