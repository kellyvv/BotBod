"""BotBod 双向 MCP 信道端点（/mcp/channel）与反向信道桥接 HTTP/SSE 接口。

在不破坏 /mcp 冻结六大物理工具契约的前提下，为纯 MCP 客户端（Grok / ChatGPT / Claude）
提供安全受控的反向语音收件箱监听与 Claude Code Channels 实时推流通道。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from mcp.server.auth.routes import build_resource_metadata_url
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.tools.base import Tool
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field
from starlette.routing import Route

from botbod_hub.mcp_server.app import _resolve_json_response, _resolve_transport_security
from botbod_hub.mcp_server.auth import JwtTokenVerifier, extract_bot_id
from botbod_hub.mcp_server.middleware import McpSecurityMiddleware
from botbod_hub.mcp_server.schemas import build_mcp_error_payload, find_forbidden_mic_key
from botbod_hub.mcp_server.server import build_auth_settings, create_mcp_server
from botbod_hub.mcp_server.tools import _current_bot_id, _resolve_optional_node_id

if TYPE_CHECKING:
    from botbod_hub.core.hub_core import HubCore

CHANNEL_TOOL_REQUIRED_SCOPE: dict[str, str] = {
    "botbod_hardware_inbox": "physical:read",
    "botbod_wait_for_voice": "physical:read",
    "botbod_hardware_reply": "physical:speak",
}

CHANNEL_DEVICE_TARGETED_TOOLS: frozenset[str] = frozenset(
    {
        "botbod_hardware_inbox",
        "botbod_wait_for_voice",
        "botbod_hardware_reply",
    }
)

CHANNEL_OPTIONAL_NODE_TOOLS: frozenset[str] = frozenset({"botbod_hardware_reply"})


def _resolve_authorized_bot_id(
    requested_bot_id: str | None,
    token_bot_id: str | None,
) -> tuple[str | None, str | None]:
    """强制绑定令牌主体身份：禁止调用方通过 bot_id 参数跨 Bot 越权窃听或冒充控制。"""
    clean_req = (
        requested_bot_id.strip()
        if isinstance(requested_bot_id, str) and requested_bot_id.strip()
        else None
    )
    clean_tok = (
        token_bot_id.strip()
        if isinstance(token_bot_id, str) and token_bot_id.strip()
        else None
    )
    if clean_tok is not None:
        if clean_req is not None and clean_req != clean_tok:
            return None, f"令牌归属 {clean_tok}，禁止跨 Bot 越权访问 {clean_req}"
        return clean_tok, None
    return clean_req, None


def _is_bot_authorized_for_node(
    core: HubCore,
    node_id: str | None,
    bot_id: str | None,
) -> bool:
    """校验目标硬件设备是否对当前 Bot 放行（遵循 allowed_bots 隔离白名单）。"""
    clean_node = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
    if not clean_node:
        return True
    device = core.registry.get_device(clean_node)
    if device is None or device.unregistered or not device.allowed_bots:
        return True
    return bool(bot_id and bot_id in device.allowed_bots)


@dataclass(frozen=True)
class McpChannelMountHandle:
    """双向 MCP 信道挂载句柄（供主应用统一托管 session_manager 生命周期）。"""

    mcp_server: MCPServer
    session_manager: StreamableHTTPSessionManager
    mcp_path: str
    token_verifier: JwtTokenVerifier


def _ok_tool_result(payload: dict[str, Any]) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
        structured_content=payload,
        is_error=False,
    )


def _err_tool_result(code: str, message: str, *, node_id: str | None = None) -> CallToolResult:
    err = build_mcp_error_payload(
        code=code,
        message=message,
        fail_closed=True,
        retryable=False,
        node_id=node_id,
    )
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(err, ensure_ascii=False))],
        structured_content=err,
        is_error=True,
    )


class _ChannelStrictTool(Tool):
    """双向信道工具包装器：强制拦截一切远程静默开麦参数，只允许读取用户主动发话信箱。"""

    async def run(
        self,
        arguments: dict[str, Any],
        context: Context[Any, Any],
        convert_result: bool = False,
    ) -> CallToolResult:
        del convert_result
        if not isinstance(arguments, Mapping):
            return _err_tool_result("POLICY_BLOCKED", "工具参数必须为 JSON 对象")
        forbidden = find_forbidden_mic_key(arguments)
        if forbidden is not None:
            return _err_tool_result(
                "MIC_REMOTE_ACTIVATION_FORBIDDEN",
                f"严禁远程静默开麦：检测到禁止参数字段 {forbidden}",
            )
        kwargs = dict(arguments)
        if self.context_kwarg is not None:
            kwargs[self.context_kwarg] = context
        try:
            res = await self.fn(**kwargs) if self.is_async else self.fn(**kwargs)
            return res if isinstance(res, CallToolResult) else _ok_tool_result({"result": res})
        except Exception as exc:  # noqa: BLE001
            return _err_tool_result("FAIL_CLOSED_INTERNAL_ERROR", f"双向信道工具执行异常: {exc}")


def register_channel_tools(mcp_server: MCPServer, core: HubCore) -> None:
    """在 6 大物理工具基础上追加 3 项反向听觉与回复工具（零静默开麦）。"""

    async def botbod_hardware_inbox(
        context: Context[Any, Any],
        node_id: str | None = None,
        bot_id: str | None = None,
        unread_only: bool = True,
        limit: int = 10,
        mark_acked: bool = False,
    ) -> CallToolResult:
        del context
        caller_bot, auth_err = _resolve_authorized_bot_id(bot_id, _current_bot_id())
        if auth_err is not None:
            return _err_tool_result("POLICY_DENIED", auth_err, node_id=node_id)
        if not _is_bot_authorized_for_node(core, node_id, caller_bot):
            return _err_tool_result(
                "POLICY_DENIED",
                f"Bot {caller_bot or '<anonymous>'} 无权访问设备 {node_id}",
                node_id=node_id,
            )
        messages = core.voice_inbox.list_messages(
            bot_id=caller_bot,
            node_id=node_id,
            unread_only=bool(unread_only),
            limit=max(1, min(50, int(limit))),
            mark_acked=bool(mark_acked),
        )
        messages = [
            m for m in messages if _is_bot_authorized_for_node(core, m.get("node_id"), caller_bot)
        ]
        return _ok_tool_result(
            {
                "count": len(messages),
                "messages": messages,
            }
        )

    async def botbod_wait_for_voice(
        context: Context[Any, Any],
        node_id: str | None = None,
        bot_id: str | None = None,
        timeout_seconds: int = 25,
    ) -> CallToolResult:
        del context
        caller_bot, auth_err = _resolve_authorized_bot_id(bot_id, _current_bot_id())
        if auth_err is not None:
            return _err_tool_result("POLICY_DENIED", auth_err, node_id=node_id)
        if not _is_bot_authorized_for_node(core, node_id, caller_bot):
            return _err_tool_result(
                "POLICY_DENIED",
                f"Bot {caller_bot or '<anonymous>'} 无权监听设备 {node_id}",
                node_id=node_id,
            )
        bounded = max(1, min(55, int(timeout_seconds)))
        msg = await core.voice_inbox.wait_for_message(
            bot_id=caller_bot,
            node_id=node_id,
            timeout_s=float(bounded),
            mark_acked=True,
        )
        if msg is not None and not _is_bot_authorized_for_node(
            core, msg.get("node_id"), caller_bot
        ):
            msg = None
        return _ok_tool_result(
            {
                "received": msg is not None,
                "message": msg,
            }
        )

    async def botbod_hardware_reply(
        context: Context[Any, Any],
        text: str,
        message_id: str | None = None,
        node_id: str | None = None,
        urgency: str = "normal",
        volume_pct: int = 70,
    ) -> CallToolResult:
        del context
        clean_text = (text or "").strip()
        if not clean_text:
            return _err_tool_result("POLICY_BLOCKED", "回复文本 text 不能为空")

        caller_bot = _current_bot_id()
        target_msg = core.voice_inbox.get_message(message_id) if message_id else None
        if target_msg is not None and caller_bot and target_msg.bot_id != caller_bot:
            return _err_tool_result(
                "POLICY_DENIED",
                f"令牌归属 {caller_bot}，禁止回复或篡改归属 {target_msg.bot_id} 的语音消息",
                node_id=node_id,
            )
        effective_node = node_id or (target_msg.node_id if target_msg else None)
        resolved_node = _resolve_optional_node_id(core, effective_node, caller_bot)
        if not _is_bot_authorized_for_node(core, resolved_node, caller_bot):
            return _err_tool_result(
                "POLICY_DENIED",
                f"Bot {caller_bot or '<anonymous>'} 无权向设备 {resolved_node} 播报",
                node_id=resolved_node,
            )

        matched_msg = target_msg or core.voice_inbox.find_reply_target(
            bot_id=caller_bot,
            node_id=resolved_node,
        )
        speak_res = await core.mcp_speak(
            node_id=resolved_node,
            bot_id=caller_bot,
            text=clean_text,
            urgency=urgency,
            volume_pct=max(0, min(100, int(volume_pct))),
            user_request=matched_msg.text if matched_msg else None,
        )
        # 在通知驱动完结任务前先标记本轮已通过 mcp_speak 播报，严防 auto_tts_on_bot_reply 双重播报
        if matched_msg is not None:
            core.mark_task_tts_delivered(
                node_id=str(speak_res["node_id"]),
                bot_id=matched_msg.bot_id,
                task_id=matched_msg.task_id,
                session_id=matched_msg.session_id,
                turn_id=matched_msg.turn_id,
            )
        replied_msg = await core.voice_inbox.mark_replied(
            message_id=matched_msg.message_id if matched_msg else message_id,
            bot_id=caller_bot,
            node_id=resolved_node,
            reply_text=clean_text,
        )
        return _ok_tool_result(
            {
                "delivered": bool(speak_res.get("delivered", True)),
                "node_id": str(speak_res["node_id"]),
                "message_id": replied_msg.message_id if replied_msg else (message_id or ""),
                "applied_volume_pct": int(speak_res["applied_volume_pct"]),
                "audit_entry_hash": str(speak_res["audit_entry_hash"]),
            }
        )

    specs: list[tuple[str, str, str, Any, dict[str, Any], ToolAnnotations]] = [
        (
            "botbod_hardware_inbox",
            "Read Hardware Voice Inbox",
            (
                "Read transcribed text messages initiated by the user pressing the physical "
                "hardware button (read-only inbox; never activates the microphone remotely)."
            ),
            botbod_hardware_inbox,
            {
                "type": "object",
                "properties": {
                    "node_id": {"type": "string", "description": "Optional device ID filter"},
                    "bot_id": {"type": "string", "description": "Optional target bot ID filter"},
                    "unread_only": {"type": "boolean", "default": True},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
                    "mark_acked": {"type": "boolean", "default": False},
                },
                "additionalProperties": False,
            },
            ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True),
        ),
        (
            "botbod_wait_for_voice",
            "Wait for Hardware Voice Message",
            (
                "Block until the user actively speaks via the physical hardware (timeout 1..55s), "
                "ideal for continuous voice sessions with Grok / ChatGPT connectors."
            ),
            botbod_wait_for_voice,
            {
                "type": "object",
                "properties": {
                    "node_id": {
                        "type": "string",
                        "description": "Optional filter to listen only to a specific device",
                    },
                    "bot_id": {
                        "type": "string",
                        "description": (
                            "Optional filter to listen only to speech routed to a specific bot"
                        ),
                    },
                    "timeout_seconds": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 55,
                        "default": 25,
                    },
                },
                "additionalProperties": False,
            },
            ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=False),
        ),
        (
            "botbod_hardware_reply",
            "Reply and Speak on Hardware",
            (
                "Reply to a hardware voice inbox message and immediately speak it aloud through "
                "the physical device speaker (enforced by security policy and audit ledger)."
            ),
            botbod_hardware_reply,
            {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "minLength": 1, "maxLength": 2000},
                    "message_id": {
                        "type": "string",
                        "description": "Optional inbox message ID to acknowledge",
                    },
                    "node_id": {
                        "type": "string",
                        "description": "Optional target hardware node ID",
                    },
                    "urgency": {
                        "type": "string",
                        "enum": ["normal", "high", "critical"],
                        "default": "normal",
                    },
                    "volume_pct": {"type": "integer", "minimum": 0, "maximum": 100, "default": 70},
                },
                "required": ["text"],
                "additionalProperties": False,
            },
            ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False),
        ),
    ]

    for name, title, desc, fn, schema, ann in specs:
        base_tool = Tool.from_function(
            fn, name=name, title=title, description=desc, annotations=ann
        )
        wrapped = _ChannelStrictTool(
            fn=base_tool.fn,
            name=base_tool.name,
            title=base_tool.title,
            description=base_tool.description,
            parameters=schema,
            fn_metadata=base_tool.fn_metadata,
            is_async=base_tool.is_async,
            context_kwarg=base_tool.context_kwarg,
            resolved_params=base_tool.resolved_params,
            resolver_plans=base_tool.resolver_plans,
            annotations=ann,
            icons=base_tool.icons,
            meta=base_tool.meta,
        )
        mcp_server._tool_manager._tools[name] = wrapped


class ChannelReplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=2000)
    message_id: str | None = Field(default=None, max_length=128)
    node_id: str | None = Field(default=None, max_length=128)
    bot_id: str | None = Field(default=None, max_length=64)
    urgency: str = Field(default="normal", pattern="^(normal|high|critical)$")
    volume_pct: int = Field(default=70, ge=0, le=100)


class ChannelCardRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=128)
    body: str = Field(min_length=1, max_length=2000)
    node_id: str | None = Field(default=None, max_length=128)
    bot_id: str | None = Field(default=None, max_length=64)
    ttl_seconds: int = Field(default=120, ge=5, le=3600)


def mount_mcp_channel_to_fastapi(
    fastapi_app: FastAPI,
    core: HubCore,
    *,
    token_verifier: JwtTokenVerifier,
    mcp_path: str = "/mcp/channel",
) -> McpChannelMountHandle:
    """在 FastAPI 上挂载 /mcp/channel 双向 MCP 端点及 /api/mcp-channel/* 反向信道桥接接口。"""
    cfg = core.config
    clean_path = mcp_path if mcp_path.startswith("/") else f"/{mcp_path}"
    sec_settings = _resolve_transport_security(cfg, None)
    resolved_json_response = _resolve_json_response(cfg, None)

    channel_server = create_mcp_server(
        core,
        config=cfg,
        name="botbod-bidirectional-mcp",
        version="1.0.0",
        mcp_path=clean_path,
        token_verifier=token_verifier,
    )
    register_channel_tools(channel_server, core)

    base_app = channel_server.streamable_http_app(
        streamable_http_path=clean_path,
        json_response=resolved_json_response,
        stateless_http=False,
        transport_security=sec_settings,
        host=cfg.http_host,
    )
    auth_settings = build_auth_settings(cfg, mcp_path=clean_path)
    resource_metadata_url: str | None = None
    if auth_settings.resource_server_url is not None:
        resource_metadata_url = str(build_resource_metadata_url(auth_settings.resource_server_url))

    protected_asgi = McpSecurityMiddleware(
        base_app,
        core=core,
        token_verifier=token_verifier,
        session_manager=channel_server.session_manager,
        mcp_path=clean_path,
        resource_metadata_url=resource_metadata_url,
        extra_tool_scopes=CHANNEL_TOOL_REQUIRED_SCOPE,
        extra_device_targeted_tools=CHANNEL_DEVICE_TARGETED_TOOLS,
        extra_optional_node_tools=CHANNEL_OPTIONAL_NODE_TOOLS,
    )
    fastapi_app.router.routes.insert(
        0,
        Route(
            clean_path,
            endpoint=protected_asgi,
            methods=["GET", "POST", "DELETE"],
            name="mcp_channel_endpoint",
            include_in_schema=False,
        ),
    )

    # 挂载受同一 Bearer 令牌保护的轻量 REST/SSE 桥接接口，供 python -m botbod_hub.mcp_channel 使用
    bridge_router = APIRouter(prefix="/api/mcp-channel", tags=["mcp-channel"])

    async def _verify_bearer(
        request: Request, required_scope: str
    ) -> tuple[str | None, JSONResponse | None]:
        auth_h = request.headers.get("authorization", "")
        if not auth_h.lower().startswith("bearer "):
            return None, JSONResponse(
                status_code=401,
                content={"code": "UNAUTHORIZED", "message": "缺少 Bearer 认证令牌"},
            )
        token_str = auth_h[7:].strip()
        access = await token_verifier.verify_token(token_str)
        if access is None:
            return None, JSONResponse(
                status_code=401,
                content={"code": "UNAUTHORIZED", "message": "令牌无效或已过期"},
            )
        if required_scope and required_scope not in set(access.scopes):
            return None, JSONResponse(
                status_code=403,
                content={"code": "FORBIDDEN_SCOPE", "message": f"缺少权限 {required_scope}"},
            )
        return extract_bot_id(access), None

    @bridge_router.get("/inbox")
    async def get_channel_inbox(
        request: Request,
        bot_id: str | None = Query(default=None),
        node_id: str | None = Query(default=None),
        unread_only: bool = Query(default=True),
        limit: int = Query(default=20, ge=1, le=50),
        mark_acked: bool = Query(default=False),
    ) -> JSONResponse:
        token_bot, err = await _verify_bearer(request, "physical:read")
        if err is not None:
            return err
        effective_bot, auth_err = _resolve_authorized_bot_id(bot_id, token_bot)
        if auth_err is not None:
            return JSONResponse(
                status_code=403,
                content={"code": "FORBIDDEN_BOT", "message": auth_err},
            )
        if not _is_bot_authorized_for_node(core, node_id, effective_bot):
            return JSONResponse(
                status_code=403,
                content={"code": "POLICY_DENIED", "message": f"无权访问设备 {node_id}"},
            )
        items = core.voice_inbox.list_messages(
            bot_id=effective_bot,
            node_id=node_id,
            unread_only=unread_only,
            limit=limit,
            mark_acked=mark_acked,
        )
        items = [
            m for m in items if _is_bot_authorized_for_node(core, m.get("node_id"), effective_bot)
        ]
        return JSONResponse(
            status_code=200, content={"ok": True, "count": len(items), "messages": items}
        )

    @bridge_router.get("/stream")
    async def get_channel_stream(
        request: Request,
        bot_id: str | None = Query(default=None),
        node_id: str | None = Query(default=None),
    ) -> Any:
        token_bot, err = await _verify_bearer(request, "physical:read")
        if err is not None:
            return err
        effective_bot, auth_err = _resolve_authorized_bot_id(bot_id, token_bot)
        if auth_err is not None:
            return JSONResponse(
                status_code=403,
                content={"code": "FORBIDDEN_BOT", "message": auth_err},
            )
        if not _is_bot_authorized_for_node(core, node_id, effective_bot):
            return JSONResponse(
                status_code=403,
                content={"code": "POLICY_DENIED", "message": f"无权监听设备 {node_id}"},
            )
        queue, unsubscribe = core.voice_inbox.subscribe_queue(
            bot_id=effective_bot,
            node_id=node_id,
        )

        async def _sse_gen() -> AsyncIterator[str]:
            try:
                # 先补发尚未读取的历史消息，确保桥接器重连不漏话
                backlog = core.voice_inbox.list_messages(
                    bot_id=effective_bot,
                    node_id=node_id,
                    unread_only=True,
                    limit=10,
                    mark_acked=True,
                )
                for old in backlog:
                    if not _is_bot_authorized_for_node(core, old.get("node_id"), effective_bot):
                        continue
                    yield f"event: voice\ndata: {json.dumps(old, ensure_ascii=False)}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                        if not _is_bot_authorized_for_node(core, msg.node_id, effective_bot):
                            continue
                        msg.acked = True
                        payload_json = json.dumps(msg.to_dict(), ensure_ascii=False)
                        yield f"event: voice\ndata: {payload_json}\n\n"
                    except TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                unsubscribe()

        return StreamingResponse(_sse_gen(), media_type="text/event-stream")

    @bridge_router.post("/reply")
    async def post_channel_reply(request: Request, body: ChannelReplyRequest) -> JSONResponse:
        token_bot, err = await _verify_bearer(request, "physical:speak")
        if err is not None:
            return err
        caller_bot, auth_err = _resolve_authorized_bot_id(body.bot_id, token_bot)
        if auth_err is not None:
            return JSONResponse(
                status_code=403,
                content={"code": "FORBIDDEN_BOT", "message": auth_err},
            )
        target_msg = core.voice_inbox.get_message(body.message_id) if body.message_id else None
        if target_msg is not None and caller_bot and target_msg.bot_id != caller_bot:
            return JSONResponse(
                status_code=403,
                content={
                    "code": "FORBIDDEN_BOT",
                    "message": f"令牌归属 {caller_bot}，禁止回复归属 {target_msg.bot_id} 的消息",
                },
            )
        resolved_node = _resolve_optional_node_id(
            core,
            body.node_id or (target_msg.node_id if target_msg else None),
            caller_bot,
        )
        if not _is_bot_authorized_for_node(core, resolved_node, caller_bot):
            return JSONResponse(
                status_code=403,
                content={"code": "POLICY_DENIED", "message": f"无权向设备 {resolved_node} 播报"},
            )
        matched_msg = target_msg or core.voice_inbox.find_reply_target(
            bot_id=caller_bot,
            node_id=resolved_node,
        )
        speak_res = await core.mcp_speak(
            node_id=resolved_node,
            bot_id=caller_bot,
            text=body.text,
            urgency=body.urgency,
            volume_pct=body.volume_pct,
            user_request=matched_msg.text if matched_msg else None,
        )
        if matched_msg is not None:
            core.mark_task_tts_delivered(
                node_id=str(speak_res["node_id"]),
                bot_id=matched_msg.bot_id,
                task_id=matched_msg.task_id,
                session_id=matched_msg.session_id,
                turn_id=matched_msg.turn_id,
            )
        replied = await core.voice_inbox.mark_replied(
            message_id=matched_msg.message_id if matched_msg else body.message_id,
            bot_id=caller_bot,
            node_id=resolved_node,
            reply_text=body.text,
        )
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "delivered": bool(speak_res.get("delivered", True)),
                "node_id": str(speak_res["node_id"]),
                "message_id": replied.message_id if replied else (body.message_id or ""),
                "audit_entry_hash": str(speak_res["audit_entry_hash"]),
            },
        )

    @bridge_router.post("/card")
    async def post_channel_card(request: Request, body: ChannelCardRequest) -> JSONResponse:
        token_bot, err = await _verify_bearer(request, "physical:ui")
        if err is not None:
            return err
        caller_bot, auth_err = _resolve_authorized_bot_id(body.bot_id, token_bot)
        if auth_err is not None:
            return JSONResponse(
                status_code=403,
                content={"code": "FORBIDDEN_BOT", "message": auth_err},
            )
        resolved_node = _resolve_optional_node_id(core, body.node_id, caller_bot)
        if not _is_bot_authorized_for_node(core, resolved_node, caller_bot):
            return JSONResponse(
                status_code=403,
                content={
                    "code": "POLICY_DENIED",
                    "message": f"无权向设备 {resolved_node} 推屏卡片",
                },
            )
        card_res = await core.mcp_show_card(
            node_id=resolved_node,
            bot_id=caller_bot,
            title=body.title,
            body=body.body,
            ttl_seconds=body.ttl_seconds,
        )
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "displayed": bool(card_res.get("delivered", True)),
                "card_id": str(card_res["card_id"]),
                "node_id": str(card_res["node_id"]),
                "audit_entry_hash": str(card_res["audit_entry_hash"]),
            },
        )

    fastapi_app.include_router(bridge_router)

    handle = McpChannelMountHandle(
        mcp_server=channel_server,
        session_manager=channel_server.session_manager,
        mcp_path=clean_path,
        token_verifier=token_verifier,
    )
    fastapi_app.state.mcp_channel_handle = handle
    return handle


__all__ = [
    "CHANNEL_TOOL_REQUIRED_SCOPE",
    "McpChannelMountHandle",
    "mount_mcp_channel_to_fastapi",
    "register_channel_tools",
]
