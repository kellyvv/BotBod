"""BotBod 物理审批门控器与故障闭锁终态执行器（F11）。"""

from __future__ import annotations

import asyncio
import hmac
import math
import secrets
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, model_validator

from botbod_hub.config import HubConfig
from botbod_hub.security.errors import (
    AuditLedgerError,
    InternalSecurityErrorCode,
    SecurityPolicyError,
)
from botbod_hub.security.ledger import AuditLedgerProtocol
from botbod_hub.security.policy import ReplayGuard

_SOURCE_NORMALIZE_MAP: dict[str, str] = {
    "options_widget": "options_widget",
    "physical_button": "physical_button",
    "touch_screen": "touch_screen",
    "touch_widget": "touch_screen",
    "timeout_fail_closed": "timeout_fail_closed",
}

_DECISION_NORMALIZE_MAP: dict[str, str] = {
    "approve": "approve",
    "approved": "approve",
    "deny": "deny",
    "reject": "deny",
    "rejected": "deny",
    "timeout": "timeout",
    "cancel": "cancelled",
    "cancelled": "cancelled",
}


class ApprovalDecisionValue(StrEnum):
    """严格对齐 botbod_ask_approval.output.schema.json 的 4 项决策终态。"""

    APPROVE = "approve"
    DENY = "deny"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"


class ApprovalSource(StrEnum):
    """严格对齐 botbod_ask_approval.output.schema.json 的 4 项交互来源。"""

    OPTIONS_WIDGET = "options_widget"
    PHYSICAL_BUTTON = "physical_button"
    TOUCH_SCREEN = "touch_screen"
    TIMEOUT_FAIL_CLOSED = "timeout_fail_closed"


class ApprovalPendingPrompt(BaseModel):
    """向物理设备下发的挂起审批请求载荷（对齐 approval.request 契约）。"""

    model_config = ConfigDict(frozen=True)

    approval_id: str
    interaction_id: str
    nonce_token: str
    node_id: str
    bot_id: str
    action: str
    title: str
    summary: str
    risk_level: str
    ttl_seconds: int
    expires_at_ms: int
    options: tuple[str, ...] | None = None


class ApprovalResult(BaseModel):
    """物理审批最终裁决模型，内置全部 6 条 allOf 契约不变量。"""

    model_config = ConfigDict(frozen=True)

    approved: bool
    decision: ApprovalDecisionValue
    approval_id: str
    interaction_id: str
    source: ApprovalSource
    fail_closed: bool
    audit_entry_hash: str
    node_id: str
    selected_option_index: int | None = None
    selected_option_label: str | None = None
    reason: str = ""

    @model_validator(mode="after")
    def _enforce_six_allof_invariants(self) -> ApprovalResult:
        if not ReplayGuard.is_uuid4(self.approval_id):
            raise ValueError("approval_id 必须为合法 UUIDv4")
        if not ReplayGuard.is_uuid4(self.interaction_id):
            raise ValueError("interaction_id 必须为合法 UUIDv4")

        # 规则 1：approved == true 约束
        if self.approved:
            if self.decision != ApprovalDecisionValue.APPROVE:
                raise ValueError("不变量违反：approved=True 时 decision 必须为 approve")
            if self.fail_closed:
                raise ValueError("不变量违反：approved=True 时 fail_closed 必须为 False")
            if self.source not in {
                ApprovalSource.OPTIONS_WIDGET,
                ApprovalSource.PHYSICAL_BUTTON,
                ApprovalSource.TOUCH_SCREEN,
            }:
                raise ValueError("不变量违反：approved=True 时 source 不能为 timeout_fail_closed")

        # 规则 2：decision == approve 约束
        if self.decision == ApprovalDecisionValue.APPROVE:
            if not self.approved or self.fail_closed:
                raise ValueError(
                    "不变量违反：decision=approve 必须满足 approved=True 且 fail_closed=False"
                )
            if self.source == ApprovalSource.TIMEOUT_FAIL_CLOSED:
                raise ValueError(
                    "不变量违反：decision=approve 时 source 不能为 timeout_fail_closed"
                )

        # 规则 3：decision == timeout 约束
        if self.decision == ApprovalDecisionValue.TIMEOUT:
            if self.approved or not self.fail_closed:
                raise ValueError(
                    "不变量违反：decision=timeout 必须满足 approved=False 且 fail_closed=True"
                )

        # 规则 4：decision == cancelled 约束
        if self.decision == ApprovalDecisionValue.CANCELLED and self.approved:
            raise ValueError("不变量违反：decision=cancelled 必须满足 approved=False")

        # 规则 5：source == timeout_fail_closed 约束
        if self.source == ApprovalSource.TIMEOUT_FAIL_CLOSED:
            if self.approved or not self.fail_closed:
                raise ValueError(
                    "不变量违反：source=timeout_fail_closed 必须满足 "
                    "approved=False 且 fail_closed=True"
                )
            if self.decision not in {
                ApprovalDecisionValue.TIMEOUT,
                ApprovalDecisionValue.DENY,
                ApprovalDecisionValue.CANCELLED,
            }:
                raise ValueError("不变量违反：source=timeout_fail_closed 时 decision 非法")

        # 规则 6：fail_closed == true 约束
        if self.fail_closed:
            if self.approved or self.decision == ApprovalDecisionValue.APPROVE:
                raise ValueError("不变量违反：fail_closed=True 时禁止出现 approved=True 或 approve")

        return self

    def to_mcp_output(self) -> dict[str, Any]:
        """导出严格对齐 botbod_ask_approval.output.schema.json 的 7 字段字典。"""
        return {
            "approved": self.approved,
            "decision": str(self.decision),
            "approval_id": self.approval_id,
            "interaction_id": self.interaction_id,
            "source": str(self.source),
            "fail_closed": self.fail_closed,
            "audit_entry_hash": self.audit_entry_hash,
        }


class ApprovalAck(BaseModel):
    """设备回传审批决策被接纳后的确认回执。"""

    model_config = ConfigDict(frozen=True)

    accepted: bool
    approval_id: str
    node_id: str
    decision: ApprovalDecisionValue
    selected_option_index: int | None = None
    selected_option_label: str | None = None
    audit_entry_hash: str


@dataclass
class _PendingApproval:
    prompt: ApprovalPendingPrompt
    future: asyncio.Future[ApprovalResult]
    loop: asyncio.AbstractEventLoop


def _validate_options(options: Sequence[str] | None) -> tuple[str, ...] | None:
    if options is None:
        return None
    opts = list(options)
    if len(opts) < 2 or len(opts) > 8:
        raise SecurityPolicyError(
            InternalSecurityErrorCode.POLICY_BLOCKED,
            f"审批 options 数量必须位于 2..8 之间，当前为 {len(opts)}",
        )
    seen: set[str] = set()
    normalized: list[str] = []
    for raw in opts:
        if not isinstance(raw, str):
            raise SecurityPolicyError(
                InternalSecurityErrorCode.POLICY_BLOCKED,
                "审批 option 必须为字符串",
            )
        if not raw or len(raw.encode("utf-8")) > 191:
            raise SecurityPolicyError(
                InternalSecurityErrorCode.POLICY_BLOCKED,
                "单个审批 option 必须非空且不超过 191 UTF-8 字节",
            )
        if raw in seen:
            raise SecurityPolicyError(
                InternalSecurityErrorCode.POLICY_BLOCKED,
                f"审批 options 包含重复项: {raw!r}",
            )
        seen.add(raw)
        normalized.append(raw)
    return tuple(normalized)


def _normalize_source(raw_source: str) -> ApprovalSource:
    key = str(raw_source).strip().lower()
    mapped = _SOURCE_NORMALIZE_MAP.get(key)
    if mapped is None:
        raise SecurityPolicyError(
            InternalSecurityErrorCode.POLICY_BLOCKED,
            f"非法的审批来源枚举: {raw_source!r}",
        )
    return ApprovalSource(mapped)


def _normalize_decision(raw_decision: str) -> ApprovalDecisionValue:
    key = str(raw_decision).strip().lower()
    mapped = _DECISION_NORMALIZE_MAP.get(key)
    if mapped is None:
        raise SecurityPolicyError(
            InternalSecurityErrorCode.POLICY_BLOCKED,
            f"非法的审批决策枚举: {raw_decision!r}",
        )
    return ApprovalDecisionValue(mapped)


class ApprovalGate:
    """F11 物理审批门控器：生命周期隔离、超时与断线故障闭锁、防重放及五步校验。"""

    def __init__(
        self,
        *,
        config: HubConfig,
        ledger: AuditLedgerProtocol | None = None,
        replay_guard: ReplayGuard | None = None,
        is_node_online: Callable[[str], bool] | None = None,
    ) -> None:
        self.config = config
        self.ledger = ledger
        self.replay_guard = replay_guard or ReplayGuard()
        self._is_node_online = is_node_online
        self._lock = threading.Lock()
        self._pending: dict[str, _PendingApproval] = {}
        self._resolved: dict[str, ApprovalResult] = {}

    def _write_audit(
        self,
        *,
        command: str,
        params: dict[str, Any],
        layer1: str,
        layer2: str,
        final: str,
        reason: str,
    ) -> str:
        if self.ledger is None:
            # 仅测试未装配外部账本时返回全零占位；正常配置均落盘返回真实 SHA-256
            return "0" * 64
        return self.ledger.append(
            command=command,
            params=params,
            layer1=layer1,
            layer2=layer2,
            final=final,
            reason=reason,
        )

    def _safe_consume_tokens(self, interaction_id: str, nonce_token: str) -> None:
        try:
            self.replay_guard.consume_interaction(interaction_id)
        except SecurityPolicyError:
            pass
        try:
            self.replay_guard.consume_nonce(nonce_token)
        except SecurityPolicyError:
            pass

    def _resolve_future_threadsafe(
        self, pending: _PendingApproval, result: ApprovalResult
    ) -> None:
        def _apply() -> None:
            if not pending.future.done():
                pending.future.set_result(result)

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is pending.loop:
            _apply()
        else:
            pending.loop.call_soon_threadsafe(_apply)

    def get_pending_ids(self, node_id: str | None = None) -> list[str]:
        """查询当前挂起中的 approval_id 列表。"""
        with self._lock:
            if node_id is None:
                return list(self._pending.keys())
            return [
                aid for aid, rec in self._pending.items() if rec.prompt.node_id == node_id
            ]

    def get_result(self, approval_id: str) -> ApprovalResult | None:
        """查询已结束审批的不可变终态结果。"""
        with self._lock:
            return self._resolved.get(approval_id)

    async def create_and_wait(
        self,
        *,
        node_id: str,
        bot_id: str,
        action: str,
        title: str,
        summary: str,
        risk_level: str,
        timeout_seconds: float | None = None,
        options: Sequence[str] | None = None,
        on_created: Callable[[ApprovalPendingPrompt], Awaitable[None]] | None = None,
    ) -> ApprovalResult:
        """发起物理审批请求并异步挂起等待结果；离线、超时或异常一律故障闭锁返回拒绝。"""
        raw_timeout = (
            timeout_seconds if timeout_seconds is not None else self.config.approval_timeout_s
        )
        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
            raise SecurityPolicyError(
                InternalSecurityErrorCode.INVALID_TIMEOUT,
                f"timeout_seconds 类型非法: {raw_timeout!r}",
                node_id=node_id,
            )
        effective_timeout = float(raw_timeout)
        if not math.isfinite(effective_timeout) or effective_timeout <= 0.0:
            raise SecurityPolicyError(
                InternalSecurityErrorCode.INVALID_TIMEOUT,
                f"timeout_seconds 必须为大于 0 的有限数值: {raw_timeout!r}",
                node_id=node_id,
            )

        validated_options = _validate_options(options)
        approval_id = str(uuid.uuid4())
        interaction_id = str(uuid.uuid4())
        nonce_token = secrets.token_hex(24)

        # 检查设备在线态：离线直接故障闭锁，不挂起等待
        if self._is_node_online is not None and not self._is_node_online(node_id):
            reason = f"device_offline: 设备 {node_id} 离线，物理审批即时故障闭锁拒绝"
            try:
                entry_hash = self._write_audit(
                    command="botbod_ask_approval",
                    params={
                        "approval_id": approval_id,
                        "interaction_id": interaction_id,
                        "node_id": node_id,
                        "bot_id": bot_id,
                        "action": action,
                        "risk_level": risk_level,
                        "decision": "cancelled",
                    },
                    layer1="block",
                    layer2="not_evaluated",
                    final="block",
                    reason=reason,
                )
            except AuditLedgerError:
                raise
            except Exception as exc:
                raise AuditLedgerError(f"离线闭锁写入审计账本失败: {exc}", node_id=node_id) from exc

            result = ApprovalResult(
                approved=False,
                decision=ApprovalDecisionValue.CANCELLED,
                approval_id=approval_id,
                interaction_id=interaction_id,
                source=ApprovalSource.TIMEOUT_FAIL_CLOSED,
                fail_closed=True,
                audit_entry_hash=entry_hash,
                node_id=node_id,
                reason=reason,
            )
            with self._lock:
                self._resolved[approval_id] = result
            return result

        ttl_seconds = min(300, max(5, math.ceil(effective_timeout)))
        expires_at_ms = int((time.time() + effective_timeout) * 1000)
        prompt = ApprovalPendingPrompt(
            approval_id=approval_id,
            interaction_id=interaction_id,
            nonce_token=nonce_token,
            node_id=node_id,
            bot_id=bot_id,
            action=action,
            title=title,
            summary=summary,
            risk_level=risk_level,
            ttl_seconds=ttl_seconds,
            expires_at_ms=expires_at_ms,
            options=validated_options,
        )

        loop = asyncio.get_running_loop()
        future: asyncio.Future[ApprovalResult] = loop.create_future()
        pending = _PendingApproval(prompt=prompt, future=future, loop=loop)

        with self._lock:
            self._pending[approval_id] = pending

        try:
            self._write_audit(
                command="botbod_ask_approval.pending",
                params={
                    "approval_id": approval_id,
                    "interaction_id": interaction_id,
                    "node_id": node_id,
                    "bot_id": bot_id,
                    "action": action,
                    "risk_level": risk_level,
                    "nonce_token": nonce_token,
                },
                layer1="confirm",
                layer2="allow",
                final="confirm",
                reason="发起物理确认审批等待",
            )
        except Exception as exc:
            with self._lock:
                self._pending.pop(approval_id, None)
            raise AuditLedgerError(f"审批发起写审计失败，触发闭锁: {exc}", node_id=node_id) from exc

        if on_created is not None:
            try:
                await on_created(prompt)
            except Exception as exc:
                close_reason = f"dispatch_failed: 下发审批弹窗失败 ({exc})"
                with self._lock:
                    existing = self._resolved.get(approval_id)
                    if existing is not None:
                        return existing
                    self._pending.pop(approval_id, None)
                    self._safe_consume_tokens(interaction_id, nonce_token)
                    try:
                        entry_hash = self._write_audit(
                            command="botbod_ask_approval",
                            params={
                                "approval_id": approval_id,
                                "interaction_id": interaction_id,
                                "node_id": node_id,
                                "bot_id": bot_id,
                                "action": action,
                                "decision": "cancelled",
                                "source": "timeout_fail_closed",
                            },
                            layer1="confirm",
                            layer2="allow",
                            final="block",
                            reason=close_reason,
                        )
                    except Exception:
                        entry_hash = "0" * 64
                    fail_result = ApprovalResult(
                        approved=False,
                        decision=ApprovalDecisionValue.CANCELLED,
                        approval_id=approval_id,
                        interaction_id=interaction_id,
                        source=ApprovalSource.TIMEOUT_FAIL_CLOSED,
                        fail_closed=True,
                        audit_entry_hash=entry_hash,
                        node_id=node_id,
                        reason=close_reason,
                    )
                    self._resolved[approval_id] = fail_result
                    if not future.done():
                        future.set_result(fail_result)
                    return fail_result

        try:
            return await asyncio.wait_for(asyncio.shield(future), timeout=effective_timeout)
        except TimeoutError:
            with self._lock:
                if approval_id in self._resolved:
                    return self._resolved[approval_id]
                self._pending.pop(approval_id, None)
                self._safe_consume_tokens(interaction_id, nonce_token)
                timeout_reason = "timeout_denied: 物理审批等待超时触发故障闭锁"
                entry_hash = self._write_audit(
                    command="botbod_ask_approval",
                    params={
                        "approval_id": approval_id,
                        "interaction_id": interaction_id,
                        "node_id": node_id,
                        "bot_id": bot_id,
                        "action": action,
                        "decision": "timeout",
                        "source": "timeout_fail_closed",
                    },
                    layer1="confirm",
                    layer2="allow",
                    final="block",
                    reason=timeout_reason,
                )
                timeout_result = ApprovalResult(
                    approved=False,
                    decision=ApprovalDecisionValue.TIMEOUT,
                    approval_id=approval_id,
                    interaction_id=interaction_id,
                    source=ApprovalSource.TIMEOUT_FAIL_CLOSED,
                    fail_closed=True,
                    audit_entry_hash=entry_hash,
                    node_id=node_id,
                    reason=timeout_reason,
                )
                self._resolved[approval_id] = timeout_result
                if not future.done():
                    future.set_result(timeout_result)
                return timeout_result
        except asyncio.CancelledError:
            with self._lock:
                if approval_id not in self._resolved:
                    self._pending.pop(approval_id, None)
                    self._safe_consume_tokens(interaction_id, nonce_token)
                    cancel_reason = "cancelled_fail_closed: 审批等待协程被取消触发故障闭锁"
                    try:
                        entry_hash = self._write_audit(
                            command="botbod_ask_approval",
                            params={
                                "approval_id": approval_id,
                                "interaction_id": interaction_id,
                                "node_id": node_id,
                                "decision": "cancelled",
                            },
                            layer1="confirm",
                            layer2="allow",
                            final="block",
                            reason=cancel_reason,
                        )
                    except Exception:
                        entry_hash = "0" * 64
                    self._resolved[approval_id] = ApprovalResult(
                        approved=False,
                        decision=ApprovalDecisionValue.CANCELLED,
                        approval_id=approval_id,
                        interaction_id=interaction_id,
                        source=ApprovalSource.TIMEOUT_FAIL_CLOSED,
                        fail_closed=True,
                        audit_entry_hash=entry_hash,
                        node_id=node_id,
                        reason=cancel_reason,
                    )
            raise

    def resolve(
        self,
        *,
        approval_id: str,
        node_id: str,
        decision: str,
        interaction_id: str,
        nonce_token: str,
        source: str,
        selected_option_index: int | None = None,
        selected_option_label: str | None = None,
    ) -> ApprovalAck:
        """五步原子核验设备回传的审批决策并唤醒挂起等待协程。"""
        with self._lock:
            pending = self._pending.get(approval_id)
            resolved = self._resolved.get(approval_id)

            # 第 1 步：存在性检查
            if pending is None and resolved is None:
                self._write_audit(
                    command="botbod_ask_approval.resolve",
                    params={"approval_id": approval_id, "node_id": node_id},
                    layer1="block",
                    layer2="not_evaluated",
                    final="block",
                    reason="收到未知 approval_id 的审批回传",
                )
                raise SecurityPolicyError(
                    InternalSecurityErrorCode.APPROVAL_NOT_FOUND,
                    f"未找到审批标识: {approval_id}",
                    node_id=node_id,
                )

            owner_node = pending.prompt.node_id if pending is not None else resolved.node_id  # type: ignore[union-attr]

            # 第 2 步：跨节点归属检查（绝不修改原挂起或已决记录状态）
            if owner_node != node_id:
                self._write_audit(
                    command="botbod_ask_approval.resolve",
                    params={
                        "approval_id": approval_id,
                        "node_id": node_id,
                        "expected_node_id": owner_node,
                    },
                    layer1="block",
                    layer2="block",
                    final="block",
                    reason=f"跨节点越权提交审批: {node_id} != {owner_node}",
                )
                raise SecurityPolicyError(
                    InternalSecurityErrorCode.APPROVAL_NODE_MISMATCH,
                    f"节点 {node_id} 无权代答属于 {owner_node} 的审批请求",
                    node_id=node_id,
                )

            # 第 3 步：终态重复提交检查（绝不篡改既有终态）
            if resolved is not None:
                self._write_audit(
                    command="botbod_ask_approval.resolve",
                    params={"approval_id": approval_id, "node_id": node_id},
                    layer1="block",
                    layer2="allow",
                    final="block",
                    reason=f"审批 {approval_id} 已处于终态 {resolved.decision}，拒绝重复修改",
                )
                raise SecurityPolicyError(
                    InternalSecurityErrorCode.APPROVAL_ALREADY_RESOLVED,
                    f"审批 {approval_id} 已处于终态 ({resolved.decision})，禁止重复裁决",
                    node_id=node_id,
                )

            assert pending is not None
            prompt = pending.prompt

            # 第 4 步：interaction_id 与 nonce_token 防重放与常量时间校验
            if not ReplayGuard.is_uuid4(interaction_id):
                raise SecurityPolicyError(
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    f"interaction_id 必须为合法 UUIDv4 格式: {interaction_id!r}",
                    node_id=node_id,
                )
            if interaction_id != prompt.interaction_id:
                if self.replay_guard.has_consumed_interaction(interaction_id):
                    raise SecurityPolicyError(
                        InternalSecurityErrorCode.REPLAY_DETECTED,
                        f"检测到已消费 interaction_id 重放提交: {interaction_id}",
                        node_id=node_id,
                    )
                raise SecurityPolicyError(
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    "回传 interaction_id 与挂起审批不匹配",
                    node_id=node_id,
                )

            if self.replay_guard.has_consumed_interaction(interaction_id):
                raise SecurityPolicyError(
                    InternalSecurityErrorCode.REPLAY_DETECTED,
                    f"interaction_id 已被消费，禁止重放: {interaction_id}",
                    node_id=node_id,
                )

            if not isinstance(nonce_token, str) or not hmac.compare_digest(
                nonce_token, prompt.nonce_token
            ):
                if self.replay_guard.has_consumed_nonce(str(nonce_token)):
                    raise SecurityPolicyError(
                        InternalSecurityErrorCode.REPLAY_DETECTED,
                        "检测到已消费 nonce_token 重放提交",
                        node_id=node_id,
                    )
                raise SecurityPolicyError(
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    "nonce_token 校验失败",
                    node_id=node_id,
                )

            # 第 5 步：枚举归一化、选项核验、消费一次性令牌、写审计、唤醒等待方
            norm_source = _normalize_source(source)
            norm_decision = _normalize_decision(decision)
            if (
                norm_source == ApprovalSource.TIMEOUT_FAIL_CLOSED
                and norm_decision == ApprovalDecisionValue.APPROVE
            ):
                raise SecurityPolicyError(
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    "timeout_fail_closed 来源禁止提交 approve 决策",
                    node_id=node_id,
                )

            final_option_index = selected_option_index
            final_option_label = selected_option_label
            if prompt.options is None:
                if final_option_index is not None or final_option_label is not None:
                    raise SecurityPolicyError(
                        InternalSecurityErrorCode.POLICY_BLOCKED,
                        "非多选项审批禁止提交选项索引或选项标签",
                        node_id=node_id,
                    )
            else:
                if final_option_index is None and final_option_label is not None:
                    if final_option_label not in prompt.options:
                        raise SecurityPolicyError(
                            InternalSecurityErrorCode.POLICY_BLOCKED,
                            f"未知审批选项标签: {final_option_label!r}",
                            node_id=node_id,
                        )
                    final_option_index = prompt.options.index(final_option_label)
                if norm_decision == ApprovalDecisionValue.APPROVE and final_option_index is None:
                    raise SecurityPolicyError(
                        InternalSecurityErrorCode.POLICY_BLOCKED,
                        "多选项审批同意时必须提供合法选项索引",
                        node_id=node_id,
                    )
                if final_option_index is not None:
                    if isinstance(final_option_index, bool) or not isinstance(
                        final_option_index, int
                    ):
                        raise SecurityPolicyError(
                            InternalSecurityErrorCode.POLICY_BLOCKED,
                            f"审批选项索引类型非法: {final_option_index!r}",
                            node_id=node_id,
                        )
                    if not (0 <= final_option_index < len(prompt.options)):
                        raise SecurityPolicyError(
                            InternalSecurityErrorCode.POLICY_BLOCKED,
                            f"审批选项索引越界: {final_option_index!r}",
                            node_id=node_id,
                        )
                    expected_label = prompt.options[final_option_index]
                    if final_option_label is not None and final_option_label != expected_label:
                        raise SecurityPolicyError(
                            InternalSecurityErrorCode.POLICY_BLOCKED,
                            f"选项标签与索引 {final_option_index} 不一致",
                            node_id=node_id,
                        )
                    final_option_label = expected_label

            # 消费一次性令牌
            self.replay_guard.consume_interaction(interaction_id)
            self.replay_guard.consume_nonce(nonce_token)

            is_approved = norm_decision == ApprovalDecisionValue.APPROVE
            is_fail_closed = (
                norm_decision == ApprovalDecisionValue.TIMEOUT
                or norm_source == ApprovalSource.TIMEOUT_FAIL_CLOSED
            )
            audit_final = "allow" if is_approved else "block"
            audit_reason = (
                f"物理审批裁决={norm_decision} 来源={norm_source}"
                + (
                    f" 选项=[{final_option_index}:{final_option_label}]"
                    if final_option_index is not None
                    else ""
                )
            )

            try:
                entry_hash = self._write_audit(
                    command="botbod_ask_approval",
                    params={
                        "approval_id": approval_id,
                        "interaction_id": interaction_id,
                        "nonce_token": nonce_token,
                        "node_id": node_id,
                        "bot_id": prompt.bot_id,
                        "action": prompt.action,
                        "decision": str(norm_decision),
                        "source": str(norm_source),
                        "selected_option_index": final_option_index,
                        "selected_option_label": final_option_label,
                    },
                    layer1="confirm",
                    layer2="allow",
                    final=audit_final,
                    reason=audit_reason,
                )
            except Exception as exc:
                # 审计落盘失败：强制按故障闭锁终结等待方并抛出 AUDIT_LEDGER_FAILURE
                self._pending.pop(approval_id, None)
                fail_result = ApprovalResult(
                    approved=False,
                    decision=ApprovalDecisionValue.CANCELLED,
                    approval_id=approval_id,
                    interaction_id=interaction_id,
                    source=ApprovalSource.TIMEOUT_FAIL_CLOSED,
                    fail_closed=True,
                    audit_entry_hash="0" * 64,
                    node_id=node_id,
                    reason=f"审计账本写入失败触发故障闭锁: {exc}",
                )
                self._resolved[approval_id] = fail_result
                self._resolve_future_threadsafe(pending, fail_result)
                raise AuditLedgerError(f"审批裁决写入审计账本失败: {exc}", node_id=node_id) from exc

            result = ApprovalResult(
                approved=is_approved,
                decision=norm_decision,
                approval_id=approval_id,
                interaction_id=interaction_id,
                source=norm_source,
                fail_closed=is_fail_closed,
                audit_entry_hash=entry_hash,
                node_id=node_id,
                selected_option_index=final_option_index,
                selected_option_label=final_option_label,
                reason=audit_reason,
            )

            self._pending.pop(approval_id, None)
            self._resolved[approval_id] = result
            self._resolve_future_threadsafe(pending, result)

            return ApprovalAck(
                accepted=True,
                approval_id=approval_id,
                node_id=node_id,
                decision=norm_decision,
                selected_option_index=final_option_index,
                selected_option_label=final_option_label,
                audit_entry_hash=entry_hash,
            )

    def fail_close_node(self, node_id: str, *, reason: str = "device_disconnected") -> list[str]:
        """当设备断线或异常时，原子闭锁该节点全部挂起中的物理审批请求。"""
        closed_ids: list[str] = []
        with self._lock:
            targets = [
                (aid, rec)
                for aid, rec in self._pending.items()
                if rec.prompt.node_id == node_id
            ]
            for approval_id, pending in targets:
                self._pending.pop(approval_id, None)
                prompt = pending.prompt
                self._safe_consume_tokens(prompt.interaction_id, prompt.nonce_token)
                close_reason = f"{reason}: 节点 {node_id} 故障闭锁终止审批"
                try:
                    entry_hash = self._write_audit(
                        command="botbod_ask_approval",
                        params={
                            "approval_id": approval_id,
                            "interaction_id": prompt.interaction_id,
                            "node_id": node_id,
                            "bot_id": prompt.bot_id,
                            "action": prompt.action,
                            "decision": "cancelled",
                            "source": "timeout_fail_closed",
                        },
                        layer1="confirm",
                        layer2="allow",
                        final="block",
                        reason=close_reason,
                    )
                except Exception:
                    entry_hash = "0" * 64

                result = ApprovalResult(
                    approved=False,
                    decision=ApprovalDecisionValue.CANCELLED,
                    approval_id=approval_id,
                    interaction_id=prompt.interaction_id,
                    source=ApprovalSource.TIMEOUT_FAIL_CLOSED,
                    fail_closed=True,
                    audit_entry_hash=entry_hash,
                    node_id=node_id,
                    reason=close_reason,
                )
                self._resolved[approval_id] = result
                self._resolve_future_threadsafe(pending, result)
                closed_ids.append(approval_id)
        return closed_ids
