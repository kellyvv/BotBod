"""BotBod 媒体子系统配置解析与环境融合。"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from botbod_hub.config import HubConfig

_GENERIC_STUB_ENABLE_WORDS = frozenset(
    {"1", "true", "yes", "on", "enabled", "enable", "local", "deterministic"}
)
_STUB_DISABLE_WORDS = frozenset({"", "0", "false", "no", "off", "disabled", "none"})


def _clean_opt_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _clean_opt_url(value: Any) -> str | None:
    text = _clean_opt_str(value)
    if text is None:
        return None
    return text.rstrip("/")


def _parse_bool_flag(value: Any, *, default: bool = False) -> bool:
    """安全解析配置中的布尔值，防止 'false'/'0'/'no'/'off' 字符串被 bool() 误判为 True。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"", "0", "false", "no", "off"}:
            return False
    raise ValueError(f"媒体布尔配置项值非法: {value!r}")


_BUILTIN_REAL_STT_ENGINES = frozenset(
    {
        "faster-whisper",
        "openai-compatible",
        "openai-stt",
        "openai",
        "gemini",
        "aliyun-bailian",
        "dashscope",
        "qwen",
        "xai",
        "grok-voice",
    }
)
_BUILTIN_REAL_TTS_ENGINES = frozenset(
    {
        "edge-tts",
        "openai-compatible",
        "openai-tts",
        "openai",
        "gemini",
        "aliyun-bailian",
        "dashscope",
        "qwen",
        "xai",
        "grok-voice",
        "system-local",
        "local-tts",
        "piper",
        "macos-say",
    }
)


class MediaConfig(BaseModel):
    """媒体管线独立配置模型（优先融合环境变量与 HubConfig.extra_sections）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    engine: str = Field(default="deterministic-local", min_length=1, max_length=128)
    stt_engine: str = Field(default="deterministic-local", min_length=1, max_length=128)
    tts_engine: str = Field(default="deterministic-local", min_length=1, max_length=128)
    stub_mode: str = "disabled"
    stub_enabled: bool = True
    stub_url: str | None = None
    stt_url: str | None = None
    tts_url: str | None = None
    stt_api_base: str | None = None
    stt_api_key: str | None = None
    stt_model: str = Field(default="whisper-1", min_length=1, max_length=128)
    stt_language: str | None = None
    tts_api_base: str | None = None
    tts_api_key: str | None = None
    tts_model: str = Field(default="tts-1", min_length=1, max_length=128)
    tts_voice: str | None = None
    whisper_model: str = Field(default="small", min_length=1, max_length=128)
    whisper_device: str = Field(default="auto", min_length=1, max_length=32)
    whisper_compute_type: str = Field(default="int8", min_length=1, max_length=32)
    piper_model_path: str | None = None
    auto_tts_on_bot_reply: bool = False
    tmp_dir: Path | None = None
    default_voice_id: str = Field(default="alloy", min_length=1, max_length=64)
    request_timeout_s: float = Field(default=15.0, gt=0.0)
    strict_sbc_crc: bool = False
    strict_opus_dtx: bool = False
    explicit_engine_configured: bool = False
    explicit_stt_configured: bool = False
    explicit_tts_configured: bool = False

    @classmethod
    def from_hub_config(
        cls,
        hub_config: HubConfig | None = None,
        *,
        env: Mapping[str, str] | None = None,
        overrides: Mapping[str, Any] | None = None,
    ) -> MediaConfig:
        """按 显式覆盖 > 环境变量 > extra_sections['media'] > 顶层配置 > 默认值 合并配置。"""
        env_map = os.environ if env is None else env
        override_map = dict(overrides) if overrides is not None else {}

        media_section: Mapping[str, Any] = {}
        hub_stub_mode = "disabled"
        if hub_config is not None:
            raw_sec = hub_config.extra_sections.get("media", {})
            if isinstance(raw_sec, Mapping):
                media_section = raw_sec
            hub_stub_mode = hub_config.media_stub_mode

        def _pick(
            override_key: str,
            env_key: str | None,
            section_key: str,
            default: Any = None,
        ) -> Any:
            if override_key in override_map and override_map[override_key] is not None:
                return override_map[override_key]
            if env_key is not None and env_key in env_map:
                raw_env = env_map[env_key].strip()
                if raw_env != "":
                    return raw_env
            if section_key in media_section and media_section[section_key] is not None:
                return media_section[section_key]
            return default

        stub_mode_raw = _pick("stub_mode", "BOTBOD_MEDIA_STUB_MODE", "stub_mode", hub_stub_mode)
        stub_mode = _clean_opt_str(stub_mode_raw) or "disabled"
        stub_mode_lower = stub_mode.lower()

        explicit_engine = _clean_opt_str(_pick("engine", "BOTBOD_MEDIA_ENGINE", "engine", None))
        explicit_stt_engine = _clean_opt_str(
            _pick("stt_engine", "BOTBOD_STT_ENGINE", "stt_engine", None)
        )
        explicit_tts_engine = _clean_opt_str(
            _pick("tts_engine", "BOTBOD_TTS_ENGINE", "tts_engine", None)
        )

        if explicit_engine is not None:
            resolved_engine = explicit_engine
            explicit_engine_configured = True
        elif (
            stub_mode_lower not in _STUB_DISABLE_WORDS
            and stub_mode_lower not in _GENERIC_STUB_ENABLE_WORDS
        ):
            # 若 BOTBOD_MEDIA_STUB_MODE 传入具名配置如 "stub-v2"，自动同步为激活引擎标识
            resolved_engine = stub_mode
            explicit_engine_configured = True
        else:
            resolved_engine = "deterministic-local"
            explicit_engine_configured = False

        shared_api_key = _clean_opt_str(
            _pick("api_key", "BOTBOD_MEDIA_API_KEY", "api_key", None)
        )
        stt_api_base = _clean_opt_url(
            _pick("stt_api_base", "BOTBOD_STT_API_BASE", "stt_api_base", None)
        )
        stt_api_key = (
            _clean_opt_str(_pick("stt_api_key", "BOTBOD_STT_API_KEY", "stt_api_key", None))
            or shared_api_key
        )
        stt_model = (
            _clean_opt_str(_pick("stt_model", "BOTBOD_STT_MODEL", "stt_model", "whisper-1"))
            or "whisper-1"
        )
        stt_language = _clean_opt_str(
            _pick("stt_language", "BOTBOD_STT_LANGUAGE", "stt_language", None)
        )

        tts_api_base = _clean_opt_url(
            _pick("tts_api_base", "BOTBOD_TTS_API_BASE", "tts_api_base", None)
        )
        tts_api_key = (
            _clean_opt_str(_pick("tts_api_key", "BOTBOD_TTS_API_KEY", "tts_api_key", None))
            or shared_api_key
        )
        tts_model = (
            _clean_opt_str(_pick("tts_model", "BOTBOD_TTS_MODEL", "tts_model", "tts-1"))
            or "tts-1"
        )
        tts_voice = _clean_opt_str(_pick("tts_voice", "BOTBOD_TTS_VOICE", "tts_voice", None))

        whisper_model = (
            _clean_opt_str(
                _pick("whisper_model", "BOTBOD_WHISPER_MODEL", "whisper_model", "small")
            )
            or "small"
        )
        whisper_device = (
            _clean_opt_str(
                _pick("whisper_device", "BOTBOD_WHISPER_DEVICE", "whisper_device", "auto")
            )
            or "auto"
        )
        whisper_compute_type = (
            _clean_opt_str(
                _pick(
                    "whisper_compute_type",
                    "BOTBOD_WHISPER_COMPUTE_TYPE",
                    "whisper_compute_type",
                    "int8",
                )
            )
            or "int8"
        )
        piper_model_path = _clean_opt_str(
            _pick("piper_model_path", "BOTBOD_PIPER_MODEL_PATH", "piper_model_path", None)
        )
        auto_tts_on_bot_reply = _parse_bool_flag(
            _pick(
                "auto_tts_on_bot_reply",
                "BOTBOD_AUTO_TTS_ON_BOT_REPLY",
                "auto_tts_on_bot_reply",
                False,
            ),
            default=False,
        )

        stt_engine = (
            explicit_stt_engine
            or ("openai-compatible" if stt_api_base is not None else resolved_engine)
        )
        tts_engine = (
            explicit_tts_engine
            or ("openai-compatible" if tts_api_base is not None else resolved_engine)
        )

        stub_url = _clean_opt_url(_pick("stub_url", "BOTBOD_MEDIA_STUB_URL", "stub_url", None))
        stt_url = _clean_opt_url(_pick("stt_url", "BOTBOD_STT_URL", "stt_url", None))
        tts_url = _clean_opt_url(_pick("tts_url", "BOTBOD_TTS_URL", "tts_url", None))

        if stub_url is not None:
            if stt_url is None:
                stt_url = f"{stub_url}/stt/transcribe"
            if tts_url is None:
                tts_url = f"{stub_url}/tts/synthesize"

        raw_tmp_dir = _pick("tmp_dir", "BOTBOD_MEDIA_TMP_DIR", "tmp_dir", None)
        tmp_dir = Path(str(raw_tmp_dir)) if _clean_opt_str(raw_tmp_dir) is not None else None

        default_voice_id = (
            _clean_opt_str(
                _pick("default_voice_id", "BOTBOD_DEFAULT_VOICE_ID", "default_voice_id", None)
            )
            or tts_voice
            or "alloy"
        )

        raw_timeout = _pick(
            "request_timeout_s", "BOTBOD_MEDIA_TIMEOUT_S", "request_timeout_s", 15.0
        )
        request_timeout_s = float(raw_timeout) if raw_timeout is not None else 15.0

        strict_sbc_crc = _parse_bool_flag(
            _pick("strict_sbc_crc", "BOTBOD_STRICT_SBC_CRC", "strict_sbc_crc", False),
            default=False,
        )
        strict_opus_dtx = _parse_bool_flag(
            _pick("strict_opus_dtx", "BOTBOD_STRICT_OPUS_DTX", "strict_opus_dtx", False),
            default=False,
        )

        # 仅当显式启用本地桩、或配置了具名本地引擎、或无任何配置时启用本地回退桩；
        # 若显式传入 media_stub_mode="disabled" 且未配置远端地址或引擎，则严格关闭本地桩
        has_explicit_stub_setting = (
            "stub_mode" in override_map
            or "BOTBOD_MEDIA_STUB_MODE" in env_map
            or "stub_mode" in media_section
            or hub_config is not None
        )
        has_real_engine = (
            stt_engine.lower() in _BUILTIN_REAL_STT_ENGINES
            or tts_engine.lower() in _BUILTIN_REAL_TTS_ENGINES
        )
        stub_enabled = (
            stub_mode_lower not in _STUB_DISABLE_WORDS
            or (explicit_engine_configured and not has_real_engine)
            or (not has_explicit_stub_setting and not has_real_engine)
        )

        return cls(
            engine=resolved_engine,
            stt_engine=stt_engine,
            tts_engine=tts_engine,
            stub_mode=stub_mode,
            stub_enabled=stub_enabled,
            stub_url=stub_url,
            stt_url=stt_url,
            tts_url=tts_url,
            stt_api_base=stt_api_base,
            stt_api_key=stt_api_key,
            stt_model=stt_model,
            stt_language=stt_language,
            tts_api_base=tts_api_base,
            tts_api_key=tts_api_key,
            tts_model=tts_model,
            tts_voice=tts_voice,
            whisper_model=whisper_model,
            whisper_device=whisper_device,
            whisper_compute_type=whisper_compute_type,
            piper_model_path=piper_model_path,
            auto_tts_on_bot_reply=auto_tts_on_bot_reply,
            tmp_dir=tmp_dir,
            default_voice_id=default_voice_id,
            request_timeout_s=request_timeout_s,
            strict_sbc_crc=strict_sbc_crc,
            strict_opus_dtx=strict_opus_dtx,
            explicit_engine_configured=explicit_engine_configured,
            explicit_stt_configured=explicit_stt_engine is not None,
            explicit_tts_configured=explicit_tts_engine is not None,
        )
