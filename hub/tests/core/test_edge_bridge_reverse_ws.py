"""通用北向边缘反向桥接网关（WS /ws/edge/v1/{bot_id}）安全与生命周期测试。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import Headers, QueryParams
from starlette.websockets import WebSocketDisconnect

from botbod_hub.app import create_app
from botbod_hub.config import load_config
from botbod_hub.console.bootstrap import _DEFAULT_VOICE_ALIASES, ConsoleStateStore
from botbod_hub.console.hot_reload import ConsoleOrchestrator, classify_bot_deployment_scope
from botbod_hub.core.edge_bridge import EDGE_BRIDGE_SUBPROTOCOL, EdgeBridgeRegistry
from botbod_hub.core.hub_core import HubCore
from botbod_hub.core.models import (
    AdapterCapabilities,
    AdapterManifest,
    AdapterMaturity,
    DispatchAck,
    HealthStatus,
    TurnModality,
    TurnRequest,
)
from botbod_hub.core.plugin_loader import PluginLoader
from botbod_hub.gateways.bbp_lite.models import build_bbp_envelope
from botbod_hub.gateways.bbp_lite.translator import BbpLiteTranslator
from botbod_hub.registry.models import DeviceProtocol, DeviceRegistrationInput

_REPO_ROOT = Path(__file__).resolve().parents[3]
_TOKEN_A = "edge_tok_a_" + "x" * 32
_TOKEN_B = "edge_tok_b_" + "y" * 32


def _make_app(tmp_path: Path) -> Any:
    cfg = load_config(
        overrides={
            "db_path": tmp_path / "hub.sqlite3",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": tmp_path / "empty_plugins",
            "media_stub_mode": "deterministic",
        }
    )
    core = HubCore(cfg)
    return create_app(cfg, core=core, plugin_dirs=[], mount_mcp=False, mount_console=False)


def test_edge_bridge_registry_validation_and_token_masking() -> None:
    """验证通道注册拒绝非法 bot_id 与短令牌，且仅以摘要校验。"""
    reg = EdgeBridgeRegistry()

    async def _noop(_msg: str) -> None:
        return None

    with pytest.raises(ValueError):
        reg.register_channel("BAD_ID!", token=_TOKEN_A, on_message=_noop)
    with pytest.raises(ValueError):
        reg.register_channel("skydive-mac", token="too-short", on_message=_noop)

    reg.register_channel("skydive-mac", token=_TOKEN_A, on_message=_noop)
    assert reg.verify_token("skydive-mac", _TOKEN_A) is True
    assert reg.verify_token("skydive-mac", _TOKEN_B) is False
    assert reg.verify_token("unknown-bot", _TOKEN_A) is False


def test_edge_bridge_websocket_auth_heartbeat_and_forwarding(tmp_path: Path) -> None:
    """验证 /ws/edge/v1/{bot_id} 鉴权拒绝、禁止查询参数令牌、心跳与双向帧转发。"""
    app = _make_app(tmp_path)
    received: list[str] = []
    states: list[tuple[bool, dict[str, Any]]] = []

    async def _on_msg(raw: str) -> None:
        received.append(raw)

    async def _on_state(connected: bool, info: dict[str, Any]) -> None:
        states.append((connected, info))

    with TestClient(app) as client:
        bridge: EdgeBridgeRegistry = app.state.core.edge_bridge

        # 1. 未注册通道 -> 1008 拒绝
        with pytest.raises(WebSocketDisconnect) as exc_unreg:
            with client.websocket_connect(
                "/ws/edge/v1/skydive-mac",
                headers={"Authorization": f"Bearer {_TOKEN_A}"},
            ) as ws:
                ws.receive_text()
        assert exc_unreg.value.code == 1008

        bridge.register_channel(
            "skydive-mac",
            token=_TOKEN_A,
            on_message=_on_msg,
            on_state_change=_on_state,
        )

        # 2. 通过 URL 查询参数传令牌 -> 1008 拒绝
        with pytest.raises(WebSocketDisconnect) as exc_query:
            with client.websocket_connect(
                f"/ws/edge/v1/skydive-mac?token={_TOKEN_A}",
                headers={"Authorization": f"Bearer {_TOKEN_A}"},
            ) as ws:
                ws.receive_text()
        assert exc_query.value.code == 1008

        # 3. 错误令牌 -> 1008 拒绝
        with pytest.raises(WebSocketDisconnect) as exc_bad:
            with client.websocket_connect(
                "/ws/edge/v1/skydive-mac",
                headers={"Authorization": f"Bearer {_TOKEN_B}"},
            ) as ws:
                ws.receive_text()
        assert exc_bad.value.code == 1008

        # 4. 正确 Bearer 令牌建连 -> 子协议回显、心跳与转发、peer 脱敏
        with client.websocket_connect(
            "/ws/edge/v1/skydive-mac",
            headers={
                "Authorization": f"Bearer {_TOKEN_A}",
                "X-BotBod-Edge-Id": "macbook-pro",
                "X-BotBod-Edge-Version": "0.1.0",
                "X-BotBod-Edge-Platform": "darwin",
            },
            subprotocols=[EDGE_BRIDGE_SUBPROTOCOL],
        ) as ws:
            assert ws.accepted_subprotocol == EDGE_BRIDGE_SUBPROTOCOL
            assert bridge.is_connected("skydive-mac") is True
            peer = bridge.get_peer_info("skydive-mac")
            assert peer is not None
            assert peer["edge_id"] == "macbook-pro"
            assert peer["platform"] == "darwin"
            assert _TOKEN_A not in json.dumps(peer)

            ws.send_text(json.dumps({"type": "edge_ping"}))
            pong = json.loads(ws.receive_text())
            assert pong["type"] == "edge_pong"

            ws.send_text(json.dumps({"type": "ready", "version": "0.1.0"}))
            # 再发一条 ping 确保服务端已顺序处理完 ready
            ws.send_text(json.dumps({"type": "edge_ping"}))
            assert json.loads(ws.receive_text())["type"] == "edge_pong"
            assert any('"ready"' in item for item in received)

        assert bridge.is_connected("skydive-mac") is False
        assert states[0][0] is True
        assert states[-1][0] is False

    # 确认审计账本中未泄露令牌原文
    audit_text = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert _TOKEN_A not in audit_text
    assert _TOKEN_B not in audit_text


@pytest.mark.asyncio
async def test_edge_bridge_single_active_and_token_rotation() -> None:
    """验证同 bot_id 令牌轮转触发 4003 关闭旧连接。"""
    reg = EdgeBridgeRegistry()
    closed: list[tuple[int, str]] = []

    class _DummyWs:
        async def close(self, code: int = 1000, reason: str = "") -> None:
            closed.append((code, reason))

    async def _noop(_raw: str) -> None:
        return None

    reg.register_channel("skydive-mac", token=_TOKEN_A, on_message=_noop)
    reg._slots["skydive-mac"].websocket = _DummyWs()  # type: ignore[assignment]
    reg.register_channel("skydive-mac", token=_TOKEN_B, on_message=_noop)
    await asyncio.sleep(0.02)
    assert (4003, "token_rotated") in closed
    assert reg.is_connected("skydive-mac") is False


def test_reverse_ws_deployment_scope_is_cloud() -> None:
    """验证 skydive-mac 在 reverse_ws 模式下归类为 cloud，stdio 仍为 local_only。"""
    scope_cloud = classify_bot_deployment_scope(
        bot_id="skydive-mac",
        config={"transport_mode": "reverse_ws"},
    )
    assert scope_cloud["deployment_scope"] == "cloud"
    assert scope_cloud["works_without_pc"] is True

    scope_local = classify_bot_deployment_scope(
        bot_id="skydive-mac",
        config={"transport_mode": "stdio"},
    )
    assert scope_local["deployment_scope"] == "local_only"


class _FakeAsyncWebSocket:
    """用于直接驱动 EdgeBridgeRegistry.handle_websocket 的轻量异步套接字桩。"""

    def __init__(
        self,
        *,
        headers: dict[str, str],
        query: str = "",
        client_host: str = "198.51.100.24",
    ) -> None:
        self.headers = Headers(headers)
        self.query_params = QueryParams(query)
        self.client = SimpleNamespace(host=client_host, port=54321)
        self.accepted_subprotocol: str | None = None
        self.closed_code: int | None = None
        self.closed_reason: str = ""
        self._incoming: asyncio.Queue[str | None] = asyncio.Queue()
        self.outgoing: asyncio.Queue[str] = asyncio.Queue()
        self._closed = False

    async def accept(self, subprotocol: str | None = None) -> None:
        self.accepted_subprotocol = subprotocol

    async def send_text(self, data: str) -> None:
        if self._closed:
            raise RuntimeError("socket closed")
        await self.outgoing.put(data)

    async def receive_text(self) -> str:
        item = await self._incoming.get()
        if item is None:
            raise WebSocketDisconnect(code=self.closed_code or 1006)
        return item

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if not self._closed:
            self._closed = True
            self.closed_code = code
            self.closed_reason = reason
            await self._incoming.put(None)

    async def feed_from_edge(self, frame: dict[str, Any]) -> None:
        await self._incoming.put(json.dumps(frame, ensure_ascii=False, separators=(",", ":")))

    async def disconnect(self, code: int = 1006) -> None:
        await self.close(code=code, reason="edge_disconnect")


class _StubDefaultAdapter:
    """满足默认路由占位的最小内存适配器桩。"""

    def __init__(self, bot_id: str = "bot-default") -> None:
        self.bot_id = bot_id

    async def dispatch_turn(self, turn_ctx: Any) -> DispatchAck:
        del turn_ctx
        return DispatchAck(
            task_id="task-default-1",
            accepted=True,
            status="queued",
            accepted_at_ms=int(time.time() * 1000),
        )

    async def cancel_task(self, task_id: str) -> dict[str, Any]:
        return {"cancelled": True, "task_id": task_id}

    async def submit_approval(self, approval_id: str, decision: Any) -> Any:
        del approval_id, decision
        return None

    async def subscribe_events(self, sink: Any) -> None:
        del sink

    async def open_voice_stream(self, session: Any) -> Any:
        del session
        return None

    async def health_check(self) -> HealthStatus:
        return HealthStatus(healthy=True, status="ok", latency_ms=1.0, detail="ok")

    async def close(self) -> None:
        return None


async def _drain_translator(translator: BbpLiteTranslator, sub: Any) -> None:
    while True:
        try:
            event = await asyncio.wait_for(sub.get(), timeout=0.05)
        except TimeoutError:
            break
        await translator.handle_outbound_event(event)


@pytest.mark.asyncio
async def test_plugin_loader_injects_edge_bridge_and_skydive_reverse_ws_e2e(
    tmp_path: Path,
) -> None:
    """验证 PluginLoader 自动注入 edge_bridge 与 SkydiveMacAdapter 反向长连全链路。"""
    cfg = load_config(
        env={
            "BOTBOD_DATA_DIR": str(tmp_path),
            "BOTBOD_AUTO_TTS_ON_BOT_REPLY": "false",
        },
        overrides={
            "db_path": tmp_path / "hub.sqlite3",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": _REPO_ROOT / "adapters",
            "media_stub_mode": "deterministic",
            "extra_sections": {
                "adapters": {
                    "skydive-mac": {
                        "transport_mode": "reverse_ws",
                        "edge_token": _TOKEN_A,
                    }
                }
            },
        },
    )
    core = HubCore(cfg)
    loader = PluginLoader(cfg, edge_bridge=core.edge_bridge)
    load_res = loader.discover_and_load(enabled_bots=["skydive-mac"])
    assert "skydive-mac" in load_res.loaded, f"加载失败或被跳过: {load_res.skipped}"
    rec = load_res.loaded["skydive-mac"]
    assert (rec.manifest.capabilities.model_extra or {}).get("edge_bridge") is True
    adapter = rec.proxy.adapter
    assert getattr(adapter, "_edge_bridge", None) is core.edge_bridge

    default_manifest = AdapterManifest(
        schema_version="1.0",
        id="bot-default",
        display_name="默认助手",
        version="0.1.0",
        maturity=AdapterMaturity.COMPANION_SDK,
        compatible_hub=">=0.1.0,<0.2.0",
        capabilities=AdapterCapabilities(
            async_task=True,
            realtime_voice=False,
            outbound_mcp=False,
            approval_native=False,
        ),
    )
    core.router.register_adapter(
        "bot-default", _StubDefaultAdapter(), manifest=default_manifest, make_default=True
    )
    core.router.register_adapter("skydive-mac", adapter, manifest=rec.manifest)
    core.router.set_voice_aliases({"skydive-mac": _DEFAULT_VOICE_ALIASES["skydive-mac"]})

    store = ConsoleStateStore(cfg)
    assert store.data_root == tmp_path
    store.update_network(mode="named_tunnel", public_base_url="https://hub.example.com")
    store.save_bot_entry(
        "skydive-mac",
        enabled=True,
        public_config={"transport_mode": "reverse_ws"},
        secret_updates={"edge_token": _TOKEN_A},
    )
    orchestrator = ConsoleOrchestrator(
        runtime=SimpleNamespace(core=core, config=cfg),
        plugin_dirs=[_REPO_ROOT / "adapters"],
        store=store,
    )

    def _get_skydive_card() -> dict[str, Any]:
        cards = orchestrator.list_bot_cards(lang="zh-CN")["bots"]
        return next(c for c in cards if c["bot_id"] == "skydive-mac")

    ws_task: asyncio.Task[None] | None = None
    responder_task: asyncio.Task[None] | None = None
    await core.startup()
    try:
        # 1. 启动后 subscribe_events 应已自动注册反向通道，且卡片归类为 cloud 与未连入
        assert core.edge_bridge.is_registered("skydive-mac") is True
        card_offline = _get_skydive_card()
        assert card_offline["deployment_scope"] == "cloud"
        assert card_offline["works_without_pc"] is True
        assert (
            card_offline["auto_endpoints"]["edge_ws_url"]
            == "wss://hub.example.com/ws/edge/v1/skydive-mac"
        )
        assert card_offline["auto_endpoints"]["edge_connected"] is False
        assert card_offline["auto_endpoints"]["edge_peer"] is None
        assert _TOKEN_A not in json.dumps(card_offline, ensure_ascii=False)

        health_offline = await adapter.health_check()
        assert health_offline.healthy is False
        assert str(health_offline.status.value) == "unavailable"
        assert _TOKEN_A not in str(health_offline.detail)

        # 2. 启动异步假 WebSocket 驱动真实 EdgeBridgeRegistry，并模拟 Mac 代理响应
        fake_ws = _FakeAsyncWebSocket(
            headers={
                "Authorization": f"Bearer {_TOKEN_A}",
                "Sec-WebSocket-Protocol": EDGE_BRIDGE_SUBPROTOCOL,
                "X-BotBod-Edge-Id": "studio-mac",
                "X-BotBod-Edge-Version": "0.1.0",
                "X-BotBod-Edge-Platform": "darwin",
            }
        )
        received_ops: list[tuple[str, dict[str, Any]]] = []

        async def _fake_edge_responder() -> None:
            while True:
                raw = await fake_ws.outgoing.get()
                req = json.loads(raw)
                op = str(req.get("op") or "")
                req_id = req.get("id")
                if not op:
                    continue
                received_ops.append((op, req))
                if op == "health":
                    await fake_ws.feed_from_edge(
                        {
                            "type": "response",
                            "id": req_id,
                            "ok": True,
                            "data": {"ready": True, "state": "idle", "detail": "skydive_closed"},
                        }
                    )
                elif op == "start_voice":
                    await fake_ws.feed_from_edge(
                        {
                            "type": "response",
                            "id": req_id,
                            "ok": True,
                            "data": {
                                "voice_active": True,
                                "already_active": False,
                                "state": "voice_active",
                            },
                        }
                    )

        ws_task = asyncio.create_task(core.edge_bridge.handle_websocket("skydive-mac", fake_ws))
        responder_task = asyncio.create_task(_fake_edge_responder())
        for _ in range(40):
            if core.edge_bridge.is_connected("skydive-mac"):
                break
            await asyncio.sleep(0.01)

        assert core.edge_bridge.is_connected("skydive-mac") is True
        assert fake_ws.accepted_subprotocol == EDGE_BRIDGE_SUBPROTOCOL
        card_online = _get_skydive_card()
        assert card_online["auto_endpoints"]["edge_connected"] is True
        assert card_online["auto_endpoints"]["edge_peer"]["edge_id"] == "studio-mac"
        assert _TOKEN_A not in json.dumps(card_online, ensure_ascii=False)

        # 3. 连入后健康检查应双向往返并返回 ok 且附带边缘节点标识
        health_online = await adapter.health_check()
        assert health_online.healthy is True
        assert str(health_online.status.value) == "ok"
        assert "studio-mac" in str(health_online.detail)
        assert any(op == "health" for op, _ in received_ops)

        # 4. 语音唤醒“打开 Skydive”经真实 EdgeBridgeRegistry 下发 start_voice 并推监听态
        await core.register_device(
            DeviceRegistrationInput(
                node_id="node-edge",
                display_name="云端圆屏",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32s3",
                device_family="desktop_companion",
                model_id="botbod-waveshare-s3-175c",
                firmware_version="0.4.0",
                active_bot_id="bot-default",
            )
        )
        sent_json: list[dict[str, Any]] = []
        seq = 0

        def _next_seq() -> int:
            nonlocal seq
            seq += 1
            return seq

        async def _send_json(obj: dict[str, Any]) -> None:
            sent_json.append(obj)

        async def _send_bytes(raw: bytes) -> None:
            del raw

        async def _on_reg(_nid: str) -> None:
            return None

        sub = core.subscribe_events(node_id="node-edge")
        translator = BbpLiteTranslator(
            core=core,
            auth_device_id="node-edge",
            send_json=_send_json,
            send_bytes=_send_bytes,
            next_seq=_next_seq,
            on_registered=_on_reg,
        )
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "device.manifest",
                {
                    "node_id": "node-edge",
                    "model_id": "botbod-waveshare-s3-175c",
                    "display_name": "云端圆屏",
                    "firmware_version": "0.4.0",
                    "audio": {"codecs": ["pcm16le"], "sample_rates": [16000], "frame_ms": 20},
                    "capabilities": {
                        "buttons": True,
                        "sensors": False,
                        "camera": False,
                        "offline_queue": False,
                        "approval_ack": True,
                    },
                },
                seq=0,
            )
        )
        await _drain_translator(translator, sub)
        sent_json.clear()

        await core.submit_turn(
            TurnRequest(
                turn_id="edge-t1",
                node_id="node-edge",
                modality=TurnModality.TEXT,
                text="打开 Skydive",
            )
        )
        await asyncio.sleep(0.1)
        await _drain_translator(translator, sub)
        assert any(op == "start_voice" for op, _ in received_ops)
        assert any(
            m["type"] == "turn.ack" and m["payload"]["state"] == "listening" for m in sent_json
        )
        sent_json.clear()

        # 5. 模拟远端 Mac 断连 -> 卡片状态归离线且伴随监听态复位为 idle
        await fake_ws.disconnect(code=1006)
        await asyncio.wait_for(ws_task, timeout=2.0)
        ws_task = None
        await asyncio.sleep(0.08)
        await _drain_translator(translator, sub)
        assert core.edge_bridge.is_connected("skydive-mac") is False
        assert _get_skydive_card()["auto_endpoints"]["edge_connected"] is False
        assert any(m["type"] == "ui.state" and m["payload"]["state"] == "idle" for m in sent_json)
    finally:
        if responder_task is not None and not responder_task.done():
            responder_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await responder_task
        if ws_task is not None and not ws_task.done():
            ws_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ws_task
        await core.shutdown()

    audit_text = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert _TOKEN_A not in audit_text


@pytest.mark.asyncio
async def test_custom_bot_id_skydive_reverse_ws_isolates_channels() -> None:
    """验证多台 Mac 使用自定义 bot_id 时各自注册独立反向通道且互不串线。"""
    from botbod_adapter_skydive_mac import SkydiveMacAdapter

    bridge = EdgeBridgeRegistry()
    home_adapter = SkydiveMacAdapter(
        config={"bot_id": "skydive-home", "transport_mode": "reverse_ws", "edge_token": _TOKEN_A},
        edge_bridge=bridge,
    )
    office_adapter = SkydiveMacAdapter(
        config={"bot_id": "skydive-office", "transport_mode": "reverse_ws", "edge_token": _TOKEN_B},
        edge_bridge=bridge,
    )

    class _DummySink:
        async def emit(self, event: Any) -> None:
            del event

    try:
        await home_adapter.subscribe_events(_DummySink())  # type: ignore[arg-type]
        await office_adapter.subscribe_events(_DummySink())  # type: ignore[arg-type]
        assert bridge.is_registered("skydive-home") is True
        assert bridge.is_registered("skydive-office") is True
        assert bridge.is_registered("skydive-mac") is False
        assert bridge.verify_token("skydive-home", _TOKEN_A) is True
        assert bridge.verify_token("skydive-home", _TOKEN_B) is False
        assert bridge.verify_token("skydive-office", _TOKEN_B) is True
        assert bridge.verify_token("skydive-office", _TOKEN_A) is False
    finally:
        await home_adapter.close()
        await office_adapter.close()
    assert bridge.is_registered("skydive-home") is False
    assert bridge.is_registered("skydive-office") is False
