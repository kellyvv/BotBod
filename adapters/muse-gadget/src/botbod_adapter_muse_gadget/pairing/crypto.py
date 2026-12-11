"""Link v5 BLE 配对密码学引擎：P-256 ECDH + HKDF-SHA256 + AES-256-GCM。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import struct
import time
from collections.abc import Callable
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..errors import MusePairingError

_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_DIGITS_RE = re.compile(r"^[0-9]+$")
_MAX_B64URL_LEN = 16384


def b64url_encode(data: bytes) -> str:
    """URL 安全 Base64 无填充编码。"""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    """严格校验字符集、长度上限与合法余数的 URL 安全 Base64 解码。"""
    if (
        not isinstance(text, str)
        or not text
        or len(text) > _MAX_B64URL_LEN
        or len(text) % 4 == 1
        or not _B64URL_RE.match(text)
    ):
        raise MusePairingError("非法的 Base64URL 编码数据")
    padding = "=" * ((4 - len(text) % 4) % 4)
    try:
        return base64.urlsafe_b64decode(text + padding)
    except Exception as exc:  # noqa: BLE001
        raise MusePairingError("Base64URL 解码失败") from exc


def _sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _hmac_sha256(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.sha256).digest()


def _hkdf_expand(prk: bytes, info: bytes, length: int) -> bytes:
    out = bytearray()
    previous = b""
    counter = 1
    while len(out) < length:
        previous = _hmac_sha256(prk, previous + info + bytes((counter,)))
        out.extend(previous)
        counter += 1
    return bytes(out[:length])


def _hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int) -> bytes:
    prk = _hmac_sha256(salt, ikm)
    return _hkdf_expand(prk, info, length)


def _uncompressed_p256_public_bytes(private_key: ec.EllipticCurvePrivateKey) -> bytes:
    nums = private_key.public_key().public_numbers()
    return b"\x04" + nums.x.to_bytes(32, "big") + nums.y.to_bytes(32, "big")


def derive_token_proof_key(access_token: str, node_id: str) -> bytes:
    """按协议派生 32 字节令牌证明密钥。"""
    return _hkdf_sha256(
        access_token.encode("utf-8"),
        b"mg token proof v1",
        node_id.encode("utf-8"),
        32,
    )


class LinkV5PairingCrypto:
    """Link v5 P-256 ECDH + HKDF-SHA256 + AES-256-GCM 双向加密握手状态机。"""

    def __init__(
        self,
        device_id: str,
        node_id: str,
        mac: str,
        *,
        version: str = "1.0.0",
        require_press: bool = False,
        now_ms: Callable[[], int] | None = None,
        key_factory: Callable[[], ec.EllipticCurvePrivateKey] | None = None,
        nonce_factory: Callable[[], bytes] | None = None,
    ) -> None:
        self._device_id = device_id
        self._node_id = node_id
        self._mac = mac
        self._version = version
        self._require_press = require_press
        self._now_ms = now_ms or (lambda: int(time.monotonic() * 1000))
        self._key_factory = key_factory or (lambda: ec.generate_private_key(ec.SECP256R1()))
        self._nonce_factory = nonce_factory or (lambda: secrets.token_bytes(16))

        self._rx_key: bytearray | None = None
        self._tx_key: bytearray | None = None
        self._session_id: str = ""
        self._rx_counter: int = 0
        self._tx_counter: int = 0
        self._deadline_ms: int = 0
        self._consent: bool = False
        self._awaiting_press: bool = False

    @property
    def policy(self) -> str:
        return "confirm_press" if self._require_press else "confirm_app"

    @property
    def _press_timeout_s(self) -> int:
        return 60 if self._require_press else 0

    @property
    def confirmed(self) -> bool:
        return self._consent and not self._expired()

    @property
    def session_id(self) -> str:
        return self._session_id

    def _expired(self) -> bool:
        return self._rx_key is None or self._now_ms() > self._deadline_ms

    def reset(self) -> None:
        for buf in (self._rx_key, self._tx_key):
            if buf is not None:
                for i in range(len(buf)):
                    buf[i] = 0
        self._rx_key = None
        self._tx_key = None
        self._session_id = ""
        self._rx_counter = 0
        self._tx_counter = 0
        self._deadline_ms = 0
        self._consent = False
        self._awaiting_press = False

    def hello(self, message: dict[str, Any]) -> dict[str, Any]:
        """处理手机端 pairing_client_hello，返回 pairing_ready 并建立双向派生密钥。"""
        self.reset()
        try:
            ver = message.get("version")
            if (
                isinstance(ver, bool)
                or not isinstance(ver, (int, float))
                or float(ver) != 5.0
                or message.get("pairing_auth") != "none"
                or message.get("pairing_policy") != self.policy
            ):
                raise MusePairingError("hello 协议版本或认证策略不匹配")

            mobile_pub_text = message.get("mobile_pub")
            mobile_nonce_text = message.get("mobile_nonce")
            if not isinstance(mobile_pub_text, str) or not isinstance(mobile_nonce_text, str):
                raise MusePairingError("hello 缺少 mobile_pub 或 mobile_nonce")

            mobile_pub = b64url_decode(mobile_pub_text)
            mobile_nonce = b64url_decode(mobile_nonce_text)
            if len(mobile_pub) != 65 or mobile_pub[0] != 0x04 or len(mobile_nonce) != 16:
                raise MusePairingError("mobile_pub 或 mobile_nonce 格式长度非法")

            peer_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), mobile_pub)
            local_priv = self._key_factory()
            ecdh_secret = local_priv.exchange(ec.ECDH(), peer_pub)

            device_pub = _uncompressed_p256_public_bytes(local_priv)
            device_nonce = self._nonce_factory()
            if len(device_nonce) != 16:
                raise MusePairingError("device_nonce 必须为 16 字节")

            device_pub_text = b64url_encode(device_pub)
            device_nonce_text = b64url_encode(device_nonce)

            transcript = "\n".join(
                (
                    "hatch-link-pairing-v5",
                    "version=5",
                    "initiator_role=mobile",
                    "responder_role=link",
                    f"device_id={self._device_id}",
                    f"node_id={self._node_id}",
                    f"mac={self._mac}",
                    "model=hatch_link",
                    f"firmware_version={self._version}",
                    "selected_cipher_suite=p256-hkdf-sha256-aes-gcm-v1",
                    "pairing_auth=none",
                    "pairing_auth_epoch=0",
                    f"pairing_policy={self.policy}",
                    f"confirm_timeout_seconds={self._press_timeout_s}",
                    f"mobile_pub={mobile_pub_text}",
                    f"device_pub={device_pub_text}",
                    f"mobile_nonce={mobile_nonce_text}",
                    f"device_nonce={device_nonce_text}",
                )
            )
            transcript_hash = _sha256(transcript.encode("utf-8"))
            salt = _sha256(mobile_nonce + device_nonce + transcript_hash)
            root = _hkdf_sha256(ecdh_secret, salt, b"hatch-link ble setup v1", 32)
            # 逐比特对齐 PairingCrypto.kt：以 root 直接作为密钥执行单步 HKDF-Expand
            self._rx_key = bytearray(_hkdf_expand(root, b"mobile->device", 32))
            self._tx_key = bytearray(_hkdf_expand(root, b"device->mobile", 32))
            self._session_id = b64url_encode(
                _sha256(b"hatch-link session id v1" + transcript_hash + ecdh_secret)[:16]
            )
            self._deadline_ms = self._now_ms() + 60_000

            return {
                "type": "pairing_ready",
                "version": 5,
                "device_id": self._device_id,
                "node_id": self._node_id,
                "mac": self._mac,
                "model": "hatch_link",
                "firmware_version": self._version,
                "pairing_auth": "none",
                "pairing_auth_epoch": 0,
                "pairing_policy": self.policy,
                "device_pub": device_pub_text,
                "device_nonce": device_nonce_text,
                "transcript_hash": b64url_encode(transcript_hash),
                "session_id": self._session_id,
            }
        except MusePairingError:
            self.reset()
            raise
        except Exception as exc:  # noqa: BLE001
            self.reset()
            raise MusePairingError(f"Link v5 hello 握手失败: {exc}") from exc

    def _crypt(
        self,
        *,
        encrypt: bool,
        key_bytes: bytes,
        direction: int,
        counter: int,
        data: bytes,
    ) -> bytes:
        nonce = bytes((direction, 0, 0, 0)) + struct.pack(">Q", counter)
        arrow = "m2d" if direction == 0 else "d2m"
        aad = f"hatch-link ble setup v1|{self._session_id}|{arrow}|{counter}".encode()
        aead = AESGCM(key_bytes)
        if encrypt:
            return aead.encrypt(nonce, data, aad)
        return aead.decrypt(nonce, data, aad)

    def decrypt(self, envelope: dict[str, Any]) -> dict[str, Any]:
        """解密手机端发来的 pairing_encrypted 信封，任意错误立即重置会话。"""
        try:
            if self._expired() or envelope.get("session_id") != self._session_id:
                raise MusePairingError("会话已过期或 session_id 不匹配")
            counter_text = envelope.get("counter")
            if (
                not isinstance(counter_text, str)
                or not _DIGITS_RE.match(counter_text)
                or int(counter_text) != self._rx_counter
            ):
                raise MusePairingError("计数器不匹配或疑似重放")

            ct_str = envelope.get("ciphertext")
            tag_str = envelope.get("tag")
            if not isinstance(ct_str, str) or not isinstance(tag_str, str):
                raise MusePairingError("缺少 ciphertext 或 tag")
            ciphertext = b64url_decode(ct_str)
            tag = b64url_decode(tag_str)
            if len(tag) != 16:
                raise MusePairingError("AES-GCM 认证标签必须为 16 字节")

            assert self._rx_key is not None
            plaintext = self._crypt(
                encrypt=False,
                key_bytes=bytes(self._rx_key),
                direction=0,
                counter=self._rx_counter,
                data=ciphertext + tag,
            )
            self._rx_counter += 1
            parsed = json.loads(plaintext.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise MusePairingError("解密载荷不是 JSON 对象")
            return parsed
        except (MusePairingError, InvalidTag, UnicodeDecodeError, json.JSONDecodeError) as exc:
            self.reset()
            raise MusePairingError(f"Link v5 解密失败: {exc}") from exc
        except Exception as exc:  # noqa: BLE001
            self.reset()
            raise MusePairingError(f"Link v5 解密异常: {exc}") from exc

    def confirm(self, command: dict[str, Any]) -> bool:
        """核验首条加密指令必须严格为 {"action": "pairing_client_finished"}。"""
        valid = (
            not self._expired()
            and self._rx_counter == 1
            and len(command) == 1
            and command.get("action") == "pairing_client_finished"
        )
        if not valid:
            self.reset()
            return False
        self._awaiting_press = self._require_press
        self._consent = not self._require_press
        self._deadline_ms = self._now_ms() + (
            self._press_timeout_s * 1000 if self._require_press else 120_000
        )
        return True

    def confirm_press(self) -> bool:
        """confirm_press 策略下完成本地实体确认动作。"""
        if not self._awaiting_press or self._expired():
            return False
        self._awaiting_press = False
        self._consent = True
        self._deadline_ms = self._now_ms() + 120_000
        return True

    def extend(self) -> None:
        if not self._expired():
            self._deadline_ms = self._now_ms() + 120_000

    def encrypt(self, value: dict[str, Any]) -> dict[str, Any] | None:
        """加密服务端响应字典为 pairing_encrypted 信封。"""
        if self._expired():
            return None
        assert self._tx_key is not None
        counter = self._tx_counter
        self._tx_counter += 1
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        sealed = self._crypt(
            encrypt=True,
            key_bytes=bytes(self._tx_key),
            direction=1,
            counter=counter,
            data=raw,
        )
        return {
            "type": "pairing_encrypted",
            "session_id": self._session_id,
            "counter": str(counter),
            "ciphertext": b64url_encode(sealed[:-16]),
            "tag": b64url_encode(sealed[-16:]),
        }


__all__ = [
    "LinkV5PairingCrypto",
    "b64url_decode",
    "b64url_encode",
    "derive_token_proof_key",
]
