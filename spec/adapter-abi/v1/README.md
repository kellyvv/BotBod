# Adapter-ABI/1.0 北向插件契约规范（v1）

**Adapter-ABI/1.0** 定义了 BotBod 中枢核心与 `adapters/<bot-id>/` 下各独立云端智能体适配器插件之间的二进制及接口边界。本契约与 `.github/workflows/adapters.yml` 自动门控及《北向云端智能体适配器开发指南》保持 100% 同步。

---

## 一、插件加载流程与 `compatible_hub` 版本检查

1. **目录与清单发现**：
   - 中枢启动时扫描 `adapters/*/manifest.json`（排除下划线开头的私有骨架 `_sdk`）。
   - 使用 `manifest.schema.json` 校验清单格式，必填字段包括：`id`、`display_name`、`version`、`maturity`、`compatible_hub`、`capabilities`。
2. **`compatible_hub` 区间核验**：
   - `compatible_hub` 采用逗号分隔的语义化版本比较器（如 `>=0.1.0,<0.2.0`）。
   - 中枢在加载插件前核对自身版本是否落入 `compatible_hub` 区间；不匹配时记录结构化警告并拒绝激活该插件，避免接口错配。
3. **成熟度分级与隔离策略**：
   - `native`：官方原生开放接口或标准协议（如 `grok-bot`、`coze`）。
   - `companion-sdk`：个人自用伴侣本地服务桥（如 `local-companion`，零捆绑密钥，不进入默认发行配置）。
   - `bridge-hybrid`：基于私有协作频道的合规过渡桥 + 可替换传输接口（如 `openai-dots`、`bytedance-xiaodou`）。
   - `experimental`：实验性接入，生产启用前须显式确认。
4. **敏感配置标记**：`manifest.json` 中的 `config_schema` 涉及令牌、密码或 HMAC 密钥字段时，必须声明 `"writeOnly": true`，运行日志中严禁回显明文。

---

## 二、六大异步标准接口签名与生命周期约束

所有适配器必须继承公共底座中的 `BotAdapter` 抽象基类，并严格实现以下六个异步方法（其入参与出参模型由 `interface.schema.json` 冻结）：

| 接口方法 | 入参模型 | 出参模型 | 生命周期与安全约束 |
|---|---|---|---|
| `health_check()` | 无 | `HealthStatus` | 核验凭证完整度与上游/本地套接字连通性，返回 `healthy`、`status`（`ok`/`degraded`/`unavailable`）、`latency_ms` 与脱敏 `detail` |
| `dispatch_turn(turn_ctx)` | `TurnContext` | `DispatchAck` | 承接归一化后的 `turn_id`、`node_id`、`bot_id`、`session_id`、`modality`、`text`、`media_items`、`origin_widget` 与 `user_intent_summary`；必须在 5 秒内返回 `accepted`、`task_id`、`status` 与 `accepted_at_ms` |
| `cancel_task(task_id)` | `task_id` | `CancelAck` | 通知云端中止长时任务，返回 `cancelled` 与 `final_state`（`cancelled` 或 `already_finished`） |
| `submit_approval(approval_id, decision)` | `approval_id` + `ApprovalDecision` | `ApprovalAck` | 同步回传终端生成的物理审批裁决（含 `interaction_id`、`nonce_token`、`decision` 与 `source`），返回 `accepted` 与 `approval_id` |
| `subscribe_events(sink)` | `EventSink` | 持续事件流 | 持续向中枢事件总线推送符合 `events.schema.json` 的标准出站事件（`agent_status`、`text_delta`、`assistant_card`、`approval_prompt`、`tts_audio`、`device_invoke`、`task_done`、`task_error`） |
| `open_voice_stream(session)` | `VoiceSession` | `VoiceStreamHandle` | 仅当 `capabilities.realtime_voice == true` 时允许调用，否则必须抛出 `UNSUPPORTED_CAPABILITY`；默认 24 kHz 单声道 960 样本/帧 |

---

## 三、标准异常处理与 13 项错误码

适配器不得向中枢核心暴露未捕获的第三方 SDK 原始异常或携带凭据的 HTTP 堆栈。所有跨边界异常必须映射为 `errors.schema.json` 定义的统一错误体，并归类至以下 13 项标准错误码：

- `AUTH_INVALID`：凭证格式无效或签名未通过（不可重试）
- `AUTH_EXPIRED`：访问令牌过期需刷新（按配置决定重试）
- `PERMISSION_DENIED`：权限作用域不足或个人条款受限
- `RATE_LIMITED`：触发云端限流，需附带 `retry_after_ms`
- `UPSTREAM_TIMEOUT`：云端请求超时（可重试）
- `UPSTREAM_UNAVAILABLE`：云端服务不可用或维护中（可重试）
- `INVALID_TURN_CONTEXT`：入参 `TurnContext` 缺失必要字段或媒体越界
- `TASK_NOT_FOUND`：目标 `task_id` 不存在或已过期清理
- `APPROVAL_EXPIRED`：审批请求超时或 `nonce_token` 已失效（按闭锁拒绝处理）
- `UNSUPPORTED_CAPABILITY`：适配器未声明对应能力（如未开启 `realtime_voice`）
- `BRIDGE_DISCONNECTED`：伴侣套接字或协作频道桥接链路断开
- `PROTOCOL_ERROR`：云端载荷解析失败或违反协议状态机
- `INTERNAL_ERROR`：适配器内部未分类异常（脱敏记录）
