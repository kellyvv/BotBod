"""F1：仓库与 Python 3.12 基线端到端黑盒测试（第 1 层与第 2 层）。"""

from __future__ import annotations

import shutil
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.baseline]


def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """在指定目录运行 git 子进程并返回输出。"""
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def _validate_python_version_tuple(version_tuple: tuple[int, int, int]) -> None:
    """独立校验 Python 运行时版本号是否满足 >= 3.12 基线。"""
    if version_tuple < (3, 12, 0):
        raise RuntimeError(
            f"Python 版本 {version_tuple[0]}.{version_tuple[1]}.{version_tuple[2]} "
            "不满足 >= 3.12 基线要求"
        )


def _validate_workspace_members_exist(root: Path, pyproject_data: dict[str, Any]) -> list[str]:
    """校验根工作区配置声明的成员子包清单是否真实存在。"""
    missing: list[str] = []
    members = pyproject_data.get("tool", {}).get("uv", {}).get("workspace", {}).get("members", [])
    excludes = set(
        pyproject_data.get("tool", {}).get("uv", {}).get("workspace", {}).get("exclude", [])
    )
    for pattern in members:
        if "*" in pattern:
            parent_rel = pattern.split("*", 1)[0].rstrip("/")
            parent_dir = root / parent_rel
            if not parent_dir.is_dir():
                missing.append(pattern)
                continue
            for sub in sorted(parent_dir.iterdir()):
                if not sub.is_dir():
                    continue
                rel_sub = sub.relative_to(root).as_posix()
                if rel_sub in excludes or sub.name.startswith("_"):
                    continue
                if not (sub / "pyproject.toml").is_file():
                    missing.append(f"{rel_sub}/pyproject.toml")
        else:
            manifest = root / pattern / "pyproject.toml"
            if not manifest.is_file():
                missing.append(f"{pattern}/pyproject.toml")
    return missing


# ==============================================================================
# 第 1 层：F1 单特性等价类基础测试（5 条）
# ==============================================================================


@pytest.mark.tier1
def test_tc_f1_l1_01_git_repo_valid_commit(repo_root: Path) -> None:
    """TC-F1-L1-01：校验工作区为有效 Git 仓库且存在至少一条提交记录。"""
    inside = _run_git(repo_root, "rev-parse", "--is-inside-work-tree")
    assert inside.returncode == 0, inside.stderr
    assert inside.stdout.strip() == "true"

    head_log = _run_git(repo_root, "log", "-1", "--format=%H")
    assert head_log.returncode == 0, head_log.stderr
    commit_sha = head_log.stdout.strip()
    assert len(commit_sha) == 40
    assert all(ch in "0123456789abcdef" for ch in commit_sha)


@pytest.mark.tier1
def test_tc_f1_l1_02_python_version_baseline(venv_python: Path) -> None:
    """TC-F1-L1-02：校验虚拟环境 Python 主次版本满足 >= 3.12。"""
    assert venv_python.is_file()
    proc = subprocess.run(
        [
            str(venv_python),
            "-c",
            (
                "import sys; v = sys.version_info; "
                "print(f'{v.major}.{v.minor}.{v.micro}')"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    parts = [int(item) for item in proc.stdout.strip().split(".")]
    assert len(parts) == 3
    version_tuple = (parts[0], parts[1], parts[2])
    assert version_tuple >= (3, 12, 0)
    _validate_python_version_tuple(version_tuple)


@pytest.mark.tier1
def test_tc_f1_l1_03_root_pyproject_workspace_parse(repo_root: Path) -> None:
    """TC-F1-L1-03：使用 tomllib 解析根 pyproject.toml 并核验工作区成员与测试依赖。"""
    pyproject_path = repo_root / "pyproject.toml"
    assert pyproject_path.is_file()
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))

    project = data["project"]
    assert project["name"] == "botbod"
    assert project["requires-python"] == ">=3.12"
    deps_text = "\n".join(project["dependencies"])
    for expected_dep in ("fastapi", "mcp", "cryptography", "websockets", "jsonschema"):
        assert expected_dep in deps_text

    dev_deps = "\n".join(data["dependency-groups"]["dev"])
    for expected_dev in ("pytest", "pytest-asyncio", "ruff"):
        assert expected_dev in dev_deps

    members = data["tool"]["uv"]["workspace"]["members"]
    assert "hub" in members
    assert "adapters/*" in members


@pytest.mark.tier1
def test_tc_f1_l1_04_top_level_directory_layout(repo_root: Path) -> None:
    """TC-F1-L1-04：核验纯自主 Monorepo 顶层目录与基础治理文件齐全且无旧子模块。"""
    expected_dirs = (
        "docs",
        "scripts",
        "spec",
        "hub",
        "adapters",
        "firmware",
        "companion",
        "web",
        "deploy",
        "tests",
    )
    for dirname in expected_dirs:
        assert (repo_root / dirname).is_dir(), f"缺少顶层目录: {dirname}"

    for filename in ("LICENSE", "README.md", "pyproject.toml", ".gitignore"):
        assert (repo_root / filename).is_file(), f"缺少根文件: {filename}"

    assert not (repo_root / "upstream").exists(), "全面自主化后不应存在 upstream 目录"
    assert not (repo_root / ".gitmodules").exists(), "全面自主化后不应存在 .gitmodules"


@pytest.mark.tier1
def test_tc_f1_l1_05_gitignore_rules_and_tracked_files(repo_root: Path) -> None:
    """TC-F1-L1-05：核验 .gitignore 忽略规则生效且仓库未跟踪构建垃圾或私钥文件。"""
    gitignore_text = (repo_root / ".gitignore").read_text(encoding="utf-8")
    for required_rule in (".venv/", "__pycache__/", "*.pem", ".env", ".agents/"):
        assert required_rule in gitignore_text, f".gitignore 缺少规则: {required_rule}"

    for probe_path in (
        ".venv/bin/python",
        "hub/__pycache__/x.pyc",
        "certs/runtime_secret.pem",
        ".env",
        ".agents/state.md",
    ):
        chk = _run_git(repo_root, "check-ignore", "-q", probe_path)
        assert chk.returncode == 0, f"路径未被 .gitignore 正确忽略: {probe_path}"

    tracked = _run_git(repo_root, "ls-files")
    assert tracked.returncode == 0
    tracked_files = tracked.stdout.splitlines()
    for file_rel in tracked_files:
        assert not file_rel.startswith(".venv/"), f"不应跟踪虚拟环境文件: {file_rel}"
        assert "__pycache__/" not in file_rel, f"不应跟踪缓存目录: {file_rel}"
        assert not file_rel.endswith(".pem"), f"不应跟踪 PEM 私钥文件: {file_rel}"


# ==============================================================================
# 第 2 层：F1 边界、极值与非法拒绝测试（5 条）
# ==============================================================================


@pytest.mark.tier2
def test_tc_f1_l2_01_reject_python_below_3_12(venv_python: Path) -> None:
    """TC-F1-L2-01：传入 (3, 11, 9) 版本元组时明确拒绝并报告版本不满足 >= 3.12。"""
    with pytest.raises(RuntimeError, match=">= 3.12"):
        _validate_python_version_tuple((3, 11, 9))

    proc = subprocess.run(
        [
            str(venv_python),
            "-c",
            (
                "import sys; fake=(3, 11, 9); "
                "assert fake >= (3, 12, 0), 'Python 版本不满足 >= 3.12'"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode != 0
    assert ">= 3.12" in proc.stderr


@pytest.mark.tier2
def test_tc_f1_l2_02_reject_corrupted_toml_syntax(tmp_path: Path, venv_python: Path) -> None:
    """TC-F1-L2-02：语法损坏的 pyproject.toml 副本必须抛出 TOMLDecodeError 并返回非零。"""
    bad_toml = tmp_path / "pyproject.toml"
    bad_toml.write_text(
        '[project]\nname = "botbod"\ndependencies = ["fastapi>=0.115.0"\n',
        encoding="utf-8",
    )
    with pytest.raises(tomllib.TOMLDecodeError):
        tomllib.loads(bad_toml.read_text(encoding="utf-8"))

    proc = subprocess.run(
        [
            str(venv_python),
            "-c",
            f"import tomllib, pathlib; tomllib.loads(pathlib.Path({str(bad_toml)!r}).read_text())",
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode != 0
    assert "TOMLDecodeError" in proc.stderr


@pytest.mark.tier2
def test_tc_f1_l2_03_detect_unignored_sensitive_files(tmp_path: Path) -> None:
    """TC-F1-L2-03：隔离模拟工作区放入未入 .gitignore 的 .env 与 .pem 时检出暴露风险。"""
    sandbox = tmp_path / "unignored_repo"
    sandbox.mkdir()
    assert _run_git(sandbox, "init").returncode == 0
    (sandbox / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    (sandbox / ".env").write_text("DUMMY_SETTING=1\n", encoding="utf-8")
    (sandbox / "device_test.pem").write_text("SYNTHETIC_PEM_PLACEHOLDER\n", encoding="utf-8")

    env_ignored = _run_git(sandbox, "check-ignore", "-q", ".env")
    pem_ignored = _run_git(sandbox, "check-ignore", "-q", "device_test.pem")
    assert env_ignored.returncode == 1
    assert pem_ignored.returncode == 1

    status_out = _run_git(sandbox, "status", "--porcelain")
    assert status_out.returncode == 0
    untracked = status_out.stdout
    assert "?? .env" in untracked
    assert "?? device_test.pem" in untracked


@pytest.mark.tier2
def test_tc_f1_l2_04_detect_missing_hub_pyproject(repo_root: Path, tmp_path: Path) -> None:
    """TC-F1-L2-04：移除隔离副本中的 hub/pyproject.toml 后工作区成员检查立即报错。"""
    sandbox = tmp_path / "workspace_missing_hub"
    sandbox.mkdir()
    shutil.copy2(repo_root / "pyproject.toml", sandbox / "pyproject.toml")
    (sandbox / "hub").mkdir()
    (sandbox / "adapters").mkdir()

    data = tomllib.loads((sandbox / "pyproject.toml").read_text(encoding="utf-8"))
    missing = _validate_workspace_members_exist(sandbox, data)
    assert "hub/pyproject.toml" in missing


@pytest.mark.tier2
def test_tc_f1_l2_05_reject_non_git_directory(tmp_path: Path) -> None:
    """TC-F1-L2-05：在不含 .git 的隔离目录执行 Git 基线检查时退出非零并报非 Git 仓库。"""
    non_git_dir = tmp_path / "plain_dir"
    non_git_dir.mkdir()
    res = _run_git(non_git_dir, "rev-parse", "--is-inside-work-tree")
    assert res.returncode != 0
    assert "not a git repository" in res.stderr.lower()
