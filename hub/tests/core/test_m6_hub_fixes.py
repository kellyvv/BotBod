"""中枢核心、自主配网服务、BBP-Lite 网关与媒体管线回归单测。"""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
import struct
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp.server.mcpserver import MCPServer

from botbod_hub.config import ConfigError, HubConfig, load_config
from botbod_hub.core import (
    HubCore,
    MediaItem,
    MediaKind,
    OutboundEvent,
    TerminalState,
    TerminalStateMachine,
)
from botbod_hub.core.plugin_loader import PluginLoader
from botbod_hub.gateways.bbp_lite.models import build_bbp_envelope, validate_bbp_envelope
from botbod_hub.gateways.bbp_lite.translator import BbpLiteTranslator
from botbod_hub.mcp_server.tools import register_physical_tools
from botbod_hub.media import MediaPipeline, MediaPipelineError
from botbod_hub.media.codecs import CodecRegistry
from botbod_hub.media.codecs.wav import pack_pcm16_to_wav
from botbod_hub.media.errors import MediaErrorCode
from botbod_hub.media.pipeline import MAX_STAGED_IMAGE_BYTES, MAX_STAGED_TEXT_BYTES
from botbod_hub.provisioning import (
    ProvisioningAuthError,
    ProvisioningTokenService,
    sanitize_model_name,
)
from botbod_hub.registry.models import (
    MODEL_NAME_RE,
    DeviceProtocol,
    DeviceRegistrationInput,
)


def test_bbp_ui_state_idle_passes_strict_schema() -> None:
    """ui.state 载荷下发 state='idle' 通过 envelope.schema.json 强校验。"""
    env = build_bbp_envelope(
        "ui.state",
        {"widget_id": "terminal_state", "state": TerminalState.IDLE.value},
        seq=1,
    )
    assert env["type"] == "ui.state"
    assert env["payload"]["state"] == "idle"


def test_sanitize_model_name_handles_chinese_and_special_chars() -> None:
    """中文展示名与非法字符经清洗或回退后始终匹配 MODEL_NAME_RE。"""
    coze_name = sanitize_model_name("字节扣子（Coze）", bot_id="coze")
    assert MODEL_NAME_RE.fullmatch(coze_name)
    assert coze_name == "Coze"

    xiaodou_name = sanitize_model_name("字节小豆（开放通道过渡桥）", bot_id="bytedance-xiaodou")
    assert MODEL_NAME_RE.fullmatch(xiaodou_name)
    assert xiaodou_name == "bytedance-xiaodou"

    fallback_name = sanitize_model_name('"\n\\中文', bot_id="")
    assert MODEL_NAME_RE.fullmatch(fallback_name)
    assert fallback_name == "BotBod"


def test_state_machine_begin_turn_preempts_thinking_state() -> None:
    """F25-02：处于 THINKING 态时允许新一轮 begin_turn 自动抢占并切入 LISTENING。"""
    sm = TerminalStateMachine()
    sm.mark_online("node-think", active_bot_id="openai-dots")
    sm.begin_turn("node-think", "openai-dots", "t-1")
    sm.mark_turn_dispatched("node-think", "openai-dots", "t-1", "task-1")
    assert sm.get_state("node-think", "openai-dots") == TerminalState.THINKING

    rec = sm.begin_turn("node-think", "openai-dots", "t-2")
    assert rec.to_state == TerminalState.LISTENING
    assert sm.get_state("node-think", "openai-dots") == TerminalState.LISTENING


class _DummyMemoryAdapter:
    def __init__(self, bot_id: str, *, companion_name: str | None = None) -> None:
        self.bot_id = bot_id
        self.realtime_voice_enabled = True
        self._sinks: list[Any] = []
        self.health_calls = 0
        self.resolved_invokes: list[tuple[str, Any]] = []
        if companion_name is not None:
            self.last_companion_name: str | None = companion_name
            self._next_companion_name = companion_name

    async def health_check(self) -> dict[str, Any]:
        self.health_calls += 1
        if hasattr(self, "_next_companion_name"):
            self.last_companion_name = self._next_companion_name
        return {"healthy": True, "status": "ok", "latency_ms": 1.0, "detail": "ok"}

    async def dispatch_turn(self, turn_ctx: Any) -> dict[str, Any]:
        return {
            "accepted": True,
            "task_id": f"task-{turn_ctx.turn_id}",
            "status": "running",
            "accepted_at_ms": 1000,
        }

    async def cancel_task(self, task_id: str) -> dict[str, Any]:
        return {"task_id": task_id, "cancelled": True, "final_state": "cancelled"}

    async def submit_approval(self, approval_id: str, decision: Any) -> dict[str, Any]:
        return {"accepted": True, "approval_id": approval_id}

    async def subscribe_events(self, sink: Any) -> None:
        self._sinks.append(sink)

    async def open_voice_stream(self, session: Any) -> dict[str, Any]:
        return {"stream_id": "vs-1", "session_id": "s-1", "active": True}

    async def resolve_device_invoke(self, invoke_id: str, output: Any) -> bool:
        self.resolved_invokes.append((invoke_id, output))
        return True


async def test_proactive_inbound_event_routes_to_matching_active_bot_only(tmp_path: Path) -> None:
    """F24-03/F25-03：无 node_id 的主动入站推流仅路由至激活对应 Bot 的在线节点，绝不跨 Bot 泄露。"""
    cfg = load_config(
        overrides={
            "db_path": tmp_path / "hub.db",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": tmp_path / "empty_plugins",
        }
    )
    core = HubCore(cfg)
    companion = _DummyMemoryAdapter("local-companion", companion_name="My Companion")
    grok = _DummyMemoryAdapter("grok-bot")
    core.router.register_adapter("local-companion", companion)
    core.router.register_adapter("grok-bot", grok)
    await core.startup()
    try:
        await core.register_device(
            {
                "node_id": "bbp-companion-node",
                "model_id": "esp32-4g",
                "display_name": "CompanionNode",
                "firmware_version": "1.0.0",
                "active_bot_id": "local-companion",
                "audio": {"codecs": ["opus"], "sample_rates": [16000], "frame_ms": 20},
                "capabilities": {
                    "buttons": True,
                    "sensors": True,
                    "camera": False,
                    "offline_queue": False,
                },
            },
            protocol=DeviceProtocol.BBP_LITE,
        )
        await core.register_device(
            {
                "node_id": "bbp-grok-node",
                "model_id": "esp32-4g",
                "display_name": "GrokNode",
                "firmware_version": "1.0.0",
                "active_bot_id": "grok-bot",
                "audio": {"codecs": ["opus"], "sample_rates": [16000], "frame_ms": 20},
                "capabilities": {
                    "buttons": True,
                    "sensors": True,
                    "camera": False,
                    "offline_queue": False,
                },
            },
            protocol=DeviceProtocol.BBP_LITE,
        )

        sub_companion = core.subscribe_events(
            node_id="bbp-companion-node", event_types=("text_delta",)
        )
        sub_grok = core.subscribe_events(node_id="bbp-grok-node", event_types=("text_delta",))

        for sink in companion._sinks:
            await sink.emit(
                OutboundEvent.text_delta(
                    bot_id="local-companion",
                    session_id="s2-sub",
                    text="主动入站文本",
                    final=True,
                )
            )

        ev = await sub_companion.get(timeout=1.5)
        assert ev.node_id == "bbp-companion-node"
        assert ev.payload["text"] == "主动入站文本"
        assert sub_grok.qsize == 0

        sub_companion.close()
        sub_grok.close()
    finally:
        await core.shutdown()


async def test_controlled_media_staging_and_plugin_loader_injection(tmp_path: Path) -> None:
    """F24-04：受控媒体暂存仅凭 hub-media://<sha256> 解析并拒绝路径穿越；仅向声明参数插件注入。"""
    cfg = load_config(
        overrides={
            "db_path": tmp_path / "hub.db",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": tmp_path / "plugins",
        }
    )
    core = HubCore(cfg)
    try:
        png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        digest, ref_uri = core.media.stage_media_bytes(png_bytes, mime_type="image/png")
        assert ref_uri == f"hub-media://{digest}"
        assert len(ref_uri) < 512

        item = MediaItem(
            kind=MediaKind.IMAGE,
            mime_type="image/png",
            byte_length=len(png_bytes),
            sha256=digest,
            ref_uri=ref_uri,
        )
        assert core.router.media_resolver is not None
        assert core.router.media_resolver(item) == png_bytes

        # 非法协议与路径穿越必须被严格拒绝
        bad_item = MediaItem(
            kind=MediaKind.IMAGE,
            mime_type="image/png",
            byte_length=len(png_bytes),
            sha256=digest,
            ref_uri="file:///etc/passwd",
        )
        with pytest.raises(MediaPipelineError):
            core.router.media_resolver(bad_item)

        # 验证 PluginLoader 仅向显式声明 media_resolver 的适配器注入
        p_with = tmp_path / "plugins" / "bot-with"
        p_with.mkdir(parents=True)
        (p_with / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "id": "bot-with",
                    "display_name": "BotWith",
                    "version": "1.0.0",
                    "maturity": "native",
                    "compatible_hub": ">=0.1.0,<1.0.0",
                    "entrypoint": "mod_with:AdapterWith",
                    "capabilities": {
                        "async_task": True,
                        "realtime_voice": False,
                        "outbound_mcp": False,
                        "approval_native": False,
                    },
                }
            ),
            encoding="utf-8",
        )
        (p_with / "mod_with.py").write_text(
            "class AdapterWith:\n"
            "    def __init__(self, config=None, *, media_resolver=None, **kw):\n"
            "        self.media_resolver = media_resolver\n"
            "        self.kw = kw\n"
            "    async def health_check(self): return {}\n"
            "    async def dispatch_turn(self, ctx): return {}\n"
            "    async def cancel_task(self, tid): return {}\n"
            "    async def submit_approval(self, aid, d): return {}\n"
            "    async def subscribe_events(self, s): pass\n"
            "    async def open_voice_stream(self, s): return {}\n",
            encoding="utf-8",
        )

        p_without = tmp_path / "plugins" / "bot-without"
        p_without.mkdir(parents=True)
        (p_without / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "id": "bot-without",
                    "display_name": "BotWithout",
                    "version": "1.0.0",
                    "maturity": "native",
                    "compatible_hub": ">=0.1.0,<1.0.0",
                    "entrypoint": "mod_without:AdapterWithout",
                    "capabilities": {
                        "async_task": True,
                        "realtime_voice": False,
                        "outbound_mcp": False,
                        "approval_native": False,
                    },
                }
            ),
            encoding="utf-8",
        )
        (p_without / "mod_without.py").write_text(
            "class AdapterWithout:\n"
            "    def __init__(self, config=None, **kw):\n"
            "        self.kw = kw\n"
            "    async def health_check(self): return {}\n"
            "    async def dispatch_turn(self, ctx): return {}\n"
            "    async def cancel_task(self, tid): return {}\n"
            "    async def submit_approval(self, aid, d): return {}\n"
            "    async def subscribe_events(self, s): pass\n"
            "    async def open_voice_stream(self, s): return {}\n",
            encoding="utf-8",
        )

        loader = PluginLoader(cfg, media_resolver=core.router.media_resolver)
        res = loader.discover_and_load(enabled_bots=("bot-with", "bot-without"))
        assert res.loaded["bot-with"].proxy.adapter.media_resolver is core.router.media_resolver
        assert "media_resolver" not in res.loaded["bot-without"].proxy.adapter.kw
    finally:
        await core.shutdown()


async def test_coze_device_invoke_bridge_enforces_policy_and_audit(tmp_path: Path) -> None:
    """F27-05：适配器发出的 botbod_read_sensors 须经策略评估与审计记账后回填真实设备结果。"""
    cfg = load_config(
        overrides={
            "db_path": tmp_path / "hub.db",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": tmp_path / "empty_plugins",
        }
    )
    core = HubCore(cfg)
    coze_sim = _DummyMemoryAdapter("coze")
    core.router.register_adapter("coze", coze_sim)
    await core.startup()
    try:
        await core.register_device(
            {
                "node_id": "bbp-sensor-node",
                "model_id": "esp32-4g",
                "display_name": "SensorNode",
                "firmware_version": "1.0.0",
                "active_bot_id": "coze",
                "allowed_bots": ["coze"],
                "audio": {"codecs": ["opus"], "sample_rates": [16000], "frame_ms": 20},
                "capabilities": {
                    "buttons": True,
                    "sensors": True,
                    "camera": False,
                    "offline_queue": False,
                },
            },
            protocol=DeviceProtocol.BBP_LITE,
        )

        # 1. 合规请求：经 PolicyEngine + AuditLedger 放行并回填真实注册表遥测快照
        for sink in coze_sim._sinks:
            await sink.emit(
                OutboundEvent.device_invoke(
                    bot_id="coze",
                    session_id="sess-s1",
                    node_id="bbp-sensor-node",
                    invoke_id="inv-allow-01",
                    command="botbod_read_sensors",
                    params={},
                )
            )
        for _ in range(40):
            if coze_sim.resolved_invokes:
                break
            await asyncio.sleep(0.05)
        assert len(coze_sim.resolved_invokes) == 1
        inv_id, raw_out = coze_sim.resolved_invokes[0]
        assert inv_id == "inv-allow-01"
        parsed = json.loads(raw_out)
        assert parsed["ok"] is True
        assert parsed["node_id"] == "bbp-sensor-node"
        assert parsed["sensors_supported"] is True
        assert parsed["audit_entry_hash"]

        # 2. 越权传感器请求：必须触发 PolicyEngine 阻断并记录 block 审计
        for sink in coze_sim._sinks:
            await sink.emit(
                OutboundEvent.device_invoke(
                    bot_id="coze",
                    session_id="sess-s1",
                    node_id="bbp-sensor-node",
                    invoke_id="inv-block-02",
                    command="botbod_read_sensors",
                    params={"sensor_names": ["undeclared_gps"]},
                )
            )
        for _ in range(40):
            if len(coze_sim.resolved_invokes) >= 2:
                break
            await asyncio.sleep(0.05)
        assert len(coze_sim.resolved_invokes) == 2
        _, blocked_raw = coze_sim.resolved_invokes[1]
        blocked_parsed = json.loads(blocked_raw)
        assert blocked_parsed["ok"] is False

        ledger_rows = core.ledger.query(command="botbod_read_sensors", limit=10)
        finals = [r.final for r in ledger_rows]
        assert "allow" in finals
        assert "block" in finals
    finally:
        await core.shutdown()


def test_supported_sensors_mapping_in_bbp_manifest() -> None:
    """R2-1：from_bbp_manifest 聚合去重顶层与能力段 supported_sensors，并支持富终端字段。"""
    bbp_reg = DeviceRegistrationInput.from_bbp_manifest(
        {
            "version": "1.0",
            "type": "device.manifest",
            "id": "m-1",
            "ts": 1700000000000,
            "seq": 1,
            "payload": {
                "node_id": "bbp-sensor-map-01",
                "model_id": "esp32-4g-cat1",
                "display_name": "SensorNode",
                "firmware_version": "1.0.0",
                "supported_sensors": ["temperature_c", "humidity_pct"],
                "audio": {"codecs": ["opus"], "sample_rates": [16000], "frame_ms": 20},
                "capabilities": {
                    "buttons": True,
                    "sensors": True,
                    "camera": False,
                    "offline_queue": False,
                    "sensor_names": ["humidity_pct", "battery_pct"],
                    "supported_sensors": ["pressure_hpa", "temperature_c"],
                },
                "commands_v2": {"botbod.ping": {"description": "健康探测"}},
                "metadata": {"model_name": "SensorNode Pro"},
            },
        }
    )
    assert bbp_reg.sensors == ("temperature_c", "humidity_pct", "battery_pct", "pressure_hpa")
    assert bbp_reg.model_name == "SensorNode Pro"
    assert "botbod.ping" in bbp_reg.commands_v2


def test_provisioning_sqlite_persistence_zero_plaintext_across_restart(tmp_path: Path) -> None:
    """R2-2：ProvisioningTokenService 持久化零明文，显式密钥可跨重启验签且轮转/吊销生效。"""
    db_path = tmp_path / "provisioning.sqlite3"
    secret = "m6-r2-persistent-bootstrap-secret"

    cfg1 = load_config(
        env={},
        overrides={
            "db_path": db_path,
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": tmp_path / "plugins",
            "provisioning_hmac_secret": secret,
        },
    )
    svc1 = ProvisioningTokenService(cfg1)
    sdk_tok = svc1.issue_sdk_token("dev-persist-01")
    pair1 = svc1.mint_tokens("dev-persist-01", sdk_token=sdk_tok)

    # 校验 SQLite 表结构及文件全文零明文令牌残留
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT token_hmac, token_kind, device_id, sdk_token_hmac, used, revoked "
            "FROM provisioning_tokens"
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) == 3
    for token_hmac, kind, dev_id, sdk_hmac, used, revoked in rows:
        assert len(token_hmac) == 64
        assert kind in {"sdk", "access", "refresh"}
        assert dev_id == "dev-persist-01"
        assert used == 0 and revoked == 0
        assert sdk_hmac and len(sdk_hmac) == 64

    raw_db_bytes = db_path.read_bytes()
    for plaintext in (
        secret,
        sdk_tok,
        pair1.access_token,
        pair1.refresh_token,
        "bbsdk_",
        "bbdt_",
        "bbrt_",
    ):
        assert plaintext.encode("utf-8") not in raw_db_bytes

    # 模拟中枢重启：使用相同密钥与 db_path 新建空白内存实例
    cfg2 = load_config(
        env={},
        overrides={
            "db_path": db_path,
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": tmp_path / "plugins",
            "provisioning_hmac_secret": secret,
        },
    )
    svc2 = ProvisioningTokenService(cfg2)
    assert svc2.verify_sdk_token(sdk_tok, device_id="dev-persist-01") == "dev-persist-01"
    assert svc2.verify_access_token(pair1.access_token) == "dev-persist-01"

    # 冒充类型跨重启仍被严格拒绝
    with pytest.raises(ProvisioningAuthError) as exc_misuse:
        svc2.verify_access_token(pair1.refresh_token)
    assert exc_misuse.value.error_code == "REFRESH_TOKEN_MISUSED"

    # 跨重启执行刷新轮转，再次重启后旧刷新令牌不可重放、新访问令牌有效
    pair2 = svc2.refresh_tokens(
        pair1.refresh_token,
        device_id="dev-persist-01",
    )
    svc3 = ProvisioningTokenService(cfg2)
    assert svc3.verify_access_token(pair2.access_token) == "dev-persist-01"
    with pytest.raises(ProvisioningAuthError) as exc_rot:
        svc3.refresh_tokens(pair1.refresh_token, device_id="dev-persist-01")
    assert exc_rot.value.error_code == "REFRESH_TOKEN_ROTATED"

    # 吊销后跨重启依然拒绝
    assert svc3.revoke_token(pair2.access_token) is True
    assert svc3.revoke_device_tokens("dev-persist-01") >= 1
    svc4 = ProvisioningTokenService(cfg2)
    with pytest.raises(ProvisioningAuthError):
        svc4.verify_access_token(pair2.access_token)
    with pytest.raises(ProvisioningAuthError):
        svc4.verify_sdk_token(sdk_tok, device_id="dev-persist-01")

    # 未配置显式密钥时重启生成新随机密钥，旧令牌自然不可验签
    cfg_ephemeral = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "ephemeral.sqlite3",
            "audit_ledger_path": tmp_path / "audit2.jsonl",
            "plugins_dir": tmp_path / "plugins",
            "provisioning_hmac_secret": None,
        },
    )
    svc_eph_1 = ProvisioningTokenService(cfg_ephemeral)
    pair_eph = svc_eph_1.mint_tokens("dev-eph")
    svc_eph_2 = ProvisioningTokenService(cfg_ephemeral)
    with pytest.raises(ProvisioningAuthError):
        svc_eph_2.verify_access_token(pair_eph.access_token)


async def test_mcp_speak_returns_to_idle_and_bbp_projects_ui_state_without_cancel_dup(
    tmp_path: Path,
) -> None:
    """R2-3：mcp_speak 播报后归零 IDLE 并投影 ui.state(idle)，且不破坏 turn.cancel 帧序。"""
    cfg = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "hub.db",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": tmp_path / "empty_plugins",
            "media_stub_mode": "deterministic",
        },
    )
    core = HubCore(cfg)
    grok = _DummyMemoryAdapter("grok-bot")
    core.router.register_adapter("grok-bot", grok, make_default=True)
    await core.startup()
    try:
        sent_json: list[dict[str, Any]] = []
        sent_bytes: list[bytes] = []
        seq_counter = 0

        def _next_seq() -> int:
            nonlocal seq_counter
            val = seq_counter
            seq_counter += 1
            return val

        async def _send_json(obj: dict[str, Any]) -> None:
            sent_json.append(obj)

        async def _send_bytes(data: bytes) -> None:
            sent_bytes.append(data)

        sub_holder: list[Any] = []

        async def _on_reg(nid: str) -> None:
            sub_holder.append(core.subscribe_events(node_id=nid))

        translator = BbpLiteTranslator(
            core=core,
            auth_device_id="bbp-idle-proj",
            send_json=_send_json,
            send_bytes=_send_bytes,
            next_seq=_next_seq,
            on_registered=_on_reg,
        )

        # 1. 注册设备：device_registered 的 agent_status(idle) 不得额外触发 ui.state(idle)
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "device.manifest",
                {
                    "node_id": "bbp-idle-proj",
                    "model_id": "esp32-4g-cat1",
                    "display_name": "IdleNode",
                    "firmware_version": "1.0.0",
                    "active_bot_id": "grok-bot",
                    "audio": {"codecs": ["pcm16le"], "sample_rates": [16000], "frame_ms": 20},
                    "capabilities": {
                        "buttons": True,
                        "sensors": True,
                        "camera": False,
                        "offline_queue": False,
                    },
                },
                seq=0,
            )
        )
        sub = sub_holder[0]
        while sub.qsize > 0:
            ev = await sub.get(timeout=0.5)
            await translator.handle_outbound_event(ev)
        assert not [m for m in sent_json if m["type"] == "ui.state"]

        # 2. mcp_speak 完成后状态机自动归回 IDLE，且投影合法 ui.state(idle)
        await core.mcp_speak(node_id="bbp-idle-proj", bot_id="grok-bot", text="播报完成测试")
        assert core.state_machine.get_state("bbp-idle-proj", "grok-bot") == TerminalState.IDLE
        while sub.qsize > 0:
            ev = await sub.get(timeout=0.5)
            await translator.handle_outbound_event(ev)

        ui_states = [m for m in sent_json if m["type"] == "ui.state"]
        assert len(ui_states) == 1
        validate_bbp_envelope(ui_states[0])
        assert ui_states[0]["payload"] == {"widget_id": "terminal_state", "state": "idle"}
        assert len(sent_bytes) >= 1

        # 3. turn.cancel 仅产生 1 条 turn.done 与 1 条 ui.state(idle)，绝无重复
        sent_json.clear()
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "turn.start",
                {"turn_id": "t-cancel-dedup", "modality": "text"},
                seq=1,
            )
        )
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "turn.cancel",
                {"turn_id": "t-cancel-dedup", "reason": "user_interrupt"},
                seq=2,
            )
        )
        while sub.qsize > 0:
            ev = await sub.get(timeout=0.5)
            await translator.handle_outbound_event(ev)

        types_after_cancel = [m["type"] for m in sent_json]
        assert types_after_cancel == ["turn.ack", "turn.done", "ui.state"]
        sub.close()
    finally:
        await core.shutdown()


async def test_botbod_read_sensors_accepts_flat_and_nested_device_results(
    tmp_path: Path,
) -> None:
    """R2-4：botbod_read_sensors 兼容设备回传扁平传感键值与嵌套 readings 结构。"""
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
        await core.register_device(
            {
                "node_id": "bbp-flat-sensor",
                "model_id": "esp32-4g-cat1",
                "display_name": "FlatSensor",
                "firmware_version": "1.0.0",
                "supported_sensors": ["temperature_c", "battery_pct", "humidity_pct"],
                "audio": {"codecs": ["opus"], "sample_rates": [16000], "frame_ms": 20},
                "capabilities": {
                    "buttons": True,
                    "sensors": True,
                    "camera": False,
                    "offline_queue": False,
                },
            },
            protocol=DeviceProtocol.BBP_LITE,
        )

        mcp_srv = MCPServer("test-m6-sensors")
        register_physical_tools(mcp_srv, core)
        tool = mcp_srv._tool_manager._tools["botbod_read_sensors"]

        sub = core.subscribe_events(node_id="bbp-flat-sensor", event_types=("device_invoke",))

        # 场景 A：扁平传感字典（无 readings 外层包装）
        async def _responder_flat() -> None:
            ev = await sub.get(timeout=2.0)
            await core.submit_device_result(
                node_id="bbp-flat-sensor",
                invoke_id=ev.payload["invoke_id"],
                ok=True,
                payload={
                    "temperature_c": 24.5,
                    "battery_pct": 88,
                    "ok": True,
                    "ts_ms": 1700000000123,
                },
            )

        resp_task = asyncio.create_task(_responder_flat())
        res_flat = await tool.fn(
            context=None,
            node_id="bbp-flat-sensor",
            sensor_names=["temperature_c", "battery_pct"],
        )
        await resp_task
        assert res_flat.is_error is False
        assert res_flat.structured_content is not None
        readings_a = res_flat.structured_content["readings"]
        assert readings_a["temperature_c"] == {"value": 24.5, "unit": "C", "status": "ok"}
        assert readings_a["battery_pct"] == {"value": 88, "unit": "%", "status": "ok"}
        assert "ok" not in readings_a
        assert "ts_ms" not in readings_a
        assert "node_id" not in readings_a
        assert "audit_entry_hash" not in readings_a

        # 场景 B：传统嵌套 readings 字典保持兼容
        async def _responder_nested() -> None:
            ev = await sub.get(timeout=2.0)
            await core.submit_device_result(
                node_id="bbp-flat-sensor",
                invoke_id=ev.payload["invoke_id"],
                ok=True,
                payload={"readings": {"humidity_pct": {"value": 61, "unit": "%", "status": "ok"}}},
            )

        resp_nested_task = asyncio.create_task(_responder_nested())
        res_nested = await tool.fn(
            context=None,
            node_id="bbp-flat-sensor",
            sensor_names=["humidity_pct"],
        )
        await resp_nested_task
        assert res_nested.is_error is False
        assert res_nested.structured_content is not None
        assert res_nested.structured_content["readings"] == {
            "humidity_pct": {"value": 61, "unit": "%", "status": "ok"}
        }
        sub.close()
    finally:
        await core.shutdown()


async def test_http_tts_negotiates_wav_for_frame_codecs_and_fails_closed() -> None:
    """R2-5：HttpTtsEngine 对 opus/lc3/sbc 协商 wav 并本地重采样编码；缺编码器绝不伪造。"""
    seen_formats: list[str] = []

    def _stereo_16k_wav() -> bytes:
        frames = 1600
        stereo_samples: list[int] = []
        for idx in range(frames):
            v = int(7000 * math.sin(2.0 * math.pi * 440.0 * idx / 16000))
            stereo_samples.extend((v, v))
        return pack_pcm16_to_wav(
            struct.pack(f"<{len(stereo_samples)}h", *stereo_samples),
            sample_rate_hz=16000,
            channels=2,
        )

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        fmt = str(body.get("format", "")).lower()
        seen_formats.append(fmt)
        if fmt not in {"wav", "mp3", "pcm16"}:
            return httpx.Response(415, json={"error": "UNSUPPORTED_MEDIA_TYPE"})
        return httpx.Response(
            200,
            content=_stereo_16k_wav(),
            headers={"Content-Type": "audio/wav", "X-TTS-Engine": "remote-wav-only"},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        trust_env=False,
    ) as client:
        pipeline = MediaPipeline.from_hub_config(
            HubConfig(media_stub_mode="disabled"),
            env={"BOTBOD_MEDIA_STUB_URL": "http://127.0.0.1:18080"},
            http_client=client,
        )

        for target_fmt in ("opus", "lc3", "sbc"):
            seen_formats.clear()
            res = await pipeline.synthesize(
                "你好小鸭",
                output_format=target_fmt,
                sample_rate_hz=24000,
            )
            assert seen_formats == ["wav"]
            assert res.codec == target_fmt
            assert res.sample_rate_hz == 24000
            info = pipeline.codecs.get(target_fmt).validate(res.audio_bytes)
            assert info.codec == target_fmt
            assert info.byte_length == len(res.audio_bytes)

        # 流式路径请求 opus 同样必须协商 wav 后输出有效片段
        seen_formats.clear()
        stream_chunks = [
            chunk
            async for chunk in pipeline.stream_synthesize(
                "流式协商测试",
                output_format="opus",
                sample_rate_hz=16000,
            )
        ]
        assert seen_formats == ["wav"]
        stream_bytes = b"".join(stream_chunks)
        assert pipeline.codecs.get("opus").validate(stream_bytes).codec == "opus"

        # 缺少真实编码插件时严禁伪造音频，必须严格抛出 UNSUPPORTED_MEDIA_TYPE
        broken_codecs = CodecRegistry()
        broken_codecs._plugins.pop("opus", None)
        broken_pipeline = MediaPipeline(
            config=pipeline.config,
            codecs=broken_codecs,
            engines=pipeline.engines,
        )
        seen_formats.clear()
        with pytest.raises(MediaPipelineError) as exc_info:
            await broken_pipeline.synthesize("无编码器测试", output_format="opus")
        assert exc_info.value.code == MediaErrorCode.UNSUPPORTED_MEDIA_TYPE
        assert seen_formats == []


async def test_hub_core_resolve_media_item_text_4mib_and_anti_bypass(tmp_path: Path) -> None:
    """修复项 C：HubCore._resolve_media_item 放行 2–4 MiB text/plain 文本并严防非文本伪装绕过。"""
    cfg = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "hub.db",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": tmp_path / "empty_plugins",
        },
    )
    core = HubCore(cfg)
    try:
        # 1. 合法的 2–4 MiB 纯文本附件允许通过 _resolve_media_item 完整解析
        text_bytes = b"A" * (MAX_STAGED_IMAGE_BYTES + 65536)
        assert MAX_STAGED_IMAGE_BYTES < len(text_bytes) <= MAX_STAGED_TEXT_BYTES
        txt_sha, txt_uri = core.media.stage_media_bytes(
            text_bytes,
            mime_type="text/plain",
            max_bytes=MAX_STAGED_TEXT_BYTES,
        )
        txt_item = MediaItem(
            kind=MediaKind.FILE,
            mime_type="text/plain",
            byte_length=len(text_bytes),
            sha256=txt_sha,
            ref_uri=txt_uri,
        )
        assert core._resolve_media_item(txt_item) == text_bytes
        assert (
            core._resolve_media_item(
                {
                    "kind": "file",
                    "mime_type": "text/plain; charset=utf-8",
                    "sha256": txt_sha,
                    "ref_uri": txt_uri,
                }
            )
            == text_bytes
        )

        # 2. 超 2 MiB 的真实图片或音频，即便调用方伪造 MediaItem 为 FILE + text/plain 也必须拦截
        oversized_img = b"\x89PNG\r\n\x1a\n" + b"I" * (MAX_STAGED_IMAGE_BYTES + 1024)
        img_sha, img_uri = core.media.stage_media_bytes(
            oversized_img,
            mime_type="image/png",
            max_bytes=MAX_STAGED_TEXT_BYTES,
        )
        for disguised_item in (
            MediaItem(
                kind=MediaKind.IMAGE,
                mime_type="image/png",
                byte_length=len(oversized_img),
                sha256=img_sha,
                ref_uri=img_uri,
            ),
            MediaItem(
                kind=MediaKind.IMAGE,
                mime_type="text/plain",
                byte_length=len(oversized_img),
                sha256=img_sha,
                ref_uri=img_uri,
            ),
            MediaItem(
                kind=MediaKind.FILE,
                mime_type="text/plain",
                byte_length=len(oversized_img),
                sha256=img_sha,
                ref_uri=img_uri,
            ),
        ):
            with pytest.raises(MediaPipelineError) as exc_info:
                core._resolve_media_item(disguised_item)
            assert exc_info.value.code == MediaErrorCode.PAYLOAD_TOO_LARGE

        oversized_audio = b"RIFF" + b"S" * (MAX_STAGED_IMAGE_BYTES + 2048)
        aud_sha, aud_uri = core.media.stage_media_bytes(
            oversized_audio,
            mime_type="audio/wav",
            max_bytes=MAX_STAGED_TEXT_BYTES,
        )
        with pytest.raises(MediaPipelineError) as aud_exc:
            core._resolve_media_item(
                MediaItem(
                    kind=MediaKind.FILE,
                    mime_type="text/plain",
                    byte_length=len(oversized_audio),
                    sha256=aud_sha,
                    ref_uri=aud_uri,
                )
            )
        assert aud_exc.value.code == MediaErrorCode.PAYLOAD_TOO_LARGE
    finally:
        await core.shutdown()


async def test_sensor_probe_timeout_config_env_and_hub_core_execution(tmp_path: Path) -> None:
    """修复项 E.2：sensor_probe_timeout_s 支持默认、环境变量及 extra_sections 覆盖。"""
    # 1. 默认值与环境变量覆盖
    default_cfg = load_config(env={})
    assert default_cfg.sensor_probe_timeout_s == 0.35

    env_cfg = load_config(env={"BOTBOD_SENSOR_PROBE_TIMEOUT_S": "0.12"})
    assert env_cfg.sensor_probe_timeout_s == 0.12

    # 2. 非法值拦截
    for bad_env in ("", "0", "-0.5", "nan", "inf", "true"):
        with pytest.raises(ConfigError):
            load_config(env={"BOTBOD_SENSOR_PROBE_TIMEOUT_S": bad_env})

    for bad_override in (0.0, -1.0, float("inf"), float("nan"), True):
        with pytest.raises(ConfigError):
            load_config(env={}, overrides={"sensor_probe_timeout_s": bad_override})

    # 3. extra_sections["mcp"]["sensor_probe_timeout_s"] 覆盖与非法值拒绝
    bad_extra_cfg = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "bad_extra.db",
            "audit_ledger_path": tmp_path / "bad_extra.jsonl",
            "plugins_dir": tmp_path / "empty_plugins",
            "extra_sections": {"mcp": {"sensor_probe_timeout_s": -0.2}},
        },
    )
    with pytest.raises(ConfigError):
        HubCore(bad_extra_cfg)

    # 4. HubCore 实际下发自定义短超时（0.05s）并在远小于 0.35s 内超时回退遥测快照
    cfg = load_config(
        env={"BOTBOD_SENSOR_PROBE_TIMEOUT_S": "0.20"},
        overrides={
            "db_path": tmp_path / "hub.db",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": tmp_path / "empty_plugins",
            "extra_sections": {"mcp": {"sensor_probe_timeout_s": 0.05}},
        },
    )
    assert cfg.sensor_probe_timeout_s == 0.20
    core = HubCore(cfg)
    assert core._sensor_probe_timeout_s == 0.05

    coze_sim = _DummyMemoryAdapter("coze")
    core.router.register_adapter("coze", coze_sim)
    await core.startup()
    try:
        await core.register_device(
            {
                "node_id": "bbp-probe-timeout-node",
                "model_id": "esp32-4g",
                "display_name": "ProbeTimeoutNode",
                "firmware_version": "1.0.0",
                "active_bot_id": "coze",
                "allowed_bots": ["coze"],
                "audio": {"codecs": ["opus"], "sample_rates": [16000], "frame_ms": 20},
                "capabilities": {
                    "buttons": True,
                    "sensors": True,
                    "camera": False,
                    "offline_queue": False,
                },
            },
            protocol=DeviceProtocol.BBP_LITE,
        )
        invoke_sub = core.subscribe_events(
            node_id="bbp-probe-timeout-node",
            event_types=("device_invoke",),
        )
        started_at = time.monotonic()
        for sink in coze_sim._sinks:
            await sink.emit(
                OutboundEvent.device_invoke(
                    bot_id="coze",
                    session_id="sess-timeout",
                    node_id="bbp-probe-timeout-node",
                    invoke_id="inv-timeout-01",
                    command="botbod_read_sensors",
                    params={},
                )
            )
        invoke_ev = await invoke_sub.get(timeout=1.0)
        assert invoke_ev.payload["command"] == "sensors.read"
        assert invoke_ev.payload["timeout_ms"] == 50

        for _ in range(40):
            if coze_sim.resolved_invokes:
                break
            await asyncio.sleep(0.01)
        elapsed_s = time.monotonic() - started_at

        assert len(coze_sim.resolved_invokes) == 1
        assert elapsed_s < 0.25
        inv_id, raw_out = coze_sim.resolved_invokes[0]
        assert inv_id == "inv-timeout-01"
        parsed = json.loads(raw_out)
        assert parsed["ok"] is True
        assert parsed["source"] == "device_registry_telemetry"
        invoke_sub.close()
    finally:
        await core.shutdown()

