# 北向云端智能体适配器开发指南

## 一、架构边界与快速起步

BotBod 的全部北向云端智能体与本机伴侣接入均以独立插件包形式放置在 `adapters/<bot-id>/` 目录下。开发者在扩展新智能体时必须遵守以下核心约束：

- **禁止修改中枢核心代码**：不得因适配某一家云端厂商的特殊接口而在 `hub/src/botbod_hub/core/` 或南向网关 `hub/src/botbod_hub/gateways/bbp_lite/` 内编写厂商分支判断逻辑。
- **入站与出站解耦**：外部唤醒与任务派发由插件实现；当云端智能体需要控制实体硬件（播报语音、显示卡片、物理审批、拍照传感）时，统一引导其挂载中枢提供的标准远端物理 MCP 服务（`MCP-Physical/1.0`）。
- **合规零越界**：严禁对无公开接口的封闭客户端进行网络抓包或逆向工程；全仓零豁免严禁在任何插件中硬编码厂商个人服务令牌或专有控制台域名。

目录骨架约定如下：

```text
adapters/<bot-id>/
├── pyproject.toml           # 独立插件依赖与包元数据
├── manifest.json            # 符合 Adapter-ABI/1.0 的能力声明清单
├── README.md                # 配置说明、凭据申请步骤与限制边界
├── src/botbod_adapter_<name>/
│   ├── __init__.py
│   └── adapter.py           # 继承 adapters/_sdk/ 基类的核心实现
└── tests/
    └── test_adapter.py      # 全离线仿真单元测试
```

## 二、清单声明与标准异步接口

### 1. 插件清单 `manifest.json`

每个适配器根目录必须包含经过 `spec/adapter-abi/v1/manifest.schema.json` 校验通过的 `manifest.json`，核心字段包括：

- `id`：全小写短横线分隔唯一标识（如 `grok-bot`、`local-companion`）；
- `display_name`：硬件屏幕与配置面板展示的友好名称；
- `version`：遵循语义化版本规范的插件独立版本号；
- `maturity`：成熟度分级，须为 `native`、`companion-sdk`、`bridge-hybrid` 或 `experimental` 之一；
- `compatible_hub`：所兼容的 BotBod 中枢版本号区间（如 `>=0.1.0,<0.2.0`）；
- `capabilities`：布尔能力声明，含 `async_task`、`realtime_voice`、`outbound_mcp`、`approval_native`。

### 2. 实现 `BotAdapter` 六大异步方法

从公共底座 `adapters/_sdk/` 继承 `BotAdapter` 抽象基类，实现全部标准化方法并统一映射至 `Adapter-ABI/1.0` 定义的异常码：

1. `async def health_check(self) -> HealthStatus`：核查本地配置、签名密钥或本机套接字连通性，不得泄漏敏感密钥原文。
2. `async def dispatch_turn(self, turn_ctx: TurnContext) -> DispatchAck`：承接由网关归一化的文本、语音转写结果或媒体引用，向云端智能体或本机伴侣派发新回合。
3. `async def cancel_task(self, task_id: str) -> CancelAck`：通知远端或本机进程中止正在后台推进的长时任务并返回取消回执 `CancelAck`。
4. `async def submit_approval(self, approval_id: str, decision: ApprovalDecisionInput) -> ApprovalAck`：向需要经入站通道同步回传结果的智能体提交物理按键审批裁决并返回 `ApprovalAck`。
5. `async def subscribe_events(self, sink: EventSink) -> None`：持续监听云端或本机进程推送的状态进度、摘要卡片或终局答复并写入中枢事件总线。
6. `async def open_voice_stream(self, session: VoiceSessionInput) -> VoiceStreamHandle`：对声明了 `realtime_voice: true` 的智能体建立全双工实时音频流桥接（基类默认抛出 `UNSUPPORTED_CAPABILITY`，仅开启实时语音能力时覆写；可按需覆写 `async def close(self) -> None` 释放连接资源）。

## 三、四大参考开发范式选型

根据目标云端智能体或伴侣服务的开放程度，请参照仓内已落地的四类标杆模板择一实现：

| 范式分类 | 仓内参考模板 | 适用场景 | 关键实现要点 |
|---|---|---|---|
| **范式一：标准网络钩子 + MCP 闭环** | `adapters/grok-bot/` | 云端官方原生支持 Webhook 触发并可挂载远端 MCP 工具 | 复用 `_sdk` 提供的 Standard Webhooks HMAC-SHA256 签名与防重放时间窗生成器；出站反控交由中枢 `mcp_server` 承接 |
| **范式二：品牌中立本机伴侣套接字桥** | `adapters/local-companion/` | 对接用户本机自部署且遵循单行 NDJSON 协议的个人伴侣守护进程 | 包名 `botbod-adapter-local-companion`，标识 `local-companion`，通过 `BOTBOD_LOCAL_COMPANION_SOCKET_PATH`（默认 `/run/botbod-companion/companion.sock`）通信；仅用标准库 `asyncio` Unix 域套接字，物理零外网直连、零默认凭据，主动拦截非 `unix://` 远程地址与敏感令牌字段 |
| **范式三：协作频道过渡 + 可替换传输接口** | `adapters/openai-dots/`、`adapters/bytedance-xiaodou/` | 云端尚无独立个人对话接口，但官方驻留于 Slack、飞书或钉钉协作频道 | 必须将传输细节抽象为独立接口（如 `DotsTransport`、`XiaodouTransport`），待官方开放原生对话或连接器接口时可零迁移升级 |
| **范式四：全双工实时语音快通道** | `adapters/coze/` | 云端原生开放低延迟实时语音对话流与工作流调用 | 实现 `open_voice_stream()` 双向音频帧转发与 `voice.session` 打断信号透传 |

## 四、脱敏测试与持续集成接入

1. **安全脱敏规范**：任何日志记录器不得打印 `Authorization` 头、签名密钥原文或个人服务令牌；如必须输出排查线索，仅允许保留长度与摘要指纹。
2. **离线仿真单元测试**：所有适配器必须编写不依赖外网真实账号的 `pytest` 单元测试，覆盖签名校验、正常回合派发、超时/限流异常码转换、审批回执以及断线重连场景。
3. **自动持续集成门控**：新增插件目录后，`.github/workflows/adapters.yml` 将自动识别 `adapters/*/manifest.json` 与独立测试目录，执行 Schema 合法性验证与全量单元测试，并由 `.github/workflows/compliance.yml` 同步检查全仓零豁免五项合规剥离红线。
