# ADR-0003：不对称双向通道与北向插件适配器契约

- **状态**：已采纳（经 [ADR-0005 全面自主化演进](ADR-0005-full-autonomy-strip-muse.md) 局部更新：原特定品牌伴侣插件已重构为品牌中立自主的 `adapters/local-companion/`）
- **日期**：2026-12-03（2026-12-06 同步本地伴侣插件重构结果）
- **关联文档**：[ADR-0005 全面自主化演进](ADR-0005-full-autonomy-strip-muse.md) | [适配器开发指南](../guides/adapter-development.md) | [系统总体架构](../architecture/overview.md)

## 一、核心洞察

调研市面主流个人云端智能体生态后可以发现一个显著的架构规律：不同云端厂商在**外部系统如何向它发起唤醒或派活（入站方向）**上接口形态差异极大——有的支持签名网络钩子，有的仅提供个人本机伴侣守护进程，有的则先行寄生于团队协作频道；但在**智能体向外部请求能力或等待用户确认（出站方向）**上，全行业已经高度收敛至标准 **MCP（模型上下文协议）** 生态。

如果强行把每家智能体的入站差异和出站能力耦合进中枢核心代码，不仅会导致核心服务臃肿脆弱，还会让任一云端厂商接口调整直接波及所有其他智能体与硬件终端。

## 二、决策内容：不对称双向通道与标准化插件体系

### 1. 出站统一收敛：`MCP-Physical/1.0` 远端物理服务

中枢 `hub/src/botbod_hub/mcp_server/` 基于官方 `mcp` Python 软件开发套件构建标准 Streamable HTTP 服务，并前置 OAuth 2.1 Bearer 鉴权中间件。所有云端个人智能体均通过该统一服务反控物理世界，中枢对外暴露六大原子物理工具：

1. `botbod_list_devices`：查询当前在线物理硬件列表、电量、屏幕形态、可用外设与设备指南摘要（脱敏输出，不泄露内网地址或凭据）；
2. `botbod_speak`：向指定或当前默认终端下发语音播报，受中枢免打扰与音量策略制约，严禁附带开启麦克风；
3. `botbod_show_card`：在圆屏、方屏或墨水屏上展示结构化摘要卡片，自动执行文字截断与刷新限流；
4. `botbod_ask_approval`：发起敏感操作的物理确认弹窗（由终端圆屏弹窗或挂件实体按键承接），阻塞等待结果，超时或故障一律触发故障闭锁拒绝，全量记录防篡改审计账本；
5. `botbod_capture_snapshot`：在获得本地授权或单次按键确认后请求单帧静态拍照，拍摄前强制点亮硬件指示灯；
6. `botbod_read_sensors`：严格只读读取环境传感器与合法自描述外设状态。

### 2. 入站高度解耦：`Adapter-ABI/1.0` 独立插件契约

每家云端智能体在 `adapters/<bot-id>/` 下作为独立插件包维护，必须提供符合 `spec/adapter-abi/v1/manifest.schema.json` 校验的清单文件 `manifest.json`（声明插件标识、展示名称、版本号、成熟度等级、兼容中枢区间及能力矩阵），并继承公共底座 `adapters/_sdk/` 实现以下六个标准化异步接口：

- `health_check()`：检查凭证、通道可达性与依赖服务状态；
- `dispatch_turn(turn_ctx)`：将归一化后的用户语音转写、文本或附加媒体派发至云端智能体；
- `cancel_task(task_id)`：中止正在推进的长时任务；
- `submit_approval(approval_id, decision)`：当云端智能体需通过入站通道同步接收审批回执时传递物理按键裁决；
- `subscribe_events(sink)`：持续订阅云端推送的任务进度、卡片与结果文本流；
- `open_voice_stream(session)`：为支持全双工实时语音快通道的智能体建立双向音频流会话。

### 3. 首批标杆与对照适配器架构分工

| 插件包 | 成熟度定位 | 架构模式与合规边界 |
|---|---|---|
| `adapters/grok-bot/` | `native` | 采用标准网络钩子（HMAC-SHA256 验签与防重放时间窗）实现毫秒级唤醒，结合远端物理 MCP 服务完成审批与播报闭环 |
| `adapters/local-companion/` | `companion-sdk` | 依据 [ADR-0005](ADR-0005-full-autonomy-strip-muse.md) 重建的品牌中立可选伴侣插件（包名 `botbod-adapter-local-companion`，标识 `local-companion`，替代早期旧品牌伴侣目录，不进入默认发行配置）；仅经本机 Unix 域套接字（环境变量 `BOTBOD_LOCAL_COMPANION_SOCKET_PATH`，默认 `/run/botbod-companion/companion.sock`）以单行 NDJSON 协议对接用户本机自部署守护进程，物理零外网直连、零默认凭据 |
| `adapters/openai-dots/` | `bridge-hybrid` | 将入站抽象为可替换传输接口 `DotsTransport`，当前通过用户私有 Slack 频道合规联动并配合远端 MCP 反控；待官方开放个人对话接口后无感升级内部实现 |
| `adapters/bytedance-xiaodou/` | `bridge-hybrid` | 同样抽象 `XiaodouTransport` 接口，现阶段通过用户合法配置的飞书或钉钉私有协作应用过渡，严禁抓包逆向封闭客户端；预留官方开放连接器平滑切换位 |
| `adapters/coze/` | `native` | 作为国内环境即刻可用的对照适配器，完整演示全双工实时语音快通道与工作流闭环 |

## 三、演进影响

- **核心零侵入**：新增任意云端个人智能体或本机伴侣进程时，开发者只需在 `adapters/` 下新建一个独立目录并遵循 `Adapter-ABI/1.0` 契约，完全无需修改中枢核心路由器与硬件网关代码。
- **厂商接口平滑演进**：当某厂商由“协作频道过渡期”升级至“官方开放接口”时，只需升级对应单一插件包版本号，硬件固件与中枢其余模块保持完全不变。
