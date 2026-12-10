"""校验 Coze 错误码映射（401/403/429/5xx/业务码）与双层零凭据泄露防线。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from botbod_adapter_coze import (
    CozeAdapter,
    CozeConfig,
    map_coze_business_code,
    map_coze_http_error,
    sanitize_coze_text,
)
from botbod_adapter_sdk import (
    AdapterError,
    AdapterErrorCode,
    AsyncQueueEventSink,
    EventType,
    TurnContext,
    TurnModality,
)

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from _coze_test_harness import (  # noqa: E402
    LocalCozeHttpServer,
    assert_valid_error_envelope,
    assert_valid_outbound_event,
)


def test_coze_http_and_business_error_mappings() -> None:
    """校验 HTTP 状态码、Retry-After 与 Coze 业务码完整映射且全量通过 errors.schema.json。"""
    secret_tok = "raw_unprefixed_secret_987654321"
    jwt_tok = "eyJhbGciOiJIUzI1NiJ9.eyJ1aWQiOiI0MiJ9.superSecretSigValue"

    err_401 = map_coze_http_error(
        401,
        f'{{"code": 4100, "msg": "bad token {secret_tok}"}}',
        secrets=[secret_tok],
    )
    d401 = assert_valid_error_envelope(err_401)
    assert d401["code"] == AdapterErrorCode.AUTH_INVALID
    assert d401["retryable"] is False
    assert secret_tok not in d401["message"]

    err_429 = map_coze_http_error(
        429,
        '{"code": 4015, "msg": "rate limited"}',
        retry_after_header="3.5",
    )
    d429 = assert_valid_error_envelope(err_429)
    assert d429["code"] == AdapterErrorCode.RATE_LIMITED
    assert d429["retryable"] is True
    assert d429["retry_after_ms"] == 3500

    err_exp = map_coze_business_code(4102, f"expired {jwt_tok}", secrets=[secret_tok])
    d_exp = assert_valid_error_envelope(err_exp)
    assert d_exp["code"] == AdapterErrorCode.AUTH_EXPIRED
    assert jwt_tok not in d_exp["message"]

    err_403 = map_coze_http_error(403, '{"code": 4200, "msg": "no scope"}')
    assert assert_valid_error_envelope(err_403)["code"] == AdapterErrorCode.PERMISSION_DENIED

    err_503 = map_coze_http_error(503, "upstream busy")
    d503 = assert_valid_error_envelope(err_503)
    assert d503["code"] == AdapterErrorCode.UPSTREAM_UNAVAILABLE
    assert d503["retryable"] is True

    cleaned = sanitize_coze_text(
        f"Authorization: Bearer {secret_tok} and jwt={jwt_tok} pat_abc123456789",
        secrets=[secret_tok],
    )
    assert secret_tok not in cleaned
    assert jwt_tok not in cleaned
    assert "pat_abc123456789" not in cleaned


async def test_sse_401_and_429_redacted_end_to_end(
    coze_http_server: LocalCozeHttpServer,
) -> None:
    """校验运行期 401 与 429 响应正确发射 task_error 且事件全载荷零明文泄露。"""
    bad_pat = "pat_e2e_invalid_secret_do_not_leak"
    adapter_401 = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "access_token": bad_pat,
        }
    )
    sink = AsyncQueueEventSink()
    await adapter_401.subscribe_events(sink)
    try:
        ack = await adapter_401.dispatch_turn(
            TurnContext(
                turn_id="turn-401",
                node_id="node-401",
                bot_id="coze",
                session_id="sess-401",
                modality=TurnModality.TEXT,
                text="测试 401",
            )
        )
        await adapter_401.wait_for_task(ack.task_id, timeout_s=5.0)
        events = sink.drain()
        for ev in events:
            dumped = json.dumps(assert_valid_outbound_event(ev), ensure_ascii=False)
            assert bad_pat not in dumped
        err_ev = next(ev for ev in events if ev.event_type == EventType.TASK_ERROR)
        assert err_ev.payload.code == AdapterErrorCode.AUTH_INVALID
    finally:
        await adapter_401.close()

    coze_http_server.fault_status_code = 429
    coze_http_server.retry_after_header = "2"
    adapter_429 = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "access_token": coze_http_server.access_token,
        }
    )
    sink_429 = AsyncQueueEventSink()
    await adapter_429.subscribe_events(sink_429)
    try:
        ack = await adapter_429.dispatch_turn(
            TurnContext(
                turn_id="turn-429",
                node_id="node-429",
                bot_id="coze",
                session_id="sess-429",
                modality=TurnModality.TEXT,
                text="测试 429",
            )
        )
        await adapter_429.wait_for_task(ack.task_id, timeout_s=5.0)
        events_429 = sink_429.drain()
        err_ev_429 = next(ev for ev in events_429 if ev.event_type == EventType.TASK_ERROR)
        err_dict_429 = assert_valid_error_envelope(err_ev_429.payload)
        assert err_dict_429["code"] == AdapterErrorCode.RATE_LIMITED
        assert err_dict_429["retryable"] is True
        assert err_dict_429["retry_after_ms"] == 2000
    finally:
        await adapter_429.close()


def test_config_validation_and_invalid_url_redact_refresh_and_access_tokens() -> None:
    """校验配置校验异常与非法 URL 查询参数报错均对 refresh_token 及无前缀密钥完全脱敏。"""
    raw_access = "raw_access_no_prefix_11223344"
    raw_refresh = "raw_refresh_no_prefix_55667788"

    # 1. 模型参数校验失败时脱敏 refresh_token 与 access_token
    with pytest.raises(AdapterError) as exc_val:
        CozeConfig.from_mapping(
            {
                "access_token": raw_access,
                "refresh_token": raw_refresh,
                "request_timeout_s": f"invalid_float_{raw_refresh}",
            }
        )
    err_val = assert_valid_error_envelope(exc_val.value)
    assert err_val["code"] == AdapterErrorCode.INVALID_TURN_CONTEXT
    assert raw_refresh not in err_val["message"]
    assert raw_access not in err_val["message"]

    # 2. 非法 HTTP URL 查询参数携带无前缀 access_token / refresh_token 时完全脱敏
    with pytest.raises(AdapterError) as exc_http:
        CozeConfig.from_mapping(
            {
                "api_base_url": f"ftp://bad.coze.local/api?a={raw_access}&r={raw_refresh}",
                "access_token": raw_access,
                "refresh_token": raw_refresh,
            }
        )
    err_http = assert_valid_error_envelope(exc_http.value)
    assert err_http["code"] == AdapterErrorCode.INVALID_TURN_CONTEXT
    assert raw_access not in err_http["message"]
    assert raw_refresh not in err_http["message"]

    # 3. 非法 WS URL 查询参数携带无前缀令牌时完全脱敏
    with pytest.raises(AdapterError) as exc_ws:
        CozeConfig.from_mapping(
            {
                "api_base_url": "https://api.coze.cn",
                "ws_base_url": f"gopher://bad.ws.local/rt?sec={raw_refresh}",
                "access_token": raw_access,
                "refresh_token": raw_refresh,
            }
        )
    err_ws = assert_valid_error_envelope(exc_ws.value)
    assert err_ws["code"] == AdapterErrorCode.INVALID_TURN_CONTEXT
    assert raw_refresh not in err_ws["message"]
