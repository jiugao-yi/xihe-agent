"""Cross-layer plumbing with no tool-package dependencies:
approval gate, interrupts, log redaction, tool-result side-store, path
rewriting, process utils, sanitized subprocess env, URL guard, browser env.
Everything here may be imported at module level from anywhere — it is the
bottom of the DAG. Third-party imports must be optional/guarded
(browser_env's playwright probe is); capability machinery with heavier
dependencies lives in its own layer (e.g. core/agent/vision)."""
