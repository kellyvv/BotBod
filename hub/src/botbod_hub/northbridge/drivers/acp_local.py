"""北桥引擎三：ACP（Agent Client Protocol）本机自主智能体直连引擎（零公网、零 API Key）。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shlex
import shutil
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from botbod_hub.core.models import (
    AdapterError,
    AdapterErrorCode,
    ApprovalAck,
    ApprovalDecision,
    ApprovalDecisionValue,
    CancelAck,
    DispatchAck,
    DispatchTaskStatus,
    HealthState,
    HealthStatus,
    OutboundEvent,
    RiskLevel,
    TaskDoneFinalState,
    TerminalState,
    TurnContext,
    TurnModality,
)
from botbod_hub.northbridge.drivers.base import (
    NorthbridgeDriverBase,
    validate_turn_context,
)

# ACP 子进程流单行最大缓冲上限（4 MB，防止大段代码/回复触发 asyncio 64KB LimitOverrunError）
_SUBPROCESS_STREAM_LIMIT = 4 * 1024 * 1024
_MAX_STDERR_TAIL_BYTES = 2048

# 受控预设 CLI 命令模板（始终使用 execve 参数列表启动，严禁 shell=True）
_AGENT_PRESET_COMMANDS: dict[str, list[str]] = {
    "claude-code": ["claude"],
    "codex-cli": ["codex"],
    "gemini-cli": ["gemini"],
    "openclaw-acp": ["openclaw", "acp"],
}


def _parse_command_argv(
    raw_cmd: str | Sequence[str], raw_args: str | Sequence[str] | None
) -> list[str]:
    """安全解析可执行命令与参数列表，拒绝空命令与非法换行符。"""
    argv: list[str] = []
    if isinstance(raw_cmd, str):
        cleaned = raw_cmd.strip()
        if "\n" in cleaned or "\r" in cleaned:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "本地智能体命令包含非法换行字符",
                retryable=False,
            )
        if cleaned:
            argv.extend(shlex.split(cleaned))
    elif isinstance(raw_cmd, Sequence):
        argv.extend(str(item).strip() for item in raw_cmd if str(item).strip())

    if isinstance(raw_args, str) and raw_args.strip():
        if "\n" in raw_args or "\r" in raw_args:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "本地智能体参数包含非法换行字符",
                retryable=False,
            )
        argv.extend(shlex.split(raw_args.strip()))
    elif isinstance(raw_args, Sequence) and not isinstance(raw_args, (str, bytes)):
        argv.extend(str(item).strip() for item in raw_args if str(item).strip())

    return argv


def _resolve_binary_path(executable: str) -> str | None:
    """检查命令是否为存在的可执行文件或在系统 PATH 中可找到。"""
    if not executable:
        return None
    if os.path.sep in executable:
        p = Path(executable).expanduser()
        return str(p) if p.is_file() and os.access(p, os.X_OK) else None
    return shutil.which(executable)


def _extract_acp_update_text(update_params: Mapping[str, Any]) -> tuple[str, str]:
    """从 ACP session/update 通知提取 (文本增量, 状态说明)。"""
    update = update_params.get("update")
    if not isinstance(update, Mapping):
        update = update_params

    kind = str(update.get("sessionUpdate") or update.get("type") or "").strip().lower()
    if kind in {"agent_message_chunk", "message_chunk", "text_delta", "text"}:
        content = update.get("content")
        if isinstance(content, Mapping) and isinstance(content.get("text"), str):
            return content["text"], ""
        if isinstance(update.get("text"), str):
            return update["text"], ""
        if isinstance(update.get("delta"), str):
            return update["delta"], ""
    if kind in {"tool_call", "tool_call_update"}:
        title = str(update.get("title") or update.get("name") or "执行本机工具").strip()
        return "", f"本机代理正在执行：{title}"
    if kind in {"agent_thought_chunk", "thought"}:
        return "", "本机代理思考中"
    return "", ""


def _extract_acp_prompt_result_text(result: Mapping[str, Any]) -> str:
    """从 ACP session/prompt 返回体兜底提取最终文本（若服务端未发 chunk）。"""
    if isinstance(result.get("text"), str) and result["text"].strip():
        return result["text"].strip()
    content = result.get("content")
    if isinstance(content, Sequence) and not isinstance(content, (str, bytes)):
        parts = [
            str(item.get("text") or "")
            for item in content
            if isinstance(item, Mapping) and isinstance(item.get("text"), str)
        ]
        joined = "".join(parts).strip()
        if joined:
            return joined
    return ""


class AcpLocalDriver(NorthbridgeDriverBase):
    """本机自主代理 ACP 直连引擎：支持标准 ACP JSON-RPC stdio、硬件物理审批与 CLI 流式降级。"""

    def __init__(
        self,
        *,
        bot_id: str,
        config: Mapping[str, Any] | None = None,
    ) -> None:
        cfg = dict(config or {})
        super().__init__(bot_id=bot_id)

        preset_id = str(cfg.get("agent_preset") or "").strip().lower()
        default_argv = _AGENT_PRESET_COMMANDS.get(preset_id, ["claude"])
        raw_cmd = cfg.get("command") or default_argv
        raw_args = cfg.get("args")
        self._argv: list[str] = _parse_command_argv(raw_cmd, raw_args)
        self._protocol_mode: str = str(cfg.get("protocol_mode") or "acp").strip().lower()
        self._cwd: str = str(cfg.get("working_dir") or os.getcwd()).strip() or os.getcwd()
        self._timeout_s: float = float(cfg.get("timeout_s") or 120.0)
        self._auto_approve_low_risk: bool = bool(cfg.get("auto_approve_low_risk", False))

        # ACP 持久子进程与 JSON-RPC 协调态
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail = bytearray()
        self._proc_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._turn_lock = asyncio.Lock()
        self._rpc_seq = 0
        self._pending_rpc: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._acp_session_id: str | None = None

        # 当前正在执行的轮次上下文（用于把 ACP session/update 与 permission 请求绑定到设备）
        self._active_turn: dict[str, Any] | None = None
        # 等待硬件实体确认的 ACP 权限请求：approval_id(UUID4) -> {rpc_id, options}
        self._pending_permissions: dict[str, dict[str, Any]] = {}

    def _next_rpc_id(self) -> int:
        self._rpc_seq += 1
        return self._rpc_seq

    async def _send_jsonrpc(self, payload: Mapping[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None or self._proc.returncode is not None:
            raise AdapterError(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                "本机 ACP 智能体进程未运行或已断开",
                retryable=True,
            )
        line = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )
        async with self._write_lock:
            self._proc.stdin.write(line)
            await self._proc.stdin.drain()

    async def _call_rpc(
        self,
        method: str,
        params: Mapping[str, Any],
        *,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        rpc_id = self._next_rpc_id()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_rpc[rpc_id] = fut
        try:
            await self._send_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "method": method,
                    "params": dict(params),
                }
            )
            return await asyncio.wait_for(fut, timeout=timeout_s)
        except TimeoutError as exc:
            self._pending_rpc.pop(rpc_id, None)
            raise AdapterError(
                AdapterErrorCode.UPSTREAM_TIMEOUT,
                f"本机 ACP 调用 {method} 超时 ({timeout_s:.1f}s)",
                retryable=True,
                cause=exc,
            ) from exc
        except Exception:
            self._pending_rpc.pop(rpc_id, None)
            raise

    async def _handle_acp_server_request(self, msg: Mapping[str, Any]) -> None:
        """处理 ACP 代理发起的反向请求（核心：session/request_permission -> 硬件物理确认）。"""
        rpc_id = msg.get("id")
        method = str(msg.get("method") or "").strip()
        params = msg.get("params") if isinstance(msg.get("params"), Mapping) else {}

        if method == "session/request_permission":
            tool_call = (
                params.get("toolCall") if isinstance(params.get("toolCall"), Mapping) else {}
            )
            title = str(tool_call.get("title") or params.get("title") or "本机代理高风险操作确认")[
                :96
            ]
            summary = str(
                tool_call.get("rawInput")
                or tool_call.get("description")
                or params.get("description")
                or f"本机智能体请求执行：{title}"
            )[:512]
            raw_options = params.get("options")
            options = (
                [dict(o) for o in raw_options if isinstance(o, Mapping)]
                if isinstance(raw_options, Sequence) and not isinstance(raw_options, (str, bytes))
                else []
            )

            kind_raw = str(tool_call.get("kind") or "").lower()
            is_low_risk = kind_raw in {"read", "search", "fetch"}
            if self._auto_approve_low_risk and is_low_risk:
                allow_opt = self._pick_permission_option_id(options, approve=True)
                await self._send_jsonrpc(
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "result": {"outcome": {"outcome": "selected", "optionId": allow_opt}},
                    }
                )
                return

            approval_id = str(uuid.uuid4())
            interaction_id = str(uuid.uuid4())
            self._pending_permissions[approval_id] = {
                "rpc_id": rpc_id,
                "options": options,
                "created_at_ms": int(time.time() * 1000),
            }
            active = self._active_turn or {}
            risk = RiskLevel.LOW if is_low_risk else RiskLevel.HIGH
            await self._emit(
                OutboundEvent.approval_prompt(
                    bot_id=self.bot_id,
                    session_id=str(active.get("session_id") or f"acp-{self.bot_id}"),
                    approval_id=approval_id,
                    interaction_id=interaction_id,
                    title=title,
                    summary=summary,
                    risk_level=risk,
                    task_id=active.get("task_id"),
                    node_id=active.get("node_id"),
                )
            )
            return

        # 其余未实现反向请求返回标准 JSON-RPC Method not found
        if rpc_id is not None:
            await self._send_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "error": {"code": -32601, "message": f"Method not supported: {method}"},
                }
            )

    @staticmethod
    def _pick_permission_option_id(options: Sequence[Mapping[str, Any]], *, approve: bool) -> str:
        """从 ACP permission options 中挑选批准或拒绝对应的 optionId。"""
        preferred_kinds = (
            ("allow_once", "allow_always", "allow")
            if approve
            else ("reject_once", "reject_always", "reject", "deny")
        )
        for pref in preferred_kinds:
            for opt in options:
                if str(opt.get("kind") or "").strip().lower() == pref:
                    oid = str(opt.get("optionId") or opt.get("id") or "").strip()
                    if oid:
                        return oid
        if options:
            first_id = str(options[0].get("optionId") or options[0].get("id") or "").strip()
            if first_id and approve:
                return first_id
            last_id = str(options[-1].get("optionId") or options[-1].get("id") or "").strip()
            if last_id and not approve:
                return last_id
        return "allow_once" if approve else "reject_once"

    async def _acp_stdout_reader(self, proc: asyncio.subprocess.Process) -> None:
        """持续读取 ACP 子进程 stdout JSON-RPC 帧并分发响应、流式更新与权限请求。"""
        assert proc.stdout is not None
        try:
            while not self._closed:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    break
                text_line = raw_line.decode("utf-8", errors="replace").strip()
                if not text_line:
                    continue
                try:
                    msg = json.loads(text_line)
                except ValueError:
                    continue
                if not isinstance(msg, Mapping):
                    continue

                # 1. JSON-RPC 响应（无 method，含 id）
                if "id" in msg and "method" not in msg:
                    req_id = msg.get("id")
                    fut = self._pending_rpc.pop(req_id, None) if isinstance(req_id, int) else None
                    if fut is not None and not fut.done():
                        if "error" in msg and isinstance(msg["error"], Mapping):
                            err_m = str(msg["error"].get("message") or "ACP 调用报错")
                            fut.set_exception(
                                AdapterError(
                                    AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                                    self.sanitize_text(err_m),
                                    retryable=True,
                                )
                            )
                        else:
                            res = msg.get("result")
                            fut.set_result(dict(res) if isinstance(res, Mapping) else {})
                    continue

                # 2. 服务端发起的双向请求（既有 id 又有 method，如 session/request_permission）
                if "id" in msg and "method" in msg:
                    await self._handle_acp_server_request(msg)
                    continue

                # 3. 服务端单向通知（如 session/update）
                method = str(msg.get("method") or "").strip()
                params = msg.get("params") if isinstance(msg.get("params"), Mapping) else {}
                if method == "session/update" and self._active_turn is not None:
                    delta_text, status_detail = _extract_acp_update_text(params)
                    active = self._active_turn
                    if delta_text:
                        active["chunks"].append(delta_text)
                        await self._emit(
                            OutboundEvent.text_delta(
                                bot_id=self.bot_id,
                                session_id=str(active["session_id"]),
                                text=delta_text,
                                final=False,
                                task_id=str(active["task_id"]),
                                node_id=str(active["node_id"]),
                            )
                        )
                    elif status_detail:
                        await self._emit(
                            OutboundEvent.agent_status(
                                bot_id=self.bot_id,
                                session_id=str(active["session_id"]),
                                state=TerminalState.THINKING,
                                detail=status_detail[:256],
                                task_id=str(active["task_id"]),
                                node_id=str(active["node_id"]),
                            )
                        )
        except asyncio.CancelledError:
            raise
        finally:
            # 子进程退出时立即失败唤醒全部挂起 RPC，避免调用方死等
            for fut in list(self._pending_rpc.values()):
                if not fut.done():
                    fut.set_exception(
                        AdapterError(
                            AdapterErrorCode.BRIDGE_DISCONNECTED,
                            "本机 ACP 智能体进程已退出",
                            retryable=True,
                        )
                    )
            self._pending_rpc.clear()

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        """持续排空子进程 stderr 管道，彻底杜绝缓冲区写满阻塞死锁，并保留尾部诊断摘要。"""
        if proc.stderr is None:
            return
        try:
            while True:
                chunk = await proc.stderr.read(4096)
                if not chunk:
                    break
                self._stderr_tail.extend(chunk)
                if len(self._stderr_tail) > _MAX_STDERR_TAIL_BYTES:
                    del self._stderr_tail[: len(self._stderr_tail) - _MAX_STDERR_TAIL_BYTES]
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            pass

    async def _terminate_acp_process(self) -> None:
        """终止并回收当前 ACP 子进程及其标准输出/错误读取任务，杜绝孤儿进程泄漏。"""
        for attr in ("_reader_task", "_stderr_task"):
            task = getattr(self, attr, None)
            setattr(self, attr, None)
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        proc = self._proc
        self._proc = None
        self._acp_session_id = None
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()

    async def _cancel_pending_permissions(self) -> None:
        """将所有未决的 ACP 权限请求回写为 cancelled 并清空，避免子进程永久阻塞。"""
        pending_items = list(self._pending_permissions.items())
        self._pending_permissions.clear()
        for _aid, info in pending_items:
            with contextlib.suppress(Exception):
                await self._send_jsonrpc(
                    {
                        "jsonrpc": "2.0",
                        "id": info["rpc_id"],
                        "result": {"outcome": {"outcome": "cancelled"}},
                    }
                )

    async def _ensure_acp_process_ready(self) -> str:
        """幂等拉起本机 ACP 进程并完成 initialize -> session/new 握手。"""
        async with self._proc_lock:
            if (
                self._proc is not None
                and self._proc.returncode is None
                and self._acp_session_id is not None
            ):
                return self._acp_session_id

            if not self._argv:
                raise AdapterError(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    "未配置本机智能体可执行命令",
                    retryable=False,
                )
            resolved_bin = _resolve_binary_path(self._argv[0])
            if not resolved_bin:
                raise AdapterError(
                    AdapterErrorCode.BRIDGE_DISCONNECTED,
                    f"本机未找到可执行命令：{self._argv[0]}，请确认已安装并加入 PATH",
                    retryable=False,
                )

            cwd_path = Path(self._cwd).expanduser()
            effective_cwd = str(cwd_path) if cwd_path.is_dir() else os.getcwd()
            self._stderr_tail.clear()

            proc = await asyncio.create_subprocess_exec(
                resolved_bin,
                *self._argv[1:],
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=effective_cwd,
                limit=_SUBPROCESS_STREAM_LIMIT,
            )
            self._proc = proc
            self._acp_session_id = None
            self._stderr_task = asyncio.create_task(
                self._drain_stderr(proc),
                name=f"acp-stderr-{self.bot_id}",
            )
            self._reader_task = asyncio.create_task(
                self._acp_stdout_reader(proc),
                name=f"acp-reader-{self.bot_id}",
            )

            try:
                await self._call_rpc(
                    "initialize",
                    {
                        "protocolVersion": 1,
                        "clientInfo": {"name": "botbod-hub", "version": "0.1.0"},
                        "clientCapabilities": {
                            "fs": {"readTextFile": False, "writeTextFile": False},
                            "terminal": False,
                        },
                    },
                    timeout_s=15.0,
                )
                sess_res = await self._call_rpc(
                    "session/new",
                    {"cwd": effective_cwd, "mcpServers": []},
                    timeout_s=15.0,
                )
            except Exception:
                await self._terminate_acp_process()
                raise

            sid = str(sess_res.get("sessionId") or sess_res.get("session_id") or "").strip()
            if not sid:
                sid = f"acp-sess-{uuid.uuid4().hex[:10]}"
            self._acp_session_id = sid
            return sid

    async def _run_cli_stream_turn(self, *, ctx: TurnContext, task_id: str, user_text: str) -> None:
        """兼容降级模式：调用单次非交互本机 CLI（支持文本或 JSON 行流式输出）。"""
        if not self._argv:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "未配置本机 CLI 命令",
                retryable=False,
            )
        resolved_bin = _resolve_binary_path(self._argv[0])
        if not resolved_bin:
            raise AdapterError(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                f"本机未找到命令 {self._argv[0]}",
                retryable=False,
            )

        # 按命令自动替换 {prompt} 占位符或作为末参数传入
        args = [user_text if tok == "{prompt}" else tok for tok in self._argv[1:]]
        if "{prompt}" not in self._argv[1:]:
            args.append(user_text)

        cwd_path = Path(self._cwd).expanduser()
        effective_cwd = str(cwd_path) if cwd_path.is_dir() else os.getcwd()
        proc = await asyncio.create_subprocess_exec(
            resolved_bin,
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=effective_cwd,
            limit=_SUBPROCESS_STREAM_LIMIT,
        )
        stderr_chunks = bytearray()

        async def _consume_cli_stderr() -> None:
            if proc.stderr is None:
                return
            try:
                while True:
                    part = await proc.stderr.read(4096)
                    if not part:
                        break
                    stderr_chunks.extend(part)
                    if len(stderr_chunks) > _MAX_STDERR_TAIL_BYTES:
                        del stderr_chunks[: len(stderr_chunks) - _MAX_STDERR_TAIL_BYTES]
            except Exception:  # noqa: BLE001
                pass

        stderr_drainer = asyncio.create_task(_consume_cli_stderr())
        chunks: list[str] = []
        assert proc.stdout is not None
        try:
            while True:
                raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=self._timeout_s)
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                piece = line
                if line.startswith("{"):
                    try:
                        parsed = json.loads(line)
                        if isinstance(parsed, Mapping):
                            # 兼容 Claude stream-json / 通用 JSON 行输出
                            if parsed.get("type") == "result" and isinstance(
                                parsed.get("result"), str
                            ):
                                piece = parsed["result"]
                            elif isinstance(parsed.get("delta"), Mapping) and isinstance(
                                parsed["delta"].get("text"), str
                            ):
                                piece = parsed["delta"]["text"]
                            elif isinstance(parsed.get("text"), str):
                                piece = parsed["text"]
                            else:
                                continue
                    except ValueError:
                        pass
                if piece:
                    chunks.append(piece)
                    await self._emit(
                        OutboundEvent.text_delta(
                            bot_id=self.bot_id,
                            session_id=ctx.session_id,
                            text=piece,
                            final=False,
                            task_id=task_id,
                            node_id=ctx.node_id,
                        )
                    )
            rc = await proc.wait()
            await stderr_drainer
            if rc != 0 and not chunks:
                err_out = stderr_chunks.decode("utf-8", errors="replace")[:240]
                raise AdapterError(
                    AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                    self.sanitize_text(f"本机命令退出码 {rc}: {err_out}"),
                    retryable=True,
                )
            full_text = "\n".join(chunks).strip()
            if full_text:
                await self._emit(
                    OutboundEvent.text_delta(
                        bot_id=self.bot_id,
                        session_id=ctx.session_id,
                        text=full_text,
                        final=True,
                        task_id=task_id,
                        node_id=ctx.node_id,
                    )
                )
            await self._mark_task_status(task_id, "completed")
            await self._emit(
                OutboundEvent.task_done(
                    bot_id=self.bot_id,
                    session_id=ctx.session_id,
                    final_state=TaskDoneFinalState.COMPLETED,
                    summary_text=full_text[:256] or "本机命令执行完成",
                    task_id=task_id,
                    node_id=ctx.node_id,
                )
            )
        except TimeoutError as exc:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            raise AdapterError(
                AdapterErrorCode.UPSTREAM_TIMEOUT,
                f"本机 CLI 命令执行超时 ({self._timeout_s:.1f}s)",
                retryable=True,
                cause=exc,
            ) from exc
        except asyncio.CancelledError:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            raise
        finally:
            if not stderr_drainer.done():
                stderr_drainer.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await stderr_drainer

    async def _run_turn(self, *, ctx: TurnContext, task_id: str, user_text: str) -> None:
        async with self._turn_lock:
            try:
                await self._emit(
                    OutboundEvent.agent_status(
                        bot_id=self.bot_id,
                        session_id=ctx.session_id,
                        state=TerminalState.THINKING,
                        detail=f"正在驱动本机智能体（{self._argv[0] if self._argv else 'acp'}）",
                        task_id=task_id,
                        node_id=ctx.node_id,
                    )
                )
                if self._protocol_mode == "cli_stream":
                    await self._run_cli_stream_turn(ctx=ctx, task_id=task_id, user_text=user_text)
                    return

                acp_sid = await self._ensure_acp_process_ready()
                self._active_turn = {
                    "task_id": task_id,
                    "session_id": ctx.session_id,
                    "node_id": ctx.node_id,
                    "chunks": [],
                }
                try:
                    prompt_res = await self._call_rpc(
                        "session/prompt",
                        {
                            "sessionId": acp_sid,
                            "prompt": [{"type": "text", "text": user_text}],
                        },
                        timeout_s=self._timeout_s,
                    )
                    full_text = "".join(self._active_turn["chunks"]).strip()
                    if not full_text:
                        full_text = _extract_acp_prompt_result_text(prompt_res)
                finally:
                    self._active_turn = None

                if full_text:
                    await self._emit(
                        OutboundEvent.text_delta(
                            bot_id=self.bot_id,
                            session_id=ctx.session_id,
                            text=full_text,
                            final=True,
                            task_id=task_id,
                            node_id=ctx.node_id,
                        )
                    )
                await self._mark_task_status(task_id, "completed")
                await self._emit(
                    OutboundEvent.task_done(
                        bot_id=self.bot_id,
                        session_id=ctx.session_id,
                        final_state=TaskDoneFinalState.COMPLETED,
                        summary_text=full_text[:256] or "本机智能体已完成响应",
                        task_id=task_id,
                        node_id=ctx.node_id,
                    )
                )
            except asyncio.CancelledError:
                raise
            except AdapterError as exc:
                await self._mark_task_status(task_id, "error")
                await self._emit(
                    OutboundEvent.task_error(
                        bot_id=self.bot_id,
                        session_id=ctx.session_id,
                        error=exc,
                        task_id=task_id,
                        node_id=ctx.node_id,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                await self._mark_task_status(task_id, "error")
                await self._emit(
                    OutboundEvent.task_error(
                        bot_id=self.bot_id,
                        session_id=ctx.session_id,
                        error=AdapterError(
                            AdapterErrorCode.INTERNAL_ERROR,
                            self.sanitize_text(f"本机 ACP 智能体异常: {exc}"),
                            retryable=True,
                            cause=exc,
                        ),
                        task_id=task_id,
                        node_id=ctx.node_id,
                    )
                )

    # ------------------------------------------------------------------
    # Adapter-ABI/1.0 标准接口
    # ------------------------------------------------------------------

    async def health_check(self) -> HealthStatus:
        start = time.monotonic()
        if not self._argv:
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=0.0,
                detail="尚未配置本机智能体可执行命令",
            )
        bin_path = _resolve_binary_path(self._argv[0])
        elapsed = (time.monotonic() - start) * 1000.0
        if not bin_path:
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=elapsed,
                detail=f"未在本机 PATH 检测到命令「{self._argv[0]}」，请先安装对应 CLI 工具",
            )
        return HealthStatus(
            healthy=True,
            status=HealthState.OK,
            latency_ms=elapsed,
            detail=f"已检测到本机命令：{bin_path}（协议：{self._protocol_mode}）",
        )

    async def dispatch_turn(self, turn_ctx: TurnContext | Mapping[str, Any]) -> DispatchAck:
        ctx = validate_turn_context(turn_ctx)
        user_text = (ctx.text or "").strip()
        if ctx.modality == TurnModality.TEXT and not user_text:
            raise AdapterError(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "文本轮次内容不能为空",
                retryable=False,
            )
        if not self._argv or not _resolve_binary_path(self._argv[0]):
            raise AdapterError(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                f"本机未找到智能体命令：{self._argv[0] if self._argv else '<empty>'}",
                retryable=False,
            )

        task_id = f"acp-{uuid.uuid4().hex[:14]}"
        accepted_at_ms = int(time.time() * 1000)
        await self._track_task(
            task_id=task_id,
            session_id=ctx.session_id,
            node_id=ctx.node_id,
            status="running",
        )
        self._spawn_task_coro(
            task_id,
            self._run_turn(ctx=ctx, task_id=task_id, user_text=user_text),
        )
        return DispatchAck(
            accepted=True,
            task_id=task_id,
            status=DispatchTaskStatus.RUNNING,
            accepted_at_ms=accepted_at_ms,
        )

    async def submit_approval(
        self,
        approval_id: str,
        decision: ApprovalDecision | Mapping[str, Any],
    ) -> ApprovalAck:
        """将硬件实体按键批准/拒绝实时回写至 ACP session/request_permission JSON-RPC 响应。"""
        if isinstance(decision, ApprovalDecision):
            if decision.approval_id != approval_id:
                raise AdapterError(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    "approval_id 不一致",
                    retryable=False,
                )
            dec_val = decision.decision
        elif isinstance(decision, Mapping):
            payload_aid = str(decision.get("approval_id") or approval_id)
            if payload_aid != approval_id:
                raise AdapterError(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    "approval_id 不一致",
                    retryable=False,
                )
            raw_dec = str(decision.get("decision") or "deny").strip().lower()
            dec_val = (
                ApprovalDecisionValue.APPROVE
                if raw_dec in {"approve", "approved"}
                else ApprovalDecisionValue.DENY
            )
        else:
            dec_val = ApprovalDecisionValue.DENY

        pending = self._pending_permissions.pop(approval_id, None)
        if pending is None:
            raise AdapterError(
                AdapterErrorCode.APPROVAL_EXPIRED,
                f"未找到挂起的 ACP 审批请求: {approval_id}",
                retryable=False,
            )

        approved = dec_val == ApprovalDecisionValue.APPROVE
        rpc_id = pending["rpc_id"]
        options = pending.get("options") or []
        if approved:
            opt_id = self._pick_permission_option_id(options, approve=True)
            outcome_payload: dict[str, Any] = {"outcome": "selected", "optionId": opt_id}
        else:
            if any(str(o.get("kind") or "").lower().startswith("reject") for o in options):
                opt_id = self._pick_permission_option_id(options, approve=False)
                outcome_payload = {"outcome": "selected", "optionId": opt_id}
            else:
                outcome_payload = {"outcome": "cancelled"}

        await self._send_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {"outcome": outcome_payload},
            }
        )
        return ApprovalAck(accepted=True, approval_id=approval_id)

    async def cancel_task(self, task_id: str) -> CancelAck:
        await self._cancel_pending_permissions()
        if self._acp_session_id and self._proc is not None and self._proc.returncode is None:
            with contextlib.suppress(Exception):
                await self._send_jsonrpc(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/cancel",
                        "params": {"sessionId": self._acp_session_id},
                    }
                )
        return await super().cancel_task(task_id)

    async def close(self) -> None:
        await self._cancel_pending_permissions()
        await super().close()
        await self._terminate_acp_process()


__all__ = ["AcpLocalDriver"]
