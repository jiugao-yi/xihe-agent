"""
Chat mode — interactive REPL (ANSI Scroll Region) and single-query.
Interactive REPL uses DECSTBM ANSI Scroll Region to pin input line at bottom.
No alternate screen, output persists to terminal native scrollback.
Support real-time steer during LLM generation, Windows VT console optimized.
"""
import asyncio
import ctypes
import logging
import os
import re
import shutil
import sys
import threading
import time
from core.session import session_store, SessionSource
from typing import Callable, Optional, List, Dict, Any
from pathlib import Path

from core.config import load_config, AGENT_HOME, api_key_missing_message, seed_default_config
from gateway.intent import is_stop_intent
from core.support.approvals import parse_approval_reply
from core.protocols.serve_client import approve_frame, clarify_frame

class Ansi:
    # Style
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RST = "\033[0m"
    # Color
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    CYAN = "\033[36m"
    RED = "\033[31m"

    # Scroll region / Cursor control
    SAVE_CUR = "\033[s"
    RESTORE_CUR = "\033[u"
    CLEAR_LINE = "\033[2K"
    CLEAR_CURSOR_DOWN = "\033[J"

    @staticmethod
    def move_to(row: int, col: int = 1) -> str:
        return f"\033[{row};{col}H"

    @staticmethod
    def set_scroll_region(bottom: int) -> str:
        return f"\033[1;{bottom}r"

    RESET_SCROLL_REGION = "\033[r"

_OUT_LOCK = threading.RLock()


# Match CSI sequences broadly: SGR (colors/styles) AND cursor/scroll-region/ERASE
# codes (\x1b[H \x1b[2J \x1b[2K \x1b[?25l \x1b[1;36m ...). The old pattern only
# stripped `\x1b[...m`, so Rich's non-SGR codes slipped through and left "0m 2m"
# fragments when only part of a sequence was stripped by some terminal layer.
_ANSI_RE = re.compile(r'\x1b\[[0-9;?]*[a-zA-Z]')


# ASCII-safe text: prevent "boxed ?" glyphs on limited console fonts.
#
# cmd.exe (and other VT-less consoles) render any Unicode codepoint their font
# lacks as a boxed "?". LLM replies are full of such glyphs: box-drawing under
# Rich tables/rules, arrows (→), math (≥ ≠ ±), bullets (• ✔), emoji (✅ ❌), etc.
# We can't detect glyph coverage, so we ASCII-fy defensively:
#   - known symbol  -> ASCII equivalent (_ASCII_MAP)
#   - ASCII + CJK ideographs / punctuation / fullwidth -> kept verbatim
#     (Chinese Windows fonts cover these)
#   - anything else (rare symbol / emoji) -> dropped, codepoint logged once
# ANSI escape codes are pure ASCII, so they survive _ascii_safe untouched.
_ASCII_MAP = {
    # box drawing — single
    '─': '-', '━': '=', '│': '|', '┃': '|',
    '┌': '+', '┐': '+', '└': '+', '┘': '+', '├': '+', '┤': '+', '┬': '+', '┴': '+', '┼': '+',
    '╭': '+', '╮': '+', '╰': '+', '╯': '+',
    # box drawing — double
    '═': '=', '║': '|', '╒': '+', '╓': '+', '╔': '+', '╕': '+', '╖': '+', '╗': '+',
    '╘': '+', '╙': '+', '╚': '+', '╛': '+', '╜': '+', '╝': '+', '╞': '+', '╟': '+', '╠': '+',
    '╡': '+', '╢': '+', '╣': '+', '╤': '+', '╥': '+', '╦': '+', '╧': '+', '╨': '+', '╩': '+',
    '╪': '+', '╫': '+', '╬': '+',
    # arrows
    '→': '->', '←': '<-', '↑': '^', '↓': 'v', '↔': '<->', '↕': '^v', '↳': '\\', '↦': '|->',
    '⇒': '=>', '⇐': '<=', '⇔': '<=>', '⇑': '^^', '⇓': 'vv', '⇕': '^v',
    '»': '>>', '«': '<<', '›': '>', '‹': '<',
    # bullets / geometric
    '•': '*', '◦': 'o', '·': '.', '▪': '#', '▫': '-', '■': '#', '□': '[]', '●': '*', '○': 'o',
    '◆': '<>', '◇': '<>', '‣': '>',
    # math / set operators
    '≥': '>=', '≤': '<=', '≠': '!=', '≈': '~', '±': '+-', '∓': '-+', '×': 'x', '÷': '/',
    '√': 'v', '∞': 'inf', '∂': 'd', '∆': 'd', 'Δ': 'D', '∑': 'sum', '∏': 'prod', '∫': 'int',
    '°': ' deg', 'µ': 'u', '‰': '%%', '′': "'", '″': '"', '∇': 'del',
    '∈': ' in ', '∉': ' notin ', '∩': '&', '∪': '|', '⊂': 'sub', '⊃': 'sup',
    '⊆': 'sube', '⊇': 'supe', '∅': '{}', '∀': 'forall', '∃': 'exists',
    # check / cross / marks
    '✓': 'v', '✗': 'x', '✔': 'v', '✕': 'x', '✖': 'x', '☑': '[x]', '☒': '[ ]', '⚠': '[!]',
    # stars
    '★': '*', '☆': '.', '✦': '*', '✧': '.',
    # general punctuation
    '…': '...', '—': '--', '–': '-', '“': '"', '”': '"', '‘': "'", '’': "'",
    '§': 'S', '¶': 'P', '†': '+', '‡': '++', '¿': '?', '¡': '!',
    # currency / marks
    '™': '(TM)', '©': '(c)', '®': '(R)', '¢': 'c', '£': 'L', '€': 'EUR', '¥': 'Y', '¤': '$',
    # superscript / subscript digits
    '⁰': '0', '¹': '1', '²': '2', '³': '3', '⁴': '4', '⁵': '5', '⁶': '6', '⁷': '7', '⁸': '8', '⁹': '9',
    '₀': '0', '₁': '1', '₂': '2', '₃': '3', '₄': '4', '₅': '5', '₆': '6', '₇': '7', '₈': '8', '₉': '9',
    # common emoji in LLM replies (best-effort ASCII)
    '✅': '[v]', '❌': '[x]', '❓': '[?]', '❗': '[!]', '📌': '*', '🎯': '*', '✨': '*', '💡': '*',
    '🔥': '!', '⭐': '*', '🔒': '[lock]', '🔑': '[key]', '✋': '[stop]', '👍': '[ok]', '👎': '[no]',
    '️': '', '︎': '',   # 变体选择符（emoji 修饰）——静默丢弃，不进 drop 日志
}

# Ranges the Chinese Windows console font DOES cover — preserve these verbatim.
_CJK_RANGES = (
    (0x3000, 0x303F),  # CJK symbols & punctuation: 。，！？、：；（）【】《》「」『』〈〉…—·～
    (0x3040, 0x30FF),  # Hiragana, Katakana
    (0x3400, 0x4DBF),  # CJK Unified Extension A
    (0x4E00, 0x9FFF),  # CJK Unified Ideographs (the bulk of Chinese text)
    (0xA000, 0xA4CF),  # Yi
    (0xAC00, 0xD7AF),  # Hangul Syllables
    (0xF900, 0xFAFF),  # CJK Compatibility Ideographs
    (0xFE30, 0xFE4F),  # CJK Compatibility Forms
    (0xFF00, 0xFFEF),  # Fullwidth / Halfwidth forms (！？，．：；ａｂｃ￥￣ etc.)
)
_DROPPED_SEEN: set = set()


def _ascii_safe(s: str) -> str:
    """ASCII-fy glyphs a limited console font renders as boxed "?".

    Keeps ASCII (incl. ANSI escapes) and CJK text; maps known symbols to ASCII;
    drops other exotic glyphs and logs their codepoints once each (so the log
    is self-documenting — check agent.log for "ascii_safe dropped").
    """
    if not s:
        return s
    out = []
    dropped = []
    for ch in s:
        mapped = _ASCII_MAP.get(ch)
        if mapped is not None:
            out.append(mapped)
            continue
        cp = ord(ch)
        if cp < 0x80:  # ASCII — includes ANSI escape sequences
            out.append(ch)
            continue
        if any(lo <= cp <= hi for lo, hi in _CJK_RANGES):
            out.append(ch)  # font covers CJK
            continue
        # exotic glyph the font can't show — drop it; record codepoint once
        if cp not in _DROPPED_SEEN:
            _DROPPED_SEEN.add(cp)
            dropped.append(ch)
    if dropped:
        try:
            logging.getLogger(__name__).info(
                "ascii_safe dropped %d new glyph(s): %s",
                len(dropped), " ".join(f"U+{ord(c):04X}" for c in dropped[:20]),
            )
        except Exception:
            pass
    return "".join(out)


def _capability_summary(caps) -> str:
    """One-line capability digest for the banner, from serve's /health flags
    (capability-driven, never engine names — same contract the desktop uses)."""
    caps = set(caps or [])
    return (" | ".join([
        f"tools:{'on' if 'tools' in caps else 'off'}",
        f"browser:{'on' if 'browser' in caps else 'off'}",
        f"vision:{'on' if 'vision' in caps else 'off'}",
        f"mcp:{'on' if 'mcp' in caps else 'off'}",
    ]) + " | /help=commands /tools=list")


def _detect_vt() -> bool:
    """Decide whether to emit raw ANSI to stdout or strip it first.

    Returns True only with positive evidence that the active stdout is a real,
    VT-capable console. The console mode VT-bit is necessary but NOT sufficient —
    some terminals report the bit set yet render `\x1b[0m` as literal "0m" text
    (observed: cmd.exe under certain wrappers). So we also require isatty and
    let the user override with env vars.

    Config overrides (cli section of config.yaml, highest priority):
      cli.no_ansi: true   -> always strip (force False) — use if you see 0m/2m garbage
      cli.force_ansi: true -> always emit raw ANSI (force True)
    """
    log = logging.getLogger(__name__)
    isatty = bool(getattr(sys.stdout, "isatty", lambda: False)())
    try:
        from core.config import load_config
        _cli = load_config().get("cli") or {}
    except Exception:
        _cli = {}
    off = str(_cli.get("no_ansi") or "").strip().lower()
    on = str(_cli.get("force_ansi") or "").strip().lower()
    if off in ("1", "true", "yes", "on"):
        log.info("VT detect: forced OFF via cli.no_ansi (isatty=%s)", isatty)
        return False
    if on in ("1", "true", "yes", "on"):
        log.info("VT detect: forced ON via cli.force_ansi (isatty=%s)", isatty)
        return True
    if sys.platform != "win32":
        log.info("VT detect: non-win32 isatty=%s -> %s", isatty, isatty)
        return isatty
    try:
        k = ctypes.windll.kernel32
        k.GetStdHandle.restype = ctypes.c_void_p
        k.GetConsoleMode.restype = ctypes.c_int
        k.GetFileType.restype = ctypes.c_uint32
        h = k.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        m = ctypes.c_uint32()
        ok = bool(k.GetConsoleMode(h, ctypes.byref(m)))
        vt_bit = bool(m.value & 0x0004)
        capable = bool(ok and vt_bit and isatty)
        # NOTE: we intentionally do NOT call SetConsoleMode to force-enable VT.
        # Doing so destabilizes prompt_toolkit on cmd.exe's conhost — it raises
        # "[WinError 233] 管道的另一端上无任何进程" and the REPL falls back / the
        # console can die (observed: cmd window closes). VT must already be on
        # (set by the host, e.g. IDEA's PTY) or we strip ANSI. Read-only here.
        log.info("VT detect: isatty=%s handle=%s mode=%s vt_bit=%s -> emit_ansi=%s",
                 isatty, h, hex(m.value), vt_bit, capable)
        # Context (filetype / term env / parent) logged once per startup for
        # diagnosing any future "why no color / why garbage" regressions.
        try:
            ftype = k.GetFileType(h)
            ftype_name = {1: "disk", 2: "char(console)", 3: "pipe"}.get(ftype, str(ftype))
        except Exception as fe:
            ftype_name = f"err:{fe!r}"
        term_env = ",".join(
            f"{ek}={os.environ.get(ek, '')}"
            for ek in ("TERM", "MSYSTEM", "ConEmuPID", "WT_SESSION", "TERM_PROGRAM")
            if os.environ.get(ek)
        ) or "(none)"
        try:
            import psutil
            parent = psutil.Process(os.getpid()).parent().name()
        except Exception:
            parent = f"ppid={os.getppid()}"
        log.info("VT context: filetype=%s encoding=%s term_env=[%s] parent=%s",
                 ftype_name, getattr(sys.stdout, "encoding", None), term_env, parent)
        return capable
    except Exception as e:
        log.info("VT detect: exception=%r isatty=%s -> emit_ansi=False", e, isatty)
        return False


# 提示符可见性 + 光标行状态：prompt()/input() 等待输入期间光标停在
# "xihe (...) > " 行尾——此期间的系统输出若不先断行，会直接粘在提示符行上，
# 与用户输入无法区分。_prompt_visible 由两个 REPL 循环在调用 prompt()/input()
# 前后置位/复位；_broke_for_prompt 标记本轮提示符期是否已断过行（断一次，
# 流式后续不再断）。_cursor_at_bol 跟踪光标是否在行首——绘制下一次提示符前
# 若不在行首（上一轮流式文本没有尾随换行），先补换行再画提示符。
_prompt_visible = False
_broke_for_prompt = False
_cursor_at_bol = True


def cprint(text: str = "", color: str = "", end: str = "\n", emit_func: Optional[Callable[[str], None]] = None):
    """Thread-safe colored print. Route to scroll region emitter or stdout.

    Output is always run through _ascii_safe so box/symbol glyphs never appear
    as boxed "?" — regardless of whether ANSI color is being stripped or kept.
    """
    global _broke_for_prompt, _cursor_at_bol
    buf = f"{color}{text}{Ansi.RST}"
    if end == "\n":
        buf += "\n"
    buf = _ascii_safe(buf)
    _cursor_at_bol = buf.endswith("\n")

    if _prompt_visible:
        if not _broke_for_prompt and not buf.startswith("\n"):
            buf = "\n" + buf
        _broke_for_prompt = True

    if emit_func is not None:
        with _OUT_LOCK:
            emit_func(buf)
    else:
        with _OUT_LOCK:
            sys.stdout.write(buf)
            sys.stdout.flush()

_HIST_PATH = AGENT_HOME / "cli_history"


def load_input_history() -> List[str]:
    if not _HIST_PATH.exists():
        return []
    try:
        lines = [line.rstrip("\n") for line in _HIST_PATH.read_text(encoding="utf-8").splitlines()]
        return [item for item in lines if item.strip()]
    except Exception:
        return []


def append_input_history(text: str, history: List[str]):
    if not text:
        return
    if history and history[-1] == text:
        return
    history.append(text)
    try:
        with open(_HIST_PATH, "a", encoding="utf-8") as f:
            f.write(text + "\n")
    except Exception:
        logging.getLogger(__name__).debug("input history append failed", exc_info=True)

def render_markdown_str(text: str) -> str:
    """Render Markdown to an ANSI string via Rich.

    Box/symbol glyph safety is handled centrally by _ascii_safe (called from
    cprint on the result), so we just render with safe_box=True and return.
    CJK text and ANSI styling are preserved.
    """
    try:
        from rich.console import Console
        from rich.markdown import Markdown
        from io import StringIO

        width = shutil.get_terminal_size().columns
        sio = StringIO()
        # safe_box=True -> Rich prefers ASCII box chars when it can't verify
        # Unicode support; _ascii_safe then cleans up anything that slips through.
        cap = Console(file=sio, force_terminal=True, width=width, safe_box=True)
        cap.print(Markdown(text))
        return sio.getvalue()
    except Exception:
        return text

def _resume_rows(cmd_ctx: Dict[str, Any]) -> list:
    """Conversation rows for the /resume UI — serve's GET /sessions (the CLI
    is an endpoint; it never touches the hub's DB). The instance's resolved
    serve_url comes from cmd_ctx ("url" at boot, repl_client.serve_url
    otherwise) — the hardcoded default would list ANOTHER hub's
    conversations on instance setups."""
    from gateway.cli.client import list_sessions as serve_sessions
    url = cmd_ctx.get("url")
    if not url:
        rc = cmd_ctx.get("repl_client")
        url = rc.serve_url if rc is not None else None
    return serve_sessions(url) if url else []


def pick_session(default_name: str, cmd_ctx: Dict[str, Any]) -> str:
    rows = _resume_rows(cmd_ctx)
    if not rows:
        return default_name

    cprint("Recent sessions (all endpoints) - pick number to resume (Enter=cancel):", Ansi.CYAN + Ansi.BOLD)
    for idx, rec in enumerate(rows, 1):
        title = rec.get("title") or "(未命名)"
        ts = (rec.get("updated_at", ""))[:16].replace("T", " ")
        key = rec.get("session_key", "")
        name = key.split(":")[-1] if key.count(":") >= 4 else key
        msg_cnt = rec.get("msg_count", 0)
        cprint(f"  {idx:2d}. {name} — {title}  {Ansi.DIM}({ts}, {msg_cnt} msgs){Ansi.RST}")

    try:
        choice = input(f"{Ansi.BOLD}{Ansi.CYAN}resume> {Ansi.RST}").strip()
    except (KeyboardInterrupt, EOFError):
        return default_name
    if not choice:
        return default_name
    if choice.isdigit() and 1 <= int(choice) <= len(rows):
        return rows[int(choice) - 1]["session_key"]
    for rec in rows:
        if rec.get("session_key") == choice or \
                rec.get("session_key", "").rsplit(":", 1)[-1] == choice:
            return rec["session_key"]
    return default_name


def cli_resume(cmd_ctx: Dict[str, Any], arg: str):
    rows = _resume_rows(cmd_ctx)

    def resolve_choice(sel: str):
        if sel.isdigit() and 1 <= int(sel) <= len(rows):
            return rows[int(sel) - 1].get("session_key")
        return next((r["session_key"] for r in rows
                     if r.get("session_key") == sel
                     or r.get("session_key", "").rsplit(":", 1)[-1] == sel), None)

    arg = arg.strip()
    if not arg:
        if not rows:
            cprint("No sessions to resume.", Ansi.DIM)
            return
        lines = ["最近的会话(全部入口) — 用 /resume <序号或 key 尾段> 切换:"]
        for i, r in enumerate(rows, 1):
            key = r.get("session_key", "")
            name = key.split(":")[-1] if key.count(":") >= 4 else key
            title = r.get("title") or "(未命名)"
            lines.append(f"  {i:2d}. {name} — {title}")
        cprint("\n".join(lines))
        return

    target_key = resolve_choice(arg)
    if not target_key:
        cprint(f"Not found: '{arg}'. Use /resume <number/key>", Ansi.DIM)
        return

    # Key-direct: the chosen session_key IS the conversation — turns run on
    # it regardless of which endpoint started it; CLI becomes another view of
    # the same history.
    cmd_ctx["session_key"] = target_key
    # Client mode: re-point the live link, or the next turn still addresses
    # the conversation this REPL started with.
    rc = cmd_ctx.get("repl_client")
    if rc is not None and not rc.switch_session(target_key):
        cprint(f"⚠ 已指向 {target_key}；链路重连中，稍候自动生效"
               "（长时间无效再重启 xihe chat）", Ansi.YELLOW)
        return
    row = next((r for r in rows if r.get("session_key") == target_key), None)
    title = row.get("title") if row else None
    cprint(f"[OK] switched to {target_key} {title or '(unnamed)'}", Ansi.GREEN,
           emit_func=cmd_ctx.get("emit"))



def handle_during_turn(text: str, repl_client, cmd_ctx: Dict[str, Any]):
    """Input arriving WHILE a turn streams: interrupts / commands / steers,
    all forwarded over the client link (serve owns the turn)."""
    text = text.strip()
    if not text:
        return
    head = ""
    if text.startswith("/"):
        head = text.split(maxsplit=1)[0].lower()

    if is_stop_intent(text):
        repl_client.interrupt()
        cprint("[STOP] interrupt requested", Ansi.YELLOW)
        return
    if head == "/resume":
        cli_resume(cmd_ctx, text[len("/resume"):])
        return
    if head:
        result = repl_client.command(text)
        if result is None:
            cprint("⏳ serve 未就绪，命令未执行", Ansi.YELLOW)
            return
        if result.get("handled"):
            reply = result.get("reply")
            if reply:
                cprint(reply)
            return
        # Unrecognized command → treat as a steer
    if parse_approval_reply(text) is not None and repl_client.pending_approval_id:
        repl_client.mark_self_verdict(repl_client.pending_approval_id)
    repl_client.steer(text)
    preview = text[:60]
    cprint(f"[steer] received: {preview}", Ansi.DIM)


class _TurnRenderer:
    """Stream event → terminal rendering — shared by live REPL turns and the
    idle pump (cross-endpoint turns / resets arriving while the prompt sits).
    ``finalize`` prints the final text on complete: idle turns have no worker
    to do it post-return, live turns let the worker own that logic."""

    def __init__(self, emit_func, finalize: bool = False,
                 prompt_prefix: str = "xihe > "):
        self._emit = emit_func
        self._finalize = finalize
        self._prompt = prompt_prefix
        self.streamed = False   # any text_delta rendered → final needn't re-print
        self._resolved_seen: dict = {}   # (group, reason) → 上次回显时刻（2s 去重）
        self._seen_groups: set = {}   # 已打印过的审批组 id（成员加入整卡重推 → 幂等跳过）

    def __call__(self, ev: dict):
        etype = ev.get("type")
        if etype == "text_delta":
            t = ev.get("text") or ""
            if t:
                self.streamed = True
                cprint(t, Ansi.GREEN, end="", emit_func=self._emit)
        elif etype == "thought_delta":
            t = ev.get("text") or ""
            if t:
                cprint(t, Ansi.DIM, end="", emit_func=self._emit)
        elif etype == "tool_call":
            cprint(f"\n  * {ev.get('name') or ''}", Ansi.DIM, emit_func=self._emit)
        elif etype == "turn_start":
            # Cross-endpoint turn (bridge/desktop initiated): the triggering
            # input arrives as an event — the sender showed it locally, this
            # terminal renders it. Replayed history is filtered upstream.
            self.streamed = False   # new round — streamed state restarts
            t = ev.get("text") or ""
            origin = ev.get("origin") or ""
            if t and origin and origin != "cli":
                cprint(f"\n{self._prompt}{t}", Ansi.BOLD + Ansi.CYAN,
                                       emit_func=self._emit)
            reason = ev.get("auto_reset")
            if reason:
                label = {"idle": "闲置超时", "daily": "每日重置",
                         "manual": "手动"}.get(reason, reason)
                cprint(f"\n──── 上下文已重置（{label}）────", Ansi.DIM,
                       emit_func=self._emit)
        elif etype == "session_reset":
            # Cross-endpoint reset: draw the round divider (own /reset already
            # answered 已重置 ✅ on the command reply).
            origin = ev.get("origin") or ""
            if origin != "cli":
                cprint("\n──── 上下文已重置 ────", Ansi.DIM, emit_func=self._emit)
        elif etype == "approval_request":
            # 组卡幂等：成员加入时整卡重推——已打印过的组 id 跳过
            gid = ev.get("id")
            if gid in self._seen_groups:
                return
            self._seen_groups.add(gid)
            cprint("\n危险操作待确认", Ansi.YELLOW + Ansi.BOLD, emit_func=self._emit)
            cprint(f"  {ev.get('summary') or ''}", Ansi.YELLOW, emit_func=self._emit)
            members = ev.get("members") or []
            if len(members) > 1:
                for m in members:
                    cprint(f"  - {m.get('summary') or m.get('name') or '?'}",
                           Ansi.YELLOW, emit_func=self._emit)
                cprint("  （y/n/a 作用于以上全部待批项）", Ansi.DIM, emit_func=self._emit)
            cprint("  输入 y 批准 / n 拒绝 / a 本会话不再询问", Ansi.DIM,
                   emit_func=self._emit)
        elif etype == "clarify_request":
            cprint("\n需要你的回答", Ansi.CYAN + Ansi.BOLD, emit_func=self._emit)
            cprint(f"  {ev.get('question') or ''}", Ansi.CYAN, emit_func=self._emit)
            opts = ev.get("options") or []
            for i, o in enumerate(opts):
                cprint(f"  {i + 1}. {o}", Ansi.DIM, emit_func=self._emit)
            if opts:
                cprint("  （输入编号或原文回复）", Ansi.DIM, emit_func=self._emit)
        elif etype == "approval_resolved":
            # 跨端裁决回显：别的端批/拒的这里补一条（自己投的跳过——
            # 工具结果行已可见）。组裁决多条同文按 (group, reason) 2s 折叠。
            if ev.get("_self"):
                return
            import time as _t
            now = _t.monotonic()
            reason = str(ev.get("reason") or "")
            key = (str(ev.get("group") or ev.get("id")), reason)
            if now - self._resolved_seen.get(key, 0) < 2:
                return
            self._resolved_seen = {k: v for k, v in
                                   self._resolved_seen.items()
                                   if now - v < 2}
            self._resolved_seen[key] = now
            label = "已批准" if ev.get("approved") else "已拒绝"
            cprint(f"\n{label}（{reason}）",
                   Ansi.GREEN if ev.get("approved") else Ansi.RED,
                   emit_func=self._emit)
        elif etype == "error":
            cprint(f"\n错误：{ev.get('message') or 'error'}", Ansi.RED, emit_func=self._emit)
        elif etype == "complete" and self._finalize:
            cprint(emit_func=self._emit)
            final_text = ev.get("text") or ""
            if final_text and not self.streamed:
                cprint(render_markdown_str(final_text), emit_func=self._emit)


def _run_client_turn(repl_client, text: str, plan_mode: bool,
                     set_running: Callable[[bool], None],
                     emit_func, prompt_prefix: str = "xihe > ") -> None:
    """One REPL turn over the serve client link. Rendered from the live
    event stream (approval/clarify prompts print; the y/n/a reply rides the
    steer frame — serve folds it onto the pending approval). A failed link
    returns None and the REPL stays in client mode (the user retries; serve
    restarts auto-reconnect at the next turn attempt)."""
    renderer = _TurnRenderer(emit_func, prompt_prefix=prompt_prefix)

    def worker():
        set_running(True)
        try:
            final = repl_client.turn(text, on_event=renderer)
            if final is None:
                # None = link failure OR 600s timeout (the turn may still be
                # running on serve — approvals can hold it open); both land
                # here, neither means "restart serve".
                cprint("(未获得回复：连接失败或超时（轮次可能仍在 serve 上运行，"
                       "可在该会话其他端继续或等待）)",
                       Ansi.YELLOW, emit_func=emit_func)
            elif final and not renderer.streamed:
                # Deltas streamed live when the model produced them; a final
                # the stream never delivered (unstreamed api-error text) still
                # prints here — never silently drop the turn's answer.
                cprint(render_markdown_str(final), emit_func=emit_func)
            elif renderer.streamed:
                cprint(emit_func=emit_func)
        finally:
            set_running(False)

    threading.Thread(target=worker, daemon=True).start()


def run_hybrid(repl_client, cmd_ctx: Dict[str, Any], version: str):
    import msvcrt
    from prompt_toolkit import PromptSession
    from prompt_toolkit.history import FileHistory
    from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
    from prompt_toolkit.formatted_text import HTML
    from prompt_toolkit.patch_stdout import patch_stdout

    try:
        prompt_session = PromptSession(
            history=FileHistory(str(_HIST_PATH)),
            auto_suggest=AutoSuggestFromHistory(),
        )
    except Exception as e:
        raise ImportError(f"prompt toolkit init failed: {e}")

    # /resume re-points the live link through cmd_ctx (the only path that can
    # reach it from the command handlers).
    cmd_ctx["repl_client"] = repl_client
    from gateway.cli.client import health
    info = health(repl_client.serve_url) or {}
    model_name = info.get("model") or "?"
    running = [False]
    prompt_html = HTML(f'<ansicyan><b>xihe ({model_name}) > </b></ansicyan>')

    # Detect if ANSI works; if not, strip color codes to avoid "0m 2m" garbage.
    # Full diagnostic logging lives inside _detect_vt(). If you still see stray
    # "0m"/"2m" fragments, set cli.no_ansi: true in config.yaml to force plain.
    _ansi_ok = _detect_vt()
    logging.getLogger(__name__).info("REPL mode=client emit_ansi=%s", _ansi_ok)
    def _plain_emit(s):
        with _OUT_LOCK:
            # Strip ANSI codes, then ASCII-fy any glyph the font can't render.
            cleaned = _ascii_safe(_ANSI_RE.sub('', s))
            sys.stdout.write(cleaned)
            sys.stdout.flush()
    _emit = None if _ansi_ok else _plain_emit
    cmd_ctx["emit"] = _emit

    def print_banner():
        banner = f"""{Ansi.BOLD}{Ansi.CYAN}X   X IIIII H   H EEEEE
 X X    I   HHHHH E
  X     I   H   H EEEE
 X X    I   H   H E
X   X IIIII H   H EEEEE
{Ansi.RST}{Ansi.DIM}  Xihe Agent v{version} — serve client{Ansi.RST}
 Up/Dn=history; type during turn=steer; ESC/Ctrl+C=interrupt; /quit=exit"""
        cprint(banner, emit_func=_emit)
        cprint(f"Model: {model_name}", Ansi.DIM, emit_func=_emit)
        cprint(_capability_summary(info.get("capabilities")), Ansi.DIM, emit_func=_emit)
    print_banner()

    # Idle stream rendering — the pump delivers cross-endpoint turns/resets
    # while the prompt sits; without this the CLI is mute for turns another
    # endpoint starts. patch_stdout routes prints above the prompt line, but
    # its proxy mangles raw ANSI (ESC -> '?') on VT terminals — enable it
    # ONLY when output is already ANSI-stripped (no-ansi / non-VT).
    repl_client.on_idle_event = _TurnRenderer(
        _emit, finalize=True, prompt_prefix=f"xihe ({model_name}) > ")
    if not _ansi_ok:
        _stdout_cm = patch_stdout()
        _stdout_cm.__enter__()
    else:
        _stdout_cm = None

    try:
        while True:
            global _prompt_visible, _broke_for_prompt, _cursor_at_bol
            try:
                # 上一轮流式文本可能没有尾随换行——画提示符前先回到行首，
                # 用户输入独占一行
                if not _cursor_at_bol:
                    cprint(emit_func=_emit)
                _prompt_visible = True
                _broke_for_prompt = False
                line = prompt_session.prompt(prompt_html)
            except (EOFError, KeyboardInterrupt):
                cprint("\nBye!", Ansi.DIM, emit_func=_emit)
                break
            finally:
                _prompt_visible = False
            text = line.strip()
            if not text:
                continue

            # 审批直答：主提示符下的 y/n/a 作用于该会话未决审批（轮次结束
            # 后的补答入口；turn 进行中的输入走 handle_during_turn 折复）。
            verdict = parse_approval_reply(text)
            if verdict is not None and repl_client.pending_approval_id:
                approved = verdict is not False
                always = verdict == "always"
                repl_client.mark_self_verdict(repl_client.pending_approval_id)
                repl_client.send_control(approve_frame(
                    repl_client.session_key, repl_client.pending_approval_id,
                    approved=approved, always=always))
                continue

            if repl_client.pending_clarify and not text.startswith("/"):
                qid, options = repl_client.pending_clarify
                answer = text
                if text.isdigit() and 1 <= int(text) <= len(options):
                    # 纯数字 → 对应选项原文（模型读到的是选项内容，不是序号）
                    answer = options[int(text) - 1]
                repl_client.send_control(clarify_frame(
                    repl_client.session_key, qid, answer))
                repl_client.pending_clarify = None
                continue
            plan_next = False
            if text.startswith("/"):
                head = text.split(maxsplit=1)[0].lower()
                if head == "/resume":
                    cli_resume(cmd_ctx, text[len("/resume"):])
                    continue
                elif head == "/plan":
                    text = text[len("/plan"):].strip()
                    if not text:
                        cprint("Usage: /plan <task> — read-only planning turn, "
                               "approval auto-starts execution", Ansi.DIM, emit_func=_emit)
                        continue
                    plan_next = True
                else:
                    result = repl_client.command(text)
                    if result is None:
                        cprint("⏳ serve 未就绪，命令未执行", Ansi.YELLOW, emit_func=_emit)
                        continue
                    if result.get("handled"):
                        action = result.get("action")
                        if action == "quit":
                            cprint("Bye!", Ansi.DIM, emit_func=_emit)
                            break
                        elif action == "clear":
                            os.system("cls" if sys.platform == "win32" else "clear")
                        reply = result.get("reply")
                        if reply:
                            cprint(reply, emit_func=_emit)
                        continue
                    # handled:false → unrecognized command, a turn answers it

            _run_client_turn(repl_client, text, plan_next,
                             lambda b: running.__setitem__(0, b),
                             _emit, prompt_prefix=f"xihe ({model_name}) > ")

            steer_buf = []
            while running[0]:
                while msvcrt.kbhit():
                    ch = msvcrt.getwch()
                    if ch == "\r":
                        cprint("\n", emit_func=_emit)
                        steer_text = "".join(steer_buf).strip()
                        steer_buf.clear()
                        if steer_text:
                            # The verdict/steer rides a control frame; serve
                            # folds y/n/a onto the pending approval.
                            handle_during_turn(steer_text, repl_client, cmd_ctx)
                    elif ch == "\x08":
                        if steer_buf:
                            steer_buf.pop()
                            sys.stdout.write("\b \b")
                            sys.stdout.flush()
                    elif ch in ("\x03", "\x1b"):
                        repl_client.interrupt()
                        cprint("\n[STOP] interrupting...", Ansi.YELLOW, emit_func=_emit)
                    elif ch in ("\x00", "\xe0"):
                        if msvcrt.kbhit():
                            msvcrt.getwch()
                    elif ch >= " ":
                        steer_buf.append(ch)
                        sys.stdout.write(ch)
                        sys.stdout.flush()
                time.sleep(0.02)
            cprint(emit_func=_emit)
    finally:
        if _stdout_cm is not None:
            _stdout_cm.__exit__(None, None, None)
        repl_client.close()

def run_fallback(repl_client, cmd_ctx: Dict[str, Any], version: str):
    """Plain-input REPL (no prompt_toolkit): same client behavior, less UX —
    no up/down history, no mid-turn typing (steer/interrupt unavailable)."""
    from gateway.cli.client import health
    info = health(repl_client.serve_url) or {}
    model_name = info.get("model") or "?"
    running = [False]

    def print_banner():
        banner = f"""{Ansi.BOLD}{Ansi.CYAN}Xihe Agent v{version} (plain-input client mode){Ansi.RST}
Model: {model_name}
 /quit=exit. NOTE: no steer/interrupt in this mode!"""
        cprint(banner)
        cprint(_capability_summary(info.get("capabilities")), Ansi.DIM)
    print_banner()

    # Plain-input fallback still shows cross-endpoint turns (prints may
    # garble the raw input() line — cosmetic, text itself survives).
    repl_client.on_idle_event = _TurnRenderer(None, finalize=True,
                                               prompt_prefix="xihe > ")

    try:
        while True:
            global _prompt_visible, _broke_for_prompt, _cursor_at_bol
            try:
                if not _cursor_at_bol:
                    cprint()
                _prompt_visible = True
                _broke_for_prompt = False
                line = input(f"{Ansi.BOLD}{Ansi.CYAN}xihe> {Ansi.RST}")
            except (EOFError, KeyboardInterrupt):
                cprint("\nBye!", Ansi.DIM)
                break
            finally:
                _prompt_visible = False
            text = line.strip()
            if not text:
                continue
            # 审批直答：主提示符下的 y/n/a 作用于该会话未决审批（轮次结束
            # 后的补答入口；turn 进行中的输入走 handle_during_turn 折复）。
            verdict = parse_approval_reply(text)
            if verdict is not None and repl_client.pending_approval_id:
                approved = verdict is not False
                always = verdict == "always"
                repl_client.mark_self_verdict(repl_client.pending_approval_id)
                repl_client.send_control(approve_frame(
                    repl_client.session_key, repl_client.pending_approval_id,
                    approved=approved, always=always))
                continue
            if repl_client.pending_clarify and not text.startswith("/"):
                qid, options = repl_client.pending_clarify
                answer = text
                if text.isdigit() and 1 <= int(text) <= len(options):
                    # 纯数字 → 对应选项原文（模型读到的是选项内容，不是序号）
                    answer = options[int(text) - 1]
                repl_client.send_control(clarify_frame(
                    repl_client.session_key, qid, answer))
                repl_client.pending_clarify = None
                continue
            plan_next = False
            if text.startswith("/"):
                head = text.split(maxsplit=1)[0].lower()
                if head == "/resume":
                    cli_resume(cmd_ctx, text[len("/resume"):])
                    continue
                if head == "/plan":
                    text = text[len("/plan"):].strip()
                    if not text:
                        cprint("Usage: /plan <task>", Ansi.DIM)
                        continue
                    plan_next = True
                else:
                    result = repl_client.command(text)
                    if result is None:
                        cprint("⏳ serve 未就绪，命令未执行", Ansi.YELLOW)
                        continue
                    if result.get("handled"):
                        action = result.get("action")
                        if action == "quit":
                            cprint("Bye!", Ansi.DIM)
                            break
                        elif action == "clear":
                            os.system("cls" if sys.platform == "win32" else "clear")
                        reply = result.get("reply")
                        if reply:
                            cprint(reply)
                        continue
                    # handled:false → unrecognized command, a turn answers it
            _run_client_turn(repl_client, text, plan_next,
                             lambda b: running.__setitem__(0, b), None,
                             prompt_prefix="xihe > ")
            while running[0]:
                time.sleep(0.05)
    except (EOFError, KeyboardInterrupt):
        pass
    finally:
        repl_client.close()


def run_chat(args):
    from core.logging_config import setup_logging
    from core.version import VERSION

    config = load_config(getattr(args, "config", None))
    seeded = seed_default_config(getattr(args, "config", None))
    if not config.get("api_key"):
        print(api_key_missing_message(getattr(args, "config", None), seeded=seeded),
              file=sys.stderr)
        return 1

    from core.agent.mock_client import mock_enabled
    if mock_enabled(config):
        cprint("⚠ LLM mock 已启用 — 模型应答均为假数据（脚本+兜底），勿用于真实任务",
               Ansi.YELLOW)

    setup_logging(level=logging.WARNING, also_file=True, file_level=logging.INFO,
                  log_file=AGENT_HOME / "cli.log")

    # The CLI owns no kernel — turns, tools and commands all answer on serve.
    # Like the gateway bridge, an endpoint spawns the hub it needs (detached;
    # whoever starts first brings it up).
    from core.support.serve_spawn import ensure_serve, serve_url
    url = serve_url(config)
    if not asyncio.run(ensure_serve(url, getattr(args, "config", None))):
        print(f"serve 启动失败（{url}）：请查看 {AGENT_HOME / 'agent-serve.log'}",
              file=sys.stderr)
        return 2

    from datetime import datetime
    from gateway.cli.client import ReplClient

    fresh_session_id = f"auto_{datetime.now():%Y%m%d_%H%M%S}"
    picked_key = None  # a /resume pick IS a full session_key — used key-direct
    if getattr(args, "session", None):
        session_name = args.session
    elif getattr(args, "resume", False) and getattr(args, "query", None) is None:
        # Boot-time /resume: repl_client doesn't exist yet, but the instance
        # url is already resolved (serve_url(config)) — the picker must see
        # THIS hub's sessions, not the hardcoded default.
        picked = pick_session(fresh_session_id, {"repl_client": None, "url": url})
        if picked != fresh_session_id:
            picked_key = picked
        session_name = fresh_session_id
    else:
        session_name = fresh_session_id

    # Key issuance: picked key used as-is; --session 与 fresh 都本地派生（与
    # -s 同语义，纯字符串推导）。--session 命中的既有会话按其绑定走；全新
    # 会话首条消息时才落库 + 惰性绑定启动目录，避免堆积 0 消息空会话。
    if picked_key:
        session_key = picked_key
    else:
        cli_source = SessionSource(platform="cli", chat_id=session_name,
                                   chat_type="dm")
        session_key = session_store.build_key(cli_source)

    # Fresh sessions (incl. a -s name never used before) take the CLI launch
    # dir as their cwd, workspace-bound on the first send — Claude-Code
    # "current dir" semantics. The FIRST binding is sticky: /resume picks and
    # reused -s sessions keep the binding they already carry, whatever dir
    # the later launch happens to run from.
    launch_dir = os.getcwd() if not picked_key else None
    repl_client = ReplClient(session_key, url,
                             config_path=getattr(args, "config", None),
                             launch_dir=launch_dir)
    if not repl_client.connect():
        print(f"serve 连接失败（{url}）：请查看 {AGENT_HOME / 'agent-serve.log'}",
              file=sys.stderr)
        return 2

    query = getattr(args, "query", None)
    if query:
        # One-shot: one turn over the client link, streamed to the terminal.
        # Same renderer as the REPL (finalize=True — no worker prints the
        # final post-return, the complete event handler does it here).
        try:
            final = repl_client.turn(query,
                                     on_event=_TurnRenderer(None, finalize=True,
                              prompt_prefix="xihe > "))
        finally:
            repl_client.close()
        if final is None:
            # None = link failure OR 600s timeout (turn may still be running
            # on serve — approvals can hold it open); both land here.
            print("(未获得回复：连接失败或超时（轮次可能仍在 serve 上运行）— retry)",
                  file=sys.stderr)
            return 1
        cprint()
        return 0

    # Interactive REPL — prompt_toolkit mode as default (works on all terminals).
    # "url" rides cmd_ctx from the start: run_fallback (PromptSession init
    # failed, repl_client not yet in ctx) must still resolve /resume rows
    # against THIS instance's hub, not the hardcoded default.
    cmd_ctx = {"session_key": session_key, "url": url}
    try:
        run_hybrid(repl_client, cmd_ctx, VERSION)
    except Exception as e:
        logging.getLogger(__name__).warning(
            "Hybrid unavailable: %s, fallback to plain input", e)
        run_fallback(repl_client, cmd_ctx, VERSION)
    return 0