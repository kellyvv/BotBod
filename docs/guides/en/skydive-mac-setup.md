# Skydive for Mac Native Bridge Setup Guide

**English** · [简体中文](../skydive-mac-setup.md)

This guide walks through setting up BotBod `v0.4.0`'s optional **`skydive-mac`** northbound adapter and universal edge reverse-WebSocket bridge (`WS /ws/edge/v1/{bot_id}`) so you can voice-wake, coordinate, and physically approve Skydive desktop actions on macOS from any BotBod hardware terminal.

<div align="center">
  <img src="../../assets/skydive-bridge.png" width="100%" alt="BotBod Skydive for Mac native bridge and physical approval flow" />
</div>

> **Architecture note**: Your physical hardware always connects **directly to the Hub** (`/ws/bbp-lite/v1`) and never routes through your Mac. Because `Skydive.app` runs only on macOS and exposes no public cloud API, `relay.py` initiates an outbound encrypted WebSocket connection (`reverse_ws`) from your Mac to your cloud Hub. When your Mac is asleep or offline, your hardware continues talking normally to cloud agents such as OpenAI Dots, Gemini, or Grok.

---

## 1. Three Open Deployment Modes

<div align="center">
  <img src="../../assets/edge-bridge-modes.png" width="100%" alt="Three open deployment modes for Skydive adapter" />
</div>

| Mode | `transport_mode` | Best For | Hub Platform | Credential Policy |
| :--- | :---: | :--- | :---: | :--- |
| **Always-On Cloud Hub** *(Recommended)* | `reverse_ws` | 24/7 Linux or Docker Hub; Mac sits behind NAT at home, office, or in the cloud with **zero inbound ports** | Linux / Docker / macOS | Single 32–256 char `edge_token` validated passively via `Authorization: Bearer` |
| **Local Mac Direct** | `stdio` *(default)* | Hub and Skydive run on the same Mac | macOS only | Strictly zero credentials, zero network |
| **Local Docker Bridge** | `unix_socket` | Containerized Hub bridged to the host Mac Swift helper | Container / macOS | Strictly zero credentials |

---

## 2. Build the Native macOS Bridge Host

1. **Prerequisites**:
   - A macOS machine kept logged in and unlocked while controlling desktop tasks.
   - The host app bundle containing `Skydive.app` (`com.openai.codex`; verified automatically by Apple code-signing Team ID and highest version).
   - Xcode Command Line Tools (`swiftc`) and Python 3.12.
2. **Build the zero-dependency Swift binary**:
   ```bash
   cd adapters/skydive-mac/native/macos
   ./build.sh
   ```
   The compiled binary is written to `adapters/skydive-mac/native/macos/build/botbod-skydive-host` (ignored by `.gitignore`).
3. **Run a read-only self-check** (does not launch or interact with Skydive):
   ```bash
   ./build/botbod-skydive-host --version
   ./build/botbod-skydive-host --self-check
   ```
   If macOS reports missing **Accessibility** or **Post Event / Input Monitoring** permissions, grant them manually in **System Settings → Privacy & Security**.

---

## 3. Mode 1: Always-On Cloud Hub + Mac Reverse WSS (`reverse_ws`)

### Step 1 — Generate a high-entropy edge token (at least 32 characters)

```bash
openssl rand -base64 36
```

### Step 2 — Enable `skydive-mac` on your cloud Hub

- **Install the adapter** (the core package has zero third-party network dependencies and installs cleanly on Linux):
  ```bash
  uv pip install --no-deps -e ./adapters/skydive-mac
  ```
- **Enable in config or Web Console** (paste the token into the `writeOnly` `edge_token` field, or inject `BOTBOD_SKYDIVE_MAC_EDGE_TOKEN` via environment variable):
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
- **Reverse proxy allowlist (Nginx example)**: expose `WS /ws/edge/v1/{bot_id}` with WebSocket upgrade headers and long timeouts, and reject tokens in query strings at the proxy edge:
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

### Step 3 — Store the token on your Mac and run a `--once` heartbeat check

```bash
mkdir -p "$HOME/Library/Application Support/BotBod"
chmod 700 "$HOME/Library/Application Support/BotBod"
printf '%s\n' '<replace-with-your-edge-token>' > "$HOME/Library/Application Support/BotBod/skydive-edge.token"
chmod 600 "$HOME/Library/Application Support/BotBod/skydive-edge.token"

# Optional [relay] extra installs websockets>=14.0 on the Mac only
.venv/bin/pip install -e "./adapters/skydive-mac[relay]"

# --once verifies TLS, Bearer auth, and one edge_ping/edge_pong without touching Skydive
.venv/bin/python -m botbod_adapter_skydive_mac.relay \
  --hub-url wss://hub.example.com/ws/edge/v1/skydive-mac \
  --token-file "$HOME/Library/Application Support/BotBod/skydive-edge.token" \
  --once
```

Once `edge_pong` succeeds, drop `--once` to keep the relay running with automatic exponential backoff (`1s → 30s`). For login persistence on macOS, copy and customize [`adapters/skydive-mac/native/macos/dev.botbod.skydive-relay.plist.example`](../../../adapters/skydive-mac/native/macos/dev.botbod.skydive-relay.plist.example).

- **Headless / mic-less cloud Mac**: pass `--disable-voice` to keep text desktop tasks and physical approvals while rejecting voice-wake requests.
- **Multiple Macs**: register separate adapter instances with custom `bot_id`s (e.g., `skydive-home`, `skydive-office`) and distinct tokens; each relay connects to `/ws/edge/v1/<bot_id>`.
- **Local `stdio` and `unix_socket` modes**: see [`adapters/skydive-mac/README.md`](../../../adapters/skydive-mac/README.md).

---

## 4. Voice Commands & Safety Guardrails

Default English voice aliases: `skydive`, `ask skydive`, `sky dive` (built-in Chinese aliases are also enabled by default; switch to the [Chinese guide](../skydive-mac-setup.md) for Chinese examples).

| Action | Example Voice Commands |
| :--- | :--- |
| Wake & open Skydive voice session | `"Open Skydive"`, `"Wake up Skydive"`, `"Start Skydive"` |
| One-shot task (stay on default AI) | `"Ask Skydive to summarize the active window"` |
| Stop / close Skydive | `"Close Skydive"`, `"Stop Skydive"`, `"Quit Skydive"` |
| Switch back to default AI | `"Switch back to default"`, `"Return to default"` |

> You can customize aliases for any language in the Web Console under `routing.voice_aliases`. The built-in explicit active-turn cancel phrase currently matches Chinese phrasing (documented in the [Chinese guide](../skydive-mac-setup.md)).

**Security defaults**:
- Query-string tokens are strictly rejected and no plaintext `--token` CLI flag exists; the Hub compares SHA-256 digests with `hmac.compare_digest` and redacts audit logs.
- `require_approval_for_write: true` pauses write, send, delete, and submit actions behind a physical hardware approval card until you press the button to approve.
- Sensitive prompts (passwords, OTPs, payment cards, API keys, `Bearer` tokens) are blocked before reaching the desktop bridge.
- **No blind retries after submission**: if a connection drops or times out after `run_task` is dispatched, `retryable` is forced to `false` so you can verify desktop state first.

See [ADR-0007](../../adr/ADR-0007-skydive-mac-native-adapter.md) for full architectural details.
