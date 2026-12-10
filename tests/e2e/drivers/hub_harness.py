"""BotBod 隔离中枢守护进程驾驶器与离线审计账本校验封装。"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import ipaddress
import json
import os
import socket
import ssl
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from tests.e2e.drivers.cli_and_web_driver import (
    DEFAULT_REPO_ROOT,
    _clean_subprocess_env,
    resolve_venv_python,
)

DEFAULT_TEST_PROVISIONING_HMAC_SECRET = "botbod-e2e-test-provisioning-hmac-secret-01"
GENESIS_HASH = "0" * 64

# 对齐 hub/config.py 允许的顶层配置键与扩展段集合（保持黑盒零白盒导入）
_HUB_KNOWN_TOP_LEVEL_FIELDS = frozenset(
    {
        "http_host",
        "http_port",
        "mcp_port",
        "db_path",
        "audit_ledger_path",
        "plugins_dir",
        "provisioning_hmac_secret",
        "oauth_public_key",
        "oauth_shared_secret",
        "approval_timeout_s",
        "sensor_probe_timeout_s",
        "dnd_enabled",
        "camera_authorized_nodes",
        "media_stub_mode",
        "disable_public_endpoints",
        "tls_cert_path",
        "tls_key_path",
        "tls_ca_path",
        "max_volume_pct",
        "card_rate_limit_per_min",
        "card_rate_window_s",
    }
)
_HUB_EXTRA_SECTION_KEYS = frozenset(
    {"bots", "adapters", "policy", "media", "gateways", "mcp"}
)


def _normalize_media_stub_mode(raw_mode: Any) -> str:
    """将布尔或字符串形式的媒体桩开关规范化为 enabled/disabled 字符串。"""
    if isinstance(raw_mode, bool):
        return "enabled" if raw_mode else "disabled"
    text = str(raw_mode).strip()
    return text if text else "disabled"


def _deep_merge_mapping(target: dict[str, Any], source: Mapping[str, Any]) -> None:
    """递归合并嵌套字典段，避免 extra_config 覆盖既有段内默认字段。"""
    for key, val in source.items():
        if isinstance(val, Mapping) and isinstance(target.get(key), dict):
            _deep_merge_mapping(target[key], val)
        elif isinstance(val, Mapping):
            target[key] = dict(val)
        else:
            target[key] = val


def alloc_free_port(host: str = "127.0.0.1") -> int:
    """在本地回环接口动态探测并分配一个当前可用 TCP 端口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def alloc_free_ports(count: int, host: str = "127.0.0.1") -> list[int]:
    """一次性分配多个互不冲突的本地回环空闲 TCP 端口。"""
    if count <= 0:
        return []
    sockets: list[socket.socket] = []
    ports: list[int] = []
    try:
        for _ in range(count):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind((host, 0))
            sockets.append(sock)
            ports.append(int(sock.getsockname()[1]))
    finally:
        for sock in sockets:
            sock.close()
    return ports


@dataclass(frozen=True)
class SelfSignedTLSMaterial:
    """临时生成的本地自签 CA 与服务端 TLS 证书材料路径。"""

    ca_cert_path: Path
    server_cert_path: Path
    server_key_path: Path


def generate_test_tls_material(
    output_dir: Path,
    *,
    common_name: str = "127.0.0.1",
) -> SelfSignedTLSMaterial:
    """在隔离临时目录动态签发测试 CA 与服务端证书链，不在仓库静态存放 PEM。"""
    target_dir = Path(output_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.UTC)

    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "BotBod-E2E-Test-CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=7))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )

    srv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    srv_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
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
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=7))
        .add_extension(san, critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )

    ca_cert_path = target_dir / "ca.crt"
    srv_cert_path = target_dir / "server.crt"
    srv_key_path = target_dir / "server.key"

    ca_cert_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    srv_cert_path.write_bytes(
        srv_cert.public_bytes(serialization.Encoding.PEM)
        + ca_cert.public_bytes(serialization.Encoding.PEM)
    )
    srv_key_path.write_bytes(
        srv_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )

    return SelfSignedTLSMaterial(
        ca_cert_path=ca_cert_path,
        server_cert_path=srv_cert_path,
        server_key_path=srv_key_path,
    )


@dataclass(frozen=True)
class IsolatedHubPaths:
    """单次端到端测试使用的隔离中枢运行目录集合。"""

    root_dir: Path
    db_path: Path
    audit_ledger_path: Path
    registry_dir: Path
    media_tmp_dir: Path
    sockets_dir: Path
    plugins_dir: Path
    logs_dir: Path
    config_file: Path
    certs_dir: Path
    stdout_log_path: Path
    stderr_log_path: Path

    @classmethod
    def create(cls, base_dir: Path) -> IsolatedHubPaths:
        """在指定临时根目录初始化全部子目录与路径句柄。"""
        root = Path(base_dir)
        db_dir = root / "db"
        audit_dir = root / "audit"
        registry_dir = root / "registry"
        media_dir = root / "media"
        sockets_dir = root / "sockets"
        plugins_dir = root / "plugins"
        logs_dir = root / "logs"
        config_dir = root / "config"
        certs_dir = root / "certs"
        for folder in (
            db_dir,
            audit_dir,
            registry_dir,
            media_dir,
            sockets_dir,
            plugins_dir,
            logs_dir,
            config_dir,
            certs_dir,
        ):
            folder.mkdir(parents=True, exist_ok=True)
        return cls(
            root_dir=root,
            db_path=db_dir / "botbod.sqlite3",
            audit_ledger_path=audit_dir / "ledger.jsonl",
            registry_dir=registry_dir,
            media_tmp_dir=media_dir,
            sockets_dir=sockets_dir,
            plugins_dir=plugins_dir,
            logs_dir=logs_dir,
            config_file=config_dir / "hub_config.json",
            certs_dir=certs_dir,
            stdout_log_path=logs_dir / "hub_stdout.log",
            stderr_log_path=logs_dir / "hub_stderr.log",
        )


@dataclass
class HubConfigSpec:
    """隔离中枢进程启动配置规格。"""

    http_host: str = "127.0.0.1"
    http_port: int | None = None
    mcp_port: int | None = None
    use_tls: bool = False
    tls_material: SelfSignedTLSMaterial | None = None
    provisioning_hmac_secret: str = DEFAULT_TEST_PROVISIONING_HMAC_SECRET
    oauth_public_key: str | None = None
    oauth_shared_secret: str | None = None
    approval_timeout_s: float = 1.0
    dnd_enabled: bool = False
    camera_authorized_nodes: tuple[str, ...] = ()
    media_stub_mode: bool = True
    disable_public_endpoints: bool = True
    default_bot_id: str = "grok-bot"
    enabled_bots: tuple[str, ...] = ("grok-bot",)
    adapter_endpoints: dict[str, str] = field(default_factory=dict)
    extra_env: dict[str, str] = field(default_factory=dict)
    extra_config: dict[str, Any] = field(default_factory=dict)
    entrypoint_module: str = "botbod_hub"
    entrypoint_cmd: list[str] | None = None


class HubStartupError(RuntimeError):
    """隔离中枢拉起或健康检查失败异常，携带完整的外部观测诊断上下文。"""


class HubProcessHarness:
    """以独立子进程启动并管理隔离 BotBod 中枢的黑盒驾驶器。"""

    def __init__(
        self,
        paths: IsolatedHubPaths,
        config: HubConfigSpec | None = None,
        *,
        repo_root: Path | None = None,
        python_bin: Path | None = None,
    ) -> None:
        self.paths = paths
        self.config = config or HubConfigSpec()
        self.repo_root = repo_root or DEFAULT_REPO_ROOT
        self.python_bin = python_bin or resolve_venv_python(self.repo_root)

        if self.config.http_port is None and self.config.mcp_port is None:
            http_p, mcp_p = alloc_free_ports(2, host=self.config.http_host)
            self.http_port = http_p
            self.mcp_port = mcp_p
        else:
            self.http_port = self.config.http_port or alloc_free_port(self.config.http_host)
            if self.config.mcp_port is not None:
                self.mcp_port = self.config.mcp_port
            else:
                mcp_p = alloc_free_port(self.config.http_host)
                while mcp_p == self.http_port:
                    mcp_p = alloc_free_port(self.config.http_host)
                self.mcp_port = mcp_p

        self._tls_material: SelfSignedTLSMaterial | None = self.config.tls_material
        self._proc: asyncio.subprocess.Process | None = None
        self._stdout_handle: IO[bytes] | None = None
        self._stderr_handle: IO[bytes] | None = None
        self._last_command: list[str] = []

    @property
    def tls_material(self) -> SelfSignedTLSMaterial | None:
        """返回本次中枢实例使用的 TLS 测试证书路径集合。"""
        return self._tls_material

    @property
    def http_scheme(self) -> str:
        """返回当前 HTTP 协议前缀。"""
        return "https" if self.config.use_tls else "http"

    @property
    def ws_scheme(self) -> str:
        """返回当前 WebSocket 协议前缀。"""
        return "wss" if self.config.use_tls else "ws"

    @property
    def http_base_url(self) -> str:
        """返回中枢 HTTP/HTTPS 基础地址。"""
        return f"{self.http_scheme}://{self.config.http_host}:{self.http_port}"

    @property
    def ws_base_url(self) -> str:
        """返回中枢 WS/WSS 基础地址。"""
        return f"{self.ws_scheme}://{self.config.http_host}:{self.http_port}"

    @property
    def healthz_url(self) -> str:
        """返回中枢健康检查接口完整 URL。"""
        return f"{self.http_base_url}/healthz"

    @property
    def provisioning_mint_url(self) -> str:
        """返回自主配网设备令牌签发端点 URL。"""
        return f"{self.http_base_url}/device_token/mint"

    @property
    def provisioning_refresh_url(self) -> str:
        """返回自主配网设备刷新令牌轮转端点 URL。"""
        return f"{self.http_base_url}/device_token/refresh"

    @property
    def provisioning_bots_url(self) -> str:
        """返回自主配网设备智能体清单查询端点 URL。"""
        return f"{self.http_base_url}/device/bots"

    @property
    def bbp_lite_ws_url(self) -> str:
        """返回 BBP-Lite/1.0 网关精确入口 URL。"""
        return f"{self.ws_base_url}/ws/bbp-lite/v1"

    @property
    def mcp_url(self) -> str:
        """返回远端物理 MCP Streamable HTTP 端点 URL。"""
        return f"{self.http_scheme}://{self.config.http_host}:{self.mcp_port}/mcp"

    @property
    def is_running(self) -> bool:
        """判断当前中枢子进程是否仍在存活运行。"""
        return self._proc is not None and self._proc.returncode is None

    @property
    def returncode(self) -> int | None:
        """返回当前或最近一次进程退出码。"""
        return self._proc.returncode if self._proc is not None else None

    @property
    def pid(self) -> int | None:
        """返回当前中枢进程号。"""
        return self._proc.pid if self._proc is not None else None

    def _ensure_tls_material(self) -> SelfSignedTLSMaterial | None:
        if not self.config.use_tls:
            return None
        if self._tls_material is None:
            self._tls_material = generate_test_tls_material(
                self.paths.certs_dir,
                common_name=self.config.http_host,
            )
        return self._tls_material

    def build_config_payload(self) -> dict[str, Any]:
        """构建严格对齐 HubConfig 顶层字段与合法嵌套段的隔离配置载荷。"""
        tls = self._ensure_tls_material()
        media_stub_mode_str = _normalize_media_stub_mode(self.config.media_stub_mode)

        adapters_section: dict[str, Any] = {
            "sockets_dir": str(self.paths.sockets_dir),
        }
        if self.config.adapter_endpoints:
            adapters_section["endpoints"] = dict(self.config.adapter_endpoints)

        payload: dict[str, Any] = {
            "http_host": self.config.http_host,
            "http_port": self.http_port,
            "mcp_port": self.mcp_port,
            "db_path": str(self.paths.db_path),
            "audit_ledger_path": str(self.paths.audit_ledger_path),
            "plugins_dir": str(self.paths.plugins_dir),
            "approval_timeout_s": self.config.approval_timeout_s,
            "dnd_enabled": self.config.dnd_enabled,
            "camera_authorized_nodes": list(self.config.camera_authorized_nodes),
            "media_stub_mode": media_stub_mode_str,
            "disable_public_endpoints": self.config.disable_public_endpoints,
            "bots": {
                "default_bot_id": self.config.default_bot_id,
                "enabled_bots": list(self.config.enabled_bots),
            },
            "adapters": adapters_section,
            "media": {
                "tmp_dir": str(self.paths.media_tmp_dir),
            },
            "gateways": {
                "registry_dir": str(self.paths.registry_dir),
                "sockets_dir": str(self.paths.sockets_dir),
            },
        }
        if tls is not None:
            payload["tls_cert_path"] = str(tls.server_cert_path)
            payload["tls_key_path"] = str(tls.server_key_path)
            payload["tls_ca_path"] = str(tls.ca_cert_path)
        if self.config.oauth_public_key is not None:
            payload["oauth_public_key"] = self.config.oauth_public_key
        if self.config.oauth_shared_secret is not None:
            payload["oauth_shared_secret"] = self.config.oauth_shared_secret
        if self.config.extra_config:
            self._merge_extra_config(payload, self.config.extra_config)
        return payload

    @staticmethod
    def _merge_extra_config(payload: dict[str, Any], extra_config: Mapping[str, Any]) -> None:
        """安全合并 extra_config，严禁将嵌套配置提升为未知顶层键。"""
        for key, val in extra_config.items():
            if key in _HUB_KNOWN_TOP_LEVEL_FIELDS:
                if key == "media_stub_mode":
                    payload[key] = _normalize_media_stub_mode(val)
                else:
                    payload[key] = val
                continue

            if key in _HUB_EXTRA_SECTION_KEYS:
                if isinstance(val, Mapping):
                    section = payload.setdefault(key, {})
                    if not isinstance(section, dict):
                        section = {}
                        payload[key] = section
                    _deep_merge_mapping(section, val)
                else:
                    payload[key] = val
                continue

            # 兼容历史扁平键自动降落至合法顶层字段或嵌套段，绝不生成未知顶层键
            if key == "tls_enabled":
                continue
            if key == "tls" and isinstance(val, Mapping):
                cert = val.get("cert_path") or val.get("cert_file")
                key_p = val.get("key_path") or val.get("key_file")
                ca_p = val.get("ca_path") or val.get("ca_file")
                if cert is not None:
                    payload["tls_cert_path"] = str(cert)
                if key_p is not None:
                    payload["tls_key_path"] = str(key_p)
                if ca_p is not None:
                    payload["tls_ca_path"] = str(ca_p)
                continue
            if key in {"default_bot_id", "enabled_bots", "node_bot_bindings"}:
                bots_sec = payload.setdefault("bots", {})
                if isinstance(bots_sec, dict):
                    bots_sec[key] = list(val) if key == "enabled_bots" else val
                continue
            if key == "adapter_endpoints":
                adapters_sec = payload.setdefault("adapters", {})
                if isinstance(adapters_sec, dict):
                    adapters_sec["endpoints"] = dict(val) if isinstance(val, Mapping) else val
                continue
            if key == "adapter_configs" and isinstance(val, Mapping):
                adapters_sec = payload.setdefault("adapters", {})
                if isinstance(adapters_sec, dict):
                    _deep_merge_mapping(adapters_sec, val)
                continue
            if key in {"registry_dir", "sockets_dir"}:
                gw_sec = payload.setdefault("gateways", {})
                if isinstance(gw_sec, dict):
                    gw_sec[key] = str(val)
                continue
            if key == "media_tmp_dir":
                media_sec = payload.setdefault("media", {})
                if isinstance(media_sec, dict):
                    media_sec["tmp_dir"] = str(val)
                continue
            if key in {
                "media_engine",
                "media_stub_url",
                "media_stt_url",
                "media_tts_url",
                "stt_url",
                "tts_url",
            }:
                media_sec = payload.setdefault("media", {})
                if isinstance(media_sec, dict):
                    short_key = key.removeprefix("media_")
                    media_sec[short_key] = val
                continue

            raise ValueError(
                f"extra_config 包含未知顶层配置项 {key!r}，"
                f"请归入合法嵌套段 {sorted(_HUB_EXTRA_SECTION_KEYS)}"
            )

    def build_env(self) -> dict[str, str]:
        """构建注入中枢子进程的标准化环境变量集合。"""
        tls = self._ensure_tls_material()
        media_stub_mode_str = _normalize_media_stub_mode(self.config.media_stub_mode)
        extra: dict[str, str] = {
            "BOTBOD_CONFIG_FILE": str(self.paths.config_file),
            "BOTBOD_HTTP_HOST": self.config.http_host,
            "BOTBOD_HTTP_PORT": str(self.http_port),
            "BOTBOD_MCP_PORT": str(self.mcp_port),
            "BOTBOD_DB_PATH": str(self.paths.db_path),
            "BOTBOD_AUDIT_LEDGER_PATH": str(self.paths.audit_ledger_path),
            "BOTBOD_REGISTRY_DIR": str(self.paths.registry_dir),
            "BOTBOD_MEDIA_TMP_DIR": str(self.paths.media_tmp_dir),
            "BOTBOD_SOCKETS_DIR": str(self.paths.sockets_dir),
            "BOTBOD_PLUGINS_DIR": str(self.paths.plugins_dir),
            "BOTBOD_PROVISIONING_HMAC_SECRET": self.config.provisioning_hmac_secret,
            "BOTBOD_APPROVAL_TIMEOUT_S": str(self.config.approval_timeout_s),
            "BOTBOD_DND_ENABLED": "1" if self.config.dnd_enabled else "0",
            "BOTBOD_CAMERA_AUTHORIZED_NODES": ",".join(
                self.config.camera_authorized_nodes
            ),
            "BOTBOD_MEDIA_STUB_MODE": media_stub_mode_str,
            "BOTBOD_DISABLE_PUBLIC_ENDPOINTS": (
                "1" if self.config.disable_public_endpoints else "0"
            ),
            "BOTBOD_DEFAULT_BOT_ID": self.config.default_bot_id,
            "BOTBOD_TLS_ENABLED": "1" if self.config.use_tls else "0",
        }
        if self.config.oauth_public_key is not None:
            extra["BOTBOD_OAUTH_PUBLIC_KEY"] = self.config.oauth_public_key
        if self.config.oauth_shared_secret is not None:
            extra["BOTBOD_OAUTH_SHARED_SECRET"] = self.config.oauth_shared_secret
        if tls is not None:
            extra["BOTBOD_TLS_CERT_PATH"] = str(tls.server_cert_path)
            extra["BOTBOD_TLS_KEY_PATH"] = str(tls.server_key_path)
            extra["BOTBOD_TLS_CA_PATH"] = str(tls.ca_cert_path)

        hub_src = self.repo_root / "hub" / "src"
        if hub_src.is_dir():
            existing_pp = os.environ.get("PYTHONPATH", "")
            extra["PYTHONPATH"] = (
                f"{hub_src}{os.pathsep}{existing_pp}" if existing_pp else str(hub_src)
            )

        if self.config.extra_env:
            extra.update(self.config.extra_env)
        return _clean_subprocess_env(extra)

    def _close_log_handles(self) -> None:
        for attr in ("_stdout_handle", "_stderr_handle"):
            handle = getattr(self, attr, None)
            if handle is not None:
                with contextlib.suppress(Exception):
                    handle.close()
                setattr(self, attr, None)

    def read_logs(self) -> tuple[str, str]:
        """读取并返回当前捕获的中枢标准输出与标准错误全文。"""
        stdout_text = (
            self.paths.stdout_log_path.read_text(encoding="utf-8", errors="replace")
            if self.paths.stdout_log_path.is_file()
            else ""
        )
        stderr_text = (
            self.paths.stderr_log_path.read_text(encoding="utf-8", errors="replace")
            if self.paths.stderr_log_path.is_file()
            else ""
        )
        return stdout_text, stderr_text

    def scan_logs_for_secrets(self, forbidden_literals: Sequence[str]) -> list[str]:
        """扫描中枢日志及配置输出文件，返回被意外明文泄露的敏感字面量列表。"""
        stdout_text, stderr_text = self.read_logs()
        combined = f"{stdout_text}\n{stderr_text}"
        return [item for item in forbidden_literals if item and item in combined]

    def read_ledger_entries(self) -> list[dict[str, Any]]:
        """以只读方式解析 JSONL 防篡改审计账本文件中的所有记录。"""
        ledger_path = self.paths.audit_ledger_path
        if not ledger_path.is_file():
            return []
        entries: list[dict[str, Any]] = []
        for raw_line in ledger_path.read_text(encoding="utf-8").splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            entries.append(json.loads(stripped))
        return entries

    def _build_diagnostic_message(self, reason: str) -> str:
        stdout_text, stderr_text = self.read_logs()
        hub_dir_exists = (self.repo_root / "hub").is_dir()
        hub_src_exists = (self.repo_root / "hub" / "src" / "botbod_hub").is_dir()
        return (
            f"隔离中枢启动或就绪失败: {reason}\n"
            f"启动命令: {' '.join(self._last_command)}\n"
            f"进程退出码: {self.returncode}\n"
            f"健康检查端点: {self.healthz_url}\n"
            f"仓库 hub 目录存在: {hub_dir_exists}, botbod_hub 包存在: {hub_src_exists}\n"
            f"配置文件路径: {self.paths.config_file}\n"
            f"--- 中枢标准输出 ({self.paths.stdout_log_path}) ---\n{stdout_text}\n"
            f"--- 中枢标准错误 ({self.paths.stderr_log_path}) ---\n{stderr_text}"
        )

    async def start(self, *, startup_timeout_s: float = 10.0) -> HubProcessHarness:
        """写入隔离配置，拉起中枢守护进程并等待健康检查接口就绪。"""
        if self.is_running:
            return self

        config_payload = self.build_config_payload()
        self.paths.config_file.write_text(
            json.dumps(config_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        env = self.build_env()

        if self.config.entrypoint_cmd is not None:
            cmd = list(self.config.entrypoint_cmd)
        else:
            cmd = [str(self.python_bin), "-m", self.config.entrypoint_module]
        self._last_command = cmd

        self._stdout_handle = self.paths.stdout_log_path.open("ab")
        self._stderr_handle = self.paths.stderr_log_path.open("ab")

        try:
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(self.repo_root),
                env=env,
                stdout=self._stdout_handle,
                stderr=self._stderr_handle,
                start_new_session=True,
            )
        except Exception as exc:
            self._close_log_handles()
            raise HubStartupError(
                self._build_diagnostic_message(f"无法创建子进程: {exc}")
            ) from exc

        verify_param: ssl.SSLContext | bool = (
            ssl.create_default_context(cafile=str(self._tls_material.ca_cert_path))
            if (self.config.use_tls and self._tls_material is not None)
            else True
        )
        deadline = time.monotonic() + startup_timeout_s
        last_probe_err = "尚未完成健康检查探测"

        async with httpx.AsyncClient(
            trust_env=False,
            verify=verify_param,
            timeout=1.0,
        ) as client:
            while time.monotonic() < deadline:
                if self._proc.returncode is not None:
                    self._close_log_handles()
                    raise HubStartupError(
                        self._build_diagnostic_message(
                            f"子进程在健康检查通过前提前退出（退出码={self._proc.returncode}）"
                        )
                    )
                try:
                    resp = await client.get(self.healthz_url)
                    if resp.status_code == 200:
                        return self
                    last_probe_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
                except Exception as exc:
                    last_probe_err = f"{type(exc).__name__}: {exc}"
                await asyncio.sleep(0.1)

        await self.stop()
        raise HubStartupError(
            self._build_diagnostic_message(
                f"在 {startup_timeout_s:.1f} 秒内未就绪（最后探测状态: {last_probe_err}）"
            )
        )

    async def stop(self, *, graceful_timeout_s: float = 5.0) -> int | None:
        """向隔离中枢发送 SIGTERM 等待优雅退出，超时则 SIGKILL 兜底回收。"""
        proc = self._proc
        if proc is None:
            self._close_log_handles()
            return None
        try:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=graceful_timeout_s)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
            return proc.returncode
        finally:
            self._close_log_handles()

    def stop_sync(self, *, graceful_timeout_s: float = 3.0) -> int | None:
        """同步清理兜底接口，防止测试异常退出后遗留僵尸子进程。"""
        proc = self._proc
        if proc is None:
            self._close_log_handles()
            return None
        try:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                deadline = time.monotonic() + graceful_timeout_s
                while proc.returncode is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                if proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
            return proc.returncode
        finally:
            self._close_log_handles()

    async def restart(self, *, startup_timeout_s: float = 10.0) -> HubProcessHarness:
        """在保留持久化状态目录前提下优雅重启中枢进程（用于重启续链验证）。"""
        await self.stop()
        self._proc = None
        return await self.start(startup_timeout_s=startup_timeout_s)

    async def __aenter__(self) -> HubProcessHarness:
        return await self.start()

    async def __aexit__(self, *_: object) -> None:
        await self.stop()


@dataclass(frozen=True)
class AuditVerifyResult:
    """离线审计账本校验命令行执行结果。"""

    command: list[str]
    returncode: int
    stdout: str
    stderr: str
    data: dict[str, Any] | None
    passed: bool


def run_audit_verify(
    ledger_path: Path,
    *,
    db_path: Path | None = None,
    repo_root: Path | None = None,
    python_bin: Path | None = None,
    timeout_s: float = 15.0,
) -> AuditVerifyResult:
    """黑盒调用离线审计账本校验工具 botbod_hub.audit_cli verify 并解析结果。"""
    base_repo = repo_root or DEFAULT_REPO_ROOT
    py = python_bin or resolve_venv_python(base_repo)

    cmd: list[str] = [
        str(py),
        "-m",
        "botbod_hub.audit_cli",
        "verify",
        "--ledger",
        str(ledger_path),
        "--format",
        "json",
    ]
    if db_path is not None:
        cmd.extend(["--db", str(db_path)])

    extra_env: dict[str, str] = {}
    hub_src = base_repo / "hub" / "src"
    if hub_src.is_dir():
        existing_pp = os.environ.get("PYTHONPATH", "")
        extra_env["PYTHONPATH"] = (
            f"{hub_src}{os.pathsep}{existing_pp}" if existing_pp else str(hub_src)
        )

    proc = subprocess.run(
        cmd,
        cwd=str(base_repo),
        env=_clean_subprocess_env(extra_env),
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )

    parsed: dict[str, Any] | None = None
    if proc.stdout.strip():
        try:
            loaded = json.loads(proc.stdout)
            if isinstance(loaded, dict):
                parsed = loaded
        except json.JSONDecodeError:
            parsed = None

    return AuditVerifyResult(
        command=cmd,
        returncode=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
        data=parsed,
        passed=(proc.returncode == 0),
    )


def verify_ledger_schema_fields(
    entries: Sequence[dict[str, Any]],
    *,
    genesis_hash: str = GENESIS_HASH,
) -> list[str]:
    """依据 test-vectors/vectors/audit_ledger_chain.json 规范独立核验账本记录结构与链式衔接。"""
    required_keys = (
        "ts",
        "command",
        "params_summary",
        "layer1",
        "layer2",
        "final",
        "reason",
        "prev_hash",
        "hash",
    )
    errors: list[str] = []
    if not entries:
        return ["审计账本条目列表为空"]

    expected_prev = genesis_hash
    for idx, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            errors.append(f"第 {idx} 条账本记录不是 JSON 对象")
            continue
        missing = [k for k in required_keys if k not in entry]
        if missing:
            errors.append(f"第 {idx} 条账本记录缺少字段: {', '.join(missing)}")
            continue
        if entry["prev_hash"] != expected_prev:
            errors.append(
                f"第 {idx} 条 prev_hash 断链: 期望 {expected_prev}, 实际 {entry['prev_hash']}"
            )
        row_hash = entry["hash"]
        if not isinstance(row_hash, str) or len(row_hash) != 64:
            errors.append(f"第 {idx} 条 hash 格式非法: {row_hash!r}")
        expected_prev = str(row_hash)

    return errors
