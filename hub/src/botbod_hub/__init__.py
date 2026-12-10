"""BotBod 中枢包根模块（仅导出版本号与核心配置接口，避免反向依赖上层模块）。"""

from botbod_hub.config import ConfigError, HubConfig, load_config

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "ConfigError",
    "HubConfig",
    "load_config",
]
