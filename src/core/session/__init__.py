"""Session management - session key generation, reset policies, and storage.

Dependency chain: tool/agent/serve/cli -> store modules (this package's
*_store.py, plain functions owning the domain SQL) -> get_db() -> SessionDB
(the executor in _base.py: one connection, one lock, execute/commit/DDL).

Key concepts:
  - session_key: deterministic logical key identifying "which conversation"
  - session_id: physical instance identifying "which round" (changes on reset)
  - SessionSource: describes where a message comes from
  - ResetPolicy: configurable idle/daily/both reset strategies
  - SessionEntry: tracks current session metadata per session_key
"""
from ._types import (SessionSource, SessionEntry, ResetPolicy,
                     build_session_key, load_reset_policy,
                     INTERNAL_USER_PREFIX, _strip_approval, _now, _now_dt)
from ._base import SessionDB, get_db, SESSIONS_DIR, _DB_PATH
from . import (session_store, message_store, trace_store, memory_store,
               todo_store, usage_store, fts, conv_bindings, workspace_store)

__all__ = ["SessionDB", "get_db", "SessionSource", "SessionEntry",
           "ResetPolicy", "build_session_key", "load_reset_policy",
           "INTERNAL_USER_PREFIX",
           "session_store", "message_store", "trace_store", "memory_store",
           "todo_store", "usage_store", "fts", "conv_bindings",
           "workspace_store"]
