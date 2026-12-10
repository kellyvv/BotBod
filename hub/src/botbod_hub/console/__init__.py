"""BotBod 统一可视化控制面后端子包。"""

from botbod_hub.console.auth import (
    CSRF_HEADER_NAME,
    SESSION_COOKIE_NAME,
    ConsoleAuthError,
    ConsoleAuthManager,
    hash_admin_password,
    verify_admin_password,
)
from botbod_hub.console.bootstrap import (
    ConsoleStateStore,
    apply_auto_bootstrap,
    ensure_bootstrapped_secrets,
    resolve_data_root,
)
from botbod_hub.console.hot_reload import ConsoleOrchestrator
from botbod_hub.console.onboarding import build_bot_onboarding_bundle
from botbod_hub.console.router import ConsoleHandle, mount_console_to_fastapi
from botbod_hub.console.stream import ConsoleEventStream
from botbod_hub.console.tunnel_manager import PublicTunnelManager

__all__ = [
    "CSRF_HEADER_NAME",
    "SESSION_COOKIE_NAME",
    "ConsoleAuthError",
    "ConsoleAuthManager",
    "ConsoleEventStream",
    "ConsoleHandle",
    "ConsoleOrchestrator",
    "ConsoleStateStore",
    "PublicTunnelManager",
    "apply_auto_bootstrap",
    "build_bot_onboarding_bundle",
    "ensure_bootstrapped_secrets",
    "hash_admin_password",
    "mount_console_to_fastapi",
    "resolve_data_root",
    "verify_admin_password",
]
