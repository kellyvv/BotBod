"""与蓝牙后端完全解耦的 Link v5 GATT 配对消息状态机（全离线可测试）。"""

from __future__ import annotations

import inspect
import json
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..config import DEFAULT_API_URL_V2, DEFAULT_NOISE_HOST, is_loopback_host
from ..credential_store import (
    StoredCredentials,
    atomic_write_json_0600,
    compute_refresh_fingerprint,
)
from ..errors import MusePairingError
from .ble_framing import BleFramingAssembler, ble_chunk_payload
from .crypto import LinkV5PairingCrypto

SERVICE_UUID = "7fdd3d1c-38ea-46cf-8b46-314ecf5f240c"
RX_UUID = "4d593029-28a2-4a6e-a1f0-3c2d5e8f9b01"
TX_UUID = "d75dc4ca-7b2b-4e9c-8f0a-1d2e3f4a5b6c"
CCCD_UUID = "00002902-0000-1000-8000-00805f9b34fb"

_UNENCRYPTED_BLOCKED_ACTIONS = frozenset(
    {
        "wifi_scan",
        "provision",
        "provision_v2",
        "set_wifi",
        "set_auth",
        "ota",
        "device.ota",
        "unpair",
    }
)


@dataclass(frozen=True, slots=True)
class LinkV5DeviceIdentity:
    """宿主机配对用的随机 LAA 逻辑身份。"""

    mac: str
    node_id: str
    device_id: str
    ble_name: str

    @classmethod
    def generate(cls) -> LinkV5DeviceIdentity:
        raw = bytearray(secrets.token_bytes(6))
        # 设置 LAA 本地管理位、清零多播位
        raw[0] = (raw[0] | 0x02) & 0xFE
        mac = ":".join(f"{b:02x}" for b in raw)
        suffix = "".join(f"{b:02x}" for b in raw[3:])
        return cls(
            mac=mac,
            node_id=f"homelink-{suffix}",
            device_id=f"hatch-link:{mac}",
            ble_name=f"MuseGadget{suffix.upper()}",
        )


def _is_first_party_api(url: str, *, allow_loopback: bool = False) -> bool:
    try:
        parsed = urlsplit(url.strip())
        port = parsed.port
    except ValueError:
        return False
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        return False
    host = parsed.hostname.lower().rstrip(".")
    if allow_loopback and is_loopback_host(host) and parsed.scheme in {"http", "https"}:
        return True
    return (
        parsed.scheme == "https"
        and port in (None, 443)
        and parsed.path in {"", "/"}
        and host == "api.muse.ai"
    )


def _is_first_party_noise(host_val: str, *, allow_loopback: bool = False) -> bool:
    cleaned = host_val.strip()
    if not cleaned:
        return False
    has_scheme = "://" in cleaned
    try:
        probe = urlsplit(cleaned if has_scheme else f"wss://{cleaned}")
        port = probe.port
    except ValueError:
        return False
    if (
        not probe.hostname
        or probe.username is not None
        or probe.password is not None
        or probe.query
        or probe.fragment
        or probe.path not in {"", "/"}
    ):
        return False
    if has_scheme and probe.scheme not in {"wss", "ws"}:
        return False
    hostname = probe.hostname.lower().rstrip(".")
    if allow_loopback and is_loopback_host(hostname):
        return True
    return probe.scheme == "wss" and port in (None, 443) and hostname == "hatch.metaaivm.com"


async def default_verify_credentials_online(creds: StoredCredentials) -> bool:
    """向 /fetch_vms 核验刚配对下发的访问令牌真实有效且存在可用实例。"""
    url = f"{creds.api_url_v2.rstrip('/')}/fetch_vms"
    headers = {
        "Authorization": f"Bearer {creds.access_token}",
        "X-API-Version": "1.0.0",
    }
    try:
        async with httpx.AsyncClient(
            timeout=15.0,
            follow_redirects=False,
            trust_env=not is_loopback_host(urlsplit(url).hostname),
        ) as client:
            resp = await client.get(url, headers=headers)
            if not (200 <= resp.status_code < 300):
                return False
            data = resp.json()
            vm_list = data.get("vm_list") if isinstance(data, dict) else None
            return isinstance(vm_list, list) and len(vm_list) > 0
    except Exception:  # noqa: BLE001
        return False


class LinkV5PairingServerProtocol:
    """平台无关的 Link v5 BLE GATT 状态机：喂入 RX 分包，产出待发送 TX 分包列表。"""

    def __init__(
        self,
        *,
        identity: LinkV5DeviceIdentity,
        output_path: Path,
        require_press: bool = False,
        mtu: int = 185,
        verifier: Callable[[StoredCredentials], Awaitable[bool] | bool] | None = None,
        allow_loopback_endpoints: bool = False,
        crypto: LinkV5PairingCrypto | None = None,
    ) -> None:
        self.identity = identity
        self.output_path = output_path
        self.mtu = max(23, min(mtu, 517))
        self._verifier = verifier or default_verify_credentials_online
        self._allow_loopback = allow_loopback_endpoints
        self._assembler = BleFramingAssembler()
        self.crypto = crypto or LinkV5PairingCrypto(
            identity.device_id,
            identity.node_id,
            identity.mac,
            require_press=require_press,
        )
        self.provisioned_credentials: StoredCredentials | None = None
        self.completed = False
        self.last_status = ""

    def set_mtu(self, mtu: int) -> None:
        self.mtu = max(23, min(mtu, 517))

    def _chunk_json(self, obj: dict[str, Any]) -> list[bytes]:
        raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return ble_chunk_payload(raw, self.mtu)

    def _chunk_plain(self, text: str) -> list[bytes]:
        self.last_status = text[:31]
        return ble_chunk_payload(text.encode("utf-8"), self.mtu)

    def _chunk_encrypted(self, obj: dict[str, Any]) -> list[bytes]:
        sealed = self.crypto.encrypt(obj)
        if sealed is None:
            return []
        self.last_status = "encrypted_status"
        return self._chunk_json(sealed)

    def _chunk_encrypted_status(self, status: str) -> list[bytes]:
        return self._chunk_encrypted({"type": "status", "status": status})

    def confirm_local_press(self) -> list[bytes]:
        """confirm_press 策略下确认本地按键动作，返回待通知 TX 分片。"""
        if not self.crypto.confirm_press():
            return []
        return self._chunk_encrypted_status("pairing_confirmed")

    async def handle_rx_packet(self, packet: bytes) -> list[bytes]:
        """喂入一包 RX 写入字节，返回需要通过 TX Notify 发给手机的分包列表。"""
        full = self._assembler.feed(packet)
        if full is None:
            return []
        try:
            command = json.loads(full.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self._chunk_plain("error_invalid_command")
        if not isinstance(command, dict):
            return self._chunk_plain("error_invalid_command")

        action = str(command.get("action") or "")
        if action == "get_device_info":
            return self._chunk_json(
                {
                    "type": "device_info",
                    "node_id": self.identity.node_id,
                    "device_id": self.identity.device_id,
                    "mac": self.identity.mac,
                    "model": "hatch_link",
                    "version": "1.0.0",
                    "build_sha": "",
                    "network_ready": True,
                    "pairing_protocol": 5,
                    "pairing_auth": "none",
                    "pairing_auth_epoch": 0,
                    "pairing_policy": self.crypto.policy,
                }
            )

        if action == "pairing_client_hello":
            try:
                ready = self.crypto.hello(command)
            except MusePairingError:
                return self._chunk_plain("error_pairing_invalid_hello")
            return self._chunk_json(ready)

        if action == "pairing_encrypted":
            try:
                inner = self.crypto.decrypt(command)
            except MusePairingError:
                return self._chunk_plain("error_pairing_decrypt")
            return await self._handle_encrypted(inner)

        if action in _UNENCRYPTED_BLOCKED_ACTIONS:
            return self._chunk_plain("error_encryption_required")

        if not self.crypto.confirmed:
            return self._chunk_plain("error_unknown_action")
        return []

    async def _handle_encrypted(self, command: dict[str, Any]) -> list[bytes]:
        action = str(command.get("action") or "")
        if not self.crypto.confirmed and action != "pairing_client_finished":
            self.crypto.reset()
            return self._chunk_plain("error_pairing_decrypt")

        if action == "pairing_client_finished":
            if not self.crypto.confirm(command):
                return self._chunk_plain("error_pairing_decrypt")
            if self.crypto.confirmed:
                return self._chunk_encrypted_status("pairing_confirmed")
            return self._chunk_encrypted_status("confirm_required")

        if action == "wifi_scan":
            return self._chunk_encrypted(
                {
                    "type": "wifi_scan_result",
                    "networks": [{"ssid": "Current connection", "rssi": -30, "auth": "open"}],
                }
            )

        if action == "provision_v2":
            return await self._handle_provision_v2(command)

        return self._chunk_encrypted_status("error_unknown_action")

    async def _handle_provision_v2(self, command: dict[str, Any]) -> list[bytes]:
        token_type = str(command.get("token_type") or "")
        access = str(command.get("access_token") or "").strip()
        refresh = str(command.get("refresh_token") or "").strip()
        api_url = (str(command.get("api_url_v2") or "").strip() or DEFAULT_API_URL_V2).rstrip("/")
        noise_host = str(command.get("noise_host") or "").strip() or DEFAULT_NOISE_HOST

        if (
            token_type != "device"
            or not access
            or not refresh
            or not _is_first_party_api(api_url, allow_loopback=self._allow_loopback)
            or not _is_first_party_noise(noise_host, allow_loopback=self._allow_loopback)
        ):
            return self._chunk_encrypted_status("error_missing_credentials")

        self.crypto.extend()
        out_packets: list[bytes] = []
        out_packets.extend(self._chunk_encrypted_status("wifi_connecting"))
        out_packets.extend(self._chunk_encrypted_status("wifi_connected"))

        fp = compute_refresh_fingerprint(refresh)
        creds = StoredCredentials(
            node_id=self.identity.node_id,
            device_id=self.identity.device_id,
            access_token=access,
            refresh_token=refresh,
            api_url_v2=api_url,
            noise_host=noise_host,
            generation=1,
            seed_fingerprint=fp,
            known_refresh_fingerprints=[fp] if fp else [],
            rotated_at_ms=int(time.time() * 1000),
        )

        ver_res = self._verifier(creds)
        valid = bool(await ver_res if inspect.isawaitable(ver_res) else ver_res)
        if not valid:
            out_packets.extend(self._chunk_encrypted_status("auth_failed"))
            return out_packets

        try:
            atomic_write_json_0600(self.output_path, creds.to_disk_dict())
        except OSError:
            out_packets.extend(self._chunk_encrypted_status("error_storage"))
            return out_packets

        self.provisioned_credentials = creds
        self.completed = True
        out_packets.extend(self._chunk_encrypted_status("auth_ok"))
        return out_packets


__all__ = [
    "CCCD_UUID",
    "RX_UUID",
    "SERVICE_UUID",
    "TX_UUID",
    "LinkV5DeviceIdentity",
    "LinkV5PairingServerProtocol",
    "default_verify_credentials_online",
]
