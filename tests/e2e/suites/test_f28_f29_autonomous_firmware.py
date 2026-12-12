"""F28/F29 纯自主原生 ESP32 与 Zephyr 蓝牙固件工程端到端黑盒测试套件。

覆盖用例清单（共 10 条）：
- F28/F29 第 1 层（6 条）：
  - TC-F28-L1-01：firmware/botbod-esp32 原生工程骨架、分区表 NVS [0x11000, 0x1D000) 保护与安全基线
  - TC-F28-L1-02：firmware/botbod-esp32 零 --wrap 劫持与零外部依赖，主机侧 C11 硬件核心桩测试全绿
  - TC-F28-L1-03：web/firmware/botbod-waveshare-s3-175c 交叉编译产出四段镜像完整性与 NVS 避让核验
  - TC-F29-L1-01：firmware/botbod-zephyr 独立工程骨架、BBP-BLE/1.0 UUID 对齐与版本号一致
  - TC-F29-L1-02：firmware/botbod-zephyr 纯 C99 + ASan/UBSan 编译运行与安全保持宏双变体全绿
  - TC-F29-L1-03：firmware/botbod-zephyr 跨语言 BBP-BLE/1.0 帧向量逐字节对拍与安全扫描器零违规
- F28/F29 第 2 层（4 条）：
  - TC-F28-L2-01：侵犯 [0x11000, 0x1D000) NVS 保护区或合并全片镜像清单被严格拦截
  - TC-F29-L2-01：函数原型漂移被 -Werror=incompatible-pointer-types 编译期硬阻断
  - TC-F29-L2-02：check_firmware_safety.py 精准拦截敏感变量日志泄露、串口前缀绕过与危险警告屏蔽
  - TC-F29-L2-03：C99 解析器拒收全部非法 BBP-BLE 帧向量（错魔数、超长、非零保留位）
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.drivers.c99_runner import C99Runner
from tests.e2e.drivers.cli_and_web_driver import (
    CliAndWebDriver,
    validate_nvs_partition_manifest,
)

# ==============================================================================
# 第 1 层：纯自主 ESP32 与 Zephyr 固件核心能力测试（6 条）
# ==============================================================================


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_tc_f28_l1_01_botbod_esp32_layout_partitions_and_sdkconfig(repo_root: Path) -> None:
    """TC-F28-L1-01：校验 firmware/botbod-esp32 原生工程骨架、NVS 分区保护与 TLS/唤醒词安全配置。"""
    esp_dir = repo_root / "firmware" / "botbod-esp32"
    required = [
        esp_dir / "CMakeLists.txt",
        esp_dir / "partitions.csv",
        esp_dir / "sdkconfig.defaults",
        esp_dir / "version.txt",
        esp_dir / "scripts" / "build_waveshare_175c.sh",
        esp_dir / "main" / "app_main.c",
        esp_dir / "main" / "board_hal.h",
        esp_dir / "main" / "board_waveshare_s3_175c.c",
        esp_dir / "main" / "botbod_net_bbp.c",
        esp_dir / "main" / "botbod_serial_console.c",
        esp_dir / "components" / "bbp_lite" / "CMakeLists.txt",
        esp_dir / "components" / "botbod_bbhd" / "CMakeLists.txt",
        esp_dir / "components" / "botbod_core" / "CMakeLists.txt",
    ]
    for path in required:
        assert path.is_file(), f"缺少原生 ESP32 固件必需文件: {path}"
        assert not path.is_symlink(), f"原生 ESP32 固件禁止符号链接: {path}"

    ver = (esp_dir / "version.txt").read_text(encoding="utf-8").strip()
    assert ver, "version.txt 不能为空"

    partitions = (esp_dir / "partitions.csv").read_text(encoding="utf-8")
    assert "0x11000" in partitions and "0xC000" in partitions, "NVS 必须锁定 [0x11000, 0x1D000)"
    assert "0x1D000" in partitions and "otadata" in partitions
    assert "ota_0" in partitions and "ota_1" in partitions and "0x20000" in partitions

    sdk_cfg = (esp_dir / "sdkconfig.defaults").read_text(encoding="utf-8")
    assert 'CONFIG_IDF_TARGET="esp32s3"' in sdk_cfg
    assert "CONFIG_PARTITION_TABLE_OFFSET=0x10000" in sdk_cfg
    assert "CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y" in sdk_cfg
    assert "CONFIG_ESP_TLS_INSECURE=n" in sdk_cfg
    assert "# CONFIG_BOTBOD_WAKEWORD_ENABLE is not set" in sdk_cfg


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_tc_f28_l1_02_botbod_esp32_no_wrap_and_host_harness_passes(
    repo_root: Path,
    tmp_path: Path,
    c99_runner: C99Runner,
) -> None:
    """TC-F28-L1-02：确认原生 ESP32 工程零 --wrap 链接劫持并编译通过主机侧硬件核心测试桩。"""
    esp_dir = repo_root / "firmware" / "botbod-esp32"
    assets_dist = repo_root / "firmware" / "assets" / "dist"

    for path in esp_dir.rglob("*"):
        if (
            not path.is_file()
            or "build" in path.parts
            or "managed_components" in path.parts
            or path.suffix not in {".c", ".h", ".txt", ".cmake", ".csv", ".defaults", ".sh"}
        ):
            continue
        lower = path.read_text(encoding="utf-8").lower()
        assert "--wrap=" not in lower, f"原生工程禁止使用 --wrap 链接劫持: {path}"

    build_sh = esp_dir / "scripts" / "build_waveshare_175c.sh"
    syntax = subprocess.run(
        ["bash", "-n", str(build_sh)], capture_output=True, text=True, check=False
    )
    assert syntax.returncode == 0, syntax.stderr

    out_bin = tmp_path / "host_esp32_harness"
    comp = c99_runner.compile(
        [
            esp_dir / "tests" / "host_esp32_harness.c",
            esp_dir / "components" / "botbod_bbhd" / "src" / "botbod_bbhd_engine.c",
            esp_dir / "components" / "botbod_bbhd" / "src" / "botbod_bbpix.c",
            esp_dir / "components" / "botbod_core" / "src" / "botbod_prov_core.c",
            esp_dir / "components" / "botbod_core" / "src" / "botbod_ui_core.c",
            esp_dir / "components" / "botbod_core" / "src" / "botbod_ws_reasm.c",
            esp_dir / "components" / "botbod_core" / "src" / "botbod_mdns_core.c",
            esp_dir / "components" / "botbod_core" / "src" / "botbod_portal_core.c",
        ],
        out_bin,
        include_dirs=[
            esp_dir / "components" / "botbod_bbhd" / "include",
            esp_dir / "components" / "botbod_core" / "include",
        ],
        extra_flags=["-std=c11"],
        link_libs=["m", "pthread"],
        sanitizers=False,
    )
    assert comp.succeeded, comp.stderr

    run_res = c99_runner.run(
        out_bin,
        args=[
            str(assets_dist / "botbod_idle.bbpix"),
            str(assets_dist / "starling_fluff_466.bbhd"),
            str(assets_dist / "starling_fluff_466_jpg.bbhd"),
        ],
    )
    assert run_res.returncode == 0, run_res.stderr or run_res.stdout
    assert "PASS: botbod-esp32 host C99 harness" in run_res.stdout


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_tc_f28_l1_03_web_exported_esp32_firmware_manifest_and_bins_valid(
    repo_root: Path,
) -> None:
    """TC-F28-L1-03：核验导出至 web/firmware/botbod-waveshare-s3-175c/ 的实编译镜像与 NVS 避让。"""
    fw_dir = repo_root / "web" / "firmware" / "botbod-waveshare-s3-175c"
    manifest_path = fw_dir / "manifest.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    # 校验 NVS 分区保护区 [0x11000, 0x1D000)（大小 0xC000）绝不被覆盖
    errors = validate_nvs_partition_manifest(manifest, nvs_offset=0x11000, nvs_size=0xC000)
    assert not errors, f"导出固件清单违反 NVS 保护红线: {errors}"

    builds = manifest.get("builds", [])
    assert len(builds) == 1 and builds[0].get("chipFamily") == "ESP32-S3"
    parts = builds[0]["parts"]
    expected_core_files = {
        "bootloader.bin",
        "partition-table.bin",
        "ota_data_initial.bin",
        "botbod-esp32.bin",
    }
    actual_files = {p["path"] for p in parts}
    assert expected_core_files <= actual_files, (
        f"导出固件清单缺少核心分片: {expected_core_files - actual_files}"
    )

    # 附加媒体分片须为合法 .bbdv 且严格落于 0xC20000 媒体分区且不超 19 MiB 上限
    extra_parts = [p for p in parts if p["path"] not in expected_core_files]
    for extra in extra_parts:
        assert str(extra["path"]).endswith(".bbdv"), f"未知额外固件分片: {extra['path']}"
        assert int(extra["offset"]) == 0xC20000, f"媒体分片偏移异常: {extra}"
        assert 0 < int(extra["size"]) <= 19 * 1024 * 1024

    for part in parts:
        assert int(part["size"]) > 0, f"分片声明大小无效: {part}"

    # 公开仓库按设计通过 GitHub Releases 分发 .bin/.bbdv；
    # 若本地已拉取或编译全部二进制则逐个核对精确字节数，否则校验发布拉取脚本已全量登记。
    present_flags = [(fw_dir / part["path"]).is_file() for part in parts]
    if any(present_flags):
        for part in parts:
            bin_path = fw_dir / part["path"]
            assert bin_path.is_file(), f"缺少导出二进制镜像: {bin_path}"
            assert bin_path.stat().st_size == int(part["size"]), (
                f"镜像 {part['path']} 实际字节数与 manifest.json 声明不符"
            )
    else:
        fetch_script_path = repo_root / "scripts" / "fetch_release_assets.sh"
        assert fetch_script_path.is_file(), (
            f"缺少导出二进制镜像且无发布拉取脚本: {fetch_script_path}"
        )
        fetch_script = fetch_script_path.read_text(encoding="utf-8")
        for part in parts:
            assert f'"{part["path"]}"' in fetch_script, (
                f"发布拉取脚本未登记分片资产: {part['path']}"
            )


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_tc_f29_l1_01_botbod_zephyr_layout_and_ble_uuid_alignment(repo_root: Path) -> None:
    """TC-F29-L1-01：核验 firmware/botbod-zephyr 独立工程文件完整且与 BBP-BLE/1.0 UUID 一致。"""
    z_dir = repo_root / "firmware" / "botbod-zephyr"
    vectors_path = repo_root / "spec" / "test-vectors" / "vectors" / "bbp_ble_frames.json"
    vectors = json.loads(vectors_path.read_text(encoding="utf-8"))

    required = [
        z_dir / "CMakeLists.txt",
        z_dir / "Kconfig",
        z_dir / "prj.conf",
        z_dir / "version.txt",
        z_dir / "include" / "botbod_ble_proto.h",
        z_dir / "include" / "botbod_zephyr_app.h",
        z_dir / "src" / "botbod_ble_proto.c",
        z_dir / "src" / "botbod_zephyr_app.c",
        z_dir / "scripts" / "check_firmware_safety.py",
        z_dir / "tests" / "test_botbod_host.c",
    ]
    for path in required:
        assert path.is_file(), f"缺少自主 Zephyr 固件必需文件: {path}"
        assert not path.is_symlink()

    proto_h = (z_dir / "include" / "botbod_ble_proto.h").read_text(encoding="utf-8")
    for field in ("adv_prefix", "service_uuid", "control_uuid", "data_uuid", "console_uuid"):
        assert vectors["gatt"][field] in proto_h, f"头文件缺少规范字段 {field}"


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_tc_f29_l1_02_botbod_zephyr_c99_host_suite_and_safe_hold(
    repo_root: Path,
    tmp_path: Path,
    c99_runner: C99Runner,
) -> None:
    """TC-F29-L1-02：使用严格 C99 + ASan/UBSan 编译运行默认及 SAFE_HOLD 双变体测试全绿。"""
    z_dir = repo_root / "firmware" / "botbod-zephyr"
    sources = [
        z_dir / "src" / "botbod_ble_proto.c",
        z_dir / "src" / "botbod_zephyr_app.c",
        z_dir / "tests" / "test_botbod_host.c",
    ]

    for tag, defines in (("default", None), ("safe_hold", {"CONFIG_BOTBOD_SAFE_HOLD": "1"})):
        exe = tmp_path / f"zephyr_host_{tag}"
        comp = c99_runner.compile(
            sources,
            exe,
            include_dirs=[z_dir / "include"],
            defines=defines,
            sanitizers=True,
        )
        assert comp.succeeded, f"编译 {tag} 失败: {comp.stderr}"
        run_res = c99_runner.run(exe)
        assert run_res.returncode == 0, run_res.stderr or run_res.stdout
        assert "BOTBOD_ZEPHYR_HOST_TESTS_PASSED" in run_res.stdout


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_tc_f29_l1_03_zephyr_cross_language_vectors_and_safety_gate(
    repo_root: Path,
    tmp_path: Path,
    c99_runner: C99Runner,
) -> None:
    """TC-F29-L1-03：C99 编解码器逐条通过 BBP-BLE/1.0 合法向量且静态安全扫描器零违规。"""
    z_dir = repo_root / "firmware" / "botbod-zephyr"
    exe = tmp_path / "zephyr_vec_runner"
    c99_runner.compile(
        [
            z_dir / "src" / "botbod_ble_proto.c",
            z_dir / "src" / "botbod_zephyr_app.c",
            z_dir / "tests" / "test_botbod_host.c",
        ],
        exe,
        include_dirs=[z_dir / "include"],
        sanitizers=True,
    )

    vectors = json.loads(
        (repo_root / "spec" / "test-vectors" / "vectors" / "bbp_ble_frames.json").read_text(
            encoding="utf-8"
        )
    )
    for item in vectors["frames"]["valid"]:
        proc = c99_runner.run(exe, args=["--decode-hex", item["raw_hex"]])
        assert proc.returncode == 0, f"合法向量 {item['name']} C99 解码失败: {proc.stdout}"
        got = json.loads(proc.stdout)
        assert got["ok"] is True
        assert got["reencoded_hex"] == item["raw_hex"]

    # 运行 check_firmware_safety.py --strict-layout 门控
    scanner = z_dir / "scripts" / "check_firmware_safety.py"
    scan_res = subprocess.run(
        [sys.executable, str(scanner), str(z_dir), "--strict-layout", "--format", "json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert scan_res.returncode == 0, scan_res.stderr or scan_res.stdout
    report = json.loads(scan_res.stdout)
    assert report["passed"] is True
    assert report["violations"] == []


# ==============================================================================
# 第 2 层：边界防护与静态安全反例测试（4 条）
# ==============================================================================


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_tc_f28_l2_01_nvs_overlap_and_merged_manifest_rejected() -> None:
    """TC-F28-L2-01：覆盖 [0x11000, 0x1D000) NVS 区或单段 0x0 合并镜像清单被严格拒收。"""
    overlap_manifest: dict[str, Any] = {
        "builds": [
            {
                "chipFamily": "ESP32-S3",
                "parts": [
                    {"path": "bootloader.bin", "offset": 0, "size": 21296},
                    {"path": "bad_nvs.bin", "offset": 0x11000, "size": 0xC000},
                ],
            }
        ]
    }
    errs1 = validate_nvs_partition_manifest(overlap_manifest, nvs_offset=0x11000, nvs_size=0xC000)
    assert errs1, "覆盖 NVS 区域的清单必须被拒绝"

    merged_manifest: dict[str, Any] = {
        "builds": [
            {
                "chipFamily": "ESP32-S3",
                "parts": [{"path": "merged-flash.bin", "offset": 0, "size": 4194304}],
            }
        ]
    }
    errs2 = validate_nvs_partition_manifest(merged_manifest, nvs_offset=0x11000, nvs_size=0xC000)
    assert errs2, "合并全片镜像清单必须被拒绝"


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_tc_f29_l2_01_prototype_drift_blocked_by_werror(
    repo_root: Path,
    tmp_path: Path,
    c99_runner: C99Runner,
) -> None:
    """TC-F29-L2-01：恶意或意外函数原型漂移被 -Werror=incompatible-pointer-types 硬阻断。"""
    z_dir = repo_root / "firmware" / "botbod-zephyr"
    bad_src = tmp_path / "drift.c"
    bad_src.write_text(
        '#include "botbod_zephyr_app.h"\n'
        "bool (*const g_bad_ptr)(int) = &bb_app_press_take;\n",
        encoding="utf-8",
    )
    res = c99_runner.compile(
        [bad_src],
        tmp_path / "drift.o",
        include_dirs=[z_dir / "include"],
        extra_flags=["-Werror=incompatible-pointer-types"],
        compile_only=True,
        sanitizers=False,
        check=False,
    )
    assert not res.succeeded
    assert "incompatible" in res.stderr.lower()


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_tc_f29_l2_02_safety_scanner_blocks_secret_logs_and_console_bypass(
    repo_root: Path,
    tmp_path: Path,
    cli_driver: CliAndWebDriver,
) -> None:
    """TC-F29-L2-02：验证 check_firmware_safety.py 精准拦截秘密日志泄露、串口绕过与危险编译标志。"""
    del cli_driver
    scanner = repo_root / "firmware" / "botbod-zephyr" / "scripts" / "check_firmware_safety.py"

    sandbox = tmp_path / "unsafe_fw"
    sandbox.mkdir()
    (sandbox / "bad.c").write_text(
        "#include <stdint.h>\n"
        "#include <string.h>\n"
        "void bad_fn(const char *ble_token, const char *cmd, uint8_t psk[32]) {\n"
        '    LOG_INF("%s", ble_token);\n'
        '    LOG_HEXDUMP_INF(psk, 16, "k");\n'
        '    if (strncmp(cmd, "bot", 3) == 0) return;\n'
        "}\n",
        encoding="utf-8",
    )
    (sandbox / "CMakeLists.txt").write_text(
        "target_compile_options(app PRIVATE -Wno-error=incompatible-pointer-types -w)\n",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [sys.executable, str(scanner), str(sandbox), "--format", "json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    assert data["passed"] is False
    rule_ids = {v["rule_id"] for v in data["violations"]}
    assert {
        "LOG-SECRET-FORMAT",
        "LOG-HEXDUMP",
        "CONSOLE-PREFIX-MATCH",
        "CMAKE-PATH-ISOLATION",
        "CMAKE-UNSAFE-WARNING-FLAG",
    }.issubset(rule_ids)


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_tc_f29_l2_03_zephyr_c99_rejects_all_invalid_bbp_ble_vectors(
    repo_root: Path,
    tmp_path: Path,
    c99_runner: C99Runner,
) -> None:
    """TC-F29-L2-03：C99 帧解码器必须全部拒收 spec/test-vectors 中的非法 BBP-BLE 帧向量。"""
    z_dir = repo_root / "firmware" / "botbod-zephyr"
    exe = tmp_path / "zephyr_invalid_runner"
    c99_runner.compile(
        [
            z_dir / "src" / "botbod_ble_proto.c",
            z_dir / "src" / "botbod_zephyr_app.c",
            z_dir / "tests" / "test_botbod_host.c",
        ],
        exe,
        include_dirs=[z_dir / "include"],
        sanitizers=True,
    )

    vectors = json.loads(
        (repo_root / "spec" / "test-vectors" / "vectors" / "bbp_ble_frames.json").read_text(
            encoding="utf-8"
        )
    )
    invalid_cases = vectors["frames"]["invalid_hex"]
    assert len(invalid_cases) >= 4
    for bad in invalid_cases:
        proc = c99_runner.run(exe, args=["--decode-hex", bad["raw_hex"]])
        assert proc.returncode != 0, f"非法向量 {bad['name']} 未被 C99 拒收"
        got = json.loads(proc.stdout)
        assert got["ok"] is False
