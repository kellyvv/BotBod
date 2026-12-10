"""BotBod 自主 ``BBP-Lite/1.0`` 上行中枢中继客户端与 16 字节大端二进制音频帧封装。

严格对齐 ``spec/bbp-lite/v1/`` 规范与 ``spec/test-vectors/vectors/bbp_lite_primitives.json``：
- 通用 JSON 控制信封（``device.manifest`` / ``turn.start`` / ``turn.end`` /
  ``approval.decision`` / ``bot.switch`` / ``ui.state``）；
- 16 字节大端定长网络序二进制音频帧头（``struct.pack(">2sBBBBHII", ...)``）；
- 审批超时故障闭锁：``decided_at_ms > expires_at_ms`` 一律转为 ``timeout`` /
  ``timeout_fail_closed`` 上报，绝不放行过期审批；
- 核心编码与内存环回桩零外部网络依赖，真实 WSS 连接按需懒加载 ``websockets``。
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import ipaddress
import json
import struct
import time
import urllib.parse
import uuid
import wave
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from .constants import (
    BBP_AUDIO_DEFAULT_CHANNELS,
    BBP_AUDIO_DEFAULT_SAMPLE_RATE_HZ,
    BBP_LITE_AUDIO_HEADER_LEN,
    BBP_LITE_AUDIO_MAGIC,
    BBP_LITE_AUDIO_MAX_PAYLOAD,
    BBP_LITE_AUDIO_VERSION,
    BBP_LITE_GUIDE_MAX_UTF8_BYTES,
    BBP_LITE_VERSION,
    CODEC_TO_NAME,
    FRAME_MS_CODE_TO_MS,
    HZ_TO_SAMPLE_RATE_CODE,
    MS_TO_FRAME_MS_CODE,
    NAME_TO_CODEC,
    SAMPLE_RATE_CODE_TO_HZ,
    BbpLiteAudioFlags,
    BbpLiteCodec,
    BbpLiteFrameMsCode,
    BbpLiteSampleRateCode,
)
from .exceptions import HubRelayError, ProtocolFramingError

MAX_VOICE_NOTE_BYTES = 2 * 1024 * 1024


def build_pcm16_wav(
    pcm_or_encoded: bytes,
    *,
    sample_rate: int = BBP_AUDIO_DEFAULT_SAMPLE_RATE_HZ,
    channels: int = BBP_AUDIO_DEFAULT_CHANNELS,
) -> bytes:
    """使用标准库 ``wave`` 将字节流封装为合法 RIFF/WAV 容器（供诊断或本地导出使用）。"""
    data = pcm_or_encoded if (len(pcm_or_encoded) % 2 == 0) else (pcm_or_encoded + b"\x00")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(data)
    wav_bytes = buf.getvalue()
    if len(wav_bytes) > MAX_VOICE_NOTE_BYTES:
        raise HubRelayError(f"封装后的 WAV 体积 {len(wav_bytes)} 字节超出 2 MiB 契约上限")
    return wav_bytes


# ==============================================================================
# 1. BBP-Lite/1.0 16 字节大端定长二进制音频帧编解码
# ==============================================================================


@dataclass(frozen=True)
class BbpLiteAudioHeader:
    """BBP-Lite/1.0 16 字节大端二进制音频帧头解码结构。"""

    magic: str
    version: int
    end_of_stream: bool
    offline_replay: bool
    codec: str
    sample_rate_hz: int
    channels: int
    frame_ms: int
    payload_len: int
    seq: int
    timestamp_ms: int

    def to_schema_dict(self) -> dict[str, Any]:
        """转换为对齐 ``audio-frame-header.schema.json`` 的字典结构。"""
        return {
            "magic": self.magic,
            "version": self.version,
            "flags": {
                "end_of_stream": self.end_of_stream,
                "offline_replay": self.offline_replay,
                "reserved_bits": 0,
            },
            "codec": self.codec,
            "sample_rate_hz": self.sample_rate_hz,
            "channels": self.channels,
            "frame_ms": self.frame_ms,
            "payload_len": self.payload_len,
            "seq": self.seq,
            "timestamp_ms": self.timestamp_ms,
        }


def encode_bbp_lite_audio_header(
    *,
    codec: str | BbpLiteCodec,
    sample_rate_hz: int,
    channels: int,
    frame_ms: int,
    payload_len: int,
    seq: int,
    timestamp_ms: int,
    end_of_stream: bool = False,
    offline_replay: bool = False,
) -> bytes:
    """编码固定 16 字节大端序 ``BBP-Lite/1.0`` 音频帧头（``>2sBBBBHII``）。"""
    codec_enum = NAME_TO_CODEC[codec] if isinstance(codec, str) else BbpLiteCodec(int(codec))
    if sample_rate_hz not in HZ_TO_SAMPLE_RATE_CODE:
        raise ProtocolFramingError(f"不支持的采样率: {sample_rate_hz}")
    if channels not in (1, 2):
        raise ProtocolFramingError(f"不支持的声道数: {channels}")
    if frame_ms not in MS_TO_FRAME_MS_CODE:
        raise ProtocolFramingError(f"不支持的音频帧时长: {frame_ms} ms")
    if not 0 <= payload_len <= BBP_LITE_AUDIO_MAX_PAYLOAD:
        raise ProtocolFramingError(f"音频负载长度越界: {payload_len}")
    if not 0 <= seq <= 0xFFFFFFFF or not 0 <= timestamp_ms <= 0xFFFFFFFF:
        raise ProtocolFramingError("seq 或 timestamp_ms 超出 uint32 范围")

    flags = 0
    if end_of_stream:
        flags |= int(BbpLiteAudioFlags.END_OF_STREAM)
    if offline_replay:
        flags |= int(BbpLiteAudioFlags.OFFLINE_REPLAY)

    version_flags = (BBP_LITE_AUDIO_VERSION << 4) | (flags & 0x0F)
    sr_code = int(HZ_TO_SAMPLE_RATE_CODE[sample_rate_hz])
    ch_fms = ((channels & 0x0F) << 4) | (int(MS_TO_FRAME_MS_CODE[frame_ms]) & 0x0F)
    return struct.pack(
        ">2sBBBBHII",
        BBP_LITE_AUDIO_MAGIC,
        version_flags,
        int(codec_enum),
        sr_code,
        ch_fms,
        payload_len,
        seq,
        timestamp_ms,
    )


def encode_bbp_lite_audio_frame(
    payload: bytes,
    *,
    codec: str | BbpLiteCodec,
    sample_rate_hz: int,
    channels: int,
    frame_ms: int,
    seq: int,
    timestamp_ms: int,
    end_of_stream: bool = False,
    offline_replay: bool = False,
) -> bytes:
    """编码完整 16 字节大端头 + 音频负载的 ``BBP-Lite/1.0`` 二进制帧。"""
    header = encode_bbp_lite_audio_header(
        codec=codec,
        sample_rate_hz=sample_rate_hz,
        channels=channels,
        frame_ms=frame_ms,
        payload_len=len(payload),
        seq=seq,
        timestamp_ms=timestamp_ms,
        end_of_stream=end_of_stream,
        offline_replay=offline_replay,
    )
    return header + payload


def decode_bbp_lite_audio_header(header: bytes) -> BbpLiteAudioHeader:
    """严格解码 16 字节大端 ``BBP-Lite/1.0`` 音频帧头，拦截所有保留位或非法枚举。"""
    if len(header) != BBP_LITE_AUDIO_HEADER_LEN:
        raise ProtocolFramingError(f"音频帧头长度必须为 16 字节，实际 {len(header)}")
    magic, vf, raw_codec, raw_sr, ch_fms, payload_len, seq, ts_ms = struct.unpack(
        ">2sBBBBHII", header
    )
    if magic != BBP_LITE_AUDIO_MAGIC:
        raise ProtocolFramingError(f"音频帧头魔数非法: {magic!r}")
    version = (vf >> 4) & 0x0F
    if version != BBP_LITE_AUDIO_VERSION:
        raise ProtocolFramingError(f"音频帧头版本非法: {version}")
    raw_flags = vf & 0x0F
    if raw_flags & int(BbpLiteAudioFlags.RESERVED_MASK):
        raise ProtocolFramingError(f"音频帧头保留标志位非零: {raw_flags:#x}")
    try:
        codec_enum = BbpLiteCodec(raw_codec)
    except ValueError as exc:
        raise ProtocolFramingError(f"非法的音频编码值: {raw_codec}") from exc
    try:
        sr_code = BbpLiteSampleRateCode(raw_sr)
    except ValueError as exc:
        raise ProtocolFramingError(f"非法的采样率编码值: {raw_sr}") from exc
    channels = (ch_fms >> 4) & 0x0F
    if channels not in (1, 2):
        raise ProtocolFramingError(f"非法的声道数: {channels}")
    try:
        fms_code = BbpLiteFrameMsCode(ch_fms & 0x0F)
    except ValueError as exc:
        raise ProtocolFramingError(f"非法的帧时长编码: {ch_fms & 0x0F}") from exc
    if payload_len > BBP_LITE_AUDIO_MAX_PAYLOAD:
        raise ProtocolFramingError(f"音频负载长度超过 16384 字节上限: {payload_len}")

    return BbpLiteAudioHeader(
        magic="BB",
        version=version,
        end_of_stream=bool(raw_flags & int(BbpLiteAudioFlags.END_OF_STREAM)),
        offline_replay=bool(raw_flags & int(BbpLiteAudioFlags.OFFLINE_REPLAY)),
        codec=CODEC_TO_NAME[codec_enum],
        sample_rate_hz=SAMPLE_RATE_CODE_TO_HZ[sr_code],
        channels=channels,
        frame_ms=FRAME_MS_CODE_TO_MS[fms_code],
        payload_len=payload_len,
        seq=seq,
        timestamp_ms=ts_ms,
    )


def decode_bbp_lite_audio_frame(frame: bytes) -> tuple[BbpLiteAudioHeader, bytes]:
    """解码完整 ``BBP-Lite/1.0`` 二进制音频帧，并严格断言 ``len(frame) == 16 + payload_len``。"""
    if len(frame) < BBP_LITE_AUDIO_HEADER_LEN:
        raise ProtocolFramingError(f"音频帧长度不足 16 字节: {len(frame)}")
    hdr = decode_bbp_lite_audio_header(frame[:BBP_LITE_AUDIO_HEADER_LEN])
    payload = frame[BBP_LITE_AUDIO_HEADER_LEN:]
    if len(payload) != hdr.payload_len:
        raise ProtocolFramingError(
            f"音频负载长度失配：帧头声明 {hdr.payload_len}，实际 {len(payload)}"
        )
    return hdr, payload


# ==============================================================================
# 2. 抽象中枢中继协议与 BbpLiteHubRelay 实现
# ==============================================================================


@dataclass(frozen=True)
class RelayedAudioTurn:
    """经蓝牙伴侣向中枢上行提交的一轮语音回合。"""

    node_id: str
    source: str  # "offline_queue" 或 "live_ptt"
    codec: BbpLiteCodec
    sample_rate_hz: int
    channels: int
    frame_ms: int
    frame_bytes: int
    raw_audio_bytes: bytes
    bot_id: str | None = None
    segment_id: int | None = None
    queued_at_ms: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class HubTurnReply:
    """中枢处理一轮语音回合后返回的受理与完成结果摘要。"""

    turn_id: str
    task_id: str
    bot_id: str
    state: str
    reply_text: str = ""
    finish_reason: str = "completed"


class HubRelayClient(Protocol):
    """抽象中枢中继转发客户端协议（供 CompanionRelay 依赖注入）。"""

    async def send_device_manifest(
        self,
        *,
        node_id: str,
        display_name: str,
        firmware_version: str = "1.0.0",
        model_id: str = "botbod-ble-pendant",
        active_bot_id: str | None = None,
        guide: str | None = None,
    ) -> dict[str, Any]: ...

    async def relay_audio_turn(self, turn: RelayedAudioTurn) -> HubTurnReply: ...

    async def send_approval_decision(
        self,
        *,
        approval_id: str,
        interaction_id: str,
        nonce_token: str,
        decision: str,
        source: str = "physical_button",
        decided_at_ms: int | None = None,
        expires_at_ms: int | None = None,
    ) -> dict[str, Any]: ...

    async def send_bot_switch(self, *, target_bot_id: str) -> dict[str, Any]: ...

    async def report_recovery_alert(
        self,
        *,
        node_id: str,
        mode: int,
        detail: str = "",
    ) -> None: ...


TextSender = Callable[[str], Awaitable[str | None]]
BinarySender = Callable[[bytes], Awaitable[str | None]]
EnvelopePredicate = Callable[[dict[str, Any]], bool]


_LOCAL_WS_V4_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
)
_LOCAL_WS_V6_NETS = (
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def is_local_or_private_ws_host(host: str) -> bool:
    """精确识别本机回环或 RFC1918/ULA/链路本地私网主机，防误放公网与保留网段。"""
    cleaned = host.strip().strip("[]").lower()
    if not cleaned:
        return False
    if cleaned == "localhost" or cleaned.endswith(".local"):
        return True
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if isinstance(addr, ipaddress.IPv4Address):
        return any(addr in net for net in _LOCAL_WS_V4_NETS)
    return any(addr in net for net in _LOCAL_WS_V6_NETS)


class BbpLiteHubRelay:
    """纯自主 ``BBP-Lite/1.0`` 控制信封与 16 字节大端二进制音频帧上行中继客户端。"""

    def __init__(
        self,
        *,
        text_sender: TextSender | None = None,
        binary_sender: BinarySender | None = None,
        ws_endpoint: str | None = None,
        bearer_token: str | None = None,
        device_id: str = "bb-pendant-01",
        ws_open_timeout_s: float = 10.0,
        ws_recv_timeout_s: float = 15.0,
        ws_max_reconnect_attempts: int = 2,
        ws_reconnect_base_delay_s: float = 0.05,
        on_downlink_envelope: Callable[[dict[str, Any]], Any] | None = None,
        on_downlink_audio: Callable[[bytes], Any] | None = None,
    ) -> None:
        self._text_sender = text_sender
        self._binary_sender = binary_sender
        self.ws_endpoint = ws_endpoint
        self.bearer_token = bearer_token
        self.device_id = device_id
        self.ws_open_timeout_s = ws_open_timeout_s
        self.ws_recv_timeout_s = ws_recv_timeout_s
        self.ws_max_reconnect_attempts = max(0, int(ws_max_reconnect_attempts))
        self.ws_reconnect_base_delay_s = max(0.0, float(ws_reconnect_base_delay_s))
        self._on_downlink_envelope = on_downlink_envelope
        self._on_downlink_audio = on_downlink_audio
        self._seq = 0
        self._ws: Any | None = None
        self._ws_lock = asyncio.Lock()
        self._reader_task: asyncio.Task[None] | None = None
        self._waiters: list[tuple[EnvelopePredicate, asyncio.Future[str]]] = []
        self._last_manifest_env: dict[str, Any] | None = None
        self._closing = False
        self.ws_connect_count = 0

        # 观测日志，用于端到端协议断言
        self.sent_envelopes: list[dict[str, Any]] = []
        self.sent_audio_frames: list[bytes] = []
        self.recovery_alerts: list[dict[str, Any]] = []
        self.received_envelopes: list[dict[str, Any]] = []
        self.received_audio_frames: deque[bytes] = deque(maxlen=512)

    async def __aenter__(self) -> BbpLiteHubRelay:
        self._closing = False
        if self.ws_endpoint and self._text_sender is None:
            await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        del exc_type, exc, tb
        await self.close()

    @staticmethod
    def _is_ws_open(ws: Any) -> bool:
        if ws is None:
            return False
        closed_attr = getattr(ws, "closed", None)
        if isinstance(closed_attr, bool):
            return not closed_attr
        state = getattr(ws, "state", None)
        state_name = getattr(state, "name", "")
        if state_name:
            return state_name.upper() == "OPEN"
        return True

    def _fail_all_waiters(self, exc: Exception) -> None:
        pending = self._waiters
        self._waiters = []
        for _, fut in pending:
            if not fut.done():
                fut.set_exception(exc)

    async def _ws_reader_loop(self, ws: Any) -> None:
        """持久长连接后台下行接收循环：消费音频/推送事件并按谓词派发给挂起等待者。"""
        try:
            async for raw_msg in ws:
                if isinstance(raw_msg, (bytes, bytearray)):
                    raw_b = bytes(raw_msg)
                    self.received_audio_frames.append(raw_b)
                    if callable(self._on_downlink_audio):
                        res = self._on_downlink_audio(raw_b)
                        if hasattr(res, "__await__"):
                            await res
                    continue

                text_msg = str(raw_msg)
                try:
                    parsed = json.loads(text_msg)
                except json.JSONDecodeError:
                    # 非 JSON 文本交由首个挂起等待者处理，以便上层准确报错
                    for idx, (_, fut) in enumerate(self._waiters):
                        if not fut.done():
                            self._waiters.pop(idx)
                            fut.set_result(text_msg)
                            break
                    continue

                if isinstance(parsed, dict):
                    self.received_envelopes.append(parsed)
                    if len(self.received_envelopes) > 1024:
                        del self.received_envelopes[:512]
                    if callable(self._on_downlink_envelope):
                        res = self._on_downlink_envelope(parsed)
                        if hasattr(res, "__await__"):
                            await res
                    for idx, (pred, fut) in enumerate(self._waiters):
                        if fut.done():
                            continue
                        if pred(parsed):
                            self._waiters.pop(idx)
                            fut.set_result(text_msg)
                            break
                else:
                    for idx, (_, fut) in enumerate(self._waiters):
                        if not fut.done():
                            self._waiters.pop(idx)
                            fut.set_result(text_msg)
                            break
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            if self._ws is ws:
                self._ws = None
            self._fail_all_waiters(ConnectionError(f"WSS 后台下行读取中断: {exc}"))
        else:
            if self._ws is ws:
                self._ws = None
            self._fail_all_waiters(ConnectionError("WSS 持久连接已被对端关闭"))

    async def _teardown_ws_locked(self) -> None:
        reader = self._reader_task
        self._reader_task = None
        ws = self._ws
        self._ws = None
        if reader is not None and not reader.done():
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()

    async def connect(self) -> Any:
        """建立并复用单条持久化 ``BBP-Lite/1.0`` WebSocket 长连接。"""
        if not self.ws_endpoint:
            raise HubRelayError("未配置 ws_endpoint，无法建立持久化 WSS 连接")
        self._closing = False
        async with self._ws_lock:
            ws, _ = await self._ensure_ws_locked()
            return ws

    async def _ensure_ws_locked(self) -> tuple[Any, bool]:
        if (
            self._is_ws_open(self._ws)
            and self._reader_task is not None
            and not self._reader_task.done()
        ):
            return self._ws, False
        await self._teardown_ws_locked()
        try:
            import websockets  # noqa: PLC0415
        except ImportError as exc:
            raise HubRelayError("未安装可选网络依赖 websockets，无法发起真实 WSS 连接") from exc

        assert self.ws_endpoint is not None
        headers = {
            "X-BotBod-Device-Id": self.device_id,
            "X-BBP-Version": BBP_LITE_VERSION,
        }
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"
        connect_kwargs: dict[str, Any] = {
            "additional_headers": headers,
            "open_timeout": self.ws_open_timeout_s,
        }
        # 仅对本机回环或 RFC1918/链路本地私网禁用系统代理，绝不误判公网 172.32+ 地址
        parsed_host = urllib.parse.urlparse(self.ws_endpoint).hostname or ""
        if is_local_or_private_ws_host(parsed_host):
            connect_kwargs["proxy"] = None
        try:
            ws = await websockets.connect(
                self.ws_endpoint,
                **connect_kwargs,
            )
            self._ws = ws
            self.ws_connect_count += 1
            self._reader_task = asyncio.create_task(
                self._ws_reader_loop(ws),
                name=f"bbp-lite-ws-rx-{self.device_id}",
            )
            return ws, True
        except Exception as exc:
            self._ws = None
            raise HubRelayError(f"建立持久化 WSS 长连接失败: {exc}") from exc

    async def close(self) -> None:
        """关闭持久化 WebSocket 长连接、终止后台接收循环并释放底层套接字。"""
        self._closing = True
        async with self._ws_lock:
            await self._teardown_ws_locked()
            self._fail_all_waiters(HubRelayError("WSS 客户端已关闭"))

    def _next_envelope(self, msg_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        env = {
            "version": BBP_LITE_VERSION,
            "type": msg_type,
            "id": f"bb-{uuid.uuid4().hex[:16]}",
            "ts": int(time.time() * 1000),
            "seq": self._seq,
            "payload": payload,
        }
        self._seq += 1
        return env

    def build_device_manifest_envelope(
        self,
        *,
        node_id: str,
        display_name: str,
        firmware_version: str = "1.0.0",
        model_id: str = "botbod-ble-pendant",
        active_bot_id: str | None = None,
        guide: str | None = None,
    ) -> dict[str, Any]:
        """构造严格对齐 ``envelope.schema.json`` 的 ``device.manifest`` 信封。"""
        if guide is not None and len(guide.encode("utf-8")) > BBP_LITE_GUIDE_MAX_UTF8_BYTES:
            raise HubRelayError(
                f"device.manifest guide UTF-8 字节数超过 {BBP_LITE_GUIDE_MAX_UTF8_BYTES} 字节上限"
            )
        payload: dict[str, Any] = {
            "node_id": node_id,
            "model_id": model_id,
            "display_name": display_name,
            "firmware_version": firmware_version,
            "audio": {
                "codecs": ["lc3", "opus", "pcm16le"],
                "sample_rates": [16000, 24000],
                "frame_ms": 10,
            },
            "screen": {
                "has_screen": False,
                "shape": "none",
                "width": 0,
                "height": 0,
                "touch": False,
            },
            "capabilities": {
                "buttons": True,
                "sensors": False,
                "camera": False,
                "offline_queue": True,
            },
        }
        if active_bot_id:
            payload["active_bot_id"] = active_bot_id
        if guide is not None:
            payload["guide"] = guide
        return self._next_envelope("device.manifest", payload)

    async def send_device_manifest(
        self,
        *,
        node_id: str,
        display_name: str,
        firmware_version: str = "1.0.0",
        model_id: str = "botbod-ble-pendant",
        active_bot_id: str | None = None,
        guide: str | None = None,
    ) -> dict[str, Any]:
        env = self.build_device_manifest_envelope(
            node_id=node_id,
            display_name=display_name,
            firmware_version=firmware_version,
            model_id=model_id,
            active_bot_id=active_bot_id,
            guide=guide,
        )
        self._last_manifest_env = env
        raw_reply = await self._emit_text_envelope(
            env,
            expect_reply=False,
            retry_on_disconnect=True,
            replay_manifest_on_reconnect=False,
        )
        if not raw_reply:
            return {"ok": True, "node_id": node_id, "envelope_id": env["id"]}
        parsed = self._parse_json_reply(raw_reply, endpoint="device.manifest")
        return parsed

    async def relay_audio_turn(self, turn: RelayedAudioTurn) -> HubTurnReply:
        """按 BBP-Lite/1.0 规范依次发送 ``turn.start``、16B 大端二进制音频帧与 ``turn.end``。"""
        if self._text_sender is None and not self.ws_endpoint:
            raise HubRelayError("未配置 BBP-Lite 传输通道（text_sender 或 ws_endpoint）")

        turn_id = f"turn-{uuid.uuid4().hex[:12]}"
        is_offline = turn.source == "offline_queue"
        codec_name = CODEC_TO_NAME[turn.codec]

        start_payload: dict[str, Any] = {
            "turn_id": turn_id,
            "modality": "voice",
            "codec": codec_name,
            "sample_rate": turn.sample_rate_hz,
            "offline_queued": is_offline,
        }
        if turn.bot_id:
            start_payload["bot_id"] = turn.bot_id
        if is_offline and turn.queued_at_ms is not None:
            start_payload["queued_at_ms"] = turn.queued_at_ms

        start_env = self._next_envelope("turn.start", start_payload)
        start_reply_raw = await self._emit_text_envelope(
            start_env,
            expect_reply=False,
            retry_on_disconnect=True,
        )
        if start_reply_raw:
            self._parse_json_reply(start_reply_raw, endpoint="turn.start")

        # 切片并封装 16 字节大端二进制音频帧
        raw_bytes = turn.raw_audio_bytes
        step = (
            turn.frame_bytes
            if 0 < turn.frame_bytes <= BBP_LITE_AUDIO_MAX_PAYLOAD
            else min(max(len(raw_bytes), 1), BBP_LITE_AUDIO_MAX_PAYLOAD)
        )
        frames: list[bytes] = []
        offset = 0
        seq = 0
        total = len(raw_bytes)
        while offset < total:
            piece = raw_bytes[offset : offset + step]
            offset += len(piece)
            eos = offset >= total
            frame_bytes = encode_bbp_lite_audio_frame(
                piece,
                codec=turn.codec,
                sample_rate_hz=turn.sample_rate_hz,
                channels=turn.channels,
                frame_ms=turn.frame_ms,
                seq=seq,
                timestamp_ms=seq * turn.frame_ms,
                end_of_stream=eos,
                offline_replay=is_offline,
            )
            frames.append(frame_bytes)
            await self._emit_binary_frame(frame_bytes)
            seq += 1

        end_env = self._next_envelope(
            "turn.end",
            {
                "turn_id": turn_id,
                "reason": "complete" if is_offline else "button_released",
                "total_audio_frames": len(frames),
            },
        )
        def _match_turn_end_reply(parsed: dict[str, Any]) -> bool:
            mtype = parsed.get("type")
            pl = parsed.get("payload") if isinstance(parsed.get("payload"), dict) else parsed
            if mtype == "error":
                return pl.get("turn_id") in (None, turn_id)
            if pl.get("turn_id") != turn_id:
                return False
            if mtype == "turn.done":
                return True
            if mtype == "turn.ack":
                # 忽略 turn.start 阶段遗留的 pending 占位回执，等待真正任务受理或 turn.done
                return pl.get("task_id") not in (None, "", "pending")
            return False

        end_reply_raw = await self._emit_text_envelope(
            end_env,
            expect_reply=True,
            reply_predicate=_match_turn_end_reply,
            retry_on_disconnect=False,
        )
        if not end_reply_raw:
            raise HubRelayError("中枢未返回 turn.end 对应的 turn.ack / turn.done 应答")
        parsed = self._parse_json_reply(end_reply_raw, endpoint="turn.end")
        return self._extract_turn_reply(parsed, expected_turn_id=turn_id)

    async def send_approval_decision(
        self,
        *,
        approval_id: str,
        interaction_id: str,
        nonce_token: str,
        decision: str,
        source: str = "physical_button",
        decided_at_ms: int | None = None,
        expires_at_ms: int | None = None,
    ) -> dict[str, Any]:
        """上行发送 ``approval.decision``，强制执行超时故障闭锁策略。"""
        if len(nonce_token) < 32 or len(nonce_token) > 128:
            raise HubRelayError("approval.decision nonce_token 长度必须在 32..128 字符之间")

        now_ms = int(time.time() * 1000) if decided_at_ms is None else decided_at_ms
        final_decision = decision
        final_source = source
        # 安全红线：超出有效期绝不放行 approve，强制以 timeout_fail_closed 闭锁拒绝
        if expires_at_ms is not None and now_ms > expires_at_ms:
            final_decision = "timeout"
            final_source = "timeout_fail_closed"

        env = self._next_envelope(
            "approval.decision",
            {
                "approval_id": approval_id,
                "interaction_id": interaction_id,
                "nonce_token": nonce_token,
                "decision": final_decision,
                "source": final_source,
                "decided_at_ms": now_ms,
            },
        )
        raw_reply = await self._emit_text_envelope(env, expect_reply=False)
        if not raw_reply:
            return {"ok": True, "decision": final_decision, "source": final_source}
        return self._parse_json_reply(raw_reply, endpoint="approval.decision")

    async def send_bot_switch(self, *, target_bot_id: str) -> dict[str, Any]:
        """上行发起 ``bot.switch``（``direction="request"``）并校验结果回执。"""
        env = self._next_envelope(
            "bot.switch",
            {
                "direction": "request",
                "target_bot_id": target_bot_id,
            },
        )
        def _match_bot_switch_reply(parsed: dict[str, Any]) -> bool:
            mtype = parsed.get("type")
            if mtype == "error":
                return True
            if mtype != "bot.switch":
                return False
            pl = parsed.get("payload") if isinstance(parsed.get("payload"), dict) else parsed
            return pl.get("direction") == "result"

        raw_reply = await self._emit_text_envelope(
            env,
            expect_reply=True,
            reply_predicate=_match_bot_switch_reply,
            retry_on_disconnect=True,
        )
        if not raw_reply:
            raise HubRelayError("中枢未返回 bot.switch 结果回执")
        parsed = self._parse_json_reply(raw_reply, endpoint="bot.switch")
        payload = parsed.get("payload", parsed)
        if payload.get("direction") != "result" or payload.get("ok") is not True:
            raise HubRelayError(f"中枢拒绝了 bot.switch 请求: {parsed!r}")
        return parsed

    async def report_recovery_alert(
        self,
        *,
        node_id: str,
        mode: int,
        detail: str = "",
    ) -> None:
        """向中枢上报挂件进入恢复模式的安全告警。"""
        alert = {
            "node_id": node_id,
            "mode": mode,
            "detail": detail,
        }
        self.recovery_alerts.append(alert)
        env = self._next_envelope(
            "ui.state",
            {
                "card_id": f"recovery-{node_id}"[:64],
                "state": "shown",
                "recovery_mode": mode,
                "detail": detail,
            },
        )
        await self._emit_text_envelope(env, expect_reply=False)

    async def _emit_text_envelope(
        self,
        env: dict[str, Any],
        *,
        expect_reply: bool = False,
        expected_types: tuple[str, ...] | None = None,
        reply_predicate: EnvelopePredicate | None = None,
        retry_on_disconnect: bool = False,
        replay_manifest_on_reconnect: bool = True,
    ) -> str | None:
        self.sent_envelopes.append(env)
        raw_text = json.dumps(env, separators=(",", ":"), ensure_ascii=False)
        if self._text_sender is not None:
            try:
                return await self._text_sender(raw_text)
            except HubRelayError:
                raise
            except Exception as exc:
                raise HubRelayError(f"BBP-Lite 控制信封发送失败: {exc}") from exc
        if self.ws_endpoint:
            pred = reply_predicate
            if pred is None and expected_types is not None:
                pred = lambda obj: obj.get("type") in expected_types  # noqa: E731
            return await self._send_over_ws(
                raw_text,
                expect_reply=expect_reply,
                reply_predicate=pred,
                retry_on_disconnect=retry_on_disconnect,
                replay_manifest_on_reconnect=replay_manifest_on_reconnect,
            )
        raise HubRelayError("未配置 BBP-Lite 传输通道（text_sender 或 ws_endpoint）")

    async def _emit_binary_frame(self, frame: bytes) -> None:
        self.sent_audio_frames.append(frame)
        if self._binary_sender is not None:
            try:
                await self._binary_sender(frame)
                return
            except HubRelayError:
                raise
            except Exception as exc:
                raise HubRelayError(f"BBP-Lite 音频二进制帧发送失败: {exc}") from exc
        if self._text_sender is not None:
            # 仅配置文本桩且未配置独立二进制桩时，允许由测试桩通过 sent_audio_frames 观测
            return
        if self.ws_endpoint:
            await self._send_over_ws(frame, expect_reply=False, retry_on_disconnect=False)
            return
        raise HubRelayError("未配置 BBP-Lite 音频传输通道")

    async def _send_over_ws(
        self,
        data: str | bytes,
        *,
        expect_reply: bool = False,
        reply_predicate: EnvelopePredicate | None = None,
        retry_on_disconnect: bool = False,
        replay_manifest_on_reconnect: bool = True,
    ) -> str | None:
        """在单条持久化 WSS 长连接上收发报文（支持后台下行派发、严格超时与断线指数退避重连）。"""
        max_attempts = (1 + self.ws_max_reconnect_attempts) if retry_on_disconnect else 1
        last_exc: Exception | None = None

        for attempt in range(max_attempts):
            waiter_entry: tuple[EnvelopePredicate, asyncio.Future[str]] | None = None
            try:
                async with self._ws_lock:
                    ws, freshly_connected = await self._ensure_ws_locked()
                    if (
                        freshly_connected
                        and replay_manifest_on_reconnect
                        and self._last_manifest_env is not None
                    ):
                        manifest_text = json.dumps(
                            self._last_manifest_env,
                            separators=(",", ":"),
                            ensure_ascii=False,
                        )
                        await ws.send(manifest_text)
                    if expect_reply:
                        loop = asyncio.get_running_loop()
                        fut: asyncio.Future[str] = loop.create_future()
                        pred = reply_predicate or (lambda _obj: True)
                        waiter_entry = (pred, fut)
                        self._waiters.append(waiter_entry)
                    await ws.send(data)

                if not expect_reply:
                    return None
                assert waiter_entry is not None
                _, fut = waiter_entry
                return await asyncio.wait_for(fut, timeout=self.ws_recv_timeout_s)
            except TimeoutError as exc:
                if waiter_entry is not None and waiter_entry in self._waiters:
                    self._waiters.remove(waiter_entry)
                raise HubRelayError(
                    f"等待 WSS 中枢应答超时 ({self.ws_recv_timeout_s}s)"
                ) from exc
            except Exception as exc:  # noqa: BLE001
                if waiter_entry is not None and waiter_entry in self._waiters:
                    self._waiters.remove(waiter_entry)
                last_exc = exc
                async with self._ws_lock:
                    await self._teardown_ws_locked()
                if attempt + 1 < max_attempts and not self._closing:
                    delay = self.ws_reconnect_base_delay_s * (2**attempt)
                    if delay > 0:
                        await asyncio.sleep(delay)
                    continue
                raise HubRelayError(f"WSS 中枢传输失败: {exc}") from exc

        raise HubRelayError(f"WSS 中枢传输失败: {last_exc}")

    @staticmethod
    def _parse_json_reply(raw_text: str, *, endpoint: str) -> dict[str, Any]:
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise HubRelayError(f"中枢 {endpoint} 返回非 JSON 应答: {exc}") from exc
        if not isinstance(parsed, dict):
            raise HubRelayError(f"中枢 {endpoint} 应答顶层必须为 JSON 对象")
        payload = parsed.get("payload") if isinstance(parsed.get("payload"), dict) else parsed
        if payload.get("ok") is False or payload.get("finish_reason") == "error":
            raise HubRelayError(f"中枢 {endpoint} 返回错误应答: {parsed!r}")
        if payload.get("accepted") is False:
            raise HubRelayError(f"中枢 {endpoint} 拒绝受理回合: {parsed!r}")
        return parsed

    @staticmethod
    def _extract_turn_reply(parsed: dict[str, Any], *, expected_turn_id: str) -> HubTurnReply:
        msg_type = parsed.get("type")
        payload = parsed.get("payload") if isinstance(parsed.get("payload"), dict) else parsed
        turn_id = payload.get("turn_id")
        if not isinstance(turn_id, str) or turn_id != expected_turn_id:
            raise HubRelayError(
                f"中枢应答 turn_id 不匹配：期望 {expected_turn_id!r}，实际 {turn_id!r}"
            )
        if msg_type == "turn.done":
            return HubTurnReply(
                turn_id=turn_id,
                task_id=str(payload.get("task_id", f"task-{turn_id}")),
                bot_id=str(payload.get("bot_id", "default-bot")),
                state="idle",
                reply_text=str(payload.get("final_text", "")),
                finish_reason=str(payload.get("finish_reason", "completed")),
            )
        if msg_type == "turn.ack":
            task_id = payload.get("task_id")
            bot_id = payload.get("bot_id")
            state = payload.get("state")
            if not (
                isinstance(task_id, str) and isinstance(bot_id, str) and isinstance(state, str)
            ):
                raise HubRelayError(f"中枢 turn.ack 缺少必需字段: {parsed!r}")
            return HubTurnReply(
                turn_id=turn_id,
                task_id=task_id,
                bot_id=bot_id,
                state=state,
                reply_text=str(payload.get("reply_text", "")),
            )
        raise HubRelayError(f"中枢返回非预期的回合应答类型: {msg_type!r}")


class InMemoryBbpLiteHubStub(BbpLiteHubRelay):
    """专供单元测试与离线联调的内存环回 ``BBP-Lite/1.0`` 中枢桩（严格解包核验全部帧）。"""

    def __init__(self, *, active_bot_id: str = "bot-alpha") -> None:
        super().__init__(
            text_sender=self._handle_text,
            binary_sender=self._handle_binary,
        )
        self.active_bot_id = active_bot_id
        self.registered_manifests: list[dict[str, Any]] = []
        self.received_turns: list[RelayedAudioTurn] = []
        self.decoded_audio_frames: list[tuple[BbpLiteAudioHeader, bytes]] = []
        self.approval_decisions: list[dict[str, Any]] = []
        self.bot_switches: list[dict[str, Any]] = []
        self._seen_nonces: set[str] = set()
        self._reply_seq = 100

    async def _handle_binary(self, frame: bytes) -> str | None:
        hdr, payload = decode_bbp_lite_audio_frame(frame)
        self.decoded_audio_frames.append((hdr, payload))
        return None

    async def _handle_text(self, raw_text: str) -> str | None:
        env = json.loads(raw_text)
        msg_type = env["type"]
        payload = env["payload"]
        self._reply_seq += 1

        if msg_type == "device.manifest":
            self.registered_manifests.append(payload)
            return json.dumps(
                {
                    "version": BBP_LITE_VERSION,
                    "type": "ui.state",
                    "id": f"hub-ack-{self._reply_seq}",
                    "ts": int(time.time() * 1000),
                    "seq": self._reply_seq,
                    "payload": {"card_id": "manifest-ack", "state": "idle"},
                },
                ensure_ascii=False,
            )

        if msg_type == "turn.start":
            return json.dumps(
                {
                    "version": BBP_LITE_VERSION,
                    "type": "turn.ack",
                    "id": f"hub-ack-{self._reply_seq}",
                    "ts": int(time.time() * 1000),
                    "seq": self._reply_seq,
                    "payload": {
                        "turn_id": payload["turn_id"],
                        "accepted": True,
                        "task_id": f"task-{payload['turn_id']}",
                        "state": "listening",
                        "bot_id": payload.get("bot_id") or self.active_bot_id,
                    },
                },
                ensure_ascii=False,
            )

        if msg_type == "turn.end":
            return json.dumps(
                {
                    "version": BBP_LITE_VERSION,
                    "type": "turn.done",
                    "id": f"hub-done-{self._reply_seq}",
                    "ts": int(time.time() * 1000),
                    "seq": self._reply_seq,
                    "payload": {
                        "turn_id": payload["turn_id"],
                        "final_text": f"已接收 {payload['total_audio_frames']} 帧自主音频",
                        "finish_reason": "completed",
                    },
                },
                ensure_ascii=False,
            )

        if msg_type == "approval.decision":
            nonce = payload["nonce_token"]
            if nonce in self._seen_nonces:
                return json.dumps(
                    {
                        "version": BBP_LITE_VERSION,
                        "type": "ui.state",
                        "id": f"hub-err-{self._reply_seq}",
                        "ts": int(time.time() * 1000),
                        "seq": self._reply_seq,
                        "payload": {
                            "card_id": "approval-replay",
                            "state": "dismissed",
                            "ok": False,
                            "error": "replayed_nonce",
                        },
                    },
                    ensure_ascii=False,
                )
            self._seen_nonces.add(nonce)
            self.approval_decisions.append(payload)
            return json.dumps(
                {
                    "version": BBP_LITE_VERSION,
                    "type": "ui.state",
                    "id": f"hub-appr-{self._reply_seq}",
                    "ts": int(time.time() * 1000),
                    "seq": self._reply_seq,
                    "payload": {
                        "card_id": payload["approval_id"],
                        "state": "interacted",
                        "ok": True,
                    },
                },
                ensure_ascii=False,
            )

        if msg_type == "bot.switch":
            prev = self.active_bot_id
            target = payload["target_bot_id"]
            self.active_bot_id = target
            self.bot_switches.append(payload)
            return json.dumps(
                {
                    "version": BBP_LITE_VERSION,
                    "type": "bot.switch",
                    "id": f"hub-sw-{self._reply_seq}",
                    "ts": int(time.time() * 1000),
                    "seq": self._reply_seq,
                    "payload": {
                        "direction": "result",
                        "ok": True,
                        "active_bot_id": target,
                        "previous_bot_id": prev,
                    },
                },
                ensure_ascii=False,
            )

        return None

    async def relay_audio_turn(self, turn: RelayedAudioTurn) -> HubTurnReply:
        reply = await super().relay_audio_turn(turn)
        self.received_turns.append(turn)
        return reply
