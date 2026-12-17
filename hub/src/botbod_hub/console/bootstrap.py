"""BotBod 控制面密钥自举、受控持久化存储与 MCP 短期令牌签发模块。"""

from __future__ import annotations

import copy
import json
import os
import secrets
import tempfile
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from botbod_hub.config import HubConfig
from botbod_hub.media.config import MediaConfig
from botbod_hub.security.redaction import redact_value

_DEFAULT_VOICE_ALIASES: dict[str, list[str]] = {
    "grok-bot": ["grok", "ask grok", "hey grok", "格罗克", "问grok"],
    "bytedance-xiaodou": ["xiaodou", "ask xiaodou", "小豆", "豆豆", "找小豆"],
    "openai-dots": ["dots", "ask dots", "hey dots", "点点", "问dots"],
    "openai-dots-mcp": ["dots", "ask dots", "hey dots", "点点", "问dots"],
    "coze": ["coze", "ask coze", "扣子", "问扣子"],
    "local-companion": ["companion", "local companion", "伴侣", "本地伴侣"],
    "muse-gadget": ["muse", "ask muse", "muse gadget", "缪斯", "问muse", "找缪斯"],
    "skydive-mac": ["skydive", "ask skydive", "sky dive", "跳伞", "看屏幕", "电脑助手"],
}


def _chmod_secure(path: Path, mode: int) -> None:
    """尽最大努力将敏感文件或目录权限收紧为仅属主访问。"""
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _atomic_write_json(path: Path, payload: Mapping[str, Any], *, mode: int = 0o600) -> None:
    """使用同目录临时文件与原子替换落盘 JSON，避免中断产生半成品。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    _chmod_secure(path.parent, 0o700)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        _chmod_secure(tmp_path, mode)
        os.replace(tmp_path, path)
        _chmod_secure(path, mode)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_text(path: Path, text: str, *, mode: int = 0o600) -> None:
    """使用同目录临时文件与原子替换落盘密钥文本。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    _chmod_secure(path.parent, 0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        _chmod_secure(tmp_path, mode)
        os.replace(tmp_path, path)
        _chmod_secure(path, mode)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def resolve_data_root(config: HubConfig) -> Path:
    """根据数据库文件路径推导中枢持久化根目录。"""
    db_path = config.db_path
    if str(db_path) == ":memory:":
        fallback = Path(tempfile.gettempdir()) / f"botbod-console-{os.getpid()}"
        fallback.mkdir(parents=True, exist_ok=True)
        _chmod_secure(fallback, 0o700)
        return fallback
    parent = db_path.expanduser().resolve().parent
    if parent.name == "db":
        return parent.parent
    return parent


def ensure_bootstrapped_secrets(
    data_root: Path,
) -> dict[str, str]:
    """在数据目录下幂等生成高熵运行密钥与 Ed25519 OAuth 密钥对（权限 0600）。"""
    secrets_dir = data_root / "secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    _chmod_secure(secrets_dir, 0o700)

    bundle_path = secrets_dir / "bootstrap_keys.json"
    priv_pem_path = secrets_dir / "oauth_private.pem"
    pub_pem_path = secrets_dir / "oauth_public.pem"

    existing: dict[str, Any] = {}
    if bundle_path.is_file():
        try:
            loaded = json.loads(bundle_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, json.JSONDecodeError):
            existing = {}

    changed = False
    hmac_secret = str(existing.get("provisioning_hmac_secret") or "").strip()
    if len(hmac_secret) < 32:
        hmac_secret = secrets.token_hex(32)
        existing["provisioning_hmac_secret"] = hmac_secret
        changed = True

    if not priv_pem_path.is_file() or not pub_pem_path.is_file():
        private_key = Ed25519PrivateKey.generate()
        priv_pem = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("utf-8")
        pub_pem = (
            private_key.public_key()
            .public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            .decode("utf-8")
        )
        _atomic_write_text(priv_pem_path, priv_pem, mode=0o600)
        _atomic_write_text(pub_pem_path, pub_pem, mode=0o600)
        changed = True

    pub_pem_text = pub_pem_path.read_text(encoding="utf-8").strip()
    if existing.get("oauth_public_key_path") != str(pub_pem_path):
        existing["oauth_public_key_path"] = str(pub_pem_path)
        existing["oauth_private_key_path"] = str(priv_pem_path)
        changed = True

    if changed:
        existing["updated_at_ms"] = int(time.time() * 1000)
        _atomic_write_json(bundle_path, existing, mode=0o600)

    return {
        "provisioning_hmac_secret": hmac_secret,
        "oauth_public_key": pub_pem_text,
        "oauth_public_key_path": str(pub_pem_path),
        "oauth_private_key_path": str(priv_pem_path),
    }


def apply_auto_bootstrap(
    config: HubConfig,
    *,
    auto_bootstrap: bool = False,
) -> tuple[HubConfig, bool]:
    """当显式开启自动自举时补齐缺失的核心密钥并返回 (新配置, 是否触发自举)。"""
    if not auto_bootstrap:
        return config, False

    missing_any = not (
        config.provisioning_hmac_secret
        and (config.oauth_public_key or config.oauth_shared_secret)
    )
    if not missing_any:
        return config, False

    data_root = resolve_data_root(config)
    material = ensure_bootstrapped_secrets(data_root)
    updates: dict[str, Any] = {}
    if not config.provisioning_hmac_secret:
        updates["provisioning_hmac_secret"] = material["provisioning_hmac_secret"]
    if not config.oauth_public_key and not config.oauth_shared_secret:
        updates["oauth_public_key"] = material["oauth_public_key"]

    if not updates:
        return config, False
    return config.model_copy(update=updates), True


def default_console_state(config: HubConfig) -> dict[str, Any]:
    """构建控制面初始默认状态字典。"""
    extra = config.extra_sections if isinstance(config.extra_sections, Mapping) else {}
    bots_sec = extra.get("bots") if isinstance(extra.get("bots"), Mapping) else {}
    default_bot = (
        str(bots_sec.get("default_bot_id")).strip()
        if isinstance(bots_sec.get("default_bot_id"), str)
        and bots_sec.get("default_bot_id", "").strip()
        else None
    )
    public_url = os.environ.get("BOTBOD_PUBLIC_BASE_URL", "").strip().rstrip("/")
    allow_remote = os.environ.get("BOTBOD_CONSOLE_ALLOW_REMOTE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    media_cfg = MediaConfig.from_hub_config(config)
    media_mode = (
        "stub"
        if config.media_stub_enabled
        else (
            "local"
            if media_cfg.stt_engine.lower() == "faster-whisper"
            and media_cfg.tts_engine.lower() in {"system-local", "local-tts", "piper", "macos-say"}
            else "cloud"
        )
    )
    return {
        "schema_version": 1,
        "initialized": False,
        "hub_name": "我的 BotBod 中枢",
        "admin_password_hash": "",
        "network": {
            "mode": "named_tunnel" if public_url else "lan",
            "public_base_url": public_url,
            "tunnel_status": "configured" if public_url else "lan_only",
            "remote_console_enabled": allow_remote,
        },
        "media": {
            "mode": media_mode,
            "stt_engine": media_cfg.stt_engine,
            "tts_engine": media_cfg.tts_engine,
            "whisper_model": media_cfg.whisper_model,
            "whisper_device": media_cfg.whisper_device,
            "whisper_compute_type": media_cfg.whisper_compute_type,
            "stt_language": media_cfg.stt_language or "zh",
            "stt_api_base": media_cfg.stt_api_base or "",
            "stt_model": media_cfg.stt_model,
            "tts_voice": media_cfg.tts_voice or "zh-CN-XiaoxiaoNeural",
            "tts_api_base": media_cfg.tts_api_base or "",
            "tts_model": media_cfg.tts_model,
            "piper_model_path": media_cfg.piper_model_path or "",
            "auto_tts_on_bot_reply": bool(media_cfg.auto_tts_on_bot_reply),
            "stt_url": media_cfg.stt_url or "",
            "tts_url": media_cfg.tts_url or "",
            "voice": media_cfg.tts_voice or "zh-CN-XiaoxiaoNeural",
        },
        "routing": {
            "default_bot_id": default_bot,
            "voice_aliases": copy.deepcopy(_DEFAULT_VOICE_ALIASES),
        },
        "security": {
            "dnd_enabled": bool(config.dnd_enabled),
            "quiet_hours": {
                "enabled": False,
                "start": "23:00",
                "end": "07:30",
            },
            "approval_timeout_s": float(config.approval_timeout_s),
            "camera_authorized_nodes": sorted(config.camera_authorized_nodes),
            "require_physical_for_high_risk": True,
        },
        "bots": {},
        "custom_bots": {},
        "updated_at_ms": int(time.time() * 1000),
    }


class ConsoleStateStore:
    """控制台持久化状态与隔离秘密存储（普通状态与密钥分文件 0600 落盘）。"""

    def __init__(self, config: HubConfig, *, auto_bootstrapped: bool = False) -> None:
        self._config = config
        self._auto_bootstrapped = auto_bootstrapped
        self._data_root = resolve_data_root(config)
        self._console_dir = self._data_root / "console"
        self._state_path = self._console_dir / "state.json"
        self._secrets_path = self._data_root / "secrets" / "console_secrets.json"
        self._lock = threading.RLock()
        self._state: dict[str, Any] = self._load_state()
        self._secrets: dict[str, Any] = self._load_secrets()

    @property
    def data_root(self) -> Path:
        return self._data_root

    @property
    def auto_bootstrapped(self) -> bool:
        return self._auto_bootstrapped

    def _load_state(self) -> dict[str, Any]:
        base = default_console_state(self._config)
        if not self._state_path.is_file():
            return base
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return base
        if not isinstance(raw, dict):
            return base
        merged = copy.deepcopy(base)
        for key, value in raw.items():
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key].update(value)
            else:
                merged[key] = value
        return merged

    def _load_secrets(self) -> dict[str, Any]:
        base: dict[str, Any] = {
            "tunnel_token": "",
            "media_api_key": "",
            "media_stt_api_key": "",
            "media_tts_api_key": "",
            "mcp_static_token": "",
            "mcp_static_bot_id": "grok-bot",
            "mcp_static_tokens_by_bot": {},
            "bots": {},
            "device_provisions": {},
        }
        if not self._secrets_path.is_file():
            return base
        try:
            raw = json.loads(self._secrets_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return base
        if not isinstance(raw, dict):
            return base
        for key in (
            "tunnel_token",
            "media_api_key",
            "media_stt_api_key",
            "media_tts_api_key",
            "mcp_static_token",
            "mcp_static_bot_id",
            "mcp_static_tokens_by_bot",
            "bots",
            "device_provisions",
        ):
            if key in raw:
                base[key] = raw[key]
        if not isinstance(base.get("mcp_static_tokens_by_bot"), dict):
            base["mcp_static_tokens_by_bot"] = {}
        return base

    def _save_state_locked(self) -> None:
        self._state["updated_at_ms"] = int(time.time() * 1000)
        _atomic_write_json(self._state_path, self._state, mode=0o600)

    def _save_secrets_locked(self) -> None:
        _atomic_write_json(self._secrets_path, self._secrets, mode=0o600)

    @property
    def has_persisted_state(self) -> bool:
        """判断磁盘上是否已有用户保存过的控制台状态文件（区分冷启动全新实例）。"""
        return self._state_path.is_file()

    def set_node_default_bot(self, node_id: str, bot_id: str | None) -> None:
        """持久化单个设备的预设默认智能体绑定。"""
        clean_node = node_id.strip()
        if not clean_node:
            return
        with self._lock:
            routing = self._state.setdefault("routing", {})
            bindings = dict(routing.get("node_bot_bindings") or {})
            if bot_id and bot_id.strip():
                bindings[clean_node] = bot_id.strip()
            else:
                bindings.pop(clean_node, None)
            routing["node_bot_bindings"] = bindings
            self._save_state_locked()

    def record_pending_device(
        self,
        *,
        device_id: str,
        display_name: str,
        mode: str,
        default_bot_id: str | None = None,
    ) -> None:
        """登记已下发配网凭据但尚未首次上线握手的待激活硬件，避免硬件页显示空白。"""
        clean_id = device_id.strip()
        if not clean_id:
            return
        with self._lock:
            pending = dict(self._state.get("pending_devices") or {})
            pending[clean_id] = {
                "node_id": clean_id,
                "display_name": display_name.strip() or clean_id,
                "transport": mode,
                "active_bot_id": (default_bot_id or "").strip() or None,
                "created_at_ms": int(time.time() * 1000),
            }
            self._state["pending_devices"] = pending
            self._save_state_locked()

    def remove_pending_device(self, device_id: str) -> bool:
        """移除指定待激活硬件登记项。"""
        clean_id = device_id.strip()
        if not clean_id:
            return False
        with self._lock:
            pending = dict(self._state.get("pending_devices") or {})
            existed = clean_id in pending
            if existed:
                pending.pop(clean_id, None)
                self._state["pending_devices"] = pending
                self._save_state_locked()
            return existed

    def list_pending_devices(self) -> list[dict[str, Any]]:
        """返回全部待激活硬件列表副本。"""
        with self._lock:
            pending = self._state.get("pending_devices") or {}
            return [copy.deepcopy(v) for v in pending.values() if isinstance(v, Mapping)]

    def get_state_copy(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._state)

    def is_initialized(self) -> bool:
        with self._lock:
            return bool(self._state.get("initialized")) and bool(
                self._state.get("admin_password_hash")
            )

    def get_admin_password_hash(self) -> str:
        with self._lock:
            return str(self._state.get("admin_password_hash") or "")

    def mark_initialized(
        self,
        *,
        hub_name: str,
        admin_password_hash: str,
        network_mode: str | None = None,
        public_base_url: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._state["initialized"] = True
            self._state["hub_name"] = hub_name.strip() or "我的 BotBod 中枢"
            self._state["admin_password_hash"] = admin_password_hash
            if network_mode:
                self._state["network"]["mode"] = network_mode
            if public_base_url is not None:
                cleaned = public_base_url.strip().rstrip("/")
                self._state["network"]["public_base_url"] = cleaned
                self._state["network"]["tunnel_status"] = "configured" if cleaned else "lan_only"
            self._save_state_locked()
            return copy.deepcopy(self._state)

    def update_network(
        self,
        *,
        mode: str,
        public_base_url: str | None = None,
        tunnel_token: str | None = None,
        remote_console_enabled: bool | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            net = self._state["network"]
            net["mode"] = mode
            if public_base_url is not None:
                net["public_base_url"] = public_base_url.strip().rstrip("/")
            if mode == "lan":
                net["tunnel_status"] = "lan_only"
            elif net.get("public_base_url"):
                net["tunnel_status"] = "configured"
            else:
                net["tunnel_status"] = "pending"
            if remote_console_enabled is not None:
                net["remote_console_enabled"] = bool(remote_console_enabled)
            if tunnel_token is not None and tunnel_token.strip():
                self._secrets["tunnel_token"] = tunnel_token.strip()
                self._save_secrets_locked()
            self._save_state_locked()
            result = copy.deepcopy(net)
            result["tunnel_token_configured"] = bool(self._secrets.get("tunnel_token"))
            return result

    def has_tunnel_token(self) -> bool:
        with self._lock:
            return bool(self._secrets.get("tunnel_token"))

    def get_tunnel_token(self) -> str:
        """仅在服务端内部返回已保存的隧道令牌供受控子进程使用。"""
        with self._lock:
            return str(self._secrets.get("tunnel_token") or "").strip()

    def get_mcp_static_token(self) -> tuple[str, str]:
        """返回 (静态 MCP 令牌, 归属 bot_id)，优先读取控制台持久化项再回退环境变量。"""
        with self._lock:
            saved = str(self._secrets.get("mcp_static_token") or "").strip()
            saved_bot = str(self._secrets.get("mcp_static_bot_id") or "grok-bot").strip()
            if saved:
                return saved, saved_bot or "grok-bot"
        env_tok = os.environ.get("BOTBOD_MCP_BEARER_TOKEN", "").strip()
        env_bot = os.environ.get("BOTBOD_MCP_BEARER_BOT_ID", "").strip() or "grok-bot"
        return env_tok, env_bot

    def has_mcp_static_token(self) -> bool:
        tok, _ = self.get_mcp_static_token()
        return bool(tok)

    def list_mcp_static_tokens(self) -> list[tuple[str, str]]:
        """返回全部已持久化的 (静态 MCP 令牌, 归属 bot_id) 列表（含全局及按 Bot 隔离令牌）。"""
        pairs: list[tuple[str, str]] = []
        seen: set[str] = set()
        primary_tok, primary_bot = self.get_mcp_static_token()
        if primary_tok:
            seen.add(primary_tok)
            pairs.append((primary_tok, primary_bot))
        with self._lock:
            by_bot = self._secrets.get("mcp_static_tokens_by_bot")
            if isinstance(by_bot, Mapping):
                for bid, tok in by_bot.items():
                    clean_tok = str(tok or "").strip()
                    clean_bid = str(bid or "").strip()
                    if clean_tok and clean_bid and clean_tok not in seen:
                        seen.add(clean_tok)
                        pairs.append((clean_tok, clean_bid))
        return pairs

    def get_or_create_bot_mcp_static_token(
        self,
        *,
        bot_id: str,
        rotate: bool = False,
    ) -> tuple[str, str, str | None]:
        """为双向 MCP 信道 Bot 签发并持久化与 bot_id 严格绑定的专属静态令牌，防止跨 Bot 串权。"""
        clean_bot = str(bot_id or "").strip() or "claude-channel"
        with self._lock:
            by_bot = dict(self._secrets.get("mcp_static_tokens_by_bot") or {})
            prev_tok = str(by_bot.get(clean_bot) or "").strip()
            if prev_tok and not rotate:
                return prev_tok, clean_bot, None
            # 若全局静态令牌已归属同一 bot_id 且未请求轮转，优先复用避免重复签发
            if not rotate:
                global_tok = str(self._secrets.get("mcp_static_token") or "").strip()
                global_bot = str(self._secrets.get("mcp_static_bot_id") or "").strip()
                if global_tok and global_bot == clean_bot:
                    by_bot[clean_bot] = global_tok
                    self._secrets["mcp_static_tokens_by_bot"] = by_bot
                    self._save_secrets_locked()
                    return global_tok, clean_bot, None
            new_tok = f"bbmcp_{secrets.token_hex(32)}"
            by_bot[clean_bot] = new_tok
            self._secrets["mcp_static_tokens_by_bot"] = by_bot
            self._save_secrets_locked()
            return new_tok, clean_bot, (prev_tok or None)

    def get_or_create_mcp_static_token(
        self,
        *,
        bot_id: str = "grok-bot",
        rotate: bool = False,
    ) -> tuple[str, str, str | None]:
        """获取或轮转静态远端 MCP Bearer 令牌，返回 (新令牌, bot_id, 旧令牌或 None)。"""
        clean_bot = str(bot_id or "grok-bot").strip() or "grok-bot"
        with self._lock:
            prev_saved = str(self._secrets.get("mcp_static_token") or "").strip()
            if not rotate:
                if prev_saved:
                    eff_bot = str(self._secrets.get("mcp_static_bot_id") or clean_bot).strip()
                    return prev_saved, eff_bot or clean_bot, None
                env_tok = os.environ.get("BOTBOD_MCP_BEARER_TOKEN", "").strip()
                if env_tok:
                    env_bot = os.environ.get("BOTBOD_MCP_BEARER_BOT_ID", "").strip() or clean_bot
                    return env_tok, env_bot, None
            new_tok = f"bbmcp_{secrets.token_hex(32)}"
            self._secrets["mcp_static_token"] = new_tok
            self._secrets["mcp_static_bot_id"] = clean_bot
            self._save_secrets_locked()
            return new_tok, clean_bot, (prev_saved or None)

    def update_media(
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
        with self._lock:
            media = self._state["media"]
            if mode is not None and mode.strip():
                media["mode"] = mode.strip()
            if stt_engine is not None and stt_engine.strip():
                media["stt_engine"] = stt_engine.strip()
            if tts_engine is not None and tts_engine.strip():
                media["tts_engine"] = tts_engine.strip()
            if whisper_model is not None and whisper_model.strip():
                media["whisper_model"] = whisper_model.strip()
            if whisper_device is not None and whisper_device.strip():
                media["whisper_device"] = whisper_device.strip()
            if whisper_compute_type is not None and whisper_compute_type.strip():
                media["whisper_compute_type"] = whisper_compute_type.strip()
            if stt_language is not None:
                media["stt_language"] = stt_language.strip()
            if stt_api_base is not None:
                media["stt_api_base"] = stt_api_base.strip().rstrip("/")
            if stt_model is not None and stt_model.strip():
                media["stt_model"] = stt_model.strip()
            if tts_api_base is not None:
                media["tts_api_base"] = tts_api_base.strip().rstrip("/")
            if tts_model is not None and tts_model.strip():
                media["tts_model"] = tts_model.strip()
            if piper_model_path is not None:
                media["piper_model_path"] = piper_model_path.strip()
            if auto_tts_on_bot_reply is not None:
                media["auto_tts_on_bot_reply"] = bool(auto_tts_on_bot_reply)
            if stt_url is not None:
                media["stt_url"] = stt_url.strip()
            if tts_url is not None:
                media["tts_url"] = tts_url.strip()

            chosen_voice = (
                tts_voice.strip()
                if isinstance(tts_voice, str) and tts_voice.strip()
                else (voice.strip() if isinstance(voice, str) and voice.strip() else "")
            )
            if chosen_voice:
                media["voice"] = chosen_voice
                media["tts_voice"] = chosen_voice

            secrets_dirty = False
            for key_name in clear_secrets or []:
                if key_name in {"api_key", "media_api_key"}:
                    self._secrets["media_api_key"] = ""
                    secrets_dirty = True
                elif key_name in {"stt_api_key", "media_stt_api_key"}:
                    self._secrets["media_stt_api_key"] = ""
                    secrets_dirty = True
                elif key_name in {"tts_api_key", "media_tts_api_key"}:
                    self._secrets["media_tts_api_key"] = ""
                    secrets_dirty = True

            if api_key is not None and api_key.strip():
                self._secrets["media_api_key"] = api_key.strip()
                secrets_dirty = True
            if stt_api_key is not None and stt_api_key.strip():
                self._secrets["media_stt_api_key"] = stt_api_key.strip()
                secrets_dirty = True
            if tts_api_key is not None and tts_api_key.strip():
                self._secrets["media_tts_api_key"] = tts_api_key.strip()
                secrets_dirty = True

            if secrets_dirty:
                self._save_secrets_locked()
            self._save_state_locked()
            out = copy.deepcopy(media)
            out["api_key_configured"] = bool(self._secrets.get("media_api_key"))
            out["stt_api_key_configured"] = bool(
                self._secrets.get("media_stt_api_key") or self._secrets.get("media_api_key")
            )
            out["tts_api_key_configured"] = bool(
                self._secrets.get("media_tts_api_key") or self._secrets.get("media_api_key")
            )
            return out

    def get_media_secrets(self) -> dict[str, str]:
        """仅在服务端内部返回媒体 API 密钥供热重建语音引擎使用。"""
        with self._lock:
            shared = str(self._secrets.get("media_api_key") or "").strip()
            stt_k = str(self._secrets.get("media_stt_api_key") or "").strip() or shared
            tts_k = str(self._secrets.get("media_tts_api_key") or "").strip() or shared
            return {"api_key": shared, "stt_api_key": stt_k, "tts_api_key": tts_k}

    def has_media_api_key(self) -> bool:
        with self._lock:
            return bool(
                self._secrets.get("media_api_key")
                or self._secrets.get("media_stt_api_key")
                or self._secrets.get("media_tts_api_key")
            )

    def list_custom_bots(self) -> dict[str, dict[str, Any]]:
        """返回用户在控制台图形化新增的自定义 Bot 元数据映射副本。"""
        with self._lock:
            raw = self._state.get("custom_bots") or {}
            if not isinstance(raw, Mapping):
                return {}
            return {
                str(k): copy.deepcopy(dict(v))
                for k, v in raw.items()
                if isinstance(v, Mapping) and str(k).strip()
            }

    def register_custom_bot(
        self,
        bot_id: str,
        *,
        template_id: str,
        display_name: str,
        description: str = "",
        recipe_id: str | None = None,
        driver: str | None = None,
    ) -> dict[str, Any]:
        """持久化登记一个基于传统模板或下一代北桥配方的自定义 Bot 实例。"""
        with self._lock:
            custom_map = dict(self._state.get("custom_bots") or {})
            record: dict[str, Any] = {
                "bot_id": bot_id,
                "template_id": template_id,
                "display_name": display_name.strip() or bot_id,
                "description": description.strip(),
                "created_at_ms": int(time.time() * 1000),
            }
            if recipe_id and recipe_id.strip():
                record["recipe_id"] = recipe_id.strip().lower()
            if driver and driver.strip():
                record["driver"] = driver.strip().lower()
            custom_map[bot_id] = record
            self._state["custom_bots"] = custom_map
            self._save_state_locked()
            return copy.deepcopy(record)

    def delete_custom_bot(self, bot_id: str) -> bool:
        """移除自定义 Bot 元数据、配置、隔离密钥及关联语音路由项。"""
        with self._lock:
            custom_map = dict(self._state.get("custom_bots") or {})
            if bot_id not in custom_map:
                return False
            custom_map.pop(bot_id, None)
            self._state["custom_bots"] = custom_map
            if isinstance(self._state.get("bots"), dict):
                self._state["bots"].pop(bot_id, None)
            if isinstance(self._secrets.get("bots"), dict):
                self._secrets["bots"].pop(bot_id, None)
            routing = self._state.get("routing")
            if isinstance(routing, dict):
                if routing.get("default_bot_id") == bot_id:
                    routing["default_bot_id"] = None
                if isinstance(routing.get("voice_aliases"), dict):
                    routing["voice_aliases"].pop(bot_id, None)
            self._save_state_locked()
            self._save_secrets_locked()
            return True

    def update_routing(
        self,
        *,
        default_bot_id: str | None = None,
        voice_aliases: Mapping[str, list[str]] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            routing = self._state["routing"]
            if default_bot_id is not None:
                routing["default_bot_id"] = default_bot_id.strip() or None
            if voice_aliases is not None:
                normalized: dict[str, list[str]] = {}
                for bot_id, raw_list in voice_aliases.items():
                    bid = str(bot_id).strip()
                    if not bid:
                        continue
                    cleaned = []
                    for alias in raw_list:
                        text = str(alias).strip()
                        if text and text not in cleaned:
                            cleaned.append(text)
                    normalized[bid] = cleaned
                routing["voice_aliases"] = normalized
            self._save_state_locked()
            return copy.deepcopy(routing)

    def update_security(
        self,
        *,
        dnd_enabled: bool | None = None,
        quiet_hours: Mapping[str, Any] | None = None,
        approval_timeout_s: float | None = None,
        camera_authorized_nodes: list[str] | None = None,
        require_physical_for_high_risk: bool | None = None,
        require_approval_for_camera: bool | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            sec = self._state["security"]
            if dnd_enabled is not None:
                sec["dnd_enabled"] = bool(dnd_enabled)
            if quiet_hours is not None:
                qh = dict(sec.get("quiet_hours") or {})
                if "enabled" in quiet_hours:
                    qh["enabled"] = bool(quiet_hours["enabled"])
                if "start" in quiet_hours and isinstance(quiet_hours["start"], str):
                    qh["start"] = quiet_hours["start"].strip()
                if "end" in quiet_hours and isinstance(quiet_hours["end"], str):
                    qh["end"] = quiet_hours["end"].strip()
                sec["quiet_hours"] = qh
            if approval_timeout_s is not None:
                sec["approval_timeout_s"] = float(approval_timeout_s)
            if camera_authorized_nodes is not None:
                sec["camera_authorized_nodes"] = sorted(
                    {str(item).strip() for item in camera_authorized_nodes if str(item).strip()}
                )
            if require_physical_for_high_risk is not None:
                sec["require_physical_for_high_risk"] = bool(require_physical_for_high_risk)
            if require_approval_for_camera is not None:
                sec["require_approval_for_camera"] = bool(require_approval_for_camera)
            self._save_state_locked()
            return copy.deepcopy(sec)

    def get_bot_entry(self, bot_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """返回指定 Bot 的 (公开配置副本, 秘密字段副本)。"""
        with self._lock:
            public_entry = copy.deepcopy(self._state.get("bots", {}).get(bot_id) or {})
            secret_entry = copy.deepcopy(self._secrets.get("bots", {}).get(bot_id) or {})
            return public_entry, secret_entry

    def save_bot_entry(
        self,
        bot_id: str,
        *,
        enabled: bool,
        public_config: Mapping[str, Any],
        secret_updates: Mapping[str, Any],
        clear_secrets: list[str] | None = None,
    ) -> tuple[dict[str, Any], list[str]]:
        """分仓持久化单 Bot 公开配置与 writeOnly 秘密字段，返回 (保存态, 已配置秘密字段列表)。"""
        with self._lock:
            bots_pub = self._state.setdefault("bots", {})
            bots_sec = self._secrets.setdefault("bots", {})
            sec_map = dict(bots_sec.get(bot_id) or {})

            for field_name in clear_secrets or []:
                sec_map.pop(field_name, None)

            for field_name, value in secret_updates.items():
                if isinstance(value, str):
                    if value.strip():
                        sec_map[field_name] = value.strip()
                elif isinstance(value, Mapping):
                    nested_existing = (
                        dict(sec_map.get(field_name) or {})
                        if isinstance(sec_map.get(field_name), Mapping)
                        else {}
                    )
                    for sub_k, sub_v in value.items():
                        if isinstance(sub_v, str) and sub_v.strip():
                            nested_existing[sub_k] = sub_v.strip()
                    if nested_existing:
                        sec_map[field_name] = nested_existing

            bots_pub[bot_id] = {
                "enabled": bool(enabled),
                "config": copy.deepcopy(dict(public_config)),
                "updated_at_ms": int(time.time() * 1000),
            }
            bots_sec[bot_id] = sec_map
            self._save_state_locked()
            self._save_secrets_locked()

            configured_secret_keys = _flatten_configured_secret_keys(sec_map)
            return copy.deepcopy(bots_pub[bot_id]), configured_secret_keys

    def update_bot_rotated_secrets(
        self,
        bot_id: str,
        secret_updates: Mapping[str, str],
        *,
        expected_previous: Mapping[str, str] | None = None,
    ) -> bool:
        """供支持刷新令牌轮转的任意适配器原子回写新秘密，内置 CAS 防覆盖管理员手工换绑。"""
        clean_bot = str(bot_id or "").strip()
        if not clean_bot or not isinstance(secret_updates, Mapping):
            return False

        cleaned_updates: dict[str, str] = {}
        for field_name, value in secret_updates.items():
            key = str(field_name).strip()
            if key and isinstance(value, str) and value.strip():
                cleaned_updates[key] = value.strip()
        if not cleaned_updates:
            return False

        with self._lock:
            bots_sec = self._secrets.setdefault("bots", {})
            sec_map = dict(bots_sec.get(clean_bot) or {})
            if expected_previous is not None:
                for exp_key, exp_val in expected_previous.items():
                    key = str(exp_key).strip()
                    if not key:
                        continue
                    current = sec_map.get(key)
                    current_str = current.strip() if isinstance(current, str) else ""
                    expected_str = exp_val.strip() if isinstance(exp_val, str) else ""
                    # 若当前存储已有非空密钥且与预期旧值不等，说明管理员刚手工换绑，拒绝覆盖
                    if current_str and current_str != expected_str:
                        return False
            sec_map.update(cleaned_updates)
            bots_sec[clean_bot] = sec_map
            self._save_secrets_locked()
            return True

    def build_merged_adapter_config(self, bot_id: str) -> dict[str, Any]:
        """合并公开配置与隔离秘密，仅在内存提供给热加载器实例化适配器。"""
        public_entry, secret_entry = self.get_bot_entry(bot_id)
        merged = copy.deepcopy(dict(public_entry.get("config") or {}))
        for key, value in secret_entry.items():
            if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
                nested = dict(merged[key])
                nested.update(value)
                merged[key] = nested
            elif isinstance(value, Mapping):
                merged[key] = copy.deepcopy(dict(value))
            else:
                merged[key] = value
        return merged

    def can_issue_mcp_token(self) -> bool:
        """判断是否持有可用于签发远端物理 MCP 访问令牌的私钥或共享密钥。"""
        priv_path = self._data_root / "secrets" / "oauth_private.pem"
        return priv_path.is_file() or bool(self._config.oauth_shared_secret)

    def issue_mcp_access_token(
        self,
        bot_id: str,
        *,
        ttl_s: int = 86400,
    ) -> tuple[str, int]:
        """为指定云端 Bot 签发受控短期 OAuth 2.1 JWT（用于挂载中枢 /mcp 服务）。"""
        now = int(time.time())
        bounded_ttl = max(300, min(int(ttl_s), 86400 * 30))
        extra = (
            self._config.extra_sections if isinstance(self._config.extra_sections, Mapping) else {}
        )
        mcp_sec = extra.get("mcp") if isinstance(extra.get("mcp"), Mapping) else {}
        claims: dict[str, Any] = {
            "sub": f"bot:{bot_id}",
            "bot_id": bot_id,
            "scope": (
                "mcp:tools physical:read physical:speak physical:ui "
                "physical:approve physical:camera physical:write physical:approval"
            ),
            "iat": now,
            "exp": now + bounded_ttl,
            "jti": secrets.token_hex(12),
        }
        if isinstance(mcp_sec.get("issuer"), str) and mcp_sec["issuer"].strip():
            claims["iss"] = mcp_sec["issuer"].strip()
        if isinstance(mcp_sec.get("audience"), str) and mcp_sec["audience"].strip():
            claims["aud"] = mcp_sec["audience"].strip()

        priv_path = self._data_root / "secrets" / "oauth_private.pem"
        if priv_path.is_file():
            priv_pem = priv_path.read_text(encoding="utf-8")
            token = jwt.encode(claims, priv_pem, algorithm="EdDSA")
            return str(token), bounded_ttl

        if self._config.oauth_shared_secret:
            token = jwt.encode(claims, self._config.oauth_shared_secret, algorithm="HS256")
            return str(token), bounded_ttl

        raise RuntimeError(
            "当前中枢使用外部只读 OAuth 公钥，未托管本地签发私钥；"
            "请在外部身份提供方签发令牌或启用本地自举密钥。"
        )

    def redacted_summary(self) -> dict[str, Any]:
        """返回绝对不含任何明文密钥的控制面摘要。"""
        return redact_value(self.get_state_copy())


def _flatten_configured_secret_keys(sec_map: Mapping[str, Any], prefix: str = "") -> list[str]:
    keys: list[str] = []
    for k, v in sec_map.items():
        full_key = f"{prefix}.{k}" if prefix else str(k)
        if isinstance(v, Mapping):
            keys.extend(_flatten_configured_secret_keys(v, prefix=full_key))
        elif isinstance(v, str) and v.strip():
            keys.append(full_key)
    return sorted(set(keys))
