"""Cron scheduling subsystem (service).

Jobs store (cron/jobs.json), the scheduler loop,
the three execution modes (no_agent script / script-feeding-prompt /
prompt-only with a fresh agent per run), delivery resolution, and the
approval-callback wiring. The agent-facing tool surface stays in
tools/cronjob_tools.py and calls into this service.

Injectables (duck-typed, never imports the gateway layer):
- set_agent_factory(callable)  - fresh XiheAgent per job (composition root)
- set_platform_adapter(adapter)- delivery + approval-card channel (gateway)
"""


import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

from core.config import AGENT_HOME
_CRON_DIR = AGENT_HOME / "cron"
_JOBS_FILE = _CRON_DIR / "jobs.json"
_OUTPUT_DIR = _CRON_DIR / "output"
# Reusable script home . A cron job's
# `script` field resolves a name against here, then the project ./scripts/.
_SCRIPTS_DIR = _CRON_DIR / "scripts"
# Scheduler-loop dedup: the jobs.json transaction (load+advance+save under
# the threading lock) is atomic —— 双调度循环已不可能（单 serve 实例，CLI
# cron 子命令走 REST），线程锁只管本进程内工具回调与循环的交错。

_jobs: dict[str, dict] = {}
_lock = threading.Lock()
_running = False
_agent = None
_platform_adapter = None
_last_tick: float = 0  # Timestamp of last scheduler tick for health checks

# [SILENT] marker — agent returns this to suppress delivery
SILENT_MARKER = "[SILENT]"

# Job execution timeout (seconds) — prevents agent.chat() from hanging forever
JOB_TIMEOUT = 300

_active_sessions: dict[str, str] = {}  # job_id -> session_key
_active_agents: dict[str, Any] = {}  # job_id -> running agent (cancel 可直接打断)
_cancel_flags: set[str] = set()  # session_keys that should be cancelled


def _interrupt_job_run(job_id: str) -> None:
    """打断该任务正在运行的一次执行——审批等待中也能立刻解除，不必等超时。"""
    agent = _active_agents.get(job_id)
    if agent is not None:
        try:
            agent.interrupt()
        except Exception:
            logger.warning("Interrupt job run failed (job=%s)", job_id,
                           exc_info=True)


def is_session_cancelled(session_key: str) -> bool:
    """Check if a session has been marked for cancellation.

    Flags are keyed by the cron job's chat_id (cron_<job>_<ts>); a built
    session key (agent:main:cron:dm:cron_…) matches by its tail segment.
    """
    if session_key in _cancel_flags:
        return True
    return session_key.rsplit(":", 1)[-1] in _cancel_flags


def clear_cancel_flag(session_key: str) -> None:
    """Clear the cancellation flag for a session."""
    _cancel_flags.discard(session_key)
    _cancel_flags.discard(session_key.rsplit(":", 1)[-1])


def set_platform_adapter(adapter):
    global _platform_adapter
    _platform_adapter = adapter


def _inject_agent(agent):
    """Inject agent instance for scheduler execution.

    Called by the cronjob handler when parent_agent is available via kwargs,
    and stored for the background scheduler thread which runs outside dispatch.
    """
    global _agent
    _agent = agent


# Agent factory: a zero-arg callable returning a fresh XiheAgent. Preferred
# over the single _agent because each job gets its own instance (concurrency-
# safe). Set by the gateway at startup so cron jobs run autonomously without
# waiting for a chat-side cronjob tool call.
_agent_factory = None


def set_agent_factory(factory):
    """Register an agent factory (e.g. SharedContext.create_agent).

    With a factory set, the scheduler builds a fresh agent per job and does not
    need _agent (which is only populated when the cronjob tool is used in chat).
    """
    global _agent_factory
    _agent_factory = factory


def _get_agent():
    """Return an agent for running a job: fresh from factory if available,
    else the shared _agent, else None."""
    if _agent_factory is not None:
        try:
            return _agent_factory()
        except Exception as e:
            logger.warning("cron agent factory failed, falling back to shared _agent: %s", e)
    return _agent


def _has_agent() -> bool:
    """True if the scheduler can run jobs (factory or shared agent available)."""
    return _agent_factory is not None or _agent is not None


def _ensure_dirs():
    _CRON_DIR.mkdir(parents=True, exist_ok=True)
    _OUTPUT_DIR.mkdir(parents=True, exist_ok=True)


def _load_jobs():
    # Mutate IN PLACE — never rebind. cronjob_tools (and tests) hold import
    # bindings to this dict; `_jobs = {...}` would hand THEM a stale object
    # while this module moves on (2026-09-08 live incident: creates landed
    # in the stale dict, saves serialized the fresh one — jobs vanished from
    # disk while list showed them).
    _ensure_dirs()
    data = {}
    if _JOBS_FILE.exists():
        try:
            data = json.loads(_JOBS_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    _jobs.clear()
    _jobs.update({j["id"]: j for j in data.get("jobs", [])})


def _save_jobs():
    _ensure_dirs()
    jobs_list = list(_jobs.values())
    # Atomic (tmp + replace): a concurrent reader must never parse a
    # half-written file — a failed parse collapses to _jobs = {} and the next
    # save would wipe every job.
    tmp = _JOBS_FILE.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps({"jobs": jobs_list, "updated_at": datetime.now().isoformat()},
                   indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(tmp, _JOBS_FILE)


# jobs.json 写者 = 本进程（单 serve；CLI cron 子命令走 REST）——线程锁只管
# 本进程内 cronjob 工具回调与调度循环的交错。事务模式显式（无包装类）：
#   with _lock:  _load_jobs(); ...mutate...; _save_jobs()


_KEEP_OUTPUTS = 20


def _prune_outputs(job_dir: Path, pattern: str, keep: int = _KEEP_OUTPUTS) -> None:
    """Keep only the newest ``keep`` timestamped outputs — a 30m job writes
    48 files/day and nothing else ever cleaned them up. Timestamps sort
    lexicographically, so a name sort is a time sort."""
    try:
        files = sorted(job_dir.glob(pattern))
        for old in (files[:-keep] if len(files) > keep else ()):
            try:
                old.unlink()
            except OSError:
                pass
    except OSError:
        pass


def _save_job_output(job_id: str, output: str) -> None:
    _ensure_dirs()
    job_dir = _OUTPUT_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    (job_dir / f"{timestamp}.md").write_text(output, encoding="utf-8")
    _prune_outputs(job_dir, "*.md")


def _save_script_output(job_id: str, output: str) -> None:
    """Persist a job's script stdout for audit + context_from chaining."""
    _ensure_dirs()
    job_dir = _OUTPUT_DIR / job_id / "scripts"
    job_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    (job_dir / f"{timestamp}.txt").write_text(output, encoding="utf-8")
    _prune_outputs(job_dir, "*.txt")


def list_job_runs(job_id: str, limit: int = 10) -> list[dict]:
    """Recent agent-run outputs (``*.md`` under output/<job_id>/, newest
    first by timestamp filename). Serves the runs-history panel; script
    stdout (``scripts/*.txt``) is excluded by the glob."""
    job_dir = _OUTPUT_DIR / job_id
    if not job_dir.is_dir():
        return []
    runs = []
    for f in sorted(job_dir.glob("*.md"), reverse=True)[:max(0, limit)]:
        stem = f.stem  # YYYY-MM-DD_HH-MM-SS → ISO YYYY-MM-DDTHH:MM:SS
        run_at = (f"{stem[:10]}T{stem[11:13]}:{stem[14:16]}:{stem[17:19]}"
                  if len(stem) >= 19 else stem)
        try:
            content = f.read_text(encoding="utf-8")
        except OSError:
            continue
        if len(content) > 4000:
            content = content[:4000] + "…(truncated)"
        runs.append({"run_at": run_at, "content": content})
    return runs


def _resolve_script(name: str) -> str | None:
    """Resolve a cron job `script` reference to an absolute path.

    Order: absolute path → CWD-relative → ${AGENT_HOME}/cron/scripts/<name> →
    <project root>/scripts/<name>. Returns None if nothing exists.
    """
    if not name:
        return None
    p = Path(name)
    if p.is_absolute():
        return str(p) if p.exists() else None
    # Relative with separators: resolve against CWD.
    if os.sep in name or "/" in name:
        return str(p) if p.exists() else None
    # Bare filename: check the two script homes.
    for cand in (_SCRIPTS_DIR / name, Path.cwd() / "scripts" / name):
        if cand.exists():
            return str(cand)
    return None


def _run_job_script(script_ref: str, timeout: int) -> tuple[str, bool]:
    """Run a job's script. Returns (combined_output, wake_agent).

    wake gate: if the last non-empty stdout line is the JSON object
    `{"wakeAgent": false}`, the caller should skip the agent this tick and
    wake_agent is returned False (and that line is stripped from the output).
    On timeout / non-zero exit, stderr is folded into the output and
    wake_agent is False so the caller can treat it as a no-op/error.
    """
    path = _resolve_script(script_ref)
    if not path:
        return f"[script not found: {script_ref}]", False

    # Dispatch by extension so .py / .ps1 / .bat all work reliably on Windows
    # (a blanket shell=True mis-launches .py under cmd.exe). Unix falls through
    # to shell=True which honors shebangs.
    import sys as _sys
    low = path.lower()
    cmd: str | list[str]
    ps1_tmp: str | None = None
    if low.endswith(".py"):
        cmd = [_sys.executable, path]
        use_shell = False
    elif low.endswith(".ps1"):
        # PS 5.1 reads a BOM-less UTF-8 script as ANSI/GBK — Chinese string
        # literals garble at PARSE time (write_file produces BOM-less UTF-8).
        # Normalize to a BOM'd copy (utf-8 strict, falling back to gbk for
        # genuinely ANSI files) and force UTF-8 output via -Command, so both
        # the literals and the pipe decoding are deterministic.
        raw = Path(path).read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("gbk", errors="replace")
        norm = tempfile.NamedTemporaryFile(
            "w", suffix=".ps1", delete=False, encoding="utf-8-sig",
            dir=str(Path(path).parent))
        norm.write(text)
        norm.close()
        ps1_tmp = norm.name
        cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
               "-Command",
               "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
               f"& '{ps1_tmp}'"]
        use_shell = False
    else:
        cmd = path
        use_shell = True

    # Inject AGENT_HOME so scripts can resolve the data root without hardcoding
    # ${AGENT_HOME} (follows agent_home config: env var > project yaml > default).
    # PYTHONUTF8/PYTHONIOENCODING: a .py child on a piped stdout defaults to
    # the ANSI codepage (cp936) and would otherwise garble Chinese output.
    from core.config import AGENT_HOME
    script_env = {**os.environ, "AGENT_HOME": str(AGENT_HOME),
                  "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    from core.support.proc_utils import no_window_flags
    try:
        proc = subprocess.run(
            cmd, shell=use_shell, capture_output=True, text=True,
            timeout=timeout, encoding="utf-8", errors="replace", env=script_env,
            creationflags=no_window_flags(),
        )
        out = proc.stdout or ""
        err = proc.stderr or ""
        rc = proc.returncode
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or "") if isinstance(e.stdout, str) else ""
        err = f"[script timed out after {timeout}s]"
        rc = None
    except Exception as e:
        return f"[script failed to start: {e}]", False
    finally:
        if ps1_tmp:
            try:
                Path(ps1_tmp).unlink()
            except OSError:
                pass

    # Parse wake gate from the last non-empty stdout line.
    wake = True
    lines = out.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if lines:
        try:
            obj = json.loads(lines[-1].strip())
            if isinstance(obj, dict) and obj.get("wakeAgent") is False:
                wake = False
                lines.pop()
                out = "\n".join(lines)
        except (json.JSONDecodeError, ValueError):
            pass

    combined = out
    if err.strip():
        combined = (combined + ("\n" if combined else "") + f"[stderr]\n{err}").rstrip()
    # Non-zero exit ⇒ don't wake the agent on garbage.
    if rc not in (0, None):
        wake = False
    return combined, wake


def _parse_duration(s: str) -> int:
    """Parse duration string into seconds. E.g., '30m' -> 1800, '2h' -> 7200."""
    s = s.strip().lower()
    m = re.match(r'^(\d+)\s*(s|sec|m|min|h|hr|d|day)', s)
    if not m:
        raise ValueError(f"Invalid duration: '{s}'")
    value = int(m.group(1))
    unit = m.group(2)[0]
    multipliers = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}
    return value * multipliers[unit]


def parse_schedule(schedule: str) -> dict:
    """Parse schedule string into structured format.

    Returns dict with:
        - kind: "once" | "interval" | "cron"
        - For "once": "run_at" (ISO timestamp)
        - For "interval": "seconds" (int)
        - For "cron": "expr" (cron expression string)
    """
    schedule = schedule.strip()
    original = schedule
    schedule_lower = schedule.lower()

    if schedule_lower.startswith("every "):
        duration_str = schedule[6:].strip()
        seconds = _parse_duration(duration_str)
        return {
            "kind": "interval",
            "seconds": seconds,
            "display": f"every {original[6:].strip()}",
        }

    parts = schedule.split()
    if len(parts) >= 5 and all(re.match(r'^[\d\*\-,/]+$', p) for p in parts[:5]):
        return {
            "kind": "cron",
            "expr": schedule,
            "display": schedule,
        }

    if 'T' in schedule or re.match(r'^\d{4}-\d{2}-\d{2}', schedule):
        try:
            dt = datetime.fromisoformat(schedule.replace('Z', '+00:00'))
            # Aware timestamps (e.g. "...Z") would poison every naive-local
            # comparison downstream — jobs.json stores naive local only.
            if dt.tzinfo is not None:
                dt = dt.astimezone().replace(tzinfo=None)
            return {
                "kind": "once",
                "run_at": dt.isoformat(),
                "display": f"once at {dt.strftime('%Y-%m-%d %H:%M')}",
            }
        except ValueError:
            pass

    try:
        seconds = _parse_duration(schedule)
        run_at = datetime.now() + timedelta(seconds=seconds)
        return {
            "kind": "once",
            "run_at": run_at.isoformat(),
            "seconds_offset": seconds,
            "display": f"once in {original}",
        }
    except ValueError:
        pass

    raise ValueError(
        f"Invalid schedule '{original}'. Use:\n"
        "  - Duration: '30m', '2h', '1d' (one-shot)\n"
        "  - Interval: 'every 30m', 'every 2h' (recurring)\n"
        "  - Cron: '0 9 * * *' (cron expression)\n"
        "  - Timestamp: '2026-02-03T14:00:00' (one-shot at time)"
    )


def _cron_parse_field(field: str, lo: int, hi: int) -> set[int]:
    """Parse one cron field into the set of matching ints. Supports *, N, a-b, a-b/n, */n, comma lists."""
    out: set[int] = set()
    for part in field.split(','):
        step = 1
        base = part
        if '/' in part:
            base, step_str = part.split('/', 1)
            step = int(step_str)
        if base == '*':
            start, end = lo, hi
        elif '-' in base:
            a, b = base.split('-', 1)
            start, end = int(a), int(b)
        else:
            start = int(base)
            end = start if step > 1 else start
        if step > 1 and base != '*' and '-' not in base:
            # "N/n" — start at N, step to hi
            end = hi
        out.update(range(start, end + 1, step))
    return out


def _cron_next_run(expr: str, after: datetime) -> str:
    """Next minute strictly after `after` matching the 5-field cron expr. DOM & DOW are AND'd (classic cron OR-on-restriction not supported)."""
    fields = expr.split()
    if len(fields) != 5:
        raise ValueError(f"Invalid cron expression (need 5 fields): {expr}")
    minutes = _cron_parse_field(fields[0], 0, 59)
    hours = _cron_parse_field(fields[1], 0, 23)
    doms = _cron_parse_field(fields[2], 1, 31)
    months = _cron_parse_field(fields[3], 1, 12)
    dows = _cron_parse_field(fields[4], 0, 6)  # 0=Sunday
    # Also accept 7 as Sunday
    if 7 in dows:
        dows.add(0)

    cand = (after.replace(second=0, microsecond=0) + timedelta(minutes=1))
    limit = after + timedelta(days=732)  # 2-year cap guards impossible exprs
    while cand <= limit:
        # Python weekday: Mon=0..Sun=6 → cron: Sun=0..Sat=6
        cron_dow = (cand.weekday() + 1) % 7
        if (cand.minute in minutes and cand.hour in hours
                and cand.day in doms and cand.month in months
                and cron_dow in dows):
            return cand.isoformat()
        cand += timedelta(minutes=1)
    raise ValueError(f"No cron match within 2 years for: {expr}")


def _to_naive_local(dt: datetime) -> datetime:
    """Historical jobs.json entries may carry aware timestamps; the whole
    pipeline compares against naive datetimes.now() and the mismatch raises
    (silently swallowed by _get_due_jobs) — never dispatching the job."""
    if dt is not None and dt.tzinfo is not None:
        return dt.astimezone().replace(tzinfo=None)
    return dt


def _compute_next_run(schedule: dict, last_run_at: Optional[str] = None) -> str | None:
    """Compute ISO timestamp for next run. Returns None if no more runs."""
    now = datetime.now()

    if schedule["kind"] == "once":
        run_at = schedule.get("run_at")
        if not run_at:
            return None
        # Already ran?
        if last_run_at:
            return None
        return _to_naive_local(datetime.fromisoformat(run_at)).isoformat()

    elif schedule["kind"] == "interval":
        seconds = schedule["seconds"]
        if last_run_at:
            last = _to_naive_local(datetime.fromisoformat(last_run_at))
            return (last + timedelta(seconds=seconds)).isoformat()
        return (now + timedelta(seconds=seconds)).isoformat()

    elif schedule["kind"] == "cron":
        ref = _to_naive_local(
            datetime.fromisoformat(last_run_at)) if last_run_at else now
        return _cron_next_run(schedule["expr"], ref)

    return None


# --- delivery channels -------------------------------------------------------
# Outbound senders live in ONE registry: core.protocols.delivery (bridges
# register on attach, serve registers its conversation channel at boot).
# scheduler routes cron delivery through it by platform name; the legacy
# single-adapter below stays as the embedded-gateway fallback.


def register_channel(name: str, sender: Any) -> None:
    """Re-export: registers into the delivery registry (see
    core.protocols.delivery.register_channel)."""
    from core.protocols.delivery import register_channel as _reg
    _reg(name, sender)


def _resolve_delivery_targets(job: dict) -> list:
    """Resolve job delivery to a LIST of targets (multi-push). Accepts a
    single string, comma-separated, or a list. Empty = local-only.

    'origin' (and bare platform names) resolve LIVE at delivery time from
    the job's session_key: every endpoint chat currently bound to that
    conversation, plus the hub's own serve face. Explicit 'platform:chat_id'
    targets are fixed addresses."""
    deliver = job.get("deliver", "origin")

    def _conversation_targets():
        session_key = job.get("session_key")
        if not session_key:
            return []
        targets = [{"platform": "serve", "chat_id": str(session_key)}]
        try:
            from core.session import conv_bindings
            for row in conv_bindings.find_bindings_by_session(session_key):
                targets.append({"platform": row["platform"],
                                "chat_id": str(row["chat_id"])})
        except Exception as e:
            logger.warning("Binding lookup for job '%s' failed: %s",
                           job.get("id"), e)
        seen, out = set(), []
        for t in targets:
            key = (t["platform"], t["chat_id"])
            if t.get("platform") and t.get("chat_id") and key not in seen:
                seen.add(key)
                out.append(t)
        return out

    def _one(spec):
        if not isinstance(spec, str) or not spec.strip():
            return None
        spec = spec.strip()
        if spec == "local":
            return None
        if spec == "origin":
            return _conversation_targets()
        if ":" in spec:
            p, c = spec.split(":", 1)
            if p not in _KNOWN_DELIVER_PLATFORMS:
                return [{"_error": (f"unknown deliver platform '{p}' "
                                    f"(use wecom:chat_id / feishu:chat_id / "
                                    f"serve:session_key)")}]
            return [{"platform": p, "chat_id": c}]
        # Bare platform name → the conversation's chat on that platform
        for t in _conversation_targets():
            if t["platform"] == spec:
                return [t]
        return None

    specs = deliver if isinstance(deliver, list) else str(deliver).split(",")
    out = []
    for s in specs:
        for t in (_one(s) or []):
            if "_error" in t:
                out.append(t)  # error markers pass through untouched
            elif t.get("platform") and t.get("chat_id") and t not in out:
                out.append(t)
    return out


def _resolve_delivery_target(job: dict) -> dict | None:
    """Legacy single-target view: the FIRST resolved target, or None."""
    targets = _resolve_delivery_targets(job)
    return targets[0] if targets else None


def _send_to_chat(target: dict, message: str) -> bool:
    """Route one message to its target: the delivery registry first (by
    platform name), else the legacy gateway adapter. Called from scheduler
    threads; run_via_loop crosses onto the live event loop with a bounded
    wait so per-target failure is observable."""
    from core.protocols import delivery
    platform = str(target.get("platform"))
    chat_id = str(target.get("chat_id"))
    if not chat_id:
        return False
    with delivery._channels_lock:
        sender = delivery._channels.get(platform)
    # Channels promise `send -> bool`. The legacy adapter does NOT (returns
    # None on success) — for it, "didn't raise" stays the success signal.
    as_bool = sender is not None
    if sender is None:
        sender = _platform_adapter
    if sender is None:
        logger.warning("No channel/adapter for '%s' — not delivered", platform)
        return False
    try:
        result = delivery.run_via_loop(sender.send(chat_id, message),
                                       timeout=15)
        return bool(result) if as_bool else True
    except Exception as e:
        logger.error("Delivery to %s:%s failed: %s", platform, chat_id, e)
        return False


def _send_card_to_chat(target: dict, spec: dict) -> bool:
    """Send an interaction card through the delivery registry. ``spec`` is a
    GENERIC card spec ({kind, summary/question, task_id}) — core never builds
    platform card JSON; a bridge channel carries the spec to the endpoint,
    which renders it (adapter.build_card). The legacy gateway adapter
    (embedded mode) renders + sends directly."""
    from core.protocols import delivery
    chat_id = str(target.get("chat_id"))
    platform = str(target.get("platform"))
    if not chat_id:
        return False
    with delivery._channels_lock:
        channel = delivery._channels.get(platform)
    if channel is not None and hasattr(channel, "send_card"):
        try:
            ok, _err = delivery._deliver_card(channel, chat_id, spec)
            return ok
        except Exception as e:
            logger.error("Card delivery to %s:%s failed: %s", platform,
                         chat_id, e)
            return False
    sender = _platform_adapter
    if sender is None or not hasattr(sender, "send_card"):
        return False
    build = getattr(sender, "build_card", None)
    card = build(spec) if build else None
    if card is None:
        return False
    try:
        result = delivery.run_via_loop(sender.send_card(chat_id, card),
                                       timeout=15)
        return bool(getattr(result, "success", False))
    except Exception as e:
        logger.error("Card delivery to %s:%s failed: %s", platform, chat_id, e)
        return False


# Deliver specs route by registry names — anything else (the docs placeholder
# 'platform' literalized by the model) is a config error, not a silent no-op.
_KNOWN_DELIVER_PLATFORMS = {"wecom", "feishu", "serve", "desktop"}


def _deliver_result(job: dict, content: str) -> "list[str] | None":
    """Deliver job result to ALL targets. Skips if local-only or [SILENT].
    Returns the list of failed targets (platform:chat_id) — callers surface
    it in the job status (a run whose delivery failed is a failed run);
    None when nothing needed delivering."""
    targets = _resolve_delivery_targets(job)
    if not targets:
        return None
    bad = [t["_error"] for t in targets if "_error" in t]
    if bad:
        logger.error("Job '%s': %s", job.get("id"), "; ".join(bad))
        return bad

    # Check [SILENT] marker — agent may place it anywhere in the response
    if SILENT_MARKER in content:
        logger.info("Job '%s': [SILENT] — skipping delivery", job.get("id"))
        return None

    task_name = job.get("name", job.get("id", "?"))
    message = f"[定时任务: {task_name}]\n{content}"[:4000]

    failed = []
    for t in targets:
        if _send_to_chat(t, message):
            logger.info("Job '%s' delivered to %s:%s", job.get("id"),
                        t["platform"], t["chat_id"])
        else:
            failed.append(f"{t['platform']}:{t['chat_id']}")
    if failed:
        logger.warning("Job '%s': delivery failed for %s", job.get("id"),
                       ", ".join(failed))
    return failed


def _grouped_summary(info: dict) -> str:
    """审批卡摘要；并发聚组（members > 1）时逐成员列出。"""
    summary = str(info.get("summary") or "")
    members = info.get("members") or []
    if len(members) <= 1:
        return summary
    lines = [f"  - {m.get('summary') or m.get('name') or '?'}"
             for m in members]
    return (summary + "\n共 %d 项待批：\n" % len(members)
            + "\n".join(lines))


def _make_approval_callbacks(job: dict, agent: Any) -> "tuple[Callable | None, Callable | None]":
    """Build approval callbacks that surface this job's approval cards on its
    delivery chat. Card channel (bridge via the delivery registry, legacy
    adapter in embedded gateway mode) pushes the card; clicks come back as
    approve frames to the hub's active-agent registry (the cron turn is
    registered there while it runs). Text y/n/a fallback rides the same
    delivery channel — serve's steer resolution folds it onto the pending
    approval. Returns (request_cb, result_cb); both None when the job has
    no delivery channel — the agent then keeps the unattended behavior
    (ask → immediate deny instead of waiting out the timeout).
    """
    from core.protocols import delivery
    target = _resolve_delivery_target(job)
    if not target:
        return None, None
    platform = str(target["platform"])
    chat_id = str(target["chat_id"])
    job_name = job.get("name", job.get("id", "?"))
    with delivery._channels_lock:
        channel = delivery._channels.get(platform)
    card_capable = (channel is not None and hasattr(channel, "send_card")) \
        or (channel is None and _platform_adapter is not None
            and hasattr(_platform_adapter, "send_card"))
    if not card_capable:
        # Text-only channel: y/n/a still works via the delivery target (the
        # bridge folds verdicts onto the pending approval through steer).
        if channel is None and _platform_adapter is None:
            return None, None

    def _request(info: dict) -> None:
        from core.support.approvals import encode_task_id
        card_id = str(info.get("id") or "")
        summary = f"[定时任务: {job_name}] {_grouped_summary(info)}"
        if card_capable:
            # Generic spec only — the endpoint renders the platform card
            # (adapter.build_card); core imports no gateway modules.
            card_sent = _send_card_to_chat(
                {"platform": platform, "chat_id": chat_id},
                {"kind": "approval", "summary": summary,
                 "task_id": encode_task_id("approval", card_id)})
            if card_sent:
                return
            logger.warning("Job '%s': card send failed — falling back to "
                           "text approval", job.get("id"))
        card = (f"[定时任务: {job_name}] ⚠️ 需要人工确认\n"
                f"{_grouped_summary(info)}\n"
                "回复 y 批准本次 / n 拒绝 / a 总是允许（裁决作用于全部待批项）")[:4000]
        if not _send_to_chat({"platform": platform, "chat_id": chat_id}, card):
            # 卡片没送到就没有确认通道：抛错让 request_approval 立即拒绝，
            # 不空等超时
            raise RuntimeError(f"approval card delivery failed ({chat_id})")

    def _result(info: dict, approved: bool, reason: str) -> None:
        verdict = "✅ 已批准" if approved else "❌ 已拒绝"
        _send_to_chat({"platform": platform, "chat_id": chat_id},
                      f"[定时任务: {job_name}] {verdict}（{reason}）")

    return _request, _result


def _get_due_jobs() -> list[dict]:
    """Get all jobs that are due to run now."""
    now = datetime.now()
    due = []
    for job_id, job in _jobs.items():
        if not job.get("enabled", True):
            continue
        next_run = job.get("next_run_at")
        if not next_run:
            continue
        try:
            next_run_dt = _to_naive_local(datetime.fromisoformat(next_run))
            if next_run_dt <= now:
                due.append(job.copy())
        except (ValueError, TypeError):
            continue
    return due


def _mark_job_run(job_id: str, success: bool, error: Optional[str] = None) -> None:
    """Mark a job as having been run, update next_run_at, auto-delete if repeat limit reached."""
    try:
        with _lock:
            _load_jobs()
            if job_id not in _jobs:
                return
            job = _jobs[job_id]
            now_iso = datetime.now().isoformat()
            job["last_run_at"] = now_iso
            job["last_status"] = "ok" if success else "error"
            job["last_error"] = error if not success else None

            # Increment completed count
            repeat = job.get("repeat", {})
            if repeat:
                repeat["completed"] = repeat.get("completed", 0) + 1
                times = repeat.get("times")
                completed = repeat["completed"]
                if times is not None and times > 0 and completed >= times:
                    # Repeat limit reached — remove the job
                    del _jobs[job_id]
                    _save_jobs()
                    return

            # Recompute only if the scheduler hasn't already advanced
            # next_run_at at dispatch time (eager advance prevents
            # re-entrancy on slow jobs).
            cur_next = job.get("next_run_at")
            already_advanced = False
            if cur_next:
                try:
                    already_advanced = datetime.fromisoformat(cur_next) > datetime.now()
                except Exception:
                    pass
            if not already_advanced:
                next_run = _compute_next_run(job.get("schedule", {}), now_iso)
                if next_run is None:
                    job["enabled"] = False
                    job["state"] = "completed"
                else:
                    job["next_run_at"] = next_run
            if job.get("state") == "running":
                job["state"] = "scheduled"
            _save_jobs()
    except Exception as e:
        logger.error("_mark_job_run failed for %s: %s", job_id, e)


def _execute_job(job: dict, wait_memory: bool = False) -> "tuple[bool, str | None]":
    """Execute a single cron job. Runs inside its own thread from scheduler.

    Three modes (mirrors Hermes):
      - no_agent script: script stdout IS the result, zero LLM tokens.
      - script + agent:  script runs first; if it emits {"wakeAgent": false}
                         the agent is skipped (silent tick), else its stdout is
                         injected into the prompt before the agent runs.
      - prompt only:     classic path, fresh agent.chat(prompt).
    context_from, if set, prepends another job's latest output to the prompt.
    """
    job_id = job["id"]
    prompt = job.get("prompt", "") or ""
    script = job.get("script")
    no_agent = bool(job.get("no_agent", False))
    context_from = job.get("context_from")
    job_name = job.get("name", job_id)

    # 1. context_from: prepend another job's most recent output.
    if context_from:
        try:
            src_dir = _OUTPUT_DIR / context_from
            if src_dir.exists():
                outs = sorted(src_dir.glob("*.md"),
                              key=lambda f: f.stat().st_mtime, reverse=True)
                if outs:
                    latest = outs[0].read_text(encoding="utf-8").strip()[:8192]
                    prompt = (f"## Output from job '{context_from}'\n"
                              f"The following is the most recent output from a "
                              f"preceding cron job. Use it as context.\n\n"
                              f"```\n{latest}\n```\n\n{prompt}")
        except Exception as e:
            logger.warning("Cronjob %s: context_from read failed: %s", job_id, e)

    # 2. Script pre-run (no_agent OR script-feeding-prompt).
    result: str | None = None
    if script:
        script_output, wake = _run_job_script(script, JOB_TIMEOUT)
        _save_script_output(job_id, script_output)
        logger.info("Cronjob %s script ran (wake=%s)", job_id, wake)

        if no_agent:
            result = script_output.strip() or "[SILENT]"
            output = (f"# Cron Job (no_agent): {job_name}\n"
                      f"**Run:** {datetime.now().isoformat()}\n**Script:** {script}\n\n{result}")
            _save_job_output(job_id, output)
            failed = _deliver_result(job, result) or []
            if failed:
                _mark_job_run(job_id, False,
                              f"delivery failed: {', '.join(failed)}")
                return False, f"delivery failed: {', '.join(failed)}"
            _mark_job_run(job_id, True)
            logger.info("Cronjob executed (no_agent): %s", job_name)
            return True, None

        if not wake:
            logger.info("Cronjob %s: wake gate -> agent skipped (silent tick)", job_id)
            _mark_job_run(job_id, True)
            return True, None

        prompt = f"## Script Output\n```\n{script_output}\n```\n\n{prompt}"

    # 3. Agent path (prompt-only or script+prompt with wake=True).
    agent = _get_agent()
    if agent is None:
        logger.error("Cronjob %s: no agent available", job_id)
        _mark_job_run(job_id, False, "agent not available")
        return False, "agent not available"

    cron_hint = (
        "[SYSTEM: You are running as a scheduled cron job. "
        "Execute the task efficiently and respond with the final answer directly. "
        "Your final text response will be automatically delivered to the user — "
        "do not try to send the result via tools; reply with the final answer directly. "
        "If nothing new to report, respond with exactly \"[SILENT]\". "
        "Be concise — avoid unnecessary tool calls.]\n\n"
    )
    # Expand ${AGENT_HOME} in the job prompt so cron prompts reference the
    # data root without hardcoding ${AGENT_HOME} (follows agent_home config).
    from core.config import expand_agent_vars
    full_prompt = cron_hint + expand_agent_vars(prompt)

    exc: Exception | None = None
    session_key = f"cron_{job_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"

    # 审批：记忆桶按任务名（同任务所有运行/跨进程共享"不再询问"）；有投递
    # 通道的任务把审批卡弹到目标聊天，无通道维持无人值守即拒。
    request_cb, result_cb = _make_approval_callbacks(job, agent)
    callbacks = None
    if request_cb is not None:
        # chat() takes a TurnCallbacks object (the flat approval_*_callback
        # kwargs were removed from its signature — passing them raises
        # TypeError and the job dies before its prompt runs).
        from core.agent.agent import TurnCallbacks
        callbacks = TurnCallbacks(approval_request=request_cb,
                                  approval_result=result_cb)

    with _lock:
        _active_sessions[job_id] = session_key
        _active_agents[job_id] = agent

    # Register in the turn-control plane so approve/clarify/interrupt frames
    # from any endpoint reach the cron turn the same way they reach serve
    # turns (a cron job's chat turn resolves like any other).
    from core.agent import turn_control
    turn_control.register_active_agent(session_key, agent)

    try:
        from core.session import SessionSource
        cron_source = SessionSource(platform="cron", chat_id=session_key, chat_type="dm")
        result = agent.chat(
            source=cron_source,
            user_message=full_prompt,
            approval_key=f"cron_job:{job_name}",
            callbacks=callbacks,
            session_kind="cron",
        )
    except Exception as e:
        exc = e
    finally:
        turn_control.unregister_active_agent(session_key, agent)
        with _lock:
            _active_sessions.pop(job_id, None)
            _active_agents.pop(job_id, None)
            _cancel_flags.discard(session_key)

    if exc is not None:
        logger.error("Cronjob %s failed: %s", job_id, exc)
        _mark_job_run(job_id, False, str(exc))
        return False, str(exc)

    if result and "cancelled by user" in result.lower():
        logger.info("Cronjob %s was cancelled", job_id)
        _mark_job_run(job_id, False, "cancelled by user")
        return False, "cancelled by user"

    if not result or getattr(agent, "_last_exit_reason", None) == "max_iterations":
        logger.warning("Cronjob %s hit max iterations or got empty result", job_id)
        _mark_job_run(job_id, False, "agent hit max iterations without producing a useful response")
        return False, "agent hit max iterations without producing a useful response"

    output = f"# Cron Job: {job_name}\n**Run:** {datetime.now().isoformat()}\n\n{result}"
    _save_job_output(job_id, output)

    if wait_memory:
        # One-shot CLI processes die right after cmd_cron returns and would
        # kill the memory-extraction daemon mid-LLM-call (mirrors cli.py's
        # post-chat wait). The gateway's daemon thread just waits needlessly
        # — it does not pass wait_memory.
        if hasattr(agent, "wait_for_memory_extraction"):
            agent.wait_for_memory_extraction()

    failed = _deliver_result(job, result) or []
    if failed:
        _mark_job_run(job_id, False, f"delivery failed: {', '.join(failed)}")
        return False, f"delivery failed: {', '.join(failed)}"

    _mark_job_run(job_id, True)
    logger.info("Cronjob executed: %s", job_name)
    return True, None


def _scheduler_loop():
    global _running, _last_tick
    while _running:
        try:
            time.sleep(60)
            _last_tick = time.monotonic()
            if not _has_agent():
                continue

            with _lock:
                _load_jobs()
                due_jobs = _get_due_jobs()
                # Eagerly advance next_run_at BEFORE spawning threads. Otherwise
                # a slow job (e.g. keepalive that takes minutes) is still in the
                # past on the next 60s tick → gets re-fired concurrently. This
                # is "at-most-once per schedule" dispatch; _mark_job_run still
                # records last_run/status at completion.
                now_iso = datetime.now().isoformat()
                for j in due_jobs:
                    job_id = j["id"]
                    src = _jobs.get(job_id)
                    if not src:
                        continue
                    nxt = _compute_next_run(src.get("schedule", {}), now_iso)
                    if nxt is None:
                        src["enabled"] = False
                        src["state"] = "completed"
                    else:
                        src["next_run_at"] = nxt
                        src["state"] = "running"
                if due_jobs:
                    _save_jobs()

            # Execute each job in its own thread — parallel, non-blocking
            for job in due_jobs:
                try:
                    t = threading.Thread(
                        target=_execute_job, args=(job,),
                        daemon=True,
                        name=f"cron-{job['id']}",
                    )
                    t.start()
                    logger.info("Cronjob %s started in parallel thread", job["id"])
                except Exception as e:
                    logger.error("Cronjob %s start error: %s", job.get("id"), e, exc_info=True)
                    try:
                        _mark_job_run(job["id"], False, str(e))
                    except Exception:
                        pass
        except Exception as e:
            # Outer catch — keep the scheduler alive no matter what
            logger.error("Scheduler loop error: %s", e, exc_info=True)


def start_scheduler():
    """Start the scheduler loop in this process (idempotent).

    单 serve 实例：本进程是 jobs.json 的唯一写者，at-most-once dispatch 由
    jobs.json 事务（due-check + advance + save）与唯一循环保证。
    """
    global _running
    if _running:
        return
    _running = True
    _load_jobs()
    t = threading.Thread(target=_scheduler_loop, daemon=True)
    t.start()
    logger.info("Cron scheduler started (pid=%s)", os.getpid())


def scheduler_health() -> dict:
    """Return scheduler health status. Useful for diagnostics."""
    now = time.monotonic()
    alive = _running and (now - _last_tick < 180) if _last_tick else _running
    return {
        "running": _running,
        "alive": alive,
        "last_tick_ago": round(now - _last_tick, 1) if _last_tick else None,
        # factory counts too — serve wires set_agent_factory, not _agent
        "agent_set": _has_agent(),
        "adapter_set": _platform_adapter is not None,
    }


