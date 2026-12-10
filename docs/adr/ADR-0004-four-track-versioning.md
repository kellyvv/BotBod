# ADR-0004：四轨独立版本治理与演进纪律

- **状态**：已演进（依据 [ADR-0005 全面自主化演进](ADR-0005-full-autonomy-strip-muse.md) 升级：轨道一由旧上游子模块基线演进为“合规与工具链基线轨道”，轨道二与轨道四同步映射至纯自主协议与原生固件路径）
- **日期**：2026-12-03（2026-12-06 依据 ADR-0005 更新四轨实盘映射）
- **关联文档**：[ADR-0005 全面自主化演进](ADR-0005-full-autonomy-strip-muse.md) | [硬件板卡与烧录指南](../guides/board-flashing.md)

> **演进提示（2026-12-06）**：仓库按 [ADR-0005](ADR-0005-full-autonomy-strip-muse.md) 移除外部只读子模块与旧包装工程后，四轨独立治理的思想保持不变，轨道一演进为“合规与工具链基线轨道”，其余三轨的真实目录、契约与持续集成路径分片已全面切换至纯自主技术栈。

## 一、问题背景

BotBod 单一代码仓库内同时并存四种更新频率与稳定性要求截然不同的软件资产：全仓合规门控与底层工具链锁定、跨语言不可变协议契约、敏捷迭代的中枢与北向适配器，以及需要高可靠性与防变砖保障的自主嵌入式固件与网页烧录台。如果全部使用单一统一版本号锁死发布，将导致每次云端适配器微调都触发固件重新编译测试，或底层依赖升级打乱协议兼容性承诺。

## 二、现行四轨独立版本治理模型

### 1. 轨道一：合规与工具链基线轨道（演进自原上游基线轨道）

- **版本标识与锁定件**：由 `scripts/check_compliance.py` 合规规则集、Python 依赖锁定文件 `uv.lock` / `requirements.lock` 与 ESP-IDF 组件锁定文件 `firmware/botbod-esp32/dependencies.lock` 共同锚定（不再维护任何外部只读子模块）。
- **演进纪律**：
  - 任何底层工具链（Python 3.12、ESP-IDF `>= 6.0.3`、Zephyr 工具链或受管组件）升级前，必须在隔离分支依次通过全仓零豁免五项合规门控、跨语言测试向量对拍及主机侧回归测试；
  - 严禁引入 GPL 协议视频编码组件、公开测试私钥、非开源形象资产或外部专有品牌回流代码。

### 2. 轨道二：协议契约轨道

- **版本标识**：`spec/bbp-lite/v1`（含核心信封、音频帧头、富终端扩展 `extensions.schema.json` 与自主配网 `provisioning.schema.json`）、`spec/bbp-ble/v1`、`spec/adapter-abi/v1` 与 `spec/mcp-physical/v1`。
- **演进纪律**：
  - 所有线协议、空口帧与工具契约均以 `spec/` 目录内的 JSON Schema、接口规范与 `spec/test-vectors/` 跨语言确定性测试向量为唯一真相源；
  - 同主版本号内仅允许向后兼容的增补字段，接收端必须忽略未知扩展字段；
  - 任何破坏性结构调整必须提前提交新的架构决策记录，并保留新旧版本并行共存窗口。

### 3. 轨道三：中枢与适配器轨道

- **版本标识**：中枢核心遵循 `hub-v0.x.y`，各北向插件（`grok-bot`、`local-companion`、`openai-dots`、`bytedance-xiaodou`、`coze`）遵循独立语义化标签 `adapter-<name>-v0.x.y`。
- **演进纪律**：
  - 每个插件在 `manifest.json` 中显式声明所支持的 `compatible_hub` 版本区间；
  - 中枢启动加载插件时执行版本兼容校验，单家云端接口升级或修复仅需发布对应适配器微版本，零波及中枢及同行插件。

### 4. 轨道四：纯自主固件、视觉资产与烧录轨道

- **版本标识与实盘路径**：
  - 原生 ESP32 固件 `firmware/botbod-esp32/version.txt`（当前基线 `0.2.0`，标签 `fw-esp32-v0.x.y`）；
  - 独立 Zephyr 蓝牙挂件固件 `firmware/botbod-zephyr/version.txt`（当前基线 `1.0.0`，标签 `fw-zephyr-v1.x.y`）；
  - 4G Cat.1 纯 C99 协议核 `firmware/bbp-lite-4g/`、原创视觉资产管线 `firmware/assets/`（`BBPIX01` / `BBHD01` / `BBAV01`）、手机伴侣中继核 `companion/` 与网页烧录控制台 `web/`（产物输出至 `web/firmware/botbod-waveshare-s3-175c/`）。
- **演进纪律**：
  - 固件层面保持“薄而稳”，核心业务逻辑留在自托管中枢，端侧仅保留硬件驱动、安全门控、音频采集播放、自主视觉渲染与物理审批交互；
  - 严守双 4 MB OTA 回滚保护、`0x10000` 分区表与 `[0x11000, 0x1D000)` NVS 禁写红线，网页烧录台逐分区写入并严格跳过 NVS 分区。

## 三、四轨与持续集成路径分片映射

仓库通过 `.github/workflows/` 五份按路径精准触发的工作流保障四轨独立门禁互不拖累：

| 工作流文件 | 覆盖轨道与触发路径 | 门禁职责 |
|---|---|---|
| `compliance.yml` | 轨道一（全仓所有路径） | 强制运行全仓零豁免五项合规剥离扫描、工作流 YAML 校验及合规单元测试 |
| `spec.yml` | 轨道二（`spec/**`、`pyproject.toml`） | 校验全部 JSON Schema 合法性并运行 `BBP-Lite/1.0`、`BBP-BLE/1.0`、适配器、物理 MCP 与审计账本确定性向量测试 |
| `hub.yml` | 轨道三中枢（`hub/**`、`spec/**`） | 执行中枢代码风格检查、配网认证与 `BBP-Lite/1.0` 网关单元测试及契约对拍 |
| `adapters.yml` | 轨道三插件（`adapters/**`、`spec/adapter-abi/**`、`spec/mcp-physical/**`） | 校验全部适配器（含 `local-companion`）清单合规性及离线仿真测试 |
| `firmware-web.yml` | 轨道四（`firmware/**`、`companion/**`、`web/**`、`deploy/**`） | 执行原生 ESP32 与 Zephyr 固件主机侧测试及静态安全扫描、`BBPIX01`/`BBHD01` 视觉资产校验、`bbp-lite-4g` 协议核测试、伴侣中继测试与网页烧录台离线测试 |
