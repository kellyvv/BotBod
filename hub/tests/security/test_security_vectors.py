"""跨语言确定性测试向量 audit_ledger_chain.json 本地防篡改账本核验。"""

from __future__ import annotations

import base64
import json
from pathlib import Path

from botbod_hub.security import AuditLedger, verify_ledger


def test_audit_ledger_matches_official_vector_byte_for_byte(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[3]
    vector_path = repo_root / "spec" / "test-vectors" / "vectors" / "audit_ledger_chain.json"
    vector_data = json.loads(vector_path.read_text(encoding="utf-8"))
    expected_rows = vector_data["valid_chain"]

    jsonl_path = tmp_path / "vector_replay.jsonl"
    db_path = tmp_path / "vector_replay.sqlite3"
    ledger = AuditLedger(jsonl_path, db_path)

    inputs = [
        (
            "2026-12-03T22:00:00+00:00",
            "botbod_speak",
            {"node_id": "esp32-desk-01", "text": "您好", "auth": "Bearer bbdt_secret_01"},
            "allow",
            "allow",
            "allow",
            "策略与作用域均放行",
        ),
        (
            "2026-12-03T22:00:05+00:00",
            "file.write",
            {
                "path": "/var/lib/botbod/card.txt",
                "data_b64": base64.b64encode(b"botbod-card-payload").decode("ascii"),
            },
            "confirm",
            "allow",
            "confirm",
            "写文件需确认且载体已脱敏摘要",
        ),
        (
            "2026-12-03T22:00:10+00:00",
            "botbod_ask_approval",
            {"action": "send_email", "header": "api_key=demo_key_9988"},
            "confirm",
            "allow",
            "allow",
            "用户实体按键确认放行",
        ),
        (
            "2026-12-03T22:00:20+00:00",
            "botbod_capture_snapshot",
            {
                "node_id": "esp32-desk-01",
                "led_indicator_lit": True,
                "data_b64": base64.b64encode(b"\xff\xd8\xff\xe0SNAPSHOT_BYTES").decode("ascii"),
            },
            "allow",
            "not_evaluated",
            "allow",
            "本地相机已授权且指示灯点亮（通用 data_b64 已脱敏）",
        ),
    ]

    actual_rows: list[dict[str, object]] = []
    for ts, cmd, params, l1, l2, final, reason in inputs:
        entry = ledger.append_record(
            ts=ts,
            command=cmd,
            params=params,
            layer1=l1,
            layer2=l2,
            final=final,
            reason=reason,
        )
        actual_rows.append(entry.to_jsonl_dict())

    assert actual_rows == expected_rows

    # 本地双态（JSONL + SQLite）核验通过
    local_res = verify_ledger(jsonl_path, db_path=db_path)
    assert local_res.passed is True
    assert local_res.row_count == 4
    # 独立文件核验同样通过
    file_only_res = verify_ledger(jsonl_path)
    assert file_only_res.passed is True
    assert file_only_res.row_count == 4


def test_tamper_vectors_fail_at_exact_line(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[3]
    vector_path = repo_root / "spec" / "test-vectors" / "vectors" / "audit_ledger_chain.json"
    vector_data = json.loads(vector_path.read_text(encoding="utf-8"))

    for case_name, case_obj in vector_data["tamper_cases"].items():
        case_file = tmp_path / f"{case_name}.jsonl"
        case_file.write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in case_obj["rows"]) + "\n",
            encoding="utf-8",
        )
        res = verify_ledger(case_file)
        assert res.passed is False
        assert res.exit_code == 1
        assert res.fail_line == case_obj["expected_fail_line"]
        assert res.reason == case_obj["expected_reason"]
