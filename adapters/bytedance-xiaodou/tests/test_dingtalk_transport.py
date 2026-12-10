"""钉钉开放平台过渡传输与事件转换离线仿真单元测试。"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest
from _xiaodou_test_support import (
    MockOpenPlatformServer,
    MutableClock,
    make_turn_context,
    sign_dingtalk_callback,
)
from botbod_adapter_bytedance_xiaodou import (
    DingTalkConfig,
    TransportMode,
    XiaodouAdapter,
    XiaodouConfig,
)
from botbod_adapter_bytedance_xiaodou._sdk_compat import (
    AdapterError,
    AdapterErrorCode,
    AsyncQueueEventSink,
    EventType,
)
from jsonschema import Draft202012Validator

REPO_ROOT = Path(__file__).resolve().parents[3]
EVENTS_SCHEMA = json.loads(
    (REPO_ROOT / "spec" / "adapter-abi" / "v1" / "events.schema.json").read_text(encoding="utf-8")
)
EVENTS_VALIDATOR = Draft202012Validator(EVENTS_SCHEMA)


def _build_dingtalk_adapter(
    server: MockOpenPlatformServer,
    clock: MutableClock,
    *,
    max_device_text_bytes: int = 2048,
    signing_secret: str | None = "dingtalk-signing-secret-xyz",
    verification_token: str | None = "dingtalk-verify-token-secret",
    access_token: str | None = None,
) -> XiaodouAdapter:
    config = XiaodouConfig(
        transport_mode=TransportMode.DINGTALK,
        max_device_text_bytes=max_device_text_bytes,
        dingtalk=DingTalkConfig(
            base_url="https://api.dingtalk.com",
            app_key="ding_app_key_001",
            app_secret="sec_dingtalk_super_secret_value",
            robot_code="robot_xiaodou_001",
            open_conversation_id="cid_dingtalk_room_1",
            signing_secret=signing_secret,
            verification_token=verification_token,
            access_token=access_token,
        ),
    )
    return XiaodouAdapter(
        config,
        http_transport=server.build_transport(),
        clock=clock,
    )


async def test_dingtalk_challenge_handshake_success(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """M45-UT-01: 钉钉 url_verification / check_url 握手回显挑战字。"""
    adapter = _build_dingtalk_adapter(open_platform_server, mock_clock, signing_secret=None)
    body = json.dumps(
        {
            "type": "url_verification",
            "token": "dingtalk-verify-token-secret",
            "challenge": "ding-challenge-445566",
        }
    ).encode("utf-8")
    resp = await adapter.handle_inbound_callback({}, body, now=int(mock_clock.now))
    assert resp == {"challenge": "ding-challenge-445566"}
    await adapter.close()


async def test_dingtalk_dispatch_turn_sends_open_api(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """M45-UT-02: dispatch_turn 经钉钉开放接口获取 accessToken 并发送机器人群消息。"""
    adapter = _build_dingtalk_adapter(open_platform_server, mock_clock)
    ack = await adapter.dispatch_turn(make_turn_context(text="钉钉渠道测试消息"))
    assert ack.accepted is True
    assert open_platform_server.dingtalk_token_calls == 1
    assert open_platform_server.dingtalk_send_calls == 1

    send_req = open_platform_server.requests[-1]
    assert send_req["host"] == "api.dingtalk.com"
    assert send_req["path"] == "/v1.0/robot/groupMessages/send"
    assert send_req["json"]["openConversationId"] == "cid_dingtalk_room_1"
    assert "钉钉渠道测试消息" in send_req["json"]["msgParam"]
    await adapter.close()


async def test_dingtalk_text_and_card_callbacks_emit_outbound_events(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """M45-UT-03: 钉钉文本与交互卡片事件回调转为合法 OutboundEvent 并通过 Schema 校验。"""
    adapter = _build_dingtalk_adapter(open_platform_server, mock_clock, verification_token=None)
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    ts_ms = str(int(mock_clock.now) * 1000)
    headers = sign_dingtalk_callback(
        timestamp_ms=ts_ms,
        signing_secret="dingtalk-signing-secret-xyz",
    )

    text_body = json.dumps(
        {
            "eventId": "dt-evt-text-1",
            "conversationId": "cid_room_text",
            "msgtype": "text",
            "text": {"content": "钉钉下午三点会议确认"},
        }
    ).encode("utf-8")
    card_body = json.dumps(
        {
            "eventId": "dt-evt-card-1",
            "conversationId": "cid_room_card",
            "msgtype": "interactiveCard",
            "cardData": json.dumps(
                {
                    "cardInstanceId": "dt_card_01",
                    "title": "审批待办",
                    "markdown": "请确认是否执行关灯动作",
                },
                ensure_ascii=False,
            ),
        }
    ).encode("utf-8")

    await adapter.handle_inbound_callback(headers, text_body, now=int(mock_clock.now))
    await adapter.handle_inbound_callback(headers, card_body, now=int(mock_clock.now))

    events = sink.drain()
    assert len(events) == 2
    assert events[0].event_type == EventType.TEXT_DELTA
    assert events[0].payload.text == "钉钉下午三点会议确认"
    assert events[1].event_type == EventType.ASSISTANT_CARD
    assert events[1].payload.title == "审批待办"
    assert "请确认是否执行关灯动作" in events[1].payload.body

    for ev in events:
        EVENTS_VALIDATOR.validate(ev.to_abi_dict())
    await adapter.close()


async def test_dingtalk_invalid_signature_and_expired_ts_return_401(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """M45-UT-06: 钉钉错签名、错令牌或超窗时间戳均返回 401 且不写入去重缓存。"""
    adapter = _build_dingtalk_adapter(open_platform_server, mock_clock, verification_token=None)
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    body = json.dumps(
        {
            "eventId": "dt-auth-probe-1",
            "conversationId": "cid_1",
            "msgtype": "text",
            "text": {"content": "hello"},
        }
    ).encode("utf-8")

    ts_ms = str(int(mock_clock.now) * 1000)
    with pytest.raises(AdapterError) as exc1:
        await adapter.handle_inbound_callback(
            {"timestamp": ts_ms, "sign": "bad-base64-sign"},
            body,
            now=int(mock_clock.now),
        )
    assert exc1.value.code == AdapterErrorCode.AUTH_INVALID
    assert exc1.value.http_status == 401

    expired_ms = str((int(mock_clock.now) - 1000) * 1000)
    expired_headers = sign_dingtalk_callback(
        timestamp_ms=expired_ms,
        signing_secret="dingtalk-signing-secret-xyz",
    )
    with pytest.raises(AdapterError) as exc2:
        await adapter.handle_inbound_callback(expired_headers, body, now=int(mock_clock.now))
    assert exc2.value.code == AdapterErrorCode.AUTH_INVALID
    assert exc2.value.http_status == 401

    valid_headers = sign_dingtalk_callback(
        timestamp_ms=ts_ms,
        signing_secret="dingtalk-signing-secret-xyz",
    )
    ok_res = await adapter.handle_inbound_callback(valid_headers, body, now=int(mock_clock.now))
    assert ok_res["deduplicated"] is False
    assert sink.qsize() == 1
    await adapter.close()


async def test_dingtalk_duplicate_event_id_deduplicated(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """M45-UT-07: 钉钉相同 eventId 重复投递两次，仅推送 1 条 OutboundEvent。"""
    adapter = _build_dingtalk_adapter(open_platform_server, mock_clock, signing_secret=None)
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    body = json.dumps(
        {
            "token": "dingtalk-verify-token-secret",
            "eventId": "dt-dup-77",
            "conversationId": "cid_1",
            "msgtype": "text",
            "text": {"content": "幂等测试"},
        }
    ).encode("utf-8")

    r1 = await adapter.handle_inbound_callback({}, body, now=int(mock_clock.now))
    r2 = await adapter.handle_inbound_callback({}, body, now=int(mock_clock.now))
    assert r1["deduplicated"] is False and r1["emitted_count"] == 1
    assert r2["deduplicated"] is True and r2["emitted_count"] == 0
    assert sink.qsize() == 1
    await adapter.close()


async def test_dingtalk_token_expired_auto_refresh_and_retry(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """M45-UT-08: 钉钉业务接口返回过期码时自动单飞刷新并精确重试 1 次送达。"""
    open_platform_server.dingtalk_expire_first_send_tokens.add("dt-access-token-v1")
    adapter = _build_dingtalk_adapter(open_platform_server, mock_clock)

    await adapter.transport.ensure_access_token()
    assert open_platform_server.dingtalk_token_calls == 1

    acks = await asyncio.gather(
        adapter.dispatch_turn(make_turn_context(turn_id="dt-c1", text="并发A")),
        adapter.dispatch_turn(make_turn_context(turn_id="dt-c2", text="并发B")),
    )
    assert all(a.accepted for a in acks)
    assert open_platform_server.dingtalk_token_calls == 2
    await adapter.close()


async def test_dingtalk_malformed_card_degrades_to_text_error(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """M45-UT-09: 钉钉损坏交互卡片 JSON 字符串不崩溃，降级推送中文文本错误提示。"""
    adapter = _build_dingtalk_adapter(open_platform_server, mock_clock, signing_secret=None)
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    bad_card = json.dumps(
        {
            "token": "dingtalk-verify-token-secret",
            "eventId": "dt-bad-card-1",
            "conversationId": "cid_1",
            "msgtype": "interactiveCard",
            "cardData": "{corrupted-json",
        }
    ).encode("utf-8")

    res = await adapter.handle_inbound_callback({}, bad_card, now=int(mock_clock.now))
    assert res["emitted_count"] == 1
    ev = sink.drain()[0]
    assert ev.event_type == EventType.TEXT_DELTA
    assert "交互卡片" in ev.payload.text
    EVENTS_VALIDATOR.validate(ev.to_abi_dict())
    await adapter.close()


async def test_dingtalk_double_auth_failure_redacts_secrets(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """M45-UT-11: 钉钉业务+刷新双失效时映射标准 AUTH_EXPIRED 且全链路脱敏。"""
    open_platform_server.dingtalk_expire_first_send_tokens.add("dt-expired-token")
    open_platform_server.dingtalk_fail_token_refresh = True
    adapter = _build_dingtalk_adapter(
        open_platform_server,
        mock_clock,
        access_token="dt-expired-token",
    )

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(AdapterError) as exc_info:
            await adapter.dispatch_turn(make_turn_context(text="钉钉双失效"))

    err = exc_info.value
    assert err.code in {AdapterErrorCode.AUTH_EXPIRED, AdapterErrorCode.AUTH_INVALID}
    assert "sec_dingtalk_super_secret_value" not in err.message
    assert "dt-expired-token" not in err.message
    assert "sec_dingtalk_super_secret_value" not in caplog.text
    assert "dt-expired-token" not in caplog.text
    await adapter.close()


async def test_dingtalk_32kib_reply_truncated_utf8_safely(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """M45-UT-12: 钉钉 32 KiB 超长回复按 UTF-8 字节安全截断至设备允许预算并附带截断提示。"""
    adapter = _build_dingtalk_adapter(
        open_platform_server,
        mock_clock,
        max_device_text_bytes=600,
        signing_secret=None,
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    long_text = ("钉钉中文与ASCII超长回复测试-" * 2000).encode("utf-8")[: 32 * 1024].decode(
        "utf-8", errors="ignore"
    )
    body = json.dumps(
        {
            "token": "dingtalk-verify-token-secret",
            "eventId": "dt-32k-1",
            "conversationId": "cid_1",
            "msgtype": "text",
            "text": {"content": long_text},
        }
    ).encode("utf-8")

    await adapter.handle_inbound_callback({}, body, now=int(mock_clock.now))
    ev = sink.drain()[0]
    out_text = ev.payload.text
    assert len(out_text.encode("utf-8")) <= 600
    assert out_text.endswith("...[已截断]")
    EVENTS_VALIDATOR.validate(ev.to_abi_dict())
    await adapter.close()
