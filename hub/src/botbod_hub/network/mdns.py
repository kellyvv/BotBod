"""BotBod 中枢零依赖局域网 mDNS 自动广播模块（botbod.local 与 _botbod._tcp.local.）。

采用纯 Python 标准库实现 RFC 6762 / RFC 6763 UDP 5353 多播响应与主动宣告，
避免强绑重型三方依赖；在无多播权限或容器受限环境下自动降级，不影响中枢正常启动。
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import os
import socket
import struct
from dataclasses import dataclass
from typing import Any

from botbod_hub import __version__
from botbod_hub.i18n import t

logger = logging.getLogger(__name__)

MDNS_GROUP_IPV4 = "224.0.0.251"
MDNS_PORT = 5353
MDNS_DEFAULT_HOSTNAME = "botbod.local"
MDNS_SERVICE_TYPE = "_botbod._tcp.local"

_DNS_TYPE_A = 1
_DNS_TYPE_PTR = 12
_DNS_TYPE_TXT = 16
_DNS_TYPE_SRV = 33
_DNS_TYPE_ANY = 255
_DNS_CLASS_IN = 1
_DNS_CLASS_IN_FLUSH = 0x8001


def _parse_bool_env(name: str, *, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    val = raw.strip().lower()
    if val in {"1", "true", "yes", "on"}:
        return True
    if val in {"0", "false", "no", "off"}:
        return False
    return default


def detect_lan_ipv4(preferred_host: str = "") -> str:
    """尽最大努力探测本机局域网 IPv4 地址（纯本地路由表查询，不发送任何外网数据包）。"""
    cleaned = preferred_host.strip()
    if cleaned and cleaned not in {"0.0.0.0", "::", "127.0.0.1", "localhost"}:
        try:
            ip_obj = ipaddress.IPv4Address(cleaned)
            if not ip_obj.is_loopback and not ip_obj.is_unspecified:
                return str(ip_obj)
        except ipaddress.AddressValueError:
            pass

    # 利用 UDP connect 触发内核本地路由选择（不产生真实外网发包）
    for probe_target in ("10.255.255.255", "192.168.1.1", "172.16.0.1"):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(0.05)
            sock.connect((probe_target, 9))
            local_ip = sock.getsockname()[0]
            ip_obj = ipaddress.IPv4Address(local_ip)
            if not ip_obj.is_loopback and not ip_obj.is_unspecified:
                return str(ip_obj)
        except OSError:
            continue
        finally:
            sock.close()

    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            cand = str(info[4][0])
            ip_obj = ipaddress.IPv4Address(cand)
            if not ip_obj.is_loopback and not ip_obj.is_unspecified:
                return str(ip_obj)
    except OSError:
        pass

    return "127.0.0.1"


def encode_dns_name(name: str) -> bytes:
    """将点分域名编码为标准 DNS 标签序列（以 0x00 结尾）。"""
    clean = name.strip().rstrip(".")
    if not clean:
        return b"\x00"
    parts = bytearray()
    for label in clean.split("."):
        encoded = label.encode("utf-8")
        if not encoded or len(encoded) > 63:
            raise ValueError(f"非法 DNS 标签长度: {label!r}")
        parts.append(len(encoded))
        parts.extend(encoded)
    parts.append(0)
    return bytes(parts)


def _decode_dns_name(packet: bytes, offset: int) -> tuple[str, int] | None:
    """带压缩指针防死循环保护的 DNS 名称解码器。"""
    labels: list[str] = []
    visited: set[int] = set()
    cur = offset
    end_offset: int | None = None
    pkt_len = len(packet)

    while cur < pkt_len:
        if cur in visited or len(labels) > 64:
            return None
        visited.add(cur)
        length = packet[cur]
        if length == 0:
            if end_offset is None:
                end_offset = cur + 1
            break
        if (length & 0xC0) == 0xC0:
            if cur + 1 >= pkt_len:
                return None
            ptr = ((length & 0x3F) << 8) | packet[cur + 1]
            if ptr >= pkt_len:
                return None
            if end_offset is None:
                end_offset = cur + 2
            cur = ptr
            continue
        if (length & 0xC0) != 0:
            return None
        cur += 1
        if cur + length > pkt_len:
            return None
        labels.append(packet[cur : cur + length].decode("utf-8", errors="ignore").lower())
        cur += length

    if end_offset is None:
        return None
    return ".".join(labels), end_offset


def parse_mdns_query_names(packet: bytes) -> list[tuple[str, int]]:
    """解析 mDNS 查询报文中的 (qname, qtype) 列表，非查询或畸形报文返回空列表。"""
    if len(packet) < 12:
        return []
    _txid, flags, qdcount, _ancount, _nscount, _arcount = struct.unpack("!HHHHHH", packet[:12])
    # QR 位为 1 表示响应而非查询
    if (flags & 0x8000) != 0 or qdcount == 0 or qdcount > 32:
        return []
    out: list[tuple[str, int]] = []
    offset = 12
    for _ in range(qdcount):
        decoded = _decode_dns_name(packet, offset)
        if decoded is None:
            break
        qname, next_off = decoded
        if next_off + 4 > len(packet):
            break
        qtype, _qclass = struct.unpack("!HH", packet[next_off : next_off + 4])
        out.append((qname, qtype))
        offset = next_off + 4
    return out


def _encode_txt_rdata(entries: dict[str, str]) -> bytes:
    buf = bytearray()
    for k, v in entries.items():
        pair = f"{k}={v}".encode()[:255]
        if pair:
            buf.append(len(pair))
            buf.extend(pair)
    return bytes(buf) if buf else b"\x00"


def _pack_rr(name: str, rtype: int, rclass: int, ttl: int, rdata: bytes) -> bytes:
    return encode_dns_name(name) + struct.pack("!HHIH", rtype, rclass, ttl, len(rdata)) + rdata


def build_mdns_response_packet(
    *,
    hostname: str = MDNS_DEFAULT_HOSTNAME,
    service_type: str = MDNS_SERVICE_TYPE,
    instance_label: str = "botbod",
    ipv4: str = "127.0.0.1",
    port: int = 8080,
    txt_records: dict[str, str] | None = None,
    ttl: int = 120,
) -> bytes:
    """构造同时包含 PTR / SRV / TXT / A 记录的标准 mDNS 广播与响应报文。"""
    clean_host = hostname.strip().rstrip(".") or MDNS_DEFAULT_HOSTNAME
    if not clean_host.endswith(".local"):
        clean_host = f"{clean_host}.local"
    clean_svc = service_type.strip().rstrip(".") or MDNS_SERVICE_TYPE
    clean_inst = "".join(
        ch for ch in (instance_label.strip().lower() or "botbod") if ch.isalnum() or ch == "-"
    )[:32] or "botbod"
    instance_fqdn = f"{clean_inst}.{clean_svc}"

    try:
        ipv4_bytes = ipaddress.IPv4Address(ipv4).packed
    except ipaddress.AddressValueError:
        ipv4_bytes = ipaddress.IPv4Address("127.0.0.1").packed

    txt_map = {
        "ws": "/ws/bbp-lite/v1",
        "mcp": "/mcp",
        "ver": __version__,
        "proto": "bbp-lite",
    }
    if txt_records:
        for key, val in txt_records.items():
            if key and val is not None:
                txt_map[str(key)[:24]] = str(val)[:128]

    ptr_rdata = encode_dns_name(instance_fqdn)
    srv_rdata = struct.pack("!HHH", 0, 0, int(port)) + encode_dns_name(clean_host)
    txt_rdata = _encode_txt_rdata(txt_map)

    answers = [
        _pack_rr(clean_svc, _DNS_TYPE_PTR, _DNS_CLASS_IN, ttl, ptr_rdata),
        _pack_rr(instance_fqdn, _DNS_TYPE_SRV, _DNS_CLASS_IN_FLUSH, ttl, srv_rdata),
        _pack_rr(instance_fqdn, _DNS_TYPE_TXT, _DNS_CLASS_IN_FLUSH, ttl, txt_rdata),
        _pack_rr(clean_host, _DNS_TYPE_A, _DNS_CLASS_IN_FLUSH, ttl, ipv4_bytes),
    ]
    # Header: ID=0, Flags=0x8400 (QR=1, AA=1), QD=0, AN=len(answers), NS=0, AR=0
    header = struct.pack("!HHHHHH", 0, 0x8400, 0, len(answers), 0, 0)
    return header + b"".join(answers)


@dataclass(frozen=True)
class MdnsStatus:
    """mDNS 局域网自动发现广播器当前状态视图。"""

    enabled: bool
    active: bool
    hostname: str
    service_type: str
    ipv4: str
    port: int
    mdns_url: str
    lan_url: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "active": self.active,
            "hostname": self.hostname,
            "service_type": self.service_type,
            "ipv4": self.ipv4,
            "port": self.port,
            "mdns_url": self.mdns_url,
            "lan_url": self.lan_url,
            "detail": self.detail,
        }


class _MdnsDatagramProtocol(asyncio.DatagramProtocol):
    """处理局域网 UDP 5353 mDNS 查询并自动回送 botbod.local 与 _botbod._tcp.local. 应答。"""

    def __init__(self, broadcaster: MdnsBroadcaster) -> None:
        self._broadcaster = broadcaster
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if not self.transport:
            return
        questions = parse_mdns_query_names(data)
        if not questions:
            return
        if self._broadcaster.matches_questions(questions):
            reply = self._broadcaster.build_announcement_packet()
            try:
                # 遵守 RFC 6762：多播查询回多播组，非 5353 源端口单播查询直接单播回复
                target = (MDNS_GROUP_IPV4, MDNS_PORT) if addr[1] == MDNS_PORT else addr
                self.transport.sendto(reply, target)
            except OSError:
                pass


class MdnsBroadcaster:
    """BotBod 中枢局域网 mDNS 广播管理器（负责 start / stop / 状态快照）。"""

    def __init__(
        self,
        *,
        http_host: str = "0.0.0.0",
        http_port: int = 8080,
        tls_enabled: bool = False,
        hostname: str = MDNS_DEFAULT_HOSTNAME,
        service_type: str = MDNS_SERVICE_TYPE,
        enabled: bool | None = None,
        disable_public_endpoints: bool = False,
    ) -> None:
        self._http_host = http_host.strip() or "0.0.0.0"
        self._http_port = int(http_port)
        self._scheme = "https" if tls_enabled else "http"
        clean_host = (
            os.environ.get("BOTBOD_MDNS_HOSTNAME", "").strip()
            or hostname.strip()
            or MDNS_DEFAULT_HOSTNAME
        ).rstrip(".")
        if not clean_host.endswith(".local"):
            clean_host = f"{clean_host}.local"
        self._hostname = clean_host.lower()
        self._service_type = service_type.strip().rstrip(".").lower() or MDNS_SERVICE_TYPE
        self._instance_label = self._hostname.removesuffix(".local") or "botbod"
        self._ipv4 = detect_lan_ipv4(self._http_host)

        # 默认仅在非沙箱且非纯回环监听（或显式设置 BOTBOD_MDNS_ENABLED=true）时实际绑定 UDP 5353
        if enabled is not None:
            self._enabled = bool(enabled)
        elif disable_public_endpoints:
            self._enabled = False
        elif os.environ.get("BOTBOD_MDNS_ENABLED", "").strip():
            self._enabled = _parse_bool_env("BOTBOD_MDNS_ENABLED", default=False)
        else:
            self._enabled = self._http_host not in {"127.0.0.1", "localhost", "::1"}

        self._active = False
        self._detail_key = "network.mdns.not_started"
        self._detail_params: dict[str, Any] = {}
        self._detail = t(self._detail_key)
        self._transport: asyncio.DatagramTransport | None = None
        self._announce_task: asyncio.Task[None] | None = None

    def matches_questions(self, questions: list[tuple[str, int]]) -> bool:
        """判断收到的 mDNS 问题是否匹配本中枢域名或服务类型。"""
        instance_fqdn = f"{self._instance_label}.{self._service_type}"
        for qname, qtype in questions:
            norm = qname.strip().rstrip(".").lower()
            if norm == self._hostname and qtype in (_DNS_TYPE_A, _DNS_TYPE_ANY):
                return True
            if norm == self._service_type and qtype in (_DNS_TYPE_PTR, _DNS_TYPE_ANY):
                return True
            if norm == instance_fqdn and qtype in (_DNS_TYPE_SRV, _DNS_TYPE_TXT, _DNS_TYPE_ANY):
                return True
            if norm == "_services._dns-sd._udp.local" and qtype in (_DNS_TYPE_PTR, _DNS_TYPE_ANY):
                return True
        return False

    def build_announcement_packet(self, *, ttl: int = 120) -> bytes:
        return build_mdns_response_packet(
            hostname=self._hostname,
            service_type=self._service_type,
            instance_label=self._instance_label,
            ipv4=self._ipv4,
            port=self._http_port,
            ttl=ttl,
        )

    def status(self, *, lang: str | None = None) -> MdnsStatus:
        mdns_url = f"{self._scheme}://{self._hostname}:{self._http_port}"
        lan_url = f"{self._scheme}://{self._ipv4}:{self._http_port}"
        detail = t(self._detail_key, lang=lang, **self._detail_params)
        return MdnsStatus(
            enabled=self._enabled,
            active=self._active,
            hostname=self._hostname,
            service_type=self._service_type,
            ipv4=self._ipv4,
            port=self._http_port,
            mdns_url=mdns_url,
            lan_url=lan_url,
            detail=detail,
        )

    async def start(self) -> MdnsStatus:
        """尝试绑定 UDP 5353 多播套接字并周期广播中枢服务，不可用时安全降级不抛异常。"""
        if not self._enabled:
            self._active = False
            self._detail_key = "network.mdns.disabled"
            self._detail_params = {}
            self._detail = t(self._detail_key)
            return self.status()
        if self._active and self._transport is not None:
            return self.status()

        self._ipv4 = detect_lan_ipv4(self._http_host)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                with contextlib.suppress(OSError):
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            sock.bind(("", MDNS_PORT))
            mreq = struct.pack(
                "=4s4s",
                socket.inet_aton(MDNS_GROUP_IPV4),
                socket.inet_aton("0.0.0.0"),
            )
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
            sock.setblocking(False)

            loop = asyncio.get_running_loop()
            transport, _proto = await loop.create_datagram_endpoint(
                lambda: _MdnsDatagramProtocol(self),
                sock=sock,
            )
            self._transport = transport
            self._active = True
            self._detail_key = "network.mdns.active"
            self._detail_params = {
                "hostname": self._hostname,
                "ipv4": self._ipv4,
                "port": self._http_port,
                "service_type": self._service_type,
            }
            self._detail = t(self._detail_key, **self._detail_params)

            # 首次立即宣告并启动轻量保活宣告协程
            with contextlib.suppress(OSError):
                transport.sendto(self.build_announcement_packet(), (MDNS_GROUP_IPV4, MDNS_PORT))
            self._announce_task = asyncio.create_task(
                self._periodic_announce_loop(),
                name="botbod-mdns-announce",
            )
        except OSError as exc:
            with contextlib.suppress(OSError):
                sock.close()
            self._active = False
            self._detail_key = "network.mdns.degraded"
            self._detail_params = {"error": str(exc)}
            self._detail = t(self._detail_key, **self._detail_params)
            logger.info("局域网 mDNS 广播降级跳过: %s", exc)
        return self.status()

    async def _periodic_announce_loop(self) -> None:
        try:
            for delay in (1.5, 4.0):
                await asyncio.sleep(delay)
                if self._transport is not None and self._active:
                    with contextlib.suppress(OSError):
                        self._transport.sendto(
                            self.build_announcement_packet(),
                            (MDNS_GROUP_IPV4, MDNS_PORT),
                        )
            while self._active and self._transport is not None:
                await asyncio.sleep(45.0)
                if self._transport is not None and self._active:
                    with contextlib.suppress(OSError):
                        self._transport.sendto(
                            self.build_announcement_packet(),
                            (MDNS_GROUP_IPV4, MDNS_PORT),
                        )
        except asyncio.CancelledError:
            raise

    async def stop(self) -> None:
        """发送 TTL=0 告别广播并释放 UDP 5353 多播句柄。"""
        task = self._announce_task
        self._announce_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        transport = self._transport
        self._transport = None
        if transport is not None:
            with contextlib.suppress(OSError):
                transport.sendto(
                    self.build_announcement_packet(ttl=0),
                    (MDNS_GROUP_IPV4, MDNS_PORT),
                )
            transport.close()
        self._active = False
        self._detail_key = "network.mdns.stopped"
        self._detail_params = {}
        self._detail = t(self._detail_key)


__all__ = [
    "MDNS_DEFAULT_HOSTNAME",
    "MDNS_GROUP_IPV4",
    "MDNS_PORT",
    "MDNS_SERVICE_TYPE",
    "MdnsBroadcaster",
    "MdnsStatus",
    "build_mdns_response_packet",
    "detect_lan_ipv4",
    "encode_dns_name",
    "parse_mdns_query_names",
]
