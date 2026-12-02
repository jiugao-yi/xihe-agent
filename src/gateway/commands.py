"""Shared slash commands — used by both CLI and gateway.

Each command handler receives (args, ctx) where:
  - args: str — the text after the command (e.g., "glm-5-tc" for "/model glm-5-tc")
  - ctx: dict — {"config": dict, "session_key": str,
                  "platform_adapter": ...}. No agent instance: commands touch
    the DB and the model catalog only, and per-session model overrides live
    in the DB (session_model rows), not on any agent.
"""

import os
from core.session import message_store, session_store, SessionSource, SessionDB
import sys
import logging

logger = logging.getLogger(__name__)


# Natural-language + slash triggers that mean "stop the running task".
# Matched against the WHOLE message (after trimming and stripping trailing
# punctuation) so they don't fire on substrings inside normal sentences like
# "停止监控" or "how do I stop a service". /stop stays the exact, guaranteed
# trigger; the phrases below are convenience shortcuts.
_STOP_PHRASES = {
    # Chinese
    "停", "停止", "停下", "停下来", "停手", "停一下",
    "停止吧", "停下吧", "停下来吧", "请停", "请停止", "请停下",
    "取消", "取消吧", "请取消", "打住",
    "中断", "终止", "中止",
    "结束", "结束吧", "请结束", "结束了",   # end / finish
    "完了", "完事", "完事儿",              # colloquial "done"
    "算了", "不要了", "别做了", "别弄了",
    # English
    "stop", "stop it", "cancel", "abort", "halt", "quit",
    "done", "finish", "finished",
    "never mind", "nevermind", "nvm",
}
# For robust natural-language intent, route through a cheap classifier (future work).


def is_stop_intent(text: str) -> bool:
    """True if `text` asks to stop the running task.

    Recognizes the /stop and /cancel slash commands, or a short natural-
    language phrase (停 / 停止 / 取消 / stop / cancel / ...). Matched against
    the whole message (after trimming and stripping trailing punctuation) so
    ordinary sentences containing these words don't trigger.
    """
    if not text or not text.strip():
        return False
    t = text.strip()
    head = t.split(maxsplit=1)[0].lower()
    if head in ("/stop", "/cancel"):
        return True
    return t.rstrip("。.!！?？~…,，;；").strip().lower() in _STOP_PHRASES


def _effective_model(config, session_key) -> str:
    """The session's model: DB override if set, else config's."""
    override = None
    try:
        override = session_store.get_session_model(session_key)
    except Exception:
        pass
    return override or config.get("model", "?")


def _list_models(config) -> list[dict]:
    from core.agent import model_catalog
    models_cfg = config.get("models", {})
    entries: dict[str, dict] = {}
    for name, meta in models_cfg.items():
        meta = meta if isinstance(meta, dict) else {}
        entries[name] = {
            "name": name,
            "context_length": (
                meta.get("context_length")
                or model_catalog.lookup_context_length(name, models_cfg)
                or 128000),
            "description": meta.get("description", ""),
            "source": "config",
        }
    for mid in model_catalog.discover_models(
            config.get("base_url", ""), config.get("api_key", "")):
        if mid not in entries:
            entries[mid] = {
                "name": mid,
                "context_length": (
                    model_catalog.lookup_context_length(mid, models_cfg) or 128000),
                "description": "",
                "source": "discovered",
            }
    current = config.get("model", "")
    result = [{**e, "current": e["name"] == current} for e in entries.values()]
    if not result:
        result.append({
            "name": current,
            "context_length": model_catalog.lookup_context_length(current, models_cfg) or 128000,
            "description": "(default)",
            "current": True,
            "source": "default",
        })
    return result


def _switch_model(config, session_key, model_name) -> bool:
    from core.agent import model_catalog
    try:
        session_store.set_session_model(session_key, model_name)
    except Exception as e:
        logger.warning("Failed to persist session model: %s", e)
        return False
    return True


def _context_length(config, model_name) -> int:
    from core.agent import model_catalog
    return (model_catalog.lookup_context_length(model_name, config.get("models"))
            or 128000)


def _get_session_id(sk: str) -> str:
    """Get session_id from session_key (None when the session doesn't exist)."""
    entry = session_store.get_entry(sk)
    return entry.session_id if entry else None


def handle_command(text: str, ctx: dict) -> str | None:
    """Parse and execute a slash command. Returns response string or None."""
    parts = text.split(maxsplit=1)
    cmd = parts[0].lower()
    args = parts[1].strip() if len(parts) > 1 else ""

    config = ctx.get("config") or {}
    sk = ctx.get("session_key", "default")
    adapter = ctx.get("platform_adapter")

    if cmd in ("/new", "/reset"):
        if session_store.reset_session(sk) is None:
            return "会话不存在，无需重置。"
        # Notify serve so subscribed endpoints (desktop viewing this conv)
        # draw the round divider live — the reset is cross-endpoint state.
        _notify_serve_reset(sk, ctx.get("platform") or "")
        return "已重置 ✅（上下文已清空，历史消息仍可查看）"

    elif cmd in ("/stop", "/cancel"):
        # Interrupt the active turn without starting a new one. The adapter
        # usually intercepts stop intents out-of-band before they reach here;
        # this is the fallback (CLI, or platforms that route /stop as a message).
        from core.agent.turn_control import interrupt_session
        if interrupt_session(sk):
            logger.info("User requested stop for session %s", sk)
            return "⏹ 已发送停止信号，正在中断当前任务..."
        return "没有正在运行的任务。"

    elif cmd == "/title":
        session_id = _get_session_id(sk)
        if not args:
            title = session_store.get_session_title(session_id) or "(untitled)" if session_id else "(no session)"
            return f"Current title: {title}"
        if session_id:
            session_store.set_session_title(session_id, args.strip())
            return f"Title set: {args.strip()}"
        return "No active session."

    elif cmd == "/help":
        return "\n".join([
            "直接用自然语言下任务即可；命令列表：",
            "",
            "常用:",
            "/new, /reset      - 重置会话",
            "/plan <task>      - 规划模式：只读探查出计划，批准后自动执行",
            "/stop             - 停止当前任务（也可直接说：停 / 停止 / 取消）",
            "/status           - 会话与模型信息",
            "/tools            - 查看可用工具",
            "/model [name]     - 切换模型（无参数 = 列表）",
            "/sessions         - 历史会话列表",
            "/resume [<n|名>]  - 恢复某个会话（仅 CLI）",
            "",
            "进阶:",
            "/title [text]     - 查看/设置会话标题",
            "/history [N]      - 查看历史消息（默认 20 条）",
            "/compress         - 手动压缩上下文",
            "/login <system>   - 浏览器登录某系统（如 /login wiki）",
            "/reload-mcp       - 重载 MCP 服务器",
            "/ping             - 测试模型连接",
            "/clear            - 清屏（仅 CLI）",
            "/quit, /exit      - 退出（仅 CLI）",
            "/help             - 显示本帮助",
        ])

    elif cmd == "/model":
        if not args:
            models = _list_models(config)
            lines = ["Available models:"]
            for m in models:
                marker = " *" if m["current"] else ""
                desc = f" ({m['description']})" if m["description"] else ""
                lines.append(f"  {m['name']}{desc}{marker}")
            lines.append(f"\nCurrent: {_effective_model(config, sk)}")
            return "\n".join(lines)

        model_name = args.strip()
        available = {m["name"] for m in _list_models(config)}
        if available and model_name not in available:
            return f"Unknown: {model_name}\nAvailable: {', '.join(sorted(available))}"

        _switch_model(config, sk, model_name)
        ctx_len = _context_length(config, model_name)
        return f"Switched to {model_name} (context: {ctx_len // 1000}K)"

    elif cmd == "/status":
        model = _effective_model(config, sk)
        ctx_len = _context_length(config, model)
        platform_name = adapter.name if adapter else "cli"
        session_id = _get_session_id(sk)
        title = session_store.get_session_title(session_id) or "(untitled)" if session_id else "(no session)"
        lines = [
            f"Session: {sk}",
            f"Title: {title}",
            f"Platform: {platform_name}",
            f"Model: {model}",
            f"Context: {ctx_len // 1000}K",
        ]
        # Show tool count
        from tools import registry
        active = sum(1 for t in registry._tools.values() if not t.check_fn or t.check_fn())
        lines.append(f"Tools: {active} active")
        # Scheduler health
        try:
            from core.services.scheduler import scheduler_health
            health = scheduler_health()
            if health["running"]:
                tick = f"{health['last_tick_ago']}s ago" if health["last_tick_ago"] else "n/a"
                lines.append(f"Scheduler: alive (tick {tick})")
            else:
                lines.append("Scheduler: stopped")
        except Exception:
            pass
        return "\n".join(lines)

    elif cmd == "/history":
        # Transcript spans reset rounds — pre-reset messages stay visible;
        # the agent's own context remains scoped to the current round.
        messages = message_store.load_transcript(sk)
        if not messages:
            return "No conversation history."
        # /history [N] — how many recent messages to show (default 20; caps
        # gateway message-length truncation). e.g. /history 5, /history 100.
        limit = 20
        if args.strip().isdigit():
            limit = max(1, min(int(args.strip()), 200))
        lines = []
        marks = session_store.reset_marks(sk)
        prev_sid = None
        for msg in messages:
            sid = msg.get("session_id")
            if sid and prev_sid and sid != prev_sid:
                label = {"idle": "闲置超时", "daily": "每日重置",
                         "manual": "手动"}.get(marks.get(sid) or "", "")
                lines.append("──── 上下文已重置%s ────" % (f"（{label}）" if label else ""))
            if sid:
                prev_sid = sid
            role = msg.get("role", "?")
            content = msg.get("content", "")
            if not content:
                continue
            if role == "system":
                continue
            preview = content[:100].replace("\n", " ")
            if len(content) > 100:
                preview += "..."
            lines.append(f"[{role}] {preview}")
        if not lines:
            return "No conversation history."
        return "\n".join(lines[-limit:])

    elif cmd == "/bind":
        # Cross-endpoint conversation binding for passive endpoints: point
        # THIS chat at any conversation (list → pick → its turns run here).
        # First version: DM chats only — group binding semantics (whose
        # binding counts) are deliberately undecided.
        from core.session import conv_bindings
        chat_id = str(ctx.get("chat_id") or "")
        platform = str(ctx.get("platform") or "")
        if not chat_id or not platform:
            return "/bind 仅在网关平台会话中可用。"

        cur = conv_bindings.get_binding(platform, chat_id)
        arg = args.strip()
        if not arg:
            if cur:
                entry = session_store.get_entry(cur)
                title = session_store.get_session_title(entry.session_id) \
                    if entry else None
                return (f"当前聊天已绑定会话:\n  {cur}\n"
                        f"  标题: {title or '(未命名)'}\n"
                        f"用 /bind <序号或 key> 重新绑定,/unbind 解除。")
            rows = session_store.list_sessions(limit=20)
            if not rows:
                return "没有可绑定的会话。"
            lines = ["可绑定的会话(全端) — /bind <序号或 key 尾段>:"]
            for i, r in enumerate(rows, 1):
                key = r.get("session_key", "")
                name = key.split(":")[-1] if key.count(":") >= 4 else key
                ts = (r.get("updated_at") or "")[:16].replace("T", " ")
                lines.append(f"  {i:2d}. {name} — "
                             f"{r.get('title') or '(未命名)'}  ({ts})")
            return "\n".join(lines)

        rows = session_store.list_sessions(limit=30)
        target = None
        if arg.isdigit() and 1 <= int(arg) <= len(rows):
            target = rows[int(arg) - 1].get("session_key")
        else:
            for r in rows:
                if r.get("session_key") == arg or \
                        r.get("session_key", "").rsplit(":", 1)[-1] == arg:
                    target = r["session_key"]
                    break
        if not target:
            return f"未找到 '{arg}'。先发 /bind 看列表。"
        conv_bindings.set_binding(platform, chat_id, target)
        return (f"已绑定会话 {target}。\n"
                f"之后在本聊天的消息会接续该会话的上下文;发 /unbind 解除。")

    elif cmd == "/unbind":
        from core.session import conv_bindings
        chat_id = str(ctx.get("chat_id") or "")
        platform = str(ctx.get("platform") or "")
        if not chat_id or not platform:
            return "/unbind 仅在网关平台会话中可用。"
        conv_bindings.set_binding(platform, chat_id, None)
        return "已解除绑定;本聊天的消息回到独立会话。"

    elif cmd == "/sessions":
        # Single-user product: list every conversation regardless of the
        # endpoint that started it (endpoint shown from the key's namespace
        # segment — sessions no longer store platform columns).
        rows = session_store.list_sessions(limit=30)
        if not rows:
            return "No sessions."
        lines = ["Sessions (most recent first):"]
        for i, r in enumerate(rows, 1):
            title = r.get("title") or "(untitled)"
            ts = (r.get("updated_at") or "")[:16].replace("T", " ")
            key = r.get("session_key", "")
            name = key.split(":")[-1] if key.count(":") >= 4 else key
            lines.append(f"  {i:2d}. {name} — {title}  ({ts}, {r.get('msg_count', 0)} msgs)")
        lines.append(f"\n{len(rows)} session(s); internal cron/delegate sessions hidden. CLI: resume with `xihe chat -r`.")
        return "\n".join(lines)

    elif cmd == "/resume":
        # CLI-only: gateway sessions are bound to the incoming chat_id, so
        # switching is meaningless there — and the CLI REPL intercepts
        # /resume before handle_command (cli_resume owns the interactive
        # menu). Return honestly rather than fall through to a silent no-op.
        return "/resume 仅在 CLI 可用。"

    elif cmd == "/compress":
        compressor = ctx.get("compressor")
        if compressor is None:
            return "Compressor unavailable."
        session_id = _get_session_id(sk)
        if not session_id:
            return "No messages to compress."
        messages = message_store.load_context_messages(session_id)
        if not messages:
            return "No messages to compress."
        if compressor.should_compress(messages):
            compressed = compressor.compress(messages, session_key=sk,
                                             session_id=session_id)
            return (f"Compressed: {len(messages)} -> {len(compressed)} messages. "
                    f"完整历史保留，可在桌面端查看。")
        return "No compression needed (context within limits)."

    elif cmd == "/tools":
        from tools import registry
        lines = ["Available tools:"]
        for entry in sorted(registry._tools.values(), key=lambda e: e.name):
            check_fn = entry.check_fn
            active = not check_fn or check_fn()
            status = "ON" if active else "OFF"
            desc = entry.schema.get("function", {}).get("description", "") if "function" in entry.schema else ""
            short_desc = desc.split("\n")[0][:60] if desc else ""
            lines.append(f"  {entry.name:20s} [{status}] {short_desc}")
        return "\n".join(lines)

    elif cmd == "/clear":
        # Only meaningful in CLI — handled by caller
        return "__CLEAR__"

    elif cmd in ("/quit", "/exit", "/q"):
        return "__QUIT__"

    elif cmd == "/ping":
        return "pong"

    elif cmd == "/login":
        system = args.strip()
        if not system:
            return "Usage: /login <system>\nExample: /login wiki"
        # Return None to let the message flow through to agent.chat()
        # The agent will use browser_login + browser_type/browser_click
        # to help the user log in interactively.
        return None

    elif cmd == "/reload-mcp":
        # Full reload of MCP servers from config (user + project merged). Handles
        # add/remove/change without restarting the gateway. discover_mcp_tools()
        # is idempotent; the live registry means the next message's fresh agent
        # picks up the new toolset automatically — no cached-agent refresh needed.
        from tools.mcp_tool import shutdown_mcp_servers, discover_mcp_tools, get_mcp_status
        try:
            shutdown_mcp_servers()
            discover_mcp_tools()
        except Exception as e:
            return f"MCP reload failed: {e}"
        status = get_mcp_status()
        connected = [s for s in status if s.get("connected")]
        total_tools = sum(s.get("tools", 0) for s in connected)
        msg = f"MCP reloaded: {len(connected)}/{len(status)} server(s) connected, {total_tools} tool(s)."
        offline = [s["name"] for s in status if not s.get("connected")]
        if offline:
            msg += f" Offline: {', '.join(offline)}"
        return msg

    return None


def _notify_serve_reset(session_key: str, origin: str) -> None:
    """Tell the hub a reset happened (it broadcasts session_reset to every
    subscribed endpoint). Best-effort: the bridge runs beside serve."""
    import urllib.request
    try:
        req = urllib.request.Request(
            "http://127.0.0.1:7788/convs/" + urllib.parse.quote(
                str(session_key), safe="") + "/reset?notify=1&origin=" + urllib.parse.quote(origin),
            data=b"{}", method="POST",
            headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=3).read()
    except Exception:
        import logging
        logging.getLogger(__name__).info(
            "serve reset broadcast failed", exc_info=True)
