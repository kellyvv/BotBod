"""BotBod 品牌中立全身一体化 60 FPS 衣橱 MCP 工具声明（botbod_set_wardrobe）与受控扩展端点。

在不破坏 /mcp 冻结六大核心物理工具与 /mcp/channel 九工具契约的前提下，
提供标准 MCP 2.0 兼容的 botbod_set_wardrobe 工具声明、严格 Schema 防绕过校验、
OAuth 2.1 physical:ui 权限门控及 /mcp/wardrobe Streamable HTTP 挂载能力。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI
from jsonschema import Draft202012Validator
from mcp.server.auth.routes import build_resource_metadata_url
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.tools.base import Tool
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field
from starlette.routing import Route

from botbod_hub.core.errors import CoreError
from botbod_hub.core.wardrobe import WARDROBE_EFFECT_IDS
from botbod_hub.mcp_server.app import _resolve_json_response, _resolve_transport_security
from botbod_hub.mcp_server.auth import JwtTokenVerifier
from botbod_hub.mcp_server.middleware import McpSecurityMiddleware
from botbod_hub.mcp_server.schemas import build_mcp_error_payload, find_forbidden_mic_key
from botbod_hub.mcp_server.server import build_auth_settings, create_mcp_server
from botbod_hub.mcp_server.tools import _current_bot_id, _resolve_optional_node_id
from botbod_hub.security.errors import SecurityPolicyError

if TYPE_CHECKING:
    from botbod_hub.core.hub_core import HubCore

WARDROBE_TOOL_NAME = "botbod_set_wardrobe"

WARDROBE_TOOL_REQUIRED_SCOPE: dict[str, str] = {
    WARDROBE_TOOL_NAME: "physical:ui",
}

WARDROBE_DEVICE_TARGETED_TOOLS: frozenset[str] = frozenset({WARDROBE_TOOL_NAME})
WARDROBE_OPTIONAL_NODE_TOOLS: frozenset[str] = frozenset({WARDROBE_TOOL_NAME})

WARDROBE_INPUT_SCHEMA: dict[str, Any] = {
    "title": "botbod_set_wardrobe Input Contract",
    "description": (
        "Wirelessly switch 60 FPS full-body avatar outfits on a physical BotBod device, "
        "commission a custom AI outfit from a text prompt, control procedural ambient effects, "
        "or toggle auto-wardrobe rules (requires physical:ui scope; "
        "remote microphone parameters forbidden)."
    ),
    "type": "object",
    "properties": {
        "node_id": {
            "type": "string",
            "minLength": 1,
            "maxLength": 128,
            "description": (
                "Optional target physical device ID; defaults to the active online device."
            ),
        },
        "outfit_id": {
            "type": "string",
            "pattern": "^[a-z0-9][a-z0-9_-]{0,47}$",
            "description": (
                "Optional full-body outfit ID (e.g. default / french_mime / raincoat / pajamas "
                "or a saved custom AI outfit ID)."
            ),
        },
        "custom_prompt": {
            "type": "string",
            "minLength": 2,
            "maxLength": 120,
            "description": (
                "Optional outfit description to generate and wirelessly push a new AI outfit "
                "when the requested look is not yet in the wardrobe."
            ),
        },
        "effect": {
            "type": "string",
            "enum": sorted(WARDROBE_EFFECT_IDS),
            "description": (
                "Optional procedural ambient effect (none/snow/rain/sparkles/sakura/bubbles)."
            ),
        },
        "auto_enabled": {
            "type": "boolean",
            "description": (
                "Optional master switch for daily, day/night, and weather auto-wardrobe rules."
            ),
        },
        "clear_all": {
            "type": "boolean",
            "description": (
                "When true, restores the default classic plush outfit and disables ambient effects."
            ),
        },
    },
    "additionalProperties": False,
}

WARDROBE_OUTPUT_SCHEMA: dict[str, Any] = {
    "title": "botbod_set_wardrobe Output Contract",
    "description": (
        "Returns the applied or dispatched wardrobe state, action mode, custom job ID, "
        "and tamper-evident audit ledger hash."
    ),
    "type": "object",
    "required": ["applied", "mode", "node_id", "wardrobe", "summary", "audit_entry_hash"],
    "properties": {
        "applied": {"type": "boolean"},
        "mode": {
            "type": "string",
            "enum": ["install_outfit", "set_effect", "custom_job", "auto_config", "noop"],
        },
        "node_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "wardrobe": {
            "type": "object",
            "required": [
                "outfit_id",
                "outfit_name",
                "effect",
                "auto_enabled",
                "installing",
                "progress_pct",
            ],
            "properties": {
                "outfit_id": {"type": "string"},
                "outfit_name": {"type": "string"},
                "effect": {"type": "string"},
                "auto_enabled": {"type": "boolean"},
                "installing": {"type": "boolean"},
                "progress_pct": {"type": "integer", "minimum": 0, "maximum": 100},
                "pack_id": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "job_id": {"type": ["string", "null"]},
        "summary": {"type": "string", "maxLength": 256},
        "audit_entry_hash": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
    },
    "additionalProperties": False,
}

WARDROBE_MCP_TOOL_SPEC: dict[str, Any] = {
    "name": WARDROBE_TOOL_NAME,
    "title": "Physical Device 60 FPS Full-Body Wardrobe",
    "description": (
        "Wirelessly push 60 FPS full-body avatar outfits with hardware dual-slot crossfade, "
        "launch background AI custom outfit generation, or adjust ambient effects "
        "(requires physical:ui scope)."
    ),
    "inputSchema": WARDROBE_INPUT_SCHEMA,
    "outputSchema": WARDROBE_OUTPUT_SCHEMA,
    "annotations": {
        "title": "60 FPS Full-Body Wardrobe",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
}

_INPUT_VALIDATOR = Draft202012Validator(WARDROBE_INPUT_SCHEMA)
_OUTPUT_VALIDATOR = Draft202012Validator(WARDROBE_OUTPUT_SCHEMA)


@dataclass(frozen=True)
class McpWardrobeMountHandle:
    """衣橱扩展 MCP 端点（/mcp/wardrobe）托管句柄。"""

    mcp_server: MCPServer
    session_manager: StreamableHTTPSessionManager
    mcp_path: str
    token_verifier: JwtTokenVerifier


def _ok_result(payload: dict[str, Any]) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
        structured_content=payload,
        is_error=False,
    )


def _err_result(err_payload: dict[str, Any]) -> CallToolResult:
    validated = build_mcp_error_payload(
        code=str(err_payload.get("code", "FAIL_CLOSED_INTERNAL_ERROR")),
        message=str(err_payload.get("message", "衣橱工具执行被策略拒绝")),
        fail_closed=bool(err_payload.get("fail_closed", True)),
        retryable=bool(err_payload.get("retryable", False)),
        node_id=err_payload.get("node_id"),
        audit_entry_hash=err_payload.get("audit_entry_hash"),
    )
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(validated, ensure_ascii=False))],
        structured_content=validated,
        is_error=True,
    )


class _WardrobeStrictTool(Tool):
    """衣橱工具运行时拦截器：严格执行 JSON Schema 校验、防远程开麦拦截与审计落账。"""

    hub_core: Any = Field(default=None, exclude=True)

    async def run(
        self,
        arguments: dict[str, Any],
        context: Context[Any, Any],
        convert_result: bool = False,
    ) -> CallToolResult:
        del convert_result
        if not isinstance(arguments, Mapping):
            return _err_result(
                {"code": "POLICY_BLOCKED", "message": "botbod_set_wardrobe 参数必须为 JSON 对象"}
            )
        forbidden = find_forbidden_mic_key(arguments)
        if forbidden is not None:
            err = build_mcp_error_payload(
                code="MIC_REMOTE_ACTIVATION_FORBIDDEN",
                message=f"严禁远程静默开麦：检测到禁止参数字段 {forbidden}",
                fail_closed=True,
                retryable=False,
            )
            if self.hub_core is not None and getattr(self.hub_core, "ledger", None) is not None:
                err["audit_entry_hash"] = self.hub_core.ledger.append(
                    command=WARDROBE_TOOL_NAME,
                    params=dict(arguments),
                    layer1="block",
                    layer2="not_evaluated",
                    final="block",
                    reason=err["message"],
                )
            return _err_result(err)

        errors = list(_INPUT_VALIDATOR.iter_errors(dict(arguments)))
        if errors:
            msg = f"botbod_set_wardrobe 入参不符合契约: {errors[0].message}"
            err = build_mcp_error_payload(
                code="POLICY_BLOCKED",
                message=msg,
                fail_closed=True,
                retryable=False,
            )
            if self.hub_core is not None and getattr(self.hub_core, "ledger", None) is not None:
                err["audit_entry_hash"] = self.hub_core.ledger.append(
                    command=WARDROBE_TOOL_NAME,
                    params=dict(arguments),
                    layer1="block",
                    layer2="not_evaluated",
                    final="block",
                    reason=msg,
                )
            return _err_result(err)

        kwargs = dict(arguments)
        if self.context_kwarg is not None:
            kwargs[self.context_kwarg] = context
        try:
            res = await self.fn(**kwargs) if self.is_async else self.fn(**kwargs)
            return res if isinstance(res, CallToolResult) else _ok_result({"result": res})
        except SecurityPolicyError as exc:
            return _err_result(exc.to_mcp_error())
        except CoreError as exc:
            return _err_result(exc.to_mcp_error())
        except Exception as exc:  # noqa: BLE001
            return _err_result(
                {
                    "code": "FAIL_CLOSED_INTERNAL_ERROR",
                    "message": f"botbod_set_wardrobe 执行故障闭锁: {exc}",
                }
            )


def register_wardrobe_mcp_tool(mcp_server: MCPServer, core: HubCore) -> None:
    """将 botbod_set_wardrobe 注册到指定的 MCPServer 实例。"""

    async def botbod_set_wardrobe(
        context: Context[Any, Any],
        node_id: str | None = None,
        outfit_id: str | None = None,
        custom_prompt: str | None = None,
        effect: str | None = None,
        auto_enabled: bool | None = None,
        clear_all: bool = False,
    ) -> CallToolResult:
        del context
        bot_id = _current_bot_id()
        resolved_node = _resolve_optional_node_id(core, node_id, bot_id)
        res = await core.mcp_set_wardrobe(
            node_id=resolved_node,
            bot_id=bot_id,
            outfit_id=outfit_id,
            custom_prompt=custom_prompt,
            effect=effect,
            auto_enabled=auto_enabled,
            clear_all=bool(clear_all),
        )
        wd_raw = dict(res["wardrobe"])
        wd_out = {
            "outfit_id": str(wd_raw.get("outfit_id") or "default"),
            "outfit_name": str(wd_raw.get("outfit_name") or "原版软绒白"),
            "effect": str(wd_raw.get("effect") or "none"),
            "auto_enabled": bool(wd_raw.get("auto_enabled", False)),
            "installing": bool(wd_raw.get("installing", False)),
            "progress_pct": int(wd_raw.get("progress_pct", 0)),
            "pack_id": str(wd_raw.get("pack_id") or "jolly-sprite"),
        }
        out: dict[str, Any] = {
            "applied": bool(res.get("applied", True)),
            "mode": str(res.get("mode") or "noop"),
            "node_id": str(res["node_id"]),
            "wardrobe": wd_out,
            "summary": str(res.get("summary") or "")[:256],
            "audit_entry_hash": str(res["audit_entry_hash"]),
        }
        if res.get("job_id") is not None:
            out["job_id"] = str(res["job_id"])
        _OUTPUT_VALIDATOR.validate(out)
        return _ok_result(out)

    ann = ToolAnnotations(**WARDROBE_MCP_TOOL_SPEC["annotations"])
    base_tool = Tool.from_function(
        botbod_set_wardrobe,
        name=WARDROBE_TOOL_NAME,
        title=WARDROBE_MCP_TOOL_SPEC["title"],
        description=WARDROBE_MCP_TOOL_SPEC["description"],
        annotations=ann,
    )
    base_tool.parameters = dict(WARDROBE_INPUT_SCHEMA)
    base_tool.fn_metadata.output_schema = dict(WARDROBE_OUTPUT_SCHEMA)
    strict = _WardrobeStrictTool(
        fn=base_tool.fn,
        name=base_tool.name,
        title=base_tool.title,
        description=base_tool.description,
        parameters=dict(WARDROBE_INPUT_SCHEMA),
        fn_metadata=base_tool.fn_metadata,
        is_async=base_tool.is_async,
        context_kwarg=base_tool.context_kwarg,
        resolved_params=base_tool.resolved_params,
        resolver_plans=base_tool.resolver_plans,
        annotations=ann,
        icons=base_tool.icons,
        meta=base_tool.meta,
        hub_core=core,
    )
    mcp_server._tool_manager._tools[WARDROBE_TOOL_NAME] = strict


def mount_mcp_wardrobe_to_fastapi(
    fastapi_app: FastAPI,
    core: HubCore,
    *,
    token_verifier: JwtTokenVerifier,
    mcp_path: str = "/mcp/wardrobe",
) -> McpWardrobeMountHandle:
    """挂载受 OAuth 2.1 保护的 /mcp/wardrobe 端点（含 6 大物理工具与衣橱工具）。"""
    cfg = core.config
    clean_path = mcp_path if mcp_path.startswith("/") else f"/{mcp_path}"
    sec_settings = _resolve_transport_security(cfg, None)
    resolved_json_response = _resolve_json_response(cfg, None)

    wardrobe_server = create_mcp_server(
        core,
        config=cfg,
        name="botbod-wardrobe-mcp",
        version="1.0.0",
        mcp_path=clean_path,
        token_verifier=token_verifier,
    )
    register_wardrobe_mcp_tool(wardrobe_server, core)

    base_app = wardrobe_server.streamable_http_app(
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
        session_manager=wardrobe_server.session_manager,
        mcp_path=clean_path,
        resource_metadata_url=resource_metadata_url,
        extra_tool_scopes=WARDROBE_TOOL_REQUIRED_SCOPE,
        extra_device_targeted_tools=WARDROBE_DEVICE_TARGETED_TOOLS,
        extra_optional_node_tools=WARDROBE_OPTIONAL_NODE_TOOLS,
    )
    fastapi_app.router.routes.insert(
        0,
        Route(
            clean_path,
            endpoint=protected_asgi,
            methods=["GET", "POST", "DELETE"],
            name="mcp_wardrobe_endpoint",
            include_in_schema=False,
        ),
    )
    return McpWardrobeMountHandle(
        mcp_server=wardrobe_server,
        session_manager=wardrobe_server.session_manager,
        mcp_path=clean_path,
        token_verifier=token_verifier,
    )


__all__ = [
    "WARDROBE_DEVICE_TARGETED_TOOLS",
    "WARDROBE_INPUT_SCHEMA",
    "WARDROBE_MCP_TOOL_SPEC",
    "WARDROBE_OPTIONAL_NODE_TOOLS",
    "WARDROBE_OUTPUT_SCHEMA",
    "WARDROBE_TOOL_NAME",
    "WARDROBE_TOOL_REQUIRED_SCOPE",
    "McpWardrobeMountHandle",
    "mount_mcp_wardrobe_to_fastapi",
    "register_wardrobe_mcp_tool",
]
