"""Mac 端轻量反向加密出站代理（连接云端中枢 WS /ws/edge/v1/{bot_id}）。

运行方式示例::

    python -m botbod_adapter_skydive_mac.relay \\
        --hub-url wss://hub.example.com/ws/edge/v1/skydive-mac \\
        --token-file "$HOME/Library/Application Support/BotBod/skydive-edge.token"

设计原则：
- 仅主动向外发起加密 WSS 连接，无需公网地址或开放任何入站端口；
- 仅通过 Authorization: Bearer 请求头传递高熵令牌，严禁 URL 查询参数传令牌；
- 按需导入 websockets（位于可选依赖 `[relay]`），确保核心适配器包保持零网络依赖；
- 日志与错误输出强制脱敏，绝不打印令牌原文。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import random
import re
import signal
import socket
import stat
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qsl, urlsplit

from .config import (
    DEFAULT_HOST_BUNDLE_ID,
    DEFAULT_SKYDIVE_BUNDLE_ID,
    DEFAULT_TEAM_IDENTIFIER,
    EDGE_TOKEN_MAX_LENGTH,
    EDGE_TOKEN_MIN_LENGTH,
    MAX_LINE_BYTES,
    build_minimal_subprocess_env,
    default_host_binary_path,
    normalize_socket_path,
    redact_skydive_text,
)

RelayLocalMode = Literal["stdio", "unix_socket"]

EDGE_BRIDGE_SUBPROTOCOL = "botbod-edge.v1"
DEFAULT_TOKEN_ENV = "BOTBOD_SKYDIVE_EDGE_TOKEN"
DEFAULT_HEARTBEAT_S = 20.0
RELAY_VERSION = "0.1.0"
MAX_WS_FRAME_BYTES = MAX_LINE_BYTES

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_FORBIDDEN_QUERY_KEYS: frozenset[str] = frozenset(
    {"token", "access_token", "auth", "authorization", "api_key"}
)
_AUTH_BACKOFF_CODES: frozenset[int] = frozenset({403, 1008, 4003})
_TARGET_OVERRIDE_DEFAULTS: dict[str, Any] = {
    "host_bundle_id": DEFAULT_HOST_BUNDLE_ID,
    "skydive_bundle_id": DEFAULT_SKYDIVE_BUNDLE_ID,
    "team_identifier": DEFAULT_TEAM_IDENTIFIER,
    "allow_unverified_host": False,
}
_SAFE_EDGE_ID_RE = re.compile(r"[^A-Za-z0-9._:@/-]+")
_INITIAL_BACKOFF_S = 1.0
_MAX_BACKOFF_S = 30.0
_STABLE_SESSION_S = 5.0
_STOP_TIMEOUT_S = 2.0
_LOCAL_RECONNECT_DELAY_S = 2.0
_ONCE_PONG_TIMEOUT_S = 10.0
_HEARTBEAT_PONG_TIMEOUT_S = 15.0
_OUTBOUND_QUEUE_MAXSIZE = 256


def _log(level: str, message: str) -> None:
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    safe = redact_skydive_text(message)
    sys.stderr.write(f"[{timestamp}] [{level}] [skydive-relay] {safe}\n")
    sys.stderr.flush()


def sanitize_edge_id(raw: str | None) -> str:
    """清洗边缘节点标识，仅保留安全 ASCII 请求头字符。"""
    cleaned = _SAFE_EDGE_ID_RE.sub("-", (raw or "").strip()).strip("-")
    if not cleaned:
        return "mac-edge"
    return cleaned[:64]


def default_edge_id() -> str:
    """返回清洗后的本机主机名作为默认边缘节点标识。"""
    try:
        host = socket.gethostname()
    except OSError:
        host = "mac-edge"
    return sanitize_edge_id(host)


def validate_hub_ws_url(url: str, *, allow_insecure_loopback: bool = False) -> str:
    """校验云端中枢 WebSocket 地址安全性，拒绝明文外连、嵌入式凭据与查询串令牌。"""
    if not isinstance(url, str):
        raise ValueError("中枢地址必须为字符串")
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("中枢地址不能为空")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise ValueError("中枢地址禁止包含空白或控制字符")

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in {"wss", "ws"}:
        raise ValueError("中枢地址必须使用 wss://（或受控回环调试下的 ws://）")

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("中枢地址禁止包含用户名或密码凭据")

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise ValueError("中枢地址缺少合法主机名")

    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("中枢地址端口号非法") from exc

    if parsed.fragment:
        raise ValueError("中枢地址禁止包含片段标识（#）")

    # 同时检查带等号与无等号形式的查询键，严禁通过 URL 查询参数传递鉴权令牌
    query_keys: list[str] = [k for k, _ in parse_qsl(parsed.query, keep_blank_values=True)]
    if parsed.query:
        for segment in parsed.query.split("&"):
            if segment:
                query_keys.append(segment.split("=", 1)[0])
    for key in query_keys:
        if key.strip().lower() in _FORBIDDEN_QUERY_KEYS:
            raise ValueError("严禁通过 URL 查询参数传递鉴权令牌，请改用环境变量或 --token-file")

    if scheme == "ws" and not (allow_insecure_loopback and hostname in _LOOPBACK_HOSTS):
        raise ValueError(
            "非加密 ws:// 仅允许在显式启用 --allow-insecure-loopback "
            "且主机严格为 127.0.0.1、localhost 或 ::1 时使用"
        )

    return cleaned


def load_edge_token(
    *,
    token_env: str = DEFAULT_TOKEN_ENV,
    token_file: str | Path | None = None,
) -> str:
    """从令牌文件或环境变量读取边缘长连令牌并校验长度与字符集，绝不回显原文。"""
    source_desc: str
    if token_file is not None and str(token_file).strip():
        path = Path(str(token_file).strip()).expanduser()
        source_desc = f"令牌文件 {path}"
        try:
            st = path.stat()
            raw_text = path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise ValueError(f"未找到{source_desc}") from exc
        except UnicodeDecodeError as exc:
            raise ValueError(f"{source_desc} 不是合法的 UTF-8 文本文件") from exc
        except OSError as exc:
            raise ValueError(f"无法读取{source_desc}: {exc}") from exc
        if os.name == "posix" and stat.S_ISREG(st.st_mode) and (st.st_mode & 0o077):
            _log("WARN", f"{source_desc} 权限过于宽松，建议执行 chmod 600 收紧访问权限")
        token = raw_text.strip("\r\n")
    else:
        env_name = (token_env or DEFAULT_TOKEN_ENV).strip()
        source_desc = f"环境变量 {env_name}"
        token = os.environ.get(env_name, "").strip("\r\n")

    if not token:
        raise ValueError(f"{source_desc} 为空，请提供至少 {EDGE_TOKEN_MIN_LENGTH} 个字符的边缘令牌")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in token):
        raise ValueError(f"{source_desc} 包含空白或控制字符，请检查令牌内容")
    if not (EDGE_TOKEN_MIN_LENGTH <= len(token) <= EDGE_TOKEN_MAX_LENGTH):
        raise ValueError(
            f"{source_desc} 令牌长度必须在 "
            f"{EDGE_TOKEN_MIN_LENGTH}～{EDGE_TOKEN_MAX_LENGTH} 个字符之间"
        )
    return token


def build_local_rejection(
    req: Mapping[str, Any],
    *,
    disable_voice: bool,
    disable_tasks: bool,
) -> dict[str, Any] | None:
    """根据本机能力开关决定是否在转发前直接构造拒绝响应帧。"""
    op = str(req.get("op") or "").strip()
    req_id = req.get("id")
    if disable_voice and op == "start_voice":
        return {
            "type": "response",
            "id": req_id,
            "ok": False,
            "error": {
                "kind": "voice_disabled",
                "message": "该 macOS 边缘代理已禁用语音会话（--disable-voice）",
                "submitted": False,
                "retryable": False,
            },
        }
    if disable_tasks and op == "run_task":
        return {
            "type": "response",
            "id": req_id,
            "ok": False,
            "error": {
                "kind": "tasks_disabled",
                "message": "该 macOS 边缘代理已禁用桌面任务执行（--disable-tasks）",
                "submitted": False,
                "retryable": False,
            },
        }
    return None


def sanitize_target_override_fields(req: dict[str, Any]) -> dict[str, Any] | None:
    """拒绝并剥离下行控制帧中企图覆盖本机签名校验与目标包标识的字段。"""
    for key, expected in _TARGET_OVERRIDE_DEFAULTS.items():
        if key not in req:
            continue
        raw_val = req.pop(key)
        if raw_val is None:
            continue
        if isinstance(expected, bool):
            if raw_val is not expected:
                return {
                    "type": "response",
                    "id": req.get("id"),
                    "ok": False,
                    "error": {
                        "kind": "target_config_override_forbidden",
                        "message": f"边缘代理拒绝下行帧覆盖本机安全校验字段: {key}",
                        "submitted": False,
                        "retryable": False,
                    },
                }
        else:
            cleaned = str(raw_val).strip()
            if cleaned and cleaned != expected:
                return {
                    "type": "response",
                    "id": req.get("id"),
                    "ok": False,
                    "error": {
                        "kind": "target_config_override_forbidden",
                        "message": f"边缘代理拒绝下行帧覆盖本机目标应用标识: {key}",
                        "submitted": False,
                        "retryable": False,
                    },
                }
    return None


def _import_websockets() -> Any:
    """按需加载 websockets 客户端库；缺失时输出中文安装指引并退出码 2。"""
    try:
        import websockets  # type: ignore[import-not-found]
    except ImportError:
        sys.stderr.write(
            "未检测到 websockets 依赖，无法启动反向长连代理。\n"
            '请先运行：pip install "websockets>=14.0" '
            '或 pip install -e "./adapters/skydive-mac[relay]"\n'
        )
        sys.stderr.flush()
        raise SystemExit(2) from None
    return websockets


def _extract_close_code(exc: BaseException) -> int | None:
    rcvd = getattr(exc, "rcvd", None)
    code = getattr(rcvd, "code", None) if rcvd is not None else None
    if isinstance(code, int):
        return code
    response = getattr(exc, "response", None)
    resp_status = getattr(response, "status_code", None) if response is not None else None
    if isinstance(resp_status, int):
        return resp_status
    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int):
        return status_code
    direct = getattr(exc, "code", None)
    return direct if isinstance(direct, int) else None


def _safe_host_display(hub_url: str) -> str:
    parsed = urlsplit(hub_url)
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port else ""
    path = parsed.path or "/"
    return f"{parsed.scheme.lower()}://{host}{port}{path}"


class _LocalHostBridge:
    """维护与本机 botbod-skydive-host 的 stdio 或 unix_socket NDJSON 长连。"""

    def __init__(
        self,
        *,
        mode: RelayLocalMode,
        host_binary: Path,
        socket_path: Path | None,
    ) -> None:
        self._mode = mode
        self._host_binary = host_binary
        self._socket_path = socket_path
        self._connect_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._process: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None

    @property
    def is_connected(self) -> bool:
        if self._reader is None or self._writer is None or self._writer.is_closing():
            return False
        if self._mode == "stdio":
            return self._process is not None and self._process.returncode is None
        return True

    async def _drain_stderr(self, stream: asyncio.StreamReader) -> None:
        try:
            while True:
                try:
                    raw = await stream.readline()
                except (ValueError, OSError):
                    break
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    _log("DEBUG", f"host stderr: {line[:300]}")
        except asyncio.CancelledError:
            raise

    async def ensure_connected(self) -> asyncio.StreamReader:
        async with self._connect_lock:
            if self.is_connected and self._reader is not None:
                return self._reader
            await self._teardown_locked()
            if self._mode == "stdio":
                if not self._host_binary.is_file():
                    raise FileNotFoundError(
                        f"未找到原生桥接核 {self._host_binary}，"
                        "请先运行 adapters/skydive-mac/native/macos/build.sh 编译"
                    )
                if not os.access(self._host_binary, os.X_OK):
                    raise PermissionError(f"原生桥接核缺少可执行权限: {self._host_binary}")
                proc = await asyncio.create_subprocess_exec(
                    str(self._host_binary),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=build_minimal_subprocess_env(),
                    limit=MAX_WS_FRAME_BYTES,
                )
                if proc.stdin is None or proc.stdout is None or proc.stderr is None:
                    proc.kill()
                    with contextlib.suppress(Exception):
                        await proc.wait()
                    raise RuntimeError("原生桥接核标准输入输出管道初始化失败")
                self._process = proc
                self._reader = proc.stdout
                self._writer = proc.stdin
                self._stderr_task = asyncio.create_task(
                    self._drain_stderr(proc.stderr),
                    name="skydive-relay-host-stderr",
                )
                _log("INFO", f"已拉起本机原生桥接核（stdio）: {self._host_binary}")
            else:
                if self._socket_path is None:
                    raise ValueError("unix_socket 模式必须提供 --socket-path")
                if not hasattr(asyncio, "open_unix_connection"):
                    raise RuntimeError("当前运行环境不支持 Unix 域套接字")
                reader, writer = await asyncio.wait_for(
                    asyncio.open_unix_connection(
                        path=str(self._socket_path),
                        limit=MAX_WS_FRAME_BYTES,
                    ),
                    timeout=5.0,
                )
                self._reader = reader
                self._writer = writer
                _log("INFO", f"已连接本机原生桥接核（unix_socket）: {self._socket_path}")
            assert self._reader is not None
            return self._reader

    async def send_line(self, compact_json: str) -> None:
        encoded = (compact_json + "\n").encode("utf-8")
        if len(encoded) > MAX_WS_FRAME_BYTES:
            raise ValueError(f"下行帧超出 {MAX_WS_FRAME_BYTES} 字节上限")
        if not self.is_connected:
            await self.ensure_connected()
        async with self._write_lock:
            writer = self._writer
            if writer is None or writer.is_closing():
                raise ConnectionError("本机原生桥接核写入通道不可用")
            writer.write(encoded)
            await asyncio.wait_for(writer.drain(), timeout=10.0)

    async def disconnect(self) -> None:
        async with self._connect_lock:
            await self._teardown_locked()

    async def _teardown_locked(self) -> None:
        writer = self._writer
        proc = self._process
        stderr_task = self._stderr_task
        self._reader = None
        self._writer = None
        self._process = None
        self._stderr_task = None

        if writer is not None:
            with contextlib.suppress(Exception):
                writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), timeout=_STOP_TIMEOUT_S)
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=_STOP_TIMEOUT_S)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=_STOP_TIMEOUT_S)
        if stderr_task is not None and not stderr_task.done():
            stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(stderr_task, timeout=_STOP_TIMEOUT_S)


class SkydiveEdgeRelay:
    """管理本机桥接核长连与云端中枢反向加密 WebSocket 的双向转发循环。"""

    def __init__(
        self,
        *,
        hub_url: str,
        token: str,
        mode: RelayLocalMode,
        host_binary: Path,
        socket_path: Path | None,
        edge_id: str,
        heartbeat_s: float = DEFAULT_HEARTBEAT_S,
        disable_voice: bool = False,
        disable_tasks: bool = False,
        once: bool = False,
        token_env: str = DEFAULT_TOKEN_ENV,
        token_file: str | Path | None = None,
    ) -> None:
        self._hub_url = hub_url
        self._display_url = _safe_host_display(hub_url)
        self._token = token
        self._token_env = token_env
        self._token_file = token_file
        self._mode = mode
        self._edge_id = sanitize_edge_id(edge_id)
        self._heartbeat_s = max(0.0, float(heartbeat_s))
        self._disable_voice = bool(disable_voice)
        self._disable_tasks = bool(disable_tasks)
        self._once = bool(once)
        self._bridge = _LocalHostBridge(
            mode=mode,
            host_binary=host_binary,
            socket_path=socket_path,
        )
        self._stop_event = asyncio.Event()
        self._outbound_queue: asyncio.Queue[str] = asyncio.Queue(maxsize=_OUTBOUND_QUEUE_MAXSIZE)
        self._ws_connected = False

    def request_stop(self) -> None:
        self._stop_event.set()

    def _sanitize_error(self, exc: BaseException) -> str:
        text = str(exc) or type(exc).__name__
        if self._token:
            text = text.replace(self._token, "***")
        return redact_skydive_text(text)

    def _enqueue_outbound(self, line: str) -> None:
        if not self._ws_connected:
            return
        if self._outbound_queue.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._outbound_queue.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            self._outbound_queue.put_nowait(line)

    def _clear_outbound_queue(self) -> None:
        while not self._outbound_queue.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._outbound_queue.get_nowait()

    async def _local_reader_supervisor(self) -> None:
        """持续维持本机桥接核连接并读取上行 NDJSON 帧，云端重连时不中断本机桥接核。"""
        while not self._stop_event.is_set():
            try:
                reader = await self._bridge.ensure_connected()
                while not self._stop_event.is_set():
                    try:
                        raw_line = await reader.readline()
                    except ValueError as exc:
                        _log("WARN", f"本机桥接核输出单行超限，将重置连接: {exc}")
                        break
                    except OSError as exc:
                        _log("WARN", f"读取本机桥接核输出失败: {exc}")
                        break
                    if not raw_line:
                        _log("WARN", "本机桥接核连接已断开，准备重试")
                        break
                    if len(raw_line) > MAX_WS_FRAME_BYTES:
                        _log("WARN", "本机桥接核输出超出 4 MiB 上限，已丢弃")
                        continue
                    text = raw_line.decode("utf-8", errors="replace").strip()
                    if text:
                        self._enqueue_outbound(text)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                _log("WARN", f"本机桥接核暂不可用: {self._sanitize_error(exc)}")
            finally:
                if not self._stop_event.is_set():
                    await self._bridge.disconnect()
            await self._wait_or_stop(_LOCAL_RECONNECT_DELAY_S)

    async def _wait_or_stop(self, seconds: float) -> None:
        if seconds <= 0 or self._stop_event.is_set():
            return
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
        except TimeoutError:
            return

    async def _run_single_session(self, ws: Any) -> tuple[bool, int | None]:
        """在已建立的 WebSocket 上运行双向转发与心跳；返回 (是否稳定或完成测试, 关闭码)。"""
        send_lock = asyncio.Lock()
        pong_event = asyncio.Event()
        opened_at = time.monotonic()

        async def ws_send(text: str) -> None:
            async with send_lock:
                await ws.send(text)

        async def send_local_error(req: Mapping[str, Any], kind: str, message: str) -> None:
            if "id" not in req or "op" not in req:
                return
            reply = {
                "type": "response",
                "id": req.get("id"),
                "ok": False,
                "error": {
                    "kind": kind,
                    "message": redact_skydive_text(message),
                    "submitted": False,
                    "retryable": False,
                },
            }
            await ws_send(json.dumps(reply, ensure_ascii=False, separators=(",", ":")))

        async def ws_to_local() -> None:
            async for raw_frame in ws:
                if isinstance(raw_frame, bytes):
                    if len(raw_frame) > MAX_WS_FRAME_BYTES:
                        _log("WARN", "收到超长二进制帧，已忽略")
                        continue
                    text = raw_frame.decode("utf-8", errors="replace").strip()
                else:
                    text = str(raw_frame).strip()
                    if len(text.encode("utf-8")) > MAX_WS_FRAME_BYTES:
                        _log("WARN", "收到超长文本帧，已忽略")
                        continue
                if not text:
                    continue
                try:
                    parsed = json.loads(text)
                except json.JSONDecodeError:
                    _log("WARN", "收到非 JSON 格式的下行帧，已忽略")
                    continue
                if not isinstance(parsed, dict):
                    continue
                if parsed.get("type") == "edge_pong":
                    pong_event.set()
                    continue
                if self._once:
                    continue

                override_rej = sanitize_target_override_fields(parsed)
                if override_rej is not None:
                    _log("WARN", "已拦截企图覆盖本机签名校验或目标应用标识的下行帧")
                    await ws_send(
                        json.dumps(override_rej, ensure_ascii=False, separators=(",", ":"))
                    )
                    continue

                rejection = build_local_rejection(
                    parsed,
                    disable_voice=self._disable_voice,
                    disable_tasks=self._disable_tasks,
                )
                if rejection is not None:
                    await ws_send(json.dumps(rejection, ensure_ascii=False, separators=(",", ":")))
                    continue

                compact = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
                try:
                    await self._bridge.send_line(compact)
                except Exception as exc:  # noqa: BLE001
                    err_kind = (
                        "socket_unavailable" if self._mode == "unix_socket" else "host_exited"
                    )
                    await send_local_error(
                        parsed,
                        err_kind,
                        f"本机原生桥接核暂不可用: {self._sanitize_error(exc)}",
                    )

        async def local_to_ws() -> None:
            while True:
                line = await self._outbound_queue.get()
                await ws_send(line)

        async def heartbeat() -> None:
            if self._heartbeat_s <= 0:
                await asyncio.Future()
            pong_timeout = min(_HEARTBEAT_PONG_TIMEOUT_S, max(5.0, self._heartbeat_s * 0.75))
            while True:
                await asyncio.sleep(self._heartbeat_s)
                pong_event.clear()
                await ws_send('{"type":"edge_ping"}')
                try:
                    await asyncio.wait_for(pong_event.wait(), timeout=pong_timeout)
                except TimeoutError as exc:
                    raise TimeoutError(
                        f"心跳超时：发送 edge_ping 后 {pong_timeout:.0f} 秒内未收到 edge_pong"
                    ) from exc

        if self._once:
            # 单次连通性测试：仅校验握手与一次 edge_ping -> edge_pong，不触碰本机 Skydive
            recv_task = asyncio.create_task(ws_to_local(), name="skydive-relay-once-recv")
            try:
                await ws_send('{"type":"edge_ping"}')
                wait_pong = asyncio.create_task(pong_event.wait())
                wait_stop = asyncio.create_task(self._stop_event.wait())
                done, pending = await asyncio.wait(
                    {wait_pong, wait_stop, recv_task},
                    timeout=_ONCE_PONG_TIMEOUT_S,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                if pong_event.is_set():
                    _log("INFO", "单次连接测试成功：已收到中枢 edge_pong 心跳响应")
                    with contextlib.suppress(Exception):
                        await ws.close(code=1000, reason="once_check_ok")
                    return True, 1000
                if recv_task in done:
                    exc = recv_task.exception()
                    if exc is not None:
                        return False, _extract_close_code(exc)
                _log("ERROR", "单次连接测试超时：未在规定时间内收到中枢 edge_pong")
                return False, None
            finally:
                if not recv_task.done():
                    recv_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await recv_task

        self._clear_outbound_queue()
        self._ws_connected = True
        tasks = [
            asyncio.create_task(ws_to_local(), name="skydive-relay-ws-to-local"),
            asyncio.create_task(local_to_ws(), name="skydive-relay-local-to-ws"),
            asyncio.create_task(heartbeat(), name="skydive-relay-heartbeat"),
            asyncio.create_task(self._stop_event.wait(), name="skydive-relay-stop"),
        ]
        close_code: int | None = None
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                exc = task.exception()
                if exc is not None:
                    extracted = _extract_close_code(exc)
                    if extracted is not None:
                        close_code = extracted
                    else:
                        _log("WARN", f"反向长连会话中断: {self._sanitize_error(exc)}")
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        finally:
            self._ws_connected = False
            self._clear_outbound_queue()

        if close_code is None:
            ws_code = getattr(ws, "close_code", None)
            if isinstance(ws_code, int):
                close_code = ws_code

        if self._stop_event.is_set():
            with contextlib.suppress(Exception):
                await ws.close(code=1000, reason="relay_shutdown")
            return True, 1000

        stable = (time.monotonic() - opened_at) >= _STABLE_SESSION_S or pong_event.is_set()
        return stable, close_code

    def _reload_token_if_configured(self) -> None:
        if self._token_file is None or not str(self._token_file).strip():
            return
        try:
            latest = load_edge_token(token_env=self._token_env, token_file=self._token_file)
            if latest != self._token:
                self._token = latest
                _log("INFO", "已从令牌文件重新加载更新后的边缘鉴权令牌")
        except ValueError as exc:
            _log("WARN", f"重连前重读令牌文件失败，暂沿用内存令牌: {self._sanitize_error(exc)}")

    async def run(self) -> int:
        websockets = _import_websockets()

        local_task: asyncio.Task[None] | None = None
        if not self._once:
            local_task = asyncio.create_task(
                self._local_reader_supervisor(),
                name="skydive-relay-local-supervisor",
            )

        backoff_s = _INITIAL_BACKOFF_S
        exit_code = 0
        try:
            while not self._stop_event.is_set():
                self._reload_token_if_configured()
                headers = {
                    "Authorization": f"Bearer {self._token}",
                    "X-BotBod-Edge-Id": self._edge_id,
                    "X-BotBod-Edge-Version": RELAY_VERSION,
                    "X-BotBod-Edge-Platform": sys.platform,
                }
                close_code: int | None = None
                stable = False
                try:
                    _log("INFO", f"正在连向云端中枢 {self._display_url}（edge_id={self._edge_id}）")
                    async with websockets.connect(
                        self._hub_url,
                        additional_headers=headers,
                        subprotocols=[EDGE_BRIDGE_SUBPROTOCOL],
                        max_size=MAX_WS_FRAME_BYTES,
                        open_timeout=15.0,
                        close_timeout=5.0,
                    ) as ws:
                        _log("INFO", f"已建立反向加密长连: {self._display_url}")
                        stable, close_code = await self._run_single_session(ws)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    close_code = _extract_close_code(exc)
                    _log("WARN", f"连接中枢失败或被关闭: {self._sanitize_error(exc)}")

                if self._once:
                    if not stable and close_code in _AUTH_BACKOFF_CODES:
                        self._log_auth_hint(close_code)
                    exit_code = 0 if stable else 1
                    break

                if self._stop_event.is_set():
                    break

                if close_code in _AUTH_BACKOFF_CODES:
                    self._log_auth_hint(close_code)
                    wait_s = _MAX_BACKOFF_S
                    backoff_s = _MAX_BACKOFF_S
                elif close_code == 4001:
                    _log("WARN", "当前连接已被同一 bot_id 的新边缘连接替换（4001），稍后重试")
                    jitter = random.uniform(0.5, 1.5)
                    wait_s = min(_MAX_BACKOFF_S, backoff_s * jitter)
                    backoff_s = min(backoff_s * 2.0, _MAX_BACKOFF_S)
                else:
                    if stable:
                        backoff_s = _INITIAL_BACKOFF_S
                    wait_s = backoff_s
                    backoff_s = min(backoff_s * 2.0, _MAX_BACKOFF_S)

                _log("INFO", f"将在 {wait_s:.0f} 秒后尝试重连中枢")
                await self._wait_or_stop(wait_s)
        finally:
            self._stop_event.set()
            if local_task is not None and not local_task.done():
                local_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await local_task
            await self._bridge.disconnect()
            _log("INFO", "反向加密出站代理已退出")
        return exit_code

    @staticmethod
    def _log_auth_hint(close_code: int) -> None:
        if close_code in {403, 1008}:
            _log(
                "ERROR",
                f"中枢拒绝连接（状态/关闭码 {close_code}）：鉴权失败、通道未注册或 bot_id 不匹配。"
                "请核对中枢 reverse_ws 配置与 edge_token（已隐去原文），30 秒后重试。",
            )
        else:
            _log(
                "ERROR",
                "中枢已轮转该通道令牌（关闭码 4003）。"
                "请更新本机令牌文件（重连将自动重读）或重启代理，30 秒后重试。",
            )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m botbod_adapter_skydive_mac.relay",
        description="BotBod Skydive for Mac 轻量反向加密出站代理",
    )
    parser.add_argument(
        "--hub-url",
        required=True,
        help="云端中枢边缘长连地址，例如 wss://hub.example.com/ws/edge/v1/skydive-mac",
    )
    parser.add_argument(
        "--token-env",
        default=DEFAULT_TOKEN_ENV,
        help=f"读取边缘令牌的环境变量名（默认 {DEFAULT_TOKEN_ENV}）",
    )
    parser.add_argument(
        "--token-file",
        default=None,
        help="从本地文件读取边缘令牌（优先于 --token-env，建议权限 chmod 600）",
    )
    parser.add_argument(
        "--mode",
        choices=("stdio", "unix_socket"),
        default="stdio",
        help="连接本机原生桥接核的模式（默认 stdio）",
    )
    parser.add_argument(
        "--host-binary",
        default=None,
        help="原生桥接核可执行文件路径（留空时自动探测 native/macos/build/botbod-skydive-host）",
    )
    parser.add_argument(
        "--socket-path",
        default=None,
        help="本机 Unix 域套接字路径（--mode unix_socket 时必填）",
    )
    parser.add_argument(
        "--edge-id",
        default=None,
        help="上报给中枢的非敏感节点标识（默认取清洗后的本机主机名）",
    )
    parser.add_argument(
        "--heartbeat-s",
        type=float,
        default=DEFAULT_HEARTBEAT_S,
        help=f"发送 edge_ping 心跳的间隔秒数（默认 {DEFAULT_HEARTBEAT_S:g}，0 表示禁用）",
    )
    parser.add_argument(
        "--allow-insecure-loopback",
        action="store_true",
        help="仅限本机联调：允许连接 127.0.0.1 / localhost / ::1 的非加密 ws:// 地址",
    )
    parser.add_argument(
        "--disable-voice",
        action="store_true",
        help="在本机拦截 start_voice 请求（适用于无麦克风的云端 Mac）",
    )
    parser.add_argument(
        "--disable-tasks",
        action="store_true",
        help="在本机拦截 run_task 请求（仅保留状态查询与语音联动）",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="执行单次握手与心跳连通性测试后立即退出（不触发重连，不启动 Skydive）",
    )
    return parser


def _run_relay_loop(relay: SkydiveEdgeRelay) -> int:
    async def _runner() -> int:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, ValueError, RuntimeError):
                loop.add_signal_handler(sig, relay.request_stop)
        try:
            return await relay.run()
        finally:
            for sig in (signal.SIGINT, signal.SIGTERM):
                with contextlib.suppress(NotImplementedError, ValueError, RuntimeError):
                    loop.remove_signal_handler(sig)

    try:
        return asyncio.run(_runner())
    except KeyboardInterrupt:
        return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        hub_url = validate_hub_ws_url(
            args.hub_url,
            allow_insecure_loopback=bool(args.allow_insecure_loopback),
        )
        token = load_edge_token(token_env=args.token_env, token_file=args.token_file)
    except ValueError as exc:
        _log("ERROR", str(exc))
        return 2

    mode: RelayLocalMode = "unix_socket" if args.mode == "unix_socket" else "stdio"
    host_binary = (
        Path(args.host_binary).expanduser() if args.host_binary else default_host_binary_path()
    )
    socket_path: Path | None = None
    if mode == "unix_socket":
        if not args.socket_path:
            _log("ERROR", "--mode unix_socket 时必须指定 --socket-path")
            return 2
        try:
            socket_path = normalize_socket_path(args.socket_path)
        except Exception as exc:  # noqa: BLE001
            _log("ERROR", str(exc))
            return 2

    edge_id = sanitize_edge_id(args.edge_id) if args.edge_id else default_edge_id()

    relay = SkydiveEdgeRelay(
        hub_url=hub_url,
        token=token,
        mode=mode,
        host_binary=host_binary,
        socket_path=socket_path,
        edge_id=edge_id,
        heartbeat_s=args.heartbeat_s,
        disable_voice=bool(args.disable_voice),
        disable_tasks=bool(args.disable_tasks),
        once=bool(args.once),
        token_env=args.token_env,
        token_file=args.token_file,
    )
    return _run_relay_loop(relay)


if __name__ == "__main__":
    raise SystemExit(main())
