"""F23 入站 Standard Webhooks 验签防重放、双密钥轮转与 8 类事件映射测试。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from botbod_adapter_grok_bot import GrokBotAdapter
from botbod_adapter_grok_bot.events import normalize_slack_event
from botbod_adapter_sdk.errors import AdapterError, AdapterErrorCode
from botbod_adapter_sdk.models import (
    AsyncQueueEventSink,
    EventType,
    OutboundEvent,
    TurnContext,
    TurnModality,
)
from botbod_adapter_sdk.webhooks import (
    WebhookBadRequestError,
    WebhookReplayError,
    WebhookUnauthorizedError,
    sign_webhook,
)
from jsonschema import Draft202012Validator


async def noop_sleep(_delay: float) -> None:
    return None


def _encode_json(data: Any) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


async def test_inbound_signature_rotation_errors_and_replay_guard(
    primary_secret: str,
    secondary_secret: str,
) -> None:
    """UT-F23-11：三头校验 400、错签/超时 401、双密钥轮转平滑放行与 5 分钟防重放。"""
    fake_clock = [1000.0]
    adapter = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_secret": primary_secret,
            "secondary_secret": secondary_secret,
            "tolerance_seconds": 300,
        },
        clock=lambda: fake_clock[0],
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    try:
        now_ts = int(time.time())
        body = _encode_json({"node_id": "bbp-f23-in", "text": "来自 Grok 的入站消息"})

        # 1. 缺失请求头 -> 400
        with pytest.raises(WebhookBadRequestError) as miss_exc:
            await adapter.handle_webhook({"webhook-id": "m1"}, body, now=now_ts)
        assert miss_exc.value.http_status == 400

        # 2. 非数字时间戳 -> 400
        with pytest.raises(WebhookBadRequestError) as ts_exc:
            await adapter.handle_webhook(
                {
                    "webhook-id": "m2",
                    "webhook-timestamp": "not-an-int",
                    "webhook-signature": "v1,abc",
                },
                body,
                now=now_ts,
            )
        assert ts_exc.value.http_status == 400

        # 3. 伪造签名 -> 401
        with pytest.raises(WebhookUnauthorizedError) as bad_sig_exc:
            await adapter.handle_webhook(
                {
                    "webhook-id": "m3",
                    "webhook-timestamp": str(now_ts),
                    "webhook-signature": "v1,aW52YWxpZC1zaWduYXR1cmU=",
                },
                body,
                now=now_ts,
            )
        assert bad_sig_exc.value.http_status == 401

        # 4. 超出 5 分钟容差窗 -> 401
        expired_headers = sign_webhook(
            primary_secret,
            body,
            msg_id="msg_expired_1",
            timestamp=now_ts - 301,
        )
        with pytest.raises(WebhookUnauthorizedError) as exp_exc:
            await adapter.handle_webhook(expired_headers, body, now=now_ts)
        assert exp_exc.value.http_status == 401

        # 5. 使用备用密钥与空格分隔多签名轮转放行
        sec_headers = sign_webhook(
            secondary_secret,
            body,
            msg_id="msg_rotate_sec",
            timestamp=now_ts,
        )
        combined_sig = f"v1,invalidDummy== {sec_headers['webhook-signature']}"
        sec_headers["webhook-signature"] = combined_sig
        resp_rot = await adapter.handle_inbound_webhook(sec_headers, body, now=now_ts)
        assert resp_rot["accepted"] is True
        assert resp_rot["duplicate"] is False

        # 6. 5 分钟内同 webhook-id 重放拦截，绝不二次派发事件
        replay_headers = sign_webhook(
            primary_secret,
            body,
            msg_id="msg_replay_once",
            timestamp=now_ts,
        )
        r1 = await adapter.handle_webhook(replay_headers, body, now=now_ts)
        r2 = await adapter.handle_webhook(replay_headers, body, now=now_ts)
        assert r1["accepted"] is True
        assert r2["accepted"] is False
        assert r2["duplicate"] is True
        assert r2["webhook_id"] == "msg_replay_once"

        with pytest.raises(WebhookReplayError) as replay_exc:
            await adapter.handle_webhook(
                replay_headers,
                body,
                now=now_ts,
                raise_on_replay=True,
            )
        assert replay_exc.value.http_status == 409

        # 仅收到第 5 步和第 6 步首次投递的 2 条事件
        delivered = sink.drain()
        assert len(delivered) == 2
        assert all(ev.event_type == EventType.TEXT_DELTA for ev in delivered)

        # 7. 超过 TTL 窗口后允许新消息复用或清理
        fake_clock[0] += 305.0
        r3 = await adapter.handle_webhook(replay_headers, body, now=now_ts)
        assert r3["accepted"] is True
        assert len(sink.drain()) == 1
    finally:
        await adapter.close()


async def test_all_8_inbound_event_types_mapped_and_schema_validated(
    repo_root: Path,
    primary_secret: str,
) -> None:
    """UT-F23-07：8 类入站载荷全部映射为 OutboundEvent 并通过 events.schema.json 校验。"""
    schema_path = repo_root / "spec" / "adapter-abi" / "v1" / "events.schema.json"
    events_schema = json.loads(schema_path.read_text(encoding="utf-8"))
    validator = Draft202012Validator(events_schema)

    adapter = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_secret": primary_secret,
        },
        http_transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={"ok": True})),
        sleep_fn=noop_sleep,
    )
    try:
        ack = await adapter.dispatch_turn(
            TurnContext(
                turn_id="turn-8ev",
                node_id="esp32-desk-01",
                bot_id="grok-bot",
                session_id="sess-8ev",
                modality=TurnModality.TEXT,
                text="触发全量 8 类事件回调",
            )
        )
        task_id = ack.task_id
        now_ts = int(time.time())

        # 先于 subscribe_events 投递入站回调，验证事件缓冲冲刷能力
        batch_payload = {
            "bot_id": "grok-bot",
            "session_id": "sess-8ev",
            "task_id": task_id,
            "node_id": "esp32-desk-01",
            "events": [
                {
                    "event_type": "agent_status",
                    "payload": {"state": "thinking", "detail": "分析中"},
                },
                {"event_type": "text_delta", "payload": {"text": "片段1", "final": False}},
                {
                    "event_type": "assistant_card",
                    "payload": {"card_id": "card-1", "title": "状态卡", "body": "一切正常"},
                },
                {
                    "event_type": "approval_prompt",
                    "payload": {
                        "approval_id": "99999999-9999-4999-8999-999999999999",
                        "interaction_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                        "title": "危险操作确认",
                        "summary": "确认执行物理继电器切换",
                        "risk_level": "high",
                    },
                },
                {
                    "event_type": "tts_audio",
                    "payload": {"mime_type": "audio/opus", "chunk_b64": "T3B1cw==", "final": True},
                },
                {
                    "event_type": "device_invoke",
                    "payload": {
                        "invoke_id": "inv-01",
                        "command": "device.led_blink",
                        "params": {"color": "cyan"},
                    },
                },
                {
                    "event_type": "task_done",
                    "payload": {"final_state": "completed", "summary_text": "全部执行完成"},
                },
                {
                    "event_type": "task_error",
                    "payload": {
                        "code": "UPSTREAM_TIMEOUT",
                        "message": f"超时且不应泄漏密钥 {primary_secret}",
                        "retryable": True,
                        "retry_after_ms": 1500,
                        "upstream_status": 504,
                    },
                },
            ],
        }
        raw_body = _encode_json(batch_payload)
        headers = sign_webhook(primary_secret, raw_body, msg_id="msg_batch_8", timestamp=now_ts)
        res = await adapter.handle_webhook(headers, raw_body, now=now_ts)
        assert res["accepted"] is True
        assert res["event_count"] == 8

        sink = AsyncQueueEventSink()
        await adapter.subscribe_events(sink)
        events = sink.drain()
        assert len(events) == 8

        seen_types = [ev.event_type for ev in events]
        assert seen_types == [
            EventType.AGENT_STATUS,
            EventType.TEXT_DELTA,
            EventType.ASSISTANT_CARD,
            EventType.APPROVAL_PROMPT,
            EventType.TTS_AUDIO,
            EventType.DEVICE_INVOKE,
            EventType.TASK_DONE,
            EventType.TASK_ERROR,
        ]

        for ev in events:
            abi_dict = ev.to_abi_dict()
            schema_errors = list(validator.iter_errors(abi_dict))
            assert not schema_errors, [e.message for e in schema_errors]

        err_ev = events[-1]
        assert err_ev.payload.code == AdapterErrorCode.UPSTREAM_TIMEOUT
        assert primary_secret not in err_ev.payload.message
        snap = await adapter.get_task_snapshot(task_id)
        assert snap is not None
        assert snap["status"] == "error"
    finally:
        await adapter.close()


async def test_minimal_inbound_backfills_session_and_node_without_overwriting_explicit(
    primary_secret: str,
) -> None:
    """极简入站载荷仅传 task_id 时自动回填原 session_id 与 node_id，显式 session_id 不被覆盖。"""
    adapter = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_secret": primary_secret,
        },
        http_transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={"ok": True})),
        sleep_fn=noop_sleep,
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    try:
        ack = await adapter.dispatch_turn(
            TurnContext(
                turn_id="turn-min-1",
                node_id="node-orig-2",
                bot_id="grok-bot",
                session_id="sess-orig-18",
                modality=TurnModality.TEXT,
                text="发起任务",
            )
        )
        now_ts = int(time.time())

        # 1. 仅传 task_id 与 text 的极简载荷
        min_body = _encode_json({"task_id": ack.task_id, "text": "极简回调"})
        await adapter.handle_webhook(
            sign_webhook(primary_secret, min_body, msg_id="msg_min_1", timestamp=now_ts),
            min_body,
            now=now_ts,
        )

        # 2. 显式传入 session_id，但省略 node_id
        exp_body = _encode_json(
            {
                "task_id": ack.task_id,
                "session_id": "sess-explicit-99",
                "text": "显式会话回调",
            }
        )
        await adapter.handle_webhook(
            sign_webhook(primary_secret, exp_body, msg_id="msg_min_2", timestamp=now_ts),
            exp_body,
            now=now_ts,
        )

        events = sink.drain()
        assert len(events) == 2
        assert events[0].session_id == "sess-orig-18"
        assert events[0].node_id == "node-orig-2"
        assert events[1].session_id == "sess-explicit-99"
        assert events[1].node_id == "node-orig-2"
    finally:
        await adapter.close()


async def test_subscribe_events_flush_preserves_order_with_concurrent_live_events(
    primary_secret: str,
) -> None:
    """subscribe_events 慢冲刷积压事件期间，并发新发射事件必须严格排队在其之后到达。"""

    class SlowOrderSink:
        def __init__(self) -> None:
            self.received: list[str] = []
            self.first_started = asyncio.Event()

        async def emit(self, event: OutboundEvent) -> None:
            self.received.append(event.payload.text)
            if event.payload.text == "hist-0":
                self.first_started.set()
            await asyncio.sleep(0.015)

    adapter = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_secret": primary_secret,
        },
        http_transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={"ok": True})),
        sleep_fn=noop_sleep,
    )
    now_ts = int(time.time())
    try:
        for i in range(3):
            body = _encode_json({"session_id": "sess-ord", "text": f"hist-{i}"})
            await adapter.handle_webhook(
                sign_webhook(primary_secret, body, msg_id=f"msg_hist_{i}", timestamp=now_ts),
                body,
                now=now_ts,
            )

        slow_sink = SlowOrderSink()
        sub_task = asyncio.create_task(adapter.subscribe_events(slow_sink))
        await slow_sink.first_started.wait()

        live_body = _encode_json({"session_id": "sess-ord", "text": "live-99"})
        live_task = asyncio.create_task(
            adapter.handle_webhook(
                sign_webhook(primary_secret, live_body, msg_id="msg_live_99", timestamp=now_ts),
                live_body,
                now=now_ts,
            )
        )
        await asyncio.gather(sub_task, live_task)

        assert slow_sink.received == ["hist-0", "hist-1", "hist-2", "live-99"]
    finally:
        await adapter.close()


async def test_inbound_task_error_redacts_xai_key_query_param_and_ignores_reserved_cls(
    primary_secret: str,
) -> None:
    """入站 task_error 必须脱敏 xai- 与 ?key=；载荷携带 cls 保留键不得崩溃。"""
    xai_key = "xai-RealXAIGrokSecretKey9876543210abcdef"
    query_secret = "QueryParamSecretValue556677"

    adapter = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_secret": primary_secret,
            "api_key": xai_key,
        },
        http_transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={"ok": True})),
        sleep_fn=noop_sleep,
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    try:
        now_ts = int(time.time())
        body = _encode_json(
            {
                "session_id": "sess-redact-in",
                "events": [
                    {
                        "event_type": "agent_status",
                        "state": "thinking",
                        "cls": "AttemptOverrideCls",
                        "detail": f"xai={xai_key}",
                    },
                    {
                        "event_type": "task_error",
                        "payload": {
                            "code": "UPSTREAM_UNAVAILABLE",
                            "message": (
                                f"bad secret {primary_secret} and {xai_key} "
                                f"at https://api.x.ai/cb?key={query_secret}"
                            ),
                        },
                    },
                ],
            }
        )
        await adapter.handle_webhook(
            sign_webhook(primary_secret, body, msg_id="msg_redact_in", timestamp=now_ts),
            body,
            now=now_ts,
        )
        events = sink.drain()
        assert len(events) == 2
        assert events[0].event_type == EventType.AGENT_STATUS
        assert xai_key not in (events[0].payload.detail or "")
        err_msg = events[1].payload.message
        assert primary_secret not in err_msg
        assert xai_key not in err_msg
        assert query_secret not in err_msg
        assert "xai-***" in err_msg
        assert "key=***" in err_msg
    finally:
        await adapter.close()


def test_normalize_slack_event_wraps_validation_error_as_protocol_error() -> None:
    """normalize_slack_event 校验失败必须包装为 AdapterError(PROTOCOL_ERROR)。"""
    with pytest.raises(AdapterError) as exc_info:
        normalize_slack_event(
            {
                "event": {
                    "type": "message",
                    "channel": "C" * 200,
                    "text": "合法文本但触发长会话检验异常",
                }
            }
        )
    assert exc_info.value.code == AdapterErrorCode.PROTOCOL_ERROR


async def test_bearer_inbound_auth_replay_guard_and_event_normalization() -> None:
    """Bearer 模式入站严格校验授权头、支持 webhook-id 与 x-request-id 防重放并归一化。"""
    bearer_tok = "grok_inbound_bearer_token_abcdef123456"
    fake_clock = [2000.0]

    adapter = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/routine",
            "webhook_bearer_token": bearer_tok,
            "tolerance_seconds": 300,
        },
        http_transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={"ok": True})),
        sleep_fn=noop_sleep,
        clock=lambda: fake_clock[0],
    )
    assert adapter.config.webhook_auth_mode == "bearer"
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    try:
        ack = await adapter.dispatch_turn(
            TurnContext(
                turn_id="turn-bearer-in-1",
                node_id="node-bearer-in",
                bot_id="grok-bot",
                session_id="sess-bearer-in",
                modality=TurnModality.TEXT,
                text="触发 Bearer 入站回调",
            )
        )
        body = _encode_json({"task_id": ack.task_id, "text": "来自 Bearer 回调的回复"})

        # 1. 缺失 Authorization 头 -> 401
        with pytest.raises(WebhookUnauthorizedError) as miss_exc:
            await adapter.handle_webhook({"webhook-id": "msg_unauth_1"}, body)
        assert miss_exc.value.http_status == 401

        # 2. 非 Bearer 方案与空令牌 -> 401
        for bad_auth in ("Basic dXNlcjpwYXNz", "Token abcdef", "Bearer", "Bearer   "):
            with pytest.raises(WebhookUnauthorizedError) as scheme_exc:
                await adapter.handle_webhook(
                    {"Authorization": bad_auth, "webhook-id": "msg_unauth_scheme"},
                    body,
                )
            assert scheme_exc.value.http_status == 401

        # 3. 错误令牌（含非 ASCII 字符）-> 401，且绝不污染防重放缓存
        for wrong_tok in (f"{bearer_tok}_extra", "wrong_token_000", "错误令牌_非ASCII"):
            with pytest.raises(WebhookUnauthorizedError) as wrong_exc:
                await adapter.handle_webhook(
                    {
                        "Authorization": f"Bearer {wrong_tok}",
                        "webhook-id": "msg_bearer_replay_1",
                    },
                    body,
                )
            assert wrong_exc.value.http_status == 401

        # 4. 正确令牌 + webhook-id 放行，同 webhook-id 触发防重放拦截
        valid_headers = {
            "Authorization": f"Bearer {bearer_tok}",
            "webhook-id": "msg_bearer_replay_1",
        }
        r1 = await adapter.handle_webhook(valid_headers, body)
        assert r1["ok"] is True
        assert r1["accepted"] is True
        assert r1["duplicate"] is False
        assert r1["webhook_id"] == "msg_bearer_replay_1"
        assert r1["event_count"] == 1

        r2 = await adapter.handle_webhook(valid_headers, body)
        assert r2["accepted"] is False
        assert r2["duplicate"] is True
        assert r2["webhook_id"] == "msg_bearer_replay_1"

        with pytest.raises(WebhookReplayError) as replay_exc:
            await adapter.handle_webhook(valid_headers, body, raise_on_replay=True)
        assert replay_exc.value.http_status == 409

        # 5. 超出 TTL 窗口后 webhook-id 允许再次放行
        fake_clock[0] += 305.0
        r3 = await adapter.handle_webhook(valid_headers, body)
        assert r3["accepted"] is True
        assert r3["duplicate"] is False

        # 6. 基于 x-request-id 的防重放（大小写不敏感 Bearer 方案）
        req_id_headers = {
            "authorization": f"bearer {bearer_tok}",
            "X-Request-Id": "req_bearer_dedup_99",
        }
        x1 = await adapter.handle_webhook(req_id_headers, body)
        x2 = await adapter.handle_webhook(req_id_headers, body)
        assert x1["accepted"] is True
        assert x1["webhook_id"] == "req_bearer_dedup_99"
        assert x2["accepted"] is False
        assert x2["duplicate"] is True
        assert x2["webhook_id"] == "req_bearer_dedup_99"
        with pytest.raises(WebhookReplayError) as req_replay_exc:
            await adapter.handle_webhook(req_id_headers, body, raise_on_replay=True)
        assert req_replay_exc.value.http_status == 409

        # 7. 未携带 webhook-id 与 x-request-id 时仍可正常接收并归一化多事件载荷
        no_id_body = _encode_json(
            {
                "task_id": ack.task_id,
                "events": [
                    {"event_type": "agent_status", "payload": {"state": "speaking"}},
                    {
                        "event_type": "task_done",
                        "payload": {"final_state": "completed", "summary_text": "完成"},
                    },
                ],
            }
        )
        no_id_res = await adapter.handle_webhook(
            {"Authorization": f"Bearer {bearer_tok}"},
            no_id_body,
        )
        assert no_id_res["accepted"] is True
        assert no_id_res["webhook_id"] is None
        assert no_id_res["event_count"] == 2

        delivered = sink.drain()
        # 3 次单事件 text_delta（r1, r3, x1）+ 2 条批次事件
        assert len(delivered) == 5
        assert delivered[0].session_id == "sess-bearer-in"
        assert delivered[0].node_id == "node-bearer-in"
        assert delivered[-2].event_type == EventType.AGENT_STATUS
        assert delivered[-1].event_type == EventType.TASK_DONE
    finally:
        await adapter.close()


async def test_inbound_secret_precedence_and_no_credentials_rejected(
    primary_secret: str,
    secondary_secret: str,
) -> None:
    """配置 whsec_ 密钥时入站优先 verify_webhook；无任何有效凭据或模式不匹配均抛 401。"""
    bearer_tok = "grok_mixed_bearer_token_abcdef123456"
    body = _encode_json({"session_id": "sess-prec", "text": "优先级验证"})
    now_ts = int(time.time())

    # 1. 同时配置 bearer 模式、Bearer 令牌与主密钥：入站优先走 verify_webhook
    mixed_adapter = GrokBotAdapter(
        {
            "webhook_auth_mode": "bearer",
            "webhook_url": "https://grok.example.invalid/routine",
            "webhook_secret": primary_secret,
            "webhook_bearer_token": bearer_tok,
        }
    )
    try:
        # 仅带 Bearer 头缺少 Standard Webhooks 三头 -> 被 verify_webhook 报 400 拒绝
        with pytest.raises(WebhookBadRequestError) as miss_hdr_exc:
            await mixed_adapter.handle_webhook(
                {"Authorization": f"Bearer {bearer_tok}"},
                body,
                now=now_ts,
            )
        assert miss_hdr_exc.value.http_status == 400

        # 带合法 Standard Webhooks 签名 -> 正常放行
        signed = sign_webhook(primary_secret, body, msg_id="msg_prec_primary", timestamp=now_ts)
        ok_res = await mixed_adapter.handle_webhook(signed, body, now=now_ts)
        assert ok_res["accepted"] is True
    finally:
        await mixed_adapter.close()

    # 2. 仅配 secondary_secret 与 Bearer 令牌：active_webhook_secrets 非空仍优先 verify_webhook
    sec_only_adapter = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/routine",
            "secondary_secret": secondary_secret,
            "webhook_bearer_token": bearer_tok,
        }
    )
    try:
        with pytest.raises(WebhookBadRequestError):
            await sec_only_adapter.handle_webhook(
                {"Authorization": f"Bearer {bearer_tok}"},
                body,
                now=now_ts,
            )
        signed_sec = sign_webhook(
            secondary_secret, body, msg_id="msg_prec_sec", timestamp=now_ts
        )
        ok_sec = await sec_only_adapter.handle_webhook(signed_sec, body, now=now_ts)
        assert ok_sec["accepted"] is True
    finally:
        await sec_only_adapter.close()

    # 3. 显式 standard_webhook 模式仅配置 webhook_bearer_token（无 whsec_）：入站拒绝 401
    std_only_tok_adapter = GrokBotAdapter(
        {
            "webhook_auth_mode": "standard_webhook",
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_bearer_token": bearer_tok,
        }
    )
    try:
        with pytest.raises(WebhookUnauthorizedError) as std_exc:
            await std_only_tok_adapter.handle_webhook(
                {"Authorization": f"Bearer {bearer_tok}"},
                body,
                now=now_ts,
            )
        assert std_exc.value.http_status == 401
    finally:
        await std_only_tok_adapter.close()

    # 4. 既无 whsec_ 密钥也无 webhook_bearer_token（两种模式均抛 401）
    for mode in ("standard_webhook", "bearer"):
        empty_adapter = GrokBotAdapter(
            {
                "webhook_auth_mode": mode,
                "webhook_url": "https://grok.example.invalid/webhook",
            }
        )
        try:
            with pytest.raises(WebhookUnauthorizedError) as empty_exc:
                await empty_adapter.handle_webhook(
                    {"Authorization": f"Bearer {bearer_tok}"},
                    body,
                    now=now_ts,
                )
            assert empty_exc.value.http_status == 401
        finally:
            await empty_adapter.close()
