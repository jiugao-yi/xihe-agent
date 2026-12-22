#!/usr/bin/env python3
"""Xihe Agent — unified CLI entry point.

Usage:
    xihe                            # Interactive chat (default)
    xihe chat -q "hello"            # Single query
    xihe chat -s my-project         # Named session
    xihe gateway                    # Run messaging gateway
    xihe gateway --platform wecom   # Gateway with platform override
    xihe serve                      # Run as an HTTP+WS service (for the desktop / external clients)
    xihe serve --port 7788          # Serve on a custom port
    xihe --config ~/xihe-instance.yaml gateway  # Run with a specific instance config
    xihe cron list                  # List cron jobs
    xihe cron create 30m "提醒我"   # Create cron job
    xihe doctor                     # Environment health check
    xihe doctor gateway             # Also check platform credentials
    xihe --version
"""

import argparse
from core.session import trace_store
import logging
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from core.config import AGENT_HOME, load_config, seed_default_config
from core.logging_config import setup_logging
from core.version import VERSION


def cmd_chat(args):
    if getattr(args, "restart_serve", False):
        _restart_serve_if_running(getattr(args, "config", None))
    from gateway.cli.cli import run_chat
    return run_chat(args)


def cmd_gateway(args):
    if getattr(args, "restart_serve", False):
        _restart_serve_if_running(getattr(args, "config", None))
    from gateway.run import run_gateway
    return run_gateway(args)


def cmd_cron(args):
    """cron 子命令 —— 全部走 serve REST（admin cron API）。

    jobs.json 的唯一写者是 serve；CLI 直改文件 + CrossProcessLock 的时代
    结束（2026-09-07 丢失更新事故的根源就是 CLI 子进程直改）。serve 不在
    时自动拉起（与三端语义一致）。
    """
    import asyncio
    import json as _json
    import urllib.error
    import urllib.request
    from core.config import load_config
    from core.support.serve_spawn import ensure_serve, serve_url

    config = load_config(getattr(args, "config", None))
    url = serve_url(config)
    if not asyncio.run(ensure_serve(url, getattr(args, "config", None))):
        print(f"serve 启动失败（{url}）：请查看 {AGENT_HOME / 'agent-serve.log'}",
              file=sys.stderr)
        return 2

    action = getattr(args, "cron_action", "list")

    def _api(method, path, body=None, timeout=120):
        req = urllib.request.Request(
            url.rstrip("/") + path, method=method,
            data=_json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, _json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                return e.code, _json.loads(e.read())
            except Exception:
                return e.code, {}

    if action == "list":
        status, data = _api("GET", "/cron")
        if status != 200:
            print(f"Error: serve returned HTTP {status}", file=sys.stderr)
            return 1
        jobs = data.get("jobs") or []
        if not jobs:
            print("No cron jobs.")
            return 0
        for job in jobs:
            state = "PAUSED" if not job.get("enabled", True) else "ACTIVE"
            print(f"  [{state}] {job.get('job_id')}  {job.get('name', '')}  "
                  f"({job.get('schedule', '')})  "
                  f"deliver={job.get('deliver', 'origin')}  "
                  f"next={job.get('next_run_at') or '-'}")
        return 0

    if action in ("create", "add"):
        schedule = getattr(args, "schedule", "")
        prompt = getattr(args, "prompt", "")
        if not schedule or not prompt:
            print("Error: schedule and prompt are required", file=sys.stderr)
            return 1
        status, data = _api("POST", "/cron", body={
            "name": getattr(args, "name", ""),
            "schedule": schedule, "prompt": prompt,
            "deliver": getattr(args, "deliver", "origin"),
        })
        if status == 200 and data.get("ok"):
            print(f"Created: {data['job_id']}  schedule={data.get('schedule', '')}  "
                  f"next={data.get('next_run_at', '-')}")
        else:
            print(f"Error: {data.get('error', 'unknown')}", file=sys.stderr)
            return 1
        return 0

    if action in ("remove", "delete", "rm"):
        job_id = getattr(args, "job_id", "")
        status, data = _api("DELETE", f"/cron/{job_id}")
        if status == 200 and data.get("ok"):
            print(f"Removed: {job_id}")
        else:
            print(f"Error: {data.get('error', 'unknown')}", file=sys.stderr)
            return 1
        return 0

    if action == "run":
        job_id = getattr(args, "job_id", "")
        status, data = _api("POST", f"/cron/{job_id}/run")
        if status == 200 and data.get("ok"):
            print(f"Triggered: {job_id} — {data.get('message', '')}")
            print(f"输出经交付目标送达；`xihe cron runs {job_id}` 查看最近输出")
            return 0
        print(f"Error: {data.get('error') or 'job failed'}", file=sys.stderr)
        return 1

    if action == "runs":
        job_id = getattr(args, "job_id", "")
        status, data = _api("GET", f"/cron/{job_id}/runs?limit=10")
        runs = (data.get("runs") or []) if status == 200 else []
        if not runs:
            print("No runs recorded.")
            return 0
        for r in runs:
            print(f"  {r.get('run_at') or '?'}  {r.get('status') or ''}")
        return 0

    print(f"Unknown action: {action}. Use: list, create, remove, run, runs",
          file=sys.stderr)
    return 1


def cmd_trace(args):
    """xihe trace <turn_id> — one turn's timing attribution; --summary for a
    session-level aggregate. Reads sessions.db directly (no serve needed)."""
    import json
    
    if getattr(args, "summary", False):
        session_key = getattr(args, "session", None)
        if not session_key:
            print("Error: --summary requires -s <session_key>", file=sys.stderr)
            return 1
        print(json.dumps(trace_store.aggregate_turn_traces(session_key),
                         ensure_ascii=False, indent=2))
        return 0

    turn_id = getattr(args, "turn_id", None)
    rec = trace_store.get_turn_trace(turn_id) if turn_id else None
    if not rec:
        print(f"No trace for turn_id={turn_id}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(rec, ensure_ascii=False, indent=2))
        return 0
    from core.agent.trace import format_summary_bars
    print(format_summary_bars(rec) or f"turn {turn_id}: no timing data")
    return 0


def cmd_doctor(args):
    from gateway.cli.doctor import run_doctor
    return run_doctor(args)


def cmd_serve(args):
    """Run xihe as an HTTP+WebSocket service.

    Same agent core as chat/gateway, fronted by aiohttp so the desktop (or any
    external client) can drive it over a neutral protocol. See serve/.
    """
    if getattr(args, "stop_serve", False):
        killed = _kill_serve_on_port(f"http://{args.host}:{args.port}")
        if not killed:
            print(f"xihe: no serve running at {args.host}:{args.port}")
        return 0
    if getattr(args, "restart", False):
        # 接管端口：杀掉端口上已有的 xihe 再自己绑定（默认不加则 10048 报错退出）
        _kill_serve_on_port(f"http://{args.host}:{args.port}")
    from serve import run_serve
    # Seed BEFORE load: on first start the template (with its toolsets roster)
    # must exist when load_config reads, else serve comes up with zero tools
    # and built-in defaults until the next restart.
    seed_default_config(getattr(args, "config", None))
    config = load_config(getattr(args, "config", None))
    setup_logging(level=logging.INFO, also_file=True,
                  log_file=Path(AGENT_HOME) / "agent-serve.log")
    run_serve(config, host=args.host, port=args.port, version=VERSION)
    return 0


def _add_config_arg(parser, suppress=False):
    """Register --config on a parser. The top-level call uses default=None so
    ``args.config`` always exists; subparsers pass suppress=True (SUPPRESS) so a
    value parsed before the subcommand (``xihe --config x.yaml chat``) isn't
    clobbered by the subparser's own default, while ``xihe chat --config x.yaml``
    still works too."""
    parser.add_argument(
        "--config", metavar="PATH",
        default=argparse.SUPPRESS if suppress else None,
        help="Instance config YAML: sets agent_home (→ data root) and overrides "
             "model/platform/credentials — run multiple xihes side by side.",
    )


def _kill_serve_on_port(url: str) -> bool:
    """Kill a reachable xihe serve holding this url's port. Only kills
    something the /health probe confirms IS xihe (never an unknown squatter);
    waits for the port to free afterwards. Returns True when a kill happened.
    """
    import asyncio
    import subprocess
    import urllib.request
    from core.protocols.serve_client import probe

    try:
        if not asyncio.run(probe(url)):
            return False
        # confirm it's xihe, not an unrelated process on the port
        with urllib.request.urlopen(url + "/health", timeout=2) as r:
            body = json.loads(r.read())
        if body.get("service") != "xihe-serve":
            return False
    except Exception:
        return False
    # find the PID owning the port and tree-kill it
    port_suffix = f":{urllib.request.urlparse(url).port or 7788}"
    killed = False
    try:
        # netstat on zh-CN Windows emits GBK bytes — text=True would decode
        # as utf-8 and blow up; decode explicitly.
        from core.support.proc_utils import no_window_flags
        raw = subprocess.check_output(["netstat", "-ano"],
                                      creationflags=no_window_flags())
        out = raw.decode("gbk", errors="replace").splitlines()
        pids = {ln.split()[-1] for ln in out
                if port_suffix in ln and "LISTENING" in ln}
        for pid in pids:
            subprocess.run(["taskkill", "/PID", pid, "/T", "/F"],
                           capture_output=True,
                           creationflags=no_window_flags())
            killed = True
            print(f"xihe: stopped serve (pid {pid})")
    except Exception as e:
        print(f"xihe: serve kill failed: {e}", file=sys.stderr)
    # wait for the port to free (a racing bind would double-spawn)
    for _ in range(50):
        try:
            if not asyncio.run(probe(url, timeout=0.5)):
                return killed
        except Exception:
            return killed
        time.sleep(0.2)
    return killed


def _restart_serve_if_running(config_path=None):
    """Kill a reachable xihe serve so this process re-spawns it with fresh
    code. Target = the instance's own serve URL (config/env override can
    move the port — a hardcoded 7788 misses multi-instance setups)."""
    from core.support.serve_spawn import serve_url
    url = serve_url(load_config(config_path))
    _kill_serve_on_port(url)


def main():
    parser = argparse.ArgumentParser(
        prog="xihe",
        description="Xihe Agent — AI assistant with tool-calling capabilities",
    )
    parser.add_argument("--version", "-V", action="store_true", help="Show version")
    _add_config_arg(parser)

    sub = parser.add_subparsers(dest="command", help="Available commands")

    p_chat = sub.add_parser("chat", help="Interactive chat (default)")
    _add_config_arg(p_chat, suppress=True)
    p_chat.add_argument("-restart", dest="restart_serve",
                        action="store_true", default=False,
                        help="重启已运行的 serve（杀掉端口上的换新代码）；"
                             "默认认领不重启")
    p_chat.add_argument("-q", "--query", help="Single query (non-interactive)")
    p_chat.add_argument("-s", "--session", default=None, help="Session key")
    p_chat.add_argument("-r", "--resume", action="store_true",
                        help="List recent CLI sessions and resume one (interactive)")
    p_chat.set_defaults(func=cmd_chat)

    p_gw = sub.add_parser("gateway", help="Run messaging gateway")
    p_gw.add_argument("-restart", dest="restart_serve",
                      action="store_true", default=False,
                      help="重启已运行的 serve（杀掉端口上的换新代码）；"
                           "默认认领不重启")
    _add_config_arg(p_gw, suppress=True)
    p_gw.add_argument("--platform", default=None, help="Platform (default: from config)")
    p_gw.set_defaults(func=cmd_gateway)

    p_cron = sub.add_parser("cron", help="Manage scheduled tasks")
    _add_config_arg(p_cron, suppress=True)
    cron_sub = p_cron.add_subparsers(dest="cron_action")
    cron_sub.add_parser("list", help="List jobs")
    p_create = cron_sub.add_parser("create", aliases=["add"], help="Create a job")
    p_create.add_argument("schedule", help="Schedule (30m, every 2h, 0 9 * * *)")
    p_create.add_argument("prompt", help="Prompt to execute")
    p_create.add_argument("--name", default="", help="Job name")
    p_create.add_argument("--deliver", default="origin", help="origin, local, or platform:chat_id")
    p_rm = cron_sub.add_parser("remove", aliases=["delete", "rm"], help="Remove a job")
    p_rm.add_argument("job_id", help="Job ID")
    p_run = cron_sub.add_parser("run", help="Trigger a job immediately (serve runs it)")
    p_run.add_argument("job_id", help="Job ID")
    p_runs = cron_sub.add_parser("runs", help="Show recent run outputs of a job")
    p_runs.add_argument("job_id", help="Job ID")
    p_cron.set_defaults(func=cmd_cron)

    p_serve = sub.add_parser(
        "serve", help="Run as an HTTP+WS service (for the desktop / external clients)")
    _add_config_arg(p_serve, suppress=True)
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=7788, help="Bind port (default 7788)")
    p_serve.add_argument("-restart", dest="restart", action="store_true", default=False,
                         help="杀掉端口上已有的 serve 再自己绑定；默认占用即报错退出")
    p_serve.add_argument("-stop", dest="stop_serve", action="store_true", default=False,
                         help="停止运行中的 serve（杀掉端口上的进程后退出，不重新启动）")
    p_serve.set_defaults(func=cmd_serve)

    p_doc = sub.add_parser("doctor", help="Environment health check")
    _add_config_arg(p_doc, suppress=True)
    p_doc.add_argument("doctor_mode", nargs="?", default=None,
                       choices=["chat", "gateway"],
                       help="Check perspective (default: chat; gateway also checks platform credentials)")
    p_doc.add_argument("--no-net", action="store_true",
                       help="Skip the model-endpoint connectivity test")
    p_doc.set_defaults(func=cmd_doctor)

    p_trace = sub.add_parser("trace", help="Turn timing trace (where the time went)")
    p_trace.add_argument("turn_id", nargs="?", help="turn id (uuid hex)")
    p_trace.add_argument("--summary", action="store_true",
                         help="aggregate a session's turns (requires -s)")
    p_trace.add_argument("-s", "--session", help="session_key for --summary")
    p_trace.add_argument("--json", action="store_true", help="raw JSON output")
    p_trace.set_defaults(func=cmd_trace)

    args = parser.parse_args()

    if args.version:
        print(f"xihe-agent {VERSION}")
        return 0

    if not hasattr(args, "func"):
        args.command = "chat"
        args.func = cmd_chat
        args.query = None
        args.session = None
        args.resume = False

    return args.func(args)


if __name__ == "__main__":
    sys.exit(main() or 0)
