# AGENTS.md — Coding Agent Guide for BotBod

This file gives coding agents (**Claude Code**, **Cursor**, **Codex**, **Antigravity**, and others) the exact architecture boundaries, playbooks, compliance guardrails, and offline test commands needed to contribute safely to **BotBod** (Apache-2.0).

> **Project paradigm:** *One open body, any personal AI.* Keep the **AI brain** (`adapters/`), the **self-hosted Hub** (`hub/`), and the **physical hardware** (`firmware/`, `companion/`, `web/`) strictly decoupled.

---

## 1. Repository Map & Strict Boundaries

```text
BotBod/
├── spec/                  # Frozen open contracts & cross-language test vectors:
│                          #   BBP-Lite/1.0, BBP-BLE/1.0, Adapter-ABI/1.0, MCP-Physical/1.0
├── hub/                   # Self-hosted FastAPI Hub (Python 3.12)
│   └── src/botbod_hub/    # One-way layering: security -> registry -> media -> core ->
│                          #   provisioning / mcp_server / gateways/bbp_lite
├── adapters/              # Independent northbound AI plugins + shared SDK (adapters/_sdk/)
├── firmware/
│   ├── botbod-esp32/      # Native ESP-IDF 6.0.3 firmware (Waveshare 1.75C reference board)
│   ├── botbod-sf32/       # Native SiFli SF32LB52-ULP firmware (LCKFB Huangshan-Pi)
│   ├── botbod-zephyr/     # Zero-heap C99 Zephyr BLE wearable pendant firmware
│   ├── bbp-lite-4g/       # Shared zero-heap C99 BBP-Lite/1.0 protocol core
│   └── assets/            # Original non-GPL avatar rendering & BBDV01/BBHD01/BBPIX01 packers
├── companion/             # Phone/edge BBP-BLE/1.0 <-> BBP-Lite/1.0 relay core
├── web/                   # Multilingual Web Serial Flasher, Character Gallery & board registry
├── console-ui/            # React/Vite console source (prebuilt static bundle in console-dist/)
├── deploy/                # Quickstart script, Docker Compose & Cloudflare Tunnel configs
└── scripts/               # Apache-2.0 compliance gate & offline release asset sync
```

**Do NOT break these architectural invariants:**
1. **Zero vendor branches inside Hub core** — Never add provider-specific `if/elif` logic in `hub/src/botbod_hub/core/` or `hub/src/botbod_hub/gateways/bbp_lite/`. All AI integrations live exclusively under `adapters/<bot-id>/`.
2. **Preserve one-way layering in `hub/`** — `security/` is the lowest layer with zero external network dependencies. Do not introduce reverse imports from `security/` or `registry/` into `core/` or `gateways/`.
3. **Contract-first changes in `spec/`** — If you change any JSON Schema or protocol vector, keep `spec/test-vectors/generator.py --check` green and run cross-language tests across `spec/`, `hub/`, `companion/`, and `firmware/`.
4. **Never break physical sovereignty** —
   - No silent remote mic activation (`botbod_speak` must never open the mic; capture starts only from a local physical trigger).
   - Sensitive actions require a fresh physical approval (`approval_id`, one-time `interaction_id`, high-entropy `nonce_token`, strict `expires_at_ms`) with **fail-closed deny** on timeout, disconnect, replay, or ledger failure.
   - Never burn irreversible hardware security eFuses by default.
   - Never log raw secrets (`bbsdk_`, `bbdt_`, `bbrt_`, `Authorization` headers, Wi-Fi passwords, webhook signing keys, or user voice content); log byte length + SHA-256 prefix only.

---

## 2. Playbook A — Porting a New Development Board (Board HAL)

### Option 1: ESP32-S3 / ESP-IDF 6.0.3 Target (`firmware/botbod-esp32/`)
1. **Implement the Board HAL** defined in [`firmware/botbod-esp32/main/board_hal.h`](firmware/botbod-esp32/main/board_hal.h), using [`firmware/botbod-esp32/main/board_waveshare_s3_175c.c`](firmware/botbod-esp32/main/board_waveshare_s3_175c.c) as the reference implementation:
   - Identity & display lifecycle: `botbod_board_info()`, `botbod_board_init()`, `botbod_board_display()`, `botbod_board_display_lock()`, `botbod_board_display_unlock()`.
   - Brightness & sleep: `botbod_board_set_brightness()`, `botbod_board_get_brightness()`, `botbod_board_set_display_sleep()`, `botbod_board_is_display_asleep()`.
   - Physical buttons: `botbod_board_poll_buttons()` returning `BOTBOD_BTN_*` bitmasks (with edge debounce for approve/deny/PTT).
   - Audio & ambient sensing: `botbod_board_audio_open()`, `botbod_board_audio_read()`, `botbod_board_audio_probe_ambient()`, `botbod_board_audio_write()`, `botbod_board_audio_write_rate()`, volume/speaker/mic-gain accessors, `botbod_board_get_audio_level()`, and `botbod_board_is_speaker_recent()`.
2. **Wire build & partitions**:
   - Register the new board source in [`firmware/botbod-esp32/main/CMakeLists.txt`](firmware/botbod-esp32/main/CMakeLists.txt) and create a board build script modeled on [`firmware/botbod-esp32/scripts/build_waveshare_175c.sh`](firmware/botbod-esp32/scripts/build_waveshare_175c.sh).
   - Keep `CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y`, `CONFIG_MBEDTLS_CERTIFICATE_BUNDLE=y`, `CONFIG_ESP_TLS_INSECURE=n`, and keep offline wakeword flags disabled by default (`# CONFIG_BOTBOD_WAKEWORD_ENABLE is not set`).
   - Preserve dual OTA slots and an explicit protected NVS partition (see [`firmware/botbod-esp32/partitions.csv`](firmware/botbod-esp32/partitions.csv), where Waveshare 1.75C uses `0x10000` partition table, `[0x11000, 0x1D000)` NVS, and `0xC20000` 19 MiB `bb_media`).
3. **Register in the Web Flasher with NVS anti-brick protection**:
   - Add the board entry to [`web/boards.json`](web/boards.json) using a `botbod-*` or vendor-neutral `board` slug, USB `VID:PID`, `partition_table_offset`, exact `nvs_range`, and optional `pacing` (e.g. `{"chunk": 32, "factor": 2}` for CH342 USB-UART chips without hardware flow control).
   - **Never ship a merged `0x0` full-flash image.** Always export partitioned artifacts through [`web/make_manifest.py`](web/make_manifest.py) so both Python and browser validators reject any chunk touching `[0x9000, 0xF000)` or the board's exact `nvs_range`.
   - For ESP32-S3 flashing, verify MD5 after write (`--after no-reset`), trigger `watchdog-reset`, and keep `DTR=false, RTS=false` when reading `>version` / `>status` at `115200` baud.

### Option 2: Non-ESP32 MCU Target (SiFli / Zephyr / Cellular)
- Follow [`firmware/botbod-sf32/`](firmware/botbod-sf32/README.md) (SiFli SF32LB52-ULP + RT-Thread) or [`firmware/botbod-zephyr/`](firmware/botbod-zephyr/) (zero-heap C99 BLE pendant).
- Reuse the zero-heap C99 protocol core in [`firmware/bbp-lite-4g/`](firmware/bbp-lite-4g/) and add host-side `pytest` + ASan/UBSan tests before submitting.

---

## 3. Playbook B — Adding a New Personal AI Adapter (`Adapter-ABI/1.0`)

Read [`docs/guides/adapter-development.md`](docs/guides/adapter-development.md) first, then scaffold an isolated package under `adapters/<bot-id>/`:

```text
adapters/<bot-id>/
├── pyproject.toml
├── manifest.json                 # Validated against spec/adapter-abi/v1/manifest.schema.json
├── README.md                     # Setup steps, credential scopes & limitations
├── src/botbod_adapter_<name>/
│   ├── __init__.py
│   └── adapter.py                # Subclass of botbod_adapter_sdk.BotAdapter
└── tests/
    └── test_adapter.py           # 100% offline pytest simulation suite
```

1. **Choose the matching in-repo reference pattern**:
   - Official Webhook + outbound remote MCP: [`adapters/grok-bot/`](adapters/grok-bot/)
   - Local zero-network Unix domain socket daemon (`unix://` only): [`adapters/local-companion/`](adapters/local-companion/)
   - Collaboration channel bridge with swappable transport interface: [`adapters/openai-dots/`](adapters/openai-dots/), [`adapters/bytedance-xiaodou/`](adapters/bytedance-xiaodou/)
   - Full-duplex realtime voice stream: [`adapters/coze/`](adapters/coze/)
   - Generic webhook / IM socket: [`adapters/generic-webhook/`](adapters/generic-webhook/), [`adapters/im-socket/`](adapters/im-socket/)
2. **Implement the `BotAdapter` async interface** (subclass `botbod_adapter_sdk.BotAdapter` from `adapters/_sdk/src/botbod_adapter_sdk/models.py`):
   - `async def health_check(self) -> HealthStatus`
   - `async def dispatch_turn(self, turn_ctx: TurnContext) -> DispatchAck`
   - `async def cancel_task(self, task_id: str) -> CancelAck`
   - `async def submit_approval(self, approval_id: str, decision: ApprovalDecisionInput) -> ApprovalAck`
   - `async def subscribe_events(self, sink: EventSink) -> None`
   - `async def open_voice_stream(self, session: VoiceSessionInput) -> VoiceStreamHandle` *(base class raises `UNSUPPORTED_CAPABILITY` by default; override only when `capabilities.realtime_voice` is `true`)*
   - Optional lifecycle cleanup: `async def close(self) -> None`
3. **Keep inbound/outbound clean**:
   - Adapters handle inbound turn dispatch and event streaming; outbound hardware control (speech, cards, physical approval, sensors) goes through the Hub's `MCP-Physical/1.0` server.
   - Never reverse-engineer closed clients or bundle private credentials; reuse `SafeHttpClient`, `AdapterErrorCode`, `redact_text`/`mask_secret`, and Standard Webhooks HMAC helpers from `adapters/_sdk/`.
   - Write offline tests covering signature verification, normal dispatch, timeout/rate-limit error mapping, approval submission, and reconnect handling.

---

## 4. Playbook C — Creating & Packing an Original Character Avatar

All artwork and generated media streams must be **100% original and Apache-2.0 compatible**, rendered on pure pitch-black AMOLED backgrounds with circular display safe-zone gating (`r >= 0.945` zeroed):

1. **60 FPS 466x466 Layered Soft-Body Pipeline (`BBDV01`)**:
   - Place original source layers and declarative `char.json` under `firmware/assets/src/<char-id>/` (inspect existing entries in `firmware/assets/src/` for conventions).
   - Render seamless 466x466 frame sequences with [`firmware/assets/avatar3d/render_avatar_60fps.py`](firmware/assets/avatar3d/render_avatar_60fps.py).
   - Pack and verify bit-exact roundtrip decoding against the firmware C11 decoder via [`firmware/assets/avatar3d/pack_bbdv.py`](firmware/assets/avatar3d/pack_bbdv.py):
     - Stay strictly under the **19 MiB** `bb_media` partition cap (`0xC20000`).
     - Map core clip slots `0..6` (`0: idle`, `1: waking`, `2: working`, `3: making_something`, `4: waiting_for_subagents`, `5: milestone_level_up`, `6: idle_blink`), optional living-mood extension slots `7..15`, and reserved custom slots `16..23` (see `botbod_bbdv_clip_id_t` in [`firmware/botbod-esp32/components/botbod_bbhd/include/botbod_bbdv.h`](firmware/botbod-esp32/components/botbod_bbhd/include/botbod_bbdv.h)).
2. **Lightweight / Alternative Non-GPL Formats** (see [`firmware/assets/README.md`](firmware/assets/README.md)):
   - `BBPIX01` static pixel packs: `firmware/assets/generate_avatar.py` + `firmware/assets/validate_pack.py`.
   - `BBHD01` 466x466 30 FPS hotspot packs: `firmware/assets/avatar3d/pack_bbhd.py`.
   - `BBAV01` / `MAV` non-GPL H.264 packs (`libopenh264` / `h264_videotoolbox` only): `pack_mav.py` + `validate_mav.py --verify-stream`.
3. **Register in the Browser Character Gallery**:
   - Add metadata to `AVATAR_CATALOG_SPECS` in [`web/build_avatar_gallery.py`](web/build_avatar_gallery.py) and rebuild to emit NVS-safe `*-media.manifest.json` (hot-swap without erasing Wi-Fi/Hub settings), `*-full.manifest.json` (fresh install), and `avatars/catalog.json`.
   - Verify with `pytest web/test_build_avatar_gallery.py` and `node --test web/tests/avatars-gallery.test.mjs`.

---

## 5. Five Non-Negotiable Compliance Gates (`scripts/check_compliance.py`)

Every PR is scanned zero-exception by [`scripts/check_compliance.py`](scripts/check_compliance.py). Never introduce violations of:

1. **R1 — Apache-2.0 Original Visual Assets Only**: No third-party proprietary avatar assets, animation files, or references.
2. **R2 — No Third-Party Brand Wakewords**: Offline wakeword switches remain off by default (`CONFIG_BOTBOD_WAKEWORD_ENABLE=n`); never commit proprietary wakeword models or enable flags.
3. **R3 — No Private Signing Keys**: Never commit `.pem`/`.key`/`.der` private keys or hardcoded sample signing key bindings (both file hash and derived public-key SPKI hash are checked).
4. **R4 — Strictly Non-GPL Video/Avatar Codecs**: Never add GPL video encoder libraries, flags, headers, or build scripts; use only BotBod's native `BBDV01`/`BBHD01`/`BBPIX01`, `libwebp`, `libopenh264`, or OS hardware encoders.
5. **R5 — Vendor-Neutral Self-Hosted Defaults**: Never hardcode closed third-party control-plane domains or proprietary token prefixes; always use user-configured self-hosted URLs and BotBod autonomous tokens (`bbsdk_`, `bbdt_`, `bbrt_`).
6. **No Symlinks (`SYMLINK-GUARD`)**: Do not place symlinks inside managed repository directories (for example, `firmware/assets/dist/botbod_idle.bbpix` must remain a real file copy).

---

## 6. Mandatory Offline Verification Commands

Run these checks locally before opening a PR or finishing any agent task:

```bash
# 0. One-time Python 3.12 workspace environment setup (installs hub, companion & all adapters)
uv venv .venv --python 3.12 && uv sync --locked --all-packages

# 1. Five-rule Apache-2.0 compliance gate (must pass with 0 violations)
.venv/bin/python scripts/check_compliance.py --root . --verbose

# 2. Python lint (Ruff — matches CI scope)
.venv/bin/ruff check spec scripts hub adapters companion firmware web deploy \
  --exclude "firmware/*/build" --exclude "firmware/*/managed_components"

# 3. Deterministic protocol test-vector drift check
.venv/bin/python spec/test-vectors/generator.py --check

# 4. Full Python offline unit & host-C test suite
.venv/bin/pytest spec hub adapters companion firmware scripts/tests \
  web/test_make_manifest.py web/test_build_avatar_gallery.py -v

# 5. Deploy & concurrency integration suites (run separately from root tests/ to avoid module-name clash)
.venv/bin/pytest deploy/tests -v
.venv/bin/pytest tests/tier5 -v

# 6. Web Flasher & Character Gallery offline tests (Node 22+)
find web/tests -type f -name "*.test.mjs" -print0 | xargs -0 node --test
```

Additional targeted checks when touching embedded firmware:

```bash
# Zero-heap C99 protocol & BLE host ASan/UBSan test suites
make -C firmware/bbp-lite-4g test
make -C firmware/botbod-zephyr/tests test

# Zephyr C static safety scan (run whenever modifying firmware/botbod-zephyr/)
.venv/bin/python firmware/botbod-zephyr/scripts/check_firmware_safety.py \
  firmware/botbod-zephyr --strict-layout --format json

# Waveshare 1.75C ESP-IDF 6.0.3 cross-build + Web Flasher pack (requires IDF_PATH)
./firmware/botbod-esp32/scripts/build_waveshare_175c.sh --pack-web

# LCKFB Huangshan-Pi SF32LB52-ULP build (requires SiFli-SDK)
bash firmware/botbod-sf32/scripts/build_and_flash_lchspi.sh
```

---

## 7. Editing & Hygiene Checklist for Agents

- Keep diffs focused on the requested scope; do not reformat unrelated files.
- Never commit personal machine paths, `.env` secrets, build artifacts, or prebuilt `.bbdv`/`.bin` binaries into Git (release binaries are distributed via GitHub Releases and fetched with `bash scripts/fetch_release_assets.sh`).
- If you add or rename docs/assets referenced by `README.md` or `README_CN.md`, verify every relative link and image path resolves cleanly on disk.
- Keep consumer-facing copy in `README.md` / `README_CN.md` warm, approachable, and jargon-free; place low-level firmware, protocol, and build internals inside the collapsed developer section or `docs/`.
