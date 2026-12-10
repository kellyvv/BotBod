# ADR-0002：南向接入协议演进（由早期双通道收敛至纯自主 BBP-Lite/1.0 与 BBP-BLE/1.0）

- **状态**：已演进（旧双协议并行架构已被 [ADR-0005 全面自主化演进](ADR-0005-full-autonomy-strip-muse.md) 取代，现行统一收敛为纯自主 `BBP-Lite/1.0` 与 `BBP-BLE/1.0` 双层自主协议栈）
- **日期**：2026-12-03（2026-12-06 依据 ADR-0005 更新现行协议映射）
- **关联文档**：[ADR-0005 全面自主化演进](ADR-0005-full-autonomy-strip-muse.md) | [系统总体架构](../architecture/overview.md) | [硬件板卡与烧录指南](../guides/board-flashing.md)

> **演进提示（2026-12-06）**：根据 [ADR-0005](ADR-0005-full-autonomy-strip-muse.md)，早期用于兼容外部子模块固件的南向兼容通道（`spec/muse-wire-compat/`、`hub/src/botbod_hub/gateways/muse_wire/`、Noise XX 握手与 ServiceCodec 多路复用）已永久移除。当前全部富能力终端（ESP32-S3 圆屏机）、极简 4G Cat.1 终端与手机蓝牙伴侣中继统一通过纯自主 `BBP-Lite/1.0` 接入中枢，超低功耗蓝牙挂件与手机伴侣间采用纯自主 `BBP-BLE/1.0`。

## 一、原始问题陈述

BotBod 需要同时覆盖三类硬件资源特征迥异的南向实体终端：

1. **带屏富能力终端**：以微雪 ESP32-S3-Touch-AMOLED-1.75C 圆屏开发板及各类带屏 ESP32 终端为代表，需要多智能体枚举、实时语音会话、高清界面卡片与安全审批弹窗；
2. **极简低资源蜂窝/Wi-Fi 终端**：以 ESP32 搭配 4G Cat.1 蜂窝模组与资源受限微控制器为代表，要求零堆分配、极低带宽开销与断网队列防丢续传；
3. **超低功耗蓝牙物理挂件**：以 Zephyr nRF54L15 随身按键挂件为代表，要求极低待机功耗、紧凑空口帧头与强认证离线语音中继。

## 二、早期历史决策回顾（已被 ADR-0005 取代）

项目早期曾并行设置两条南向中枢网关：一条负责与外部只读子模块逐字节兼容（Noise XX 加密信道、ServiceCodec 多路复用及 `/fetch_vms` 等历史接口），另一条负责自研轻量开放协议 `BBP-Lite/1.0`。该方案在初期验证了统一归一化事件模型的可行性，但也带来了双套认证、双套消息翻译与双倍测试向量维护负担。

## 三、ADR-0005 演进后的现行纯自主南向协议架构

全面自主化完成后，南向协议体系彻底收敛为**一层统一中枢入口 + 一层自主蓝牙空口**，不再维护任何外部专有协议兼容层：

### 1. 统一中枢南向协议：`BBP-Lite/1.0`（`spec/bbp-lite/v1/`）

中枢通过单一南向网关 `hub/src/botbod_hub/gateways/bbp_lite/`（WebSocket 端点 `/ws/bbp-lite/v1` 及兼容别名 `/v1/bbp-lite`）与独立自主配网认证服务 `hub/src/botbod_hub/provisioning/service.py` 统一承接全部直连终端与手机伴侣中继：

1. **独立自主配网与令牌接口（`spec/bbp-lite/v1/provisioning.schema.json`）**：
   - `POST /device_token/mint`：校验 `bbsdk_` 配网令牌或引导密钥，签发 `bbdt_` 设备访问令牌与 `bbrt_` 刷新令牌对；
   - `POST /device_token/refresh`：严格校验纯自主 `bbrt_` 刷新令牌并执行一次性原子轮转作废；
   - `GET /device/bots`：凭 `bbdt_` 访问令牌枚举已启用个人云端智能体清单与默认激活项。
2. **冻结的 16 种核心原语（`spec/bbp-lite/v1/envelope.schema.json`）**：
   - 基于标准 TLS/WSS 可读 JSON 控制信封，严格涵盖 6 组核心原语：`device.manifest`、`turn.*`（8 种）、`bot.switch`、`ui.card` / `ui.state`、`approval.request` / `approval.decision`、`device.invoke` / `device.result`；
   - 配套 **16 字节大端定长二进制音频帧头**（`spec/bbp-lite/v1/audio-frame-header.schema.json`，魔数 `"BB"`，支持 `opus` / `lc3` / `pcm16le` 及流尾与离线补传标志位），由零堆分配 C99 协议核 `firmware/bbp-lite-4g/` 与 `firmware/botbod-esp32/` 同源共享。
3. **富终端自主扩展原语（`spec/bbp-lite/v1/extensions.schema.json`）**：
   - 在不破坏冻结核心原语的前提下，原生扩展 `bot.list`（智能体枚举）、`voice.session`（全双工实时语音会话与打断控制）、`tunnel.frame`（对接 `hub/src/botbod_hub/registry/tunnel.py` 三层局域网隧道）与 `device.error`（无隐私结构化异常诊断上报）。

### 2. 超低功耗蓝牙空口协议：`BBP-BLE/1.0`（`spec/bbp-ble/v1/`）

面向超低功耗挂件（`firmware/botbod-zephyr/`）与手机/树莓派伴侣中继核（`companion/`），建立独立纯自主空口与安全封装协议：

- **自主 GATT 标识与 4 字节紧凑帧头**：广播前缀 `"BotBod-"`，采用自主 128 位主服务与控制/数据/诊断三特征 UUID；帧头固定 4 字节大端序（魔数 `"BB"` + 版本/帧类型 + 标志位），适配 ATT MTU 247 零堆解析。
- **端到端强认证与会话密封**：`bb-ble-auth-v1` 基于 RFC 5869 `HKDF-SHA256 + HMAC-SHA256` 执行恒定时间双向设备证明；`bb-ble-seal-v1` 基于 `AES-256-GCM` 与单调序号防重放机制保护空口载荷。
- **中继无缝收敛**：手机伴侣中继 `companion/` 在上行侧将 `BBP-BLE/1.0` 帧统一翻译为 `BBP-Lite/1.0` 控制信封与 16 字节定长二进制音频帧直连中枢，并保持离线录音三层校验、实时推键抢占与审批超时闭锁。

### 3. 中枢统一归一化边界

`gateways/bbp_lite/` 在接入边界将全部入站请求归一为标准内部模型（`TurnRequest`、`ApprovalDecision` 等）送入 `core/` 状态机与路由器，并订阅总线 `OutboundEvent` 统一渲染下发。

## 四、演进后果

- **正面影响**：彻底消除双轨协议冗余；ESP32 富终端、4G Cat.1 模组与蓝牙伴侣中继复用同一份南向网关、同一套自主令牌与跨语言确定性测试向量（`spec/test-vectors/`）。
- **演进纪律**：后续所有南向协议扩展均须遵循 `BBP-Lite/1.0` 与 `BBP-BLE/1.0` 的次版本只增不破原则，并同步补充 `spec/test-vectors/vectors/` 跨语言对拍用例。
