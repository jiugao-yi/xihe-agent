"""SessionDB - the SQLite executor: one connection, one lock, execute/commit.

Dependency chain: tool/agent/serve -> store modules (this package's
*_store.py) -> get_db() -> this executor. Domain SQL lives in the store
modules; the executor owns only the connection, the lock, and the DDL.

How the stores work (read this before any store file):
- All statements go through execute() (the RLock serializes threads -
  delegate subagents share this instance). Multi-statement writes use
  transaction() (lock span + commit on exit) so no other thread's
  statements interleave into the transaction.
- Cross-process (serve + CLI on one AGENT_HOME) safety is SQLite's own
  write lock + busy_timeout - which is why a read-modify-write must be
  ONE statement (see todo_store.add_item), not SELECT-then-INSERT.
"""
import logging
import sqlite3
import threading
from contextlib import contextmanager
from typing import Optional, Sequence

from core.config import AGENT_HOME

logger = logging.getLogger(__name__)

SESSIONS_DIR = AGENT_HOME / "sessions"
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)

_DB_PATH = SESSIONS_DIR / "sessions.db"


class SessionDB:
    """The SQLite executor - connection, lock, DDL. Domain SQL lives in the
    store modules; they reach this instance via get_db()."""

    def __init__(self, config: Optional[dict] = None):
        self._config = config or {}
        self._db_lock = threading.RLock()
        self._txn_depth = 0   # transaction() reentrancy (see its docstring)
        self._conn = sqlite3.connect(str(_DB_PATH), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row   # named access; still sequence-indexable
        self.execute("PRAGMA journal_mode=WAL")
        # NORMAL is the recommended pairing with WAL (only loses the last
        # checkpoint on power loss, far cheaper fsync than FULL); busy_timeout
        # waits out a sibling process's write lock (desktop serve + a CLI
        # sharing one sessions.db) instead of raising SQLITE_BUSY at once.
        self.execute("PRAGMA synchronous=NORMAL")
        self.execute("PRAGMA busy_timeout=5000")
        # CREATEs carry the full current schema (dev stage: no ALTER migrations —
        # recreate the db file if a schema diverges).
        self.execute("""
            CREATE TABLE IF NOT EXISTS conv_bindings (
                chat_id TEXT NOT NULL,       -- endpoint's conversation address (e.g. wecom chat_id)
                platform TEXT NOT NULL,      -- which endpoint namespace this chat_id belongs to
                session_key TEXT NOT NULL,   -- the conversation this chat is routed to
                created_at TEXT,
                updated_at TEXT,
                -- (platform, chat_id) is the identity: two platforms' id
                -- spaces are external and can collide numerically.
                PRIMARY KEY (platform, chat_id)
            )
        """)
        self.execute("""
            CREATE TABLE IF NOT EXISTS workspaces (
                id          TEXT PRIMARY KEY,  -- workspace uuid (the cross-endpoint identity)
                name        TEXT NOT NULL,
                workdir     TEXT NOT NULL,     -- absolute path (agent cwd binding)
                created_at  TEXT,
                updated_at  TEXT
            )
        """)
        self.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                session_key TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                title TEXT,
                was_auto_reset INTEGER DEFAULT 0,
                auto_reset_reason TEXT,
                model TEXT,             -- per-session model override (/model switching)
                kind TEXT NOT NULL DEFAULT 'user',  -- user | cron | delegate | subagent
                                                -- who this conversation belongs to; list filters on it
                workspace_id TEXT,      -- FK → workspaces.id (user-maintained conversation binding)
                created_at TEXT,
                updated_at TEXT,
                last_prompt_tokens INTEGER DEFAULT 0
            )
        """)
        self.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,    -- uuid4 hex (stable anchor for message_meta)
                session_id TEXT NOT NULL,  -- round tag: which context generation wrote
                                           -- this row (NOT a FK — past rounds have no
                                           -- sessions row; agent context loads by it)
                role TEXT NOT NULL,     -- user | assistant | tool (model-facing only —
                                        -- system is rebuilt per turn, never persisted)
                content TEXT,
                tool_calls TEXT,
                tool_call_id TEXT,
                tool_goal TEXT,              -- the model's ≤10字 display intent for THIS call
                                        -- (tool rows only; stripped from arguments before
                                        -- persist — never reaches the API)
                turn_id TEXT,           -- owning turn (trace join key; trace round)
                ord INTEGER NOT NULL,   -- row order WITHIN a conversation (monotonic
                                        -- across reset rounds); uuid ids are unordered
                                        -- and created_at ties within one rewrite, so
                                        -- this is the only sort anchor
                created_at TEXT,
                session_key TEXT        -- owning conversation (the real relationship;
                                        -- transcript/delete/truncate/search scope by it)
            )
        """)
        # Application-side annotations, 1:1 with a message row (the split line:
        # a field belongs here iff the model's context loses nothing without it).
        self.execute("""
            CREATE TABLE IF NOT EXISTS message_meta (
                message_id TEXT PRIMARY KEY,  -- FK → messages.id (uuid, rewrite-stable)
                turn_id TEXT,           -- owning turn (trace join key)
                reasoning TEXT,         -- model thinking snapshot (assistant), display-only
                usage TEXT,             -- per-turn token usage (JSON), turn's final assistant row
                attachments TEXT,       -- user-message attachment metadata (JSON array);
                                        -- `content` stays the user's literal input — the
                                        -- attachment hint block is API-boundary-injected
                                        -- (agent._prepare_api_messages), never persisted
                approval TEXT,          -- approval verdict JSON (tool rows that passed the
                                        -- gate); stripped from content at persist time
                deliveries TEXT,        -- media-delivery records JSON array (tool rows of
                                        -- send_image/send_file): [{kind,path,caption}] —
                                        -- stripped from content at persist time; render-only
                                        -- (the desktop bubble shows these as inline images/files)
                children TEXT,          -- delegation pointers [{session_key,label}] (tool
                                        -- rows of delegate_sub_agent/run_*_agent); display-only —
                                        -- get_trace drills into each child session
                created_at TEXT,        -- row creation time (audit/sort; meta rows are
                                        -- write-once, so this never updates)
                FOREIGN KEY(message_id) REFERENCES messages(id) ON DELETE CASCADE
            )
        """)
        self.execute("""
            CREATE INDEX IF NOT EXISTS idx_messages_session
            ON messages(session_id)
        """)
        self.execute("""
            CREATE INDEX IF NOT EXISTS idx_messages_order
            ON messages(session_key, ord)
        """)
        self.execute("""
            CREATE INDEX IF NOT EXISTS idx_messages_conv
            ON messages(session_key)
        """)
        self.execute("""
            CREATE TABLE IF NOT EXISTS reset_marks (
                session_id TEXT PRIMARY KEY,   -- the round a reset CREATED
                session_key TEXT NOT NULL,
                reason TEXT,                   -- 'manual' | 'idle' | 'daily'
                created_at TEXT
            )
        """)
        self.execute("""
            CREATE INDEX IF NOT EXISTS idx_reset_marks_key
            ON reset_marks(session_key)
        """)
        # Context compaction records — one row per L1 compression. The summary
        # replaces rows [head_end_id .. tail_start_id) in the MODEL's view only:
        # messages rows themselves are append-only and never touched. Scoped to
        # the round (session_id) so a reset naturally drops out of agent context;
        # anchors are message uuids, stable across truncations of OTHER rounds.
        self.execute("""
            CREATE TABLE IF NOT EXISTS compactions (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                head_end_id TEXT NOT NULL,  -- last KEPT message id before the gap
                tail_start_id TEXT NOT NULL, -- first KEPT message id after the gap
                summary TEXT NOT NULL,
                summary_role TEXT,           -- role of the synthetic summary message
                created_at TEXT
            )
        """)
        self.execute("""
            CREATE INDEX IF NOT EXISTS idx_compactions_session
            ON compactions(session_id, created_at)
        """)

        self.execute("""
            CREATE INDEX IF NOT EXISTS idx_messages_turn
            ON messages(session_key, turn_id)
        """)
        # Timing traces: ONE flat event table — every model call / tool call /
        # approval wait / compression is its own row, discriminated by kind.
        # The turn itself is a kind='turn' row (seq 0, root of the adjacency
        # tree) carrying the wall-clock attribution buckets + counts the sweep
        # computed — SQL can't recompute deepest-wins attribution, so those
        # stay stored, and turn-level queries (slow turns, session aggregate)
        # remain plain SUM queries over kind='turn' rows. Event-level
        # cross-turn analysis ("which tool is slowest") is a GROUP BY over the
        # same table.
        self.execute("""
            CREATE TABLE IF NOT EXISTS turn_traces (
                id          INTEGER PRIMARY KEY,        -- rowid alias; logical key is UNIQUE(turn_id, seq)
                turn_id     TEXT NOT NULL,              -- the turn's id (messages.turn_id / WS / REST key)
                seq         INTEGER NOT NULL,           -- DFS creation order within the turn; 0 = the turn row itself
                parent_seq  INTEGER,                    -- parent event's seq; NULL only on the turn row (tree-rebuild key)
                session_key TEXT NOT NULL,              -- owning conversation (aggregate GROUP BY dimension)
                session_id  TEXT,                       -- which reset round wrote this turn
                kind        TEXT NOT NULL,              -- turn|model|tool|dispatch|approval|clarify|compress|subturn
                name        TEXT,                       -- "model_call" / "tool:<name>" / "approval_wait" / ... (NULL on the turn row)
                tool_call_id TEXT,                      -- tool spans: the call instance this span timed
                                                        -- (→ messages.tool_call_id / goal); NULL otherwise
                started_at  REAL,                       -- epoch ms (wall-clock anchor: one per collector, derived per span)
                duration_ms REAL,                       -- inclusive wall-clock (waterfall; NULL = running / killed mid-span; measured on perf_counter)
                owned_ms    REAL,                       -- deepest-wins attribution (turn-end sweep; turn row = gap; Σ all rows = total)
                status      TEXT,                       -- turn row: exit reason; event rows: error marker if any
                attrs_json  TEXT,                       -- per-event extras JSON: ttft/retries/tokens/approved/result_bytes/incomplete
                created_at  TEXT,                       -- turn start time (turn row only; sort / slow-turn anchor)
                UNIQUE (turn_id, seq)
            )
        """)
        self.execute("""
            CREATE INDEX IF NOT EXISTS idx_traces_turn
            ON turn_traces(turn_id, seq)
        """)

        # Data files consolidated into SQLite (multi-user readiness: every
        # table carries a subject partition; 'local' = the AGENT_HOME owner
        # until subject routing ships). See PROTOCOL: lifecycle decides —
        # todos/usage are session-scoped scratch + per-subject accounting;
        # memories are user assets. config/agents/skills/browser/cron stay
        # as files (hand-edited or artifact-shaped).
        self.execute("""
            CREATE TABLE IF NOT EXISTS memories (
                subject_id  TEXT NOT NULL,   -- data owner ('local' until subject routing ships)
                key         TEXT NOT NULL,   -- memory slug (memory_tool face)
                value       TEXT NOT NULL,   -- memory content (injection-scanned upstream)
                created_at  TEXT,            -- first creation (system time; backfilled at migration)
                PRIMARY KEY (subject_id, key)
            )
        """)
        self.execute("""
            CREATE TABLE IF NOT EXISTS todos (
                session_key TEXT NOT NULL,   -- owning conversation (清单是会话的任务上下文)
                todo_id     TEXT NOT NULL,   -- todo_N (model-facing stable handle; update/delete round-trip it)
                seq         INTEGER NOT NULL,   -- item order (checklist sequence; plain data, not identity)
                title       TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                priority    TEXT NOT NULL DEFAULT 'medium',
                status      TEXT NOT NULL DEFAULT 'pending',
                created_at  TEXT,            -- first creation (preserved across updates)
                updated_at  TEXT NOT NULL,
                PRIMARY KEY (session_key, todo_id)
            )
        """)
        self.execute("""
            CREATE TABLE IF NOT EXISTS usage_daily (
                day         TEXT NOT NULL,   -- YYYY-MM-DD
                subject_id  TEXT NOT NULL,   -- usage owner ('local' until routing ships)
                model       TEXT NOT NULL,
                prompt_tokens     INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens      INTEGER NOT NULL DEFAULT 0,
                calls             INTEGER NOT NULL DEFAULT 0,
                created_at  TEXT,            -- first activity for the (day, subject, model) row
                PRIMARY KEY (day, subject_id, model)
            )
        """)
        self.execute("""
            CREATE INDEX IF NOT EXISTS idx_traces_session
            ON turn_traces(session_key, kind, created_at)
        """)

        self._init_fts()

        self.commit()

    @property
    def config(self) -> dict:
        """The config dict this instance was created with (session-store
        policy lookups)."""
        return self._config

    def execute(self, sql: str, params: Sequence = ()) -> sqlite3.Cursor:
        """Thread-safe execute — serializes all DB ops with a lock.
        Required because delegate_sub_agent spawns parallel subagents that share
        the same SessionDB/connection. Without this, concurrent execute()
        on the same sqlite3.Connection raises InterfaceError."""
        with self._db_lock:
            return self._conn.execute(sql, params)

    def commit(self) -> None:
        with self._db_lock:
            self._conn.commit()

    @contextmanager
    def transaction(self):
        """Multi-statement atomic write — lock span + commit on exit, so no
        other thread's statements interleave into the transaction. A body
        exception rolls back: partial statements must not linger on the
        shared connection to be committed by the next unrelated commit().

        REENTRANT: store functions may nest (e.g. switch_session_for_rollback
        wraps truncate_messages_from). sqlite3 has ONE implicit transaction
        per connection — a nested commit() would land the outer body's
        partial writes mid-body. Depth counting defers commit/rollback to
        the OUTERMOST exit; an inner exception rolls back at the top."""
        with self._db_lock:
            self._txn_depth += 1
            try:
                yield
                if self._txn_depth == 1:
                    self._conn.commit()
            except BaseException:
                if self._txn_depth == 1:
                    self._conn.rollback()
                raise
            finally:
                self._txn_depth -= 1

    def _init_fts(self) -> None:
        """Create FTS5 virtual table and triggers for auto-sync.

        Content-table flavor (message_id UNINDEXED + content column), NOT the
        external-content mode the pre-uuid schema used: external content keys
        the index by rowid, and a TEXT uuid primary key is not a rowid alias —
        inserting a uuid into messages_fts(rowid, ...) fails with a datatype
        mismatch. Triggers copy the content in/out explicitly instead.
        """
        try:
            self.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                    message_id UNINDEXED,
                    content
                )
            """)
        except sqlite3.OperationalError:
            # FTS5 not available (rare), fall back to LIKE
            logger.warning("FTS5 not available, full-text search will use LIKE fallback")
            return

        # Triggers to keep FTS in sync with messages table. The FTS row's rowid
        # IS the messages row's rowid (both implicit integer rowids), so the
        # delete trigger locates the FTS row by rowid — O(1). An earlier
        # version located by `message_id` (UNINDEXED): an unindexed column
        # can only be filtered by a full FTS scan, making a conversation
        # delete O(N) FTS scans per row (O(N²) total) — the "deleting a
        # session takes forever" report. Old rows written before this fix
        # carry no rowid correspondence: they stop being deletable by the
        # trigger, the count check below catches the drift, and the rebuild
        # re-aligns every FTS row to its rowid.
        try:
            self.execute("DROP TRIGGER IF EXISTS messages_fts_insert")
            self.execute("DROP TRIGGER IF EXISTS messages_fts_delete")
            self.execute("""
                CREATE TRIGGER messages_fts_insert AFTER INSERT ON messages
                BEGIN
                    INSERT INTO messages_fts(rowid, message_id, content)
                    VALUES (new.rowid, new.id, new.content);
                END
            """)
            self.execute("""
                CREATE TRIGGER messages_fts_delete AFTER DELETE ON messages
                BEGIN
                    DELETE FROM messages_fts WHERE rowid = old.rowid;
                END
            """)
        except sqlite3.OperationalError:
            pass

        # Rebuild only when the index is out of sync with the table: a full
        # re-tokenize of every message (~7s at 23K rows) would run on every
        # process start otherwise, while the count check costs ~0.1s. The
        # insert/delete triggers keep the counts honest through normal
        # operation (they are transactional with the rows), so a mismatch
        # means drift that only a rebuild fixes.
        try:
            msg_n = self.execute("SELECT count(*) FROM messages").fetchone()[0]
            fts_n = self.execute("SELECT count(*) FROM messages_fts").fetchone()[0]
            if msg_n != fts_n:
                self.execute("DELETE FROM messages_fts")
                self.execute(
                    "INSERT INTO messages_fts(rowid, message_id, content) "
                    "SELECT rowid, id, content FROM messages")
        except Exception:
            # a broken FTS index silently disables session search
            logger.warning("FTS rebuild failed — session search degraded",
                           exc_info=True)


# 进程唯一的 SessionDB 实例 - get_db() 懒创建,处处取用(无门面、无注入)
_instance: Optional[SessionDB] = None
_instance_lock = threading.Lock()


def get_db() -> SessionDB:
    """The process-wide SessionDB - lazily created from the loaded config
    (``load_config()`` honors --config instance selection). Every DB operation
    in the process goes through this one instance. Double-checked lock: two
    threads racing the first call must not build two connections (the loser
    hits the winner's uncommitted DDL write lock)."""
    global _instance
    if _instance is None:
        with _instance_lock:
            if _instance is None:
                from core.config import load_config
                _instance = SessionDB(config=load_config())
    return _instance
