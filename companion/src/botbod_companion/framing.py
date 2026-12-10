"""BotBod 自主空口协议 BBP-BLE/1.0 帧编解码与音频分片重组模块。

严格对齐 ``spec/bbp-ble/v1/README.md`` 与 ``ble-frame.schema.json``：
- 4 字节定长网络序帧头：``struct.pack(">2sBB", b"BB", version_type, flags)``；
- 单包最大 244 字节（4 字节帧头 + 最多 240 字节载荷），严格拒收非法魔数、非 1 版本、
  非法帧类型与保留标志位非零帧；
- 提供全部 10 种帧类型载荷的强类型编解码器及有序音频分片重组器。
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Any

from .constants import (
    BBP_BLE_AUDIO_SEQ_LEN,
    BBP_BLE_AUTH_CHALLENGE_LEN,
    BBP_BLE_AUTH_NONCE_LEN,
    BBP_BLE_AUTH_PROOF_LEN,
    BBP_BLE_HEADER_LEN,
    BBP_BLE_MAGIC,
    BBP_BLE_MAX_FRAME_BYTES,
    BBP_BLE_MAX_PAYLOAD_BYTES,
    BBP_BLE_VERSION,
    CODEC_TO_NAME,
    FRAME_TYPE_TO_NAME,
    GESTURE_TO_NAME,
    BbpBleBotSwitchAction,
    BbpBleDeviceMode,
    BbpBleErrorCode,
    BbpBleFlags,
    BbpBleFrameType,
    BbpBleGesture,
    BbpBleQueueOp,
    BbpBleStatusFlag,
    BbpLiteCodec,
    max_att_payload,
)
from .exceptions import (
    AuthRequiredError,
    DeviceErrorNotification,
    ProtocolFramingError,
    PskNotProvisionedError,
    RecoveryModeError,
)


def is_recovery_mode(mode: int, status_flags: int = 0) -> bool:
    """判定挂件当前是否处于安全恢复模式。"""
    if status_flags & BbpBleStatusFlag.RECOVERY:
        return True
    return mode == BbpBleDeviceMode.RECOVERY


@dataclass(frozen=True)
class BbpBleFrame:
    """BBP-BLE/1.0 通用二进制帧结构。"""

    version: int
    frame_type: BbpBleFrameType
    flags: BbpBleFlags
    payload: bytes

    @property
    def header_bytes(self) -> bytes:
        """返回原始 4 字节网络字节序帧头（用于 bb-ble-seal-v1 AAD 绑定）。"""
        version_type = ((self.version & 0x0F) << 4) | (int(self.frame_type) & 0x0F)
        return struct.pack(">2sBB", BBP_BLE_MAGIC, version_type, int(self.flags))

    def to_bytes(self) -> bytes:
        """序列化为完整二进制空口帧。"""
        return encode_ble_frame(self.frame_type, self.payload, flags=self.flags)


def encode_ble_header(
    frame_type: BbpBleFrameType | int,
    flags: BbpBleFlags | int = BbpBleFlags.NONE,
    *,
    version: int = BBP_BLE_VERSION,
) -> bytes:
    """编码 4 字节网络序 BBP-BLE/1.0 帧头。"""
    if version != BBP_BLE_VERSION:
        raise ProtocolFramingError(f"非法的 BBP-BLE 协议版本: {version}")
    try:
        ft = BbpBleFrameType(int(frame_type))
    except ValueError as exc:
        raise ProtocolFramingError(f"非法的 BBP-BLE 帧类型码: {frame_type!r}") from exc
    flag_val = int(flags)
    if flag_val < 0 or flag_val > 0xFF or (flag_val & BbpBleFlags.RESERVED_MASK):
        raise ProtocolFramingError(f"帧头保留标志位必须置零，实际为 {flag_val:#04x}")
    version_type = ((version & 0x0F) << 4) | (int(ft) & 0x0F)
    return struct.pack(">2sBB", BBP_BLE_MAGIC, version_type, flag_val)


def encode_ble_frame(
    frame_type: BbpBleFrameType | int,
    payload: bytes = b"",
    *,
    flags: BbpBleFlags | int = BbpBleFlags.NONE,
    version: int = BBP_BLE_VERSION,
) -> bytes:
    """编码完整 BBP-BLE/1.0 空口帧并强制检查 240 字节载荷上限。"""
    if len(payload) > BBP_BLE_MAX_PAYLOAD_BYTES:
        raise ProtocolFramingError(
            f"BBP-BLE 帧载荷长度 {len(payload)} 超过单包上限 {BBP_BLE_MAX_PAYLOAD_BYTES} 字节"
        )
    header = encode_ble_header(frame_type, flags, version=version)
    return header + payload


def decode_ble_frame(raw: bytes) -> BbpBleFrame:
    """严格解码 4 字节帧头与原始载荷，任何契约违规均抛 ProtocolFramingError。"""
    if len(raw) < BBP_BLE_HEADER_LEN:
        raise ProtocolFramingError(f"BBP-BLE 帧长度不足 4 字节: {len(raw)}")
    if len(raw) > BBP_BLE_MAX_FRAME_BYTES:
        raise ProtocolFramingError(
            f"BBP-BLE 帧总长 {len(raw)} 超过上限 {BBP_BLE_MAX_FRAME_BYTES} 字节"
        )
    magic, version_type, raw_flags = struct.unpack_from(">2sBB", raw, 0)
    if magic != BBP_BLE_MAGIC:
        raise ProtocolFramingError(f"非法帧魔数: {magic!r}")
    version = (version_type >> 4) & 0x0F
    if version != BBP_BLE_VERSION:
        raise ProtocolFramingError(f"不支持的 BBP-BLE 协议版本: {version}")
    raw_type = version_type & 0x0F
    try:
        frame_type = BbpBleFrameType(raw_type)
    except ValueError as exc:
        raise ProtocolFramingError(f"未知的 BBP-BLE 帧类型码: {raw_type:#x}") from exc
    if raw_flags & BbpBleFlags.RESERVED_MASK:
        raise ProtocolFramingError(f"保留标志位非零: {raw_flags:#04x}")
    return BbpBleFrame(
        version=version,
        frame_type=frame_type,
        flags=BbpBleFlags(raw_flags),
        payload=raw[BBP_BLE_HEADER_LEN:],
    )


def decode_ble_frame_metadata(raw: bytes) -> dict[str, Any]:
    """将原始帧解析为与 ``ble-frame.schema.json`` 一致的字典元数据。"""
    frame = decode_ble_frame(raw)
    meta: dict[str, Any] = {
        "magic": BBP_BLE_MAGIC.decode("ascii"),
        "version": frame.version,
        "frame_type": FRAME_TYPE_TO_NAME[frame.frame_type],
        "flags": {
            "end_of_stream": bool(frame.flags & BbpBleFlags.END_OF_STREAM),
            "encrypted": bool(frame.flags & BbpBleFlags.ENCRYPTED),
            "offline_replay": bool(frame.flags & BbpBleFlags.OFFLINE_REPLAY),
            "reserved_bits": int(frame.flags & BbpBleFlags.RESERVED_MASK),
        },
        "payload_len": len(frame.payload),
    }
    if not (frame.flags & BbpBleFlags.ENCRYPTED):
        if frame.frame_type == BbpBleFrameType.GESTURE:
            gp = decode_gesture_payload(frame.payload)
            meta["gesture"] = GESTURE_TO_NAME[gp.gesture]
        elif frame.frame_type == BbpBleFrameType.AUDIO_CHUNK:
            chunk = decode_audio_chunk_payload(frame.payload)
            meta["seq"] = chunk.seq
    return meta


# ==============================================================================
# 各类帧载荷强类型数据结构与编解码器
# ==============================================================================


@dataclass(frozen=True)
class PingPayload:
    """心跳帧载荷（可选 4 字节大端无符号时间戳）。"""

    timestamp_ms: int = 0


@dataclass(frozen=True)
class StatusPayload:
    """挂件状态帧载荷（10 字节定长网络序）。"""

    battery_pct: int
    fw_major: int
    fw_minor: int
    fw_patch: int
    offline_segments: int
    mode: int
    error_code: int
    active_bot: int
    status_flags: int = 0

    @property
    def firmware_version(self) -> str:
        return f"{self.fw_major}.{self.fw_minor}.{self.fw_patch}"

    @property
    def is_recovery(self) -> bool:
        return is_recovery_mode(self.mode, self.status_flags)

    @property
    def is_authenticated(self) -> bool:
        return bool(self.status_flags & BbpBleStatusFlag.AUTHENTICATED)


@dataclass(frozen=True)
class AuthChallengePayload:
    """双向认证挑战帧载荷（16 字节随机挑战 + 8 字节大端毫秒时间戳）。"""

    challenge: bytes
    timestamp_ms: int


@dataclass(frozen=True)
class AuthProofPayload:
    """双向认证证明帧载荷（8 字节随机数 + 32 字节 HMAC-SHA256 证明）。"""

    nonce: bytes
    proof: bytes
    is_companion_confirm: bool = False


@dataclass(frozen=True)
class GesturePayload:
    """物理按键手势帧载荷。"""

    gesture: BbpBleGesture
    button_index: int | None = None

    @property
    def is_ptt_press(self) -> bool:
        return self.gesture == BbpBleGesture.PTT_PRESS

    @property
    def is_ptt_release(self) -> bool:
        return self.gesture == BbpBleGesture.PTT_RELEASE


@dataclass(frozen=True)
class ApprovalPromptPayload:
    """待审批提示帧载荷。"""

    approval_id: str
    summary: str
    ttl_seconds: int
    risk_level: int = 1


@dataclass(frozen=True)
class AudioChunkPayload:
    """音频分片帧载荷（2 字节大端序号 + 音频分片字节）。"""

    seq: int
    data: bytes
    end_of_stream: bool = False
    offline_replay: bool = False


@dataclass(frozen=True)
class OfflineSegmentInfo:
    """单个离线录音段元数据（由挂件在拉取前经 queue_ack SEGMENT_META 回传）。"""

    segment_id: int
    codec: BbpLiteCodec
    sample_rate_hz: int
    channels: int
    frame_bytes: int
    frame_duration_us: int
    total_bytes: int
    start_unix_ms: int

    @property
    def codec_name(self) -> str:
        return CODEC_TO_NAME[self.codec]


@dataclass(frozen=True)
class QueueAckPayload:
    """离线队列查询、拉取、段元数据或清理确认帧载荷。"""

    op: BbpBleQueueOp
    segment_id: int = 0xFFFF
    segment_info: OfflineSegmentInfo | None = None


@dataclass(frozen=True)
class BotSwitchPayload:
    """智能体切换双向帧载荷。"""

    action: BbpBleBotSwitchAction
    bot_index: int = 0
    bot_id: str = ""


@dataclass(frozen=True)
class ErrorPayload:
    """结构化错误回执帧载荷。"""

    origin_frame_type: int
    error_code: int
    detail: str = ""

    def to_exception(self) -> DeviceErrorNotification | RecoveryModeError:
        """将结构化错误码映射为分层异常。"""
        if self.error_code == BbpBleErrorCode.AUTH_REQUIRED:
            return AuthRequiredError(self.origin_frame_type, self.error_code, self.detail)
        if self.error_code == BbpBleErrorCode.RECOVERY_MODE:
            return RecoveryModeError(BbpBleDeviceMode.RECOVERY, self.detail)
        if self.error_code == BbpBleErrorCode.NOT_PROVISIONED:
            return PskNotProvisionedError(self.origin_frame_type, self.error_code, self.detail)
        return DeviceErrorNotification(self.origin_frame_type, self.error_code, self.detail)


DecodedPayload = (
    PingPayload
    | StatusPayload
    | AuthChallengePayload
    | AuthProofPayload
    | GesturePayload
    | ApprovalPromptPayload
    | AudioChunkPayload
    | QueueAckPayload
    | BotSwitchPayload
    | ErrorPayload
)


def encode_ping_frame(timestamp_ms: int = 0) -> bytes:
    """编码心跳探活帧。"""
    payload = struct.pack(">I", timestamp_ms & 0xFFFFFFFF) if timestamp_ms else b""
    return encode_ble_frame(BbpBleFrameType.PING, payload)


def encode_status_frame(status: StatusPayload) -> bytes:
    """编码 10 字节定长挂件状态帧。"""
    payload = struct.pack(
        ">BBBBHBBBB",
        status.battery_pct,
        status.fw_major,
        status.fw_minor,
        status.fw_patch,
        status.offline_segments,
        status.mode,
        status.error_code,
        status.active_bot,
        status.status_flags,
    )
    return encode_ble_frame(BbpBleFrameType.STATUS, payload)


def decode_status_payload(payload: bytes) -> StatusPayload:
    """解码 10 字节定长挂件状态帧载荷。"""
    if len(payload) < 10:
        raise ProtocolFramingError(f"status 帧载荷长度不足 10 字节: {len(payload)}")
    bat, maj, minor, patch, segs, mode, err, bot, sflags = struct.unpack_from(
        ">BBBBHBBBB", payload, 0
    )
    return StatusPayload(
        battery_pct=bat,
        fw_major=maj,
        fw_minor=minor,
        fw_patch=patch,
        offline_segments=segs,
        mode=mode,
        error_code=err,
        active_bot=bot,
        status_flags=sflags,
    )


def encode_auth_challenge_frame(challenge: bytes, timestamp_ms: int) -> bytes:
    """编码双向认证挑战帧（16 字节挑战 + 8 字节大端毫秒时间戳）。"""
    if len(challenge) != BBP_BLE_AUTH_CHALLENGE_LEN:
        raise ProtocolFramingError("auth_challenge 挑战长度必须为 16 字节")
    payload = challenge + struct.pack(">Q", timestamp_ms)
    return encode_ble_frame(BbpBleFrameType.AUTH_CHALLENGE, payload)


def decode_auth_challenge_payload(payload: bytes) -> AuthChallengePayload:
    """解码认证挑战载荷。"""
    expected = BBP_BLE_AUTH_CHALLENGE_LEN + 8
    if len(payload) != expected:
        raise ProtocolFramingError(f"auth_challenge 载荷长度应为 {expected}，实际 {len(payload)}")
    challenge = payload[:BBP_BLE_AUTH_CHALLENGE_LEN]
    ts_ms = struct.unpack_from(">Q", payload, BBP_BLE_AUTH_CHALLENGE_LEN)[0]
    return AuthChallengePayload(challenge=challenge, timestamp_ms=ts_ms)


def encode_auth_proof_frame(
    nonce: bytes,
    proof: bytes,
    *,
    is_companion_confirm: bool = False,
) -> bytes:
    """编码认证证明帧（挂件上报或伴侣双向确认）。"""
    if len(nonce) != BBP_BLE_AUTH_NONCE_LEN:
        raise ProtocolFramingError("auth_proof 随机数长度必须为 8 字节")
    if len(proof) != BBP_BLE_AUTH_PROOF_LEN:
        raise ProtocolFramingError("auth_proof 证明标签长度必须为 32 字节")
    flags = BbpBleFlags.END_OF_STREAM if is_companion_confirm else BbpBleFlags.NONE
    return encode_ble_frame(BbpBleFrameType.AUTH_PROOF, nonce + proof, flags=flags)


def decode_auth_proof_payload(
    payload: bytes, *, flags: BbpBleFlags = BbpBleFlags.NONE
) -> AuthProofPayload:
    """解码认证证明载荷。"""
    expected = BBP_BLE_AUTH_NONCE_LEN + BBP_BLE_AUTH_PROOF_LEN
    if len(payload) != expected:
        raise ProtocolFramingError(f"auth_proof 载荷长度应为 {expected}，实际 {len(payload)}")
    return AuthProofPayload(
        nonce=payload[:BBP_BLE_AUTH_NONCE_LEN],
        proof=payload[BBP_BLE_AUTH_NONCE_LEN:],
        is_companion_confirm=bool(flags & BbpBleFlags.END_OF_STREAM),
    )


def encode_gesture_frame(
    gesture: BbpBleGesture | int,
    *,
    button_index: int | None = None,
    flags: BbpBleFlags = BbpBleFlags.NONE,
) -> bytes:
    """编码物理按键与手势帧。"""
    try:
        g = BbpBleGesture(int(gesture))
    except ValueError as exc:
        raise ProtocolFramingError(f"未知手势枚举值: {gesture!r}") from exc
    body = bytes([int(g)]) if button_index is None else bytes([int(g), button_index & 0xFF])
    return encode_ble_frame(BbpBleFrameType.GESTURE, body, flags=flags)


def decode_gesture_payload(payload: bytes) -> GesturePayload:
    """解码手势帧载荷。"""
    if not (1 <= len(payload) <= 2):
        raise ProtocolFramingError(f"gesture 帧载荷长度非法: {len(payload)}")
    try:
        g = BbpBleGesture(payload[0])
    except ValueError as exc:
        raise ProtocolFramingError(f"未知手势类型码: {payload[0]}") from exc
    btn_idx = payload[1] if len(payload) == 2 else None
    return GesturePayload(gesture=g, button_index=btn_idx)


def encode_approval_prompt_frame(prompt: ApprovalPromptPayload) -> bytes:
    """编码待审批提示帧。"""
    id_bytes = prompt.approval_id.encode("utf-8")
    sum_bytes = prompt.summary.encode("utf-8")
    if not id_bytes or len(id_bytes) > 64 or len(sum_bytes) > 160:
        raise ProtocolFramingError("approval_prompt 字段为空或超出单包长度限制")
    body = (
        struct.pack(">BBHB", len(id_bytes), len(sum_bytes), prompt.ttl_seconds, prompt.risk_level)
        + id_bytes
        + sum_bytes
    )
    return encode_ble_frame(BbpBleFrameType.APPROVAL_PROMPT, body)


def decode_approval_prompt_payload(payload: bytes) -> ApprovalPromptPayload:
    """解码待审批提示帧载荷。"""
    if len(payload) < 5:
        raise ProtocolFramingError("approval_prompt 载荷长度不足 5 字节")
    id_len, sum_len, ttl_s, risk = struct.unpack_from(">BBHB", payload, 0)
    if id_len == 0 or 5 + id_len + sum_len != len(payload):
        raise ProtocolFramingError("approval_prompt 载荷字段长度不匹配")
    approval_id = payload[5 : 5 + id_len].decode("utf-8")
    summary = payload[5 + id_len : 5 + id_len + sum_len].decode("utf-8")
    return ApprovalPromptPayload(
        approval_id=approval_id,
        summary=summary,
        ttl_seconds=ttl_s,
        risk_level=risk,
    )


def encode_audio_chunk_frame(
    seq: int,
    data: bytes,
    *,
    end_of_stream: bool = False,
    offline_replay: bool = False,
    encrypted: bool = False,
) -> bytes:
    """编码单个音频分片帧（2 字节大端序号 + 音频分片）。"""
    if not 0 <= seq <= 0xFFFF:
        raise ProtocolFramingError(f"audio_chunk 序号越界: {seq}")
    flags = BbpBleFlags.NONE
    if end_of_stream:
        flags |= BbpBleFlags.END_OF_STREAM
    if encrypted:
        flags |= BbpBleFlags.ENCRYPTED
    if offline_replay:
        flags |= BbpBleFlags.OFFLINE_REPLAY
    payload = struct.pack(">H", seq) + data
    return encode_ble_frame(BbpBleFrameType.AUDIO_CHUNK, payload, flags=flags)


def decode_audio_chunk_payload(
    payload: bytes,
    *,
    flags: BbpBleFlags = BbpBleFlags.NONE,
) -> AudioChunkPayload:
    """解码音频分片载荷。"""
    if len(payload) < BBP_BLE_AUDIO_SEQ_LEN:
        raise ProtocolFramingError("audio_chunk 载荷长度不足 2 字节序号头")
    seq = struct.unpack_from(">H", payload, 0)[0]
    return AudioChunkPayload(
        seq=seq,
        data=payload[BBP_BLE_AUDIO_SEQ_LEN:],
        end_of_stream=bool(flags & BbpBleFlags.END_OF_STREAM),
        offline_replay=bool(flags & BbpBleFlags.OFFLINE_REPLAY),
    )


def pack_audio_chunks(
    audio_bytes: bytes,
    *,
    mtu: int,
    offline_replay: bool = False,
    frame_bytes: int = 0,
    seal_overhead_bytes: int = 0,
) -> list[bytes]:
    """按当前协商 ATT MTU 与单帧 244B 上限将完整音频切片为有序 ``audio_chunk`` 帧序列。"""
    if seal_overhead_bytes < 0:
        raise ValueError("seal_overhead_bytes 不能为负")
    max_write = min(max_att_payload(mtu), BBP_BLE_MAX_FRAME_BYTES) - seal_overhead_bytes
    room = max_write - BBP_BLE_HEADER_LEN - BBP_BLE_AUDIO_SEQ_LEN
    if room <= 0:
        raise ProtocolFramingError(f"ATT_MTU={mtu} 扣除密封开销后无法容纳音频分片头")
    if frame_bytes > 0 and not offline_replay and room >= frame_bytes:
        # 实时音频流尽量按整数编码帧对齐打包，减少解码端半帧等待
        room = (room // frame_bytes) * frame_bytes

    if not audio_bytes:
        return [
            encode_audio_chunk_frame(0, b"", end_of_stream=True, offline_replay=offline_replay)
        ]

    chunks: list[bytes] = []
    offset = 0
    seq = 0
    total = len(audio_bytes)
    while offset < total:
        piece = audio_bytes[offset : offset + room]
        offset += len(piece)
        eos = offset >= total
        chunks.append(
            encode_audio_chunk_frame(
                seq & 0xFFFF,
                piece,
                end_of_stream=eos,
                offline_replay=offline_replay,
            )
        )
        seq += 1
    return chunks


class AudioChunkReassembler:
    """BBP-BLE/1.0 有序音频分片重组器（校验单调序号、总长上限与流尾标志）。"""

    def __init__(self, *, max_bytes: int = 2 * 1024 * 1024) -> None:
        self.max_bytes = max_bytes
        self._buf = bytearray()
        self._expected_seq = 0
        self._active = False
        self._offline_replay = False

    @property
    def buffered_bytes(self) -> int:
        return len(self._buf)

    def reset(self) -> None:
        self._buf.clear()
        self._expected_seq = 0
        self._active = False
        self._offline_replay = False

    def feed(self, frame: BbpBleFrame) -> tuple[bytes, bool] | None:
        """喂入单条 ``AUDIO_CHUNK`` 帧；遇到 ``END_OF_STREAM`` 返回音频与离线标记。"""
        if frame.frame_type != BbpBleFrameType.AUDIO_CHUNK:
            raise ProtocolFramingError("AudioChunkReassembler 仅接受 audio_chunk 帧")
        chunk = decode_audio_chunk_payload(frame.payload, flags=frame.flags)
        if not self._active:
            if chunk.seq != 0:
                raise ProtocolFramingError(f"音频分片首包序号必须为 0，实际为 {chunk.seq}")
            self._active = True
            self._offline_replay = chunk.offline_replay
        else:
            if chunk.seq != (self._expected_seq & 0xFFFF):
                self.reset()
                raise ProtocolFramingError(
                    f"音频分片错序：期望 {self._expected_seq & 0xFFFF}，实际 {chunk.seq}"
                )
            if chunk.offline_replay != self._offline_replay:
                self.reset()
                raise ProtocolFramingError("同一音频流中的 offline_replay 标志位不一致")

        if len(self._buf) + len(chunk.data) > self.max_bytes:
            self.reset()
            raise ProtocolFramingError(f"音频重组总长超出上限 {self.max_bytes} 字节")

        self._buf.extend(chunk.data)
        self._expected_seq += 1
        if not chunk.end_of_stream:
            return None

        result = bytes(self._buf)
        is_offline = self._offline_replay
        self.reset()
        return result, is_offline


def encode_queue_ack_frame(ack: QueueAckPayload) -> bytes:
    """编码离线队列查询、拉取、段元数据或清理确认帧。"""
    if ack.op == BbpBleQueueOp.SEGMENT_META:
        info = ack.segment_info
        if info is None:
            raise ProtocolFramingError("SEGMENT_META 帧必须携带 segment_info")
        body = struct.pack(
            ">BHBHBHHIQ",
            int(ack.op),
            info.segment_id,
            int(info.codec),
            info.sample_rate_hz,
            info.channels,
            info.frame_bytes,
            info.frame_duration_us,
            info.total_bytes,
            info.start_unix_ms,
        )
        return encode_ble_frame(BbpBleFrameType.QUEUE_ACK, body)
    body = struct.pack(">BH", int(ack.op), ack.segment_id & 0xFFFF)
    return encode_ble_frame(BbpBleFrameType.QUEUE_ACK, body)


def decode_queue_ack_payload(payload: bytes) -> QueueAckPayload:
    """解码离线队列操作与确认帧载荷。"""
    if len(payload) < 3:
        raise ProtocolFramingError("queue_ack 载荷长度不足 3 字节")
    try:
        op = BbpBleQueueOp(payload[0])
    except ValueError as exc:
        raise ProtocolFramingError(f"未知 queue_ack 操作码: {payload[0]}") from exc
    seg_id = struct.unpack_from(">H", payload, 1)[0]
    if op == BbpBleQueueOp.SEGMENT_META:
        if len(payload) != 23:
            raise ProtocolFramingError(f"SEGMENT_META 载荷长度应为 23 字节，实际 {len(payload)}")
        _, s_id, codec_val, sr, ch, fb, fd, total_b, unix_ms = struct.unpack_from(
            ">BHBHBHHIQ", payload, 0
        )
        try:
            codec = BbpLiteCodec(codec_val)
        except ValueError as exc:
            raise ProtocolFramingError(f"未知音频编码值: {codec_val}") from exc
        info = OfflineSegmentInfo(
            segment_id=s_id,
            codec=codec,
            sample_rate_hz=sr,
            channels=ch,
            frame_bytes=fb,
            frame_duration_us=fd,
            total_bytes=total_b,
            start_unix_ms=unix_ms,
        )
        return QueueAckPayload(op=op, segment_id=s_id, segment_info=info)
    return QueueAckPayload(op=op, segment_id=seg_id)


def encode_bot_switch_frame(sw: BotSwitchPayload) -> bytes:
    """编码智能体切换帧。"""
    id_bytes = sw.bot_id.encode("utf-8")
    if len(id_bytes) > 64:
        raise ProtocolFramingError("bot_id 长度超出 64 字节上限")
    body = struct.pack(">BBB", int(sw.action), sw.bot_index & 0xFF, len(id_bytes)) + id_bytes
    return encode_ble_frame(BbpBleFrameType.BOT_SWITCH, body)


def decode_bot_switch_payload(payload: bytes) -> BotSwitchPayload:
    """解码智能体切换帧载荷。"""
    if len(payload) < 3:
        raise ProtocolFramingError("bot_switch 载荷长度不足 3 字节")
    try:
        action = BbpBleBotSwitchAction(payload[0])
    except ValueError as exc:
        raise ProtocolFramingError(f"未知 bot_switch 动作码: {payload[0]}") from exc
    bot_index = payload[1]
    id_len = payload[2]
    if 3 + id_len != len(payload):
        raise ProtocolFramingError("bot_switch 载荷长度不匹配")
    bot_id = payload[3 : 3 + id_len].decode("utf-8") if id_len else ""
    return BotSwitchPayload(action=action, bot_index=bot_index, bot_id=bot_id)


def encode_error_frame(
    origin_frame_type: int,
    error_code: BbpBleErrorCode | int,
    detail: str = "",
) -> bytes:
    """编码结构化错误回执帧。"""
    detail_bytes = detail.encode("utf-8")[:128]
    body = (
        struct.pack(">BHB", origin_frame_type & 0xFF, int(error_code) & 0xFFFF, len(detail_bytes))
        + detail_bytes
    )
    return encode_ble_frame(BbpBleFrameType.ERROR, body)


def decode_error_payload(payload: bytes) -> ErrorPayload:
    """解码结构化错误回执载荷。"""
    if len(payload) < 4:
        raise ProtocolFramingError("error 帧载荷长度不足 4 字节")
    origin, code, dlen = struct.unpack_from(">BHB", payload, 0)
    if 4 + dlen != len(payload):
        raise ProtocolFramingError("error 帧说明长度不匹配")
    detail = payload[4 : 4 + dlen].decode("utf-8", errors="replace") if dlen else ""
    return ErrorPayload(origin_frame_type=origin, error_code=code, detail=detail)


def decode_typed_frame(
    raw: bytes,
    *,
    sealer: Any | None = None,
) -> tuple[BbpBleFrame, DecodedPayload]:
    """一次解码 BBP-BLE/1.0 帧头与对应类型的强类型载荷；遇到加密帧时经 ``sealer`` 自动验签解密。"""
    frame = decode_ble_frame(raw)
    if frame.flags & BbpBleFlags.ENCRYPTED:
        if sealer is None:
            raise ProtocolFramingError("加密帧必须先经 bb-ble-seal-v1 解密后再解析载荷")
        frame = sealer.unseal_frame(raw)
    ft = frame.frame_type
    if ft == BbpBleFrameType.PING:
        ts = struct.unpack_from(">I", frame.payload, 0)[0] if len(frame.payload) >= 4 else 0
        return frame, PingPayload(timestamp_ms=ts)
    if ft == BbpBleFrameType.STATUS:
        return frame, decode_status_payload(frame.payload)
    if ft == BbpBleFrameType.AUTH_CHALLENGE:
        return frame, decode_auth_challenge_payload(frame.payload)
    if ft == BbpBleFrameType.AUTH_PROOF:
        return frame, decode_auth_proof_payload(frame.payload, flags=frame.flags)
    if ft == BbpBleFrameType.GESTURE:
        return frame, decode_gesture_payload(frame.payload)
    if ft == BbpBleFrameType.APPROVAL_PROMPT:
        return frame, decode_approval_prompt_payload(frame.payload)
    if ft == BbpBleFrameType.AUDIO_CHUNK:
        return frame, decode_audio_chunk_payload(frame.payload, flags=frame.flags)
    if ft == BbpBleFrameType.QUEUE_ACK:
        return frame, decode_queue_ack_payload(frame.payload)
    if ft == BbpBleFrameType.BOT_SWITCH:
        return frame, decode_bot_switch_payload(frame.payload)
    if ft == BbpBleFrameType.ERROR:
        return frame, decode_error_payload(frame.payload)
    raise ProtocolFramingError(f"无法分发的帧类型: {ft!r}")
