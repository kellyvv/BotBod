"""BotBod 统一 SQLite WAL 存储基座与版本化迁移管理器。

保留既有 session_messages / devices / audit_entries / provisioning_tokens 各自边界，
为伙伴身份、持续任务、事务出箱、专注会话、确定性规则、长期偏好记忆与受控协作提供
原子事务（BEGIN IMMEDIATE）与幂等版本迁移。
"""

from __future__ import annotations

import contextlib
import sqlite3
import threading
import time
from collections.abc import Iterator
from pathlib import Path

CURRENT_SCHEMA_VERSION = 1

_MIGRATION_V1_SQL = """
CREATE TABLE IF NOT EXISTS companion_profiles (
    companion_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'default',
    display_name TEXT NOT NULL,
    persona_style TEXT NOT NULL DEFAULT '',
    voice_pref TEXT NOT NULL DEFAULT 'auto',
    active_avatar_pack TEXT NOT NULL DEFAULT 'starling-fluff',
    proactive_enabled INTEGER NOT NULL DEFAULT 1,
    quiet_start_hour INTEGER,
    quiet_end_hour INTEGER,
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS companion_device_grants (
    companion_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    can_speak INTEGER NOT NULL DEFAULT 1,
    can_display INTEGER NOT NULL DEFAULT 1,
    can_approve INTEGER NOT NULL DEFAULT 1,
    can_handoff INTEGER NOT NULL DEFAULT 1,
    updated_at_ms INTEGER NOT NULL,
    PRIMARY KEY (companion_id, node_id)
);

CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'default',
    companion_id TEXT NOT NULL DEFAULT 'default',
    kind TEXT NOT NULL,
    source TEXT NOT NULL,
    source_event_id TEXT NOT NULL,
    purpose TEXT NOT NULL,
    scope_json TEXT NOT NULL DEFAULT '{}',
    target_node_id TEXT NOT NULL DEFAULT '',
    bot_id TEXT NOT NULL DEFAULT '',
    generation INTEGER NOT NULL DEFAULT 1,
    version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL,
    approval_id TEXT NOT NULL DEFAULT '',
    deadline_ms INTEGER,
    task_fact_json TEXT NOT NULL DEFAULT '{}',
    notify_fact_json TEXT NOT NULL DEFAULT '{}',
    user_ack_json TEXT NOT NULL DEFAULT '{}',
    handoff_state_json TEXT NOT NULL DEFAULT '{}',
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    UNIQUE(owner_id, source, source_event_id)
);

CREATE INDEX IF NOT EXISTS idx_jobs_status_updated
    ON jobs(status, updated_at_ms DESC);

CREATE INDEX IF NOT EXISTS idx_jobs_node_status
    ON jobs(target_node_id, status);

CREATE TABLE IF NOT EXISTS job_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 1,
    command_id TEXT NOT NULL DEFAULT '',
    node_id TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at_ms INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_job_events_job_id
    ON job_events(job_id, id ASC);

CREATE TABLE IF NOT EXISTS outbox_commands (
    command_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    bot_id TEXT NOT NULL DEFAULT '',
    generation INTEGER NOT NULL DEFAULT 1,
    action TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_receipt_seq INTEGER NOT NULL DEFAULT 0,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_outbox_node_status
    ON outbox_commands(node_id, status, updated_at_ms ASC);

CREATE INDEX IF NOT EXISTS idx_outbox_job_id
    ON outbox_commands(job_id, created_at_ms DESC);

CREATE TABLE IF NOT EXISTS focus_sessions (
    session_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    owner_id TEXT NOT NULL DEFAULT 'default',
    node_id TEXT NOT NULL,
    duration_sec INTEGER NOT NULL,
    started_at_ms INTEGER NOT NULL,
    ends_at_ms INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    buffered_notices_json TEXT NOT NULL DEFAULT '[]',
    updated_at_ms INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_focus_node_status
    ON focus_sessions(node_id, status);

CREATE TABLE IF NOT EXISTS automation_rules (
    rule_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'default',
    companion_id TEXT NOT NULL DEFAULT 'default',
    name TEXT NOT NULL,
    natural_text TEXT NOT NULL DEFAULT '',
    trigger_type TEXT NOT NULL,
    match_json TEXT NOT NULL DEFAULT '{}',
    branches_json TEXT NOT NULL DEFAULT '{}',
    scope_nodes_json TEXT NOT NULL DEFAULT '[]',
    allowed_bots_json TEXT NOT NULL DEFAULT '[]',
    dependent_memory_ids_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'draft',
    version INTEGER NOT NULL DEFAULT 1,
    expires_at_ms INTEGER,
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rules_trigger_status
    ON automation_rules(trigger_type, status);

CREATE TABLE IF NOT EXISTS rule_trigger_dedup (
    rule_id TEXT NOT NULL,
    source_event_id TEXT NOT NULL,
    job_id TEXT NOT NULL DEFAULT '',
    triggered_at_ms INTEGER NOT NULL,
    PRIMARY KEY (rule_id, source_event_id)
);

CREATE TABLE IF NOT EXISTS long_term_memories (
    memory_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'default',
    companion_id TEXT NOT NULL DEFAULT 'default',
    category TEXT NOT NULL,
    key_name TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    derived_summary TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'user_confirmed',
    source_ref TEXT NOT NULL DEFAULT '',
    scope_nodes_json TEXT NOT NULL DEFAULT '[]',
    allowed_bots_json TEXT NOT NULL DEFAULT '[]',
    confirmed_by_user INTEGER NOT NULL DEFAULT 0,
    expires_at_ms INTEGER,
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ltm_owner_cat
    ON long_term_memories(owner_id, category, updated_at_ms DESC);

CREATE TABLE IF NOT EXISTS collaboration_sessions (
    collab_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'default',
    node_id TEXT NOT NULL DEFAULT '',
    goal TEXT NOT NULL,
    shared_summary TEXT NOT NULL DEFAULT '',
    roles_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'pending_approval',
    approval_id TEXT NOT NULL DEFAULT '',
    results_json TEXT NOT NULL DEFAULT '{}',
    synthesis_json TEXT NOT NULL DEFAULT '{}',
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);
"""


def _now_ms() -> int:
    return int(time.time() * 1000)


class UnifiedStorage:
    """线程安全的统一 SQLite WAL 事务管理器，支持 :memory: 与磁盘数据库。"""

    def __init__(self, db_path: str | Path) -> None:
        raw = str(db_path)
        self._is_memory = raw == ":memory:"
        self._db_path_str = raw
        self._db_path: Path | None = None if self._is_memory else Path(raw)
        if self._db_path is not None:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._mem_conn: sqlite3.Connection | None = (
            self._open_connection() if self._is_memory else None
        )
        self._migrate()

    @property
    def db_path_str(self) -> str:
        return self._db_path_str

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self._db_path_str,
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000;")
        if not self._is_memory:
            conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    @contextlib.contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._mem_conn is not None:
                yield self._mem_conn
                return
            conn = self._open_connection()
            try:
                yield conn
            finally:
                conn.close()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """开启 BEGIN IMMEDIATE 原子写事务，失败自动回滚。"""
        with self._lock:
            should_close = self._mem_conn is None
            conn = self._mem_conn if self._mem_conn is not None else self._open_connection()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                yield conn
                conn.execute("COMMIT;")
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK;")
                raise
            finally:
                if should_close:
                    conn.close()

    def _migrate(self) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at_ms INTEGER NOT NULL
                )
                """
            )
            row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
            current_ver = int(row["v"]) if row is not None and row["v"] is not None else 0
            if current_ver < 1:
                for stmt in _MIGRATION_V1_SQL.split(";"):
                    cleaned = stmt.strip()
                    if cleaned:
                        conn.execute(cleaned)
                conn.execute(
                    "INSERT OR REPLACE INTO schema_migrations "
                    "(version, applied_at_ms) VALUES (?, ?)",
                    (1, _now_ms()),
                )

    def schema_version(self) -> int:
        with self.read_conn() as conn:
            row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
            return int(row["v"]) if row is not None and row["v"] is not None else 0

    def close(self) -> None:
        with self._lock:
            if self._mem_conn is not None:
                self._mem_conn.close()
                self._mem_conn = None


__all__ = ["CURRENT_SCHEMA_VERSION", "UnifiedStorage"]
