"""命令行入口：python -m botbod_hub.mcp_channel --hub-url http://127.0.0.1:8080 --token ..."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
from typing import Any

from botbod_hub.mcp_channel import McpChannelBridge


async def _run_stdio_bridge(
    *,
    hub_url: str,
    token: str,
    bot_id: str,
    node_id: str | None,
) -> None:
    write_lock = asyncio.Lock()

    async def _emit_stdout(frame: dict[str, Any]) -> None:
        line = json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n"
        async with write_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    bridge = McpChannelBridge(
        hub_url=hub_url,
        token=token,
        bot_id=bot_id,
        node_id=node_id,
        emit_frame=_emit_stdout,
    )
    push_task = asyncio.create_task(bridge.sse_push_loop(), name="botbod-mcp-channel-sse")

    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    await loop.connect_read_pipe(lambda: protocol, sys.stdin)

    try:
        while True:
            raw = await reader.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            if not isinstance(parsed, dict):
                continue
            resp = await bridge.handle_jsonrpc_message(parsed)
            if resp is not None:
                await _emit_stdout(resp)
    finally:
        push_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await push_task
        await bridge.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m botbod_hub.mcp_channel",
        description="BotBod 双向 MCP 反向语音信道桥（Claude Code Channels / OpenClaw stdio）",
    )
    parser.add_argument(
        "--hub-url",
        default=os.environ.get("BOTBOD_HUB_URL", "http://127.0.0.1:8080"),
        help="BotBod 中枢 HTTP 地址（默认 http://127.0.0.1:8080）",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("BOTBOD_MCP_TOKEN", ""),
        help="BotBod MCP Bearer 令牌（也可通过环境变量 BOTBOD_MCP_TOKEN 传入）",
    )
    parser.add_argument(
        "--bot-id",
        default=os.environ.get("BOTBOD_CHANNEL_BOT_ID", "claude-channel"),
        help="监听的目标双向 MCP Bot 标识（默认 claude-channel）",
    )
    parser.add_argument(
        "--node-id",
        default=os.environ.get("BOTBOD_CHANNEL_NODE_ID", ""),
        help="可选：仅监听指定物理硬件设备编号",
    )
    args = parser.parse_args(argv)
    if not args.token.strip():
        sys.stderr.write("错误：缺少 MCP 令牌，请通过 --token 或环境变量 BOTBOD_MCP_TOKEN 提供。\n")
        return 2
    try:
        asyncio.run(
            _run_stdio_bridge(
                hub_url=args.hub_url,
                token=args.token,
                bot_id=args.bot_id,
                node_id=args.node_id or None,
            )
        )
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
