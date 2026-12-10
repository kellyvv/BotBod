"""第 3 轮边界安全加固与回归单元测试。"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import httpx
import pytest
from _xiaodou_test_support import (
    MockOpenPlatformServer,
    MutableClock,
    make_approval_decision,
    sign_dingtalk_callback,
)
from botbod_adapter_bytedance_xiaodou import (
    DEFAULT_DINGTALK_ALLOWED_HOSTS,
    DEFAULT_FEISHU_ALLOWED_HOSTS,
    DingTalkConfig,
    FeishuConfig,
    OpenConnectorConfig,
    TransportMode,
    XiaodouAdapter,
    XiaodouConfig,
    XiaodouRedactingFilter,
    validate_outbound_base_url,
)
from botbod_adapter_bytedance_xiaodou._sdk_compat import (
    AdapterError,
    AdapterErrorCode,
    ApprovalDecisionValue,
    AsyncQueueEventSink,
    EventType,
    OriginWidget,
    TurnContext,
    TurnModality,
)
from jsonschema import Draft202012Validator

REPO_ROOT = Path(__file__).resolve().parents[3]
EVENTS_SCHEMA = json.loads(
    (REPO_ROOT / "spec" / "adapter-abi" / "v1" / "events.schema.json").read_text(encoding="utf-8")
)
EVENTS_VALIDATOR = Draft202012Validator(EVENTS_SCHEMA)


async def test_ssrf_exotic_ip_formats_and_trailing_dot_blocked() -> None:
    """R3-SEC-01: 拦截十进制/十六进制/八进制/简写 IP 及带尾点全限定域名绕过。"""
    exotic_and_trailing_dot_cases = [
        ("https://2852039166", "2852039166"),
        ("http://2852039166", "2852039166"),
        ("https://0xa9fea9fe", "0xa9fea9fe"),
        ("https://0x7f.0.0.1", "0x7f.0.0.1"),
        ("https://0251.0376.0251.0376", "0251.0376.0251.0376"),
        ("https://0177.0.0.1", "0177.0.0.1"),
        ("https://127.1", "127.1"),
        ("https://169.254.169.254.", "169.254.169.254."),
        ("https://metadata.google.internal.", "metadata.google.internal."),
        ("https://secret.internal.", "secret.internal."),
        ("https://localhost.", "localhost."),
        ("https://open.feishu.cn.", "open.feishu.cn."),
        ("https://api.dingtalk.com.", "api.dingtalk.com."),
    ]
    for bad_url, bad_host in exotic_and_trailing_dot_cases:
        with pytest.raises(AdapterError) as feishu_exc:
            validate_outbound_base_url(
                bad_url,
                default_hosts=DEFAULT_FEISHU_ALLOWED_HOSTS,
                extra_allowed_hosts=[bad_host],
            )
        assert feishu_exc.value.code == AdapterErrorCode.PERMISSION_DENIED, bad_url

        with pytest.raises(AdapterError) as ding_exc:
            validate_outbound_base_url(
                bad_url,
                default_hosts=DEFAULT_DINGTALK_ALLOWED_HOSTS,
                extra_allowed_hosts=[bad_host],
            )
        assert ding_exc.value.code == AdapterErrorCode.PERMISSION_DENIED, bad_url

        with pytest.raises(AdapterError) as oc_exc:
            OpenConnectorConfig(endpoint_url=bad_url, allowed_hosts=[bad_host])
        assert oc_exc.value.code == AdapterErrorCode.PERMISSION_DENIED, bad_url

    # 标准本地测试回环与本地测试桩在显式放行后仍正常通过
    valid_local_cases = [
        ("http://127.0.0.1", "127.0.0.1"),
        ("http://127.0.0.1:18080", "127.0.0.1"),
        ("http://[::1]:18080", "::1"),
        ("http://localhost", "localhost"),
        ("https://mock.feishu.local", "mock.feishu.local"),
        ("http://mock.feishu.local", "mock.feishu.local"),
    ]
    for ok_url, ok_host in valid_local_cases:
        assert (
            validate_outbound_base_url(
                ok_url,
                default_hosts=DEFAULT_FEISHU_ALLOWED_HOSTS,
                extra_allowed_hosts=[ok_host],
            )
            == ok_url
        )


async def test_approval_4096_eviction_preserves_aborted_rejection(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """R3-SEC-02: 超过 4096 条全 DENY 触发淘汰后，早期已拒绝审批仍不可重放复活或绕过派活。"""
    adapter = XiaodouAdapter(
        XiaodouConfig(
            transport_mode=TransportMode.FEISHU,
            feishu=FeishuConfig(app_id="cli_evict", app_secret="sec_evict", chat_id="oc_1"),
        ),
        http_transport=open_platform_server.build_transport(),
        clock=mock_clock,
    )

    victim_cases = [
        ("10000000-0000-4000-8000-000000000001", ApprovalDecisionValue.DENY),
        ("10000000-0000-4000-8000-000000000002", ApprovalDecisionValue.TIMEOUT),
        ("10000000-0000-4000-8000-000000000003", ApprovalDecisionValue.CANCELLED),
    ]
    for vid, decision_val in victim_cases:
        adapter.register_pending_approval(
            approval_id=vid,
            session_id="oc_1",
            pending_text=f"绝对禁止发送-{vid}",
        )
        await adapter.submit_approval(
            vid,
            make_approval_decision(approval_id=vid, decision=decision_val),
        )

    assert open_platform_server.feishu_send_calls == 0

    # 连续写入并拒绝 4100 条审批单，强制触发 4096 上限淘汰早期已中止记录
    for idx in range(4100):
        bulk_id = f"{idx + 1:08x}-1111-4111-8111-000000000000"
        adapter.register_pending_approval(
            approval_id=bulk_id,
            session_id="oc_1",
            pending_text="bulk-blocked",
        )
        await adapter.submit_approval(
            bulk_id,
            make_approval_decision(approval_id=bulk_id, decision=ApprovalDecisionValue.DENY),
        )

    assert len(adapter._approvals) <= 4096
    assert open_platform_server.feishu_send_calls == 0

    # 确认受害审批单已从活跃字典淘汰但保留在不可逆淘汰黑名单中，所有重放与派活均被硬拦截
    for vid, _ in victim_cases:
        assert vid not in adapter._approvals
        assert vid in adapter._evicted_aborted_ids

        with pytest.raises(AdapterError) as replay_exc:
            await adapter.submit_approval(
                vid,
                make_approval_decision(approval_id=vid, decision=ApprovalDecisionValue.APPROVE),
            )
        assert replay_exc.value.code == AdapterErrorCode.PERMISSION_DENIED

        with pytest.raises(AdapterError) as rereg_exc:
            adapter.register_pending_approval(
                approval_id=vid,
                session_id="oc_1",
                pending_text="企图复活重登记",
            )
        assert rereg_exc.value.code == AdapterErrorCode.PERMISSION_DENIED

        with pytest.raises(AdapterError) as dispatch_exc:
            await adapter.dispatch_turn(
                TurnContext(
                    turn_id=f"turn-{vid}",
                    node_id="esp32-1",
                    bot_id="bytedance-xiaodou",
                    session_id="oc_1",
                    modality=TurnModality.TEXT,
                    text="企图在淘汰后绕过审批发送",
                    origin_widget=OriginWidget(
                        widget_id="btn-1",
                        interaction_id="88888888-8888-4888-8888-888888888888",
                        option_index=0,
                        approval_id=vid,
                    ),
                )
            )
        assert dispatch_exc.value.code == AdapterErrorCode.PERMISSION_DENIED

    assert open_platform_server.feishu_send_calls == 0
    await adapter.close()


async def test_nested_card_mapping_without_content_key_degrades(
    mock_clock: MutableClock,
) -> None:
    """R3-SEC-03: 飞书与钉钉交互卡片遇到无 content 键或空 content 的嵌套字典时强制降级。"""
    feishu_adapter = XiaodouAdapter(
        XiaodouConfig(
            transport_mode=TransportMode.FEISHU,
            feishu=FeishuConfig(verification_token="vtok"),
        ),
        clock=mock_clock,
    )
    feishu_sink = AsyncQueueEventSink()
    await feishu_adapter.subscribe_events(feishu_sink)

    feishu_malformed_cards = [
        (
            "evt-f-no-content-title",
            {
                "header": {"title": {"unexpected_dict_no_content": 1}},
                "elements": [{"tag": "markdown", "content": "正常正文"}],
            },
        ),
        (
            "evt-f-no-content-elem-text",
            {
                "header": {"title": {"content": "正常标题"}},
                "elements": [{"text": {"unexpected": 123}}],
            },
        ),
        (
            "evt-f-none-content-title",
            {
                "header": {"title": {"content": None}},
                "elements": [{"tag": "markdown", "content": "正常正文"}],
            },
        ),
    ]
    for evt_id, card_payload in feishu_malformed_cards:
        body = json.dumps(
            {
                "schema": "2.0",
                "header": {"event_id": evt_id, "token": "vtok"},
                "event": {
                    "message": {
                        "chat_id": "oc_1",
                        "message_type": "interactive",
                        "content": json.dumps(card_payload, ensure_ascii=False),
                    }
                },
            },
            ensure_ascii=False,
        ).encode("utf-8")
        res = await feishu_adapter.handle_inbound_callback({}, body, now=int(mock_clock.now))
        assert res["emitted_count"] == 1
        ev = feishu_sink.drain()[0]
        assert ev.event_type == EventType.TEXT_DELTA, evt_id
        assert "交互卡片" in ev.payload.text
        EVENTS_VALIDATOR.validate(ev.to_abi_dict())

    # 合法飞书嵌套字典（含标量 content 键）必须仍正常解析为 ASSISTANT_CARD
    valid_feishu_body = json.dumps(
        {
            "schema": "2.0",
            "header": {"event_id": "evt-f-valid-card", "token": "vtok"},
            "event": {
                "message": {
                    "chat_id": "oc_1",
                    "message_type": "interactive",
                    "content": json.dumps(
                        {
                            "header": {"title": {"tag": "plain_text", "content": "合法标题"}},
                            "elements": [
                                {"tag": "div", "text": {"tag": "plain_text", "content": "合法正文"}}
                            ],
                        },
                        ensure_ascii=False,
                    ),
                }
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")
    await feishu_adapter.handle_inbound_callback({}, valid_feishu_body, now=int(mock_clock.now))
    valid_ev = feishu_sink.drain()[0]
    assert valid_ev.event_type == EventType.ASSISTANT_CARD
    assert valid_ev.payload.title == "合法标题"
    assert valid_ev.payload.body == "合法正文"
    EVENTS_VALIDATOR.validate(valid_ev.to_abi_dict())
    await feishu_adapter.close()

    # 钉钉无 content 键的 header.title 嵌套字典同样必须触发 CARD_DEGRADED
    ding_adapter = XiaodouAdapter(
        XiaodouConfig(
            transport_mode=TransportMode.DINGTALK,
            dingtalk=DingTalkConfig(signing_secret="ding_sec_r3"),
        ),
        clock=mock_clock,
    )
    ding_sink = AsyncQueueEventSink()
    await ding_adapter.subscribe_events(ding_sink)
    ts_ms = str(int(mock_clock.now) * 1000)
    ding_headers = sign_dingtalk_callback(timestamp_ms=ts_ms, signing_secret="ding_sec_r3")
    ding_body = json.dumps(
        {
            "eventId": "dt-no-content-header-title",
            "conversationId": "cid_1",
            "msgtype": "interactiveCard",
            "cardData": {
                "header": {"title": {"unexpected_dict_no_content": 1}},
                "markdown": "正常正文",
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")
    await ding_adapter.handle_inbound_callback(ding_headers, ding_body, now=int(mock_clock.now))
    degraded_d = ding_sink.drain()[0]
    assert degraded_d.event_type == EventType.TEXT_DELTA
    assert "交互卡片" in degraded_d.payload.text
    EVENTS_VALIDATOR.validate(degraded_d.to_abi_dict())
    await ding_adapter.close()


async def test_models_sublogger_included_in_redaction_filter(
    mock_clock: MutableClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R3-SEC-04: 确认 .models 子模块日志器已纳入脱敏过滤器，对静态密钥和动态令牌全掩码。"""

    async def _token_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/open-apis/auth/v3/tenant_access_token/internal":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "tenant_access_token": "OPAQUE_MODELS_DYN_TOK_998877",
                    "expire": 3600,
                },
            )
        return httpx.Response(404)

    adapter = XiaodouAdapter(
        XiaodouConfig(
            transport_mode=TransportMode.FEISHU,
            feishu=FeishuConfig(app_id="cli_models_log", app_secret="STATIC_MODELS_SEC_1122"),
        ),
        http_transport=httpx.MockTransport(_token_handler),
        clock=mock_clock,
    )
    dyn_token = await adapter.transport.ensure_access_token()
    assert dyn_token == "OPAQUE_MODELS_DYN_TOK_998877"

    models_logger = logging.getLogger("botbod_adapter_bytedance_xiaodou.models")
    assert sum(isinstance(f, XiaodouRedactingFilter) for f in models_logger.filters) == 1

    with caplog.at_level(logging.INFO):
        models_logger.warning("models debug sec=%s tok=%s", "STATIC_MODELS_SEC_1122", dyn_token)

    assert "STATIC_MODELS_SEC_1122" not in caplog.text
    assert "OPAQUE_MODELS_DYN_TOK_998877" not in caplog.text
    await adapter.close()
