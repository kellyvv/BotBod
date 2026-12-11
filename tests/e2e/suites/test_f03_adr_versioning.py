"""F3：ADR 与四轨版本治理文档黑盒静态检查测试（第 1 层与第 2 层）。"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator, ValidationError

pytestmark = [pytest.mark.baseline]

_TRACK2_RE = re.compile(r"^spec/[a-z0-9-]+/v[1-9]\d*$")
_TRACK3_RE = re.compile(
    r"^(?:hub|adapter-[a-z0-9-]+)-v(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)$"
)
_TRACK4_RE = re.compile(
    r"^fw-(?:esp32|zephyr)-v(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)$"
)
_ADR_NUM_RE = re.compile(r"^ADR-(\d{4})-[a-z0-9-]+\.md$")
_MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")


def _check_adr_sequence(adr_dir: Path) -> list[int]:
    """扫描 ADR 目录并校验编号从 1 开始连续无跳跃。"""
    nums: list[int] = []
    for path in sorted(adr_dir.glob("ADR-*.md")):
        m = _ADR_NUM_RE.match(path.name)
        if not m:
            raise ValueError(f"非法 ADR 文件命名: {path.name}")
        nums.append(int(m.group(1)))
    expected = list(range(1, len(nums) + 1))
    if not nums or nums != expected:
        raise ValueError(f"ADR 编号不连续: 实际 {nums}, 预期 {expected}")
    return nums


def _check_four_track_tag(track: str, value: str) -> None:
    """校验轨道二/三/四版本标识格式。"""
    if track == "track2":
        if not _TRACK2_RE.match(value):
            raise ValueError(f"非法轨道二版本格式: {value}")
    elif track == "track3":
        if not _TRACK3_RE.match(value):
            raise ValueError(f"非法轨道三版本格式: {value}")
    elif track == "track4":
        if not _TRACK4_RE.match(value):
            raise ValueError(f"非法轨道四版本格式: {value}")
    else:
        raise ValueError(f"未知轨道标识: {track}")


def _audit_autonomy_adr_doc(doc_path: Path) -> None:
    """校验全面自主化架构决策文档（ADR-0005）关键章节与合规门控条款完整性。"""
    text = doc_path.read_text(encoding="utf-8")
    for required_section in (
        "## 一、决策背景与动因",
        "## 二、彻底剥离的旧组件清单",
        "## 三、五大纯自主技术栈重建决策",
        "## 四、合规门控收紧与长期治理影响",
        "scripts/check_compliance.py",
    ):
        if required_section not in text:
            raise ValueError(f"ADR-0005 缺少关键章节或门控条款: {required_section}")


def _audit_markdown_tree(root_dir: Path) -> list[str]:
    """校验目录内所有 Markdown 文件为合法 UTF-8 且相对链接目标真实存在。"""
    errors: list[str] = []
    for md_path in sorted(root_dir.rglob("*.md")):
        raw = md_path.read_bytes()
        try:
            text = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            errors.append(f"{md_path}: 非法 UTF-8 字节序列 ({exc})")
            continue
        for match in _MD_LINK_RE.finditer(text):
            target = match.group(1).strip()
            if not target or target.startswith(("http://", "https://", "#", "mailto:")):
                continue
            rel_part = target.split("#", 1)[0]
            if not rel_part:
                continue
            resolved = (md_path.parent / rel_part).resolve()
            if not resolved.exists():
                errors.append(f"{md_path}: 断链目标不存在 -> {target}")
    return errors


# ==============================================================================
# 第 1 层：F3 单特性等价类基础测试（5 条）
# ==============================================================================


@pytest.mark.tier1
def test_tc_f3_l1_01_adr_sequence_completeness(repo_root: Path) -> None:
    """TC-F3-L1-01：核验 docs/adr/ 含连续 ADR-0001..0006+ 且各具状态声明与三段核心章节。"""
    adr_dir = repo_root / "docs" / "adr"
    nums = _check_adr_sequence(adr_dir)
    assert nums == list(range(1, len(nums) + 1)) and len(nums) >= 6

    adr_files = sorted(adr_dir.glob("ADR-*.md"))
    for path in adr_files:
        text = path.read_text(encoding="utf-8")
        assert "- **状态**：" in text, f"{path.name} 缺少状态声明标记"
        assert any(s in text for s in ("已采纳", "部分取代", "已演进")), (
            f"{path.name} 状态标记非法"
        )
        assert "## 一、" in text, f"{path.name} 缺少第一章"
        assert "## 二、" in text, f"{path.name} 缺少第二章"
        assert "## 三、" in text, f"{path.name} 缺少第三章"

    errors = _audit_markdown_tree(repo_root / "docs")
    assert errors == []


@pytest.mark.tier1
def test_tc_f3_l1_02_adr0001_compliance_baseline_and_autonomy_supersede(
    repo_root: Path,
) -> None:
    """TC-F3-L1-02：核验 ADR-0001 标注全面自主化演进状态并完整保留 R1-R5 剥离矩阵。"""
    adr1 = sorted((repo_root / "docs" / "adr").glob("ADR-0001-*.md"))[0]
    text = adr1.read_text(encoding="utf-8")
    for token in (
        "ADR-0005",
        "firmware/botbod-esp32/",
        "firmware/botbod-zephyr/",
        "BBPIX01",
        "BBHD01",
        "scripts/check_compliance.py",
        "| **R1** |",
        "| **R2** |",
        "| **R3** |",
        "| **R4** |",
        "| **R5** |",
    ):
        assert token in text, f"ADR-0001 缺少关键决策项: {token}"


@pytest.mark.tier1
def test_tc_f3_l1_03_adr0005_full_autonomy_completeness(repo_root: Path) -> None:
    """TC-F3-L1-03：核验 ADR-0005 完整记载五大纯自主技术栈重建与零豁免合规收紧。"""
    adr5_list = sorted((repo_root / "docs" / "adr").glob("ADR-0005-*.md"))
    assert len(adr5_list) == 1
    adr5 = adr5_list[0]
    _audit_autonomy_adr_doc(adr5)
    text = adr5.read_text(encoding="utf-8")
    for marker in (
        "BBP-Lite/1.0",
        "BBP-BLE/1.0",
        "bbsdk_",
        "bbdt_",
        "bbrt_",
        "adapters/local-companion/",
        "firmware/botbod-esp32/",
        "firmware/botbod-zephyr/",
        "BBPIX01",
        "BBHD01",
        "botbod-waveshare-s3-175c",
    ):
        assert marker in text, f"ADR-0005 缺少自主技术栈关键标识: {marker}"


@pytest.mark.tier1
def test_tc_f3_l1_04_four_track_versioning_matrix(repo_root: Path) -> None:
    """TC-F3-L1-04：核验 ADR-0004 四轨独立版本治理及五份 CI 工作流真实存在且合法。"""
    adr4 = repo_root / "docs" / "adr" / "ADR-0004-four-track-versioning.md"
    text = adr4.read_text(encoding="utf-8")
    for expected in (
        "## 一、问题背景",
        "## 二、现行四轨独立版本治理模型",
        "## 三、四轨与持续集成路径分片映射",
        "轨道一：合规与工具链基线轨道",
        "轨道二：协议契约轨道",
        "轨道三：中枢与适配器轨道",
        "轨道四：纯自主固件、视觉资产与烧录轨道",
        "spec/bbp-lite/v1",
        "spec/bbp-ble/v1",
        "spec/adapter-abi/v1",
        "spec/mcp-physical/v1",
        "hub-v0.x.y",
        "adapter-<name>-v0.x.y",
        "fw-esp32-v0.x.y",
        "fw-zephyr-v1.x.y",
        "local-companion",
    ):
        assert expected in text, f"ADR-0004 缺少四轨治理约定: {expected}"

    _check_four_track_tag("track2", "spec/bbp-lite/v1")
    _check_four_track_tag("track2", "spec/bbp-ble/v1")
    _check_four_track_tag("track3", "hub-v0.1.0")
    _check_four_track_tag("track3", "adapter-local-companion-v0.1.0")
    _check_four_track_tag("track4", "fw-esp32-v0.2.0")
    _check_four_track_tag("track4", "fw-zephyr-v1.0.0")

    workflows_dir = repo_root / ".github" / "workflows"
    for wf in ("compliance.yml", "spec.yml", "hub.yml", "adapters.yml", "firmware-web.yml"):
        wf_path = workflows_dir / wf
        assert wf_path.is_file(), f"缺少 CI 工作流文件: {wf}"
        loaded = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        assert isinstance(loaded, dict) and "jobs" in loaded


@pytest.mark.tier1
def test_tc_f3_l1_05_architecture_and_security_docs(repo_root: Path) -> None:
    """TC-F3-L1-05：核验架构总览、物理安全模型与开发/烧录指南齐全且章节完整。"""
    overview = (repo_root / "docs" / "architecture" / "overview.md").read_text(encoding="utf-8")
    for section in (
        "## 一、总体定位与五层纯自主架构全景",
        "## 二、中枢核心模块结构与单向依赖约束",
        "## 五、统一八态终端状态机",
    ):
        assert section in overview

    sec_model = (repo_root / "docs" / "architecture" / "security-model.md").read_text(
        encoding="utf-8"
    )
    for section in (
        "## 一、四大物理主权不变式",
        "## 二、纯自主传输与身份加密体系",
        "## 三、中枢三层安全防御与故障闭锁",
        "## 四、防篡改哈希链审计账本",
        "## 五、固件安全扫描、无隐私诊断与合规门控",
    ):
        assert section in sec_model

    assert (repo_root / "docs" / "guides" / "adapter-development.md").is_file()
    assert (repo_root / "docs" / "guides" / "board-flashing.md").is_file()


# ==============================================================================
# 第 2 层：F3 边界、极值与非法拒绝测试（5 条）
# ==============================================================================


@pytest.mark.tier2
def test_tc_f3_l2_01_reject_invalid_four_track_version() -> None:
    """TC-F3-L2-01：传入非法版本格式 v_invalid 时四轨版本治理检查器精确拒绝。"""
    for track in ("track2", "track3", "track4"):
        with pytest.raises(ValueError, match="非法轨道"):
            _check_four_track_tag(track, "v_invalid")


@pytest.mark.tier2
def test_tc_f3_l2_02_detect_adr_sequence_gap(repo_root: Path, tmp_path: Path) -> None:
    """TC-F3-L2-02：在隔离 ADR 文档副本中移除 ADR-0002 后编号连续性检查失败报错。"""
    adr_copy = tmp_path / "adr"
    shutil.copytree(repo_root / "docs" / "adr", adr_copy)
    (adr_copy / "ADR-0002-dual-southbound-protocols.md").unlink()

    with pytest.raises(ValueError, match="ADR 编号不连续"):
        _check_adr_sequence(adr_copy)


@pytest.mark.tier2
def test_tc_f3_l2_03_reject_manifest_missing_compatible_hub(repo_root: Path) -> None:
    """TC-F3-L2-03：插件元数据缺失 compatible_hub 兼容性区间时轨道三治理校验拒绝。"""
    manifest_schema = json.loads(
        (repo_root / "spec" / "adapter-abi" / "v1" / "manifest.schema.json").read_text(
            encoding="utf-8"
        )
    )
    bad_manifest = {
        "schema_version": "1.0",
        "id": "grok-bot",
        "display_name": "Grok Bot",
        "version": "0.1.0",
        "maturity": "native",
        "capabilities": {
            "async_task": True,
            "realtime_voice": False,
            "outbound_mcp": True,
            "approval_native": True,
        },
    }
    validator = Draft202012Validator(manifest_schema)
    with pytest.raises(ValidationError, match="compatible_hub"):
        validator.validate(bad_manifest)


@pytest.mark.tier2
def test_tc_f3_l2_04_detect_missing_compliance_gate_in_autonomy_adr(
    repo_root: Path, tmp_path: Path
) -> None:
    """TC-F3-L2-04：从 ADR-0005 副本移除合规门控收紧章节后审计立即失败。"""
    adr5 = sorted((repo_root / "docs" / "adr").glob("ADR-0005-*.md"))[0]
    orig_text = adr5.read_text(encoding="utf-8")
    stripped = orig_text.split("## 四、合规门控收紧与长期治理影响")[0]
    doc_copy = tmp_path / "ADR-0005-stripped.md"
    doc_copy.write_text(stripped, encoding="utf-8")

    with pytest.raises(ValueError, match="缺少关键章节或门控条款"):
        _audit_autonomy_adr_doc(doc_copy)


@pytest.mark.tier2
def test_tc_f3_l2_05_reject_invalid_utf8_and_broken_markdown_link(tmp_path: Path) -> None:
    """TC-F3-L2-05：文档副本包含非法 UTF-8 字节序列与断链相对引用时静态检查器拦截报错。"""
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    (docs_dir / "bad_bytes.md").write_bytes(b"# Title\n\xff\xfe\x80\x81\n")
    (docs_dir / "broken_link.md").write_text(
        "# Broken\n\n[缺失目标](../nonexistent_target.md)\n", encoding="utf-8"
    )

    errors = _audit_markdown_tree(docs_dir)
    assert len(errors) == 2
    assert any("非法 UTF-8 字节序列" in msg for msg in errors)
    assert any("断链目标不存在" in msg for msg in errors)
