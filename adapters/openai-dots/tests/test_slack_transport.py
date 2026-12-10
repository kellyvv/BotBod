"""测试 SlackDotsTransport 验签防重放、thread_ts 延续、回声/白名单过滤、429 退避与脱敏。"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from typing import Any

import httpx
import jsonschema
import pytest
from botbod_adapter_openai_dots import (
    OpenAIDotsAdapter,
    OpenAIDotsConfig,
    SlackDotsTransport,
    TransportCallbackAction,
    normalize_slack_endpoint,
)
from botbod_adapter_sdk import (
    AdapterError,
    AdapterErrorCode,
    AsyncQueueEventSink,
    TurnContext,
    TurnModality,
)


def test_normalize_slack_endpoint() -> None:
    """校验 Slack Web API URL 归一化同时兼容含 /api 与不含 /api 的基础地址。"""
    assert (
        normalize_slack_endpoint("https://slack.com/api", "chat.postMessage")
        == "https://slack.com/api/chat.postMessage"
    )
    assert (
        normalize_slack_endpoint("https://slack.com/api/", "/conversations.replies")
        == "https://slack.com/api/conversations.replies"
    )
    assert (
        normalize_slack_endpoint("http://127.0.0.1:18080", "chat.postMessage")
        == "http://127.0.0.1:18080/api/chat.postMessage"
    )


async def test_url_verification_handshake_with_valid_signature(
    sign_slack_request: Callable[..., tuple[dict[str, str], bytes]],
) -> None:
    """TC-F25-L1-01：携带合法 X-Slack-Signature（含小写头）握手原样返回 challenge。"""
    signing_secret = "test-signing-secret-handshake-01"
    adapter = OpenAIDotsAdapter(
        {
            "bot_token": "xoxb-handshake-123456",
            "signing_secret": signing_secret,
            "verification_token": "vtok-expected-123456",
        }
    )
    payload = {
        "type": "url_verification",
        "token": "vtok-expected-123456",
        "challenge": "chl_dots_verify_987",
    }
    headers, raw_body = sign_slack_request(
        payload,
        signing_secret=signing_secret,
        lowercase_headers=True,
    )
    status, body = await adapter.handle_slack_event(headers, raw_body)
    assert status == 200
    assert body == {"challenge": "chl_dots_verify_987"}
    await adapter.close()


async def test_forged_signature_and_replay_window_rejected_with_401(
    sign_slack_request: Callable[..., tuple[dict[str, str], bytes]],
) -> None:
    """TC-F25-L2-01：伪造签名、篡改 1 字节请求体、缺失头、超时窗返回 401，非数字时间戳返回 400。"""
    signing_secret = "test-signing-secret-security-02"
    now_ts = 1_800_000_000
    cfg = OpenAIDotsConfig(
        bot_token="xoxb-sec-123456",
        signing_secret=signing_secret,
    )
    transport = SlackDotsTransport(cfg, clock=lambda: float(now_ts))
    adapter = OpenAIDotsAdapter(cfg, transport=transport)

    payload = {"type": "url_verification", "challenge": "bad"}
    headers, raw_body = sign_slack_request(
        payload,
        signing_secret=signing_secret,
        timestamp=now_ts,
    )

    # 1. 伪造签名
    bad_sig_headers = {**headers, "X-Slack-Signature": "v0=" + ("0" * 64)}
    with pytest.raises(AdapterError) as exc1:
        await transport.verify_and_parse_callback(bad_sig_headers, raw_body)
    assert exc1.value.code == AdapterErrorCode.AUTH_INVALID
    assert exc1.value.http_status == 401
    status1, _ = await adapter.handle_slack_event(bad_sig_headers, raw_body)
    assert status1 == 401

    # 2. 篡改请求体 1 字节
    tampered_body = raw_body.replace(b"bad", b"mad")
    status2, _ = await adapter.handle_slack_event(headers, tampered_body)
    assert status2 == 401

    # 3. 缺失签名头
    status3, _ = await adapter.handle_slack_event(
        {"X-Slack-Request-Timestamp": str(now_ts)},
        raw_body,
    )
    assert status3 == 401

    # 4. 时间戳超出 300s 容差窗
    expired_headers, expired_body = sign_slack_request(
        payload,
        signing_secret=signing_secret,
        timestamp=now_ts - 301,
    )
    status4, _ = await adapter.handle_slack_event(expired_headers, expired_body)
    assert status4 == 401

    # 5. 非数字时间戳返回 400 PROTOCOL_ERROR
    bad_ts_headers = {
        "X-Slack-Request-Timestamp": "not-an-int",
        "X-Slack-Signature": headers["X-Slack-Signature"],
    }
    with pytest.raises(AdapterError) as exc5:
        await transport.verify_and_parse_callback(bad_ts_headers, raw_body)
    assert exc5.value.code == AdapterErrorCode.PROTOCOL_ERROR
    assert exc5.value.http_status == 400
    status5, _ = await adapter.handle_slack_event(bad_ts_headers, raw_body)
    assert status5 == 400

    # 6. 未配置 signing_secret 绝不放行握手
    no_secret_adapter = OpenAIDotsAdapter({"bot_token": "xoxb-only-123456"})
    status6, _ = await no_secret_adapter.handle_slack_event(headers, raw_body)
    assert status6 == 401
    await no_secret_adapter.close()
    await adapter.close()


async def test_private_channel_post_thread_ts_continuity_and_concurrency() -> None:
    """TC-F25-L1-02：首轮发往 chat.postMessage 绑定 thread_ts，次轮及并发轮次严格延续首贴。"""
    posted: list[dict[str, Any]] = []
    call_counter = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_counter
        call_counter += 1
        assert request.url.path == "/api/chat.postMessage"
        assert request.headers["authorization"] == "Bearer xoxb-thread-test-123456"
        body = json.loads(request.content.decode("utf-8"))
        # 模拟首贴略慢，验证按 session_id 的并发锁序列化
        if "thread_ts" not in body:
            await asyncio.sleep(0.03)
        ts = f"1796335200.{call_counter:06d}"
        thread_ts = body.get("thread_ts") or ts
        posted.append({**body, "ts": ts, "resolved_thread_ts": thread_ts})
        return httpx.Response(
            200,
            json={
                "ok": True,
                "channel": body["channel"],
                "ts": ts,
                "message": {
                    "bot_id": "B_LEARNED_SELF",
                    "text": body["text"],
                    "ts": ts,
                    "thread_ts": thread_ts,
                },
            },
        )

    adapter = OpenAIDotsAdapter(
        {
            "slack_api_base": "http://127.0.0.1:18080",
            "bot_token": "xoxb-thread-test-123456",
            "signing_secret": "sec-thread-test-123456",
            "default_channel": "C_DOTS_01",
        },
        http_transport=httpx.MockTransport(_handler),
    )

    await adapter.dispatch_turn(
        TurnContext(
            turn_id="t-1",
            node_id="node-a",
            bot_id="openai-dots",
            session_id="sess-serial",
            modality=TurnModality.TEXT,
            text="第 1 轮提问",
        )
    )
    await adapter.dispatch_turn(
        TurnContext(
            turn_id="t-2",
            node_id="node-a",
            bot_id="openai-dots",
            session_id="sess-serial",
            modality=TurnModality.TEXT,
            text="第 2 轮追问",
        )
    )
    assert len(posted) == 2
    assert "thread_ts" not in posted[0]
    assert posted[1]["thread_ts"] == posted[0]["ts"]

    # 同一新会话并发发送 3 轮，仅首轮不带 thread_ts，后两轮必须全部绑定首贴 ts
    await asyncio.gather(
        adapter.dispatch_turn(
            TurnContext(
                turn_id="t-conc-1",
                node_id="node-b",
                bot_id="openai-dots",
                session_id="sess-concurrent",
                modality=TurnModality.TEXT,
                text="并发 1",
            )
        ),
        adapter.dispatch_turn(
            TurnContext(
                turn_id="t-conc-2",
                node_id="node-b",
                bot_id="openai-dots",
                session_id="sess-concurrent",
                modality=TurnModality.TEXT,
                text="并发 2",
            )
        ),
        adapter.dispatch_turn(
            TurnContext(
                turn_id="t-conc-3",
                node_id="node-b",
                bot_id="openai-dots",
                session_id="sess-concurrent",
                modality=TurnModality.TEXT,
                text="并发 3",
            )
        ),
    )
    conc_posts = posted[2:]
    assert len(conc_posts) == 3
    root_posts = [item for item in conc_posts if "thread_ts" not in item]
    child_posts = [item for item in conc_posts if "thread_ts" in item]
    assert len(root_posts) == 1
    assert len(child_posts) == 2
    assert all(item["thread_ts"] == root_posts[0]["ts"] for item in child_posts)
    await adapter.close()


async def test_thread_reply_callback_and_conversations_replies_to_bus(
    events_schema: dict[str, Any],
    sign_slack_request: Callable[..., tuple[dict[str, str], bytes]],
) -> None:
    """TC-F25-L1-03：合法线程回调与主动 conversations.replies 拉取均能绑定会话并推入总线。"""
    signing_secret = "sec-reply-test-123456"

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/chat.postMessage":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "channel": "C_DOTS_01",
                    "ts": "1796335200.000001",
                    "message": {"bot_id": "B_SELF_BOT", "ts": "1796335200.000001"},
                },
            )
        if request.url.path == "/api/conversations.replies":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "messages": [
                        {
                            "type": "message",
                            "bot_id": "B_SELF_BOT",
                            "text": "自身原始提问回声",
                            "ts": "1796335200.000001",
                            "thread_ts": "1796335200.000001",
                        },
                        {
                            "type": "message",
                            "subtype": "bot_message",
                            "bot_id": "B_OPENAI_DOTS",
                            "text": "通过拉取获得的 Dots 补充回复",
                            "ts": "1796335202.000003",
                            "thread_ts": "1796335200.000001",
                        },
                    ],
                },
            )
        raise AssertionError(f"意外请求路径: {request.url}")

    adapter = OpenAIDotsAdapter(
        {
            "slack_api_base": "https://slack.com/api",
            "bot_token": "xoxb-reply-123456",
            "signing_secret": signing_secret,
            "allowed_channels": ["C_DOTS_01"],
            "dots_bot_id": "B_OPENAI_DOTS",
        },
        http_transport=httpx.MockTransport(_handler),
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    await adapter.dispatch_turn(
        TurnContext(
            turn_id="t-reply-1",
            node_id="node-living",
            bot_id="openai-dots",
            session_id="sess-dots-reply",
            modality=TurnModality.TEXT,
            text="请查明客厅温度",
        )
    )
    _ = sink.drain()

    headers, raw_body = sign_slack_request(
        {
            "type": "event_callback",
            "event_id": "Ev_dots_reply_01",
            "event": {
                "type": "message",
                "subtype": "bot_message",
                "channel": "C_DOTS_01",
                "bot_id": "B_OPENAI_DOTS",
                "text": "来自 OpenAI Dots 的线程回复",
                "thread_ts": "1796335200.000001",
                "ts": "1796335201.000002",
            },
        },
        signing_secret=signing_secret,
    )
    status, body = await adapter.handle_slack_event(headers, raw_body)
    assert status == 200
    assert body["accepted"] is True

    emitted = sink.drain()
    assert [ev.event_type for ev in emitted] == ["text_delta", "assistant_card", "task_done"]
    for ev in emitted:
        abi = ev.to_abi_dict()
        jsonschema.validate(instance=abi, schema=events_schema)
        assert ev.session_id == "sess-dots-reply"
        assert ev.node_id == "node-living"

    # 主动拉取 conversations.replies，验证自动过滤自身 B_SELF_BOT 并放行 B_OPENAI_DOTS
    pulled = await adapter.pull_thread_replies("C_DOTS_01", "1796335200.000001")
    assert len(pulled) == 3
    pulled_json = json.dumps([e.to_abi_dict() for e in pulled], ensure_ascii=False)
    assert "自身原始提问回声" not in pulled_json
    assert "通过拉取获得的 Dots 补充回复" in pulled_json
    await adapter.close()


async def test_self_echo_filtered_while_dots_bot_allowed(
    sign_slack_request: Callable[..., tuple[dict[str, str], bytes]],
) -> None:
    """TC-F25-L1-04：精确过滤自身 user/bot_id 回声，绝不误杀同带有 bot_id 的 Dots 回复。"""
    signing_secret = "sec-echo-test-123456"
    adapter = OpenAIDotsAdapter(
        {
            "bot_token": "xoxb-echo-123456",
            "signing_secret": signing_secret,
            "self_bot_user_id": "U_BOTBOD_SELF",
            "self_bot_id": "B_BOTBOD_SELF",
            "allowed_channels": ["C_DOTS_01"],
        }
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    # 1. 命中 self_user_id 的回声被过滤
    h1, b1 = sign_slack_request(
        {
            "type": "event_callback",
            "event_id": "Ev_echo_u1",
            "event": {
                "type": "message",
                "channel": "C_DOTS_01",
                "user": "U_BOTBOD_SELF",
                "text": "自身用户回声",
            },
        },
        signing_secret=signing_secret,
    )
    s1, r1 = await adapter.handle_slack_event(h1, b1)
    assert s1 == 200 and r1["ignored"] is True and r1["reason"] == "self_echo"

    # 2. 命中 self_bot_id 且带有 subtype=bot_message 的回声被过滤
    h2, b2 = sign_slack_request(
        {
            "type": "event_callback",
            "event_id": "Ev_echo_b1",
            "event": {
                "type": "message",
                "subtype": "bot_message",
                "channel": "C_DOTS_01",
                "bot_id": "B_BOTBOD_SELF",
                "text": "自身机器人回声",
            },
        },
        signing_secret=signing_secret,
    )
    s2, r2 = await adapter.handle_slack_event(h2, b2)
    assert s2 == 200 and r2["ignored"] is True and r2["reason"] == "self_echo"
    assert sink.drain() == []

    # 3. 不同 bot_id 的 OpenAI Dots 机器人消息必须正常放行
    h3, b3 = sign_slack_request(
        {
            "type": "event_callback",
            "event_id": "Ev_dots_real_01",
            "event": {
                "type": "message",
                "subtype": "bot_message",
                "channel": "C_DOTS_01",
                "bot_id": "B_OPENAI_DOTS_REAL",
                "text": "OpenAI Dots 真实机器人回复",
            },
        },
        signing_secret=signing_secret,
    )
    s3, r3 = await adapter.handle_slack_event(h3, b3)
    assert s3 == 200 and r3["accepted"] is True
    assert any(
        ev.event_type == "text_delta" and ev.payload.text == "OpenAI Dots 真实机器人回复"
        for ev in sink.drain()
    )
    await adapter.close()


async def test_unauthorized_channel_silently_dropped_and_audited(
    caplog: pytest.LogCaptureFixture,
    sign_slack_request: Callable[..., tuple[dict[str, str], bytes]],
) -> None:
    """TC-F25-L2-03：非允许列表频道事件静默丢弃并写入脱敏审计记录，不推向总线。"""
    signing_secret = "sec-channel-filter-123456"
    adapter = OpenAIDotsAdapter(
        {
            "bot_token": "xoxb-channel-filter-123456",
            "signing_secret": signing_secret,
            "allowed_channels": ["C_ALLOWED_ONLY"],
        }
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    headers, raw_body = sign_slack_request(
        {
            "type": "event_callback",
            "event_id": "Ev_unauth_01",
            "event": {
                "type": "message",
                "channel": "C_UNAUTHORIZED_999",
                "user": "U_ATTACKER",
                "text": "未授权频道注入消息",
            },
        },
        signing_secret=signing_secret,
    )
    with caplog.at_level(logging.WARNING):
        status, body = await adapter.handle_slack_event(headers, raw_body)

    assert status == 200
    assert body["ignored"] is True
    assert body["reason"] == "channel_not_allowed"
    assert sink.drain() == []
    assert any(
        item["action"] == "drop_unauthorized_channel" and item["channel"] == "C_UNAUTHORIZED_999"
        for item in adapter.audit_records
    )
    assert "C_UNAUTHORIZED_999" in caplog.text
    await adapter.close()


async def test_empty_text_blocks_skipped_and_rich_blocks_extracted_and_truncated(
    sign_slack_request: Callable[..., tuple[dict[str, str], bytes]],
) -> None:
    """TC-F25-L2-04：无 text 空块事件安全跳过；有富文本 blocks 提取并按 UTF-8 字节安全截断。"""
    signing_secret = "sec-blocks-123456"
    adapter = OpenAIDotsAdapter(
        {
            "bot_token": "xoxb-blocks-123456",
            "signing_secret": signing_secret,
            "allowed_channels": ["C_DOTS_01"],
            "max_event_text_bytes": 64,
        }
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    # 1. 空 text 与空 blocks 安全跳过
    h_empty, b_empty = sign_slack_request(
        {
            "type": "event_callback",
            "event_id": "Ev_empty_01",
            "event": {
                "type": "message",
                "channel": "C_DOTS_01",
                "user": "U_DOTS_APP",
                "blocks": [],
            },
        },
        signing_secret=signing_secret,
    )
    s_empty, r_empty = await adapter.handle_slack_event(h_empty, b_empty)
    assert s_empty == 200 and r_empty["ignored"] is True and r_empty["reason"] == "empty_content"
    assert sink.drain() == []

    # 2. 富文本 blocks 提取并按字节上限安全截断（无中文乱码）
    h_rich, b_rich = sign_slack_request(
        {
            "type": "event_callback",
            "event_id": "Ev_rich_01",
            "event": {
                "type": "message",
                "channel": "C_DOTS_01",
                "user": "U_DOTS_APP",
                "blocks": [
                    {
                        "type": "rich_text",
                        "elements": [
                            {
                                "type": "rich_text_section",
                                "elements": [
                                    {"type": "text", "text": "中文富文本响应" * 10}
                                ],
                            }
                        ],
                    }
                ],
            },
        },
        signing_secret=signing_secret,
    )
    s_rich, r_rich = await adapter.handle_slack_event(h_rich, b_rich)
    assert s_rich == 200 and r_rich["accepted"] is True
    events = sink.drain()
    text_ev = next(ev for ev in events if ev.event_type == "text_delta")
    assert len(text_ev.payload.text.encode("utf-8")) <= 64
    assert text_ev.payload.text.endswith("...[已截断]")
    await adapter.close()


async def test_429_retry_after_backoff_and_rate_limited_mapping() -> None:
    """TC-F25-L2-02：持续返回 429 与 Retry-After: 1，验证等待 >=1.0s 后映射 RATE_LIMITED。"""
    sleep_calls: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"Retry-After": "1"},
            json={"ok": False, "error": "ratelimited"},
        )

    adapter = OpenAIDotsAdapter(
        {
            "slack_api_base": "http://127.0.0.1:18080",
            "bot_token": "xoxb-429-123456",
            "signing_secret": "sec-429-123456",
            "max_retries": 1,
        },
        http_transport=httpx.MockTransport(_handler),
        sleep_fn=_fake_sleep,
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    with pytest.raises(AdapterError) as exc_info:
        await adapter.dispatch_turn(
            TurnContext(
                turn_id="t-429",
                node_id="node-429",
                bot_id="openai-dots",
                session_id="sess-429",
                modality=TurnModality.TEXT,
                text="触发限流退避",
            )
        )

    assert exc_info.value.code == AdapterErrorCode.RATE_LIMITED
    assert exc_info.value.retryable is True
    assert exc_info.value.retry_after_ms == 1000
    assert exc_info.value.upstream_status == 429
    assert sleep_calls == [1.0]

    events = sink.drain()
    assert len(events) == 1
    assert events[0].event_type == "task_error"
    assert events[0].payload.code == AdapterErrorCode.RATE_LIMITED
    await adapter.close()


async def test_invalid_auth_200_ok_false_mapping_and_zero_secret_leak(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TC-F25-L2-05：Slack 返回 HTTP 200 ok=false error=invalid_auth 映射 AUTH_INVALID 且零泄密。"""
    secret_tok = "xoxb-e2e-sentinel-secret-do-not-leak"
    signing_sec = "super-sensitive-signing-secret-xyz987"

    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": False,
                "error": "invalid_auth",
                "debug_hint": f"Authorization: Bearer {secret_tok} signing_secret={signing_sec}",
            },
        )

    adapter = OpenAIDotsAdapter(
        {
            "slack_api_base": "http://127.0.0.1:18080",
            "bot_token": secret_tok,
            "signing_secret": signing_sec,
        },
        http_transport=httpx.MockTransport(_handler),
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(AdapterError) as exc_info:
            await adapter.dispatch_turn(
                TurnContext(
                    turn_id="t-auth-fail",
                    node_id="node-auth",
                    bot_id="openai-dots",
                    session_id="sess-auth-fail",
                    modality=TurnModality.TEXT,
                    text="测试 invalid_auth",
                )
            )

    assert exc_info.value.code == AdapterErrorCode.AUTH_INVALID
    assert exc_info.value.retryable is False

    # 验证异常消息、日志与事件总线载荷零敏感凭据原文泄露
    events = sink.drain()
    assert len(events) == 1 and events[0].event_type == "task_error"
    combined = "\n".join(
        [
            str(exc_info.value),
            caplog.text,
            json.dumps(events[0].to_abi_dict(), ensure_ascii=False),
        ]
    )
    for forbidden in (secret_tok, "xoxb-e2e-sentinel", signing_sec):
        assert forbidden not in combined
    await adapter.close()


async def test_other_slack_ok_false_errors_and_5mb_truncation_oom_guard() -> None:
    """验证 token_expired/not_in_channel 映射，以及 5 MiB 畸形响应体被流式截断不 OOM。"""
    # 1. token_expired -> AUTH_EXPIRED
    expired_adapter = OpenAIDotsAdapter(
        {"bot_token": "xoxb-123456", "signing_secret": "sec-123456"},
        http_transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json={"ok": False, "error": "token_expired"})
        ),
    )
    with pytest.raises(AdapterError) as exc_exp:
        await expired_adapter.dispatch_turn(
            TurnContext(
                turn_id="t-exp",
                node_id="n1",
                bot_id="openai-dots",
                session_id="s1",
                modality=TurnModality.TEXT,
                text="hello",
            )
        )
    assert exc_exp.value.code == AdapterErrorCode.AUTH_EXPIRED
    await expired_adapter.close()

    # 2. not_in_channel -> PERMISSION_DENIED
    perm_adapter = OpenAIDotsAdapter(
        {"bot_token": "xoxb-123456", "signing_secret": "sec-123456"},
        http_transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json={"ok": False, "error": "not_in_channel"})
        ),
    )
    with pytest.raises(AdapterError) as exc_perm:
        await perm_adapter.dispatch_turn(
            TurnContext(
                turn_id="t-perm",
                node_id="n1",
                bot_id="openai-dots",
                session_id="s1",
                modality=TurnModality.TEXT,
                text="hello",
            )
        )
    assert exc_perm.value.code == AdapterErrorCode.PERMISSION_DENIED
    await perm_adapter.close()

    # 3. 5 MiB 超大异常响应流式截断防 OOM
    class _Large5MbStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            chunk = b"X" * (64 * 1024)
            for _ in range(80):  # 5 MiB
                yield chunk

    oom_adapter = OpenAIDotsAdapter(
        {"bot_token": "xoxb-123456", "signing_secret": "sec-123456", "max_retries": 0},
        http_transport=httpx.MockTransport(
            lambda _r: httpx.Response(502, stream=_Large5MbStream())
        ),
    )
    with pytest.raises(AdapterError) as exc_oom:
        await oom_adapter.dispatch_turn(
            TurnContext(
                turn_id="t-oom",
                node_id="n1",
                bot_id="openai-dots",
                session_id="s1",
                modality=TurnModality.TEXT,
                text="hello",
            )
        )
    assert exc_oom.value.code == AdapterErrorCode.UPSTREAM_UNAVAILABLE
    assert len(exc_oom.value.message) <= 512
    assert "[truncated]" in exc_oom.value.message
    await oom_adapter.close()


async def test_health_check_reflects_missing_and_ready_credentials() -> None:
    """校验 health_check 在缺少凭据时降级、齐备时健康且不泄露令牌原文。"""
    degraded = OpenAIDotsAdapter({})
    h1 = await degraded.health_check()
    assert h1.healthy is False
    assert h1.status == "degraded"
    await degraded.close()

    tok = "xoxb-health-secret-token-999"
    ready = OpenAIDotsAdapter({"bot_token": tok, "signing_secret": "sec-health-999"})
    h2 = await ready.health_check()
    assert h2.healthy is True
    assert h2.status == "ok"
    assert tok not in h2.detail
    await ready.close()


def test_slack_transport_callback_action_enum_values() -> None:
    """核对回调动作枚举值稳定。"""
    assert TransportCallbackAction.CHALLENGE == "challenge"
    assert TransportCallbackAction.MESSAGE == "message"
    assert TransportCallbackAction.IGNORE == "ignore"
    assert time.time() > 0


async def test_512_truncation_boundary_raw_secret_redacted_and_no_cause_leak(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """验证跨 512 字符截断边界的裸密钥碎片彻底脱敏，且异常 __cause__ 与 cause 均无泄露。"""
    raw_signing_secret = "my-super-raw-signing-secret-88776655"
    raw_native_key = "raw-non-sk-native-api-key-99887766"

    # 1. SlackDotsTransport：跨越 512 字符边界（前 480 个 'A' + 裸密钥）
    slack_adapter = OpenAIDotsAdapter(
        {
            "slack_api_base": "http://127.0.0.1:18080",
            "bot_token": "xoxb-boundary-123456",
            "signing_secret": raw_signing_secret,
            "max_retries": 0,
        },
        http_transport=httpx.MockTransport(
            lambda _r: httpx.Response(500, content=("A" * 480 + raw_signing_secret).encode("utf-8"))
        ),
    )

    with caplog.at_level(logging.WARNING):
        with pytest.raises(AdapterError) as exc_slack:
            await slack_adapter.dispatch_turn(
                TurnContext(
                    turn_id="t-bound-slack",
                    node_id="n1",
                    bot_id="openai-dots",
                    session_id="s-bound-1",
                    modality=TurnModality.TEXT,
                    text="触发 512 边界脱敏",
                )
            )

    assert exc_slack.value.__cause__ is None
    assert exc_slack.value.cause is None
    assert "my-super" not in exc_slack.value.message
    assert "my-super" not in caplog.text
    assert "***" in exc_slack.value.message
    await slack_adapter.close()

    # 2. SlackDotsTransport：512 字符内完整命中裸密钥，确认 __cause__ 也被彻底剥离
    slack_short_adapter = OpenAIDotsAdapter(
        {
            "slack_api_base": "http://127.0.0.1:18080",
            "bot_token": "xoxb-short-123456",
            "signing_secret": raw_signing_secret,
            "max_retries": 0,
        },
        http_transport=httpx.MockTransport(
            lambda _r: httpx.Response(500, content=f"err {raw_signing_secret}".encode())
        ),
    )
    with pytest.raises(AdapterError) as exc_short:
        await slack_short_adapter.dispatch_turn(
            TurnContext(
                turn_id="t-short-slack",
                node_id="n1",
                bot_id="openai-dots",
                session_id="s-bound-2",
                modality=TurnModality.TEXT,
                text="触发短错误脱敏",
            )
        )
    assert exc_short.value.__cause__ is None
    assert exc_short.value.cause is None
    assert raw_signing_secret not in exc_short.value.message
    await slack_short_adapter.close()

    # 3. NativeDotsTransport：跨 512 字符边界裸 native_api_key 脱敏且无 __cause__
    native_adapter = OpenAIDotsAdapter(
        {
            "transport_backend": "native",
            "native_api_base_url": "https://api.example.invalid",
            "native_api_key": raw_native_key,
            "max_retries": 0,
        },
        http_transport=httpx.MockTransport(
            lambda _r: httpx.Response(500, content=("B" * 482 + raw_native_key).encode("utf-8"))
        ),
    )
    with pytest.raises(AdapterError) as exc_native:
        await native_adapter.dispatch_turn(
            TurnContext(
                turn_id="t-bound-native",
                node_id="n1",
                bot_id="openai-dots",
                session_id="s-bound-native",
                modality=TurnModality.TEXT,
                text="触发原生 512 边界脱敏",
            )
        )
    assert exc_native.value.__cause__ is None
    assert exc_native.value.cause is None
    assert "raw-non-" not in exc_native.value.message
    assert "***" in exc_native.value.message
    await native_adapter.close()

    # 4. handle_slack_event 捕获 AdapterError 时返回字典经实例脱敏
    cfg = OpenAIDotsConfig(
        bot_token="xoxb-cb-123456",
        signing_secret=raw_signing_secret,
    )

    class _LeakyCallbackTransport(SlackDotsTransport):
        async def verify_and_parse_callback(self, headers, raw_body):
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                f"底层回调故障: {raw_signing_secret}",
                http_status=400,
            )

    cb_adapter = OpenAIDotsAdapter(cfg, transport=_LeakyCallbackTransport(cfg))
    status, resp_body = await cb_adapter.handle_slack_event({}, b"{}")
    assert status == 400
    assert raw_signing_secret not in resp_body["error"]["message"]
    assert "***" in resp_body["error"]["message"]
    await cb_adapter.close()


async def test_200_ratelimited_outer_retry_sleep_capped_at_30s() -> None:
    """验证 Slack HTTP 200 ok=false ratelimited 伴随超大 Retry-After 时外层休眠封顶 30 秒。"""
    sleep_calls: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    adapter = OpenAIDotsAdapter(
        {
            "slack_api_base": "http://127.0.0.1:18080",
            "bot_token": "xoxb-cap-123456",
            "signing_secret": "sec-cap-123456",
            "max_retries": 1,
        },
        http_transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                headers={"Retry-After": "99999"},
                json={"ok": False, "error": "ratelimited"},
            )
        ),
        sleep_fn=_fake_sleep,
    )

    with pytest.raises(AdapterError) as exc_info:
        await adapter.dispatch_turn(
            TurnContext(
                turn_id="t-rl-cap",
                node_id="n1",
                bot_id="openai-dots",
                session_id="s-rl-cap",
                modality=TurnModality.TEXT,
                text="触发外层退避封顶",
            )
        )
    assert exc_info.value.code == AdapterErrorCode.RATE_LIMITED
    assert sleep_calls == [30.0]
    await adapter.close()
