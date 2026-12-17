"""BotBod 第四阶段分层可控长期记忆管理器。

明确划清三类数据边界：
1. 近期对话（short_term_dialogue）：保留在各自智能体与设备隔离的会话存储中，严禁混入本表；
2. 任务事实（task_fact）：独立持久化于 jobs / job_events 表，严禁混入本表；
3. 结构化长期偏好与用户确认事实（long_term_memories）：由本模块统一管理，仅支持
   preference / fact / relationship 三类，必须经用户显式确认（confirmed_by_user=True）
   方能作为生效偏好注入。

彻底删除长期记忆时，在同一个 SQLite 原子事务内物理清除记录与派生摘要，并自动暂停
automation_rules 中依赖该记忆的全部生效规则，返回受影响规则编号与最小审计提示。
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from botbod_hub.core.errors import CoreError, CoreErrorCode, sanitize_core_text
from botbod_hub.core.identity import (
    DEFAULT_COMPANION_ID,
    DEFAULT_OWNER_ID,
    CompanionIdentityManager,
)
from botbod_hub.storage.sqlite import UnifiedStorage

ALLOWED_MEMORY_CATEGORIES: tuple[str, ...] = (
    "preference",
    "fact",
    "relationship",
)

# 显式标注三层记忆的归属边界，防止短期原始对话或任务事实越界写入长期记忆表
MEMORY_LAYER_BOUNDARIES: dict[str, str] = {
    "short_term_dialogue": "由各智能体与设备隔离的会话记忆存储管理，不进入 long_term_memories",
    "task_fact": "独立持久化于 jobs 与 job_events 表，不进入 long_term_memories",
    "long_term_preference": "仅保存用户确认的结构化偏好、事实与关系，持久化于 long_term_memories",
}


class MemoryLayer(StrEnum):
    """三层记忆架构边界枚举。"""

    SHORT_TERM_DIALOGUE = "short_term_dialogue"
    TASK_FACT = "task_fact"
    LONG_TERM_PREFERENCE = "long_term_preference"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _normalize_str_tuple(values: Sequence[str] | None, *, max_chars: int = 128) -> tuple[str, ...]:
    if not values:
        return ()
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in values:
        item = sanitize_core_text(str(raw), max_chars=max_chars, strip_whitespace=True)
        if item and item not in seen:
            seen.add(item)
            cleaned.append(item)
    return tuple(cleaned)


def _validate_category(category: str) -> str:
    cleaned = sanitize_core_text(category, max_chars=32, strip_whitespace=True).lower()
    if cleaned not in ALLOWED_MEMORY_CATEGORIES:
        allowed_desc = "、".join(ALLOWED_MEMORY_CATEGORIES)
        raise CoreError(
            CoreErrorCode.INVALID_ARGUMENT,
            f"不支持的长期记忆类别 '{cleaned}'；仅允许 {allowed_desc}"
            "（近期对话与任务事实禁止写入长期记忆表）",
        )
    return cleaned


def _build_derived_summary(key_name: str, content: str, explicit_summary: str | None = None) -> str:
    if explicit_summary is not None and explicit_summary.strip():
        return sanitize_core_text(explicit_summary, max_chars=200, strip_whitespace=True)
    clean_content = sanitize_core_text(content, max_chars=160, strip_whitespace=True)
    clean_key = sanitize_core_text(key_name, max_chars=48, strip_whitespace=True)
    if clean_key:
        return sanitize_core_text(f"{clean_key}: {clean_content}", max_chars=200)
    return clean_content


def _scope_allows(allowed_list: tuple[str, ...], target: str) -> bool:
    """最小权限原则：未显式授权（空列表）默认拒绝，仅当显式包含目标或通配符 * 时放行。"""
    if not target or not allowed_list:
        return False
    return target in allowed_list or "*" in allowed_list


@dataclass(frozen=True, slots=True)
class LongTermMemoryRecord:
    """持久化结构化长期记忆记录，与 long_term_memories 表逐列对齐。"""

    memory_id: str
    owner_id: str
    companion_id: str
    category: str
    key_name: str
    content: str
    derived_summary: str
    source: str
    source_ref: str
    scope_nodes: tuple[str, ...]
    allowed_bots: tuple[str, ...]
    confirmed_by_user: bool
    expires_at_ms: int | None
    created_at_ms: int
    updated_at_ms: int

    def is_expired(self, now_ms: int | None = None) -> bool:
        if self.expires_at_ms is None:
            return False
        ts = _now_ms() if now_ms is None else int(now_ms)
        return ts >= self.expires_at_ms

    def is_effective(self, now_ms: int | None = None) -> bool:
        """只有用户显式确认且未过期的记忆才允许生效。"""
        return self.confirmed_by_user and not self.is_expired(now_ms)

    def allows_node(self, node_id: str) -> bool:
        return _scope_allows(self.scope_nodes, node_id)

    def allows_bot(self, bot_id: str) -> bool:
        return _scope_allows(self.allowed_bots, bot_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "memory_id": self.memory_id,
            "owner_id": self.owner_id,
            "companion_id": self.companion_id,
            "category": self.category,
            "key_name": self.key_name,
            "content": self.content,
            "derived_summary": self.derived_summary,
            "source": self.source,
            "source_ref": self.source_ref,
            "scope_nodes": list(self.scope_nodes),
            "allowed_bots": list(self.allowed_bots),
            "confirmed_by_user": self.confirmed_by_user,
            "expires_at_ms": self.expires_at_ms,
            "created_at_ms": self.created_at_ms,
            "updated_at_ms": self.updated_at_ms,
        }


@dataclass(frozen=True, slots=True)
class MemoryDeletionReceipt:
    """彻底删除长期记忆后的联动回执与最小审计提示。"""

    memory_id: str
    deleted: bool
    cleared_derived_summary: bool
    paused_rule_ids: tuple[str, ...]
    audit_notice: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "memory_id": self.memory_id,
            "deleted": self.deleted,
            "cleared_derived_summary": self.cleared_derived_summary,
            "paused_rule_ids": list(self.paused_rule_ids),
            "audit_notice": dict(self.audit_notice),
        }


@dataclass(frozen=True, slots=True)
class AuthorizedHandoffSummary:
    """切换智能体时的最小必要授权摘要（绝不含历史原始对话）。"""

    bot_id: str
    node_id: str
    companion_id: str
    owner_id: str
    generated_at_ms: int
    items: tuple[dict[str, Any], ...]
    summary_text: str
    omitted_count: int
    blocked_by_device_grant: bool = False
    includes_raw_dialogue: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "bot_id": self.bot_id,
            "node_id": self.node_id,
            "companion_id": self.companion_id,
            "owner_id": self.owner_id,
            "generated_at_ms": self.generated_at_ms,
            "items": [dict(item) for item in self.items],
            "summary_text": self.summary_text,
            "omitted_count": self.omitted_count,
            "blocked_by_device_grant": self.blocked_by_device_grant,
            "includes_raw_dialogue": self.includes_raw_dialogue,
        }


class LongTermMemoryManager:
    """分层可控长期记忆管理器，强制用户确认、授权范围隔离与删除联动暂停规则。"""

    def __init__(
        self,
        storage: UnifiedStorage,
        *,
        identity_manager: CompanionIdentityManager | None = None,
    ) -> None:
        self._storage = storage
        self._identity = identity_manager

    @staticmethod
    def _row_to_record(row: Any) -> LongTermMemoryRecord:
        scope_nodes = tuple(json.loads(str(row["scope_nodes_json"] or "[]")))
        allowed_bots = tuple(json.loads(str(row["allowed_bots_json"] or "[]")))
        return LongTermMemoryRecord(
            memory_id=str(row["memory_id"]),
            owner_id=str(row["owner_id"]),
            companion_id=str(row["companion_id"]),
            category=str(row["category"]),
            key_name=str(row["key_name"]),
            content=str(row["content"]),
            derived_summary=str(row["derived_summary"]),
            source=str(row["source"]),
            source_ref=str(row["source_ref"]),
            scope_nodes=scope_nodes,
            allowed_bots=allowed_bots,
            confirmed_by_user=bool(row["confirmed_by_user"]),
            expires_at_ms=(
                int(row["expires_at_ms"]) if row["expires_at_ms"] is not None else None
            ),
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
        )

    def propose_memory(
        self,
        *,
        category: str,
        content: str,
        key_name: str = "",
        derived_summary: str | None = None,
        source: str = "user_confirmed",
        source_ref: str = "",
        scope_nodes: Sequence[str] | None = None,
        allowed_bots: Sequence[str] | None = None,
        expires_at_ms: int | None = None,
        owner_id: str = DEFAULT_OWNER_ID,
        companion_id: str = DEFAULT_COMPANION_ID,
        memory_id: str | None = None,
        now_ms: int | None = None,
    ) -> LongTermMemoryRecord:
        """写入待确认长期记忆草稿（confirmed_by_user 默认为 False，未确认前绝不生效）。"""
        resolved_cat = _validate_category(category)
        clean_content = sanitize_core_text(content, max_chars=600, strip_whitespace=True)
        if not clean_content:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "长期记忆内容不能为空")

        ts = _now_ms() if now_ms is None else int(now_ms)
        if expires_at_ms is not None and int(expires_at_ms) <= ts:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "长期记忆有效期必须晚于当前时间")

        mid = sanitize_core_text(
            memory_id or f"mem_{uuid.uuid4().hex[:12]}",
            max_chars=64,
            strip_whitespace=True,
        )
        clean_key = sanitize_core_text(key_name, max_chars=64, strip_whitespace=True)
        summary = _build_derived_summary(clean_key, clean_content, derived_summary)
        clean_source = sanitize_core_text(
            source or "user_confirmed",
            max_chars=64,
            strip_whitespace=True,
        )
        clean_source_ref = sanitize_core_text(source_ref, max_chars=128, strip_whitespace=True)
        nodes = _normalize_str_tuple(scope_nodes)
        bots = _normalize_str_tuple(allowed_bots)
        oid = sanitize_core_text(owner_id or DEFAULT_OWNER_ID, max_chars=64, strip_whitespace=True)
        cid = sanitize_core_text(
            companion_id or DEFAULT_COMPANION_ID,
            max_chars=64,
            strip_whitespace=True,
        )

        with self._storage.transaction() as conn:
            conn.execute(
                """
                INSERT INTO long_term_memories (
                    memory_id, owner_id, companion_id, category, key_name,
                    content, derived_summary, source, source_ref,
                    scope_nodes_json, allowed_bots_json, confirmed_by_user,
                    expires_at_ms, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mid,
                    oid,
                    cid,
                    resolved_cat,
                    clean_key,
                    clean_content,
                    summary,
                    clean_source,
                    clean_source_ref,
                    json.dumps(list(nodes), ensure_ascii=False),
                    json.dumps(list(bots), ensure_ascii=False),
                    0,
                    expires_at_ms,
                    ts,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM long_term_memories WHERE memory_id = ?",
                (mid,),
            ).fetchone()
            assert row is not None
            return self._row_to_record(row)

    def confirm_memory(
        self,
        memory_id: str,
        *,
        scope_nodes: Sequence[str] | None = None,
        allowed_bots: Sequence[str] | None = None,
        expires_at_ms: int | None = None,
        clear_expiry: bool = False,
        derived_summary: str | None = None,
        now_ms: int | None = None,
    ) -> LongTermMemoryRecord:
        """经用户显式确认使长期记忆生效，可在确认时进一步收紧设备与智能体授权范围。"""
        ts = _now_ms() if now_ms is None else int(now_ms)
        with self._storage.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM long_term_memories WHERE memory_id = ?",
                (memory_id,),
            ).fetchone()
            if row is None:
                raise CoreError(
                    CoreErrorCode.INVALID_ARGUMENT,
                    f"长期记忆不存在: {memory_id}",
                    http_status=404,
                )
            cur = self._row_to_record(row)
            next_nodes = (
                _normalize_str_tuple(scope_nodes) if scope_nodes is not None else cur.scope_nodes
            )
            next_bots = (
                _normalize_str_tuple(allowed_bots) if allowed_bots is not None else cur.allowed_bots
            )
            if clear_expiry:
                next_expiry = None
            elif expires_at_ms is not None:
                if int(expires_at_ms) <= ts:
                    raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "确认的有效期必须晚于当前时间")
                next_expiry = int(expires_at_ms)
            else:
                next_expiry = cur.expires_at_ms

            next_summary = (
                _build_derived_summary(cur.key_name, cur.content, derived_summary)
                if derived_summary is not None
                else cur.derived_summary
            )
            conn.execute(
                """
                UPDATE long_term_memories
                SET confirmed_by_user = 1,
                    scope_nodes_json = ?,
                    allowed_bots_json = ?,
                    expires_at_ms = ?,
                    derived_summary = ?,
                    updated_at_ms = ?
                WHERE memory_id = ?
                """,
                (
                    json.dumps(list(next_nodes), ensure_ascii=False),
                    json.dumps(list(next_bots), ensure_ascii=False),
                    next_expiry,
                    next_summary,
                    ts,
                    memory_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM long_term_memories WHERE memory_id = ?",
                (memory_id,),
            ).fetchone()
            assert updated is not None
            return self._row_to_record(updated)

    def get_memory(self, memory_id: str) -> LongTermMemoryRecord | None:
        with self._storage.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM long_term_memories WHERE memory_id = ?",
                (memory_id,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_record(row)

    def list_memories(
        self,
        *,
        owner_id: str = DEFAULT_OWNER_ID,
        companion_id: str | None = None,
        category: str | None = None,
        source: str | None = None,
        source_ref: str | None = None,
        confirmed_only: bool = False,
        include_expired: bool = False,
        node_id: str | None = None,
        bot_id: str | None = None,
        now_ms: int | None = None,
    ) -> list[LongTermMemoryRecord]:
        """按归属、类别、来源、确认态、期限及设备/智能体授权范围检索长期记忆。"""
        ts = _now_ms() if now_ms is None else int(now_ms)
        clauses: list[str] = ["owner_id = ?"]
        params: list[Any] = [owner_id]
        if companion_id is not None:
            clauses.append("companion_id = ?")
            params.append(companion_id)
        if category is not None:
            clauses.append("category = ?")
            params.append(_validate_category(category))
        if source is not None:
            clauses.append("source = ?")
            params.append(source)
        if source_ref is not None:
            clauses.append("source_ref = ?")
            params.append(source_ref)
        if confirmed_only:
            clauses.append("confirmed_by_user = 1")

        where_sql = " AND ".join(clauses)
        with self._storage.read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM long_term_memories
                WHERE {where_sql}
                ORDER BY updated_at_ms DESC, memory_id ASC
                """,
                tuple(params),
            ).fetchall()

        results: list[LongTermMemoryRecord] = []
        for row in rows:
            rec = self._row_to_record(row)
            if not include_expired and rec.is_expired(ts):
                continue
            if node_id is not None and not rec.allows_node(node_id):
                continue
            if bot_id is not None and not rec.allows_bot(bot_id):
                continue
            results.append(rec)
        return results

    def correct_memory(
        self,
        memory_id: str,
        *,
        content: str | None = None,
        key_name: str | None = None,
        derived_summary: str | None = None,
        scope_nodes: Sequence[str] | None = None,
        allowed_bots: Sequence[str] | None = None,
        expires_at_ms: int | None = None,
        clear_expiry: bool = False,
        reconfirm: bool = True,
        now_ms: int | None = None,
    ) -> LongTermMemoryRecord:
        """允许用户随时纠正长期记忆正文、派生摘要、授权范围或到期时间。"""
        ts = _now_ms() if now_ms is None else int(now_ms)
        with self._storage.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM long_term_memories WHERE memory_id = ?",
                (memory_id,),
            ).fetchone()
            if row is None:
                raise CoreError(
                    CoreErrorCode.INVALID_ARGUMENT,
                    f"长期记忆不存在: {memory_id}",
                    http_status=404,
                )
            cur = self._row_to_record(row)
            next_content = (
                sanitize_core_text(content, max_chars=600, strip_whitespace=True)
                if content is not None
                else cur.content
            )
            if not next_content:
                raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "纠正后的记忆内容不能为空")

            next_key = (
                sanitize_core_text(key_name, max_chars=64, strip_whitespace=True)
                if key_name is not None
                else cur.key_name
            )
            if derived_summary is not None:
                next_summary = _build_derived_summary(next_key, next_content, derived_summary)
            elif content is not None or key_name is not None:
                next_summary = _build_derived_summary(next_key, next_content, None)
            else:
                next_summary = cur.derived_summary

            next_nodes = (
                _normalize_str_tuple(scope_nodes) if scope_nodes is not None else cur.scope_nodes
            )
            next_bots = (
                _normalize_str_tuple(allowed_bots) if allowed_bots is not None else cur.allowed_bots
            )
            if clear_expiry:
                next_expiry = None
            elif expires_at_ms is not None:
                if int(expires_at_ms) <= ts:
                    raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "新有效期必须晚于当前时间")
                next_expiry = int(expires_at_ms)
            else:
                next_expiry = cur.expires_at_ms

            confirmed_flag = 1 if (reconfirm or cur.confirmed_by_user) else 0
            conn.execute(
                """
                UPDATE long_term_memories
                SET key_name = ?,
                    content = ?,
                    derived_summary = ?,
                    scope_nodes_json = ?,
                    allowed_bots_json = ?,
                    confirmed_by_user = ?,
                    expires_at_ms = ?,
                    updated_at_ms = ?
                WHERE memory_id = ?
                """,
                (
                    next_key,
                    next_content,
                    next_summary,
                    json.dumps(list(next_nodes), ensure_ascii=False),
                    json.dumps(list(next_bots), ensure_ascii=False),
                    confirmed_flag,
                    next_expiry,
                    ts,
                    memory_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM long_term_memories WHERE memory_id = ?",
                (memory_id,),
            ).fetchone()
            assert updated is not None
            return self._row_to_record(updated)

    def export_memories_dict(
        self,
        *,
        owner_id: str = DEFAULT_OWNER_ID,
        companion_id: str | None = None,
        include_unconfirmed: bool = False,
        include_expired: bool = False,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """构造结构化长期记忆导出字典，明确标注不含短期原始对话与任务事实。"""
        ts = _now_ms() if now_ms is None else int(now_ms)
        records = self.list_memories(
            owner_id=owner_id,
            companion_id=companion_id,
            confirmed_only=not include_unconfirmed,
            include_expired=include_expired,
            now_ms=ts,
        )
        return {
            "schema_version": 1,
            "exported_at_ms": ts,
            "owner_id": owner_id,
            "companion_id": companion_id or "all",
            "boundaries": dict(MEMORY_LAYER_BOUNDARIES),
            "count": len(records),
            "memories": [rec.to_dict() for rec in records],
        }

    def export_memories(
        self,
        *,
        owner_id: str = DEFAULT_OWNER_ID,
        companion_id: str | None = None,
        include_unconfirmed: bool = False,
        include_expired: bool = False,
        now_ms: int | None = None,
    ) -> str:
        """将长期记忆导出为格式化 JSON 字符串供用户备份或核查。"""
        payload = self.export_memories_dict(
            owner_id=owner_id,
            companion_id=companion_id,
            include_unconfirmed=include_unconfirmed,
            include_expired=include_expired,
            now_ms=now_ms,
        )
        return json.dumps(payload, ensure_ascii=False, indent=2)

    def delete_memory(
        self,
        memory_id: str,
        *,
        audit_retention_days: int = 30,
        now_ms: int | None = None,
    ) -> MemoryDeletionReceipt:
        """彻底物理删除长期记忆并清理派生摘要，同时自动暂停所有依赖该记忆的生效规则。"""
        ts = _now_ms() if now_ms is None else int(now_ms)
        retention = max(1, int(audit_retention_days))

        with self._storage.transaction() as conn:
            row = conn.execute(
                "SELECT memory_id, category, owner_id FROM long_term_memories WHERE memory_id = ?",
                (memory_id,),
            ).fetchone()
            if row is None:
                return MemoryDeletionReceipt(
                    memory_id=memory_id,
                    deleted=False,
                    cleared_derived_summary=False,
                    paused_rule_ids=(),
                    audit_notice={
                        "event": "long_term_memory_delete_noop",
                        "memory_id": memory_id,
                        "checked_at_ms": ts,
                        "message": "未找到对应长期记忆，无需删除。",
                    },
                )

            category = str(row["category"])
            # 1. 物理删除记忆本体及其派生摘要，重启绝不恢复
            conn.execute(
                "DELETE FROM long_term_memories WHERE memory_id = ?",
                (memory_id,),
            )

            # 2. 在同一事务内自动暂停 automation_rules 中所有依赖该记忆的生效规则
            rule_rows = conn.execute(
                """
                SELECT rule_id, dependent_memory_ids_json
                FROM automation_rules
                WHERE status = 'active'
                ORDER BY rule_id ASC
                """
            ).fetchall()
            paused_rule_ids: list[str] = []
            for r in rule_rows:
                raw_deps = json.loads(str(r["dependent_memory_ids_json"] or "[]"))
                if isinstance(raw_deps, list) and memory_id in raw_deps:
                    rid = str(r["rule_id"])
                    conn.execute(
                        """
                        UPDATE automation_rules
                        SET status = 'paused', updated_at_ms = ?
                        WHERE rule_id = ?
                        """,
                        (ts, rid),
                    )
                    paused_rule_ids.append(rid)

        # 3. 构造最小审计提示（绝不回写被删除的偏好原文或派生摘要）
        audit_notice = {
            "event": "long_term_memory_deleted",
            "memory_id": memory_id,
            "category": category,
            "deleted_at_ms": ts,
            "paused_rule_ids": paused_rule_ids,
            "retention_days": retention,
            "external_delivery_note": (
                "本地长期记忆与派生摘要已物理清除，重启不会恢复；"
                "如此前曾获准向外部云端智能体发送过摘要，外部服务侧副本需单独说明或清理。"
            ),
        }
        return MemoryDeletionReceipt(
            memory_id=memory_id,
            deleted=True,
            cleared_derived_summary=True,
            paused_rule_ids=tuple(paused_rule_ids),
            audit_notice=audit_notice,
        )

    def build_authorized_handoff_summary(
        self,
        bot_id: str,
        node_id: str,
        *,
        companion_id: str = DEFAULT_COMPANION_ID,
        owner_id: str = DEFAULT_OWNER_ID,
        categories: Sequence[str] | None = None,
        max_items: int = 12,
        now_ms: int | None = None,
    ) -> AuthorizedHandoffSummary:
        """换智能体时仅生成目标智能体与设备均获准、已确认且未过期的最小必要摘要。

        严禁读取或转发任何历史原始对话（session_messages）。
        """
        clean_bot = sanitize_core_text(bot_id, max_chars=128, strip_whitespace=True)
        clean_node = sanitize_core_text(node_id, max_chars=128, strip_whitespace=True)
        if not clean_bot:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "bot_id 不能为空")
        if not clean_node:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "node_id 不能为空")

        ts = _now_ms() if now_ms is None else int(now_ms)
        allowed_cats: set[str] | None = None
        if categories is not None:
            allowed_cats = {_validate_category(c) for c in categories}

        all_rows = self.list_memories(
            owner_id=owner_id,
            companion_id=companion_id,
            confirmed_only=False,
            include_expired=True,
            now_ms=ts,
        )

        # 若伙伴设备授权显式禁止交接（can_handoff=False），直接拦截并零泄漏返回
        if self._identity is not None:
            grant = self._identity.get_device_grant(clean_node, companion_id=companion_id)
            if grant is not None and not grant.can_handoff:
                return AuthorizedHandoffSummary(
                    bot_id=clean_bot,
                    node_id=clean_node,
                    companion_id=companion_id,
                    owner_id=owner_id,
                    generated_at_ms=ts,
                    items=(),
                    summary_text="",
                    omitted_count=len(all_rows),
                    blocked_by_device_grant=True,
                    includes_raw_dialogue=False,
                )

        selected: list[dict[str, Any]] = []
        omitted = 0
        limit = max(1, int(max_items))

        for rec in all_rows:
            if allowed_cats is not None and rec.category not in allowed_cats:
                omitted += 1
                continue
            if not rec.is_effective(ts):
                omitted += 1
                continue
            if not (rec.allows_node(clean_node) and rec.allows_bot(clean_bot)):
                omitted += 1
                continue
            if len(selected) >= limit:
                omitted += 1
                continue
            minimal_summary = rec.derived_summary or _build_derived_summary(
                rec.key_name, rec.content
            )
            selected.append(
                {
                    "memory_id": rec.memory_id,
                    "category": rec.category,
                    "key_name": rec.key_name,
                    "summary": minimal_summary,
                    "source": rec.source,
                    "expires_at_ms": rec.expires_at_ms,
                }
            )

        if selected:
            lines = [
                f"[{item['category']}] {item['summary']}"
                for item in selected
            ]
            summary_text = "；".join(lines)
        else:
            summary_text = ""

        return AuthorizedHandoffSummary(
            bot_id=clean_bot,
            node_id=clean_node,
            companion_id=companion_id,
            owner_id=owner_id,
            generated_at_ms=ts,
            items=tuple(selected),
            summary_text=summary_text,
            omitted_count=omitted,
            blocked_by_device_grant=False,
            includes_raw_dialogue=False,
        )


__all__ = [
    "ALLOWED_MEMORY_CATEGORIES",
    "AuthorizedHandoffSummary",
    "LongTermMemoryManager",
    "LongTermMemoryRecord",
    "MEMORY_LAYER_BOUNDARIES",
    "MemoryDeletionReceipt",
    "MemoryLayer",
]
