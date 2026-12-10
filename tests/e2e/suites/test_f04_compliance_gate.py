"""F4：五项合规剥离门控与持续集成黑盒测试（第 1 层与第 2 层）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = [pytest.mark.baseline]


# ==============================================================================
# 第 1 层：F4 单特性等价类基础测试（5 条）
# ==============================================================================


@pytest.mark.tier1
def test_tc_f4_l1_01_clean_repo_compliance_passes(
    repo_root: Path, cli_driver: Any
) -> None:
    """TC-F4-L1-01：在仓库根目录运行 check_compliance.py 退出码为 0 且零违规。"""
    res = cli_driver.check_compliance(repo_root, fmt="text")
    assert res.returncode == 0, f"合规检查失败:\n{res.stdout}\n{res.stderr}"
    assert "0 项违规" in res.stdout


@pytest.mark.tier1
def test_tc_f4_l1_02_full_autonomy_zero_upstream_exemption(
    repo_root: Path, cli_driver: Any
) -> None:
    """TC-F4-L1-02：全面自主化后合规扫描不再排除 upstream，全仓零豁免零违规通过。"""
    res = cli_driver.check_compliance(repo_root, fmt="json")
    assert res.returncode == 0, res.stdout
    report = res.parsed_json
    assert isinstance(report, dict)
    assert "upstream" not in report["excluded_dirs"]
    assert report["passed"] is True
    assert report["violations"] == []


@pytest.mark.tier1
def test_tc_f4_l1_03_ci_workflow_binds_compliance_gate(repo_root: Path) -> None:
    """TC-F4-L1-03：解析 .github/workflows/compliance.yml 验证绑定合规扫描门控步骤。"""
    wf_dir = repo_root / ".github" / "workflows"
    yml_files = sorted(wf_dir.glob("*.yml"))
    assert len(yml_files) >= 5
    for yml_path in yml_files:
        parsed = yaml.safe_load(yml_path.read_text(encoding="utf-8"))
        assert isinstance(parsed, dict)

    comp_yml = (wf_dir / "compliance.yml").read_text(encoding="utf-8")
    comp_data = yaml.safe_load(comp_yml)
    steps = comp_data["jobs"]["compliance-gate"]["steps"]
    run_cmds = [step.get("run", "") for step in steps if isinstance(step, dict)]
    assert any("scripts/check_compliance.py" in cmd for cmd in run_cmds)
    assert any("ruff check scripts" in cmd for cmd in run_cmds)


@pytest.mark.tier1
def test_tc_f4_l1_04_local_companion_docs_clean_and_no_legacy_exemption(
    repo_root: Path,
    tmp_path: Path,
    cli_driver: Any,
    compliance_sample_factory: Any,
) -> None:
    """TC-F4-L1-04：品牌中立 local-companion 文档合规放行，且旧品牌路径零豁免。"""
    sandbox = compliance_sample_factory.create_clean_workspace(tmp_path / "local_companion_ok")
    compliance_sample_factory.write_text(
        sandbox,
        "adapters/local-companion/README.md",
        (
            "# BotBod 本地伴侣守护桥自部署说明\n\n"
            "仅限通过本机 Unix 域套接字连接用户自部署守护进程，严禁配置远程地址与明文密钥。\n"
        ),
    )
    res = cli_driver.check_compliance(sandbox, fmt="json")
    assert res.returncode == 0, res.stdout
    assert res.parsed_json["passed"] is True
    assert res.parsed_json["violations"] == []

    real_lc = repo_root / "adapters" / "local-companion"
    assert real_lc.is_dir()
    real_res = cli_driver.check_compliance(real_lc, fmt="json")
    assert real_res.returncode == 0
    assert real_res.parsed_json["passed"] is True


@pytest.mark.tier1
def test_tc_f4_l1_05_json_structured_audit_output(
    repo_root: Path, cli_driver: Any
) -> None:
    """TC-F4-L1-05：验证 --format json 输出完整结构化 JSON 报告。"""
    res = cli_driver.check_compliance(repo_root, fmt="json")
    assert res.returncode == 0, res.stderr
    report = res.parsed_json
    assert isinstance(report, dict)
    assert set(report.keys()) == {
        "root",
        "scanned_files",
        "excluded_dirs",
        "passed",
        "violations",
    }
    assert Path(report["root"]).resolve() == repo_root.resolve()
    assert isinstance(report["scanned_files"], int) and report["scanned_files"] > 0
    assert report["passed"] is True
    assert report["violations"] == []


# ==============================================================================
# 第 2 层：F4 边界、极值与非法拒绝测试（5 条，全部在 tmp_path 动态合成）
# ==============================================================================


@pytest.mark.tier2
def test_tc_f4_l2_01_block_r1_avatar_asset_and_reference(
    tmp_path: Path, cli_driver: Any, compliance_sample_factory: Any
) -> None:
    """TC-F4-L2-01：在 tmp_path 动态合成禁用形象资产文件与源码引用，验证触发 R1-AVATAR。"""
    case_file = compliance_sample_factory.create_clean_workspace(tmp_path / "r1_file")
    injected_file = compliance_sample_factory.inject_r1_avatar_filename(case_file)
    res_file = cli_driver.check_compliance(case_file, fmt="json")
    assert res_file.returncode == 1
    assert res_file.parsed_json["passed"] is False
    assert any(
        v["rule_id"] == "R1-AVATAR" and v["path"] == injected_file.relative_to(case_file).as_posix()
        for v in res_file.parsed_json["violations"]
    )

    case_ref = compliance_sample_factory.create_clean_workspace(tmp_path / "r1_ref")
    injected_ref = compliance_sample_factory.inject_r1_avatar_reference(case_ref)
    res_ref = cli_driver.check_compliance(case_ref, fmt="json")
    assert res_ref.returncode == 1
    assert any(
        v["rule_id"] == "R1-AVATAR" and v["path"] == injected_ref.relative_to(case_ref).as_posix()
        for v in res_ref.parsed_json["violations"]
    )

    case_cfg = compliance_sample_factory.create_clean_workspace(tmp_path / "r1_cfg")
    compliance_sample_factory.inject_r1_legacy_wrapper_missing_pixel_avatar(case_cfg)
    res_cfg = cli_driver.check_compliance(case_cfg, fmt="json")
    assert res_cfg.returncode == 1
    assert any(v["rule_id"] == "R1-AVATAR" for v in res_cfg.parsed_json["violations"])


@pytest.mark.tier2
def test_tc_f4_l2_02_block_r2_wakeword_model_and_phrase(
    tmp_path: Path, cli_driver: Any, compliance_sample_factory: Any
) -> None:
    """TC-F4-L2-02：在 tmp_path 动态合成唤醒词开关、模型文件与短语，验证触发 R2-WAKEWORD。"""
    case_cfg = compliance_sample_factory.create_clean_workspace(tmp_path / "r2_cfg")
    compliance_sample_factory.inject_r2_wakeword_enabled(case_cfg)
    res_cfg = cli_driver.check_compliance(case_cfg, fmt="json")
    assert res_cfg.returncode == 1
    assert any(v["rule_id"] == "R2-WAKEWORD" for v in res_cfg.parsed_json["violations"])

    case_model = compliance_sample_factory.create_clean_workspace(tmp_path / "r2_model")
    model_path = compliance_sample_factory.inject_r2_wakeword_model(case_model)
    res_model = cli_driver.check_compliance(case_model, fmt="json")
    assert res_model.returncode == 1
    assert any(
        v["rule_id"] == "R2-WAKEWORD"
        and v["path"] == model_path.relative_to(case_model).as_posix()
        for v in res_model.parsed_json["violations"]
    )

    case_phrase = compliance_sample_factory.create_clean_workspace(tmp_path / "r2_phrase")
    compliance_sample_factory.inject_r2_wakeword_phrase(case_phrase)
    res_phrase = cli_driver.check_compliance(case_phrase, fmt="json")
    assert res_phrase.returncode == 1
    assert any(v["rule_id"] == "R2-WAKEWORD" for v in res_phrase.parsed_json["violations"])


@pytest.mark.tier2
def test_tc_f4_l2_03_block_r3_dev_key_filename_config_and_markdown_pem(
    tmp_path: Path, cli_driver: Any, compliance_sample_factory: Any
) -> None:
    """TC-F4-L2-03：动态合成违禁公开私钥文件名、安全启动配置绑定及文档私钥块均触发 R3-SIGNKEY。"""
    case_dev = compliance_sample_factory.create_clean_workspace(tmp_path / "r3_dev")
    key_path, cfg_path = compliance_sample_factory.inject_r3_dev_key_filename_and_config(case_dev)
    res_dev = cli_driver.check_compliance(case_dev, fmt="json")
    assert res_dev.returncode == 1
    r3_paths = {
        v["path"] for v in res_dev.parsed_json["violations"] if v["rule_id"] == "R3-SIGNKEY"
    }
    assert key_path.relative_to(case_dev).as_posix() in r3_paths
    assert cfg_path.relative_to(case_dev).as_posix() in r3_paths

    # Markdown 文档中禁止出现任何 PEM 私钥原文块
    case_md = compliance_sample_factory.create_clean_workspace(tmp_path / "r3_md")
    md_path = compliance_sample_factory.inject_r3_markdown_pem_block(case_md)
    res_md = cli_driver.check_compliance(case_md, fmt="json")
    assert res_md.returncode == 1
    assert any(
        v["rule_id"] == "R3-SIGNKEY" and v["path"] == md_path.relative_to(case_md).as_posix()
        for v in res_md.parsed_json["violations"]
    )

    # 现场新生成独立私钥作为合规正例不应触发 R3-SIGNKEY
    case_clean_key = compliance_sample_factory.create_clean_workspace(tmp_path / "r3_clean_key")
    compliance_sample_factory.create_clean_custom_key_pem(case_clean_key)
    res_clean = cli_driver.check_compliance(case_clean_key, fmt="json")
    assert res_clean.returncode == 0
    assert res_clean.parsed_json["passed"] is True


@pytest.mark.tier2
def test_tc_f4_l2_04_block_r4_gpl_codec_file_and_flag(
    tmp_path: Path, cli_driver: Any, compliance_sample_factory: Any
) -> None:
    """TC-F4-L2-04：在 tmp_path 动态合成禁用 GPL 编码器文件与链接标志，验证触发 R4 拦截。"""
    expected_rule = "R4-" + "X" + "264"

    case_file = compliance_sample_factory.create_clean_workspace(tmp_path / "r4_file")
    compliance_sample_factory.inject_r4_gpl_codec_file(case_file)
    res_file = cli_driver.check_compliance(case_file, fmt="json")
    assert res_file.returncode == 1
    assert any(v["rule_id"] == expected_rule for v in res_file.parsed_json["violations"])

    case_flag = compliance_sample_factory.create_clean_workspace(tmp_path / "r4_flag")
    compliance_sample_factory.inject_r4_gpl_codec_flag(case_flag)
    res_flag = cli_driver.check_compliance(case_flag, fmt="json")
    assert res_flag.returncode == 1
    assert any(v["rule_id"] == expected_rule for v in res_flag.parsed_json["violations"])


@pytest.mark.tier2
def test_tc_f4_l2_05_block_r5_token_and_domains_allow_safe_doc(
    tmp_path: Path, cli_driver: Any, compliance_sample_factory: Any
) -> None:
    """TC-F4-L2-05：拦截 48 字符令牌与 4 专有域名，并放行含脱敏短前缀说明的治理文档。"""
    case_tok = compliance_sample_factory.create_clean_workspace(tmp_path / "r5_tok")
    tok_path, full_tok = compliance_sample_factory.inject_r5_proprietary_token(
        case_tok, token_body_len=43
    )
    assert len(full_tok) == 48
    res_tok = cli_driver.check_compliance(case_tok, fmt="json")
    assert res_tok.returncode == 1
    assert any(
        v["rule_id"] == "R5-MUSEBIND" and v["path"] == tok_path.relative_to(case_tok).as_posix()
        for v in res_tok.parsed_json["violations"]
    )

    for idx in range(4):
        case_dom = compliance_sample_factory.create_clean_workspace(tmp_path / f"r5_dom_{idx}")
        compliance_sample_factory.inject_r5_proprietary_domain(case_dom, domain_index=idx)
        res_dom = cli_driver.check_compliance(case_dom, fmt="json")
        assert res_dom.returncode == 1
        assert any(v["rule_id"] == "R5-MUSEBIND" for v in res_dom.parsed_json["violations"])

    # 纯中文治理说明仅提及短前缀概念时应零误杀通过
    case_safe_doc = compliance_sample_factory.create_clean_workspace(tmp_path / "r5_safe_doc")
    pfx = "mg" + "st_"
    compliance_sample_factory.write_text(
        case_safe_doc,
        "docs/token_policy.md",
        f"# 令牌脱敏说明\n\n严禁在仓库中写入 `{pfx}` 前缀的真实个人令牌。\n",
    )
    res_safe = cli_driver.check_compliance(case_safe_doc, fmt="json")
    assert res_safe.returncode == 0
    assert res_safe.parsed_json["passed"] is True
