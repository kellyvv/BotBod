"""BotBod 通用双向 Webhook 适配器包入口。"""

from .adapter import GenericWebhookAdapter
from .config import GenericWebhookConfig

__all__ = ["GenericWebhookAdapter", "GenericWebhookConfig"]
