"""BBP-Lite/1.0 上行原语翻译器与中枢事件总线投影器。"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import logging
import math
import os
import re
import struct
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from botbod_hub.core.emotion import normalize_avatar_cue
from botbod_hub.core.errors import CoreError, CoreErrorCode, sanitize_core_text
from botbod_hub.core.models import (
    HubEvent,
    TerminalState,
    TurnModality,
    TurnRequest,
    VoiceCodec,
    VoiceSession,
)
from botbod_hub.gateways.bbp_lite.models import (
    MAX_LABEL_OR_OPTION_UTF8_BYTES,
    BbpProtocolError,
    build_bbp_envelope,
    build_bbp_error_frame,
    validate_bbp_envelope,
)
from botbod_hub.i18n import get_default_lang, normalize_lang, t
from botbod_hub.media.bbp_audio import encode_bbp_audio_frame, parse_bbp_audio_frame
from botbod_hub.media.codecs.wav import pack_pcm16_to_wav
from botbod_hub.media.errors import (
    MAX_BBP_AUDIO_PAYLOAD_BYTES,
    MAX_VOICE_BYTES,
    MediaPipelineError,
)
from botbod_hub.media.models import AudioFormat
from botbod_hub.media.resample import remix_channels_pcm16le, resample_pcm16le
from botbod_hub.registry.errors import RegistryError, TunnelFrameError
from botbod_hub.registry.models import DeviceProtocol, DeviceRegistrationInput
from botbod_hub.registry.tunnel import (
    TUNNEL_HALF_OPEN_TIMEOUT_S,
    decode_tunnel_batch,
    encode_tunnel_batch,
    validate_tunnel_ipv4_packet,
)
from botbod_hub.security.redaction import RedactingLogFilter

logger = logging.getLogger(__name__)
if not any(isinstance(flt, RedactingLogFilter) for flt in logger.filters):
    logger.addFilter(RedactingLogFilter())

_UUID4_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-4[0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$"
)
_SUPPORTED_BBP_RATES = (8000, 16000, 24000, 48000)
_DOWNLINK_PACING_ENV = "BOTBOD_BBP_DOWNLINK_PACING_MS"
_DEFAULT_DOWNLINK_PACING_MS = 12.0
_DOWNLINK_PREBUFFER_CHUNKS = 16
_DOWNLINK_MIN_PACED_CHUNKS = 18
_DOWNLINK_MIN_PACED_DURATION_MS = 1000.0
_MAX_TRACKED_CUE_STREAMS = 128


def _resolve_downlink_pacing_s() -> float:
    """读取下行音频流式节拍间隔（秒），支持 BOTBOD_BBP_DOWNLINK_PACING_MS 环境变量覆写。"""
    raw = os.environ.get(_DOWNLINK_PACING_ENV)
    if raw is None or not raw.strip():
        return _DEFAULT_DOWNLINK_PACING_MS / 1000.0
    try:
        ms = float(raw.strip())
    except ValueError:
        return _DEFAULT_DOWNLINK_PACING_MS / 1000.0
    if not math.isfinite(ms):
        return _DEFAULT_DOWNLINK_PACING_MS / 1000.0
    return max(0.0, min(200.0, ms)) / 1000.0


def _is_stub_tts_payload(payload: Mapping[str, Any]) -> bool:
    """识别离线确定性测试桩合成的 TTS 载荷，避免拖慢单测执行。"""
    if payload.get("stub") is True:
        return True
    engine_id = str(payload.get("engine_id") or "").strip().lower()
    if not engine_id:
        return False
    return "stub" in engine_id or "deterministic" in engine_id


def _clip_utf8_text(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore") or "?"


def _nearest_supported_rate(rate_hz: int) -> Literal[8000, 16000, 24000, 48000]:
    if rate_hz in _SUPPORTED_BBP_RATES:
        return rate_hz  # type: ignore[return-value]
    return min(_SUPPORTED_BBP_RATES, key=lambda r: abs(r - rate_hz))  # type: ignore[return-value]


@dataclass(slots=True)
class _AudioChunkEntry:
    payload: bytes
    codec: str
    sample_rate_hz: int
    channels: int


@dataclass(slots=True)
class _PendingTurnBuffer:
    turn_id: str
    bot_id: str
    modality: str
    codec: str
    sample_rate_hz: int
    explicit_bot_id: str | None = None
    offline_queued: bool = False
    queued_at_ms: int | None = None
    offline_replay: bool = False
    text_parts: list[str] = field(default_factory=list)
    received_text_frame: bool = False
    audio_chunks: list[_AudioChunkEntry] = field(default_factory=list)
    audio_total_bytes: int = 0

    def append_audio(
        self,
        payload: bytes,
        *,
        codec: str,
        sample_rate_hz: int,
        channels: int,
        offline_replay: bool = False,
        lang: str | None = None,
    ) -> None:
        if self.audio_total_bytes + len(payload) > MAX_VOICE_BYTES:
            raise BbpProtocolError(
                "PAYLOAD_TOO_LARGE",
                t(
                    "device.error.turn_audio_too_large",
                    lang=lang,
                    turn_id=self.turn_id,
                    max_bytes=MAX_VOICE_BYTES,
                ),
                turn_id=self.turn_id,
            )
        self.audio_chunks.append(
            _AudioChunkEntry(
                payload=payload,
                codec=codec,
                sample_rate_hz=sample_rate_hz,
                channels=channels,
            )
        )
        self.audio_total_bytes += len(payload)
        if offline_replay:
            self.offline_replay = True


SendJsonFn = Callable[[dict[str, Any]], Awaitable[None]]
SendBytesFn = Callable[[bytes], Awaitable[None]]
OnRegisteredFn = Callable[[str], Awaitable[None]]
TunnelUplinkHook = Callable[[str, bytes], Awaitable[Sequence[bytes] | None]]


def _ipv4_checksum(header: bytearray) -> int:
    """计算 IPv4 首部 16 位反码校验和。"""
    if len(header) % 2 == 1:
        header.append(0)
    total = 0
    for idx in range(0, len(header), 2):
        total += (header[idx] << 8) | header[idx + 1]
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return (~total) & 0xFFFF


def build_virtual_downlink_reply(uplink_packet: bytes) -> bytes | None:
    """为发往 10.42.0.2 的标准 ICMP Echo Request 生成安全虚拟回声包（绝不触碰宿主机网卡）。

    普通无监听服务的 UDP/TCP 数据包在未配置 tunnel_uplink_hook 时不虚构回包，仅完成
    严格入站安全校验与会话计数；若需转发业务流量，由显式注册的 tunnel_uplink_hook 处理。
    """
    if len(uplink_packet) < 20:
        return None
    version = uplink_packet[0] >> 4
    ihl = (uplink_packet[0] & 0x0F) * 4
    if version != 4 or ihl < 20 or len(uplink_packet) < ihl:
        return None

    proto = uplink_packet[9]
    if proto != 1 or len(uplink_packet) < ihl + 8 or uplink_packet[ihl] != 8:
        return None

    buf = bytearray(uplink_packet)
    src_bytes = bytes(buf[12:16])
    dst_bytes = bytes(buf[16:20])
    buf[12:16] = dst_bytes
    buf[16:20] = src_bytes
    buf[10] = 0
    buf[11] = 0
    buf[10:12] = struct.pack("!H", _ipv4_checksum(buf[:ihl]))

    buf[ihl] = 0
    buf[ihl + 2 : ihl + 4] = b"\x00\x00"
    buf[ihl + 2 : ihl + 4] = struct.pack("!H", _ipv4_checksum(buf[ihl:]))
    return bytes(buf)


@dataclass
class _LiveVoiceSessionBridge:
    """全双工 voice.session 实时语音桥接上下文（支持双采样率单点重采样与双向打断）。"""

    session_id: str
    node_id: str
    bot_id: str
    codec: Literal["opus", "lc3", "pcm16le"]
    sample_rate: Literal[8000, 16000, 24000, 48000]
    frame_ms: Literal[10, 20, 40, 60]
    upstream_sample_rate: Literal[16000, 24000, 48000] = 24000
    upstream_codec: Literal["opus", "lc3", "pcm16le"] = "pcm16le"
    stream_handle: Any | None = None
    using_fallback: bool = False
    generation_id: int = 0
    last_upstream_barge_gen: int = -1
    last_upstream_barge_ts: float = 0.0
    pcm_buffer: bytearray = field(default_factory=bytearray)
    downlink_task: asyncio.Task[None] | None = None
    events_task: asyncio.Task[None] | None = None
    fallback_task: asyncio.Task[None] | None = None
    barge_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    closed: bool = False
    rx_audio_chunks: int = 0

    @property
    def device_sample_rate(self) -> Literal[8000, 16000, 24000, 48000]:
        return self.sample_rate

    async def send_audio(
        self,
        payload: bytes,
        *,
        source_sample_rate: int | None = None,
        source_channels: int = 1,
        source_codec: str | None = None,
    ) -> None:
        if self.closed or not payload:
            return
        self.rx_audio_chunks += 1
        if self.stream_handle is not None and not self.using_fallback:
            out_bytes = payload
            in_codec = (source_codec or self.codec).lower()
            in_rate = int(source_sample_rate or self.sample_rate)
            if in_codec == "pcm16le" and self.upstream_codec == "pcm16le":
                if source_channels != 1 and len(out_bytes) >= 2 * source_channels:
                    out_bytes = remix_channels_pcm16le(out_bytes, source_channels, 1)
                if in_rate != self.upstream_sample_rate and len(out_bytes) >= 2:
                    out_bytes = resample_pcm16le(
                        out_bytes,
                        in_rate,
                        self.upstream_sample_rate,
                        1,
                    )
            send_fn = getattr(self.stream_handle, "send_audio", None)
            if callable(send_fn):
                res = send_fn(out_bytes)
                if hasattr(res, "__await__"):
                    await res
                return
        self.pcm_buffer.extend(payload)

    async def interrupt(self, core: Any | None = None) -> None:
        self.generation_id += 1
        self.pcm_buffer.clear()
        if self.fallback_task is not None and not self.fallback_task.done():
            self.fallback_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.fallback_task
            self.fallback_task = None
        if self.stream_handle is not None:
            intr = getattr(self.stream_handle, "interrupt", None)
            if callable(intr):
                with contextlib.suppress(Exception):
                    res = intr()
                    if hasattr(res, "__await__"):
                        await res
        if core is not None and getattr(core, "media", None) is not None:
            intr_pb = getattr(core.media, "interrupt_playback", None)
            if callable(intr_pb):
                with contextlib.suppress(Exception):
                    res = intr_pb(session_id=self.session_id)
                    if hasattr(res, "__await__"):
                        await res

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.generation_id += 1
        self.pcm_buffer.clear()
        for task_attr in ("downlink_task", "events_task", "fallback_task"):
            task = getattr(self, task_attr)
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            setattr(self, task_attr, None)
        if self.barge_tasks:
            pending_barge = [
                barge_task for barge_task in list(self.barge_tasks) if not barge_task.done()
            ]
            for barge_task in pending_barge:
                barge_task.cancel()
            if pending_barge:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await asyncio.gather(*pending_barge, return_exceptions=True)
            self.barge_tasks.clear()
        if self.stream_handle is not None:
            close_fn = getattr(self.stream_handle, "close", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    res = close_fn()
                    if hasattr(res, "__await__"):
                        await res
            self.stream_handle = None


@dataclass
class _ActiveTunnelContext:
    """活跃局域网隧道会话及其半开超时看门狗上下文。"""

    tunnel_id: str
    session_id: str
    watchdog_task: asyncio.Task[None] | None = None


class BbpLiteTranslator:
    """单条 BBP-Lite WebSocket 会话的协议双向翻译器。"""

    def __init__(
        self,
        *,
        core: Any,
        auth_device_id: str | None,
        send_json: SendJsonFn,
        send_bytes: SendBytesFn,
        next_seq: Callable[[], int],
        on_registered: OnRegisteredFn,
        tunnel_uplink_hook: TunnelUplinkHook | None = None,
        tunnel_half_open_timeout_s: float = float(TUNNEL_HALF_OPEN_TIMEOUT_S),
        http_base_url: str | None = None,
    ) -> None:
        self._core = core
        self._auth_device_id = auth_device_id
        self._send_json = send_json
        self._send_bytes = send_bytes
        self._next_seq = next_seq
        self._on_registered = on_registered
        self._tunnel_uplink_hook = tunnel_uplink_hook
        self._tunnel_half_open_timeout_s = max(0.05, float(tunnel_half_open_timeout_s))
        self._http_base_url = http_base_url

        self.node_id: str | None = None
        self._device_lang: str = get_default_lang()
        self._preferred_codec: Literal["opus", "lc3", "pcm16le"] = "pcm16le"
        self._preferred_rate_hz: Literal[8000, 16000, 24000, 48000] = 16000
        self._preferred_frame_ms: Literal[10, 20, 40, 60] = 20

        self._active_turns: dict[str, _PendingTurnBuffer] = {}
        self._current_turn_id: str | None = None
        self._last_turn_id: str | None = None
        self._task_to_turn: dict[str, str] = {}
        self._cancelled_turns: set[str] = set()
        self._done_emitted_turns: set[str] = set()
        self._suppress_idle_turn_ids: set[str] = set()
        self._suppress_idle_timeout_count: int = 0
        self._last_synced_turn_status: dict[str, tuple[str, str]] = {}
        self._approval_expiries_ms: dict[str, int] = {}
        self._supports_approval_result_ack: bool = False
        self._supports_audio_config_sync: bool = False
        self._locally_decided_approvals: set[str] = set()
        self._locally_timed_out_approvals: set[str] = set()
        self._pending_auth_window_events: deque[HubEvent] = deque()
        self._max_pending_auth_window_events: int = 128
        self._flushing_auth_window: bool = False
        self._audio_out_seq: int = 0
        self._audio_out_ts_ms: int = 0
        self._pending_mp3_buf = bytearray()
        self._pending_mp3_key: str | None = None
        self._pending_mp3_mime: str = "audio/mpeg"
        self._pending_mp3_cue: dict[str, Any] | None = None
        self._pending_mp3_is_stub: bool = False
        self._pending_mp3_turn_id: str | None = None
        self._pending_mp3_message_id: str | None = None
        self._pending_mp3_text: str = ""
        self._downlink_audio_gen: int = 0
        self._last_sent_audio_config_gen: int = 0
        self._last_sent_audio_config_mid: str = ""
        self._turn_text_cache: dict[str, str] = {}
        self._turn_audio_started: set[str] = set()
        self._turn_audio_eos_sent: set[str] = set()
        self._avatar_cue_sent_keys: deque[str] = deque()
        self._avatar_cue_sent_set: set[str] = set()
        self._active_voice_sessions: dict[str, _LiveVoiceSessionBridge] = {}
        self._active_tunnel_sessions: dict[str, _ActiveTunnelContext] = {}

    def _clear_pending_mp3(self) -> None:
        self._pending_mp3_buf.clear()
        self._pending_mp3_key = None
        self._pending_mp3_mime = "audio/mpeg"
        self._pending_mp3_cue = None
        self._pending_mp3_is_stub = False
        self._pending_mp3_turn_id = None
        self._pending_mp3_message_id = None
        self._pending_mp3_text = ""

    def _forget_avatar_cue_key(self, stream_key: str | None) -> None:
        if not stream_key or stream_key not in self._avatar_cue_sent_set:
            return
        self._avatar_cue_sent_set.discard(stream_key)
        with contextlib.suppress(ValueError):
            self._avatar_cue_sent_keys.remove(stream_key)

    async def _emit_avatar_cue_once(
        self,
        cue: dict[str, Any] | None,
        *,
        stream_key: str | None,
    ) -> None:
        """在播报音频首包前最多下发一次标准 avatar.cue 信封，避免多片流重复触发。"""
        if cue is None:
            return
        if stream_key is not None:
            if stream_key in self._avatar_cue_sent_set:
                return
            self._avatar_cue_sent_set.add(stream_key)
            self._avatar_cue_sent_keys.append(stream_key)
            while len(self._avatar_cue_sent_keys) > _MAX_TRACKED_CUE_STREAMS:
                evicted = self._avatar_cue_sent_keys.popleft()
                self._avatar_cue_sent_set.discard(evicted)
        await self._send_json(
            build_bbp_envelope("avatar.cue", cue, seq=self._next_seq())
        )

    async def _flush_pending_mp3(self, *, is_final: bool) -> None:
        if not self._pending_mp3_buf:
            self._clear_pending_mp3()
            return
        full_mp3 = bytes(self._pending_mp3_buf)
        mime_type = self._pending_mp3_mime
        stream_key = self._pending_mp3_key
        pending_cue = self._pending_mp3_cue
        is_stub = self._pending_mp3_is_stub
        pending_turn_id = self._pending_mp3_turn_id
        pending_msg_id = self._pending_mp3_message_id
        pending_text = self._pending_mp3_text
        self._clear_pending_mp3()
        if pending_turn_id and pending_turn_id in self._cancelled_turns:
            return
        cue_key = stream_key if stream_key and stream_key != "_" else None
        await self._emit_avatar_cue_once(pending_cue, stream_key=cue_key)
        await self._emit_downlink_tts_frames(
            full_mp3,
            mime_type=mime_type,
            is_final=is_final,
            is_stub=is_stub,
            turn_id=pending_turn_id,
            message_id=pending_msg_id,
            spoken_text=pending_text,
            gen_guard=self._downlink_audio_gen,
        )
        if is_final:
            self._forget_avatar_cue_key(cue_key)

    async def cleanup(self) -> None:
        """WebSocket 断连时释放全部活跃语音流桥接与局域网隧道会话（杜绝孤儿会话泄漏）。"""
        self._clear_pending_mp3()
        self._avatar_cue_sent_keys.clear()
        self._avatar_cue_sent_set.clear()
        for sid, bridge in list(self._active_voice_sessions.items()):
            self._active_voice_sessions.pop(sid, None)
            await bridge.close()

        registry = getattr(self._core, "registry", None)
        for tid, tctx in list(self._active_tunnel_sessions.items()):
            self._active_tunnel_sessions.pop(tid, None)
            if tctx.watchdog_task is not None and not tctx.watchdog_task.done():
                tctx.watchdog_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await tctx.watchdog_task
            if registry is not None and hasattr(registry, "close_tunnel_session"):
                with contextlib.suppress(Exception):
                    registry.close_tunnel_session(tctx.session_id, reason="ws_disconnected")

    def _active_turn_for_audio(self) -> _PendingTurnBuffer | None:
        if self._current_turn_id and self._current_turn_id in self._active_turns:
            return self._active_turns[self._current_turn_id]
        if self._active_turns:
            last_key = next(reversed(self._active_turns))
            return self._active_turns[last_key]
        return None

    async def _send_error(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        ref_id: str | None = None,
        turn_id: str | None = None,
    ) -> None:
        frame = build_bbp_error_frame(
            code,
            message,
            seq=self._next_seq(),
            retryable=retryable,
            ref_id=ref_id,
            turn_id=turn_id,
        )
        await self._send_json(frame)

    async def handle_inbound_envelope(self, raw_obj: Any) -> None:
        """校验并路由入站 JSON 控制信封。"""
        ref_id = (
            str(raw_obj.get("id"))
            if isinstance(raw_obj, Mapping) and raw_obj.get("id")
            else None
        )
        try:
            env = validate_bbp_envelope(raw_obj, lang=self._device_lang)
        except BbpProtocolError as exc:
            await self._send_error(exc.code, exc.message, ref_id=ref_id, turn_id=exc.turn_id)
            return

        msg_type = str(env["type"])
        payload = env["payload"]

        if msg_type == "device.manifest":
            await self._handle_device_manifest(env, ref_id=ref_id)
            return

        if self.node_id is None:
            await self._send_error(
                "DEVICE_NOT_REGISTERED",
                t("device.error.not_registered_control", lang=self._device_lang),
                ref_id=ref_id,
            )
            return

        if msg_type == "turn.start":
            await self._handle_turn_start(payload, ref_id=ref_id)
        elif msg_type == "turn.audio":
            await self._handle_turn_audio(payload, ref_id=ref_id)
        elif msg_type == "turn.text":
            await self._handle_turn_text(payload, ref_id=ref_id)
        elif msg_type == "turn.end":
            await self._handle_turn_end(payload, ref_id=ref_id)
        elif msg_type == "turn.cancel":
            await self._handle_turn_cancel(payload, ref_id=ref_id)
        elif msg_type == "bot.switch":
            await self._handle_bot_switch(payload, ref_id=ref_id)
        elif msg_type == "ui.state":
            await self._handle_ui_state(payload)
        elif msg_type == "approval.decision":
            await self._handle_approval_decision(payload, ref_id=ref_id)
        elif msg_type == "device.result":
            await self._handle_device_result(payload, ref_id=ref_id)
        elif msg_type == "bot.list":
            await self._handle_bot_list(payload, ref_id=ref_id)
        elif msg_type == "voice.session":
            await self._handle_voice_session(payload, ref_id=ref_id)
        elif msg_type == "tunnel.frame":
            await self._handle_tunnel_frame(payload, ref_id=ref_id)
        elif msg_type == "device.error":
            await self._handle_device_error(payload, ref_id=ref_id)
        elif msg_type == "wardrobe.event":
            await self._handle_wardrobe_event(payload, ref_id=ref_id)
        elif msg_type == "audio.played":
            await self._handle_audio_played(payload)
        elif msg_type == "audio.progress":
            await self._handle_audio_progress(payload)
        else:
            await self._send_error(
                "UNSUPPORTED_PRIMITIVE",
                t(
                    "device.error.unsupported_primitive",
                    lang=self._device_lang,
                    msg_type=msg_type,
                ),
                ref_id=ref_id,
            )

    async def handle_inbound_binary(self, raw_bytes: bytes) -> None:
        """严格校验并缓冲入站 16 字节头 BBP-Lite 二进制音频帧。"""
        if self.node_id is None:
            await self._send_error(
                "DEVICE_NOT_REGISTERED",
                t("device.error.not_registered_audio", lang=self._device_lang),
            )
            return

        if not raw_bytes:
            await self._send_error(
                "INVALID_AUDIO_FRAME",
                t("device.error.empty_audio_frame", lang=self._device_lang),
            )
            return

        try:
            frame = parse_bbp_audio_frame(raw_bytes)
        except MediaPipelineError as exc:
            await self._send_error(str(exc.code), exc.message, retryable=exc.retryable)
            return

        if frame.header.payload_len == 0 and not frame.header.flags.end_of_stream:
            await self._send_error(
                "INVALID_AUDIO_FRAME",
                t("device.error.empty_non_final_audio", lang=self._device_lang),
            )
            return

        turn_buf = self._active_turn_for_audio()
        if turn_buf is None:
            # 若存在活跃的全双工 voice.session，单点重采样后将二进制音频帧灌入实时语音流桥接
            if self._active_voice_sessions:
                bridge = next(reversed(self._active_voice_sessions.values()))
                if frame.header.payload_len > 0:
                    await bridge.send_audio(
                        frame.payload,
                        source_sample_rate=frame.header.sample_rate_hz,
                        source_channels=frame.header.channels,
                        source_codec=frame.header.codec,
                    )
                if frame.header.flags.end_of_stream and bridge.using_fallback:
                    await self._flush_fallback_voice_session(bridge)
                return
            await self._send_error(
                "INVALID_STATE_TRANSITION",
                t("device.error.no_active_turn_audio", lang=self._device_lang),
            )
            return

        if frame.header.flags.offline_replay:
            turn_buf.offline_replay = True

        if frame.header.payload_len == 0:
            # 流尾空标记帧：仅记录同步状态不入解码列表
            return

        try:
            turn_buf.append_audio(
                frame.payload,
                codec=frame.header.codec,
                sample_rate_hz=frame.header.sample_rate_hz,
                channels=frame.header.channels,
                offline_replay=frame.header.flags.offline_replay,
                lang=self._device_lang,
            )
        except BbpProtocolError as exc:
            await self._send_error(exc.code, exc.message, turn_id=turn_buf.turn_id)

    async def _handle_device_manifest(
        self,
        envelope: Mapping[str, Any],
        *,
        ref_id: str | None,
    ) -> None:
        payload = envelope["payload"]
        manifest_node_id = str(payload["node_id"]).strip()
        if self._auth_device_id and manifest_node_id != self._auth_device_id:
            await self._send_error(
                "DEVICE_ID_MISMATCH",
                t(
                    "device.error.device_id_mismatch",
                    lang=self._device_lang,
                    manifest_node_id=manifest_node_id,
                    auth_device_id=self._auth_device_id,
                ),
                ref_id=ref_id,
            )
            return
        if self.node_id is not None and manifest_node_id != self.node_id:
            await self._send_error(
                "DEVICE_ID_MISMATCH",
                t(
                    "device.error.session_node_switch_forbidden",
                    lang=self._device_lang,
                    current_node_id=self.node_id,
                    manifest_node_id=manifest_node_id,
                ),
                ref_id=ref_id,
            )
            return
        if not self._auth_device_id and self.node_id is None:
            reg = getattr(self._core, "registry", None)
            if reg is not None and hasattr(reg, "get_device"):
                existing = reg.get_device(manifest_node_id)
                if existing is not None:
                    await self._send_error(
                        "DEVICE_ID_MISMATCH",
                        t(
                            "device.error.unbound_overwrite_forbidden",
                            lang=self._device_lang,
                            manifest_node_id=manifest_node_id,
                        ),
                        ref_id=ref_id,
                    )
                    return

        try:
            reg_input = DeviceRegistrationInput.from_bbp_manifest(envelope)
            record = await self._core.register_device(
                reg_input,
                protocol=DeviceProtocol.BBP_LITE,
                defer_online_hooks=True,
            )
        except RegistryError as exc:
            await self._send_error("INVALID_MANIFEST", exc.message, ref_id=ref_id)
            return
        except CoreError as exc:
            await self._send_error(str(exc.code), exc.message, ref_id=ref_id)
            return

        self.node_id = record.node_id
        raw_manifest_lang = (
            payload.get("lang")
            or payload.get("locale")
            or (
                payload.get("metadata").get("lang")
                if isinstance(payload.get("metadata"), Mapping)
                else None
            )
            or (
                payload.get("capabilities").get("lang")
                if isinstance(payload.get("capabilities"), Mapping)
                else None
            )
        )
        if isinstance(raw_manifest_lang, str) and raw_manifest_lang.strip():
            self._device_lang = normalize_lang(raw_manifest_lang)
            set_lang_fn = getattr(self._core, "set_node_lang", None)
            if callable(set_lang_fn):
                set_lang_fn(record.node_id, self._device_lang)
        caps_obj = payload.get("capabilities")
        self._supports_approval_result_ack = bool(
            isinstance(caps_obj, Mapping) and caps_obj.get("approval_ack") is True
        )
        self._supports_audio_config_sync = bool(
            isinstance(caps_obj, Mapping)
            and (
                caps_obj.get("audio_played_ack") is True
                or caps_obj.get("playout_receipt") is True
            )
        )
        if reg_input.audio is not None:
            if reg_input.audio.codecs:
                first_codec = str(reg_input.audio.codecs[0]).lower()
                if first_codec in ("opus", "lc3", "pcm16le"):
                    self._preferred_codec = first_codec  # type: ignore[assignment]
            if reg_input.audio.sample_rates:
                self._preferred_rate_hz = _nearest_supported_rate(
                    int(reg_input.audio.sample_rates[0])
                )
            if reg_input.audio.frame_ms in (10, 20, 40, 60):
                self._preferred_frame_ms = reg_input.audio.frame_ms  # type: ignore[assignment]

        await self._on_registered(record.node_id)
        await self._flush_auth_window_events()
        on_ready = getattr(self._core, "on_device_channel_ready", None)
        if callable(on_ready):
            await on_ready(record.node_id)

    async def _handle_turn_start(self, payload: Mapping[str, Any], *, ref_id: str | None) -> None:
        assert self.node_id is not None
        turn_id = str(payload["turn_id"])
        explicit_bot = payload.get("bot_id")
        modality = str(payload["modality"])
        codec = str(payload.get("codec") or self._preferred_codec)
        sample_rate = int(payload.get("sample_rate") or self._preferred_rate_hz)
        offline_queued = bool(payload.get("offline_queued", False))
        raw_queued_at = payload.get("queued_at_ms")
        queued_at_ms = int(raw_queued_at) if raw_queued_at is not None else None

        loaded_plugins = getattr(self._core.router, "loaded_plugins", {})
        if explicit_bot is not None:
            try:
                resolved_bot = self._core.router.resolve_bot_for_turn(
                    self.node_id,
                    explicit_bot_id=str(explicit_bot),
                )
            except CoreError as exc:
                await self._send_json(
                    build_bbp_envelope(
                        "turn.done",
                        {
                            "turn_id": turn_id,
                            "finish_reason": "error",
                            "error": {"code": str(exc.code), "message": exc.message},
                        },
                        seq=self._next_seq(),
                    )
                )
                return
        elif loaded_plugins:
            try:
                resolved_bot = self._core.router.resolve_bot_for_turn(self.node_id)
            except CoreError as exc:
                await self._send_error(str(exc.code), exc.message, ref_id=ref_id, turn_id=turn_id)
                return
        else:
            resolved_bot = "system"

        try:
            self._core.state_machine.begin_turn(
                self.node_id,
                resolved_bot,
                turn_id,
                offline_queued=offline_queued,
            )
        except CoreError as exc:
            await self._send_error(str(exc.code), exc.message, ref_id=ref_id, turn_id=turn_id)
            return

        explicit_bot_clean = (
            str(explicit_bot).strip()
            if isinstance(explicit_bot, str) and explicit_bot.strip()
            else None
        )
        self._active_turns[turn_id] = _PendingTurnBuffer(
            turn_id=turn_id,
            bot_id=resolved_bot,
            explicit_bot_id=explicit_bot_clean,
            modality=modality,
            codec=codec,
            sample_rate_hz=sample_rate,
            offline_queued=offline_queued,
            queued_at_ms=queued_at_ms,
        )
        self._current_turn_id = turn_id
        self._last_turn_id = turn_id
        voice_tracer = getattr(self._core, "voice_tracer", None)
        if voice_tracer is not None and hasattr(voice_tracer, "start_trace"):
            voice_tracer.start_trace(
                node_id=self.node_id,
                bot_id=resolved_bot,
                turn_id=turn_id,
                lang=self._device_lang,
            )

        # 当系统暂无已加载外部 Bot 时使用合法 botId 占位满足 Schema 枚举校验
        ack_bot_id = resolved_bot if len(resolved_bot) >= 3 else "system-bot"
        await self._send_json(
            build_bbp_envelope(
                "turn.ack",
                {
                    "turn_id": turn_id,
                    "accepted": True,
                    "task_id": "pending",
                    "state": TerminalState.LISTENING.value,
                    "bot_id": ack_bot_id,
                },
                seq=self._next_seq(),
            )
        )

    async def _handle_turn_audio(self, payload: Mapping[str, Any], *, ref_id: str | None) -> None:
        turn_id = str(payload["turn_id"])
        turn_buf = self._active_turns.get(turn_id)
        if turn_buf is None:
            await self._send_error(
                "INVALID_STATE_TRANSITION",
                t(
                    "device.error.turn_audio_not_started",
                    lang=self._device_lang,
                    turn_id=turn_id,
                ),
                ref_id=ref_id,
                turn_id=turn_id,
            )
            return

        data_b64 = payload.get("data_b64")
        if not isinstance(data_b64, str) or not data_b64:
            return
        try:
            raw_audio = base64.b64decode(data_b64, validate=True)
        except (binascii.Error, ValueError):
            await self._send_error(
                "INVALID_AUDIO_PAYLOAD",
                t("device.error.audio_base64_invalid", lang=self._device_lang),
                ref_id=ref_id,
                turn_id=turn_id,
            )
            return
        if not raw_audio:
            await self._send_error(
                "INVALID_AUDIO_PAYLOAD",
                t("device.error.audio_empty", lang=self._device_lang),
                ref_id=ref_id,
                turn_id=turn_id,
            )
            return

        encoding = str(payload["encoding"])
        try:
            turn_buf.append_audio(
                raw_audio,
                codec=encoding,
                sample_rate_hz=turn_buf.sample_rate_hz,
                channels=1,
            )
        except BbpProtocolError as exc:
            await self._send_error(exc.code, exc.message, ref_id=ref_id, turn_id=turn_id)

    async def _handle_turn_text(self, payload: Mapping[str, Any], *, ref_id: str | None) -> None:
        turn_id = str(payload["turn_id"])
        turn_buf = self._active_turns.get(turn_id)
        if turn_buf is None:
            await self._send_error(
                "INVALID_STATE_TRANSITION",
                t("device.error.turn_not_open", lang=self._device_lang, turn_id=turn_id),
                ref_id=ref_id,
                turn_id=turn_id,
            )
            return
        turn_buf.received_text_frame = True
        text_val = str(payload["text"]).strip()
        if text_val:
            turn_buf.text_parts.append(text_val)

    async def _decode_and_pack_audio(
        self, turn_buf: _PendingTurnBuffer
    ) -> tuple[bytes | None, int]:
        """将回合内分帧音频逐帧解码为 PCM16LE 拼接并打包为标准 WAV。"""
        if not turn_buf.audio_chunks:
            return None, turn_buf.sample_rate_hz

        target_sr = turn_buf.sample_rate_hz or 16000
        target_ch = 1
        pcm_segments: list[bytes] = []
        has_text = bool(turn_buf.text_parts)

        for idx, chunk in enumerate(turn_buf.audio_chunks):
            try:
                fmt_hint = AudioFormat(
                    codec=chunk.codec,
                    sample_rate_hz=chunk.sample_rate_hz,
                    channels=chunk.channels,
                )
                pcm = await self._core.media.decode_audio(
                    chunk.payload,
                    codec_hint=chunk.codec,
                    format_hint=fmt_hint,
                )
                raw_pcm = pcm.pcm_bytes
                cur_ch = pcm.channels
                cur_sr = pcm.sample_rate_hz
                if cur_ch != target_ch:
                    raw_pcm = remix_channels_pcm16le(raw_pcm, cur_ch, target_ch)
                    cur_ch = target_ch
                if cur_sr != target_sr:
                    raw_pcm = resample_pcm16le(raw_pcm, cur_sr, target_sr, cur_ch)
                if raw_pcm:
                    pcm_segments.append(raw_pcm)
            except MediaPipelineError as exc:
                if has_text:
                    logger.warning(
                        "节点 %s 回合 %s 第 %d 帧音频解码失败，因本回合已携带文本，"
                        "降级跳过故障音频帧并保留文本继续提交: %s",
                        self.node_id,
                        turn_buf.turn_id,
                        idx,
                        exc.message,
                    )
                    continue
                raise

        if not pcm_segments:
            return None, target_sr

        merged_pcm = b"".join(pcm_segments)
        wav_bytes = pack_pcm16_to_wav(merged_pcm, sample_rate_hz=target_sr, channels=target_ch)
        return wav_bytes, target_sr

    async def _handle_turn_end(self, payload: Mapping[str, Any], *, ref_id: str | None) -> None:
        assert self.node_id is not None
        turn_id = str(payload["turn_id"])
        turn_buf = self._active_turns.pop(turn_id, None)
        if self._current_turn_id == turn_id:
            self._current_turn_id = None

        if turn_buf is None:
            try:
                self._core.reject_orphan_turn_end(self.node_id, turn_id)
            except CoreError as exc:
                await self._send_error(
                    "INVALID_STATE_TRANSITION",
                    exc.message,
                    ref_id=ref_id,
                    turn_id=turn_id,
                )
            else:
                await self._send_error(
                    "INVALID_STATE_TRANSITION",
                    t("device.error.orphan_turn_end", lang=self._device_lang, turn_id=turn_id),
                    ref_id=ref_id,
                    turn_id=turn_id,
                )
            return

        merged_text = "\n".join(turn_buf.text_parts).strip() or None
        voice_tracer = getattr(self._core, "voice_tracer", None)
        if voice_tracer is not None and hasattr(voice_tracer, "mark_stage"):
            voice_tracer.mark_stage(
                turn_id,
                "capture_end",
                node_id=self.node_id,
                bot_id=turn_buf.bot_id,
                audio_bytes=turn_buf.audio_total_bytes,
            )
        try:
            wav_bytes, target_sr = await self._decode_and_pack_audio(turn_buf)
        except MediaPipelineError as exc:
            self._core.state_machine.fail_and_recover(
                self.node_id,
                turn_buf.bot_id,
                error_message=exc.message,
                turn_id=turn_id,
            )
            await self._send_error(str(exc.code), exc.message, ref_id=ref_id, turn_id=turn_id)
            return

        if wav_bytes is not None and merged_text is not None:
            modality = TurnModality.MIXED
        elif wav_bytes is not None:
            modality = TurnModality.VOICE
        else:
            modality = TurnModality.TEXT

        if modality == TurnModality.TEXT and merged_text is None:
            if turn_buf.received_text_frame:
                # 客户端显式发送了纯空白 turn.text，属于非法文本回合，禁止按空语音取消吞掉
                blank_msg = t("device.error.blank_text_turn", lang=self._device_lang)
                self._core.state_machine.fail_and_recover(
                    self.node_id,
                    turn_buf.bot_id,
                    error_message=blank_msg,
                    turn_id=turn_id,
                )
                await self._send_error(
                    "INVALID_TURN_CONTEXT",
                    blank_msg,
                    ref_id=ref_id,
                    turn_id=turn_id,
                )
                return
            # 未发送文本且无音频帧的空按松开取消保护，平稳恢复到 idle
            try:
                await self._core.cancel_turn(
                    self.node_id,
                    turn_id,
                    bot_id=turn_buf.bot_id,
                    reason="empty_turn",
                )
            except CoreError:
                pass
            await self._send_json(
                build_bbp_envelope(
                    "turn.done",
                    {"turn_id": turn_id, "finish_reason": "completed", "final_text": ""},
                    seq=self._next_seq(),
                )
            )
            return

        req = TurnRequest(
            turn_id=turn_id,
            node_id=self.node_id,
            bot_id=turn_buf.explicit_bot_id,
            modality=modality,
            text=merged_text,
            audio_bytes=wav_bytes,
            audio_mime_type="audio/wav" if wav_bytes is not None else None,
            audio_codec="wav" if wav_bytes is not None else None,
            sample_rate_hz=target_sr if wav_bytes is not None else None,
            offline_queued=turn_buf.offline_queued,
            queued_at_ms=turn_buf.queued_at_ms,
            offline_replay=turn_buf.offline_replay,
        )

        try:
            ack = await self._core.submit_turn(req)
        except CoreError as exc:
            if exc.code == CoreErrorCode.MEDIA_PIPELINE_ERROR:
                await self._send_error(str(exc.code), exc.message, ref_id=ref_id, turn_id=turn_id)
                return
            await self._send_json(
                build_bbp_envelope(
                    "turn.done",
                    {
                        "turn_id": turn_id,
                        "finish_reason": "error",
                        "error": {"code": str(exc.code), "message": exc.message},
                    },
                    seq=self._next_seq(),
                )
            )
            self._done_emitted_turns.add(turn_id)
            return

        if ack.task_id:
            self._task_to_turn[ack.task_id] = turn_id

        if ack.accepted:
            await self._send_json(
                build_bbp_envelope(
                    "turn.ack",
                    {
                        "turn_id": turn_id,
                        "accepted": True,
                        "task_id": ack.task_id or "pending",
                        "state": ack.state.value,
                        "bot_id": ack.bot_id,
                    },
                    seq=self._next_seq(),
                )
            )

    async def _handle_turn_cancel(self, payload: Mapping[str, Any], *, ref_id: str | None) -> None:
        assert self.node_id is not None
        turn_id = str(payload["turn_id"])
        reason = str(payload["reason"])
        self._cancelled_turns.add(turn_id)
        self._downlink_audio_gen += 1
        self._turn_audio_started.discard(turn_id)
        self._turn_audio_eos_sent.discard(turn_id)
        self._clear_pending_mp3()
        voice_tracer = getattr(self._core, "voice_tracer", None)
        if voice_tracer is not None and hasattr(voice_tracer, "mark_stage"):
            voice_tracer.mark_stage(
                turn_id,
                "interrupt_requested",
                node_id=self.node_id,
                reason=reason,
            )
        turn_buf = self._active_turns.pop(turn_id, None)
        if self._current_turn_id == turn_id:
            self._current_turn_id = None

        self._suppress_idle_turn_ids.add(turn_id)
        try:
            await self._core.cancel_turn(
                self.node_id,
                turn_id,
                bot_id=turn_buf.bot_id if turn_buf else None,
                reason=reason,
            )
        except CoreError as exc:
            self._suppress_idle_turn_ids.discard(turn_id)
            await self._send_error(str(exc.code), exc.message, ref_id=ref_id, turn_id=turn_id)
            return

        self._done_emitted_turns.add(turn_id)
        await self._send_json(
            build_bbp_envelope(
                "turn.done",
                {"turn_id": turn_id, "finish_reason": "cancelled"},
                seq=self._next_seq(),
            )
        )
        # 严格遵循取消复位观测边界：补充发送合法结构的 terminal_state=idle
        await self._send_json(
            build_bbp_envelope(
                "ui.state",
                {"widget_id": "terminal_state", "state": TerminalState.IDLE.value},
                seq=self._next_seq(),
            )
        )

    async def _handle_bot_switch(self, payload: Mapping[str, Any], *, ref_id: str | None) -> None:
        assert self.node_id is not None
        direction = str(payload["direction"])
        if direction != "request":
            await self._send_error(
                "INVALID_ENVELOPE",
                t("device.error.bot_switch_direction_invalid", lang=self._device_lang),
                ref_id=ref_id,
            )
            return

        target_bot_id = str(payload["target_bot_id"])
        res = await self._core.switch_bot(self.node_id, target_bot_id, reason="bbp_lite_switch")
        out_payload: dict[str, Any] = {
            "direction": "result",
            "ok": bool(res.ok),
        }
        if res.active_bot_id:
            out_payload["active_bot_id"] = res.active_bot_id
        if res.previous_bot_id:
            out_payload["previous_bot_id"] = res.previous_bot_id
        if not res.ok:
            out_payload["error"] = res.error or res.error_code or "BOT_NOT_FOUND"

        await self._send_json(
            build_bbp_envelope("bot.switch", out_payload, seq=self._next_seq())
        )

    async def _handle_ui_state(self, payload: Mapping[str, Any]) -> None:
        assert self.node_id is not None
        raw_state_lang = payload.get("lang") or payload.get("locale")
        if isinstance(raw_state_lang, str) and raw_state_lang.strip():
            self._device_lang = normalize_lang(raw_state_lang)
            set_lang_fn = getattr(self._core, "set_node_lang", None)
            if callable(set_lang_fn):
                set_lang_fn(self.node_id, self._device_lang)
        ledger = getattr(self._core, "ledger", None)
        if ledger is not None:
            append_fn = getattr(ledger, "aappend", None) or getattr(ledger, "append", None)
            if callable(append_fn):
                try:
                    res = append_fn(
                        command="bbp_lite.ui_state",
                        params={
                            "node_id": self.node_id,
                            "card_id": payload.get("card_id"),
                            "widget_id": payload.get("widget_id"),
                            "state": payload.get("state"),
                            "selected_action_id": payload.get("selected_action_id"),
                        },
                        layer1="allow",
                        layer2="allow",
                        final="allow",
                        reason="终端上报界面组件交互状态",
                    )
                    if hasattr(res, "__await__"):
                        await res
                except Exception:  # noqa: BLE001
                    pass
        # P1：将终端上报的 ui.state 完整字段回投中枢 EventBus，
        # 供 HubCore 完成互动卡片与主动通知回执闭环
        event_bus = getattr(self._core, "event_bus", None)
        if event_bus is not None:
            ui_payload: dict[str, Any] = {
                "node_id": self.node_id,
                "card_id": payload.get("card_id"),
                "widget_id": payload.get("widget_id"),
                "state": payload.get("state"),
                "selected_action_id": payload.get("selected_action_id"),
            }
            for passthrough_key in (
                "notice_id",
                "job_id",
                "command_id",
                "generation",
                "badge_count",
                "silent_only",
                "screen_woken",
                "ack_text",
                "detail",
            ):
                if passthrough_key in payload and payload.get(passthrough_key) is not None:
                    ui_payload[passthrough_key] = payload.get(passthrough_key)
            ui_ev = HubEvent(
                event_type="ui_state",
                node_id=self.node_id,
                payload=ui_payload,
            )
            apub = getattr(event_bus, "apublish", None)
            if callable(apub):
                try:
                    await apub(ui_ev)
                except Exception:  # noqa: BLE001
                    pass

    async def _handle_approval_decision(
        self,
        payload: Mapping[str, Any],
        *,
        ref_id: str | None,
    ) -> None:
        assert self.node_id is not None
        approval_id = str(payload["approval_id"])
        interaction_id = str(payload["interaction_id"])
        nonce_token = str(payload["nonce_token"])
        decision = str(payload["decision"])
        source = str(payload["source"])
        decided_at_ms = int(payload["decided_at_ms"])

        selected_idx = payload.get("selected_option_index")
        selected_label = payload.get("selected_option_label") or payload.get("selected_option")

        expires_at_ms = self._approval_expiries_ms.get(approval_id)
        if expires_at_ms is not None and decided_at_ms > expires_at_ms:
            # 超时按故障闭锁强制转成 timeout/timeout_fail_closed 提交门控并报错
            has_pending = bool(
                self._core.state_machine.has_pending_approval(
                    self.node_id, approval_id=approval_id
                )
            )
            if has_pending:
                self._suppress_idle_timeout_count += 1
            if len(self._locally_timed_out_approvals) > 256:
                self._locally_timed_out_approvals.clear()
            self._locally_timed_out_approvals.add(approval_id)
            try:
                await self._core.submit_approval_decision(
                    approval_id=approval_id,
                    node_id=self.node_id,
                    decision="timeout",
                    interaction_id=interaction_id,
                    nonce_token=nonce_token,
                    source="timeout_fail_closed",
                    origin_kind="bbp_lite",
                    channel="bbp_lite",
                )
            except CoreError:
                self._locally_timed_out_approvals.discard(approval_id)
                if has_pending and self._suppress_idle_timeout_count > 0:
                    self._suppress_idle_timeout_count -= 1
            await self._send_error(
                "APPROVAL_TIMEOUT",
                f"物理审批 {approval_id} 超时（decided_at_ms={decided_at_ms} > {expires_at_ms}），"
                "已执行故障闭锁拒绝",
                ref_id=ref_id,
            )
            return

        if len(self._locally_decided_approvals) > 256:
            self._locally_decided_approvals.clear()
        self._locally_decided_approvals.add(approval_id)
        try:
            await self._core.submit_approval_decision(
                approval_id=approval_id,
                node_id=self.node_id,
                decision=decision,
                interaction_id=interaction_id,
                nonce_token=nonce_token,
                source=source,
                origin_kind="bbp_lite",
                channel="bbp_lite",
                selected_option_index=int(selected_idx) if selected_idx is not None else None,
                selected_option_label=str(selected_label) if selected_label is not None else None,
            )
        except CoreError as exc:
            self._locally_decided_approvals.discard(approval_id)
            if exc.code == CoreErrorCode.INVALID_STATE_TRANSITION:
                err_code = "APPROVAL_NOT_FOUND"
            else:
                sec_code = getattr(exc, "security_error_code", None)
                err_code = str(sec_code) if sec_code is not None else str(exc.code)
            await self._send_error(err_code, exc.message, ref_id=ref_id)

    async def _handle_device_result(
        self,
        payload: Mapping[str, Any],
        *,
        ref_id: str | None,
    ) -> None:
        assert self.node_id is not None
        invoke_id = str(payload["invoke_id"])
        ok = bool(payload["ok"])
        result_payload = payload.get("payload")
        err_obj = payload.get("error")
        if ok and isinstance(result_payload, Mapping):
            self._sync_device_telemetry_from_result(result_payload)
        try:
            await self._core.submit_device_result(
                node_id=self.node_id,
                invoke_id=invoke_id,
                ok=ok,
                payload=result_payload if isinstance(result_payload, Mapping) else None,
                error=err_obj if isinstance(err_obj, Mapping) else None,
            )
        except CoreError as exc:
            await self._send_error(str(exc.code), exc.message, ref_id=ref_id)

    def _sync_device_telemetry_from_result(self, result_payload: Mapping[str, Any]) -> None:
        """从设备回传的 device.result 中提取真实电源遥测与锁屏状态并回写注册表缓存。"""
        if self.node_id is None:
            return
        registry = getattr(self._core, "registry", None)
        update_fn = getattr(registry, "update_telemetry", None) if registry is not None else None
        if not callable(update_fn):
            return

        # 兼容扁平字段与嵌套在 readings / sensors / metrics 内的遥测结构
        sources: list[Mapping[str, Any]] = [result_payload]
        for sub_key in ("readings", "sensors", "metrics"):
            sub = result_payload.get(sub_key)
            if isinstance(sub, Mapping):
                sources.append(sub)

        def _pick(key: str) -> Any:
            for src in sources:
                if key in src and src[key] is not None:
                    return src[key]
            return None

        kwargs: dict[str, Any] = {}
        raw_pct = _pick("battery_pct")
        if isinstance(raw_pct, int) and not isinstance(raw_pct, bool) and 0 <= raw_pct <= 100:
            kwargs["battery_pct"] = raw_pct
        raw_mv = _pick("battery_mv")
        if isinstance(raw_mv, int) and not isinstance(raw_mv, bool) and raw_mv >= 0:
            kwargs["battery_mv"] = raw_mv
        raw_chg = _pick("charging")
        if isinstance(raw_chg, bool):
            kwargs["charging"] = raw_chg
        raw_usb = _pick("usb_present")
        if raw_usb is None:
            raw_usb = _pick("usb_power")
        if isinstance(raw_usb, bool):
            kwargs["usb_present"] = raw_usb
        raw_bat_present = _pick("battery_present")
        if isinstance(raw_bat_present, bool):
            kwargs["battery_present"] = raw_bat_present
        raw_locked = _pick("screen_locked")
        if isinstance(raw_locked, bool):
            kwargs["screen_locked"] = raw_locked

        if kwargs:
            with contextlib.suppress(Exception):
                update_fn(self.node_id, **kwargs)

    def _resolve_event_turn_id(self, event: HubEvent) -> str:
        if event.turn_id:
            return event.turn_id
        if event.task_id and event.task_id in self._task_to_turn:
            return self._task_to_turn[event.task_id]
        if self._current_turn_id:
            return self._current_turn_id
        if self._last_turn_id:
            return self._last_turn_id
        return f"hub-turn-{uuid.uuid4().hex[:8]}"

    async def _flush_auth_window_events(self) -> None:
        """在设备完成注册后，按 FIFO 顺序投递认证窗口内暂存的目标设备事件。"""
        if self._flushing_auth_window or self.node_id is None:
            return
        if not self._pending_auth_window_events:
            return
        self._flushing_auth_window = True
        try:
            while self._pending_auth_window_events:
                pending_ev = self._pending_auth_window_events.popleft()
                if pending_ev.node_id != self.node_id:
                    continue
                await self._project_outbound_event(pending_ev)
        finally:
            self._flushing_auth_window = False

    async def handle_outbound_event(self, event: HubEvent) -> None:
        """将中枢 EventBus 统一事件投影为下行 BBP-Lite/1.0 JSON 帧或 16B 音频二进制帧。"""
        if self.node_id is None:
            # 注册尚未落库前的极短认证窗口期：仅暂存明确指向已认证设备的事件，严防跨设备泄露
            if (
                self._auth_device_id
                and event.node_id is not None
                and event.node_id == self._auth_device_id
            ):
                if len(self._pending_auth_window_events) >= self._max_pending_auth_window_events:
                    self._pending_auth_window_events.popleft()
                    logger.warning(
                        "设备 %s 认证窗口待投递事件队列达到上限 %d，已丢弃最旧事件",
                        self._auth_device_id,
                        self._max_pending_auth_window_events,
                    )
                self._pending_auth_window_events.append(event)
            return
        if event.node_id is not None and event.node_id != self.node_id:
            return
        if self._flushing_auth_window or self._pending_auth_window_events:
            # 窗口回放尚未结束时按顺序入队，防止后到事件插队乱序
            if len(self._pending_auth_window_events) >= self._max_pending_auth_window_events:
                self._pending_auth_window_events.popleft()
            self._pending_auth_window_events.append(event)
            if not self._flushing_auth_window:
                await self._flush_auth_window_events()
            return
        await self._project_outbound_event(event)

    async def _project_outbound_event(self, event: HubEvent) -> None:
        """执行单条已归属本连接设备的下行事件投影。"""
        assert self.node_id is not None
        ev_type = event.event_type
        payload = event.payload

        if ev_type == "text_delta":
            turn_id = self._resolve_event_turn_id(event)
            if turn_id in self._cancelled_turns:
                return
            delta_text = str(payload.get("text") or "")
            if delta_text:
                if payload.get("final") is True:
                    self._turn_text_cache[turn_id] = delta_text
                else:
                    self._turn_text_cache[turn_id] = (
                        f"{self._turn_text_cache.get(turn_id, '')}{delta_text}"
                    )[-4096:]
                if len(self._turn_text_cache) > 128:
                    self._turn_text_cache.pop(next(iter(self._turn_text_cache)))
            await self._send_json(
                build_bbp_envelope(
                    "turn.delta",
                    {
                        "turn_id": turn_id,
                        "text_delta": delta_text,
                        "final_chunk": bool(payload.get("final", False)),
                    },
                    seq=self._next_seq(),
                )
            )
            return

        if ev_type == "task_done":
            turn_id = self._resolve_event_turn_id(event)
            if turn_id in self._done_emitted_turns or turn_id in self._cancelled_turns:
                self._clear_pending_mp3()
                self._turn_audio_started.discard(turn_id)
                self._turn_audio_eos_sent.discard(turn_id)
                return
            if self._pending_mp3_buf and turn_id not in self._cancelled_turns:
                await self._flush_pending_mp3(is_final=True)
            else:
                self._clear_pending_mp3()
            # 整句在流式切句阶段已发过音频（final=False）而尾句为空时，
            # 仅在流仍有效且未被按停时补发唯一一帧结束标志
            audio_keys = [k for k in (turn_id, event.task_id) if k]
            had_audio = any(k in self._turn_audio_started for k in audio_keys)
            had_eos = any(k in self._turn_audio_eos_sent for k in audio_keys)
            playout_clock = getattr(self._core, "playout_clock", None)
            stream_still_active = True
            if playout_clock is not None and self.node_id:
                node_snap = playout_clock.get_node_snapshot(self.node_id)
                if node_snap is not None and (
                    not node_snap.get("active") or node_snap.get("stopped_by_user")
                ):
                    stream_still_active = False
            if (
                had_audio
                and not had_eos
                and stream_still_active
                and turn_id not in self._cancelled_turns
            ):
                eos_frame = encode_bbp_audio_frame(
                    b"",
                    codec=self._preferred_codec,
                    sample_rate_hz=self._preferred_rate_hz,
                    channels=1,
                    frame_ms=self._preferred_frame_ms,
                    seq=self._audio_out_seq,
                    timestamp_ms=self._audio_out_ts_ms,
                    end_of_stream=True,
                    offline_replay=False,
                )
                self._audio_out_seq += 1
                await self._send_bytes(eos_frame)
                for k in audio_keys:
                    self._turn_audio_eos_sent.add(k)
            for k in audio_keys:
                self._turn_audio_started.discard(k)
                self._turn_audio_eos_sent.discard(k)
            raw_final = str(payload.get("final_state") or "completed").lower()
            finish_reason = "cancelled" if raw_final == "cancelled" else "completed"
            done_payload: dict[str, Any] = {
                "turn_id": turn_id,
                "finish_reason": finish_reason,
            }
            summary_text = payload.get("summary_text")
            if isinstance(summary_text, str):
                done_payload["final_text"] = summary_text
            self._done_emitted_turns.add(turn_id)
            await self._send_json(
                build_bbp_envelope("turn.done", done_payload, seq=self._next_seq())
            )
            return

        if ev_type == "task_error":
            self._clear_pending_mp3()
            turn_id = self._resolve_event_turn_id(event)
            if turn_id in self._done_emitted_turns:
                return
            err_code = str(payload.get("code") or "ADAPTER_ERROR")
            err_msg = sanitize_core_text(
                str(
                    payload.get("message")
                    or t("device.fallback.adapter_error", lang=self._device_lang)
                ),
                max_chars=512,
                fallback=err_code,
            )
            self._done_emitted_turns.add(turn_id)
            await self._send_json(
                build_bbp_envelope(
                    "turn.done",
                    {
                        "turn_id": turn_id,
                        "finish_reason": "error",
                        "error": {"code": err_code, "message": err_msg},
                    },
                    seq=self._next_seq(),
                )
            )
            return

        if ev_type == "assistant_card":
            raw_actions = payload.get("actions")
            safe_actions: list[dict[str, str]] = []
            if isinstance(raw_actions, list):
                for item in raw_actions[:8]:
                    if isinstance(item, Mapping):
                        aid = str(item.get("action_id") or "").strip()[:64]
                        lbl = _clip_utf8_text(
                            str(item.get("label") or "").strip()
                            or t("device.fallback.confirm_label", lang=self._device_lang),
                            MAX_LABEL_OR_OPTION_UTF8_BYTES,
                        )
                        if aid:
                            safe_actions.append({"action_id": aid, "label": lbl})
            urgency = str(payload.get("urgency") or "normal")
            if urgency not in ("low", "normal", "high"):
                urgency = "normal"
            ttl = int(payload.get("ttl_seconds") or 120)
            ttl = max(5, min(3600, ttl))
            card_payload: dict[str, Any] = {
                "card_id": str(payload.get("card_id") or f"card-{uuid.uuid4().hex[:10]}")[:64],
                "title": str(
                    payload.get("title")
                    or t("device.fallback.notice_title", lang=self._device_lang)
                )[:128],
                "body": str(payload.get("body") or " ")[:2048],
                "urgency": urgency,
                "ttl_seconds": ttl,
            }
            if safe_actions:
                card_payload["actions"] = safe_actions
            await self._send_json(
                build_bbp_envelope("ui.card", card_payload, seq=self._next_seq())
            )
            return

        if ev_type == "approval_prompt":
            approval_id = str(payload.get("approval_id") or "")
            interaction_id = str(payload.get("interaction_id") or "")
            if not _UUID4_RE.match(approval_id):
                approval_id = str(uuid.uuid4())
            if not _UUID4_RE.match(interaction_id):
                interaction_id = str(uuid.uuid4())
            nonce_token = str(payload.get("nonce_token") or "")
            if len(nonce_token) < 32:
                nonce_token = f"nonce_{uuid.uuid4().hex}_{uuid.uuid4().hex[:8]}"[:128]
            expires_at_ms = int(payload.get("expires_at_ms") or 0)
            self._approval_expiries_ms[approval_id] = expires_at_ms

            bot_id = str(event.bot_id or "system-bot")
            if len(bot_id) < 3:
                bot_id = f"{bot_id}-bot"
            ttl_sec = int(payload.get("ttl_seconds") or 60)
            ttl_sec = max(5, min(300, ttl_sec))
            risk = str(payload.get("risk_level") or "high")
            if risk not in ("low", "medium", "high", "critical"):
                risk = "high"

            req_payload: dict[str, Any] = {
                "approval_id": approval_id,
                "interaction_id": interaction_id,
                "nonce_token": nonce_token[:128],
                "bot_id": bot_id,
                "action": str(payload.get("action") or "confirm")[:128],
                "title": str(
                    payload.get("title")
                    or t("device.fallback.approval_title", lang=self._device_lang)
                )[:96],
                "summary": str(
                    payload.get("summary")
                    or t("device.fallback.approval_summary", lang=self._device_lang)
                )[:512],
                "risk_level": risk,
                "ttl_seconds": ttl_sec,
                "expires_at_ms": max(0, expires_at_ms),
            }
            raw_options = payload.get("options")
            if isinstance(raw_options, list) and len(raw_options) >= 2:
                seen_opts: set[str] = set()
                cleaned_opts: list[str] = []
                for opt in raw_options[:8]:
                    opt_s = _clip_utf8_text(str(opt), MAX_LABEL_OR_OPTION_UTF8_BYTES)
                    if opt_s and opt_s not in seen_opts:
                        seen_opts.add(opt_s)
                        cleaned_opts.append(opt_s)
                if len(cleaned_opts) >= 2:
                    req_payload["options"] = cleaned_opts

            await self._send_json(
                build_bbp_envelope("approval.request", req_payload, seq=self._next_seq())
            )
            return

        if ev_type in {"approval_resolved", "approval_revoked"}:
            approval_id = str(payload.get("approval_id") or "").strip()
            if not approval_id:
                return
            self._approval_expiries_ms.pop(approval_id, None)
            was_local_timeout = approval_id in self._locally_timed_out_approvals
            self._locally_timed_out_approvals.discard(approval_id)
            was_local_decision = approval_id in self._locally_decided_approvals
            self._locally_decided_approvals.discard(approval_id)
            decision_val = str(payload.get("decision") or "").strip().lower()
            is_revoked = (
                ev_type == "approval_revoked"
                or bool(payload.get("revoked", False))
                or decision_val in {"timeout", "cancelled"}
            )
            if is_revoked:
                # 客户端自行上报过期且已收到 APPROVAL_TIMEOUT 报错时，
                # 未声明 approval_ack 的旧端不重复推撤回帧
                if was_local_timeout and not self._supports_approval_result_ack:
                    return
                await self._send_json(
                    build_bbp_envelope(
                        "approval.revoke",
                        {
                            "approval_id": approval_id,
                            "reason": decision_val or "revoked",
                        },
                        seq=self._next_seq(),
                    )
                )
            else:
                # 本连接自行裁决时，仅向声明 capabilities.approval_ack=true 的终端回推确认帧；
                # 若系控制台或外部渠道代为裁决，则始终推送以清理本机挂起卡片。
                if was_local_decision and not self._supports_approval_result_ack:
                    return
                await self._send_json(
                    build_bbp_envelope(
                        "approval.result",
                        {
                            "approval_id": approval_id,
                            "decision": decision_val or "deny",
                            "accepted": True,
                        },
                        seq=self._next_seq(),
                    )
                )
            return

        if ev_type == "audio_config":
            cfg_gen = max(0, int(payload.get("generation") or self._downlink_audio_gen))
            cfg_reason = str(payload.get("reason") or "")[:128]
            if cfg_reason in {"handoff_stop_origin", "voice_stop_playout"}:
                # 跨端交接停原端或语音指令停声：同步递增网关下行代次并清空挂起 MP3，阻止原端残流续发
                self._downlink_audio_gen = max(self._downlink_audio_gen + 1, cfg_gen)
                self._clear_pending_mp3()
            cfg_payload: dict[str, Any] = {
                "prebuf_ms": int(payload.get("prebuf_ms") or 240),
                "rebuf_ms": int(payload.get("rebuf_ms") or 180),
                "short_eos_immediate": bool(payload.get("short_eos_immediate", True)),
                "generation": cfg_gen,
            }
            if payload.get("message_id"):
                cfg_payload["message_id"] = str(payload["message_id"])[:128]
            if cfg_reason:
                cfg_payload["reason"] = cfg_reason
            self._supports_audio_config_sync = True
            self._last_sent_audio_config_gen = cfg_gen
            if cfg_payload.get("message_id"):
                self._last_sent_audio_config_mid = str(cfg_payload["message_id"])
            await self._send_json(
                build_bbp_envelope("audio.config", cfg_payload, seq=self._next_seq())
            )
            return

        if ev_type == "proactive_notice":
            notice_payload: dict[str, Any] = {
                "notice_id": str(payload.get("notice_id") or f"ntc-{self._next_seq()}")[:128],
                "category": str(payload.get("category") or "proactive"),
                "title": str(payload.get("title") or "通知")[:128],
                "summary": str(payload.get("summary") or "")[:1024],
                "urgency": str(payload.get("urgency") or "normal"),
                "silent_only": bool(payload.get("silent_only", False)),
                "wake_screen": bool(payload.get("wake_screen", True)),
                "badge_count": max(0, int(payload.get("badge_count") or 0)),
            }
            for opt_key in ("job_id", "command_id", "source", "reason"):
                if payload.get(opt_key):
                    notice_payload[opt_key] = str(payload[opt_key])[:256]
            if payload.get("generation") is not None:
                notice_payload["generation"] = max(0, int(payload["generation"]))
            await self._send_json(
                build_bbp_envelope("proactive.notice", notice_payload, seq=self._next_seq())
            )
            return

        if ev_type == "device_invoke":
            cmd = str(payload.get("command") or "")
            timeout_ms = int(payload.get("timeout_ms") or 5000)
            timeout_ms = max(1, min(600_000, timeout_ms))
            invoke_payload = {
                "invoke_id": str(payload.get("invoke_id") or "")[:64],
                "command": cmd,
                "params": dict(payload.get("params") or {}),
                "timeout_ms": timeout_ms,
            }
            await self._send_json(
                build_bbp_envelope("device.invoke", invoke_payload, seq=self._next_seq())
            )
            return

        if ev_type == "agent_status":
            norm_state = str(payload.get("state") or "").strip().lower()
            detail = str(payload.get("detail") or "").strip()
            if norm_state == TerminalState.IDLE.value:
                if detail == "device_registered":
                    return
                safe_bot_idle = str(event.bot_id or "system-bot").strip().lower()
                if len(safe_bot_idle) < 3:
                    safe_bot_idle = f"{safe_bot_idle or 'hub'}-bot"
                self._last_synced_turn_status.pop(f"companion-{safe_bot_idle}"[:64], None)
                if event.turn_id and event.turn_id in self._suppress_idle_turn_ids:
                    self._suppress_idle_turn_ids.discard(event.turn_id)
                    return
                if detail == "approval_timeout" and self._suppress_idle_timeout_count > 0:
                    self._suppress_idle_timeout_count -= 1
                    return
                await self._send_json(
                    build_bbp_envelope(
                        "ui.state",
                        {"widget_id": "terminal_state", "state": TerminalState.IDLE.value},
                        seq=self._next_seq(),
                    )
                )
                return

            # P1：将活跃回合内非空闲 agent_status 复用冻结原语 turn.ack 同步给端侧；
            # 对适配器主动上报的伴随监听态（非本机内部录音启动事件）同样通过 turn.ack 合法枚举同步。
            if norm_state in {
                TerminalState.LISTENING.value,
                TerminalState.THINKING.value,
                TerminalState.RESPONDING.value,
                TerminalState.SPEAKING.value,
            }:
                internal_dup_details = {
                    "begin_turn",
                    "turn_start",
                    "turn_started",
                    "offline_queued_turn_start",
                    "voice_alias_rerouted",
                    "listening",
                    "dispatch_turn",
                    "dispatched_to_adapter",
                    "adapter_text_delta",
                    "adapter_tts_audio",
                    "mcp_speak",
                    "mcp_speak_completed",
                }
                if detail in internal_dup_details:
                    return
                if norm_state == TerminalState.LISTENING.value and not detail:
                    return
                active_tid: str | None = None
                if event.turn_id:
                    active_tid = event.turn_id
                elif event.task_id and event.task_id in self._task_to_turn:
                    active_tid = self._task_to_turn[event.task_id]
                safe_bot = str(event.bot_id or "system-bot").strip().lower()
                if len(safe_bot) < 3:
                    safe_bot = f"{safe_bot or 'hub'}-bot"
                if norm_state == TerminalState.LISTENING.value and not active_tid:
                    active_tid = f"companion-{safe_bot}"[:64]
                if (
                    not active_tid
                    or active_tid in self._done_emitted_turns
                    or active_tid in self._cancelled_turns
                ):
                    return
                dedup_sig = (norm_state, detail)
                if self._last_synced_turn_status.get(active_tid) == dedup_sig:
                    return
                self._last_synced_turn_status[active_tid] = dedup_sig
                if len(self._last_synced_turn_status) > 256:
                    self._last_synced_turn_status.pop(next(iter(self._last_synced_turn_status)))

                task_id_val = str(event.task_id or f"status-{active_tid}")[:128]
                ack_payload: dict[str, Any] = {
                    "turn_id": active_tid[:64],
                    "accepted": True,
                    "task_id": task_id_val,
                    "state": norm_state,
                    "bot_id": safe_bot[:64],
                }
                if detail:
                    ack_payload["activity_label"] = detail[:128]
                await self._send_json(
                    build_bbp_envelope("turn.ack", ack_payload, seq=self._next_seq())
                )
            return

        if ev_type == "bot_switched":
            # 控制台或持久语音切角后主动推送 bot.switch(result) 同步硬件 NVS，避免重连回弹；
            # 单轮点名切流（voice_alias）仅影响当次回合，不覆写硬件持久化默认 Bot。
            if str(payload.get("reason") or "") in {"bbp_lite_switch", "voice_alias"}:
                return
            active_bot = str(payload.get("active_bot_id") or "").strip()
            if not active_bot:
                return
            sw_payload: dict[str, Any] = {
                "direction": "result",
                "ok": bool(payload.get("ok", True)),
                "active_bot_id": active_bot,
            }
            prev_bot = str(payload.get("previous_bot_id") or "").strip()
            if prev_bot:
                sw_payload["previous_bot_id"] = prev_bot
            await self._send_json(
                build_bbp_envelope("bot.switch", sw_payload, seq=self._next_seq())
            )
            return

        if ev_type == "tts_audio":
            resolved_turn = (
                event.turn_id
                or (self._task_to_turn.get(event.task_id) if event.task_id else None)
                or event.task_id
            )
            if resolved_turn and resolved_turn in self._cancelled_turns:
                self._clear_pending_mp3()
                return
            stream_key = (
                str(
                    payload.get("message_id")
                    or event.turn_id
                    or event.task_id
                    or event.session_id
                    or ""
                ).strip()
                or None
            )
            if payload.get("interrupted") is True:
                self._downlink_audio_gen += 1
                self._clear_pending_mp3()
                self._forget_avatar_cue_key(stream_key)
                if not payload.get("chunk_b64"):
                    return
            chunk_b64 = payload.get("chunk_b64")
            if not isinstance(chunk_b64, str) or not chunk_b64:
                return
            try:
                raw_audio = base64.b64decode(chunk_b64, validate=False)
            except (binascii.Error, ValueError):
                return
            if not raw_audio:
                return

            # 当由 mcp_speak 直接发声且附带文本时，同步将字幕下发至屏幕展示
            spoken_text = str(payload.get("text") or "").strip()
            msg_id_raw = str(payload.get("message_id") or "").strip()
            effective_spoken_text = spoken_text or (
                self._turn_text_cache.get(resolved_turn, "") if resolved_turn else ""
            )
            if spoken_text and payload.get("source") == "mcp_speak":
                msg_id = (msg_id_raw or f"spk-{uuid.uuid4().hex[:8]}")[:48]
                await self._send_json(
                    build_bbp_envelope(
                        "turn.delta",
                        {
                            "turn_id": msg_id,
                            "text_delta": spoken_text[:2048],
                            "final_chunk": True,
                        },
                        seq=self._next_seq(),
                    )
                )

            raw_cue = payload.get("avatar_cue")
            cue_dict = normalize_avatar_cue(
                raw_cue if isinstance(raw_cue, Mapping) else None,
                fallback_text=spoken_text,
                urgency=str(payload.get("urgency") or "normal"),
            )
            is_stub = _is_stub_tts_payload(payload)
            gen_snapshot = self._downlink_audio_gen

            mime_type = str(payload.get("mime_type") or "audio/mpeg").lower()
            is_final = bool(payload.get("final", False))
            if "mpeg" in mime_type or "mp3" in mime_type:
                mp3_key = stream_key or "_"
                if self._pending_mp3_buf and self._pending_mp3_key != mp3_key:
                    await self._flush_pending_mp3(is_final=False)
                if not is_final:
                    max_mp3_bytes = 8 * 1024 * 1024
                    if len(self._pending_mp3_buf) + len(raw_audio) <= max_mp3_bytes:
                        self._pending_mp3_key = mp3_key
                        self._pending_mp3_mime = mime_type
                        self._pending_mp3_turn_id = resolved_turn
                        self._pending_mp3_message_id = msg_id_raw or self._pending_mp3_message_id
                        if effective_spoken_text and not self._pending_mp3_text:
                            self._pending_mp3_text = effective_spoken_text
                        if self._pending_mp3_cue is None and cue_dict is not None:
                            self._pending_mp3_cue = cue_dict
                        self._pending_mp3_is_stub = self._pending_mp3_is_stub or is_stub
                        self._pending_mp3_buf.extend(raw_audio)
                    else:
                        self._clear_pending_mp3()
                    return
                effective_cue = cue_dict
                effective_is_stub = is_stub
                effective_msg_id = msg_id_raw or self._pending_mp3_message_id
                merged_spoken_text = effective_spoken_text or self._pending_mp3_text
                if self._pending_mp3_buf and self._pending_mp3_key == mp3_key:
                    max_mp3_bytes = 8 * 1024 * 1024
                    if len(self._pending_mp3_buf) + len(raw_audio) <= max_mp3_bytes:
                        raw_audio = bytes(self._pending_mp3_buf) + raw_audio
                    if self._pending_mp3_cue is not None:
                        effective_cue = self._pending_mp3_cue
                    effective_is_stub = self._pending_mp3_is_stub or is_stub
                    self._clear_pending_mp3()
                await self._emit_avatar_cue_once(effective_cue, stream_key=stream_key)
                sent_ok = await self._emit_downlink_tts_frames(
                    raw_audio,
                    mime_type=mime_type,
                    is_final=is_final,
                    is_stub=effective_is_stub,
                    turn_id=resolved_turn,
                    message_id=effective_msg_id,
                    spoken_text=merged_spoken_text,
                    gen_guard=gen_snapshot,
                )
                self._forget_avatar_cue_key(stream_key)
                if sent_ok and msg_id_raw and payload.get("source") == "mcp_speak":
                    confirm_fn = getattr(self._core, "confirm_delivery_receipt", None)
                    if callable(confirm_fn):
                        with contextlib.suppress(Exception):
                            await confirm_fn(
                                msg_id_raw,
                                node_id=self.node_id,
                                stage="dispatched",
                                detail="bbp_lite_frames_sent",
                            )
                return

            await self._emit_avatar_cue_once(cue_dict, stream_key=stream_key)
            sent_ok = await self._emit_downlink_tts_frames(
                raw_audio,
                mime_type=mime_type,
                is_final=is_final,
                is_stub=is_stub,
                turn_id=resolved_turn,
                message_id=msg_id_raw or None,
                spoken_text=effective_spoken_text,
                gen_guard=gen_snapshot,
            )
            if is_final:
                self._forget_avatar_cue_key(stream_key)
            if sent_ok and msg_id_raw and payload.get("source") == "mcp_speak":
                confirm_fn = getattr(self._core, "confirm_delivery_receipt", None)
                if callable(confirm_fn):
                    with contextlib.suppress(Exception):
                        await confirm_fn(
                            msg_id_raw,
                            node_id=self.node_id,
                            stage="dispatched",
                            detail="bbp_lite_frames_sent",
                        )

    async def _emit_downlink_tts_frames(
        self,
        raw_audio: bytes,
        *,
        mime_type: str,
        is_final: bool,
        is_stub: bool = False,
        turn_id: str | None = None,
        message_id: str | None = None,
        spoken_text: str = "",
        gen_guard: int | None = None,
    ) -> bool:
        """将 TTS 音频转换为设备受支持格式，并按 60 ms 标准 PCM 帧与柔性节拍分片发送。

        返回值：True 表示本段全部帧完整发出；False 表示因取消/停声/代次切换/空帧被中止。
        """
        if turn_id and turn_id in self._cancelled_turns:
            return False
        if gen_guard is not None and gen_guard != self._downlink_audio_gen:
            return False
        codec: Literal["opus", "lc3", "pcm16le"] = "pcm16le"
        sample_rate_hz: Literal[8000, 16000, 24000, 48000] = self._preferred_rate_hz
        channels: Literal[1, 2] = 1
        frame_bytes = raw_audio

        if "opus" in mime_type:
            codec = "opus"
        elif "lc3" in mime_type:
            codec = "lc3"
        elif "pcm" in mime_type:
            codec = "pcm16le"
        else:
            # 真实 MP3 流优先使用宿主机 ffmpeg 精确解码为目标采样率单声道 PCM16LE，防假音频
            # 通过帧头魔数快检解耦本地 TTS 开关，确保北向真实原声 MP3 均走真解码
            decoded_via_ffmpeg = False
            looks_like_mp3 = raw_audio.startswith(b"ID3") or (
                len(raw_audio) >= 2 and raw_audio[0] == 0xFF and (raw_audio[1] & 0xE0) == 0xE0
            )
            if ("mpeg" in mime_type or "mp3" in mime_type) and looks_like_mp3:
                from botbod_hub.media.providers import (
                    decode_audio_with_ffmpeg,
                    find_ffmpeg_binary,
                )

                if find_ffmpeg_binary() is not None:
                    try:
                        frame_bytes = await decode_audio_with_ffmpeg(
                            raw_audio,
                            input_format="mp3",
                            sample_rate_hz=self._preferred_rate_hz,
                            channels=1,
                        )
                        codec = "pcm16le"
                        sample_rate_hz = self._preferred_rate_hz
                        channels = 1
                        decoded_via_ffmpeg = True
                    except MediaPipelineError:
                        decoded_via_ffmpeg = False

            if not decoded_via_ffmpeg:
                # 将 wav/离线 mp3 解码为规范 PCM16LE 以便打包为符合音频帧头规范的二进制帧
                try:
                    pcm = await self._core.media.decode_audio(raw_audio, mime_type=mime_type)
                    codec = "pcm16le"
                    sample_rate_hz = _nearest_supported_rate(pcm.sample_rate_hz)
                    channels = 2 if pcm.channels == 2 else 1
                    raw_pcm = pcm.pcm_bytes
                    if sample_rate_hz != pcm.sample_rate_hz:
                        raw_pcm = resample_pcm16le(
                            raw_pcm, pcm.sample_rate_hz, sample_rate_hz, channels
                        )
                    frame_bytes = raw_pcm
                except MediaPipelineError:
                    codec = "pcm16le"
                    frame_bytes = raw_audio

        frame_ms_out: Literal[10, 20, 40, 60] = self._preferred_frame_ms
        if codec == "pcm16le":
            frame_ms_out = 60
            sample_align = channels * 2
            raw_step = (sample_rate_hz * sample_align * 60) // 1000
            bounded_step = min(MAX_BBP_AUDIO_PAYLOAD_BYTES, max(sample_align, raw_step))
            step = max(sample_align, (bounded_step // sample_align) * sample_align)
        else:
            step = MAX_BBP_AUDIO_PAYLOAD_BYTES

        total = len(frame_bytes)
        if total == 0:
            return False
        total_chunks = (total + step - 1) // step

        # 流式柔性节拍：前 6 片（约 360 ms）零等待灌满硬件预缓冲，后续按节拍平稳推流防爆 TCP 窗口
        pace_s = _resolve_downlink_pacing_s()
        enable_pacing = False
        if (
            codec == "pcm16le"
            and not is_stub
            and pace_s > 0.0
            and total_chunks >= _DOWNLINK_MIN_PACED_CHUNKS
        ):
            bytes_per_sec = sample_rate_hz * channels * 2
            total_duration_ms = (total * 1000.0) / bytes_per_sec if bytes_per_sec > 0 else 0.0
            enable_pacing = total_duration_ms > _DOWNLINK_MIN_PACED_DURATION_MS

        playout_clock = getattr(self._core, "playout_clock", None)
        voice_tracer = getattr(self._core, "voice_tracer", None)
        buffer_advisor = getattr(self._core, "buffer_advisor", None)
        # 优先使用与 delivery_tracker 一致的 message_id，其次 turn_id，最后兜底带 node_id 的流标识
        clean_msg_id = str(message_id or "").strip()
        stream_mid = (
            clean_msg_id
            or str(turn_id or "").strip()
            or f"downlink-{self.node_id or 'anon'}-{self._downlink_audio_gen}"
        )
        clean_spoken = str(spoken_text or "").strip()
        active_playout_gen = 0
        pending_sync_text = ""
        if playout_clock is not None and self.node_id:
            existing_snap = playout_clock.get_message_snapshot(stream_mid)
            if (
                existing_snap is not None
                and existing_snap.get("active")
                and existing_snap.get("node_id") == self.node_id
            ):
                active_playout_gen = int(existing_snap["generation"])
                if clean_spoken:
                    pending_sync_text = clean_spoken
            else:
                opened = playout_clock.open_stream(
                    node_id=self.node_id,
                    message_id=stream_mid,
                    turn_id=str(turn_id or ""),
                    full_text=clean_spoken,
                    sample_rate_hz=sample_rate_hz,
                )
                active_playout_gen = opened.generation
            # 对支持播放回执或曾下发过非零代次的终端，
            # 在开启新代次或切换流标识时主动下发 audio.config 同步代次与 message_id
            if (
                self._supports_audio_config_sync
                and active_playout_gen > 0
                and (
                    active_playout_gen != self._last_sent_audio_config_gen
                    or stream_mid != self._last_sent_audio_config_mid
                )
            ):
                tier = (
                    buffer_advisor.get_tier(self.node_id)
                    if buffer_advisor is not None
                    else None
                )
                sync_cfg: dict[str, Any] = {
                    "prebuf_ms": int(tier.prebuf_ms) if tier is not None else 240,
                    "rebuf_ms": int(tier.rebuf_ms) if tier is not None else 180,
                    "short_eos_immediate": (
                        bool(tier.short_eos_immediate) if tier is not None else True
                    ),
                    "generation": active_playout_gen,
                    "message_id": stream_mid[:128],
                    "reason": "stream_sync",
                }
                self._last_sent_audio_config_gen = active_playout_gen
                self._last_sent_audio_config_mid = stream_mid
                await self._send_json(
                    build_bbp_envelope("audio.config", sync_cfg, seq=self._next_seq())
                )

        for chunk_idx, offset in enumerate(range(0, total, step)):
            if turn_id and turn_id in self._cancelled_turns:
                return False
            if gen_guard is not None and gen_guard != self._downlink_audio_gen:
                return False
            if enable_pacing and chunk_idx >= _DOWNLINK_PREBUFFER_CHUNKS:
                await asyncio.sleep(pace_s)
                if turn_id and turn_id in self._cancelled_turns:
                    return False
                if gen_guard is not None and gen_guard != self._downlink_audio_gen:
                    return False
            piece = frame_bytes[offset : offset + step]
            already_eos = bool(turn_id and turn_id in self._turn_audio_eos_sent)
            last_piece = (offset + step >= total) and is_final and not already_eos
            if playout_clock is not None and self.node_id and active_playout_gen > 0:
                piece_samples = (len(piece) // (2 * channels)) if codec == "pcm16le" else 0
                allowed = playout_clock.record_sent_samples(
                    node_id=self.node_id,
                    message_id=stream_mid,
                    generation=active_playout_gen,
                    samples=piece_samples,
                    eos=last_piece,
                    sync_text=pending_sync_text if chunk_idx == 0 else "",
                )
                if not allowed:
                    return False
            encoded = encode_bbp_audio_frame(
                piece,
                codec=codec,
                sample_rate_hz=sample_rate_hz,
                channels=channels,
                frame_ms=frame_ms_out,
                seq=self._audio_out_seq,
                timestamp_ms=self._audio_out_ts_ms,
                end_of_stream=last_piece,
                offline_replay=False,
            )
            self._audio_out_seq += 1
            self._audio_out_ts_ms += frame_ms_out
            trace_key = str(turn_id or stream_mid or "").strip()
            if chunk_idx == 0 and voice_tracer is not None and trace_key:
                voice_tracer.mark_stage(
                    trace_key,
                    "gateway_first_frame",
                    node_id=self.node_id or "",
                    sample_rate_hz=sample_rate_hz,
                )
            if turn_id:
                self._turn_audio_started.add(turn_id)
                if last_piece:
                    self._turn_audio_eos_sent.add(turn_id)
            await self._send_bytes(encoded)
        return True

    async def _handle_audio_progress(self, payload: Mapping[str, Any]) -> None:
        """接收设备播报中的实时采样点、缓冲余量与欠载遥测，驱动声画时钟同步。"""
        assert self.node_id is not None
        message_id = str(payload.get("message_id") or "").strip()
        raw_samples = payload.get("played_samples")
        if not message_id or not isinstance(raw_samples, int) or isinstance(raw_samples, bool):
            return
        report_fn = getattr(self._core, "report_audio_progress", None)
        if callable(report_fn):
            await report_fn(
                node_id=self.node_id,
                message_id=message_id,
                played_samples=max(0, int(raw_samples)),
                buffer_ms=max(0, int(payload.get("buffer_ms") or 0)),
                underruns=max(0, int(payload.get("underruns") or 0)),
                generation=(
                    int(payload["generation"])
                    if isinstance(payload.get("generation"), int)
                    and not isinstance(payload.get("generation"), bool)
                    else None
                ),
                sample_rate_hz=(
                    int(payload["sample_rate_hz"])
                    if isinstance(payload.get("sample_rate_hz"), int)
                    and not isinstance(payload.get("sample_rate_hz"), bool)
                    else None
                ),
                state=str(payload.get("state") or "playing"),
            )

    async def _handle_audio_played(self, payload: Mapping[str, Any]) -> None:
        """接收设备端上报的音频播放完成或本地抢停回执，同步更新交付记录、时钟与自适应缓冲。"""
        assert self.node_id is not None
        message_id = str(payload.get("message_id") or "").strip()
        if not message_id:
            return
        raw_samples = payload.get("played_samples")
        played_samples = (
            int(raw_samples)
            if isinstance(raw_samples, int) and not isinstance(raw_samples, bool)
            else None
        )
        stopped_by_user = bool(payload.get("stopped_by_user", False))
        if stopped_by_user:
            # 用户按停声立即递增网关下行代次、清空挂起 MP3 缓冲并标记取消，阻止在途协程继续推帧
            self._downlink_audio_gen += 1
            self._clear_pending_mp3()
            self._cancelled_turns.add(message_id)
            playout_clock = getattr(self._core, "playout_clock", None)
            if playout_clock is not None:
                snap = playout_clock.get_message_snapshot(message_id)
                if snap and snap.get("turn_id"):
                    self._cancelled_turns.add(str(snap["turn_id"]))
            if self._current_turn_id:
                self._cancelled_turns.add(self._current_turn_id)
        underruns = (
            int(payload["underruns"])
            if isinstance(payload.get("underruns"), int)
            and not isinstance(payload.get("underruns"), bool)
            else 0
        )
        buffer_ms = (
            int(payload["buffer_ms"])
            if isinstance(payload.get("buffer_ms"), int)
            and not isinstance(payload.get("buffer_ms"), bool)
            else 0
        )
        generation = (
            int(payload["generation"])
            if isinstance(payload.get("generation"), int)
            and not isinstance(payload.get("generation"), bool)
            else None
        )
        sample_rate_hz = (
            int(payload["sample_rate_hz"])
            if isinstance(payload.get("sample_rate_hz"), int)
            and not isinstance(payload.get("sample_rate_hz"), bool)
            else None
        )
        report_played_fn = getattr(self._core, "report_audio_played", None)
        if callable(report_played_fn):
            await report_played_fn(
                node_id=self.node_id,
                message_id=message_id,
                played_samples=played_samples,
                buffer_ms=buffer_ms,
                underruns=underruns,
                generation=generation,
                sample_rate_hz=sample_rate_hz,
                stopped_by_user=stopped_by_user,
                detail=str(payload.get("detail") or "device_audio_played")[:128],
            )
            return
        confirm_fn = getattr(self._core, "confirm_delivery_receipt", None)
        if callable(confirm_fn):
            await confirm_fn(
                message_id,
                node_id=self.node_id,
                stage="cancelled" if stopped_by_user else "played",
                played_samples=played_samples,
                detail=str(payload.get("detail") or "device_audio_played")[:128],
            )

    async def _handle_bot_list(self, payload: Mapping[str, Any], *, ref_id: str | None) -> None:
        """处理富终端自主 bot.list 请求，返回当前已启用智能体清单与唯一激活项。"""
        assert self.node_id is not None
        if payload.get("direction") != "request":
            await self._send_error(
                "INVALID_ENVELOPE",
                t("device.error.bot_list_direction_invalid", lang=self._device_lang),
                ref_id=ref_id,
            )
            return
        bot_list_res = self._core.router.list_bots(node_id=self.node_id)
        bots_out: list[dict[str, Any]] = []
        for item in bot_list_res.bots:
            if not getattr(item, "authorized_for_node", True):
                continue
            caps = getattr(item, "capabilities", None)
            bots_out.append(
                {
                    "id": item.bot_id,
                    "display_name": item.display_name,
                    "enabled": True,
                    "healthy": bool(item.healthy),
                    "availability_status": str(
                        getattr(item, "availability_status", "loaded") or "loaded"
                    ),
                    "realtime_voice": bool(getattr(caps, "realtime_voice", False))
                    if caps is not None
                    else False,
                }
            )
        authorized_ids = {entry["id"] for entry in bots_out}
        if bot_list_res.active_bot_id and bot_list_res.active_bot_id in authorized_ids:
            active_bot = bot_list_res.active_bot_id
        elif bot_list_res.default_bot_id and bot_list_res.default_bot_id in authorized_ids:
            active_bot = bot_list_res.default_bot_id
        elif bots_out:
            active_bot = bots_out[0]["id"]
        else:
            # 该设备未获准使用任何 Bot（如全部撤权锁定），绝不下发未授权的默认 Bot 标识
            active_bot = ""
        await self._send_json(
            build_bbp_envelope(
                "bot.list",
                {
                    "direction": "result",
                    "active_bot_id": active_bot,
                    "bots": bots_out,
                },
                seq=self._next_seq(),
            )
        )

    async def _handle_wardrobe_event(
        self,
        payload: Mapping[str, Any],
        *,
        ref_id: str | None,
    ) -> None:
        """处理物理圆屏上行的全身衣橱交互事件（目录同步请求、点击选套装、开关自动穿搭与变身完成回执）。"""
        del ref_id
        assert self.node_id is not None
        raw_wd_lang = payload.get("lang") or payload.get("locale")
        if isinstance(raw_wd_lang, str) and raw_wd_lang.strip():
            self._device_lang = normalize_lang(raw_wd_lang)
            set_lang_fn = getattr(self._core, "set_node_lang", None)
            if callable(set_lang_fn):
                set_lang_fn(self.node_id, self._device_lang)
        handler = getattr(self._core, "handle_device_wardrobe_event", None)
        if callable(handler):
            await handler(self.node_id, payload, base_url=self._http_base_url)

    async def _flush_fallback_voice_session(self, bridge: _LiveVoiceSessionBridge) -> None:
        """在回退模式下将缓冲音频交由 MediaPipeline.transcribe + HubCore.submit_turn 处理。"""
        if bridge.closed or not bridge.pcm_buffer:
            return
        raw_audio = bytes(bridge.pcm_buffer)
        bridge.pcm_buffer.clear()
        gen = bridge.generation_id

        async def _run() -> None:
            transcript = ""
            media = getattr(self._core, "media", None)
            if media is not None and hasattr(media, "transcribe"):
                with contextlib.suppress(Exception):
                    fmt_hint = AudioFormat(
                        codec=bridge.codec,
                        sample_rate_hz=bridge.sample_rate,
                        channels=1,
                    )
                    stt_res = await media.transcribe(
                        raw_audio,
                        codec_hint=bridge.codec,
                        format_hint=fmt_hint,
                        language=self._device_lang,
                    )
                    transcript = str(getattr(stt_res, "text", "") or "").strip()
            if bridge.closed or gen != bridge.generation_id:
                return
            turn_id = f"vs-{uuid.uuid4().hex[:10]}"
            submitted_to_core = False
            if hasattr(self._core, "submit_turn") and transcript:
                try:
                    ack = await self._core.submit_turn(
                        TurnRequest(
                            turn_id=turn_id,
                            node_id=bridge.node_id,
                            bot_id=bridge.bot_id,
                            modality=TurnModality.VOICE,
                            text=transcript,
                        )
                    )
                    submitted_to_core = bool(getattr(ack, "accepted", True))
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "voice.session %s 回退提交智能体失败: %s",
                        bridge.session_id,
                        exc,
                    )
            if bridge.closed or gen != bridge.generation_id:
                return
            # 若已成功提交至智能体，由智能体回复经事件总线推送真实 tts_audio，绝不复读用户话语；
            # 仅在未接入核心提交时执行显式 pcm16le 合成兜底，严禁把 WAV 容器头伪装成裸帧发出。
            if (
                not submitted_to_core
                and media is not None
                and hasattr(media, "synthesize")
                and transcript
            ):
                with contextlib.suppress(Exception):
                    tts_res = await media.synthesize(
                        transcript,
                        output_format="pcm16le",
                        sample_rate_hz=bridge.sample_rate,
                    )
                    pcm_out = getattr(tts_res, "audio_bytes", b"")
                    if pcm_out and not bridge.closed and gen == bridge.generation_id:
                        await self._send_voice_binary_audio(
                            bridge,
                            bytes(pcm_out),
                            eos=True,
                            codec_override="pcm16le",
                        )

        bridge.fallback_task = asyncio.create_task(_run(), name=f"bbp-voice-fb-{bridge.session_id}")

    async def _send_voice_binary_audio(
        self,
        bridge: _LiveVoiceSessionBridge,
        audio_bytes: bytes,
        *,
        eos: bool = False,
        codec_override: Literal["opus", "lc3", "pcm16le"] | None = None,
        gen_guard: int | None = None,
    ) -> None:
        if bridge.closed:
            return
        if gen_guard is not None and gen_guard != bridge.generation_id:
            return
        use_codec = codec_override or bridge.codec
        if use_codec == "pcm16le":
            # 40ms 固定切片（16 kHz 下为 1280 B，适配单 Wi-Fi MTU 零 IP 分片）并强制 2 字节采样对齐
            pcm_40ms_bytes = max(320, int(bridge.sample_rate * 2 * 40 // 1000))
            max_chunk = min(MAX_BBP_AUDIO_PAYLOAD_BYTES, pcm_40ms_bytes)
            max_chunk = max(2, (max_chunk // 2) * 2)
            if len(audio_bytes) % 2 != 0:
                audio_bytes = audio_bytes[:-1]
            frame_header_ms: Literal[10, 20, 40, 60] = 40
        else:
            max_chunk = min(MAX_BBP_AUDIO_PAYLOAD_BYTES, 4096)
            frame_header_ms = bridge.frame_ms
        offset = 0
        total = len(audio_bytes)
        if total == 0 and eos:
            frame = encode_bbp_audio_frame(
                b"",
                codec=use_codec,
                sample_rate_hz=bridge.sample_rate,
                channels=1,
                frame_ms=frame_header_ms,
                seq=self._audio_out_seq,
                timestamp_ms=self._audio_out_ts_ms,
                end_of_stream=True,
            )
            self._audio_out_seq += 1
            await self._send_bytes(frame)
            return
        while offset < total and not bridge.closed:
            if gen_guard is not None and gen_guard != bridge.generation_id:
                return
            piece = audio_bytes[offset : offset + max_chunk]
            offset += len(piece)
            is_last = eos and offset >= total
            if use_codec == "pcm16le":
                piece_ms = max(1, int(round(len(piece) * 1000.0 / (bridge.sample_rate * 2))))
                piece_header_ms: Literal[10, 20, 40, 60] = (
                    40
                    if piece_ms >= 30
                    else (20 if piece_ms >= 15 else 10)
                )
            else:
                piece_ms = int(bridge.frame_ms)
                piece_header_ms = frame_header_ms
            frame = encode_bbp_audio_frame(
                piece,
                codec=use_codec,
                sample_rate_hz=bridge.sample_rate,
                channels=1,
                frame_ms=piece_header_ms,
                seq=self._audio_out_seq,
                timestamp_ms=self._audio_out_ts_ms,
                end_of_stream=is_last,
            )
            self._audio_out_seq += 1
            self._audio_out_ts_ms += piece_ms
            await self._send_bytes(frame)

    async def _handle_upstream_voice_barge_in(
        self,
        bridge: _LiveVoiceSessionBridge,
        *,
        reason: str = "upstream_vad_interrupt",
        upstream_gen: int | None = None,
    ) -> None:
        """响应云端 VAD 打断信号：双通道去重、递增代际停播旧音频并下发 voice.session(barge_in)。"""
        if bridge.closed:
            return
        now_mono = time.monotonic()
        if upstream_gen is not None and upstream_gen == bridge.last_upstream_barge_gen:
            return
        if upstream_gen is None and (now_mono - bridge.last_upstream_barge_ts) < 0.05:
            return
        if (
            upstream_gen is not None
            and bridge.last_upstream_barge_gen < 0
            and (now_mono - bridge.last_upstream_barge_ts) < 0.05
        ):
            bridge.last_upstream_barge_gen = upstream_gen
            return
        if upstream_gen is not None:
            bridge.last_upstream_barge_gen = upstream_gen
        bridge.last_upstream_barge_ts = now_mono
        bridge.generation_id += 1
        self._downlink_audio_gen += 1
        if getattr(self._core, "media", None) is not None:
            intr_pb = getattr(self._core.media, "interrupt_playback", None)
            if callable(intr_pb):
                with contextlib.suppress(Exception):
                    res = intr_pb(session_id=bridge.session_id)
                    if hasattr(res, "__await__"):
                        await res
        await self._send_json(
            build_bbp_envelope(
                "voice.session",
                {
                    "session_id": bridge.session_id,
                    "action": "barge_in",
                    "bot_id": bridge.bot_id,
                    "reason": str(reason or "upstream_vad_interrupt")[:128],
                    "generation_id": bridge.generation_id,
                },
                seq=self._next_seq(),
            )
        )

    async def _pump_voice_events(self, bridge: _LiveVoiceSessionBridge) -> None:
        """监听北向实时语音流 iter_events()，将云端 VAD 打断转发为下行 barge_in。"""
        handle = bridge.stream_handle
        if handle is None:
            return
        upstream = getattr(handle, "_upstream_handle", None)
        iter_ev_fn = getattr(handle, "iter_events", None) or getattr(
            upstream, "iter_events", None
        )
        if not callable(iter_ev_fn):
            return
        try:
            stream_obj = iter_ev_fn()
            if stream_obj is None or not hasattr(stream_obj, "__aiter__"):
                return
            async for ev in stream_obj:
                if bridge.closed:
                    break
                if not isinstance(ev, Mapping):
                    continue
                ev_type = str(ev.get("type") or "").strip().lower()
                if ev_type in {"barge_in", "speech_started", "upstream_barge_in"}:
                    raw_gen = ev.get("generation_id")
                    up_gen = (
                        int(raw_gen)
                        if isinstance(raw_gen, int) and not isinstance(raw_gen, bool)
                        else None
                    )
                    reason = str(ev.get("reason") or ev.get("source") or "upstream_vad_interrupt")
                    await self._handle_upstream_voice_barge_in(
                        bridge,
                        reason=reason,
                        upstream_gen=up_gen,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("voice.session %s 上游控制事件监听异常: %s", bridge.session_id, exc)

    def _prepare_downlink_audio_chunk(
        self,
        bridge: _LiveVoiceSessionBridge,
        raw_chunk: bytes,
    ) -> bytes:
        """单点完成上游采样率到设备采样率的抗混叠降采样（如 24 kHz -> 16 kHz）。"""
        if (
            bridge.upstream_codec == "pcm16le"
            and bridge.codec == "pcm16le"
            and bridge.upstream_sample_rate != bridge.sample_rate
            and len(raw_chunk) >= 2
        ):
            return resample_pcm16le(
                raw_chunk,
                bridge.upstream_sample_rate,
                bridge.sample_rate,
                1,
            )
        return raw_chunk

    async def _pump_voice_downlink(self, bridge: _LiveVoiceSessionBridge) -> None:
        """后台消费原生 VoiceStreamHandle（兼容 iter_audio/recv_audio，单点重采样）。"""
        handle = bridge.stream_handle
        if handle is None:
            return
        upstream = getattr(handle, "_upstream_handle", None)
        iter_fn = getattr(handle, "iter_audio", None) or getattr(upstream, "iter_audio", None)
        recv_fn = getattr(handle, "recv_audio", None) or getattr(upstream, "recv_audio", None)
        if not callable(iter_fn) and not callable(recv_fn):
            return
        sent_any = False
        try:
            stream_obj = iter_fn() if callable(iter_fn) else None
            if stream_obj is not None and hasattr(stream_obj, "__aiter__"):
                async for item in stream_obj:
                    if bridge.closed:
                        break
                    gen_snapshot = bridge.generation_id
                    if isinstance(item, (bytes, bytearray)) and item:
                        converted = self._prepare_downlink_audio_chunk(bridge, bytes(item))
                        if converted and gen_snapshot == bridge.generation_id:
                            await self._send_voice_binary_audio(
                                bridge,
                                converted,
                                eos=False,
                                gen_guard=gen_snapshot,
                            )
                            sent_any = True
            elif callable(recv_fn):
                while not bridge.closed:
                    gen_snapshot = bridge.generation_id
                    item = recv_fn()
                    if hasattr(item, "__await__"):
                        item = await item
                    if item is None:
                        break
                    if bridge.closed:
                        break
                    if isinstance(item, (bytes, bytearray)) and item:
                        converted = self._prepare_downlink_audio_chunk(bridge, bytes(item))
                        if converted and gen_snapshot == bridge.generation_id:
                            await self._send_voice_binary_audio(
                                bridge,
                                converted,
                                eos=False,
                                gen_guard=gen_snapshot,
                            )
                            sent_any = True
            if sent_any and not bridge.closed:
                await self._send_voice_binary_audio(bridge, b"", eos=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("voice.session %s 下行音频转发异常: %s", bridge.session_id, exc)

    async def _handle_voice_session(
        self, payload: Mapping[str, Any], *, ref_id: str | None
    ) -> None:
        """处理纯自主 voice.session 全双工实时语音快通道开启、打断与关闭（真实流桥接）。"""
        assert self.node_id is not None
        session_id = str(payload["session_id"])
        action = str(payload["action"])

        if action == "open":
            explicit_bot = payload.get("bot_id")
            try:
                bot_id = self._core.router.resolve_bot_for_turn(
                    self.node_id,
                    explicit_bot_id=str(explicit_bot) if explicit_bot else None,
                )
            except CoreError as exc:
                await self._send_json(
                    build_bbp_envelope(
                        "voice.session",
                        {
                            "session_id": session_id,
                            "action": "error",
                            "reason": exc.message,
                        },
                        seq=self._next_seq(),
                    )
                )
                return

            rec = self._core.router.loaded_plugins.get(bot_id)
            if rec is None or not rec.manifest.capabilities.realtime_voice:
                await self._send_json(
                    build_bbp_envelope(
                        "voice.session",
                        {
                            "session_id": session_id,
                            "action": "error",
                            "bot_id": bot_id,
                            "reason": f"UNSUPPORTED_CAPABILITY: 智能体 {bot_id} 未声明实时语音能力",
                        },
                        seq=self._next_seq(),
                    )
                )
                return

            raw_codec = str(payload.get("codec") or self._preferred_codec).lower()
            codec: Literal["opus", "lc3", "pcm16le"] = (
                raw_codec if raw_codec in ("opus", "lc3", "pcm16le") else "pcm16le"  # type: ignore[assignment]
            )
            has_explicit_rate = payload.get("sample_rate") is not None
            device_rate = _nearest_supported_rate(
                int(payload.get("sample_rate") or self._preferred_rate_hz or 16000)
            )
            raw_fms = int(payload.get("frame_ms") or self._preferred_frame_ms or 20)
            frame_ms: Literal[10, 20, 40, 60] = (
                raw_fms if raw_fms in (10, 20, 40, 60) else 20  # type: ignore[assignment]
            )

            # 若同 session_id 已存在旧桥接，先释放防止协程泄漏
            old_bridge = self._active_voice_sessions.pop(session_id, None)
            if old_bridge is not None:
                await old_bridge.close()

            # 优先按适配器声明的 24 kHz（或未指定设备率时默认 24 kHz PCM16LE）协商上游，
            # 网关单点完成 device_rate <-> upstream_rate 抗混叠重采样，并兼容沿用设备率的旧桩。
            stream_handle: Any | None = None
            using_fallback = False
            raw_adapter = getattr(getattr(rec, "proxy", None), "adapter", None)
            adapter_pref_rate = getattr(raw_adapter, "preferred_voice_sample_rate", None)
            if adapter_pref_rate in (16000, 24000, 48000):
                requested_upstream_rate: Literal[16000, 24000, 48000] = int(adapter_pref_rate)  # type: ignore[assignment]
            elif not has_explicit_rate:
                requested_upstream_rate = 24000
            else:
                requested_upstream_rate = (
                    device_rate if device_rate in (16000, 24000, 48000) else 24000  # type: ignore[assignment]
                )

            upstream_codec_val: Literal["opus", "lc3", "pcm16le"] = (
                "pcm16le" if adapter_pref_rate is not None else codec
            )
            voice_codec = (
                VoiceCodec.OPUS if upstream_codec_val == "opus" else VoiceCodec.PCM16LE
            )
            frame_samples = max(160, min(2880, int(requested_upstream_rate * frame_ms // 1000)))
            negotiated_upstream_rate: Literal[16000, 24000, 48000] = requested_upstream_rate
            negotiated_upstream_codec: Literal["opus", "lc3", "pcm16le"] = upstream_codec_val

            if hasattr(self._core.router, "open_voice_stream"):
                try:
                    vs_req = VoiceSession(
                        session_id=session_id,
                        node_id=self.node_id,
                        sample_rate=requested_upstream_rate,
                        channels=1,
                        frame_samples=frame_samples,
                        codec=voice_codec,
                    )
                    stream_handle = await self._core.router.open_voice_stream(bot_id, vs_req)
                    if not callable(getattr(stream_handle, "send_audio", None)):
                        using_fallback = True
                    else:
                        actual_rate = getattr(stream_handle, "sample_rate", None)
                        if actual_rate in (16000, 24000, 48000):
                            negotiated_upstream_rate = int(actual_rate)  # type: ignore[assignment]
                        actual_codec = str(
                            getattr(stream_handle, "codec", upstream_codec_val)
                        ).lower()
                        if actual_codec in ("opus", "lc3", "pcm16le"):
                            negotiated_upstream_codec = actual_codec  # type: ignore[assignment]
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "适配器 %s 原生语音流不可用，平滑回退至 MediaPipeline 桥接: %s",
                        bot_id,
                        exc,
                    )
                    stream_handle = None
                    using_fallback = True
            else:
                using_fallback = True

            bridge = _LiveVoiceSessionBridge(
                session_id=session_id,
                node_id=self.node_id,
                bot_id=bot_id,
                codec=codec,
                sample_rate=device_rate,
                frame_ms=frame_ms,
                upstream_sample_rate=negotiated_upstream_rate,
                upstream_codec=negotiated_upstream_codec,
                stream_handle=stream_handle,
                using_fallback=using_fallback,
            )
            if stream_handle is not None and not using_fallback:
                # 绑定云端 VAD 打断回调与异步事件流（双通道均经 generation_id 去重）
                def _on_barge_cb(
                    reason: str = "upstream_vad_interrupt",
                    gen: int | None = None,
                ) -> None:
                    if bridge.closed:
                        return
                    try:
                        task = asyncio.get_running_loop().create_task(
                            self._handle_upstream_voice_barge_in(
                                bridge, reason=reason, upstream_gen=gen
                            )
                        )
                        bridge.barge_tasks.add(task)
                        task.add_done_callback(bridge.barge_tasks.discard)
                    except RuntimeError:
                        pass

                setter = getattr(stream_handle, "set_on_upstream_barge_in", None)
                if callable(setter):
                    setter(_on_barge_cb)
                elif hasattr(stream_handle, "on_upstream_barge_in"):
                    with contextlib.suppress(Exception):
                        stream_handle.on_upstream_barge_in = _on_barge_cb

                bridge.downlink_task = asyncio.create_task(
                    self._pump_voice_downlink(bridge),
                    name=f"bbp-voice-dl-{session_id}",
                )
                bridge.events_task = asyncio.create_task(
                    self._pump_voice_events(bridge),
                    name=f"bbp-voice-ev-{session_id}",
                )
            self._active_voice_sessions[session_id] = bridge

            await self._send_json(
                build_bbp_envelope(
                    "voice.session",
                    {
                        "session_id": session_id,
                        "action": "opened",
                        "bot_id": bot_id,
                        "codec": codec,
                        "sample_rate": device_rate,
                        "frame_ms": frame_ms,
                    },
                    seq=self._next_seq(),
                )
            )
            return

        if action == "barge_in":
            if self._current_turn_id:
                try:
                    await self._core.cancel_turn(
                        self.node_id,
                        self._current_turn_id,
                        reason="voice_barge_in",
                    )
                except Exception:  # noqa: BLE001
                    pass
            bridge = self._active_voice_sessions.get(session_id)
            if bridge is not None:
                await bridge.interrupt(self._core)
            out_payload: dict[str, Any] = {
                "session_id": session_id,
                "action": "opened",
                "reason": "barge_in_acknowledged",
            }
            if bridge is not None:
                out_payload["bot_id"] = bridge.bot_id
            await self._send_json(
                build_bbp_envelope("voice.session", out_payload, seq=self._next_seq())
            )
            return

        if action == "close":
            bridge = self._active_voice_sessions.pop(session_id, None)
            out_payload = {"session_id": session_id, "action": "closed"}
            if bridge is not None:
                out_payload["bot_id"] = bridge.bot_id
                await bridge.close()
            await self._send_json(
                build_bbp_envelope("voice.session", out_payload, seq=self._next_seq())
            )
            return

        await self._send_error(
            "UNSUPPORTED_VOICE_ACTION",
            f"服务端不接受 voice.session 动作: {action}",
            ref_id=ref_id,
        )

    def _reset_tunnel_watchdog(self, tctx: _ActiveTunnelContext) -> None:
        if tctx.watchdog_task is not None and not tctx.watchdog_task.done():
            tctx.watchdog_task.cancel()

        async def _watchdog() -> None:
            try:
                await asyncio.sleep(self._tunnel_half_open_timeout_s)
            except asyncio.CancelledError:
                return
            current = self._active_tunnel_sessions.get(tctx.tunnel_id)
            if current is not tctx:
                return
            self._active_tunnel_sessions.pop(tctx.tunnel_id, None)
            registry = getattr(self._core, "registry", None)
            if registry is not None and hasattr(registry, "close_tunnel_session"):
                with contextlib.suppress(Exception):
                    registry.close_tunnel_session(tctx.session_id, reason="half_open_timeout")
            with contextlib.suppress(Exception):
                await self._send_json(
                    build_bbp_envelope(
                        "tunnel.frame",
                        {
                            "tunnel_id": tctx.tunnel_id,
                            "kind": "error",
                            "reason": "隧道半开超时自动关闭",
                        },
                        seq=self._next_seq(),
                    )
                )

        tctx.watchdog_task = asyncio.create_task(
            _watchdog(),
            name=f"bbp-tunnel-wdt-{tctx.tunnel_id}",
        )

    async def _close_tunnel_context(
        self,
        tunnel_id: str,
        *,
        reason: str,
    ) -> _ActiveTunnelContext | None:
        tctx = self._active_tunnel_sessions.pop(tunnel_id, None)
        if tctx is None:
            return None
        if tctx.watchdog_task is not None and not tctx.watchdog_task.done():
            tctx.watchdog_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await tctx.watchdog_task
        registry = getattr(self._core, "registry", None)
        if registry is not None and hasattr(registry, "close_tunnel_session"):
            with contextlib.suppress(Exception):
                registry.close_tunnel_session(tctx.session_id, reason=reason)
        return tctx

    async def _append_tunnel_audit(
        self,
        *,
        command: str,
        params: dict[str, Any],
        final: str,
        reason: str,
    ) -> None:
        ledger = getattr(self._core, "ledger", None)
        if ledger is None:
            return
        append_fn = getattr(ledger, "aappend", None) or getattr(ledger, "append", None)
        if not callable(append_fn):
            return
        with contextlib.suppress(Exception):
            res = append_fn(
                command=command,
                params=params,
                layer1="allow" if final == "allow" else "block",
                layer2="allow" if final == "allow" else "block",
                final=final,
                reason=reason,
            )
            if hasattr(res, "__await__"):
                await res

    async def _handle_tunnel_frame(
        self, payload: Mapping[str, Any], *, ref_id: str | None
    ) -> None:
        """处理纯自主 tunnel.frame 局域网三层隧道开启、保活、双向门控、安全虚拟回包与超时清理。"""
        assert self.node_id is not None
        tunnel_id = str(payload["tunnel_id"])
        kind = str(payload["kind"])
        registry = getattr(self._core, "registry", None)
        if registry is None:
            await self._send_error("TUNNEL_UNAVAILABLE", "设备注册表未就绪", ref_id=ref_id)
            return

        if kind == "open":
            if tunnel_id in self._active_tunnel_sessions:
                await self._close_tunnel_context(tunnel_id, reason="reopened")
            try:
                session_rec = registry.record_tunnel_session(self.node_id)
            except RegistryError as exc:
                await self._send_json(
                    build_bbp_envelope(
                        "tunnel.frame",
                        {"tunnel_id": tunnel_id, "kind": "error", "reason": exc.message},
                        seq=self._next_seq(),
                    )
                )
                return
            tctx = _ActiveTunnelContext(tunnel_id=tunnel_id, session_id=session_rec.session_id)
            self._active_tunnel_sessions[tunnel_id] = tctx
            self._reset_tunnel_watchdog(tctx)
            await self._send_json(
                build_bbp_envelope(
                    "tunnel.frame",
                    {
                        "tunnel_id": tunnel_id,
                        "kind": "opened",
                        "device_ip": session_rec.device_lan_ipv4,
                        "mtu": int(payload.get("mtu") or 1400),
                    },
                    seq=self._next_seq(),
                )
            )
            return

        tctx = self._active_tunnel_sessions.get(tunnel_id)
        if tctx is None:
            await self._send_json(
                build_bbp_envelope(
                    "tunnel.frame",
                    {"tunnel_id": tunnel_id, "kind": "error", "reason": "隧道会话尚未开启"},
                    seq=self._next_seq(),
                )
            )
            return
        session_id = tctx.session_id

        if kind == "keepalive":
            self._reset_tunnel_watchdog(tctx)
            registry.touch_tunnel_session(session_id, rx_packets=0, rx_bytes=0)
            await self._send_json(
                build_bbp_envelope(
                    "tunnel.frame",
                    {"tunnel_id": tunnel_id, "kind": "keepalive"},
                    seq=self._next_seq(),
                )
            )
            return

        if kind == "batch":
            self._reset_tunnel_watchdog(tctx)
            raw_b64 = payload.get("batch_b64")
            if not isinstance(raw_b64, str) or not raw_b64:
                await self._send_error(
                    "TUNNEL_FRAME_ERROR", "batch 帧缺少 batch_b64", ref_id=ref_id
                )
                return
            try:
                raw_batch = base64.b64decode(raw_b64, validate=True)
                decoded = decode_tunnel_batch(raw_batch)
            except (binascii.Error, ValueError, TunnelFrameError) as exc:
                await self._send_json(
                    build_bbp_envelope(
                        "tunnel.frame",
                        {"tunnel_id": tunnel_id, "kind": "error", "reason": str(exc)},
                        seq=self._next_seq(),
                    )
                )
                return
            if decoded.is_keepalive:
                registry.touch_tunnel_session(session_id, rx_packets=0, rx_bytes=0)
                await self._send_json(
                    build_bbp_envelope(
                        "tunnel.frame",
                        {"tunnel_id": tunnel_id, "kind": "keepalive"},
                        seq=self._next_seq(),
                    )
                )
                return

            # 安全故障闭锁：缺少合法局域网子网元数据一律拒绝放行，严禁故障开放
            dev = registry.get_device(self.node_id)
            if dev is None or not dev.lan_ipv4 or dev.lan_prefix is None:
                rejected_n = len(decoded.packets)
                registry.touch_tunnel_session(session_id, rejected_packets=rejected_n)
                await self._append_tunnel_audit(
                    command="bbp_lite.tunnel.packet_rejected",
                    params={
                        "node_id": self.node_id,
                        "tunnel_id": tunnel_id,
                        "session_id": session_id,
                        "rejected_packets": rejected_n,
                    },
                    final="block",
                    reason="设备缺少合法局域网子网元数据，执行故障闭锁拒绝转发",
                )
                await self._close_tunnel_context(tunnel_id, reason="missing_lan_metadata")
                await self._send_json(
                    build_bbp_envelope(
                        "tunnel.frame",
                        {
                            "tunnel_id": tunnel_id,
                            "kind": "error",
                            "reason": "设备缺少局域网子网元数据，拒绝转发隧道数据包",
                        },
                        seq=self._next_seq(),
                    )
                )
                return

            accepted_pkts = 0
            accepted_bytes = 0
            rejected_pkts = 0
            last_reject_reason = ""
            downlink_replies: list[bytes] = []

            for pkt in decoded.packets:
                chk = validate_tunnel_ipv4_packet(
                    lan_ipv4=dev.lan_ipv4,
                    lan_prefix=dev.lan_prefix,
                    packet=pkt,
                    direction="uplink",
                )
                if not chk.allowed:
                    rejected_pkts += 1
                    last_reject_reason = chk.reason
                    await self._append_tunnel_audit(
                        command="bbp_lite.tunnel.packet_rejected",
                        params={
                            "node_id": self.node_id,
                            "tunnel_id": tunnel_id,
                            "session_id": session_id,
                            "src_ip": chk.src_ip,
                            "dst_ip": chk.dst_ip,
                        },
                        final="block",
                        reason=chk.reason,
                    )
                    continue

                accepted_pkts += 1
                accepted_bytes += len(pkt)

                if self._tunnel_uplink_hook is not None:
                    hook_replies = await self._tunnel_uplink_hook(self.node_id, pkt)
                    if hook_replies:
                        for reply_pkt in hook_replies:
                            down_chk = validate_tunnel_ipv4_packet(
                                lan_ipv4=dev.lan_ipv4,
                                lan_prefix=dev.lan_prefix,
                                packet=bytes(reply_pkt),
                                direction="downlink",
                            )
                            if down_chk.allowed:
                                downlink_replies.append(bytes(reply_pkt))
                else:
                    reply_pkt = build_virtual_downlink_reply(pkt)
                    if reply_pkt is not None:
                        down_chk = validate_tunnel_ipv4_packet(
                            lan_ipv4=dev.lan_ipv4,
                            lan_prefix=dev.lan_prefix,
                            packet=reply_pkt,
                            direction="downlink",
                        )
                        if down_chk.allowed:
                            downlink_replies.append(reply_pkt)

            tx_count = len(downlink_replies)
            tx_bytes = sum(len(item) for item in downlink_replies)
            registry.touch_tunnel_session(
                session_id,
                rx_packets=accepted_pkts,
                tx_packets=tx_count,
                rx_bytes=accepted_bytes,
                tx_bytes=tx_bytes,
                rejected_packets=rejected_pkts,
            )

            if downlink_replies:
                encoded_down = encode_tunnel_batch(downlink_replies)
                await self._send_json(
                    build_bbp_envelope(
                        "tunnel.frame",
                        {
                            "tunnel_id": tunnel_id,
                            "kind": "batch",
                            "batch_b64": base64.b64encode(encoded_down).decode("ascii"),
                            "packet_count": tx_count,
                        },
                        seq=self._next_seq(),
                    )
                )

            if rejected_pkts > 0:
                await self._send_json(
                    build_bbp_envelope(
                        "tunnel.frame",
                        {
                            "tunnel_id": tunnel_id,
                            "kind": "error",
                            "reason": (
                                f"拦截 {rejected_pkts} 个违规源/目的地址 IPv4 隧道数据包"
                                + (f"：{last_reject_reason}" if last_reject_reason else "")
                            ),
                        },
                        seq=self._next_seq(),
                    )
                )
            return

        if kind == "close":
            await self._close_tunnel_context(
                tunnel_id,
                reason=str(payload.get("reason") or "client_closed"),
            )
            await self._send_json(
                build_bbp_envelope(
                    "tunnel.frame",
                    {"tunnel_id": tunnel_id, "kind": "close"},
                    seq=self._next_seq(),
                )
            )
            return

        await self._send_error(
            "TUNNEL_FRAME_ERROR",
            f"不支持的 tunnel.frame 类型: {kind}",
            ref_id=ref_id,
        )

    async def _handle_device_error(
        self, payload: Mapping[str, Any], *, ref_id: str | None
    ) -> None:
        """处理终端结构化故障与崩溃上报并安全记录至审计账本。"""
        assert self.node_id is not None
        category = str(payload["category"])
        code = str(payload["code"])
        message = sanitize_core_text(str(payload["message"]), max_chars=512, fallback=code)
        ledger = getattr(self._core, "ledger", None)
        if ledger is not None:
            append_fn = getattr(ledger, "aappend", None) or getattr(ledger, "append", None)
            if callable(append_fn):
                res = append_fn(
                    command="bbp_lite.device_error",
                    params={
                        "node_id": self.node_id,
                        "category": category,
                        "code": code,
                        "reboot_count": payload.get("reboot_count", 0),
                    },
                    layer1="allow",
                    layer2="allow",
                    final="allow",
                    reason=f"设备故障上报 [{category}/{code}]: {message}",
                )
                if hasattr(res, "__await__"):
                    await res
        del ref_id


__all__ = ["BbpLiteTranslator"]
