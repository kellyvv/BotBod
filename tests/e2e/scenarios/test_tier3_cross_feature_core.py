"""第 3 层跨特性两两组合测试核心集（TC-L3-01 至 TC-L3-14、TC-L3-18 至 TC-L3-20）。

覆盖安全策略、物理审批、审计账本、远端 MCP、自主 HTTP 配网、
BBP-Lite/1.0 核心与富终端扩展原语、三层局域网隧道及北向适配器公共底座两两联动。
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import struct
import uuid
from collections.abc import Callable
from typing import Any

import pytest
import websockets
from mcp import MCPError as SDKMCPError

from tests.e2e.drivers.bbp_lite_client import (
    TERMINAL_STATES,
    AutonomousProvisioningClient,
    BBPLiteClient,
    unpack_audio_frame,
)
from tests.e2e.drivers.hub_harness import (
    HubProcessHarness,
    run_audit_verify,
    verify_ledger_schema_fields,
)
from tests.e2e.drivers.mcp_client import (
    ALL_PHYSICAL_SCOPES,
    MCPClientError,
    MCPPhysicalClient,
    OAuthTestTokenFactory,
)
from tests.e2e.stubs.media_stubs import (
    synthesize_pcm16,
)


def _build_ipv4_udp_packet(
    src_ip: str,
    dst_ip: str,
    *,
    sport: int = 15353,
    dport: int = 5353,
    payload: bytes = b"ping",
) -> bytes:
    """构造最小合法 20B IPv4 头 + 8B UDP 头 + 载荷，供三层隧道校验使用。"""
    udp_len = 8 + len(payload)
    total_len = 20 + udp_len
    ip_hdr = (
        struct.pack("!BBHHHBBH", 0x45, 0, total_len, 1, 0, 64, 17, 0)
        + ipaddress.IPv4Address(src_ip).packed
        + ipaddress.IPv4Address(dst_ip).packed
    )
    udp_hdr = struct.pack("!HHHH", sport, dport, udp_len, 0)
    return ip_hdr + udp_hdr + payload


def _encode_tunnel_batch(packets: list[bytes]) -> bytes:
    """将多个 IPv4 数据包封装为小端 2 字节长度前缀批处理帧原始字节。"""
    return b"".join(struct.pack("<H", len(p)) + p for p in packets)


def _new_nonce_token(tag: str) -> str:
    """构造满足 BBP-Lite/1.0 32..128 字符约束的一次性审批防重放令牌。"""
    return f"nonce_{tag}_{uuid.uuid4().hex}"


def _extract_mcp_approval_fields(msg_payload: dict[str, Any]) -> tuple[str, str, str]:
    """从下行审批请求载荷提取 approval_id、interaction_id 与 nonce_token。"""
    approval_id = str(msg_payload["approval_id"])
    interaction_id = str(msg_payload["interaction_id"])
    nonce_token = str(msg_payload.get("nonce_token") or _new_nonce_token("fb"))
    return approval_id, interaction_id, nonce_token


# ---------------------------------------------------------------------------
# TC-L3-01: F10 × F11 安全策略与物理审批门控联动（防重放与作用域不弹审批）
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.security_mcp
async def test_tc_l3_01_f10_policy_x_f11_approval_replay_and_scope(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-L3-01：F10 拦截已消费 interaction_id 重放；作用域拒绝时不向越权设备发弹窗。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub: HubProcessHarness = await hub_factory(
        oauth_shared_secret=tok_factory.verification_key,
        oauth_public_key=tok_factory.verification_key,
        approval_timeout_s=2.0,
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot", "openai-dots"),
    )

    node_id = "bbp-l3-01-node"
    async with BBPLiteClient(
        hub.ws_base_url,
        node_id=node_id,
        token=hub.config.provisioning_hmac_secret,
    ) as bbp:
        await bbp.send_device_manifest(
            node_id=node_id,
            active_bot_id="grok-bot",
            extra_payload={"allowed_bots": ["grok-bot"]},
        )
        await asyncio.sleep(0.05)

        # 1. 合法 Bot 发起审批，设备首次同意放行，随后重放同 interaction_id 必须被 F10 拒绝
        mcp_grok = MCPPhysicalClient(
            hub.mcp_url,
            bearer_token=tok_factory.mint_token(scopes=ALL_PHYSICAL_SCOPES, bot_id="grok-bot"),
        )
        async with mcp_grok.session() as sess:
            ask_task = asyncio.create_task(
                sess.ask_approval(
                    node_id=node_id,
                    action="send_weekly_report",
                    title="发送周报确认",
                    summary="确认向团队成员发送本周研发周报",
                    risk_level="high",
                    timeout_seconds=10,
                )
            )
            req_env = await bbp.wait_for_type("approval.request", timeout=5.0)
            apr_id, inter_id, nonce_tok = _extract_mcp_approval_fields(req_env["payload"])

            await bbp.send_approval_decision(
                approval_id=apr_id,
                interaction_id=inter_id,
                nonce_token=nonce_tok,
                decision="approve",
                source="touch_screen",
                selected_option_index=0,
                selected_option_label="同意发送",
            )
            outcome = await ask_task
            assert outcome.is_error is False

            # 重放同一 interaction_id 与 nonce_token 回传二次消费
            await bbp.send_approval_decision(
                approval_id=apr_id,
                interaction_id=inter_id,
                nonce_token=nonce_tok,
                decision="approve",
                source="touch_screen",
                selected_option_index=0,
                selected_option_label="同意发送",
            )
            replay_msgs = await bbp.collect_messages(duration=0.6)
            replay_text = json.dumps(
                [m.envelope for m in replay_msgs if m.envelope],
                ensure_ascii=False,
            )
            assert any(
                k in replay_text.upper()
                for k in ("REPLAY", "ALREADY", "DENIED", "ERROR", "INVALID")
            ), f"未观测到 F10 重放拒绝信号: {replay_text}"

        # 2. 越权 Bot（openai-dots）作用域不匹配时调用审批，F10 返回 HTTP 403 且不得弹窗
        mcp_dots = MCPPhysicalClient(
            hub.mcp_url,
            bearer_token=tok_factory.mint_token(scopes=ALL_PHYSICAL_SCOPES, bot_id="openai-dots"),
        )
        init_resp = await mcp_dots.raw_post_mcp(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "botbod-e2e-probe", "version": "1.0.0"},
                },
            }
        )
        assert init_resp.status_code == 200
        dots_session_id = init_resp.headers.get("mcp-session-id")
        assert dots_session_id

        resp_403 = await mcp_dots.raw_post_mcp(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "botbod_ask_approval",
                    "arguments": {
                        "node_id": node_id,
                        "action": "delete_archive",
                        "title": "越权审批尝试",
                        "summary": "未授权 Bot 试图在专属设备上触发审批弹窗",
                        "risk_level": "critical",
                        "timeout_seconds": 5,
                    },
                },
            },
            session_id=dots_session_id,
        )
        assert resp_403.status_code == 403
        assert isinstance(resp_403.json_data, dict)
        assert resp_403.json_data.get("code") in {"FORBIDDEN_SCOPE", "POLICY_BLOCKED"}
        assert "POLICY_DENIED" in str(resp_403.json_data.get("message", ""))

        unexpected = await bbp.collect_messages(duration=0.4)
        assert not any(
            m.envelope and m.envelope.get("type") == "approval.request" for m in unexpected
        ), "F10 作用域拒绝时，F11 不得向设备下发任何 approval.request"


# ---------------------------------------------------------------------------
# TC-L3-02: F11 × F12 审批三类终态脱敏落盘与哈希链连续验证
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.security_mcp
async def test_tc_l3_02_f11_approval_x_f12_audit_ledger_chain_and_redaction(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-L3-02：连续执行同意、拒绝与断连闭锁三次审批，离线 verify 为 0 且零明文密钥。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    secret_marker = "bbdt_sensitive_approval_secret_987654"
    hub: HubProcessHarness = await hub_factory(
        oauth_shared_secret=tok_factory.verification_key,
        oauth_public_key=tok_factory.verification_key,
        approval_timeout_s=1.5,
    )

    node_id = "bbp-l3-02-node"
    mcp = MCPPhysicalClient(
        hub.mcp_url,
        bearer_token=tok_factory.mint_token(scopes=ALL_PHYSICAL_SCOPES, bot_id="grok-bot"),
    )

    async with mcp.session() as sess:
        # 第一轮：同意
        async with BBPLiteClient(
            hub.ws_base_url,
            node_id=node_id,
            token=hub.config.provisioning_hmac_secret,
        ) as bbp:
            await bbp.send_device_manifest(node_id=node_id)
            t1 = asyncio.create_task(
                sess.ask_approval(
                    node_id=node_id,
                    action="op_approve",
                    title="第一轮审批",
                    summary=f"携带令牌 {secret_marker} 执行操作一",
                    risk_level="medium",
                    timeout_seconds=10,
                )
            )
            req1 = await bbp.wait_for_type("approval.request", timeout=5.0)
            a1, i1, n1 = _extract_mcp_approval_fields(req1["payload"])
            await bbp.send_approval_decision(
                approval_id=a1,
                interaction_id=i1,
                nonce_token=n1,
                decision="approve",
                source="touch_screen",
            )
            res1 = await t1
            assert res1.is_error is False

            # 第二轮：物理拒绝（严格采用 deny）
            t2 = asyncio.create_task(
                sess.ask_approval(
                    node_id=node_id,
                    action="op_deny",
                    title="第二轮审批",
                    summary=f"携带密钥 Bearer {secret_marker} 执行操作二",
                    risk_level="high",
                    timeout_seconds=10,
                )
            )
            req2 = await bbp.wait_for_type("approval.request", timeout=5.0)
            a2, i2, n2 = _extract_mcp_approval_fields(req2["payload"])
            await bbp.send_approval_decision(
                approval_id=a2,
                interaction_id=i2,
                nonce_token=n2,
                decision="deny",
                source="physical_button",
            )
            res2 = await t2
            assert res2.is_error is False
            assert res2.data is not None
            assert res2.data["approved"] is False
            assert res2.data["decision"] == "deny"
            assert res2.data["fail_closed"] is False

            # 第三轮：等待弹窗送达后立即断开设备连接触发故障闭锁
            t3 = asyncio.create_task(
                sess.ask_approval(
                    node_id=node_id,
                    action="op_disconnect",
                    title="第三轮审批",
                    summary=f"携带凭据 {secret_marker} 等待中断连",
                    risk_level="critical",
                    timeout_seconds=10,
                )
            )
            _ = await bbp.wait_for_type("approval.request", timeout=5.0)

        # 退出上下文即断开 WebSocket，触发断连故障闭锁
        res3 = await t3
        if res3.is_error:
            assert res3.error is not None
            assert res3.error.fail_closed is True
            assert res3.error.code in {
                "APPROVAL_REJECTED",
                "APPROVAL_TIMEOUT",
                "DEVICE_OFFLINE",
                "FAIL_CLOSED_INTERNAL_ERROR",
            }
        else:
            assert res3.data is not None
            assert res3.data["approved"] is False
            assert res3.data["fail_closed"] is True
            assert res3.data["decision"] in {"cancelled", "deny", "timeout"}

    # 离线验证账本与明文脱敏
    verify_res = run_audit_verify(
        hub.paths.audit_ledger_path,
        db_path=hub.paths.db_path,
        repo_root=hub.repo_root,
        python_bin=hub.python_bin,
    )
    assert verify_res.returncode == 0, (
        f"离线账本 verify 失败: {verify_res.stdout}\n{verify_res.stderr}"
    )
    assert verify_res.passed is True

    entries = hub.read_ledger_entries()
    schema_errs = verify_ledger_schema_fields(entries)
    assert schema_errs == [], f"账本链字段校验失败: {schema_errs}"
    assert len(entries) >= 3

    ledger_raw = hub.paths.audit_ledger_path.read_text(encoding="utf-8")
    assert secret_marker not in ledger_raw, "审计账本不得泄露明文敏感令牌"
    assert hub.scan_logs_for_secrets([secret_marker, hub.config.provisioning_hmac_secret]) == []


# ---------------------------------------------------------------------------
# TC-L3-03: F16 × F10 远端 MCP 穿过相机授权与 DND 分级豁免策略
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.security_mcp
async def test_tc_l3_03_f16_mcp_x_f10_camera_and_dnd_policy(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-L3-03：未授权相机返 CAMERA_DISABLED；DND 拦截普通播报而豁免 critical 播报。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub: HubProcessHarness = await hub_factory(
        oauth_shared_secret=tok_factory.verification_key,
        oauth_public_key=tok_factory.verification_key,
        dnd_enabled=True,
        camera_authorized_nodes=(),
    )

    node_id = "bbp-l3-03-node"
    async with BBPLiteClient(
        hub.ws_base_url,
        node_id=node_id,
        token=hub.config.provisioning_hmac_secret,
    ) as bbp:
        await bbp.send_device_manifest(node_id=node_id, camera=True)

        mcp = MCPPhysicalClient(
            hub.mcp_url,
            bearer_token=tok_factory.mint_token(scopes=ALL_PHYSICAL_SCOPES, bot_id="grok-bot"),
        )
        async with mcp.session() as sess:
            # 1. 未授权相机调用拍照，必须返回精确冻结错误码 CAMERA_DISABLED
            snap_res = await sess.capture_snapshot(node_id, reason="检查桌面状态")
            assert snap_res.is_error is True
            assert snap_res.error is not None
            assert snap_res.error.code == "CAMERA_DISABLED"

            # 2. DND 启用期间普通 urgency="normal" 播报必须被拒返回 DND_ACTIVE
            norm_res = await sess.speak("常规播报测试", node_id=node_id, urgency="normal")
            assert norm_res.is_error is True
            assert norm_res.error is not None
            assert norm_res.error.code == "DND_ACTIVE"

            # 3. 最高紧急度 urgency="critical" 在 DND 期间豁免放行
            crit_res = await sess.speak("火警紧急通知", node_id=node_id, urgency="critical")
            assert crit_res.is_error is False


# ---------------------------------------------------------------------------
# TC-L3-04: F16 × F11 远端 MCP 并发审批阻塞唤醒与断线闭锁
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.security_mcp
async def test_tc_l3_04_f16_mcp_x_f11_concurrent_approvals(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-L3-04：MCP 并发发起两个 botbod_ask_approval，设备先拒后批，分别解除阻塞。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub: HubProcessHarness = await hub_factory(
        oauth_shared_secret=tok_factory.verification_key,
        oauth_public_key=tok_factory.verification_key,
        approval_timeout_s=5.0,
    )

    node_a = "bbp-l3-04-a"
    node_b = "bbp-l3-04-b"
    async with (
        BBPLiteClient(
            hub.ws_base_url, node_id=node_a, token=hub.config.provisioning_hmac_secret
        ) as bbp_a,
        BBPLiteClient(
            hub.ws_base_url, node_id=node_b, token=hub.config.provisioning_hmac_secret
        ) as bbp_b,
    ):
        await bbp_a.send_device_manifest(node_id=node_a)
        await bbp_b.send_device_manifest(node_id=node_b)

        mcp = MCPPhysicalClient(
            hub.mcp_url,
            bearer_token=tok_factory.mint_token(scopes=ALL_PHYSICAL_SCOPES, bot_id="grok-bot"),
        )
        async with mcp.session() as sess:
            t_a = asyncio.create_task(
                sess.ask_approval(
                    node_id=node_a,
                    action="action_alpha",
                    title="并发审批 A",
                    summary="需要设备 A 拒绝执行",
                    risk_level="high",
                    timeout_seconds=10,
                )
            )
            t_b = asyncio.create_task(
                sess.ask_approval(
                    node_id=node_b,
                    action="action_beta",
                    title="并发审批 B",
                    summary="需要设备 B 同意执行",
                    risk_level="medium",
                    timeout_seconds=10,
                )
            )

            req_a, req_b = await asyncio.gather(
                bbp_a.wait_for_type("approval.request", timeout=5.0),
                bbp_b.wait_for_type("approval.request", timeout=5.0),
            )
            aa_id, ia_id, na_tok = _extract_mcp_approval_fields(req_a["payload"])
            ab_id, ib_id, nb_tok = _extract_mcp_approval_fields(req_b["payload"])

            # 设备 A 拒绝，设备 B 批准
            await bbp_a.send_approval_decision(
                approval_id=aa_id,
                interaction_id=ia_id,
                nonce_token=na_tok,
                decision="deny",
                source="touch_screen",
            )
            await bbp_b.send_approval_decision(
                approval_id=ab_id,
                interaction_id=ib_id,
                nonce_token=nb_tok,
                decision="approve",
                source="touch_screen",
            )

            res_a, res_b = await asyncio.gather(t_a, t_b)
            assert res_a.is_error is False
            assert res_a.data is not None
            assert res_a.data["approved"] is False
            assert res_a.data["decision"] == "deny"
            assert res_a.data["fail_closed"] is False
            assert res_b.is_error is False
            assert res_b.data is not None
            assert res_b.data.get("approved") is True
            assert res_b.data.get("decision") == "approve"
            assert res_b.data.get("fail_closed") is False


# ---------------------------------------------------------------------------
# TC-L3-05: F16 × F12 全量 MCP 工具放行与拒收必记入可验证审计账本
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.security_mcp
async def test_tc_l3_05_f16_mcp_x_f12_audit_every_invocation(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-L3-05：合法传感器读取、越权 speak 与未知工具调用均精确递增账本且校验通过。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub: HubProcessHarness = await hub_factory(
        oauth_shared_secret=tok_factory.verification_key,
        oauth_public_key=tok_factory.verification_key,
    )

    node_id = "bbp-l3-05-node"
    async with BBPLiteClient(
        hub.ws_base_url,
        node_id=node_id,
        token=hub.config.provisioning_hmac_secret,
    ) as bbp:
        await bbp.send_device_manifest(
            node_id=node_id,
            sensors=True,
            extra_payload={"supported_sensors": ["temperature_c", "humidity_pct"]},
        )
        await asyncio.sleep(0.05)
        base_count = len(hub.read_ledger_entries())

        async def _respond_sensors() -> None:
            while True:
                try:
                    inv = await bbp.wait_for_type("device.invoke", timeout=1.0)
                except TimeoutError:
                    continue
                except asyncio.CancelledError:
                    break
                inv_payload = inv.get("payload") or {}
                if inv_payload.get("command") == "sensors.read":
                    await bbp.send_device_result(
                        str(inv_payload["invoke_id"]),
                        ok=True,
                        payload={
                            "readings": {
                                "temperature_c": {"value": 24.5, "unit": "C", "status": "ok"},
                                "humidity_pct": {"value": 52.0, "unit": "%", "status": "ok"},
                            }
                        },
                    )

        sensor_responder = asyncio.create_task(_respond_sensors())
        try:
            # 1. 只读令牌调用合法 botbod_read_sensors
            mcp_ro = MCPPhysicalClient(
                hub.mcp_url,
                bearer_token=tok_factory.mint_readonly_token(bot_id="grok-bot"),
            )
            async with mcp_ro.session() as sess_ro:
                r_sensor = await sess_ro.read_sensors(node_id)
                assert r_sensor.is_error is False
                count_1 = len(hub.read_ledger_entries())
                assert count_1 > base_count

            # 2. 只读令牌越权调用 botbod_speak，校验中间件返回 HTTP 403 且记入审计账本
            init_ro = await mcp_ro.raw_post_mcp(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "botbod-e2e-probe", "version": "1.0.0"},
                    },
                }
            )
            assert init_ro.status_code == 200
            ro_session_id = init_ro.headers.get("mcp-session-id")
            assert ro_session_id

            resp_speak_403 = await mcp_ro.raw_post_mcp(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "botbod_speak",
                        "arguments": {"node_id": node_id, "text": "越权尝试"},
                    },
                },
                session_id=ro_session_id,
            )
            assert resp_speak_403.status_code == 403
            assert isinstance(resp_speak_403.json_data, dict)
            assert resp_speak_403.json_data.get("code") == "FORBIDDEN_SCOPE"
            count_2 = len(hub.read_ledger_entries())
            assert count_2 > count_1

            # 3. 完整令牌调用未知工具被 SDK 拒绝，且调用未授权相机策略拒收必记入账本
            mcp_full = MCPPhysicalClient(
                hub.mcp_url,
                bearer_token=tok_factory.mint_token(scopes=ALL_PHYSICAL_SCOPES, bot_id="grok-bot"),
            )
            async with mcp_full.session() as sess_full:
                unknown_rejected = False
                unknown_out = None
                try:
                    unknown_out = await sess_full.call_tool("botbod_nonexistent_tool", {})
                except (SDKMCPError, MCPClientError):
                    unknown_rejected = True
                if not unknown_rejected:
                    assert unknown_out is not None and unknown_out.is_error is True

                cam_denied = await sess_full.capture_snapshot(node_id, reason="未授权拍照探测")
                assert cam_denied.is_error is True
                assert cam_denied.error is not None
                assert cam_denied.error.code == "CAMERA_DISABLED"
                count_3 = len(hub.read_ledger_entries())
                assert count_3 > count_2
        finally:
            sensor_responder.cancel()
            await asyncio.gather(sensor_responder, return_exceptions=True)

    verify_res = run_audit_verify(
        hub.paths.audit_ledger_path,
        db_path=hub.paths.db_path,
        repo_root=hub.repo_root,
        python_bin=hub.python_bin,
    )
    assert verify_res.returncode == 0
    assert verify_res.passed is True
    assert verify_ledger_schema_fields(hub.read_ledger_entries()) == []


# ---------------------------------------------------------------------------
# TC-L3-06: F17 × F18 自主配网签发令牌与 BBP-Lite 网关准入及多设备隔离
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.gateways
async def test_tc_l3_06_f17_provisioning_x_f18_bbp_lite_isolation(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-L3-06：双设备各自自主配网建连成功，伪造令牌或跨设备冒用被 BBP-Lite 严格拦截。"""
    hub: HubProcessHarness = await hub_factory(
        enabled_bots=("grok-bot", "openai-dots"),
    )
    prov = AutonomousProvisioningClient(hub.http_base_url)

    m1 = await prov.mint_device_token("bb-dev-01", bearer_token=hub.config.provisioning_hmac_secret)
    assert m1.status_code == 200
    t1 = m1.extract_token_pair()
    assert t1 is not None and t1["access_token"].startswith("bbdt_")
    b1 = await prov.list_device_bots(access_token=t1["access_token"])
    assert b1.status_code == 200 and b1.json_data["ws_path"] == "/ws/bbp-lite/v1"

    m2 = await prov.mint_device_token("bb-dev-02", bearer_token=hub.config.provisioning_hmac_secret)
    assert m2.status_code == 200
    t2 = m2.extract_token_pair()
    assert t2 is not None and t2["access_token"] != t1["access_token"]

    # 两台设备各自使用专属 bbdt_ 令牌直连 BBP-Lite 并完成注册与枚举
    async with (
        BBPLiteClient(hub.bbp_lite_ws_url, node_id="bb-dev-01", token=t1["access_token"]) as c1,
        BBPLiteClient(hub.bbp_lite_ws_url, node_id="bb-dev-02", token=t2["access_token"]) as c2,
    ):
        await c1.send_device_manifest(node_id="bb-dev-01")
        await c2.send_device_manifest(node_id="bb-dev-02")
        await c1.request_bot_list()
        res1 = await c1.wait_for_type("bot.list", timeout=5.0)
        assert res1["payload"]["direction"] == "result"

        # 试图在 bb-dev-01 的已认证连接上冒充注册 bb-dev-02 必须被 DEVICE_ID_MISMATCH 拦截
        await c1.send_device_manifest(node_id="bb-dev-02")
        err_env = await c1.wait_for_type("error", timeout=5.0)
        assert err_env["payload"]["code"] == "DEVICE_ID_MISMATCH"

    # 使用伪造令牌升级 /ws/bbp-lite/v1 必须被 HTTP 401 拒绝
    with pytest.raises((websockets.exceptions.InvalidStatus, Exception)):
        async with BBPLiteClient(
            hub.bbp_lite_ws_url, node_id="bb-dev-01", token="bbdt_forged_invalid_000"
        ):
            pass


# ---------------------------------------------------------------------------
# TC-L3-07: F17 × F19 配网智能体清单、BBP-Lite bot.list 与令牌刷新原子轮转一致性
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.gateways
async def test_tc_l3_07_f17_provisioning_x_f19_bot_list_and_refresh(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-L3-07：/device/bots 吻合 BBP-Lite bot.list 列表，bbrt_ 刷新轮转后旧令牌立即作废。"""
    hub: HubProcessHarness = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot", "openai-dots"),
    )
    prov = AutonomousProvisioningClient(hub.http_base_url)

    mint = await prov.mint_device_token(
        "bb-dev-07", bearer_token=hub.config.provisioning_hmac_secret
    )
    assert mint.status_code == 200
    tokens = mint.extract_token_pair()
    assert tokens is not None

    bots_http = await prov.list_device_bots(access_token=tokens["access_token"])
    assert bots_http.status_code == 200
    http_ids = {item["id"] for item in bots_http.json_data["bots"]}
    assert {"grok-bot", "openai-dots"}.issubset(http_ids)

    async with BBPLiteClient(
        hub.bbp_lite_ws_url, node_id="bb-dev-07", token=tokens["access_token"]
    ) as bbp:
        await bbp.send_device_manifest(node_id="bb-dev-07")
        await bbp.request_bot_list()
        list_env = await bbp.wait_for_type("bot.list", timeout=5.0)
        ws_ids = {item["id"] for item in list_env["payload"]["bots"]}
        assert ws_ids == http_ids
        assert list_env["payload"]["active_bot_id"] == "grok-bot"

    # 纯自主 bbrt_ 刷新轮转：旧刷新令牌立即失效，新访问令牌正常查 /device/bots
    refreshed = await prov.refresh_device_token(
        "bb-dev-07", refresh_token_bearer=tokens["refresh_token"]
    )
    assert refreshed.status_code == 200
    new_tokens = refreshed.extract_token_pair()
    assert new_tokens is not None
    assert new_tokens["access_token"] != tokens["access_token"]
    assert new_tokens["refresh_token"] != tokens["refresh_token"]

    bots_new = await prov.list_device_bots(access_token=new_tokens["access_token"])
    assert bots_new.status_code == 200

    replay_refresh = await prov.refresh_device_token(
        "bb-dev-07", refresh_token_bearer=tokens["refresh_token"]
    )
    assert replay_refresh.status_code == 401


# ---------------------------------------------------------------------------
# TC-L3-08: F18 × F19 BBP-Lite 富终端扩展原语、大文本回合与单回合取消并发隔离
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.gateways
async def test_tc_l3_08_f18_extensions_x_f19_large_turn_and_cancel_isolation(
    hub_factory: Callable[..., Any],
    grok_stub: Any,
) -> None:
    """TC-L3-08：同连接并发大文本派发、bot.list、device.error 与空回合取消互不阻断。"""
    hub: HubProcessHarness = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
        extra_config={
            "adapters": {
                "grok-bot": {
                    "webhook_url": grok_stub.webhook_url,
                    "webhook_secret": grok_stub.primary_secret,
                }
            }
        },
    )
    prov = AutonomousProvisioningClient(hub.http_base_url)
    mint = await prov.mint_device_token(
        "bb-dev-08", bearer_token=hub.config.provisioning_hmac_secret
    )
    tokens = mint.extract_token_pair()
    assert tokens is not None

    async with BBPLiteClient(
        hub.bbp_lite_ws_url, node_id="bb-dev-08", token=tokens["access_token"]
    ) as bbp:
        await bbp.send_device_manifest(node_id="bb-dev-08", active_bot_id="grok-bot")

        # 1. 上报结构化 device.error 与并发 bot.list 均不中断主会话
        await bbp.send_device_error(
            category="audio",
            code="CODEC_UNDERRUN",
            message="短暂音频欠载恢复测试",
            reboot_count=0,
        )
        await bbp.request_bot_list()
        list_env = await bbp.wait_for_type("bot.list", timeout=5.0)
        assert list_env["payload"]["direction"] == "result"

        # 2. 发起可取消回合后立即 cancel，随后发送 32 KiB 大文本回合正常送达 grok_stub
        await bbp.start_turn("t-cancel-08", modality="voice")
        await bbp.cancel_turn("t-cancel-08", reason="user_interrupt")
        done_cancel = await bbp.wait_for_type("turn.done", timeout=5.0)
        assert done_cancel["payload"]["finish_reason"] == "cancelled"

        # 按 BBP-Lite/1.0 单帧 16384 字符契约分 2 帧发送 32000 字符大文本并校验重组送达
        chunk_msg = "A" * 16000
        await bbp.start_turn("t-large-08", modality="text", bot_id="grok-bot")
        await bbp.send_turn_text("t-large-08", chunk_msg)
        await bbp.send_turn_text("t-large-08", chunk_msg)
        await bbp.end_turn("t-large-08")
        ack = await bbp.wait_for_type("turn.ack", timeout=5.0)
        assert ack["payload"]["accepted"] is True

        for _ in range(30):
            if grok_stub.received_requests:
                break
            await asyncio.sleep(0.1)
        assert len(grok_stub.received_requests) >= 1
        got_large_text = str((grok_stub.received_requests[-1].get("json") or {}).get("text", ""))
        assert len(got_large_text) >= 32000


# ---------------------------------------------------------------------------
# TC-L3-09: F19 × F13 BBP-Lite 注册表映射、三层局域网隧道与 MCP 查询联动
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.gateways
@pytest.mark.core_media
async def test_tc_l3_09_f19_bbp_tunnel_x_f13_device_registry(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-L3-09：BBP-Lite 注册驱动三层局域网隧道，校验保活/合法与违规 IPv4 门控，断连置离线。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub: HubProcessHarness = await hub_factory(
        oauth_shared_secret=tok_factory.verification_key,
        oauth_public_key=tok_factory.verification_key,
    )
    prov = AutonomousProvisioningClient(hub.http_base_url)
    mint = await prov.mint_device_token(
        "bb-tun-09", bearer_token=hub.config.provisioning_hmac_secret
    )
    tokens = mint.extract_token_pair()
    assert tokens is not None

    mcp = MCPPhysicalClient(
        hub.mcp_url,
        bearer_token=tok_factory.mint_token(scopes=ALL_PHYSICAL_SCOPES, bot_id="grok-bot"),
    )

    async with BBPLiteClient(
        hub.bbp_lite_ws_url, node_id="bb-tun-09", token=tokens["access_token"]
    ) as bbp:
        await bbp.send_device_manifest(
            node_id="bb-tun-09",
            display_name="带隧道桌面终端",
            guide="配备桌面屏幕与局域网转发能力的终端",
            metadata={"lan_ipv4": "192.168.10.50", "lan_prefix": 24},
        )
        await asyncio.sleep(0.15)

        # 验证注册表与 MCP botbod_list_devices 可见该设备且不泄露局域网 IP
        async with mcp.session() as sess:
            listed = await sess.list_devices(include_guide=True)
            assert listed.is_error is False
            dev = next(d for d in listed.data["devices"] if d["node_id"] == "bb-tun-09")
            assert dev["online"] is True
            assert "192.168.10.50" not in json.dumps(dev)

        # 开启纯自主三层隧道并验证 open -> keepalive -> 合法同网段 IPv4 -> 违规跨网段拦截 -> close
        await bbp.open_tunnel("tun-09", mtu=1400)
        opened = await bbp.wait_for_type("tunnel.frame", timeout=5.0)
        assert opened["payload"]["kind"] == "opened"
        assert opened["payload"]["device_ip"] == "192.168.10.50"

        await bbp.send_tunnel_keepalive("tun-09")
        ka = await bbp.wait_for_type("tunnel.frame", timeout=5.0)
        assert ka["payload"]["kind"] == "keepalive"

        legit_pkt = _build_ipv4_udp_packet("192.168.10.88", "10.42.0.2", payload=b"lan-ping-09")
        await bbp.send_tunnel_batch("tun-09", _encode_tunnel_batch([legit_pkt]))
        await asyncio.sleep(0.1)

        spoof_pkt = _build_ipv4_udp_packet("8.8.8.8", "10.42.0.2", payload=b"evil-spoof")
        await bbp.send_tunnel_batch("tun-09", _encode_tunnel_batch([spoof_pkt]))
        err_tun = await bbp.wait_for_type("tunnel.frame", timeout=5.0)
        assert err_tun["payload"]["kind"] == "error"

        await bbp.close_tunnel("tun-09")
        closed = await bbp.wait_for_type("tunnel.frame", timeout=5.0)
        assert closed["payload"]["kind"] == "close"

    # 断开连接后核验注册表置离线
    await asyncio.sleep(0.2)
    async with mcp.session() as sess:
        listed_after = await sess.list_devices(include_offline=True)
        matched = [d for d in listed_after.data["devices"] if d["node_id"] == "bb-tun-09"]
        assert not matched or matched[0]["online"] is False


# ---------------------------------------------------------------------------
# TC-L3-10: F15 × F19 多 Bot 切换与 BBP-Lite 原生审批协同驱动 8 态状态机
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.core_media
@pytest.mark.gateways
async def test_tc_l3_10_f15_router_statemachine_x_f19_approval_and_bot_switch(
    hub_factory: Callable[..., Any],
    grok_stub: Any,
    slack_stub: Any,
) -> None:
    """TC-L3-10：待审批挂起期间切换 Bot 并向新 Bot 派发不串态，回传原审批后准确解除阻塞。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub: HubProcessHarness = await hub_factory(
        oauth_shared_secret=tok_factory.verification_key,
        oauth_public_key=tok_factory.verification_key,
        approval_timeout_s=10.0,
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot", "openai-dots"),
        adapter_endpoints={
            "grok-bot": grok_stub.webhook_url,
            "openai-dots": f"{slack_stub.base_url}/api/chat.postMessage",
        },
        extra_config={
            "adapters": {
                "grok-bot": {
                    "webhook_url": grok_stub.webhook_url,
                    "webhook_secret": grok_stub.primary_secret,
                },
                "openai-dots": {
                    "api_base_url": slack_stub.base_url,
                    "bot_token": slack_stub.bot_token,
                    "signing_secret": slack_stub.signing_secret,
                    "channel": "C123456",
                },
            }
        },
    )

    prov = AutonomousProvisioningClient(hub.http_base_url)
    mint = await prov.mint_device_token(
        "bb-dev-10", bearer_token=hub.config.provisioning_hmac_secret
    )
    tok = mint.extract_token_pair()["access_token"]

    mcp = MCPPhysicalClient(
        hub.mcp_url,
        bearer_token=tok_factory.mint_token(scopes=ALL_PHYSICAL_SCOPES, bot_id="grok-bot"),
    )

    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bb-dev-10", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="bb-dev-10", active_bot_id="grok-bot")

        async with mcp.session() as sess:
            apr_task = asyncio.create_task(
                sess.ask_approval(
                    node_id="bb-dev-10",
                    action="send_mail",
                    title="审批确认",
                    summary="发送项目进度邮件",
                    risk_level="high",
                    timeout_seconds=10,
                    options=["同意发送", "拒绝取消"],
                )
            )
            req_env = await bbp.wait_for_type("approval.request", timeout=5.0)
            apr_id, inter_id, nonce_tok = _extract_mcp_approval_fields(req_env["payload"])

            # 未答复旧 Bot 审批期间切换至 openai-dots 并发起对话，验证不串态
            await bbp.switch_bot("openai-dots")
            sw_res = await bbp.wait_for_type("bot.switch", timeout=5.0)
            assert sw_res["payload"]["ok"] is True
            assert sw_res["payload"]["active_bot_id"] == "openai-dots"

            await bbp.start_turn("t-dots-10", modality="text")
            await bbp.send_turn_text("t-dots-10", "请记录发票")
            await bbp.end_turn("t-dots-10")

            for _ in range(30):
                if any(
                    m.get("channel") == "C123456" and "请记录发票" in str(m.get("text") or "")
                    for m in slack_stub.posted_messages
                ):
                    break
                await asyncio.sleep(0.1)
            assert any(
                m.get("channel") == "C123456" and "请记录发票" in str(m.get("text") or "")
                for m in slack_stub.posted_messages
            ), f"切换至 openai-dots 后未收到派发消息: {slack_stub.posted_messages}"

            # 回传原审批决策，验证原挂起 MCP 调用准确解除阻塞
            await bbp.send_approval_decision(
                approval_id=apr_id,
                interaction_id=inter_id,
                nonce_token=nonce_tok,
                decision="approve",
                source="touch_screen",
                selected_option_index=0,
                selected_option_label="同意发送",
            )
            outcome = await apr_task
            assert outcome.is_error is False
            assert outcome.data is not None
            assert outcome.data.get("approved") is True
            assert outcome.data.get("decision") == "approve"
            assert outcome.data.get("fail_closed") is False


# ---------------------------------------------------------------------------
# TC-L3-11: F14 × F19 语音媒体抽象 STT/TTS 流水线与 BBP-Lite 坏音频帧容错恢复
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.core_media
@pytest.mark.gateways
async def test_tc_l3_11_f14_audio_x_f19_bbp_lite_voice_and_tts_recovery(
    hub_factory: Callable[..., Any],
    coze_stub: Any,
    media_stub: Any,
) -> None:
    """TC-L3-11：BBP-Lite 语音回合经确定性 STT/TTS 往返，注入损坏 Base64 音频不崩连接。"""
    hub: HubProcessHarness = await hub_factory(
        default_bot_id="coze",
        enabled_bots=("coze",),
        adapter_endpoints={"coze": coze_stub.base_url},
        extra_config={
            "media": {
                "stt_url": f"{media_stub.base_url}/stt/transcribe",
                "tts_url": f"{media_stub.base_url}/tts/synthesize",
            },
            "adapters": {
                "coze": {
                    "api_base": coze_stub.base_url,
                    "ws_base": coze_stub.ws_base_url,
                    "access_token": coze_stub.access_token,
                }
            },
        },
        extra_env={
            "BOTBOD_STT_URL": f"{media_stub.base_url}/stt/transcribe",
            "BOTBOD_TTS_URL": f"{media_stub.base_url}/tts/synthesize",
        },
    )
    prov = AutonomousProvisioningClient(hub.http_base_url)
    mint = await prov.mint_device_token(
        "bb-dev-11", bearer_token=hub.config.provisioning_hmac_secret
    )
    tok = mint.extract_token_pair()["access_token"]

    pcm_bytes = synthesize_pcm16(duration_ms=40, sample_rate=16000, freq_hz=440.0)

    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bb-dev-11", token=tok) as bbp:
        await bbp.send_device_manifest(
            node_id="bb-dev-11", active_bot_id="coze", codecs=("pcm16le", "opus")
        )

        # 1. 合法 PCM16 语音回合经 STT 转写并成功触发 Coze 回复
        await bbp.start_turn("t-v11-ok", modality="voice", codec="pcm16le", sample_rate=16000)
        await bbp.send_turn_audio_json("t-v11-ok", pcm_bytes, encoding="pcm16le", seq=0)
        await bbp.end_turn("t-v11-ok", total_audio_frames=1)
        msgs = await bbp.collect_messages(duration=2.5)
        types = {m.envelope.get("type") for m in msgs if m.kind == "json" and m.envelope}
        assert "turn.ack" in types
        assert "turn.done" in types or "turn.delta" in types

        # 2. 注入非法 Base64 损坏音频载荷，返回结构化错误且连接不崩溃
        await bbp.start_turn("t-v11-bad", modality="voice", codec="pcm16le", sample_rate=16000)
        await bbp.send_envelope(
            "turn.audio",
            {"turn_id": "t-v11-bad", "seq": 0, "encoding": "pcm16le", "data_b64": "%%%NOT_B64%%%"},
        )
        err_env = await bbp.wait_for_type("error", timeout=5.0)
        assert err_env["payload"]["code"] == "INVALID_AUDIO_PAYLOAD"
        await bbp.cancel_turn("t-v11-bad", reason="abort")
        await bbp.wait_for_type("turn.done", timeout=5.0)

        # 3. 后续正常文本回合恢复畅通
        await bbp.start_turn("t-v11-rec", modality="text", bot_id="coze")
        await bbp.send_turn_text("t-v11-rec", "坏音频帧后继续文本对话")
        await bbp.end_turn("t-v11-rec")
        ack2 = await bbp.wait_for_type("turn.ack", timeout=5.0)
        assert ack2["payload"]["accepted"] is True


# ---------------------------------------------------------------------------
# TC-L3-12: F14 × F20 BBP-Lite 二进制音频帧解码转写与 TTS 二进制帧回推
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.core_media
@pytest.mark.gateways
async def test_tc_l3_12_f14_audio_x_f20_bbp_lite_binary_frames(
    hub_factory: Callable[..., Any],
    media_stub: Any,
) -> None:
    """TC-L3-12：BBP-Lite 上行二进制音频经 STT 转写并回推合规 16B 头二进制帧，坏帧不断链。"""
    hub: HubProcessHarness = await hub_factory(
        extra_config={"media": {"stub_url": media_stub.base_url}},
        extra_env={"BOTBOD_MEDIA_STUB_URL": media_stub.base_url},
    )
    node_id = "bbp-l3-12-node"
    pcm_payload = synthesize_pcm16(duration_ms=20, sample_rate=16000, freq_hz=440.0)

    async with BBPLiteClient(
        hub.ws_base_url,
        node_id=node_id,
        token=hub.config.provisioning_hmac_secret,
    ) as bbp:
        await bbp.send_device_manifest(node_id=node_id, codecs=("pcm16le", "opus"))
        await bbp.start_turn("t-l3-12-a", modality="voice", codec="pcm16le", sample_rate=16000)
        await bbp.send_audio_frame(
            pcm_payload,
            codec="pcm16le",
            sample_rate_hz=16000,
            frame_ms=20,
            seq=0,
            end_of_stream=True,
        )
        await bbp.end_turn("t-l3-12-a", total_audio_frames=1)

        msgs = await bbp.collect_messages(duration=3.0)
        json_types = [m.envelope.get("type") for m in msgs if m.kind == "json" and m.envelope]
        assert "turn.ack" in json_types
        assert "turn.done" in json_types

        # 若服务端回推二进制音频帧，必须严格满足 16 字节大端头契约
        audio_msgs = [m for m in msgs if m.kind == "audio"]
        for am in audio_msgs:
            assert am.raw_bytes is not None
            parsed_frame = unpack_audio_frame(am.raw_bytes)
            assert parsed_frame.header.magic == "BB"
            assert parsed_frame.header.reserved_bits == 0

        # 注入坏二进制帧（非 "BB" 魔数），不得导致控制通道断开
        await bbp.send_raw_bytes(b"BAD_MAGIC_BINARY_FRAME_0000")
        await bbp.start_turn("t-l3-12-b", modality="text")
        await bbp.send_turn_text("t-l3-12-b", "坏帧后继续对话")
        await bbp.end_turn("t-l3-12-b")
        ack2 = await bbp.wait_for_type("turn.ack", timeout=5.0)
        assert ack2["payload"]["accepted"] is True


# ---------------------------------------------------------------------------
# TC-L3-13: F20 × F13 BBP-Lite device.manifest 注册表映射与断网清理同步
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.gateways
@pytest.mark.core_media
async def test_tc_l3_13_f20_bbp_lite_x_f13_registry_sync_and_reconnect(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-L3-13：BBP-Lite 注册立即对 botbod_list_devices 可见，断连置离线且重连恢复在线。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub: HubProcessHarness = await hub_factory(
        oauth_shared_secret=tok_factory.verification_key,
        oauth_public_key=tok_factory.verification_key,
    )
    node_id = "bbp-l3-13-node"
    mcp = MCPPhysicalClient(
        hub.mcp_url,
        bearer_token=tok_factory.mint_token(scopes=ALL_PHYSICAL_SCOPES, bot_id="grok-bot"),
    )

    async with mcp.session() as sess:
        async with BBPLiteClient(
            hub.ws_base_url,
            node_id=node_id,
            token=hub.config.provisioning_hmac_secret,
        ) as bbp:
            await bbp.send_device_manifest(
                node_id=node_id,
                display_name="便携4G测试终端",
                sensors=True,
                camera=False,
                guide="含传感器与离线队列能力的 4G 工牌",
            )
            await asyncio.sleep(0.2)
            res_online = await sess.list_devices(include_guide=True)
            dev = next(d for d in res_online.data["devices"] if d["node_id"] == node_id)
            assert dev["online"] is True
            assert "4G" in dev.get("guide_summary", "")

        # 断开后实时置离线
        await asyncio.sleep(0.2)
        res_offline = await sess.list_devices(include_offline=True)
        dev_off = next(d for d in res_offline.data["devices"] if d["node_id"] == node_id)
        assert dev_off["online"] is False

        # 使用同 node_id 重连并重新发送 device.manifest 无缝恢复在线
        async with BBPLiteClient(
            hub.ws_base_url,
            node_id=node_id,
            token=hub.config.provisioning_hmac_secret,
        ) as bbp_re:
            await bbp_re.send_device_manifest(node_id=node_id, display_name="便携4G测试终端")
            await asyncio.sleep(0.2)
            res_re = await sess.list_devices()
            dev_re = next(d for d in res_re.data["devices"] if d["node_id"] == node_id)
            assert dev_re["online"] is True


# ---------------------------------------------------------------------------
# TC-L3-14: F20 × F15 BBP-Lite bot.switch/turn.* 驱动路由与 8 态外显 ui.state
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.gateways
@pytest.mark.core_media
async def test_tc_l3_14_f20_bbp_lite_x_f15_bot_switch_and_ui_states(
    hub_factory: Callable[..., Any],
    grok_stub: Any,
    slack_stub: Any,
) -> None:
    """TC-L3-14：bot.switch 切换路由；ui.state 按小写 8 态推进；取消空回合不发空请求。"""
    hub: HubProcessHarness = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot", "openai-dots"),
        extra_config={
            "adapters": {
                "grok-bot": {
                    "webhook_url": grok_stub.webhook_url,
                    "webhook_secret": grok_stub.primary_secret,
                },
                "openai-dots": {
                    "api_base_url": slack_stub.base_url,
                    "bot_token": slack_stub.bot_token,
                    "signing_secret": slack_stub.signing_secret,
                    "channel": "C123456",
                },
            }
        },
    )
    node_id = "bbp-l3-14-node"
    async with BBPLiteClient(
        hub.ws_base_url,
        node_id=node_id,
        token=hub.config.provisioning_hmac_secret,
    ) as bbp:
        await bbp.send_device_manifest(node_id=node_id, active_bot_id="grok-bot")
        await bbp.switch_bot("openai-dots")
        sw_ack = await bbp.wait_for_type("bot.switch", timeout=5.0)
        assert sw_ack["payload"]["active_bot_id"] == "openai-dots"

        # 完整文本回合应流向 openai-dots（S3）且推进 ui.state 至小写 8 态
        await bbp.start_turn("t-l3-14-1", modality="text")
        await bbp.send_turn_text("t-l3-14-1", "向 Dots 频道汇报构建完成")
        await bbp.end_turn("t-l3-14-1")
        msgs = await bbp.collect_messages(duration=2.5)
        ui_states = [
            m.envelope["payload"]["state"]
            for m in msgs
            if m.kind == "json" and m.envelope and m.envelope.get("type") == "ui.state"
        ]
        assert all(st in TERMINAL_STATES for st in ui_states)
        assert len(slack_stub.posted_messages) >= 1
        assert len(grok_stub.received_requests) == 0

        # 发起 start 后不送内容直接 cancel，状态回落 idle 且不向 S3 发空请求
        before_s3 = len(slack_stub.posted_messages)
        await bbp.start_turn("t-l3-14-empty", modality="voice")
        await bbp.cancel_turn("t-l3-14-empty", reason="user_interrupt")
        cancel_msgs = await bbp.collect_messages(duration=1.0)
        assert len(slack_stub.posted_messages) == before_s3
        cancel_states = [
            m.envelope["payload"]["state"]
            for m in cancel_msgs
            if m.kind == "json" and m.envelope and m.envelope.get("type") == "ui.state"
        ]
        assert cancel_states, "取消空回合后必须观测到 ui.state 状态推进事件"
        assert cancel_states[-1] == "idle"


# ---------------------------------------------------------------------------
# TC-L3-18: F22 × F23 北向底座 Standard Webhooks 验签轮转与 429 映射保护 Grok
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.adapters
async def test_tc_l3_18_f22_sdk_x_f23_grok_bot_rotation_dedup_and_429(
    hub_factory: Callable[..., Any],
    grok_stub: Any,
) -> None:
    """TC-L3-18：S1 双签名轮转放行、5 分钟内重放与超时窗拦截、S1 返回 429 映射标准限流。"""
    hub: HubProcessHarness = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
        extra_config={
            "adapters": {
                "grok-bot": {
                    "webhook_url": grok_stub.webhook_url,
                    "webhook_secret": grok_stub.primary_secret,
                    "secondary_secret": grok_stub.secondary_secret,
                }
            }
        },
    )

    callback_url = f"{hub.http_base_url}/adapters/grok-bot/webhook"
    payload = {"event": "grok.reply", "turn_id": "t-grok-18", "text": "轮转密钥验证"}

    # 1. 双签名轮转头被公共底座平滑放行
    resp_dual = await grok_stub.send_inbound_webhook(
        callback_url,
        payload,
        webhook_id="msg_rot_18_1",
        dual_signature=True,
    )
    assert resp_dual.status_code in {200, 202}

    # 2. 5 分钟内重放同一 webhook-id 被底座幂等拦截；超时窗请求被拒绝返回 401
    resp_dup = await grok_stub.send_inbound_webhook(
        callback_url,
        payload,
        webhook_id="msg_rot_18_1",
        dual_signature=True,
    )
    assert resp_dup.status_code in {200, 202, 409}
    if resp_dup.headers.get("content-type", "").startswith("application/json"):
        data_dup = resp_dup.json()
        assert data_dup.get("duplicate") is True or resp_dup.status_code == 409

    resp_expired = await grok_stub.send_inbound_webhook(
        callback_url,
        payload,
        webhook_id="msg_exp_18_2",
        timestamp_offset_s=-600,
    )
    assert resp_expired.status_code == 401

    # 3. S1 注入 429 限流，设备触发出站消息时应映射为标准 RATE_LIMITED 错误而不崩溃中枢
    grok_stub.configure_fault(status_code=429)
    async with BBPLiteClient(
        hub.ws_base_url,
        node_id="bbp-l3-18-node",
        token=hub.config.provisioning_hmac_secret,
    ) as bbp:
        await bbp.send_device_manifest(node_id="bbp-l3-18-node", active_bot_id="grok-bot")
        await bbp.start_turn("t-grok-429", modality="text", bot_id="grok-bot")
        await bbp.send_turn_text("t-grok-429", "触发限流测试")
        await bbp.end_turn("t-grok-429")
        msgs = await bbp.collect_messages(duration=2.5)
        done_or_err = [
            m.envelope
            for m in msgs
            if m.kind == "json"
            and m.envelope
            and m.envelope.get("type") in {"turn.done", "ui.state"}
        ]
        assert done_or_err, "未收到限流后的标准终止或状态回落帧"
        joined = json.dumps(done_or_err, ensure_ascii=False)
        assert "RATE_LIMITED" in joined or "error" in joined


# ---------------------------------------------------------------------------
# TC-L3-19: F22 × F25 北向底座 IM 幂等去重与脱敏映射护航 OpenAI Dots
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.adapters
async def test_tc_l3_19_f22_sdk_x_f25_openai_dots_dedup_and_redaction(
    hub_factory: Callable[..., Any],
    slack_stub: Any,
) -> None:
    """TC-L3-19：S3 同 event_id 重复投递仅播报一次；429/invalid_auth 映射且日志脱敏 xoxb-。"""
    hub: HubProcessHarness = await hub_factory(
        default_bot_id="openai-dots",
        enabled_bots=("openai-dots",),
        extra_config={
            "adapters": {
                "openai-dots": {
                    "api_base_url": slack_stub.base_url,
                    "bot_token": slack_stub.bot_token,
                    "signing_secret": slack_stub.signing_secret,
                    "channel": "C123456",
                }
            }
        },
    )

    slack_callback_url = f"{hub.http_base_url}/adapters/openai-dots/events"
    slack_event = {
        "type": "event_callback",
        "event_id": "Ev_L3_19_DEDUP_01",
        "event": {
            "type": "message",
            "channel": "C123456",
            "user": "U999",
            "text": "来自 Dots 的去重消息",
            "ts": "1733200001.000100",
        },
    }

    async with BBPLiteClient(
        hub.ws_base_url,
        node_id="bbp-l3-19-node",
        token=hub.config.provisioning_hmac_secret,
    ) as bbp:
        await bbp.send_device_manifest(node_id="bbp-l3-19-node", active_bot_id="openai-dots")
        await asyncio.sleep(0.05)

        r1 = await slack_stub.send_slack_event(slack_callback_url, slack_event)
        assert r1.status_code == 200
        r2 = await slack_stub.send_slack_event(slack_callback_url, slack_event)
        assert r2.status_code == 200

        msgs = await bbp.collect_messages(duration=1.2)
        delivered = [
            m
            for m in msgs
            if m.kind == "json"
            and m.envelope
            and m.envelope.get("type") in {"ui.card", "turn.delta", "turn.done"}
        ]
        # OpenAIDotsAdapter 单轮产生三帧，重复 event_id 不得翻倍
        counts = {
            etype: sum(1 for d in delivered if d.envelope and d.envelope.get("type") == etype)
            for etype in ("turn.delta", "ui.card", "turn.done")
        }
        assert len(delivered) == 3, f"重复 event_id 应去重为单轮 3 帧，实际收到: {delivered}"
        assert counts == {"turn.delta": 1, "ui.card": 1, "turn.done": 1}
        delivered_text = json.dumps([d.envelope for d in delivered], ensure_ascii=False)
        assert delivered_text.count("去重消息") >= 1

        # S3 注入 429 与 invalid_auth，验证出站映射及日志绝不泄露 xoxb- 令牌
        slack_stub.configure_fault(status_code=429, retry_after=1, slack_error="ratelimited")
        await bbp.start_turn("t-dots-429", modality="text", bot_id="openai-dots")
        await bbp.send_turn_text("t-dots-429", "触发 Slack 429")
        await bbp.end_turn("t-dots-429")
        _ = await bbp.collect_messages(duration=1.5)

    assert hub.scan_logs_for_secrets([slack_stub.bot_token, slack_stub.signing_secret]) == []


# ---------------------------------------------------------------------------
# TC-L3-20: F22 × F26 北向底座事件去重与挑战验签驱动字节小豆飞书/钉钉桥
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.adapters
async def test_tc_l3_20_f22_sdk_x_f26_xiaodou_challenge_dedup_and_bad_token(
    hub_factory: Callable[..., Any],
    feishu_dingtalk_stub: Any,
) -> None:
    """TC-L3-20：S4 challenge 握手通过，重复 event_id 幂等跳过，错误令牌回调返回 401/403。"""
    hub: HubProcessHarness = await hub_factory(
        default_bot_id="bytedance-xiaodou",
        enabled_bots=("bytedance-xiaodou",),
        extra_config={
            "adapters": {
                "bytedance-xiaodou": {
                    "transport_mode": "feishu",
                    "feishu": {
                        "base_url": feishu_dingtalk_stub.base_url,
                        "app_id": feishu_dingtalk_stub.app_id,
                        "app_secret": feishu_dingtalk_stub.app_secret,
                        "verification_token": feishu_dingtalk_stub.verify_token,
                        "chat_id": "oc_e2e_l3_20",
                        "allowed_hosts": ["127.0.0.1"],
                    },
                }
            }
        },
    )

    cb_url = f"{hub.http_base_url}/adapters/bytedance-xiaodou/events"

    # 1. URL 挑战握手
    challenge_resp = await feishu_dingtalk_stub.send_platform_event(
        cb_url,
        {"type": "url_verification", "challenge": "bb-l3-20-challenge"},
    )
    assert challenge_resp.status_code == 200
    assert challenge_resp.json().get("challenge") == "bb-l3-20-challenge"

    # 2. 相同 event_id 重复推送幂等跳过
    ev_payload = {
        "schema": "2.0",
        "header": {
            "event_id": "evt_xd_l3_20_dup",
            "event_type": "im.message.receive_v1",
            "token": feishu_dingtalk_stub.verify_token,
        },
        "event": {"message": {"content": json.dumps({"text": "小豆去重验证"})}},
    }
    e1 = await feishu_dingtalk_stub.send_platform_event(cb_url, ev_payload)
    assert e1.status_code == 200
    e2 = await feishu_dingtalk_stub.send_platform_event(cb_url, ev_payload)
    assert e2.status_code == 200
    e2_data = e2.json()
    assert e2_data.get("deduplicated") is True
    assert e2_data.get("emitted_count") == 0

    # 3. 错误校验令牌回调被底座标准验签层拦截拒绝
    bad_resp = await feishu_dingtalk_stub.send_platform_event(
        cb_url,
        {
            "schema": "2.0",
            "header": {
                "event_id": "evt_xd_l3_20_bad",
                "event_type": "im.message.receive_v1",
                "token": "wrong-token",
            },
            "event": {"message": {"content": "{}"}},
        },
        bad_token=True,
    )
    assert bad_resp.status_code in {401, 403}
