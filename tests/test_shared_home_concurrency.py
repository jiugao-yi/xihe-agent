# -*- coding: utf-8 -*-
"""共享 AGENT_HOME 的并发写安全。

todos / memories 已换底 SQLite（SessionDB 单连接 + _db_lock + WAL）——跨进程
串行由 SQLite 承担，本文件锁定"并发写不丢"契约（文件时代的 CrossProcessLock
竞争降级、tmp 原子替换、hydrate 持锁等前提随存储换底退役）。external-agent-pids
仍是文件 + CrossProcessLock（进程瞬时态，无表化价值）。
"""
import threading

import pytest

import tools.todo_tool as tt
from core.session import get_db, memory_store, todo_store
import core.services.external_agent as ea
from core.session import SessionDB
from core.support.process_lock import CrossProcessLock


@pytest.fixture
def todo_db():
    return get_db()   # conftest.isolate_db 指路 + 重置单例


@pytest.fixture
def mem_db():
    return get_db()


@pytest.fixture
def pids_home(tmp_path, monkeypatch):
    monkeypatch.setattr(ea, "_pids_path", lambda: tmp_path / "external-agent-pids.json")
    monkeypatch.setattr(ea, "_pids_cross_lock", tmp_path / "external-agent-pids.lock")
    return tmp_path


class TestTodoConcurrent:
    def test_concurrent_adds_all_survive(self, todo_db):
        """N 线程并发 add：SessionDB._db_lock 串行化整清单替换——全部条目
        落库，无覆盖丢失。"""
        def worker(w):
            for i in range(5):
                assert '"success": true' in tt._todo(
                    {"action": "add", "title": f"w{w}_{i}"})

        threads = [threading.Thread(target=worker, args=(w,)) for w in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        rows = todo_store.get_items("")
        assert len(rows) == 30

    def test_interleaved_add_and_update_both_survive(self, todo_db):
        """add 与 update 各自完整走读-改-写事务：先 add 的条目 update 后
        状态保持，无整清单覆盖丢失。"""
        r = tt._todo({"action": "add", "title": "first"},
                     context={"session_key": "s"})
        assert '"success": true' in r
        item_id = todo_store.get_items("s")[0]["id"]
        r = tt._todo({"action": "update", "id": item_id, "status": "completed"},
                     context={"session_key": "s"})
        assert '"success": true' in r
        rows = todo_store.get_items("s")
        assert len(rows) == 1 and rows[0]["status"] == "completed"


class TestMemoryConcurrent:
    def test_interleaved_upserts_both_keys_survive(self, mem_db):
        """两个写入方各自 upsert 不同 key：后写者不得抹掉先写者。"""
        def save_a():
            memory_store.upsert_memory("a", "va")

        def save_b():
            memory_store.upsert_memory("b", "vb")

        threads = [threading.Thread(target=save_a), threading.Thread(target=save_b)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert memory_store.get_memories() == {"a": "va", "b": "vb"}

    def test_concurrent_upserts_all_survive(self, mem_db):
        def worker(w):
            for i in range(5):
                memory_store.upsert_memory(f"w{w}_{i}", f"v{w}_{i}")

        threads = [threading.Thread(target=worker, args=(w,)) for w in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(memory_store.get_memories()) == 30

    def test_read_during_write(self, mem_db):
        """写线程进行中读路径持续可用（同连接 _db_lock 串行化——读者短暂
        等待但永不失败）。"""
        memory_store.upsert_memory("k", "v0")
        errors = []

        def writer():
            try:
                for i in range(30):
                    memory_store.upsert_memory("k", f"v{i}")
            except Exception as e:
                errors.append(e)

        t = threading.Thread(target=writer)
        t.start()
        while t.is_alive():
            memories = memory_store.get_memories()  # 不抛即通过
            assert "k" in memories
        t.join()
        assert not errors and memory_store.get_memories()["k"] == "v29"


class TestPidsCrossProcess:
    def test_add_remove_roundtrip(self, pids_home):
        ea._add_pid({"pid": 111, "engine": "claude"})
        ea._add_pid({"pid": 222, "engine": "codex"})
        assert {e["pid"] for e in ea._read_pids()} == {111, 222}
        ea._remove_pid(111)
        assert [e["pid"] for e in ea._read_pids()] == [222]

    def test_concurrent_adds_all_survive(self, pids_home):
        def worker(w):
            for i in range(5):
                ea._add_pid({"pid": w * 100 + i, "engine": "claude"})

        threads = [threading.Thread(target=worker, args=(w,)) for w in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(ea._read_pids()) == 20
