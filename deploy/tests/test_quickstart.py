"""BotBod 零配置一键快速启动脚本与公网加密隧道配置离线自动化测试套件。"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

DEPLOY_DIR = Path(__file__).resolve().parents[1]
QUICKSTART_SH = DEPLOY_DIR / "quickstart.sh"
INSTALL_SH = DEPLOY_DIR / "install.sh"
COMPOSE_YML = DEPLOY_DIR / "docker-compose.yml"
ENV_EXAMPLE = DEPLOY_DIR / ".env.example"

_HEX_64_RE = re.compile(r"^[0-9a-f]{64}$")
_PEM_BEGIN = "-" * 5 + "BEGIN "


def _clean_env(extra_path: Path | None = None) -> dict[str, str]:
    """构造剔除全部 BOTBOD_* 变量但保留基础 PATH 的隔离测试环境。"""
    base_path = os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    path_val = f"{extra_path}:{base_path}" if extra_path is not None else base_path
    return {
        "PATH": path_val,
        "HOME": os.environ.get("HOME", "/tmp"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }


def _parse_env_file(path: Path) -> dict[str, str]:
    """解析 .env 文件中的有效键值对。"""
    parsed: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        parsed[key.strip()] = val.strip()
    return parsed


def _pick_free_tcp_port() -> int:
    """在本机回环地址申请一个当前空闲的 TCP 端口号。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_quickstart_sh_syntax_strict_mode_and_executable() -> None:
    """校验 deploy/quickstart.sh 具备可执行权限、通过 bash -n 且开启严格模式。"""
    assert QUICKSTART_SH.is_file(), "缺少 deploy/quickstart.sh"
    assert os.access(QUICKSTART_SH, os.X_OK), "deploy/quickstart.sh 必须赋予可执行权限"

    proc = subprocess.run(
        ["bash", "-n", str(QUICKSTART_SH)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"bash -n 语法检查失败: {proc.stderr}"

    lines = QUICKSTART_SH.read_text(encoding="utf-8").splitlines()
    assert lines and lines[0].strip() == "#!/usr/bin/env bash"
    assert "set -euo pipefail" in "\n".join(lines[:30])

    help_proc = subprocess.run(
        ["bash", str(QUICKSTART_SH), "--help"],
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_proc.returncode == 0, help_proc.stderr
    for flag in (
        "--mode",
        "--data-dir",
        "--port",
        "--mcp-port",
        "--tunnel-token",
        "--public-url",
        "--dry-run",
        "--no-browser",
    ):
        assert flag in help_proc.stdout, f"--help 输出缺少参数说明: {flag}"


@pytest.mark.parametrize(
    "bad_args",
    [
        ["--unknown-flag"],
        ["--mode", "invalid"],
        ["--data-dir", ""],
        ["--port="],
        ["--port", "0"],
        ["--port", "70000"],
        ["--mcp-port", "notanumber"],
        ["--public-url", "ftp://hub.example.com"],
    ],
)
def test_quickstart_rejects_invalid_arguments(bad_args: list[str]) -> None:
    """非法或空值命令行选项必须以退出码 2 拒绝并输出清晰中文错误。"""
    proc = subprocess.run(
        ["bash", str(QUICKSTART_SH), *bad_args],
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2, f"参数 {bad_args} 应返回退出码 2，实际 {proc.returncode}"
    assert "错误" in proc.stderr


def test_quickstart_dry_run_zero_side_effects_and_complete_plan(tmp_path: Path) -> None:
    """--dry-run 仅预检并打印完整执行计划，对文件系统绝对零写入副作用。"""
    fresh_dir = tmp_path / "never_created_botbod"
    proc = subprocess.run(
        [
            "bash",
            str(QUICKSTART_SH),
            "--dry-run",
            "--mode",
            "docker",
            "--data-dir",
            str(fresh_dir),
            "--port",
            "8890",
            "--mcp-port",
            "8891",
            "--tunnel-token",
            "demo-tunnel-token-placeholder",
            "--public-url",
            "https://hub.example.com",
            "--no-browser",
        ],
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"--dry-run 执行失败: {proc.stderr}"
    assert "执行计划" in proc.stdout
    assert str(fresh_dir) in proc.stdout
    assert "8890" in proc.stdout
    assert "8891" in proc.stdout
    assert "https://hub.example.com" in proc.stdout
    assert "--profile tunnel" in proc.stdout
    assert "未对文件系统执行任何修改" in proc.stdout
    assert not fresh_dir.exists(), "--dry-run 绝不能创建目标数据目录"

    # 已存在的空目录同样保持零写入副作用
    existing_dir = tmp_path / "existing_empty"
    existing_dir.mkdir()
    proc2 = subprocess.run(
        [
            "bash",
            str(QUICKSTART_SH),
            "--dry-run",
            "--data-dir",
            str(existing_dir),
        ],
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc2.returncode == 0, proc2.stderr
    assert list(existing_dir.iterdir()) == []


def test_quickstart_dry_run_blocks_unwritable_data_dir(tmp_path: Path) -> None:
    """不可写的数据目录在 --dry-run 预检阶段必须拦截报错且零修改。"""
    if os.geteuid() == 0:
        pytest.skip("当前为超级用户环境，跳过只读目录权限拦截测试")

    ro_dir = tmp_path / "readonly_botbod"
    ro_dir.mkdir()
    os.chmod(ro_dir, stat.S_IRUSR | stat.S_IXUSR)
    try:
        proc = subprocess.run(
            ["bash", str(QUICKSTART_SH), "--dry-run", "--data-dir", str(ro_dir)],
            env=_clean_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0
        assert "不可写" in proc.stderr
        assert list(ro_dir.iterdir()) == []
    finally:
        os.chmod(ro_dir, stat.S_IRWXU)


def test_quickstart_auto_init_secrets_permissions_and_idempotency(tmp_path: Path) -> None:
    """隔离临时目录首次自动生成合法高熵密钥与 0600/0700 权限，二次执行幂等不覆盖。"""
    data_dir = tmp_path / "botbod_home"

    first_proc = subprocess.run(
        [
            "bash",
            str(QUICKSTART_SH),
            "--init-only",
            "--data-dir",
            str(data_dir),
            "--port",
            "8180",
            "--mcp-port",
            "8181",
            "--public-url",
            "https://hub.example.com",
            "--no-browser",
        ],
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert first_proc.returncode == 0, f"首次初始化失败:\n{first_proc.stdout}\n{first_proc.stderr}"

    env_file = data_dir / "botbod.env"
    secrets_dir = data_dir / "secrets"
    priv_pem = secrets_dir / "oauth_private.pem"
    pub_pem = secrets_dir / "oauth_public.pem"

    # 1. 校验目录结构与最小权限加固（0700 / 0600）
    assert data_dir.is_dir()
    assert (data_dir / "db").is_dir()
    assert (data_dir / "audit").is_dir()
    assert secrets_dir.is_dir()
    assert env_file.is_file()
    assert priv_pem.is_file()
    assert pub_pem.is_file()

    assert stat.S_IMODE(data_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(secrets_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(priv_pem.stat().st_mode) == 0o600
    assert stat.S_IMODE(pub_pem.stat().st_mode) == 0o600

    # 2. 校验生成的环境配置零占位符、64 位十六进制密钥合法且自举开关正确
    raw_env_text = env_file.read_text(encoding="utf-8")
    assert "REPLACE_WITH_" not in raw_env_text

    env_map = _parse_env_file(env_file)
    hmac_hex = env_map["BOTBOD_PROVISIONING_HMAC_SECRET"]
    assert _HEX_64_RE.fullmatch(hmac_hex), f"HMAC 密钥不是合法 64 位小写 hex: {hmac_hex}"
    assert "BOTBOD_NOISE_STATIC_PRIVATE_KEY_HEX" not in env_map
    assert env_map["BOTBOD_OAUTH_PUBLIC_KEY"] == str(pub_pem)
    assert env_map["BOTBOD_AUTO_BOOTSTRAP"] == "true"
    assert env_map["BOTBOD_CONSOLE_ENABLED"] == "true"
    assert env_map["BOTBOD_CONSOLE_ALLOW_REMOTE"] == "false"
    assert env_map["BOTBOD_HTTP_PORT"] == "8180"
    assert env_map["BOTBOD_MCP_PORT"] == "8181"
    assert env_map["BOTBOD_PUBLIC_BASE_URL"] == "https://hub.example.com"

    # 3. 校验 Ed25519 公私钥 PEM 格式有效且可真实完成签名验签闭环
    priv_bytes = priv_pem.read_bytes()
    pub_bytes = pub_pem.read_bytes()
    assert priv_bytes.decode("utf-8").startswith(f"{_PEM_BEGIN}PRIVATE KEY-----")
    assert pub_bytes.decode("utf-8").startswith(f"{_PEM_BEGIN}PUBLIC KEY-----")

    loaded_priv = serialization.load_pem_private_key(priv_bytes, password=None)
    loaded_pub = serialization.load_pem_public_key(pub_bytes)
    assert isinstance(loaded_priv, Ed25519PrivateKey)
    assert isinstance(loaded_pub, Ed25519PublicKey)

    test_payload = b"botbod-quickstart-ed25519-verify"
    signature = loaded_priv.sign(test_payload)
    loaded_pub.verify(signature, test_payload)

    # 4. 联动验证：自动生成的 botbod.env 可直接通过 install.sh --strict-secrets 强校验
    strict_check = subprocess.run(
        [
            "bash",
            str(INSTALL_SH),
            "check",
            "--strict-secrets",
            "--env-file",
            str(env_file),
            "--data-dir",
            str(data_dir),
        ],
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert strict_check.returncode == 0, f"install.sh 严格预检未通过: {strict_check.stderr}"

    # 5. 幂等不覆盖验证：追加自定义标记后重跑，所有密钥与配置文件字节级保持不变
    marked_env_text = raw_env_text + "# custom-user-preserved-marker\n"
    env_file.write_text(marked_env_text, encoding="utf-8")
    os.chmod(env_file, 0o600)

    second_proc = subprocess.run(
        [
            "bash",
            str(QUICKSTART_SH),
            "--init-only",
            "--data-dir",
            str(data_dir),
            "--port",
            "9999",
            "--no-browser",
        ],
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert second_proc.returncode == 0, second_proc.stderr
    assert "幂等复用" in second_proc.stdout
    assert env_file.read_text(encoding="utf-8") == marked_env_text
    assert priv_pem.read_bytes() == priv_bytes
    assert pub_pem.read_bytes() == pub_bytes


def test_quickstart_openssl_fallback_when_cryptography_unavailable(tmp_path: Path) -> None:
    """当所选 Python 缺少 cryptography 时，自动回退 openssl 生成有效 Ed25519 密钥对。"""
    if shutil.which("openssl") is None:
        pytest.skip("系统未安装 openssl，跳过回退路径测试")

    # 构造剥离 cryptography 的伪 Python 包装器以确定性触发 openssl 回退分支
    wrapper_dir = tmp_path / "no_crypto_bin"
    wrapper_dir.mkdir()
    fake_py = wrapper_dir / "python3"
    fake_py.write_text(
        f"#!/usr/bin/env bash\n"
        f'if [ "${{1-}}" = "-" ]; then\n'
        f"  exit 1\n"
        f"fi\n"
        f'exec "{sys.executable}" "$@"\n',
        encoding="utf-8",
    )
    os.chmod(fake_py, stat.S_IRWXU)

    data_dir = tmp_path / "openssl_fallback_data"
    proc = subprocess.run(
        [
            "bash",
            str(QUICKSTART_SH),
            "--init-only",
            "--python",
            str(fake_py),
            "--data-dir",
            str(data_dir),
            "--no-browser",
        ],
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"openssl 回退生成失败:\n{proc.stdout}\n{proc.stderr}"

    priv_pem = data_dir / "secrets" / "oauth_private.pem"
    pub_pem = data_dir / "secrets" / "oauth_public.pem"
    assert stat.S_IMODE(priv_pem.stat().st_mode) == 0o600
    assert stat.S_IMODE(pub_pem.stat().st_mode) == 0o600

    loaded_priv = serialization.load_pem_private_key(priv_pem.read_bytes(), password=None)
    loaded_pub = serialization.load_pem_public_key(pub_pem.read_bytes())
    assert isinstance(loaded_priv, Ed25519PrivateKey)
    assert isinstance(loaded_pub, Ed25519PublicKey)
    sig = loaded_priv.sign(b"openssl-fallback-check")
    loaded_pub.verify(sig, b"openssl-fallback-check")


def test_quickstart_docker_mode_with_and_without_tunnel_profile(tmp_path: Path) -> None:
    """校验 docker 模式透传 --env-file、解包公钥并在传 --tunnel-token 时启用 tunnel 配置档。"""
    stub_bin = tmp_path / "stub_bin"
    stub_bin.mkdir()
    record_file = tmp_path / "docker_calls.jsonl"
    docker_stub = stub_bin / "docker"
    docker_stub.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "if args[:2] == ['compose', 'version']:\n"
        "    print('Docker Compose version v2.29.0')\n"
        "    raise SystemExit(0)\n"
        "entry = {\n"
        "    'args': args,\n"
        "    'oauth_pub': os.environ.get('BOTBOD_OAUTH_PUBLIC_KEY', ''),\n"
        "    'tunnel_token': os.environ.get('BOTBOD_CLOUDFLARE_TUNNEL_TOKEN', ''),\n"
        "    'public_url': os.environ.get('BOTBOD_PUBLIC_BASE_URL', ''),\n"
        "    'http_port': os.environ.get('BOTBOD_HTTP_PORT', ''),\n"
        "}\n"
        f"with pathlib.Path({str(record_file)!r}).open('a', encoding='utf-8') as fp:\n"
        "    fp.write(json.dumps(entry, ensure_ascii=False) + '\\n')\n",
        encoding="utf-8",
    )
    os.chmod(docker_stub, stat.S_IRWXU)

    # 场景 A：不传 --tunnel-token，不得启用 --profile tunnel
    data_plain = tmp_path / "docker_plain"
    proc_plain = subprocess.run(
        [
            "bash",
            str(QUICKSTART_SH),
            "--mode",
            "docker",
            "--data-dir",
            str(data_plain),
            "--port",
            "8280",
            "--no-browser",
        ],
        env=_clean_env(stub_bin),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_plain.returncode == 0, f"docker 普通模式失败: {proc_plain.stderr}"
    assert "http://127.0.0.1:8280/" in proc_plain.stdout

    # 场景 B：传入 --tunnel-token 与 --public-url，必须自动附加 --profile tunnel
    data_tunnel = tmp_path / "docker_tunnel"
    proc_tunnel = subprocess.run(
        [
            "bash",
            str(QUICKSTART_SH),
            "--mode",
            "docker",
            "--data-dir",
            str(data_tunnel),
            "--tunnel-token",
            "cf-demo-token-123456",
            "--public-url",
            "https://hub.example.com",
            "--no-browser",
        ],
        env=_clean_env(stub_bin),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_tunnel.returncode == 0, f"docker 隧道模式失败: {proc_tunnel.stderr}"
    assert "--profile tunnel" in proc_tunnel.stdout
    assert "https://hub.example.com" in proc_tunnel.stdout

    records = [
        json.loads(line)
        for line in record_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(records) == 2

    plain_call, tunnel_call = records
    assert "--env-file" in plain_call["args"]
    assert str(data_plain / "botbod.env") in plain_call["args"]
    assert "--profile" not in plain_call["args"]
    assert plain_call["args"][-3:] == ["up", "-d", "--build"]
    assert plain_call["oauth_pub"].startswith(f"{_PEM_BEGIN}PUBLIC KEY-----")

    assert "--env-file" in tunnel_call["args"]
    assert str(data_tunnel / "botbod.env") in tunnel_call["args"]
    assert "--profile" in tunnel_call["args"]
    profile_idx = tunnel_call["args"].index("--profile")
    assert tunnel_call["args"][profile_idx + 1] == "tunnel"
    assert tunnel_call["tunnel_token"] == "cf-demo-token-123456"
    assert tunnel_call["public_url"] == "https://hub.example.com"
    assert tunnel_call["oauth_pub"].startswith(f"{_PEM_BEGIN}PUBLIC KEY-----")


def test_quickstart_local_mode_starts_uvicorn_waits_healthz_and_prints_url(tmp_path: Path) -> None:
    """校验 local 模式调用 uvicorn factory、等待 /healthz 就绪并打印控制台地址。"""
    free_port = _pick_free_tcp_port()
    fake_venv_bin = tmp_path / "fake_venv" / "bin"
    fake_venv_bin.mkdir(parents=True)
    invocation_log = tmp_path / "uvicorn_invocation.json"

    fake_python = fake_venv_bin / "python"
    fake_python.write_text(
        f"#!/usr/bin/env bash\nexec \"{sys.executable}\" \"$@\"\n",
        encoding="utf-8",
    )
    os.chmod(fake_python, stat.S_IRWXU)

    fake_uvicorn = fake_venv_bin / "uvicorn"
    fake_uvicorn.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys, threading\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "args = sys.argv[1:]\n"
        "host = args[args.index('--host') + 1]\n"
        "port = int(args[args.index('--port') + 1])\n"
        "payload = {\n"
        "    'args': args,\n"
        "    'auto_bootstrap': os.environ.get('BOTBOD_AUTO_BOOTSTRAP'),\n"
        "    'console_enabled': os.environ.get('BOTBOD_CONSOLE_ENABLED'),\n"
        "    'hmac_key_len': len(os.environ.get('BOTBOD_PROVISIONING_HMAC_SECRET', '')),\n"
        "    'oauth_key': os.environ.get('BOTBOD_OAUTH_PUBLIC_KEY'),\n"
        "}\n"
        f"pathlib.Path({str(invocation_log)!r}).write_text(\n"
        "    json.dumps(payload, ensure_ascii=False), encoding='utf-8'\n"
        ")\n"
        "class Handler(BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        if self.path == '/healthz':\n"
        "            self.send_response(200)\n"
        "            self.send_header('Content-Type', 'application/json')\n"
        "            self.end_headers()\n"
        "            self.wfile.write(b'{\"status\":\"ok\"}')\n"
        "            threading.Timer(0.15, self.server.shutdown).start()\n"
        "        else:\n"
        "            self.send_response(404)\n"
        "            self.end_headers()\n"
        "    def log_message(self, format, *args):\n"
        "        return\n"
        "srv = HTTPServer((host, port), Handler)\n"
        "srv.serve_forever()\n"
        "srv.server_close()\n",
        encoding="utf-8",
    )
    os.chmod(fake_uvicorn, stat.S_IRWXU)

    data_dir = tmp_path / "local_data"
    env = _clean_env()
    env["BOTBOD_HEALTH_TIMEOUT_S"] = "10"

    proc = subprocess.run(
        [
            "bash",
            str(QUICKSTART_SH),
            "--mode",
            "local",
            "--python",
            str(fake_python),
            "--data-dir",
            str(data_dir),
            "--port",
            str(free_port),
            "--no-browser",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert proc.returncode == 0, f"local 模式启动失败:\n{proc.stdout}\n{proc.stderr}"
    assert "BotBod 中枢已就绪" in proc.stdout
    assert f"http://127.0.0.1:{free_port}/" in proc.stdout

    recorded = json.loads(invocation_log.read_text(encoding="utf-8"))
    assert recorded["args"] == [
        "botbod_hub.app:create_app",
        "--factory",
        "--host",
        "127.0.0.1",
        "--port",
        str(free_port),
    ]
    assert recorded["auto_bootstrap"] == "true"
    assert recorded["console_enabled"] == "true"
    assert recorded["hmac_key_len"] == 64
    assert recorded["oauth_key"] == str(data_dir / "secrets" / "oauth_public.pem")


def test_docker_compose_tunnel_sidecar_and_env_example_security() -> None:
    """校验 docker-compose.yml 新增隧道边车与自举变量及 .env.example 安全基线完整。"""
    compose_data = yaml.safe_load(COMPOSE_YML.read_text(encoding="utf-8"))
    services = compose_data["services"]

    # 1. 核对 botbod-hub 新增 4 个可选透传变量及其安全默认值
    hub_env = services["botbod-hub"]["environment"]
    assert hub_env["BOTBOD_AUTO_BOOTSTRAP"] == "${BOTBOD_AUTO_BOOTSTRAP:-false}"
    assert hub_env["BOTBOD_PUBLIC_BASE_URL"] == "${BOTBOD_PUBLIC_BASE_URL:-}"
    assert hub_env["BOTBOD_CONSOLE_ENABLED"] == "${BOTBOD_CONSOLE_ENABLED:-true}"
    assert hub_env["BOTBOD_CONSOLE_ALLOW_REMOTE"] == "${BOTBOD_CONSOLE_ALLOW_REMOTE:-false}"

    # 2. 核对 botbod-tunnel 边车服务的非特权加固、依赖与健康检查配置
    assert "botbod-tunnel" in services, "docker-compose.yml 缺少 botbod-tunnel 服务"
    tunnel = services["botbod-tunnel"]

    assert tunnel.get("profiles") == ["tunnel"]
    assert tunnel.get("image") == "cloudflare/cloudflared:latest"
    assert tunnel.get("restart") == "unless-stopped"
    assert tunnel.get("privileged") is False
    assert tunnel.get("user") == "65532:65532"
    assert "no-new-privileges:true" in (tunnel.get("security_opt") or [])
    assert "ALL" in (tunnel.get("cap_drop") or [])
    assert not tunnel.get("cap_add")
    assert not tunnel.get("volumes")
    assert tunnel.get("network_mode") != "host"
    assert tunnel.get("pid") != "host"
    assert tunnel.get("command") == ["tunnel", "--no-autoupdate", "run"]

    tunnel_env = tunnel.get("environment") or {}
    assert "TUNNEL_TOKEN" in tunnel_env
    assert str(tunnel_env["TUNNEL_TOKEN"]).startswith(
        "${BOTBOD_CLOUDFLARE_TUNNEL_TOKEN:?"
    )

    depends_on = tunnel.get("depends_on") or {}
    assert depends_on.get("botbod-hub", {}).get("condition") == "service_healthy"

    hc = tunnel.get("healthcheck")
    assert isinstance(hc, dict), "botbod-tunnel 必须配置非侵入健康检查"
    for field in ("test", "interval", "timeout", "retries"):
        assert field in hc, f"botbod-tunnel healthcheck 缺少字段: {field}"

    # 3. 核对 .env.example 已同步声明全部 5 个新增可选变量且不含真实令牌
    env_map = _parse_env_file(ENV_EXAMPLE)
    assert env_map["BOTBOD_AUTO_BOOTSTRAP"] == "false"
    assert env_map["BOTBOD_PUBLIC_BASE_URL"] == ""
    assert env_map["BOTBOD_CONSOLE_ENABLED"] == "true"
    assert env_map["BOTBOD_CONSOLE_ALLOW_REMOTE"] == "false"
    assert env_map["BOTBOD_CLOUDFLARE_TUNNEL_TOKEN"] == ""
