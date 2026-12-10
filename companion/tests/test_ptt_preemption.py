"""实时推键手势抢占离线队列下载与短按安全结束测试。"""

from __future__ import annotations

import asyncio

from botbod_companion import (
    BbpBleFlags,
    BbpBleFrameType,
    BbpBleGesture,
    BbpBleQueueOp,
    CompanionRelay,
    InMemoryBbpLiteHubStub,
    InMemoryGattTransport,
    RelayState,
    VirtualBbpBlePeripheral,
    VirtualOfflineSegment,
    build_synthetic_lc3_frames,
    decode_ble_frame,
    decode_typed_frame,
    encode_gesture_frame,
)

TEST_PSK = bytes.fromhex("55" * 32)


def test_ptt_press_preempts_offline_download_without_clear() -> None:
    """离线同步途中收到 ptt_press 立即中止离线下载（绝不发 ACK_CLEAR）并优先转发实时语音。"""

    async def scenario() -> None:
        transport = InMemoryGattTransport(initial_mtu=100, peripheral_max_mtu=100)
        peripheral = VirtualBbpBlePeripheral(
            transport,
            device_id="bb-ptt-01",
            psk=TEST_PSK,
            chunk_yield_delay_s=0.005,
        )
        offline_lc3 = build_synthetic_lc3_frames(20, frame_bytes=40)  # 800 B
        peripheral.add_offline_segment(VirtualOfflineSegment(segment_id=1, data=offline_lc3))

        hub = InMemoryBbpLiteHubStub()
        relay = CompanionRelay(
            gatt=transport,
            hub_relay=hub,
            device_id="bb-ptt-01",
            desired_mtu=100,
        )
        await relay.connect_and_probe()
        await relay.authenticate(TEST_PSK)

        live_lc3 = build_synthetic_lc3_frames(4, frame_bytes=40)  # 160 B

        async def fire_ptt_mid_download() -> None:
            while len(transport.data_notify_history) < 2:
                await asyncio.sleep(0.002)
            await peripheral.trigger_ptt_burst(live_lc3, frame_bytes=40, button_index=0)

        sync_res, _ = await asyncio.gather(
            relay.sync_offline_queue(),
            fire_ptt_mid_download(),
        )

        # 验证离线下载被立即抢占且严禁发送 ACK_CLEAR
        assert sync_res.preempted is True
        assert sync_res.cleared is False
        assert len(peripheral.segments) == 1
        assert peripheral.ack_clear_count == 0
        assert relay.state == RelayState.AUTHENTICATED

        # 验证实时语音已优先完整送达中枢
        assert len(sync_res.live_ptt_replies) == 1
        assert len(hub.received_turns) == 1
        live_turn = hub.received_turns[0]
        assert live_turn.source == "live_ptt"
        assert live_turn.raw_audio_bytes == live_lc3
        assert live_turn.metadata["preempted_offline_sync"] is True
        assert live_turn.metadata["button_index"] == 0

        # 空闲后再次调用离线同步，能够无损补拉刚才被抢占的离线录音并清理
        retry_res = await relay.sync_offline_queue()
        assert retry_res.preempted is False
        assert retry_res.cleared is True
        assert len(retry_res.clips) == 1
        assert retry_res.clips[0].payload == offline_lc3
        assert len(peripheral.segments) == 0
        assert len(hub.received_turns) == 2

    asyncio.run(scenario())


def test_ptt_preempt_during_status_and_short_tap_noop() -> None:
    """校验手势编码、status 等待窗口推键抢占保序以及短按无音频不向中枢提交空回合。"""
    _, gp = decode_typed_frame(encode_gesture_frame(BbpBleGesture.PTT_PRESS, button_index=2))
    assert gp.is_ptt_press is True  # type: ignore[union-attr]
    assert gp.button_index == 2  # type: ignore[union-attr]

    async def scenario() -> None:
        transport = InMemoryGattTransport()
        peripheral = VirtualBbpBlePeripheral(
            transport, device_id="bb-tap-01", psk=TEST_PSK, chunk_yield_delay_s=0.0
        )
        hub = InMemoryBbpLiteHubStub()
        relay = CompanionRelay(gatt=transport, hub_relay=hub, device_id="bb-tap-01")
        await relay.connect_and_probe()
        await relay.authenticate(TEST_PSK)

        # 1. 短按无音频释放不提交中枢
        async def trigger_empty_tap() -> None:
            await asyncio.sleep(0.005)
            await peripheral.trigger_ptt_burst(b"", send_audio=False)

        reply, _ = await asyncio.gather(
            relay.listen_and_relay_live_ptt(timeout_s=2.0),
            trigger_empty_tap(),
        )
        assert reply.turn_id == "turn-tap-noop"
        assert hub.received_turns == []

        # 2. 在 QUERY_STATUS 窗口发生推键抢占时实时语音不丢且保留离线录音
        offline_lc3 = build_synthetic_lc3_frames(3, frame_bytes=40)
        live_lc3 = build_synthetic_lc3_frames(2, frame_bytes=40)
        peripheral.add_offline_segment(VirtualOfflineSegment(segment_id=9, data=offline_lc3))

        orig_write = transport.write_control
        intercepted = False

        async def preempt_on_query(data: bytes) -> None:
            nonlocal intercepted
            frame = decode_ble_frame(data)
            is_encrypted_query = (
                bool(frame.flags & BbpBleFlags.ENCRYPTED)
                and frame.frame_type == BbpBleFrameType.QUEUE_ACK
            )
            is_plain_query = (
                not (frame.flags & BbpBleFlags.ENCRYPTED)
                and frame.frame_type == BbpBleFrameType.QUEUE_ACK
                and bool(frame.payload)
                and frame.payload[0] == BbpBleQueueOp.QUERY_STATUS
            )
            if not intercepted and (is_encrypted_query or is_plain_query):
                intercepted = True
                transport.control_write_history.append(data)
                await peripheral.trigger_ptt_burst(live_lc3, frame_bytes=40)
                await peripheral.on_control_write(data)
                return
            await orig_write(data)

        transport.write_control = preempt_on_query  # type: ignore[method-assign]
        res = await relay.sync_offline_queue()
        assert res.preempted is True
        assert res.cleared is False
        assert len(hub.received_turns) == 1
        assert hub.received_turns[0].raw_audio_bytes == live_lc3
        assert len(peripheral.segments) == 1

    asyncio.run(scenario())
