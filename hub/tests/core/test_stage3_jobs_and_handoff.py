"""BotBod 第三阶段持久任务引擎、三事实分存、专注计时、构建委托与跨端交接回归及一万轮压测。"""

from __future__ import annotations

import hashlib
import hmac
import random
from itertools import permutations
from pathlib import Path

import pytest

from botbod_hub.core.errors import CoreError, CoreErrorCode
from botbod_hub.core.identity import CompanionIdentityManager
from botbod_hub.core.jobs import (
    TERMINAL_JOB_STATUSES,
    FocusSessionStatus,
    JobManager,
    JobStatus,
    OutboxStatus,
    ReceiptKind,
    TaskFact,
    verify_webhook_signature,
)
from botbod_hub.storage.sqlite import UnifiedStorage


def _sign_hmac(payload: str | bytes, secret: str) -> str:
    raw = payload.encode("utf-8") if isinstance(payload, str) else payload
    digest = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


# ---------------------------------------------------------------------------
# 1. 事务出箱、幂等去重、三事实严格分存与乐观锁
# ---------------------------------------------------------------------------


def test_idempotent_creation_and_three_facts_isolation() -> None:
    storage = UnifiedStorage(":memory:")
    mgr = JobManager(storage)

    r1 = mgr.create_job(
        kind="build_watch",
        source="github_actions",
        source_event_id="gh-run-42",
        purpose="跟进构建 #42",
        target_node_id="round-screen-1",
        bot_id="bot-alpha",
        require_confirm=True,
        deadline_ms=10_000,
        task_fact=TaskFact(
            status="failed",
            summary="构建 #42 失败：测试超时",
            error_reason="测试超时",
            source="github_actions",
            source_event_id="gh-run-42",
            project="botbod/hub",
            build_number="42",
            raw_ref="https://ci.example/runs/42",
            finished_at_ms=5_000,
        ),
        now_ms=1_000,
    )
    assert r1.accepted and not r1.deduplicated
    assert r1.job is not None
    assert r1.job.status == JobStatus.PENDING_CONFIRM
    assert r1.command is None

    # 同 (owner_id, source, source_event_id) 重复提交严格幂等去重
    r_dup = mgr.create_job(
        kind="build_watch",
        source="github_actions",
        source_event_id="gh-run-42",
        purpose="重复提交构建 #42",
        target_node_id="round-screen-2",
        bot_id="bot-beta",
        require_confirm=False,
        now_ms=1_500,
    )
    assert r_dup.accepted and r_dup.deduplicated
    assert r_dup.job is not None and r_dup.job.job_id == r1.job.job_id
    assert mgr.list_job_commands(r1.job.job_id) == []

    # 确认后两步出箱（accepted -> dispatched）
    c_res = mgr.confirm_job(
        r1.job.job_id,
        approval_id=r1.job.approval_id,
        node_id="round-screen-1",
        generation=1,
        bot_id="bot-alpha",
        expected_version=r1.job.version,
        dispatch_immediately=False,
        now_ms=2_000,
    )
    assert c_res.accepted and c_res.job is not None and c_res.command is not None
    assert c_res.job.status == JobStatus.ACCEPTED
    assert c_res.command.status == OutboxStatus.PENDING
    assert len(mgr.list_pending_outbox(node_id="round-screen-1")) == 1

    # 旧版本乐观锁冲突必须拒收
    stale_ver = mgr.mark_command_dispatched(
        c_res.command.command_id, expected_version=r1.job.version, now_ms=2_100
    )
    assert not stale_ver.accepted and stale_ver.reason == "version_conflict"

    d_res = mgr.mark_command_dispatched(
        c_res.command.command_id, expected_version=c_res.job.version, now_ms=2_200
    )
    assert d_res.accepted and d_res.job is not None and d_res.job.status == JobStatus.DISPATCHED

    # 设备回执依次推进至完成：只改 notify_fact，不改 task_fact，更不替用户写 user_ack
    for seq, kind in [
        (1, ReceiptKind.RECEIVED),
        (2, ReceiptKind.STARTED),
        (3, ReceiptKind.PROGRESS),
        (4, ReceiptKind.COMPLETED),
    ]:
        res = mgr.apply_receipt(
            job_id=r1.job.job_id,
            command_id=c_res.command.command_id,
            node_id="round-screen-1",
            generation=1,
            receipt_seq=seq,
            kind=kind,
            bot_id="bot-alpha",
            played_samples=seq * 16_000,
            now_ms=2_200 + seq * 100,
        )
        assert res.accepted

    after_play = mgr.get_job(r1.job.job_id)
    assert after_play is not None
    assert after_play.status == JobStatus.COMPLETED
    # 三事实独立校验
    assert after_play.task_fact.summary == "构建 #42 失败：测试超时"
    assert after_play.task_fact.error_reason == "测试超时"
    assert after_play.notify_fact.delivery_state == "spoken_completed"
    assert after_play.notify_fact.played_samples == 64_000
    assert after_play.user_ack.acknowledged is False

    # 终态拒绝任何迟到中间进度或取消
    late_progress = mgr.apply_receipt(
        job_id=r1.job.job_id,
        command_id=c_res.command.command_id,
        node_id="round-screen-1",
        generation=1,
        receipt_seq=5,
        kind=ReceiptKind.PROGRESS,
        played_samples=12_000,
        now_ms=3_000,
    )
    assert not late_progress.accepted and late_progress.reason == "terminal_or_unknown"
    late_cancel = mgr.cancel_job(r1.job.job_id, node_id="round-screen-1", now_ms=3_100)
    assert not late_cancel.accepted and late_cancel.reason == "terminal_or_unknown"

    # 只有用户明确确认“知道了”才记录 user_ack，且不篡改前两个事实
    ack_res = mgr.record_user_ack(
        r1.job.job_id, ack_text="知道了", ack_node_id="round-screen-1", now_ms=4_000
    )
    assert ack_res.accepted and ack_res.job is not None
    assert ack_res.job.user_ack.acknowledged is True
    assert ack_res.job.user_ack.ack_text == "知道了"
    assert ack_res.job.task_fact.summary == "构建 #42 失败：测试超时"
    assert ack_res.job.notify_fact.delivery_state == "spoken_completed"


def test_multi_bot_multi_device_routing_isolation_24_orders() -> None:
    """对齐 task_reference.py verify_routes：2 智能体 x 2 终端全 24 排列回执隔离验收。"""
    routes = [
        (bot, node)
        for bot in ("助手甲", "助手乙")
        for node in ("语音圆屏", "按键终端")
    ]
    for order_idx, order in enumerate(permutations(range(len(routes)))):
        storage = UnifiedStorage(":memory:")
        mgr = JobManager(storage)
        job_ids: list[str] = []
        cmd_ids: list[str] = []

        for idx, (bot, node) in enumerate(routes):
            created = mgr.create_job(
                kind="reminder",
                source="route_test",
                source_event_id=f"ord-{order_idx}-r-{idx}",
                purpose="任务42",
                target_node_id=node,
                bot_id=bot,
                require_confirm=True,
                approval_id="A",
                deadline_ms=10_000,
                now_ms=10,
            )
            assert created.accepted and created.job is not None
            confirmed = mgr.confirm_job(
                created.job.job_id,
                approval_id="A",
                node_id=node,
                generation=1,
                bot_id=bot,
                now_ms=20,
            )
            assert confirmed.accepted and confirmed.command is not None
            assert mgr.apply_receipt(
                job_id=created.job.job_id,
                command_id=confirmed.command.command_id,
                node_id=node,
                bot_id=bot,
                generation=1,
                receipt_seq=1,
                kind=ReceiptKind.RECEIVED,
                now_ms=30,
            ).accepted
            assert mgr.apply_receipt(
                job_id=created.job.job_id,
                command_id=confirmed.command.command_id,
                node_id=node,
                bot_id=bot,
                generation=1,
                receipt_seq=2,
                kind=ReceiptKind.STARTED,
                now_ms=40,
            ).accepted
            job_ids.append(created.job.job_id)
            cmd_ids.append(confirmed.command.command_id)

        # 错设备、错智能体均无法取消或完成其他路由的任务
        for i, (bot, node) in enumerate(routes):
            for other_bot, other_node in routes:
                if (other_bot, other_node) != (bot, node):
                    assert not mgr.cancel_job(
                        job_ids[i], node_id=other_node, bot_id=other_bot, now_ms=50
                    ).accepted
                    assert not mgr.apply_receipt(
                        job_id=job_ids[i],
                        command_id=cmd_ids[i],
                        node_id=other_node,
                        bot_id=other_bot,
                        generation=1,
                        receipt_seq=3,
                        kind=ReceiptKind.COMPLETED,
                        now_ms=50,
                    ).accepted

        # 仅取消第 0 组，其余 3 组按任意排列都能各自正确完成
        assert mgr.cancel_job(
            job_ids[0], node_id=routes[0][1], bot_id=routes[0][0], now_ms=60
        ).accepted
        for i in order:
            bot, node = routes[i]
            ev_kind = ReceiptKind.STOPPED if i == 0 else ReceiptKind.COMPLETED
            matched = [
                j
                for j in range(len(routes))
                if mgr.apply_receipt(
                    job_id=job_ids[j],
                    command_id=cmd_ids[i],
                    node_id=node,
                    bot_id=bot,
                    generation=1,
                    receipt_seq=3,
                    kind=ev_kind,
                    now_ms=70,
                ).accepted
            ]
            assert matched == [i]

        statuses = [mgr.get_job(jid).status for jid in job_ids]  # type: ignore[union-attr]
        assert statuses == [
            JobStatus.CANCELLED,
            JobStatus.COMPLETED,
            JobStatus.COMPLETED,
            JobStatus.COMPLETED,
        ]


# ---------------------------------------------------------------------------
# 2. 跨端交接（未发需重审 / 已播须先停并带进度 / 权限拦截）
# ---------------------------------------------------------------------------


def test_handoff_before_dispatch_and_during_playback() -> None:
    storage = UnifiedStorage(":memory:")
    identity = CompanionIdentityManager(storage)
    identity.set_device_grant(node_id="screen-a", can_handoff=True)
    identity.set_device_grant(node_id="screen-b", can_handoff=True)
    identity.set_device_grant(node_id="screen-restricted", can_handoff=False)
    mgr = JobManager(storage, identity)

    # 场景 A：尚未下发（pending_confirm）允许换端，递增 generation 并作废旧审批卡
    created = mgr.create_job(
        kind="reminder",
        source="manual",
        source_event_id="handoff-pending-1",
        purpose="提醒开会",
        target_node_id="screen-a",
        require_confirm=True,
        deadline_ms=100_000,
        now_ms=1_000,
    )
    assert created.job is not None
    old_aid = created.job.approval_id

    # 目标设备禁用交接时必须拒绝
    denied = mgr.handoff_job(created.job.job_id, new_node_id="screen-restricted", now_ms=1_500)
    assert not denied.accepted and denied.reason == "target_node_handoff_denied"

    ho1 = mgr.handoff_job(
        created.job.job_id,
        new_node_id="screen-b",
        new_deadline_ms=200_000,
        now_ms=2_000,
    )
    assert ho1.accepted and ho1.job is not None
    assert ho1.job.status == JobStatus.PENDING_CONFIRM
    assert ho1.job.target_node_id == "screen-b"
    assert ho1.job.generation == 2
    assert ho1.job.approval_id != old_aid

    # 旧审批卡与旧代次全部作废
    old_confirm = mgr.confirm_job(
        ho1.job.job_id,
        approval_id=old_aid,
        node_id="screen-a",
        generation=1,
        now_ms=2_500,
    )
    assert not old_confirm.accepted
    assert mgr.list_job_commands(ho1.job.job_id) == []

    # 新端使用新审批卡与新代次确认下发并进入播报中
    new_confirm = mgr.confirm_job(
        ho1.job.job_id,
        approval_id=ho1.job.approval_id,
        node_id="screen-b",
        generation=2,
        now_ms=3_000,
    )
    assert new_confirm.accepted and new_confirm.command is not None
    assert mgr.apply_receipt(
        job_id=ho1.job.job_id,
        command_id=new_confirm.command.command_id,
        node_id="screen-b",
        generation=2,
        receipt_seq=1,
        kind=ReceiptKind.RECEIVED,
        now_ms=3_100,
    ).accepted
    assert mgr.apply_receipt(
        job_id=ho1.job.job_id,
        command_id=new_confirm.command.command_id,
        node_id="screen-b",
        generation=2,
        receipt_seq=2,
        kind=ReceiptKind.STARTED,
        now_ms=3_200,
    ).accepted

    # 场景 B：正在播报中直接跨端交接，必须拒绝（尚未收到原端 stopped_by_user + played_samples）
    blocked = mgr.handoff_job(ho1.job.job_id, new_node_id="screen-a", now_ms=3_500)
    assert not blocked.accepted and blocked.reason == "origin_stop_receipt_required"
    assert blocked.job is not None
    assert blocked.job.handoff_state.pending_target_node_id == "screen-a"

    # 先发起取消并收到原端用户按停回执 + played_samples=48000
    assert mgr.cancel_job(ho1.job.job_id, node_id="screen-b", now_ms=3_600).accepted
    stopped = mgr.apply_receipt(
        job_id=ho1.job.job_id,
        command_id=new_confirm.command.command_id,
        node_id="screen-b",
        generation=2,
        receipt_seq=3,
        kind=ReceiptKind.STOPPED,
        stopped_by_user=True,
        played_samples=48_000,
        card_retained=True,
        now_ms=3_700,
    )
    assert stopped.accepted and stopped.job is not None
    assert stopped.job.status == JobStatus.CANCELLED
    assert stopped.job.notify_fact.stopped_by_user is True
    assert stopped.job.notify_fact.played_samples == 48_000

    # 收到原端停止确认与进度后，允许跨端接续，且需在新端重新确认
    ho2 = mgr.handoff_job(ho1.job.job_id, new_node_id="screen-a", now_ms=4_000)
    assert ho2.accepted and ho2.job is not None
    assert ho2.job.status == JobStatus.PENDING_CONFIRM
    assert ho2.job.target_node_id == "screen-a"
    assert ho2.job.generation == 3
    assert ho2.job.handoff_state.resume_from_samples == 48_000

    resumed_confirm = mgr.confirm_job(
        ho2.job.job_id,
        approval_id=ho2.job.approval_id,
        node_id="screen-a",
        generation=3,
        now_ms=4_500,
    )
    assert resumed_confirm.accepted and resumed_confirm.command is not None
    assert resumed_confirm.command.payload["resume_from_samples"] == 48_000
    assert resumed_confirm.command.generation == 3


# ---------------------------------------------------------------------------
# 3. 远程构建委托（白天成功/失败/无原因/夜间静默/DND/签名/断线未知/次日换智能体追问）
# ---------------------------------------------------------------------------


def test_build_watch_day_night_dnd_hmac_disconnect_and_followup() -> None:
    storage = UnifiedStorage(":memory:")
    identity = CompanionIdentityManager(storage)
    # 设定用户静默时段 22:00 - 07:00
    identity.upsert_profile(quiet_start_hour=22, quiet_end_hour=7)
    secret = "super-webhook-secret"
    mgr = JobManager(storage, identity, webhook_secret=secret)

    # 3.1 HMAC 签名校验失败直接拒收
    with pytest.raises(CoreError) as exc_info:
        mgr.ingest_build_event(
            source="github_actions",
            source_event_id="evt-bad-sig",
            project="botbod/hub",
            build_number="40",
            outcome="success",
            target_node_id="round-screen-1",
            local_hour=14,
            raw_body='{"run":40}',
            signature="sha256=deadbeef",
        )
    assert exc_info.value.code == CoreErrorCode.POLICY_DENIED
    assert verify_webhook_signature('{"run":40}', _sign_hmac('{"run":40}', secret), secret)

    # 3.2 白天成功：轻量提示（不朗读、轻点头、可唤醒）
    raw_ok = '{"run":41,"status":"success"}'
    res_ok = mgr.ingest_build_event(
        source="github_actions",
        source_event_id="evt-41",
        project="botbod/hub",
        build_number="41",
        outcome="success",
        raw_ref="https://ci.example/runs/41",
        target_node_id="round-screen-1",
        bot_id="bot-alpha",
        local_hour=10,
        raw_body=raw_ok,
        signature=_sign_hmac(raw_ok, secret),
        now_ms=10_000,
    )
    assert not res_ok.deduplicated
    assert not res_ok.silent_only and res_ok.wake_screen
    assert res_ok.command is not None
    assert res_ok.command.payload["mode"] == "lightweight_display"
    assert res_ok.command.payload["speak"] is False
    assert res_ok.command.payload["gesture"] == "gentle_nod"

    # 同一 source_event_id 重推严格幂等去重
    res_ok_dup = mgr.ingest_build_event(
        source="github_actions",
        source_event_id="evt-41",
        project="botbod/hub",
        build_number="41",
        outcome="success",
        target_node_id="round-screen-1",
        local_hour=10,
        raw_body=raw_ok,
        signature=_sign_hmac(raw_ok, secret),
        now_ms=10_100,
    )
    assert res_ok_dup.deduplicated
    assert res_ok_dup.job.job_id == res_ok.job.job_id
    assert len(mgr.list_job_commands(res_ok.job.job_id)) == 1

    # 3.3 创建一次性构建委托 -> 确认 -> 白天失败提炼原因并附原始引用 -> 断线变未知 -> 次日追问
    watch = mgr.create_build_watch(
        project="botbod/hub",
        build_number="42",
        target_node_id="round-screen-1",
        bot_id="bot-alpha",
        require_confirm=True,
        allowed_followup_bots=["bot-alpha", "bot-beta"],
        now_ms=20_000,
    )
    assert watch.accepted and watch.job is not None
    assert watch.job.scope["quiet_hours_confirmed"] is True
    assert mgr.confirm_job(
        watch.job.job_id,
        approval_id=watch.job.approval_id,
        node_id="round-screen-1",
        generation=1,
        bot_id="bot-alpha",
        now_ms=21_000,
    ).accepted

    raw_fail = '{"run":42,"status":"failed"}'
    res_fail = mgr.ingest_build_event(
        source="github_actions",
        source_event_id="evt-42",
        project="botbod/hub",
        build_number="42",
        outcome="failed",
        error_reason="step run-pytest\nAssertionError: 集成测试超时 30s\n  at line 99",
        raw_ref="https://ci.example/runs/42",
        finished_at_ms=25_000,
        local_hour=15,
        raw_body=raw_fail,
        signature=_sign_hmac(raw_fail, secret),
        now_ms=25_500,
    )
    assert res_fail.job.job_id == watch.job.job_id
    assert not res_fail.silent_only and res_fail.wake_screen
    assert res_fail.command is not None
    assert res_fail.command.payload["mode"] == "voice_and_card"
    assert res_fail.command.payload["speak"] is True
    assert res_fail.command.payload["raw_ref"] == "https://ci.example/runs/42"
    assert "超时" in str(res_fail.command.payload["error_reason"])
    # 落库事务内不得伪造已下发，必须保持 pending 直至真实发送回写
    assert res_fail.command.status == OutboxStatus.PENDING
    assert res_fail.job.notify_fact.delivery_state == "pending"
    mgr.mark_command_dispatched(res_fail.command.command_id, now_ms=25_600)

    # 播报途中设备断线 -> unknown_outcome，绝不自动重试或换端
    affected = mgr.mark_node_disconnected("round-screen-1", now_ms=26_000)
    assert any(j.job_id == res_fail.job.job_id for j in affected)
    failed_job = mgr.get_job(res_fail.job.job_id)
    assert failed_job is not None and failed_job.status == JobStatus.UNKNOWN_OUTCOME
    # 断线不得自动补发新命令
    notify_cmds = [
        c for c in mgr.list_job_commands(failed_job.job_id) if c.action == "notify_build_result"
    ]
    assert len(notify_cmds) == 1

    # 设备重启丢失去重记录后重连：继续保持 unknown_outcome，绝不补播过时提醒
    rec_lost = mgr.reconcile_on_reconnect("round-screen-1", [], now_ms=27_000)
    target_rec = [r for r in rec_lost if r.job_id == failed_job.job_id]
    assert len(target_rec) == 1 and not target_rec[0].resolved
    assert target_rec[0].current_status == JobStatus.UNKNOWN_OUTCOME

    # 次日切换为不同智能体（bot-beta）追问：返回编号、完成时间、三事实、来源，并如实说明播报未确认
    followup = mgr.query_job_for_followup(
        "昨天第42次构建后来怎么样了",
        requester_bot_id="bot-beta",
        requester_node_id="round-screen-1",
    )
    assert followup.allowed is True
    assert followup.job_id == failed_job.job_id
    assert followup.build_number == "42"
    assert followup.finished_at_ms == 25_000
    assert followup.task_fact.status == "failed"
    assert followup.task_fact.raw_ref == "https://ci.example/runs/42"
    assert followup.notify_fact.delivery_state == "unknown_outcome"
    assert followup.user_ack.acknowledged is False
    assert "构建已结束，播报是否完成尚未确认" in followup.summary_text
    assert any(
        s["type"] == "task_source" and s["raw_ref"] == "https://ci.example/runs/42"
        for s in followup.evidence_sources
    )

    # 未授权智能体或未授权跨设备追问必须拒绝
    with pytest.raises(CoreError) as bot_err:
        mgr.query_job_for_followup(
            failed_job.job_id,
            requester_bot_id="bot-unauthorized",
            requester_node_id="round-screen-1",
        )
    assert bot_err.value.code == CoreErrorCode.POLICY_DENIED

    with pytest.raises(CoreError) as dev_err:
        mgr.query_job_for_followup(
            failed_job.job_id,
            requester_bot_id="bot-beta",
            requester_node_id="other-device-9",
        )
    assert dev_err.value.code == CoreErrorCode.POLICY_DENIED

    # 追问要求“重跑”时返回未开放说明
    rerun_resp = mgr.query_job_for_followup(
        failed_job.job_id,
        requester_bot_id="bot-beta",
        requester_node_id="round-screen-1",
        requested_action="rerun",
    )
    assert rerun_resp.allowed is False
    assert rerun_resp.reason == "action_not_permitted_without_separate_grant"

    # 3.4 夜间（23 点）失败且无错误原因：强制静默待阅不亮屏，并诚实注明原因尚未取到
    raw_night = '{"run":43,"status":"failed"}'
    res_night = mgr.ingest_build_event(
        source="github_actions",
        source_event_id="evt-43",
        project="botbod/hub",
        build_number="43",
        outcome="failed",
        error_reason=None,
        raw_ref="https://ci.example/runs/43",
        target_node_id="round-screen-1",
        local_hour=23,
        raw_body=raw_night,
        signature=_sign_hmac(raw_night, secret),
        now_ms=30_000,
    )
    assert res_night.silent_only is True
    assert res_night.wake_screen is False
    assert res_night.command is not None
    assert res_night.command.payload["silent_only"] is True
    assert res_night.command.payload["wake_screen"] is False
    assert res_night.command.payload["speak"] is False
    assert "原因尚未取到" in res_night.job.task_fact.summary

    # 3.5 白天但设备开启 DND：同样仅输出静默待阅
    raw_dnd = '{"run":44,"status":"failed"}'
    res_dnd = mgr.ingest_build_event(
        source="github_actions",
        source_event_id="evt-44",
        project="botbod/hub",
        build_number="44",
        outcome="failed",
        error_reason="lint failed",
        target_node_id="round-screen-1",
        local_hour=11,
        device_dnd=True,
        raw_body=raw_dnd,
        signature=_sign_hmac(raw_dnd, secret),
        now_ms=31_000,
    )
    assert res_dnd.silent_only is True and res_dnd.wake_screen is False
    assert res_dnd.command is not None and res_dnd.command.payload["mode"] == "silent_inbox"


def test_cancelled_build_watch_records_fact_without_notifying() -> None:
    """“这次不用盯了”取消跟进后，外部构建结束仅留事实记录，绝不打扰设备。"""
    storage = UnifiedStorage(":memory:")
    mgr = JobManager(storage)
    watch = mgr.create_build_watch(
        project="botbod/hub",
        build_number="99",
        target_node_id="round-screen-1",
        require_confirm=True,
        now_ms=1_000,
    )
    assert watch.job is not None
    assert mgr.cancel_job(watch.job.job_id, node_id="round-screen-1", now_ms=1_500).accepted

    res = mgr.ingest_build_event(
        source="github_actions",
        source_event_id="evt-99",
        project="botbod/hub",
        build_number="99",
        outcome="failed",
        error_reason="unit test failed",
        watch_job_id=watch.job.job_id,
        local_hour=14,
        now_ms=2_000,
    )
    assert res.command is None
    assert res.reason == "watch_cancelled_no_notify"
    assert res.job.task_fact.status == "failed"
    assert res.job.status == JobStatus.CANCELLED


# ---------------------------------------------------------------------------
# 4. 专注计时委托（普通提醒折叠 + 高危审批穿透保留原截止时间 + 重启自动恢复）
# ---------------------------------------------------------------------------


def test_focus_session_buffering_approval_passthrough_and_restart_recovery(tmp_path: Path) -> None:
    db_file = tmp_path / "focus_restart.db"
    storage1 = UnifiedStorage(db_file)
    mgr1 = JobManager(storage1)

    focus, focus_job, enter_cmd = mgr1.start_focus_session(
        node_id="round-screen-1",
        duration_sec=1500,
        purpose="陪我专注 25 分钟",
        now_ms=100_000,
    )
    assert focus.status == FocusSessionStatus.ACTIVE
    assert focus.ends_at_ms == 100_000 + 1_500_000
    assert focus_job.status == JobStatus.RUNNING
    assert enter_cmd.action == "enter_focus_quiet"

    # 普通提醒被折叠缓存，重复 notice_id 自动去重
    d1 = mgr1.route_notice_during_focus(
        node_id="round-screen-1",
        notice_id="msg-1",
        title="日程提醒：下午茶",
        body="15:30 会议室茶歇",
        now_ms=110_000,
    )
    assert d1.action == "buffered" and not d1.passthrough and d1.buffered_count == 1
    d1_dup = mgr1.route_notice_during_focus(
        node_id="round-screen-1",
        notice_id="msg-1",
        title="日程提醒：下午茶",
        now_ms=111_000,
    )
    assert d1_dup.buffered_count == 1

    d2 = mgr1.route_notice_during_focus(
        node_id="round-screen-1",
        notice_id="msg-2",
        title="周报汇总已就绪",
        now_ms=120_000,
    )
    assert d2.action == "buffered" and d2.buffered_count == 2

    # 高危审批直接穿透，并严格保留原始截止时间
    orig_deadline = 180_000
    d_apr = mgr1.route_notice_during_focus(
        node_id="round-screen-1",
        notice_id="apr-99",
        title="高危操作：删除生产分支",
        is_high_risk_approval=True,
        approval_id="apr_high_99",
        deadline_ms=orig_deadline,
        now_ms=130_000,
    )
    assert d_apr.action == "passthrough_approval"
    assert d_apr.passthrough is True
    assert d_apr.approval_id == "apr_high_99"
    assert d_apr.deadline_ms == orig_deadline
    assert d_apr.buffered_count == 2

    # 额外写一条已完成任务和一条已过期任务，检验重启恢复绝不重放终态
    done_job = mgr1.create_job(
        kind="reminder",
        source="manual",
        source_event_id="done-before-restart",
        purpose="已完成的旧提醒",
        target_node_id="round-screen-1",
        require_confirm=False,
        dispatch_immediately=True,
        now_ms=101_000,
    )
    assert done_job.job is not None and done_job.command is not None
    for seq, kind in [
        (1, ReceiptKind.RECEIVED),
        (2, ReceiptKind.STARTED),
        (3, ReceiptKind.COMPLETED),
    ]:
        assert mgr1.apply_receipt(
            job_id=done_job.job.job_id,
            command_id=done_job.command.command_id,
            node_id="round-screen-1",
            generation=1,
            receipt_seq=seq,
            kind=kind,
            now_ms=101_000 + seq * 10,
        ).accepted

    exp_job = mgr1.create_job(
        kind="reminder",
        source="manual",
        source_event_id="expire-on-restart",
        purpose="重启后将过期的待审批任务",
        target_node_id="round-screen-1",
        require_confirm=True,
        deadline_ms=140_000,
        now_ms=102_000,
    )
    assert exp_job.job is not None

    # 屏幕短暂断线不影响中枢专注计时
    mgr1.mark_node_disconnected("round-screen-1", now_ms=135_000)
    assert mgr1.get_active_focus_session("round-screen-1") is not None

    # 模拟中枢进程崩溃重启：新建 UnifiedStorage 与 JobManager
    storage1.close()
    storage2 = UnifiedStorage(db_file)
    mgr2 = JobManager(storage2)
    recovery = mgr2.recover_after_restart(now_ms=150_000)

    # 已完成任务绝不进入恢复列表；已到期的 pending_confirm 自动过期；活跃专注会话自动恢复
    recovered_ids = {j.job_id for j in recovery.recovered_jobs}
    assert done_job.job.job_id not in recovered_ids
    assert recovery.skipped_terminal_count >= 1
    assert any(
        j.job_id == exp_job.job.job_id and j.status == JobStatus.EXPIRED
        for j in recovery.expired_on_recovery
    )
    assert len(recovery.active_focus_sessions) == 1
    restored_focus = recovery.active_focus_sessions[0]
    assert restored_focus.session_id == focus.session_id
    assert len(restored_focus.buffered_notices) == 2

    # 专注结束输出需处理事项汇总清单
    completion = mgr2.complete_focus_session(focus.session_id, now_ms=1_600_000)
    assert not completion.already_finished
    assert completion.session.status == FocusSessionStatus.COMPLETED
    assert len(completion.summary_items) == 2
    assert "日程提醒：下午茶" in completion.summary_text
    assert "周报汇总已就绪" in completion.summary_text
    assert completion.command is not None and completion.command.action == "focus_summary"

    # 重复完成幂等，不产生第二条汇总命令
    dup_complete = mgr2.complete_focus_session(focus.session_id, now_ms=1_601_000)
    assert dup_complete.already_finished
    storage2.close()


def test_stop_vs_completion_race_and_reconnect_reconcile_paths() -> None:
    """覆盖停止与自然完成双方向竞态、以及重连核对有记录/丢记录/错设备三分支。"""
    storage = UnifiedStorage(":memory:")
    mgr = JobManager(storage)

    # 分支 1：先进入 cancelling 并收到 STOPPED -> 迟到的 COMPLETED 必须被拒绝
    j1 = mgr.create_job(
        kind="reminder",
        source="race",
        source_event_id="race-stop-first",
        purpose="先停止再收到迟到完成",
        target_node_id="node-1",
        require_confirm=False,
        dispatch_immediately=True,
        now_ms=100,
    )
    assert j1.job is not None and j1.command is not None
    assert mgr.apply_receipt(
        job_id=j1.job.job_id,
        command_id=j1.command.command_id,
        node_id="node-1",
        generation=1,
        receipt_seq=1,
        kind=ReceiptKind.RECEIVED,
        now_ms=110,
    ).accepted
    assert mgr.apply_receipt(
        job_id=j1.job.job_id,
        command_id=j1.command.command_id,
        node_id="node-1",
        generation=1,
        receipt_seq=2,
        kind=ReceiptKind.STARTED,
        now_ms=120,
    ).accepted
    c_req = mgr.cancel_job(j1.job.job_id, node_id="node-1", now_ms=130)
    assert c_req.accepted and c_req.job is not None and c_req.job.status == JobStatus.CANCELLING
    # cancelling 状态下迟到/乱序 COMPLETED 不可跳过停止确认
    assert not mgr.apply_receipt(
        job_id=j1.job.job_id,
        command_id=j1.command.command_id,
        node_id="node-1",
        generation=1,
        receipt_seq=3,
        kind=ReceiptKind.COMPLETED,
        now_ms=135,
    ).accepted
    stopped = mgr.apply_receipt(
        job_id=j1.job.job_id,
        command_id=j1.command.command_id,
        node_id="node-1",
        generation=1,
        receipt_seq=3,
        kind=ReceiptKind.STOPPED,
        stopped_by_user=True,
        played_samples=12_345,
        card_retained=True,
        now_ms=140,
    )
    assert stopped.accepted and stopped.job is not None
    assert stopped.job.status == JobStatus.CANCELLED
    # 已取消后再来迟到 COMPLETED 必须被拒绝
    assert not mgr.apply_receipt(
        job_id=j1.job.job_id,
        command_id=j1.command.command_id,
        node_id="node-1",
        generation=1,
        receipt_seq=4,
        kind=ReceiptKind.COMPLETED,
        now_ms=150,
    ).accepted

    # 分支 2：断线后 unknown_outcome -> 重连提供真实最终记录则收口，提供错设备记录则保持未知
    j2 = mgr.create_job(
        kind="reminder",
        source="race",
        source_event_id="race-reconcile-ok",
        purpose="断线重连核对收口测试",
        target_node_id="node-2",
        require_confirm=False,
        dispatch_immediately=True,
        now_ms=200,
    )
    assert j2.job is not None and j2.command is not None
    mgr.mark_node_disconnected("node-2", now_ms=210)
    assert mgr.get_job(j2.job.job_id).status == JobStatus.UNKNOWN_OUTCOME  # type: ignore[union-attr]

    # 错设备声明的记录不能收口
    wrong_rec = mgr.reconcile_on_reconnect(
        "node-2",
        [
            {
                "command_id": j2.command.command_id,
                "node_id": "node-other",
                "generation": 1,
                "final_status": "completed",
            }
        ],
        now_ms=220,
    )
    assert len(wrong_rec) == 1 and not wrong_rec[0].resolved
    assert mgr.get_job(j2.job.job_id).status == JobStatus.UNKNOWN_OUTCOME  # type: ignore[union-attr]

    # 真实设备最终记录成功收口至 COMPLETED
    good_rec = mgr.reconcile_on_reconnect(
        "node-2",
        [
            {
                "command_id": j2.command.command_id,
                "node_id": "node-2",
                "generation": 1,
                "final_status": "completed",
                "played_samples": 64_000,
            }
        ],
        now_ms=230,
    )
    assert len(good_rec) == 1 and good_rec[0].resolved
    assert good_rec[0].current_status == JobStatus.COMPLETED
    final_j2 = mgr.get_job(j2.job.job_id)
    assert final_j2 is not None and final_j2.notify_fact.delivery_state == "spoken_completed"


# ---------------------------------------------------------------------------
# 5. 10,000 轮确定性全排列 + 随机混沌压力回放测试
# ---------------------------------------------------------------------------


def test_10000_rounds_deterministic_and_chaotic_replay_invariants(tmp_path: Path) -> None:
    """10,000 轮高强度压力回放（5,040 全排列 + 4,960 随机乱序/重连/重启混沌）：

    硬不变量断言：
    - 错单（错设备/错智能体/旧审批卡/旧代次被接受）= 0
    - 重复执行（同代次或同幂等键多次发出执行命令）= 0
    - 旧回执覆写（重复序号/倒退序号/过期版本/终态被改写）= 0
    - 断线自动重试或盲换设备 = 0
    """
    wrong_target_or_bot_accepted = 0
    duplicate_executions = 0
    stale_receipt_overwrites = 0
    terminal_mutations = 0
    disconnect_auto_retries = 0
    total_rounds = 0

    # --- 第一部分：5,040 轮真实 SQLite 事务的 7 事件全排列 ---
    # 覆盖：同意、接收、启动、完成、取消、停止确认、断线，每步额外注入错端/旧代次干扰和即时重放
    mem_storage = UnifiedStorage(":memory:")
    mgr = JobManager(mem_storage)
    events_7 = ("confirm", "received", "started", "completed", "cancel", "stopped", "disconnect")

    for perm_idx, order in enumerate(permutations(events_7)):
        total_rounds += 1
        created = mgr.create_job(
            kind="build_watch",
            source="perm_stress",
            source_event_id=f"perm-{perm_idx}",
            purpose=f"排列压测 #{perm_idx}",
            target_node_id="node-main",
            bot_id="bot-main",
            require_confirm=True,
            approval_id=f"apr-p-{perm_idx}",
            deadline_ms=100_000,
            now_ms=1,
        )
        assert created.accepted and created.job is not None
        jid = created.job.job_id
        aid = created.job.approval_id
        cmd_id = ""
        seq_counter = 0
        accepted_log: list[str] = []

        for step_idx, ev in enumerate(order):
            now = 10 + step_idx
            before = mgr.get_job(jid)
            assert before is not None
            before_status = before.status

            # 干扰 1：错误设备/旧审批卡/错误智能体注入
            if ev == "confirm":
                bad = mgr.confirm_job(
                    jid,
                    approval_id="apr-wrong",
                    node_id="node-evil",
                    generation=1,
                    bot_id="bot-evil",
                    now_ms=now,
                )
                if bad.accepted:
                    wrong_target_or_bot_accepted += 1
                res = mgr.confirm_job(
                    jid,
                    approval_id=aid,
                    node_id="node-main",
                    generation=1,
                    bot_id="bot-main",
                    now_ms=now,
                )
                if res.accepted:
                    assert res.command is not None
                    cmd_id = res.command.command_id
                    accepted_log.append(ev)
                # 即时重放必须拒收
                replay = mgr.confirm_job(
                    jid,
                    approval_id=aid,
                    node_id="node-main",
                    generation=1,
                    bot_id="bot-main",
                    now_ms=now,
                )
                if replay.accepted:
                    duplicate_executions += 1

            elif ev == "cancel":
                bad_c = mgr.cancel_job(jid, node_id="node-evil", bot_id="bot-evil", now_ms=now)
                if bad_c.accepted:
                    wrong_target_or_bot_accepted += 1
                res = mgr.cancel_job(jid, node_id="node-main", bot_id="bot-main", now_ms=now)
                if res.accepted:
                    accepted_log.append(ev)
                if mgr.cancel_job(jid, node_id="node-main", bot_id="bot-main", now_ms=now).accepted:
                    stale_receipt_overwrites += 1

            elif ev == "disconnect":
                before_cmd_count = len(mgr.list_job_commands(jid))
                affected = mgr.mark_node_disconnected("node-main", now_ms=now)
                after_cmd_count = len(mgr.list_job_commands(jid))
                if after_cmd_count != before_cmd_count:
                    disconnect_auto_retries += 1
                if any(j.job_id == jid for j in affected):
                    accepted_log.append(ev)

            else:
                kind_map = {
                    "received": ReceiptKind.RECEIVED,
                    "started": ReceiptKind.STARTED,
                    "completed": ReceiptKind.COMPLETED,
                    "stopped": ReceiptKind.STOPPED,
                }
                rk = kind_map[ev]
                probe_cmd = cmd_id or "cmd_nonexistent"
                # 错误设备或旧代次回执干扰
                bad_r = mgr.apply_receipt(
                    job_id=jid,
                    command_id=probe_cmd,
                    node_id="node-evil",
                    bot_id="bot-main",
                    generation=1,
                    receipt_seq=seq_counter + 1,
                    kind=rk,
                    now_ms=now,
                )
                if bad_r.accepted:
                    wrong_target_or_bot_accepted += 1
                bad_gen = mgr.apply_receipt(
                    job_id=jid,
                    command_id=probe_cmd,
                    node_id="node-main",
                    bot_id="bot-main",
                    generation=99,
                    receipt_seq=seq_counter + 1,
                    kind=rk,
                    now_ms=now,
                )
                if bad_gen.accepted:
                    stale_receipt_overwrites += 1

                next_seq = seq_counter + 1
                res = mgr.apply_receipt(
                    job_id=jid,
                    command_id=probe_cmd,
                    node_id="node-main",
                    bot_id="bot-main",
                    generation=1,
                    receipt_seq=next_seq,
                    kind=rk,
                    now_ms=now,
                )
                if res.accepted:
                    seq_counter = next_seq
                    accepted_log.append(ev)
                    # 同序号即时重放必须拒收
                    dup_r = mgr.apply_receipt(
                        job_id=jid,
                        command_id=probe_cmd,
                        node_id="node-main",
                        bot_id="bot-main",
                        generation=1,
                        receipt_seq=next_seq,
                        kind=rk,
                        now_ms=now,
                    )
                    if dup_r.accepted:
                        stale_receipt_overwrites += 1

            after = mgr.get_job(jid)
            assert after is not None
            cmds = mgr.list_job_commands(jid)
            if len(cmds) > 1:
                duplicate_executions += 1
            if before_status in TERMINAL_JOB_STATUSES and after.status != before_status:
                terminal_mutations += 1
            if after.status == JobStatus.COMPLETED:
                assert accepted_log == ["confirm", "received", "started", "completed"]
            if after.status == JobStatus.CANCELLED and cmds:
                assert accepted_log[-2:] == ["cancel", "stopped"]

    assert total_rounds == 5_040

    # --- 第二部分：4,960 轮随机混沌回放（过期/旧代次/乐观锁/断线/重连/重启） ---
    rng = random.Random(20261212)
    disk_db = tmp_path / "chaos_restart.db"
    disk_storage = UnifiedStorage(disk_db)
    disk_mgr = JobManager(disk_storage)
    nodes = ("node-a", "node-b", "node-c")
    bots = ("bot-1", "bot-2")

    for chaos_idx in range(4_960):
        total_rounds += 1
        # 每 100 轮走一次真实磁盘落库 + 模拟进程重启恢复；其余走内存 SQLite 以保持极速
        use_disk = (chaos_idx % 100 == 0)
        active_mgr = disk_mgr if use_disk else mgr
        target_node = rng.choice(nodes)
        other_node = next(n for n in nodes if n != target_node)
        bot = rng.choice(bots)
        wrong_bot = next(b for b in bots if b != bot)
        deadline = 500 if rng.random() < 0.25 else 50_000

        created = active_mgr.create_job(
            kind="build_watch",
            source="chaos_stress",
            source_event_id=f"chaos-{chaos_idx}",
            purpose=f"混沌压测 #{chaos_idx}",
            target_node_id=target_node,
            bot_id=bot,
            require_confirm=True,
            deadline_ms=deadline,
            now_ms=100,
        )
        assert created.accepted and created.job is not None
        jid = created.job.job_id
        initial_aid = created.job.approval_id

        # 重复创建幂等键必须去重，绝不多建命令
        dup_create = active_mgr.create_job(
            kind="build_watch",
            source="chaos_stress",
            source_event_id=f"chaos-{chaos_idx}",
            purpose="重复来源事件",
            target_node_id=other_node,
            bot_id=wrong_bot,
            require_confirm=False,
            dispatch_immediately=True,
            now_ms=105,
        )
        if not dup_create.deduplicated or dup_create.job is None or dup_create.job.job_id != jid:
            duplicate_executions += 1

        # 随机概率在未发前跨端换端，并验证旧审批卡作废
        if rng.random() < 0.35:
            ho = active_mgr.handoff_job(
                jid,
                new_node_id=other_node,
                new_deadline_ms=deadline + 500,
                now_ms=200,
            )
            if ho.accepted:
                old_try = active_mgr.confirm_job(
                    jid,
                    approval_id=initial_aid,
                    node_id=target_node,
                    generation=1,
                    bot_id=bot,
                    now_ms=210,
                )
                if old_try.accepted:
                    wrong_target_or_bot_accepted += 1

        # 随机事件混沌注入（8-12 步）
        cur_seq = 0
        old_version_seen = 1
        steps = rng.randint(8, 12)
        for s in range(steps):
            job = active_mgr.get_job(jid)
            assert job is not None
            before_status = job.status
            cmds_before = active_mgr.list_job_commands(jid)
            active_cmd = cmds_before[-1] if cmds_before else None
            now = 300 + s * 100
            op = rng.choice(
                [
                    "confirm",
                    "confirm_stale_ver",
                    "received",
                    "started",
                    "progress",
                    "completed",
                    "failed",
                    "cancel",
                    "stopped",
                    "stale_seq",
                    "wrong_node_receipt",
                    "disconnect",
                    "reconcile_known",
                    "reconcile_lost",
                    "handoff_attempt",
                ]
            )

            if op == "confirm":
                active_mgr.confirm_job(
                    jid,
                    approval_id=job.approval_id,
                    node_id=job.target_node_id,
                    generation=job.generation,
                    bot_id=job.bot_id,
                    now_ms=now,
                )
            elif op == "confirm_stale_ver" and job.version > old_version_seen:
                bad_v = active_mgr.confirm_job(
                    jid,
                    approval_id=job.approval_id,
                    node_id=job.target_node_id,
                    generation=job.generation,
                    bot_id=job.bot_id,
                    expected_version=old_version_seen,
                    now_ms=now,
                )
                if bad_v.accepted:
                    stale_receipt_overwrites += 1
            elif op in {"received", "started", "progress", "completed", "failed", "stopped"}:
                if active_cmd is not None:
                    res = active_mgr.apply_receipt(
                        job_id=jid,
                        command_id=active_cmd.command_id,
                        node_id=job.target_node_id,
                        bot_id=job.bot_id,
                        generation=job.generation,
                        receipt_seq=cur_seq + 1,
                        kind=ReceiptKind(op),
                        played_samples=(cur_seq + 1) * 8000,
                        stopped_by_user=(op == "stopped" and rng.random() < 0.3),
                        now_ms=now,
                    )
                    if res.accepted:
                        cur_seq += 1
            elif op == "stale_seq" and active_cmd is not None and cur_seq > 0:
                bad_seq = active_mgr.apply_receipt(
                    job_id=jid,
                    command_id=active_cmd.command_id,
                    node_id=job.target_node_id,
                    bot_id=job.bot_id,
                    generation=job.generation,
                    receipt_seq=cur_seq,
                    kind=ReceiptKind.COMPLETED,
                    now_ms=now,
                )
                if bad_seq.accepted:
                    stale_receipt_overwrites += 1
            elif op == "wrong_node_receipt" and active_cmd is not None:
                bad_node = next(n for n in nodes if n != job.target_node_id)
                bad_n = active_mgr.apply_receipt(
                    job_id=jid,
                    command_id=active_cmd.command_id,
                    node_id=bad_node,
                    bot_id=wrong_bot,
                    generation=job.generation,
                    receipt_seq=cur_seq + 1,
                    kind=ReceiptKind.COMPLETED,
                    now_ms=now,
                )
                if bad_n.accepted:
                    wrong_target_or_bot_accepted += 1
            elif op == "cancel":
                active_mgr.cancel_job(
                    jid,
                    node_id=job.target_node_id,
                    bot_id=job.bot_id,
                    generation=job.generation,
                    now_ms=now,
                )
            elif op == "disconnect":
                before_cnt = len(cmds_before)
                active_mgr.mark_node_disconnected(job.target_node_id, now_ms=now)
                if len(active_mgr.list_job_commands(jid)) != before_cnt:
                    disconnect_auto_retries += 1
            elif op == "reconcile_known" and active_cmd is not None:
                final_choice = rng.choice(["completed", "cancelled", "failed"])
                active_mgr.reconcile_on_reconnect(
                    job.target_node_id,
                    [
                        {
                            "command_id": active_cmd.command_id,
                            "node_id": job.target_node_id,
                            "generation": active_cmd.generation,
                            "final_status": final_choice,
                            "played_samples": 32_000,
                        }
                    ],
                    now_ms=now,
                )
            elif op == "reconcile_lost":
                active_mgr.reconcile_on_reconnect(job.target_node_id, [], now_ms=now)
                if before_status == JobStatus.UNKNOWN_OUTCOME:
                    after_lost = active_mgr.get_job(jid)
                    assert after_lost is not None
                    if after_lost.status != JobStatus.UNKNOWN_OUTCOME:
                        stale_receipt_overwrites += 1
            elif op == "handoff_attempt":
                alt = next(n for n in nodes if n != job.target_node_id)
                ho_res = active_mgr.handoff_job(jid, new_node_id=alt, now_ms=now)
                if before_status == JobStatus.UNKNOWN_OUTCOME and ho_res.accepted:
                    disconnect_auto_retries += 1

            after_job = active_mgr.get_job(jid)
            assert after_job is not None
            # 检查每个代次最多只有一条执行命令
            all_cmds = active_mgr.list_job_commands(jid)
            gens = [c.generation for c in all_cmds]
            if len(gens) != len(set(gens)):
                duplicate_executions += 1
            # 非用户显式打断交接下，终态绝不得被回执/取消/断线改写
            if (
                before_status in TERMINAL_JOB_STATUSES
                and op != "handoff_attempt"
                and after_job.status != before_status
            ):
                terminal_mutations += 1

        # 对磁盘抽样轮次执行真实重启重建与恢复不变量核验
        if use_disk:
            snap = disk_mgr.get_job(jid)
            assert snap is not None
            disk_storage.close()
            disk_storage = UnifiedStorage(disk_db)
            disk_mgr = JobManager(disk_storage)
            rec_report = disk_mgr.recover_after_restart(now_ms=10_000)
            rec_ids = {j.job_id for j in rec_report.recovered_jobs}
            if snap.status in TERMINAL_JOB_STATUSES and jid in rec_ids:
                duplicate_executions += 1

    disk_storage.close()
    mem_storage.close()

    assert total_rounds == 10_000
    assert wrong_target_or_bot_accepted == 0
    assert duplicate_executions == 0
    assert stale_receipt_overwrites == 0
    assert terminal_mutations == 0
    assert disconnect_auto_retries == 0
