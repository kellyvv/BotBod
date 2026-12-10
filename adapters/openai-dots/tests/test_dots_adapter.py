"""测试 OpenAIDotsAdapter 六大异步接口契约、5 分钟去重、审批防重放与取消任务。"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable, Mapping
from typing import Any

import httpx
import jsonschema
import pytest
from botbod_adapter_openai_dots import (
    DotsTransport,
    OpenAIDotsAdapter,
    OpenAIDotsConfig,
    SlackDotsTransport,
    TransportCallbackAction,
    TransportCallbackResult,
    TransportMessageResult,
    TransportSendRequest,
    TransportThreadMessage,
)
from botbod_adapter_sdk import (
    AdapterError,
    AdapterErrorCode,
    ApprovalAck,
    ApprovalDecisionInput,
    ApprovalDecisionValue,
    ApprovalSource,
    AsyncQueueEventSink,
    CancelAck,
    CancelFinalState,
    EventDeduplicator,
    HealthState,
    HealthStatus,
    TurnContext,
    TurnModality,
    VoiceCodec,
    VoiceSessionInput,
)


async def test_event_id_deduplication_within_300s_window(
    sign_slack_request: Callable[..., tuple[dict[str, str], bytes]],
) -> None:
    """TC-L3-19：同一 event_id 在 300s 窗内投递两次仅推一次总线，超过 300s 后恢复受理。"""
    fake_now = [1_800_000_000.0]
    signing_secret = "sec-dedup-test-123456"
    cfg = OpenAIDotsConfig(
        bot_token="xoxb-dedup-123456",
        signing_secret=signing_secret,
        allowed_channels=["C_DOTS_01"],
    )
    dedup = EventDeduplicator(ttl_seconds=300.0, clock=lambda: fake_now[0])
    transport = SlackDotsTransport(cfg, deduplicator=dedup, clock=lambda: fake_now[0])
    adapter = OpenAIDotsAdapter(cfg, transport=transport, clock=lambda: fake_now[0])
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    payload = {
        "type": "event_callback",
        "event_id": "Ev_L3_19_DEDUP_01",
        "event": {
            "type": "message",
            "channel": "C_DOTS_01",
            "user": "U_DOTS_999",
            "text": "来自 Dots 的去重消息",
            "ts": "1800000000.000100",
        },
    }
    headers, raw_body = sign_slack_request(
        payload,
        signing_secret=signing_secret,
        timestamp=int(fake_now[0]),
    )

    s1, b1 = await adapter.handle_webhook_event(headers, raw_body)
    assert s1 == 200 and b1["accepted"] is True
    assert len(sink.drain()) == 3

    # 300 秒窗内重复投递被幂等跳过
    s2, b2 = await adapter.handle_slack_event(headers, raw_body)
    assert s2 == 200 and b2["ignored"] is True and b2["reason"] == "duplicate_event"
    assert sink.drain() == []

    # 时间推移超过 300s 后恢复受理
    fake_now[0] += 301.0
    headers_later, raw_body_later = sign_slack_request(
        payload,
        signing_secret=signing_secret,
        timestamp=int(fake_now[0]),
    )
    s3, b3 = await adapter.handle_slack_event(headers_later, raw_body_later)
    assert s3 == 200 and b3["accepted"] is True
    assert len(sink.drain()) == 3
    await adapter.close()


async def test_dispatch_turn_rejects_blank_text_and_accepts_media_only() -> None:
    """验证 dispatch_turn 拒绝纯空白文本，并支持纯媒体多模态占位发送。"""
    posted: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        posted.append(body)
        return httpx.Response(200, json={"ok": True, "channel": "C1", "ts": "1796.001"})

    adapter = OpenAIDotsAdapter(
        {"bot_token": "xoxb-123456", "signing_secret": "sec-123456", "default_channel": "C1"},
        http_transport=httpx.MockTransport(_handler),
    )

    with pytest.raises(AdapterError) as exc_info:
        await adapter.dispatch_turn(
            TurnContext(
                turn_id="t-blank",
                node_id="n1",
                bot_id="openai-dots",
                session_id="s1",
                modality=TurnModality.TEXT,
                text="   \t\n  ",
            )
        )
    assert exc_info.value.code == AdapterErrorCode.INVALID_TURN_CONTEXT

    ack = await adapter.dispatch_turn(
        TurnContext(
            turn_id="t-audio",
            node_id="n1",
            bot_id="openai-dots",
            session_id="s1",
            modality=TurnModality.VOICE,
            user_intent_summary="询问明早日程",
        )
    )
    assert ack.accepted is True
    assert posted[0]["text"] == "询问明早日程"
    await adapter.close()


async def test_submit_approval_feedback_and_anti_replay(
    errors_schema: dict[str, Any],
) -> None:
    """验证 submit_approval 写入线程留痕、返回 ApprovalAck 及防重复重放校验。"""
    posted: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        posted.append(body)
        return httpx.Response(
            200,
            json={"ok": True, "channel": body["channel"], "ts": f"1796.{len(posted):03d}"},
        )

    adapter = OpenAIDotsAdapter(
        {
            "bot_token": "xoxb-approval-123456",
            "signing_secret": "sec-approval-123456",
            "default_channel": "C_DOTS_01",
        },
        http_transport=httpx.MockTransport(_handler),
    )
    await adapter.dispatch_turn(
        TurnContext(
            turn_id="t-app-1",
            node_id="n1",
            bot_id="openai-dots",
            session_id="s-app",
            modality=TurnModality.TEXT,
            text="请帮我拍照确认桌面快递",
        )
    )

    approval_id = str(uuid.uuid4())
    interaction_id = str(uuid.uuid4())
    decision = ApprovalDecisionInput(
        approval_id=approval_id,
        interaction_id=interaction_id,
        decision=ApprovalDecisionValue.APPROVE,
        nonce_token="n" * 36,
        source=ApprovalSource.PHYSICAL_BUTTON,
    )
    ack = await adapter.submit_approval(approval_id, decision)
    assert ack.accepted is True
    assert ack.approval_id == approval_id
    assert len(posted) == 2
    assert posted[1]["thread_ts"] == "1796.001"
    assert approval_id in posted[1]["text"]

    # 重复提交同 approval_id 或同 nonce_token 抛出 APPROVAL_EXPIRED 并符合 errors.schema.json
    with pytest.raises(AdapterError) as exc_replay:
        await adapter.submit_approval(approval_id, decision)
    assert exc_replay.value.code == AdapterErrorCode.APPROVAL_EXPIRED
    jsonschema.validate(instance=exc_replay.value.to_dict(), schema=errors_schema)

    # 不一致的 approval_id 抛出 PROTOCOL_ERROR
    other_id = str(uuid.uuid4())
    with pytest.raises(AdapterError) as exc_mismatch:
        await adapter.submit_approval(other_id, decision)
    assert exc_mismatch.value.code == AdapterErrorCode.PROTOCOL_ERROR
    await adapter.close()


async def test_cancel_task_lifecycle_and_suppresses_late_callback(
    sign_slack_request: Callable[..., tuple[dict[str, str], bytes]],
) -> None:
    """验证 cancel_task 覆盖不存在、运行中、已结束三态，并抑制已取消任务的延迟回调。"""
    signing_secret = "sec-cancel-123456"

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={"ok": True, "channel": body["channel"], "ts": "1796335300.000010"},
        )

    adapter = OpenAIDotsAdapter(
        {
            "bot_token": "xoxb-cancel-123456",
            "signing_secret": signing_secret,
            "default_channel": "C_DOTS_01",
            "allowed_channels": ["C_DOTS_01"],
        },
        http_transport=httpx.MockTransport(_handler),
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    # 1. 不存在的任务抛出 TASK_NOT_FOUND
    with pytest.raises(AdapterError) as exc_nf:
        await adapter.cancel_task("task_missing_999")
    assert exc_nf.value.code == AdapterErrorCode.TASK_NOT_FOUND

    # 2. 派发并取消运行中任务
    dispatch_ack = await adapter.dispatch_turn(
        TurnContext(
            turn_id="t-cancel-1",
            node_id="n1",
            bot_id="openai-dots",
            session_id="s-cancel",
            modality=TurnModality.TEXT,
            text="执行可取消任务",
        )
    )
    _ = sink.drain()

    cancel_ack = await adapter.cancel_task(dispatch_ack.task_id)
    assert cancel_ack.cancelled is True
    assert cancel_ack.final_state == "cancelled"
    ev_types = [ev.event_type for ev in sink.drain()]
    assert ev_types == ["task_done", "agent_status"]

    # 3. 再次取消已结束任务返回 already_finished
    cancel_again = await adapter.cancel_task(dispatch_ack.task_id)
    assert cancel_again.cancelled is False
    assert cancel_again.final_state == "already_finished"

    # 4. 该线程后续到达的延迟回复不再推向总线
    headers, raw_body = sign_slack_request(
        {
            "type": "event_callback",
            "event_id": "Ev_late_after_cancel",
            "event": {
                "type": "message",
                "channel": "C_DOTS_01",
                "bot_id": "B_DOTS",
                "text": "迟到的回复",
                "thread_ts": "1796335300.000010",
            },
        },
        signing_secret=signing_secret,
    )
    status, body = await adapter.handle_slack_event(headers, raw_body)
    assert status == 200
    assert body["accepted"] is False
    assert sink.drain() == []
    await adapter.close()


async def test_open_voice_stream_raises_unsupported_capability() -> None:
    """OpenAI Dots 未开启实时语音流能力，调用 open_voice_stream 抛出 UNSUPPORTED_CAPABILITY。"""
    adapter = OpenAIDotsAdapter({})
    with pytest.raises(AdapterError) as exc_info:
        await adapter.open_voice_stream(
            VoiceSessionInput(
                session_id="s-voice",
                node_id="n-voice",
                sample_rate=16000,
                codec=VoiceCodec.OPUS,
            )
        )
    assert exc_info.value.code == AdapterErrorCode.UNSUPPORTED_CAPABILITY
    await adapter.close()


async def test_adapter_ignores_blank_inbound_texts_from_custom_transport() -> None:
    """验证编排层拦截自定义 DotsTransport 返回的空串与纯空白文本，不崩溃也不下发空白卡片。"""

    class _BlankInboundTransport(DotsTransport):
        backend_name = "blank_test"

        def __init__(self) -> None:
            self.callback_texts: list[str | None] = ["", "   \t\n  "]

        async def health_check(self) -> HealthStatus:
            return HealthStatus(healthy=True, status=HealthState.OK, latency_ms=0.1, detail="ok")

        async def send_message(self, req: TransportSendRequest) -> TransportMessageResult:
            return TransportMessageResult(
                remote_message_id="m1",
                thread_ref="th1",
                channel_ref="ch1",
                accepted_at_ms=1,
            )

        async def fetch_thread_context(
            self,
            channel_ref: str,
            thread_ref: str,
            *,
            oldest: str | None = None,
            limit: int = 50,
        ) -> list[TransportThreadMessage]:
            return [
                TransportThreadMessage(
                    message_id="msg-empty",
                    thread_ref=thread_ref,
                    channel_ref=channel_ref,
                    text="",
                    ts_ms=10,
                ),
                TransportThreadMessage(
                    message_id="msg-spaces",
                    thread_ref=thread_ref,
                    channel_ref=channel_ref,
                    text="   \n ",
                    ts_ms=11,
                ),
            ]

        async def verify_and_parse_callback(
            self,
            headers: Mapping[str, str],
            raw_body: bytes | str,
        ) -> TransportCallbackResult:
            next_text = self.callback_texts.pop(0) if self.callback_texts else None
            return TransportCallbackResult(
                action=TransportCallbackAction.MESSAGE,
                event_id="ev_blank",
                channel_ref="ch1",
                thread_ref="th1",
                text=next_text,
            )

        async def submit_approval_feedback(
            self,
            approval_id: str,
            decision: ApprovalDecisionInput,
            *,
            channel_ref: str | None = None,
            thread_ref: str | None = None,
        ) -> ApprovalAck:
            return ApprovalAck(accepted=True, approval_id=approval_id)

        async def cancel_remote_task(
            self,
            task_id: str,
            *,
            channel_ref: str | None = None,
            thread_ref: str | None = None,
        ) -> CancelAck:
            return CancelAck(
                task_id=task_id,
                cancelled=True,
                final_state=CancelFinalState.CANCELLED,
            )

    adapter = OpenAIDotsAdapter({}, transport=_BlankInboundTransport())
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    for _ in range(3):
        status, body = await adapter.handle_slack_event({}, b"{}")
        assert status == 200
        assert body["accepted"] is False
        assert body["ignored"] is True
        assert body["reason"] == "empty_content"

    pulled = await adapter.pull_thread_replies("ch1", "th1")
    assert pulled == []
    assert sink.drain() == []
    await adapter.close()


async def test_submit_approval_concurrent_idempotency() -> None:
    """验证高并发下同一 approval_id 的 submit_approval 严格仅提交 1 次，其余被防重放拦截。"""
    submit_calls = 0

    class _SlowApprovalTransport(DotsTransport):
        backend_name = "slow_approval"

        async def health_check(self) -> HealthStatus:
            return HealthStatus(healthy=True, status=HealthState.OK, latency_ms=0.1, detail="ok")

        async def send_message(self, req: TransportSendRequest) -> TransportMessageResult:
            return TransportMessageResult(
                remote_message_id="m1",
                thread_ref="th1",
                channel_ref="ch1",
                accepted_at_ms=1,
            )

        async def fetch_thread_context(
            self,
            channel_ref: str,
            thread_ref: str,
            *,
            oldest: str | None = None,
            limit: int = 50,
        ) -> list[TransportThreadMessage]:
            return []

        async def verify_and_parse_callback(
            self,
            headers: Mapping[str, str],
            raw_body: bytes | str,
        ) -> TransportCallbackResult:
            return TransportCallbackResult(action=TransportCallbackAction.IGNORE)

        async def submit_approval_feedback(
            self,
            approval_id: str,
            decision: ApprovalDecisionInput,
            *,
            channel_ref: str | None = None,
            thread_ref: str | None = None,
        ) -> ApprovalAck:
            nonlocal submit_calls
            submit_calls += 1
            await asyncio.sleep(0.02)
            return ApprovalAck(accepted=True, approval_id=approval_id)

        async def cancel_remote_task(
            self,
            task_id: str,
            *,
            channel_ref: str | None = None,
            thread_ref: str | None = None,
        ) -> CancelAck:
            return CancelAck(
                task_id=task_id,
                cancelled=True,
                final_state=CancelFinalState.CANCELLED,
            )

    adapter = OpenAIDotsAdapter({}, transport=_SlowApprovalTransport())
    approval_id = str(uuid.uuid4())
    decision = ApprovalDecisionInput(
        approval_id=approval_id,
        interaction_id=str(uuid.uuid4()),
        decision=ApprovalDecisionValue.APPROVE,
        nonce_token="c" * 36,
        source=ApprovalSource.PHYSICAL_BUTTON,
    )

    results = await asyncio.gather(
        *[adapter.submit_approval(approval_id, decision) for _ in range(5)],
        return_exceptions=True,
    )
    successes = [item for item in results if isinstance(item, ApprovalAck)]
    failures = [item for item in results if isinstance(item, AdapterError)]
    assert submit_calls == 1
    assert len(successes) == 1
    assert len(failures) == 4
    assert all(err.code == AdapterErrorCode.APPROVAL_EXPIRED for err in failures)
    await adapter.close()


async def test_adapter_audit_records_capped_at_500() -> None:
    """验证 OpenAIDotsAdapter._audit_records 与传输层一致最多保留最近 500 条审计记录。"""

    class _AuditTransport(DotsTransport):
        backend_name = "audit_test"

        async def health_check(self) -> HealthStatus:
            return HealthStatus(healthy=True, status=HealthState.OK, latency_ms=0.1, detail="ok")

        async def send_message(self, req: TransportSendRequest) -> TransportMessageResult:
            return TransportMessageResult(
                remote_message_id="m1",
                thread_ref="th1",
                channel_ref="ch1",
                accepted_at_ms=1,
            )

        async def fetch_thread_context(
            self,
            channel_ref: str,
            thread_ref: str,
            *,
            oldest: str | None = None,
            limit: int = 50,
        ) -> list[TransportThreadMessage]:
            return []

        async def verify_and_parse_callback(
            self,
            headers: Mapping[str, str],
            raw_body: bytes | str,
        ) -> TransportCallbackResult:
            return TransportCallbackResult(
                action=TransportCallbackAction.IGNORE,
                ignore_reason="channel_not_allowed",
                audit_detail={"idx": raw_body.decode("utf-8")},
            )

        async def submit_approval_feedback(
            self,
            approval_id: str,
            decision: ApprovalDecisionInput,
            *,
            channel_ref: str | None = None,
            thread_ref: str | None = None,
        ) -> ApprovalAck:
            return ApprovalAck(accepted=True, approval_id=approval_id)

        async def cancel_remote_task(
            self,
            task_id: str,
            *,
            channel_ref: str | None = None,
            thread_ref: str | None = None,
        ) -> CancelAck:
            return CancelAck(
                task_id=task_id,
                cancelled=True,
                final_state=CancelFinalState.CANCELLED,
            )

    adapter = OpenAIDotsAdapter({}, transport=_AuditTransport())
    for idx in range(550):
        await adapter.handle_slack_event({}, str(idx).encode("utf-8"))

    assert len(adapter.audit_records) == 500
    assert adapter.audit_records[0]["idx"] == "50"
    assert adapter.audit_records[-1]["idx"] == "549"
    await adapter.close()
