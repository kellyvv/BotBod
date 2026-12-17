# BotBod Skydive for Mac 桥接适配器

本插件为 **BotBod** 的纯自主、可选北向适配器（许可证 `Apache-2.0`，成熟度 `companion-sdk`，**默认不随中枢自动加载**，仅在用户显式启用后生效）。插件通过 macOS 原生桥接核与 `Skydive for Mac` 协同工作，支持原生语音会话联动、桌面任务派发与终端实体按键审批，并支持**三种部署模式**：

| 模式 | `transport_mode` | 适用场景 | 中枢运行平台 | 凭据策略 |
| --- | --- | --- | --- | --- |
| 云端反向加密长连 | `reverse_ws` | 云端常驻中枢 + 远端/家里/云端 Mac（Mac 无需公网地址） | Linux / macOS | 仅放行单个 `edge_token` 被动校验入站 Bearer |
| 本机原生直连 | `stdio`（默认） | 中枢与 Skydive 运行在同一台 Mac 上 | 仅 macOS | 严格零凭据 |
| 本机 Docker 桥接 | `unix_socket` | Mac 宿主机跑桥接核，中枢运行在同机容器内 | 容器 / macOS | 严格零凭据 |

## 一、安全与合规边界

1. **核心包零第三方网络依赖**：插件核心 `dependencies` 仅包含 `botbod-adapter-sdk` 与 `pydantic`（可在 Linux 持续集成与云端中枢中零额外依赖安装）；仅 Mac 端反向出站代理 `relay.py` 按需使用可选依赖 `[relay]`（`websockets>=14.0`）。
2. **分级凭据最小化**：
   - `stdio` 与 `unix_socket` 模式保持**严格零凭据**，传入任何凭据键名（含 `edge_token` 及 `BOTBOD_SKYDIVE_MAC_EDGE_TOKEN`）立即脱敏拒绝。
   - `reverse_ws` 模式仅放行顶层 `edge_token`（32～256 个非空白字符，清单标记 `writeOnly: true`，在 `repr` 与默认序列化中隐藏）用于校验远端 Mac 的 `Authorization: Bearer` 反向长连；仍拒绝 `password`、`api_key`、`secret`、`access_token` 等其他凭据字段。
3. **中枢绝不主动外连**：无论处于何种模式，适配器与中枢均拒绝配置远程 URL（`http://`、`https://`、`ws://`、`wss://`、`tcp://` 等）。在 `reverse_ws` 模式下，仅由 Mac 端 `relay.py` 主动向外发起加密 `wss://` 连接。
4. **严禁 URL 查询参数传令牌**：`relay.py` 与中枢 `WS /ws/edge/v1/{bot_id}` 均拒绝含 `token`、`access_token`、`auth`、`authorization`、`api_key` 查询参数或嵌入式 `user:pass@` 的地址；明文 `ws://` 仅在显式启用 `--allow-insecure-loopback` 且主机严格为 `127.0.0.1`、`localhost` 或 `::1` 时允许用于本机联调。
5. **零私有数据库读取**：适配器不直接访问或解析 Skydive 或宿主应用的私有数据库与本地密钥文件，全部交互均经由原生桥接核的受控单行 NDJSON 协议完成。
6. **敏感信息前置拦截**：发往 Skydive 前自动检测密码、口令、验证码、OTP、短信码、银行卡、接口密钥及 `sk_` / `sk-` / `Bearer` 等内容，命中后直接拦截并返回脱敏中文提示，绝不透传原文。
7. **已提交禁重试铁律**：只要原生桥接核回报 `submitted=true`（或 `run_task` 发出后断连/超时无法确认是否已落地），适配器强制将 `AdapterError.retryable` 置为 `false`，并提示用户先核对桌面实际状态，杜绝重复点击或重复提交。仅当 `submitted=false` 且错误类型为 `busy` 或 `lock_busy` 时才允许标记可重试。

## 二、编译 macOS 原生桥接核

在运行 Skydive 的 macOS 主机上先编译配套的原生桥接核：

```bash
cd adapters/skydive-mac/native/macos
./build.sh
```

默认产物路径为 `adapters/skydive-mac/native/macos/build/botbod-skydive-host`。如需验证二进制与权限（纯只读，不会触发语音或任务），可执行：

```bash
./build/botbod-skydive-host --self-check
```

## 三、模式一：云端常驻中枢 + Mac 反向加密长连（`reverse_ws`）

该模式下，云端 Linux/Docker 中枢通过 `WS /ws/edge/v1/{bot_id}`（子协议 `botbod-edge.v1`）被动等待 Mac 代理连入。中枢启动并调用 `subscribe_events` 后会立即注册反向通道，无需等待首条语音指令即可接受 Mac 连接；若 Mac 断连，云端会自动将挂起的 `run_task` 标记为 `submitted=true, retryable=false`，并把残留的伴随监听态复位回 `idle`。

### 1. 生成高熵边缘令牌

```bash
openssl rand -base64 36
```

### 2. 配置云端中枢

在中枢配置中启用 `skydive-mac`（或在 Web 控制台对应的 `writeOnly` 表单项中填入 `edge_token`），也可以通过环境变量 `BOTBOD_SKYDIVE_MAC_EDGE_TOKEN` 注入而不在配置文件落盘：

```json
{
  "bots": {
    "enabled_bots": ["skydive-mac"]
  },
  "adapters": {
    "skydive-mac": {
      "transport_mode": "reverse_ws",
      "reply_mode": "shortcut",
      "require_approval_for_write": true
    }
  }
}
```

### 3. 在 Mac 端保存令牌并安装代理依赖

```bash
mkdir -p "$HOME/Library/Application Support/BotBod"
printf '%s\n' '<替换为上一步生成的令牌>' > "$HOME/Library/Application Support/BotBod/skydive-edge.token"
chmod 600 "$HOME/Library/Application Support/BotBod/skydive-edge.token"

# 安装 Mac 端可选依赖 websockets>=14.0
.venv/bin/pip install -e "./adapters/skydive-mac[relay]"
```

### 4. 先做单次连通性测试（`--once`）

`--once` 仅校验加密握手、Bearer 鉴权与一次 `edge_ping` / `edge_pong` 心跳，不会启动或操作 Skydive：

```bash
.venv/bin/python -m botbod_adapter_skydive_mac.relay \
  --hub-url wss://hub.example.com/ws/edge/v1/skydive-mac \
  --token-file "$HOME/Library/Application Support/BotBod/skydive-edge.token" \
  --once
```

### 5. 使用 `launchd` 配置开机常驻（推荐）

由于 Skydive 与辅助功能接口要求图形桌面会话，请务必使用用户级 `LaunchAgent` 并保留 `LimitLoadToSessionType = Aqua`：

```bash
cp adapters/skydive-mac/native/macos/dev.botbod.skydive-relay.plist.example \
   ~/Library/LaunchAgents/dev.botbod.skydive-relay.plist
# 编辑 plist，替换所有 /PATH/TO/... 与 hub.example.com，确保仅引用 --token-file
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/dev.botbod.skydive-relay.plist
```

停用与卸载命令：

```bash
launchctl bootout "gui/$(id -u)/dev.botbod.skydive-relay"
```

### 6. 云端无麦 Mac 部署（`--disable-voice`）

对于机房或云端托管、未接麦克风的 Mac，可在启动代理或 `plist` 中追加 `--disable-voice`：代理会在本机直接拦截 `start_voice` 并返回 `voice_disabled`（云端映射为 `UNSUPPORTED_CAPABILITY` 且不可重试），同时保留桌面任务与状态查询能力。反之，若仅希望语音联动而不允许桌面派单，可追加 `--disable-tasks`。

### 7. 多台 Mac 自定义实例

中枢的 `edge_bridge` 按 `bot_id` 隔离通道（同一 `bot_id` 强制单活，新连接会以关闭码 `4001` 替换旧连接）。若需同时接入多台 Mac（例如 `skydive-mac-office` 与 `skydive-mac-cloud`）：

1. 在中枢为每台 Mac 创建独立的 `skydive-mac` 自定义实例，分配不同的 `bot_id` 与**各自独立**的 `edge_token`，并均设为 `transport_mode: "reverse_ws"`。
2. 在每台 Mac 上复制一份不同 `Label` 的 `launchd` 配置文件，分别连接各自的端点：
   - 办公室 Mac：`wss://hub.example.com/ws/edge/v1/skydive-mac-office`（`--edge-id mac-office`）
   - 云端 Mac：`wss://hub.example.com/ws/edge/v1/skydive-mac-cloud`（`--edge-id mac-cloud --disable-voice`）

## 四、模式二：本机原生直连（`stdio`）

中枢与 Skydive 在同一台 Mac 上运行时，保持默认 `stdio` 即可，适配器会自动拉起并管理 `botbod-skydive-host` 子进程：

```json
{
  "bots": {
    "enabled_bots": ["skydive-mac"]
  },
  "adapters": {
    "skydive-mac": {
      "transport_mode": "stdio",
      "reply_mode": "shortcut",
      "require_approval_for_write": true
    }
  }
}
```

## 五、模式三：本机 Docker 容器桥接（`unix_socket`）

当云端中枢以 Docker 容器运行在同台 Mac 上时，可在 macOS 宿主机图形会话内启动桥接核监听 Unix 域套接字，再将该套接字目录挂载到容器中：

```bash
# 1. 在 macOS 宿主机运行
mkdir -p "$HOME/Library/Application Support/BotBod/run"
chmod 700 "$HOME/Library/Application Support/BotBod/run"
./adapters/skydive-mac/native/macos/build/botbod-skydive-host \
  --socket "$HOME/Library/Application Support/BotBod/run/skydive.sock"
```

```json
{
  "bots": {
    "enabled_bots": ["skydive-mac"]
  },
  "adapters": {
    "skydive-mac": {
      "transport_mode": "unix_socket",
      "socket_path": "unix:///run/botbod/skydive.sock",
      "require_approval_for_write": true
    }
  }
}
```

## 六、配置项与代理参数说明

### 适配器配置项

所有配置项均支持通过 `BOTBOD_SKYDIVE_MAC_<大写字段名>` 环境变量兜底（显式插件配置优先级高于环境变量）。

| 配置项 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `transport_mode` | `stdio` \| `unix_socket` \| `reverse_ws` | `stdio` | 与原生桥接核的通信模式 |
| `edge_token` | 字符串（32～256，`writeOnly`） | 无 | 仅 `reverse_ws` 模式必填；`stdio`/`unix_socket` 下传入会被拒绝 |
| `host_binary_path` | 字符串（可选） | 自动探测 | 原生桥接核可执行文件绝对路径（`reverse_ws` 下无需填写） |
| `socket_path` | 字符串（可选） | 无 | 本机 Unix 域套接字绝对路径或 `unix:///` 路径；`unix_socket` 模式必填 |
| `reply_mode` | `shortcut` \| `panel` | `shortcut` | 原生桥接核回传答复模式 |
| `keep_open` | 布尔值 | `true` | 任务完成后是否保持 Skydive 窗口打开 |
| `launch_if_needed` | 布尔值 | `true` | 目标应用未运行时是否自动拉起 |
| `restore_host_focus` | 布尔值 | `true` | 执行结束后是否尝试恢复宿主应用焦点 |
| `require_approval_for_write` | 布尔值 | `true` | 命中写、提交、破坏或外发关键词时是否强制终端审批 |
| `approval_timeout_s` | 数值（10～300） | `90` | 审批等待超时秒数，超时按故障闭锁自动拒绝 |
| `task_timeout_s` | 数值（10～300） | `90` | 单次桌面任务执行超时秒数（外层预留 60 秒余量） |
| `request_timeout_s` | 数值（2～60） | `20` | 健康检查、状态查询与启停控制请求超时秒数 |
| `host_bundle_id` | 字符串 | `com.openai.codex` | 宿主应用包标识符 |
| `skydive_bundle_id` | 字符串 | `com.openai.sky.dive` | Skydive 应用包标识符 |
| `team_identifier` | 字符串 | `2DC432GLL2` | 目标应用代码签名团队标识符 |
| `allow_unverified_host` | 布尔值 | `false` | 是否跳过代码签名团队校验（仅限受控排障） |

### Mac 边缘代理命令行参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--hub-url` | 必填 | 云端中枢 `wss://.../ws/edge/v1/{bot_id}` 地址 |
| `--token-file` | 无 | 从本地文件读取令牌（优先于 `--token-env`，建议 `chmod 600`） |
| `--token-env` | `BOTBOD_SKYDIVE_EDGE_TOKEN` | 读取令牌的环境变量名 |
| `--mode` | `stdio` | 本机桥接模式：`stdio` 或 `unix_socket` |
| `--host-binary` | 自动探测 | `stdio` 模式下原生桥接核路径 |
| `--socket-path` | 无 | `unix_socket` 模式下本机套接字路径 |
| `--edge-id` | 清洗后主机名 | 上报给中枢的非敏感节点标识 |
| `--heartbeat-s` | `20` | `edge_ping` 心跳间隔秒数（`0` 表示禁用） |
| `--allow-insecure-loopback` | 关闭 | 允许连接 `127.0.0.1` / `localhost` / `::1` 的 `ws://`（仅本机联调） |
| `--disable-voice` | 关闭 | 在本机拦截 `start_voice` 并返回 `voice_disabled` |
| `--disable-tasks` | 关闭 | 在本机拦截 `run_task` 并返回 `tasks_disabled` |
| `--once` | 关闭 | 仅执行单次握手与心跳测试后退出 |

## 七、协作模式与生命周期

1. **原生语音会话唤醒**：空载唤醒（如 `user_intent_summary` 含 `session_wake`）或说出“打开语音”“陪我看屏幕”“start voice”等指令时，适配器调用 `start_voice`，播报提示并完成 `task_done`，待中枢回到空闲态后再发射不带 `task_id` 的 `agent_status(state="listening", detail="companion_voice_active")`。当桌面端推送 `state_changed` 回到 `idle` 或 `closed`（含 `reverse_ws` 断连）时，自动补发 `agent_status(state="idle", detail="companion_voice_idle")`。
2. **停止与退出**：说出“停止”“关闭”“别听了”“stop”等指令时，先取消活跃任务与挂起审批，再调用 `stop` 并同步回 `idle`；若明确说出“退出 Skydive 应用”或“完全关闭”，附带 `quit=true`。
3. **只读桌面派单**：未命中写操作关键词的任务默认判定为低风险，无需审批，并在指令末尾自动追加只读护栏：“仅观察并回答，不要点击、输入、修改或提交任何内容。”执行期间桥接核推送的 `stage` 事件会实时映射为 `agent_status(state="thinking")`。
4. **高风险写操作与实体审批**：命中发送、删除、付款、提交、发布、登录、安装、卸载、关机等关键词且开启 `require_approval_for_write` 时，适配器生成 UUID4 `approval_id` / `interaction_id`、40 字符高熵 `nonce_token` 与 `expires_at_ms`，发送 `approval_prompt` 后挂起等待。批准且校验通过后才进入串行锁调用 `run_task`；拒绝、取消或超时均故障闭锁，绝不调用桥接核。

## 八、权限要求与使用限制

- **平台限制**：`stdio` 与 `unix_socket` 模式在非 macOS 平台上健康检查返回 `unavailable`、派发返回 `UNSUPPORTED_CAPABILITY`；`reverse_ws` 模式支持运行在 Linux 云端中枢上，若远端 Mac 尚未连入则返回 `unavailable` 并提示连接路径，连入后在详情中附带脱敏的 `edge_id`。
- **系统隐私权限**：需要在 macOS“系统设置 -> 隐私与安全性”中为运行中枢或代理/桥接核的宿主授予**辅助功能**（含输入事件投递）与**自动化**权限；缺少权限或锁屏时健康检查返回 `unavailable`。
- **首次引导态**：若 Skydive 尚未完成首次引导或尚未启动（但宿主与权限齐备），健康检查返回 `degraded`。
- **重连退避与关闭码**：`relay.py` 断连后按 `1s -> 2s -> 4s ...`（上限 `30s`）指数退避重连；收到关闭码 `1008`（鉴权失败）或 `4003`（令牌轮转）时直接退避 `30s` 并打印脱敏提示。
- **实时音频流未开启**：本插件直接复用 Skydive 原生语音，清单中 `realtime_voice` 为 `false`，调用 `open_voice_stream` 会返回 `UNSUPPORTED_CAPABILITY`。
- **指令长度上限**：单次派发指令（含自动追加的只读护栏）的 UTF-8 字节上限为 `7000` 字节。
