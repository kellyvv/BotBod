# Open-Source Voice Stack & xAI Grok Bot Integration Guide

> Language: **English** | [简体中文](../voice-and-grok-bot-setup.md)

BotBod is designed as a **unified physical body for cloud and local AI agents (Bots)** rather than another standalone LLM chat shell. Most mature agents (such as xAI Grok Bot, Slack/Feishu/DingTalk/Telegram bots, and local companion daemons) operate through text events, workflow routines, or remote MCP tools rather than ingesting raw hardware microphone streams directly. Therefore, **Speech-to-Text (STT) and Text-to-Speech (TTS) are provided once at the BotBod Hub as a shared open-source voice foundation** for every connected agent.

---

## 1. Three Self-Hosted Open-Source Voice Stack Options

The Hub supports pluggable cross-platform engines (Linux, macOS, Windows, Docker, Raspberry Pi) via `BOTBOD_STT_ENGINE` and `BOTBOD_TTS_ENGINE`. Choose the option that best matches your hardware:

| Option | Ideal For | Speech-to-Text (STT) | Text-to-Speech (TTS) | Highlights |
|---|---|---|---|---|
| **Option 1: Zero-Cost Out of the Box (Recommended)** | Personal laptops, mini-PCs, CPU-only servers | `faster-whisper` (local CTranslate2 INT8 quantization, offline & free) | `edge-tts` (free GPU-less neural voices such as `en-US-AriaNeural` or `zh-CN-XiaoxiaoNeural`) | Single install `pip install "botbod-hub[voice]"`, no commercial API keys needed |
| **Option 2: 100% Offline Air-Gapped** | Strict privacy environments, isolated LANs | `faster-whisper` (local offline) | `system-local` (Linux auto-selects open-source `piper` or `espeak-ng`; macOS uses built-in `say`) | Audio never leaves your LAN; works with zero internet access |
| **Option 3: External Open-Source Voice Containers** | Existing voice microservices, GPU servers, custom cloned voices | `openai-compatible` (self-hosted `Speaches`, `whisper.cpp`, `faster-whisper-server`, `LocalAI`, or cloud transcription) | `openai-compatible` (self-hosted `Kokoro-FastAPI`, `CosyVoice`, `Fish Speech`, `GPT-SoVITS`, `ChatTTS`, etc.) | Decoupled from Hub; scale GPU workloads and custom voices independently |

### Quick Environment Examples (Place in `deploy/.env`)

**Option 1 (Zero-Cost Recommended)**:

```bash
BOTBOD_MEDIA_STUB_MODE=false
BOTBOD_STT_ENGINE=faster-whisper
BOTBOD_WHISPER_MODEL=base
BOTBOD_WHISPER_COMPUTE_TYPE=int8
BOTBOD_STT_LANGUAGE=en
# Optional mirror settings when downloading Whisper weights on restricted networks:
# HF_ENDPOINT=https://hf-mirror.com
# HF_HUB_DISABLE_XET=1

BOTBOD_TTS_ENGINE=edge-tts
BOTBOD_TTS_VOICE=en-US-AriaNeural
# For Simplified Chinese voice output, use e.g. zh-CN-XiaoxiaoNeural with BOTBOD_STT_LANGUAGE=zh
BOTBOD_AUTO_TTS_ON_BOT_REPLY=true
```

**Option 2 (100% Offline)**:

```bash
BOTBOD_MEDIA_STUB_MODE=false
BOTBOD_STT_ENGINE=faster-whisper
BOTBOD_TTS_ENGINE=system-local
# On Linux with open-source Piper neural TTS, specify the .onnx model path:
# BOTBOD_PIPER_MODEL_PATH=/opt/piper/en_US-lessac-medium.onnx
BOTBOD_AUTO_TTS_ON_BOT_REPLY=true
```

**Option 3 (OpenAI-Compatible Open-Source Voice Containers such as Speaches / Kokoro / whisper.cpp)**:

```bash
BOTBOD_MEDIA_STUB_MODE=false
BOTBOD_STT_ENGINE=openai-compatible
BOTBOD_STT_API_BASE=http://127.0.0.1:8000/v1
BOTBOD_STT_MODEL=Systran/faster-whisper-small
BOTBOD_STT_LANGUAGE=en

BOTBOD_TTS_ENGINE=openai-compatible
BOTBOD_TTS_API_BASE=http://127.0.0.1:8880/v1
BOTBOD_TTS_MODEL=kokoro
BOTBOD_TTS_VOICE=af_heart
BOTBOD_AUTO_TTS_ON_BOT_REPLY=true
```

---

## 2. Integrating xAI Grok Bot (Asymmetric Dual-Channel Loop)

Grok Bot runs as a persistent cloud agent inside its own cloud VM. A complete hardware loop combines **two decoupled channels**:

- **Inbound Wake (Hardware → Hub → Grok Bot)**: Press the device button and speak → the Hub transcribes speech locally → a **Grok Bot Routine Webhook** wakes your cloud agent.
- **Outbound Speech & Hardware Control (Grok Bot → Hub → Hardware)**: Grok Bot invokes your Hub's publicly exposed `/mcp` tools via a mounted **Custom Remote MCP Connector** (`botbod_speak` for spoken replies, `botbod_show_card` for summary cards, `botbod_ask_approval` for physical button confirmation), or calls back `/adapters/grok-bot/webhook`.

### Step 1: Configure a Static MCP Bearer Token & Expose Public HTTPS

1. Generate a high-entropy static token and export the environment variables:
   ```bash
   export BOTBOD_MCP_BEARER_TOKEN="$(openssl rand -hex 32)"
   export BOTBOD_MCP_BEARER_BOT_ID="grok-bot"
   ```
2. Expose Hub port `8080` at `https://<your-domain>` via Cloudflare Tunnel, Tailscale Funnel, Caddy, Nginx, or frp (the Hub `/mcp` endpoint uses **Streamable HTTP**, Grok Bot's preferred transport).

### Step 2: Mount BotBod Remote Physical MCP in Grok Bot

1. Open the Grok Bot desktop or web app and navigate to **Connect apps → Custom Connector** in the sidebar;
2. Enter:
   - **Server URL**: `https://<your-domain>/mcp`
   - **Authorization Header**: `Authorization: Bearer <YOUR_BOTBOD_MCP_BEARER_TOKEN>`
3. Save. Grok Bot automatically discovers all 6 physical tools: `botbod_list_devices`, `botbod_speak`, `botbod_show_card`, `botbod_ask_approval`, `botbod_capture_snapshot`, and `botbod_read_sensors`.

### Step 3: Create a "Hardware Voice Ingress" Routine Webhook in Grok Bot

Create a dedicated routine in Grok Bot to handle desktop hardware turns and attach a **Webhook Trigger**. Example routine instructions:

> Whenever a webhook payload arrives from BotBod hardware:
> 1. Read `text` (what the user spoke) and `node_id` (the target hardware device ID);
> 2. Complete the request using your persistent memory and connected tools;
> 3. Call the MCP tool `botbod_speak` to deliver a concise, natural spoken reply to that `node_id`; call `botbod_show_card` for longer structured summaries; and for any high-risk action, always call `botbod_ask_approval` and wait for physical user confirmation before executing.

After creating the routine, copy two credentials from the Grok Bot **Routines** panel:
- **Webhook POST URL** (`webhook_url`);
- **Authentication Secret**:
  - If the panel provides a plain token, set `webhook_auth_mode = "bearer"` in the BotBod adapter and enter `webhook_bearer_token`;
  - If the panel provides a `whsec_`-prefixed signing secret, keep the default `webhook_auth_mode = "standard_webhook"` and enter `webhook_secret`.

### Step 4: Enable Grok Bot in the Console & Provision Waveshare 1.75C

1. Open the built-in Hub console at `http://<LAN-IP>:8080`, select `xAI Grok Bot` under **My Bots**, paste the Step 3 Webhook URL and credentials, then save and enable;
2. Connect your Waveshare 1.75C over USB-C and provision Wi-Fi plus Hub URL `http://<LAN-IP>:8080` from the **My Devices** page;
3. Once online, hold or press the side button to speak and experience the full closed loop: *physical button speech → Hub STT → Grok Bot cloud VM → remote MCP speech playback & screen cards*.
