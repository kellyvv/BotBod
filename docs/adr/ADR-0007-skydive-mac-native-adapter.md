# ADR-0007：独立北向插件边界内纯自主实现 Skydive for Mac 适配与通用语音唤醒路由

- **状态**：已采纳（遵循 [ADR-0003](ADR-0003-asymmetric-mcp-and-adapters.md) 不对称双向通道与 [ADR-0006](ADR-0006-muse-northbound-adapter-and-r5-boundary.md) 核心零侵入隔离范式）
- **日期**：2026-12-16
- **关联文档**：[ADR-0001](ADR-0001-upstream-submodule-and-compliance.md) | [ADR-0003](ADR-0003-asymmetric-mcp-and-adapters.md) | [ADR-0005](ADR-0005-full-autonomy-strip-muse.md) | [ADR-0006](ADR-0006-muse-northbound-adapter-and-r5-boundary.md)

## 一、背景与动机

ChatGPT 桌面端内置的 Skydive 是 macOS 26 及以上版本的实时视听桌面协作能力，截至当前未公开独立远程 API、AppleScript 字典或 URL Scheme。开源社区项目 `skydive-mac-cli` 验证了通过 macOS 无障碍接口、官方签名校验与进程定向事件驱动 Skydive 的可行性，但其面向无头命令行，存在启动即强制关闭语音、单次短命进程无状态推送、硬编码英文标签、以及默认读取未公开本地 SQLite 数据库等局限。

为让 BotBod 实体硬件用户能够**通过语音直接开启、同步与停止 Skydive 交互**，同时严格保持仓库 100% 纯自主开源（Apache-2.0）、零第三方子模块/外部二进制依赖与跨平台中枢纯净性，本文确立在 BotBod 自有架构内纯自主实现 `adapters/skydive-mac/` 及配套品牌中立通用中枢能力的边界。

## 二、核心决策

### 1. 不套壳外部 CLI，纯自主双层插件落位

- 在 `adapters/skydive-mac/` 新增独立 `Adapter-ABI/1.0` 北向插件包（包名 `botbod-adapter-skydive-mac`，标识 `skydive-mac`），采用**跨平台 Python 适配层 + macOS 原生 Swift 常驻桥接核**双层结构：
  - **Python 适配层**（`src/botbod_adapter_skydive_mac/`）：仅依赖 `botbod-adapter-sdk` 与 `pydantic`，零外网网络库、零 macOS 私有依赖，确保 Linux 持续集成与全离线单元测试可完整运行；
  - **macOS 原生常驻桥接核**（`native/macos/`）：纯 Swift 实现，仅链接苹果公开系统框架（`Foundation`、`AppKit`、`ApplicationServices`、`Security`、`Carbon.HIToolbox`），不提交二进制进仓库，由 `build.sh` 在 macOS 本机编译至被 `.gitignore` 忽略的 `build/` 目录；
  - **可替换传输抽象与三种部署形态**：`SkydiveTransport` 同时支持：
    1. **本机子进程**（`stdio`，默认）：适合 macOS 原生自托管中枢，零凭据、零外网、开箱即用；
    2. **本机 Unix 域套接字**（`unix_socket`）：适合本机 Docker 中枢挂载宿主机 `botbod-skydive-host --socket`；
    3. **云端常驻反向加密长连**（`reverse_ws`）：适合云端 Linux / Docker 常驻中枢；Mac 端运行轻量代理 `botbod_adapter_skydive_mac.relay`（可配 `launchd` 登录态常驻），无需公网 IP 或开放入站端口，主动经加密 `WSS` + `Authorization: Bearer` 高熵令牌连向中枢通用边缘端点 `/ws/edge/v1/{bot_id}`；未来若官方开放独立接口，可零迁移替换。
- 插件成熟度锁定为 `companion-sdk`，未在配置中显式启用时由 `PluginLoader` 跳过自动加载，零内置凭据；`stdio` 与 `unix_socket` 模式下物理零外网直连且拒绝凭据字段，`reverse_ws` 模式下仅接受 `writeOnly: true` 的高熵 `edge_token`（≥ 32 字符）用于校验被动反向连入，中枢本身不主动外连。

### 2. 核心与固件零特判，通用能力全生态复用

- `hub/src/botbod_hub/core/`、南向网关 `gateways/bbp_lite/` 与嵌入式固件**严禁**出现 `skydive` 条件分支。
- 面向语音交互补齐的四项能力全部抽象为品牌中立的通用能力：
  1. **布尔扩展能力 `session_wake`**：利用 `Adapter-ABI/1.0` 既有 `capabilities` 布尔扩展键（`additionalProperties: {"type": "boolean"}`），允许支持本地交互会话的适配器声明空载唤醒能力；
  2. **结构化语音路由 `parse_voice_routing`**：在保持既有 `match_voice_alias() -> str | None` 与普通适配器单轮原文透传向后兼容的前提下，统一区分单轮点名（对声明 `session_wake` 或 `strip_voice_prefix` 能力的适配器剥离前缀）、持久切换（调用 `switch_bot`）、会话唤醒/停止前缀与“退回默认”；
  3. **显式在途回合取消**：不改变第四阶段既有四句控制指令边界，仅在用户明确说出“停止/终止/取消当前操作”且存在活跃适配器在途回合时调用 `cancel_turn`；
  4. **南向网关伴随监听态与单轮切流隔离**：复用冻结原语 `turn.ack` 的合法 8 态枚举 `listening` 同步适配器上报的外部原生语音伴随态（排除内部录音重复事件），且单轮点名 `bot_switched(reason="voice_alias")` 不覆写硬件 NVS 持久化默认角标；
  5. **通用北向边缘反向桥接网关**（`core/edge_bridge.py` + `WS /ws/edge/v1/{bot_id}`）：复用中枢现有监听端口与 TLS/隧道，采用 SHA-256 摘要与常数时间比对校验 `Authorization: Bearer` 令牌，严禁 URL 查询参数传令牌，单帧上限 4 MiB，强制同 `bot_id` 单活（替换 `4001`、令牌轮转 `4003`），支持任意声明 `edge_bridge: true` 的适配器与多台远端边缘主机接入。

### 3. 安全、隐私与合规红线

- **严禁读取未公开私有存储**：本插件不引入 `SQLite3`，不读取 Skydive 本地未公开任务数据库（`primary.sqlite3`），亦不读取任何私有凭据或回执文件；有界文本任务默认通过自研轻量悬浮回传面板与临时热键（提交前自动降级、绝不自动重发）收回答案，不在 Skydive 任务标题中留存明文内容。
- **物理主权不变式**：`start_voice` 仅响应用户亲自按实体键或显式点击触发的入站回合，绝不允许云端事件静默开麦；高风险桌面写操作默认触发 `approval_prompt` 经实体按键确认，超时或拒绝一律故障闭锁；密码、验证码、密钥类敏感内容在适配层前置拦截。
- **官方签名校验与防盲点**：原生桥接核通过 `SecCodeCheckValidity` 校验宿主（`com.openai.codex`，优先已运行及内含 `Skydive.app` 的最高版本）与 `Skydive.app`（`com.openai.sky.dive`）的团队签名（支持配置覆写）；对不支持 `AXPress` 的宿主按钮（兼容中文 `打开 Skydive` 与英文 `Open Skydive`）强制执行系统级 `AXUIElementCopyElementAtPosition` 命中校验后再投递点击事件；文本输入仅走 `CGEvent.postToPid` 与发前草稿校验，不触碰系统剪贴板。

## 三、演进影响与验收门禁

- `.github/workflows/adapters.yml` 自动校验 `adapters/skydive-mac/manifest.json` 并运行全离线单元测试；
- `.github/workflows/compliance.yml`（`scripts/check_compliance.py`）与 `scripts/check_i18n.py` 继续执行全仓零豁免扫描；
- 新增 `hub/tests/core/test_voice_routing_and_session_wake.py` 覆盖通用语音路由、持久切换、空载唤醒、在途回合取消、南向网关状态同步及中枢与 `SkydiveMacAdapter` 端到端闭环。
