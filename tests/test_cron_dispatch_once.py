# -*- coding: utf-8 -*-
"""防双发的唯一防线：jobs.json 事务的原子推进（显式模式，无包装类）。

跨进程双发已在单 serve 下不存在（CLI cron 子命令走 REST，调度循环唯一）；
进程内的防线保持不变：到期判定 + next_run 推进 + 落盘在同一个线程锁事务
内——并发 tick 的事务竞争（如工具回调触发的手动 run 与循环 tick 撞车）里，
先入事务的一方推进到未来时刻，后入方只能看到"未到期"。本测试用并发 tick
事务把这个不变量钉死——把 due 判定挪出事务会直接挂在这里。
"""
import threading
from datetime import datetime

import pytest

import core.services.scheduler as sched


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(sched, "_CRON_DIR", tmp_path)
    monkeypatch.setattr(sched, "_JOBS_FILE", tmp_path / "jobs.json")
    monkeypatch.setattr(sched, "_running", False)
    monkeypatch.setattr(sched, "_agent", None)
    monkeypatch.setattr(sched, "_agent_factory", None)


def _due_job_on_disk():
    schedule = sched.parse_schedule("every 1m")
    sched._jobs["j1"] = {
        "id": "j1", "name": "t", "enabled": True, "state": "scheduled",
        "schedule": schedule,
        "next_run_at": "2020-01-01T00:00:00",  # 早已到期
    }
    sched._save_jobs()


def _tick_body(dispatched):
    """一个调度循环 tick 的事务体（与 _scheduler_loop 相同的显式形状）。"""
    with sched._lock:
        sched._load_jobs()
        due = sched._get_due_jobs()
        for j in due:
            src = sched._jobs.get(j["id"])
            src["next_run_at"] = sched._compute_next_run(
                src.get("schedule", {}), datetime.now().isoformat())
            src["state"] = "running"
        if due:
            _save = [j["id"] for j in due]
            sched._save_jobs()
            dispatched.append(_save)


def test_concurrent_ticks_dispatch_exactly_once():
    _due_job_on_disk()
    dispatched = []
    barrier = threading.Barrier(2)

    def tick():
        barrier.wait()      # 事务外对齐——让两个事务真刀真枪抢锁
        _tick_body(dispatched)

    t1, t2 = threading.Thread(target=tick), threading.Thread(target=tick)
    t1.start(); t2.start()
    t1.join(); t2.join()

    total = [jid for batch in dispatched for jid in batch]
    assert total == ["j1"], f"double-dispatch or miss: {total}"
    # 输家看到的是推进后的未来时刻，不派发
    assert sched._jobs["j1"]["next_run_at"] > "2020-01-01T00:00:00"


def test_start_scheduler_idempotent():
    sched.start_scheduler()
    sched.start_scheduler()   # 第二次调用直接返回，不起第二个循环
    assert sched.scheduler_health()["running"] is True


def test_parse_schedule_normalizes_aware_tz():
    """带 Z/+00:00 的 once 时刻必须落成 naive 本地时间——否则与
    datetime.now() 的 naive 比较抛 TypeError，被 _get_due_jobs 静默吞掉，
    任务永远不调度。"""
    from datetime import datetime as _dt
    s = sched.parse_schedule("2026-09-11T09:00:00Z")
    run_at = _dt.fromisoformat(s["run_at"])
    assert run_at.tzinfo is None
    expect = _dt.fromisoformat("2026-09-11T09:00:00+00:00").astimezone().replace(tzinfo=None)
    assert run_at == expect
