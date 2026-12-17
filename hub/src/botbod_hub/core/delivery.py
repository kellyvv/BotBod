"""BotBod 中枢消息送达与设备播放回执追踪器。

区分“中枢已受理”“无接收通道”“已无损入队”“队列溢出/旧消息被挤出”“网关已下发”
与“设备确认已播放/已展示”，杜绝仅凭内存入队即宣称硬件真实完成。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections import OrderedDict
from enum import StrEnum
from pathlib import Path
from typing import Any


def _now_ms() -> int:
    return int(time.time() * 1000)


class DeliveryStage(StrEnum):
    """消息/命令下发到终端的真实交付阶段。"""

    ACCEPTED = "accepted"
    NO_RECEIVER = "no_receiver"
    QUEUED = "queued"
    OVERFLOWED = "overflowed"
    DROPPED = "dropped"
    EVICTED = "evicted"
    DISPATCHED = "dispatched"
    PLAYED = "played"
    DISPLAYED = "displayed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


_TERMINAL_STAGES: frozenset[DeliveryStage] = frozenset(
    {
        DeliveryStage.PLAYED,
        DeliveryStage.DISPLAYED,
        DeliveryStage.FAILED,
        DeliveryStage.CANCELLED,
    }
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS delivery_receipts (
    message_id TEXT PRIMARY KEY,
    node_id TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    stage TEXT NOT NULL,
    matched_subscribers INTEGER NOT NULL DEFAULT 0,
    overflow_count INTEGER NOT NULL DEFAULT 0,
    played_samples INTEGER,
    detail TEXT NOT NULL DEFAULT '',
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_delivery_receipts_node_updated
    ON delivery_receipts(node_id, updated_at_ms DESC);
"""


class DeliveryTracker:
    """线程安全的命令与播报交付回执追踪器（内存有界缓存 + SQLite 持久化）。"""

    def __init__(self, db_path: Path | str | None = None, *, max_cached: int = 1024) -> None:
        self._db_path = Path(db_path) if db_path is not None else None
        self._max_cached = max(64, int(max_cached))
        self._lock = threading.RLock()
        self._cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        if self._db_path is not None:
            self._init_sqlite()

    def _connect(self) -> sqlite3.Connection:
        assert self._db_path is not None
        conn = sqlite3.connect(
            str(self._db_path),
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_sqlite(self) -> None:
        assert self._db_path is not None
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(_SCHEMA_SQL)
            finally:
                conn.close()

    def _cache_put_locked(self, record: dict[str, Any]) -> None:
        mid = str(record["message_id"])
        self._cache[mid] = dict(record)
        self._cache.move_to_end(mid)
        while len(self._cache) > self._max_cached:
            self._cache.popitem(last=False)

    def _persist_locked(self, record: dict[str, Any]) -> None:
        if self._db_path is None:
            return
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO delivery_receipts (
                    message_id, node_id, bot_id, kind, stage,
                    matched_subscribers, overflow_count, played_samples,
                    detail, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(message_id) DO UPDATE SET
                    stage = excluded.stage,
                    matched_subscribers = excluded.matched_subscribers,
                    overflow_count = excluded.overflow_count,
                    played_samples = COALESCE(
                        excluded.played_samples, delivery_receipts.played_samples
                    ),
                    detail = excluded.detail,
                    updated_at_ms = excluded.updated_at_ms
                """,
                (
                    record["message_id"],
                    record["node_id"],
                    record["bot_id"],
                    record["kind"],
                    record["stage"],
                    int(record["matched_subscribers"]),
                    int(record["overflow_count"]),
                    record.get("played_samples"),
                    str(record.get("detail") or ""),
                    int(record["created_at_ms"]),
                    int(record["updated_at_ms"]),
                ),
            )
        except sqlite3.Error:
            # 交付回执持久化失败不得反向击穿实时播报主路径
            pass
        finally:
            conn.close()

    def record(
        self,
        *,
        message_id: str,
        node_id: str,
        bot_id: str,
        kind: str,
        stage: DeliveryStage | str,
        matched_subscribers: int = 0,
        overflow_count: int = 0,
        played_samples: int | None = None,
        detail: str = "",
    ) -> dict[str, Any]:
        """创建或更新一条交付追踪记录。"""
        now = _now_ms()
        norm_stage = str(DeliveryStage(stage))
        with self._lock:
            existing = self._cache.get(message_id)
            created_at = int(existing["created_at_ms"]) if existing else now
            rec: dict[str, Any] = {
                "message_id": str(message_id),
                "node_id": str(node_id),
                "bot_id": str(bot_id),
                "kind": str(kind),
                "stage": norm_stage,
                "matched_subscribers": max(0, int(matched_subscribers)),
                "overflow_count": max(0, int(overflow_count)),
                "played_samples": played_samples
                if played_samples is not None
                else (existing.get("played_samples") if existing else None),
                "detail": str(detail or ""),
                "created_at_ms": created_at,
                "updated_at_ms": now,
            }
            self._cache_put_locked(rec)
            self._persist_locked(rec)
            return dict(rec)

    def transition(
        self,
        message_id: str,
        stage: DeliveryStage | str,
        *,
        node_id: str | None = None,
        played_samples: int | None = None,
        detail: str | None = None,
    ) -> dict[str, Any] | None:
        """推进已有交付记录的阶段；终态记录拒绝被旧事件倒退覆盖。"""
        norm_stage = DeliveryStage(stage)
        with self._lock:
            existing = self.get(message_id)
            if existing is None:
                return None
            if node_id is not None and existing["node_id"] != node_id:
                # 严防错端回执篡改其他设备的交付记录
                return None
            cur_stage = DeliveryStage(existing["stage"])
            if cur_stage in _TERMINAL_STAGES and norm_stage != cur_stage:
                return dict(existing)
            now = _now_ms()
            updated = dict(existing)
            updated["stage"] = str(norm_stage)
            if played_samples is not None:
                updated["played_samples"] = int(played_samples)
            if detail is not None:
                updated["detail"] = str(detail)
            updated["updated_at_ms"] = now
            self._cache_put_locked(updated)
            self._persist_locked(updated)
            return dict(updated)

    def mark_evicted(
        self,
        message_id: str,
        *,
        reason: str = "queue_overflow_evicted",
    ) -> dict[str, Any] | None:
        """将因队列溢出被挤出丢弃的未消费消息标记为 EVICTED。"""
        return self.transition(message_id, DeliveryStage.EVICTED, detail=reason)

    def get(self, message_id: str) -> dict[str, Any] | None:
        """按消息编号查询交付回执记录（先读内存缓存，再回查 SQLite）。"""
        if not message_id:
            return None
        with self._lock:
            cached = self._cache.get(message_id)
            if cached is not None:
                return dict(cached)
            if self._db_path is None:
                return None
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM delivery_receipts WHERE message_id = ?",
                    (message_id,),
                ).fetchone()
                if row is None:
                    return None
                rec = {
                    "message_id": str(row["message_id"]),
                    "node_id": str(row["node_id"]),
                    "bot_id": str(row["bot_id"]),
                    "kind": str(row["kind"]),
                    "stage": str(row["stage"]),
                    "matched_subscribers": int(row["matched_subscribers"]),
                    "overflow_count": int(row["overflow_count"]),
                    "played_samples": (
                        int(row["played_samples"]) if row["played_samples"] is not None else None
                    ),
                    "detail": str(row["detail"] or ""),
                    "created_at_ms": int(row["created_at_ms"]),
                    "updated_at_ms": int(row["updated_at_ms"]),
                }
                self._cache_put_locked(rec)
                return dict(rec)
            except sqlite3.Error:
                return None
            finally:
                conn.close()

    def list_recent(
        self,
        *,
        node_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """按更新时间倒序返回最近的交付回执列表。"""
        bounded = max(1, min(int(limit), 200))
        with self._lock:
            if self._db_path is None:
                items = list(reversed(self._cache.values()))
                if node_id:
                    items = [x for x in items if x["node_id"] == node_id]
                return [dict(x) for x in items[:bounded]]
            conn = self._connect()
            try:
                if node_id:
                    rows = conn.execute(
                        """
                        SELECT * FROM delivery_receipts
                        WHERE node_id = ?
                        ORDER BY updated_at_ms DESC
                        LIMIT ?
                        """,
                        (node_id, bounded),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT * FROM delivery_receipts
                        ORDER BY updated_at_ms DESC
                        LIMIT ?
                        """,
                        (bounded,),
                    ).fetchall()
                return [
                    {
                        "message_id": str(r["message_id"]),
                        "node_id": str(r["node_id"]),
                        "bot_id": str(r["bot_id"]),
                        "kind": str(r["kind"]),
                        "stage": str(r["stage"]),
                        "matched_subscribers": int(r["matched_subscribers"]),
                        "overflow_count": int(r["overflow_count"]),
                        "played_samples": (
                            int(r["played_samples"]) if r["played_samples"] is not None else None
                        ),
                        "detail": str(r["detail"] or ""),
                        "created_at_ms": int(r["created_at_ms"]),
                        "updated_at_ms": int(r["updated_at_ms"]),
                    }
                    for r in rows
                ]
            except sqlite3.Error:
                return []
            finally:
                conn.close()


__all__ = ["DeliveryStage", "DeliveryTracker"]
