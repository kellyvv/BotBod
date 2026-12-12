# 3-Minute Tunnel-Free Quick Start & OpenAI Dots Permanent Setup Guide

> Language: **English** | [简体中文](../openai-dots-setup.md)

This step-by-step guide walks first-time BotBod users from zero to pressing a hardware button, speaking naturally, and watching the circular-screen avatar respond with matching contextual expressions and smooth speech. Two complete tracks are provided:

| Track | Best For | Public Tunnel Needed? | Setup Time | Key Capabilities |
|---|---|---|---|---|
| **Track 1: Gemini Tunnel-Free Direct (`gemini-direct`)** | New hardware owners who want the fastest path to voice chat | **No** (local LAN only) | ~3 minutes | One API key handles STT, streaming LLM dialogue, and TTS out of the box |
| **Track 2: OpenAI Dots Permanent Direct (`openai-dots-mcp`)** | Users who want hardware linked to ChatGPT / OpenAI Dots for email, calendar, memory, and automated tasks | **Yes — 1 fixed HTTPS domain** (free permanent option below) | ~5 minutes (configure once, keep forever) | Native MCP 2.0 + OAuth 2.1 with real-time voice event wakeups, physical button approvals, and emotion/gesture direction |

> **Tip**: Both tracks can remain enabled side by side. Press the **lower side button** on the Waveshare 1.75C anytime to cycle between `gemini-direct` and `openai-dots-mcp`.

---

## Prerequisites (Shared by Both Tracks)

1. **Start the local Hub** from the repository root:
   ```bash
   ./deploy/quickstart.sh
   ```
2. **Complete initial console setup**:
   - Open the local console in your browser at `http://127.0.0.1:8080/`;
   - Set a **local Hub administrator password (6+ characters)** — **remember this password**, as you will need it later during the OpenAI Dots OAuth consent step;
   - Configure speech recognition (STT) and speech synthesis (TTS) following the wizard (the **Google Gemini** preset is recommended: a single `GEMINI_API_KEY` unlocks both `gemini-transcribe-1` transcription and `gemini-3.8-flash-tts` speech output).
3. **Verify your hardware is online**:
   - Confirm your Waveshare 1.75C is connected to your home Wi-Fi and appears online in the console device list (for example, `bb-175c-xxxxxx`).
   - If you have not flashed firmware or provisioned Wi-Fi yet, complete the [Hardware Boards & Safe Flashing Guide](board-flashing.md) first.

---

## Track 1: 3-Minute Tunnel-Free Quick Start with 1 Key (`gemini-direct`)

Zero public domains, zero tunnels, and zero port forwarding—ideal for your very first out-of-the-box test.

### Step 1: Enable `gemini-direct`

1. Open the local console at `http://127.0.0.1:8080/` and navigate to **My Bots**;
2. Click **+ Add Bot** (or edit the existing card) and select **Google Gemini Direct (Tunnel-Free All-in-One)** (`gemini-direct`);
3. Leave the **API Key** field blank to automatically reuse the Gemini key saved in Voice Settings (or enter a dedicated key), and keep the default model **`gemini-3.5-flash-lite`**;
4. Toggle **Enable**, click **Set as Default**, and save.

### Step 2: Press the Side Button & Start Talking

1. **Press the upper power/voice side button on the Waveshare 1.75C once**: an arc waveform appears in the upper-right corner as the microphone listens;
2. Speak naturally to your device, for example:
   - Greeting: *"Hey there, how is your day going?"*
   - Compliment: *"Your outfit looks adorable today!"*
   - Quick question: *"Tell me a short, clever pun."*
3. **Press the same button again to finish speaking**: the Hub transcribes your speech, streams a response from Gemini, infers contextual emotion to emit `avatar.cue`, and streams smooth speech to the speaker while the avatar performs its opening expression and animates in sync with your voice amplitude.

---

## Track 2: 3-Step Permanent Direct Connection to OpenAI Dots (MCP 2.0 + OAuth 2.1)

### Why You Must Use a Permanent Fixed Domain

Nearly **90% of setup friction** comes from temporary tunnel URLs:
- Ephemeral free tunnels (such as Pinggy's 60-minute free tier or `trycloudflare.com` quick tunnels that rotate URLs on restart and occasionally rate-limit) break the link whenever the URL changes. Because **ChatGPT custom MCP plugins do not support editing the server URL in place**, every URL rotation forces you to delete the plugin, recreate it, re-authorize OAuth, and rebuild your voice listener routine.
- With a **free permanent fixed HTTPS domain** below, you complete this setup **once**. Even after rebooting your computer, restarting the Hub, or powering off for a week, your encrypted persisted OAuth tokens and MCP 2.0 event subscriptions **restore automatically**.

---

### Step 1: Bind a Permanent HTTPS Domain to Local Port `8080` (Choose One)

#### Option A (Recommended): Tailscale Funnel (No Domain Purchase, Free Forever, 1 Command)

1. Install and sign in to [Tailscale](https://tailscale.com/download) (free personal plan on macOS, Windows, and Linux);
2. In the Tailscale Admin Console under **DNS**, enable **MagicDNS** and **HTTPS Certificates**;
3. Run a single command in your terminal to expose local port `8080` persistently over public HTTPS in the background:
   ```bash
   tailscale funnel --bg 8080
   ```
4. Tailscale prints your permanent HTTPS URL in the form:
   ```text
   https://<machine-name>.<tailnet-name>.ts.net
   ```

#### Option B (Recommended if You Own a Domain): Cloudflare Free Named Tunnel

1. In the Cloudflare Zero Trust dashboard, create a **Named Tunnel**, map a public hostname (such as `botbod.example.com`) to `http://127.0.0.1:8080`, and copy the **Tunnel Token**;
2. Open the BotBod console (`http://127.0.0.1:8080/`) → **Network & Tunnel** → select **Fixed-Domain Tunnel (`named_tunnel`)**, paste your public base URL and Tunnel Token, and save. The Hub will manage the tunnel automatically on every startup.

#### Temporary Trial Alternative (Not Recommended Long-Term; Expires in 60 Minutes)

If you only want a quick 5-minute preview before setting up a permanent domain, run:
```bash
ssh -o ServerAliveInterval=30 -p 443 -R0:127.0.0.1:8080 a.pinggy.io
```
> Note: The free terminal session must remain open and expires with a new random hostname after 60 minutes.

#### Verify Tunnel & Hub Readiness

Once you have your fixed public URL `https://<your-fixed-domain>`, verify reachability from the public internet:
```bash
curl -fsS https://<your-fixed-domain>/healthz
```
Confirm the JSON response includes `"status":"ok"` and `"mcp_mounted":true`. Then verify in the BotBod console:
- Under **My Bots**, **OpenAI Dots (MCP 2.0)** (`openai-dots-mcp`) is enabled and set as the default agent;
- If you track the public base URL in console network settings, set it to `https://<your-fixed-domain>`.

---

### Step 2: Add "BotBod Physical Hardware" in ChatGPT & Complete OAuth Authorization

Follow this exact path in your browser:

1. Sign in to `https://chatgpt.com`;
2. Click your profile avatar in the bottom-left corner → **Settings** → **Integrations** → **Plugins / Apps**;
3. Click **Add** in the upper-right corner → choose **Add custom MCP server**;
4. Fill in the dialog fields as follows:

   | Field | Value |
   |---|---|
   | **Name** | `BotBod Physical Hardware` |
   | **Description** | `Connects to my local BotBod Hub and circular-screen hardware for voice chat, expressive speech playback, and real-time events` |
   | **Connection Type** | **`Server URL`** |
   | **Server URL** | `https://<your-fixed-domain>/mcp` (must include the trailing `/mcp`) |
   | **Authentication** | **`OAuth`** (no manual Bearer token needed) |

5. Check the risk acknowledgment checkbox (**I understand and want to continue**) and click **Create**;
6. Click **Continue to connect to BotBod Physical Hardware**. Your browser redirects to your local consent page (`https://<your-fixed-domain>/oauth/authorize`):
   - Verify the **Bound Agent Identity** selector is set to **`OpenAI Dots (MCP 2.0) (openai-dots-mcp)`**;
   - Enter the **local Hub administrator password** you configured during Prerequisites;
   - Click **Approve Authorization** and wait ~2 seconds to return to ChatGPT automatically.
7. On the **BotBod Physical Hardware** connector page, confirm the status shows **Connected** with **6 tools** and **5 events** (including `hardware.voice_message`) loaded.

---

### Step 3: Paste 1 Activation Prompt in OpenAI Dots

1. Open a ChatGPT / Dots conversation;
2. Click the **`+`** menu at the bottom-left of the message box and enable **BotBod Physical Hardware**;
3. Copy and send the entire prompt below to Dots:

```text
Please initialize real-time voice listening for "BotBod Physical Hardware":
1. Call botbod_list_devices to confirm my Waveshare hardware is online;
2. Create a real-time event trigger rule named "Waveshare Voice & Display Reply" that subscribes to the hardware.voice_message event from "BotBod Physical Hardware";
3. Whenever a hardware.voice_message event arrives:
   - Read data.text (what I spoke via the hardware button) and data.node_id;
   - Handle my request using your tools (email, calendar, memory, etc.), then immediately call botbod_speak with a natural 1–3 sentence spoken reply, passing a context-matched emotion (neutral/happy/excited/curious/thinking/shy/surprised/alert/comfort) and gesture (none/wave/celebrate/curious/pet/startle/ponder) so the avatar expresses the mood;
   - For lists, multi-email summaries, or longer structured info, also call botbod_show_card to display a card on the circular screen;
   - Before any high-risk external write action (sending email, editing calendar, etc.), call botbod_ask_approval and wait for my physical button confirmation;
4. Right now, call botbod_speak (with emotion="excited", gesture="celebrate") to tell me on my Waveshare device: "Awesome! Dots is now permanently connected to your BotBod hardware."
```

4. Within a few seconds you will see:
   - Dots confirms that the new voice trigger rule is active and monitoring in the **Activity / Tasks** panel;
   - Your Waveshare circular-screen avatar performs a celebratory opening gesture and speaks the greeting smoothly!

Setup is complete. From now on, press the hardware side button once to speak and once more to send—Dots handles the request and speaks right back.

---

## Appendix: Contextual Emotion & Gesture Mapping

Whether you use `gemini-direct` or `openai-dots-mcp`, the Hub translates emotion and gesture cues into `avatar.cue` packets for the device (even when an AI omits explicit parameters, the Hub infers the mood in milliseconds from the reply text):

| Conversational Context | `emotion` | Default `gesture` | Speech Pace | Full 16-Clip Pack Action | Compact 8-Clip Outfit Pack Fallback |
|---|---|---|---|---|---|
| Neutral factual update (time, inbox digest) | `neutral` | `none` | `calm` | Smooth amplitude-synced idle + natural inter-sentence blinks | Smooth amplitude-synced idle + natural inter-sentence blinks |
| Greeting, cheerful reply, good news | `happy` | `wave` | `normal` / `lively` | Friendly wave (`clip 7`) | Warm smile reaction (`clip 11`) |
| Major good news, celebration, task completed | `excited` | `celebrate` | `lively` | Cheer & celebrate (`clip 5`) | Cheer & celebrate (`clip 5`) |
| Question, curiosity, new discovery | `curious` | `curious` | `normal` | Curious head tilt (`clip 8`) | Attentive look up (`clip 1`) |
| Analysis, step-by-step plan, deep advice | `thinking` | `ponder` | `calm` | Chin-rest pondering (`clip 15`) | Focused thinking (`clip 2`) |
| Compliment, gratitude, affectionate chat | `shy` | `pet` | `calm` | Bashful affection (`clip 11`) | Bashful affection (`clip 11`) |
| Apology, comfort, encouragement | `comfort` | `pet` | `calm` | Gentle reassuring sway (`clip 11`) | Gentle reassuring sway (`clip 11`) |
| Surprise, urgent reminder, alert | `surprised` / `alert` | `startle` | `normal` | Alert startle focus (`clip 12`) | Quick attentive perk-up (`clip 1`) |

---

## Troubleshooting & FAQ

### 1. Screen shows "OpenAI Dots not connected yet" after speaking

This means your voice was captured and transcribed by the Hub, but no active Dots event subscription is currently registered. Check these three items in 30 seconds:
1. **Verify public tunnel health**: run `curl -fsS https://<your-fixed-domain>/healthz`. If you get `502` or a timeout, restart Tailscale Funnel or your tunnel daemon;
2. **Verify persisted subscriptions**: check whether `data/secrets/mcp_event_subscriptions.json` exists locally (if missing, Step 3 event subscription has not completed yet);
3. **Verify Dots rule status**: open ChatGPT → **Scheduled Tasks / Activity** and confirm your "Waveshare Voice & Display Reply" rule is **Monitoring** and bound to the active **BotBod Physical Hardware** connector.

### 2. My temporary tunnel expired and changed URLs — how do I switch?

Because ChatGPT does not allow editing the server URL of an existing custom MCP connector in place, follow this order to avoid duplicate connectors or stale rules:
1. In ChatGPT **Settings → Integrations → Plugins**, delete the old **BotBod Physical Hardware** connector pointing to the expired URL;
2. Recreate **BotBod Physical Hardware** with your new permanent domain following Step 2 and authorize via OAuth;
3. Pause the old rule in Dots **Scheduled Tasks**, then send the Step 3 activation prompt to register a fresh rule.

### 3. What if I forgot my local Hub administrator password?

The administrator password is stored only as a one-way hash in `data/console/state.json` (never in plaintext). Reset it interactively from your local terminal (input is hidden):

```bash
cd /path/to/BotBuddy && .venv/bin/python -c '
import getpass, json
from pathlib import Path
from botbod_hub.console.auth import hash_admin_password
p1 = getpass.getpass("Enter new admin password (min 6 chars): ")
p2 = getpass.getpass("Confirm new password: ")
assert len(p1) >= 6 and p1 == p2, "Passwords do not match or are shorter than 6 characters"
fp = Path("data/console/state.json")
d = json.loads(fp.read_text("utf-8"))
d["admin_password_hash"] = hash_admin_password(p1)
fp.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n", "utf-8")
print("Admin password updated! Restart the Hub process to apply the new password.")
'
```
> Restart the local Hub process (`./deploy/quickstart.sh` or your `uvicorn` service) so the new password hash is loaded into memory.

### 4. Do I need to re-authorize Dots after rebooting my computer or Hub?

**No.** As long as your fixed public HTTPS domain stays the same, the Hub automatically restores OAuth clients/tokens from encrypted storage (`data/secrets/mcp_oauth_state.json`) and active event subscriptions (`data/secrets/mcp_event_subscriptions.json`). Just press the hardware button and speak.

### 5. How do I temporarily switch back to tunnel-free chat?

Press the **lower side button** on the Waveshare 1.75C once. The top bar cycles the active agent (`openai-dots-mcp` ↔ `gemini-direct`). Switch to `gemini-direct` to chat over local LAN with zero tunnel dependency.
