# Northbound Cloud Agent Adapter Development Guide

> Language: **English** | [简体中文](../adapter-development.md)

## 1. Architectural Boundaries & Directory Layout

Every northbound cloud AI agent and local companion integration lives as an isolated plugin package under `adapters/<bot-id>/`. Contributors extending BotBod with a new agent must follow three core boundaries:

- **Never Modify Hub Core**: Do not add vendor-specific branches inside `hub/src/botbod_hub/core/` or the southbound gateway `hub/src/botbod_hub/gateways/bbp_lite/` to work around a specific cloud provider API.
- **Decouple Inbound & Outbound Channels**: Adapters handle inbound wakeups and turn dispatch; whenever a cloud agent needs to control physical hardware (speech playback, display cards, physical approvals, camera/sensors), direct it to mount the Hub's standard Remote Physical MCP server (`MCP-Physical/1.0`).
- **Zero Compliance Violations**: Never sniff traffic or reverse-engineer closed clients without public APIs. Zero-exemption repository scanning strictly forbids hardcoded personal tokens or proprietary control-plane domains in any plugin.

Standard plugin skeleton:

```text
adapters/<bot-id>/
├── pyproject.toml           # Independent plugin dependencies & package metadata
├── manifest.json            # Capability manifest validated against Adapter-ABI/1.0
├── README.md                # Setup instructions, credential acquisition & limitations
├── src/botbod_adapter_<name>/
│   ├── __init__.py
│   └── adapter.py           # Core implementation subclassing adapters/_sdk/
└── tests/
    └── test_adapter.py      # Fully offline simulated unit tests
```

## 2. Plugin Manifest & Standard Async Interface

### 2.1 Plugin Manifest (`manifest.json`)

Every adapter root directory must include a `manifest.json` that validates against `spec/adapter-abi/v1/manifest.schema.json`. Required fields include:

- `id`: Lowercase hyphen-delimited unique identifier (for example `grok-bot`, `local-companion`);
- `display_name`: Human-readable name displayed on hardware screens and the Web Console;
- `version`: Independent semantic version of the plugin;
- `maturity`: Maturity tier—must be one of `native`, `companion-sdk`, `bridge-hybrid`, or `experimental`;
- `compatible_hub`: Compatible BotBod Hub version range (for example `>=0.1.0,<0.2.0`);
- `capabilities`: Boolean capability flags covering `async_task`, `realtime_voice`, `outbound_mcp`, and `approval_native`.

### 2.2 Implementing the Six `BotAdapter` Async Methods

Subclass the `BotAdapter` abstract base class from `adapters/_sdk/`, implement all six standardized methods, and map errors to the standard exception codes defined by `Adapter-ABI/1.0`:

1. `async def health_check() -> HealthStatus`: Verify local configuration, signing keys, or local socket reachability without leaking raw secret values.
2. `async def dispatch_turn(turn_ctx: TurnContext) -> DispatchAck`: Accept gateway-normalized text, speech transcripts, or media references and dispatch a new turn to the cloud agent or local companion.
3. `async def cancel_task(task_id: str) -> None`: Notify the remote agent or local process to abort an in-flight background task.
4. `async def submit_approval(approval_id: str, decision: ApprovalDecision) -> None`: Deliver physical button approval decisions to agents that expect synchronous inbound approval callbacks.
5. `async def subscribe_events(sink: EventSink) -> None`: Continuously listen to progress updates, summary cards, or final replies from the cloud or local daemon and publish them to the Hub event bus.
6. `async def open_voice_stream(session: VoiceSession) -> VoiceStreamHandle`: Establish a full-duplex real-time audio bridge for agents declaring `realtime_voice: true`.

## 3. Four Reference Adapter Patterns

Choose the in-repo reference template that best matches the openness of your target agent or companion service:

| Pattern | In-Repo Reference | Best Fit | Key Implementation Details |
|---|---|---|---|
| **Pattern 1: Standard Webhooks + Remote MCP Loop** | `adapters/grok-bot/` | Cloud agent natively supports webhook triggers and remote MCP connectors | Reuse the `_sdk` Standard Webhooks HMAC-SHA256 signer and replay-window validator; delegate outbound hardware control to Hub `mcp_server` |
| **Pattern 2: Brand-Neutral Local Companion Socket Bridge** | `adapters/local-companion/` | User-hosted local companion daemon speaking line-delimited NDJSON | Package `botbod-adapter-local-companion`, ID `local-companion`, communicating over `BOTBOD_LOCAL_COMPANION_SOCKET_PATH` (default `/run/botbod-companion/companion.sock`) via stdlib `asyncio` Unix domain sockets; physically zero outbound internet links, zero default credentials, actively blocks non-`unix://` URLs and sensitive token fields |
| **Pattern 3: Collaboration-Channel Bridge + Swappable Transport** | `adapters/openai-dots/`, `adapters/bytedance-xiaodou/` | Agent lacks a standalone personal chat API today but officially operates in Slack, Feishu, or DingTalk | Abstract transport behind an interface (such as `DotsTransport`, `XiaodouTransport`) for zero-migration upgrades when native APIs or connectors launch |
| **Pattern 4: Full-Duplex Real-Time Voice Fast Path** | `adapters/coze/` | Cloud agent natively provides low-latency bidirectional voice streaming and workflow calls | Implement `open_voice_stream()` bidirectional audio frame forwarding and `voice.session` barge-in passthrough |

## 4. Secret Redaction, Offline Testing & CI Integration

1. **Strict Secret Redaction**: Never log `Authorization` headers, raw signing secrets, or personal service tokens; if diagnostic tracing is needed, log only byte length and SHA-256 fingerprint prefixes.
2. **Offline Simulated Unit Tests**: Every adapter must ship `pytest` unit tests that require zero live internet accounts, covering signature verification, normal turn dispatch, timeout/rate-limit error code mapping, approval callbacks, and reconnect recovery.
3. **Automated CI Gating**: Once added, `.github/workflows/adapters.yml` automatically discovers `adapters/*/manifest.json` and its test suite, validates the manifest schema, and runs all unit tests, while `.github/workflows/compliance.yml` enforces all five zero-exemption compliance rules repo-wide.
