"""Gateway — platform access endpoints (hub-and-spoke).

One domain per package, dependencies one-way: ``run.py`` is the bridge
process entry (`xihe gateway`); ``bridge.py`` the Bridge base class
(dual-channel serve link, declaration-driven registration); per-platform
bridges (wecom_bridge / feishu_bridge) compose it with their protocol
libraries under ``platforms/``. ``turn_feed.py`` is the bridge-side
delivery degradation (4000-char timeline). ``commands.py`` is the shared
slash-command face (CLI + hub command handling).

The old in-process bot is gone: turns run in serve/ (the hub), turn control
lives in core.agent.turn_control, the serve protocol SDK in
core.protocols.serve_client."""

from gateway.run import run_gateway
