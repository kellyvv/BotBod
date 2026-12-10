"""BotBod 远端物理 MCP 外层 ASGI 防护中间件（严格 401 -> 400 -> 404 -> 403 拦截链）。"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser, authorization_context
from mcp.server.streamable_http import MCP_SESSION_ID_HEADER
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from botbod_hub.mcp_server.auth import JwtTokenVerifier, extract_bot_id
from botbod_hub.mcp_server.events import (
    MCP_EVENT_METHODS,
    MCP_EVENTS_EXTENSION_ID,
    MCP_EVENTS_REQUIRED_SCOPE,
)
from botbod_hub.mcp_server.schemas import (
    DEVICE_TARGETED_TOOLS,
    OPTIONAL_NODE_TOOLS,
    TOOL_REQUIRED_SCOPE,
)
from botbod_hub.security.redaction import RedactingLogFilter

if TYPE_CHECKING:
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

    from botbod_hub.core.hub_core import HubCore

logger = logging.getLogger(__name__)
if not any(isinstance(f, RedactingLogFilter) for f in logger.filters):
    logger.addFilter(RedactingLogFilter())

_DEFAULT_MAX_BODY_BYTES = 4 * 1024 * 1024


def _get_header(scope: Scope, target_name: str) -> str | None:
    target_bytes = target_name.lower().encode("latin-1")
    for raw_k, raw_v in scope.get("headers", ()):
        if raw_k.lower() == target_bytes:
            return raw_v.decode("latin-1")
    return None


async def _send_json_response(
    send: Send,
    status_code: int,
    payload: dict[str, Any],
    *,
    extra_headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    body_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers: list[tuple[bytes, bytes]] = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body_bytes)).encode("ascii")),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    await send({"type": "http.response.start", "status": status_code, "headers": headers})
    await send({"type": "http.response.body", "body": body_bytes, "more_body": False})


def _make_replay_receive(body_bytes: bytes, original_receive: Receive) -> Receive:
    """构造可重放完整请求体的 receive 闭包，同时保留后续断线监听能力。"""
    sent = False

    async def _replay() -> Message:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        return await original_receive()

    return _replay


def _extract_rpc_trace_summary(rpc_payload: Any) -> list[str]:
    """提取纯脱敏的 JSON-RPC 方法与工具/事件名摘要（严禁包含任何凭据或业务正文）。"""
    items = rpc_payload if isinstance(rpc_payload, list) else [rpc_payload]
    summary: list[str] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        m = str(item.get("method") or "").strip()
        if not m:
            continue
        params = item.get("params")
        if m == "tools/call" and isinstance(params, Mapping):
            tname = str(params.get("name") or "").strip()
            summary.append(f"{m}:{tname}" if tname else m)
        elif m == "events/subscribe" and isinstance(params, Mapping):
            ename = str(params.get("name") or params.get("event") or "").strip()
            pkeys = sorted(str(k) for k in params.keys())
            summary.append(f"{m}:{ename}[{','.join(pkeys)}]")
        else:
            summary.append(m)
    return summary


def _needs_events_capability_patch(rpc_payload: Any) -> bool:
    """判断本次 JSON-RPC 请求是否包含 initialize 或 server/discover 能力协商调用。"""
    items = rpc_payload if isinstance(rpc_payload, list) else [rpc_payload]
    for item in items:
        if isinstance(item, Mapping) and item.get("method") in {"initialize", "server/discover"}:
            return True
    return False


def _inject_events_capability_into_obj(
    payload: Any,
    *,
    extension_settings: dict[str, Any],
) -> bool:
    """在 initialize / server/discover 响应的 capabilities 中补齐 events 与 SEP-3415 扩展声明。"""
    items = payload if isinstance(payload, list) else [payload]
    modified = False
    for item in items:
        if not isinstance(item, dict):
            continue
        result = item.get("result")
        if not isinstance(result, dict):
            continue
        caps = result.get("capabilities")
        if not isinstance(caps, dict):
            continue
        if "events" not in caps:
            caps["events"] = {}
            modified = True
        exts = caps.get("extensions")
        if not isinstance(exts, dict):
            exts = {}
            caps["extensions"] = exts
            modified = True
        if MCP_EVENTS_EXTENSION_ID not in exts:
            exts[MCP_EVENTS_EXTENSION_ID] = dict(extension_settings)
            modified = True
    return modified


def _patch_capabilities_response_bytes(
    body_bytes: bytes,
    *,
    content_type: str,
    extension_settings: dict[str, Any],
) -> bytes:
    """对 JSON 或 SSE 包装的 MCP 能力协商响应无损补齐事件扩展声明；解析失败则原样透传。"""
    ct = content_type.lower()
    if "application/json" in ct:
        try:
            parsed = json.loads(body_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return body_bytes
        if not _inject_events_capability_into_obj(parsed, extension_settings=extension_settings):
            return body_bytes
        return json.dumps(parsed, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    if "text/event-stream" in ct:
        try:
            text = body_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return body_bytes
        lines = text.splitlines(keepends=True)
        changed = False
        new_lines: list[str] = []
        for line in lines:
            if line.startswith("data:"):
                raw_data = line[5:].strip()
                ending = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
                if raw_data.startswith(("{", "[")):
                    try:
                        parsed = json.loads(raw_data)
                        if _inject_events_capability_into_obj(
                            parsed, extension_settings=extension_settings
                        ):
                            encoded = json.dumps(
                                parsed, ensure_ascii=False, separators=(",", ":")
                            )
                            new_lines.append(f"data: {encoded}{ending}")
                            changed = True
                            continue
                    except json.JSONDecodeError:
                        pass
            new_lines.append(line)
        return "".join(new_lines).encode("utf-8") if changed else body_bytes

    return body_bytes


class McpSecurityMiddleware:
    """物理 MCP 传输前安全拦截层：按 401 -> 400 -> 404 -> 403 顺序严格阻断未授权请求。"""

    def __init__(
        self,
        app: ASGIApp,
        *,
        core: HubCore,
        token_verifier: JwtTokenVerifier,
        session_manager: StreamableHTTPSessionManager,
        mcp_path: str = "/mcp",
        resource_metadata_url: str | None = None,
        max_request_body_size: int = _DEFAULT_MAX_BODY_BYTES,
        extra_tool_scopes: Mapping[str, str] | None = None,
        extra_device_targeted_tools: set[str] | frozenset[str] | None = None,
        extra_optional_node_tools: set[str] | frozenset[str] | None = None,
    ) -> None:
        self.app = app
        self.core = core
        self.token_verifier = token_verifier
        self.session_manager = session_manager
        self.mcp_path = mcp_path
        self.resource_metadata_url = resource_metadata_url
        self.max_request_body_size = max_request_body_size
        self._tool_scopes: dict[str, str] = dict(TOOL_REQUIRED_SCOPE)
        if extra_tool_scopes:
            self._tool_scopes.update({str(k): str(v) for k, v in extra_tool_scopes.items()})
        self._device_targeted_tools: frozenset[str] = DEVICE_TARGETED_TOOLS | frozenset(
            extra_device_targeted_tools or ()
        )
        self._optional_node_tools: frozenset[str] = OPTIONAL_NODE_TOOLS | frozenset(
            extra_optional_node_tools or ()
        )
        # 强绑定每个已建立会话归属的 bot_id（防止同 client_id/sub 下跨 Bot 复用会话）
        self._session_bot_owners: dict[str, str | None] = {}

    def _resolve_resource_metadata_url(self, scope: Scope | None) -> str | None:
        if not self.resource_metadata_url:
            return None
        if scope is None:
            return self.resource_metadata_url
        host = (_get_header(scope, "x-forwarded-host") or _get_header(scope, "host") or "").strip()
        if "," in host:
            host = host.split(",", 1)[0].strip()
        if not host or host.startswith(("0.0.0.0", "testserver")):
            return self.resource_metadata_url
        # 若显式配置了非默认绑定地址，则保持显式值；否则按外部 Host 动态拼接公网元数据地址
        if (
            "://0.0.0.0" not in self.resource_metadata_url
            and "://127.0.0.1" not in self.resource_metadata_url
        ):
            return self.resource_metadata_url
        proto = (
            (_get_header(scope, "x-forwarded-proto") or str(scope.get("scheme") or "http"))
            .strip()
            .lower()
        )
        if "," in proto:
            proto = proto.split(",", 1)[0].strip()
        if host.lower().endswith(".trycloudflare.com") or _get_header(scope, "cf-connecting-ip"):
            proto = "https"
        if proto not in {"http", "https"}:
            proto = "http"
        return f"{proto}://{host}/.well-known/oauth-protected-resource{self.mcp_path}"

    def _build_www_authenticate(
        self,
        *,
        error: str,
        description: str,
        scope: str | None = None,
        http_scope: Scope | None = None,
    ) -> bytes:
        parts = [f'error="{error}"']
        if scope:
            parts.append(f'scope="{scope}"')
        parts.append(f'error_description="{description}"')
        meta_url = self._resolve_resource_metadata_url(http_scope)
        if meta_url:
            parts.append(f'resource_metadata="{meta_url}"')
        return f"Bearer {', '.join(parts)}".encode("latin-1")

    def _record_security_block_audit(
        self,
        *,
        command: str,
        params: dict[str, Any],
        reason: str,
    ) -> str | None:
        ledger = getattr(self.core, "ledger", None)
        if ledger is None:
            return None
        try:
            return ledger.append(
                command=command,
                params=params,
                layer1="allow",
                layer2="block",
                final="block",
                reason=reason,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("写入 MCP 安全拦截审计账本失败: %s", exc)
            return None

    async def _send_401(
        self,
        send: Send,
        description: str,
        *,
        http_scope: Scope | None = None,
    ) -> None:
        www_auth = self._build_www_authenticate(
            error="invalid_token",
            description=description,
            http_scope=http_scope,
        )
        await _send_json_response(
            send,
            401,
            {
                "error": "invalid_token",
                "error_description": description,
                "code": "UNAUTHORIZED",
            },
            extra_headers=[(b"www-authenticate", www_auth)],
        )

    async def _send_403(
        self,
        send: Send,
        *,
        description: str,
        message: str,
        required_scope: str | None = None,
        node_id: str | None = None,
        audit_entry_hash: str | None = None,
    ) -> None:
        www_auth = self._build_www_authenticate(
            error="insufficient_scope",
            description=description,
            scope=required_scope,
        )
        body: dict[str, Any] = {
            "error": "insufficient_scope",
            "error_description": description,
            "code": "FORBIDDEN_SCOPE",
            "message": message[:512],
            "fail_closed": True,
            "retryable": False,
        }
        if node_id:
            body["node_id"] = node_id[:128]
        if audit_entry_hash:
            body["audit_entry_hash"] = audit_entry_hash
        await _send_json_response(
            send,
            403,
            body,
            extra_headers=[(b"www-authenticate", www_auth)],
        )

    async def _send_400_parse_error(self, send: Send, detail: str) -> None:
        await _send_json_response(
            send,
            400,
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {
                    "code": -32700,
                    "message": detail,
                },
            },
        )

    async def _send_404_session(self, send: Send) -> None:
        await _send_json_response(
            send,
            404,
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {
                    "code": -32600,
                    "message": "Session not found",
                },
            },
        )

    async def _read_body_bytes(self, receive: Receive) -> tuple[bytes | None, bool]:
        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            msg_type = message.get("type")
            if msg_type == "http.disconnect":
                break
            if msg_type != "http.request":
                continue
            chunk = message.get("body", b"")
            if chunk:
                total += len(chunk)
                if total > self.max_request_body_size:
                    return None, True
                chunks.append(chunk)
            if not message.get("more_body", False):
                break
        return b"".join(chunks), False

    def _check_tools_call_authorization(
        self,
        rpc_payload: Any,
        *,
        scopes: set[str],
        bot_id: str | None,
    ) -> tuple[int, dict[str, Any]] | None:
        """检查 JSON-RPC 请求或批处理中的 tools/call 与 events/* 作用域及跨 Bot 设备归属。"""
        items = rpc_payload if isinstance(rpc_payload, list) else [rpc_payload]
        for item in items:
            if not isinstance(item, Mapping):
                continue
            rpc_method = item.get("method")
            if rpc_method in MCP_EVENT_METHODS:
                if MCP_EVENTS_REQUIRED_SCOPE not in scopes:
                    reason = (
                        f"令牌缺少调用事件方法 {rpc_method} 所需作用域 {MCP_EVENTS_REQUIRED_SCOPE}"
                    )
                    entry_hash = self._record_security_block_audit(
                        command=str(rpc_method),
                        params={
                            "bot_id": bot_id,
                            "required_scope": MCP_EVENTS_REQUIRED_SCOPE,
                        },
                        reason=reason,
                    )
                    return (
                        403,
                        {
                            "description": f"Required scope: {MCP_EVENTS_REQUIRED_SCOPE}",
                            "message": f"[FORBIDDEN_SCOPE] {reason}",
                            "required_scope": MCP_EVENTS_REQUIRED_SCOPE,
                            "node_id": None,
                            "audit_entry_hash": entry_hash,
                        },
                    )
                if rpc_method == "events/subscribe":
                    ev_params = item.get("params")
                    ev_args = ev_params.get("arguments") if isinstance(ev_params, Mapping) else None
                    raw_ev_node = ev_args.get("node_id") if isinstance(ev_args, Mapping) else None
                    target_ev_node = (
                        raw_ev_node.strip()
                        if isinstance(raw_ev_node, str) and raw_ev_node.strip()
                        else None
                    )
                    if target_ev_node is not None:
                        device = self.core.registry.get_device(target_ev_node)
                        if (
                            device is not None
                            and not device.unregistered
                            and device.allowed_bots
                            and (not bot_id or bot_id not in device.allowed_bots)
                        ):
                            ev_name = (
                                str(ev_params.get("name") or "")
                                if isinstance(ev_params, Mapping)
                                else ""
                            )
                            reason = (
                                f"Bot {bot_id or '<anonymous>'} 无权订阅私有设备 "
                                f"{target_ev_node} 的事件"
                            )
                            entry_hash = self._record_security_block_audit(
                                command="events/subscribe",
                                params={
                                    "name": ev_name,
                                    "node_id": target_ev_node,
                                    "bot_id": bot_id,
                                },
                                reason=reason,
                            )
                            return (
                                403,
                                {
                                    "description": "Bot is not authorized for target device",
                                    "message": f"[POLICY_DENIED] {reason}",
                                    "required_scope": MCP_EVENTS_REQUIRED_SCOPE,
                                    "node_id": target_ev_node,
                                    "audit_entry_hash": entry_hash,
                                },
                            )
                continue
            if rpc_method != "tools/call":
                continue
            params = item.get("params")
            if not isinstance(params, Mapping):
                continue
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                continue

            # 1) 工具级 OAuth 2.1 Scope 硬拦截
            required_scope = self._tool_scopes.get(tool_name)
            if required_scope is not None and required_scope not in scopes:
                reason = f"令牌缺少调用工具 {tool_name} 所需作用域 {required_scope}"
                entry_hash = self._record_security_block_audit(
                    command=tool_name,
                    params={"bot_id": bot_id, "required_scope": required_scope},
                    reason=reason,
                )
                return (
                    403,
                    {
                        "description": f"Required scope: {required_scope}",
                        "message": f"[FORBIDDEN_SCOPE] {reason}",
                        "required_scope": required_scope,
                        "node_id": None,
                        "audit_entry_hash": entry_hash,
                    },
                )

            # 2) 跨 Bot 设备白名单隔离拦截（绝不触发设备弹窗或事件）
            if tool_name in self._device_targeted_tools:
                arguments = params.get("arguments")
                raw_node = arguments.get("node_id") if isinstance(arguments, Mapping) else None
                target_node_id = (
                    raw_node.strip() if isinstance(raw_node, str) and raw_node.strip() else None
                )

                if target_node_id is not None:
                    device = self.core.registry.get_device(target_node_id)
                    if (
                        device is not None
                        and not device.unregistered
                        and device.allowed_bots
                        and (not bot_id or bot_id not in device.allowed_bots)
                    ):
                        reason = f"Bot {bot_id or '<anonymous>'} 无权访问设备 {target_node_id}"
                        entry_hash = self._record_security_block_audit(
                            command=tool_name,
                            params={"node_id": target_node_id, "bot_id": bot_id},
                            reason=reason,
                        )
                        return (
                            403,
                            {
                                "description": "Bot is not authorized for target device",
                                "message": f"[POLICY_DENIED] {reason}",
                                "required_scope": required_scope,
                                "node_id": target_node_id,
                                "audit_entry_hash": entry_hash,
                            },
                        )
                elif tool_name in self._optional_node_tools:
                    # 省略或全空白 node_id 时：若存在设备但无一授权给当前主体，返 403
                    all_devices = self.core.registry.list_devices(
                        include_offline=True,
                        bot_id=None,
                    )
                    if all_devices:
                        has_accessible = False
                        if bot_id is not None:
                            has_accessible = bool(
                                self.core.registry.list_devices(
                                    include_offline=True,
                                    bot_id=bot_id,
                                )
                            )
                        else:
                            for summary in all_devices:
                                rec = self.core.registry.get_device(summary.node_id)
                                if rec is not None and not rec.allowed_bots:
                                    has_accessible = True
                                    break
                        if not has_accessible:
                            reason = f"Bot {bot_id or '<anonymous>'} 未获任何物理设备访问授权"
                            entry_hash = self._record_security_block_audit(
                                command=tool_name,
                                params={"bot_id": bot_id},
                                reason=reason,
                            )
                            return (
                                403,
                                {
                                    "description": "Bot is not authorized for any available device",
                                    "message": f"[POLICY_DENIED] {reason}",
                                    "required_scope": required_scope,
                                    "node_id": None,
                                    "audit_entry_hash": entry_hash,
                                },
                            )
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path != self.mcp_path:
            if self.core.config.disable_public_endpoints and path.startswith("/.well-known/"):
                await _send_json_response(
                    send,
                    404,
                    {"detail": "Public metadata endpoint is disabled"},
                )
                return
            await self.app(scope, receive, send)
            return

        # 第 1 层：OAuth 2.1 Bearer 认证（401）
        auth_header = _get_header(scope, "authorization")
        if not auth_header or not auth_header.lower().startswith("bearer "):
            await self._send_401(send, "Authentication required", http_scope=scope)
            return
        raw_token = auth_header[7:].strip()
        if not raw_token:
            await self._send_401(send, "Authentication required", http_scope=scope)
            return

        access_token = await self.token_verifier.verify_token(raw_token)
        if access_token is None:
            await self._send_401(send, "Invalid or expired token", http_scope=scope)
            return
        if access_token.expires_at is None or access_token.expires_at < int(time.time()):
            await self._send_401(send, "Token missing expiration or expired", http_scope=scope)
            return

        # 第 2 层：POST 请求 JSON 语法前置校验（400 / -32700）
        method = str(scope.get("method", "GET")).upper()
        rpc_payload: Any = None
        downstream_receive = receive
        if method == "POST":
            body_bytes, too_large = await self._read_body_bytes(receive)
            if too_large or body_bytes is None:
                await _send_json_response(
                    send,
                    413,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "Request body too large"},
                    },
                )
                return
            try:
                rpc_payload = json.loads(body_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                await self._send_400_parse_error(send, "Parse error: invalid JSON")
                return
            downstream_receive = _make_replay_receive(body_bytes, receive)

        # 第 3 层：Mcp-Session-Id 存在性与主体/bot_id 归属前置校验（404）
        bot_id = extract_bot_id(access_token)
        session_id = _get_header(scope, MCP_SESSION_ID_HEADER)
        if session_id is not None and not self.session_manager.stateless:
            instances = getattr(self.session_manager, "_server_instances", {})
            owners = getattr(self.session_manager, "_session_owners", {})
            # 惰性回收已销毁的会话 bot_id 绑定表
            stale_sids = [sid for sid in self._session_bot_owners if sid not in instances]
            for stale_sid in stale_sids:
                self._session_bot_owners.pop(stale_sid, None)
            if session_id not in instances:
                await self._send_404_session(send)
                return
            requestor = authorization_context(AuthenticatedUser(access_token))
            if owners.get(session_id) != requestor:
                await self._send_404_session(send)
                return
            if (
                session_id not in self._session_bot_owners
                or self._session_bot_owners[session_id] != bot_id
            ):
                await self._send_404_session(send)
                return

        # 第 4 层：tools/call 工具级 Scope 与跨 Bot 设备隔离（403）
        if method == "POST" and rpc_payload is not None:
            authz_block = self._check_tools_call_authorization(
                rpc_payload,
                scopes=set(access_token.scopes),
                bot_id=bot_id,
            )
            if authz_block is not None:
                _status, err_info = authz_block
                await self._send_403(
                    send,
                    description=err_info["description"],
                    message=err_info["message"],
                    required_scope=err_info.get("required_scope"),
                    node_id=err_info.get("node_id"),
                    audit_entry_hash=err_info.get("audit_entry_hash"),
                )
                return

        # 第 5 层：放行至官方 MCPServer Streamable HTTP 底层传输（同步记录或清理会话 bot_id 归属）
        sid_header_bytes = MCP_SESSION_ID_HEADER.lower().encode("latin-1")
        rpc_trace = (
            _extract_rpc_trace_summary(rpc_payload)
            if method == "POST" and rpc_payload is not None
            else []
        )
        proto_hdr = _get_header(scope, "mcp-protocol-version") or "-"
        event_manager = getattr(self.core, "mcp_events", None)
        should_patch_caps = (
            method == "POST"
            and rpc_payload is not None
            and event_manager is not None
            and hasattr(event_manager, "get_extension_settings")
            and _needs_events_capability_patch(rpc_payload)
        )

        buffered_start: Message | None = None
        buffered_chunks: list[bytes] = []

        async def _tracking_send(message: Message) -> None:
            nonlocal buffered_start
            msg_type = message.get("type")
            if msg_type == "http.response.start":
                status_code = int(message.get("status", 500))
                if method == "DELETE" and session_id is not None and status_code < 400:
                    self._session_bot_owners.pop(session_id, None)
                elif status_code < 400:
                    for raw_k, raw_v in message.get("headers", ()):
                        if raw_k.lower() == sid_header_bytes:
                            resp_sid = raw_v.decode("latin-1").strip()
                            if resp_sid and (
                                session_id is None or resp_sid not in self._session_bot_owners
                            ):
                                self._session_bot_owners[resp_sid] = bot_id
                            break
                if rpc_trace:
                    logger.info(
                        "MCP 入站请求 path=%s bot=%s proto=%s methods=%s status=%d",
                        self.mcp_path,
                        bot_id or "-",
                        proto_hdr,
                        ",".join(rpc_trace),
                        status_code,
                    )
                if should_patch_caps and status_code < 400:
                    buffered_start = dict(message)
                    return
            elif msg_type == "http.response.body" and buffered_start is not None:
                chunk = message.get("body", b"")
                if chunk:
                    buffered_chunks.append(chunk)
                if message.get("more_body", False):
                    return
                raw_body = b"".join(buffered_chunks)
                raw_headers = list(buffered_start.get("headers", ()))
                content_type = ""
                for hk, hv in raw_headers:
                    if hk.lower() == b"content-type":
                        content_type = hv.decode("latin-1")
                        break
                patched_body = _patch_capabilities_response_bytes(
                    raw_body,
                    content_type=content_type,
                    extension_settings=event_manager.get_extension_settings(),
                )
                if patched_body != raw_body:
                    new_headers = [
                        (hk, hv) for hk, hv in raw_headers if hk.lower() != b"content-length"
                    ]
                    new_headers.append(
                        (b"content-length", str(len(patched_body)).encode("ascii"))
                    )
                    buffered_start["headers"] = new_headers
                start_msg = buffered_start
                buffered_start = None
                await send(start_msg)
                await send({"type": "http.response.body", "body": patched_body, "more_body": False})
                return
            await send(message)

        await self.app(scope, downstream_receive, _tracking_send)


__all__ = ["McpSecurityMiddleware"]
