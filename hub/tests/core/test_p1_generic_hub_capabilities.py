"""P1 品牌中立中枢通用能力、多选项/互动卡片闭环、图像/清屏/时钟桥接与拍照隐私防线单测。"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import uuid
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from botbod_adapter_sdk import (
    ApprovalAck,
    ApprovalDecisionInput,
    BotAdapter,
    CancelAck,
    CancelFinalState,
    DispatchAck,
    DispatchTaskStatus,
    HealthState,
    HealthStatus,
    OutboundEvent,
    TurnContext,
)
from PIL import Image

from botbod_hub.config import HubConfig
from botbod_hub.core.errors import CoreError
from botbod_hub.core.hub_core import HubCore
from botbod_hub.core.models import (
    AdapterCapabilities,
    AdapterManifest,
    ApprovalDecision,
    HubEvent,
    TerminalState,
)
from botbod_hub.gateways.bbp_lite.models import build_bbp_envelope, validate_bbp_envelope
from botbod_hub.gateways.bbp_lite.translator import BbpLiteTranslator
from botbod_hub.media.config import MediaConfig
from botbod_hub.media.engines import EngineRegistry, TtsEngine
from botbod_hub.media.models import SynthesizedAudio
from botbod_hub.media.pipeline import MediaPipeline
from botbod_hub.security.errors import InternalSecurityErrorCode, SecurityPolicyError

REPO_ROOT = Path(__file__).resolve().parents[3]
INTERFACE_SCHEMA = json.loads(
    (REPO_ROOT / "spec" / "adapter-abi" / "v1" / "interface.schema.json").read_text(
        encoding="utf-8"
    )
)


class _RecordingAdapter(BotAdapter):
    """品牌中立桩适配器：记录收到的回合、审批裁决与反向工具回填结果。"""

    def __init__(self, bot_id: str = "demo-bot") -> None:
        self.bot_id = bot_id
        self.sink: Any = None
        self.turns: list[TurnContext] = []
        self.approvals: list[tuple[str, Any]] = []
        self.resolved_invokes: dict[str, Any] = {}

    async def health_check(self) -> HealthStatus:
        return HealthStatus(healthy=True, status=HealthState.OK, latency_ms=1.0, detail="ok")

    async def dispatch_turn(self, turn_ctx: TurnContext) -> DispatchAck:
        self.turns.append(turn_ctx)
        return DispatchAck(
            accepted=True,
            task_id=f"task-{uuid.uuid4().hex[:8]}",
            status=DispatchTaskStatus.RUNNING,
            accepted_at_ms=1000,
        )

    async def cancel_task(self, task_id: str) -> CancelAck:
        return CancelAck(
            task_id=task_id,
            cancelled=True,
            final_state=CancelFinalState.CANCELLED,
        )

    async def submit_approval(
        self, approval_id: str, decision: ApprovalDecisionInput
    ) -> ApprovalAck:
        self.approvals.append((approval_id, decision))
        return ApprovalAck(accepted=True, approval_id=approval_id)

    async def subscribe_events(self, sink: Any) -> None:
        self.sink = sink

    async def resolve_device_invoke(self, invoke_id: str, output: Any) -> bool:
        self.resolved_invokes[invoke_id] = output
        return True

    async def close(self) -> None:
        return None


class _MockRealTtsEngine(TtsEngine):
    """模拟真实（非离线桩）TTS 引擎以触发 auto_tts_on_bot_reply 逻辑。"""

    engine_id = "mock-live-tts"

    def __init__(self) -> None:
        self.spoken_texts: list[str] = []

    async def synthesize(
        self,
        *,
        validation: Any,
        output_format: str = "wav",
        sample_rate_hz: int = 16000,
        voice_id: str | None = None,
    ) -> SynthesizedAudio:
        del voice_id
        text = str(validation.cleaned_text)
        self.spoken_texts.append(text)
        return SynthesizedAudio(
            audio_bytes=b"\x00\x01" * 160,
            mime_type="audio/pcm" if output_format == "pcm16le" else "audio/wav",
            codec="pcm16le" if output_format == "pcm16le" else "wav",
            engine_id=self.engine_id,
            voice_id=None,
            sample_rate_hz=sample_rate_hz,
            duration_ms=20,
            text_sha256="0" * 64,
            sanitized_text=text,
            sanitized_text_bytes=len(text.encode("utf-8")),
        )


def _demo_manifest(bot_id: str = "demo-bot") -> AdapterManifest:
    return AdapterManifest(
        schema_version="1.0",
        id=bot_id,
        display_name="Demo Bot",
        version="0.1.0",
        maturity="native",
        compatible_hub=">=0.1.0,<0.2.0",
        capabilities=AdapterCapabilities(
            async_task=True,
            realtime_voice=False,
            outbound_mcp=True,
            approval_native=True,
        ),
    )


def _make_manifest_dict(
    node_id: str,
    *,
    supported_commands: list[str] | None = None,
    has_camera: bool = False,
    width: int = 466,
    height: int = 466,
) -> dict[str, Any]:
    caps: dict[str, Any] = {
        "buttons": True,
        "sensors": True,
        "camera": has_camera,
        "offline_queue": False,
    }
    if supported_commands is not None:
        caps["supported_commands"] = supported_commands
    return {
        "node_id": node_id,
        "model_id": "waveshare-s3-175c",
        "display_name": "测试终端",
        "firmware_version": "1.0.0",
        "audio": {"codecs": ["pcm16le"], "sample_rates": [16000], "frame_ms": 20},
        "screen": {
            "has_screen": True,
            "shape": "round",
            "width": width,
            "height": height,
            "touch": True,
        },
        "capabilities": caps,
    }


def _sample_png_b64() -> str:
    img = Image.new("RGB", (600, 400), (15, 130, 210))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


@pytest.mark.asyncio
async def test_suppress_auto_tts_prevents_double_speak_and_falls_back_on_missing_tts(
    tmp_path: Path,
) -> None:
    """验证 TextDeltaPayload.suppress_auto_tts=True 避免流式抢跑，并在无原声时自动兜底补读。"""
    cfg = HubConfig(
        db_path=tmp_path / "hub.sqlite3",
        audit_ledger_path=tmp_path / "audit.jsonl",
        plugins_dir=tmp_path / "empty",
    )
    tts_mock = _MockRealTtsEngine()
    media_cfg = MediaConfig(stub_enabled=False, auto_tts_on_bot_reply=True)
    engines = EngineRegistry()
    engines.register_tts(tts_mock, activate=True)
    media = MediaPipeline(config=media_cfg, engines=engines)
    core = HubCore(cfg, media=media)
    await core.startup()
    try:
        adapter = _RecordingAdapter("demo-bot")
        core.router.register_adapter(
            "demo-bot", adapter, manifest=_demo_manifest(), make_default=True
        )
        await core.router.subscribe_all_events(core._on_adapter_outbound_event)
        await core.register_device(_make_manifest_dict("dev-tts"))

        # 场景 A：流式字幕带 suppress_auto_tts=True 且后续有原声 -> 零本地 TTS 双播
        await adapter.sink.emit(
            OutboundEvent.text_delta(
                bot_id="demo-bot",
                session_id="sess-1",
                task_id="task-a",
                node_id="dev-tts",
                text="你好，这是一句带句号的流式字幕。",
                final=False,
                suppress_auto_tts=True,
            )
        )
        assert tts_mock.spoken_texts == []

        await adapter.sink.emit(
            OutboundEvent.tts_audio(
                bot_id="demo-bot",
                session_id="sess-1",
                task_id="task-a",
                node_id="dev-tts",
                mime_type="audio/mpeg",
                chunk_b64=base64.b64encode(b"ID3\x03\x00\x00\x00\x00\x00\x00").decode("ascii"),
                final=True,
            )
        )
        await adapter.sink.emit(
            OutboundEvent.task_done(
                bot_id="demo-bot",
                session_id="sess-1",
                task_id="task-a",
                node_id="dev-tts",
                final_state="completed",
                summary_text="你好，这是一句带句号的流式字幕。",
            )
        )
        assert tts_mock.spoken_texts == []

        # 场景 B：同样带 suppress_auto_tts=True 但原声失败未发 tts_audio -> task_done 补读
        await adapter.sink.emit(
            OutboundEvent.text_delta(
                bot_id="demo-bot",
                session_id="sess-1",
                task_id="task-b",
                node_id="dev-tts",
                text="原声失败时的兜底文本。",
                final=False,
                suppress_auto_tts=True,
            )
        )
        assert tts_mock.spoken_texts == []
        await adapter.sink.emit(
            OutboundEvent.task_done(
                bot_id="demo-bot",
                session_id="sess-1",
                task_id="task-b",
                node_id="dev-tts",
                final_state="completed",
            )
        )
        assert tts_mock.spoken_texts == ["原声失败时的兜底文本。"]
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_approval_decision_multi_option_passthrough_and_ui_card_origin_widget_loop(
    tmp_path: Path,
) -> None:
    """验证 2~8 选项跨 ABI 无损透传，以及 ui.card -> ui.state -> origin_widget 闭环。"""
    # 1. 验证 ApprovalDecision.to_abi_dict 仅非空时输出扩展键且完全符合 Schema
    aid = str(uuid.uuid4())
    iid = str(uuid.uuid4())
    nonce = "n" * 40
    validator = jsonschema.Draft202012Validator(
        {"$defs": INTERFACE_SCHEMA["$defs"], "$ref": "#/$defs/approvalDecisionInput"}
    )

    dec_plain = ApprovalDecision(
        approval_id=aid,
        interaction_id=iid,
        decision="approve",
        nonce_token=nonce,
        source="touch_widget",
    )
    d_plain = dec_plain.to_abi_dict()
    assert set(d_plain.keys()) == {
        "approval_id",
        "interaction_id",
        "decision",
        "nonce_token",
        "source",
    }
    assert list(validator.iter_errors(d_plain)) == []

    dec_multi = ApprovalDecision(
        approval_id=aid,
        interaction_id=iid,
        decision="approve",
        nonce_token=nonce,
        source="touch_widget",
        selected_option_index=5,
        selected_option_label="第六项选择",
    )
    d_multi = dec_multi.to_abi_dict(include_option_selection=True)
    assert d_multi["selected_option_index"] == 5
    assert d_multi["selected_option_label"] == "第六项选择"
    assert list(validator.iter_errors(d_multi)) == []
    # 未显式请求选项透传时保持向后兼容 5 键，不破坏旧式 dict 适配器
    assert set(dec_multi.to_abi_dict().keys()) == {
        "approval_id",
        "interaction_id",
        "decision",
        "nonce_token",
        "source",
    }

    # 2. 端到端验证通过 HubCore 提交多选项审批裁决及 ui.state 按钮交互回传 origin_widget
    cfg = HubConfig(
        db_path=tmp_path / "hub.sqlite3",
        audit_ledger_path=tmp_path / "audit.jsonl",
        plugins_dir=tmp_path / "empty",
    )
    core = HubCore(cfg)
    await core.startup()
    try:
        adapter = _RecordingAdapter("demo-bot")
        core.router.register_adapter(
            "demo-bot", adapter, manifest=_demo_manifest(), make_default=True
        )
        await core.router.subscribe_all_events(core._on_adapter_outbound_event)
        await core.register_device(_make_manifest_dict("dev-ui"))

        # 2a. 适配器发起 6 选项 approval_prompt，南向回传 selected_option_index=4
        opt_aid = str(uuid.uuid4())
        opt_iid = str(uuid.uuid4())
        await adapter.sink.emit(
            OutboundEvent.approval_prompt(
                bot_id="demo-bot",
                session_id="sess-opt",
                node_id="dev-ui",
                approval_id=opt_aid,
                interaction_id=opt_iid,
                title="六选一",
                summary="请选择一项",
                risk_level="low",
                options=["甲", "乙", "丙", "丁", "戊", "己"],
            )
        )
        await core.submit_approval_decision(
            approval_id=opt_aid,
            node_id="dev-ui",
            decision="approve",
            interaction_id=opt_iid,
            nonce_token="m" * 40,
            source="touch_screen",
            selected_option_index=4,
            selected_option_label="戊",
        )
        assert len(adapter.approvals) == 1
        recv_aid, recv_dec = adapter.approvals[0]
        assert recv_aid == opt_aid
        assert recv_dec.selected_option_index == 4
        assert recv_dec.selected_option_label == "戊"

        # 2b. ui.card -> _handle_ui_state -> EventBus -> HubCore -> origin_widget
        widget_iid = str(uuid.uuid4())
        await adapter.sink.emit(
            OutboundEvent.assistant_card(
                bot_id="demo-bot",
                session_id="sess-card",
                node_id="dev-ui",
                card_id="card-multi-8",
                title="请选择餐厅",
                body="以下 4 个选项供选择",
                widget_id="w_rest_01",
                message_id="msg_rest_99",
                interaction_id=widget_iid,
                actions=[
                    {"action_id": "opt_0", "label": "川菜"},
                    {"action_id": "opt_1", "label": "粤菜"},
                    {"action_id": "opt_2", "label": "本帮菜"},
                    {"action_id": "opt_3", "label": "湘菜"},
                ],
            )
        )

        sent_json: list[dict[str, Any]] = []
        seq_counter = 0

        def next_seq() -> int:
            nonlocal seq_counter
            seq_counter += 1
            return seq_counter

        async def send_json(obj: dict[str, Any]) -> None:
            sent_json.append(obj)

        async def send_bytes(_b: bytes) -> None:
            return None

        async def on_reg(_nid: str) -> None:
            return None

        translator = BbpLiteTranslator(
            core=core,
            auth_device_id="dev-ui",
            send_json=send_json,
            send_bytes=send_bytes,
            next_seq=next_seq,
            on_registered=on_reg,
        )
        translator.node_id = "dev-ui"

        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "ui.state",
                {
                    "card_id": "card-multi-8",
                    "state": "interacted",
                    "selected_action_id": "opt_2",
                },
                seq=10,
            )
        )
        assert len(adapter.turns) == 1
        dispatched = adapter.turns[0]
        assert dispatched.text == "本帮菜"
        assert dispatched.origin_widget is not None
        assert dispatched.origin_widget.widget_id == "w_rest_01"
        assert dispatched.origin_widget.message_id == "msg_rest_99"
        assert dispatched.origin_widget.option_index == 2
        assert dispatched.origin_widget.interaction_id == widget_iid

        # 重复提交同一 card_id 必须被幂等丢弃（不再触发第二轮）
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "ui.state",
                {
                    "card_id": "card-multi-8",
                    "state": "interacted",
                    "selected_action_id": "opt_2",
                },
                seq=11,
            )
        )
        assert len(adapter.turns) == 1
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_p1_bridged_tools_show_card_image_clear_clock_and_camera_guards(
    tmp_path: Path,
) -> None:
    """验证结构化卡片分流、推图转码与防 SSRF、清屏、时钟（设备+托管）以及锁屏/审批拍照防线。"""
    cfg = HubConfig(
        db_path=tmp_path / "hub.sqlite3",
        audit_ledger_path=tmp_path / "audit.jsonl",
        plugins_dir=tmp_path / "empty",
        camera_authorized_nodes=frozenset({"dev-rich"}),
    )
    core = HubCore(cfg)
    await core.startup()
    try:
        adapter = _RecordingAdapter("demo-bot")
        core.router.register_adapter(
            "demo-bot", adapter, manifest=_demo_manifest(), make_default=True
        )
        await core.router.subscribe_all_events(core._on_adapter_outbound_event)

        # 注册支持全部 P1 命令的富固件设备 + 老固件设备
        await core.register_device(
            _make_manifest_dict(
                "dev-rich",
                supported_commands=[
                    "display.show_card",
                    "display.show_weather",
                    "display.show_score",
                    "display.show_image",
                    "display.show_animation",
                    "clock.set_timer",
                    "clock.cancel_all",
                ],
                has_camera=True,
            )
        )
        await core.register_device(_make_manifest_dict("dev-legacy", supported_commands=[]))

        # 模拟富终端自动应答所有 device.invoke 并记录收到的命令与参数
        rich_invokes: list[tuple[str, dict[str, Any]]] = []
        sub = core.subscribe_events(node_id="dev-rich", event_types=("device_invoke",))

        async def _rich_device_responder() -> None:
            while True:
                try:
                    ev = await sub.get(timeout=5.0)
                except (StopAsyncIteration, TimeoutError):
                    break
                pl = ev.payload or {}
                inv_id = str(pl["invoke_id"])
                cmd = str(pl["command"])
                params = dict(pl.get("params") or {})
                rich_invokes.append((cmd, params))
                if cmd == "camera.capture":
                    await core.submit_device_result(
                        node_id="dev-rich",
                        invoke_id=inv_id,
                        ok=True,
                        payload={
                            "led_indicator_lit": True,
                            "data_b64": _sample_png_b64(),
                            "bytes": 100,
                        },
                    )
                elif cmd == "clock.set_timer":
                    await core.submit_device_result(
                        node_id="dev-rich",
                        invoke_id=inv_id,
                        ok=True,
                        payload={
                            "alarm_id": "tmr-hw1",
                            "trigger_at_unix_ms": 1800000000000,
                            "remaining_s": params.get("seconds", 60),
                        },
                    )
                else:
                    await core.submit_device_result(
                        node_id="dev-rich",
                        invoke_id=inv_id,
                        ok=True,
                        payload={"displayed": True, "ok": True},
                    )

        responder_task = asyncio.create_task(_rich_device_responder())
        try:
            # 1. botbod_show_card 模板分流：富固件走 device.invoke(display.show_weather / show_card)
            r_weather = await core.mcp_show_card(
                node_id="dev-rich",
                bot_id="demo-bot",
                title="上海天气",
                body="多云 22°C",
                template="weather",
                structured_data={"condition": "Cloudy", "temperature": 22, "location": "Shanghai"},
            )
            assert r_weather["command"] == "display.show_weather"
            assert rich_invokes[-1][0] == "display.show_weather"

            # 兼容 "card" 别名映射为 briefing -> display.show_card
            r_brief = await core.mcp_show_card(
                node_id="dev-rich",
                bot_id="demo-bot",
                title="晚间简报",
                body="日程已同步",
                template="card",
                label="TONIGHT",
            )
            assert r_brief["command"] == "display.show_card"
            assert rich_invokes[-1][1]["label"] == "TONIGHT"

            # 老固件未声明 display.show_weather 自动回退 assistant_card
            r_legacy = await core.mcp_show_card(
                node_id="dev-legacy",
                bot_id="demo-bot",
                title="北京天气",
                body="晴 25°C",
                template="weather",
                structured_data={"condition": "Sunny", "temperature": 25},
            )
            assert r_legacy["delivered"] is True
            assert "command" not in r_legacy

            # 2. botbod_show_image：本地 data_b64 转码 <=64KiB Baseline JPEG 并签发受控短链
            b64_img = _sample_png_b64()
            r_img = await core.mcp_show_image(
                node_id="dev-rich",
                bot_id="demo-bot",
                data_b64=b64_img,
                mime_type="image/png",
                duration_ms=9000,
            )
            assert r_img["displayed"] is True
            assert r_img["bytes"] <= 64 * 1024
            img_cmd, img_params = rich_invokes[-1]
            assert img_cmd == "display.show_image"
            assert img_params["media_path"].startswith(f"/v1/media/staged/{r_img['sha256']}?tok=")
            assert len(json.dumps(img_params).encode("utf-8")) < 512
            # 审计账本严禁出现明文图片 Base64
            ledger_text = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
            assert b64_img[:48] not in ledger_text

            # 传内网 URL 必须触发防 SSRF 拦截
            with pytest.raises(SecurityPolicyError) as exc_ssrf:
                await core.mcp_show_image(
                    node_id="dev-rich",
                    bot_id="demo-bot",
                    url="https://127.0.0.1/internal.png",
                )
            assert "SSRF_" in exc_ssrf.value.message

            # 老固件不支持推图应诚实报错
            with pytest.raises(CoreError) as exc_unsup:
                await core.mcp_show_image(
                    node_id="dev-legacy",
                    bot_id="demo-bot",
                    data_b64=b64_img,
                )
            assert "unsupported_capability" in exc_unsup.value.message

            # 3. botbod_clear_display：富固件走 display.show_animation，老固件回退 idle
            r_clr_rich = await core.mcp_clear_display(node_id="dev-rich", bot_id="demo-bot")
            assert r_clr_rich["command"] == "display.show_animation"
            r_clr_legacy = await core.mcp_clear_display(node_id="dev-legacy", bot_id="demo-bot")
            assert r_clr_legacy["restored"] is True
            assert "command" not in r_clr_legacy

            # 4. botbod_clock_control：富固件下发 clock.set_timer，老固件中枢托管兜底
            r_clk_hw = await core.mcp_clock_control(
                node_id="dev-rich",
                bot_id="demo-bot",
                action="set_timer",
                seconds=120,
                label="泡茶",
            )
            assert r_clk_hw["source"] == "device_local"
            assert r_clk_hw["alarm_id"] == "tmr-hw1"

            r_clk_host = await core.mcp_clock_control(
                node_id="dev-legacy",
                bot_id="demo-bot",
                action="set_timer",
                seconds=300,
                label="休息提醒",
            )
            assert r_clk_host["source"] == "hub_hosted"
            listed = await core.mcp_clock_control(
                node_id="dev-legacy", bot_id="demo-bot", action="list"
            )
            assert len(listed["alarms"]) == 1
            cancelled = await core.mcp_clock_control(
                node_id="dev-legacy", bot_id="demo-bot", action="cancel_all"
            )
            assert cancelled["cancelled_count"] == 1

            # 5. screen_locked 锁屏拒拍与可选 require_approval_for_camera 物理审批
            core.registry.set_screen_locked("dev-rich", True)
            with pytest.raises(SecurityPolicyError) as exc_locked:
                await core.mcp_capture_snapshot(node_id="dev-rich", bot_id="demo-bot")
            assert exc_locked.value.internal_code == InternalSecurityErrorCode.CAMERA_DISABLED
            assert "device_locked" in exc_locked.value.message

            # 解锁并开启 require_approval_for_camera -> 拒绝审批时按故障闭锁拦截
            core.registry.set_screen_locked("dev-rich", False)
            core.config = core.config.model_copy(update={"require_approval_for_camera": True})
            core.policy.config = core.config

            approval_sub = core.subscribe_events(
                node_id="dev-rich", event_types=("approval_prompt",)
            )

            async def _deny_camera_approval() -> None:
                ev = await approval_sub.get(timeout=3.0)
                pl = ev.payload or {}
                await core.submit_approval_decision(
                    approval_id=str(pl["approval_id"]),
                    node_id="dev-rich",
                    decision="deny",
                    interaction_id=str(pl["interaction_id"]),
                    nonce_token=str(pl["nonce_token"]),
                    source="physical_button",
                )

            deny_task = asyncio.create_task(_deny_camera_approval())
            with pytest.raises(CoreError) as exc_cam_deny:
                await core.mcp_capture_snapshot(node_id="dev-rich", bot_id="demo-bot")
            await deny_task
            assert exc_cam_deny.value.security_error_code == (
                InternalSecurityErrorCode.CAMERA_UNAUTHORIZED
            )

            # 物理按键批准审批后成功抓拍
            async def _approve_camera_approval() -> None:
                ev = await approval_sub.get(timeout=3.0)
                pl = ev.payload or {}
                await core.submit_approval_decision(
                    approval_id=str(pl["approval_id"]),
                    node_id="dev-rich",
                    decision="approve",
                    interaction_id=str(pl["interaction_id"]),
                    nonce_token=str(pl["nonce_token"]),
                    source="physical_button",
                )

            approve_task = asyncio.create_task(_approve_camera_approval())
            snap_res = await core.mcp_capture_snapshot(node_id="dev-rich", bot_id="demo-bot")
            await approve_task
            approval_sub.close()
            assert snap_res["led_indicator_lit"] is True
        finally:
            sub.close()
            responder_task.cancel()
            with pytest.MonkeyPatch.context():
                pass
            try:
                await responder_task
            except asyncio.CancelledError:
                pass
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_translator_syncs_power_telemetry_and_non_idle_agent_status_via_turn_ack(
    tmp_path: Path,
) -> None:
    """验证 translator.py 将电源遥测回写注册表，并把活跃回合非空闲状态经 turn.ack 同步端侧。"""
    cfg = HubConfig(
        db_path=tmp_path / "hub.sqlite3",
        audit_ledger_path=tmp_path / "audit.jsonl",
        plugins_dir=tmp_path / "empty",
    )
    core = HubCore(cfg)
    await core.startup()
    try:
        await core.register_device(_make_manifest_dict("dev-pwr"))
        sent_json: list[dict[str, Any]] = []
        seq = 0

        def next_seq() -> int:
            nonlocal seq
            seq += 1
            return seq

        async def send_json(obj: dict[str, Any]) -> None:
            sent_json.append(obj)

        async def send_bytes(_b: bytes) -> None:
            return None

        async def on_reg(_nid: str) -> None:
            return None

        translator = BbpLiteTranslator(
            core=core,
            auth_device_id="dev-pwr",
            send_json=send_json,
            send_bytes=send_bytes,
            next_seq=next_seq,
            on_registered=on_reg,
        )
        translator.node_id = "dev-pwr"

        # 1. device.result 回传 AXP2101 电源遥测，自动刷新注册表缓存
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "device.result",
                {
                    "invoke_id": "inv-pwr-1",
                    "ok": True,
                    "payload": {
                        "battery_pct": 84,
                        "battery_mv": 4062,
                        "charging": True,
                        "usb_present": True,
                        "battery_present": True,
                    },
                },
                seq=1,
            )
        )
        rec = core.registry.get_device("dev-pwr")
        assert rec is not None
        assert rec.battery_pct == 84
        assert rec.battery_mv == 4062
        assert rec.charging is True
        assert rec.usb_present is True
        assert rec.battery_present is True

        # 2. 活跃回合内非空闲 agent_status(thinking) 通过合法冻结原语 turn.ack 同步端侧
        await translator.handle_outbound_event(
            HubEvent(
                event_type="agent_status",
                node_id="dev-pwr",
                bot_id="demo-bot",
                turn_id="turn-active-1",
                task_id="task-active-1",
                payload={"state": TerminalState.THINKING.value, "detail": "正在查询天气…"},
            )
        )
        assert len(sent_json) == 1
        ack_env = sent_json[0]
        validate_bbp_envelope(ack_env)
        assert ack_env["type"] == "turn.ack"
        assert ack_env["payload"]["turn_id"] == "turn-active-1"
        assert ack_env["payload"]["state"] == "thinking"
        assert ack_env["payload"]["activity_label"] == "正在查询天气…"
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_p1_cross_bot_card_isolation_camera_toctou_and_show_card_2048b_limit(
    tmp_path: Path,
) -> None:
    """回归验证：切 Bot 防卡片串台、拍照审批锁屏防 TOCTOU、卡片 2048B 硬上限与传感回退。"""
    cfg = HubConfig(
        db_path=tmp_path / "hub.sqlite3",
        audit_ledger_path=tmp_path / "audit.jsonl",
        plugins_dir=tmp_path / "empty",
        camera_authorized_nodes=frozenset({"dev-sec"}),
        require_approval_for_camera=True,
    )
    core = HubCore(cfg)
    await core.startup()
    try:
        bot_a = _RecordingAdapter("bot-alpha")
        bot_b = _RecordingAdapter("bot-beta")
        core.router.register_adapter(
            "bot-alpha", bot_a, manifest=_demo_manifest("bot-alpha"), make_default=True
        )
        core.router.register_adapter("bot-beta", bot_b, manifest=_demo_manifest("bot-beta"))
        await core.router.subscribe_all_events(core._on_adapter_outbound_event)
        await core.register_device(
            _make_manifest_dict(
                "dev-sec",
                supported_commands=["display.show_card"],
                has_camera=True,
            )
        )

        # 1. bot-alpha 发出互动卡片后，用户切换到 bot-beta -> 点击旧卡片绝不误派给 bot-alpha
        await bot_a.sink.emit(
            OutboundEvent.assistant_card(
                bot_id="bot-alpha",
                session_id="sess-a",
                node_id="dev-sec",
                card_id="card-stale-bot-a",
                title="旧 Bot 互动卡",
                body="请确认",
                actions=[{"action_id": "opt_0", "label": "确认操作"}],
            )
        )
        await core.switch_bot("dev-sec", "bot-beta")
        assert core.router.get_active_bot("dev-sec") == "bot-beta"
        await core.event_bus.apublish(
            HubEvent(
                event_type="ui_state",
                node_id="dev-sec",
                payload={
                    "node_id": "dev-sec",
                    "card_id": "card-stale-bot-a",
                    "state": "interacted",
                    "selected_action_id": "opt_0",
                },
            )
        )
        await asyncio.sleep(0.05)
        assert len(bot_a.turns) == 0
        assert len(bot_b.turns) == 0

        # 2. 拍照审批等待期间设备被锁屏 -> 即使物理审批点批准也必须二次拦截报 CAMERA_DISABLED
        ap_sub = core.subscribe_events(node_id="dev-sec", event_types=("approval_prompt",))

        async def _lock_then_approve() -> None:
            ev = await ap_sub.get(timeout=3.0)
            pl = ev.payload or {}
            core.registry.set_screen_locked("dev-sec", True)
            await core.submit_approval_decision(
                approval_id=str(pl["approval_id"]),
                node_id="dev-sec",
                decision="approve",
                interaction_id=str(pl["interaction_id"]),
                nonce_token=str(pl["nonce_token"]),
                source="physical_button",
            )

        t_lock = asyncio.create_task(_lock_then_approve())
        with pytest.raises(SecurityPolicyError) as exc_toctou:
            await core.mcp_capture_snapshot(node_id="dev-sec", bot_id="bot-beta")
        await t_lock
        ap_sub.close()
        assert exc_toctou.value.internal_code == InternalSecurityErrorCode.CAMERA_DISABLED
        assert "device_locked" in exc_toctou.value.message

        # 3. display.show_card 合并后总 JSON 超过 C99 2048B 缓冲红线必须拒绝
        with pytest.raises(SecurityPolicyError) as exc_card_big:
            await core.mcp_show_card(
                node_id="dev-sec",
                bot_id="bot-beta",
                title="标题" * 20,
                body="中文正文内容" * 100,
                template="briefing",
                structured_data={"extra": "x" * 1700},
            )
        assert "2048" in exc_card_big.value.message

        # 4. mcp_read_sensors 超时自动回退注册表电源遥测
        core.registry.update_telemetry(
            "dev-sec",
            battery_pct=77,
            battery_mv=3980,
            charging=False,
            usb_present=False,
            battery_present=True,
        )
        sensor_fb = await core.mcp_read_sensors(
            node_id="dev-sec",
            bot_id="bot-beta",
            timeout_s=0.05,
            fallback_to_registry=True,
        )
        assert sensor_fb["source"] == "device_registry_telemetry"
        assert sensor_fb["battery_pct"] == 77
        assert sensor_fb["battery_mv"] == 3980
        assert sensor_fb["charging"] is False
    finally:
        await core.shutdown()
