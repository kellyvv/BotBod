"""ADR-0007 通用语音路由、持久切换、空载唤醒、在途回合取消与南向状态同步回归测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from botbod_hub.config import load_config
from botbod_hub.console.hot_reload import classify_bot_deployment_scope
from botbod_hub.core.hub_core import HubCore
from botbod_hub.core.models import (
    AdapterCapabilities,
    AdapterManifest,
    AdapterMaturity,
    OutboundEvent,
    TerminalState,
    TurnContext,
    TurnModality,
    TurnRequest,
)
from botbod_hub.gateways.bbp_lite.models import build_bbp_envelope
from botbod_hub.gateways.bbp_lite.translator import BbpLiteTranslator
from botbod_hub.registry.models import DeviceProtocol, DeviceRegistrationInput

_REPO_ROOT = Path(__file__).resolve().parents[3]
_BBP_ENVELOPE_SCHEMA = json.loads(
    (_REPO_ROOT / "spec/bbp-lite/v1/envelope.schema.json").read_text(encoding="utf-8")
)


class _StubAdapter:
    """支持手动控制终结与主动推送事件的离线测试适配器。"""

    def __init__(self, bot_id: str, *, auto_finish: bool = True) -> None:
        self.bot_id = bot_id
        self.auto_finish = auto_finish
        self.sinks: list[Any] = []
        self.received_turns: list[TurnContext] = []
        self.cancelled_tasks: list[str] = []

    async def health_check(self) -> dict[str, Any]:
        return {"healthy": True, "status": "ok", "latency_ms": 1.0, "detail": "ok"}

    async def emit_event(self, event: OutboundEvent) -> None:
        for sink in list(self.sinks):
            emit_fn = getattr(sink, "emit", sink)
            await emit_fn(event)

    async def dispatch_turn(self, turn_ctx: TurnContext) -> dict[str, Any]:
        self.received_turns.append(turn_ctx)
        task_id = f"task-{turn_ctx.turn_id}"
        if self.auto_finish:

            async def _done() -> None:
                await self.emit_event(
                    OutboundEvent.task_done(
                        node_id=turn_ctx.node_id,
                        bot_id=self.bot_id,
                        session_id=turn_ctx.session_id,
                        task_id=task_id,
                        summary_text=f"done:{turn_ctx.text or 'wake'}",
                        turn_id=turn_ctx.turn_id,
                    )
                )

            asyncio.create_task(_done())
        return {
            "accepted": True,
            "task_id": task_id,
            "status": "running",
            "accepted_at_ms": 1000,
        }

    async def cancel_task(self, task_id: str) -> dict[str, Any]:
        self.cancelled_tasks.append(task_id)
        return {"task_id": task_id, "cancelled": True, "final_state": "cancelled"}

    async def submit_approval(self, approval_id: str, decision: Any) -> dict[str, Any]:
        del decision
        return {"accepted": True, "approval_id": approval_id}

    async def subscribe_events(self, sink: Any) -> None:
        self.sinks.append(sink)

    async def open_voice_stream(self, session: Any) -> dict[str, Any]:
        del session
        return {"stream_id": "vs-0", "session_id": "s-0", "active": False}


def _make_manifest(
    bot_id: str,
    display_name: str,
    *,
    session_wake: bool = False,
    strip_voice_prefix: bool = False,
) -> AdapterManifest:
    caps_kwargs: dict[str, Any] = {
        "async_task": True,
        "realtime_voice": False,
        "outbound_mcp": False,
        "approval_native": True,
    }
    if session_wake:
        caps_kwargs["session_wake"] = True
    if strip_voice_prefix:
        caps_kwargs["strip_voice_prefix"] = True
    return AdapterManifest(
        id=bot_id,
        display_name=display_name,
        version="0.1.0",
        maturity=AdapterMaturity.COMPANION_SDK,
        compatible_hub=">=0.1.0,<0.2.0",
        capabilities=AdapterCapabilities(**caps_kwargs),
    )


def _make_core(tmp_path: Path) -> HubCore:
    cfg = load_config(
        env={"BOTBOD_AUTO_TTS_ON_BOT_REPLY": "false"},
        overrides={
            "db_path": tmp_path / "hub.sqlite3",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": tmp_path / "empty_plugins",
            "media_stub_mode": "deterministic",
        },
    )
    return HubCore(cfg)


async def _register_node_and_translator(
    core: HubCore,
    node_id: str,
    *,
    active_bot_id: str = "bot-default",
) -> tuple[BbpLiteTranslator, list[dict[str, Any]], Any]:
    await core.register_device(
        DeviceRegistrationInput(
            node_id=node_id,
            display_name="书桌圆屏",
            protocol=DeviceProtocol.BBP_LITE,
            platform="esp32s3",
            device_family="desktop_companion",
            model_id="botbod-waveshare-s3-175c",
            firmware_version="0.4.0",
            active_bot_id=active_bot_id,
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

    sub = core.subscribe_events(node_id=node_id)
    translator = BbpLiteTranslator(
        core=core,
        auth_device_id=node_id,
        send_json=_send_json,
        send_bytes=_send_bytes,
        next_seq=_next_seq,
        on_registered=_on_reg,
    )
    await translator.handle_inbound_envelope(
        build_bbp_envelope(
            "device.manifest",
            {
                "node_id": node_id,
                "model_id": "botbod-waveshare-s3-175c",
                "display_name": "书桌圆屏",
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
    sent_json.clear()
    await _drain(translator, sub)
    sent_json.clear()
    return translator, sent_json, sub


async def _drain(translator: BbpLiteTranslator, sub: Any) -> None:
    while True:
        try:
            ev = await asyncio.wait_for(sub.get(), timeout=0.05)
        except TimeoutError:
            break
        await translator.handle_outbound_event(ev)


@pytest.mark.asyncio
async def test_parse_voice_routing_compatibility_and_modes(tmp_path: Path) -> None:
    """验证结构化语音路由覆盖单轮点名、持久切换、空载唤醒、定向停止、退回默认与英文词边界。"""
    core = _make_core(tmp_path)
    core.router.register_adapter("coze", _StubAdapter("coze"), make_default=True)
    core.router.register_adapter("desktop-bot", _StubAdapter("desktop-bot"))
    core.router.set_voice_aliases(
        {
            "coze": ["扣子", "dots"],
            "desktop-bot": ["skydive", "跳伞"],
        }
    )

    assert core.router.match_voice_alias("问扣子明天几点开会") == "coze"
    # 英文别名词边界：dots 不得误命中 dotspace
    assert core.router.parse_voice_routing("dotspace 是什么") is None

    m_single = core.router.parse_voice_routing("让 Skydive 帮我看下屏幕")
    assert m_single is not None
    assert m_single.bot_id == "desktop-bot"
    assert m_single.mode == "single_turn"
    assert m_single.stripped_text == "帮我看下屏幕"
    assert m_single.wake_requested is False

    m_wake = core.router.parse_voice_routing("请帮我打开 Skydive")
    assert m_wake is not None
    assert m_wake.bot_id == "desktop-bot"
    assert m_wake.mode == "switch_active"
    assert m_wake.wake_requested is True
    assert m_wake.stripped_text == ""

    m_switch = core.router.parse_voice_routing("切换到跳伞")
    assert m_switch is not None
    assert m_switch.bot_id == "desktop-bot"
    assert m_switch.mode == "switch_active"
    assert m_switch.wake_requested is False
    assert m_switch.stripped_text == ""

    m_stop = core.router.parse_voice_routing("退出 Skydive")
    assert m_stop is not None
    assert m_stop.bot_id == "desktop-bot"
    assert m_stop.mode == "stop_target"
    assert m_stop.matched_prefix == "退出"

    m_def = core.router.parse_voice_routing("退回默认。")
    assert m_def is not None
    assert m_def.mode == "switch_default"
    assert m_def.bot_id is None


@pytest.mark.asyncio
async def test_single_turn_vs_persistent_switch_and_session_wake(tmp_path: Path) -> None:
    """验证单轮原文兼容、session_wake 剥离与空载唤醒、普通 Bot 不收空文本及 NVS 隔离。"""
    core = _make_core(tmp_path)
    bot_default = _StubAdapter("bot-default")
    bot_plain = _StubAdapter("bot-plain")
    bot_wake = _StubAdapter("bot-wake")
    core.router.register_adapter(
        "bot-default",
        bot_default,
        manifest=_make_manifest("bot-default", "默认助手"),
        make_default=True,
    )
    core.router.register_adapter(
        "bot-plain", bot_plain, manifest=_make_manifest("bot-plain", "普通助手")
    )
    core.router.register_adapter(
        "bot-wake",
        bot_wake,
        manifest=_make_manifest("bot-wake", "桌面伴侣", session_wake=True),
    )
    core.router.set_voice_aliases(
        {
            "bot-plain": ["普通"],
            "bot-wake": ["跳伞", "skydive"],
        }
    )
    await core.startup()
    try:
        translator, sent_json, sub = await _register_node_and_translator(core, "node-1")

        # 1. 普通 Bot 单轮点名保留原文且不改活跃 Bot、不发 bot.switch 覆写硬件 NVS
        ack1 = await core.submit_turn(
            TurnRequest(
                turn_id="t1",
                node_id="node-1",
                modality=TurnModality.TEXT,
                text="让普通总结今天日程",
            )
        )
        assert ack1.bot_id == "bot-plain"
        assert bot_plain.received_turns[-1].text == "让普通总结今天日程"
        assert core.router.get_active_bot("node-1") == "bot-default"
        await asyncio.sleep(0.05)
        await _drain(translator, sub)
        assert not [m for m in sent_json if m["type"] == "bot.switch"]
        sent_json.clear()

        # 2. 支持 session_wake 的 Bot 单轮点名自动剥离前缀
        ack2 = await core.submit_turn(
            TurnRequest(
                turn_id="t2",
                node_id="node-1",
                modality=TurnModality.TEXT,
                text="让 Skydive，看下当前窗口",
            )
        )
        assert ack2.bot_id == "bot-wake"
        assert bot_wake.received_turns[-1].text == "看下当前窗口"
        assert core.router.get_active_bot("node-1") == "bot-default"
        await asyncio.sleep(0.05)
        await _drain(translator, sub)
        sent_json.clear()

        # 3. 普通 Bot “打开普通”仅持久切换并本地回复，绝不派发空文本
        plain_before = len(bot_plain.received_turns)
        ack3 = await core.submit_turn(
            TurnRequest(turn_id="t3", node_id="node-1", modality=TurnModality.TEXT, text="打开普通")
        )
        assert ack3.accepted is True
        assert ack3.bot_id == "bot-plain"
        assert len(bot_plain.received_turns) == plain_before
        assert core.router.get_active_bot("node-1") == "bot-plain"
        await _drain(translator, sub)
        sw_frames = [m for m in sent_json if m["type"] == "bot.switch"]
        assert sw_frames and sw_frames[-1]["payload"]["active_bot_id"] == "bot-plain"
        sent_json.clear()

        # 4. 支持 session_wake 的 Bot “打开 Skydive”持久切换并派发空载唤醒轮次
        ack4 = await core.submit_turn(
            TurnRequest(
                turn_id="t4",
                node_id="node-1",
                modality=TurnModality.TEXT,
                text="打开 Skydive",
            )
        )
        assert ack4.bot_id == "bot-wake"
        assert core.router.get_active_bot("node-1") == "bot-wake"
        wake_ctx = bot_wake.received_turns[-1]
        assert wake_ctx.text is None
        assert "session_wake" in (wake_ctx.user_intent_summary or "")
        await asyncio.sleep(0.05)
        await _drain(translator, sub)
        sent_json.clear()

        # 5. 定向停止绕过 STOP_PLAYOUT 并把停止语义发给目标 Bot
        ack5 = await core.submit_turn(
            TurnRequest(
                turn_id="t5",
                node_id="node-1",
                modality=TurnModality.TEXT,
                text="停止 Skydive",
            )
        )
        assert ack5.bot_id == "bot-wake"
        assert bot_wake.received_turns[-1].text == "停止"
        await asyncio.sleep(0.05)
        await _drain(translator, sub)
        sent_json.clear()

        # 6. 退回默认切回 bot-default 并同步硬件 NVS
        ack6 = await core.submit_turn(
            TurnRequest(turn_id="t6", node_id="node-1", modality=TurnModality.TEXT, text="退回默认")
        )
        assert ack6.bot_id == "bot-default"
        assert core.router.get_active_bot("node-1") == "bot-default"
        await _drain(translator, sub)
        sw_back = [m for m in sent_json if m["type"] == "bot.switch"]
        assert sw_back and sw_back[-1]["payload"]["active_bot_id"] == "bot-default"
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_explicit_cancel_active_turn_and_companion_listening_sync(tmp_path: Path) -> None:
    """验证显式停止当前操作会取消活跃适配器回合，以及伴随监听态 via turn.ack 合法同步与复位。"""
    core = _make_core(tmp_path)
    bot_slow = _StubAdapter("bot-slow", auto_finish=False)
    core.router.register_adapter(
        "bot-slow",
        bot_slow,
        manifest=_make_manifest("bot-slow", "慢任务伴侣", session_wake=True),
        make_default=True,
    )
    core.router.register_adapter(
        "bot-other",
        _StubAdapter("bot-other"),
        manifest=_make_manifest("bot-other", "副助手"),
    )
    await core.startup()
    try:
        translator, sent_json, sub = await _register_node_and_translator(
            core, "node-2", active_bot_id="bot-slow"
        )

        # 启动一条未完成的长任务
        ack_run = await core.submit_turn(
            TurnRequest(
                turn_id="t-run",
                node_id="node-2",
                modality=TurnModality.TEXT,
                text="慢任务",
            )
        )
        assert core.state_machine.get_state("node-2", "bot-slow") == TerminalState.THINKING

        # 从另一个 Bot 上下文发起“停止当前操作”，应取消 bot-slow 的在途回合
        core.router.switch_bot("node-2", "bot-other", reason="manual")
        ack_cancel = await core.submit_turn(
            TurnRequest(
                turn_id="t-cancel",
                node_id="node-2",
                modality=TurnModality.TEXT,
                text="停止当前操作",
            )
        )
        assert ack_cancel.accepted is True
        assert ack_run.task_id in bot_slow.cancelled_tasks
        assert core.state_machine.get_state("node-2", "bot-slow") == TerminalState.IDLE
        await _drain(translator, sub)
        sent_json.clear()

        # 伴随监听态首次 -> 空闲 -> 二次（验证空闲清理去重键，且均通过冻结 Schema 校验）
        for round_idx in range(2):
            await bot_slow.emit_event(
                OutboundEvent.agent_status(
                    bot_id="bot-slow",
                    session_id="sess-node-2-bot-slow",
                    node_id="node-2",
                    state="listening",
                    detail="companion_voice_active",
                )
            )
            await asyncio.sleep(0.03)
            await _drain(translator, sub)
            listen_acks = [
                m
                for m in sent_json
                if m["type"] == "turn.ack" and m["payload"]["state"] == "listening"
            ]
            assert len(listen_acks) == 1, f"第 {round_idx + 1} 轮未收到伴随监听 turn.ack"
            jsonschema.validate(instance=listen_acks[0], schema=_BBP_ENVELOPE_SCHEMA)
            assert listen_acks[0]["payload"]["activity_label"] == "companion_voice_active"
            sent_json.clear()

            await bot_slow.emit_event(
                OutboundEvent.agent_status(
                    bot_id="bot-slow",
                    session_id="sess-node-2-bot-slow",
                    node_id="node-2",
                    state="idle",
                    detail="companion_voice_idle",
                )
            )
            await asyncio.sleep(0.03)
            await _drain(translator, sub)
            idle_frames = [
                m
                for m in sent_json
                if m["type"] == "ui.state" and m["payload"]["state"] == "idle"
            ]
            assert len(idle_frames) >= 1
            jsonschema.validate(instance=idle_frames[-1], schema=_BBP_ENVELOPE_SCHEMA)
            sent_json.clear()
    finally:
        await core.shutdown()


def test_skydive_mac_classified_as_local_only() -> None:
    """验证控制面部署边界分类将 skydive-mac 归类为仅本机可用。"""
    scope = classify_bot_deployment_scope(bot_id="skydive-mac")
    assert scope["deployment_scope"] == "local_only"
    assert scope["works_without_pc"] is False


def test_plugin_loader_skips_skydive_mac_unless_explicitly_enabled(tmp_path: Path) -> None:
    """验证 PluginLoader 默认跳过未显式启用的 skydive-mac，显式启用后可正常加载。"""
    from botbod_hub.core.plugin_loader import PluginLoader

    cfg_default = load_config(
        overrides={
            "db_path": tmp_path / "d1.sqlite3",
            "audit_ledger_path": tmp_path / "a1.jsonl",
            "plugins_dir": _REPO_ROOT / "adapters",
        }
    )
    res_default = PluginLoader(cfg_default).discover_and_load()
    assert "skydive-mac" not in res_default.loaded

    cfg_enabled = load_config(
        overrides={
            "db_path": tmp_path / "d2.sqlite3",
            "audit_ledger_path": tmp_path / "a2.jsonl",
            "plugins_dir": _REPO_ROOT / "adapters",
            "extra_sections": {"adapters": {"skydive-mac": {"enabled": True}}},
        }
    )
    res_enabled = PluginLoader(cfg_enabled).discover_and_load(enabled_bots=["skydive-mac"])
    assert "skydive-mac" in res_enabled.loaded
    caps = res_enabled.loaded["skydive-mac"].manifest.capabilities
    assert caps.approval_native is True
    assert caps.realtime_voice is False
    assert (caps.model_extra or {}).get("session_wake") is True


@pytest.mark.asyncio
async def test_hub_skydive_adapter_e2e_voice_wake_and_approval(tmp_path: Path) -> None:
    """验证 HubCore + BbpLiteTranslator + SkydiveMacAdapter 端到端语音唤醒与实体审批闭环。"""
    from botbod_adapter_skydive_mac import SkydiveMacAdapter, SkydiveTransport

    from botbod_hub.console.bootstrap import _DEFAULT_VOICE_ALIASES

    class _FakeHostTransport(SkydiveTransport):
        def __init__(self) -> None:
            self._connected = False
            self._handler: Any = None
            self.calls: list[tuple[str, dict[str, Any]]] = []

        @property
        def is_connected(self) -> bool:
            return self._connected

        async def start(self, event_handler: Any = None) -> None:
            self._handler = event_handler
            self._connected = True

        async def request(
            self,
            op: str,
            params: Any = None,
            timeout_s: float = 20.0,
        ) -> dict[str, Any]:
            del timeout_s
            payload = dict(params or {})
            self.calls.append((op, payload))
            if op == "start_voice":
                return {"voice_active": True, "already_active": False, "state": "voice_active"}
            if op == "stop":
                return {"stopped": True, "state": "idle"}
            if op == "run_task":
                return {
                    "task_id": payload.get("task_id", "t"),
                    "answer": "已完成演示操作",
                    "blocked": False,
                    "mode": "shortcut",
                    "fallback_reason": None,
                    "submitted": True,
                    "elapsed_ms": 120,
                }
            return {"ready": True, "state": "idle"}

        async def emit_state(self, state: str, *, voice_active: bool) -> None:
            if self._handler is not None:
                await self._handler(
                    {
                        "type": "state_changed",
                        "state": state,
                        "voice_active": voice_active,
                        "detail": state,
                    }
                )

        async def close(self) -> None:
            self._connected = False

    fake = _FakeHostTransport()
    adapter = SkydiveMacAdapter(config={}, transport=fake)
    manifest_data = json.loads(
        (_REPO_ROOT / "adapters/skydive-mac/manifest.json").read_text(encoding="utf-8")
    )
    manifest = AdapterManifest.model_validate(manifest_data)

    core = _make_core(tmp_path)
    core.router.register_adapter("bot-default", _StubAdapter("bot-default"), make_default=True)
    core.router.register_adapter("skydive-mac", adapter, manifest=manifest)
    core.router.set_voice_aliases({"skydive-mac": _DEFAULT_VOICE_ALIASES["skydive-mac"]})
    await core.startup()
    try:
        translator, sent_json, sub = await _register_node_and_translator(core, "node-sky")

        # 1. “打开 Skydive” -> 持久切换 + 触发 start_voice + 推伴随监听态 turn.ack
        await core.submit_turn(
            TurnRequest(
                turn_id="sky-t1",
                node_id="node-sky",
                modality=TurnModality.TEXT,
                text="打开 Skydive",
            )
        )
        await asyncio.sleep(0.08)
        await _drain(translator, sub)
        assert core.router.get_active_bot("node-sky") == "skydive-mac"
        assert fake.calls[0][0] == "start_voice"
        assert any(
            m["type"] == "bot.switch" and m["payload"]["active_bot_id"] == "skydive-mac"
            for m in sent_json
        )
        assert any(
            m["type"] == "turn.ack" and m["payload"]["state"] == "listening"
            for m in sent_json
        )
        sent_json.clear()

        # 2. 桥接核回报空闲 -> 南向网关复位 ui.state(idle)
        await fake.emit_state("idle", voice_active=False)
        await asyncio.sleep(0.05)
        await _drain(translator, sub)
        assert any(m["type"] == "ui.state" and m["payload"]["state"] == "idle" for m in sent_json)
        sent_json.clear()

        # 3. 高风险写操作 -> 弹出 approval.request -> 批准后才调用 run_task
        await core.submit_turn(
            TurnRequest(
                turn_id="sky-t2",
                node_id="node-sky",
                modality=TurnModality.TEXT,
                text="发送邮件给测试组",
            )
        )
        await asyncio.sleep(0.08)
        await _drain(translator, sub)
        approvals = [m for m in sent_json if m["type"] == "approval.request"]
        assert len(approvals) == 1
        assert not [c for c in fake.calls if c[0] == "run_task"]
        ap = approvals[0]["payload"]
        await core.submit_approval_decision(
            approval_id=ap["approval_id"],
            node_id="node-sky",
            decision="approve",
            interaction_id=ap["interaction_id"],
            nonce_token=ap["nonce_token"],
            source="physical_button",
        )
        await asyncio.sleep(0.08)
        await _drain(translator, sub)
        run_calls = [c for c in fake.calls if c[0] == "run_task"]
        assert len(run_calls) == 1
        assert "发送邮件给测试组" in run_calls[0][1]["prompt"]
        assert any(
            m["type"] == "turn.done" and m["payload"]["finish_reason"] == "completed"
            for m in sent_json
        )
        sent_json.clear()

        # 4. 高风险写操作被拒绝 -> 严禁调用 run_task
        await core.submit_turn(
            TurnRequest(
                turn_id="sky-t3",
                node_id="node-sky",
                modality=TurnModality.TEXT,
                text="删除桌面临时文件",
            )
        )
        await asyncio.sleep(0.08)
        await _drain(translator, sub)
        approvals2 = [m for m in sent_json if m["type"] == "approval.request"]
        assert len(approvals2) == 1
        ap2 = approvals2[0]["payload"]
        await core.submit_approval_decision(
            approval_id=ap2["approval_id"],
            node_id="node-sky",
            decision="deny",
            interaction_id=ap2["interaction_id"],
            nonce_token=ap2["nonce_token"],
            source="physical_button",
        )
        await asyncio.sleep(0.08)
        await _drain(translator, sub)
        assert len([c for c in fake.calls if c[0] == "run_task"]) == 1
    finally:
        await adapter.close()
        await core.shutdown()
