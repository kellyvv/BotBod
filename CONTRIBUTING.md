# Contributing to BotBod

Thank you for helping build the open-source paradigm for personal AI agent hardware!

## Three High-Impact Ways to Contribute

1. **Port a New Development Board (Board HAL)**
   - Implement a new board adapter against [`firmware/botbod-esp32/main/board_hal.h`](firmware/botbod-esp32/main/board_hal.h) (or add an MCU target like `firmware/botbod-sf32/`).
   - Register board metadata (USB VID/PID, partition table offset, NVS protected range) in [`web/boards.json`](web/boards.json).
   - Verify NVS protection (`[0x11000, 0x1D000)` on Waveshare 1.75C or your board's exact NVS span) passes `web/test_make_manifest.py` and `web/tests/`.
2. **Create a New Personal AI Agent Adapter**
   - Follow [`docs/guides/adapter-development.md`](docs/guides/adapter-development.md) and implement the `Adapter-ABI/1.0` contract under `adapters/<your-adapter>/`.
   - Never reverse-engineer or bundle private credentials for closed clients; always use documented APIs, webhooks, or user-configured self-hosted bridges.
3. **Design & Share an Original 60 FPS Avatar**
   - Use our non-GPL pipeline under `firmware/assets/avatar3d/` to render pitch-black AMOLED 60 FPS loops and pack `BBDV01` streams.
   - Ensure all artwork and generated assets are 100% original and compatible with **Apache-2.0**.

## Mandatory Pre-PR Checklist

Before opening a Pull Request, please read [`AGENTS.md`](AGENTS.md) and run our local checks:

```bash
uv venv .venv --python 3.12 && uv sync --locked --all-packages
.venv/bin/python scripts/check_compliance.py --root . --verbose
.venv/bin/ruff check spec scripts hub adapters companion firmware web deploy \
  --exclude "firmware/*/build" --exclude "firmware/*/managed_components"
.venv/bin/python spec/test-vectors/generator.py --check
.venv/bin/pytest spec hub adapters companion firmware scripts/tests web/test_make_manifest.py web/test_build_avatar_gallery.py -v
find web/tests -type f -name "*.test.mjs" -print0 | xargs -0 node --test
```

## Five Non-Negotiable Compliance Rules

Every PR is automatically checked by [`scripts/check_compliance.py`](scripts/check_compliance.py):
1. **Apache-2.0 Original Assets Only** — No third-party proprietary avatar or animation files.
2. **No Third-Party Brand Wakewords** — Offline wakeword flags stay disabled by default; never commit proprietary wakeword models.
3. **No Hardcoded Private Signing Keys** — Never commit `.pem`/`.key` secrets or sample signing keys.
4. **No GPL Video Codecs** — Video/avatar encoding pipelines must stay strictly non-GPL.
5. **Vendor-Neutral Self-Hosted Defaults** — No hardcoded proprietary control-plane domains or personal tokens.
