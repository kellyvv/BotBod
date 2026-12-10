"""BotBod 一键公网隧道子进程管理器（支持免注册 cloudflared 临时隧道与固定域名隧道）。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import platform
import re
import shutil
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from botbod_hub.security.redaction import mask_secrets

logger = logging.getLogger(__name__)

_TRY_CLOUDFLARE_URL_RE = re.compile(r"https://([a-z0-9][a-z0-9-]{2,80})\.trycloudflare\.com", re.I)
_RESERVED_TRYCLOUDFLARE_SUBDOMAINS: frozenset[str] = frozenset(
    {"api", "www", "status", "docs", "update"}
)
_QUICK_TUNNEL_ERROR_MARKERS: tuple[str, ...] = (
    "failed to request quick tunnel",
    "failed to ",
    "x509:",
    "err ",
)


def _extract_quick_tunnel_url(line: str) -> str | None:
    """仅提取 Cloudflare 分配的真实临时隧道公网地址，过滤保留控制域名与报错行。"""
    low = line.lower()
    if any(marker in low for marker in _QUICK_TUNNEL_ERROR_MARKERS):
        return None
    for match in _TRY_CLOUDFLARE_URL_RE.finditer(line):
        sub = match.group(1).lower()
        if sub in _RESERVED_TRYCLOUDFLARE_SUBDOMAINS:
            continue
        return match.group(0).rstrip("/")
    return None

_CLOUDFLARED_CANDIDATES: tuple[str, ...] = (
    "/opt/homebrew/bin/cloudflared",
    "/usr/local/bin/cloudflared",
    "/usr/bin/cloudflared",
)


def find_cloudflared_binary() -> str | None:
    """跨平台探测宿主机是否已安装 cloudflared 可执行文件。"""
    env_path = os.environ.get("BOTBOD_CLOUDFLARED_PATH", "").strip()
    if env_path and Path(env_path).is_file():
        return env_path
    found = shutil.which("cloudflared")
    if found:
        return found
    for cand in _CLOUDFLARED_CANDIDATES:
        if Path(cand).is_file():
            return cand
    return None


def cloudflared_install_hint() -> str:
    """按操作系统生成一行可复制的 cloudflared 安装命令提示。"""
    sys_name = platform.system().lower()
    if sys_name == "darwin":
        return "brew install cloudflared"
    if sys_name == "windows":
        return "winget install --id Cloudflare.cloudflared"
    return (
        "curl -fsSL https://github.com/cloudflare/cloudflared/releases/latest/download/"
        "cloudflared-linux-amd64 -o /usr/local/bin/cloudflared && "
        "chmod +x /usr/local/bin/cloudflared"
    )


class PublicTunnelManager:
    """受控管理本机公网隧道生命周期（免注册临时隧道 / 固定令牌隧道 / 外部反代）。"""

    def __init__(
        self,
        *,
        local_target_url: str,
        on_public_url: Callable[[str, str], Awaitable[None] | None] | None = None,
        on_public_url_expired: Callable[[str, str], Awaitable[None] | None] | None = None,
        binary_finder: Callable[[], str | None] = find_cloudflared_binary,
        spawn_fn: Callable[..., Awaitable[Any]] | None = None,
    ) -> None:
        self._local_target_url = local_target_url.strip().rstrip("/")
        self._on_public_url = on_public_url
        self._on_public_url_expired = on_public_url_expired
        self._binary_finder = binary_finder
        self._spawn_fn = spawn_fn or asyncio.create_subprocess_exec

        self._lock = asyncio.Lock()
        self._proc: Any = None
        self._reader_tasks: list[asyncio.Task[None]] = []
        self._wait_task: asyncio.Task[None] | None = None
        self._url_ready_event = asyncio.Event()

        self._mode: str = "lan"
        self._state: str = "lan_only"
        self._public_url: str = ""
        self._last_error: str = ""
        self._started_at_ms: int | None = None
        self._managed: bool = False

    def _is_proc_running(self) -> bool:
        return self._proc is not None and getattr(self._proc, "returncode", None) is None

    def get_status(self) -> dict[str, Any]:
        """返回绝对脱敏的公网隧道实时状态视图。"""
        bin_path = self._binary_finder()
        running = self._is_proc_running()
        state = self._state
        if self._managed and not running and state in {"starting", "running"}:
            state = "stopped"
        return {
            "mode": self._mode,
            "state": state,
            "managed_process": self._managed and running,
            "running": running,
            "pid": getattr(self._proc, "pid", None) if running else None,
            "public_base_url": self._public_url,
            "local_target_url": self._local_target_url,
            "cloudflared_available": bool(bin_path),
            "cloudflared_path": bin_path or "",
            "install_hint": cloudflared_install_hint(),
            "started_at_ms": self._started_at_ms if running else None,
            "last_error": self._last_error,
        }

    async def _emit_detected_url(self, mode: str, url: str) -> None:
        if self._on_public_url is None:
            return
        try:
            res = self._on_public_url(mode, url)
            if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                await res
        except Exception as exc:  # noqa: BLE001
            logger.warning("同步公网隧道地址至控制台状态失败: %s", mask_secrets(str(exc)))

    async def _consume_stream(self, stream: Any, *, detect_quick_url: bool) -> None:
        if stream is None:
            return
        try:
            while True:
                raw_line = await stream.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="ignore").strip()
                if not line:
                    continue
                if detect_quick_url:
                    detected = _extract_quick_tunnel_url(line)
                    if detected:
                        if detected != self._public_url:
                            self._public_url = detected
                            self._state = "running"
                            self._last_error = ""
                            self._url_ready_event.set()
                            await self._emit_detected_url(self._mode, detected)
                        continue
                if (
                    not detect_quick_url
                    and (
                        "Registered tunnel connection" in line
                        or "Connection registered" in line
                        or "Initial protocol" in line
                    )
                ):
                    self._state = "running"
                    self._last_error = ""
                    self._url_ready_event.set()
                elif "ERR" in line or "failed" in line.lower():
                    safe_line = mask_secrets(line)[:220]
                    if not self._public_url and self._state == "starting":
                        self._last_error = safe_line
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.debug("读取隧道子进程输出结束: %s", mask_secrets(str(exc)))

    async def _emit_expired_url(self, mode: str, url: str) -> None:
        if self._on_public_url_expired is None or not url:
            return
        try:
            res = self._on_public_url_expired(mode, url)
            if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                await res
        except Exception as exc:  # noqa: BLE001
            logger.warning("清理失效公网隧道地址失败: %s", mask_secrets(str(exc)))

    async def _watch_process_exit(self, proc: Any) -> None:
        try:
            code = await proc.wait()
            if self._proc is proc:
                expired_quick_url = (
                    self._public_url
                    if self._mode == "quick_tunnel" and self._public_url
                    else ""
                )
                if expired_quick_url:
                    self._public_url = ""
                if self._state != "stopped":
                    if code not in (0, -15, -2):
                        self._state = "error"
                        if not self._last_error:
                            self._last_error = f"隧道进程异常退出（退出码 {code}）"
                    else:
                        self._state = "stopped"
                self._url_ready_event.set()
                if expired_quick_url:
                    await self._emit_expired_url("quick_tunnel", expired_quick_url)
        except asyncio.CancelledError:
            raise

    async def _stop_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._managed = False

        tasks = list(self._reader_tasks)
        self._reader_tasks.clear()
        if self._wait_task is not None:
            tasks.append(self._wait_task)
            self._wait_task = None

        if proc is not None and getattr(proc, "returncode", None) is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)

        for task in tasks:
            if not task.done():
                task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def start(
        self,
        *,
        mode: str,
        public_base_url: str = "",
        tunnel_token: str = "",
        wait_timeout_s: float = 12.0,
    ) -> dict[str, Any]:
        """一键启动免注册临时隧道或固定令牌隧道，并返回实时状态快照。"""
        clean_mode = mode.strip().lower()
        if clean_mode not in {"quick_tunnel", "named_tunnel"}:
            raise ValueError(f"不支持一键拉起的隧道模式：{mode}")

        async with self._lock:
            clean_public = public_base_url.strip().rstrip("/")
            # 固定域名模式且未传 tunnel_token：用户采用外部反代（Caddy/Nginx/Docker sidecar）
            if clean_mode == "named_tunnel" and not tunnel_token.strip():
                if not clean_public.startswith("https://"):
                    raise ValueError(
                        "固定域名模式需填写 https:// 公网根地址，或提供 Cloudflare 隧道令牌"
                    )
                await self._stop_locked()
                self._mode = clean_mode
                self._last_error = ""
                self._public_url = clean_public
                self._url_ready_event = asyncio.Event()
                self._state = "configured"
                self._managed = False
                await self._emit_detected_url(clean_mode, self._public_url)
                return self.get_status()

            bin_path = self._binary_finder()
            if not bin_path:
                # 二进制缺失时不破坏已有公网域名配置，仅汇报错误态与安装指引
                self._state = "error"
                self._last_error = (
                    "本机未检测到 cloudflared，请先安装"
                    "或使用 docker compose --profile quick-tunnel up"
                )
                return self.get_status()

            await self._stop_locked()
            self._mode = clean_mode
            self._last_error = ""
            self._public_url = clean_public
            self._url_ready_event = asyncio.Event()

            env = dict(os.environ)
            if clean_mode == "quick_tunnel":
                cmd = [
                    bin_path,
                    "tunnel",
                    "--no-autoupdate",
                    "--url",
                    self._local_target_url,
                ]
                detect_quick = True
            else:
                # 严禁将隧道令牌放到命令行参数中防止 ps 泄露，统一经由受控子进程环境变量传入
                env["TUNNEL_TOKEN"] = tunnel_token.strip()
                cmd = [
                    bin_path,
                    "tunnel",
                    "--no-autoupdate",
                    "run",
                ]
                detect_quick = False

            try:
                proc = await self._spawn_fn(
                    *cmd,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                )
            except OSError as exc:
                self._state = "error"
                self._last_error = f"启动 cloudflared 失败：{mask_secrets(str(exc))}"
                return self.get_status()

            self._proc = proc
            self._managed = True
            self._state = "starting"
            self._started_at_ms = int(time.time() * 1000)

            self._reader_tasks = [
                asyncio.create_task(
                    self._consume_stream(
                        getattr(proc, "stdout", None),
                        detect_quick_url=detect_quick,
                    ),
                    name="botbod-tunnel-stdout",
                ),
                asyncio.create_task(
                    self._consume_stream(
                        getattr(proc, "stderr", None),
                        detect_quick_url=detect_quick,
                    ),
                    name="botbod-tunnel-stderr",
                ),
            ]
            self._wait_task = asyncio.create_task(
                self._watch_process_exit(proc),
                name="botbod-tunnel-wait",
            )

        # 锁外短等待首次公网地址分配或建连就绪，超时仍保留后台继续连接
        bounded_wait = max(0.2, min(float(wait_timeout_s), 30.0))
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._url_ready_event.wait(), timeout=bounded_wait)

        if clean_mode == "named_tunnel" and self._is_proc_running() and self._state == "starting":
            self._state = "running"
            if self._public_url:
                await self._emit_detected_url(clean_mode, self._public_url)

        return self.get_status()

    async def stop(self, *, reset_to_lan: bool = False) -> dict[str, Any]:
        """优雅停止当前托管隧道子进程并释放资源。"""
        async with self._lock:
            self._state = "lan_only" if reset_to_lan else "stopped"
            self._last_error = ""
            await self._stop_locked()
            if reset_to_lan:
                self._mode = "lan"
                self._public_url = ""
            elif self._mode == "quick_tunnel":
                self._public_url = ""
            return self.get_status()

    def clear_error_state(self) -> None:
        """用户改用手动配置或切回局域网时清除残留的启动错误态。"""
        if self._state == "error" and not self._managed:
            self._state = "configured" if self._public_url else "lan_only"
            self._last_error = ""


__all__ = [
    "PublicTunnelManager",
    "cloudflared_install_hint",
    "find_cloudflared_binary",
]
