"""BotBod 自主超低功耗蓝牙挂件固件（firmware/botbod-zephyr）主机侧自动化测试套件。"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

FIRMWARE_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = FIRMWARE_DIR.parent.parent
VECTORS_FILE = REPO_ROOT / "spec" / "test-vectors" / "vectors" / "bbp_ble_frames.json"
SAFETY_CHECKER = FIRMWARE_DIR / "scripts" / "check_firmware_safety.py"

BASE_CFLAGS = [
    "-std=c99",
    "-Wall",
    "-Wextra",
    "-Werror",
    "-Werror=incompatible-pointer-types",
    "-fsanitize=address,undefined",
]


def _available_c_compilers() -> list[str]:
    compilers: list[str] = []
    for candidate in ("gcc", "clang"):
        if shutil.which(candidate):
            compilers.append(candidate)
    return compilers


def _compile_host_runner(
    compiler: str, tmp_path: Path, extra_flags: list[str] | None = None
) -> Path:
    binary = tmp_path / f"botbod_host_{compiler}_{len(extra_flags or [])}"
    cmd = [
        compiler,
        *BASE_CFLAGS,
        *(extra_flags or []),
        f"-I{FIRMWARE_DIR / 'include'}",
        str(FIRMWARE_DIR / "src" / "botbod_ble_proto.c"),
        str(FIRMWARE_DIR / "src" / "botbod_zephyr_app.c"),
        str(FIRMWARE_DIR / "tests" / "test_botbod_host.c"),
        "-o",
        str(binary),
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True)
    return binary


def test_independent_layout_and_uuid_alignment() -> None:
    """校验独立 Zephyr 工程文件完整、无符号链接、UUID 与规范向量逐字一致。"""
    required_files = [
        FIRMWARE_DIR / "CMakeLists.txt",
        FIRMWARE_DIR / "Kconfig",
        FIRMWARE_DIR / "prj.conf",
        FIRMWARE_DIR / "version.txt",
        FIRMWARE_DIR / "README.md",
        FIRMWARE_DIR / "include" / "botbod_ble_proto.h",
        FIRMWARE_DIR / "include" / "botbod_zephyr_app.h",
        FIRMWARE_DIR / "src" / "botbod_ble_proto.c",
        FIRMWARE_DIR / "src" / "botbod_zephyr_app.c",
        FIRMWARE_DIR / "src" / "main.c",
        SAFETY_CHECKER,
        FIRMWARE_DIR / "tests" / "Makefile",
        FIRMWARE_DIR / "tests" / "test_botbod_host.c",
    ]
    for path in required_files:
        assert path.is_file(), f"缺少必需交付文件：{path}"
        assert not path.is_symlink(), f"禁止出现符号链接：{path}"

    for item in FIRMWARE_DIR.rglob("*"):
        assert not item.is_symlink(), f"禁止在固件目录出现符号链接：{item}"

    assert (FIRMWARE_DIR / "version.txt").read_text(encoding="utf-8").strip() == "1.0.0"

    vectors = json.loads(VECTORS_FILE.read_text(encoding="utf-8"))
    proto_h = (FIRMWARE_DIR / "include" / "botbod_ble_proto.h").read_text(encoding="utf-8")
    assert vectors["gatt"]["adv_prefix"] in proto_h
    assert vectors["gatt"]["service_uuid"] in proto_h
    assert vectors["gatt"]["control_uuid"] in proto_h
    assert vectors["gatt"]["data_uuid"] in proto_h
    assert vectors["gatt"]["console_uuid"] in proto_h


@pytest.mark.parametrize("compiler", _available_c_compilers())
def test_host_c99_unit_suite_and_safe_hold_variants(compiler: str, tmp_path: Path) -> None:
    """使用 gcc/clang + ASan/UBSan 编译运行纯 C99 状态机与协议全量单元测试。"""
    default_bin = _compile_host_runner(compiler, tmp_path)
    res_default = subprocess.run([str(default_bin)], check=True, capture_output=True, text=True)
    assert "BOTBOD_ZEPHYR_HOST_TESTS_PASSED" in res_default.stdout

    safe_hold_bin = _compile_host_runner(compiler, tmp_path, ["-DCONFIG_BOTBOD_SAFE_HOLD=1"])
    res_safe = subprocess.run([str(safe_hold_bin)], check=True, capture_output=True, text=True)
    assert "BOTBOD_ZEPHYR_HOST_TESTS_PASSED" in res_safe.stdout


@pytest.mark.parametrize("compiler", _available_c_compilers())
def test_cross_language_bbp_ble_frame_vectors_byte_exact(compiler: str, tmp_path: Path) -> None:
    """直接读取 spec/test-vectors/vectors/bbp_ble_frames.json，逐条与 C99 编解码器对拍。"""
    runner = _compile_host_runner(compiler, tmp_path)
    vectors = json.loads(VECTORS_FILE.read_text(encoding="utf-8"))

    for item in vectors["frames"]["valid"]:
        proc = subprocess.run(
            [str(runner), "--decode-hex", item["raw_hex"]],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"合法向量 {item['name']} C 端解码失败：{proc.stdout}"
        got = json.loads(proc.stdout)
        assert got["ok"] is True
        assert got["reencoded_hex"] == item["raw_hex"]
        expected = item["decoded"]
        for key, val in expected.items():
            assert got[key] == val, f"向量 {item['name']} 字段 {key} 不一致：{got[key]} != {val}"

    for bad in vectors["frames"]["invalid_hex"]:
        proc = subprocess.run(
            [str(runner), "--decode-hex", bad["raw_hex"]],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0, f"非法向量 {bad['name']} 未被 C 端拒收"
        got = json.loads(proc.stdout)
        assert got["ok"] is False

    # 跨语言逐字节对拍 bb-ble-auth-v1 与 bb-ble-seal-v1 密码学确定性向量
    auth = vectors["auth_v1"]
    seal = vectors["seal_v1"]
    crypto_proc = subprocess.run(
        [
            str(runner),
            "--verify-crypto",
            seal["psk_hex"],
            seal["device_id"],
            seal["challenge_hex"],
            seal["device_nonce_hex"],
            seal["companion_nonce_hex"],
            str(seal["direction"]),
            str(seal["seq"]),
            seal["header_hex"],
            seal["plaintext_hex"],
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    c_got = json.loads(crypto_proc.stdout)
    assert c_got["auth_key_hex"] == auth["auth_key_hex"]
    assert c_got["proof_hex"] == auth["proof_hex"]
    assert c_got["enc_key_hex"] == seal["enc_key_hex"]
    assert c_got["mac_key_hex"] == seal["mac_key_hex"]
    assert c_got["ciphertext_hex"] == seal["ciphertext_hex"]


@pytest.mark.parametrize("compiler", _available_c_compilers())
def test_prototype_drift_blocked_by_werror(compiler: str, tmp_path: Path) -> None:
    """校验 -Werror=incompatible-pointer-types 阻断接口原型漂移。"""
    bad_c = tmp_path / "proto_drift.c"
    bad_c.write_text(
        '#include "botbod_zephyr_app.h"\n'
        "bool (*const g_bad_take)(int) = &bb_app_press_take;\n",
        encoding="utf-8",
    )
    bad_res = subprocess.run(
        [
            compiler,
            "-std=c99",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-Werror=incompatible-pointer-types",
            f"-I{FIRMWARE_DIR / 'include'}",
            "-c",
            str(bad_c),
            "-o",
            str(tmp_path / "proto_drift.o"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_res.returncode != 0
    assert "incompatible" in bad_res.stderr.lower()


def test_firmware_safety_scanner_passes_clean() -> None:
    """校验固件自身通过严格目录骨架与全量静态安全扫描。"""
    res = subprocess.run(
        [
            sys.executable,
            str(SAFETY_CHECKER),
            str(FIRMWARE_DIR),
            "--strict-layout",
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr or res.stdout
    payload = json.loads(res.stdout)
    assert payload["passed"] is True
    assert payload["violations"] == []


def test_firmware_safety_scanner_blocks_secret_leaks_and_bypasses(tmp_path: Path) -> None:
    """在隔离 tmp_path 动态构造秘密日志泄露、串口绕过及危险构建选项样本，验证精准拦截。"""

    def _run(target: Path) -> tuple[int, dict[str, object]]:
        res = subprocess.run(
            [sys.executable, str(SAFETY_CHECKER), str(target), "--format", "json"],
            capture_output=True,
            text=True,
            check=False,
        )
        return res.returncode, json.loads(res.stdout)

    # 1. 十六进制、格式标志符、动态宽度、数组下标与指针偏移秘密泄露
    leak_c = tmp_path / "secret_leaks.c"
    leak_c.write_text(
        "#include <stdint.h>\n"
        "struct ctx { uint8_t psk[32]; };\n"
        "void dump_bad(uint8_t key, const char *ble_token, struct ctx *ctx, int i) {\n"
        '    LOG_INF("%#08x", (unsigned int)key);\n'
        '    LOG_INF("%*.*s", 4, 8, ble_token);\n'
        '    LOG_INF("%02x", ctx->psk[i]);\n'
        '    LOG_INF("%s", ble_token + 2);\n'
        '    LOG_HEXDUMP_INF(ctx->psk, 8, "raw");\n'
        '    LOG_INF("safe 100%% count=%u", 1U);\n'
        "}\n",
        encoding="utf-8",
    )
    rc1, p1 = _run(leak_c)
    assert rc1 == 1
    assert len(p1["violations"]) == 5
    rules1 = [v["rule_id"] for v in p1["violations"]]
    assert rules1.count("LOG-SECRET-FORMAT") == 4
    assert rules1.count("LOG-HEXDUMP") == 1

    # 2. 串口前缀绕过（strncmp / memcmp / strstr / 下标）及未登记白名单命令拦截
    bad_console = tmp_path / "bad_console.c"
    bad_console.write_text(
        "#include <stdbool.h>\n"
        "#include <string.h>\n"
        "typedef enum { BB_CONSOLE_CLASS_CHANGE = 1 } cls_t;\n"
        "typedef struct { const char *word; cls_t c; } ent_t;\n"
        'static const ent_t k_bb_console_words[] = '
        '{ {"botbod status", BB_CONSOLE_CLASS_CHANGE} };\n'
        "bool dispatch_bad(const char *cmd) {\n"
        "    const char *p = cmd;\n"
        "    (void)k_bb_console_words;\n"
        '    if (strncmp(p, "bot", 3) == 0) return true;\n'
        '    if (memcmp(p, "bot", 3) == 0) return true;\n'
        '    if (strstr(p, "root") != NULL) return true;\n'
        "    if (p[0] == 'x') return true;\n"
        '    return strcmp(p, "botbod rogue") == 0;\n'
        "}\n",
        encoding="utf-8",
    )
    rc2, p2 = _run(bad_console)
    assert rc2 == 1
    rules2 = [v["rule_id"] for v in p2["violations"]]
    assert rules2.count("CONSOLE-PREFIX-MATCH") == 4
    assert "CONSOLE-UNCLASSIFIED-WORD" in rules2

    # 3. CMake 危险警告降级与缺失路径隔离拦截
    bad_cmake_dir = tmp_path / "bad_cmake"
    bad_cmake_dir.mkdir()
    (bad_cmake_dir / "CMakeLists.txt").write_text(
        "target_compile_options(app PRIVATE -Wno-error=incompatible-pointer-types -w)\n",
        encoding="utf-8",
    )
    rc3, p3 = _run(bad_cmake_dir)
    assert rc3 == 1
    rules3 = {v["rule_id"] for v in p3["violations"]}
    assert "CMAKE-PATH-ISOLATION" in rules3
    assert "CMAKE-UNSAFE-WARNING-FLAG" in rules3
