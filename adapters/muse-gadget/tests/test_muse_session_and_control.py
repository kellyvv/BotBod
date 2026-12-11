"""MUSE 控制流 4B 小端分帧、15s 保活心跳、link.invoke 桥接、/fs/raw 防穿越与解绑测试。"""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import Any

import pytest
from _muse_test_harness import (
    LocalMuseNoiseServer,
    frame_control_json,
    make_mock_account_http_client,
)
from botbod_adapter_muse_gadget.adapter import MuseGadgetAdapter
from botbod_adapter_muse_gadget.config import MuseGadgetConfig
from botbod_adapter_muse_gadget.media_bridge import sanitize_vm_relative_path
from botbod_adapter_muse_gadget.reply_tracker import ReplyTracker
from botbod_adapter_muse_gadget.session import MuseSession
from botbod_adapter_sdk.errors import AdapterError, AdapterErrorCode
from botbod_adapter_sdk.models import (
    AgentLifecycleState,
    AsyncQueueEventSink,
    EventType,
)


@pytest.mark.asyncio
async def test_control_stream_keepalive_register_and_device_id_injection(
    tmp_path: Path,
    muse_noise_server: LocalMuseNoiseServer,
) -> None:
    """验证 service=6 控制流 4B 小端分帧、定时空帧保活、link.register 确认与 device_id 注入。"""
    cfg = MuseGadgetConfig.from_mapping(
        {
            "access_token": "acc_ctrl_1",
            "refresh_token": "hatch_refresh:ref_ctrl_1",
            "node_id": "homelink-112233",
            "api_url_v2": "http://127.0.0.1:18080",
            "noise_ws_url_override": muse_noise_server.ws_url,
            "credentials_state_path": str(tmp_path / "ctrl.json"),
            "control_keepalive_interval_s": 5.0,
        }
    )
    # 测试中通过调整实例属性加速验证心跳定时器发出 00000000 空帧
    cfg.control_keepalive_interval_s = 0.08  # type: ignore[misc]

    replies: list[tuple[str, str, bool]] = []
    tracker = ReplyTracker(on_reply=lambda m, t, d: replies.append((m, t, d)))
    session = MuseSession(
        config=cfg,
        node_id="homelink-112233",
        vm_id="vm-ctrl",
        vm_auth_token="vm_tok_ctrl",
        reply_tracker=tracker,
    )
    try:
        await session.connect()
        await asyncio.wait_for(session.registered_event.wait(), timeout=2.0)
        assert session.registered is True
        assert len(muse_noise_server.received_register_msgs) == 1
        reg_params = muse_noise_server.received_register_msgs[0]["params"]
        assert reg_params["node_id"] == "homelink-112233"
        # P1：默认声明全部 11 条非相机能力，未检测到已授权相机时绝不虚报 camera.capture
        cmds = reg_params["commands_v2"]
        for expected_cmd in (
            "device.guide",
            "display.show_card",
            "display.show_weather",
            "display.show_score",
            "display.show_image",
            "display.draw_url",
            "display.show_animation",
            "clock.set_timer",
            "clock.set_alarm",
            "clock.cancel_all",
            "device.health",
        ):
            assert expected_cmd in cmds
        assert "camera.capture" not in cmds

        # 验证收到至少一次 4 字节零长空帧保活
        await asyncio.wait_for(muse_noise_server.keepalive_event.wait(), timeout=2.0)
        assert muse_noise_server.received_control_keepalives >= 1

        # 测试对端下发粘包（零长帧 + 半包 + 尾包）正常拆包且不崩溃
        part1 = frame_control_json(None) + frame_control_json({"event": "noop.ping"})[:5]
        part2 = frame_control_json({"event": "noop.ping"})[5:]
        await muse_noise_server.push_control_raw(part1)
        await muse_noise_server.push_control_raw(part2)

        # 验证注册确认后 /chat/stream 自动注入 device_id == node_id
        await session.send_chat_stream({"message": "hi", "output_modality": "text"})
        assert muse_noise_server.received_chat_requests[-1]["device_id"] == "homelink-112233"
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_link_invoke_bridged_via_brand_neutral_botbod_tools_and_unpaired_handling(
    tmp_path: Path,
    muse_noise_server: LocalMuseNoiseServer,
) -> None:
    """link.invoke 全部走品牌中立 botbod_* 工具回填 link.result，link.unpaired 绝不发 offline。"""
    http = make_mock_account_http_client(
        valid_access_tokens={"acc_inv_1"},
        valid_refresh_tokens={},
    )
    adapter = MuseGadgetAdapter(
        {
            "access_token": "acc_inv_1",
            "refresh_token": "hatch_refresh:ref_inv_1",
            "node_id": "homelink-445566",
            "api_url_v2": "http://127.0.0.1:18080",
            "noise_ws_url_override": muse_noise_server.ws_url,
            "credentials_state_path": str(tmp_path / "inv.json"),
        },
        http_client=http,
    )
    sink = AsyncQueueEventSink()

    # 模拟中枢拦截 _ADAPTER_BRIDGED_MCP_TOOLS 并回填 resolve_device_invoke
    invoked_hub_commands: list[tuple[str, dict[str, Any]]] = []

    async def _hub_tool_bridge_loop() -> None:
        while True:
            ev = await sink.get()
            if ev.event_type != EventType.DEVICE_INVOKE:
                continue
            p = ev.to_abi_dict()["payload"]
            inv_id = p["invoke_id"]
            cmd = p["command"]
            params = p["params"]
            invoked_hub_commands.append((cmd, params))
            if cmd == "botbod_list_devices":
                await adapter.resolve_device_invoke(
                    inv_id,
                    {
                        "devices": [
                            {
                                "node_id": "esp32-01",
                                "online": True,
                                "has_camera": False,
                                "guide_summary": "Round 466x466 AMOLED",
                            }
                        ]
                    },
                )
            elif cmd == "botbod_show_card":
                await adapter.resolve_device_invoke(inv_id, {"shown": True, "card_id": "card-99"})
            elif cmd == "botbod_show_image":
                await adapter.resolve_device_invoke(
                    inv_id,
                    {
                        "ok": True,
                        "displayed": True,
                        "bytes": 1234,
                        "shown_for_ms": 8000,
                        "download_ms": 42,
                    },
                )
            elif cmd == "botbod_clear_display":
                await adapter.resolve_device_invoke(inv_id, {"ok": True, "restored": True})
            elif cmd == "botbod_clock_control":
                act = params.get("action")
                if act == "cancel_all":
                    await adapter.resolve_device_invoke(
                        inv_id, {"ok": True, "cancelled_count": 2, "source": "hub_hosted"}
                    )
                else:
                    await adapter.resolve_device_invoke(
                        inv_id,
                        {
                            "ok": True,
                            "alarm_id": "clk-1",
                            "trigger_at_unix_ms": 1765392060000,
                            "source": "hub_hosted",
                        },
                    )
            elif cmd == "botbod_read_sensors":
                await adapter.resolve_device_invoke(
                    inv_id,
                    {
                        "sensors": {
                            "battery_pct": 88,
                            "battery_mv": 4050,
                            "charging": True,
                            "usb_present": True,
                        }
                    },
                )
            elif cmd == "botbod_capture_snapshot":
                raw_jpg = b"\xff\xd8\xff\xe0test\xff\xd9"
                await adapter.resolve_device_invoke(
                    inv_id,
                    {
                        "ok": True,
                        "data_b64": base64.b64encode(raw_jpg).decode("ascii"),
                        "bytes": len(raw_jpg),
                    },
                )

    bridge_task = asyncio.create_task(_hub_tool_bridge_loop())
    try:
        await adapter.subscribe_events(sink)
        await asyncio.wait_for(muse_noise_server.register_received_event.wait(), timeout=3.0)
        await asyncio.sleep(0.05)

        muse_noise_server.vm_files["workspace/poster.jpg"] = b"\xff\xd8\xff\xe0img\xff\xd9"
        test_cases = [
            ("req-guide", "device.guide", {}),
            (
                "req-card",
                "display.show_card",
                {"label": "BRIEF", "title": "日程", "body": "10 点开会"},
            ),
            (
                "req-weather",
                "display.show_weather",
                {"condition": "Clear", "temperature": 22, "location": "Shanghai"},
            ),
            (
                "req-score",
                "display.show_score",
                {
                    "league": "NBA",
                    "away_team": "BOS",
                    "home_team": "LAL",
                    "away_score": 100,
                    "home_score": 98,
                },
            ),
            (
                "req-show-img",
                "display.show_image",
                {"path": "workspace/poster.jpg", "duration_ms": 9000},
            ),
            (
                "req-show-img-traversal",
                "display.show_image",
                {"path": "../etc/passwd"},
            ),
            (
                "req-draw-url",
                "display.draw_url",
                {"url": "https://cdn.example.com/pic.jpg", "duration_ms": 7000},
            ),
            ("req-anim", "display.show_animation", {"mode": "idle"}),
            ("req-timer", "clock.set_timer", {"seconds": 60, "label": "泡茶"}),
            ("req-alarm", "clock.set_alarm", {"hour": 7, "minute": 30, "label": "起床"}),
            ("req-cancel-all", "clock.cancel_all", {}),
            ("req-health", "device.health", {}),
            ("req-cam", "camera.capture", {"resolution": "640x480"}),
        ]
        for rid, cmd, params in test_cases:
            muse_noise_server.link_result_event.clear()
            await muse_noise_server.push_control_message(
                {"method": "link.invoke", "id": rid, "command": cmd, "params": params}
            )
            await asyncio.wait_for(muse_noise_server.link_result_event.wait(), timeout=3.0)

        by_id = {r["id"]: r for r in muse_noise_server.received_link_results}
        assert by_id["req-guide"]["ok"] is True
        assert "Round 466x466 AMOLED" in by_id["req-guide"]["payload"]["guide"]
        assert by_id["req-card"]["ok"] is True
        assert by_id["req-weather"]["ok"] is True
        assert by_id["req-score"]["ok"] is True
        assert by_id["req-show-img"]["ok"] is True
        assert by_id["req-show-img"]["payload"]["displayed"] is True
        assert by_id["req-show-img-traversal"]["ok"] is False
        assert by_id["req-show-img-traversal"]["error"]
        assert by_id["req-draw-url"]["ok"] is True
        assert by_id["req-draw-url"]["payload"]["download_ms"] == 42
        assert by_id["req-anim"]["ok"] is True
        assert by_id["req-anim"]["payload"]["restored"] is True
        assert by_id["req-timer"]["ok"] is True
        assert by_id["req-timer"]["payload"]["rings_at_ms"] == 1765392060000
        assert by_id["req-alarm"]["ok"] is True
        assert by_id["req-alarm"]["payload"]["rings_at_ms"] == 1765392060000
        assert by_id["req-cancel-all"]["ok"] is True
        assert by_id["req-cancel-all"]["payload"]["removed"] == 2
        assert by_id["req-health"]["ok"] is True
        assert by_id["req-health"]["payload"]["metrics"] == {
            "battery_pct": 88,
            "battery_mv": 4050,
            "charging": True,
            "usb_power": True,
        }
        assert by_id["req-cam"]["ok"] is True
        assert by_id["req-cam"]["payload"]["format"] == "jpeg-base64"

        # 确认 12 条指令全部走品牌中立 botbod_* 工具，且本地图严格传 data_b64 键名、卡片带 template
        assert [c[0] for c in invoked_hub_commands] == [
            "botbod_list_devices",
            "botbod_show_card",
            "botbod_show_card",
            "botbod_show_card",
            "botbod_show_image",
            "botbod_show_image",
            "botbod_clear_display",
            "botbod_clock_control",
            "botbod_clock_control",
            "botbod_clock_control",
            "botbod_read_sensors",
            "botbod_capture_snapshot",
        ]
        assert invoked_hub_commands[1][1]["template"] == "briefing"
        assert invoked_hub_commands[2][1]["template"] == "weather"
        assert invoked_hub_commands[3][1]["template"] == "score"
        assert "data_b64" in invoked_hub_commands[4][1]
        assert "url" not in invoked_hub_commands[4][1]
        assert invoked_hub_commands[5][1]["url"] == "https://cdn.example.com/pic.jpg"

        # 验证 device.guide 检测到已授权相机在线设备时自动重发 link.register 开放 camera.capture
        bridge_task.cancel()
        await asyncio.gather(bridge_task, return_exceptions=True)

        async def _cam_bridge_once() -> None:
            while True:
                ev = await sink.get()
                if ev.event_type != EventType.DEVICE_INVOKE:
                    continue
                p = ev.to_abi_dict()["payload"]
                if p["command"] == "botbod_list_devices":
                    await adapter.resolve_device_invoke(
                        p["invoke_id"],
                        {
                            "devices": [
                                {
                                    "node_id": "esp32-cam-01",
                                    "online": True,
                                    "has_camera": True,
                                    "camera_authorized": True,
                                    "guide_summary": "Camera Terminal",
                                }
                            ]
                        },
                    )
                    return

        cam_bridge = asyncio.create_task(_cam_bridge_once())
        muse_noise_server.link_result_event.clear()
        prev_reg_count = len(muse_noise_server.received_register_msgs)
        await muse_noise_server.push_control_message(
            {
                "method": "link.invoke",
                "id": "req-guide-cam",
                "command": "device.guide",
                "params": {},
            }
        )
        await asyncio.wait_for(muse_noise_server.link_result_event.wait(), timeout=3.0)
        await asyncio.wait_for(cam_bridge, timeout=2.0)
        assert len(muse_noise_server.received_register_msgs) == prev_reg_count + 1
        latest_cmds = muse_noise_server.received_register_msgs[-1]["params"]["commands_v2"]
        assert "camera.capture" in latest_cmds

        # 发送 link.unpaired 解绑通知 -> 触发 AUTH_INVALID + ERROR，绝不发 offline
        await muse_noise_server.push_control_message({"event": "link.unpaired"})
        await asyncio.sleep(0.15)
        events = sink.drain()
        assert any(
            e.event_type == EventType.TASK_ERROR
            and e.to_abi_dict()["payload"]["code"] == AdapterErrorCode.AUTH_INVALID.value
            for e in events
        )
        assert not any(
            e.event_type == EventType.AGENT_STATUS
            and e.to_abi_dict()["payload"]["state"] == AgentLifecycleState.OFFLINE.value
            for e in events
        )
    finally:
        bridge_task.cancel()
        await asyncio.gather(bridge_task, return_exceptions=True)
        await adapter.close()
        await http.aclose()


@pytest.mark.asyncio
async def test_fs_raw_path_traversal_blocked_and_valid_file_fetched(
    tmp_path: Path,
    muse_noise_server: LocalMuseNoiseServer,
) -> None:
    """/fs/raw/ 严格拦截绝对路径、..、空段、空字节与 URL 编码穿越，放行安全相对路径。"""
    for bad in (
        "",
        "   ",
        "/etc/passwd",
        "../secret.txt",
        "workspace/../secret.txt",
        "workspace/%2e%2e/secret.txt",
        "workspace/%252e%252e/secret.txt",
        "workspace//a.jpg",
        "workspace/a\x00.jpg",
        "workspace\\a.jpg",
    ):
        with pytest.raises(AdapterError) as exc_info:
            sanitize_vm_relative_path(bad)
        assert exc_info.value.code == AdapterErrorCode.INVALID_TURN_CONTEXT

    assert sanitize_vm_relative_path("workspace/my photo.jpg") == "workspace/my%20photo.jpg"

    muse_noise_server.vm_files["workspace/my%20photo.jpg"] = b"\xff\xd8\xff\xe0img\xff\xd9"
    cfg = MuseGadgetConfig.from_mapping(
        {
            "node_id": "homelink-778899",
            "api_url_v2": "http://127.0.0.1:18080",
            "noise_ws_url_override": muse_noise_server.ws_url,
            "credentials_state_path": str(tmp_path / "fs.json"),
        }
    )
    session = MuseSession(
        config=cfg,
        node_id="homelink-778899",
        vm_id="vm-fs",
        vm_auth_token="tok-fs",
        reply_tracker=ReplyTracker(on_reply=lambda _m, _t, _d: None),
    )
    try:
        await session.connect()
        blob = await session.fetch_vm_file("workspace/my photo.jpg")
        assert blob == b"\xff\xd8\xff\xe0img\xff\xd9"
    finally:
        await session.close()
