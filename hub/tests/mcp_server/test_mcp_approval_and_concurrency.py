"""BotBod M2-5 物理审批阻塞闭环、超时/断线故障闭锁与多并发隔离测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from mcp_test_helpers import (
    DeviceResponderScript,
    TokenMintFactory,
    build_isolated_config,
    open_mcp_asgi_session,
    register_virtual_device,
    run_virtual_device_responder,
)

from botbod_hub.core.hub_core import HubCore
from botbod_hub.mcp_server import create_mcp_app, load_mcp_contracts


async def test_approval_all_terminal_decisions_and_options_widget(tmp_path: Path) -> None:
    """验证 approve、deny、cancelled 及 options 多选 7 键与 6 条 allOf 不变量。"""
    contracts = load_mcp_contracts()
    approval_validator = contracts.tools["botbod_ask_approval"].output_validator
    factory = TokenMintFactory(algorithm="HS256")
    node_id = "node-apr-all-01"
    cfg = build_isolated_config(
        tmp_path,
        oauth_public_key=factory.verification_key,
        approval_timeout_s=2.0,
    )
    core = HubCore(cfg)
    await core.startup()
    try:
        await register_virtual_device(core, node_id)
        mcp_app = create_mcp_app(core)

        async with mcp_app.router.lifespan_context(mcp_app):
            # 1. physical_button 同意
            s1 = DeviceResponderScript(
                approval_decision="approve", approval_source="physical_button"
            )
            async with run_virtual_device_responder(core, node_id=node_id, script=s1):
                async with open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess:
                    r1 = await sess.call_tool(
                        "botbod_ask_approval",
                        {
                            "node_id": node_id,
                            "action": "deploy_v1",
                            "title": "物理按键审批",
                            "summary": "部署版本 v1",
                            "risk_level": "high",
                        },
                    )
                    assert r1.is_error is False
                    out1 = r1.structured_content
                    assert out1["approved"] is True
                    assert out1["decision"] == "approve"
                    assert out1["source"] == "physical_button"
                    assert out1["fail_closed"] is False
                    approval_validator.validate(out1)

            # 2. touch_screen 拒绝 + cancelled
            for dec in ("deny", "cancelled"):
                s_rej = DeviceResponderScript(approval_decision=dec, approval_source="touch_screen")
                async with run_virtual_device_responder(core, node_id=node_id, script=s_rej):
                    async with open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess:
                        r_rej = await sess.call_tool(
                            "botbod_ask_approval",
                            {
                                "action": "delete_old",
                                "title": f"测试 {dec}",
                                "summary": "缺省 node_id 自动解析在线终端",
                                "risk_level": "medium",
                            },
                        )
                        assert r_rej.is_error is False
                        out_rej = r_rej.structured_content
                        assert out_rej["approved"] is False
                        assert out_rej["decision"] == dec
                        assert out_rej["source"] == "touch_screen"
                        assert out_rej["fail_closed"] is False
                        approval_validator.validate(out_rej)

            # 3. 多选项 options_widget
            s_opt = DeviceResponderScript(
                approval_decision="approve",
                approval_source="touch_widget",
                selected_option_index=1,
            )
            async with run_virtual_device_responder(core, node_id=node_id, script=s_opt):
                async with open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess:
                    r_opt = await sess.call_tool(
                        "botbod_ask_approval",
                        {
                            "node_id": node_id,
                            "action": "choose_target",
                            "title": "多选项审批",
                            "summary": "选择发布环境",
                            "risk_level": "low",
                            "options": ["灰度环境", "生产环境"],
                        },
                    )
                    assert r_opt.is_error is False
                    out_opt = r_opt.structured_content
                    assert out_opt["approved"] is True
                    assert out_opt["source"] == "options_widget"
                    approval_validator.validate(out_opt)
    finally:
        await core.shutdown()


async def test_approval_timeout_and_midflight_disconnect_fail_closed(tmp_path: Path) -> None:
    """验证审批等待超时与中途设备突然断线均立即解除阻塞并返回 fail_closed=True。"""
    contracts = load_mcp_contracts()
    approval_validator = contracts.tools["botbod_ask_approval"].output_validator
    factory = TokenMintFactory(algorithm="HS256")
    node_id = "node-apr-fc-01"
    cfg = build_isolated_config(
        tmp_path,
        oauth_public_key=factory.verification_key,
        approval_timeout_s=0.25,
    )
    core = HubCore(cfg)
    await core.startup()
    try:
        await register_virtual_device(core, node_id)
        mcp_app = create_mcp_app(core)

        async with mcp_app.router.lifespan_context(mcp_app):
            # 1. 设备静默不响应 -> 短超时闭锁
            silent_script = DeviceResponderScript(approval_decision=lambda _p: None)
            async with run_virtual_device_responder(core, node_id=node_id, script=silent_script):
                async with open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess:
                    r_to = await sess.call_tool(
                        "botbod_ask_approval",
                        {
                            "node_id": node_id,
                            "action": "timeout_action",
                            "title": "超时闭锁测试",
                            "summary": "等待超时必须故障闭锁",
                            "risk_level": "critical",
                        },
                    )
                    assert r_to.is_error is False
                    out_to = r_to.structured_content
                    assert out_to["approved"] is False
                    assert out_to["decision"] == "timeout"
                    assert out_to["source"] == "timeout_fail_closed"
                    assert out_to["fail_closed"] is True
                    approval_validator.validate(out_to)

            # 2. 等待期间设备突然断线 -> 立即解除阻塞并故障闭锁，绝不挂死
            disc_script = DeviceResponderScript(offline_on_approval=True)
            async with run_virtual_device_responder(core, node_id=node_id, script=disc_script):
                async with open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess:
                    r_disc = await asyncio.wait_for(
                        sess.call_tool(
                            "botbod_ask_approval",
                            {
                                "node_id": node_id,
                                "action": "disconnect_action",
                                "title": "断线闭锁测试",
                                "summary": "设备在审批期间离线",
                                "risk_level": "high",
                            },
                        ),
                        timeout=3.0,
                    )
                    assert r_disc.is_error is False
                    out_disc = r_disc.structured_content
                    assert out_disc["approved"] is False
                    assert out_disc["decision"] == "cancelled"
                    assert out_disc["source"] == "timeout_fail_closed"
                    assert out_disc["fail_closed"] is True
                    approval_validator.validate(out_disc)

            # 3. 设备已离线前置发起审批 -> 返回 is_error=True 且 code=DEVICE_OFFLINE
            async with open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess:
                r_off = await sess.call_tool(
                    "botbod_ask_approval",
                    {
                        "node_id": node_id,
                        "action": "offline_precheck",
                        "title": "离线前置测试",
                        "summary": "离线不得弹窗",
                        "risk_level": "high",
                    },
                )
                assert r_off.is_error is True
                assert r_off.structured_content["code"] == "DEVICE_OFFLINE"
                contracts.error_validator.validate(r_off.structured_content)

                # 缺省 node_id 且授权设备存在但全部离线 -> 亦精确返回 DEVICE_OFFLINE
                r_off_def = await sess.call_tool(
                    "botbod_ask_approval",
                    {
                        "action": "offline_default",
                        "title": "缺省节点全离线",
                        "summary": "无在线设备",
                        "risk_level": "high",
                    },
                )
                assert r_off_def.is_error is True
                assert r_off_def.structured_content["code"] == "DEVICE_OFFLINE"

                # 指定未知节点 -> DEVICE_NOT_FOUND
                r_nf = await sess.call_tool(
                    "botbod_ask_approval",
                    {
                        "node_id": "nonexistent-node-99",
                        "action": "missing_node",
                        "title": "未知节点",
                        "summary": "不存在",
                        "risk_level": "low",
                    },
                )
                assert r_nf.is_error is True
                assert r_nf.structured_content["code"] == "DEVICE_NOT_FOUND"
    finally:
        await core.shutdown()


async def test_concurrent_multi_device_and_same_node_approvals_isolated(tmp_path: Path) -> None:
    """并发多设备与同节点多笔阻塞审批隔离：node-b 断线绝不误杀 node-a 且各自独立。"""
    contracts = load_mcp_contracts()
    approval_validator = contracts.tools["botbod_ask_approval"].output_validator
    factory = TokenMintFactory(algorithm="HS256")
    cfg = build_isolated_config(
        tmp_path,
        oauth_public_key=factory.verification_key,
        approval_timeout_s=5.0,
    )
    core = HubCore(cfg)
    await core.startup()
    try:
        await register_virtual_device(core, "node-a")
        await register_virtual_device(core, "node-b")
        mcp_app = create_mcp_app(core)

        sub = core.subscribe_events()
        prompts_by_node: dict[str, list[dict[str, Any]]] = {"node-a": [], "node-b": []}

        async def _manual_driver() -> None:
            while True:
                try:
                    ev = await sub.get(timeout=0.5)
                except TimeoutError:
                    continue
                except asyncio.CancelledError:
                    break
                if ev.event_type == "approval_prompt" and ev.node_id in prompts_by_node:
                    prompts_by_node[ev.node_id].append(dict(ev.payload))

        drv_task = asyncio.create_task(_manual_driver())
        try:
            async with mcp_app.router.lifespan_context(mcp_app):
                async with (
                    open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess_a1,
                    open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess_a2,
                    open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess_b,
                ):
                    t_a1 = asyncio.create_task(
                        sess_a1.call_tool(
                            "botbod_ask_approval",
                            {
                                "node_id": "node-a",
                                "action": "act_a1",
                                "title": "A1",
                                "summary": "A第一笔",
                                "risk_level": "medium",
                            },
                        )
                    )
                    t_a2 = asyncio.create_task(
                        sess_a2.call_tool(
                            "botbod_ask_approval",
                            {
                                "node_id": "node-a",
                                "action": "act_a2",
                                "title": "A2",
                                "summary": "A第二笔",
                                "risk_level": "high",
                            },
                        )
                    )
                    t_b = asyncio.create_task(
                        sess_b.call_tool(
                            "botbod_ask_approval",
                            {
                                "node_id": "node-b",
                                "action": "act_b",
                                "title": "B1",
                                "summary": "B审批",
                                "risk_level": "high",
                            },
                        )
                    )

                    # 等待三笔审批均抵达事件总线
                    for _ in range(50):
                        if (
                            len(prompts_by_node["node-a"]) == 2
                            and len(prompts_by_node["node-b"]) == 1
                        ):
                            break
                        await asyncio.sleep(0.05)

                    assert len(prompts_by_node["node-a"]) == 2
                    assert len(prompts_by_node["node-b"]) == 1

                    # 先让 node-b 断线，验证 node-b 立即闭锁而 node-a 两笔挂起不受波及
                    core.registry.set_offline("node-b", reason="node_b_drop")
                    res_b = await asyncio.wait_for(t_b, timeout=2.0)
                    assert res_b.is_error is False
                    assert res_b.structured_content["approved"] is False
                    assert res_b.structured_content["decision"] == "cancelled"
                    assert res_b.structured_content["fail_closed"] is True
                    approval_validator.validate(res_b.structured_content)

                    # 在 node-a 上乱序裁决：先拒绝第一笔，再同意第二笔
                    p_by_action = {p["action"]: p for p in prompts_by_node["node-a"]}
                    p_a1 = p_by_action["act_a1"]
                    p_a2 = p_by_action["act_a2"]

                    await core.submit_approval_decision(
                        approval_id=p_a1["approval_id"],
                        node_id="node-a",
                        decision="deny",
                        interaction_id=p_a1["interaction_id"],
                        nonce_token=p_a1["nonce_token"],
                        source="physical_button",
                    )
                    await core.submit_approval_decision(
                        approval_id=p_a2["approval_id"],
                        node_id="node-a",
                        decision="approve",
                        interaction_id=p_a2["interaction_id"],
                        nonce_token=p_a2["nonce_token"],
                        source="touch_screen",
                    )

                    res_a1, res_a2 = await asyncio.gather(t_a1, t_a2)
                    assert res_a1.structured_content["approval_id"] == p_a1["approval_id"]
                    assert res_a1.structured_content["approved"] is False
                    assert res_a1.structured_content["decision"] == "deny"
                    approval_validator.validate(res_a1.structured_content)

                    assert res_a2.structured_content["approval_id"] == p_a2["approval_id"]
                    assert res_a2.structured_content["approved"] is True
                    assert res_a2.structured_content["decision"] == "approve"
                    approval_validator.validate(res_a2.structured_content)
        finally:
            drv_task.cancel()
            await asyncio.gather(drv_task, return_exceptions=True)
            sub.close()
    finally:
        await core.shutdown()
