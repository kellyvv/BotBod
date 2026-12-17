"""第一阶段收口专项回归测试：固件传感器链路、云端会话持久化、部署边界与防 SSRF 远端助手拉取。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpcore
import httpx
import pytest
from fastapi.testclient import TestClient
from mcp.server.mcpserver import MCPServer

from botbod_hub.app import create_app
from botbod_hub.config import HubConfig, load_config
from botbod_hub.console.bootstrap import apply_auto_bootstrap
from botbod_hub.console.hot_reload import classify_bot_deployment_scope
from botbod_hub.core.hub_core import HubCore
from botbod_hub.core.memory import SessionMemoryStore
from botbod_hub.core.models import (
    OutboundEvent,
    TurnContext,
    TurnModality,
)
from botbod_hub.mcp_server.tools import (
    normalize_sensor_readings_payload,
    register_physical_tools,
)
from botbod_hub.northbridge.discovery import (
    _PinnedIpAsyncNetworkBackend,
    list_remote_assistants,
)
from botbod_hub.northbridge.drivers.http_declarative import HttpDeclarativeDriver
from botbod_hub.northbridge.factory import instantiate_northbridge_adapter
from botbod_hub.northbridge.recipes import get_default_recipe_registry
from botbod_hub.registry.models import DeviceProtocol
from botbod_hub.security.net_guard import NetGuardError


class _RecordingSink:
    def __init__(self) -> None:
        self.events: list[OutboundEvent] = []
        self.done_event = asyncio.Event()

    async def emit(self, event: OutboundEvent) -> None:
        self.events.append(event)
        if event.event_type in {"task_done", "task_error"}:
            self.done_event.set()

    def reset_done(self) -> None:
        self.done_event = asyncio.Event()


def _build_console_app(tmp_path: Path) -> Any:
    base_cfg = HubConfig(
        http_host="127.0.0.1",
        http_port=8080,
        mcp_port=8081,
        db_path=tmp_path / "db" / "botbod.sqlite3",
        audit_ledger_path=tmp_path / "audit" / "ledger.jsonl",
        media_stub_mode="enabled",
    )
    cfg, _bootstrapped = apply_auto_bootstrap(base_cfg, auto_bootstrap=True)
    extra = dict(cfg.extra_sections or {})
    extra["console"] = {"auto_bootstrapped": True}
    cfg = cfg.model_copy(update={"extra_sections": extra})
    return create_app(cfg, mount_mcp=True, mount_console=True)


def _init_authenticated_client(client: TestClient) -> dict[str, str]:
    resp = client.post(
        "/api/console/bootstrap/init",
        json={
            "hub_name": "测试中枢",
            "admin_password": "safe-password-123",
            "network_mode": "lan",
            "public_base_url": "",
        },
    )
    assert resp.status_code == 200, resp.text
    csrf = resp.json()["csrf_token"]
    return {"X-BotBod-CSRF": csrf}


# ---------------------------------------------------------------------------
# 问题 1：固件 device.manifest 传感器清单与 MCP botbod_read_sensors 真实载荷链路
# ---------------------------------------------------------------------------


async def test_firmware_manifest_sensors_and_mcp_read_sensors_end_to_end(
    tmp_path: Path,
) -> None:
    """验证固件 device.manifest 传感器清单注册、sensors 嵌套提取、settings 剔除与按名过滤。"""
    # 1. 静态核对微雪固件源码在 device.manifest 中附加了真实传感器名称数组
    repo_root = Path(__file__).resolve().parents[3]
    fw_net_c = (repo_root / "firmware" / "botbod-esp32" / "main" / "botbod_net_bbp.c").read_text(
        encoding="utf-8"
    )
    assert 'cJSON_AddArrayToObject(pl, "sensors")' in fw_net_c
    assert '"imu_accel_z"' in fw_net_c
    assert '"imu_flip_count"' in fw_net_c

    cfg = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "hub.db",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": tmp_path / "empty_plugins",
        },
    )
    core = HubCore(cfg)
    await core.startup()
    try:
        # 2. 按固件真实 device.manifest 注册设备（capabilities.sensors=True + sensors 数组）
        await core.register_device(
            {
                "node_id": "waveshare-175c-imu01",
                "model_id": "botbod-waveshare-s3-175c",
                "display_name": "微雪圆屏一号",
                "firmware_version": "0.3.2",
                "lang": "zh-CN",
                "sensors": ["imu_accel_z", "imu_flip_count"],
                "audio": {"codecs": ["pcm16le"], "sample_rates": [16000], "frame_ms": 20},
                "capabilities": {
                    "buttons": True,
                    "sensors": True,
                    "camera": False,
                    "offline_queue": False,
                    "approval_ack": True,
                },
            },
            protocol=DeviceProtocol.BBP_LITE,
        )

        mcp_srv = MCPServer("test-fw-sensors")
        register_physical_tools(mcp_srv, core)
        list_tool = mcp_srv._tool_manager._tools["botbod_list_devices"]
        read_tool = mcp_srv._tool_manager._tools["botbod_read_sensors"]

        # 3. 验证 botbod_list_devices 如实暴露真实传感器清单
        listed = await list_tool.fn(context=None, include_offline=False)
        assert listed.is_error is False
        assert listed.structured_content is not None
        devices = listed.structured_content["devices"]
        assert len(devices) == 1
        assert devices[0]["sensors"] == ["imu_accel_z", "imu_flip_count"]

        sub = core.subscribe_events(
            node_id="waveshare-175c-imu01", event_types=("device_invoke",)
        )

        # 4. 模拟固件 sensors.read 真实返回格式（带 "sensors" 与 "settings" 嵌套键），不传过滤参数
        async def _reply_fw_sensors_payload() -> None:
            ev = await sub.get(timeout=2.0)
            assert ev.payload["command"] == "sensors.read"
            await core.submit_device_result(
                node_id="waveshare-175c-imu01",
                invoke_id=ev.payload["invoke_id"],
                ok=True,
                payload={
                    "captured_at_ms": 1735000001234,
                    "sensors": {
                        "imu_accel_z": {"value": 0.986, "unit": "g", "status": "ok"},
                        "imu_flip_count": {"value": 5, "unit": "count", "status": "ok"},
                    },
                    "settings": {
                        "wifi": True,
                        "mic_muted": False,
                        "dnd": False,
                    },
                },
            )

        t1 = asyncio.create_task(_reply_fw_sensors_payload())
        res_all = await read_tool.fn(context=None, node_id="waveshare-175c-imu01")
        await t1
        assert res_all.is_error is False
        assert res_all.structured_content is not None
        readings_all = res_all.structured_content["readings"]
        assert res_all.structured_content["captured_at_ms"] == 1735000001234
        assert readings_all == {
            "imu_accel_z": {"value": 0.986, "unit": "g", "status": "ok"},
            "imu_flip_count": {"value": 5, "unit": "count", "status": "ok"},
        }
        assert "settings" not in readings_all
        assert "wifi" not in readings_all
        assert "mic_muted" not in readings_all
        assert "dnd" not in readings_all

        # 5. 指定 sensor_names=["imu_accel_z"] 必须精确过滤，剔除未请求的传感器与 settings
        t2 = asyncio.create_task(_reply_fw_sensors_payload())
        res_filtered = await read_tool.fn(
            context=None,
            node_id="waveshare-175c-imu01",
            sensor_names=["imu_accel_z"],
        )
        await t2
        assert res_filtered.is_error is False
        assert res_filtered.structured_content is not None
        assert res_filtered.structured_content["readings"] == {
            "imu_accel_z": {"value": 0.986, "unit": "g", "status": "ok"},
        }

        # 6. 请求未在 device.manifest 中声明的传感器必须由策略引擎拦截
        res_denied = await read_tool.fn(
            context=None,
            node_id="waveshare-175c-imu01",
            sensor_names=["gps_lat"],
        )
        assert res_denied.is_error is True
        assert res_denied.structured_content is not None
        assert res_denied.structured_content["code"] == "SENSOR_UNSUPPORTED"

        # 7. IMU 未就绪时固件返回 unavailable 状态，不吞空且仍剔除 settings
        async def _reply_imu_unavailable() -> None:
            ev = await sub.get(timeout=2.0)
            await core.submit_device_result(
                node_id="waveshare-175c-imu01",
                invoke_id=ev.payload["invoke_id"],
                ok=True,
                payload={
                    "captured_at_ms": 1735000002222,
                    "sensors": {
                        "imu": {"value": False, "unit": "", "status": "unavailable"},
                    },
                    "settings": {"wifi": True, "mic_muted": True, "dnd": False},
                },
            )

        t3 = asyncio.create_task(_reply_imu_unavailable())
        res_unavail = await read_tool.fn(context=None, node_id="waveshare-175c-imu01")
        await t3
        assert res_unavail.is_error is False
        assert res_unavail.structured_content is not None
        assert res_unavail.structured_content["readings"] == {
            "imu": {"value": False, "unit": "", "status": "unavailable"},
        }
        assert "settings" not in res_unavail.structured_content["readings"]

        # 8. IMU 离线但调用方按子传感器名请求 imu_accel_z 时，自动映射为 unavailable 而非空字典
        t4 = asyncio.create_task(_reply_imu_unavailable())
        res_unavail_named = await read_tool.fn(
            context=None,
            node_id="waveshare-175c-imu01",
            sensor_names=["imu_accel_z"],
        )
        await t4
        assert res_unavail_named.is_error is False
        assert res_unavail_named.structured_content is not None
        assert res_unavail_named.structured_content["readings"] == {
            "imu_accel_z": {"value": False, "unit": "g", "status": "unavailable"},
        }

        # 9. 空 readings 字典伴随非空 sensors 嵌套字典时，正确穿透提取 sensors 并剔除 settings
        norm_penetrate = normalize_sensor_readings_payload(
            {
                "node_id": "waveshare-175c-imu01",
                "captured_at_ms": 1735000003333,
                "readings": {},
                "sensors": {
                    "imu_accel_z": {"value": 0.991, "unit": "g", "status": "ok"},
                },
                "settings": {"wifi": True},
                "audit_entry_hash": "a" * 64,
            },
            node_id="waveshare-175c-imu01",
        )
        assert norm_penetrate["readings"] == {
            "imu_accel_z": {"value": 0.991, "unit": "g", "status": "ok"},
        }

        sub.close()
    finally:
        await core.shutdown()


# ---------------------------------------------------------------------------
# 问题 2：云端会话标识 remote_session_id 持久化、跨重启恢复与多设备严格隔离
# ---------------------------------------------------------------------------


def test_session_memory_store_remote_session_id_persistence_and_isolation(
    tmp_path: Path,
) -> None:
    """验证 SQLite 持久化表按 (node_id, bot_id, session_id) 严格隔离且跨重启留存。"""
    db_file = tmp_path / "sessions.sqlite3"
    store1 = SessionMemoryStore(db_file)
    store1.set_remote_session_id("node-a", "coze-alpha", "default", "conv_node_a_alpha")
    store1.set_remote_session_id("node-b", "coze-alpha", "default", "conv_node_b_alpha")
    store1.set_remote_session_id("node-a", "dify-beta", "default", "conv_node_a_beta")
    store1.close()

    # 模拟进程重启重新打开 SQLite 文件
    store2 = SessionMemoryStore(db_file)
    assert store2.get_remote_session_id("node-a", "coze-alpha", "default") == "conv_node_a_alpha"
    assert store2.get_remote_session_id("node-b", "coze-alpha", "default") == "conv_node_b_alpha"
    assert store2.get_remote_session_id("node-a", "dify-beta", "default") == "conv_node_a_beta"
    assert store2.get_remote_session_id("node-b", "dify-beta", "default") is None

    # clear_session 同步清除对应云端会话标识，但不影响其他设备或其他 Bot
    store2.clear_session("node-a", "coze-alpha", "default")
    assert store2.get_remote_session_id("node-a", "coze-alpha", "default") is None
    assert store2.get_remote_session_id("node-b", "coze-alpha", "default") == "conv_node_b_alpha"
    assert store2.get_remote_session_id("node-a", "dify-beta", "default") == "conv_node_a_beta"
    store2.close()


async def test_http_declarative_remote_session_persists_across_restart_and_isolates_nodes(
    tmp_path: Path,
) -> None:
    """验证 Coze/Dify 云端会话标识跨重启恢复、多设备隔离及失效会话自动重建提示。"""
    db_file = tmp_path / "hub_remote_sessions.sqlite3"
    reg = get_default_recipe_registry()
    coze_recipe = reg.get("coze-api")
    assert coze_recipe is not None

    seen_requests: list[dict[str, Any]] = []
    expire_once = {"should_expire": False}

    def _coze_handler(request: httpx.Request) -> httpx.Response:
        conv_q = request.url.params.get("conversation_id", "")
        body = json.loads(request.content.decode("utf-8"))
        user_id = body.get("user_id", "")
        seen_requests.append({"user_id": user_id, "conversation_id": conv_q})

        if expire_once["should_expire"] and conv_q == "conv_for_node_a":
            expire_once["should_expire"] = False
            return httpx.Response(
                404,
                json={"code": 4004, "msg": "conversation not found or expired"},
            )

        returned_conv = conv_q or (
            "conv_for_node_a_new"
            if len(seen_requests) >= 4 and user_id == "node-a"
            else f"conv_for_{user_id.replace('-', '_')}"
        )
        delta_obj = json.dumps(
            {
                "type": "answer",
                "content": f"ok:{returned_conv}",
                "conversation_id": returned_conv,
            }
        )
        sse = (
            "event: conversation.message.delta\n"
            f"data: {delta_obj}\n\n"
            "event: conversation.chat.completed\n"
            f'data: {{"conversation_id":"{returned_conv}"}}\n\n'
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=sse.encode("utf-8"),
        )

    transport = httpx.MockTransport(_coze_handler)
    store1 = SessionMemoryStore(db_file)
    driver1 = HttpDeclarativeDriver(
        bot_id="coze-alpha",
        config={
            "base_url": "https://api.coze.cn",
            "coze_bot_id": "7300001",
            "api_key": "pat_test_secret_1234",
        },
        recipe=coze_recipe,
        http_transport=transport,
        memory_store=store1,
    )
    sink1 = _RecordingSink()
    await driver1.subscribe_events(sink1)

    # 1. 设备 A 与设备 B 使用相同的 session_id="default" 对话，各自获得独立云端 conversation_id
    await driver1.dispatch_turn(
        TurnContext(
            turn_id="t-a1",
            node_id="node-a",
            bot_id="coze-alpha",
            session_id="default",
            modality=TurnModality.TEXT,
            text="你好甲",
        )
    )
    await asyncio.wait_for(sink1.done_event.wait(), timeout=3.0)
    sink1.reset_done()

    await driver1.dispatch_turn(
        TurnContext(
            turn_id="t-b1",
            node_id="node-b",
            bot_id="coze-alpha",
            session_id="default",
            modality=TurnModality.TEXT,
            text="你好乙",
        )
    )
    await asyncio.wait_for(sink1.done_event.wait(), timeout=3.0)
    await driver1.close()
    store1.close()

    # 首轮两个设备都不串话且各自未携带旧会话 ID
    assert seen_requests[0] == {"user_id": "node-a", "conversation_id": ""}
    assert seen_requests[1] == {"user_id": "node-b", "conversation_id": ""}

    # 2. 模拟中枢重启或热重载：全新 SQLite 实例 + 全新 HttpDeclarativeDriver 实例
    store2 = SessionMemoryStore(db_file)
    driver2 = HttpDeclarativeDriver(
        bot_id="coze-alpha",
        config={
            "base_url": "https://api.coze.cn",
            "coze_bot_id": "7300001",
            "api_key": "pat_test_secret_1234",
        },
        recipe=coze_recipe,
        http_transport=transport,
        memory_store=store2,
    )
    sink2 = _RecordingSink()
    await driver2.subscribe_events(sink2)

    await driver2.dispatch_turn(
        TurnContext(
            turn_id="t-a2",
            node_id="node-a",
            bot_id="coze-alpha",
            session_id="default",
            modality=TurnModality.TEXT,
            text="继续刚才的话题",
        )
    )
    await asyncio.wait_for(sink2.done_event.wait(), timeout=3.0)
    sink2.reset_done()

    await driver2.dispatch_turn(
        TurnContext(
            turn_id="t-b2",
            node_id="node-b",
            bot_id="coze-alpha",
            session_id="default",
            modality=TurnModality.TEXT,
            text="设备B继续追问",
        )
    )
    await asyncio.wait_for(sink2.done_event.wait(), timeout=3.0)

    # 重启后各自精准恢复原有云端 conversation_id，绝不串话
    assert seen_requests[2] == {"user_id": "node-a", "conversation_id": "conv_for_node_a"}
    assert seen_requests[3] == {"user_id": "node-b", "conversation_id": "conv_for_node_b"}

    # 3. 模拟云端旧会话失效（404 conversation not found）：自动清理旧会话、开启新会话并明确提示
    sink2.events.clear()
    sink2.reset_done()
    expire_once["should_expire"] = True
    await driver2.dispatch_turn(
        TurnContext(
            turn_id="t-a3",
            node_id="node-a",
            bot_id="coze-alpha",
            session_id="default",
            modality=TurnModality.TEXT,
            text="再追问一次",
        )
    )
    await asyncio.wait_for(sink2.done_event.wait(), timeout=3.0)

    # 先带着旧会话尝试失败，随后清空旧会话以空 conversation_id 重建
    assert seen_requests[4] == {"user_id": "node-a", "conversation_id": "conv_for_node_a"}
    assert seen_requests[5] == {"user_id": "node-a", "conversation_id": ""}
    final_deltas = [
        ev.payload.text
        for ev in sink2.events
        if ev.event_type == "text_delta" and ev.payload.final
    ]
    assert final_deltas and "新会话" in final_deltas[-1]
    assert store2.get_remote_session_id("node-a", "coze-alpha", "default") == "conv_for_node_a_new"

    await driver2.close()
    store2.close()


def test_factory_passes_memory_store_to_http_declarative(tmp_path: Path) -> None:
    """验证工厂方法 instantiate_northbridge_adapter 透传 memory_store 至 HttpDeclarativeDriver。"""
    store = SessionMemoryStore(tmp_path / "factory.sqlite3")
    reg = get_default_recipe_registry()
    dify_recipe = reg.get("dify")
    assert dify_recipe is not None
    drv = instantiate_northbridge_adapter(
        bot_id="dify-factory",
        driver="http-declarative",
        config={"base_url": "https://api.dify.ai", "api_key": "app-test"},
        recipe=dify_recipe,
        memory_store=store,
    )
    assert isinstance(drv, HttpDeclarativeDriver)
    assert drv._memory_store is store
    store.close()


async def test_switch_bot_and_return_preserves_dify_and_openresponses_remote_sessions(
    tmp_path: Path,
) -> None:
    """验证先问甲（Dify）、再切乙（OpenResponses）、重启再切回甲追问均完整保留各自云端会话标识。"""
    db_file = tmp_path / "switch_restart.sqlite3"
    reg = get_default_recipe_registry()
    dify_recipe = reg.get("dify")
    oc_recipe = reg.get("openclaw")
    assert dify_recipe is not None and oc_recipe is not None

    dify_bodies: list[dict[str, Any]] = []
    oc_bodies: list[dict[str, Any]] = []

    def _dify_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        dify_bodies.append(body)
        cid = body.get("conversation_id") or "dify_conv_alpha_1"
        sse = (
            f'data: {{"event":"message","answer":"甲回复","conversation_id":"{cid}"}}\n\n'
            f'data: {{"event":"message_end","conversation_id":"{cid}"}}\n\n'
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse.encode("utf-8")
        )

    def _oc_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        oc_bodies.append(body)
        rid = "resp_beta_2" if body.get("previous_response_id") else "resp_beta_1"
        sse = (
            "event: response.created\n"
            f'data: {{"type":"response.created","response":{{"id":"{rid}"}}}}\n\n'
            "event: response.output_text.delta\n"
            'data: {"type":"response.output_text.delta","delta":"乙回复"}\n\n'
            "event: response.completed\n"
            f'data: {{"type":"response.completed","response":{{"id":"{rid}"}}}}\n\n'
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse.encode("utf-8")
        )

    store1 = SessionMemoryStore(db_file)
    dify1 = HttpDeclarativeDriver(
        bot_id="bot-dify-a",
        config={"base_url": "https://api.dify.ai", "api_key": "app-alpha"},
        recipe=dify_recipe,
        http_transport=httpx.MockTransport(_dify_handler),
        memory_store=store1,
    )
    oc1 = HttpDeclarativeDriver(
        bot_id="bot-oc-b",
        config={"base_url": "http://127.0.0.1:18789", "model": "openclaw/default"},
        recipe=oc_recipe,
        http_transport=httpx.MockTransport(_oc_handler),
        memory_store=store1,
    )
    sink_a = _RecordingSink()
    sink_b = _RecordingSink()
    await dify1.subscribe_events(sink_a)
    await oc1.subscribe_events(sink_b)

    await dify1.dispatch_turn(
        TurnContext(
            turn_id="t1",
            node_id="desk-01",
            bot_id="bot-dify-a",
            session_id="main",
            modality=TurnModality.TEXT,
            text="先问甲",
        )
    )
    await asyncio.wait_for(sink_a.done_event.wait(), timeout=3.0)

    await oc1.dispatch_turn(
        TurnContext(
            turn_id="t2",
            node_id="desk-01",
            bot_id="bot-oc-b",
            session_id="main",
            modality=TurnModality.TEXT,
            text="再问乙",
        )
    )
    await asyncio.wait_for(sink_b.done_event.wait(), timeout=3.0)
    await dify1.close()
    await oc1.close()
    store1.close()

    # 模拟中枢重启后再切回甲、再问乙
    store2 = SessionMemoryStore(db_file)
    dify2 = HttpDeclarativeDriver(
        bot_id="bot-dify-a",
        config={"base_url": "https://api.dify.ai", "api_key": "app-alpha"},
        recipe=dify_recipe,
        http_transport=httpx.MockTransport(_dify_handler),
        memory_store=store2,
    )
    oc2 = HttpDeclarativeDriver(
        bot_id="bot-oc-b",
        config={"base_url": "http://127.0.0.1:18789", "model": "openclaw/default"},
        recipe=oc_recipe,
        http_transport=httpx.MockTransport(_oc_handler),
        memory_store=store2,
    )
    sink_a2 = _RecordingSink()
    sink_b2 = _RecordingSink()
    await dify2.subscribe_events(sink_a2)
    await oc2.subscribe_events(sink_b2)

    await dify2.dispatch_turn(
        TurnContext(
            turn_id="t3",
            node_id="desk-01",
            bot_id="bot-dify-a",
            session_id="main",
            modality=TurnModality.TEXT,
            text="切回甲追问",
        )
    )
    await asyncio.wait_for(sink_a2.done_event.wait(), timeout=3.0)

    await oc2.dispatch_turn(
        TurnContext(
            turn_id="t4",
            node_id="desk-01",
            bot_id="bot-oc-b",
            session_id="main",
            modality=TurnModality.TEXT,
            text="再切乙追问",
        )
    )
    await asyncio.wait_for(sink_b2.done_event.wait(), timeout=3.0)

    assert dify_bodies[0].get("conversation_id", "") == ""
    assert dify_bodies[1].get("conversation_id") == "dify_conv_alpha_1"
    assert "previous_response_id" not in oc_bodies[0]
    assert oc_bodies[1].get("previous_response_id") == "resp_beta_1"

    await dify2.close()
    await oc2.close()
    store2.close()


# ---------------------------------------------------------------------------
# 问题 4：部署运行边界 deployment_scope 与受防 SSRF 校验的远端助手拉取端点
# ---------------------------------------------------------------------------


def test_deployment_scope_classification_matrix() -> None:
    """验证 cloud / lan / local_only 运行边界在各类驱动与目标地址下的准确判定。"""
    local_comp = classify_bot_deployment_scope(bot_id="local-companion")
    assert local_comp["deployment_scope"] == "local_only"
    assert local_comp["works_without_pc"] is False

    acp_cli = classify_bot_deployment_scope(
        bot_id="my-claude",
        driver_id="acp-local",
        recipe_id="claude-code",
        config={"command": "claude"},
    )
    assert acp_cli["deployment_scope"] == "local_only"
    assert acp_cli["works_without_pc"] is False

    loopback_oc = classify_bot_deployment_scope(
        bot_id="oc-local",
        driver_id="http-declarative",
        recipe_id="openclaw",
        config={"base_url": "http://127.0.0.1:18789"},
    )
    assert loopback_oc["deployment_scope"] == "local_only"
    assert loopback_oc["works_without_pc"] is False

    lan_oc = classify_bot_deployment_scope(
        bot_id="oc-lan",
        driver_id="http-declarative",
        recipe_id="openclaw",
        config={"base_url": "http://192.168.1.50:18789"},
    )
    assert lan_oc["deployment_scope"] == "lan"
    assert lan_oc["works_without_pc"] is False

    cloud_coze = classify_bot_deployment_scope(
        bot_id="coze-cloud",
        driver_id="http-declarative",
        recipe_id="coze-api",
        config={"base_url": "https://api.coze.cn", "coze_bot_id": "73001"},
    )
    assert cloud_coze["deployment_scope"] == "cloud"
    assert cloud_coze["works_without_pc"] is True


async def test_list_remote_assistants_coze_openai_dify_and_ssrf_guards() -> None:
    """离线仿真验证 Coze 按工作区列举、OpenClaw/OpenAI 模型列举、Dify 回退与多层防 SSRF 拦截。"""
    # 1. Coze 按工作区列举已发布 Bot（含旧接口 404 回退 /v1/bots）
    def _coze_catalog_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Bearer pat_live_secret_999"
        if request.url.path == "/v1/workspaces":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "workspaces": [
                            {"id": "ws-1", "name": "个人空间"},
                            {"id": "ws-2", "name": "团队空间"},
                        ]
                    },
                },
            )
        if request.url.path == "/v1/space/published_bots_list":
            if request.url.params.get("space_id") == "ws-1":
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "space_bots": [
                                {
                                    "bot_id": "7301001",
                                    "bot_name": "英语口语私教",
                                    "description": "陪练日常口语",
                                }
                            ]
                        },
                    },
                )
            return httpx.Response(404, json={"msg": "not found"})
        if request.url.path == "/v1/bots":
            assert request.url.params.get("workspace_id") == "ws-2"
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "items": [
                            {
                                "id": "7302002",
                                "name": "研发构建助手",
                                "description": "汇总构建状态",
                            }
                        ]
                    },
                },
            )
        return httpx.Response(404)

    coze_res = await list_remote_assistants(
        recipe_id="coze-api",
        base_url="https://api.coze.cn",
        api_key="pat_live_secret_999",
        http_transport=httpx.MockTransport(_coze_catalog_handler),
        lang="zh-CN",
    )
    assert coze_res["ok"] is True
    assert coze_res["supported"] is True
    assert coze_res["target_field"] == "coze_bot_id"
    assert coze_res["count"] == 2
    assert [it["id"] for it in coze_res["items"]] == ["7301001", "7302002"]
    assert coze_res["items"][0]["workspace_name"] == "个人空间"
    assert coze_res["items"][1]["workspace_name"] == "团队空间"

    # 2. OpenClaw / OpenAI 兼容服务列举可用模型/助手
    def _openai_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [
                        {"id": "openclaw/default", "owned_by": "openclaw"},
                        {"id": "openclaw/coder", "owned_by": "openclaw"},
                    ],
                },
            )
        return httpx.Response(404)

    oc_res = await list_remote_assistants(
        recipe_id="openclaw",
        base_url="http://127.0.0.1:18789",
        http_transport=httpx.MockTransport(_openai_handler),
        lang="zh-CN",
    )
    assert oc_res["ok"] is True
    assert oc_res["supported"] is True
    assert oc_res["target_field"] == "model"
    assert [it["id"] for it in oc_res["items"]] == ["openclaw/default", "openclaw/coder"]
    assert oc_res["items"][0]["kind"] == "assistant"

    # 3. 不支持账号级列举的服务（如 Dify）优雅回退手填
    dify_res = await list_remote_assistants(recipe_id="dify", lang="zh-CN")
    assert dify_res["ok"] is True
    assert dify_res["supported"] is False
    assert dify_res["items"] == []

    # 4. 防 SSRF 拦截：非 HTTPS/私网/回环、DNS 解析至元数据、云元数据 IP 与 302 跳转绕过
    with pytest.raises(NetGuardError) as exc_http:
        await list_remote_assistants(
            recipe_id="coze-api",
            base_url="http://api.coze.cn",
            api_key="pat_x",
            http_transport=httpx.MockTransport(_coze_catalog_handler),
        )
    assert exc_http.value.code == "SSRF_SCHEME_BLOCKED"

    with pytest.raises(NetGuardError) as exc_priv:
        await list_remote_assistants(
            recipe_id="coze-api",
            base_url="https://127.0.0.1",
            api_key="pat_x",
            http_transport=httpx.MockTransport(_coze_catalog_handler),
        )
    assert exc_priv.value.code == "SSRF_PRIVATE_IP_BLOCKED"

    async def _evil_dns(_host: str, _port: int) -> list[str]:
        return ["169.254.169.254"]

    with pytest.raises(NetGuardError) as exc_dns:
        await list_remote_assistants(
            recipe_id="coze-api",
            base_url="https://api.coze.cn",
            api_key="pat_x",
            dns_resolver=_evil_dns,
            http_transport=httpx.MockTransport(_coze_catalog_handler),
        )
    assert exc_dns.value.code == "SSRF_PRIVATE_IP_BLOCKED"

    with pytest.raises(NetGuardError) as exc_meta:
        await list_remote_assistants(
            recipe_id="openclaw",
            base_url="http://169.254.169.254",
            http_transport=httpx.MockTransport(_openai_handler),
        )
    assert exc_meta.value.code == "SSRF_PRIVATE_IP_BLOCKED"

    def _redirect_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}
        )

    with pytest.raises(NetGuardError) as exc_redir:
        await list_remote_assistants(
            recipe_id="openai-compatible",
            base_url="https://api.example.com",
            api_key="sk-test",
            http_transport=httpx.MockTransport(_redirect_handler),
        )
    assert exc_redir.value.code == "SSRF_REDIRECT_BLOCKED"


def test_console_bots_scope_and_remote_assistants_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 /api/console/bots 运行边界与 /api/console/northbridge/remote-assistants 端点。"""
    app = _build_console_app(tmp_path)
    with TestClient(app) as client:
        headers = _init_authenticated_client(client)

        # 1. 创建云端 Coze 实例与本机回环 OpenClaw 实例
        r_coze = client.post(
            "/api/console/bots",
            headers=headers,
            json={
                "bot_id": "my-coze-cloud",
                "recipe_id": "coze-api",
                "display_name": "云端扣子",
                "enabled": True,
                "config": {
                    "base_url": "https://api.coze.cn",
                    "coze_bot_id": "730001",
                    "api_key": "pat_stored_secret_value",
                },
            },
        )
        assert r_coze.status_code == 201, r_coze.text

        r_oc = client.post(
            "/api/console/bots",
            headers=headers,
            json={
                "bot_id": "my-local-openclaw",
                "recipe_id": "openclaw",
                "display_name": "本机 OpenClaw",
                "enabled": True,
                "config": {
                    "base_url": "http://127.0.0.1:18789",
                    "model": "openclaw/default",
                },
            },
        )
        assert r_oc.status_code == 201, r_oc.text

        # 2. 检查 /api/console/bots 卡片上的 deployment_scope 字段
        bots_resp = client.get("/api/console/bots")
        assert bots_resp.status_code == 200
        by_id = {b["bot_id"]: b for b in bots_resp.json()["bots"]}
        assert by_id["my-coze-cloud"]["deployment_scope"] == "cloud"
        assert by_id["my-coze-cloud"]["works_without_pc"] is True
        assert by_id["my-local-openclaw"]["deployment_scope"] == "local_only"
        assert by_id["my-local-openclaw"]["works_without_pc"] is False
        if "local-companion" in by_id:
            assert by_id["local-companion"]["deployment_scope"] == "local_only"
            assert by_id["local-companion"]["works_without_pc"] is False

        # 3. 确认热重载创建的 HttpDeclarativeDriver 已自动挂载 core.memory 持久化存储
        loaded = app.state.runtime.core.router.loaded_plugins
        coze_adapter = loaded["my-coze-cloud"].proxy.adapter
        assert isinstance(coze_adapter, HttpDeclarativeDriver)
        assert coze_adapter._memory_store is app.state.runtime.core.memory

        # 4. 远端助手拉取端点 SSRF 拦截必须返回 400
        ssrf_resp = client.post(
            "/api/console/northbridge/remote-assistants",
            headers=headers,
            json={
                "recipe_id": "coze-api",
                "base_url": "https://127.0.0.1",
                "api_key": "pat_anything",
            },
        )
        assert ssrf_resp.status_code == 400
        assert ssrf_resp.json()["code"] == "SSRF_PRIVATE_IP_BLOCKED"

        # 5. 编辑态传 bot_id 不重填 api_key 时，自动复用后端已加密保存的凭据且不泄露明文密钥
        captured_calls: list[dict[str, Any]] = []

        async def _stub_list_remote(**kwargs: Any) -> dict[str, Any]:
            captured_calls.append(dict(kwargs))
            return {
                "ok": True,
                "supported": True,
                "recipe_id": "coze-api",
                "target_field": "coze_bot_id",
                "count": 1,
                "items": [
                    {
                        "id": "7399888",
                        "name": "云端客服",
                        "description": "自动拉取",
                        "kind": "assistant",
                        "target_field": "coze_bot_id",
                    }
                ],
                "workspaces": [{"id": "ws-1", "name": "默认空间"}],
                "detail": "已拉取 1 个助手",
            }

        monkeypatch.setattr(
            "botbod_hub.console.hot_reload.list_remote_assistants",
            _stub_list_remote,
        )
        ok_resp = client.post(
            "/api/console/northbridge/remote-assistants",
            headers=headers,
            json={"bot_id": "my-coze-cloud"},
        )
        assert ok_resp.status_code == 200, ok_resp.text
        assert captured_calls and captured_calls[0]["api_key"] == "pat_stored_secret_value"
        assert "pat_stored_secret_value" not in ok_resp.text
        assert ok_resp.json()["items"][0]["id"] == "7399888"

        # 6. 编辑态改写 base_url 为不同源站且未重填 api_key 时，严禁把密库旧凭据发给新域名
        captured_calls.clear()
        cross_origin_resp = client.post(
            "/api/console/northbridge/remote-assistants",
            headers=headers,
            json={
                "bot_id": "my-coze-cloud",
                "base_url": "https://evil.attacker.example",
                "api_key": "",
            },
        )
        assert cross_origin_resp.status_code == 200
        cross_body = cross_origin_resp.json()
        assert cross_body["ok"] is False
        assert cross_body["code"] == "CREDENTIALS_REQUIRED_FOR_NEW_ORIGIN"
        assert captured_calls == []
        assert "pat_stored_secret_value" not in cross_origin_resp.text

        # 7. 编辑态传入与已保存地址严格同源的 base_url 时，可安全复用密库旧密钥
        same_origin_resp = client.post(
            "/api/console/northbridge/remote-assistants",
            headers=headers,
            json={
                "bot_id": "my-coze-cloud",
                "base_url": "https://api.coze.cn:443",
                "api_key": "",
            },
        )
        assert same_origin_resp.status_code == 200
        assert same_origin_resp.json()["ok"] is True
        assert captured_calls and captured_calls[0]["api_key"] == "pat_stored_secret_value"


async def test_http_declarative_stale_session_recovers_on_http_200_business_and_sse_errors(
    tmp_path: Path,
) -> None:
    """验证 Coze HTTP 200 业务错误与 SSE 流内零输出会话失效均可自动清理重建并提示新会话。"""
    db_file = tmp_path / "stale_200_and_sse.sqlite3"
    reg = get_default_recipe_registry()
    coze_recipe = reg.get("coze-api")
    assert coze_recipe is not None
    store = SessionMemoryStore(db_file)
    try:
        # 1. HTTP 200 + application/json 业务错误（conversation not found）
        store.set_remote_session_id("node-200", "coze-200", "default", "conv_stale_200")
        calls_200: list[str] = []

        def _handler_200(request: httpx.Request) -> httpx.Response:
            cid = request.url.params.get("conversation_id", "")
            calls_200.append(cid)
            if cid == "conv_stale_200":
                return httpx.Response(
                    200,
                    json={"code": 4000, "msg": "conversation not found"},
                )
            sse = (
                "event: conversation.message.delta\n"
                'data: {"type":"answer","content":"已恢复对话",'
                '"conversation_id":"conv_fresh_200"}\n\n'
                "event: conversation.chat.completed\n"
                'data: {"conversation_id":"conv_fresh_200"}\n\n'
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse.encode("utf-8"),
            )

        drv_200 = HttpDeclarativeDriver(
            bot_id="coze-200",
            config={"base_url": "https://api.coze.cn", "coze_bot_id": "1", "api_key": "pat_1"},
            recipe=coze_recipe,
            http_transport=httpx.MockTransport(_handler_200),
            memory_store=store,
        )
        sink_200 = _RecordingSink()
        await drv_200.subscribe_events(sink_200)
        await drv_200.dispatch_turn(
            TurnContext(
                turn_id="t-200",
                node_id="node-200",
                bot_id="coze-200",
                session_id="default",
                modality=TurnModality.TEXT,
                text="继续刚才的话题",
            )
        )
        await asyncio.wait_for(sink_200.done_event.wait(), timeout=3.0)
        await drv_200.close()

        assert calls_200 == ["conv_stale_200", ""]
        final_200 = [
            ev.payload.text
            for ev in sink_200.events
            if ev.event_type == "text_delta" and ev.payload.final
        ]
        assert final_200 and "新会话" in final_200[-1] and "已恢复对话" in final_200[-1]
        assert '"code":4000' not in final_200[-1]
        assert store.get_remote_session_id("node-200", "coze-200", "default") == "conv_fresh_200"

        # 2. HTTP 200 + SSE 流内 conversation.chat.failed 会话失效错误
        store.set_remote_session_id("node-sse", "coze-sse", "default", "conv_stale_sse")
        calls_sse: list[str] = []

        def _handler_sse(request: httpx.Request) -> httpx.Response:
            cid = request.url.params.get("conversation_id", "")
            calls_sse.append(cid)
            if cid == "conv_stale_sse":
                sse_err = (
                    "event: conversation.chat.failed\n"
                    'data: {"last_error":{"code":4000,"msg":"conversation does not exist"}}\n\n'
                )
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=sse_err.encode("utf-8"),
                )
            sse_ok = (
                "event: conversation.message.delta\n"
                'data: {"type":"answer","content":"新流恢复",'
                '"conversation_id":"conv_fresh_sse"}\n\n'
                "event: conversation.chat.completed\n"
                'data: {"conversation_id":"conv_fresh_sse"}\n\n'
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse_ok.encode("utf-8"),
            )

        drv_sse = HttpDeclarativeDriver(
            bot_id="coze-sse",
            config={"base_url": "https://api.coze.cn", "coze_bot_id": "1", "api_key": "pat_1"},
            recipe=coze_recipe,
            http_transport=httpx.MockTransport(_handler_sse),
            memory_store=store,
        )
        sink_sse = _RecordingSink()
        await drv_sse.subscribe_events(sink_sse)
        await drv_sse.dispatch_turn(
            TurnContext(
                turn_id="t-sse",
                node_id="node-sse",
                bot_id="coze-sse",
                session_id="default",
                modality=TurnModality.TEXT,
                text="再追问",
            )
        )
        await asyncio.wait_for(sink_sse.done_event.wait(), timeout=3.0)
        await drv_sse.close()

        assert calls_sse == ["conv_stale_sse", ""]
        final_sse = [
            ev.payload.text
            for ev in sink_sse.events
            if ev.event_type == "text_delta" and ev.payload.final
        ]
        assert final_sse and "新会话" in final_sse[-1] and "新流恢复" in final_sse[-1]
        assert store.get_remote_session_id("node-sse", "coze-sse", "default") == "conv_fresh_sse"
    finally:
        store.close()


async def test_remote_assistants_coze_business_errors_and_pinned_ip_anti_rebind() -> None:
    """验证 Coze 业务码错误防崩溃/防伪装空列表，以及防 DNS 重绑定 TCP 固定 IP 建连。"""
    # 1. Coze HTTP 200 + code != 0 + data: null 绝不触发 AttributeError 且明确返回 AUTH_FAILED
    def _coze_null_data(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"code": 4100, "msg": "Bearer token pat_secret_leak_xyz invalid", "data": None},
        )

    res_null = await list_remote_assistants(
        recipe_id="coze-api",
        base_url="https://api.coze.cn",
        api_key="pat_secret_leak_xyz",
        http_transport=httpx.MockTransport(_coze_null_data),
        lang="zh-CN",
    )
    assert res_null["ok"] is False
    assert res_null["code"] == "AUTH_FAILED"
    assert "pat_secret_leak_xyz" not in res_null["detail"]

    # 2. Coze HTTP 200 + 非鉴权业务错误码返回 UPSTREAM_API_ERROR（不伪装 ok=True 空列表）
    def _coze_biz_err(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"code": 5001, "msg": "workspace suspended", "data": {}},
        )

    res_biz = await list_remote_assistants(
        recipe_id="coze-api",
        base_url="https://api.coze.cn",
        api_key="pat_valid",
        http_transport=httpx.MockTransport(_coze_biz_err),
        lang="zh-CN",
    )
    assert res_biz["ok"] is False
    assert res_biz["code"] == "UPSTREAM_API_ERROR"
    assert "5001" in res_biz["detail"]

    # 3. 非 JSON 响应优雅返回 UPSTREAM_INVALID_RESPONSE
    def _html_resp(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=b"<html>login</html>",
        )

    res_html = await list_remote_assistants(
        recipe_id="coze-api",
        base_url="https://api.coze.cn",
        api_key="pat_valid",
        http_transport=httpx.MockTransport(_html_resp),
        lang="zh-CN",
    )
    assert res_html["ok"] is False
    assert res_html["code"] == "UPSTREAM_INVALID_RESPONSE"

    # 4. 防 DNS 重绑定：TCP 建连层严格固定已核验公网 IP，绝不把域名交给系统二次 DNS 解析
    tcp_targets: list[tuple[str, int]] = []

    class _RecordingStream(httpcore.AsyncNetworkStream):
        def __init__(self, raw_response: bytes) -> None:
            self._buf = bytearray(raw_response)

        async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            if not self._buf:
                return b""
            chunk = bytes(self._buf[:max_bytes])
            del self._buf[:max_bytes]
            return chunk

        async def write(self, buffer: bytes, timeout: float | None = None) -> None:
            return None

        async def aclose(self) -> None:
            return None

        async def start_tls(
            self,
            ssl_context: Any,
            server_hostname: str | None = None,
            timeout: float | None = None,
        ) -> httpcore.AsyncNetworkStream:
            assert server_hostname == "api.example.com"
            return self

        def get_extra_info(self, info: str) -> Any:
            return None

    class _FakeBackend(httpcore.AsyncNetworkBackend):
        async def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options: Any = None,
        ) -> httpcore.AsyncNetworkStream:
            tcp_targets.append((host, port))
            body = b'{"object":"list","data":[{"id":"gpt-pinned-1","owned_by":"org"}]}'
            raw = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\n".encode("ascii")
                + b"Connection: close\r\n\r\n"
                + body
            )
            return _RecordingStream(raw)

        async def connect_unix_socket(
            self, path: str, timeout: float | None = None, socket_options: Any = None
        ) -> httpcore.AsyncNetworkStream:
            raise AssertionError("禁止访问 Unix 套接字")

        async def sleep(self, seconds: float) -> None:
            return None

    async def _pinned_dns(host: str, _port: int) -> list[str]:
        assert host == "api.example.com"
        return ["93.184.216.34"]

    pinned_res = await list_remote_assistants(
        recipe_id="openai-compatible",
        base_url="https://api.example.com",
        api_key="sk-pinned-test",
        dns_resolver=_pinned_dns,
        network_backend=_FakeBackend(),
        lang="zh-CN",
    )
    assert pinned_res["ok"] is True
    assert [it["id"] for it in pinned_res["items"]] == ["gpt-pinned-1"]
    assert tcp_targets == [("93.184.216.34", 443)]

    # 未核验目标主机直连必须被 _PinnedIpAsyncNetworkBackend 直接拒绝
    guard_backend = _PinnedIpAsyncNetworkBackend(
        allowed_host="api.example.com",
        allowed_port=443,
        pinned_ips=["93.184.216.34"],
        delegate=_FakeBackend(),
    )
    with pytest.raises(NetGuardError) as exc_unverified:
        await guard_backend.connect_tcp("169.254.169.254", 80)
    assert exc_unverified.value.code == "SSRF_UNVERIFIED_HOST"
