"""特性 F34 端到端黑盒测试套件（一键部署与容器配置）。

覆盖 TEST_INFRA.md 第 5/6 章：
- F34 第 1 层（TC-F34-L1-01 .. TC-F34-L1-05）；
- F34 第 2 层（TC-F34-L2-01 .. TC-F34-L2-05）。
全程纯离线校验，绝不把 docker CLI 作为硬性依赖，严禁导入 botbod_hub / adapters.*。
"""

from __future__ import annotations

import configparser
from pathlib import Path

import pytest
import yaml

from tests.e2e.drivers.cli_and_web_driver import CliAndWebDriver


def _write_complete_env_file(dest: Path, data_dir: Path) -> Path:
    """生成完整测试用环境变量文件（使用虚拟测试密钥与临时路径）。"""
    content = (
        "BOTBOD_HTTP_HOST=127.0.0.1\n"
        "BOTBOD_HTTP_PORT=18080\n"
        "BOTBOD_MCP_PORT=18081\n"
        f"BOTBOD_DB_PATH={data_dir}/db/botbod.sqlite3\n"
        f"BOTBOD_AUDIT_LEDGER_PATH={data_dir}/audit/ledger.jsonl\n"
        "BOTBOD_PROVISIONING_HMAC_SECRET=e2e-test-hmac-secret-0123456789\n"
        "BOTBOD_OAUTH_PUBLIC_KEY=e2e-test-oauth-pubkey\n"
    )
    dest.write_text(content, encoding="utf-8")
    return dest


# ==============================================================================
# F34：一键部署与容器配置（第 1 层 5 条 + 第 2 层 5 条）
# ==============================================================================


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_f34_l1_01_deploy_shell_syntax_and_strict_mode(
    repo_root: Path, cli_driver: CliAndWebDriver
) -> None:
    """TC-F34-L1-01：deploy/ 下全部 .sh 通过 bash -n 语法校验且开启 set -euo pipefail。"""
    deploy_dir = repo_root / "deploy"
    sh_files = sorted(deploy_dir.glob("*.sh"))
    assert len(sh_files) >= 1

    for sh in sh_files:
        res = cli_driver.check_bash_syntax(sh)
        assert res.returncode == 0, f"{sh.name} 语法检查失败: {res.stderr}"
        text = sh.read_text(encoding="utf-8")
        assert "set -euo pipefail" in text


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_f34_l1_02_docker_compose_structure_and_healthcheck(
    repo_root: Path, cli_driver: CliAndWebDriver
) -> None:
    """TC-F34-L1-02：纯离线校验 docker-compose.yml 服务、持久化卷、端口与健康检查完整合法。"""
    compose_path = repo_root / "deploy" / "docker-compose.yml"
    result = cli_driver.validate_compose(compose_path)
    assert result.passed is True, result.errors
    assert "botbod-hub" in result.services

    raw = result.raw_data
    assert raw is not None
    hub_svc = raw["services"]["botbod-hub"]
    assert "healthcheck" in hub_svc
    assert "ports" in hub_svc and len(hub_svc["ports"]) >= 2
    assert "volumes" in raw and len(raw["volumes"]) >= 1


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_f34_l1_03_install_dry_run_zero_side_effects(
    repo_root: Path, cli_driver: CliAndWebDriver, tmp_path: Path
) -> None:
    """TC-F34-L1-03：deploy/install.sh --dry-run 返回 0 且打印完整计划、无任何写入副作用。"""
    data_dir = tmp_path / "data_target"
    prefix_dir = tmp_path / "opt_target"
    service_dir = tmp_path / "systemd_target"
    config_dir = tmp_path / "etc_target"
    env_file = _write_complete_env_file(tmp_path / "botbod.env", data_dir)

    res = cli_driver.run_deploy_dry_run(
        repo_root / "deploy" / "install.sh",
        args=(
            "--env-file",
            str(env_file),
            "--data-dir",
            str(data_dir),
            "--prefix",
            str(prefix_dir),
            "--service-dir",
            str(service_dir),
            "--config-dir",
            str(config_dir),
            "--dry-run",
        ),
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert not data_dir.exists()
    assert not prefix_dir.exists()
    assert not service_dir.exists()
    assert not config_dir.exists()


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_f34_l1_04_systemd_unit_security_hardening(repo_root: Path) -> None:
    """TC-F34-L1-04：systemd 服务单元含启动命令、失败重启、环境文件与非 root 运行配置。"""
    service_files = sorted((repo_root / "deploy").glob("*.service"))
    assert len(service_files) >= 1

    cp = configparser.ConfigParser(interpolation=None)
    cp.read(service_files[0], encoding="utf-8")
    assert cp.has_section("Service")
    svc = cp["Service"]

    assert svc.get("ExecStart", "").strip() != ""
    assert svc.get("Restart") == "on-failure"
    assert svc.get("EnvironmentFile", "").strip() != ""
    user = svc.get("User", "").strip()
    assert user not in {"", "root", "0"}
    assert svc.get("NoNewPrivileges") == "true"


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_f34_l1_05_env_example_and_deploy_zero_secret_leaks(
    repo_root: Path, cli_driver: CliAndWebDriver
) -> None:
    """TC-F34-L1-05：deploy/.env.example 仅含占位符与生成指引，全目录零违规密钥或禁止前缀。"""
    deploy_dir = repo_root / "deploy"
    comp = cli_driver.check_compliance(deploy_dir, fmt="json")
    assert comp.returncode == 0
    assert comp.parsed_json["passed"] is True
    assert comp.parsed_json["violations"] == []

    env_text = (deploy_dir / ".env.example").read_text(encoding="utf-8")
    assert "REPLACE_WITH_" in env_text
    assert ("mg" + "st_") not in env_text
    assert "BEGIN PRIVATE KEY" not in env_text


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_f34_l2_01_missing_required_env_var_rejected(
    repo_root: Path, cli_driver: CliAndWebDriver, tmp_path: Path
) -> None:
    """TC-F34-L2-01：缺失必需环境变量时预检明确拒绝并指出缺失变量名称。"""
    bad_env = tmp_path / "missing.env"
    bad_env.write_text(
        "BOTBOD_HTTP_HOST=127.0.0.1\nBOTBOD_HTTP_PORT=8080\n",
        encoding="utf-8",
    )
    res = cli_driver.run_deploy_dry_run(
        repo_root / "deploy" / "install.sh",
        args=("check", "--env-file", str(bad_env), "--data-dir", str(tmp_path)),
    )
    assert res.returncode != 0
    combined = res.stdout + res.stderr
    assert "BOTBOD_PROVISIONING_HMAC_SECRET" in combined or "BOTBOD_MCP_PORT" in combined


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_f34_l2_02_unknown_flag_rejected_with_usage(
    repo_root: Path, cli_driver: CliAndWebDriver
) -> None:
    """TC-F34-L2-02：传入非法参数 --unknown-flag 时脚本退出非零并打印清晰用法。"""
    res = cli_driver.run_deploy_dry_run(
        repo_root / "deploy" / "install.sh",
        args=("--unknown-flag",),
    )
    assert res.returncode != 0
    combined = res.stdout + res.stderr
    assert "Usage:" in combined or "用法:" in combined


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_f34_l2_03_readonly_mount_dir_blocked_in_dry_run(
    repo_root: Path, cli_driver: CliAndWebDriver, tmp_path: Path
) -> None:
    """TC-F34-L2-03：目标数据卷目录不可写时，--dry-run 预检阶段立即捕获失败并退出非零。"""
    ro_dir = tmp_path / "readonly_data"
    ro_dir.mkdir()
    ro_dir.chmod(0o555)
    env_file = _write_complete_env_file(tmp_path / "botbod.env", ro_dir)
    try:
        res = cli_driver.run_deploy_dry_run(
            repo_root / "deploy" / "install.sh",
            args=("--env-file", str(env_file), "--data-dir", str(ro_dir), "--dry-run"),
        )
        assert res.returncode != 0
    finally:
        ro_dir.chmod(0o755)


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_f34_l2_04_forbid_privileged_and_root_host_mount(
    repo_root: Path, cli_driver: CliAndWebDriver, tmp_path: Path
) -> None:
    """TC-F34-L2-04：生产 Compose 不含特权模式与根挂载，注入测试样本即被精确检出。"""
    prod_res = cli_driver.validate_compose(repo_root / "deploy" / "docker-compose.yml")
    assert prod_res.passed is True

    priv_compose = tmp_path / "priv-compose.yml"
    priv_compose.write_text(
        yaml.safe_dump(
            {"services": {"hub": {"image": "botbod-hub:latest", "privileged": True}}}
        ),
        encoding="utf-8",
    )
    priv_res = cli_driver.validate_compose(priv_compose)
    assert priv_res.passed is False
    assert any("privileged" in e for e in priv_res.errors)

    root_mount_compose = tmp_path / "root-mount-compose.yml"
    root_mount_compose.write_text(
        yaml.safe_dump(
            {"services": {"hub": {"image": "botbod-hub:latest", "volumes": ["/:/host"]}}}
        ),
        encoding="utf-8",
    )
    mount_res = cli_driver.validate_compose(root_mount_compose)
    assert mount_res.passed is False
    assert any("'/' " in e or "'/'" in e for e in mount_res.errors)


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_f34_l2_05_non_root_unwritable_install_leaves_no_partial_artifacts(
    repo_root: Path, cli_driver: CliAndWebDriver, tmp_path: Path
) -> None:
    """TC-F34-L2-05：权限不足触发安装中止时前置报错退出，不留残缺半成品文件。"""
    data_dir = tmp_path / "writable_data"
    data_dir.mkdir()
    writable_prefix = tmp_path / "writable_prefix"
    writable_prefix.mkdir()
    ro_config = tmp_path / "readonly_config"
    ro_config.mkdir()
    ro_config.chmod(0o555)
    ro_service = tmp_path / "readonly_service"
    ro_service.mkdir()
    ro_service.chmod(0o555)

    env_file = _write_complete_env_file(tmp_path / "botbod.env", data_dir)
    try:
        res = cli_driver.run_deploy_dry_run(
            repo_root / "deploy" / "install.sh",
            args=(
                "install",
                "--env-file",
                str(env_file),
                "--data-dir",
                str(data_dir),
                "--prefix",
                str(writable_prefix),
                "--config-dir",
                str(ro_config),
                "--service-dir",
                str(ro_service),
            ),
        )
        assert res.returncode != 0
        assert not (ro_config / "botbod.env").exists()
        assert not (ro_service / "botbod-hub.service").exists()
    finally:
        ro_config.chmod(0o755)
        ro_service.chmod(0o755)
