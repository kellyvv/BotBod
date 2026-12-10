"""BotBod 自主 ``BBP-BLE/1.0`` 规范虚拟蓝牙挂件外设仿真器。

完整模拟 ``firmware/botbod-zephyr/`` 的物理空口行为，专供离线高保真联调与故障注入测试：
- 暴露 BotBod 自主 GATT 主服务与 Control / Data / Console 三特征及 BAS / DIS 标准服务；
- ``ping`` / ``status`` 探活与恢复模式告警分支；
- ``bb-ble-auth-v1`` 双向设备证明（含 ``NOT_PROVISIONED``、``BUSY``、证明篡改注入）；
- ``bb-ble-seal-v1``（零三方依赖 HMAC-SHA256-CTR + HMAC-SHA256-128）会话加密帧验证；
- 离线音频队列认证门控（未认证隐匿段数返回 0，未认证拉取/清理返回 ``AUTH_REQUIRED``）；
- 按协商 ``ATT_MTU`` 分片传输离线与实时 ``audio_chunk``，支持实时 ``ptt_press`` 抢占中止离线流；
- 支持审批提示下发与物理审批按键确认/拒绝、双按切智能体事件触发。
"""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass

from .auth import (
    compute_auth_proof,
    derive_auth_key,
    verify_companion_confirm_proof,
)
from .constants import (
    BBP_AUDIO_DEFAULT_CHANNELS,
    BBP_AUDIO_DEFAULT_SAMPLE_RATE_HZ,
    BBP_BLE_AUTH_NONCE_LEN,
    BBP_BLE_CONSOLE_UUID,
    BBP_BLE_CONTROL_UUID,
    BBP_BLE_DATA_UUID,
    BBP_BLE_SEAL_DIR_COMPANION_TO_PENDANT,
    BBP_BLE_SEAL_DIR_PENDANT_TO_COMPANION,
    BBP_BLE_SEAL_TAG_LEN,
    BBP_BLE_SERVICE_UUID,
    BBP_LC3_DEFAULT_FRAME_BYTES,
    BBP_LC3_DEFAULT_FRAME_US,
    BBP_LC3_SYNC_BYTE,
    BLE_BAS_BATTERY_LEVEL_UUID16,
    BLE_BAS_SERVICE_UUID16,
    BLE_DIS_FIRMWARE_REVISION_UUID16,
    BLE_DIS_MANUFACTURER_NAME_UUID16,
    BLE_DIS_MODEL_NUMBER_UUID16,
    BLE_DIS_SERVICE_UUID16,
    BbpBleBotSwitchAction,
    BbpBleDeviceMode,
    BbpBleErrorCode,
    BbpBleFlags,
    BbpBleFrameType,
    BbpBleGesture,
    BbpBleQueueOp,
    BbpBleStatusFlag,
    BbpLiteCodec,
)
from .exceptions import ProtocolFramingError, SessionSealError
from .framing import (
    ApprovalPromptPayload,
    AuthChallengePayload,
    AuthProofPayload,
    BotSwitchPayload,
    OfflineSegmentInfo,
    PingPayload,
    QueueAckPayload,
    StatusPayload,
    decode_ble_frame,
    decode_typed_frame,
    encode_auth_proof_frame,
    encode_bot_switch_frame,
    encode_error_frame,
    encode_gesture_frame,
    encode_queue_ack_frame,
    encode_status_frame,
    pack_audio_chunks,
)
from .gatt import InMemoryGattTransport, normalize_uuid
from .session_seal import BleSessionSealer


def build_synthetic_lc3_frames(frame_count: int, frame_bytes: int = 40) -> bytes:
    """构造带固定同步标记 ``0xA5`` 的确定性测试 LC3 音频帧序列。"""
    if frame_count < 0 or frame_bytes < 20:
        raise ValueError("LC3 测试帧参数非法")
    out = bytearray()
    for idx in range(frame_count):
        frame = bytearray(frame_bytes)
        frame[0] = BBP_LC3_SYNC_BYTE
        frame[1] = idx & 0xFF
        for pos in range(2, frame_bytes):
            frame[pos] = (idx * 17 + pos) & 0xFF
        out.extend(frame)
    return bytes(out)


def build_synthetic_opus_frames(frame_count: int, frame_bytes: int = 80) -> bytes:
    """构造固定帧长的确定性测试 Opus 音频帧序列。"""
    if frame_count < 0 or frame_bytes < 8:
        raise ValueError("Opus 测试帧参数非法")
    out = bytearray()
    for idx in range(frame_count):
        frame = bytearray(frame_bytes)
        frame[0] = 0xFC
        frame[1] = idx & 0xFF
        for pos in range(2, frame_bytes):
            frame[pos] = (idx * 13 + pos) & 0xFF
        out.extend(frame)
    return bytes(out)


@dataclass
class VirtualOfflineSegment:
    """虚拟挂件本地环形队列中的离线音频段。"""

    segment_id: int
    data: bytes
    codec: BbpLiteCodec = BbpLiteCodec.LC3
    sample_rate_hz: int = BBP_AUDIO_DEFAULT_SAMPLE_RATE_HZ
    channels: int = BBP_AUDIO_DEFAULT_CHANNELS
    frame_bytes: int = BBP_LC3_DEFAULT_FRAME_BYTES
    frame_duration_us: int = BBP_LC3_DEFAULT_FRAME_US
    start_unix_ms: int = 1796335200000

    def to_segment_info(self) -> OfflineSegmentInfo:
        return OfflineSegmentInfo(
            segment_id=self.segment_id,
            codec=self.codec,
            sample_rate_hz=self.sample_rate_hz,
            channels=self.channels,
            frame_bytes=self.frame_bytes,
            frame_duration_us=self.frame_duration_us,
            total_bytes=len(self.data),
            start_unix_ms=self.start_unix_ms,
        )


class VirtualBbpBlePeripheral:
    """严格对齐 ``BBP-BLE/1.0`` 规范的虚拟蓝牙挂件状态机。"""

    def __init__(
        self,
        transport: InMemoryGattTransport,
        *,
        device_id: str = "bb-pendant-01",
        psk: bytes | None = bytes.fromhex("11" * 32),
        battery_pct: int = 92,
        manufacturer: str = "BotBod Open Hardware",
        model_number: str = "BotBod-Pendant-v1",
        firmware_version: tuple[int, int, int] = (1, 0, 0),
        chunk_yield_delay_s: float = 0.001,
        require_sealed: bool = True,
    ) -> None:
        self.transport = transport
        self.device_id = device_id
        self.psk = psk
        self.battery_pct = battery_pct
        self.manufacturer = manufacturer
        self.model_number = model_number
        self.firmware_version = firmware_version
        self.chunk_yield_delay_s = chunk_yield_delay_s
        self.require_sealed = require_sealed

        # 运行状态
        self.mode: int = BbpBleDeviceMode.IDLE
        self.authenticated = False
        self.recovery_mode = False
        self.active_bot_index = 0
        self.bot_ids: list[str] = ["bot-alpha", "bot-beta", "bot-gamma"]
        self.segments: list[VirtualOfflineSegment] = []
        self.ack_clear_count = 0
        self.pending_approval: ApprovalPromptPayload | None = None
        self.received_sealed_frames: list[bytes] = []
        self.received_sealed_typed: list[tuple[BbpBleFrameType, bytes]] = []

        # 故障注入开关
        self.busy_challenges_remaining = 0
        self.corrupt_next_proof = False
        self.reject_next_companion_confirm = False

        # 内部握手与后台流任务状态
        self._pending_challenge: bytes | None = None
        self._pending_device_nonce: bytes | None = None
        self._sealer: BleSessionSealer | None = None
        self._stream_task: asyncio.Task[None] | None = None
        self._stream_generation = 0

        transport.bind_peripheral(self)

    def get_services_catalog(self) -> dict[str, set[str]]:
        return {
            BBP_BLE_SERVICE_UUID: {
                BBP_BLE_CONTROL_UUID,
                BBP_BLE_DATA_UUID,
                BBP_BLE_CONSOLE_UUID,
            },
            f"0x{BLE_BAS_SERVICE_UUID16:04X}": {f"0x{BLE_BAS_BATTERY_LEVEL_UUID16:04X}"},
            f"0x{BLE_DIS_SERVICE_UUID16:04X}": {
                f"0x{BLE_DIS_MANUFACTURER_NAME_UUID16:04X}",
                f"0x{BLE_DIS_MODEL_NUMBER_UUID16:04X}",
                f"0x{BLE_DIS_FIRMWARE_REVISION_UUID16:04X}",
            },
        }

    def set_recovery_mode(self, enabled: bool = True) -> None:
        self.recovery_mode = enabled
        if enabled:
            self.authenticated = False
            self.mode = BbpBleDeviceMode.RECOVERY
        elif self.mode == BbpBleDeviceMode.RECOVERY:
            self.mode = BbpBleDeviceMode.IDLE

    def add_offline_segment(self, segment: VirtualOfflineSegment) -> None:
        self.segments.append(segment)

    def _build_status(self) -> StatusPayload:
        flags = BbpBleStatusFlag.NONE
        if self.recovery_mode:
            flags |= BbpBleStatusFlag.RECOVERY
        if self.authenticated:
            flags |= BbpBleStatusFlag.AUTHENTICATED
        return StatusPayload(
            battery_pct=self.battery_pct,
            fw_major=self.firmware_version[0],
            fw_minor=self.firmware_version[1],
            fw_patch=self.firmware_version[2],
            offline_segments=len(self.segments) if self.authenticated else 0,
            mode=BbpBleDeviceMode.RECOVERY if self.recovery_mode else self.mode,
            error_code=0,
            active_bot=self.active_bot_index,
            status_flags=int(flags),
        )

    async def on_connected(self) -> None:
        # 每次重连清零连接级认证与密封状态
        self.authenticated = False
        self._pending_challenge = None
        self._pending_device_nonce = None
        self._sealer = None
        self._stream_generation += 1

    async def on_disconnected(self) -> None:
        self.authenticated = False
        self._pending_challenge = None
        self._pending_device_nonce = None
        self._sealer = None
        self._stream_generation += 1
        await self._cancel_active_stream()

    async def _cancel_active_stream(self) -> None:
        current = asyncio.current_task()
        if self._stream_task is not None and not self._stream_task.done():
            self._stream_task.cancel()
            if self._stream_task is not current:
                try:
                    await self._stream_task
                except asyncio.CancelledError:
                    pass
        self._stream_task = None

    async def on_read_characteristic(self, char_uuid: str) -> bytes:
        target = normalize_uuid(char_uuid)
        if target == normalize_uuid(BLE_BAS_BATTERY_LEVEL_UUID16):
            return bytes([self.battery_pct])
        if target == normalize_uuid(BLE_DIS_MANUFACTURER_NAME_UUID16):
            return self.manufacturer.encode("utf-8")
        if target == normalize_uuid(BLE_DIS_MODEL_NUMBER_UUID16):
            return self.model_number.encode("utf-8")
        if target == normalize_uuid(BLE_DIS_FIRMWARE_REVISION_UUID16):
            maj, minor, patch = self.firmware_version
            return f"{maj}.{minor}.{patch}".encode()
        return b""

    async def on_data_write(self, data: bytes) -> None:
        _ = data

    async def on_console_write(self, data: bytes) -> None:
        cmd = data.decode("utf-8", errors="replace").strip()
        if cmd == "botbod status":
            reply = f"botbod: mode={self.mode} offline={len(self.segments)}"
            await self.transport.notify_console(reply.encode("utf-8"))

    async def _emit_control(self, raw_plain_frame: bytes, *, force_plain: bool = False) -> None:
        """发送控制通知；认证完成后自动走 ``bb-ble-seal-v1`` 加密，握手帧可显式保持明文。"""
        if not force_plain and self.authenticated and self._sealer is not None:
            _, sealed = self._sealer.seal_raw_frame(raw_plain_frame)
            await self.transport.notify_control(sealed)
        else:
            await self.transport.notify_control(raw_plain_frame)

    async def _emit_data(self, raw_plain_frame: bytes) -> None:
        """发送音频数据通知；认证完成后自动走 ``bb-ble-seal-v1`` 加密。"""
        if self.authenticated and self._sealer is not None:
            _, sealed = self._sealer.seal_raw_frame(raw_plain_frame)
            await self.transport.notify_data(sealed)
        else:
            await self.transport.notify_data(raw_plain_frame)

    async def on_control_write(self, data: bytes) -> None:
        try:
            raw_frame = decode_ble_frame(data)
        except ProtocolFramingError as exc:
            await self._emit_control(
                encode_error_frame(0, BbpBleErrorCode.INVALID_VALUE, str(exc))
            )
            return

        if raw_frame.flags & BbpBleFlags.ENCRYPTED:
            if not self.authenticated or self._sealer is None:
                await self._emit_control(
                    encode_error_frame(
                        int(raw_frame.frame_type),
                        BbpBleErrorCode.AUTH_REQUIRED,
                        "encrypted frame before auth",
                    ),
                    force_plain=True,
                )
                return
            try:
                plain_frame = self._sealer.unseal_frame(data)
            except SessionSealError as exc:
                await self._emit_control(
                    encode_error_frame(
                        int(raw_frame.frame_type), BbpBleErrorCode.INSECURE, str(exc)
                    )
                )
                return
            self.received_sealed_frames.append(plain_frame.payload)
            self.received_sealed_typed.append((plain_frame.frame_type, plain_frame.payload))
            raw_bytes = plain_frame.to_bytes()
        else:
            if (
                self.require_sealed
                and self.authenticated
                and raw_frame.frame_type
                not in (
                    BbpBleFrameType.PING,
                    BbpBleFrameType.AUTH_CHALLENGE,
                    BbpBleFrameType.AUTH_PROOF,
                )
            ):
                await self._emit_control(
                    encode_error_frame(
                        int(raw_frame.frame_type),
                        BbpBleErrorCode.INSECURE,
                        "sealed session required",
                    )
                )
                return
            raw_bytes = data

        try:
            frame, parsed = decode_typed_frame(raw_bytes)
        except ProtocolFramingError as exc:
            await self._emit_control(
                encode_error_frame(
                    int(raw_frame.frame_type), BbpBleErrorCode.INVALID_VALUE, str(exc)
                )
            )
            return

        if isinstance(parsed, PingPayload):
            await self._emit_control(
                encode_status_frame(self._build_status()),
                force_plain=not (raw_frame.flags & BbpBleFlags.ENCRYPTED),
            )
            return

        if self.recovery_mode:
            await self._emit_control(
                encode_error_frame(
                    int(frame.frame_type),
                    BbpBleErrorCode.RECOVERY_MODE,
                    "recovery mode active",
                ),
                force_plain=True,
            )
            return

        if isinstance(parsed, AuthChallengePayload):
            await self._handle_auth_challenge(parsed)
        elif isinstance(parsed, AuthProofPayload):
            await self._handle_companion_auth_confirm(parsed)
        elif isinstance(parsed, QueueAckPayload):
            await self._handle_queue_ack(parsed)
        elif isinstance(parsed, ApprovalPromptPayload):
            await self._handle_approval_prompt(parsed)
        elif isinstance(parsed, BotSwitchPayload):
            await self._handle_bot_switch(parsed)
        else:
            await self._emit_control(
                encode_error_frame(
                    int(frame.frame_type), BbpBleErrorCode.UNSUPPORTED, "unsupported frame"
                )
            )

    async def _handle_auth_challenge(self, challenge_msg: AuthChallengePayload) -> None:
        if self.psk is None:
            await self.transport.notify_control(
                encode_error_frame(
                    int(BbpBleFrameType.AUTH_CHALLENGE),
                    BbpBleErrorCode.NOT_PROVISIONED,
                    "psk not provisioned",
                )
            )
            return
        self.authenticated = False
        self._pending_challenge = None
        self._pending_device_nonce = None
        self._sealer = None

        if self.busy_challenges_remaining > 0:
            self.busy_challenges_remaining -= 1
            await self.transport.notify_control(
                encode_error_frame(
                    int(BbpBleFrameType.AUTH_CHALLENGE), BbpBleErrorCode.BUSY, "auth busy"
                )
            )
            return

        dnonce = secrets.token_bytes(BBP_BLE_AUTH_NONCE_LEN)
        self._pending_challenge = challenge_msg.challenge
        self._pending_device_nonce = dnonce
        auth_key = derive_auth_key(self.psk)
        proof = bytearray(
            compute_auth_proof(auth_key, challenge_msg.challenge, self.device_id, dnonce)
        )
        if self.corrupt_next_proof:
            self.corrupt_next_proof = False
            proof[0] ^= 0xFF
        await self.transport.notify_control(
            encode_auth_proof_frame(dnonce, bytes(proof), is_companion_confirm=False)
        )

    async def _handle_companion_auth_confirm(self, proof_msg: AuthProofPayload) -> None:
        if not proof_msg.is_companion_confirm:
            await self.transport.notify_control(
                encode_error_frame(
                    int(BbpBleFrameType.AUTH_PROOF),
                    BbpBleErrorCode.INVALID_VALUE,
                    "missing companion confirm flag",
                )
            )
            return
        if (
            self.psk is None
            or self._pending_challenge is None
            or self._pending_device_nonce is None
        ):
            await self.transport.notify_control(
                encode_error_frame(
                    int(BbpBleFrameType.AUTH_PROOF),
                    BbpBleErrorCode.INVALID_VALUE,
                    "no pending challenge",
                )
            )
            return

        auth_key = derive_auth_key(self.psk)
        ok = (
            not self.reject_next_companion_confirm
            and verify_companion_confirm_proof(
                auth_key,
                self._pending_challenge,
                self.device_id,
                self._pending_device_nonce,
                proof_msg.nonce,
                proof_msg.proof,
            )
        )
        self.reject_next_companion_confirm = False
        if not ok:
            self.authenticated = False
            await self.transport.notify_control(
                encode_error_frame(
                    int(BbpBleFrameType.AUTH_PROOF),
                    BbpBleErrorCode.AUTH_REJECTED,
                    "companion confirm mismatch",
                )
            )
            return

        self.authenticated = True
        self._sealer = BleSessionSealer(
            psk=self.psk,
            device_id=self.device_id,
            challenge=self._pending_challenge,
            device_nonce=self._pending_device_nonce,
            companion_nonce=proof_msg.nonce,
            tx_direction=BBP_BLE_SEAL_DIR_PENDANT_TO_COMPANION,
            rx_direction=BBP_BLE_SEAL_DIR_COMPANION_TO_PENDANT,
        )
        # 本条解锁状态帧为握手尾帧，保持明文通知伴侣完成密钥派生与激活，之后全量走加密通道
        await self._emit_control(encode_status_frame(self._build_status()), force_plain=True)

    async def _handle_queue_ack(self, ack: QueueAckPayload) -> None:
        if ack.op == BbpBleQueueOp.QUERY_STATUS:
            await self._emit_control(encode_status_frame(self._build_status()))
            return

        if not self.authenticated:
            await self._emit_control(
                encode_error_frame(
                    int(BbpBleFrameType.QUEUE_ACK),
                    BbpBleErrorCode.AUTH_REQUIRED,
                    "auth required for offline queue",
                ),
                force_plain=True,
            )
            return

        if ack.op == BbpBleQueueOp.FETCH_SEGMENT:
            if not self.segments:
                await self._emit_control(
                    encode_error_frame(
                        int(BbpBleFrameType.QUEUE_ACK),
                        BbpBleErrorCode.INVALID_VALUE,
                        "no offline segments",
                    )
                )
                return
            if ack.segment_id == 0xFFFF:
                seg = self.segments[0]
            elif ack.segment_id < len(self.segments):
                seg = self.segments[ack.segment_id]
            else:
                seg = None
            if seg is None:
                await self._emit_control(
                    encode_error_frame(
                        int(BbpBleFrameType.QUEUE_ACK),
                        BbpBleErrorCode.INVALID_VALUE,
                        "segment not found",
                    )
                )
                return

            await self._cancel_active_stream()
            self._stream_generation += 1
            gen = self._stream_generation
            await self._emit_control(
                encode_queue_ack_frame(
                    QueueAckPayload(
                        op=BbpBleQueueOp.SEGMENT_META,
                        segment_id=seg.segment_id,
                        segment_info=seg.to_segment_info(),
                    )
                )
            )
            self._stream_task = asyncio.create_task(self._stream_offline_segment(seg, gen))
            return

        if ack.op == BbpBleQueueOp.ACK_CLEAR:
            await self._cancel_active_stream()
            if ack.segment_id == 0xFFFF:
                self.segments.clear()
            else:
                before = len(self.segments)
                self.segments = [s for s in self.segments if s.segment_id != ack.segment_id]
                if len(self.segments) == before:
                    await self._emit_control(
                        encode_error_frame(
                            int(BbpBleFrameType.QUEUE_ACK),
                            BbpBleErrorCode.INVALID_VALUE,
                            "segment_id mismatch",
                        )
                    )
                    return
            self.ack_clear_count += 1
            await self._emit_control(encode_status_frame(self._build_status()))

    async def _handle_approval_prompt(self, prompt: ApprovalPromptPayload) -> None:
        if not self.authenticated:
            await self._emit_control(
                encode_error_frame(
                    int(BbpBleFrameType.APPROVAL_PROMPT),
                    BbpBleErrorCode.AUTH_REQUIRED,
                    "auth required",
                ),
                force_plain=True,
            )
            return
        self.pending_approval = prompt
        self.mode = BbpBleDeviceMode.APPROVAL_PENDING
        await self._emit_control(encode_status_frame(self._build_status()))

    async def _handle_bot_switch(self, sw: BotSwitchPayload) -> None:
        if not self.authenticated:
            await self._emit_control(
                encode_error_frame(
                    int(BbpBleFrameType.BOT_SWITCH),
                    BbpBleErrorCode.AUTH_REQUIRED,
                    "auth required",
                ),
                force_plain=True,
            )
            return
        if sw.action == BbpBleBotSwitchAction.NEXT:
            self.active_bot_index = (self.active_bot_index + 1) % len(self.bot_ids)
        elif sw.action == BbpBleBotSwitchAction.PREV:
            self.active_bot_index = (self.active_bot_index - 1) % len(self.bot_ids)
        elif sw.action == BbpBleBotSwitchAction.REQUEST:
            if sw.bot_id in self.bot_ids:
                self.active_bot_index = self.bot_ids.index(sw.bot_id)
            else:
                self.active_bot_index = sw.bot_index % len(self.bot_ids)
        bot_id = self.bot_ids[self.active_bot_index]
        await self._emit_control(
            encode_bot_switch_frame(
                BotSwitchPayload(
                    action=BbpBleBotSwitchAction.RESULT_OK,
                    bot_index=self.active_bot_index,
                    bot_id=bot_id,
                )
            )
        )

    def _seal_overhead_bytes(self) -> int:
        if self.authenticated and self._sealer is not None:
            return BBP_BLE_SEAL_TAG_LEN
        return 0

    async def _stream_offline_segment(self, seg: VirtualOfflineSegment, generation: int) -> None:
        chunks = pack_audio_chunks(
            seg.data,
            mtu=self.transport.att_mtu,
            offline_replay=True,
            frame_bytes=seg.frame_bytes,
            seal_overhead_bytes=self._seal_overhead_bytes(),
        )
        for chunk in chunks:
            if not self.transport.is_connected or generation != self._stream_generation:
                return
            await self._emit_data(chunk)
            if not self.transport.is_connected or generation != self._stream_generation:
                return
            if self.chunk_yield_delay_s > 0:
                await asyncio.sleep(self.chunk_yield_delay_s)

    async def trigger_ptt_burst(
        self,
        audio_bytes: bytes,
        *,
        frame_bytes: int = BBP_LC3_DEFAULT_FRAME_BYTES,
        button_index: int | None = None,
        send_audio: bool = True,
    ) -> None:
        """触发实时推键语音突发流，并立即抢占中止正在进行的离线录音下载。"""
        self._stream_generation += 1
        await self._cancel_active_stream()

        await self._emit_control(
            encode_gesture_frame(BbpBleGesture.PTT_PRESS, button_index=button_index)
        )
        if send_audio and audio_bytes:
            chunks = pack_audio_chunks(
                audio_bytes,
                mtu=self.transport.att_mtu,
                offline_replay=False,
                frame_bytes=frame_bytes,
                seal_overhead_bytes=self._seal_overhead_bytes(),
            )
            for chunk in chunks:
                if not self.transport.is_connected:
                    return
                await self._emit_data(chunk)
                if self.chunk_yield_delay_s > 0:
                    await asyncio.sleep(self.chunk_yield_delay_s)
        await self._emit_control(
            encode_gesture_frame(BbpBleGesture.PTT_RELEASE, button_index=button_index)
        )

    async def trigger_physical_approval(self, *, approve: bool) -> None:
        """触发挂件端物理按键审批通过或拒绝手势。"""
        gesture = BbpBleGesture.APPROVAL_APPROVE if approve else BbpBleGesture.APPROVAL_DENY
        self.pending_approval = None
        self.mode = BbpBleDeviceMode.IDLE
        await self._emit_control(encode_gesture_frame(gesture))

    async def trigger_double_press_bot_next(self) -> None:
        """触发挂件端物理双按切换至下一个云端智能体。"""
        self.active_bot_index = (self.active_bot_index + 1) % len(self.bot_ids)
        await self._emit_control(encode_gesture_frame(BbpBleGesture.DOUBLE_PRESS))
        await self._emit_control(encode_gesture_frame(BbpBleGesture.BOT_NEXT))
