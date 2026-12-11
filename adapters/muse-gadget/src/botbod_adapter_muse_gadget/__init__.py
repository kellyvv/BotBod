"""BotBod Meta MUSE 官方公开协议独立北向适配器公开导出入口。"""

from __future__ import annotations

from .account_client import MuseAccountClient, VmDescriptor
from .adapter import MuseGadgetAdapter, create_adapter
from .config import (
    BOT_ID,
    DEFAULT_API_URL_V2,
    DEFAULT_NOISE_HOST,
    MuseGadgetConfig,
    derive_node_id_from_device_id,
    parse_credentials_json,
)
from .credential_store import ActiveSessionFileLock, MuseCredentialStore, StoredCredentials
from .errors import MusePairingError, MuseProtocolError, make_muse_error, sanitize_muse_text
from .noise_xx import NoiseCipherPair, NoiseCipherState, NoiseHandshakeInitiator
from .reply_tracker import ReplyTracker, extract_reply_text, extract_user_transcript
from .session import MuseSession, build_commands_v2, build_p0_commands_v2
from .voice_engine import (
    MuseRealtimeVoiceSession,
    MuseVoiceStreamHandle,
    resample_pcm16le_mono,
)
from .wire_codec import (
    ApplicationRequest,
    ApplicationResponse,
    BodyChunk,
    Header,
    NoiseFrame,
    NoiseReassembler,
    Reset,
    ServiceFrame,
)

__version__ = "0.1.0"

__all__ = [
    "BOT_ID",
    "DEFAULT_API_URL_V2",
    "DEFAULT_NOISE_HOST",
    "ActiveSessionFileLock",
    "ApplicationRequest",
    "ApplicationResponse",
    "BodyChunk",
    "Header",
    "MuseAccountClient",
    "MuseCredentialStore",
    "MuseGadgetAdapter",
    "MuseGadgetConfig",
    "MusePairingError",
    "MuseProtocolError",
    "MuseRealtimeVoiceSession",
    "MuseSession",
    "MuseVoiceStreamHandle",
    "NoiseCipherPair",
    "NoiseCipherState",
    "NoiseFrame",
    "NoiseHandshakeInitiator",
    "NoiseReassembler",
    "ReplyTracker",
    "Reset",
    "ServiceFrame",
    "StoredCredentials",
    "VmDescriptor",
    "__version__",
    "build_commands_v2",
    "build_p0_commands_v2",
    "create_adapter",
    "derive_node_id_from_device_id",
    "extract_reply_text",
    "extract_user_transcript",
    "make_muse_error",
    "parse_credentials_json",
    "resample_pcm16le_mono",
    "sanitize_muse_text",
]
