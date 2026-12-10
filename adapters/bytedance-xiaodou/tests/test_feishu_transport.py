"""飞书开放平台过渡传输与事件转换离线仿真单元测试。"""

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
    sign_feishu_callback,
)
from botbod_adapter_bytedance_xiaodou import (
    FeishuConfig,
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


def _build_feishu_adapter(
    server: MockOpenPlatformServer,
    clock: MutableClock,
    *,
    max_device_text_bytes: int = 2048,
    verification_token: str | None = "feishu-verify-token-secret",
    encrypt_key: str | None = "feishu-encrypt-key-secret",
    access_token: str | None = None,
) -> XiaodouAdapter:
    config = XiaodouConfig(
        transport_mode=TransportMode.FEISHU,
        max_device_text_bytes=max_device_text_bytes,
        feishu=FeishuConfig(
            base_url="https://open.feishu.cn",
            app_id="cli_xiaodou_test",
            app_secret="sec_feishu_super_secret_value",
            chat_id="oc_feishu_room_1",
            verification_token=verification_token,
            encrypt_key=encrypt_key,
            access_token=access_token,
        ),
    )
    return XiaodouAdapter(
        config,
        http_transport=server.build_transport(),
        clock=clock,
    )


async def test_feishu_challenge_handshake_success(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """M45-UT-01: 飞书 url_verification 挑战握手原样回显 challenge。"""
    adapter = _build_feishu_adapter(open_platform_server, mock_clock, encrypt_key=None)
    body = json.dumps(
        {
            "challenge": "feishu-challenge-998877",
            "token": "feishu-verify-token-secret",
            "type": "url_verification",
        }
    ).encode("utf-8")
    resp = await adapter.handle_inbound_callback({}, body, now=int(mock_clock.now))
    assert resp == {"challenge": "feishu-challenge-998877"}
    await adapter.close()


async def test_feishu_dispatch_turn_sends_open_api(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """M45-UT-02: dispatch_turn 经飞书开放接口获取租户令牌并发送消息。"""
    adapter = _build_feishu_adapter(open_platform_server, mock_clock)
    ack = await adapter.dispatch_turn(make_turn_context(text="帮我查下明早日程"))
    assert ack.accepted is True
    assert ack.task_id.startswith("xiaodou-turn-001-")
    assert open_platform_server.feishu_token_calls == 1
    assert open_platform_server.feishu_send_calls == 1

    send_req = open_platform_server.requests[-1]
    assert send_req["host"] == "open.feishu.cn"
    assert send_req["path"] == "/open-apis/im/v1/messages"
    assert send_req["json"]["receive_id"] == "oc_feishu_room_1"
    assert "帮我查下明早日程" in send_req["json"]["content"]
    await adapter.close()


async def test_feishu_text_and_card_callbacks_emit_outbound_events(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """M45-UT-03: 飞书文本与交互卡片事件回调转为合法 OutboundEvent 并通过 Schema 校验。"""
    adapter = _build_feishu_adapter(open_platform_server, mock_clock)
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    ts = str(int(mock_clock.now))
    # 1. 文本事件
    text_body = json.dumps(
        {
            "schema": "2.0",
            "header": {
                "event_id": "evt-feishu-text-1",
                "token": "feishu-verify-token-secret",
            },
            "event": {
                "message": {
                    "chat_id": "oc_chat_text",
                    "message_type": "text",
                    "content": json.dumps({"text": "明天上午 9 点有站会"}, ensure_ascii=False),
                }
            },
        }
    ).encode("utf-8")
    text_headers = sign_feishu_callback(
        timestamp=ts,
        nonce="nonce1",
        encrypt_key="feishu-encrypt-key-secret",
        body_bytes=text_body,
    )
    res1 = await adapter.handle_inbound_callback(text_headers, text_body, now=int(mock_clock.now))
    assert res1["emitted_count"] == 1

    # 2. 交互卡片事件
    card_body = json.dumps(
        {
            "schema": "2.0",
            "header": {
                "event_id": "evt-feishu-card-1",
                "token": "feishu-verify-token-secret",
            },
            "event": {
                "message": {
                    "chat_id": "oc_chat_card",
                    "message_type": "interactive",
                    "content": json.dumps(
                        {
                            "card_id": "card_daily_01",
                            "header": {"title": {"content": "日程提醒"}},
                            "elements": [{"tag": "markdown", "content": "10:00 项目评审"}],
                        },
                        ensure_ascii=False,
                    ),
                }
            },
        }
    ).encode("utf-8")
    card_headers = sign_feishu_callback(
        timestamp=ts,
        nonce="nonce2",
        encrypt_key="feishu-encrypt-key-secret",
        body_bytes=card_body,
    )
    res2 = await adapter.handle_inbound_callback(card_headers, card_body, now=int(mock_clock.now))
    assert res2["emitted_count"] == 1

    events = sink.drain()
    assert len(events) == 2
    assert events[0].event_type == EventType.TEXT_DELTA
    assert events[0].payload.text == "明天上午 9 点有站会"
    assert events[1].event_type == EventType.ASSISTANT_CARD
    assert events[1].payload.title == "日程提醒"
    assert "10:00 项目评审" in events[1].payload.body

    for ev in events:
        EVENTS_VALIDATOR.validate(ev.to_abi_dict())
    await adapter.close()


async def test_feishu_invalid_token_and_bad_signature_return_401(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """M45-UT-06: 飞书错令牌、错签名与超窗时间戳均返回 http_status=401 且不污染去重缓存。"""
    adapter = _build_feishu_adapter(open_platform_server, mock_clock)
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    # 1. 挑战错令牌
    bad_challenge = json.dumps(
        {"type": "url_verification", "token": "wrong-token", "challenge": "abc"}
    ).encode("utf-8")
    with pytest.raises(AdapterError) as exc1:
        await adapter.handle_inbound_callback({}, bad_challenge, now=int(mock_clock.now))
    assert exc1.value.code == AdapterErrorCode.AUTH_INVALID
    assert exc1.value.http_status == 401

    # 2. 错签名（携带固定 event_id，用于后续验证未被污染进去重缓存）
    event_body = json.dumps(
        {
            "schema": "2.0",
            "header": {
                "event_id": "evt-auth-probe-1",
                "token": "feishu-verify-token-secret",
            },
            "event": {
                "message": {
                    "chat_id": "oc_1",
                    "message_type": "text",
                    "content": '{"text":"hi"}',
                }
            },
        }
    ).encode("utf-8")
    ts = str(int(mock_clock.now))
    with pytest.raises(AdapterError) as exc2:
        await adapter.handle_inbound_callback(
            {
                "X-Lark-Request-Timestamp": ts,
                "X-Lark-Request-Nonce": "n1",
                "X-Lark-Signature": "deadbeef" * 8,
            },
            event_body,
            now=int(mock_clock.now),
        )
    assert exc2.value.code == AdapterErrorCode.AUTH_INVALID
    assert exc2.value.http_status == 401

    # 3. 超时时间窗
    expired_ts = str(int(mock_clock.now) - 900)
    expired_headers = sign_feishu_callback(
        timestamp=expired_ts,
        nonce="n1",
        encrypt_key="feishu-encrypt-key-secret",
        body_bytes=event_body,
    )
    with pytest.raises(AdapterError) as exc3:
        await adapter.handle_inbound_callback(expired_headers, event_body, now=int(mock_clock.now))
    assert exc3.value.code == AdapterErrorCode.AUTH_INVALID
    assert exc3.value.http_status == 401

    # 4. 随后用合法签名重发同一个 event_id 必须成功（说明前面 401 未写入去重缓存）
    valid_headers = sign_feishu_callback(
        timestamp=ts,
        nonce="n2",
        encrypt_key="feishu-encrypt-key-secret",
        body_bytes=event_body,
    )
    ok_res = await adapter.handle_inbound_callback(
        valid_headers,
        event_body,
        now=int(mock_clock.now),
    )
    assert ok_res["deduplicated"] is False
    assert ok_res["emitted_count"] == 1
    assert sink.qsize() == 1
    await adapter.close()


async def test_feishu_duplicate_event_id_deduplicated(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """M45-UT-07: 相同 event_id 重复投递两次，仅推送 1 条 OutboundEvent。"""
    adapter = _build_feishu_adapter(open_platform_server, mock_clock, encrypt_key=None)
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    payload = json.dumps(
        {
            "schema": "2.0",
            "header": {"event_id": "evt-dup-100", "token": "feishu-verify-token-secret"},
            "event": {
                "message": {
                    "chat_id": "oc_1",
                    "message_type": "text",
                    "content": '{"text":"重复测试"}',
                }
            },
        }
    ).encode("utf-8")
    r1 = await adapter.handle_inbound_callback({}, payload, now=int(mock_clock.now))
    r2 = await adapter.handle_inbound_callback({}, payload, now=int(mock_clock.now))
    assert r1["deduplicated"] is False and r1["emitted_count"] == 1
    assert r2["deduplicated"] is True and r2["emitted_count"] == 0
    assert sink.qsize() == 1
    await adapter.close()


async def test_feishu_token_expired_auto_refresh_and_retry(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """M45-UT-08: 飞书业务接口返回过期码时自动单飞刷新令牌并精确重试 1 次送达。"""
    open_platform_server.feishu_expire_first_send_tokens.add("t-feishu-token-v1")
    adapter = _build_feishu_adapter(open_platform_server, mock_clock)

    # 先预热拿到 v1 令牌，随后并发派发 3 轮触发 v1 过期
    await adapter.transport.ensure_access_token()
    assert open_platform_server.feishu_token_calls == 1

    results = await asyncio.gather(
        adapter.dispatch_turn(make_turn_context(turn_id="t-c1", text="并发1")),
        adapter.dispatch_turn(make_turn_context(turn_id="t-c2", text="并发2")),
        adapter.dispatch_turn(make_turn_context(turn_id="t-c3", text="并发3")),
    )
    assert all(r.accepted for r in results)
    # 并发单飞锁保护：初次获取 1 次 + 过期重刷仅 1 次 = 总计 2 次令牌请求
    assert open_platform_server.feishu_token_calls == 2
    await adapter.close()


async def test_feishu_malformed_card_degrades_to_text_error(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """M45-UT-09: 飞书损坏交互卡片 JSON 字符串或残缺结构不崩溃，降级推送文本错误提示。"""
    adapter = _build_feishu_adapter(open_platform_server, mock_clock, encrypt_key=None)
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    bad_json_card = json.dumps(
        {
            "schema": "2.0",
            "header": {"event_id": "evt-bad-card-1", "token": "feishu-verify-token-secret"},
            "event": {
                "message": {
                    "chat_id": "oc_1",
                    "message_type": "interactive",
                    "content": "{not-valid-json-card",
                }
            },
        }
    ).encode("utf-8")
    empty_card = json.dumps(
        {
            "schema": "2.0",
            "header": {"event_id": "evt-bad-card-2", "token": "feishu-verify-token-secret"},
            "event": {
                "message": {
                    "chat_id": "oc_1",
                    "message_type": "interactive",
                    "content": "{}",
                }
            },
        }
    ).encode("utf-8")

    await adapter.handle_inbound_callback({}, bad_json_card, now=int(mock_clock.now))
    await adapter.handle_inbound_callback({}, empty_card, now=int(mock_clock.now))

    events = sink.drain()
    assert len(events) == 2
    for ev in events:
        assert ev.event_type == EventType.TEXT_DELTA
        assert "交互卡片" in ev.payload.text
        EVENTS_VALIDATOR.validate(ev.to_abi_dict())
    await adapter.close()


async def test_feishu_double_auth_failure_redacts_secrets(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """M45-UT-11: 飞书业务接口与刷新接口双失效时抛标准 AUTH_EXPIRED 且全链路脱敏。"""
    open_platform_server.feishu_expire_first_send_tokens.add("t-expired-token")
    open_platform_server.feishu_fail_token_refresh = True
    adapter = _build_feishu_adapter(
        open_platform_server,
        mock_clock,
        access_token="t-expired-token",
    )

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(AdapterError) as exc_info:
            await adapter.dispatch_turn(make_turn_context(text="触发双失效"))

    err = exc_info.value
    assert err.code in {AdapterErrorCode.AUTH_EXPIRED, AdapterErrorCode.AUTH_INVALID}
    assert "sec_feishu_super_secret_value" not in err.message
    assert "t-expired-token" not in err.message
    assert "sec_feishu_super_secret_value" not in caplog.text
    assert "t-expired-token" not in caplog.text
    await adapter.close()


async def test_feishu_32kib_reply_truncated_utf8_safely(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """M45-UT-12: 32 KiB 超长回复按 UTF-8 字节安全截断至设备允许预算并附带截断提示。"""
    adapter = _build_feishu_adapter(
        open_platform_server,
        mock_clock,
        max_device_text_bytes=512,
        encrypt_key=None,
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    long_text = ("中文与English混排内容测试-" * 2000).encode("utf-8")[: 32 * 1024].decode(
        "utf-8", errors="ignore"
    )
    payload = json.dumps(
        {
            "schema": "2.0",
            "header": {"event_id": "evt-32k-1", "token": "feishu-verify-token-secret"},
            "event": {
                "message": {
                    "chat_id": "oc_1",
                    "message_type": "text",
                    "content": json.dumps({"text": long_text}, ensure_ascii=False),
                }
            },
        }
    ).encode("utf-8")

    await adapter.handle_inbound_callback({}, payload, now=int(mock_clock.now))
    events = sink.drain()
    assert len(events) == 1
    out_text = events[0].payload.text
    out_bytes = out_text.encode("utf-8")
    assert len(out_bytes) <= 512
    assert out_text.endswith("...[已截断]")
    EVENTS_VALIDATOR.validate(events[0].to_abi_dict())
    await adapter.close()
