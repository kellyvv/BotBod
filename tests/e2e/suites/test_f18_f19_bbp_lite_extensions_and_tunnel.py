"""F18/F19 BBP-Lite/1.0 纯自主富终端扩展原语与三层局域网隧道端到端黑盒测试套件。

覆盖 4 种自主扩展原语与三层局域网隧道完整闭环（共 10 条）：
- 第 1 层（5 条）：
  - TC-F18-L1-01：bot.list 扩展原语枚举已启用智能体清单、健康状态与实时语音能力
  - TC-F18-L1-02：voice.session 针对具备 realtime_voice 能力的智能体完整执行 open/barge_in/close
  - TC-F19-L1-01：device.manifest 携带合法 lan_ipv4/lan_prefix 与 commands_v2 并建立三层局域网隧道
  - TC-F19-L1-02：tunnel.frame 批处理转发合法局域网 IPv4 上行包、保活帧与正常关闭会话
  - TC-F19-L1-03：device.error 结构化故障上报安全写入防篡改审计账本并保持哈希链完整
- 第 2 层（5 条）：
  - TC-F18-L2-01：voice.session 请求未声明 realtime_voice 能力的智能体返回 UNSUPPORTED_CAPABILITY
  - TC-F18-L2-02：bot.list 非法方向与 voice.session 非法动作返回结构化错误帧
  - TC-F19-L2-01：tunnel.frame 精准拦截回环、跨子网与伪造设备自身 IP 的违规上行 IPv4 数据包
  - TC-F19-L2-02：未开启隧道直接发送 batch/keepalive 或畸形批处理载荷返回错误不崩溃
  - TC-F19-L2-03：device.manifest 上报禁止私网地址（127.0.0.1 / 10.42.0.x 虚网冲突）触发拒绝
"""

from __future__ import annotations

import ipaddress
import sqlite3
import struct
from collections.abc import Sequence
from typing import Any

import pytest
from websockets.exceptions import ConnectionClosed

from tests.e2e.drivers.bbp_lite_client import AutonomousProvisioningClient, BBPLiteClient
from tests.e2e.drivers.hub_harness import HubProcessHarness, run_audit_verify

_TUNNEL_HUB_VIRTUAL_IPV4 = "10.42.0.2"


def _encode_tunnel_batch(packets: Sequence[bytes]) -> bytes:
    """按 BBP-Lite/1.0 隧道批处理帧契约 [u16-LE length][pkt] 独立编码载荷。"""
    return b"".join(len(pkt).to_bytes(2, "little") + pkt for pkt in packets)


def _build_ipv4_packet(
    src_ip: str,
    dst_ip: str,
    *,
    proto: int = 17,
    payload: bytes = b"ping",
) -> bytes:
    """构造最小合法 IPv4 原始数据包（20 字节首部 + 载荷）。"""
    total_len = 20 + len(payload)
    header = struct.pack(
        "!BBHHHBBH4s4s",
        0x45,  # Version=4, IHL=5 (20 bytes)
        0,
        total_len,
        0x1234,
        0,
        64,
        proto,
        0,
        ipaddress.IPv4Address(src_ip).packed,
        ipaddress.IPv4Address(dst_ip).packed,
    )
    return header + payload


async def _mint_token(hub: HubProcessHarness, device_id: str) -> str:
    prov = AutonomousProvisioningClient(hub.http_base_url)
    mint = await prov.mint_device_token(
        device_id,
        bearer_token=hub.config.provisioning_hmac_secret,
    )
    assert mint.status_code == 200, mint.body_text
    return str(mint.json_data["access_token"])


async def _spawn_ext_hub(
    hub_factory: Any,
    grok_stub: Any,
    coze_stub: Any,
) -> HubProcessHarness:
    return await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot", "coze"),
        adapter_endpoints={
            "grok-bot": grok_stub.webhook_url,
            "coze": coze_stub.base_url,
        },
        extra_config={
            "adapters": {
                "grok-bot": {
                    "webhook_url": grok_stub.webhook_url,
                    "webhook_secret": grok_stub.primary_secret,
                },
                "coze": {
                    "api_base": coze_stub.base_url,
                    "ws_base": coze_stub.ws_base_url,
                    "access_token": coze_stub.access_token,
                    "coze_bot_id": "bot-coze-rt-01",
                },
            }
        },
    )


# ==============================================================================
# 第 1 层：BBP-Lite 自主扩展原语与三层隧道核心流程（5 条）
# ==============================================================================


@pytest.mark.tier1
@pytest.mark.gateways
async def test_tc_f18_l1_01_bot_list_extension_enumerates_bots(
    hub_factory: Any,
    grok_stub: Any,
    coze_stub: Any,
) -> None:
    """TC-F18-L1-01：经真实 WebSocket 发送 bot.list(request)，返回已加载智能体与能力标注。"""
    hub = await _spawn_ext_hub(hub_factory, grok_stub, coze_stub)
    token = await _mint_token(hub, "bbp-ext-01")

    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-ext-01", token=token) as bbp:
        await bbp.send_device_manifest(node_id="bbp-ext-01")
        await bbp.request_bot_list()
        reply = await bbp.wait_for_type("bot.list", timeout=3.0)
        payload = reply["payload"]
        assert payload["direction"] == "result"
        assert payload["active_bot_id"] == "grok-bot"
        bots_by_id = {b["id"]: b for b in payload["bots"]}
        assert "grok-bot" in bots_by_id
        assert "coze" in bots_by_id
        assert bots_by_id["grok-bot"]["realtime_voice"] is False
        assert bots_by_id["coze"]["realtime_voice"] is True


@pytest.mark.tier1
@pytest.mark.gateways
async def test_tc_f18_l1_02_voice_session_open_barge_in_close(
    hub_factory: Any,
    grok_stub: Any,
    coze_stub: Any,
) -> None:
    """TC-F18-L1-02：针对支持 realtime_voice 的 coze 智能体跑通 voice.session 全生命周期。"""
    hub = await _spawn_ext_hub(hub_factory, grok_stub, coze_stub)
    token = await _mint_token(hub, "bbp-ext-02")

    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-ext-02", token=token) as bbp:
        await bbp.send_device_manifest(node_id="bbp-ext-02")
        await bbp.open_voice_session(
            "vs-e2e-01",
            bot_id="coze",
            codec="opus",
            sample_rate=24000,
            frame_ms=20,
        )
        opened = await bbp.wait_for_type("voice.session", timeout=3.0)
        assert opened["payload"]["session_id"] == "vs-e2e-01"
        assert opened["payload"]["action"] == "opened"
        assert opened["payload"]["bot_id"] == "coze"
        assert opened["payload"]["sample_rate"] == 24000

        await bbp.barge_in_voice_session("vs-e2e-01")
        barged = await bbp.wait_for_type("voice.session", timeout=3.0)
        assert barged["payload"]["action"] == "opened"
        assert barged["payload"]["reason"] == "barge_in_acknowledged"

        await bbp.close_voice_session("vs-e2e-01")
        closed = await bbp.wait_for_type("voice.session", timeout=3.0)
        assert closed["payload"]["action"] == "closed"
        assert closed["payload"]["bot_id"] == "coze"


@pytest.mark.tier1
@pytest.mark.gateways
async def test_tc_f19_l1_01_manifest_lan_metadata_and_tunnel_open(
    isolated_hub: HubProcessHarness,
) -> None:
    """TC-F19-L1-01：device.manifest 携带合法 lan_ipv4/lan_prefix 与 commands_v2 成功开启隧道。"""
    token = await _mint_token(isolated_hub, "bbp-tun-01")
    async with BBPLiteClient(
        isolated_hub.bbp_lite_ws_url,
        node_id="bbp-tun-01",
        token=token,
    ) as bbp:
        await bbp.send_device_manifest(
            node_id="bbp-tun-01",
            metadata={"lan_ipv4": "192.168.50.10", "lan_prefix": 24},
            commands_v2={
                "ping_lan": {
                    "description": "检测局域网网关连通性",
                    "timeout_ms": 3000,
                }
            },
        )
        await bbp.open_tunnel("tun-e2e-01", mtu=1400)
        opened = await bbp.wait_for_type("tunnel.frame", timeout=3.0)
        assert opened["payload"]["tunnel_id"] == "tun-e2e-01"
        assert opened["payload"]["kind"] == "opened"
        assert opened["payload"]["device_ip"] == "192.168.50.10"
        assert opened["payload"]["mtu"] == 1400


@pytest.mark.tier1
@pytest.mark.gateways
async def test_tc_f19_l1_02_tunnel_valid_batch_keepalive_and_close(
    isolated_hub: HubProcessHarness,
) -> None:
    """TC-F19-L1-02：tunnel.frame 正常受理合法子网上行包、保活并持久化会话关闭统计。"""
    token = await _mint_token(isolated_hub, "bbp-tun-02")
    async with BBPLiteClient(
        isolated_hub.bbp_lite_ws_url,
        node_id="bbp-tun-02",
        token=token,
    ) as bbp:
        await bbp.send_device_manifest(
            node_id="bbp-tun-02",
            metadata={"lan_ipv4": "192.168.60.10", "lan_prefix": 24},
        )
        await bbp.open_tunnel("tun-e2e-02")
        opened = await bbp.wait_for_type("tunnel.frame", timeout=3.0)
        assert opened["payload"]["kind"] == "opened"

        # 合法上行包：源地址为设备同子网内其它主机，目的地址为中枢虚网 10.42.0.2
        pkt1 = _build_ipv4_packet("192.168.60.22", _TUNNEL_HUB_VIRTUAL_IPV4, payload=b"hello-lan-1")
        pkt2 = _build_ipv4_packet("192.168.60.35", _TUNNEL_HUB_VIRTUAL_IPV4, payload=b"hello-lan-2")
        batch = _encode_tunnel_batch([pkt1, pkt2])
        await bbp.send_tunnel_batch("tun-e2e-02", batch)

        # 保活往返确认（同时确保前序 batch 已在中枢完成处理落库）
        await bbp.send_tunnel_keepalive("tun-e2e-02")
        ka = await bbp.wait_for_type("tunnel.frame", timeout=3.0)
        assert ka["payload"]["kind"] == "keepalive"

        await bbp.close_tunnel("tun-e2e-02", reason="test_done")
        closed = await bbp.wait_for_type("tunnel.frame", timeout=3.0)
        assert closed["payload"]["kind"] == "close"

    # 校验 SQLite 隧道会话持久化统计精确反映 2 个合法包与 0 个拒绝包
    conn = sqlite3.connect(str(isolated_hub.paths.db_path))
    try:
        row = conn.execute(
            "SELECT status, rx_packets, rejected_packets, close_reason "
            "FROM tunnel_sessions WHERE node_id = ? ORDER BY opened_at_ms DESC LIMIT 1",
            ("bbp-tun-02",),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row[0] == "closed"
    assert int(row[1]) == 2
    assert int(row[2]) == 0
    assert row[3] == "test_done"


@pytest.mark.tier1
@pytest.mark.gateways
async def test_tc_f19_l1_03_device_error_persisted_to_audit_ledger(
    isolated_hub: HubProcessHarness,
) -> None:
    """TC-F19-L1-03：device.error 结构化故障上报安全写入防篡改审计账本且账本校验通过。"""
    token = await _mint_token(isolated_hub, "bbp-err-03")
    async with BBPLiteClient(
        isolated_hub.bbp_lite_ws_url,
        node_id="bbp-err-03",
        token=token,
    ) as bbp:
        await bbp.send_device_manifest(node_id="bbp-err-03")
        await bbp.send_device_error(
            category="display",
            code="AMOLED_TE_TIMEOUT",
            message="圆屏刷新同步信号超时，已触发安全复位",
            reboot_count=2,
        )
        # 通过一次 bot.list 往返作为处理同步屏障
        await bbp.request_bot_list()
        await bbp.wait_for_type("bot.list", timeout=3.0)

    entries = isolated_hub.read_ledger_entries()
    matched = [
        e
        for e in entries
        if e.get("command") == "bbp_lite.device_error"
        and "AMOLED_TE_TIMEOUT" in str(e.get("reason", ""))
    ]
    assert len(matched) == 1, f"审计账本未记录设备故障上报: {entries}"

    verify = run_audit_verify(
        isolated_hub.paths.audit_ledger_path,
        db_path=isolated_hub.paths.db_path,
    )
    assert verify.passed, verify.stderr or verify.stdout


# ==============================================================================
# 第 2 层：扩展能力拒绝、违规隧道包拦截与异常边界测试（5 条）
# ==============================================================================


@pytest.mark.tier2
@pytest.mark.gateways
async def test_tc_f18_l2_01_voice_session_rejects_non_realtime_bot(
    hub_factory: Any,
    grok_stub: Any,
    coze_stub: Any,
) -> None:
    """TC-F18-L2-01：对未声明 realtime_voice 的 grok-bot 开启 voice.session 返回能力拒绝。"""
    hub = await _spawn_ext_hub(hub_factory, grok_stub, coze_stub)
    token = await _mint_token(hub, "bbp-ext-err-01")

    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-ext-err-01", token=token) as bbp:
        await bbp.send_device_manifest(node_id="bbp-ext-err-01")
        await bbp.open_voice_session("vs-deny-01", bot_id="grok-bot")
        reply = await bbp.wait_for_type("voice.session", timeout=3.0)
        assert reply["payload"]["action"] == "error"
        assert "UNSUPPORTED_CAPABILITY" in str(reply["payload"].get("reason", ""))


@pytest.mark.tier2
@pytest.mark.gateways
async def test_tc_f18_l2_02_invalid_extension_direction_and_action_rejected(
    isolated_hub: HubProcessHarness,
) -> None:
    """TC-F18-L2-02：bot.list 非法上行方向与 voice.session 非法动作返回结构化错误帧。"""
    token = await _mint_token(isolated_hub, "bbp-ext-err-02")
    async with BBPLiteClient(
        isolated_hub.bbp_lite_ws_url,
        node_id="bbp-ext-err-02",
        token=token,
    ) as bbp:
        await bbp.send_device_manifest(node_id="bbp-ext-err-02")

        # 上行伪造 bot.list direction=result 应被拒绝
        await bbp.send_envelope(
            "bot.list",
            {"direction": "result", "active_bot_id": "grok-bot", "bots": []},
        )
        err1 = await bbp.wait_for_type("error", timeout=3.0)
        assert err1["payload"]["ok"] is False
        assert err1["payload"]["code"] == "INVALID_ENVELOPE"

        # 上行向服务端发送仅限下行动作 opened 应返回 UNSUPPORTED_VOICE_ACTION
        await bbp.send_envelope(
            "voice.session",
            {"session_id": "vs-bad-act", "action": "opened"},
        )
        err2 = await bbp.wait_for_type("error", timeout=3.0)
        assert err2["payload"]["ok"] is False
        assert err2["payload"]["code"] == "UNSUPPORTED_VOICE_ACTION"


@pytest.mark.tier2
@pytest.mark.gateways
async def test_tc_f19_l2_01_tunnel_blocks_loopback_spoofed_and_cross_subnet_packets(
    isolated_hub: HubProcessHarness,
) -> None:
    """TC-F19-L2-01：隧道网关严格拦截回环地址、跨子网源地址、伪造设备自身 IP 与错误目的 IP。"""
    token = await _mint_token(isolated_hub, "bbp-tun-sec-01")
    async with BBPLiteClient(
        isolated_hub.bbp_lite_ws_url,
        node_id="bbp-tun-sec-01",
        token=token,
    ) as bbp:
        await bbp.send_device_manifest(
            node_id="bbp-tun-sec-01",
            metadata={"lan_ipv4": "192.168.70.10", "lan_prefix": 24},
        )
        await bbp.open_tunnel("tun-sec-01")
        opened = await bbp.wait_for_type("tunnel.frame", timeout=3.0)
        assert opened["payload"]["kind"] == "opened"

        bad_packets = [
            _build_ipv4_packet("127.0.0.1", _TUNNEL_HUB_VIRTUAL_IPV4),      # 回环地址
            _build_ipv4_packet("192.168.70.10", _TUNNEL_HUB_VIRTUAL_IPV4),  # 伪造设备自身 IP
            _build_ipv4_packet("192.168.99.5", _TUNNEL_HUB_VIRTUAL_IPV4),   # 跨子网地址
            _build_ipv4_packet("192.168.70.20", "8.8.8.8"),                # 非中枢虚网目的地址
        ]
        await bbp.send_tunnel_batch("tun-sec-01", _encode_tunnel_batch(bad_packets))
        err_frame = await bbp.wait_for_type("tunnel.frame", timeout=3.0)
        assert err_frame["payload"]["kind"] == "error"
        assert "4" in str(err_frame["payload"].get("reason", ""))

    conn = sqlite3.connect(str(isolated_hub.paths.db_path))
    try:
        row = conn.execute(
            "SELECT rx_packets, rejected_packets FROM tunnel_sessions "
            "WHERE node_id = ? ORDER BY opened_at_ms DESC LIMIT 1",
            ("bbp-tun-sec-01",),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert int(row[0]) == 0
    assert int(row[1]) == 4


@pytest.mark.tier2
@pytest.mark.gateways
async def test_tc_f19_l2_02_tunnel_unopened_and_corrupted_batch_handled_safely(
    isolated_hub: HubProcessHarness,
) -> None:
    """TC-F19-L2-02：未开启隧道发送保活或发送截断畸形批处理帧均返回结构化错误且连接存活。"""
    token = await _mint_token(isolated_hub, "bbp-tun-sec-02")
    async with BBPLiteClient(
        isolated_hub.bbp_lite_ws_url,
        node_id="bbp-tun-sec-02",
        token=token,
    ) as bbp:
        await bbp.send_device_manifest(
            node_id="bbp-tun-sec-02",
            metadata={"lan_ipv4": "192.168.80.10", "lan_prefix": 24},
        )
        # 未开启即发送保活
        await bbp.send_tunnel_keepalive("tun-unopened")
        err1 = await bbp.wait_for_type("tunnel.frame", timeout=3.0)
        assert err1["payload"]["kind"] == "error"

        # 开启后发送声明长度超过实际载荷的截断批处理帧
        await bbp.open_tunnel("tun-corrupt")
        opened = await bbp.wait_for_type("tunnel.frame", timeout=3.0)
        assert opened["payload"]["kind"] == "opened"

        truncated = struct.pack("<H", 100) + b"\x45\x00\x00\x14"
        await bbp.send_tunnel_batch("tun-corrupt", truncated)
        err2 = await bbp.wait_for_type("tunnel.frame", timeout=3.0)
        assert err2["payload"]["kind"] == "error"

        # 验证连接仍保持健康可响应后续扩展原语
        await bbp.request_bot_list()
        bot_res = await bbp.wait_for_type("bot.list", timeout=3.0)
        assert bot_res["payload"]["direction"] == "result"


@pytest.mark.tier2
@pytest.mark.gateways
async def test_tc_f19_l2_03_manifest_rejects_forbidden_lan_ip_ranges(
    isolated_hub: HubProcessHarness,
) -> None:
    """TC-F19-L2-03：device.manifest 声明回环或与虚网 10.42.0.0/24 冲突地址被拒收且不入库。"""
    for idx, forbidden_ip in enumerate(("127.0.0.1", "10.42.0.99"), start=1):
        node_id = f"bbp-tun-sec-03-{idx}"
        token = await _mint_token(isolated_hub, node_id)
        rejected = False
        async with BBPLiteClient(
            isolated_hub.bbp_lite_ws_url,
            node_id=node_id,
            token=token,
        ) as bbp:
            await bbp.send_device_manifest(
                node_id=node_id,
                metadata={"lan_ipv4": forbidden_ip, "lan_prefix": 24},
            )
            try:
                err_frame = await bbp.wait_for_type("error", timeout=2.0)
                rejected = err_frame["payload"].get("code") == "INVALID_MANIFEST"
            except ConnectionClosed:
                # 若网关故障闭锁直接断开连接，也构成明确拒收
                rejected = True

        assert rejected, f"非法局域网地址 {forbidden_ip} 未被中枢拒绝"
        conn = sqlite3.connect(str(isolated_hub.paths.db_path))
        try:
            row = conn.execute(
                "SELECT node_id FROM devices WHERE node_id = ?",
                (node_id,),
            ).fetchone()
        finally:
            conn.close()
        assert row is None, f"含非法地址 {forbidden_ip} 的设备不应被注册落库"
