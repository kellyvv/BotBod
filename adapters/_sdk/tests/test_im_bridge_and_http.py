"""IM 公共桥接组件与 SafeHttpClient 有界流式防 OOM 及退避重试测试。"""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest

from adapters._sdk import (
    AdapterError,
    AdapterErrorCode,
    EventDeduplicator,
    SafeHttpClient,
    handle_challenge_request,
    parse_retry_after_ms,
    truncate_text_utf8_bytes,
    verify_hmac_sha256_hex,
    verify_timestamp_window,
)


def test_im_challenge_dedup_hmac_and_utf8_truncation() -> None:
    # 1. URL 验证挑战握手
    resp = handle_challenge_request(
        {"type": "url_verification", "token": "verify_tok_123", "challenge": "ch_abc"},
        expected_token="verify_tok_123",
    )
    assert resp == {"challenge": "ch_abc"}

    assert handle_challenge_request({"type": "event_callback"}) is None

    with pytest.raises(AdapterError) as exc_bad_tok:
        handle_challenge_request(
            {"type": "url_verification", "token": "wrong", "challenge": "ch_abc"},
            expected_token="verify_tok_123",
        )
    assert exc_bad_tok.value.code == AdapterErrorCode.AUTH_INVALID
    assert exc_bad_tok.value.http_status == 401

    # 2. event_id 5 分钟幂等去重
    fake_clock = [10.0]
    dedup = EventDeduplicator(ttl_seconds=300.0, clock=lambda: fake_clock[0])
    assert dedup.accept_once_sync("ev-001", namespace="slack") is True
    assert dedup.accept_once_sync("ev-001", namespace="slack") is False
    assert dedup.accept_once_sync("ev-001", namespace="feishu") is True
    fake_clock[0] += 301.0
    assert dedup.accept_once_sync("ev-001", namespace="slack") is True

    # 3. 时间戳窗口与 HMAC-SHA256 十六进制签名
    assert verify_timestamp_window("1000", tolerance_seconds=300, now=1100) == 1000
    with pytest.raises(AdapterError) as exc_ts:
        verify_timestamp_window("abc", now=1100)
    assert exc_ts.value.code == AdapterErrorCode.PROTOCOL_ERROR

    import hashlib
    import hmac

    mac = hmac.new(b"im-secret", b"v0:1000:hello", hashlib.sha256).hexdigest()
    assert verify_hmac_sha256_hex("im-secret", "v0:1000:hello", f"v0={mac}", prefix="v0=") is True
    assert (
        verify_hmac_sha256_hex("im-secret", "v0:1000:hello", "v0=deadbeef", prefix="v0=") is False
    )

    # 4. UTF-8 安全截断（中文 3 字节字符不被切破）
    chinese_text = "你好世界" * 20
    truncated = truncate_text_utf8_bytes(chinese_text, 25, suffix="...")
    assert len(truncated.encode("utf-8")) <= 25
    assert truncated.endswith("...")
    # 验证可无损再次编码解码
    assert truncated.encode("utf-8").decode("utf-8") == truncated


async def test_safe_http_client_status_mapping_and_retry_after() -> None:
    assert parse_retry_after_ms("2") == 2000
    assert parse_retry_after_ms("0.5") == 500
    assert parse_retry_after_ms(None) is None

    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth-fail":
            return httpx.Response(401, json={"error": "invalid token"})
        if request.url.path == "/rate-limit-then-ok":
            attempts["count"] += 1
            if attempts["count"] == 1:
                return httpx.Response(429, headers={"Retry-After": "2"}, text="slow down")
            return httpx.Response(200, json={"ok": True})
        if request.url.path == "/gateway-timeout":
            return httpx.Response(504, text="upstream timeout")
        if request.url.path == "/connect-timeout":
            raise httpx.ReadTimeout("timed out?token=secret_query_val", request=request)
        return httpx.Response(404, text="not found")

    transport = httpx.MockTransport(handler)
    async with SafeHttpClient(
        base_url="https://api.example.invalid",
        transport=transport,
        max_retries=1,
        sleep_fn=fake_sleep,
    ) as client:
        # 401 映射 AUTH_INVALID 且不重试
        with pytest.raises(AdapterError) as exc_401:
            await client.get("/auth-fail", max_retries=0)
        assert exc_401.value.code == AdapterErrorCode.AUTH_INVALID
        assert exc_401.value.upstream_status == 401
        assert exc_401.value.retryable is False

        # 429 触发 Retry-After 退避 2.0 秒后成功
        ok_resp = await client.get("/rate-limit-then-ok")
        assert ok_resp.json() == {"ok": True}
        assert sleep_calls == [2.0]

        # 429 不重试时保留 retry_after_ms=2000 与 RATE_LIMITED
        attempts["count"] = 0
        with pytest.raises(AdapterError) as exc_429:
            await client.get("/rate-limit-then-ok", max_retries=0)
        assert exc_429.value.code == AdapterErrorCode.RATE_LIMITED
        assert exc_429.value.retry_after_ms == 2000
        assert exc_429.value.retryable is True

        # 504 映射 UPSTREAM_TIMEOUT
        with pytest.raises(AdapterError) as exc_504:
            await client.get("/gateway-timeout", max_retries=0)
        assert exc_504.value.code == AdapterErrorCode.UPSTREAM_TIMEOUT
        assert exc_504.value.upstream_status == 504

        # httpx 超时异常映射 UPSTREAM_TIMEOUT 且脱敏 URL 查询参数
        with pytest.raises(AdapterError) as exc_timeout:
            await client.get("/connect-timeout", max_retries=0)
        assert exc_timeout.value.code == AdapterErrorCode.UPSTREAM_TIMEOUT
        assert "secret_query_val" not in exc_timeout.value.message


class _Counting5MiBStream(httpx.AsyncByteStream):
    """生成 5 MiB 流式数据并精确统计实际被读取的字节数。"""

    def __init__(self, chunk_size: int = 16 * 1024, total_bytes: int = 5 * 1024 * 1024) -> None:
        self.chunk_size = chunk_size
        self.total_bytes = total_bytes
        self.bytes_yielded = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        sent = 0
        chunk = b"X" * self.chunk_size
        while sent < self.total_bytes:
            step = min(self.chunk_size, self.total_bytes - sent)
            self.bytes_yielded += step
            sent += step
            yield chunk[:step]


async def test_safe_http_client_truncates_5mib_stream_without_oom() -> None:
    err_stream = _Counting5MiBStream()
    ok_stream = _Counting5MiBStream()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/huge-error":
            return httpx.Response(502, stream=err_stream)
        return httpx.Response(200, stream=ok_stream)

    transport = httpx.MockTransport(handler)
    async with SafeHttpClient(
        base_url="https://api.example.invalid",
        transport=transport,
        max_body_bytes=64 * 1024,
        max_error_bytes=16 * 1024,
        max_retries=0,
    ) as client:
        # 5 MiB HTTP 502 错误流必须在 16 KiB（含单块对齐）立即停止读取并映射 UPSTREAM_UNAVAILABLE
        with pytest.raises(AdapterError) as exc_err:
            await client.get("/huge-error")
        assert exc_err.value.code == AdapterErrorCode.UPSTREAM_UNAVAILABLE
        assert exc_err.value.upstream_status == 502
        assert "[truncated]" in exc_err.value.message
        assert err_stream.bytes_yielded <= 32 * 1024

        # 5 MiB HTTP 200 超大响应流默认同样在 max_body_bytes 处安全中断并抛 UPSTREAM_UNAVAILABLE
        with pytest.raises(AdapterError) as exc_200:
            await client.get("/huge-ok")
        assert exc_200.value.code == AdapterErrorCode.UPSTREAM_UNAVAILABLE
        assert ok_stream.bytes_yielded <= 80 * 1024

        # 允许截断返回时，返回 body 精确等于 max_body_bytes 且 truncated=True
        ok_stream_soft = _Counting5MiBStream()

        def handler_soft(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=ok_stream_soft)

        async with SafeHttpClient(
            base_url="https://api.example.invalid",
            transport=httpx.MockTransport(handler_soft),
            max_body_bytes=32 * 1024,
            raise_on_truncated=False,
        ) as soft_client:
            data = await soft_client.get("/huge-ok-soft")
            assert data.truncated is True
            assert len(data.body) == 32 * 1024
            assert ok_stream_soft.bytes_yielded <= 48 * 1024


async def test_im_non_ascii_and_timestamp_hardening_and_retry_after_edge_cases() -> None:
    from datetime import UTC, datetime

    # 1. 非 ASCII 挑战令牌必须返回 401 AdapterError，绝不抛 TypeError
    with pytest.raises(AdapterError) as exc_chal:
        handle_challenge_request(
            {"type": "url_verification", "token": "你好世界", "challenge": "ch_1"},
            expected_token="verify_tok_123",
        )
    assert exc_chal.value.code == AdapterErrorCode.AUTH_INVALID
    assert exc_chal.value.http_status == 401

    # 2. 非 ASCII HMAC 签名优雅返回 False
    assert (
        verify_hmac_sha256_hex("im-secret", "v0:1000:hello", "v0=你好签名", prefix="v0=")
        is False
    )
    assert verify_hmac_sha256_hex("im-secret", "payload", "非ASCII") is False

    # 3. 5000 位整数、超 20 位整数、非 ASCII 数字、负整数字符串及负整型均返回 400
    for bad_ts in ("9" * 5000, "1" * 21, "١٨٠٠٠٠٠٠٠٠", "-100", -100, True):
        with pytest.raises(AdapterError) as exc_ts:
            verify_timestamp_window(bad_ts, now=0)
        assert exc_ts.value.code == AdapterErrorCode.PROTOCOL_ERROR
        assert exc_ts.value.http_status == 400

    # 4. parse_retry_after_ms 拒绝非有限浮点，极大有限值封顶，缺省时区日期强制按 UTC 解析
    for non_finite in ("inf", "-inf", "Infinity", "nan", "NaN", "1e500"):
        assert parse_retry_after_ms(non_finite) is None

    capped = parse_retry_after_ms("1e308")
    assert isinstance(capped, int) and capped > 0

    fixed_now = datetime(2015, 10, 21, 7, 27, 55, tzinfo=UTC).timestamp()
    assert parse_retry_after_ms("Wed, 21 Oct 2015 07:28:00 GMT", now=fixed_now) == 5000
    assert parse_retry_after_ms("Wed, 21 Oct 2015 07:28:00", now=fixed_now) == 5000

    # 5. SafeHttpClient 遇到 Retry-After: inf 时不崩溃，映射标准 RATE_LIMITED
    def inf_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "inf"}, text="too many requests")

    async with SafeHttpClient(
        base_url="https://api.example.invalid",
        transport=httpx.MockTransport(inf_handler),
        max_retries=0,
    ) as client:
        with pytest.raises(AdapterError) as exc_429:
            await client.get("/rate-limit-inf")
        assert exc_429.value.code == AdapterErrorCode.RATE_LIMITED
        assert exc_429.value.retry_after_ms is None
        assert exc_429.value.upstream_status == 429

    # 6. SafeHttpClient 上游 400 JSON 错误体脱敏且保留正常报错描述
    def bad_json_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": "invalid credentials",
                "x-api-key": "real_secret_key_xyz",
                "client_secret": "cs_secret_987",
            },
        )

    async with SafeHttpClient(
        base_url="https://api.example.invalid",
        transport=httpx.MockTransport(bad_json_handler),
        max_retries=0,
    ) as client:
        with pytest.raises(AdapterError) as exc_400:
            await client.get("/bad-json-auth")
        assert exc_400.value.code == AdapterErrorCode.PROTOCOL_ERROR
        assert exc_400.value.upstream_status == 400
        err_dict = exc_400.value.to_dict()
        assert "real_secret_key_xyz" not in err_dict["message"]
        assert "cs_secret_987" not in err_dict["message"]
        assert '"error":"invalid credentials"' in err_dict["message"] or (
            '"error": "invalid credentials"' in err_dict["message"]
        )
