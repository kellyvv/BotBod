"""BotBod 自主蓝牙会话载荷密封模块（``bb-ble-seal-v1``，零三方依赖）。

纯 Python 3.12 标准库实现，严格对齐 ``spec/bbp-ble/v1/README.md`` 与
``spec/test-vectors/vectors/bbp_ble_frames.json``：
1. 每会话独立密钥派生（混入双端握手随机数，根除跨会话密钥/随机数复用）：
   ``info = b"bb-ble-seal-v1:" + challenge + device_nonce + companion_nonce + device_id``，
   ``HKDF-SHA256(salt=b"botbod-ble-seal-v1-salt", ikm=psk, info=info, length=64)`` -> 密钥对；
2. 12 字节随机数向量 IV：``direction_4b (uint32 BE) || seq_u64_be (uint64 BE)``；
3. 关联认证数据 AAD：``device_id.encode("utf-8") + b":" + header_4b``；
4. 算法：纯标准库 Encrypt-then-MAC（``HMAC-SHA256-CTR`` 流加密 + ``HMAC-SHA256-128`` 认证标签），
   防重放、防错序、防跨设备篡改，且与嵌入式 C99 固件零三方库逐字节互通。
"""

from __future__ import annotations

import hashlib
import hmac
import struct

from .auth import hkdf_sha256
from .constants import (
    BBP_BLE_AUTH_CHALLENGE_LEN,
    BBP_BLE_AUTH_NONCE_LEN,
    BBP_BLE_AUTH_PSK_LEN,
    BBP_BLE_HEADER_LEN,
    BBP_BLE_MAX_PAYLOAD_BYTES,
    BBP_BLE_SEAL_COMBINED_KEY_LEN,
    BBP_BLE_SEAL_INFO_PREFIX,
    BBP_BLE_SEAL_KEY_LEN,
    BBP_BLE_SEAL_SALT,
    BBP_BLE_SEAL_STREAM_LABEL,
    BBP_BLE_SEAL_TAG_LABEL,
    BBP_BLE_SEAL_TAG_LEN,
    BbpBleFlags,
    BbpBleFrameType,
)
from .exceptions import SessionSealError
from .framing import BbpBleFrame, decode_ble_frame, encode_ble_frame, encode_ble_header


def derive_seal_keys(
    psk: bytes,
    *,
    challenge: bytes,
    device_nonce: bytes,
    companion_nonce: bytes,
    device_id: str,
) -> tuple[bytes, bytes]:
    """基于预共享主密钥与双端握手随机材料派生独立的 ``(enc_key, mac_key)``（各 32 字节）。"""
    if len(psk) != BBP_BLE_AUTH_PSK_LEN:
        raise ValueError(f"预共享密钥 psk 必须为 {BBP_BLE_AUTH_PSK_LEN} 字节，实际 {len(psk)}")
    if len(challenge) != BBP_BLE_AUTH_CHALLENGE_LEN:
        raise ValueError(
            f"challenge 必须为 {BBP_BLE_AUTH_CHALLENGE_LEN} 字节，实际 {len(challenge)}"
        )
    if len(device_nonce) != BBP_BLE_AUTH_NONCE_LEN:
        raise ValueError(
            f"device_nonce 必须为 {BBP_BLE_AUTH_NONCE_LEN} 字节，实际 {len(device_nonce)}"
        )
    if len(companion_nonce) != BBP_BLE_AUTH_NONCE_LEN:
        raise ValueError(
            f"companion_nonce 必须为 {BBP_BLE_AUTH_NONCE_LEN} 字节，实际 {len(companion_nonce)}"
        )
    if not device_id:
        raise ValueError("device_id 不能为空")

    info = (
        BBP_BLE_SEAL_INFO_PREFIX
        + challenge
        + device_nonce
        + companion_nonce
        + device_id.encode("utf-8")
    )
    material = hkdf_sha256(BBP_BLE_SEAL_SALT, psk, info, BBP_BLE_SEAL_COMBINED_KEY_LEN)
    return material[:BBP_BLE_SEAL_KEY_LEN], material[BBP_BLE_SEAL_KEY_LEN:]


def derive_seal_key(
    psk: bytes,
    *,
    challenge: bytes,
    device_nonce: bytes,
    companion_nonce: bytes,
    device_id: str,
) -> bytes:
    """派生 64 字节合并会话密钥（``enc_key || mac_key``）。"""
    enc_key, mac_key = derive_seal_keys(
        psk,
        challenge=challenge,
        device_nonce=device_nonce,
        companion_nonce=companion_nonce,
        device_id=device_id,
    )
    return enc_key + mac_key


def _split_seal_keys(seal_key: bytes | tuple[bytes, bytes]) -> tuple[bytes, bytes]:
    if isinstance(seal_key, tuple):
        if len(seal_key) != 2:
            raise SessionSealError("密钥元组必须为 (enc_key, mac_key)")
        enc_key, mac_key = seal_key
        if len(enc_key) != BBP_BLE_SEAL_KEY_LEN or len(mac_key) != BBP_BLE_SEAL_KEY_LEN:
            raise SessionSealError("enc_key 与 mac_key 长度均必须为 32 字节")
        return enc_key, mac_key
    if len(seal_key) != BBP_BLE_SEAL_COMBINED_KEY_LEN:
        raise SessionSealError("合并会话密钥长度必须为 64 字节（enc_key || mac_key）")
    return seal_key[:BBP_BLE_SEAL_KEY_LEN], seal_key[BBP_BLE_SEAL_KEY_LEN:]


def build_seal_iv(direction: int, seq: int) -> bytes:
    """构造 12 字节固定格式随机数向量 ``direction_4b || seq_u64_be``。"""
    if not 0 <= direction <= 0xFFFFFFFF:
        raise ValueError(f"direction 超出 uint32 范围: {direction}")
    if not 0 <= seq <= 0xFFFFFFFFFFFFFFFF:
        raise ValueError(f"seq 超出 uint64 范围: {seq}")
    return direction.to_bytes(4, "big") + seq.to_bytes(8, "big")


def build_seal_aad(device_id: str, header: bytes) -> bytes:
    """构造关联认证数据 AAD：绑定 ``device_id`` 与 4 字节空口帧头。"""
    if not device_id:
        raise ValueError("device_id 不能为空")
    if len(header) != BBP_BLE_HEADER_LEN:
        raise ValueError(f"帧头长度必须为 {BBP_BLE_HEADER_LEN} 字节，实际 {len(header)}")
    return device_id.encode("utf-8") + b":" + header


def _generate_keystream(enc_key: bytes, iv: bytes, length: int) -> bytes:
    out = bytearray()
    block_idx = 0
    prefix = BBP_BLE_SEAL_STREAM_LABEL + iv
    while len(out) < length:
        out.extend(
            hmac.new(
                enc_key,
                prefix + struct.pack(">I", block_idx),
                hashlib.sha256,
            ).digest()
        )
        block_idx += 1
    return bytes(out[:length])


def _compute_auth_tag(mac_key: bytes, iv: bytes, aad: bytes, ciphertext: bytes) -> bytes:
    msg = (
        BBP_BLE_SEAL_TAG_LABEL
        + iv
        + struct.pack(">I", len(aad))
        + aad
        + struct.pack(">I", len(ciphertext))
        + ciphertext
    )
    return hmac.new(mac_key, msg, hashlib.sha256).digest()[:BBP_BLE_SEAL_TAG_LEN]


def seal_frame_payload(
    seal_key: bytes | tuple[bytes, bytes],
    *,
    device_id: str,
    header: bytes,
    direction: int,
    seq: int,
    plaintext: bytes,
) -> bytes:
    """使用零三方依赖 Encrypt-then-MAC 密封单帧载荷，返回 ``ciphertext || tag(16B)``。"""
    enc_key, mac_key = _split_seal_keys(seal_key)
    iv = build_seal_iv(direction, seq)
    aad = build_seal_aad(device_id, header)
    ks = _generate_keystream(enc_key, iv, len(plaintext))
    ciphertext = bytes(a ^ b for a, b in zip(plaintext, ks, strict=True))
    tag = _compute_auth_tag(mac_key, iv, aad, ciphertext)
    return ciphertext + tag


def unseal_frame_payload(
    seal_key: bytes | tuple[bytes, bytes],
    *,
    device_id: str,
    header: bytes,
    direction: int,
    seq: int,
    ciphertext: bytes,
) -> bytes:
    """先恒定时间验签再解密载荷；任何篡改、跨设备或错序均抛出 ``SessionSealError``。"""
    enc_key, mac_key = _split_seal_keys(seal_key)
    if len(ciphertext) < BBP_BLE_SEAL_TAG_LEN:
        raise SessionSealError("密文长度不足 16 字节认证标签")
    iv = build_seal_iv(direction, seq)
    aad = build_seal_aad(device_id, header)
    ct_body = ciphertext[:-BBP_BLE_SEAL_TAG_LEN]
    got_tag = ciphertext[-BBP_BLE_SEAL_TAG_LEN:]
    want_tag = _compute_auth_tag(mac_key, iv, aad, ct_body)
    if not hmac.compare_digest(got_tag, want_tag):
        raise SessionSealError("bb-ble-seal-v1 Encrypt-then-MAC 认证标签校验失败")
    ks = _generate_keystream(enc_key, iv, len(ct_body))
    return bytes(a ^ b for a, b in zip(ct_body, ks, strict=True))


class BleSessionSealer:
    """有状态单调递增序号防重放会话密封器（绑定本轮握手随机材料）。"""

    def __init__(
        self,
        *,
        psk: bytes,
        device_id: str,
        challenge: bytes,
        device_nonce: bytes,
        companion_nonce: bytes,
        tx_direction: int,
        rx_direction: int,
    ) -> None:
        if tx_direction == rx_direction:
            raise ValueError("发送与接收方向码不得相同，防止 IV 复用")
        self.device_id = device_id
        self.enc_key, self.mac_key = derive_seal_keys(
            psk,
            challenge=challenge,
            device_nonce=device_nonce,
            companion_nonce=companion_nonce,
            device_id=device_id,
        )
        self.seal_key = self.enc_key + self.mac_key
        self.tx_direction = tx_direction
        self.rx_direction = rx_direction
        self._tx_seq = 0
        self._rx_seq = 0

    @property
    def next_tx_seq(self) -> int:
        return self._tx_seq

    @property
    def expected_rx_seq(self) -> int:
        return self._rx_seq

    def seal_frame(
        self,
        frame_type: BbpBleFrameType,
        plaintext: bytes,
        *,
        flags: BbpBleFlags = BbpBleFlags.NONE,
    ) -> tuple[int, bytes]:
        """加密并封装为带 ``ENCRYPTED`` 标志的完整 BBP-BLE/1.0 帧，返回 ``(seq, raw_frame)``。"""
        sealed_flags = flags | BbpBleFlags.ENCRYPTED
        header = encode_ble_header(frame_type, sealed_flags)
        seq = self._tx_seq
        ct = seal_frame_payload(
            (self.enc_key, self.mac_key),
            device_id=self.device_id,
            header=header,
            direction=self.tx_direction,
            seq=seq,
            plaintext=plaintext,
        )
        if len(ct) > BBP_BLE_MAX_PAYLOAD_BYTES:
            raise SessionSealError(
                f"加密后载荷长度 {len(ct)} 超过单包上限 {BBP_BLE_MAX_PAYLOAD_BYTES} 字节"
            )
        self._tx_seq += 1
        return seq, encode_ble_frame(frame_type, ct, flags=sealed_flags)

    def seal_raw_frame(self, raw_plain_frame: bytes) -> tuple[int, bytes]:
        """将已编码的未加密完整 BBP-BLE/1.0 帧转换为带 ``ENCRYPTED`` 的密封帧。"""
        frame = decode_ble_frame(raw_plain_frame)
        if frame.flags & BbpBleFlags.ENCRYPTED:
            raise SessionSealError("禁止对已加密帧执行重复密封")
        return self.seal_frame(frame.frame_type, frame.payload, flags=frame.flags)

    def unseal_frame(
        self,
        raw_frame: bytes,
        *,
        seq: int | None = None,
    ) -> BbpBleFrame:
        """验证 ``ENCRYPTED`` 标志、防重放单调序号并解密，返回明文载荷帧视图。"""
        frame = decode_ble_frame(raw_frame)
        if not (frame.flags & BbpBleFlags.ENCRYPTED):
            raise SessionSealError("加密会话禁止接收未置位 ENCRYPTED 标志的明文帧")
        use_seq = self._rx_seq if seq is None else seq
        if use_seq < self._rx_seq:
            raise SessionSealError(
                f"检测到重放或乱序帧：收到 seq={use_seq}，期望 >= {self._rx_seq}"
            )
        plaintext = unseal_frame_payload(
            (self.enc_key, self.mac_key),
            device_id=self.device_id,
            header=frame.header_bytes,
            direction=self.rx_direction,
            seq=use_seq,
            ciphertext=frame.payload,
        )
        self._rx_seq = use_seq + 1
        return BbpBleFrame(
            version=frame.version,
            frame_type=frame.frame_type,
            flags=frame.flags & ~BbpBleFlags.ENCRYPTED,
            payload=plaintext,
        )
