"""BotBod 本地伴侣守护进程 Unix 域套接字隔离适配器包。"""

from __future__ import annotations

from .adapter import LocalCompanionAdapter
from .config import (
    ALLOWED_IMAGE_MIMES,
    DEFAULT_BOT_ID,
    DEFAULT_SOCKET_PATH,
    ENV_SOCKET_PATH,
    MAX_IMAGE_BYTES,
    MAX_LINE_BYTES_LIMIT,
    SESSION_ID_RE,
    LocalCompanionConfig,
    MediaBytesResolver,
    build_message_payload,
    extract_and_validate_image,
    redact_companion_text,
    validate_session_id,
)
from .protocol import LocalCompanionProtocol

__version__ = "0.1.0"

__all__ = [
    "ALLOWED_IMAGE_MIMES",
    "DEFAULT_BOT_ID",
    "DEFAULT_SOCKET_PATH",
    "ENV_SOCKET_PATH",
    "LocalCompanionAdapter",
    "LocalCompanionConfig",
    "LocalCompanionProtocol",
    "MAX_IMAGE_BYTES",
    "MAX_LINE_BYTES_LIMIT",
    "MediaBytesResolver",
    "SESSION_ID_RE",
    "__version__",
    "build_message_payload",
    "extract_and_validate_image",
    "redact_companion_text",
    "validate_session_id",
]
