"""Meta MUSE 二期实时全双工语音通话引擎（第二条独立 app_id=hatch-web Noise 连接）。"""

from __future__ import annotations

import array
import asyncio
import base64
import binascii
import contextlib
import datetime
import inspect
import json
import math
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from urllib.parse import quote

import websockets
from pydantic import PrivateAttr
from websockets.exceptions import InvalidStatus, WebSocketException

from ._sdk_compat import AdapterErrorCode, VoiceStreamHandle
from .config import MuseGadgetConfig
from .errors import MuseProtocolError, make_muse_error, map_muse_http_error
from .noise_xx import NoiseCipherPair, NoiseHandshakeInitiator
from .wire_codec import (
    DAEMON_SERVICE,
    ApplicationRequest,
    ApplicationResponse,
    BodyChunk,
    Header,
    NoiseReassembler,
    Reset,
    ServiceFrame,
    decode_response_envelope,
    encode_request_envelope,
    split_to_noise_frames,
)

VOICE_NATIVE_SAMPLE_RATE = 24000
VOICE_FRAME_MS = 40
VOICE_FRAME_SAMPLES = 960  # 24 kHz * 40 ms
VOICE_FRAME_BYTES = VOICE_FRAME_SAMPLES * 2  # 单声道 16 位小端 PCM = 1920 字节
SILENCE_FRAME_24K = bytes(VOICE_FRAME_BYTES)

VOICE_HANDSHAKE_TIMEOUT_S = 35.0
VOICE_END_CALL_TIMEOUT_S = 10.0
VOICE_DEFAULT_IDLE_TIMEOUT_S = 45.0
VOICE_DEFAULT_MAX_DURATION_S = 300.0
VOICE_TAIL_GATE_MS = 300
VOICE_STOP_DRAIN_CAP_S = 5.2
VOICE_RMS_AUDIBLE_THRESHOLD = 60.0
VOICE_MAX_AUDIO_B64_CHARS = 260_000
VOICE_MAX_NDJSON_BUFFER_BYTES = 1024 * 1024
VOICE_DOWNLINK_QUEUE_MAXSIZE = 64
VOICE_EVENT_QUEUE_MAXSIZE = 64


def _now_ms() -> int:
    return int(time.time() * 1000)


def _utc_iso_ms() -> str:
    now = datetime.datetime.now(datetime.UTC)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def _pcm16le_rms(pcm_bytes: bytes) -> float:
    """计算单声道 16 位小端 PCM 字节块的均方根能量。"""
    n_samples = len(pcm_bytes) // 2
    if n_samples <= 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm_bytes[: n_samples * 2])
    if samples.itemsize != 2:  # pragma: no cover - 标准平台保护
        return 0.0
    # 若在大端机器上运行需字节序翻转，当前常见平台均为小端
    if int.from_bytes(b"\x01\x00", "little") != 1:  # pragma: no cover
        samples.byteswap()
    sq_sum = 0.0
    for s in samples:
        sq_sum += float(s * s)
    return math.sqrt(sq_sum / n_samples)


def resample_pcm16le_mono(pcm_bytes: bytes, src_rate: int, dst_rate: int) -> bytes:
    """单声道 PCM16LE 兜底重采样：降采样采用 Hann 加窗 Sinc 抗混叠滤波，升采样采用线性插值。"""
    even_len = (len(pcm_bytes) // 2) * 2
    if src_rate == dst_rate or even_len < 2:
        return pcm_bytes[:even_len]
    n_src = even_len // 2
    if n_src <= 0:
        return b""
    src = array.array("h")
    src.frombytes(pcm_bytes[:even_len])
    if int.from_bytes(b"\x01\x00", "little") != 1:  # pragma: no cover
        src.byteswap()
    n_dst = max(1, int(round(n_src * dst_rate / src_rate)))
    dst = array.array("h", [0]) * n_dst
    ratio = src_rate / float(dst_rate)
    last_idx = n_src - 1

    if dst_rate < src_rate:
        # 降采样抗混叠：Hann 加窗 Sinc 低通滤波，截止频率设为 Nyquist 比例 (dst_rate / src_rate)
        cutoff = dst_rate / float(src_rate)
        half_width = max(4, int(math.ceil(4.0 / cutoff)))
        for i in range(n_dst):
            center = i * ratio
            left = max(0, int(math.floor(center)) - half_width)
            right = min(last_idx, int(math.ceil(center)) + half_width)
            acc = 0.0
            w_sum = 0.0
            for j in range(left, right + 1):
                dx = j - center
                if abs(dx) > half_width:
                    continue
                if abs(dx) < 1e-9:
                    sinc_val = 1.0
                else:
                    x = math.pi * cutoff * dx
                    sinc_val = math.sin(x) / x
                window = 0.5 * (1.0 + math.cos(math.pi * dx / float(half_width)))
                w = sinc_val * window
                acc += src[j] * w
                w_sum += w
            val = (acc / w_sum) if w_sum > 1e-9 else float(src[min(last_idx, int(round(center)))])
            dst[i] = max(-32768, min(32767, int(round(val))))
    else:
        for i in range(n_dst):
            pos = i * ratio
            idx = int(pos)
            if idx >= last_idx:
                dst[i] = src[last_idx]
            else:
                frac = pos - idx
                val = src[idx] + (src[idx + 1] - src[idx]) * frac
                dst[i] = max(-32768, min(32767, int(round(val))))
    if int.from_bytes(b"\x01\x00", "little") != 1:  # pragma: no cover
        dst.byteswap()
    return dst.tobytes()


def _enqueue_drop_oldest(queue: asyncio.Queue[Any], item: Any) -> None:
    """向有界队列推入元素；队列满时丢弃最旧未消费项，防止实时延迟堆积。"""
    while True:
        try:
            queue.put_nowait(item)
            return
        except asyncio.QueueFull:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                return


def _drain_queue(queue: asyncio.Queue[Any]) -> None:
    """立即清空异步队列中的全部积压元素。"""
    while True:
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            return


class MuseRealtimeVoiceSession:
    """单通 Meta MUSE `/voice/realtime` 实时语音会话（独立 Noise 连接，绝不注册控制流）。"""

    def __init__(
        self,
        *,
        config: MuseGadgetConfig,
        node_id: str,
        vm_id: str,
        vm_auth_token: str,
        session_id: str,
        input_sample_rate: int = VOICE_NATIVE_SAMPLE_RATE,
        ws_connector: Callable[..., Any] | None = None,
        on_transcript: Callable[[str], Awaitable[None] | None] | None = None,
        on_error: Callable[[str, str], Awaitable[None] | None] | None = None,
        on_closed: Callable[[str], Awaitable[None] | None] | None = None,
        refresh_vm_token: Callable[[], Awaitable[tuple[str, str]]] | None = None,
        handshake_timeout_s: float = VOICE_HANDSHAKE_TIMEOUT_S,
        idle_timeout_s: float = VOICE_DEFAULT_IDLE_TIMEOUT_S,
        max_call_duration_s: float = VOICE_DEFAULT_MAX_DURATION_S,
        end_call_timeout_s: float = VOICE_END_CALL_TIMEOUT_S,
    ) -> None:
        self._config = config
        self._node_id = node_id
        self._vm_id = vm_id
        self._vm_auth_token = vm_auth_token
        self.session_id = session_id
        self.input_sample_rate = input_sample_rate
        self._ws_connector = ws_connector or websockets.connect
        self._on_transcript = on_transcript
        self._on_error = on_error
        self._on_closed = on_closed
        self._refresh_vm_token = refresh_vm_token
        self._handshake_timeout_s = max(1.0, float(handshake_timeout_s))
        self._idle_timeout_s = max(0.05, float(idle_timeout_s))
        self._max_call_duration_s = max(0.05, float(max_call_duration_s))
        self._end_call_timeout_s = max(0.5, float(end_call_timeout_s))

        self.call_id: str = str(uuid.uuid4())
        self.stream_id_str: str = f"muse-voice-{self.call_id[:12]}"
        self.call_started_at: str = _utc_iso_ms()
        self.admitted: bool = False
        self.closed: bool = False
        self.end_call_sent: bool = False

        self._ws: Any = None
        self._cipher: NoiseCipherPair | None = None
        self._reassembler = NoiseReassembler()
        self._ws_send_lock = asyncio.Lock()
        self._close_lock = asyncio.Lock()

        self._next_stream_id: int = 1
        self._voice_stream_id: int = 0
        self._end_call_stream_id: int = 0
        self._end_call_fut: asyncio.Future[int] | None = None
        self._admitted_event = asyncio.Event()
        self._admitted_error: BaseException | None = None

        self._ndjson_buf = bytearray()
        self._raw_in_residual = bytearray()
        self._uplink_pcm_buf = bytearray()

        self._generation_id: int = 1
        self._held: bool = False
        self._audible_until_ms: int = 0
        self._started_monotonic: float = time.monotonic()
        self._last_activity_monotonic: float = self._started_monotonic

        self._audio_queue: asyncio.Queue[bytes | None] = asyncio.Queue(
            maxsize=VOICE_DOWNLINK_QUEUE_MAXSIZE
        )
        self._event_queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(
            maxsize=VOICE_EVENT_QUEUE_MAXSIZE
        )
        self._on_upstream_barge_in: Callable[..., Any] | None = None

        self._recv_task: asyncio.Task[None] | None = None
        self._watchdog_task: asyncio.Task[None] | None = None
        self._stop_drain_task: asyncio.Task[None] | None = None
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._close_notified: bool = False
        self._sentinels_pushed: bool = False

    @property
    def generation_id(self) -> int:
        return self._generation_id

    @property
    def is_connected(self) -> bool:
        return bool(self.admitted and not self.closed and self._ws is not None)

    @property
    def held(self) -> bool:
        return self._held

    @property
    def on_upstream_barge_in(self) -> Callable[..., Any] | None:
        return self._on_upstream_barge_in

    @on_upstream_barge_in.setter
    def on_upstream_barge_in(self, callback: Callable[..., Any] | None) -> None:
        self._on_upstream_barge_in = callback

    def set_on_upstream_barge_in(self, callback: Callable[..., Any] | None) -> None:
        """绑定云端 VAD 打断回调。"""
        self._on_upstream_barge_in = callback

    def _secrets(self) -> tuple[str, ...]:
        return (*self._config.secret_values(), self._vm_auth_token)

    def _alloc_stream_id(self) -> int:
        sid = self._next_stream_id
        self._next_stream_id += 1
        return sid

    def _track_bg(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    async def _dial_noise_connection(self, *, timeout_s: float) -> tuple[Any, NoiseCipherPair]:
        """建立携带 app_id=hatch-web 的独立 Noise XX 连接并完成三步握手。"""
        ws_url = self._config.build_noise_ws_url(self._vm_id, app_id="hatch-web")
        connect_kwargs: dict[str, Any] = {
            "additional_headers": {"Authorization": f"Bearer {self._vm_auth_token}"},
            "open_timeout": timeout_s,
            "ping_interval": 20.0,
            "ping_timeout": 20.0,
            "max_size": None,
        }
        if not self._config.should_trust_env():
            connect_kwargs["proxy"] = None

        try:
            ws = await self._ws_connector(ws_url, **connect_kwargs)
        except InvalidStatus as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if isinstance(status, int):
                raise map_muse_http_error(
                    status,
                    f"MUSE 实时语音 Noise 网关升级被拒绝 (HTTP {status})",
                    secrets=self._secrets(),
                ) from exc
            raise make_muse_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                f"MUSE 实时语音网关握手失败: {exc}",
                secrets=self._secrets(),
                retryable=True,
                cause=exc,
            ) from exc
        except TimeoutError as exc:
            raise make_muse_error(
                AdapterErrorCode.UPSTREAM_TIMEOUT,
                "连接 MUSE 实时语音 Noise 网关超时",
                secrets=self._secrets(),
                retryable=True,
                cause=exc,
            ) from exc
        except (WebSocketException, OSError) as exc:
            raise make_muse_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                f"连接 MUSE 实时语音 Noise 网关失败: {exc}",
                secrets=self._secrets(),
                retryable=True,
                cause=exc,
            ) from exc

        handshake = NoiseHandshakeInitiator()
        try:
            m1 = handshake.write_message_1()
            await ws.send(m1)
            raw_m2 = await asyncio.wait_for(ws.recv(), timeout=timeout_s)
            if not isinstance(raw_m2, (bytes, bytearray)):
                raise MuseProtocolError("实时语音 Noise 握手收到非二进制帧")
            m3, cipher_pair = handshake.read_message_2_and_write_message_3(bytes(raw_m2))
            await ws.send(m3)
            return ws, cipher_pair
        except MuseProtocolError as exc:
            handshake.destroy()
            with contextlib.suppress(Exception):
                await ws.close()
            raise make_muse_error(
                AdapterErrorCode.PROTOCOL_ERROR,
                f"实时语音 Noise XX 握手协议错误: {exc}",
                secrets=self._secrets(),
                retryable=False,
                cause=exc,
            ) from exc
        except TimeoutError as exc:
            handshake.destroy()
            with contextlib.suppress(Exception):
                await ws.close()
            raise make_muse_error(
                AdapterErrorCode.UPSTREAM_TIMEOUT,
                "实时语音 Noise XX 握手超时",
                secrets=self._secrets(),
                retryable=True,
                cause=exc,
            ) from exc
        except Exception as exc:  # noqa: BLE001
            handshake.destroy()
            with contextlib.suppress(Exception):
                await ws.close()
            raise make_muse_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                f"实时语音 Noise XX 握手异常中断: {exc}",
                secrets=self._secrets(),
                retryable=True,
                cause=exc,
            ) from exc

    async def connect(self) -> None:
        """建连第二条 Noise 连接、开启 `/voice/realtime` 并完成首包受理确认。"""
        ws, cipher = await self._dial_noise_connection(timeout_s=self._handshake_timeout_s)
        self._ws = ws
        self._cipher = cipher
        self.call_started_at = _utc_iso_ms()
        self._started_monotonic = time.monotonic()
        self._last_activity_monotonic = self._started_monotonic

        self._recv_task = asyncio.create_task(
            self._recv_loop(),
            name=f"muse-voice-recv-{self.call_id[:8]}",
        )

        try:
            await self._open_realtime_stream()
            await asyncio.wait_for(
                self._admitted_event.wait(),
                timeout=self._handshake_timeout_s,
            )
            if self._admitted_error is not None:
                raise self._admitted_error
            if not self.admitted:
                raise make_muse_error(
                    AdapterErrorCode.BRIDGE_DISCONNECTED,
                    "MUSE 实时语音流未被云端受理",
                    retryable=True,
                )
        except Exception as exc:
            await self.close(reason="connect_failed")
            if hasattr(exc, "code"):
                raise
            if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
                raise make_muse_error(
                    AdapterErrorCode.UPSTREAM_TIMEOUT,
                    "等待 MUSE /voice/realtime 受理确认超时",
                    secrets=self._secrets(),
                    retryable=True,
                    cause=exc,
                ) from exc
            raise make_muse_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                f"MUSE 实时语音初始化失败: {exc}",
                secrets=self._secrets(),
                retryable=True,
                cause=exc,
            ) from exc

        self._watchdog_task = asyncio.create_task(
            self._watchdog_loop(),
            name=f"muse-voice-wd-{self.call_id[:8]}",
        )

    async def _send_envelope(self, frame: ServiceFrame) -> None:
        async with self._ws_send_lock:
            if self._ws is None or self._cipher is None:
                raise make_muse_error(
                    AdapterErrorCode.BRIDGE_DISCONNECTED,
                    "MUSE 实时语音 Noise 连接已关闭",
                    retryable=True,
                )
            env_bytes = encode_request_envelope(frame, service=DAEMON_SERVICE)
            for plain_chunk in split_to_noise_frames(env_bytes):
                ciphertext = self._cipher.encrypt_chunk(plain_chunk)
                await self._ws.send(ciphertext)

    async def _open_realtime_stream(self) -> None:
        sid = self._alloc_stream_id()
        self._voice_stream_id = sid
        encoded_call = quote(self.call_id, safe="")
        headers = [
            Header("content-type", "application/x-ndjson; charset=utf-8"),
            Header("accept", "application/x-ndjson"),
            Header("x-app-id", "hatch-web"),
            Header("x-request-id", f"botbod-muse-voice-{uuid.uuid4()}"),
        ]
        req = ApplicationRequest(
            "POST",
            f"/voice/realtime?call_id={encoded_call}",
            headers,
            b"",
            end=False,
        )
        await self._send_envelope(ServiceFrame(sid, req))

        # 严格按序发出两条初始化 NDJSON 控制行
        call_start = {
            "type": "hatch.voice.call.start",
            "call_id": self.call_id,
            "device_id": self._node_id,
            "call_media_type": "audio",
            "proactive_greeting_enabled": False,
        }
        cap_offer = {
            "type": "hatch.voice.capability.offer",
            "end_call_stop": 1,
        }
        for obj in (call_start, cap_offer):
            line = (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
                "utf-8"
            )
            await self._send_envelope(ServiceFrame(sid, BodyChunk(line, end=False)))

    async def send_audio(self, audio_bytes: bytes) -> None:
        """上行音频切分为 40 ms 1920 字节 24 kHz PCM16LE 帧（含半双工静音门控）。"""
        if self.closed or not self.admitted or self._voice_stream_id == 0:
            raise make_muse_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                "MUSE 实时语音流未就绪或已关闭",
                retryable=True,
            )
        if not audio_bytes:
            return

        # 若外部调用方传入非 24 kHz 采样率，执行单次轻量重采样兜底；24 kHz 零重采样直通
        if self.input_sample_rate == VOICE_NATIVE_SAMPLE_RATE:
            self._uplink_pcm_buf.extend(audio_bytes)
        else:
            self._raw_in_residual.extend(audio_bytes)
            even_len = (len(self._raw_in_residual) // 2) * 2
            if even_len > 0:
                chunk_in = bytes(self._raw_in_residual[:even_len])
                del self._raw_in_residual[:even_len]
                resampled = resample_pcm16le_mono(
                    chunk_in,
                    self.input_sample_rate,
                    VOICE_NATIVE_SAMPLE_RATE,
                )
                self._uplink_pcm_buf.extend(resampled)

        while len(self._uplink_pcm_buf) >= VOICE_FRAME_BYTES:
            if self.closed:
                return
            frame_pcm = bytes(self._uplink_pcm_buf[:VOICE_FRAME_BYTES])
            del self._uplink_pcm_buf[:VOICE_FRAME_BYTES]
            now_ms = _now_ms()

            gated = bool(
                self._config.voice_half_duplex_gate
                and (self._held or now_ms < (self._audible_until_ms + VOICE_TAIL_GATE_MS))
            )
            if gated:
                send_pcm = SILENCE_FRAME_24K
            else:
                send_pcm = frame_pcm
                if _pcm16le_rms(frame_pcm) > 40.0:
                    self._last_activity_monotonic = time.monotonic()

            payload = {
                "type": "input_audio_buffer.append",
                "audio": base64.b64encode(send_pcm).decode("ascii"),
                "send_timestamp_ms": now_ms,
            }
            line = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
                "utf-8"
            )
            await self._send_envelope(
                ServiceFrame(self._voice_stream_id, BodyChunk(line, end=False))
            )

    async def interrupt(self, reason: str = "user_interrupt") -> None:
        """本地或端侧打断：递增代际、排空上下行缓冲并清零播报尾迹窗口，保持连接存活。"""
        del reason
        self._generation_id += 1
        self._audible_until_ms = 0
        self._uplink_pcm_buf.clear()
        self._raw_in_residual.clear()
        _drain_queue(self._audio_queue)
        self._last_activity_monotonic = time.monotonic()

    async def recv_audio(self) -> bytes | None:
        """从有界下行队列获取下一块 24 kHz PCM16LE 字节，流结束返回 None。"""
        if self.closed and self._audio_queue.empty():
            return None
        item = await self._audio_queue.get()
        return item

    async def iter_audio(self) -> AsyncIterator[bytes]:
        """持续异步产出 24 kHz PCM16LE 下行音频块，关闭时干净退出。"""
        while True:
            chunk = await self._audio_queue.get()
            if chunk is None:
                return
            yield chunk

    async def iter_events(self) -> AsyncIterator[dict[str, Any]]:
        """持续异步产出云端控制事件（如 VAD 打断 barge_in），关闭时干净退出。"""
        while True:
            ev = await self._event_queue.get()
            if ev is None:
                return
            yield ev

    async def _recv_loop(self) -> None:
        unexpected_reason = ""
        try:
            assert self._ws is not None
            while not self.closed:
                raw_msg = await self._ws.recv()
                if not isinstance(raw_msg, (bytes, bytearray)):
                    raise MuseProtocolError("实时语音 Noise 传输收到非二进制帧")
                assert self._cipher is not None
                plain_noise_frame = self._cipher.decrypt_chunk(bytes(raw_msg))
                assembled = self._reassembler.add(plain_noise_frame)
                if assembled is None:
                    continue
                service_frame = decode_response_envelope(assembled)
                await self._dispatch_service_frame(service_frame)
        except asyncio.CancelledError:
            return
        except MuseProtocolError as exc:
            unexpected_reason = f"protocol_error:{exc}"
            if not self._admitted_event.is_set():
                self._admitted_error = make_muse_error(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    str(exc),
                    secrets=self._secrets(),
                    retryable=False,
                    cause=exc,
                )
                self._admitted_event.set()
        except Exception as exc:  # noqa: BLE001
            unexpected_reason = f"transport_closed:{type(exc).__name__}"
            if not self._admitted_event.is_set():
                self._admitted_error = make_muse_error(
                    AdapterErrorCode.BRIDGE_DISCONNECTED,
                    f"MUSE 实时语音连接异常断开: {exc}",
                    secrets=self._secrets(),
                    retryable=True,
                    cause=exc,
                )
                self._admitted_event.set()
        finally:
            if self._end_call_fut is not None and not self._end_call_fut.done():
                self._end_call_fut.set_result(0)
            if not self.closed:
                # 异常断开时立即在独立任务中执行收尾，确保 admitted=True 必发 /voice/end-call
                self._track_bg(self.close(reason=unexpected_reason or "remote_disconnect"))

    async def _dispatch_service_frame(self, frame: ServiceFrame) -> None:
        val = frame.value
        if self._end_call_stream_id != 0 and frame.stream_id == self._end_call_stream_id:
            if isinstance(val, ApplicationResponse):
                if self._end_call_fut is not None and not self._end_call_fut.done():
                    self._end_call_fut.set_result(val.status)
            elif isinstance(val, Reset):
                if self._end_call_fut is not None and not self._end_call_fut.done():
                    self._end_call_fut.set_result(0)
            return

        if frame.stream_id != self._voice_stream_id:
            return

        if isinstance(val, ApplicationResponse):
            if not (200 <= val.status < 300):
                self._admitted_error = map_muse_http_error(
                    val.status,
                    f"MUSE /voice/realtime 返回 HTTP {val.status}",
                    secrets=self._secrets(),
                )
                self._admitted_event.set()
                return
            self.admitted = True
            self._admitted_event.set()
            if val.body:
                self._append_and_parse_ndjson(val.body)
            if val.end:
                if self._ndjson_buf.strip():
                    self._append_and_parse_ndjson(b"\n")
                if not self.closed:
                    self._track_bg(self.close(reason="remote_stream_eof"))
        elif isinstance(val, BodyChunk):
            if val.data:
                self._append_and_parse_ndjson(val.data)
            if val.end:
                if self._ndjson_buf.strip():
                    self._append_and_parse_ndjson(b"\n")
                if not self.closed:
                    self._track_bg(self.close(reason="remote_stream_eof"))
        elif isinstance(val, Reset):
            if not self._admitted_event.is_set():
                self._admitted_error = make_muse_error(
                    AdapterErrorCode.BRIDGE_DISCONNECTED,
                    f"MUSE 实时语音流被远端重置 (code={val.code}, reason={val.reason})",
                    secrets=self._secrets(),
                    retryable=True,
                )
                self._admitted_event.set()
            elif not self.closed:
                self._track_bg(self.close(reason=f"remote_reset:{val.reason}"))

    def _append_and_parse_ndjson(self, data: bytes) -> None:
        if len(self._ndjson_buf) + len(data) > VOICE_MAX_NDJSON_BUFFER_BYTES:
            raise MuseProtocolError("实时语音下行 NDJSON 行缓冲超过 1 MiB 安全上限")
        self._ndjson_buf.extend(data)
        while True:
            idx = self._ndjson_buf.find(b"\n")
            if idx == -1:
                break
            raw_line = bytes(self._ndjson_buf[:idx]).strip()
            del self._ndjson_buf[: idx + 1]
            if not raw_line:
                continue
            try:
                obj = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(obj, dict):
                self._handle_voice_event(obj)

    def _handle_voice_event(self, event: dict[str, Any]) -> None:
        ev_type = str(event.get("type") or "").strip()
        if not ev_type:
            return

        if ev_type == "continuous_audio_video.delta":
            audio_delta = event.get("audio_delta")
            if isinstance(audio_delta, dict):
                frames = audio_delta.get("audio_frames")
                if isinstance(frames, str):
                    self._ingest_downlink_audio_b64(frames)
                elif isinstance(frames, list):
                    for item in frames:
                        if isinstance(item, str):
                            self._ingest_downlink_audio_b64(item)
            return

        if ev_type in {"response.output_audio.delta", "response.audio.delta"}:
            delta_b64 = event.get("delta")
            if isinstance(delta_b64, str):
                self._ingest_downlink_audio_b64(delta_b64)
            return

        if ev_type == "input_audio_buffer.speech_started":
            _drain_queue(self._audio_queue)
            self._generation_id += 1
            self._audible_until_ms = 0
            self._last_activity_monotonic = time.monotonic()
            gen = self._generation_id
            _enqueue_drop_oldest(
                self._event_queue,
                {
                    "type": "barge_in",
                    "source": "upstream_vad",
                    "reason": "upstream_vad_interrupt",
                    "generation_id": gen,
                },
            )
            self._fire_upstream_barge_in_callback("upstream_vad_interrupt", gen)
            return

        if ev_type == "hatch.voice.switch_input_hold":
            self._held = bool(event.get("held"))
            return

        if ev_type == "response.output_audio_transcript.delta":
            delta_text = event.get("delta")
            if not isinstance(delta_text, str):
                delta_text = event.get("text") if isinstance(event.get("text"), str) else ""
            if delta_text:
                self._last_activity_monotonic = time.monotonic()
                if self._on_transcript is not None:
                    self._invoke_callback(self._on_transcript, delta_text)
            return

        if ev_type == "conversation.item.added":
            item = event.get("item")
            if isinstance(item, dict):
                item_type = str(item.get("type") or "").strip()
                item_name = str(item.get("name") or "").strip().lower()
                if item_type == "session_control" and item_name == "stop":
                    if self._stop_drain_task is None or self._stop_drain_task.done():
                        self._stop_drain_task = self._track_bg(self._graceful_stop_after_playback())
            return

        if ev_type == "error":
            err_obj = event.get("error")
            if isinstance(err_obj, dict):
                code = str(err_obj.get("code") or "UPSTREAM_VOICE_ERROR")
                raw_msg = str(err_obj.get("message") or "MUSE 实时语音错误")
            else:
                code = "UPSTREAM_VOICE_ERROR"
                raw_msg = str(event.get("message") or err_obj or "MUSE 实时语音错误")
            safe_msg = self._config.sanitize_text(raw_msg, extra_secrets=(self._vm_auth_token,))
            if self._on_error is not None:
                self._invoke_callback(self._on_error, code, safe_msg[:256])

    def _ingest_downlink_audio_b64(self, b64_text: str) -> None:
        if self.closed:
            return
        cleaned = b64_text.strip()
        if not cleaned or len(cleaned) > VOICE_MAX_AUDIO_B64_CHARS:
            return
        try:
            pcm = base64.b64decode(cleaned, validate=True)
        except (binascii.Error, ValueError):
            return
        if not pcm or (len(pcm) % 2) != 0:
            return
        if _pcm16le_rms(pcm) > VOICE_RMS_AUDIBLE_THRESHOLD:
            now_ms = _now_ms()
            duration_ms = max(1, len(pcm) // 48)
            self._audible_until_ms = max(self._audible_until_ms, now_ms) + duration_ms
            self._last_activity_monotonic = time.monotonic()
        _enqueue_drop_oldest(self._audio_queue, pcm)

    def _invoke_callback(self, cb: Callable[..., Any], *args: Any) -> None:
        try:
            res = cb(*args)
            if inspect.isawaitable(res):
                self._track_bg(res)
        except Exception:  # noqa: BLE001
            return

    def _fire_upstream_barge_in_callback(self, reason: str, generation_id: int) -> None:
        cb = self._on_upstream_barge_in
        if not callable(cb):
            return
        try:
            sig = inspect.signature(cb)
            params = list(sig.parameters.values())
            accepts_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
            pos_count = sum(
                1
                for p in params
                if p.kind
                in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            )
            if accepts_varargs or pos_count >= 2:
                res = cb(reason, generation_id)
            elif pos_count == 1:
                res = cb(reason)
            else:
                res = cb()
            if inspect.isawaitable(res):
                self._track_bg(res)
        except Exception:  # noqa: BLE001
            return

    async def _graceful_stop_after_playback(self) -> None:
        """收到云端 session_control/stop 后，等待在途播报结束（封顶 5.2s）再优雅挂断。"""
        remaining_s = max(0.0, (self._audible_until_ms - _now_ms()) / 1000.0)
        wait_s = min(VOICE_STOP_DRAIN_CAP_S, remaining_s)
        if wait_s > 0.0:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(wait_s)
        if not self.closed:
            await self.close(reason="server_session_control_stop")

    async def _watchdog_loop(self) -> None:
        """静默 45s 与单通 300s 双向看门狗，超限自动优雅挂断并执行 /voice/end-call。"""
        poll_s = min(0.5, max(0.02, min(self._idle_timeout_s, self._max_call_duration_s) / 4.0))
        try:
            while not self.closed:
                await asyncio.sleep(poll_s)
                if self.closed:
                    break
                now = time.monotonic()
                if (now - self._started_monotonic) >= self._max_call_duration_s:
                    self._track_bg(self.close(reason="max_call_duration_exceeded"))
                    return
                if (now - self._last_activity_monotonic) >= self._idle_timeout_s:
                    self._track_bg(self.close(reason="idle_timeout"))
                    return
        except asyncio.CancelledError:
            return

    async def _send_end_call_on_active_conn(self, body_bytes: bytes) -> bool:
        """在当前仍存活的 Noise 连接上发送 POST /voice/end-call，严格校验 2xx 回执才算送达。"""
        if (
            self._ws is None
            or self._cipher is None
            or self._recv_task is None
            or self._recv_task.done()
        ):
            return False
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[int] = loop.create_future()
        sid = self._alloc_stream_id()
        self._end_call_stream_id = sid
        self._end_call_fut = fut
        headers = [
            Header("content-type", "application/json"),
            Header("x-app-id", "hatch-web"),
            Header("x-request-id", f"botbod-muse-endcall-{uuid.uuid4()}"),
        ]
        try:
            await self._send_envelope(
                ServiceFrame(
                    sid,
                    ApplicationRequest("POST", "/voice/end-call", headers, body_bytes, end=True),
                )
            )
            status = await asyncio.wait_for(fut, timeout=self._end_call_timeout_s)
            if 200 <= int(status) < 300:
                self.end_call_sent = True
                return True
            return False
        except Exception:  # noqa: BLE001
            return False
        finally:
            self._end_call_stream_id = 0
            self._end_call_fut = None

    async def _send_end_call_via_redial(self, body_bytes: bytes) -> bool:
        """当实时语音连接异常提前断开时，短连接补发 POST /voice/end-call（401 支持刷新重试）。"""
        redial_timeout = min(5.0, self._end_call_timeout_s)
        for attempt in range(2):
            ws: Any = None
            cipher: NoiseCipherPair | None = None
            try:
                ws, cipher = await self._dial_noise_connection(timeout_s=redial_timeout)
                headers = [
                    Header("content-type", "application/json"),
                    Header("x-app-id", "hatch-web"),
                    Header("x-request-id", f"botbod-muse-endcall-{uuid.uuid4()}"),
                ]
                req = ApplicationRequest("POST", "/voice/end-call", headers, body_bytes, end=True)
                env_bytes = encode_request_envelope(ServiceFrame(1, req), service=DAEMON_SERVICE)
                for plain_chunk in split_to_noise_frames(env_bytes):
                    await ws.send(cipher.encrypt_chunk(plain_chunk))
                self.end_call_sent = True
                # 尽力等待远端确认响应，避免过早 FIN 导致对端未读取请求体
                reasm = NoiseReassembler()
                deadline = time.monotonic() + min(2.0, self._end_call_timeout_s)
                while time.monotonic() < deadline:
                    remain = max(0.05, deadline - time.monotonic())
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=remain)
                    except TimeoutError:
                        break
                    if not isinstance(raw, (bytes, bytearray)):
                        break
                    plain = cipher.decrypt_chunk(bytes(raw))
                    assembled = reasm.add(plain)
                    if assembled is None:
                        continue
                    frame = decode_response_envelope(assembled)
                    if frame.stream_id == 1 and isinstance(
                        frame.value, (ApplicationResponse, Reset)
                    ):
                        break
                return True
            except Exception as exc:  # noqa: BLE001
                is_auth_err = getattr(exc, "upstream_status", None) == 401 or getattr(
                    exc, "code", None
                ) in {AdapterErrorCode.AUTH_EXPIRED, AdapterErrorCode.AUTH_INVALID}
                if attempt == 0 and is_auth_err and self._refresh_vm_token is not None:
                    try:
                        new_vm_id, new_vm_tok = await self._refresh_vm_token()
                        if new_vm_id and new_vm_tok:
                            self._vm_id = new_vm_id
                            self._vm_auth_token = new_vm_tok
                            continue
                    except Exception:  # noqa: BLE001
                        return False
                return False
            finally:
                if ws is not None:
                    with contextlib.suppress(Exception):
                        await ws.close()
                if cipher is not None:
                    cipher.destroy()
        return False

    def _push_close_sentinels(self) -> None:
        if self._sentinels_pushed:
            return
        self._sentinels_pushed = True
        _enqueue_drop_oldest(self._audio_queue, None)
        _enqueue_drop_oldest(self._event_queue, None)

    async def close(self, *, reason: str = "closed") -> None:
        """优雅关闭实时语音会话：无论是否遇取消均保证资源回收、推哨兵与尽力必发 /voice/end-call。"""
        async with self._close_lock:
            if self.closed:
                self._push_close_sentinels()
                return
            self.closed = True

            current_task = asyncio.current_task()
            try:
                if (
                    self._watchdog_task is not None
                    and self._watchdog_task is not current_task
                    and not self._watchdog_task.done()
                ):
                    self._watchdog_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await self._watchdog_task
                self._watchdog_task = None

                if (
                    self._stop_drain_task is not None
                    and self._stop_drain_task is not current_task
                    and not self._stop_drain_task.done()
                ):
                    self._stop_drain_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await self._stop_drain_task
                self._stop_drain_task = None

                # 凡曾进入受理态的通话，关连接前必发 POST /voice/end-call
                if self.admitted and not self.end_call_sent:
                    end_body = json.dumps(
                        {
                            "call_id": self.call_id,
                            "call_started_at": self.call_started_at,
                            "call_ended_at": _utc_iso_ms(),
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode("utf-8")
                    sent_live = False
                    if self._ws is not None and self._cipher is not None:
                        # 先优雅结束实时语音上行流，再在同一连接发 /voice/end-call
                        if self._voice_stream_id != 0:
                            with contextlib.suppress(Exception):
                                await self._send_envelope(
                                    ServiceFrame(self._voice_stream_id, BodyChunk(b"", end=True))
                                )
                        sent_live = await self._send_end_call_on_active_conn(end_body)
                    if not sent_live:
                        await self._send_end_call_via_redial(end_body)
            finally:
                # 即使收尾等待期间发生 CancelledError，也必须无条件释放连接、密钥与哨兵
                if (
                    self._recv_task is not None
                    and self._recv_task is not current_task
                    and not self._recv_task.done()
                ):
                    self._recv_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await self._recv_task
                self._recv_task = None

                if self._ws is not None:
                    ws = self._ws
                    self._ws = None
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await ws.close()

                if self._cipher is not None:
                    self._cipher.destroy()
                    self._cipher = None

                self._push_close_sentinels()

                if not self._close_notified and self._on_closed is not None:
                    self._close_notified = True
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        res = self._on_closed(reason)
                        if inspect.isawaitable(res):
                            await res

                pending_bg = [
                    bg
                    for bg in list(self._background_tasks)
                    if bg is not current_task and not bg.done()
                ]
                for bg in pending_bg:
                    bg.cancel()
                if pending_bg:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await asyncio.gather(*pending_bg, return_exceptions=True)
                self._background_tasks.clear()


class MuseVoiceStreamHandle(VoiceStreamHandle):
    """兼容 Adapter-ABI/1.0 与南向网关双通道消费契约的 MUSE 实时语音流句柄。"""

    _voice_session: MuseRealtimeVoiceSession | None = PrivateAttr(default=None)

    def bind_session(self, voice_session: MuseRealtimeVoiceSession) -> MuseVoiceStreamHandle:
        """挂载底层 MuseRealtimeVoiceSession 实例。"""
        self._voice_session = voice_session
        return self

    @property
    def voice_session(self) -> MuseRealtimeVoiceSession | None:
        return self._voice_session

    @property
    def generation_id(self) -> int:
        return self._voice_session.generation_id if self._voice_session is not None else 0

    @property
    def is_connected(self) -> bool:
        return bool(
            self.active
            and self._voice_session is not None
            and self._voice_session.is_connected
        )

    @property
    def on_upstream_barge_in(self) -> Callable[..., Any] | None:
        return (
            self._voice_session.on_upstream_barge_in if self._voice_session is not None else None
        )

    @on_upstream_barge_in.setter
    def on_upstream_barge_in(self, callback: Callable[..., Any] | None) -> None:
        if self._voice_session is not None:
            self._voice_session.set_on_upstream_barge_in(callback)

    def set_on_upstream_barge_in(self, callback: Callable[..., Any] | None) -> None:
        if self._voice_session is not None:
            self._voice_session.set_on_upstream_barge_in(callback)

    async def send_audio(self, audio_bytes: bytes) -> None:
        if not self.active or self._voice_session is None:
            raise make_muse_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                "MUSE 实时语音流句柄已关闭",
                retryable=True,
            )
        await self._voice_session.send_audio(audio_bytes)

    async def recv_audio(self) -> bytes | None:
        if self._voice_session is None:
            return None
        return await self._voice_session.recv_audio()

    async def iter_audio(self) -> AsyncIterator[bytes]:
        if self._voice_session is None:
            return
        async for chunk in self._voice_session.iter_audio():
            yield chunk

    async def iter_events(self) -> AsyncIterator[dict[str, Any]]:
        if self._voice_session is None:
            return
        async for ev in self._voice_session.iter_events():
            yield ev

    async def interrupt(self, reason: str = "user_interrupt") -> None:
        if self._voice_session is not None:
            await self._voice_session.interrupt(reason=reason)

    async def close(self) -> None:
        self.active = False
        if self._voice_session is not None:
            await self._voice_session.close(reason="handle_closed")


__all__ = [
    "SILENCE_FRAME_24K",
    "VOICE_FRAME_BYTES",
    "VOICE_FRAME_MS",
    "VOICE_FRAME_SAMPLES",
    "VOICE_NATIVE_SAMPLE_RATE",
    "MuseRealtimeVoiceSession",
    "MuseVoiceStreamHandle",
    "resample_pcm16le_mono",
]
