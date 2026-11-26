"""Delegate Tool — Subagent Architecture

Spawns child XiheAgent instances with isolated context, restricted toolsets,
and focused system prompts. Supports single-task and batch (parallel) modes.

Each child gets:
  - A fresh conversation (no parent history)
  - A restricted toolset (blocked toolsets always stripped)
  - A focused system prompt built from the delegated goal + context
  - Its own iteration budget (max_iterations)

The parent's context only sees the delegation call and the summary result,
never the child's intermediate tool calls or reasoning.

Defense against hangs (no thread-based timeout — follows Hermes design):
  1. max_iterations caps the agent loop (default: 30)
  2. API call timeout prevents HTTP hangs (120s per call)
  3. Parent interrupt propagates to children via _active_children
  4. Context compression keeps messages under model limit
"""

import json
from core.session import SessionDB
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Optional

from core.support.pools import new_marked_pool
from core.services.delegation import (
    MAX_DEPTH,
    run_single_child as _run_single_child,
)
from core.support.paths import child_cwd_hint as _resolve_workspace_hint
from tools import registry, tool_error, tool_result

logger = logging.getLogger(__name__)

DEFAULT_MAX_ITERATIONS = 30
# Memory deliberately absent: children are one-shot; their durable facts go
# through the parent. Reads still reach them via the base toolset.
DELEGATE_DEFAULT_TOOLSETS = ["files", "terminal", "dev_tool", "http", "web", "media"]
MAX_CONCURRENT_CHILDREN = 3


def _check_delegate() -> bool:
    return True


def _build_child_system_prompt(
    goal: str,
    context: Optional[str] = None,
    *,
    workspace_path: Optional[str] = None,
    language: str = None,
) -> str:
    parts = [
        "You are a focused subagent working on a specific delegated task.",
        "",
        f"YOUR TASK:\n{goal}",
    ]
    if context and context.strip():
        parts.append(f"\nCONTEXT:\n{context}")
    if workspace_path and str(workspace_path).strip():
        parts.append(
            f"\nWORKSPACE PATH:\n{workspace_path}\n"
            "Use this exact path for local operations unless the task explicitly says otherwise."
        )
    parts.append(
        "\nComplete this task using the tools available to you. "
        "When finished, provide a clear, concise summary of:\n"
        "- What you did\n"
        "- What you found or accomplished\n"
        "- Any files you created or modified\n"
        "- Any issues encountered\n\n"
        "Be thorough but concise — your response is returned to the "
        "parent agent as a summary."
    )
    from core.agent.prompts import TOOL_GOAL_GUIDANCE
    parts.append(f"\n\n{TOOL_GOAL_GUIDANCE}")
    from core.agent.prompts import language_directive
    directive = language_directive(language)
    if directive:
        parts.append(f"\n\nLANGUAGE:\n{directive}")
    return "\n".join(parts)


def _resolve_allowed_toolsets(requested: Optional[List[str]]):
    """Determine which toolsets a child agent can use.

    Children are scoped independently of the parent's roster: the main agent
    is deliberately slim (config main.toolsets) while delegation is the
    escape hatch for heavy tools, so requested names are honored as-is and
    no request means the broad child default. Per-tool blocking
    (delegate_sub_agent/skill_manage/send_message/cronjob/etc.) is handled by the
    `subagent_blocked` tag filtered in registry.get_schemas(subagent=True).
    """
    from core.toolsets import normalize_toolset_names
    if not requested:
        return list(DELEGATE_DEFAULT_TOOLSETS)
    ts = normalize_toolset_names(requested)
    if ts is None:          # ["*"] → unrestricted
        return None
    return sorted(ts) if ts else list(DELEGATE_DEFAULT_TOOLSETS)


def _build_child_agent(
    task_index: int,
    goal: str,
    context: Optional[str],
    toolsets: Optional[List[str]],
    model: Optional[str],
    max_iterations: int,
    parent_agent,
):
    """Build a child XiheAgent with restricted toolsets and focused prompt.

    Registers child in parent's _active_children for interrupt propagation.
    """
    from core.agent import XiheAgent

    allowed_toolsets = _resolve_allowed_toolsets(toolsets)

    workspace_hint = _resolve_workspace_hint(parent_agent)
    child_prompt = _build_child_system_prompt(
        goal, context, workspace_path=workspace_hint,
        language=parent_agent.config.get("language"),
    )

    delegation_cfg = parent_agent.config.get("delegation", {})
    child_model = model or delegation_cfg.get("model") or parent_agent.model

    # Pass shared heavy objects directly to __init__ (avoids building a
    # throwaway SessionDB/AuxiliaryClient/ContextCompressor only to overwrite).
    child = XiheAgent(
        config=parent_agent.config,
        enabled_toolsets=allowed_toolsets,
        delegate_depth=parent_agent.delegate_depth + 1,
        is_subagent=True,
        parent_agent=parent_agent,
        system_prompt_override=child_prompt,
        cwd=str(workspace_hint) if workspace_hint else None,
        shared_aux=parent_agent.aux,
        shared_compressor=parent_agent.compressor,
    )

    if child_model != parent_agent.model:
        child.model = child_model
        # Clone the shared aux with the override default — mutating the shared
        # instance repointed the parent's compression/title/memory (one aux per
        # process) to the delegation model after the first dispatch.
        child.aux = parent_agent.aux.with_default_model(child_model)

    child.max_iterations = max_iterations

    # 子代理命中审批门时，request 经共享引用走父代理（顶层 turn）注入的
    # 回调；外部 resolve 也只找得到顶层 agent。
    child._approval_shared = parent_agent._approval_shared
    # Pending mid-turn asks（审批等待）住在 hub 里——共享同一实例，外部经顶
    # 层 agent 的 resolve 才能打到挂在子代理 turn 里的 pending。
    child._midturn = parent_agent._midturn

    if hasattr(parent_agent, '_active_children'):
        lock = getattr(parent_agent, '_active_children_lock', None)
        if lock:
            with lock:
                parent_agent._active_children.append(child)
        else:
            parent_agent._active_children.append(child)

    return child


def _delegate_sub_agent(args: dict, **kw) -> str:
    tasks = args.get("tasks")
    max_iterations = args.get("max_iterations")

    agent = kw.get("parent_agent")
    if not agent:
        return tool_error("Agent not available for delegation")

    if agent.delegate_depth >= MAX_DEPTH:
        return tool_error(
            f"Delegation depth limit reached ({MAX_DEPTH}). "
            "Subagents cannot spawn further subagents."
        )

    delegation_cfg = agent.config.get("delegation", {})
    default_max_iter = delegation_cfg.get("max_iterations", DEFAULT_MAX_ITERATIONS)
    effective_max_iter = min(
        max_iterations or default_max_iter,
        DEFAULT_MAX_ITERATIONS * 2,  # hard cap
    )

    if not isinstance(tasks, list) or not tasks:
        return tool_error("Provide 'tasks': an array of 1-3 task objects.")
    task_list = tasks[:MAX_CONCURRENT_CHILDREN]
    for i, task in enumerate(task_list):
        if not isinstance(task, dict) or not task.get("goal", "").strip():
            return tool_error(f"Task {i} is missing a 'goal'.")

    overall_start = time.monotonic()
    results = []
    n_tasks = len(task_list)

    model_override = delegation_cfg.get("model")

    children = []
    for i, t in enumerate(task_list):
        child = _build_child_agent(
            task_index=i,
            goal=t["goal"],
            context=t.get("context"),
            toolsets=t.get("toolsets"),
            model=model_override,
            max_iterations=effective_max_iter,
            parent_agent=agent,
        )
        children.append((i, t, child))

    # Per-parent label sequence (subagent-1, subagent-2, …): a shared
    # "subagent" label made parallel children's trace rows indistinguishable
    # on the client. Scoped to the agent instance and NOT the batch, so a
    # second delegate call in the same turn doesn't restart at subagent-1.
    seq = getattr(agent, "_delegate_seq", 0) + 1
    agent._delegate_seq = seq + len(children) - 1

    if n_tasks == 1:
        # Single task — run directly on current thread (no pool overhead)
        _i, _t, child = children[0]
        result = _run_single_child(_i, _t["goal"], child, agent,
                                   label=f"subagent-{seq}",
                                   context=kw.get("context"))
        results.append(result)
    else:
        # Marked threads: child turns dispatch their tools into per-batch
        # ephemeral pools (never back into the parent's shared dispatch pool).
        with new_marked_pool(MAX_CONCURRENT_CHILDREN, "delegate-children") as executor:
            futures = {}
            for i, t, child in children:
                future = executor.submit(
                    _run_single_child,
                    task_index=i,
                    goal=t["goal"],
                    child=child,
                    parent_agent=agent,
                    label=f"subagent-{seq + i}",
                    context=kw.get("context"),
                )
                futures[future] = i

            for future in as_completed(futures):
                try:
                    entry = future.result()
                except Exception as exc:
                    idx = futures[future]
                    entry = {
                        "task_index": idx,
                        "status": "error",
                        "summary": None,
                        "error": str(exc),
                        "duration_seconds": 0,
                    }
                results.append(entry)

        # Sort by task_index so results match input order
        results.sort(key=lambda r: r["task_index"])

    total_duration = round(time.monotonic() - overall_start, 2)

    return tool_result(results=results, total_duration_seconds=total_duration)


registry.register(
    name="delegate_sub_agent",
    schema={
        "type": "function",
        "function": {
            "name": "delegate_sub_agent",
            "description": (
                "Spawn subagent(s) for isolated multi-step tasks. Each subagent gets "
                "its own conversation and restricted toolset. Only the final summary "
                "is returned — intermediate results never enter your context.\n\n"
                "Provide 'tasks': 1-3 task objects. Multiple independent tasks in ONE "
                "call run in parallel — always batch them; separate calls serialize.\n\n"
                "WHEN TO USE:\n"
                "- Reasoning-heavy subtasks (debugging, code review, research)\n"
                "- Tasks that would flood your context with intermediate data\n"
                "- Parallel independent workstreams\n"
                "- Broad codebase exploration / multi-hop tracing (lineage, call-graph, "
                "'where is X defined/fed from'): fan out one read-only child per code path, "
                "have each return a conclusion + evidence (file:line), then you synthesize. "
                "This catches paths a single linear grep misses.\n\n"
                "WHEN NOT TO USE:\n"
                "- Single tool call or a seconds-scale lookup -> do it yourself; "
                "subagents run for minutes, not seconds\n"
                "- Tasks needing user interaction -> subagents cannot use clarify\n"
                "- A configured specialist agent covers the domain -> prefer its "
                "run_<name>_agent tool\n\n"
                "IMPORTANT:\n"
                "- Subagents have NO memory of your conversation. Pass all relevant "
                "info via each task's 'context' field.\n"
                "- Subagents CANNOT call tools in the blocked set (recursion, user "
                "interaction, scheduling, persistent mutation) — an error about a "
                "missing tool means handle that part yourself.\n"
                "- Results are an array, one entry per task. Each carries 'status': "
                "completed | error | interrupted | max_iterations | api_timeout | "
                "api_error; on failure 'error' holds the reason — siblings in the "
                "same batch are unaffected, decide retries per task."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tasks": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "goal": {
                                    "type": "string",
                                    "description": (
                                        "What the subagent should accomplish. Be "
                                        "specific and self-contained — the subagent "
                                        "knows nothing about your conversation history."
                                    ),
                                },
                                "context": {
                                    "type": "string",
                                    "description": (
                                        "Background information the subagent needs: "
                                        "file paths, error messages, project structure, "
                                        "constraints."
                                    ),
                                },
                                "toolsets": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": (
                                        "Toolsets to enable beyond the always-on read "
                                        "floor (files, terminal, dev_tool, http, web, "
                                        "media, memory, mcp, ssh, scheduler, skills, "
                                        "kbs, external_agents). Default: files, "
                                        "terminal, dev_tool, http, web, media. "
                                        "[\"*\"] = everything. Subagents cannot "
                                        "delegate further or interact with the user."
                                    ),
                                },
                            },
                            "required": ["goal"],
                        },
                        "minItems": 1,
                        "maxItems": 3,
                        "description": (
                            "1-3 tasks. One task = single delegation; multiple tasks "
                            "run in parallel, each with its own isolated subagent."
                        ),
                    },
                    "max_iterations": {
                        "type": "integer",
                        "description": (
                            "Max tool-calling turns per subagent (default: 30). "
                            "Only set lower for simple tasks."
                        ),
                    },
                },
                "required": ["tasks"],
            },
        },
    },
    handler=lambda args, **kw: _delegate_sub_agent(args, **kw),
    check_fn=_check_delegate,
    toolset="agent",
    subagent_blocked=True,
)
