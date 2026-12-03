"""Tool-registry contract: entries, the registry singleton, dispatch, and the
JSON result/error envelope every handler returns.

Lives in core (not tools) because both sides depend on it: the agent loop
dispatches through ``registry``, and tool modules register into it at import
time. ``tools/__init__`` re-exports these names so tool modules keep the
short ``from tools import registry, tool_result, tool_error`` form.

Layering rule: core must not import tools at module level — importing a tool
module registers tools (import side effect) and would let the engine reach
plugins before the composition root (core.context) has loaded them.
Function-level delayed imports are the accepted seam; core.support (approval
gate, path rewriting) is the zero-dependency exception that may be imported
at module level from anywhere.
"""

import json
import logging
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set

from core.support.approvals import evaluate, remember_rule
from core.support.paths import agent_base_dir, resolve_path

logger = logging.getLogger(__name__)


class ToolEntry:
    """Metadata for a single registered tool."""

    __slots__ = (
        "name", "toolset", "schema", "handler", "check_fn",
        "requires_env", "is_async", "description",
        "max_result_size_chars", "read_only", "description_modifier",
        "subagent_blocked", "path_params",
    )

    def __init__(self, name: str, toolset: str, schema: dict,
                 handler: Callable, check_fn: Optional[Callable],
                 requires_env: Optional[list], is_async: bool,
                 description: str,
                 max_result_size_chars: int | float | None = None,
                 read_only: bool = False,
                 description_modifier: Optional[Callable[[str, set], str]] = None,
                 subagent_blocked: bool = False,
                 path_params: Iterable[str] = ()) -> None:
        self.name = name
        self.toolset = toolset
        self.schema = schema
        self.handler = handler
        self.check_fn = check_fn
        self.requires_env = requires_env or []
        self.is_async = is_async
        self.description = description or schema.get("description", "")
        self.max_result_size_chars = max_result_size_chars
        # Registration metadata only — the wave dispatcher no longer branches
        # on it (trust mode); kept for schema/UI consumers and future use.
        self.read_only = read_only
        self.description_modifier = description_modifier
        self.subagent_blocked = subagent_blocked
        # Names of args that are filesystem paths relative to the agent's cwd.
        # ``dispatch`` rewrites these (absolute paths pass through; URLs skipped)
        # before the handler runs, so handlers don't each reimplement cwd logic.
        self.path_params = tuple(path_params or ())


class ToolRegistry:
    """Central registry that collects tool schemas + handlers from tool files."""

    def __init__(self):
        self._tools: Dict[str, ToolEntry] = {}
        self._toolset_checks: Dict[str, Callable] = {}
        # Guards _tools/_toolset_checks mutation vs get_schemas iteration —
        # background MCP discovery registers tools while agent turns are
        # already resolving schemas (dict insert during values() iteration
        # raises RuntimeError).
        self._lock = threading.RLock()
        # Bumped on every register/deregister — lets external caches
        # (serve capabilities) detect late-arriving MCP tools cheaply.
        self._version = 0
        # get_schemas result cache — see get_schemas for the key/invalidation.
        self._schemas_cache: Dict[tuple, List[dict]] = {}

    def register(
        self,
        name: str,
        schema: dict,
        handler: Callable,
        check_fn: Optional[Callable] = None,
        toolset: str = "default",
        requires_env: Optional[list[str]] = None,
        is_async: bool = False,
        description: str = "",
        max_result_size_chars: int | float | None = None,
        read_only: bool = False,
        description_modifier: Optional[Callable[[str, set], str]] = None,
        subagent_blocked: bool = False,
        path_params: Iterable[str] = (),
    ) -> None:
        """Register a tool.  Called at module-import time by each tool file.

        Args:
            description_modifier: Optional callback ``fn(base_description, available_tools) -> str``
                that dynamically adjusts the tool description based on which other tools
                are currently available.  *available_tools* is the set of tool names
                that passed their ``check_fn`` in the current ``get_schemas()`` call.
        """
        with self._lock:
            existing = self._tools.get(name)
            if existing and existing.toolset != toolset:
                logger.warning(
                    "Tool name collision: '%s' (toolset '%s') is being "
                    "overwritten by toolset '%s'",
                    name, existing.toolset, toolset,
                )
            self._tools[name] = ToolEntry(
                name=name,
                toolset=toolset,
                schema=schema,
                handler=handler,
                check_fn=check_fn,
                requires_env=requires_env or [],
                is_async=is_async,
                description=description or schema.get("description", ""),
                max_result_size_chars=max_result_size_chars,
                read_only=read_only,
                description_modifier=description_modifier,
                subagent_blocked=subagent_blocked,
                path_params=path_params,
            )
            if check_fn and toolset not in self._toolset_checks:
                self._toolset_checks[toolset] = check_fn
            self._schemas_cache.clear()
            self._version += 1

    def deregister(self, name: str) -> None:
        """Remove a tool from the registry.

        Also cleans up the toolset check if no other tools remain in the
        same toolset.  Used by MCP dynamic tool discovery.
        """
        with self._lock:
            entry = self._tools.pop(name, None)
            if entry is None:
                return
            if entry.toolset in self._toolset_checks and not any(
                e.toolset == entry.toolset for e in self._tools.values()
            ):
                self._toolset_checks.pop(entry.toolset, None)
            self._schemas_cache.clear()
            self._version += 1
        logger.debug("Deregistered tool: %s", name)

    def version(self) -> int:
        """Change counter over register/deregister — external caches key on
        this to notice late-arriving MCP tools without rescanning."""
        return self._version

    # Display-only intent parameter injected into every tool schema: the model
    # states each call's purpose, the agent loop strips it before dispatch —
    # handlers never see it. The distinct name (vs a tool's own semantic
    # `goal` param, e.g. delegate_sub_agent's task description) is the
    # discriminator: injection skips tools that already declare it, and only
    # tool_goal-bearing calls get stripped. Declaring it (vs prompt-only)
    # keeps tool calls legal under schema-validating gateways.
    _GOAL_PARAM = {
        "type": "string",
        "maxLength": 20,
        "description": "一句话(≤20字)说明本次调用的意图，面向用户展示；写清对象与动作"
                       "（如「查Java架构文档」「跑测试定位失败」），不要只写『查询』"
                       "『获取』这类空词；工具本身不读取此字段",
    }

    @classmethod
    def _inject_goal_param(cls, func: dict) -> dict:
        params = func.get("parameters")
        if not isinstance(params, dict):
            return func
        props = params.get("properties")
        if not isinstance(props, dict) or "tool_goal" in props:
            return func
        params = {**params, "properties": {**props, "tool_goal": cls._GOAL_PARAM}}
        # required, not optional — an optional intent field is one the model
        # silently skips (verified against the live gateway: all-NULL column)
        required = list(params.get("required") or []) + ["tool_goal"]
        params["required"] = required
        return {**func, "parameters": params}

    def get_schemas(self, names: Optional[Set[str]] = None,
                    toolsets: Optional[Set[str]] = None,
                    subagent: bool = False) -> list[dict]:
        """Return tool schemas for the API call, only including available tools.

        If *names* is provided, only those tools are considered.
        If *toolsets* is provided, the toolsets are first resolved (via
        ``core.toolsets.resolve_toolset`` for composable includes) to get
        tool names, then only those tools are included.
        Only tools whose ``check_fn()`` returns True (or have no check_fn)
        are included.

        Tool descriptions are dynamically adjusted via ``description_modifier``
        callbacks based on which tools are available in this call.

        Results are cached per (config stamp, roster, subagent): the agent
        loop calls this every iteration and the uncached cost measured ~95ms
        — check_fns re-read config.yaml and the schema rebuild re-expands
        ${AGENT_HOME} over every tool every time. Invalidation: register/
        deregister clears; the config stamp catches config-gated check_fns
        (kbs.enabled etc.) and check_fn outcomes they influence.
        """
        from core.config import config_stamp

        # Whole call under the registry lock: the _tools iteration below
        # races concurrent register() from background MCP discovery, and the
        # check_fn calls are cheap (import probes / config reads). register()
        # never runs inside a get_schemas call, so a stale-cache store after
        # a concurrent clear can't happen.
        with self._lock:
            cache_key = (
                config_stamp(),
                frozenset(toolsets) if toolsets is not None else None,
                frozenset(names) if names is not None else None,
                subagent,
            )
            cached = self._schemas_cache.get(cache_key)
            if cached is not None:
                return cached

            # Resolve composable toolsets to tool names
            resolved_tool_names = None
            if toolsets is not None:
                resolved_tool_names = set()
                for ts in toolsets:
                    # Try composable resolution first
                    try:
                        from core.toolsets import resolve_toolset
                        resolved_tool_names.update(resolve_toolset(ts))
                    except Exception as e:
                        logger.warning("Toolset %r resolution failed (%s); "
                                       "using registry membership only", ts, e)
                    # Also include tools directly in that toolset in the registry
                    for tool_entry in self._tools.values():
                        if tool_entry.toolset == ts:
                            resolved_tool_names.add(tool_entry.name)

            # Phase 1: determine which tools are available
            check_results: Dict[Callable, bool] = {}
            available_entries: list[ToolEntry] = []
            tool_names = names if names is not None else set(self._tools.keys())

            for name in sorted(tool_names):
                entry: Optional[ToolEntry] = self._tools.get(name)
                if not entry:
                    continue
                if subagent and entry.subagent_blocked:
                    continue
                if resolved_tool_names is not None and name not in resolved_tool_names:
                    continue
                if entry.check_fn:
                    if entry.check_fn not in check_results:
                        try:
                            check_results[entry.check_fn] = bool(entry.check_fn())
                        except Exception as e:
                            check_results[entry.check_fn] = False
                            logger.warning("Tool %s check raised (%s); dropping "
                                           "from schema", name, e)
                    if not check_results[entry.check_fn]:
                        logger.debug("Tool %s unavailable (check failed)", name)
                        continue
                available_entries.append(entry)

            available_names = {e.name for e in available_entries}

            # Phase 2: build schemas with dynamic descriptions
            from core.config import expand_agent_vars

            def _expand_strs(obj: object) -> object:
                """Recursively expand ${AGENT_HOME} in all schema strings (top-level
                description AND nested parameter descriptions) so they reference the
                actual data root."""
                if isinstance(obj, str):
                    return expand_agent_vars(obj)
                if isinstance(obj, dict):
                    return {k: _expand_strs(v) for k, v in obj.items()}
                if isinstance(obj, list):
                    return [_expand_strs(x) for x in obj]
                return obj

            result = []
            for entry in available_entries:
                schema = entry.schema
                if "function" in schema:
                    func: dict = {**schema["function"], "name": entry.name}
                    # Apply description modifier if present
                    if entry.description_modifier:
                        base_desc = func.get("description", entry.description)
                        func["description"] = entry.description_modifier(base_desc, available_names)
                    # Expand ${AGENT_HOME} everywhere in the schema (top-level + nested)
                    func = _expand_strs(func)  # type: ignore[assignment]
                    func = self._inject_goal_param(func)
                    result.append({"type": "function", "function": func})
                else:
                    result.append({**schema, "name": entry.name})
            if len(self._schemas_cache) > 64:
                self._schemas_cache.clear()
            self._schemas_cache[cache_key] = result
            return result

    _PW_THREAD_ERROR = "cannot switch to a different thread"

    def dispatch(self, name: str, arguments: str,
                 context: Optional[dict] = None, **kwargs: object) -> str:
        """Execute a tool handler by name, return JSON string result.

        * Handlers receive ``(args, **kw)`` — context/kwargs flow through
          as keyword arguments, NOT injected into the args dict.
        * Async handlers are bridged automatically via ``_run_async()``.
        * All exceptions are caught and returned as ``{"error": "..."}``
          for consistent error format.
        * Playwright greenlet death is detected and handled with recovery
          guidance (browser_state_load / browser_login).

        Args:
            context: Optional dict passed as kwarg ``context=...``
                     containing chat_id, platform, session_key, etc.
            **kwargs: Extra kwargs forwarded to the handler (e.g. task_id).
        """
        entry = self._tools.get(name)
        if not entry:
            return tool_error(f"Unknown tool: {name}")
        try:
            try:
                args = json.loads(arguments) if arguments else {}
            except json.JSONDecodeError as e:
                # Streamed tool-call arguments arrived truncated (gateway cut
                # the stream mid-argument / generation aborted). A raw raise
                # surfaces as "Tool execution failed" — the model can't tell
                # its own output was broken from a real tool failure. Return
                # a self-healing error instead: re-issue the call complete.
                return tool_error(
                    f"Arguments JSON is incomplete/truncated ({e}). "
                    "The tool was NOT executed. Re-issue the tool call with "
                    "complete arguments."
                )
            kw = dict(kwargs)
            if context:
                kw["context"] = context
            # 危险操作审批门（唯一汇聚点）。无 parent_agent（cron no_agent
            # 脚本、测试直调）= 用户直接驱动，跳过。deny 规则命中即拒——
            # 不等用户、不弹窗；"ask" 批准且 always 时把该调用记入会话记忆。
            # 审批经过的调用（ask→批准/拒绝/超时，deny）把决议内嵌进返回的
            # result JSON：随 role='tool' 行持久化，trace 展开可见（刷新后
            # 审批痕迹不丢）。
            # Path rewriting runs BEFORE approval so rules evaluate the path
            # that will actually be hit (resolved, workspace-anchored) — raw
            # model text like src/../../etc/x would otherwise let a workspace
            # glob match a string that escapes it after resolution. Absolute
            # paths pass through; URLs are skipped (image tools accept
            # path|URL).
            if entry.path_params:
                ag = kw.get("parent_agent")
                for _pk in entry.path_params:
                    _pv = args.get(_pk)
                    if not _pv:
                        continue
                    if isinstance(_pv, str) and _pv.startswith(("http://", "https://")):
                        continue
                    if isinstance(_pv, list):
                        args[_pk] = [str(resolve_path(str(x), ag)) for x in _pv if x]
                    else:
                        args[_pk] = str(resolve_path(str(_pv), ag))
            _ag = kw.get("parent_agent")
            _approval_record: dict | None = None
            if _ag is not None:
                _sk = getattr(_ag, "_approval_shared", {}).get("session_key")
                _ag_cwd = agent_base_dir(_ag)
                if _ag_cwd is None:
                    # Mirror resolve_path's no-base fallback (process cwd) so
                    # relative rule qualifiers match what the write resolves
                    # against on gateway agents without a bound workspace.
                    _ag_cwd = Path.cwd()
                _decision, _summary, _bucket = evaluate(
                    name, args, getattr(_ag, "config", None), _sk,
                    aux=getattr(_ag, "aux", None),
                    cwd=str(_ag_cwd) if _ag_cwd else None)
                if _decision == "deny":
                    return tool_error(
                        f"操作被审批策略拒绝（{_summary}），未执行。不得改用其他工具或"
                        f"命令实现相同效果；如确需调整，请向用户说明，由用户修改审批配置。",
                        blocked=True,
                        approval_record={"decision": "denied", "summary": _summary,
                                         "reason": "deny 规则命中"},
                    )
                if _decision == "ask":
                    # Resolved args (capped) ride along so desktop approval
                    # cards show a diff for the path the write will ACTUALLY
                    # hit — the decision above was made on these too.
                    _approved, _why, _always = _ag.request_approval(  # type: ignore[attr-defined]  # duck-typed parent_agent
                        name, _summary, args=json.dumps(args, ensure_ascii=False)[:65536],
                        bucket=_bucket)
                    _approval_record = {
                        "decision": "approved" if _approved else "rejected",
                        "summary": _summary,
                        "reason": _why,
                        **({"always": True} if _always else {}),
                    }
                    if not _approved:
                        return tool_error(
                            f"操作未获批准（{_why}），未执行。这是用户的否决：不得改用任何"
                            f"其他工具或命令（terminal、patch、重定向等）实现相同效果。"
                            f"如确有必要，请向用户说明理由，等用户明确批准后再执行。",
                            blocked=True,
                            approval_record=_approval_record,
                        )
                    if _always:
                        remember_rule(_sk, name, args,
                                      getattr(_ag, "config", None),
                                      cwd=str(_ag_cwd) if _ag_cwd else None)
            if entry.is_async:
                result = _run_async(entry.handler(args, **kw))
            else:
                result = entry.handler(args, **kw)
            if not isinstance(result, str):
                result = json.dumps(result, ensure_ascii=False)
            # 批准后执行成功：把审批决议补进 result JSON（持久化随 role='tool'
            # 行；trace 端点提取后桌面上渲染审批徽章）。
            if _approval_record is not None and not result.startswith('{"error"'):
                try:
                    _data = json.loads(result)
                    if isinstance(_data, dict):
                        _data["approval_record"] = _approval_record
                        result = json.dumps(_data, ensure_ascii=False)
                except ValueError:
                    pass

            # Do NOT call _full_restart() here — it would touch Playwright from
            # the dispatch (agent) thread and reintroduce the cross-thread bug.
            # Recovery is the caller's job (browser_state_load / browser_login).
            if name.startswith("browser_") and ToolRegistry._PW_THREAD_ERROR in result:
                return tool_error(
                    "Browser session lost (Playwright internal thread exited). "
                    "To recover: call browser_state_load(name='wiki') to restore a "
                    "saved session, or browser_login(url='...') to start fresh, "
                    "then retry your operation."
                )

            return result
        except Exception as e:
            if name.startswith("browser_") and ToolRegistry._PW_THREAD_ERROR in str(e):
                return tool_error(
                    "Browser session lost (Playwright internal thread exited). "
                    "To recover: call browser_state_load(name='wiki') or "
                    "browser_login(url='...')."
                )
            logger.exception("Tool %s dispatch error: %s", name, e)
            return tool_error(f"Tool execution failed: {type(e).__name__}: {e}")

    def get_max_result_size(self, name: str, default: int | float | None = None) -> int | float:
        """Return per-tool max result size, or *default*."""
        entry = self._tools.get(name)
        if entry and entry.max_result_size_chars is not None:
            return entry.max_result_size_chars
        if default is not None:
            return default
        return 30000

    def get_all_tool_names(self) -> List[str]:
        """Return sorted list of all registered tool names."""
        return sorted(self._tools.keys())

    def get_schema(self, name: str) -> Optional[dict]:
        """Return a tool's raw schema dict, bypassing check_fn filtering."""
        entry = self._tools.get(name)
        return entry.schema if entry else None

    def get_toolset_for_tool(self, name: str) -> Optional[str]:
        """Return the toolset a tool belongs to, or None."""
        entry = self._tools.get(name)
        return entry.toolset if entry else None

    def is_read_only(self, name: str) -> bool:
        """Registration metadata accessor — the wave dispatcher no longer
        branches on it."""
        entry = self._tools.get(name)
        return entry.read_only if entry else False

    def get_tool_to_toolset_map(self) -> Dict[str, str]:
        """Return ``{tool_name: toolset_name}`` for every registered tool."""
        with self._lock:
            return {name: e.toolset for name, e in self._tools.items()}

    def snapshot_names(self) -> List[str]:
        """Locked copy of all registered tool names (safe while background
        MCP discovery registers)."""
        with self._lock:
            return list(self._tools.keys())

    def is_toolset_available(self, toolset: str) -> bool:
        """Check if a toolset's requirements are met."""
        check = self._toolset_checks.get(toolset)
        if not check:
            return True
        try:
            return bool(check())
        except Exception as e:
            logger.warning("Toolset %s check raised (%s); marking unavailable",
                           toolset, e)
            return False

    def check_toolset_requirements(self) -> Dict[str, bool]:
        """Return ``{toolset: available_bool}`` for every toolset."""
        with self._lock:
            toolsets = set(e.toolset for e in self._tools.values())
        return {ts: self.is_toolset_available(ts) for ts in sorted(toolsets)}

    def get_available_toolsets(self) -> Dict[str, dict]:
        """Return toolset metadata for UI display."""
        toolsets: Dict[str, dict] = {}
        with self._lock:
            entries = list(self._tools.values())
        for entry in entries:
            ts = entry.toolset
            if ts not in toolsets:
                toolsets[ts] = {
                    "available": self.is_toolset_available(ts),
                    "tools": [],
                    "requirements": [],
                }
            toolsets[ts]["tools"].append(entry.name)
            for env in entry.requires_env:
                if env not in toolsets[ts]["requirements"]:
                    toolsets[ts]["requirements"].append(env)
        return toolsets

    def check_tool_availability(self, quiet: bool = False) -> tuple[list, list[dict]]:
        """Return (available_toolsets, unavailable_info)."""
        available = []
        unavailable = []
        seen = set()
        with self._lock:
            entries = list(self._tools.values())
        for entry in entries:
            ts = entry.toolset
            if ts in seen:
                continue
            seen.add(ts)
            if self.is_toolset_available(ts):
                available.append(ts)
            else:
                unavailable.append({
                    "name": ts,
                    "env_vars": entry.requires_env,
                    "tools": [e.name for e in entries if e.toolset == ts],
                })
        return available, unavailable


registry = ToolRegistry()


def tool_error(message: str, **extra: object) -> str:
    """Return a JSON error string for tool handlers.

    >>> tool_error("file not found")
    '{"error": "file not found"}'
    >>> tool_error("bad input", path="/foo")
    '{"error": "bad input", "path": "/foo"}'
    """
    result: dict[str, object] = {"error": str(message)}
    if extra:
        result.update(extra)
    return json.dumps(result, ensure_ascii=False)


def tool_result(data: Optional[dict] = None, **kwargs: object) -> str:
    """Return a JSON result string for tool handlers.

    Accepts a dict positional arg *or* keyword arguments (not both):

    >>> tool_result(success=True, count=42)
    '{"success": true, "count": 42}'
    >>> tool_result({"key": "value"})
    '{"key": "value"}'
    """
    if data is not None:
        return json.dumps(data, ensure_ascii=False)
    return json.dumps(kwargs, ensure_ascii=False)


def _run_async(coro: Any, timeout: float = 60.0) -> Any:
    """Run an async coroutine from sync context."""
    import asyncio

    try:
        loop = asyncio.get_running_loop()
        if loop and loop.is_running():
            future = asyncio.run_coroutine_threadsafe(coro, loop)
            return future.result(timeout=timeout)
    except RuntimeError:
        pass

    return asyncio.run(coro)
