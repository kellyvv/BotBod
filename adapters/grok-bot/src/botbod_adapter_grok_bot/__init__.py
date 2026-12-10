"""BotBod xAI Grok Bot 北向适配器包入口（含免安装公共底座自举）。"""

from __future__ import annotations

import sys
from pathlib import Path

try:
    import botbod_adapter_sdk  # noqa: F401
except ModuleNotFoundError:
    try:
        import adapters._sdk as _adapters_sdk  # noqa: F401
    except ModuleNotFoundError:
        _sdk_src = Path(__file__).resolve().parents[3] / "_sdk" / "src"
        if _sdk_src.is_dir():
            _sdk_src_str = str(_sdk_src)
            if _sdk_src_str not in sys.path:
                sys.path.insert(0, _sdk_src_str)
        import botbod_adapter_sdk  # noqa: F401

from .adapter import GrokBotAdapter, create_adapter
from .config import GrokBotConfig

__version__ = "0.1.0"

__all__ = [
    "GrokBotAdapter",
    "GrokBotConfig",
    "__version__",
    "create_adapter",
]
