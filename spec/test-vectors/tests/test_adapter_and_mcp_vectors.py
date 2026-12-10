"""Adapter-ABI/1.0 与 MCP-Physical/1.0 正反例向量及物理安全红线测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, ValidationError

SPEC_DIR = Path(__file__).resolve().parents[2]
ABI_DIR = SPEC_DIR / "adapter-abi" / "v1"
MCP_DIR = SPEC_DIR / "mcp-physical" / "v1"


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_adapter_abi_manifests_interfaces_events_and_errors() -> None:
    vec = _load_json(SPEC_DIR / "test-vectors" / "vectors" / "adapter_abi_cases.json")

    manifest_v = Draft202012Validator(_load_json(ABI_DIR / "manifest.schema.json"))
    for manifest in vec["valid_manifests"]:
        manifest_v.validate(manifest)
    for bad in vec["invalid_manifests"]:
        with pytest.raises(ValidationError):
            manifest_v.validate(bad["data"])

    iface_schema = _load_json(ABI_DIR / "interface.schema.json")
    def_mapping = {
        "health_status": "healthStatus",
        "turn_context": "turnContext",
        "dispatch_ack": "dispatchAck",
        "cancel_ack": "cancelAck",
        "approval_decision": "approvalDecisionInput",
        "approval_ack": "approvalAck",
        "voice_session": "voiceSessionInput",
        "voice_stream_handle": "voiceStreamHandle",
    }
    for key, def_name in def_mapping.items():
        sub = {
            "$schema": iface_schema["$schema"],
            "$defs": iface_schema["$defs"],
            "$ref": f"#/$defs/{def_name}",
        }
        Draft202012Validator(sub).validate(vec["interface_cases"][key])

    err_schema = _load_json(ABI_DIR / "errors.schema.json")
    assert len(vec["error_codes"]) == 13
    assert set(vec["error_codes"]) == set(err_schema["properties"]["code"]["enum"])
    err_v = Draft202012Validator(err_schema)
    for code in vec["error_codes"]:
        err_v.validate(
            {
                "code": code,
                "message": f"模拟错误 {code}",
                "retryable": False,
                "retry_after_ms": None,
                "upstream_status": None,
            }
        )

    events_schema = _load_json(ABI_DIR / "events.schema.json")
    events_v = Draft202012Validator(events_schema)
    seen_event_types: set[str] = set()
    for evt in vec["valid_events"]:
        events_v.validate(evt)
        seen_event_types.add(evt["event_type"])
    expected_event_types = set(events_schema["properties"]["event_type"]["enum"])
    assert seen_event_types == expected_event_types
    assert len(seen_event_types) == 8


def test_mcp_physical_tools_and_safety_rejections() -> None:
    vec = _load_json(SPEC_DIR / "test-vectors" / "vectors" / "mcp_physical_cases.json")
    tools_by_name = {t["name"]: t for t in _load_json(MCP_DIR / "tools.json")["tools"]}

    for case in vec["valid_tool_cases"]:
        name = case["tool"]
        in_schema = _load_json(MCP_DIR / "schemas" / f"{name}.input.schema.json")
        out_schema = _load_json(MCP_DIR / "schemas" / f"{name}.output.schema.json")
        Draft202012Validator(in_schema).validate(case["input"])
        Draft202012Validator(out_schema).validate(case["output"])
        Draft202012Validator(tools_by_name[name]["inputSchema"]).validate(case["input"])
        Draft202012Validator(tools_by_name[name]["outputSchema"]).validate(case["output"])

    neg = vec["negative_cases"]
    # 1. botbod_speak 严禁出现 open_mic 字段
    speak_in = _load_json(MCP_DIR / "schemas" / "botbod_speak.input.schema.json")
    with pytest.raises(ValidationError):
        Draft202012Validator(speak_in).validate(neg["botbod_speak_with_open_mic"])

    # 2. botbod_capture_snapshot 未亮指示灯必须拒绝
    snap_out = _load_json(MCP_DIR / "schemas" / "botbod_capture_snapshot.output.schema.json")
    with pytest.raises(ValidationError):
        Draft202012Validator(snap_out).validate(neg["botbod_capture_without_led"])

    # 3. botbod_ask_approval 合法出参及四类矛盾载荷拒绝验证（独立 Schema 与 tools.json 双重校验）
    appr_out = _load_json(MCP_DIR / "schemas" / "botbod_ask_approval.output.schema.json")
    appr_v = Draft202012Validator(appr_out)
    appr_tools_v = Draft202012Validator(tools_by_name["botbod_ask_approval"]["outputSchema"])
    for ok_out in vec["valid_approval_outputs"]:
        appr_v.validate(ok_out)
        appr_tools_v.validate(ok_out)

    for bad_key in (
        "botbod_ask_approval_contradictory_fail_closed",
        "botbod_ask_approval_false_with_approve_decision",
        "botbod_ask_approval_timeout_without_fail_closed",
        "botbod_ask_approval_approve_with_timeout_source",
    ):
        with pytest.raises(ValidationError):
            appr_v.validate(neg[bad_key])
        with pytest.raises(ValidationError):
            appr_tools_v.validate(neg[bad_key])

    # 4. DND 与传感器越界错误模型校验
    err_v = Draft202012Validator(_load_json(MCP_DIR / "error.schema.json"))
    err_v.validate(neg["dnd_rejected_error"])
    err_v.validate(neg["sensor_unsupported_error"])
