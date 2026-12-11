"""One-shot reasoning-field probe: does the gateway model emit CoT fields,
and does the `thinking` parameter toggle them? Non-streaming, tiny budget.
Prints field NAMES only (no content) — the answer is structural, not textual."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from openai import OpenAI  # noqa: E402
from core.config import load_config  # noqa: E402

MODEL = sys.argv[1] if len(sys.argv) > 1 else None

cfg = load_config()
client = OpenAI(api_key=cfg["api_key"], base_url=cfg["base_url"])
model = MODEL or cfg["model"]


def probe(tag: str, extra_body: dict | None) -> None:
    kwargs = {
        "model": model,
        "messages": [{"role": "user", "content": "9.9 和 9.11 哪个大？一句话回答"}],
        "max_tokens": 64,
    }
    if extra_body:
        kwargs["extra_body"] = extra_body
    try:
        r = client.chat.completions.create(**kwargs)
    except Exception as e:
        print(f"[{tag}] call failed: {type(e).__name__}: {str(e)[:120]}")
        return
    msg = r.choices[0].message
    fields = [f for f in ("reasoning_content", "reasoning", "thinking_blocks",
                          "reasoning_details") if getattr(msg, f, None)]
    thinking_keys = []
    for attr in ("thinking_blocks", "reasoning_details"):
        v = getattr(msg, attr, None)
        if v and isinstance(v, list):
            thinking_keys.extend({b.get("type") for b in v if isinstance(b, dict)})
    print(f"[{tag}] model={model}")
    print(f"  reasoning fields present: {fields or 'NONE'}")
    if thinking_keys:
        print(f"  block types: {sorted(set(thinking_keys))}")
    extra = getattr(r, 'model_extra', {}) or {}
    resp_level = [k for k in extra if 'think' in k.lower() or 'reason' in k.lower()]
    if resp_level:
        print(f"  response-level keys: {resp_level}")
    usage = getattr(r, "usage", None)
    if usage and getattr(usage, "completion_tokens_details", None):
        det = usage.completion_tokens_details
        rt = getattr(det, "reasoning_tokens", None)
        if rt:
            print(f"  usage.reasoning_tokens: {rt}")


probe("default", None)
probe("thinking=disabled", {"thinking": {"type": "disabled"}})
