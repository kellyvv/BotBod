"""BotBod 自主双向设备证明模块（``bb-ble-auth-v1``）。

纯 Python 3.12 标准库实现，逐字节对齐 ``spec/bbp-ble/v1/README.md`` 与
``spec/test-vectors/vectors/bbp_ble_frames.json``：
1. 密钥派生：``auth_key = HKDF-SHA256(salt=b"botbod-ble-auth-v1-salt", ikm=psk,
   info=b"bb-ble-auth-v1", length=32)``；
2. 挂件证明：``HMAC-SHA256(auth_key, challenge_16b || device_id_utf8 || nonce_8b)``；
3. 恒定时间比对：双端均强制使用 ``hmac.compare_digest``，外设证明校验失败立即锁死
   ``FAILED`` 并抛出 ``AuthVerificationError``，严禁向挂件下发伴侣确认帧。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass
from enum import StrEnum

from .constants import (
    BBP_BLE_AUTH_BUSY_RETRY_DELAY_S,
    BBP_BLE_AUTH_CHALLENGE_LEN,
    BBP_BLE_AUTH_CLIENT_CONFIRM_PREFIX,
    BBP_BLE_AUTH_INFO,
    BBP_BLE_AUTH_KEY_LEN,
    BBP_BLE_AUTH_NONCE_LEN,
    BBP_BLE_AUTH_PROOF_LEN,
    BBP_BLE_AUTH_PSK_LEN,
    BBP_BLE_AUTH_SALT,
    BBP_BLE_AUTH_SILENCE_TIMEOUT_S,
    BBP_BLE_AUTH_TOTAL_TIMEOUT_S,
    BbpBleDeviceMode,
    BbpBleErrorCode,
    BbpBleFrameType,
)
from .exceptions import (
    AuthError,
    AuthRejectedError,
    AuthTimeoutError,
    AuthVerificationError,
    GattDisconnectedError,
    ProtocolFramingError,
    PskNotProvisionedError,
    RecoveryModeError,
)
from .framing import (
    AuthProofPayload,
    ErrorPayload,
    StatusPayload,
    encode_auth_challenge_frame,
    encode_auth_proof_frame,
)


def hkdf_sha256(salt: bytes, ikm: bytes, info: bytes, length: int) -> bytes:
    """纯 Python 标准库 RFC 5869 HKDF-SHA256 密钥派生函数。"""
    if length <= 0 or length > 255 * 32:
        raise ValueError(f"非法的 HKDF 输出长度: {length}")
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    out = bytearray()
    block = b""
    counter = 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def derive_auth_key(psk: bytes) -> bytes:
    """基于 32 字节预共享主密钥派生 ``bb-ble-auth-v1`` 认证密钥 ``auth_key``。"""
    if len(psk) != BBP_BLE_AUTH_PSK_LEN:
        raise ValueError(f"预共享密钥 psk 必须为 {BBP_BLE_AUTH_PSK_LEN} 字节，实际 {len(psk)}")
    return hkdf_sha256(BBP_BLE_AUTH_SALT, psk, BBP_BLE_AUTH_INFO, BBP_BLE_AUTH_KEY_LEN)


def compute_auth_proof(
    auth_key: bytes,
    challenge: bytes,
    device_id: str,
    nonce: bytes,
) -> bytes:
    """计算 ``bb-ble-auth-v1`` 32 字节挂件身份证明标签。"""
    if len(auth_key) != BBP_BLE_AUTH_KEY_LEN:
        raise ValueError("auth_key 必须为 32 字节")
    if len(challenge) != BBP_BLE_AUTH_CHALLENGE_LEN:
        raise ValueError("challenge 必须为 16 字节")
    if len(nonce) != BBP_BLE_AUTH_NONCE_LEN:
        raise ValueError("nonce 必须为 8 字节")
    if not device_id:
        raise ValueError("device_id 不能为空")
    msg = challenge + device_id.encode("utf-8") + nonce
    return hmac.new(auth_key, msg, hashlib.sha256).digest()


def verify_auth_proof(
    auth_key: bytes,
    challenge: bytes,
    device_id: str,
    nonce: bytes,
    got_proof: bytes,
) -> bool:
    """恒定时间比对挂件上报的 32 字节身份证明。"""
    if len(got_proof) != BBP_BLE_AUTH_PROOF_LEN:
        return False
    expected = compute_auth_proof(auth_key, challenge, device_id, nonce)
    return hmac.compare_digest(got_proof, expected)


def compute_companion_confirm_proof(
    auth_key: bytes,
    challenge: bytes,
    device_id: str,
    device_nonce: bytes,
    companion_nonce: bytes,
) -> bytes:
    """计算伴侣侧回传挂件的双向确认证明（含域分隔前缀防止反射重放）。"""
    if len(device_nonce) != BBP_BLE_AUTH_NONCE_LEN:
        raise ValueError("device_nonce 必须为 8 字节")
    if len(companion_nonce) != BBP_BLE_AUTH_NONCE_LEN:
        raise ValueError("companion_nonce 必须为 8 字节")
    msg = (
        BBP_BLE_AUTH_CLIENT_CONFIRM_PREFIX
        + challenge
        + device_id.encode("utf-8")
        + device_nonce
        + companion_nonce
    )
    return hmac.new(auth_key, msg, hashlib.sha256).digest()


def verify_companion_confirm_proof(
    auth_key: bytes,
    challenge: bytes,
    device_id: str,
    device_nonce: bytes,
    companion_nonce: bytes,
    got_proof: bytes,
) -> bool:
    """恒定时间比对伴侣侧双向确认证明。"""
    if len(got_proof) != BBP_BLE_AUTH_PROOF_LEN:
        return False
    expected = compute_companion_confirm_proof(
        auth_key, challenge, device_id, device_nonce, companion_nonce
    )
    return hmac.compare_digest(got_proof, expected)


class AuthHandshakeState(StrEnum):
    """双向设备证明状态机枚举。"""

    IDLE = "IDLE"
    CHALLENGED = "CHALLENGED"
    VERIFYING_PENDANT = "VERIFYING_PENDANT"
    CONFIRMING = "CONFIRMING"
    UNLOCKED = "UNLOCKED"
    FAILED = "FAILED"


@dataclass(frozen=True)
class BleAuthResult:
    """单次成功双向设备证明的上下文凭证。"""

    auth_key: bytes
    challenge: bytes
    device_nonce: bytes
    companion_nonce: bytes
    unlocked: bool


class BleAuthSession:
    """纯状态机封装：按步骤驱动 ``bb-ble-auth-v1`` 双向设备认证。"""

    def __init__(self, psk: bytes, device_id: str) -> None:
        if not device_id:
            raise ValueError("device_id 不能为空")
        self.device_id = device_id
        self.auth_key = derive_auth_key(psk)
        self.state = AuthHandshakeState.IDLE
        self.unlocked = False
        self.challenge: bytes | None = None
        self.device_nonce: bytes | None = None
        self.companion_nonce: bytes | None = None

    def start_challenge(
        self,
        *,
        challenge: bytes | None = None,
        timestamp_ms: int | None = None,
    ) -> bytes:
        """开启一轮随机挑战，返回编码后的 ``auth_challenge`` 帧。"""
        ch = challenge if challenge is not None else secrets.token_bytes(BBP_BLE_AUTH_CHALLENGE_LEN)
        if len(ch) != BBP_BLE_AUTH_CHALLENGE_LEN:
            raise ValueError("challenge 必须为 16 字节")
        ts_ms = int(time.time() * 1000) if timestamp_ms is None else timestamp_ms
        self.challenge = ch
        self.device_nonce = None
        self.companion_nonce = None
        self.unlocked = False
        self.state = AuthHandshakeState.CHALLENGED
        return encode_auth_challenge_frame(ch, ts_ms)

    def handle_pendant_proof_and_build_confirm(
        self,
        proof_payload: AuthProofPayload,
        *,
        companion_nonce: bytes | None = None,
    ) -> bytes:
        """恒定时间验证挂件证明；不通过立即锁死 ``FAILED`` 且绝不生成确认帧。"""
        if self.state != AuthHandshakeState.CHALLENGED or self.challenge is None:
            raise AuthError(f"当前状态 {self.state} 不允许处理挂件证明")
        if proof_payload.is_companion_confirm:
            self.state = AuthHandshakeState.FAILED
            raise AuthError("收到带伴侣确认标记的非预期挂件证明帧")

        self.state = AuthHandshakeState.VERIFYING_PENDANT
        if not verify_auth_proof(
            self.auth_key,
            self.challenge,
            self.device_id,
            proof_payload.nonce,
            proof_payload.proof,
        ):
            self.state = AuthHandshakeState.FAILED
            self.unlocked = False
            raise AuthVerificationError(
                "挂件返回的 bb-ble-auth-v1 证明未通过恒定时间校验，已拒绝解锁且禁止下发确认帧"
            )

        cnonce = (
            companion_nonce
            if companion_nonce is not None
            else secrets.token_bytes(BBP_BLE_AUTH_NONCE_LEN)
        )
        cproof = compute_companion_confirm_proof(
            self.auth_key,
            self.challenge,
            self.device_id,
            proof_payload.nonce,
            cnonce,
        )
        self.device_nonce = proof_payload.nonce
        self.companion_nonce = cnonce
        self.state = AuthHandshakeState.CONFIRMING
        return encode_auth_proof_frame(cnonce, cproof, is_companion_confirm=True)

    def handle_unlock_status(self, status: StatusPayload) -> BleAuthResult:
        """处理挂件确认后回传的状态帧，校验已解锁标记。"""
        if (
            self.state != AuthHandshakeState.CONFIRMING
            or self.challenge is None
            or self.device_nonce is None
            or self.companion_nonce is None
        ):
            raise AuthError(f"当前状态 {self.state} 不允许处理认证结果")
        if not status.is_authenticated:
            self.state = AuthHandshakeState.FAILED
            self.unlocked = False
            raise AuthRejectedError("挂件拒绝了伴侣侧双向认证确认")
        self.state = AuthHandshakeState.UNLOCKED
        self.unlocked = True
        return BleAuthResult(
            auth_key=self.auth_key,
            challenge=self.challenge,
            device_nonce=self.device_nonce,
            companion_nonce=self.companion_nonce,
            unlocked=True,
        )


async def perform_ble_auth(
    *,
    write_control,
    next_event,
    psk: bytes,
    device_id: str,
    challenge_factory=None,
    busy_retry_delay_s: float = BBP_BLE_AUTH_BUSY_RETRY_DELAY_S,
    silence_timeout_s: float = BBP_BLE_AUTH_SILENCE_TIMEOUT_S,
    total_timeout_s: float = BBP_BLE_AUTH_TOTAL_TIMEOUT_S,
    session: BleAuthSession | None = None,
) -> BleAuthResult:
    """在异步控制通道上执行完整 ``bb-ble-auth-v1`` 双向设备证明握手。"""
    session = session or BleAuthSession(psk=psk, device_id=device_id)
    deadline = time.monotonic() + total_timeout_s

    while True:
        ch = challenge_factory() if challenge_factory is not None else None
        challenge_frame = session.start_challenge(challenge=ch)
        try:
            await write_control(challenge_frame)
        except GattDisconnectedError:
            session.state = AuthHandshakeState.FAILED
            raise

        confirm_frame: bytes | None = None
        while True:
            remaining = min(silence_timeout_s, deadline - time.monotonic())
            if remaining <= 0:
                session.state = AuthHandshakeState.FAILED
                raise AuthTimeoutError("双向设备证明总耗时超出上限")
            try:
                event = await asyncio.wait_for(next_event(), timeout=remaining)
            except TimeoutError as exc:
                session.state = AuthHandshakeState.FAILED
                raise AuthTimeoutError("等待挂件 auth_proof 响应超时") from exc
            except (GattDisconnectedError, RecoveryModeError, ProtocolFramingError):
                session.state = AuthHandshakeState.FAILED
                raise

            if isinstance(event, StatusPayload) and event.is_recovery:
                session.state = AuthHandshakeState.FAILED
                raise RecoveryModeError(event.mode, "认证期间挂件报告恢复模式")

            if isinstance(event, ErrorPayload):
                if event.error_code == BbpBleErrorCode.RECOVERY_MODE:
                    session.state = AuthHandshakeState.FAILED
                    raise RecoveryModeError(BbpBleDeviceMode.RECOVERY, event.detail)
                if event.origin_frame_type in (
                    int(BbpBleFrameType.AUTH_CHALLENGE),
                    int(BbpBleFrameType.AUTH_PROOF),
                ):
                    if event.error_code == BbpBleErrorCode.BUSY:
                        await asyncio.sleep(busy_retry_delay_s)
                        break
                    if event.error_code == BbpBleErrorCode.NOT_PROVISIONED:
                        session.state = AuthHandshakeState.FAILED
                        raise PskNotProvisionedError(
                            event.origin_frame_type, event.error_code, event.detail
                        )
                    session.state = AuthHandshakeState.FAILED
                    raise event.to_exception()

            if isinstance(event, AuthProofPayload):
                confirm_frame = session.handle_pendant_proof_and_build_confirm(event)
                break

        if confirm_frame is None:
            continue

        try:
            await write_control(confirm_frame)
        except GattDisconnectedError:
            session.state = AuthHandshakeState.FAILED
            raise

        retry_for_busy = False
        while True:
            remaining = min(silence_timeout_s, deadline - time.monotonic())
            if remaining <= 0:
                session.state = AuthHandshakeState.FAILED
                raise AuthTimeoutError("等待挂件认证解锁状态超时")
            try:
                event = await asyncio.wait_for(next_event(), timeout=remaining)
            except TimeoutError as exc:
                session.state = AuthHandshakeState.FAILED
                raise AuthTimeoutError("等待挂件认证解锁状态静默超时") from exc
            except (GattDisconnectedError, RecoveryModeError, ProtocolFramingError):
                session.state = AuthHandshakeState.FAILED
                raise

            if isinstance(event, StatusPayload):
                if event.is_recovery:
                    session.state = AuthHandshakeState.FAILED
                    raise RecoveryModeError(event.mode, "认证确认期间挂件报告恢复模式")
                return session.handle_unlock_status(event)

            if isinstance(event, ErrorPayload):
                if event.error_code == BbpBleErrorCode.RECOVERY_MODE:
                    session.state = AuthHandshakeState.FAILED
                    raise RecoveryModeError(BbpBleDeviceMode.RECOVERY, event.detail)
                if event.error_code == BbpBleErrorCode.BUSY:
                    await asyncio.sleep(busy_retry_delay_s)
                    retry_for_busy = True
                    break
                if event.error_code == BbpBleErrorCode.AUTH_REJECTED:
                    session.state = AuthHandshakeState.FAILED
                    raise AuthRejectedError(event.detail or "挂件拒绝了伴侣认证确认")
                session.state = AuthHandshakeState.FAILED
                raise event.to_exception()

        if not retry_for_busy:
            break
