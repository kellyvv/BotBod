"""流式有界截断防 OOM 与带 Retry-After 退避的异步安全 HTTP 客户端。"""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict

from .errors import AdapterError, AdapterErrorCode, redact_text

DEFAULT_TIMEOUT_S = 10.0
DEFAULT_MAX_BODY_BYTES = 1024 * 1024  # 1 MiB
DEFAULT_MAX_ERROR_BYTES = 64 * 1024  # 64 KiB
DEFAULT_MAX_RETRY_DELAY_S = 30.0
DEFAULT_BASE_RETRY_DELAY_S = 0.25
_MAX_RETRY_AFTER_MS = 31_536_000_000  # 封顶 365 天，防止极大有限浮点数乘以 1000 溢出


class HttpResponseData(BaseModel):
    """有界读取完成后的安全 HTTP 响应载体。"""

    model_config = ConfigDict(extra="forbid")

    status_code: int
    headers: dict[str, str]
    body: bytes
    truncated: bool = False

    def text(self, encoding: str = "utf-8", errors: str = "replace") -> str:
        """按指定编码解码响应文本。"""
        return self.body.decode(encoding, errors=errors)

    def json(self) -> Any:
        """解析响应体为 JSON，解析失败映射标准 PROTOCOL_ERROR。"""
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                f"上游响应 JSON 解析失败: {exc}",
                upstream_status=self.status_code,
                cause=exc,
            ) from exc


def parse_retry_after_ms(header_value: str | None, *, now: float | None = None) -> int | None:
    """解析 HTTP Retry-After 响应头（支持秒数与 RFC 7231 日期）为毫秒。"""
    if not header_value:
        return None
    stripped = header_value.strip()
    if not stripped:
        return None

    try:
        seconds = float(stripped)
    except ValueError:
        seconds = None

    if seconds is not None:
        if not math.isfinite(seconds):
            return None
        if seconds <= 0:
            return 0
        if seconds >= _MAX_RETRY_AFTER_MS / 1000.0:
            return _MAX_RETRY_AFTER_MS
        return int(seconds * 1000)

    try:
        dt = parsedate_to_datetime(stripped)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    current = now if now is not None else time.time()
    try:
        delta_s = dt.timestamp() - current
    except (OverflowError, OSError, ValueError):
        return None
    if not math.isfinite(delta_s):
        return None
    if delta_s <= 0:
        return 0
    if delta_s >= _MAX_RETRY_AFTER_MS / 1000.0:
        return _MAX_RETRY_AFTER_MS
    return int(delta_s * 1000)


def map_http_status_to_error_code(status_code: int) -> tuple[AdapterErrorCode, bool]:
    """将上游 HTTP 状态码映射为标准 AdapterErrorCode 与可重试标志。"""
    if status_code == 401:
        return AdapterErrorCode.AUTH_INVALID, False
    if status_code == 403:
        return AdapterErrorCode.PERMISSION_DENIED, False
    if status_code == 404:
        return AdapterErrorCode.TASK_NOT_FOUND, False
    if status_code in (408, 504):
        return AdapterErrorCode.UPSTREAM_TIMEOUT, True
    if status_code == 429:
        return AdapterErrorCode.RATE_LIMITED, True
    if 500 <= status_code <= 599:
        return AdapterErrorCode.UPSTREAM_UNAVAILABLE, True
    return AdapterErrorCode.PROTOCOL_ERROR, False


async def read_bounded_bytes(
    response: httpx.Response,
    *,
    max_bytes: int,
) -> tuple[bytes, bool]:
    """通过 aiter_bytes 增量流式读取响应体，达到上限立即中止防 OOM。"""
    if max_bytes < 0:
        raise ValueError("max_bytes 不能为负数")
    if max_bytes == 0:
        async for chunk in response.aiter_bytes():
            if chunk:
                return b"", True
        return b"", False

    buffer = bytearray()
    truncated = False
    async for chunk in response.aiter_bytes():
        if not chunk:
            continue
        remaining = max_bytes - len(buffer)
        if len(chunk) > remaining:
            buffer.extend(chunk[:remaining])
            truncated = True
            break
        buffer.extend(chunk)
    return bytes(buffer), truncated


class SafeHttpClient:
    """带流式响应体截断、Retry-After 退避和脱敏错误映射的异步 HTTP 客户端。"""

    def __init__(
        self,
        *,
        base_url: str = "",
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        max_error_bytes: int = DEFAULT_MAX_ERROR_BYTES,
        max_retries: int = 0,
        base_retry_delay_s: float = DEFAULT_BASE_RETRY_DELAY_S,
        max_retry_delay_s: float = DEFAULT_MAX_RETRY_DELAY_S,
        raise_on_truncated: bool = True,
        follow_redirects: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        if max_body_bytes <= 0 or max_error_bytes <= 0:
            raise ValueError("max_body_bytes 与 max_error_bytes 必须大于 0")
        if max_retries < 0:
            raise ValueError("max_retries 不能为负数")
        self._max_body_bytes = max_body_bytes
        self._max_error_bytes = max_error_bytes
        self._max_retries = max_retries
        self._base_retry_delay_s = base_retry_delay_s
        self._max_retry_delay_s = max_retry_delay_s
        self._raise_on_truncated = raise_on_truncated
        self._sleep_fn = sleep_fn or asyncio.sleep

        if client is not None:
            self._client = client
            self._owns_client = False
        else:
            self._client = httpx.AsyncClient(
                base_url=base_url,
                timeout=timeout_s,
                follow_redirects=follow_redirects,
                transport=transport,
            )
            self._owns_client = True

    async def __aenter__(self) -> SafeHttpClient:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _compute_backoff_s(self, attempt: int, retry_after_ms: int | None) -> float:
        if retry_after_ms is not None:
            delay_s = max(0.0, retry_after_ms / 1000.0)
        else:
            delay_s = self._base_retry_delay_s * (2**attempt)
        return min(delay_s, self._max_retry_delay_s)

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        content: bytes | str | None = None,
        timeout_s: float | None = None,
        max_body_bytes: int | None = None,
        max_retries: int | None = None,
        raise_on_truncated: bool | None = None,
    ) -> HttpResponseData:
        """发起有界流式 HTTP 请求并执行重试退避与标准错误映射。"""
        body_limit = self._max_body_bytes if max_body_bytes is None else max_body_bytes
        retries_limit = self._max_retries if max_retries is None else max_retries
        strict_truncate = (
            self._raise_on_truncated if raise_on_truncated is None else raise_on_truncated
        )

        last_error: AdapterError | None = None
        for attempt in range(retries_limit + 1):
            try:
                stream_kwargs: dict[str, Any] = {}
                if headers is not None:
                    stream_kwargs["headers"] = dict(headers)
                if params is not None:
                    stream_kwargs["params"] = dict(params)
                if json is not None:
                    stream_kwargs["json"] = json
                if content is not None:
                    stream_kwargs["content"] = content
                if timeout_s is not None:
                    stream_kwargs["timeout"] = timeout_s

                async with self._client.stream(method, url, **stream_kwargs) as response:
                    resp_headers = {k.lower(): v for k, v in response.headers.items()}
                    if 200 <= response.status_code < 300:
                        raw_body, truncated = await read_bounded_bytes(
                            response,
                            max_bytes=body_limit,
                        )
                        if truncated and strict_truncate:
                            raise AdapterError(
                                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                                (
                                    f"上游响应体超过 {body_limit} 字节安全上限并已截断"
                                    f" (status={response.status_code})"
                                ),
                                retryable=True,
                                upstream_status=response.status_code,
                            )
                        return HttpResponseData(
                            status_code=response.status_code,
                            headers=resp_headers,
                            body=raw_body,
                            truncated=truncated,
                        )

                    err_body, err_truncated = await read_bounded_bytes(
                        response,
                        max_bytes=self._max_error_bytes,
                    )
                    retry_after_ms = parse_retry_after_ms(resp_headers.get("retry-after"))
                    err_code, retryable = map_http_status_to_error_code(response.status_code)
                    snippet = redact_text(err_body.decode("utf-8", errors="replace")).strip()
                    suffix = " [truncated]" if err_truncated else ""
                    detail = (
                        f"上游 HTTP {response.status_code} 错误{suffix}: {snippet}"
                        if snippet
                        else f"上游 HTTP {response.status_code} 错误{suffix}"
                    )
                    last_error = AdapterError(
                        err_code,
                        detail,
                        retryable=retryable,
                        retry_after_ms=retry_after_ms,
                        upstream_status=response.status_code,
                        http_status=response.status_code,
                    )
            except AdapterError as exc:
                last_error = exc
            except httpx.TimeoutException as exc:
                last_error = AdapterError(
                    AdapterErrorCode.UPSTREAM_TIMEOUT,
                    f"上游 HTTP 请求超时: {redact_text(str(exc))}",
                    retryable=True,
                    cause=exc,
                )
            except httpx.HTTPError as exc:
                last_error = AdapterError(
                    AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                    f"上游 HTTP 传输不可用: {redact_text(str(exc))}",
                    retryable=True,
                    cause=exc,
                )

            assert last_error is not None
            if not last_error.retryable or attempt >= retries_limit:
                raise last_error

            delay_s = self._compute_backoff_s(attempt, last_error.retry_after_ms)
            if delay_s > 0:
                await self._sleep_fn(delay_s)

        assert last_error is not None  # pragma: no cover
        raise last_error

    async def get(self, url: str, **kwargs: Any) -> HttpResponseData:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> HttpResponseData:
        return await self.request("POST", url, **kwargs)

    async def put(self, url: str, **kwargs: Any) -> HttpResponseData:
        return await self.request("PUT", url, **kwargs)

    async def delete(self, url: str, **kwargs: Any) -> HttpResponseData:
        return await self.request("DELETE", url, **kwargs)


__all__ = [
    "DEFAULT_BASE_RETRY_DELAY_S",
    "DEFAULT_MAX_BODY_BYTES",
    "DEFAULT_MAX_ERROR_BYTES",
    "DEFAULT_MAX_RETRY_DELAY_S",
    "DEFAULT_TIMEOUT_S",
    "HttpResponseData",
    "SafeHttpClient",
    "map_http_status_to_error_code",
    "parse_retry_after_ms",
    "read_bounded_bytes",
]
