"""BBP-Lite/1.0 控制信封、16 种原语契约校验与运行时 UTF-8 字节预算器。"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from botbod_hub.core.emotion import VALID_EMOTIONS, VALID_GESTURES, VALID_PACES
from botbod_hub.core.errors import sanitize_core_text
from botbod_hub.i18n import t
from botbod_hub.security.redaction import RedactingLogFilter

logger = logging.getLogger(__name__)
if not any(isinstance(flt, RedactingLogFilter) for flt in logger.filters):
    logger.addFilter(RedactingLogFilter())

BBP_LITE_VERSION = "1.0"
MAX_GUIDE_UTF8_BYTES = 4096
MAX_LABEL_OR_OPTION_UTF8_BYTES = 191

BBP_PRIMITIVE_TYPES: tuple[str, ...] = (
    "device.manifest",
    "turn.start",
    "turn.audio",
    "turn.text",
    "turn.end",
    "turn.cancel",
    "turn.ack",
    "turn.delta",
    "turn.done",
    "bot.switch",
    "ui.card",
    "ui.state",
    "approval.request",
    "approval.decision",
    "device.invoke",
    "device.result",
)

BBP_EXTENSION_TYPES: tuple[str, ...] = (
    "bot.list",
    "voice.session",
    "tunnel.frame",
    "device.error",
    "wardrobe.event",
    "avatar.cue",
    "approval.revoke",
    "approval.result",
    "audio.played",
    "audio.progress",
    "audio.config",
    "proactive.notice",
)

_APPROVAL_REVOKE_PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["approval_id"],
    "properties": {
        "approval_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "reason": {"type": "string", "maxLength": 128},
    },
    "additionalProperties": True,
}

_APPROVAL_RESULT_PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["approval_id", "decision"],
    "properties": {
        "approval_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "decision": {"type": "string", "minLength": 1, "maxLength": 32},
        "accepted": {"type": "boolean"},
    },
    "additionalProperties": True,
}

_AUDIO_PLAYED_PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["message_id"],
    "properties": {
        "message_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "generation": {"type": "integer", "minimum": 0},
        "played_samples": {"type": "integer", "minimum": 0},
        "buffer_ms": {"type": "integer", "minimum": 0},
        "sample_rate_hz": {"type": "integer", "enum": [8000, 16000, 24000, 48000]},
        "underruns": {"type": "integer", "minimum": 0},
        "stopped_by_user": {"type": "boolean"},
        "prebuf_ms": {"type": "integer", "minimum": 0},
        "detail": {"type": "string", "maxLength": 128},
    },
    "additionalProperties": True,
}

_AUDIO_PROGRESS_PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["message_id", "played_samples"],
    "properties": {
        "message_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "generation": {"type": "integer", "minimum": 0},
        "played_samples": {"type": "integer", "minimum": 0},
        "buffer_ms": {"type": "integer", "minimum": 0},
        "sample_rate_hz": {"type": "integer", "enum": [8000, 16000, 24000, 48000]},
        "underruns": {"type": "integer", "minimum": 0},
        "state": {"type": "string", "enum": ["buffering", "playing", "rebuffering", "stopped"]},
    },
    "additionalProperties": True,
}

_AUDIO_CONFIG_PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["prebuf_ms"],
    "properties": {
        "prebuf_ms": {"type": "integer", "enum": [120, 240, 560]},
        "rebuf_ms": {"type": "integer", "minimum": 80, "maximum": 560},
        "short_eos_immediate": {"type": "boolean"},
        "generation": {"type": "integer", "minimum": 0},
        "reason": {"type": "string", "maxLength": 128},
    },
    "additionalProperties": True,
}

_PROACTIVE_NOTICE_PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["notice_id", "category", "title"],
    "properties": {
        "notice_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "job_id": {"type": "string", "maxLength": 128},
        "command_id": {"type": "string", "maxLength": 128},
        "generation": {"type": "integer", "minimum": 0},
        "category": {
            "type": "string",
            "enum": ["reply", "proactive", "approval", "focus", "build"],
        },
        "urgency": {"type": "string", "enum": ["low", "normal", "high", "critical"]},
        "title": {"type": "string", "minLength": 1, "maxLength": 128},
        "summary": {"type": "string", "maxLength": 1024},
        "silent_only": {"type": "boolean"},
        "wake_screen": {"type": "boolean"},
        "badge_count": {"type": "integer", "minimum": 0},
        "source": {"type": "string", "maxLength": 128},
        "reason": {"type": "string", "maxLength": 256},
    },
    "additionalProperties": True,
}

_AVATAR_CUE_PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["emotion", "gesture"],
    "properties": {
        "emotion": {"type": "string", "enum": list(VALID_EMOTIONS)},
        "gesture": {"type": "string", "enum": list(VALID_GESTURES)},
        "intensity": {"type": "number", "minimum": 0.0, "maximum": 1.0},
        "pace": {"type": "string", "enum": list(VALID_PACES)},
        "source": {"type": "string", "enum": ["explicit", "inferred"]},
    },
    "additionalProperties": True,
}


class BbpProtocolError(Exception):
    """BBP-Lite/1.0 协议校验或消息状态错误。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        http_status: int = 400,
        turn_id: str | None = None,
    ) -> None:
        self.code = str(code).strip() or "PROTOCOL_ERROR"
        self.message = sanitize_core_text(message, max_chars=512, fallback=self.code)
        self.retryable = bool(retryable)
        self.http_status = int(http_status)
        self.turn_id = turn_id
        super().__init__(f"[{self.code}] {self.message}")


def _locate_schema_path(filename: str) -> Path | None:
    """从当前文件向上回溯定位 BBP-Lite/1.0 契约文件。"""
    current = Path(__file__).resolve()
    for parent in current.parents:
        candidate = parent / "spec" / "bbp-lite" / "v1" / filename
        if candidate.is_file():
            return candidate
    return None


@lru_cache(maxsize=1)
def get_bbp_envelope_validator() -> Draft202012Validator:
    """加载并预编译核心 16 原语 Draft 2020-12 JSON Schema 校验器。"""
    schema_path = _locate_schema_path("envelope.schema.json")
    if schema_path is None:
        fallback_schema: dict[str, Any] = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["version", "type", "id", "ts", "seq", "payload"],
            "properties": {
                "version": {"const": BBP_LITE_VERSION},
                "type": {"type": "string", "enum": list(BBP_PRIMITIVE_TYPES)},
                "id": {"type": "string", "pattern": r"^[A-Za-z0-9_-]{1,64}$"},
                "ts": {"type": "integer", "minimum": 0},
                "seq": {"type": "integer", "minimum": 0},
                "payload": {"type": "object"},
            },
            "additionalProperties": True,
        }
        return Draft202012Validator(fallback_schema)

    schema_data = json.loads(schema_path.read_text(encoding="utf-8"))
    return Draft202012Validator(schema_data)


@lru_cache(maxsize=1)
def get_bbp_extension_validator() -> Draft202012Validator:
    """加载并预编译富终端自主扩展原语（含 avatar.cue）Draft 2020-12 校验器。"""
    schema_path = _locate_schema_path("extensions.schema.json")
    if schema_path is None:
        schema_data: dict[str, Any] = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["version", "type", "id", "ts", "seq", "payload"],
            "properties": {
                "version": {"const": BBP_LITE_VERSION},
                "type": {"type": "string", "enum": list(BBP_EXTENSION_TYPES)},
                "id": {"type": "string", "pattern": r"^[A-Za-z0-9_-]{1,64}$"},
                "ts": {"type": "integer", "minimum": 0},
                "seq": {"type": "integer", "minimum": 0},
                "payload": {"type": "object"},
            },
            "$defs": {
                "avatarCuePayload": dict(_AVATAR_CUE_PAYLOAD_SCHEMA),
                "approvalRevokePayload": dict(_APPROVAL_REVOKE_PAYLOAD_SCHEMA),
                "approvalResultPayload": dict(_APPROVAL_RESULT_PAYLOAD_SCHEMA),
                "audioPlayedPayload": dict(_AUDIO_PLAYED_PAYLOAD_SCHEMA),
                "audioProgressPayload": dict(_AUDIO_PROGRESS_PAYLOAD_SCHEMA),
                "audioConfigPayload": dict(_AUDIO_CONFIG_PAYLOAD_SCHEMA),
                "proactiveNoticePayload": dict(_PROACTIVE_NOTICE_PAYLOAD_SCHEMA),
            },
            "allOf": [
                {
                    "if": {"properties": {"type": {"const": "avatar.cue"}}},
                    "then": {
                        "properties": {"payload": {"$ref": "#/$defs/avatarCuePayload"}},
                    },
                },
                {
                    "if": {"properties": {"type": {"const": "approval.revoke"}}},
                    "then": {
                        "properties": {"payload": {"$ref": "#/$defs/approvalRevokePayload"}},
                    },
                },
                {
                    "if": {"properties": {"type": {"const": "approval.result"}}},
                    "then": {
                        "properties": {"payload": {"$ref": "#/$defs/approvalResultPayload"}},
                    },
                },
                {
                    "if": {"properties": {"type": {"const": "audio.played"}}},
                    "then": {
                        "properties": {"payload": {"$ref": "#/$defs/audioPlayedPayload"}},
                    },
                },
                {
                    "if": {"properties": {"type": {"const": "audio.progress"}}},
                    "then": {
                        "properties": {"payload": {"$ref": "#/$defs/audioProgressPayload"}},
                    },
                },
                {
                    "if": {"properties": {"type": {"const": "audio.config"}}},
                    "then": {
                        "properties": {"payload": {"$ref": "#/$defs/audioConfigPayload"}},
                    },
                },
                {
                    "if": {"properties": {"type": {"const": "proactive.notice"}}},
                    "then": {
                        "properties": {"payload": {"$ref": "#/$defs/proactiveNoticePayload"}},
                    },
                },
            ],
            "additionalProperties": True,
        }
        return Draft202012Validator(schema_data)

    schema_data = json.loads(schema_path.read_text(encoding="utf-8"))
    type_enum = schema_data.setdefault("properties", {}).setdefault("type", {}).setdefault(
        "enum", []
    )
    for ext_type in BBP_EXTENSION_TYPES:
        if ext_type not in type_enum:
            type_enum.append(ext_type)
    defs = schema_data.setdefault("$defs", {})
    extra_defs = {
        "avatarCuePayload": ("avatar.cue", _AVATAR_CUE_PAYLOAD_SCHEMA),
        "approvalRevokePayload": ("approval.revoke", _APPROVAL_REVOKE_PAYLOAD_SCHEMA),
        "approvalResultPayload": ("approval.result", _APPROVAL_RESULT_PAYLOAD_SCHEMA),
        "audioPlayedPayload": ("audio.played", _AUDIO_PLAYED_PAYLOAD_SCHEMA),
        "audioProgressPayload": ("audio.progress", _AUDIO_PROGRESS_PAYLOAD_SCHEMA),
        "audioConfigPayload": ("audio.config", _AUDIO_CONFIG_PAYLOAD_SCHEMA),
        "proactiveNoticePayload": ("proactive.notice", _PROACTIVE_NOTICE_PAYLOAD_SCHEMA),
    }
    all_of = schema_data.setdefault("allOf", [])
    for def_name, (ext_msg_type, ext_schema) in extra_defs.items():
        if def_name not in defs:
            defs[def_name] = dict(ext_schema)
        has_branch = any(
            isinstance(branch, Mapping)
            and isinstance(branch.get("if"), Mapping)
            and isinstance(branch["if"].get("properties"), Mapping)
            and isinstance(branch["if"]["properties"].get("type"), Mapping)
            and branch["if"]["properties"]["type"].get("const") == ext_msg_type
            for branch in all_of
        )
        if not has_branch:
            all_of.append(
                {
                    "if": {"properties": {"type": {"const": ext_msg_type}}},
                    "then": {
                        "properties": {"payload": {"$ref": f"#/$defs/{def_name}"}},
                    },
                }
            )
    return Draft202012Validator(schema_data)


def validate_utf8_byte_limits(msg_type: str, payload: Mapping[str, Any]) -> None:
    """执行终端缓冲区敏感字段的运行时 UTF-8 字节上限硬校验。"""
    if msg_type == "device.manifest":
        guide = payload.get("guide")
        if isinstance(guide, str):
            byte_len = len(guide.encode("utf-8"))
            if byte_len > MAX_GUIDE_UTF8_BYTES:
                raise BbpProtocolError(
                    "GUIDE_UTF8_BYTES_EXCEEDED",
                    f"device.manifest.guide 超出 {MAX_GUIDE_UTF8_BYTES} UTF-8 字节上限: "
                    f"实际 {byte_len} 字节",
                )
        return

    if msg_type == "ui.card":
        actions = payload.get("actions")
        if isinstance(actions, list):
            for idx, item in enumerate(actions):
                if isinstance(item, Mapping):
                    label = item.get("label")
                    if isinstance(label, str):
                        byte_len = len(label.encode("utf-8"))
                        if byte_len > MAX_LABEL_OR_OPTION_UTF8_BYTES:
                            raise BbpProtocolError(
                                "CARD_LABEL_UTF8_BYTES_EXCEEDED",
                                f"ui.card.actions[{idx}].label 超出 "
                                f"{MAX_LABEL_OR_OPTION_UTF8_BYTES} UTF-8 字节上限: "
                                f"实际 {byte_len} 字节",
                            )
        return

    if msg_type == "approval.request":
        options = payload.get("options")
        if isinstance(options, list):
            for idx, opt in enumerate(options):
                if isinstance(opt, str):
                    byte_len = len(opt.encode("utf-8"))
                    if byte_len > MAX_LABEL_OR_OPTION_UTF8_BYTES:
                        raise BbpProtocolError(
                            "APPROVAL_OPTION_UTF8_BYTES_EXCEEDED",
                            f"approval.request.options[{idx}] 超出 "
                            f"{MAX_LABEL_OR_OPTION_UTF8_BYTES} UTF-8 字节上限: "
                            f"实际 {byte_len} 字节",
                        )


def validate_bbp_envelope(raw_obj: Any, *, lang: str = "zh-CN") -> dict[str, Any]:
    """校验入站 JSON 对象是否符合 BBP-Lite/1.0 契约与运行时 UTF-8 字节预算。"""
    if not isinstance(raw_obj, dict):
        raise BbpProtocolError(
            "INVALID_ENVELOPE",
            t("device.error.invalid_envelope_type", lang=lang),
        )

    raw_type = raw_obj.get("type")
    validator = (
        get_bbp_extension_validator()
        if isinstance(raw_type, str) and raw_type in BBP_EXTENSION_TYPES
        else get_bbp_envelope_validator()
    )
    errors = sorted(validator.iter_errors(raw_obj), key=lambda err: list(err.absolute_path))
    if errors:
        first = errors[0]
        path_str = ".".join(str(part) for part in first.absolute_path) or "<root>"
        raise BbpProtocolError(
            "INVALID_ENVELOPE",
            t(
                "device.error.invalid_envelope_field",
                lang=lang,
                path=path_str,
                detail=first.message,
            ),
        )

    msg_type = str(raw_obj["type"])
    payload = raw_obj["payload"]
    validate_utf8_byte_limits(msg_type, payload)
    return raw_obj


def build_bbp_envelope(
    msg_type: str,
    payload: Mapping[str, Any],
    *,
    seq: int,
    msg_id: str | None = None,
    ts_ms: int | None = None,
    validate_schema: bool = True,
) -> dict[str, Any]:
    """构建标准 BBP-Lite/1.0 下行控制信封。"""
    envelope: dict[str, Any] = {
        "version": BBP_LITE_VERSION,
        "type": msg_type,
        "id": msg_id or f"hub-{uuid.uuid4().hex[:12]}",
        "ts": int(time.time() * 1000) if ts_ms is None else int(ts_ms),
        "seq": max(0, int(seq)),
        "payload": dict(payload),
    }
    if validate_schema:
        validate_bbp_envelope(envelope)
    return envelope


def build_bbp_error_frame(
    code: str,
    message: str,
    *,
    seq: int = 0,
    retryable: bool = False,
    ref_id: str | None = None,
    turn_id: str | None = None,
) -> dict[str, Any]:
    """构造脱敏的 BBP-Lite 错误通知帧（用于异常、校验失败与拒绝场景）。"""
    safe_code = str(code).strip() or "PROTOCOL_ERROR"
    safe_msg = sanitize_core_text(message, max_chars=512, fallback=safe_code)
    payload: dict[str, Any] = {
        "ok": False,
        "code": safe_code,
        "message": safe_msg,
        "retryable": bool(retryable),
    }
    if ref_id:
        payload["ref_id"] = ref_id
    if turn_id:
        payload["turn_id"] = turn_id
    return {
        "version": BBP_LITE_VERSION,
        "type": "error",
        "id": f"err-{uuid.uuid4().hex[:12]}",
        "ts": int(time.time() * 1000),
        "seq": max(0, int(seq)),
        "payload": payload,
    }


__all__ = [
    "BBP_EXTENSION_TYPES",
    "BBP_LITE_VERSION",
    "BBP_PRIMITIVE_TYPES",
    "BbpProtocolError",
    "MAX_GUIDE_UTF8_BYTES",
    "MAX_LABEL_OR_OPTION_UTF8_BYTES",
    "build_bbp_envelope",
    "build_bbp_error_frame",
    "get_bbp_envelope_validator",
    "get_bbp_extension_validator",
    "validate_bbp_envelope",
    "validate_utf8_byte_limits",
]
