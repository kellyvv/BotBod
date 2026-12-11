"""Link v5 BLE 0xFE 分包、P-256 ECDH/HKDF/AES-GCM 黄金向量与离线配对落盘测试。"""

from __future__ import annotations

import json
import stat
import struct
from pathlib import Path

import pytest
from botbod_adapter_muse_gadget.errors import MusePairingError
from botbod_adapter_muse_gadget.pairing.ble_framing import BleFramingAssembler, ble_chunk_payload
from botbod_adapter_muse_gadget.pairing.cli import main as pair_cli_main
from botbod_adapter_muse_gadget.pairing.crypto import (
    LinkV5PairingCrypto,
    b64url_decode,
    b64url_encode,
)
from botbod_adapter_muse_gadget.pairing.server_protocol import (
    LinkV5DeviceIdentity,
    LinkV5PairingServerProtocol,
)
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# 对拍 PairingCryptoTest.kt 公开黄金夹具向量
_GOLDEN_MOBILE_PUB = (
    "BGsX0fLhLEJH-Lzm5WOkQPJ3A32BLeszoPShOUXYmMKWT-NC4v4af5uO5-tKfA-eFivOM1drMV7Oy7ZAaDe_UfU"
)
_GOLDEN_DEVICE_PUB = (
    "BHzyexiNA09-ilI4AwS1GsPAiWnid_IbNaYLSPxHZpl4B3dVENuO0EApPZrGn3Qw27p9reY86YIpngS3nSJ4c9E"
)
_GOLDEN_MOBILE_NONCE = "AAECAwQFBgcICQoLDA0ODw"
_GOLDEN_DEVICE_NONCE = bytes(range(16, 32))


def _golden_device_key() -> ec.EllipticCurvePrivateKey:
    return ec.derive_private_key(2, ec.SECP256R1())


def _golden_hello(policy: str = "confirm_app") -> dict[str, object]:
    return {
        "action": "pairing_client_hello",
        "version": 5,
        "pairing_auth": "none",
        "pairing_policy": policy,
        "mobile_pub": _GOLDEN_MOBILE_PUB,
        "mobile_nonce": _GOLDEN_MOBILE_NONCE,
    }


def _golden_finished() -> dict[str, object]:
    return {
        "action": "pairing_encrypted",
        "session_id": "z0eNLGw5mczvD4a1F2ubSQ",
        "counter": "0",
        "ciphertext": "uwNX3KEkix5T6nWce3s2SKPPh-5E31x-UIHFSK6MpMUg562B",
        "tag": "zT4kU6XK-rM7rvt3VEITLg",
    }


def test_ble_framing_boundary_sizes_out_of_order_and_changed_total() -> None:
    """完整对拍 BleFramingTest.kt：0..8192B 往返、乱序恢复与变 total 防拼接。"""
    for size in (0, 1, 16, 17, 18, 19, 20, 156, 157, 158, 511, 512, 8192):
        original = bytes((i * 31) & 0xFF for i in range(size))
        packets = ble_chunk_payload(original, 517)
        assert all(len(p) <= 160 for p in packets)
        asm = BleFramingAssembler()
        result: bytes | None = None
        for pkt in packets:
            out = asm.feed(pkt)
            if out is not None:
                result = out
        assert result == original

    # 乱序后新零包恢复
    payload = bytes(i & 0xFF for i in range(512))
    packets_23 = ble_chunk_payload(payload, 23)
    asm2 = BleFramingAssembler()
    assert asm2.feed(packets_23[0]) is None
    assert asm2.feed(packets_23[2]) is None
    recovered: bytes | None = None
    for pkt in packets_23:
        out = asm2.feed(pkt)
        if out is not None:
            recovered = out
    assert recovered == payload

    # 变 total 不可拼接，短非 0xFE 帧直返
    asm3 = BleFramingAssembler()
    assert asm3.feed(bytes((0xFE, 0, 2, 1))) is None
    assert asm3.feed(bytes((0xFE, 1, 3, 2))) is None
    assert asm3.feed(bytes((9,))) == bytes((9,))


def test_pairing_crypto_confirm_app_matches_golden_and_direction_keys() -> None:
    """逐比特对拍 PairingCryptoTest.kt confirm_app 黄金向量与双向派生密钥。"""
    clock = [0]
    crypto = LinkV5PairingCrypto(
        "hatch-link:02:00:00:00:00:01",
        "homelink-000001",
        "02:00:00:00:00:01",
        require_press=False,
        now_ms=lambda: clock[0],
        key_factory=_golden_device_key,
        nonce_factory=lambda: _GOLDEN_DEVICE_NONCE,
    )
    ready = crypto.hello(_golden_hello("confirm_app"))
    assert ready["device_pub"] == _GOLDEN_DEVICE_PUB
    assert ready["transcript_hash"] == "18Rs196tzddPGuj18pZ8rWObWYpwoDUIwocjnUASj_0"
    assert ready["session_id"] == "z0eNLGw5mczvD4a1F2ubSQ"

    assert crypto.confirm(crypto.decrypt(_golden_finished())) is True
    assert crypto.confirmed is True

    # 用独立黄金 tx 密钥解密设备发出的第一条加密消息
    sealed = crypto.encrypt({"status": "pairing_confirmed"})
    assert sealed is not None
    tx_key = bytes.fromhex("9abb2954b05e2f5f7112e9bfd41fd970602e27ed07453c1cff51f575de5d0b4e")
    plain_d2m = AESGCM(tx_key).decrypt(
        b"\x01\x00\x00\x00" + struct.pack(">Q", 0),
        b64url_decode(sealed["ciphertext"]) + b64url_decode(sealed["tag"]),
        b"hatch-link ble setup v1|z0eNLGw5mczvD4a1F2ubSQ|d2m|0",
    )
    assert json.loads(plain_d2m.decode("utf-8"))["status"] == "pairing_confirmed"

    # 用独立黄金 rx 密钥加密 counter=1 指令给设备解密
    rx_key = bytes.fromhex("ee25e7f1eb3c05cc8465634e5f634deed858862b1c4c35fa434dc926f7facaeb")
    ct_m2d = AESGCM(rx_key).encrypt(
        b"\x00\x00\x00\x00" + struct.pack(">Q", 1),
        b'{"action":"wifi_scan"}',
        b"hatch-link ble setup v1|z0eNLGw5mczvD4a1F2ubSQ|m2d|1",
    )
    env_next = {
        "action": "pairing_encrypted",
        "session_id": "z0eNLGw5mczvD4a1F2ubSQ",
        "counter": "1",
        "ciphertext": b64url_encode(ct_m2d[:-16]),
        "tag": b64url_encode(ct_m2d[-16:]),
    }
    assert crypto.decrypt(env_next)["action"] == "wifi_scan"


def test_pairing_crypto_confirm_press_replay_and_deadlines() -> None:
    """逐比特对拍 confirm_press 黄金向量、重放篡改销毁会话及 60s/120s 截止期。"""
    clock = [0]
    crypto = LinkV5PairingCrypto(
        "hatch-link:02:00:00:00:00:01",
        "homelink-000001",
        "02:00:00:00:00:01",
        require_press=True,
        now_ms=lambda: clock[0],
        key_factory=_golden_device_key,
        nonce_factory=lambda: _GOLDEN_DEVICE_NONCE,
    )
    hello_press = _golden_hello("confirm_press")
    ready = crypto.hello(hello_press)
    assert ready["transcript_hash"] == "4JPG41T-py33iUwUikEuwGB9fRWtuCVZ487wR9rmf_0"
    assert ready["session_id"] == "9ZhHd6Rbkqedw5ffaHFDBA"
    assert crypto.confirm_press() is False

    first = {
        "action": "pairing_encrypted",
        "session_id": ready["session_id"],
        "counter": "0",
        "ciphertext": "LO2pD7qlezotlO0Ouabt8DJxV9hOKXgbwZIOrDoxNh-MouF8",
        "tag": "WLUUWnL6UoWRaJ5Wd5jXhw",
    }
    assert crypto.confirm(crypto.decrypt(first)) is True
    assert crypto.confirmed is False
    assert crypto.confirm_press() is True
    assert crypto.confirmed is True
    assert crypto.confirm_press() is False

    # 超时 60_001ms 按键失效
    crypto.hello(hello_press)
    assert crypto.confirm(crypto.decrypt(first)) is True
    clock[0] = 60_001
    assert crypto.confirm_press() is False
    assert crypto.confirmed is False

    # 重放与篡改计数器销毁会话 + 版本号 5.1 拒绝 + 120_001ms 会话过期
    for tamper in (False, True):
        clock[0] = 0
        c2 = LinkV5PairingCrypto(
            "hatch-link:02:00:00:00:00:01",
            "homelink-000001",
            "02:00:00:00:00:01",
            require_press=False,
            now_ms=lambda: clock[0],
            key_factory=_golden_device_key,
            nonce_factory=lambda: _GOLDEN_DEVICE_NONCE,
        )
        c2.hello(_golden_hello())
        assert c2.confirm(c2.decrypt(_golden_finished())) is True
        bad = dict(_golden_finished())
        if tamper:
            bad["counter"] = "1"
        with pytest.raises(MusePairingError):
            c2.decrypt(bad)
        assert c2.confirmed is False
        assert c2.encrypt({}) is None

    clock[0] = 0
    c3 = LinkV5PairingCrypto(
        "hatch-link:02:00:00:00:00:01",
        "homelink-000001",
        "02:00:00:00:00:01",
        now_ms=lambda: clock[0],
        key_factory=_golden_device_key,
        nonce_factory=lambda: _GOLDEN_DEVICE_NONCE,
    )
    c3.hello(_golden_hello())
    assert c3.confirm({"action": "pairing_client_finished"}) is False
    c3.hello(_golden_hello())
    clock[0] = 60_001
    with pytest.raises(MusePairingError):
        c3.decrypt(_golden_finished())
    clock[0] = 0
    c3.hello(_golden_hello())
    assert c3.confirm(c3.decrypt(_golden_finished())) is True
    clock[0] = 120_001
    assert c3.confirmed is False
    assert c3.encrypt({}) is None
    bad_ver = dict(_golden_hello())
    bad_ver["version"] = 5.1
    with pytest.raises(MusePairingError):
        c3.hello(bad_ver)


@pytest.mark.asyncio
async def test_server_protocol_end_to_end_offline_provisioning_and_cli_identity(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """全离线模拟手机 App 完成 Link v5 配对并 0600 原子落盘 credentials.json。"""
    out_file = tmp_path / "paired" / "credentials.json"
    identity = LinkV5DeviceIdentity(
        mac="02:00:00:00:00:01",
        node_id="homelink-000001",
        device_id="hatch-link:02:00:00:00:00:01",
        ble_name="MuseGadget000001",
    )
    crypto = LinkV5PairingCrypto(
        identity.device_id,
        identity.node_id,
        identity.mac,
        key_factory=_golden_device_key,
        nonce_factory=lambda: _GOLDEN_DEVICE_NONCE,
    )
    proto = LinkV5PairingServerProtocol(
        identity=identity,
        output_path=out_file,
        verifier=lambda creds: creds.access_token == "paired_acc_ok",
        crypto=crypto,
    )

    def _reasm(chunks: list[bytes]) -> list[dict[str, object]]:
        asm = BleFramingAssembler()
        msgs: list[dict[str, object]] = []
        for pkt in chunks:
            raw = asm.feed(pkt)
            if raw is not None:
                msgs.append(json.loads(raw.decode("utf-8")))
        return msgs

    async def _send_cmd(obj: dict[str, object]) -> list[dict[str, object]]:
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        out_chunks: list[bytes] = []
        for pkt in ble_chunk_payload(raw, 185):
            out_chunks.extend(await proto.handle_rx_packet(pkt))
        return _reasm(out_chunks)

    # 1. get_device_info
    info_msgs = await _send_cmd({"action": "get_device_info"})
    assert info_msgs[0]["type"] == "device_info"
    assert info_msgs[0]["pairing_protocol"] == 5

    # 2. pairing_client_hello
    ready_msgs = await _send_cmd(_golden_hello("confirm_app"))
    assert ready_msgs[0]["type"] == "pairing_ready"
    sid = str(ready_msgs[0]["session_id"])

    # 3. pairing_client_finished
    fin_msgs = await _send_cmd(_golden_finished())
    assert fin_msgs[0]["type"] == "pairing_encrypted"

    # 4. 加密发送 provision_v2（counter=1）
    rx_key = bytes.fromhex("ee25e7f1eb3c05cc8465634e5f634deed858862b1c4c35fa434dc926f7facaeb")
    prov_plain = json.dumps(
        {
            "action": "provision_v2",
            "token_type": "device",
            "access_token": "paired_acc_ok",
            "refresh_token": "hatch_refresh:paired_ref_ok",
        },
        separators=(",", ":"),
    ).encode("utf-8")
    ct = AESGCM(rx_key).encrypt(
        b"\x00\x00\x00\x00" + struct.pack(">Q", 1),
        prov_plain,
        f"hatch-link ble setup v1|{sid}|m2d|1".encode(),
    )
    prov_msgs = await _send_cmd(
        {
            "action": "pairing_encrypted",
            "session_id": sid,
            "counter": "1",
            "ciphertext": b64url_encode(ct[:-16]),
            "tag": b64url_encode(ct[-16:]),
        }
    )
    assert len(prov_msgs) == 3  # wifi_connecting, wifi_connected, auth_ok
    assert proto.completed is True
    assert out_file.is_file()
    assert stat.S_IMODE(out_file.stat().st_mode) == 0o600
    saved = json.loads(out_file.read_text(encoding="utf-8"))
    assert saved["access_token"] == "paired_acc_ok"
    assert saved["refresh_token"] == "hatch_refresh:paired_ref_ok"
    assert saved["node_id"] == "homelink-000001"

    # 5. CLI --print-identity 验证
    rc = pair_cli_main(["--print-identity", "--output", str(out_file)])
    assert rc == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["node_id"].startswith("homelink-")
    assert printed["pairing_policy"] == "confirm_app"
