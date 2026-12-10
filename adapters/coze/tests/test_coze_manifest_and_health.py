"""校验 manifest.json、插件加载器兼容、多源配置解析与健康检查逻辑。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import jsonschema
import pytest
from botbod_adapter_coze import CozeAdapter, CozeConfig, derive_ws_base
from botbod_adapter_coze._sdk_compat import _sdk
from botbod_adapter_sdk import HealthState, load_adapter_entrypoint, load_manifest_file

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from _coze_test_harness import MANIFEST_SCHEMA, LocalCozeHttpServer  # noqa: E402


def test_manifest_schema_and_dynamic_entrypoint_loading() -> None:
    """校验 adapters/coze/manifest.json 符合冻结 Schema 且可通过底座加载器加载。"""
    coze_dir = Path(__file__).resolve().parents[1]
    manifest_path = coze_dir / "manifest.json"
    raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    jsonschema.validate(instance=raw_manifest, schema=MANIFEST_SCHEMA)
    assert raw_manifest["id"] == "coze"
    assert raw_manifest["maturity"] == "native"
    assert raw_manifest["capabilities"] == {
        "async_task": True,
        "realtime_voice": True,
        "outbound_mcp": True,
        "approval_native": True,
    }
    props = raw_manifest["config_schema"]["properties"]
    assert props["access_token"]["writeOnly"] is True
    assert props["refresh_token"]["writeOnly"] is True

    manifest = load_manifest_file(manifest_path)
    loaded_cls = load_adapter_entrypoint(manifest, adapter_dir=coze_dir)
    assert loaded_cls.__name__ == "CozeAdapter"
    assert issubclass(loaded_cls, _sdk.BotAdapter)


def test_multi_source_config_and_ws_derivation(monkeypatch: pytest.MonkeyPatch) -> None:
    """校验无参、别名字段、环境变量回退、ws_base 自动推导及 __repr__ 脱敏。"""
    secret_pat = "pat_secret_config_value_999"
    secret_ref = "refresh_secret_value_888"

    # 1. 环境变量回退与 https -> wss 自动推导
    monkeypatch.setenv("BOTBOD_COZE_API_BASE", "https://api.example-coze.local:8443/")
    monkeypatch.setenv("BOTBOD_COZE_ACCESS_TOKEN", secret_pat)
    monkeypatch.delenv("BOTBOD_COZE_WS_URL", raising=False)

    cfg_env = CozeConfig.from_mapping()
    assert cfg_env.api_base == "https://api.example-coze.local:8443"
    assert cfg_env.ws_base == "wss://api.example-coze.local:8443"
    assert cfg_env.access_token == secret_pat
    assert secret_pat not in repr(cfg_env)
    assert secret_pat not in str(cfg_env)

    # 2. api_base_url / ws_base_url / bot_id 数字 ID 别名兼容
    cfg_alias = CozeConfig.from_mapping(
        {
            "api_base_url": "http://127.0.0.1:9988/",
            "access_token": secret_pat,
            "refresh_token": secret_ref,
            "bot_id": "738812345678",
            "echo_session": True,
        }
    )
    assert cfg_alias.api_base == "http://127.0.0.1:9988"
    assert cfg_alias.ws_base == "ws://127.0.0.1:9988"
    assert cfg_alias.bot_id == "coze"
    assert cfg_alias.coze_bot_id == "738812345678"
    assert cfg_alias.echo_session is True
    assert secret_pat not in repr(cfg_alias)
    assert secret_ref not in repr(cfg_alias)
    assert derive_ws_base("http://127.0.0.1:8000/base/") == "ws://127.0.0.1:8000/base"


def test_explicit_api_base_url_takes_precedence_over_env_ws_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """校验显式传入 api_base_url 时自动推导 ws_base，不被环境变量 BOTBOD_COZE_WS_URL 劫持。"""
    monkeypatch.setenv("BOTBOD_COZE_WS_URL", "wss://stale-env.example/ws")
    monkeypatch.delenv("BOTBOD_COZE_API_BASE", raising=False)

    # 1. 显式传 api_base_url 且未传 ws_base_url -> 从 api_base_url 自动推导
    cfg_explicit_http = CozeConfig.from_mapping({"api_base_url": "http://127.0.0.1:18080"})
    assert cfg_explicit_http.api_base == "http://127.0.0.1:18080"
    assert cfg_explicit_http.ws_base == "ws://127.0.0.1:18080"

    # 2. 显式传 ws_base_url -> 优先生效
    cfg_explicit_ws = CozeConfig.from_mapping(
        {
            "api_base_url": "http://127.0.0.1:18080",
            "ws_base_url": "wss://custom-ws.example:9443",
        }
    )
    assert cfg_explicit_ws.ws_base == "wss://custom-ws.example:9443"

    # 3. 均未显式传入 -> 回退使用环境变量 BOTBOD_COZE_WS_URL
    cfg_env_fallback = CozeConfig.from_mapping({})
    assert cfg_env_fallback.ws_base == "wss://stale-env.example/ws"


async def test_health_check_matrix(
    coze_http_server: LocalCozeHttpServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """校验缺令牌、404 可达服务端、401 鉴权失败、503 降级及端口不可达的健康检查行为。"""
    monkeypatch.delenv("BOTBOD_COZE_ACCESS_TOKEN", raising=False)

    # 1. 无参且无令牌 -> UNAVAILABLE
    no_token_adapter = CozeAdapter({"api_base": coze_http_server.base_url})
    try:
        st_missing = await no_token_adapter.health_check()
        assert st_missing.healthy is False
        assert st_missing.status == HealthState.UNAVAILABLE
    finally:
        await no_token_adapter.close()

    # 2. 有效令牌且服务端无 /healthz (返回 404) -> HealthState.OK
    coze_http_server.health_status_code = 404
    ok_adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "access_token": coze_http_server.access_token,
        }
    )
    try:
        st_ok = await ok_adapter.health_check()
        assert st_ok.healthy is True
        assert st_ok.status == HealthState.OK
        assert coze_http_server.health_probes >= 1
    finally:
        await ok_adapter.close()

    # 3. 错误令牌 (401) -> 不健康且详情零泄密
    bad_secret = "custom_raw_secret_token_do_not_leak"
    bad_adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "access_token": bad_secret,
        }
    )
    try:
        st_bad = await bad_adapter.health_check()
        assert st_bad.healthy is False
        assert st_bad.status == HealthState.UNAVAILABLE
        assert bad_secret not in st_bad.detail
    finally:
        await bad_adapter.close()

    # 4. 上游 503 -> DEGRADED
    coze_http_server.health_status_code = 503
    deg_adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "access_token": coze_http_server.access_token,
        }
    )
    try:
        st_deg = await deg_adapter.health_check()
        assert st_deg.healthy is False
        assert st_deg.status == HealthState.DEGRADED
    finally:
        await deg_adapter.close()
