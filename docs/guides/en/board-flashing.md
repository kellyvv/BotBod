# Hardware Boards, Autonomous Native Firmware Build & Safe Flashing Guide

> Language: **English** | [简体中文](../board-flashing.md)

## 1. Autonomous Hardware Ecosystem Overview

Per [ADR-0005: Full Autonomy Evolution](../../adr/ADR-0005-full-autonomy-strip-muse.md), BotBod operates on a 100% autonomous embedded codebase and browser-based Web Serial flashing stack with zero external proprietary submodules and zero linker symbol-wrapping hacks:

- **Web Flasher Board Registry (`web/boards.json`)**: Lists **24** autonomous `botbod-*` and brand-neutral development board definitions. The flagship reference target is the **Waveshare ESP32-S3-Touch-AMOLED-1.75C** (`botbod-waveshare-s3-175c`, USB VID/PID `303a:1001`), alongside circular displays, square displays, desktop voice boxes, e-paper terminals, and portable boards requiring CH342 serial pacing.
- **Autonomous Native ESP32 Firmware (`firmware/botbod-esp32/`)**: Built as a standard native ESP-IDF `6.0.3` project over a unified board hardware abstraction layer (`main/board_hal.h`), versioned independently via `version.txt` (currently `0.3.2`), and directly mounting the repository's zero-heap C99 protocol core (`firmware/bbp-lite-4g/`).
- **Standalone Zephyr Ultra-Low-Power BLE Pendant (`firmware/botbod-zephyr/`)**: Pure zero-heap C99 implementation of the `BBP-BLE/1.0` over-the-air specification, versioned via `version.txt` (currently `1.0.0`), paired with the phone/SBC relay core in `companion/`.
- **4G Cat.1 Protocol Core & Visual Asset Pipeline**: `firmware/bbp-lite-4g/` provides the zero-heap C99 `BBP-Lite/1.0` core and offline drop-proof audio queue; `firmware/assets/` provides the dependency-free Python generators for `BBPIX01` pixel packs (`dist/botbod_{idle,64,96}.bbpix`) and `BBHD01` 466×466 retina hotspot packs (`dist/starling_fluff_466.bbhd`).

## 2. Autonomous Native ESP32 Firmware (`firmware/botbod-esp32/`)

### 2.1 Module Layout

```text
firmware/botbod-esp32/
├── CMakeLists.txt                   # Standard native ESP-IDF root project (zero external proprietary submodules)
├── version.txt                      # Independent firmware version (currently 0.3.2)
├── partitions.csv                   # 0x10000 partition table offset, 48 KiB NVS zone & dual 4 MB OTA slots
├── sdkconfig.defaults               # ESP32-S3 32 MB Flash, 8 MB octal PSRAM & security defaults
├── main/
│   ├── board_hal.h                  # Unified board HAL (display, buttons, audio, brightness)
│   ├── board_waveshare_s3_175c.c    # Waveshare 1.75C flagship board driver
│   ├── app_main.c                   # LVGL 9 scene loop, visual asset decoding & hardware approval flow
│   ├── botbod_net_bbp.c             # Wi-Fi stack, /device_token/mint self-activation & BBP-Lite/1.0 WSS client
│   └── botbod_serial_console.c      # Native USB-Serial-JTAG 4-in-1 serial provisioning console
├── components/
│   ├── bbp_lite/                    # Directly mounts firmware/bbp-lite-4g/ zero-heap C99 core
│   ├── botbod_bbhd/                 # 466×466 retina hotspot engine botbod_bbhd_engine & BBPIX01 decoder botbod_bbpix
│   └── botbod_core/                 # Pure C99 serial self-activation & 466×466 3-state approval state machine
└── scripts/
    └── build_waveshare_175c.sh      # One-command cross-compilation & Web Flasher manifest bundler
```

### 2.2 Security & Compliance Defaults (`sdkconfig.defaults`)

- **Partition Layout & Anti-Brick Rollback**: `CONFIG_PARTITION_TABLE_OFFSET=0x10000` and `CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y` preserve dual 4 MB OTA rollback slots and the protected `[0x11000, 0x1D000)` NVS region;
- **Secure Transport Defaults**: `CONFIG_MBEDTLS_CERTIFICATE_BUNDLE=y`, `CONFIG_ESP_TLS_INSECURE=n`, and `CONFIG_ESP_HTTP_CLIENT_ENABLE_HTTPS=y`;
- **Offline Wake Words Disabled by Default**: `# CONFIG_BOTBOD_WAKEWORD_ENABLE is not set` — third-party branded wake-word models are strictly prohibited across builds;
- **Production Secure Boot Signing Keys**: Signed release builds must use an independently generated private key—reusing any public development test key is blocked by dual SHA-256 verification in `scripts/check_compliance.py`.

### 2.3 Host-Side Unit Tests & Adding New Boards

Run the host-side native firmware unit tests (covering `botbod_core`, `botbod_bbhd`, and `botbod_bbpix` edge cases):

```bash
.venv/bin/pytest firmware/botbod-esp32 -v
```

To add support for another ESP32-S3 board, implement `board_hal.h` in a new file under `firmware/botbod-esp32/main/` and register the board in `web/boards.json` using a `botbod-*` or neutral identifier.

## 3. Standalone Zephyr Ultra-Low-Power BLE Pendant (`firmware/botbod-zephyr/`)

1. **Protocol & State Machine**: Zero-heap implementation of all 10 frame types and 7 gestures in `spec/bbp-ble/v1/`, featuring 30 ms software button debouncing, short-press approve / long-press reject with fail-closed TTL expiration, double-press agent switching, pre-auth hiding of offline recording counts, and safe buffer release only after `queue_ack`.
2. **Host-Side Verification & Embedded Static Safety Scan**:
   ```bash
   # Dual-compiler + ASan/UBSan + byte-for-byte cross-language check against bbp_ble_frames.json + static scan
   .venv/bin/pytest firmware/botbod-zephyr -v

   # Run standalone embedded C safety scanner (catches log secret leaks & partial serial matching)
   .venv/bin/python firmware/botbod-zephyr/scripts/check_firmware_safety.py \
     firmware/botbod-zephyr --strict-layout --format json
   ```
3. **Target Cross-Compilation & Flashing**:
   - Build with standard Zephyr tooling via `west build --sysbuild` and flash via `pyocd flash -t nrf54l`;
   - Run `.venv/bin/pytest companion -v` to verify the paired outdoor `BBP-BLE/1.0 ↔ BBP-Lite/1.0` mobile/SBC relay core in `companion/`.

## 4. Partition-Safe Flashing & Anti-Brick Guardrails

Whether you flash via the browser Web Flasher (`web/`) or command-line `esptool`, the following guardrails are mandatory (enforced in `web/make_manifest.py`, `web/manifest-validator.js`, `web/flasher-hooks.js`, and `web/paced-serial.js`):

1. **Never Flash a Single Merged Whole-Chip Image; Always Skip NVS**:
   - `web/make_manifest.py` reads `flasher_args.json` from the ESP-IDF build directory and exports individual partition images plus `manifest.json` at their exact hexadecimal offsets;
   - Both backend and frontend validators hard-block single `0x0` merged images and any segment overlapping either the default protected range `[0x9000, 0xf000)` or a board's real NVS partition (for example `[0x11000, 0x1D000)` on the Waveshare 1.75C), guaranteeing Wi-Fi credentials and device tokens survive firmware upgrades.
2. **Pre-Flash Capacity Check & CH342 Serial Pacing**:
   - The Web Flasher verifies real chip flash capacity is at least `min_flash_bytes` before erasing—if insufficient, it aborts cleanly without erasing;
   - For boards using CH342 USB-UART bridges without hardware flow control (such as `botbod-sensecap-watcher` declaring `pacing: { chunk: 32, factor: 2 }` in `web/boards.json`), paced chunked writes are enabled automatically to prevent high-baud packet drops.
3. **Post-Write MD5 Verification, Chip-Specific Reset & Version Readback**:
   - Command-line flashing must pass `--after no-reset` during writes and confirm `Hash of data verified` for every segment;
   - After verification succeeds, **ESP32-S3 chips must use `watchdog-reset`** for a clean cold boot (preventing fallback to ROM download mode or boot-failure counters), while other chips use `hard-reset`;
   - After reboot, connect at `115200` baud (keeping `DTR=false, RTS=false`), send `>version` and `>status` to verify the firmware version and `protocol: "bbp_lite"`, then write your self-hosted Hub URL and `bbsdk_` provisioning token via the Web Console or serial prompt.

## 5. Waveshare 1.75C One-Command Build & Hardware Acceptance

For the flagship **Waveshare ESP32-S3-Touch-AMOLED-1.75C** (`botbod-waveshare-s3-175c`), use the bundled cross-compile and Web Flasher packaging script (requires local ESP-IDF `>= 6.0.3` with `IDF_PATH` set or installed at `$HOME/esp/esp-idf-v6.0.3`):

```bash
./firmware/botbod-esp32/scripts/build_waveshare_175c.sh --pack-web
```

- Isolated build outputs are placed in the gitignored directory `firmware/botbod-esp32/build/waveshare-s3-175c/`;
- `--pack-web` automatically runs `web/make_manifest.py` with strict NVS protection checks and exports partition binaries plus `manifest.json` into `web/firmware/botbod-waveshare-s3-175c/`;
- Actual partition offsets are `0x0` (bootloader), `0x10000` (partition table), `0x1D000` (OTA data), and `0x20000` (`ota_0` application slot)—completely bypassing both `[0x9000, 0xf000)` and the board's real NVS partition `[0x11000, 0x1D000)`.

For full command-line `esptool` invocations, 4-in-1 serial provisioning transcripts, 466×466 circular approval arbitration, and the 6-item closed-loop hardware acceptance criteria, see the [Waveshare 1.75C Hardware Acceptance Checklist (zh-CN)](../waveshare-175c-hardware-acceptance.md).
