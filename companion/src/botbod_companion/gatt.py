"""BotBod 自主伴侣抽象 GATT 客户端协议与双向内存物理管道。

严格对齐 ``spec/bbp-ble/v1/README.md`` 自主 GATT 服务与特征 UUID，提供：
1. 跨平台异步 ``GattClient`` 协议抽象；
2. 模拟真实物理 ATT MTU 边界、服务发现门控、特征订阅门控与断连故障注入的
   ``InMemoryGattTransport``。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Protocol, runtime_checkable

from .constants import (
    BBP_BLE_CONSOLE_UUID,
    BBP_BLE_CONTROL_UUID,
    BBP_BLE_DATA_UUID,
    BBP_BLE_DEFAULT_ATT_MTU,
    BBP_BLE_MIN_ATT_MTU,
    BBP_BLE_SERVICE_UUID,
    BLE_BAS_BATTERY_LEVEL_UUID16,
    BLE_BAS_SERVICE_UUID16,
    BLE_DIS_SERVICE_UUID16,
    max_att_payload,
)
from .exceptions import (
    AttMtuExceededError,
    AttMtuTooSmallError,
    GattDisconnectedError,
    GattServiceNotFoundError,
)

NotifyCallback = Callable[[bytes], Awaitable[None] | None]
DisconnectCallback = Callable[[str], Awaitable[None] | None]


def normalize_uuid(uuid_or_16: str | int) -> str:
    """将 16 位或 128 位蓝牙 GATT UUID 归一化为小写标准字符串（16 位保留 0xXXXX）。"""
    if isinstance(uuid_or_16, int):
        return f"0x{uuid_or_16:04X}"
    raw = uuid_or_16.strip()
    if raw.lower().startswith("0x"):
        return f"0x{int(raw, 16):04X}"
    return raw.lower()


@runtime_checkable
class GattClient(Protocol):
    """BotBod 蓝牙伴侣抽象异步 GATT 客户端协议。"""

    @property
    def att_mtu(self) -> int: ...

    @property
    def is_connected(self) -> bool: ...

    @property
    def discovered_services(self) -> dict[str, set[str]]: ...

    async def connect(self) -> None: ...

    async def disconnect(self) -> None: ...

    async def exchange_mtu(self, desired_mtu: int) -> int: ...

    async def discover_services(self) -> dict[str, set[str]]: ...

    async def subscribe(self, char_uuid: str, callback: NotifyCallback) -> None: ...

    async def write_control(self, data: bytes) -> None: ...

    async def write_data(self, data: bytes) -> None: ...

    async def write_console(self, data: bytes) -> None: ...

    async def read_characteristic(self, char_uuid: str | int) -> bytes: ...

    def register_disconnect_callback(self, callback: DisconnectCallback) -> None: ...


class GattPeripheralEndpoint(Protocol):
    """绑定到内存双向管道的虚拟外设回调协议。"""

    def get_services_catalog(self) -> dict[str, set[str]]: ...

    async def on_connected(self) -> None: ...

    async def on_disconnected(self) -> None: ...

    async def on_control_write(self, data: bytes) -> None: ...

    async def on_data_write(self, data: bytes) -> None: ...

    async def on_console_write(self, data: bytes) -> None: ...

    async def on_read_characteristic(self, char_uuid: str) -> bytes: ...


_NOTIFIABLE_UUIDS = frozenset(
    {
        normalize_uuid(BBP_BLE_CONTROL_UUID),
        normalize_uuid(BBP_BLE_DATA_UUID),
        normalize_uuid(BBP_BLE_CONSOLE_UUID),
        normalize_uuid(BLE_BAS_BATTERY_LEVEL_UUID16),
    }
)


class InMemoryGattTransport:
    """严格模拟真实低功耗蓝牙物理约束的双向内存管道。"""

    def __init__(
        self,
        peripheral: GattPeripheralEndpoint | None = None,
        *,
        initial_mtu: int = BBP_BLE_DEFAULT_ATT_MTU,
        peripheral_max_mtu: int = BBP_BLE_DEFAULT_ATT_MTU,
    ) -> None:
        if initial_mtu < BBP_BLE_MIN_ATT_MTU:
            raise AttMtuTooSmallError(
                f"初始 ATT_MTU={initial_mtu} 低于最小合法下限 {BBP_BLE_MIN_ATT_MTU}"
            )
        self._peripheral = peripheral
        self._att_mtu = initial_mtu
        self._peripheral_max_mtu = peripheral_max_mtu
        self._connected = False
        self._services_discovered = False
        self._discovered: dict[str, set[str]] = {}
        self._subscriptions: dict[str, NotifyCallback] = {}
        self._disconnect_callbacks: list[DisconnectCallback] = []

        # 可观测线缆历史记录，便于安全断言
        self.control_write_history: list[bytes] = []
        self.data_write_history: list[bytes] = []
        self.console_write_history: list[bytes] = []
        self.control_notify_history: list[bytes] = []
        self.data_notify_history: list[bytes] = []
        self.console_notify_history: list[bytes] = []

        # 故障注入状态
        self._disconnect_after_data_bytes: int | None = None
        self._sent_data_bytes_since_limit = 0

    def bind_peripheral(self, peripheral: GattPeripheralEndpoint) -> None:
        """绑定虚拟挂件外设端点。"""
        self._peripheral = peripheral

    @property
    def att_mtu(self) -> int:
        return self._att_mtu

    @property
    def max_payload(self) -> int:
        return max_att_payload(self._att_mtu)

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def discovered_services(self) -> dict[str, set[str]]:
        return {k: set(v) for k, v in self._discovered.items()}

    def register_disconnect_callback(self, callback: DisconnectCallback) -> None:
        self._disconnect_callbacks.append(callback)

    def inject_disconnect_after_data_bytes(self, byte_limit: int) -> None:
        """故障注入：数据通道累计发出达到指定字节阈值后立即强制断开链路。"""
        if byte_limit < 0:
            raise ValueError("断连字节阈值不能为负数")
        self._disconnect_after_data_bytes = byte_limit
        self._sent_data_bytes_since_limit = 0

    def clear_fault_injections(self) -> None:
        """清除故障注入标记，用于重连恢复测试。"""
        self._disconnect_after_data_bytes = None
        self._sent_data_bytes_since_limit = 0

    async def inject_disconnect(self, reason: str = "链路故障注入断开") -> None:
        """立即断开当前连接并通知所有断连监听回调。"""
        if not self._connected:
            return
        self._connected = False
        self._services_discovered = False
        self._subscriptions.clear()
        try:
            if self._peripheral is not None:
                await self._peripheral.on_disconnected()
        finally:
            for cb in list(self._disconnect_callbacks):
                res = cb(reason)
                if asyncio.iscoroutine(res):
                    await res

    async def connect(self) -> None:
        if self._peripheral is None:
            raise GattServiceNotFoundError("尚未绑定虚拟外设端点")
        self._connected = True
        self._services_discovered = False
        self._discovered = {}
        self._subscriptions.clear()
        self._sent_data_bytes_since_limit = 0
        await self._peripheral.on_connected()

    async def disconnect(self) -> None:
        await self.inject_disconnect("客户端主动断开")

    async def exchange_mtu(self, desired_mtu: int) -> int:
        if not self._connected:
            raise GattDisconnectedError("尚未建立 GATT 连接，无法协商传输单元")
        if desired_mtu < BBP_BLE_MIN_ATT_MTU:
            raise AttMtuTooSmallError(
                f"客户端请求 ATT_MTU={desired_mtu} 低于协议最小门限 {BBP_BLE_MIN_ATT_MTU}"
            )
        negotiated = min(desired_mtu, self._peripheral_max_mtu)
        if negotiated < BBP_BLE_MIN_ATT_MTU:
            raise AttMtuTooSmallError(
                f"协商结果 ATT_MTU={negotiated} 低于协议最小门限 {BBP_BLE_MIN_ATT_MTU}"
            )
        self._att_mtu = negotiated
        return self._att_mtu

    async def discover_services(self) -> dict[str, set[str]]:
        if not self._connected:
            raise GattDisconnectedError("尚未建立 GATT 连接，无法发现服务")
        assert self._peripheral is not None
        raw_catalog = self._peripheral.get_services_catalog()
        normalized: dict[str, set[str]] = {}
        for svc_uuid, chars in raw_catalog.items():
            normalized[normalize_uuid(svc_uuid)] = {normalize_uuid(c) for c in chars}

        svc_key = normalize_uuid(BBP_BLE_SERVICE_UUID)
        ctrl_key = normalize_uuid(BBP_BLE_CONTROL_UUID)
        data_key = normalize_uuid(BBP_BLE_DATA_UUID)
        console_key = normalize_uuid(BBP_BLE_CONSOLE_UUID)
        if svc_key not in normalized:
            raise GattServiceNotFoundError(f"缺少 BotBod 自主主服务 {BBP_BLE_SERVICE_UUID}")
        if (
            ctrl_key not in normalized[svc_key]
            or data_key not in normalized[svc_key]
            or console_key not in normalized[svc_key]
        ):
            raise GattServiceNotFoundError("主服务缺少 Control、Data 或 Console 核心特征")
        for std_svc in (
            normalize_uuid(BLE_BAS_SERVICE_UUID16),
            normalize_uuid(BLE_DIS_SERVICE_UUID16),
        ):
            if std_svc not in normalized:
                raise GattServiceNotFoundError(f"缺少标准必需服务 {std_svc}")

        self._discovered = normalized
        self._services_discovered = True
        return self.discovered_services

    async def subscribe(self, char_uuid: str, callback: NotifyCallback) -> None:
        if not self._connected:
            raise GattDisconnectedError("未连接，无法订阅特征通知")
        if not self._services_discovered:
            raise GattServiceNotFoundError("必须先执行服务发现后再订阅特征")
        target = normalize_uuid(char_uuid)
        if not any(target in chars for chars in self._discovered.values()):
            raise GattServiceNotFoundError(f"未找到特征 {char_uuid}")
        if target not in _NOTIFIABLE_UUIDS:
            raise GattServiceNotFoundError(f"特征 {char_uuid} 不支持通知属性")
        self._subscriptions[target] = callback

    async def write_control(self, data: bytes) -> None:
        if not self._connected:
            raise GattDisconnectedError("连接已断开，无法写入控制特征")
        if len(data) > self.max_payload:
            raise AttMtuExceededError(
                f"控制写入长度 {len(data)} 超过上限 {self.max_payload}（ATT_MTU={self._att_mtu}）"
            )
        self.control_write_history.append(data)
        assert self._peripheral is not None
        await self._peripheral.on_control_write(data)

    async def write_data(self, data: bytes) -> None:
        if not self._connected:
            raise GattDisconnectedError("连接已断开，无法写入数据特征")
        if len(data) > self.max_payload:
            raise AttMtuExceededError(
                f"数据写入长度 {len(data)} 超过上限 {self.max_payload}（ATT_MTU={self._att_mtu}）"
            )
        self.data_write_history.append(data)
        assert self._peripheral is not None
        await self._peripheral.on_data_write(data)

    async def write_console(self, data: bytes) -> None:
        if not self._connected:
            raise GattDisconnectedError("连接已断开，无法写入诊断串口特征")
        if len(data) > self.max_payload:
            raise AttMtuExceededError(
                f"诊断写入长度 {len(data)} 超过上限 {self.max_payload}（ATT_MTU={self._att_mtu}）"
            )
        self.console_write_history.append(data)
        assert self._peripheral is not None
        await self._peripheral.on_console_write(data)

    async def read_characteristic(self, char_uuid: str | int) -> bytes:
        if not self._connected:
            raise GattDisconnectedError("连接已断开，无法读取特征值")
        if not self._services_discovered:
            raise GattServiceNotFoundError("必须先执行服务发现后再读取特征")
        target = normalize_uuid(char_uuid)
        if not any(target in chars for chars in self._discovered.values()):
            raise GattServiceNotFoundError(f"未找到可读特征 {char_uuid}")
        assert self._peripheral is not None
        return await self._peripheral.on_read_characteristic(target)

    async def notify_control(self, data: bytes) -> None:
        """供虚拟外设向已订阅控制特征的客户端投递通知。"""
        if not self._connected:
            return
        if len(data) > self.max_payload:
            raise AttMtuExceededError(
                f"控制通知长度 {len(data)} 超过上限 {self.max_payload}（ATT_MTU={self._att_mtu}）"
            )
        cb = self._subscriptions.get(normalize_uuid(BBP_BLE_CONTROL_UUID))
        if cb is None:
            return
        self.control_notify_history.append(data)
        res = cb(data)
        if asyncio.iscoroutine(res):
            await res

    async def notify_console(self, data: bytes) -> None:
        """供虚拟外设向已订阅诊断特征的客户端投递通知。"""
        if not self._connected:
            return
        if len(data) > self.max_payload:
            raise AttMtuExceededError(
                f"诊断通知长度 {len(data)} 超过上限 {self.max_payload}（ATT_MTU={self._att_mtu}）"
            )
        cb = self._subscriptions.get(normalize_uuid(BBP_BLE_CONSOLE_UUID))
        if cb is None:
            return
        self.console_notify_history.append(data)
        res = cb(data)
        if asyncio.iscoroutine(res):
            await res

    async def notify_data(self, data: bytes) -> None:
        """供虚拟外设向已订阅数据特征的客户端投递通知（含按字节断连故障注入）。"""
        if not self._connected:
            return
        if len(data) > self.max_payload:
            raise AttMtuExceededError(
                f"数据通知长度 {len(data)} 超过上限 {self.max_payload}（ATT_MTU={self._att_mtu}）"
            )
        cb = self._subscriptions.get(normalize_uuid(BBP_BLE_DATA_UUID))
        if cb is None:
            return

        if self._disconnect_after_data_bytes is not None:
            remaining = self._disconnect_after_data_bytes - self._sent_data_bytes_since_limit
            if remaining <= 0:
                await self.inject_disconnect("数据通道达到断连注入字节阈值")
                return
            if len(data) >= remaining:
                partial = data[:remaining]
                self._sent_data_bytes_since_limit += len(partial)
                if partial:
                    self.data_notify_history.append(partial)
                    res = cb(partial)
                    if asyncio.iscoroutine(res):
                        await res
                await self.inject_disconnect("数据通道达到断连注入字节阈值")
                return
            self._sent_data_bytes_since_limit += len(data)

        self.data_notify_history.append(data)
        res = cb(data)
        if asyncio.iscoroutine(res):
            await res
