"""F13 Home Link 三层隧道元数据校验、会话生命周期及双向 IPv4 包门控单元测试。"""

from __future__ import annotations

import ipaddress

import pytest

from botbod_hub.config import HubConfig
from botbod_hub.registry import (
    TUNNEL_DEFAULT_STREAM_ID,
    TUNNEL_HALF_OPEN_TIMEOUT_S,
    TUNNEL_HUB_VIRTUAL_IPV4,
    TUNNEL_KEEPALIVE_SENTINEL,
    TUNNEL_MAX_BATCH_BYTES,
    TUNNEL_SERVICE_TYPE,
    DeviceRegistry,
    RegistryError,
    RegistryErrorCode,
    TunnelFrameError,
    decode_tunnel_batch,
    encode_tunnel_batch,
    validate_lan_endpoint,
)


def _build_ipv4_packet(
    src_ip: str, dst_ip: str, *, payload: bytes = b"ping", proto: int = 17
) -> bytes:
    """构造最小有效 IPv4 数据包用于隧道包头与地址方向校验。"""
    total_len = 20 + len(payload)
    header = bytearray(20)
    header[0] = 0x45  # IPv4, IHL=5 (20 bytes)
    header[1] = 0x00
    header[2:4] = total_len.to_bytes(2, "big")
    header[4:6] = b"\x00\x01"
    header[6:8] = b"\x40\x00"
    header[8] = 64  # TTL
    header[9] = proto
    header[10:12] = b"\x00\x00"
    header[12:16] = ipaddress.IPv4Address(src_ip).packed
    header[16:20] = ipaddress.IPv4Address(dst_ip).packed
    return bytes(header) + payload


def _bbp_tunnel_register(
    node_id: str = "esp32-tunnel-01",
    *,
    lan_ipv4: str | None = "192.168.10.50",
    lan_prefix: str | int | None = "24",
) -> dict:
    meta: dict = {"model_name": "BotBod Tunnel Node"}
    if lan_ipv4 is not None:
        meta["lan_ipv4"] = lan_ipv4
    if lan_prefix is not None:
        meta["lan_prefix"] = lan_prefix
    return {
        "node_id": node_id,
        "display_name": "隧道测试网关设备",
        "platform": "esp32",
        "firmware_version": "1.0.0",
        "device_family": "gadget",
        "model_id": "botbod-tunnel",
        "audio": {"codecs": ["opus"], "sample_rates": [16000], "frame_ms": 20},
        "capabilities": {
            "buttons": True,
            "sensors": False,
            "camera": False,
            "offline_queue": False,
        },
        "metadata": meta,
        "commands_v2": {"net.forward": {"description": "三层隧道转发"}},
    }


@pytest.mark.parametrize(
    ("bad_ip", "bad_prefix"),
    [
        ("127.0.0.1", "24"),
        ("127.1.2.3", 8),
        ("169.254.169.254", "16"),
        ("0.0.0.0", "24"),
        ("224.0.0.1", "24"),
        ("255.255.255.255", "32"),
        ("10.42.0.1", "24"),
        ("10.42.0.2", "24"),
        ("8.8.8.8", "24"),
        ("192.168.1.10 ", "24"),
        ("not-an-ip", "24"),
        ("192.168.10.50", "0"),
        ("192.168.10.50", "33"),
        ("192.168.10.50", "-1"),
        ("192.168.10.50", "+24"),
        ("192.168.10.50", "abc"),
        ("192.168.10.50", True),
        # 第 1 轮高危回归：/8~/15 超大掩码覆盖 10.42.0.0/24 虚网及越界纳入公网地址
        ("10.0.0.5", "8"),
        ("10.0.0.5", 8),
        ("10.40.0.5", "14"),
        ("10.42.1.5", "15"),
        ("10.0.0.5", "10"),
        ("192.168.1.1", "1"),
        ("192.168.1.1", "15"),
        ("172.16.1.1", "11"),
        ("100.64.1.1", "9"),
        # 前导零前缀一致性拒绝
        ("192.168.10.50", "08"),
        ("192.168.10.50", "01"),
        ("192.168.10.50", "024"),
        ("192.168.10.50", "00"),
    ],
)
def test_validate_lan_endpoint_rejects_ssrf_and_invalid_ranges(
    bad_ip: str, bad_prefix: str | int | bool
) -> None:
    with pytest.raises(RegistryError) as exc_info:
        validate_lan_endpoint(bad_ip, bad_prefix)
    assert exc_info.value.code == RegistryErrorCode.INVALID_TUNNEL_CONFIG


def test_validate_lan_endpoint_allows_valid_non_overlapping_private_and_cgnat() -> None:
    ep_10 = validate_lan_endpoint("10.43.0.5", "16")
    assert ep_10.lan_cidr == "10.43.0.0/16"

    ep_10_hi = validate_lan_endpoint("10.64.0.5", "10")
    assert ep_10_hi.lan_cidr == "10.64.0.0/10"

    ep_cgnat = validate_lan_endpoint("100.64.1.25", "10")
    assert ep_cgnat.lan_cidr == "100.64.0.0/10"


def test_tunnel_session_lifecycle_and_atomic_close_on_offline(hub_config: HubConfig) -> None:
    registry = DeviceRegistry(hub_config)

    # 未配置隧道元数据的设备拒绝建流
    registry.register_or_update(
        _bbp_tunnel_register("no-tunnel-01", lan_ipv4=None, lan_prefix=None)
    )
    info_none = registry.get_tunnel_info("no-tunnel-01")
    assert info_none is not None and info_none.tunnel_ready is False
    with pytest.raises(RegistryError) as not_ready_exc:
        registry.record_tunnel_session("no-tunnel-01", stream_id=2)
    assert not_ready_exc.value.code == RegistryErrorCode.TUNNEL_NOT_READY

    # 仅传 lan_ipv4 缺少 lan_prefix 时注册阶段直接拒绝
    with pytest.raises(RegistryError) as pair_exc:
        registry.register_or_update(
            _bbp_tunnel_register("half-cfg-01", lan_ipv4="192.168.10.50", lan_prefix=None)
        )
    assert pair_exc.value.code == RegistryErrorCode.INVALID_TUNNEL_CONFIG

    # 合法注册隧道元数据（兼容整数 prefix=24）
    rec = registry.register_or_update(
        _bbp_tunnel_register("esp32-tunnel-01", lan_ipv4="192.168.10.50", lan_prefix=24)
    )
    assert rec.tunnel_ready is True
    assert rec.lan_cidr == "192.168.10.0/24"

    # 非法 stream_id 或 service_type 拒绝
    with pytest.raises(RegistryError) as stream_exc:
        registry.record_tunnel_session("esp32-tunnel-01", stream_id=0)
    assert stream_exc.value.code == RegistryErrorCode.TUNNEL_SESSION_INVALID
    with pytest.raises(RegistryError) as svc_exc:
        registry.record_tunnel_session("esp32-tunnel-01", stream_id=2, service_type=1)
    assert svc_exc.value.code == RegistryErrorCode.TUNNEL_SESSION_INVALID

    # 开启会话、流量刷新与新会话顶替
    sess1 = registry.record_tunnel_session(
        "esp32-tunnel-01", stream_id=TUNNEL_DEFAULT_STREAM_ID, service_type=TUNNEL_SERVICE_TYPE
    )
    assert sess1.status == "active"
    touched = registry.touch_tunnel_session(
        sess1.session_id,
        rx_packets=2,
        tx_packets=1,
        rx_bytes=128,
        tx_bytes=64,
        now_ms=sess1.last_activity_at_ms + 1000,
    )
    assert touched is not None and touched.rx_packets == 2 and touched.tx_bytes == 64

    # 同一节点开启新会话自动关闭旧会话
    sess2 = registry.record_tunnel_session("esp32-tunnel-01", stream_id=4)
    assert sess2.status == "active"
    old_closed = registry.touch_tunnel_session(sess1.session_id)
    assert old_closed is not None and old_closed.status == "closed"
    assert old_closed.close_reason == "superseded"

    # 超过半开超时 65s 触发自动关闭
    expired = registry.touch_tunnel_session(
        sess2.session_id,
        now_ms=sess2.last_activity_at_ms + (TUNNEL_HALF_OPEN_TIMEOUT_S * 1000) + 1,
    )
    assert expired is not None and expired.status == "closed"
    assert expired.close_reason == "half_open_timeout"

    # 重开新会话后调用 set_offline 必须同一事务原子关闭活跃会话
    sess3 = registry.record_tunnel_session("esp32-tunnel-01", stream_id=2)
    registry.set_offline("esp32-tunnel-01", reason="disconnect")
    info_off = registry.get_tunnel_info("esp32-tunnel-01")
    assert info_off is not None
    assert info_off.tunnel_ready is False
    assert info_off.active_session is None
    closed_sess3 = registry.close_tunnel_session(sess3.session_id)
    assert closed_sess3 is not None and closed_sess3.status == "closed"
    assert closed_sess3.close_reason == "disconnect"


def test_tunnel_batch_decode_keepalive_and_truncation_isolation() -> None:
    # 1. 单字节 0x00 保活哨兵
    ka = decode_tunnel_batch(TUNNEL_KEEPALIVE_SENTINEL)
    assert ka.is_keepalive is True
    assert ka.packets == ()

    # 2. 合法双包批处理编解码
    pkt_a = _build_ipv4_packet("192.168.10.50", TUNNEL_HUB_VIRTUAL_IPV4, payload=b"hello")
    pkt_b = _build_ipv4_packet("192.168.10.51", TUNNEL_HUB_VIRTUAL_IPV4, payload=b"world")
    encoded = encode_tunnel_batch([pkt_a, pkt_b])
    decoded = decode_tunnel_batch(encoded)
    assert decoded.is_keepalive is False
    assert decoded.packets == (pkt_a, pkt_b)

    # 3. 异常分帧边界拒绝：半截长度、半截包体、空包长、超 8192 字节
    for bad_frame in (
        b"",
        b"\x01",
        b"\x00\x00",
        (20).to_bytes(2, "little") + b"\x45" * 10,
        b"A" * (TUNNEL_MAX_BATCH_BYTES + 1),
    ):
        with pytest.raises(TunnelFrameError):
            decode_tunnel_batch(bad_frame)


def test_tunnel_bidirectional_packet_address_validation(hub_config: HubConfig) -> None:
    registry = DeviceRegistry(hub_config)
    registry.register_or_update(
        _bbp_tunnel_register("esp32-gw-01", lan_ipv4="192.168.10.50", lan_prefix="24")
    )

    # 合法上行：同网段其他主机 -> 10.42.0.2（严禁伪造设备自身 LAN IP）
    ok_up = registry.validate_tunnel_packet_addrs(
        "esp32-gw-01",
        _build_ipv4_packet("192.168.10.88", "10.42.0.2"),
        direction="uplink",
    )
    assert ok_up.allowed is True

    # 合法下行：10.42.0.2 -> LAN
    ok_down = registry.validate_tunnel_packet_addrs(
        "esp32-gw-01",
        _build_ipv4_packet("10.42.0.2", "192.168.10.88"),
        direction="downlink",
    )
    assert ok_down.allowed is True

    # 对抗性伪造上行包全部拒绝
    for bad_src, bad_dst in (
        ("192.168.10.50", "10.42.0.2"),
        ("127.0.0.1", "10.42.0.2"),
        ("169.254.169.254", "10.42.0.2"),
        ("192.168.99.1", "10.42.0.2"),
        ("10.42.0.2", "10.42.0.2"),
        ("192.168.10.50", "192.168.99.1"),
        ("192.168.10.50", "127.0.0.1"),
    ):
        res = registry.validate_tunnel_packet_addrs(
            "esp32-gw-01",
            _build_ipv4_packet(bad_src, bad_dst),
            direction="uplink",
        )
        assert res.allowed is False

    # 对抗性伪造下行包全部拒绝
    for bad_src, bad_dst in (
        ("192.168.10.50", "192.168.10.88"),
        ("10.42.0.2", "127.0.0.1"),
        ("10.42.0.2", "169.254.169.254"),
        ("10.42.0.2", "192.168.99.1"),
        ("10.42.0.2", "10.42.0.1"),
    ):
        res = registry.validate_tunnel_packet_addrs(
            "esp32-gw-01",
            _build_ipv4_packet(bad_src, bad_dst),
            direction="downlink",
        )
        assert res.allowed is False

    # 截断包头或非 IPv4 拒绝
    assert (
        registry.validate_tunnel_packet_addrs(
            "esp32-gw-01", b"\x45\x00\x00\x14", direction="uplink"
        ).allowed
        is False
    )
    assert (
        registry.validate_tunnel_packet_addrs(
            "esp32-gw-01", b"\x60" + b"\x00" * 39, direction="uplink"
        ).allowed
        is False
    )


def test_tunnel_session_rejects_surrogate_reason_and_session_id(hub_config: HubConfig) -> None:
    """隧道关闭 reason 与新建 session_id 含孤立代理项必须抛出结构化异常，查询接口安全返回 None。"""
    from botbod_hub.registry import RegistryValidationError

    registry = DeviceRegistry(hub_config)
    registry.register_or_update(
        _bbp_tunnel_register("esp32-surr-01", lan_ipv4="192.168.10.50", lan_prefix="24")
    )
    sess = registry.record_tunnel_session("esp32-surr-01", stream_id=2)

    with pytest.raises(RegistryValidationError) as close_exc:
        registry.close_tunnel_session(sess.session_id, reason="err_\ud800")
    assert close_exc.value.code == RegistryErrorCode.TUNNEL_SESSION_INVALID
    assert close_exc.value.field == "reason"

    with pytest.raises(RegistryValidationError) as sid_exc:
        registry.record_tunnel_session("esp32-surr-01", stream_id=3, session_id="sess_\ud800")
    assert sid_exc.value.code == RegistryErrorCode.TUNNEL_SESSION_INVALID
    assert sid_exc.value.field == "session_id"

    assert registry.touch_tunnel_session("sess_\ud800") is None
    assert registry.close_tunnel_session("sess_\ud800", reason="normal") is None
