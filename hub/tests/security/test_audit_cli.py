"""离线审计 CLI 子命令退出码（0 / 1 / 2）与全类篡改检测单元测试。"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

from botbod_hub.security import AuditLedger


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "botbod_hub.audit_cli", *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_cli_verify_valid_dual_state_returns_0(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "ledger.jsonl"
    db_path = tmp_path / "ledger.sqlite3"
    ledger = AuditLedger(jsonl_path, db_path)
    for i in range(3):
        ledger.append(
            command="botbod_speak",
            params={"step": i},
            layer1="allow",
            layer2="allow",
            final="allow",
            reason="正常操作",
        )

    proc = _run_cli(
        "verify", "--ledger", str(jsonl_path), "--db", str(db_path), "--format", "json"
    )
    assert proc.returncode == 0
    payload = json.loads(proc.stdout)
    assert payload["passed"] is True
    assert payload["ok"] is True
    assert payload["db_checked"] is True
    assert payload["row_count"] == 3
    assert payload["reason"] == "ok"


def test_cli_verify_empty_and_whitespace_files_return_1(tmp_path: Path) -> None:
    empty_file = tmp_path / "empty.jsonl"
    empty_file.write_bytes(b"")
    proc_empty = _run_cli("verify", "--ledger", str(empty_file), "--format", "json")
    assert proc_empty.returncode == 1
    assert json.loads(proc_empty.stdout)["reason"] == "empty_ledger"

    ws_file = tmp_path / "ws.jsonl"
    ws_file.write_text("   \n\t\n", encoding="utf-8")
    proc_ws = _run_cli("verify", "--ledger", str(ws_file), "--format", "json")
    assert proc_ws.returncode == 1
    assert json.loads(proc_ws.stdout)["reason"] == "empty_ledger"


def test_cli_verify_detects_truncation_tamper_and_sqlite_mismatch(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "ledger.jsonl"
    db_path = tmp_path / "ledger.sqlite3"
    ledger = AuditLedger(jsonl_path, db_path)
    for i in range(3):
        ledger.append(
            command="botbod_speak",
            params={"step": i},
            layer1="allow",
            layer2="allow",
            final="allow",
            reason=f"第{i}条记录",
        )

    # 1. 半行 JSON 截断
    truncated = tmp_path / "truncated.jsonl"
    raw = jsonl_path.read_bytes()
    truncated.write_bytes(raw[:-15])
    res_trunc = _run_cli("verify", "--ledger", str(truncated), "--format", "json")
    assert res_trunc.returncode == 1
    assert json.loads(res_trunc.stdout)["reason"] == "malformed_row"

    # 2. 尾部多字节 UTF-8 半字符截断
    utf8_bad = tmp_path / "utf8_bad.jsonl"
    utf8_bad.write_bytes(raw + b'{"ts":"2026","reason":"\xe4\xb8')
    res_utf8 = _run_cli("verify", "--ledger", str(utf8_bad), "--format", "json")
    assert res_utf8.returncode == 1
    assert json.loads(res_utf8.stdout)["reason"] == "malformed_row"

    # 3. 修改中间行
    lines = jsonl_path.read_text(encoding="utf-8").splitlines()
    tampered = tmp_path / "tampered.jsonl"
    row2 = json.loads(lines[1])
    row2["reason"] = "被篡改"
    tampered.write_text("\n".join([lines[0], json.dumps(row2), lines[2]]) + "\n", encoding="utf-8")
    res_tamper = _run_cli("verify", "--ledger", str(tampered), "--format", "json")
    assert res_tamper.returncode == 1
    assert json.loads(res_tamper.stdout)["reason"] == "hash_mismatch"

    # 4. SQLite 记录被删除或修改
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("DELETE FROM audit_entries WHERE seq = 2;")
        conn.commit()
    finally:
        conn.close()
    res_db = _run_cli(
        "verify", "--ledger", str(jsonl_path), "--db", str(db_path), "--format", "json"
    )
    assert res_db.returncode == 1
    assert json.loads(res_db.stdout)["reason"] == "sqlite_mismatch"


def test_cli_verify_detects_unredacted_secrets_in_ledger(
    tmp_path: Path, legacy_test_token: str
) -> None:
    # 构造哈希本身合法但包含未脱敏 data_b64 或明文令牌的恶意账本行
    from botbod_hub.security import GENESIS_HASH, compute_row_hash

    bad_b64_ledger = tmp_path / "bad_b64.jsonl"
    body1 = {
        "ts": "2026-12-03T22:00:00+00:00",
        "command": "botbod_capture_snapshot",
        "params_summary": {"data_b64": "YWJjZA=="},
        "layer1": "allow",
        "layer2": "allow",
        "final": "allow",
        "reason": "未脱敏原图",
        "prev_hash": GENESIS_HASH,
    }
    row1 = {**body1, "hash": compute_row_hash(GENESIS_HASH, body1)}
    bad_b64_ledger.write_text(json.dumps(row1, ensure_ascii=False) + "\n", encoding="utf-8")
    res_b64 = _run_cli("verify", "--ledger", str(bad_b64_ledger), "--format", "json")
    assert res_b64.returncode == 1
    assert json.loads(res_b64.stdout)["reason"] == "unredacted_secret"

    bad_tok_ledger = tmp_path / "bad_tok.jsonl"
    body2 = {
        "ts": "2026-12-03T22:00:00+00:00",
        "command": "botbod_speak",
        "params_summary": {"node_id": "n1"},
        "layer1": "allow",
        "layer2": "allow",
        "final": "allow",
        "reason": f"泄露 {legacy_test_token}",
        "prev_hash": GENESIS_HASH,
    }
    row2 = {**body2, "hash": compute_row_hash(GENESIS_HASH, body2)}
    bad_tok_ledger.write_text(json.dumps(row2, ensure_ascii=False) + "\n", encoding="utf-8")
    res_tok = _run_cli("verify", "--ledger", str(bad_tok_ledger), "--format", "json")
    assert res_tok.returncode == 1
    assert json.loads(res_tok.stdout)["reason"] == "unredacted_secret"


def test_cli_verify_missing_path_or_bad_args_return_2(tmp_path: Path) -> None:
    missing = _run_cli("verify", "--ledger", str(tmp_path / "not_exist.jsonl"), "--format", "json")
    assert missing.returncode == 2

    dir_err = _run_cli("verify", "--ledger", str(tmp_path), "--format", "json")
    assert dir_err.returncode == 2

    bad_args = _run_cli("verify")
    assert bad_args.returncode == 2
