"""BotBod 第四阶段核心模块回归测试：确定性规则引擎、分层长期记忆与受控多智能体协作。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from botbod_hub.core.collaboration import (
    CollaborationRoleSpec,
    CollaborationStatus,
    ControlledCollaborationOrchestrator,
)
from botbod_hub.core.errors import CoreError, CoreErrorCode
from botbod_hub.core.identity import CompanionIdentityManager
from botbod_hub.core.long_memory import LongTermMemoryManager
from botbod_hub.core.rules import (
    ALLOWED_TRIGGERS,
    ControlIntentKind,
    DeterministicRuleEngine,
    RuleStatus,
    classify_user_control_intent,
    compile_natural_rule,
    preview_rule,
)
from botbod_hub.storage.sqlite import UnifiedStorage

# ============================================================================
# 一、确定性规则引擎与四句控制指令边界测试
# ============================================================================


def test_rule_compile_whitelists_triggers_and_blocks_arbitrary_code() -> None:
    assert ALLOWED_TRIGGERS == ("build_finished", "timer_finished", "device_online")

    # 1. 中文构建长期规则编译
    draft_build = compile_natural_rule(
        "以后项目 alpha 构建完成，成功只显示，失败告诉我原因，晚上别出声",
        scope_nodes=["node-round-1"],
        quiet_start_hour=22,
        quiet_end_hour=7,
    )
    assert draft_build.trigger_type == "build_finished"
    assert draft_build.is_one_shot is False
    assert draft_build.match.get("project") == "alpha"
    assert draft_build.branches.day_success.display is True
    assert draft_build.branches.day_success.speak is False
    assert draft_build.branches.day_failure.speak is True
    assert draft_build.branches.day_failure.display is True
    assert draft_build.branches.night_quiet.speak is False
    assert draft_build.branches.night_quiet.wake_screen is False
    assert draft_build.branches.night_quiet.badge_only is True

    # 2. 定时与上线触发器编译
    draft_timer = compile_natural_rule("每天定时提醒我站立休息", scope_nodes=["node-round-1"])
    assert draft_timer.trigger_type == "timer_finished"
    assert draft_timer.is_one_shot is False

    draft_online = compile_natural_rule("以后设备 desk-01 上线通知我", scope_nodes=["node-round-1"])
    assert draft_online.trigger_type == "device_online"
    assert draft_online.match.get("target_device") == "desk-01"

    # 3. 英文口语 + 相对到期时间编译
    now_ms = 1_760_000_000_000
    draft_en = compile_natural_rule(
        "When build finishes, display only on success, tell me why on failure, "
        "quiet at night for 7 days",
        scope_nodes=["node-round-1"],
        now_ms=now_ms,
    )
    assert draft_en.trigger_type == "build_finished"
    assert draft_en.expires_at_ms == now_ms + 7 * 86_400_000

    # 4. 非白名单触发器必须拒绝
    with pytest.raises(CoreError) as exc_trig:
        compile_natural_rule("以后收到新邮件通知我", trigger_type="email_received")
    assert exc_trig.value.code == CoreErrorCode.INVALID_ARGUMENT

    with pytest.raises(CoreError) as exc_unknown:
        compile_natural_rule("以后股票涨停提醒我")
    assert exc_unknown.value.code == CoreErrorCode.INVALID_ARGUMENT

    # 5. 严禁任意代码或脚本执行（自然语言与过滤条件双重拦截）
    with pytest.raises(CoreError) as exc_script_text:
        compile_natural_rule("以后构建完成自动运行 python 脚本重启服务器")
    assert exc_script_text.value.code == CoreErrorCode.POLICY_DENIED

    with pytest.raises(CoreError) as exc_script_key:
        compile_natural_rule(
            "以后构建完成通知我",
            match={"project": "alpha", "shell": "rm -rf /"},
        )
    assert exc_script_key.value.code == CoreErrorCode.POLICY_DENIED


def test_one_shot_delegation_does_not_auto_become_permanent_rule() -> None:
    storage = UnifiedStorage(":memory:")
    engine = DeterministicRuleEngine(storage)

    draft = engine.compile_natural_rule(
        "帮我盯着这次构建，成功就显示一下，失败告诉我原因，晚上别出声",
        scope_nodes=["node-round-1"],
    )
    assert draft.is_one_shot is True
    assert any("一次性委托" in w for w in draft.warnings)

    # 默认激活保存必须拦截，杜绝一次性委托自动变成永久规则
    with pytest.raises(CoreError) as exc_one_shot:
        engine.save_rule(draft, activate=True)
    assert exc_one_shot.value.code == CoreErrorCode.POLICY_DENIED
    assert engine.list_rules() == []

    # 仅在显式批准升级为长期规则时允许激活
    promoted = engine.save_rule(draft, activate=True, allow_promote_one_shot=True)
    assert promoted.status == RuleStatus.ACTIVE.value


def test_rule_preview_three_branches_offline_and_missing_reason() -> None:
    storage = UnifiedStorage(":memory:")
    engine = DeterministicRuleEngine(storage)

    draft = engine.compile_natural_rule(
        "以后项目 core 构建完成，成功只显示，失败告诉我原因，晚上别出声",
        scope_nodes=["node-round-1"],
    )
    preview = preview_rule(
        draft,
        sample_events={
            "day_failure": {
                "project": "core",
                "build_id": "99",
                "status": "failed",
                "error_reason": "",
            }
        },
    )

    assert set(preview.branches.keys()) == {"day_success", "day_failure", "night_quiet"}
    b_ok = preview.branches["day_success"]
    b_fail = preview.branches["day_failure"]
    b_night = preview.branches["night_quiet"]

    assert b_ok.target_nodes == ("node-round-1",)
    assert b_ok.will_display is True
    assert b_ok.will_speak is False
    assert b_ok.speak_text == ""
    assert "project" in b_ok.data_accessed

    assert b_fail.will_speak is True
    assert "原因尚未取到" in b_fail.speak_text
    assert "error_reason" in b_fail.data_accessed

    assert b_night.will_speak is False
    assert b_night.wake_screen is False
    assert b_night.badge_only is True
    assert "不唤醒熄灭屏幕" in b_night.explanation

    # 离线预演绝不写入数据库
    assert engine.list_rules() == []


def test_rule_dedup_pause_resume_update_no_backfill_expiry_and_delete_across_restart(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "stage4_rules.db"
    storage = UnifiedStorage(db_file)
    identity = CompanionIdentityManager(storage)
    identity.upsert_profile(quiet_start_hour=22, quiet_end_hour=7)
    engine = DeterministicRuleEngine(storage, identity_manager=identity)

    t0 = 1_760_000_000_000
    draft = engine.compile_natural_rule(
        "以后项目 alpha 构建完成，成功只显示，失败告诉我原因，晚上别出声",
        scope_nodes=["node-round-1"],
        expires_at_ms=t0 + 10_000,
        now_ms=t0,
    )
    rule = engine.save_rule(draft, now_ms=t0)
    assert rule.version == 1
    assert rule.status == RuleStatus.ACTIVE.value

    # 1. 同一 source_event_id 重复推送仅触发一次（事务级去重）
    m1 = engine.evaluate_event(
        "build_finished",
        "evt-build-42",
        {"project": "alpha", "build_id": "42", "status": "failed", "error_reason": "测试超时了"},
        event_hour_24=15,
        occurred_at_ms=t0 + 100,
        now_ms=t0 + 100,
    )
    assert len(m1) == 1
    assert m1[0].branch == "day_failure"
    assert m1[0].will_speak is True
    assert "测试超时了" in m1[0].speak_text

    m1_dup = engine.evaluate_event(
        "build_finished",
        "evt-build-42",
        {"project": "alpha", "build_id": "42", "status": "failed", "error_reason": "测试超时了"},
        event_hour_24=15,
        occurred_at_ms=t0 + 200,
        now_ms=t0 + 200,
    )
    assert m1_dup == []

    # 2. 夜间静默时段命中 night_quiet（不播报、不亮屏）
    m_night = engine.evaluate_event(
        "build_finished",
        "evt-build-43",
        {"project": "alpha", "build_id": "43", "status": "failed", "error_reason": "依赖超时"},
        event_hour_24=23,
        occurred_at_ms=t0 + 300,
        now_ms=t0 + 300,
    )
    assert len(m_night) == 1
    assert m_night[0].branch == "night_quiet"
    assert m_night[0].will_speak is False
    assert m_night[0].wake_screen is False

    # 3. 暂停后不触发，恢复后继续触发
    paused = engine.pause_rule(rule.rule_id, now_ms=t0 + 400)
    assert paused.status == RuleStatus.PAUSED.value
    assert (
        engine.evaluate_event(
            "build_finished",
            "evt-build-44",
            {"project": "alpha", "build_id": "44", "status": "success"},
            event_hour_24=14,
            occurred_at_ms=t0 + 450,
            now_ms=t0 + 450,
        )
        == []
    )
    resumed = engine.resume_rule(rule.rule_id, now_ms=t0 + 500)
    assert resumed.status == RuleStatus.ACTIVE.value

    # 4. 编辑升版（放宽项目过滤）后：既不重跑已去重旧事件，也不追溯编辑前历史事件
    updated = engine.update_rule(
        rule.rule_id,
        match={},  # 放宽到匹配任意项目
        now_ms=t0 + 1000,
    )
    assert updated.version == 2
    assert updated.updated_at_ms >= t0 + 1000

    # 4a. 已触发过的旧事件重推被去重表拦截
    assert (
        engine.evaluate_event(
            "build_finished",
            "evt-build-42",
            {"project": "alpha", "build_id": "42", "status": "failed"},
            event_hour_24=15,
            occurred_at_ms=t0 + 1200,
            now_ms=t0 + 1200,
        )
        == []
    )

    # 4b. 编辑前产生的历史事件（此前因 project=beta 未命中）放宽后仍绝不追溯执行
    assert (
        engine.evaluate_event(
            "build_finished",
            "evt-build-old-beta",
            {"project": "beta", "build_id": "10", "status": "success"},
            event_hour_24=14,
            occurred_at_ms=t0 + 600,
            now_ms=t0 + 1300,
        )
        == []
    )

    # 4c. 编辑后新到达的事件按版本 2 正常命中
    m_new = engine.evaluate_event(
        "build_finished",
        "evt-build-new-beta",
        {"project": "beta", "build_id": "11", "status": "success"},
        event_hour_24=14,
        occurred_at_ms=t0 + 1400,
        now_ms=t0 + 1400,
    )
    assert len(m_new) == 1
    assert m_new[0].rule_version == 2
    assert m_new[0].branch == "day_success"

    # 5. 到期自动失效，且不可直接恢复
    m_after_exp = engine.evaluate_event(
        "build_finished",
        "evt-build-expired",
        {"project": "beta", "build_id": "12", "status": "success"},
        event_hour_24=14,
        occurred_at_ms=t0 + 12_000,
        now_ms=t0 + 12_000,
    )
    assert m_after_exp == []
    expired_rule = engine.get_rule(rule.rule_id, now_ms=t0 + 12_000)
    assert expired_rule is not None
    assert expired_rule.status == RuleStatus.EXPIRED.value

    with pytest.raises(CoreError) as exc_resume_exp:
        engine.resume_rule(rule.rule_id, now_ms=t0 + 12_000)
    assert exc_resume_exp.value.code == CoreErrorCode.INVALID_STATE_TRANSITION

    # 6. 物理删除后模拟中枢重启（重新打开 SQLite），规则绝不复活
    keep_rule = engine.save_rule(
        engine.compile_natural_rule("每天定时提醒我喝水", scope_nodes=["node-round-1"]),
        now_ms=t0 + 12_500,
    )
    assert engine.delete_rule(rule.rule_id) is True
    assert engine.delete_rule(keep_rule.rule_id) is True
    storage.close()

    restarted_storage = UnifiedStorage(db_file)
    restarted_engine = DeterministicRuleEngine(restarted_storage)
    assert restarted_engine.get_rule(rule.rule_id) is None
    assert restarted_engine.get_rule(keep_rule.rule_id) is None
    assert restarted_engine.list_rules() == []
    assert (
        restarted_engine.evaluate_event(
            "timer_finished",
            "evt-timer-after-delete",
            {"timer_id": "t1", "label": "喝水", "status": "finished"},
            event_hour_24=10,
            now_ms=t0 + 13_000,
        )
        == []
    )
    restarted_storage.close()


def test_four_control_intent_boundaries_and_disambiguation() -> None:
    storage = UnifiedStorage(":memory:")
    engine = DeterministicRuleEngine(storage)
    r_build = engine.save_rule(
        engine.compile_natural_rule("以后构建完成告诉我", scope_nodes=["node-1"])
    )
    r_timer = engine.save_rule(
        engine.compile_natural_rule("每天定时提醒我喝水", scope_nodes=["node-1"])
    )

    # 1. “停，别念了” -> stop_playout
    res_stop = engine.classify_user_control_intent("停，别念了")
    assert res_stop.intent == ControlIntentKind.STOP_PLAYOUT
    assert any("摘要" in p for p in res_stop.preserved_items)
    assert any("规则" in p for p in res_stop.preserved_items)

    # 2. “这次不用盯了” -> cancel_job
    res_cancel = engine.classify_user_control_intent("这次不用盯了")
    assert res_cancel.intent == ControlIntentKind.CANCEL_JOB
    assert any("外部构建" in p for p in res_cancel.preserved_items)
    assert any("长期" in p for p in res_cancel.preserved_items)

    # 3. “以后都别这样提醒” -> pause_rule（多条生效规则时返回候选项让用户先选）
    res_pause_ambig = engine.classify_user_control_intent("以后都别这样提醒")
    assert res_pause_ambig.intent == ControlIntentKind.PAUSE_RULE
    assert res_pause_ambig.requires_disambiguation is True
    assert set(res_pause_ambig.candidate_rule_ids) == {r_build.rule_id, r_timer.rule_id}
    assert len(res_pause_ambig.candidate_rules) == 2

    # 精确指明某一类时无需消歧，精准锁定单条规则
    res_pause_single = engine.classify_user_control_intent("以后别提醒构建了")
    assert res_pause_single.intent == ControlIntentKind.PAUSE_RULE
    assert res_pause_single.requires_disambiguation is False
    assert res_pause_single.candidate_rule_ids == (r_build.rule_id,)

    # 4. “忘掉我这个偏好” -> forget_memory
    res_forget = classify_user_control_intent(
        "忘掉我这个偏好",
        memories=[{"memory_id": "mem_1", "key_name": "night_quiet", "content": "晚上静音"}],
    )
    assert res_forget.intent == ControlIntentKind.FORGET_MEMORY
    assert res_forget.candidate_memory_ids == ("mem_1",)
    assert any("暂停" in eff for eff in res_forget.scope_effects)
    assert any("审计" in p for p in res_forget.preserved_items)


# ============================================================================
# 二、分层可控长期记忆测试
# ============================================================================


def test_long_memory_boundaries_confirmation_correct_export_and_handoff_isolation() -> None:
    storage = UnifiedStorage(":memory:")
    identity = CompanionIdentityManager(storage)
    ltm = LongTermMemoryManager(storage, identity_manager=identity)
    t0 = 1_760_000_000_000

    # 1. 严禁把近期对话或任务事实混入长期记忆表
    with pytest.raises(CoreError) as exc_cat:
        ltm.propose_memory(category="short_term_dialogue", content="原始聊天内容")
    assert exc_cat.value.code == CoreErrorCode.INVALID_ARGUMENT

    with pytest.raises(CoreError) as exc_task:
        ltm.propose_memory(category="task_fact", content="第 42 次构建通过")
    assert exc_task.value.code == CoreErrorCode.INVALID_ARGUMENT

    # 2. 未经确认的记忆绝不生效注入
    m_unconfirmed = ltm.propose_memory(
        category="preference",
        key_name="reply_style",
        content="回复尽量简短不超过两句",
        source="turn_extract",
        source_ref="turn-101",
        scope_nodes=["node-desk"],
        allowed_bots=["bot-a"],
        now_ms=t0,
    )
    assert m_unconfirmed.confirmed_by_user is False
    assert m_unconfirmed.is_effective(t0) is False

    handoff_before = ltm.build_authorized_handoff_summary("bot-a", "node-desk", now_ms=t0)
    assert handoff_before.items == ()
    assert handoff_before.summary_text == ""
    assert handoff_before.includes_raw_dialogue is False

    # 3. 确认后对获准智能体与获准设备生效，但对未授权智能体或未授权设备严格隔离
    m_confirmed = ltm.confirm_memory(m_unconfirmed.memory_id, now_ms=t0 + 10)
    assert m_confirmed.confirmed_by_user is True

    m_expiring = ltm.propose_memory(
        category="fact",
        key_name="timezone",
        content="常驻上海时区 UTC+8",
        source="user_setting",
        source_ref="cfg-01",
        scope_nodes=["node-desk", "node-pocket"],
        allowed_bots=["bot-a", "bot-b"],
        expires_at_ms=t0 + 5_000,
        now_ms=t0,
    )
    ltm.confirm_memory(m_expiring.memory_id, now_ms=t0 + 20)

    # bot-a 在 node-desk 可见两条
    h_a_desk = ltm.build_authorized_handoff_summary("bot-a", "node-desk", now_ms=t0 + 100)
    assert len(h_a_desk.items) == 2
    assert h_a_desk.includes_raw_dialogue is False

    # bot-b 在 node-desk 仅可见 timezone，绝不可见仅授权给 bot-a 的 reply_style
    h_b_desk = ltm.build_authorized_handoff_summary("bot-b", "node-desk", now_ms=t0 + 100)
    assert [it["memory_id"] for it in h_b_desk.items] == [m_expiring.memory_id]
    assert h_b_desk.omitted_count == 1

    # bot-a 在未获准的 node-pocket 仅可见 timezone
    h_a_pocket = ltm.build_authorized_handoff_summary("bot-a", "node-pocket", now_ms=t0 + 100)
    assert [it["memory_id"] for it in h_a_pocket.items] == [m_expiring.memory_id]

    # 设备授权关闭 can_handoff 时整机禁止交接摘要
    identity.set_device_grant(node_id="node-pocket", can_handoff=False)
    h_blocked = ltm.build_authorized_handoff_summary("bot-a", "node-pocket", now_ms=t0 + 100)
    assert h_blocked.blocked_by_device_grant is True
    assert h_blocked.items == ()

    # 过期记忆自动排除
    h_after_exp = ltm.build_authorized_handoff_summary("bot-b", "node-desk", now_ms=t0 + 6_000)
    assert h_after_exp.items == ()

    # 4. 按来源查询、纠正与 JSON 导出
    by_source = ltm.list_memories(source="turn_extract", source_ref="turn-101", now_ms=t0 + 100)
    assert [m.memory_id for m in by_source] == [m_unconfirmed.memory_id]

    corrected = ltm.correct_memory(
        m_unconfirmed.memory_id,
        content="回复保持三点式条目，不超过 60 字",
        now_ms=t0 + 200,
    )
    assert "三点式条目" in corrected.content
    assert "三点式条目" in corrected.derived_summary

    exported_json = ltm.export_memories(now_ms=t0 + 200)
    parsed = json.loads(exported_json)
    assert parsed["count"] == 2
    assert "short_term_dialogue" in parsed["boundaries"]
    assert any("三点式条目" in item["content"] for item in parsed["memories"])


def test_delete_memory_pauses_dependent_rules_and_never_resurrects(tmp_path: Path) -> None:
    db_file = tmp_path / "stage4_ltm.db"
    storage = UnifiedStorage(db_file)
    ltm = LongTermMemoryManager(storage)
    rules = DeterministicRuleEngine(storage)
    t0 = 1_760_000_000_000

    secret_pref = "我每晚 21 点陪家人不希望被打扰（私密偏好原文）"
    mem = ltm.propose_memory(
        category="preference",
        key_name="family_quiet",
        content=secret_pref,
        scope_nodes=["node-round-1"],
        allowed_bots=["bot-a"],
        now_ms=t0,
    )
    ltm.confirm_memory(mem.memory_id, now_ms=t0 + 10)

    # 规则 A 依赖该记忆，规则 B 不依赖
    dep_rule = rules.save_rule(
        rules.compile_natural_rule(
            "以后构建完成，成功只显示，失败告诉我原因，晚上别出声",
            scope_nodes=["node-round-1"],
            dependent_memory_ids=[mem.memory_id],
        ),
        now_ms=t0 + 20,
    )
    indep_rule = rules.save_rule(
        rules.compile_natural_rule(
            "以后设备 desk-01 上线通知我",
            scope_nodes=["node-round-1"],
        ),
        now_ms=t0 + 30,
    )

    receipt = ltm.delete_memory(mem.memory_id, audit_retention_days=14, now_ms=t0 + 50)
    assert receipt.deleted is True
    assert receipt.cleared_derived_summary is True
    assert receipt.paused_rule_ids == (dep_rule.rule_id,)
    assert receipt.audit_notice["retention_days"] == 14
    # 最小审计提示绝不能回写被删偏好的敏感原文
    assert secret_pref not in json.dumps(receipt.audit_notice, ensure_ascii=False)

    # 依赖规则自动暂停，独立规则保持生效
    assert rules.get_rule(dep_rule.rule_id).status == RuleStatus.PAUSED.value  # type: ignore[union-attr]
    assert rules.get_rule(indep_rule.rule_id).status == RuleStatus.ACTIVE.value  # type: ignore[union-attr]
    storage.close()

    # 模拟重启：记忆绝不恢复，派生摘要彻底消失，依赖规则维持暂停
    restarted = UnifiedStorage(db_file)
    ltm2 = LongTermMemoryManager(restarted)
    rules2 = DeterministicRuleEngine(restarted)
    assert ltm2.get_memory(mem.memory_id) is None
    assert ltm2.list_memories(include_expired=True) == []
    assert rules2.get_rule(dep_rule.rule_id).status == RuleStatus.PAUSED.value  # type: ignore[union-attr]
    restarted.close()


# ============================================================================
# 三、受控多智能体协作编排器测试
# ============================================================================


@pytest.mark.asyncio
async def test_collaboration_requires_approval_runs_parallel_synthesizes_and_followups(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "stage4_collab.db"
    storage = UnifiedStorage(db_file)
    orchestrator = ControlledCollaborationOrchestrator(storage)

    session = orchestrator.propose_collaboration(
        goal="审阅本次版本发布说明并找出潜在遗漏",
        shared_summary="本次更新包含认证模块升级、双槽固件切换和弱网重连优化。",
        roles=[
            CollaborationRoleSpec(
                bot_id="bot-summarizer",
                role="总结者",
                instruction="基于获准共享摘要给出精炼结论",
            ),
            CollaborationRoleSpec(
                bot_id="bot-auditor",
                role="遗漏检查者",
                instruction="仅检查遗漏项与潜在风险，不要重写总结",
            ),
        ],
        node_id="node-round-1",
    )
    assert session.status == CollaborationStatus.PENDING_APPROVAL.value
    assert session.approval_id.startswith("appr_")
    assert all(r.read_only for r in session.roles)

    calls: list[tuple[str, str]] = []

    async def fake_dispatch(bot_id: str, role: str, prompt: str) -> dict[str, Any]:
        calls.append((bot_id, role))
        assert "认证模块升级" in prompt
        if bot_id == "bot-summarizer":
            await asyncio.sleep(0.01)
            return {
                "text": "认证模块升级已完成；单元测试全部通过。",
                "key_points": ["认证模块升级已完成", "单元测试全部通过"],
            }
        await asyncio.sleep(0.01)
        return {
            "text": (
                "认同认证模块升级已完成；分歧：单元测试未覆盖弱网超时场景；"
                "遗漏：未说明数据库迁移回滚方案。"
            ),
            "key_points": ["认同：认证模块升级已完成"],
            "divergences": ["单元测试未覆盖弱网超时场景"],
            "missing_items": ["未说明数据库迁移回滚方案"],
        }

    # 1. 未批准或审批编号错位时绝对禁止执行
    with pytest.raises(CoreError) as exc_unapproved:
        await orchestrator.approve_and_run(session.collab_id, fake_dispatch, approved=False)
    assert exc_unapproved.value.code == CoreErrorCode.APPROVAL_FAILED
    assert calls == []

    with pytest.raises(CoreError) as exc_wrong_appr:
        await orchestrator.approve_and_run(
            session.collab_id,
            fake_dispatch,
            approval_id="appr_wrong_card",
        )
    assert exc_wrong_appr.value.code == CoreErrorCode.APPROVAL_FAILED
    assert calls == []

    # 2. 批准前禁止绕过审批定向追问
    with pytest.raises(CoreError) as exc_early_fup:
        await orchestrator.followup_role(
            session.collab_id,
            "bot-auditor",
            "还有别的问题吗？",
            fake_dispatch,
        )
    assert exc_early_fup.value.code == CoreErrorCode.INVALID_STATE_TRANSITION

    # 3. 正确审批并执行协作
    completed = await orchestrator.approve_and_run(
        session.collab_id,
        fake_dispatch,
        approval_id=session.approval_id,
        timeout_s=2.0,
    )
    assert completed.status == CollaborationStatus.COMPLETED.value
    assert len(calls) == 2
    assert completed.synthesis is not None
    assert "认证模块升级已完成" in completed.synthesis.consensus
    assert completed.synthesis.missing_roles == ()
    assert any(
        d.get("type") == "omission_or_gap" and "数据库迁移回滚方案" in str(d.get("statement"))
        for d in completed.synthesis.divergences
    )
    assert any(
        d.get("type") == "conflict" and "弱网超时" in str(d.get("topic"))
        for d in completed.synthesis.divergences
    )

    # 4. 仅针对乙（遗漏检查者）定向追问，绝不打扰甲（总结者）
    followup_calls: list[str] = []

    async def followup_dispatch(bot_id: str, role: str, prompt: str) -> str:
        followup_calls.append(bot_id)
        assert "数据库迁移回滚方案" in prompt
        return "建议在升级前自动备份 SQLite WAL 并提供一键回滚脚本说明。"

    fup = await orchestrator.followup_role(
        session.collab_id,
        "bot-auditor",
        "请细化数据库迁移回滚方案需要补哪些条目？",
        followup_dispatch,
    )
    assert followup_calls == ["bot-auditor"]
    assert fup["status"] == "ok"
    assert "备份 SQLite WAL" in fup["answer"]

    # 未参与协作的第三方 Bot 追问应被拒绝
    with pytest.raises(CoreError) as exc_third:
        await orchestrator.followup_role(
            session.collab_id,
            "bot-outsider",
            "你怎么看？",
            followup_dispatch,
        )
    assert exc_third.value.code == CoreErrorCode.BOT_NOT_FOUND

    # 5. 验证持久化：重新打开数据库后完整结果、汇总与追问历史均保留
    storage.close()
    reloaded = ControlledCollaborationOrchestrator(UnifiedStorage(db_file))
    restored = reloaded.get_session(session.collab_id)
    assert restored is not None
    assert restored.status == CollaborationStatus.COMPLETED.value
    assert len(restored.results["bot-auditor"].followups) == 1
    assert restored.results["bot-summarizer"].followups == ()


@pytest.mark.asyncio
async def test_collaboration_timeout_and_error_preserve_other_role_and_mark_missing() -> None:
    storage = UnifiedStorage(":memory:")
    orchestrator = ControlledCollaborationOrchestrator(storage)

    # 场景 A：甲正常返回，乙超时 -> 保留甲的内容并明确标出乙为缺项
    s_timeout = orchestrator.propose_collaboration(
        goal="汇总今日故障根因并核查遗漏",
        shared_summary="今日 14:00 发生 3 次重连，原因系上游网关超时。",
        roles=[
            {"bot_id": "bot-a", "role": "总结者", "instruction": "给出故障总结"},
            {"bot_id": "bot-b", "role": "遗漏检查者", "instruction": "检查排查遗漏"},
        ],
        node_id="node-round-1",
    )

    async def timeout_dispatch(bot_id: str, role: str, prompt: str) -> str:
        if bot_id == "bot-a":
            await asyncio.sleep(0.01)
            return "根因是上游网关超时导致 3 次重连"
        await asyncio.sleep(0.5)
        return "迟到内容不应被采纳"

    # 未执行前 synthesis 必须为 None（绝不输出空字典 {} 误导前端渲染空卡）
    assert s_timeout.to_dict()["synthesis"] is None
    # 空 approval_id 或空串必须被审批强绑定拦截，严禁绕过
    with pytest.raises(CoreError) as exc_none_appr:
        await orchestrator.approve_and_run(
            s_timeout.collab_id,
            timeout_dispatch,
            approval_id=None,
            timeout_s=0.08,
        )
    assert exc_none_appr.value.code == CoreErrorCode.APPROVAL_FAILED

    partial_res = await orchestrator.approve_and_run(
        s_timeout.collab_id,
        timeout_dispatch,
        approval_id=s_timeout.approval_id,
        timeout_s=0.08,
    )
    assert partial_res.status == CollaborationStatus.PARTIAL.value
    assert partial_res.results["bot-a"].status == "ok"
    assert "上游网关超时" in partial_res.results["bot-a"].output_text
    assert partial_res.results["bot-b"].status == "timeout"
    assert partial_res.synthesis is not None
    assert len(partial_res.synthesis.missing_roles) == 1
    assert partial_res.synthesis.missing_roles[0]["bot_id"] == "bot-b"
    assert partial_res.synthesis.missing_roles[0]["status"] == "timeout"

    # 场景 B：支持同步 dispatch_fn，一方抛异常时仍保留另一方输出并标记缺项
    s_err = orchestrator.propose_collaboration(
        goal="复核发布检查清单",
        shared_summary="清单包含版本同步、多语言检查、固件回滚演练。",
        roles=[
            {"bot_id": "bot-x", "role": "总结者", "instruction": "提炼清单核心"},
            {"bot_id": "bot-y", "role": "遗漏检查者", "instruction": "检查清单遗漏"},
        ],
    )

    def sync_dispatch(bot_id: str, role: str, prompt: str) -> str:
        if bot_id == "bot-x":
            return "清单已覆盖版本、多语言和固件回滚"
        raise RuntimeError("云端服务临时不可达")

    partial_err = await orchestrator.approve_and_run(
        s_err.collab_id,
        sync_dispatch,
        approval_id=s_err.approval_id,
        timeout_s=1.0,
    )
    assert partial_err.status == CollaborationStatus.PARTIAL.value
    assert partial_err.results["bot-x"].status == "ok"
    assert partial_err.results["bot-y"].status == "error"
    assert partial_err.synthesis is not None
    assert partial_err.synthesis.missing_roles[0]["bot_id"] == "bot-y"
    assert "云端服务临时不可达" in partial_err.synthesis.missing_roles[0]["reason"]

    # 场景 C：拒绝授权后不可执行
    s_rej = orchestrator.propose_collaboration(
        goal="测试拒绝授权",
        shared_summary="受限摘要",
        roles=[{"bot_id": "bot-x", "role": "总结者", "instruction": "总结"}],
    )
    rejected = orchestrator.reject_collaboration(s_rej.collab_id)
    assert rejected.status == CollaborationStatus.REJECTED.value
    with pytest.raises(CoreError) as exc_rej:
        await orchestrator.approve_and_run(s_rej.collab_id, sync_dispatch)
    assert exc_rej.value.code == CoreErrorCode.INVALID_STATE_TRANSITION


@pytest.mark.asyncio
async def test_collaboration_plain_text_synthesis_extracts_consensus_conflict_and_gap() -> None:
    storage = UnifiedStorage(":memory:")
    orchestrator = ControlledCollaborationOrchestrator(storage)

    session = orchestrator.propose_collaboration(
        goal="复盘灰度发布方案",
        shared_summary="灰度计划先切 10% 流量并开启自动监控报警。",
        roles=[
            {"bot_id": "bot-alpha", "role": "总结者", "instruction": "总结灰度核心步骤"},
            {"bot_id": "bot-beta", "role": "遗漏检查者", "instruction": "只检查潜在风险与遗漏"},
        ],
    )

    async def plain_text_dispatch(bot_id: str, role: str, prompt: str) -> str:
        if bot_id == "bot-alpha":
            return "1. 先切 10% 流量灰度验证；2. 灰度阶段无需人工值守"
        return (
            "认同：先切 10% 流量灰度验证；"
            "灰度阶段必须保留人工值守；"
            "遗漏：未规定回滚触发耗时上限"
        )

    done = await orchestrator.approve_and_run(
        session.collab_id,
        plain_text_dispatch,
        approval_id=session.approval_id,
        timeout_s=1.0,
    )
    assert done.status == CollaborationStatus.COMPLETED.value
    assert done.synthesis is not None
    assert any("10%" in item for item in done.synthesis.consensus)
    assert any(d.get("type") == "conflict" for d in done.synthesis.divergences)
    assert any(
        d.get("type") == "omission_or_gap" and "回滚触发耗时上限" in str(d.get("statement"))
        for d in done.synthesis.divergences
    )

    # 场景 D：未加载智能体返回 missing=True 时必须标为 failed 与 missing_roles，绝不聚合成假共识
    s_miss = orchestrator.propose_collaboration(
        goal="核查未加载智能体拒造假共识",
        shared_summary="受限摘要",
        roles=[
            {"bot_id": "missing-a", "role": "总结者", "instruction": "总结"},
            {"bot_id": "missing-b", "role": "核查者", "instruction": "核查"},
        ],
    )

    async def missing_dispatch(bot_id: str, role: str, prompt: str) -> dict[str, Any]:
        return {
            "ok": False,
            "status": "missing",
            "missing": True,
            "error": f"智能体 {bot_id} 未加载",
        }

    miss_res = await orchestrator.approve_and_run(
        s_miss.collab_id,
        missing_dispatch,
        approval_id=s_miss.approval_id,
        timeout_s=1.0,
    )
    assert miss_res.status == CollaborationStatus.FAILED.value
    assert miss_res.synthesis is not None
    assert miss_res.synthesis.consensus == ()
    assert len(miss_res.synthesis.missing_roles) == 2
    assert {m["bot_id"] for m in miss_res.synthesis.missing_roles} == {"missing-a", "missing-b"}

