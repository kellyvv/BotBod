"""8 态统一终端状态机不变量、非法边拦截与多 Bot 上下文隔离单元测试。"""

from __future__ import annotations

import pytest

from botbod_hub.core import (
    CoreError,
    CoreErrorCode,
    OfflineQueueState,
    TerminalState,
    TerminalStateMachine,
)


def test_state_machine_full_lifecycle_to_idle() -> None:
    """TC-F15-L1-04：完整经历上线、监听、思考、待审批、播报至回归 idle。"""
    sm = TerminalStateMachine()
    node = "node-sm-01"
    bot = "grok-bot"

    sm.mark_online(node, active_bot_id=bot)
    assert sm.get_state(node, bot) == TerminalState.IDLE

    sm.begin_turn(node, bot, "turn-1")
    assert sm.get_state(node, bot) == TerminalState.LISTENING

    sm.mark_turn_dispatched(node, bot, "turn-1", "task-1")
    assert sm.get_state(node, bot) == TerminalState.THINKING

    sm.register_approval(node, bot, "apr-1")
    assert sm.get_state(node, bot) == TerminalState.WAITING_APPROVAL

    owner_bot, rec = sm.resolve_approval(node, "apr-1", decision="approve")
    assert owner_bot == bot
    assert rec.to_state == TerminalState.THINKING

    sm.transition(node, bot, TerminalState.RESPONDING, reason="text_delta")
    sm.transition(node, bot, TerminalState.SPEAKING, reason="tts_audio")
    sm.transition(node, bot, TerminalState.IDLE, reason="task_done")
    assert sm.get_state(node, bot) == TerminalState.IDLE


def test_offline_queued_replay_transitions_and_short_press_cancel() -> None:
    """TC-F15-L1-05 & TC-F15-L2-02：离线队列状态标记与 listening 短按取消零派发。"""
    sm = TerminalStateMachine()
    node = "node-sm-02"
    bot = "grok-bot"
    sm.mark_online(node, active_bot_id=bot)

    # 离线队列补传：OFFLINE_QUEUED -> DISPATCHED
    r1 = sm.begin_turn(node, bot, "turn-offline", offline_queued=True)
    assert r1.queue_status == OfflineQueueState.OFFLINE_QUEUED
    r2 = sm.mark_turn_dispatched(node, bot, "turn-offline", "task-off-1")
    assert r2 is not None
    assert r2.queue_status == OfflineQueueState.DISPATCHED
    assert r2.to_state == TerminalState.THINKING

    sm.transition(node, bot, TerminalState.IDLE, reason="done")

    # listening 短按取消直回 idle，且标记禁止派发
    sm.begin_turn(node, bot, "turn-cancel")
    assert sm.get_state(node, bot) == TerminalState.LISTENING
    dispatched, rec = sm.cancel_turn(node, bot, "turn-cancel")
    assert dispatched is False
    assert rec.to_state == TerminalState.IDLE
    assert sm.is_turn_cancelled(node, bot, "turn-cancel") is True
    assert sm.mark_turn_dispatched(node, bot, "turn-cancel", "task-should-skip") is None


def test_error_recovery_and_speaking_interrupt() -> None:
    """TC-F15-L2-03 & TC-F15-L2-04：异常进 error 后自愈回 idle；speaking 打断立即归零。"""
    sm = TerminalStateMachine()
    node = "node-sm-03"
    bot = "grok-bot"
    sm.mark_online(node, active_bot_id=bot)
    sm.begin_turn(node, bot, "turn-err")
    sm.mark_turn_dispatched(node, bot, "turn-err", "task-err")

    recs = sm.fail_and_recover(node, bot, error_message="UPSTREAM_TIMEOUT")
    assert [r.to_state for r in recs] == [TerminalState.ERROR, TerminalState.IDLE]
    assert sm.get_state(node, bot) == TerminalState.IDLE

    sm.transition(node, bot, TerminalState.SPEAKING, reason="tts_playing")
    interrupted = sm.interrupt_speaking(node, bot_id=bot)
    assert len(interrupted) == 1
    assert interrupted[0].to_state == TerminalState.IDLE
    assert sm.get_state(node, bot) == TerminalState.IDLE


def test_idle_rejects_invalid_approval_and_orphan_turn_end() -> None:
    """TC-F15-L2-05：idle 态拒收无挂起审批推进与孤立 turn.end，状态不被污染。"""
    sm = TerminalStateMachine()
    node = "node-sm-04"
    bot = "grok-bot"
    sm.mark_online(node, active_bot_id=bot)

    with pytest.raises(CoreError) as exc_apr:
        sm.resolve_approval(node, "missing-approval", decision="approve")
    assert exc_apr.value.code == CoreErrorCode.INVALID_STATE_TRANSITION
    assert sm.get_state(node, bot) == TerminalState.IDLE

    with pytest.raises(CoreError) as exc_end:
        sm.reject_orphan_turn_end(node, bot, "orphan-turn-id")
    assert exc_end.value.code == CoreErrorCode.INVALID_STATE_TRANSITION
    assert sm.get_state(node, bot) == TerminalState.IDLE

    with pytest.raises(CoreError) as exc_edge:
        sm.transition(node, bot, TerminalState.IDLE)
    assert exc_edge.value.code == CoreErrorCode.INVALID_STATE_TRANSITION


def test_dual_dimension_isolation_when_switching_bots_during_pending_approval() -> None:
    """TC-L3-10 核心：旧 Bot 挂起审批期间切换至新 Bot，两上下文独立流转且审批准确归属旧 Bot。"""
    sm = TerminalStateMachine()
    node = "node-sm-05"
    sm.mark_online(node, active_bot_id="grok-bot")

    sm.register_approval(node, "grok-bot", "apr-grok-1")
    assert sm.get_state(node, "grok-bot") == TerminalState.WAITING_APPROVAL

    # 切至 openai-dots
    sm.set_active_bot(node, "openai-dots")
    assert sm.get_state(node, "openai-dots") == TerminalState.IDLE
    assert sm.get_state(node, "grok-bot") == TerminalState.WAITING_APPROVAL

    # openai-dots 独立完成一轮对话
    sm.begin_turn(node, "openai-dots", "turn-dots")
    sm.mark_turn_dispatched(node, "openai-dots", "turn-dots", "task-dots")
    sm.transition(node, "openai-dots", TerminalState.IDLE, reason="done")
    assert sm.get_state(node, "openai-dots") == TerminalState.IDLE
    assert sm.get_state(node, "grok-bot") == TerminalState.WAITING_APPROVAL

    # 回传旧审批，精确推回 grok-bot
    owner_bot, rec = sm.resolve_approval(node, "apr-grok-1", decision="approve")
    assert owner_bot == "grok-bot"
    assert rec.to_state == TerminalState.THINKING
    assert sm.get_state(node, "openai-dots") == TerminalState.IDLE
