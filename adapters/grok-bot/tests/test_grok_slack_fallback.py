"""F23 可选 Slack 线程兜底模式切换、线程延续、安全验签与回声过滤测试。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from typing import Any

import httpx
import pytest
from botbod_adapter_grok_bot import GrokBotAdapter
from botbod_adapter_sdk.errors import AdapterError, AdapterErrorCode
from botbod_adapter_sdk.models import (
    AsyncQueueEventSink,
    EventType,
    HealthState,
    TurnContext,
    TurnModality,
)


async def noop_sleep(_delay: float) -> None:
    return None


def _sign_slack_request(secret: str, ts: int, body: bytes) -> dict[str, str]:
    basestring = f"v0:{ts}:".encode() + body
    digest = hmac.new(secret.encode("utf-8"), basestring, hashlib.sha256).hexdigest()
    return {
        "X-Slack-Request-Timestamp": str(ts),
        "X-Slack-Signature": f"v0={digest}",
        "Content-Type": "application/json",
    }


async def test_slack_thread_mode_switch_post_and_thread_ts_continuity() -> None:
    """UT-F23-06：Slack 线程模式通过 chat.postMessage 发送并按 session_id 延续 thread_ts。"""
    posted: list[dict[str, Any]] = []
    bot_token = "xoxb-grok-slack-test-token-12345"
    signing_secret = "grok-slack-signing-secret-xyz789"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/chat.postMessage"
        assert request.headers.get("authorization") == f"Bearer {bot_token}"
        payload = json.loads(request.content.decode("utf-8"))
        posted.append(payload)
        ts = f"1796335200.{len(posted):06d}"
        thread_ts = str(payload.get("thread_ts") or ts)
        return httpx.Response(
            200,
            json={
                "ok": True,
                "channel": payload["channel"],
                "ts": ts,
                "message": {"text": payload["text"], "thread_ts": thread_ts},
            },
        )

    adapter = GrokBotAdapter(
        {
            "slack_fallback_enabled": True,
            "slack_api_base": "https://slack.example.invalid",
            "slack_bot_token": bot_token,
            "slack_signing_secret": signing_secret,
            "slack_channel": "C_GROK_01",
            "slack_bot_user_id": "U_GROK_BOT",
        },
        http_transport=httpx.MockTransport(handler),
        sleep_fn=noop_sleep,
    )
    try:
        health = await adapter.health_check()
        assert health.healthy is True
        assert health.status == HealthState.OK

        # 会话 A 第一轮：不带 thread_ts，首贴返回 thread_ts=1796335200.000001
        await adapter.dispatch_turn(
            TurnContext(
                turn_id="turn-s-1",
                node_id="esp32-desk-01",
                bot_id="grok-bot",
                session_id="sess-A",
                modality=TurnModality.TEXT,
                text="第一句线程对话",
            )
        )
        # 会话 A 第二轮：必须自动携带首轮返回的 thread_ts
        await adapter.dispatch_turn(
            TurnContext(
                turn_id="turn-s-2",
                node_id="esp32-desk-01",
                bot_id="grok-bot",
                session_id="sess-A",
                modality=TurnModality.TEXT,
                text="第二句继续追问",
            )
        )
        # 会话 B 第一轮：独立新线程，不得混用会话 A 的 thread_ts
        await adapter.dispatch_turn(
            TurnContext(
                turn_id="turn-s-3",
                node_id="esp32-desk-01",
                bot_id="grok-bot",
                session_id="sess-B",
                modality=TurnModality.TEXT,
                text="另一会话消息",
            )
        )

        assert len(posted) == 3
        assert posted[0]["channel"] == "C_GROK_01"
        assert "thread_ts" not in posted[0]
        assert posted[1]["thread_ts"] == "1796335200.000001"
        assert "thread_ts" not in posted[2]
    finally:
        await adapter.close()


async def test_slack_inbound_challenge_verification_and_echo_filtering() -> None:
    """校验 Slack url_verification、签名窗校验、频道过滤、回声过滤、去重与事件推送。"""
    bot_token = "xoxb-grok-slack-test-token-98765"
    signing_secret = "grok-slack-signing-secret-abc123"
    verification_token = "verify-tok-grok-01"

    adapter = GrokBotAdapter(
        {
            "transport": "slack_thread",
            "slack_api_base": "https://slack.example.invalid",
            "slack_bot_token": bot_token,
            "slack_signing_secret": signing_secret,
            "slack_verification_token": verification_token,
            "slack_channel": "C_GROK_01",
            "slack_bot_user_id": "U_GROK_BOT",
        },
        http_transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={"ok": True})),
        sleep_fn=noop_sleep,
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    try:
        now_ts = int(time.time())

        # 1. url_verification 挑战握手
        challenge_body = json.dumps(
            {
                "type": "url_verification",
                "token": verification_token,
                "challenge": "challenge-xyz-001",
            }
        ).encode("utf-8")
        challenge_headers = _sign_slack_request(signing_secret, now_ts, challenge_body)
        challenge_resp = await adapter.handle_webhook(challenge_headers, challenge_body, now=now_ts)
        assert challenge_resp == {"challenge": "challenge-xyz-001"}

        # 2. 错签拒绝 -> AUTH_INVALID (401)
        with pytest.raises(AdapterError) as bad_sig:
            await adapter.handle_webhook(
                {
                    "X-Slack-Request-Timestamp": str(now_ts),
                    "X-Slack-Signature": "v0=" + ("0" * 64),
                },
                challenge_body,
                now=now_ts,
            )
        assert bad_sig.value.code == AdapterErrorCode.AUTH_INVALID
        assert bad_sig.value.http_status == 401

        # 3. 自身 Bot 回声消息忽略
        echo_body = json.dumps(
            {
                "type": "event_callback",
                "event_id": "EvEcho1",
                "event": {
                    "type": "message",
                    "channel": "C_GROK_01",
                    "user": "U_GROK_BOT",
                    "text": "自身回声",
                    "ts": "1796335201.000100",
                },
            }
        ).encode("utf-8")
        echo_resp = await adapter.handle_webhook(
            _sign_slack_request(signing_secret, now_ts, echo_body),
            echo_body,
            now=now_ts,
        )
        assert echo_resp["accepted"] is False
        assert echo_resp["ignored"] == "self_echo"

        # 4. 非目标频道忽略
        other_ch_body = json.dumps(
            {
                "type": "event_callback",
                "event_id": "EvOtherCh",
                "event": {
                    "type": "message",
                    "channel": "C_OTHER_99",
                    "user": "U_HUMAN_01",
                    "text": "无关频道消息",
                    "ts": "1796335202.000100",
                },
            }
        ).encode("utf-8")
        ch_resp = await adapter.handle_webhook(
            _sign_slack_request(signing_secret, now_ts, other_ch_body),
            other_ch_body,
            now=now_ts,
        )
        assert ch_resp["accepted"] is False
        assert ch_resp["ignored"] == "channel_mismatch"

        # 5. 合法频道回复推送为 text_delta 且同 event_id 去重拦截
        valid_body = json.dumps(
            {
                "type": "event_callback",
                "event_id": "EvReply01",
                "event": {
                    "type": "message",
                    "channel": "C_GROK_01",
                    "user": "U_GROK_AGENT",
                    "text": "这是 Slack 线程模式下的 Grok 回复。",
                    "thread_ts": "1796335200.000001",
                    "ts": "1796335203.000100",
                },
            }
        ).encode("utf-8")
        valid_headers = _sign_slack_request(signing_secret, now_ts, valid_body)
        r1 = await adapter.handle_webhook(valid_headers, valid_body, now=now_ts)
        r2 = await adapter.handle_webhook(valid_headers, valid_body, now=now_ts)
        assert r1["accepted"] is True
        assert r2["accepted"] is False
        assert r2["duplicate"] is True

        events = sink.drain()
        assert len(events) == 1
        assert events[0].event_type == EventType.TEXT_DELTA
        assert events[0].payload.text == "这是 Slack 线程模式下的 Grok 回复。"
    finally:
        await adapter.close()


async def test_slack_api_business_errors_mapped_and_token_redacted() -> None:
    """校验 Slack ok=false 错误码映射及 xoxb- 令牌在异常与缺失配置场景下的脱敏与防降级。"""
    bot_token = "xoxb-leak-check-token-555555"

    # 1. ok: false -> invalid_auth 映射 AUTH_INVALID 且不泄露 token
    adapter_bad_auth = GrokBotAdapter(
        {
            "transport": "slack_thread",
            "slack_api_base": "https://slack.example.invalid",
            "slack_bot_token": bot_token,
            "slack_channel": "C_GROK_01",
        },
        http_transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"ok": False, "error": "invalid_auth"})
        ),
        sleep_fn=noop_sleep,
    )
    try:
        with pytest.raises(AdapterError) as exc_info:
            await adapter_bad_auth.dispatch_turn(
                TurnContext(
                    turn_id="turn-slack-err",
                    node_id="esp32-desk-01",
                    bot_id="grok-bot",
                    session_id="sess-err",
                    modality=TurnModality.TEXT,
                    text="触发鉴权失败",
                )
            )
        assert exc_info.value.code == AdapterErrorCode.AUTH_INVALID
        assert bot_token not in exc_info.value.message
    finally:
        await adapter_bad_auth.close()

    # 2. 缺失 slack_bot_token 时零出站直接拦截
    outbound_calls = 0

    def counting_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal outbound_calls
        outbound_calls += 1
        return httpx.Response(200, json={"ok": True})

    adapter_missing_tok = GrokBotAdapter(
        {
            "transport": "slack_thread",
            "slack_api_base": "https://slack.example.invalid",
            "slack_bot_token": "",
            "slack_channel": "C_GROK_01",
        },
        http_transport=httpx.MockTransport(counting_handler),
        sleep_fn=noop_sleep,
    )
    try:
        with pytest.raises(AdapterError) as exc_missing:
            await adapter_missing_tok.dispatch_turn(
                TurnContext(
                    turn_id="turn-slack-notok",
                    node_id="esp32-desk-01",
                    bot_id="grok-bot",
                    session_id="sess-notok",
                    modality=TurnModality.TEXT,
                    text="无令牌测试",
                )
            )
        assert exc_missing.value.code == AdapterErrorCode.AUTH_INVALID
        assert outbound_calls == 0
    finally:
        await adapter_missing_tok.close()


async def test_slack_concurrent_first_turn_shares_single_thread_ts() -> None:
    """同一新会话并发首发 3 轮时，仅首轮发无 thread_ts 根消息，其余自动等待并延续同一 thread_ts。"""
    posted: list[dict[str, Any]] = []
    bot_token = "xoxb-grok-slack-conc-token-12345"
    signing_secret = "grok-slack-conc-signing-secret"

    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.02)
        payload = json.loads(request.content.decode("utf-8"))
        posted.append(payload)
        ts = f"1796336000.{len(posted):06d}"
        thread_ts = str(payload.get("thread_ts") or ts)
        return httpx.Response(
            200,
            json={
                "ok": True,
                "channel": payload["channel"],
                "ts": ts,
                "message": {"text": payload["text"], "thread_ts": thread_ts},
            },
        )

    adapter = GrokBotAdapter(
        {
            "transport": "slack_thread",
            "slack_api_base": "https://slack.example.invalid",
            "slack_bot_token": bot_token,
            "slack_signing_secret": signing_secret,
            "slack_channel": "C_CONC_01",
        },
        http_transport=httpx.MockTransport(handler),
        sleep_fn=noop_sleep,
    )
    try:
        turns = [
            TurnContext(
                turn_id=f"turn-conc-{i}",
                node_id="esp32-desk-01",
                bot_id="grok-bot",
                session_id="sess-same-first",
                modality=TurnModality.TEXT,
                text=f"并发首轮消息-{i}",
            )
            for i in range(3)
        ]
        await asyncio.gather(*(adapter.dispatch_turn(t) for t in turns))

        assert len(posted) == 3
        root_posts = [item for item in posted if "thread_ts" not in item]
        reply_posts = [item for item in posted if "thread_ts" in item]
        assert len(root_posts) == 1
        assert len(reply_posts) == 2
        assert {item["thread_ts"] for item in reply_posts} == {"1796336000.000001"}
    finally:
        await adapter.close()


async def test_slack_missing_channel_rejected_and_health_checks_signing_secret() -> None:
    """缺失或空 channel 不得绕过白名单；缺 slack_signing_secret 时 health_check 返回不健康。"""
    signing_secret = "grok-slack-whitelist-secret-999"
    bot_token = "xoxb-grok-whitelist-token-999"

    # 1. 缺 slack_signing_secret 时 health_check 应报未就绪
    unready_adapter = GrokBotAdapter(
        {
            "transport": "slack_thread",
            "slack_api_base": "https://slack.example.invalid",
            "slack_bot_token": bot_token,
            "slack_channel": "C_ONLY_ALLOWED",
        },
        http_transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={"ok": True})),
        sleep_fn=noop_sleep,
    )
    try:
        st = await unready_adapter.health_check()
        assert st.healthy is False
        assert st.status == HealthState.UNAVAILABLE
        assert "slack_signing_secret" in st.detail
    finally:
        await unready_adapter.close()

    # 2. 入站省略 channel 或传空串均被白名单拦截
    adapter = GrokBotAdapter(
        {
            "transport": "slack_thread",
            "slack_api_base": "https://slack.example.invalid",
            "slack_bot_token": bot_token,
            "slack_signing_secret": signing_secret,
            "slack_channel": "C_ONLY_ALLOWED",
        },
        http_transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={"ok": True})),
        sleep_fn=noop_sleep,
    )
    try:
        now_ts = int(time.time())
        for ev_id, ev_obj in (
            (
                "EvMissingCh",
                {
                    "type": "message",
                    "user": "U_HUMAN",
                    "text": "缺失频道尝试绕过",
                    "ts": "1796337001.000100",
                },
            ),
            (
                "EvEmptyCh",
                {
                    "type": "message",
                    "channel": "",
                    "user": "U_HUMAN",
                    "text": "空频道尝试绕过",
                    "ts": "1796337002.000100",
                },
            ),
        ):
            body = json.dumps(
                {
                    "type": "event_callback",
                    "event_id": ev_id,
                    "event": ev_obj,
                }
            ).encode("utf-8")
            resp = await adapter.handle_webhook(
                _sign_slack_request(signing_secret, now_ts, body),
                body,
                now=now_ts,
            )
            assert resp["accepted"] is False
            assert resp["ignored"] == "channel_mismatch"
            assert resp["ignored_reason"] == "channel_mismatch"
    finally:
        await adapter.close()
