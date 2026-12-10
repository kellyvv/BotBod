"""BotBod 防篡改审计账本离线命令行校验工具。"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from typing import NoReturn

from botbod_hub.security.ledger import VerifyResult, verify_ledger


class _CliArgumentParser(argparse.ArgumentParser):
    """确保参数缺失或错误时稳定以退出码 2 退出。"""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        print(f"参数错误: {message}", file=sys.stderr)
        raise SystemExit(2)


def _build_parser() -> _CliArgumentParser:
    parser = _CliArgumentParser(
        prog="python3 -m botbod_hub.audit_cli",
        description="BotBod 防篡改哈希链审计账本离线校验工具",
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    verify_parser = subparsers.add_parser(
        "verify",
        help="校验 JSONL 审计账本哈希链连续性、脱敏状态与可选 SQLite WAL 一致性",
    )
    verify_parser.add_argument(
        "--ledger",
        required=True,
        help="待核验的 JSONL 审计账本文件路径",
    )
    verify_parser.add_argument(
        "--db",
        required=False,
        default=None,
        help="可选同步核验的 SQLite WAL 数据库路径",
    )
    verify_parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="输出格式（text 或 json）",
    )
    return parser


def _format_result(result: VerifyResult, output_format: str) -> str:
    if output_format == "json":
        payload = {
            "passed": result.passed,
            "ok": result.ok,
            "ledger_path": result.ledger_path,
            "db_path": result.db_path,
            "db_checked": result.db_checked,
            "row_count": result.row_count,
            "last_hash": result.last_hash,
            "fail_line": result.fail_line,
            "reason": result.reason,
            "message": result.message,
        }
        return json.dumps(payload, ensure_ascii=False)
    prefix = "PASS" if result.passed else "FAIL"
    return f"{prefix}: {result.message}"


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口：返回 0（通过）、1（篡改/空文件/脱敏失败）或 2（参数/路径错误）。"""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.subcommand == "verify":
        result = verify_ledger(args.ledger, db_path=args.db)
        print(_format_result(result, args.format))
        return result.exit_code

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
