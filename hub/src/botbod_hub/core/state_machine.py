"""BotBod 统一 8 态终端状态机与多 Bot 上下文隔离守卫。"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from botbod_hub.core.errors import CoreError, CoreErrorCode
from botbod_hub.core.models import OfflineQueueState, TerminalState


def _now_ms() -> int:
    return int(time.time() * 1000)


_STATE_ALIAS_MAP: dict[str, TerminalState] = {
    "idle": TerminalState.IDLE,
    "online": TerminalState.IDLE,
    "completed": TerminalState.IDLE,
    "cancelled": TerminalState.IDLE,
    "canceled": TerminalState.IDLE,
    "listening": TerminalState.LISTENING,
    "capturing": TerminalState.LISTENING,
    "thinking": TerminalState.THINKING,
    "running": TerminalState.THINKING,
    "working": TerminalState.THINKING,
    "processing": TerminalState.THINKING,
    "planning": TerminalState.THINKING,
    "researching": TerminalState.THINKING,
    "executing": TerminalState.THINKING,
    "responding": TerminalState.RESPONDING,
    "generating": TerminalState.RESPONDING,
    "speaking": TerminalState.SPEAKING,
    "waiting_approval": TerminalState.WAITING_APPROVAL,
    "awaiting_approval": TerminalState.WAITING_APPROVAL,
    "error": TerminalState.ERROR,
    "failed": TerminalState.ERROR,
    "errored": TerminalState.ERROR,
    "offline": TerminalState.OFFLINE,
}

# 严格合法有向状态转移表
ALLOWED_TRANSITIONS: dict[TerminalState, frozenset[TerminalState]] = {
    TerminalState.OFFLINE: frozenset({TerminalState.IDLE}),
    TerminalState.IDLE: frozenset(
        {
            TerminalState.LISTENING,
            TerminalState.THINKING,
            TerminalState.RESPONDING,
            TerminalState.SPEAKING,
            TerminalState.WAITING_APPROVAL,
            TerminalState.ERROR,
            TerminalState.OFFLINE,
        }
    ),
    TerminalState.LISTENING: frozenset(
        {
            TerminalState.IDLE,
            TerminalState.THINKING,
            TerminalState.WAITING_APPROVAL,
            TerminalState.ERROR,
            TerminalState.OFFLINE,
        }
    ),
    TerminalState.THINKING: frozenset(
        {
            TerminalState.RESPONDING,
            TerminalState.SPEAKING,
            TerminalState.WAITING_APPROVAL,
            TerminalState.ERROR,
            TerminalState.IDLE,
            TerminalState.OFFLINE,
        }
    ),
    TerminalState.RESPONDING: frozenset(
        {
            TerminalState.SPEAKING,
            TerminalState.WAITING_APPROVAL,
            TerminalState.ERROR,
            TerminalState.IDLE,
            TerminalState.OFFLINE,
        }
    ),
    TerminalState.SPEAKING: frozenset(
        {
            TerminalState.IDLE,
            TerminalState.WAITING_APPROVAL,
            TerminalState.ERROR,
            TerminalState.OFFLINE,
        }
    ),
    TerminalState.WAITING_APPROVAL: frozenset(
        {
            TerminalState.THINKING,
            TerminalState.RESPONDING,
            TerminalState.SPEAKING,
            TerminalState.ERROR,
            TerminalState.IDLE,
            TerminalState.OFFLINE,
        }
    ),
    TerminalState.ERROR: frozenset({TerminalState.IDLE, TerminalState.OFFLINE}),
}


def normalize_terminal_state(raw_state: TerminalState | str) -> TerminalState:
    """将跨协议、历史别名或大小写状态标识统一归一为小写 8 态 TerminalState。"""
    if isinstance(raw_state, TerminalState):
        return raw_state
    key = str(raw_state).strip().lower()
    mapped = _STATE_ALIAS_MAP.get(key)
    if mapped is None:
        raise CoreError(
            CoreErrorCode.INVALID_STATE_TRANSITION,
            f"未知终端状态标识: {raw_state!r}",
        )
    return mapped


@dataclass(frozen=True, slots=True)
class StateTransitionRecord:
    """单次合法状态跃迁的不可变观测记录。"""

    node_id: str
    bot_id: str | None
    from_state: TerminalState
    to_state: TerminalState
    reason: str
    turn_id: str | None = None
    task_id: str | None = None
    approval_id: str | None = None
    queue_status: OfflineQueueState | None = None
    ts_ms: int = field(default_factory=_now_ms)


@dataclass(frozen=True, slots=True)
class BotTurnContextSnapshot:
    """(node_id, bot_id) 隔离上下文只读快照。"""

    node_id: str
    bot_id: str
    state: TerminalState
    active_turn_id: str | None
    active_task_id: str | None
    pending_approvals: tuple[str, ...]
    queue_status: OfflineQueueState | None
    last_error: str | None
    updated_at_ms: int


@dataclass
class _MutableBotContext:
    state: TerminalState = TerminalState.IDLE
    active_turn_id: str | None = None
    active_task_id: str | None = None
    pending_approvals: set[str] = field(default_factory=set)
    cancelled_turns: set[str] = field(default_factory=set)
    queue_status: OfflineQueueState | None = None
    last_error: str | None = None
    updated_at_ms: int = field(default_factory=_now_ms)

    def to_snapshot(self, node_id: str, bot_id: str) -> BotTurnContextSnapshot:
        return BotTurnContextSnapshot(
            node_id=node_id,
            bot_id=bot_id,
            state=self.state,
            active_turn_id=self.active_turn_id,
            active_task_id=self.active_task_id,
            pending_approvals=tuple(sorted(self.pending_approvals)),
            queue_status=self.queue_status,
            last_error=self.last_error,
            updated_at_ms=self.updated_at_ms,
        )


class TerminalStateMachine:
    """设备维度与 (node_id, bot_id) 上下文维度双隔离的 8 态状态机。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._device_states: dict[str, TerminalState] = {}
        self._active_bots: dict[str, str] = {}
        self._contexts: dict[tuple[str, str], _MutableBotContext] = {}
        self._approval_owners: dict[str, tuple[str, str]] = {}

    def _get_or_create_context(self, node_id: str, bot_id: str) -> _MutableBotContext:
        key = (node_id, bot_id)
        ctx = self._contexts.get(key)
        if ctx is None:
            dev_state = self._device_states.get(node_id, TerminalState.OFFLINE)
            initial = (
                TerminalState.OFFLINE
                if dev_state == TerminalState.OFFLINE
                else TerminalState.IDLE
            )
            ctx = _MutableBotContext(state=initial)
            self._contexts[key] = ctx
        return ctx

    def _sync_device_state(self, node_id: str, bot_id: str, state: TerminalState) -> None:
        if state == TerminalState.OFFLINE:
            self._device_states[node_id] = TerminalState.OFFLINE
            return
        active_bot = self._active_bots.get(node_id)
        if active_bot is None or active_bot == bot_id:
            self._device_states[node_id] = state
        elif self._device_states.get(node_id) == TerminalState.OFFLINE:
            self._device_states[node_id] = TerminalState.IDLE

    def mark_online(
        self,
        node_id: str,
        *,
        active_bot_id: str | None = None,
        reason: str = "device_registered",
    ) -> StateTransitionRecord:
        """设备上线或重连注册：由 offline 跃迁为 idle，并唤醒相关上下文至 idle。"""
        with self._lock:
            prev = self._device_states.get(node_id, TerminalState.OFFLINE)
            self._device_states[node_id] = TerminalState.IDLE
            if active_bot_id:
                self._active_bots[node_id] = active_bot_id
            for (nid, _bid), ctx in self._contexts.items():
                if nid == node_id and ctx.state == TerminalState.OFFLINE:
                    ctx.state = TerminalState.IDLE
                    ctx.updated_at_ms = _now_ms()
            if active_bot_id:
                self._get_or_create_context(node_id, active_bot_id)
            return StateTransitionRecord(
                node_id=node_id,
                bot_id=active_bot_id,
                from_state=prev,
                to_state=TerminalState.IDLE,
                reason=reason,
            )

    def list_pending_approvals_for_node(self, node_id: str) -> list[tuple[str, str]]:
        """只读快照指定节点上所有尚未终结的审批及其归属 Bot（供离线闭锁事件通知使用）。"""
        with self._lock:
            return [
                (aid, owner_bot)
                for aid, (owner_node, owner_bot) in self._approval_owners.items()
                if owner_node == node_id
            ]

    def mark_offline(
        self,
        node_id: str,
        *,
        reason: str = "disconnected",
    ) -> list[StateTransitionRecord]:
        """设备离线或注销：将设备与全部下属上下文切为 offline，清理挂起审批所有权。"""
        records: list[StateTransitionRecord] = []
        with self._lock:
            prev_dev = self._device_states.get(node_id, TerminalState.OFFLINE)
            self._device_states[node_id] = TerminalState.OFFLINE
            for (nid, bid), ctx in self._contexts.items():
                if nid != node_id:
                    continue
                if ctx.state != TerminalState.OFFLINE:
                    from_st = ctx.state
                    ctx.state = TerminalState.OFFLINE
                    ctx.active_turn_id = None
                    ctx.active_task_id = None
                    ctx.pending_approvals.clear()
                    ctx.updated_at_ms = _now_ms()
                    records.append(
                        StateTransitionRecord(
                            node_id=node_id,
                            bot_id=bid,
                            from_state=from_st,
                            to_state=TerminalState.OFFLINE,
                            reason=reason,
                        )
                    )
            for aid, (owner_node, _owner_bot) in list(self._approval_owners.items()):
                if owner_node == node_id:
                    self._approval_owners.pop(aid, None)
            if not records and prev_dev != TerminalState.OFFLINE:
                records.append(
                    StateTransitionRecord(
                        node_id=node_id,
                        bot_id=self._active_bots.get(node_id),
                        from_state=prev_dev,
                        to_state=TerminalState.OFFLINE,
                        reason=reason,
                    )
                )
            return records

    def set_active_bot(self, node_id: str, bot_id: str) -> None:
        """更新设备当前激活 Bot 游标（绝不清理或破坏其他 Bot 上下文的挂起状态）。"""
        with self._lock:
            self._active_bots[node_id] = bot_id
            ctx = self._get_or_create_context(node_id, bot_id)
            if self._device_states.get(node_id) != TerminalState.OFFLINE:
                self._device_states[node_id] = ctx.state

    def get_active_bot(self, node_id: str) -> str | None:
        """查询设备当前激活的 Bot 标识。"""
        with self._lock:
            return self._active_bots.get(node_id)

    def get_state(self, node_id: str, bot_id: str | None = None) -> TerminalState:
        """查询指定设备或 (node_id, bot_id) 上下文当前终端状态。"""
        with self._lock:
            if bot_id is not None:
                ctx = self._contexts.get((node_id, bot_id))
                if ctx is not None:
                    return ctx.state
            return self._device_states.get(node_id, TerminalState.OFFLINE)

    def get_context(self, node_id: str, bot_id: str) -> BotTurnContextSnapshot:
        """获取指定 (node_id, bot_id) 上下文的只读快照。"""
        with self._lock:
            ctx = self._get_or_create_context(node_id, bot_id)
            return ctx.to_snapshot(node_id, bot_id)

    def has_pending_approval(
        self,
        node_id: str,
        *,
        approval_id: str | None = None,
        bot_id: str | None = None,
    ) -> bool:
        """检查设备或指定 Bot 是否存在匹配挂起审批。"""
        with self._lock:
            if approval_id is not None:
                owner = self._approval_owners.get(approval_id)
                if owner is None:
                    return False
                if owner[0] != node_id:
                    return False
                return True if bot_id is None else owner[1] == bot_id
            for (nid, bid), ctx in self._contexts.items():
                if nid == node_id and (bot_id is None or bid == bot_id) and ctx.pending_approvals:
                    return True
            return False

    def get_approval_owner(self, approval_id: str) -> tuple[str, str] | None:
        """反查挂起审批所属的 (node_id, bot_id) 上下文。"""
        with self._lock:
            return self._approval_owners.get(approval_id)

    def is_turn_cancelled(self, node_id: str, bot_id: str, turn_id: str) -> bool:
        """检查指定回合是否已在本地被取消。"""
        with self._lock:
            ctx = self._contexts.get((node_id, bot_id))
            return turn_id in ctx.cancelled_turns if ctx is not None else False

    def transition(
        self,
        node_id: str,
        bot_id: str,
        target_state: TerminalState | str,
        *,
        reason: str = "",
        turn_id: str | None = None,
        task_id: str | None = None,
        approval_id: str | None = None,
        queue_status: OfflineQueueState | None = None,
        allow_same: bool = False,
        force: bool = False,
    ) -> StateTransitionRecord:
        """执行严格带守卫校验的状态转移，不合法边立即抛出 INVALID_STATE_TRANSITION。"""
        target = normalize_terminal_state(target_state)
        with self._lock:
            dev_state = self._device_states.get(node_id, TerminalState.OFFLINE)
            if dev_state == TerminalState.OFFLINE and target != TerminalState.OFFLINE:
                raise CoreError(
                    CoreErrorCode.DEVICE_OFFLINE,
                    f"设备 {node_id} 当前离线，拒绝跃迁至 {target}",
                    node_id=node_id,
                    bot_id=bot_id,
                )

            ctx = self._get_or_create_context(node_id, bot_id)
            current = ctx.state

            if current == target:
                if not allow_same and not force:
                    raise CoreError(
                        CoreErrorCode.INVALID_STATE_TRANSITION,
                        f"非法同态跃迁: ({node_id}, {bot_id}) 已处于 {current}",
                        node_id=node_id,
                        bot_id=bot_id,
                    )
            elif not force:
                allowed = ALLOWED_TRANSITIONS.get(current, frozenset())
                if target not in allowed:
                    raise CoreError(
                        CoreErrorCode.INVALID_STATE_TRANSITION,
                        f"非法状态跃迁: ({node_id}, {bot_id}) 不允许 {current} -> {target}",
                        node_id=node_id,
                        bot_id=bot_id,
                    )

            ctx.state = target
            if turn_id is not None:
                ctx.active_turn_id = turn_id
            if task_id is not None:
                ctx.active_task_id = task_id
            if queue_status is not None:
                ctx.queue_status = queue_status
            if target == TerminalState.IDLE:
                ctx.active_turn_id = None
                ctx.active_task_id = None
                ctx.last_error = None
            ctx.updated_at_ms = _now_ms()
            self._sync_device_state(node_id, bot_id, target)

            return StateTransitionRecord(
                node_id=node_id,
                bot_id=bot_id,
                from_state=current,
                to_state=target,
                reason=reason,
                turn_id=turn_id,
                task_id=task_id,
                approval_id=approval_id,
                queue_status=ctx.queue_status,
            )

    def reset_cancelled_turn(self, node_id: str, bot_id: str, turn_id: str) -> None:
        """显式清理指定回合的已取消标记（仅在明确重开同标识回合时使用）。"""
        with self._lock:
            ctx = self._contexts.get((node_id, bot_id))
            if ctx is not None:
                ctx.cancelled_turns.discard(turn_id)

    def begin_turn(
        self,
        node_id: str,
        bot_id: str,
        turn_id: str,
        *,
        offline_queued: bool = False,
    ) -> StateTransitionRecord:
        """开启一轮交互：若同 turn_id 已被显式取消则保留取消标记并拒绝进入 listening。"""
        with self._lock:
            ctx = self._get_or_create_context(node_id, bot_id)
            if turn_id in ctx.cancelled_turns:
                return StateTransitionRecord(
                    node_id=node_id,
                    bot_id=bot_id,
                    from_state=ctx.state,
                    to_state=ctx.state,
                    reason="turn_already_cancelled",
                    turn_id=turn_id,
                    queue_status=None,
                )
            if ctx.state in {
                TerminalState.LISTENING,
                TerminalState.THINKING,
                TerminalState.SPEAKING,
                TerminalState.RESPONDING,
                TerminalState.ERROR,
            }:
                self.transition(
                    node_id,
                    bot_id,
                    TerminalState.IDLE,
                    reason="new_turn_preempt",
                    allow_same=True,
                )
            q_state = OfflineQueueState.OFFLINE_QUEUED if offline_queued else None
            ctx.queue_status = q_state
            return self.transition(
                node_id,
                bot_id,
                TerminalState.LISTENING,
                reason="offline_queued_turn_start" if offline_queued else "turn_start",
                turn_id=turn_id,
                queue_status=q_state,
            )

    def mark_turn_dispatched(
        self,
        node_id: str,
        bot_id: str,
        turn_id: str,
        task_id: str,
    ) -> StateTransitionRecord | None:
        """在确认未取消后派发适配器，跃迁为 thinking 并推进 OFFLINE_QUEUED -> DISPATCHED。"""
        with self._lock:
            ctx = self._get_or_create_context(node_id, bot_id)
            if turn_id in ctx.cancelled_turns:
                return None
            next_q = (
                OfflineQueueState.DISPATCHED
                if ctx.queue_status == OfflineQueueState.OFFLINE_QUEUED
                else ctx.queue_status
            )
            return self.transition(
                node_id,
                bot_id,
                TerminalState.THINKING,
                reason="turn_dispatched",
                turn_id=turn_id,
                task_id=task_id,
                queue_status=next_q,
                allow_same=True,
            )

    def cancel_turn(
        self,
        node_id: str,
        bot_id: str,
        turn_id: str,
        *,
        reason: str = "user_interrupt",
    ) -> tuple[bool, StateTransitionRecord]:
        """取消进行中的回合。返回 (是否已派发需取消远端任务, 状态跃迁记录)。"""
        with self._lock:
            ctx = self._get_or_create_context(node_id, bot_id)
            ctx.cancelled_turns.add(turn_id)
            prev_state = ctx.state
            had_task = ctx.active_task_id is not None or prev_state in {
                TerminalState.THINKING,
                TerminalState.RESPONDING,
                TerminalState.SPEAKING,
                TerminalState.WAITING_APPROVAL,
            }
            if prev_state == TerminalState.LISTENING:
                had_task = False
            rec = self.transition(
                node_id,
                bot_id,
                TerminalState.IDLE,
                reason=reason,
                turn_id=turn_id,
                allow_same=True,
            )
            return had_task, rec

    def register_approval(
        self,
        node_id: str,
        bot_id: str,
        approval_id: str,
        *,
        turn_id: str | None = None,
        task_id: str | None = None,
    ) -> StateTransitionRecord:
        """发起物理审批请求：登记归属上下文并将该 (node_id, bot_id) 推入 waiting_approval。"""
        with self._lock:
            ctx = self._get_or_create_context(node_id, bot_id)
            ctx.pending_approvals.add(approval_id)
            self._approval_owners[approval_id] = (node_id, bot_id)
            return self.transition(
                node_id,
                bot_id,
                TerminalState.WAITING_APPROVAL,
                reason="approval_requested",
                turn_id=turn_id or ctx.active_turn_id,
                task_id=task_id or ctx.active_task_id,
                approval_id=approval_id,
                allow_same=True,
            )

    def resolve_approval(
        self,
        node_id: str,
        approval_id: str,
        *,
        decision: str,
    ) -> tuple[str, StateTransitionRecord]:
        """审批裁决状态推进；idle 态无匹配挂起审批时严厉拒绝并保持状态不变。"""
        with self._lock:
            owner = self._approval_owners.get(approval_id)
            if owner is None:
                raise CoreError(
                    CoreErrorCode.INVALID_STATE_TRANSITION,
                    f"设备 {node_id} 不存在挂起审批 {approval_id}，拒绝非法状态推进",
                    node_id=node_id,
                )
            owner_node, owner_bot = owner
            if owner_node != node_id:
                raise CoreError(
                    CoreErrorCode.INVALID_STATE_TRANSITION,
                    f"审批 {approval_id} 不属于设备 {node_id}",
                    node_id=node_id,
                    bot_id=owner_bot,
                )

            ctx = self._get_or_create_context(owner_node, owner_bot)
            if ctx.state != TerminalState.WAITING_APPROVAL:
                raise CoreError(
                    CoreErrorCode.INVALID_STATE_TRANSITION,
                    f"上下文 ({owner_node}, {owner_bot}) 当前为 {ctx.state}，禁止终结审批",
                    node_id=owner_node,
                    bot_id=owner_bot,
                )

            self._approval_owners.pop(approval_id, None)
            ctx.pending_approvals.discard(approval_id)

            norm_decision = str(decision).strip().lower()
            if ctx.pending_approvals:
                rec = StateTransitionRecord(
                    node_id=owner_node,
                    bot_id=owner_bot,
                    from_state=ctx.state,
                    to_state=ctx.state,
                    reason=f"approval_{norm_decision}_remaining_pending",
                    approval_id=approval_id,
                )
                return owner_bot, rec

            target = (
                TerminalState.THINKING
                if norm_decision in {"approve", "approved"}
                else TerminalState.IDLE
            )
            rec = self.transition(
                owner_node,
                owner_bot,
                target,
                reason=f"approval_{norm_decision}",
                approval_id=approval_id,
            )
            return owner_bot, rec

    def reject_orphan_turn_end(self, node_id: str, bot_id: str, turn_id: str) -> None:
        """在 idle 态收到孤立 turn.end 时拒绝推进并维持 idle。"""
        with self._lock:
            ctx = self._get_or_create_context(node_id, bot_id)
            if ctx.state == TerminalState.IDLE and ctx.active_turn_id != turn_id:
                raise CoreError(
                    CoreErrorCode.INVALID_STATE_TRANSITION,
                    f"idle 态拒绝孤立 turn.end (turn_id={turn_id})",
                    node_id=node_id,
                    bot_id=bot_id,
                )

    def fail_and_recover(
        self,
        node_id: str,
        bot_id: str,
        *,
        error_message: str,
        turn_id: str | None = None,
        task_id: str | None = None,
    ) -> list[StateTransitionRecord]:
        """异常进入 error 态后立即平滑复位 idle，保证终端不卡死在错误态。"""
        records: list[StateTransitionRecord] = []
        with self._lock:
            dev_state = self._device_states.get(node_id, TerminalState.OFFLINE)
            if dev_state == TerminalState.OFFLINE:
                return records
            ctx = self._get_or_create_context(node_id, bot_id)
            if ctx.state == TerminalState.OFFLINE:
                return records
            ctx.last_error = error_message[:512]
            if ctx.queue_status == OfflineQueueState.OFFLINE_QUEUED:
                ctx.queue_status = OfflineQueueState.FAILED
            err_rec = self.transition(
                node_id,
                bot_id,
                TerminalState.ERROR,
                reason=error_message[:256] or "adapter_error",
                turn_id=turn_id,
                task_id=task_id,
                allow_same=True,
            )
            records.append(err_rec)
            rec_rec = self.transition(
                node_id,
                bot_id,
                TerminalState.IDLE,
                reason="error_recovered_to_idle",
                turn_id=turn_id,
                task_id=task_id,
            )
            records.append(rec_rec)
            return records

    def interrupt_speaking(
        self,
        node_id: str,
        *,
        bot_id: str | None = None,
        reason: str = "speaking_interrupted",
    ) -> list[StateTransitionRecord]:
        """打断播报：将正在 speaking 或 responding 的上下文立即归零至 idle。"""
        records: list[StateTransitionRecord] = []
        with self._lock:
            for (nid, bid), ctx in list(self._contexts.items()):
                if nid != node_id:
                    continue
                if bot_id is not None and bid != bot_id:
                    continue
                if ctx.state in {TerminalState.SPEAKING, TerminalState.RESPONDING}:
                    records.append(
                        self.transition(
                            nid,
                            bid,
                            TerminalState.IDLE,
                            reason=reason,
                            turn_id=ctx.active_turn_id,
                            task_id=ctx.active_task_id,
                        )
                    )
            return records


__all__ = [
    "ALLOWED_TRANSITIONS",
    "BotTurnContextSnapshot",
    "OfflineQueueState",
    "StateTransitionRecord",
    "TerminalState",
    "TerminalStateMachine",
    "normalize_terminal_state",
]
