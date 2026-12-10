# ADR-0005：全面自主化演进与彻底剥离外部专有依赖

- **状态**：已采纳（取代 [ADR-0001](ADR-0001-upstream-submodule-and-compliance.md) 的上游子模块与外部包装章节、[ADR-0002](ADR-0002-dual-southbound-protocols.md) 的旧双协议南向架构与 [ADR-0004](ADR-0004-four-track-versioning.md) 的轨道一定义，并更新 [ADR-0003](ADR-0003-asymmetric-mcp-and-adapters.md) 的本地伴侣插件边界）
- **日期**：2026-12-06
- **关联文档**：[系统总体架构](../architecture/overview.md) | [物理主权与安全模型](../architecture/security-model.md) | [硬件板卡与烧录指南](../guides/board-flashing.md) | [微雪 1.75C 真机验收指南](../guides/waveshare-175c-hardware-acceptance.md)

## 一、决策背景与动因

在项目冷启动阶段，BotBod 曾通过只读子模块与外部包装工程快速验证了多智能体路由、实体审批与圆屏交互闭环。随着核心中枢、协议契约、视觉引擎与自研硬件固件逐步成熟，继续维系外部只读子模块与兼容协议层暴露出四类结构性痛点：

1. **双轨南向协议维护沉重**：同时维护外部兼容线协议与自主轻量协议，导致中枢认证、设备能力上报、流式对话与审批闭环存在双倍状态映射及测试成本。
2. **外部包装与符号拦截脆弱**：外部包装工程高度依赖上游构建脚本内部钩子与链接器符号拦截机制，受制于外部控制面写死端口与 TLS 行为，无法灵活支持局域网联调与自由演进设备端体验。
3. **跨层品牌耦合与合规隐忧**：外部子模块、旧兼容网关、旧像素格式后缀与特定品牌伴侣插件在仓库中持续形成概念回流风险，不利于长期保持中立、纯净的开源治理边界。
4. **蓝牙挂件与视觉管线受限**：超低功耗蓝牙挂件空口协议、伴侣中继与像素资产校验工具缺乏端到端自主演进权，难以与中枢新特性保持统一节奏。

为此，BotBod 决定实施**全面自主化重构**：在坚持**零功能缩水**的前提下，彻底剥离所有外部专有子模块、兼容协议层与品牌耦合残留，全面升级为 100% 纯自主开源技术栈。

## 二、彻底剥离的旧组件清单

以下外部依赖、兼容层与历史残留组件已从仓库永久移除，且不再受任何兼容契约承诺：

- **上游只读子模块与清单**：移除 `upstream/muse-gadget-sdk/` 子模块目录、`.gitmodules` 声明及 `docs/upstream-sync.md`。
- **旧南向兼容契约与网关**：移除 `spec/muse-wire-compat/`、`hub/src/botbod_hub/gateways/muse_wire/`，以及基于 Noise XX 握手、ServiceCodec 多路复用与旧静态密钥环境变量的整套兼容实现。
- **旧外部包装固件与符号拦截**：移除 `firmware/esp32-wrapper/`、`firmware/zephyr-wrapper/`、链接器符号拦截补丁、`web/firmware/muse-waveshare-s3-175c/` 旧产物目录及旧蓝牙指令头文件依赖。
- **旧视觉封装与品牌适配器**：移除旧像素格式后缀、旧外部解码辅助工具与 `adapters/meta-muse/` 特定品牌伴侣目录。

## 三、五大纯自主技术栈重建决策

为确保功能能力零缩水并在稳定性、性能与可扩展性上实现整体跃升，仓库重建了以下五大纯自主技术栈：

### 1. 统一南向协议与独立自主配网认证（`BBP-Lite/1.0`）

- **冻结核心原语与富终端自主扩展并行**：南向全面收敛至纯自主 `BBP-Lite/1.0`（标准 TLS/WSS 长连接 `/ws/bbp-lite/v1` + 16 字节大端定长二进制音频帧头）。在严格保持 6 组 16 种核心原语（`spec/bbp-lite/v1/envelope.schema.json`）冻结不变的基础上，新增独立扩展契约 `spec/bbp-lite/v1/extensions.schema.json`，原生承载富终端所需的 4 类扩展原语：
  - `bot.list`：动态枚举已启用与健康的个人云端智能体列表；
  - `voice.session`：全双工实时语音会话生命周期与打断信号管理；
  - `tunnel.frame`：配合完整保留的三层局域网隧道 `hub/src/botbod_hub/registry/tunnel.py` 传输批量隧道报文；
  - `device.error`：结构化、无隐私脱敏的端侧异常与重启诊断上报。
- **独立配网与纯自主令牌体系**：在 `hub/src/botbod_hub/provisioning/service.py` 建设独立配网认证服务，严格遵循 `spec/bbp-lite/v1/provisioning.schema.json`，暴露 `POST /device_token/mint`、`POST /device_token/refresh` 与 `GET /device/bots` 三个统一端点。全链路彻底切为纯自主 `bbsdk_`（配网引导令牌）、`bbdt_`（设备访问令牌）与 `bbrt_`（一次性原子轮转刷新令牌）前缀体系，彻底剔除历史兼容前缀解析。

### 2. 纯自主超低功耗蓝牙协议与挂件伴侣生态（`BBP-BLE/1.0`）

- **自主空口协议与密码学规范**：新建 `spec/bbp-ble/v1/` 规范与跨语言确定性测试向量 `spec/test-vectors/vectors/bbp_ble_frames.json`，定义自主 128 位 GATT 主服务与三类特征 UUID（广播前缀 `"BotBod-"`）、4 字节网络序紧凑帧头（魔数 `"BB"`）、10 种帧类型与 7 种手势枚举；采用 RFC 5869 `HKDF-SHA256 + HMAC-SHA256` 双向设备证明（`bb-ble-auth-v1`）与 `AES-256-GCM` 会话载荷密封（`bb-ble-seal-v1`，12 字节单调序号随机数向量叠加设备与帧头关联认证数据）。
- **独立挂件固件与手机伴侣中继核**：
  - `firmware/botbod-zephyr/` 重建为纯 C99 零堆分配独立 Zephyr 工程（含按键防抖、审批超时闭锁、双按切智能体、离线环形缓冲与 `scripts/check_firmware_safety.py` 嵌入式 C 静态安全扫描）；
  - `companion/` 全面升级为 `BBP-BLE/1.0 ↔ BBP-Lite/1.0` 纯自主伴侣中继核，落实离线音频三层完整性校验、原子落盘、实时推键抢占与审批故障闭锁。

### 3. 独立自主 ESP32 原生固件（`firmware/botbod-esp32/`）

- **标准原生 ESP-IDF 6.0.3 工程**：彻底告别外部包装与符号拦截，建立原生 ESP-IDF 6.0.3 独立工程与统一板级抽象层 `main/board_hal.h`，首发完整落地微雪标杆硬件 Waveshare ESP32-S3-Touch-AMOLED-1.75C（板卡标识 `botbod-waveshare-s3-175c`，版本号 `0.2.0`）。
- **仓内模块直连复用**：
  - `components/bbp_lite` 直接挂载本仓零堆分配 C99 协议核 `firmware/bbp-lite-4g/`，实现跨 ESP32 富终端与 4G Cat.1 轻终端的协议核同源复用；
  - `components/botbod_bbhd` 集成 466×466 点对点视网膜热区引擎 `botbod_bbhd_engine` 与零依赖像素解码器 `botbod_bbpix`；
  - `components/botbod_core` 承载纯 C99 四合一串口配网自激活逻辑与 466×466 圆屏三态审批核（4 项队列、TTL 超时闭锁、BOOT 允许 / PWR 拒绝双边沿清洗）；
  - 分区表基址延续 `0x10000`，严守 `[0x11000, 0x1D000)` NVS 禁写保护与双 4 MB OTA 回滚槽，并解除旧控制面仅限 443 端口的硬约束（生产推荐 HTTPS/WSS 443，同时兼容内网自定义端口联调）。

### 4. 纯自主原创视觉资产管线（`firmware/assets/`）

- **自主像素与超清格式**：构建零外部依赖纯 Python 像素打包与校验模块 `pixel_pack.py`，输出 64 字节固定头部、双 IEEE CRC32 校验的 `BBPIX01` 资源包（`dist/botbod_{idle,64,96}.bbpix`）；延续并完善 13 层零接缝 466×466 @ 30 FPS 视网膜热区包 `BBHD01`（`dist/starling_fluff_466.bbhd`）及自主容器校验管线 `BBAV01`，以纯 Python 完成 H.264 Annex-B 与 SPS 比特流深度校验，全链路零 GPL 编码依赖。

### 5. 品牌中立北向伴侣桥与网页端自主化

- **北向本地伴侣适配器重建**：将旧特定品牌插件重构为品牌中立的 `adapters/local-companion/`（包名 `botbod-adapter-local-companion`，插件标识 `local-companion`，成熟度 `companion-sdk`，不进入默认发行配置）。通过环境变量 `BOTBOD_LOCAL_COMPANION_SOCKET_PATH`（默认 `/run/botbod-companion/companion.sock`）以单行 NDJSON 协议连接用户本机自部署守护进程，物理零外网直连、零默认凭据。
- **网页烧录台与五页控制台自主化**：`web/boards.json` 收录的 24 款开发板全部统一为纯自主 `botbod-*` 与品牌中立标识，首位标杆为 `botbod-waveshare-s3-175c`，刷机产物目录迁至 `web/firmware/botbod-waveshare-s3-175c/`，控制台南向默认通道切为 `bbp_lite`。

## 四、合规门控收紧与长期治理影响

- **全仓零豁免合规门控**：`scripts/check_compliance.py` 移除旧子模块目录排除规则及特定品牌目录豁免白名单，对仓库全部受管目录执行零例外的五项合规反回流扫描（非开源形象资产、品牌唤醒词、公开测试私钥双指纹、GPL 视频编码依赖、专有个人令牌与域名）。
- **正面收益**：南向协议、固件、视觉资产、蓝牙中继与网页控制台实现 100% 自主演进闭环；跨平台协议核同源共享，大幅降低维护复杂度与联调门槛。
- **工程纪律要求**：后续接入新硬件开发板时，须统一在 `firmware/botbod-esp32/main/` 遵循 `board_hal.h` 扩展板级实现，并在 `web/boards.json` 以 `botbod-*` 或中性板卡标识登记，同时持续通过全仓跨语言测试向量与合规门控验证。
