"""BotBod 面向各类云端与本地真实 Bot 的一键 MCP 接入话术与配置片段生成器（中英双语）。"""

from __future__ import annotations

import json
from typing import Any

from botbod_hub.i18n import normalize_lang, t, t_list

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
    lang: str = "zh-CN",
) -> dict[str, Any]:
    """按目标 Bot 平台与请求语言生成可直接复制粘贴的 MCP 连接配置、认证头与开箱接入话术。"""
    resolved_lang = normalize_lang(lang, default="zh-CN")
    clean_target = target.strip().lower()
    if clean_target not in SUPPORTED_ONBOARDING_TARGETS:
        raise ValueError(
            t("onboarding.error.unsupported_target", lang=resolved_lang, target=target)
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

    fmt_params: dict[str, Any] = {
        "mcp_url": mcp_url,
        "channel_mcp_url": channel_mcp_url,
        "webhook_url": webhook_url,
        "auth_header": auth_header,
        "server_json": server_json,
        "channel_bridge_cmd": channel_bridge_cmd,
    }

    if clean_target == "grok":
        snippet_label = t("onboarding.grok.snippet_label", lang=resolved_lang)
        config_snippet = t("onboarding.grok.config_snippet", lang=resolved_lang, **fmt_params)
        prompt_text = t("onboarding.grok.prompt_text", lang=resolved_lang, **fmt_params)
        steps = t_list("onboarding.grok.steps", lang=resolved_lang, **fmt_params)
    elif clean_target == "openclaw":
        snippet_label = t("onboarding.openclaw.snippet_label", lang=resolved_lang)
        config_snippet = server_json
        prompt_text = t("onboarding.openclaw.prompt_text", lang=resolved_lang, **fmt_params)
        steps = t_list("onboarding.openclaw.steps", lang=resolved_lang, **fmt_params)
    elif clean_target == "claude":
        snippet_label = t("onboarding.claude.snippet_label", lang=resolved_lang)
        cli_cmd = (
            f'claude mcp add --transport http botbod "{mcp_url}" '
            f'--header "Authorization: Bearer {token}"'
        )
        config_snippet = t(
            "onboarding.claude.config_snippet",
            lang=resolved_lang,
            cli_cmd=cli_cmd,
            server_json=server_json,
        )
        prompt_text = t("onboarding.claude.prompt_text", lang=resolved_lang, **fmt_params)
        steps = t_list("onboarding.claude.steps", lang=resolved_lang, **fmt_params)
    elif clean_target == "claude_channel":
        snippet_label = t("onboarding.claude_channel.snippet_label", lang=resolved_lang)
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
        config_snippet = t(
            "onboarding.claude_channel.config_snippet",
            lang=resolved_lang,
            channel_bridge_cmd=channel_bridge_cmd,
            channel_json=channel_json,
        )
        prompt_text = t("onboarding.claude_channel.prompt_text", lang=resolved_lang, **fmt_params)
        steps = t_list("onboarding.claude_channel.steps", lang=resolved_lang, **fmt_params)
    elif clean_target == "chatgpt":
        snippet_label = t("onboarding.chatgpt.snippet_label", lang=resolved_lang)
        config_snippet = t("onboarding.chatgpt.config_snippet", lang=resolved_lang, **fmt_params)
        prompt_text = t("onboarding.chatgpt.prompt_text", lang=resolved_lang, **fmt_params)
        steps = t_list("onboarding.chatgpt.steps", lang=resolved_lang, **fmt_params)
    elif clean_target == "openai_dots":
        snippet_label = t("onboarding.openai_dots.snippet_label", lang=resolved_lang)
        config_snippet = t(
            "onboarding.openai_dots.config_snippet", lang=resolved_lang, **fmt_params
        )
        prompt_text = t("onboarding.openai_dots.prompt_text", lang=resolved_lang, **fmt_params)
        steps = t_list("onboarding.openai_dots.steps", lang=resolved_lang, **fmt_params)
    else:
        snippet_label = t("onboarding.generic_mcp.snippet_label", lang=resolved_lang)
        config_snippet = server_json
        prompt_text = t("onboarding.generic_mcp.prompt_text", lang=resolved_lang, **fmt_params)
        steps = t_list("onboarding.generic_mcp.steps", lang=resolved_lang, **fmt_params)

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
