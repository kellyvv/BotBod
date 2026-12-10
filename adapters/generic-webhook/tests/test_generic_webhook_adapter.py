"""通用双向 Webhook 智能体适配器全链路离线单元测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from botbod_adapter_generic_webhook import (
    GenericWebhookAdapter,
    GenericWebhookConfig,
)
from botbod_adapter_generic_webhook.config import compute_hmac_sha256_signature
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
    """内存事件收集槽，支持按条件等待异步事件到达。"""

    def __init__(self) -> None:
        self.events: list[OutboundEvent] = []
        self._notify = asyncio.Event()

    async def emit(self, event: OutboundEvent) -> None:
        self.events.append(event)
        self._notify.set()

    async def wait_for(self, predicate: Any, timeout: float = 2.0) -> OutboundEvent:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            for ev in self.events:
                if predicate(ev):
                    return ev
            remain = deadline - asyncio.get_running_loop().time()
            if remain <= 0:
                raise TimeoutError(f"等待事件超时，当前已收集 {len(self.events)} 条")
            self._notify.clear()
            await asyncio.wait_for(self._notify.wait(), timeout=remain)


def _make_turn(text: str = "帮我查一下今天日程", bot_id: str = "generic-webhook") -> TurnContext:
    return TurnContext(
        turn_id="turn-gwh-01",
        bot_id=bot_id,
        node_id="node-desk-01",
        session_id="sess-01",
        modality=TurnModality.TEXT,
        text=text,
    )


def test_manifest_conforms_to_abi_schema_and_entrypoint(
    repo_root: Path,
    adapter_dir: Path,
) -> None:
    """校验 manifest.json 符合 ABI 规范、敏感字段为 writeOnly 且可动态装载自定义 bot_id。"""
    schema_path = repo_root / "spec" / "adapter-abi" / "v1" / "manifest.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    manifest_raw = json.loads((adapter_dir / "manifest.json").read_text(encoding="utf-8"))

    errors = list(Draft202012Validator(schema).iter_errors(manifest_raw))
    assert not errors, [e.message for e in errors]
    assert manifest_raw["id"] == "generic-webhook"

    props = manifest_raw["config_schema"]["properties"]
    for secret_key in ("auth_token", "hmac_secret"):
        assert secret_key in props
        assert props[secret_key].get("writeOnly") is True

    manifest = load_manifest_file(adapter_dir / "manifest.json")
    factory = load_adapter_entrypoint(manifest)
    adapter = factory({"bot_id": "my-n8n-bot", "webhook_url": "https://bot.example.invalid/hook"})
    assert isinstance(adapter, BotAdapter)
    assert adapter.bot_id == "my-n8n-bot"


def test_config_rejects_embedded_credentials_and_sanitizes_secrets() -> None:
    """配置校验应拒绝 URL 内嵌账密，脱敏函数应隐藏令牌与密钥。"""
    with pytest.raises(AdapterError) as exc_info:
        GenericWebhookConfig.from_mapping(
            {"webhook_url": "https://user:pass@bot.example.invalid/hook"}
        )
    assert exc_info.value.code == AdapterErrorCode.PROTOCOL_ERROR

    cfg = GenericWebhookConfig.from_mapping(
        {
            "webhook_url": "https://bot.example.invalid/hook",
            "auth_mode": "bearer",
            "auth_token": "super-secret-token-xyz",
            "hmac_secret": "hmac-master-secret-999",
        }
    )
    scrubbed = cfg.sanitize_text("err token=super-secret-token-xyz sig=hmac-master-secret-999")
    assert "super-secret-token-xyz" not in scrubbed
    assert "hmac-master-secret-999" not in scrubbed
    assert "***" in scrubbed


@pytest.mark.asyncio
async def test_health_check_states_and_probe() -> None:
    """空配置、缺密钥与健康探测端点应返回准确健康状态。"""
    empty_adapter = GenericWebhookAdapter({})
    st_empty = await empty_adapter.health_check()
    assert not st_empty.healthy
    assert st_empty.status == HealthState.UNAVAILABLE
    await empty_adapter.close()

    missing_token = GenericWebhookAdapter(
        {"webhook_url": "https://bot.example.invalid/hook", "auth_mode": "bearer"}
    )
    st_deg = await missing_token.health_check()
    assert not st_deg.healthy
    assert st_deg.status == HealthState.DEGRADED
    await missing_token.close()

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            assert request.headers.get("authorization") == "Bearer tok-health-1"
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(503, text="down")

    adapter = GenericWebhookAdapter(
        {
            "webhook_url": "https://bot.example.invalid/hook",
            "health_url": "https://bot.example.invalid/health",
            "auth_mode": "bearer",
            "auth_token": "tok-health-1",
        },
        http_transport=httpx.MockTransport(_handler),
    )
    st_ok = await adapter.health_check()
    assert st_ok.healthy
    assert st_ok.status == HealthState.OK
    await adapter.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("auth_mode", "extra_cfg", "expected_header"),
    [
        ("none", {}, None),
        ("bearer", {"auth_token": "b-tok-123"}, ("authorization", "Bearer b-tok-123")),
        (
            "custom_header",
            {"auth_header_name": "X-My-Key", "auth_token": "k-456"},
            ("x-my-key", "k-456"),
        ),
        (
            "hmac_sha256",
            {"hmac_secret": "s3cr3t-key", "hmac_header_name": "X-Hook-Sig"},
            ("x-hook-sig", "HMAC"),
        ),
    ],
)
async def test_outbound_dispatch_sync_reply_and_auth_modes(
    auth_mode: str,
    extra_cfg: dict[str, Any],
    expected_header: tuple[str, str] | None,
) -> None:
    """验证 4 种出站鉴权模式与同步嵌套 JSON 回复字段提取。"""
    captured: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json={"data": {"reply": {"text": "已为您查到 3 条日程"}}},
        )

    cfg = {
        "bot_id": "workflow-bot",
        "webhook_url": "https://bot.example.invalid/turn",
        "auth_mode": auth_mode,
        "response_mode": "sync",
        "reply_json_path": "data.reply.text",
        "extra_headers_json": '{"X-Trace-Source": "botbod-test"}',
        **extra_cfg,
    }
    adapter = GenericWebhookAdapter(cfg, http_transport=httpx.MockTransport(_handler))
    sink = _CollectorSink()
    await adapter.subscribe_events(sink)

    ack = await adapter.dispatch_turn(_make_turn("查看日程"))
    assert ack.accepted is True
    assert ack.task_id.startswith("gwh-")

    done_ev = await sink.wait_for(lambda ev: ev.event_type == EventType.TASK_DONE)
    assert done_ev.payload.final_state == TaskDoneFinalState.COMPLETED

    text_events = [ev for ev in sink.events if ev.event_type == EventType.TEXT_DELTA]
    assert len(text_events) == 1
    assert text_events[0].payload.text == "已为您查到 3 条日程"
    assert text_events[0].bot_id == "workflow-bot"

    assert len(captured) == 1
    req = captured[0]
    assert req.headers.get("x-trace-source") == "botbod-test"
    if expected_header is not None:
        hdr_key, hdr_expect = expected_header
        actual = req.headers.get(hdr_key, "")
        if hdr_expect == "HMAC":
            assert actual == compute_hmac_sha256_signature("s3cr3t-key", req.content)
        else:
            assert actual == hdr_expect

    await adapter.close()


@pytest.mark.asyncio
async def test_async_inbound_webhook_auth_dedup_cards_and_cancel() -> None:
    """验证异步入站回调 HMAC 验签、拒签、去重、卡片/审批事件及任务取消幂等。"""
    hold_release = asyncio.Event()

    async def _slow_handler(request: httpx.Request) -> httpx.Response:
        if b"slow-cancel" in request.content:
            await hold_release.wait()
        return httpx.Response(202, json={"accepted": True})

    secret = "wh-hmac-secret-01"
    adapter = GenericWebhookAdapter(
        {
            "bot_id": "async-bot",
            "webhook_url": "https://bot.example.invalid/async",
            "auth_mode": "hmac_sha256",
            "hmac_secret": secret,
            "response_mode": "async_callback",
        },
        http_transport=httpx.MockTransport(_slow_handler),
    )
    sink = _CollectorSink()
    await adapter.subscribe_events(sink)

    ack = await adapter.dispatch_turn(_make_turn("请生成周报"))

    # 1. 错误签名必须拒止
    bad_body = json.dumps({"event_id": "ev-1", "task_id": ack.task_id, "text": "周报完成"}).encode()
    with pytest.raises(AdapterError) as exc_auth:
        await adapter.handle_webhook({"X-BotBod-Signature": "sha256=deadbeef"}, bad_body)
    assert exc_auth.value.code == AdapterErrorCode.AUTH_INVALID

    # 2. 合法 HMAC 回调成功并推送给硬件，重复 event_id 去重
    good_sig = compute_hmac_sha256_signature(secret, bad_body)
    res1 = await adapter.handle_webhook({"X-BotBod-Signature": good_sig}, bad_body)
    assert res1["status_code"] == 200
    assert res1["body"]["ok"] is True

    res_dup = await adapter.handle_webhook({"X-BotBod-Signature": good_sig}, bad_body)
    assert res_dup["body"].get("duplicate") is True

    text_events = [ev for ev in sink.events if ev.event_type == EventType.TEXT_DELTA]
    assert len(text_events) == 1
    assert text_events[0].payload.text == "周报完成"

    # 3. 卡片与审批入站回调
    card_body = json.dumps(
        {"event_id": "ev-card", "type": "card", "title": "系统告警", "body": "磁盘余量 10%"}
    ).encode()
    await adapter.handle_webhook(
        {"X-BotBod-Signature": compute_hmac_sha256_signature(secret, card_body)}, card_body
    )
    assert any(ev.event_type == EventType.ASSISTANT_CARD for ev in sink.events)

    ap_id = "11111111-1111-4111-8111-111111111111"
    int_id = "22222222-2222-4222-8222-222222222222"
    ap_body = json.dumps(
        {
            "event_id": "ev-ap",
            "type": "approval_prompt",
            "approval_id": ap_id,
            "interaction_id": int_id,
            "title": "重启服务",
            "summary": "是否重启生产队列",
            "risk_level": "critical",
        }
    ).encode()
    await adapter.handle_webhook(
        {"X-BotBod-Signature": compute_hmac_sha256_signature(secret, ap_body)}, ap_body
    )
    assert any(ev.event_type == EventType.APPROVAL_PROMPT for ev in sink.events)

    # 4. 审批提交与取消任务幂等性
    ap_ack = await adapter.submit_approval(
        ap_id,
        ApprovalDecisionInput(
            approval_id=ap_id,
            interaction_id=int_id,
            decision=ApprovalDecisionValue.APPROVE,
            nonce_token="n" * 40,
            source=ApprovalSource.PHYSICAL_BUTTON,
        ),
    )
    assert ap_ack.accepted is True

    slow_ack = await adapter.dispatch_turn(_make_turn("slow-cancel"))
    c1 = await adapter.cancel_task(slow_ack.task_id)
    assert c1.cancelled is True
    assert c1.final_state == CancelFinalState.CANCELLED

    c2 = await adapter.cancel_task(slow_ack.task_id)
    assert c2.cancelled is False
    assert c2.final_state == CancelFinalState.ALREADY_FINISHED

    with pytest.raises(AdapterError) as exc_nf:
        await adapter.cancel_task("gwh-not-exist")
    assert exc_nf.value.code == AdapterErrorCode.TASK_NOT_FOUND

    hold_release.set()
    await adapter.close()


@pytest.mark.asyncio
async def test_approval_prompt_with_body_not_swallowed_by_card_and_custom_bot_env_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归：带 title+body 的审批回调不被卡片误吞；自定义多实例不串用全局环境变量。"""
    monkeypatch.setenv("BOTBOD_GENERIC_WEBHOOK_URL", "https://global-default.example.invalid/hook")
    monkeypatch.setenv("BOTBOD_GENERIC_WEBHOOK_TOKEN", "global-only-secret-001")
    monkeypatch.setenv("BOTBOD_GENERIC_WEBHOOK_HMAC_SECRET", "global-only-hmac-002")

    default_cfg = GenericWebhookConfig.from_mapping({})
    assert default_cfg.webhook_url == "https://global-default.example.invalid/hook"
    assert default_cfg.auth_token == "global-only-secret-001"
    assert default_cfg.hmac_secret == "global-only-hmac-002"

    custom_cfg = GenericWebhookConfig.from_mapping({"bot_id": "custom-n8n-bot"})
    assert custom_cfg.bot_id == "custom-n8n-bot"
    assert custom_cfg.webhook_url == ""
    assert custom_cfg.auth_token == ""
    assert custom_cfg.hmac_secret == ""

    secret = "wh-approval-secret-02"
    adapter = GenericWebhookAdapter(
        {
            "bot_id": "approval-bot",
            "webhook_url": "https://bot.example.invalid/hook",
            "auth_mode": "hmac_sha256",
            "hmac_secret": secret,
        }
    )
    sink = _CollectorSink()
    await adapter.subscribe_events(sink)

    ap_id = "55555555-5555-4555-8555-555555555555"
    int_id = "66666666-6666-4666-8666-666666666666"
    payload = json.dumps(
        {
            "event_id": "ev-ap-with-body",
            "type": "approval_prompt",
            "approval_id": ap_id,
            "interaction_id": int_id,
            "title": "高危发布确认",
            "body": "即将覆盖生产配置，请物理按键确认",
            "risk_level": "critical",
        }
    ).encode()
    res = await adapter.handle_webhook(
        {"X-BotBod-Signature": compute_hmac_sha256_signature(secret, payload)},
        payload,
    )
    assert res["status_code"] == 200
    assert len(sink.events) == 1
    assert sink.events[0].event_type == EventType.APPROVAL_PROMPT
    assert sink.events[0].payload.summary == "即将覆盖生产配置，请物理按键确认"
    await adapter.close()


@pytest.mark.asyncio
async def test_non_ascii_inbound_tokens_and_signatures_rejected_cleanly() -> None:
    """安全回归：入站非 ASCII 令牌或签名须按字节常量时间拒收（401），严禁抛 TypeError。"""
    from botbod_adapter_generic_webhook.config import verify_hmac_sha256_signature

    body = json.dumps({"event_id": "ev-non-ascii", "text": "hello"}).encode("utf-8")

    # 1. verify_hmac_sha256_signature 直接传入非 ASCII 签名串不得抛 TypeError
    assert verify_hmac_sha256_signature("ascii-secret-1", body, "sha256=中文非法签名🔐") is False
    assert verify_hmac_sha256_signature("ascii-secret-1", body, "非ASCII无前缀🚀") is False
    assert verify_hmac_sha256_signature("中文密钥🔐", body, "sha256=deadbeef") is False
    valid_cn_sig = compute_hmac_sha256_signature("中文密钥🔐", body)
    assert verify_hmac_sha256_signature("中文密钥🔐", body, valid_cn_sig) is True

    # 2. bearer 模式下非 ASCII 请求头令牌必须抛 AdapterError(AUTH_INVALID)
    bearer_adapter = GenericWebhookAdapter(
        {
            "bot_id": "non-ascii-bearer",
            "webhook_url": "https://bot.example.invalid/hook",
            "auth_mode": "bearer",
            "auth_token": "valid-ascii-token-001",
        }
    )
    with pytest.raises(AdapterError) as exc_bearer:
        await bearer_adapter.handle_webhook({"Authorization": "Bearer 非法令牌🚀"}, body)
    assert exc_bearer.value.code == AdapterErrorCode.AUTH_INVALID
    await bearer_adapter.close()

    # 3. custom_header 模式下非 ASCII 请求头令牌必须抛 AdapterError(AUTH_INVALID)
    header_adapter = GenericWebhookAdapter(
        {
            "bot_id": "non-ascii-header",
            "webhook_url": "https://bot.example.invalid/hook",
            "auth_mode": "custom_header",
            "auth_header_name": "X-Webhook-Token",
            "auth_token": "valid-header-token-002",
        }
    )
    with pytest.raises(AdapterError) as exc_hdr:
        await header_adapter.handle_webhook({"X-Webhook-Token": "自定义非ASCII密钥🔑"}, body)
    assert exc_hdr.value.code == AdapterErrorCode.AUTH_INVALID
    await header_adapter.close()

    # 4. hmac_sha256 模式下非 ASCII 签名请求头必须抛 AdapterError(AUTH_INVALID)
    hmac_adapter = GenericWebhookAdapter(
        {
            "bot_id": "non-ascii-hmac",
            "webhook_url": "https://bot.example.invalid/hook",
            "auth_mode": "hmac_sha256",
            "hmac_secret": "hmac-ascii-secret-003",
        }
    )
    with pytest.raises(AdapterError) as exc_hmac:
        await hmac_adapter.handle_webhook({"X-BotBod-Signature": "sha256=非ASCII签名⚡"}, body)
    assert exc_hmac.value.code == AdapterErrorCode.AUTH_INVALID
    await hmac_adapter.close()

    # 5. 若两端均含合法 UTF-8 非 ASCII 令牌，字节级常量时间比对仍应准确放行
    utf8_adapter = GenericWebhookAdapter(
        {
            "bot_id": "utf8-token-bot",
            "webhook_url": "https://bot.example.invalid/hook",
            "auth_mode": "bearer",
            "auth_token": "令牌-UTF8-验证",
        }
    )
    ok_res = await utf8_adapter.handle_webhook({"Authorization": "Bearer 令牌-UTF8-验证"}, body)
    assert ok_res["status_code"] == 200
    await utf8_adapter.close()

    # 6. 模拟 ASGI 对原始非 ASCII 请求头按 latin-1 解码后的输入，绝不触发 500 TypeError
    latin1_decoded_tok = b"\xe4\xb8\xad\xe6\x96\x87\xff\xfe".decode("latin-1")
    for mode, cfg_extra, hdr_key, hdr_val in (
        ("bearer", {"auth_token": "ascii-tok"}, "Authorization", f"Bearer {latin1_decoded_tok}"),
        (
            "custom_header",
            {"auth_token": "ascii-tok", "auth_header_name": "X-Webhook-Token"},
            "X-Webhook-Token",
            latin1_decoded_tok,
        ),
        (
            "hmac_sha256",
            {"hmac_secret": "ascii-sec"},
            "X-BotBod-Signature",
            f"sha256={latin1_decoded_tok}",
        ),
    ):
        adp = GenericWebhookAdapter(
            {
                "bot_id": f"latin1-{mode}",
                "webhook_url": "https://bot.example.invalid/hook",
                "auth_mode": mode,
                **cfg_extra,
            }
        )
        with pytest.raises(AdapterError) as exc_l1:
            await adp.handle_webhook({hdr_key: hdr_val}, body)
        assert exc_l1.value.code == AdapterErrorCode.AUTH_INVALID
        await adp.close()
