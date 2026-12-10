"""BBP-Lite/1.0 轻量开放网关纯黑盒外部客户端驱动。

覆盖范围：
- BBP-Lite/1.0 WSS 客户端（/ws/bbp-lite/v1）：
  - 请求头携带 Authorization、X-BotBod-Device-Id、X-BBP-Version: 1.0。
  - 16 种控制原语标准信封构筑、自增 seq 与未知扩展字段兼容性。
  - 审批决策原语（approve / deny / timeout / cancelled，携带 nonce_token 与 decided_at_ms）。
  - 16 字节大端二进制音频帧头 struct.pack/unpack(">2sBBBBHII", ...) 编解码与分片流发送。
  - 畸形 JSON、截断/超长二进制帧、非零保留位与非法魔数对抗测试构造。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import ssl
import struct
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import websockets
from websockets.asyncio.client import ClientConnection

# ---- BBP-Lite/1.0 冻结常量 ----

BBP_LITE_WS_PATH = "/ws/bbp-lite/v1"
BBP_LITE_VERSION = "1.0"
BBP_AUDIO_MAGIC = b"BB"
BBP_AUDIO_HEADER_SIZE = 16
BBP_MAX_AUDIO_PAYLOAD = 16384

TERMINAL_STATES: tuple[str, ...] = (
    "idle",
    "listening",
    "thinking",
    "responding",
    "speaking",
    "waiting_approval",
    "error",
    "offline",
)

BBP_PRIMITIVE_TYPES: tuple[str, ...] = (
    "device.manifest",
    "turn.start",
    "turn.audio",
    "turn.text",
    "turn.end",
    "turn.cancel",
    "turn.ack",
    "turn.delta",
    "turn.done",
    "bot.switch",
    "ui.card",
    "ui.state",
    "approval.request",
    "approval.decision",
    "device.invoke",
    "device.result",
)

BBP_EXTENSION_TYPES: tuple[str, ...] = (
    "bot.list",
    "voice.session",
    "tunnel.frame",
    "device.error",
)

CODEC_TO_CODE: dict[str, int] = {"opus": 0x01, "lc3": 0x02, "pcm16le": 0x03}
CODE_TO_CODEC: dict[int, str] = {v: k for k, v in CODEC_TO_CODE.items()}

RATE_TO_CODE: dict[int, int] = {16000: 0x01, 24000: 0x02, 8000: 0x03, 48000: 0x04}
CODE_TO_RATE: dict[int, int] = {v: k for k, v in RATE_TO_CODE.items()}

FRAME_MS_TO_CODE: dict[int, int] = {10: 0x01, 20: 0x02, 40: 0x03, 60: 0x04}
CODE_TO_FRAME_MS: dict[int, int] = {v: k for k, v in FRAME_MS_TO_CODE.items()}


# ---- 异常与数据模型 ----


class BBPLiteProtocolError(Exception):
    """BBP-Lite/1.0 帧编解码或协议交互异常。"""


@dataclass(frozen=True)
class BBPAudioHeader:
    """16 字节大端二进制音频帧头解码结果。"""

    magic: str
    version: int
    end_of_stream: bool
    offline_replay: bool
    reserved_bits: int
    codec: str
    sample_rate_hz: int
    channels: int
    frame_ms: int
    payload_len: int
    seq: int
    timestamp_ms: int

    def to_schema_dict(self) -> dict[str, Any]:
        """转换为匹配 spec/bbp-lite/v1/audio-frame-header.schema.json 的字典结构。"""
        return {
            "magic": self.magic,
            "version": self.version,
            "flags": {
                "end_of_stream": self.end_of_stream,
                "offline_replay": self.offline_replay,
                "reserved_bits": self.reserved_bits,
            },
            "codec": self.codec,
            "sample_rate_hz": self.sample_rate_hz,
            "channels": self.channels,
            "frame_ms": self.frame_ms,
            "payload_len": self.payload_len,
            "seq": self.seq,
            "timestamp_ms": self.timestamp_ms,
        }


@dataclass(frozen=True)
class BBPAudioFrame:
    """完整的 BBP-Lite 二进制音频帧。"""

    header: BBPAudioHeader
    payload: bytes


@dataclass
class BBPReceivedMessage:
    """BBP-Lite 接收到的单条消息（文本控制信封或二进制音频帧）。"""

    kind: str  # json | audio
    envelope: dict[str, Any] | None = None
    audio: BBPAudioFrame | None = None
    raw_text: str | None = None
    raw_bytes: bytes | None = None


@dataclass(frozen=True)
class ProvisioningHTTPResponse:
    """BotBod 纯自主配网 HTTP 接口响应封装。"""

    status_code: int
    headers: dict[str, str]
    body_text: str
    json_data: Any | None

    def extract_token_pair(self) -> dict[str, Any] | None:
        """从配网响应体提取自主访问与刷新令牌对。"""
        if not isinstance(self.json_data, dict):
            return None
        access_tok = self.json_data.get("access_token")
        refresh_tok = self.json_data.get("refresh_token")
        if isinstance(access_tok, str) and isinstance(refresh_tok, str):
            return {
                "access_token": access_tok,
                "refresh_token": refresh_tok,
                "expires_in": self.json_data.get("expires_in"),
                "token_type": self.json_data.get("token_type"),
                "device_id": self.json_data.get("device_id"),
                "ws_path": self.json_data.get("ws_path"),
            }
        return None


class AutonomousProvisioningClient:
    """BotBod 纯自主设备配网与令牌生命周期 HTTP 客户端驱动。"""

    def __init__(
        self,
        http_base_url: str,
        *,
        ca_cert_path: str | Path | None = None,
        timeout: float = 10.0,
    ) -> None:
        self.http_base_url = http_base_url.rstrip("/")
        self._verify: ssl.SSLContext | bool = (
            ssl.create_default_context(cafile=str(ca_cert_path))
            if ca_cert_path is not None
            else True
        )
        self._timeout = timeout

    async def _request(
        self,
        method: str,
        path: str,
        *,
        bearer_token: str | None = None,
        json_body: Mapping[str, Any] | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> ProvisioningHTTPResponse:
        headers: dict[str, str] = {}
        if bearer_token is not None:
            headers["Authorization"] = f"Bearer {bearer_token}"
        if extra_headers:
            headers.update(extra_headers)
        url = f"{self.http_base_url}{path if path.startswith('/') else '/' + path}"
        async with httpx.AsyncClient(
            verify=self._verify,
            timeout=self._timeout,
            trust_env=False,
        ) as client:
            resp = await client.request(
                method,
                url,
                headers=headers,
                json=dict(json_body) if json_body is not None else None,
            )
        parsed: Any | None = None
        if resp.text.strip():
            with contextlib.suppress(ValueError):
                parsed = resp.json()
        return ProvisioningHTTPResponse(
            status_code=resp.status_code,
            headers={k.lower(): v for k, v in resp.headers.items()},
            body_text=resp.text,
            json_data=parsed,
        )

    async def mint_device_token(
        self,
        device_id: str,
        *,
        bearer_token: str | None = None,
        sdk_token: str | None = None,
        device_name: str | None = None,
        model_id: str | None = None,
        firmware_version: str | None = None,
        extra_body: Mapping[str, Any] | None = None,
    ) -> ProvisioningHTTPResponse:
        """调用 POST /device_token/mint 签发自主 bbdt_/bbrt_ 令牌对。"""
        body: dict[str, Any] = {"device_id": device_id}
        if sdk_token is not None:
            body["sdk_token"] = sdk_token
        if device_name is not None:
            body["device_name"] = device_name
        if model_id is not None:
            body["model_id"] = model_id
        if firmware_version is not None:
            body["firmware_version"] = firmware_version
        if extra_body:
            body.update(extra_body)
        return await self._request(
            "POST",
            "/device_token/mint",
            bearer_token=bearer_token,
            json_body=body,
        )

    async def refresh_device_token(
        self,
        device_id: str,
        *,
        refresh_token_bearer: str | None = None,
        refresh_token_body: str | None = None,
        sdk_token: str | None = None,
        extra_body: Mapping[str, Any] | None = None,
    ) -> ProvisioningHTTPResponse:
        """调用 POST /device_token/refresh 原子轮转刷新令牌并作废旧令牌。"""
        body: dict[str, Any] = {"device_id": device_id}
        if refresh_token_body is not None:
            body["refresh_token"] = refresh_token_body
        if sdk_token is not None:
            body["sdk_token"] = sdk_token
        if extra_body:
            body.update(extra_body)
        return await self._request(
            "POST",
            "/device_token/refresh",
            bearer_token=refresh_token_bearer,
            json_body=body,
        )

    async def list_device_bots(
        self,
        access_token: str | None = None,
    ) -> ProvisioningHTTPResponse:
        """调用 GET /device/bots 查询已启用智能体清单与默认项。"""
        return await self._request(
            "GET",
            "/device/bots",
            bearer_token=access_token,
        )


def _build_ssl_context(ca_cert_path: str | Path | None) -> ssl.SSLContext | None:
    if ca_cert_path is None:
        return None
    return ssl.create_default_context(cafile=str(ca_cert_path))


# ---- BBP-Lite/1.0 16 字节大端二进制音频帧编解码 ----


def pack_audio_header(
    *,
    codec: str | int = "opus",
    sample_rate_hz: int | None = 16000,
    sample_rate_code: int | None = None,
    channels: int = 1,
    frame_ms: int | None = 20,
    frame_ms_code: int | None = None,
    payload_len: int = 0,
    seq: int = 0,
    timestamp_ms: int = 0,
    end_of_stream: bool = False,
    offline_replay: bool = False,
    reserved_bits: int = 0,
    version: int = 1,
    magic: bytes = BBP_AUDIO_MAGIC,
) -> bytes:
    """按 >2sBBBBHII 打包固定 16 字节大端二进制音频帧头，支持注入非法位进行对抗测试。"""
    codec_val = CODEC_TO_CODE[codec] if isinstance(codec, str) else int(codec)
    rate_val = (
        int(sample_rate_code)
        if sample_rate_code is not None
        else RATE_TO_CODE[int(sample_rate_hz or 16000)]
    )
    fms_val = (
        int(frame_ms_code)
        if frame_ms_code is not None
        else FRAME_MS_TO_CODE[int(frame_ms or 20)]
    )
    version_flags = (
        ((version & 0x0F) << 4)
        | ((reserved_bits & 0x03) << 2)
        | (0x02 if offline_replay else 0)
        | (0x01 if end_of_stream else 0)
    )
    channel_frame = ((channels & 0x0F) << 4) | (fms_val & 0x0F)
    return struct.pack(
        ">2sBBBBHII",
        magic,
        version_flags,
        codec_val,
        rate_val,
        channel_frame,
        payload_len,
        seq,
        timestamp_ms,
    )


def pack_audio_frame(
    payload: bytes,
    *,
    codec: str | int = "opus",
    sample_rate_hz: int = 16000,
    channels: int = 1,
    frame_ms: int = 20,
    seq: int = 0,
    timestamp_ms: int = 0,
    end_of_stream: bool = False,
    offline_replay: bool = False,
    reserved_bits: int = 0,
    version: int = 1,
    magic: bytes = BBP_AUDIO_MAGIC,
    override_payload_len: int | None = None,
) -> bytes:
    """构造完整二进制音频帧，可选覆盖 payload_len 用于长度失配对抗测试。"""
    declared_len = len(payload) if override_payload_len is None else override_payload_len
    header = pack_audio_header(
        codec=codec,
        sample_rate_hz=sample_rate_hz,
        channels=channels,
        frame_ms=frame_ms,
        payload_len=declared_len,
        seq=seq,
        timestamp_ms=timestamp_ms,
        end_of_stream=end_of_stream,
        offline_replay=offline_replay,
        reserved_bits=reserved_bits,
        version=version,
        magic=magic,
    )
    return header + payload


def parse_audio_header(raw_header: bytes) -> BBPAudioHeader:
    """解析并严格校验 16 字节大端二进制音频帧头。"""
    if len(raw_header) < BBP_AUDIO_HEADER_SIZE:
        raise BBPLiteProtocolError(
            f"音频帧头长度不足 16 字节: 实际 {len(raw_header)}"
        )
    magic, ver_flags, codec_code, rate_code, ch_frame, payload_len, seq, ts_ms = struct.unpack(
        ">2sBBBBHII", raw_header[:BBP_AUDIO_HEADER_SIZE]
    )
    if magic != BBP_AUDIO_MAGIC:
        raise BBPLiteProtocolError(f"非法音频魔数: {magic!r}")
    version = ver_flags >> 4
    if version != 1:
        raise BBPLiteProtocolError(f"不支持的音频帧主版本号: {version}")
    reserved = (ver_flags >> 2) & 0x03
    if reserved != 0:
        raise BBPLiteProtocolError(f"音频帧头保留标志位必须置零: {reserved}")
    if codec_code not in CODE_TO_CODEC:
        raise BBPLiteProtocolError(f"不支持的音频编码枚举值: {codec_code}")
    if rate_code not in CODE_TO_RATE:
        raise BBPLiteProtocolError(f"不支持的采样率枚举值: {rate_code}")
    channels = ch_frame >> 4
    frame_ms_code = ch_frame & 0x0F
    if channels not in (1, 2):
        raise BBPLiteProtocolError(f"非法声道数: {channels}")
    if frame_ms_code not in CODE_TO_FRAME_MS:
        raise BBPLiteProtocolError(f"非法帧时长枚举值: {frame_ms_code}")
    if not (0 <= payload_len <= BBP_MAX_AUDIO_PAYLOAD):
        raise BBPLiteProtocolError(f"音频负载长度超界 (0..16384): {payload_len}")

    return BBPAudioHeader(
        magic="BB",
        version=version,
        end_of_stream=bool(ver_flags & 0x01),
        offline_replay=bool(ver_flags & 0x02),
        reserved_bits=reserved,
        codec=CODE_TO_CODEC[codec_code],
        sample_rate_hz=CODE_TO_RATE[rate_code],
        channels=channels,
        frame_ms=CODE_TO_FRAME_MS[frame_ms_code],
        payload_len=payload_len,
        seq=seq,
        timestamp_ms=ts_ms,
    )


def unpack_audio_frame(frame_bytes: bytes) -> BBPAudioFrame:
    """解码完整二进制音频帧并严格断言 len(frame) == 16 + payload_len。"""
    header = parse_audio_header(frame_bytes)
    expected_len = BBP_AUDIO_HEADER_SIZE + header.payload_len
    if len(frame_bytes) != expected_len:
        raise BBPLiteProtocolError(
            f"音频帧总长不匹配: 预期 {expected_len} B，实际 {len(frame_bytes)} B"
        )
    return BBPAudioFrame(header=header, payload=frame_bytes[BBP_AUDIO_HEADER_SIZE:])


def build_envelope(
    msg_type: str,
    payload: Mapping[str, Any],
    *,
    version: str = BBP_LITE_VERSION,
    msg_id: str | None = None,
    ts: int | None = None,
    seq: int = 0,
    extra_top_fields: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """构造标准 BBP-Lite/1.0 JSON 控制信封。"""
    env: dict[str, Any] = {
        "version": version,
        "type": msg_type,
        "id": msg_id or f"env-{uuid.uuid4().hex[:12]}",
        "ts": int(time.time() * 1000) if ts is None else ts,
        "seq": seq,
        "payload": dict(payload),
    }
    if extra_top_fields:
        env.update(extra_top_fields)
    return env


# ---- BBP-Lite/1.0 WSS 客户端 ----


class BBPLiteClient:
    """BBP-Lite/1.0 轻量 WebSocket 客户端驱动。"""

    def __init__(
        self,
        base_ws_url: str,
        *,
        node_id: str | None,
        token: str | None,
        bbp_version: str | None = BBP_LITE_VERSION,
        path: str = BBP_LITE_WS_PATH,
        ca_cert_path: str | Path | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> None:
        self.base_ws_url = base_ws_url.rstrip("/")
        self.node_id = node_id
        self.token = token
        self.bbp_version = bbp_version
        self.path = path
        self._ssl = (
            _build_ssl_context(ca_cert_path) if self.base_ws_url.startswith("wss://") else None
        )
        self._extra_headers = dict(extra_headers) if extra_headers else {}
        self._ws: ClientConnection | None = None
        self._seq = 0

    def _next_seq(self) -> int:
        val = self._seq
        self._seq += 1
        return val

    def _build_url(self) -> str:
        if self.base_ws_url.endswith(self.path):
            return self.base_ws_url
        normalized_path = self.path if self.path.startswith("/") else f"/{self.path}"
        return f"{self.base_ws_url}{normalized_path}"

    async def connect(self) -> None:
        headers = dict(self._extra_headers)
        if self.token is not None:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.node_id is not None:
            headers["X-BotBod-Device-Id"] = self.node_id
        if self.bbp_version is not None:
            headers["X-BBP-Version"] = self.bbp_version
        self._ws = await websockets.connect(
            self._build_url(),
            additional_headers=headers,
            ssl=self._ssl,
            max_size=16 * 1024 * 1024,
        )

    async def close(self) -> None:
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
            self._ws = None

    async def __aenter__(self) -> BBPLiteClient:
        if self._ws is None:
            await self.connect()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()

    def _require_ws(self) -> ClientConnection:
        if self._ws is None:
            raise BBPLiteProtocolError("BBP-Lite WebSocket 尚未连接")
        return self._ws

    async def send_raw_text(self, text: str) -> None:
        await self._require_ws().send(text)

    async def send_raw_bytes(self, data: bytes) -> None:
        await self._require_ws().send(data)

    async def send_envelope(
        self,
        msg_type: str,
        payload: Mapping[str, Any],
        *,
        version: str = BBP_LITE_VERSION,
        msg_id: str | None = None,
        ts: int | None = None,
        seq: int | None = None,
        extra_top_fields: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        env = build_envelope(
            msg_type,
            payload,
            version=version,
            msg_id=msg_id,
            ts=ts,
            seq=self._next_seq() if seq is None else seq,
            extra_top_fields=extra_top_fields,
        )
        await self._require_ws().send(json.dumps(env, ensure_ascii=False, separators=(",", ":")))
        return env

    async def send_device_manifest(
        self,
        *,
        node_id: str | None = None,
        model_id: str = "esp32-4g-cat1",
        display_name: str = "随身蜂窝工牌",
        firmware_version: str = "1.0.0",
        active_bot_id: str | None = None,
        codecs: Sequence[str] = ("opus", "lc3"),
        sample_rates: Sequence[int] = (16000,),
        frame_ms: int = 20,
        screen: Mapping[str, Any] | None = None,
        buttons: bool = True,
        sensors: bool = True,
        camera: bool = False,
        offline_queue: bool = True,
        guide: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        commands_v2: Mapping[str, Any] | None = None,
        extra_payload: Mapping[str, Any] | None = None,
        extra_top_fields: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """发送 device.manifest 设备自描述注册原语。"""
        effective_node_id = node_id if node_id is not None else (self.node_id or "bbp-node-01")
        payload: dict[str, Any] = {
            "node_id": effective_node_id,
            "model_id": model_id,
            "display_name": display_name,
            "firmware_version": firmware_version,
            "audio": {
                "codecs": list(codecs),
                "sample_rates": list(sample_rates),
                "frame_ms": frame_ms,
            },
            "capabilities": {
                "buttons": buttons,
                "sensors": sensors,
                "camera": camera,
                "offline_queue": offline_queue,
            },
        }
        if active_bot_id is not None:
            payload["active_bot_id"] = active_bot_id
        if screen is not None:
            payload["screen"] = dict(screen)
        if guide is not None:
            payload["guide"] = guide
        if metadata is not None:
            payload["metadata"] = dict(metadata)
        if commands_v2 is not None:
            payload["commands_v2"] = dict(commands_v2)
        if extra_payload:
            payload.update(extra_payload)
        return await self.send_envelope(
            "device.manifest", payload, extra_top_fields=extra_top_fields
        )

    async def start_turn(
        self,
        turn_id: str,
        *,
        modality: str = "text",
        bot_id: str | None = None,
        codec: str | None = None,
        sample_rate: int | None = None,
        offline_queued: bool = False,
        queued_at_ms: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "turn_id": turn_id,
            "modality": modality,
            "offline_queued": offline_queued,
        }
        if bot_id is not None:
            payload["bot_id"] = bot_id
        if codec is not None:
            payload["codec"] = codec
        if sample_rate is not None:
            payload["sample_rate"] = sample_rate
        if queued_at_ms is not None:
            payload["queued_at_ms"] = queued_at_ms
        return await self.send_envelope("turn.start", payload)

    async def send_turn_audio_json(
        self,
        turn_id: str,
        audio_bytes: bytes,
        *,
        seq: int = 0,
        encoding: str = "opus",
    ) -> dict[str, Any]:
        payload = {
            "turn_id": turn_id,
            "seq": seq,
            "encoding": encoding,
            "data_b64": base64.b64encode(audio_bytes).decode("ascii"),
        }
        return await self.send_envelope("turn.audio", payload)

    async def send_turn_text(
        self, turn_id: str, text: str, *, role: str = "user"
    ) -> dict[str, Any]:
        return await self.send_envelope(
            "turn.text", {"turn_id": turn_id, "text": text, "role": role}
        )

    async def end_turn(
        self,
        turn_id: str,
        *,
        reason: str = "button_released",
        total_audio_frames: int = 0,
    ) -> dict[str, Any]:
        return await self.send_envelope(
            "turn.end",
            {
                "turn_id": turn_id,
                "reason": reason,
                "total_audio_frames": total_audio_frames,
            },
        )

    async def cancel_turn(
        self, turn_id: str, *, reason: str = "user_interrupt"
    ) -> dict[str, Any]:
        return await self.send_envelope("turn.cancel", {"turn_id": turn_id, "reason": reason})

    async def switch_bot(self, target_bot_id: str) -> dict[str, Any]:
        return await self.send_envelope(
            "bot.switch", {"direction": "request", "target_bot_id": target_bot_id}
        )

    async def send_ui_state(
        self,
        state: str,
        *,
        card_id: str | None = None,
        widget_id: str | None = None,
        selected_action_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"state": state}
        if card_id is not None:
            payload["card_id"] = card_id
        if widget_id is not None:
            payload["widget_id"] = widget_id
        if selected_action_id is not None:
            payload["selected_action_id"] = selected_action_id
        return await self.send_envelope("ui.state", payload)

    async def send_approval_decision(
        self,
        *,
        approval_id: str,
        interaction_id: str,
        nonce_token: str,
        decision: str = "approve",
        source: str = "touch_screen",
        decided_at_ms: int | None = None,
        selected_option_index: int | None = None,
        selected_option_label: str | None = None,
    ) -> dict[str, Any]:
        """回传 approval.decision，严格使用 approve/deny/timeout/cancelled 枚举。"""
        ts_ms = int(time.time() * 1000) if decided_at_ms is None else decided_at_ms
        payload: dict[str, Any] = {
            "approval_id": approval_id,
            "interaction_id": interaction_id,
            "nonce_token": nonce_token,
            "decision": decision,
            "source": source,
            "decided_at_ms": ts_ms,
        }
        if selected_option_index is not None:
            payload["selected_option_index"] = selected_option_index
        if selected_option_label is not None:
            payload["selected_option_label"] = selected_option_label
        return await self.send_envelope("approval.decision", payload)

    async def send_device_result(
        self,
        invoke_id: str,
        *,
        ok: bool = True,
        payload: Mapping[str, Any] | None = None,
        error: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"invoke_id": invoke_id, "ok": ok}
        if ok:
            body["payload"] = dict(payload) if payload is not None else {}
        else:
            body["error"] = dict(error) if error is not None else {
                "code": "DEVICE_ERROR",
                "message": "执行失败",
            }
        return await self.send_envelope("device.result", body)

    # ---- 纯自主 4 种富终端扩展原语快捷方法 ----

    async def request_bot_list(self) -> dict[str, Any]:
        """发送 bot.list 扩展请求，获取中枢当前可用个人智能体清单。"""
        return await self.send_envelope("bot.list", {"direction": "request"})

    async def open_voice_session(
        self,
        session_id: str,
        *,
        bot_id: str | None = None,
        codec: str = "opus",
        sample_rate: int = 24000,
        frame_ms: int = 20,
    ) -> dict[str, Any]:
        """发送 voice.session(open) 请求开启全双工实时语音快通道。"""
        payload: dict[str, Any] = {
            "session_id": session_id,
            "action": "open",
            "codec": codec,
            "sample_rate": sample_rate,
            "frame_ms": frame_ms,
        }
        if bot_id is not None:
            payload["bot_id"] = bot_id
        return await self.send_envelope("voice.session", payload)

    async def barge_in_voice_session(self, session_id: str) -> dict[str, Any]:
        """发送 voice.session(barge_in) 请求打断当前语音播报或对话。"""
        return await self.send_envelope(
            "voice.session",
            {"session_id": session_id, "action": "barge_in"},
        )

    async def close_voice_session(self, session_id: str) -> dict[str, Any]:
        """发送 voice.session(close) 请求关闭实时语音会话。"""
        return await self.send_envelope(
            "voice.session",
            {"session_id": session_id, "action": "close"},
        )

    async def open_tunnel(
        self,
        tunnel_id: str,
        *,
        mtu: int = 1400,
    ) -> dict[str, Any]:
        """发送 tunnel.frame(open) 请求建立三层局域网隧道。"""
        return await self.send_envelope(
            "tunnel.frame",
            {"tunnel_id": tunnel_id, "kind": "open", "mtu": mtu},
        )

    async def send_tunnel_batch(
        self,
        tunnel_id: str,
        raw_batch: bytes,
    ) -> dict[str, Any]:
        """发送 tunnel.frame(batch) 上行批处理 IPv4 数据包帧。"""
        return await self.send_envelope(
            "tunnel.frame",
            {
                "tunnel_id": tunnel_id,
                "kind": "batch",
                "batch_b64": base64.b64encode(raw_batch).decode("ascii"),
            },
        )

    async def send_tunnel_keepalive(self, tunnel_id: str) -> dict[str, Any]:
        """发送 tunnel.frame(keepalive) 隧道保活帧。"""
        return await self.send_envelope(
            "tunnel.frame",
            {"tunnel_id": tunnel_id, "kind": "keepalive"},
        )

    async def close_tunnel(
        self,
        tunnel_id: str,
        *,
        reason: str = "client_closed",
    ) -> dict[str, Any]:
        """发送 tunnel.frame(close) 关闭三层局域网隧道会话。"""
        return await self.send_envelope(
            "tunnel.frame",
            {"tunnel_id": tunnel_id, "kind": "close", "reason": reason},
        )

    async def send_device_error(
        self,
        *,
        category: str,
        code: str,
        message: str,
        reboot_count: int = 0,
    ) -> dict[str, Any]:
        """发送 device.error 结构化设备故障与异常上报。"""
        return await self.send_envelope(
            "device.error",
            {
                "category": category,
                "code": code,
                "message": message,
                "reboot_count": reboot_count,
            },
        )

    async def send_audio_frame(
        self,
        payload: bytes,
        *,
        codec: str | int = "opus",
        sample_rate_hz: int = 16000,
        channels: int = 1,
        frame_ms: int = 20,
        seq: int = 0,
        timestamp_ms: int = 0,
        end_of_stream: bool = False,
        offline_replay: bool = False,
        reserved_bits: int = 0,
    ) -> bytes:
        frame = pack_audio_frame(
            payload,
            codec=codec,
            sample_rate_hz=sample_rate_hz,
            channels=channels,
            frame_ms=frame_ms,
            seq=seq,
            timestamp_ms=timestamp_ms,
            end_of_stream=end_of_stream,
            offline_replay=offline_replay,
            reserved_bits=reserved_bits,
        )
        await self._require_ws().send(frame)
        return frame

    async def send_audio_stream(
        self,
        audio_bytes: bytes,
        *,
        chunk_size: int = 1024,
        codec: str = "opus",
        sample_rate_hz: int = 16000,
        channels: int = 1,
        frame_ms: int = 20,
        offline_replay: bool = False,
        start_seq: int = 0,
    ) -> int:
        """将较长音频按指定单片上限拆分为连续二进制音频帧并发送，返回总帧数。"""
        if chunk_size <= 0 or chunk_size > BBP_MAX_AUDIO_PAYLOAD:
            raise ValueError(f"chunk_size 必须在 1..{BBP_MAX_AUDIO_PAYLOAD} 之间")
        slices = [
            audio_bytes[i : i + chunk_size]
            for i in range(0, max(1, len(audio_bytes)), chunk_size)
        ]
        if not audio_bytes:
            slices = [b""]
        for idx, part in enumerate(slices):
            is_last = idx == len(slices) - 1
            await self.send_audio_frame(
                part,
                codec=codec,
                sample_rate_hz=sample_rate_hz,
                channels=channels,
                frame_ms=frame_ms,
                seq=start_seq + idx,
                timestamp_ms=idx * frame_ms,
                end_of_stream=is_last,
                offline_replay=offline_replay,
            )
        return len(slices)

    async def recv_message(
        self, timeout: float = 5.0, *, strict_audio: bool = True
    ) -> BBPReceivedMessage:
        raw = await asyncio.wait_for(self._require_ws().recv(), timeout=timeout)
        if isinstance(raw, str):
            parsed = json.loads(raw)
            return BBPReceivedMessage(kind="json", envelope=parsed, raw_text=raw)
        raw_bytes = bytes(raw)
        frame = unpack_audio_frame(raw_bytes) if strict_audio else None
        return BBPReceivedMessage(kind="audio", audio=frame, raw_bytes=raw_bytes)

    async def wait_for_type(
        self, target_type: str, *, timeout: float = 5.0
    ) -> dict[str, Any]:
        """持续接收直到匹配指定控制原语 type，返回对应信封。"""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"等待原语 {target_type} 超时")
            msg = await self.recv_message(timeout=remaining, strict_audio=False)
            if msg.kind == "json" and msg.envelope is not None:
                if msg.envelope.get("type") == target_type:
                    return msg.envelope

    async def collect_messages(
        self, *, duration: float = 1.0, max_count: int = 64
    ) -> list[BBPReceivedMessage]:
        items: list[BBPReceivedMessage] = []
        deadline = time.monotonic() + duration
        while len(items) < max_count:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                items.append(await self.recv_message(timeout=remaining, strict_audio=False))
            except TimeoutError:
                break
        return items


# ---- 离线自检入口 ----


def _self_check() -> None:
    """无须中枢运行即可校验 BBP-Lite 信封与 16 字节大端音频头构造。"""
    hdr_bytes = pack_audio_header(
        codec="lc3",
        sample_rate_hz=24000,
        channels=1,
        frame_ms=10,
        payload_len=60,
        seq=12,
        timestamp_ms=120,
        end_of_stream=True,
        offline_replay=True,
    )
    assert len(hdr_bytes) == 16
    parsed = parse_audio_header(hdr_bytes)
    assert parsed.magic == "BB"
    assert parsed.version == 1
    assert parsed.codec == "lc3"
    assert parsed.sample_rate_hz == 24000
    assert parsed.channels == 1
    assert parsed.frame_ms == 10
    assert parsed.end_of_stream is True
    assert parsed.offline_replay is True
    assert parsed.reserved_bits == 0

    full = pack_audio_frame(
        b"\xaa" * 60,
        codec="lc3",
        sample_rate_hz=24000,
        channels=1,
        frame_ms=10,
        seq=12,
        timestamp_ms=120,
        end_of_stream=True,
        offline_replay=True,
    )
    unpacked = unpack_audio_frame(full)
    assert unpacked.payload == b"\xaa" * 60

    # 验证非法保留位被拦截
    bad_hdr = pack_audio_header(reserved_bits=2, payload_len=10)
    try:
        parse_audio_header(bad_hdr)
        raise AssertionError("非零保留位未被拦截")
    except BBPLiteProtocolError:
        pass

    env = build_envelope(
        "approval.decision",
        {
            "approval_id": str(uuid.uuid4()),
            "interaction_id": str(uuid.uuid4()),
            "nonce_token": "n" * 32,
            "decision": "deny",
            "source": "touch_screen",
            "decided_at_ms": 1796335210000,
        },
        seq=1,
    )
    assert env["version"] == "1.0"
    assert env["payload"]["decision"] == "deny"


if __name__ == "__main__":
    _self_check()
