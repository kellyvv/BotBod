"""防篡改双态哈希链审计账本（SQLite WAL + JSONL）与并发/回滚单元测试。"""

from __future__ import annotations

import json
import multiprocessing
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from botbod_hub.security import (
    GENESIS_HASH,
    AuditLedger,
    AuditLedgerError,
    InternalSecurityErrorCode,
    compute_row_hash,
    verify_ledger,
)


def _mp_worker_append(jsonl_str: str, db_str: str, worker_id: int, count: int) -> None:
    ledger = AuditLedger(jsonl_path=jsonl_str, db_path=db_str)
    for idx in range(count):
        ledger.append(
            command="botbod_speak",
            params={"worker": worker_id, "idx": idx},
            layer1="allow",
            layer2="allow",
            final="allow",
            reason=f"多进程测试 worker={worker_id} idx={idx}",
        )


def test_ledger_chain_and_wal_mode(
    audit_ledger: AuditLedger, secret_samples: dict[str, str]
) -> None:
    r1 = audit_ledger.append_record(
        command="device.register",
        params={"node_id": "esp32-desk-01", "auth": secret_samples["bearer_bbdt"]},
        layer1="allow",
        layer2="not_evaluated",
        final="allow",
        reason=f"携带令牌 {secret_samples['legacy_token']}",
    )
    r2 = audit_ledger.append_record(
        command="botbod_ask_approval",
        params={"node_id": "esp32-desk-01", "header": secret_samples["kv_api_key"]},
        layer1="confirm",
        layer2="allow",
        final="block",
        reason="用户拒绝\n附带换行符",
    )

    assert r1.seq == 1
    assert r1.prev_hash == GENESIS_HASH
    assert len(r1.entry_hash) == 64
    assert r2.seq == 2
    assert r2.prev_hash == r1.entry_hash

    # 验证 SQLite WAL 模式已持久化启用
    assert audit_ledger.db_path is not None
    conn = sqlite3.connect(str(audit_ledger.db_path))
    try:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"
    finally:
        conn.close()

    # 验证 JSONL 行数为 2（原因中的换行已被 JSON 转义为单行）且无明文秘密
    raw_text = audit_ledger.jsonl_path.read_text(encoding="utf-8")
    lines = [ln for ln in raw_text.splitlines() if ln.strip()]
    assert len(lines) == 2
    assert secret_samples["legacy_token"] not in raw_text
    assert "bbdt_secret_01" not in raw_text
    assert "demo_key_9988" not in raw_text

    res = audit_ledger.verify()
    assert res.passed is True
    assert res.exit_code == 0
    assert res.row_count == 2


def test_ledger_restart_continues_chain(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "ledger.jsonl"
    db_path = tmp_path / "ledger.sqlite3"

    first = AuditLedger(jsonl_path, db_path)
    h1 = first.append(
        command="botbod_speak",
        params={"node_id": "n1"},
        layer1="allow",
        layer2="allow",
        final="allow",
        reason="首轮操作",
    )

    # 模拟进程重启后重新实例化
    restarted = AuditLedger(jsonl_path, db_path)
    r2 = restarted.append_record(
        command="botbod_read_sensors",
        params={"node_id": "n1"},
        layer1="allow",
        layer2="allow",
        final="allow",
        reason="重启后续写",
    )
    assert r2.seq == 2
    assert r2.prev_hash == h1
    assert restarted.verify().passed is True


def test_ledger_rejects_tail_truncation_without_genesis_fallback(
    audit_ledger: AuditLedger,
) -> None:
    audit_ledger.append(
        command="botbod_speak",
        params={"node_id": "n1"},
        layer1="allow",
        layer2="allow",
        final="allow",
        reason="正常行",
    )
    # 故意在末尾追加半行损坏 JSON（模拟崩溃或截断攻击）
    with audit_ledger.jsonl_path.open("ab") as fh:
        fh.write(b'{"ts":"2026-12-03T22:00:01+00:00","command":"broken')

    with pytest.raises(AuditLedgerError):
        audit_ledger.append(
            command="botbod_speak",
            params={"node_id": "n1"},
            layer1="allow",
            layer2="allow",
            final="allow",
            reason="损坏后绝不能回退创世哈希续写",
        )


def test_ledger_rollback_jsonl_when_sqlite_fails(
    audit_ledger: AuditLedger, monkeypatch: pytest.MonkeyPatch
) -> None:
    h1 = audit_ledger.append(
        command="botbod_speak",
        params={"node_id": "n1"},
        layer1="allow",
        layer2="allow",
        final="allow",
        reason="初始正常记录",
    )
    orig_bytes = audit_ledger.jsonl_path.read_bytes()

    def _boom(_entry: object) -> None:
        raise sqlite3.OperationalError("simulated disk full")

    monkeypatch.setattr(audit_ledger, "_insert_sqlite_entry", _boom)

    with pytest.raises(AuditLedgerError):
        audit_ledger.append(
            command="botbod_speak",
            params={"node_id": "n1"},
            layer1="allow",
            layer2="allow",
            final="allow",
            reason="SQLite 失败应回滚 JSONL",
        )

    assert audit_ledger.jsonl_path.read_bytes() == orig_bytes
    res = verify_ledger(audit_ledger.jsonl_path, db_path=audit_ledger.db_path)
    assert res.passed is True
    assert res.last_hash == h1
    assert res.row_count == 1


def test_ledger_multithread_and_async_concurrency(audit_ledger: AuditLedger) -> None:
    def _write_task(idx: int) -> str:
        return audit_ledger.append(
            command="botbod_speak",
            params={"idx": idx},
            layer1="allow",
            layer2="allow",
            final="allow",
            reason=f"并发写入 {idx}",
        )

    def _read_task() -> int:
        return len(audit_ledger.query(limit=100))

    with ThreadPoolExecutor(max_workers=16) as pool:
        futures = []
        for i in range(30):
            futures.append(pool.submit(_write_task, i))
            if i % 3 == 0:
                futures.append(pool.submit(_read_task))
        for fut in futures:
            fut.result()

    res = audit_ledger.verify()
    assert res.passed is True
    assert res.row_count == 30


async def test_ledger_async_wrappers(audit_ledger: AuditLedger) -> None:
    h1 = await audit_ledger.aappend(
        command="botbod_speak",
        params={"node_id": "async-node"},
        layer1="allow",
        layer2="allow",
        final="allow",
        reason="异步写入",
    )
    rows = await audit_ledger.aquery(command="botbod_speak")
    assert len(rows) == 1
    assert rows[0].hash == h1


def test_ledger_multiprocess_concurrency(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "mp_ledger.jsonl"
    db_path = tmp_path / "mp_ledger.sqlite3"
    AuditLedger(jsonl_path, db_path)

    ctx = multiprocessing.get_context("spawn")
    procs = [
        ctx.Process(target=_mp_worker_append, args=(str(jsonl_path), str(db_path), wid, 5))
        for wid in range(4)
    ]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(timeout=15)
        assert proc.exitcode == 0

    res = verify_ledger(jsonl_path, db_path=db_path)
    assert res.passed is True
    assert res.row_count == 20
    # 确认每行均可解析且无交错
    lines = jsonl_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 20
    for line in lines:
        assert isinstance(json.loads(line), dict)


def test_verify_ledger_sqlite_uri_special_chars_and_read_only(tmp_path: Path) -> None:
    special_dir = tmp_path / "dir#1? %20"
    special_dir.mkdir(parents=True, exist_ok=True)
    for db_name in ("db#1?.sqlite3", "a%20b%c#d?.db"):
        jsonl_path = special_dir / f"{db_name}.jsonl"
        db_path = special_dir / db_name
        ledger = AuditLedger(jsonl_path, db_path)
        ledger.append(
            command="botbod_speak",
            params={"node_id": "n1"},
            layer1="allow",
            layer2="allow",
            final="allow",
            reason="特殊文件名测试",
        )
        res = verify_ledger(jsonl_path, db_path=db_path)
        assert res.passed is True
        assert res.exit_code == 0
        assert res.db_checked is True

    # 确认目录内未生成任何截断名副产物文件
    names = sorted(p.name for p in special_dir.iterdir())
    assert "db" not in names
    assert "a b%c" not in names


def test_append_rejects_mid_file_tamper_and_deletion(tmp_path: Path) -> None:
    # 1. 双态模式下篡改第 2 行与删除第 2 行
    jsonl_p = tmp_path / "mid_dual.jsonl"
    db_p = tmp_path / "mid_dual.sqlite3"
    ledger = AuditLedger(jsonl_p, db_p)
    for idx in range(5):
        ledger.append(
            command="botbod_speak",
            params={"idx": idx},
            layer1="allow",
            layer2="allow",
            final="allow",
            reason=f"第 {idx + 1} 行",
        )

    orig_lines = jsonl_p.read_text(encoding="utf-8").splitlines()
    tampered_lines = list(orig_lines)
    row2 = json.loads(tampered_lines[1])
    row2["final"] = "block"
    tampered_lines[1] = json.dumps(row2, ensure_ascii=False)
    jsonl_p.write_text("\n".join(tampered_lines) + "\n", encoding="utf-8")

    with pytest.raises(AuditLedgerError) as err1:
        ledger.append(
            command="botbod_speak",
            params={"idx": 5},
            layer1="allow",
            layer2="allow",
            final="allow",
            reason="第 6 行",
        )
    assert err1.value.internal_code == InternalSecurityErrorCode.AUDIT_LEDGER_FAILURE
    assert len(jsonl_p.read_text(encoding="utf-8").splitlines()) == 5

    # 删除第 2 行造成中段断链
    deleted_lines = [orig_lines[0], *orig_lines[2:]]
    jsonl_p.write_text("\n".join(deleted_lines) + "\n", encoding="utf-8")
    with pytest.raises(AuditLedgerError):
        ledger.append(
            command="botbod_speak",
            params={"idx": 5},
            layer1="allow",
            layer2="allow",
            final="allow",
            reason="第 6 行",
        )

    # 2. 纯 JSONL 单文件模式下篡改第 1 行
    single_p = tmp_path / "single.jsonl"
    single_ledger = AuditLedger(single_p, db_path=None)
    for idx in range(3):
        single_ledger.append(
            command="botbod_speak",
            params={"idx": idx},
            layer1="allow",
            layer2="allow",
            final="allow",
            reason=f"单文件第 {idx + 1} 行",
        )
    s_lines = single_p.read_text(encoding="utf-8").splitlines()
    s0 = json.loads(s_lines[0])
    s0["reason"] = "被静默篡改"
    s_lines[0] = json.dumps(s0, ensure_ascii=False)
    single_p.write_text("\n".join(s_lines) + "\n", encoding="utf-8")

    with pytest.raises(AuditLedgerError):
        single_ledger.append(
            command="botbod_speak",
            params={"idx": 3},
            layer1="allow",
            layer2="allow",
            final="allow",
            reason="拒绝续写",
        )
    assert len(single_p.read_text(encoding="utf-8").splitlines()) == 3


def test_append_rejects_sqlite_mid_row_tamper_and_extra_row(tmp_path: Path) -> None:
    jsonl_p = tmp_path / "sql_tamper.jsonl"
    db_p = tmp_path / "sql_tamper.sqlite3"
    ledger = AuditLedger(jsonl_p, db_p)
    for idx in range(5):
        ledger.append(
            command="botbod_speak",
            params={"idx": idx},
            layer1="allow",
            layer2="allow",
            final="allow",
            reason=f"记录 {idx}",
        )

    # 篡改 SQLite 第 3 行 final（保持 seq 与末行哈希完全不变）
    conn = sqlite3.connect(str(db_p))
    try:
        conn.execute("UPDATE audit_entries SET final = 'block' WHERE seq = 3;")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(AuditLedgerError) as err:
        ledger.append(
            command="botbod_speak",
            params={"idx": 5},
            layer1="allow",
            layer2="allow",
            final="allow",
            reason="SQLite 中段篡改应拒绝续写",
        )
    assert err.value.internal_code == InternalSecurityErrorCode.AUDIT_LEDGER_FAILURE

    # 恢复第 3 行后，再篡改 seq 顺序（1->10）
    conn = sqlite3.connect(str(db_p))
    try:
        conn.execute("UPDATE audit_entries SET final = 'allow' WHERE seq = 3;")
        conn.execute("UPDATE audit_entries SET seq = 10 WHERE seq = 1;")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(AuditLedgerError):
        ledger.append(
            command="botbod_speak",
            params={"idx": 5},
            layer1="allow",
            layer2="allow",
            final="allow",
            reason="seq 错位应拒绝续写",
        )


def test_append_rejects_valid_hash_unredacted_injection(tmp_path: Path) -> None:
    for case_kind in ("params_key", "params_sk", "reason_secret"):
        jsonl_p = tmp_path / f"inject_{case_kind}.jsonl"
        ledger = AuditLedger(jsonl_p, db_path=None)

        params_summary: dict[str, object] = {"node_id": "n1"}
        reason_text = "正常原因"
        if case_kind == "params_key":
            params_summary["DATA_B64"] = "YWJj"
        elif case_kind == "params_sk":
            params_summary["note"] = "sk-" + "injectedSecretKey9999"
        else:
            reason_text = "Bearer bbdt_injected_secret_99"

        body1 = {
            "ts": "2026-12-03T22:00:00+00:00",
            "command": "botbod_speak",
            "params_summary": params_summary,
            "layer1": "allow",
            "layer2": "allow",
            "final": "allow",
            "reason": reason_text,
            "prev_hash": GENESIS_HASH,
        }
        h1 = compute_row_hash(GENESIS_HASH, body1)
        row1 = {**body1, "hash": h1}

        body2 = {
            "ts": "2026-12-03T22:00:01+00:00",
            "command": "botbod_speak",
            "params_summary": {"node_id": "n1"},
            "layer1": "allow",
            "layer2": "allow",
            "final": "allow",
            "reason": "第二行干净",
            "prev_hash": h1,
        }
        h2 = compute_row_hash(h1, body2)
        row2 = {**body2, "hash": h2}

        jsonl_p.write_text(
            json.dumps(row1, ensure_ascii=False)
            + "\n"
            + json.dumps(row2, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )

        with pytest.raises(AuditLedgerError):
            ledger.append(
                command="botbod_speak",
                params={"node_id": "n1"},
                layer1="allow",
                layer2="allow",
                final="allow",
                reason="未脱敏历史行禁止续写",
            )


def test_append_large_ledger_single_row_and_tamper_detection(tmp_path: Path) -> None:
    # 1. 大文件仅 1 行（超过 131072 字节）应正常续写为第 2 行并通过 verify_ledger
    large_single_p = tmp_path / "large_single.jsonl"
    body1 = {
        "ts": "2026-12-03T22:00:00+00:00",
        "command": "botbod_speak",
        "params_summary": {"blob": "B" * 140000},
        "layer1": "allow",
        "layer2": "allow",
        "final": "allow",
        "reason": "超大单行记录",
        "prev_hash": GENESIS_HASH,
    }
    h1 = compute_row_hash(GENESIS_HASH, body1)
    large_single_p.write_text(
        json.dumps({**body1, "hash": h1}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    assert large_single_p.stat().st_size > 131072

    single_ledger = AuditLedger(large_single_p, db_path=None)
    r2 = single_ledger.append_record(
        command="botbod_speak",
        params={"node_id": "n1"},
        layer1="allow",
        layer2="allow",
        final="allow",
        reason="超大单行后续写",
    )
    assert r2.seq == 2
    assert r2.prev_hash == h1
    assert single_ledger.verify().passed is True

    # 2. 超过 131072 字节的多行文件篡改中段应被拒绝续写
    large_multi_p = tmp_path / "large_multi.jsonl"
    rows: list[str] = []
    prev = GENESIS_HASH
    for idx in range(10):
        body = {
            "ts": f"2026-12-03T22:00:{idx:02d}+00:00",
            "command": "botbod_speak",
            "params_summary": {"pad": "P" * 16000, "idx": idx},
            "layer1": "allow",
            "layer2": "allow",
            "final": "allow",
            "reason": f"行 {idx}",
            "prev_hash": prev,
        }
        digest = compute_row_hash(prev, body)
        rows.append(json.dumps({**body, "hash": digest}, ensure_ascii=False))
        prev = digest
    large_multi_p.write_text("\n".join(rows) + "\n", encoding="utf-8")
    assert large_multi_p.stat().st_size > 131072

    tampered = json.loads(rows[4])
    tampered["final"] = "block"
    rows[4] = json.dumps(tampered, ensure_ascii=False)
    large_multi_p.write_text("\n".join(rows) + "\n", encoding="utf-8")

    multi_ledger = AuditLedger(large_multi_p, db_path=None)
    with pytest.raises(AuditLedgerError):
        multi_ledger.append(
            command="botbod_speak",
            params={"idx": 10},
            layer1="allow",
            layer2="allow",
            final="allow",
            reason="中段篡改应拒绝",
        )


def test_rollback_on_chmod_readonly_sqlite_and_jsonl_write_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. chmod 0o444 锁定 SQLite（分别测 orig_size == 0 与 orig_size > 0）
    for with_initial_row in (False, True):
        sub = tmp_path / f"ro_{int(with_initial_row)}"
        jsonl_p = sub / "ledger.jsonl"
        db_p = sub / "ledger.sqlite3"
        ledger = AuditLedger(jsonl_p, db_p)
        if with_initial_row:
            ledger.append(
                command="botbod_speak",
                params={"idx": 0},
                layer1="allow",
                layer2="allow",
                final="allow",
                reason="初始记录",
            )
        orig_bytes = jsonl_p.read_bytes() if jsonl_p.exists() else b""

        sqlite_files = [
            p
            for p in (db_p, Path(f"{db_p}-wal"), Path(f"{db_p}-shm"))
            if p.exists()
        ]
        try:
            for p in sqlite_files:
                os.chmod(p, 0o444)
            with pytest.raises(AuditLedgerError):
                ledger.append(
                    command="botbod_speak",
                    params={"idx": 1},
                    layer1="allow",
                    layer2="allow",
                    final="allow",
                    reason="只读 SQLite 失败回滚",
                )
            assert jsonl_p.read_bytes() == orig_bytes
        finally:
            for p in (db_p, Path(f"{db_p}-wal"), Path(f"{db_p}-shm")):
                if p.exists():
                    os.chmod(p, 0o644)

        # 恢复权限后应可正常续写并通过 verify_ledger
        ledger.append(
            command="botbod_speak",
            params={"idx": 2},
            layer1="allow",
            layer2="allow",
            final="allow",
            reason="恢复权限后续写",
        )
        assert ledger.verify().passed is True

    # 2. 注入半行写入 + OSError，验证 JSONL 自动截断回滚且不残留半行损坏字节
    half_jsonl = tmp_path / "half_write.jsonl"
    half_db = tmp_path / "half_write.sqlite3"
    half_ledger = AuditLedger(half_jsonl, half_db)
    h1 = half_ledger.append(
        command="botbod_speak",
        params={"idx": 0},
        layer1="allow",
        layer2="allow",
        final="allow",
        reason="正常基线",
    )
    orig_bytes = half_jsonl.read_bytes()

    real_open = Path.open

    class _PartialWriteFileWrapper:
        def __init__(self, inner: object) -> None:
            self._inner = inner

        def write(self, data: bytes) -> int:
            # 故意只写入前 12 字节半行再抛出 OSError
            self._inner.write(data[:12])  # type: ignore[attr-defined]
            self._inner.flush()  # type: ignore[attr-defined]
            raise OSError("simulated partial write failure")

        def __getattr__(self, name: str) -> object:
            return getattr(self._inner, name)

        def __enter__(self) -> _PartialWriteFileWrapper:
            self._inner.__enter__()  # type: ignore[attr-defined]
            return self

        def __exit__(self, *args: object) -> object:
            return self._inner.__exit__(*args)  # type: ignore[attr-defined]

    def _patched_open(self: Path, mode: str = "r", *args: object, **kwargs: object) -> object:
        handle = real_open(self, mode, *args, **kwargs)
        if self == half_jsonl and "a+b" in mode:
            return _PartialWriteFileWrapper(handle)
        return handle

    monkeypatch.setattr(Path, "open", _patched_open)
    with pytest.raises(AuditLedgerError):
        half_ledger.append(
            command="botbod_speak",
            params={"idx": 1},
            layer1="allow",
            layer2="allow",
            final="allow",
            reason="半写失败回滚",
        )
    monkeypatch.undo()

    assert half_jsonl.read_bytes() == orig_bytes
    res = verify_ledger(half_jsonl, db_path=half_db)
    assert res.passed is True
    assert res.last_hash == h1
    assert res.row_count == 1


def test_ledger_prewrite_double_check_blocks_unredacted_payload_without_poisoning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import botbod_hub.security.ledger as ledger_mod

    jsonl_p = tmp_path / "prewrite.jsonl"
    db_p = tmp_path / "prewrite.sqlite3"
    ledger = AuditLedger(jsonl_p, db_p)

    h1 = ledger.append(
        command="botbod_speak",
        params={"text": "正常基线"},
        layer1="allow",
        layer2="allow",
        final="allow",
        reason="正常基线",
    )
    orig_bytes = jsonl_p.read_bytes()

    # 1. 模拟参数脱敏器被绕过，返回残留密钥
    monkeypatch.setattr(
        ledger_mod,
        "summarize_params",
        lambda _cmd, _params: {"leaked": "sk-" + "bypassedSecret12345"},
    )
    with pytest.raises(AuditLedgerError):
        ledger.append(
            command="botbod_speak",
            params={"text": "ignored"},
            layer1="allow",
            layer2="allow",
            final="allow",
            reason="正常原因",
        )
    assert jsonl_p.read_bytes() == orig_bytes

    # 2. 恢复参数脱敏器，模拟 reason 脱敏器被绕过
    monkeypatch.undo()
    monkeypatch.setattr(
        ledger_mod,
        "mask_secrets",
        lambda _text: "Authorization: Bearer leaked_bypass_token_99",
    )
    with pytest.raises(AuditLedgerError):
        ledger.append(
            command="botbod_speak",
            params={"text": "ok"},
            layer1="allow",
            layer2="allow",
            final="allow",
            reason="ignored",
        )
    assert jsonl_p.read_bytes() == orig_bytes
    monkeypatch.undo()

    # 3. 账本未被毒死，可立即正常核验并继续追加
    vr1 = verify_ledger(jsonl_p, db_p)
    assert vr1.exit_code == 0
    assert vr1.last_hash == h1
    assert vr1.row_count == 1

    r2 = ledger.append_record(
        command="botbod_speak",
        params={"text": "恢复正常"},
        layer1="allow",
        layer2="allow",
        final="allow",
        reason="恢复后正常写入",
    )
    assert r2.seq == 2
    assert r2.prev_hash == h1
    assert verify_ledger(jsonl_p, db_p).exit_code == 0
