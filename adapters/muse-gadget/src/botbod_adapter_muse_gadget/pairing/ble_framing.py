"""Link v5 BLE 0xFE 分包与 8192 字节上限重组器（纯标准库，逐字节对齐 BleFraming.kt）。"""

from __future__ import annotations

BLE_FRAME_MAGIC = 0xFE
MAX_BLE_MESSAGE_BYTES = 8192
MAX_BLE_PACKET_BYTES = 160
MIN_BLE_PACKET_BYTES = 20


def ble_chunk_payload(data: bytes, mtu: int) -> list[bytes]:
    """按协商 MTU 将消息拆分为带 3 字节头（0xFE, index, count）的 BLE 分片序列。"""
    packet_size = min(max(mtu - 3, MIN_BLE_PACKET_BYTES), MAX_BLE_PACKET_BYTES)
    payload_size = packet_size - 3
    count = max(1, (len(data) + payload_size - 1) // payload_size)
    if count > 255:
        raise ValueError(f"BLE 分片总数 {count} 超出 255 上限")
    chunks: list[bytes] = []
    for index in range(count):
        start = index * payload_size
        end = min(len(data), start + payload_size)
        chunks.append(bytes((BLE_FRAME_MAGIC, index, count)) + data[start:end])
    return chunks


class BleFramingAssembler:
    """严格顺序校验与 8192B 上限防护的 BLE 分包重组器。"""

    def __init__(self) -> None:
        self._total = 0
        self._next = 0
        self._buf = bytearray()

    def reset(self) -> None:
        self._total = 0
        self._next = 0
        self._buf.clear()

    def feed(self, packet: bytes) -> bytes | None:
        if len(packet) < 3 or packet[0] != BLE_FRAME_MAGIC:
            return bytes(packet)
        index = packet[1]
        incoming_total = packet[2]
        if incoming_total == 0:
            self.reset()
            return None
        if index == 0 or incoming_total != self._total:
            self.reset()
            self._total = incoming_total
        if (
            index != self._next
            or index >= self._total
            or (len(self._buf) + len(packet) - 3) > MAX_BLE_MESSAGE_BYTES
        ):
            self.reset()
            return None
        self._buf.extend(packet[3:])
        self._next += 1
        if self._next != self._total:
            return None
        complete = bytes(self._buf)
        self.reset()
        return complete


__all__ = [
    "BLE_FRAME_MAGIC",
    "MAX_BLE_MESSAGE_BYTES",
    "MAX_BLE_PACKET_BYTES",
    "MIN_BLE_PACKET_BYTES",
    "BleFramingAssembler",
    "ble_chunk_payload",
]
