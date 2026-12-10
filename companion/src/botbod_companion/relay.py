"""BotBod 自主手机蓝牙伴侣中继核心状态机引擎（``BBP-BLE/1.0 ↔ BBP-Lite/1.0``）。

严格保留并强化全链路防丢与安全门控：
1. 建连必须校验 ``ATT_MTU >= 100``，发现 BotBod 自主 GATT 服务与三特征并订阅后探活；
2. 若挂件声明恢复模式（``status.is_recovery`` 或 ``RECOVERY_MODE`` 错误帧），立即切入
   ``RECOVERY_ALERT``、向中枢上报恢复告警并阻断后续认证与队列同步；
3. ``authenticate(psk)`` 执行 ``bb-ble-auth-v1`` 双向证明，挂件证明校验失败绝不下发伴侣确认帧，
   通过后同步初始化 ``bb-ble-seal-v1`` 会话密封引擎；
4. ``sync_offline_queue()`` 严格执行三阶段防丢门控：完整分片重组 → 三层校验原子落盘 →
   ``BBP-Lite/1.0`` 上行送达确认 → 最后下发 ``queue_ack(ACK_CLEAR)``；任何断连、校验失败、
   中枢异常或途中收到 ``ptt_press`` 手势抢占，**绝不发送 ``ACK_CLEAR``**；
5. 支持实时推键语音抢占、物理审批提示与按键闭环（含超时故障闭锁）及物理双按切智能体。
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from .auth import BleAuthResult, perform_ble_auth
from .constants import (
    BBP_AUDIO_DEFAULT_CHANNELS,
    BBP_AUDIO_DEFAULT_SAMPLE_RATE_HZ,
    BBP_BLE_CONTROL_UUID,
    BBP_BLE_DATA_UUID,
    BBP_BLE_DEFAULT_ATT_MTU,
    BBP_BLE_MIN_ATT_MTU,
    BBP_BLE_SEAL_DIR_COMPANION_TO_PENDANT,
    BBP_BLE_SEAL_DIR_PENDANT_TO_COMPANION,
    BBP_BLE_SERVICE_UUID,
    BBP_LC3_DEFAULT_FRAME_BYTES,
    BBP_LC3_DEFAULT_FRAME_MS,
    BbpBleBotSwitchAction,
    BbpBleDeviceMode,
    BbpBleErrorCode,
    BbpBleFlags,
    BbpBleFrameType,
    BbpBleGesture,
    BbpBleQueueOp,
    BbpLiteCodec,
    max_att_payload,
)
from .exceptions import (
    AttMtuExceededError,
    AuthError,
    ClipIntegrityError,
    ClipPreemptedError,
    GattDisconnectedError,
    HubRelayError,
    ProtocolFramingError,
    RecoveryModeError,
    SessionSealError,
)
from .framing import (
    ApprovalPromptPayload,
    AudioChunkReassembler,
    BbpBleFrame,
    BotSwitchPayload,
    DecodedPayload,
    ErrorPayload,
    GesturePayload,
    OfflineSegmentInfo,
    QueueAckPayload,
    StatusPayload,
    decode_ble_frame,
    decode_typed_frame,
    encode_approval_prompt_frame,
    encode_bot_switch_frame,
    encode_ping_frame,
    encode_queue_ack_frame,
)
from .gatt import GattClient, normalize_uuid
from .hub_relay import HubRelayClient, HubTurnReply, RelayedAudioTurn
from .session_seal import BleSessionSealer
from .storage import ClipStore, InMemoryClipStore, OfflineClipRecord


class RelayState(StrEnum):
    """伴侣中继核心运行状态枚举。"""

    DISCONNECTED = "DISCONNECTED"
    CONNECTED = "CONNECTED"
    RECOVERY_ALERT = "RECOVERY_ALERT"
    AUTHENTICATED = "AUTHENTICATED"
    SYNCING_OFFLINE = "SYNCING_OFFLINE"
    LIVE_PTT = "LIVE_PTT"
    ERROR = "ERROR"


@dataclass(frozen=True)
class ProbeResult:
    """``connect_and_probe`` 建连与挂件状态探测结果。"""

    att_mtu: int
    status: StatusPayload
    discovered_services: dict[str, set[str]] = field(default_factory=dict)


@dataclass
class SyncOfflineResult:
    """一次离线音频队列同步的结果摘要。"""

    clips: list[OfflineClipRecord] = field(default_factory=list)
    hub_replies: list[HubTurnReply] = field(default_factory=list)
    cleared: bool = False
    preempted: bool = False
    live_ptt_replies: list[HubTurnReply] = field(default_factory=list)


@dataclass(frozen=True)
class PendingApprovalContext:
    """伴侣侧暂存的待审批防重放上下文。"""

    approval_id: str
    interaction_id: str
    nonce_token: str
    expires_at_ms: int


class CompanionRelay:
    """BotBod 自主手机蓝牙伴侣中继核心引擎。"""

    def __init__(
        self,
        gatt: GattClient,
        hub_relay: HubRelayClient,
        *,
        device_id: str,
        clip_store: ClipStore | None = None,
        desired_mtu: int = BBP_BLE_DEFAULT_ATT_MTU,
        io_timeout_s: float = 5.0,
        bot_roster: tuple[str, ...] = ("bot-alpha", "bot-beta", "bot-gamma"),
    ) -> None:
        self.gatt = gatt
        self.hub_relay = hub_relay
        self.device_id = device_id
        self.clip_store: ClipStore = clip_store or InMemoryClipStore()
        self.desired_mtu = desired_mtu
        self.io_timeout_s = io_timeout_s
        self.bot_roster = bot_roster
        self.active_bot_index = 0

        self.state = RelayState.DISCONNECTED
        self.authenticated = False
        self.probe_result: ProbeResult | None = None
        self.auth_result: BleAuthResult | None = None
        self.sealer: BleSessionSealer | None = None
        self.last_recovery_alert_error: Exception | None = None
        self.pending_approval: PendingApprovalContext | None = None

        self._rx_queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        self._rx_buffer: deque[tuple[str, Any]] = deque()
        self._disconnected = False
        self._deferred_live_ptt_replies: list[HubTurnReply] = []
        self._gatt_disconnect_registered = False

    def _ensure_disconnect_hook(self) -> None:
        if not self._gatt_disconnect_registered:
            self.gatt.register_disconnect_callback(self._on_gatt_disconnected)
            self._gatt_disconnect_registered = True

    def _on_gatt_disconnected(self, reason: str) -> None:
        self._disconnected = True
        self.authenticated = False
        self.auth_result = None
        self.sealer = None
        if self.state != RelayState.RECOVERY_ALERT:
            self.state = RelayState.DISCONNECTED
        self._rx_queue.put_nowait(("disconnected", reason))

    def _on_control_notify(self, raw: bytes) -> None:
        try:
            raw_frame = decode_ble_frame(raw)
            if self.authenticated and self.sealer is not None:
                # 认证完成后强制要求控制帧已加密，拦截任何明文降级帧（恢复模式告警除外）
                if not (raw_frame.flags & BbpBleFlags.ENCRYPTED):
                    if raw_frame.frame_type not in (
                        BbpBleFrameType.ERROR,
                        BbpBleFrameType.STATUS,
                    ):
                        raise SessionSealError("已认证会话拒绝未加密控制明文帧")
                    _, maybe_payload = decode_typed_frame(raw)
                    is_recovery_ctrl = (
                        isinstance(maybe_payload, StatusPayload) and maybe_payload.is_recovery
                    ) or (
                        isinstance(maybe_payload, ErrorPayload)
                        and maybe_payload.error_code == BbpBleErrorCode.RECOVERY_MODE
                    )
                    if not is_recovery_ctrl:
                        raise SessionSealError("已认证会话拒绝未加密控制明文帧")
                    self._rx_queue.put_nowait(("ctrl", maybe_payload))
                    return
                _, payload = decode_typed_frame(raw, sealer=self.sealer)
            else:
                _, payload = decode_typed_frame(raw)
            self._rx_queue.put_nowait(("ctrl", payload))
        except Exception as exc:
            self._rx_queue.put_nowait(("error", exc))

    def _on_data_notify(self, raw: bytes) -> None:
        limit = max_att_payload(self.gatt.att_mtu)
        if len(raw) > limit:
            self._rx_queue.put_nowait(
                ("error", AttMtuExceededError(f"收到超限数据通知 {len(raw)} > {limit}"))
            )
            return
        try:
            frame = decode_ble_frame(raw)
            if self.authenticated and self.sealer is not None:
                if not (frame.flags & BbpBleFlags.ENCRYPTED):
                    raise SessionSealError("已认证会话拒绝未加密音频明文帧")
                frame = self.sealer.unseal_frame(raw)
            elif frame.flags & BbpBleFlags.ENCRYPTED:
                raise SessionSealError("未认证会话收到非法加密数据帧")
            self._rx_queue.put_nowait(("data", frame))
        except Exception as exc:
            self._rx_queue.put_nowait(("error", exc))

    async def _write_control_frame(self, raw_plain_frame: bytes) -> None:
        """认证后自动通过 ``bb-ble-seal-v1`` 加密全部上行控制帧；未认证时仅允许明文探活/握手。"""
        if self.authenticated and self.sealer is not None:
            _, sealed = self.sealer.seal_raw_frame(raw_plain_frame)
            await self.gatt.write_control(sealed)
        else:
            await self.gatt.write_control(raw_plain_frame)

    def _drain_rx_queue(self) -> None:
        self._rx_buffer.clear()
        self._deferred_live_ptt_replies.clear()
        while not self._rx_queue.empty():
            try:
                self._rx_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    def _push_back_rx_event(self, kind: str, payload: Any) -> None:
        self._rx_buffer.appendleft((kind, payload))

    def _drain_ready_events_to_list(self) -> list[tuple[str, Any]]:
        staged = list(self._rx_buffer)
        self._rx_buffer.clear()
        while not self._rx_queue.empty():
            try:
                staged.append(self._rx_queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        return staged

    async def _next_rx_event(self, timeout: float | None = None) -> tuple[str, Any]:
        if self._rx_buffer:
            kind, payload = self._rx_buffer.popleft()
        else:
            wait_timeout = self.io_timeout_s if timeout is None else timeout
            try:
                kind, payload = await asyncio.wait_for(self._rx_queue.get(), timeout=wait_timeout)
            except TimeoutError as exc:
                raise ProtocolFramingError("等待挂件 GATT 通知超时") from exc
        if kind == "disconnected":
            raise GattDisconnectedError(f"底层蓝牙链路已断开: {payload}")
        if kind == "error":
            if self._disconnected or not self.gatt.is_connected:
                raise GattDisconnectedError("底层蓝牙链路在收包期间已断开") from payload
            raise payload
        return kind, payload

    async def _next_control_event(self, timeout: float | None = None) -> DecodedPayload:
        while True:
            kind, payload = await self._next_rx_event(timeout=timeout)
            if kind == "ctrl":
                if isinstance(payload, StatusPayload) and payload.is_recovery:
                    raise await self._enter_recovery_alert(payload.mode, "挂件状态上报恢复模式")
                if (
                    isinstance(payload, ErrorPayload)
                    and payload.error_code == BbpBleErrorCode.RECOVERY_MODE
                ):
                    raise await self._enter_recovery_alert(
                        BbpBleDeviceMode.RECOVERY, payload.detail
                    )
                return payload

    def _raise_if_recovery(self) -> None:
        if self.state == RelayState.RECOVERY_ALERT:
            raise RecoveryModeError(BbpBleDeviceMode.RECOVERY, "当前会话处于恢复告警闭锁态")

    def _restore_idle_state(self) -> None:
        if self.state == RelayState.RECOVERY_ALERT:
            self.authenticated = False
            return
        if self._disconnected or not self.gatt.is_connected:
            self.authenticated = False
            self.auth_result = None
            self.sealer = None
            self.state = RelayState.DISCONNECTED
            return
        self.state = RelayState.AUTHENTICATED if self.authenticated else RelayState.CONNECTED

    async def _enter_recovery_alert(self, mode: int, detail: str = "") -> RecoveryModeError:
        already_reported = self.state == RelayState.RECOVERY_ALERT
        self.authenticated = False
        self.auth_result = None
        self.sealer = None
        self.state = RelayState.RECOVERY_ALERT
        if not already_reported:
            try:
                await self.hub_relay.report_recovery_alert(
                    node_id=self.device_id,
                    mode=mode,
                    detail=detail,
                )
                self.last_recovery_alert_error = None
            except HubRelayError as exc:
                self.last_recovery_alert_error = exc
                raise RecoveryModeError(mode, detail) from exc
        return RecoveryModeError(mode, detail)

    async def _handle_control_error_or_recovery(self, note: DecodedPayload) -> None:
        if isinstance(note, StatusPayload) and note.is_recovery:
            raise await self._enter_recovery_alert(note.mode, "挂件状态上报恢复模式")
        if isinstance(note, ErrorPayload):
            if note.error_code == BbpBleErrorCode.RECOVERY_MODE:
                raise await self._enter_recovery_alert(BbpBleDeviceMode.RECOVERY, note.detail)
            if note.error_code == BbpBleErrorCode.AUTH_REQUIRED:
                self.authenticated = False
                self.auth_result = None
                self.sealer = None
            raise note.to_exception()

    async def _peek_pending_preempt_or_recovery(self) -> GesturePayload | None:
        staged = self._drain_ready_events_to_list()
        for idx, (kind, payload) in enumerate(staged):
            if kind == "disconnected":
                self._rx_buffer = deque(staged[idx + 1 :])
                self._disconnected = True
                self.authenticated = False
                if self.state != RelayState.RECOVERY_ALERT:
                    self.state = RelayState.DISCONNECTED
                raise GattDisconnectedError(f"底层蓝牙链路已断开: {payload}")
            if kind == "error":
                self._rx_buffer = deque(staged[:idx] + staged[idx + 1 :])
                raise payload
            if kind == "ctrl":
                if isinstance(payload, StatusPayload) and payload.is_recovery:
                    self._rx_buffer = deque(staged[:idx] + staged[idx + 1 :])
                    raise await self._enter_recovery_alert(payload.mode, "恢复模式声明")
                if (
                    isinstance(payload, ErrorPayload)
                    and payload.error_code == BbpBleErrorCode.RECOVERY_MODE
                ):
                    self._rx_buffer = deque(staged[:idx] + staged[idx + 1 :])
                    raise await self._enter_recovery_alert(
                        BbpBleDeviceMode.RECOVERY, payload.detail
                    )
                if isinstance(payload, GesturePayload) and payload.is_ptt_press:
                    self._rx_buffer = deque(staged[:idx] + staged[idx + 1 :])
                    return payload
        self._rx_buffer = deque(staged)
        return None

    def _discard_stale_queue_replies(self) -> None:
        staged = self._drain_ready_events_to_list()
        self._rx_buffer = deque(
            (kind, payload)
            for kind, payload in staged
            if not (kind == "ctrl" and isinstance(payload, (StatusPayload, QueueAckPayload)))
        )

    async def disconnect(self) -> None:
        """主动断开底层链路并复位连接级认证态。"""
        self._disconnected = True
        self.authenticated = False
        self.auth_result = None
        self.sealer = None
        await self.gatt.disconnect()
        if self.state != RelayState.RECOVERY_ALERT:
            self.state = RelayState.DISCONNECTED

    async def connect_and_probe(self) -> ProbeResult:
        """建连、协商 MTU、发现 BotBod 自主 GATT 服务、订阅双特征并发送 ``ping`` 探活。"""
        self._drain_rx_queue()
        self._ensure_disconnect_hook()
        self._disconnected = False
        self.authenticated = False
        self.auth_result = None
        self.sealer = None
        self.last_recovery_alert_error = None
        self.state = RelayState.DISCONNECTED

        await self.gatt.connect()
        mtu = await self.gatt.exchange_mtu(self.desired_mtu)
        if mtu < BBP_BLE_MIN_ATT_MTU:
            raise ProtocolFramingError(f"协商 MTU={mtu} 小于最小合法下限 {BBP_BLE_MIN_ATT_MTU}")

        services = await self.gatt.discover_services()
        if normalize_uuid(BBP_BLE_SERVICE_UUID) not in services:
            raise ProtocolFramingError(f"外设未暴露主服务 {BBP_BLE_SERVICE_UUID}")

        await self.gatt.subscribe(BBP_BLE_CONTROL_UUID, self._on_control_notify)
        await self.gatt.subscribe(BBP_BLE_DATA_UUID, self._on_data_notify)
        self.state = RelayState.CONNECTED

        await self.gatt.write_control(encode_ping_frame(int(time.time() * 1000) & 0xFFFFFFFF))
        while True:
            note = await self._next_control_event()
            if isinstance(note, ErrorPayload):
                await self._handle_control_error_or_recovery(note)
            if isinstance(note, StatusPayload):
                self.active_bot_index = note.active_bot % len(self.bot_roster)
                self.probe_result = ProbeResult(
                    att_mtu=mtu,
                    status=note,
                    discovered_services=services,
                )
                return self.probe_result

    async def authenticate(
        self,
        psk: bytes,
        *,
        challenge_factory=None,
        busy_retry_delay_s: float = 0.05,
    ) -> BleAuthResult:
        """执行 ``bb-ble-auth-v1`` 双向设备证明解锁并初始化 ``bb-ble-seal-v1`` 密封器。"""
        self._raise_if_recovery()
        if self._disconnected or not self.gatt.is_connected:
            self.authenticated = False
            self.state = RelayState.DISCONNECTED
            raise GattDisconnectedError("尚未建立连接，无法执行双向设备证明")

        self.authenticated = False
        self.auth_result = None
        self.sealer = None

        try:
            result = await perform_ble_auth(
                write_control=self.gatt.write_control,
                next_event=self._next_control_event,
                psk=psk,
                device_id=self.device_id,
                challenge_factory=challenge_factory,
                busy_retry_delay_s=busy_retry_delay_s,
            )
        except RecoveryModeError as exc:
            raise await self._enter_recovery_alert(exc.mode, exc.detail) from exc
        except Exception:
            self.authenticated = False
            self.auth_result = None
            self.sealer = None
            self._restore_idle_state()
            raise

        self.authenticated = result.unlocked
        self.auth_result = result
        self.sealer = BleSessionSealer(
            psk=psk,
            device_id=self.device_id,
            challenge=result.challenge,
            device_nonce=result.device_nonce,
            companion_nonce=result.companion_nonce,
            tx_direction=BBP_BLE_SEAL_DIR_COMPANION_TO_PENDANT,
            rx_direction=BBP_BLE_SEAL_DIR_PENDANT_TO_COMPANION,
        )
        self.state = RelayState.AUTHENTICATED
        return result

    async def write_sealed_control(
        self,
        frame_type: BbpBleFrameType,
        plaintext_payload: bytes,
        *,
        flags: BbpBleFlags = BbpBleFlags.NONE,
    ) -> int:
        """使用已协商的 ``bb-ble-seal-v1`` 会话加密并向控制通道写入密封帧。"""
        self._raise_if_recovery()
        if not self.authenticated or self.sealer is None:
            raise AuthError("尚未完成双向认证，无法发送密封控制帧")
        seq, raw = self.sealer.seal_frame(frame_type, plaintext_payload, flags=flags)
        await self.gatt.write_control(raw)
        return seq

    async def register_with_hub(
        self,
        *,
        display_name: str = "BotBod 蓝牙物理挂件",
        firmware_version: str = "1.0.0",
        guide: str | None = None,
    ) -> dict[str, Any]:
        """向中枢发送标准 ``BBP-Lite/1.0`` ``device.manifest`` 自描述信封。"""
        self._raise_if_recovery()
        active_bot = self.bot_roster[self.active_bot_index % len(self.bot_roster)]
        return await self.hub_relay.send_device_manifest(
            node_id=self.device_id,
            display_name=display_name,
            firmware_version=firmware_version,
            active_bot_id=active_bot,
            guide=guide,
        )

    async def query_offline_status(self, *, preempt_on_ptt: bool = False) -> StatusPayload:
        """查询挂件离线音频队列段数及状态。"""
        self._raise_if_recovery()
        if preempt_on_ptt:
            pending = await self._peek_pending_preempt_or_recovery()
            if pending is not None:
                raise ClipPreemptedError(gesture=pending)

        await self._write_control_frame(
            encode_queue_ack_frame(QueueAckPayload(op=BbpBleQueueOp.QUERY_STATUS))
        )
        while True:
            kind, payload = await self._next_rx_event()
            if kind != "ctrl":
                continue
            await self._handle_control_error_or_recovery(payload)
            if isinstance(payload, GesturePayload) and payload.is_ptt_press:
                if preempt_on_ptt:
                    raise ClipPreemptedError(gesture=payload)
                reply = await self._collect_and_relay_live_ptt(payload, preserve_queue_ctrl=True)
                self._deferred_live_ptt_replies.append(reply)
                continue
            if isinstance(payload, StatusPayload):
                return payload

    async def ack_clear_offline_segment(self, segment_id: int = 0xFFFF) -> StatusPayload:
        """向挂件下发 ``queue_ack(ACK_CLEAR)`` 并等待更新后的状态确认。"""
        self._raise_if_recovery()
        await self._write_control_frame(
            encode_queue_ack_frame(
                QueueAckPayload(op=BbpBleQueueOp.ACK_CLEAR, segment_id=segment_id)
            )
        )
        while True:
            kind, payload = await self._next_rx_event()
            if kind != "ctrl":
                continue
            await self._handle_control_error_or_recovery(payload)
            if isinstance(payload, GesturePayload) and payload.is_ptt_press:
                reply = await self._collect_and_relay_live_ptt(payload, preserve_queue_ctrl=True)
                self._deferred_live_ptt_replies.append(reply)
                continue
            if isinstance(payload, StatusPayload):
                return payload

    async def request_segment_raw(self, segment_id: int = 0) -> OfflineSegmentInfo:
        """直接发起 ``FETCH_SEGMENT``（专供未认证试读返回 ``AuthRequiredError`` 测试）。"""
        self._raise_if_recovery()
        await self._write_control_frame(
            encode_queue_ack_frame(
                QueueAckPayload(op=BbpBleQueueOp.FETCH_SEGMENT, segment_id=segment_id)
            )
        )
        note = await self._next_control_event()
        await self._handle_control_error_or_recovery(note)
        if (
            isinstance(note, QueueAckPayload)
            and note.op == BbpBleQueueOp.SEGMENT_META
            and note.segment_info is not None
        ):
            return note.segment_info
        raise ProtocolFramingError(f"非预期的离线段元数据响应: {note!r}")

    async def sync_offline_queue(self) -> SyncOfflineResult:
        """完整同步挂件离线音频队列，严格执行三阶段防丢硬门控与推键抢占。"""
        self._raise_if_recovery()
        if self._disconnected or not self.gatt.is_connected:
            self.authenticated = False
            self.state = RelayState.DISCONNECTED
            raise GattDisconnectedError("蓝牙链路已断开，无法同步离线队列")
        if not self.authenticated:
            raise AuthError("尚未完成当前连接的双向设备证明解锁，拒绝拉取离线队列")

        self._deferred_live_ptt_replies.clear()
        self._discard_stale_queue_replies()
        self.state = RelayState.SYNCING_OFFLINE
        try:
            try:
                status = await self.query_offline_status(preempt_on_ptt=True)
                if status.offline_segments == 0:
                    return SyncOfflineResult(
                        clips=[],
                        hub_replies=[],
                        cleared=False,
                        preempted=False,
                        live_ptt_replies=list(self._deferred_live_ptt_replies),
                    )

                downloaded: list[tuple[OfflineSegmentInfo, bytes]] = []
                for idx in range(status.offline_segments):
                    seg_res, preempted_turn = await self._download_segment_or_preempt(idx)
                    if preempted_turn is not None:
                        return SyncOfflineResult(
                            clips=[],
                            hub_replies=[],
                            cleared=False,
                            preempted=True,
                            live_ptt_replies=[*self._deferred_live_ptt_replies, preempted_turn],
                        )
                    assert seg_res is not None
                    downloaded.append(seg_res)
            except ClipPreemptedError as exc:
                assert isinstance(exc.gesture, GesturePayload)
                preempted_turn = await self._collect_and_relay_live_ptt(exc.gesture)
                return SyncOfflineResult(
                    clips=[],
                    hub_replies=[],
                    cleared=False,
                    preempted=True,
                    live_ptt_replies=[*self._deferred_live_ptt_replies, preempted_turn],
                )

            # 第一阶段硬门控：全部离线段通过三层完整性校验并原子落盘
            saved_records: list[OfflineClipRecord] = []
            for seg_info, raw_bytes in downloaded:
                saved_records.append(
                    self.clip_store.save_verified(self.device_id, seg_info, raw_bytes)
                )

            # 第二阶段硬门控：全部离线段通过 BBP-Lite/1.0 转发至中枢并获得完成回执
            hub_replies: list[HubTurnReply] = []
            active_bot = self.bot_roster[self.active_bot_index % len(self.bot_roster)]
            for rec in saved_records:
                frame_ms = max(10, rec.frame_duration_us // 1000) if rec.frame_duration_us else 10
                if frame_ms not in (10, 20, 40, 60):
                    frame_ms = 10
                turn = RelayedAudioTurn(
                    node_id=self.device_id,
                    source="offline_queue",
                    codec=rec.codec,
                    sample_rate_hz=rec.sample_rate_hz,
                    channels=rec.channels,
                    frame_ms=frame_ms,
                    frame_bytes=rec.frame_bytes,
                    raw_audio_bytes=rec.payload,
                    bot_id=active_bot,
                    segment_id=rec.segment_id,
                    queued_at_ms=rec.start_unix_ms,
                    metadata={"sha256": rec.sha256, "total_bytes": rec.total_bytes},
                )
                hub_replies.append(await self.hub_relay.relay_audio_turn(turn))

            # 第三阶段：全部安全落盘并送达中枢后，方可发送 queue_ack(ACK_CLEAR) 清理挂件端队列
            final_status = await self.ack_clear_offline_segment(0xFFFF)
            if final_status.offline_segments != 0:
                raise ClipIntegrityError(
                    f"下发 queue_ack(ACK_CLEAR) 后挂件仍报告剩余 {final_status.offline_segments} 段"
                )

            return SyncOfflineResult(
                clips=saved_records,
                hub_replies=hub_replies,
                cleared=True,
                preempted=False,
                live_ptt_replies=list(self._deferred_live_ptt_replies),
            )
        finally:
            self._restore_idle_state()

    async def _download_segment_or_preempt(
        self,
        segment_index: int,
    ) -> tuple[tuple[OfflineSegmentInfo, bytes] | None, HubTurnReply | None]:
        pending = await self._peek_pending_preempt_or_recovery()
        if pending is not None:
            return None, await self._collect_and_relay_live_ptt(pending)

        await self._write_control_frame(
            encode_queue_ack_frame(
                QueueAckPayload(op=BbpBleQueueOp.FETCH_SEGMENT, segment_id=segment_index)
            )
        )

        seg_info: OfflineSegmentInfo | None = None
        while seg_info is None:
            kind, payload = await self._next_rx_event()
            if kind != "ctrl":
                continue
            await self._handle_control_error_or_recovery(payload)
            if isinstance(payload, GesturePayload) and payload.is_ptt_press:
                return None, await self._collect_and_relay_live_ptt(payload)
            if (
                isinstance(payload, QueueAckPayload)
                and payload.op == BbpBleQueueOp.SEGMENT_META
                and payload.segment_info is not None
            ):
                seg_info = payload.segment_info

        reassembler = AudioChunkReassembler()
        while True:
            kind, payload = await self._next_rx_event()
            if kind == "ctrl":
                await self._handle_control_error_or_recovery(payload)
                if isinstance(payload, GesturePayload) and payload.is_ptt_press:
                    # 推键抢占：立即放弃半截离线下载（绝不发 ACK_CLEAR），优先处理实时语音
                    return None, await self._collect_and_relay_live_ptt(payload)
                continue
            if kind == "data":
                frame: BbpBleFrame = payload
                assembled = reassembler.feed(frame)
                if assembled is not None:
                    raw_audio, is_offline = assembled
                    if not is_offline:
                        raise ClipIntegrityError("离线队列音频分片缺少 offline_replay 标志")
                    return (seg_info, raw_audio), None

    async def listen_and_relay_live_ptt(self, *, timeout_s: float | None = None) -> HubTurnReply:
        """等待一次挂件实时推键语音突发流并经 ``BBP-Lite/1.0`` 转发中枢。"""
        self._raise_if_recovery()
        if self._disconnected or not self.gatt.is_connected:
            self.authenticated = False
            self.state = RelayState.DISCONNECTED
            raise GattDisconnectedError("蓝牙链路已断开，无法监听实时推键")
        while True:
            kind, payload = await self._next_rx_event(timeout=timeout_s)
            if kind == "ctrl":
                await self._handle_control_error_or_recovery(payload)
                if isinstance(payload, GesturePayload) and payload.is_ptt_press:
                    return await self._collect_and_relay_live_ptt(payload)

    async def _collect_and_relay_live_ptt(
        self,
        press_gesture: GesturePayload,
        *,
        preserve_queue_ctrl: bool = False,
    ) -> HubTurnReply:
        self._raise_if_recovery()
        if self._disconnected or not self.gatt.is_connected:
            self.authenticated = False
            self.state = RelayState.DISCONNECTED
            raise GattDisconnectedError("蓝牙链路已断开，无法进入实时推键采集")

        prev_state = self.state
        self.state = RelayState.LIVE_PTT
        reassembler = AudioChunkReassembler()
        live_audio = bytearray()
        deferred_ctrls: list[DecodedPayload] = []

        try:
            while True:
                kind, payload = await self._next_rx_event()
                if kind == "ctrl":
                    if isinstance(payload, StatusPayload) and payload.is_recovery:
                        raise await self._enter_recovery_alert(payload.mode, "恢复模式中断")
                    if isinstance(payload, ErrorPayload):
                        if payload.error_code == BbpBleErrorCode.RECOVERY_MODE:
                            raise await self._enter_recovery_alert(
                                BbpBleDeviceMode.RECOVERY, payload.detail
                            )
                        if (
                            prev_state == RelayState.SYNCING_OFFLINE
                            and payload.error_code == BbpBleErrorCode.BUSY
                        ):
                            continue
                        await self._handle_control_error_or_recovery(payload)
                    if isinstance(payload, GesturePayload) and payload.is_ptt_release:
                        break
                    if preserve_queue_ctrl and isinstance(
                        payload, (StatusPayload, QueueAckPayload)
                    ):
                        deferred_ctrls.append(payload)
                elif kind == "data":
                    frame: BbpBleFrame = payload
                    # 过滤抢占窗口中迟到的离线队列分片，仅收集实时语音分片
                    if frame.flags & BbpBleFlags.OFFLINE_REPLAY:
                        continue
                    done = reassembler.feed(frame)
                    if done is not None:
                        audio_bytes, _ = done
                        live_audio.extend(audio_bytes)

            raw_bytes = bytes(live_audio)
            if not raw_bytes:
                return HubTurnReply(
                    turn_id="turn-tap-noop",
                    task_id="task-tap-noop",
                    bot_id=self.bot_roster[self.active_bot_index % len(self.bot_roster)],
                    state="idle",
                    reply_text="",
                )

            turn = RelayedAudioTurn(
                node_id=self.device_id,
                source="live_ptt",
                codec=BbpLiteCodec.LC3,
                sample_rate_hz=BBP_AUDIO_DEFAULT_SAMPLE_RATE_HZ,
                channels=BBP_AUDIO_DEFAULT_CHANNELS,
                frame_ms=BBP_LC3_DEFAULT_FRAME_MS,
                frame_bytes=BBP_LC3_DEFAULT_FRAME_BYTES,
                raw_audio_bytes=raw_bytes,
                bot_id=self.bot_roster[self.active_bot_index % len(self.bot_roster)],
                metadata={
                    "button_index": press_gesture.button_index,
                    "preempted_offline_sync": prev_state == RelayState.SYNCING_OFFLINE,
                },
            )
            return await self.hub_relay.relay_audio_turn(turn)
        finally:
            for item in reversed(deferred_ctrls):
                self._push_back_rx_event("ctrl", item)
            if self.state == RelayState.RECOVERY_ALERT:
                self.authenticated = False
            elif self._disconnected or not self.gatt.is_connected:
                self.authenticated = False
                self.state = RelayState.DISCONNECTED
            elif prev_state == RelayState.SYNCING_OFFLINE:
                self.state = RelayState.SYNCING_OFFLINE
            else:
                self._restore_idle_state()

    async def push_approval_prompt_and_wait_decision(
        self,
        *,
        approval_id: str,
        interaction_id: str,
        nonce_token: str,
        summary: str,
        ttl_seconds: int,
        expires_at_ms: int,
        decided_at_ms: int | None = None,
        risk_level: int = 2,
    ) -> dict[str, Any]:
        """向挂件下发 ``approval_prompt``，回收物理审批手势并经 ``BBP-Lite/1.0`` 上报中枢。"""
        self._raise_if_recovery()
        if not self.authenticated:
            raise AuthError("尚未认证解锁，禁止下发待审批提示")

        self.pending_approval = PendingApprovalContext(
            approval_id=approval_id,
            interaction_id=interaction_id,
            nonce_token=nonce_token,
            expires_at_ms=expires_at_ms,
        )
        await self._write_control_frame(
            encode_approval_prompt_frame(
                ApprovalPromptPayload(
                    approval_id=approval_id,
                    summary=summary,
                    ttl_seconds=ttl_seconds,
                    risk_level=risk_level,
                )
            )
        )

        decision_str = "deny"
        while True:
            note = await self._next_control_event()
            if isinstance(note, ErrorPayload):
                await self._handle_control_error_or_recovery(note)
            if isinstance(note, GesturePayload):
                if note.gesture == BbpBleGesture.APPROVAL_APPROVE:
                    decision_str = "approve"
                    break
                if note.gesture == BbpBleGesture.APPROVAL_DENY:
                    decision_str = "deny"
                    break

        ctx = self.pending_approval
        self.pending_approval = None
        assert ctx is not None
        return await self.hub_relay.send_approval_decision(
            approval_id=ctx.approval_id,
            interaction_id=ctx.interaction_id,
            nonce_token=ctx.nonce_token,
            decision=decision_str,
            source="physical_button",
            decided_at_ms=decided_at_ms,
            expires_at_ms=ctx.expires_at_ms,
        )

    async def handle_bot_switch_gesture_or_request(
        self, *, target_bot_id: str | None = None
    ) -> dict[str, Any]:
        """响应挂件 ``bot_next`` 手势或显式切智能体请求，经 ``BBP-Lite/1.0`` 同步中枢并回显挂件。"""
        self._raise_if_recovery()
        if not self.authenticated:
            raise AuthError("尚未认证解锁，禁止切换智能体")

        if target_bot_id is None:
            while True:
                note = await self._next_control_event()
                if isinstance(note, ErrorPayload):
                    await self._handle_control_error_or_recovery(note)
                if isinstance(note, GesturePayload) and note.gesture == BbpBleGesture.BOT_NEXT:
                    self.active_bot_index = (self.active_bot_index + 1) % len(self.bot_roster)
                    target_bot_id = self.bot_roster[self.active_bot_index]
                    break
        else:
            if target_bot_id in self.bot_roster:
                self.active_bot_index = self.bot_roster.index(target_bot_id)

        assert target_bot_id is not None
        hub_res = await self.hub_relay.send_bot_switch(target_bot_id=target_bot_id)
        await self._write_control_frame(
            encode_bot_switch_frame(
                BotSwitchPayload(
                    action=BbpBleBotSwitchAction.REQUEST,
                    bot_index=self.active_bot_index,
                    bot_id=target_bot_id,
                )
            )
        )
        return hub_res
