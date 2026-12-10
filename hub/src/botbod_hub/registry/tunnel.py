"""BotBod 自主三层局域网隧道元数据校验、批处理帧编解码与双向 IPv4 包地址门控。"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from botbod_hub.registry.errors import (
    RegistryError,
    RegistryErrorCode,
    TunnelFrameError,
)

TUNNEL_SERVICE_TYPE = 6
TUNNEL_DEFAULT_STREAM_ID = 2
TUNNEL_MAX_BATCH_BYTES = 8192
TUNNEL_KEEPALIVE_SENTINEL = b"\x00"
TUNNEL_KEEPALIVE_SENTINEL_HEX = "00"
TUNNEL_KEEPALIVE_INTERVAL_S = 20
TUNNEL_HALF_OPEN_TIMEOUT_S = 65

TUNNEL_HUB_VIRTUAL_IPV4 = "10.42.0.2"
TUNNEL_DEVICE_VIRTUAL_IPV4 = "10.42.0.1"
TUNNEL_VIRTUAL_SUBNET = "10.42.0.0/24"

_TUNNEL_HUB_IP_OBJ = ipaddress.IPv4Address(TUNNEL_HUB_VIRTUAL_IPV4)
_TUNNEL_VIRTUAL_NET_OBJ = ipaddress.IPv4Network(TUNNEL_VIRTUAL_SUBNET)
_RFC1918_NETS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)
_CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")
_ALLOWED_PRIVATE_SUPERNETS: tuple[ipaddress.IPv4Network, ...] = (
    *_RFC1918_NETS,
    _CGNAT_NET,
)
_PREFIX_DIGITS_RE = re.compile(r"^(?:0|[1-9][0-9]{0,2})$")


class TunnelLanEndpoint(BaseModel):
    """经过安全校验后的设备局域网接口元数据。"""

    model_config = ConfigDict(frozen=True)

    lan_ipv4: str
    lan_prefix: int
    lan_cidr: str


class TunnelSessionRecord(BaseModel):
    """SQLite WAL 持久化的设备三层隧道会话记录。"""

    model_config = ConfigDict(frozen=True)

    session_id: str
    node_id: str
    stream_id: int
    service_type: int
    device_lan_ipv4: str
    device_lan_prefix: int
    hub_virtual_ipv4: str
    status: Literal["active", "closed"]
    keepalive_interval_s: int
    half_open_timeout_s: int
    max_batch_bytes: int
    rx_packets: int
    tx_packets: int
    rx_bytes: int
    tx_bytes: int
    rejected_packets: int
    opened_at_ms: int
    last_activity_at_ms: int
    closed_at_ms: int | None = None
    close_reason: str | None = None


class TunnelInfo(BaseModel):
    """供中枢核心与 BBP 网关使用的内部隧道状态视图（严禁直接暴露给外部 MCP）。"""

    model_config = ConfigDict(frozen=True)

    node_id: str
    online: bool
    tunnel_enabled: bool
    tunnel_ready: bool
    lan_ipv4: str | None = None
    lan_prefix: int | None = None
    lan_cidr: str | None = None
    hub_virtual_ipv4: str = TUNNEL_HUB_VIRTUAL_IPV4
    device_virtual_ipv4: str = TUNNEL_DEVICE_VIRTUAL_IPV4
    virtual_subnet: str = TUNNEL_VIRTUAL_SUBNET
    active_session: TunnelSessionRecord | None = None


class TunnelPacketCheckResult(BaseModel):
    """三层隧道单个 IPv4 数据包双向地址校验结果。"""

    model_config = ConfigDict(frozen=True)

    allowed: bool
    direction: Literal["uplink", "downlink"]
    src_ip: str | None = None
    dst_ip: str | None = None
    protocol_num: int | None = None
    reason: str


class TunnelBatchDecodeResult(BaseModel):
    """三层隧道载荷解码结果（保活哨兵或原始 IPv4 数据包列表）。"""

    model_config = ConfigDict(frozen=True)

    is_keepalive: bool
    packets: tuple[bytes, ...]


def _is_forbidden_tunnel_ipv4(ip: ipaddress.IPv4Address) -> str | None:
    """检查 IPv4 地址是否落入禁止用于隧道的回环/链路本地/保留/虚网地址段。"""
    if ip.is_loopback:
        return "禁止使用回环地址段 (127.0.0.0/8)"
    if ip.is_link_local:
        return "禁止使用链路本地地址段 (169.254.0.0/16)"
    if ip.is_unspecified:
        return "禁止使用未指定地址段 (0.0.0.0/8)"
    if ip.is_multicast:
        return "禁止使用组播地址段 (224.0.0.0/4)"
    if ip.is_reserved or int(ip) >= 0xF0000000:
        return "禁止使用保留或广播地址段 (240.0.0.0/4 / 255.255.255.255)"
    if ip in _TUNNEL_VIRTUAL_NET_OBJ:
        return f"lan_ipv4 不得与隧道虚网 {TUNNEL_VIRTUAL_SUBNET} 冲突"
    return None


def _is_allowed_private_lan_ipv4(ip: ipaddress.IPv4Address) -> bool:
    """判断 IPv4 是否属于允许建立 BotBod 局域网隧道的私网地址段。"""
    return any(ip in net for net in _RFC1918_NETS) or ip in _CGNAT_NET


def validate_lan_prefix(raw_prefix: Any) -> int:
    """校验局域网前缀长度（支持整数或十进制字符串，严格限定 1..32）。"""
    if isinstance(raw_prefix, bool):
        raise RegistryError(
            RegistryErrorCode.INVALID_TUNNEL_CONFIG,
            "lan_prefix 不接受布尔值",
            field="lan_prefix",
        )
    if isinstance(raw_prefix, int):
        prefix = raw_prefix
    elif isinstance(raw_prefix, str):
        if not _PREFIX_DIGITS_RE.fullmatch(raw_prefix):
            raise RegistryError(
                RegistryErrorCode.INVALID_TUNNEL_CONFIG,
                f"lan_prefix 必须为无前导零的 1..32 纯数字字符串: {raw_prefix!r}",
                field="lan_prefix",
            )
        prefix = int(raw_prefix)
    else:
        raise RegistryError(
            RegistryErrorCode.INVALID_TUNNEL_CONFIG,
            f"lan_prefix 类型非法: {type(raw_prefix).__name__}",
            field="lan_prefix",
        )

    if prefix < 1 or prefix > 32:
        raise RegistryError(
            RegistryErrorCode.INVALID_TUNNEL_CONFIG,
            f"lan_prefix 超出合法范围 1..32: {prefix}",
            field="lan_prefix",
        )
    return prefix


def validate_lan_ipv4(raw_ip: Any) -> ipaddress.IPv4Address:
    """校验设备上报的局域网 IPv4 地址（严禁回环、链路本地、保留广播、虚网及公网地址）。"""
    if not isinstance(raw_ip, str) or not raw_ip or raw_ip != raw_ip.strip():
        raise RegistryError(
            RegistryErrorCode.INVALID_TUNNEL_CONFIG,
            f"lan_ipv4 必须为无空白的点分十进制 IPv4 字符串: {raw_ip!r}",
            field="lan_ipv4",
        )
    try:
        ip = ipaddress.IPv4Address(raw_ip)
    except ipaddress.AddressValueError as exc:
        raise RegistryError(
            RegistryErrorCode.INVALID_TUNNEL_CONFIG,
            f"lan_ipv4 格式非法: {raw_ip!r}",
            field="lan_ipv4",
        ) from exc

    forbidden_reason = _is_forbidden_tunnel_ipv4(ip)
    if forbidden_reason is not None:
        raise RegistryError(
            RegistryErrorCode.INVALID_TUNNEL_CONFIG,
            f"lan_ipv4 被安全策略拒绝 ({raw_ip}): {forbidden_reason}",
            field="lan_ipv4",
        )
    if not _is_allowed_private_lan_ipv4(ip):
        raise RegistryError(
            RegistryErrorCode.INVALID_TUNNEL_CONFIG,
            f"lan_ipv4 必须为合法私网地址，拒绝公网或特殊地址: {raw_ip}",
            field="lan_ipv4",
        )
    return ip


def validate_lan_endpoint(raw_ip: Any, raw_prefix: Any) -> TunnelLanEndpoint:
    """联合校验设备 lan_ipv4 与 lan_prefix 并输出规范化网段元数据。"""
    ip = validate_lan_ipv4(raw_ip)
    prefix = validate_lan_prefix(raw_prefix)
    network = ipaddress.IPv4Interface(f"{ip}/{prefix}").network
    if not any(network.subnet_of(supernet) for supernet in _ALLOWED_PRIVATE_SUPERNETS):
        raise RegistryError(
            RegistryErrorCode.INVALID_TUNNEL_CONFIG,
            f"设备局域网段 {network} 必须完全落入合法私网或 CGNAT 地址段内",
            field="lan_prefix",
        )
    if network.overlaps(_TUNNEL_VIRTUAL_NET_OBJ):
        raise RegistryError(
            RegistryErrorCode.INVALID_TUNNEL_CONFIG,
            f"设备局域网段 {network} 不得与隧道虚网 {TUNNEL_VIRTUAL_SUBNET} 重叠",
            field="lan_ipv4",
        )
    return TunnelLanEndpoint(
        lan_ipv4=str(ip),
        lan_prefix=prefix,
        lan_cidr=str(network),
    )


def parse_ipv4_packet_addrs(
    packet: bytes | bytearray | memoryview,
) -> tuple[ipaddress.IPv4Address, ipaddress.IPv4Address, int]:
    """解析原始 IPv4 数据包头的源地址、目的地址与协议号，拦截截断或伪造长度头。"""
    if not isinstance(packet, (bytes, bytearray, memoryview)):
        raise TunnelFrameError(
            "隧道数据包必须为字节序列",
            code=RegistryErrorCode.TUNNEL_PACKET_REJECTED,
        )
    raw = bytes(packet)
    if len(raw) < 20:
        raise TunnelFrameError(
            f"IPv4 数据包长度不足 20 字节: {len(raw)}",
            code=RegistryErrorCode.TUNNEL_PACKET_REJECTED,
        )
    version = raw[0] >> 4
    if version != 4:
        raise TunnelFrameError(
            f"仅支持 IPv4 隧道数据包，收到版本号: {version}",
            code=RegistryErrorCode.TUNNEL_PACKET_REJECTED,
        )
    ihl = (raw[0] & 0x0F) * 4
    if ihl < 20 or len(raw) < ihl:
        raise TunnelFrameError(
            f"IPv4 首部长度非法或包体截断: ihl={ihl}, len={len(raw)}",
            code=RegistryErrorCode.TUNNEL_PACKET_REJECTED,
        )
    total_len = int.from_bytes(raw[2:4], "big")
    if total_len < ihl or total_len > len(raw):
        raise TunnelFrameError(
            f"IPv4 总长度字段与实际载荷不匹配: total_len={total_len}, len={len(raw)}",
            code=RegistryErrorCode.TUNNEL_PACKET_REJECTED,
        )
    src_ip = ipaddress.IPv4Address(raw[12:16])
    dst_ip = ipaddress.IPv4Address(raw[16:20])
    protocol_num = raw[9]
    return src_ip, dst_ip, protocol_num


def validate_tunnel_ipv4_packet(
    *,
    lan_ipv4: str,
    lan_prefix: int,
    packet: bytes | bytearray | memoryview,
    direction: Literal["uplink", "downlink"],
) -> TunnelPacketCheckResult:
    """按上行/下行方向严格校验三层隧道 IPv4 数据包源目的地址是否合法。"""
    if direction not in ("uplink", "downlink"):
        raise RegistryError(
            RegistryErrorCode.TUNNEL_PACKET_REJECTED,
            f"非法的隧道方向标识: {direction!r}",
            field="direction",
        )

    endpoint = validate_lan_endpoint(lan_ipv4, lan_prefix)
    lan_net = ipaddress.IPv4Network(endpoint.lan_cidr)

    try:
        src_ip, dst_ip, proto = parse_ipv4_packet_addrs(packet)
    except TunnelFrameError as exc:
        return TunnelPacketCheckResult(
            allowed=False,
            direction=direction,
            reason=exc.message,
        )

    src_str = str(src_ip)
    dst_str = str(dst_ip)

    src_forbidden = _is_forbidden_tunnel_ipv4(src_ip)
    if src_forbidden is not None and src_ip != _TUNNEL_HUB_IP_OBJ:
        return TunnelPacketCheckResult(
            allowed=False,
            direction=direction,
            src_ip=src_str,
            dst_ip=dst_str,
            protocol_num=proto,
            reason=f"源地址被拒绝 ({src_str}): {src_forbidden}",
        )

    dst_forbidden = _is_forbidden_tunnel_ipv4(dst_ip)
    if dst_forbidden is not None and dst_ip != _TUNNEL_HUB_IP_OBJ:
        return TunnelPacketCheckResult(
            allowed=False,
            direction=direction,
            src_ip=src_str,
            dst_ip=dst_str,
            protocol_num=proto,
            reason=f"目的地址被拒绝 ({dst_str}): {dst_forbidden}",
        )

    if direction == "uplink":
        device_lan_ip = ipaddress.IPv4Address(endpoint.lan_ipv4)
        if dst_ip != _TUNNEL_HUB_IP_OBJ:
            return TunnelPacketCheckResult(
                allowed=False,
                direction=direction,
                src_ip=src_str,
                dst_ip=dst_str,
                protocol_num=proto,
                reason=(
                    f"上行包目的地址必须为中枢虚网地址 "
                    f"{TUNNEL_HUB_VIRTUAL_IPV4}，实际为 {dst_str}"
                ),
            )
        if src_ip in _TUNNEL_VIRTUAL_NET_OBJ:
            return TunnelPacketCheckResult(
                allowed=False,
                direction=direction,
                src_ip=src_str,
                dst_ip=dst_str,
                protocol_num=proto,
                reason=f"上行包源地址不得伪造为隧道虚网地址: {src_str}",
            )
        if src_ip == device_lan_ip:
            return TunnelPacketCheckResult(
                allowed=False,
                direction=direction,
                src_ip=src_str,
                dst_ip=dst_str,
                protocol_num=proto,
                reason=f"上行包源地址不得伪造为设备自身局域网地址: {src_str}",
            )
        if src_ip not in lan_net:
            return TunnelPacketCheckResult(
                allowed=False,
                direction=direction,
                src_ip=src_str,
                dst_ip=dst_str,
                protocol_num=proto,
                reason=f"上行包源地址 {src_str} 不属于设备注册子网 {lan_net}",
            )
        if lan_net.prefixlen < 31 and (
            src_ip == lan_net.network_address or src_ip == lan_net.broadcast_address
        ):
            return TunnelPacketCheckResult(
                allowed=False,
                direction=direction,
                src_ip=src_str,
                dst_ip=dst_str,
                protocol_num=proto,
                reason=f"上行包源地址 {src_str} 为子网 {lan_net} 网络号或定向广播地址，禁止转发",
            )
        return TunnelPacketCheckResult(
            allowed=True,
            direction=direction,
            src_ip=src_str,
            dst_ip=dst_str,
            protocol_num=proto,
            reason="上行隧道数据包校验通过",
        )

    # 下行方向（中枢 -> 设备）
    if src_ip != _TUNNEL_HUB_IP_OBJ:
        return TunnelPacketCheckResult(
            allowed=False,
            direction=direction,
            src_ip=src_str,
            dst_ip=dst_str,
            protocol_num=proto,
            reason=f"下行包源地址必须为中枢虚网地址 {TUNNEL_HUB_VIRTUAL_IPV4}，实际为 {src_str}",
        )
    if dst_ip in _TUNNEL_VIRTUAL_NET_OBJ:
        return TunnelPacketCheckResult(
            allowed=False,
            direction=direction,
            src_ip=src_str,
            dst_ip=dst_str,
            protocol_num=proto,
            reason=f"下行包目的地址不得落入隧道虚网段: {dst_str}",
        )
    if dst_ip not in lan_net:
        return TunnelPacketCheckResult(
            allowed=False,
            direction=direction,
            src_ip=src_str,
            dst_ip=dst_str,
            protocol_num=proto,
            reason=f"下行包目的地址 {dst_str} 不属于设备注册子网 {lan_net}",
        )
    if lan_net.prefixlen < 31 and (
        dst_ip == lan_net.network_address or dst_ip == lan_net.broadcast_address
    ):
        return TunnelPacketCheckResult(
            allowed=False,
            direction=direction,
            src_ip=src_str,
            dst_ip=dst_str,
            protocol_num=proto,
            reason=f"下行包目的地址 {dst_str} 为子网 {lan_net} 网络号或定向广播地址，禁止转发",
        )
    return TunnelPacketCheckResult(
        allowed=True,
        direction=direction,
        src_ip=src_str,
        dst_ip=dst_str,
        protocol_num=proto,
        reason="下行隧道数据包校验通过",
    )


def decode_tunnel_batch(data: bytes | bytearray | memoryview) -> TunnelBatchDecodeResult:
    """解码 BBP tunnel.frame 批处理帧（支持单字节 0x00 保活哨兵与 [u16-LE len][pkt]）。"""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TunnelFrameError("隧道帧载荷必须为字节序列")
    raw = bytes(data)
    if not raw:
        raise TunnelFrameError("隧道帧载荷不能为空")
    if len(raw) > TUNNEL_MAX_BATCH_BYTES:
        raise TunnelFrameError(
            f"隧道批处理帧超出 {TUNNEL_MAX_BATCH_BYTES} 字节上限: {len(raw)}"
        )
    if raw == TUNNEL_KEEPALIVE_SENTINEL:
        return TunnelBatchDecodeResult(is_keepalive=True, packets=())

    packets: list[bytes] = []
    offset = 0
    total = len(raw)
    while offset < total:
        if offset + 2 > total:
            raise TunnelFrameError(
                f"隧道批处理帧长度前缀截断（偏移 {offset}，总长 {total}）"
            )
        pkt_len = int.from_bytes(raw[offset : offset + 2], "little")
        offset += 2
        if pkt_len == 0:
            raise TunnelFrameError("隧道数据批次内禁止出现长度为 0 的空包（非独立保活帧）")
        if offset + pkt_len > total:
            raise TunnelFrameError(
                f"隧道数据包体截断（声明 {pkt_len} 字节，实际剩余 {total - offset} 字节）"
            )
        packets.append(raw[offset : offset + pkt_len])
        offset += pkt_len

    return TunnelBatchDecodeResult(is_keepalive=False, packets=tuple(packets))


def encode_tunnel_batch(packets: Sequence[bytes]) -> bytes:
    """按 [u16-LE length][pkt] 编码隧道批处理帧，空序列默认不生成保活包。"""
    if not packets:
        raise TunnelFrameError("encode_tunnel_batch 至少需要一个数据包")
    chunks: list[bytes] = []
    total_len = 0
    for pkt in packets:
        if not isinstance(pkt, (bytes, bytearray, memoryview)):
            raise TunnelFrameError("隧道数据包元素必须为字节序列")
        raw = bytes(pkt)
        if not raw or len(raw) > 65535:
            raise TunnelFrameError(f"单个隧道数据包长度非法: {len(raw)}")
        total_len += 2 + len(raw)
        if total_len > TUNNEL_MAX_BATCH_BYTES:
            raise TunnelFrameError(
                f"编码后隧道批处理帧超过 {TUNNEL_MAX_BATCH_BYTES} 字节上限"
            )
        chunks.append(len(raw).to_bytes(2, "little"))
        chunks.append(raw)
    return b"".join(chunks)
