"""北桥引擎五：IM 通用免穿透长连网关（Telegram / Slack / Discord / 飞书 / 钉钉 / Satori）。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx

from botbod_hub.core.models import (
    AdapterError,
    AdapterErrorCode,
    DispatchAck,
    DispatchTaskStatus,
    HealthState,
    HealthStatus,
    OutboundEvent,
    TaskDoneFinalState,
    TerminalState,
    TurnContext,
    TurnModality,
)
from botbod_hub.northbridge.drivers.base import (
    NorthbridgeDriverBase,
    is_loopback_url,
    validate_http_url,
    validate_turn_context,
)

SUPPORTED_IM_PROVIDERS = frozenset(
    {
        "telegram_polling",
        "slack_socket",
        "discord_gateway",
        "feishu_ws",
        "dingtalk_stream",
        "satori",
    }
)
_MAX_SEEN_IDS = 2048
_TERMINAL_STATES = frozenset({"completed", "cancelled", "error"})


def _http_to_ws_url(base_url: str, path: str) -> str:
    """将 http(s) 基地址转换为对应 ws(s) 路径。"""
    parsed = urlsplit(base_url.strip().rstrip("/"))
    ws_scheme = "wss" if parsed.scheme.lower() == "https" else "ws"
    clean_path = f"{parsed.path.rstrip('/')}/{path.lstrip('/')}"
    return urlunsplit((ws_scheme, parsed.netloc, clean_path, "", ""))


def _encode_varint(value: int) -> bytes:
    """将无符号整数编码为标准 Protobuf Base-128 Varint。"""
    v = int(value) & 0xFFFFFFFFFFFFFFFF
    out = bytearray()
    while True:
        byte = v & 0x7F
        v >>= 7
        if v:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            break
    return bytes(out)


def _decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
    """从指定偏移解析标准 Protobuf Varint，返回 (数值, 新偏移)。"""
    result = 0
    shift = 0
    n = len(buf)
    while pos < n and shift < 70:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
    raise ValueError("非法的 Protobuf varint 编码")


def _encode_pb_bytes(field_no: int, data: bytes) -> bytes:
    return _encode_varint((field_no << 3) | 2) + _encode_varint(len(data)) + data


def _encode_pb_varint(field_no: int, value: int) -> bytes:
    return _encode_varint((field_no << 3) | 0) + _encode_varint(value)


def decode_feishu_pb_frame(raw: bytes) -> dict[str, Any]:
    """零依赖解码飞书开放平台 WebSocket 长连二进制 pbbp2.Frame 帧。"""
    pos = 0
    n = len(raw)
    seq_id = 0
    log_id = 0
    service = 0
    method = 0
    headers: dict[str, str] = {}
    payload_encoding = ""
    payload_type = ""
    payload = b""
    log_id_new = ""

    while pos < n:
        tag, pos = _decode_varint(raw, pos)
        field_no = tag >> 3
        wire_type = tag & 0x7
        if wire_type == 0:
            val, pos = _decode_varint(raw, pos)
            if field_no == 1:
                seq_id = val
            elif field_no == 2:
                log_id = val
            elif field_no == 3:
                service = val
            elif field_no == 4:
                method = val
        elif wire_type == 2:
            length, pos = _decode_varint(raw, pos)
            end = pos + length
            if end > n:
                raise ValueError("飞书 Protobuf 帧长度越界")
            chunk = raw[pos:end]
            pos = end
            if field_no == 5:
                # Header 子消息：{1: key(string), 2: value(string)}
                h_pos = 0
                h_key = ""
                h_val = ""
                while h_pos < len(chunk):
                    h_tag, h_pos = _decode_varint(chunk, h_pos)
                    h_fn = h_tag >> 3
                    h_wt = h_tag & 0x7
                    if h_wt == 2:
                        h_len, h_pos = _decode_varint(chunk, h_pos)
                        h_chunk = chunk[h_pos : h_pos + h_len]
                        h_pos += h_len
                        if h_fn == 1:
                            h_key = h_chunk.decode("utf-8", errors="replace")
                        elif h_fn == 2:
                            h_val = h_chunk.decode("utf-8", errors="replace")
                    elif h_wt == 0:
                        _, h_pos = _decode_varint(chunk, h_pos)
                    else:
                        break
                if h_key:
                    headers[h_key] = h_val
            elif field_no == 6:
                payload_encoding = chunk.decode("utf-8", errors="replace")
            elif field_no == 7:
                payload_type = chunk.decode("utf-8", errors="replace")
            elif field_no == 8:
                payload = chunk
            elif field_no == 9:
                log_id_new = chunk.decode("utf-8", errors="replace")
        elif wire_type == 1:
            pos += 8
        elif wire_type == 5:
            pos += 4
        else:
            raise ValueError(f"不支持的 Protobuf wire_type: {wire_type}")

    return {
        "seq_id": seq_id,
        "log_id": log_id,
        "service": service,
        "method": method,
        "headers": headers,
        "payload_encoding": payload_encoding,
        "payload_type": payload_type,
        "payload": payload,
        "log_id_new": log_id_new,
    }


def encode_feishu_pb_frame(
    *,
    seq_id: int = 0,
    log_id: int = 0,
    service: int = 0,
    method: int = 0,
    headers: Mapping[str, str] | None = None,
    payload: bytes = b"",
    payload_encoding: str = "",
    payload_type: str = "",
    log_id_new: str = "",
) -> bytes:
    """零依赖编码飞书开放平台 WebSocket 长连二进制 pbbp2.Frame 帧。"""
    parts: list[bytes] = []
    if seq_id:
        parts.append(_encode_pb_varint(1, seq_id))
    if log_id:
        parts.append(_encode_pb_varint(2, log_id))
    if service:
        parts.append(_encode_pb_varint(3, service))
    if method:
        parts.append(_encode_pb_varint(4, method))
    for k, v in (headers or {}).items():
        h_body = _encode_pb_bytes(1, str(k).encode("utf-8")) + _encode_pb_bytes(
            2, str(v).encode("utf-8")
        )
        parts.append(_encode_pb_bytes(5, h_body))
    if payload_encoding:
        parts.append(_encode_pb_bytes(6, payload_encoding.encode("utf-8")))
    if payload_type:
        parts.append(_encode_pb_bytes(7, payload_type.encode("utf-8")))
    if payload:
        parts.append(_encode_pb_bytes(8, payload))
    if log_id_new:
        parts.append(_encode_pb_bytes(9, log_id_new.encode("utf-8")))
    return b"".join(parts)


def _extract_feishu_text_content(raw_content: Any) -> str:
    """解析飞书消息 content 字段（常见为 JSON 字符串 {"text": "..."}）。"""
    if isinstance(raw_content, Mapping):
        return str(raw_content.get("text") or "").strip()
    if isinstance(raw_content, str):
        text = raw_content.strip()
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, Mapping) and isinstance(parsed.get("text"), str):
                    return parsed["text"].strip()
            except ValueError:
                pass
        return text
    return ""


class ImGatewayDriver(NorthbridgeDriverBase):
    """六大免公网穿透 IM 出站长连统一驱动，将各聊天软件机器人归一为标准对话事件。"""

    def __init__(
        self,
        *,
        bot_id: str,
        config: Mapping[str, Any] | None = None,
        http_client: httpx.AsyncClient | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
        ws_connector: Callable[[str], Any] | None = None,
    ) -> None:
        cfg = dict(config or {})
        provider = str(cfg.get("provider") or "telegram_polling").strip().lower()
        if provider not in SUPPORTED_IM_PROVIDERS:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                f"不支持的 IM 免穿透通道类型：{provider}",
                retryable=False,
            )

        secret_candidates = [
            str(cfg.get(k) or "")
            for k in (
                "telegram_bot_token",
                "slack_bot_token",
                "slack_app_token",
                "discord_bot_token",
                "feishu_app_secret",
                "dingtalk_client_secret",
                "dingtalk_webhook_url",
                "satori_token",
                "api_key",
                "token",
            )
        ]
        super().__init__(bot_id=bot_id, secrets_to_mask=secret_candidates)

        self._provider: str = provider
        self._cfg: dict[str, Any] = {
            k: (v.strip() if isinstance(v, str) else v) for k, v in cfg.items() if v is not None
        }
        self._timeout_s: float = float(self._cfg.get("timeout_s") or 15.0)
        self._auto_start_listener: bool = bool(self._cfg.get("auto_start_listener", True))
        self._message_prefix: str = str(self._cfg.get("message_prefix") or "").strip()

        base_hint = self._primary_api_base()
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            transport=http_transport,
            timeout=max(self._timeout_s, 25.0),
            trust_env=not is_loopback_url(base_hint),
        )
        self._ws_connector = ws_connector

        # 各平台防回声、游标与令牌缓存
        self._sent_ids: OrderedDict[str, float] = OrderedDict()
        self._tg_offset: int | None = None
        self._latest_context: dict[str, str] = {}
        self._listener_task: asyncio.Task[None] | None = None
        self._feishu_token_cache: tuple[str, float] = ("", 0.0)
        self._dingtalk_token_cache: tuple[str, float] = ("", 0.0)
        self._dingtalk_session_webhook: tuple[str, float] = ("", 0.0)
        self._discord_self_user_id: str = str(self._cfg.get("discord_bot_user_id") or "").strip()
        self._discord_last_seq: int | None = None
        self._satori_self_id: str = str(self._cfg.get("satori_self_id") or "").strip()
        self._satori_platform: str = str(self._cfg.get("satori_platform") or "").strip()

    @property
    def provider(self) -> str:
        return self._provider

    def _primary_api_base(self) -> str:
        if self._provider == "telegram_polling":
            return str(self._cfg.get("telegram_api_base") or "https://api.telegram.org").rstrip("/")
        if self._provider == "slack_socket":
            return str(self._cfg.get("slack_api_base") or "https://slack.com/api").rstrip("/")
        if self._provider == "discord_gateway":
            return str(self._cfg.get("discord_api_base") or "https://discord.com/api/v10").rstrip(
                "/"
            )
        if self._provider == "feishu_ws":
            return str(self._cfg.get("feishu_api_base") or "https://open.feishu.cn").rstrip("/")
        if self._provider == "dingtalk_stream":
            return str(self._cfg.get("dingtalk_api_base") or "https://api.dingtalk.com").rstrip("/")
        return str(
            self._cfg.get("satori_base_url") or self._cfg.get("base_url") or "http://127.0.0.1:5140"
        ).rstrip("/")

    def is_configured(self) -> bool:
        p = self._provider
        if p == "telegram_polling":
            return bool(self._cfg.get("telegram_bot_token") and self._cfg.get("telegram_chat_id"))
        if p == "slack_socket":
            return bool(
                self._cfg.get("slack_bot_token")
                and self._cfg.get("slack_app_token")
                and self._cfg.get("slack_channel_id")
            )
        if p == "discord_gateway":
            return bool(self._cfg.get("discord_bot_token") and self._cfg.get("discord_channel_id"))
        if p == "feishu_ws":
            return bool(
                self._cfg.get("feishu_app_id")
                and self._cfg.get("feishu_app_secret")
                and self._cfg.get("feishu_chat_id")
            )
        if p == "dingtalk_stream":
            return bool(
                self._cfg.get("dingtalk_client_id") and self._cfg.get("dingtalk_client_secret")
            )
        if p == "satori":
            return bool(
                (self._cfg.get("satori_base_url") or self._cfg.get("base_url"))
                and self._cfg.get("satori_channel_id")
            )
        return False

    def _record_sent_id(self, msg_id: str) -> None:
        clean = msg_id.strip()
        if not clean:
            return
        self._sent_ids[clean] = time.time()
        while len(self._sent_ids) > _MAX_SEEN_IDS:
            self._sent_ids.popitem(last=False)

    def _format_outgoing_text(self, text: str) -> str:
        return f"{self._message_prefix} {text}".strip() if self._message_prefix else text

    async def _resolve_reply_target(self) -> tuple[str | None, str | None, str]:
        async with self._tasks_lock:
            # 按先进先出（FIFO）匹配最早尚未完结的任务，避免多轮并发发问时回复张冠李戴
            for tid, info in self._tasks.items():
                if info.get("status") not in _TERMINAL_STATES:
                    info["status"] = "completed"
                    return (
                        tid,
                        info.get("node_id"),
                        str(info.get("session_id") or f"im-{self.bot_id}"),
                    )
            return (
                None,
                self._latest_context.get("node_id") or None,
                self._latest_context.get("session_id") or f"im-{self.bot_id}",
            )

    async def _emit_inbound_reply(self, text: str) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        task_id, node_id, session_id = await self._resolve_reply_target()
        await self._emit(
            OutboundEvent.text_delta(
                bot_id=self.bot_id,
                session_id=session_id,
                text=clean,
                final=True,
                task_id=task_id,
                node_id=node_id,
            )
        )
        await self._emit(
            OutboundEvent.task_done(
                bot_id=self.bot_id,
                session_id=session_id,
                final_state=TaskDoneFinalState.COMPLETED,
                summary_text=clean[:256],
                task_id=task_id,
                node_id=node_id,
            )
        )

    def _open_ws(self, ws_url: str) -> Any:
        if self._ws_connector is not None:
            return self._ws_connector(ws_url)
        import websockets

        return websockets.connect(ws_url, ping_interval=20, ping_timeout=15)

    # ------------------------------------------------------------------
    # 1. Telegram 长轮询
    # ------------------------------------------------------------------

    def _tg_url(self, method: str) -> str:
        base = self._primary_api_base()
        return f"{base}/bot{self._cfg['telegram_bot_token']}/{method}"

    async def poll_telegram_once(self) -> int:
        params: dict[str, Any] = {
            "timeout": int(self._cfg.get("telegram_poll_timeout_s") or 20),
            "allowed_updates": '["message","channel_post"]',
        }
        if self._tg_offset is not None:
            params["offset"] = self._tg_offset
        resp = await self._client.get(self._tg_url("getUpdates"), params=params)
        if resp.status_code >= 400:
            raise AdapterError(
                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                self.sanitize_text(f"Telegram getUpdates 返回 HTTP {resp.status_code}"),
                upstream_status=resp.status_code,
            )
        data = resp.json()
        if not isinstance(data, Mapping) or not data.get("ok"):
            raise AdapterError(
                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                self.sanitize_text("Telegram getUpdates 返回失败"),
            )
        target_chat = str(self._cfg.get("telegram_chat_id") or "").strip()
        self_uid_prefix = str(self._cfg.get("telegram_bot_token") or "").split(":", 1)[0]
        self_uid = int(self_uid_prefix) if self_uid_prefix.isdigit() else None
        dispatched = 0
        for item in data.get("result") or []:
            if not isinstance(item, Mapping):
                continue
            uid = item.get("update_id")
            if isinstance(uid, int):
                self._tg_offset = uid + 1
            msg = item.get("message") or item.get("channel_post")
            if not isinstance(msg, Mapping):
                continue
            chat = msg.get("chat") or {}
            if target_chat and str(chat.get("id", "")).strip() != target_chat:
                continue
            sender = msg.get("from")
            if (
                self_uid is not None
                and isinstance(sender, Mapping)
                and sender.get("id") == self_uid
            ):
                continue
            msg_id = str(msg.get("message_id") or "")
            if msg_id and msg_id in self._sent_ids:
                continue
            text = str(msg.get("text") or msg.get("caption") or "").strip()
            if text:
                await self._emit_inbound_reply(text)
                dispatched += 1
        return dispatched

    # ------------------------------------------------------------------
    # 2. Slack Socket Mode
    # ------------------------------------------------------------------

    async def process_slack_envelope(
        self, raw_payload: Mapping[str, Any]
    ) -> tuple[dict[str, Any] | None, bool]:
        envelope_id = str(raw_payload.get("envelope_id") or "").strip()
        ack = {"envelope_id": envelope_id} if envelope_id else None
        if str(raw_payload.get("type") or "") != "events_api":
            return ack, False
        payload = raw_payload.get("payload")
        event = payload.get("event") if isinstance(payload, Mapping) else None
        if not isinstance(event, Mapping):
            return ack, False
        if str(event.get("type") or "") not in {"message", "app_mention"}:
            return ack, False
        channel = str(event.get("channel") or "").strip()
        if self._cfg.get("slack_channel_id") and channel != self._cfg["slack_channel_id"]:
            return ack, False
        ts = str(event.get("ts") or "").strip()
        if ts and ts in self._sent_ids:
            return ack, False
        if (
            self._cfg.get("slack_bot_user_id")
            and str(event.get("user") or "") == self._cfg["slack_bot_user_id"]
        ):
            return ack, False
        text = str(event.get("text") or "").strip()
        if not text:
            return ack, False
        await self._emit_inbound_reply(text)
        return ack, True

    async def run_slack_socket_once(self) -> int:
        resp = await self._client.post(
            f"{self._primary_api_base()}/apps.connections.open",
            headers={
                "Authorization": f"Bearer {self._cfg['slack_app_token']}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        data = resp.json()
        if resp.status_code >= 400 or not data.get("ok") or not data.get("url"):
            raise AdapterError(AdapterErrorCode.AUTH_INVALID, "Slack Socket Mode 建连握手失败")
        dispatched = 0
        async with self._open_ws(str(data["url"]).strip()) as ws:
            async for raw in ws:
                if self._closed:
                    break
                text_frame = (
                    raw.decode("utf-8", errors="ignore") if isinstance(raw, bytes) else str(raw)
                )
                try:
                    parsed = json.loads(text_frame)
                except ValueError:
                    continue
                if not isinstance(parsed, Mapping):
                    continue
                ack, emitted = await self.process_slack_envelope(parsed)
                if ack is not None:
                    await ws.send(json.dumps(ack))
                if emitted:
                    dispatched += 1
        return dispatched

    # ------------------------------------------------------------------
    # 3. Discord Gateway（出站 WebSocket 长连，免公网）
    # ------------------------------------------------------------------

    async def process_discord_payload(
        self, frame: Mapping[str, Any]
    ) -> tuple[dict[str, Any] | None, bool]:
        """解析单帧 Discord Gateway 报文，返回 (需回发的控制帧或 None, 是否回流了文本)。"""
        seq = frame.get("s")
        if isinstance(seq, int):
            self._discord_last_seq = seq
        op = frame.get("op")
        data = frame.get("d")
        if op == 10:
            # HELLO -> 立即回复 IDENTIFY (op=2)
            intents = int(
                self._cfg.get("discord_intents") or 37377
            )  # GUILDS|GUILD_MESSAGES|DIRECT_MESSAGES|MESSAGE_CONTENT
            identify = {
                "op": 2,
                "d": {
                    "token": self._cfg.get("discord_bot_token", ""),
                    "intents": intents,
                    "properties": {"os": "linux", "browser": "botbod", "device": "botbod"},
                },
            }
            return identify, False
        if op == 1:
            return {"op": 1, "d": self._discord_last_seq}, False
        if op != 0 or not isinstance(data, Mapping):
            return None, False

        event_type = str(frame.get("t") or "")
        if event_type == "READY":
            user_obj = data.get("user")
            if isinstance(user_obj, Mapping) and user_obj.get("id"):
                self._discord_self_user_id = str(user_obj["id"])
            return None, False
        if event_type != "MESSAGE_CREATE":
            return None, False

        target_channel = str(self._cfg.get("discord_channel_id") or "").strip()
        if target_channel and str(data.get("channel_id") or "").strip() != target_channel:
            return None, False
        msg_id = str(data.get("id") or "").strip()
        if msg_id and msg_id in self._sent_ids:
            return None, False
        author = data.get("author")
        if (
            self._discord_self_user_id
            and isinstance(author, Mapping)
            and str(author.get("id") or "") == self._discord_self_user_id
        ):
            return None, False
        content = str(data.get("content") or "").strip()
        if not content:
            return None, False
        await self._emit_inbound_reply(content)
        return None, True

    async def run_discord_gateway_once(self) -> int:
        resp = await self._client.get(
            f"{self._primary_api_base()}/gateway/bot",
            headers={"Authorization": f"Bot {self._cfg['discord_bot_token']}"},
        )
        if resp.status_code >= 400:
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID
                if resp.status_code in {401, 403}
                else AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                f"Discord gateway/bot 返回 HTTP {resp.status_code}",
                upstream_status=resp.status_code,
            )
        info = resp.json()
        ws_base = str(info.get("url") or "wss://gateway.discord.gg").rstrip("/")
        ws_url = f"{ws_base}/?v=10&encoding=json"
        dispatched = 0
        heartbeat_task: asyncio.Task[None] | None = None

        async def _discord_heartbeat(ws_obj: Any, interval_s: float) -> None:
            try:
                while not self._closed:
                    await asyncio.sleep(interval_s)
                    await ws_obj.send(json.dumps({"op": 1, "d": self._discord_last_seq}))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                pass

        async with self._open_ws(ws_url) as ws:
            try:
                async for raw in ws:
                    if self._closed:
                        break
                    text_frame = (
                        raw.decode("utf-8", errors="ignore")
                        if isinstance(raw, bytes)
                        else str(raw)
                    )
                    try:
                        parsed = json.loads(text_frame)
                    except ValueError:
                        continue
                    if not isinstance(parsed, Mapping):
                        continue
                    if parsed.get("op") == 10 and isinstance(parsed.get("d"), Mapping):
                        hb_ms = parsed["d"].get("heartbeat_interval")
                        if isinstance(hb_ms, (int, float)) and hb_ms > 0:
                            interval_s = max(0.05, float(hb_ms) / 1000.0)
                            if heartbeat_task is not None and not heartbeat_task.done():
                                heartbeat_task.cancel()
                            heartbeat_task = asyncio.create_task(
                                _discord_heartbeat(ws, interval_s)
                            )
                    reply_frame, emitted = await self.process_discord_payload(parsed)
                    if reply_frame is not None:
                        await ws.send(json.dumps(reply_frame))
                    if emitted:
                        dispatched += 1
            finally:
                if heartbeat_task is not None and not heartbeat_task.done():
                    heartbeat_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await heartbeat_task
        return dispatched

    # ------------------------------------------------------------------
    # 4. 飞书 WebSocket 长连（免公网）
    # ------------------------------------------------------------------

    async def _get_feishu_tenant_token(self) -> str:
        cached_tok, expire_at = self._feishu_token_cache
        if cached_tok and time.time() < expire_at - 60:
            return cached_tok
        resp = await self._client.post(
            f"{self._primary_api_base()}/open-apis/auth/v3/tenant_access_token/internal",
            json={
                "app_id": self._cfg["feishu_app_id"],
                "app_secret": self._cfg["feishu_app_secret"],
            },
        )
        data = resp.json()
        if (
            resp.status_code >= 400
            or data.get("code", 0) != 0
            or not data.get("tenant_access_token")
        ):
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID,
                self.sanitize_text(
                    f"获取飞书 tenant_access_token 失败: {data.get('msg') or resp.status_code}"
                ),
                upstream_status=resp.status_code,
            )
        token = str(data["tenant_access_token"])
        ttl = int(data.get("expire") or 7200)
        self._feishu_token_cache = (token, time.time() + ttl)
        self.register_secrets([token])
        return token

    async def process_feishu_ws_frame(
        self, frame: Mapping[str, Any]
    ) -> tuple[dict[str, Any] | None, bool]:
        """解析飞书 WebSocket 长连入站事件帧，返回 (ACK 帧或 None, 是否回流文本)。"""
        header = frame.get("header") if isinstance(frame.get("header"), Mapping) else {}
        event_type = str(header.get("event_type") or frame.get("event_type") or "")
        event_id = str(header.get("event_id") or frame.get("message_id") or "")
        ack = {"code": 200, "event_id": event_id} if event_id else None

        if event_type and event_type != "im.message.receive_v1":
            return ack, False

        event_obj = frame.get("event") if isinstance(frame.get("event"), Mapping) else frame
        msg_obj = (
            event_obj.get("message") if isinstance(event_obj.get("message"), Mapping) else event_obj
        )
        if not isinstance(msg_obj, Mapping):
            return ack, False

        target_chat = str(self._cfg.get("feishu_chat_id") or "").strip()
        chat_id = str(msg_obj.get("chat_id") or "").strip()
        if target_chat and chat_id and chat_id != target_chat:
            return ack, False

        msg_id = str(msg_obj.get("message_id") or "").strip()
        if msg_id and msg_id in self._sent_ids:
            return ack, False

        sender = event_obj.get("sender") if isinstance(event_obj.get("sender"), Mapping) else {}
        if str(sender.get("sender_type") or "").lower() == "app":
            return ack, False

        text = _extract_feishu_text_content(msg_obj.get("content"))
        if not text:
            return ack, False
        await self._emit_inbound_reply(text)
        return ack, True

    async def run_feishu_ws_once(self) -> int:
        resp = await self._client.post(
            f"{self._primary_api_base()}/callback/ws/endpoint",
            json={
                "AppID": self._cfg["feishu_app_id"],
                "AppSecret": self._cfg["feishu_app_secret"],
            },
        )
        data = resp.json()
        ws_url = str(
            (data.get("data") or {}).get("URL")
            if isinstance(data.get("data"), Mapping)
            else data.get("url") or ""
        ).strip()
        if resp.status_code >= 400 or not ws_url:
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID,
                "飞书 WebSocket 长连端点协商失败，请检查 AppID / AppSecret 与事件订阅长连接开关",
                upstream_status=resp.status_code,
            )
        dispatched = 0
        async with self._open_ws(ws_url) as ws:
            async for raw in ws:
                if self._closed:
                    break
                # 同时兼容飞书官方二进制 pbbp2.Frame Protobuf 帧与文本 JSON 帧
                if isinstance(raw, (bytes, bytearray)) and raw and raw[0] != ord("{"):
                    try:
                        pb = decode_feishu_pb_frame(bytes(raw))
                    except ValueError:
                        continue
                    pb_headers = dict(pb["headers"])
                    msg_type = str(pb_headers.get("type") or "").lower()
                    if pb["method"] == 0 or msg_type == "ping":
                        pong_headers = {**pb_headers, "type": "pong"}
                        pong = encode_feishu_pb_frame(
                            seq_id=pb["seq_id"],
                            log_id=pb["log_id"],
                            service=pb["service"],
                            method=0,
                            headers=pong_headers,
                            payload=pb["payload"],
                        )
                        await ws.send(pong)
                        continue
                    event_bytes = pb["payload"]
                    try:
                        parsed_pb = json.loads(event_bytes.decode("utf-8", errors="replace"))
                    except ValueError:
                        parsed_pb = None
                    if isinstance(parsed_pb, Mapping):
                        _ack, emitted = await self.process_feishu_ws_frame(parsed_pb)
                        if emitted:
                            dispatched += 1
                    resp_payload = json.dumps({"code": 200}).encode("utf-8")
                    pb_ack = encode_feishu_pb_frame(
                        seq_id=pb["seq_id"],
                        log_id=pb["log_id"],
                        service=pb["service"],
                        method=pb["method"],
                        headers={**pb_headers, "biz_rt": "0"},
                        payload=resp_payload,
                        log_id_new=pb["log_id_new"],
                    )
                    await ws.send(pb_ack)
                    continue

                text_frame = (
                    raw.decode("utf-8", errors="ignore") if isinstance(raw, bytes) else str(raw)
                )
                try:
                    parsed = json.loads(text_frame)
                except ValueError:
                    continue
                if not isinstance(parsed, Mapping):
                    continue
                ack, emitted = await self.process_feishu_ws_frame(parsed)
                if ack is not None:
                    await ws.send(json.dumps(ack))
                if emitted:
                    dispatched += 1
        return dispatched

    # ------------------------------------------------------------------
    # 5. 钉钉 Stream 模式（免公网出站长连）
    # ------------------------------------------------------------------

    async def _get_dingtalk_token(self) -> str:
        cached_tok, expire_at = self._dingtalk_token_cache
        if cached_tok and time.time() < expire_at - 60:
            return cached_tok
        resp = await self._client.post(
            f"{self._primary_api_base()}/v1.0/oauth2/accessToken",
            json={
                "appKey": self._cfg["dingtalk_client_id"],
                "appSecret": self._cfg["dingtalk_client_secret"],
            },
        )
        data = resp.json()
        token = str(data.get("accessToken") or "").strip()
        if resp.status_code >= 400 or not token:
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID,
                "获取钉钉 OAuth accessToken 失败，请核对 Client ID / Client Secret",
                upstream_status=resp.status_code,
            )
        ttl = int(data.get("expireIn") or 7200)
        self._dingtalk_token_cache = (token, time.time() + ttl)
        self.register_secrets([token])
        return token

    async def process_dingtalk_stream_frame(
        self, frame: Mapping[str, Any]
    ) -> tuple[dict[str, Any] | None, bool]:
        """解析钉钉 Stream 模式入站消息帧并构造必填 ACK。"""
        headers = frame.get("headers") if isinstance(frame.get("headers"), Mapping) else {}
        message_id = str(headers.get("messageId") or "").strip()
        frame_type = str(frame.get("type") or "").upper()
        ack = (
            {
                "code": 200,
                "headers": {"contentType": "application/json", "messageId": message_id},
                "message": "OK",
                "data": "{}",
            }
            if message_id
            else None
        )
        if frame_type == "SYSTEM":
            # 心跳 PING 等系统帧只需原样 ACK
            return ack, False

        raw_data = frame.get("data")
        payload: Any = raw_data
        if isinstance(raw_data, str) and raw_data.strip():
            try:
                payload = json.loads(raw_data)
            except ValueError:
                payload = {"text": {"content": raw_data}}
        if not isinstance(payload, Mapping):
            return ack, False

        # 缓存钉钉 Stream 下发的 sessionWebhook 与 conversationId，便于免配置群 ID 也能实时回发
        sess_wh = str(payload.get("sessionWebhook") or "").strip()
        if sess_wh.startswith(("http://", "https://")):
            exp_ms = payload.get("sessionWebhookExpiredTime")
            exp_s = (
                float(exp_ms) / 1000.0
                if isinstance(exp_ms, (int, float)) and exp_ms > 0
                else (time.time() + 1800.0)
            )
            self._dingtalk_session_webhook = (sess_wh, exp_s)
            self.register_secrets([sess_wh])
        if not self._cfg.get("dingtalk_open_conversation_id") and payload.get("conversationId"):
            self._cfg["dingtalk_open_conversation_id"] = str(payload["conversationId"]).strip()

        text_obj = payload.get("text")
        text = (
            str(text_obj.get("content") or "").strip()
            if isinstance(text_obj, Mapping)
            else str(payload.get("content") or payload.get("text") or "").strip()
        )
        if not text:
            return ack, False
        await self._emit_inbound_reply(text)
        return ack, True

    async def run_dingtalk_stream_once(self) -> int:
        resp = await self._client.post(
            f"{self._primary_api_base()}/v1.0/gateway/connections/open",
            json={
                "clientId": self._cfg["dingtalk_client_id"],
                "clientSecret": self._cfg["dingtalk_client_secret"],
                "subscriptions": [{"type": "CALLBACK", "topic": "/v1.0/im/bot/messages/get"}],
                "ua": "botbod-hub/0.1.0",
            },
        )
        data = resp.json()
        endpoint = str(data.get("endpoint") or "").strip()
        ticket = str(data.get("ticket") or "").strip()
        if resp.status_code >= 400 or not endpoint or not ticket:
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID,
                "钉钉 Stream 通道建连失败，请检查凭据与 Stream 机器人权限",
                upstream_status=resp.status_code,
            )
        ws_url = f"{endpoint}?{urlencode({'ticket': ticket})}"
        dispatched = 0
        async with self._open_ws(ws_url) as ws:
            async for raw in ws:
                if self._closed:
                    break
                text_frame = (
                    raw.decode("utf-8", errors="ignore") if isinstance(raw, bytes) else str(raw)
                )
                try:
                    parsed = json.loads(text_frame)
                except ValueError:
                    continue
                if not isinstance(parsed, Mapping):
                    continue
                ack, emitted = await self.process_dingtalk_stream_frame(parsed)
                if ack is not None:
                    await ws.send(json.dumps(ack))
                if emitted:
                    dispatched += 1
        return dispatched

    # ------------------------------------------------------------------
    # 6. Satori v1 通用开放 IM 协议客户端（QQ / 微信 / 企微 / Matrix 等）
    # ------------------------------------------------------------------

    async def process_satori_frame(self, frame: Mapping[str, Any]) -> bool:
        """处理 Satori v1 事件信令（op=4 READY / op=0 EVENT）。"""
        op = frame.get("op")
        body = frame.get("body") if isinstance(frame.get("body"), Mapping) else {}
        if op == 4:
            # READY：自动捕获自身 login 信息用于发消息与防回声
            logins = body.get("logins")
            if isinstance(logins, list) and logins and isinstance(logins[0], Mapping):
                first = logins[0]
                if not self._satori_self_id and first.get("self_id"):
                    self._satori_self_id = str(first["self_id"])
                if not self._satori_platform and first.get("platform"):
                    self._satori_platform = str(first["platform"])
            return False

        if op != 0:
            return False
        if str(body.get("type") or "") != "message-created":
            return False

        target_channel = str(self._cfg.get("satori_channel_id") or "").strip()
        channel = body.get("channel") if isinstance(body.get("channel"), Mapping) else {}
        if target_channel and str(channel.get("id") or "").strip() != target_channel:
            return False

        msg = body.get("message") if isinstance(body.get("message"), Mapping) else {}
        msg_id = str(msg.get("id") or "").strip()
        if msg_id and msg_id in self._sent_ids:
            return False

        user = body.get("user") if isinstance(body.get("user"), Mapping) else {}
        if self._satori_self_id and str(user.get("id") or "") == self._satori_self_id:
            return False

        content = str(msg.get("content") or "").strip()
        if not content:
            return False
        await self._emit_inbound_reply(content)
        return True

    async def run_satori_ws_once(self) -> int:
        base = validate_http_url(self._primary_api_base(), field_name="satori_base_url")
        ws_url = _http_to_ws_url(base, "/v1/events")
        dispatched = 0
        ping_interval_s = max(0.05, float(self._cfg.get("satori_ping_interval_s") or 10.0))

        async def _satori_ping_loop(ws_obj: Any) -> None:
            try:
                while not self._closed:
                    await asyncio.sleep(ping_interval_s)
                    await ws_obj.send(json.dumps({"op": 1}))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                pass

        async with self._open_ws(ws_url) as ws:
            # Satori IDENTIFY (op=3)
            identify_body: dict[str, Any] = {}
            if self._cfg.get("satori_token"):
                identify_body["token"] = self._cfg["satori_token"]
            await ws.send(json.dumps({"op": 3, "body": identify_body}))
            ping_task = asyncio.create_task(_satori_ping_loop(ws))
            try:
                async for raw in ws:
                    if self._closed:
                        break
                    text_frame = (
                        raw.decode("utf-8", errors="ignore")
                        if isinstance(raw, bytes)
                        else str(raw)
                    )
                    try:
                        parsed = json.loads(text_frame)
                    except ValueError:
                        continue
                    if not isinstance(parsed, Mapping):
                        continue
                    if await self.process_satori_frame(parsed):
                        dispatched += 1
            finally:
                if not ping_task.done():
                    ping_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await ping_task
        return dispatched

    # ------------------------------------------------------------------
    # 后台长连循环编排
    # ------------------------------------------------------------------

    async def _listener_loop(self) -> None:
        backoff = 1.0
        while not self._closed:
            try:
                if self._provider == "telegram_polling":
                    await self.poll_telegram_once()
                elif self._provider == "slack_socket":
                    await self.run_slack_socket_once()
                elif self._provider == "discord_gateway":
                    await self.run_discord_gateway_once()
                elif self._provider == "feishu_ws":
                    await self.run_feishu_ws_once()
                elif self._provider == "dingtalk_stream":
                    await self.run_dingtalk_stream_once()
                elif self._provider == "satori":
                    await self.run_satori_ws_once()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 20.0)

    def _ensure_listener_started(self) -> None:
        if self._closed or not self._auto_start_listener or not self.is_configured():
            return
        if self._listener_task is not None and not self._listener_task.done():
            return
        self._listener_task = asyncio.create_task(
            self._listener_loop(),
            name=f"botbod-im-gw-{self.bot_id}",
        )

    # ------------------------------------------------------------------
    # Adapter-ABI/1.0 标准接口
    # ------------------------------------------------------------------

    async def health_check(self) -> HealthStatus:
        start = time.monotonic()
        if not self.is_configured():
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=0.0,
                detail=f"IM 免穿透通道（{self._provider}）尚未填写完整必填凭据",
            )
        try:
            if self._provider == "telegram_polling":
                resp = await self._client.get(self._tg_url("getMe"))
                data = resp.json() if resp.status_code == 200 else {}
                ok = resp.status_code == 200 and bool(data.get("ok"))
                detail = (
                    f"Telegram 长轮询就绪（@{data.get('result', {}).get('username', 'bot')}）"
                    if ok
                    else f"Telegram 探活失败 HTTP {resp.status_code}"
                )
            elif self._provider == "slack_socket":
                resp = await self._client.post(
                    f"{self._primary_api_base()}/auth.test",
                    headers={"Authorization": f"Bearer {self._cfg['slack_bot_token']}"},
                )
                data = resp.json() if resp.status_code == 200 else {}
                ok = resp.status_code == 200 and bool(data.get("ok"))
                detail = (
                    "Slack Socket Mode 凭据校验通过"
                    if ok
                    else f"Slack 探活失败 HTTP {resp.status_code}"
                )
            elif self._provider == "discord_gateway":
                resp = await self._client.get(
                    f"{self._primary_api_base()}/users/@me",
                    headers={"Authorization": f"Bot {self._cfg['discord_bot_token']}"},
                )
                data = resp.json() if resp.status_code == 200 else {}
                ok = resp.status_code == 200 and bool(data.get("id"))
                if ok:
                    self._discord_self_user_id = str(data["id"])
                detail = (
                    f"Discord Gateway 凭据就绪（{data.get('username', 'bot')}）"
                    if ok
                    else f"Discord 校验失败 HTTP {resp.status_code}"
                )
            elif self._provider == "feishu_ws":
                await self._get_feishu_tenant_token()
                ok = True
                detail = "飞书开放平台应用凭据校验通过（支持免穿透 WebSocket 长连）"
            elif self._provider == "dingtalk_stream":
                await self._get_dingtalk_token()
                ok = True
                detail = "钉钉 Stream 模式应用凭据校验通过"
            else:
                # satori
                base = validate_http_url(self._primary_api_base(), field_name="satori_base_url")
                headers: dict[str, str] = {"Content-Type": "application/json"}
                if self._cfg.get("satori_token"):
                    headers["Authorization"] = f"Bearer {self._cfg['satori_token']}"
                resp = await self._client.post(f"{base}/v1/login.get", headers=headers, json={})
                ok = resp.status_code < 400
                detail = (
                    f"Satori 统一 IM 网关连通正常（HTTP {resp.status_code}）"
                    if ok
                    else f"Satori 探活返回 HTTP {resp.status_code}"
                )

            return HealthStatus(
                healthy=ok,
                status=HealthState.OK if ok else HealthState.UNAVAILABLE,
                latency_ms=(time.monotonic() - start) * 1000.0,
                detail=detail,
            )
        except Exception as exc:  # noqa: BLE001
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=(time.monotonic() - start) * 1000.0,
                detail=f"IM 通道探活异常：{self.sanitize_text(str(exc))}",
            )

    async def dispatch_turn(self, turn_ctx: TurnContext | Mapping[str, Any]) -> DispatchAck:
        if not self.is_configured():
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID,
                f"IM 免穿透通道（{self._provider}）尚未配置完整凭据",
                retryable=False,
            )
        ctx = validate_turn_context(turn_ctx)
        raw_text = (ctx.text or "").strip()
        if ctx.modality == TurnModality.TEXT and not raw_text:
            raise AdapterError(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "文本轮次内容不能为空",
                retryable=False,
            )
        outbound_text = self._format_outgoing_text(raw_text)
        task_id = f"imgw-{uuid.uuid4().hex[:14]}"
        accepted_at_ms = int(time.time() * 1000)

        try:
            if self._provider == "telegram_polling":
                resp = await self._client.post(
                    self._tg_url("sendMessage"),
                    json={"chat_id": self._cfg["telegram_chat_id"], "text": outbound_text},
                )
                body = resp.json()
                if resp.status_code >= 400 or not body.get("ok"):
                    raise AdapterError(
                        AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                        f"Telegram sendMessage 失败 (HTTP {resp.status_code})",
                        upstream_status=resp.status_code,
                    )
                sent_id = (body.get("result") or {}).get("message_id")
                if sent_id is not None:
                    self._record_sent_id(str(sent_id))

            elif self._provider == "slack_socket":
                payload: dict[str, Any] = {
                    "channel": self._cfg["slack_channel_id"],
                    "text": outbound_text,
                }
                if self._cfg.get("slack_thread_ts"):
                    payload["thread_ts"] = self._cfg["slack_thread_ts"]
                resp = await self._client.post(
                    f"{self._primary_api_base()}/chat.postMessage",
                    json=payload,
                    headers={"Authorization": f"Bearer {self._cfg['slack_bot_token']}"},
                )
                body = resp.json()
                if resp.status_code >= 400 or not body.get("ok"):
                    raise AdapterError(
                        AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                        f"Slack chat.postMessage 失败 (HTTP {resp.status_code})",
                        upstream_status=resp.status_code,
                    )
                if body.get("ts"):
                    self._record_sent_id(str(body["ts"]))

            elif self._provider == "discord_gateway":
                resp = await self._client.post(
                    f"{self._primary_api_base()}/channels/{self._cfg['discord_channel_id']}/messages",
                    json={"content": outbound_text},
                    headers={"Authorization": f"Bot {self._cfg['discord_bot_token']}"},
                )
                if resp.status_code >= 400:
                    raise AdapterError(
                        AdapterErrorCode.AUTH_INVALID
                        if resp.status_code in {401, 403}
                        else AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                        f"Discord 发消息失败 (HTTP {resp.status_code})",
                        upstream_status=resp.status_code,
                    )
                body = resp.json()
                if isinstance(body, Mapping) and body.get("id"):
                    self._record_sent_id(str(body["id"]))

            elif self._provider == "feishu_ws":
                token = await self._get_feishu_tenant_token()
                resp = await self._client.post(
                    f"{self._primary_api_base()}/open-apis/im/v1/messages",
                    params={
                        "receive_id_type": str(self._cfg.get("feishu_receive_id_type") or "chat_id")
                    },
                    headers={"Authorization": f"Bearer {token}"},
                    json={
                        "receive_id": self._cfg["feishu_chat_id"],
                        "msg_type": "text",
                        "content": json.dumps({"text": outbound_text}, ensure_ascii=False),
                    },
                )
                body = resp.json()
                if resp.status_code >= 400 or body.get("code", 0) != 0:
                    raise AdapterError(
                        AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                        f"飞书发送消息失败: {body.get('msg') or resp.status_code}",
                        upstream_status=resp.status_code,
                    )
                sent_mid = (body.get("data") or {}).get("message_id")
                if sent_mid:
                    self._record_sent_id(str(sent_mid))

            elif self._provider == "dingtalk_stream":
                webhook_url = str(self._cfg.get("dingtalk_webhook_url") or "").strip()
                cached_wh, cached_exp = self._dingtalk_session_webhook
                effective_wh = webhook_url or (
                    cached_wh if cached_wh and time.time() < cached_exp - 15 else ""
                )
                conv_id = str(self._cfg.get("dingtalk_open_conversation_id") or "").strip()
                if effective_wh:
                    validate_http_url(effective_wh, field_name="dingtalk_webhook_url")
                    resp = await self._client.post(
                        effective_wh,
                        json={"msgtype": "text", "text": {"content": outbound_text}},
                    )
                    if resp.status_code >= 400:
                        raise AdapterError(
                            AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                            f"钉钉群机器人发消息失败 (HTTP {resp.status_code})",
                            upstream_status=resp.status_code,
                        )
                elif conv_id:
                    token = await self._get_dingtalk_token()
                    resp = await self._client.post(
                        f"{self._primary_api_base()}/v1.0/robot/groupMessages/send",
                        headers={"x-acs-dingtalk-access-token": token},
                        json={
                            "robotCode": str(
                                self._cfg.get("dingtalk_robot_code")
                                or self._cfg["dingtalk_client_id"]
                            ),
                            "openConversationId": conv_id,
                            "msgKey": "sampleText",
                            "msgParam": json.dumps(
                                {"content": outbound_text}, ensure_ascii=False
                            ),
                        },
                    )
                    if resp.status_code >= 400:
                        raise AdapterError(
                            AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                            f"钉钉机器人发送失败 (HTTP {resp.status_code})",
                            upstream_status=resp.status_code,
                        )
                else:
                    raise AdapterError(
                        AdapterErrorCode.PROTOCOL_ERROR,
                        (
                            "钉钉发消息缺少发送目标：请填写群会话 ID"
                            "（dingtalk_open_conversation_id）或群机器人 Webhook 地址，"
                            "或先在钉钉群 @ 机器人触发一次对话"
                        ),
                        retryable=False,
                    )

            elif self._provider == "satori":
                base = validate_http_url(self._primary_api_base(), field_name="satori_base_url")
                headers = {"Content-Type": "application/json"}
                if self._cfg.get("satori_token"):
                    headers["Authorization"] = f"Bearer {self._cfg['satori_token']}"
                if self._satori_platform:
                    headers["X-Platform"] = self._satori_platform
                if self._satori_self_id:
                    headers["X-Self-ID"] = self._satori_self_id
                resp = await self._client.post(
                    f"{base}/v1/message.create",
                    headers=headers,
                    json={
                        "channel_id": self._cfg["satori_channel_id"],
                        "content": outbound_text,
                    },
                )
                if resp.status_code >= 400:
                    raise AdapterError(
                        AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                        f"Satori message.create 失败 (HTTP {resp.status_code})",
                        upstream_status=resp.status_code,
                    )
                body = resp.json()
                if isinstance(body, list):
                    for item in body:
                        if isinstance(item, Mapping) and item.get("id"):
                            self._record_sent_id(str(item["id"]))
        except AdapterError:
            raise
        except httpx.HTTPError as exc:
            raise AdapterError(
                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                f"IM 发送消息网络异常: {self.sanitize_text(str(exc))}",
                retryable=True,
                cause=exc,
            ) from exc

        await self._track_task(
            task_id=task_id,
            session_id=ctx.session_id,
            node_id=ctx.node_id,
            status="running",
        )
        self._latest_context = {"node_id": ctx.node_id, "session_id": ctx.session_id}
        await self._emit(
            OutboundEvent.agent_status(
                bot_id=self.bot_id,
                session_id=ctx.session_id,
                state=TerminalState.THINKING,
                detail=f"已通过 {self._provider} 发送，等待聊天机器人回复",
                task_id=task_id,
                node_id=ctx.node_id,
            )
        )
        self._ensure_listener_started()
        return DispatchAck(
            accepted=True,
            task_id=task_id,
            status=DispatchTaskStatus.QUEUED,
            accepted_at_ms=accepted_at_ms,
        )

    async def subscribe_events(self, sink: Any) -> None:
        await super().subscribe_events(sink)
        self._ensure_listener_started()

    async def close(self) -> None:
        await super().close()
        task = self._listener_task
        self._listener_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self._owns_client:
            await self._client.aclose()


__all__ = [
    "ImGatewayDriver",
    "SUPPORTED_IM_PROVIDERS",
    "decode_feishu_pb_frame",
    "encode_feishu_pb_frame",
]
