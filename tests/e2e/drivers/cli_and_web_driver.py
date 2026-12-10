"""BotBod 命令行工具、合规扫描、网页烧录与部署配置黑盒驾驶器。"""

from __future__ import annotations

import asyncio
import functools
import http.server
import json
import os
import shutil
import socketserver
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[3]


def resolve_venv_python(repo_root: Path | None = None) -> Path:
    """解析项目虚拟环境中的 Python 解释器路径，缺失时回退当前解释器。"""
    root = repo_root or DEFAULT_REPO_ROOT
    candidate = root / ".venv" / "bin" / "python"
    if candidate.is_file():
        return candidate
    return Path(sys.executable)


def _clean_subprocess_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """构建剥离外部代理的纯离线子进程环境变量。"""
    env = os.environ.copy()
    for proxy_var in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        env.pop(proxy_var, None)
    env["NO_PROXY"] = "127.0.0.1,localhost,::1"
    env["no_proxy"] = "127.0.0.1,localhost,::1"
    if extra_env:
        env.update(extra_env)
    return env


@dataclass(frozen=True)
class CommandResult:
    """子进程命令执行结果。"""

    command: list[str]
    returncode: int
    stdout: str
    stderr: str
    duration_s: float
    parsed_json: Any | None = None

    @property
    def succeeded(self) -> bool:
        """返回命令是否以零状态码成功退出。"""
        return self.returncode == 0


def _run_subprocess(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout_s: float = 30.0,
    parse_json: bool = False,
) -> CommandResult:
    """统一执行子进程并捕获外部观测输出。"""
    started = time.monotonic()
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=_clean_subprocess_env(env),
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    duration = time.monotonic() - started
    parsed: Any | None = None
    if parse_json and proc.stdout.strip():
        try:
            parsed = json.loads(proc.stdout)
        except json.JSONDecodeError:
            parsed = None
    return CommandResult(
        command=cmd,
        returncode=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
        duration_s=duration,
        parsed_json=parsed,
    )


def run_compliance_check(
    root_dir: Path,
    *,
    fmt: str = "json",
    verbose: bool = False,
    repo_root: Path | None = None,
    python_bin: Path | None = None,
    timeout_s: float = 30.0,
) -> CommandResult:
    """调用五项合规剥离门控脚本扫描指定目录并解析退出码与结果。"""
    base_repo = repo_root or DEFAULT_REPO_ROOT
    script_path = base_repo / "scripts" / "check_compliance.py"
    if not script_path.is_file():
        raise FileNotFoundError(f"合规门控脚本不存在: {script_path}")
    py = python_bin or resolve_venv_python(base_repo)

    cmd = [
        str(py),
        str(script_path),
        "--root",
        str(root_dir),
        "--format",
        fmt,
    ]
    if verbose:
        cmd.append("--verbose")

    return _run_subprocess(
        cmd,
        cwd=base_repo,
        timeout_s=timeout_s,
        parse_json=(fmt == "json"),
    )


def run_test_vectors_check(
    *,
    repo_root: Path | None = None,
    python_bin: Path | None = None,
    timeout_s: float = 60.0,
) -> CommandResult:
    """以只读校验模式运行跨语言确定性测试向量自检脚本。"""
    base_repo = repo_root or DEFAULT_REPO_ROOT
    generator_path = base_repo / "spec" / "test-vectors" / "generator.py"
    if not generator_path.is_file():
        raise FileNotFoundError(f"测试向量校验脚本不存在: {generator_path}")
    py = python_bin or resolve_venv_python(base_repo)

    cmd = [str(py), str(generator_path), "--check"]
    return _run_subprocess(cmd, cwd=base_repo, timeout_s=timeout_s)


def run_pytest_subprocess(
    targets: Sequence[str | Path],
    *,
    repo_root: Path | None = None,
    python_bin: Path | None = None,
    extra_args: Sequence[str] = (),
    env: dict[str, str] | None = None,
    timeout_s: float = 90.0,
) -> CommandResult:
    """通过子进程运行指定测试目标并返回完整外部输出。"""
    base_repo = repo_root or DEFAULT_REPO_ROOT
    py = python_bin or resolve_venv_python(base_repo)
    cmd = [str(py), "-m", "pytest", *[str(t) for t in targets], *extra_args]
    return _run_subprocess(cmd, cwd=base_repo, env=env, timeout_s=timeout_s)


def find_node_binary() -> str:
    """探测可用的 Node.js 运行时路径，支持 nvm 版本目录回退。"""
    found = shutil.which("node")
    if found:
        return found
    nvm_root = Path.home() / ".nvm" / "versions" / "node"
    if nvm_root.is_dir():
        candidates = sorted(nvm_root.glob("v*/bin/node"), reverse=True)
        for item in candidates:
            if item.is_file() and os.access(item, os.X_OK):
                return str(item)
    raise RuntimeError("未在系统中找到可用的 node 可执行程序")


def run_node_test(
    test_paths: Sequence[Path | str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout_s: float = 30.0,
) -> CommandResult:
    """调用 Node.js 原生测试运行器执行离线测试用例。"""
    if not test_paths:
        raise ValueError("test_paths 不能为空")
    node_bin = find_node_binary()
    cmd = [node_bin, "--test", *[str(p) for p in test_paths]]
    return _run_subprocess(cmd, cwd=cwd, env=env, timeout_s=timeout_s)


def run_node_script(
    script_path: Path | None = None,
    *,
    code: str | None = None,
    args: Sequence[str] = (),
    input_type: str | None = None,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout_s: float = 30.0,
    parse_json: bool = False,
) -> CommandResult:
    """运行指定的 Node.js 脚本文件或内联代码段。"""
    if script_path is None and code is None:
        raise ValueError("script_path 与 code 必须至少提供一项")
    node_bin = find_node_binary()
    cmd = [node_bin]
    if input_type:
        cmd.append(f"--input-type={input_type}")
    if script_path is not None:
        cmd.append(str(script_path))
    else:
        assert code is not None
        cmd.extend(["-e", code])
    cmd.extend(args)
    return _run_subprocess(
        cmd,
        cwd=cwd,
        env=env,
        timeout_s=timeout_s,
        parse_json=parse_json,
    )


class _QuietStaticHandler(http.server.SimpleHTTPRequestHandler):
    """静默静态资源处理器，避免向测试标准输出打印冗余访问日志。"""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class StaticWebServer:
    """基于本地回环地址的纯离线静态网页资源服务器。"""

    def __init__(self, root_dir: Path, *, host: str = "127.0.0.1", port: int = 0) -> None:
        self.root_dir = Path(root_dir)
        self.host = host
        self.requested_port = port
        self._server: _ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    @property
    def base_url(self) -> str:
        """返回静态服务基础 HTTP 地址。"""
        if self.port <= 0:
            raise RuntimeError("StaticWebServer 尚未启动")
        return f"http://{self.host}:{self.port}"

    def url_for(self, rel_path: str) -> str:
        """拼接指定相对路径的完整静态资源 URL。"""
        cleaned = rel_path.lstrip("/")
        return f"{self.base_url}/{cleaned}"

    def start(self) -> StaticWebServer:
        """在后台守护线程启动静态 HTTP 服务。"""
        if not self.root_dir.is_dir():
            raise FileNotFoundError(f"静态网页目录不存在: {self.root_dir}")
        if self._server is not None:
            return self
        handler_cls = functools.partial(
            _QuietStaticHandler, directory=str(self.root_dir)
        )
        self._server = _ThreadingHTTPServer((self.host, self.requested_port), handler_cls)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="botbod-e2e-static-web",
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        """停止静态 HTTP 服务并释放端口。"""
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
        self.port = 0

    def __enter__(self) -> StaticWebServer:
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.stop()

    async def __aenter__(self) -> StaticWebServer:
        return self.start()

    async def __aexit__(self, *_: object) -> None:
        self.stop()


def _parse_int_offset(raw: Any) -> int | None:
    """解析整数或十六进制偏移地址。"""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    if isinstance(raw, str):
        text = raw.strip()
        try:
            value = int(text, 0)
        except ValueError:
            return None
        return value if value >= 0 else None
    return None


def validate_nvs_partition_manifest(
    manifest: dict[str, Any],
    *,
    nvs_offset: int = 0x9000,
    nvs_size: int = 0x5000,
) -> list[str]:
    """校验网页烧录台分段镜像清单是否满足保留 NVS 防变砖规范，返回错误列表。"""
    errors: list[str] = []
    if not isinstance(manifest, dict):
        return ["清单顶层结构必须为 JSON 对象"]

    if manifest.get("merged") is True or manifest.get("full_flash_image") is True:
        errors.append("禁止使用合并全片镜像覆盖烧录，必须采用保留 NVS 的分段清单")

    parts = manifest.get("parts")
    if parts is None and isinstance(manifest.get("builds"), list):
        # 兼容 ESP Web Tools 风格 builds[*].parts 结构
        builds = manifest["builds"]
        if not builds:
            errors.append("builds 列表不能为空")
            return errors
        for idx, build in enumerate(builds):
            if not isinstance(build, dict):
                errors.append(f"builds[{idx}] 必须为对象")
                continue
            sub_errors = validate_nvs_partition_manifest(
                build, nvs_offset=nvs_offset, nvs_size=nvs_size
            )
            errors.extend(f"builds[{idx}]: {err}" for err in sub_errors)
        return errors

    if not isinstance(parts, list) or not parts:
        errors.append("缺少非空分段列表 parts")
        return errors

    nvs_end = nvs_offset + nvs_size
    if len(parts) == 1:
        only_off = _parse_int_offset(parts[0].get("offset")) if isinstance(parts[0], dict) else None
        if only_off == 0:
            errors.append("禁止仅提交单一 0x0 偏移镜像（疑似合并全片镜像会擦除 NVS 分区）")

    parsed_ranges: list[tuple[int, int, str]] = []
    for idx, part in enumerate(parts):
        if not isinstance(part, dict):
            errors.append(f"parts[{idx}] 必须为对象")
            continue
        offset = _parse_int_offset(part.get("offset"))
        if offset is None:
            errors.append(f"parts[{idx}] 缺少合法非负偏移 offset")
            continue

        part_path = part.get("path") or part.get("file") or part.get("url")
        if not isinstance(part_path, str) or not part_path.strip():
            errors.append(f"parts[{idx}] 缺少镜像路径字段 path")
        else:
            lowered_name = part_path.lower()
            if (
                "merged" in lowered_name
                or "all_in_one" in lowered_name
                or "fullflash" in lowered_name
            ):
                errors.append(f"parts[{idx}] 路径 {part_path} 疑似合并全片镜像，违反 NVS 保护")

        role = str(part.get("role") or part.get("name") or "").lower()
        if role == "nvs":
            errors.append(f"parts[{idx}] 禁止包含 NVS 分区写入项（必须保留用户出厂 NVS 配网数据）")

        raw_size = part.get("size") or part.get("max_size")
        size = _parse_int_offset(raw_size) if raw_size is not None else None
        if size is not None and size == 0:
            errors.append(f"parts[{idx}] 分区尺寸不能为 0")

        end = offset + size if size is not None else offset + 1
        # 校验是否落入或跨越保留 NVS 区域 [nvs_offset, nvs_offset + nvs_size)
        if offset < nvs_end and end > nvs_offset:
            errors.append(
                f"parts[{idx}] 区间 [0x{offset:x}, 0x{end:x}) 与保留 NVS 区域 "
                f"[0x{nvs_offset:x}, 0x{nvs_end:x}) 重叠"
            )

        for prev_start, prev_end, prev_label in parsed_ranges:
            if offset < prev_end and end > prev_start:
                errors.append(
                    f"parts[{idx}] 偏移 0x{offset:x} 与 {prev_label} "
                    f"[0x{prev_start:x}, 0x{prev_end:x}) 发生地址重叠"
                )
        parsed_ranges.append((offset, end, f"parts[{idx}]"))

    return errors


def run_bash_syntax_check(script_path: Path, *, timeout_s: float = 15.0) -> CommandResult:
    """使用 bash -n 对部署脚本执行离线语法静态检查。"""
    target = Path(script_path)
    if not target.is_file():
        raise FileNotFoundError(f"待检查的 Bash 脚本不存在: {target}")
    return _run_subprocess(["bash", "-n", str(target)], timeout_s=timeout_s)


def run_deploy_dry_run(
    script_path: Path,
    *,
    args: Sequence[str] = ("--dry-run",),
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout_s: float = 30.0,
) -> CommandResult:
    """以干跑或指定参数执行部署脚本并捕获退出码与日志。"""
    target = Path(script_path)
    if not target.is_file():
        raise FileNotFoundError(f"部署脚本不存在: {target}")
    cmd = ["bash", str(target), *args]
    return _run_subprocess(cmd, cwd=cwd or target.parent, env=env, timeout_s=timeout_s)


@dataclass(frozen=True)
class ComposeValidationResult:
    """Docker Compose 配置纯离线结构与安全校验结果。"""

    passed: bool
    errors: list[str] = field(default_factory=list)
    services: list[str] = field(default_factory=list)
    raw_data: dict[str, Any] | None = None


def _is_root_host_mount(volume_spec: Any) -> bool:
    """判断卷挂载声明是否试图将宿主机根目录挂载进容器。"""
    if isinstance(volume_spec, str):
        parts = volume_spec.split(":")
        if len(parts) >= 2 and parts[0].strip() == "/":
            return True
    elif isinstance(volume_spec, dict):
        src = str(volume_spec.get("source") or "").strip()
        if src == "/":
            return True
    return False


def validate_compose_file(compose_path: Path) -> ComposeValidationResult:
    """使用 PyYAML 纯离线校验 docker-compose.yml 结构与安全红线（不依赖 docker CLI）。"""
    path = Path(compose_path)
    if not path.is_file():
        return ComposeValidationResult(
            passed=False,
            errors=[f"Compose 文件不存在: {path}"],
        )

    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return ComposeValidationResult(
            passed=False,
            errors=[f"YAML 解析失败: {exc}"],
        )

    if not isinstance(loaded, dict):
        return ComposeValidationResult(
            passed=False,
            errors=["Compose 顶层结构必须为映射对象"],
        )

    errors: list[str] = []
    services_raw = loaded.get("services")
    if not isinstance(services_raw, dict) or not services_raw:
        errors.append("缺少非空 services 定义")
        return ComposeValidationResult(
            passed=False,
            errors=errors,
            raw_data=loaded,
        )

    service_names: list[str] = []
    for svc_name, svc_cfg in services_raw.items():
        service_names.append(str(svc_name))
        if not isinstance(svc_cfg, dict):
            errors.append(f"服务 {svc_name} 配置必须为映射对象")
            continue

        if svc_cfg.get("privileged") is True:
            errors.append(f"服务 {svc_name} 禁止开启 privileged: true 特权模式")

        cap_add = svc_cfg.get("cap_add")
        if isinstance(cap_add, list):
            for cap in cap_add:
                if str(cap).upper() in {"ALL", "SYS_ADMIN"}:
                    errors.append(f"服务 {svc_name} 禁止授予高危内核能力 {cap}")

        volumes = svc_cfg.get("volumes")
        if isinstance(volumes, list):
            for vol in volumes:
                if _is_root_host_mount(vol):
                    errors.append(f"服务 {svc_name} 禁止挂载宿主机根目录 '/': {vol}")

    return ComposeValidationResult(
        passed=len(errors) == 0,
        errors=errors,
        services=service_names,
        raw_data=loaded,
    )


class InMemoryGattPipe:
    """用于户外 BLE 伴侣中继核端到端测试的内存双向 GATT 分片传输管道。"""

    def __init__(self, *, att_mtu: int = 100) -> None:
        if att_mtu < 23:
            raise ValueError("BLE ATT_MTU 不能小于 23 字节")
        self.att_mtu = att_mtu
        self.max_payload_per_frame = att_mtu - 3
        self.connected = True
        self._c2p_queue: deque[bytes] = deque()
        self._p2c_queue: deque[bytes] = deque()
        self.central_sent_history: list[bytes] = []
        self.peripheral_sent_history: list[bytes] = []
        self._event = asyncio.Event()

    def disconnect(self) -> None:
        """模拟 BLE 链路突然断开。"""
        self.connected = False
        self._event.set()

    def reconnect(self, *, att_mtu: int | None = None) -> None:
        """模拟 BLE 链路恢复重连，并清理未消费传输缓冲。"""
        if att_mtu is not None:
            if att_mtu < 23:
                raise ValueError("BLE ATT_MTU 不能小于 23 字节")
            self.att_mtu = att_mtu
            self.max_payload_per_frame = att_mtu - 3
        self._c2p_queue.clear()
        self._p2c_queue.clear()
        self.connected = True
        self._event = asyncio.Event()

    def write_to_peripheral(self, data: bytes) -> list[bytes]:
        """由中心端按当前 ATT_MTU 分片写入外设接收队列。"""
        if not self.connected:
            raise ConnectionError("BLE GATT 链路已断开")
        frames = [
            data[i : i + self.max_payload_per_frame]
            for i in range(0, max(1, len(data)), self.max_payload_per_frame)
        ] if data else [b""]
        for frame in frames:
            self._c2p_queue.append(frame)
            self.central_sent_history.append(frame)
        self._event.set()
        return frames

    def notify_to_central(self, data: bytes) -> list[bytes]:
        """由外设端按当前 ATT_MTU 分片通知推送至中心端队列。"""
        if not self.connected:
            raise ConnectionError("BLE GATT 链路已断开")
        frames = [
            data[i : i + self.max_payload_per_frame]
            for i in range(0, max(1, len(data)), self.max_payload_per_frame)
        ] if data else [b""]
        for frame in frames:
            self._p2c_queue.append(frame)
            self.peripheral_sent_history.append(frame)
        self._event.set()
        return frames

    def read_from_central_sync(self) -> bytes | None:
        """同步读取外设侧收到的一帧中心端数据，队列为空时返回 None。"""
        if not self._c2p_queue:
            return None
        return self._c2p_queue.popleft()

    def read_from_peripheral_sync(self) -> bytes | None:
        """同步读取中心端收到的一帧外设通知数据，队列为空时返回 None。"""
        if not self._p2c_queue:
            return None
        return self._p2c_queue.popleft()

    async def read_from_peripheral(self, *, timeout_s: float = 2.0) -> bytes:
        """异步等待读取外设端发来的下一帧通知，断连时抛出 ConnectionError。"""
        deadline = time.monotonic() + timeout_s
        while not self._p2c_queue:
            if not self.connected:
                raise ConnectionError("BLE GATT 链路已断开")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("等待外设 GATT 通知超时")
            self._event.clear()
            try:
                await asyncio.wait_for(self._event.wait(), timeout=remaining)
            except TimeoutError as exc:
                raise TimeoutError("等待外设 GATT 通知超时") from exc
        return self._p2c_queue.popleft()


class CliAndWebDriver:
    """聚合合规扫描、向量校验、Node 网页台测试及部署验证的黑盒驾驶器门面。"""

    def __init__(self, repo_root: Path | None = None) -> None:
        self.repo_root = repo_root or DEFAULT_REPO_ROOT
        self.python_bin = resolve_venv_python(self.repo_root)

    def check_compliance(
        self,
        root_dir: Path | None = None,
        *,
        fmt: str = "json",
        verbose: bool = False,
        timeout_s: float = 30.0,
    ) -> CommandResult:
        """运行五项合规扫描并返回命令执行结果。"""
        return run_compliance_check(
            root_dir or self.repo_root,
            fmt=fmt,
            verbose=verbose,
            repo_root=self.repo_root,
            python_bin=self.python_bin,
            timeout_s=timeout_s,
        )

    def check_test_vectors(self, *, timeout_s: float = 60.0) -> CommandResult:
        """运行确定性测试向量只读自检。"""
        return run_test_vectors_check(
            repo_root=self.repo_root,
            python_bin=self.python_bin,
            timeout_s=timeout_s,
        )

    def run_pytest(
        self,
        targets: Sequence[str | Path],
        *,
        extra_args: Sequence[str] = (),
        env: dict[str, str] | None = None,
        timeout_s: float = 90.0,
    ) -> CommandResult:
        """以子进程运行 pytest 测试目标。"""
        return run_pytest_subprocess(
            targets,
            repo_root=self.repo_root,
            python_bin=self.python_bin,
            extra_args=extra_args,
            env=env,
            timeout_s=timeout_s,
        )

    def run_node_test(
        self,
        test_paths: Sequence[Path | str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        timeout_s: float = 30.0,
    ) -> CommandResult:
        """执行 Node.js 测试文件。"""
        return run_node_test(
            test_paths,
            cwd=cwd or self.repo_root,
            env=env,
            timeout_s=timeout_s,
        )

    def run_node_script(
        self,
        script_path: Path | None = None,
        *,
        code: str | None = None,
        args: Sequence[str] = (),
        input_type: str | None = None,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        timeout_s: float = 30.0,
        parse_json: bool = False,
    ) -> CommandResult:
        """执行 Node.js 脚本或内联模块代码。"""
        return run_node_script(
            script_path,
            code=code,
            args=args,
            input_type=input_type,
            cwd=cwd or self.repo_root,
            env=env,
            timeout_s=timeout_s,
            parse_json=parse_json,
        )

    def start_static_web_server(self, web_dir: Path | None = None) -> StaticWebServer:
        """创建并启动面向网页烧录台的静态 HTTP 服务。"""
        target = web_dir or (self.repo_root / "web")
        return StaticWebServer(target).start()

    def validate_nvs_manifest(
        self,
        manifest: dict[str, Any],
        *,
        nvs_offset: int = 0x9000,
        nvs_size: int = 0x5000,
    ) -> list[str]:
        """校验网页烧录分段清单的 NVS 保护合法性。"""
        return validate_nvs_partition_manifest(
            manifest, nvs_offset=nvs_offset, nvs_size=nvs_size
        )

    def check_bash_syntax(
        self, script_path: Path, *, timeout_s: float = 15.0
    ) -> CommandResult:
        """校验部署脚本 Bash 语法。"""
        return run_bash_syntax_check(script_path, timeout_s=timeout_s)

    def run_deploy_dry_run(
        self,
        script_path: Path,
        *,
        args: Sequence[str] = ("--dry-run",),
        env: dict[str, str] | None = None,
        cwd: Path | None = None,
        timeout_s: float = 30.0,
    ) -> CommandResult:
        """以干跑或指定参数运行部署脚本。"""
        return run_deploy_dry_run(
            script_path, args=args, env=env, cwd=cwd, timeout_s=timeout_s
        )

    def validate_compose(self, compose_path: Path) -> ComposeValidationResult:
        """纯离线校验 docker-compose.yml 结构与安全约束。"""
        return validate_compose_file(compose_path)
