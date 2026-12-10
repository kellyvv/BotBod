"""F23 Standard Webhooks 出站派活、审批取消、防御拦截、故障重试与并发防串台测试。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from botbod_adapter_grok_bot import GrokBotAdapter
from botbod_adapter_sdk.errors import MAX_ERROR_MESSAGE_LENGTH, AdapterError, AdapterErrorCode
from botbod_adapter_sdk.models import (
    ApprovalDecisionInput,
    ApprovalSource,
    AsyncQueueEventSink,
    CancelFinalState,
    DispatchTaskStatus,
    EventType,
    MediaItem,
    MediaKind,
    TurnContext,
    TurnModality,
)
from botbod_adapter_sdk.webhooks import verify_webhook


async def noop_sleep(_delay: float) -> None:
    return None


def _make_turn(
    turn_id: str = "turn-01",
    *,
    session_id: str = "sess-01",
    node_id: str = "esp32-desk-01",
    text: str | None = "总结今日重点事项",
) -> TurnContext:
    return TurnContext(
        turn_id=turn_id,
        node_id=node_id,
        bot_id="grok-bot",
        session_id=session_id,
        modality=TurnModality.TEXT,
        text=text,
    )


async def test_dispatch_turn_sends_valid_signed_webhook(primary_secret: str) -> None:
    """UT-F23-04：dispatch_turn 签发标准三头请求并可通过 verify_webhook 验签。"""
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        raw_body = request.content
        headers = dict(request.headers)
        verified = verify_webhook(headers, raw_body, primary_secret)
        captured.append(
            {
                "url": str(request.url),
                "headers": headers,
                "json": json.loads(verified.payload.decode("utf-8")),
                "msg_id": verified.msg_id,
            }
        )
        return httpx.Response(200, json={"ok": True, "webhook_id": verified.msg_id})

    adapter = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/v1/webhook",
            "webhook_secret": primary_secret,
        },
        http_transport=httpx.MockTransport(handler),
        sleep_fn=noop_sleep,
    )
    try:
        ack = await adapter.dispatch_turn(_make_turn())
        assert ack.accepted is True
        assert ack.status == DispatchTaskStatus.QUEUED
        assert ack.task_id.startswith("grok-task-")
        assert len(captured) == 1
        sent = captured[0]["json"]
        assert sent["turn_id"] == "turn-01"
        assert sent["task_id"] == ack.task_id
        assert sent["node_id"] == "esp32-desk-01"
        assert sent["session_id"] == "sess-01"
        assert sent["text"] == "总结今日重点事项"
    finally:
        await adapter.close()


async def test_submit_approval_and_cancel_task_lifecycle(primary_secret: str) -> None:
    """UT-F23-05：submit_approval 签发回执；cancel_task 支持取消、幂等已完结及未知任务报错。"""
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        verified = verify_webhook(dict(request.headers), request.content, primary_secret)
        captured.append(json.loads(verified.payload.decode("utf-8")))
        return httpx.Response(200, json={"ok": True})

    adapter = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_secret": primary_secret,
        },
        http_transport=httpx.MockTransport(handler),
        sleep_fn=noop_sleep,
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    try:
        ack = await adapter.dispatch_turn(_make_turn("turn-lifecycle"))
        approval_id = "99999999-9999-4999-8999-999999999999"
        decision = ApprovalDecisionInput(
            approval_id=approval_id,
            interaction_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            decision="approve",
            nonce_token="nonce_grok_0123456789abcdef0123456789abcdef",
            source=ApprovalSource.PHYSICAL_BUTTON,
        )
        apr_ack = await adapter.submit_approval(approval_id, decision)
        assert apr_ack.accepted is True
        assert apr_ack.approval_id == approval_id

        cancel_ack = await adapter.cancel_task(ack.task_id)
        assert cancel_ack.cancelled is True
        assert cancel_ack.final_state == CancelFinalState.CANCELLED

        # 已取消任务再次取消必须幂等返回 already_finished
        repeat_cancel = await adapter.cancel_task(ack.task_id)
        assert repeat_cancel.cancelled is False
        assert repeat_cancel.final_state == CancelFinalState.ALREADY_FINISHED

        # 未知任务抛 TASK_NOT_FOUND
        with pytest.raises(AdapterError) as missing_exc:
            await adapter.cancel_task("grok-task-nonexistent")
        assert missing_exc.value.code == AdapterErrorCode.TASK_NOT_FOUND

        events = sink.drain()
        assert any(
            ev.event_type == EventType.TASK_DONE
            and ev.task_id == ack.task_id
            and ev.payload.final_state == "cancelled"
            for ev in events
        )
        assert [item["type"] for item in captured] == [
            "turn.dispatch",
            "approval_decision",
            "task.cancel",
        ]
    finally:
        await adapter.close()


@pytest.mark.parametrize("bad_secret", ["", "   ", "plain_non_whsec_secret", "whsec_***invalid"])
async def test_missing_or_invalid_webhook_secret_never_downgrades(bad_secret: str) -> None:
    """UT-F23-08：缺失或非法签名密钥严禁明文降级发送，出站请求必须为 0。"""
    outbound_calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal outbound_calls
        outbound_calls += 1
        return httpx.Response(200, json={"ok": True})

    adapter = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_secret": bad_secret,
        },
        http_transport=httpx.MockTransport(handler),
        sleep_fn=noop_sleep,
    )
    try:
        with pytest.raises(AdapterError) as exc_info:
            await adapter.dispatch_turn(_make_turn())
        assert exc_info.value.code == AdapterErrorCode.AUTH_INVALID
        assert outbound_calls == 0

        with pytest.raises(AdapterError) as apr_exc:
            await adapter.submit_approval(
                "99999999-9999-4999-8999-999999999999",
                ApprovalDecisionInput(
                    approval_id="99999999-9999-4999-8999-999999999999",
                    interaction_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                    decision="deny",
                    nonce_token="nonce_grok_0123456789abcdef0123456789abcdef",
                    source=ApprovalSource.TOUCH_WIDGET,
                ),
            )
        assert apr_exc.value.code == AdapterErrorCode.AUTH_INVALID
        assert outbound_calls == 0
    finally:
        await adapter.close()


@pytest.mark.parametrize("blank_text", [None, "", "   \t\n  "])
async def test_blank_text_turn_rejected_locally_with_zero_outbound(
    primary_secret: str,
    blank_text: str | None,
) -> None:
    """UT-F23-09：空白文本轮次在本地拦截返回 INVALID_TURN_CONTEXT，零出站请求。"""
    outbound_calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal outbound_calls
        outbound_calls += 1
        return httpx.Response(200, json={"ok": True})

    adapter = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_secret": primary_secret,
        },
        http_transport=httpx.MockTransport(handler),
        sleep_fn=noop_sleep,
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)
    try:
        with pytest.raises(AdapterError) as exc_info:
            await adapter.dispatch_turn(_make_turn(text=blank_text))
        assert exc_info.value.code == AdapterErrorCode.INVALID_TURN_CONTEXT
        assert outbound_calls == 0
        events = sink.drain()
        assert len(events) == 1
        assert events[0].event_type == EventType.TASK_ERROR
        assert events[0].payload.code == AdapterErrorCode.INVALID_TURN_CONTEXT
    finally:
        await adapter.close()


async def test_upstream_fault_mapping_bounded_retries_and_oom_guard(
    primary_secret: str,
) -> None:
    """UT-F23-10：持续 500 按 max_retries 有限重试退出；401/429/504/5MiB 精确映射。"""
    # 1. 持续 HTTP 500：max_retries=2 时总计尝试 3 次后抛出 UPSTREAM_UNAVAILABLE
    attempts_500 = 0

    def handler_500(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts_500
        attempts_500 += 1
        return httpx.Response(500, json={"error": f"down with {primary_secret}"})

    adapter_500 = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_secret": primary_secret,
            "max_retries": 2,
        },
        http_transport=httpx.MockTransport(handler_500),
        sleep_fn=noop_sleep,
    )
    try:
        with pytest.raises(AdapterError) as exc_500:
            await adapter_500.dispatch_turn(_make_turn("turn-500"))
        assert attempts_500 == 3
        assert exc_500.value.code == AdapterErrorCode.UPSTREAM_UNAVAILABLE
        assert primary_secret not in exc_500.value.message
    finally:
        await adapter_500.close()

    # 2. HTTP 401 -> AUTH_INVALID (不重试) 与 HTTP 504 -> UPSTREAM_TIMEOUT
    for status_code, expected_code in (
        (401, AdapterErrorCode.AUTH_INVALID),
        (504, AdapterErrorCode.UPSTREAM_TIMEOUT),
    ):
        adapter_status = GrokBotAdapter(
            {
                "webhook_url": "https://grok.example.invalid/webhook",
                "webhook_secret": primary_secret,
                "max_retries": 0,
            },
            http_transport=httpx.MockTransport(
                lambda _req, code=status_code: httpx.Response(
                    code, text=f"err {primary_secret}"
                )
            ),
            sleep_fn=noop_sleep,
        )
        try:
            with pytest.raises(AdapterError) as exc_st:
                await adapter_status.dispatch_turn(_make_turn(f"turn-{status_code}"))
            assert exc_st.value.code == expected_code
            assert primary_secret not in exc_st.value.message
        finally:
            await adapter_status.close()

    # 3. HTTP 429 带 Retry-After=3：映射 RATE_LIMITED 且保留 retry_after_ms=3000
    adapter_429 = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_secret": primary_secret,
            "max_retries": 0,
        },
        http_transport=httpx.MockTransport(
            lambda _req: httpx.Response(429, headers={"Retry-After": "3"}, text="slow down")
        ),
        sleep_fn=noop_sleep,
    )
    try:
        with pytest.raises(AdapterError) as exc_429:
            await adapter_429.dispatch_turn(_make_turn("turn-429"))
        assert exc_429.value.code == AdapterErrorCode.RATE_LIMITED
        assert exc_429.value.retry_after_ms == 3000
    finally:
        await adapter_429.close()

    # 3. 5 MiB 超大响应体：流式截断并在到达阈值后立即停止读取
    class OversizedStream(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.chunks_yielded = 0

        async def __aiter__(self):
            chunk = b"A" * (64 * 1024)
            for _ in range(80):  # 5 MiB
                self.chunks_yielded += 1
                yield chunk

    stream_obj = OversizedStream()

    adapter_oom = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_secret": primary_secret,
            "max_retries": 0,
            "max_body_bytes": 128 * 1024,
        },
        http_transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, stream=stream_obj)
        ),
        sleep_fn=noop_sleep,
    )
    try:
        with pytest.raises(AdapterError) as exc_oom:
            await adapter_oom.dispatch_turn(_make_turn("turn-oom"))
        assert exc_oom.value.code == AdapterErrorCode.UPSTREAM_UNAVAILABLE
        assert stream_obj.chunks_yielded < 80
    finally:
        await adapter_oom.close()


async def test_concurrent_10_turns_generate_unique_webhook_ids_without_crosstalk(
    primary_secret: str,
) -> None:
    """UT-F23-12：10 轮高并发 dispatch_turn 产出 10 个互异 webhook-id 与 task_id，零串台。"""
    records: list[dict[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.01)
        verified = verify_webhook(dict(request.headers), request.content, primary_secret)
        payload = json.loads(verified.payload.decode("utf-8"))
        records.append(
            {
                "webhook_id": verified.msg_id,
                "turn_id": payload["turn_id"],
                "session_id": payload["session_id"],
                "task_id": payload["task_id"],
            }
        )
        return httpx.Response(200, json={"ok": True})

    adapter = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_secret": primary_secret,
        },
        http_transport=httpx.MockTransport(handler),
        sleep_fn=noop_sleep,
    )
    try:
        turns = [
            _make_turn(
                turn_id=f"turn-conc-{i}",
                session_id=f"sess-conc-{i}",
                node_id=f"node-conc-{i}",
                text=f"并发请求-{i}",
            )
            for i in range(10)
        ]
        acks = await asyncio.gather(*(adapter.dispatch_turn(t) for t in turns))

        assert len(acks) == 10
        assert len(records) == 10
        assert len({ack.task_id for ack in acks}) == 10
        assert len({rec["webhook_id"] for rec in records}) == 10

        by_task = {rec["task_id"]: rec for rec in records}
        for i, ack in enumerate(acks):
            rec = by_task[ack.task_id]
            assert rec["turn_id"] == f"turn-conc-{i}"
            assert rec["session_id"] == f"sess-conc-{i}"
            snap = await adapter.get_task_snapshot(ack.task_id)
            assert snap is not None
            assert snap["turn_id"] == f"turn-conc-{i}"
            assert snap["status"] == "queued"
    finally:
        await adapter.close()


async def test_concurrent_double_cancel_sends_single_remote_cancel_and_single_event(
    primary_secret: str,
) -> None:
    """同一 task_id 并发双取消严格仅发送 1 次远端取消、发射 1 次 task_done(cancelled)。"""
    cancel_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal cancel_calls
        payload = json.loads(request.content.decode("utf-8"))
        if payload.get("type") == "task.cancel":
            cancel_calls += 1
            await asyncio.sleep(0.03)
        return httpx.Response(200, json={"ok": True})

    adapter = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_secret": primary_secret,
        },
        http_transport=httpx.MockTransport(handler),
        sleep_fn=noop_sleep,
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    try:
        ack = await adapter.dispatch_turn(_make_turn("turn-double-cancel"))
        res1, res2 = await asyncio.gather(
            adapter.cancel_task(ack.task_id),
            adapter.cancel_task(ack.task_id),
        )
        assert cancel_calls == 1
        assert {res1.cancelled, res2.cancelled} == {True, False}
        assert {res1.final_state, res2.final_state} == {
            CancelFinalState.CANCELLED,
            CancelFinalState.ALREADY_FINISHED,
        }
        cancel_events = [
            ev
            for ev in sink.drain()
            if ev.event_type == EventType.TASK_DONE and ev.payload.final_state == "cancelled"
        ]
        assert len(cancel_events) == 1
    finally:
        await adapter.close()


async def test_cancel_vs_inbound_completed_and_error_state_guard(
    primary_secret: str,
) -> None:
    """取消在途期间入站先完成时绝不覆写状态；已 error 任务幂等返回 already_finished。"""
    from botbod_adapter_sdk.webhooks import sign_webhook

    cancel_started = asyncio.Event()
    allow_cancel_finish = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        if payload.get("type") == "task.cancel":
            cancel_started.set()
            await allow_cancel_finish.wait()
        return httpx.Response(200, json={"ok": True})

    adapter = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_secret": primary_secret,
        },
        http_transport=httpx.MockTransport(handler),
        sleep_fn=noop_sleep,
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    try:
        ack = await adapter.dispatch_turn(_make_turn("turn-race-done"))
        cancel_coro = asyncio.create_task(adapter.cancel_task(ack.task_id))
        await cancel_started.wait()

        # 在取消请求尚未返回时，入站先推送 task_done(completed)
        inbound_body = json.dumps(
            {
                "event_type": "task_done",
                "task_id": ack.task_id,
                "payload": {"final_state": "completed", "summary_text": "已完成"},
            }
        ).encode("utf-8")
        inbound_headers = sign_webhook(primary_secret, inbound_body, msg_id="msg_race_done")
        await adapter.handle_webhook(inbound_headers, inbound_body)

        allow_cancel_finish.set()
        cancel_ack = await cancel_coro

        assert cancel_ack.cancelled is False
        assert cancel_ack.final_state == CancelFinalState.ALREADY_FINISHED

        snap = await adapter.get_task_snapshot(ack.task_id)
        assert snap is not None
        assert snap["status"] == "completed"

        events = sink.drain()
        done_states = [
            ev.payload.final_state for ev in events if ev.event_type == EventType.TASK_DONE
        ]
        assert done_states == ["completed"]

        # 已处于 error 终态的任务再次取消，必须返回 already_finished 且不发取消请求
        ack_err = await adapter.dispatch_turn(_make_turn("turn-err-state"))
        err_body = json.dumps(
            {
                "event_type": "task_error",
                "task_id": ack_err.task_id,
                "payload": {"code": "PROTOCOL_ERROR", "message": "上游失败"},
            }
        ).encode("utf-8")
        err_headers = sign_webhook(primary_secret, err_body, msg_id="msg_race_err")
        await adapter.handle_webhook(err_headers, err_body)

        err_cancel = await adapter.cancel_task(ack_err.task_id)
        assert err_cancel.cancelled is False
        assert err_cancel.final_state == CancelFinalState.ALREADY_FINISHED
    finally:
        await adapter.close()


async def test_error_and_task_error_redact_xai_secondary_secret_and_query_params(
    primary_secret: str,
) -> None:
    """恶意 403 JSON 错误体中的 xai-、secondary_secret 与 ?key= 必须全链路脱敏。"""
    xai_key = "xai-RealXAIGrokSecretKey9876543210abcdef"
    sec_plain = "RawSecondarySecretPlain998877"
    query_secret = "QueryParamSecretValue556677"
    raw_whsec_body = primary_secret.removeprefix("whsec_")

    malicious_body = json.dumps(
        {
            "error": "upstream rejected",
            "whsec": primary_secret,
            "whsec_raw": raw_whsec_body,
            "secondary_secret": sec_plain,
            "xai_key": xai_key,
            "detail_url": (
                f"https://api.x.ai/v1/chat?api_key={xai_key}"
                f"&key={query_secret}&secondary_secret={sec_plain}"
            ),
        }
    )

    adapter = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_secret": primary_secret,
            "secondary_secret": sec_plain,
            "api_key": xai_key,
            "max_retries": 0,
        },
        http_transport=httpx.MockTransport(lambda _req: httpx.Response(403, text=malicious_body)),
        sleep_fn=noop_sleep,
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    try:
        with pytest.raises(AdapterError) as exc_info:
            await adapter.dispatch_turn(_make_turn("turn-redact-403"))
        err_msg = exc_info.value.message
        assert len(err_msg) <= MAX_ERROR_MESSAGE_LENGTH

        events = sink.drain()
        assert len(events) == 1
        assert events[0].event_type == EventType.TASK_ERROR
        ev_msg = events[0].payload.message
        assert len(ev_msg) <= MAX_ERROR_MESSAGE_LENGTH

        for leaked in (primary_secret, raw_whsec_body, sec_plain, xai_key, query_secret):
            assert leaked not in err_msg
            assert leaked not in ev_msg
    finally:
        await adapter.close()


@pytest.mark.parametrize(
    ("modality", "bad_text"),
    [
        (TurnModality.TEXT, "\x00\x01\x07\x1b"),
        (TurnModality.TEXT, "\u200b\u200c\ufeff"),
        (TurnModality.VOICE, None),
        (TurnModality.IMAGE, None),
        (TurnModality.MIXED, None),
        (TurnModality.MIXED, "\u200b\x00\r\n"),
    ],
)
async def test_control_chars_zero_width_and_empty_modalities_rejected_locally(
    primary_secret: str,
    modality: TurnModality,
    bad_text: str | None,
) -> None:
    """控制字符、零宽字符及无载体非文本模态全部本地拦截，零出站请求。"""
    outbound_calls = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal outbound_calls
        outbound_calls += 1
        return httpx.Response(200, json={"ok": True})

    adapter = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_secret": primary_secret,
        },
        http_transport=httpx.MockTransport(handler),
        sleep_fn=noop_sleep,
    )
    try:
        ctx = TurnContext(
            turn_id="turn-invalid-ctl",
            node_id="esp32-desk-01",
            bot_id="grok-bot",
            session_id="sess-invalid-ctl",
            modality=modality,
            text=bad_text,
        )
        with pytest.raises(AdapterError) as exc_info:
            await adapter.dispatch_turn(ctx)
        assert exc_info.value.code == AdapterErrorCode.INVALID_TURN_CONTEXT
        assert outbound_calls == 0
    finally:
        await adapter.close()


async def test_media_only_non_text_modality_allowed(primary_secret: str) -> None:
    """IMAGE 模态携带 media_items 且 text=None 时应正常放行出站。"""
    outbound_calls = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal outbound_calls
        outbound_calls += 1
        return httpx.Response(200, json={"ok": True})

    adapter = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_secret": primary_secret,
        },
        http_transport=httpx.MockTransport(handler),
        sleep_fn=noop_sleep,
    )
    try:
        ctx = TurnContext(
            turn_id="turn-media-only",
            node_id="esp32-desk-01",
            bot_id="grok-bot",
            session_id="sess-media-only",
            modality=TurnModality.IMAGE,
            text=None,
            media_items=[
                MediaItem(
                    kind=MediaKind.IMAGE,
                    mime_type="image/jpeg",
                    byte_length=1024,
                    sha256="a" * 64,
                )
            ],
        )
        ack = await adapter.dispatch_turn(ctx)
        assert ack.accepted is True
        assert outbound_calls == 1
    finally:
        await adapter.close()


async def test_bounded_history_evicts_only_finished_tasks_and_approvals(
    primary_secret: str,
) -> None:
    """历史记录超过上限时仅淘汰最旧已完结任务与旧审批，活跃任务绝不被淘汰。"""
    adapter = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_secret": primary_secret,
        },
        http_transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={"ok": True})),
        sleep_fn=noop_sleep,
        max_history_entries=2,
    )
    try:
        active_ack = await adapter.dispatch_turn(_make_turn("turn-active"))
        finished_ids: list[str] = []
        for idx in range(4):
            ack = await adapter.dispatch_turn(_make_turn(f"turn-fin-{idx}"))
            await adapter.cancel_task(ack.task_id)
            finished_ids.append(ack.task_id)

        # 活跃任务依然保留，最早的 2 条已完结任务已被淘汰
        assert await adapter.get_task_snapshot(active_ack.task_id) is not None
        assert await adapter.get_task_snapshot(finished_ids[0]) is None
        assert await adapter.get_task_snapshot(finished_ids[1]) is None
        assert await adapter.get_task_snapshot(finished_ids[2]) is not None
        assert await adapter.get_task_snapshot(finished_ids[3]) is not None

        for idx in range(4):
            aid = f"00000000-0000-4000-8000-00000000000{idx}"
            await adapter.submit_approval(
                aid,
                ApprovalDecisionInput(
                    approval_id=aid,
                    interaction_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                    decision="approve",
                    nonce_token="nonce_grok_0123456789abcdef0123456789abcdef",
                    source=ApprovalSource.PHYSICAL_BUTTON,
                ),
            )
        assert len(adapter._approvals) == 2
        assert "00000000-0000-4000-8000-000000000000" not in adapter._approvals
        assert "00000000-0000-4000-8000-000000000003" in adapter._approvals
    finally:
        await adapter.close()


async def test_bearer_mode_outbound_dispatch_approval_cancel_and_unique_ids() -> None:
    """Bearer 出站携带授权与 JSON 头，生成唯一 msg_ 投递 ID 且错误脱敏无泄露。"""
    bearer_tok = "grok_routine_live_key_abcdef1234567890"
    captured: list[dict[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.005)
        headers_lower = {k.lower(): v for k, v in request.headers.items()}
        assert headers_lower["authorization"] == f"Bearer {bearer_tok}"
        assert headers_lower["content-type"] == "application/json"
        assert "webhook-signature" not in headers_lower
        assert "webhook-timestamp" not in headers_lower
        payload = json.loads(request.content.decode("utf-8"))
        captured.append(payload)
        return httpx.Response(200, json={"ok": True})

    # 仅传 bearer_token 别名自动归一为 bearer 模式
    adapter = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/routine/trigger",
            "bearer_token": bearer_tok,
        },
        http_transport=httpx.MockTransport(handler),
        sleep_fn=noop_sleep,
    )
    assert adapter.config.webhook_auth_mode == "bearer"

    try:
        # 1. 并发 10 轮 dispatch_turn：产出 10 个互异 msg_<uuid> 投递 ID，零串台
        turns = [
            _make_turn(
                turn_id=f"turn-bearer-{i}",
                session_id=f"sess-bearer-{i}",
                node_id=f"node-bearer-{i}",
                text=f"Bearer 例程触发-{i}",
            )
            for i in range(10)
        ]
        acks = await asyncio.gather(*(adapter.dispatch_turn(t) for t in turns))
        delivery_ids: list[str] = []
        for ack in acks:
            snap = await adapter.get_task_snapshot(ack.task_id)
            assert snap is not None
            delivery_id = snap["delivery_id"]
            assert isinstance(delivery_id, str)
            assert delivery_id.startswith("msg_")
            delivery_ids.append(delivery_id)
        assert len(set(delivery_ids)) == 10

        # 2. submit_approval 与 cancel_task 同样携带 Bearer 头并记录 msg_ 投递 ID
        approval_id = "99999999-9999-4999-8999-999999999999"
        decision = ApprovalDecisionInput(
            approval_id=approval_id,
            interaction_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            decision="approve",
            nonce_token="nonce_grok_0123456789abcdef0123456789abcdef",
            source=ApprovalSource.PHYSICAL_BUTTON,
        )
        apr_ack = await adapter.submit_approval(approval_id, decision)
        assert apr_ack.accepted is True
        assert adapter._approvals[approval_id]["delivery_id"].startswith("msg_")

        cancel_ack = await adapter.cancel_task(acks[0].task_id)
        assert cancel_ack.cancelled is True
        assert cancel_ack.final_state == CancelFinalState.CANCELLED

        types = [item["type"] for item in captured]
        assert types.count("turn.dispatch") == 10
        assert types.count("approval_decision") == 1
        assert types.count("task.cancel") == 1
    finally:
        await adapter.close()

    # 3. 上游错误体回显明文 Bearer 令牌时，抛出异常与 task_error 必须彻底脱敏
    leaked_resp = json.dumps(
        {
            "error": "invalid routine bearer",
            "authorization": f"Bearer {bearer_tok}",
            "webhook_bearer_token": bearer_tok,
            "bearer_token": bearer_tok,
            "raw_echo": f"rejected token {bearer_tok}",
        }
    )
    err_adapter = GrokBotAdapter(
        {
            "webhook_auth_mode": "bearer",
            "webhook_url": "https://grok.example.invalid/routine/trigger",
            "webhook_bearer_token": bearer_tok,
            "max_retries": 0,
        },
        http_transport=httpx.MockTransport(lambda _req: httpx.Response(401, text=leaked_resp)),
        sleep_fn=noop_sleep,
    )
    sink = AsyncQueueEventSink()
    await err_adapter.subscribe_events(sink)
    try:
        with pytest.raises(AdapterError) as exc_info:
            await err_adapter.dispatch_turn(_make_turn("turn-bearer-401"))
        assert exc_info.value.code == AdapterErrorCode.AUTH_INVALID
        assert bearer_tok not in exc_info.value.message
        events = sink.drain()
        assert len(events) == 1
        assert events[0].event_type == EventType.TASK_ERROR
        assert bearer_tok not in events[0].payload.message
    finally:
        await err_adapter.close()


@pytest.mark.parametrize("bad_token", ["", "   "])
async def test_bearer_mode_missing_token_rejects_without_downgrade(bad_token: str) -> None:
    """Bearer 模式缺失或空白令牌时强拒抛 AUTH_INVALID，零出站请求，绝不降级明文。"""
    outbound_calls = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal outbound_calls
        outbound_calls += 1
        return httpx.Response(200, json={"ok": True})

    adapter = GrokBotAdapter(
        {
            "webhook_auth_mode": "bearer",
            "webhook_url": "https://grok.example.invalid/routine/trigger",
            "webhook_bearer_token": bad_token,
        },
        http_transport=httpx.MockTransport(handler),
        sleep_fn=noop_sleep,
    )
    try:
        with pytest.raises(AdapterError) as turn_exc:
            await adapter.dispatch_turn(_make_turn("turn-bearer-missing"))
        assert turn_exc.value.code == AdapterErrorCode.AUTH_INVALID
        assert outbound_calls == 0

        with pytest.raises(AdapterError) as apr_exc:
            await adapter.submit_approval(
                "99999999-9999-4999-8999-999999999999",
                ApprovalDecisionInput(
                    approval_id="99999999-9999-4999-8999-999999999999",
                    interaction_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                    decision="deny",
                    nonce_token="nonce_grok_0123456789abcdef0123456789abcdef",
                    source=ApprovalSource.TOUCH_WIDGET,
                ),
            )
        assert apr_exc.value.code == AdapterErrorCode.AUTH_INVALID
        assert outbound_calls == 0
    finally:
        await adapter.close()

    # 显式 standard_webhook 模式但仅提供 webhook_bearer_token 时仍要求合法 whsec_ 密钥
    std_adapter = GrokBotAdapter(
        {
            "webhook_auth_mode": "standard_webhook",
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_bearer_token": "grok_only_bearer_token_123456",
        },
        http_transport=httpx.MockTransport(handler),
        sleep_fn=noop_sleep,
    )
    try:
        with pytest.raises(AdapterError) as std_exc:
            await std_adapter.dispatch_turn(_make_turn("turn-std-no-whsec"))
        assert std_exc.value.code == AdapterErrorCode.AUTH_INVALID
        assert outbound_calls == 0
    finally:
        await std_adapter.close()
