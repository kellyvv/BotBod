# BotBod OpenAI Dots 适配器（`openai-dots`）

本插件是 BotBod 北向生态中的 **OpenAI Dots** 混合桥接适配器（成熟度分级：`bridge-hybrid`），严格遵循 `Adapter-ABI/1.0` 协议契约与 `adapters/_sdk/` 公共底座规范。

## 架构定位与可替换传输层

- **核心编排与传输解耦**：`OpenAIDotsAdapter` 仅面向抽象基类 `DotsTransport` 编排会话、任务台账、事件去重与物理审批回执，不直接绑定特定平台的签名格式或字段结构。
- **当前默认后端（`slack_bridge` / `slack`）**：由于个人版 OpenAI Dots 尚未开放独立对话接口，现阶段通过 `SlackDotsTransport` 桥接用户私有 Slack 协作频道，在频道线程中向 Dots 发送指令、拉取线程回复并推送至硬件终端。
- **未来原生演进（`native` / `official_native`）**：内置 `NativeDotsTransport` 预留后端及 `register_dots_transport` 工厂注册机制；待官方对话接口正式开放后，仅需切换配置中的 `transport_backend` 即可零侵入迁移。
- **反向物理控制协同**：OpenAI Dots 在云端通过中枢提供的远端物理服务（`MCP-Physical/1.0`）主动调用传感器读取、拍照授权与实体确认审批。

## 目录结构

```text
adapters/openai-dots/
├── pyproject.toml                         # 插件独立打包定义（botbod-adapter-openai-dots）
├── manifest.json                          # 对齐 Adapter-ABI/1.0 的插件元数据与涉密 schema
├── README.md                              # 本说明文档
├── src/botbod_adapter_openai_dots/
│   ├── __init__.py                        # 公共导出符号
│   ├── config.py                          # 配置模型、别名归一化与凭据脱敏
│   ├── transport.py                       # DotsTransport 抽象接口、工厂注册与 NativeDotsTransport
│   ├── slack_transport.py                 # SlackDotsTransport 完整协议桥接实现
│   └── adapter.py                         # OpenAIDotsAdapter 核心编排实现与 create_adapter 工厂
└── tests/                                 # 纯离线仿真测试套件
```

## 关键配置项

| 配置键 | 别名兼容 | 涉密 | 说明 |
|---|---|---|---|
| `transport_backend` | — | 否 | 传输后端选择，默认 `slack_bridge`，支持 `slack`、`native`、`official_native` 或自定义注册名 |
| `slack_api_base_url` | `slack_api_base`、`api_base_url` | 否 | Slack Web API 基础地址，默认 `https://slack.com/api`（自动归一化 `/api` 前缀） |
| `bot_token` | — | **是** | Slack Bot 令牌（`xoxb-...`），在清单中声明 `writeOnly: true` 并全链路强制脱敏 |
| `signing_secret` | — | **是** | Slack 应用签名密钥，用于校验 `X-Slack-Signature` 与 5 分钟防重放窗口 |
| `verification_token` | — | **是** | 可选 `url_verification` 握手令牌 |
| `default_channel_id` | `default_channel`、`channel` | 否 | 默认发帖的私有 Slack 频道 ID |
| `allowed_channel_ids` | `allowed_channels` | 否 | 允许入站回调的频道白名单；未授权频道事件静默丢弃并记录脱敏审计条目 |
| `self_bot_id` | — | 否 | 中枢自身 Slack Bot ID（支持在首贴响应中自动学习 `message.bot_id`） |
| `self_user_id` | `self_bot_user_id` | 否 | 中枢自身 Slack User ID，用于精确过滤自身回声而绝不误杀 Dots 机器人回复 |
| `dots_bot_id` | — | 否 | 可选 OpenAI Dots 机器人 ID，用于标识协作对象 |
| `max_retries` | — | 否 | 遇到 HTTP `429` 或瞬时故障时的重试次数，默认 `2` |
| `native_api_base_url` | — | 否 | 预留官方原生 API 基础地址 |
| `native_api_key` | — | **是** | 预留官方原生 API 凭据密钥 |

## Slack 私有频道对接安全特性

1. **严格入站验签与防重放**：先校验 `X-Slack-Request-Timestamp` 是否在 300 秒窗口内，再基于原始请求字节串校验 `X-Slack-Signature`（`v0=<hmac_sha256>`）；密钥缺失、头缺失、签名错误或时间戳超窗精确返回 HTTP `401`（`AUTH_INVALID`），格式非数字时间戳返回 HTTP `400`（`PROTOCOL_ERROR`）。
2. **`thread_ts` 多轮线程绑定**：按 `session_id` 持有异步互斥锁，首轮向 `chat.postMessage` 发帖并绑定响应 `ts` 作为线程根；同会话后续轮次自动携带 `thread_ts`，确保对话在同一线程内连续展开。
3. **精准回声过滤与防空播报**：仅过滤命中自身 `self_bot_id` / `self_user_id` / 已学习 `bot_id` 的回声事件，放行其他机器人（如 OpenAI Dots）的合法回复；对无 `text` 且空 `blocks`/`attachments` 事件安全跳过，不向硬件下发空白播报。
4. **幂等去重与错误脱敏**：基于 `_sdk.im_bridge.EventDeduplicator` 执行 5 分钟窗口 `event_id` 去重；对 `429` 遵守 `Retry-After` 退避并映射 `RATE_LIMITED`；拦截 Slack HTTP `200` 体内的 `{"ok": false, "error": "invalid_auth"}` 并映射为 `AUTH_INVALID`；日志与异常文本全链路自动屏蔽 `xoxb-` 与签名密钥原文。

## 本地离线测试与合规门控

在项目根目录 `/Users/zxw/AITOOL/BotBod` 执行：

```bash
.venv/bin/pytest adapters/openai-dots -v
.venv/bin/ruff check adapters/openai-dots
.venv/bin/python scripts/check_compliance.py --root . --format json
```
