"""免公网穿透 IM 长连适配器（Telegram 长轮询 + Slack Socket Mode）离线单测。"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from botbod_adapter_im_socket import ImSocketAdapter, ImSocketConfig
from botbod_adapter_sdk.errors import AdapterError, AdapterErrorCode
from botbod_adapter_sdk.manifest import load_adapter_entrypoint, load_manifest_file
from botbod_adapter_sdk.models import (
    ApprovalDecisionInput,
    ApprovalDecisionValue,
    ApprovalSource,
    BotAdapter,
    CancelFinalState,
    EventType,
    HealthState,
    OutboundEvent,
    TaskDoneFinalState,
    TurnContext,
    TurnModality,
)
from jsonschema import Draft202012Validator


class _CollectorSink:
    def __init__(self) -> None:
        self.events: list[OutboundEvent] = []

    async def emit(self, event: OutboundEvent) -> None:
        self.events.append(event)


class _FakeWebSocket:
    """离线测试用模拟 Slack Socket Mode WebSocket 会话。"""

    def __init__(self, frames: list[str | bytes]) -> None:
        self._frames = list(frames)
        self.sent: list[str] = []

    def __aiter__(self) -> _FakeWebSocket:
        self._idx = 0
        return self

    async def __anext__(self) -> str | bytes:
        if self._idx >= len(self._frames):
            raise StopAsyncIteration
        item = self._frames[self._idx]
        self._idx += 1
        return item

    async def send(self, payload: str) -> None:
        self.sent.append(payload)


def _make_turn(text: str = "帮我总结今天的邮件", bot_id: str = "im-socket") -> TurnContext:
    return TurnContext(
        turn_id="turn-ims-01",
        bot_id=bot_id,
        node_id="node-01",
        session_id="sess-ims",
        modality=TurnModality.TEXT,
        text=text,
    )


def test_manifest_conforms_to_abi_schema_and_writeonly_secrets(
    repo_root: Path,
    adapter_dir: Path,
) -> None:
    """校验 manifest.json 符合 ABI 规范且三大敏感令牌均为 writeOnly。"""
    schema_path = repo_root / "spec" / "adapter-abi" / "v1" / "manifest.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    manifest_raw = json.loads((adapter_dir / "manifest.json").read_text(encoding="utf-8"))

    errors = list(Draft202012Validator(schema).iter_errors(manifest_raw))
    assert not errors, [e.message for e in errors]
    assert manifest_raw["id"] == "im-socket"

    props = manifest_raw["config_schema"]["properties"]
    for key in ("telegram_bot_token", "slack_bot_token", "slack_app_token"):
        assert key in props
        assert props[key].get("writeOnly") is True

    manifest = load_manifest_file(adapter_dir / "manifest.json")
    factory = load_adapter_entrypoint(manifest)
    adapter = factory({"bot_id": "tg-home-bot", "provider": "telegram_polling"})
    assert isinstance(adapter, BotAdapter)
    assert adapter.bot_id == "tg-home-bot"


@pytest.mark.asyncio
async def test_unconfigured_adapter_never_starts_background_tasks() -> None:
    """未配置凭据时，订阅事件不启动任何后台协程，健康检查返回不可用且不发起网络请求。"""
    called = False

    def _fail_if_called(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500)

    adapter = ImSocketAdapter({}, http_transport=httpx.MockTransport(_fail_if_called))
    sink = _CollectorSink()
    await adapter.subscribe_events(sink)
    st = await adapter.health_check()

    assert not st.healthy
    assert st.status == HealthState.UNAVAILABLE
    assert adapter._listener_task is None
    assert called is False
    await adapter.close()


@pytest.mark.asyncio
async def test_telegram_polling_health_dispatch_echo_guard_and_inbound() -> None:
    """验证 Telegram 长轮询模式的健康检查、发送防回声、游标递增与回复回流。"""
    tg_token = "123456:ABC-fake-telegram-token"
    seen_offsets: list[str | None] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        assert f"/bot{tg_token}/" in path
        if path.endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": {"username": "botbod_demo"}})
        if path.endswith("/sendMessage"):
            body = json.loads(request.content.decode("utf-8"))
            assert body["chat_id"] == "-1009988"
            assert body["text"] == "@openclaw 帮我查天气"
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 501}})
        if path.endswith("/getUpdates"):
            seen_offsets.append(request.url.params.get("offset"))
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        # 1. 自身刚发出的消息：必须防回声忽略
                        {
                            "update_id": 9001,
                            "message": {
                                "message_id": 501,
                                "chat": {"id": -1009988},
                                "text": "@openclaw 帮我查天气",
                            },
                        },
                        # 2. 其他群组消息：必须忽略
                        {
                            "update_id": 9002,
                            "message": {
                                "message_id": 502,
                                "chat": {"id": -1007777},
                                "text": "无关群消息",
                            },
                        },
                        # 3. 目标会话里的 Bot 回复：必须回流给硬件
                        {
                            "update_id": 9003,
                            "message": {
                                "message_id": 503,
                                "chat": {"id": -1009988},
                                "text": "上海今天晴，24 度。",
                            },
                        },
                    ],
                },
            )
        return httpx.Response(404)

    adapter = ImSocketAdapter(
        {
            "bot_id": "tg-openclaw",
            "provider": "telegram_polling",
            "telegram_bot_token": tg_token,
            "telegram_chat_id": "-1009988",
            "message_prefix": "@openclaw",
            "auto_start_listener": False,
        },
        http_transport=httpx.MockTransport(_handler),
    )
    sink = _CollectorSink()
    await adapter.subscribe_events(sink)

    st = await adapter.health_check()
    assert st.healthy is True
    assert "@botbod_demo" in st.detail

    ack = await adapter.dispatch_turn(_make_turn("帮我查天气"))
    assert ack.accepted is True

    count = await adapter.poll_telegram_once()
    assert count == 1
    assert adapter._tg_offset == 9004
    assert seen_offsets == [None]

    text_events = [ev for ev in sink.events if ev.event_type == EventType.TEXT_DELTA]
    assert len(text_events) == 1
    assert text_events[0].payload.text == "上海今天晴，24 度。"
    assert text_events[0].task_id == ack.task_id
    assert any(
        ev.event_type == EventType.TASK_DONE
        and ev.payload.final_state == TaskDoneFinalState.COMPLETED
        for ev in sink.events
    )

    await adapter.close()


@pytest.mark.asyncio
async def test_slack_socket_mode_full_loop_ack_and_echo_guard() -> None:
    """验证 Slack Socket Mode 的 auth.test、发消息、连接握手、ACK 与防回声回流。"""
    bot_token = "xoxb-fake-slack-bot-token"
    app_token = "xapp-1-fake-slack-app-token"
    fake_ws = _FakeWebSocket(
        [
            # 1. 自身刚发出的 ts=171.001：应回 ACK 但不回流
            json.dumps(
                {
                    "envelope_id": "env-self-ts",
                    "type": "events_api",
                    "payload": {
                        "event": {
                            "type": "message",
                            "channel": "C12345",
                            "ts": "171.001",
                            "user": "U_HUMAN",
                            "text": "帮我总结今天的邮件",
                        }
                    },
                }
            ),
            # 2. 自身 bot_user_id 发出的事件：应回 ACK 但不回流
            json.dumps(
                {
                    "envelope_id": "env-self-user",
                    "type": "events_api",
                    "payload": {
                        "event": {
                            "type": "message",
                            "channel": "C12345",
                            "ts": "171.002",
                            "user": "U_BOT_SELF",
                            "text": "自身系统消息",
                        }
                    },
                }
            ),
            # 3. 真实目标智能体回复：应回 ACK 并回流到硬件
            json.dumps(
                {
                    "envelope_id": "env-reply-ok",
                    "type": "events_api",
                    "payload": {
                        "event": {
                            "type": "message",
                            "channel": "C12345",
                            "ts": "171.003",
                            "user": "U_GROK_AGENT",
                            "text": "今天共有 2 封高优先级邮件。",
                        }
                    },
                }
            ),
        ]
    )

    @asynccontextmanager
    async def _fake_ws_connector(url: str) -> Any:
        assert url == "wss://wss-primary.slack.example.invalid/link/?ticket=abc"
        yield fake_ws

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/auth.test"):
            assert request.headers.get("authorization") == f"Bearer {bot_token}"
            return httpx.Response(
                200,
                json={"ok": True, "team": "BotBodLab", "user_id": "U_BOT_SELF"},
            )
        if path.endswith("/chat.postMessage"):
            assert request.headers.get("authorization") == f"Bearer {bot_token}"
            return httpx.Response(200, json={"ok": True, "ts": "171.001"})
        if path.endswith("/apps.connections.open"):
            assert request.headers.get("authorization") == f"Bearer {app_token}"
            return httpx.Response(
                200,
                json={"ok": True, "url": "wss://wss-primary.slack.example.invalid/link/?ticket=abc"},
            )
        return httpx.Response(404)

    adapter = ImSocketAdapter(
        {
            "bot_id": "slack-grok",
            "provider": "slack_socket",
            "slack_bot_token": bot_token,
            "slack_app_token": app_token,
            "slack_channel_id": "C12345",
            "auto_start_listener": False,
        },
        http_transport=httpx.MockTransport(_handler),
        ws_connector=_fake_ws_connector,
    )
    sink = _CollectorSink()
    await adapter.subscribe_events(sink)

    st = await adapter.health_check()
    assert st.healthy is True
    assert adapter.config.slack_bot_user_id == "U_BOT_SELF"

    ack = await adapter.dispatch_turn(_make_turn("帮我总结今天的邮件"))
    assert ack.accepted is True

    dispatched = await adapter.run_slack_socket_once()
    assert dispatched == 1
    assert [json.loads(x)["envelope_id"] for x in fake_ws.sent] == [
        "env-self-ts",
        "env-self-user",
        "env-reply-ok",
    ]

    text_events = [ev for ev in sink.events if ev.event_type == EventType.TEXT_DELTA]
    assert len(text_events) == 1
    assert text_events[0].payload.text == "今天共有 2 封高优先级邮件。"

    await adapter.close()


@pytest.mark.asyncio
async def test_cancel_approval_and_secret_redaction() -> None:
    """验证任务取消幂等、审批提交以及配置脱敏。"""
    cfg = ImSocketConfig.from_mapping(
        {
            "provider": "slack_socket",
            "slack_bot_token": "xoxb-secret-aaa",
            "slack_app_token": "xapp-secret-bbb",
            "telegram_bot_token": "999:secret-ccc",
        }
    )
    clean = cfg.sanitize_text("err xoxb-secret-aaa xapp-secret-bbb 999:secret-ccc")
    assert "xoxb-secret-aaa" not in clean
    assert "xapp-secret-bbb" not in clean
    assert "999:secret-ccc" not in clean

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 77}})

    adapter = ImSocketAdapter(
        {
            "provider": "telegram_polling",
            "telegram_bot_token": "999:secret-ccc",
            "telegram_chat_id": "1001",
            "auto_start_listener": False,
        },
        http_transport=httpx.MockTransport(_ok_handler),
    )
    ack = await adapter.dispatch_turn(_make_turn("测试取消"))
    c1 = await adapter.cancel_task(ack.task_id)
    assert c1.cancelled is True
    assert c1.final_state == CancelFinalState.CANCELLED

    c2 = await adapter.cancel_task(ack.task_id)
    assert c2.cancelled is False
    assert c2.final_state == CancelFinalState.ALREADY_FINISHED

    with pytest.raises(AdapterError) as exc_nf:
        await adapter.cancel_task("ims-missing-task")
    assert exc_nf.value.code == AdapterErrorCode.TASK_NOT_FOUND

    ap_id = "33333333-3333-4333-8333-333333333333"
    int_id = "44444444-4444-4444-8444-444444444444"
    ap = await adapter.submit_approval(
        ap_id,
        ApprovalDecisionInput(
            approval_id=ap_id,
            interaction_id=int_id,
            decision=ApprovalDecisionValue.DENY,
            nonce_token="m" * 40,
            source=ApprovalSource.TOUCH_WIDGET,
        ),
    )
    assert ap.accepted is True
    await adapter.close()


@pytest.mark.asyncio
async def test_slack_thread_filter_telegram_from_id_echo_guard_non_json_and_env_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归：Slack 线程过滤、Telegram 零竞态防回声、非 JSON 防护与多实例环境隔离。"""
    # 1. 多实例环境变量隔离
    monkeypatch.setenv("BOTBOD_TELEGRAM_BOT_TOKEN", "777888:global-tg-secret")
    monkeypatch.setenv("BOTBOD_TELEGRAM_CHAT_ID", "-100111")
    monkeypatch.setenv("BOTBOD_SLACK_BOT_TOKEN", "xoxb-global-slack")

    default_cfg = ImSocketConfig.from_mapping({"provider": "telegram_polling"})
    assert default_cfg.telegram_bot_token == "777888:global-tg-secret"
    assert default_cfg.telegram_chat_id == "-100111"

    custom_cfg = ImSocketConfig.from_mapping(
        {"bot_id": "my-isolated-im", "provider": "telegram_polling"}
    )
    assert custom_cfg.telegram_bot_token == ""
    assert custom_cfg.telegram_chat_id == ""
    assert custom_cfg.slack_bot_token == ""

    # 2. Slack 配置 slack_thread_ts 时，严禁放行无 thread_ts 的频道顶层消息
    fake_ws = _FakeWebSocket(
        [
            json.dumps(
                {
                    "envelope_id": "env-top-level-noise",
                    "type": "events_api",
                    "payload": {
                        "event": {
                            "type": "message",
                            "channel": "C999",
                            "ts": "171.200",
                            "user": "U_OTHER",
                            "text": "频道顶层无关闲聊",
                        }
                    },
                }
            ),
            json.dumps(
                {
                    "envelope_id": "env-in-thread",
                    "type": "events_api",
                    "payload": {
                        "event": {
                            "type": "message",
                            "channel": "C999",
                            "thread_ts": "171.100",
                            "ts": "171.201",
                            "user": "U_BOT_TARGET",
                            "text": "目标线程内的准确回复",
                        }
                    },
                }
            ),
        ]
    )

    @asynccontextmanager
    async def _fake_ws_connector(_url: str) -> Any:
        yield fake_ws

    def _slack_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/apps.connections.open"):
            return httpx.Response(200, json={"ok": True, "url": "wss://slack.example.invalid/ws"})
        return httpx.Response(200, json={"ok": True})

    slack_adapter = ImSocketAdapter(
        {
            "bot_id": "slack-thread-only",
            "provider": "slack_socket",
            "slack_bot_token": "xoxb-thread-test",
            "slack_app_token": "xapp-thread-test",
            "slack_channel_id": "C999",
            "slack_thread_ts": "171.100",
            "auto_start_listener": False,
        },
        http_transport=httpx.MockTransport(_slack_handler),
        ws_connector=_fake_ws_connector,
    )
    slack_sink = _CollectorSink()
    await slack_adapter.subscribe_events(slack_sink)
    dispatched = await slack_adapter.run_slack_socket_once()
    assert dispatched == 1
    assert [
        ev.payload.text for ev in slack_sink.events if ev.event_type == EventType.TEXT_DELTA
    ] == ["目标线程内的准确回复"]
    await slack_adapter.close()

    # 3. Telegram 凭借 token 前缀数字 ID 拦截自身回声，并防护上游非 JSON 响应
    tg_token = "888999:ABC-zero-race-token"

    def _tg_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getUpdates"):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 100,
                            "message": {
                                "message_id": 1,
                                "chat": {"id": -100555},
                                "from": {"id": 888999, "is_bot": True},
                                "text": "自身发出的消息（竞态到达）",
                            },
                        },
                        {
                            "update_id": 101,
                            "message": {
                                "message_id": 2,
                                "chat": {"id": -100555},
                                "from": {"id": 12345, "is_bot": False},
                                "text": "外部真实回复",
                            },
                        },
                    ],
                },
            )
        if request.url.path.endswith("/getMe"):
            return httpx.Response(200, text="<html>Proxy Captive Portal</html>")
        if request.url.path.endswith("/sendMessage"):
            return httpx.Response(200, text="<html>Proxy Captive Portal</html>")
        return httpx.Response(404)

    tg_adapter = ImSocketAdapter(
        {
            "bot_id": "tg-race-guard",
            "provider": "telegram_polling",
            "telegram_bot_token": tg_token,
            "telegram_chat_id": "-100555",
            "auto_start_listener": False,
        },
        http_transport=httpx.MockTransport(_tg_handler),
    )
    tg_sink = _CollectorSink()
    await tg_adapter.subscribe_events(tg_sink)

    cnt = await tg_adapter.poll_telegram_once()
    assert cnt == 1
    assert [
        ev.payload.text for ev in tg_sink.events if ev.event_type == EventType.TEXT_DELTA
    ] == ["外部真实回复"]

    st_bad = await tg_adapter.health_check()
    assert not st_bad.healthy
    assert st_bad.status == HealthState.UNAVAILABLE

    with pytest.raises(AdapterError) as exc_send:
        await tg_adapter.dispatch_turn(_make_turn("触发 200 HTML 非 JSON 响应"))
    assert exc_send.value.code == AdapterErrorCode.UPSTREAM_UNAVAILABLE
    assert "非合法 JSON" in str(exc_send.value)
    await tg_adapter.close()
