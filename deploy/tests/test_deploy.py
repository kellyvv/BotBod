"""BotBod M5-7（F34 一键部署与容器化配置）离线自动化验收测试套件。"""

from __future__ import annotations

import base64
import configparser
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest
import yaml

DEPLOY_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = DEPLOY_DIR.parent
INSTALL_SH = DEPLOY_DIR / "install.sh"
DOCKERFILE = DEPLOY_DIR / "Dockerfile"
COMPOSE_YML = DEPLOY_DIR / "docker-compose.yml"
ENV_EXAMPLE = DEPLOY_DIR / ".env.example"
SERVICE_UNIT = DEPLOY_DIR / "botbod-hub.service"
COMPLIANCE_SCRIPT = REPO_ROOT / "scripts" / "check_compliance.py"

# TEST_INFRA.md 3.5.2 节规定的全部 15 个中枢环境变量
ALL_15_HUB_ENV_VARS: tuple[str, ...] = (
    "BOTBOD_CONFIG_FILE",
    "BOTBOD_HTTP_HOST",
    "BOTBOD_HTTP_PORT",
    "BOTBOD_MCP_PORT",
    "BOTBOD_DB_PATH",
    "BOTBOD_AUDIT_LEDGER_PATH",
    "BOTBOD_PLUGINS_DIR",
    "BOTBOD_PROVISIONING_HMAC_SECRET",
    "BOTBOD_OAUTH_PUBLIC_KEY",
    "BOTBOD_APPROVAL_TIMEOUT_S",
    "BOTBOD_DND_ENABLED",
    "BOTBOD_CAMERA_AUTHORIZED_NODES",
    "BOTBOD_MEDIA_STUB_MODE",
    "BOTBOD_DISABLE_PUBLIC_ENDPOINTS",
)

# install.sh 强制校验的 8 个核心必需环境变量
REQUIRED_INSTALL_ENV_VARS: tuple[str, ...] = (
    "BOTBOD_HTTP_HOST",
    "BOTBOD_HTTP_PORT",
    "BOTBOD_MCP_PORT",
    "BOTBOD_DB_PATH",
    "BOTBOD_AUDIT_LEDGER_PATH",
    "BOTBOD_PROVISIONING_HMAC_SECRET",
    "BOTBOD_OAUTH_PUBLIC_KEY",
)

# 通过分段拼接构造禁用字面量，防止测试文件自身触发合规检查误报
_FORBIDDEN_TOKEN_PFX = "mg" + "st_"
_FORBIDDEN_DOMAINS: tuple[str, ...] = (
    "gadgets." + "muse.ai",
    "api." + "muse.ai",
    "hatch-api." + "meta.ai",
    "hatch." + "metaaivm.com",
)
_FORBIDDEN_CODEC = "x" + "264"
_PEM_HEADER_PREFIX = "-" * 5 + "BEGIN "


def _clean_base_env() -> dict[str, str]:
    """构造剔除全部 BOTBOD_* 变量但保留基础 PATH 的受控子进程环境。"""
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }


def _complete_valid_env(tmp_path: Path) -> dict[str, str]:
    """构造满足全部必需键的非占位符测试环境变量集合。"""
    env = _clean_base_env()
    env.update(
        {
            "BOTBOD_HTTP_HOST": "127.0.0.1",
            "BOTBOD_HTTP_PORT": "8080",
            "BOTBOD_MCP_PORT": "8081",
            "BOTBOD_DB_PATH": str(tmp_path / "data" / "db" / "botbod.sqlite3"),
            "BOTBOD_AUDIT_LEDGER_PATH": str(tmp_path / "data" / "audit" / "ledger.jsonl"),
            "BOTBOD_PROVISIONING_HMAC_SECRET": "test_hmac_secret_value_for_offline_check",
            "BOTBOD_OAUTH_PUBLIC_KEY": str(tmp_path / "oauth_pub.pem"),
        }
    )
    return env


def _parse_env_file(path: Path) -> dict[str, str]:
    """解析 .env 模板中的键值映射，供测试校验变量覆盖范围与占位符安全性。"""
    parsed: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        parsed[key.strip()] = val.strip()
    return parsed


def _audit_compose_security(compose_path: Path) -> list[str]:
    """对 docker-compose YAML 执行安全基线审计，返回发现的违规项列表。"""
    raw_text = compose_path.read_text(encoding="utf-8")
    data = yaml.safe_load(raw_text)
    violations: list[str] = []

    if "--privileged" in raw_text:
        violations.append("原始文本包含禁止的 --privileged 标志")

    if not isinstance(data, dict) or "services" not in data:
        violations.append("缺少顶层 services 定义")
        return violations

    dangerous_sources = {"/", "/etc", "/var/run/docker.sock", "/proc", "/sys", "/dev"}

    for svc_name, svc in (data.get("services") or {}).items():
        if not isinstance(svc, dict):
            continue
        if svc.get("privileged") is True:
            violations.append(f"服务 {svc_name} 启用了禁止的 privileged: true")
        if svc.get("network_mode") == "host":
            violations.append(f"服务 {svc_name} 使用了禁止的 network_mode: host")
        if svc.get("pid") == "host":
            violations.append(f"服务 {svc_name} 使用了禁止的 pid: host")

        sec_opts = svc.get("security_opt") or []
        if "no-new-privileges:true" not in sec_opts:
            violations.append(f"服务 {svc_name} 未配置 security_opt: no-new-privileges:true")

        cap_drop = svc.get("cap_drop") or []
        if "ALL" not in cap_drop:
            violations.append(f"服务 {svc_name} 未配置 cap_drop: [ALL]")

        if svc.get("cap_add"):
            violations.append(f"服务 {svc_name} 不应额外添加内核能力 cap_add")

        for vol in svc.get("volumes") or []:
            src = ""
            if isinstance(vol, str):
                src = vol.split(":", 1)[0].strip()
            elif isinstance(vol, dict):
                src = str(vol.get("source", "")).strip()
            if src in dangerous_sources:
                violations.append(f"服务 {svc_name} 包含高危宿主机目录挂载: {src}")

    return violations


def _build_minimal_wheel(
    dest_dir: Path,
    pkg_name: str,
    version: str,
    files: dict[str, bytes] | None = None,
    entry_points: str | None = None,
) -> Path:
    """在测试临时目录离线构造标准 PEP 427 纯 Python wheel 包。"""
    norm = re.sub(r"[-_.]+", "_", pkg_name)
    dist_info = f"{norm}-{version}.dist-info"
    whl_path = dest_dir / f"{norm}-{version}-py3-none-any.whl"

    payload: dict[str, bytes] = dict(files or {})
    payload[f"{dist_info}/METADATA"] = (
        f"Metadata-Version: 2.1\nName: {pkg_name}\nVersion: {version}\n".encode()
    )
    payload[f"{dist_info}/WHEEL"] = (
        b"Wheel-Version: 1.0\nGenerator: botbod-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    )
    if entry_points:
        payload[f"{dist_info}/entry_points.txt"] = entry_points.encode("utf-8")

    record_buf = io.StringIO()
    with zipfile.ZipFile(whl_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel_name, content in payload.items():
            zf.writestr(rel_name, content)
            raw_digest = hashlib.sha256(content).digest()
            digest = base64.urlsafe_b64encode(raw_digest).rstrip(b"=").decode()
            record_buf.write(f"{rel_name},sha256={digest},{len(content)}\n")
        record_buf.write(f"{dist_info}/RECORD,,\n")
        zf.writestr(f"{dist_info}/RECORD", record_buf.getvalue().encode("utf-8"))
    return whl_path


def _extract_dep_name_and_version(dep_spec: str) -> tuple[str, str]:
    """从 PEP 508 依赖声明提取包名与满足约束的测试版本号。"""
    pkg = re.split(r"[<>=!~;\[\s]", dep_spec, maxsplit=1)[0].strip()
    m = re.search(r">=\s*([0-9]+(?:\.[0-9]+)*)", dep_spec)
    ver = m.group(1) if m else "1.0.0"
    if ver.count(".") == 1:
        ver = f"{ver}.0"
    return pkg, ver


# ---------------------------------------------------------------------------
# 第 1 层：单特性等价类基础校验（TC-F34-L1-01 .. TC-F34-L1-05）
# ---------------------------------------------------------------------------


def test_shell_scripts_syntax_and_strict_mode() -> None:
    """TC-F34-L1-01：全部部署 Shell 脚本通过 bash -n 且头部启用 set -euo pipefail。"""
    sh_files = sorted(DEPLOY_DIR.glob("*.sh"))
    assert sh_files, "deploy/ 下未找到任何 .sh 部署脚本"

    for script in sh_files:
        assert os.access(script, os.X_OK), f"脚本未赋予可执行权限: {script}"
        proc = subprocess.run(
            ["bash", "-n", str(script)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"bash -n 失败 ({script}): {proc.stderr}"

        lines = script.read_text(encoding="utf-8").splitlines()
        assert lines and lines[0].strip() == "#!/usr/bin/env bash", (
            f"脚本首行必须为 #!/usr/bin/env bash: {script}"
        )
        header_block = "\n".join(lines[:30])
        assert "set -euo pipefail" in header_block, (
            f"脚本前 30 行内未开启 set -euo pipefail: {script}"
        )


def test_docker_compose_schema_and_healthcheck() -> None:
    """TC-F34-L1-02：docker-compose.yml 结构、端口、命名卷与健康检查完整合法。"""
    compose_data = yaml.safe_load(COMPOSE_YML.read_text(encoding="utf-8"))
    assert isinstance(compose_data, dict)

    services = compose_data.get("services")
    assert isinstance(services, dict) and "botbod-hub" in services

    hub = services["botbod-hub"]
    assert hub.get("build", {}).get("dockerfile") == "deploy/Dockerfile"
    assert hub.get("ports"), "botbod-hub 必须映射服务端口"

    declared_volumes = compose_data.get("volumes") or {}
    assert "botbod_data" in declared_volumes, "顶层 volumes 必须声明 botbod_data"
    hub_volumes = hub.get("volumes") or []
    assert any(
        isinstance(v, str) and v.startswith("botbod_data:/var/lib/botbod")
        for v in hub_volumes
    ), "botbod-hub 必须挂载命名卷 botbod_data:/var/lib/botbod"

    hc = hub.get("healthcheck")
    assert isinstance(hc, dict), "botbod-hub 必须配置 healthcheck"
    for field in ("test", "interval", "timeout", "retries"):
        assert field in hc, f"healthcheck 缺少必需字段: {field}"
    assert "/healthz" in " ".join(str(x) for x in hc["test"]), "健康检查必须探测 /healthz"

    # 校验 Dockerfile 同样符合非特权用户、健康检查与禁用包剥离规范
    dockerfile_text = DOCKERFILE.read_text(encoding="utf-8")
    assert "FROM python:3.12-slim" in dockerfile_text
    assert "USER botbod" in dockerfile_text
    assert "EXPOSE 8080 8081" in dockerfile_text
    assert "/healthz" in dockerfile_text
    assert "botbod_hub.app:create_app" in dockerfile_text
    assert _FORBIDDEN_CODEC not in dockerfile_text.lower()

    # 校验 .env.example 中的所有键与 Compose 变量引用兼容
    env_map = _parse_env_file(ENV_EXAMPLE)
    compose_text = COMPOSE_YML.read_text(encoding="utf-8")
    referenced_vars = set(re.findall(r"\$\{(BOTBOD_[A-Z0-9_]+)[:?}]", compose_text))
    assert referenced_vars <= set(env_map.keys()), (
        f"docker-compose.yml 引用了 .env.example 未声明的变量: "
        f"{sorted(referenced_vars - set(env_map.keys()))}"
    )


def test_install_sh_dry_run_zero_side_effects(tmp_path: Path) -> None:
    """TC-F34-L1-03：--dry-run 模式下退出码为 0、打印完整执行计划且零目录修改。"""
    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"
    prefix_dir = tmp_path / "prefix"
    config_dir = tmp_path / "config"
    service_dir = tmp_path / "service"
    for d in (data_dir, log_dir, prefix_dir, config_dir, service_dir):
        d.mkdir()

    proc = subprocess.run(
        [
            "bash",
            str(INSTALL_SH),
            "--dry-run",
            "--env-file",
            str(ENV_EXAMPLE),
            "--data-dir",
            str(data_dir),
            "--log-dir",
            str(log_dir),
            "--prefix",
            str(prefix_dir),
            "--config-dir",
            str(config_dir),
            "--service-dir",
            str(service_dir),
        ],
        env=_clean_base_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"--dry-run 执行失败: {proc.stderr}"
    assert "执行计划" in proc.stdout
    assert str(data_dir) in proc.stdout
    assert str(log_dir) in proc.stdout
    assert str(prefix_dir) in proc.stdout
    assert "未对文件系统执行任何修改" in proc.stdout

    # 断言所有目标目录仍然保持空目录（零副作用）
    for d in (data_dir, log_dir, prefix_dir, config_dir, service_dir):
        assert list(d.iterdir()) == [], f"--dry-run 不应向 {d} 写入任何文件"


def test_systemd_service_security_directives() -> None:
    """TC-F34-L1-04：systemd 服务单元包含必需启动字段、原生变量替换与最小权限加固指令。"""
    parser = configparser.ConfigParser()
    parser.read(SERVICE_UNIT, encoding="utf-8")

    assert parser.has_section("Unit")
    assert parser.has_section("Service")
    assert parser.has_section("Install")

    svc = parser["Service"]
    exec_start = svc.get("ExecStart", "")
    assert "uvicorn" in exec_start
    assert "botbod_hub.app:create_app" in exec_start
    assert ":-" not in exec_start, "systemd ExecStart 不支持 :- 默认值展开语法"
    assert "--host ${BOTBOD_HTTP_HOST}" in exec_start
    assert "--port ${BOTBOD_HTTP_PORT}" in exec_start

    assert svc.get("Restart") == "on-failure"
    assert svc.get("EnvironmentFile") == "/etc/botbod/botbod.env"
    assert svc.get("WorkingDirectory") == "/opt/botbod"
    assert svc.get("StateDirectory") == "botbod"
    assert svc.get("LogsDirectory") == "botbod"

    user = svc.get("User", "")
    group = svc.get("Group", "")
    assert user and user not in {"root", "0"}
    assert group and group not in {"root", "0"}

    assert svc.get("NoNewPrivileges") == "true"
    assert svc.get("PrivateTmp") == "true"
    assert svc.get("ProtectSystem") == "strict"
    assert svc.get("ProtectHome") == "true"
    assert "/var/lib/botbod" in svc.get("ReadWritePaths", "")
    assert "/var/log/botbod" in svc.get("ReadWritePaths", "")


def test_env_example_no_real_secrets() -> None:
    """TC-F34-L1-05：.env.example 完整覆盖 15 个中枢变量且仅含安全占位符，零敏感字面量泄露。"""
    raw_text = ENV_EXAMPLE.read_text(encoding="utf-8")
    env_map = _parse_env_file(ENV_EXAMPLE)

    for var_name in ALL_15_HUB_ENV_VARS:
        assert var_name in env_map, f".env.example 缺少环境变量定义: {var_name}"
    assert "BOTBOD_BIND_ADDR" in env_map
    assert "BOTBOD_WEB_PORT" in env_map

    # 敏感键必须显式使用 REPLACE_WITH_ 安全占位符
    assert env_map["BOTBOD_PROVISIONING_HMAC_SECRET"].startswith("REPLACE_WITH_")
    assert env_map["BOTBOD_OAUTH_PUBLIC_KEY"].startswith("REPLACE_WITH_")

    # 禁止出现任何专有令牌前缀、专有域名、PEM 私钥头或禁用编码器字样
    assert _FORBIDDEN_TOKEN_PFX not in raw_text
    for domain in _FORBIDDEN_DOMAINS:
        assert domain not in raw_text
    assert f"{_PEM_HEADER_PREFIX}" not in raw_text
    assert _FORBIDDEN_CODEC not in raw_text.lower()


# ---------------------------------------------------------------------------
# 第 2 层：边界、极值与非法拒绝（TC-F34-L2-01 .. TC-F34-L2-05）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("missing_var", REQUIRED_INSTALL_ENV_VARS)
def test_install_sh_rejects_missing_required_env(tmp_path: Path, missing_var: str) -> None:
    """TC-F34-L2-01：缺失任一必需环境变量时精确报错指出缺失变量名并退出非零。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    env = _complete_valid_env(tmp_path)
    env.pop(missing_var)

    proc = subprocess.run(
        [
            "bash",
            str(INSTALL_SH),
            "--dry-run",
            "--data-dir",
            str(data_dir),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0, f"缺失 {missing_var} 时应当拒绝执行"
    assert missing_var in proc.stderr, f"错误输出未明确指出缺失变量名 {missing_var}: {proc.stderr}"


def test_install_sh_rejects_unknown_flag() -> None:
    """TC-F34-L2-02：传入未知参数 --unknown-flag 时以非零码退出并打印清晰用法说明。"""
    proc = subprocess.run(
        ["bash", str(INSTALL_SH), "--unknown-flag"],
        env=_clean_base_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "Usage:" in proc.stderr or "用法" in proc.stderr
    assert "--unknown-flag" in proc.stderr


def test_install_sh_blocks_unwritable_data_dir_on_dry_run(tmp_path: Path) -> None:
    """TC-F34-L2-03：--data-dir 为不可写目录时即使启用 --dry-run 也必须预检拦截并退出非零。"""
    ro_data_dir = tmp_path / "readonly_data"
    ro_data_dir.mkdir()
    os.chmod(ro_data_dir, stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP)

    try:
        proc = subprocess.run(
            [
                "bash",
                str(INSTALL_SH),
                "--dry-run",
                "--env-file",
                str(ENV_EXAMPLE),
                "--data-dir",
                str(ro_data_dir),
            ],
            env=_clean_base_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0, "不可写数据目录在 --dry-run 预检阶段必须失败"
        assert "不可写" in proc.stderr
        assert list(ro_data_dir.iterdir()) == []
    finally:
        os.chmod(ro_data_dir, stat.S_IRWXU)


def test_docker_compose_forbids_privileged_and_root_mount(tmp_path: Path) -> None:
    """TC-F34-L2-04：生产 Compose 通过安全审计，而注入特权与根挂载的隔离副本立即被检出。"""
    prod_violations = _audit_compose_security(COMPOSE_YML)
    assert prod_violations == [], f"生产 docker-compose.yml 存在安全违规: {prod_violations}"

    # 在隔离临时副本构造违规配置并确认审计器精确拦截
    bad_compose = tmp_path / "bad-compose.yml"
    bad_data = yaml.safe_load(COMPOSE_YML.read_text(encoding="utf-8"))
    bad_data["services"]["botbod-hub"]["privileged"] = True
    bad_data["services"]["botbod-hub"]["volumes"] = ["/:/host"]
    bad_compose.write_text(yaml.safe_dump(bad_data, sort_keys=False), encoding="utf-8")

    bad_violations = _audit_compose_security(bad_compose)
    assert any("privileged: true" in item for item in bad_violations)
    assert any("高危宿主机目录挂载: /" in item for item in bad_violations)


def test_install_sh_non_root_system_dir_preflight_no_partial_files(tmp_path: Path) -> None:
    """TC-F34-L2-05：权限不足执行写入型子命令时前置拦截并保证零残缺半成品残留。"""
    if os.geteuid() == 0:
        pytest.skip("当前以超级用户运行，跳过非特权权限不足拦截测试")

    writable_data_dir = tmp_path / "writable_data"
    writable_log_dir = tmp_path / "writable_logs"
    writable_prefix = tmp_path / "writable_prefix"
    writable_config = tmp_path / "writable_config"
    ro_service_dir = tmp_path / "ro_service_dir"

    writable_data_dir.mkdir()
    writable_log_dir.mkdir()
    writable_prefix.mkdir()
    writable_config.mkdir()
    ro_service_dir.mkdir()
    os.chmod(ro_service_dir, stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP)

    try:
        proc = subprocess.run(
            [
                "bash",
                str(INSTALL_SH),
                "install",
                "--skip-venv",
                "--data-dir",
                str(writable_data_dir),
                "--log-dir",
                str(writable_log_dir),
                "--prefix",
                str(writable_prefix),
                "--config-dir",
                str(writable_config),
                "--service-dir",
                str(ro_service_dir),
            ],
            env=_complete_valid_env(tmp_path),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0, "服务目录不可写时应当在前置门控阶段拦截退出"
        assert "不可写" in proc.stderr or "权限" in proc.stderr

        # 前置拦截必须在任何创建操作前完成，可写目录中不能有任何半成品残留
        assert list(writable_data_dir.iterdir()) == []
        assert list(writable_log_dir.iterdir()) == []
        assert list(writable_prefix.iterdir()) == []
        assert list(writable_config.iterdir()) == []
        assert list(ro_service_dir.iterdir()) == []
    finally:
        os.chmod(ro_service_dir, stat.S_IRWXU)


def test_install_sh_non_root_default_system_dirs_blocked_without_overrides(tmp_path: Path) -> None:
    """TC-F34-L2-05b：非特权用户未覆盖系统目录时，直接拦截默认系统路径且零残留。"""
    if os.geteuid() == 0:
        pytest.skip("当前以超级用户运行，跳过非特权权限不足拦截测试")

    writable_data_dir = tmp_path / "writable_data"
    writable_data_dir.mkdir()

    proc = subprocess.run(
        [
            "bash",
            str(INSTALL_SH),
            "install-service",
            "--data-dir",
            str(writable_data_dir),
        ],
        env=_complete_valid_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "非特权用户" in proc.stderr or "不可写" in proc.stderr
    assert list(writable_data_dir.iterdir()) == []


# ---------------------------------------------------------------------------
# 第 3 层：跨特性合规联动（TC-L3-40）与第 2 轮全面回归验证
# ---------------------------------------------------------------------------


def test_deploy_compliance_gate_positive_and_negative(tmp_path: Path) -> None:
    """TC-L3-40：deploy/ 全量文件通过合规门控，注入分段拼接违规令牌的隔离副本立即被拦截。"""
    pos_proc = subprocess.run(
        [
            sys.executable,
            str(COMPLIANCE_SCRIPT),
            "--root",
            str(DEPLOY_DIR),
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert pos_proc.returncode == 0, f"deploy/ 合规扫描失败: {pos_proc.stdout}\n{pos_proc.stderr}"
    pos_report = json.loads(pos_proc.stdout)
    assert pos_report["passed"] is True
    assert pos_report["violations"] == []
    assert pos_report["scanned_files"] >= 7

    # 在隔离临时目录动态构造违规样本（源码不落盘完整违规字面量）
    bad_deploy = tmp_path / "deploy_copy"
    shutil.copytree(DEPLOY_DIR, bad_deploy)
    injected_env = bad_deploy / ".env.example"
    fake_token = _FORBIDDEN_TOKEN_PFX + "0123456789abcdef0123456789"
    injected_env.write_text(
        injected_env.read_text(encoding="utf-8") + f"\nBOTBOD_BAD_LEAK={fake_token}\n",
        encoding="utf-8",
    )

    neg_proc = subprocess.run(
        [
            sys.executable,
            str(COMPLIANCE_SCRIPT),
            "--root",
            str(bad_deploy),
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert neg_proc.returncode == 1, "注入违规令牌后合规门控必须返回退出码 1"
    neg_report = json.loads(neg_proc.stdout)
    assert neg_report["passed"] is False
    assert any(v["rule_id"] == "R5-MUSEBIND" for v in neg_report["violations"])


def test_install_sh_install_service_sandbox_renders_unit_and_env(tmp_path: Path) -> None:
    """补充验证：install-service 在沙箱可写目录正确渲染 0600 环境文件与服务单元。"""
    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"
    prefix_dir = tmp_path / "prefix"
    config_dir = tmp_path / "config"
    service_dir = tmp_path / "service"
    for d in (data_dir, log_dir, prefix_dir, config_dir, service_dir):
        d.mkdir()

    proc = subprocess.run(
        [
            "bash",
            str(INSTALL_SH),
            "install-service",
            "--strict-secrets",
            "--service-user",
            "edgebod",
            "--data-dir",
            str(data_dir),
            "--log-dir",
            str(log_dir),
            "--prefix",
            str(prefix_dir),
            "--config-dir",
            str(config_dir),
            "--service-dir",
            str(service_dir),
        ],
        env=_complete_valid_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"沙箱 install-service 失败: {proc.stderr}"

    rendered_env = config_dir / "botbod.env"
    rendered_unit = service_dir / "botbod-hub.service"
    assert rendered_env.is_file()
    assert rendered_unit.is_file()
    assert stat.S_IMODE(rendered_env.stat().st_mode) == 0o600
    assert (data_dir / "db").is_dir()
    assert (data_dir / "audit").is_dir()
    assert log_dir.is_dir()

    unit_parser = configparser.ConfigParser()
    unit_parser.read(rendered_unit, encoding="utf-8")
    svc = unit_parser["Service"]
    assert svc["User"] == "edgebod"
    assert svc["Group"] == "edgebod"
    assert svc["EnvironmentFile"] == f"{config_dir}/botbod.env"
    assert str(prefix_dir) in svc["ExecStart"]
    assert ":-" not in svc["ExecStart"]
    assert str(data_dir) in svc["ReadWritePaths"]
    assert str(log_dir) in svc["ReadWritePaths"]


def test_install_sh_strict_secrets_rejects_placeholders(tmp_path: Path) -> None:
    """补充验证：启用 --strict-secrets 时拒绝 .env.example 中的占位符密钥。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    proc = subprocess.run(
        [
            "bash",
            str(INSTALL_SH),
            "check",
            "--strict-secrets",
            "--env-file",
            str(ENV_EXAMPLE),
            "--data-dir",
            str(data_dir),
        ],
        env=_clean_base_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "占位符" in proc.stderr


def test_install_sh_check_subcommand_and_missing_env_file(tmp_path: Path) -> None:
    """补充验证：check 子命令放行有效环境，缺失指定 --env-file 时报错退出。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    ok_proc = subprocess.run(
        [
            "bash",
            str(INSTALL_SH),
            "check",
            "--strict-secrets",
            "--data-dir",
            str(data_dir),
        ],
        env=_complete_valid_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_proc.returncode == 0, f"check 子命令失败: {ok_proc.stderr}"
    assert "预检通过" in ok_proc.stdout

    missing_proc = subprocess.run(
        [
            "bash",
            str(INSTALL_SH),
            "preflight",
            "--env-file",
            str(tmp_path / "nonexistent.env"),
            "--data-dir",
            str(data_dir),
        ],
        env=_clean_base_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing_proc.returncode != 0
    assert "不存在或不可读" in missing_proc.stderr


def test_dockerfile_merges_all_workspace_dependencies_including_pyjwt(tmp_path: Path) -> None:
    """回归验证：Dockerfile 合并根工程与子包全部三方依赖（含 pyjwt），而非 --no-deps 漏装。"""
    dockerfile_text = DOCKERFILE.read_text(encoding="utf-8")
    assert "tomllib" in dockerfile_text
    assert "HEALTHCHECK" in dockerfile_text
    assert "http://127.0.0.1:8080/healthz" in dockerfile_text
    assert '"--host", "0.0.0.0", "--port", "8080"' in dockerfile_text

    # 收集仓库内所有 pyproject.toml 声明的真实三方包集合作为基线
    pyproject_files = [REPO_ROOT / "pyproject.toml"]
    for cand in [
        REPO_ROOT / "hub" / "pyproject.toml",
        REPO_ROOT / "adapters" / "_sdk" / "pyproject.toml",
        *sorted((REPO_ROOT / "adapters").glob("*/pyproject.toml")),
    ]:
        if cand.is_file() and cand not in pyproject_files:
            pyproject_files.append(cand)

    expected_deps: set[str] = set()
    local_pkg_names: set[str] = set()
    for pf in pyproject_files:
        parsed = tomllib.loads(pf.read_text(encoding="utf-8"))
        proj = parsed.get("project", {})
        if proj.get("name"):
            local_pkg_names.add(re.sub(r"[-_.]+", "-", proj["name"]).lower())
        for dep in proj.get("dependencies", []):
            expected_deps.add(dep)

    assert any(d.lower().startswith("pyjwt") for d in expected_deps), "hub 依赖应包含 pyjwt"

    # 从 Dockerfile 提取实际内联 Python 依赖提取脚本并模拟执行，核对传给 pip install 的三方包清单
    match = re.search(r'RUN python -c "([^"]+)"', dockerfile_text)
    assert match is not None, "Dockerfile 缺少 tomllib 依赖提取安装步骤"
    inline_code = match.group(1).replace("/app/", f"{REPO_ROOT.as_posix()}/")

    captured_cmds: list[list[str]] = []

    def _fake_check_call(cmd: list[str]) -> int:
        captured_cmds.append(list(cmd))
        return 0

    fake_subprocess = type(sys)("subprocess")
    fake_subprocess.check_call = _fake_check_call  # type: ignore[attr-defined]
    exec_ns = {"subprocess": fake_subprocess}
    # 替换内联脚本中的 import subprocess 为使用桩对象的执行环境
    patched_code = inline_code.replace(
        "import pathlib, re, subprocess, sys, tomllib",
        "import pathlib, re, sys, tomllib",
    )
    exec(patched_code, exec_ns)

    assert captured_cmds, "Dockerfile 依赖提取脚本未触发 pip install"
    pip_cmd = captured_cmds[0]
    installed_specs = set(pip_cmd[pip_cmd.index("--no-cache-dir") + 1 :])
    expected_third_party = {
        d
        for d in expected_deps
        if re.sub(r"[-_.]+", "-", re.split(r"[<>=!~;\[\s]", d, maxsplit=1)[0]).lower()
        not in local_pkg_names
    }
    assert expected_third_party <= installed_specs
    assert any(d.lower().startswith("pyjwt") for d in installed_specs)


def test_docker_compose_and_env_example_consistency_and_custom_ports() -> None:
    """回归验证：复用 .env.example 与自定义端口时，容器内监听与路径及端口映射自洽。"""
    compose_data = yaml.safe_load(COMPOSE_YML.read_text(encoding="utf-8"))
    hub = compose_data["services"]["botbod-hub"]

    # env_file 必须采用 Compose V2 required: false 写法
    env_files = hub.get("env_file")
    assert env_files == [{"path": ".env", "required": False}]

    # 即便 .env.example 中设置了宿主机值，Compose environment 仍强锁容器内部地址与路径
    env_example_map = _parse_env_file(ENV_EXAMPLE)
    assert env_example_map["BOTBOD_HTTP_HOST"] == "127.0.0.1"
    assert env_example_map["BOTBOD_PLUGINS_DIR"] == "/opt/botbod/adapters"

    env_cfg = hub["environment"]
    assert env_cfg["BOTBOD_HTTP_HOST"] == "0.0.0.0"
    assert str(env_cfg["BOTBOD_HTTP_PORT"]) == "8080"
    assert str(env_cfg["BOTBOD_MCP_PORT"]) == "8081"
    assert env_cfg["BOTBOD_PLUGINS_DIR"] == "/app/adapters"
    assert env_cfg["BOTBOD_DB_PATH"] == "/var/lib/botbod/db/botbod.sqlite3"
    assert env_cfg["BOTBOD_AUDIT_LEDGER_PATH"] == "/var/lib/botbod/audit/ledger.jsonl"

    ports = hub["ports"]
    assert "${BOTBOD_BIND_ADDR:-127.0.0.1}:${BOTBOD_HTTP_PORT:-8080}:8080" in ports
    assert "${BOTBOD_BIND_ADDR:-127.0.0.1}:${BOTBOD_MCP_PORT:-8081}:8081" in ports

    hc_cmd = " ".join(str(x) for x in hub["healthcheck"]["test"])
    assert "http://127.0.0.1:8080/healthz" in hc_cmd


@pytest.mark.parametrize("blank_val", ["   ", "\t  \t", "\n \t"])
def test_install_sh_rejects_whitespace_only_required_env(tmp_path: Path, blank_val: str) -> None:
    """回归验证：必需环境变量为纯空白符时严格拒绝并明确报错变量名。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    env = _complete_valid_env(tmp_path)
    env["BOTBOD_PROVISIONING_HMAC_SECRET"] = blank_val

    proc = subprocess.run(
        ["bash", str(INSTALL_SH), "check", "--data-dir", str(data_dir)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "BOTBOD_PROVISIONING_HMAC_SECRET" in proc.stderr


def test_install_sh_rejects_whitespace_only_in_env_file(tmp_path: Path) -> None:
    """回归验证：.env 文件中纯空白或引号内纯空白值同样被拒绝。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    base = _complete_valid_env(tmp_path)

    for bad_line in (
        "BOTBOD_PROVISIONING_HMAC_SECRET=   ",
        'BOTBOD_PROVISIONING_HMAC_SECRET="   " # comment',
    ):
        env_file = tmp_path / "bad.env"
        lines = [
            f"{k}={v}"
            for k, v in base.items()
            if k.startswith("BOTBOD_") and k != "BOTBOD_PROVISIONING_HMAC_SECRET"
        ]
        lines.append(bad_line)
        env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

        proc = subprocess.run(
            [
                "bash",
                str(INSTALL_SH),
                "check",
                "--env-file",
                str(env_file),
                "--data-dir",
                str(data_dir),
            ],
            env=_clean_base_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 1
        assert "BOTBOD_PROVISIONING_HMAC_SECRET" in proc.stderr


@pytest.mark.parametrize(
    "flag",
    [
        "--env-file",
        "-e",
        "--data-dir",
        "--log-dir",
        "--prefix",
        "--service-dir",
        "--config-dir",
        "--service-user",
        "--python",
        "--wheelhouse",
    ],
)
def test_install_sh_rejects_empty_option_values(tmp_path: Path, flag: str) -> None:
    """回归验证：全部接收路径/值参数的选项传入空串时立即退出码 2 并打印用法。"""
    proc = subprocess.run(
        ["bash", str(INSTALL_SH), "check", flag, ""],
        env=_complete_valid_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "不能为空" in proc.stderr
    assert "用法:" in proc.stderr or "Usage:" in proc.stderr

    if flag.startswith("--"):
        inline_proc = subprocess.run(
            ["bash", str(INSTALL_SH), "check", f"{flag}="],
            env=_complete_valid_env(tmp_path),
            capture_output=True,
            text=True,
            check=False,
        )
        assert inline_proc.returncode == 2
        assert "不能为空" in inline_proc.stderr


def test_install_sh_env_parser_handles_inline_comments_and_quotes(tmp_path: Path) -> None:
    """回归验证：load_env_file 正确剥离引号外行内 # 注释与尾部空白，同时保留引号内 #。"""
    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"
    config_dir = tmp_path / "config"
    service_dir = tmp_path / "service"
    for d in (data_dir, log_dir, config_dir, service_dir):
        d.mkdir()

    env_file = tmp_path / "inline.env"
    env_file.write_text(
        "\n".join(
            [
                'BOTBOD_HTTP_HOST="127.0.0.1" # 行内注释',
                "BOTBOD_HTTP_PORT=8080   # 无引号尾部空白与注释",
                "BOTBOD_MCP_PORT='8081'   # 单引号后注释",
                f"BOTBOD_DB_PATH={data_dir}/db/botbod.sqlite3",
                f"BOTBOD_AUDIT_LEDGER_PATH={data_dir}/audit/ledger.jsonl",
                "BOTBOD_PROVISIONING_HMAC_SECRET='hmac#inside_single' # 单引号内保留井号",
                'BOTBOD_OAUTH_PUBLIC_KEY="key#inside_double"   # 双引号内保留井号',
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [
            "bash",
            str(INSTALL_SH),
            "install-service",
            "--env-file",
            str(env_file),
            "--data-dir",
            str(data_dir),
            "--log-dir",
            str(log_dir),
            "--config-dir",
            str(config_dir),
            "--service-dir",
            str(service_dir),
        ],
        env=_clean_base_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"解析带引号和行内注释失败: {proc.stderr}"

    rendered = _parse_env_file(config_dir / "botbod.env")
    assert rendered["BOTBOD_HTTP_HOST"] == "127.0.0.1"
    assert rendered["BOTBOD_HTTP_PORT"] == "8080"
    assert rendered["BOTBOD_MCP_PORT"] == "8081"
    assert rendered["BOTBOD_PROVISIONING_HMAC_SECRET"] == "hmac#inside_single"
    assert rendered["BOTBOD_OAUTH_PUBLIC_KEY"] == "key#inside_double"


def test_install_sh_rejects_multiline_env_var_with_clean_rollback(tmp_path: Path) -> None:
    """回归验证：环境变量含真实换行符时拒绝写入 botbod.env 并完全回滚新建目录。"""
    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"
    config_dir = tmp_path / "config"
    service_dir = tmp_path / "service"
    for d in (data_dir, log_dir, config_dir, service_dir):
        d.mkdir()

    env = _complete_valid_env(tmp_path)
    env["BOTBOD_OAUTH_PUBLIC_KEY"] = "line1_pub_key\nline2_pub_key\nline3_end"

    proc = subprocess.run(
        [
            "bash",
            str(INSTALL_SH),
            "install-service",
            "--data-dir",
            str(data_dir),
            "--log-dir",
            str(log_dir),
            "--config-dir",
            str(config_dir),
            "--service-dir",
            str(service_dir),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "换行符" in proc.stderr
    assert not (config_dir / "botbod.env").exists()
    assert list(data_dir.iterdir()) == []
    assert list(config_dir.iterdir()) == []
    assert list(service_dir.iterdir()) == []


def test_install_sh_render_service_unit_no_path_crosstalk(tmp_path: Path) -> None:
    """回归验证：--prefix 含 /var/lib/botbod 与 /etc/botbod 子串时单遍替换绝不发生路径串扰。"""
    data_dir = tmp_path / "custom_data"
    log_dir = tmp_path / "custom_logs"
    prefix_dir = tmp_path / "var" / "lib" / "botbod" / "etc" / "botbod" / "app"
    config_dir = tmp_path / "custom_cfg"
    service_dir = tmp_path / "custom_svc"
    for d in (data_dir, log_dir, prefix_dir, config_dir, service_dir):
        d.mkdir(parents=True)

    proc = subprocess.run(
        [
            "bash",
            str(INSTALL_SH),
            "install-service",
            "--data-dir",
            str(data_dir),
            "--log-dir",
            str(log_dir),
            "--prefix",
            str(prefix_dir),
            "--config-dir",
            str(config_dir),
            "--service-dir",
            str(service_dir),
        ],
        env=_complete_valid_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    parser = configparser.ConfigParser()
    parser.read(service_dir / "botbod-hub.service", encoding="utf-8")
    svc = parser["Service"]
    assert svc["WorkingDirectory"] == str(prefix_dir)
    assert svc["EnvironmentFile"] == f"{config_dir}/botbod.env"
    assert svc["ExecStart"].startswith(f"{prefix_dir}/.venv/bin/uvicorn ")
    assert svc["ReadWritePaths"] == f"{data_dir} {log_dir}"


def test_install_sh_blocks_existing_dir_as_target_file(tmp_path: Path) -> None:
    """回归验证：目标服务文件位置已存在同名目录时明确报错并全回滚，禁止 mv 入目录内。"""
    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"
    config_dir = tmp_path / "config"
    service_dir = tmp_path / "service"
    for d in (data_dir, log_dir, config_dir, service_dir):
        d.mkdir()
    blocking_dir = service_dir / "botbod-hub.service"
    blocking_dir.mkdir()

    proc = subprocess.run(
        [
            "bash",
            str(INSTALL_SH),
            "install-service",
            "--data-dir",
            str(data_dir),
            "--log-dir",
            str(log_dir),
            "--config-dir",
            str(config_dir),
            "--service-dir",
            str(service_dir),
        ],
        env=_complete_valid_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "目录" in proc.stderr
    assert list(blocking_dir.iterdir()) == []
    assert list(data_dir.iterdir()) == []
    assert list(config_dir.iterdir()) == []


def test_install_sh_midflight_install_failure_rolls_back_all_artifacts(tmp_path: Path) -> None:
    """回归验证：执行期中途故障（如阻塞普通文件或失败离线 wheelhouse）必须完整清理零半成品。"""
    # 场景一：--prefix/spec 预先存在普通文件导致目录复制阶段失败
    data_dir = tmp_path / "s1_data"
    log_dir = tmp_path / "s1_logs" / "nested"
    prefix_dir = tmp_path / "s1_prefix"
    config_dir = tmp_path / "s1_config"
    service_dir = tmp_path / "s1_service"
    for d in (data_dir, prefix_dir, config_dir, service_dir):
        d.mkdir()
    blocking_spec = prefix_dir / "spec"
    blocking_spec.write_text("blocker", encoding="utf-8")

    proc1 = subprocess.run(
        [
            "bash",
            str(INSTALL_SH),
            "install",
            "--skip-venv",
            "--data-dir",
            str(data_dir),
            "--log-dir",
            str(log_dir),
            "--prefix",
            str(prefix_dir),
            "--config-dir",
            str(config_dir),
            "--service-dir",
            str(service_dir),
        ],
        env=_complete_valid_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc1.returncode != 0
    assert list(data_dir.iterdir()) == []
    assert not (tmp_path / "s1_logs").exists()
    assert sorted(p.name for p in prefix_dir.iterdir()) == ["spec"]

    # 场景二：未传 --skip-venv 且指向空离线目录导致安装失败，已创建的 .venv 与代码全部回滚
    s2_data = tmp_path / "s2_data"
    s2_log = tmp_path / "s2_logs"
    s2_prefix = tmp_path / "s2_prefix"
    s2_config = tmp_path / "s2_config"
    s2_service = tmp_path / "s2_service"
    empty_wheelhouse = tmp_path / "empty_wheelhouse"
    for d in (s2_data, s2_log, s2_prefix, s2_config, s2_service, empty_wheelhouse):
        d.mkdir()

    proc2 = subprocess.run(
        [
            "bash",
            str(INSTALL_SH),
            "install",
            "--python",
            sys.executable,
            "--wheelhouse",
            str(empty_wheelhouse),
            "--data-dir",
            str(s2_data),
            "--log-dir",
            str(s2_log),
            "--prefix",
            str(s2_prefix),
            "--config-dir",
            str(s2_config),
            "--service-dir",
            str(s2_service),
        ],
        env=_complete_valid_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc2.returncode != 0
    assert list(s2_data.iterdir()) == []
    assert list(s2_prefix.iterdir()) == []
    assert list(s2_config.iterdir()) == []
    assert list(s2_service.iterdir()) == []


def test_install_sh_install_skip_venv_and_real_venv_with_wheelhouse(tmp_path: Path) -> None:
    """回归验证：--skip-venv 跳过虚拟环境且支持幂等重跑；默认 install 真实创建 .venv 并装齐依赖。"""
    # A. 验证 --skip-venv 的 dry-run 与真实执行幂等性
    sv_data = tmp_path / "sv_data"
    sv_log = tmp_path / "sv_logs"
    sv_prefix = tmp_path / "sv_prefix"
    sv_config = tmp_path / "sv_config"
    sv_service = tmp_path / "sv_service"
    for d in (sv_data, sv_log, sv_prefix, sv_config, sv_service):
        d.mkdir()

    dry_proc = subprocess.run(
        [
            "bash",
            str(INSTALL_SH),
            "install",
            "--dry-run",
            "--skip-venv",
            "--data-dir",
            str(sv_data),
            "--log-dir",
            str(sv_log),
            "--prefix",
            str(sv_prefix),
            "--config-dir",
            str(sv_config),
            "--service-dir",
            str(sv_service),
        ],
        env=_complete_valid_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert dry_proc.returncode == 0
    assert "--skip-venv" in dry_proc.stdout

    for _ in range(2):
        sv_proc = subprocess.run(
            [
                "bash",
                str(INSTALL_SH),
                "install",
                "--skip-venv",
                "--data-dir",
                str(sv_data),
                "--log-dir",
                str(sv_log),
                "--prefix",
                str(sv_prefix),
                "--config-dir",
                str(sv_config),
                "--service-dir",
                str(sv_service),
            ],
            env=_complete_valid_env(tmp_path),
            capture_output=True,
            text=True,
            check=False,
        )
        assert sv_proc.returncode == 0, sv_proc.stderr

    assert not (sv_prefix / ".venv").exists()
    assert (sv_prefix / "hub" / "pyproject.toml").is_file()
    assert not (sv_prefix / "hub" / "hub").exists()
    assert not (sv_prefix / "spec" / "spec").exists()

    # B. 在离线临时 wheelhouse 构造三方测试 wheel 及极简 PEP 517 后端，真实跑通 venv 安装
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir()

    build_meta_code = (
        b"import io, pathlib, re, tomllib, zipfile\n"
        b"def get_requires_for_build_wheel(config_settings=None):\n"
        b"    return []\n"
        b"def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):\n"
        b"    meta = tomllib.loads(pathlib.Path('pyproject.toml').read_text(encoding='utf-8'))\n"
        b"    proj = meta['project']\n"
        b"    name = proj['name']\n"
        b"    ver = proj.get('version', '0.1.0')\n"
        b"    norm = re.sub(r'[-_.]+', '_', name)\n"
        b"    whl_name = f'{norm}-{ver}-py3-none-any.whl'\n"
        b"    dist = f'{norm}-{ver}.dist-info'\n"
        b"    out = pathlib.Path(wheel_directory) / whl_name\n"
        b"    src_root = pathlib.Path('src')\n"
        b"    with zipfile.ZipFile(out, 'w') as zf:\n"
        b"        m_txt = f'Metadata-Version: 2.1\\nName: {name}\\nVersion: {ver}\\n'\n"
        b"        w_txt = 'Wheel-Version: 1.0\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n'\n"
        b"        zf.writestr(f'{dist}/METADATA', m_txt)\n"
        b"        zf.writestr(f'{dist}/WHEEL', w_txt)\n"
        b"        zf.writestr(f'{dist}/RECORD', '')\n"
        b"        if src_root.is_dir():\n"
        b"            for f in src_root.rglob('*'):\n"
        b"                if f.is_file() and '__pycache__' not in f.parts:\n"
        b"                    zf.write(f, f.relative_to(src_root).as_posix())\n"
        b"    return whl_name\n"
    )
    _build_minimal_wheel(
        wheelhouse,
        "setuptools",
        "75.0.0",
        files={
            "setuptools/__init__.py": b"",
            "setuptools/build_meta.py": build_meta_code,
        },
    )

    all_deps: set[str] = set()
    for pf in [
        REPO_ROOT / "pyproject.toml",
        REPO_ROOT / "hub" / "pyproject.toml",
        REPO_ROOT / "adapters" / "_sdk" / "pyproject.toml",
        *sorted((REPO_ROOT / "adapters").glob("*/pyproject.toml")),
    ]:
        if pf.is_file():
            for dep in tomllib.loads(pf.read_text(encoding="utf-8")).get("project", {}).get(
                "dependencies", []
            ):
                all_deps.add(dep)

    seen_pkgs: set[str] = set()
    for dep in sorted(all_deps):
        pkg_name, pkg_ver = _extract_dep_name_and_version(dep)
        pkg_norm = re.sub(r"[-_.]+", "_", pkg_name).lower()
        if pkg_norm in seen_pkgs:
            continue
        seen_pkgs.add(pkg_norm)
        if pkg_norm == "uvicorn":
            _build_minimal_wheel(
                wheelhouse,
                pkg_name,
                pkg_ver,
                files={"uvicorn.py": b"def main():\n    print('uvicorn-ok')\n"},
                entry_points="[console_scripts]\nuvicorn = uvicorn:main\n",
            )
        else:
            _build_minimal_wheel(wheelhouse, pkg_name, pkg_ver)

    real_data = tmp_path / "real_data"
    real_log = tmp_path / "real_logs"
    real_prefix = tmp_path / "real_prefix"
    real_config = tmp_path / "real_config"
    real_service = tmp_path / "real_service"
    for d in (real_data, real_log, real_prefix, real_config, real_service):
        d.mkdir()

    install_proc = subprocess.run(
        [
            "bash",
            str(INSTALL_SH),
            "install",
            "--python",
            sys.executable,
            "--wheelhouse",
            str(wheelhouse),
            "--data-dir",
            str(real_data),
            "--log-dir",
            str(real_log),
            "--prefix",
            str(real_prefix),
            "--config-dir",
            str(real_config),
            "--service-dir",
            str(real_service),
        ],
        env=_complete_valid_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert install_proc.returncode == 0, (
        f"真实 venv 安装失败:\n{install_proc.stdout}\n{install_proc.stderr}"
    )

    venv_py = real_prefix / ".venv" / "bin" / "python"
    venv_uvicorn = real_prefix / ".venv" / "bin" / "uvicorn"
    assert venv_py.is_file()
    assert venv_uvicorn.is_file() and os.access(venv_uvicorn, os.X_OK)

    # 验证新虚拟环境已真实安装 botbod-hub、botbod-adapter-sdk 与 pyjwt，且 uvicorn 可执行
    verify_py_code = (
        "import importlib.metadata, importlib.util, pathlib, sys; "
        "dists = {d.metadata['Name'].lower(): str(d.version) "
        "for d in importlib.metadata.distributions()}; "
        "assert 'botbod-hub' in dists, dists; "
        "assert 'botbod-adapter-sdk' in dists, dists; "
        "assert 'pyjwt' in dists, dists; "
        "spec = importlib.util.find_spec('botbod_hub'); "
        "assert spec is not None and spec.origin and sys.prefix in spec.origin; "
        "print('venv-verified-ok')"
    )
    import_proc = subprocess.run(
        [str(venv_py), "-c", verify_py_code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert import_proc.returncode == 0, import_proc.stderr
    assert "venv-verified-ok" in import_proc.stdout

    uvicorn_proc = subprocess.run(
        [str(venv_uvicorn)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert uvicorn_proc.returncode == 0
    assert "uvicorn-ok" in uvicorn_proc.stdout


def test_install_sh_docker_up_passes_env_file(tmp_path: Path) -> None:
    """回归验证：docker-up 显式透传 --env-file 参数或工作区 .env 到 docker compose。"""
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    log_args_file = tmp_path / "docker_calls.log"
    docker_stub = stub_bin / "docker"
    docker_stub.write_text(
        f"#!/usr/bin/env bash\n"
        f'if [ "$1" = "compose" ] && [ "$2" = "version" ]; then\n'
        f"  echo 'Docker Compose version v2.29.0'\n"
        f"  exit 0\n"
        f"fi\n"
        f'printf "%s\\n" "$*" >> "{log_args_file}"\n',
        encoding="utf-8",
    )
    os.chmod(docker_stub, stat.S_IRWXU)

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    custom_env_file = tmp_path / "custom.env"
    custom_env_file.write_text(
        "\n".join(
            f"{k}={v}"
            for k, v in _complete_valid_env(tmp_path).items()
            if k.startswith("BOTBOD_")
        )
        + "\n",
        encoding="utf-8",
    )

    env = _clean_base_env()
    env["PATH"] = f"{stub_bin}:{env['PATH']}"

    proc = subprocess.run(
        [
            "bash",
            str(INSTALL_SH),
            "docker-up",
            "--env-file",
            str(custom_env_file),
            "--data-dir",
            str(data_dir),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    recorded = log_args_file.read_text(encoding="utf-8")
    assert f"--env-file {custom_env_file}" in recorded
    assert "up -d --build" in recorded


def test_1_0_voice_mdns_and_quick_tunnel_compose_baseline() -> None:
    """验证 1.0 一键容器化配置：内置 ffmpeg/espeak-ng、可选语音依赖、mDNS 与免注册临时隧道档。"""
    dockerfile_text = DOCKERFILE.read_text(encoding="utf-8")
    assert "ffmpeg" in dockerfile_text
    assert "espeak-ng" in dockerfile_text
    assert "ARG INSTALL_VOICE_DEPS=true" in dockerfile_text
    assert "edge-tts" in dockerfile_text and "faster-whisper" in dockerfile_text
    assert "HF_HOME=/var/lib/botbod/cache/huggingface" in dockerfile_text
    assert "HF_HUB_DISABLE_XET=1" in dockerfile_text

    compose_data = yaml.safe_load(COMPOSE_YML.read_text(encoding="utf-8"))
    services = compose_data["services"]
    hub_env = services["botbod-hub"]["environment"]
    for key in (
        "BOTBOD_STT_ENGINE",
        "BOTBOD_TTS_ENGINE",
        "BOTBOD_AUTO_TTS_ON_BOT_REPLY",
        "BOTBOD_MDNS_ENABLED",
        "BOTBOD_MDNS_HOSTNAME",
        "BOTBOD_MCP_BEARER_TOKEN",
        "HF_ENDPOINT",
        "HF_HUB_DISABLE_XET",
    ):
        assert key in hub_env, f"botbod-hub 未透传关键环境变量: {key}"

    assert str(hub_env["HF_HUB_DISABLE_XET"]) == "${HF_HUB_DISABLE_XET:-1}"
    env_map = _parse_env_file(ENV_EXAMPLE)
    assert env_map.get("HF_HUB_DISABLE_XET") == "1"

    assert "botbod-quick-tunnel" in services
    qt = services["botbod-quick-tunnel"]
    assert "quick-tunnel" in (qt.get("profiles") or [])
    assert qt.get("privileged") is False
    assert "no-new-privileges:true" in (qt.get("security_opt") or [])
    assert "ALL" in (qt.get("cap_drop") or [])
    assert "--url" in (qt.get("command") or []) and "http://botbod-hub:8080" in (
        qt.get("command") or []
    )
    assert _audit_compose_security(COMPOSE_YML) == []
