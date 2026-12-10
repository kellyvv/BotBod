"""BBP-BLE/1.0 帧、双向设备证明（bb-ble-auth-v1）与会话密封（bb-ble-seal-v1）向量对拍与安全测试。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from botbod_companion import (
    BBP_BLE_ADV_PREFIX,
    BBP_BLE_CONSOLE_UUID,
    BBP_BLE_CONTROL_UUID,
    BBP_BLE_DATA_UUID,
    BBP_BLE_SEAL_DIR_COMPANION_TO_PENDANT,
    BBP_BLE_SEAL_DIR_PENDANT_TO_COMPANION,
    BBP_BLE_SERVICE_UUID,
    AuthHandshakeState,
    AuthRejectedError,
    AuthVerificationError,
    BbpBleFlags,
    BbpBleFrameType,
    BleAuthSession,
    BleSessionSealer,
    CompanionRelay,
    GattDisconnectedError,
    InMemoryBbpLiteHubStub,
    InMemoryGattTransport,
    ProtocolFramingError,
    PskNotProvisionedError,
    SessionSealError,
    StatusPayload,
    VirtualBbpBlePeripheral,
    build_seal_iv,
    compute_auth_proof,
    decode_ble_frame,
    decode_ble_frame_metadata,
    derive_auth_key,
    derive_seal_key,
    derive_seal_keys,
    encode_ble_frame,
    perform_ble_auth,
    seal_frame_payload,
    unseal_frame_payload,
    verify_auth_proof,
)


def test_bbp_ble_gatt_and_frame_vectors_byte_exact(bbp_ble_vectors: dict[str, Any]) -> None:
    """逐字节对拍 spec/test-vectors/vectors/bbp_ble_frames.json 中的 GATT 与全部正负帧向量。"""
    gatt = bbp_ble_vectors["gatt"]
    assert BBP_BLE_ADV_PREFIX == gatt["adv_prefix"]
    assert BBP_BLE_SERVICE_UUID == gatt["service_uuid"]
    assert BBP_BLE_CONTROL_UUID == gatt["control_uuid"]
    assert BBP_BLE_DATA_UUID == gatt["data_uuid"]
    assert BBP_BLE_CONSOLE_UUID == gatt["console_uuid"]

    for item in bbp_ble_vectors["frames"]["valid"]:
        raw = bytes.fromhex(item["raw_hex"])
        meta = decode_ble_frame_metadata(raw)
        assert meta == item["decoded"], f"合法帧向量 {item['name']} 解码失配"

        frame = decode_ble_frame(raw)
        reencoded = encode_ble_frame(frame.frame_type, frame.payload, flags=frame.flags)
        assert reencoded == raw

    for bad in bbp_ble_vectors["frames"]["invalid_hex"]:
        with pytest.raises(ProtocolFramingError):
            decode_ble_frame(bytes.fromhex(bad["raw_hex"]))


def test_bb_ble_auth_v1_vector_byte_exact(bbp_ble_vectors: dict[str, Any]) -> None:
    """逐字节对拍 bb-ble-auth-v1 HKDF-SHA256 与 HMAC-SHA256 身份证明向量。"""
    vec = bbp_ble_vectors["auth_v1"]
    psk = bytes.fromhex(vec["psk_hex"])
    challenge = bytes.fromhex(vec["challenge_hex"])
    nonce = bytes.fromhex(vec["nonce_hex"])
    device_id = vec["device_id"]

    auth_key = derive_auth_key(psk)
    assert auth_key.hex() == vec["auth_key_hex"]

    proof = compute_auth_proof(auth_key, challenge, device_id, nonce)
    assert proof.hex() == vec["proof_hex"]
    assert verify_auth_proof(auth_key, challenge, device_id, nonce, proof) is True

    tampered = proof[:-1] + bytes([proof[-1] ^ 0x01])
    assert verify_auth_proof(auth_key, challenge, device_id, nonce, tampered) is False
    assert verify_auth_proof(auth_key, challenge, "bb-pendant-other", nonce, proof) is False


def test_bb_ble_seal_v1_vector_byte_exact_and_anti_replay(bbp_ble_vectors: dict[str, Any]) -> None:
    """逐字节对拍 bb-ble-seal-v1 零三方依赖 Encrypt-then-MAC 向量，并验证防跨会话复用与防重放。"""
    vec = bbp_ble_vectors["seal_v1"]
    psk = bytes.fromhex(vec["psk_hex"])
    device_id = vec["device_id"]
    challenge = bytes.fromhex(vec["challenge_hex"])
    device_nonce = bytes.fromhex(vec["device_nonce_hex"])
    companion_nonce = bytes.fromhex(vec["companion_nonce_hex"])
    direction = vec["direction"]
    seq = vec["seq"]
    header = bytes.fromhex(vec["header_hex"])
    plaintext = bytes.fromhex(vec["plaintext_hex"])

    enc_key, mac_key = derive_seal_keys(
        psk,
        challenge=challenge,
        device_nonce=device_nonce,
        companion_nonce=companion_nonce,
        device_id=device_id,
    )
    assert enc_key.hex() == vec["enc_key_hex"]
    assert mac_key.hex() == vec["mac_key_hex"]
    seal_key = derive_seal_key(
        psk,
        challenge=challenge,
        device_nonce=device_nonce,
        companion_nonce=companion_nonce,
        device_id=device_id,
    )
    assert seal_key == enc_key + mac_key

    iv = build_seal_iv(direction, seq)
    assert iv.hex() == vec["iv_hex"]

    ciphertext = seal_frame_payload(
        seal_key,
        device_id=device_id,
        header=header,
        direction=direction,
        seq=seq,
        plaintext=plaintext,
    )
    assert ciphertext.hex() == vec["ciphertext_hex"]

    decrypted = unseal_frame_payload(
        seal_key,
        device_id=device_id,
        header=header,
        direction=direction,
        seq=seq,
        ciphertext=ciphertext,
    )
    assert decrypted == plaintext

    # 篡改密文、跨设备 device_id、篡改帧头 AAD 或错序号均必须抛出 SessionSealError
    with pytest.raises(SessionSealError):
        unseal_frame_payload(
            seal_key,
            device_id=device_id,
            header=header,
            direction=direction,
            seq=seq,
            ciphertext=ciphertext[:-1] + bytes([ciphertext[-1] ^ 0x80]),
        )
    with pytest.raises(SessionSealError):
        unseal_frame_payload(
            seal_key,
            device_id="bb-pendant-evil",
            header=header,
            direction=direction,
            seq=seq,
            ciphertext=ciphertext,
        )
    with pytest.raises(SessionSealError):
        unseal_frame_payload(
            seal_key,
            device_id=device_id,
            header=bytes.fromhex("42421703"),
            direction=direction,
            seq=seq,
            ciphertext=ciphertext,
        )
    with pytest.raises(SessionSealError):
        unseal_frame_payload(
            seal_key,
            device_id=device_id,
            header=header,
            direction=direction,
            seq=seq + 1,
            ciphertext=ciphertext,
        )

    # 验证有状态 BleSessionSealer 单调序号防重放、拒绝明文帧与跨会话密钥唯一性
    tx = BleSessionSealer(
        psk=psk,
        device_id=device_id,
        challenge=challenge,
        device_nonce=device_nonce,
        companion_nonce=companion_nonce,
        tx_direction=BBP_BLE_SEAL_DIR_COMPANION_TO_PENDANT,
        rx_direction=BBP_BLE_SEAL_DIR_PENDANT_TO_COMPANION,
    )
    rx = BleSessionSealer(
        psk=psk,
        device_id=device_id,
        challenge=challenge,
        device_nonce=device_nonce,
        companion_nonce=companion_nonce,
        tx_direction=BBP_BLE_SEAL_DIR_PENDANT_TO_COMPANION,
        rx_direction=BBP_BLE_SEAL_DIR_COMPANION_TO_PENDANT,
    )
    seq0, raw0 = tx.seal_frame(BbpBleFrameType.PING, b"\x00\x00\x00\x01")
    assert seq0 == 0
    plain0 = rx.unseal_frame(raw0, seq=0)
    assert plain0.payload == b"\x00\x00\x00\x01"
    assert not (plain0.flags & BbpBleFlags.ENCRYPTED)

    # 重放 seq=0 必须被拒
    with pytest.raises(SessionSealError):
        rx.unseal_frame(raw0, seq=0)

    # 明文帧进入加密会话必须被拒
    with pytest.raises(SessionSealError):
        rx.unseal_frame(encode_ble_frame(BbpBleFrameType.PING, b""))

    # 跨会话对抗：同一 psk/device_id 重连换新握手随机数，seq=0 绝不复用密钥与密文且不能互解
    tx_session2 = BleSessionSealer(
        psk=psk,
        device_id=device_id,
        challenge=bytes.fromhex("b0b1b2b3b4b5b6b7b8b9babbbcbdbebf"),
        device_nonce=bytes.fromhex("2122232425262728"),
        companion_nonce=bytes.fromhex("3132333435363738"),
        tx_direction=BBP_BLE_SEAL_DIR_COMPANION_TO_PENDANT,
        rx_direction=BBP_BLE_SEAL_DIR_PENDANT_TO_COMPANION,
    )
    assert tx_session2.enc_key != tx.enc_key
    assert tx_session2.mac_key != tx.mac_key
    seq0_s2, raw0_s2 = tx_session2.seal_frame(BbpBleFrameType.PING, b"\x00\x00\x00\x01")
    assert seq0_s2 == 0
    assert raw0_s2 != raw0
    with pytest.raises(SessionSealError):
        rx.unseal_frame(raw0_s2, seq=1)


def test_bidirectional_auth_unlock_and_corrupted_proof_never_confirms() -> None:
    """验证双向认证解锁闭环，以及外设证明被篡改时绝不下发伴侣确认帧。"""
    psk = bytes.fromhex("22" * 32)

    async def scenario() -> None:
        # 1. 正常双向认证解锁并能发送加密控制帧
        t1 = InMemoryGattTransport()
        p1 = VirtualBbpBlePeripheral(t1, device_id="bb-auth-01", psk=psk, require_sealed=True)
        r1 = CompanionRelay(gatt=t1, hub_relay=InMemoryBbpLiteHubStub(), device_id="bb-auth-01")

        await r1.connect_and_probe()
        res = await r1.authenticate(psk)
        assert res.unlocked is True
        assert r1.authenticated is True
        assert p1.authenticated is True

        # 已解锁加密会话：发送密封 ping 帧必须被挂件解密并受理，且重连后会话密钥必然更新
        first_sealer = r1.sealer
        assert first_sealer is not None
        seq = await r1.write_sealed_control(BbpBleFrameType.PING, b"\x00\x00\x00\x09")
        assert seq == 0
        assert p1.received_sealed_frames == [b"\x00\x00\x00\x09"]
        # 消费密封 ping 对应的加密 status 回执
        ping_reply = await r1._next_control_event(timeout=0.5)
        assert isinstance(ping_reply, StatusPayload)

        # 验证认证后主路径发送的业务控制帧全部带 ENCRYPTED 加密标志，无明文泄漏
        await r1.query_offline_status()
        last_written = decode_ble_frame(t1.control_write_history[-1])
        assert bool(last_written.flags & BbpBleFlags.ENCRYPTED)

        # 验证认证后伴侣侧收到未加密明文业务帧立即抛出 SessionSealError
        await t1.notify_control(encode_ble_frame(BbpBleFrameType.GESTURE, b"\x01"))
        with pytest.raises(SessionSealError):
            await r1._next_rx_event(timeout=0.5)

        # 断开重连再次认证：派生出全新独立会话密钥，杜绝跨会话 Nonce 复用
        await r1.disconnect()
        await r1.connect_and_probe()
        res_reconn = await r1.authenticate(psk)
        assert res_reconn.unlocked is True
        assert r1.sealer is not None
        assert r1.sealer.enc_key != first_sealer.enc_key
        assert r1.sealer.mac_key != first_sealer.mac_key

        # 2. 挂件证明被篡改：立即拒绝解锁且严禁发送任何 AUTH_PROOF 确认帧
        t2 = InMemoryGattTransport()
        p2 = VirtualBbpBlePeripheral(t2, device_id="bb-auth-bad", psk=psk)
        p2.corrupt_next_proof = True
        r2 = CompanionRelay(gatt=t2, hub_relay=InMemoryBbpLiteHubStub(), device_id="bb-auth-bad")

        await r2.connect_and_probe()
        with pytest.raises(AuthVerificationError):
            await r2.authenticate(psk)
        assert r2.authenticated is False
        assert p2.authenticated is False
        confirm_writes = [
            w
            for w in t2.control_write_history
            if decode_ble_frame(w).frame_type == BbpBleFrameType.AUTH_PROOF
        ]
        assert confirm_writes == []

    asyncio.run(scenario())


def test_auth_busy_retry_not_provisioned_rejected_and_disconnect() -> None:
    """验证认证 BUSY 换新挑战重试、未配网 PSK、确认被拒与断连收敛 FAILED。"""
    psk = bytes.fromhex("33" * 32)

    async def scenario() -> None:
        # 1. BUSY 连续两次后自动换新 challenge 重试并解锁
        t1 = InMemoryGattTransport()
        p1 = VirtualBbpBlePeripheral(t1, device_id="bb-busy-01", psk=psk)
        p1.busy_challenges_remaining = 2
        r1 = CompanionRelay(gatt=t1, hub_relay=InMemoryBbpLiteHubStub(), device_id="bb-busy-01")
        await r1.connect_and_probe()
        res = await r1.authenticate(psk, busy_retry_delay_s=0.005)
        assert res.unlocked is True
        ch_writes = [
            decode_ble_frame(w).payload[:16]
            for w in t1.control_write_history
            if decode_ble_frame(w).frame_type == BbpBleFrameType.AUTH_CHALLENGE
        ]
        assert len(ch_writes) == 3
        assert len(set(ch_writes)) == 3

        # 2. 未配网 PSK 返回 PskNotProvisionedError
        t2 = InMemoryGattTransport()
        VirtualBbpBlePeripheral(t2, device_id="bb-nops-01", psk=None)
        r2 = CompanionRelay(gatt=t2, hub_relay=InMemoryBbpLiteHubStub(), device_id="bb-nops-01")
        await r2.connect_and_probe()
        with pytest.raises(PskNotProvisionedError):
            await r2.authenticate(psk)
        assert r2.authenticated is False

        # 3. 挂件拒绝伴侣确认返回 AuthRejectedError
        t3 = InMemoryGattTransport()
        p3 = VirtualBbpBlePeripheral(t3, device_id="bb-rej-01", psk=psk)
        p3.reject_next_companion_confirm = True
        r3 = CompanionRelay(gatt=t3, hub_relay=InMemoryBbpLiteHubStub(), device_id="bb-rej-01")
        await r3.connect_and_probe()
        with pytest.raises(AuthRejectedError):
            await r3.authenticate(psk)
        assert r3.authenticated is False

        # 4. 等待确认结果期间断连必须置 session.state = FAILED
        t4 = InMemoryGattTransport()
        p4 = VirtualBbpBlePeripheral(t4, device_id="bb-drop-01", psk=psk)
        r4 = CompanionRelay(gatt=t4, hub_relay=InMemoryBbpLiteHubStub(), device_id="bb-drop-01")
        await r4.connect_and_probe()
        orig_ctrl = p4.on_control_write

        async def drop_on_confirm(data: bytes) -> None:
            if decode_ble_frame(data).frame_type == BbpBleFrameType.AUTH_PROOF:
                asyncio.get_running_loop().call_soon(
                    lambda: asyncio.create_task(t4.inject_disconnect("确认等待期间断连"))
                )
                return
            await orig_ctrl(data)

        p4.on_control_write = drop_on_confirm  # type: ignore[method-assign]
        sess = BleAuthSession(psk=psk, device_id="bb-drop-01")
        with pytest.raises(GattDisconnectedError):
            await perform_ble_auth(
                write_control=t4.write_control,
                next_event=r4._next_control_event,
                psk=psk,
                device_id="bb-drop-01",
                session=sess,
            )
        assert sess.state == AuthHandshakeState.FAILED
        assert sess.unlocked is False

    asyncio.run(scenario())
