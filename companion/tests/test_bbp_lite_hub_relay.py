"""BBP-Lite/1.0 中枢中继、16B 大端音频帧头对拍、物理审批闭环与全生命周期测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from botbod_companion import (
    AuthRequiredError,
    BbpLiteCodec,
    BbpLiteHubRelay,
    CompanionRelay,
    GattDisconnectedError,
    HubRelayError,
    InMemoryBbpLiteHubStub,
    InMemoryGattTransport,
    LocalFileClipStore,
    ProtocolFramingError,
    RelayedAudioTurn,
    VirtualBbpBlePeripheral,
    VirtualOfflineSegment,
    build_pcm16_wav,
    build_synthetic_lc3_frames,
    decode_bbp_lite_audio_frame,
    decode_bbp_lite_audio_header,
    encode_bbp_lite_audio_frame,
    encode_bbp_lite_audio_header,
)

TEST_PSK = bytes.fromhex("66" * 32)
VALID_APPROVAL_ID = "77777777-7777-4777-8777-777777777777"
VALID_INTERACTION_ID = "88888888-8888-4888-8888-888888888888"
VALID_NONCE = "bb_nonce_once_abcdef0123456789abcdef0123456789"


def test_bbp_lite_16b_audio_header_vectors_byte_exact(bbp_lite_vectors: dict[str, Any]) -> None:
    """逐字节对拍 spec/test-vectors/vectors/bbp_lite_primitives.json 全部 16B 音频帧头向量。"""
    audio_vecs = bbp_lite_vectors["audio_frame_headers"]

    for vec in audio_vecs["valid"]:
        raw_hdr = bytes.fromhex(vec["header_hex"])
        decoded = decode_bbp_lite_audio_header(raw_hdr)
        assert decoded.to_schema_dict() == vec["decoded"], f"向量 {vec['name']} 解码失配"

        reencoded = encode_bbp_lite_audio_header(
            codec=decoded.codec,
            sample_rate_hz=decoded.sample_rate_hz,
            channels=decoded.channels,
            frame_ms=decoded.frame_ms,
            payload_len=decoded.payload_len,
            seq=decoded.seq,
            timestamp_ms=decoded.timestamp_ms,
            end_of_stream=decoded.end_of_stream,
            offline_replay=decoded.offline_replay,
        )
        assert reencoded == raw_hdr

        full_frame = encode_bbp_lite_audio_frame(
            b"\x01" * decoded.payload_len,
            codec=decoded.codec,
            sample_rate_hz=decoded.sample_rate_hz,
            channels=decoded.channels,
            frame_ms=decoded.frame_ms,
            seq=decoded.seq,
            timestamp_ms=decoded.timestamp_ms,
            end_of_stream=decoded.end_of_stream,
            offline_replay=decoded.offline_replay,
        )
        hdr2, payload2 = decode_bbp_lite_audio_frame(full_frame)
        assert hdr2 == decoded
        assert len(payload2) == decoded.payload_len

    for bad in audio_vecs["invalid_headers_hex"]:
        with pytest.raises(ProtocolFramingError):
            decode_bbp_lite_audio_header(bytes.fromhex(bad["header_hex"]))


def test_bbp_lite_envelopes_conform_to_json_schema_and_guide_limit(
    bbp_lite_envelope_schema: dict[str, Any],
) -> None:
    """验证 BbpLiteHubRelay 发出的全部核心控制信封 100% 符合 envelope.schema.json。"""
    validator = jsonschema.Draft202012Validator(bbp_lite_envelope_schema)

    async def scenario() -> None:
        hub = InMemoryBbpLiteHubStub()
        await hub.send_device_manifest(
            node_id="bb-pendant-01",
            display_name="随身挂件 01",
            firmware_version="1.0.0",
            active_bot_id="bot-alpha",
            guide="# 随身挂件\n支持离线录音、物理审批与双按切智能体。",
        )

        # 验证中文 guide 超过 4096 UTF-8 字节必须被拒绝
        with pytest.raises(HubRelayError):
            await hub.send_device_manifest(
                node_id="bb-pendant-01",
                display_name="随身挂件 01",
                guide="中" * 1400,  # 4200 UTF-8 bytes > 4096
            )

        turn = RelayedAudioTurn(
            node_id="bb-pendant-01",
            source="offline_queue",
            codec=BbpLiteCodec.LC3,
            sample_rate_hz=16000,
            channels=1,
            frame_ms=10,
            frame_bytes=40,
            raw_audio_bytes=build_synthetic_lc3_frames(3, 40),
            bot_id="bot-alpha",
            segment_id=1,
            queued_at_ms=1796335200000,
        )
        reply = await hub.relay_audio_turn(turn)
        assert reply.finish_reason == "completed"

        await hub.send_approval_decision(
            approval_id=VALID_APPROVAL_ID,
            interaction_id=VALID_INTERACTION_ID,
            nonce_token=VALID_NONCE,
            decision="approve",
            source="physical_button",
            decided_at_ms=1796335210000,
            expires_at_ms=1796335265000,
        )

        sw_res = await hub.send_bot_switch(target_bot_id="bot-beta")
        assert sw_res["payload"]["active_bot_id"] == "bot-beta"

        # 逐条用官方 JSON Schema 校验全部发出的控制信封
        emitted_types = {env["type"] for env in hub.sent_envelopes}
        assert {
            "device.manifest",
            "turn.start",
            "turn.end",
            "approval.decision",
            "bot.switch",
        }.issubset(emitted_types)
        for env in hub.sent_envelopes:
            validator.validate(env)

        # 验证 16B 二进制音频帧总数与尾帧标记
        assert len(hub.decoded_audio_frames) == 3
        assert [hdr.seq for hdr, _ in hub.decoded_audio_frames] == [0, 1, 2]
        assert hub.decoded_audio_frames[-1][0].end_of_stream is True
        assert all(hdr.offline_replay is True for hdr, _ in hub.decoded_audio_frames)

    asyncio.run(scenario())


def test_physical_approval_fail_closed_and_bot_switch_loop() -> None:
    """验证物理审批通过/超时故障闭锁/防重放以及物理双按切智能体端到端闭环。"""

    async def scenario() -> None:
        transport = InMemoryGattTransport()
        peripheral = VirtualBbpBlePeripheral(
            transport, device_id="bb-appr-01", psk=TEST_PSK, chunk_yield_delay_s=0.0
        )
        hub = InMemoryBbpLiteHubStub()
        relay = CompanionRelay(gatt=transport, hub_relay=hub, device_id="bb-appr-01")
        await relay.connect_and_probe()
        await relay.authenticate(TEST_PSK)

        # 1. 有效期内物理确认 -> approval.decision(approve)
        async def press_approve() -> None:
            while peripheral.pending_approval is None:
                await asyncio.sleep(0.002)
            await peripheral.trigger_physical_approval(approve=True)

        appr_res, _ = await asyncio.gather(
            relay.push_approval_prompt_and_wait_decision(
                approval_id=VALID_APPROVAL_ID,
                interaction_id=VALID_INTERACTION_ID,
                nonce_token=VALID_NONCE,
                summary="确认发送工作群日报",
                ttl_seconds=60,
                expires_at_ms=1796335265000,
                decided_at_ms=1796335210000,
            ),
            press_approve(),
        )
        assert appr_res["payload"]["ok"] is True
        assert hub.approval_decisions[-1]["decision"] == "approve"

        # 2. 重放同一 nonce_token 必须被中枢拒绝
        with pytest.raises(HubRelayError):
            await hub.send_approval_decision(
                approval_id=VALID_APPROVAL_ID,
                interaction_id=VALID_INTERACTION_ID,
                nonce_token=VALID_NONCE,
                decision="approve",
                decided_at_ms=1796335210000,
                expires_at_ms=1796335265000,
            )

        # 3. 超时故障闭锁：即使物理确认，decided_at_ms > expires_at_ms 也强制闭锁拒绝
        expired_nonce = "bb_nonce_once_99998888777766665555444433332222"
        _, _ = await asyncio.gather(
            relay.push_approval_prompt_and_wait_decision(
                approval_id=VALID_APPROVAL_ID,
                interaction_id=VALID_INTERACTION_ID,
                nonce_token=expired_nonce,
                summary="超时操作测试",
                ttl_seconds=10,
                expires_at_ms=1796335265000,
                decided_at_ms=1796335265001,
            ),
            press_approve(),
        )
        assert hub.approval_decisions[-1]["decision"] == "timeout"
        assert hub.approval_decisions[-1]["source"] == "timeout_fail_closed"

        # 4. 挂件物理双按切智能体 -> 同步至中枢 bot.switch -> 回显挂件
        async def fire_double_press() -> None:
            await asyncio.sleep(0.005)
            await peripheral.trigger_double_press_bot_next()

        sw_res, _ = await asyncio.gather(
            relay.handle_bot_switch_gesture_or_request(),
            fire_double_press(),
        )
        assert sw_res["payload"]["active_bot_id"] == "bot-beta"
        assert hub.active_bot_id == "bot-beta"

    asyncio.run(scenario())


def test_bbp_lite_hub_relay_error_guards_and_full_lifecycle(tmp_path: Path) -> None:
    """校验无通道/坏应答错误拦截、WAV 封装辅助及完整户外蓝牙伴侣生命周期闭环。"""
    wav = build_pcm16_wav(b"\x01\x02\x03")
    assert wav.startswith(b"RIFF")

    async def scenario() -> None:
        # 1. 无传输通道报错
        no_chan = BbpLiteHubRelay()
        with pytest.raises(HubRelayError):
            await no_chan.send_device_manifest(node_id="n1", display_name="无通道")

        # 2. 损坏 JSON 与空应答报错
        async def bad_text_sender(_: str) -> str:
            return "NOT_JSON"

        bad_relay = BbpLiteHubRelay(text_sender=bad_text_sender)
        with pytest.raises(HubRelayError):
            await bad_relay.send_device_manifest(node_id="n1", display_name="坏通道")

        # 3. 完整端到端户外蓝牙伴侣闭环
        transport = InMemoryGattTransport(initial_mtu=100, peripheral_max_mtu=100)
        peripheral = VirtualBbpBlePeripheral(
            transport,
            device_id="bb-e2e-01",
            psk=TEST_PSK,
            chunk_yield_delay_s=0.003,
        )
        offline_seg = build_synthetic_lc3_frames(8, frame_bytes=40)
        peripheral.add_offline_segment(VirtualOfflineSegment(segment_id=1, data=offline_seg))

        store = LocalFileClipStore(tmp_path / "e2e_clips")
        hub = InMemoryBbpLiteHubStub()
        relay = CompanionRelay(
            gatt=transport,
            hub_relay=hub,
            device_id="bb-e2e-01",
            clip_store=store,
            desired_mtu=100,
        )

        # 未认证前试读被拒绝
        await relay.connect_and_probe()
        with pytest.raises(AuthRequiredError):
            await relay.request_segment_raw(0)

        # 双向认证 + 注册 device.manifest + 断连防丢
        await relay.authenticate(TEST_PSK)
        await relay.register_with_hub(display_name="E2E 自主挂件")
        assert len(hub.registered_manifests) == 1

        transport.inject_disconnect_after_data_bytes(140)
        with pytest.raises(GattDisconnectedError):
            await relay.sync_offline_queue()
        assert peripheral.ack_clear_count == 0
        assert len(peripheral.segments) == 1

        # 恢复重连补全同步并清理
        transport.clear_fault_injections()
        await relay.connect_and_probe()
        await relay.authenticate(TEST_PSK)
        synced = await relay.sync_offline_queue()
        assert synced.cleared is True
        assert synced.clips[0].payload == offline_seg
        assert len(peripheral.segments) == 0
        assert len(hub.received_turns) == 1

    asyncio.run(scenario())


def test_bbp_lite_hub_relay_persistent_ws_reuses_single_connection() -> None:
    """验证 BbpLiteHubRelay 在真实 WebSocket 长连接上跨多帧语音回合仅建立 1 条连接而非每帧重连。"""
    websockets = pytest.importorskip("websockets")

    async def scenario() -> None:
        conn_count = 0
        received_types: list[str] = []
        received_binary_count = 0

        async def handler(ws: Any) -> None:
            nonlocal conn_count, received_binary_count
            conn_count += 1
            active_turn_id = ""
            async for msg in ws:
                if isinstance(msg, bytes):
                    received_binary_count += 1
                    continue
                env = json.loads(msg)
                mtype = env["type"]
                received_types.append(mtype)
                if mtype == "turn.start":
                    active_turn_id = env["payload"]["turn_id"]
                elif mtype == "turn.end":
                    # 先推一条流式 turn.delta，再推最终 turn.done，验证客户端能持续读取直到目标帧
                    await ws.send(
                        json.dumps(
                            {
                                "version": "1.0",
                                "type": "turn.delta",
                                "id": "d-1",
                                "ts": 1001,
                                "seq": 1,
                                "payload": {
                                    "turn_id": active_turn_id,
                                    "text_delta": "半句流式回复",
                                },
                            }
                        )
                    )
                    await ws.send(
                        json.dumps(
                            {
                                "version": "1.0",
                                "type": "turn.done",
                                "id": "d-2",
                                "ts": 1002,
                                "seq": 2,
                                "payload": {
                                    "turn_id": active_turn_id,
                                    "bot_id": "bot-alpha",
                                    "final_text": "持久长连接全帧完成",
                                    "finish_reason": "completed",
                                },
                            }
                        )
                    )

        async with websockets.serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            async with BbpLiteHubRelay(
                ws_endpoint=f"ws://127.0.0.1:{port}",
                bearer_token="bbdt_test_persistent_token_123456",
                device_id="bb-ws-persist-01",
            ) as relay:
                await relay.send_device_manifest(
                    node_id="bb-ws-persist-01", display_name="持久连接挂件"
                )
                reply = await relay.relay_audio_turn(
                    RelayedAudioTurn(
                        node_id="bb-ws-persist-01",
                        source="live_ptt",
                        codec=BbpLiteCodec.LC3,
                        sample_rate_hz=16000,
                        channels=1,
                        frame_ms=10,
                        frame_bytes=40,
                        raw_audio_bytes=build_synthetic_lc3_frames(4, frame_bytes=40),
                        bot_id="bot-alpha",
                    )
                )
                assert reply.reply_text == "持久长连接全帧完成"
                assert relay.ws_connect_count == 1

        assert conn_count == 1
        assert received_types == ["device.manifest", "turn.start", "turn.end"]
        assert received_binary_count == 4

    asyncio.run(scenario())


def test_bbp_lite_hub_relay_ws_no_stale_ack_no_timeout_hang_and_auto_reconnect() -> None:
    """对抗验证：防串包旧 turn.ack、高频帧不死循环超时、断链重连并重放 manifest。"""
    from botbod_companion.hub_relay import is_local_or_private_ws_host

    websockets = pytest.importorskip("websockets")

    # 1. 私网判定不得将公网 172.32+ 地址误判为私网
    assert is_local_or_private_ws_host("127.0.0.1") is True
    assert is_local_or_private_ws_host("172.16.0.5") is True
    assert is_local_or_private_ws_host("172.31.255.254") is True
    assert is_local_or_private_ws_host("172.217.160.14") is False
    assert is_local_or_private_ws_host("172.32.0.1") is False
    assert is_local_or_private_ws_host("203.0.113.5") is False
    assert is_local_or_private_ws_host("::ffff:8.8.8.8") is False
    assert is_local_or_private_ws_host("::ffff:192.168.1.9") is True

    async def scenario() -> None:
        conn_seq = 0
        manifests_per_conn: dict[int, int] = {}

        async def handler(ws: Any) -> None:
            nonlocal conn_seq
            conn_seq += 1
            cid = conn_seq
            manifests_per_conn[cid] = 0
            active_turn_id = ""
            async for msg in ws:
                if isinstance(msg, bytes):
                    continue
                env = json.loads(msg)
                mtype = env["type"]
                if mtype == "device.manifest":
                    manifests_per_conn[cid] += 1
                elif mtype == "turn.start":
                    active_turn_id = env["payload"]["turn_id"]
                    # 真实中枢会对 turn.start 回传 pending 占位 turn.ack，绝不能污染后续 turn.end
                    await ws.send(
                        json.dumps(
                            {
                                "version": "1.0",
                                "type": "turn.ack",
                                "id": "ack-start",
                                "ts": 1000,
                                "seq": 1,
                                "payload": {
                                    "turn_id": active_turn_id,
                                    "accepted": True,
                                    "task_id": "pending",
                                    "state": "listening",
                                    "bot_id": "bot-alpha",
                                },
                            }
                        )
                    )
                elif mtype == "turn.end":
                    # 推送下行二进制帧与真正 turn.done
                    await ws.send(b"\x00\x01\x02\x03")
                    await ws.send(
                        json.dumps(
                            {
                                "version": "1.0",
                                "type": "turn.done",
                                "id": "done-real",
                                "ts": 1002,
                                "seq": 2,
                                "payload": {
                                    "turn_id": active_turn_id,
                                    "bot_id": "bot-alpha",
                                    "final_text": "跳过占位ack后收到真done",
                                    "finish_reason": "completed",
                                },
                            }
                        )
                    )
                elif mtype == "bot.switch":
                    # 第一次 bot.switch 主动踢断连接，验证客户端自动重连并重放 device.manifest
                    if cid == 1:
                        await ws.close(code=1012, reason="restart")
                        return
                    await ws.send(
                        json.dumps(
                            {
                                "version": "1.0",
                                "type": "bot.switch",
                                "id": "sw-ok",
                                "ts": 1003,
                                "seq": 3,
                                "payload": {
                                    "direction": "result",
                                    "ok": True,
                                    "active_bot_id": env["payload"]["target_bot_id"],
                                },
                            }
                        )
                    )

        async with websockets.serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            async with BbpLiteHubRelay(
                ws_endpoint=f"ws://127.0.0.1:{port}",
                device_id="bb-ws-adv-01",
                ws_recv_timeout_s=2.0,
                ws_max_reconnect_attempts=2,
                ws_reconnect_base_delay_s=0.02,
            ) as relay:
                await relay.send_device_manifest(
                    node_id="bb-ws-adv-01", display_name="对抗挂件"
                )
                reply = await relay.relay_audio_turn(
                    RelayedAudioTurn(
                        node_id="bb-ws-adv-01",
                        source="live_ptt",
                        codec=BbpLiteCodec.LC3,
                        sample_rate_hz=16000,
                        channels=1,
                        frame_ms=10,
                        frame_bytes=40,
                        raw_audio_bytes=build_synthetic_lc3_frames(2, frame_bytes=40),
                        bot_id="bot-alpha",
                    )
                )
                assert reply.reply_text == "跳过占位ack后收到真done"
                assert len(relay.received_audio_frames) >= 1

                # 触发服务端踢断后自动重连并补发 device.manifest
                sw_res = await relay.send_bot_switch(target_bot_id="bot-beta")
                assert sw_res["payload"]["active_bot_id"] == "bot-beta"
                assert relay.ws_connect_count == 2
                assert manifests_per_conn[1] == 1
                assert manifests_per_conn[2] == 1

        # 2. 服务端持续每 20ms 发下行二进制帧不回目标应答，客户端须在超时准确退出而非死循环
        async def flood_handler(ws: Any) -> None:
            async for _ in ws:
                for _ in range(30):
                    await ws.send(b"\xaa\xbb")
                    await asyncio.sleep(0.02)

        async with websockets.serve(flood_handler, "127.0.0.1", 0) as flood_srv:
            port2 = flood_srv.sockets[0].getsockname()[1]
            async with BbpLiteHubRelay(
                ws_endpoint=f"ws://127.0.0.1:{port2}",
                device_id="bb-ws-timeout-01",
                ws_recv_timeout_s=0.25,
                ws_max_reconnect_attempts=0,
            ) as relay2:
                with pytest.raises(HubRelayError, match="超时"):
                    await relay2.send_bot_switch(target_bot_id="bot-gamma")

    asyncio.run(scenario())
