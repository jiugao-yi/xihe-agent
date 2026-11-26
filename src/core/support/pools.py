"""Executor pools for tool dispatch — one owner for creation policy.

Naming, sizing, thread marking (nested-dispatch detection) and lifecycle live
here; agent.py and delegate_tool only use pools. Two kinds:

- ``get_dispatch_pool()``: process-level persistent pool for top-level tool
  waves (lazy, double-checked);
- ``new_marked_pool()``: ephemeral pool for nested waves — delegation
  children's executor and delegation-child tool batches.

Threads are marked via threading.local: a nested dispatch must never submit
into the persistent pool — workers all blocked by delegating handlers waiting
on their own children would deadlock it. Nested waves therefore always run on
ephemeral pools. CPython joins non-daemon executor workers at interpreter
exit; nothing shuts these down explicitly.
"""
import threading
from concurrent.futures import ThreadPoolExecutor

DISPATCH_POOL_SIZE = 8

_dispatch_thread = threading.local()
_dispatch_pool: ThreadPoolExecutor | None = None
_dispatch_pool_lock = threading.Lock()


def mark_dispatch_thread() -> None:
    _dispatch_thread.in_pool = True


def in_dispatch_thread() -> bool:
    return getattr(_dispatch_thread, "in_pool", False)


def get_dispatch_pool() -> ThreadPoolExecutor:
    """Process-level persistent pool for top-level tool waves."""
    global _dispatch_pool
    if _dispatch_pool is None:
        with _dispatch_pool_lock:
            if _dispatch_pool is None:
                _dispatch_pool = ThreadPoolExecutor(
                    max_workers=DISPATCH_POOL_SIZE,
                    thread_name_prefix="tool-dispatch",
                    initializer=mark_dispatch_thread)
    return _dispatch_pool


def new_marked_pool(size: int, prefix: str) -> ThreadPoolExecutor:
    """Ephemeral marked pool for nested/delegation waves — the caller shuts
    it down (context manager)."""
    return ThreadPoolExecutor(max_workers=size, thread_name_prefix=prefix,
                              initializer=mark_dispatch_thread)
