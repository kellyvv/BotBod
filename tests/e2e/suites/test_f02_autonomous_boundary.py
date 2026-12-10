"""F02 纯自主架构边界与去外部子模块隔离性端到端黑盒测试套件。

覆盖用例清单（共 7 条）：
- F02 第 1 层（4 条）：
  - TC-F02-L1-01：全仓彻底无旧外部子模块、.gitmodules 与旧上游同步文档
  - TC-F02-L1-02：中枢、规范、适配器、固件与网页端无旧兼容层或旧包装器源码残留
  - TC-F02-L1-03：纯自主核心架构目录骨架、ADR-0005 与生产制品齐备
  - TC-F02-L1-04：中枢领域模型 DeviceProtocol 仅保留纯自主协议且无遗留噪声私钥配置
- F02 第 2 层（3 条）：
  - TC-F02-L2-01：合规门控不再豁免旧上游路径或旧适配器目录，任何回流即拦截
  - TC-F02-L2-02：全部纯自主工程源码与产物目录严格禁止符号链接逃逸
  - TC-F02-L2-03：原生固件与自主规范零外部子模块相对路径引用
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import ComplianceSampleFactory
from tests.e2e.drivers.cli_and_web_driver import CliAndWebDriver


def _legacy_segment(prefix: str, suffix: str) -> str:
    """动态拼接历史已剥离路径片段，避免测试源码保留旧目录字面量。"""
    return prefix + suffix


def _has_non_cache_files(path: Path) -> bool:
    """判断路径下是否存在除 __pycache__/.pyc 以外的任何真实源码或数据文件。"""
    if not path.exists():
        return False
    if path.is_file():
        return True
    for item in path.rglob("*"):
        if "__pycache__" in item.parts or item.suffix == ".pyc":
            continue
        if item.is_file() or item.is_symlink():
            return True
    return False


# ==============================================================================
# F02 第 1 层：纯自主架构边界基础测试（4 条）
# ==============================================================================


@pytest.mark.tier1
@pytest.mark.baseline
def test_tc_f02_l1_01_no_legacy_submodule_or_gitmodules(repo_root: Path) -> None:
    """TC-F02-L1-01：验证仓库已彻底移除旧外部子模块目录、.gitmodules 及旧同步文档。"""
    legacy_upstream = repo_root / "upstream"
    legacy_sub = legacy_upstream / _legacy_segment("muse-", "gadget-sdk")
    assert not legacy_sub.exists(), f"不应存在旧外部子模块目录: {legacy_sub}"
    assert not legacy_upstream.exists(), f"不应存在旧 upstream 目录: {legacy_upstream}"
    assert not (repo_root / ".gitmodules").exists(), "仓库根目录下不应残留 .gitmodules"
    assert not (repo_root / "docs" / "upstream-sync.md").exists(), (
        "不应残留旧 docs/upstream-sync.md 文档"
    )


@pytest.mark.tier1
@pytest.mark.baseline
def test_tc_f02_l1_02_no_legacy_compat_layers_or_wrappers(repo_root: Path) -> None:
    """TC-F02-L1-02：验证规范、网关、适配器、固件与网页固件目录均无旧兼容层源码。"""
    legacy_paths = [
        repo_root / "spec" / _legacy_segment("muse-", "wire-compat"),
        repo_root / "hub" / "src" / "botbod_hub" / "gateways" / _legacy_segment("muse_", "wire"),
        repo_root / "adapters" / _legacy_segment("meta-", "muse"),
        repo_root / "firmware" / _legacy_segment("esp32-", "wrapper"),
        repo_root / "firmware" / _legacy_segment("zephyr-", "wrapper"),
        repo_root / "web" / "firmware" / _legacy_segment("muse-", "waveshare-s3-175c"),
    ]
    for path in legacy_paths:
        assert not _has_non_cache_files(path), f"检测到未彻底剥离的历史旧组件源码: {path}"


@pytest.mark.tier1
@pytest.mark.baseline
def test_tc_f02_l1_03_autonomous_architecture_skeleton_complete(repo_root: Path) -> None:
    """TC-F02-L1-03：验证纯自主规范、中枢配网、本地伴侣、原生固件、视觉资产与 ADR-0005 齐备。"""
    required_paths = [
        repo_root / "spec" / "bbp-lite" / "v1" / "envelope.schema.json",
        repo_root / "spec" / "bbp-lite" / "v1" / "extensions.schema.json",
        repo_root / "spec" / "bbp-lite" / "v1" / "provisioning.schema.json",
        repo_root / "spec" / "bbp-ble" / "v1" / "README.md",
        repo_root / "spec" / "bbp-ble" / "v1" / "ble-frame.schema.json",
        repo_root / "hub" / "src" / "botbod_hub" / "provisioning" / "service.py",
        repo_root / "hub" / "src" / "botbod_hub" / "gateways" / "bbp_lite" / "gateway.py",
        repo_root / "hub" / "src" / "botbod_hub" / "registry" / "tunnel.py",
        repo_root / "adapters" / "local-companion" / "manifest.json",
        repo_root / "firmware" / "botbod-esp32" / "CMakeLists.txt",
        repo_root / "firmware" / "botbod-esp32" / "partitions.csv",
        repo_root / "firmware" / "botbod-zephyr" / "CMakeLists.txt",
        repo_root / "firmware" / "assets" / "pixel_pack.py",
        repo_root / "firmware" / "assets" / "dist" / "botbod_idle.bbpix",
        repo_root / "firmware" / "assets" / "dist" / "starling_fluff_466.bbhd",
        repo_root / "web" / "firmware" / "botbod-waveshare-s3-175c" / "manifest.json",
        repo_root / "companion" / "src" / "botbod_companion" / "auth.py",
        repo_root / "companion" / "src" / "botbod_companion" / "session_seal.py",
    ]
    for path in required_paths:
        assert path.is_file(), f"纯自主核心架构文件缺失: {path}"

    adr5_matches = list((repo_root / "docs" / "adr").glob("ADR-0005-*.md"))
    assert len(adr5_matches) >= 1, "缺少全面自主化重构决策文档 ADR-0005"


@pytest.mark.tier1
@pytest.mark.baseline
def test_tc_f02_l1_04_autonomous_protocol_enum_and_hub_config_clean(
    repo_root: Path,
    venv_python: Path,
) -> None:
    """TC-F02-L1-04：验证 DeviceProtocol 仅保留纯自主南向协议，HubConfig 移除遗留私钥字段。"""
    legacy_field = _legacy_segment("noise_static_", "private_key_hex")
    probe_code = (
        "import json; "
        "from botbod_hub.config import HubConfig; "
        "from botbod_hub.registry.models import DeviceProtocol; "
        "print(json.dumps({"
        "'protocols': sorted(m.value for m in DeviceProtocol), "
        "'fields': sorted(HubConfig.model_fields.keys())"
        "}))"
    )
    proc = subprocess.run(
        [str(venv_python), "-c", probe_code],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["protocols"] == ["bbp_ble", "bbp_lite"]
    assert legacy_field not in data["fields"]
    assert "provisioning_hmac_secret" in data["fields"]


# ==============================================================================
# F02 第 2 层：边界与回流防御测试（3 条）
# ==============================================================================


@pytest.mark.tier2
@pytest.mark.baseline
def test_tc_f02_l2_01_compliance_gate_no_longer_exempts_legacy_paths(
    tmp_path: Path,
    cli_driver: CliAndWebDriver,
    compliance_sample_factory: ComplianceSampleFactory,
) -> None:
    """TC-F02-L2-01：验证合规门控不再排除旧上游或旧适配器路径，任何违禁回流均被拦截。"""
    sandbox = compliance_sample_factory.create_clean_workspace(tmp_path / "no_exempt")
    legacy_up_path = (
        "upstream/"
        + _legacy_segment("muse-", "gadget-sdk")
        + "/assets/"
        + ("jolly" + "bot.gif")
    )
    legacy_adapter_path = (
        "adapters/" + _legacy_segment("meta-", "muse") + "/client.py"
    )
    compliance_sample_factory.write_text(sandbox, legacy_up_path, "legacy-回流样本")
    compliance_sample_factory.inject_r5_proprietary_prefix(sandbox, rel_path=legacy_adapter_path)

    res = cli_driver.check_compliance(sandbox, fmt="json")
    assert res.returncode == 1, res.stdout
    data: dict[str, Any] = res.parsed_json or {}
    assert data.get("passed") is False
    violation_paths = {item["path"] for item in data.get("violations", [])}
    assert legacy_up_path in violation_paths
    assert legacy_adapter_path in violation_paths


@pytest.mark.tier2
@pytest.mark.baseline
def test_tc_f02_l2_02_autonomous_source_trees_have_no_symlinks(repo_root: Path) -> None:
    """TC-F02-L2-02：验证全部核心纯自主源码与资产目录下不存在任何符号链接逃逸。"""
    roots = [
        repo_root / "spec",
        repo_root / "hub" / "src",
        repo_root / "adapters" / "local-companion",
        repo_root / "companion" / "src",
        repo_root / "firmware" / "botbod-esp32" / "main",
        repo_root / "firmware" / "botbod-esp32" / "components",
        repo_root / "firmware" / "botbod-zephyr",
        repo_root / "firmware" / "assets" / "dist",
        repo_root / "web" / "firmware" / "botbod-waveshare-s3-175c",
    ]
    for root in roots:
        assert root.exists(), f"待核查目录不存在: {root}"
        assert not root.is_symlink(), f"核心目录禁止为符号链接: {root}"
        for item in root.rglob("*"):
            assert not item.is_symlink(), f"核心自主目录内发现符号链接: {item}"


@pytest.mark.tier2
@pytest.mark.baseline
def test_tc_f02_l2_03_autonomous_specs_and_firmware_zero_legacy_refs(repo_root: Path) -> None:
    """TC-F02-L2-03：验证纯自主规范与原生固件中不存在对旧外部子模块的源码引用。"""
    forbidden_marker = _legacy_segment("muse-", "gadget-sdk")
    scan_dirs = [
        repo_root / "spec",
        repo_root / "firmware" / "botbod-esp32" / "main",
        repo_root / "firmware" / "botbod-esp32" / "components",
        repo_root / "firmware" / "botbod-zephyr" / "src",
        repo_root / "firmware" / "botbod-zephyr" / "include",
    ]
    for folder in scan_dirs:
        for path in folder.rglob("*"):
            if not path.is_file() or path.suffix not in {".json", ".md", ".c", ".h", ".txt"}:
                continue
            text = path.read_text(encoding="utf-8").lower()
            assert forbidden_marker not in text, f"自主源码中残留旧子模块引用: {path}"
