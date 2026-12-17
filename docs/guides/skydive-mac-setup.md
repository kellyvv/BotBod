# Skydive for Mac 原生桥接部署指南

**简体中文** · [English](en/skydive-mac-setup.md)

本指南介绍如何通过 BotBod `v0.4.0` 新增的 **`skydive-mac`** 可选北向适配器与通用边缘反向桥接网关（`WS /ws/edge/v1/{bot_id}`），使用微雪圆屏等 BotBod 实体硬件语音唤醒、联动与控制 macOS 上的 Skydive。

<div align="center">
  <img src="../assets/skydive-bridge.png" width="100%" alt="BotBod Skydive for Mac 原生桥接与实体审批流程" />
</div>

> **架构说明**：实体硬件始终**直接连向中枢**（`/ws/bbp-lite/v1`），不会经过你的 Mac。Mac 端仅在需要唤起 `Skydive.app` 时，因为 Skydive 只能运行在 macOS 桌面且无公开云端 API，通过 `relay.py` 主动向云端中枢发起加密反向出站长连（`reverse_ws`）。Mac 关机或离线时，硬件与其他云端 AI（OpenAI Dots、Gemini、Grok 等）仍可正常使用。

---

## 一、三种开源部署模式

<div align="center">
  <img src="../assets/edge-bridge-modes.png" width="100%" alt="BotBod Skydive 三种开源部署模式" />
</div>

| 模式 | `transport_mode` | 适用场景 | 中枢平台 | 凭据策略 |
| :--- | :---: | :--- | :---: | :--- |
| **云端常驻中枢**（推荐） | `reverse_ws` | 云端 Linux / Docker 中枢 24/7 常驻，Mac 在家里/公司或云端，**无需公网 IP 或开放入站端口** | Linux / Docker / macOS | 仅校验单个 32～256 位 `edge_token`（`Authorization: Bearer`） |
| **本机原生直连** | `stdio`（默认） | 中枢与 Skydive 运行在同一台 Mac 上 | 仅 macOS | 严格零凭据、零网络 |
| **本机容器桥接** | `unix_socket` | Mac 宿主机运行原生桥接核，中枢运行在同机 Docker 容器内 | 容器 / macOS | 严格零凭据 |

---

## 二、在 macOS 上编译原生桥接核与授权

1. **前置条件**：
   - 运行 macOS 的主机（需保持登录与亮屏解锁）；
   - 已安装内含 `Skydive.app` 的宿主应用（`com.openai.codex`，适配器默认按代码签名团队标识与版本自动择优校验）；
   - 已安装 Xcode Command Line Tools（`swiftc`）与 Python 3.12。
2. **编译零第三方依赖的 Swift 原生桥接核**：
   ```bash
   cd adapters/skydive-mac/native/macos
   ./build.sh
   ```
   产物位于 `adapters/skydive-mac/native/macos/build/botbod-skydive-host`（已被 `.gitignore` 忽略）。
3. **只读自检**（不会启动或操作 Skydive）：
   ```bash
   ./build/botbod-skydive-host --version
   ./build/botbod-skydive-host --self-check
   ```
   如提示缺少 **辅助功能** 或 **输入监控 / 事件投递** 权限，请在 macOS **系统设置 → 隐私与安全性** 中按提示手动授权给运行桥接核的宿主终端/应用。

---

## 三、模式一：云端常驻中枢 + Mac 反向加密长连（`reverse_ws`）

### 1. 生成高熵边缘令牌（至少 32 字符）

```bash
openssl rand -base64 36
```

### 2. 云端中枢启用 `skydive-mac`

- **安装适配器**（核心包零第三方网络依赖，可在 Linux 云端直接安装）：
  ```bash
  uv pip install --no-deps -e ./adapters/skydive-mac
  ```
- **启用配置**（在控制台「我的 Bot」中开启 `skydive-mac` 并将令牌填入仅写字段 `edge_token`，或通过环境变量 `BOTBOD_SKYDIVE_MAC_EDGE_TOKEN` 注入，避免明文落盘）：
  ```json
  {
    "bots": { "enabled_bots": ["skydive-mac"] },
    "adapters": {
      "skydive-mac": {
        "transport_mode": "reverse_ws",
        "reply_mode": "shortcut",
        "require_approval_for_write": true
      }
    }
  }
  ```
- **反向代理白名单（如使用 Nginx）**：需放行 `WS /ws/edge/v1/{bot_id}` 并启用 WebSocket 升级与长超时，同时在网关层拒绝 URL 查询参数携带令牌：
  ```nginx
  location ~ "^/ws/edge/v1/[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$" {
      if ($args ~* "(^|&)(token|access_token|auth|authorization|api_key)=") {
          return 403;
      }
      proxy_pass http://127.0.0.1:8080;
      proxy_http_version 1.1;
      proxy_set_header Upgrade $http_upgrade;
      proxy_set_header Connection "upgrade";
      proxy_set_header Host $host;
      proxy_buffering off;
      proxy_read_timeout 3600s;
      proxy_send_timeout 3600s;
  }
  ```

### 3. Mac 端保存令牌并做单次心跳测试

```bash
mkdir -p "$HOME/Library/Application Support/BotBod"
chmod 700 "$HOME/Library/Application Support/BotBod"
printf '%s\n' '<替换为你的高熵令牌>' > "$HOME/Library/Application Support/BotBod/skydive-edge.token"
chmod 600 "$HOME/Library/Application Support/BotBod/skydive-edge.token"

# 仅 Mac 端代理需要可选依赖 websockets>=14.0
.venv/bin/pip install -e "./adapters/skydive-mac[relay]"

# --once 仅校验 TLS 握手、Bearer 鉴权与一次 edge_ping/edge_pong，不触碰 Skydive
.venv/bin/python -m botbod_adapter_skydive_mac.relay \
  --hub-url wss://hub.example.com/ws/edge/v1/skydive-mac \
  --token-file "$HOME/Library/Application Support/BotBod/skydive-edge.token" \
  --once
```

确认输出收到 `edge_pong` 后，去掉 `--once` 即可常驻运行；如需开机后台自启，参考 [`adapters/skydive-mac/native/macos/dev.botbod.skydive-relay.plist.example`](../../adapters/skydive-mac/native/macos/dev.botbod.skydive-relay.plist.example)。

- **无麦克风云端 Mac**：追加 `--disable-voice` 即可关闭语音唤醒，仅保留文字桌面任务与实体审批。
- **多台 Mac 并存**：在中枢按自定义 `bot_id`（如 `skydive-home`、`skydive-office`）创建独立实例与独立令牌，各 Mac 代理分别连向对应的 `/ws/edge/v1/<bot_id>`，通道完全隔离。
- **本机直连与容器模式**：`stdio` 与 `unix_socket` 的完整参数请参阅 [`adapters/skydive-mac/README.md`](../../adapters/skydive-mac/README.md)。

---

## 四、实体硬件语音口令与安全保护

默认语音别名：`skydive`、`ask skydive`、`sky dive`、`跳伞`、`看屏幕`、`电脑助手`（中文语音识别推荐使用「电脑助手」或「跳伞」）。

| 场景 | 语音口令示例 |
| :--- | :--- |
| 唤醒并开启 Skydive 语音会话 | 「打开 Skydive」「唤醒电脑助手」「打开跳伞」「Open Skydive」 |
| 单轮提问/任务（不切走默认 AI） | 「让电脑助手总结当前窗口内容」 |
| 停止/关闭 Skydive | 「关闭 Skydive」「停止电脑助手」「完全关闭 Skydive」 |
| 紧急中断在途任务 | 「停止当前操作」 |
| 切回默认主力 AI | 「切回默认」「退回默认」 |

**核心安全红线**：
- 绝不通过 URL 查询参数传递令牌，也不提供明文 `--token` CLI 参数；中枢仅以 SHA-256 摘要加常数时间比对校验令牌，审计日志全程脱敏。
- 默认开启 `require_approval_for_write: true`，涉及写入、发送、删除、提交等高风险桌面指令前，会先在硬件端弹出审批卡片，须按实体按键批准后才执行。
- 敏感词前置拦截（密码、验证码、银行卡、API 密钥、`Bearer` 等），命中即拦截不透传。
- **已提交禁重试**：`run_task` 发出后若遇断连或超时，强制 `retryable=false` 并提示核对桌面状态，杜绝重复操作。

更多架构决策请参阅 [ADR-0007](../adr/ADR-0007-skydive-mac-native-adapter.md)。
