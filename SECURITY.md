# Security Policy

BotBod is built around **Physical Sovereignty**: your personal AI hardware should remain strictly under your control, running against your self-hosted Hub with physical button approval for sensitive actions.

## Security Architecture Highlights

- **Self-Hosted Control Plane**: No mandatory third-party cloud telemetry or hardcoded external control servers.
- **Autonomous Token Separation**: Provisioning bootstrap (`bbsdk_`), device access (`bbdt_`), and atomic single-use refresh (`bbrt_`) tokens are scoped and rotated independently.
- **BLE Session Cryptography (`BBP-BLE/1.0`)**: Mutual device attestation via `HKDF-SHA256 + HMAC-SHA256` and payload sealing via `AES-256-GCM` with monotonic nonces.
- **NVS Flash Protection**: Web Serial flashing strictly validates partition offsets and refuses any manifest that overlaps device NVS pairing/Wi-Fi storage.
- **Physical Approval Fail-Closed**: Pending high-risk agent tool approvals fail closed on timeout or hardware reset.

See [`docs/architecture/security-model.md`](docs/architecture/security-model.md) for the complete threat model.

## Reporting a Vulnerability

Please **do not** report security vulnerabilities through public GitHub issues.

Instead, use **GitHub Private Vulnerability Reporting** under the **Security** tab of this repository (`https://github.com/kellyvv/BotBod/security/advisories/new`).

Please include:
- Affected component (`hub`, `adapters`, `firmware/botbod-esp32`, `firmware/botbod-sf32`, `firmware/botbod-zephyr`, `companion`, or `web`).
- Clear reproduction steps or proof-of-concept.
- Potential impact and any suggested remediation.

We aim to acknowledge reports within 72 hours and coordinate a fix before public disclosure.
