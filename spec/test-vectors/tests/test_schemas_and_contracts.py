"""全仓 JSON Schema 合法性、$id 唯一性与 MCP 工具定义对齐校验测试。"""

from __future__ import annotations

import json
from pathlib import Path

from jsonschema import Draft202012Validator
from mcp.types import Tool

SPEC_DIR = Path(__file__).resolve().parents[2]


def test_all_schemas_valid_draft202012_and_unique_ids() -> None:
    schema_files = sorted(SPEC_DIR.rglob("*.schema.json"))
    assert len(schema_files) >= 22

    seen_ids: dict[str, Path] = {}
    for path in schema_files:
        schema = json.loads(path.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
        schema_id = schema.get("$id")
        assert isinstance(schema_id, str) and schema_id.startswith("https://botbod.dev/spec/"), (
            f"Schema 缺少合规 $id: {path}"
        )
        assert schema_id not in seen_ids, (
            f"存在重复 $id {schema_id}: {path} 与 {seen_ids[schema_id]}"
        )
        seen_ids[schema_id] = path


def test_mcp_tools_json_validates_with_official_sdk_and_matches_schemas() -> None:
    mcp_dir = SPEC_DIR / "mcp-physical" / "v1"
    tools_doc = json.loads((mcp_dir / "tools.json").read_text(encoding="utf-8"))
    tools_list = tools_doc["tools"]
    assert len(tools_list) == 6

    expected_names = {
        "botbod_list_devices",
        "botbod_speak",
        "botbod_show_card",
        "botbod_ask_approval",
        "botbod_capture_snapshot",
        "botbod_read_sensors",
    }
    actual_names = {item["name"] for item in tools_list}
    assert actual_names == expected_names

    for item in tools_list:
        parsed = Tool.model_validate(item)
        assert parsed.name == item["name"]
        in_schema = json.loads(
            (mcp_dir / "schemas" / f"{parsed.name}.input.schema.json").read_text(encoding="utf-8")
        )
        out_schema = json.loads(
            (mcp_dir / "schemas" / f"{parsed.name}.output.schema.json").read_text(encoding="utf-8")
        )
        for s in (in_schema, out_schema):
            s.pop("$schema", None)
            s.pop("$id", None)
        assert parsed.input_schema == in_schema
        assert parsed.output_schema == out_schema


def test_adapter_events_error_envelope_matches_errors_schema() -> None:
    adapter_dir = SPEC_DIR / "adapter-abi" / "v1"
    events_schema = json.loads((adapter_dir / "events.schema.json").read_text(encoding="utf-8"))
    errors_schema = json.loads((adapter_dir / "errors.schema.json").read_text(encoding="utf-8"))

    embedded_err = events_schema["$defs"]["errorEnvelope"]
    assert embedded_err["required"] == errors_schema["required"]
    assert (
        embedded_err["properties"]["code"]["enum"]
        == errors_schema["properties"]["code"]["enum"]
    )
    assert embedded_err["additionalProperties"] is False
