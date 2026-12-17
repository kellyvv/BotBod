"""BotBod 下一代北桥统一驱动工厂与标准 Adapter-ABI/1.0 清单合成器。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from botbod_hub import __version__
from botbod_hub.core.models import (
    AdapterCapabilities,
    AdapterManifest,
    AdapterMaturity,
)
from botbod_hub.northbridge.drivers import (
    A2ADriver,
    AcpLocalDriver,
    HttpDeclarativeDriver,
    ImGatewayDriver,
    McpBidirectionalDriver,
)
from botbod_hub.northbridge.mcp_inbox import HardwareVoiceInbox
from botbod_hub.northbridge.recipes import (
    DRIVER_METADATA,
    BotRecipe,
    RecipeRegistry,
    get_default_recipe_registry,
)


def build_recipe_manifest(
    *,
    bot_id: str,
    recipe: BotRecipe,
    display_name: str | None = None,
    description: str | None = None,
) -> AdapterManifest:
    """将声明式 YAML 配方合成为严格符合 Adapter-ABI/1.0 契约的 AdapterManifest。"""
    driver_meta = DRIVER_METADATA[recipe.driver]
    caps = AdapterCapabilities(**driver_meta["capabilities"])
    clean_name = (display_name or recipe.name or bot_id).strip()[:64] or bot_id
    clean_desc = (description or recipe.description or driver_meta["description"]).strip()[
        :512
    ] or f"基于 {recipe.driver} 引擎的北桥接入实例"
    return AdapterManifest(
        schema_version="1.0",
        id=bot_id,
        display_name=clean_name,
        version=__version__,
        maturity=AdapterMaturity.NATIVE,
        compatible_hub=">=0.1.0,<0.2.0",
        capabilities=caps,
        description=clean_desc,
        entrypoint="botbod_hub.northbridge.factory:instantiate_northbridge_adapter",
        config_schema=recipe.to_config_schema(),
        author="BotBod Northbridge",
        license="Apache-2.0",
    )


def instantiate_northbridge_adapter(
    *,
    bot_id: str,
    driver: str,
    config: Mapping[str, Any] | None = None,
    recipe: BotRecipe | None = None,
    inbox: HardwareVoiceInbox | None = None,
    registry: RecipeRegistry | None = None,
    has_active_listener: Callable[[str], bool] | None = None,
    memory_store: Any | None = None,
) -> Any:
    """依据驱动标识与声明式配方实例化对应的北桥协议引擎。"""
    clean_driver = (driver or (recipe.driver if recipe else "")).strip().lower()
    cfg = dict(config or {})

    if recipe is None and cfg.get("recipe_id"):
        reg = registry or get_default_recipe_registry()
        recipe = reg.get(str(cfg["recipe_id"]))

    if recipe is not None:
        merged_cfg: dict[str, Any] = {}
        for field in recipe.fields:
            if field.default is not None:
                merged_cfg[field.key] = field.default
        merged_cfg.update(recipe.defaults)
        for k, v in cfg.items():
            if v is not None and v != "":
                merged_cfg[k] = v
        cfg = merged_cfg
        if not clean_driver:
            clean_driver = recipe.driver

    if clean_driver == "http-declarative":
        return HttpDeclarativeDriver(
            bot_id=bot_id,
            config=cfg,
            recipe=recipe,
            memory_store=memory_store,
        )
    if clean_driver == "a2a":
        return A2ADriver(bot_id=bot_id, config=cfg)
    if clean_driver == "acp-local":
        return AcpLocalDriver(bot_id=bot_id, config=cfg)
    if clean_driver == "mcp-bidirectional":
        if inbox is None:
            inbox = HardwareVoiceInbox()
        return McpBidirectionalDriver(
            bot_id=bot_id,
            inbox=inbox,
            config=cfg,
            has_active_listener=has_active_listener,
        )
    if clean_driver == "im-gateway":
        return ImGatewayDriver(bot_id=bot_id, config=cfg)

    raise ValueError(f"不支持的北桥协议引擎：{driver!r}")


__all__ = ["build_recipe_manifest", "instantiate_northbridge_adapter"]
