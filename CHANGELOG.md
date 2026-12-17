# Changelog / 更新日志

All notable changes to **BotBod** are documented in this file.
本项目遵循 [ADR-0004 四轨版本体系](docs/adr/ADR-0004-four-track-versioning.md) 与语义化版本约定。

---

## [v0.4.4] — 2026-12-17

### English Summary

Follow-up security hardening patch closing edge cases discovered during independent review of `v0.4.3` (zero firmware/avatar binary changes; preserves `v0.4.1`/`v0.4.2`/`v0.4.3` tags and carries forward the exact 20 verified release assets unchanged).

- **Harden OAuth state loading, eviction, and authorization endpoints (`hub/src/botbod_hub/mcp_server/oauth_server.py`)**:
  - **Reject non-string `scope` values**: `_normalize_granted_scope` now rejects any non-`str` input (such as lists or dicts) instead of coercing via `str()`, preventing whitespace splitting of serialized containers from injecting supported scopes during persistence load, authorization-code creation/exchange, token minting, refresh, or eviction.
  - **Prevent duplicate plaintext/hash revival & plaintext residue**: `_load_persisted_state` loads canonical keys (`64-hex` SHA-256 and `revoked_*`) first, discards legacy plaintext keys whose digest matches any canonical or revoked key (even if expired), enforces `revoked_<sha256>` precedence over an unrevoked `<sha256>` twin, rewrites legacy plaintext revoked keys to `revoked_<sha256>` on disk, and deduplicates conflicting `refresh_token_hash` entries.
  - **Crash-safe timestamp & strict refresh-hash validation**: Added `_safe_timestamp_int` / `_safe_timestamp_float` (rejecting `bool`, `NaN`, and `Infinity`/`OverflowError`) and `_valid_refresh_hash` (strict 64-char lowercase hex) across persistence loading, `_evict_inactive_client_locked`, `_mint_token_pair_locked`, and `refresh_token` exchange; also catches `UnicodeDecodeError` and persists cleanup when only `clients` contains malformed entries.
  - **Prevent zombie empty-scope tokens from evicting active tokens**: At `_MAX_ISSUED_TOKENS` capacity, `_mint_token_pair_locked` evicts expired/revoked records without valid refresh hashes first, then invalid/empty-scope zombie records before touching live tokens.
  - **Enforce `POST /oauth/authorize` scope & PKCE `S256` symmetry**: Default full-scope fallback is now restricted strictly to `GET /oauth/authorize` when `scope` is omitted (`"scope" not in query_params`); explicit empty/whitespace `GET` `scope`, empty/omitted `POST` `scope`, and `POST` requests with `code_challenge_method != "S256"` or `len(code_challenge) < 32` are rejected with standard redirects.
- **Refine `edge_offline` token boundary matching (`hub/src/botbod_hub/core/hub_core.py`)**: Replaced Unicode `\bedge_offline\b` with ASCII-aware boundary regex `(?<![A-Za-z0-9_-])edge_offline(?![A-Za-z0-9_-])` so hyphenated negative tokens (`non-edge_offline`, `edge_offline-ignored`) are not misclassified as offline while CJK-adjacent tokens (`边缘代理edge_offline`, `edge_offline提示`) and direct `edge_offline` error codes still trigger rollback.
- **Regression tests & release script**: Added comprehensive regression tests covering all above cases in `hub/tests/core/test_audit_p1_p2_security_regressions.py` and updated the default release tag in `scripts/fetch_release_assets.sh` to `v0.4.4`.

### 中文更新说明

针对 `v0.4.3` 独立复核中发现的边界缺陷发布的补充安全加固补丁（固件与角色形象二进制资产零改动，保留 `v0.4.1`/`v0.4.2`/`v0.4.3` 标签并原样沿用全部 20 个已校验发布资产）：

- **加固 OAuth 持久化加载、淘汰策略与授权端点（`hub/src/botbod_hub/mcp_server/oauth_server.py`）**：
  - **拒绝非字符串 `scope` 类型混淆**：`_normalize_granted_scope` 严格拒绝非字符串输入（如列表、字典），不再通过 `str()` 强转后按空白拆分，杜绝序列化容器片段在冷启动加载、授权码签发/换证、发证、刷新或淘汰时注入合法权限。
  - **杜绝重复明文/摘要键复活与明文残留**：`_load_persisted_state` 优先加载规范键（64 位小写摘要与 `revoked_*`），丢弃与任何规范/已撤销键摘要碰撞的陈旧明文键（即便规范键已过期），确保 `revoked_<摘要>` 优先于同摘要未撤销副本，将历史明文已撤销键改写为 `revoked_<摘要>` 落盘消除明文残留，并对重复 `refresh_token_hash` 去重。
  - **时间戳防崩溃与刷新令牌摘要强校验**：在加载、`_evict_inactive_client_locked`、`_mint_token_pair_locked` 与刷新分支统一引入 `_safe_timestamp_int` / `_safe_timestamp_float`（拒绝布尔值、`NaN` 与 `Infinity` 避免 `OverflowError` 崩溃）及 `_valid_refresh_hash`（仅接受 64 位小写十六进制）；补充捕获 `UnicodeDecodeError`，并在仅 `clients` 含非法条目时也触发落盘清理。
  - **防止空权限僵尸令牌挤掉活跃令牌**：`_mint_token_pair_locked` 在达到 `_MAX_ISSUED_TOKENS` 上限时，先清理已过期/无有效刷新摘要的撤销记录，再清理空/无效 `scope` 僵尸记录，避免误驱逐合法活跃令牌。
  - **收紧 `/oauth/authorize` 权限回退与 PKCE 校验**：默认全量权限回退严格限定为 `GET /oauth/authorize` 省略 `scope` 参数时；`GET` 显式空串/纯空白 `scope`、`POST` 空串/省略 `scope`，以及 `POST` 携带非 `S256` 或长度不足 32 的 `code_challenge` 均按标准重定向拒绝。
- **修正 `edge_offline` 词边界正则（`hub/src/botbod_hub/core/hub_core.py`）**：将 Unicode `\bedge_offline\b` 替换为 `(?<![A-Za-z0-9_-])edge_offline(?![A-Za-z0-9_-])`，避免 `non-edge_offline`、`edge_offline-ignored` 被误判为离线，同时确保紧贴中文的 `边缘代理edge_offline`、`edge_offline提示` 及 `edge_offline` 错误码正常识别回滚。
- **回归测试与发布脚本**：在 `hub/tests/core/test_audit_p1_p2_security_regressions.py` 补充上述全量边界回归测试，并将 `scripts/fetch_release_assets.sh` 默认标签更新为 `v0.4.4`。

---

## [v0.4.3] — 2026-12-17

### English Summary

Targeted security, reliability, and CI-stability patch resolving the remaining verified defects from `v0.4.2` (zero firmware/avatar binary changes; preserves `v0.4.1`/`v0.4.2` tags and carries forward the exact 20 verified release assets unchanged).

- **Prevent OAuth scope escalation across repeated cold starts (`hub/src/botbod_hub/mcp_server/oauth_server.py`)**:
  - Changed `_normalize_granted_scope` to fail closed by default (`allow_default=False`), reserving default full-scope fallback exclusively for initial authorization requests (`/oauth/authorize`) where the client omits `scope`.
  - `_load_persisted_state` no longer falls back to `_FULL_SCOPE_STR` when a persisted token's `scope` is empty, whitespace-only, or missing (eliminating the two-cold-start privilege escalation where `"unknown:only"` persisted as `""` on restart 1 and was re-registered with all 7 scopes on restart 2). Invalid-scope entries without a usable refresh token are dropped; entries retaining a usable refresh token have their access token revoked (`access_token_revoked=True`, `expires_at=0`, `scope=""`) so refreshes continue to fail with `400 invalid_scope` and never register in the verifier.
  - Enforced non-empty supported scopes in `create_authorization_code`, `_mint_token_pair_locked` (raising `ValueError` instead of issuing/persisting empty/invalid scopes), and `exchange_token` (`authorization_code` grant returns `400 invalid_scope`).
  - Tightened `_evict_inactive_client_locked` and `_mint_token_pair_locked` expiration cleanup so revoked access tokens with `refresh_expires_at <= now` and invalid/empty-scope records no longer shield an inactive `client_id` from eviction; also zeroes stale `refresh_expires_at` when `refresh_token_hash` is absent on load and aligns `refresh_token` expiry boundary to `<= now`.
- **Tighten edge-offline detection on `task_error` (`hub/src/botbod_hub/core/hub_core.py`)**: Removed the overly broad bare substring match `"边缘代理" in err_msg` from `is_edge_offline`. Only `BRIDGE_DISCONNECTED` (or `UPSTREAM_UNAVAILABLE` / empty code carrying word-bounded `edge_offline` or explicit disconnected phrases) triggers rollback and offline TTS hints, preventing non-offline permission/capability/timeout errors from `relay.py` and `transport.py` from being misclassified as offline.
- **Deflake Grok approval callback E2E test (`tests/e2e/suites/test_f22_to_f27_adapters.py`)**: Replaced the fixed `0.2s` sleep in `test_tc_f23_l1_03_grok_approval_decision_callback` with bounded polling (`5.0s` timeout, `0.05s` interval) since `submit_approval_decision` resolves `approval_gate` before asynchronously posting the signed adapter webhook callback.
- **Formatting & release script (`edge_bridge.py`, `console/router.py`, `oauth_server.py`, `test_f22_to_f27_adapters.py`, `scripts/fetch_release_assets.sh`)**: Aligned formatting with `ruff format` on touched and previously unformatted files, added regression tests for OAuth double cold starts/eviction and non-offline edge error messages, and bumped the default release tag in `scripts/fetch_release_assets.sh` to `v0.4.3`.

### 中文更新说明

针对 `v0.4.2` 独立复核阶段实锤的剩余缺陷发布的精准安全、可靠性与持续集成稳定性补丁（固件与角色形象二进制资产零改动，保留 `v0.4.1`/`v0.4.2` 标签并原样沿用全部 20 个已校验发布资产）：

- **修复 OAuth 持久化空/无效权限二次冷启动提权（`hub/src/botbod_hub/mcp_server/oauth_server.py`）**：
  - 将 `_normalize_granted_scope` 改为默认故障闭锁（`allow_default=False`），仅在客户端初次发起 `/oauth/authorize` 授权请求且省略 `scope` 时显式回退全量权限。
  - `_load_persisted_state` 在遇到空串、纯空白或缺失 `scope` 的持久化记录时不再回退 `_FULL_SCOPE_STR`，彻底消除 `unknown:only` 首次重启写盘为 `""`、二次重启被注册为全部 7 项权限的提权缺陷；无有效刷新令牌的无效权限记录直接丢弃，保留有效刷新令牌的记录强制撤销访问令牌（`access_token_revoked=True`、`expires_at=0`、`scope=""`），既不注册验签器又保持刷新返回 `400 invalid_scope`。
  - 加固 `create_authorization_code`、`_mint_token_pair_locked`（拒绝空/无效 `scope` 并抛出 `ValueError`）与 `exchange_token` 的 `authorization_code` 分支（空/无效 `scope` 返回 `400 invalid_scope`），杜绝空/无效权限被签发或落盘；同时在口令错误重渲染授权页时回填收敛后的合法 `scope`。
  - 收紧 `_evict_inactive_client_locked` 与 `_mint_token_pair_locked` 的过期清理逻辑，已撤销 `access_token` 且 `refresh_expires_at <= now` 或显式空/无效 `scope` 的记录不再保护 `client_id`；加载时若缺失 `refresh_token_hash` 自动归零 `refresh_expires_at`，并将 `refresh_token` 到期边界统一为 `<= now`。
- **收紧 `task_error` 边缘离线判定（`hub/src/botbod_hub/core/hub_core.py`）**：移除 `is_edge_offline` 中过宽的裸子串 `"边缘代理" in err_msg`，仅在 `BRIDGE_DISCONNECTED` 或 `UPSTREAM_UNAVAILABLE`/空错误码携带词边界 `edge_offline` 及明确断连/未连接短语时判定为离线，避免 `relay.py` 权限拒绝、能力禁用与超时等非离线报错被误判触发回滚与误播报。
- **消除 Grok 审批回调端到端测试竞态（`tests/e2e/suites/test_f22_to_f27_adapters.py`）**：将 `test_tc_f23_l1_03_grok_approval_decision_callback` 中固定 `0.2s` 休眠替换为有界轮询（超时 `5.0s`、步进 `0.05s`），消除服务端先唤醒 `ask_approval` 再异步派发回调引发的偶发失败。
- **格式对齐、回归测试与发布脚本**：使用 `ruff format` 对齐本轮触碰文件及前序遗留文件（`edge_bridge.py`、`console/router.py`、`oauth_server.py`、`test_f22_to_f27_adapters.py`），补充二次冷启动防提权、客户端淘汰与非离线报错负面回归测试，并将 `scripts/fetch_release_assets.sh` 默认标签更新为 `v0.4.3`。

---

## [v0.4.2] — 2026-12-17

### English Summary

Follow-up security and reliability patch addressing 13 concrete regressions and edge-case defects uncovered during adversarial post-fix verification of `v0.4.1` (zero firmware/avatar binary changes; carries forward the exact 20 verified release assets from `v0.4.1`).

- **Fail-closed PEM validation for `oauth_public_key` files (`app.py`)**: Rejects existing disk files lacking a `-----BEGIN ` header with `ConfigError` instead of falling back to an `HS256` symmetric secret.
- **64-hex opaque token verification (`mcp_server/auth.py`)**: Always hashes plaintext entries supplied via `opaque_tokens` / `BOTBOD_MCP_BEARER_TOKEN` with SHA-256 instead of misclassifying 64-char lowercase hex tokens (e.g., `openssl rand -hex 32`) as pre-hashed digests.
- **OAuth refresh-token ownership & scope hardening (`mcp_server/oauth_server.py`)**: Validates `client_id` ownership before popping/revoking an existing refresh token (preventing accidental destruction on mismatched `client_id`), skips registering persisted tokens whose normalized scope is empty, and rejects refreshing empty/unsupported historical scopes with `400 invalid_scope` instead of silently elevating back to full scope.
- **Edge bridge cross-loop & owner safety (`core/edge_bridge.py`, `adapters/skydive-mac/transport.py`)**: Captures `prev_loop` before overwriting `existing.loop` during rotation, unconditionally refreshes `slot.owner` (including clearing to `None`) and prevents stale owners from unregistering unowned/reassigned slots, dispatches cross-loop `unregister_channel` closes via `call_soon_threadsafe`, retains strong references to background tasks until completion, and ignores out-of-order older-generation disconnect callbacks in `ReverseWsHostTransport._on_state_change`.
- **Console auth lockout protection (`console/auth.py`)**: Prevents read-only `check_rate_limit` calls from evicting entries and prioritizes evicting unlocked IPs over actively locked IPs when reaching the 4096-entry cap in `record_login_failure`.
- **Cold-start event subscription dedup order (`mcp_server/events.py`)**: Deduplicates matching persisted subscriptions before applying per-principal and global quota caps (sorted by latest `expires_at_ms`), preventing old duplicate records from dropping the newest renewal.
- **Offline edge pre-check state & rollback history (`core/hub_core.py`, `console/router.py`)**: Clears stale `LISTENING` state on the previously active bot when offline pre-check rejects a voice switch, and clears `_last_voice_switch_prev` on explicit console/manual/default switches.
- **Skydive adapter, relay & Swift host fixes (`adapter.py`, `transport.py`, `relay.py`, `DesktopSession.swift`, `main.swift`)**: Forwards non-default local `stdio` target-config options via CLI flags to `botbod-skydive-host`; sends best-effort `stop` when `cancel_task` aborts an in-flight `start_voice` (without duplicate sends); adds `focus_verified` to `_PRE_SUBMIT_STAGES`; avoids overwriting a valid `close_code` with `None` in `relay.py`; lowers `postUnicodeText` chunk size from `32` to `20` UTF-16 units (matching macOS `CGEventKeyboardSetUnicodeString` safe limit); clears owned `"Task: "` probe drafts when posting `Return` fails; restores `previousFrontApp` in `startRunTask` error paths; detaches/shuts down failed non-stdio client socket writes in `TransportHub.send` to prevent half-frame corruption; uses lock-protected `signalImmediateCancel` and bounded iterative `drainPendingStops` in `HostController`; sets `O_CLOEXEC`/`FD_CLOEXEC` on Unix socket lock and listener descriptors.
- **Release script (`scripts/fetch_release_assets.sh`)**: Updates default release tag to `v0.4.2`.

### 中文更新说明

针对 `v0.4.1` 复核阶段实盘复现的 13 处边界与回归缺陷发布的补充安全与可靠性补丁（固件与角色形象二进制资产零改动，沿用 `v0.4.1` 全部 20 个已校验资产）：

- **公钥文件非 PEM 内容故障闭锁（`app.py`）**：磁盘公钥文件若存在但缺少 `-----BEGIN ` 头部，直接抛出 `ConfigError`，不再静默退化为 `HS256` 对称密钥。
- **64 位十六进制明文不透明令牌兼容（`mcp_server/auth.py`）**：`opaque_tokens` 与环境变量入参始终做 SHA-256 哈希，不再把 64 位小写十六进制明文令牌（如 `openssl rand -hex 32`）误判为已哈希摘要导致 401。
- **OAuth 刷新归属与权限收口（`mcp_server/oauth_server.py`）**：先核验 `client_id` 归属再消费/吊销旧刷新令牌（避免错传 `client_id` 误毁合法令牌）；冷启动跳过向验签器注册空权限令牌；刷新空/无效历史 `scope` 时返回 `400 invalid_scope`，不再静默提权回全量权限。
- **边缘桥接跨循环、属主与代次隔离（`core/edge_bridge.py`、`transport.py`）**：令牌轮转前先保存旧 `prev_loop`；无条件更新 `slot.owner`（含清空为 `None`）且禁止旧属主误注销已易主槽位；`unregister_channel` 跨循环改为 `call_soon_threadsafe`；为后台关闭/通知任务保留强引用防 GC；`ReverseWsHostTransport._on_state_change` 按 `generation` 过滤乱序到达的旧代次断连事件。
- **控制台防爆破锁定保护（`console/auth.py`）**：只读 `check_rate_limit` 不再驱逐条目；`record_login_failure` 触达 4096 上限时优先淘汰未锁定记录，避免大量单次失败 IP 挤出处于锁定态的攻击源。
- **事件订阅冷启动去重顺序（`mcp_server/events.py`）**：改为先按同键去重保留到期最晚记录，再按到期时间降序截断配额，避免重复旧记录挤掉最新续订。
- **离线预检状态与回滚记录清理（`core/hub_core.py`、`console/router.py`）**：离线边缘预检拒切时同步清理原活跃助手的 `LISTENING` 状态；控制台/手动/默认切换时清理 `_last_voice_switch_prev`。
- **桌面适配器、代理与 Swift 原生桥接核（`adapter.py`、`transport.py`、`relay.py`、`DesktopSession.swift`、`main.swift`）**：本地 `stdio` 模式透传非默认目标配置至原生桥接核命令行参数；`cancel_task` 中断进行中的 `start_voice` 时补发 `stop`（防重复）；`_PRE_SUBMIT_STAGES` 补齐 `focus_verified`；`relay.py` 不再用 `None` 覆写有效关闭码；`postUnicodeText` 分块上限由 `32` 收紧回 `20` 个 UTF-16 码元（对齐 macOS `CGEventKeyboardSetUnicodeString` 安全上限）；回车投递失败时清理自有探针草稿；`startRunTask` 异常路径恢复前台应用；`TransportHub.send` 套接字写失败立即解绑关写端防半帧串帧；`handleStop` 改用锁保护取消与有界迭代 `drainPendingStops`；Unix 套接字锁与监听描述符补充 `O_CLOEXEC`/`FD_CLOEXEC`。
- **资产拉取脚本（`scripts/fetch_release_assets.sh`）**：默认发布标签更新为 `v0.4.2`。

---

## [v0.4.1] — 2026-12-17

### English Summary

Security hardening, state-consistency, and reliability patch addressing all **11 high-severity (P1)** findings and associated **medium-severity (P2)** issues from the v0.4.0 full-chain audit.

#### Security Fixes (P1)
- **Authoritative binding consistency (`hub/src/botbod_hub/core/router.py`)**: Voice/session switches no longer silently overwrite `_authoritative_node_bindings` in memory without persisting to `console/state.json`. Only explicit console switches (`reason="console"`) update authoritative bindings; reconnecting devices converge deterministically back to the console-persisted binding.
- **Strict webhook egress allowlist & DNS rebinding protection (`hub/src/botbod_hub/mcp_server/events.py`)**: Non-empty `BOTBOD_MCP_EVENTS_ALLOWED_HOSTS` now strictly **rejects** unlisted public HTTPS hosts across validation, DNS resolution, and TCP connection. Public allowlist entries (such as `chatgpt.com` and `*.openai.com`) no longer exempt DNS rebinding / private-IP pinning checks. Also fixed `_is_bot_authorized_for_node` to fail closed when `allowed_bots_restricted=True` with an empty list.
- **OAuth 2.1 DCR rate limiting & active-client/CSRF eviction protection (`hub/src/botbod_hub/mcp_server/oauth_server.py`)**: Added sliding-window rate limits (per-IP and global) with `429` + `Retry-After` on `POST /oauth/register` and `GET /oauth/authorize`. Eviction at `_MAX_REGISTERED_CLIENTS` (256) skips clients holding active access tokens, refresh tokens, or authorization codes (returning `429 too_many_clients` if full). CSRF issuance isolates per-IP quotas and refuses to evict other IPs' pending admin CSRF tokens.
- **Fail-closed OAuth public key path loading (`hub/src/botbod_hub/app.py`, `hub/src/botbod_hub/mcp_server/auth.py`)**: Missing or unreadable path-like `oauth_public_key` values (containing `/`, `\`, leading `~`, or `.pem`/`.pub`/`.crt`/`.cer`/`.der`/`.key` suffixes) now raise `ConfigError` / `ValueError` instead of silently falling back to `HS256` symmetric secrets.
- **Minimal subprocess environment allowlist (`adapters/skydive-mac`)**: Both `StdioHostTransport` and `relay.py` now launch `botbod-skydive-host` with an explicit minimal environment allowlist (`PATH`, `HOME`, `USER`, `LOGNAME`, `TMPDIR`, `LANG`, `LC_ALL`, `LC_CTYPE`, `__CF_USER_TEXT_ENCODING`, `SHELL`) so Hub secrets are never inherited.
- **Immutable local code-signing target config (`Protocol.swift`, `main.swift`, `relay.py`, `config.py`)**: `host_bundle_id`, `skydive_bundle_id`, `team_identifier`, and `allow_unverified_host` are now locked at local process startup (via optional CLI flags or compiled defaults). `reverse_ws` omits them, `relay.py` strips defaults and rejects overrides, and `botbod-skydive-host` rejects conflicting downlink frames with `target_config_override_forbidden`.
- **Write-action policy & secret-prefix coverage (`policy.py`, `config.py`)**: Added missing Chinese write verbs (including `写入`, `修改`, `保存`, `创建`, `覆盖`, `执行`, `运行`, `回复`, `转发`, etc.) and English inflection-aware patterns (`writing`, `sending`, `deleted`, `paid`, `removed`, `submitted`, `restarting`, etc.). Tightened `sk[-_]` minimum length to 12 and added `AIza`, `ghp_`/`github_pat_`, `AKIA`/`ASIA`, `bbdt_`/`bbrt_`/`bbsdk_`/`bboc_`/`bb_ocs_`, `whsec_`, and Slack prefixes in both policy blocking and `redact_skydive_text`.
- **Hashed OAuth access tokens & strict scope enforcement (`oauth_server.py`, `auth.py`)**: Persists and indexes `access_token` strictly by SHA-256 hex digest (auto-migrating legacy plaintext keys on load) and verifies opaque tokens using constant-time `hmac.compare_digest`. Preserves narrowed granted `scope` consistently across storage, verifier registration, refresh rotation, and token responses, rejecting empty-intersection unknown scopes with `invalid_scope`. Retains `refresh_token_hash` across restarts when an `access_token` is expired or revoked so standard clients can refresh seamlessly without re-exposing the revoked token.
- **Adapter config `fail_fast` & `bot_id` preservation (`plugin_loader.py`, `hot_reload.py`, `adapter.py`)**: Preserves the original target `bot_id` on config validation failure instead of resetting to `skydive-mac`, and propagates `fail_fast=True` on explicit console/plugin loading paths.
- **Edge bridge concurrency & generation safety (`edge_bridge.py`)**: Eliminated `await` while holding `threading.RLock`, re-verified `token_digest` after `websocket.accept()`, introduced monotonic connection generations and slot `owner` checks, used `loop.call_soon_threadsafe` with close timeouts, and ensured old-generation `on_state_change(False)` notifications fire on rotation/replacement before new-generation `True`.
- **Swift Unix socket security & FD lifecycle (`main.swift`)**: Atomic `O_EXLOCK | O_NONBLOCK` lockfile mutual exclusion, `umask(0o177)` before `bind()`, `dev`/`inode` verification before unlinking on exit, and `detachClient` before `Darwin.close(clientFD)` to prevent FD-reuse races.

#### Reliability, Experience & Release Fixes (P2/P3)
- **Idempotent MCP event subscriptions (`events.py`)**: Deduplicates same `(principal_key, bot_id, event_name, arguments, url)` subscriptions on `events/subscribe` and cold-start load, eliminating periodic overlapping double-delivery windows when clients renew without `subscriptionId`.
- **Offline edge pre-check & error rollback (`hub_core.py`)**: Brand-neutral pre-check prevents switching into a registered-but-offline edge agent; `task_error` on `edge_offline` automatically rolls back to the prior voice-switched agent and speaks a brief TTS hint when enabled with a real TTS engine.
- **Cold-start timeout, readiness & Swift UX (`adapter.py`, `DesktopSession.swift`, `main.swift`, `ReplyChannel.swift`, `build.sh`)**: Raised `start_voice` outer timeout floor to `55s` with best-effort `stop` on timeout/cancellation; `health()` reports `ready=false` when embedded `Skydive.app` is missing; added `SO_SNDTIMEO`/`SO_NOSIGPIPE`, serialized `stop` during nested `RunLoop` transitions, cleared owned `"Task: "` probe drafts on failure/cancel, accelerated `postUnicodeText`, restored cursor/frontmost app focus, guarded `ReplyChannel.prepare` re-entry, capped reply text at `1 MiB`, and updated `build.sh` to use atomic `mv -f`.
- **Relay & hot-reload robustness (`relay.py`, `hot_reload.py`, `transport.py`, `adapter.py`)**: Unified `HTTP 403` / `1008` / `4003` 30s auth backoff, `ws.close_code` fallback on graceful close, heartbeat `pong` timeout, randomized `4001` jitter, per-reconnect `--token-file` reload, `UnicodeDecodeError` handling, `4003` rotation close prior to hot-reload unload, `CancelledError` cleanup for `_pending`, bounded history collections, `blocked` preferring `answer` over `fallback_reason`, pre-submit stage gating, and pure-punctuation rejection.
- **Logging, auth table & release pipeline (`app.py`, `console/auth.py`, `pages.yml`, `fetch_release_assets.sh`)**: Lowered `httpx`/`httpcore` loggers to `WARNING`; bounded `ConsoleAuthManager._failures` with TTL eviction; updated `pages.yml` (`--exclude-drafts --exclude-pre-releases`, strict mandatory `SHA256SUMS.txt` verification for all 14 required files, excluding wardrobe packs) and `fetch_release_assets.sh` (fail closed on missing checksum entries, `TMP_TAR` cleanup trap, updated default tag and help text).

#### Known Remaining Item
- **Firmware `turn.ack` companion listening state (P2-2)**: `botbod-esp32.bin` in `v0.4.1` intentionally reuses the `v0.4.0` prebuilt firmware (`3,880,448` bytes, internal firmware version `0.3.2`) to avoid shipping unverified binary drift before the next hardware flashing window. Parsing `turn.ack.state` and ignoring `companion-*` pseudo-turns in the audio stop gate are queued for the next dedicated `ESP-IDF v6.0.3` firmware release.

---

### 中文更新说明

面向 `v0.4.0` 全链路深度审核发现的**全部 11 项高危（P1）**与关联**中危（P2）**缺陷的安全加固、状态一致性与可靠性修复版本。

- **全部 11 项 P1 修复**：语音切角不再静默覆写内存权威绑定；`BOTBOD_MCP_EVENTS_ALLOWED_HOSTS` 非空时改为强制出站域名拒绝且公网白名单不豁免 DNS 重绑定检查，同时修复 `allowed_bots_restricted=True` 空列表放行；`OAuth` 动态注册与授权页新增应用层限流、禁止驱逐持有活跃令牌的合法客户端与跨 IP 管理员 CSRF 令牌；缺失公钥文件路径改为故障闭锁抛错，严禁退化为 `HS256` 对称密钥；`StdioHostTransport` 与 `relay.py` 使用最小环境变量白名单启动子进程；`Swift` 原生桥接核锁定本地签名校验与目标包标识，`reverse_ws` 不下发、`relay.py` 剥离/拒绝、`Swift` 端拒收冲突下行帧；写操作策略补齐「写入」「修改」「保存」「执行」「回复」「转发」等中文动词、英文词形变化与主流密钥前缀（并收紧 `sk[-_]` 阈值）；`OAuth` `access_token` 改为 SHA-256 摘要键落盘（自动迁移旧明文键）与常数时间校验，严格执行缩小后的 `scope`；适配器配置非法时保留原 `bot_id` 并在显式加载路径支持 `fail_fast=True`；`edge_bridge.py` 消除持锁 `await`、补齐 `accept()` 后令牌二次核验、递增代次、属主校验与跨线程关闭/断连通知；`Swift` Unix 套接字改用 `O_EXLOCK` 原子互斥、`umask(0o177)` 建权、退出校验 `dev/inode` 与先解绑后 `close`。
- **关联 P2/P3 修复**：事件订阅按同键幂等替换与冷启动去重（消除周期性并发双投）；离线边缘代理切换前预检与 `edge_offline` 错误自动回滚及 `TTS` 提示；`start_voice` 外层超时提升至至少 55 秒并超时/取消补发 `stop`；未发现内嵌 `Skydive.app` 时 `health()` 返回 `ready=false`；`Swift` 发送端超时、防重入、探针残留清理、回传上限 1 MiB 与原子替换编译；`relay.py` 统一 `403`/`1008`/`4003` 退避、心跳超时、抖动与重连重读令牌文件；热重载换令牌优先发 `4003`；`httpx`/`httpcore` 日志降级至 `WARNING`；`ConsoleAuthManager._failures` 增加 TTL 与容量上限；修复 `pages.yml` 与 `fetch_release_assets.sh` 校验与清理逻辑。
- **固件说明（P2-2）**：为避免在无真机烧录窗口下造成源码与二进制漂移，`v0.4.1` 沿用 `v0.4.0` 预编译固件 `botbod-esp32.bin`（内部版本 `0.3.2`）；固件端 `turn.ack` 伴随监听态渲染与 `companion-*` 伪回合停声门控补丁留待下一固件发布窗口统一用 `ESP-IDF v6.0.3` 全量重编与真机验收。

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
