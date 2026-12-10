"""五大纯离线云端仿真测试桩控制器（S1–S5）。

全部仿真桩均运行于本地回环地址 `127.0.0.1` 的随机空闲端口或隔离临时目录
`AF_UNIX` 套接字上，支持独立异步启停、全量交互轨迹记录与可编程故障注入，
不依赖外网，且严禁导入任何被测中枢或适配器私有模块。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import socket
import tempfile
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse


class _NoSignalUvicornServer(uvicorn.Server):
    """嵌入式 Uvicorn 服务器，跳过信号处理器安装以支持同进程多实例并发。"""

    def install_signal_handlers(self) -> None:
        return None


class _BaseLoopbackHttpSimulator:
    """基于 FastAPI 与 Uvicorn 的本地回环随机端口仿真服务基类。"""

    def __init__(self) -> None:
        self._app = FastAPI()
        self._sock: socket.socket | None = None
        self._server: _NoSignalUvicornServer | None = None
        self._serve_task: asyncio.Task[None] | None = None
        self.host: str = "127.0.0.1"
        self.port: int = 0

    @property
    def base_url(self) -> str:
        """返回当前仿真桩的本地回环基础地址。"""
        if self.port <= 0:
            raise RuntimeError("仿真桩尚未启动，无法获取端口地址")
        return f"http://{self.host}:{self.port}"

    @property
    def ws_base_url(self) -> str:
        """返回当前仿真桩的本地回环 WebSocket 基础地址。"""
        if self.port <= 0:
            raise RuntimeError("仿真桩尚未启动，无法获取 WebSocket 地址")
        return f"ws://{self.host}:{self.port}"

    async def start(self) -> None:
        """绑定本地随机空闲端口并启动异步 HTTP/WebSocket 服务。"""
        if self._serve_task is not None and not self._serve_task.done():
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, 0))
        sock.listen(128)
        sock.setblocking(False)
        self._sock = sock
        self.port = int(sock.getsockname()[1])

        config = uvicorn.Config(
            self._app,
            host=self.host,
            port=self.port,
            log_level="error",
            lifespan="off",
        )
        server = _NoSignalUvicornServer(config)
        self._server = server
        self._serve_task = asyncio.create_task(server.serve(sockets=[sock]))
        while not server.started:
            if self._serve_task.done():
                exc = self._serve_task.exception()
                raise RuntimeError(f"仿真桩启动失败: {exc}")
            await asyncio.sleep(0.01)

    async def stop(self) -> None:
        """优雅关闭仿真服务并释放底层套接字。"""
        if self._server is not None:
            self._server.should_exit = True
        if self._serve_task is not None:
            try:
                await asyncio.wait_for(self._serve_task, timeout=5.0)
            except TimeoutError:
                self._serve_task.cancel()
                try:
                    await self._serve_task
                except asyncio.CancelledError:
                    pass
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        self._sock = None
        self._server = None
        self._serve_task = None
        self.port = 0

    async def __aenter__(self) -> _BaseLoopbackHttpSimulator:
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.stop()


# ==============================================================================
# S1：Grok / Standard Webhooks 仿真测试桩
# ==============================================================================


@dataclass
class GrokFaultConfig:
    """S1 Grok 仿真桩可编程故障与响应配置。"""

    status_code: int = 200
    delay_s: float = 0.0
    oversized_bytes: int = 0
    verify_inbound_signature: bool = True
    tolerance_seconds: int = 300
    response_body: dict[str, Any] | None = None
    mcp_target_url: str | None = None
    mcp_bearer_token: str | None = None
    mcp_auto_actions: list[dict[str, Any]] = field(default_factory=list)
    allow_mcp_replay: bool = False


class GrokWebhookSimulator(_BaseLoopbackHttpSimulator):
    """S1：模拟 xAI Grok Bot 与 Standard Webhooks 入站/出站及 MCP 反控轨迹记录。"""

    def __init__(
        self,
        *,
        primary_secret: str | None = None,
        secondary_secret: str | None = None,
    ) -> None:
        super().__init__()
        raw_primary = base64.b64encode(b"botbod-e2e-grok-primary-secret-32b").decode("ascii")
        raw_secondary = base64.b64encode(b"botbod-e2e-grok-rotate-secret-32b").decode("ascii")
        self.primary_secret: str = primary_secret or f"whsec_{raw_primary}"
        self.secondary_secret: str = secondary_secret or f"whsec_{raw_secondary}"
        self.fault = GrokFaultConfig()
        self.received_requests: list[dict[str, Any]] = []
        self.mcp_traces: list[dict[str, Any]] = []
        self.seen_webhook_ids: dict[str, float] = {}
        self._state_lock = asyncio.Lock()
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._register_routes()

    @property
    def webhook_url(self) -> str:
        """返回 S1 接收出站 Webhook 请求的完整地址。"""
        return f"{self.base_url}/webhook"

    def reset(self) -> None:
        """清空轨迹记录与故障配置。"""
        self.fault = GrokFaultConfig()
        self.received_requests.clear()
        self.mcp_traces.clear()
        self.seen_webhook_ids.clear()

    async def stop(self) -> None:
        """取消并清理后台异步任务后优雅关闭仿真服务。"""
        pending = [task for task in self._bg_tasks if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._bg_tasks.clear()
        await super().stop()

    def configure_fault(
        self,
        *,
        status_code: int = 200,
        delay_s: float = 0.0,
        oversized_bytes: int = 0,
        verify_inbound_signature: bool = True,
        tolerance_seconds: int = 300,
        response_body: dict[str, Any] | None = None,
    ) -> None:
        """配置 S1 出站响应故障注入参数。"""
        self.fault.status_code = status_code
        self.fault.delay_s = delay_s
        self.fault.oversized_bytes = oversized_bytes
        self.fault.verify_inbound_signature = verify_inbound_signature
        self.fault.tolerance_seconds = tolerance_seconds
        self.fault.response_body = response_body

    def configure_mcp_hook(
        self,
        *,
        mcp_url: str,
        bearer_token: str,
        actions: list[dict[str, Any]],
    ) -> None:
        """配置 S1 收到 Webhook 后异步联动调用中枢远端 MCP 的动作列表。"""
        self.fault.mcp_target_url = mcp_url
        self.fault.mcp_bearer_token = bearer_token
        self.fault.mcp_auto_actions = list(actions)

    @staticmethod
    def _decode_secret(secret: str) -> bytes:
        token = secret[6:] if secret.startswith("whsec_") else secret
        padded = token + "=" * (-len(token) % 4)
        return base64.b64decode(padded)

    def sign_payload(
        self,
        body: bytes | str,
        *,
        webhook_id: str | None = None,
        timestamp: int | None = None,
        use_secondary_secret: bool = False,
        dual_signature: bool = False,
        bad_signature: bool = False,
    ) -> dict[str, str]:
        """构造符合 Standard Webhooks 规范的三项签名请求头。"""
        raw = body.encode("utf-8") if isinstance(body, str) else body
        msg_id = webhook_id or f"msg_{uuid.uuid4().hex}"
        ts = int(time.time()) if timestamp is None else int(timestamp)
        signed_content = f"{msg_id}.{ts}.".encode() + raw

        if bad_signature:
            sig_header = "v1," + base64.b64encode(b"invalid-signature-bytes-00000000").decode(
                "ascii"
            )
        else:
            secrets_to_sign: list[str] = []
            if dual_signature:
                secrets_to_sign = [self.primary_secret, self.secondary_secret]
            elif use_secondary_secret:
                secrets_to_sign = [self.secondary_secret]
            else:
                secrets_to_sign = [self.primary_secret]
            parts: list[str] = []
            for sec in secrets_to_sign:
                digest = hmac.new(self._decode_secret(sec), signed_content, hashlib.sha256).digest()
                parts.append("v1," + base64.b64encode(digest).decode("ascii"))
            sig_header = " ".join(parts)

        return {
            "webhook-id": msg_id,
            "webhook-timestamp": str(ts),
            "webhook-signature": sig_header,
            "content-type": "application/json",
        }

    def verify_request(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
        *,
        tolerance_seconds: int = 300,
    ) -> tuple[bool, str]:
        """校验 Standard Webhooks 请求头、时间戳窗口及双密钥签名。"""
        lowered = {k.lower(): v for k, v in headers.items()}
        msg_id = lowered.get("webhook-id", "").strip()
        ts_raw = lowered.get("webhook-timestamp", "").strip()
        sig_raw = lowered.get("webhook-signature", "").strip()
        if not msg_id or not ts_raw or not sig_raw:
            return False, "missing_headers"
        try:
            ts = int(ts_raw)
        except ValueError:
            return False, "invalid_timestamp"

        now = int(time.time())
        if abs(now - ts) > tolerance_seconds:
            return False, "timestamp_out_of_window"

        signed_content = f"{msg_id}.{ts}.".encode() + raw_body
        candidate_sigs: list[str] = []
        for token in sig_raw.split():
            if token.startswith("v1,"):
                candidate_sigs.append(token[3:])
        if not candidate_sigs:
            return False, "missing_v1_signature"

        for sec in (self.primary_secret, self.secondary_secret):
            expected = base64.b64encode(
                hmac.new(self._decode_secret(sec), signed_content, hashlib.sha256).digest()
            ).decode("ascii")
            for given in candidate_sigs:
                if hmac.compare_digest(expected, given):
                    return True, "ok"
        return False, "signature_mismatch"

    async def send_inbound_webhook(
        self,
        target_url: str,
        payload: dict[str, Any],
        *,
        webhook_id: str | None = None,
        timestamp_offset_s: int = 0,
        bad_signature: bool = False,
        use_secondary_secret: bool = False,
        dual_signature: bool = False,
        timeout_s: float = 10.0,
    ) -> httpx.Response:
        """作为云端回调发起方向目标中枢或适配器回调端点发送签名请求。"""
        body_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ts = int(time.time()) + timestamp_offset_s
        headers = self.sign_payload(
            body_bytes,
            webhook_id=webhook_id,
            timestamp=ts,
            use_secondary_secret=use_secondary_secret,
            dual_signature=dual_signature,
            bad_signature=bad_signature,
        )
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            return await client.post(target_url, content=body_bytes, headers=headers)

    @staticmethod
    def _parse_mcp_response(resp: httpx.Response) -> Any:
        """兼容解析 MCP Streamable HTTP 返回的 JSON 或 SSE 事件流响应。"""
        if not resp.content:
            return None
        content_type = resp.headers.get("content-type", "").lower()
        text = resp.text.strip()
        if "text/event-stream" in content_type or text.startswith(("event:", "data:")):
            parsed_items: list[Any] = []
            data_lines: list[str] = []
            for raw_line in text.splitlines():
                line = raw_line.rstrip("\r")
                if not line:
                    if data_lines:
                        payload_str = "\n".join(data_lines)
                        data_lines.clear()
                        try:
                            parsed_items.append(json.loads(payload_str))
                        except ValueError:
                            parsed_items.append({"raw": payload_str})
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
            if data_lines:
                payload_str = "\n".join(data_lines)
                try:
                    parsed_items.append(json.loads(payload_str))
                except ValueError:
                    parsed_items.append({"raw": payload_str})
            if len(parsed_items) == 1:
                return parsed_items[0]
            if parsed_items:
                return parsed_items
        try:
            return resp.json()
        except ValueError:
            return {"raw": text}

    @staticmethod
    def _extract_jsonrpc_error(resp_data: Any) -> Any | None:
        """从解析后的 JSON-RPC 响应或响应列表中提取非空 error 字段。"""
        if isinstance(resp_data, dict) and resp_data.get("error") is not None:
            return resp_data["error"]
        if isinstance(resp_data, list):
            for item in resp_data:
                if isinstance(item, dict) and item.get("error") is not None:
                    return item["error"]
        return None

    async def _append_mcp_trace(self, trace: dict[str, Any]) -> None:
        async with self._state_lock:
            self.mcp_traces.append(trace)

    async def _run_mcp_hook_safe(self, trigger_payload: dict[str, Any]) -> None:
        """安全包装 _run_mcp_hook，异常记录进 mcp_traces 避免任务未检索异常。"""
        try:
            await self._run_mcp_hook(trigger_payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            trigger_turn_id = (
                trigger_payload.get("turn_id")
                if isinstance(trigger_payload, dict)
                else None
            )
            await self._append_mcp_trace(
                {
                    "trigger_turn_id": trigger_turn_id,
                    "stage": "mcp_hook_error",
                    "tool": None,
                    "status_code": 0,
                    "error": str(exc),
                    "response": {"error": str(exc)},
                    "ts": time.time(),
                }
            )

    async def _run_mcp_hook(self, trigger_payload: dict[str, Any]) -> None:
        if not self.fault.mcp_target_url or not self.fault.mcp_auto_actions:
            return
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.fault.mcp_bearer_token:
            headers["Authorization"] = f"Bearer {self.fault.mcp_bearer_token}"
        async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
            # 先按 Streamable HTTP 规范执行 initialize 握手并换取 Mcp-Session-Id
            init_body = {
                "jsonrpc": "2.0",
                "id": "s1-mcp-init",
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "botbod-grok-stub", "version": "1.0.0"},
                },
            }
            trigger_turn_id = trigger_payload.get("turn_id")
            try:
                init_resp = await client.post(
                    self.fault.mcp_target_url,
                    json=init_body,
                    headers=headers,
                )
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc)
                await self._append_mcp_trace(
                    {
                        "trigger_turn_id": trigger_turn_id,
                        "stage": "initialize",
                        "tool": None,
                        "status_code": 0,
                        "error": err_msg,
                        "init_error": err_msg,
                        "response": {"error": err_msg},
                        "ts": time.time(),
                    }
                )
                return

            init_resp_data = self._parse_mcp_response(init_resp)
            if init_resp.status_code >= 400:
                err_msg = f"initialize_http_{init_resp.status_code}"
                await self._append_mcp_trace(
                    {
                        "trigger_turn_id": trigger_turn_id,
                        "stage": "initialize",
                        "tool": None,
                        "status_code": init_resp.status_code,
                        "error": err_msg,
                        "init_error": err_msg,
                        "response": init_resp_data,
                        "ts": time.time(),
                    }
                )
                return

            init_rpc_err = self._extract_jsonrpc_error(init_resp_data)
            if init_rpc_err is not None:
                err_msg = f"initialize_jsonrpc_error:{init_rpc_err}"
                await self._append_mcp_trace(
                    {
                        "trigger_turn_id": trigger_turn_id,
                        "stage": "initialize",
                        "tool": None,
                        "status_code": init_resp.status_code,
                        "error": err_msg,
                        "init_error": err_msg,
                        "response": init_resp_data,
                        "ts": time.time(),
                    }
                )
                return

            session_id = (init_resp.headers.get("mcp-session-id") or "").strip()
            if not session_id:
                err_msg = "missing_mcp_session_id"
                await self._append_mcp_trace(
                    {
                        "trigger_turn_id": trigger_turn_id,
                        "stage": "initialize",
                        "tool": None,
                        "status_code": init_resp.status_code,
                        "error": err_msg,
                        "init_error": err_msg,
                        "response": init_resp_data,
                        "ts": time.time(),
                    }
                )
                return

            headers["Mcp-Session-Id"] = session_id
            try:
                notif_resp = await client.post(
                    self.fault.mcp_target_url,
                    json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                    headers=headers,
                )
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc)
                await self._append_mcp_trace(
                    {
                        "trigger_turn_id": trigger_turn_id,
                        "stage": "notifications/initialized",
                        "tool": None,
                        "status_code": 0,
                        "error": err_msg,
                        "init_error": err_msg,
                        "response": {"error": err_msg},
                        "ts": time.time(),
                    }
                )
                return

            notif_resp_data = self._parse_mcp_response(notif_resp)
            if notif_resp.status_code >= 400:
                err_msg = f"notifications_initialized_http_{notif_resp.status_code}"
                await self._append_mcp_trace(
                    {
                        "trigger_turn_id": trigger_turn_id,
                        "stage": "notifications/initialized",
                        "tool": None,
                        "status_code": notif_resp.status_code,
                        "error": err_msg,
                        "init_error": err_msg,
                        "response": notif_resp_data,
                        "ts": time.time(),
                    }
                )
                return

            notif_rpc_err = self._extract_jsonrpc_error(notif_resp_data)
            if notif_rpc_err is not None:
                err_msg = f"notifications_initialized_jsonrpc_error:{notif_rpc_err}"
                await self._append_mcp_trace(
                    {
                        "trigger_turn_id": trigger_turn_id,
                        "stage": "notifications/initialized",
                        "tool": None,
                        "status_code": notif_resp.status_code,
                        "error": err_msg,
                        "init_error": err_msg,
                        "response": notif_resp_data,
                        "ts": time.time(),
                    }
                )
                return

            for idx, action in enumerate(self.fault.mcp_auto_actions, start=1):
                rpc_body = {
                    "jsonrpc": "2.0",
                    "id": f"s1-mcp-{idx}",
                    "method": "tools/call",
                    "params": {
                        "name": action["name"],
                        "arguments": action.get("arguments", {}),
                    },
                }
                status = 0
                resp_data: Any = None
                try:
                    resp = await client.post(
                        self.fault.mcp_target_url,
                        json=rpc_body,
                        headers=headers,
                    )
                    status = resp.status_code
                    resp_data = self._parse_mcp_response(resp)
                except Exception as exc:  # noqa: BLE001
                    resp_data = {"error": str(exc)}
                await self._append_mcp_trace(
                    {
                        "trigger_turn_id": trigger_turn_id,
                        "stage": "tools/call",
                        "tool": action["name"],
                        "arguments": action.get("arguments", {}),
                        "status_code": status,
                        "response": resp_data,
                        "ts": time.time(),
                    }
                )

    def _register_routes(self) -> None:
        @self._app.post("/webhook")
        @self._app.post("/v1/grok/webhook")
        async def handle_outbound_webhook(request: Request) -> Any:
            raw_body = await request.body()
            verified, reason = self.verify_request(
                request.headers,
                raw_body,
                tolerance_seconds=self.fault.tolerance_seconds,
            )
            msg_id = request.headers.get("webhook-id", "")
            is_replay = False
            now = time.time()

            parsed_json: Any = None
            try:
                parsed_json = json.loads(raw_body.decode("utf-8"))
            except Exception:  # noqa: BLE001
                parsed_json = None

            async with self._state_lock:
                if msg_id:
                    prev_ts = self.seen_webhook_ids.get(msg_id)
                    if prev_ts is not None and (now - prev_ts) <= self.fault.tolerance_seconds:
                        is_replay = True
                    else:
                        self.seen_webhook_ids[msg_id] = now

                record = {
                    "headers": dict(request.headers),
                    "raw_body": raw_body.decode("utf-8", errors="replace"),
                    "json": parsed_json,
                    "verified": verified,
                    "verify_reason": reason,
                    "is_replay": is_replay,
                    "received_at": now,
                }
                self.received_requests.append(record)

            if self.fault.delay_s > 0:
                await asyncio.sleep(self.fault.delay_s)

            if self.fault.oversized_bytes > 0:
                return PlainTextResponse(
                    "X" * self.fault.oversized_bytes,
                    status_code=self.fault.status_code if self.fault.status_code >= 400 else 502,
                )

            if self.fault.verify_inbound_signature and not verified:
                return JSONResponse({"ok": False, "error": reason}, status_code=401)

            if self.fault.status_code != 200:
                body = self.fault.response_body or {
                    "ok": False,
                    "error": f"injected_http_{self.fault.status_code}",
                }
                return JSONResponse(body, status_code=self.fault.status_code)

            if (
                isinstance(parsed_json, dict)
                and self.fault.mcp_auto_actions
                and (not is_replay or self.fault.allow_mcp_replay)
            ):
                task = asyncio.create_task(self._run_mcp_hook_safe(parsed_json))
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)

            return JSONResponse(
                self.fault.response_body
                or {
                    "ok": True,
                    "accepted": True,
                    "webhook_id": msg_id,
                    "replay": is_replay,
                },
                status_code=200,
            )

        @self._app.post("/mcp-trace")
        async def record_mcp_trace(request: Request) -> JSONResponse:
            data = await request.json()
            async with self._state_lock:
                self.mcp_traces.append(data)
                count = len(self.mcp_traces)
            return JSONResponse({"ok": True, "count": count})


# ==============================================================================
# S2：本地伴侣 Unix 域套接字守护进程仿真桩
# ==============================================================================


class LocalCompanionSocketSimulator:
    """S2：模拟 BotBod 自主本地伴侣 Unix 域套接字守护进程。"""

    def __init__(
        self,
        socket_path: str | Path,
        *,
        companion_name: str = "BotBod Companion Local",
    ) -> None:
        raw_path = Path(socket_path)
        self.requested_socket_path = raw_path
        self.socket_path = self._ensure_short_unix_path(raw_path)
        self.companion_name = companion_name
        self._server: asyncio.AbstractServer | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._subscribers: set[asyncio.StreamWriter] = set()
        self.received_messages: list[dict[str, Any]] = []
        self.outbound_block_events: list[dict[str, Any]] = []
        self._next_reply_text: str = "已由本地伴侣服务处理完成。"
        self._inject_error_on_chat: str | None = None

    @staticmethod
    def _ensure_short_unix_path(raw_path: Path) -> Path:
        """兼容 macOS AF_UNIX 104 字节路径上限：超限时映射为受控短路径并在 stop 时清理。"""
        if len(os.fsencode(str(raw_path))) <= 95:
            return raw_path
        short_name = f"bb_lc_{uuid.uuid4().hex[:8]}.sock"
        scratch_root = Path.home() / ".gemini" / "antigravity" / "scratch" / "teamwork_tmp"
        if scratch_root.parent.exists():
            candidate = scratch_root / short_name
            if len(os.fsencode(str(candidate))) <= 95:
                return candidate
        return Path(tempfile.gettempdir()) / short_name

    def reset(self) -> None:
        """清空状态记录与注入故障。"""
        self.received_messages.clear()
        self.outbound_block_events.clear()
        self._next_reply_text = "已由本地伴侣服务处理完成。"
        self._inject_error_on_chat = None

    def set_next_reply(self, reply_text: str) -> None:
        """设置下一次伴侣对话响应文本。"""
        self._next_reply_text = reply_text

    def configure_chat_error(self, error_message: str | None) -> None:
        """设置聊天或订阅阶段主动触发的错误事件。"""
        self._inject_error_on_chat = error_message

    def set_permissions(self, mode: int) -> None:
        """动态调整本地套接字文件权限（如 0o000 模拟权限拒绝）。"""
        if self.socket_path.exists():
            os.chmod(self.socket_path, mode)

    def record_blocked_outbound(self, target_host: str, reason: str) -> None:
        """记录外连阻断审计事件供验证使用。"""
        self.outbound_block_events.append(
            {"target_host": target_host, "reason": reason, "ts": time.time()}
        )

    async def start(self) -> None:
        """启动 Unix 域套接字监听服务。"""
        if self._server is not None:
            return
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists():
            self.socket_path.unlink()
        self._server = await asyncio.start_unix_server(
            self._handle_client,
            path=str(self.socket_path),
        )
        os.chmod(self.socket_path, 0o660)

    async def stop(self) -> None:
        """断开全部连接、关闭套接字服务并移除临时套接字文件。"""
        await self.disconnect_all()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        if self.socket_path.exists():
            try:
                self.socket_path.unlink()
            except OSError:
                pass

    async def disconnect_all(self) -> None:
        """主动断开全部活跃的套接字客户端。"""
        writers = list(self._writers)
        self._writers.clear()
        self._subscribers.clear()
        for writer in writers:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

    async def push_chat_event(self, payload: dict[str, Any]) -> None:
        """向全部已订阅 `subscribe_chat` 的客户端下推 NDJSON 事件。"""
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        dead: list[asyncio.StreamWriter] = []
        for writer in list(self._subscribers):
            try:
                writer.write(line)
                await writer.drain()
            except Exception:  # noqa: BLE001
                dead.append(writer)
        for writer in dead:
            self._subscribers.discard(writer)
            self._writers.discard(writer)

    async def inject_stream_error(
        self,
        message: str = "companion stream aborted",
        *,
        close_after: bool = True,
    ) -> None:
        """向订阅客户端推送 error 事件并可选主动断开套接字。"""
        await self.push_chat_event({"type": "error", "message": message})
        if close_after:
            await self.disconnect_all()

    async def _send_line(self, writer: asyncio.StreamWriter, payload: dict[str, Any]) -> None:
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        writer.write(line)
        await writer.drain()

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self._writers.add(writer)
        try:
            while True:
                raw_line = await reader.readline()
                if not raw_line:
                    break
                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    req = json.loads(text)
                except json.JSONDecodeError:
                    await self._send_line(writer, {"type": "error", "message": "invalid_json"})
                    continue

                self.received_messages.append(req)
                op = req.get("op")
                if op == "companion_info":
                    await self._send_line(
                        writer,
                        {
                            "ok": True,
                            "op": "companion_info",
                            "companion_name": self.companion_name,
                        },
                    )
                elif op == "heartbeat":
                    if writer in self._subscribers:
                        await self._send_line(writer, {"type": "pong"})
                    else:
                        await self._send_line(writer, {"ok": True, "op": "heartbeat"})
                elif op == "subscribe_chat":
                    self._subscribers.add(writer)
                    await self._send_line(
                        writer,
                        {"type": "ready", "companion_name": self.companion_name},
                    )
                    if self._inject_error_on_chat:
                        await self._send_line(
                            writer,
                            {"type": "error", "message": self._inject_error_on_chat},
                        )
                        break
                elif "message" in req:
                    if self._inject_error_on_chat:
                        await self._send_line(
                            writer,
                            {"ok": False, "error": self._inject_error_on_chat},
                        )
                        continue
                    session_id = str(req.get("session_id", "default"))
                    reply_event = {
                        "type": "chat_event",
                        "session_id": session_id,
                        "text": self._next_reply_text,
                        "has_image": bool(req.get("image")),
                        "wait": bool(req.get("wait", True)),
                    }
                    await self._send_line(
                        writer,
                        {
                            "ok": True,
                            "session_id": session_id,
                            "reply": self._next_reply_text,
                        },
                    )
                    await self.push_chat_event(reply_event)
                else:
                    await self._send_line(writer, {"ok": True, "echo": req})
        except Exception:  # noqa: BLE001
            pass
        finally:
            self._subscribers.discard(writer)
            self._writers.discard(writer)
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    async def __aenter__(self) -> LocalCompanionSocketSimulator:
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.stop()


# ==============================================================================
# S3：OpenAI Dots（Slack 频道桥）仿真测试桩
# ==============================================================================


class SlackDotsSimulator(_BaseLoopbackHttpSimulator):
    """S3：模拟 Slack Events API 入站推送与 Web API / 交互回调出站接收。"""

    def __init__(
        self,
        *,
        bot_token: str = "xoxb-e2e-test-bot-token",
        signing_secret: str = "e2e-slack-signing-secret-0123456789",
    ) -> None:
        super().__init__()
        self.bot_token = bot_token
        self.signing_secret = signing_secret
        self.posted_messages: list[dict[str, Any]] = []
        self.interactive_callbacks: list[dict[str, Any]] = []
        self.threads: dict[str, list[dict[str, Any]]] = {}
        self.fault_status_code: int = 200
        self.fault_retry_after: int | None = None
        self.fault_slack_error: str | None = None
        self.fault_delay_s: float = 0.0
        self._register_routes()

    def reset(self) -> None:
        """清空发送轨迹与注入故障。"""
        self.posted_messages.clear()
        self.interactive_callbacks.clear()
        self.threads.clear()
        self.fault_status_code = 200
        self.fault_retry_after = None
        self.fault_slack_error = None
        self.fault_delay_s = 0.0

    def configure_fault(
        self,
        *,
        status_code: int = 200,
        retry_after: int | None = None,
        slack_error: str | None = None,
        delay_s: float = 0.0,
    ) -> None:
        """配置 S3 Slack Web API 故障注入（支持 401/429/504 与 invalid_auth）。"""
        self.fault_status_code = status_code
        self.fault_retry_after = retry_after
        self.fault_slack_error = slack_error
        self.fault_delay_s = delay_s

    def compute_slack_signature(self, timestamp: int, raw_body: bytes) -> str:
        """按照 Slack Signing Secret v0 规范计算 HMAC-SHA256 签名。"""
        basestring = f"v0:{timestamp}:".encode() + raw_body
        digest = hmac.new(
            self.signing_secret.encode("utf-8"),
            basestring,
            hashlib.sha256,
        ).hexdigest()
        return f"v0={digest}"

    async def send_slack_event(
        self,
        target_url: str,
        payload: dict[str, Any],
        *,
        timestamp: int | None = None,
        bad_signature: bool = False,
        timeout_s: float = 10.0,
    ) -> httpx.Response:
        """向适配器入站端点发送带签名头的 Slack Events API 回调请求。"""
        ts = int(time.time()) if timestamp is None else int(timestamp)
        raw_body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        signature = (
            "v0=" + ("0" * 64)
            if bad_signature
            else self.compute_slack_signature(ts, raw_body)
        )
        headers = {
            "X-Slack-Request-Timestamp": str(ts),
            "X-Slack-Signature": signature,
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            return await client.post(target_url, content=raw_body, headers=headers)

    def _register_routes(self) -> None:
        @self._app.post("/api/chat.postMessage")
        async def chat_post_message(request: Request) -> JSONResponse:
            if self.fault_delay_s > 0:
                await asyncio.sleep(self.fault_delay_s)

            if self.fault_status_code != 200:
                headers = {}
                if self.fault_retry_after is not None:
                    headers["Retry-After"] = str(self.fault_retry_after)
                return JSONResponse(
                    {"ok": False, "error": self.fault_slack_error or "http_error"},
                    status_code=self.fault_status_code,
                    headers=headers,
                )

            if self.fault_slack_error:
                return JSONResponse(
                    {"ok": False, "error": self.fault_slack_error},
                    status_code=200,
                )

            auth = request.headers.get("authorization", "")
            if auth != f"Bearer {self.bot_token}":
                return JSONResponse({"ok": False, "error": "invalid_auth"}, status_code=401)

            body = await request.json()
            channel = str(body.get("channel", "C000000"))
            ts = f"{int(time.time())}.{len(self.posted_messages) + 1:06d}"
            thread_ts = str(body.get("thread_ts") or ts)
            record = {
                "channel": channel,
                "text": body.get("text", ""),
                "blocks": body.get("blocks"),
                "thread_ts": thread_ts,
                "ts": ts,
            }
            self.posted_messages.append(record)
            self.threads.setdefault(thread_ts, []).append(record)
            return JSONResponse(
                {
                    "ok": True,
                    "channel": channel,
                    "ts": ts,
                    "message": record,
                }
            )

        @self._app.api_route("/api/conversations.replies", methods=["GET", "POST"])
        async def conversations_replies(request: Request) -> JSONResponse:
            if request.method == "GET":
                thread_ts = request.query_params.get("ts", "")
            else:
                body = await request.json()
                thread_ts = str(body.get("ts", ""))
            return JSONResponse(
                {
                    "ok": True,
                    "messages": self.threads.get(thread_ts, []),
                    "has_more": False,
                }
            )

        @self._app.post("/interactive")
        async def interactive_callback(request: Request) -> JSONResponse:
            raw = await request.body()
            try:
                data = json.loads(raw.decode("utf-8"))
            except Exception:  # noqa: BLE001
                data = {"raw": raw.decode("utf-8", errors="replace")}
            self.interactive_callbacks.append(data)
            return JSONResponse({"ok": True})


# ==============================================================================
# S4：字节小豆（飞书 / 钉钉开放平台桥）仿真测试桩
# ==============================================================================


class FeishuDingtalkSimulator(_BaseLoopbackHttpSimulator):
    """S4：模拟飞书与钉钉开放平台令牌签发、消息卡片发送及签名事件回调。"""

    def __init__(
        self,
        *,
        app_id: str = "cli_e2e_xiaodou",
        app_secret: str = "sec_e2e_xiaodou_secret",
        verify_token: str = "verify_e2e_xiaodou_token",
    ) -> None:
        super().__init__()
        self.app_id = app_id
        self.app_secret = app_secret
        self.verify_token = verify_token
        self.current_token = "t-e2e-initial-access-token"
        self.token_issue_count = 0
        self.api_calls: list[dict[str, Any]] = []
        self.sent_messages: list[dict[str, Any]] = []
        self.card_acks: list[dict[str, Any]] = []
        self.expire_next_message_call: bool = False
        self.fail_token_refresh: bool = False
        self.fault_status_code: int = 200
        self._register_routes()

    def reset(self) -> None:
        """重置令牌状态、调用轨迹与注入故障。"""
        self.current_token = "t-e2e-initial-access-token"
        self.token_issue_count = 0
        self.api_calls.clear()
        self.sent_messages.clear()
        self.card_acks.clear()
        self.expire_next_message_call = False
        self.fail_token_refresh = False
        self.fault_status_code = 200

    def configure_fault(
        self,
        *,
        status_code: int = 200,
        expire_next_message_call: bool = False,
        fail_token_refresh: bool = False,
    ) -> None:
        """配置飞书/钉钉令牌过期、刷新失败与 HTTP 错误故障注入。"""
        self.fault_status_code = status_code
        self.expire_next_message_call = expire_next_message_call
        self.fail_token_refresh = fail_token_refresh

    @staticmethod
    def compute_feishu_signature(timestamp: str, nonce: str, encrypt_key: str, body: bytes) -> str:
        """计算飞书开放平台事件回调 SHA256 签名。"""
        material = f"{timestamp}{nonce}{encrypt_key}".encode() + body
        return hashlib.sha256(material).hexdigest()

    async def send_platform_event(
        self,
        target_url: str,
        payload: dict[str, Any],
        *,
        bad_token: bool = False,
        encrypt_key: str | None = None,
        timeout_s: float = 10.0,
    ) -> httpx.Response:
        """向适配器或中枢回调口推送开放平台事件（支持挑战验证、事件与签名头）。"""
        body_dict = dict(payload)
        if "token" not in body_dict and "header" not in body_dict:
            body_dict["token"] = "wrong-verify-token" if bad_token else self.verify_token
        elif bad_token and "token" in body_dict:
            body_dict["token"] = "wrong-verify-token"

        raw_body = json.dumps(body_dict, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if encrypt_key is not None:
            ts = str(int(time.time()))
            nonce = uuid.uuid4().hex[:12]
            headers["X-Lark-Request-Timestamp"] = ts
            headers["X-Lark-Request-Nonce"] = nonce
            headers["X-Lark-Signature"] = self.compute_feishu_signature(
                ts, nonce, encrypt_key, raw_body
            )
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            return await client.post(target_url, content=raw_body, headers=headers)

    def _register_routes(self) -> None:
        @self._app.post("/open-apis/auth/v3/tenant_access_token/internal")
        @self._app.post("/v1.0/oauth2/accessToken")
        async def issue_access_token(request: Request) -> JSONResponse:
            body = await request.json()
            self.api_calls.append({"path": request.url.path, "body": body, "ts": time.time()})
            if self.fail_token_refresh:
                return JSONResponse(
                    {"code": 10003, "msg": "invalid app secret"},
                    status_code=401,
                )
            self.token_issue_count += 1
            self.current_token = f"t-e2e-token-{self.token_issue_count}"
            return JSONResponse(
                {
                    "code": 0,
                    "msg": "ok",
                    "tenant_access_token": self.current_token,
                    "accessToken": self.current_token,
                    "expire": 7200,
                    "expireIn": 7200,
                }
            )

        @self._app.post("/open-apis/im/v1/messages")
        @self._app.post("/v1.0/robot/groupMessages/send")
        @self._app.post("/v1.0/robot/oToMessages/batchSend")
        @self._app.post("/robot/send")
        async def send_im_message(request: Request) -> JSONResponse:
            body = await request.json()
            self.api_calls.append({"path": request.url.path, "body": body, "ts": time.time()})
            if self.fault_status_code != 200:
                return JSONResponse(
                    {"code": self.fault_status_code, "msg": "injected_error"},
                    status_code=self.fault_status_code,
                )
            if self.expire_next_message_call:
                self.expire_next_message_call = False
                return JSONResponse(
                    {"code": 99991663, "msg": "Invalid access token for authorization"},
                    status_code=401,
                )
            msg_id = f"om_{uuid.uuid4().hex[:16]}"
            record = {
                "message_id": msg_id,
                "path": request.url.path,
                "body": body,
                "ts": time.time(),
            }
            self.sent_messages.append(record)
            return JSONResponse(
                {
                    "code": 0,
                    "msg": "success",
                    "data": {"message_id": msg_id},
                }
            )

        @self._app.post("/callback/ack")
        async def record_callback_ack(request: Request) -> JSONResponse:
            data = await request.json()
            self.card_acks.append(data)
            return JSONResponse({"code": 0, "msg": "ok"})


# ==============================================================================
# S5：字节扣子（Coze）实时语音与对话流仿真测试桩
# ==============================================================================


class CozeStreamSimulator(_BaseLoopbackHttpSimulator):
    """S5：模拟 Coze SSE 对话流（含注释心跳、工具续接、断流注入）与实时语音 WebSocket。"""

    def __init__(self, *, access_token: str = "pat_e2e_coze_token") -> None:
        super().__init__()
        self.access_token = access_token
        self.chat_requests: list[dict[str, Any]] = []
        self.tool_submissions: list[dict[str, Any]] = []
        self.voice_frames_received: list[bytes] = []
        self.interrupted_count: int = 0
        self.fault_status_code: int = 200
        self.break_after_deltas: int | None = None
        self.include_ping_and_unknown_events: bool = True
        self.require_action_tool_name: str | None = None
        self.delta_chunks: list[str] = ["你好，", "这里是扣子", "实时流回复。"]
        self.delta_interval_s: float = 0.01
        self._register_routes()

    def reset(self) -> None:
        """重置对话/语音记录与故障注入配置。"""
        self.chat_requests.clear()
        self.tool_submissions.clear()
        self.voice_frames_received.clear()
        self.interrupted_count = 0
        self.fault_status_code = 200
        self.break_after_deltas = None
        self.include_ping_and_unknown_events = True
        self.require_action_tool_name = None
        self.delta_chunks = ["你好，", "这里是扣子", "实时流回复。"]
        self.delta_interval_s = 0.01

    def configure_fault(
        self,
        *,
        status_code: int = 200,
        break_after_deltas: int | None = None,
        include_ping_and_unknown_events: bool = True,
        require_action_tool_name: str | None = None,
        delta_chunks: list[str] | None = None,
        delta_interval_s: float = 0.01,
    ) -> None:
        """配置 Coze SSE 与实时流测试行为及故障注入参数。"""
        self.fault_status_code = status_code
        self.break_after_deltas = break_after_deltas
        self.include_ping_and_unknown_events = include_ping_and_unknown_events
        self.require_action_tool_name = require_action_tool_name
        if delta_chunks is not None:
            self.delta_chunks = list(delta_chunks)
        self.delta_interval_s = delta_interval_s

    @staticmethod
    def _sse_event(event_name: str, data: dict[str, Any]) -> bytes:
        payload = json.dumps(data, ensure_ascii=False)
        return f"event:{event_name}\ndata:{payload}\n\n".encode()

    def _register_routes(self) -> None:
        @self._app.post("/v3/chat")
        @self._app.post("/v1/conversation/chat")
        async def coze_sse_chat(request: Request) -> Any:
            auth = request.headers.get("authorization", "")
            if self.fault_status_code == 401 or auth != f"Bearer {self.access_token}":
                return JSONResponse({"code": 4100, "msg": "unauthorized"}, status_code=401)
            if self.fault_status_code != 200:
                return JSONResponse(
                    {"code": 5000, "msg": "injected_upstream_error"},
                    status_code=self.fault_status_code,
                )

            body = await request.json()
            self.chat_requests.append(body)
            session_id = str(body.get("session_id") or body.get("conversation_id") or "default")
            chat_id = f"chat_{uuid.uuid4().hex[:12]}"

            async def event_stream():
                yield self._sse_event(
                    "conversation.chat.created",
                    {"id": chat_id, "session_id": session_id, "status": "in_progress"},
                )
                if self.include_ping_and_unknown_events:
                    yield b": ping\n\n"
                    yield self._sse_event(
                        "conversation.future.beta",
                        {"id": chat_id, "session_id": session_id, "note": "future_ext"},
                    )

                if self.require_action_tool_name:
                    yield self._sse_event(
                        "conversation.chat.requires_action",
                        {
                            "id": chat_id,
                            "session_id": session_id,
                            "required_action": {
                                "type": "submit_tool_outputs",
                                "tool_calls": [
                                    {
                                        "id": f"call_{uuid.uuid4().hex[:8]}",
                                        "function": {
                                            "name": self.require_action_tool_name,
                                            "arguments": "{}",
                                        },
                                    }
                                ],
                            },
                        },
                    )
                    return

                full_parts: list[str] = []
                for idx, chunk in enumerate(self.delta_chunks, start=1):
                    await asyncio.sleep(self.delta_interval_s)
                    text_part = (
                        f"[{session_id}] {chunk}"
                        if idx == 1 and body.get("echo_session")
                        else chunk
                    )
                    full_parts.append(text_part)
                    yield self._sse_event(
                        "conversation.message.delta",
                        {
                            "id": f"msg_{idx}",
                            "chat_id": chat_id,
                            "session_id": session_id,
                            "role": "assistant",
                            "type": "answer",
                            "content": text_part,
                        },
                    )
                    if self.break_after_deltas is not None and idx >= self.break_after_deltas:
                        raise ConnectionResetError("injected_sse_disconnect")

                yield self._sse_event(
                    "conversation.message.completed",
                    {
                        "id": f"msg_{len(self.delta_chunks)}",
                        "chat_id": chat_id,
                        "session_id": session_id,
                        "role": "assistant",
                        "type": "answer",
                        "content": "".join(full_parts),
                    },
                )
                yield self._sse_event(
                    "conversation.chat.completed",
                    {"id": chat_id, "session_id": session_id, "status": "completed"},
                )
                yield b"event:done\ndata:\"[DONE]\"\n\n"

            return StreamingResponse(event_stream(), media_type="text/event-stream")

        @self._app.post("/v3/chat/submit_tool_outputs")
        async def submit_tool_outputs(request: Request) -> StreamingResponse:
            body = await request.json()
            self.tool_submissions.append(body)
            chat_id = str(body.get("chat_id", "chat_resumed"))

            async def resumed_stream():
                yield self._sse_event(
                    "conversation.message.delta",
                    {
                        "id": "msg_resumed",
                        "chat_id": chat_id,
                        "role": "assistant",
                        "type": "answer",
                        "content": "工具执行完毕，继续为您播报结果。",
                    },
                )
                yield self._sse_event(
                    "conversation.chat.completed",
                    {"id": chat_id, "status": "completed"},
                )

            return StreamingResponse(resumed_stream(), media_type="text/event-stream")

        @self._app.websocket("/v1/audio/speech")
        @self._app.websocket("/v1/realtime")
        async def realtime_voice_ws(websocket: WebSocket) -> None:
            auth = websocket.headers.get("authorization", "")
            if auth != f"Bearer {self.access_token}":
                await websocket.close(code=4401)
                return
            await websocket.accept()
            outbound_queue: asyncio.Queue[bytes | dict[str, Any]] = asyncio.Queue()
            stop_flag = asyncio.Event()

            async def sender_loop() -> None:
                while not stop_flag.is_set():
                    try:
                        item = await asyncio.wait_for(outbound_queue.get(), timeout=0.05)
                    except TimeoutError:
                        continue
                    if isinstance(item, bytes):
                        await websocket.send_bytes(item)
                    else:
                        await websocket.send_json(item)

            sender_task = asyncio.create_task(sender_loop())
            try:
                while True:
                    msg = await websocket.receive()
                    if msg["type"] == "websocket.disconnect":
                        break
                    if msg.get("bytes") is not None:
                        data = msg["bytes"]
                        self.voice_frames_received.append(data)
                        # 下发多片模拟语音分片供打断清空测试验证
                        for seq in range(3):
                            await outbound_queue.put(
                                {
                                    "event_type": "response.audio.delta",
                                    "seq": seq,
                                    "chunk_b64": base64.b64encode(b"\x01\x02" * 160).decode(
                                        "ascii"
                                    ),
                                }
                            )
                    elif msg.get("text") is not None:
                        ctrl = json.loads(msg["text"])
                        ctrl_type = ctrl.get("type") or ctrl.get("event_type")
                        if ctrl_type in {"response.cancel", "interrupt", "abort"}:
                            self.interrupted_count += 1
                            while not outbound_queue.empty():
                                try:
                                    outbound_queue.get_nowait()
                                except asyncio.QueueEmpty:
                                    break
                            await websocket.send_json(
                                {
                                    "event_type": "response.interrupted",
                                    "cleared_queue": True,
                                }
                            )
                        else:
                            await websocket.send_json({"event_type": "ack", "echo": ctrl})
            except WebSocketDisconnect:
                pass
            finally:
                stop_flag.set()
                sender_task.cancel()
                try:
                    await sender_task
                except asyncio.CancelledError:
                    pass


# ==============================================================================
# 统一聚合控制器（方便夹具一次性启停 S1–S5）
# ==============================================================================


class CloudSimulatorCluster:
    """聚合管理 S1–S5 五大纯离线云端仿真测试桩。"""

    def __init__(self, tmp_dir: str | Path) -> None:
        self.tmp_dir = Path(tmp_dir)
        self.s1 = GrokWebhookSimulator()
        self.s2 = LocalCompanionSocketSimulator(self.tmp_dir / "local_companion.sock")
        self.s3 = SlackDotsSimulator()
        self.s4 = FeishuDingtalkSimulator()
        self.s5 = CozeStreamSimulator()

    async def start_all(self) -> None:
        """并行启动 S1–S5 全部仿真桩，任一失败时自动回滚关闭已启动实例。"""
        try:
            await asyncio.gather(
                self.s1.start(),
                self.s2.start(),
                self.s3.start(),
                self.s4.start(),
                self.s5.start(),
            )
        except Exception:
            await self.stop_all()
            raise

    async def stop_all(self) -> None:
        """并行优雅关闭 S1–S5 全部仿真桩。"""
        await asyncio.gather(
            self.s1.stop(),
            self.s2.stop(),
            self.s3.stop(),
            self.s4.stop(),
            self.s5.stop(),
        )

    async def __aenter__(self) -> CloudSimulatorCluster:
        await self.start_all()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.stop_all()
