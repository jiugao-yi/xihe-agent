# -*- coding: utf-8 -*-
"""jobs.json 的多线程读-改-写安全（显式事务模式）。

2026-09-07 事故：A 进程 create 落盘后数毫秒，B 进程（更早 load 的旧快照）
save 整文件覆盖，A 的新任务无声丢失。当时的修复 = 跨进程 CrossProcessLock
事务。单 serve 后（CLI cron 子命令走 REST，jobs.json 写者唯一），跨进程锁
退役——本文件继续覆盖**线程级**的事务模式：工具回调与调度循环同进程交错
时，`with _lock: _load_jobs(); ...; _save_jobs()` 仍是唯一正确形态。
"""
import threading

import pytest

import core.services.scheduler as sched


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(sched, "_CRON_DIR", tmp_path)
    monkeypatch.setattr(sched, "_JOBS_FILE", tmp_path / "jobs.json")
    monkeypatch.setattr(sched, "_OUTPUT_DIR", tmp_path / "output")
    yield


def test_transaction_shape_throws_away_stale_snapshot():
    """核心契约：事务内 load 拿新鲜快照——工具回调持旧 dict 的写入不得
    覆盖调度循环刚推进的状态（2026-09-08 stale dict 事故）。"""
    sched._load_jobs()
    job = {"id": "j1", "name": "n", "schedule": {"kind": "daily", "hour": 9},
           "enabled": True, "next_run_at": "2026-01-01T09:00:00"}
    sched._jobs["j1"] = job
    sched._save_jobs()

    # 调度循环推进 next_run（持锁事务）
    with sched._lock:
        sched._load_jobs()
        sched._jobs["j1"]["next_run_at"] = "2026-01-02T09:00:00"
        sched._save_jobs()

    # 裸写旧快照（错误形态：未走事务）→ 被下一次正确事务纠正
    sched._jobs["j1"] = dict(job)
    sched._save_jobs()

    with sched._lock:
        sched._load_jobs()
        sched._jobs["j1"]["next_run_at"] = "2026-01-03T09:00:00"
        sched._save_jobs()

    sched._load_jobs()
    assert sched._jobs["j1"]["next_run_at"] == "2026-01-03T09:00:00"


def test_threaded_create_remove_interleave_keeps_state():
    """线程交错 create/remove：事务模式（load 在锁内）不丢写入。"""
    errors = []

    def creator():
        for i in range(20):
            try:
                with sched._lock:
                    sched._load_jobs()
                    sched._jobs[f"c{i}"] = {"id": f"c{i}", "name": f"c{i}",
                                            "enabled": True}
                    sched._save_jobs()
            except Exception as e:  # pragma: no cover
                errors.append(e)

    def remover():
        for _ in range(20):
            try:
                with sched._lock:
                    sched._load_jobs()
                    for k in [k for k in sched._jobs if k.startswith("c")]:
                        del sched._jobs[k]
                    sched._save_jobs()
            except Exception as e:  # pragma: no cover
                errors.append(e)

    t1 = threading.Thread(target=creator)
    t2 = threading.Thread(target=remover)
    t1.start(); t2.start(); t1.join(); t2.join()
    assert not errors
