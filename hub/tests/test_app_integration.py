"""BotBod M3-4 中枢总装配、双模式/TLS 启动入口与全链路集成测试套件。"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
import websockets
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field

from botbod_hub.app import (
    build_hub_runtime,
    create_app,
    install_redacting_log_filters,
    load_hub_config,
    load_runtime_config,
)
from botbod_hub.config import ConfigError, load_config
from botbod_hub.core.errors import CoreError, CoreErrorCode
from botbod_hub.core.models import AdapterError, AdapterErrorCode
from botbod_hub.gateways import (
    BbpLiteGatewayConfig,
    BbpLiteSession,
    BbpLiteSessionManager,
    BbpLiteTranslator,
    GatewayMountResult,
    ProvisioningTokenService,
    create_bbp_lite_router,
    create_provisioning_router,
    get_or_create_token_service,
    register_all_gateways,
)
from botbod_hub.media.errors import MediaErrorCode, MediaPipelineError
from botbod_hub.provisioning import ProvisioningAuthError
from botbod_hub.registry.errors import RegistryError, RegistryErrorCode
from botbod_hub.security.errors import InternalSecurityErrorCode, SecurityPolicyError
from botbod_hub.security.ledger import verify_ledger

REPO_ROOT = Path(__file__).resolve().parents[2]
HUB_SRC_DIR = REPO_ROOT / "hub" / "src"


def _alloc_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_port_released(host: str, port: int, timeout_s: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.2)
            if sock.connect_ex((host, port)) != 0:
                return True
        time.sleep(0.05)
    return False


def _generate_rsa_keypair() -> tuple[rsa.RSAPrivateKey, str]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_pem = (
        private_key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("ascii")
    )
    return private_key, public_pem


def _mint_rs256_jwt(
    private_key: rsa.RSAPrivateKey,
    *,
    bot_id: str = "echo-probe",
    scopes: tuple[str, ...] = (
        "physical:read",
        "physical:speak",
        "physical:ui",
        "physical:approve",
        "physical:camera",
    ),
) -> str:
    now = int(time.time())
    claims = {
        "sub": "integration-tester",
        "bot_id": bot_id,
        "scope": " ".join(scopes),
        "scopes": list(scopes),
        "iat": now,
        "exp": now + 3600,
        "jti": uuid.uuid4().hex,
    }
    return jwt.encode(claims, private_key, algorithm="RS256")


def _generate_self_signed_tls(cert_dir: Path) -> tuple[Path, Path, Path]:
    """生成用于本机集成实测的自签 CA 与带 127.0.0.1 SAN 的服务端证书。"""
    cert_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)

    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "BotBod Test CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )

    srv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    srv_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    san = x509.SubjectAlternativeName(
        [
            x509.DNSName("localhost"),
            x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
        ]
    )
    srv_cert = (
        x509.CertificateBuilder()
        .subject_name(srv_name)
        .issuer_name(ca_name)
        .public_key(srv_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(san, critical=False)
        .sign(ca_key, hashes.SHA256())
    )

    ca_path = cert_dir / "ca.crt"
    cert_path = cert_dir / "server.crt"
    key_path = cert_dir / "server.key"

    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    cert_path.write_bytes(srv_cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        srv_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return ca_path, cert_path, key_path


def _write_probe_plugin(
    parent_dir: Path,
    *,
    bot_id: str = "echo-probe",
    compatible_hub: str = ">=0.1.0,<0.2.0",
    reply_prefix: str = "probe-reply",
) -> Path:
    """在指定目录创建符合 Adapter-ABI/1.0 的自包含真实插件。"""
    plugin_dir = parent_dir / bot_id
    plugin_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": "1.0",
        "id": bot_id,
        "display_name": f"探测插件-{bot_id}",
        "version": "1.0.0",
        "maturity": "experimental",
        "compatible_hub": compatible_hub,
        "entrypoint": "probe_mod:ProbePlugin",
        "capabilities": {
            "async_task": True,
            "realtime_voice": True,
            "outbound_mcp": True,
            "approval_native": False,
        },
    }
    (plugin_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    plugin_code = f'''"""用于集成测试的独立 Adapter-ABI/1.0 插件。"""
from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any


class ProbePlugin:
    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = dict(config or {{}})
        self._sinks: list[Any] = []

    async def health_check(self) -> dict[str, Any]:
        return {{"healthy": True, "status": "ok", "latency_ms": 1.0, "detail": "ready"}}

    async def dispatch_turn(self, turn_ctx: Any) -> dict[str, Any]:
        task_id = f"task-{{uuid.uuid4().hex[:10]}}"
        text = str(
            turn_ctx.get("text") if isinstance(turn_ctx, dict) else getattr(turn_ctx, "text", "")
            or ""
        )
        session_id = (
            turn_ctx["session_id"]
            if isinstance(turn_ctx, dict)
            else getattr(turn_ctx, "session_id", "default")
        )
        node_id = (
            turn_ctx["node_id"]
            if isinstance(turn_ctx, dict)
            else getattr(turn_ctx, "node_id", "default")
        )
        reply = "{reply_prefix}:" + text

        async def _emit() -> None:
            from botbod_hub.core.models import OutboundEvent

            await asyncio.sleep(0.01)
            for sink in list(self._sinks):
                events = [
                    OutboundEvent.text_delta(
                        bot_id="{bot_id}",
                        session_id=session_id,
                        task_id=task_id,
                        node_id=node_id,
                        text=reply,
                        final=True,
                    ),
                    OutboundEvent.task_done(
                        bot_id="{bot_id}",
                        session_id=session_id,
                        task_id=task_id,
                        node_id=node_id,
                        final_state="completed",
                        summary_text=reply,
                    ),
                ]
                for ev in events:
                    await sink.emit(ev)

        asyncio.create_task(_emit())
        return {{
            "accepted": True,
            "task_id": task_id,
            "status": "running",
            "accepted_at_ms": 1700000000000,
        }}

    async def cancel_task(self, task_id: str) -> dict[str, Any]:
        return {{"task_id": task_id, "cancelled": True, "final_state": "cancelled"}}

    async def submit_approval(self, approval_id: str, decision: dict[str, Any]) -> dict[str, Any]:
        del decision
        return {{"accepted": True, "approval_id": approval_id}}

    async def subscribe_events(self, sink: Any) -> None:
        self._sinks.append(sink)

    async def open_voice_stream(self, session: Any) -> dict[str, Any]:
        sid = (
            session.get("session_id", "x")
            if isinstance(session, dict)
            else getattr(session, "session_id", "x")
        )
        return {{"stream_id": f"vs-{{sid}}", "connected": True}}

    async def handle_webhook(
        self,
        headers: dict[str, str],
        raw_body: bytes,
    ) -> tuple[int, dict[str, Any]]:
        if headers.get("x-force-adapter-error") == "rate_limit":
            from botbod_hub.core.models import AdapterError, AdapterErrorCode

            raise AdapterError(
                AdapterErrorCode.RATE_LIMITED,
                "触发限流测试",
                retry_after_ms=1000,
            )
        parsed = json.loads(raw_body.decode("utf-8"))
        return 202, {{"accepted": True, "bot_id": "{bot_id}", "echo": parsed}}

    async def close(self) -> None:
        return None
'''
    (plugin_dir / "probe_mod.py").write_text(plugin_code, encoding="utf-8")
    return plugin_dir


async def _mcp_list_tools_over_http(
    client: httpx.AsyncClient,
    mcp_url: str,
    bearer_token: str,
) -> list[str]:
    """向真实 /mcp 端点发起 Streamable HTTP initialize + tools/list 并返回工具名称列表。"""
    headers = {
        "Authorization": f"Bearer {bearer_token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    init_resp = await client.post(
        mcp_url,
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "m3-4-integration", "version": "1.0.0"},
            },
        },
    )
    assert init_resp.status_code == 200, f"MCP initialize 失败: {init_resp.text}"
    session_id = init_resp.headers.get("mcp-session-id")
    assert session_id, "MCP initialize 响应缺失 Mcp-Session-Id"

    session_headers = {**headers, "Mcp-Session-Id": session_id}
    notif_resp = await client.post(
        mcp_url,
        headers=session_headers,
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert notif_resp.status_code in (200, 202, 204)

    list_resp = await client.post(
        mcp_url,
        headers=session_headers,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    assert list_resp.status_code == 200, f"tools/list 失败: {list_resp.text}"
    body_json = list_resp.json()
    tools = body_json["result"]["tools"]
    return [str(tool["name"]) for tool in tools]


async def _wait_for_healthz(
    url: str,
    proc: subprocess.Popen[bytes],
    *,
    ssl_ctx: ssl.SSLContext | None = None,
    timeout_s: float = 12.0,
) -> dict[str, Any]:
    verify_opt: ssl.SSLContext | bool = ssl_ctx if ssl_ctx is not None else True
    deadline = time.monotonic() + timeout_s
    last_err = ""
    async with httpx.AsyncClient(trust_env=False, verify=verify_opt, timeout=1.0) as client:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise AssertionError(f"中枢子进程提前退出: returncode={proc.returncode}")
            try:
                resp = await client.get(url)
                if resp.status_code == 200:
                    return dict(resp.json())
                last_err = f"status={resp.status_code} body={resp.text}"
            except Exception as exc:  # noqa: BLE001
                last_err = f"{type(exc).__name__}: {exc}"
            await asyncio.sleep(0.05)
    raise AssertionError(f"等待 {url} 就绪超时: {last_err}")


@contextlib.contextmanager
def _spawn_hub_subprocess(
    tmp_path: Path,
    *,
    env_overrides: Mapping[str, str],
) -> Any:
    stdout_path = tmp_path / "hub-stdout.log"
    stderr_path = tmp_path / "hub-stderr.log"
    base_env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(HUB_SRC_DIR),
        "PYTHONUNBUFFERED": "1",
    }
    base_env.update(env_overrides)

    with stdout_path.open("wb") as out_f, stderr_path.open("wb") as err_f:
        proc = subprocess.Popen(
            [sys.executable, "-m", "botbod_hub"],
            cwd=str(tmp_path),
            env=base_env,
            stdout=out_f,
            stderr=err_f,
        )
        try:
            yield proc, stdout_path, stderr_path
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3.0)


# ==============================================================================
# 1. 模块导入零副作用与网关聚合导出校验
# ==============================================================================


def test_import_botbod_hub_app_has_zero_side_effects() -> None:
    """在完全空的临时目录中导入 botbod_hub.app 不得创建任何文件、目录或连接。"""
    with tempfile.TemporaryDirectory() as empty_dir:
        res = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import pathlib, botbod_hub.app as m; "
                    "assert not isinstance(m.app, m.FastAPI); "
                    "assert list(pathlib.Path('.').iterdir()) == []"
                ),
            ],
            cwd=empty_dir,
            env={
                "PATH": os.environ.get("PATH", ""),
                "PYTHONPATH": str(HUB_SRC_DIR),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"零副作用导入检查失败: stdout={res.stdout} stderr={res.stderr}"
        assert list(Path(empty_dir).iterdir()) == []


def test_gateways_package_exports_and_shared_token_service(tmp_path: Path) -> None:
    """校验 gateways/__init__.py 聚合导出与 register_all_gateways 共享令牌服务。"""
    exported = (
        BbpLiteGatewayConfig,
        BbpLiteSession,
        BbpLiteSessionManager,
        BbpLiteTranslator,
        GatewayMountResult,
        ProvisioningTokenService,
        create_bbp_lite_router,
        create_provisioning_router,
        get_or_create_token_service,
        register_all_gateways,
    )
    assert all(obj is not None for obj in exported)

    cfg = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "db.sqlite3",
            "audit_ledger_path": tmp_path / "ledger.jsonl",
            "plugins_dir": tmp_path / "empty_plugins",
        },
    )
    runtime = build_hub_runtime(cfg)
    assert runtime.hub_core is runtime.core
    assert runtime.registry is runtime.core.registry
    assert runtime.media is runtime.core.media
    assert runtime.policy is runtime.core.policy
    assert runtime.approval_gate is runtime.core.approval_gate
    assert runtime.ledger is runtime.core.ledger
    assert runtime.router is runtime.core.router

    fastapi_app = FastAPI()
    mount_res = register_all_gateways(fastapi_app, runtime)
    assert mount_res.token_service is runtime.token_service
    assert mount_res.provisioning_router is not None
    assert mount_res.bbp_lite_router is not None
    assert get_or_create_token_service(runtime) is runtime.token_service

    def _collect_paths(routes: Any) -> set[str]:
        found: set[str] = set()
        for item in routes:
            path = getattr(item, "path", None)
            if isinstance(path, str):
                found.add(path)
            sub_router = getattr(item, "router", None) or getattr(item, "original_router", None)
            if sub_router is not None and hasattr(sub_router, "routes"):
                found.update(_collect_paths(sub_router.routes))
            if hasattr(item, "routes"):
                found.update(_collect_paths(item.routes))
        return found

    route_paths = _collect_paths(fastapi_app.routes)
    assert {
        "/device_token/mint",
        "/device_token/refresh",
        "/device/bots",
        "/v1/bbp-lite",
        "/ws/bbp-lite/v1",
    }.issubset(route_paths)
    assert "/fetch_vms" not in route_paths
    assert "/v1/noise" not in route_paths


# ==============================================================================
# 2. 配置归一化、PEM 预读、TLS 开关与多目录插件发现
# ==============================================================================


def test_load_runtime_config_aliases_pem_file_tls_and_multi_plugins_dir(tmp_path: Path) -> None:
    """验证全部别名环境变量、PEM 公钥预读、TLS 开关与多目录插件解析。"""
    assert load_hub_config is load_runtime_config

    _, public_pem = _generate_rsa_keypair()
    pem_path = tmp_path / "oauth_pub.pem"
    pem_path.write_text(public_pem, encoding="utf-8")

    dir_a = tmp_path / "plugins_a"
    dir_b = tmp_path / "plugins_b"
    dir_a.mkdir()
    dir_b.mkdir()

    cfg, plugin_dirs = load_runtime_config(
        env={
            "BOTBOD_DB_PATH": str(tmp_path / "hub.sqlite3"),
            "BOTBOD_AUDIT_JSONL_PATH": str(tmp_path / "alias-audit.jsonl"),
            "BOTBOD_OAUTH_PUBLIC_KEY": str(pem_path),
            "BOTBOD_PLUGINS_DIR": f"{dir_a}{os.pathsep}{dir_b},{dir_a}",
            "BOTBOD_ENABLED_BOTS": "echo-probe,grok-bot",
            "BOTBOD_DEFAULT_BOT_ID": "grok-bot",
            "BOTBOD_SOCKETS_DIR": str(tmp_path / "sockets"),
            "BOTBOD_REGISTRY_DIR": str(tmp_path / "registry"),
            "BOTBOD_TLS_ENABLED": "false",
            "BOTBOD_TLS_CERT_PATH": str(tmp_path / "unused.crt"),
            "BOTBOD_TLS_KEY_PATH": str(tmp_path / "unused.key"),
        }
    )

    assert cfg.audit_ledger_path == tmp_path / "alias-audit.jsonl"
    assert cfg.oauth_public_key is not None
    assert "-----BEGIN PUBLIC KEY-----" in cfg.oauth_public_key
    assert cfg.tls_enabled is False
    assert cfg.tls_cert_path is None
    assert cfg.tls_key_path is None
    assert cfg.plugins_dir == dir_a
    assert cfg.extra_sections["bots"]["enabled_bots"] == ["echo-probe", "grok-bot"]
    assert cfg.extra_sections["bots"]["default_bot_id"] == "grok-bot"
    assert cfg.extra_sections["adapters"]["sockets_dir"] == str(tmp_path / "sockets")
    assert cfg.extra_sections["gateways"]["registry_dir"] == str(tmp_path / "registry")

    # 目录列表应包含 dir_a、dir_b（去重）且自动追加入内置 adapters/
    assert plugin_dirs[0] == dir_a
    assert plugin_dirs[1] == dir_b
    assert (REPO_ROOT / "adapters").resolve() in [d.resolve() for d in plugin_dirs]

    # 显式开启 TLS 但缺少证书/私钥时必须抛出 ConfigError 故障闭锁
    with pytest.raises(ConfigError):
        load_runtime_config(
            env={
                "BOTBOD_DB_PATH": str(tmp_path / "hub2.sqlite3"),
                "BOTBOD_AUDIT_LEDGER_PATH": str(tmp_path / "audit2.jsonl"),
                "BOTBOD_TLS_ENABLED": "1",
            }
        )


def test_create_app_custom_config_auto_reads_pem_discovers_plugins_and_routes(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """验证自定义 HubConfig 下公钥自动读取、内置+虚拟+不兼容插件隔离、webhook 与媒体路由。"""
    rsa_priv, public_pem = _generate_rsa_keypair()
    pem_path = tmp_path / "custom_oauth.pem"
    pem_path.write_text(public_pem, encoding="utf-8")

    primary_dir = tmp_path / "primary_plugins"
    primary_dir.mkdir()
    _write_probe_plugin(primary_dir, bot_id="echo-probe", reply_prefix="primary")
    _write_probe_plugin(
        primary_dir,
        bot_id="incompatible-probe",
        compatible_hub=">=99.0.0",
    )

    cfg = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "hub.sqlite3",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": primary_dir,
            "oauth_public_key": str(pem_path),
            "provisioning_hmac_secret": "integ-hmac-secret-very-secret",
            "media_stub_mode": "deterministic",
            "disable_public_endpoints": True,
        },
    )

    caplog.set_level(logging.WARNING)
    fastapi_app = create_app(cfg)

    with TestClient(fastapi_app) as client:
        # 1. /healthz 状态与脱敏检查
        hz = client.get("/healthz")
        assert hz.status_code == 200
        hz_json = hz.json()
        assert hz_json["status"] == "ok"
        assert hz_json["mcp_mounted"] is True
        assert hz_json["media_stub_enabled"] is True
        assert "echo-probe" in hz_json["loaded_bots"]
        assert "grok-bot" in hz_json["loaded_bots"]
        assert "incompatible-probe" not in hz_json["loaded_bots"]
        assert "integ-hmac-secret-very-secret" not in hz.text
        assert any("incompatible-probe" in rec.getMessage() for rec in caplog.records)

        # 2. disable_public_endpoints=True 时禁用 OpenAPI 文档与 well-known
        assert client.get("/docs").status_code == 404

        # 3. 通过自动读取的 PEM 公钥验证 RS256 JWT 对 /mcp 可正常完成 initialize
        token = _mint_rs256_jwt(rsa_priv, bot_id="echo-probe")
        mcp_init = client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "testclient", "version": "1.0.0"},
                },
            },
        )
        assert mcp_init.status_code == 200
        assert "mcp-session-id" in mcp_init.headers

        # 4. 适配器入站回调路由 /adapters/{bot_id}/webhook 与 /events
        wh1 = client.post("/adapters/echo-probe/webhook", json={"msg": "hello-wh"})
        assert wh1.status_code == 202
        assert wh1.json()["echo"] == {"msg": "hello-wh"}

        wh2 = client.post("/adapters/echo-probe/events", json={"msg": "hello-ev"})
        assert wh2.status_code == 202
        assert wh2.json()["echo"] == {"msg": "hello-ev"}

        # 触发 AdapterError -> 429
        wh_err = client.post(
            "/adapters/echo-probe/webhook",
            headers={"x-force-adapter-error": "rate_limit"},
            json={"msg": "limit"},
        )
        assert wh_err.status_code == 429
        assert wh_err.json()["code"] == "RATE_LIMITED"

        # 不存在 Bot -> 404
        wh_missing = client.post("/adapters/nonexistent-bot/webhook", json={})
        assert wh_missing.status_code == 404
        assert wh_missing.json()["code"] == "BOT_NOT_FOUND"

        # 5. 媒体 HTTP 路由 /api/media/tts 与 /api/media/stt
        tts_resp = client.post(
            "/api/media/tts",
            json={"text": "你好世界", "format": "wav", "sample_rate": 16000},
        )
        assert tts_resp.status_code == 200
        assert len(tts_resp.content) > 44

        stt_resp = client.post(
            "/api/media/stt",
            content=tts_resp.content,
            headers={"Content-Type": "audio/wav"},
        )
        assert stt_resp.status_code == 200
        assert isinstance(stt_resp.json().get("text"), str)


# ==============================================================================
# 3. 全局异常状态码映射与敏感信息脱敏测试
# ==============================================================================


def test_global_exception_handlers_deterministic_codes_and_redaction(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """验证 400/401/403/404/409/422/500 全部异常映射与输入/日志脱敏。"""
    cfg = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "err.sqlite3",
            "audit_ledger_path": tmp_path / "err-ledger.jsonl",
            "plugins_dir": tmp_path / "no_plugins",
            "provisioning_hmac_secret": "exc-secret-key-01",
        },
    )
    (tmp_path / "no_plugins").mkdir()
    install_redacting_log_filters()
    fastapi_app = create_app(cfg, mount_mcp=False, manage_core_lifecycle=False)

    class _ValidationModel(BaseModel):
        sdk_token: str
        count: int

    @fastapi_app.post("/test-exc/validation")
    async def _route_validation(body: _ValidationModel) -> dict[str, Any]:
        return {"ok": True, "count": body.count}

    @fastapi_app.post("/test-exc/json-decode")
    async def _route_json_decode(request: Request) -> dict[str, Any]:
        raw = await request.body()
        return json.loads(raw.decode("utf-8"))

    @fastapi_app.get("/test-exc/raise/{kind}")
    async def _route_raise(kind: str) -> dict[str, Any]:
        if kind == "prov":
            raise ProvisioningAuthError(
                "Bearer bbdt_leak_token_999 无效",
                status_code=401,
                error_code="INVALID_TOKEN",
            )
        if kind == "sec403":
            raise SecurityPolicyError(
                InternalSecurityErrorCode.POLICY_DENIED,
                "拒绝访问 sk-secret-value-1234",
                node_id="node-1",
            )
        if kind == "core409":
            raise CoreError(
                CoreErrorCode.INVALID_STATE_TRANSITION,
                "状态冲突",
                node_id="node-1",
            )
        if kind == "media415":
            raise MediaPipelineError(
                MediaErrorCode.UNSUPPORTED_MEDIA_TYPE,
                "不支持媒体格式",
            )
        if kind == "reg404":
            raise RegistryError(
                RegistryErrorCode.DEVICE_NOT_FOUND,
                "设备未注册",
                node_id="node-404",
            )
        if kind == "reg400":
            raise RegistryError(
                RegistryErrorCode.TUNNEL_FRAME_ERROR,
                "隧道帧非法",
            )
        if kind == "adapter504":
            raise AdapterError(
                AdapterErrorCode.UPSTREAM_TIMEOUT,
                "上游超时",
            )
        raise RuntimeError("致命错误 access_token=bbdt_secret_crash_token_777")

    with TestClient(fastapi_app, raise_server_exceptions=False) as client:
        # 422 请求体校验失败且 sdk_token 脱敏
        r422 = client.post(
            "/test-exc/validation",
            json={"sdk_token": "bbdt_secret_input_123", "count": "not_int"},
        )
        assert r422.status_code == 422
        assert "bbdt_secret_input_123" not in r422.text

        # 400 JSONDecodeError & UnicodeDecodeError
        r400_json = client.post("/test-exc/json-decode", content=b"{bad-json")
        assert r400_json.status_code == 400
        r400_utf8 = client.post("/test-exc/json-decode", content=b"\xff\xfe\xfd")
        assert r400_utf8.status_code == 400

        # 401 ProvisioningAuthError
        r401 = client.get("/test-exc/raise/prov")
        assert r401.status_code == 401
        assert "bbdt_leak_token_999" not in r401.text

        # 403 SecurityPolicyError
        r403 = client.get("/test-exc/raise/sec403")
        assert r403.status_code == 403
        assert "sk-secret-value-1234" not in r403.text

        # 409 CoreError
        r409 = client.get("/test-exc/raise/core409")
        assert r409.status_code == 409

        # 415 MediaPipelineError
        r415 = client.get("/test-exc/raise/media415")
        assert r415.status_code == 415

        # 404 & 400 RegistryError
        assert client.get("/test-exc/raise/reg404").status_code == 404
        assert client.get("/test-exc/raise/reg400").status_code == 400

        # 504 AdapterError
        assert client.get("/test-exc/raise/adapter504").status_code == 504

        # 500 兜底脱敏及日志脱敏
        caplog.set_level(logging.ERROR)
        r500 = client.get("/test-exc/raise/crash")
        assert r500.status_code == 500
        assert "bbdt_secret_crash_token_777" not in r500.text
        joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "bbdt_secret_crash_token_777" not in joined_logs


class _SensitiveFieldsModel(BaseModel):
    password: str = Field(max_length=8)
    private_key: str = Field(max_length=8)
    x_signature: str = Field(max_length=8)
    credential: str = Field(max_length=8)


def test_validation_error_redacts_sensitive_field_self_input_and_invalid_json(
    tmp_path: Path,
) -> None:
    """回归测试 1：422 校验失败时敏感字段自身 input 与损坏 JSON 原文不得泄露明文。"""
    plugins_dir = tmp_path / "no_plugins"
    plugins_dir.mkdir()
    hmac_secret = "mint-422-hmac-secret"
    cfg = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "val422.sqlite3",
            "audit_ledger_path": tmp_path / "val422-ledger.jsonl",
            "plugins_dir": plugins_dir,
            "provisioning_hmac_secret": hmac_secret,
        },
    )
    fastapi_app = create_app(cfg, mount_mcp=False, manage_core_lifecycle=False)

    @fastapi_app.post("/test-exc/sensitive-fields")
    async def _route_sensitive(body: _SensitiveFieldsModel) -> dict[str, Any]:
        return {"ok": True, "len": len(body.password)}

    plain_secret = "raw_plain_secret_" + "A" * 60
    with TestClient(fastapi_app, raise_server_exceptions=False) as client:
        # 1. POST /device_token/mint 中 sdk_token 自身触发 max_length=63 校验错误
        mint_422 = client.post(
            "/device_token/mint",
            headers={"Authorization": f"Bearer {hmac_secret}"},
            json={"device_id": "dev-1", "sdk_token": plain_secret},
        )
        assert mint_422.status_code == 422
        assert "raw_plain_secret_" not in mint_422.text
        assert "AAAA" not in mint_422.text
        detail_items = mint_422.json()["detail"]
        assert len(detail_items) == 1
        assert detail_items[0]["input"] == "***"

        # 2. 其他扩展敏感字段自身触发 422 时 input 同样必须被脱敏为 ***
        ext_422 = client.post(
            "/test-exc/sensitive-fields",
            json={
                "password": "raw_pw_plain_value",
                "private_key": "raw_priv_plain_value",
                "x_signature": "raw_sig_plain_value",
                "credential": "raw_cred_plain_value",
            },
        )
        assert ext_422.status_code == 422
        for leaked in (
            "raw_pw_plain_value",
            "raw_priv_plain_value",
            "raw_sig_plain_value",
            "raw_cred_plain_value",
        ):
            assert leaked not in ext_422.text
        ext_detail = ext_422.json()["detail"]
        assert len(ext_detail) == 4
        assert all(item["input"] == "***" for item in ext_detail)

        # 3. 损坏 JSON 触发 json_invalid(422) 时原始请求文本中的敏感键值必须脱敏
        bad_json_payload = (
            b'{"device_id": "dev-1", "sdk_token": "raw_bad_json_sdk_secret", '
            b'"private_key": "raw_bad_json_priv_key", "authorization": "raw_bad_auth_val", bad'
        )
        json_422 = client.post(
            "/device_token/mint",
            headers={
                "Authorization": f"Bearer {hmac_secret}",
                "Content-Type": "application/json",
            },
            content=bad_json_payload,
        )
        assert json_422.status_code == 422
        assert "raw_bad_json_sdk_secret" not in json_422.text
        assert "raw_bad_json_priv_key" not in json_422.text
        assert "raw_bad_auth_val" not in json_422.text


# ==============================================================================
# 4. 真实 Uvicorn 子进程双模式（双端口无TLS、双端口自签TLS、单端口复用）端到端闭环
# ==============================================================================


def _build_bbp_envelope(msg_type: str, payload: dict[str, Any], *, seq: int) -> dict[str, Any]:
    return {
        "version": "1.0",
        "type": msg_type,
        "id": f"m34-{uuid.uuid4().hex[:10]}",
        "ts": int(time.time() * 1000),
        "seq": seq,
        "payload": payload,
    }


async def _verify_full_gateway_surface(
    *,
    http_base: str,
    ws_base: str,
    mcp_url: str,
    hmac_secret: str,
    oauth_token: str,
    ssl_ctx: ssl.SSLContext | None,
) -> list[str]:
    """在真实运行的子进程上验证自主配网、MCP 与 BBP-Lite 全线闭环。"""
    verify_opt: ssl.SSLContext | bool = ssl_ctx if ssl_ctx is not None else True
    minted_secrets: list[str] = [hmac_secret, oauth_token]

    async with httpx.AsyncClient(trust_env=False, verify=verify_opt, timeout=5.0) as client:
        # 1. MCP initialize + tools/list
        tools = await _mcp_list_tools_over_http(client, mcp_url, oauth_token)
        assert set(tools) == {
            "botbod_list_devices",
            "botbod_speak",
            "botbod_show_card",
            "botbod_ask_approval",
            "botbod_capture_snapshot",
            "botbod_read_sensors",
        }

        # 2. 自主设备配网：/device_token/mint、/device_token/refresh 与 /device/bots
        dev_id = f"dev-{uuid.uuid4().hex[:8]}"
        mint_resp = await client.post(
            f"{http_base}/device_token/mint",
            headers={"Authorization": f"Bearer {hmac_secret}"},
            json={"device_id": dev_id},
        )
        assert mint_resp.status_code == 200
        access_token = mint_resp.json()["access_token"]
        refresh_token = mint_resp.json()["refresh_token"]
        minted_secrets.extend([access_token, refresh_token])

        ref_resp = await client.post(
            f"{http_base}/device_token/refresh",
            headers={"Authorization": f"Bearer {refresh_token}"},
            json={"device_id": dev_id},
        )
        assert ref_resp.status_code == 200
        access_token = ref_resp.json()["access_token"]
        minted_secrets.extend([access_token, ref_resp.json()["refresh_token"]])

        alias_dev_id = f"{dev_id}-alias"
        alias_mint = await client.post(
            f"{http_base}/device_token/mint",
            headers={"Authorization": f"Bearer {hmac_secret}"},
            json={"device_id": alias_dev_id},
        )
        assert alias_mint.status_code == 200
        alias_access_token = alias_mint.json()["access_token"]
        minted_secrets.extend([alias_access_token, alias_mint.json()["refresh_token"]])

        bots_resp = await client.get(
            f"{http_base}/device/bots",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert bots_resp.status_code == 200
        bots_body = bots_resp.json()
        assert bots_body["active_bot_id"] == "echo-probe"
        assert bots_body["ws_path"] == "/ws/bbp-lite/v1"
        target_bot = next(
            (item for item in bots_body["bots"] if item.get("id") == "echo-probe"),
            None,
        )
        assert target_bot is not None
        assert target_bot["default"] is True

    # 3. BBP-Lite (/ws/bbp-lite/v1) 注册与文本回合端到端闭环
    ws_kwargs: dict[str, Any] = {"compression": None, "proxy": None}
    if ssl_ctx is not None:
        ws_kwargs["ssl"] = ssl_ctx

    async with websockets.connect(
        f"{ws_base}/ws/bbp-lite/v1",
        additional_headers={
            "Authorization": f"Bearer {access_token}",
            "Device-Id": dev_id,
        },
        **ws_kwargs,
    ) as ws:
        await ws.send(
            json.dumps(
                _build_bbp_envelope(
                    "device.manifest",
                    {
                        "node_id": dev_id,
                        "model_id": "esp32-4g-cat1",
                        "display_name": "集成测试终端",
                        "firmware_version": "1.0.0",
                        "audio": {
                            "codecs": ["pcm16le", "opus", "lc3"],
                            "sample_rates": [16000],
                            "frame_ms": 20,
                        },
                        "capabilities": {
                            "buttons": True,
                            "sensors": True,
                            "camera": True,
                            "offline_queue": True,
                        },
                        "active_bot_id": "echo-probe",
                    },
                    seq=1,
                )
            )
        )

        turn_id = f"turn-{uuid.uuid4().hex[:8]}"
        await ws.send(
            json.dumps(
                _build_bbp_envelope(
                    "turn.start",
                    {"turn_id": turn_id, "modality": "text", "bot_id": "echo-probe"},
                    seq=2,
                )
            )
        )
        await ws.send(
            json.dumps(
                _build_bbp_envelope(
                    "turn.text",
                    {"turn_id": turn_id, "text": "hello-integration", "role": "user"},
                    seq=3,
                )
            )
        )
        await ws.send(
            json.dumps(
                _build_bbp_envelope(
                    "turn.end",
                    {"turn_id": turn_id, "reason": "complete", "total_audio_frames": 0},
                    seq=4,
                )
            )
        )

        collected: list[dict[str, Any]] = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
            collected.append(msg)
            if msg["type"] == "turn.done":
                break
        assert any(
            item["type"] == "turn.delta"
            and "probe-reply:hello-integration" in str(item["payload"])
            for item in collected
        ), f"未收到 echo-probe 回复: {collected}"

    # 兼容别名 /v1/bbp-lite 可连通并完成回合
    async with websockets.connect(
        f"{ws_base}/v1/bbp-lite",
        additional_headers={
            "Authorization": f"Bearer {alias_access_token}",
            "Device-Id": alias_dev_id,
        },
        **ws_kwargs,
    ) as ws_alias:
        await ws_alias.send(
            json.dumps(
                _build_bbp_envelope(
                    "device.manifest",
                    {
                        "node_id": alias_dev_id,
                        "model_id": "esp32-4g-cat1",
                        "display_name": "别名测试终端",
                        "firmware_version": "1.0.0",
                        "audio": {
                            "codecs": ["pcm16le"],
                            "sample_rates": [16000],
                            "frame_ms": 20,
                        },
                        "capabilities": {
                            "buttons": False,
                            "sensors": False,
                            "camera": False,
                            "offline_queue": False,
                        },
                    },
                    seq=1,
                )
            )
        )
        alias_turn_id = f"turn-alias-{uuid.uuid4().hex[:8]}"
        await ws_alias.send(
            json.dumps(
                _build_bbp_envelope(
                    "turn.start",
                    {"turn_id": alias_turn_id, "modality": "text", "bot_id": "echo-probe"},
                    seq=2,
                )
            )
        )
        await ws_alias.send(
            json.dumps(
                _build_bbp_envelope(
                    "turn.text",
                    {"turn_id": alias_turn_id, "text": "alias-ping", "role": "user"},
                    seq=3,
                )
            )
        )
        await ws_alias.send(
            json.dumps(
                _build_bbp_envelope(
                    "turn.end",
                    {"turn_id": alias_turn_id, "reason": "complete", "total_audio_frames": 0},
                    seq=4,
                )
            )
        )
        alias_collected: list[dict[str, Any]] = []
        alias_deadline = time.monotonic() + 5.0
        while time.monotonic() < alias_deadline:
            msg = json.loads(await asyncio.wait_for(ws_alias.recv(), timeout=3.0))
            alias_collected.append(msg)
            if msg["type"] == "turn.done":
                break
        assert any(
            item["type"] == "turn.delta" and "probe-reply:alias-ping" in str(item["payload"])
            for item in alias_collected
        ), f"BBP 别名未收到回复: {alias_collected}"

    return minted_secrets


async def test_subprocess_dual_port_plaintext_full_loop_and_sigterm_exit_zero(
    tmp_path: Path,
) -> None:
    """真实子进程实测：无 TLS 双端口模式下全部端点连通、日志/账本脱敏与 SIGTERM 退出码 0。"""
    http_port = _alloc_free_port()
    mcp_port = _alloc_free_port()
    while mcp_port == http_port:
        mcp_port = _alloc_free_port()

    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    _write_probe_plugin(plugins_dir, bot_id="echo-probe")
    _write_probe_plugin(plugins_dir, bot_id="incompatible-probe", compatible_hub=">=99.0.0")

    rsa_priv, public_pem = _generate_rsa_keypair()
    pub_pem_file = tmp_path / "mcp_pub.pem"
    pub_pem_file.write_text(public_pem, encoding="utf-8")

    hmac_secret = "dual-port-plaintext-hmac-secret-01"
    ledger_path = tmp_path / "audit-ledger.jsonl"

    env_overrides = {
        "BOTBOD_HTTP_HOST": "127.0.0.1",
        "BOTBOD_HTTP_PORT": str(http_port),
        "BOTBOD_MCP_PORT": str(mcp_port),
        "BOTBOD_DB_PATH": str(tmp_path / "hub.sqlite3"),
        "BOTBOD_AUDIT_JSONL_PATH": str(ledger_path),
        "BOTBOD_PLUGINS_DIR": str(plugins_dir),
        "BOTBOD_PROVISIONING_HMAC_SECRET": hmac_secret,
        "BOTBOD_OAUTH_PUBLIC_KEY": str(pub_pem_file),
        "BOTBOD_MEDIA_STUB_MODE": "deterministic",
        "BOTBOD_DISABLE_PUBLIC_ENDPOINTS": "1",
        "BOTBOD_DEFAULT_BOT_ID": "echo-probe",
        "BOTBOD_TLS_ENABLED": "0",
    }

    oauth_token = _mint_rs256_jwt(rsa_priv, bot_id="echo-probe")
    with _spawn_hub_subprocess(tmp_path, env_overrides=env_overrides) as (
        proc,
        stdout_path,
        stderr_path,
    ):
        healthz = await _wait_for_healthz(f"http://127.0.0.1:{http_port}/healthz", proc)
        assert healthz["status"] == "ok"
        assert healthz["http_port"] == http_port
        assert healthz["mcp_port"] == mcp_port
        assert healthz["tls_enabled"] is False
        assert healthz["mcp_mounted"] is False
        assert "echo-probe" in healthz["loaded_bots"]

        secrets_used = await _verify_full_gateway_surface(
            http_base=f"http://127.0.0.1:{http_port}",
            ws_base=f"ws://127.0.0.1:{http_port}",
            mcp_url=f"http://127.0.0.1:{mcp_port}/mcp",
            hmac_secret=hmac_secret,
            oauth_token=oauth_token,
            ssl_ctx=None,
        )

        # 验证 SIGTERM 优雅退出的真实退出码必须为 0
        proc.terminate()
        exit_code = proc.wait(timeout=5.0)
        assert exit_code == 0, (
            f"SIGTERM 退出码非 0: {exit_code}, stderr={stderr_path.read_text(encoding='utf-8')}"
        )

    assert _wait_port_released("127.0.0.1", http_port)
    assert _wait_port_released("127.0.0.1", mcp_port)

    # 校验标准输出/错误日志包含不兼容插件告警且绝不泄露明文密钥
    combined_logs = (
        stdout_path.read_text(encoding="utf-8", errors="replace")
        + "\n"
        + stderr_path.read_text(encoding="utf-8", errors="replace")
    )
    assert "incompatible-probe" in combined_logs
    for secret_val in secrets_used:
        assert secret_val not in combined_logs, "日志中检测到未脱敏明文密钥"

    # 校验审计账本存在、哈希链完整且无明文密钥泄露
    assert ledger_path.is_file()
    ledger_check = verify_ledger(ledger_path)
    assert ledger_check.ok, f"审计账本校验失败: {ledger_check}"
    ledger_text = ledger_path.read_text(encoding="utf-8")
    for secret_val in secrets_used:
        assert secret_val not in ledger_text, "审计账本中检测到未脱敏明文密钥"


async def test_subprocess_dual_port_self_signed_tls_e2e_and_sigterm(tmp_path: Path) -> None:
    """真实子进程实测：自签 TLS 双端口模式下 HTTPS 与 WSS 端到端闭环与优雅停机。"""
    http_port = _alloc_free_port()
    mcp_port = _alloc_free_port()
    while mcp_port == http_port:
        mcp_port = _alloc_free_port()

    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    _write_probe_plugin(plugins_dir, bot_id="echo-probe")

    ca_path, cert_path, key_path = _generate_self_signed_tls(tmp_path / "certs")
    client_ssl = ssl.create_default_context(cafile=str(ca_path))

    rsa_priv, public_pem = _generate_rsa_keypair()
    hmac_secret = "dual-port-tls-hmac-secret-02"

    env_overrides = {
        "BOTBOD_HTTP_HOST": "127.0.0.1",
        "BOTBOD_HTTP_PORT": str(http_port),
        "BOTBOD_MCP_PORT": str(mcp_port),
        "BOTBOD_DB_PATH": str(tmp_path / "hub-tls.sqlite3"),
        "BOTBOD_AUDIT_LEDGER_PATH": str(tmp_path / "audit-tls.jsonl"),
        "BOTBOD_PLUGINS_DIR": str(plugins_dir),
        "BOTBOD_PROVISIONING_HMAC_SECRET": hmac_secret,
        "BOTBOD_OAUTH_PUBLIC_KEY": public_pem,
        "BOTBOD_MEDIA_STUB_MODE": "deterministic",
        "BOTBOD_DISABLE_PUBLIC_ENDPOINTS": "1",
        "BOTBOD_DEFAULT_BOT_ID": "echo-probe",
        "BOTBOD_TLS_ENABLED": "1",
        "BOTBOD_TLS_CERT_PATH": str(cert_path),
        "BOTBOD_TLS_KEY_PATH": str(key_path),
        "BOTBOD_TLS_CA_PATH": str(ca_path),
    }

    oauth_token = _mint_rs256_jwt(rsa_priv, bot_id="echo-probe")
    with _spawn_hub_subprocess(tmp_path, env_overrides=env_overrides) as (
        proc,
        stdout_path,
        stderr_path,
    ):
        healthz = await _wait_for_healthz(
            f"https://127.0.0.1:{http_port}/healthz",
            proc,
            ssl_ctx=client_ssl,
        )
        assert healthz["tls_enabled"] is True

        secrets_used = await _verify_full_gateway_surface(
            http_base=f"https://127.0.0.1:{http_port}",
            ws_base=f"wss://127.0.0.1:{http_port}",
            mcp_url=f"https://127.0.0.1:{mcp_port}/mcp",
            hmac_secret=hmac_secret,
            oauth_token=oauth_token,
            ssl_ctx=client_ssl,
        )

        proc.terminate()
        exit_code = proc.wait(timeout=5.0)
        assert exit_code == 0, f"TLS 子进程退出码非 0: {exit_code}"

    assert _wait_port_released("127.0.0.1", http_port)
    assert _wait_port_released("127.0.0.1", mcp_port)
    combined_logs = (
        stdout_path.read_text(encoding="utf-8", errors="replace")
        + "\n"
        + stderr_path.read_text(encoding="utf-8", errors="replace")
    )
    for secret_val in secrets_used:
        assert secret_val not in combined_logs


async def test_subprocess_single_port_multiplex_e2e_and_sigterm(tmp_path: Path) -> None:
    """真实子进程实测：单端口复用模式下 HTTP、WebSocket 与 /mcp 同端口互通与优雅退出。"""
    shared_port = _alloc_free_port()
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    _write_probe_plugin(plugins_dir, bot_id="echo-probe")

    rsa_priv, public_pem = _generate_rsa_keypair()
    hmac_secret = "single-port-hmac-secret-03"
    env_overrides = {
        "BOTBOD_HTTP_HOST": "127.0.0.1",
        "BOTBOD_HTTP_PORT": str(shared_port),
        "BOTBOD_MCP_PORT": str(shared_port),
        "BOTBOD_DB_PATH": str(tmp_path / "hub-single.sqlite3"),
        "BOTBOD_AUDIT_LEDGER_PATH": str(tmp_path / "audit-single.jsonl"),
        "BOTBOD_PLUGINS_DIR": str(plugins_dir),
        "BOTBOD_PROVISIONING_HMAC_SECRET": hmac_secret,
        "BOTBOD_OAUTH_PUBLIC_KEY": public_pem,
        "BOTBOD_MEDIA_STUB_MODE": "deterministic",
        "BOTBOD_DISABLE_PUBLIC_ENDPOINTS": "1",
        "BOTBOD_DEFAULT_BOT_ID": "echo-probe",
    }

    oauth_token = _mint_rs256_jwt(rsa_priv, bot_id="echo-probe")
    with _spawn_hub_subprocess(tmp_path, env_overrides=env_overrides) as (proc, _, _):
        healthz = await _wait_for_healthz(f"http://127.0.0.1:{shared_port}/healthz", proc)
        assert healthz["mcp_mounted"] is True
        assert healthz["http_port"] == shared_port
        assert healthz["mcp_port"] == shared_port

        await _verify_full_gateway_surface(
            http_base=f"http://127.0.0.1:{shared_port}",
            ws_base=f"ws://127.0.0.1:{shared_port}",
            mcp_url=f"http://127.0.0.1:{shared_port}/mcp",
            hmac_secret=hmac_secret,
            oauth_token=oauth_token,
            ssl_ctx=None,
        )

        proc.terminate()
        exit_code = proc.wait(timeout=5.0)
        assert exit_code == 0

    assert _wait_port_released("127.0.0.1", shared_port)


def test_lazy_asgi_proxy_and_multi_dir_plugin_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证惰性 ASGI 代理按需初始化、多目录插件优先占坑及内置适配器的同时发现。"""
    import botbod_hub.app as app_mod

    dir_primary = tmp_path / "dir_primary"
    dir_extra = tmp_path / "dir_extra"
    dir_primary.mkdir()
    dir_extra.mkdir()

    # 两个目录包含同名 shared-probe，主目录应优先生效；extra-only-probe 应从额外目录被加载
    _write_probe_plugin(dir_primary, bot_id="shared-probe", reply_prefix="from-primary")
    _write_probe_plugin(dir_extra, bot_id="shared-probe", reply_prefix="from-extra")
    _write_probe_plugin(dir_extra, bot_id="extra-only-probe", reply_prefix="from-extra-only")

    monkeypatch.setenv("BOTBOD_DB_PATH", str(tmp_path / "lazy.sqlite3"))
    monkeypatch.setenv("BOTBOD_AUDIT_LEDGER_PATH", str(tmp_path / "lazy-audit.jsonl"))
    monkeypatch.setenv("BOTBOD_PLUGINS_DIR", f"{dir_primary}{os.pathsep}{dir_extra}")
    monkeypatch.setenv("BOTBOD_DEFAULT_BOT_ID", "shared-probe")

    app_mod.app._app = None
    try:
        with TestClient(app_mod.app) as client:
            hz = client.get("/healthz")
            assert hz.status_code == 200
            data = hz.json()
            assert data["default_bot_id"] == "shared-probe"
            assert {"shared-probe", "extra-only-probe", "grok-bot"}.issubset(
                set(data["loaded_bots"])
            )
            # 主目录优先覆盖测试：验证加载的 shared-probe 来自 dir_primary
            loaded = app_mod.app._get_or_create().state.core.router.loaded_plugins
            assert loaded["shared-probe"].plugin_dir is not None
            assert loaded["shared-probe"].plugin_dir.resolve() == (
                dir_primary / "shared-probe"
            ).resolve()
    finally:
        app_mod.app._app = None


def test_multi_dir_without_whitelist_preserves_configured_default_bot_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归测试 2：无白名单多目录加载时，首目录插件不得抢占配置指定的 default_bot_id。"""
    dir1 = tmp_path / "dir1"
    dir2 = tmp_path / "dir2"
    dir1.mkdir()
    dir2.mkdir()

    # 首目录仅放自定义 alpha-probe（不含 grok-bot），次目录放 beta-probe
    _write_probe_plugin(dir1, bot_id="alpha-probe", reply_prefix="DIR1_ALPHA")
    _write_probe_plugin(dir2, bot_id="beta-probe", reply_prefix="DIR2_BETA")

    monkeypatch.delenv("BOTBOD_ENABLED_BOTS", raising=False)
    monkeypatch.setenv("BOTBOD_DB_PATH", str(tmp_path / "multi-default.sqlite3"))
    monkeypatch.setenv("BOTBOD_AUDIT_LEDGER_PATH", str(tmp_path / "multi-default-audit.jsonl"))
    monkeypatch.setenv("BOTBOD_PLUGINS_DIR", f"{dir1}{os.pathsep}{dir2}")
    monkeypatch.setenv("BOTBOD_DEFAULT_BOT_ID", "grok-bot")

    fastapi_app = create_app(mount_mcp=False)
    with TestClient(fastapi_app) as client:
        assert fastapi_app.state.core.router.default_bot_id == "grok-bot"
        hz = client.get("/healthz")
        assert hz.status_code == 200
        hz_data = hz.json()
        assert hz_data["default_bot_id"] == "grok-bot"
        assert {"alpha-probe", "beta-probe", "grok-bot"}.issubset(set(hz_data["loaded_bots"]))


def test_validation_error_redacts_nested_objects_and_lists_payloads(tmp_path: Path) -> None:
    """回归测试 3：422 校验失败时嵌套对象、顶层列表及嵌套列表输入绝不泄露敏感明文。"""
    from botbod_hub.app import _sanitize_validation_input

    plugins_dir = tmp_path / "no_plugins"
    plugins_dir.mkdir()
    hmac_secret = "nested-422-hmac-secret"
    cfg = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "nested422.sqlite3",
            "audit_ledger_path": tmp_path / "nested422-ledger.jsonl",
            "plugins_dir": plugins_dir,
            "provisioning_hmac_secret": hmac_secret,
        },
    )
    fastapi_app = create_app(cfg, mount_mcp=False, manage_core_lifecycle=False)

    test_cases: list[tuple[str, Any, tuple[str, ...]]] = [
        (
            "nested_object",
            {
                "extra": {
                    "nested_password": "deep_pw_888",
                    "x_signature": "deep_sig_222",
                    "credential": "deep_cred_333",
                },
            },
            ("deep_pw_888", "deep_sig_222", "deep_cred_333"),
        ),
        (
            "top_level_list",
            [{"x_signature": "list_sig_666", "credential": "list_cred_777"}],
            ("list_sig_666", "list_cred_777"),
        ),
        (
            "nested_list_in_extra",
            {
                "nested": [
                    {
                        "x_signature": "arr_xsig_123",
                        "credential": "arr_cred_456",
                        "custom_passphrase": "arr_pass_789",
                        "hmac_signature": "arr_hmac_012",
                    }
                ],
            },
            ("arr_xsig_123", "arr_cred_456", "arr_pass_789", "arr_hmac_012"),
        ),
        (
            "sensitive_key_with_nested_container",
            {
                "extra": {
                    "credential": {"raw": "sub_cred_999"},
                    "auth": ["sub_auth_888"],
                },
            },
            ("sub_cred_999", "sub_auth_888"),
        ),
    ]

    with TestClient(fastapi_app, raise_server_exceptions=False) as client:
        for endpoint in ("/device_token/mint", "/device_token/refresh"):
            for case_name, payload, leaked_tokens in test_cases:
                resp = client.post(
                    endpoint,
                    headers={"Authorization": f"Bearer {hmac_secret}"},
                    json=payload,
                )
                assert resp.status_code == 422, f"{endpoint} [{case_name}] 未返回 422: {resp.text}"
                for secret_literal in leaked_tokens:
                    assert secret_literal not in resp.text, (
                        f"{endpoint} [{case_name}] 响应体泄露明文 {secret_literal}: {resp.text}"
                    )

    # 验证有界最大递归深度保护（超过 32 层嵌套直接收敛为 ***）
    deep_obj: dict[str, Any] = {"leaf": "very_deep_secret_000"}
    for _ in range(36):
        deep_obj = {"next": deep_obj}
    sanitized_deep = _sanitize_validation_input(deep_obj)
    assert "very_deep_secret_000" not in json.dumps(sanitized_deep)



