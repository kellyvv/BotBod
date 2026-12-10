"""本地伴侣守护桥完整生命周期、NDJSON 事件流转换、断流快速失败与能力契约测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from _local_companion_test_helpers import (
    FakeCompanionSocketServer,
    make_approval_decision,
    make_image_item,
    make_turn,
)
from botbod_adapter_local_companion import LocalCompanionAdapter
from botbod_adapter_sdk import (
    AdapterError,
    AdapterErrorCode,
    AsyncQueueEventSink,
    CancelFinalState,
    DispatchTaskStatus,
    EventType,
    HealthState,
    TurnModality,
    VoiceCodec,
    VoiceSessionInput,
)
from jsonschema import Draft202012Validator


@pytest.mark.asyncio
async def test_health_check_companion_info_ok_and_degraded(
    fake_companion_server: FakeCompanionSocketServer,
) -> None:
    """验证 companion_info 正常就绪返回 ok，未连接本地伴侣返回 degraded。"""
    adapter = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})

    fake_companion_server.companion_name = "我的桌面伴侣"
    ok_status = await adapter.health_check()
    assert ok_status.healthy is True
    assert ok_status.status == HealthState.OK
    assert "我的桌面伴侣" in ok_status.detail
    assert any(m.get("op") == "companion_info" for m in fake_companion_server.received_messages)

    fake_companion_server.connected_to_companion = False
    degraded_status = await adapter.health_check()
    assert degraded_status.healthy is False
    assert degraded_status.status == HealthState.DEGRADED
    assert "not connected" in degraded_status.detail


@pytest.mark.asyncio
async def test_dispatch_text_and_image_roundtrip(
    fake_companion_server: FakeCompanionSocketServer,
    event_sink: AsyncQueueEventSink,
) -> None:
    """验证单行文本与 Base64 图片通过套接字完整送达，回执符合规范。"""
    adapter = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})

    # 1. 文本消息（无同步 reply 时处于 running 异步态）
    ack_text = await adapter.dispatch_turn(make_turn(session_id="sess-text-1", text="你好伴侣"))
    assert ack_text.accepted is True
    assert ack_text.status == DispatchTaskStatus.RUNNING
    assert ack_text.task_id.startswith("lc-")
    assert fake_companion_server.received_messages[-1] == {
        "message": "你好伴侣",
        "session_id": "sess-text-1",
    }

    # 2. 图文多模态消息（带内联 reply 且无活跃订阅流时主动推流）
    fake_companion_server.next_reply_text = "图片里是一只小鸭子"
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    ack_img = await adapter.dispatch_turn(
        make_turn(
            turn_id="turn-img-1",
            session_id="sess-img-1",
            text="识别图片",
            modality=TurnModality.MIXED,
            media_items=[make_image_item(png_bytes)],
        )
    )
    assert ack_img.accepted is True
    assert ack_img.status == DispatchTaskStatus.COMPLETED

    last_req = fake_companion_server.received_messages[-1]
    assert last_req["session_id"] == "sess-img-1"
    assert last_req["image"]["mime_type"] == "image/png"
    assert last_req["image"]["data_base64"]

    await adapter.subscribe_events(event_sink)
    try:
        drained = event_sink.drain()
        assert any(
            ev.event_type == EventType.TEXT_DELTA and "图片里是一只小鸭子" in ev.payload.text
            for ev in drained
        )
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_subscribe_chat_stream_maps_events_and_matches_schema(
    fake_companion_server: FakeCompanionSocketServer,
    event_sink: AsyncQueueEventSink,
    spec_v1_dir: Path,
) -> None:
    """验证 subscribe_chat 双格式流转换（含回声过滤与控制符清洗）严格通过 events.schema.json。"""
    events_schema = json.loads((spec_v1_dir / "events.schema.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator(events_schema)

    adapter = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})
    await adapter.subscribe_events(event_sink)
    try:
        ack = await adapter.dispatch_turn(
            make_turn(session_id="sess-stream-1", text="开始流式测试")
        )
        assert ack.accepted is True

        # 1. 上游用户回声（必须被过滤，不推送到硬件）
        await fake_companion_server.push_frame(
            {
                "type": "chat_event",
                "event": {
                    "type": "event",
                    "event": "message.user",
                    "session_id": "sess-stream-1",
                    "message_id": "msg-user-echo-1",
                    "payload": {"text": "用户回声内容不应出现"},
                },
            }
        )
        # 2. 智能体状态切换
        await fake_companion_server.push_frame(
            {
                "type": "chat_event",
                "event": {
                    "type": "event",
                    "event": "agent.status",
                    "session_id": "sess-stream-1",
                    "payload": {
                        "activity_code": "thinking",
                        "activity_text": "正在思考\x07\x1b",
                    },
                },
            }
        )
        # 3. 增量文本（带危险控制符清洗）
        await fake_companion_server.push_frame(
            {
                "type": "chat_event",
                "event": {
                    "type": "event",
                    "event": "delta.text_append",
                    "session_id": "sess-stream-1",
                    "payload": {"text": "第一段\x00回复"},
                },
            }
        )
        # 4. 扁平格式仿真桩文本推流
        await fake_companion_server.push_frame(
            {
                "type": "chat_event",
                "session_id": "sess-stream-1",
                "text": "第二段扁平回复",
            }
        )
        # 5. 带标题助手卡片
        await fake_companion_server.push_frame(
            {
                "type": "chat_event",
                "event": {
                    "type": "event",
                    "event": "message.assistant",
                    "session_id": "sess-stream-1",
                    "payload": {"title": "伴侣摘要", "display_text": "汇总正文内容"},
                },
            }
        )
        # 6. 任务完成终态
        await fake_companion_server.push_frame(
            {
                "type": "chat_event",
                "event": {
                    "type": "event",
                    "event": "task.status",
                    "session_id": "sess-stream-1",
                    "payload": {"status": "completed", "summary": "全部完成"},
                },
            }
        )

        collected: list[Any] = []
        for _ in range(5):
            ev = await asyncio.wait_for(event_sink.get(), timeout=2.0)
            validator.validate(ev.to_abi_dict())
            collected.append(ev)

        types = [ev.event_type for ev in collected]
        assert types == [
            EventType.AGENT_STATUS,
            EventType.TEXT_DELTA,
            EventType.TEXT_DELTA,
            EventType.ASSISTANT_CARD,
            EventType.TASK_DONE,
        ]
        # 控制字符已清洗且用户回声未泄出
        all_json = json.dumps([ev.to_abi_dict() for ev in collected], ensure_ascii=False)
        assert "用户回声内容不应出现" not in all_json
        assert "\x07" not in all_json
        assert "\x1b" not in all_json
        assert "\x00" not in all_json
        assert "第一段回复" in all_json
        assert "第二段扁平回复" in all_json
        assert collected[0].task_id == ack.task_id
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_stream_error_and_unexpected_eof_emit_task_error_without_hanging(
    fake_companion_server: FakeCompanionSocketServer,
    event_sink: AsyncQueueEventSink,
    spec_v1_dir: Path,
) -> None:
    """订阅流收到 type='error' 或意外断流时立即发射 task_error 并退出，绝不死等。"""
    events_schema = json.loads((spec_v1_dir / "events.schema.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator(events_schema)

    # 场景 A：已就绪后服务端发送 {"type": "error"} 并断开
    adapter_a = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})
    await adapter_a.subscribe_events(event_sink)
    try:
        await fake_companion_server.push_error_and_close("local_companion_crashed")
        await adapter_a.wait_subscription_stopped(timeout=1.5)
        err_ev = await asyncio.wait_for(event_sink.get(), timeout=1.0)
        assert err_ev.event_type == EventType.TASK_ERROR
        validator.validate(err_ev.to_abi_dict())
        assert err_ev.payload.code == AdapterErrorCode.BRIDGE_DISCONNECTED
        assert "local_companion_crashed" in err_ev.payload.message
    finally:
        await adapter_a.close()

    # 场景 B：订阅首帧即返回 {"type": "error"}
    fake_companion_server.subscribe_error_on_connect = "daemon_subscribe_denied"
    sink_b = AsyncQueueEventSink()
    adapter_b = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})
    with pytest.raises(AdapterError) as exc_b:
        await asyncio.wait_for(adapter_b.subscribe_events(sink_b), timeout=1.5)
    assert exc_b.value.code == AdapterErrorCode.BRIDGE_DISCONNECTED
    err_b = await asyncio.wait_for(sink_b.get(), timeout=1.0)
    assert err_b.event_type == EventType.TASK_ERROR
    validator.validate(err_b.to_abi_dict())
    await adapter_b.close()

    # 场景 C：已就绪后无通知意外 EOF 断开
    fake_companion_server.subscribe_error_on_connect = None
    sink_c = AsyncQueueEventSink()
    adapter_c = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})
    await adapter_c.subscribe_events(sink_c)
    try:
        await fake_companion_server.disconnect_all()
        await adapter_c.wait_subscription_stopped(timeout=1.5)
        err_c = await asyncio.wait_for(sink_c.get(), timeout=1.0)
        assert err_c.event_type == EventType.TASK_ERROR
        assert err_c.payload.code == AdapterErrorCode.BRIDGE_DISCONNECTED
    finally:
        await adapter_c.close()


@pytest.mark.asyncio
async def test_cancel_task_and_submit_approval_never_leak_nonce(
    fake_companion_server: FakeCompanionSocketServer,
) -> None:
    """验证 cancel_task 状态转换与 submit_approval 不向套接字泄露 nonce_token 原文。"""
    adapter = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})

    with pytest.raises(AdapterError) as exc_missing:
        await adapter.cancel_task("unknown-task")
    assert exc_missing.value.code == AdapterErrorCode.TASK_NOT_FOUND

    ack = await adapter.dispatch_turn(make_turn(session_id="sess-apr-1", text="需要审批的动作"))
    secret_nonce = "super-secret-nonce-token-value-1234567890"
    decision = make_approval_decision(nonce_token=secret_nonce)
    adapter.register_approval_session(decision.approval_id, "sess-apr-1")

    apr_ack = await adapter.submit_approval(decision.approval_id, decision)
    assert apr_ack.accepted is True
    assert apr_ack.approval_id == decision.approval_id

    # 确保绝未把 nonce_token 原文写入本机套接字
    dumped_msgs = json.dumps(fake_companion_server.received_messages, ensure_ascii=False)
    assert secret_nonce not in dumped_msgs
    assert decision.approval_id in dumped_msgs

    cancel_ack = await adapter.cancel_task(ack.task_id)
    assert cancel_ack.cancelled is True
    assert cancel_ack.final_state == CancelFinalState.CANCELLED

    repeat_ack = await adapter.cancel_task(ack.task_id)
    assert repeat_ack.cancelled is False
    assert repeat_ack.final_state == CancelFinalState.ALREADY_FINISHED


@pytest.mark.asyncio
async def test_open_voice_stream_raises_unsupported_capability(
    fake_companion_server: FakeCompanionSocketServer,
) -> None:
    """realtime_voice=false 下调用 open_voice_stream 严格抛出 UNSUPPORTED_CAPABILITY。"""
    adapter = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})
    session = VoiceSessionInput(
        session_id="sess-voice-1",
        node_id="node-01",
        sample_rate=24000,
        channels=1,
        frame_samples=960,
        codec=VoiceCodec.PCM16LE,
    )
    with pytest.raises(AdapterError) as exc_info:
        await adapter.open_voice_stream(session)
    assert exc_info.value.code == AdapterErrorCode.UNSUPPORTED_CAPABILITY
    assert exc_info.value.retryable is False


@pytest.mark.asyncio
async def test_cancel_suppresses_follow_up_events_and_approval_expires(
    fake_companion_server: FakeCompanionSocketServer,
    event_sink: AsyncQueueEventSink,
) -> None:
    """取消任务后抑制同 message_id 后续推流；无关联审批上下文抛出 APPROVAL_EXPIRED。"""
    fake_companion_server.next_message_id = "msg-cancel-99"
    adapter = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})

    # 无任何活跃会话或审批记录时，提交审批必须按失败闭锁语义拒收
    decision = make_approval_decision()
    with pytest.raises(AdapterError) as exc_expired:
        await adapter.submit_approval(decision.approval_id, decision)
    assert exc_expired.value.code == AdapterErrorCode.APPROVAL_EXPIRED

    await adapter.subscribe_events(event_sink)
    try:
        ack = await adapter.dispatch_turn(make_turn(session_id="sess-cancel-1", text="待取消任务"))
        await adapter.cancel_task(ack.task_id)

        # 服务端随后仍推来该被取消消息的增量，适配器应静默抑制
        await fake_companion_server.push_frame(
            {
                "type": "chat_event",
                "event": {
                    "type": "event",
                    "event": "delta.text_append",
                    "session_id": "sess-cancel-1",
                    "payload": {
                        "reply_to_message_id": "msg-cancel-99",
                        "text": "已取消任务不应送达",
                    },
                },
            }
        )
        # 另一正常消息仍可顺利送达
        await fake_companion_server.push_frame(
            {
                "type": "chat_event",
                "session_id": "sess-cancel-1",
                "text": "正常消息可以送达",
            }
        )
        ev = await asyncio.wait_for(event_sink.get(), timeout=1.5)
        assert ev.event_type == EventType.TEXT_DELTA
        assert ev.payload.text == "正常消息可以送达"
        assert event_sink.qsize() == 0
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_reply_wait_mode_and_server_not_connected_mapping(
    fake_companion_server: FakeCompanionSocketServer,
) -> None:
    """验证可选 reply_wait_s 携带 wait 参数及服务端 not connected 错误映射。"""
    adapter = LocalCompanionAdapter(
        {"socket_path": str(fake_companion_server.socket_path), "reply_wait_s": 5.0},
        env={},
    )
    ack = await adapter.dispatch_turn(make_turn(session_id="sess-wait-1", text="同步等待模式"))
    assert ack.accepted is True
    assert fake_companion_server.received_messages[-1]["wait"] == 5.0

    fake_companion_server.next_send_error = "not connected to local companion"
    with pytest.raises(AdapterError) as exc_info:
        await adapter.dispatch_turn(make_turn(session_id="sess-wait-1", text="未连线触发"))
    assert exc_info.value.code == AdapterErrorCode.BRIDGE_DISCONNECTED
    assert exc_info.value.retryable is True


@pytest.mark.asyncio
async def test_dispatch_turn_pre_registers_task_eliminating_push_race(
    fake_companion_server: FakeCompanionSocketServer,
    event_sink: AsyncQueueEventSink,
) -> None:
    """消除 dispatch_turn 竞态：服务端即时推流时 text_delta 携带非空匹配的 task_id 与 node_id。"""
    fake_companion_server.auto_push_chat_event_on_message = True
    adapter = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})

    # 未启动订阅时 wait_subscription_stopped 立即返回，且 last_companion_name 暴露结构化名称
    await asyncio.wait_for(adapter.wait_subscription_stopped(timeout=0.1), timeout=0.1)
    await adapter.health_check()
    assert adapter.last_companion_name == "我的本地伴侣"

    await adapter.subscribe_events(event_sink)
    try:
        ack = await adapter.dispatch_turn(
            make_turn(node_id="node-race-01", session_id="sess-race-1", text="竞态验证")
        )
        assert ack.status == DispatchTaskStatus.RUNNING
        ev = await asyncio.wait_for(event_sink.get(), timeout=1.5)
        assert ev.event_type == EventType.TEXT_DELTA
        assert ev.task_id == ack.task_id
        assert ev.node_id == "node-race-01"
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_dispatch_turn_rollback_on_send_failure(
    fake_companion_server: FakeCompanionSocketServer,
) -> None:
    """send_message 失败时必须回滚预注册任务记录，不留存僵尸活跃任务。"""
    fake_companion_server.next_send_error = "not connected to local companion"
    adapter = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})
    with pytest.raises(AdapterError):
        await adapter.dispatch_turn(make_turn(session_id="sess-rollback-1"))
    assert adapter._active_tasks == {}


@pytest.mark.asyncio
async def test_nested_transcript_dict_task_id_echo_and_inbound_session_id(
    fake_companion_server: FakeCompanionSocketServer,
    event_sink: AsyncQueueEventSink,
) -> None:
    """验证 transcript 字典、task.status 本地 task_id、内层回声与入站 session_id 校验。"""
    adapter = LocalCompanionAdapter(
        {
            "socket_path": str(fake_companion_server.socket_path),
            "subscribe_session_id": "sess-default",
        },
        env={},
    )
    await adapter.subscribe_events(event_sink)
    try:
        ack = await adapter.dispatch_turn(
            make_turn(node_id="node-map-01", session_id="sess-map-1", text="嵌套结构映射")
        )

        # 1. message.user 将标识置于内层 payload.message_id / payload.id，随后同标识事件必须过滤
        await fake_companion_server.push_frame(
            {
                "type": "chat_event",
                "event": {
                    "type": "event",
                    "event": "message.user",
                    "session_id": "sess-map-1",
                    "payload": {"message_id": "inner-echo-1", "id": "inner-id-1"},
                },
            }
        )
        await fake_companion_server.push_frame(
            {
                "type": "chat_event",
                "event": {
                    "type": "event",
                    "event": "delta.text_append",
                    "session_id": "sess-map-1",
                    "payload": {"id": "inner-id-1", "text": "内层回声不应送达"},
                },
            }
        )

        # 2. 入站非法 session_id（路径穿越）必须被安全拦截不推向硬件
        await fake_companion_server.push_frame(
            {
                "type": "chat_event",
                "session_id": "../etc/passwd",
                "text": "非法会话帧不应送达",
            }
        )

        # 3. 纯空白入站 session_id 应回退至 default_session_id
        await fake_companion_server.push_frame(
            {
                "type": "chat_event",
                "session_id": "   ",
                "text": "空白会话回退默认",
            }
        )

        # 4. message.assistant 携带结构化 transcript 字典（严禁对字典调用 str()）
        await fake_companion_server.push_frame(
            {
                "type": "chat_event",
                "event": {
                    "type": "event",
                    "event": "message.assistant",
                    "session_id": "sess-map-1",
                    "message_id": "msg-ast-1",
                    "payload": {
                        "transcript": {
                            "messages": [
                                {"role": "user", "content": [{"type": "text", "text": "用户提问"}]},
                                {
                                    "role": "assistant",
                                    "id": "msg-ast-1",
                                    "content": [
                                        {"type": "text", "text": "第一段结构化文本"},
                                        {"type": "text", "text": "第二段结构化文本"},
                                    ],
                                },
                            ]
                        }
                    },
                },
            }
        )

        # 5. task.status 携带守护进程自有 task_id 时仍优先保持本地 DispatchAck.task_id
        await fake_companion_server.push_frame(
            {
                "type": "chat_event",
                "event": {
                    "type": "event",
                    "event": "task.status",
                    "session_id": "sess-map-1",
                    "payload": {"status": "completed", "task_id": "daemon-task-999"},
                },
            }
        )

        ev1 = await asyncio.wait_for(event_sink.get(), timeout=1.5)
        ev2 = await asyncio.wait_for(event_sink.get(), timeout=1.5)
        ev3 = await asyncio.wait_for(event_sink.get(), timeout=1.5)
        assert event_sink.qsize() == 0

        assert ev1.event_type == EventType.TEXT_DELTA
        assert ev1.session_id == "sess-default"
        assert ev1.payload.text == "空白会话回退默认"

        assert ev2.event_type == EventType.TEXT_DELTA
        assert ev2.payload.text == "第一段结构化文本\n第二段结构化文本"
        assert "messages" not in ev2.payload.text
        assert ev2.task_id == ack.task_id

        assert ev3.event_type == EventType.TASK_DONE
        assert ev3.task_id == ack.task_id
        assert ev3.node_id == "node-map-01"
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_cancel_task_without_message_id_suppresses_late_events(
    fake_companion_server: FakeCompanionSocketServer,
    event_sink: AsyncQueueEventSink,
) -> None:
    """守护进程应答不含 message_id 时，cancel_task 仍拦截迟到事件且新派活可恢复正常推流。"""
    fake_companion_server.auto_push_chat_event_on_message = True
    fake_companion_server.next_reply_text = "即时第一帧"
    adapter = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})
    await adapter.subscribe_events(event_sink)
    try:
        ack1 = await adapter.dispatch_turn(make_turn(session_id="sess-nomid-1", text="首轮无ID"))
        first_ev = await asyncio.wait_for(event_sink.get(), timeout=1.5)
        assert first_ev.task_id == ack1.task_id

        cancel_ack = await adapter.cancel_task(ack1.task_id)
        assert cancel_ack.cancelled is True

        # 迟到无 message_id 帧必须被精准抑制
        await fake_companion_server.push_frame(
            {
                "type": "chat_event",
                "session_id": "sess-nomid-1",
                "text": "已取消无ID任务的迟到帧",
            }
        )
        await asyncio.sleep(0.05)
        assert event_sink.qsize() == 0

        # 同会话重新派活后，新任务事件不受历史取消影响
        fake_companion_server.next_reply_text = "新任务正常回复"
        ack2 = await adapter.dispatch_turn(
            make_turn(session_id="sess-nomid-1", text="第二轮新任务")
        )
        second_ev = await asyncio.wait_for(event_sink.get(), timeout=1.5)
        assert second_ev.task_id == ack2.task_id
        assert second_ev.payload.text == "新任务正常回复"
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_concurrent_approval_isolation_and_prevalidation(
    fake_companion_server: FakeCompanionSocketServer,
) -> None:
    """并发会话下未登记/过期/不合法/不一致审批严格拒绝，绝不跨会话兜底或写套接字后崩溃。"""
    adapter = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})
    await adapter.dispatch_turn(make_turn(session_id="sess-A", text="会话A"))
    await adapter.dispatch_turn(make_turn(session_id="sess-B", text="会话B"))
    msg_count_before = len(fake_companion_server.received_messages)

    # 1. 未注册 approval_id（即使存在多个活跃会话）必须失败闭锁抛出 APPROVAL_EXPIRED
    unregistered = make_approval_decision(
        approval_id="33333333-3333-4333-8333-333333333333",
        nonce_token="nonce-unreg-" + ("x" * 24),
    )
    with pytest.raises(AdapterError) as exc_unreg:
        await adapter.submit_approval(unregistered.approval_id, unregistered)
    assert exc_unreg.value.code == AdapterErrorCode.APPROVAL_EXPIRED

    # 2. 非 UUID4 的 approval_id（如直接传 session_id）必须在写套接字前抛 INVALID_TURN_CONTEXT
    with pytest.raises(AdapterError) as exc_bad_fmt:
        await adapter.submit_approval("sess-B", unregistered)
    assert exc_bad_fmt.value.code == AdapterErrorCode.INVALID_TURN_CONTEXT

    # 3. approval_id 与 decision.approval_id 不一致时必须在写套接字前抛 INVALID_TURN_CONTEXT
    valid_id_a = "44444444-4444-4444-8444-444444444444"
    valid_id_b = "55555555-5555-4555-8555-555555555555"
    adapter.register_approval_session(valid_id_a, "sess-A")
    mismatch_decision = make_approval_decision(
        approval_id=valid_id_b,
        nonce_token="nonce-mismatch-" + ("y" * 24),
    )
    with pytest.raises(AdapterError) as exc_mismatch:
        await adapter.submit_approval(valid_id_a, mismatch_decision)
    assert exc_mismatch.value.code == AdapterErrorCode.INVALID_TURN_CONTEXT
    assert len(fake_companion_server.received_messages) == msg_count_before

    # 4. 正确提交一次后，再次复用同一 approval_id 或同 nonce_token 均按防重放拒绝
    valid_decision = make_approval_decision(
        approval_id=valid_id_a,
        nonce_token="nonce-valid-" + ("z" * 24),
    )
    ok_ack = await adapter.submit_approval(valid_id_a, valid_decision)
    assert ok_ack.accepted is True
    assert fake_companion_server.received_messages[-1]["session_id"] == "sess-A"

    with pytest.raises(AdapterError) as exc_replay:
        await adapter.submit_approval(valid_id_a, valid_decision)
    assert exc_replay.value.code == AdapterErrorCode.APPROVAL_EXPIRED


@pytest.mark.asyncio
async def test_wait_mode_partial_reply_keeps_task_running(
    fake_companion_server: FakeCompanionSocketServer,
    event_sink: AsyncQueueEventSink,
) -> None:
    """wait 模式返回 partial=True 时不得贸然标为 COMPLETED，应保持进行中态。"""
    raw_partial = (
        json.dumps(
            {
                "ok": True,
                "session_id": "sess-partial-1",
                "reply": "初步思考内容",
                "partial": True,
                "detail": "仍在等待最终回复",
            },
            ensure_ascii=False,
        )
        + "\n"
    ).encode("utf-8")
    fake_companion_server.custom_next_raw_reply = raw_partial
    adapter = LocalCompanionAdapter(
        {"socket_path": str(fake_companion_server.socket_path), "reply_wait_s": 2.0},
        env={},
    )
    ack = await adapter.dispatch_turn(make_turn(session_id="sess-partial-1", text="部分回复测试"))
    assert ack.status == DispatchTaskStatus.RUNNING

    await adapter.subscribe_events(event_sink)
    try:
        drained = event_sink.drain()
        assert any(
            ev.event_type == EventType.TEXT_DELTA and ev.payload.final is False
            for ev in drained
        )
        assert not any(ev.event_type == EventType.TASK_DONE for ev in drained)
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_dispatch_turn_rechecks_cancelled_after_send_resumes(
    fake_companion_server: FakeCompanionSocketServer,
    event_sink: AsyncQueueEventSink,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """dispatch_turn 在 send_message 挂起期间被取消后，恢复时严禁发射完成事件。"""
    req_arrived = asyncio.Event()
    allow_reply = asyncio.Event()
    orig_send_line = fake_companion_server._send_line

    async def _delayed_send_line(writer: asyncio.StreamWriter, payload: dict[str, Any]) -> None:
        if "response" in payload:
            req_arrived.set()
            await allow_reply.wait()
        await orig_send_line(writer, payload)

    monkeypatch.setattr(fake_companion_server, "_send_line", _delayed_send_line)
    fake_companion_server.next_message_id = "msg-inflight-cancel-01"
    fake_companion_server.next_reply_text = "不应发射的迟到同步回复"

    adapter = LocalCompanionAdapter(
        {"socket_path": str(fake_companion_server.socket_path), "reply_wait_s": 5.0},
        env={},
    )
    dispatch_task = asyncio.create_task(
        adapter.dispatch_turn(make_turn(session_id="sess-inflight-1", text="挂起期间取消"))
    )
    await asyncio.wait_for(req_arrived.wait(), timeout=1.5)

    active_ids = list(adapter._active_tasks.keys())
    assert len(active_ids) == 1
    task_id = active_ids[0]

    cancel_ack = await adapter.cancel_task(task_id)
    assert cancel_ack.cancelled is True
    assert cancel_ack.final_state == CancelFinalState.CANCELLED

    allow_reply.set()
    ack = await asyncio.wait_for(dispatch_task, timeout=1.5)
    assert ack.task_id == task_id
    assert ack.accepted is False
    assert ack.status == DispatchTaskStatus.QUEUED
    assert adapter._pending_events == []
    assert task_id not in adapter._active_tasks
    assert task_id in adapter._finished_tasks
    assert adapter._cancelled_filter.is_echo("msg-inflight-cancel-01") is True

    # 订阅后服务端继续按同 message_id 推流，也必须被完全拦截
    await adapter.subscribe_events(event_sink)
    try:
        await fake_companion_server.push_frame(
            {
                "type": "chat_event",
                "event": {
                    "type": "event",
                    "event": "delta.text_append",
                    "session_id": "sess-inflight-1",
                    "payload": {
                        "reply_to_message_id": "msg-inflight-cancel-01",
                        "text": "已取消任务的迟到推流",
                    },
                },
            }
        )
        await asyncio.sleep(0.05)
        assert event_sink.qsize() == 0
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_same_session_cancelled_placeholder_yields_to_active_task(
    fake_companion_server: FakeCompanionSocketServer,
    event_sink: AsyncQueueEventSink,
) -> None:
    """同会话后发任务取消后，不得遮蔽同会话先发仍未取消的活跃任务推流。"""
    adapter = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})
    await adapter.subscribe_events(event_sink)
    try:
        # 派发两轮无 message_id 任务到同一会话
        fake_companion_server.custom_next_raw_reply = b'{"ok":true}\n'
        ack1 = await adapter.dispatch_turn(
            make_turn(node_id="node-a1", session_id="sess-shared-1", text="活跃任务一")
        )
        fake_companion_server.custom_next_raw_reply = b'{"ok":true}\n'
        ack2 = await adapter.dispatch_turn(
            make_turn(node_id="node-a2", session_id="sess-shared-1", text="待取消任务二")
        )

        # 仅取消后发的 ack2，ack1 依然活跃
        cancel2 = await adapter.cancel_task(ack2.task_id)
        assert cancel2.cancelled is True

        await fake_companion_server.push_frame(
            {
                "type": "chat_event",
                "session_id": "sess-shared-1",
                "text": "任务一的正常答复",
            }
        )
        ev = await asyncio.wait_for(event_sink.get(), timeout=1.5)
        assert ev.event_type == EventType.TEXT_DELTA
        assert ev.payload.text == "任务一的正常答复"
        assert ev.task_id == ack1.task_id
        assert ev.node_id == "node-a1"

        # 当同会话活跃任务 ack1 也取消后，末尾占位应恢复拦截无标识迟到帧
        cancel1 = await adapter.cancel_task(ack1.task_id)
        assert cancel1.cancelled is True
        await fake_companion_server.push_frame(
            {
                "type": "chat_event",
                "session_id": "sess-shared-1",
                "text": "全部取消后的迟到帧",
            }
        )
        await asyncio.sleep(0.05)
        assert event_sink.qsize() == 0
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_subscribe_events_cancelled_during_connect_resets_done_event(
    fake_companion_server: FakeCompanionSocketServer,
    event_sink: AsyncQueueEventSink,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """subscribe_events 在建连等待首帧期间被取消时，必须复位完成事件确保等待不超时。"""
    connect_entered = asyncio.Event()
    release_ready = asyncio.Event()
    orig_send_line = fake_companion_server._send_line

    async def _blocking_ready_send(writer: asyncio.StreamWriter, payload: dict[str, Any]) -> None:
        if payload.get("type") == "ready":
            connect_entered.set()
            await release_ready.wait()
        await orig_send_line(writer, payload)

    monkeypatch.setattr(fake_companion_server, "_send_line", _blocking_ready_send)
    adapter = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})

    sub_task = asyncio.create_task(adapter.subscribe_events(event_sink))
    await asyncio.wait_for(connect_entered.wait(), timeout=1.5)

    sub_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sub_task

    try:
        # _sub_done_event 已被复位，wait_subscription_stopped 必须立即返回
        await asyncio.wait_for(adapter.wait_subscription_stopped(timeout=0.1), timeout=0.2)
    finally:
        release_ready.set()
        await adapter.close()


@pytest.mark.asyncio
async def test_health_check_truncates_overlong_companion_name_within_512(
    fake_companion_server: FakeCompanionSocketServer,
) -> None:
    """伴侣名称或错误明细超过 512 字符时安全截断，不触发校验异常误报不可用。"""
    adapter = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})

    fake_companion_server.companion_name = "C" * 520
    ok_status = await adapter.health_check()
    assert ok_status.healthy is True
    assert ok_status.status == HealthState.OK
    assert len(ok_status.detail) <= 512
    assert "..." in ok_status.detail

    # 离线错误同样超长时，仍应正确保持 DEGRADED 而非误报 UNAVAILABLE
    fake_companion_server.custom_next_raw_reply = (
        json.dumps({"ok": False, "error": "E" * 520}).encode("utf-8") + b"\n"
    )
    degraded_status = await adapter.health_check()
    assert degraded_status.healthy is False
    assert degraded_status.status == HealthState.DEGRADED
    assert len(degraded_status.detail) <= 512
    assert "..." in degraded_status.detail


@pytest.mark.asyncio
async def test_dispatch_turn_after_stream_error_or_eof_never_falls_back_to_inline_reply(
    fake_companion_server: FakeCompanionSocketServer,
    event_sink: AsyncQueueEventSink,
) -> None:
    """订阅流因 error 或意外 EOF 断流退出后，后续 dispatch_turn 严禁回退同步 reply 伪造成功。"""
    # 1. 上游发送 type='error' 导致订阅流断流退出后，即便后续 RPC 返回同步 reply 也必须报错
    adapter = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})
    await adapter.subscribe_events(event_sink)
    try:
        await fake_companion_server.push_error_and_close("local_companion_crashed")
        await adapter.wait_subscription_stopped(timeout=1.5)
        initial_err = await asyncio.wait_for(event_sink.get(), timeout=1.0)
        assert initial_err.event_type == EventType.TASK_ERROR
        assert initial_err.payload.code == AdapterErrorCode.BRIDGE_DISCONNECTED

        fake_companion_server.next_reply_text = "不应伪造成功的同步回复"
        with pytest.raises(AdapterError) as exc_info:
            await adapter.dispatch_turn(
                make_turn(node_id="node-fault-01", session_id="sess-fault-1", text="断流后派发")
            )
        assert exc_info.value.code == AdapterErrorCode.BRIDGE_DISCONNECTED
        assert exc_info.value.retryable is True
        assert adapter._active_tasks == {}

        turn_err = await asyncio.wait_for(event_sink.get(), timeout=1.0)
        assert turn_err.event_type == EventType.TASK_ERROR
        assert turn_err.payload.code == AdapterErrorCode.BRIDGE_DISCONNECTED
        assert turn_err.node_id == "node-fault-01"
        assert turn_err.task_id
        assert event_sink.qsize() == 0
    finally:
        await adapter.close()

    # 2. 订阅流遭遇无通知意外 EOF 断开后，无 reply 的普通派发亦必须立即触发 BRIDGE_DISCONNECTED
    fake_companion_server.next_reply_text = None
    sink_eof = AsyncQueueEventSink()
    adapter_eof = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})
    await adapter_eof.subscribe_events(sink_eof)
    try:
        await fake_companion_server.disconnect_all()
        await adapter_eof.wait_subscription_stopped(timeout=1.5)
        _ = await asyncio.wait_for(sink_eof.get(), timeout=1.0)

        with pytest.raises(AdapterError) as exc_eof:
            await adapter_eof.dispatch_turn(
                make_turn(node_id="node-eof-01", session_id="sess-eof-1", text="EOF断流后派发")
            )
        assert exc_eof.value.code == AdapterErrorCode.BRIDGE_DISCONNECTED
        assert adapter_eof._active_tasks == {}

        eof_err = await asyncio.wait_for(sink_eof.get(), timeout=1.0)
        assert eof_err.event_type == EventType.TASK_ERROR
        assert eof_err.payload.code == AdapterErrorCode.BRIDGE_DISCONNECTED
        assert eof_err.node_id == "node-eof-01"
        assert eof_err.task_id
        assert sink_eof.qsize() == 0
    finally:
        await adapter_eof.close()


@pytest.mark.asyncio
async def test_dispatch_turn_aborts_when_subscription_fails_during_inflight_send(
    fake_companion_server: FakeCompanionSocketServer,
    event_sink: AsyncQueueEventSink,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """派发期间后台订阅流若突发 error 断流，即使单行 RPC 返回 reply 亦触发单次 task_error。"""
    req_intercepted = asyncio.Event()
    allow_rpc_reply = asyncio.Event()
    orig_send_line = fake_companion_server._send_line

    async def _blocking_rpc_reply(writer: asyncio.StreamWriter, payload: dict[str, Any]) -> None:
        if "response" in payload and "reply" in payload:
            req_intercepted.set()
            await allow_rpc_reply.wait()
        await orig_send_line(writer, payload)

    monkeypatch.setattr(fake_companion_server, "_send_line", _blocking_rpc_reply)
    fake_companion_server.next_reply_text = "并发断流后返回的伪造回复"

    adapter = LocalCompanionAdapter(
        {"socket_path": str(fake_companion_server.socket_path), "reply_wait_s": 5.0},
        env={},
    )
    await adapter.subscribe_events(event_sink)
    try:
        dispatch_task = asyncio.create_task(
            adapter.dispatch_turn(
                make_turn(
                    node_id="node-inflight-err",
                    session_id="sess-inflight-err",
                    text="并发断流",
                )
            )
        )
        await asyncio.wait_for(req_intercepted.wait(), timeout=1.5)

        # 在单行 RPC 尚未回写前，令伴侣订阅流报错并断连退出
        await fake_companion_server.push_error_and_close("inflight_companion_crash")
        await adapter.wait_subscription_stopped(timeout=1.5)

        allow_rpc_reply.set()
        with pytest.raises(AdapterError) as exc_info:
            await asyncio.wait_for(dispatch_task, timeout=1.5)
        assert exc_info.value.code == AdapterErrorCode.BRIDGE_DISCONNECTED
        assert adapter._active_tasks == {}

        # 确认事件槽精准收到一条关联 node_id 与 task_id 的 task_error，且绝无 text_delta / task_done
        drained: list[Any] = []
        while event_sink.qsize() > 0:
            drained.append(await event_sink.get())
        assert len(drained) == 1
        assert drained[0].event_type == EventType.TASK_ERROR
        assert drained[0].payload.code == AdapterErrorCode.BRIDGE_DISCONNECTED
        assert drained[0].node_id == "node-inflight-err"
        assert drained[0].task_id
    finally:
        allow_rpc_reply.set()
        await adapter.close()


@pytest.mark.asyncio
async def test_subscription_reconnect_and_close_reset_fault_state_with_multi_task_errors(
    fake_companion_server: FakeCompanionSocketServer,
    event_sink: AsyncQueueEventSink,
) -> None:
    """多活跃任务断流逐个投递 task_error；重新订阅或正常关闭重启后故障标记正确清除。"""
    adapter = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})
    await adapter.subscribe_events(event_sink)
    try:
        ack1 = await adapter.dispatch_turn(
            make_turn(node_id="node-m1", session_id="sess-m1", text="任务一")
        )
        ack2 = await adapter.dispatch_turn(
            make_turn(node_id="node-m2", session_id="sess-m2", text="任务二")
        )

        # 1. 触发订阅断流：两个不同节点的活跃任务都必须收到对应 task_id/node_id 的 task_error
        await fake_companion_server.push_error_and_close("multi_task_crash")
        await adapter.wait_subscription_stopped(timeout=1.5)

        err_a = await asyncio.wait_for(event_sink.get(), timeout=1.0)
        err_b = await asyncio.wait_for(event_sink.get(), timeout=1.0)
        assert {err_a.task_id, err_b.task_id} == {ack1.task_id, ack2.task_id}
        assert {err_a.node_id, err_b.node_id} == {"node-m1", "node-m2"}
        assert err_a.event_type == EventType.TASK_ERROR
        assert err_b.event_type == EventType.TASK_ERROR

        # 2. 重新调用 subscribe_events 重连恢复后，故障状态必须清除，派活与推流恢复正常
        await adapter.subscribe_events(event_sink)
        ack3 = await adapter.dispatch_turn(
            make_turn(node_id="node-m3", session_id="sess-m3", text="重连后任务三")
        )
        assert ack3.status == DispatchTaskStatus.RUNNING
        await fake_companion_server.push_frame(
            {
                "type": "chat_event",
                "session_id": "sess-m3",
                "text": "重连恢复后的正常回复",
                "final": True,
            }
        )
        ev_text = await asyncio.wait_for(event_sink.get(), timeout=1.5)
        ev_done = await asyncio.wait_for(event_sink.get(), timeout=1.5)
        assert ev_text.event_type == EventType.TEXT_DELTA
        assert ev_text.payload.text == "重连恢复后的正常回复"
        assert ev_done.event_type == EventType.TASK_DONE
        assert ev_done.task_id == ack3.task_id
    finally:
        await adapter.close()

    # 3. 正常 close() 停止订阅绝不置位故障状态，且可正常以单行同步模式复用
    assert adapter._sub_faulted is False
    fake_companion_server.next_reply_text = "关闭重启后同步模式正常"
    ack_after_close = await adapter.dispatch_turn(
        make_turn(node_id="node-m4", session_id="sess-m4", text="关闭后复测")
    )
    assert ack_after_close.status == DispatchTaskStatus.COMPLETED
