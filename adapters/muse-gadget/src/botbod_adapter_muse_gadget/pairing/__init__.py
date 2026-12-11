"""Meta MUSE Link v5 宿主机一次性配对独立子包（不随主适配器运行期导入）。"""

from __future__ import annotations

from .ble_framing import BleFramingAssembler, ble_chunk_payload
from .crypto import LinkV5PairingCrypto, b64url_decode, b64url_encode
from .server_protocol import (
    CCCD_UUID,
    RX_UUID,
    SERVICE_UUID,
    TX_UUID,
    LinkV5DeviceIdentity,
    LinkV5PairingServerProtocol,
)

__all__ = [
    "CCCD_UUID",
    "RX_UUID",
    "SERVICE_UUID",
    "TX_UUID",
    "BleFramingAssembler",
    "LinkV5DeviceIdentity",
    "LinkV5PairingCrypto",
    "LinkV5PairingServerProtocol",
    "b64url_decode",
    "b64url_encode",
    "ble_chunk_payload",
]
