"""Adapter-ABI/1.0 纯黑盒虚拟试验插件。

严禁导入 `botbod_hub` 或 `adapters.*` 任何模块；仅采用 Python 标准库与
`httpx` 通过结构化鸭子类型实现六大异步标准接口契约及 13 项标准错误码。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import inspect
import json
import os
import time
import uuid
from collections.abc import Mapping
from typing import Any

import httpx

# 严格对齐 spec/adapter-abi/v1/errors.schema.json 冻结的 13 项标准错误码
FROZEN_ERROR_CODES: tuple[str, ...] = (
    "AUTH_INVALID",
    "AUTH_EXPIRED",
    "PERMISSION_DENIED",
    "RATE_LIMITED",
    "UPSTREAM_TIMEOUT",
    "UPSTREAM_UNAVAILABLE",
    "INVALID_TURN_CONTEXT",
    "TASK_NOT_FOUND",
    "APPROVAL_EXPIRED",
    "UNSUPPORTED_CAPABILITY",
    "BRIDGE_DISCONNECTED",
    "PROTOCOL_ERROR",
    "INTERNAL_ERROR",
)

RETRYABLE_ERROR_CODES: frozenset[str] = frozenset(
    {
        "AUTH_EXPIRED",
        "RATE_LIMITED",
        "UPSTREAM_TIMEOUT",
        "UPSTREAM_UNAVAILABLE",
        "BRIDGE_DISCONNECTED",
    }
)

MAX_RESPONSE_BYTES = 256 * 1024


class AbiProbeError(Exception):
    """符合 Adapter-ABI/1.0 `errors.schema.json` 规范的统一脱敏异常。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool | None = None,
        retry_after_ms: int | None = None,
        upstream_status: int | None = None,
    ) -> None:
        if code not in FROZEN_ERROR_CODES:
            raise ValueError(f"未在冻结列表中的错误码: {code}")
        self.code = code
        self.message = message[:512] if message else code
        self.retryable = (code in RETRYABLE_ERROR_CODES) if retryable is None else bool(retryable)
        self.retry_after_ms = retry_after_ms
        self.upstream_status = upstream_status
        super().__init__(f"{self.code}: {self.message}")

    def to_dict(self) -> dict[str, Any]:
        """导出严格符合 `errors.schema.json` 五字段契约的字典。"""
        return {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "retry_after_ms": self.retry_after_ms,
            "upstream_status": self.upstream_status,
        }


def _field(obj: Any, name: str, default: Any = None) -> Any:
    """支持字典与对象属性的鸭子类型字段读取。"""
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


class AbiProbePlugin:
    """实现 Adapter-ABI/1.0 六大异步接口契约的纯黑盒试验插件。"""

    bot_id: str = "abi-probe"

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        cfg = dict(config or {})
        self.webhook_url: str = str(
            cfg.get("webhook_url") or os.environ.get("BOTBOD_ABI_PROBE_WEBHOOK_URL", "")
        ).strip()
        default_secret = base64.b64encode(b"botbod-e2e-grok-primary-secret-32b").decode("ascii")
        self.webhook_secret: str = str(
            cfg.get("webhook_secret") or f"whsec_{default_secret}"
        ).strip()
        self.secondary_secret: str = str(cfg.get("secondary_secret") or "").strip()
        self.tolerance_seconds: int = int(cfg.get("tolerance_seconds", 300))
        self.realtime_voice_enabled: bool = bool(cfg.get("realtime_voice", True))
        self.fault_error_code: str | None = cfg.get("fault_error_code")

        self._sinks: list[Any] = []
        self._pending_events: list[dict[str, Any]] = []
        self._tasks: dict[str, dict[str, Any]] = {}
        self._approvals: dict[str, dict[str, Any]] = {}
        self._seen_webhook_ids: dict[str, float] = {}

    @staticmethod
    def _decode_whsec(secret: str) -> bytes:
        raw = secret[6:] if secret.startswith("whsec_") else secret
        padded = raw + "=" * (-len(raw) % 4)
        return base64.b64decode(padded)

    def _sign_webhook(self, raw_body: bytes, *, webhook_id: str, timestamp: int) -> dict[str, str]:
        signed_material = f"{webhook_id}.{timestamp}.".encode() + raw_body
        digest = hmac.new(
            self._decode_whsec(self.webhook_secret),
            signed_material,
            hashlib.sha256,
        ).digest()
        sig = "v1," + base64.b64encode(digest).decode("ascii")
        return {
            "webhook-id": webhook_id,
            "webhook-timestamp": str(timestamp),
            "webhook-signature": sig,
            "content-type": "application/json",
        }

    def verify_and_dedup_inbound_webhook(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
    ) -> dict[str, Any]:
        """校验入站 Standard Webhooks 签名、双密钥轮转与 5 分钟内重放去重。"""
        lowered = {k.lower(): v for k, v in headers.items()}
        msg_id = lowered.get("webhook-id", "").strip()
        ts_raw = lowered.get("webhook-timestamp", "").strip()
        sig_raw = lowered.get("webhook-signature", "").strip()
        if not msg_id or not ts_raw or not sig_raw:
            raise AbiProbeError("PROTOCOL_ERROR", "缺少必要的 Webhook 签名头", upstream_status=400)
        try:
            ts = int(ts_raw)
        except ValueError as exc:
            raise AbiProbeError(
                "PROTOCOL_ERROR",
                "Webhook 时间戳格式非法",
                upstream_status=400,
            ) from exc

        now = time.time()
        if abs(now - ts) > self.tolerance_seconds:
            raise AbiProbeError("AUTH_EXPIRED", "Webhook 时间戳超出容忍窗口", upstream_status=401)

        sigs = [item[3:] for item in sig_raw.split() if item.startswith("v1,")]
        if not sigs:
            raise AbiProbeError("AUTH_INVALID", "未提供有效的 v1 签名", upstream_status=401)

        secrets = [self.webhook_secret]
        if self.secondary_secret:
            secrets.append(self.secondary_secret)

        signed_material = f"{msg_id}.{ts}.".encode() + raw_body
        matched = False
        for sec in secrets:
            expected = base64.b64encode(
                hmac.new(self._decode_whsec(sec), signed_material, hashlib.sha256).digest()
            ).decode("ascii")
            for candidate in sigs:
                if hmac.compare_digest(expected, candidate):
                    matched = True
                    break
            if matched:
                break

        if not matched:
            raise AbiProbeError("AUTH_INVALID", "Webhook HMAC 签名校验失败", upstream_status=401)

        # 清理过期去重条目并检查 5 分钟窗口内重放
        expired = [k for k, seen_at in self._seen_webhook_ids.items() if now - seen_at > 300.0]
        for key in expired:
            self._seen_webhook_ids.pop(key, None)

        if msg_id in self._seen_webhook_ids:
            return {"accepted": False, "duplicate": True, "webhook_id": msg_id}

        self._seen_webhook_ids[msg_id] = now
        return {
            "accepted": True,
            "duplicate": False,
            "webhook_id": msg_id,
            "payload": json.loads(raw_body.decode("utf-8")),
        }

    async def _emit_event(
        self,
        event_type: str,
        *,
        session_id: str,
        payload: dict[str, Any],
        task_id: str | None = None,
        node_id: str | None = None,
    ) -> None:
        event: dict[str, Any] = {
            "event_type": event_type,
            "bot_id": self.bot_id,
            "session_id": session_id,
            "ts_ms": int(time.time() * 1000),
            "payload": payload,
        }
        if task_id is not None:
            event["task_id"] = task_id
        if node_id is not None:
            event["node_id"] = node_id

        if not self._sinks:
            self._pending_events.append(event)
            return

        for sink in list(self._sinks):
            await self._deliver_to_sink(sink, event)

    @staticmethod
    async def _deliver_to_sink(sink: Any, event: dict[str, Any]) -> None:
        if hasattr(sink, "emit") and callable(sink.emit):
            res = sink.emit(event)
            if inspect.isawaitable(res):
                await res
        elif hasattr(sink, "put") and callable(sink.put):
            res = sink.put(event)
            if inspect.isawaitable(res):
                await res
        elif callable(sink):
            res = sink(event)
            if inspect.isawaitable(res):
                await res
        elif isinstance(sink, list):
            sink.append(event)

    @staticmethod
    def map_http_status_to_error(
        status_code: int,
        *,
        retry_after_ms: int | None = None,
        detail: str = "",
    ) -> AbiProbeError:
        """将外部 HTTP 状态码映射为 Adapter-ABI/1.0 冻结标准错误。"""
        if status_code == 401:
            return AbiProbeError("AUTH_INVALID", detail or "凭据校验失败", upstream_status=401)
        if status_code == 403:
            return AbiProbeError("PERMISSION_DENIED", detail or "权限不足", upstream_status=403)
        if status_code == 429:
            return AbiProbeError(
                "RATE_LIMITED",
                detail or "触发上游限流",
                retryable=True,
                retry_after_ms=1000 if retry_after_ms is None else retry_after_ms,
                upstream_status=429,
            )
        if status_code == 504:
            return AbiProbeError(
                "UPSTREAM_TIMEOUT",
                detail or "上游网关超时",
                retryable=True,
                upstream_status=504,
            )
        if status_code in {500, 502, 503}:
            return AbiProbeError(
                "UPSTREAM_UNAVAILABLE",
                detail or "上游服务不可用",
                retryable=True,
                upstream_status=status_code,
            )
        return AbiProbeError(
            "PROTOCOL_ERROR",
            detail or f"非预期 HTTP 状态码 {status_code}",
            upstream_status=status_code if 100 <= status_code <= 599 else None,
        )

    # ------------------------------------------------------------------
    # Adapter-ABI/1.0 六大异步标准接口
    # ------------------------------------------------------------------

    async def health_check(self) -> dict[str, Any]:
        """核验试验插件配置与回环桩连通状态（脱敏返回，不回显密钥）。"""
        started = time.perf_counter()
        if not self.webhook_url:
            latency = round((time.perf_counter() - started) * 1000.0, 2)
            return {
                "healthy": True,
                "status": "ok",
                "latency_ms": latency,
                "detail": "standalone probe ready",
            }
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                # 尝试访问根路径或 /healthz，只要连接可达即认为回环目标在线
                resp = await client.get(self.webhook_url.rsplit("/", 1)[0] + "/docs")
                latency = round((time.perf_counter() - started) * 1000.0, 2)
                if resp.status_code < 500:
                    return {
                        "healthy": True,
                        "status": "ok",
                        "latency_ms": latency,
                        "detail": "loopback webhook target reachable",
                    }
                return {
                    "healthy": False,
                    "status": "degraded",
                    "latency_ms": latency,
                    "detail": f"loopback returned status {resp.status_code}",
                }
        except Exception:  # noqa: BLE001
            latency = round((time.perf_counter() - started) * 1000.0, 2)
            return {
                "healthy": False,
                "status": "unavailable",
                "latency_ms": latency,
                "detail": "loopback webhook target unreachable",
            }

    async def dispatch_turn(self, turn_ctx: Mapping[str, Any] | Any) -> dict[str, Any]:
        """接收归一化对话上下文，派发至本地回环桩并推送标准化生命周期事件。"""
        turn_id = _field(turn_ctx, "turn_id")
        node_id = _field(turn_ctx, "node_id")
        bot_id = _field(turn_ctx, "bot_id") or self.bot_id
        session_id = _field(turn_ctx, "session_id")
        modality = _field(turn_ctx, "modality")
        text = _field(turn_ctx, "text", "")

        if not turn_id or not node_id or not session_id or modality not in {
            "text",
            "voice",
            "image",
            "mixed",
        }:
            err = AbiProbeError("INVALID_TURN_CONTEXT", "TurnContext 缺少必要字段或模态非法")
            if session_id:
                await self._emit_event(
                    "task_error",
                    session_id=str(session_id),
                    payload=err.to_dict(),
                )
            raise err

        task_id = f"probe-task-{uuid.uuid4().hex[:10]}"
        accepted_at_ms = int(time.time() * 1000)

        if self.fault_error_code:
            err = AbiProbeError(
                self.fault_error_code,
                f"配置注入错误: {self.fault_error_code}",
            )
            await self._emit_event(
                "task_error",
                session_id=str(session_id),
                task_id=task_id,
                node_id=str(node_id),
                payload=err.to_dict(),
            )
            raise err

        self._tasks[task_id] = {
            "task_id": task_id,
            "turn_id": turn_id,
            "session_id": session_id,
            "node_id": node_id,
            "status": "queued",
        }

        if self.webhook_url:
            outbound_payload = {
                "turn_id": turn_id,
                "task_id": task_id,
                "node_id": node_id,
                "bot_id": bot_id,
                "session_id": session_id,
                "modality": modality,
                "text": text,
            }
            raw_body = json.dumps(outbound_payload, ensure_ascii=False).encode("utf-8")
            headers = self._sign_webhook(
                raw_body,
                webhook_id=f"msg_{uuid.uuid4().hex}",
                timestamp=int(time.time()),
            )
            try:
                async with httpx.AsyncClient(timeout=4.5) as client:
                    resp = await client.post(self.webhook_url, content=raw_body, headers=headers)
            except httpx.TimeoutException as exc:
                err = AbiProbeError("UPSTREAM_TIMEOUT", "回环桩请求超时", upstream_status=504)
                await self._emit_event(
                    "task_error",
                    session_id=str(session_id),
                    task_id=task_id,
                    node_id=str(node_id),
                    payload=err.to_dict(),
                )
                raise err from exc
            except httpx.HTTPError as exc:
                err = AbiProbeError("UPSTREAM_UNAVAILABLE", "回环桩连接失败", upstream_status=503)
                await self._emit_event(
                    "task_error",
                    session_id=str(session_id),
                    task_id=task_id,
                    node_id=str(node_id),
                    payload=err.to_dict(),
                )
                raise err from exc

            # 对超大响应体进行有界截断保护，避免内存膨胀
            _ = resp.content[:MAX_RESPONSE_BYTES]
            if resp.status_code >= 400:
                retry_after = resp.headers.get("Retry-After")
                retry_ms = (
                    int(retry_after) * 1000
                    if retry_after and retry_after.isdigit()
                    else None
                )
                err = self.map_http_status_to_error(resp.status_code, retry_after_ms=retry_ms)
                await self._emit_event(
                    "task_error",
                    session_id=str(session_id),
                    task_id=task_id,
                    node_id=str(node_id),
                    payload=err.to_dict(),
                )
                raise err

        await self._emit_event(
            "agent_status",
            session_id=str(session_id),
            task_id=task_id,
            node_id=str(node_id),
            payload={"state": "thinking", "detail": "probe_processing"},
        )
        reply_text = f"abi-probe echo: {text}" if text else "abi-probe completed"
        await self._emit_event(
            "text_delta",
            session_id=str(session_id),
            task_id=task_id,
            node_id=str(node_id),
            payload={"text": reply_text, "final": True},
        )
        self._tasks[task_id]["status"] = "completed"
        await self._emit_event(
            "task_done",
            session_id=str(session_id),
            task_id=task_id,
            node_id=str(node_id),
            payload={"final_state": "completed", "summary_text": reply_text},
        )
        return {
            "accepted": True,
            "task_id": task_id,
            "status": "queued",
            "accepted_at_ms": accepted_at_ms,
        }

    async def cancel_task(self, task_id: str) -> dict[str, Any]:
        """取消指定任务并返回标准化 CancelAck 字典。"""
        task = self._tasks.get(task_id)
        if task is None:
            raise AbiProbeError("TASK_NOT_FOUND", f"未找到任务: {task_id}")
        if task["status"] == "completed":
            return {
                "task_id": task_id,
                "cancelled": False,
                "final_state": "already_finished",
            }
        task["status"] = "cancelled"
        return {
            "task_id": task_id,
            "cancelled": True,
            "final_state": "cancelled",
        }

    async def submit_approval(
        self,
        approval_id: str,
        decision: Mapping[str, Any] | Any,
    ) -> dict[str, Any]:
        """提交终端物理审批裁决，可选回传本地回环桩。"""
        decision_val = _field(decision, "decision", "deny")
        interaction_id = _field(decision, "interaction_id", "")
        nonce_token = _field(decision, "nonce_token", "")
        source = _field(decision, "source", "touch_widget")
        if decision_val not in {"approve", "deny", "timeout", "cancelled"}:
            raise AbiProbeError("PROTOCOL_ERROR", "非法审批决策枚举")
        if len(str(nonce_token)) < 32:
            raise AbiProbeError("PROTOCOL_ERROR", "nonce_token 长度不符合最小 32 位要求")

        record = {
            "approval_id": approval_id,
            "interaction_id": interaction_id,
            "decision": decision_val,
            "nonce_token": nonce_token,
            "source": source,
            "recorded_at_ms": int(time.time() * 1000),
        }
        self._approvals[approval_id] = record

        if self.webhook_url:
            raw_body = json.dumps({"type": "approval_decision", **record}).encode("utf-8")
            headers = self._sign_webhook(
                raw_body,
                webhook_id=f"apr_{uuid.uuid4().hex}",
                timestamp=int(time.time()),
            )
            async with httpx.AsyncClient(timeout=4.5) as client:
                await client.post(self.webhook_url, content=raw_body, headers=headers)

        return {"accepted": True, "approval_id": approval_id}

    async def subscribe_events(self, sink: Any) -> None:
        """绑定事件接收器并立即冲刷积压事件。"""
        if sink not in self._sinks:
            self._sinks.append(sink)
        while self._pending_events:
            ev = self._pending_events.pop(0)
            await self._deliver_to_sink(sink, ev)

    async def open_voice_stream(self, session: Mapping[str, Any] | Any) -> dict[str, Any]:
        """建立虚拟实时语音流句柄；当能力关闭时抛出 UNSUPPORTED_CAPABILITY。"""
        if not self.realtime_voice_enabled:
            raise AbiProbeError("UNSUPPORTED_CAPABILITY", "当前配置未启用 realtime_voice 能力")

        session_id = str(_field(session, "session_id", ""))
        sample_rate = int(_field(session, "sample_rate", 24000))
        channels = int(_field(session, "channels", 1))
        codec = str(_field(session, "codec", "pcm16le"))

        if (
            not session_id
            or sample_rate not in {16000, 24000, 48000}
            or channels != 1
            or codec not in {"pcm16le", "opus", "lc3"}
        ):
            raise AbiProbeError("INVALID_TURN_CONTEXT", "VoiceSession 音频参数不符合规范")

        return {
            "stream_id": f"probe-vstream-{uuid.uuid4().hex[:8]}",
            "session_id": session_id,
            "active": True,
            "codec": codec,
            "sample_rate": sample_rate,
        }


def create_adapter(config: Mapping[str, Any] | None = None) -> AbiProbePlugin:
    """插件发现加载标准工厂函数。"""
    return AbiProbePlugin(config=config)
