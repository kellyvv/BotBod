"""XiaodouTransport 异步传输抽象、开放连接器预留占位与传输工厂。"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx

from ._sdk_compat import (
    AdapterError,
    AdapterErrorCode,
    ApprovalDecisionInput,
    HealthState,
    HealthStatus,
    SafeHttpClient,
)
from .config import TransportMode, XiaodouConfig, validate_outbound_base_url
from .models import CallbackParseOutcome, TransportApprovalResult, TransportSendResult


class XiaodouTransport(ABC):
    """字节小豆外部开放通道异步传输抽象基类。"""

    @property
    @abstractmethod
    def platform_name(self) -> str:
        """返回当前传输通道标识（如 feishu、dingtalk、open_connector）。"""

    @abstractmethod
    def is_configured(self) -> bool:
        """仅检查本地凭据是否已配置，不发起网络请求。"""

    @abstractmethod
    async def check_health(self) -> HealthStatus:
        """探测本地配置与开放平台连通状态，缺凭据时必须返回隔离健康态而不崩溃。"""

    @abstractmethod
    async def ensure_access_token(self, *, force_refresh: bool = False) -> str:
        """获取并缓存租户访问令牌，保证并发场景下互斥单飞刷新。"""

    @abstractmethod
    async def send_message(
        self,
        *,
        session_id: str,
        text: str,
        task_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> TransportSendResult:
        """发送消息到开放平台频道；遇到令牌过期响应码或 401 时刷新并精确单次重试。"""

    @abstractmethod
    async def send_approval_decision(
        self,
        *,
        approval_id: str,
        decision: ApprovalDecisionInput,
        aborted_outbound: bool,
        task_id: str | None = None,
    ) -> TransportApprovalResult:
        """向传输层同步物理审批裁决或中止状态通知，绝不调用业务发送端点放行已拒绝消息。"""

    @abstractmethod
    async def cancel_task(self, *, task_id: str) -> bool:
        """通知或标记对应异步任务已取消。"""

    @abstractmethod
    async def verify_and_parse_callback(
        self,
        *,
        headers: Mapping[str, str],
        body: bytes | str,
        now: int | None = None,
    ) -> CallbackParseOutcome:
        """校验入站平台令牌/签名与时间窗，识别握手挑战并提取规范事件或卡片降级结果。"""

    async def close(self) -> None:
        """释放传输层持有的网络客户端与临时状态资源。"""
        return None


class OpenConnectorReservedTransport(XiaodouTransport):
    """官方开放连接器或远端物理协议演进预留占位实现。"""

    def __init__(self, config: XiaodouConfig) -> None:
        self._config = config
        if config.open_connector.endpoint_url is not None:
            validate_outbound_base_url(
                config.open_connector.endpoint_url,
                default_hosts=frozenset(),
                extra_allowed_hosts=(
                    tuple(config.allowed_hosts) + tuple(config.open_connector.allowed_hosts)
                ),
            )

    @property
    def platform_name(self) -> str:
        return TransportMode.OPEN_CONNECTOR.value

    def is_configured(self) -> bool:
        cfg = self._config.open_connector
        return bool(
            cfg.endpoint_url
            and cfg.endpoint_url.strip()
            and cfg.client_id
            and cfg.client_secret
        )

    async def check_health(self) -> HealthStatus:
        started = time.monotonic()
        elapsed_ms = max(0.0, (time.monotonic() - started) * 1000.0)
        return HealthStatus(
            healthy=False,
            status=HealthState.UNAVAILABLE,
            latency_ms=round(elapsed_ms, 3),
            detail="官方开放连接器传输实现处于预留占位状态，请切换飞书或钉钉过渡通道",
        )

    async def ensure_access_token(self, *, force_refresh: bool = False) -> str:
        raise AdapterError(
            AdapterErrorCode.UNSUPPORTED_CAPABILITY,
            "官方开放连接器传输层尚未启用，当前不支持直接获取令牌",
            retryable=False,
        )

    async def send_message(
        self,
        *,
        session_id: str,
        text: str,
        task_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> TransportSendResult:
        raise AdapterError(
            AdapterErrorCode.UNSUPPORTED_CAPABILITY,
            "官方开放连接器传输层为演进预留位，暂未开放出站发送",
            retryable=False,
        )

    async def send_approval_decision(
        self,
        *,
        approval_id: str,
        decision: ApprovalDecisionInput,
        aborted_outbound: bool,
        task_id: str | None = None,
    ) -> TransportApprovalResult:
        return TransportApprovalResult(
            delivered=False,
            platform=self.platform_name,
            aborted_outbound=aborted_outbound,
            notice_id=f"reserved-abort-{approval_id}" if aborted_outbound else None,
        )

    async def cancel_task(self, *, task_id: str) -> bool:
        return True

    async def verify_and_parse_callback(
        self,
        *,
        headers: Mapping[str, str],
        body: bytes | str,
        now: int | None = None,
    ) -> CallbackParseOutcome:
        raise AdapterError(
            AdapterErrorCode.UNSUPPORTED_CAPABILITY,
            "官方开放连接器回调解析为预留接口，当前不可用",
            retryable=False,
        )


def create_transport(
    config: XiaodouConfig,
    *,
    http_transport: httpx.AsyncBaseTransport | None = None,
    http_client: SafeHttpClient | None = None,
    clock: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], Awaitable[None]] | None = None,
) -> XiaodouTransport:
    """根据 config.transport_mode 构造对应的 XiaodouTransport 实例。"""
    from .dingtalk import DingTalkTransport
    from .feishu import FeishuTransport

    if config.transport_mode == TransportMode.FEISHU:
        return FeishuTransport(
            config.feishu,
            timeout_s=config.timeout_s,
            timestamp_tolerance_seconds=config.timestamp_tolerance_seconds,
            extra_allowed_hosts=config.allowed_hosts,
            http_transport=http_transport,
            http_client=http_client,
            clock=clock,
            sleep_fn=sleep_fn,
        )
    if config.transport_mode == TransportMode.DINGTALK:
        return DingTalkTransport(
            config.dingtalk,
            timeout_s=config.timeout_s,
            timestamp_tolerance_seconds=config.timestamp_tolerance_seconds,
            extra_allowed_hosts=config.allowed_hosts,
            http_transport=http_transport,
            http_client=http_client,
            clock=clock,
            sleep_fn=sleep_fn,
        )
    if config.transport_mode == TransportMode.OPEN_CONNECTOR:
        return OpenConnectorReservedTransport(config)
    raise AdapterError(
        AdapterErrorCode.PROTOCOL_ERROR,
        f"不支持的传输模式: {config.transport_mode}",
        retryable=False,
    )


__all__ = [
    "OpenConnectorReservedTransport",
    "XiaodouTransport",
    "create_transport",
]
