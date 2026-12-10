"""HubCore 跨模块集成闭环测试（串联安全底座、注册表、媒体管线、状态机与多 Bot 路由）。"""

from __future__ import annotations

import asyncio
import math
import struct
import warnings
from pathlib import Path
from typing import Any

import pytest

from botbod_hub.config import load_config
from botbod_hub.core import (
    AdapterError,
    AdapterErrorCode,
    CoreError,
    CoreErrorCode,
    HubCore,
    OfflineQueueState,
    OutboundEvent,
    TerminalState,
    TurnModality,
    TurnRequest,
)
from botbod_hub.media.codecs.wav import pack_pcm16_to_wav
from botbod_hub.registry.models import DeviceProtocol, DeviceRegistrationInput
from botbod_hub.security.errors import McpStandardErrorCode, SecurityPolicyError


def _synthesize_wav_sine(freq_hz: float = 440.0, duration_ms: int = 120) -> bytes:
    sample_rate = 16000
    n_samples = int(sample_rate * duration_ms / 1000)
    pcm = b"".join(
        struct.pack("<h", int(12000 * math.sin(2.0 * math.pi * freq_hz * i / sample_rate)))
        for i in range(n_samples)
    )
    return pack_pcm16_to_wav(pcm, sample_rate_hz=sample_rate, channels=1)


class _SimAdapter:
    """可配置行为的内存仿真适配器（支持标准 ABI、故障注入与事件推送）。"""

    def __init__(self, bot_id: str, *, fail_code: AdapterErrorCode | None = None) -> None:
        self.bot_id = bot_id
        self.fail_code = fail_code
        self.realtime_voice_enabled = True
        self.dispatched: list[Any] = []
        self.cancelled_tasks: list[str] = []
        self.approvals: list[tuple[str, Any]] = []
        self._sinks: list[Any] = []

    async def health_check(self) -> dict[str, Any]:
        return {"healthy": True, "status": "ok", "latency_ms": 1.0, "detail": f"{self.bot_id} ok"}

    async def dispatch_turn(self, turn_ctx: Any) -> dict[str, Any]:
        if self.fail_code is not None:
            raise AdapterError(self.fail_code, f"注入错误 {self.fail_code}")
        self.dispatched.append(turn_ctx)
        task_id = f"task-{self.bot_id}-{turn_ctx.turn_id}"
        for sink in list(self._sinks):
            await sink.emit(
                OutboundEvent.text_delta(
                    bot_id=self.bot_id,
                    session_id=turn_ctx.session_id,
                    task_id=task_id,
                    node_id=turn_ctx.node_id,
                    text=f"{self.bot_id} reply: {turn_ctx.text}",
                    final=True,
                )
            )
            await sink.emit(
                OutboundEvent.task_done(
                    bot_id=self.bot_id,
                    session_id=turn_ctx.session_id,
                    task_id=task_id,
                    node_id=turn_ctx.node_id,
                    final_state="completed",
                )
            )
        return {
            "accepted": True,
            "task_id": task_id,
            "status": "queued",
            "accepted_at_ms": 1000,
        }

    async def cancel_task(self, task_id: str) -> dict[str, Any]:
        self.cancelled_tasks.append(task_id)
        return {"task_id": task_id, "cancelled": True, "final_state": "cancelled"}

    async def submit_approval(self, approval_id: str, decision: Any) -> dict[str, Any]:
        self.approvals.append((approval_id, decision))
        return {"accepted": True, "approval_id": approval_id}

    async def subscribe_events(self, sink: Any) -> None:
        self._sinks.append(sink)

    async def open_voice_stream(self, session: Any) -> dict[str, Any]:
        return {
            "stream_id": f"vs-{session.session_id}",
            "session_id": session.session_id,
            "active": True,
            "codec": session.codec,
            "sample_rate": session.sample_rate,
        }


def _make_core(tmp_path: Path, *, max_volume_pct: int = 80) -> HubCore:
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    cfg = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "hub.sqlite3",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": plugins_dir,
            "media_stub_mode": "deterministic",
            "approval_timeout_s": 1.0,
            "max_volume_pct": max_volume_pct,
        },
    )
    return HubCore(cfg)


async def test_hub_core_voice_turn_stt_memory_and_offline_replay(tmp_path: Path) -> None:
    """验证语音上行自动转写、会话记忆持久化以及离线队列补传状态流转。"""
    core = _make_core(tmp_path)
    grok = _SimAdapter("grok-bot")
    dots = _SimAdapter("openai-dots")
    core.router.register_adapter("grok-bot", grok, make_default=True)
    core.router.register_adapter("openai-dots", dots)

    await core.startup()
    # 幂等重复启动不报错
    await core.startup()

    await core.register_device(
        DeviceRegistrationInput(
            node_id="esp32-core-01",
            protocol=DeviceProtocol.BBP_LITE,
            display_name="Core Node",
            platform="esp32",
            device_family="esp32s3",
            model_id="esp32-s3",
            firmware_version="1.0.0",
            commands_v2={"botbod.switch_bot": {}, "botbod.approval": {}},
            allowed_bots=("grok-bot", "openai-dots"),
            has_camera=True,
            camera_authorized=True,
            sensors=("temperature", "humidity"),
        )
    )

    assert core.supports_botbod_extensions("esp32-core-01") is True
    plan = core.get_extension_fallback_plan("esp32-core-01")
    assert plan.switch_strategy == "botbod_command"
    assert plan.approval_strategy == "botbod_command"

    sub = core.subscribe_events(node_id="esp32-core-01")

    wav_bytes = _synthesize_wav_sine(440.0)
    ack = await core.submit_turn(
        TurnRequest(
            turn_id="t-voice-1",
            node_id="esp32-core-01",
            session_id="sess-voice-1",
            modality=TurnModality.VOICE,
            audio_bytes=wav_bytes,
            audio_mime_type="audio/wav",
            offline_queued=True,
            offline_replay=True,
        )
    )
    assert ack.accepted is True
    assert ack.queue_status == OfflineQueueState.DISPATCHED
    assert ack.transcript_text == "发送周报邮件"
    assert len(grok.dispatched) == 1
    assert grok.dispatched[0].text == "发送周报邮件"

    history = await core.memory.aget_history("esp32-core-01", "grok-bot", "sess-voice-1")
    assert [m.role for m in history] == ["user", "assistant"]
    assert history[0].content == "发送周报邮件"
    assert "grok-bot reply" in history[1].content

    # 验证事件流同时观测到 OFFLINE_QUEUED 与 DISPATCHED
    seen_events = []
    while sub.qsize > 0:
        seen_events.append(sub.get_nowait())
    queue_statuses = [
        e.payload.get("queue_status")
        for e in seen_events
        if e.event_type == "agent_status" and e.payload.get("queue_status")
    ]
    assert "OFFLINE_QUEUED" in queue_statuses
    assert "DISPATCHED" in queue_statuses

    sub.close()
    await core.shutdown()
    # 幂等重复关闭
    await core.shutdown()


async def test_hub_core_cancel_speaking_interrupt_and_error_recovery(tmp_path: Path) -> None:
    """验证 TTS 下行入库、speaking 打断清空流、适配器故障自愈与无扩展降级策略。"""
    core = _make_core(tmp_path)
    grok = _SimAdapter("grok-bot")
    broken = _SimAdapter("broken-bot", fail_code=AdapterErrorCode.UPSTREAM_TIMEOUT)
    core.router.register_adapter("grok-bot", grok, make_default=True)
    core.router.register_adapter("broken-bot", broken)
    await core.startup()

    # 注册原版固件（无 botbod.* 扩展指令）
    await core.register_device(
        DeviceRegistrationInput(
            node_id="upstream-orig-01",
            protocol=DeviceProtocol.BBP_LITE,
            display_name="Original Firmware",
            platform="esp32",
            device_family="esp32s3",
            model_id="esp32-s3",
            firmware_version="1.0.0",
            commands_v2={},
        )
    )
    assert core.supports_botbod_extensions("upstream-orig-01") is False
    fallback = core.get_extension_fallback_plan("upstream-orig-01")
    assert fallback.switch_strategy == "virtual_vms"
    assert fallback.approval_strategy == "options_widget"

    # 发起 TTS 下行入库并打断
    await core.synthesize_tts_for_message(
        "msg-spk-1",
        "一段需要被立刻打断的语音内容",
        node_id="upstream-orig-01",
        session_id="sess-spk",
        turn_id="t-spk-1",
    )
    assert core.state_machine.get_state("upstream-orig-01", "grok-bot") == TerminalState.SPEAKING

    cancel_res = await core.cancel_turn(
        "upstream-orig-01",
        "t-spk-1",
        session_id="sess-spk",
    )
    assert cancel_res.final_state == TerminalState.IDLE
    assert cancel_res.interrupted_streams >= 1
    assert core.state_machine.get_state("upstream-orig-01", "grok-bot") == TerminalState.IDLE

    # 调用故障适配器触发 error -> idle 自愈
    sub = core.subscribe_events(node_id="upstream-orig-01")
    with pytest.raises(CoreError) as exc_disp:
        await core.submit_turn(
            TurnRequest(
                turn_id="t-fail-1",
                node_id="upstream-orig-01",
                bot_id="broken-bot",
                text="触发超时",
            )
        )
    assert exc_disp.value.code == CoreErrorCode.ADAPTER_DISPATCH_ERROR
    assert core.state_machine.get_state("upstream-orig-01", "broken-bot") == TerminalState.IDLE

    states_emitted = []
    while sub.qsize > 0:
        ev = sub.get_nowait()
        if ev.event_type == "agent_status":
            states_emitted.append(ev.payload["state"])
    assert "error" in states_emitted
    assert states_emitted[-1] == "idle"
    sub.close()

    await core.shutdown()


async def test_hub_core_tc_l3_10_pending_approval_switch_bot_and_offline_fail_close(
    tmp_path: Path,
) -> None:
    """TC-L3-10 + 离线安全回调闭锁：旧 Bot 待审批切至新 Bot 不串台，断线零泄露闭锁审批。"""
    core = _make_core(tmp_path)
    grok = _SimAdapter("grok-bot")
    dots = _SimAdapter("openai-dots")
    core.router.register_adapter("grok-bot", grok, make_default=True)
    core.router.register_adapter("openai-dots", dots)
    await core.startup()

    await core.register_device(
        DeviceRegistrationInput(
            node_id="node-l3-10",
            protocol=DeviceProtocol.BBP_LITE,
            display_name="Desk S3",
            platform="esp32",
            device_family="esp32s3",
            model_id="esp32-s3",
            firmware_version="1.0.0",
            commands_v2={},
            has_camera=True,
            camera_authorized=True,
            sensors=("temperature",),
        )
    )

    sub = core.subscribe_events(node_id="node-l3-10")

    # 1. grok-bot 发起带 options_widget 策略的物理审批
    apr_task = asyncio.create_task(
        core.mcp_ask_approval(
            node_id="node-l3-10",
            bot_id="grok-bot",
            action="send_mail",
            title="发送确认",
            summary="发送邮件给项目组",
            risk_level="high",
            timeout_seconds=5.0,
            options=["同意发送", "拒绝取消"],
        )
    )

    prompt_ev = None
    for _ in range(10):
        ev = await sub.get(timeout=2.0)
        if ev.event_type == "approval_prompt":
            prompt_ev = ev
            break
    assert prompt_ev is not None
    assert prompt_ev.payload["approval_strategy"] == "options_widget"
    assert core.state_machine.get_state("node-l3-10", "grok-bot") == TerminalState.WAITING_APPROVAL

    # 2. 未答复期间动态切至 openai-dots 并执行一次对话，验证两者状态互不串台
    sw = await core.switch_bot("node-l3-10", "openai-dots")
    assert sw.ok is True
    assert core.state_machine.get_state("node-l3-10", "grok-bot") == TerminalState.WAITING_APPROVAL
    assert core.state_machine.get_state("node-l3-10", "openai-dots") == TerminalState.IDLE

    dots_ack = await core.submit_turn(
        TurnRequest(
            turn_id="t-dots-parallel",
            node_id="node-l3-10",
            session_id="sess-dots",
            text="记录发票",
        )
    )
    assert dots_ack.bot_id == "openai-dots"
    assert len(dots.dispatched) == 1
    assert len(grok.dispatched) == 0

    # 3. 回传属于 grok-bot 的审批决策（经由 options_widget 降级路径）
    apr_ack = await core.submit_approval_decision(
        approval_id=prompt_ev.payload["approval_id"],
        node_id="node-l3-10",
        decision="approve",
        interaction_id=prompt_ev.payload["interaction_id"],
        nonce_token=prompt_ev.payload["nonce_token"],
        source="touch_widget",
        origin_kind="options_widget",
        selected_option_index=0,
    )
    assert apr_ack.accepted is True

    apr_result = await apr_task
    assert apr_result.approved is True
    assert apr_result.source.value == "options_widget"
    # 验证向北向适配器回传时准确投影为 touch_widget 五键字典
    assert len(grok.approvals) == 1
    assert grok.approvals[0][1]["source"] == "touch_widget"
    assert set(grok.approvals[0][1].keys()) == {
        "approval_id",
        "interaction_id",
        "decision",
        "nonce_token",
        "source",
    }
    assert len(dots.approvals) == 0

    # 验证 mcp_list_devices 脱敏摘要
    list_res = await core.mcp_list_devices()
    assert any(d["node_id"] == "node-l3-10" for d in list_res["devices"])
    assert list_res["audit_entry_hash"]

    # 未显式开启本地相机授权时必须被阻断
    with pytest.raises(SecurityPolicyError) as exc_cam:
        await core.mcp_capture_snapshot(
            node_id="node-l3-10",
            bot_id="grok-bot",
            resolution="640x480",
            reason="未授权阻断检查",
        )
    assert exc_cam.value.mcp_code == McpStandardErrorCode.CAMERA_DISABLED

    core.registry.set_camera_authorized("node-l3-10", True)

    # 验证 mcp_capture_snapshot 授权后强制亮灯与 device.result 解除等待
    async def _reply_camera() -> None:
        while True:
            ev = await sub.get(timeout=2.0)
            if ev.event_type == "device_invoke" and ev.payload["command"] == "camera.capture":
                await core.submit_device_result(
                    node_id="node-l3-10",
                    invoke_id=ev.payload["invoke_id"],
                    ok=True,
                    payload={
                        "image_b64": "AAAA",
                        "mime_type": "image/jpeg",
                        "led_indicator_lit": True,
                    },
                )
                return

    cam_replier = asyncio.create_task(_reply_camera())
    cam_res = await core.mcp_capture_snapshot(
        node_id="node-l3-10",
        bot_id="grok-bot",
        resolution="640x480",
        reason="核验环境",
    )
    await cam_replier
    assert cam_res["led_indicator_lit"] is True
    assert cam_res["mime_type"] == "image/jpeg"

    # 4. 测试 mcp_speak 音量限幅 + mcp_show_card + mcp_capture_snapshot + mcp_read_sensors
    spk_res = await core.mcp_speak(
        node_id="node-l3-10",
        bot_id="grok-bot",
        text="操作完成",
        volume_pct=100,
    )
    assert spk_res["applied_volume_pct"] == 80  # 受 max_volume_pct=80 限幅

    card_res = await core.mcp_show_card(
        node_id="node-l3-10",
        bot_id="grok-bot",
        title="完成",
        body="邮件已发出",
        actions=[{"action_id": "ok", "label": "确认"}],
    )
    assert card_res["delivered"] is True

    # 测试 mcp_read_sensors 与 submit_device_result 闭环
    async def _reply_device_invoke() -> None:
        while True:
            ev = await sub.get(timeout=2.0)
            if ev.event_type == "device_invoke":
                await core.submit_device_result(
                    node_id="node-l3-10",
                    invoke_id=ev.payload["invoke_id"],
                    ok=True,
                    payload={"readings": {"temperature": 24.5}},
                )
                return

    replier = asyncio.create_task(_reply_device_invoke())
    sensor_res = await core.mcp_read_sensors(
        node_id="node-l3-10",
        bot_id="grok-bot",
        sensor_names=["temperature"],
    )
    await replier
    assert sensor_res["readings"]["temperature"] == 24.5

    # 未声明的传感器必须被策略引擎阻断
    with pytest.raises(SecurityPolicyError) as exc_sensor:
        await core.mcp_read_sensors(
            node_id="node-l3-10",
            bot_id="grok-bot",
            sensor_names=["radiation"],
        )
    assert exc_sensor.value.mcp_code == McpStandardErrorCode.SENSOR_UNSUPPORTED

    # 5. 验证 sync on_node_offline 回调：发起第二笔审批后触发离线，零协程警告且立即闭锁
    apr2_task = asyncio.create_task(
        core.mcp_ask_approval(
            node_id="node-l3-10",
            bot_id="grok-bot",
            action="reboot",
            title="重启",
            summary="验证断线闭锁",
            risk_level="critical",
            timeout_seconds=10.0,
        )
    )
    await asyncio.sleep(0.05)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        core.registry.set_offline("node-l3-10", reason="ws_drop")
        await asyncio.sleep(0.05)
    assert not [w for w in caught if "was never awaited" in str(w.message)]

    apr2_res = await apr2_task
    assert apr2_res.approved is False
    assert apr2_res.fail_closed is True
    assert core.state_machine.get_state("node-l3-10") == TerminalState.OFFLINE

    sub.close()
    await core.shutdown()


async def test_hub_core_listening_cancel_and_idle_guard(tmp_path: Path) -> None:
    """验证 listening 阶段短按取消零派发，以及 idle 态拒收孤立审批与 turn.end。"""
    import uuid

    core = _make_core(tmp_path)
    grok = _SimAdapter("grok-bot")
    core.router.register_adapter("grok-bot", grok, make_default=True)
    await core.startup()

    await core.register_device(
        DeviceRegistrationInput(
            node_id="node-guard-01",
            protocol=DeviceProtocol.BBP_LITE,
            display_name="Guard Node",
            platform="bbp-lite",
            device_family="bbp-lite",
            model_id="esp32-c3",
            firmware_version="1.0.0",
        )
    )

    # 1. 进入 listening 后立即取消，验证零派发且回到 idle
    core.state_machine.begin_turn("node-guard-01", "grok-bot", "t-short")
    res = await core.cancel_turn("node-guard-01", "t-short")
    assert res.cancelled is True
    assert res.dispatched is False
    assert res.final_state == TerminalState.IDLE

    # 在提交同 turn_id 补传请求时必须被拦截零派发（状态机保留显式取消标记）
    ack = await core.submit_turn(
        TurnRequest(
            turn_id="t-short",
            node_id="node-guard-01",
            text="应当被前置取消拦截",
        )
    )
    assert ack.accepted is False
    assert ack.state == TerminalState.IDLE
    assert len(grok.dispatched) == 0

    # 新生成的不同 turn_id 允许正常开启新回合
    ack_new = await core.submit_turn(
        TurnRequest(
            turn_id="t-short-new",
            node_id="node-guard-01",
            text="新回合正常派发",
        )
    )
    assert ack_new.accepted is True
    assert len(grok.dispatched) == 1
    grok.dispatched.clear()

    # 测试 idle 态拒收孤立审批提交与 turn.end
    with pytest.raises(CoreError) as exc_apr:
        await core.submit_approval_decision(
            approval_id=str(uuid.uuid4()),
            node_id="node-guard-01",
            decision="approve",
            interaction_id=str(uuid.uuid4()),
            nonce_token="n" * 40,
            source="physical_button",
        )
    assert exc_apr.value.code == CoreErrorCode.INVALID_STATE_TRANSITION

    with pytest.raises(CoreError) as exc_end:
        core.reject_orphan_turn_end("node-guard-01", "orphan-turn")
    assert exc_end.value.code == CoreErrorCode.INVALID_STATE_TRANSITION

    await core.shutdown()


async def test_hub_core_multi_device_invoke_isolation_and_spoof_rejection(
    tmp_path: Path,
) -> None:
    """回归 1：多设备 device.invoke 离线互不误杀，且跨设备越权回传必须拒绝。"""
    core = _make_core(tmp_path)
    grok = _SimAdapter("grok-bot")
    core.router.register_adapter("grok-bot", grok, make_default=True)
    await core.startup()

    for nid in ("node-A", "node-B"):
        await core.register_device(
            DeviceRegistrationInput(
                node_id=nid,
                protocol=DeviceProtocol.BBP_LITE,
                display_name=nid,
                platform="esp32",
                device_family="esp32s3",
                model_id="esp32-s3",
                firmware_version="1.0.0",
                has_camera=True,
                camera_authorized=True,
                sensors=("temperature",),
            )
        )
    core.registry.set_camera_authorized("node-A", True)

    sub_a = core.subscribe_events(node_id="node-A")

    # 1. node-A 发起拍照控制调用，期间 node-B 掉线绝不能误杀 node-A 的 Future
    cam_task = asyncio.create_task(
        core.mcp_capture_snapshot(
            node_id="node-A",
            bot_id="grok-bot",
            resolution="640x480",
            reason="隔离测试",
            timeout_s=3.0,
        )
    )

    invoke_id_a: str | None = None
    for _ in range(10):
        ev = await sub_a.get(timeout=2.0)
        if ev.event_type == "device_invoke" and ev.payload["command"] == "camera.capture":
            invoke_id_a = ev.payload["invoke_id"]
            break
    assert invoke_id_a is not None

    # node-B 掉线
    core.registry.set_offline("node-B", reason="bt_drop")
    await asyncio.sleep(0.05)
    assert not cam_task.done()

    # node-B 越权提交属于 node-A 的 invoke_id，必须抛出 POLICY_DENIED 且绝不唤醒 cam_task
    with pytest.raises(CoreError) as exc_spoof:
        await core.submit_device_result(
            node_id="node-B",
            invoke_id=invoke_id_a,
            ok=True,
            payload={"forged": True},
        )
    assert exc_spoof.value.code == CoreErrorCode.POLICY_DENIED
    await asyncio.sleep(0.03)
    assert not cam_task.done()

    # 正主 node-A 正常回传，抓拍成功返回
    await core.submit_device_result(
        node_id="node-A",
        invoke_id=invoke_id_a,
        ok=True,
        payload={
            "image_b64": "AQID",
            "mime_type": "image/jpeg",
            "led_indicator_lit": True,
        },
    )
    cam_res = await cam_task
    assert cam_res["node_id"] == "node-A"
    assert cam_res["mime_type"] == "image/jpeg"

    sub_a.close()
    await core.shutdown()


async def test_hub_core_idle_approval_preserves_gate_error_codes(tmp_path: Path) -> None:
    """回归 2：IDLE 态跨节点窃取与重放分别精确保留 NODE_MISMATCH 与 ALREADY_RESOLVED。"""
    import uuid

    from botbod_hub.security.errors import InternalSecurityErrorCode

    core = _make_core(tmp_path)
    grok = _SimAdapter("grok-bot")
    core.router.register_adapter("grok-bot", grok, make_default=True)
    await core.startup()

    for nid in ("node-apr-a", "node-apr-b"):
        await core.register_device(
            DeviceRegistrationInput(
                node_id=nid,
                protocol=DeviceProtocol.BBP_LITE,
                display_name=nid,
                platform="esp32",
                device_family="esp32s3",
                model_id="esp32-s3",
                firmware_version="1.0.0",
            )
        )

    sub_a = core.subscribe_events(node_id="node-apr-a")
    apr_task = asyncio.create_task(
        core.mcp_ask_approval(
            node_id="node-apr-a",
            bot_id="grok-bot",
            action="deploy",
            title="审批",
            summary="确认发布",
            risk_level="high",
            timeout_seconds=5.0,
        )
    )

    prompt_ev = None
    for _ in range(10):
        ev = await sub_a.get(timeout=2.0)
        if ev.event_type == "approval_prompt":
            prompt_ev = ev
            break
    assert prompt_ev is not None
    aid = prompt_ev.payload["approval_id"]
    iid = prompt_ev.payload["interaction_id"]
    nonce = prompt_ev.payload["nonce_token"]

    # node-apr-b 处于 IDLE 态尝试窃取提交 node-apr-a 的审批：必须进 gate 返回 NODE_MISMATCH
    assert core.state_machine.get_state("node-apr-b", "grok-bot") == TerminalState.IDLE
    with pytest.raises(CoreError) as exc_mismatch:
        await core.submit_approval_decision(
            approval_id=aid,
            node_id="node-apr-b",
            decision="approve",
            interaction_id=iid,
            nonce_token=nonce,
            source="physical_button",
        )
    assert exc_mismatch.value.code == CoreErrorCode.APPROVAL_FAILED
    assert (
        exc_mismatch.value.security_error_code
        == InternalSecurityErrorCode.APPROVAL_NODE_MISMATCH
    )
    assert exc_mismatch.value.detail.get("security_error_code") == "APPROVAL_NODE_MISMATCH"

    # node-apr-a 合法拒绝，随后状态回到 IDLE
    ack = await core.submit_approval_decision(
        approval_id=aid,
        node_id="node-apr-a",
        decision="deny",
        interaction_id=iid,
        nonce_token=nonce,
        source="physical_button",
    )
    assert ack.accepted is True
    res = await apr_task
    assert res.approved is False
    assert core.state_machine.get_state("node-apr-a", "grok-bot") == TerminalState.IDLE

    # IDLE 态再次重放同一个已决 approval_id：必须进 gate 返回 ALREADY_RESOLVED
    with pytest.raises(CoreError) as exc_replay:
        await core.submit_approval_decision(
            approval_id=aid,
            node_id="node-apr-a",
            decision="approve",
            interaction_id=iid,
            nonce_token=nonce,
            source="physical_button",
        )
    assert exc_replay.value.code == CoreErrorCode.APPROVAL_FAILED
    assert (
        exc_replay.value.security_error_code
        == InternalSecurityErrorCode.APPROVAL_ALREADY_RESOLVED
    )
    assert exc_replay.value.detail.get("security_error_code") == "APPROVAL_ALREADY_RESOLVED"

    # 完全未知的孤立 approval_id 在 IDLE 态仍抛 INVALID_STATE_TRANSITION
    with pytest.raises(CoreError) as exc_orphan:
        await core.submit_approval_decision(
            approval_id=str(uuid.uuid4()),
            node_id="node-apr-a",
            decision="approve",
            interaction_id=str(uuid.uuid4()),
            nonce_token="n" * 40,
            source="physical_button",
        )
    assert exc_orphan.value.code == CoreErrorCode.INVALID_STATE_TRANSITION

    sub_a.close()
    await core.shutdown()


async def test_hub_core_listening_stt_cancel_and_thinking_slow_dispatch_race(
    tmp_path: Path,
    secret_samples: dict[str, str],
) -> None:
    """回归 7：STT 阻塞取消零记忆写入且脱敏；thinking 慢派发并发取消自动撤回远端任务。"""
    core = _make_core(tmp_path)

    class _RaceAdapter(_SimAdapter):
        def __init__(self) -> None:
            super().__init__("race-bot")
            self.dispatch_started = asyncio.Event()
            self.release_dispatch = asyncio.Event()

        async def dispatch_turn(self, turn_ctx: Any) -> dict[str, Any]:
            self.dispatched.append(turn_ctx)
            self.dispatch_started.set()
            await self.release_dispatch.wait()
            return {
                "accepted": True,
                "task_id": f"race-task-{turn_ctx.turn_id}",
                "status": "running",
                "accepted_at_ms": 1000,
            }

    adapter = _RaceAdapter()
    core.router.register_adapter("race-bot", adapter, make_default=True)
    await core.startup()
    await core.register_device(
        DeviceRegistrationInput(
            node_id="node-race-01",
            protocol=DeviceProtocol.BBP_LITE,
            display_name="Race Node",
            platform="esp32",
            device_family="esp32s3",
            model_id="esp32-s3",
            firmware_version="1.0.0",
        )
    )

    # 1. listening STT 阻塞期间并发 cancel_turn
    stt_entered = asyncio.Event()
    stt_release = asyncio.Event()

    async def _slow_transcribe(*_args: Any, **_kwargs: Any) -> Any:
        from botbod_hub.media.models import TranscriptResult

        stt_entered.set()
        await stt_release.wait()
        return TranscriptResult(
            text=(
                f"语音转写包含密钥 {secret_samples['bearer_bbdt']} "
                f"与 {secret_samples['openai_like']}"
            ),
            language="zh",
            duration_ms=100,
            engine_id="stub",
            codec="wav",
            sample_rate_hz=16000,
            audio_sha256="a" * 64,
            byte_length=128,
        )

    core.media.transcribe = _slow_transcribe  # type: ignore[method-assign]
    wav_bytes = _synthesize_wav_sine(440.0)
    stt_turn_task = asyncio.create_task(
        core.submit_turn(
            TurnRequest(
                turn_id="t-stt-cancel",
                node_id="node-race-01",
                session_id="sess-stt",
                modality=TurnModality.VOICE,
                audio_bytes=wav_bytes,
                audio_mime_type="audio/wav",
            )
        )
    )
    await stt_entered.wait()
    cancel_stt_res = await core.cancel_turn(
        "node-race-01",
        "t-stt-cancel",
        session_id="sess-stt",
    )
    assert cancel_stt_res.cancelled is True
    assert cancel_stt_res.dispatched is False
    stt_release.set()

    stt_ack = await stt_turn_task
    assert stt_ack.accepted is False
    assert stt_ack.state == TerminalState.IDLE
    assert stt_ack.transcript_text is not None
    assert secret_samples["bearer_bbdt"] not in stt_ack.transcript_text
    assert secret_samples["openai_like"] not in stt_ack.transcript_text
    assert len(adapter.dispatched) == 0
    # 绝不写入脏记忆
    assert await core.memory.aget_history("node-race-01", "race-bot", "sess-stt") == []

    # 2. thinking 慢派发阻塞期间并发 cancel_turn，必须补调用 cancel_task 清理远端孤儿任务
    think_task = asyncio.create_task(
        core.submit_turn(
            TurnRequest(
                turn_id="t-think-race",
                node_id="node-race-01",
                session_id="sess-think",
                text="慢派发打断测试",
            )
        )
    )
    await adapter.dispatch_started.wait()
    cancel_think_res = await core.cancel_turn(
        "node-race-01",
        "t-think-race",
        session_id="sess-think",
    )
    assert cancel_think_res.cancelled is True
    assert cancel_think_res.final_state == TerminalState.IDLE

    adapter.release_dispatch.set()
    think_ack = await think_task
    assert think_ack.accepted is False
    assert think_ack.state == TerminalState.IDLE
    assert adapter.cancelled_tasks == ["race-task-t-think-race"]
    assert core.state_machine.get_state("node-race-01", "race-bot") == TerminalState.IDLE

    # 已取消回合的迟到适配器推流绝不拉回状态机
    await core._on_adapter_outbound_event(
        OutboundEvent.text_delta(
            bot_id="race-bot",
            session_id="sess-think",
            task_id="race-task-t-think-race",
            node_id="node-race-01",
            text="迟到响应",
            final=True,
        )
    )
    assert core.state_machine.get_state("node-race-01", "race-bot") == TerminalState.IDLE

    await core.shutdown()


async def test_hub_core_speaking_no_turn_id_and_offline_tts_cleanup(tmp_path: Path) -> None:
    """回归 8：省略 turn_id 的播报流以及 mcp_speak 在离线/打断后 tts_store 归零。"""
    core = _make_core(tmp_path)
    grok = _SimAdapter("grok-bot")
    core.router.register_adapter("grok-bot", grok, make_default=True)
    await core.startup()
    await core.register_device(
        DeviceRegistrationInput(
            node_id="node-tts-01",
            protocol=DeviceProtocol.BBP_LITE,
            display_name="TTS Node",
            platform="esp32",
            device_family="esp32s3",
            model_id="esp32-s3",
            firmware_version="1.0.0",
        )
    )

    # 1. 仅传 session_id（turn_id=None）登记流并调用 cancel_turn 打断
    await core.synthesize_tts_for_message(
        "msg-no-turn-1",
        "这是一段没有 turn_id 的播报流",
        node_id="node-tts-01",
        session_id="sess-no-turn",
        turn_id=None,
    )
    assert core.media.tts_store.count_active() == 1
    c_res = await core.cancel_turn(
        "node-tts-01",
        "t-cancel-no-tid",
        session_id="sess-no-turn",
    )
    assert c_res.interrupted_streams >= 1
    assert core.media.tts_store.count_active() == 0

    # 2. mcp_speak + synthesize_tts_for_message 后触发 mark_device_offline，流必须归零
    await core.mcp_speak(
        node_id="node-tts-01",
        bot_id="grok-bot",
        text="第一条语音播报",
    )
    await core.synthesize_tts_for_message(
        "msg-offline-2",
        "第二条语音播报",
        node_id="node-tts-01",
        session_id="sess-off",
    )
    assert core.media.tts_store.count_active() == 2

    await core.mark_device_offline("node-tts-01", reason="power_off")
    assert core.media.tts_store.count_active() == 0

    # 3. 再次上线后 mcp_speak 并通过同步 registry.set_offline 触发清理，流同样归零
    await core.register_device(
        DeviceRegistrationInput(
            node_id="node-tts-01",
            protocol=DeviceProtocol.BBP_LITE,
            display_name="TTS Node",
            platform="esp32",
            device_family="esp32s3",
            model_id="esp32-s3",
            firmware_version="1.0.0",
        )
    )
    await core.mcp_speak(
        node_id="node-tts-01",
        bot_id="grok-bot",
        text="第三条语音播报",
    )
    assert core.media.tts_store.count_active() == 1
    core.registry.set_offline("node-tts-01", reason="ws_drop")
    await asyncio.sleep(0.05)
    assert core.media.tts_store.count_active() == 0

    await core.shutdown()


async def test_hub_core_capture_snapshot_requires_strict_led_indicator_lit(
    tmp_path: Path,
) -> None:
    """安全热修回归：设备回传省略 led_indicator_lit、返回 False 或非布尔真值时必须拒绝并审计。"""
    from botbod_hub.security.errors import InternalSecurityErrorCode

    core = _make_core(tmp_path)
    grok = _SimAdapter("grok-bot")
    core.router.register_adapter("grok-bot", grok, make_default=True)
    await core.startup()
    await core.register_device(
        DeviceRegistrationInput(
            node_id="node-cam-strict",
            protocol=DeviceProtocol.BBP_LITE,
            display_name="Strict Camera Node",
            platform="esp32",
            device_family="esp32s3",
            model_id="esp32-s3",
            firmware_version="1.0.0",
            has_camera=True,
            camera_authorized=True,
        )
    )
    core.registry.set_camera_authorized("node-cam-strict", True)

    sub = core.subscribe_events(node_id="node-cam-strict")

    async def _invoke_with_reply(reply_payload: dict[str, Any]) -> dict[str, Any]:
        async def _replier() -> None:
            while True:
                ev = await sub.get(timeout=2.0)
                if ev.event_type == "device_invoke" and ev.payload["command"] == "camera.capture":
                    await core.submit_device_result(
                        node_id="node-cam-strict",
                        invoke_id=ev.payload["invoke_id"],
                        ok=True,
                        payload=reply_payload,
                    )
                    return

        task = asyncio.create_task(_replier())
        try:
            return await core.mcp_capture_snapshot(
                node_id="node-cam-strict",
                bot_id="grok-bot",
                resolution="640x480",
                reason="严格亮灯校验回归",
                timeout_s=2.0,
            )
        finally:
            await task

    bad_payloads: list[dict[str, Any]] = [
        {"image_b64": "AAAA", "mime_type": "image/jpeg"},  # 省略 led_indicator_lit
        {"image_b64": "AAAA", "mime_type": "image/jpeg", "led_indicator_lit": False},
        {"image_b64": "AAAA", "mime_type": "image/jpeg", "led_indicator_lit": None},
        {"image_b64": "AAAA", "mime_type": "image/jpeg", "led_indicator_lit": 1},
        {"image_b64": "AAAA", "mime_type": "image/jpeg", "led_indicator_lit": "true"},
    ]

    recorded_hashes: list[str] = []
    for bad_payload in bad_payloads:
        with pytest.raises(CoreError) as exc_info:
            await _invoke_with_reply(bad_payload)

        err = exc_info.value
        assert err.code == CoreErrorCode.POLICY_DENIED
        assert err.security_error_code == InternalSecurityErrorCode.CAMERA_DISABLED
        mcp_err = err.to_mcp_error()
        assert mcp_err["code"] == McpStandardErrorCode.CAMERA_DISABLED.value
        assert mcp_err["fail_closed"] is True
        assert mcp_err["retryable"] is False

        audit_hash = err.detail.get("audit_entry_hash")
        assert isinstance(audit_hash, str) and len(audit_hash) == 64
        recorded_hashes.append(audit_hash)

    blocked_entries = core.ledger.query(
        limit=100,
        command="botbod_capture_snapshot",
        final="block",
    )
    blocked_hashes = {entry.entry_hash for entry in blocked_entries}
    assert len(blocked_entries) == len(bad_payloads)
    assert set(recorded_hashes) == blocked_hashes
    assert all("CAMERA_DISABLED" in entry.reason for entry in blocked_entries)
    assert core.ledger.verify().passed is True

    # 仅当设备明确回传严格布尔 True 时方才放行
    ok_res = await _invoke_with_reply(
        {"image_b64": "AAAA", "mime_type": "image/jpeg", "led_indicator_lit": True}
    )
    assert ok_res["led_indicator_lit"] is True
    assert ok_res["node_id"] == "node-cam-strict"
    assert isinstance(ok_res["audit_entry_hash"], str) and len(ok_res["audit_entry_hash"]) == 64

    sub.close()
    await core.shutdown()
