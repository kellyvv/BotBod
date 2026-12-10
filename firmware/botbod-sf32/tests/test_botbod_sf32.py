# Copyright (c) BotBod Contributors
# SPDX-License-Identifier: Apache-2.0
"""BotBod SF32LB52-ULP 固件主机侧验证：分区表边界检查 + 纯 C11 核心引擎回归。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

SF32_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = SF32_DIR.parents[1]
PTAB_PATH = SF32_DIR / "project" / "sf32lb52-lchspi-ulp_hcpu" / "ptab.json"


def test_ptab_layout_non_overlapping_within_16mb() -> None:
    ptab = json.loads(PTAB_PATH.read_text(encoding="utf-8"))
    flash2 = next(item for item in ptab if item["mem"] == "flash2")
    assert int(flash2["base"], 16) == 0x12000000

    intervals: list[tuple[int, int, str]] = []
    media_region = None
    for reg in flash2["regions"]:
        off = int(reg["offset"], 16)
        size = int(reg["max_size"], 16)
        tag = ",".join(reg.get("tags", []))
        assert size > 0
        assert off + size <= 16 * 1024 * 1024, f"分区越界 16MB: {tag}"
        intervals.append((off, off + size, tag))
        if "BOTBOD_MEDIA_REGION" in reg.get("tags", []):
            media_region = (off, size)

    intervals.sort()
    for (s0, e0, t0), (s1, e1, t1) in zip(intervals, intervals[1:], strict=False):
        assert e0 <= s1, f"分区重叠: {t0} [{s0:#x},{e0:#x}) 与 {t1} [{s1:#x},{e1:#x})"

    assert media_region is not None
    assert media_region[0] == 0x00400000
    assert media_region[1] >= 11 * 1024 * 1024


def test_host_c11_engine(tmp_path: Path) -> None:
    exe = tmp_path / "test_host_sf32"
    cmd = [
        "cc",
        "-std=c11",
        "-O2",
        "-Wall",
        "-Wextra",
        "-Werror",
        f"-I{SF32_DIR / 'include'}",
        str(SF32_DIR / "src" / "botbod_bbdv_codec.c"),
        str(SF32_DIR / "src" / "botbod_sf32_imu.c"),
        str(SF32_DIR / "src" / "botbod_sf32_player.c"),
        str(SF32_DIR / "tests" / "test_host_sf32.c"),
        "-lm",
        "-o",
        str(exe),
    ]
    subprocess.run(cmd, check=True)
    run_cmd = [str(exe)]
    bbdv = REPO_ROOT / "var" / "sf32" / "starling_fluff_388.bbdv"
    if bbdv.exists():
        run_cmd.append(str(bbdv))
    proc = subprocess.run(run_cmd, check=True, capture_output=True, text=True)
    assert "[PASS] IMU" in proc.stdout
