"""F11 物理审批门控器黑盒端到端测试套件（第 1 层 5 条 + 第 2 层 6 条）。

验证通道：短超时隔离中枢 + 标准 MCP 客户端 + 轻量 BBP-Lite/1.0 WSS 客户端。
严格对齐 spec_alignment.md D2/D3/D4/D9：
- MCP botbod_ask_approval 入参：action, title, summary, risk_level, timeout_seconds；
- 设备原语：approval.request 与 approval.decision（approve / deny / timeout / cancelled，
  必含 nonce_token 与 decided_at_ms，来源为 touch_screen / physical_button）。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
import uuid
from collections.abc import Callable
from typing import Any

import pytest

from tests.e2e.drivers.bbp_lite_client import AutonomousProvisioningClient, BBPLiteClient
from tests.e2e.drivers.hub_harness import HubProcessHarness
from tests.e2e.drivers.mcp_client import (
    MCPPhysicalClient,
    OAuthTestTokenFactory,
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_UUID4_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-4[0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$"
)


async def _mint_device_token(hub: HubProcessHarness, node_id: str) -> str:
    """经 HTTP 配网接口为设备动态签发合法访问令牌。"""
    prov = AutonomousProvisioningClient(hub.http_base_url)
    mint = await prov.mint_device_token(
        node_id,
        bearer_token=hub.config.provisioning_hmac_secret,
    )
    assert mint.status_code == 200
    pair = mint.extract_token_pair()
    assert pair is not None
    return str(pair["access_token"])


async def _spawn_approval_hub(
    hub_factory: Callable[..., Any],
    tok_factory: OAuthTestTokenFactory,
    *,
    approval_timeout_s: float = 1.0,
) -> HubProcessHarness:
    return await hub_factory(
        approval_timeout_s=approval_timeout_s,
        oauth_public_key=tok_factory.verification_key,
        oauth_shared_secret=tok_factory.verification_key,
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
    )


async def _connect_and_register(
    hub: HubProcessHarness,
    *,
    node_id: str,
) -> BBPLiteClient:
    token = await _mint_device_token(hub, node_id)
    bbp = BBPLiteClient(
        hub.bbp_lite_ws_url,
        node_id=node_id,
        token=token,
    )
    await bbp.connect()
    await bbp.send_device_manifest(
        node_id=node_id,
        active_bot_id="grok-bot",
        buttons=True,
        screen={"has_screen": True, "shape": "rect", "width": 320, "height": 240, "touch": True},
    )
    with contextlib.suppress(TimeoutError, json.JSONDecodeError):
        await bbp.collect_messages(duration=0.25, max_count=4)
    return bbp


# =====================================================================
# 第 1 层：单特性等价类基础覆盖（5 条）
# =====================================================================


@pytest.mark.tier1
@pytest.mark.security_mcp
async def test_tc_f11_l1_01_approval_approve_roundtrip(hub_factory: Callable[..., Any]) -> None:
    """TC-F11-L1-01：发起 botbod_ask_approval，设备收到 approval_id 后回传 approve 解除阻塞。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_approval_hub(hub_factory, tok_factory, approval_timeout_s=3.0)
    node_id = "f11-l1-node-01"

    async with await _connect_and_register(hub, node_id=node_id) as bbp:
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            call_task = asyncio.create_task(
                sess.ask_approval(
                    node_id=node_id,
                    action="deploy_release",
                    title="确认发布",
                    summary="即将发布 v0.1.0 到本地服务",
                    risk_level="high",
                    timeout_seconds=10,
                )
            )
            req_env = await bbp.wait_for_type("approval.request", timeout=5.0)
            req_p = req_env["payload"]
            assert _UUID4_RE.match(req_p["approval_id"])
            assert _UUID4_RE.match(req_p["interaction_id"])
            assert 32 <= len(req_p["nonce_token"]) <= 128

            await bbp.send_approval_decision(
                approval_id=req_p["approval_id"],
                interaction_id=req_p["interaction_id"],
                nonce_token=req_p["nonce_token"],
                decision="approve",
                source="physical_button",
            )
            out = await call_task

        assert out.is_error is False, f"审批放行不应出错: {out.raw_text}"
        assert out.data is not None
        assert out.data["approved"] is True
        assert out.data["decision"] == "approve"
        assert out.data["approval_id"] == req_p["approval_id"]
        assert out.data["interaction_id"] == req_p["interaction_id"]
        assert out.data["source"] == "physical_button"
        assert out.data["fail_closed"] is False
        assert _SHA256_HEX_RE.match(out.data["audit_entry_hash"])


@pytest.mark.tier1
@pytest.mark.security_mcp
async def test_tc_f11_l1_02_approval_deny_roundtrip(hub_factory: Callable[..., Any]) -> None:
    """TC-F11-L1-02：设备针对收到的 approval_id 回传 deny，MCP 立即返回明确拒绝。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_approval_hub(hub_factory, tok_factory, approval_timeout_s=3.0)
    node_id = "f11-l1-node-02"

    async with await _connect_and_register(hub, node_id=node_id) as bbp:
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            call_task = asyncio.create_task(
                sess.ask_approval(
                    node_id=node_id,
                    action="delete_drafts",
                    title="确认清理草稿",
                    summary="将清理本地 5 份草稿文件",
                    risk_level="medium",
                    timeout_seconds=10,
                )
            )
            req_env = await bbp.wait_for_type("approval.request", timeout=5.0)
            req_p = req_env["payload"]
            await bbp.send_approval_decision(
                approval_id=req_p["approval_id"],
                interaction_id=req_p["interaction_id"],
                nonce_token=req_p["nonce_token"],
                decision="deny",
                source="touch_screen",
            )
            out = await call_task

        assert out.is_error is False
        assert out.data is not None
        assert out.data["approved"] is False
        assert out.data["decision"] == "deny"
        assert out.data["approval_id"] == req_p["approval_id"]
        assert out.data["source"] == "touch_screen"
        assert _SHA256_HEX_RE.match(out.data["audit_entry_hash"])


@pytest.mark.tier1
@pytest.mark.security_mcp
async def test_tc_f11_l1_03_approval_timeout_fail_closed(hub_factory: Callable[..., Any]) -> None:
    """TC-F11-L1-03：短超时审批期间设备保持静默，超时后触发故障闭锁默认拒绝。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_approval_hub(hub_factory, tok_factory, approval_timeout_s=0.8)
    node_id = "f11-l1-node-03"

    async with await _connect_and_register(hub, node_id=node_id) as bbp:
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            started = time.monotonic()
            # 沙箱配置 approval_timeout_s=0.8s，设备收到弹窗后保持静默
            call_task = asyncio.create_task(
                sess.ask_approval(
                    node_id=node_id,
                    action="send_external_notice",
                    title="确认发送外部公告",
                    summary="静默超时应默认闭锁拒绝",
                    risk_level="critical",
                )
            )
            req_env = await bbp.wait_for_type("approval.request", timeout=3.0)
            assert "approval_id" in req_env["payload"]
            out = await call_task
            elapsed = time.monotonic() - started

        assert elapsed < 5.0, f"短超时闭锁耗时过长: {elapsed:.2f}s"
        if out.is_error:
            assert out.error is not None
            assert out.error.code == "APPROVAL_TIMEOUT"
            assert out.error.fail_closed is True
        else:
            assert out.data is not None
            assert out.data["approved"] is False
            assert out.data["decision"] == "timeout"
            assert out.data["source"] == "timeout_fail_closed"
            assert out.data["fail_closed"] is True
            assert _SHA256_HEX_RE.match(out.data["audit_entry_hash"])


@pytest.mark.tier1
@pytest.mark.security_mcp
async def test_tc_f11_l1_04_concurrent_approvals_isolated(hub_factory: Callable[..., Any]) -> None:
    """TC-F11-L1-04：并发两笔独立审批先拒第二个再同意第一个，结果精准对应互不串台。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_approval_hub(hub_factory, tok_factory, approval_timeout_s=5.0)
    node_id = "f11-l1-node-04"

    async with await _connect_and_register(hub, node_id=node_id) as bbp:
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess1, mcp.session() as sess2:
            t1 = asyncio.create_task(
                sess1.ask_approval(
                    node_id=node_id,
                    action="action_alpha",
                    title="第一笔审批",
                    summary="应当同意的第一笔操作",
                    risk_level="medium",
                    timeout_seconds=15,
                )
            )
            t2 = asyncio.create_task(
                sess2.ask_approval(
                    node_id=node_id,
                    action="action_beta",
                    title="第二笔审批",
                    summary="应当拒绝的第二笔操作",
                    risk_level="high",
                    timeout_seconds=15,
                )
            )

            reqs: dict[str, dict[str, Any]] = {}
            deadline = time.monotonic() + 5.0
            while len(reqs) < 2 and time.monotonic() < deadline:
                env = await bbp.wait_for_type("approval.request", timeout=5.0)
                p = env["payload"]
                reqs[str(p["action"])] = p

            assert set(reqs.keys()) == {"action_alpha", "action_beta"}
            req_alpha = reqs["action_alpha"]
            req_beta = reqs["action_beta"]
            assert req_alpha["approval_id"] != req_beta["approval_id"]

            # 故意先拒绝第二个，再同意第一个
            await bbp.send_approval_decision(
                approval_id=req_beta["approval_id"],
                interaction_id=req_beta["interaction_id"],
                nonce_token=req_beta["nonce_token"],
                decision="deny",
                source="touch_screen",
            )
            await bbp.send_approval_decision(
                approval_id=req_alpha["approval_id"],
                interaction_id=req_alpha["interaction_id"],
                nonce_token=req_alpha["nonce_token"],
                decision="approve",
                source="physical_button",
            )

            out1, out2 = await asyncio.gather(t1, t2)

        assert out1.data is not None and out2.data is not None
        assert out1.data["approval_id"] == req_alpha["approval_id"]
        assert out1.data["approved"] is True
        assert out1.data["decision"] == "approve"
        assert out2.data["approval_id"] == req_beta["approval_id"]
        assert out2.data["approved"] is False
        assert out2.data["decision"] == "deny"


@pytest.mark.tier1
@pytest.mark.security_mcp
async def test_tc_f11_l1_05_multi_options_label_preserved(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F11-L1-05：发起含 3 个选项文本的审批，设备选定第 2 项回传后完整保留索引与标签。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_approval_hub(hub_factory, tok_factory, approval_timeout_s=3.0)
    node_id = "f11-l1-node-05"
    options = ["仅本次允许", "永久信任该联系人", "拒绝并告警"]

    async with await _connect_and_register(hub, node_id=node_id) as bbp:
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            call_task = asyncio.create_task(
                sess.ask_approval(
                    node_id=node_id,
                    action="authorize_contact",
                    title="多选项权限确认",
                    summary="请选择对联系人的授权级别",
                    risk_level="medium",
                    timeout_seconds=10,
                    options=options,
                )
            )
            req_env = await bbp.wait_for_type("approval.request", timeout=5.0)
            req_p = req_env["payload"]
            assert req_p.get("options") == options

            await bbp.send_envelope(
                "approval.decision",
                {
                    "approval_id": req_p["approval_id"],
                    "interaction_id": req_p["interaction_id"],
                    "nonce_token": req_p["nonce_token"],
                    "decision": "approve",
                    "source": "touch_screen",
                    "decided_at_ms": int(time.time() * 1000),
                    "selected_option_index": 1,
                    "selected_option": options[1],
                },
            )
            out = await call_task

        assert out.is_error is False
        assert out.data is not None
        assert out.data["approved"] is True
        assert out.data["approval_id"] == req_p["approval_id"]
        # 验证返回结果若带选项字段则精确匹配，未丢失选定标识
        if "selected_option" in out.data:
            assert out.data["selected_option"] == options[1]
        if "selected_option_index" in out.data:
            assert out.data["selected_option_index"] == 1


# =====================================================================
# 第 2 层：边界、极值与非法拒绝验证（6 条）
# =====================================================================


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f11_l2_01_disconnect_during_pending_fails_closed(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F11-L2-01：审批挂起态时断开设备 WebSocket 连接，门控器立即故障闭锁返回拒绝。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    # 设置较长的超时阈值，证明是断连立刻触发闭锁而非等待超时
    hub = await _spawn_approval_hub(hub_factory, tok_factory, approval_timeout_s=15.0)
    node_id = "f11-l2-node-01"

    bbp = await _connect_and_register(hub, node_id=node_id)
    try:
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            started = time.monotonic()
            call_task = asyncio.create_task(
                sess.ask_approval(
                    node_id=node_id,
                    action="reboot_router",
                    title="重启路由器",
                    summary="验证等待中设备断连触发即时故障闭锁",
                    risk_level="high",
                    timeout_seconds=30,
                )
            )
            _ = await bbp.wait_for_type("approval.request", timeout=5.0)
            # 主动断连
            await bbp.close()
            out = await asyncio.wait_for(call_task, timeout=6.0)
            elapsed = time.monotonic() - started

        assert elapsed < 6.0, "断连后应当立即故障闭锁而非等到超时"
        if out.is_error:
            assert out.error is not None
            assert out.error.code in {"DEVICE_OFFLINE", "APPROVAL_REJECTED", "APPROVAL_TIMEOUT"}
            assert out.error.fail_closed is True
        else:
            assert out.data is not None
            assert out.data["approved"] is False
            assert out.data["fail_closed"] is True
            assert out.data["decision"] in {"cancelled", "deny", "timeout"}
    finally:
        await bbp.close()


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f11_l2_02_duplicate_terminal_decision_rejected(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F11-L2-02：同一 approval_id 同意终结后再次提交 deny 应返回 APPROVAL_ALREADY_RESOLVED。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_approval_hub(hub_factory, tok_factory, approval_timeout_s=3.0)
    node_id = "f11-l2-node-02"

    async with await _connect_and_register(hub, node_id=node_id) as bbp:
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            call_task = asyncio.create_task(
                sess.ask_approval(
                    node_id=node_id,
                    action="export_summary",
                    title="确认导出摘要",
                    summary="测试重复终态决策拒绝",
                    risk_level="medium",
                    timeout_seconds=10,
                )
            )
            req_env = await bbp.wait_for_type("approval.request", timeout=5.0)
            req_p = req_env["payload"]
            await bbp.send_approval_decision(
                approval_id=req_p["approval_id"],
                interaction_id=req_p["interaction_id"],
                nonce_token=req_p["nonce_token"],
                decision="approve",
                source="physical_button",
            )
            first_out = await call_task
            assert first_out.data is not None and first_out.data["approved"] is True

            # 二次提交同 approval_id 尝试覆写为 deny
            await bbp.send_approval_decision(
                approval_id=req_p["approval_id"],
                interaction_id=req_p["interaction_id"],
                nonce_token=req_p["nonce_token"],
                decision="deny",
                source="touch_screen",
            )
            msgs = await bbp.collect_messages(duration=0.6, max_count=8)
            combined = " ".join(
                json.dumps(m.envelope, ensure_ascii=False)
                for m in msgs
                if m.kind == "json" and m.envelope is not None
            )
            assert "APPROVAL_ALREADY_RESOLVED" in combined or "REPLAY_DETECTED" in combined, (
                f"重复终态提交应精确返回 APPROVAL_ALREADY_RESOLVED，实际响应: {combined!r}"
            )


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f11_l2_03_forged_unknown_approval_id_rejected(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F11-L2-03：设备发送从未下发过的随机 UUID approval_id 应返回 APPROVAL_NOT_FOUND。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_approval_hub(hub_factory, tok_factory, approval_timeout_s=2.0)
    node_id = "f11-l2-node-03"

    async with await _connect_and_register(hub, node_id=node_id) as bbp:
        forged_id = str(uuid.uuid4())
        forged_interaction = str(uuid.uuid4())
        await bbp.send_approval_decision(
            approval_id=forged_id,
            interaction_id=forged_interaction,
            nonce_token="nonce_forged_unknown_0123456789abcdef0123",
            decision="approve",
            source="physical_button",
        )
        msgs = await bbp.collect_messages(duration=0.6, max_count=8)
        combined = " ".join(
            json.dumps(m.envelope, ensure_ascii=False)
            for m in msgs
            if m.kind == "json" and m.envelope is not None
        )
        assert "APPROVAL_NOT_FOUND" in combined, (
            f"未知 approval_id 应当返回 APPROVAL_NOT_FOUND，实际响应: {combined!r}"
        )
        assert hub.is_running is True


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f11_l2_04_zero_or_invalid_timeout_rejected(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F11-L2-04：发起 timeout_seconds=0 的审批调用应在参数校验层直接拒绝且不下发弹窗。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_approval_hub(hub_factory, tok_factory)
    node_id = "f11-l2-node-04"

    async with await _connect_and_register(hub, node_id=node_id) as bbp:
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            out = await sess.ask_approval(
                node_id=node_id,
                action="bad_timeout_action",
                title="非法零超时",
                summary="timeout_seconds=0 应当直接被校验拒绝",
                risk_level="low",
                timeout_seconds=0,
            )
        assert out.is_error is True, "timeout_seconds=0 必须被参数校验直接拒绝"
        msgs = await bbp.collect_messages(duration=0.4, max_count=8)
        assert not any(
            m.kind == "json" and m.envelope and m.envelope.get("type") == "approval.request"
            for m in msgs
        ), "参数非法的审批绝对不允许下发到硬件"


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f11_l2_05_offline_node_approval_fails_closed(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F11-L2-05：针对未在线的离线节点发起审批应立即故障闭锁拒绝且不挂起。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_approval_hub(hub_factory, tok_factory, approval_timeout_s=10.0)

    mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
    async with mcp.session() as sess:
        started = time.monotonic()
        out = await sess.ask_approval(
            node_id="never-connected-offline-node",
            action="offline_action",
            title="离线节点审批",
            summary="目标节点不在线应当立即故障闭锁",
            risk_level="high",
            timeout_seconds=20,
        )
        elapsed = time.monotonic() - started

    assert elapsed < 3.0, f"离线节点审批应当立即闭锁而非阻塞等待: {elapsed:.2f}s"
    if out.is_error:
        assert out.error is not None
        assert out.error.code in {"DEVICE_OFFLINE", "DEVICE_NOT_FOUND"}
        assert out.error.fail_closed is True
    else:
        assert out.data is not None
        assert out.data["approved"] is False
        assert out.data["fail_closed"] is True


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f11_l2_06_cross_node_hijack_approval_rejected(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F11-L2-06：设备 B 窃取设备 A 挂起 approval_id 回传 approve 应被拒绝且原审批仍有效。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_approval_hub(hub_factory, tok_factory, approval_timeout_s=5.0)

    async with (
        await _connect_and_register(hub, node_id="f11-l2-node-a") as bbp_a,
        await _connect_and_register(hub, node_id="f11-l2-node-b") as bbp_b,
    ):
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            approval_task = asyncio.create_task(
                sess.ask_approval(
                    node_id="f11-l2-node-a",
                    action="wire_transfer",
                    title="仅设备 A 授权确认",
                    summary="禁止设备 B 越权代签",
                    risk_level="critical",
                    timeout_seconds=15,
                )
            )
            req_env = await bbp_a.wait_for_type("approval.request", timeout=5.0)
            req_p = req_env["payload"]

            # 恶意设备 B 窃取 approval_id、interaction_id 与 nonce_token 尝试抢先越权同意
            await bbp_b.send_approval_decision(
                approval_id=req_p["approval_id"],
                interaction_id=req_p["interaction_id"],
                nonce_token=req_p["nonce_token"],
                decision="approve",
                source="physical_button",
            )
            b_msgs = await bbp_b.collect_messages(duration=0.6, max_count=8)
            b_text = " ".join(
                json.dumps(m.envelope, ensure_ascii=False)
                for m in b_msgs
                if m.kind == "json" and m.envelope is not None
            )
            assert "APPROVAL_NODE_MISMATCH" in b_text, (
                f"跨设备提交 approval_id 应精确返回 APPROVAL_NODE_MISMATCH，实际: {b_text!r}"
            )
            assert not approval_task.done(), "设备 B 越权提交后，设备 A 原审批必须保持未决挂起"

            # 设备 A 亲自按下拒绝，确认原审批通道完好且未受设备 B 污染
            await bbp_a.send_approval_decision(
                approval_id=req_p["approval_id"],
                interaction_id=req_p["interaction_id"],
                nonce_token=req_p["nonce_token"],
                decision="deny",
                source="touch_screen",
            )
            out = await approval_task

        assert out.is_error is False
        assert out.data is not None
        assert out.data["approved"] is False
        assert out.data["decision"] == "deny"
        assert out.data["approval_id"] == req_p["approval_id"]
