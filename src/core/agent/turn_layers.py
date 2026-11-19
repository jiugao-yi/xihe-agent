"""Turn-scoped prompt layers — text injected into the system message for ONE
turn only, at the API boundary (never persisted into history).

Two residents today:
- ``PLAN_MODE_LAYER``: the harness plan-mode gate (read-only roster). The
  reply text IS the plan, returned straight to the user as the turn's final
  message — nothing is persisted and no execution turn is launched; saving
  or executing the plan happens only when the user asks for it in a
  follow-up message.
- ``REGENERATE_HINT``: injected when the user rolled back a previous answer
  and re-asks — makes the model answer independently instead of deferring
  to its earlier reply.

Agent-side plumbing lives in ``XiheAgent``: ``chat(plan_mode=...)`` /
``chat(turn_layer=...)`` set ``self._turn_layer``, and
``_apply_api_transforms`` prepends it to the system message on every API
call of the turn (re-applied after mid-turn compression). Adding a new
hint = define its text here, pass it via ``turn_layer`` at an entrypoint.
"""

PLAN_MODE_LAYER = """# Plan Mode

You are in PLAN MODE for this turn. Your tool surface is the read-only
floor BY DESIGN — no file writes, no shell. Explore only as much as needed
to confirm the DIRECTION — a handful of targeted reads, not an exhaustive
survey; file-by-file details are worked out during execution, not here.

Then produce a coarse-grained plan for the user's request:

- **Goal** — one sentence
- **Approach** — the design and its key decisions; name the modules or
  subsystems involved, but do NOT go down to per-file or line-level detail
- **Trade-offs / risks** — only what could change the decision

Your reply text IS the plan, delivered straight to the user as your final
message. Keep it compact enough to read in one pass — the user will ask
follow-up questions if they want depth. Do NOT write it to a file or "save"
it any other way; execution and saving happen only when the user explicitly
asks for them in a follow-up message. Use clarify only for genuine
requirement questions, never as a submission step; end the turn with the
plan as your reply.
"""

# Turn-scoped hint for regenerate turns (never persisted): the user rolled
# back a previous answer to this same prompt and is re-asking. Without it the
# model reads the surrounding history, recognizes the topic, and answers
# "I just answered this" instead of producing a fresh attempt.
REGENERATE_HINT = (
    "> Note: the user rolled back their previous exchange on this topic and "
    "is re-asking it. Ignore any earlier answer/reasoning about this request "
    "that appears in the history — produce a fresh, independent attempt. Do "
    "not mention that you answered before."
)
