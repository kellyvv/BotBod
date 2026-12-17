"""BotBod 面向 Skydive for Mac 的本地原生桥接适配器包。"""

from __future__ import annotations

from .adapter import SkydiveMacAdapter
from .config import (
    DEFAULT_BOT_ID,
    DEFAULT_HOST_BUNDLE_ID,
    DEFAULT_SKYDIVE_BUNDLE_ID,
    DEFAULT_TEAM_IDENTIFIER,
    ENV_PREFIX,
    MAX_LINE_BYTES,
    SkydiveMacConfig,
    default_host_binary_path,
    redact_skydive_text,
)
from .intents import ParsedIntent, SkydiveAction, classify_turn
from .policy import (
    MAX_PROMPT_UTF8_BYTES,
    READ_ONLY_GUARDRAIL,
    PolicyDecision,
    evaluate_prompt,
    summarize_for_approval,
)
from .transport import (
    HostCallError,
    ReverseWsHostTransport,
    SkydiveTransport,
    StdioHostTransport,
    UnixSocketHostTransport,
)

__version__ = "0.1.0"

__all__ = [
    "DEFAULT_BOT_ID",
    "DEFAULT_HOST_BUNDLE_ID",
    "DEFAULT_SKYDIVE_BUNDLE_ID",
    "DEFAULT_TEAM_IDENTIFIER",
    "ENV_PREFIX",
    "HostCallError",
    "MAX_LINE_BYTES",
    "MAX_PROMPT_UTF8_BYTES",
    "ParsedIntent",
    "PolicyDecision",
    "READ_ONLY_GUARDRAIL",
    "ReverseWsHostTransport",
    "SkydiveAction",
    "SkydiveMacAdapter",
    "SkydiveMacConfig",
    "SkydiveTransport",
    "StdioHostTransport",
    "UnixSocketHostTransport",
    "__version__",
    "classify_turn",
    "default_host_binary_path",
    "evaluate_prompt",
    "redact_skydive_text",
    "summarize_for_approval",
]
