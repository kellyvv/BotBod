"""基于 Python 标准库 asyncio 的本机 Unix 域套接字 NDJSON 伴侣协议客户端。

物理零 HTTP/WebSocket 依赖，仅通过 AF_UNIX 与本地伴侣守护进程交互。
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from ._sdk_compat import AdapterError, AdapterErrorCode
from .config import MAX_LINE_BYTES_LIMIT, redact_companion_text

_SOCKET_CLOSE_TIMEOUT_S = 2.0


def _map_os_error(exc: BaseException, socket_path: Path) -> AdapterError:
    """将底层套接字异常精准映射为 Adapter-ABI/1.0 标准错误。"""
    safe_path = redact_companion_text(str(socket_path))
    if isinstance(exc, PermissionError) or (
        isinstance(exc, OSError) and exc.errno in {errno.EACCES, errno.EPERM}
    ):
        return AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            (
                f"访问本机伴侣套接字 ({safe_path}) 权限不足，"
                "请检查套接字 0660 权限与运行用户属组设置"
            ),
            retryable=False,
            cause=exc,
        )

    if isinstance(exc, (FileNotFoundError, ConnectionRefusedError)):
        return AdapterError(
            AdapterErrorCode.BRIDGE_DISCONNECTED,
            (
                f"未找到本机伴侣套接字 ({safe_path}) 或守护进程未启动，"
                "请按 local-companion README 指引完成本地自部署并启动守护进程"
            ),
            retryable=True,
            cause=exc,
        )

    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return AdapterError(
            AdapterErrorCode.UPSTREAM_TIMEOUT,
            "连接或读写本机伴侣套接字超时",
            retryable=True,
            cause=exc,
        )

    return AdapterError(
        AdapterErrorCode.BRIDGE_DISCONNECTED,
        (
            f"local-companion 本机套接字连接中断 ({redact_companion_text(str(exc))})，"
            "请检查本地伴侣守护进程状态"
        ),
        retryable=True,
        cause=exc,
    )


async def _close_writer(writer: asyncio.StreamWriter | None) -> None:
    """在有限时间窗内优雅关闭套接字写入流，避免句柄泄漏或永久挂起。"""
    if writer is None:
        return
    with contextlib.suppress(Exception):
        writer.close()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(writer.wait_closed(), timeout=_SOCKET_CLOSE_TIMEOUT_S)


def _decode_json_line(raw_line: bytes) -> dict[str, Any]:
    """解码并验证单行 NDJSON 响应为字典对象。"""
    text = raw_line.decode("utf-8", errors="replace").strip()
    if not text:
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            "本机伴侣守护进程返回了空响应行",
            retryable=False,
        )
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            f"本机伴侣守护进程返回非法 JSON 帧: {redact_companion_text(exc.msg)}",
            retryable=False,
            cause=exc,
        ) from exc
    if not isinstance(parsed, dict):
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            "本机伴侣守护进程协议帧顶层必须为 JSON 对象",
            retryable=False,
        )
    return parsed


class LocalCompanionProtocol:
    """纯标准库异步 Unix 域套接字本地伴侣协议客户端。"""

    def __init__(
        self,
        socket_path: Path,
        *,
        connect_timeout_s: float = 2.0,
        request_timeout_s: float = 5.0,
        write_timeout_s: float = 10.0,
        max_line_bytes: int = MAX_LINE_BYTES_LIMIT,
        heartbeat_interval_s: float | None = None,
    ) -> None:
        self.socket_path = Path(socket_path)
        self.connect_timeout_s = connect_timeout_s
        self.request_timeout_s = request_timeout_s
        self.write_timeout_s = write_timeout_s
        self.max_line_bytes = max_line_bytes
        self.heartbeat_interval_s = heartbeat_interval_s

    def _ensure_line_within_limit(self, raw_line: bytes, *, context: str) -> None:
        """精确校验入站字节行长（含结尾换行符）不超过 self.max_line_bytes。"""
        if len(raw_line) > self.max_line_bytes:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                (
                    f"{context}单行字节大小 ({len(raw_line)} 字节) "
                    f"超过允许上限 ({self.max_line_bytes} 字节)"
                ),
                retryable=False,
            )

    async def _open_connection(
        self,
        *,
        limit: int | None = None,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        effective_limit = self.max_line_bytes if limit is None else limit
        try:
            return await asyncio.wait_for(
                asyncio.open_unix_connection(str(self.socket_path), limit=effective_limit),
                timeout=self.connect_timeout_s,
            )
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, AdapterError):
                raise
            raise _map_os_error(exc, self.socket_path) from exc

    async def _roundtrip(
        self,
        encoded_line: bytes,
        *,
        read_timeout_s: float,
    ) -> dict[str, Any]:
        """执行一次短连接单行请求与单行响应交换。"""
        reader, writer = await self._open_connection(limit=self.max_line_bytes)
        try:
            try:
                writer.write(encoded_line)
                await asyncio.wait_for(writer.drain(), timeout=self.write_timeout_s)
            except Exception as exc:  # noqa: BLE001
                raise _map_os_error(exc, self.socket_path) from exc

            try:
                raw_reply = await asyncio.wait_for(reader.readline(), timeout=read_timeout_s)
            except ValueError as exc:
                raise AdapterError(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    f"本机伴侣守护进程响应单行超过缓冲区上限 ({self.max_line_bytes} 字节)",
                    retryable=False,
                    cause=exc,
                ) from exc
            except Exception as exc:  # noqa: BLE001
                raise _map_os_error(exc, self.socket_path) from exc

            if not raw_reply:
                raise AdapterError(
                    AdapterErrorCode.BRIDGE_DISCONNECTED,
                    "本机伴侣守护进程在处理请求时意外关闭连接",
                    retryable=True,
                )
            self._ensure_line_within_limit(raw_reply, context="本机伴侣守护进程响应")
            return _decode_json_line(raw_reply)
        finally:
            await _close_writer(writer)

    async def query_companion_info(self) -> tuple[bool, str | None, str | None]:
        """发送 {"op": "companion_info"} 查询伴侣守护进程就绪状态与伴侣名称。"""
        req_bytes = b'{"op":"companion_info"}\n'
        resp = await self._roundtrip(req_bytes, read_timeout_s=self.request_timeout_s)
        if resp.get("ok") is True:
            raw_name = resp.get("companion_name")
            if raw_name is None:
                raw_name = resp.get("name")
            name = redact_companion_text(str(raw_name)) if raw_name is not None else None
            return True, name, None

        if resp.get("ok") is False:
            err_msg = redact_companion_text(
                str(resp.get("error") or resp.get("message") or "未关联本地伴侣")
            )
            return False, None, err_msg

        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            "companion_info 响应缺少有效的 ok 状态字段",
            retryable=False,
        )

    async def send_heartbeat(self) -> bool:
        """发送短连接心跳探测 {"op": "heartbeat"}，返回伴侣守护进程是否存活。"""
        req_bytes = b'{"op":"heartbeat"}\n'
        resp = await self._roundtrip(req_bytes, read_timeout_s=self.request_timeout_s)
        if resp.get("ok") is True:
            return True
        if resp.get("ok") is False:
            return False
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            "heartbeat 响应缺少有效的 ok 状态字段",
            retryable=False,
        )

    async def send_message(
        self,
        encoded_line: bytes,
        *,
        wait_s: float | None = None,
    ) -> dict[str, Any]:
        """发送单行对话或图文请求并校验响应结果。"""
        read_timeout = (
            max(self.request_timeout_s, wait_s + 2.0)
            if wait_s is not None
            else self.request_timeout_s
        )
        resp = await self._roundtrip(encoded_line, read_timeout_s=read_timeout)
        if resp.get("ok") is True:
            return resp

        if resp.get("ok") is False:
            raw_err = str(resp.get("error") or resp.get("message") or "伴侣请求失败")
            safe_err = redact_companion_text(raw_err)
            lowered = raw_err.lower()
            if "not connected" in lowered:
                raise AdapterError(
                    AdapterErrorCode.BRIDGE_DISCONNECTED,
                    f"本机伴侣守护进程尚未连线: {safe_err}",
                    retryable=True,
                )
            if any(k in lowered for k in ("session_id", "over 4 mib", "image", "message")):
                raise AdapterError(
                    AdapterErrorCode.INVALID_TURN_CONTEXT,
                    f"伴侣守护进程拒绝请求参数: {safe_err}",
                    retryable=False,
                )
            if "timeout" in lowered or "timed out" in lowered:
                raise AdapterError(
                    AdapterErrorCode.UPSTREAM_TIMEOUT,
                    f"伴侣守护进程响应超时: {safe_err}",
                    retryable=True,
                )
            raise AdapterError(
                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                f"伴侣守护进程返回错误: {safe_err}",
                retryable=True,
            )

        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            "伴侣消息响应缺少有效的 ok 状态字段",
            retryable=False,
        )

    async def open_chat_stream(
        self,
        *,
        session_id: str | None = None,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, dict[str, Any] | None]:
        """建立 subscribe_chat 长连接并等待首帧就绪或即时错误。"""
        reader, writer = await self._open_connection(limit=self.max_line_bytes)
        try:
            sub_req: dict[str, Any] = {"op": "subscribe_chat"}
            if session_id is not None:
                sub_req["session_id"] = session_id
            req_bytes = (
                json.dumps(sub_req, ensure_ascii=False, separators=(",", ":")) + "\n"
            ).encode("utf-8")
            try:
                writer.write(req_bytes)
                await asyncio.wait_for(writer.drain(), timeout=self.write_timeout_s)
            except Exception as exc:  # noqa: BLE001
                raise _map_os_error(exc, self.socket_path) from exc

            try:
                first_raw = await asyncio.wait_for(
                    reader.readline(),
                    timeout=self.request_timeout_s,
                )
            except ValueError as exc:
                raise AdapterError(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    f"订阅首帧超过缓冲区上限 ({self.max_line_bytes} 字节)",
                    retryable=False,
                    cause=exc,
                ) from exc
            except Exception as exc:  # noqa: BLE001
                raise _map_os_error(exc, self.socket_path) from exc

            if not first_raw:
                raise AdapterError(
                    AdapterErrorCode.BRIDGE_DISCONNECTED,
                    "本机伴侣事件流在就绪前意外断开",
                    retryable=True,
                )

            self._ensure_line_within_limit(first_raw, context="订阅首帧")
            first_frame = _decode_json_line(first_raw)
            frame_type = first_frame.get("type")
            if frame_type == "error":
                raw_err = str(first_frame.get("error") or first_frame.get("message") or "订阅失败")
                err_msg = redact_companion_text(raw_err)
                if "session_id" in raw_err.lower():
                    raise AdapterError(
                        AdapterErrorCode.INVALID_TURN_CONTEXT,
                        f"订阅会话参数非法: {err_msg}",
                        retryable=False,
                    )
                raise AdapterError(
                    AdapterErrorCode.BRIDGE_DISCONNECTED,
                    f"本机伴侣订阅流异常中止: {err_msg}",
                    retryable=True,
                )
            if frame_type == "ready":
                return reader, writer, None
            if frame_type == "chat_event":
                return reader, writer, first_frame

            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                f"订阅流收到非预期首帧类型: {redact_companion_text(repr(frame_type))}",
                retryable=False,
            )
        except BaseException:
            await _close_writer(writer)
            raise

    async def iter_chat_frames(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        initial_frame: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """持续读取已就绪的 subscribe_chat 帧，支持可选心跳探测并在错误或断连时立即退出。"""
        missed_heartbeats = 0
        try:
            if initial_frame is not None:
                yield initial_frame

            while True:
                try:
                    if self.heartbeat_interval_s is not None:
                        raw_line = await asyncio.wait_for(
                            reader.readline(),
                            timeout=self.heartbeat_interval_s,
                        )
                    else:
                        raw_line = await reader.readline()
                except TimeoutError:
                    missed_heartbeats += 1
                    if missed_heartbeats > 1:
                        raise AdapterError(
                            AdapterErrorCode.BRIDGE_DISCONNECTED,
                            "本机伴侣订阅流心跳超时，连接已判定断开",
                            retryable=True,
                        ) from None
                    try:
                        writer.write(b'{"op":"heartbeat"}\n')
                        await asyncio.wait_for(writer.drain(), timeout=self.write_timeout_s)
                    except Exception as exc:  # noqa: BLE001
                        raise _map_os_error(exc, self.socket_path) from exc
                    continue
                except ValueError as exc:
                    raise AdapterError(
                        AdapterErrorCode.PROTOCOL_ERROR,
                        f"伴侣事件流单行超出上限 ({self.max_line_bytes} 字节)",
                        retryable=False,
                        cause=exc,
                    ) from exc
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    raise _map_os_error(exc, self.socket_path) from exc

                if not raw_line:
                    raise AdapterError(
                        AdapterErrorCode.BRIDGE_DISCONNECTED,
                        "本机伴侣守护进程事件流已断开",
                        retryable=True,
                    )

                missed_heartbeats = 0
                self._ensure_line_within_limit(raw_line, context="伴侣事件流")
                frame = _decode_json_line(raw_line)
                frame_type = frame.get("type")
                if frame_type == "error":
                    err_msg = redact_companion_text(
                        str(frame.get("error") or frame.get("message") or "事件流中断")
                    )
                    raise AdapterError(
                        AdapterErrorCode.BRIDGE_DISCONNECTED,
                        f"本机伴侣事件流中断: {err_msg}",
                        retryable=True,
                    )
                if frame_type in {"ready", "heartbeat", "pong"}:
                    continue
                if frame_type == "chat_event":
                    yield frame
                    continue
                raise AdapterError(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    f"订阅流收到未知帧类型: {redact_companion_text(repr(frame_type))}",
                    retryable=False,
                )
        finally:
            await _close_writer(writer)
