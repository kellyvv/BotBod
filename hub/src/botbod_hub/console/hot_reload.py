"""BotBod 控制面热重载调度器、Bot 卡片聚合、连通性自检与全链路体检模块。"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import logging
import os
import re
import secrets
import socket
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from botbod_hub import __version__
from botbod_hub.config import HubConfig
from botbod_hub.console.bootstrap import _DEFAULT_VOICE_ALIASES, ConsoleStateStore
from botbod_hub.console.onboarding import build_bot_onboarding_bundle
from botbod_hub.console.tunnel_manager import PublicTunnelManager
from botbod_hub.core.models import AdapterManifest, TurnContext, TurnModality
from botbod_hub.core.plugin_loader import (
    PluginLoader,
    _instantiate_plugin_from_dir,
    is_hub_version_compatible,
)
from botbod_hub.media.config import MediaConfig
from botbod_hub.network.mdns import MdnsBroadcaster, detect_lan_ipv4
from botbod_hub.northbridge import (
    DRIVER_METADATA,
    build_recipe_manifest,
    discover_local_bots,
    get_default_recipe_registry,
    instantiate_northbridge_adapter,
    sniff_bot_url,
)
from botbod_hub.security.redaction import mask_secrets, redact_value

logger = logging.getLogger(__name__)

_LOCAL_COMPANION_FORBIDDEN_FIELDS = frozenset({"token", "sdk_token", "access_token"})
_CUSTOM_BOT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")
_PREFERRED_TEMPLATE_IDS = ("generic-webhook", "im-socket", "grok-bot", "coze", "openai-dots")
_BUILTIN_BOT_ENV_PREFIXES: dict[str, tuple[str, ...]] = {
    "grok-bot": ("BOTBOD_GROK_",),
    "coze": ("BOTBOD_COZE_",),
    "generic-webhook": ("BOTBOD_GENERIC_WEBHOOK_",),
    "im-socket": ("BOTBOD_IM_SOCKET_", "BOTBOD_TELEGRAM_", "BOTBOD_SLACK_"),
    "local-companion": ("BOTBOD_LOCAL_COMPANION_",),
    "muse-gadget": ("BOTBOD_MUSE_",),
    "openai-dots": ("BOTBOD_OPENAI_DOTS_",),
    "bytedance-xiaodou": ("BOTBOD_XIAODOU_", "BOTBOD_BYTEDANCE_XIAODOU_"),
}


def _is_ephemeral_trycloudflare_url(url: str) -> bool:
    """判断公网根地址是否属于重启后必然失效的 Cloudflare 临时隧道域名。"""
    cleaned = (url or "").strip()
    if not cleaned:
        return False
    host = (urlparse(cleaned).hostname or "").strip().lower().rstrip(".")
    return host.endswith(".trycloudflare.com")


def _extract_write_only_paths(schema: Mapping[str, Any], prefix: str = "") -> set[str]:
    """递归解析 JSON Schema 中全部标注为 writeOnly: true 的秘密字段路径。"""
    out: set[str] = set()
    props = schema.get("properties")
    if not isinstance(props, Mapping):
        return out
    for key, spec in props.items():
        if not isinstance(spec, Mapping):
            continue
        full = f"{prefix}.{key}" if prefix else str(key)
        if spec.get("writeOnly") is True:
            out.add(full)
        if spec.get("type") == "object" and isinstance(spec.get("properties"), Mapping):
            out.update(_extract_write_only_paths(spec, prefix=full))
    return out


def _split_public_and_secret_fields(
    raw_config: Mapping[str, Any],
    write_only_paths: set[str],
    prefix: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """按 manifest.config_schema 的 writeOnly 标记分离公开字段与秘密字段。"""
    public_out: dict[str, Any] = {}
    secret_out: dict[str, Any] = {}
    for key, val in raw_config.items():
        key_str = str(key)
        full = f"{prefix}.{key_str}" if prefix else key_str
        if full in write_only_paths:
            if isinstance(val, str) and val.strip():
                secret_out[key_str] = val.strip()
            continue
        if isinstance(val, Mapping):
            sub_pub, sub_sec = _split_public_and_secret_fields(val, write_only_paths, prefix=full)
            if sub_pub:
                public_out[key_str] = sub_pub
            if sub_sec:
                secret_out[key_str] = sub_sec
        else:
            public_out[key_str] = val
    return public_out, secret_out


def _sanitize_schema_for_console(bot_id: str, raw_schema: Mapping[str, Any]) -> dict[str, Any]:
    """返回适合控制台展示的脱敏 Schema（对本地伴侣插件剔除合规禁配令牌字段）。"""
    schema_copy = json.loads(json.dumps(dict(raw_schema), ensure_ascii=False))
    if bot_id == "local-companion" and isinstance(schema_copy.get("properties"), dict):
        for forbidden in _LOCAL_COMPANION_FORBIDDEN_FIELDS:
            schema_copy["properties"].pop(forbidden, None)
    return schema_copy


def _probe_unix_socket(socket_path: str, timeout_s: float = 1.0) -> tuple[bool, str]:
    """无侵入探测本机 Unix 域套接字是否可达。"""
    cleaned = socket_path.strip()
    if not cleaned:
        return False, "未配置本机伴侣套接字路径"
    path_obj = Path(cleaned).expanduser()
    if not path_obj.exists():
        return False, f"本机套接字不存在：{cleaned}"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout_s)
    try:
        sock.connect(str(path_obj))
        return True, f"本机伴侣套接字在线：{cleaned}"
    except OSError as exc:
        return False, f"本机套接字暂未就绪：{exc}"
    finally:
        sock.close()


class ConsoleOrchestrator:
    """连接控制台状态存储、中枢运行时、热重载、设备铸造与诊断的统一协调器。"""

    def __init__(
        self,
        *,
        runtime: Any,
        plugin_dirs: Sequence[Path],
        store: ConsoleStateStore,
        tunnel_manager: PublicTunnelManager | None = None,
        mdns_broadcaster: MdnsBroadcaster | None = None,
    ) -> None:
        self._runtime = runtime
        self._plugin_dirs = list(plugin_dirs)
        self._store = store
        self._mdns = mdns_broadcaster
        self._stale_ephemeral_tunnel_cleared = False
        self._tunnel = tunnel_manager or PublicTunnelManager(
            local_target_url=self._local_base_url(),
            on_public_url=self._on_tunnel_public_url,
            on_public_url_expired=self._on_tunnel_public_url_expired,
        )

    @property
    def tunnel_manager(self) -> PublicTunnelManager:
        return self._tunnel

    @property
    def mdns_broadcaster(self) -> MdnsBroadcaster | None:
        return self._mdns

    def _on_tunnel_public_url(self, mode: str, public_url: str) -> None:
        self._store.update_network(mode=mode, public_base_url=public_url)

    def _on_tunnel_public_url_expired(self, mode: str, expired_url: str) -> None:
        """临时隧道意外退出后清除已失效的 trycloudflare 域名，避免继续分发死链接。"""
        if mode != "quick_tunnel" or not expired_url:
            return
        cur_net = self._store.get_state_copy().get("network") or {}
        if cur_net.get("mode") == "quick_tunnel" and cur_net.get("public_base_url") == expired_url:
            self._store.update_network(mode="quick_tunnel", public_base_url="")

    @property
    def store(self) -> ConsoleStateStore:
        return self._store

    @property
    def tunnel(self) -> PublicTunnelManager:
        return self._tunnel

    @property
    def core(self) -> Any:
        return self._runtime.core

    @property
    def config(self) -> HubConfig:
        return self._runtime.config

    def _local_base_url(self) -> str:
        host = self.config.http_host
        display_host = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host
        scheme = "https" if self.config.tls_enabled else "http"
        return f"{scheme}://{display_host}:{self.config.http_port}"

    def resolve_effective_base_url(self) -> str:
        state = self._store.get_state_copy()
        public_url = str(state.get("network", {}).get("public_base_url") or "").strip().rstrip("/")
        if public_url:
            if not self._tunnel.get_status().get("running") and _is_ephemeral_trycloudflare_url(
                public_url
            ):
                return self._local_base_url()
            return public_url
        return self._local_base_url()

    def build_network_endpoints(self) -> dict[str, str]:
        base = self.resolve_effective_base_url()
        parsed = urlparse(base)
        ws_scheme = "wss" if parsed.scheme == "https" else "ws"
        host_part = parsed.netloc or f"127.0.0.1:{self.config.http_port}"
        scheme = "https" if self.config.tls_enabled else "http"
        if self._mdns is not None:
            mdns_st = self._mdns.status()
            mdns_host = mdns_st.hostname
            mdns_url = mdns_st.mdns_url
            lan_url = mdns_st.lan_url
        else:
            raw_mdns = os.environ.get("BOTBOD_MDNS_HOSTNAME", "botbod.local").strip()
            mdns_host = raw_mdns or "botbod.local"
            if not mdns_host.endswith(".local"):
                mdns_host = f"{mdns_host}.local"
            mdns_url = f"{scheme}://{mdns_host}:{self.config.http_port}"
            lan_ip = detect_lan_ipv4(self.config.http_host)
            lan_url = f"{scheme}://{lan_ip}:{self.config.http_port}"
        return {
            "base_url": base,
            "local_base_url": self._local_base_url(),
            "lan_url": lan_url,
            "mdns_hostname": mdns_host,
            "mdns_url": mdns_url,
            "mcp_url": f"{base}/mcp",
            "mcp_channel_url": f"{base}/mcp/channel",
            "webhook_base": f"{base}/adapters",
            "bbp_lite_ws_url": f"{ws_scheme}://{host_part}/ws/bbp-lite/v1",
        }

    def get_mdns_status(self) -> dict[str, Any]:
        if self._mdns is not None:
            return self._mdns.status().to_dict()
        endpoints = self.build_network_endpoints()
        return {
            "enabled": False,
            "active": False,
            "hostname": endpoints["mdns_hostname"],
            "service_type": "_botbod._tcp.local",
            "ipv4": detect_lan_ipv4(self.config.http_host),
            "port": self.config.http_port,
            "mdns_url": endpoints["mdns_url"],
            "lan_url": endpoints["lan_url"],
            "detail": "局域网 mDNS 广播器未挂载",
        }

    def get_tunnel_status(self) -> dict[str, Any]:
        """聚合托管隧道进程状态、持久化公网配置、局域网 mDNS 与派生端点。"""
        state_net = self._store.get_state_copy()["network"]
        mgr_st = self._tunnel.get_status()
        endpoints = self.build_network_endpoints()
        running = bool(mgr_st.get("running"))
        effective_public = str(
            mgr_st.get("public_base_url") or state_net.get("public_base_url") or ""
        ).strip()
        effective_mode = (
            mgr_st["mode"] if mgr_st.get("managed_process") else str(state_net.get("mode") or "lan")
        )
        stale_ephemeral = not running and _is_ephemeral_trycloudflare_url(effective_public)
        if stale_ephemeral:
            effective_public = ""
        fallback_state = "configured" if effective_public else "lan_only"
        if mgr_st.get("managed_process") or mgr_st.get("state") == "error":
            effective_state = str(mgr_st["state"])
        elif stale_ephemeral or (
            effective_mode == "quick_tunnel" and not running and not effective_public
        ):
            effective_state = "stopped"
        else:
            effective_state = str(state_net.get("tunnel_status") or fallback_state)
        last_error = str(mgr_st.get("last_error") or "")
        if (
            not last_error
            and not running
            and (stale_ephemeral or self._stale_ephemeral_tunnel_cleared)
        ):
            if effective_mode == "quick_tunnel" or stale_ephemeral:
                last_error = (
                    "上次临时隧道已随中枢重启失效，当前未运行，"
                    "请重新开启临时隧道或配置固定域名隧道"
                )
        return {
            "mode": effective_mode,
            "state": effective_state,
            "running": running,
            "managed_process": bool(mgr_st.get("managed_process")),
            "pid": mgr_st.get("pid"),
            "public_base_url": effective_public,
            "local_base_url": endpoints["local_base_url"],
            "lan_url": endpoints["lan_url"],
            "mdns_url": endpoints["mdns_url"],
            "mcp_url": endpoints["mcp_url"],
            "tunnel_token_configured": self._store.has_tunnel_token(),
            "remote_console_enabled": bool(state_net.get("remote_console_enabled", False)),
            "cloudflared_available": bool(mgr_st.get("cloudflared_available")),
            "cloudflared_path": str(mgr_st.get("cloudflared_path") or ""),
            "install_hint": str(mgr_st.get("install_hint") or ""),
            "last_error": last_error,
            "mdns": self.get_mdns_status(),
            "endpoints": endpoints,
        }

    async def start_public_tunnel(
        self,
        *,
        mode: str,
        public_base_url: str | None = None,
        tunnel_token: str | None = None,
        wait_timeout_s: float = 12.0,
    ) -> dict[str, Any]:
        """一键启动免费临时隧道或固定令牌隧道，仅在启动有效时落盘更新公网配置。"""
        clean_mode = mode.strip().lower()
        existing_net = self._store.get_state_copy().get("network") or {}
        if public_base_url is not None:
            clean_public = public_base_url.strip().rstrip("/")
        elif clean_mode == "named_tunnel":
            clean_public = str(existing_net.get("public_base_url") or "").strip().rstrip("/")
        else:
            clean_public = ""

        clean_token = tunnel_token.strip() if isinstance(tunnel_token, str) else ""
        eff_token = (
            clean_token
            if clean_token
            else (self._store.get_tunnel_token() if clean_mode == "named_tunnel" else "")
        )

        mgr_st = await self._tunnel.start(
            mode=clean_mode,
            public_base_url=clean_public,
            tunnel_token=eff_token,
            wait_timeout_s=wait_timeout_s,
        )
        if mgr_st.get("state") != "error":
            self._stale_ephemeral_tunnel_cleared = False
            detected = str(mgr_st.get("public_base_url") or clean_public).strip()
            self._store.update_network(
                mode=clean_mode,
                public_base_url=detected,
                tunnel_token=clean_token if clean_token else None,
            )
        return self.get_tunnel_status()

    async def stop_public_tunnel(self, *, reset_to_lan: bool = False) -> dict[str, Any]:
        """优雅停止一键托管的公网隧道进程并按需切回纯局域网模式。"""
        self._stale_ephemeral_tunnel_cleared = False
        await self._tunnel.stop(reset_to_lan=reset_to_lan)
        if reset_to_lan:
            self._store.update_network(mode="lan", public_base_url="")
        return self.get_tunnel_status()

    def _sync_static_mcp_token(
        self,
        token: str,
        bot_id: str,
        *,
        previous_token: str | None = None,
    ) -> None:
        mcp_handle = getattr(self._runtime, "mcp_handle", None)
        verifier = getattr(mcp_handle, "token_verifier", None) if mcp_handle is not None else None
        if verifier is None:
            return
        if previous_token and hasattr(verifier, "revoke_opaque_token"):
            verifier.revoke_opaque_token(previous_token)
        if token and hasattr(verifier, "register_opaque_token"):
            verifier.register_opaque_token(token, bot_id=bot_id)

    def build_mcp_onboarding(
        self,
        *,
        target: str,
        token_mode: str = "static",
        bot_id: str | None = None,
        rotate_static: bool = False,
        ttl_s: int = 86400,
    ) -> dict[str, Any]:
        """生成带实时公网/局域网 /mcp 地址与可用令牌的一键 Bot 接入话术包。"""
        clean_mode = token_mode.strip().lower()
        if clean_mode not in {"static", "jwt"}:
            raise ValueError(f"不支持的令牌模式：{token_mode}")

        clean_target = target.strip().lower()
        target_default_bots = {
            "grok": "grok-bot",
            "claude_channel": "claude-channel",
            "chatgpt": "chatgpt-mcp",
            "openai_dots": "openai-dots-mcp",
        }
        default_bot = (
            bot_id.strip()
            if isinstance(bot_id, str) and bot_id.strip()
            else target_default_bots.get(clean_target, "generic-webhook")
        )
        endpoints = self.build_network_endpoints()
        is_public = bool(self._store.get_state_copy()["network"].get("public_base_url"))

        if clean_mode == "static":
            if clean_target in {"claude_channel", "chatgpt", "openai_dots"}:
                token, token_owner_bot, prev_tok = self._store.get_or_create_bot_mcp_static_token(
                    bot_id=default_bot,
                    rotate=rotate_static,
                )
            else:
                token, token_owner_bot, prev_tok = self._store.get_or_create_mcp_static_token(
                    bot_id=default_bot,
                    rotate=rotate_static,
                )
            self._sync_static_mcp_token(token, token_owner_bot, previous_token=prev_tok)
            eff_bot = default_bot
            expires_in: int | None = None
        else:
            token, expires_in = self._store.issue_mcp_access_token(default_bot, ttl_s=ttl_s)
            eff_bot = default_bot

        return build_bot_onboarding_bundle(
            target=target,
            mcp_url=endpoints["mcp_url"],
            webhook_url=f"{endpoints['base_url']}/adapters/{eff_bot}/webhook",
            token=token,
            token_mode=clean_mode,
            expires_in=expires_in,
            bot_id=eff_bot,
            is_public_url=is_public,
        )

    def scan_builtin_manifests(self) -> dict[str, tuple[AdapterManifest, Path]]:
        """扫描磁盘插件目录收集全部内置合规适配器清单。"""
        found: dict[str, tuple[AdapterManifest, Path]] = {}
        for directory in self._plugin_dirs:
            if not directory.is_dir():
                continue
            for child in sorted(directory.iterdir(), key=lambda p: p.name):
                if child.is_symlink() or not child.is_dir() or child.name.startswith(("_", ".")):
                    continue
                m_file = child / "manifest.json"
                if not m_file.is_file():
                    continue
                try:
                    raw = json.loads(m_file.read_text(encoding="utf-8"))
                    manifest = AdapterManifest.model_validate(raw)
                except Exception:  # noqa: BLE001
                    continue
                if manifest.id in found:
                    continue
                if not is_hub_version_compatible(manifest.compatible_hub, hub_version=__version__):
                    continue
                found[manifest.id] = (manifest, child)
        return found

    def get_northbridge_recipes_catalog(self) -> dict[str, Any]:
        """返回下一代北桥 5 大协议驱动与全部声明式 YAML 配方目录。"""
        return get_default_recipe_registry().build_catalog_payload()

    async def discover_local_bots(self) -> dict[str, Any]:
        """静默扫描本机已安装的自主 CLI 代理与常见本地 Bot 端口服务。"""
        return await discover_local_bots()

    async def sniff_bot_url(self, url: str, *, api_key: str = "") -> dict[str, Any]:
        """智能地址嗅探（Paste Anything）：贴任意 URL 自动识别协议与配方。"""
        return await sniff_bot_url(url, api_key=api_key)

    def scan_all_manifests(self) -> dict[str, tuple[AdapterManifest, Path]]:
        """聚合磁盘内置适配器清单、传统模板自定义 Bot 与下一代北桥声明式配方 Bot 清单。"""
        found = self.scan_builtin_manifests()
        recipe_reg = get_default_recipe_registry()
        for custom_id, meta in self._store.list_custom_bots().items():
            if custom_id in found:
                continue
            recipe_id = str(meta.get("recipe_id") or "").strip().lower()
            if recipe_id:
                recipe = recipe_reg.get(recipe_id)
                if recipe is not None:
                    manifest = build_recipe_manifest(
                        bot_id=custom_id,
                        recipe=recipe,
                        display_name=str(meta.get("display_name") or recipe.name),
                        description=str(meta.get("description") or recipe.description),
                    )
                    found[custom_id] = (manifest, Path("."))
                    continue
            template_id = str(meta.get("template_id") or "").strip()
            if template_id not in found:
                continue
            tpl_manifest, tpl_dir = found[template_id]
            custom_manifest = tpl_manifest.model_copy(
                update={
                    "id": custom_id,
                    "display_name": str(meta.get("display_name") or custom_id).strip()[:64],
                    "description": str(
                        meta.get("description") or tpl_manifest.description or ""
                    ).strip()[:512]
                    or tpl_manifest.description,
                }
            )
            found[custom_id] = (custom_manifest, tpl_dir)
        return found

    def list_bot_cards(self) -> dict[str, Any]:
        """构造给前端“我的 Bot”页签的完整脱敏卡片清单及可新增自定义 Bot 模板清单。"""
        builtin_manifests = self.scan_builtin_manifests()
        manifests = self.scan_all_manifests()
        custom_bots = self._store.list_custom_bots()
        loaded_plugins = self.core.router.loaded_plugins
        state = self._store.get_state_copy()
        endpoints = self.build_network_endpoints()
        can_issue_mcp = self._store.can_issue_mcp_token()
        default_bot = self.core.router.default_bot_id or state["routing"].get("default_bot_id")

        cards: list[dict[str, Any]] = []
        for bot_id in sorted(manifests.keys()):
            manifest, _ = manifests[bot_id]
            pub_entry, sec_entry = self._store.get_bot_entry(bot_id)
            loaded = bot_id in loaded_plugins
            enabled = bool(pub_entry.get("enabled")) if pub_entry else loaded
            safe_schema = _sanitize_schema_for_console(bot_id, manifest.config_schema)
            secret_keys = sorted(
                {
                    k
                    for k, v in sec_entry.items()
                    if (isinstance(v, str) and v.strip()) or (isinstance(v, Mapping) and bool(v))
                }
            )
            nested_secret_keys: list[str] = []
            for k, v in sec_entry.items():
                if isinstance(v, Mapping):
                    for sub_k, sub_v in v.items():
                        if isinstance(sub_v, str) and sub_v.strip():
                            nested_secret_keys.append(f"{k}.{sub_k}")
                elif isinstance(v, str) and v.strip():
                    nested_secret_keys.append(str(k))

            bot_endpoints = {
                "webhook_url": f"{endpoints['base_url']}/adapters/{bot_id}/webhook",
                "events_url": f"{endpoints['base_url']}/adapters/{bot_id}/events",
                "mcp_url": endpoints["mcp_url"],
                "mcp_channel_url": endpoints["mcp_channel_url"],
                "oauth_token_available": can_issue_mcp,
            }
            sub_err = self.core.router.subscription_errors.get(bot_id)
            health_ok = loaded and not sub_err
            health_detail = (
                "已加载就绪"
                if health_ok
                else (sub_err or ("未启用" if not enabled else "待配置或未就绪"))
            )
            custom_meta = custom_bots.get(bot_id)
            recipe_id = str(custom_meta.get("recipe_id") or "") if custom_meta else ""
            driver_id = str(custom_meta.get("driver") or "") if custom_meta else ""
            driver_label = (
                str(DRIVER_METADATA[driver_id]["short_label"])
                if driver_id in DRIVER_METADATA
                else ("内置兼容" if not custom_meta else "传统模板")
            )
            cards.append(
                {
                    "bot_id": bot_id,
                    "display_name": manifest.display_name,
                    "description": manifest.description,
                    "version": manifest.version,
                    "maturity": manifest.maturity.value,
                    "is_custom": custom_meta is not None,
                    "template_id": str(custom_meta.get("template_id")) if custom_meta else None,
                    "recipe_id": recipe_id or None,
                    "driver": driver_id or None,
                    "driver_label": driver_label,
                    "enabled": enabled,
                    "loaded": loaded,
                    "is_default": bool(default_bot and bot_id == default_bot),
                    "capabilities": manifest.capabilities.model_dump(mode="json"),
                    "config_schema": safe_schema,
                    "configured_values": redact_value(dict(pub_entry.get("config") or {})),
                    "secret_fields_configured": sorted(set(secret_keys + nested_secret_keys)),
                    "auto_endpoints": bot_endpoints,
                    "health": {
                        "ok": health_ok,
                        "detail": health_detail,
                    },
                }
            )

        ordered_tpl_ids = [tid for tid in _PREFERRED_TEMPLATE_IDS if tid in builtin_manifests]
        for tid in sorted(builtin_manifests.keys()):
            if tid not in ordered_tpl_ids and tid != "local-companion":
                ordered_tpl_ids.append(tid)
        templates = [
            {
                "template_id": tid,
                "display_name": builtin_manifests[tid][0].display_name,
                "description": builtin_manifests[tid][0].description,
                "config_schema": _sanitize_schema_for_console(
                    tid, builtin_manifests[tid][0].config_schema
                ),
            }
            for tid in ordered_tpl_ids
        ]

        return {
            "default_bot_id": default_bot,
            "voice_aliases": state["routing"].get("voice_aliases") or {},
            "bots": cards,
            "templates": templates,
            "northbridge": self.get_northbridge_recipes_catalog(),
        }

    def _load_single_adapter(
        self,
        *,
        bot_id: str,
        manifest: AdapterManifest,
        plugin_dir: Path,
        merged_cfg: Mapping[str, Any],
        is_custom: bool,
    ) -> tuple[Any | None, AdapterManifest, str | None]:
        """统一实例化内置插件、传统模板自定义 Bot 或下一代北桥声明式配方引擎。"""
        if is_custom:
            custom_meta = self._store.list_custom_bots().get(bot_id) or {}
            recipe_id = str(custom_meta.get("recipe_id") or "").strip().lower()
            driver_id = str(custom_meta.get("driver") or "").strip().lower()
            if recipe_id or driver_id:
                recipe = get_default_recipe_registry().get(recipe_id) if recipe_id else None
                if recipe is not None:
                    missing_labels: list[str] = []
                    for field in recipe.fields:
                        if not field.required:
                            continue
                        val = merged_cfg.get(field.key)
                        if val is None or (isinstance(val, str) and not val.strip()):
                            val = field.default
                        if val is None or (isinstance(val, str) and not val.strip()):
                            missing_labels.append(field.label or field.key)
                    if missing_labels:
                        return (
                            None,
                            manifest,
                            f"缺少必填配置项：{'、'.join(missing_labels)}，请补全后保存启用",
                        )
                try:
                    instance = instantiate_northbridge_adapter(
                        bot_id=bot_id,
                        driver=driver_id or (recipe.driver if recipe else ""),
                        config=merged_cfg,
                        recipe=recipe,
                        inbox=getattr(self.core, "voice_inbox", None),
                        has_active_listener=getattr(
                            self.core, "has_active_mcp_listener", None
                        ),
                    )
                    return instance, manifest, None
                except Exception as exc:  # noqa: BLE001
                    return None, manifest, mask_secrets(str(exc))

            cfg_with_id = dict(merged_cfg)
            cfg_with_id["bot_id"] = bot_id
            try:
                instance = _instantiate_plugin_from_dir(
                    plugin_dir,
                    manifest,
                    cfg_with_id,
                    media_resolver=getattr(self.core.router, "media_resolver", None),
                )
                return instance, manifest, None
            except Exception as exc:  # noqa: BLE001
                return None, manifest, mask_secrets(str(exc))

        extra = dict(self.config.extra_sections or {})
        adapters_sec = (
            dict(extra.get("adapters") or {})
            if isinstance(extra.get("adapters"), Mapping)
            else {}
        )
        adapters_sec[bot_id] = dict(merged_cfg)
        extra["adapters"] = adapters_sec
        sub_cfg = self.config.model_copy(
            update={
                "plugins_dir": plugin_dir.parent,
                "extra_sections": extra,
            }
        )
        loader = PluginLoader(
            sub_cfg,
            hub_version=__version__,
            fallback_adapters_dir=plugin_dir.parent,
            media_resolver=getattr(self.core.router, "media_resolver", None),
        )
        load_res = loader.discover_and_load(enabled_bots=[bot_id])
        rec = load_res.loaded.get(bot_id)
        if rec is None:
            skip_reason = (
                load_res.skipped[0].reason if load_res.skipped else "适配器初始化参数未就绪"
            )
            return None, manifest, str(skip_reason)
        return rec.proxy.adapter, rec.manifest, None

    async def create_custom_bot(
        self,
        *,
        bot_id: str,
        template_id: str = "",
        recipe_id: str | None = None,
        display_name: str,
        description: str = "",
        enabled: bool = True,
        raw_config: Mapping[str, Any] | None = None,
        make_default: bool = False,
    ) -> dict[str, Any]:
        """通过控制台基于下一代北桥配方或传统模板创建新的 Bot 实例并立即热生效。"""
        clean_id = bot_id.strip().lower()
        if not _CUSTOM_BOT_ID_RE.fullmatch(clean_id):
            raise ValueError(
                "自定义 Bot 标识仅支持小写字母、数字与连字符，长度 3..64 位（如 my-openclaw）"
            )
        builtin = self.scan_builtin_manifests()
        if clean_id in builtin or clean_id in self._store.list_custom_bots():
            raise ValueError(f"Bot 标识 {clean_id} 已存在，请更换其他名称")

        # 优先判定是否为下一代北桥声明式配方
        recipe_reg = get_default_recipe_registry()
        resolved_recipe_id = (recipe_id or "").strip().lower()
        clean_tpl = (template_id or "").strip().lower()
        if not resolved_recipe_id and clean_tpl.startswith("recipe:"):
            resolved_recipe_id = clean_tpl.split(":", 1)[1].strip()
        if not resolved_recipe_id and clean_tpl and clean_tpl not in builtin:
            if recipe_reg.get(clean_tpl) is not None:
                resolved_recipe_id = clean_tpl

        if resolved_recipe_id:
            recipe = recipe_reg.get(resolved_recipe_id)
            if recipe is None:
                raise ValueError(f"未找到北桥声明式配方：{resolved_recipe_id}")
            self._store.register_custom_bot(
                clean_id,
                template_id=f"recipe:{recipe.id}",
                display_name=display_name.strip() or recipe.name,
                description=description.strip() or recipe.description,
                recipe_id=recipe.id,
                driver=recipe.driver,
            )
            return await self.save_and_reload_bot(
                clean_id,
                enabled=enabled,
                raw_config=dict(raw_config or {}),
                make_default=make_default,
            )

        if clean_tpl not in builtin or clean_tpl == "local-companion":
            raise ValueError(f"不支持的 Bot 模板类型：{template_id}")

        self._store.register_custom_bot(
            clean_id,
            template_id=clean_tpl,
            display_name=display_name.strip() or clean_id,
            description=description.strip() or builtin[clean_tpl][0].description or "",
        )
        return await self.save_and_reload_bot(
            clean_id,
            enabled=enabled,
            raw_config=dict(raw_config or {}),
            make_default=make_default,
        )

    async def delete_custom_bot(self, bot_id: str) -> dict[str, Any]:
        """删除控制台新增的自定义 Bot（内置适配器受保护禁止删除）。"""
        clean_id = bot_id.strip()
        if clean_id not in self._store.list_custom_bots():
            raise ValueError(f"仅允许删除在控制台新增的自定义 Bot，内置适配器 {clean_id} 不可删除")
        await self.core.router.unload_adapter(clean_id)
        self._store.delete_custom_bot(clean_id)
        return {"ok": True, "bot_id": clean_id}

    async def save_and_reload_bot(
        self,
        bot_id: str,
        *,
        enabled: bool,
        raw_config: Mapping[str, Any],
        make_default: bool = False,
        clear_secrets: list[str] | None = None,
    ) -> dict[str, Any]:
        """校验并持久化单个 Bot 配置，并执行单插件热加载或卸载。"""
        manifests = self.scan_all_manifests()
        if bot_id not in manifests:
            raise KeyError(f"未找到适配器 {bot_id}")

        manifest, plugin_dir = manifests[bot_id]
        if bot_id == "local-companion":
            for forbidden in _LOCAL_COMPANION_FORBIDDEN_FIELDS:
                val = raw_config.get(forbidden)
                if isinstance(val, str) and val.strip():
                    raise ValueError(
                        f"出于安全隔离要求，本地伴侣套接字插件严禁传入 {forbidden} 凭据字段"
                    )

        write_only_paths = _extract_write_only_paths(manifest.config_schema)
        pub_cfg, sec_updates = _split_public_and_secret_fields(raw_config, write_only_paths)
        self._store.save_bot_entry(
            bot_id,
            enabled=enabled,
            public_config=pub_cfg,
            secret_updates=sec_updates,
            clear_secrets=clear_secrets,
        )

        hot_reloaded = False
        reload_error: str | None = None
        cleaned_clear_keys = [
            str(item).strip() for item in (clear_secrets or []) if str(item).strip()
        ]
        # 若管理员在同一请求中清除了旧键但又直接填入新值，则不将该键纳入本地缓存清密集合
        effective_clear_keys = [k for k in cleaned_clear_keys if k not in sec_updates]
        existing_proxy = self.core.router._loader.get_proxy(bot_id)
        is_custom = bot_id in self._store.list_custom_bots()

        if not enabled:
            # 先卸载旧实例，确保其在途令牌刷新完成并释锁后再执行清密，防止旧缓存写盘复活或死锁
            await self.core.router.unload_adapter(bot_id)
            if effective_clear_keys:
                if existing_proxy is not None:
                    await self._invoke_clear_persisted_secrets(
                        existing_proxy.adapter, effective_clear_keys
                    )
                else:
                    merged_cfg = self._store.build_merged_adapter_config(bot_id)
                    temp_adapter, _resolved_manifest, _err = self._load_single_adapter(
                        bot_id=bot_id,
                        manifest=manifest,
                        plugin_dir=plugin_dir,
                        merged_cfg=merged_cfg,
                        is_custom=is_custom,
                    )
                    if temp_adapter is not None:
                        await self._invoke_clear_persisted_secrets(
                            temp_adapter, effective_clear_keys
                        )
                        close_fn = getattr(temp_adapter, "close", None)
                        if callable(close_fn):
                            try:
                                res = close_fn()
                                if inspect.isawaitable(res):
                                    await res
                            except Exception:  # noqa: BLE001
                                pass
            hot_reloaded = True
        else:
            merged_cfg = self._store.build_merged_adapter_config(bot_id)
            adapter_obj, resolved_manifest, reload_error = self._load_single_adapter(
                bot_id=bot_id,
                manifest=manifest,
                plugin_dir=plugin_dir,
                merged_cfg=merged_cfg,
                is_custom=is_custom,
            )
            if adapter_obj is not None:
                self._bind_adapter_secret_persister(bot_id, adapter_obj)
                # 先卸载关闭旧实例（等待在途刷新结束并释锁），再执行显式清密与新实例注册订阅
                await self.core.router.unload_adapter(bot_id)
                if effective_clear_keys:
                    if existing_proxy is not None:
                        await self._invoke_clear_persisted_secrets(
                            existing_proxy.adapter, effective_clear_keys
                        )
                    await self._invoke_clear_persisted_secrets(
                        adapter_obj, effective_clear_keys
                    )
                self.core.router.register_adapter(
                    bot_id,
                    adapter_obj,
                    manifest=resolved_manifest,
                    overwrite=True,
                    make_default=make_default,
                )
                await self.core.router.subscribe_all_events(self.core._on_adapter_outbound_event)
                hot_reloaded = True

        if make_default and enabled and bot_id in self.core.router.loaded_plugins:
            self.core.router.set_default_bot(bot_id)
            self._store.update_routing(default_bot_id=bot_id)

        cards = self.list_bot_cards()["bots"]
        updated_card = next((c for c in cards if c["bot_id"] == bot_id), None)
        return {
            "ok": reload_error is None,
            "bot": updated_card,
            "hot_reloaded": hot_reloaded,
            "error": reload_error,
        }

    async def test_bot_connection(self, bot_id: str) -> dict[str, Any]:
        """对指定 Bot 执行安全连通性自检并返回耗时与中文诊断详情。"""
        start = time.monotonic()
        manifests = self.scan_all_manifests()
        if bot_id not in manifests:
            raise KeyError(f"未找到适配器 {bot_id}")

        if bot_id == "local-companion":
            merged = self._store.build_merged_adapter_config(bot_id)
            sock_path = str(
                merged.get("socket_path")
                or os.environ.get("BOTBOD_LOCAL_COMPANION_SOCKET_PATH")
                or "/run/botbod-companion/companion.sock"
            )
            ok, detail = await asyncio.to_thread(_probe_unix_socket, sock_path)
            return {
                "ok": ok,
                "bot_id": bot_id,
                "latency_ms": int((time.monotonic() - start) * 1000),
                "detail": detail,
                "discovered": {"socket_path": sock_path},
            }

        if bot_id not in self.core.router.loaded_plugins:
            return {
                "ok": False,
                "bot_id": bot_id,
                "latency_ms": int((time.monotonic() - start) * 1000),
                "detail": "适配器尚未启用或未完成有效配置，请先填写必填项并保存启用",
            }

        try:
            statuses = await self.core.router.health_check(bot_id=bot_id)
            status_obj = statuses.get(bot_id)
            ok = bool(status_obj and getattr(status_obj, "healthy", False))
            detail = str(
                getattr(status_obj, "detail", "")
                or ("连通性健康检查通过" if ok else "上游暂不可达")
            )
        except Exception as exc:  # noqa: BLE001
            ok = False
            detail = f"健康探测异常：{mask_secrets(str(exc))}"

        return {
            "ok": ok,
            "bot_id": bot_id,
            "latency_ms": int((time.monotonic() - start) * 1000),
            "detail": detail,
        }

    async def greet_bot(
        self,
        bot_id: str,
        *,
        prompt: str = "你好！请用一句简短友好的中文向你的桌面硬件主人打个招呼。",
        speak_on_device: bool = True,
        node_id: str | None = None,
        timeout_s: float = 12.0,
    ) -> dict[str, Any]:
        """一键连接并让 Bot 回复打招呼，随后推送至硬件或浏览器发声完成 10 秒端到端闭环。"""
        start = time.monotonic()
        manifests = self.scan_all_manifests()
        if bot_id not in manifests:
            raise KeyError(f"未找到适配器 {bot_id}")
        if bot_id not in self.core.router.loaded_plugins:
            return {
                "ok": False,
                "bot_id": bot_id,
                "latency_ms": int((time.monotonic() - start) * 1000),
                "reply_text": "",
                "detail": "该 Bot 尚未启用或加载失败，请检查必填项并先保存启用",
            }

        custom_meta = self._store.list_custom_bots().get(bot_id) or {}
        driver_id = str(custom_meta.get("driver") or "")

        # 双向 MCP 属于被动信箱模型：写入一条测试语音消息并立刻用语音反馈闭环引导
        if driver_id == "mcp-bidirectional":
            proxy = self.core.router.get_proxy(bot_id)
            turn_id = f"greet-{secrets.token_hex(6)}"
            sess_id = f"greet-sess-{bot_id}"
            target_node = (node_id or "").strip() or "console-preview"
            await proxy.dispatch_turn(
                TurnContext(
                    turn_id=turn_id,
                    node_id=target_node,
                    bot_id=bot_id,
                    session_id=sess_id,
                    modality=TurnModality.TEXT,
                    text=prompt,
                )
            )
            reply_text = "测试语音已写入双向 MCP 语音信箱，请让远端客户端读取并回复。"
            tts_info: dict[str, Any] | None = None
            try:
                online_devs = [d for d in self.list_devices_view() if d.get("online")]
                target_mode = "both" if (speak_on_device and online_devs) else "browser"
                tts_info = await self.test_tts_output(
                    text=reply_text,
                    target=target_mode,
                    node_id=node_id,
                )
            except Exception:  # noqa: BLE001
                tts_info = None
            return {
                "ok": True,
                "bot_id": bot_id,
                "latency_ms": int((time.monotonic() - start) * 1000),
                "reply_text": reply_text,
                "detail": "已写入双向 MCP 语音信箱并播报引导提示",
                "tts": tts_info,
            }

        # 其余主动型驱动（HTTP 流式 / A2A / ACP 本机 / 传统适配器）真实派发一轮并等待回答。
        # 试探回合固定使用虚拟预览节点 console-preview，避免触发 HubCore 对真实在线硬件
        # 的自动朗读，确保后续统一由 test_tts_output 按 speak_on_device 精确播报唯一一次。
        turn_id = f"greet-{secrets.token_hex(6)}"
        sess_id = f"greet-sess-{bot_id}-{secrets.token_hex(3)}"
        probe_node = "console-preview"
        sub = self.core.event_bus.subscribe(
            bot_id=bot_id,
            event_types=("text_delta", "task_done", "task_error"),
        )
        chunks: list[str] = []
        final_text = ""
        error_msg = ""
        try:
            ack = await self.core.router.dispatch_turn(
                TurnContext(
                    turn_id=turn_id,
                    node_id=probe_node,
                    bot_id=bot_id,
                    session_id=sess_id,
                    modality=TurnModality.TEXT,
                    text=prompt,
                )
            )
            deadline = time.monotonic() + max(1.0, min(30.0, float(timeout_s)))
            while time.monotonic() < deadline:
                remain = max(0.05, deadline - time.monotonic())
                try:
                    ev = await sub.get(timeout=min(remain, 0.5))
                except TimeoutError:
                    continue
                if ev.task_id and ack.task_id and ev.task_id != ack.task_id:
                    continue
                if ev.event_type == "text_delta":
                    txt = str(ev.payload.get("text") or "")
                    if ev.payload.get("final") is True and txt:
                        final_text = txt
                    elif txt:
                        chunks.append(txt)
                elif ev.event_type == "task_done":
                    if not final_text:
                        final_text = "".join(chunks).strip() or str(
                            ev.payload.get("summary_text") or ""
                        ).strip()
                    break
                elif ev.event_type == "task_error":
                    error_msg = str(ev.payload.get("message") or "智能体返回错误")
                    break
        except Exception as exc:  # noqa: BLE001
            error_msg = mask_secrets(str(exc))
        finally:
            sub.close()

        reply_text = (final_text or "".join(chunks)).strip()
        latency_ms = int((time.monotonic() - start) * 1000)
        if error_msg and not reply_text:
            return {
                "ok": False,
                "bot_id": bot_id,
                "latency_ms": latency_ms,
                "reply_text": "",
                "detail": f"打招呼测试未通过：{mask_secrets(error_msg)}",
            }
        if not reply_text:
            return {
                "ok": False,
                "bot_id": bot_id,
                "latency_ms": latency_ms,
                "reply_text": "",
                "detail": (
                    "已成功发送问候，但在限定时间内未收到回复"
                    "（如为异步 IM 机器人请检查聊天软件）"
                ),
            }

        tts_info = None
        try:
            online_devs = [d for d in self.list_devices_view() if d.get("online")]
            target_mode = "both" if (speak_on_device and online_devs) else "browser"
            tts_info = await self.test_tts_output(
                text=reply_text[:240],
                target=target_mode,
                node_id=node_id,
            )
        except Exception:  # noqa: BLE001
            tts_info = None

        return {
            "ok": True,
            "bot_id": bot_id,
            "latency_ms": latency_ms,
            "reply_text": reply_text,
            "detail": f"智能体已回复（耗时 {latency_ms} ms）并完成语音播报验收",
            "tts": tts_info,
        }

    def apply_routing(
        self,
        *,
        default_bot_id: str | None = None,
        voice_aliases: Mapping[str, list[str]] | None = None,
    ) -> dict[str, Any]:
        saved = self._store.update_routing(
            default_bot_id=default_bot_id,
            voice_aliases=voice_aliases,
        )
        if default_bot_id is not None and default_bot_id.strip():
            self.core.router.set_default_bot(default_bot_id.strip())
        if voice_aliases is not None:
            self.core.router.set_voice_aliases(saved["voice_aliases"])
        return saved

    def _bind_adapter_secret_persister(self, bot_id: str, adapter_obj: Any) -> None:
        """为声明 bind_secret_persister 的任意适配器挂载带 CAS 校验的轮转秘密回写钩子。"""
        bind_persister = getattr(adapter_obj, "bind_secret_persister", None)
        if not callable(bind_persister):
            return
        try:
            bind_persister(
                lambda updates, expected=None, _bid=bot_id: (
                    self._store.update_bot_rotated_secrets(
                        _bid,
                        updates,
                        expected_previous=expected,
                    )
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "为适配器 %s 绑定轮转秘密回写钩子失败已隔离: %s",
                bot_id,
                mask_secrets(str(exc)),
            )

    async def _invoke_clear_persisted_secrets(
        self,
        adapter_obj: Any,
        cleared_keys: Sequence[str],
    ) -> None:
        """在收到控制台显式 clear_secrets 时触发适配器清理本地轮转秘密缓存。"""
        clear_fn = getattr(adapter_obj, "clear_persisted_secrets", None)
        if not callable(clear_fn):
            return
        try:
            res = clear_fn(list(cleared_keys))
            if inspect.isawaitable(res):
                await res
        except Exception as exc:  # noqa: BLE001
            logger.warning("显式清理适配器持久化秘密缓存异常已隔离: %s", mask_secrets(str(exc)))

    def apply_security_policy(
        self,
        *,
        dnd_enabled: bool | None = None,
        quiet_hours: Mapping[str, Any] | None = None,
        approval_timeout_s: float | None = None,
        camera_authorized_nodes: list[str] | None = None,
        require_physical_for_high_risk: bool | None = None,
        require_approval_for_camera: bool | None = None,
    ) -> dict[str, Any]:
        """持久化安全策略并实时热同步至中枢 PolicyEngine、ApprovalGate 与注册表。"""
        saved = self._store.update_security(
            dnd_enabled=dnd_enabled,
            quiet_hours=quiet_hours,
            approval_timeout_s=approval_timeout_s,
            camera_authorized_nodes=camera_authorized_nodes,
            require_physical_for_high_risk=require_physical_for_high_risk,
            require_approval_for_camera=require_approval_for_camera,
        )
        updates: dict[str, Any] = {
            "dnd_enabled": bool(saved["dnd_enabled"]),
            "approval_timeout_s": float(saved["approval_timeout_s"]),
            "camera_authorized_nodes": frozenset(saved["camera_authorized_nodes"]),
            "require_approval_for_camera": bool(
                saved.get("require_approval_for_camera", self.config.require_approval_for_camera)
            ),
        }
        new_cfg = self.config.model_copy(update=updates)
        self._runtime.config = new_cfg
        self.core.config = new_cfg
        if getattr(self.core, "policy", None) is not None:
            self.core.policy.config = new_cfg
        if getattr(self.core, "approval_gate", None) is not None:
            self.core.approval_gate.config = new_cfg

        if camera_authorized_nodes is not None:
            allowed_set = set(saved["camera_authorized_nodes"])
            for summary in self.core.registry.list_devices(include_offline=True):
                full_dev = self.core.registry.get_device(summary.node_id)
                if full_dev is None or getattr(full_dev, "unregistered", False):
                    continue
                should_allow = full_dev.node_id in allowed_set
                if full_dev.camera_authorized != should_allow:
                    try:
                        self.core.registry.set_camera_authorized(full_dev.node_id, should_allow)
                    except Exception:  # noqa: BLE001
                        pass

        return self.get_security_policy()

    def get_security_policy(self) -> dict[str, Any]:
        sec = self._store.get_state_copy()["security"]
        pending_ids: list[str] = []
        if getattr(self.core, "approval_gate", None) is not None:
            pending_ids = list(self.core.approval_gate.get_pending_ids())
        return {
            "dnd_enabled": bool(self.config.dnd_enabled),
            "quiet_hours": sec.get("quiet_hours")
            or {"enabled": False, "start": "23:00", "end": "07:30"},
            "approval_timeout_s": float(self.config.approval_timeout_s),
            "camera_authorized_nodes": sorted(self.config.camera_authorized_nodes),
            "require_physical_for_high_risk": bool(sec.get("require_physical_for_high_risk", True)),
            "require_approval_for_camera": bool(self.config.require_approval_for_camera),
            "pending_approvals": [{"approval_id": aid} for aid in pending_ids],
        }

    def get_media_config_view(self) -> dict[str, Any]:
        """返回脱敏后的完整开源语音引擎配置、宿主机组件就绪态与可试听在线硬件列表。"""
        saved = dict(self._store.get_state_copy().get("media") or {})
        live_cfg = self.core.media.config
        caps = self.core.media.describe_capabilities()
        secrets_map = self._store.get_media_secrets()
        online_devices = [
            {
                "node_id": d["node_id"],
                "display_name": d["display_name"],
                "transport": d["transport"],
            }
            for d in self.list_devices_view()
            if d.get("online")
        ]
        from botbod_hub.media.cloud_providers import CLOUD_VOICE_PRESETS

        return {
            "mode": str(saved.get("mode") or ("stub" if live_cfg.stub_enabled else "cloud")),
            "stub_enabled": bool(live_cfg.stub_enabled),
            "stt_engine": str(saved.get("stt_engine") or live_cfg.stt_engine),
            "tts_engine": str(saved.get("tts_engine") or live_cfg.tts_engine),
            "whisper_model": str(saved.get("whisper_model") or live_cfg.whisper_model),
            "whisper_device": str(saved.get("whisper_device") or live_cfg.whisper_device),
            "whisper_compute_type": str(
                saved.get("whisper_compute_type") or live_cfg.whisper_compute_type
            ),
            "stt_language": str(saved.get("stt_language") or live_cfg.stt_language or "zh"),
            "stt_api_base": str(saved.get("stt_api_base") or live_cfg.stt_api_base or ""),
            "stt_model": str(saved.get("stt_model") or live_cfg.stt_model),
            "tts_voice": str(
                saved.get("tts_voice")
                or saved.get("voice")
                or live_cfg.tts_voice
                or "zh-CN-XiaoxiaoNeural"
            ),
            "voice": str(
                saved.get("tts_voice")
                or saved.get("voice")
                or live_cfg.tts_voice
                or "zh-CN-XiaoxiaoNeural"
            ),
            "tts_api_base": str(saved.get("tts_api_base") or live_cfg.tts_api_base or ""),
            "tts_model": str(saved.get("tts_model") or live_cfg.tts_model),
            "piper_model_path": str(
                saved.get("piper_model_path") or live_cfg.piper_model_path or ""
            ),
            "auto_tts_on_bot_reply": bool(
                saved.get("auto_tts_on_bot_reply", live_cfg.auto_tts_on_bot_reply)
            ),
            "stt_url": str(saved.get("stt_url") or live_cfg.stt_url or ""),
            "tts_url": str(saved.get("tts_url") or live_cfg.tts_url or ""),
            "api_key_configured": bool(secrets_map["api_key"]),
            "stt_api_key_configured": bool(secrets_map["stt_api_key"] or secrets_map["api_key"]),
            "tts_api_key_configured": bool(secrets_map["tts_api_key"] or secrets_map["api_key"]),
            "cloud_presets": CLOUD_VOICE_PRESETS,
            "capabilities": caps,
            "online_devices": online_devices,
        }

    def _build_live_media_config(
        self,
        saved_media: Mapping[str, Any],
        secrets_map: Mapping[str, str],
    ) -> tuple[MediaConfig, str]:
        """根据控制台保存的语音配置与隔离密钥构建新的 MediaConfig 并推导 media_stub_mode。"""
        raw_mode = str(saved_media.get("mode") or "").strip().lower()
        stt_eng = str(saved_media.get("stt_engine") or "").strip()
        tts_eng = str(saved_media.get("tts_engine") or "").strip()

        if not stt_eng:
            stt_eng = "deterministic-local" if raw_mode == "stub" else "faster-whisper"
        if not tts_eng:
            tts_eng = "deterministic-local" if raw_mode == "stub" else "edge-tts"

        use_stub = (
            raw_mode == "stub"
            and stt_eng.lower() == "deterministic-local"
            and tts_eng.lower() == "deterministic-local"
        ) or (
            stt_eng.lower() == "deterministic-local" and tts_eng.lower() == "deterministic-local"
        )
        stub_mode = "enabled" if use_stub else "disabled"

        shared_key = str(secrets_map.get("api_key") or "").strip() or None
        overrides: dict[str, Any] = {
            "stub_mode": stub_mode,
            "stt_engine": stt_eng,
            "tts_engine": tts_eng,
            "whisper_model": str(saved_media.get("whisper_model") or "small"),
            "whisper_device": str(saved_media.get("whisper_device") or "auto"),
            "whisper_compute_type": str(saved_media.get("whisper_compute_type") or "int8"),
            "stt_language": str(saved_media.get("stt_language") or "zh") or None,
            "api_key": shared_key,
            "stt_api_base": str(saved_media.get("stt_api_base") or "").strip() or None,
            "stt_api_key": str(secrets_map.get("stt_api_key") or "").strip() or shared_key,
            "stt_model": str(saved_media.get("stt_model") or "whisper-1"),
            "tts_voice": (
                str(saved_media.get("tts_voice") or saved_media.get("voice") or "").strip()
                or None
            ),
            "tts_api_base": str(saved_media.get("tts_api_base") or "").strip() or None,
            "tts_api_key": str(secrets_map.get("tts_api_key") or "").strip() or shared_key,
            "tts_model": str(saved_media.get("tts_model") or "tts-1"),
            "piper_model_path": str(saved_media.get("piper_model_path") or "").strip() or None,
            "auto_tts_on_bot_reply": bool(saved_media.get("auto_tts_on_bot_reply", False)),
            "stt_url": str(saved_media.get("stt_url") or "").strip() or None,
            "tts_url": str(saved_media.get("tts_url") or "").strip() or None,
        }
        new_media_cfg = MediaConfig.from_hub_config(
            self.config,
            env={},
            overrides=overrides,
        )
        return new_media_cfg, stub_mode

    async def apply_media_config(
        self,
        *,
        mode: str | None = None,
        stt_engine: str | None = None,
        tts_engine: str | None = None,
        whisper_model: str | None = None,
        whisper_device: str | None = None,
        whisper_compute_type: str | None = None,
        stt_language: str | None = None,
        stt_api_base: str | None = None,
        stt_model: str | None = None,
        stt_api_key: str | None = None,
        tts_voice: str | None = None,
        tts_api_base: str | None = None,
        tts_model: str | None = None,
        tts_api_key: str | None = None,
        piper_model_path: str | None = None,
        auto_tts_on_bot_reply: bool | None = None,
        stt_url: str | None = None,
        tts_url: str | None = None,
        voice: str | None = None,
        api_key: str | None = None,
        clear_secrets: list[str] | None = None,
    ) -> dict[str, Any]:
        """持久化开源语音引擎参数并立即热重建 MediaPipeline，无需重启中枢。"""
        # 兼容只传旧 mode 字段的调用：根据模式自动推导对应默认引擎
        resolved_stt = stt_engine
        resolved_tts = tts_engine
        if mode is not None and resolved_stt is None and resolved_tts is None:
            m_low = mode.strip().lower()
            if m_low == "stub":
                resolved_stt = "deterministic-local"
                resolved_tts = "deterministic-local"
            elif m_low == "local":
                resolved_stt = "faster-whisper"
                resolved_tts = "system-local"

        eff_mode = mode
        if eff_mode is None:
            saved_media_now = self._store.get_state_copy()["media"]
            stt_check = (resolved_stt or saved_media_now.get("stt_engine", "")).lower()
            tts_check = (resolved_tts or saved_media_now.get("tts_engine", "")).lower()
            if stt_check == "deterministic-local" and tts_check == "deterministic-local":
                eff_mode = "stub"
            elif stt_check == "faster-whisper" and tts_check in {
                "system-local",
                "local-tts",
                "piper",
                "macos-say",
            }:
                eff_mode = "local"
            else:
                eff_mode = "cloud"

        saved_media = self._store.update_media(
            mode=eff_mode,
            stt_engine=resolved_stt,
            tts_engine=resolved_tts,
            whisper_model=whisper_model,
            whisper_device=whisper_device,
            whisper_compute_type=whisper_compute_type,
            stt_language=stt_language,
            stt_api_base=stt_api_base,
            stt_model=stt_model,
            stt_api_key=stt_api_key,
            tts_voice=tts_voice,
            tts_api_base=tts_api_base,
            tts_model=tts_model,
            tts_api_key=tts_api_key,
            piper_model_path=piper_model_path,
            auto_tts_on_bot_reply=auto_tts_on_bot_reply,
            stt_url=stt_url,
            tts_url=tts_url,
            voice=voice,
            api_key=api_key,
            clear_secrets=clear_secrets,
        )
        secrets_map = self._store.get_media_secrets()
        new_media_cfg, stub_mode = self._build_live_media_config(saved_media, secrets_map)
        await self.core.media.reconfigure(new_media_cfg)

        new_hub_cfg = self.config.model_copy(update={"media_stub_mode": stub_mode})
        self._runtime.config = new_hub_cfg
        self.core.config = new_hub_cfg
        return self.get_media_config_view()

    async def test_tts_output(
        self,
        *,
        text: str,
        target: str = "browser",
        node_id: str | None = None,
        voice_id: str | None = None,
        volume_pct: int = 75,
    ) -> dict[str, Any]:
        """执行一键语音试听：支持网页试听、直接推送至在线物理硬件发声或双端同步试听。"""
        clean_target = target.strip().lower()
        if clean_target not in {"browser", "device", "both"}:
            raise ValueError(f"不支持的试听目标：{target}")

        eff_voice = (voice_id or "").strip() or None
        live_mode = "stub" if self.core.media.config.stub_enabled else "live"

        device_result: dict[str, Any] | None = None
        if clean_target in {"device", "both"}:
            devices = self.list_devices_view()
            online_list = [d for d in devices if d.get("online")]
            chosen_node = (node_id or "").strip()
            if chosen_node:
                matched = next((d for d in online_list if d["node_id"] == chosen_node), None)
                if matched is None:
                    return {
                        "ok": False,
                        "target": clean_target,
                        "byte_length": 0,
                        "mode": live_mode,
                        "detail": (
                            f"目标硬件 {chosen_node} 当前不在线或未注册，"
                            "请先确认硬件已连上中枢"
                        ),
                    }
                target_node_id = chosen_node
            else:
                if not online_list:
                    return {
                        "ok": False,
                        "target": clean_target,
                        "byte_length": 0,
                        "mode": live_mode,
                        "detail": (
                            "当前没有在线物理硬件，请先为设备配网连入中枢，"
                            "或切至「网页试听」"
                        ),
                    }
                target_node_id = str(online_list[0]["node_id"])

            speak_res = await self.core.mcp_speak(
                node_id=target_node_id,
                bot_id="console",
                text=text,
                urgency="normal",
                volume_pct=max(0, min(100, int(volume_pct))),
                voice_id=eff_voice,
                user_request="控制台一键真机试听",
            )
            device_result = {
                "delivered": bool(speak_res.get("delivered")),
                "node_id": target_node_id,
                "message_id": speak_res.get("message_id"),
                "applied_volume_pct": speak_res.get("applied_volume_pct"),
                "duration_ms": speak_res.get("duration_ms_est"),
            }

        audio_bytes = b""
        mime_type = "audio/wav"
        engine_id = self.core.media.engines.active_tts_id
        if clean_target in {"browser", "both"}:
            tts_res = await self.core.media.synthesize(
                text,
                voice_id=eff_voice,
                output_format="wav",
                sample_rate_hz=16000,
            )
            audio_bytes = getattr(tts_res, "audio_bytes", b"") or b""
            mime_type = getattr(tts_res, "mime_type", "audio/wav")
            engine_id = getattr(tts_res, "engine_id", engine_id)

        detail_parts: list[str] = []
        if clean_target in {"browser", "both"}:
            detail_parts.append(f"网页合成成功（引擎：{engine_id}）")
        if device_result is not None:
            detail_parts.append(
                f"已推送至在线硬件 {device_result['node_id']} 发声与字幕显示"
                f"（音量 {device_result['applied_volume_pct']}%）"
            )

        resp_payload: dict[str, Any] = {
            "ok": True,
            "target": clean_target,
            "byte_length": len(audio_bytes),
            "mime_type": mime_type,
            "engine_id": engine_id,
            "mode": live_mode,
            "detail": "；".join(detail_parts) or "语音合成试音通道正常",
        }
        if device_result is not None:
            resp_payload["device_delivery"] = device_result
        if audio_bytes and len(audio_bytes) <= 2 * 1024 * 1024:
            resp_payload["audio_base64"] = base64.b64encode(audio_bytes).decode("ascii")
        return resp_payload

    def _is_builtin_bot_explicitly_configured(self, bot_id: str) -> bool:
        """判断内置旧适配器是否通过环境变量或中枢配置文件被显式启用/配置。"""
        extra = (
            self.config.extra_sections
            if isinstance(self.config.extra_sections, Mapping)
            else {}
        )
        bots_sec = extra.get("bots") if isinstance(extra.get("bots"), Mapping) else {}
        raw_enabled = bots_sec.get("enabled_bots")
        if (
            isinstance(raw_enabled, Sequence)
            and not isinstance(raw_enabled, (str, bytes))
            and any(str(item).strip() == bot_id for item in raw_enabled)
        ):
            return True

        adapters_sec = extra.get("adapters") if isinstance(extra.get("adapters"), Mapping) else {}
        bot_cfg = adapters_sec.get(bot_id)
        if isinstance(bot_cfg, Mapping) and any(
            v is not None and (not isinstance(v, str) or bool(v.strip()))
            for v in bot_cfg.values()
        ):
            return True
        endpoints_map = adapters_sec.get("endpoints")
        if isinstance(endpoints_map, Mapping):
            ep_val = endpoints_map.get(bot_id)
            if isinstance(ep_val, str) and ep_val.strip():
                return True

        prefixes = _BUILTIN_BOT_ENV_PREFIXES.get(bot_id, ())
        if prefixes:
            for env_key, env_val in os.environ.items():
                if any(env_key.startswith(prefix) for prefix in prefixes) and str(env_val).strip():
                    return True
        return False

    async def restore_persisted_state(self) -> None:
        """冷重启后自动从持久化控制台状态无损恢复静态 MCP 令牌、语音引擎、安全策略与 Bot 配置。"""
        # 0. 若控制台保存过静态 MCP Bearer 令牌，无论 state.json 是否存在均同步注册至验签器
        for saved_static_tok, saved_static_bot in self._store.list_mcp_static_tokens():
            self._sync_static_mcp_token(saved_static_tok, saved_static_bot)

        if not self._store.has_persisted_state:
            return
        state = self._store.get_state_copy()

        # 0.5 恢复用户在控制台保存的开源语音配置（若曾经在控制台更新过）
        saved_media = state.get("media")
        if isinstance(saved_media, Mapping) and (
            saved_media.get("stt_engine") or saved_media.get("tts_engine")
        ):
            try:
                secrets_map = self._store.get_media_secrets()
                restored_media_cfg, stub_mode = self._build_live_media_config(
                    saved_media, secrets_map
                )
                await self.core.media.reconfigure(restored_media_cfg)
                new_hub_cfg = self.config.model_copy(update={"media_stub_mode": stub_mode})
                self._runtime.config = new_hub_cfg
                self.core.config = new_hub_cfg
            except Exception as exc:  # noqa: BLE001
                logger.warning("冷重启恢复语音引擎配置失败（保留当前默认）: %s", exc)

        # 1. 恢复运行期安全策略（免打扰、拍照白名单与审批超时）
        sec = state.get("security") or {}
        self.apply_security_policy(
            dnd_enabled=bool(sec.get("dnd_enabled", self.config.dnd_enabled)),
            quiet_hours=sec.get("quiet_hours"),
            approval_timeout_s=float(sec.get("approval_timeout_s", self.config.approval_timeout_s)),
            camera_authorized_nodes=list(sec.get("camera_authorized_nodes") or []),
            require_physical_for_high_risk=bool(sec.get("require_physical_for_high_risk", True)),
            require_approval_for_camera=bool(
                sec.get("require_approval_for_camera", self.config.require_approval_for_camera)
            ),
        )

        # 2. 逐个重放用户在控制台保存过的 Bot 配置（含内置适配器与自定义 Bot）
        manifests = self.scan_all_manifests()
        custom_bots = self._store.list_custom_bots()
        saved_bots = state.get("bots") or {}
        enabled_saved_ids: set[str] = set()
        disabled_saved_ids: set[str] = set()
        if isinstance(saved_bots, Mapping):
            for bot_id, entry in saved_bots.items():
                if not isinstance(entry, Mapping):
                    continue
                enabled = bool(entry.get("enabled", False))
                if not enabled:
                    disabled_saved_ids.add(str(bot_id))
                    await self.core.router.unload_adapter(str(bot_id))
                    continue
                enabled_saved_ids.add(str(bot_id))
                if bot_id not in manifests:
                    continue
                try:
                    manifest, plugin_dir = manifests[bot_id]
                    merged_cfg = self._store.build_merged_adapter_config(bot_id)
                    adapter_obj, resolved_manifest, _err = self._load_single_adapter(
                        bot_id=bot_id,
                        manifest=manifest,
                        plugin_dir=plugin_dir,
                        merged_cfg=merged_cfg,
                        is_custom=(bot_id in custom_bots),
                    )
                    if adapter_obj is not None:
                        self._bind_adapter_secret_persister(bot_id, adapter_obj)
                        await self.core.router.unload_adapter(bot_id)
                        self.core.router.register_adapter(
                            bot_id,
                            adapter_obj,
                            manifest=resolved_manifest,
                            overwrite=True,
                            make_default=False,
                        )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("冷重启恢复适配器 %s 失败（已隔离跳过）: %s", bot_id, exc)
            await self.core.router.subscribe_all_events(self.core._on_adapter_outbound_event)

        # 2.5 若控制台已完成初始化且至少有 1 个在控制台启用的智能体已成功加载，
        # 自动卸载未在控制台启用且未通过环境变量/配置显式声明的空壳内置旧适配器，
        # 避免旧插件抢占默认路由或被硬件旧 NVS 缓存错误命中。
        routing = state.get("routing") or {}
        has_active_console_bot = any(
            bid in self.core.router.loaded_plugins for bid in enabled_saved_ids
        )
        if bool(state.get("initialized")) and has_active_console_bot:
            keep_ids: set[str] = set(enabled_saved_ids)
            raw_aliases = routing.get("voice_aliases")
            if isinstance(raw_aliases, Mapping) and raw_aliases:
                alias_keys = {str(k).strip() for k in raw_aliases if str(k).strip()}
                default_alias_keys = set(_DEFAULT_VOICE_ALIASES.keys())
                # 仅当用户显式将语音别名表精简为特定 Bot 子集时保留这些显式引用目标；
                # 出厂默认全量别名表绝不保活未启用的空壳旧适配器。
                if alias_keys and not default_alias_keys.issubset(alias_keys):
                    keep_ids.update(alias_keys - disabled_saved_ids)

            saved_default_ref = routing.get("default_bot_id")
            if isinstance(saved_default_ref, str) and saved_default_ref.strip():
                clean_def = saved_default_ref.strip()
                if clean_def not in disabled_saved_ids:
                    keep_ids.add(clean_def)

            raw_bindings = routing.get("node_bot_bindings")
            if isinstance(raw_bindings, Mapping):
                for _nid, bound_bid in raw_bindings.items():
                    clean_b = str(bound_bid).strip()
                    if clean_b and clean_b not in disabled_saved_ids:
                        keep_ids.add(clean_b)

            for loaded_id in list(self.core.router.loaded_plugins.keys()):
                if loaded_id in keep_ids:
                    continue
                if self._is_builtin_bot_explicitly_configured(loaded_id):
                    continue
                await self.core.router.unload_adapter(loaded_id)

        # 3. 恢复默认主力 Bot、口语点名别名及设备权威 Bot 绑定
        saved_default = routing.get("default_bot_id")
        if (
            isinstance(saved_default, str)
            and saved_default.strip()
            and saved_default.strip() in self.core.router.loaded_plugins
        ):
            self.core.router.set_default_bot(saved_default.strip())
        if isinstance(routing.get("voice_aliases"), Mapping):
            self.core.router.set_voice_aliases(routing["voice_aliases"])
        node_bindings = routing.get("node_bot_bindings")
        if isinstance(node_bindings, Mapping):
            for nid, bid in node_bindings.items():
                clean_nid = str(nid).strip()
                clean_bid = str(bid).strip()
                if clean_nid and clean_bid in self.core.router.loaded_plugins:
                    self.core.router.set_authoritative_node_binding(clean_nid, clean_bid)

        # 4. 恢复公网隧道态：固定令牌隧道自动尝试拉起；遗留失效临时域名立即清理防误导在线
        saved_net = state.get("network") or {}
        if isinstance(saved_net, Mapping):
            net_mode = str(saved_net.get("mode") or "lan").strip().lower()
            saved_public = str(saved_net.get("public_base_url") or "").strip().rstrip("/")
            tunnel_running = bool(self._tunnel.get_status().get("running"))
            if net_mode == "named_tunnel" and self._store.has_tunnel_token() and not tunnel_running:
                try:
                    await self.start_public_tunnel(
                        mode="named_tunnel",
                        public_base_url=saved_public,
                        wait_timeout_s=3.0,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "冷启动自动拉起固定公网隧道失败（已隔离）: %s",
                        mask_secrets(str(exc)),
                    )
            elif not tunnel_running and _is_ephemeral_trycloudflare_url(saved_public):
                self._stale_ephemeral_tunnel_cleared = True
                self._store.update_network(mode=net_mode, public_base_url="")

    def provision_device(
        self,
        *,
        device_name: str,
        mode: str,
        board_id: str | None = None,
        device_id: str | None = None,
        default_bot_id: str | None = None,
    ) -> dict[str, Any]:
        """为新硬件铸造受中枢核验的配网凭据（bbsdk_ / bbdt_），支持绑定真实设备 ID 与默认 Bot。"""
        clean_name = device_name.strip() or "我的 BotBod 设备"
        if device_id and device_id.strip():
            resolved_device_id = device_id.strip()
        else:
            slug = (
                "".join(ch for ch in (board_id or "dev").lower() if ch.isalnum() or ch == "-")[:20]
                or "dev"
            )
            resolved_device_id = f"bb-{slug}-{secrets.token_hex(4)}"

        endpoints = self.build_network_endpoints()
        sdk_token = self._runtime.token_service.issue_sdk_token(resolved_device_id)
        token_pair = self._runtime.token_service.mint_tokens(
            resolved_device_id, sdk_token=sdk_token
        )

        if default_bot_id and default_bot_id.strip():
            clean_bot = default_bot_id.strip()
            if clean_bot in self.core.router.loaded_plugins:
                self.core.router.set_authoritative_node_binding(resolved_device_id, clean_bot)
            self._store.set_node_default_bot(resolved_device_id, clean_bot)

        result: dict[str, Any] = {
            "ok": True,
            "mode": mode,
            "device_id": resolved_device_id,
            "device_name": clean_name,
            "hub_url": endpoints["base_url"],
            "expires_in": int(token_pair.expires_in),
        }
        if mode == "ble_companion":
            pairing_code = f"{secrets.randbelow(1000000):06d}"
            qr_payload = json.dumps(
                {
                    "v": 1,
                    "hub_url": endpoints["base_url"],
                    "device_id": resolved_device_id,
                    "device_name": clean_name,
                    "pairing_code": pairing_code,
                    "pair_token": sdk_token,
                },
                ensure_ascii=False,
            )
            result["sdk_token"] = sdk_token
            result["pairing_code"] = pairing_code
            result["ble_pairing_qr_payload"] = qr_payload
        elif mode == "usb_serial":
            result["sdk_token"] = sdk_token
            result["access_token"] = token_pair.access_token
        elif mode == "bbp_lite":
            result["bbp_lite_ws_url"] = endpoints["bbp_lite_ws_url"]
            result["bbp_lite_token"] = token_pair.access_token
        elif mode == "wifi_softap":
            result["sdk_token"] = sdk_token
            result["portal_url"] = "http://192.168.4.1"
            result["ap_ssid_prefix"] = "BotBod-Setup-"
            result["mdns_url"] = endpoints["mdns_url"]
            result["lan_url"] = endpoints["lan_url"]
            result["recommended_hub_url"] = "auto"
        else:
            raise ValueError(f"不支持的硬件配网模式：{mode}")

        self._store.record_pending_device(
            device_id=resolved_device_id,
            display_name=clean_name,
            mode=mode,
            default_bot_id=default_bot_id,
        )
        return result

    def list_devices_view(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        registered_ids: set[str] = set()
        for summary in self.core.registry.list_devices(include_offline=True):
            full_dev = self.core.registry.get_device(summary.node_id)
            if full_dev is None or getattr(full_dev, "unregistered", False):
                continue
            dumped = full_dev.model_dump(mode="json")
            nid = str(dumped.get("node_id") or "")
            registered_ids.add(nid)
            out.append(
                {
                    "node_id": nid,
                    "display_name": dumped.get("display_name") or nid,
                    "transport": dumped.get("protocol") or "bbp_lite",
                    "online": bool(dumped.get("online", False)),
                    "pending_activation": False,
                    "active_bot_id": dumped.get("active_bot_id")
                    or self.core.router.get_active_bot(nid),
                    "firmware_version": dumped.get("firmware_version") or "",
                    "dnd_enabled": bool(dumped.get("dnd_active", False)),
                    "camera_authorized": bool(dumped.get("camera_authorized", False)),
                    "battery_pct": dumped.get("battery_pct"),
                    "last_seen_ms": dumped.get("last_seen_at_ms"),
                    "capabilities": dumped.get("capabilities") or {},
                }
            )
        for pending in self._store.list_pending_devices():
            nid = str(pending.get("node_id") or "")
            if not nid or nid in registered_ids:
                continue
            out.append(
                {
                    "node_id": nid,
                    "display_name": pending.get("display_name") or nid,
                    "transport": pending.get("transport") or "usb_serial",
                    "online": False,
                    "pending_activation": True,
                    "active_bot_id": pending.get("active_bot_id")
                    or self.core.router.default_bot_id,
                    "firmware_version": "",
                    "dnd_enabled": False,
                    "camera_authorized": False,
                    "battery_pct": None,
                    "last_seen_ms": pending.get("created_at_ms"),
                    "capabilities": {},
                }
            )
        return out

    async def run_diagnostics(self) -> dict[str, Any]:
        """执行 6 项一键全链路健康体检并返回面向普通用户的中文修复指引。"""
        checks: list[dict[str, Any]] = []
        state = self._store.get_state_copy()
        endpoints = self.build_network_endpoints()

        # 1. 安全密钥基线检查
        keys_ready = bool(
            self.config.provisioning_hmac_secret
            and (self.config.oauth_public_key or self.config.oauth_shared_secret)
        )
        checks.append(
            {
                "id": "secrets",
                "title": "安全密钥与加密底座",
                "status": "pass" if keys_ready else "fail",
                "summary": "自主配网签名与物理服务鉴权密钥已就绪"
                if keys_ready
                else "缺少核心安全密钥，请启用自动自举或补充运行密钥",
                "action_tab": "wizard",
            }
        )

        # 2. 网络与公网回调隧道检查
        tunnel_view = self.get_tunnel_status()
        net_mode = str(tunnel_view.get("mode") or state["network"].get("mode", "lan"))
        pub_url = str(tunnel_view.get("public_base_url") or "").strip()
        if net_mode == "lan":
            checks.append(
                {
                    "id": "network",
                    "title": "网络与公网回调通道",
                    "status": "warn",
                    "summary": (
                        f"当前为仅局域网模式（{endpoints['local_base_url']}），"
                        "需要回调的云端 Bot 需开启公网隧道"
                    ),
                    "action_tab": "wizard",
                }
            )
        elif net_mode == "quick_tunnel" and not tunnel_view.get("running"):
            checks.append(
                {
                    "id": "network",
                    "title": "网络与公网回调通道",
                    "status": "fail",
                    "summary": (
                        tunnel_view.get("last_error")
                        or "临时公网隧道当前未运行，请重新开启或切换为固定域名隧道"
                    ),
                    "action_tab": "wizard",
                }
            )
        elif pub_url.startswith("https://"):
            checks.append(
                {
                    "id": "network",
                    "title": "网络与公网回调通道",
                    "status": "pass",
                    "summary": f"已配置 HTTPS 公网入口：{pub_url}",
                    "action_tab": "wizard",
                }
            )
        else:
            checks.append(
                {
                    "id": "network",
                    "title": "网络与公网回调通道",
                    "status": "fail",
                    "summary": "已选择公网隧道模式，但尚未填写有效的 https:// 公网域名",
                    "action_tab": "wizard",
                }
            )

        # 3. 语音能力状态（按实际开源/本地/兼容引擎就绪度精准判定，不对免密钥开源引擎误报）
        media_view = self.get_media_config_view()
        caps = media_view.get("capabilities") or {}
        stt_eng = str(media_view.get("stt_engine") or "").strip().lower()
        tts_eng = str(media_view.get("tts_engine") or "").strip().lower()
        if stt_eng == "deterministic-local" and tts_eng == "deterministic-local":
            checks.append(
                {
                    "id": "media",
                    "title": "语音识别与合成能力",
                    "status": "pass",
                    "summary": "内置离线演示语音模式运行正常，可在「语音引擎」随时切换开源语音引擎",
                    "action_tab": "voice",
                }
            )
        else:
            media_warns: list[str] = []
            cloud_direct = {
                "gemini",
                "aliyun-bailian",
                "dashscope",
                "qwen",
                "openai",
                "xai",
                "grok-voice",
            }
            if stt_eng == "faster-whisper" and not caps.get("faster_whisper_installed"):
                media_warns.append("未安装 faster-whisper")
            elif stt_eng in cloud_direct and not media_view.get("stt_api_key_configured"):
                media_warns.append(f"云端 STT（{stt_eng}）尚未填写 API 密钥")
            elif stt_eng in {"openai-compatible", "openai-stt"} and not media_view.get(
                "stt_api_base"
            ):
                media_warns.append("STT 兼容接口地址未填写")
            elif stt_eng == "http-legacy" and not media_view.get("stt_url"):
                media_warns.append("自定义 STT 地址（stt_url）未填写")

            if tts_eng == "edge-tts":
                if not caps.get("edge_tts_installed"):
                    media_warns.append("未安装 edge-tts")
                if not caps.get("ffmpeg_available"):
                    media_warns.append("未检测到 ffmpeg 转码工具")
            elif tts_eng in {"system-local", "local-tts", "macos-say"} and not caps.get(
                "system_tts_available"
            ):
                media_warns.append("未检测到本机离线 TTS（piper / say / espeak-ng）")
            elif tts_eng == "piper" and not media_view.get("piper_model_path"):
                media_warns.append("未填写 Piper 本地 ONNX 模型路径")
            elif tts_eng in cloud_direct and not media_view.get("tts_api_key_configured"):
                media_warns.append(f"云端 TTS（{tts_eng}）尚未填写 API 密钥")
            elif tts_eng in {"openai-compatible", "openai-tts"} and not media_view.get(
                "tts_api_base"
            ):
                media_warns.append("TTS 兼容接口地址未填写")
            elif tts_eng == "http-legacy" and not media_view.get("tts_url"):
                media_warns.append("自定义 TTS 地址（tts_url）未填写")

            checks.append(
                {
                    "id": "media",
                    "title": "语音识别与合成能力",
                    "status": "pass" if not media_warns else "warn",
                    "summary": (
                        f"语音引擎就绪（STT: {stt_eng} · TTS: {tts_eng}）"
                        if not media_warns
                        else f"语音引擎需完善：{'；'.join(media_warns)}"
                    ),
                    "action_tab": "voice",
                }
            )

        # 4. 智能体适配器加载态
        loaded_count = len(self.core.router.loaded_plugins)
        checks.append(
            {
                "id": "bots",
                "title": "已连接云端智能体",
                "status": "pass" if loaded_count > 0 else "warn",
                "summary": (
                    f"当前已就绪 {loaded_count} 个智能体，"
                    f"默认主力：{self.core.router.default_bot_id or '未指定'}"
                )
                if loaded_count > 0
                else "尚未启用任何智能体，请前往“我的 Bot”卡片页完成至少一项绑定",
                "action_tab": "bots",
            }
        )

        # 5. 在线硬件终端状态
        devices = self.list_devices_view()
        online_cnt = sum(1 for d in devices if d["online"])
        checks.append(
            {
                "id": "devices",
                "title": "物理硬件终端在线态",
                "status": "pass" if online_cnt > 0 else "warn",
                "summary": f"共登记 {len(devices)} 台设备，当前 {online_cnt} 台在线"
                if devices
                else "尚未绑定任何硬件设备，可在“我的硬件”一键刷机或通过 BBP-Lite 直连轻量终端",
                "action_tab": "devices",
            }
        )

        # 6. 防篡改审计哈希链完整性
        try:
            verify_res = self.core.ledger.verify()
            ledger_ok = bool(verify_res.ok)
            ledger_summary = (
                f"防篡改审计哈希链校验通过（共核验 {verify_res.row_count} 条记录）"
                if ledger_ok
                else f"审计账本校验发现异常：{verify_res.reason}"
            )
        except Exception as exc:  # noqa: BLE001
            ledger_ok = False
            ledger_summary = f"审计账本校验失败：{mask_secrets(str(exc))}"
        checks.append(
            {
                "id": "audit",
                "title": "防篡改审计账本完整性",
                "status": "pass" if ledger_ok else "fail",
                "summary": ledger_summary,
                "action_tab": "security",
            }
        )

        overall_ok = all(item["status"] != "fail" for item in checks)
        return {
            "ok": overall_ok,
            "checked_at_ms": int(time.time() * 1000),
            "checks": checks,
        }
