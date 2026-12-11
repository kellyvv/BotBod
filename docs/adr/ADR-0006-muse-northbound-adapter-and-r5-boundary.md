# ADR-0006：独立北向插件边界内接入 Meta MUSE 协议的架构与合规边界决策

- **状态**：已采纳（局部增补 [ADR-0003](ADR-0003-asymmetric-mcp-and-adapters.md) 北向插件生态与 [ADR-0005](ADR-0005-full-autonomy-strip-muse.md) 的 R5 隔离边界；ADR-0005 确立的南向全面自主化与 R1～R4 零豁免红线保持 100% 不变）
- **日期**：2026-12-10
- **关联文档**：[ADR-0001](ADR-0001-upstream-submodule-and-compliance.md) | [ADR-0002](ADR-0002-dual-southbound-protocols.md) | [ADR-0003](ADR-0003-asymmetric-mcp-and-adapters.md) | [ADR-0005](ADR-0005-full-autonomy-strip-muse.md)

## 一、背景与动机

在完成 [ADR-0005](ADR-0005-full-autonomy-strip-muse.md) 全面自主化重构后，BotBod 已拥有纯自主的南向协议（`BBP-Lite/1.0` 与 `BBP-BLE/1.0`）、原生 ESP32/Zephyr 固件、原创视觉管线与多智能体中枢核心。随着用户希望将个人已配对的 Meta MUSE 智能体作为**众多云端智能体之一**接入自有 BotBod 硬件（与 Grok、Coze、OpenClaw、Dots 等并列自由切换），需要明确一条既能完整支持官方公开协议交互、又绝不破坏全仓自主架构与开源合规红线的接入路径。

## 二、核心决策

### 1. 严守双唯一协议与核心零侵入铁律

- **南向唯一**：全仓南向继续且永远只保留纯自主 `BBP-Lite/1.0` 与 `BBP-BLE/1.0`，绝不恢复 `upstream/muse-gadget-sdk/` 子模块、`.gitmodules`、`gateways/muse_wire/` 或任何外部包装固件。
- **北向唯一**：MUSE 仅作为标准 `Adapter-ABI/1.0` 独立北向插件落地于 `adapters/muse-gadget/`，与 `adapters/grok-bot/`、`adapters/coze/` 地位完全平等。
- **核心与固件零特判**：`hub/src/botbod_hub/core/`、南向网关与硬件固件严禁出现任何针对 `muse` 或 `muse-gadget` 的条件分支；为对齐丰富体验而补齐的中枢或固件能力（如真实 MP3 下行解耦、通用脱敏、原声自动朗读抑制、多选项索引透传、防 SSRF 图片拉取、锁屏拍照守卫、通用时钟控制）必须设计为品牌中立的通用能力供全生态复用。

### 2. 纯自主协议实现与许可证纯净性

- `adapters/muse-gadget/` 仅基于仓库既有开源依赖（`cryptography`、`websockets`、`httpx`、`pydantic`、`pillow`）与 Python 标准库以 Apache-2.0 纯自主实现公开协议交互，严禁引入 GPL 编码库、非开源动画形象、私有品牌唤醒词模型或公开开发测试私钥。
- 插件成熟度强制锁定为 `companion-sdk`，不进入默认自动加载清单，零内置凭据，须由用户显式配置个人配对凭证后启用。

### 3. R1～R4 全仓零改动，R5 精准最小面隔离修订

- **R1、R2、R3、R4 及符号链接防穿透守卫**：全仓零改动、零豁免，继续覆盖包括 `adapters/muse-gadget/` 在内的仓库全部受管目录。
- **R5 真实令牌与短前缀全仓零容忍**：全仓（含 `adapters/muse-gadget/` 与 `docs/`）继续零容忍拦截疑似真实个人服务令牌硬编码及非治理场景专有令牌短前缀。
- **R5 专有端点域名精准条件放行**：
  - 核心域、南向域、固件域、伴侣中继域、协议契约域、前端域及其他所有插件目录（含历史 `adapters/meta-muse/`）继续全量拦截全部 4 个专有域名；
  - 仅在 `adapters/muse-gadget/` 精确路径段边界内，精准放行官方对接所必需的 **2 个可配置默认端点域名**（`api.muse.ai` 与 `hatch.metaaivm.com`），并由静态结构门禁强制校验 `manifest.json` 必须暴露对应的可覆写配置字段（`api_url_v2`、`noise_host`）、成熟度严格锁定 `companion-sdk`、全部令牌字段标注 `writeOnly: true`；其余非必需历史域名（`gadgets.muse.ai`、`hatch-api.meta.ai`）继续在全仓非治理位置拦截。

### 4. 物理主权与隐私安全红线不退让

- 远程图片拉取必须经中枢防 SSRF、防 DNS 重绑定与重定向逐跳校验沙箱完成，严禁硬件直连外部地址。
- 远程拍照必须经过本地授权白名单、锁屏态强制拒绝、可选物理按键确认与硬件指示灯亮灯强校验，且图像 Base64（含 `data_b64` 与 `data_base64`）严禁落入日志与审计账本。
- 严禁任何形式的远程静默开麦；一次性刷新令牌必须加锁并 `0600` 原子持久化，防止热重载回退覆写导致配对失效。

## 三、演进影响与验收门禁

- `scripts/check_compliance.py` 同步落实最小化 R5 隔离规则及 `adapters/muse-gadget/` 故障闭锁结构边界校验，配套补齐 `scripts/tests/test_check_compliance.py` 7 组正反例回归测试，纳入 `.github/workflows/compliance.yml` 强制门禁。
- `.github/workflows/adapters.yml` 自动覆盖 `adapters/muse-gadget/manifest.json` 契约校验与离线仿真单元测试。
