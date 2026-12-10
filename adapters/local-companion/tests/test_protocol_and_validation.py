"""本地伴侣守护桥前瞻拦截、故障隔离（缺失/EACCES）、心跳保活与边界容错测试。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os

import pytest
from _local_companion_test_helpers import FakeCompanionSocketServer, make_image_item, make_turn
from botbod_adapter_local_companion import LocalCompanionAdapter
from botbod_adapter_sdk import (
    AdapterError,
    AdapterErrorCode,
    AsyncQueueEventSink,
    EventType,
    HealthState,
    MediaItem,
    MediaKind,
    TurnContext,
    TurnModality,
)


@pytest.mark.asyncio
async def test_session_id_path_traversal_blocked_before_socket(
    fake_companion_server: FakeCompanionSocketServer,
) -> None:
    """非法 session_id（含 ../etc、斜杠、空格、超长）必须在写入套接字前本地拦截。"""
    adapter = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})
    bad_sessions = [
        "../etc",
        "../../etc/passwd",
        "sess/01",
        "sess 01",
        "sess.01",
        "a" * 65,
    ]
    for bad_sid in bad_sessions:
        with pytest.raises(AdapterError) as exc_info:
            await adapter.dispatch_turn(make_turn(session_id=bad_sid))
        assert exc_info.value.code == AdapterErrorCode.INVALID_TURN_CONTEXT

    assert fake_companion_server.received_messages == []


@pytest.mark.asyncio
async def test_blank_message_blocked_before_socket(
    fake_companion_server: FakeCompanionSocketServer,
) -> None:
    """空文本或纯空白消息必须在写入套接字前本地阻断。"""
    adapter = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})
    for bad_text in (None, "", "   \t\n  "):
        with pytest.raises(AdapterError) as exc_info:
            await adapter.dispatch_turn(make_turn(text=bad_text))
        assert exc_info.value.code == AdapterErrorCode.INVALID_TURN_CONTEXT

    assert fake_companion_server.received_messages == []


@pytest.mark.asyncio
async def test_oversized_single_line_and_image_limits_blocked(
    fake_companion_server: FakeCompanionSocketServer,
) -> None:
    """验证 4 MiB（及自定义 max_line_bytes）单行上限与 2 MiB 图片上限在本地提前拒收。"""
    # 1. 自定义 64 KiB 单行上限拦截超大图片（经受控 media_resolver 供字节）
    img_60k = b"\x89PNG\r\n\x1a\n" + (b"x" * 60000)  # Base64 编码后超过 80 KiB > 65536
    small_cap_adapter = LocalCompanionAdapter(
        {"socket_path": str(fake_companion_server.socket_path), "max_line_bytes": 65536},
        media_resolver=lambda _item: img_60k,
        env={},
    )
    turn_oversized_line = make_turn(
        modality=TurnModality.MIXED,
        text="单行超限测试",
        media_items=[make_image_item(img_60k, use_data_uri=False)],
    )
    with pytest.raises(AdapterError) as exc_line:
        await small_cap_adapter.dispatch_turn(turn_oversized_line)
    assert exc_line.value.code == AdapterErrorCode.INVALID_TURN_CONTEXT
    assert fake_companion_server.received_messages == []

    # 2. 超过 2 MiB 图片字节上限拦截
    over_2m = b"\x89PNG" + (b"a" * (2 * 1024 * 1024))
    default_adapter = LocalCompanionAdapter(
        socket_path=fake_companion_server.socket_path,
        media_resolver=lambda _item: over_2m,
        env={},
    )
    turn_over_2m = make_turn(
        modality=TurnModality.MIXED,
        text="超过 2 MiB 图片测试",
        media_items=[make_image_item(over_2m, use_data_uri=False)],
    )
    with pytest.raises(AdapterError) as exc_img:
        await default_adapter.dispatch_turn(turn_over_2m)
    assert exc_img.value.code == AdapterErrorCode.INVALID_TURN_CONTEXT
    assert "2 MiB" in exc_img.value.message

    # 3. 不支持的 MIME 与损坏 Base64 拦截
    bad_mime_item = make_image_item(b"svg-data", mime_type="image/svg+xml")
    with pytest.raises(AdapterError) as exc_mime:
        await default_adapter.dispatch_turn(
            make_turn(modality=TurnModality.MIXED, media_items=[bad_mime_item])
        )
    assert exc_mime.value.code == AdapterErrorCode.INVALID_TURN_CONTEXT

    bad_b64_item = MediaItem(
        kind=MediaKind.IMAGE,
        mime_type="image/png",
        byte_length=4,
        sha256=hashlib.sha256(b"abcd").hexdigest(),
        ref_uri="data:image/png;base64,!!!not-base64!!!",
    )
    with pytest.raises(AdapterError) as exc_b64:
        await default_adapter.dispatch_turn(
            make_turn(modality=TurnModality.MIXED, media_items=[bad_b64_item])
        )
    assert exc_b64.value.code == AdapterErrorCode.INVALID_TURN_CONTEXT
    assert fake_companion_server.received_messages == []


@pytest.mark.asyncio
async def test_image_via_controlled_media_resolver_supported(
    fake_companion_server: FakeCompanionSocketServer,
) -> None:
    """支持通过受控 media_resolver 回调读取图片字节并做 SHA-256 与 Base64 封装。"""
    raw_jpg = b"\xff\xd8\xff\xe0" + (b"\x11" * 128)
    item = make_image_item(raw_jpg, mime_type="image/jpeg", use_data_uri=False)

    async def _resolver(req_item: MediaItem) -> bytes:
        assert req_item.sha256 == item.sha256
        return raw_jpg

    adapter = LocalCompanionAdapter(
        socket_path=fake_companion_server.socket_path,
        media_resolver=_resolver,
        env={},
    )
    ack = await adapter.dispatch_turn(
        make_turn(modality=TurnModality.MIXED, text="看这张图", media_items=[item])
    )
    assert ack.accepted is True
    sent = fake_companion_server.received_messages[-1]
    assert sent["image"]["mime_type"] == "image/jpeg"
    assert base64.b64decode(sent["image"]["data_base64"]) == raw_jpg


@pytest.mark.asyncio
async def test_missing_socket_returns_unavailable_with_self_deploy_hint(
    fake_companion_server: FakeCompanionSocketServer,
) -> None:
    """套接字缺失时 health_check 返回 unavailable 且派活抛出带自部署提示的 BRIDGE_DISCONNECTED。"""
    missing = fake_companion_server.socket_path.parent / "missing.sock"
    adapter = LocalCompanionAdapter(socket_path=missing, env={})

    health = await adapter.health_check()
    assert health.healthy is False
    assert health.status == HealthState.UNAVAILABLE
    assert "local-companion" in health.detail.lower()
    assert "自部署" in health.detail

    with pytest.raises(AdapterError) as exc_info:
        await adapter.dispatch_turn(make_turn())
    assert exc_info.value.code == AdapterErrorCode.BRIDGE_DISCONNECTED
    assert exc_info.value.retryable is True
    assert "自部署" in exc_info.value.message


@pytest.mark.asyncio
async def test_socket_eacces_0o000_isolated_and_non_crashing(
    fake_companion_server: FakeCompanionSocketServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """套接字权限 0o000 时触发 PERMISSION_DENIED 隔离报错，绝不向调用方泄漏未捕获 OSError。"""
    adapter = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})

    if os.geteuid() != 0:
        fake_companion_server.set_permissions(0o000)
        try:
            health = await adapter.health_check()
            assert health.healthy is False
            assert health.status == HealthState.UNAVAILABLE
            assert "权限" in health.detail

            with pytest.raises(AdapterError) as exc_info:
                await adapter.dispatch_turn(make_turn())
            assert exc_info.value.code == AdapterErrorCode.PERMISSION_DENIED
            assert exc_info.value.retryable is False
        finally:
            fake_companion_server.set_permissions(0o660)
    else:
        # root 用户会绕过 UNIX 0o000 权限位，显式注入 PermissionError 覆盖同路径映射
        async def _deny(*_args: object, **_kwargs: object) -> object:
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr("asyncio.open_unix_connection", _deny)
        health = await adapter.health_check()
        assert health.healthy is False
        assert health.status == HealthState.UNAVAILABLE

        with pytest.raises(AdapterError) as exc_info:
            await adapter.dispatch_turn(make_turn())
        assert exc_info.value.code == AdapterErrorCode.PERMISSION_DENIED


@pytest.mark.asyncio
async def test_corrupt_json_from_socket_maps_to_protocol_error(
    fake_companion_server: FakeCompanionSocketServer,
) -> None:
    """伴侣套接字返回损坏 JSON 时安全映射为 PROTOCOL_ERROR。"""
    fake_companion_server.corrupt_next_response = True
    adapter = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})

    with pytest.raises(AdapterError) as exc_info:
        await adapter.dispatch_turn(make_turn())
    assert exc_info.value.code == AdapterErrorCode.PROTOCOL_ERROR


def _make_exact_json_line(total_bytes: int) -> bytes:
    prefix = b'{"ok":true,"pad":"'
    suffix = b'"}\n'
    pad_len = total_bytes - len(prefix) - len(suffix)
    assert pad_len >= 0
    return prefix + (b"x" * pad_len) + suffix


@pytest.mark.asyncio
async def test_inbound_max_line_bytes_exact_boundary_enforced(
    fake_companion_server: FakeCompanionSocketServer,
    event_sink: AsyncQueueEventSink,
) -> None:
    """验证入站单行字节上限（含换行符）精确按 max_line_bytes 拦截。"""
    # 1. 自定义 max_line_bytes=2048：2048 放行，2049 拦截
    small_adapter = LocalCompanionAdapter(
        {"socket_path": str(fake_companion_server.socket_path), "max_line_bytes": 2048},
        env={},
    )
    fake_companion_server.custom_next_raw_reply = _make_exact_json_line(2048)
    ack_ok = await small_adapter.dispatch_turn(make_turn(session_id="sess-in-ok"))
    assert ack_ok.accepted is True

    fake_companion_server.custom_next_raw_reply = _make_exact_json_line(2049)
    with pytest.raises(AdapterError) as exc_small:
        await small_adapter.dispatch_turn(make_turn(session_id="sess-in-over"))
    assert exc_small.value.code == AdapterErrorCode.PROTOCOL_ERROR

    # 2. 默认 4194304 上限：4194304 放行，4194305（含 \n）立即拦截
    default_adapter = LocalCompanionAdapter(
        socket_path=fake_companion_server.socket_path,
        env={},
    )
    fake_companion_server.custom_next_raw_reply = _make_exact_json_line(4 * 1024 * 1024)
    ack_4m = await default_adapter.dispatch_turn(make_turn(session_id="sess-4m-ok"))
    assert ack_4m.accepted is True

    fake_companion_server.custom_next_raw_reply = _make_exact_json_line(4 * 1024 * 1024 + 1)
    with pytest.raises(AdapterError) as exc_4m:
        await default_adapter.dispatch_turn(make_turn(session_id="sess-4m-over"))
    assert exc_4m.value.code == AdapterErrorCode.PROTOCOL_ERROR

    # 3. 订阅流超限单行同样发射 task_error(PROTOCOL_ERROR)
    await small_adapter.subscribe_events(event_sink)
    try:
        oversized_stream_frame = {
            "type": "chat_event",
            "session_id": "sess-stream-over",
            "text": "a" * 3000,
        }
        await fake_companion_server.push_frame(oversized_stream_frame)
        await small_adapter.wait_subscription_stopped(timeout=1.5)
        err_ev = await asyncio.wait_for(event_sink.get(), timeout=1.0)
        assert err_ev.event_type == EventType.TASK_ERROR
        assert err_ev.payload.code == AdapterErrorCode.PROTOCOL_ERROR
    finally:
        await small_adapter.close()


@pytest.mark.asyncio
async def test_precheck_blocks_nonstr_text_zero_len_image_and_audio_ref(
    fake_companion_server: FakeCompanionSocketServer,
) -> None:
    """非字符串 text、声明 byte_length=0 却携载荷、以及携带 audio_ref 均在写套接字前拦截。"""
    adapter = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})

    # 1. 非字符串 text
    bad_text_turn = TurnContext.model_construct(
        turn_id="turn-nonstr",
        node_id="node-01",
        bot_id="local-companion",
        session_id="sess-precheck-1",
        modality=TurnModality.TEXT,
        text=12345,
        media_items=None,
        audio_ref=None,
    )
    with pytest.raises(AdapterError) as exc_text:
        await adapter.dispatch_turn(bad_text_turn)
    assert exc_text.value.code == AdapterErrorCode.INVALID_TURN_CONTEXT

    # 2. byte_length=0 但内联非空图片载荷与匹配 sha256
    png_bytes = b"\x89PNG\r\n\x1a\n" + (b"\x01" * 64)
    zero_len_item = make_image_item(png_bytes, override_byte_length=0)
    with pytest.raises(AdapterError) as exc_zero:
        await adapter.dispatch_turn(
            make_turn(
                session_id="sess-precheck-2",
                modality=TurnModality.MIXED,
                media_items=[zero_len_item],
            )
        )
    assert exc_zero.value.code == AdapterErrorCode.INVALID_TURN_CONTEXT

    # 3. 携带不支持的 audio_ref
    audio_item = MediaItem(
        kind=MediaKind.AUDIO,
        mime_type="audio/wav",
        byte_length=16,
        sha256=hashlib.sha256(b"0" * 16).hexdigest(),
    )
    audio_turn = TurnContext(
        turn_id="turn-audio",
        node_id="node-01",
        bot_id="local-companion",
        session_id="sess-precheck-3",
        modality=TurnModality.MIXED,
        text="附带音频",
        audio_ref=audio_item,
    )
    with pytest.raises(AdapterError) as exc_audio:
        await adapter.dispatch_turn(audio_turn)
    assert exc_audio.value.code == AdapterErrorCode.INVALID_TURN_CONTEXT

    assert fake_companion_server.received_messages == []


@pytest.mark.asyncio
async def test_server_echoed_token_and_url_redacted_everywhere(
    fake_companion_server: FakeCompanionSocketServer,
    event_sink: AsyncQueueEventSink,
) -> None:
    """守护进程回显敏感令牌或远程 URL 时，所有健康详情、异常与事件文本均强制脱敏。"""
    secret_tok = "tok_" + ("Z" * 32)
    secret_url = "https://remote.example.com/v1/secret"

    adapter = LocalCompanionAdapter(socket_path=fake_companion_server.socket_path, env={})

    # 1. companion_name 含敏感令牌与外部地址
    fake_companion_server.companion_name = f"Companion-{secret_tok}-{secret_url}"
    health = await adapter.health_check()
    assert health.healthy is True
    assert secret_tok not in health.detail
    assert "remote.example.com" not in health.detail.lower()
    assert adapter.last_companion_name is not None
    assert secret_tok not in adapter.last_companion_name
    assert "remote.example.com" not in adapter.last_companion_name.lower()

    # 2. send_message 报错含敏感令牌与外部地址
    fake_companion_server.next_send_error = f"bad auth with {secret_tok} at {secret_url}"
    with pytest.raises(AdapterError) as exc_err:
        await adapter.dispatch_turn(make_turn(session_id="sess-redact-1"))
    assert secret_tok not in exc_err.value.message
    assert "remote.example.com" not in exc_err.value.message.lower()
    assert "***" in exc_err.value.message

    # 3. 订阅流 chat_event 含敏感令牌与外部地址
    await adapter.subscribe_events(event_sink)
    try:
        await adapter.dispatch_turn(make_turn(session_id="sess-redact-2"))
        await fake_companion_server.push_frame(
            {
                "type": "chat_event",
                "session_id": "sess-redact-2",
                "text": f"泄露测试 {secret_tok} 与 {secret_url}",
            }
        )
        ev = await asyncio.wait_for(event_sink.get(), timeout=1.5)
        dumped = json.dumps(ev.to_abi_dict(), ensure_ascii=False)
        assert secret_tok not in dumped
        assert "remote.example.com" not in dumped.lower()
        assert "***" in dumped
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_heartbeat_probe_keepalive_and_timeout_disconnect(
    fake_companion_server: FakeCompanionSocketServer,
    event_sink: AsyncQueueEventSink,
) -> None:
    """验证短连接心跳探测、订阅流心跳保活及无响应心跳超时断流触发单次 task_error。"""
    adapter = LocalCompanionAdapter(
        {"socket_path": str(fake_companion_server.socket_path), "heartbeat_interval_s": 0.12},
        env={},
    )
    assert await adapter.ping_heartbeat() is True
    fake_companion_server.heartbeat_ok = False
    assert await adapter.ping_heartbeat() is False
    fake_companion_server.heartbeat_ok = True

    # 1. 守护进程正常响应心跳 pong 时，订阅流保持健康并可继续转发聊天事件
    await adapter.subscribe_events(event_sink)
    try:
        await asyncio.sleep(0.28)
        assert any(m.get("op") == "heartbeat" for m in fake_companion_server.received_messages)
        await fake_companion_server.push_frame({"type": "heartbeat"})
        await fake_companion_server.push_frame(
            {
                "type": "chat_event",
                "session_id": "sess-hb-1",
                "text": "心跳保活后正常到达",
            }
        )
        ev = await asyncio.wait_for(event_sink.get(), timeout=1.5)
        assert ev.event_type == EventType.TEXT_DELTA
        assert ev.payload.text == "心跳保活后正常到达"
    finally:
        await adapter.close()

    # 2. 守护进程停止回复心跳时，经过心跳超时窗口立即断流并发射 BRIDGE_DISCONNECTED
    fake_companion_server.respond_stream_heartbeat = False
    sink_timeout = AsyncQueueEventSink()
    timeout_adapter = LocalCompanionAdapter(
        {"socket_path": str(fake_companion_server.socket_path), "heartbeat_interval_s": 0.1},
        env={},
    )
    await timeout_adapter.subscribe_events(sink_timeout)
    try:
        await timeout_adapter.wait_subscription_stopped(timeout=1.5)
        err_ev = await asyncio.wait_for(sink_timeout.get(), timeout=1.0)
        assert err_ev.event_type == EventType.TASK_ERROR
        assert err_ev.payload.code == AdapterErrorCode.BRIDGE_DISCONNECTED
        assert "心跳超时" in err_ev.payload.message
        assert sink_timeout.qsize() == 0
    finally:
        await timeout_adapter.close()
