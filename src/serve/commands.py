"""Slash-command executor — serve-side.

The serve process is the only kernel holder, so it is also the only place a
command can be answered truthfully (turn_control's active agents, the tool
registry, the scheduler and the MCP manager are all process-local state that
bridge/CLI processes don't have). Endpoints forward `POST /command`; this
module parses and executes.

`handle_command` returns a structured result, never a bare string:

  {"handled": bool,              # False → the caller sends the raw text to the
                                 #         agent instead (/login, unknown /cmd)
   "reply": str | None,          # the user-facing answer
   "action": None|"clear"|"quit",# caller-local UI action (CLI only)
   "reset": bool}                # caller must fan a session_reset event
                                 # (the serve endpoint does the _fanout)

ctx contract (supplied by the endpoint):
  config       full config dict (serve's own)
  session_key  the conversation the command addresses
  chat_id / platform  gateway endpoint identity — required by /bind /unbind
  compressor   SharedContext's ContextCompressor (/compress)
  origin       calling endpoint id ("cli"/"wecom"/... — /status shows it)
  turn_busy    True while a turn holds the conversation lock (/compress guard)
"""

import asyncio
import logging

from aiohttp import web

from core.session import message_store, session_store

logger = logging.getLogger(__name__)


def _result(reply=None, handled=True, action=None, reset=False) -> dict:
    return {"handled": handled, "reply": reply, "action": action,
            "reset": reset}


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


def handle_command(text: str, ctx: dict) -> dict:
    """Parse and execute a slash command against serve-side state."""
    parts = text.split(maxsplit=1)
    cmd = parts[0].lower()
    args = parts[1].strip() if len(parts) > 1 else ""

    config = ctx.get("config") or {}
    sk = ctx.get("session_key", "default")

    if cmd in ("/new", "/reset"):
        if session_store.reset_session(sk) is None:
            return _result("会话不存在，无需重置。")
        return _result("已重置 ✅（上下文已清空，历史消息仍可查看）", reset=True)

    elif cmd in ("/stop", "/cancel"):
        # Interrupt the active turn without starting a new one. Platform
        # adapters usually catch stop intents out-of-band (gateway.intent)
        # before anything reaches here; this is the fallback path.
        from core.agent.turn_control import interrupt_session
        if interrupt_session(sk):
            logger.info("User requested stop for session %s", sk)
            return _result("⏹ 已发送停止信号，正在中断当前任务...")
        return _result("没有正在运行的任务。")

    elif cmd == "/title":
        session_id = _get_session_id(sk)
        if not args:
            title = session_store.get_session_title(session_id) or "(untitled)" if session_id else "(no session)"
            return _result(f"Current title: {title}")
        if session_id:
            session_store.set_session_title(session_id, args.strip())
            return _result(f"Title set: {args.strip()}")
        return _result("No active session.")

    elif cmd == "/help":
        return _result("\n".join([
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
        ]))

    elif cmd == "/model":
        if not args:
            models = _list_models(config)
            lines = ["Available models:"]
            for m in models:
                marker = " *" if m["current"] else ""
                desc = f" ({m['description']})" if m["description"] else ""
                lines.append(f"  {m['name']}{desc}{marker}")
            lines.append(f"\nCurrent: {_effective_model(config, sk)}")
            return _result("\n".join(lines))

        model_name = args.strip()
        available = {m["name"] for m in _list_models(config)}
        if available and model_name not in available:
            return _result(f"Unknown: {model_name}\nAvailable: {', '.join(sorted(available))}")

        _switch_model(config, sk, model_name)
        ctx_len = _context_length(config, model_name)
        return _result(f"Switched to {model_name} (context: {ctx_len // 1000}K)")

    elif cmd == "/status":
        model = _effective_model(config, sk)
        ctx_len = _context_length(config, model)
        origin = str(ctx.get("origin") or "serve")
        session_id = _get_session_id(sk)
        title = session_store.get_session_title(session_id) or "(untitled)" if session_id else "(no session)"
        lines = [
            f"Session: {sk}",
            f"Title: {title}",
            f"Origin: {origin}",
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
        return _result("\n".join(lines))

    elif cmd == "/history":
        # Transcript spans reset rounds — pre-reset messages stay visible;
        # the agent's own context remains scoped to the current round.
        messages = message_store.load_transcript(sk)
        if not messages:
            return _result("No conversation history.")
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
            return _result("No conversation history.")
        return _result("\n".join(lines[-limit:]))

    elif cmd == "/bind":
        # Cross-endpoint conversation binding for passive endpoints: point
        # THIS chat at any conversation (list → pick → its turns run here).
        # First version: DM chats only — group binding semantics (whose
        # binding counts) are deliberately undecided.
        from core.session import conv_bindings
        chat_id = str(ctx.get("chat_id") or "")
        platform = str(ctx.get("platform") or "")
        if not chat_id or not platform:
            return _result("/bind 仅在网关平台会话中可用。")

        cur = conv_bindings.get_binding(platform, chat_id)
        arg = args.strip()
        if not arg:
            if cur:
                entry = session_store.get_entry(cur)
                title = session_store.get_session_title(entry.session_id) \
                    if entry else None
                return _result(f"当前聊天已绑定会话:\n  {cur}\n"
                               f"  标题: {title or '(未命名)'}\n"
                               f"用 /bind <序号或 key> 重新绑定,/unbind 解除。")
            rows = session_store.list_sessions(limit=20)
            if not rows:
                return _result("没有可绑定的会话。")
            lines = ["可绑定的会话(全端) — /bind <序号或 key 尾段>:"]
            for i, r in enumerate(rows, 1):
                key = r.get("session_key", "")
                name = key.split(":")[-1] if key.count(":") >= 4 else key
                ts = (r.get("updated_at") or "")[:16].replace("T", " ")
                lines.append(f"  {i:2d}. {name} — "
                             f"{r.get('title') or '(未命名)'}  ({ts})")
            return _result("\n".join(lines))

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
            return _result(f"未找到 '{arg}'。先发 /bind 看列表。")
        conv_bindings.set_binding(platform, chat_id, target)
        # 桥的流订阅随绑定走：通知桥 attach 新会话的事件流（否则改绑后新
        # 会话的 turn 永远推不到该聊天——订阅只在重连时按绑定重建）。
        ctx.setdefault("bridge_subscribe", []).append(target)
        return _result(f"已绑定会话 {target}。\n"
                       f"之后在本聊天的消息会接续该会话的上下文;发 /unbind 解除。")

    elif cmd == "/unbind":
        from core.session import conv_bindings
        chat_id = str(ctx.get("chat_id") or "")
        platform = str(ctx.get("platform") or "")
        if not chat_id or not platform:
            return _result("/unbind 仅在网关平台会话中可用。")
        cur = conv_bindings.get_binding(platform, chat_id)
        conv_bindings.set_binding(platform, chat_id, None)
        if cur:
            # 旧订阅同步摘除：解除后该会话的 turn 不应再推给本聊天
            ctx.setdefault("bridge_unsubscribe", []).append(cur)
        return _result("已解除绑定;本聊天的消息回到独立会话。")

    elif cmd == "/sessions":
        # Single-user product: list every conversation regardless of the
        # endpoint that started it (endpoint shown from the key's namespace
        # segment — sessions no longer store platform columns).
        rows = session_store.list_sessions(limit=30)
        if not rows:
            return _result("No sessions.")
        lines = ["Sessions (most recent first):"]
        for i, r in enumerate(rows, 1):
            title = r.get("title") or "(untitled)"
            ts = (r.get("updated_at") or "")[:16].replace("T", " ")
            key = r.get("session_key", "")
            name = key.split(":")[-1] if key.count(":") >= 4 else key
            lines.append(f"  {i:2d}. {name} — {title}  ({ts}, {r.get('msg_count', 0)} msgs)")
        lines.append(f"\n{len(rows)} session(s); internal cron/delegate sessions hidden. CLI: resume with `xihe chat -r`.")
        return _result("\n".join(lines))

    elif cmd == "/resume":
        # CLI-only: the CLI REPL intercepts /resume before forwarding (its
        # interactive menu lives client-side, list from GET /sessions).
        # Answer honestly rather than fall through to a silent no-op.
        return _result("/resume 仅在 CLI 可用。")

    elif cmd == "/compress":
        compressor = ctx.get("compressor")
        if compressor is None:
            return _result("Compressor unavailable.")
        if ctx.get("turn_busy"):
            return _result("任务运行中，稍后再压缩。")
        session_id = _get_session_id(sk)
        if not session_id:
            return _result("No messages to compress.")
        messages = message_store.load_context_messages(session_id)
        if not messages:
            return _result("No messages to compress.")
        if compressor.should_compress(messages):
            compressed = compressor.compress(messages, session_key=sk,
                                             session_id=session_id)
            return _result(f"Compressed: {len(messages)} -> {len(compressed)} messages. "
                           f"完整历史保留，可在桌面端查看。")
        return _result("No compression needed (context within limits).")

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
        return _result("\n".join(lines))

    elif cmd == "/clear":
        # Caller-local UI action (CLI clears the screen). Served here so a
        # client that forgets to intercept locally can't leak the text to
        # the agent.
        return _result(action="clear")

    elif cmd in ("/quit", "/exit", "/q"):
        return _result(action="quit")

    elif cmd == "/ping":
        return _result("pong")

    elif cmd == "/login":
        system = args.strip()
        if not system:
            return _result("Usage: /login <system>\nExample: /login wiki")
        # Not handled: the raw text flows to the agent, which drives
        # browser_login + browser_type/browser_click interactively.
        return _result(handled=False)

    # Unknown slash command: not handled — the caller sends the text to the
    # agent (a turn answers it). Same semantics the bridge had pre-migration.
    return _result(handled=False)


class CommandsMixin:
    """Mixin into ServeApp — the POST /command endpoint every endpoint
    (bridge / CLI) forwards its slash commands to."""

    async def command(self, request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        text = str((body or {}).get("command") or "").strip()
        session_key = str((body or {}).get("session_key") or "")
        if not text or not session_key:
            return web.json_response(
                {"error": "command and session_key are required"}, status=400)
        origin = str((body or {}).get("origin") or "serve")
        ctx = {
            "config": self.config,
            "session_key": session_key,
            "chat_id": str((body or {}).get("chat_id") or ""),
            "platform": str((body or {}).get("platform") or ""),
            "compressor": self.ctx.compressor,
            "origin": origin,
            # /compress must not rewrite history under a live turn
            "turn_busy": self._conv_turn_lock(session_key).locked(),
        }
        # DB writes (+ /compress's aux LLM call) run off-loop: a stalled
        # command must not freeze WS streaming (same rule as reset_session).
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(None, handle_command, text, ctx)
        # /bind /unbind 改绑后同步桥的流订阅（订阅挂在桥的 STREAM 链接上，
        # 靠 bridge_attach/重连时按绑定重建——绑定变更必须显式推送）。
        platform = str(ctx.get("platform") or "")
        ws = self._bridge_links.get(platform) if platform else None
        if ws is not None:
            for key in ctx.get("bridge_subscribe") or []:
                await self._safe_send(ws, {"type": "subscribe",
                                           "session_key": key})
            for key in ctx.get("bridge_unsubscribe") or []:
                await self._safe_send(ws, {"type": "unsubscribe",
                                           "session_key": key})
        if result.get("reset"):
            await self._fanout(session_key, {
                "type": "session_reset", "session_key": session_key,
                "origin": origin})
        return web.json_response({
            "handled": bool(result.get("handled")),
            "reply": result.get("reply"),
            "action": result.get("action"),
        })


def add_routes(router, app):
    """The command face's route. ``app`` is the ServeApp instance."""
    router.add_post("/command", app.command)
