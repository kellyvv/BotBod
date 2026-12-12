"""BotBod 远端物理 MCP 协议契约加载、JSON Schema 校验与禁区防绕过模块。"""

from __future__ import annotations

import copy
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, ValidationError

from botbod_hub.core.emotion import VALID_EMOTIONS, VALID_GESTURES

# 冻结的工具 -> OAuth 2.1 最小所需作用域映射表
TOOL_REQUIRED_SCOPE: dict[str, str] = {
    "botbod_list_devices": "physical:read",
    "botbod_read_sensors": "physical:read",
    "botbod_speak": "physical:speak",
    "botbod_show_card": "physical:ui",
    "botbod_ask_approval": "physical:approve",
    "botbod_capture_snapshot": "physical:camera",
}

# 需要绑定物理设备的工具集合
DEVICE_TARGETED_TOOLS: frozenset[str] = frozenset(
    {
        "botbod_speak",
        "botbod_show_card",
        "botbod_ask_approval",
        "botbod_capture_snapshot",
        "botbod_read_sensors",
    }
)

# 允许缺省 node_id 自动解析默认在线设备的工具集合
OPTIONAL_NODE_TOOLS: frozenset[str] = frozenset(
    {
        "botbod_speak",
        "botbod_show_card",
        "botbod_ask_approval",
    }
)

# 绝对禁止出现的远程静默开麦参数键名集合
FORBIDDEN_MIC_PARAM_KEYS: frozenset[str] = frozenset(
    {
        "open_mic",
        "listen_after",
        "enable_mic",
        "auto_listen",
        "bypass_mic_gate",
        "remote_mic",
        "start_mic",
        "activate_mic",
        "mic_open",
    }
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_REQUIRED_PROP_RE = re.compile(r"'([^']+)' is a required property")
_ADDITIONAL_PROP_RE = re.compile(r"\(([^)]+) (?:was|were) unexpected\)")


@dataclass(frozen=True)
class McpToolContract:
    """单个物理工具的冻结契约与预编译校验器。"""

    name: str
    title: str
    description: str
    required_scope: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    annotations: dict[str, Any]
    input_validator: Draft202012Validator
    output_validator: Draft202012Validator


@dataclass(frozen=True)
class McpContractRegistry:
    """MCP-Physical/1.0 全量工具契约与错误 Schema 集合。"""

    tools: dict[str, McpToolContract]
    error_schema: dict[str, Any]
    error_validator: Draft202012Validator
    allowed_error_codes: frozenset[str]


def _resolve_spec_dir() -> Path:
    """定位 spec/mcp-physical/v1 规范目录，支持环境变量覆盖。"""
    env_dir = os.environ.get("BOTBOD_MCP_SPEC_DIR", "").strip()
    if env_dir:
        candidate = Path(env_dir)
        if (candidate / "tools.json").is_file() and (candidate / "error.schema.json").is_file():
            return candidate

    here = Path(__file__).resolve()
    for parent in (here, *here.parents):
        candidate = parent / "spec" / "mcp-physical" / "v1"
        if (candidate / "tools.json").is_file() and (candidate / "error.schema.json").is_file():
            return candidate

    cwd = Path.cwd().resolve()
    for parent in (cwd, *cwd.parents):
        candidate = parent / "spec" / "mcp-physical" / "v1"
        if (candidate / "tools.json").is_file() and (candidate / "error.schema.json").is_file():
            return candidate

    raise FileNotFoundError("未找到 spec/mcp-physical/v1/tools.json 与 error.schema.json")


_SPEAK_CUE_DESCRIPTION_SUFFIX = (
    " Pass emotion "
    f"({'/'.join(VALID_EMOTIONS)}) "
    "and gesture "
    f"({'/'.join(VALID_GESTURES)}) "
    "to trigger matching micro-expressions and motions; "
    "if omitted, the Hub infers them automatically from the text."
)


def _augment_botbod_speak_contract(
    description: str,
    input_schema: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """为 botbod_speak 向后兼容补充可选情绪与手势参数契约，不破坏既有必填项与安全约束。"""
    augmented_schema = copy.deepcopy(input_schema)
    props = augmented_schema.setdefault("properties", {})
    if "emotion" not in props:
        props["emotion"] = {
            "type": ["string", "null"],
            "minLength": 1,
            "maxLength": 32,
            "description": (
                "Optional spoken emotion cue. Recommended values: "
                + "/".join(VALID_EMOTIONS)
                + " (supports common aliases; leave empty or pass 'auto' for automatic inference)."
            ),
        }
    if "gesture" not in props:
        props["gesture"] = {
            "type": ["string", "null"],
            "minLength": 1,
            "maxLength": 32,
            "description": (
                "Optional spoken gesture cue. Recommended values: "
                + "/".join(VALID_GESTURES)
                + " (defaults automatically based on emotion when omitted)."
            ),
        }
    augmented_desc = (
        description
        if "emotion" in description and "gesture" in description
        else f"{description}{_SPEAK_CUE_DESCRIPTION_SUFFIX}"
    )
    return augmented_desc, augmented_schema


@lru_cache(maxsize=1)
def load_mcp_contracts() -> McpContractRegistry:
    """加载并预编译 MCP-Physical/1.0 全部 6 个工具契约与统一错误 Schema。"""
    spec_dir = _resolve_spec_dir()
    tools_raw = json.loads((spec_dir / "tools.json").read_text(encoding="utf-8"))
    error_schema = json.loads((spec_dir / "error.schema.json").read_text(encoding="utf-8"))

    Draft202012Validator.check_schema(error_schema)
    error_validator = Draft202012Validator(error_schema)
    allowed_codes = frozenset(error_schema["properties"]["code"]["enum"])

    contracts: dict[str, McpToolContract] = {}
    for entry in tools_raw["tools"]:
        name = str(entry["name"])
        description = str(entry.get("description") or "")
        input_schema = copy.deepcopy(dict(entry["inputSchema"]))
        output_schema = copy.deepcopy(dict(entry["outputSchema"]))
        if name == "botbod_speak":
            description, input_schema = _augment_botbod_speak_contract(description, input_schema)
        Draft202012Validator.check_schema(input_schema)
        Draft202012Validator.check_schema(output_schema)
        contracts[name] = McpToolContract(
            name=name,
            title=str(entry.get("title") or name),
            description=description,
            required_scope=TOOL_REQUIRED_SCOPE[name],
            input_schema=input_schema,
            output_schema=output_schema,
            annotations=dict(entry.get("annotations") or {}),
            input_validator=Draft202012Validator(input_schema),
            output_validator=Draft202012Validator(output_schema),
        )

    return McpContractRegistry(
        tools=contracts,
        error_schema=error_schema,
        error_validator=error_validator,
        allowed_error_codes=allowed_codes,
    )


def find_forbidden_mic_key(value: Any, *, _depth: int = 0) -> str | None:
    """递归扫描任意嵌套请求参数，检出并返回禁止的远程开麦键名。"""
    if _depth > 32:
        return "<depth_limit>"
    if isinstance(value, Mapping):
        for raw_key, item in value.items():
            key_str = str(raw_key).strip()
            if key_str.lower() in FORBIDDEN_MIC_PARAM_KEYS:
                return key_str
            nested = find_forbidden_mic_key(item, _depth=_depth + 1)
            if nested is not None:
                return nested
    elif isinstance(value, (list, tuple)):
        for item in value:
            nested = find_forbidden_mic_key(item, _depth=_depth + 1)
            if nested is not None:
                return nested
    return None


def build_mcp_error_payload(
    *,
    code: str,
    message: str,
    fail_closed: bool = True,
    retryable: bool = False,
    node_id: str | None = None,
    audit_entry_hash: str | None = None,
) -> dict[str, Any]:
    """构造并严格校验对齐 error.schema.json 的标准化错误字典。"""
    contracts = load_mcp_contracts()
    resolved_code = code if code in contracts.allowed_error_codes else "FAIL_CLOSED_INTERNAL_ERROR"

    clean_msg = (message or "").replace("\x00", "").strip() or resolved_code
    if len(clean_msg) > 512:
        clean_msg = clean_msg[:509] + "..."

    payload: dict[str, Any] = {
        "code": resolved_code,
        "message": clean_msg,
        "fail_closed": bool(fail_closed),
        "retryable": bool(retryable),
    }
    if isinstance(node_id, str) and node_id.strip():
        payload["node_id"] = node_id.strip()[:128]
    if isinstance(audit_entry_hash, str) and _SHA256_HEX_RE.fullmatch(audit_entry_hash):
        payload["audit_entry_hash"] = audit_entry_hash

    contracts.error_validator.validate(payload)
    return payload


def _extract_validation_error_field(err: ValidationError) -> str | None:
    """从 jsonschema ValidationError 中提取最贴近调用方的违规字段名。"""
    if err.validator == "required":
        matched = _REQUIRED_PROP_RE.search(err.message)
        if matched:
            return matched.group(1)
    if err.validator == "additionalProperties":
        matched = _ADDITIONAL_PROP_RE.search(err.message)
        if matched:
            return matched.group(1).strip("'\" ")
    if err.path:
        return ".".join(str(part) for part in err.path)
    return None


def validate_tool_input_or_error(
    tool_name: str,
    arguments: Any,
    *,
    node_id: str | None = None,
) -> dict[str, Any] | None:
    """用 Draft202012Validator 校验原始入参字典，失败时返回标准错误体，通过返回 None。"""
    if not isinstance(arguments, Mapping):
        return build_mcp_error_payload(
            code="POLICY_BLOCKED",
            message="工具参数必须为 JSON 对象",
            fail_closed=True,
            retryable=False,
            node_id=node_id,
        )

    args_dict = dict(arguments)
    forbidden_mic = find_forbidden_mic_key(args_dict)
    if forbidden_mic is not None:
        raw_node = args_dict.get("node_id")
        return build_mcp_error_payload(
            code="MIC_REMOTE_ACTIVATION_FORBIDDEN",
            message=f"严禁远程静默开麦：检测到禁止参数字段 {forbidden_mic}",
            fail_closed=True,
            retryable=False,
            node_id=node_id or (raw_node if isinstance(raw_node, str) else None),
        )

    contracts = load_mcp_contracts()
    spec = contracts.tools.get(tool_name)
    if spec is None:
        return build_mcp_error_payload(
            code="POLICY_BLOCKED",
            message=f"未知物理工具: {tool_name}",
            fail_closed=True,
            retryable=False,
            node_id=node_id,
        )

    raw_node_val = args_dict.get("node_id")
    if isinstance(raw_node_val, str) and not raw_node_val.strip():
        return build_mcp_error_payload(
            code="POLICY_BLOCKED",
            message=f"工具 {tool_name} 入参不符合契约: 字段 node_id 不能为空白字符串",
            fail_closed=True,
            retryable=False,
            node_id=node_id,
        )

    errors = sorted(
        spec.input_validator.iter_errors(args_dict),
        key=lambda item: (list(str(p) for p in item.path), item.message),
    )
    if not errors:
        return None

    details: list[str] = []
    for err in errors[:3]:
        field_name = _extract_validation_error_field(err)
        if field_name:
            details.append(f"字段 {field_name} 校验失败: {err.message}")
        else:
            details.append(err.message)

    raw_node = args_dict.get("node_id")
    effective_node = node_id or (
        raw_node if isinstance(raw_node, str) and raw_node.strip() else None
    )
    return build_mcp_error_payload(
        code="POLICY_BLOCKED",
        message=f"工具 {tool_name} 入参不符合契约: {'; '.join(details)}",
        fail_closed=True,
        retryable=False,
        node_id=effective_node,
    )


def validate_tool_output(tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
    """严格校验工具正常返回值是否符合对应的 outputSchema。"""
    contracts = load_mcp_contracts()
    spec = contracts.tools[tool_name]
    spec.output_validator.validate(payload)
    return payload


__all__ = [
    "DEVICE_TARGETED_TOOLS",
    "FORBIDDEN_MIC_PARAM_KEYS",
    "McpContractRegistry",
    "McpToolContract",
    "OPTIONAL_NODE_TOOLS",
    "TOOL_REQUIRED_SCOPE",
    "build_mcp_error_payload",
    "find_forbidden_mic_key",
    "load_mcp_contracts",
    "validate_tool_input_or_error",
    "validate_tool_output",
]
