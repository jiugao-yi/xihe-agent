"""Child-agent dispatch machinery shared by delegate_sub_agent and the specialist
run_<slug>_agent tools: depth cap, workspace hint, thread-offloaded child run
with event bridging to the parent's live stream, and diagnostics trace
extraction. Tool faces keep only their schemas and agent construction.
"""

import logging
from core.session import message_store, session_store, SessionSource
import time
from typing import Any, Dict

logger = logging.getLogger(__name__)

MAX_DEPTH = 2          # parent (0) -> child (1) -> grandchild rejected (2)


def _extract_tool_trace(child, source) -> list[dict]:
    """Extract tool call trace from child session history for diagnostics."""
    tool_trace = []
    try:
        session_id = session_store.get_or_create_session(source)
        messages = message_store.load_messages(session_id)
        trace_by_id: dict = {}
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            if msg.get("role") == "assistant":
                for tc in (msg.get("tool_calls") or []):
                    fn = tc.get("function", {}) if isinstance(tc, dict) else {}
                    entry_t = {
                        "tool": fn.get("name", "unknown"),
                        "args_bytes": len(fn.get("arguments", "")),
                    }
                    tool_trace.append(entry_t)
                    tc_id = tc.get("id") if isinstance(tc, dict) else None
                    if tc_id:
                        trace_by_id[tc_id] = entry_t
            elif msg.get("role") == "tool":
                content = msg.get("content", "")
                is_error = bool(content and "error" in content[:80].lower())
                result_meta = {
                    "result_bytes": len(content),
                    "status": "error" if is_error else "ok",
                }
                tc_id = msg.get("tool_call_id")
                target = trace_by_id.get(tc_id) if tc_id else None
                if target is not None:
                    target.update(result_meta)
                elif tool_trace:
                    tool_trace[-1].update(result_meta)
    except Exception:
        logger.debug("tool trace extraction failed", exc_info=True)
    return tool_trace


def run_single_child(
    task_index: int,
    goal: str,
    child=None,
    parent_agent=None,
    source=None,
    label=None,
    **_kwargs,
) -> Dict[str, Any]:
    """Run a pre-built child agent. Called from within a thread (batch) or directly (single).

    ``source`` overrides the default delegate SessionSource, letting callers
    that pre-build their own child (e.g. business agents) own the session key.
    ``label`` tags every forwarded event with ``by=<label>`` so the client can
    tell child activity (specialist slug / delegate's "subagent-N") from the
    main agent's.

    No thread-based timeout — defense against hangs comes from:
      1. max_iterations cap on the agent loop
      2. API call timeout (120s per call in _call_with_retry)
      3. Parent interrupt propagation via _active_children

    Returns a structured result dict with tool_trace for diagnostics.
    """
    
    child_start = time.monotonic()
    logger.info("[subagent-%d] starting (max_iter=%d)",
                task_index, child.max_iterations)

    try:
        if source is None:
            source = SessionSource(
                platform="delegate",
                chat_id=f"subagent_{task_index}_{int(child_start)}",
                chat_type="dm",
            )

        # Bridge the parent's live-stream stash into the child's chat so a
        # specialist/delegate running a long external_agent turn isn't a
        # black box: reasoning + tool events keep flowing to the user's trace.
        # Content deltas are dropped — forwarding them would splice the
        # child's prose into the parent's in-flight assistant message; the
        # text still arrives as the tool result summary.
        # Events are tagged by=<label>; an inner ``by`` (claude nested inside
        # a specialist) wins over the outer label — innermost source is the
        # more precise attribution.
        parent_turn = parent_agent.active_turn_state() \
            if parent_agent is not None else None
        if parent_turn is not None:
            pcb = parent_turn.callbacks
            parent_stream = pcb.stream_delta
            parent_tool_start = pcb.tool_call_start
            parent_tool_done = pcb.tool_call
            parent_tool_result = pcb.tool_result
        else:
            parent_stream = parent_tool_start = parent_tool_done = \
                parent_tool_result = None

        def _tag(inner):
            return inner or label

        def _child_stream(text, kind=None, by=None):
            if parent_stream and kind == "reasoning":
                try:
                    parent_stream(text, kind="reasoning", by=_tag(by))
                except Exception:
                    logger.debug("child stream forward failed", exc_info=True)

        def _child_tool_start(name, args, by=None, tool_call_id=None, tool_goal=None):
            if parent_tool_start:
                try:
                    parent_tool_start(name, args, by=_tag(by),
                                      tool_call_id=tool_call_id, tool_goal=tool_goal)
                except TypeError:
                    # older callback shape without the ring-id/tool_goal params
                    try:
                        parent_tool_start(name, args, by=_tag(by))
                    except Exception:
                        logger.debug("child tool_start forward failed",
                                     exc_info=True)
                except Exception:
                    logger.debug("child tool_start forward failed", exc_info=True)

        def _child_tool_done(name, args, elapsed, by=None, tool_call_id=None,
                             tool_goal=None):
            if parent_tool_done:
                try:
                    parent_tool_done(name, args, elapsed, by=_tag(by),
                                     tool_call_id=tool_call_id, tool_goal=tool_goal)
                except TypeError:
                    try:
                        parent_tool_done(name, args, elapsed, by=_tag(by))
                    except Exception:
                        logger.debug("child tool_call forward failed",
                                     exc_info=True)
                except Exception:
                    logger.debug("child tool_call forward failed", exc_info=True)

        def _child_tool_result(name, result, elapsed, by=None,
                               tool_call_id=None, tool_goal=None):
            if parent_tool_result:
                try:
                    parent_tool_result(name, result, elapsed, by=_tag(by),
                                       tool_call_id=tool_call_id, tool_goal=tool_goal)
                except TypeError:
                    try:
                        parent_tool_result(name, result, elapsed, by=_tag(by))
                    except Exception:
                        logger.debug("child tool_result forward failed",
                                     exc_info=True)
                except Exception:
                    logger.debug("child tool_result forward failed", exc_info=True)

        # chat() 的流式回调已收敛进 TurnCallbacks（旧扁平参数
        # stream_delta_callback/... 已从签名移除，传了会 TypeError）。
        # 只注入非空回调；approval/clarify 走父代理注入的 shared 引用。
        from core.agent.agent import TurnCallbacks

        # Live child-span forwarding: the child's collector events remap into
        # the parent turn's tree (under the open delegate tool span) and flow
        # to DB + WS tagged with the label — the desktop draws the subagent's
        # timeline while it runs, not only at attach time.
        ptrace = getattr(parent_agent, "_trace", None)

        def _child_span_event(ev):
            if ptrace is None:
                return
            try:
                ptrace.child_event(label, ev)
            except Exception:
                logger.debug("child span forward failed", exc_info=True)

        chat_callbacks = TurnCallbacks(
            stream_delta=_child_stream if parent_stream else None,
            tool_call_start=_child_tool_start if parent_tool_start else None,
            tool_call=_child_tool_done if parent_tool_done else None,
            tool_result=_child_tool_result if parent_tool_result else None,
            span_event=_child_span_event,
        )
        response = child.chat(source=source, user_message=goal,
                             callbacks=chat_callbacks, session_kind="delegate")

        duration = round(time.monotonic() - child_start, 2)

        tool_trace = _extract_tool_trace(child, source)

        response = response or ""

        # Classify exit reason — prefer the structured attribute over fragile
        # string-prefix matching. The return string is a user-facing message,
        # not a stable contract; _last_exit_reason is set at every chat() exit.
        reason = getattr(child, "_last_exit_reason", "completed")
        if not response:
            status = "failed"
            exit_reason = "failed"
        elif reason == "max_iterations":
            status = "max_iterations"
            exit_reason = "max_iterations"
        elif reason == "interrupted":
            status = "interrupted"
            exit_reason = "interrupted"
        elif reason == "api_timeout":
            status = "api_timeout"
            exit_reason = "api_timeout"
        elif reason == "api_error":
            status = "api_error"
            exit_reason = "api_error"
        else:
            status = "completed"
            exit_reason = "completed"

        entry = {
            "task_index": task_index,
            "label": label,
            "status": status,
            "summary": response,
            "duration_seconds": duration,
            "exit_reason": exit_reason,
            "tool_trace": tool_trace,
        }

        if status == "failed":
            entry["error"] = "Subagent did not produce a response."
        elif status in ("api_timeout", "api_error"):
            entry["error"] = response

        # Register the child-session pointer for the display layer: the
        # parent's dispatch attaches the collected list onto this call's
        # tool row, and persist writes it to message_meta.children (never
        # into the model-visible result JSON). get_trace drills into the
        # child session on history loads. The sink rides the tool CONTEXT
        # dict (kw['context']['_children_sink']) — the agent loop rebuilds
        # it per dispatch call.
        try:
            ctx = _kwargs.get("context") or {}
            sink = ctx.get("_children_sink")
            if isinstance(sink, list):
                sink.append({
                    "session_key": session_store.build_key(source),
                    "label": label,
                })
        except Exception:
            logger.debug("children sink append failed", exc_info=True)

        return entry

    except Exception as exc:
        duration = round(time.monotonic() - child_start, 2)
        logger.exception("[subagent-%d] failed", task_index)
        return {
            "task_index": task_index,
            "status": "error",
            "summary": None,
            "error": str(exc),
            "duration_seconds": duration,
        }

    finally:
        unregister_child(child, parent_agent)


def unregister_child(child, parent_agent):
    """Remove child from parent's active_children after completion."""
    if hasattr(parent_agent, '_active_children'):
        try:
            lock = getattr(parent_agent, '_active_children_lock', None)
            if lock:
                with lock:
                    parent_agent._active_children.remove(child)
            else:
                parent_agent._active_children.remove(child)
        except ValueError:
            pass
