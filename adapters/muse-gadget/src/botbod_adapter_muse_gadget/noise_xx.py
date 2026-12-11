"""纯 Python + cryptography 实现 Noise_XX_25519_AESGCM_SHA256 握手与双向传输加密状态机。"""

from __future__ import annotations

import hashlib
import hmac
import struct

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from .errors import MuseProtocolError

PROTOCOL_NAME = b"Noise_XX_25519_AESGCM_SHA256"
MAX_NONCE = (1 << 64) - 1
AES_GCM_TAG_LEN = 16


def _sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _hmac_sha256(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.sha256).digest()


def _hkdf_2(chaining_key: bytes, input_key_material: bytes) -> tuple[bytes, bytes]:
    """Noise Protocol Revision 34 标准双输出 HKDF-SHA256。"""
    temp_key = _hmac_sha256(chaining_key, input_key_material)
    out1 = _hmac_sha256(temp_key, b"\x01")
    out2 = _hmac_sha256(temp_key, out1 + b"\x02")
    return out1, out2


def _x25519_raw_public(priv: X25519PrivateKey) -> bytes:
    return priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def _x25519_dh(priv: X25519PrivateKey, peer_pub_bytes: bytes) -> bytes:
    if len(peer_pub_bytes) != 32:
        raise MuseProtocolError("X25519 公钥长度必须为 32 字节")
    try:
        peer_pub = X25519PublicKey.from_public_bytes(peer_pub_bytes)
        return priv.exchange(peer_pub)
    except Exception as exc:  # noqa: BLE001
        raise MuseProtocolError(f"X25519 密钥交换失败: {exc}") from exc


def build_big_endian_nonce(nonce: int) -> bytes:
    """构造 12 字节 AES-GCM 随机数：4 字节全零前缀 + 8 字节大端无符号计数器。"""
    if nonce < 0 or nonce >= MAX_NONCE:
        raise MuseProtocolError("Noise Nonce 越界或已耗尽，必须重建会话")
    return b"\x00\x00\x00\x00" + struct.pack(">Q", nonce)


class NoiseCipherState:
    """Noise AES-256-GCM 对称加密状态机（强制大端 64 位 Nonce）。"""

    def __init__(self, key: bytes | None = None, nonce: int = 0) -> None:
        self._key: bytearray | None = None
        self._aead: AESGCM | None = None
        self._nonce: int = 0
        self._destroyed: bool = False
        if key is not None:
            self.initialize_key(key, nonce=nonce)

    @property
    def has_key(self) -> bool:
        return self._aead is not None and not self._destroyed

    @property
    def nonce(self) -> int:
        return self._nonce

    def initialize_key(self, key: bytes, *, nonce: int = 0) -> None:
        if len(key) != 32:
            raise MuseProtocolError("AES-256-GCM 密钥长度必须为 32 字节")
        if nonce < 0 or nonce >= MAX_NONCE:
            raise MuseProtocolError("初始 Nonce 超出合法范围")
        self._clear_key_buffer()
        self._key = bytearray(key)
        self._aead = AESGCM(bytes(self._key))
        self._nonce = nonce
        self._destroyed = False

    def set_nonce(self, nonce: int) -> None:
        if nonce < 0 or nonce >= MAX_NONCE:
            raise MuseProtocolError("Nonce 超出合法范围")
        self._nonce = nonce

    def encrypt_with_ad(self, ad: bytes, plaintext: bytes) -> bytes:
        if self._destroyed:
            raise MuseProtocolError("NoiseCipherState 已销毁")
        if self._aead is None:
            return plaintext
        iv = build_big_endian_nonce(self._nonce)
        ciphertext = self._aead.encrypt(iv, plaintext, ad)
        self._nonce += 1
        return ciphertext

    def decrypt_with_ad(self, ad: bytes, ciphertext: bytes) -> bytes:
        if self._destroyed:
            raise MuseProtocolError("NoiseCipherState 已销毁")
        if self._aead is None:
            return ciphertext
        if len(ciphertext) < AES_GCM_TAG_LEN:
            raise MuseProtocolError("AES-GCM 密文长度不足认证标签长度")
        iv = build_big_endian_nonce(self._nonce)
        try:
            plaintext = self._aead.decrypt(iv, ciphertext, ad)
        except InvalidTag as exc:
            raise MuseProtocolError("Noise AES-GCM 认证标签校验失败") from exc
        self._nonce += 1
        return plaintext

    def _clear_key_buffer(self) -> None:
        if self._key is not None:
            for idx in range(len(self._key)):
                self._key[idx] = 0
            self._key = None

    def destroy(self) -> None:
        self._clear_key_buffer()
        self._aead = None
        self._destroyed = True


class _SymmetricState:
    """Noise SymmetricState 内部状态转移实现。"""

    def __init__(self, protocol_name: bytes = PROTOCOL_NAME, prologue: bytes = b"") -> None:
        if len(protocol_name) <= 32:
            h = protocol_name.ljust(32, b"\x00")
        else:
            h = _sha256(protocol_name)
        self._ck = bytearray(h)
        self._h = bytearray(h)
        self._cipher = NoiseCipherState()
        self.mix_hash(prologue)

    def mix_hash(self, data: bytes) -> None:
        self._h = bytearray(_sha256(bytes(self._h) + data))

    def mix_key(self, ikm: bytes) -> None:
        ck, temp_k = _hkdf_2(bytes(self._ck), ikm)
        self._ck = bytearray(ck)
        self._cipher.initialize_key(temp_k, nonce=0)

    def encrypt_and_hash(self, plaintext: bytes) -> bytes:
        ciphertext = self._cipher.encrypt_with_ad(bytes(self._h), plaintext)
        self.mix_hash(ciphertext)
        return ciphertext

    def decrypt_and_hash(self, ciphertext: bytes) -> bytes:
        plaintext = self._cipher.decrypt_with_ad(bytes(self._h), ciphertext)
        self.mix_hash(ciphertext)
        return plaintext

    def split(self) -> tuple[NoiseCipherState, NoiseCipherState]:
        k1, k2 = _hkdf_2(bytes(self._ck), b"")
        return NoiseCipherState(k1, nonce=0), NoiseCipherState(k2, nonce=0)

    def destroy(self) -> None:
        for buf in (self._ck, self._h):
            for idx in range(len(buf)):
                buf[idx] = 0
        self._cipher.destroy()


class NoiseCipherPair:
    """握手完成后的双向加密通道对（不含分片逻辑，供调用方在同锁内原子使用）。"""

    def __init__(self, send_cipher: NoiseCipherState, recv_cipher: NoiseCipherState) -> None:
        self.send = send_cipher
        self.recv = recv_cipher

    def encrypt_chunk(self, plaintext: bytes) -> bytes:
        return self.send.encrypt_with_ad(b"", plaintext)

    def decrypt_chunk(self, ciphertext: bytes) -> bytes:
        return self.recv.decrypt_with_ad(b"", ciphertext)

    def destroy(self) -> None:
        self.send.destroy()
        self.recv.destroy()


class NoiseHandshakeInitiator:
    """Noise_XX_25519_AESGCM_SHA256 客户端（发起方）三步握手状态机。"""

    def __init__(
        self,
        *,
        static_private_key: X25519PrivateKey | None = None,
        ephemeral_private_key: X25519PrivateKey | None = None,
        prologue: bytes = b"",
    ) -> None:
        self._s = static_private_key or X25519PrivateKey.generate()
        self._e_preset = ephemeral_private_key
        self._e: X25519PrivateKey | None = None
        self._re: bytes | None = None
        self._rs: bytes | None = None
        self._sym = _SymmetricState(PROTOCOL_NAME, prologue=prologue)
        self._step = 0
        self._destroyed = False

    @property
    def remote_static_public_key(self) -> bytes | None:
        return self._rs

    def write_message_1(self, payload: bytes = b"") -> bytes:
        """生成首条握手消息（-> e），空载荷时固定 32 字节。"""
        if self._destroyed or self._step != 0:
            raise MuseProtocolError("Noise 发起方状态机无法发送 message 1")
        self._e = self._e_preset or X25519PrivateKey.generate()
        e_pub = _x25519_raw_public(self._e)
        self._sym.mix_hash(e_pub)
        enc_payload = self._sym.encrypt_and_hash(payload)
        self._step = 1
        return e_pub + enc_payload

    def read_message_2_and_write_message_3(
        self,
        message_2: bytes,
        *,
        payload: bytes = b"",
    ) -> tuple[bytes, NoiseCipherPair]:
        """校验服务端 message 2（<- e, ee, s, es），输出 64 字节 message 3 与传输密钥对。"""
        if self._destroyed or self._step != 1 or self._e is None:
            raise MuseProtocolError("Noise 发起方状态机尚未发送 message 1")
        if len(message_2) < 96:
            raise MuseProtocolError(
                f"Noise message 2 长度不足（预期 >= 96 字节，实际 {len(message_2)}）"
            )

        re = message_2[:32]
        enc_s = message_2[32:80]
        enc_p = message_2[80:]

        self._sym.mix_hash(re)
        self._sym.mix_key(_x25519_dh(self._e, re))
        rs = self._sym.decrypt_and_hash(enc_s)
        if len(rs) != 32:
            raise MuseProtocolError("Noise 服务端静态公钥长度非法")
        self._sym.mix_key(_x25519_dh(self._e, rs))
        _ = self._sym.decrypt_and_hash(enc_p)
        self._re = re
        self._rs = rs

        s_pub = _x25519_raw_public(self._s)
        out_s = self._sym.encrypt_and_hash(s_pub)
        self._sym.mix_key(_x25519_dh(self._s, re))
        out_p = self._sym.encrypt_and_hash(payload)
        message_3 = out_s + out_p

        send_cipher, recv_cipher = self._sym.split()
        self._step = 2
        self.destroy()
        return message_3, NoiseCipherPair(send_cipher, recv_cipher)

    def destroy(self) -> None:
        if not self._destroyed:
            self._sym.destroy()
            self._e = None
            self._e_preset = None
            self._destroyed = True


class NoiseHandshakeResponder:
    """Noise_XX_25519_AESGCM_SHA256 服务端（响应方）握手状态机，主要用于离线端到端仿真校验。"""

    def __init__(
        self,
        *,
        static_private_key: X25519PrivateKey | None = None,
        ephemeral_private_key: X25519PrivateKey | None = None,
        prologue: bytes = b"",
    ) -> None:
        self._s = static_private_key or X25519PrivateKey.generate()
        self._e_preset = ephemeral_private_key
        self._e: X25519PrivateKey | None = None
        self._re: bytes | None = None
        self._rs: bytes | None = None
        self._sym = _SymmetricState(PROTOCOL_NAME, prologue=prologue)
        self._step = 0
        self._destroyed = False

    @property
    def remote_static_public_key(self) -> bytes | None:
        return self._rs

    def read_message_1_and_write_message_2(
        self,
        message_1: bytes,
        *,
        payload: bytes = b"",
    ) -> bytes:
        if self._destroyed or self._step != 0:
            raise MuseProtocolError("Noise 响应方状态机无法处理 message 1")
        if len(message_1) < 32:
            raise MuseProtocolError("Noise message 1 长度不足 32 字节")
        re = message_1[:32]
        self._sym.mix_hash(re)
        _ = self._sym.decrypt_and_hash(message_1[32:])
        self._re = re

        self._e = self._e_preset or X25519PrivateKey.generate()
        e_pub = _x25519_raw_public(self._e)
        self._sym.mix_hash(e_pub)
        self._sym.mix_key(_x25519_dh(self._e, re))
        s_pub = _x25519_raw_public(self._s)
        enc_s = self._sym.encrypt_and_hash(s_pub)
        self._sym.mix_key(_x25519_dh(self._s, re))
        enc_p = self._sym.encrypt_and_hash(payload)
        self._step = 1
        return e_pub + enc_s + enc_p

    def read_message_3(self, message_3: bytes) -> NoiseCipherPair:
        if self._destroyed or self._step != 1 or self._e is None:
            raise MuseProtocolError("Noise 响应方状态机尚未完成 message 2")
        if len(message_3) < 64:
            raise MuseProtocolError("Noise message 3 长度不足 64 字节")
        rs = self._sym.decrypt_and_hash(message_3[:48])
        if len(rs) != 32:
            raise MuseProtocolError("Noise 客户端静态公钥长度非法")
        self._sym.mix_key(_x25519_dh(self._e, rs))
        _ = self._sym.decrypt_and_hash(message_3[48:])
        self._rs = rs

        c1, c2 = self._sym.split()
        # 响应方以 c2 发送、c1 接收，与发起方严格互补
        self._step = 2
        self.destroy()
        return NoiseCipherPair(send_cipher=c2, recv_cipher=c1)

    def destroy(self) -> None:
        if not self._destroyed:
            self._sym.destroy()
            self._e = None
            self._e_preset = None
            self._destroyed = True


__all__ = [
    "AES_GCM_TAG_LEN",
    "MAX_NONCE",
    "PROTOCOL_NAME",
    "NoiseCipherPair",
    "NoiseCipherState",
    "NoiseHandshakeInitiator",
    "NoiseHandshakeResponder",
    "build_big_endian_nonce",
]
