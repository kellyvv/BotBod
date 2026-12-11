"""BotBod 多 Bot 路由器：配置融合、唯一激活游标、动态切换与单轮覆盖路由。"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any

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
    ) -> None:
        self._config = _inject_env_fallbacks(config)
        self._loader = plugin_loader or PluginLoader(
            self._config,
            media_resolver=media_resolver,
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
        """执行磁盘与回退目录插件发现并刷新默认激活 Bot。"""
        res = self._loader.discover_and_load(enabled_bots=enabled_bots)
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

    def match_voice_alias(self, utterance: str) -> str | None:
        """按口语点名前缀匹配目标已加载 Bot（支持“让/叫/问+别名”等自然表达）。"""
        text = (utterance or "").strip().lower()
        if not text:
            return None
        loaded = self._loader.loaded_plugins
        with self._lock:
            alias_map = {k: list(v) for k, v in self._voice_aliases.items()}
        for bot_id, aliases in alias_map.items():
            if bot_id not in loaded:
                continue
            for raw_alias in aliases:
                alias = raw_alias.strip().lower()
                if not alias:
                    continue
                if (
                    text.startswith(alias)
                    or text.startswith(f"让{alias}")
                    or text.startswith(f"叫{alias}")
                    or text.startswith(f"问{alias}")
                    or text.startswith(f"问一下{alias}")
                ):
                    return bot_id
        return None

    async def unload_adapter(self, bot_id: str) -> bool:
        """安全关闭并从运行期卸载指定适配器，用于热重载或禁用。"""
        rec = self._loader.unregister_adapter(bot_id)
        with self._lock:
            self._subscribed_bots.discard(bot_id)
            self._subscription_errors.pop(bot_id, None)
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

    def get_active_bot(self, node_id: str | None = None) -> str | None:
        """按 内存绑定 -> 设备注册表 -> 记忆存储 -> 默认 Bot 顺序解析激活 Bot。"""
        loaded = self._loader.loaded_plugins
        if not loaded:
            return None

        if node_id:
            with self._lock:
                cached = self._node_active_bots.get(node_id)
                if cached and cached in loaded:
                    return cached

            if self._registry is not None:
                try:
                    dev = self._registry.get_device(node_id)
                    if dev is not None and dev.active_bot_id and dev.active_bot_id in loaded:
                        with self._lock:
                            self._node_active_bots[node_id] = dev.active_bot_id
                        return dev.active_bot_id
                except Exception:  # noqa: BLE001
                    pass

            if self._memory is not None:
                try:
                    mem_bot = self._memory.get_active_bot(node_id)
                    if mem_bot and mem_bot in loaded:
                        with self._lock:
                            self._node_active_bots[node_id] = mem_bot
                        return mem_bot
                except Exception:  # noqa: BLE001
                    pass

        with self._lock:
            if self._default_bot_id and self._default_bot_id in loaded:
                return self._default_bot_id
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
        if bound and bound in loaded:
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
        with self._lock:
            self._node_active_bots[node_id] = bot_id
        if self._memory is not None:
            self._memory.set_active_bot(node_id, bot_id)
        if self._state_machine is not None:
            self._state_machine.set_active_bot(node_id, bot_id)
        return bot_id

    def list_bots(self, node_id: str | None = None) -> BotListResult:
        """枚举全部已加载 Bot 描述符，并严格标记唯一激活 Bot。"""
        loaded = self._loader.loaded_plugins
        active_id = self.get_active_bot(node_id)
        descriptors: list[BotDescriptor] = []
        for bot_id, rec in loaded.items():
            descriptors.append(
                BotDescriptor(
                    bot_id=bot_id,
                    display_name=rec.manifest.display_name,
                    version=rec.manifest.version,
                    maturity=rec.manifest.maturity,
                    capabilities=rec.manifest.capabilities,
                    active=(bot_id == active_id),
                    healthy=True,
                    description=rec.manifest.description,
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
            if reason == "console" or node_id in self._authoritative_node_bindings:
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
        """解析本轮路由 Bot：显式 bot_id 仅单轮生效且必须存在，否则使用节点激活 Bot。"""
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
            return clean_explicit

        active = self.get_active_bot(node_id)
        if active is None or active not in loaded:
            raise CoreError(
                CoreErrorCode.BOT_NOT_FOUND,
                f"节点 {node_id} 无可用激活 Bot",
                node_id=node_id,
            )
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
        """执行单个或全部已加载适配器的健康检查。"""
        if bot_id is not None:
            proxy = self.get_proxy(bot_id)
            return {bot_id: await proxy.health_check()}

        results: dict[str, HealthStatus] = {}
        for bid, rec in self._loader.loaded_plugins.items():
            try:
                results[bid] = await rec.proxy.health_check()
            except Exception as exc:  # noqa: BLE001
                results[bid] = HealthStatus(
                    healthy=False,
                    status=HealthState.UNAVAILABLE,
                    latency_ms=0.0,
                    detail=sanitize_core_text(
                        str(exc),
                        max_chars=512,
                        fallback=exc.__class__.__name__,
                    ),
                )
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


__all__ = ["BotRouter"]
