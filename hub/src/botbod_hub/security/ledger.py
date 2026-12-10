"""BotBod 防篡改哈希链审计账本（JSONL + SQLite WAL 双态原子持久化）。"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import sqlite3
import threading
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict

from botbod_hub.security.errors import AuditLedgerError
from botbod_hub.security.redaction import (
    contains_unredacted_secret,
    mask_secrets,
    summarize_params,
)

GENESIS_HASH = "0" * 64

REQUIRED_ROW_KEYS: frozenset[str] = frozenset(
    {
        "ts",
        "command",
        "params_summary",
        "layer1",
        "layer2",
        "final",
        "reason",
        "prev_hash",
        "hash",
    }
)

_SQLITE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS audit_entries (
    seq INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    command TEXT NOT NULL,
    params_summary_json TEXT NOT NULL,
    layer1 TEXT NOT NULL,
    layer2 TEXT NOT NULL,
    final TEXT NOT NULL,
    reason TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_audit_entries_ts ON audit_entries(ts);
CREATE INDEX IF NOT EXISTS idx_audit_entries_command ON audit_entries(command);
CREATE INDEX IF NOT EXISTS idx_audit_entries_final ON audit_entries(final);
"""


class AuditLedgerProtocol(Protocol):
    """供策略引擎与物理审批门控解耦调用的账本协议。"""

    def append(
        self,
        *,
        command: str,
        params: dict[str, Any] | None = None,
        layer1: str,
        layer2: str,
        final: str,
        reason: str,
        ts: str | None = None,
    ) -> str:
        """追加审计记录并返回 64 位小写十六进制哈希。"""


class AuditEntry(BaseModel):
    """内存与查询返回的不可变审计记录模型。"""

    model_config = ConfigDict(frozen=True)

    seq: int
    ts: str
    command: str
    params_summary: dict[str, Any]
    layer1: str
    layer2: str
    final: str
    reason: str
    prev_hash: str
    entry_hash: str

    @property
    def hash(self) -> str:
        """兼容测试向量行内键名 hash。"""
        return self.entry_hash

    def to_jsonl_dict(self) -> dict[str, Any]:
        """导出严格符合向量格式与上游对拍的 9 键字典。"""
        return {
            "ts": self.ts,
            "command": self.command,
            "params_summary": self.params_summary,
            "layer1": self.layer1,
            "layer2": self.layer2,
            "final": self.final,
            "reason": self.reason,
            "prev_hash": self.prev_hash,
            "hash": self.entry_hash,
        }


class VerifyResult(BaseModel):
    """离线审计核验结果。"""

    model_config = ConfigDict(frozen=True)

    passed: bool
    ok: bool
    exit_code: int
    ledger_path: str
    db_path: str | None = None
    db_checked: bool = False
    row_count: int = 0
    last_hash: str | None = None
    fail_line: int | None = None
    reason: str
    message: str


def canonical_row_json(row_without_hash: dict[str, Any]) -> str:
    """计算不含 hash 字段的规范紧凑 JSON（键排序、无多余空白、保留中文）。"""
    return json.dumps(
        row_without_hash,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def compute_row_hash(prev_hash: str, row_without_hash: dict[str, Any]) -> str:
    """按 sha256(prev_hash + canonical_json) 计算行哈希。"""
    payload = (prev_hash + canonical_row_json(row_without_hash)).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _parse_and_validate_row_bytes(
    raw_line: bytes, lineno: int
) -> tuple[dict[str, Any], dict[str, Any], str]:
    """解析单行原始字节并校验 UTF-8、JSON 结构与 9 键字段类型契约。"""
    try:
        text = raw_line.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"malformed_row:line={lineno}:UTF-8 解码截断失败: {exc}") from exc

    try:
        row = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"malformed_row:line={lineno}:JSON 解析失败: {exc}") from exc

    if not isinstance(row, dict):
        raise ValueError(f"malformed_row:line={lineno}:账本行必须为 JSON 对象")

    if set(row.keys()) != REQUIRED_ROW_KEYS:
        missing = sorted(REQUIRED_ROW_KEYS - set(row.keys()))
        extra = sorted(set(row.keys()) - REQUIRED_ROW_KEYS)
        raise ValueError(
            f"malformed_row:line={lineno}:字段集不匹配 missing={missing} extra={extra}"
        )

    params_summary = row.get("params_summary")
    if not isinstance(params_summary, dict):
        raise ValueError(f"malformed_row:line={lineno}:params_summary 必须为对象")

    for str_key in ("ts", "command", "layer1", "layer2", "final", "reason", "prev_hash", "hash"):
        if not isinstance(row.get(str_key), str):
            raise ValueError(f"malformed_row:line={lineno}:字段 {str_key} 必须为字符串")

    stored_hash = row["hash"]
    body = {k: v for k, v in row.items() if k != "hash"}
    return row, body, stored_hash


def _ensure_row_redacted(row: dict[str, Any], lineno: int) -> None:
    """校验单行记录的 params_summary 与 reason 不存在未脱敏凭据或 data_b64 残留。"""
    unredacted_params, detail_params = contains_unredacted_secret(row["params_summary"])
    if unredacted_params:
        raise AuditLedgerError(
            f"账本第 {lineno} 行 params_summary 存在未脱敏内容，拒绝续写: {detail_params}"
        )
    unredacted_reason, detail_reason = contains_unredacted_secret(row["reason"])
    if unredacted_reason:
        raise AuditLedgerError(
            f"账本第 {lineno} 行 reason 存在未脱敏凭据，拒绝续写: {detail_reason}"
        )


def _rollback_jsonl(fh: Any, orig_size: int, cause_exc: Exception) -> AuditLedgerError:
    """在排他锁内将 JSONL 文件精确截断回滚至追加前大小，并保留双异常诊断信息。"""
    try:
        fh.seek(0)
        fh.truncate(orig_size)
        fh.flush()
        os.fsync(fh.fileno())
    except OSError as rb_exc:
        return AuditLedgerError(
            f"账本写入失败 ({cause_exc})，且回滚 JSONL 至 {orig_size} 字节失败: {rb_exc}"
        )
    return AuditLedgerError(f"账本写入失败并已回滚 JSONL 至 {orig_size} 字节: {cause_exc}")


class AuditLedger:
    """线程及跨进程安全的双态防篡改哈希链审计账本。"""

    def __init__(
        self,
        jsonl_path: str | Path,
        db_path: str | Path | None = None,
    ) -> None:
        self.jsonl_path = Path(jsonl_path)
        self.db_path = Path(db_path) if db_path is not None else None
        self._thread_lock = threading.Lock()
        if self.db_path is not None:
            self._init_sqlite()

    def _connect_sqlite(self) -> sqlite3.Connection:
        assert self.db_path is not None
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=FULL;")
        return conn

    def _init_sqlite(self) -> None:
        assert self.db_path is not None
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect_sqlite()
        try:
            conn.executescript(_SQLITE_SCHEMA_SQL)
        finally:
            conn.close()

    def _insert_sqlite_entry(self, entry: AuditEntry) -> None:
        """在 BEGIN IMMEDIATE 事务中将审计记录持久化到 SQLite WAL。"""
        assert self.db_path is not None
        conn = self._connect_sqlite()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO audit_entries (
                    seq, ts, command, params_summary_json,
                    layer1, layer2, final, reason, prev_hash, entry_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.seq,
                    entry.ts,
                    entry.command,
                    json.dumps(entry.params_summary, separators=(",", ":"), ensure_ascii=False),
                    entry.layer1,
                    entry.layer2,
                    entry.final,
                    entry.reason,
                    entry.prev_hash,
                    entry.entry_hash,
                ),
            )
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def _sync_existing_jsonl_to_empty_sqlite(self) -> int:
        """当 SQLite 初建为空而 JSONL 已有合法记录时，先全量核验再补齐索引。"""
        result = verify_ledger(self.jsonl_path, db_path=None)
        if not result.passed:
            raise AuditLedgerError(
                f"已有 JSONL 账本未通过完整性核验，拒绝导入 SQLite: {result.message}"
            )
        assert self.db_path is not None
        conn = self._connect_sqlite()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            seq = 0
            with self.jsonl_path.open("rb") as fh:
                for raw_line in fh:
                    if not raw_line.strip():
                        continue
                    seq += 1
                    row = json.loads(raw_line.decode("utf-8"))
                    conn.execute(
                        """
                        INSERT INTO audit_entries (
                            seq, ts, command, params_summary_json,
                            layer1, layer2, final, reason, prev_hash, entry_hash
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            seq,
                            row["ts"],
                            row["command"],
                            json.dumps(
                                row["params_summary"],
                                separators=(",", ":"),
                                ensure_ascii=False,
                            ),
                            row["layer1"],
                            row["layer2"],
                            row["final"],
                            row["reason"],
                            row["prev_hash"],
                            row["hash"],
                        ),
                    )
            conn.execute("COMMIT;")
            return seq
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def _verify_existing_dual_state_locked(self, fh: Any) -> tuple[str, int]:
        """在排他锁内执行 O(1) 内存流式全链核验、未脱敏检查与 SQLite 全字段比对。"""
        conn: sqlite3.Connection | None = None
        db_cursor: sqlite3.Cursor | None = None
        db_count = 0
        if self.db_path is not None:
            try:
                conn = self._connect_sqlite()
                db_count = int(conn.execute("SELECT COUNT(*) FROM audit_entries;").fetchone()[0])
                if db_count > 0:
                    db_cursor = conn.execute(
                        """
                        SELECT seq, ts, command, params_summary_json,
                               layer1, layer2, final, reason, prev_hash, entry_hash
                        FROM audit_entries
                        ORDER BY seq ASC
                        """
                    )
            except sqlite3.Error as exc:
                if conn is not None:
                    conn.close()
                raise AuditLedgerError(f"SQLite 状态查询失败，拒绝续写: {exc}") from exc

        db_batch: deque[tuple[Any, ...]] = deque()
        expected_prev = GENESIS_HASH
        last_hash: str | None = None
        row_count = 0

        try:
            fh.seek(0)
            for lineno, raw_line in enumerate(fh, start=1):
                if not raw_line.strip():
                    continue
                row_count += 1
                try:
                    row, body, stored_hash = _parse_and_validate_row_bytes(raw_line, lineno)
                except ValueError as exc:
                    raise AuditLedgerError(f"账本第 {lineno} 行损坏，拒绝续写: {exc}") from exc

                if row["prev_hash"] != expected_prev:
                    raise AuditLedgerError(f"账本第 {lineno} 行 prev_hash 断裂，拒绝续写")
                if compute_row_hash(expected_prev, body) != stored_hash:
                    raise AuditLedgerError(f"账本第 {lineno} 行哈希校验失败，拒绝续写")
                _ensure_row_redacted(row, lineno)

                if db_cursor is not None:
                    if not db_batch:
                        try:
                            fetched = db_cursor.fetchmany(256)
                        except sqlite3.Error as exc:
                            raise AuditLedgerError(
                                f"SQLite 流式读取失败，拒绝续写: {exc}"
                            ) from exc
                        if fetched:
                            db_batch.extend(fetched)
                    if not db_batch:
                        raise AuditLedgerError(
                            "双态账本失配：SQLite 记录数少于 JSONL，拒绝写入"
                        )
                    db_row = db_batch.popleft()
                    try:
                        db_params = json.loads(db_row[3])
                    except (TypeError, json.JSONDecodeError):
                        db_params = None
                    matches = (
                        int(db_row[0]) == row_count
                        and db_row[1] == row["ts"]
                        and db_row[2] == row["command"]
                        and db_params == row["params_summary"]
                        and db_row[4] == row["layer1"]
                        and db_row[5] == row["layer2"]
                        and db_row[6] == row["final"]
                        and db_row[7] == row["reason"]
                        and db_row[8] == row["prev_hash"]
                        and db_row[9] == stored_hash
                    )
                    if not matches:
                        raise AuditLedgerError(
                            f"双态账本第 {row_count} 行 SQLite 内容与 JSONL 不一致，拒绝写入"
                        )

                expected_prev = stored_hash
                last_hash = stored_hash

            if last_hash is None:
                raise AuditLedgerError("账本文件非空但缺少有效记录（仅含空白字符），拒绝续写")

            if db_cursor is not None:
                try:
                    extra_row = db_batch[0] if db_batch else db_cursor.fetchone()
                except sqlite3.Error as exc:
                    raise AuditLedgerError(f"SQLite 游标检查失败，拒绝续写: {exc}") from exc
                if extra_row is not None:
                    raise AuditLedgerError(
                        "双态账本失配：SQLite 记录数多于 JSONL，拒绝写入"
                    )
        finally:
            if conn is not None:
                conn.close()

        if self.db_path is not None and db_count == 0:
            try:
                synced = self._sync_existing_jsonl_to_empty_sqlite()
            except sqlite3.Error as exc:
                raise AuditLedgerError(f"同步已有 JSONL 至空 SQLite 失败: {exc}") from exc
            if synced != row_count:
                raise AuditLedgerError("同步 JSONL 至 SQLite 行数不一致，拒绝续写")

        return last_hash, row_count

    def append_record(
        self,
        *,
        command: str,
        params: dict[str, Any] | None = None,
        layer1: str,
        layer2: str,
        final: str,
        reason: str,
        ts: str | None = None,
    ) -> AuditEntry:
        """原子校验全链并双态追加一条审计记录，任何写入失败均严格截断回滚。"""
        self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        safe_params = summarize_params(command, params or {})
        safe_reason = mask_secrets(str(reason))
        ts_val = ts or datetime.now(UTC).isoformat(timespec="seconds")

        with self._thread_lock:
            try:
                fh = self.jsonl_path.open("a+b")
            except OSError as exc:
                raise AuditLedgerError(f"无法打开审计账本文件 {self.jsonl_path}: {exc}") from exc

            with fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    fh.seek(0, os.SEEK_END)
                    orig_size = fh.tell()

                    if orig_size == 0:
                        prev_hash = GENESIS_HASH
                        next_seq = 1
                        if self.db_path is not None:
                            conn = self._connect_sqlite()
                            try:
                                cursor_cnt = conn.execute(
                                    "SELECT COUNT(*) FROM audit_entries;"
                                ).fetchone()
                                db_count = int(cursor_cnt[0])
                            except sqlite3.Error as exc:
                                raise AuditLedgerError(
                                    f"SQLite 状态查询失败，拒绝写入: {exc}"
                                ) from exc
                            finally:
                                conn.close()
                            if db_count > 0:
                                raise AuditLedgerError(
                                    "双态账本失配：JSONL 为空但 SQLite 存在历史记录"
                                )
                    else:
                        prev_hash, line_count = self._verify_existing_dual_state_locked(fh)
                        next_seq = line_count + 1

                    body: dict[str, Any] = {
                        "ts": ts_val,
                        "command": str(command),
                        "params_summary": safe_params,
                        "layer1": str(layer1),
                        "layer2": str(layer2),
                        "final": str(final),
                        "reason": safe_reason,
                        "prev_hash": prev_hash,
                    }
                    # 写前双保险自检：严禁将任何未脱敏残留或 data_b64 落盘导致账本自毒锁死
                    _ensure_row_redacted(body, next_seq)
                    digest = compute_row_hash(prev_hash, body)
                    full_row = {**body, "hash": digest}
                    encoded_line = (json.dumps(full_row, ensure_ascii=False) + "\n").encode("utf-8")

                    try:
                        fh.seek(0, os.SEEK_END)
                        fh.write(encoded_line)
                        fh.flush()
                        os.fsync(fh.fileno())

                        entry = AuditEntry(
                            seq=next_seq,
                            ts=ts_val,
                            command=str(command),
                            params_summary=safe_params,
                            layer1=str(layer1),
                            layer2=str(layer2),
                            final=str(final),
                            reason=safe_reason,
                            prev_hash=prev_hash,
                            entry_hash=digest,
                        )

                        if self.db_path is not None:
                            self._insert_sqlite_entry(entry)

                        return entry
                    except Exception as exc:
                        raise _rollback_jsonl(fh, orig_size, exc) from exc
                except AuditLedgerError:
                    raise
                except Exception as exc:
                    raise AuditLedgerError(f"审计账本写入发生未预期故障: {exc}") from exc
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def append(
        self,
        *,
        command: str,
        params: dict[str, Any] | None = None,
        layer1: str,
        layer2: str,
        final: str,
        reason: str,
        ts: str | None = None,
    ) -> str:
        """追加一条审计记录并直接返回 64 位 entry_hash。"""
        record = self.append_record(
            command=command,
            params=params,
            layer1=layer1,
            layer2=layer2,
            final=final,
            reason=reason,
            ts=ts,
        )
        return record.entry_hash

    def query(
        self,
        *,
        limit: int = 100,
        command: str | None = None,
        final: str | None = None,
        descending: bool = False,
    ) -> list[AuditEntry]:
        """从 SQLite WAL（优先）或 JSONL 只读查询审计记录；默认升序，descending=True 按最新倒序。"""
        safe_limit = max(1, min(int(limit), 10000))
        if self.db_path is not None and self.db_path.exists():
            conn = self._connect_sqlite()
            try:
                clauses: list[str] = []
                args: list[Any] = []
                if command is not None:
                    clauses.append("command = ?")
                    args.append(command)
                if final is not None:
                    clauses.append("final = ?")
                    args.append(final)
                where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
                order_dir = "DESC" if descending else "ASC"
                rows = conn.execute(
                    f"""
                    SELECT seq, ts, command, params_summary_json,
                           layer1, layer2, final, reason, prev_hash, entry_hash
                    FROM audit_entries
                    {where_sql}
                    ORDER BY seq {order_dir}
                    LIMIT ?
                    """,
                    (*args, safe_limit),
                ).fetchall()
                return [
                    AuditEntry(
                        seq=int(r[0]),
                        ts=str(r[1]),
                        command=str(r[2]),
                        params_summary=json.loads(r[3]),
                        layer1=str(r[4]),
                        layer2=str(r[5]),
                        final=str(r[6]),
                        reason=str(r[7]),
                        prev_hash=str(r[8]),
                        entry_hash=str(r[9]),
                    )
                    for r in rows
                ]
            finally:
                conn.close()

        if not self.jsonl_path.exists():
            return []
        entries_buf: deque[AuditEntry] | list[AuditEntry] = (
            deque(maxlen=safe_limit) if descending else []
        )
        with self.jsonl_path.open("rb") as fh:
            seq = 0
            for raw_line in fh:
                if not raw_line.strip():
                    continue
                seq += 1
                row = json.loads(raw_line.decode("utf-8"))
                if command is not None and row["command"] != command:
                    continue
                if final is not None and row["final"] != final:
                    continue
                entries_buf.append(
                    AuditEntry(
                        seq=seq,
                        ts=row["ts"],
                        command=row["command"],
                        params_summary=row["params_summary"],
                        layer1=row["layer1"],
                        layer2=row["layer2"],
                        final=row["final"],
                        reason=row["reason"],
                        prev_hash=row["prev_hash"],
                        entry_hash=row["hash"],
                    )
                )
                if not descending and len(entries_buf) >= safe_limit:
                    break
        if descending:
            return list(reversed(entries_buf))
        return list(entries_buf)

    def verify(self) -> VerifyResult:
        """核验当前账本实例的哈希链连续性、脱敏合规性与双态一致性。"""
        return verify_ledger(self.jsonl_path, db_path=self.db_path)

    async def aappend(
        self,
        *,
        command: str,
        params: dict[str, Any] | None = None,
        layer1: str,
        layer2: str,
        final: str,
        reason: str,
        ts: str | None = None,
    ) -> str:
        """异步安全追加审计记录并返回 64 位 entry_hash。"""
        return await asyncio.to_thread(
            self.append,
            command=command,
            params=params,
            layer1=layer1,
            layer2=layer2,
            final=final,
            reason=reason,
            ts=ts,
        )

    async def aappend_record(
        self,
        *,
        command: str,
        params: dict[str, Any] | None = None,
        layer1: str,
        layer2: str,
        final: str,
        reason: str,
        ts: str | None = None,
    ) -> AuditEntry:
        """异步安全追加审计记录并返回完整 AuditEntry。"""
        return await asyncio.to_thread(
            self.append_record,
            command=command,
            params=params,
            layer1=layer1,
            layer2=layer2,
            final=final,
            reason=reason,
            ts=ts,
        )

    async def aquery(
        self,
        *,
        limit: int = 100,
        command: str | None = None,
        final: str | None = None,
        descending: bool = False,
    ) -> list[AuditEntry]:
        """异步只读查询审计记录；默认按 seq 升序，descending=True 按最新倒序。"""
        return await asyncio.to_thread(
            self.query,
            limit=limit,
            command=command,
            final=final,
            descending=descending,
        )


def verify_ledger(
    jsonl_path: str | Path,
    db_path: str | Path | None = None,
) -> VerifyResult:
    """独立离线核验账本文件与可选 SQLite WAL 数据库的一致性、哈希链与脱敏情况。"""
    ledger_p = Path(jsonl_path)
    db_p = Path(db_path) if db_path is not None else None
    ledger_str = str(ledger_p)
    db_str = str(db_p) if db_p is not None else None

    if not ledger_p.exists() or not ledger_p.is_file():
        return VerifyResult(
            passed=False,
            ok=False,
            exit_code=2,
            ledger_path=ledger_str,
            db_path=db_str,
            db_checked=False,
            reason="ledger_path_missing",
            message=f"账本文件不存在或不是普通文件: {ledger_p}",
        )

    if db_p is not None and (not db_p.exists() or not db_p.is_file()):
        return VerifyResult(
            passed=False,
            ok=False,
            exit_code=2,
            ledger_path=ledger_str,
            db_path=db_str,
            db_checked=False,
            reason="db_path_missing",
            message=f"SQLite 数据库文件不存在或不是普通文件: {db_p}",
        )

    prev_hash = GENESIS_HASH
    row_count = 0
    parsed_rows: list[dict[str, Any]] = []

    try:
        fh = ledger_p.open("rb")
    except OSError as exc:
        return VerifyResult(
            passed=False,
            ok=False,
            exit_code=2,
            ledger_path=ledger_str,
            db_path=db_str,
            db_checked=False,
            reason="ledger_unreadable",
            message=f"无法读取账本文件: {exc}",
        )

    with fh:
        for lineno, raw_line in enumerate(fh, start=1):
            if not raw_line.strip():
                continue
            row_count += 1
            try:
                row, body, stored_hash = _parse_and_validate_row_bytes(raw_line, lineno)
            except ValueError as exc:
                return VerifyResult(
                    passed=False,
                    ok=False,
                    exit_code=1,
                    ledger_path=ledger_str,
                    db_path=db_str,
                    db_checked=False,
                    row_count=row_count,
                    last_hash=prev_hash if row_count > 1 else None,
                    fail_line=lineno,
                    reason="malformed_row",
                    message=f"第 {lineno} 行格式损坏或截断: {exc}",
                )

            if row["prev_hash"] != prev_hash:
                return VerifyResult(
                    passed=False,
                    ok=False,
                    exit_code=1,
                    ledger_path=ledger_str,
                    db_path=db_str,
                    db_checked=False,
                    row_count=row_count,
                    last_hash=prev_hash if row_count > 1 else None,
                    fail_line=lineno,
                    reason="prev_hash_mismatch",
                    message=f"第 {lineno} 行 prev_hash 与前一行哈希不匹配",
                )

            if compute_row_hash(prev_hash, body) != stored_hash:
                return VerifyResult(
                    passed=False,
                    ok=False,
                    exit_code=1,
                    ledger_path=ledger_str,
                    db_path=db_str,
                    db_checked=False,
                    row_count=row_count,
                    last_hash=prev_hash if row_count > 1 else None,
                    fail_line=lineno,
                    reason="hash_mismatch",
                    message=f"第 {lineno} 行哈希计算结果与存储 hash 不匹配（内容被篡改）",
                )

            unredacted_params, detail_params = contains_unredacted_secret(row["params_summary"])
            if unredacted_params:
                return VerifyResult(
                    passed=False,
                    ok=False,
                    exit_code=1,
                    ledger_path=ledger_str,
                    db_path=db_str,
                    db_checked=False,
                    row_count=row_count,
                    last_hash=stored_hash,
                    fail_line=lineno,
                    reason="unredacted_secret",
                    message=f"第 {lineno} 行 params_summary 存在未脱敏内容: {detail_params}",
                )

            unredacted_reason, detail_reason = contains_unredacted_secret(row["reason"])
            if unredacted_reason:
                return VerifyResult(
                    passed=False,
                    ok=False,
                    exit_code=1,
                    ledger_path=ledger_str,
                    db_path=db_str,
                    db_checked=False,
                    row_count=row_count,
                    last_hash=stored_hash,
                    fail_line=lineno,
                    reason="unredacted_secret",
                    message=f"第 {lineno} 行 reason 存在未脱敏凭据: {detail_reason}",
                )

            prev_hash = stored_hash
            parsed_rows.append(row)

    if row_count == 0:
        return VerifyResult(
            passed=False,
            ok=False,
            exit_code=1,
            ledger_path=ledger_str,
            db_path=db_str,
            db_checked=False,
            row_count=0,
            last_hash=None,
            fail_line=None,
            reason="empty_ledger",
            message="账本为空文件或仅含空白行，禁止判定通过",
        )

    if db_p is not None:
        try:
            ro_uri = f"{db_p.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(ro_uri, uri=True, timeout=5.0)
        except sqlite3.Error as exc:
            return VerifyResult(
                passed=False,
                ok=False,
                exit_code=2,
                ledger_path=ledger_str,
                db_path=db_str,
                db_checked=False,
                row_count=row_count,
                last_hash=prev_hash,
                reason="db_unreadable",
                message=f"无法只读打开 SQLite 数据库: {exc}",
            )

        try:
            db_rows = conn.execute(
                """
                SELECT seq, ts, command, params_summary_json,
                       layer1, layer2, final, reason, prev_hash, entry_hash
                FROM audit_entries
                ORDER BY seq ASC
                """
            ).fetchall()
        except sqlite3.Error as exc:
            return VerifyResult(
                passed=False,
                ok=False,
                exit_code=1,
                ledger_path=ledger_str,
                db_path=db_str,
                db_checked=True,
                row_count=row_count,
                last_hash=prev_hash,
                reason="sqlite_mismatch",
                message=f"SQLite 表结构损坏或查询失败: {exc}",
            )
        finally:
            conn.close()

        if len(db_rows) != row_count:
            return VerifyResult(
                passed=False,
                ok=False,
                exit_code=1,
                ledger_path=ledger_str,
                db_path=db_str,
                db_checked=True,
                row_count=row_count,
                last_hash=prev_hash,
                reason="sqlite_mismatch",
                message=f"SQLite 记录数 ({len(db_rows)}) 与 JSONL ({row_count}) 不一致",
            )

        for idx, (db_row, json_row) in enumerate(zip(db_rows, parsed_rows, strict=True), start=1):
            try:
                db_params = json.loads(db_row[3])
            except json.JSONDecodeError:
                db_params = None
            matches = (
                int(db_row[0]) == idx
                and db_row[1] == json_row["ts"]
                and db_row[2] == json_row["command"]
                and db_params == json_row["params_summary"]
                and db_row[4] == json_row["layer1"]
                and db_row[5] == json_row["layer2"]
                and db_row[6] == json_row["final"]
                and db_row[7] == json_row["reason"]
                and db_row[8] == json_row["prev_hash"]
                and db_row[9] == json_row["hash"]
            )
            if not matches:
                return VerifyResult(
                    passed=False,
                    ok=False,
                    exit_code=1,
                    ledger_path=ledger_str,
                    db_path=db_str,
                    db_checked=True,
                    row_count=row_count,
                    last_hash=prev_hash,
                    fail_line=idx,
                    reason="sqlite_mismatch",
                    message=f"第 {idx} 行 SQLite 内容与 JSONL 不一致",
                )

    return VerifyResult(
        passed=True,
        ok=True,
        exit_code=0,
        ledger_path=ledger_str,
        db_path=db_str,
        db_checked=db_p is not None,
        row_count=row_count,
        last_hash=prev_hash,
        fail_line=None,
        reason="ok",
        message=f"ok: {row_count} row(s), chain intact",
    )
