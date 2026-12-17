"""BotBod 会话记忆与路由持久化存储（纯标准库 SQLite WAL，零 aiosqlite 依赖）。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from botbod_hub.core.errors import sanitize_core_text, sanitize_core_value
from botbod_hub.security.redaction import redact_value

MessageRole = Literal["user", "assistant", "system", "tool"]


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclass(frozen=True, slots=True)
class SessionMessage:
    """持久化单条会话历史记录。"""

    id: int
    node_id: str
    bot_id: str
    session_id: str
    turn_id: str
    role: str
    modality: str
    content: str
    metadata: dict[str, Any]
    created_at_ms: int


class SessionMemoryStore:
    """按 (node_id, bot_id, session_id) 三元组严格隔离的 SQLite WAL 会话记忆存储。"""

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
        self._init_schema()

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

    def _acquire_conn(self) -> tuple[sqlite3.Connection, bool]:
        if self._mem_conn is not None:
            return self._mem_conn, False
        return self._open_connection(), True

    def _init_schema(self) -> None:
        with self._lock:
            conn, should_close = self._acquire_conn()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS session_messages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        node_id TEXT NOT NULL,
                        bot_id TEXT NOT NULL,
                        session_id TEXT NOT NULL,
                        turn_id TEXT NOT NULL,
                        role TEXT NOT NULL,
                        modality TEXT NOT NULL DEFAULT 'text',
                        content TEXT NOT NULL,
                        metadata_json TEXT NOT NULL DEFAULT '{}',
                        created_at_ms INTEGER NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_session_msgs_scope
                    ON session_messages(node_id, bot_id, session_id, id)
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS device_routing_state (
                        node_id TEXT PRIMARY KEY,
                        active_bot_id TEXT NOT NULL,
                        updated_at_ms INTEGER NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS remote_bot_sessions (
                        node_id TEXT NOT NULL,
                        bot_id TEXT NOT NULL,
                        session_id TEXT NOT NULL,
                        remote_session_id TEXT NOT NULL,
                        updated_at_ms INTEGER NOT NULL,
                        PRIMARY KEY (node_id, bot_id, session_id)
                    )
                    """
                )
                conn.execute("COMMIT;")
            except sqlite3.Error:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                if should_close:
                    conn.close()

    def append_message(
        self,
        *,
        node_id: str,
        bot_id: str,
        session_id: str,
        turn_id: str,
        role: MessageRole | str,
        content: str,
        modality: str = "text",
        metadata: Mapping[str, Any] | None = None,
        created_at_ms: int | None = None,
    ) -> SessionMessage:
        """对内容与元数据执行编码清洗与脱敏后，按三元组隔离写入会话历史记录。"""
        safe_content = sanitize_core_text(str(content or ""))
        cleaned_meta = sanitize_core_value(dict(metadata)) if metadata else {}
        safe_meta_obj = redact_value(cleaned_meta) if cleaned_meta else {}
        if not isinstance(safe_meta_obj, dict):
            safe_meta_obj = {"value": safe_meta_obj}
        meta_json = json.dumps(safe_meta_obj, ensure_ascii=False, separators=(",", ":"))
        safe_node = sanitize_core_text(node_id)
        safe_bot = sanitize_core_text(bot_id)
        safe_sess = sanitize_core_text(session_id)
        safe_turn = sanitize_core_text(turn_id)
        ts = _now_ms() if created_at_ms is None else int(created_at_ms)
        role_str = str(role).strip().lower() or "user"
        mod_str = str(modality).strip().lower() or "text"

        with self._lock:
            conn, should_close = self._acquire_conn()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                cur = conn.execute(
                    """
                    INSERT INTO session_messages (
                        node_id, bot_id, session_id, turn_id,
                        role, modality, content, metadata_json, created_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        safe_node,
                        safe_bot,
                        safe_sess,
                        safe_turn,
                        role_str,
                        mod_str,
                        safe_content,
                        meta_json,
                        ts,
                    ),
                )
                row_id = int(cur.lastrowid or 0)
                conn.execute("COMMIT;")
            except sqlite3.Error:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                if should_close:
                    conn.close()

        return SessionMessage(
            id=row_id,
            node_id=safe_node,
            bot_id=safe_bot,
            session_id=safe_sess,
            turn_id=safe_turn,
            role=role_str,
            modality=mod_str,
            content=safe_content,
            metadata=safe_meta_obj,
            created_at_ms=ts,
        )

    async def aappend_message(
        self,
        *,
        node_id: str,
        bot_id: str,
        session_id: str,
        turn_id: str,
        role: MessageRole | str,
        content: str,
        modality: str = "text",
        metadata: Mapping[str, Any] | None = None,
        created_at_ms: int | None = None,
    ) -> SessionMessage:
        """异步卸载追加会话消息。"""
        return await asyncio.to_thread(
            self.append_message,
            node_id=node_id,
            bot_id=bot_id,
            session_id=session_id,
            turn_id=turn_id,
            role=role,
            content=content,
            modality=modality,
            metadata=metadata,
            created_at_ms=created_at_ms,
        )

    def get_history(
        self,
        node_id: str,
        bot_id: str,
        session_id: str,
        *,
        limit: int = 20,
    ) -> list[SessionMessage]:
        """按时间升序返回指定 (node_id, bot_id, session_id) 隔离作用域内的最近 limit 条消息。"""
        if limit <= 0:
            return []
        with self._lock:
            conn, should_close = self._acquire_conn()
            try:
                rows = conn.execute(
                    """
                    SELECT * FROM (
                        SELECT id, node_id, bot_id, session_id, turn_id,
                               role, modality, content, metadata_json, created_at_ms
                        FROM session_messages
                        WHERE node_id = ? AND bot_id = ? AND session_id = ?
                        ORDER BY id DESC
                        LIMIT ?
                    ) sub
                    ORDER BY id ASC
                    """,
                    (node_id, bot_id, session_id, int(limit)),
                ).fetchall()
            finally:
                if should_close:
                    conn.close()

        messages: list[SessionMessage] = []
        for row in rows:
            try:
                meta = json.loads(row["metadata_json"])
                if not isinstance(meta, dict):
                    meta = {}
            except Exception:  # noqa: BLE001
                meta = {}
            messages.append(
                SessionMessage(
                    id=int(row["id"]),
                    node_id=str(row["node_id"]),
                    bot_id=str(row["bot_id"]),
                    session_id=str(row["session_id"]),
                    turn_id=str(row["turn_id"]),
                    role=str(row["role"]),
                    modality=str(row["modality"]),
                    content=str(row["content"]),
                    metadata=meta,
                    created_at_ms=int(row["created_at_ms"]),
                )
            )
        return messages

    async def aget_history(
        self,
        node_id: str,
        bot_id: str,
        session_id: str,
        *,
        limit: int = 20,
    ) -> list[SessionMessage]:
        """异步读取隔离会话历史。"""
        return await asyncio.to_thread(
            self.get_history,
            node_id,
            bot_id,
            session_id,
            limit=limit,
        )

    def clear_session(self, node_id: str, bot_id: str, session_id: str) -> int:
        """清空指定 (node_id, bot_id, session_id) 作用域的记忆，返回删除条数。"""
        with self._lock:
            conn, should_close = self._acquire_conn()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                cur = conn.execute(
                    """
                    DELETE FROM session_messages
                    WHERE node_id = ? AND bot_id = ? AND session_id = ?
                    """,
                    (node_id, bot_id, session_id),
                )
                conn.execute(
                    """
                    DELETE FROM remote_bot_sessions
                    WHERE node_id = ? AND bot_id = ? AND session_id = ?
                    """,
                    (node_id, bot_id, session_id),
                )
                deleted = int(cur.rowcount or 0)
                conn.execute("COMMIT;")
                return deleted
            except sqlite3.Error:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                if should_close:
                    conn.close()

    async def aclear_session(self, node_id: str, bot_id: str, session_id: str) -> int:
        """异步清空指定作用域会话历史。"""
        return await asyncio.to_thread(self.clear_session, node_id, bot_id, session_id)

    def get_active_bot(self, node_id: str) -> str | None:
        """读取持久化记录中设备上次激活的 Bot 标识。"""
        with self._lock:
            conn, should_close = self._acquire_conn()
            try:
                row = conn.execute(
                    "SELECT active_bot_id FROM device_routing_state WHERE node_id = ?",
                    (node_id,),
                ).fetchone()
                return str(row["active_bot_id"]) if row is not None else None
            finally:
                if should_close:
                    conn.close()

    async def aget_active_bot(self, node_id: str) -> str | None:
        """异步读取设备激活 Bot。"""
        return await asyncio.to_thread(self.get_active_bot, node_id)

    def set_active_bot(self, node_id: str, bot_id: str) -> None:
        """原子持久化设备当前激活 Bot 标识。"""
        ts = _now_ms()
        with self._lock:
            conn, should_close = self._acquire_conn()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    """
                    INSERT INTO device_routing_state (node_id, active_bot_id, updated_at_ms)
                    VALUES (?, ?, ?)
                    ON CONFLICT(node_id) DO UPDATE SET
                        active_bot_id = excluded.active_bot_id,
                        updated_at_ms = excluded.updated_at_ms
                    """,
                    (node_id, bot_id, ts),
                )
                conn.execute("COMMIT;")
            except sqlite3.Error:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                if should_close:
                    conn.close()

    async def aset_active_bot(self, node_id: str, bot_id: str) -> None:
        """异步持久化设备激活 Bot。"""
        await asyncio.to_thread(self.set_active_bot, node_id, bot_id)

    def get_remote_session_id(
        self,
        node_id: str,
        bot_id: str,
        session_id: str,
    ) -> str | None:
        """按 (node_id, bot_id, session_id) 隔离作用域读取已持久化的云端会话标识。"""
        safe_node = sanitize_core_text(node_id).strip()
        safe_bot = sanitize_core_text(bot_id).strip()
        safe_sess = sanitize_core_text(session_id).strip()
        if not safe_node or not safe_bot or not safe_sess:
            return None
        with self._lock:
            conn, should_close = self._acquire_conn()
            try:
                row = conn.execute(
                    """
                    SELECT remote_session_id
                    FROM remote_bot_sessions
                    WHERE node_id = ? AND bot_id = ? AND session_id = ?
                    """,
                    (safe_node, safe_bot, safe_sess),
                ).fetchone()
                if row is None:
                    return None
                val = str(row["remote_session_id"] or "").strip()
                return val or None
            finally:
                if should_close:
                    conn.close()

    async def aget_remote_session_id(
        self,
        node_id: str,
        bot_id: str,
        session_id: str,
    ) -> str | None:
        """异步读取隔离作用域下的云端会话标识。"""
        return await asyncio.to_thread(
            self.get_remote_session_id,
            node_id,
            bot_id,
            session_id,
        )

    def set_remote_session_id(
        self,
        node_id: str,
        bot_id: str,
        session_id: str,
        remote_session_id: str,
    ) -> None:
        """原子持久化 (node_id, bot_id, session_id) 对应的云端会话标识（如 conversation_id）。"""
        safe_node = sanitize_core_text(node_id).strip()
        safe_bot = sanitize_core_text(bot_id).strip()
        safe_sess = sanitize_core_text(session_id).strip()
        safe_remote = sanitize_core_text(str(remote_session_id or "")).strip()
        if not safe_node or not safe_bot or not safe_sess or not safe_remote:
            return
        ts = _now_ms()
        with self._lock:
            conn, should_close = self._acquire_conn()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    """
                    INSERT INTO remote_bot_sessions (
                        node_id, bot_id, session_id, remote_session_id, updated_at_ms
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(node_id, bot_id, session_id) DO UPDATE SET
                        remote_session_id = excluded.remote_session_id,
                        updated_at_ms = excluded.updated_at_ms
                    """,
                    (safe_node, safe_bot, safe_sess, safe_remote, ts),
                )
                conn.execute("COMMIT;")
            except sqlite3.Error:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                if should_close:
                    conn.close()

    async def aset_remote_session_id(
        self,
        node_id: str,
        bot_id: str,
        session_id: str,
        remote_session_id: str,
    ) -> None:
        """异步持久化云端会话标识。"""
        await asyncio.to_thread(
            self.set_remote_session_id,
            node_id,
            bot_id,
            session_id,
            remote_session_id,
        )

    def delete_remote_session_id(
        self,
        node_id: str,
        bot_id: str,
        session_id: str,
    ) -> int:
        """删除指定 (node_id, bot_id, session_id) 对应的失效云端会话标识。"""
        safe_node = sanitize_core_text(node_id).strip()
        safe_bot = sanitize_core_text(bot_id).strip()
        safe_sess = sanitize_core_text(session_id).strip()
        if not safe_node or not safe_bot or not safe_sess:
            return 0
        with self._lock:
            conn, should_close = self._acquire_conn()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                cur = conn.execute(
                    """
                    DELETE FROM remote_bot_sessions
                    WHERE node_id = ? AND bot_id = ? AND session_id = ?
                    """,
                    (safe_node, safe_bot, safe_sess),
                )
                deleted = int(cur.rowcount or 0)
                conn.execute("COMMIT;")
                return deleted
            except sqlite3.Error:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                if should_close:
                    conn.close()

    async def adelete_remote_session_id(
        self,
        node_id: str,
        bot_id: str,
        session_id: str,
    ) -> int:
        """异步删除指定作用域的云端会话标识。"""
        return await asyncio.to_thread(
            self.delete_remote_session_id,
            node_id,
            bot_id,
            session_id,
        )

    def close(self) -> None:
        """释放内存连接（文件连接在每次事务后即时关闭）。"""
        with self._lock:
            if self._mem_conn is not None:
                self._mem_conn.close()
                self._mem_conn = None


__all__ = [
    "MessageRole",
    "SessionMemoryStore",
    "SessionMessage",
]
