"""SharedContext — the mode-agnostic application assembly all three run modes
(chat / gateway / serve) build on: one SQLite connection, one auxiliary LLM
client, one compressor, one shared main-model client, one tool registry load,
and the main-agent roster from config.

Lives in core (not app/) because the modes construct it themselves inside
run_chat / run_gateway / run_serve — it must sit BELOW the mode layer, never
inside the launcher."""

from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from core.agent import XiheAgent
    from core.agent.auxiliary_client import AuxiliaryClient
    from core.agent.compressor import ContextCompressor
    from core.session import SessionDB

from core.session import get_db


class SharedContext:
    """Heavy state shared across per-message XiheAgent instances in gateway mode.

    Creating a new XiheAgent per message is cheap — the expensive objects
    (SQLite connection, auxiliary LLM client, context compressor) are reused.
    """

    db: "SessionDB"
    aux: "AuxiliaryClient"
    compressor: "ContextCompressor"
    llm_client: Optional[object]
    main_toolsets: list | set | None
    main_skills: list | set | None  # None = "*" unrestricted; XiheAgent widens to set

    def __init__(self, config: dict):
        from core.agent import XiheAgent
        from core.agent.auxiliary_client import AuxiliaryClient
        from core.agent.compressor import ContextCompressor

        self.config = config
        from core.agent.mock_client import mock_enabled
        # Mock mode cuts aux off the network on purpose: with the dummy
        # credentials a mock instance config carries, a real aux client would
        # burn a network timeout on every compression/title/vision call.
        self.aux = AuxiliaryClient(
            base_url=config.get("base_url"),
            api_key=None if mock_enabled(config) else config.get("api_key"),
            model=config.get("model"),
            config=config,
        )
        context_length = XiheAgent._get_context_length_static(config, config.get("model"))
        self.compressor = ContextCompressor(
            context_length=context_length,
            threshold_percent=config.get("compression_threshold", 0.75),
            aux=self.aux,
        )
        # Shared main-model client: per-message agents otherwise each pay a
        # fresh httpx pool (TCP+TLS handshake) on their first call. Built only
        # when a key is configured — an empty key must keep failing at agent
        # creation (serve translates that to its onboarding error), not crash
        # SharedContext startup. httpx.Client is thread-safe, so one instance
        # serves all concurrent turns.
        self.llm_client = None
        from core.agent.mock_client import MockChatClient, mock_enabled
        if mock_enabled(config):
            self.llm_client = MockChatClient(config)
        elif config.get("api_key"):
            import httpx
            from openai import OpenAI
            from core.support.llm_payload_log import llm_http_client
            self.llm_client = OpenAI(
                api_key=config.get("api_key"),
                base_url=config.get("base_url"),
                timeout=httpx.Timeout(120.0, connect=10.0),
                http_client=llm_http_client(httpx.Timeout(120.0, connect=10.0)),
            )

        from tools import image_generation_tool, tts_tool
        from core.agent import vision as core_vision
        core_vision.set_auxiliary(self.aux)
        image_generation_tool.set_auxiliary(self.aux)
        tts_tool.set_auxiliary(self.aux)


        # Main-agent roster from config.yaml top-level keys (toolsets/skills),
        # resolved by the same resolve_roster specialists use. Absent → no
        # tools (warning). Cron/command agents keep the full set. Store mounts
        # union in here, so a desktop mount takes effect on the next start.
        from core.toolsets import resolve_roster
        from core.services.store import merge_mounts
        self.main_toolsets, self.main_skills = merge_mounts(
            "main", *resolve_roster(config, where="config.yaml"))

    def create_agent(self, enabled_toolsets: Optional[list[str]] = None,
                     cwd: Optional[str] = None,
                     skills_allowed: Optional[set] = None) -> "XiheAgent":
        """Create a fresh XiheAgent sharing this context.

        No args → unrestricted agent (cron jobs, slash-command context); the
        main chat agent passes main_toolsets/main_skills explicitly.
        """
        from core.agent import XiheAgent
        return XiheAgent(
            self.config,
            shared_aux=self.aux,
            shared_compressor=self.compressor,
            llm_client=self.llm_client,
            enabled_toolsets=enabled_toolsets,
            skills_allowed=skills_allowed,
            cwd=cwd,
        )


def bootstrap_process(ctx: "SharedContext", adapter: Optional[object] = None,
                      start_scheduler: bool = True) -> None:
    """Process-level composition root — every mode entrypoint calls this
    once, explicitly (SharedContext construction is side-effect-free, so
    tests can build one without spawning threads).

    Order: static tool registry → background MCP discovery → specialist
    dispatch tools → cron (agent factory + scheduler). The scheduler's file
    lock keeps a gateway and a serve on one agent_home from double-firing
    jobs; the loser just lists. All imports function-level: none of this may
    fire at core import time (before the api_key gate has its say).
    """
    from tools import load_all_tools, start_mcp_discovery
    load_all_tools()
    start_mcp_discovery()
    from tools.specialist_agent_tool import sync_specialist_agent_tools
    sync_specialist_agent_tools()

    from core.services.scheduler import (
        set_agent_factory, set_platform_adapter, set_scheduler_allowed,
        start_scheduler,
    )
    set_agent_factory(ctx.create_agent)
    # start_scheduler=False for entrypoints that must NOT run the recurring
    # loop: `xihe cron run` bootstraps only for the agent factory — its loop
    # thread would re-fire the inline job (or unrelated due jobs) in a
    # process that dies mid-turn when cmd_cron returns. The flag also gates
    # the cronjob tool's check_fn auto-restart.
    set_scheduler_allowed(start_scheduler)
    if start_scheduler:
        start_scheduler()
    if adapter is not None:
        set_platform_adapter(adapter)
