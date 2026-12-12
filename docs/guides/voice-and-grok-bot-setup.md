# BotBod 开源语音底座与 Grok Bot 接入指南

> 语言：**简体中文** | [English](en/voice-and-grok-bot-setup.md)

BotBod 的核心定位是**各类云端与本地智能体（Bot）的统一物理身体**，而不是重复造一个底层大模型聊天壳。绝大多数成熟 Bot（例如 xAI Grok Bot、Slack/飞书/钉钉/Telegram Bot、OpenClaw 等）以文本事件、工作流例程或远端 MCP 工具形式运作，并不原生收发硬件麦克风裸音频；因此，**听懂人话（STT）与开口说话（TTS）由 BotBod 中枢统一作为开源通用底座提供**，一次配置即可供全部已接入 Bot 共享。

---

## 一、开源自托管用户的 3 种主流语音搭建方案

中枢通过 `BOTBOD_STT_ENGINE` 与 `BOTBOD_TTS_ENGINE` 支持跨平台（Linux / macOS / Windows / Docker / 树莓派）无缝插拔，按硬件条件任选其一：

| 方案 | 适用人群 | 语音识别（STT） | 语音合成（TTS） | 优点 |
|---|---|---|---|---|
| **方案 1：零费用开箱即用（推荐个人自托管）** | 个人电脑、迷你主机、无独立 GPU 的服务器 | `faster-whisper`（本地 CTranslate2 INT8 量化，离线零费用） | `edge-tts`（零 GPU 免费神经网络中文人声，如 `zh-CN-XiaoxiaoNeural`） | 一条命令装完 `pip install "botbod-hub[voice]"`，无需任何商业 API 密钥 |
| **方案 2：100% 纯离线零联网** | 极高隐私要求、内网/断网环境 | `faster-whisper`（本机离线） | `system-local`（Linux 自动用开源 `piper` 或 `espeak-ng`；macOS 自动用内置 `say`） | 语音全程不出局域网，断网照常发声 |
| **方案 3：独立开源容器或兼容语音服务** | 已有独立语音微服务、GPU 服务器或希望用克隆音色 | `openai-compatible`（对接自托管 `Speaches`、`whisper.cpp`、`faster-whisper-server`、`LocalAI` 或云端转写） | `openai-compatible`（对接自托管 `Kokoro-FastAPI`、`CosyVoice`、`Fish Speech`、`GPT-SoVITS`、`ChatTTS` 等） | 与中枢解耦、支持任意音色与 GPU 独立扩容 |

### 快速环境变量示例（写入 `deploy/.env`）

**方案 1（零费用推荐）**：

```bash
BOTBOD_MEDIA_STUB_MODE=false
BOTBOD_STT_ENGINE=faster-whisper
BOTBOD_WHISPER_MODEL=base
BOTBOD_WHISPER_COMPUTE_TYPE=int8
BOTBOD_STT_LANGUAGE=zh
# 中国大陆网络首次自动下载 Whisper 权重时，建议配置镜像并关闭 Xet 通道加速：
# HF_ENDPOINT=https://hf-mirror.com
# HF_HUB_DISABLE_XET=1

BOTBOD_TTS_ENGINE=edge-tts
BOTBOD_TTS_VOICE=zh-CN-XiaoxiaoNeural
BOTBOD_AUTO_TTS_ON_BOT_REPLY=true
```

**方案 2（100% 离线）**：

```bash
BOTBOD_MEDIA_STUB_MODE=false
BOTBOD_STT_ENGINE=faster-whisper
BOTBOD_TTS_ENGINE=system-local
# Linux 如使用开源 Piper 神经网络离线语音，额外指定 .onnx 模型路径：
# BOTBOD_PIPER_MODEL_PATH=/opt/piper/zh_CN-huayan-medium.onnx
BOTBOD_AUTO_TTS_ON_BOT_REPLY=true
```

**方案 3（OpenAI 兼容开源语音容器，如 Speaches / Kokoro / whisper.cpp）**：

```bash
BOTBOD_MEDIA_STUB_MODE=false
BOTBOD_STT_ENGINE=openai-compatible
BOTBOD_STT_API_BASE=http://127.0.0.1:8000/v1
BOTBOD_STT_MODEL=Systran/faster-whisper-small
BOTBOD_STT_LANGUAGE=zh

BOTBOD_TTS_ENGINE=openai-compatible
BOTBOD_TTS_API_BASE=http://127.0.0.1:8880/v1
BOTBOD_TTS_MODEL=kokoro
BOTBOD_TTS_VOICE=zf_xiaobei
BOTBOD_AUTO_TTS_ON_BOT_REPLY=true
```

---

## 二、接入真正的 xAI Grok Bot（非对称双通道闭环）

Grok Bot 是运行在云端持久化虚拟机中的常驻智能体，标准硬件闭环由**两条解耦通道**组成：

- **上行唤醒（硬件 → 中枢 → Grok Bot）**：你在实体终端按键说话 → 中枢本地 STT 转成文字 → 通过 **Grok Bot 例程 Webhook** 唤醒你的云端 Grok Bot。
- **下行播报与控硬件（Grok Bot → 中枢 → 硬件）**：Grok Bot 通过已挂载的**自定义远端 MCP 连接器**调用你中枢公网暴露的 `/mcp` 工具（`botbod_speak` 开口回答、`botbod_show_card` 推送摘要卡片、`botbod_ask_approval` 弹出实体审批确认），或由云端脚本回调 `/adapters/grok-bot/webhook`。

### 第 1 步：为中枢配置静态 MCP Bearer 令牌并暴露公网 HTTPS

1. 生成一条高熵静态令牌并写入环境变量：
   ```bash
   export BOTBOD_MCP_BEARER_TOKEN="$(openssl rand -hex 32)"
   export BOTBOD_MCP_BEARER_BOT_ID="grok-bot"
   ```
2. 通过 Cloudflare Tunnel、Caddy、Nginx 或 frp 将中枢的 `8080` 端口以公网 `https://你的域名` 暴露（中枢 `/mcp` 采用 Grok Bot 首选的 **Streamable HTTP** 传输）。

### 第 2 步：在 Grok Bot 中挂载 BotBod 远端物理 MCP

1. 打开 Grok Bot 桌面端或网页端，进入侧边栏 **连接应用（Connect apps）→ 自定义连接器（Custom Connector）**；
2. 填入：
   - **服务器地址**：`https://你的域名/mcp`
   - **认证请求头**：`Authorization: Bearer <你的 BOTBOD_MCP_BEARER_TOKEN>`
3. 保存后，Grok Bot 将自动发现 6 个物理工具：`botbod_list_devices`、`botbod_speak`、`botbod_show_card`、`botbod_ask_approval`、`botbod_capture_snapshot`、`botbod_read_sensors`。

### 第 3 步：在 Grok Bot 中创建「硬件语音入口」例程 Webhook

在 Grok Bot 对话框里创建一个专门承接桌面硬件的例程，并为其添加 **Webhook 触发器**。参考例程指令：

> 每当收到来自桌面硬件 BotBod 的 Webhook 载荷时：
> 1. 读取载荷中的 `text`（用户说的话）与 `node_id`（硬件设备编号）；
> 2. 结合你的持久记忆与工具完成任务；
> 3. 完成后，调用 MCP 工具 `botbod_speak` 将简洁自然的口语答复播报到该 `node_id`；如需展示长内容，再调用 `botbod_show_card`；如涉及高风险操作，必须先调用 `botbod_ask_approval` 等待用户实体确认后再执行。

创建后，在 Grok Bot 桌面端的 **例程（Routines）面板**复制两项凭证：
- **Webhook POST 地址**（`webhook_url`）；
- **鉴权密钥**：
  - 若面板给出普通密钥，在 BotBod 适配器中选择 `webhook_auth_mode = "bearer"` 并填入 `webhook_bearer_token`；
  - 若自动化面板给出 `whsec_` 开头的签名密钥，保持默认 `webhook_auth_mode = "standard_webhook"` 并填入 `webhook_secret`。

### 第 4 步：在 BotBod 控制台启用 Grok Bot 并给微雪 1.75C 配网

1. 打开中枢内置控制台 `http://<本机局域网IP>:8080`，在 **智能体配置** 中找到 `xAI Grok Bot`，填入第 3 步的 Webhook 地址与对应凭证并保存启用；
2. 用 USB-C 连接微雪 1.75C，在控制台 **设备配网** 页写入 Wi-Fi 与中枢地址 `http://<本机局域网IP>:8080`；
3. 设备上线后按住侧键说话，即可完整跑通「实体按键说话 → 中枢语音识别 → 唤醒 Grok Bot 云端虚拟机 → MCP 反向播报人声与显示卡片」全闭环。
