"""BotBod 第三阶段持久任务引擎、事务出箱、三事实分存、专注计时与跨端交接核心模块。

围绕统一 SQLite WAL 事务底座（BEGIN IMMEDIATE）提供以下硬保证：
1. 任务状态、审计事件流水与事务出箱命令在同一原子事务中落库，崩溃不丢事件、不产生孤儿命令；
2. 任务事实（外部来源结果）、通知事实（设备播报回执）与用户确认（明确点击“知道了”）严格分存；
3. 乐观锁版本校验、代次/命令/设备/智能体/单调回执序号五重防线，杜绝错单、重复执行与旧回执覆写；
4. 断线自动将已发未终结命令收敛为结果未知，严禁自动重试或换端，重连后先核对设备最终记录再收口；
5. 支持跨端交接、专注计时委托（提醒折叠、审批穿透、重启恢复）与远程构建委托次日跨智能体追问。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import re
import sqlite3
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from botbod_hub.core.errors import (
    CoreError,
    CoreErrorCode,
    sanitize_core_text,
    sanitize_core_value,
)
from botbod_hub.core.identity import (
    DEFAULT_COMPANION_ID,
    DEFAULT_OWNER_ID,
    CompanionIdentityManager,
)
from botbod_hub.storage.sqlite import UnifiedStorage

DEFAULT_BUILD_READ_FIELDS: tuple[str, ...] = (
    "status",
    "error_reason",
    "finished_at",
    "raw_ref",
)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _gen_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _json_dumps(data: Any) -> str:
    return json.dumps(sanitize_core_value(data), ensure_ascii=False, separators=(",", ":"))


def _json_loads_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _json_loads_list(raw: str | None) -> list[Any]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except (TypeError, ValueError):
        return []


def _local_hour_from_ms(ts_ms: int) -> int:
    return dt.datetime.fromtimestamp(ts_ms / 1000.0).hour


class JobStatus(StrEnum):
    """持久任务全生命周期状态枚举。"""

    PENDING_CONFIRM = "pending_confirm"
    ACCEPTED = "accepted"
    DISPATCHED = "dispatched"
    DEVICE_RECEIVED = "device_received"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    UNKNOWN_OUTCOME = "unknown_outcome"


class OutboxStatus(StrEnum):
    """事务出箱命令交付状态枚举。"""

    PENDING = "pending"
    DISPATCHED = "dispatched"
    DEVICE_RECEIVED = "device_received"
    RUNNING = "running"
    CANCELLING = "cancelling"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNKNOWN_OUTCOME = "unknown_outcome"


class ReceiptKind(StrEnum):
    """设备回执事件类型。"""

    RECEIVED = "received"
    STARTED = "started"
    PROGRESS = "progress"
    COMPLETED = "completed"
    FAILED = "failed"
    STOPPED = "stopped"


class FocusSessionStatus(StrEnum):
    """专注计时会话状态。"""

    ACTIVE = "active"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


TERMINAL_JOB_STATUSES: frozenset[JobStatus] = frozenset(
    {
        JobStatus.COMPLETED,
        JobStatus.FAILED,
        JobStatus.CANCELLED,
        JobStatus.EXPIRED,
    }
)

IN_FLIGHT_JOB_STATUSES: frozenset[JobStatus] = frozenset(
    {
        JobStatus.DISPATCHED,
        JobStatus.DEVICE_RECEIVED,
        JobStatus.RUNNING,
        JobStatus.CANCELLING,
    }
)

IN_FLIGHT_OUTBOX_STATUSES: frozenset[OutboxStatus] = frozenset(
    {
        OutboxStatus.DISPATCHED,
        OutboxStatus.DEVICE_RECEIVED,
        OutboxStatus.RUNNING,
        OutboxStatus.CANCELLING,
    }
)

RECONCILABLE_FINAL_STATUSES: frozenset[str] = frozenset(
    {
        JobStatus.COMPLETED.value,
        JobStatus.CANCELLED.value,
        JobStatus.FAILED.value,
    }
)


@dataclass(frozen=True, slots=True)
class TaskFact:
    """外部任务来源事实（与设备通知事实、用户确认完全隔离）。"""

    status: str = "pending"
    summary: str = ""
    error_reason: str | None = None
    source: str = ""
    source_event_id: str = ""
    project: str = ""
    build_number: str = ""
    raw_ref: str = ""
    finished_at_ms: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> TaskFact:
        raw = data or {}
        finished = raw.get("finished_at_ms")
        reason = raw.get("error_reason")
        extra_val = raw.get("extra")
        return cls(
            status=str(raw.get("status") or "pending"),
            summary=str(raw.get("summary") or ""),
            error_reason=str(reason) if reason not in (None, "") else None,
            source=str(raw.get("source") or ""),
            source_event_id=str(raw.get("source_event_id") or ""),
            project=str(raw.get("project") or ""),
            build_number=str(raw.get("build_number") or ""),
            raw_ref=str(raw.get("raw_ref") or ""),
            finished_at_ms=int(finished) if finished is not None else None,
            extra=dict(extra_val) if isinstance(extra_val, dict) else {},
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "summary": self.summary,
            "error_reason": self.error_reason,
            "source": self.source,
            "source_event_id": self.source_event_id,
            "project": self.project,
            "build_number": self.build_number,
            "raw_ref": self.raw_ref,
            "finished_at_ms": self.finished_at_ms,
            "extra": dict(self.extra),
        }


@dataclass(frozen=True, slots=True)
class NotifyFact:
    """设备侧通知/播报呈现事实（仅反映终端执行情况，不代表来源事实或用户已阅）。"""

    delivery_state: str = "not_scheduled"
    summary: str = "尚未安排设备提醒"
    node_id: str = ""
    command_id: str = ""
    generation: int = 1
    silent_only: bool = False
    wake_screen: bool = True
    played_samples: int | None = None
    stopped_by_user: bool = False
    card_retained: bool = False
    confirmed_at_ms: int | None = None
    evidence: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> NotifyFact:
        raw = data or {}
        played = raw.get("played_samples")
        confirmed = raw.get("confirmed_at_ms")
        evidence_val = raw.get("evidence")
        return cls(
            delivery_state=str(raw.get("delivery_state") or "not_scheduled"),
            summary=str(raw.get("summary") or "尚未安排设备提醒"),
            node_id=str(raw.get("node_id") or ""),
            command_id=str(raw.get("command_id") or ""),
            generation=int(raw.get("generation") or 1),
            silent_only=bool(raw.get("silent_only", False)),
            wake_screen=bool(raw.get("wake_screen", True)),
            played_samples=int(played) if played is not None else None,
            stopped_by_user=bool(raw.get("stopped_by_user", False)),
            card_retained=bool(raw.get("card_retained", False)),
            confirmed_at_ms=int(confirmed) if confirmed is not None else None,
            evidence=dict(evidence_val) if isinstance(evidence_val, dict) else {},
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "delivery_state": self.delivery_state,
            "summary": self.summary,
            "node_id": self.node_id,
            "command_id": self.command_id,
            "generation": self.generation,
            "silent_only": self.silent_only,
            "wake_screen": self.wake_screen,
            "played_samples": self.played_samples,
            "stopped_by_user": self.stopped_by_user,
            "card_retained": self.card_retained,
            "confirmed_at_ms": self.confirmed_at_ms,
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True, slots=True)
class UserAck:
    """用户显式确认事实（仅当用户明确点击“知道了”等确认动作时才置为已确认）。"""

    acknowledged: bool = False
    ack_text: str = ""
    ack_node_id: str = ""
    ack_by: str = ""
    ack_at_ms: int | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> UserAck:
        raw = data or {}
        ack_at = raw.get("ack_at_ms")
        return cls(
            acknowledged=bool(raw.get("acknowledged", False)),
            ack_text=str(raw.get("ack_text") or ""),
            ack_node_id=str(raw.get("ack_node_id") or ""),
            ack_by=str(raw.get("ack_by") or ""),
            ack_at_ms=int(ack_at) if ack_at is not None else None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "acknowledged": self.acknowledged,
            "ack_text": self.ack_text,
            "ack_node_id": self.ack_node_id,
            "ack_by": self.ack_by,
            "ack_at_ms": self.ack_at_ms,
        }


@dataclass(frozen=True, slots=True)
class HandoffState:
    """跨端交接状态快照。"""

    previous_node_id: str = ""
    pending_target_node_id: str = ""
    stop_confirmed: bool = False
    stopped_by_user: bool = False
    resume_from_samples: int | None = None
    handoff_count: int = 0
    last_handoff_at_ms: int | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> HandoffState:
        raw = data or {}
        resume = raw.get("resume_from_samples")
        last_at = raw.get("last_handoff_at_ms")
        return cls(
            previous_node_id=str(raw.get("previous_node_id") or ""),
            pending_target_node_id=str(raw.get("pending_target_node_id") or ""),
            stop_confirmed=bool(raw.get("stop_confirmed", False)),
            stopped_by_user=bool(raw.get("stopped_by_user", False)),
            resume_from_samples=int(resume) if resume is not None else None,
            handoff_count=int(raw.get("handoff_count") or 0),
            last_handoff_at_ms=int(last_at) if last_at is not None else None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "previous_node_id": self.previous_node_id,
            "pending_target_node_id": self.pending_target_node_id,
            "stop_confirmed": self.stop_confirmed,
            "stopped_by_user": self.stopped_by_user,
            "resume_from_samples": self.resume_from_samples,
            "handoff_count": self.handoff_count,
            "last_handoff_at_ms": self.last_handoff_at_ms,
        }


@dataclass(frozen=True, slots=True)
class JobRecord:
    """持久化任务完整视图。"""

    job_id: str
    owner_id: str
    companion_id: str
    kind: str
    source: str
    source_event_id: str
    purpose: str
    scope: dict[str, Any]
    target_node_id: str
    bot_id: str
    generation: int
    version: int
    status: JobStatus
    approval_id: str
    deadline_ms: int | None
    task_fact: TaskFact
    notify_fact: NotifyFact
    user_ack: UserAck
    handoff_state: HandoffState
    created_at_ms: int
    updated_at_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "owner_id": self.owner_id,
            "companion_id": self.companion_id,
            "kind": self.kind,
            "source": self.source,
            "source_event_id": self.source_event_id,
            "purpose": self.purpose,
            "scope": dict(self.scope),
            "target_node_id": self.target_node_id,
            "bot_id": self.bot_id,
            "generation": self.generation,
            "version": self.version,
            "status": str(self.status),
            "approval_id": self.approval_id,
            "deadline_ms": self.deadline_ms,
            "task_fact": self.task_fact.to_dict(),
            "notify_fact": self.notify_fact.to_dict(),
            "user_ack": self.user_ack.to_dict(),
            "handoff_state": self.handoff_state.to_dict(),
            "created_at_ms": self.created_at_ms,
            "updated_at_ms": self.updated_at_ms,
        }


@dataclass(frozen=True, slots=True)
class OutboxCommand:
    """事务出箱命令记录。"""

    command_id: str
    job_id: str
    node_id: str
    bot_id: str
    generation: int
    action: str
    payload: dict[str, Any]
    status: OutboxStatus
    attempts: int
    last_receipt_seq: int
    evidence: dict[str, Any]
    created_at_ms: int
    updated_at_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "command_id": self.command_id,
            "job_id": self.job_id,
            "node_id": self.node_id,
            "bot_id": self.bot_id,
            "generation": self.generation,
            "action": self.action,
            "payload": dict(self.payload),
            "status": str(self.status),
            "attempts": self.attempts,
            "last_receipt_seq": self.last_receipt_seq,
            "evidence": dict(self.evidence),
            "created_at_ms": self.created_at_ms,
            "updated_at_ms": self.updated_at_ms,
        }


@dataclass(frozen=True, slots=True)
class JobEvent:
    """任务状态变更与审计事件记录。"""

    event_id: int
    job_id: str
    event_type: str
    generation: int
    command_id: str
    node_id: str
    payload: dict[str, Any]
    created_at_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.event_id,
            "job_id": self.job_id,
            "event_type": self.event_type,
            "generation": self.generation,
            "command_id": self.command_id,
            "node_id": self.node_id,
            "payload": dict(self.payload),
            "created_at_ms": self.created_at_ms,
        }


@dataclass(frozen=True, slots=True)
class FocusSession:
    """专注计时会话记录。"""

    session_id: str
    job_id: str
    owner_id: str
    node_id: str
    duration_sec: int
    started_at_ms: int
    ends_at_ms: int
    status: FocusSessionStatus
    buffered_notices: list[dict[str, Any]]
    updated_at_ms: int
    purpose: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "job_id": self.job_id,
            "owner_id": self.owner_id,
            "node_id": self.node_id,
            "purpose": self.purpose,
            "duration_sec": self.duration_sec,
            "started_at_ms": self.started_at_ms,
            "ends_at_ms": self.ends_at_ms,
            "status": str(self.status),
            "buffered_notices": [dict(item) for item in self.buffered_notices],
            "updated_at_ms": self.updated_at_ms,
        }


@dataclass(frozen=True, slots=True)
class TransitionResult:
    """状态机流转或命令操作的统一返回结果。"""

    accepted: bool
    reason: str
    job: JobRecord | None = None
    command: OutboxCommand | None = None
    deduplicated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "reason": self.reason,
            "deduplicated": self.deduplicated,
            "job": self.job.to_dict() if self.job is not None else None,
            "command": self.command.to_dict() if self.command is not None else None,
        }


@dataclass(frozen=True, slots=True)
class ReconcileOutcome:
    """设备重连后单条未知结果任务的核对结论。"""

    job_id: str
    command_id: str
    resolved: bool
    previous_status: JobStatus
    current_status: JobStatus
    reason: str
    job: JobRecord

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "command_id": self.command_id,
            "resolved": self.resolved,
            "previous_status": str(self.previous_status),
            "current_status": str(self.current_status),
            "reason": self.reason,
            "job": self.job.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class FocusRoutingDecision:
    """专注期间消息路由决策结果。"""

    action: str
    node_id: str
    session_id: str | None
    buffered_count: int
    passthrough: bool
    approval_id: str = ""
    deadline_ms: int | None = None
    notice: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "node_id": self.node_id,
            "session_id": self.session_id,
            "buffered_count": self.buffered_count,
            "passthrough": self.passthrough,
            "approval_id": self.approval_id,
            "deadline_ms": self.deadline_ms,
            "notice": dict(self.notice),
        }


@dataclass(frozen=True, slots=True)
class FocusCompletionResult:
    """专注会话结束或取消后的汇总交付结果。"""

    session: FocusSession
    job: JobRecord
    command: OutboxCommand | None
    summary_items: list[dict[str, Any]]
    summary_text: str
    already_finished: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "session": self.session.to_dict(),
            "job": self.job.to_dict(),
            "command": self.command.to_dict() if self.command is not None else None,
            "summary_items": [dict(item) for item in self.summary_items],
            "summary_text": self.summary_text,
            "already_finished": self.already_finished,
        }


@dataclass(frozen=True, slots=True)
class BuildIngestResult:
    """外部构建事件接入处理结果。"""

    job: JobRecord
    command: OutboxCommand | None
    deduplicated: bool
    silent_only: bool
    wake_screen: bool
    buffered_by_focus: bool = False
    reason: str = "ingested"

    def to_dict(self) -> dict[str, Any]:
        return {
            "job": self.job.to_dict(),
            "command": self.command.to_dict() if self.command is not None else None,
            "deduplicated": self.deduplicated,
            "silent_only": self.silent_only,
            "wake_screen": self.wake_screen,
            "buffered_by_focus": self.buffered_by_focus,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class FollowupReport:
    """跨回合或次日切换智能体追问的结构化回报。"""

    allowed: bool
    reason: str
    job_id: str
    kind: str
    status: str
    project: str
    build_number: str
    finished_at_ms: int | None
    task_fact: TaskFact
    notify_fact: NotifyFact
    user_ack: UserAck
    evidence_sources: list[dict[str, Any]]
    requester_bot_id: str
    requester_node_id: str
    summary_text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "job_id": self.job_id,
            "kind": self.kind,
            "status": self.status,
            "project": self.project,
            "build_number": self.build_number,
            "finished_at_ms": self.finished_at_ms,
            "task_fact": self.task_fact.to_dict(),
            "notify_fact": self.notify_fact.to_dict(),
            "user_ack": self.user_ack.to_dict(),
            "evidence_sources": [dict(item) for item in self.evidence_sources],
            "requester_bot_id": self.requester_bot_id,
            "requester_node_id": self.requester_node_id,
            "summary_text": self.summary_text,
        }


@dataclass(frozen=True, slots=True)
class RecoveryReport:
    """中枢重启后的恢复清单。"""

    recovered_jobs: list[JobRecord]
    expired_on_recovery: list[JobRecord]
    pending_outbox_commands: list[OutboxCommand]
    active_focus_sessions: list[FocusSession]
    due_focus_sessions: list[FocusSession]
    skipped_terminal_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "recovered_jobs": [j.to_dict() for j in self.recovered_jobs],
            "expired_on_recovery": [j.to_dict() for j in self.expired_on_recovery],
            "pending_outbox_commands": [c.to_dict() for c in self.pending_outbox_commands],
            "active_focus_sessions": [s.to_dict() for s in self.active_focus_sessions],
            "due_focus_sessions": [s.to_dict() for s in self.due_focus_sessions],
            "skipped_terminal_count": self.skipped_terminal_count,
        }


def verify_webhook_signature(
    raw_payload: bytes | str,
    signature: str | None,
    secret: str,
) -> bool:
    """校验构建 Webhook 的 HMAC-SHA256 签名，兼容 sha256=<hex> 与纯十六进制摘要。"""
    if not secret or not signature:
        return False
    body_bytes = raw_payload.encode("utf-8") if isinstance(raw_payload, str) else bytes(raw_payload)
    provided = str(signature).strip()
    if provided.lower().startswith("sha256="):
        provided = provided.split("=", 1)[1].strip()
    expected = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.lower(), provided.lower())


def _extract_concise_error_reason(raw_reason: str | None) -> str | None:
    """从外部构建错误文本中提炼最小可读原因，剔除冗余多行堆栈并执行脱敏。"""
    if raw_reason is None:
        return None
    cleaned = sanitize_core_text(raw_reason, max_chars=240, strip_whitespace=True)
    if not cleaned:
        return None
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    if not lines:
        return None
    candidate = lines[0]
    for line in lines:
        lower = line.lower()
        if any(
            kw in lower
            for kw in ("timeout", "timed out", "failed", "error", "assert", "超时", "失败", "错误")
        ):
            candidate = line
            break
    return sanitize_core_text(candidate, max_chars=96, strip_whitespace=True) or None


def _normalize_build_outcome(raw_outcome: str) -> str:
    val = str(raw_outcome or "").strip().lower()
    if val in {"success", "succeeded", "passed", "pass", "ok", "green"}:
        return "passed"
    if val in {"failure", "failed", "fail", "error", "timeout", "timed_out", "red"}:
        return "failed"
    if val in {"cancelled", "canceled", "aborted"}:
        return "cancelled"
    raise CoreError(CoreErrorCode.INVALID_ARGUMENT, f"不支持的构建结果状态: {raw_outcome}")


class JobManager:
    """BotBod 生产级持久任务引擎与事务出箱协调器。"""

    def __init__(
        self,
        storage: UnifiedStorage,
        identity_manager: CompanionIdentityManager | None = None,
        *,
        webhook_secret: str | None = None,
    ) -> None:
        self._storage = storage
        self._identity = identity_manager
        self._webhook_secret = webhook_secret

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> JobRecord:
        return JobRecord(
            job_id=str(row["job_id"]),
            owner_id=str(row["owner_id"]),
            companion_id=str(row["companion_id"]),
            kind=str(row["kind"]),
            source=str(row["source"]),
            source_event_id=str(row["source_event_id"]),
            purpose=str(row["purpose"]),
            scope=_json_loads_dict(row["scope_json"]),
            target_node_id=str(row["target_node_id"]),
            bot_id=str(row["bot_id"]),
            generation=int(row["generation"]),
            version=int(row["version"]),
            status=JobStatus(str(row["status"])),
            approval_id=str(row["approval_id"]),
            deadline_ms=int(row["deadline_ms"]) if row["deadline_ms"] is not None else None,
            task_fact=TaskFact.from_dict(_json_loads_dict(row["task_fact_json"])),
            notify_fact=NotifyFact.from_dict(_json_loads_dict(row["notify_fact_json"])),
            user_ack=UserAck.from_dict(_json_loads_dict(row["user_ack_json"])),
            handoff_state=HandoffState.from_dict(_json_loads_dict(row["handoff_state_json"])),
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
        )

    @staticmethod
    def _row_to_command(row: sqlite3.Row) -> OutboxCommand:
        return OutboxCommand(
            command_id=str(row["command_id"]),
            job_id=str(row["job_id"]),
            node_id=str(row["node_id"]),
            bot_id=str(row["bot_id"]),
            generation=int(row["generation"]),
            action=str(row["action"]),
            payload=_json_loads_dict(row["payload_json"]),
            status=OutboxStatus(str(row["status"])),
            attempts=int(row["attempts"]),
            last_receipt_seq=int(row["last_receipt_seq"]),
            evidence=_json_loads_dict(row["evidence_json"]),
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
        )

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> JobEvent:
        return JobEvent(
            event_id=int(row["id"]),
            job_id=str(row["job_id"]),
            event_type=str(row["event_type"]),
            generation=int(row["generation"]),
            command_id=str(row["command_id"]),
            node_id=str(row["node_id"]),
            payload=_json_loads_dict(row["payload_json"]),
            created_at_ms=int(row["created_at_ms"]),
        )

    @staticmethod
    def _row_to_focus(row: sqlite3.Row) -> FocusSession:
        raw_notices = _json_loads_list(row["buffered_notices_json"])
        notices = [dict(x) for x in raw_notices if isinstance(x, dict)]
        cols = set(row.keys())
        purpose = str(row["purpose"] or "") if "purpose" in cols else ""
        return FocusSession(
            session_id=str(row["session_id"]),
            job_id=str(row["job_id"]),
            owner_id=str(row["owner_id"]),
            node_id=str(row["node_id"]),
            duration_sec=int(row["duration_sec"]),
            started_at_ms=int(row["started_at_ms"]),
            ends_at_ms=int(row["ends_at_ms"]),
            status=FocusSessionStatus(str(row["status"])),
            buffered_notices=notices,
            updated_at_ms=int(row["updated_at_ms"]),
            purpose=purpose,
        )

    @staticmethod
    def _append_event_tx(
        conn: sqlite3.Connection,
        *,
        job_id: str,
        event_type: str,
        generation: int,
        command_id: str = "",
        node_id: str = "",
        payload: dict[str, Any] | None = None,
        now_ms: int,
    ) -> None:
        conn.execute(
            """
            INSERT INTO job_events (
                job_id, event_type, generation, command_id, node_id, payload_json, created_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                event_type,
                int(generation),
                command_id,
                node_id,
                _json_dumps(payload or {}),
                int(now_ms),
            ),
        )

    def _fetch_job_tx(self, conn: sqlite3.Connection, job_id: str) -> JobRecord | None:
        row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return self._row_to_job(row) if row is not None else None

    def _fetch_latest_command_tx(
        self,
        conn: sqlite3.Connection,
        job_id: str,
        *,
        generation: int | None = None,
    ) -> OutboxCommand | None:
        if generation is not None:
            row = conn.execute(
                """
                SELECT * FROM outbox_commands
                WHERE job_id = ? AND generation = ?
                ORDER BY created_at_ms DESC, rowid DESC
                LIMIT 1
                """,
                (job_id, int(generation)),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT * FROM outbox_commands
                WHERE job_id = ?
                ORDER BY created_at_ms DESC, rowid DESC
                LIMIT 1
                """,
                (job_id,),
            ).fetchone()
        return self._row_to_command(row) if row is not None else None

    def _fetch_command_by_id_tx(
        self, conn: sqlite3.Connection, command_id: str
    ) -> OutboxCommand | None:
        row = conn.execute(
            "SELECT * FROM outbox_commands WHERE command_id = ?",
            (command_id,),
        ).fetchone()
        return self._row_to_command(row) if row is not None else None

    @staticmethod
    def _update_job_cas_tx(
        conn: sqlite3.Connection,
        *,
        job_id: str,
        expected_version: int,
        updates: dict[str, Any],
        now_ms: int,
    ) -> bool:
        """基于乐观锁 version 的原子更新，版本不匹配时严格拒绝写入。"""
        columns: list[str] = []
        values: list[Any] = []
        for col, val in updates.items():
            columns.append(f"{col} = ?")
            values.append(val)
        columns.append("version = version + 1")
        columns.append("updated_at_ms = ?")
        values.append(int(now_ms))
        values.extend([job_id, int(expected_version)])
        sql = f"UPDATE jobs SET {', '.join(columns)} WHERE job_id = ? AND version = ?"
        cursor = conn.execute(sql, values)
        return cursor.rowcount == 1

    # ------------------------------------------------------------------
    # 基础读写与查询接口
    # ------------------------------------------------------------------

    def get_job(self, job_id: str) -> JobRecord | None:
        """按任务编号读取完整任务记录。"""
        with self._storage.read_conn() as conn:
            return self._fetch_job_tx(conn, job_id)

    def get_job_by_source_event(
        self,
        *,
        owner_id: str = DEFAULT_OWNER_ID,
        source: str,
        source_event_id: str,
    ) -> JobRecord | None:
        """按唯一幂等键 (owner_id, source, source_event_id) 查询任务。"""
        with self._storage.read_conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM jobs
                WHERE owner_id = ? AND source = ? AND source_event_id = ?
                """,
                (owner_id, source, source_event_id),
            ).fetchone()
            return self._row_to_job(row) if row is not None else None

    def get_command(self, command_id: str) -> OutboxCommand | None:
        """按命令编号读取出箱命令。"""
        with self._storage.read_conn() as conn:
            return self._fetch_command_by_id_tx(conn, command_id)

    def list_job_commands(self, job_id: str) -> list[OutboxCommand]:
        """按创建时间正序列出任务名下所有出箱命令。"""
        with self._storage.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM outbox_commands
                WHERE job_id = ?
                ORDER BY created_at_ms ASC, rowid ASC
                """,
                (job_id,),
            ).fetchall()
        return [self._row_to_command(r) for r in rows]

    def list_job_events(self, job_id: str) -> list[JobEvent]:
        """按自增主键正序列出任务的全部审计流水。"""
        with self._storage.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM job_events
                WHERE job_id = ?
                ORDER BY id ASC
                """,
                (job_id,),
            ).fetchall()
        return [self._row_to_event(r) for r in rows]

    def list_pending_outbox(self, *, node_id: str | None = None) -> list[OutboxCommand]:
        """列出尚未发出的出箱命令。"""
        with self._storage.read_conn() as conn:
            if node_id:
                rows = conn.execute(
                    """
                    SELECT * FROM outbox_commands
                    WHERE node_id = ? AND status = ?
                    ORDER BY created_at_ms ASC, rowid ASC
                    """,
                    (node_id, OutboxStatus.PENDING.value),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM outbox_commands
                    WHERE status = ?
                    ORDER BY created_at_ms ASC, rowid ASC
                    """,
                    (OutboxStatus.PENDING.value,),
                ).fetchall()
        return [self._row_to_command(r) for r in rows]

    def list_jobs(
        self,
        *,
        node_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[JobRecord]:
        """按最近更新时间倒序列出持久任务记录。"""
        cap = max(1, min(200, int(limit)))
        clauses: list[str] = []
        params: list[Any] = []
        if node_id:
            clauses.append("target_node_id = ?")
            params.append(node_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(cap)
        with self._storage.read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM jobs
                {where_sql}
                ORDER BY updated_at_ms DESC, rowid DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
        return [self._row_to_job(r) for r in rows]

    def list_focus_sessions(
        self,
        *,
        node_id: str | None = None,
        status: str | None = None,
        limit: int = 20,
    ) -> list[FocusSession]:
        """按最近更新时间倒序列出专注会话记录。"""
        cap = max(1, min(100, int(limit)))
        clauses: list[str] = []
        params: list[Any] = []
        if node_id:
            clauses.append("f.node_id = ?")
            params.append(node_id)
        if status:
            clauses.append("f.status = ?")
            params.append(status)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(cap)
        with self._storage.read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT f.*, COALESCE(j.purpose, '') AS purpose
                FROM focus_sessions f
                LEFT JOIN jobs j ON f.job_id = j.job_id
                {where_sql}
                ORDER BY f.updated_at_ms DESC, f.rowid DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
        return [self._row_to_focus(r) for r in rows]

    # ------------------------------------------------------------------
    # 核心任务创建、审批确认、下发、取消与回执状态机
    # ------------------------------------------------------------------

    def create_job(
        self,
        *,
        kind: str,
        source: str,
        source_event_id: str,
        purpose: str,
        target_node_id: str,
        owner_id: str = DEFAULT_OWNER_ID,
        companion_id: str = DEFAULT_COMPANION_ID,
        bot_id: str = "",
        scope: dict[str, Any] | None = None,
        require_confirm: bool = True,
        approval_id: str | None = None,
        deadline_ms: int | None = None,
        action: str = "notify",
        command_payload: dict[str, Any] | None = None,
        dispatch_immediately: bool = False,
        task_fact: TaskFact | dict[str, Any] | None = None,
        notify_fact: NotifyFact | dict[str, Any] | None = None,
        job_id: str | None = None,
        now_ms: int | None = None,
    ) -> TransitionResult:
        """原子创建持久化任务，严格按 (owner_id, source, source_event_id) 幂等去重。

        - 若 require_confirm=True：初始进入 pending_confirm，生成 approval_id，不产生出箱命令；
        - 若 require_confirm=False：在同一事务中落库任务并写入出箱命令（accepted/dispatched）。
        """
        norm_owner = sanitize_core_text(owner_id or DEFAULT_OWNER_ID, max_chars=64)
        norm_companion = sanitize_core_text(companion_id or DEFAULT_COMPANION_ID, max_chars=64)
        norm_kind = sanitize_core_text(kind, max_chars=64, strip_whitespace=True)
        norm_source = sanitize_core_text(source, max_chars=64, strip_whitespace=True)
        norm_event_id = sanitize_core_text(source_event_id, max_chars=128, strip_whitespace=True)
        norm_purpose = sanitize_core_text(purpose, max_chars=256, strip_whitespace=True)
        norm_node = sanitize_core_text(target_node_id, max_chars=128, strip_whitespace=True)
        norm_bot = sanitize_core_text(bot_id, max_chars=128, strip_whitespace=True)
        if not norm_kind or not norm_source or not norm_event_id or not norm_purpose:
            raise CoreError(
                CoreErrorCode.INVALID_ARGUMENT,
                "kind、source、source_event_id 与 purpose 均不能为空",
            )
        if not norm_node:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "target_node_id 不能为空")

        now = _now_ms() if now_ms is None else int(now_ms)
        tf = (
            task_fact
            if isinstance(task_fact, TaskFact)
            else TaskFact.from_dict(
                task_fact
                if isinstance(task_fact, dict)
                else {
                    "status": "pending",
                    "summary": norm_purpose,
                    "source": norm_source,
                    "source_event_id": norm_event_id,
                }
            )
        )
        scope_dict = dict(scope or {})
        scope_dict.setdefault("action", sanitize_core_text(action, max_chars=64) or "notify")
        if command_payload is not None:
            scope_dict["command_payload"] = dict(command_payload)

        with self._storage.transaction() as conn:
            existing_row = conn.execute(
                """
                SELECT * FROM jobs
                WHERE owner_id = ? AND source = ? AND source_event_id = ?
                """,
                (norm_owner, norm_source, norm_event_id),
            ).fetchone()
            if existing_row is not None:
                existing_job = self._row_to_job(existing_row)
                existing_cmd = self._fetch_latest_command_tx(conn, existing_job.job_id)
                return TransitionResult(
                    accepted=True,
                    reason="deduplicated",
                    job=existing_job,
                    command=existing_cmd,
                    deduplicated=True,
                )

            jid = sanitize_core_text(job_id, max_chars=64) if job_id else _gen_id("job")
            generation = 1
            if require_confirm:
                status = JobStatus.PENDING_CONFIRM
                aid = (
                    sanitize_core_text(approval_id, max_chars=64)
                    if approval_id
                    else _gen_id("apr")
                )
                nf = (
                    notify_fact
                    if isinstance(notify_fact, NotifyFact)
                    else NotifyFact.from_dict(
                        notify_fact
                        if isinstance(notify_fact, dict)
                        else {
                            "delivery_state": "awaiting_confirm",
                            "summary": "等待用户确认后下发",
                            "node_id": norm_node,
                            "generation": generation,
                        }
                    )
                )
                created_cmd_id = ""
            else:
                aid = ""
                status = JobStatus.DISPATCHED if dispatch_immediately else JobStatus.ACCEPTED
                created_cmd_id = _gen_id("cmd")
                cmd_payload = dict(command_payload or {})
                silent_only = bool(cmd_payload.get("silent_only", False))
                wake_screen = bool(cmd_payload.get("wake_screen", not silent_only))
                nf = (
                    notify_fact
                    if isinstance(notify_fact, NotifyFact)
                    else NotifyFact.from_dict(
                        notify_fact
                        if isinstance(notify_fact, dict)
                        else {
                            "delivery_state": (
                                "dispatched" if dispatch_immediately else "pending"
                            ),
                            "summary": (
                                "命令已下发，等待设备确认"
                                if dispatch_immediately
                                else "中枢已受理，待下发设备"
                            ),
                            "node_id": norm_node,
                            "command_id": created_cmd_id,
                            "generation": generation,
                            "silent_only": silent_only,
                            "wake_screen": wake_screen,
                        }
                    )
                )

            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, owner_id, companion_id, kind, source, source_event_id,
                    purpose, scope_json, target_node_id, bot_id, generation, version,
                    status, approval_id, deadline_ms, task_fact_json, notify_fact_json,
                    user_ack_json, handoff_state_json, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    jid,
                    norm_owner,
                    norm_companion,
                    norm_kind,
                    norm_source,
                    norm_event_id,
                    norm_purpose,
                    _json_dumps(scope_dict),
                    norm_node,
                    norm_bot,
                    generation,
                    1,
                    status.value,
                    aid,
                    int(deadline_ms) if deadline_ms is not None else None,
                    _json_dumps(tf.to_dict()),
                    _json_dumps(nf.to_dict()),
                    _json_dumps(UserAck().to_dict()),
                    _json_dumps(HandoffState().to_dict()),
                    now,
                    now,
                ),
            )

            created_cmd: OutboxCommand | None = None
            if not require_confirm:
                out_status = (
                    OutboxStatus.DISPATCHED if dispatch_immediately else OutboxStatus.PENDING
                )
                attempts = 1 if dispatch_immediately else 0
                conn.execute(
                    """
                    INSERT INTO outbox_commands (
                        command_id, job_id, node_id, bot_id, generation, action,
                        payload_json, status, attempts, last_receipt_seq,
                        evidence_json, created_at_ms, updated_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        created_cmd_id,
                        jid,
                        norm_node,
                        norm_bot,
                        generation,
                        str(scope_dict["action"]),
                        _json_dumps(command_payload or {}),
                        out_status.value,
                        attempts,
                        0,
                        _json_dumps({}),
                        now,
                        now,
                    ),
                )
                created_cmd = self._fetch_command_by_id_tx(conn, created_cmd_id)

            self._append_event_tx(
                conn,
                job_id=jid,
                event_type="job_created",
                generation=generation,
                command_id=created_cmd_id,
                node_id=norm_node,
                payload={
                    "kind": norm_kind,
                    "source": norm_source,
                    "source_event_id": norm_event_id,
                    "status": status.value,
                    "require_confirm": require_confirm,
                },
                now_ms=now,
            )
            created_job = self._fetch_job_tx(conn, jid)
            assert created_job is not None
            return TransitionResult(
                accepted=True,
                reason="created",
                job=created_job,
                command=created_cmd,
                deduplicated=False,
            )

    def confirm_job(
        self,
        job_id: str,
        *,
        approval_id: str,
        node_id: str,
        generation: int,
        bot_id: str | None = None,
        expected_version: int | None = None,
        action: str | None = None,
        command_payload: dict[str, Any] | None = None,
        dispatch_immediately: bool = True,
        now_ms: int | None = None,
    ) -> TransitionResult:
        """用户确认审批卡后原子推进任务并写入事务出箱命令。

        严格核对 approval_id、node_id、generation、bot_id、乐观锁版本以及截止时间。
        """
        now = _now_ms() if now_ms is None else int(now_ms)
        with self._storage.transaction() as conn:
            job = self._fetch_job_tx(conn, job_id)
            if job is None:
                return TransitionResult(accepted=False, reason="job_not_found")
            if expected_version is not None and job.version != int(expected_version):
                return TransitionResult(accepted=False, reason="version_conflict", job=job)
            if job.status in TERMINAL_JOB_STATUSES or job.status == JobStatus.UNKNOWN_OUTCOME:
                return TransitionResult(accepted=False, reason="terminal_or_unknown", job=job)
            if job.status != JobStatus.PENDING_CONFIRM:
                return TransitionResult(accepted=False, reason="not_pending_confirm", job=job)
            if job.target_node_id != node_id:
                return TransitionResult(accepted=False, reason="node_mismatch", job=job)
            if job.generation != int(generation):
                return TransitionResult(accepted=False, reason="generation_mismatch", job=job)
            if job.approval_id != approval_id:
                return TransitionResult(accepted=False, reason="approval_mismatch", job=job)
            if job.bot_id and bot_id is not None and job.bot_id != bot_id:
                return TransitionResult(accepted=False, reason="bot_mismatch", job=job)

            if job.deadline_ms is not None and now >= job.deadline_ms:
                ok = self._update_job_cas_tx(
                    conn,
                    job_id=job.job_id,
                    expected_version=job.version,
                    updates={"status": JobStatus.EXPIRED.value},
                    now_ms=now,
                )
                if not ok:
                    return TransitionResult(accepted=False, reason="version_conflict", job=job)
                self._append_event_tx(
                    conn,
                    job_id=job.job_id,
                    event_type="approval_expired",
                    generation=job.generation,
                    node_id=job.target_node_id,
                    payload={"approval_id": job.approval_id, "deadline_ms": job.deadline_ms},
                    now_ms=now,
                )
                expired_job = self._fetch_job_tx(conn, job.job_id)
                return TransitionResult(
                    accepted=False, reason="approval_expired", job=expired_job
                )

            existing_gen_cmd = self._fetch_latest_command_tx(
                conn, job.job_id, generation=job.generation
            )
            if existing_gen_cmd is not None:
                return TransitionResult(
                    accepted=False,
                    reason="command_already_issued",
                    job=job,
                    command=existing_gen_cmd,
                )

            cmd_id = _gen_id("cmd")
            resolved_action = (
                sanitize_core_text(action, max_chars=64)
                if action
                else str(job.scope.get("action") or "notify")
            )
            payload_data = dict(job.scope.get("command_payload") or {})
            if command_payload:
                payload_data.update(command_payload)
            if job.handoff_state.resume_from_samples is not None:
                payload_data.setdefault(
                    "resume_from_samples", job.handoff_state.resume_from_samples
                )
            silent_only = bool(payload_data.get("silent_only", False))
            wake_screen = bool(payload_data.get("wake_screen", not silent_only))

            next_job_status = (
                JobStatus.DISPATCHED if dispatch_immediately else JobStatus.ACCEPTED
            )
            next_out_status = (
                OutboxStatus.DISPATCHED if dispatch_immediately else OutboxStatus.PENDING
            )
            attempts = 1 if dispatch_immediately else 0
            next_nf = NotifyFact(
                delivery_state="dispatched" if dispatch_immediately else "pending",
                summary=(
                    "已确认并下发至目标设备，等待设备接收"
                    if dispatch_immediately
                    else "已确认并写入事务出箱，等待网关下发"
                ),
                node_id=job.target_node_id,
                command_id=cmd_id,
                generation=job.generation,
                silent_only=silent_only,
                wake_screen=wake_screen,
                played_samples=job.handoff_state.resume_from_samples,
                stopped_by_user=False,
                card_retained=False,
                confirmed_at_ms=None,
                evidence={"approval_id": approval_id},
            )

            ok = self._update_job_cas_tx(
                conn,
                job_id=job.job_id,
                expected_version=job.version,
                updates={
                    "status": next_job_status.value,
                    "notify_fact_json": _json_dumps(next_nf.to_dict()),
                },
                now_ms=now,
            )
            if not ok:
                return TransitionResult(accepted=False, reason="version_conflict", job=job)

            conn.execute(
                """
                INSERT INTO outbox_commands (
                    command_id, job_id, node_id, bot_id, generation, action,
                    payload_json, status, attempts, last_receipt_seq,
                    evidence_json, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cmd_id,
                    job.job_id,
                    job.target_node_id,
                    job.bot_id,
                    job.generation,
                    resolved_action,
                    _json_dumps(payload_data),
                    next_out_status.value,
                    attempts,
                    0,
                    _json_dumps({"approval_id": approval_id}),
                    now,
                    now,
                ),
            )
            self._append_event_tx(
                conn,
                job_id=job.job_id,
                event_type="job_confirmed_and_outboxed",
                generation=job.generation,
                command_id=cmd_id,
                node_id=job.target_node_id,
                payload={
                    "approval_id": approval_id,
                    "next_status": next_job_status.value,
                    "action": resolved_action,
                },
                now_ms=now,
            )
            updated_job = self._fetch_job_tx(conn, job.job_id)
            created_cmd = self._fetch_command_by_id_tx(conn, cmd_id)
            return TransitionResult(
                accepted=True,
                reason="confirmed",
                job=updated_job,
                command=created_cmd,
            )

    def mark_command_dispatched(
        self,
        command_id: str,
        *,
        expected_version: int | None = None,
        evidence: Mapping[str, Any] | None = None,
        now_ms: int | None = None,
    ) -> TransitionResult:
        """将事务出箱中处于 pending 的命令标记为 dispatched（网关真实发出）。"""
        now = _now_ms() if now_ms is None else int(now_ms)
        with self._storage.transaction() as conn:
            cmd = self._fetch_command_by_id_tx(conn, command_id)
            if cmd is None:
                return TransitionResult(accepted=False, reason="command_not_found")
            job = self._fetch_job_tx(conn, cmd.job_id)
            if job is None:
                return TransitionResult(accepted=False, reason="job_not_found")
            if expected_version is not None and job.version != int(expected_version):
                return TransitionResult(accepted=False, reason="version_conflict", job=job)
            if job.generation != cmd.generation:
                return TransitionResult(
                    accepted=False, reason="generation_mismatch", job=job, command=cmd
                )
            allow_focus_dispatch = job.kind == "focus_timer" and job.status in {
                JobStatus.RUNNING,
                JobStatus.COMPLETED,
                JobStatus.CANCELLED,
            }
            if cmd.status != OutboxStatus.PENDING or (
                job.status != JobStatus.ACCEPTED and not allow_focus_dispatch
            ):
                # 若终端在语音异步合成前已先回报 ui.state，不回退状态，仅补挂绑定证据
                if evidence and cmd.status in {
                    OutboxStatus.DISPATCHED,
                    OutboxStatus.DEVICE_RECEIVED,
                    OutboxStatus.RUNNING,
                }:
                    merged_cmd_ev = dict(cmd.evidence)
                    merged_nf_ev = dict(job.notify_fact.evidence)
                    changed = False
                    for ek, ev in evidence.items():
                        if ev is not None and str(ev).strip() != "":
                            key = str(ek)
                            if merged_cmd_ev.get(key) != ev:
                                merged_cmd_ev[key] = ev
                                changed = True
                            if merged_nf_ev.get(key) != ev:
                                merged_nf_ev[key] = ev
                                changed = True
                    if changed:
                        next_nf = NotifyFact(
                            delivery_state=job.notify_fact.delivery_state,
                            summary=job.notify_fact.summary,
                            node_id=job.notify_fact.node_id or cmd.node_id,
                            command_id=job.notify_fact.command_id or cmd.command_id,
                            generation=job.notify_fact.generation,
                            silent_only=job.notify_fact.silent_only,
                            wake_screen=job.notify_fact.wake_screen,
                            played_samples=job.notify_fact.played_samples,
                            stopped_by_user=job.notify_fact.stopped_by_user,
                            card_retained=job.notify_fact.card_retained,
                            confirmed_at_ms=job.notify_fact.confirmed_at_ms,
                            evidence=merged_nf_ev,
                        )
                        self._update_job_cas_tx(
                            conn,
                            job_id=job.job_id,
                            expected_version=job.version,
                            updates={"notify_fact_json": _json_dumps(next_nf.to_dict())},
                            now_ms=now,
                        )
                        conn.execute(
                            """
                            UPDATE outbox_commands
                            SET evidence_json = ?, updated_at_ms = ?
                            WHERE command_id = ?
                            """,
                            (_json_dumps(merged_cmd_ev), now, cmd.command_id),
                        )
                    updated_job = self._fetch_job_tx(conn, job.job_id)
                    updated_cmd = self._fetch_command_by_id_tx(conn, cmd.command_id)
                    return TransitionResult(
                        accepted=True,
                        reason="evidence_merged",
                        job=updated_job,
                        command=updated_cmd,
                    )
                return TransitionResult(
                    accepted=False, reason="not_pending_dispatch", job=job, command=cmd
                )

            merged_cmd_evidence = dict(cmd.evidence)
            merged_nf_evidence = dict(job.notify_fact.evidence)
            if evidence:
                for ek, ev in evidence.items():
                    if ev is not None and str(ev).strip() != "":
                        merged_cmd_evidence[str(ek)] = ev
                        merged_nf_evidence[str(ek)] = ev

            next_nf = NotifyFact(
                delivery_state="dispatched",
                summary="命令已真实下发至在线终端，等待设备回执",
                node_id=cmd.node_id,
                command_id=cmd.command_id,
                generation=cmd.generation,
                silent_only=job.notify_fact.silent_only,
                wake_screen=job.notify_fact.wake_screen,
                played_samples=job.notify_fact.played_samples,
                stopped_by_user=False,
                card_retained=job.notify_fact.card_retained,
                confirmed_at_ms=None,
                evidence=merged_nf_evidence,
            )
            next_job_status = (
                job.status.value if allow_focus_dispatch else JobStatus.DISPATCHED.value
            )
            ok = self._update_job_cas_tx(
                conn,
                job_id=job.job_id,
                expected_version=job.version,
                updates={
                    "status": next_job_status,
                    "notify_fact_json": _json_dumps(next_nf.to_dict()),
                },
                now_ms=now,
            )
            if not ok:
                return TransitionResult(accepted=False, reason="version_conflict", job=job)
            conn.execute(
                """
                UPDATE outbox_commands
                SET status = ?, attempts = attempts + 1, evidence_json = ?, updated_at_ms = ?
                WHERE command_id = ?
                """,
                (
                    OutboxStatus.DISPATCHED.value,
                    _json_dumps(merged_cmd_evidence),
                    now,
                    cmd.command_id,
                ),
            )
            self._append_event_tx(
                conn,
                job_id=job.job_id,
                event_type="command_dispatched",
                generation=cmd.generation,
                command_id=cmd.command_id,
                node_id=cmd.node_id,
                payload={"attempts": cmd.attempts + 1},
                now_ms=now,
            )
            return TransitionResult(
                accepted=True,
                reason="dispatched",
                job=self._fetch_job_tx(conn, job.job_id),
                command=self._fetch_command_by_id_tx(conn, cmd.command_id),
            )

    def mark_command_deferred(
        self,
        command_id: str,
        *,
        reason: str = "device_offline",
        now_ms: int | None = None,
    ) -> TransitionResult:
        """真实记录出箱命令因设备离线或无接收端尚未发出，维持 pending 严禁伪造 dispatched。"""
        now = _now_ms() if now_ms is None else int(now_ms)
        clean_reason = sanitize_core_text(reason, max_chars=128) or "device_offline"
        with self._storage.transaction() as conn:
            cmd = self._fetch_command_by_id_tx(conn, command_id)
            if cmd is None:
                return TransitionResult(accepted=False, reason="command_not_found")
            job = self._fetch_job_tx(conn, cmd.job_id)
            if job is None:
                return TransitionResult(accepted=False, reason="job_not_found")
            if cmd.status != OutboxStatus.PENDING:
                return TransitionResult(
                    accepted=False, reason="not_pending_command", job=job, command=cmd
                )
            next_nf = NotifyFact(
                delivery_state="pending_offline",
                summary=f"目标设备当前离线或无活跃接收端，命令暂未发出（{clean_reason}）",
                node_id=cmd.node_id,
                command_id=cmd.command_id,
                generation=cmd.generation,
                silent_only=job.notify_fact.silent_only,
                wake_screen=job.notify_fact.wake_screen,
                played_samples=job.notify_fact.played_samples,
                stopped_by_user=job.notify_fact.stopped_by_user,
                card_retained=job.notify_fact.card_retained,
                confirmed_at_ms=None,
                evidence={**job.notify_fact.evidence, "deferred_reason": clean_reason},
            )
            self._update_job_cas_tx(
                conn,
                job_id=job.job_id,
                expected_version=job.version,
                updates={"notify_fact_json": _json_dumps(next_nf.to_dict())},
                now_ms=now,
            )
            self._append_event_tx(
                conn,
                job_id=job.job_id,
                event_type="command_deferred_not_sent",
                generation=cmd.generation,
                command_id=cmd.command_id,
                node_id=cmd.node_id,
                payload={"reason": clean_reason},
                now_ms=now,
            )
            return TransitionResult(
                accepted=True,
                reason="deferred_not_sent",
                job=self._fetch_job_tx(conn, job.job_id),
                command=self._fetch_command_by_id_tx(conn, cmd.command_id),
            )

    def cancel_job(
        self,
        job_id: str,
        *,
        node_id: str | None = None,
        generation: int | None = None,
        approval_id: str | None = None,
        bot_id: str | None = None,
        expected_version: int | None = None,
        reason: str = "cancelled_by_user",
        now_ms: int | None = None,
    ) -> TransitionResult:
        """取消任务：未发出直接进入 cancelled，已发出进入 cancelling 直至收到原端停止确认。"""
        now = _now_ms() if now_ms is None else int(now_ms)
        clean_reason = sanitize_core_text(reason, max_chars=128) or "cancelled_by_user"
        with self._storage.transaction() as conn:
            job = self._fetch_job_tx(conn, job_id)
            if job is None:
                return TransitionResult(accepted=False, reason="job_not_found")
            if expected_version is not None and job.version != int(expected_version):
                return TransitionResult(accepted=False, reason="version_conflict", job=job)
            if job.status in TERMINAL_JOB_STATUSES or job.status == JobStatus.UNKNOWN_OUTCOME:
                return TransitionResult(accepted=False, reason="terminal_or_unknown", job=job)
            if job.status == JobStatus.CANCELLING:
                return TransitionResult(accepted=False, reason="already_cancelling", job=job)
            if node_id is not None and job.target_node_id != node_id:
                return TransitionResult(accepted=False, reason="node_mismatch", job=job)
            if generation is not None and job.generation != int(generation):
                return TransitionResult(accepted=False, reason="generation_mismatch", job=job)
            if approval_id is not None and job.approval_id and job.approval_id != approval_id:
                return TransitionResult(accepted=False, reason="approval_mismatch", job=job)
            if bot_id is not None and job.bot_id and job.bot_id != bot_id:
                return TransitionResult(accepted=False, reason="bot_mismatch", job=job)

            if (
                job.status == JobStatus.PENDING_CONFIRM
                and job.deadline_ms is not None
                and now >= job.deadline_ms
            ):
                ok = self._update_job_cas_tx(
                    conn,
                    job_id=job.job_id,
                    expected_version=job.version,
                    updates={"status": JobStatus.EXPIRED.value},
                    now_ms=now,
                )
                if not ok:
                    return TransitionResult(accepted=False, reason="version_conflict", job=job)
                self._append_event_tx(
                    conn,
                    job_id=job.job_id,
                    event_type="approval_expired",
                    generation=job.generation,
                    node_id=job.target_node_id,
                    payload={"deadline_ms": job.deadline_ms},
                    now_ms=now,
                )
                return TransitionResult(
                    accepted=False,
                    reason="approval_expired",
                    job=self._fetch_job_tx(conn, job.job_id),
                )

            active_cmd = self._fetch_latest_command_tx(conn, job.job_id, generation=job.generation)
            not_sent_yet = job.status in {JobStatus.PENDING_CONFIRM, JobStatus.ACCEPTED} and (
                active_cmd is None or active_cmd.status == OutboxStatus.PENDING
            )

            if not_sent_yet:
                next_nf = NotifyFact(
                    delivery_state="cancelled",
                    summary="未发出前已撤销提醒",
                    node_id=job.target_node_id,
                    command_id=active_cmd.command_id if active_cmd else "",
                    generation=job.generation,
                    silent_only=job.notify_fact.silent_only,
                    wake_screen=job.notify_fact.wake_screen,
                    played_samples=job.notify_fact.played_samples,
                    stopped_by_user=False,
                    card_retained=False,
                    confirmed_at_ms=now,
                    evidence={"cancel_reason": clean_reason},
                )
                ok = self._update_job_cas_tx(
                    conn,
                    job_id=job.job_id,
                    expected_version=job.version,
                    updates={
                        "status": JobStatus.CANCELLED.value,
                        "notify_fact_json": _json_dumps(next_nf.to_dict()),
                    },
                    now_ms=now,
                )
                if not ok:
                    return TransitionResult(accepted=False, reason="version_conflict", job=job)
                if active_cmd is not None:
                    conn.execute(
                        """
                        UPDATE outbox_commands
                        SET status = ?, updated_at_ms = ?
                        WHERE command_id = ?
                        """,
                        (OutboxStatus.CANCELLED.value, now, active_cmd.command_id),
                    )
                self._append_event_tx(
                    conn,
                    job_id=job.job_id,
                    event_type="job_cancelled_before_dispatch",
                    generation=job.generation,
                    command_id=active_cmd.command_id if active_cmd else "",
                    node_id=job.target_node_id,
                    payload={"reason": clean_reason},
                    now_ms=now,
                )
                return TransitionResult(
                    accepted=True,
                    reason="cancelled",
                    job=self._fetch_job_tx(conn, job.job_id),
                    command=(
                        self._fetch_command_by_id_tx(conn, active_cmd.command_id)
                        if active_cmd
                        else None
                    ),
                )

            # 命令已下发给设备，必须进入 cancelling 等待原端停止确认
            ok = self._update_job_cas_tx(
                conn,
                job_id=job.job_id,
                expected_version=job.version,
                updates={"status": JobStatus.CANCELLING.value},
                now_ms=now,
            )
            if not ok:
                return TransitionResult(accepted=False, reason="version_conflict", job=job)
            if active_cmd is not None:
                conn.execute(
                    """
                    UPDATE outbox_commands
                    SET status = ?, updated_at_ms = ?
                    WHERE command_id = ?
                    """,
                    (OutboxStatus.CANCELLING.value, now, active_cmd.command_id),
                )
            self._append_event_tx(
                conn,
                job_id=job.job_id,
                event_type="job_cancelling_requested",
                generation=job.generation,
                command_id=active_cmd.command_id if active_cmd else "",
                node_id=job.target_node_id,
                payload={"reason": clean_reason},
                now_ms=now,
            )
            return TransitionResult(
                accepted=True,
                reason="cancelling",
                job=self._fetch_job_tx(conn, job.job_id),
                command=(
                    self._fetch_command_by_id_tx(conn, active_cmd.command_id)
                    if active_cmd
                    else None
                ),
            )

    def apply_receipt(
        self,
        *,
        job_id: str,
        command_id: str,
        node_id: str,
        generation: int,
        receipt_seq: int,
        kind: ReceiptKind | str,
        bot_id: str | None = None,
        expected_version: int | None = None,
        played_samples: int | None = None,
        stopped_by_user: bool = False,
        card_retained: bool = False,
        local_interrupt: bool = False,
        evidence: dict[str, Any] | None = None,
        detail: str = "",
        now_ms: int | None = None,
    ) -> TransitionResult:
        """处理设备端回执，执行设备/命令/代次/智能体/单调序号/乐观锁全链路强校验。

        严格约束：
        - 仅更新设备通知事实（notify_fact）与任务/命令执行阶段；
        - 绝不篡改外部来源任务事实（task_fact），绝不替用户写入 user_ack；
        - 终态及 unknown_outcome 拒收一切常规回执。
        """
        try:
            receipt_kind = ReceiptKind(str(kind))
        except ValueError as exc:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, f"未知回执类型: {kind}") from exc

        seq = int(receipt_seq)
        if seq <= 0:
            return TransitionResult(accepted=False, reason="invalid_receipt_seq")

        now = _now_ms() if now_ms is None else int(now_ms)
        clean_detail = sanitize_core_text(detail, max_chars=256)
        merged_evidence = dict(evidence or {})
        if clean_detail:
            merged_evidence["detail"] = clean_detail

        with self._storage.transaction() as conn:
            job = self._fetch_job_tx(conn, job_id)
            if job is None:
                return TransitionResult(accepted=False, reason="job_not_found")
            if expected_version is not None and job.version != int(expected_version):
                return TransitionResult(accepted=False, reason="version_conflict", job=job)
            if job.status in TERMINAL_JOB_STATUSES or job.status == JobStatus.UNKNOWN_OUTCOME:
                return TransitionResult(accepted=False, reason="terminal_or_unknown", job=job)

            cmd = self._fetch_command_by_id_tx(conn, command_id)
            if cmd is None or cmd.job_id != job.job_id:
                return TransitionResult(accepted=False, reason="command_mismatch", job=job)
            if cmd.node_id != node_id or job.target_node_id != node_id:
                return TransitionResult(
                    accepted=False, reason="node_mismatch", job=job, command=cmd
                )
            if cmd.generation != int(generation) or job.generation != int(generation):
                return TransitionResult(
                    accepted=False, reason="generation_mismatch", job=job, command=cmd
                )
            if bot_id is not None and cmd.bot_id and cmd.bot_id != bot_id:
                return TransitionResult(
                    accepted=False, reason="bot_mismatch", job=job, command=cmd
                )
            if seq <= cmd.last_receipt_seq:
                return TransitionResult(
                    accepted=False, reason="stale_or_duplicate_seq", job=job, command=cmd
                )

            next_job_status: JobStatus
            next_out_status: OutboxStatus
            next_delivery_state: str
            next_summary: str
            confirmed_at: int | None = None
            next_handoff = job.handoff_state

            if receipt_kind == ReceiptKind.RECEIVED:
                if job.status != JobStatus.DISPATCHED:
                    return TransitionResult(
                        accepted=False, reason="invalid_state_for_received", job=job, command=cmd
                    )
                next_job_status = JobStatus.DEVICE_RECEIVED
                next_out_status = OutboxStatus.DEVICE_RECEIVED
                next_delivery_state = "device_received"
                next_summary = "设备已收到指令"
            elif receipt_kind == ReceiptKind.STARTED:
                if job.status != JobStatus.DEVICE_RECEIVED:
                    return TransitionResult(
                        accepted=False, reason="invalid_state_for_started", job=job, command=cmd
                    )
                next_job_status = JobStatus.RUNNING
                next_out_status = OutboxStatus.RUNNING
                next_delivery_state = "running"
                next_summary = "设备正在执行播报或呈现"
            elif receipt_kind == ReceiptKind.PROGRESS:
                if job.status != JobStatus.RUNNING:
                    return TransitionResult(
                        accepted=False, reason="invalid_state_for_progress", job=job, command=cmd
                    )
                next_job_status = JobStatus.RUNNING
                next_out_status = OutboxStatus.RUNNING
                next_delivery_state = "running"
                next_summary = "设备播报进行中"
            elif receipt_kind == ReceiptKind.COMPLETED:
                if job.status != JobStatus.RUNNING:
                    return TransitionResult(
                        accepted=False, reason="invalid_state_for_completed", job=job, command=cmd
                    )
                next_job_status = JobStatus.COMPLETED
                next_out_status = OutboxStatus.COMPLETED
                confirmed_at = now
                if job.notify_fact.silent_only:
                    next_delivery_state = "silent_pending_read"
                    next_summary = "仅留静默待阅（未发声、未唤醒屏幕）"
                else:
                    next_delivery_state = "spoken_completed"
                    next_summary = clean_detail or "设备已确认播报或呈现完成"
            elif receipt_kind == ReceiptKind.FAILED:
                if job.status not in {
                    JobStatus.DISPATCHED,
                    JobStatus.DEVICE_RECEIVED,
                    JobStatus.RUNNING,
                }:
                    return TransitionResult(
                        accepted=False, reason="invalid_state_for_failed", job=job, command=cmd
                    )
                next_job_status = JobStatus.FAILED
                next_out_status = OutboxStatus.FAILED
                confirmed_at = now
                next_delivery_state = "failed"
                next_summary = clean_detail or "设备执行提醒失败"
            elif receipt_kind == ReceiptKind.STOPPED:
                can_stop = job.status == JobStatus.CANCELLING or (
                    local_interrupt and job.status == JobStatus.RUNNING
                )
                if not can_stop:
                    return TransitionResult(
                        accepted=False, reason="invalid_state_for_stopped", job=job, command=cmd
                    )
                next_job_status = JobStatus.CANCELLED
                next_out_status = OutboxStatus.CANCELLED
                confirmed_at = now
                next_delivery_state = "stopped_by_user" if stopped_by_user else "cancelled"
                if stopped_by_user and card_retained:
                    next_summary = "播报中途被用户按停，摘要卡已保留"
                elif stopped_by_user:
                    next_summary = "播报中途被用户按停"
                else:
                    next_summary = "设备已确认停止本次提醒"
                if stopped_by_user:
                    next_handoff = HandoffState(
                        previous_node_id=job.handoff_state.previous_node_id,
                        pending_target_node_id=job.handoff_state.pending_target_node_id,
                        stop_confirmed=True,
                        stopped_by_user=True,
                        resume_from_samples=(
                            int(played_samples)
                            if played_samples is not None
                            else job.notify_fact.played_samples
                        ),
                        handoff_count=job.handoff_state.handoff_count,
                        last_handoff_at_ms=job.handoff_state.last_handoff_at_ms,
                    )
            else:
                return TransitionResult(accepted=False, reason="unsupported_receipt", job=job)

            resolved_samples = (
                int(played_samples)
                if played_samples is not None
                else job.notify_fact.played_samples
            )
            combined_evidence = dict(cmd.evidence)
            combined_evidence.update(merged_evidence)
            combined_evidence["receipt_seq"] = seq
            combined_evidence["receipt_kind"] = receipt_kind.value
            if resolved_samples is not None:
                combined_evidence["played_samples"] = resolved_samples

            next_nf = NotifyFact(
                delivery_state=next_delivery_state,
                summary=next_summary,
                node_id=cmd.node_id,
                command_id=cmd.command_id,
                generation=cmd.generation,
                silent_only=job.notify_fact.silent_only,
                wake_screen=job.notify_fact.wake_screen,
                played_samples=resolved_samples,
                stopped_by_user=bool(stopped_by_user or job.notify_fact.stopped_by_user),
                card_retained=bool(card_retained or job.notify_fact.card_retained),
                confirmed_at_ms=confirmed_at,
                evidence=combined_evidence,
            )

            ok = self._update_job_cas_tx(
                conn,
                job_id=job.job_id,
                expected_version=job.version,
                updates={
                    "status": next_job_status.value,
                    "notify_fact_json": _json_dumps(next_nf.to_dict()),
                    "handoff_state_json": _json_dumps(next_handoff.to_dict()),
                },
                now_ms=now,
            )
            if not ok:
                return TransitionResult(accepted=False, reason="version_conflict", job=job)

            conn.execute(
                """
                UPDATE outbox_commands
                SET status = ?, last_receipt_seq = ?, evidence_json = ?, updated_at_ms = ?
                WHERE command_id = ?
                """,
                (
                    next_out_status.value,
                    seq,
                    _json_dumps(combined_evidence),
                    now,
                    cmd.command_id,
                ),
            )
            self._append_event_tx(
                conn,
                job_id=job.job_id,
                event_type=f"receipt_{receipt_kind.value}",
                generation=cmd.generation,
                command_id=cmd.command_id,
                node_id=cmd.node_id,
                payload={
                    "receipt_seq": seq,
                    "played_samples": resolved_samples,
                    "stopped_by_user": stopped_by_user,
                    "card_retained": card_retained,
                    "next_status": next_job_status.value,
                },
                now_ms=now,
            )
            return TransitionResult(
                accepted=True,
                reason=f"receipt_{receipt_kind.value}",
                job=self._fetch_job_tx(conn, job.job_id),
                command=self._fetch_command_by_id_tx(conn, cmd.command_id),
            )

    # ------------------------------------------------------------------
    # 三事实独立写入接口
    # ------------------------------------------------------------------

    def update_task_fact(
        self,
        job_id: str,
        task_fact: TaskFact | dict[str, Any],
        *,
        expected_version: int | None = None,
        now_ms: int | None = None,
    ) -> TransitionResult:
        """独立更新外部来源任务事实，绝不影响通知事实与用户确认记录。"""
        now = _now_ms() if now_ms is None else int(now_ms)
        tf = task_fact if isinstance(task_fact, TaskFact) else TaskFact.from_dict(task_fact)
        with self._storage.transaction() as conn:
            job = self._fetch_job_tx(conn, job_id)
            if job is None:
                return TransitionResult(accepted=False, reason="job_not_found")
            if expected_version is not None and job.version != int(expected_version):
                return TransitionResult(accepted=False, reason="version_conflict", job=job)
            ok = self._update_job_cas_tx(
                conn,
                job_id=job.job_id,
                expected_version=job.version,
                updates={"task_fact_json": _json_dumps(tf.to_dict())},
                now_ms=now,
            )
            if not ok:
                return TransitionResult(accepted=False, reason="version_conflict", job=job)
            self._append_event_tx(
                conn,
                job_id=job.job_id,
                event_type="task_fact_updated",
                generation=job.generation,
                node_id=job.target_node_id,
                payload={"task_status": tf.status, "raw_ref": tf.raw_ref},
                now_ms=now,
            )
            return TransitionResult(
                accepted=True,
                reason="task_fact_updated",
                job=self._fetch_job_tx(conn, job.job_id),
            )

    def record_user_ack(
        self,
        job_id: str,
        *,
        ack_text: str = "知道了",
        ack_node_id: str = "",
        ack_by: str = "user",
        expected_version: int | None = None,
        now_ms: int | None = None,
    ) -> TransitionResult:
        """记录用户显式确认（如点击“知道了”）；仅更新 user_ack，绝不覆写任务或通知事实。"""
        now = _now_ms() if now_ms is None else int(now_ms)
        clean_ack = sanitize_core_text(ack_text, max_chars=128, strip_whitespace=True)
        if not clean_ack:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "用户确认内容不能为空")

        with self._storage.transaction() as conn:
            job = self._fetch_job_tx(conn, job_id)
            if job is None:
                return TransitionResult(accepted=False, reason="job_not_found")
            if expected_version is not None and job.version != int(expected_version):
                return TransitionResult(accepted=False, reason="version_conflict", job=job)
            next_ack = UserAck(
                acknowledged=True,
                ack_text=clean_ack,
                ack_node_id=sanitize_core_text(ack_node_id or job.target_node_id, max_chars=128),
                ack_by=sanitize_core_text(ack_by or "user", max_chars=64),
                ack_at_ms=now,
            )
            ok = self._update_job_cas_tx(
                conn,
                job_id=job.job_id,
                expected_version=job.version,
                updates={"user_ack_json": _json_dumps(next_ack.to_dict())},
                now_ms=now,
            )
            if not ok:
                return TransitionResult(accepted=False, reason="version_conflict", job=job)
            self._append_event_tx(
                conn,
                job_id=job.job_id,
                event_type="user_acknowledged",
                generation=job.generation,
                node_id=next_ack.ack_node_id,
                payload={"ack_text": clean_ack, "ack_by": next_ack.ack_by},
                now_ms=now,
            )
            return TransitionResult(
                accepted=True,
                reason="user_acknowledged",
                job=self._fetch_job_tx(conn, job.job_id),
            )

    # ------------------------------------------------------------------
    # 断线处理与重连核对
    # ------------------------------------------------------------------

    def mark_node_disconnected(
        self,
        node_id: str,
        *,
        reason: str = "node_disconnected",
        now_ms: int | None = None,
    ) -> list[JobRecord]:
        """设备断线时，将所有已下发且未终结的命令和任务原子置为 unknown_outcome。

        严禁自动重试或自动改派到其他设备；未下发（pending_confirm）和已终结任务保持不动；
        中枢侧持续运行的专注计时会话不受屏幕断线影响。
        """
        norm_node = sanitize_core_text(node_id, max_chars=128, strip_whitespace=True)
        if not norm_node:
            return []
        now = _now_ms() if now_ms is None else int(now_ms)
        clean_reason = sanitize_core_text(reason, max_chars=128) or "node_disconnected"
        affected: list[JobRecord] = []

        with self._storage.transaction() as conn:
            in_flight_placeholders = ",".join("?" for _ in IN_FLIGHT_OUTBOX_STATUSES)
            cmd_rows = conn.execute(
                f"""
                SELECT * FROM outbox_commands
                WHERE node_id = ? AND status IN ({in_flight_placeholders})
                ORDER BY created_at_ms ASC, rowid ASC
                """,
                [norm_node, *(s.value for s in IN_FLIGHT_OUTBOX_STATUSES)],
            ).fetchall()

            for cmd_row in cmd_rows:
                cmd = self._row_to_command(cmd_row)
                job = self._fetch_job_tx(conn, cmd.job_id)
                if job is None:
                    continue
                if job.generation != cmd.generation:
                    continue
                if job.kind == "focus_timer" and job.status == JobStatus.RUNNING:
                    # 专注计时在中枢持续推进，仅标记该次控制命令结果未知，不中断专注计时任务本身
                    conn.execute(
                        """
                        UPDATE outbox_commands
                        SET status = ?, updated_at_ms = ?
                        WHERE command_id = ?
                        """,
                        (OutboxStatus.UNKNOWN_OUTCOME.value, now, cmd.command_id),
                    )
                    self._append_event_tx(
                        conn,
                        job_id=job.job_id,
                        event_type="focus_device_disconnected_timer_kept",
                        generation=cmd.generation,
                        command_id=cmd.command_id,
                        node_id=norm_node,
                        payload={"reason": clean_reason},
                        now_ms=now,
                    )
                    continue

                if job.status not in IN_FLIGHT_JOB_STATUSES:
                    continue

                next_nf = NotifyFact(
                    delivery_state="unknown_outcome",
                    summary="播报结果未知（设备断线，播报是否完成尚未确认）",
                    node_id=cmd.node_id,
                    command_id=cmd.command_id,
                    generation=cmd.generation,
                    silent_only=job.notify_fact.silent_only,
                    wake_screen=job.notify_fact.wake_screen,
                    played_samples=job.notify_fact.played_samples,
                    stopped_by_user=job.notify_fact.stopped_by_user,
                    card_retained=job.notify_fact.card_retained,
                    confirmed_at_ms=None,
                    evidence={
                        **job.notify_fact.evidence,
                        "disconnect_reason": clean_reason,
                        "disconnected_at_ms": now,
                    },
                )
                ok = self._update_job_cas_tx(
                    conn,
                    job_id=job.job_id,
                    expected_version=job.version,
                    updates={
                        "status": JobStatus.UNKNOWN_OUTCOME.value,
                        "notify_fact_json": _json_dumps(next_nf.to_dict()),
                    },
                    now_ms=now,
                )
                if not ok:
                    continue
                conn.execute(
                    """
                    UPDATE outbox_commands
                    SET status = ?, updated_at_ms = ?
                    WHERE command_id = ?
                    """,
                    (OutboxStatus.UNKNOWN_OUTCOME.value, now, cmd.command_id),
                )
                self._append_event_tx(
                    conn,
                    job_id=job.job_id,
                    event_type="node_disconnected_unknown_outcome",
                    generation=cmd.generation,
                    command_id=cmd.command_id,
                    node_id=norm_node,
                    payload={"reason": clean_reason},
                    now_ms=now,
                )
                updated_job = self._fetch_job_tx(conn, job.job_id)
                if updated_job is not None:
                    affected.append(updated_job)

        return affected

    def reconcile_on_reconnect(
        self,
        node_id: str,
        device_final_records: list[dict[str, Any]] | dict[str, dict[str, Any]],
        *,
        now_ms: int | None = None,
    ) -> list[ReconcileOutcome]:
        """设备重连后先核对设备最终记录再决定终态；若设备重启丢记录则保持 unknown_outcome。"""
        norm_node = sanitize_core_text(node_id, max_chars=128, strip_whitespace=True)
        if not norm_node:
            return []
        now = _now_ms() if now_ms is None else int(now_ms)

        records_by_cmd: dict[str, dict[str, Any]] = {}
        if isinstance(device_final_records, dict):
            for cid, rec in device_final_records.items():
                if isinstance(rec, dict):
                    item = dict(rec)
                    item.setdefault("command_id", cid)
                    records_by_cmd[str(cid)] = item
        else:
            for rec in device_final_records:
                if isinstance(rec, dict) and rec.get("command_id"):
                    records_by_cmd[str(rec["command_id"])] = dict(rec)

        outcomes: list[ReconcileOutcome] = []
        with self._storage.transaction() as conn:
            cmd_rows = conn.execute(
                """
                SELECT * FROM outbox_commands
                WHERE node_id = ? AND status = ?
                ORDER BY created_at_ms ASC, rowid ASC
                """,
                (norm_node, OutboxStatus.UNKNOWN_OUTCOME.value),
            ).fetchall()

            for cmd_row in cmd_rows:
                cmd = self._row_to_command(cmd_row)
                job = self._fetch_job_tx(conn, cmd.job_id)
                if job is None or job.status != JobStatus.UNKNOWN_OUTCOME:
                    continue
                if job.generation != cmd.generation or job.target_node_id != norm_node:
                    continue

                rec = records_by_cmd.get(cmd.command_id)
                if rec is None:
                    self._append_event_tx(
                        conn,
                        job_id=job.job_id,
                        event_type="reconnect_reconcile_missing_record",
                        generation=cmd.generation,
                        command_id=cmd.command_id,
                        node_id=norm_node,
                        payload={"result": "kept_unknown_outcome"},
                        now_ms=now,
                    )
                    outcomes.append(
                        ReconcileOutcome(
                            job_id=job.job_id,
                            command_id=cmd.command_id,
                            resolved=False,
                            previous_status=JobStatus.UNKNOWN_OUTCOME,
                            current_status=JobStatus.UNKNOWN_OUTCOME,
                            reason="device_record_missing_kept_unknown",
                            job=job,
                        )
                    )
                    continue

                rec_node = rec.get("node_id")
                if rec_node is not None and str(rec_node) != norm_node:
                    outcomes.append(
                        ReconcileOutcome(
                            job_id=job.job_id,
                            command_id=cmd.command_id,
                            resolved=False,
                            previous_status=JobStatus.UNKNOWN_OUTCOME,
                            current_status=JobStatus.UNKNOWN_OUTCOME,
                            reason="device_record_node_mismatch",
                            job=job,
                        )
                    )
                    continue

                rec_gen = rec.get("generation")
                if rec_gen is not None and int(rec_gen) != cmd.generation:
                    outcomes.append(
                        ReconcileOutcome(
                            job_id=job.job_id,
                            command_id=cmd.command_id,
                            resolved=False,
                            previous_status=JobStatus.UNKNOWN_OUTCOME,
                            current_status=JobStatus.UNKNOWN_OUTCOME,
                            reason="device_record_generation_mismatch",
                            job=job,
                        )
                    )
                    continue

                raw_final = str(rec.get("final_status") or rec.get("status") or "").strip().lower()
                if raw_final not in RECONCILABLE_FINAL_STATUSES:
                    self._append_event_tx(
                        conn,
                        job_id=job.job_id,
                        event_type="reconnect_reconcile_non_final",
                        generation=cmd.generation,
                        command_id=cmd.command_id,
                        node_id=norm_node,
                        payload={"reported_status": raw_final},
                        now_ms=now,
                    )
                    outcomes.append(
                        ReconcileOutcome(
                            job_id=job.job_id,
                            command_id=cmd.command_id,
                            resolved=False,
                            previous_status=JobStatus.UNKNOWN_OUTCOME,
                            current_status=JobStatus.UNKNOWN_OUTCOME,
                            reason="device_record_not_final_kept_unknown",
                            job=job,
                        )
                    )
                    continue

                resolved_job_status = JobStatus(raw_final)
                resolved_out_status = OutboxStatus(raw_final)
                rec_samples = rec.get("played_samples")
                resolved_samples = (
                    int(rec_samples) if rec_samples is not None else job.notify_fact.played_samples
                )
                stopped_by_user = bool(rec.get("stopped_by_user", False))
                card_retained = bool(rec.get("card_retained", job.notify_fact.card_retained))

                if resolved_job_status == JobStatus.COMPLETED:
                    if job.notify_fact.silent_only:
                        delivery_state = "silent_pending_read"
                        summary = "重连核对确认：已留静默待阅标记"
                    else:
                        delivery_state = "spoken_completed"
                        summary = "重连核对确认：设备已播完或呈现完成"
                elif resolved_job_status == JobStatus.CANCELLED:
                    delivery_state = "stopped_by_user" if stopped_by_user else "cancelled"
                    summary = "重连核对确认：设备已停止本次提醒"
                else:
                    delivery_state = "failed"
                    summary = "重连核对确认：设备执行提醒失败"

                merged_evidence = {
                    **cmd.evidence,
                    **(rec.get("evidence") if isinstance(rec.get("evidence"), dict) else {}),
                    "reconciled_at_ms": now,
                    "reconciled_status": raw_final,
                }
                next_nf = NotifyFact(
                    delivery_state=delivery_state,
                    summary=summary,
                    node_id=cmd.node_id,
                    command_id=cmd.command_id,
                    generation=cmd.generation,
                    silent_only=job.notify_fact.silent_only,
                    wake_screen=job.notify_fact.wake_screen,
                    played_samples=resolved_samples,
                    stopped_by_user=stopped_by_user,
                    card_retained=card_retained,
                    confirmed_at_ms=now,
                    evidence=merged_evidence,
                )

                next_handoff = job.handoff_state
                if resolved_job_status == JobStatus.CANCELLED and stopped_by_user:
                    next_handoff = HandoffState(
                        previous_node_id=job.handoff_state.previous_node_id,
                        pending_target_node_id=job.handoff_state.pending_target_node_id,
                        stop_confirmed=True,
                        stopped_by_user=True,
                        resume_from_samples=resolved_samples,
                        handoff_count=job.handoff_state.handoff_count,
                        last_handoff_at_ms=job.handoff_state.last_handoff_at_ms,
                    )

                ok = self._update_job_cas_tx(
                    conn,
                    job_id=job.job_id,
                    expected_version=job.version,
                    updates={
                        "status": resolved_job_status.value,
                        "notify_fact_json": _json_dumps(next_nf.to_dict()),
                        "handoff_state_json": _json_dumps(next_handoff.to_dict()),
                    },
                    now_ms=now,
                )
                if not ok:
                    continue

                rec_seq = rec.get("receipt_seq")
                next_seq = (
                    max(cmd.last_receipt_seq, int(rec_seq))
                    if rec_seq is not None
                    else cmd.last_receipt_seq
                )
                conn.execute(
                    """
                    UPDATE outbox_commands
                    SET status = ?, last_receipt_seq = ?, evidence_json = ?, updated_at_ms = ?
                    WHERE command_id = ?
                    """,
                    (
                        resolved_out_status.value,
                        next_seq,
                        _json_dumps(merged_evidence),
                        now,
                        cmd.command_id,
                    ),
                )
                self._append_event_tx(
                    conn,
                    job_id=job.job_id,
                    event_type="reconnect_reconciled",
                    generation=cmd.generation,
                    command_id=cmd.command_id,
                    node_id=norm_node,
                    payload={
                        "resolved_status": resolved_job_status.value,
                        "played_samples": resolved_samples,
                        "stopped_by_user": stopped_by_user,
                    },
                    now_ms=now,
                )
                updated_job = self._fetch_job_tx(conn, job.job_id)
                assert updated_job is not None
                outcomes.append(
                    ReconcileOutcome(
                        job_id=job.job_id,
                        command_id=cmd.command_id,
                        resolved=True,
                        previous_status=JobStatus.UNKNOWN_OUTCOME,
                        current_status=resolved_job_status,
                        reason="reconciled_from_device_record",
                        job=updated_job,
                    )
                )

        return outcomes

    # ------------------------------------------------------------------
    # 跨端交接（handoff_job）
    # ------------------------------------------------------------------

    def handoff_job(
        self,
        job_id: str,
        *,
        new_node_id: str,
        new_deadline_ms: int | None = None,
        new_approval_id: str | None = None,
        expected_version: int | None = None,
        now_ms: int | None = None,
    ) -> TransitionResult:
        """跨端交接任务。

        规则：
        1. 尚未下发（pending_confirm）：允许换端，递增 generation，生成新 approval_id，
           作废旧审批卡，必须在新端重新确认；
        2. 已下发/播报中：必须先收到原端 stopped_by_user=True 停止回执并携带 played_samples，
           否则拒绝切换并记录待交接状态；收到后允许换端并递增 generation 与新 approval_id，
           新端重新确认后可携带 resume_from_samples 接续播报；
        3. 断线未知结果（unknown_outcome）、已完成/已失败/已过期或普通非用户打断取消一律拒绝换端。
        """
        target_node = sanitize_core_text(new_node_id, max_chars=128, strip_whitespace=True)
        if not target_node:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "new_node_id 不能为空")
        now = _now_ms() if now_ms is None else int(now_ms)

        with self._storage.transaction() as conn:
            job = self._fetch_job_tx(conn, job_id)
            if job is None:
                return TransitionResult(accepted=False, reason="job_not_found")
            if expected_version is not None and job.version != int(expected_version):
                return TransitionResult(accepted=False, reason="version_conflict", job=job)
            if job.target_node_id == target_node:
                return TransitionResult(accepted=False, reason="same_target_node", job=job)

            if self._identity is not None:
                grant = self._identity.get_device_grant(
                    target_node, companion_id=job.companion_id
                )
                if grant is not None and not grant.can_handoff:
                    return TransitionResult(
                        accepted=False, reason="target_node_handoff_denied", job=job
                    )

            if job.status == JobStatus.UNKNOWN_OUTCOME:
                return TransitionResult(
                    accepted=False, reason="cannot_handoff_unknown_outcome", job=job
                )
            if job.status in {JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.EXPIRED}:
                return TransitionResult(accepted=False, reason="terminal_cannot_handoff", job=job)

            # 情形 1：尚未下发，允许换端并重签审批卡
            if job.status == JobStatus.PENDING_CONFIRM:
                if job.deadline_ms is not None and now >= job.deadline_ms:
                    self._update_job_cas_tx(
                        conn,
                        job_id=job.job_id,
                        expected_version=job.version,
                        updates={"status": JobStatus.EXPIRED.value},
                        now_ms=now,
                    )
                    self._append_event_tx(
                        conn,
                        job_id=job.job_id,
                        event_type="approval_expired",
                        generation=job.generation,
                        node_id=job.target_node_id,
                        payload={"deadline_ms": job.deadline_ms},
                        now_ms=now,
                    )
                    return TransitionResult(
                        accepted=False,
                        reason="approval_expired",
                        job=self._fetch_job_tx(conn, job.job_id),
                    )

                existing_cmd = self._fetch_latest_command_tx(conn, job.job_id)
                if existing_cmd is not None:
                    return TransitionResult(
                        accepted=False, reason="already_has_outbox_command", job=job
                    )

                next_gen = job.generation + 1
                next_aid = (
                    sanitize_core_text(new_approval_id, max_chars=64)
                    if new_approval_id
                    else _gen_id("apr")
                )
                if next_aid == job.approval_id:
                    next_aid = _gen_id("apr")
                next_deadline = (
                    int(new_deadline_ms) if new_deadline_ms is not None else job.deadline_ms
                )
                next_handoff = HandoffState(
                    previous_node_id=job.target_node_id,
                    pending_target_node_id="",
                    stop_confirmed=False,
                    stopped_by_user=False,
                    resume_from_samples=None,
                    handoff_count=job.handoff_state.handoff_count + 1,
                    last_handoff_at_ms=now,
                )
                next_nf = NotifyFact(
                    delivery_state="awaiting_confirm",
                    summary=f"已交接至设备 {target_node}，旧审批卡作废，等待重新确认",
                    node_id=target_node,
                    command_id="",
                    generation=next_gen,
                    silent_only=job.notify_fact.silent_only,
                    wake_screen=job.notify_fact.wake_screen,
                )
                ok = self._update_job_cas_tx(
                    conn,
                    job_id=job.job_id,
                    expected_version=job.version,
                    updates={
                        "target_node_id": target_node,
                        "generation": next_gen,
                        "approval_id": next_aid,
                        "deadline_ms": next_deadline,
                        "notify_fact_json": _json_dumps(next_nf.to_dict()),
                        "handoff_state_json": _json_dumps(next_handoff.to_dict()),
                    },
                    now_ms=now,
                )
                if not ok:
                    return TransitionResult(accepted=False, reason="version_conflict", job=job)
                self._append_event_tx(
                    conn,
                    job_id=job.job_id,
                    event_type="handoff_pending_reconfirm",
                    generation=next_gen,
                    node_id=target_node,
                    payload={
                        "from_node_id": job.target_node_id,
                        "to_node_id": target_node,
                        "invalidated_approval_id": job.approval_id,
                        "new_approval_id": next_aid,
                    },
                    now_ms=now,
                )
                return TransitionResult(
                    accepted=True,
                    reason="handoff_reconfirm_required",
                    job=self._fetch_job_tx(conn, job.job_id),
                )

            # 情形 2：已下发/执行中，未取得原端 stopped_by_user + played_samples 必须拒绝切换
            if job.status in {
                JobStatus.ACCEPTED,
                JobStatus.DISPATCHED,
                JobStatus.DEVICE_RECEIVED,
                JobStatus.RUNNING,
                JobStatus.CANCELLING,
            }:
                pending_handoff = HandoffState(
                    previous_node_id=job.target_node_id,
                    pending_target_node_id=target_node,
                    stop_confirmed=False,
                    stopped_by_user=False,
                    resume_from_samples=job.notify_fact.played_samples,
                    handoff_count=job.handoff_state.handoff_count,
                    last_handoff_at_ms=job.handoff_state.last_handoff_at_ms,
                )
                self._update_job_cas_tx(
                    conn,
                    job_id=job.job_id,
                    expected_version=job.version,
                    updates={"handoff_state_json": _json_dumps(pending_handoff.to_dict())},
                    now_ms=now,
                )
                self._append_event_tx(
                    conn,
                    job_id=job.job_id,
                    event_type="handoff_blocked_awaiting_origin_stop",
                    generation=job.generation,
                    node_id=job.target_node_id,
                    payload={"requested_target_node_id": target_node},
                    now_ms=now,
                )
                return TransitionResult(
                    accepted=False,
                    reason="origin_stop_receipt_required",
                    job=self._fetch_job_tx(conn, job.job_id),
                )

            # 情形 3：原端已停止，仅当具备 stopped_by_user 与 played_samples 才允许跨端接续
            if job.status == JobStatus.CANCELLED:
                has_stop_evidence = (
                    job.notify_fact.stopped_by_user
                    and job.notify_fact.played_samples is not None
                    and job.handoff_state.stop_confirmed
                )
                if not has_stop_evidence:
                    return TransitionResult(
                        accepted=False, reason="origin_stop_receipt_required", job=job
                    )

                next_gen = job.generation + 1
                next_aid = (
                    sanitize_core_text(new_approval_id, max_chars=64)
                    if new_approval_id
                    else _gen_id("apr")
                )
                if next_aid == job.approval_id:
                    next_aid = _gen_id("apr")
                resume_samples = int(job.notify_fact.played_samples)
                next_deadline = (
                    int(new_deadline_ms)
                    if new_deadline_ms is not None
                    else (now + 300_000)
                )
                next_handoff = HandoffState(
                    previous_node_id=job.target_node_id,
                    pending_target_node_id="",
                    stop_confirmed=True,
                    stopped_by_user=True,
                    resume_from_samples=resume_samples,
                    handoff_count=job.handoff_state.handoff_count + 1,
                    last_handoff_at_ms=now,
                )
                next_nf = NotifyFact(
                    delivery_state="awaiting_confirm",
                    summary=(
                        f"原端已停于采样点 {resume_samples}，"
                        f"已交接至设备 {target_node} 等待重新确认接续"
                    ),
                    node_id=target_node,
                    command_id="",
                    generation=next_gen,
                    silent_only=job.notify_fact.silent_only,
                    wake_screen=job.notify_fact.wake_screen,
                    played_samples=resume_samples,
                    stopped_by_user=True,
                    card_retained=job.notify_fact.card_retained,
                )
                ok = self._update_job_cas_tx(
                    conn,
                    job_id=job.job_id,
                    expected_version=job.version,
                    updates={
                        "target_node_id": target_node,
                        "generation": next_gen,
                        "approval_id": next_aid,
                        "deadline_ms": next_deadline,
                        "status": JobStatus.PENDING_CONFIRM.value,
                        "notify_fact_json": _json_dumps(next_nf.to_dict()),
                        "handoff_state_json": _json_dumps(next_handoff.to_dict()),
                    },
                    now_ms=now,
                )
                if not ok:
                    return TransitionResult(accepted=False, reason="version_conflict", job=job)
                self._append_event_tx(
                    conn,
                    job_id=job.job_id,
                    event_type="handoff_resumed_pending_confirm",
                    generation=next_gen,
                    node_id=target_node,
                    payload={
                        "from_node_id": job.target_node_id,
                        "to_node_id": target_node,
                        "resume_from_samples": resume_samples,
                        "new_approval_id": next_aid,
                    },
                    now_ms=now,
                )
                return TransitionResult(
                    accepted=True,
                    reason="handoff_resumed_reconfirm_required",
                    job=self._fetch_job_tx(conn, job.job_id),
                )

            return TransitionResult(accepted=False, reason="handoff_not_allowed", job=job)

    # ------------------------------------------------------------------
    # 专注计时委托（start / route / complete）
    # ------------------------------------------------------------------

    def get_active_focus_session(self, node_id: str) -> FocusSession | None:
        """获取指定设备当前活跃的专注计时会话。"""
        with self._storage.read_conn() as conn:
            row = conn.execute(
                """
                SELECT f.*, COALESCE(j.purpose, '') AS purpose
                FROM focus_sessions f
                LEFT JOIN jobs j ON f.job_id = j.job_id
                WHERE f.node_id = ? AND f.status = ?
                ORDER BY f.started_at_ms DESC
                LIMIT 1
                """,
                (node_id, FocusSessionStatus.ACTIVE.value),
            ).fetchone()
            return self._row_to_focus(row) if row is not None else None

    def get_focus_session(self, session_id: str) -> FocusSession | None:
        """按会话编号获取专注计时会话。"""
        with self._storage.read_conn() as conn:
            row = conn.execute(
                """
                SELECT f.*, COALESCE(j.purpose, '') AS purpose
                FROM focus_sessions f
                LEFT JOIN jobs j ON f.job_id = j.job_id
                WHERE f.session_id = ?
                """,
                (session_id,),
            ).fetchone()
            return self._row_to_focus(row) if row is not None else None

    def start_focus_session(
        self,
        *,
        node_id: str,
        duration_sec: int,
        owner_id: str = DEFAULT_OWNER_ID,
        companion_id: str = DEFAULT_COMPANION_ID,
        bot_id: str = "",
        purpose: str | None = None,
        now_ms: int | None = None,
    ) -> tuple[FocusSession, JobRecord, OutboxCommand]:
        """原子启动专注计时会话，在数据库中持久化计时并向设备发出安静专注指令。"""
        norm_node = sanitize_core_text(node_id, max_chars=128, strip_whitespace=True)
        if not norm_node:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "node_id 不能为空")
        dur = int(duration_sec)
        if dur <= 0 or dur > 24 * 3600:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "duration_sec 须在 1..86400 秒之间")

        now = _now_ms() if now_ms is None else int(now_ms)
        ends_at = now + dur * 1000
        norm_owner = sanitize_core_text(owner_id or DEFAULT_OWNER_ID, max_chars=64)
        norm_companion = sanitize_core_text(companion_id or DEFAULT_COMPANION_ID, max_chars=64)
        norm_bot = sanitize_core_text(bot_id, max_chars=128)
        norm_purpose = sanitize_core_text(
            purpose or f"专注陪伴 {dur // 60} 分钟" if dur >= 60 else f"专注陪伴 {dur} 秒",
            max_chars=128,
        )

        with self._storage.transaction() as conn:
            active = conn.execute(
                """
                SELECT session_id FROM focus_sessions
                WHERE node_id = ? AND status = ?
                LIMIT 1
                """,
                (norm_node, FocusSessionStatus.ACTIVE.value),
            ).fetchone()
            if active is not None:
                raise CoreError(
                    CoreErrorCode.INVALID_STATE_TRANSITION,
                    f"设备 {norm_node} 已有进行中的专注计时会话: {active['session_id']}",
                    node_id=norm_node,
                )

            session_id = _gen_id("focus")
            job_id = _gen_id("job")
            cmd_id = _gen_id("cmd")

            tf = TaskFact(
                status="running",
                summary=f"{norm_purpose}（计时在中枢持续运行）",
                source="user_focus",
                source_event_id=session_id,
                extra={"duration_sec": dur, "started_at_ms": now, "ends_at_ms": ends_at},
            )
            nf = NotifyFact(
                delivery_state="pending",
                summary="专注计时已启动，等待向终端下发安静专注指令",
                node_id=norm_node,
                command_id=cmd_id,
                generation=1,
                silent_only=True,
                wake_screen=False,
            )
            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, owner_id, companion_id, kind, source, source_event_id,
                    purpose, scope_json, target_node_id, bot_id, generation, version,
                    status, approval_id, deadline_ms, task_fact_json, notify_fact_json,
                    user_ack_json, handoff_state_json, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    norm_owner,
                    norm_companion,
                    "focus_timer",
                    "user_focus",
                    session_id,
                    norm_purpose,
                    _json_dumps({"session_id": session_id, "duration_sec": dur}),
                    norm_node,
                    norm_bot,
                    1,
                    1,
                    JobStatus.RUNNING.value,
                    "",
                    ends_at,
                    _json_dumps(tf.to_dict()),
                    _json_dumps(nf.to_dict()),
                    _json_dumps(UserAck().to_dict()),
                    _json_dumps(HandoffState().to_dict()),
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO outbox_commands (
                    command_id, job_id, node_id, bot_id, generation, action,
                    payload_json, status, attempts, last_receipt_seq,
                    evidence_json, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cmd_id,
                    job_id,
                    norm_node,
                    norm_bot,
                    1,
                    "enter_focus_quiet",
                    _json_dumps(
                        {
                            "session_id": session_id,
                            "purpose": norm_purpose,
                            "duration_sec": dur,
                            "ends_at_ms": ends_at,
                            "silent_only": True,
                            "wake_screen": False,
                        }
                    ),
                    OutboxStatus.PENDING.value,
                    0,
                    0,
                    _json_dumps({}),
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO focus_sessions (
                    session_id, job_id, owner_id, node_id, duration_sec,
                    started_at_ms, ends_at_ms, status, buffered_notices_json, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    job_id,
                    norm_owner,
                    norm_node,
                    dur,
                    now,
                    ends_at,
                    FocusSessionStatus.ACTIVE.value,
                    _json_dumps([]),
                    now,
                ),
            )
            self._append_event_tx(
                conn,
                job_id=job_id,
                event_type="focus_session_started",
                generation=1,
                command_id=cmd_id,
                node_id=norm_node,
                payload={"session_id": session_id, "duration_sec": dur, "ends_at_ms": ends_at},
                now_ms=now,
            )

            focus = self._row_to_focus(
                conn.execute(
                    """
                    SELECT f.*, COALESCE(j.purpose, '') AS purpose
                    FROM focus_sessions f
                    LEFT JOIN jobs j ON f.job_id = j.job_id
                    WHERE f.session_id = ?
                    """,
                    (session_id,),
                ).fetchone()
            )
            job = self._fetch_job_tx(conn, job_id)
            cmd = self._fetch_command_by_id_tx(conn, cmd_id)
            assert job is not None and cmd is not None
            return focus, job, cmd

    def route_notice_during_focus(
        self,
        *,
        node_id: str,
        notice_id: str,
        title: str,
        body: str = "",
        source: str = "system",
        is_high_risk_approval: bool = False,
        approval_id: str = "",
        deadline_ms: int | None = None,
        related_job_id: str = "",
        now_ms: int | None = None,
    ) -> FocusRoutingDecision:
        """专注期间消息分流：普通提醒折叠缓存不打扰，高危审批直接穿透并完整保留原截止时间。"""
        norm_node = sanitize_core_text(node_id, max_chars=128, strip_whitespace=True)
        norm_notice_id = sanitize_core_text(notice_id, max_chars=128, strip_whitespace=True)
        norm_title = sanitize_core_text(title, max_chars=128, strip_whitespace=True)
        norm_body = sanitize_core_text(body, max_chars=512, strip_whitespace=True)
        norm_source = sanitize_core_text(source, max_chars=64, strip_whitespace=True)
        now = _now_ms() if now_ms is None else int(now_ms)

        notice_item: dict[str, Any] = {
            "notice_id": norm_notice_id or _gen_id("ntc"),
            "title": norm_title,
            "body": norm_body,
            "source": norm_source,
            "related_job_id": sanitize_core_text(related_job_id, max_chars=64),
            "is_high_risk_approval": bool(is_high_risk_approval),
            "approval_id": sanitize_core_text(approval_id, max_chars=64),
            "deadline_ms": int(deadline_ms) if deadline_ms is not None else None,
            "received_at_ms": now,
        }

        with self._storage.transaction() as conn:
            row = conn.execute(
                """
                SELECT * FROM focus_sessions
                WHERE node_id = ? AND status = ?
                ORDER BY started_at_ms DESC
                LIMIT 1
                """,
                (norm_node, FocusSessionStatus.ACTIVE.value),
            ).fetchone()
            if row is None:
                return FocusRoutingDecision(
                    action="deliver_now",
                    node_id=norm_node,
                    session_id=None,
                    buffered_count=0,
                    passthrough=True,
                    approval_id=notice_item["approval_id"],
                    deadline_ms=notice_item["deadline_ms"],
                    notice=notice_item,
                )

            session = self._row_to_focus(row)
            if is_high_risk_approval:
                self._append_event_tx(
                    conn,
                    job_id=session.job_id,
                    event_type="focus_high_risk_approval_passthrough",
                    generation=1,
                    node_id=norm_node,
                    payload={
                        "session_id": session.session_id,
                        "notice_id": notice_item["notice_id"],
                        "approval_id": notice_item["approval_id"],
                        "deadline_ms": notice_item["deadline_ms"],
                    },
                    now_ms=now,
                )
                return FocusRoutingDecision(
                    action="passthrough_approval",
                    node_id=norm_node,
                    session_id=session.session_id,
                    buffered_count=len(session.buffered_notices),
                    passthrough=True,
                    approval_id=notice_item["approval_id"],
                    deadline_ms=notice_item["deadline_ms"],
                    notice=notice_item,
                )

            # 普通提醒按 notice_id 幂等折叠写入缓存
            notices = list(session.buffered_notices)
            if not any(item.get("notice_id") == notice_item["notice_id"] for item in notices):
                notices.append(notice_item)
                conn.execute(
                    """
                    UPDATE focus_sessions
                    SET buffered_notices_json = ?, updated_at_ms = ?
                    WHERE session_id = ?
                    """,
                    (_json_dumps(notices), now, session.session_id),
                )
                self._append_event_tx(
                    conn,
                    job_id=session.job_id,
                    event_type="focus_notice_buffered",
                    generation=1,
                    node_id=norm_node,
                    payload={
                        "session_id": session.session_id,
                        "notice_id": notice_item["notice_id"],
                        "buffered_count": len(notices),
                    },
                    now_ms=now,
                )

            return FocusRoutingDecision(
                action="buffered",
                node_id=norm_node,
                session_id=session.session_id,
                buffered_count=len(notices),
                passthrough=False,
                approval_id="",
                deadline_ms=notice_item["deadline_ms"],
                notice=notice_item,
            )

    def complete_focus_session(
        self,
        session_id: str,
        *,
        cancelled: bool = False,
        now_ms: int | None = None,
    ) -> FocusCompletionResult:
        """结束专注计时会话，汇总专注期间折叠的待处理事项并生成出箱摘要命令。"""
        now = _now_ms() if now_ms is None else int(now_ms)
        with self._storage.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM focus_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                raise CoreError(CoreErrorCode.INVALID_ARGUMENT, f"专注会话不存在: {session_id}")

            session = self._row_to_focus(row)
            job = self._fetch_job_tx(conn, session.job_id)
            assert job is not None

            if session.status != FocusSessionStatus.ACTIVE:
                items = list(session.buffered_notices)
                summary_text = self._build_focus_summary_text(
                    items, cancelled=session.status == FocusSessionStatus.CANCELLED
                )
                return FocusCompletionResult(
                    session=session,
                    job=job,
                    command=self._fetch_latest_command_tx(conn, job.job_id),
                    summary_items=items,
                    summary_text=summary_text,
                    already_finished=True,
                )

            next_focus_status = (
                FocusSessionStatus.CANCELLED if cancelled else FocusSessionStatus.COMPLETED
            )
            next_job_status = JobStatus.CANCELLED if cancelled else JobStatus.COMPLETED
            items = list(session.buffered_notices)
            summary_text = self._build_focus_summary_text(items, cancelled=cancelled)

            conn.execute(
                """
                UPDATE focus_sessions
                SET status = ?, updated_at_ms = ?
                WHERE session_id = ?
                """,
                (next_focus_status.value, now, session.session_id),
            )

            cmd_id = _gen_id("cmd")
            conn.execute(
                """
                INSERT INTO outbox_commands (
                    command_id, job_id, node_id, bot_id, generation, action,
                    payload_json, status, attempts, last_receipt_seq,
                    evidence_json, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cmd_id,
                    job.job_id,
                    session.node_id,
                    job.bot_id,
                    job.generation,
                    "focus_summary",
                    _json_dumps(
                        {
                            "session_id": session.session_id,
                            "cancelled": cancelled,
                            "summary_text": summary_text,
                            "items": items,
                            "silent_only": False,
                            "wake_screen": True,
                        }
                    ),
                    OutboxStatus.PENDING.value,
                    0,
                    0,
                    _json_dumps({}),
                    now,
                    now,
                ),
            )

            next_tf = TaskFact(
                status="cancelled" if cancelled else "completed",
                summary=summary_text,
                source="user_focus",
                source_event_id=session.session_id,
                finished_at_ms=now,
                extra={
                    "duration_sec": session.duration_sec,
                    "buffered_count": len(items),
                    "summary_items": items,
                },
            )
            next_nf = NotifyFact(
                delivery_state="pending",
                summary="专注已结束，等待向终端下发待处理事项汇总",
                node_id=session.node_id,
                command_id=cmd_id,
                generation=job.generation,
                silent_only=False,
                wake_screen=True,
            )
            self._update_job_cas_tx(
                conn,
                job_id=job.job_id,
                expected_version=job.version,
                updates={
                    "status": next_job_status.value,
                    "task_fact_json": _json_dumps(next_tf.to_dict()),
                    "notify_fact_json": _json_dumps(next_nf.to_dict()),
                },
                now_ms=now,
            )
            self._append_event_tx(
                conn,
                job_id=job.job_id,
                event_type="focus_session_completed",
                generation=job.generation,
                command_id=cmd_id,
                node_id=session.node_id,
                payload={
                    "session_id": session.session_id,
                    "cancelled": cancelled,
                    "buffered_count": len(items),
                },
                now_ms=now,
            )

            updated_session = self._row_to_focus(
                conn.execute(
                    """
                    SELECT f.*, COALESCE(j.purpose, '') AS purpose
                    FROM focus_sessions f
                    LEFT JOIN jobs j ON f.job_id = j.job_id
                    WHERE f.session_id = ?
                    """,
                    (session.session_id,),
                ).fetchone()
            )
            updated_job = self._fetch_job_tx(conn, job.job_id)
            created_cmd = self._fetch_command_by_id_tx(conn, cmd_id)
            assert updated_job is not None
            return FocusCompletionResult(
                session=updated_session,
                job=updated_job,
                command=created_cmd,
                summary_items=items,
                summary_text=summary_text,
                already_finished=False,
            )

    @staticmethod
    def _build_focus_summary_text(items: list[dict[str, Any]], *, cancelled: bool) -> str:
        prefix = "专注已提前结束" if cancelled else "专注时间到"
        if not items:
            return f"{prefix}，期间没有需要处理的折叠事项。"
        titles = "、".join(str(item.get("title") or "未命名提醒") for item in items[:5])
        suffix = f"等 {len(items)} 项" if len(items) > 5 else f"（共 {len(items)} 项）"
        return f"{prefix}，期间收起以下待处理事项：{titles}{suffix}。"

    # ------------------------------------------------------------------
    # 远程构建委托与次日跨智能体追问
    # ------------------------------------------------------------------

    def create_build_watch(
        self,
        *,
        project: str,
        build_number: str,
        target_node_id: str,
        source: str = "github_actions",
        source_event_id: str | None = None,
        owner_id: str = DEFAULT_OWNER_ID,
        companion_id: str = DEFAULT_COMPANION_ID,
        bot_id: str = "",
        allowed_read_fields: list[str] | None = None,
        notify_policy: dict[str, Any] | None = None,
        allowed_followup_bots: list[str] | None = None,
        allowed_followup_nodes: list[str] | None = None,
        ttl_sec: int = 86400,
        require_confirm: bool = True,
        confirm_deadline_ms: int | None = None,
        quiet_hours_override: tuple[int, int] | None = None,
        now_ms: int | None = None,
    ) -> TransitionResult:
        """创建一次性远程构建跟进委托，记录授权范围、静默时段和有效期。"""
        norm_project = sanitize_core_text(project, max_chars=128, strip_whitespace=True)
        norm_build = sanitize_core_text(str(build_number), max_chars=64, strip_whitespace=True)
        if not norm_project or not norm_build:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "project 与 build_number 不能为空")

        now = _now_ms() if now_ms is None else int(now_ms)
        quiet_start: int | None = None
        quiet_end: int | None = None
        if quiet_hours_override is not None:
            quiet_start, quiet_end = int(quiet_hours_override[0]), int(quiet_hours_override[1])
        elif self._identity is not None:
            profile = self._identity.get_profile(companion_id)
            quiet_start = profile.quiet_start_hour
            quiet_end = profile.quiet_end_hour

        watch_expires_at = now + max(60, int(ttl_sec)) * 1000
        resolved_confirm_deadline = (
            int(confirm_deadline_ms)
            if confirm_deadline_ms is not None
            else (now + 300_000 if require_confirm else None)
        )
        event_key = source_event_id or f"watch:{norm_project}:{norm_build}"
        scope = {
            "project": norm_project,
            "build_number": norm_build,
            "one_shot": True,
            "allowed_read_fields": list(allowed_read_fields or DEFAULT_BUILD_READ_FIELDS),
            "notify_policy": dict(
                notify_policy
                or {
                    "day_success": "lightweight_display",
                    "day_failure": "voice_and_card",
                    "night_or_dnd": "silent_only_no_wake",
                }
            ),
            "quiet_start_hour": quiet_start,
            "quiet_end_hour": quiet_end,
            "quiet_hours_confirmed": quiet_start is not None and quiet_end is not None,
            "watch_expires_at_ms": watch_expires_at,
            "allowed_followup_bots": list(allowed_followup_bots or []),
            "allowed_followup_nodes": list(allowed_followup_nodes or []),
            "action": "watch_build",
        }
        tf = TaskFact(
            status="watching",
            summary=f"正在跟进 {norm_project} 构建 #{norm_build}",
            source=source,
            source_event_id=event_key,
            project=norm_project,
            build_number=norm_build,
        )
        return self.create_job(
            kind="build_watch",
            source=source,
            source_event_id=event_key,
            purpose=f"跟进 {norm_project} 构建 #{norm_build}",
            target_node_id=target_node_id,
            owner_id=owner_id,
            companion_id=companion_id,
            bot_id=bot_id,
            scope=scope,
            require_confirm=require_confirm,
            deadline_ms=resolved_confirm_deadline,
            action="watch_build",
            command_payload={"project": norm_project, "build_number": norm_build},
            dispatch_immediately=False,
            task_fact=tf,
            now_ms=now,
        )

    def _is_quiet_hour_for_job(
        self,
        *,
        companion_id: str,
        scope: dict[str, Any],
        local_hour: int,
    ) -> bool:
        h = int(local_hour) % 24
        q_start = scope.get("quiet_start_hour")
        q_end = scope.get("quiet_end_hour")
        if q_start is not None and q_end is not None:
            start = int(q_start) % 24
            end = int(q_end) % 24
            if start == end:
                return False
            return (start <= h < end) if start < end else (h >= start or h < end)
        if self._identity is not None:
            try:
                profile = self._identity.get_profile(companion_id)
                return profile.is_quiet_hour(h)
            except CoreError:
                return False
        return False

    def ingest_build_event(
        self,
        *,
        source: str,
        source_event_id: str,
        project: str,
        build_number: str,
        outcome: str,
        error_reason: str | None = None,
        raw_ref: str = "",
        finished_at_ms: int | None = None,
        owner_id: str = DEFAULT_OWNER_ID,
        companion_id: str = DEFAULT_COMPANION_ID,
        target_node_id: str | None = None,
        watch_job_id: str | None = None,
        bot_id: str = "",
        allowed_followup_bots: list[str] | None = None,
        allowed_followup_nodes: list[str] | None = None,
        local_hour: int | None = None,
        device_dnd: bool = False,
        raw_body: bytes | str | None = None,
        signature: str | None = None,
        webhook_secret: str | None = None,
        now_ms: int | None = None,
    ) -> BuildIngestResult:
        """接收外部 CI/构建结果事件，完成签名校验、幂等去重、三事实落库及分时段下发。"""
        secret_to_use = webhook_secret if webhook_secret is not None else self._webhook_secret
        if secret_to_use:
            payload_to_verify = (
                raw_body
                if raw_body is not None
                else _json_dumps(
                    {
                        "source": source,
                        "source_event_id": source_event_id,
                        "project": project,
                        "build_number": str(build_number),
                        "outcome": outcome,
                    }
                )
            )
            if not verify_webhook_signature(payload_to_verify, signature, secret_to_use):
                raise CoreError(CoreErrorCode.POLICY_DENIED, "构建事件 HMAC-SHA256 签名校验失败")

        norm_owner = sanitize_core_text(owner_id or DEFAULT_OWNER_ID, max_chars=64)
        norm_companion = sanitize_core_text(companion_id or DEFAULT_COMPANION_ID, max_chars=64)
        norm_source = sanitize_core_text(source, max_chars=64, strip_whitespace=True)
        norm_event_id = sanitize_core_text(source_event_id, max_chars=128, strip_whitespace=True)
        norm_project = sanitize_core_text(project, max_chars=128, strip_whitespace=True)
        norm_build = sanitize_core_text(str(build_number), max_chars=64, strip_whitespace=True)
        norm_raw_ref = sanitize_core_text(raw_ref, max_chars=256, strip_whitespace=True)
        if not norm_source or not norm_event_id or not norm_project or not norm_build:
            raise CoreError(
                CoreErrorCode.INVALID_ARGUMENT,
                "source、source_event_id、project 与 build_number 均不能为空",
            )

        norm_outcome = _normalize_build_outcome(outcome)
        concise_reason = (
            _extract_concise_error_reason(error_reason)
            if norm_outcome in {"failed", "cancelled"}
            else None
        )
        now = _now_ms() if now_ms is None else int(now_ms)
        finished_ms = int(finished_at_ms) if finished_at_ms is not None else now
        resolved_hour = (
            int(local_hour) % 24 if local_hour is not None else _local_hour_from_ms(finished_ms)
        )

        if norm_outcome == "passed":
            task_summary = f"构建 #{norm_build} 通过"
            day_speech = f"第 {norm_build} 次构建已通过"
        elif norm_outcome == "cancelled":
            if concise_reason:
                task_summary = f"构建 #{norm_build} 已取消：{concise_reason}"
                day_speech = f"第 {norm_build} 次构建已取消，{concise_reason}"
            else:
                task_summary = f"构建 #{norm_build} 已取消"
                day_speech = f"第 {norm_build} 次构建已取消"
        elif concise_reason:
            task_summary = f"构建 #{norm_build} 失败：{concise_reason}"
            day_speech = f"第 {norm_build} 次构建没通过，{concise_reason}"
        else:
            task_summary = f"构建 #{norm_build} 失败：原因尚未取到"
            day_speech = f"第 {norm_build} 次构建没通过，原因尚未取到"

        with self._storage.transaction() as conn:
            # 1. 强幂等去重：同 (owner_id, source, source_event_id) 绝不重复创建或重复发令
            dedup_row = conn.execute(
                """
                SELECT * FROM jobs
                WHERE owner_id = ? AND source = ? AND source_event_id = ?
                """,
                (norm_owner, norm_source, norm_event_id),
            ).fetchone()
            if dedup_row is not None:
                existing_job = self._row_to_job(dedup_row)
                existing_cmd = self._fetch_latest_command_tx(conn, existing_job.job_id)
                return BuildIngestResult(
                    job=existing_job,
                    command=existing_cmd,
                    deduplicated=True,
                    silent_only=existing_job.notify_fact.silent_only,
                    wake_screen=existing_job.notify_fact.wake_screen,
                    reason="deduplicated",
                )

            # 2. 尝试绑定已有的构建监控委托
            watch_job: JobRecord | None = None
            if watch_job_id:
                watch_job = self._fetch_job_tx(conn, watch_job_id)
                if watch_job is None:
                    raise CoreError(
                        CoreErrorCode.INVALID_ARGUMENT, f"构建委托任务不存在: {watch_job_id}"
                    )
                if watch_job.status in {
                    JobStatus.PENDING_CONFIRM,
                    JobStatus.CANCELLED,
                    JobStatus.EXPIRED,
                }:
                    # 未批准、已取消或已过期的委托只记录外部事实（若已取消），严禁向设备下发提醒
                    tf_only = TaskFact(
                        status=norm_outcome,
                        summary=task_summary,
                        error_reason=concise_reason,
                        source=norm_source,
                        source_event_id=norm_event_id,
                        project=norm_project,
                        build_number=norm_build,
                        raw_ref=norm_raw_ref,
                        finished_at_ms=finished_ms,
                    )
                    self._update_job_cas_tx(
                        conn,
                        job_id=watch_job.job_id,
                        expected_version=watch_job.version,
                        updates={
                            "source": norm_source,
                            "source_event_id": norm_event_id,
                            "task_fact_json": _json_dumps(tf_only.to_dict()),
                        },
                        now_ms=now,
                    )
                    self._append_event_tx(
                        conn,
                        job_id=watch_job.job_id,
                        event_type="build_event_recorded_without_notify",
                        generation=watch_job.generation,
                        node_id=watch_job.target_node_id,
                        payload={
                            "watch_status": watch_job.status.value,
                            "outcome": norm_outcome,
                        },
                        now_ms=now,
                    )
                    saved_watch = self._fetch_job_tx(conn, watch_job.job_id)
                    assert saved_watch is not None
                    return BuildIngestResult(
                        job=saved_watch,
                        command=None,
                        deduplicated=False,
                        silent_only=True,
                        wake_screen=False,
                        reason=f"watch_{watch_job.status.value}_no_notify",
                    )
            else:
                candidate_rows = conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE owner_id = ? AND kind = 'build_watch'
                    ORDER BY created_at_ms DESC
                    LIMIT 20
                    """,
                    (norm_owner,),
                ).fetchall()
                for row in candidate_rows:
                    cand = self._row_to_job(row)
                    watch_exp = cand.scope.get("watch_expires_at_ms")
                    not_expired = watch_exp is None or now < int(watch_exp)
                    if (
                        cand.task_fact.status == "watching"
                        and cand.status
                        in {
                            JobStatus.ACCEPTED,
                            JobStatus.DISPATCHED,
                            JobStatus.DEVICE_RECEIVED,
                            JobStatus.RUNNING,
                        }
                        and not_expired
                        and cand.scope.get("project") == norm_project
                        and str(cand.scope.get("build_number")) == norm_build
                    ):
                        watch_job = cand
                        break

            resolved_node = (
                sanitize_core_text(target_node_id, max_chars=128, strip_whitespace=True)
                if target_node_id
                else (watch_job.target_node_id if watch_job is not None else "")
            )
            if not resolved_node:
                raise CoreError(
                    CoreErrorCode.INVALID_ARGUMENT,
                    "未绑定已有构建委托时必须提供 target_node_id",
                )

            resolved_companion = (
                watch_job.companion_id if watch_job is not None else norm_companion
            )
            resolved_bot = (
                sanitize_core_text(bot_id, max_chars=128)
                if bot_id
                else (watch_job.bot_id if watch_job is not None else "")
            )
            scope = dict(watch_job.scope) if watch_job is not None else {
                "project": norm_project,
                "build_number": norm_build,
                "one_shot": True,
                "allowed_read_fields": list(DEFAULT_BUILD_READ_FIELDS),
                "allowed_followup_bots": list(allowed_followup_bots or []),
                "allowed_followup_nodes": list(allowed_followup_nodes or []),
            }
            if allowed_followup_bots is not None:
                scope["allowed_followup_bots"] = list(allowed_followup_bots)
            if allowed_followup_nodes is not None:
                scope["allowed_followup_nodes"] = list(allowed_followup_nodes)

            is_quiet = self._is_quiet_hour_for_job(
                companion_id=resolved_companion,
                scope=scope,
                local_hour=resolved_hour,
            )
            silent_only = bool(is_quiet or device_dnd)
            wake_screen = not silent_only

            if silent_only:
                mode = "silent_inbox"
                speak = False
                gesture = "none"
                notify_summary = "已生成夜间或免打扰静默待阅提醒，等待向终端下发"
            elif norm_outcome == "passed":
                mode = "lightweight_display"
                speak = False
                gesture = "gentle_nod"
                notify_summary = "已生成白天构建成功轻量提示，等待向终端下发"
            elif norm_outcome == "cancelled":
                mode = "lightweight_display"
                speak = False
                gesture = "none"
                notify_summary = "已生成白天构建取消提示，等待向终端下发"
            else:
                mode = "voice_and_card"
                speak = True
                gesture = "alert"
                notify_summary = "已生成白天构建失败语音与摘要卡提醒，等待向终端下发"

            tf = TaskFact(
                status=norm_outcome,
                summary=task_summary,
                error_reason=concise_reason,
                source=norm_source,
                source_event_id=norm_event_id,
                project=norm_project,
                build_number=norm_build,
                raw_ref=norm_raw_ref,
                finished_at_ms=finished_ms,
                extra={"local_hour": resolved_hour, "device_dnd": bool(device_dnd)},
            )

            # 检查目标设备是否正处于活跃专注会话，若处于专注中则折叠普通提醒，不打扰设备
            focus_row = conn.execute(
                """
                SELECT * FROM focus_sessions
                WHERE node_id = ? AND status = ?
                ORDER BY started_at_ms DESC
                LIMIT 1
                """,
                (resolved_node, FocusSessionStatus.ACTIVE.value),
            ).fetchone()
            buffered_by_focus = focus_row is not None

            if watch_job is not None:
                job_id = watch_job.job_id
                generation = watch_job.generation + 1
                # 收口旧监控阶段占位的出箱命令，避免干扰后续恢复或断线扫描
                conn.execute(
                    """
                    UPDATE outbox_commands
                    SET status = ?, updated_at_ms = ?
                    WHERE job_id = ? AND action = 'watch_build' AND status IN (?, ?)
                    """,
                    (
                        OutboxStatus.COMPLETED.value,
                        now,
                        job_id,
                        OutboxStatus.PENDING.value,
                        OutboxStatus.DISPATCHED.value,
                    ),
                )
                cmd_id = "" if buffered_by_focus else _gen_id("cmd")
                nf = NotifyFact(
                    delivery_state="buffered_by_focus" if buffered_by_focus else "pending",
                    summary=(
                        "设备处于专注计时中，构建结果已折叠待专注结束后汇总"
                        if buffered_by_focus
                        else notify_summary
                    ),
                    node_id=resolved_node,
                    command_id=cmd_id,
                    generation=generation,
                    silent_only=True if buffered_by_focus else silent_only,
                    wake_screen=False if buffered_by_focus else wake_screen,
                )
                next_status = JobStatus.ACCEPTED
                ok = self._update_job_cas_tx(
                    conn,
                    job_id=job_id,
                    expected_version=watch_job.version,
                    updates={
                        "source": norm_source,
                        "source_event_id": norm_event_id,
                        "target_node_id": resolved_node,
                        "bot_id": resolved_bot,
                        "generation": generation,
                        "status": next_status.value,
                        "scope_json": _json_dumps(scope),
                        "task_fact_json": _json_dumps(tf.to_dict()),
                        "notify_fact_json": _json_dumps(nf.to_dict()),
                    },
                    now_ms=now,
                )
                if not ok:
                    raise CoreError(CoreErrorCode.INVALID_STATE_TRANSITION, "构建任务并发版本冲突")
            else:
                job_id = _gen_id("job")
                generation = 1
                cmd_id = "" if buffered_by_focus else _gen_id("cmd")
                nf = NotifyFact(
                    delivery_state="buffered_by_focus" if buffered_by_focus else "pending",
                    summary=(
                        "设备处于专注计时中，构建结果已折叠待专注结束后汇总"
                        if buffered_by_focus
                        else notify_summary
                    ),
                    node_id=resolved_node,
                    command_id=cmd_id,
                    generation=generation,
                    silent_only=True if buffered_by_focus else silent_only,
                    wake_screen=False if buffered_by_focus else wake_screen,
                )
                next_status = JobStatus.ACCEPTED
                conn.execute(
                    """
                    INSERT INTO jobs (
                        job_id, owner_id, companion_id, kind, source, source_event_id,
                        purpose, scope_json, target_node_id, bot_id, generation, version,
                        status, approval_id, deadline_ms, task_fact_json, notify_fact_json,
                        user_ack_json, handoff_state_json, created_at_ms, updated_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        norm_owner,
                        resolved_companion,
                        "build_watch",
                        norm_source,
                        norm_event_id,
                        f"跟进 {norm_project} 构建 #{norm_build}",
                        _json_dumps(scope),
                        resolved_node,
                        resolved_bot,
                        generation,
                        1,
                        next_status.value,
                        "",
                        None,
                        _json_dumps(tf.to_dict()),
                        _json_dumps(nf.to_dict()),
                        _json_dumps(UserAck().to_dict()),
                        _json_dumps(HandoffState().to_dict()),
                        now,
                        now,
                    ),
                )

            created_cmd: OutboxCommand | None = None
            if buffered_by_focus:
                assert focus_row is not None
                focus_session = self._row_to_focus(focus_row)
                notices = list(focus_session.buffered_notices)
                notices.append(
                    {
                        "notice_id": f"build:{norm_source}:{norm_event_id}",
                        "title": task_summary,
                        "body": day_speech,
                        "source": norm_source,
                        "related_job_id": job_id,
                        "raw_ref": norm_raw_ref,
                        "is_high_risk_approval": False,
                        "received_at_ms": now,
                    }
                )
                conn.execute(
                    """
                    UPDATE focus_sessions
                    SET buffered_notices_json = ?, updated_at_ms = ?
                    WHERE session_id = ?
                    """,
                    (_json_dumps(notices), now, focus_session.session_id),
                )
            else:
                cmd_payload = {
                    "title": f"{norm_project} #{norm_build}",
                    "project": norm_project,
                    "build_number": norm_build,
                    "outcome": norm_outcome,
                    "mode": mode,
                    "silent_only": silent_only,
                    "wake_screen": wake_screen,
                    "speak": speak,
                    "gesture": gesture,
                    "badge": True,
                    "text": day_speech,
                    "summary": day_speech,
                    "error_reason": concise_reason,
                    "raw_ref": norm_raw_ref,
                    "finished_at_ms": finished_ms,
                    "local_hour": resolved_hour,
                    "device_dnd": bool(device_dnd),
                }
                conn.execute(
                    """
                    INSERT INTO outbox_commands (
                        command_id, job_id, node_id, bot_id, generation, action,
                        payload_json, status, attempts, last_receipt_seq,
                        evidence_json, created_at_ms, updated_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cmd_id,
                        job_id,
                        resolved_node,
                        resolved_bot,
                        generation,
                        "notify_build_result",
                        _json_dumps(cmd_payload),
                        OutboxStatus.PENDING.value,
                        0,
                        0,
                        _json_dumps({"source_event_id": norm_event_id}),
                        now,
                        now,
                    ),
                )
                created_cmd = self._fetch_command_by_id_tx(conn, cmd_id)

            self._append_event_tx(
                conn,
                job_id=job_id,
                event_type="build_event_ingested",
                generation=generation,
                command_id=cmd_id,
                node_id=resolved_node,
                payload={
                    "source": norm_source,
                    "source_event_id": norm_event_id,
                    "outcome": norm_outcome,
                    "silent_only": silent_only,
                    "wake_screen": wake_screen,
                    "buffered_by_focus": buffered_by_focus,
                },
                now_ms=now,
            )

            saved_job = self._fetch_job_tx(conn, job_id)
            assert saved_job is not None
            return BuildIngestResult(
                job=saved_job,
                command=created_cmd,
                deduplicated=False,
                silent_only=True if buffered_by_focus else silent_only,
                wake_screen=False if buffered_by_focus else wake_screen,
                buffered_by_focus=buffered_by_focus,
                reason="buffered_by_focus" if buffered_by_focus else "ingested",
            )

    def query_job_for_followup(
        self,
        query_or_job_id: str,
        requester_bot_id: str,
        requester_node_id: str,
        *,
        owner_id: str = DEFAULT_OWNER_ID,
        explicit_cross_device_grant: bool = False,
        requested_action: str = "read",
    ) -> FollowupReport:
        """支持次日切换不同智能体追问任务结果，严格区分三事实与权限边界。

        - 若通知尚未确认（如断线 unknown_outcome 或仍在途），
          如实汇报“构建已结束，播报是否完成尚未确认”；
        - 若请求超出只读查询（如重跑构建），拒绝并明确说明需要另行授权且首版未开放；
        - 严格核对智能体白名单及跨设备授权边界，杜绝越权读取。
        """
        query = sanitize_core_text(query_or_job_id, max_chars=256, strip_whitespace=True)
        req_bot = sanitize_core_text(requester_bot_id, max_chars=128, strip_whitespace=True)
        req_node = sanitize_core_text(requester_node_id, max_chars=128, strip_whitespace=True)
        norm_owner = sanitize_core_text(owner_id or DEFAULT_OWNER_ID, max_chars=64)
        action = sanitize_core_text(requested_action or "read", max_chars=64).lower()

        if not query:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "查询条件或任务编号不能为空")
        if not req_node:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "requester_node_id 不能为空")

        job = self._resolve_job_for_query(query, owner_id=norm_owner)
        if job is None:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, f"未找到匹配的授权任务记录: {query}")

        # 权限核验 1：设备边界（同设备直接放行，跨设备须在白名单或同时具备持久化设备授权）
        allowed_nodes = [str(n) for n in job.scope.get("allowed_followup_nodes") or []]
        if req_node == job.target_node_id:
            device_ok = True
        elif req_node in allowed_nodes:
            if self._identity is not None:
                req_grant = self._identity.get_device_grant(
                    req_node, companion_id=job.companion_id
                )
                device_ok = req_grant is None or req_grant.can_handoff
            else:
                device_ok = True
        elif self._identity is not None:
            device_ok = self._identity.can_read_device_history(
                requester_node_id=req_node,
                target_node_id=job.target_node_id,
                explicit_cross_device_grant=bool(explicit_cross_device_grant),
                companion_id=job.companion_id,
            )
        else:
            device_ok = bool(explicit_cross_device_grant)
        if not device_ok:
            raise CoreError(
                CoreErrorCode.POLICY_DENIED,
                f"设备 {req_node} 无权跨端查询设备 {job.target_node_id} 的任务记录",
                node_id=req_node,
                bot_id=req_bot or None,
            )

        # 权限核验 2：智能体白名单（未设白名单时允许同伙伴下切换不同智能体追问）
        allowed_bots = [str(b) for b in job.scope.get("allowed_followup_bots") or []]
        if allowed_bots and "*" not in allowed_bots and req_bot not in allowed_bots:
            raise CoreError(
                CoreErrorCode.POLICY_DENIED,
                f"智能体 {req_bot} 未获授权查询任务 {job.job_id}",
                node_id=req_node,
                bot_id=req_bot or None,
            )

        evidence_sources: list[dict[str, Any]] = [
            {
                "type": "task_source",
                "source": job.task_fact.source or job.source,
                "source_event_id": job.task_fact.source_event_id or job.source_event_id,
                "raw_ref": job.task_fact.raw_ref,
            }
        ]
        if job.notify_fact.command_id:
            evidence_sources.append(
                {
                    "type": "device_receipt",
                    "node_id": job.notify_fact.node_id or job.target_node_id,
                    "command_id": job.notify_fact.command_id,
                    "generation": job.notify_fact.generation,
                    "delivery_state": job.notify_fact.delivery_state,
                }
            )

        # 权限核验 3：非只读动作（如“帮我重跑”）首版未开放，必须另行授权
        if action != "read":
            return FollowupReport(
                allowed=False,
                reason="action_not_permitted_without_separate_grant",
                job_id=job.job_id,
                kind=job.kind,
                status=str(job.status),
                project=job.task_fact.project,
                build_number=job.task_fact.build_number,
                finished_at_ms=job.task_fact.finished_at_ms,
                task_fact=job.task_fact,
                notify_fact=job.notify_fact,
                user_ack=job.user_ack,
                evidence_sources=evidence_sources,
                requester_bot_id=req_bot,
                requester_node_id=req_node,
                summary_text=(
                    f"动作「{action}」当前未开放，需另行校验权限并单独授权；"
                    "当前仅返回只读事实记录。"
                ),
            )

        summary_text = self._compose_followup_summary(job)
        return FollowupReport(
            allowed=True,
            reason="ok",
            job_id=job.job_id,
            kind=job.kind,
            status=str(job.status),
            project=job.task_fact.project,
            build_number=job.task_fact.build_number,
            finished_at_ms=job.task_fact.finished_at_ms,
            task_fact=job.task_fact,
            notify_fact=job.notify_fact,
            user_ack=job.user_ack,
            evidence_sources=evidence_sources,
            requester_bot_id=req_bot,
            requester_node_id=req_node,
            summary_text=summary_text,
        )

    def _resolve_job_for_query(self, query: str, *, owner_id: str) -> JobRecord | None:
        with self._storage.read_conn() as conn:
            exact = conn.execute(
                "SELECT * FROM jobs WHERE job_id = ? AND owner_id = ?",
                (query, owner_id),
            ).fetchone()
            if exact is not None:
                return self._row_to_job(exact)

            rows = conn.execute(
                """
                SELECT * FROM jobs
                WHERE owner_id = ?
                ORDER BY updated_at_ms DESC, created_at_ms DESC
                LIMIT 100
                """,
                (owner_id,),
            ).fetchall()

        jobs = [self._row_to_job(r) for r in rows]
        if not jobs:
            return None

        lower_q = query.lower()
        # 优先按边界精确匹配构建号，避免 #4 误命中 #42
        num_tokens = set(re.findall(r"(?:#|第\s*)([a-z0-9_-]+)", lower_q))
        bare_digits = set(re.findall(r"\b(\d+)\b", lower_q))
        for job in jobs:
            bno = job.task_fact.build_number.strip().lower()
            if bno and (bno in num_tokens or bno in bare_digits or lower_q == bno):
                return job
        for job in jobs:
            if job.source_event_id and job.source_event_id.lower() == lower_q:
                return job
            if job.task_fact.project and job.task_fact.project.lower() in lower_q:
                return job

        # 次选自然语言追问（如“昨天那次构建怎么样了”），返回最近一条构建任务或最近任务
        if any(kw in lower_q for kw in ("构建", "build", "昨天", "那次", "后来")):
            for job in jobs:
                if job.kind == "build_watch":
                    return job
        return None

    @staticmethod
    def _compose_followup_summary(job: JobRecord) -> str:
        tf = job.task_fact
        nf = job.notify_fact
        ua = job.user_ack

        notify_unconfirmed = job.status == JobStatus.UNKNOWN_OUTCOME or nf.delivery_state in {
            "unknown_outcome",
            "dispatched",
            "pending",
            "device_received",
            "running",
        }
        task_finished = tf.status in {"passed", "failed", "completed"}
        ack_desc = (
            f"用户已确认（{ua.ack_text}）" if ua.acknowledged else "用户尚未确认已阅"
        )

        if job.kind == "build_watch" and task_finished and notify_unconfirmed:
            reason_part = f"（{tf.error_reason}）" if tf.error_reason else ""
            return (
                f"任务 {job.job_id}（构建 #{tf.build_number}）：{tf.summary}{reason_part}。"
                f"构建已结束，播报是否完成尚未确认；{ack_desc}。"
            )

        return (
            f"任务 {job.job_id}：任务事实={tf.summary or tf.status}；"
            f"通知回执={nf.summary}；{ack_desc}。"
        )

    # ------------------------------------------------------------------
    # 重启恢复（recover_after_restart）
    # ------------------------------------------------------------------

    def recover_after_restart(
        self,
        *,
        auto_complete_due_focus: bool = False,
        now_ms: int | None = None,
    ) -> RecoveryReport:
        """中枢重启恢复：仅重建未完成任务和活跃专注会话，已终结任务绝不重放。"""
        now = _now_ms() if now_ms is None else int(now_ms)
        recovered_jobs: list[JobRecord] = []
        expired_on_recovery: list[JobRecord] = []
        pending_outbox: list[OutboxCommand] = []
        active_focus: list[FocusSession] = []
        due_focus: list[FocusSession] = []

        terminal_vals = [s.value for s in TERMINAL_JOB_STATUSES]
        placeholders = ",".join("?" for _ in terminal_vals)

        with self._storage.transaction() as conn:
            skipped_row = conn.execute(
                f"SELECT COUNT(*) AS c FROM jobs WHERE status IN ({placeholders})",
                terminal_vals,
            ).fetchone()
            skipped_terminal_count = int(skipped_row["c"]) if skipped_row is not None else 0

            unfinished_rows = conn.execute(
                f"""
                SELECT * FROM jobs
                WHERE status NOT IN ({placeholders})
                ORDER BY created_at_ms ASC
                """,
                terminal_vals,
            ).fetchall()

            for row in unfinished_rows:
                job = self._row_to_job(row)
                if (
                    job.status == JobStatus.PENDING_CONFIRM
                    and job.deadline_ms is not None
                    and now >= job.deadline_ms
                ):
                    ok = self._update_job_cas_tx(
                        conn,
                        job_id=job.job_id,
                        expected_version=job.version,
                        updates={"status": JobStatus.EXPIRED.value},
                        now_ms=now,
                    )
                    if ok:
                        self._append_event_tx(
                            conn,
                            job_id=job.job_id,
                            event_type="expired_during_restart_recovery",
                            generation=job.generation,
                            node_id=job.target_node_id,
                            payload={"deadline_ms": job.deadline_ms},
                            now_ms=now,
                        )
                        exp_job = self._fetch_job_tx(conn, job.job_id)
                        if exp_job is not None:
                            expired_on_recovery.append(exp_job)
                    continue
                recovered_jobs.append(job)

            # 仅收集状态为 pending 且代次匹配的待发出箱命令，已发出的绝不盲目重放
            out_rows = conn.execute(
                """
                SELECT o.* FROM outbox_commands o
                JOIN jobs j ON o.job_id = j.job_id
                WHERE o.status = ?
                  AND o.generation = j.generation
                  AND j.status NOT IN (?, ?, ?, ?)
                ORDER BY o.created_at_ms ASC, o.rowid ASC
                """,
                (OutboxStatus.PENDING.value, *terminal_vals),
            ).fetchall()
            pending_outbox = [self._row_to_command(r) for r in out_rows]

            focus_rows = conn.execute(
                """
                SELECT f.*, COALESCE(j.purpose, '') AS purpose
                FROM focus_sessions f
                LEFT JOIN jobs j ON f.job_id = j.job_id
                WHERE f.status = ?
                ORDER BY f.ends_at_ms ASC
                """,
                (FocusSessionStatus.ACTIVE.value,),
            ).fetchall()
            for frow in focus_rows:
                fs = self._row_to_focus(frow)
                if now >= fs.ends_at_ms:
                    due_focus.append(fs)
                else:
                    active_focus.append(fs)

        if auto_complete_due_focus and due_focus:
            completed_due: list[FocusSession] = []
            for fs in due_focus:
                res = self.complete_focus_session(fs.session_id, now_ms=now)
                completed_due.append(res.session)
            due_focus = completed_due

        return RecoveryReport(
            recovered_jobs=recovered_jobs,
            expired_on_recovery=expired_on_recovery,
            pending_outbox_commands=pending_outbox,
            active_focus_sessions=active_focus,
            due_focus_sessions=due_focus,
            skipped_terminal_count=skipped_terminal_count,
        )


__all__ = [
    "BuildIngestResult",
    "DEFAULT_BUILD_READ_FIELDS",
    "FocusCompletionResult",
    "FocusRoutingDecision",
    "FocusSession",
    "FocusSessionStatus",
    "FollowupReport",
    "HandoffState",
    "IN_FLIGHT_JOB_STATUSES",
    "IN_FLIGHT_OUTBOX_STATUSES",
    "JobEvent",
    "JobManager",
    "JobRecord",
    "JobStatus",
    "NotifyFact",
    "OutboxCommand",
    "OutboxStatus",
    "ReceiptKind",
    "ReconcileOutcome",
    "RecoveryReport",
    "TERMINAL_JOB_STATUSES",
    "TaskFact",
    "TransitionResult",
    "UserAck",
    "verify_webhook_signature",
]
