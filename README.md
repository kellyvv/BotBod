<div align="center">

<img src="docs/assets/hero-banner.png" width="100%" alt="BotBod — Give your AI a real body" />

<br />
<br />

[![License: Apache-2.0](https://img.shields.io/badge/Apache--2.0-1C1614.svg?style=for-the-badge)](LICENSE)
[![Flash in Chrome](https://img.shields.io/badge/Flash%20in%20Chrome-E8763C.svg?style=for-the-badge&logo=googlechrome&logoColor=white)](https://kellyvv.github.io/BotBod/)
[![Avatar Gallery](https://img.shields.io/badge/Browse%20Characters-DF4B6D.svg?style=for-the-badge)](https://kellyvv.github.io/BotBod/avatars.html)
[![Releases](https://img.shields.io/badge/Downloads-v0.4.0-6E6158.svg?style=for-the-badge&logo=github)](https://github.com/kellyvv/BotBod/releases)

<br />

**English** &nbsp;·&nbsp; [简体中文](README.zh-CN.md) &nbsp;·&nbsp; [Browser Flasher](https://kellyvv.github.io/BotBod/) &nbsp;·&nbsp; [Character Gallery](https://kellyvv.github.io/BotBod/avatars.html) &nbsp;·&nbsp; [Live Wardrobe](#60-fps-live-wardrobe--ai-outfit-studio) &nbsp;·&nbsp; [Skydive for Mac](#voice-wake-your-mac-with-skydive-new-in-v040) &nbsp;·&nbsp; [Start in 3 Min](#start-in-3-minutes) &nbsp;·&nbsp; [Changelog](CHANGELOG.md) &nbsp;·&nbsp; [`AGENTS.md`](AGENTS.md)

</div>

---

## The Character Is the Interface

Put your phone down. Your personal AI shouldn't live inside another noisy chat thread — and you shouldn't have to drop **\$299** on a closed gadget locked into a single cloud that turns into e-waste the day you switch models.

**BotBod gives any personal AI a real desk body: one open shell, any AI brain, on a ~\$35 off-the-shelf screen.**

<table>
  <tr>
    <td width="60%" valign="middle">
      <h3>Put the Phone Down. Hand the Busywork to Your Desk Buddy.</h3>
      <ul>
        <li><strong>The Character <em>Is</em> the Interface</strong> — No cluttered dashboards or endless notification feeds. Pet it and it blushes, clap and it perks up, flip it over and it gets dizzy. When your AI gets to work, it puts on headphones, opens a laptop, sips hot coffee mid-task, and jumps to celebrate when it's done.</li>
        <li><strong>60 FPS Wireless Live Wardrobe &amp; AI Outfit Studio</strong> — Swap full-body 3D outfits over Wi-Fi with zero cable and zero tear: dress up in a French Mime beret, Sunny Raincoat, or Starry Pajamas with live ambient particles, or describe any new outfit and let AI Studio craft a custom 8-clip 60 FPS pack automatically.</li>
        <li><strong>AI Does 99%. Your Finger Owns the Final 1%.</strong> — Runs privately on your own laptop or home server. Let your AI handle the busywork in the background — then press a real physical button beside your keyboard before an important email or sensitive action actually goes out.</li>
        <li><strong>Break the $299 Single-Cloud Lock-In</strong> — Connect xAI Grok, OpenAI Dots, ByteDance Xiaodou/Coze, n8n/Dify webhooks, or your own local agent. Swap AI brains anytime without buying new hardware.</li>
        <li><strong>Full-Stack Multilingual Ready (English / Chinese / Japanese)</strong> — Unified language architecture across ESP32-S3 round screen &amp; SoftAP Wi-Fi portal, Chrome Flasher, Character Gallery, React/static Web Console (zero-disconnect live language switch), Hub OAuth/MCP contracts, and <code>auto</code> multi-language STT/TTS engines.</li>
        <li><strong>~$35 Off-the-Shelf. Ready in One Minute.</strong> — No soldering, no crowdfunding waitlist. Grab an affordable round or square screen board today, plug in USB-C, and flash it straight from Chrome.</li>
      </ul>
    </td>
    <td width="40%" align="center" valign="middle">
      <img src="docs/assets/jolly-living.gif" width="280" alt="Jolly living companion moods" /><br />
      <sub><em>Waving hello, coding with headphones, sipping coffee, blushing on pet &amp; celebrating</em></sub>
    </td>
  </tr>
</table>

---

## Moments That Feel Genuinely Alive

Glance beside your keyboard and you immediately know what your AI is up to — no stiff icons, no robotic loops, just lively reactions to **touch, voice, room sounds, and motion**:

<div align="center">
  <img src="docs/assets/jolly-moods.png" width="100%" alt="BotBod 16 living companion moods" />
</div>

---

## 60 FPS Live Wardrobe & AI Outfit Studio

No stiff 2D stickers pasted on top of a face. BotBod brings **true full-body 60 FPS outfit transformations over Wi-Fi** — preserving natural 3D fabric folds, lighting, and seamless motion across every mood:

<div align="center">
  <img src="docs/assets/wardrobe-showcase.png" width="100%" alt="BotBod 60 FPS Live Wardrobe & AI Outfit Studio" />
</div>

- **Wireless Wi-Fi Hot-Swap & 60 FPS Magic Transform** — Stream verified `BBDV01` outfit packs directly into the dedicated `bb_media` flash partition (`0xC20000`, never touching NVS or firmware) while the round AMOLED plays an in-memory 60 FPS dual-helix starlight swirl, finishing with a 15-frame zero-flash crossfade.
- **Starter Full-Body Outfits + Unlimited AI Studio** — Comes ready with **Classic Plush**, **French Mime**, **Sunny Raincoat**, and **Starry Pajamas**. Want a brand-new look? Describe any outfit in the local console or by voice (e.g. *"Put on an astronaut suit"*), and the self-hosted Hub's AI Studio asynchronously generates a face-locked full-body cover, renders 8 seamless 60 FPS clips, packs `BBDV01`, saves it to your wardrobe forever, and pushes it straight to your device.
- **6 Live Procedural Ambient Effects & Auto-Dress Rules** — Instant 60 FPS overlays (`snow`, `rain`, `sparkles`, `sakura`, `bubbles`, `none`) rendered natively on ESP32-S3, plus automatic weather & time-of-day dressing rules (e.g. raincoat on rainy days, starry pajamas at night).
- **4-Way Control** — Switch outfits or trigger AI tailoring from the **on-device round screen (`Settings → Wardrobe`)**, the **local Web Console**, **natural voice commands**, or any AI agent via **MCP (`botbod_set_wardrobe` / `botbod_create_custom_outfit`)**.

---

## Swap Characters in Chrome

Feel like a translucent sea-glass jelly today, a starry floppy-eared bunny tomorrow, and a retro mecha buddy next week? Open the **[Character Gallery](https://kellyvv.github.io/BotBod/avatars.html)** in Chrome or Edge to swap base characters over USB in under a minute — **without erasing your Wi-Fi or AI setup**:

<div align="center">
  <a href="https://kellyvv.github.io/BotBod/avatars.html">
    <img src="docs/assets/avatar-gallery.png" width="100%" alt="Dress up your BotBod desk companion" />
  </a>
  <br />
  <a href="https://kellyvv.github.io/BotBod/avatars.html"><strong>Open the Character Gallery &amp; Swap in Chrome →</strong></a>
</div>

---

## Voice-Wake Your Mac with Skydive *(New in v0.4.0)*

Want to control desktop apps on your Mac from your desk companion without exposing any inbound port or tying your hardware to a laptop? `v0.4.0` adds a **pure-native Skydive for Mac adapter** (`adapters/skydive-mac`, zero-dependency Swift bridge host) and a **brand-neutral edge reverse-WebSocket gateway** (`WS /ws/edge/v1/{bot_id}`):

<div align="center">
  <img src="docs/assets/skydive-bridge.png" width="100%" alt="BotBod Skydive for Mac native bridge and physical approval flow" />
</div>

<br />

<div align="center">
  <img src="docs/assets/edge-bridge-modes.png" width="100%" alt="BotBod Skydive three open deployment modes and v0.4.0 highlights" />
</div>

- **Hardware Stays on the Cloud Hub** — Your screen keeps connecting directly to `/ws/bbp-lite/v1`. Close your laptop lid and your buddy still chats with OpenAI Dots, Gemini, or Grok.
- **One Adapter, Three Open Modes** — Run an always-on Linux/Docker cloud Hub with Mac outbound encrypted WSS (`reverse_ws`, zero inbound ports, SHA-256 constant-time Bearer auth, multi-Mac isolated `bot_id`s), run 100% locally on the same Mac (`stdio`, zero credentials), or bridge a local Docker Hub over a host Unix socket (`unix_socket`, zero credentials).
- **Voice Wake, Companion Listening & Physical Approval** — Say *"Open Skydive"* or *"Wake up Skydive"* to switch and launch Skydive's voice session while the screen syncs into listening state. Write, send, or delete prompts pause behind a physical hardware approval button; sensitive text is blocked before leaving the Hub.
- **Quickstart** — See the **[Skydive for Mac Native Bridge Setup Guide](docs/guides/en/skydive-mac-setup.md)** and **[ADR-0007](docs/adr/ADR-0007-skydive-mac-native-adapter.md)**.

---

## One Body. Any AI. Your Rules.

Closed \$299 AI gadgets lock your screen, memories, and cloud into one vendor. BotBod keeps the **AI brain**, your **private Hub**, and your **\$35 hardware** completely open and decoupled:

<div align="center">
  <img src="docs/assets/how-it-works.png" width="100%" alt="One body, any AI, your rules" />
</div>

---

## Start in 3 Minutes

### 1. Pick an Off-the-Shelf Board

| Form Factor | Recommended Board | Approx. Price | Status |
| :--- | :--- | :---: | :--- |
| **Round Desk Companion** *(Recommended)* | **Waveshare ESP32-S3-Touch-AMOLED-1.75C** *(choose the 1.75C 32 MB model)* | ~\$35–\$45 | **Ready** — 1-click Chrome setup, voice, touch &amp; physical approval |
| **Square Desk Companion** *(With Flip Gestures)* | **LCKFB Huangshan-Pi (SF32LB52-ULP)** *(1.85" square screen + motion sensor)* | ~\$25–\$35 | **Ready** — Smooth hardware display + flip-to-dizzy ([Guide](firmware/botbod-sf32/README.md)) |
| **Pocket Wearable Pendant** | Standard **Zephyr / nRF52 BLE** boards + phone relay | ~\$15–\$25 | **Core Ready** — Low-power wireless companion |
| **20+ Community Boards** | M5Stack CoreS3, ESP32-S3-BOX-3, SenseCAP Watcher, XIAO S3, etc. | Varies | **Registry Ready** (`web/boards.json`) — Community ports welcome |

### 2. Flash Straight From Chrome

Plug your Waveshare 1.75C into USB-C, open **[https://kellyvv.github.io/BotBod/avatars.html](https://kellyvv.github.io/BotBod/avatars.html)** in Chrome or Edge, pick your favorite character, and click **Install Full Pack**.

### 3. Connect Any AI You Love

```bash
git clone https://github.com/kellyvv/BotBod.git
cd BotBod
./deploy/quickstart.sh
```

This opens a friendly local setup page at `http://127.0.0.1:8080/` where you pair Wi-Fi and choose any AI brain — see the step-by-step **[3-Minute Zero-Tunnel & OpenAI Dots Permanent Setup Guide](docs/guides/en/openai-dots-setup.md)**:

- **Google Gemini Direct (`gemini-direct`, Recommended for First Run)** — **Zero tunnel, 1 API key** for `gemini-transcribe-1` STT, `gemini-3.5-flash-lite` chat & `gemini-3.8-flash-tts` smooth audio with automatic context-aware emotions
- **OpenAI Dots (`openai-dots-mcp`)** — Native **MCP 2.0 (`2026-07-28`) + OAuth 2.1** real-time voice event subscriptions with persistent recovery across restarts ([Step-by-step Permanent Setup Guide](docs/guides/en/openai-dots-setup.md))
- **xAI Grok Bot** ([`adapters/grok-bot`](adapters/grok-bot/README.md))
- **Meta MUSE Companion** ([`adapters/muse-gadget`](adapters/muse-gadget/README.md))
- **ByteDance Xiaodou & Coze** ([`xiaodou`](adapters/bytedance-xiaodou/README.md) · [`coze`](adapters/coze/README.md))
- **Custom AI / n8n / Dify / Webhooks** ([`generic-webhook`](adapters/generic-webhook/README.md) · [`im-socket`](adapters/im-socket/README.md))
- **Local Desktop Agents** ([`local-companion`](adapters/local-companion/README.md))
- **Skydive for Mac *(Optional Native Bridge)*** — Voice-wake, companion listening sync &amp; physical approval over `reverse_ws` / `stdio` / `unix_socket` ([Setup Guide](docs/guides/en/skydive-mac-setup.md) · [`skydive-mac`](adapters/skydive-mac/README.md))

---

## Build With Your Coding Agent & Roadmap

Want to port a board sitting on your desk, wire up a new personal AI, or craft your own original character? This repo ships with a ready-to-use **[`AGENTS.md`](AGENTS.md)** — point **Claude Code, Cursor, Codex, or Antigravity** at BotBod and build with clear HAL contracts, compliance guardrails, and offline test suites built right in.

- [x] Open device, wearable, adapter & physical-tool standards (`BBP-Lite/1.0`, `BBP-BLE/1.0`, `Adapter-ABI/1.0`, `MCP-Physical/1.0`)
- [x] Round (Waveshare 1.75C) & square (Huangshan-Pi SF32) desk hardware support
- [x] 1-click Chrome installer, character gallery, self-hosted setup dashboard & [`AGENTS.md`](AGENTS.md)
- [x] **60 FPS Full-Body Wireless Live Wardrobe, AI Custom Outfit Studio, Ambient Particles & Auto-Dress Rules** (`v0.3.0`)
- [x] **Zero-Tunnel Gemini Direct (`gemini-direct`), Stutter-Free 128 KB Async Audio Ring + Envelope-Synced Speech Pacer, Context-Aware 9-Emotion Director & Persistent MCP 2.0 OpenAI Dots Guide** (`v0.3.1`)
- [x] **Full-Stack Multilingual Architecture (ESP32-S3 `botbod_i18n` + Bilingual SoftAP, Shared Web/React Console `i18n-core.js` + Live WS Switch, 470+ Key Hub Locales + English MCP Contracts + `auto` Voice Engines, 35-Target `check_i18n.py` CI Gate) & 22 px High-Contrast Reply Bubbles with 44% Mini-Avatar Framing** (`v0.3.2`)
- [x] **Native Skydive for Mac Adapter (`reverse_ws` / `stdio` / `unix_socket` + Swift Host + `relay.py`), Universal Edge Reverse-WS Gateway (`WS /ws/edge/v1/{bot_id}`), Generic Voice Routing & Companion Listening Sync, Plus Hub Stage 1–4 Evolution (SQLite Persistence, Async Jobs, Automation Rules, Long-Term Memory, Multi-Agent Collaboration, Playout Control & Tap-to-Talk Duplex Voice Firmware)** (`v0.4.0`)
- [ ] **More Off-the-Shelf Boards** (M5Stack CoreS3, ESP32-S3-BOX-3, SenseCAP Watcher) — **[Vote or add a board](https://github.com/kellyvv/BotBod/issues/new?template=board_request.yml)**
- [ ] **More AI Brains** (Claude, OpenAI Realtime, local Ollama voice) — **[Request an integration](https://github.com/kellyvv/BotBod/issues/new?template=adapter_request.yml)**
- [ ] **3D-Printable Desk Stands & Cases (STEP / STL)** + Community Character Creator Kit

---

<details>
<summary><strong>For Developers &amp; Hardware Hackers — Architecture, Protocols, Local Builds &amp; Tests</strong></summary>

### Repository Map

```text
BotBod/
├── AGENTS.md              # Coding-agent playbook (Board HAL, AI Adapters, Avatars, Compliance & Tests)
├── spec/                  # Open contracts (BBP-Lite/1.0, BBP-BLE/1.0, Adapter-ABI/1.0, MCP-Physical/1.0) & test vectors
├── hub/                   # Self-hosted FastAPI Hub, AI Wardrobe Studio, provisioning tokens & remote MCP-Physical server
├── adapters/              # 9 pluggable northbound AI adapters + shared adapter SDK
├── firmware/
│   ├── botbod-esp32/      # Native ESP-IDF 6.0.3 firmware (Waveshare 1.75C, 60 FPS BBDV01, wireless wardrobe & magic transform)
│   ├── botbod-sf32/       # Native SiFli SF32LB52-ULP (Huangshan-Pi) firmware with hardware GPU + 6-axis IMU
│   ├── botbod-zephyr/     # Zero-heap C99 Zephyr BLE pendant firmware
│   ├── bbp-lite-4g/       # Shared zero-heap C99 protocol core for ESP32 & 4G Cat.1
│   └── assets/            # Non-GPL avatar render & BBDV01/BBHD01/BBPIX01 packing pipeline
├── companion/             # BBP-BLE/1.0 <-> BBP-Lite/1.0 phone relay core
├── web/                   # Multilingual Web Flasher, Character Gallery & static console
├── console-ui/            # React/Vite console source (prebuilt static bundle in console-dist/)
├── deploy/                # Quickstart script, Docker Compose & Cloudflare Tunnel configs
└── scripts/               # Apache-2.0 compliance gate & offline release asset sync script
```

### Offline Web Flasher & Verification Commands

```bash
# 1. Sync prebuilt firmware, character packs & starter wardrobe outfits from GitHub Releases (with SHA-256 verification)
bash scripts/fetch_release_assets.sh --with-wardrobe
python3 -m http.server 8000 --bind 127.0.0.1 --directory web

# 2. Run Python 3.12 test suites, Apache-2.0 compliance & full-stack i18n gates
uv venv .venv --python 3.12 && uv sync --locked --all-packages
.venv/bin/python scripts/check_compliance.py --root . --verbose
.venv/bin/python scripts/check_i18n.py --strict-full --verbose
.venv/bin/ruff check spec scripts hub adapters companion firmware web deploy \
  --exclude "firmware/*/build" --exclude "firmware/*/managed_components"
.venv/bin/python spec/test-vectors/generator.py --check
.venv/bin/pytest spec hub adapters companion firmware scripts/tests web/test_make_manifest.py web/test_build_avatar_gallery.py -v

# 3. Run Web Flasher & Character Gallery offline tests (Node 22+)
find web/tests -type f -name "*.test.mjs" -print0 | xargs -0 node --test

# 4. Build Waveshare 1.75C firmware from source (ESP-IDF 6.0.3)
./firmware/botbod-esp32/scripts/build_waveshare_175c.sh --pack-web
```

- Architecture Decision Records: [ADR-0001](docs/adr/ADR-0001-upstream-submodule-and-compliance.md) · [ADR-0002](docs/adr/ADR-0002-dual-southbound-protocols.md) · [ADR-0003](docs/adr/ADR-0003-asymmetric-mcp-and-adapters.md) · [ADR-0004](docs/adr/ADR-0004-four-track-versioning.md) · [ADR-0005](docs/adr/ADR-0005-full-autonomy-strip-muse.md) · [ADR-0006](docs/adr/ADR-0006-muse-northbound-adapter-and-r5-boundary.md) · [ADR-0007](docs/adr/ADR-0007-skydive-mac-native-adapter.md)
- Docs: **[Skydive for Mac Setup Guide](docs/guides/en/skydive-mac-setup.md)** · **[3-Minute Zero-Tunnel & OpenAI Dots Setup Guide](docs/guides/en/openai-dots-setup.md)** · **[Multilingual Architecture & Add-a-Language Guide](docs/guides/en/i18n-architecture.md)** · [Changelog](CHANGELOG.md) · [Coding Agent Guide](AGENTS.md) · [System Overview](docs/architecture/overview.md) · [Security Model](docs/architecture/security-model.md) · [Adapter Guide](docs/guides/en/adapter-development.md) · [Board Flashing](docs/guides/en/board-flashing.md) · [Voice & Grok Setup](docs/guides/en/voice-and-grok-bot-setup.md) · [Contributing](CONTRIBUTING.md) · [Security Policy](SECURITY.md)

</details>

---

<div align="center">
  <p>Open-sourced under <strong>Apache License 2.0</strong> (<a href="LICENSE">LICENSE</a>).</p>
  <sub>If you'd love an open AI companion on your desk, give <strong>BotBod</strong> a ⭐ Star!</sub>
</div>
