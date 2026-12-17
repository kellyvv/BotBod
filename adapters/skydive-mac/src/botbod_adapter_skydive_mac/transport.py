"""面向 macOS 原生桥接核的单行 NDJSON 传输层（含本机流与反向加密长连）。"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import itertools
import json
import os
import sys
import uuid
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ._sdk_compat import AdapterError, AdapterErrorCode
from .config import (
    MAX_LINE_BYTES,
    build_minimal_subprocess_env,
    normalize_socket_path,
    redact_skydive_text,
)


def _accepts_kwarg(fn: Any, kwarg: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return kwarg in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


EventHandler = Callable[[dict[str, Any]], Awaitable[None] | None]

_DRAIN_TIMEOUT_CAP_S = 10.0
_STOP_WAIT_TIMEOUT_S = 2.0
_STDERR_TAIL_LINES = 40
_STDERR_LINE_MAX_CHARS = 300
_REVERSE_WS_EVENT_TYPES: frozenset[str] = frozenset({"state_changed", "stage", "ready"})


class HostCallError(Exception):
    """原生桥接核返回或传输层抛出的结构化调用异常。"""

    def __init__(
        self,
        kind: str,
        message: str,
        *,
        submitted: bool = False,
        retryable: bool = False,
    ) -> None:
        self.kind = str(kind or "host_error").strip() or "host_error"
        self.message = redact_skydive_text(str(message or "原生桥接核调用失败")).strip()
        if not self.message:
            self.message = "原生桥接核调用失败"
        self.submitted = bool(submitted)
        self.retryable = bool(retryable)
        super().__init__(f"[{self.kind}] {self.message}")


class SkydiveTransport(ABC):
    """Skydive 原生桥接核传输抽象基类。"""

    @property
    @abstractmethod
    def is_connected(self) -> bool:
        """返回底层传输通道当前是否处于已连接状态。"""

    @abstractmethod
    async def start(self, event_handler: EventHandler | None = None) -> None:
        """启动并建立与原生桥接核的本地通信通道。"""

    @abstractmethod
    async def request(
        self,
        op: str,
        params: Mapping[str, Any] | None = None,
        timeout_s: float = 20.0,
    ) -> dict[str, Any]:
        """发送单行请求并等待同编号响应。"""

    @abstractmethod
    async def close(self) -> None:
        """关闭传输通道并释放全部后台任务与句柄。"""


@dataclass(slots=True)
class _PendingRequest:
    op: str
    future: asyncio.Future[dict[str, Any]]
    written: bool = False


async def _invoke_event_handler(handler: EventHandler | None, frame: dict[str, Any]) -> None:
    """安全调用同步或异步事件回调，避免回调异常破坏传输循环。"""
    if handler is None:
        return
    try:
        outcome = handler(frame)
        if inspect.isawaitable(outcome):
            await outcome
    except Exception:  # noqa: BLE001
        return


def _resolve_response_frame(
    pending: dict[str, _PendingRequest],
    frame: Mapping[str, Any],
) -> None:
    """按请求编号匹配并唤醒挂起的响应 Future。"""
    req_id = str(frame.get("id") or "")
    entry = pending.pop(req_id, None)
    if entry is None or entry.future.done():
        return
    if frame.get("ok") is True:
        data = frame.get("data")
        entry.future.set_result(data if isinstance(data, dict) else {})
    else:
        err_obj = frame.get("error")
        if not isinstance(err_obj, dict):
            err_obj = {}
        entry.future.set_exception(
            HostCallError(
                str(err_obj.get("kind") or "host_error"),
                str(err_obj.get("message") or "原生桥接核执行失败"),
                submitted=bool(err_obj.get("submitted", False)),
                retryable=bool(err_obj.get("retryable", False)),
            )
        )


class _BaseNdjsonStreamTransport(SkydiveTransport):
    """基于异步字节流的单行 NDJSON 请求与事件复用实现。"""

    def __init__(self, *, max_line_bytes: int = MAX_LINE_BYTES) -> None:
        self._max_line_bytes = max(1024, int(max_line_bytes))
        self._event_handler: EventHandler | None = None
        self._start_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._seq = itertools.count(1)
        self._pending: dict[str, _PendingRequest] = {}
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._closing: bool = False

    def _has_open_streams(self) -> bool:
        return (
            not self._closing
            and self._reader is not None
            and self._writer is not None
            and not self._writer.is_closing()
            and self._reader_task is not None
            and not self._reader_task.done()
        )

    @abstractmethod
    async def _open_streams(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """由子类建立底层读写流。"""

    async def _on_disconnect_detail(self) -> str:
        """断连时补充诊断上下文（如子进程退出码与 stderr 尾部）。"""
        return ""

    async def _teardown_backend(self) -> None:
        """关闭底层流或子进程资源。"""
        writer = self._writer
        self._reader = None
        self._writer = None
        if writer is not None:
            with contextlib.suppress(Exception):
                writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), timeout=_STOP_WAIT_TIMEOUT_S)

    async def start(self, event_handler: EventHandler | None = None) -> None:
        if event_handler is not None:
            self._event_handler = event_handler
        async with self._start_lock:
            if self._has_open_streams():
                return
            self._closing = False
            reader, writer = await self._open_streams()
            self._reader = reader
            self._writer = writer
            self._reader_task = asyncio.create_task(
                self._read_loop(reader),
                name=f"{type(self).__name__}-reader",
            )

    def _fail_all_pending(self, kind: str, detail: str) -> None:
        pending_items = list(self._pending.items())
        self._pending.clear()
        for _, entry in pending_items:
            if entry.future.done():
                continue
            # run_task 一旦已写入流，断连后无法确认是否已落地执行，必须按可能已提交处理
            may_submitted = entry.op == "run_task" and entry.written
            suffix = f"（{detail}）" if detail else ""
            entry.future.set_exception(
                HostCallError(
                    kind,
                    f"原生桥接核连接中断，请求 {entry.op} 未收到完整响应{suffix}",
                    submitted=may_submitted,
                    retryable=False,
                )
            )

    async def _dispatch_event(self, frame: dict[str, Any]) -> None:
        await _invoke_event_handler(self._event_handler, frame)

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        disconnect_kind = "host_exited"
        disconnect_detail = ""
        try:
            while True:
                try:
                    raw_line = await reader.readline()
                except ValueError as exc:
                    disconnect_kind = "protocol_error"
                    disconnect_detail = f"单行响应超出 {self._max_line_bytes} 字节上限: {exc}"
                    break
                except OSError as exc:
                    disconnect_kind = "disconnected"
                    disconnect_detail = str(exc)
                    break

                if not raw_line:
                    break
                if len(raw_line) > self._max_line_bytes:
                    disconnect_kind = "protocol_error"
                    disconnect_detail = f"单行响应超出 {self._max_line_bytes} 字节上限"
                    break

                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    frame = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if not isinstance(frame, dict):
                    continue

                frame_type = str(frame.get("type") or "").strip()
                if frame_type == "response":
                    _resolve_response_frame(self._pending, frame)
                elif frame_type:
                    await self._dispatch_event(frame)
        except asyncio.CancelledError:
            raise
        finally:
            if not self._closing:
                extra = await self._on_disconnect_detail()
                merged = "；".join(part for part in (disconnect_detail, extra) if part)
                self._fail_all_pending(disconnect_kind, merged)
            self._reader = None

    async def request(
        self,
        op: str,
        params: Mapping[str, Any] | None = None,
        timeout_s: float = 20.0,
    ) -> dict[str, Any]:
        if not self.is_connected:
            await self.start(self._event_handler)

        writer = self._writer
        if writer is None or writer.is_closing():
            raise HostCallError(
                "disconnected",
                "原生桥接核写入通道不可用",
                submitted=False,
                retryable=False,
            )

        req_id = f"req-{next(self._seq)}-{uuid.uuid4().hex[:8]}"
        payload: dict[str, Any] = {"id": req_id, "op": op}
        if params:
            for key, value in params.items():
                if value is not None:
                    payload[str(key)] = value

        encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )
        if len(encoded) > self._max_line_bytes:
            raise HostCallError(
                "invalid_request",
                f"请求 {op} 序列化后超出 {self._max_line_bytes} 字节上限",
                submitted=False,
                retryable=False,
            )

        loop = asyncio.get_running_loop()
        entry = _PendingRequest(op=op, future=loop.create_future(), written=False)
        self._pending[req_id] = entry

        try:
            async with self._write_lock:
                if writer.is_closing():
                    raise HostCallError(
                        "disconnected",
                        "原生桥接核写入通道已关闭",
                        submitted=False,
                        retryable=False,
                    )
                writer.write(encoded)
                await asyncio.wait_for(
                    writer.drain(),
                    timeout=min(max(float(timeout_s), 0.5), _DRAIN_TIMEOUT_CAP_S),
                )
                entry.written = True
        except HostCallError:
            self._pending.pop(req_id, None)
            raise
        except TimeoutError as exc:
            self._pending.pop(req_id, None)
            raise HostCallError(
                "timeout",
                f"向原生桥接核写入请求 {op} 超时",
                submitted=(op == "run_task"),
                retryable=False,
            ) from exc
        except OSError as exc:
            self._pending.pop(req_id, None)
            raise HostCallError(
                "disconnected",
                f"向原生桥接核写入请求 {op} 失败: {exc}",
                submitted=False,
                retryable=False,
            ) from exc
        except BaseException:
            self._pending.pop(req_id, None)
            raise

        try:
            return await asyncio.wait_for(entry.future, timeout=max(float(timeout_s), 0.1))
        except TimeoutError as exc:
            self._pending.pop(req_id, None)
            raise HostCallError(
                "timeout",
                f"等待原生桥接核响应 {op} 超时（{float(timeout_s):.1f} 秒）",
                submitted=(op == "run_task"),
                retryable=False,
            ) from exc
        except asyncio.CancelledError:
            self._pending.pop(req_id, None)
            raise

    async def close(self) -> None:
        self._closing = True
        self._fail_all_pending("transport_closed", "传输通道已主动关闭")
        reader_task = self._reader_task
        self._reader_task = None
        if reader_task is not None and not reader_task.done():
            reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(reader_task, timeout=_STOP_WAIT_TIMEOUT_S)
        await self._teardown_backend()


class StdioHostTransport(_BaseNdjsonStreamTransport):
    """通过本地子进程标准输入输出与 macOS 原生桥接核通信。"""

    def __init__(
        self,
        binary_path: Path | str,
        *,
        extra_args: Sequence[str] = (),
        max_line_bytes: int = MAX_LINE_BYTES,
        platform_name: str | None = None,
    ) -> None:
        super().__init__(max_line_bytes=max_line_bytes)
        self._binary_path = Path(binary_path)
        self._extra_args = tuple(str(arg) for arg in extra_args)
        self._platform_name = platform_name
        self._process: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail: deque[str] = deque(maxlen=_STDERR_TAIL_LINES)

    @property
    def binary_path(self) -> Path:
        return self._binary_path

    @property
    def stderr_tail(self) -> tuple[str, ...]:
        """返回最近缓存的脱敏 stderr 尾部行。"""
        return tuple(self._stderr_tail)

    @property
    def is_connected(self) -> bool:
        return (
            self._process is not None
            and self._process.returncode is None
            and self._has_open_streams()
        )

    async def _drain_stderr(self, stream: asyncio.StreamReader) -> None:
        try:
            while True:
                try:
                    raw = await stream.readline()
                except (ValueError, OSError):
                    break
                if not raw:
                    break
                line = redact_skydive_text(raw.decode("utf-8", errors="replace").strip())
                if line:
                    self._stderr_tail.append(line[:_STDERR_LINE_MAX_CHARS])
        except asyncio.CancelledError:
            raise

    async def _open_streams(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        current_platform = sys.platform if self._platform_name is None else self._platform_name
        if current_platform != "darwin":
            raise AdapterError(
                AdapterErrorCode.UNSUPPORTED_CAPABILITY,
                "skydive-mac 仅支持在 macOS 主机上启动原生桥接核，当前平台不可用",
                retryable=False,
            )

        if not self._binary_path.is_file():
            raise HostCallError(
                "binary_missing",
                (
                    f"未找到原生桥接核可执行文件 {self._binary_path}，"
                    "请先在 macOS 上运行 adapters/skydive-mac/native/macos/build.sh 编译"
                ),
                submitted=False,
                retryable=False,
            )
        if not os.access(self._binary_path, os.X_OK):
            raise HostCallError(
                "binary_not_executable",
                f"原生桥接核缺少可执行权限: {self._binary_path}",
                submitted=False,
                retryable=False,
            )

        self._stderr_tail.clear()
        try:
            proc = await asyncio.create_subprocess_exec(
                str(self._binary_path),
                *self._extra_args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=build_minimal_subprocess_env(),
                limit=self._max_line_bytes,
            )
        except OSError as exc:
            raise HostCallError(
                "host_spawn_failed",
                f"启动原生桥接核失败: {exc}",
                submitted=False,
                retryable=False,
            ) from exc

        if proc.stdin is None or proc.stdout is None or proc.stderr is None:
            proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()
            raise HostCallError(
                "host_spawn_failed",
                "原生桥接核标准输入输出管道初始化失败",
                submitted=False,
                retryable=False,
            )

        self._process = proc
        self._stderr_task = asyncio.create_task(
            self._drain_stderr(proc.stderr),
            name="StdioHostTransport-stderr",
        )
        return proc.stdout, proc.stdin

    async def _on_disconnect_detail(self) -> str:
        proc = self._process
        parts: list[str] = []
        if proc is not None:
            if proc.returncode is None:
                with contextlib.suppress(TimeoutError, Exception):
                    await asyncio.wait_for(proc.wait(), timeout=0.5)
            if proc.returncode is not None:
                parts.append(f"退出码 {proc.returncode}")
        if self._stderr_tail:
            tail_summary = " | ".join(list(self._stderr_tail)[-5:])
            parts.append(f"stderr: {tail_summary}")
        return "，".join(parts)

    async def _teardown_backend(self) -> None:
        proc = self._process
        self._process = None
        await super()._teardown_backend()
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=_STOP_WAIT_TIMEOUT_S)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=_STOP_WAIT_TIMEOUT_S)
        stderr_task = self._stderr_task
        self._stderr_task = None
        if stderr_task is not None and not stderr_task.done():
            stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(stderr_task, timeout=_STOP_WAIT_TIMEOUT_S)


class UnixSocketHostTransport(_BaseNdjsonStreamTransport):
    """通过本机 Unix 域套接字与原生桥接核通信（零第三方网络依赖）。"""

    def __init__(
        self,
        socket_path: Path | str,
        *,
        connect_timeout_s: float = 5.0,
        max_line_bytes: int = MAX_LINE_BYTES,
    ) -> None:
        super().__init__(max_line_bytes=max_line_bytes)
        self._socket_path = normalize_socket_path(socket_path)
        self._connect_timeout_s = max(0.1, float(connect_timeout_s))

    @property
    def socket_path(self) -> Path:
        return self._socket_path

    @property
    def is_connected(self) -> bool:
        return self._has_open_streams()

    async def _open_streams(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if not hasattr(asyncio, "open_unix_connection"):
            raise AdapterError(
                AdapterErrorCode.UNSUPPORTED_CAPABILITY,
                "当前运行环境不支持本机 Unix 域套接字连接",
                retryable=False,
            )
        try:
            return await asyncio.wait_for(
                asyncio.open_unix_connection(
                    path=str(self._socket_path),
                    limit=self._max_line_bytes,
                ),
                timeout=self._connect_timeout_s,
            )
        except TimeoutError as exc:
            raise HostCallError(
                "socket_unavailable",
                f"连接本机套接字 {self._socket_path} 超时",
                submitted=False,
                retryable=False,
            ) from exc
        except PermissionError as exc:
            raise HostCallError(
                "permission_denied",
                f"无权限访问本机套接字 {self._socket_path}: {exc}",
                submitted=False,
                retryable=False,
            ) from exc
        except (FileNotFoundError, ConnectionRefusedError, OSError) as exc:
            raise HostCallError(
                "socket_unavailable",
                f"无法连接本机套接字 {self._socket_path}: {exc}",
                submitted=False,
                retryable=False,
            ) from exc


class ReverseWsHostTransport(SkydiveTransport):
    """基于中枢注入的 edge_bridge 反向 WebSocket 通道的远端 macOS 传输层。"""

    def __init__(
        self,
        bot_id: str,
        edge_token: str,
        edge_bridge: Any,
        *,
        max_line_bytes: int = MAX_LINE_BYTES,
    ) -> None:
        self._bot_id = str(bot_id)
        self._edge_token = str(edge_token)
        self._edge_bridge = edge_bridge
        self._max_line_bytes = max(1024, int(max_line_bytes))
        self._event_handler: EventHandler | None = None
        self._start_lock = asyncio.Lock()
        self._seq = itertools.count(1)
        self._pending: dict[str, _PendingRequest] = {}
        self._started: bool = False
        self._closed: bool = False
        self._conn_generation: int = 0

    def __repr__(self) -> str:
        return (
            f"ReverseWsHostTransport(bot_id={self._bot_id!r}, "
            f"started={self._started}, connected={self.is_connected})"
        )

    @property
    def bot_id(self) -> str:
        return self._bot_id

    @property
    def is_connected(self) -> bool:
        return bool(
            self._started and not self._closed and self._edge_bridge.is_connected(self._bot_id)
        )

    def get_peer_info(self) -> dict[str, Any] | None:
        """返回当前活跃边缘节点的脱敏元信息。"""
        if not self._started or self._closed:
            return None
        getter = getattr(self._edge_bridge, "get_peer_info", None)
        if not callable(getter):
            return None
        info = getter(self._bot_id)
        return dict(info) if isinstance(info, Mapping) else None

    async def start(self, event_handler: EventHandler | None = None) -> None:
        """幂等向中枢 edge_bridge 注册反向通道，不阻塞等待远端代理连入。"""
        if event_handler is not None:
            self._event_handler = event_handler
        async with self._start_lock:
            if self._closed:
                raise HostCallError(
                    "transport_closed",
                    "反向长连传输通道已关闭",
                    submitted=False,
                    retryable=False,
                )
            if self._started:
                return
            reg_fn = self._edge_bridge.register_channel
            reg_kwargs: dict[str, Any] = {
                "token": self._edge_token,
                "on_message": self._on_message,
                "on_state_change": self._on_state_change,
            }
            if _accepts_kwarg(reg_fn, "owner"):
                reg_kwargs["owner"] = self
            result = reg_fn(self._bot_id, **reg_kwargs)
            if inspect.isawaitable(result):
                await result
            self._started = True

    def _fail_all_pending(
        self,
        kind: str,
        reason: str,
        *,
        non_run_task_retryable: bool,
    ) -> None:
        pending_items = list(self._pending.items())
        self._pending.clear()
        for _, entry in pending_items:
            if entry.future.done():
                continue
            is_run_task = entry.op == "run_task"
            entry.future.set_exception(
                HostCallError(
                    kind,
                    f"{reason}，请求 {entry.op} 未收到完整响应",
                    submitted=is_run_task,
                    retryable=(False if is_run_task else non_run_task_retryable),
                )
            )

    async def _on_message(self, raw_text: str) -> None:
        if self._closed or not isinstance(raw_text, str):
            return
        text = raw_text.strip()
        if not text or len(text.encode("utf-8")) > self._max_line_bytes:
            return
        try:
            frame = json.loads(text)
        except json.JSONDecodeError:
            return
        if not isinstance(frame, dict):
            return

        frame_type = str(frame.get("type") or "").strip()
        if frame_type == "response":
            _resolve_response_frame(self._pending, frame)
        elif frame_type in _REVERSE_WS_EVENT_TYPES:
            await _invoke_event_handler(self._event_handler, frame)

    async def _on_state_change(self, connected: bool, peer_info: dict[str, Any]) -> None:
        raw_gen = peer_info.get("generation") if isinstance(peer_info, Mapping) else None
        gen = raw_gen if isinstance(raw_gen, int) and not isinstance(raw_gen, bool) else None
        if connected:
            if gen is not None and gen > self._conn_generation:
                self._conn_generation = gen
            return
        # 忽略晚于新连接建立的旧代次断连事件，避免误杀新连接上的挂起请求
        if gen is not None and gen < self._conn_generation:
            return
        if gen is not None and gen > self._conn_generation:
            self._conn_generation = gen
        self._fail_all_pending(
            "edge_offline",
            "远端 macOS 边缘代理连接已断开",
            non_run_task_retryable=True,
        )
        if not self._closed:
            await _invoke_event_handler(
                self._event_handler,
                {
                    "type": "state_changed",
                    "state": "closed",
                    "voice_active": False,
                    "detail": "edge_disconnected",
                },
            )

    async def request(
        self,
        op: str,
        params: Mapping[str, Any] | None = None,
        timeout_s: float = 20.0,
    ) -> dict[str, Any]:
        if self._closed:
            raise HostCallError(
                "transport_closed",
                "反向长连传输通道已关闭",
                submitted=False,
                retryable=False,
            )
        if not self._started:
            await self.start(self._event_handler)
        if not self.is_connected:
            raise HostCallError(
                "edge_offline",
                "远端 macOS 边缘代理尚未连接",
                submitted=False,
                retryable=True,
            )

        req_id = f"req-{next(self._seq)}-{uuid.uuid4().hex[:8]}"
        payload: dict[str, Any] = {"id": req_id, "op": op}
        if params:
            for key, value in params.items():
                if value is not None:
                    payload[str(key)] = value

        encoded_text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(encoded_text.encode("utf-8")) > self._max_line_bytes:
            raise HostCallError(
                "invalid_request",
                f"请求 {op} 序列化后超出 {self._max_line_bytes} 字节上限",
                submitted=False,
                retryable=False,
            )

        loop = asyncio.get_running_loop()
        entry = _PendingRequest(op=op, future=loop.create_future(), written=False)
        self._pending[req_id] = entry

        try:
            await self._edge_bridge.send_text(self._bot_id, encoded_text)
            entry.written = True
        except BaseException as exc:
            self._pending.pop(req_id, None)
            if entry.future.done() and not entry.future.cancelled():
                # 消费可能已被断连回调写入的异常，避免未检索告警
                with contextlib.suppress(Exception):
                    entry.future.exception()
            if not isinstance(exc, Exception):
                raise
            submitted = op == "run_task" and entry.written
            is_conn_err = isinstance(exc, ConnectionError)
            retryable = False if (submitted or (op == "run_task" and is_conn_err)) else is_conn_err
            kind = "edge_offline" if is_conn_err else "disconnected"
            detail = f"向远端 macOS 边缘代理发送请求 {op} 失败: {exc}"
            if op == "run_task" and is_conn_err and not submitted:
                detail = f"{detail}；若连接在传输中途中断，请先核对桌面实际状态后再决定是否重新发起"
            raise HostCallError(
                kind,
                detail,
                submitted=submitted,
                retryable=retryable,
            ) from exc

        try:
            return await asyncio.wait_for(entry.future, timeout=max(float(timeout_s), 0.1))
        except TimeoutError as exc:
            self._pending.pop(req_id, None)
            submitted = op == "run_task" and entry.written
            raise HostCallError(
                "timeout",
                f"等待远端 macOS 边缘代理响应 {op} 超时（{float(timeout_s):.1f} 秒）",
                submitted=submitted,
                retryable=False,
            ) from exc
        except asyncio.CancelledError:
            self._pending.pop(req_id, None)
            raise

    async def close(self) -> None:
        """取消全部挂起请求并从 edge_bridge 注销通道。"""
        self._closed = True
        self._fail_all_pending(
            "transport_closed",
            "反向长连传输通道已主动关闭",
            non_run_task_retryable=False,
        )
        was_started = self._started
        self._started = False
        self._conn_generation = 0
        if was_started:
            with contextlib.suppress(Exception):
                unreg_fn = self._edge_bridge.unregister_channel
                if _accepts_kwarg(unreg_fn, "owner"):
                    await unreg_fn(self._bot_id, owner=self)
                else:
                    await unreg_fn(self._bot_id)
