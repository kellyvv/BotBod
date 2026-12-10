# Copyright 2026 BotBod Contributors
# SPDX-License-Identifier: Apache-2.0
"""BotBod BBPIX01 二进制像素资源包自主离线校验器。"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

ASSETS_DIR = Path(__file__).resolve().parent
if str(ASSETS_DIR) not in sys.path:
    sys.path.insert(0, str(ASSETS_DIR))

from pixel_pack import (  # noqa: E402
    MAX_PACK_BYTES,
    AvatarError,
    decode_pack,
    validate_pack,
)

DEFAULT_PACK_FILES: tuple[Path, ...] = (
    ASSETS_DIR / "dist" / "botbod_idle.bbpix",
    ASSETS_DIR / "dist" / "botbod_64.bbpix",
    ASSETS_DIR / "dist" / "botbod_96.bbpix",
)


def validate_bbpix_bytes(data: bytes) -> dict[str, Any]:
    """校验内存中的 BBPIX01 二进制包并执行完整往返解码核验。"""
    metadata = validate_pack(data)
    decoded = decode_pack(data)
    try:
        roundtrip_ok = decoded.size == (metadata["width"], metadata["height"]) and (
            decoded.mode == "RGBA"
        )
    finally:
        decoded.close()
    if not roundtrip_ok:
        raise AvatarError("decode_roundtrip_failed")

    enriched = dict(metadata)
    enriched["roundtrip_verified"] = True
    return enriched


def validate_bbpix_file(path: Path) -> dict[str, Any]:
    """读取并校验磁盘上的单个 `.bbpix` 文件。"""
    if path.is_symlink():
        raise AvatarError("symlink_not_allowed")

    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except OSError as exc:
        raise AvatarError("file_not_readable") from exc

    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise AvatarError("input_not_regular_file")
        if info.st_size > MAX_PACK_BYTES:
            raise AvatarError("invalid_pack_size")
        raw = handle.read(MAX_PACK_BYTES + 1)

    result = validate_bbpix_bytes(raw)
    result["path"] = path.as_posix()
    return result


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="校验一个或多个 BBPIX01 二进制像素资源包")
    parser.add_argument(
        "files",
        nargs="*",
        type=Path,
        help="待校验的 .bbpix 文件路径列表（留空时默认校验 dist/botbod_{idle,64,96}.bbpix）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    target_files = args.files if args.files else list(DEFAULT_PACK_FILES)

    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for file_path in target_files:
        try:
            results.append(validate_bbpix_file(file_path))
        except AvatarError as exc:
            errors.append({"path": file_path.as_posix(), "error": exc.code})
        except OSError as exc:
            errors.append({"path": file_path.as_posix(), "error": str(exc)})

    report = {
        "passed": len(errors) == 0,
        "checked_count": len(target_files),
        "results": results,
        "errors": errors,
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
