"""BBP-Lite 4G C99 协议核主机侧 Schema 与确定性测试向量自动对拍测试。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

MODULE_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = MODULE_DIR.parents[1]
SPEC_DIR = REPO_ROOT / "spec"
BBP_SPEC_DIR = SPEC_DIR / "bbp-lite" / "v1"
VECTORS_PATH = SPEC_DIR / "test-vectors" / "vectors" / "bbp_lite_primitives.json"
CLI_BIN = MODULE_DIR / "build" / "bbp_cli"


@pytest.fixture(scope="module")
def bbp_cli_bin() -> Path:
    """确保主机侧 bbp_cli 与 C99 单元测试均已通过最新编译构建。"""
    subprocess.run(
        ["make", "-C", str(MODULE_DIR), "all"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert CLI_BIN.is_file()
    return CLI_BIN


def test_c99_cli_all_16_primitives_match_frozen_schema(bbp_cli_bin: Path) -> None:
    """验证 C99 协议核生成的全部 16 种控制原语 100% 通过冻结 JSON Schema。"""
    env_schema = json.loads((BBP_SPEC_DIR / "envelope.schema.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator(env_schema)

    proc = subprocess.run(
        [str(bbp_cli_bin), "emit-all-primitives"],
        check=True,
        capture_output=True,
        text=True,
    )
    lines = [line for line in proc.stdout.strip().splitlines() if line.strip()]
    assert len(lines) == 16

    seen_types: set[str] = set()
    for line in lines:
        obj = json.loads(line)
        validator.validate(obj)
        seen_types.add(obj["type"])

        # 再经 C99 解码器自校验一次
        check_proc = subprocess.run(
            [str(bbp_cli_bin), "validate-envelope"],
            input=line,
            check=True,
            capture_output=True,
            text=True,
        )
        res = json.loads(check_proc.stdout)
        assert res["valid"] is True
        assert res["type"] == obj["type"]

    expected_types = set(env_schema["properties"]["type"]["enum"])
    assert seen_types == expected_types


def test_c99_cli_validates_official_test_vectors(bbp_cli_bin: Path) -> None:
    """将官方测试向量正反例全部投入 C99 解码器核对。"""
    vec = json.loads(VECTORS_PATH.read_text(encoding="utf-8"))

    for item in vec["valid_envelopes"]:
        raw = json.dumps(item, ensure_ascii=False, sort_keys=True)
        proc = subprocess.run(
            [str(bbp_cli_bin), "validate-envelope"],
            input=raw,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, f"合法向量被拒: {item['type']} -> {proc.stderr}"

    for bad in vec["invalid_envelopes"]:
        raw = json.dumps(bad["data"], ensure_ascii=False)
        proc = subprocess.run(
            [str(bbp_cli_bin), "validate-envelope"],
            input=raw,
            capture_output=True,
            text=True,
        )
        assert proc.returncode != 0, f"非法向量未被拒: {bad['name']}"

    oversize_raw = json.dumps(vec["guide_utf8_cjk_oversize"], ensure_ascii=False)
    proc_oversize = subprocess.run(
        [str(bbp_cli_bin), "validate-envelope"],
        input=oversize_raw,
        capture_output=True,
        text=True,
    )
    assert proc_oversize.returncode != 0


def test_c99_cli_audio_headers_match_official_vectors(bbp_cli_bin: Path) -> None:
    """对拍官方 16 字节大端二进制音频帧头正反向量与 Schema。"""
    vec = json.loads(VECTORS_PATH.read_text(encoding="utf-8"))
    hdr_schema = json.loads(
        (BBP_SPEC_DIR / "audio-frame-header.schema.json").read_text(encoding="utf-8")
    )
    validator = Draft202012Validator(hdr_schema)

    for item in vec["audio_frame_headers"]["valid"]:
        proc = subprocess.run(
            [str(bbp_cli_bin), "decode-audio-header", item["header_hex"]],
            check=True,
            capture_output=True,
            text=True,
        )
        decoded = json.loads(proc.stdout)
        validator.validate(decoded)
        assert decoded == item["decoded"]

    # 测试反向打包字节与正例 2 完全一致
    repack = subprocess.run(
        [
            str(bbp_cli_bin),
            "emit-audio-header",
            "--codec",
            "lc3",
            "--rate",
            "24000",
            "--channels",
            "1",
            "--frame-ms",
            "10",
            "--payload-len",
            "60",
            "--seq",
            "12",
            "--ts-ms",
            "120",
            "--eos",
            "--offline",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert repack.stdout.strip() == "424213020211003c0000000c00000078"

    for bad in vec["audio_frame_headers"]["invalid_headers_hex"]:
        proc_bad = subprocess.run(
            [str(bbp_cli_bin), "decode-audio-header", bad["header_hex"]],
            capture_output=True,
            text=True,
        )
        assert proc_bad.returncode != 0, f"非法音频帧头未被拒: {bad['name']}"


def test_c99_cli_offline_queue_simulation(bbp_cli_bin: Path) -> None:
    """验证 CLI 模拟断网满队列溢出计数与重连防丢确认。"""
    proc = subprocess.run(
        [str(bbp_cli_bin), "simulate-offline", "--capacity", "3", "--push", "5"],
        check=True,
        capture_output=True,
        text=True,
    )
    summary = json.loads(proc.stdout)
    assert summary == {
        "capacity": 3,
        "pushed": 5,
        "overflow_count": 2,
        "acked": 3,
        "remaining_count": 0,
        "remaining_bytes": 0,
    }


def test_c99_cli_rejects_integer_overflow_and_narrowing(bbp_cli_bin: Path) -> None:
    """验证 CLI 严格拦截整型窄化回绕、uint64 溢出与非十进制格式。"""
    bad_cases = [
        ["emit-audio-header", "--channels", "257"],
        ["emit-audio-header", "--frame-ms", "276"],
        ["emit-audio-header", "--payload-len", "65616"],
        ["emit-audio-header", "--rate", "4294983296"],
        ["emit-audio-header", "--seq", "4294967296"],
        ["emit-audio-header", "--ts-ms", "4294967296"],
        ["emit-audio-header", "--seq", "99999999999999999999999"],
        ["emit-manifest", "--seq", "99999999999999999999999"],
        ["emit-manifest", "--seq", "+1"],
        ["emit-manifest", "--seq", "-1"],
        ["emit-manifest", "--seq", "0x10"],
        ["emit-manifest", "--seq", ""],
        ["emit-manifest", "--seq", "12abc"],
        ["emit-manifest", "--seq", " 12"],
        ["simulate-offline", "--capacity", "99999999999999999999999"],
        ["simulate-offline", "--push", "99999999999999999999999"],
    ]
    for args in bad_cases:
        proc = subprocess.run(
            [str(bbp_cli_bin), *args],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 2, f"越界或非法整数参数未被拦截: {args}"
        assert proc.stderr.strip(), f"缺少错误输出: {args}"

    # 合法 uint64 最大边界应正常放行
    ok_proc = subprocess.run(
        [str(bbp_cli_bin), "emit-manifest", "--seq", "18446744073709551615"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(ok_proc.stdout)["seq"] == 18446744073709551615


def test_c99_cli_validate_envelope_rejects_stdin_buffer_overflow(bbp_cli_bin: Path) -> None:
    """验证 validate-envelope 不误拒 131072B 合法报文且绝不截断放行超限载荷。"""
    base_json = (
        b'{"version":"1.0","type":"turn.cancel","id":"cli-overflow-check",'
        b'"ts":1796335200000,"seq":1,"payload":{"turn_id":"t-1","reason":"abort"}}'
    )

    # 131072 字节合法报文应被完整接收并通过
    exact_128k = b" " * (131072 - len(base_json)) + base_json
    assert len(exact_128k) == 131072
    ok_proc = subprocess.run(
        [str(bbp_cli_bin), "validate-envelope"],
        input=exact_128k,
        capture_output=True,
    )
    assert ok_proc.returncode == 0
    assert json.loads(ok_proc.stdout.decode("utf-8"))["valid"] is True

    # 超出 262143 字节静态输入上限并附带尾随垃圾时必须直接拒收
    overflow_with_garbage = (
        b" " * (262143 - len(base_json)) + base_json + b"GARBAGE_TRAILING_ATTACK"
    )
    bad_proc = subprocess.run(
        [str(bbp_cli_bin), "validate-envelope"],
        input=overflow_with_garbage,
        capture_output=True,
    )
    assert bad_proc.returncode == 2
    assert bad_proc.stderr.strip()

    # 纯合法超限填充超出上限也必须报错拒收，禁止腰斩误报其他结果
    overflow_valid_shape = b" " * (262144 - len(base_json)) + base_json
    bad_shape_proc = subprocess.run(
        [str(bbp_cli_bin), "validate-envelope"],
        input=overflow_valid_shape,
        capture_output=True,
    )
    assert bad_shape_proc.returncode == 2
    assert bad_shape_proc.stderr.strip()


def test_c99_cli_rejects_missing_values_unknown_flags_and_extra_args(bbp_cli_bin: Path) -> None:
    """验证全部子命令严格拦截缺值选项、未知选项与多余位置参数。"""
    invalid_invocations = [
        ["emit-manifest", "--node-id"],
        ["emit-manifest", "--bot-id"],
        ["emit-manifest", "--guide"],
        ["emit-manifest", "--seq"],
        ["emit-manifest", "--unknown-flag"],
        ["emit-manifest", "extra-pos"],
        ["emit-turn-start", "--turn-id"],
        ["emit-turn-start", "--bot-id"],
        ["emit-turn-start", "--bogus"],
        ["emit-turn-start", "extra-pos"],
        ["emit-audio-header", "--codec"],
        ["emit-audio-header", "--rate"],
        ["emit-audio-header", "--channels"],
        ["emit-audio-header", "--frame-ms"],
        ["emit-audio-header", "--payload-len"],
        ["emit-audio-header", "--seq"],
        ["emit-audio-header", "--ts-ms"],
        ["emit-audio-header", "--unknown"],
        ["emit-audio-header", "extra-pos"],
        ["simulate-offline", "--capacity"],
        ["simulate-offline", "--push"],
        ["simulate-offline", "--unknown"],
        ["simulate-offline", "extra-pos"],
        ["emit-all-primitives", "--unknown"],
        ["emit-all-primitives", "extra-pos"],
        ["validate-envelope", "--unknown"],
        ["decode-audio-header", "42421001011200500000000000000000", "--extra"],
    ]
    for args in invalid_invocations:
        proc = subprocess.run(
            [str(bbp_cli_bin), *args],
            input="",
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 2, f"无效参数调用未被拦截: {args}"
        assert proc.stderr.strip(), f"缺少错误提示: {args}"


def test_c99_cli_rejects_oversize_cstr_without_truncation(bbp_cli_bin: Path) -> None:
    """验证 CLI 超长字符串参数直接报错拒收，禁止静默截断或腰斩多字节字符。"""
    oversize_cases = [
        ["emit-manifest", "--guide", "A" * 4097],
        ["emit-manifest", "--guide", "汉" * 1366],  # 4098 字节 UTF-8
        ["emit-manifest", "--bot-id", "a" * 65],
        ["emit-turn-start", "--turn-id", "t" * 257],
    ]
    for args in oversize_cases:
        proc = subprocess.run(
            [str(bbp_cli_bin), *args],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 2, f"超长字符串参数未被拒收: {args[0]} {args[1]}"
        assert proc.stderr.strip()

    # 刚好 4096 字节的合法 guide 应完整输出且不丢失任何字符
    ok_guide = "A" * 4096
    ok_proc = subprocess.run(
        [str(bbp_cli_bin), "emit-manifest", "--guide", ok_guide],
        check=True,
        capture_output=True,
        text=True,
    )
    decoded = json.loads(ok_proc.stdout)
    assert decoded["payload"]["guide"] == ok_guide


def test_c99_cli_accepts_ui_state_idle_envelope(bbp_cli_bin: Path) -> None:
    """验证 C99 协议核完整支持冻结契约中的 ui.state(state='idle') 归位信封。"""
    env_schema = json.loads((BBP_SPEC_DIR / "envelope.schema.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator(env_schema)

    envelope = {
        "version": "1.0",
        "type": "ui.state",
        "id": "env-ui-idle-01",
        "seq": 42,
        "ts": 1765392000000,
        "payload": {
            "widget_id": "terminal_state",
            "state": "idle",
        },
    }
    validator.validate(envelope)

    proc = subprocess.run(
        [str(bbp_cli_bin), "validate-envelope"],
        input=json.dumps(envelope, ensure_ascii=False),
        check=True,
        capture_output=True,
        text=True,
    )
    res = json.loads(proc.stdout)
    assert res["valid"] is True
    assert res["type"] == "ui.state"
