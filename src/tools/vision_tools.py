"""Vision tool face — schema + thin handler over core.agent.vision (the
machinery: aux wiring, mime resolution, model fallback, error classification).
"""

from tools import registry


def _vision():
    # Lazy: core/agent/__init__ eagerly imports XiheAgent (openai+httpx) —
    # a module-level import here would drag that into every load_all_tools
    # (and blind xihe doctor to broken installs).
    from core.agent import vision
    return vision


def set_auxiliary(aux):
    """Wire up the auxiliary client for vision calls (SharedContext init)."""
    _vision().set_auxiliary(aux)


def _check_vision() -> bool:
    return _vision().check_vision()


def _vision_analyze(args: dict, **kw) -> str:
    return _vision().analyze_image(args)


registry.register(
    name="vision_analyze",
    schema={
        "type": "function",
        "function": {
            "name": "vision_analyze",
            "description": (
                "Analyze an image using vision AI. Provide an image path or URL "
                "and a question about the image."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "image": {"type": "string", "description": "Image file path or URL"},
                    "prompt": {"type": "string", "description": "Question or instruction about the image (default: describe)"},
                },
                "required": ["image"],
            },
        },
    },
    handler=lambda args, **kw: _vision_analyze(args, **kw),
    path_params=("image",),
    check_fn=_check_vision,
    toolset="media",
    read_only=True,
)
