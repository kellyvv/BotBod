"""F11 物理审批门控器、故障闭锁与 botbod_ask_approval 6 重不变量单元测试。"""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest

from botbod_hub.config import HubConfig
from botbod_hub.security import (
    ApprovalDecisionValue,
    ApprovalGate,
    ApprovalPendingPrompt,
    ApprovalResult,
    ApprovalSource,
    AuditLedger,
    InternalSecurityErrorCode,
    ReplayGuard,
    SecurityPolicyError,
)


def _load_approval_output_schema() -> dict[str, object]:
    repo_root = Path(__file__).resolve().parents[3]
    schema_path = (
        repo_root
        / "spec"
        / "mcp-physical"
        / "v1"
        / "schemas"
        / "botbod_ask_approval.output.schema.json"
    )
    return json.loads(schema_path.read_text(encoding="utf-8"))


async def test_approval_approve_and_multi_option_passthrough(
    approval_gate: ApprovalGate,
    audit_ledger: AuditLedger,
) -> None:
    schema = _load_approval_output_schema()
    captured: list[ApprovalPendingPrompt] = []

    async def _on_created(prompt: ApprovalPendingPrompt) -> None:
        captured.append(prompt)
        # 模拟用户在设备触控弹窗选定第 2 项（索引 1）并同意
        ack = approval_gate.resolve(
            approval_id=prompt.approval_id,
            node_id=prompt.node_id,
            decision="approve",
            interaction_id=prompt.interaction_id,
            nonce_token=prompt.nonce_token,
            source="touch_widget",
            selected_option_index=1,
        )
        assert ack.accepted is True
        assert ack.selected_option_index == 1
        assert ack.selected_option_label == "仅允许一次"

    res = await approval_gate.create_and_wait(
        node_id="esp32-desk-01",
        bot_id="grok-bot",
        action="send_email",
        title="确认发送邮件",
        summary="向团队发送周报邮件",
        risk_level="medium",
        timeout_seconds=5.0,
        options=["永久允许", "仅允许一次", "拒绝"],
        on_created=_on_created,
    )
    assert res.approved is True
    assert res.decision == ApprovalDecisionValue.APPROVE
    assert res.source == ApprovalSource.TOUCH_SCREEN
    assert res.fail_closed is False
    assert res.selected_option_index == 1
    assert res.selected_option_label == "仅允许一次"
    jsonschema.validate(instance=res.to_mcp_output(), schema=schema)
    assert audit_ledger.verify().passed is True


async def test_approval_deny_timeout_and_offline_fail_closed(
    hub_config: HubConfig,
    audit_ledger: AuditLedger,
) -> None:
    schema = _load_approval_output_schema()
    gate = ApprovalGate(config=hub_config, ledger=audit_ledger)

    # 1. 明确拒绝
    async def _deny_on_created(prompt: ApprovalPendingPrompt) -> None:
        gate.resolve(
            approval_id=prompt.approval_id,
            node_id=prompt.node_id,
            decision="reject",
            interaction_id=prompt.interaction_id,
            nonce_token=prompt.nonce_token,
            source="physical_button",
        )

    denied = await gate.create_and_wait(
        node_id="esp32-desk-01",
        bot_id="grok-bot",
        action="delete_file",
        title="删除文件",
        summary="确认删除配置",
        risk_level="high",
        on_created=_deny_on_created,
    )
    assert denied.approved is False
    assert denied.decision == ApprovalDecisionValue.DENY
    jsonschema.validate(instance=denied.to_mcp_output(), schema=schema)

    # 2. 超时触发故障闭锁
    timed_out = await gate.create_and_wait(
        node_id="esp32-desk-01",
        bot_id="grok-bot",
        action="transfer",
        title="转账确认",
        summary="等待静默超时",
        risk_level="critical",
        timeout_seconds=0.15,
    )
    assert timed_out.approved is False
    assert timed_out.decision == ApprovalDecisionValue.TIMEOUT
    assert timed_out.source == ApprovalSource.TIMEOUT_FAIL_CLOSED
    assert timed_out.fail_closed is True
    assert "timeout_denied" in timed_out.reason
    jsonschema.validate(instance=timed_out.to_mcp_output(), schema=schema)

    # 3. 离线节点即时故障闭锁
    offline_gate = ApprovalGate(
        config=hub_config,
        ledger=audit_ledger,
        is_node_online=lambda _nid: False,
    )
    offline_res = await offline_gate.create_and_wait(
        node_id="esp32-offline-02",
        bot_id="grok-bot",
        action="unlock",
        title="门禁",
        summary="离线不应挂起",
        risk_level="high",
    )
    assert offline_res.approved is False
    assert offline_res.fail_closed is True
    assert offline_res.decision == ApprovalDecisionValue.CANCELLED
    jsonschema.validate(instance=offline_res.to_mcp_output(), schema=schema)


async def test_approval_concurrent_isolation_and_disconnect_fail_close(
    approval_gate: ApprovalGate,
) -> None:
    prompts: dict[str, ApprovalPendingPrompt] = {}
    both_ready = asyncio.Event()

    async def _collect(prompt: ApprovalPendingPrompt) -> None:
        prompts[prompt.action] = prompt
        if len(prompts) == 2:
            both_ready.set()

    task_a = asyncio.create_task(
        approval_gate.create_and_wait(
            node_id="node-a",
            bot_id="grok-bot",
            action="action_1",
            title="动作1",
            summary="摘要1",
            risk_level="medium",
            timeout_seconds=3.0,
            on_created=_collect,
        )
    )
    task_b = asyncio.create_task(
        approval_gate.create_and_wait(
            node_id="node-b",
            bot_id="openai-dots",
            action="action_2",
            title="动作2",
            summary="摘要2",
            risk_level="high",
            timeout_seconds=3.0,
            on_created=_collect,
        )
    )
    await both_ready.wait()

    # 断开 node-b 触发仅针对 node-b 的断线闭锁，node-a 应不受影响
    closed = approval_gate.fail_close_node("node-b")
    assert closed == [prompts["action_2"].approval_id]
    res_b = await task_b
    assert res_b.approved is False
    assert res_b.fail_closed is True
    assert res_b.decision == ApprovalDecisionValue.CANCELLED

    # 跨节点冒领 node-a 审批必须被拒绝且保持 node-a 原挂起不变
    p_a = prompts["action_1"]
    with pytest.raises(SecurityPolicyError) as mismatch_err:
        approval_gate.resolve(
            approval_id=p_a.approval_id,
            node_id="node-evil",
            decision="approve",
            interaction_id=p_a.interaction_id,
            nonce_token=p_a.nonce_token,
            source="physical_button",
        )
    assert mismatch_err.value.internal_code == InternalSecurityErrorCode.APPROVAL_NODE_MISMATCH
    assert p_a.approval_id in approval_gate.get_pending_ids("node-a")

    # 正主 node-a 正常同意放行
    approval_gate.resolve(
        approval_id=p_a.approval_id,
        node_id="node-a",
        decision="approve",
        interaction_id=p_a.interaction_id,
        nonce_token=p_a.nonce_token,
        source="physical_button",
    )
    res_a = await task_a
    assert res_a.approved is True

    # 重复提交终态被拒且不改原终态
    with pytest.raises(SecurityPolicyError) as dup_err:
        approval_gate.resolve(
            approval_id=p_a.approval_id,
            node_id="node-a",
            decision="deny",
            interaction_id=p_a.interaction_id,
            nonce_token=p_a.nonce_token,
            source="physical_button",
        )
    assert dup_err.value.internal_code == InternalSecurityErrorCode.APPROVAL_ALREADY_RESOLVED
    assert approval_gate.get_result(p_a.approval_id).approved is True  # type: ignore[union-attr]


async def test_approval_invalid_timeout_unknown_id_and_replay(
    hub_config: HubConfig,
    audit_ledger: AuditLedger,
) -> None:
    guard = ReplayGuard()
    gate = ApprovalGate(config=hub_config, ledger=audit_ledger, replay_guard=guard)

    for bad_t in (0, -1, -0.5, True):
        with pytest.raises(SecurityPolicyError) as err:
            await gate.create_and_wait(
                node_id="n1",
                bot_id="b1",
                action="act",
                title="t",
                summary="s",
                risk_level="low",
                timeout_seconds=bad_t,  # type: ignore[arg-type]
            )
        assert err.value.internal_code == InternalSecurityErrorCode.INVALID_TIMEOUT

    with pytest.raises(SecurityPolicyError) as nf_err:
        gate.resolve(
            approval_id="00000000-0000-4000-8000-000000000001",
            node_id="n1",
            decision="approve",
            interaction_id="00000000-0000-4000-8000-000000000002",
            nonce_token="a" * 48,
            source="physical_button",
        )
    assert nf_err.value.internal_code == InternalSecurityErrorCode.APPROVAL_NOT_FOUND

    # 验证利用已消费 interaction_id 冒名提交新审批触发 REPLAY_DETECTED
    used_iid = "11111111-1111-4111-8111-111111111111"
    guard.consume_interaction(used_iid)

    async def _replay_on_created(prompt: ApprovalPendingPrompt) -> None:
        with pytest.raises(SecurityPolicyError) as rep_err:
            gate.resolve(
                approval_id=prompt.approval_id,
                node_id=prompt.node_id,
                decision="approve",
                interaction_id=used_iid,
                nonce_token=prompt.nonce_token,
                source="physical_button",
            )
        assert rep_err.value.internal_code == InternalSecurityErrorCode.REPLAY_DETECTED
        gate.resolve(
            approval_id=prompt.approval_id,
            node_id=prompt.node_id,
            decision="deny",
            interaction_id=prompt.interaction_id,
            nonce_token=prompt.nonce_token,
            source="physical_button",
        )

    res = await gate.create_and_wait(
        node_id="n1",
        bot_id="b1",
        action="act",
        title="t",
        summary="s",
        risk_level="low",
        on_created=_replay_on_created,
    )
    assert res.approved is False
    assert res.decision == ApprovalDecisionValue.DENY


def test_approval_result_allof_invariants_reject_contradictions() -> None:
    aid = "22222222-2222-4222-8222-222222222222"
    iid = "33333333-3333-4333-8333-333333333333"
    with pytest.raises(ValueError):
        ApprovalResult(
            approved=True,
            decision=ApprovalDecisionValue.TIMEOUT,
            approval_id=aid,
            interaction_id=iid,
            source=ApprovalSource.TIMEOUT_FAIL_CLOSED,
            fail_closed=True,
            audit_entry_hash="a" * 64,
            node_id="n1",
        )
    with pytest.raises(ValueError):
        ApprovalResult(
            approved=False,
            decision=ApprovalDecisionValue.APPROVE,
            approval_id=aid,
            interaction_id=iid,
            source=ApprovalSource.PHYSICAL_BUTTON,
            fail_closed=False,
            audit_entry_hash="a" * 64,
            node_id="n1",
        )


async def test_approval_rejects_non_finite_fallback_config_timeout(
    audit_ledger: AuditLedger,
) -> None:
    for bad_cfg_timeout in (float("inf"), float("-inf"), float("nan"), 0.0, -2.0, True):
        fake_cfg = SimpleNamespace(approval_timeout_s=bad_cfg_timeout)
        gate = ApprovalGate(config=fake_cfg, ledger=audit_ledger)  # type: ignore[arg-type]
        with pytest.raises(SecurityPolicyError) as err:
            await gate.create_and_wait(
                node_id="n1",
                bot_id="b1",
                action="act",
                title="t",
                summary="s",
                risk_level="low",
                timeout_seconds=None,
            )
        assert err.value.internal_code == InternalSecurityErrorCode.INVALID_TIMEOUT


async def test_approval_resolve_option_validation_on_deny_and_no_options(
    approval_gate: ApprovalGate,
    audit_ledger: AuditLedger,
) -> None:
    # 1. 多选项审批在 deny 下校验越界 / bool / 标签不一致，同时允许不传或合法传参
    async def _multi_option_on_created(prompt: ApprovalPendingPrompt) -> None:
        for bad_idx in (999, -1, True):
            with pytest.raises(SecurityPolicyError) as err:
                approval_gate.resolve(
                    approval_id=prompt.approval_id,
                    node_id=prompt.node_id,
                    decision="deny",
                    interaction_id=prompt.interaction_id,
                    nonce_token=prompt.nonce_token,
                    source="options_widget",
                    selected_option_index=bad_idx,  # type: ignore[arg-type]
                )
            assert err.value.internal_code == InternalSecurityErrorCode.POLICY_BLOCKED

        with pytest.raises(SecurityPolicyError) as label_err:
            approval_gate.resolve(
                approval_id=prompt.approval_id,
                node_id=prompt.node_id,
                decision="deny",
                interaction_id=prompt.interaction_id,
                nonce_token=prompt.nonce_token,
                source="options_widget",
                selected_option_index=2,
                selected_option_label="永久允许",
            )
        assert label_err.value.internal_code == InternalSecurityErrorCode.POLICY_BLOCKED

        # 合法选项索引 2 + deny 应正确回填标签并终结
        ack = approval_gate.resolve(
            approval_id=prompt.approval_id,
            node_id=prompt.node_id,
            decision="deny",
            interaction_id=prompt.interaction_id,
            nonce_token=prompt.nonce_token,
            source="options_widget",
            selected_option_index=2,
        )
        assert ack.selected_option_index == 2
        assert ack.selected_option_label == "拒绝"

    res_multi = await approval_gate.create_and_wait(
        node_id="n1",
        bot_id="b1",
        action="act1",
        title="t1",
        summary="s1",
        risk_level="medium",
        options=["永久允许", "仅允许一次", "拒绝"],
        on_created=_multi_option_on_created,
    )
    assert res_multi.decision == ApprovalDecisionValue.DENY
    assert res_multi.selected_option_index == 2
    assert res_multi.selected_option_label == "拒绝"

    # 2. 多选项审批在 deny 下不传选项合法放行
    async def _multi_no_idx_deny(prompt: ApprovalPendingPrompt) -> None:
        ack = approval_gate.resolve(
            approval_id=prompt.approval_id,
            node_id=prompt.node_id,
            decision="deny",
            interaction_id=prompt.interaction_id,
            nonce_token=prompt.nonce_token,
            source="physical_button",
        )
        assert ack.selected_option_index is None

    res_no_idx = await approval_gate.create_and_wait(
        node_id="n1",
        bot_id="b1",
        action="act2",
        title="t2",
        summary="s2",
        risk_level="medium",
        options=["允许", "拒绝"],
        on_created=_multi_no_idx_deny,
    )
    assert res_no_idx.decision == ApprovalDecisionValue.DENY

    # 3. 无选项审批禁止传入任何选项索引或标签
    async def _no_options_reject_extra(prompt: ApprovalPendingPrompt) -> None:
        with pytest.raises(SecurityPolicyError) as idx_err:
            approval_gate.resolve(
                approval_id=prompt.approval_id,
                node_id=prompt.node_id,
                decision="approve",
                interaction_id=prompt.interaction_id,
                nonce_token=prompt.nonce_token,
                source="physical_button",
                selected_option_index=0,
            )
        assert idx_err.value.internal_code == InternalSecurityErrorCode.POLICY_BLOCKED

        with pytest.raises(SecurityPolicyError) as lbl_err:
            approval_gate.resolve(
                approval_id=prompt.approval_id,
                node_id=prompt.node_id,
                decision="deny",
                interaction_id=prompt.interaction_id,
                nonce_token=prompt.nonce_token,
                source="physical_button",
                selected_option_label="允许",
            )
        assert lbl_err.value.internal_code == InternalSecurityErrorCode.POLICY_BLOCKED

        approval_gate.resolve(
            approval_id=prompt.approval_id,
            node_id=prompt.node_id,
            decision="approve",
            interaction_id=prompt.interaction_id,
            nonce_token=prompt.nonce_token,
            source="physical_button",
        )

    res_plain = await approval_gate.create_and_wait(
        node_id="n1",
        bot_id="b1",
        action="act3",
        title="t3",
        summary="s3",
        risk_level="low",
        options=None,
        on_created=_no_options_reject_extra,
    )
    assert res_plain.approved is True
    assert audit_ledger.verify().passed is True


async def test_approval_non_uuid4_interaction_id_returns_policy_blocked_distinct_from_replay(
    hub_config: HubConfig,
    audit_ledger: AuditLedger,
) -> None:
    guard = ReplayGuard()
    gate = ApprovalGate(config=hub_config, ledger=audit_ledger, replay_guard=guard)

    used_iid = str(uuid.uuid4())
    guard.consume_interaction(used_iid)

    async def _check_on_created(prompt: ApprovalPendingPrompt) -> None:
        for bad_iid in ("not-a-uuid", str(uuid.uuid1()), "00000000-0000-0000-0000-000000000000"):
            with pytest.raises(SecurityPolicyError) as fmt_err:
                gate.resolve(
                    approval_id=prompt.approval_id,
                    node_id=prompt.node_id,
                    decision="approve",
                    interaction_id=bad_iid,
                    nonce_token=prompt.nonce_token,
                    source="physical_button",
                )
            assert fmt_err.value.internal_code == InternalSecurityErrorCode.POLICY_BLOCKED
            assert "UUIDv4" in fmt_err.value.message

        with pytest.raises(SecurityPolicyError) as rep_err:
            gate.resolve(
                approval_id=prompt.approval_id,
                node_id=prompt.node_id,
                decision="approve",
                interaction_id=used_iid,
                nonce_token=prompt.nonce_token,
                source="physical_button",
            )
        assert rep_err.value.internal_code == InternalSecurityErrorCode.REPLAY_DETECTED

        gate.resolve(
            approval_id=prompt.approval_id,
            node_id=prompt.node_id,
            decision="deny",
            interaction_id=prompt.interaction_id,
            nonce_token=prompt.nonce_token,
            source="physical_button",
        )

    res = await gate.create_and_wait(
        node_id="n1",
        bot_id="b1",
        action="act",
        title="t",
        summary="s",
        risk_level="low",
        on_created=_check_on_created,
    )
    assert res.decision == ApprovalDecisionValue.DENY
