"""OpenAI Dots 可替换传输层抽象接口、值对象、工厂注册表与原生后端预留位。"""

from __future__ import annotations

import asyncio
import inspect
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping
from enum import StrEnum
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

from ._sdk_compat import botbod_adapter_sdk
from .config import OpenAIDotsConfig

AdapterError = botbod_adapter_sdk.AdapterError
AdapterErrorCode = botbod_adapter_sdk.AdapterErrorCode
ApprovalAck = botbod_adapter_sdk.ApprovalAck
ApprovalDecisionInput = botbod_adapter_sdk.ApprovalDecisionInput
CancelAck = botbod_adapter_sdk.CancelAck
CancelFinalState = botbod_adapter_sdk.CancelFinalState
HealthState = botbod_adapter_sdk.HealthState
HealthStatus = botbod_adapter_sdk.HealthStatus
MediaItem = botbod_adapter_sdk.MediaItem
SafeHttpClient = botbod_adapter_sdk.SafeHttpClient
mask_secret = botbod_adapter_sdk.mask_secret


def _now_ms() -> int:
    return int(time.time() * 1000)


class TransportSendRequest(BaseModel):
    """传输层出站消息发送请求值对象。"""

    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=1, max_length=128)
    turn_id: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1)
    thread_ref: str | None = None
    channel_ref: str | None = None
    media_items: list[MediaItem] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class TransportMessageResult(BaseModel):
    """传输层出站消息发帖结果值对象。"""

    model_config = ConfigDict(extra="forbid")

    remote_message_id: str = Field(min_length=1)
    thread_ref: str = Field(min_length=1)
    channel_ref: str = Field(min_length=1)
    accepted_at_ms: int = Field(ge=0)
    self_bot_id: str | None = None


class TransportThreadMessage(BaseModel):
    """传输层线程历史或增量消息条目。"""

    model_config = ConfigDict(extra="forbid")

    message_id: str = Field(min_length=1)
    thread_ref: str = Field(min_length=1)
    channel_ref: str = Field(min_length=1)
    sender_id: str | None = None
    sender_bot_id: str | None = None
    text: str = ""
    blocks_text: str = ""
    ts_ms: int = Field(ge=0)
    is_self_echo: bool = False


class TransportCallbackAction(StrEnum):
    """传输层入站回调归一化动作枚举。"""

    CHALLENGE = "challenge"
    MESSAGE = "message"
    IGNORE = "ignore"


class TransportCallbackResult(BaseModel):
    """传输层入站回调校验与归一化解析结果。"""

    model_config = ConfigDict(extra="forbid")

    action: TransportCallbackAction
    challenge_response: dict[str, Any] | None = None
    event_id: str | None = None
    channel_ref: str | None = None
    thread_ref: str | None = None
    text: str | None = None
    title: str | None = None
    sender_id: str | None = None
    ignore_reason: str | None = None
    audit_detail: dict[str, Any] | None = None


class DotsTransport(ABC):
    """OpenAI Dots 传输层抽象基类，支持 Slack 桥接与未来原生后端无侵入替换。"""

    backend_name: str = "abstract"

    @abstractmethod
    async def health_check(self) -> HealthStatus:
        """校验传输后端配置就绪度与连通性。"""

    @abstractmethod
    async def send_message(self, req: TransportSendRequest) -> TransportMessageResult:
        """向云端会话或线程投递用户指令，返回消息标识与线程引用。"""

    @abstractmethod
    async def fetch_thread_context(
        self,
        channel_ref: str,
        thread_ref: str,
        *,
        oldest: str | None = None,
        limit: int = 50,
    ) -> list[TransportThreadMessage]:
        """主动拉取指定线程历史消息与增量回复。"""

    @abstractmethod
    async def verify_and_parse_callback(
        self,
        headers: Mapping[str, str],
        raw_body: bytes | str,
    ) -> TransportCallbackResult:
        """执行入站回调签名校验、防重放、握手挑战与过滤归一化。"""

    @abstractmethod
    async def submit_approval_feedback(
        self,
        approval_id: str,
        decision: ApprovalDecisionInput,
        *,
        channel_ref: str | None = None,
        thread_ref: str | None = None,
    ) -> ApprovalAck:
        """将终端物理审批裁决回传或留痕至云端会话。"""

    @abstractmethod
    async def cancel_remote_task(
        self,
        task_id: str,
        *,
        channel_ref: str | None = None,
        thread_ref: str | None = None,
    ) -> CancelAck:
        """通知云端或协作线程中止进行中任务。"""

    async def close(self) -> None:
        """释放传输层持有的底层网络连接资源。"""
        return None


class NativeDotsTransport(DotsTransport):
    """预留官方 OpenAI Dots 原生个人对话接口传输后端。

    待官方开放原生 API 后，可直接通过 HTTP 客户端对接原生对话/线程接口；
    当未注入 `native_api_base_url` 或外部传输桩时，支持在离线验证环境下校验配置与预留契约。
    """

    backend_name = "native"

    def __init__(
        self,
        config: OpenAIDotsConfig,
        *,
        http_client: SafeHttpClient | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._config = config
        self._owns_client = http_client is None and bool(config.native_api_base_url)
        if http_client is not None:
            self._client: SafeHttpClient | None = http_client
        elif config.native_api_base_url:
            self._client = SafeHttpClient(
                base_url=config.native_api_base_url.rstrip("/"),
                timeout_s=config.timeout_s,
                max_retries=config.max_retries,
                base_retry_delay_s=config.retry_delay_s,
                transport=http_transport,
                sleep_fn=sleep_fn,
            )
        else:
            self._client = None
        self._session_threads: dict[str, str] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}

    def _get_session_lock(self, session_id: str) -> asyncio.Lock:
        lock = self._session_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[session_id] = lock
        return lock

    def _wrap_error(self, exc: AdapterError) -> AdapterError:
        safe_msg = self._config.redact_sensitive_text(exc.message)
        return AdapterError(
            exc.code,
            safe_msg,
            retryable=exc.retryable,
            retry_after_ms=exc.retry_after_ms,
            upstream_status=exc.upstream_status,
            http_status=exc.http_status,
            cause=None,
        )

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
    ) -> Any:
        assert self._client is not None
        try:
            resp = await self._client.request(
                method,
                path,
                headers={"Authorization": f"Bearer {self._config.native_api_key}"},
                params=params,
                json=json_body,
            )
            return resp.json()
        except AdapterError as exc:
            raise self._wrap_error(exc) from None

    async def health_check(self) -> HealthStatus:
        started = time.monotonic()
        if not self._config.native_api_key:
            return HealthStatus(
                healthy=False,
                status=HealthState.DEGRADED,
                latency_ms=(time.monotonic() - started) * 1000.0,
                detail="原生 Dots 后端已就位（尚未配置 native_api_key）",
            )
        masked_key = mask_secret(self._config.native_api_key)
        return HealthStatus(
            healthy=True,
            status=HealthState.OK,
            latency_ms=(time.monotonic() - started) * 1000.0,
            detail=f"原生 Dots 后端就绪 (key={masked_key})",
        )

    async def send_message(self, req: TransportSendRequest) -> TransportMessageResult:
        if not self._config.native_api_key:
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID,
                "原生 Dots 后端缺少 native_api_key 配置",
                retryable=False,
                http_status=401,
            )

        async with self._get_session_lock(req.session_id):
            thread_ref = req.thread_ref or self._session_threads.get(req.session_id)
            if self._client is not None:
                payload: dict[str, Any] = {
                    "session_id": req.session_id,
                    "turn_id": req.turn_id,
                    "text": req.text,
                }
                if thread_ref:
                    payload["thread_id"] = thread_ref
                data = await self._request_json(
                    "POST",
                    "/v1/dots/messages",
                    json_body=payload,
                )
                if not isinstance(data, Mapping):
                    raise AdapterError(
                        AdapterErrorCode.PROTOCOL_ERROR,
                        "原生 Dots 接口返回格式非法",
                    )
                resolved_thread = str(
                    data.get("thread_id") or thread_ref or f"nat_{req.session_id}"
                )
                remote_id = str(data.get("message_id") or f"msg_{uuid.uuid4().hex[:12]}")
            else:
                resolved_thread = thread_ref or f"nat_{req.session_id}"
                remote_id = f"msg_{uuid.uuid4().hex[:12]}"

            self._session_threads[req.session_id] = resolved_thread
            return TransportMessageResult(
                remote_message_id=remote_id,
                thread_ref=resolved_thread,
                channel_ref=req.channel_ref or "native-direct",
                accepted_at_ms=_now_ms(),
            )

    async def fetch_thread_context(
        self,
        channel_ref: str,
        thread_ref: str,
        *,
        oldest: str | None = None,
        limit: int = 50,
    ) -> list[TransportThreadMessage]:
        if self._client is None:
            return []
        if not self._config.native_api_key:
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID,
                "原生 Dots 后端缺少 native_api_key 配置",
                http_status=401,
            )
        params: dict[str, Any] = {"limit": limit}
        if oldest:
            params["oldest"] = oldest
        data = await self._request_json(
            "GET",
            f"/v1/dots/threads/{thread_ref}/messages",
            params=params,
        )
        messages = data.get("messages", []) if isinstance(data, Mapping) else []
        results: list[TransportThreadMessage] = []
        for item in messages:
            if not isinstance(item, Mapping):
                continue
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            results.append(
                TransportThreadMessage(
                    message_id=str(item.get("id") or uuid.uuid4().hex[:12]),
                    thread_ref=thread_ref,
                    channel_ref=channel_ref,
                    sender_id=_clean_str(item.get("sender_id")),
                    text=text,
                    ts_ms=int(item.get("ts_ms") or _now_ms()),
                )
            )
        return results

    async def verify_and_parse_callback(
        self,
        headers: Mapping[str, str],
        raw_body: bytes | str,
    ) -> TransportCallbackResult:
        raise AdapterError(
            AdapterErrorCode.UNSUPPORTED_CAPABILITY,
            "原生 Dots 后端暂未开启 Webhook 回调，请使用官方事件流或切换至 slack_bridge",
        )

    async def submit_approval_feedback(
        self,
        approval_id: str,
        decision: ApprovalDecisionInput,
        *,
        channel_ref: str | None = None,
        thread_ref: str | None = None,
    ) -> ApprovalAck:
        if self._client is not None and self._config.native_api_key:
            await self._request_json(
                "POST",
                f"/v1/dots/approvals/{approval_id}",
                json_body=decision.model_dump(mode="json"),
            )
        return ApprovalAck(accepted=True, approval_id=approval_id)

    async def cancel_remote_task(
        self,
        task_id: str,
        *,
        channel_ref: str | None = None,
        thread_ref: str | None = None,
    ) -> CancelAck:
        if self._client is not None and self._config.native_api_key:
            await self._request_json(
                "POST",
                f"/v1/dots/tasks/{task_id}/cancel",
            )
        return CancelAck(
            task_id=task_id,
            cancelled=True,
            final_state=CancelFinalState.CANCELLED,
        )

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()


def _clean_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


DotsTransportFactory = Callable[..., DotsTransport]
_TRANSPORT_REGISTRY: dict[str, DotsTransportFactory] = {}


def register_dots_transport(name: str, factory: DotsTransportFactory) -> None:
    """注册自定义 DotsTransport 后端构造工厂。"""
    key = name.strip().lower()
    if not key:
        raise ValueError("传输后端名称不能为空")
    _TRANSPORT_REGISTRY[key] = factory


def unregister_dots_transport(name: str) -> None:
    """注销已注册的 DotsTransport 后端工厂。"""
    _TRANSPORT_REGISTRY.pop(name.strip().lower(), None)


def list_dots_transports() -> tuple[str, ...]:
    """列出当前已注册的所有传输后端标识。"""
    return tuple(sorted(_TRANSPORT_REGISTRY.keys()))


def _ensure_builtin_transports_registered() -> None:
    if "native" not in _TRANSPORT_REGISTRY:
        register_dots_transport("native", NativeDotsTransport)
    if "official_native" not in _TRANSPORT_REGISTRY:
        register_dots_transport("official_native", NativeDotsTransport)
    if "slack_bridge" not in _TRANSPORT_REGISTRY or "slack" not in _TRANSPORT_REGISTRY:
        from .slack_transport import SlackDotsTransport

        register_dots_transport("slack_bridge", SlackDotsTransport)
        register_dots_transport("slack", SlackDotsTransport)


def create_dots_transport(
    config: OpenAIDotsConfig,
    **kwargs: Any,
) -> DotsTransport:
    """根据配置中的 transport_backend 创建对应 DotsTransport 实例。"""
    _ensure_builtin_transports_registered()
    backend_key = config.transport_backend.strip().lower()
    factory = _TRANSPORT_REGISTRY.get(backend_key)
    if factory is None:
        supported = ", ".join(list_dots_transports())
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            f"不支持的 Dots 传输后端 {config.transport_backend!r}，当前支持: {supported}",
        )
    sig = inspect.signature(factory)
    accepts_var_kw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )
    if accepts_var_kw:
        filtered_kwargs = {k: v for k, v in kwargs.items() if v is not None}
    else:
        filtered_kwargs = {
            k: v for k, v in kwargs.items() if k in sig.parameters and v is not None
        }
    return factory(config, **filtered_kwargs)


__all__ = [
    "DotsTransport",
    "DotsTransportFactory",
    "NativeDotsTransport",
    "TransportCallbackAction",
    "TransportCallbackResult",
    "TransportMessageResult",
    "TransportSendRequest",
    "TransportThreadMessage",
    "create_dots_transport",
    "list_dots_transports",
    "register_dots_transport",
    "unregister_dots_transport",
]
