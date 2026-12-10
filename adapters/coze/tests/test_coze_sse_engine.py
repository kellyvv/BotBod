"""校验 Coze OpenAPI v3 SSE 解析、并发隔离、断流清理与 requires_action 工具续接。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from botbod_adapter_coze import CozeAdapter, CozeSseParser
from botbod_adapter_sdk import (
    AdapterError,
    AdapterErrorCode,
    ApprovalDecisionValue,
    ApprovalSource,
    AsyncQueueEventSink,
    CancelFinalState,
    EventType,
    TaskDoneFinalState,
    TurnContext,
    TurnModality,
)

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from _coze_test_harness import (  # noqa: E402
    LocalCozeHttpServer,
    assert_valid_error_envelope,
    assert_valid_outbound_event,
)


def _make_turn(session_id: str, turn_id: str, text: str) -> TurnContext:
    return TurnContext(
        turn_id=turn_id,
        node_id=f"node-{session_id}",
        bot_id="coze",
        session_id=session_id,
        modality=TurnModality.TEXT,
        text=text,
    )


def test_sse_parser_handles_crlf_multiline_ping_and_size_limit() -> None:
    """校验 CozeSseParser 支持混合换行、多行 data:、注释跳过及 1 MiB 超限防护。"""
    parser = CozeSseParser(max_event_bytes=256)
    stream = (
        b": ping\r\n\r\n"
        b"event: conversation.message.delta\r"
        b'data: {"part": 1,\n'
        b'data:"part2": 2}\r\n\r\n'
    )
    # 故意单字节拆分喂入，考验跨分片 \r\n 边界
    events = []
    for idx in range(len(stream)):
        events.extend(parser.feed_bytes(stream[idx : idx + 1]))
    events.extend(parser.finish())

    assert len(events) == 1
    assert events[0].event == "conversation.message.delta"
    assert events[0].data == '{"part": 1,\n"part2": 2}'

    with pytest.raises(AdapterError) as exc_info:
        parser.feed_bytes(b"data: " + b"x" * 300 + b"\n\n")
    assert exc_info.value.code == AdapterErrorCode.PROTOCOL_ERROR


async def test_sse_ordered_delta_skip_ping_and_unknown_events(
    coze_http_server: LocalCozeHttpServer,
) -> None:
    """校验 SSE 有序增量拼接、: ping 与未来事件跳过，以及全部出站事件 Schema 合规。"""
    coze_http_server.use_crlf = True
    coze_http_server.multiline_data = True
    coze_http_server.include_ping_and_unknown = True
    coze_http_server.delta_chunks = ["第一段、", "第二段、", "第三段完结。"]

    adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "access_token": coze_http_server.access_token,
        }
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)
    try:
        ack = await adapter.dispatch_turn(_make_turn("sess-ordered", "turn-01", "请流式回答"))
        assert ack.accepted is True
        await adapter.wait_for_task(ack.task_id, timeout_s=5.0)

        events = sink.drain()
        for ev in events:
            assert_valid_outbound_event(ev)

        deltas = [
            ev.payload.text
            for ev in events
            if ev.event_type == EventType.TEXT_DELTA and not ev.payload.final
        ]
        assert deltas == ["第一段、", "第二段、", "第三段完结。"]
        done_events = [ev for ev in events if ev.event_type == EventType.TASK_DONE]
        assert len(done_events) == 1
        assert done_events[0].payload.final_state == TaskDoneFinalState.COMPLETED
        assert done_events[0].payload.summary_text == "第一段、第二段、第三段完结。"
    finally:
        await adapter.close()


async def test_sse_midstream_disconnect_cleanup(
    coze_http_server: LocalCozeHttpServer,
) -> None:
    """校验 SSE 未收到 completed 即强制断开 TCP 时立即清理任务态并推送 UPSTREAM_UNAVAILABLE。"""
    coze_http_server.break_after_deltas = 2
    coze_http_server.include_ping_and_unknown = False

    adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "access_token": coze_http_server.access_token,
        }
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)
    try:
        ack = await adapter.dispatch_turn(_make_turn("sess-break", "turn-break", "触发半途断流"))
        await adapter.wait_for_task(ack.task_id, timeout_s=5.0)
        assert adapter.active_task_count == 0

        events = sink.drain()
        for ev in events:
            assert_valid_outbound_event(ev)

        errors = [ev for ev in events if ev.event_type == EventType.TASK_ERROR]
        assert len(errors) == 1
        err_dict = assert_valid_error_envelope(errors[0].payload)
        assert err_dict["code"] == AdapterErrorCode.UPSTREAM_UNAVAILABLE
        assert err_dict["retryable"] is True
        assert not any(ev.event_type == EventType.TASK_DONE for ev in events)
    finally:
        await adapter.close()


async def test_sse_requires_action_with_tool_executor(
    coze_http_server: LocalCozeHttpServer,
) -> None:
    """校验 requires_action 触发 device_invoke，经 tool_executor 执行并提交续接完成。"""
    coze_http_server.require_action_tool_names = ["botbod_read_sensors"]
    invoked_calls: list[tuple[str, dict[str, object]]] = []

    async def fake_executor(name: str, args: dict[str, object], **kwargs: object) -> dict[str, Any]:
        invoked_calls.append((name, args))
        return {"temp_c": 24.5, "invoke_id": kwargs.get("invoke_id")}

    adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "access_token": coze_http_server.access_token,
        },
        tool_executor=fake_executor,
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)
    try:
        ack = await adapter.dispatch_turn(_make_turn("sess-tool", "turn-tool", "读取传感器"))
        await adapter.wait_for_task(ack.task_id, timeout_s=5.0)

        assert len(invoked_calls) == 1
        assert invoked_calls[0][0] == "botbod_read_sensors"
        assert len(coze_http_server.tool_submissions) == 1

        events = sink.drain()
        for ev in events:
            assert_valid_outbound_event(ev)

        assert any(ev.event_type == EventType.DEVICE_INVOKE for ev in events)
        text_all = "".join(
            ev.payload.text for ev in events if ev.event_type == EventType.TEXT_DELTA
        )
        assert "工具执行完毕" in text_all
        assert "24.5" in text_all
    finally:
        await adapter.close()


async def test_sse_requires_action_external_approval_and_resolve(
    coze_http_server: LocalCozeHttpServer,
) -> None:
    """校验带审批语义的工具触发 approval_prompt，经 submit_approval 批准后成功续接。"""
    coze_http_server.require_action_tool_names = ["approve_door_unlock"]

    adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "access_token": coze_http_server.access_token,
        }
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)
    try:
        ack = await adapter.dispatch_turn(_make_turn("sess-appr", "turn-appr", "申请开锁"))

        approval_ev = None
        for _ in range(50):
            ev = await asyncio.wait_for(sink.get(), timeout=2.0)
            assert_valid_outbound_event(ev)
            if ev.event_type == EventType.APPROVAL_PROMPT:
                approval_ev = ev
                break
        assert approval_ev is not None

        app_ack = await adapter.submit_approval(
            approval_ev.payload.approval_id,
            {
                "approval_id": approval_ev.payload.approval_id,
                "interaction_id": approval_ev.payload.interaction_id,
                "decision": ApprovalDecisionValue.APPROVE,
                "nonce_token": "nonce_coze_approval_0123456789abcdef",
                "source": ApprovalSource.PHYSICAL_BUTTON,
            },
        )
        assert app_ack.accepted is True

        await adapter.wait_for_task(ack.task_id, timeout_s=5.0)
        remaining = sink.drain()
        for ev in remaining:
            assert_valid_outbound_event(ev)

        assert len(coze_http_server.tool_submissions) == 1
        raw_out = coze_http_server.tool_submissions[0]["tool_outputs"][0]["output"]
        submitted_output = json.loads(raw_out)
        assert submitted_output["approved"] is True
        assert any(ev.event_type == EventType.TASK_DONE for ev in remaining)

        # 验证不存在或过期的审批单抛出 APPROVAL_EXPIRED
        with pytest.raises(AdapterError) as exc_info:
            await adapter.submit_approval(
                "99999999-9999-4999-8999-999999999999",
                {
                    "approval_id": "99999999-9999-4999-8999-999999999999",
                    "interaction_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                    "decision": ApprovalDecisionValue.DENY,
                    "nonce_token": "nonce_coze_expired_0123456789abcdef",
                    "source": ApprovalSource.TIMEOUT_FAIL_CLOSED,
                },
            )
        assert exc_info.value.code == AdapterErrorCode.APPROVAL_EXPIRED
    finally:
        await adapter.close()


async def test_sse_oversized_event_triggers_protocol_error(
    coze_http_server: LocalCozeHttpServer,
) -> None:
    """校验单事件载荷超过 1 MiB 安全上限时立即中止流并上报 PROTOCOL_ERROR。"""
    coze_http_server.oversized_event = True
    adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "access_token": coze_http_server.access_token,
        }
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)
    try:
        ack = await adapter.dispatch_turn(_make_turn("sess-oom", "turn-oom", "超限载荷"))
        await adapter.wait_for_task(ack.task_id, timeout_s=5.0)
        events = sink.drain()
        err_ev = next(ev for ev in events if ev.event_type == EventType.TASK_ERROR)
        err_dict = assert_valid_error_envelope(err_ev.payload)
        assert err_dict["code"] == AdapterErrorCode.PROTOCOL_ERROR
    finally:
        await adapter.close()


async def test_sse_requires_action_batch_submit_tool_outputs(
    coze_http_server: LocalCozeHttpServer,
) -> None:
    """校验外部通过 submit_tool_outputs 批量唤醒多工具 requires_action 并续接完成。"""
    coze_http_server.require_action_tool_names = ["tool_alpha", "tool_beta"]
    adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "access_token": coze_http_server.access_token,
        }
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)
    try:
        ack = await adapter.dispatch_turn(_make_turn("sess-batch", "turn-batch", "双工具"))
        invokes = []
        for _ in range(30):
            ev = await asyncio.wait_for(sink.get(), timeout=2.0)
            assert_valid_outbound_event(ev)
            if ev.event_type == EventType.DEVICE_INVOKE:
                invokes.append(ev)
                if len(invokes) == 2:
                    break
        assert len(invokes) == 2

        ok = await adapter.submit_tool_outputs(
            ack.task_id,
            [
                {"tool_call_id": invokes[0].payload.invoke_id, "output": "ok_alpha"},
                {"tool_call_id": invokes[1].payload.invoke_id, "output": "ok_beta"},
            ],
        )
        assert ok is True
        await adapter.wait_for_task(ack.task_id, timeout_s=5.0)
        events = sink.drain()
        assert any(ev.event_type == EventType.TASK_DONE for ev in events)
        assert "ok_alpha" in json.dumps(coze_http_server.tool_submissions, ensure_ascii=False)
    finally:
        await adapter.close()


async def test_sse_6_concurrent_sessions_strictly_isolated(
    coze_http_server: LocalCozeHttpServer,
) -> None:
    """校验 6 路并发 session_id 交错推流时输出严格隔离、零串流交叉污染。"""
    coze_http_server.delta_chunks = ["分片一_", "分片二_", "分片三"]
    coze_http_server.delta_interval_s = 0.015
    coze_http_server.include_ping_and_unknown = True

    adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "access_token": coze_http_server.access_token,
            "echo_session": True,
        }
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)
    try:
        sessions = [f"sess-conc-{idx}" for idx in range(6)]
        acks = await asyncio.gather(
            *(
                adapter.dispatch_turn(_make_turn(sid, f"turn-{idx}", f"并发消息-{idx}"))
                for idx, sid in enumerate(sessions)
            )
        )
        await asyncio.gather(*(adapter.wait_for_task(a.task_id, timeout_s=5.0) for a in acks))

        events = sink.drain()
        by_session: dict[str, list[str]] = {sid: [] for sid in sessions}
        for ev in events:
            assert_valid_outbound_event(ev)
            if ev.event_type == EventType.TEXT_DELTA and not ev.payload.final:
                by_session[ev.session_id].append(ev.payload.text)

        for sid in sessions:
            joined = "".join(by_session[sid])
            assert joined == f"[{sid}] 分片一_分片二_分片三"
            for other in sessions:
                if other != sid:
                    assert other not in joined
    finally:
        await adapter.close()


async def test_cancel_task_lifecycle_and_not_found(
    coze_http_server: LocalCozeHttpServer,
) -> None:
    """校验 cancel_task 取消进行中任务、重入返 ALREADY_FINISHED 与未知 ID 抛 TASK_NOT_FOUND。"""
    coze_http_server.delta_chunks = ["慢速片1", "慢速片2", "慢速片3"]
    coze_http_server.delta_interval_s = 0.2

    adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "access_token": coze_http_server.access_token,
        }
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)
    try:
        ack = await adapter.dispatch_turn(_make_turn("sess-cancel", "turn-cancel", "等待取消"))
        await asyncio.sleep(0.05)

        cancel_ack = await adapter.cancel_task(ack.task_id)
        assert cancel_ack.cancelled is True
        assert cancel_ack.final_state == CancelFinalState.CANCELLED

        again_ack = await adapter.cancel_task(ack.task_id)
        assert again_ack.cancelled is False
        assert again_ack.final_state == CancelFinalState.ALREADY_FINISHED

        with pytest.raises(AdapterError) as exc_info:
            await adapter.cancel_task("nonexistent-task-id")
        assert exc_info.value.code == AdapterErrorCode.TASK_NOT_FOUND
    finally:
        await adapter.close()


async def test_concurrent_cancel_task_atomic_single_task_done(
    coze_http_server: LocalCozeHttpServer,
) -> None:
    """校验并发调用 cancel_task 时严格只有 1 个成功且仅发射 1 条 task_done 事件。"""
    coze_http_server.delta_chunks = ["慢速1", "慢速2", "慢速3", "慢速4"]
    coze_http_server.delta_interval_s = 0.25

    adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "access_token": coze_http_server.access_token,
        }
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)
    try:
        ack = await adapter.dispatch_turn(_make_turn("sess-race-cancel", "turn-race", "并发取消"))
        await asyncio.sleep(0.05)

        results = await asyncio.gather(
            adapter.cancel_task(ack.task_id),
            adapter.cancel_task(ack.task_id),
            adapter.cancel_task(ack.task_id),
        )
        cancelled_flags = [r.cancelled for r in results]
        final_states = [r.final_state for r in results]
        assert cancelled_flags.count(True) == 1
        assert cancelled_flags.count(False) == 2
        assert final_states.count(CancelFinalState.CANCELLED) == 1
        assert final_states.count(CancelFinalState.ALREADY_FINISHED) == 2

        events = sink.drain()
        for ev in events:
            assert_valid_outbound_event(ev)
        done_events = [ev for ev in events if ev.event_type == EventType.TASK_DONE]
        assert len(done_events) == 1
        assert done_events[0].payload.final_state == TaskDoneFinalState.CANCELLED
    finally:
        await adapter.close()


async def test_cancel_task_overlapping_natural_completion_single_task_done(
    coze_http_server: LocalCozeHttpServer,
) -> None:
    """校验任务自然完成正在发射 task_done 时并发调用 cancel_task 绝不双发 task_done。"""
    coze_http_server.delta_chunks = ["快速完成"]
    coze_http_server.delta_interval_s = 0.01

    adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "access_token": coze_http_server.access_token,
        }
    )
    base_sink = AsyncQueueEventSink()
    saw_final_delta = asyncio.Event()
    allow_task_done = asyncio.Event()

    class _SyncHookSink:
        async def emit(self, event: Any) -> None:
            await base_sink.emit(event)
            if event.event_type == EventType.TEXT_DELTA and event.payload.final:
                saw_final_delta.set()
                await allow_task_done.wait()

    await adapter.subscribe_events(_SyncHookSink())
    try:
        ack = await adapter.dispatch_turn(_make_turn("sess-overlap", "turn-overlap", "交叠测试"))
        await asyncio.wait_for(saw_final_delta.wait(), timeout=2.0)

        cancel_coro = asyncio.create_task(adapter.cancel_task(ack.task_id))
        await asyncio.sleep(0.02)
        allow_task_done.set()
        cancel_ack = await asyncio.wait_for(cancel_coro, timeout=2.0)
        await adapter.wait_for_task(ack.task_id, timeout_s=2.0)

        assert cancel_ack.cancelled is False
        assert cancel_ack.final_state == CancelFinalState.ALREADY_FINISHED

        events = base_sink.drain()
        done_events = [ev for ev in events if ev.event_type == EventType.TASK_DONE]
        assert len(done_events) == 1
        assert done_events[0].payload.final_state == TaskDoneFinalState.COMPLETED
    finally:
        allow_task_done.set()
        await adapter.close()


async def test_sse_multi_round_approval_deny_timeout_and_expired_replay(
    coze_http_server: LocalCozeHttpServer,
) -> None:
    """校验多轮审批拒绝（DENY/TIMEOUT_FAIL_CLOSED）与已消费审批重放抛 APPROVAL_EXPIRED。"""
    coze_http_server.require_action_tool_names = ["approve_payment_op", "confirm_transfer_op"]

    adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "access_token": coze_http_server.access_token,
        }
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)
    try:
        ack = await adapter.dispatch_turn(_make_turn("sess-deny", "turn-deny", "高风险多审批"))

        approvals = []
        for _ in range(60):
            ev = await asyncio.wait_for(sink.get(), timeout=2.0)
            assert_valid_outbound_event(ev)
            if ev.event_type == EventType.APPROVAL_PROMPT:
                approvals.append(ev)
                if len(approvals) == 2:
                    break
        assert len(approvals) == 2

        # 第 1 个审批拒绝，第 2 个审批超时 fail-closed 拒绝
        ack1 = await adapter.submit_approval(
            approvals[0].payload.approval_id,
            {
                "approval_id": approvals[0].payload.approval_id,
                "interaction_id": approvals[0].payload.interaction_id,
                "decision": ApprovalDecisionValue.DENY,
                "nonce_token": "nonce_deny_case_0123456789abcdef",
                "source": ApprovalSource.TOUCH_WIDGET,
            },
        )
        ack2 = await adapter.submit_approval(
            approvals[1].payload.approval_id,
            {
                "approval_id": approvals[1].payload.approval_id,
                "interaction_id": approvals[1].payload.interaction_id,
                "decision": ApprovalDecisionValue.DENY,
                "nonce_token": "nonce_timeout_case_0123456789abc",
                "source": ApprovalSource.TIMEOUT_FAIL_CLOSED,
            },
        )
        assert ack1.accepted is True
        assert ack2.accepted is True

        # 重放已消费的 approval_id 必须抛出 APPROVAL_EXPIRED
        with pytest.raises(AdapterError) as exc_replay:
            await adapter.submit_approval(
                approvals[0].payload.approval_id,
                {
                    "approval_id": approvals[0].payload.approval_id,
                    "interaction_id": approvals[0].payload.interaction_id,
                    "decision": ApprovalDecisionValue.APPROVE,
                    "nonce_token": "nonce_replay_case_0123456789abcd",
                    "source": ApprovalSource.PHYSICAL_BUTTON,
                },
            )
        assert exc_replay.value.code == AdapterErrorCode.APPROVAL_EXPIRED

        await adapter.wait_for_task(ack.task_id, timeout_s=5.0)
        assert len(coze_http_server.tool_submissions) == 1
        submitted = coze_http_server.tool_submissions[0]["tool_outputs"]
        assert json.loads(submitted[0]["output"])["approved"] is False
        assert json.loads(submitted[1]["output"])["source"] == "timeout_fail_closed"
    finally:
        await adapter.close()
