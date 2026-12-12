"""BotBod 轻量双向 MCP 反向信道桥（Claude Code Channels / OpenClaw stdio 推送桥）。"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx

CHANNEL_TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "name": "reply_to_hardware",
        "description": (
            "Speak the reply aloud on the BotBod desktop hardware speaker "
            "and complete the current hardware voice turn."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": (
                        "Concise, natural spoken reply text matching the user's language"
                    ),
                },
                "message_id": {
                    "type": "string",
                    "description": "Optional notification meta.message_id",
                },
                "node_id": {
                    "type": "string",
                    "description": "Optional notification meta.node_id",
                },
                "volume_pct": {"type": "integer", "minimum": 0, "maximum": 100, "default": 70},
            },
            "required": ["text"],
        },
    },
    {
        "name": "speak_to_hardware",
        "description": "Proactively speak a short voice prompt on the BotBod physical hardware.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Text to speak aloud"},
                "node_id": {"type": "string", "description": "Optional target hardware device ID"},
                "volume_pct": {"type": "integer", "minimum": 0, "maximum": 100, "default": 70},
            },
            "required": ["text"],
        },
    },
    {
        "name": "show_card_on_hardware",
        "description": "Push a titled text card to the BotBod physical hardware screen.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Card title"},
                "body": {"type": "string", "description": "Card body text"},
                "node_id": {"type": "string", "description": "Optional target hardware device ID"},
            },
            "required": ["title", "body"],
        },
    },
    {
        "name": "read_hardware_inbox",
        "description": "Read unread messages from the BotBod hardware voice inbox.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
            },
        },
    },
]


class McpChannelBridge:
    """标准 MCP stdio 反向推送桥：订阅中枢 SSE 并推送 notifications/claude/channel。"""

    def __init__(
        self,
        *,
        hub_url: str,
        token: str,
        bot_id: str = "claude-channel",
        node_id: str | None = None,
        emit_frame: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        http_client: httpx.AsyncClient | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.hub_url = hub_url.strip().rstrip("/")
        self.token = token.strip()
        self.bot_id = bot_id.strip() or "claude-channel"
        self.node_id = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        self._emit_frame = emit_frame
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            transport=http_transport,
            timeout=httpx.Timeout(30.0, read=None),
            trust_env=False,
        )
        self._stop = False

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }

    def build_channel_notification(self, msg: Mapping[str, Any]) -> dict[str, Any]:
        """构造符合 Claude Code Channels 约定的 notifications/claude/channel JSON-RPC 通知帧。"""
        return {
            "jsonrpc": "2.0",
            "method": "notifications/claude/channel",
            "params": {
                "content": str(msg.get("text") or ""),
                "meta": {
                    "source": "botbod",
                    "message_id": str(msg.get("message_id") or ""),
                    "node_id": str(msg.get("node_id") or ""),
                    "bot_id": str(msg.get("bot_id") or self.bot_id),
                    "session_id": str(msg.get("session_id") or ""),
                },
            },
        }

    async def handle_jsonrpc_message(self, msg: Mapping[str, Any]) -> dict[str, Any] | None:
        """处理来自 MCP 客户端（Claude Code / OpenClaw）的单条 JSON-RPC 请求。"""
        req_id = msg.get("id")
        method = str(msg.get("method") or "").strip()
        params = msg.get("params") if isinstance(msg.get("params"), Mapping) else {}

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2025-03-26",
                    "serverInfo": {"name": "botbod-mcp-channel", "version": "0.1.0"},
                    "capabilities": {
                        "tools": {},
                        "experimental": {"claude/channel": {}},
                    },
                    "instructions": (
                        "You are connected to the BotBod physical hardware reverse voice channel. "
                        "Whenever a hardware voice notification arrives, reply in the user's "
                        "language with a concise, natural spoken response via reply_to_hardware."
                    ),
                },
            }

        if method == "notifications/initialized":
            return None

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": CHANNEL_TOOLS_SCHEMA},
            }

        if method == "tools/call":
            tool_name = str(params.get("name") or "").strip()
            args = params.get("arguments") if isinstance(params.get("arguments"), Mapping) else {}
            result_obj, is_err = await self._execute_tool(tool_name, args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {"type": "text", "text": json.dumps(result_obj, ensure_ascii=False)}
                    ],
                    "isError": is_err,
                },
            }

        if req_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    async def _execute_tool(
        self,
        tool_name: str,
        args: Mapping[str, Any],
    ) -> tuple[dict[str, Any], bool]:
        try:
            if tool_name in {"reply_to_hardware", "speak_to_hardware"}:
                payload: dict[str, Any] = {
                    "text": str(args.get("text") or ""),
                    "bot_id": self.bot_id,
                    "volume_pct": int(args.get("volume_pct", 70)),
                }
                if args.get("message_id"):
                    payload["message_id"] = str(args["message_id"])
                if args.get("node_id") or self.node_id:
                    payload["node_id"] = str(args.get("node_id") or self.node_id)
                resp = await self._client.post(
                    f"{self.hub_url}/api/mcp-channel/reply",
                    headers=self._headers(),
                    json=payload,
                    timeout=15.0,
                )
                return resp.json(), resp.status_code >= 400

            if tool_name == "show_card_on_hardware":
                payload = {
                    "title": str(args.get("title") or "通知"),
                    "body": str(args.get("body") or ""),
                    "bot_id": self.bot_id,
                }
                if args.get("node_id") or self.node_id:
                    payload["node_id"] = str(args.get("node_id") or self.node_id)
                resp = await self._client.post(
                    f"{self.hub_url}/api/mcp-channel/card",
                    headers=self._headers(),
                    json=payload,
                    timeout=15.0,
                )
                return resp.json(), resp.status_code >= 400

            if tool_name == "read_hardware_inbox":
                query_params: dict[str, Any] = {
                    "bot_id": self.bot_id,
                    "limit": int(args.get("limit", 5)),
                    "unread_only": "true",
                }
                if self.node_id:
                    query_params["node_id"] = self.node_id
                resp = await self._client.get(
                    f"{self.hub_url}/api/mcp-channel/inbox",
                    headers=self._headers(),
                    params=query_params,
                    timeout=10.0,
                )
                return resp.json(), resp.status_code >= 400

            return {"error": f"未知工具: {tool_name}"}, True
        except Exception as exc:  # noqa: BLE001
            return {"error": f"调用中枢失败: {exc}"}, True

    async def pump_sse_once(self) -> int:
        """连接中枢 /api/mcp-channel/stream 消费一轮 SSE 并向客户端推送 channel 通知。"""
        params: dict[str, Any] = {"bot_id": self.bot_id}
        if self.node_id:
            params["node_id"] = self.node_id
        headers = {**self._headers(), "Accept": "text/event-stream"}
        pushed = 0
        async with self._client.stream(
            "GET",
            f"{self.hub_url}/api/mcp-channel/stream",
            headers=headers,
            params=params,
        ) as resp:
            if resp.status_code >= 400:
                raise RuntimeError(f"中枢语音信道流返回 HTTP {resp.status_code}")
            data_lines: list[str] = []
            async for raw_line in resp.aiter_lines():
                if self._stop:
                    break
                line = raw_line.rstrip("\r")
                if line == "":
                    if data_lines:
                        raw_json = "\n".join(data_lines).strip()
                        data_lines = []
                        try:
                            parsed = json.loads(raw_json)
                        except ValueError:
                            continue
                        if isinstance(parsed, Mapping) and self._emit_frame is not None:
                            await self._emit_frame(self.build_channel_notification(parsed))
                            pushed += 1
                    continue
                if line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
            if data_lines:
                with contextlib.suppress(ValueError):
                    parsed = json.loads("\n".join(data_lines).strip())
                    if isinstance(parsed, Mapping) and self._emit_frame is not None:
                        await self._emit_frame(self.build_channel_notification(parsed))
                        pushed += 1
        return pushed

    async def sse_push_loop(self) -> None:
        backoff = 1.0
        while not self._stop:
            try:
                await self.pump_sse_once()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 15.0)

    async def close(self) -> None:
        self._stop = True
        if self._owns_client:
            await self._client.aclose()


__all__ = ["CHANNEL_TOOLS_SCHEMA", "McpChannelBridge"]
