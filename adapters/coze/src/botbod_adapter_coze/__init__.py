"""BotBod 字节扣子（Coze）对照适配器公开导出入口。"""

from __future__ import annotations

from .adapter import CozeAdapter, create_adapter
from .config import CozeConfig, derive_ws_base
from .errors import make_coze_error, map_coze_business_code, map_coze_http_error, sanitize_coze_text
from .sse_engine import CozeSseParser, SseEvent
from .voice_engine import CozeRealtimeVoiceSession, CozeVoiceStreamHandle

__version__ = "0.1.0"

__all__ = [
    "CozeAdapter",
    "CozeConfig",
    "CozeRealtimeVoiceSession",
    "CozeSseParser",
    "CozeVoiceStreamHandle",
    "SseEvent",
    "__version__",
    "create_adapter",
    "derive_ws_base",
    "make_coze_error",
    "map_coze_business_code",
    "map_coze_http_error",
    "sanitize_coze_text",
]
