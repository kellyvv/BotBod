# 字节扣子（Coze）北向对照适配器（`botbod-adapter-coze`）

本插件是 BotBod 北向生态中唯一开启全部四项能力（`async_task`、`realtime_voice`、`outbound_mcp`、`approval_native`）的原生（`native`）对照适配器，严格遵循 `Adapter-ABI/1.0` 协议契约对接字节扣子开放平台（Coze OpenAPI v3 SSE 与 Realtime WebSocket）。

## 核心能力

- **Coze OpenAPI v3 SSE 对话流引擎**：
  - 按行有界解析流式响应（默认单事件载荷上限 1 MiB），兼容 `\r\n`、`\n`、`\r` 换行与多行 `data:`。
  - 自动跳过 `: ping` 注释心跳与未知未来扩展事件（如 `conversation.future.beta`），不中断主对话流。
  - 严格隔离并发任务状态，支持 5 路以上并发 `session_id` 交错推流零串流污染。
  - 完整支持 `conversation.chat.requires_action` 工具桥接：自动映射 `device_invoke`（含高风险审批动作同步触发 `approval_prompt`），支持注入 `tool_executor` 回调或外部回传结果后向 `/v3/chat/submit_tool_outputs` 续接流式回复。
  - 意外断流即时清理：未收到终结事件即提前断开 TCP 时，立即释放活动任务态并推送 `agent_status(ERROR)` 与 `task_error(UPSTREAM_UNAVAILABLE)`。
- **Coze Realtime WebSocket 全双工语音流引擎**：
  - 严格校验 `VoiceSessionInput` 采样率仅允许 `16000 | 24000 | 48000` Hz，非法采样率（如 `8000` Hz）直接抛出 `AdapterError(INVALID_TURN_CONTEXT)`。
  - 建连 `/v1/realtime`（支持自定义路径），通过 `Authorization: Bearer <token>` 请求头鉴权，禁止通过 URL 查询参数传递令牌。
  - 上行发送音频帧，下行实时转发 `tts_audio` 音频分片与 `text_delta` 转录字幕。
  - **百毫秒级打断控制**：触发打断或取消任务时，立即递增轮次代际号隔离迟到分片、瞬时清空上下行本地缓冲、经独立发送锁直发 `response.cancel` 控制帧、发射中断结束标记与状态事件，并保持连接存活以支持立即续聊。

## 配置说明与环境变量

支持通过适配器配置字典、关键字参数或环境变量注入配置：

| 配置字段 | 兼容别名 | 环境变量回退 | 说明 |
|---|---|---|---|
| `api_base` | `api_base_url`、`endpoint` | `BOTBOD_COZE_API_BASE` | Coze HTTP 接口地址，默认 `https://api.coze.cn` |
| `ws_base` | `ws_base_url`、`ws_url` | `BOTBOD_COZE_WS_URL` | Coze Realtime WebSocket 地址；若显式传入 HTTP 地址而未显式指定 WS 地址，优先基于显式 HTTP 地址按 `http->ws`/`https->wss` 自动推导，仅当两者均未显式传入时才回退至环境变量 `BOTBOD_COZE_WS_URL` |
| `access_token` | - | `BOTBOD_COZE_ACCESS_TOKEN` | **敏感字段（`writeOnly: true`）**，PAT 个人访问令牌或 OAuth 访问令牌 |
| `refresh_token` | - | - | **敏感字段（`writeOnly: true`）**，可选 OAuth 刷新令牌 |
| `coze_bot_id` | `bot_id` | - | Coze 平台目标智能体编号 |
| `ws_path` | - | - | 实时语音路径，默认 `/v1/realtime` |
| `echo_session` | - | - | 请求体透传 `echo_session` 标志（用于并发回放核验） |

## 凭据获取与安全脱敏边界

1. **凭据获取**：
   - 个人开发与对照测试可在扣子开放平台“API 授权 -> 个人访问令牌（PAT）”创建具备对话与实时语音权限的令牌，或配置合规的 OAuth 2.0 授权码/JWT 颁发的访问令牌。
   - 切勿将真实个人访问令牌硬编码进代码仓库、配置文件或测试快照中；推荐通过环境变量 `BOTBOD_COZE_ACCESS_TOKEN` 注入。
2. **安全脱敏防线**：
   - 清单中 `access_token` 与 `refresh_token` 均已声明 `"writeOnly": true`。
   - 配置模型重写 `__repr__` 与 `__str__`，所有输出均以 `***` 掩码替代真实令牌。
   - 双层脱敏器在调用底座 `redact_text`/`redact_mapping` 的基础上，显式对实例当前持有的非空令牌原文与 JWT 格式串执行替换掩码，确保任何错误消息、健康检查详情与 `task_error` 信封零密钥泄露。

## 独立安装与打包前提

在 BotBod Monorepo 根工作区内，`adapters/coze` 通过 `_sdk_compat.py` 自动兼容 `botbod-adapter-sdk` 安装包或 `adapters/_sdk/` 源码目录。若脱离根工作区将本插件打包为 Wheel 并在独立虚拟环境中安装运行，请先或同步安装同仓公共底座包 `botbod-adapter-sdk`（位于 `adapters/_sdk/`）。为兼容当前根工作区 `uv` 离线锁配置，`adapters/coze/pyproject.toml` 不强行写入未入锁的本地包依赖。

## 离线测试与验证

在项目根目录执行以下命令运行自包含离线仿真单元测试与合规检查：

```bash
PYTHONASYNCIODEBUG=1 .venv/bin/pytest adapters/coze -v
.venv/bin/ruff check adapters/coze
.venv/bin/python scripts/check_compliance.py --root . --format json
```
