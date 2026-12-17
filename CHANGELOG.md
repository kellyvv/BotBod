# Changelog / 更新日志

All notable changes to **BotBod** are documented in this file.
本项目遵循 [ADR-0004 四轨版本体系](docs/adr/ADR-0004-four-track-versioning.md) 与语义化版本约定。

---

## [v0.4.0] — 2026-12-17

### English Summary

#### Highlights
- **Native Skydive for Mac Adapter (`adapters/skydive-mac`, optional `companion-sdk`, Apache-2.0)** — Pure-autonomous bridge with zero dependency on external CLI wrappers; skipped by default unless explicitly enabled.
  - **Zero-dependency macOS Swift bridge host** (`native/macos/`): links only `Foundation`, `AppKit`, `ApplicationServices`, `Security`, and `Carbon`; selects the best signed `com.openai.codex` host automatically; supports `--version`, `--self-check`, and single-line NDJSON control.
  - **Three open deployment modes**:
    - `reverse_ws` *(Recommended for cloud Hubs)* — Always-on Linux/Docker Hub accepts outbound encrypted WSS from macOS with zero inbound ports, passive 32–256 char `edge_token` (`writeOnly: true`), and custom `bot_id` isolation for multiple Macs.
    - `stdio` *(default)* — Same-machine macOS direct pipes; strictly zero credentials and zero network.
    - `unix_socket` — Local Docker Hub bridged to the host Mac Unix socket; strictly zero credentials.
  - **Mac outbound relay (`python -m botbod_adapter_skydive_mac.relay`)**: keeps the core adapter free of network dependencies (`websockets>=14.0` lives under optional `[relay]`); enforces `wss://` (loopback `ws://` only with `--allow-insecure-loopback`); rejects embedded credentials, query-string tokens, and plaintext `--token` flags; supports `--token-file`, `--token-env`, `--disable-voice` (for mic-less cloud Macs), `--disable-tasks`, `--once` heartbeat check, exponential backoff (`1s → 30s`), and a `launchd` template (`dev.botbod.skydive-relay.plist.example`).
  - **Safety guardrails**: pre-flight sensitive text blocking, mandatory hardware physical approval for write/send/delete actions (`require_approval_for_write: true`), and non-retryable failure (`submitted=True, retryable=False`) if `run_task` disconnects or times out.
- **Universal Edge Reverse-WebSocket Gateway (`WS /ws/edge/v1/{bot_id}`)** — Brand-neutral `EdgeBridgeRegistry` in `hub/src/botbod_hub/core/edge_bridge.py`:
  - Subprotocol `botbod-edge.v1`, SHA-256 digest + `hmac.compare_digest` constant-time Bearer verification (min 32 chars), strict rejection of query-string tokens, 4 MiB frame cap, `edge_ping`/`edge_pong` heartbeat, single-active replacement (`4001`), token rotation disconnect (`4003`), redacted audit ledger entries, and automatic `edge_bridge` signature injection in `PluginLoader` / `ConsoleOrchestrator`.
  - Console cards classify `reverse_ws` as `cloud` and expose `edge_ws_url`, `edge_connected`, and redacted `edge_peer`.
- **Generic Voice Routing & Companion Listening Sync**:
  - `parse_voice_routing` supports one-shot mentions (prefix-stripping only for `session_wake` / `strip_voice_prefix` adapters so existing adapters keep raw utterances), persistent switching, empty `session_wake` launch, targeted stop, switch-back-to-default, and explicit active-turn cancellation.
  - `BbpLiteTranslator` reuses frozen `turn.ack` `listening` state to sync companion listening and resets to `idle` on disconnect or stop, without breaking `spec/bbp-lite/v1/envelope.schema.json`.
- **Hub Stage 1–4 Evolution & Console**:
  - SQLite storage layer (`hub/src/botbod_hub/storage/sqlite.py`), delivery receipts (`delivery.py`), companion identity (`identity.py`), async jobs & handoff (`jobs.py`), automation rules (`rules.py`), long-term memory (`long_memory.py`), multi-agent collaboration (`collaboration.py`), evolution API routes (`console/evolution_routes.py`), and media playout controller (`media/playout.py`).
  - Updated React console (`console-ui/` + synced `console-dist/` including `CompanionPage.tsx`) and `scripts/check_compliance.py` fast-path scanning for large binary assets.
- **ESP32-S3 Firmware & Web Flasher (2026-12-15 refresh)**:
  - Tap-to-talk duplex voice session (`botbod_voice_session.c`: single short press on `PWR` to start continuous listening, press again to submit; dedicated mic-mute toggle independent of mic gain).
  - Hardened WebSocket connection guard (`botbod_ws_connect_guard.h`) and approval card safety (card ID/version/deadline binding, stale-card rejection, dual-button default-deny, double-press protection).
  - Updated Web Flasher manifests and `scripts/fetch_release_assets.sh` default tag to `v0.4.0`.
- **Docs & Visuals**:
  - Added [ADR-0007](docs/adr/ADR-0007-skydive-mac-native-adapter.md), bilingual [Skydive for Mac Setup Guide](docs/guides/en/skydive-mac-setup.md) ([中文](docs/guides/skydive-mac-setup.md)), `docs/assets/skydive-bridge.png`, `docs/assets/edge-bridge-modes.png`, and this `CHANGELOG.md`.

---

### 中文更新说明

- **Skydive for Mac 纯自主原生适配器（`adapters/skydive-mac`，可选 `companion-sdk`，Apache-2.0）**：不依赖外部 CLI 工具，默认不自动加载；内置零第三方依赖的 macOS Swift 桥接核（`native/macos/`，支持代码签名与版本择优、`--version`、`--self-check`）。
- **三种开源部署模式与 Mac 端常驻代理 `relay.py`**：支持云端常驻反向加密长连（`reverse_ws`，无需公网 IP/入站端口）、本机原生直连（`stdio`，严格零凭据）、本机 Docker 桥接（`unix_socket`，严格零凭据）；核心包零网络依赖（`websockets>=14.0` 归入可选 `[relay]`），提供 `--token-file`、`--disable-voice`、`--disable-tasks`、`--once` 心跳测试与 `launchd` 示例模板，支持多台 Mac 独立 `bot_id` 隔离。
- **通用边缘反向加密桥接网关（`WS /ws/edge/v1/{bot_id}`）**：品牌中立 `EdgeBridgeRegistry`，支持 `botbod-edge.v1` 子协议、SHA-256 常数时间 Bearer 校验、拒绝查询参数传令牌、4 MiB 单帧上限、心跳、单活替换（`4001`）、令牌轮转（`4003`）与审计脱敏。
- **通用语音路由与伴随监听态同步**：支持单轮点名、持久切换、空载唤醒（`session_wake`）、定向停止、退回默认与显式取消在途回合；复用冻结 `turn.ack` 协议同步监听态并在断连时自动复位 `idle`。
- **中枢阶段 1～4 演进与控制台更新**：新增 SQLite 持久化层、投递回执、伴侣身份、异步任务与交接、自动化规则、长期记忆、多智能体协作、演进接口与播控模块；同步更新 React 主控制台（含 `CompanionPage`）与 `console-dist/` 构建产物。
- **ESP32-S3 固件与刷机台刷新**：新增点按持续监听双工语音会话、独立关麦开关、WebSocket 连接防护与审批卡片编号/版本/有效期强校验（同批双键默认拒绝）。
- **文档与配图**：新增 [ADR-0007](docs/adr/ADR-0007-skydive-mac-native-adapter.md)、中英双语 [Skydive 部署指南](docs/guides/skydive-mac-setup.md) 及 2 张架构与部署模式配图。

---

## [v0.3.2] — 2026-12-12
- Full-stack multilingual architecture (`English` / `简体中文` / `日本語`), English edition docs & MCP contracts, `check_i18n.py --strict-full` CI gate, and 22 px high-contrast reply bubbles with 44% mini-avatar framing.

## [v0.3.1] — 2026-12-11
- Zero-tunnel `gemini-direct` provider, stutter-free audio ring buffer, envelope-synced 9-emotion director, and OpenAI Dots MCP 2.0 setup guide.

## [v0.3.0] — 2026-12-10
- 60 FPS wireless full-body live wardrobe, AI Outfit Studio, 6 procedural ambient particles, and auto-dress rules.

## [v0.2.0] — 2026-12-10
- Round AMOLED architecture (Waveshare ESP32-S3-Touch-AMOLED-1.75C) & 1-click Chrome Web Flasher.

## [v0.1.0] — 2026-12-10
- Initial open-source release with `BBP-Lite/1.0`, `BBP-BLE/1.0`, `Adapter-ABI/1.0`, and `MCP-Physical/1.0`.
