"""serve_spawn.ensure_serve 的让位契约——多端同时发现 serve 缺位时
只有一个 spawn（其余等让位窗口后采用），避免双 bind 10048 拉锯
（2026-12-17 桌面重启 + CLI watchdog 双拉事故）。"""
import asyncio

import pytest

import core.support.serve_spawn as sp


class _ProbeScript:
    """probe(url) 按调用序返回预设值；记录调用次数。"""

    def __init__(self, results):
        self.results = list(results)
        self.calls = 0

    async def __call__(self, url, timeout=1.0):
        self.calls += 1
        return self.results.pop(0) if self.results else False


@pytest.fixture(autouse=True)
def _fast_yield(monkeypatch):
    monkeypatch.setattr(sp, "YIELD_MIN_S", 0.0)
    monkeypatch.setattr(sp, "YIELD_MAX_S", 0.0)


def _run(coro):
    return asyncio.run(coro)


def test_serve_already_up_no_spawn(monkeypatch):
    probe = _ProbeScript([True])
    monkeypatch.setattr("core.protocols.serve_client.probe", probe)
    spawns = []
    monkeypatch.setattr(sp.subprocess, "Popen", lambda *a, **k: spawns.append(a) or object())
    assert _run(sp.ensure_serve("http://x")) is True
    assert spawns == [] and probe.calls == 1


def test_yield_adopts_restored_serve(monkeypatch):
    """第一次探活失败 → 让位 → 复查时 serve 已被别的端拉起 → 采用，不 spawn。"""
    probe = _ProbeScript([False, True])
    monkeypatch.setattr("core.protocols.serve_client.probe", probe)
    spawns = []
    monkeypatch.setattr(sp.subprocess, "Popen", lambda *a, **k: spawns.append(a) or object())
    assert _run(sp.ensure_serve("http://x")) is True
    assert spawns == [] and probe.calls == 2


def test_still_absent_spawns(monkeypatch):
    probe = _ProbeScript([False, False, False, True])
    monkeypatch.setattr("core.protocols.serve_client.probe", probe)
    monkeypatch.setattr(sp, "PROBE_INTERVAL", 0.0)
    monkeypatch.setattr(sp, "SERVE_READY_TIMEOUT", 0.1)
    spawns = []
    monkeypatch.setattr(sp.subprocess, "Popen", lambda *a, **k: spawns.append(1))
    assert _run(sp.ensure_serve("http://x")) is True
    assert len(spawns) == 1


def test_spawn_fails_returns_false(monkeypatch):
    probe = _ProbeScript([False, False])
    monkeypatch.setattr("core.protocols.serve_client.probe", probe)

    def boom(*a, **k):
        raise OSError("no fork")

    monkeypatch.setattr(sp.subprocess, "Popen", boom)
    assert _run(sp.ensure_serve("http://x")) is False


def test_concurrent_callers_single_spawn(monkeypatch):
    """两个并发 ensure_serve：让位窗口错开后，后到者复查探到前者的
    serve（probe 第 3 次起 True 模拟第一个 spawn 已就绪）→ 只有一个 spawn。"""
    probe = _ProbeScript([False, False, False, True, True])
    monkeypatch.setattr("core.protocols.serve_client.probe", probe)
    monkeypatch.setattr(sp, "PROBE_INTERVAL", 0.0)
    monkeypatch.setattr(sp, "SERVE_READY_TIMEOUT", 0.2)
    monkeypatch.setattr(sp, "YIELD_MIN_S", 0.05)
    monkeypatch.setattr(sp, "YIELD_MAX_S", 0.05)
    spawns = []
    monkeypatch.setattr(sp.subprocess, "Popen", lambda *a, **k: spawns.append(1))

    async def scenario():
        r1 = asyncio.create_task(sp.ensure_serve("http://x"))
        await asyncio.sleep(0.01)
        r2 = asyncio.create_task(sp.ensure_serve("http://x"))
        return await asyncio.gather(r1, r2)

    ok1, ok2 = _run(scenario())
    assert ok1 is True and ok2 is True
    assert len(spawns) == 1
