"""离线音频队列拉取、三层完整性校验、原子落盘与断连防丢单元测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from botbod_companion import (
    BbpBleFlags,
    BbpBleFrameType,
    BbpBleQueueOp,
    BbpLiteCodec,
    ClipIntegrityError,
    CompanionRelay,
    GattDisconnectedError,
    HubRelayError,
    InMemoryBbpLiteHubStub,
    InMemoryClipStore,
    InMemoryGattTransport,
    LocalFileClipStore,
    OfflineSegmentInfo,
    RelayedAudioTurn,
    RelayState,
    VirtualBbpBlePeripheral,
    VirtualOfflineSegment,
    build_synthetic_lc3_frames,
    build_synthetic_opus_frames,
    decode_ble_frame,
    verify_clip_payload,
)

TEST_PSK = bytes.fromhex("44" * 32)


def _count_ack_clear_writes(
    transport: InMemoryGattTransport,
    peripheral: VirtualBbpBlePeripheral | None = None,
) -> int:
    count = 0
    for raw in transport.control_write_history:
        frame = decode_ble_frame(raw)
        if frame.flags & BbpBleFlags.ENCRYPTED:
            continue
        if (
            frame.frame_type == BbpBleFrameType.QUEUE_ACK
            and frame.payload
            and frame.payload[0] == BbpBleQueueOp.ACK_CLEAR
        ):
            count += 1
    if peripheral is not None:
        for ftype, payload in peripheral.received_sealed_typed:
            if (
                ftype == BbpBleFrameType.QUEUE_ACK
                and payload
                and payload[0] == BbpBleQueueOp.ACK_CLEAR
            ):
                count += 1
    return count


def test_multi_segment_sync_atomic_store_and_bbp_lite_relay(tmp_path: Path) -> None:
    """多段离线录音（LC3 + Opus）完整拉取、三层校验原子落盘、BBP-Lite 上行后才发 ACK_CLEAR。"""

    async def scenario() -> None:
        transport = InMemoryGattTransport(initial_mtu=120, peripheral_max_mtu=120)
        peripheral = VirtualBbpBlePeripheral(
            transport,
            device_id="bb-offline-01",
            psk=TEST_PSK,
            chunk_yield_delay_s=0.0,
        )
        lc3_data = build_synthetic_lc3_frames(8, frame_bytes=40)  # 320 B
        opus_data = build_synthetic_opus_frames(5, frame_bytes=80)  # 400 B
        peripheral.add_offline_segment(
            VirtualOfflineSegment(
                segment_id=1,
                data=lc3_data,
                codec=BbpLiteCodec.LC3,
                frame_bytes=40,
                frame_duration_us=10000,
                start_unix_ms=1796335200000,
            )
        )
        peripheral.add_offline_segment(
            VirtualOfflineSegment(
                segment_id=2,
                data=opus_data,
                codec=BbpLiteCodec.OPUS,
                frame_bytes=80,
                frame_duration_us=20000,
                start_unix_ms=1796335205000,
            )
        )

        store = LocalFileClipStore(tmp_path / "clips")
        hub = InMemoryBbpLiteHubStub()
        relay = CompanionRelay(
            gatt=transport,
            hub_relay=hub,
            device_id="bb-offline-01",
            clip_store=store,
            desired_mtu=120,
        )

        await relay.connect_and_probe()
        await relay.authenticate(TEST_PSK)
        result = await relay.sync_offline_queue()

        assert result.cleared is True
        assert result.preempted is False
        assert len(result.clips) == 2
        assert result.clips[0].payload == lc3_data
        assert result.clips[1].payload == opus_data
        assert result.clips[0].file_path is not None
        assert result.clips[0].file_path.read_bytes() == lc3_data
        assert result.clips[1].file_path is not None
        assert result.clips[1].file_path.read_bytes() == opus_data

        # 确认挂件队列已安全清空且只发过一次加密 ACK_CLEAR
        assert peripheral.ack_clear_count == 1
        assert len(peripheral.segments) == 0
        assert _count_ack_clear_writes(transport, peripheral) == 1
        assert _count_ack_clear_writes(transport) == 0  # 严禁存在明文 ACK_CLEAR

        # 确认中枢收到两轮离线音频且二进制音频帧均置位 offline_replay=True
        assert len(hub.received_turns) == 2
        assert all(t.source == "offline_queue" for t in hub.received_turns)
        assert all(hdr.offline_replay is True for hdr, _ in hub.decoded_audio_frames)

    asyncio.run(scenario())


def test_disconnect_mid_transfer_never_sends_ack_clear_and_resumes(tmp_path: Path) -> None:
    """下载未收满即断连，严禁发送 ACK_CLEAR；恢复重连并重新认证后可完整续传并清理。"""

    async def scenario() -> None:
        transport = InMemoryGattTransport(initial_mtu=100, peripheral_max_mtu=100)
        peripheral = VirtualBbpBlePeripheral(
            transport,
            device_id="bb-drop-01",
            psk=TEST_PSK,
            chunk_yield_delay_s=0.0,
        )
        lc3_data = build_synthetic_lc3_frames(8, frame_bytes=40)  # 320 B
        peripheral.add_offline_segment(VirtualOfflineSegment(segment_id=1, data=lc3_data))

        store = LocalFileClipStore(tmp_path / "clips")
        hub = InMemoryBbpLiteHubStub()
        relay = CompanionRelay(
            gatt=transport,
            hub_relay=hub,
            device_id="bb-drop-01",
            clip_store=store,
            desired_mtu=100,
        )

        # 注入 150 字节断连故障
        transport.inject_disconnect_after_data_bytes(150)

        await relay.connect_and_probe()
        await relay.authenticate(TEST_PSK)
        with pytest.raises(GattDisconnectedError):
            await relay.sync_offline_queue()

        # 防丢关键断言：绝对未发 ACK_CLEAR，挂件录音完好无损
        assert _count_ack_clear_writes(transport, peripheral) == 0
        assert peripheral.ack_clear_count == 0
        assert len(peripheral.segments) == 1
        assert len(store.records) == 0
        assert len(hub.received_turns) == 0
        assert relay.state == RelayState.DISCONNECTED

        # 清除故障后重连重新认证，完整续传并清理
        transport.clear_fault_injections()
        await relay.connect_and_probe()
        await relay.authenticate(TEST_PSK)
        recovered = await relay.sync_offline_queue()
        assert recovered.cleared is True
        assert len(recovered.clips) == 1
        assert recovered.clips[0].payload == lc3_data
        assert len(peripheral.segments) == 0
        assert len(hub.received_turns) == 1

    asyncio.run(scenario())


def test_integrity_store_and_hub_failures_never_clear_peripheral() -> None:
    """三层校验失败、存储写入失败或中枢转发失败均严禁发 ACK_CLEAR 且状态精确回滚。"""
    info = OfflineSegmentInfo(
        segment_id=1,
        codec=BbpLiteCodec.LC3,
        sample_rate_hz=16000,
        channels=1,
        frame_bytes=40,
        frame_duration_us=10000,
        total_bytes=80,
        start_unix_ms=1796335200000,
    )
    with pytest.raises(ClipIntegrityError):
        verify_clip_payload(info, b"\xa5" + b"\x00" * 78)  # 少 1 字节
    with pytest.raises(ClipIntegrityError):
        bad_lc3 = bytearray(build_synthetic_lc3_frames(2, 40))
        bad_lc3[40] = 0x00  # 破坏第 2 帧 0xA5 同步标记
        verify_clip_payload(info, bytes(bad_lc3))

    pcm_info = OfflineSegmentInfo(
        segment_id=2,
        codec=BbpLiteCodec.PCM16LE,
        sample_rate_hz=16000,
        channels=1,
        frame_bytes=0,
        frame_duration_us=20000,
        total_bytes=5,
        start_unix_ms=1796335200000,
    )
    with pytest.raises(ClipIntegrityError):
        verify_clip_payload(pcm_info, b"\x01\x02\x03\x04\x05")  # PCM16LE 奇数长度

    class _FailingHub(InMemoryBbpLiteHubStub):
        async def relay_audio_turn(self, turn: RelayedAudioTurn):  # type: ignore[override]
            raise HubRelayError("模拟中枢拒收")

    async def scenario() -> None:
        # 1. 存储落盘失败不发 ACK_CLEAR 且状态回滚 AUTHENTICATED
        t1 = InMemoryGattTransport()
        p1 = VirtualBbpBlePeripheral(
            t1, device_id="bb-sfail", psk=TEST_PSK, chunk_yield_delay_s=0.0
        )
        p1.add_offline_segment(
            VirtualOfflineSegment(segment_id=1, data=build_synthetic_lc3_frames(2))
        )
        r1 = CompanionRelay(
            gatt=t1,
            hub_relay=InMemoryBbpLiteHubStub(),
            device_id="bb-sfail",
            clip_store=InMemoryClipStore(fail_on_save=True),
        )
        await r1.connect_and_probe()
        await r1.authenticate(TEST_PSK)
        with pytest.raises(ClipIntegrityError):
            await r1.sync_offline_queue()
        assert p1.ack_clear_count == 0
        assert len(p1.segments) == 1
        assert r1.state == RelayState.AUTHENTICATED

        # 2. 中枢转发失败不发 ACK_CLEAR 且状态回滚 AUTHENTICATED
        t2 = InMemoryGattTransport()
        p2 = VirtualBbpBlePeripheral(
            t2, device_id="bb-hfail", psk=TEST_PSK, chunk_yield_delay_s=0.0
        )
        p2.add_offline_segment(
            VirtualOfflineSegment(segment_id=1, data=build_synthetic_lc3_frames(2))
        )
        r2 = CompanionRelay(gatt=t2, hub_relay=_FailingHub(), device_id="bb-hfail")
        await r2.connect_and_probe()
        await r2.authenticate(TEST_PSK)
        with pytest.raises(HubRelayError):
            await r2.sync_offline_queue()
        assert p2.ack_clear_count == 0
        assert len(p2.segments) == 1
        assert r2.state == RelayState.AUTHENTICATED

    asyncio.run(scenario())
