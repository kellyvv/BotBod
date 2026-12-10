# BBP-Lite/1.0 协议规范（v1）

**BBP-Lite/1.0** 是 BotBod 统一的纯自主开放南向协议，全面覆盖微雪 ESP32-S3 圆屏机、4G Cat.1 蜂窝模组、低功耗微控制器及手机蓝牙伴侣中继节点。该协议直接运行在标准 TLS 加密 WebSocket 连接之上，省去重型自定义握手与 Protobuf 多路复用开销，以可读 JSON 控制信封、自主富终端扩展信封（`extensions.schema.json`）、自主设备配网契约（`provisioning.schema.json`）与 16 字节大端定长二进制音频帧实现全功能交互。

---

## 一、WSS 建连与鉴权

- **入口地址**：`wss://<hub-host>/ws/bbp-lite/v1`
- **鉴权方式**：请求头携带 `Authorization: Bearer <bbp_device_token>`，并附带 `X-BotBod-Device-Id: <node_id>` 与 `X-BBP-Version: 1.0`。
- **保活机制**：复用 WebSocket 控制帧 Ping/Pong（推荐周期 `25 s`，超时 `75 s` 判为断线）。
- **向后兼容原则**：控制信封顶层及各原语 `payload` 在 `1.0` 大版本内保持向后兼容，接收端在校验必填字段后**必须安全忽略未知扩展字段**，不得因远端新增可选提示键而拒收整帧。

---

## 二、通用 JSON 控制信封

所有文本 WebSocket 帧必须为 UTF-8 编码的单条 JSON 对象，受 `envelope.schema.json` 严格约束：

```json
{
  "version": "1.0",
  "type": "turn.start",
  "id": "msg-0001",
  "ts": 1796335200000,
  "seq": 1,
  "payload": {}
}
```

- `version`：常量 `"1.0"`。
- `type`：属于 6 组核心原语的 16 种消息类型之一。
- `id`：请求或事件唯一标识（1..64 位字母数字/下划线/短横线或 UUID）。
- `ts`：Unix 毫秒时间戳（非负整数）。
- `seq`：会话内单调递增序号（`>= 0`）。
- `payload`：随 `type` 严格鉴别校验的载荷对象。

---

## 三、六组核心原语与状态迁移

| 组别 | 消息类型 | 方向 | 核心语义与约束 |
|---|---|---|---|
| **1. 设备自描述** | `device.manifest` | 设备 → 中枢 | 上报 `node_id`、`model_id`、`display_name`、`firmware_version`、可选 `active_bot_id`、音频能力（`opus`/`lc3`/`pcm16le`，`16000`/`24000` Hz，`10`/`20`/`40` ms）、屏幕几何与外设能力（`buttons`/`sensors`/`camera`/`offline_queue`），以及不超过 **`4096` UTF-8 字节**的 `guide` 指南（注意：JSON Schema `maxLength` 仅计码点数，网关运行时必须按 UTF-8 字节上限 `<= 4096` 字节校验） |
| **2. 回合与流** | `turn.start`、`turn.audio`、`turn.text`、`turn.end`、`turn.cancel`、`turn.ack`、`turn.delta`、`turn.done` | 双向 | 按 `turn_id` 关联交互回合：`turn.start` 声明模态与离线补传标记 `offline_queued`；文本极简模式下可用 `turn.audio` 传 Base64，正常推荐走二进制帧；`turn.ack` 返回受理状态与八态终端状态枚举；`turn.delta` 与 `turn.done` 推送流式增量与结束原因 |
| **3. 智能体切换** | `bot.switch` | 双向 | 通过 `direction: "request"` 携带 `target_bot_id` 发起切换；中枢回传 `direction: "result"`（含 `ok`、`active_bot_id`、`previous_bot_id` 与可选 `error`） |
| **4. 屏幕卡片与状态** | `ui.card`、`ui.state` | 双向 | `ui.card` 下发结构化标题（`<= 128` 字符）、正文（`<= 2048` 字符）、紧急度、最多 8 项按钮与 `ttl_seconds`；`ui.state` 回传 `shown`/`dismissed`/`expired`/`interacted` 与选定动作（含中枢取消复位终端时下发的 `idle` 状态） |
| **5. 物理审批闭环** | `approval.request`、`approval.decision` | 双向 | `approval.request` 颁发唯一 `approval_id`、`interaction_id`、一次性防重放 `nonce_token`（32..128 字符）、`risk_level`、`ttl_seconds`（`5..300`）与 `expires_at_ms`；`approval.decision` 原样回传 `nonce_token` 与 `decided_at_ms`。**安全闭锁**：超时（`decided_at_ms > expires_at_ms` 或 `decision="timeout"`）、`cancelled` 或 `nonce_token` 失效/重放，中枢一律按故障闭锁拒绝处理 |
| **6. 设备命令调用** | `device.invoke`、`device.result` | 双向 | 中枢下发 `device.invoke`（点分命令名与 `timeout_ms` `1..600000`）；终端回传 `device.result`（`ok=true` 附 `payload`，`ok=false` 附 `error`） |

---

## 四、16 字节大端定长二进制音频帧头布局

为了适配 C99 微控制器零拷贝解析，所有二进制 WebSocket 帧必须以 **固定 16 字节大端序网络字节序** 头部起始，Python 解包格式严格为 `struct.unpack(">2sBBBBHII", header)`，其元数据定义见 `audio-frame-header.schema.json`：

| 字节偏移 | 长度 | 字段名 | C99 类型 | 取值与语义 |
|---|---|---|---|---|
| `0..1` | 2 B | `magic` | `uint8_t[2]` | 固定魔数 `0x42 0x42`（ASCII `"BB"`） |
| `2` | 1 B | `version_flags` | `uint8_t` | 高 4 位为协议主版本（`0x1`）；低 4 位为标志位：`bit0=end_of_stream`，`bit1=offline_replay`，`bit2..3` 保留置 `0`（普通帧 `0x10`，流尾帧 `0x11`，离线补传帧 `0x12`，离线尾帧 `0x13`） |
| `3` | 1 B | `codec` | `uint8_t` | `0x01=Opus`，`0x02=LC3`，`0x03=PCM16LE`（其余保留值必须拒收） |
| `4` | 1 B | `sample_rate_code` | `uint8_t` | `0x01=16000 Hz`，`0x02=24000 Hz`，`0x03=8000 Hz`，`0x04=48000 Hz` |
| `5` | 1 B | `channel_frame_ms` | `uint8_t` | 高 4 位为声道数（`1`=单声道，`2`=双声道）；低 4 位为帧时长码（`0x1=10 ms`，`0x2=20 ms`，`0x3=40 ms`，`0x4=60 ms`）。例如单声道 10 ms LC3 为 `0x11`，单声道 20 ms Opus 为 `0x12` |
| `6..7` | 2 B | `payload_len` | `uint16_t`（大端） | 紧随帧头的音频负载字节数（`0..16384`）；接收端必须严格断言 `len(frame) == 16 + payload_len` |
| `8..11` | 4 B | `seq` | `uint32_t`（大端） | 当前回合音频帧单调递增序号（从 `0` 起始） |
| `12..15` | 4 B | `timestamp_ms` | `uint32_t`（大端） | 相对回合起始的毫秒级单调时间戳 |

---

## 五、离线队列补传与重连规则

1. **离线录音缓存**：在 4G Cat.1 弱网断线期间，设备可在本地环形缓冲暂存按键触发的语音回合，待 WSS 重连完成 `device.manifest` 握手后按顺序补传。
2. **补传标记对齐**：
   - `turn.start` 载荷设置 `"offline_queued": true` 并提供 `"queued_at_ms"`（原始录制起始时间戳）；
   - 对应的二进制音频帧在 `version_flags` 置位 `bit1`（`offline_replay = 1`，即 `0x12` 或流尾 `0x13`）；
   - 补传期间禁止绕过审批有效期检查：若离线期间存在待处理审批，重连后超出 `ttl_seconds` 一律视为失效拒绝。
