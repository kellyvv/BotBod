"""BotBod 自主 GATT 服务发现、ATT MTU 极限分片、认证门控与恢复模式告警测试。"""

from __future__ import annotations

import asyncio

import pytest
from botbod_companion import (
    BBP_BLE_CONSOLE_UUID,
    BBP_BLE_CONTROL_UUID,
    BBP_BLE_DATA_UUID,
    BBP_BLE_MIN_ATT_MTU,
    BBP_BLE_SERVICE_UUID,
    BLE_BAS_SERVICE_UUID16,
    BLE_DIS_SERVICE_UUID16,
    AttMtuExceededError,
    AttMtuTooSmallError,
    AudioChunkReassembler,
    AuthRequiredError,
    BbpBleErrorCode,
    BbpBleFrameType,
    CompanionRelay,
    InMemoryBbpLiteHubStub,
    InMemoryGattTransport,
    ProtocolFramingError,
    RecoveryModeError,
    RelayState,
    VirtualBbpBlePeripheral,
    VirtualOfflineSegment,
    build_synthetic_lc3_frames,
    decode_ble_frame,
    encode_audio_chunk_frame,
    max_att_payload,
    normalize_uuid,
    pack_audio_chunks,
)

TEST_PSK = bytes.fromhex("11" * 32)


def test_gatt_discovery_and_ping_status_probe() -> None:
    """校验 BotBod 自主 GATT 主服务与三特征发现及 ping/status 探活。"""

    async def scenario() -> None:
        transport = InMemoryGattTransport()
        VirtualBbpBlePeripheral(transport, device_id="bb-probe-01", psk=TEST_PSK)
        relay = CompanionRelay(
            gatt=transport,
            hub_relay=InMemoryBbpLiteHubStub(),
            device_id="bb-probe-01",
        )
        probe = await relay.connect_and_probe()

        assert probe.att_mtu >= BBP_BLE_MIN_ATT_MTU
        svc_key = normalize_uuid(BBP_BLE_SERVICE_UUID)
        assert svc_key in probe.discovered_services
        assert normalize_uuid(BBP_BLE_CONTROL_UUID) in probe.discovered_services[svc_key]
        assert normalize_uuid(BBP_BLE_DATA_UUID) in probe.discovered_services[svc_key]
        assert normalize_uuid(BBP_BLE_CONSOLE_UUID) in probe.discovered_services[svc_key]
        assert normalize_uuid(BLE_BAS_SERVICE_UUID16) in probe.discovered_services
        assert normalize_uuid(BLE_DIS_SERVICE_UUID16) in probe.discovered_services
        assert probe.status.firmware_version == "1.0.0"
        assert probe.status.battery_pct == 92
        assert probe.status.is_authenticated is False

    asyncio.run(scenario())


def test_offline_queue_gated_before_authentication() -> None:
    """未完成双向设备证明前，状态查询隐匿真实离线段数且试读/清理返回 AuthRequiredError。"""

    async def scenario() -> None:
        transport = InMemoryGattTransport()
        peripheral = VirtualBbpBlePeripheral(transport, device_id="bb-gate-01", psk=TEST_PSK)
        peripheral.add_offline_segment(
            VirtualOfflineSegment(segment_id=1, data=build_synthetic_lc3_frames(4))
        )
        relay = CompanionRelay(
            gatt=transport,
            hub_relay=InMemoryBbpLiteHubStub(),
            device_id="bb-gate-01",
        )
        await relay.connect_and_probe()

        hidden_status = await relay.query_offline_status()
        assert hidden_status.offline_segments == 0

        with pytest.raises(AuthRequiredError) as exc1:
            await relay.request_segment_raw(0)
        assert exc1.value.error_code == BbpBleErrorCode.AUTH_REQUIRED

        with pytest.raises(AuthRequiredError) as exc2:
            await relay.ack_clear_offline_segment(1)
        assert exc2.value.error_code == BbpBleErrorCode.AUTH_REQUIRED

    asyncio.run(scenario())


def test_min_att_mtu_100_audio_chunk_fragmentation_and_reassembly() -> None:
    """验证 ATT_MTU=100 下 97B 上限、audio_chunk 有序分片重组与错序拦截。"""
    assert max_att_payload(100) == 97
    assert max_att_payload(247) == 244
    assert max_att_payload(600) == 512

    with pytest.raises(AttMtuTooSmallError):
        max_att_payload(99)

    raw_audio = build_synthetic_lc3_frames(10, frame_bytes=40)  # 400 B
    chunks = pack_audio_chunks(raw_audio, mtu=100, offline_replay=True)
    # ATT_MTU=100 -> 97B max write -> 4B 头 + 2B 序号 => 每片最多 91B 音频
    assert len(chunks) == 5
    assert all(len(c) <= 97 for c in chunks)

    reasm = AudioChunkReassembler()
    assembled = None
    for ch in chunks:
        assembled = reasm.feed(decode_ble_frame(ch))
    assert assembled == (raw_audio, True)

    # 错序或非 0 首包必须抛出 ProtocolFramingError
    bad_reasm = AudioChunkReassembler()
    with pytest.raises(ProtocolFramingError):
        bad_reasm.feed(decode_ble_frame(encode_audio_chunk_frame(1, b"abcd", end_of_stream=True)))

    async def scenario() -> None:
        with pytest.raises(AttMtuTooSmallError):
            InMemoryGattTransport(initial_mtu=99)

        transport = InMemoryGattTransport(initial_mtu=100, peripheral_max_mtu=100)
        peripheral = VirtualBbpBlePeripheral(
            transport,
            device_id="bb-mtu-100",
            psk=TEST_PSK,
            chunk_yield_delay_s=0.0,
        )
        peripheral.add_offline_segment(VirtualOfflineSegment(segment_id=1, data=raw_audio))
        hub = InMemoryBbpLiteHubStub()
        relay = CompanionRelay(
            gatt=transport,
            hub_relay=hub,
            device_id="bb-mtu-100",
            desired_mtu=100,
        )
        await relay.connect_and_probe()
        assert transport.att_mtu == 100
        await relay.authenticate(TEST_PSK)

        sync_res = await relay.sync_offline_queue()
        assert sync_res.cleared is True
        assert sync_res.clips[0].payload == raw_audio
        assert all(len(pkt) <= 97 for pkt in transport.data_notify_history)

        with pytest.raises(AttMtuExceededError):
            await transport.write_control(b"B" * 98)
        with pytest.raises(AttMtuTooSmallError):
            await transport.exchange_mtu(99)

    asyncio.run(scenario())


def test_recovery_mode_aborts_auth_and_queue_and_alerts_hub() -> None:
    """挂件处于恢复模式时立即切 RECOVERY_ALERT、向中枢告警且严禁后续认证与拉取。"""

    async def scenario() -> None:
        transport = InMemoryGattTransport()
        peripheral = VirtualBbpBlePeripheral(transport, device_id="bb-rec-01", psk=TEST_PSK)
        peripheral.add_offline_segment(
            VirtualOfflineSegment(segment_id=1, data=build_synthetic_lc3_frames(2))
        )
        peripheral.set_recovery_mode(True)
        hub = InMemoryBbpLiteHubStub()
        relay = CompanionRelay(gatt=transport, hub_relay=hub, device_id="bb-rec-01")

        with pytest.raises(RecoveryModeError):
            await relay.connect_and_probe()
        assert relay.state == RelayState.RECOVERY_ALERT
        assert len(hub.recovery_alerts) == 1
        assert hub.recovery_alerts[0]["node_id"] == "bb-rec-01"

        forbidden = [
            w
            for w in transport.control_write_history
            if decode_ble_frame(w).frame_type
            in (BbpBleFrameType.AUTH_CHALLENGE, BbpBleFrameType.QUEUE_ACK)
        ]
        assert forbidden == []

        with pytest.raises(RecoveryModeError):
            await relay.authenticate(TEST_PSK)
        with pytest.raises(RecoveryModeError):
            await relay.sync_offline_queue()

    asyncio.run(scenario())
