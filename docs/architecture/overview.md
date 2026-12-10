# BotBod 系统总体架构与核心数据流

## 一、总体定位与五层纯自主架构全景

BotBod 旨在打破单一云端智能体与单一硬件生态之间的封闭绑定，由用户自托管的中枢服务充当实体物理终端与个人云端智能体生态之间的安全总线。根据 [ADR-0005 全面自主化演进](../adr/ADR-0005-full-autonomy-strip-muse.md)，全栈已彻底剥离外部专有依赖，收敛为 100% 纯自主开源架构：

```mermaid
flowchart TB
    subgraph L1["第一层：北向个人智能体生态"]
        B1["xAI Grok Bot"]
        B2["本机自部署伴侣守护进程"]
        B3["OpenAI Dots"]
        B4["字节小豆与字节扣子"]
    end

    subgraph L2["第二层：北向适配器插件层（Adapter-ABI/1.0）"]
        A1["adapters/grok-bot"]
        A2["adapters/local-companion（本机 Unix 套接字）"]
        A3["adapters/openai-dots"]
        A4["adapters/bytedance-xiaodou 与 coze"]
    end

    subgraph L3["第三层：BotBod 自托管中枢核心（VPS / NAS / 树莓派）"]
        CORE["core：多智能体路由、八态状态机、事件总线"]
        SEC["security：三层策略引擎、物理审批门控、哈希链审计账本"]
        REG["registry：能力注册表、设备指南与三层局域网隧道"]
        MED["media：PCM/WAV/MP3 与 LC3/Opus/SBC 转码及语音识别合成"]
        MCP["mcp_server：Streamable HTTP 远端物理 MCP 服务"]
        PROV["provisioning：自主配网与 bbsdk/bbdt/bbrt 令牌轮换服务"]
        GW["gateways/bbp_lite：统一纯自主 BBP-Lite/1.0 南向网关"]
    end

    subgraph L4["第四层：多模态自主传输层"]
        T1["TLS/WSS BBP-Lite/1.0（核心 16 原语 + 4 扩展 + 16B 音频帧）"]
        T2["BBP-BLE/1.0 空口 + companion 手机伴侣中继核"]
        T3["4G Cat.1 蜂窝 WSS 轻量连接与离线队列"]
    end

    subgraph L5["第五层：南向纯自主实体硬件终端"]
        H1["原生 ESP32 固件（botbod-esp32，微雪 1.75C 标杆）"]
        H2["独立 Zephyr 超低功耗蓝牙挂件（botbod-zephyr）"]
        H3["4G Cat.1 蜂窝模组与极简 Wi-Fi 终端（bbp-lite-4g）"]
    end

    B1 <--> A1
    B2 <--> A2
    B3 <--> A3
    B4 <--> A4
    A1 & A2 & A3 & A4 <--> CORE
    B1 & B3 & B4 -.->|OAuth 2.1 + MCP 工具反控| MCP
    MCP <--> SEC & REG & CORE
    CORE <--> SEC & REG & MED
    CORE <--> GW
    PROV <--> GW
    GW <--> T1 & T2 & T3
    T1 <--> H1
    T2 <--> H2
    T3 <--> H3
```

## 二、中枢核心模块结构与单向依赖约束

中枢服务代码位于 `hub/src/botbod_hub/`，严格遵循分层单向依赖纪律以杜绝循环耦合：

1. **`security/`（最底层安全基座，无外部网络依赖）**：实现静态策略与作用域双层校验引擎（`policy.py`）、物理审批生命周期与故障闭锁门控器（`approval.py`）、敏感字段日志脱敏过滤器（`redaction.py`），以及基于 SQLite WAL 与 JSONL 双态存储的防篡改哈希链审计账本（`ledger.py`）。
2. **`registry/`（设备与三层局域网隧道层）**：依据终端上线发送的 `device.manifest` 持久化维护终端 `node_id`、音频/屏幕/外设能力矩阵、设备引导文档 `guide`（上限 4096 UTF-8 字节），以及在 `registry/tunnel.py` 完整保留的三层家庭局域网隧道会话管理。
3. **`media/`（语音与编解码抽象层）**：封装标准音频格式转换接口（PCM16LE、WAV、MP3）、`BBP-Lite/1.0` 16 字节音频帧编解码（`bbp_audio.py`）与嵌入式音频编解码器抽象（LC3、Opus、SBC），并挂接可插拔本地或远端语音识别与语音合成引擎。
4. **`core/`（统一调度核心）**：负责终端到多智能体的映射路由（`router.py`）、激活智能体热切换、8 态统一终端状态机推进（`state_machine.py`）、北向插件动态加载与兼容区间校验（`plugin_loader.py`）以及内部发布订阅事件总线（`event_bus.py`）。
5. **`provisioning/`（独立自主配网与令牌生命周期服务）**：位于 `hub/src/botbod_hub/provisioning/service.py`，严格对齐 `spec/bbp-lite/v1/provisioning.schema.json`，暴露 `POST /device_token/mint`、`POST /device_token/refresh` 与 `GET /device/bots`，全链路采用纯自主 `bbsdk_` / `bbdt_` / `bbrt_` 令牌体系。
6. **`mcp_server/`（远端物理 MCP 出站口）**：基于官方 `mcp` 软件开发套件暴露 Streamable HTTP 工具端点（六大原子物理工具），前置 OAuth 2.1 Bearer 鉴权，所有工具执行串联经过 `security`、`registry` 与 `core`。
7. **`gateways/bbp_lite/`（统一南向接入网关）**：挂载 WebSocket 端点 `/ws/bbp-lite/v1`（及别名 `/v1/bbp-lite`），统一解析 16 种冻结核心原语（`envelope.schema.json`）、4 种富终端自主扩展原语（`extensions.schema.json`：`bot.list`、`voice.session`、`tunnel.frame`、`device.error`）与 16 字节大端二进制音频帧（`audio-frame-header.schema.json`），在接入边界归一化为 `TurnRequest` 与 `ApprovalDecision` 并订阅统一出站事件流 `OutboundEvent`。

## 三、多智能体查询与无感热切换机制

BotBod 原生支持“一台物理硬件无缝切换多个云端智能体”，无需重新配网或断开长连接：

1. **HTTP 引导枚举**：终端完成配网换取 `bbdt_` 访问令牌后，可调用 `GET /device/bots` 拉取用户已启用的智能体清单与当前默认项（如 `grok-bot`、`openai-dots`、`bytedance-xiaodou`、`coze` 或自配的 `local-companion`）。
2. **长连接实时枚举**：已建连的富终端可通过 `BBP-Lite/1.0` 扩展原语 `bot.list`（`direction: "request"` / `"result"`）实时刷新在线且健康的智能体列表及是否支持实时语音。
3. **实体按键与中枢双向热切换**：用户可在硬件端短按辅助键（如微雪 1.75C 下方 **BOOT** 键）或由中枢控制台发起 `bot.switch` 核心原语（`direction: "request"` / `"result"`），中枢路由器即时切换当前活跃智能体并回执更新设备主屏状态栏。

## 四、三大核心交互时序流

### 1. 慢通道异步派活与物理确认闭环

```mermaid
sequenceDiagram
    participant U as 用户
    participant HW as 实体硬件（ESP32 / 4G / 挂件）
    participant HUB as BotBod 自托管中枢
    participant BOT as 云端个人智能体

    U->>HW: 按住按键说话（支持预录与离线防丢缓存）
    HW->>HUB: 经 WSS BBP-Lite/1.0 发送 turn.start + 16B 音频帧 + turn.end
    HUB->>HUB: 语音识别并按当前激活智能体路由
    HUB->>BOT: 经 Adapter-ABI/1.0 网络钩子、本机套接字或协作频道派发任务
    HUB-->>HW: 下发 turn.ack 已受理状态，终端进入低功耗或思索动画态

    Note over BOT: 云端智能体在后台异步执行多步任务

    BOT->>HUB: 调用远端 MCP 工具 botbod_ask_approval
    HUB->>HW: 经 WSS 推送 approval.request（含唯一 interaction_id 与 nonce_token）
    U->>HW: 在 466×466 圆屏安全区点选或按实体键（BOOT 允许 / PWR 拒绝）
    HW->>HUB: 上报唯一一次 approval.decision（原样携带 nonce_token 与时间戳）
    HUB-->>BOT: 核验签名、时效与防重放通过后返回授权放行凭证（超时闭锁拒绝）

    BOT->>HUB: 任务完结，调用 botbod_show_card 与 botbod_speak
    HUB->>HW: 下发 ui.card / turn.delta / turn.done 与 16B 语音播报音频帧
```

### 2. 快通道全双工实时语音流

面向声明了 `realtime_voice: true` 的智能体（如对照适配器 `coze`），终端通过 `BBP-Lite/1.0` 扩展原语 `voice.session`（`action: "open"` → `"opened"`）协商编码格式（`opus` / `lc3` / `pcm16le`）、采样率（`16000` / `24000` / `48000` Hz）与帧时长（`10` / `20` / `40` ms），随后双向直接流式收发 16 字节大端帧头二进制音频帧，由 `core` 桥接至适配器 `open_voice_stream()`；用户打断说话时发送 `action: "barge_in"`，挂断时发送 `action: "close"` 触发资源回收。

### 3. 户外 `BBP-BLE/1.0` 伴侣中继与离线队列补传流

在无无线局域网环境中，独立 Zephyr 蓝牙挂件（`firmware/botbod-zephyr/`）通过 `BBP-BLE/1.0` 自主 128 位 GATT 特征与 4 字节网络序紧凑帧头与手机伴侣中继核（`companion/`）通信：

1. **双向证明与会话加密**：连接后挂件与伴侣通过 `auth_challenge` / `auth_proof` 完成 `bb-ble-auth-v1`（`HKDF-SHA256 + HMAC-SHA256`）恒定时间互验，随后的敏感载荷经 `bb-ble-seal-v1`（`AES-256-GCM`）密封传输；
2. **离线录音防丢与推键抢占**：无网时按键录音暂存挂件本地环形缓冲；重连伴侣后经三层完整性校验、原子落盘并封装为带 `offline_queued: true` 与 `offline_replay` 标志位的 `BBP-Lite/1.0` 帧补传至中枢，收到中枢确认后伴侣才下发 `queue_ack` 允许挂件清理缓存；途中若用户再次推键，伴侣立即优先采集转发实时推键语音流；
3. **随身物理审批闭锁**：中枢待审批请求可经 `approval_prompt` 下发挂件，用户通过短按放行/长按拒绝回传手势；任何超期决策均在伴侣与中枢两端强制执行故障闭锁拒绝。

## 五、统一八态终端状态机

中枢对每一台在线物理终端维护严格的 8 态确定性状态机，所有南向事件与云端异步回调均受状态机合法跃迁校验：

```mermaid
stateDiagram-v2
    [*] --> 待机休眠
    待机休眠 --> 预录与采集中: 实体按键按下或本地唤醒触发
    预录与采集中 --> 离线队列暂存: 户外无网络或 WSS 中继断开
    离线队列暂存 --> 已派发执行: 重连中继或蜂窝网完成自动补传
    预录与采集中 --> 已派发执行: 语音上传与节点路由成功
    预录与采集中 --> 待机休眠: 误触短按自动丢弃
    已派发执行 --> 云端推进中: 收到适配器受理确认
    云端推进中 --> 等待物理审批: 云端请求敏感动作确认
    等待物理审批 --> 云端推进中: 实体按键或触屏确认与拒绝
    云端推进中 --> 播报与展示中: 收到结果卡片或语音流
    播报与展示中 --> 待机休眠: 播报完毕或用户短按打断
    已派发执行 --> 异常提示: 派发超时或鉴权异常
    异常提示 --> 待机休眠: 提示展示结束
```
