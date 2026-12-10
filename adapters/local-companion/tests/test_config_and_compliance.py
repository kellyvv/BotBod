"""本地伴侣守护桥配置优先级、零凭据合规守卫、物理零网络依赖与清单加载测试。"""

from __future__ import annotations

import ast
import json
import tomllib
from pathlib import Path
from typing import Any

import pytest
from _local_companion_test_helpers import make_turn
from botbod_adapter_local_companion import (
    DEFAULT_BOT_ID,
    DEFAULT_SOCKET_PATH,
    ENV_SOCKET_PATH,
    LocalCompanionAdapter,
    LocalCompanionConfig,
    redact_companion_text,
)
from botbod_adapter_sdk import (
    AdapterError,
    AdapterErrorCode,
    BotAdapter,
    load_adapters,
    validate_manifest_data,
)
from botbod_adapter_sdk import (
    BotAdapter as CanonicalBotAdapter,
)
from jsonschema import Draft202012Validator

from adapters._sdk import BotAdapter as AliasBotAdapter


def test_socket_path_resolution_priority() -> None:
    """验证 socket_path 优先级：显式入参 > 配置项 > 环境变量 > 默认路径。"""
    env_custom = {ENV_SOCKET_PATH: "/tmp/bb_env.sock"}

    cfg_explicit = LocalCompanionConfig.from_mapping(
        {"socket_path": "/tmp/cfg.sock"},
        socket_path="/tmp/arg.sock",
        env=env_custom,
    )
    assert cfg_explicit.socket_path == Path("/tmp/arg.sock")

    cfg_dict = LocalCompanionConfig.from_mapping(
        {"socket_path": "unix:///tmp/cfg_u.sock"},
        env=env_custom,
    )
    assert cfg_dict.socket_path == Path("/tmp/cfg_u.sock")

    cfg_env = LocalCompanionConfig.from_mapping({}, env=env_custom)
    assert cfg_env.socket_path == Path("/tmp/bb_env.sock")

    cfg_default = LocalCompanionConfig.from_mapping({}, env={})
    assert cfg_default.socket_path == Path(DEFAULT_SOCKET_PATH)
    assert cfg_default.socket_path == Path("/run/botbod-companion/companion.sock")
    assert cfg_default.bot_id == DEFAULT_BOT_ID == "local-companion"


@pytest.mark.asyncio
async def test_forbidden_credentials_and_remote_urls_rejected_without_leak() -> None:
    """注入敏感令牌或远程网络地址时立即脱敏拒收，绝不回退外连。"""
    injected_token = "pat_" + ("x" * 24)

    # 1. 配置字典注入敏感令牌
    with pytest.raises(AdapterError) as exc_cfg:
        LocalCompanionConfig.from_mapping({"token": injected_token}, env={})
    assert exc_cfg.value.code == AdapterErrorCode.AUTH_INVALID
    assert injected_token not in exc_cfg.value.message

    # 2. 适配器初始化阶段安全锁定，健康检查与派活全部脱敏拒收
    adapter = LocalCompanionAdapter(
        {"socket_path": "/tmp/unused.sock", "token": injected_token},
        env={},
    )
    health = await adapter.health_check()
    assert health.healthy is False
    assert health.status.value == "unavailable"
    assert injected_token not in health.detail

    with pytest.raises(AdapterError) as exc_dispatch:
        await adapter.dispatch_turn(make_turn())
    assert exc_dispatch.value.code == AdapterErrorCode.AUTH_INVALID
    assert injected_token not in exc_dispatch.value.message

    # 3. 违禁凭据环境变量注入同样拒收
    with pytest.raises(AdapterError) as exc_env:
        LocalCompanionConfig.from_mapping(
            {},
            env={"BOTBOD_LOCAL_COMPANION_SDK_TOKEN": injected_token},
        )
    assert exc_env.value.code == AdapterErrorCode.AUTH_INVALID
    assert injected_token not in exc_env.value.message

    # 4. 远程 URL 或外部域名注入拒收，且绝不在异常文案中回显远程地址
    for domain in ("api.example.com", "companion.example.org", "cloud.internal.net"):
        bad_url = f"https://{domain}/api/v1"
        with pytest.raises(AdapterError) as exc_url:
            LocalCompanionConfig.from_mapping({"socket_path": bad_url}, env={})
        assert exc_url.value.code == AdapterErrorCode.PERMISSION_DENIED
        assert domain not in exc_url.value.message.lower()

        with pytest.raises(AdapterError) as exc_endpoint:
            LocalCompanionConfig.from_mapping({"api_url": bad_url}, env={})
        assert exc_endpoint.value.code == AdapterErrorCode.PERMISSION_DENIED
        assert domain not in exc_endpoint.value.message.lower()


def test_zero_network_library_imports_in_adapter_source(adapter_dir: Path) -> None:
    """AST 静态校验：插件源码物理零导入 httpx/websockets/aiohttp/requests/urllib.request。"""
    forbidden_modules = {"httpx", "websockets", "aiohttp", "requests", "urllib3"}
    src_root = adapter_dir / "src" / "botbod_adapter_local_companion"
    py_files = list(src_root.glob("*.py"))
    assert len(py_files) >= 5

    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top not in forbidden_modules, f"{py_file.name} 非法导入 {alias.name}"
                    assert alias.name != "urllib.request"
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                assert top not in forbidden_modules, f"{py_file.name} 非法导入 {node.module}"
                assert not node.module.startswith("urllib.request")


def test_manifest_schema_and_dynamic_loader(
    repo_root: Path,
    adapter_dir: Path,
    spec_v1_dir: Path,
) -> None:
    """校验 manifest.json 严格符合规范契约，且可通过 load_adapters 动态发现并加载入口类。"""
    assert CanonicalBotAdapter is AliasBotAdapter

    manifest_raw = (adapter_dir / "manifest.json").read_text(encoding="utf-8")
    manifest_data: dict[str, Any] = json.loads(manifest_raw)
    spec_schema = json.loads((spec_v1_dir / "manifest.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(spec_schema).validate(manifest_data)

    assert manifest_data["schema_version"] == "1.0"
    assert manifest_data["id"] == "local-companion"
    assert manifest_data["display_name"] == "本地伴侣守护桥（Unix 套接字）"
    assert manifest_data["maturity"] == "companion-sdk"
    assert manifest_data["capabilities"] == {
        "async_task": True,
        "realtime_voice": False,
        "outbound_mcp": True,
        "approval_native": True,
    }

    # 核对所有涉密/令牌检测字段均具备 writeOnly: true
    props = manifest_data["config_schema"]["properties"]
    for secret_key in ("token", "sdk_token", "access_token", "api_key"):
        assert props[secret_key]["writeOnly"] is True

    # 核对与 spec/test-vectors/vectors/adapter_abi_cases.json 完全一致
    vectors = json.loads(
        (repo_root / "spec" / "test-vectors" / "vectors" / "adapter_abi_cases.json").read_text(
            encoding="utf-8"
        )
    )
    vec_local = next(m for m in vectors["valid_manifests"] if m["id"] == "local-companion")
    for key in ("schema_version", "id", "display_name", "version", "maturity", "compatible_hub"):
        assert manifest_data[key] == vec_local[key]
    assert manifest_data["capabilities"] == vec_local["capabilities"]
    assert manifest_data["capabilities"]["realtime_voice"] is False

    validated = validate_manifest_data(manifest_data, schema=spec_schema)
    assert validated.id == "local-companion"

    # 通过公共底座 load_adapters 动态发现并加载入口类
    load_res = load_adapters(repo_root / "adapters", hub_version="0.1.0", require_entrypoint=True)
    loaded_local = next(
        (item for item in load_res.loaded if item.manifest.id == "local-companion"),
        None,
    )
    assert loaded_local is not None, f"未能加载 local-companion，skipped={load_res.skipped}"
    assert issubclass(loaded_local.adapter_cls, BotAdapter)
    assert loaded_local.adapter_cls is LocalCompanionAdapter


def test_remote_hosts_schemes_relative_paths_and_camel_keys_rejected(adapter_dir: Path) -> None:
    """拦截无协议头远程主机、相对/穿越路径、非 unix:// 协议与驼峰敏感键。"""
    # 1. pyproject.toml 显式包包含校验
    pyproject_data = tomllib.loads((adapter_dir / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject_data["project"]["name"] == "botbod-adapter-local-companion"
    assert pyproject_data["tool"]["setuptools"]["packages"]["find"]["include"] == [
        "botbod_adapter_local_companion*"
    ]

    # 2. 无协议头远程主机地址（大小写变体、端口、子路径、嵌套结构、键名及 socket_path）
    for variant in (
        "api.example.com",
        "API.EXAMPLE.COM",
        "api.example.com:443/v1/chat",
        "127.0.0.1:8080",
        "localhost:9000/rpc",
    ):
        with pytest.raises(AdapterError) as exc_sock:
            LocalCompanionConfig.from_mapping({}, socket_path=variant, env={})
        assert exc_sock.value.code == AdapterErrorCode.PERMISSION_DENIED
        assert variant.lower() not in exc_sock.value.message.lower()

        with pytest.raises(AdapterError) as exc_nested:
            LocalCompanionConfig.from_mapping({"nested": [{"target": variant}]}, env={})
        assert exc_nested.value.code == AdapterErrorCode.PERMISSION_DENIED
        assert variant.lower() not in exc_nested.value.message.lower()

        with pytest.raises(AdapterError) as exc_key:
            LocalCompanionConfig.from_mapping({variant: "enabled"}, env={})
        assert exc_key.value.code == AdapterErrorCode.PERMISSION_DENIED
        assert variant.lower() not in exc_key.value.message.lower()

    # 3. 违禁令牌出现在配置键名中同样拒收且不泄露原文
    bad_tok = "tok_" + ("Q" * 20)
    with pytest.raises(AdapterError) as exc_tok_key:
        LocalCompanionConfig.from_mapping({bad_tok: "1"}, env={})
    assert exc_tok_key.value.code == AdapterErrorCode.AUTH_INVALID
    assert bad_tok not in exc_tok_key.value.message

    # 4. 除 unix:// 之外的所有协议前缀、相对路径与路径穿越均拦截
    for bad_sock in (
        "ftp://example.com/a.sock",
        "file:///tmp/a.sock",
        "tls://127.0.0.1:443",
        "udp://127.0.0.1:9999",
        "relative/companion.sock",
        "/tmp/../etc/companion.sock",
    ):
        with pytest.raises(AdapterError) as exc_scheme:
            LocalCompanionConfig.from_mapping({}, socket_path=bad_sock, env={})
        assert exc_scheme.value.code == AdapterErrorCode.PERMISSION_DENIED

    # 5. 驼峰与常见敏感键名拦截
    for cred_key in ("sdkToken", "accessToken", "auth_token", "private_key", "privateKey"):
        with pytest.raises(AdapterError) as exc_cred:
            LocalCompanionConfig.from_mapping({cred_key: "secret-value"}, env={})
        assert exc_cred.value.code == AdapterErrorCode.AUTH_INVALID

    for remote_key in ("apiUrl", "noiseHost", "remoteUrl"):
        with pytest.raises(AdapterError) as exc_remote:
            LocalCompanionConfig.from_mapping({remote_key: "local-alias"}, env={})
        assert exc_remote.value.code == AdapterErrorCode.PERMISSION_DENIED


def test_adapter_preserves_config_when_overriding_socket_path() -> None:
    """同时传入 LocalCompanionConfig 与 socket_path / extra_kwargs 时保留其余已配置字段。"""
    base_cfg = LocalCompanionConfig.from_mapping(
        {
            "socket_path": "/tmp/original.sock",
            "max_line_bytes": 2048,
            "reply_wait_s": 12.0,
            "connect_timeout_s": 1.5,
            "heartbeat_interval_s": 10.0,
        },
        env={},
    )
    adapter = LocalCompanionAdapter(
        base_cfg,
        socket_path="/tmp/override.sock",
        request_timeout_s=9.0,
        env={},
    )
    assert adapter.config is not None
    assert adapter.config.socket_path == Path("/tmp/override.sock")
    assert adapter.config.max_line_bytes == 2048
    assert adapter.config.reply_wait_s == 12.0
    assert adapter.config.connect_timeout_s == 1.5
    assert adapter.config.heartbeat_interval_s == 10.0
    assert adapter.config.request_timeout_s == 9.0


def test_case_insensitive_token_redaction_and_extended_credential_keys() -> None:
    """验证大小写混合裸露令牌脱敏以及 x_api_key / oauth_token 扩展敏感键拦截。"""
    upper_tok = "TOK_" + ("A" * 24)
    mixed_tok = "Sk_" + ("bB" * 12)
    redacted = redact_companion_text(
        f"err1={upper_tok} err2={mixed_tok} url=https://remote.example.com/secret"
    )
    assert upper_tok not in redacted
    assert mixed_tok not in redacted
    assert "remote.example.com" not in redacted
    assert "***" in redacted

    extended_keys = (
        "x_api_key",
        "xapikey",
        "xApiKey",
        "X-API-Key",
        "oauth_token",
        "oauthToken",
        "oauthtoken",
        "OAuthToken",
    )
    for key in extended_keys:
        with pytest.raises(AdapterError) as exc_info:
            LocalCompanionConfig.from_mapping({key: "secret-value"}, env={})
        assert exc_info.value.code == AdapterErrorCode.AUTH_INVALID
