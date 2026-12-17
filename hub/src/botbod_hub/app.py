"""BotBod 中枢 FastAPI 总装配入口、配置归一化、多目录插件发现与异常脱敏。"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import threading
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Query, Request, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import Receive, Scope, Send

from botbod_hub import __version__
from botbod_hub.config import ConfigError, HubConfig, load_config
from botbod_hub.console import (
    ConsoleHandle,
    apply_auto_bootstrap,
    mount_console_to_fastapi,
)
from botbod_hub.console.bootstrap import resolve_data_root
from botbod_hub.core.errors import CoreError
from botbod_hub.core.hub_core import HubCore
from botbod_hub.core.models import (
    AdapterError,
    AdapterErrorCode,
    AdapterManifest,
    AdapterMaturity,
)
from botbod_hub.core.plugin_loader import PluginLoader, is_hub_version_compatible
from botbod_hub.gateways import (
    GatewayMountResult,
    ProvisioningTokenService,
    register_all_gateways,
)
from botbod_hub.i18n import resolve_request_lang, t
from botbod_hub.mcp_server import McpMountHandle, mount_mcp_to_fastapi
from botbod_hub.mcp_server.channel import McpChannelMountHandle, mount_mcp_channel_to_fastapi
from botbod_hub.mcp_server.events import McpEventManager, get_or_create_mcp_event_manager
from botbod_hub.mcp_server.oauth_server import mount_mcp_oauth_to_fastapi
from botbod_hub.mcp_server.wardrobe import McpWardrobeMountHandle, mount_mcp_wardrobe_to_fastapi
from botbod_hub.media import MediaPipelineError, create_media_router
from botbod_hub.network import MdnsBroadcaster
from botbod_hub.provisioning import ProvisioningAuthError
from botbod_hub.registry.errors import RegistryError, RegistryErrorCode
from botbod_hub.security.errors import SecurityPolicyError
from botbod_hub.security.redaction import (
    SENSITIVE_KEYS,
    RedactingLogFilter,
    mask_secrets,
    redact_value,
)

_LOGGER_NAMES: tuple[str, ...] = (
    "",
    "botbod_hub",
    "uvicorn",
    "uvicorn.error",
    "uvicorn.access",
    "fastapi",
    "httpx",
    "httpcore",
)

_KEY_FILE_SUFFIXES: tuple[str, ...] = (".pem", ".pub", ".crt", ".cer", ".der", ".key")

_TRUE_LITERALS: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_FALSE_LITERALS: frozenset[str] = frozenset({"0", "false", "no", "off"})

_SENSITIVE_LOC_KEYWORDS: tuple[str, ...] = (
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "private_key",
    "credential",
    "authorization",
    "signature",
    "passphrase",
)

_EXTENDED_KEY_GROUP = (
    r'(?:"[A-Za-z0-9_-]*?(?:private[_-]?key|credential|authorization|signature|passphrase)"'
    r'|"(?:psk|auth)"'
    r"|\'[A-Za-z0-9_-]*?(?:private[_-]?key|credential|authorization|signature|passphrase)\'"
    r"|\'(?:psk|auth)\'"
    r"|\b[A-Za-z0-9_]*?(?:private[_-]?key|credential|authorization|signature|passphrase)\b"
    r"|\b(?:psk|auth)\b)"
)

_EXTENDED_JSON_KV_PATTERNS: tuple[tuple[re.Pattern[str], Any], ...] = (
    (
        re.compile(rf'({_EXTENDED_KEY_GROUP}\s*[:=]\s*)"(?:[^"\\]|\\[\s\S])+"', re.IGNORECASE),
        lambda m: f'{m.group(1)}"***"',
    ),
    (
        re.compile(rf"({_EXTENDED_KEY_GROUP}\s*[:=]\s*)'(?:[^'\\]|\\[\s\S])+'", re.IGNORECASE),
        lambda m: f"{m.group(1)}'***'",
    ),
    (
        re.compile(
            rf'({_EXTENDED_KEY_GROUP}\s*[:=]\s*)(["\'])(?!\*\*\*\2)(?:[^\s;"\',}}\]\\]|\\[\s\S])+',
            re.IGNORECASE,
        ),
        lambda m: f"{m.group(1)}{m.group(2)}***",
    ),
    (
        re.compile(
            rf"({_EXTENDED_KEY_GROUP}\s*[:=]\s*)"
            rf"(?!(?:null|none|true|false)\b(?:[\s,;}}\]]|$))"
            rf'(?!(?:\*\*\*|<redacted:|["\']))[^\s;,"\'\}}\[\]{{]+',
            re.IGNORECASE,
        ),
        lambda m: f"{m.group(1)}***",
    ),
)

_REGISTRY_CODE_TO_HTTP: dict[RegistryErrorCode, int] = {
    RegistryErrorCode.DEVICE_NOT_FOUND: 404,
    RegistryErrorCode.DEVICE_OFFLINE: 503,
    RegistryErrorCode.POLICY_DENIED: 403,
    RegistryErrorCode.TUNNEL_FRAME_ERROR: 400,
    RegistryErrorCode.TUNNEL_PACKET_REJECTED: 400,
    RegistryErrorCode.REGISTRY_STORAGE_ERROR: 500,
}

_ADAPTER_CODE_TO_HTTP: dict[AdapterErrorCode, int] = {
    AdapterErrorCode.AUTH_INVALID: 401,
    AdapterErrorCode.AUTH_EXPIRED: 401,
    AdapterErrorCode.PERMISSION_DENIED: 403,
    AdapterErrorCode.APPROVAL_EXPIRED: 403,
    AdapterErrorCode.PROTOCOL_ERROR: 400,
    AdapterErrorCode.INVALID_TURN_CONTEXT: 400,
    AdapterErrorCode.TASK_NOT_FOUND: 404,
    AdapterErrorCode.RATE_LIMITED: 429,
    AdapterErrorCode.UNSUPPORTED_CAPABILITY: 501,
    AdapterErrorCode.UPSTREAM_UNAVAILABLE: 502,
    AdapterErrorCode.BRIDGE_DISCONNECTED: 502,
    AdapterErrorCode.UPSTREAM_TIMEOUT: 504,
    AdapterErrorCode.INTERNAL_ERROR: 500,
}


def install_redacting_log_filters() -> None:
    """为根日志器、中枢模块、Uvicorn 与 FastAPI 全链路去重挂载脱敏过滤器。"""
    shared_filter = RedactingLogFilter()
    for logger_name in _LOGGER_NAMES:
        lg = logging.getLogger(logger_name)
        if not any(isinstance(flt, RedactingLogFilter) for flt in lg.filters):
            lg.addFilter(shared_filter)
        for handler in lg.handlers:
            if not any(isinstance(flt, RedactingLogFilter) for flt in handler.filters):
                handler.addFilter(shared_filter)
    # 降低 httpx/httpcore 默认日志级别，避免完整出站 Webhook 回调路径写入中枢日志
    for noisy_name in ("httpx", "httpcore"):
        noisy_lg = logging.getLogger(noisy_name)
        if noisy_lg.level == logging.NOTSET or noisy_lg.level < logging.WARNING:
            noisy_lg.setLevel(logging.WARNING)


def find_repo_root() -> Path | None:
    """向上定位包含 adapters/ 与 spec/ 的仓库根目录，避免依赖当前工作目录。"""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "adapters").is_dir() and (parent / "spec").is_dir():
            return parent
    return None


def _parse_plugins_dirs(raw_value: str | Path | Sequence[str | Path] | None) -> list[Path]:
    """解析单目录或多目录配置（支持 os.pathsep 与逗号分隔，去重保序）。"""
    if raw_value is None:
        return []
    raw_items: list[str]
    if isinstance(raw_value, Path):
        raw_items = [str(raw_value)]
    elif isinstance(raw_value, str):
        text = raw_value.strip()
        if not text:
            return []
        parts: list[str] = []
        for segment in text.split(os.pathsep):
            for sub in segment.split(","):
                cleaned = sub.strip()
                if cleaned:
                    parts.append(cleaned)
        raw_items = parts
    else:
        raw_items = [str(item).strip() for item in raw_value if str(item).strip()]

    resolved_list: list[Path] = []
    seen: set[Path] = set()
    for item in raw_items:
        p = Path(item).expanduser()
        key = p.resolve() if p.exists() else p
        if key not in seen:
            seen.add(key)
            resolved_list.append(p)
    return resolved_list


def _dedupe_plugin_dirs(dirs: Sequence[Path]) -> list[Path]:
    """对插件搜索目录按真实路径去重并保持优先级顺序。"""
    out: list[Path] = []
    seen: set[Path] = set()
    for item in dirs:
        key = item.resolve() if item.exists() else item
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def _looks_like_key_file_path(value: str) -> bool:
    """判断配置字符串是否具有公钥/证书文件路径特征。"""
    low = value.lower()
    return (
        "/" in value
        or "\\" in value
        or value.startswith("~")
        or any(low.endswith(suffix) for suffix in _KEY_FILE_SUFFIXES)
    )


def _resolve_oauth_public_key_material(raw: str) -> str:
    """读取公钥或证书文件内容；若路径缺失或不可读则故障闭锁抛错，严禁退化为 HS256 对称密钥。"""
    cleaned = raw.strip()
    if not cleaned or "-----BEGIN " in cleaned or "\n" in cleaned:
        return cleaned
    candidate = Path(cleaned).expanduser()
    try:
        if candidate.is_file():
            content = candidate.read_text(encoding="utf-8").strip()
            if not content:
                raise ConfigError(f"OAuth 公钥文件为空: {cleaned}")
            if "-----BEGIN " not in content:
                raise ConfigError(
                    f"OAuth 公钥文件缺少 PEM 头部: {cleaned}（拒绝回退为 HS256 对称密钥）"
                )
            return content
    except OSError as exc:
        raise ConfigError(f"无法读取 OAuth 公钥文件 {cleaned}: {exc}") from exc
    if _looks_like_key_file_path(cleaned):
        raise ConfigError(
            f"OAuth 公钥文件不存在或不是普通文件: {cleaned}（拒绝回退为 HS256 对称密钥）"
        )
    return cleaned


def _normalize_config_object(cfg: HubConfig) -> HubConfig:
    """针对外部直接构造并传入的 HubConfig 补齐公钥文件读取等运行期归一化。"""
    if cfg.oauth_public_key:
        resolved_pk = _resolve_oauth_public_key_material(cfg.oauth_public_key)
        if resolved_pk != cfg.oauth_public_key:
            cfg = cfg.model_copy(update={"oauth_public_key": resolved_pk})
    return cfg


def load_runtime_config(
    config_file: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> tuple[HubConfig, list[Path]]:
    """补齐别名、公钥文件与多插件目录后加载 HubConfig，返回 (config, plugin_dirs)。"""
    raw_env = dict(os.environ if env is None else env)
    override_map = dict(overrides or {})

    # 1. 审计账本路径别名：BOTBOD_AUDIT_JSONL_PATH -> BOTBOD_AUDIT_LEDGER_PATH
    if (
        "BOTBOD_AUDIT_LEDGER_PATH" not in raw_env
        and raw_env.get("BOTBOD_AUDIT_JSONL_PATH", "").strip()
    ):
        raw_env["BOTBOD_AUDIT_LEDGER_PATH"] = raw_env["BOTBOD_AUDIT_JSONL_PATH"].strip()

    # 2. OAuth 公钥文件路径自动预读
    if "BOTBOD_OAUTH_PUBLIC_KEY" in raw_env and raw_env["BOTBOD_OAUTH_PUBLIC_KEY"].strip():
        raw_env["BOTBOD_OAUTH_PUBLIC_KEY"] = _resolve_oauth_public_key_material(
            raw_env["BOTBOD_OAUTH_PUBLIC_KEY"]
        )

    # 4. TLS 显式开关校验与清理
    raw_tls_flag = raw_env.get("BOTBOD_TLS_ENABLED")
    tls_flag = raw_tls_flag.strip().lower() if raw_tls_flag is not None else ""
    if raw_tls_flag is not None and tls_flag:
        if tls_flag in _FALSE_LITERALS:
            for key in ("BOTBOD_TLS_CERT_PATH", "BOTBOD_TLS_KEY_PATH", "BOTBOD_TLS_CA_PATH"):
                raw_env.pop(key, None)
        elif tls_flag not in _TRUE_LITERALS:
            raise ConfigError(f"BOTBOD_TLS_ENABLED 布尔值非法: {raw_tls_flag!r}")

    # 5. 多目录 BOTBOD_PLUGINS_DIR 拆分（主目录交由 HubConfig，全量目录返回给装配器）
    env_plugin_dirs: list[Path] = []
    if "BOTBOD_PLUGINS_DIR" in raw_env:
        raw_plugins = raw_env["BOTBOD_PLUGINS_DIR"]
        if raw_plugins.strip():
            env_plugin_dirs = _parse_plugins_dirs(raw_plugins)
            if env_plugin_dirs:
                raw_env["BOTBOD_PLUGINS_DIR"] = str(env_plugin_dirs[0])

    # 先按 config.py 原生优先级加载（不提前覆盖 config_file 中的 plugins_dir）
    cfg = load_config(config_file=config_file, env=raw_env, overrides=override_map)

    # 显式关闭 TLS 时清理配置文件或 overrides 中的残余 TLS 路径；显式开启时校验完整凭据
    if tls_flag in _FALSE_LITERALS and (
        cfg.tls_cert_path is not None or cfg.tls_key_path is not None or cfg.tls_ca_path is not None
    ):
        cfg = cfg.model_copy(
            update={"tls_cert_path": None, "tls_key_path": None, "tls_ca_path": None}
        )
    elif tls_flag in _TRUE_LITERALS and not cfg.tls_enabled:
        raise ConfigError("已启用 BOTBOD_TLS_ENABLED，但缺少完整的 tls_cert_path 与 tls_key_path")

    # 6. 若未配置 plugins_dir 且默认相对路径 adapters 在当前工作目录不存在，定位仓库内置 adapters/
    repo_root = find_repo_root()
    if (
        "BOTBOD_PLUGINS_DIR" not in raw_env
        and "plugins_dir" not in override_map
        and cfg.plugins_dir == Path("adapters")
        and repo_root is not None
        and (repo_root / "adapters").is_dir()
    ):
        cfg = cfg.model_copy(update={"plugins_dir": repo_root / "adapters"})

    # 7. 补齐配置文件或 overrides 中文件路径形式的 oauth_public_key
    cfg = _normalize_config_object(cfg)

    # 7.5 当显式启用 BOTBOD_AUTO_BOOTSTRAP 时，自动生成缺失的 HMAC/OAuth 密钥
    auto_bootstrap_flag = raw_env.get("BOTBOD_AUTO_BOOTSTRAP", "").strip().lower()
    if auto_bootstrap_flag in _TRUE_LITERALS:
        cfg, _bootstrapped = apply_auto_bootstrap(cfg, auto_bootstrap=True)
        if _bootstrapped:
            extra_boot = dict(cfg.extra_sections or {})
            console_sec = (
                dict(extra_boot.get("console") or {})
                if isinstance(extra_boot.get("console"), Mapping)
                else {}
            )
            console_sec["auto_bootstrapped"] = True
            extra_boot["console"] = console_sec
            cfg = cfg.model_copy(update={"extra_sections": extra_boot})

    # 8. 补充环境变量中的 BOTBOD_ENABLED_BOTS、BOTBOD_DEFAULT_BOT_ID、
    #    BOTBOD_SOCKETS_DIR 与 BOTBOD_REGISTRY_DIR（确保不依赖进程全局 os.environ）
    extra = dict(cfg.extra_sections or {})
    extra_changed = False

    raw_enabled_env = raw_env.get("BOTBOD_ENABLED_BOTS", "").strip()
    if raw_enabled_env:
        bots_sec = dict(extra.get("bots") or {}) if isinstance(extra.get("bots"), Mapping) else {}
        if "enabled_bots" not in bots_sec:
            parsed_bots = [part.strip() for part in raw_enabled_env.split(",") if part.strip()]
            if parsed_bots:
                bots_sec["enabled_bots"] = parsed_bots
                extra["bots"] = bots_sec
                extra_changed = True

    raw_default_bot = raw_env.get("BOTBOD_DEFAULT_BOT_ID", "").strip()
    if raw_default_bot:
        bots_sec = dict(extra.get("bots") or {}) if isinstance(extra.get("bots"), Mapping) else {}
        if "default_bot_id" not in bots_sec:
            bots_sec["default_bot_id"] = raw_default_bot
            extra["bots"] = bots_sec
            extra_changed = True

    raw_sockets_dir = raw_env.get("BOTBOD_SOCKETS_DIR", "").strip()
    if raw_sockets_dir:
        adapters_sec = (
            dict(extra.get("adapters") or {}) if isinstance(extra.get("adapters"), Mapping) else {}
        )
        if "sockets_dir" not in adapters_sec:
            adapters_sec["sockets_dir"] = raw_sockets_dir
            extra["adapters"] = adapters_sec
            extra_changed = True

    raw_registry_dir = raw_env.get("BOTBOD_REGISTRY_DIR", "").strip()
    if raw_registry_dir:
        gw_sec = (
            dict(extra.get("gateways") or {}) if isinstance(extra.get("gateways"), Mapping) else {}
        )
        if "registry_dir" not in gw_sec:
            gw_sec["registry_dir"] = raw_registry_dir
            extra["gateways"] = gw_sec
            extra_changed = True

    if extra_changed:
        cfg = cfg.model_copy(update={"extra_sections": extra})

    # 9. 组装按优先级去重的完整插件发现目录列表：[显式插件目录..., 内置 adapters/]
    search_dirs: list[Path] = [*(env_plugin_dirs or [cfg.plugins_dir])]
    if repo_root is not None:
        builtin_dir = repo_root / "adapters"
        if builtin_dir.is_dir():
            search_dirs.append(builtin_dir)

    return cfg, _dedupe_plugin_dirs(search_dirs)


load_hub_config = load_runtime_config


@dataclass
class HubRuntime:
    """聚合唯一 HubCore、令牌服务、MCP 句柄与控制台句柄的共享运行容器。"""

    core: HubCore
    config: HubConfig
    token_service: ProvisioningTokenService
    mcp_handle: McpMountHandle | None = None
    console_handle: ConsoleHandle | None = None

    @property
    def hub_core(self) -> HubCore:
        """兼容访问核心门面对象的只读别名。"""
        return self.core

    @property
    def registry(self) -> Any:
        return self.core.registry

    @property
    def media(self) -> Any:
        return self.core.media

    @property
    def policy(self) -> Any:
        return self.core.policy

    @property
    def approval_gate(self) -> Any:
        return self.core.approval_gate

    @property
    def ledger(self) -> Any:
        return self.core.ledger

    @property
    def router(self) -> Any:
        return self.core.router


def build_hub_runtime(
    config: HubConfig,
    *,
    core: HubCore | None = None,
    token_service: ProvisioningTokenService | None = None,
) -> HubRuntime:
    """构建共享唯一 HubCore 与唯一 ProvisioningTokenService 的运行时容器。"""
    normalized_cfg = _normalize_config_object(config)
    resolved_core = core or HubCore(normalized_cfg)
    resolved_tokens = token_service or ProvisioningTokenService(
        normalized_cfg,
        ledger=resolved_core.ledger,
    )
    return HubRuntime(
        core=resolved_core,
        config=normalized_cfg,
        token_service=resolved_tokens,
    )


def _collect_valid_primary_bot_ids(
    primary_dir: Path,
    config: HubConfig,
    *,
    hub_version: str,
) -> set[str]:
    """只读预检主 plugins_dir 中通过基础清单与版本校验的 bot_id 占坑，避免重复实例化。"""
    if not primary_dir.is_dir():
        return set()
    bots_sec = config.extra_sections.get("bots", {})
    adapters_sec = config.extra_sections.get("adapters", {})
    raw_enabled = bots_sec.get("enabled_bots") if isinstance(bots_sec, Mapping) else None
    explicit_enabled = (
        {str(b).strip() for b in raw_enabled if str(b).strip()}
        if isinstance(raw_enabled, Sequence) and not isinstance(raw_enabled, (str, bytes))
        else None
    )

    ids: set[str] = set()
    for child in sorted(primary_dir.iterdir(), key=lambda p: p.name):
        if child.is_symlink() or not child.is_dir() or child.name.startswith(("_", ".")):
            continue
        m_file = child / "manifest.json"
        if not m_file.is_file():
            continue
        try:
            raw_manifest = json.loads(m_file.read_text(encoding="utf-8"))
            manifest = AdapterManifest.model_validate(raw_manifest)
            if explicit_enabled is not None and manifest.id not in explicit_enabled:
                continue
            if (
                explicit_enabled is None
                and manifest.maturity == AdapterMaturity.COMPANION_SDK
                and (not isinstance(adapters_sec, Mapping) or manifest.id not in adapters_sec)
            ):
                continue
            if not is_hub_version_compatible(manifest.compatible_hub, hub_version=hub_version):
                continue
            if manifest.entrypoint:
                ids.add(manifest.id)
        except Exception:  # noqa: BLE001
            continue
    return ids


def preload_extra_plugin_dirs(
    core: HubCore,
    plugin_dirs: Sequence[Path],
    *,
    preferred_default: str | None = None,
) -> None:
    """加载额外插件目录与内置 adapters/ 兜底目录（主目录优先占坑并保留预期默认 Bot）。"""
    if len(plugin_dirs) <= 1:
        return
    primary_dir = core.config.plugins_dir
    primary_resolved = primary_dir.resolve() if primary_dir.exists() else primary_dir

    reserved_ids = _collect_valid_primary_bot_ids(
        primary_dir,
        core.config,
        hub_version=__version__,
    )
    reserved_ids.update(core.router.loaded_plugins.keys())

    bots_sec = core.config.extra_sections.get("bots", {})
    raw_enabled = bots_sec.get("enabled_bots") if isinstance(bots_sec, Mapping) else None
    explicit_enabled = (
        [str(b).strip() for b in raw_enabled if str(b).strip()]
        if isinstance(raw_enabled, Sequence) and not isinstance(raw_enabled, (str, bytes))
        else None
    )
    cfg_default = (
        bots_sec.get("default_bot_id").strip()
        if isinstance(bots_sec, Mapping) and isinstance(bots_sec.get("default_bot_id"), str)
        else ""
    )
    target_default = (
        preferred_default.strip()
        if isinstance(preferred_default, str) and preferred_default.strip()
        else (cfg_default or core.router.default_bot_id)
    )

    for extra_dir in plugin_dirs[1:]:
        if not extra_dir.is_dir():
            continue
        if extra_dir.resolve() == primary_resolved:
            continue
        sub_cfg = core.config.model_copy(update={"plugins_dir": extra_dir})
        sub_loader = PluginLoader(
            sub_cfg,
            hub_version=__version__,
            fallback_adapters_dir=extra_dir,
            media_resolver=getattr(core.router, "media_resolver", None),
            edge_bridge=getattr(core, "edge_bridge", None),
        )
        res = sub_loader.discover_and_load(enabled_bots=explicit_enabled)
        for bot_id, rec in res.loaded.items():
            if bot_id in reserved_ids or bot_id in core.router.loaded_plugins:
                continue
            core.router.register_adapter(
                bot_id,
                rec.proxy.adapter,
                manifest=rec.manifest,
                overwrite=False,
                make_default=bool(target_default and bot_id == target_default),
            )
            reserved_ids.add(bot_id)


async def start_core_with_plugins(core: HubCore, plugin_dirs: Sequence[Path]) -> None:
    """按主目录优先顺序启动 HubCore 并补齐额外目录插件及其事件总线订阅。"""
    bots_sec = core.config.extra_sections.get("bots", {})
    cfg_default = (
        bots_sec.get("default_bot_id").strip()
        if isinstance(bots_sec, Mapping) and isinstance(bots_sec.get("default_bot_id"), str)
        else ""
    )
    # 在 core.startup() 之前捕获预期默认 Bot，避免主目录无此 Bot 时被首目录插件覆盖
    initial_default = core.router.default_bot_id or (cfg_default or None)
    await core.startup()
    preload_extra_plugin_dirs(core, plugin_dirs, preferred_default=initial_default)
    await core.router.subscribe_all_events(core._on_adapter_outbound_event)


def _map_adapter_error_status(exc: AdapterError) -> int:
    if exc.upstream_status is not None and 100 <= exc.upstream_status <= 599:
        return int(exc.upstream_status)
    return _ADAPTER_CODE_TO_HTTP.get(exc.code, 500)


def _is_sensitive_loc_segment(segment: Any) -> bool:
    """判断校验错误路径段是否指向凭据、密钥或认证类敏感字段。"""
    if not isinstance(segment, str):
        return False
    norm = segment.strip().lower().replace("-", "_")
    if not norm:
        return False
    if norm in SENSITIVE_KEYS:
        return True
    return any(keyword in norm for keyword in _SENSITIVE_LOC_KEYWORDS)


_MAX_SANITIZE_DEPTH = 32


def _mask_extended_kv_secrets(text: str) -> str:
    """补充遮蔽除 token/secret/password 之外的扩展敏感键值明文（如 private_key/signature）。"""
    masked = text
    for pattern, repl in _EXTENDED_JSON_KV_PATTERNS:
        masked = pattern.sub(repl, masked)
    return mask_secrets(masked)


def _sanitize_validation_input(
    value: Any,
    *,
    _depth: int = 0,
    _inside_sensitive: bool = False,
    _seen: set[int] | None = None,
) -> Any:
    """有界递归脱敏校验输入与异常荷载中的嵌套对象、列表及扩展敏感键值。"""
    if value is None:
        return None
    if _depth >= _MAX_SANITIZE_DEPTH:
        return "***"

    if isinstance(value, (bytes, bytearray)):
        if _inside_sensitive:
            return "***"
        raw_text = bytes(value).decode("utf-8", errors="replace")
        return _mask_extended_kv_secrets(raw_text)

    if isinstance(value, str):
        if _inside_sensitive:
            return "***"
        return _mask_extended_kv_secrets(value)

    if isinstance(value, Mapping):
        seen = set() if _seen is None else _seen
        obj_id = id(value)
        if obj_id in seen:
            return "***"
        next_seen = seen | {obj_id}
        cleaned: dict[Any, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            is_sensitive = _inside_sensitive or _is_sensitive_loc_segment(key_str)
            if v is None:
                cleaned[k] = None
            elif is_sensitive:
                if isinstance(v, (Mapping, list, tuple)):
                    cleaned[k] = _sanitize_validation_input(
                        v,
                        _depth=_depth + 1,
                        _inside_sensitive=True,
                        _seen=next_seen,
                    )
                else:
                    cleaned[k] = "***"
            else:
                cleaned[k] = _sanitize_validation_input(
                    v,
                    _depth=_depth + 1,
                    _inside_sensitive=False,
                    _seen=next_seen,
                )
        return cleaned

    if isinstance(value, list):
        seen = set() if _seen is None else _seen
        obj_id = id(value)
        if obj_id in seen:
            return ["***"]
        next_seen = seen | {obj_id}
        return [
            _sanitize_validation_input(
                item,
                _depth=_depth + 1,
                _inside_sensitive=_inside_sensitive,
                _seen=next_seen,
            )
            for item in value
        ]

    if isinstance(value, tuple):
        seen = set() if _seen is None else _seen
        obj_id = id(value)
        if obj_id in seen:
            return ("***",)
        next_seen = seen | {obj_id}
        return tuple(
            _sanitize_validation_input(
                item,
                _depth=_depth + 1,
                _inside_sensitive=_inside_sensitive,
                _seen=next_seen,
            )
            for item in value
        )

    if _inside_sensitive:
        return "***"
    return value


def _sanitize_validation_errors(raw_errors: Sequence[Any]) -> Any:
    """对 RequestValidationError 的 loc 敏感字段、嵌套输入与损坏 JSON 原始文本前置脱敏。"""
    sanitized_list: list[Any] = []
    for err in raw_errors:
        if not isinstance(err, Mapping):
            sanitized_list.append(_sanitize_validation_input(err))
            continue
        err_copy: dict[str, Any] = dict(err)
        loc = err_copy.get("loc")
        loc_sensitive = (
            isinstance(loc, Sequence)
            and not isinstance(loc, (str, bytes))
            and any(_is_sensitive_loc_segment(seg) for seg in loc)
        )
        if loc_sensitive and "input" in err_copy and err_copy["input"] is not None:
            err_copy["input"] = "***"
        elif (
            err_copy.get("type") == "json_invalid"
            and "input" in err_copy
            and err_copy["input"] is not None
        ):
            raw_input = err_copy["input"]
            if isinstance(raw_input, (bytes, bytearray)):
                raw_text = bytes(raw_input).decode("utf-8", errors="replace")
                err_copy["input"] = _mask_extended_kv_secrets(raw_text)
            elif isinstance(raw_input, str):
                err_copy["input"] = _mask_extended_kv_secrets(raw_input)
            else:
                err_copy["input"] = _sanitize_validation_input(raw_input)
        elif "input" in err_copy and err_copy["input"] is not None:
            err_copy["input"] = _sanitize_validation_input(err_copy["input"])
        if "ctx" in err_copy and err_copy["ctx"] is not None:
            err_copy["ctx"] = _sanitize_validation_input(err_copy["ctx"])
        sanitized_list.append(err_copy)
    return redact_value(sanitized_list)


def register_exception_handlers(app: FastAPI) -> None:
    """挂载覆盖全部核心/网关/媒体/参数异常的确定性脱敏全局异常处理器。"""

    @app.exception_handler(RequestValidationError)
    async def _validation_exc_handler(_req: Request, exc: RequestValidationError) -> JSONResponse:
        safe_errors = _sanitize_validation_errors(exc.errors())
        return JSONResponse(
            status_code=422,
            content={"code": "VALIDATION_ERROR", "detail": safe_errors},
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_exc_handler(_req: Request, exc: StarletteHTTPException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": redact_value(_sanitize_validation_input(exc.detail))},
        )

    @app.exception_handler(ProvisioningAuthError)
    async def _provisioning_exc_handler(
        _req: Request,
        exc: ProvisioningAuthError,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "code": exc.error_code,
                "message": _mask_extended_kv_secrets(str(exc)),
            },
        )

    @app.exception_handler(SecurityPolicyError)
    async def _security_exc_handler(_req: Request, exc: SecurityPolicyError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content=redact_value(_sanitize_validation_input(exc.to_mcp_error())),
        )

    @app.exception_handler(CoreError)
    async def _core_exc_handler(_req: Request, exc: CoreError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content=redact_value(_sanitize_validation_input(exc.to_error_dict())),
        )

    @app.exception_handler(MediaPipelineError)
    async def _media_exc_handler(_req: Request, exc: MediaPipelineError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content=redact_value(_sanitize_validation_input(exc.to_error_dict())),
        )

    @app.exception_handler(RegistryError)
    async def _registry_exc_handler(_req: Request, exc: RegistryError) -> JSONResponse:
        status_code = _REGISTRY_CODE_TO_HTTP.get(exc.code, 422)
        return JSONResponse(
            status_code=status_code,
            content={
                "code": str(exc.code),
                "message": _mask_extended_kv_secrets(exc.message),
            },
        )

    @app.exception_handler(AdapterError)
    async def _adapter_exc_handler(_req: Request, exc: AdapterError) -> JSONResponse:
        return JSONResponse(
            status_code=_map_adapter_error_status(exc),
            content=redact_value(_sanitize_validation_input(exc.to_dict())),
        )

    @app.exception_handler(json.JSONDecodeError)
    @app.exception_handler(UnicodeDecodeError)
    async def _decode_exc_handler(req: Request, exc: ValueError) -> JSONResponse:
        lang = resolve_request_lang(req)
        return JSONResponse(
            status_code=400,
            content={
                "code": "BAD_REQUEST",
                "message": mask_secrets(t("http.error.decode_failed", lang=lang, error=str(exc))),
            },
        )

    @app.exception_handler(Exception)
    async def _unhandled_exc_handler(req: Request, exc: Exception) -> JSONResponse:
        lang = resolve_request_lang(req)
        logging.getLogger("botbod_hub.app").exception(
            "未捕获异常已脱敏拦截: %s",
            mask_secrets(str(exc)),
        )
        return JSONResponse(
            status_code=500,
            content={
                "code": "INTERNAL_ERROR",
                "message": t("http.error.internal_error", lang=lang),
            },
        )


def _resolve_default_plugin_dirs(cfg: HubConfig) -> list[Path]:
    """根据自定义 config 自动补齐 [config.plugins_dir, 内置 adapters/]。"""
    dirs: list[Path] = [cfg.plugins_dir]
    repo_root = find_repo_root()
    if repo_root is not None:
        builtin_dir = repo_root / "adapters"
        if builtin_dir.is_dir():
            dirs.append(builtin_dir)
    return _dedupe_plugin_dirs(dirs)


def create_app(
    config: HubConfig | None = None,
    *,
    runtime: HubRuntime | None = None,
    core: HubCore | None = None,
    plugin_dirs: Sequence[Path] | None = None,
    mount_mcp: bool = True,
    mount_console: bool | None = None,
    web_dir: Path | None = None,
    manage_core_lifecycle: bool = True,
) -> FastAPI:
    """构建并装配 BotBod 中枢完整 FastAPI 应用。"""
    install_redacting_log_filters()

    discovered_dirs: list[Path]
    if runtime is not None:
        resolved_runtime = runtime
        resolved_cfg = _normalize_config_object(config or runtime.config)
        discovered_dirs = (
            _dedupe_plugin_dirs(list(plugin_dirs))
            if plugin_dirs is not None
            else _resolve_default_plugin_dirs(resolved_cfg)
        )
    elif core is not None:
        resolved_cfg = _normalize_config_object(config or core.config)
        resolved_runtime = build_hub_runtime(resolved_cfg, core=core)
        discovered_dirs = (
            _dedupe_plugin_dirs(list(plugin_dirs))
            if plugin_dirs is not None
            else _resolve_default_plugin_dirs(resolved_cfg)
        )
    elif config is None:
        resolved_cfg, auto_dirs = load_runtime_config()
        resolved_runtime = build_hub_runtime(resolved_cfg)
        discovered_dirs = (
            _dedupe_plugin_dirs(list(plugin_dirs)) if plugin_dirs is not None else auto_dirs
        )
    else:
        resolved_cfg = _normalize_config_object(config)
        resolved_runtime = build_hub_runtime(resolved_cfg)
        discovered_dirs = (
            _dedupe_plugin_dirs(list(plugin_dirs))
            if plugin_dirs is not None
            else _resolve_default_plugin_dirs(resolved_cfg)
        )

    resolved_core = resolved_runtime.core
    mcp_handle_holder: list[McpMountHandle | None] = [None]
    mcp_channel_holder: list[McpChannelMountHandle | None] = [None]
    mcp_wardrobe_holder: list[McpWardrobeMountHandle | None] = [None]
    console_handle_holder: list[ConsoleHandle | None] = [None]
    mdns_broadcaster = MdnsBroadcaster(
        http_host=resolved_cfg.http_host,
        http_port=resolved_cfg.http_port,
        tls_enabled=resolved_cfg.tls_enabled,
        disable_public_endpoints=resolved_cfg.disable_public_endpoints,
    )

    @contextlib.asynccontextmanager
    async def lifespan(_fastapi_app: FastAPI) -> AsyncIterator[None]:
        c_handle = console_handle_holder[0]
        if manage_core_lifecycle:
            await start_core_with_plugins(resolved_core, discovered_dirs)
            await mdns_broadcaster.start()
            if c_handle is not None:
                await c_handle.orchestrator.restore_persisted_state()
                await c_handle.stream.start()
            try:
                async with contextlib.AsyncExitStack() as stack:
                    handle = mcp_handle_holder[0]
                    if handle is not None:
                        await stack.enter_async_context(handle.session_manager.run())
                    ch_handle = mcp_channel_holder[0]
                    if ch_handle is not None:
                        await stack.enter_async_context(ch_handle.session_manager.run())
                    wd_handle = mcp_wardrobe_holder[0]
                    if wd_handle is not None:
                        await stack.enter_async_context(wd_handle.session_manager.run())
                    yield
            finally:
                if c_handle is not None:
                    await c_handle.tunnel.stop()
                    await c_handle.stream.stop()
                await mdns_broadcaster.stop()
                await resolved_core.shutdown()
        else:
            await mdns_broadcaster.start()
            if c_handle is not None:
                await c_handle.stream.start()
            try:
                async with contextlib.AsyncExitStack() as stack:
                    handle = mcp_handle_holder[0]
                    if handle is not None:
                        await stack.enter_async_context(handle.session_manager.run())
                    ch_handle = mcp_channel_holder[0]
                    if ch_handle is not None:
                        await stack.enter_async_context(ch_handle.session_manager.run())
                    wd_handle = mcp_wardrobe_holder[0]
                    if wd_handle is not None:
                        await stack.enter_async_context(wd_handle.session_manager.run())
                    yield
            finally:
                if c_handle is not None:
                    await c_handle.tunnel.stop()
                    await c_handle.stream.stop()
                await mdns_broadcaster.stop()

    fastapi_app = FastAPI(
        title="BotBod Hub",
        version=__version__,
        lifespan=lifespan,
        docs_url=None if resolved_cfg.disable_public_endpoints else "/docs",
        redoc_url=None if resolved_cfg.disable_public_endpoints else "/redoc",
        openapi_url=None if resolved_cfg.disable_public_endpoints else "/openapi.json",
    )

    register_exception_handlers(fastapi_app)

    gateway_result: GatewayMountResult = register_all_gateways(fastapi_app, resolved_runtime)
    fastapi_app.include_router(
        create_media_router(
            resolved_core.media,
            token_service=resolved_runtime.token_service,
            ledger=resolved_core.ledger,
        )
    )

    async def _handle_adapter_callback(bot_id: str, request: Request) -> JSONResponse:
        raw_body = await request.body()
        headers = dict(request.headers)
        result = await resolved_core.handle_adapter_webhook(bot_id, headers, raw_body)
        status_code = int(result.get("status_code", 200))
        if not (100 <= status_code <= 599):
            status_code = 200
        body_obj = result.get("body")
        payload_out = dict(body_obj) if isinstance(body_obj, Mapping) else dict(result)
        return JSONResponse(status_code=status_code, content=redact_value(payload_out))

    @fastapi_app.post("/adapters/{bot_id}/webhook")
    async def post_adapter_webhook(bot_id: str, request: Request) -> JSONResponse:
        return await _handle_adapter_callback(bot_id, request)

    @fastapi_app.post("/adapters/{bot_id}/events")
    async def post_adapter_events(bot_id: str, request: Request) -> JSONResponse:
        return await _handle_adapter_callback(bot_id, request)

    @fastapi_app.websocket("/ws/edge/v1/{bot_id}")
    async def ws_edge_bridge(bot_id: str, websocket: WebSocket) -> None:
        """品牌中立通用北向边缘反向加密长连入口（Authorization: Bearer 高熵令牌鉴权）。"""
        await resolved_core.edge_bridge.handle_websocket(bot_id, websocket)

    @fastapi_app.post("/webhooks/build-events")
    async def post_build_events_webhook(request: Request) -> JSONResponse:
        """独立验签的外部构建系统 Webhook 接收端（免控制台 Cookie，强制 HMAC-SHA256 验签）。"""
        from botbod_hub.core.jobs import verify_webhook_signature

        raw_body = await request.body()
        sig = (
            request.headers.get("X-BotBod-Signature")
            or request.headers.get("X-Hub-Signature-256")
            or ""
        ).strip()
        extra_sec = (
            resolved_cfg.extra_sections if isinstance(resolved_cfg.extra_sections, Mapping) else {}
        )
        webhook_secret = (
            os.environ.get("BOTBOD_BUILD_WEBHOOK_SECRET", "").strip()
            or str(extra_sec.get("build_webhook_secret") or "").strip()
            or str(resolved_cfg.provisioning_hmac_secret or "").strip()
        )
        if (
            not webhook_secret
            or not sig
            or not verify_webhook_signature(raw_body, sig, webhook_secret)
        ):
            return JSONResponse(
                status_code=403,
                content={
                    "ok": False,
                    "code": "WEBHOOK_SIGNATURE_INVALID",
                    "detail": "外部构建回调签名缺失或校验失败，拒绝接收",
                },
            )
        try:
            data = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JSONResponse(
                status_code=400,
                content={
                    "ok": False,
                    "code": "INVALID_PAYLOAD",
                    "detail": "外部构建回调正文必须为合法 UTF-8 JSON 对象",
                },
            )
        if not isinstance(data, Mapping):
            return JSONResponse(
                status_code=400,
                content={
                    "ok": False,
                    "code": "INVALID_PAYLOAD",
                    "detail": "外部构建回调正文必须为 JSON 对象",
                },
            )
        source_event_id = str(
            data.get("source_event_id") or request.headers.get("X-GitHub-Delivery") or ""
        ).strip()
        project = str(data.get("project") or "").strip()
        build_number = str(data.get("build_number") or "").strip()
        outcome = str(data.get("outcome") or "").strip().lower()
        if not source_event_id or not project or not build_number or not outcome:
            return JSONResponse(
                status_code=400,
                content={
                    "ok": False,
                    "code": "INVALID_PAYLOAD",
                    "detail": "缺少必填字段：source_event_id / project / build_number / outcome",
                },
            )
        if outcome not in {"passed", "succeeded", "success", "failed", "error", "cancelled"}:
            return JSONResponse(
                status_code=400,
                content={
                    "ok": False,
                    "code": "INVALID_PAYLOAD",
                    "detail": f"不支持的构建结果状态: {outcome}",
                },
            )
        raw_hour = data.get("local_hour")
        local_hour = (
            int(raw_hour)
            if isinstance(raw_hour, int) and not isinstance(raw_hour, bool) and 0 <= raw_hour <= 23
            else None
        )
        try:
            result = await resolved_core.ingest_build_event_and_notify(
                source=str(data.get("source") or "external_webhook")[:64],
                source_event_id=source_event_id[:128],
                project=project[:128],
                build_number=build_number[:64],
                outcome=outcome,
                error_reason=(
                    str(data.get("error_reason"))[:512] if data.get("error_reason") else None
                ),
                raw_ref=str(data.get("raw_ref") or "")[:256],
                target_node_id=(
                    str(data.get("target_node_id"))[:128] if data.get("target_node_id") else None
                ),
                watch_job_id=(
                    str(data.get("watch_job_id"))[:128] if data.get("watch_job_id") else None
                ),
                local_hour=local_hour,
                device_dnd=bool(data.get("device_dnd", False)),
                raw_body=raw_body,
                signature=sig,
                webhook_secret=webhook_secret,
            )
        except CoreError as exc:
            return JSONResponse(
                status_code=exc.http_status,
                content=redact_value(
                    {
                        "ok": False,
                        "code": str(exc.code),
                        "detail": exc.message,
                    }
                ),
            )
        return JSONResponse(status_code=200, content=redact_value({"ok": True, **result}))

    @fastapi_app.get("/healthz")
    async def get_healthz() -> JSONResponse:
        safe_cfg = resolved_cfg.redacted_dict()
        loaded_bots = sorted(resolved_core.router.loaded_plugins.keys())
        mdns_st = mdns_broadcaster.status()
        return JSONResponse(
            status_code=200,
            content={
                "status": "ok",
                "version": __version__,
                "http_port": safe_cfg["http_port"],
                "mcp_port": safe_cfg["mcp_port"],
                "tls_enabled": resolved_cfg.tls_enabled,
                "mcp_mounted": bool(mount_mcp),
                "loaded_bots": loaded_bots,
                "default_bot_id": resolved_core.router.default_bot_id,
                "media_stub_enabled": bool(resolved_core.media.config.stub_enabled),
                "mdns_hostname": mdns_st.hostname,
                "mdns_active": mdns_st.active,
            },
        )

    @fastapi_app.get("/v1/wardrobe/outfits/{outfit_id}/stream")
    async def stream_wardrobe_outfit_bbdv(
        request: Request,
        outfit_id: str,
        tok: str | None = Query(default=None, min_length=8, max_length=128),
    ) -> Any:
        """面向微雪 1.75C 固件的受控一次性令牌 `.bbdv` 流式下载端点。"""
        lang = resolve_request_lang(request)
        rec = resolved_core.wardrobe_store.consume_stream_token(tok, outfit_id)
        if rec is None or not rec.bbdv_path:
            return JSONResponse(
                status_code=401,
                content={
                    "ok": False,
                    "code": "WARDROBE_STREAM_UNAUTHORIZED",
                    "message": t("http.error.wardrobe_token_invalid", lang=lang),
                },
            )
        bbdv_file = Path(rec.bbdv_path)
        if not bbdv_file.is_file():
            return JSONResponse(
                status_code=404,
                content={
                    "ok": False,
                    "code": "WARDROBE_OUTFIT_NOT_FOUND",
                    "message": t("http.error.wardrobe_file_unavailable", lang=lang),
                },
            )
        return FileResponse(
            path=bbdv_file,
            media_type="application/octet-stream",
            filename=f"{rec.id}.bbdv",
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "X-BotBod-Outfit-Id": rec.id,
                "X-BotBod-SHA256": rec.sha256,
                "X-BotBod-Size-Bytes": str(rec.size_bytes),
            },
        )

    @fastapi_app.get("/api/discovery/info")
    async def get_discovery_info() -> JSONResponse:
        """面向局域网硬件的非敏感中枢自动发现信息接口（不含任何密钥或管理态）。"""
        mdns_st = mdns_broadcaster.status()
        return JSONResponse(
            status_code=200,
            content={
                "service": "botbod-hub",
                "version": __version__,
                "http_port": resolved_cfg.http_port,
                "tls_enabled": resolved_cfg.tls_enabled,
                "ws_path": "/ws/bbp-lite/v1",
                "mdns_hostname": mdns_st.hostname,
                "mdns_service_type": mdns_st.service_type,
                "mdns_url": mdns_st.mdns_url,
                "lan_url": mdns_st.lan_url,
                "mdns_active": mdns_st.active,
            },
        )

    if mount_mcp:
        event_mgr = getattr(resolved_core, "mcp_events", None)
        if not isinstance(event_mgr, McpEventManager) or event_mgr.closed:
            persist_path: Path | None = None
            if str(resolved_cfg.db_path) != ":memory:":
                persist_path = (
                    resolve_data_root(resolved_cfg) / "secrets" / "mcp_event_subscriptions.json"
                )
            event_mgr = get_or_create_mcp_event_manager(
                resolved_core,
                persistence_path=persist_path,
            )
        handle = mount_mcp_to_fastapi(
            fastapi_app,
            resolved_core,
            config=resolved_cfg,
            mcp_path="/mcp",
            event_manager=event_mgr,
        )
        mcp_handle_holder[0] = handle
        resolved_runtime.mcp_handle = handle
        if handle.token_verifier is not None:
            ch_handle = mount_mcp_channel_to_fastapi(
                fastapi_app,
                resolved_core,
                token_verifier=handle.token_verifier,
                mcp_path="/mcp/channel",
            )
            mcp_channel_holder[0] = ch_handle
            wd_handle = mount_mcp_wardrobe_to_fastapi(
                fastapi_app,
                resolved_core,
                token_verifier=handle.token_verifier,
                mcp_path="/mcp/wardrobe",
            )
            mcp_wardrobe_holder[0] = wd_handle

    should_mount_console = (
        mount_console
        if mount_console is not None
        else os.environ.get("BOTBOD_CONSOLE_ENABLED", "true").strip().lower() not in _FALSE_LITERALS
    )
    if should_mount_console:
        resolved_web_dir = web_dir
        if resolved_web_dir is None:
            repo_root = find_repo_root()
            if repo_root is not None and (repo_root / "web").is_dir():
                resolved_web_dir = repo_root / "web"
        console_sec = (
            resolved_cfg.extra_sections.get("console")
            if isinstance(resolved_cfg.extra_sections, Mapping)
            else None
        )
        was_bootstrapped = bool(
            isinstance(console_sec, Mapping) and console_sec.get("auto_bootstrapped")
        )
        c_handle = mount_console_to_fastapi(
            fastapi_app,
            runtime=resolved_runtime,
            plugin_dirs=discovered_dirs,
            web_dir=resolved_web_dir,
            auto_bootstrapped=was_bootstrapped,
            mdns_broadcaster=mdns_broadcaster,
        )
        console_handle_holder[0] = c_handle
        resolved_runtime.console_handle = c_handle

    if (
        mount_mcp
        and mcp_handle_holder[0] is not None
        and mcp_handle_holder[0].token_verifier is not None
    ):
        mount_mcp_oauth_to_fastapi(
            fastapi_app,
            runtime=resolved_runtime,
            token_verifier=mcp_handle_holder[0].token_verifier,
        )

    fastapi_app.state.runtime = resolved_runtime
    fastapi_app.state.core = resolved_core
    fastapi_app.state.config = resolved_cfg
    fastapi_app.state.mdns_broadcaster = mdns_broadcaster
    fastapi_app.state.token_service = gateway_result.token_service
    fastapi_app.state.gateway_mount = gateway_result
    fastapi_app.state.plugin_dirs = list(discovered_dirs)
    if mcp_handle_holder[0] is not None:
        fastapi_app.state.mcp_handle = mcp_handle_holder[0]
    if mcp_wardrobe_holder[0] is not None:
        fastapi_app.state.mcp_wardrobe_handle = mcp_wardrobe_holder[0]
    if console_handle_holder[0] is not None:
        fastapi_app.state.console_handle = console_handle_holder[0]

    return fastapi_app


class _LazyHubAsgiApp:
    """惰性 ASGI 代理：保证 import botbod_hub.app 零文件/建库/网络副作用。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._app: FastAPI | None = None

    def _get_or_create(self) -> FastAPI:
        if self._app is None:
            with self._lock:
                if self._app is None:
                    self._app = create_app()
        return self._app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        target = self._get_or_create()
        await target(scope, receive, send)


app = _LazyHubAsgiApp()

__all__ = [
    "HubRuntime",
    "app",
    "build_hub_runtime",
    "create_app",
    "find_repo_root",
    "install_redacting_log_filters",
    "load_hub_config",
    "load_runtime_config",
    "preload_extra_plugin_dirs",
    "register_exception_handlers",
    "start_core_with_plugins",
]
