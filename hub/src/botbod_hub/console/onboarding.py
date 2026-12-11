"""BotBod 面向各类云端与本地真实 Bot 的一键 MCP 接入话术与配置片段生成器。"""

from __future__ import annotations

import json
from typing import Any

SUPPORTED_ONBOARDING_TARGETS = frozenset(
    {
        "grok",
        "openclaw",
        "claude",
        "claude_channel",
        "chatgpt",
        "openai_dots",
        "generic_mcp",
    }
)


def build_bot_onboarding_bundle(
    *,
    target: str,
    mcp_url: str,
    webhook_url: str,
    token: str,
    token_mode: str,
    expires_in: int | None,
    bot_id: str,
    is_public_url: bool,
) -> dict[str, Any]:
    """按目标 Bot 平台生成可直接复制粘贴的 MCP 连接配置、认证头与开箱接入话术。"""
    clean_target = target.strip().lower()
    if clean_target not in SUPPORTED_ONBOARDING_TARGETS:
        raise ValueError(
            f"不支持的接入目标平台：{target}"
            "（可选：grok / openclaw / claude / claude_channel / "
            "chatgpt / openai_dots / generic_mcp）"
        )

    hub_base = mcp_url[:-4] if mcp_url.endswith("/mcp") else mcp_url.rstrip("/")
    channel_mcp_url = f"{hub_base}/mcp/channel"
    channel_bridge_cmd = (
        f'python -m botbod_hub.mcp_channel --hub-url "{hub_base}" '
        f'--token "{token}" --bot-id "{bot_id}"'
    )
    auth_header = f"Authorization: Bearer {token}"
    server_json = json.dumps(
        {
            "mcpServers": {
                "botbod": {
                    "type": "http",
                    "url": mcp_url,
                    "headers": {
                        "Authorization": f"Bearer {token}",
                    },
                }
            }
        },
        ensure_ascii=False,
        indent=2,
    )

    if clean_target == "grok":
        snippet_label = "Grok Bot 自定义远端 MCP 连接器配置"
        config_snippet = (
            f"服务器地址 (Server URL): {mcp_url}\n"
            f"传输协议 (Transport): Streamable HTTP\n"
            f"认证请求头 (Header): {auth_header}\n"
            f"硬件回传 Webhook（可选）: {webhook_url}"
        )
        prompt_text = (
            "请帮我创建一个名为「BotBod 桌面硬件语音入口」的例程（Routine）"
            "并启用 Webhook 触发器：\n"
            "每当收到来自桌面硬件 BotBod 的 Webhook 请求时：\n"
            "1. 读取载荷中的 text（用户说的话）与 node_id（硬件设备编号）；\n"
            "2. 结合你的工具与持久记忆完成任务；\n"
            "3. 立即调用已挂载的 MCP 工具 botbod_speak "
            "将简洁自然的中文口语答复播报到该 node_id；\n"
            "4. 若需展示长文本或操作结果，调用 botbod_show_card 推送到圆屏；\n"
            "5. 凡涉及发邮件、支付、删文件等高风险动作，"
            "必须先调用 botbod_ask_approval 等我在硬件按键确认后再执行。\n"
            f"（已连接物理 MCP 地址：{mcp_url}）"
        )
        steps = [
            "1. 打开 Grok Bot → 连接应用（Connect apps）→ 自定义连接器，"
            "填入上方 Server URL 与 Authorization 请求头；",
            "2. 将下方例程话术粘贴给 Grok Bot，"
            "让它生成专属硬件入口 Webhook 地址与 Bearer/签名密钥；",
            "3. 回到 BotBod 控制台「我的 Bot」→「xAI Grok Bot」卡片"
            "填入 Webhook 地址与密钥并保存启用，按住硬件侧键即可开聊。",
        ]
    elif clean_target == "openclaw":
        snippet_label = "OpenClaw MCP Server 挂载配置（JSON）"
        config_snippet = server_json
        prompt_text = (
            "你现在已通过 BotBod 物理 MCP 网关拥有了真实桌面硬件身体"
            "（麦克风、扬声器、圆屏与实体确认键）。\n"
            "可用物理工具：botbod_list_devices、botbod_speak、botbod_show_card、"
            "botbod_ask_approval、botbod_capture_snapshot、botbod_read_sensors。\n"
            "交互约定：\n"
            "- 回复尽量简短口语化（1～3 句话），主动调用 botbod_speak 朗读给用户听；\n"
            "- 需要展示清单、代码或长结论时，再调用 botbod_show_card 推送屏幕卡片；\n"
            "- 执行任何外部写操作或敏感动作前，先调用 botbod_ask_approval "
            "由用户物理按键放行。\n"
            f"MCP 端点：{mcp_url}\n"
            f"鉴权请求头：{auth_header}"
        )
        steps = [
            "1. 将上方 JSON 片段加入 OpenClaw 的 MCP 服务器配置文件"
            "（支持 Streamable HTTP 远端 MCP）；",
            "2. 如需反向主动唤醒 OpenClaw，可在「我的 Bot」点击「+ 新增接入 Bot」"
            "选择「通用 Webhook Bot」或「免穿透 IM 机器人」；",
            "3. 将下方系统引导话术贴给你的 OpenClaw 智能体，"
            "立刻测试让它调用 botbod_speak 向硬件打招呼。",
        ]
    elif clean_target == "claude":
        snippet_label = "Claude Code / Claude Desktop 一键挂载命令"
        cli_cmd = (
            f'claude mcp add --transport http botbod "{mcp_url}" '
            f'--header "Authorization: Bearer {token}"'
        )
        config_snippet = f"{cli_cmd}\n\n# 或写入 mcpServers JSON：\n{server_json}"
        prompt_text = (
            "我已经把桌面物理硬件中枢 BotBod 作为 MCP 工具挂载给你。"
            "请先调用 botbod_list_devices 查看在线硬件，"
            "然后挑一台在线设备调用 botbod_speak 用轻松自然的中文跟我打个招呼，"
            "并顺便用 botbod_show_card 在屏幕上展示一句欢迎卡片。"
        )
        steps = [
            "1. 在终端运行上方 claude mcp add 命令，"
            "或在 Claude Desktop 配置文件中粘贴 JSON 片段；",
            "2. 确认 BotBod 中枢在线且至少有一台实体硬件已连上中枢；",
            "3. 将下方测试话术发给 Claude，即可让 Claude 直接通过你的硬件开口说话。",
        ]
    elif clean_target == "claude_channel":
        snippet_label = "Claude Code / OpenClaw 双向反向信道桥（零公网）"
        channel_json = json.dumps(
            {
                "mcpServers": {
                    "botbod-channel": {
                        "command": "python",
                        "args": [
                            "-m",
                            "botbod_hub.mcp_channel",
                            "--hub-url",
                            hub_base,
                            "--bot-id",
                            bot_id,
                        ],
                        "env": {
                            "BOTBOD_MCP_TOKEN": token,
                        },
                    }
                }
            },
            ensure_ascii=False,
            indent=2,
        )
        config_snippet = f"# 终端直接运行或写入 MCP 配置：\n{channel_bridge_cmd}\n\n{channel_json}"
        prompt_text = (
            "你已挂载 BotBod 双向语音反向信道（notifications/claude/channel）。"
            "每当硬件用户按下侧键说话，消息会实时推送给你；"
            "请直接调用 reply_to_hardware 用简短自然的中文回答，让桌面硬件立刻开口播报。"
        )
        steps = [
            "1. 在「我的 Bot」启用「Claude Code 双向反向信道」配方；",
            "2. 将上方 mcpServers 配置加入 Claude Code / OpenClaw（无需公网隧道与 API Key）；",
            "3. 按住桌面硬件侧键说话，Claude Code 会立即收到推送并通过硬件语音回复你。",
        ]
    elif clean_target == "chatgpt":
        snippet_label = "ChatGPT / 通用连接器双向 MCP 语音信箱配置"
        config_snippet = (
            f"双向 MCP 地址 (Channel Server URL): {channel_mcp_url}\n"
            f"标准物理 MCP 地址 (Server URL): {mcp_url}\n"
            f"认证请求头 (Header): {auth_header}"
        )
        prompt_text = (
            "你已连接我的 BotBod 双向物理硬件 MCP 服务（含语音收件箱监听工具）。\n"
            "请先调用 botbod_hardware_inbox 查看我通过硬件刚说的话，"
            "或调用 botbod_wait_for_voice 监听下一句语音；\n"
            "收到后请立即调用 botbod_hardware_reply 用简短口语将答复播报到桌面硬件。"
        )
        steps = [
            "1. 在 ChatGPT 连接器或 MCP 客户端中填入上方双向 MCP 地址"
            "（/mcp/channel）与 Bearer 请求头；",
            "2. 在 BotBod 控制台启用「ChatGPT / 通用 MCP 双向信箱」配方并设为默认 Bot；",
            "3. 发送下方提示词即可开始硬件双向语音对话。",
        ]
    elif clean_target == "openai_dots":
        snippet_label = "OpenAI Dots / ChatGPT 插件直连配置（推荐 OAuth 2.1 + 永久固定域名）"
        config_snippet = (
            f"MCP 服务器地址 (Server URL): {mcp_url}\n"
            "推荐认证方式 (Auth): OAuth"
            "（ChatGPT 自定义 MCP 服务器选 OAuth，用本机管理员口令授权）\n"
            "推荐永久固定域名: tailscale funnel --bg 8080"
            "（免费永久 .ts.net，免去临时隧道过期重配）\n"
            "传输协议 (Transport): Streamable HTTP（原生 MCP 2.0 / 2026-07-28）\n"
            "事件能力 (Events): io.modelcontextprotocol/events（events/list · events/subscribe）\n"
            "回调验签 (Webhook): Standard Webhooks HMAC-SHA256（含 X-MCP-Subscription-Id）\n"
            f"备选静态认证头 (仅非 OAuth 客户端): {auth_header}"
        )
        prompt_text = (
            "请帮我完成「BotBod 物理硬件」的语音监听初始化：\n"
            "1. 调用 botbod_list_devices 确认我的微雪硬件在线；\n"
            "2. 创建一个实时事件触发规则（名称为「微雪语音与圆屏回复」），"
            "监听「BotBod 物理硬件」的 hardware.voice_message 事件；\n"
            "3. 以后每当收到 hardware.voice_message 事件时：\n"
            "   - 读取 data.text（我按硬件侧键说的话）与 data.node_id；\n"
            "   - 自主处理任务后，立即调用 botbod_speak 用 1～3 句简洁自然的中文口语播报回复，"
            "并根据回复语境主动传入 emotion（neutral/happy/excited/curious/thinking/shy/"
            "surprised/alert/comfort）与 gesture（none/wave/celebrate/curious/pet/startle/"
            "ponder），让角色呈现贴合语境的表情与动作；\n"
            "   - 若有清单或长摘要，顺手调用 botbod_show_card 推送屏幕卡片；\n"
            "   - 涉及外部写操作或敏感动作时，必须先调用 botbod_ask_approval 经硬件按键确认；\n"
            "4. 现在先调用 botbod_speak（带 emotion=\"excited\", gesture=\"celebrate\"）"
            "在微雪上跟我说一句「太棒啦，Dots 已经永久连上你的微雪啦」。\n"
            f"（MCP 2.0 端点：{mcp_url}）"
        )
        steps = [
            (
                "1. 给本机 8080 端口配一条永久固定 HTTPS 域名（推荐运行 "
                "`tailscale funnel --bg 8080` 或配置 Cloudflare 固定隧道，"
                "避免临时隧道过期换域名），"
                "并在「我的 Bot」启用「OpenAI Dots（MCP 2.0）」并设为默认；"
            ),
            (
                "2. 打开 ChatGPT → 左下角头像「设置」→「集成」→「插件」→ 右上角「添加」"
                "→「添加自定义 MCP 服务器」，填入上方 /mcp 地址，认证方式选 OAuth，"
                "在跳转授权页输入本机中枢管理员口令并确认授权；"
            ),
            (
                "3. 在 Dots 对话框点击「+」启用「BotBod 物理硬件」插件，粘贴下方一键激活话术"
                "创建「微雪语音与圆屏回复」实时监听规则（订阅自动加密持久化，重启中枢不丢）。"
            ),
        ]
    else:
        snippet_label = "通用 MCP 客户端配置（Streamable HTTP + Bearer）"
        config_snippet = server_json
        prompt_text = (
            "请连接到我的自托管物理硬件 MCP 服务：\n"
            f"- MCP Streamable HTTP 地址：{mcp_url}\n"
            f"- 认证头：{auth_header}\n"
            "连接后请先调用 botbod_list_devices 获取在线设备，"
            "随后可通过 botbod_speak 语音播报、botbod_show_card 推屏卡片、"
            "botbod_ask_approval 发起实体按键审批、botbod_read_sensors 读取设备状态。"
        )
        steps = [
            "1. 在你的 Bot / Agent 平台中添加一个 Streamable HTTP 类型远端 MCP 服务；",
            "2. 填入上方 MCP 地址与 Authorization: Bearer 请求头；",
            "3. 发送下方引导话术验证物理工具调用闭环。",
        ]

    return {
        "ok": True,
        "target": clean_target,
        "bot_id": bot_id,
        "token_mode": token_mode,
        "token": token,
        "expires_in": expires_in,
        "mcp_url": mcp_url,
        "channel_mcp_url": channel_mcp_url,
        "channel_bridge_cmd": channel_bridge_cmd,
        "webhook_url": webhook_url,
        "auth_header": auth_header,
        "is_public_url": is_public_url,
        "snippet_label": snippet_label,
        "config_snippet": config_snippet,
        "prompt_text": prompt_text,
        "steps": steps,
    }


__all__ = ["SUPPORTED_ONBOARDING_TARGETS", "build_bot_onboarding_bundle"]
