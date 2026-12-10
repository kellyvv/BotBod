# BotBod xAI Grok Bot 适配器（`adapters/grok-bot`）

`botbod-adapter-grok-bot` 是 BotBod 平台面向 xAI Grok Bot 的原生北向适配器（`id: "grok-bot"`、`maturity: "native"`），严格实现 `Adapter-ABI/1.0` 全部异步契约与安全边界。

## 1. 架构设计与远端物理 MCP 非对称解耦边界

- **双模式事件钩子双向通信**：
  - **出站唤醒与回执**：支持两种真实官方例程凭证模式——默认 `standard_webhook` 模式使用 `whsec_` 密钥生成互异 `webhook-id`（`msg_<uuid>`）、整数秒 `webhook-timestamp` 与 `v1,<base64>` HMAC-SHA256 三头签名；`bearer` 模式匹配 Grok Bot 桌面端例程面板的 `Authorization: Bearer <KEY>` + `Content-Type: application/json` 触发方式并生成唯一 `msg_<uuid>` 投递标识。若未显式指定 `webhook_auth_mode`（含环境变量），且仅配置了非空 `webhook_bearer_token` 而未配置 `webhook_secret`，配置模型自动归一为 `bearer` 模式。两种模式均强校验凭据，缺失或非法直接抛出 `AUTH_INVALID`，绝不降级明文发送。
  - **入站回调验签与 8 类事件映射**：通过 `handle_webhook(headers, raw_body)` 接收云端回调。若配置了 `whsec_` 主/备密钥，始终优先执行 Standard Webhooks 三头验签、5 分钟时间窗、双密钥轮转与防重放；若处于 `bearer` 模式且未配置 `whsec_` 密钥、已配置 `webhook_bearer_token`，则使用恒定时间比对（`hmac.compare_digest`）严格校验入站 `Authorization: Bearer <token>` 并基于 `webhook-id` / `x-request-id` 执行防重放；随后统一将载荷映射为符合 `events.schema.json` 的 8 类 `OutboundEvent` 异步事件流。未配置任何密钥或令牌时一律返回 401 拒绝。
- **与中枢远端物理 MCP 的非对称解耦**：
  - 本适配器**不直接触碰任何南向硬件控制或本地设备总线**。当云端 Grok Bot 需要请求用户确认审批、展示信息卡片或语音播报时，由云端直接调用中枢对外暴露的远端物理 MCP 接口；本适配器仅负责北向异步会话唤醒、事件流转发以及将终端物理审批裁决（`submit_approval`）回传云端完成闭环。
  - 当前未开启 `realtime_voice`（`false`），调用 `open_voice_stream` 固定抛出 `UNSUPPORTED_CAPABILITY`。

## 2. 配置说明与可选 Slack 线程兜底

支持通过初始化字典或 `BOTBOD_GROK_*` 环境变量传入配置：

| 配置项 | 环境变量 | 敏感脱敏 | 默认值 | 说明 |
|---|---|---|---|---|
| `transport` | `BOTBOD_GROK_TRANSPORT` | 否 | `"webhook"` | 传输模式：`"webhook"` 或 `"slack_thread"` |
| `webhook_auth_mode` | `BOTBOD_GROK_WEBHOOK_AUTH_MODE` | 否 | `"standard_webhook"` | Webhook 鉴权模式：`"standard_webhook"` 或 `"bearer"`（未显式指定且仅配 Bearer 令牌时自动归一为 `"bearer"`） |
| `webhook_url` | `BOTBOD_GROK_WEBHOOK_URL` | 否 | `""` | Webhook 出站目标地址 |
| `webhook_secret` | `BOTBOD_GROK_WEBHOOK_SECRET` | **只写** | `""` | Standard Webhooks 主签名密钥（`whsec_` 前缀 Base64） |
| `webhook_bearer_token` | `BOTBOD_GROK_WEBHOOK_BEARER_TOKEN` | **只写** | `""` | Grok Bot 桌面端例程 Bearer 令牌（兼容别名 `bearer_token`） |
| `secondary_secret` | `BOTBOD_GROK_SECONDARY_SECRET` | **只写** | `""` | 轮转期备用密钥（兼容 `webhook_secondary_secret`） |
| `tolerance_seconds` | `BOTBOD_GROK_TOLERANCE_SECONDS` | 否 | `300` | 时间窗容差与防重放缓存窗口秒数 |
| `max_retries` | `BOTBOD_GROK_MAX_RETRIES` | 否 | `2` | 429/5xx 可重试状态最大退避次数 |
| `timeout_s` | `BOTBOD_GROK_TIMEOUT_S` | 否 | `1.5` | 单次请求超时秒数（兼容 `request_timeout_s`） |
| `slack_fallback_enabled` | `BOTBOD_GROK_SLACK_FALLBACK_ENABLED` | 否 | `false` | 设为真时自动切换为 `"slack_thread"` 模式 |
| `slack_api_base` | `BOTBOD_GROK_SLACK_API_BASE` | 否 | `""` | Slack Web API 基地址（自动拼接 `/api/chat.postMessage`） |
| `slack_bot_token` | `BOTBOD_GROK_SLACK_BOT_TOKEN` | **只写** | `""` | Slack Bot 认证令牌 |
| `slack_signing_secret` | `BOTBOD_GROK_SLACK_SIGNING_SECRET` | **只写** | `""` | Slack Events API 请求签名密钥 |
| `slack_channel` | `BOTBOD_GROK_SLACK_CHANNEL` | 否 | `""` | 目标频道编号（兼容 `slack_channel_id`） |
| `slack_thread_ts` | `BOTBOD_GROK_SLACK_THREAD_TS` | 否 | `""` | 可选初始线程根时间戳 |
| `slack_bot_user_id` | `BOTBOD_GROK_SLACK_BOT_USER_ID` | 否 | `""` | 可选自身机器人标识，用于过滤回声事件 |

## 3. 离线验证与合规检查

在仓库根目录执行以下命令即可完成全离线验证与规范检查：

```bash
.venv/bin/pytest adapters/grok-bot -v
.venv/bin/ruff check adapters/grok-bot
.venv/bin/python scripts/check_compliance.py --root . --format json
```
