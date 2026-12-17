"""BotBod 多 Bot 路由器：配置融合、唯一激活游标、动态切换与单轮覆盖路由。"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from botbod_hub.config import HubConfig
from botbod_hub.core.errors import CoreError, CoreErrorCode, sanitize_core_text
from botbod_hub.core.event_bus import EventBus
from botbod_hub.core.memory import SessionMemoryStore
from botbod_hub.core.models import (
    AdapterManifest,
    ApprovalAck,
    ApprovalDecision,
    BotDescriptor,
    BotListResult,
    BotSwitchResult,
    CancelAck,
    DispatchAck,
    HealthState,
    HealthStatus,
    HubEvent,
    OutboundEvent,
    TurnContext,
    VoiceSession,
    VoiceStreamHandle,
)
from botbod_hub.core.plugin_loader import (
    CapabilityGatedAdapterProxy,
    LoadedPluginRecord,
    PluginLoader,
    PluginLoadResult,
    SkippedPluginRecord,
)
from botbod_hub.core.state_machine import TerminalStateMachine
from botbod_hub.registry.errors import RegistryError, RegistryErrorCode
from botbod_hub.registry.store import DeviceRegistry
from botbod_hub.security.redaction import RedactingLogFilter

logger = logging.getLogger(__name__)
if not any(isinstance(f, RedactingLogFilter) for f in logger.filters):
    logger.addFilter(RedactingLogFilter())


def _inject_env_fallbacks(config: HubConfig) -> HubConfig:
    """对 HubConfig.extra_sections 中缺失的配置项执行只读环境变量兜底。"""
    extra = dict(config.extra_sections or {})
    bots_sec = dict(extra.get("bots") or {}) if isinstance(extra.get("bots"), Mapping) else {}
    adapters_sec = (
        dict(extra.get("adapters") or {}) if isinstance(extra.get("adapters"), Mapping) else {}
    )
    changed = False

    env_default_bot = os.environ.get("BOTBOD_DEFAULT_BOT_ID", "").strip()
    if env_default_bot and "default_bot_id" not in bots_sec:
        bots_sec["default_bot_id"] = env_default_bot
        extra["bots"] = bots_sec
        changed = True

    env_sockets_dir = os.environ.get("BOTBOD_SOCKETS_DIR", "").strip()
    if env_sockets_dir and "sockets_dir" not in adapters_sec:
        adapters_sec["sockets_dir"] = env_sockets_dir
        extra["adapters"] = adapters_sec
        changed = True

    if not changed:
        return config
    return config.model_copy(update={"extra_sections": extra})


VoiceRouteMode = Literal["single_turn", "switch_active", "switch_default", "stop_target"]

_SWITCH_DEFAULT_RE = re.compile(
    r"^(?:请)?(?:帮我)?(?:退回默认|切回默认|切换回默认|回到默认|恢复默认|"
    r"(?:退回|切回|切换回|回到|恢复)默认(?:智能体|助手|模式|机器人|bot)|"
    r"退出当前模式|退出当前助手|退出当前对话模式|"
    r"(?:switch\s+back\s+to|back\s+to|return\s+to)\s+default"
    r"(?:\s+(?:bot|assistant|agent|mode))?)"
    r"[。!！?？\s]*$",
    re.IGNORECASE,
)

# 品牌中立语音路由动词前缀表（按匹配语义分组，长前缀优先）
_VOICE_ROUTE_PREFIXES: tuple[tuple[str, VoiceRouteMode, bool], ...] = (
    ("切换回", "switch_active", False),
    ("切换到", "switch_active", False),
    ("切换成", "switch_active", False),
    ("切换为", "switch_active", False),
    ("切到", "switch_active", False),
    ("切回", "switch_active", False),
    ("换成", "switch_active", False),
    ("转到", "switch_active", False),
    ("switch to ", "switch_active", False),
    ("use ", "switch_active", False),
    ("打开", "switch_active", True),
    ("开启", "switch_active", True),
    ("启动", "switch_active", True),
    ("唤醒", "switch_active", True),
    ("进入", "switch_active", True),
    ("wake up ", "switch_active", True),
    ("launch ", "switch_active", True),
    ("start ", "switch_active", True),
    ("open ", "switch_active", True),
    ("wake ", "switch_active", True),
    ("完全关闭", "stop_target", False),
    ("关闭", "stop_target", False),
    ("关掉", "stop_target", False),
    ("停止", "stop_target", False),
    ("停掉", "stop_target", False),
    ("停下", "stop_target", False),
    ("退出", "stop_target", False),
    ("结束", "stop_target", False),
    ("stop ", "stop_target", False),
    ("close ", "stop_target", False),
    ("quit ", "stop_target", False),
    ("exit ", "stop_target", False),
    ("帮我问一下", "single_turn", False),
    ("帮我问", "single_turn", False),
    ("问一下", "single_turn", False),
    ("让", "single_turn", False),
    ("叫", "single_turn", False),
    ("问", "single_turn", False),
    ("请", "single_turn", False),
    ("找", "single_turn", False),
    ("ask ", "single_turn", False),
    ("tell ", "single_turn", False),
    ("hey ", "single_turn", False),
    ("", "single_turn", False),
)

_TRAILING_SEP_RE = re.compile(r"^[\s，,：:、!！?？。.]+")


@dataclass(frozen=True, slots=True)
class VoiceRouteMatch:
    """结构化语音路由解析结果（品牌中立，支持单轮点名、持久切换、唤醒与定向停止）。"""

    bot_id: str | None
    mode: VoiceRouteMode
    stripped_text: str
    matched_alias: str = ""
    matched_prefix: str = ""
    wake_requested: bool = False


class BotRouter:
    """维护节点与多 Bot 路由绑定、切换及向适配器代理分发的核心路由器。"""

    def __init__(
        self,
        config: HubConfig,
        *,
        plugin_loader: PluginLoader | None = None,
        registry: DeviceRegistry | None = None,
        memory: SessionMemoryStore | None = None,
        event_bus: EventBus | None = None,
        state_machine: TerminalStateMachine | None = None,
        media_resolver: Callable[[Any], Any] | None = None,
        edge_bridge: Any | None = None,
    ) -> None:
        self._config = _inject_env_fallbacks(config)
        self._loader = plugin_loader or PluginLoader(
            self._config,
            media_resolver=media_resolver,
            edge_bridge=edge_bridge,
        )
        self._registry = registry
        self._memory = memory
        self._event_bus = event_bus
        self._state_machine = state_machine

        self._lock = threading.RLock()
        self._node_active_bots: dict[str, str] = {}
        self._authoritative_node_bindings: dict[str, str] = {}
        self._default_bot_id: str | None = None
        self._voice_aliases: dict[str, list[str]] = {}
        self._subscribed_bots: set[str] = set()
        self._subscription_errors: dict[str, str] = {}
        self._probe_records: dict[str, dict[str, Any]] = {}
        self._last_success_ms: dict[str, int] = {}
        self._probe_stale_ms: int = 300_000

        bots_sec = self._config.extra_sections.get("bots", {})
        if isinstance(bots_sec, Mapping):
            raw_default = bots_sec.get("default_bot_id")
            if isinstance(raw_default, str) and raw_default.strip():
                self._default_bot_id = raw_default.strip()
            raw_bindings = bots_sec.get("node_bot_bindings")
            if isinstance(raw_bindings, Mapping):
                for nid, bid in raw_bindings.items():
                    if str(nid).strip() and str(bid).strip():
                        self._node_active_bots[str(nid).strip()] = str(bid).strip()
            raw_aliases = bots_sec.get("voice_aliases")
            if isinstance(raw_aliases, Mapping):
                self.set_voice_aliases(raw_aliases)

    @property
    def default_bot_id(self) -> str | None:
        """当前中枢生效的默认 Bot 标识。"""
        with self._lock:
            return self._default_bot_id

    @property
    def media_resolver(self) -> Callable[[Any], Any] | None:
        """返回关联插件加载器持有的受控媒体解析器。"""
        return self._loader.media_resolver

    @property
    def edge_bridge(self) -> Any | None:
        """返回关联插件加载器持有的通用边缘反向桥接网关注册表。"""
        return self._loader.edge_bridge

    @property
    def loaded_plugins(self) -> dict[str, LoadedPluginRecord]:
        """返回所有已加载的托管适配器记录。"""
        return self._loader.loaded_plugins

    @property
    def skipped_plugins(self) -> list[SkippedPluginRecord]:
        """返回加载期被隔离跳过的插件列表。"""
        return self._loader.skipped_plugins

    def _refresh_default_bot(self) -> None:
        loaded = self._loader.loaded_plugins
        if not loaded:
            return
        with self._lock:
            if self._default_bot_id and self._default_bot_id in loaded:
                return
            if "grok-bot" in loaded:
                self._default_bot_id = "grok-bot"
            else:
                self._default_bot_id = next(iter(loaded.keys()))

    def load_all(self, *, enabled_bots: Iterable[str] | None = None) -> PluginLoadResult:
        """执行磁盘与回退目录插件发现、绑定持久化记忆存储并刷新默认激活 Bot。"""
        res = self._loader.discover_and_load(enabled_bots=enabled_bots)
        if self._memory is not None:
            for rec in res.loaded.values():
                raw_adapter = getattr(rec.proxy, "adapter", None)
                if raw_adapter is not None and callable(
                    getattr(raw_adapter, "bind_memory_store", None)
                ):
                    raw_adapter.bind_memory_store(self._memory)
        self._refresh_default_bot()
        return res

    def register_adapter(
        self,
        bot_id: str,
        adapter: Any,
        *,
        manifest: AdapterManifest | None = None,
        overwrite: bool = False,
        make_default: bool = False,
    ) -> LoadedPluginRecord:
        """向路由器直接注册内存适配器实例（供测试与本地仿真使用）。"""
        if self._memory is not None and callable(getattr(adapter, "bind_memory_store", None)):
            adapter.bind_memory_store(self._memory)
        rec = self._loader.register_adapter(
            bot_id,
            adapter,
            manifest=manifest,
            overwrite=overwrite,
        )
        with self._lock:
            loaded_map = self._loader.loaded_plugins
            if (
                make_default
                or self._default_bot_id is None
                or self._default_bot_id not in loaded_map
            ):
                self._default_bot_id = bot_id
        return rec

    @property
    def subscription_errors(self) -> dict[str, str]:
        """返回事件流订阅失败或未就绪的适配器脱敏状态字典。"""
        with self._lock:
            return dict(self._subscription_errors)

    def is_event_subscribed(self, bot_id: str) -> bool:
        """查询指定适配器是否已完成事件流订阅。"""
        with self._lock:
            return bot_id in self._subscribed_bots

    async def subscribe_all_events(
        self,
        forwarder: Callable[[OutboundEvent], Awaitable[None] | None],
    ) -> dict[str, str]:
        """为所有尚未绑定事件槽的已加载适配器订阅事件流（单适配器故障严格隔离）。"""
        failed: dict[str, str] = {}
        for bot_id, rec in list(self._loader.loaded_plugins.items()):
            with self._lock:
                if bot_id in self._subscribed_bots:
                    continue
            try:
                await rec.proxy.subscribe_events(forwarder)
            except Exception as exc:  # noqa: BLE001
                safe_err = sanitize_core_text(
                    str(exc),
                    max_chars=512,
                    fallback=exc.__class__.__name__,
                )
                logger.warning(
                    "适配器 %s 事件流订阅未就绪，已隔离不阻塞其他适配器与中枢启动: %s",
                    bot_id,
                    safe_err,
                )
                with self._lock:
                    self._subscription_errors[bot_id] = safe_err
                failed[bot_id] = safe_err
            else:
                with self._lock:
                    self._subscribed_bots.add(bot_id)
                    self._subscription_errors.pop(bot_id, None)
        return failed

    def set_default_bot(self, bot_id: str | None) -> str | None:
        """热更新默认主力智能体标识。"""
        with self._lock:
            if bot_id is None or not bot_id.strip():
                self._default_bot_id = None
                self._refresh_default_bot()
            else:
                self._default_bot_id = bot_id.strip()
            return self._default_bot_id

    def set_voice_aliases(self, aliases: Mapping[str, Iterable[str]]) -> None:
        """设置自然语言语音点名切 Bot 别名映射表。"""
        normalized: dict[str, list[str]] = {}
        for bid, items in aliases.items():
            clean_bid = str(bid).strip()
            if not clean_bid or isinstance(items, (str, bytes)):
                continue
            vals = [str(x).strip() for x in items if str(x).strip()]
            if vals:
                normalized[clean_bid] = vals
        with self._lock:
            self._voice_aliases = normalized

    def get_voice_aliases(self) -> dict[str, list[str]]:
        """返回当前生效的语音点名别名映射副本。"""
        with self._lock:
            return {k: list(v) for k, v in self._voice_aliases.items()}

    def parse_voice_routing(self, utterance: str) -> VoiceRouteMatch | None:
        """解析口语点名、持久切换、退回默认与定向停止指令，并返回剥离前缀后的文本。"""
        original = (utterance or "").strip()
        if not original:
            return None
        lower = original.lower()

        if _SWITCH_DEFAULT_RE.match(original):
            return VoiceRouteMatch(
                bot_id=None,
                mode="switch_default",
                stripped_text="",
                matched_prefix=original,
            )

        loaded = self._loader.loaded_plugins
        with self._lock:
            alias_map = {k: list(v) for k, v in self._voice_aliases.items()}

        # 汇总已加载 Bot 的 (alias_lower, bot_id) 并按别名长度降序排列，避免短别名抢先截断
        candidates: list[tuple[str, str]] = []
        for bot_id, aliases in alias_map.items():
            if bot_id not in loaded:
                continue
            for raw_alias in aliases:
                alias = raw_alias.strip().lower()
                if alias:
                    candidates.append((alias, bot_id))
        if not candidates:
            return None
        candidates.sort(key=lambda item: len(item[0]), reverse=True)

        # 去掉口语礼貌前导“请/帮我”（仅用于引导切换/唤醒/停止，避免吞掉“请<别名>...”）
        base_offset = 0
        for lead in ("请帮我", "帮我", "请"):
            if lower.startswith(lead) and len(lower) > len(lead):
                after_lead = lower[len(lead) :].lstrip()
                if any(
                    pfx and after_lead.startswith(pfx)
                    for pfx, mode, _ in _VOICE_ROUTE_PREFIXES
                    if mode in {"switch_active", "stop_target"}
                ):
                    base_offset = len(lower) - len(after_lead)
                    break

        scan_lower = lower[base_offset:]
        for prefix, mode, wake_requested in _VOICE_ROUTE_PREFIXES:
            if prefix:
                if not scan_lower.startswith(prefix):
                    continue
                after_prefix_pos = base_offset + len(prefix)
            else:
                if base_offset != 0:
                    continue
                after_prefix_pos = 0

            # 允许中文动词与英文别名之间出现可选空白
            while after_prefix_pos < len(lower) and lower[after_prefix_pos].isspace():
                after_prefix_pos += 1

            rest_lower = lower[after_prefix_pos:]
            for alias, bot_id in candidates:
                if not rest_lower.startswith(alias):
                    continue
                end_pos = after_prefix_pos + len(alias)
                # 英文/数字别名末尾要求词边界，防止前缀粘连误命中（如 dots 命中 dotspace）
                if alias[-1].isascii() and alias[-1].isalnum() and end_pos < len(lower):
                    nxt = lower[end_pos]
                    if nxt.isascii() and nxt.isalnum():
                        continue
                remainder = _TRAILING_SEP_RE.sub("", original[end_pos:]).strip()
                # 仅保留尾部无标点残留
                if remainder in {"。", "!", "！", "?", "？"}:
                    remainder = ""
                return VoiceRouteMatch(
                    bot_id=bot_id,
                    mode=mode,
                    stripped_text=remainder,
                    matched_alias=alias,
                    matched_prefix=prefix.strip(),
                    wake_requested=wake_requested,
                )
        return None

    def match_voice_alias(self, utterance: str) -> str | None:
        """按口语点名前缀匹配目标已加载 Bot（支持“让/叫/问+别名”等自然表达）。"""
        matched = self.parse_voice_routing(utterance)
        if matched is None or matched.bot_id is None:
            return None
        return matched.bot_id

    def has_bot_capability(self, bot_id: str, capability: str) -> bool:
        """检查指定已加载 Bot 是否声明某项标准或布尔扩展能力（如 session_wake）。"""
        rec = self._loader.loaded_plugins.get(bot_id)
        if rec is None:
            return False
        caps = rec.manifest.capabilities
        if hasattr(caps, capability):
            val = getattr(caps, capability)
            if isinstance(val, bool):
                return val
        extra = getattr(caps, "model_extra", None)
        if isinstance(extra, Mapping):
            return bool(extra.get(capability, False))
        return False

    def get_bot_display_name(self, bot_id: str) -> str:
        """返回指定已加载 Bot 的展示名称，未加载时回退其标识。"""
        rec = self._loader.loaded_plugins.get(bot_id)
        if rec is None:
            return bot_id
        return rec.manifest.display_name or bot_id

    async def unload_adapter(self, bot_id: str) -> bool:
        """安全关闭并从运行期卸载指定适配器，用于热重载或禁用。"""
        rec = self._loader.unregister_adapter(bot_id)
        with self._lock:
            self._subscribed_bots.discard(bot_id)
            self._subscription_errors.pop(bot_id, None)
            self._probe_records.pop(bot_id, None)
            self._last_success_ms.pop(bot_id, None)
            if self._default_bot_id == bot_id:
                self._default_bot_id = None
        if rec is not None:
            try:
                await rec.proxy.close()
            except Exception as exc:  # noqa: BLE001
                logger.warning("卸载适配器 %s 关闭资源异常已忽略: %s", bot_id, exc)
        self._refresh_default_bot()
        return rec is not None

    async def close_all(self) -> None:
        """关闭所有托管适配器底层资源并重置订阅标记。"""
        for rec in self._loader.loaded_plugins.values():
            try:
                await rec.proxy.close()
            except Exception as exc:  # noqa: BLE001
                logger.warning("关闭适配器 %s 资源异常已忽略: %s", rec.bot_id, exc)
        with self._lock:
            self._subscribed_bots.clear()
            self._subscription_errors.clear()

    def get_proxy(self, bot_id: str) -> CapabilityGatedAdapterProxy:
        """获取指定 Bot 的托管能力门控代理，不存在则抛出 BOT_NOT_FOUND。"""
        proxy = self._loader.get_proxy(bot_id)
        if proxy is None:
            raise CoreError(
                CoreErrorCode.BOT_NOT_FOUND,
                f"未找到已激活的 Bot 适配器: {bot_id}",
                bot_id=bot_id,
            )
        return proxy

    def record_probe_result(self, bot_id: str, health: HealthStatus) -> None:
        """记录指定 Bot 最近一次健康探测结果，供分级可用性展示。"""
        clean_bot = (bot_id or "").strip()
        if not clean_bot:
            return
        with self._lock:
            self._probe_records[clean_bot] = {
                "healthy": bool(health.healthy),
                "status": str(health.status),
                "latency_ms": float(health.latency_ms),
                "detail": sanitize_core_text(health.detail or "", max_chars=256, fallback=""),
                "probed_at_ms": int(time.time() * 1000),
            }

    def record_turn_success(self, bot_id: str) -> None:
        """记录指定 Bot 最近一次真实对话回合成功时间。"""
        clean_bot = (bot_id or "").strip()
        if not clean_bot:
            return
        with self._lock:
            self._last_success_ms[clean_bot] = int(time.time() * 1000)

    def evaluate_bot_availability(
        self,
        bot_id: str,
        *,
        record: LoadedPluginRecord | None = None,
    ) -> tuple[bool, str, int | None, int | None, str]:
        """评估 Bot 真实分层可用性：返回健康态、分层状态、探测/成功时间戳与详情。"""
        now_ms = int(time.time() * 1000)
        with self._lock:
            sub_err = self._subscription_errors.get(bot_id)
            probe = dict(self._probe_records[bot_id]) if bot_id in self._probe_records else None
            last_success = self._last_success_ms.get(bot_id)

        last_probe = int(probe["probed_at_ms"]) if probe is not None else None
        if sub_err:
            return False, "error", last_probe, last_success, sub_err

        rec = record or self._loader.loaded_plugins.get(bot_id)
        if rec is not None:
            raw_adapter = getattr(rec.proxy, "adapter", None)
            cfg_violation = getattr(raw_adapter, "_config_violation", None)
            if cfg_violation:
                detail = sanitize_core_text(
                    str(cfg_violation), max_chars=256, fallback="unconfigured"
                )
                return False, "unconfigured", last_probe, last_success, detail

        if probe is not None:
            if not probe["healthy"]:
                status_label = (
                    "degraded" if probe["status"] == str(HealthState.DEGRADED) else "error"
                )
                return False, status_label, last_probe, last_success, str(probe["detail"])
            if now_ms - int(probe["probed_at_ms"]) > self._probe_stale_ms:
                return True, "stale", last_probe, last_success, str(probe["detail"])
            if last_success is not None:
                return True, "verified", last_probe, last_success, str(probe["detail"])
            return True, "reachable", last_probe, last_success, str(probe["detail"])

        if last_success is not None:
            return True, "verified", None, last_success, ""
        return True, "loaded", None, None, ""

    def is_bot_allowed_for_node(self, node_id: str | None, bot_id: str) -> bool:
        """检查目标设备是否已获准访问指定 Bot（支持显式撤权清空阻断）。"""
        if not node_id or not bot_id or self._registry is None:
            return True
        try:
            dev = self._registry.get_device(node_id)
        except Exception:  # noqa: BLE001
            return True
        if dev is None:
            return True
        if dev.allowed_bots or getattr(dev, "allowed_bots_restricted", False):
            return bot_id in dev.allowed_bots
        return True

    def assert_bot_allowed_for_node(self, node_id: str | None, bot_id: str) -> None:
        """校验设备×智能体授权交集，未获准立即抛出 POLICY_DENIED。"""
        if not self.is_bot_allowed_for_node(node_id, bot_id):
            raise CoreError(
                CoreErrorCode.POLICY_DENIED,
                f"设备 {node_id} 未获准访问 Bot {bot_id}（授权不存在或已被撤销）",
                node_id=node_id,
                bot_id=bot_id,
            )

    def set_node_allowed_bots(
        self,
        node_id: str,
        allowed_bots: Sequence[str] | None,
        *,
        restricted: bool | None = None,
    ) -> Any:
        """更新设备授权 Bot 矩阵并同步清理已撤权的内存路由与权威绑定缓存。"""
        if self._registry is None:
            raise CoreError(
                CoreErrorCode.INVALID_ARGUMENT,
                "未配置设备注册表，无法更新设备授权矩阵",
                node_id=node_id,
            )
        try:
            updated = self._registry.set_allowed_bots(
                node_id,
                allowed_bots,
                restricted=restricted,
            )
        except RegistryError as exc:
            err_code = (
                CoreErrorCode.DEVICE_NOT_FOUND
                if exc.code == RegistryErrorCode.DEVICE_NOT_FOUND
                else CoreErrorCode.INVALID_ARGUMENT
            )
            raise CoreError(err_code, exc.message, node_id=node_id, cause=exc) from exc

        self._reconcile_node_active_after_auth_change(node_id, updated)
        return updated

    def revoke_node_bot_access(self, node_id: str, bot_id: str) -> Any:
        """撤销设备对指定 Bot 的访问授权，并立即清空旧激活绑定缓存。"""
        if self._registry is None:
            raise CoreError(
                CoreErrorCode.INVALID_ARGUMENT,
                "未配置设备注册表，无法撤销设备 Bot 授权",
                node_id=node_id,
                bot_id=bot_id,
            )
        known = list(self._loader.loaded_plugins.keys())
        try:
            updated = self._registry.revoke_bot_access(node_id, bot_id, known_bots=known)
        except RegistryError as exc:
            err_code = (
                CoreErrorCode.DEVICE_NOT_FOUND
                if exc.code == RegistryErrorCode.DEVICE_NOT_FOUND
                else CoreErrorCode.INVALID_ARGUMENT
            )
            raise CoreError(
                err_code, exc.message, node_id=node_id, bot_id=bot_id, cause=exc
            ) from exc

        self._reconcile_node_active_after_auth_change(node_id, updated)
        return updated

    def _reconcile_node_active_after_auth_change(self, node_id: str, device_rec: Any) -> None:
        """授权矩阵变更后同步收敛内存激活游标、权威绑定与状态机。"""
        allowed = tuple(getattr(device_rec, "allowed_bots", ()) or ())
        restricted = bool(getattr(device_rec, "allowed_bots_restricted", False))
        loaded = self._loader.loaded_plugins
        next_active = getattr(device_rec, "active_bot_id", None)
        if next_active and next_active not in loaded:
            next_active = next((b for b in allowed if b in loaded), None)
        with self._lock:
            cur_cached = self._node_active_bots.get(node_id)
            if (allowed or restricted) and cur_cached not in allowed:
                if next_active:
                    self._node_active_bots[node_id] = next_active
                else:
                    self._node_active_bots.pop(node_id, None)
            cur_auth = self._authoritative_node_bindings.get(node_id)
            if (allowed or restricted) and cur_auth not in allowed:
                if next_active:
                    self._authoritative_node_bindings[node_id] = next_active
                else:
                    self._authoritative_node_bindings.pop(node_id, None)
        if next_active:
            if self._memory is not None:
                self._memory.set_active_bot(node_id, next_active)
            if self._state_machine is not None:
                self._state_machine.set_active_bot(node_id, next_active)

    def get_active_bot(self, node_id: str | None = None) -> str | None:
        """按 内存绑定 -> 设备注册表 -> 记忆存储 -> 默认 Bot 顺序解析获准的激活 Bot。"""
        loaded = self._loader.loaded_plugins
        if not loaded:
            return None

        allowed_set: set[str] | None = None
        allowed_ordered: tuple[str, ...] = ()
        if node_id and self._registry is not None:
            try:
                dev = self._registry.get_device(node_id)
                if dev is not None and (
                    dev.allowed_bots or getattr(dev, "allowed_bots_restricted", False)
                ):
                    allowed_ordered = tuple(dev.allowed_bots)
                    allowed_set = set(allowed_ordered)
            except Exception:  # noqa: BLE001
                pass

        def _is_permitted(candidate: str | None) -> bool:
            if not candidate or candidate not in loaded:
                return False
            if allowed_set is not None and candidate not in allowed_set:
                return False
            return True

        if node_id:
            with self._lock:
                cached = self._node_active_bots.get(node_id)
                if _is_permitted(cached):
                    return cached

            if self._registry is not None:
                try:
                    dev = self._registry.get_device(node_id)
                    if dev is not None and _is_permitted(dev.active_bot_id):
                        assert dev.active_bot_id is not None
                        with self._lock:
                            self._node_active_bots[node_id] = dev.active_bot_id
                        return dev.active_bot_id
                except Exception:  # noqa: BLE001
                    pass

            if self._memory is not None:
                try:
                    mem_bot = self._memory.get_active_bot(node_id)
                    if _is_permitted(mem_bot):
                        assert mem_bot is not None
                        with self._lock:
                            self._node_active_bots[node_id] = mem_bot
                        return mem_bot
                except Exception:  # noqa: BLE001
                    pass

        with self._lock:
            if _is_permitted(self._default_bot_id):
                return self._default_bot_id
        if allowed_set is not None:
            for bid in allowed_ordered:
                if bid in loaded:
                    return bid
            return None
        return next(iter(loaded.keys()), None)

    def set_authoritative_node_binding(
        self,
        node_id: str,
        bot_id: str | None,
    ) -> str | None:
        """设置或清除控制台权威设备路由绑定，并同步刷新注册表、会话记忆与状态机。"""
        clean_node = (node_id or "").strip()
        if not clean_node:
            return None
        if not bot_id or not bot_id.strip():
            with self._lock:
                self._authoritative_node_bindings.pop(clean_node, None)
            return None
        clean_bot = bot_id.strip()
        loaded = self._loader.loaded_plugins
        if clean_bot not in loaded:
            raise CoreError(
                CoreErrorCode.BOT_NOT_FOUND,
                f"设置权威绑定失败，Bot {clean_bot} 不存在或未加载",
                node_id=clean_node,
                bot_id=clean_bot,
            )
        self.assert_bot_allowed_for_node(clean_node, clean_bot)
        with self._lock:
            self._authoritative_node_bindings[clean_node] = clean_bot
            self._node_active_bots[clean_node] = clean_bot
        if self._registry is not None:
            try:
                dev = self._registry.get_device(clean_node)
                if (
                    dev is not None
                    and not getattr(dev, "unregistered", False)
                    and dev.active_bot_id != clean_bot
                ):
                    self._registry.set_active_bot(clean_node, clean_bot)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "同步设备 %s 控制台权威绑定 %s 至注册表失败: %s",
                    clean_node,
                    clean_bot,
                    exc,
                )
        if self._memory is not None:
            self._memory.set_active_bot(clean_node, clean_bot)
        if self._state_machine is not None:
            self._state_machine.set_active_bot(clean_node, clean_bot)
        return clean_bot

    def get_authoritative_node_binding(self, node_id: str) -> str | None:
        """查询设备是否存在仍处于已加载状态的控制台权威路由绑定。"""
        clean_node = (node_id or "").strip()
        if not clean_node:
            return None
        loaded = self._loader.loaded_plugins
        with self._lock:
            bound = self._authoritative_node_bindings.get(clean_node)
        if bound and bound in loaded and self.is_bot_allowed_for_node(clean_node, bound):
            return bound
        return None

    def bind_node_initial_bot(
        self,
        node_id: str,
        bot_id: str | None,
        *,
        authoritative: bool = False,
    ) -> str | None:
        """设备注册上线或控制台恢复时初始化节点路由绑定（支持标记权威绑定防旧缓存覆写）。"""
        if authoritative:
            if not bot_id or not bot_id.strip():
                self.set_authoritative_node_binding(node_id, None)
                return self.get_active_bot(node_id)
            return self.set_authoritative_node_binding(node_id, bot_id)
        if not bot_id:
            return self.get_active_bot(node_id)
        loaded = self._loader.loaded_plugins
        if bot_id not in loaded:
            raise CoreError(
                CoreErrorCode.BOT_NOT_FOUND,
                f"初始化绑定失败，Bot {bot_id} 不存在",
                node_id=node_id,
                bot_id=bot_id,
            )
        self.assert_bot_allowed_for_node(node_id, bot_id)
        with self._lock:
            self._node_active_bots[node_id] = bot_id
        if self._memory is not None:
            self._memory.set_active_bot(node_id, bot_id)
        if self._state_machine is not None:
            self._state_machine.set_active_bot(node_id, bot_id)
        return bot_id

    def list_bots(self, node_id: str | None = None) -> BotListResult:
        """枚举全部已加载 Bot 描述符，基于真实探测与订阅态反映可用性并标注节点授权。"""
        loaded = self._loader.loaded_plugins
        active_id = self.get_active_bot(node_id)
        descriptors: list[BotDescriptor] = []
        for bot_id, rec in loaded.items():
            healthy, availability_status, last_probe_ms, last_success_ms, status_detail = (
                self.evaluate_bot_availability(bot_id, record=rec)
            )
            authorized = self.is_bot_allowed_for_node(node_id, bot_id)
            descriptors.append(
                BotDescriptor(
                    bot_id=bot_id,
                    display_name=rec.manifest.display_name,
                    version=rec.manifest.version,
                    maturity=rec.manifest.maturity,
                    capabilities=rec.manifest.capabilities,
                    active=(bot_id == active_id and authorized),
                    healthy=healthy,
                    description=rec.manifest.description,
                    availability_status=availability_status,
                    last_probe_at_ms=last_probe_ms,
                    last_success_at_ms=last_success_ms,
                    status_detail=status_detail,
                    authorized_for_node=authorized,
                )
            )
        return BotListResult(
            node_id=node_id,
            active_bot_id=active_id,
            default_bot_id=self._default_bot_id,
            bots=descriptors,
        )

    def switch_bot(
        self,
        node_id: str,
        target_bot_id: str,
        *,
        reason: str = "manual",
    ) -> BotSwitchResult:
        """安全切换节点激活 Bot；目标不存在返回 BOT_NOT_FOUND 且原激活 Bot 不变。"""
        previous_bot = self.get_active_bot(node_id)
        loaded = self._loader.loaded_plugins

        if target_bot_id not in loaded:
            return BotSwitchResult(
                ok=False,
                node_id=node_id,
                active_bot_id=previous_bot,
                previous_bot_id=previous_bot,
                target_bot_id=target_bot_id,
                error_code=CoreErrorCode.BOT_NOT_FOUND,
                error=f"BOT_NOT_FOUND: 目标 Bot {target_bot_id!r} 未加载或不存在",
            )

        if self._registry is not None:
            try:
                dev = self._registry.get_device(node_id)
                if dev is not None:
                    self._registry.set_active_bot(node_id, target_bot_id)
            except RegistryError as exc:
                err_code = (
                    CoreErrorCode.POLICY_DENIED
                    if exc.code == RegistryErrorCode.POLICY_DENIED
                    else CoreErrorCode.INVALID_ARGUMENT
                )
                return BotSwitchResult(
                    ok=False,
                    node_id=node_id,
                    active_bot_id=previous_bot,
                    previous_bot_id=previous_bot,
                    target_bot_id=target_bot_id,
                    error_code=str(err_code),
                    error=f"{err_code}: {exc.message}",
                )

        with self._lock:
            self._node_active_bots[node_id] = target_bot_id
            # 仅控制台显式切换（配套持久化写回 console/state.json）可更新权威绑定；
            # 语音/手动会话级切换不覆写权威绑定，避免内存与磁盘状态分裂。
            if reason == "console":
                self._authoritative_node_bindings[node_id] = target_bot_id

        if self._memory is not None:
            self._memory.set_active_bot(node_id, target_bot_id)

        if self._state_machine is not None:
            self._state_machine.set_active_bot(node_id, target_bot_id)

        if self._event_bus is not None:
            self._event_bus.publish(
                HubEvent(
                    event_type="bot_switched",
                    node_id=node_id,
                    bot_id=target_bot_id,
                    payload={
                        "ok": True,
                        "active_bot_id": target_bot_id,
                        "previous_bot_id": previous_bot,
                        "reason": reason,
                    },
                )
            )

        return BotSwitchResult(
            ok=True,
            node_id=node_id,
            active_bot_id=target_bot_id,
            previous_bot_id=previous_bot,
            target_bot_id=target_bot_id,
        )

    def resolve_bot_for_turn(
        self,
        node_id: str,
        explicit_bot_id: str | None = None,
    ) -> str:
        """解析本轮路由 Bot：显式 bot_id 仅单轮生效且必须已加载并获该设备授权。"""
        loaded = self._loader.loaded_plugins
        if explicit_bot_id is not None:
            clean_explicit = explicit_bot_id.strip()
            if clean_explicit not in loaded:
                raise CoreError(
                    CoreErrorCode.BOT_NOT_FOUND,
                    f"显式指定 Bot {clean_explicit!r} 不存在或未启用",
                    node_id=node_id,
                    bot_id=clean_explicit,
                )
            self.assert_bot_allowed_for_node(node_id, clean_explicit)
            return clean_explicit

        active = self.get_active_bot(node_id)
        if active is None or active not in loaded:
            if self._registry is not None:
                dev = self._registry.get_device(node_id)
                if dev is not None and (
                    dev.allowed_bots or getattr(dev, "allowed_bots_restricted", False)
                ):
                    raise CoreError(
                        CoreErrorCode.POLICY_DENIED,
                        f"设备 {node_id} 当前没有任何获准访问的在线 Bot",
                        node_id=node_id,
                    )
            raise CoreError(
                CoreErrorCode.BOT_NOT_FOUND,
                f"节点 {node_id} 无可用激活 Bot",
                node_id=node_id,
            )
        self.assert_bot_allowed_for_node(node_id, active)
        return active

    async def dispatch_turn(self, turn_ctx: TurnContext) -> DispatchAck:
        """将标准化 TurnContext 派发给对应适配器代理。"""
        proxy = self.get_proxy(turn_ctx.bot_id)
        return await proxy.dispatch_turn(turn_ctx)

    async def cancel_task(self, bot_id: str, task_id: str) -> CancelAck:
        """调用指定适配器代理取消任务。"""
        proxy = self.get_proxy(bot_id)
        return await proxy.cancel_task(task_id)

    async def submit_approval(
        self,
        bot_id: str,
        approval_id: str,
        decision: ApprovalDecision,
    ) -> ApprovalAck:
        """调用指定适配器代理提交物理审批裁决。"""
        proxy = self.get_proxy(bot_id)
        return await proxy.submit_approval(approval_id, decision)

    async def open_voice_stream(
        self,
        bot_id: str,
        session: VoiceSession,
    ) -> VoiceStreamHandle:
        """调用指定适配器代理建立实时双工语音流（自动受能力门控保护）。"""
        proxy = self.get_proxy(bot_id)
        return await proxy.open_voice_stream(session)

    async def health_check(self, bot_id: str | None = None) -> dict[str, HealthStatus]:
        """执行单个或全部已加载适配器的健康检查并沉淀真实探测快照。"""
        if bot_id is not None:
            proxy = self.get_proxy(bot_id)
            st = await proxy.health_check()
            self.record_probe_result(bot_id, st)
            return {bot_id: st}

        results: dict[str, HealthStatus] = {}
        for bid, rec in self._loader.loaded_plugins.items():
            try:
                st = await rec.proxy.health_check()
            except Exception as exc:  # noqa: BLE001
                st = HealthStatus(
                    healthy=False,
                    status=HealthState.UNAVAILABLE,
                    latency_ms=0.0,
                    detail=sanitize_core_text(
                        str(exc),
                        max_chars=512,
                        fallback=exc.__class__.__name__,
                    ),
                )
            self.record_probe_result(bid, st)
            results[bid] = st
        return results

    async def handle_webhook(
        self,
        bot_id: str,
        headers: Mapping[str, str],
        raw_body: bytes | str,
    ) -> dict[str, Any]:
        """将外部入站回调路由给目标适配器代理。"""
        proxy = self.get_proxy(bot_id)
        return await proxy.handle_inbound_webhook(headers, raw_body)


__all__ = ["BotRouter", "VoiceRouteMatch", "VoiceRouteMode"]
