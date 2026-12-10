"""安全错误模型与 error.schema.json 14 项枚举确定性映射测试。"""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema

from botbod_hub.security import (
    INTERNAL_TO_MCP_ERROR_MAP,
    AuditLedgerError,
    InternalSecurityErrorCode,
    McpStandardErrorCode,
    SecurityPolicyError,
)


def test_all_internal_codes_map_to_valid_mcp_error_schema() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    schema_path = repo_root / "spec" / "mcp-physical" / "v1" / "error.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    schema_codes = set(schema["properties"]["code"]["enum"])
    enum_codes = {code.value for code in McpStandardErrorCode}
    assert enum_codes == schema_codes
    assert len(enum_codes) == 14

    mapped_mcp_codes: set[str] = set()
    sample_hash = "a" * 64
    for internal_code in InternalSecurityErrorCode:
        assert internal_code in INTERNAL_TO_MCP_ERROR_MAP
        err = SecurityPolicyError(
            internal_code,
            "超长诊断信息：" + ("详细描述" * 200),
            node_id="esp32-desk-01",
            audit_entry_hash=sample_hash,
        )
        payload = err.to_mcp_error()
        jsonschema.validate(instance=payload, schema=schema)
        assert payload["message"].startswith(f"[{internal_code}] ")
        assert len(payload["message"]) <= 512
        assert payload["fail_closed"] is True
        mapped_mcp_codes.add(payload["code"])

    assert mapped_mcp_codes == schema_codes


def test_audit_ledger_error_defaults() -> None:
    err = AuditLedgerError("SQLite WAL 落盘异常")
    payload = err.to_mcp_error()
    assert payload["code"] == "AUDIT_LEDGER_FAILURE"
    assert payload["fail_closed"] is True
    assert payload["retryable"] is False
    assert payload["message"].startswith("[AUDIT_LEDGER_FAILURE] ")
