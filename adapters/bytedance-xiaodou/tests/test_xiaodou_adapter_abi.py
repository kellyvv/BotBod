"""XiaodouAdapter 契约接口、双端切换、审批中止阻断与主白名单边界单元测试。"""

from __future__ import annotations

import asyncio

import pytest
from _xiaodou_test_support import (
    MockOpenPlatformServer,
    MutableClock,
    make_approval_decision,
    make_turn_context,
)
from botbod_adapter_bytedance_xiaodou import (
    DingTalkConfig,
    DingTalkTransport,
    FeishuConfig,
    FeishuTransport,
    OpenConnectorReservedTransport,
    TransportMode,
    XiaodouAdapter,
    XiaodouConfig,
    redact_xiaodou_mapping,
    redact_xiaodou_text,
)
from botbod_adapter_bytedance_xiaodou._sdk_compat import (
    AdapterError,
    AdapterErrorCode,
    ApprovalDecisionValue,
    AsyncQueueEventSink,
    CancelFinalState,
    HealthState,
    OriginWidget,
    TurnContext,
    TurnModality,
    VoiceCodec,
    VoiceSessionInput,
)


async def test_switch_between_feishu_and_dingtalk_transports(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """M45-UT-04: 通过配置无缝切换飞书与钉钉传输层，接口与 ABI 行为完全一致。"""
    feishu_adapter = XiaodouAdapter(
        XiaodouConfig(
            transport_mode=TransportMode.FEISHU,
            feishu=FeishuConfig(
                app_id="cli_1",
                app_secret="sec_feishu_1",
                chat_id="oc_1",
            ),
        ),
        http_transport=open_platform_server.build_transport(),
        clock=mock_clock,
    )
    dingtalk_adapter = XiaodouAdapter(
        XiaodouConfig(
            transport_mode=TransportMode.DINGTALK,
            dingtalk=DingTalkConfig(
                app_key="dk_1",
                app_secret="sec_ding_1",
                open_conversation_id="cid_1",
            ),
        ),
        http_transport=open_platform_server.build_transport(),
        clock=mock_clock,
    )

    assert isinstance(feishu_adapter.transport, FeishuTransport)
    assert isinstance(dingtalk_adapter.transport, DingTalkTransport)

    ack_f = await feishu_adapter.dispatch_turn(make_turn_context(turn_id="t-f1", text="切换测试F"))
    ack_d = await dingtalk_adapter.dispatch_turn(
        make_turn_context(turn_id="t-d1", text="切换测试D")
    )
    assert ack_f.accepted is True
    assert ack_d.accepted is True
    assert open_platform_server.feishu_send_calls == 1
    assert open_platform_server.dingtalk_send_calls == 1

    await feishu_adapter.close()
    await dingtalk_adapter.close()


async def test_outbound_hosts_strictly_restricted_to_open_platform(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """M45-UT-05: 拒绝未列入白名单的任意域名，且已发起请求的 host 严格限定为开放平台域名。"""
    with pytest.raises(AdapterError) as exc_info:
        XiaodouAdapter(
            XiaodouConfig(
                transport_mode=TransportMode.FEISHU,
                feishu=FeishuConfig(
                    base_url="https://unauthorized.private-client.invalid",
                    app_id="cli_1",
                    app_secret="sec_1",
                ),
            )
        )
    assert exc_info.value.code == AdapterErrorCode.PERMISSION_DENIED

    # 显式配置允许的测试桩主机可以放行
    stub_adapter = XiaodouAdapter(
        XiaodouConfig(
            transport_mode=TransportMode.FEISHU,
            allowed_hosts=["mock.feishu.local"],
            feishu=FeishuConfig(
                base_url="http://mock.feishu.local",
                app_id="cli_1",
                app_secret="sec_1",
                chat_id="oc_1",
            ),
        ),
        http_transport=open_platform_server.build_transport(),
        clock=mock_clock,
    )
    await stub_adapter.dispatch_turn(make_turn_context(text="白名单测试桩验证"))
    assert all(req["host"] == "mock.feishu.local" for req in open_platform_server.requests)
    assert all("x-private" not in req["headers"] for req in open_platform_server.requests)
    await stub_adapter.close()


async def test_missing_credentials_isolated_health_and_dispatch(
    mock_clock: MutableClock,
) -> None:
    """M45-UT-10: 未配置凭据时 health_check 返回 UNAVAILABLE，dispatch_turn 拒发而不崩溃。"""
    adapter = XiaodouAdapter(clock=mock_clock)
    health = await adapter.health_check()
    assert health.healthy is False
    assert health.status == HealthState.UNAVAILABLE
    assert "凭据" in health.detail

    with pytest.raises(AdapterError) as exc_info:
        await adapter.dispatch_turn(make_turn_context(text="缺凭据派活"))
    assert exc_info.value.code == AdapterErrorCode.AUTH_INVALID
    await adapter.close()


async def test_submit_approval_deny_aborts_outbound_send(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """M45-UT-13: 物理审批拒绝/超时后绝不调用外部业务发送端点，仅同步中止状态；批准后方放行。"""
    adapter = XiaodouAdapter(
        XiaodouConfig(
            transport_mode=TransportMode.FEISHU,
            feishu=FeishuConfig(
                app_id="cli_1",
                app_secret="sec_feishu_approval",
                chat_id="oc_1",
            ),
        ),
        http_transport=open_platform_server.build_transport(),
        clock=mock_clock,
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    # 1. 登记待审批高危操作并由物理终端拒绝
    deny_id = "11111111-1111-4111-8111-111111111111"
    adapter.register_pending_approval(
        approval_id=deny_id,
        session_id="oc_1",
        pending_text="高危外部发送正文-绝不可发出",
        task_id="task-deny-1",
    )
    deny_ack = await adapter.submit_approval(
        deny_id,
        make_approval_decision(approval_id=deny_id, decision=ApprovalDecisionValue.DENY),
    )
    assert deny_ack.accepted is True
    assert deny_ack.approval_id == deny_id
    # 核心硬断言：业务消息发送端点调用次数严格为 0，仅审批中止通知被记录
    assert open_platform_server.feishu_send_calls == 0
    assert open_platform_server.feishu_approval_notify_calls == 1
    assert adapter.transport.approval_notices[-1]["aborted_outbound"] is True

    # 若后续仍有回合试图绑定已被拒绝的审批号，必须直接拦截且零外发
    with pytest.raises(AdapterError) as blocked_exc:
        await adapter.dispatch_turn(
            TurnContext(
                turn_id="t-blocked",
                node_id="esp32-1",
                bot_id="bytedance-xiaodou",
                session_id="oc_1",
                modality=TurnModality.TEXT,
                text="企图绕过已拒绝审批",
                origin_widget=OriginWidget(
                    widget_id="btn-1",
                    interaction_id="22222222-2222-4222-8222-222222222222",
                    option_index=0,
                    approval_id=deny_id,
                ),
            )
        )
    assert blocked_exc.value.code == AdapterErrorCode.PERMISSION_DENIED
    assert open_platform_server.feishu_send_calls == 0

    # 2. 批准路径则正常放行发送业务消息
    approve_id = "33333333-3333-4333-8333-333333333333"
    adapter.register_pending_approval(
        approval_id=approve_id,
        session_id="oc_1",
        pending_text="经物理按钮批准的安全业务消息",
        task_id="task-approve-1",
    )
    approve_ack = await adapter.submit_approval(
        approve_id,
        make_approval_decision(approval_id=approve_id, decision=ApprovalDecisionValue.APPROVE),
    )
    assert approve_ack.accepted is True
    assert open_platform_server.feishu_send_calls == 1
    await adapter.close()


async def test_concurrent_turns_cancel_and_unsupported_voice(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """M45-UT-14: 并发派活、任务取消、空白入参校验、实时语音拒绝、开放连接器预留位与扩展脱敏。"""
    adapter = XiaodouAdapter(
        XiaodouConfig(
            transport_mode=TransportMode.DINGTALK,
            dingtalk=DingTalkConfig(
                app_key="dk_1",
                app_secret="sec_ding_concurrent",
                open_conversation_id="cid_1",
            ),
        ),
        http_transport=open_platform_server.build_transport(),
        clock=mock_clock,
    )

    # 1. 空白文本模态拦截
    with pytest.raises(AdapterError) as bad_turn:
        await adapter.dispatch_turn(make_turn_context(text="   "))
    assert bad_turn.value.code == AdapterErrorCode.INVALID_TURN_CONTEXT

    # 2. 并发派活与取消
    acks = await asyncio.gather(
        adapter.dispatch_turn(make_turn_context(turn_id="c1", text="并发任务1")),
        adapter.dispatch_turn(make_turn_context(turn_id="c2", text="并发任务2")),
        adapter.dispatch_turn(make_turn_context(turn_id="c3", text="并发任务3")),
    )
    assert len(acks) == 3
    cancel_1 = await adapter.cancel_task(acks[0].task_id)
    assert cancel_1.cancelled is True
    assert cancel_1.final_state == CancelFinalState.CANCELLED
    cancel_again = await adapter.cancel_task(acks[0].task_id)
    assert cancel_again.cancelled is False
    assert cancel_again.final_state == CancelFinalState.ALREADY_FINISHED

    with pytest.raises(AdapterError) as missing_task:
        await adapter.cancel_task("nonexistent-task")
    assert missing_task.value.code == AdapterErrorCode.TASK_NOT_FOUND

    # 3. 实时语音流明确抛出 UNSUPPORTED_CAPABILITY
    with pytest.raises(AdapterError) as voice_exc:
        await adapter.open_voice_stream(
            VoiceSessionInput(
                session_id="s-1",
                node_id="n-1",
                sample_rate=16000,
                codec=VoiceCodec.OPUS,
            )
        )
    assert voice_exc.value.code == AdapterErrorCode.UNSUPPORTED_CAPABILITY

    # 4. 开放连接器演进预留位验证
    reserved_adapter = XiaodouAdapter(
        XiaodouConfig(transport_mode=TransportMode.OPEN_CONNECTOR),
        clock=mock_clock,
    )
    assert isinstance(reserved_adapter.transport, OpenConnectorReservedTransport)
    res_health = await reserved_adapter.health_check()
    assert res_health.healthy is False
    assert res_health.status == HealthState.UNAVAILABLE
    with pytest.raises(AdapterError) as res_voice:
        await reserved_adapter.transport.send_message(session_id="s1", text="hi")
    assert res_voice.value.code == AdapterErrorCode.UNSUPPORTED_CAPABILITY

    # 5. 扩展脱敏键覆盖校验
    raw_payload = {
        "tenant_access_token": "t-feishu-raw-12345678",
        "appSecret": "my-ding-secret-999",
        "accessToken": "dt-token-raw-abc",
        "x-acs-dingtalk-access-token": "dt-header-secret",
        "nested": {"robot_secret": "rb-sec-111", "note": "ok"},
    }
    redacted = redact_xiaodou_mapping(raw_payload, extra_secrets=["raw-bare-secret-007"])
    assert redacted["tenant_access_token"] == "***"
    assert redacted["appSecret"] == "***"
    assert redacted["accessToken"] == "***"
    assert redacted["x-acs-dingtalk-access-token"] == "***"
    assert redacted["nested"]["robot_secret"] == "***"
    assert redacted["nested"]["note"] == "ok"
    assert "raw-bare-secret-007" not in redact_xiaodou_text(
        "leak raw-bare-secret-007", extra_secrets=["raw-bare-secret-007"]
    )

    await adapter.close()
    await reserved_adapter.close()
