"""BotBod 免穿透 IM 长连适配器包入口。"""

from .adapter import ImSocketAdapter
from .config import ImSocketConfig

__all__ = ["ImSocketAdapter", "ImSocketConfig"]
