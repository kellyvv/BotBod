"""防篡改哈希链审计账本纯自主重算、脱敏与篡改检测校验测试。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

SPEC_DIR = Path(__file__).resolve().parents[2]
GENESIS_HASH = "0" * 64


def _load_vectors() -> dict:
    return json.loads(
        (SPEC_DIR / "test-vectors" / "vectors" / "audit_ledger_chain.json").read_text(
            encoding="utf-8"
        )
    )


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    lines = [json.dumps(row, ensure_ascii=False) for row in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _verify_ledger_jsonl(path: Path) -> tuple[bool, str]:
    """纯标准库防篡改哈希链验证器（与中枢安全账本字节级等价）。"""
    prev = GENESIS_HASH
    count = 0
    for idx, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not raw_line.strip():
            continue
        row = json.loads(raw_line)
        if row.get("prev_hash") != prev:
            return False, f"line {idx}: prev_hash does not match"
        body = {k: v for k, v in row.items() if k != "hash"}
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        expected = hashlib.sha256((prev + canonical).encode("utf-8")).hexdigest()
        if row.get("hash") != expected:
            return False, f"line {idx}: hash mismatch"
        prev = expected
        count += 1
    return True, f"{count} row(s), chain intact"


def test_audit_ledger_chain_recompute_redaction_and_verify(tmp_path: Path) -> None:
    vec = _load_vectors()
    assert vec["genesis_hash"] == GENESIS_HASH == "0" * 64
    rows = vec["valid_chain"]
    assert len(rows) == 4

    # 独立逐行重算校验
    prev = GENESIS_HASH
    for row in rows:
        assert row["prev_hash"] == prev
        body = {k: v for k, v in row.items() if k != "hash"}
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        expected = hashlib.sha256((prev + canonical).encode("utf-8")).hexdigest()
        assert row["hash"] == expected
        prev = row["hash"]

    # 校验脱敏摘要（Bearer、api_key、file.write 以及通用命令 data_b64 原始载荷均不落盘）
    assert rows[0]["params_summary"]["auth"] == "***"
    assert "bbdt_secret_01" not in json.dumps(rows[0])
    assert "data_b64" not in rows[1]["params_summary"]
    assert rows[1]["params_summary"]["data_len"] == len(b"botbod-card-payload")
    assert (
        rows[1]["params_summary"]["data_sha256"]
        == hashlib.sha256(b"botbod-card-payload").hexdigest()
    )
    assert rows[2]["params_summary"]["header"] == "api_key=***"
    assert "demo_key_9988" not in json.dumps(rows[2])
    assert "data_b64" not in rows[3]["params_summary"]
    assert rows[3]["params_summary"]["data_len"] == len(b"\xff\xd8\xff\xe0SNAPSHOT_BYTES")
    assert (
        rows[3]["params_summary"]["data_sha256"]
        == hashlib.sha256(b"\xff\xd8\xff\xe0SNAPSHOT_BYTES").hexdigest()
    )

    ledger_file = tmp_path / "valid_ledger.jsonl"
    _write_jsonl(ledger_file, rows)
    ok, msg = _verify_ledger_jsonl(ledger_file)
    assert ok is True
    assert "4 row(s), chain intact" in msg


def test_audit_ledger_tamper_detection(tmp_path: Path) -> None:
    vec = _load_vectors()
    tamper = vec["tamper_cases"]

    mod_file = tmp_path / "modified.jsonl"
    _write_jsonl(mod_file, tamper["modified_second_row"]["rows"])
    ok1, msg1 = _verify_ledger_jsonl(mod_file)
    assert ok1 is False
    assert f"line {tamper['modified_second_row']['expected_fail_line']}" in msg1
    assert "hash mismatch" in msg1

    del_file = tmp_path / "deleted.jsonl"
    _write_jsonl(del_file, tamper["deleted_second_row"]["rows"])
    ok2, msg2 = _verify_ledger_jsonl(del_file)
    assert ok2 is False
    assert f"line {tamper['deleted_second_row']['expected_fail_line']}" in msg2
    assert "prev_hash does not match" in msg2
