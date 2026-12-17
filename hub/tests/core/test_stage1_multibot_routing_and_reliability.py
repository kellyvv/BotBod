"""第一阶段多云端 Bot × 多硬件交叉路由、撤权隔离、语音取消防复播与交付回执集成测试。"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest

from botbod_hub.config import load_config
from botbod_hub.core.delivery import DeliveryStage
from botbod_hub.core.errors import CoreError, CoreErrorCode
from botbod_hub.core.hub_core import HubCore
from botbod_hub.core.models import (
    AdapterCapabilities,
    AdapterManifest,
    AdapterMaturity,
    CancelAck,
    DispatchAck,
    HealthState,
    HealthStatus,
    HubEvent,
    OutboundEvent,
    TurnContext,
    TurnModality,
    TurnRequest,
)
from botbod_hub.gateways.bbp_lite.models import build_bbp_envelope
from botbod_hub.gateways.bbp_lite.translator import BbpLiteTranslator
from botbod_hub.media.config import MediaConfig
from botbod_hub.media.pipeline import MediaPipeline
from botbod_hub.media.providers import pack_pcm16_to_wav
from botbod_hub.registry.models import DeviceProtocol, DeviceRegistrationInput


class _ControllableCloudBot:
    """可控延迟与反序回复的云端 Bot 测试适配器。"""

    def __init__(self, bot_id: str, *, auto_reply: bool = True) -> None:
        self.bot_id = bot_id
        self.auto_reply = auto_reply
        self._callback: Any = None
        self.dispatched: list[TurnContext] = []
        self.cancelled: list[str] = []
        self.health_state = HealthStatus(
            healthy=True,
            status=HealthState.OK,
            latency_ms=12.0,
            detail="ok",
        )

    def manifest(self) -> AdapterManifest:
        return AdapterManifest(
            bot_id=self.bot_id,
            display_name=f"Cloud {self.bot_id}",
            version="1.0.0",
            maturity=AdapterMaturity.OFFICIAL,
            capabilities=AdapterCapabilities(
                text_chat=True,
                streaming=True,
                voice_input=True,
                voice_output=False,
            ),
        )

    async def subscribe_events(self, sink: Any) -> None:
        self._callback = sink

    async def _emit(self, event: OutboundEvent) -> None:
        assert self._callback is not None
        emit_fn = getattr(self._callback, "emit", self._callback)
        await emit_fn(event)

    async def dispatch_turn(self, turn: TurnContext) -> DispatchAck:
        self.dispatched.append(turn)
        task_id = f"task-{self.bot_id}-{turn.turn_id}"
        if self.auto_reply and self._callback is not None:
            reply_text = f"[{self.bot_id}@{turn.node_id}] 收到：{turn.text or ''}"
            await self._emit(
                OutboundEvent.text_delta(
                    bot_id=self.bot_id,
                    node_id=turn.node_id,
                    session_id=turn.session_id,
                    task_id=task_id,
                    text=reply_text,
                    final=True,
                )
            )
            await self._emit(
                OutboundEvent.task_done(
                    bot_id=self.bot_id,
                    node_id=turn.node_id,
                    session_id=turn.session_id,
                    task_id=task_id,
                    summary_text=reply_text,
                )
            )
        return DispatchAck(
            accepted=True,
            task_id=task_id,
            status="running",
            accepted_at_ms=int(time.time() * 1000),
        )

    async def emit_manual_reply(self, turn: TurnContext, task_id: str, text: str) -> None:
        await self._emit(
            OutboundEvent.text_delta(
                bot_id=self.bot_id,
                node_id=turn.node_id,
                session_id=turn.session_id,
                task_id=task_id,
                text=text,
                final=False,
            )
        )
        await self._emit(
            OutboundEvent.task_done(
                bot_id=self.bot_id,
                node_id=turn.node_id,
                session_id=turn.session_id,
                task_id=task_id,
                summary_text=text,
            )
        )

    async def cancel_task(self, task_id: str) -> CancelAck:
        self.cancelled.append(task_id)
        return CancelAck(cancelled=True, task_id=task_id)

    async def submit_approval(self, approval_id: str, decision: Any) -> Any:
        from botbod_hub.core.models import ApprovalAck

        del decision
        return ApprovalAck(accepted=True, approval_id=approval_id)

    async def open_voice_stream(self, session: Any) -> Any:
        raise NotImplementedError(f"voice stream unsupported for {session}")

    async def health_check(self) -> HealthStatus:
        return self.health_state

    async def close(self) -> None:
        return None


def _build_core(tmp_path: Path, *, auto_tts: bool = False) -> HubCore:
    cfg = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "hub.db",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": tmp_path / "empty_plugins",
            "media_stub_mode": "deterministic",
        },
    )
    media = MediaPipeline(
        config=MediaConfig(stub_enabled=True, auto_tts_on_bot_reply=auto_tts)
    )
    return HubCore(cfg, media=media)


async def test_two_bots_by_two_hardware_types_and_parallel_same_model_isolation(
    tmp_path: Path,
) -> None:
    """验证 2 云端 Bot × 2 形态硬件 + 同型多台并行：四组路由、切回、反序与会话隔离。"""
    core = _build_core(tmp_path)
    bot_coze = _ControllableCloudBot("coze-bot", auto_reply=False)
    bot_dify = _ControllableCloudBot("dify-bot", auto_reply=False)
    core.router.register_adapter("coze-bot", bot_coze, make_default=True)
    core.router.register_adapter("dify-bot", bot_dify)
    await core.startup()
    try:
        # 注册 3 台硬件：圆屏 1、同型圆屏 2、无屏穿戴 1
        for nid, name, family, model in (
            ("screen-a", "桌面圆屏甲", "desktop_companion", "waveshare-s3-175c"),
            ("screen-b", "桌面圆屏乙", "desktop_companion", "waveshare-s3-175c"),
            ("wearable-1", "无屏随身挂件", "wearable", "botbod-pendant-v1"),
        ):
            await core.register_device(
                DeviceRegistrationInput(
                    node_id=nid,
                    display_name=name,
                    protocol=DeviceProtocol.BBP_LITE,
                    platform="esp32s3",
                    device_family=family,
                    model_id=model,
                    firmware_version="0.3.2",
                    active_bot_id="coze-bot",
                )
            )

        sub_screen_a = core.subscribe_events(node_id="screen-a")
        sub_screen_b = core.subscribe_events(node_id="screen-b")
        sub_wearable = core.subscribe_events(node_id="wearable-1")

        # 1. 四组交叉路由（圆屏甲/无屏挂件 × Coze/Dify），含切换与切回原助手
        ack_s_coze = await core.submit_turn(
            TurnRequest(
                turn_id="t-s-coze",
                node_id="screen-a",
                modality=TurnModality.TEXT,
                text="圆屏问 Coze",
            )
        )
        assert ack_s_coze.bot_id == "coze-bot"

        sw1 = await core.switch_bot("screen-a", "dify-bot", reason="manual")
        assert sw1.ok and sw1.active_bot_id == "dify-bot"
        ack_s_dify = await core.submit_turn(
            TurnRequest(
                turn_id="t-s-dify",
                node_id="screen-a",
                modality=TurnModality.TEXT,
                text="圆屏问 Dify",
            )
        )
        assert ack_s_dify.bot_id == "dify-bot"

        # 切回原助手
        sw_back = await core.switch_bot("screen-a", "coze-bot", reason="manual")
        assert sw_back.ok and sw_back.active_bot_id == "coze-bot"

        # 无屏挂件切到 Dify，验证两台硬件激活游标互相独立
        sw_w = await core.switch_bot("wearable-1", "dify-bot", reason="manual")
        assert sw_w.ok and core.router.get_active_bot("screen-a") == "coze-bot"
        ack_w_dify = await core.submit_turn(
            TurnRequest(
                turn_id="t-w-dify",
                node_id="wearable-1",
                modality=TurnModality.TEXT,
                text="挂件问 Dify",
            )
        )
        assert ack_w_dify.bot_id == "dify-bot"

        # 2. 同型号两台圆屏并行向同一云端 Bot 提问，并故意反序返回结果
        ack_b_coze = await core.submit_turn(
            TurnRequest(
                turn_id="t-b-coze",
                node_id="screen-b",
                modality=TurnModality.TEXT,
                text="圆屏乙并发问 Coze",
            )
        )
        assert ack_b_coze.bot_id == "coze-bot"

        # 反序下发：先回复后发的 screen-b，再回复先发的 screen-a 和 wearable-1
        turn_a = bot_coze.dispatched[0]
        turn_b = bot_coze.dispatched[1]
        turn_w = bot_dify.dispatched[1]
        await bot_coze.emit_manual_reply(turn_b, ack_b_coze.task_id, "回复圆屏乙。")
        await bot_coze.emit_manual_reply(turn_a, ack_s_coze.task_id, "回复圆屏甲。")
        await bot_dify.emit_manual_reply(turn_w, ack_w_dify.task_id, "回复无屏挂件。")

        def _drain_texts(sub: Any) -> list[str]:
            texts: list[str] = []
            while sub.qsize > 0:
                ev = sub.get_nowait()
                if ev.event_type == "text_delta":
                    texts.append(str(ev.payload.get("text") or ""))
            return texts

        texts_a = _drain_texts(sub_screen_a)
        texts_b = _drain_texts(sub_screen_b)
        texts_w = _drain_texts(sub_wearable)
        assert "回复圆屏甲。" in texts_a and "回复圆屏乙。" not in texts_a
        assert "回复圆屏乙。" in texts_b and "回复圆屏甲。" not in texts_b
        assert "回复无屏挂件。" in texts_w and "回复圆屏甲。" not in texts_w

        # 3. 断线重连后恢复对话，不污染其他在线设备
        await core.mark_device_offline("screen-b", reason="wifi_drop")
        with pytest.raises(CoreError) as exc_off:
            await core.submit_turn(
                TurnRequest(
                    turn_id="t-b-offline",
                    node_id="screen-b",
                    modality=TurnModality.TEXT,
                    text="断线期间消息",
                )
            )
        assert exc_off.value.code == CoreErrorCode.DEVICE_OFFLINE

        await core.register_device(
            DeviceRegistrationInput(
                node_id="screen-b",
                display_name="桌面圆屏乙",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32s3",
                device_family="desktop_companion",
                model_id="waveshare-s3-175c",
                firmware_version="0.3.2",
            )
        )
        ack_b_re = await core.submit_turn(
            TurnRequest(
                turn_id="t-b-reconnected",
                node_id="screen-b",
                modality=TurnModality.TEXT,
                text="重连后首问",
            )
        )
        assert ack_b_re.accepted is True

        sub_screen_a.close()
        sub_screen_b.close()
        sub_wearable.close()
    finally:
        await core.shutdown()


async def test_revoke_bot_access_blocks_new_requests_inflight_replies_and_empty_lockout(
    tmp_path: Path,
) -> None:
    """验证撤权后新请求被拒、在途迟到出站回复被拦截，且撤掉最后一个 Bot 不会退化为全开放。"""
    core = _build_core(tmp_path)
    bot_a = _ControllableCloudBot("bot-alpha", auto_reply=False)
    bot_b = _ControllableCloudBot("bot-beta", auto_reply=False)
    core.router.register_adapter("bot-alpha", bot_a, make_default=True)
    core.router.register_adapter("bot-beta", bot_b)
    await core.startup()
    try:
        await core.register_device(
            DeviceRegistrationInput(
                node_id="node-sec-1",
                display_name="授权测试机",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32s3",
                device_family="desktop_companion",
                model_id="waveshare-s3-175c",
                firmware_version="0.3.2",
                active_bot_id="bot-alpha",
                allowed_bots=("bot-alpha", "bot-beta"),
                allowed_bots_explicit=True,
            )
        )
        sub = core.subscribe_events(node_id="node-sec-1")

        # 发起一笔在途回合，然后立即撤销该设备对 bot-alpha 的权限
        ack = await core.submit_turn(
            TurnRequest(
                turn_id="t-inflight",
                node_id="node-sec-1",
                bot_id="bot-alpha",
                modality=TurnModality.TEXT,
                text="撤权前发出的请求",
            )
        )
        updated = core.router.revoke_node_bot_access("node-sec-1", "bot-alpha")
        assert updated.allowed_bots == ("bot-beta",)
        assert updated.active_bot_id == "bot-beta"

        # 1. 新请求显式访问已撤权 Bot 立即返回 POLICY_DENIED
        with pytest.raises(CoreError) as exc_denied:
            await core.submit_turn(
                TurnRequest(
                    turn_id="t-after-revoke",
                    node_id="node-sec-1",
                    bot_id="bot-alpha",
                    modality=TurnModality.TEXT,
                    text="越权尝试",
                )
            )
        assert exc_denied.value.code == CoreErrorCode.POLICY_DENIED

        # 2. 原先在途的 bot-alpha 迟到回复必须被中枢拦截，绝不下发到已撤权设备
        while sub.qsize > 0:
            sub.get_nowait()
        await bot_a.emit_manual_reply(bot_a.dispatched[0], ack.task_id, "迟到的已撤权回复")
        leaked = []
        while sub.qsize > 0:
            ev = sub.get_nowait()
            if ev.event_type in {"text_delta", "tts_audio"} and ev.bot_id == "bot-alpha":
                leaked.append(ev)
        assert leaked == []

        # 3. 继续撤掉最后一个 bot-beta：必须保持严格锁定，严禁空列表退化为开放所有 Bot
        locked = core.router.revoke_node_bot_access("node-sec-1", "bot-beta")
        assert locked.allowed_bots == ()
        assert locked.allowed_bots_restricted is True
        assert core.router.is_bot_allowed_for_node("node-sec-1", "bot-alpha") is False
        assert core.router.is_bot_allowed_for_node("node-sec-1", "bot-beta") is False

        with pytest.raises(CoreError) as exc_locked:
            await core.submit_turn(
                TurnRequest(
                    turn_id="t-all-revoked",
                    node_id="node-sec-1",
                    modality=TurnModality.TEXT,
                    text="全部撤权后的请求",
                )
            )
        assert exc_locked.value.code == CoreErrorCode.POLICY_DENIED
        sub.close()
    finally:
        await core.shutdown()


async def test_cancel_during_tts_synthesis_and_late_summary_never_replays(
    tmp_path: Path,
) -> None:
    """验证合成耗时中途取消、以及取消后迟到 task_done 带摘要文本，均绝不补读复播。"""
    core = _build_core(tmp_path, auto_tts=True)
    bot_slow = _ControllableCloudBot("slow-bot", auto_reply=False)
    core.router.register_adapter("slow-bot", bot_slow, make_default=True)
    core._has_real_tts_engine = lambda: True  # type: ignore[method-assign]

    synth_started = asyncio.Event()
    release_synth = asyncio.Event()
    orig_synth = core.media.synthesize

    async def _slow_synth(*args: Any, **kwargs: Any) -> Any:
        synth_started.set()
        await release_synth.wait()
        return await orig_synth(*args, **kwargs)

    core.media.synthesize = _slow_synth  # type: ignore[method-assign]
    await core.startup()
    try:
        await core.register_device(
            DeviceRegistrationInput(
                node_id="node-cancel-tts",
                display_name="取消测试圆屏",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32s3",
                device_family="desktop_companion",
                model_id="waveshare-s3-175c",
                firmware_version="0.3.2",
                active_bot_id="slow-bot",
            )
        )
        sub = core.subscribe_events(node_id="node-cancel-tts", event_types=("tts_audio",))

        ack = await core.submit_turn(
            TurnRequest(
                turn_id="turn-slow-1",
                node_id="node-cancel-tts",
                modality=TurnModality.TEXT,
                text="请讲个长故事",
            )
        )
        # 触发一句完整文本，进入合成等待
        assert bot_slow._callback is not None
        synth_task = asyncio.create_task(
            bot_slow._emit(
                OutboundEvent.text_delta(
                    bot_id="slow-bot",
                    node_id="node-cancel-tts",
                    session_id=ack.session_id,
                    task_id=ack.task_id,
                    text="这是一段在合成过程中会被取消的话。",
                    final=False,
                )
            )
        )
        await asyncio.wait_for(synth_started.wait(), timeout=2.0)

        # 合成尚未返回时用户取消本回合
        await core.cancel_turn("node-cancel-tts", "turn-slow-1", reason="user_interrupt")
        release_synth.set()
        await synth_task

        # 随后适配器迟到送来带 summary_text 的 task_done
        await bot_slow._emit(
            OutboundEvent.task_done(
                bot_id="slow-bot",
                node_id="node-cancel-tts",
                session_id=ack.session_id,
                task_id=ack.task_id,
                summary_text="这是一段绝对不应该被补读的摘要文本。",
            )
        )
        assert sub.qsize == 0
        sub.close()
    finally:
        await core.shutdown()


async def test_bot_availability_tiers_delivery_receipts_and_approval_sync(
    tmp_path: Path,
) -> None:
    """验证 Bot 健康分层、送达与播放回执闭环、设备语言透传及审批撤回/结果帧下发。"""
    core = _build_core(tmp_path)
    bot_ok = _ControllableCloudBot("cloud-ok", auto_reply=True)
    bot_down = _ControllableCloudBot("cloud-down", auto_reply=False)
    bot_down.health_state = HealthStatus(
        healthy=False,
        status=HealthState.UNAVAILABLE,
        latency_ms=0.0,
        detail="upstream 503",
    )
    core.router.register_adapter("cloud-ok", bot_ok, make_default=True)
    core.router.register_adapter("cloud-down", bot_down)
    core.router.set_voice_aliases({"cloud-down": ["备用助手"]})
    await core.startup()
    try:
        # 1. 健康分层：未探测为 loaded，探测后 ok=reachable/down=error，完成后 ok=verified
        before = {b.bot_id: b for b in core.router.list_bots().bots}
        assert before["cloud-ok"].availability_status == "loaded"
        assert before["cloud-down"].availability_status == "loaded"

        await core.router.health_check()
        probed = {b.bot_id: b for b in core.router.list_bots().bots}
        assert probed["cloud-ok"].healthy is True
        assert probed["cloud-ok"].availability_status == "reachable"
        assert probed["cloud-down"].healthy is False
        assert probed["cloud-down"].availability_status == "error"

        # 2. 注册英文语言设备并连接 BBP-Lite 网关，验证转写语言透传与交付回执
        sent_json: list[dict[str, Any]] = []
        sent_bytes: list[bytes] = []
        seq = 0

        def _next_seq() -> int:
            nonlocal seq
            seq += 1
            return seq

        async def _send_json(obj: dict[str, Any]) -> None:
            sent_json.append(obj)

        async def _send_bytes(data: bytes) -> None:
            sent_bytes.append(data)

        sub_box: list[Any] = []

        async def _on_reg(nid: str) -> None:
            sub_box.append(core.subscribe_events(node_id=nid))

        translator = BbpLiteTranslator(
            core=core,
            auth_device_id="node-en-1",
            send_json=_send_json,
            send_bytes=_send_bytes,
            next_seq=_next_seq,
            on_registered=_on_reg,
        )
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "device.manifest",
                {
                    "node_id": "node-en-1",
                    "model_id": "waveshare-s3-175c",
                    "display_name": "English Desk",
                    "firmware_version": "0.3.2",
                    "lang": "en",
                    "active_bot_id": "cloud-ok",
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
        sub = sub_box[0]

        captured_lang: list[str | None] = []
        orig_transcribe = core.media.transcribe

        async def _spy_transcribe(*args: Any, **kwargs: Any) -> Any:
            captured_lang.append(kwargs.get("language"))
            return await orig_transcribe(*args, **kwargs)

        core.media.transcribe = _spy_transcribe  # type: ignore[method-assign]
        wav_bytes = pack_pcm16_to_wav(bytes(3200), sample_rate_hz=16000, channels=1)
        await core.submit_turn(
            TurnRequest(
                turn_id="t-en-voice",
                node_id="node-en-1",
                modality=TurnModality.VOICE,
                audio_bytes=wav_bytes,
                audio_mime_type="audio/wav",
                audio_codec="wav",
                sample_rate_hz=16000,
            )
        )
        assert captured_lang == ["en"]
        after_turn = {b.bot_id: b for b in core.router.list_bots().bots}
        assert after_turn["cloud-ok"].availability_status == "verified"
        assert after_turn["cloud-ok"].last_success_at_ms is not None

        # 3. 播报送达 -> 网关下发(dispatched) -> 设备回报 audio.played(played)
        while sub.qsize > 0:
            sub.get_nowait()
        spk = await core.mcp_speak(node_id="node-en-1", bot_id="cloud-ok", text="Hello receipt")
        assert spk["delivered"] is True
        msg_id = spk["message_id"]
        assert core.get_delivery_receipt(msg_id)["stage"] == DeliveryStage.QUEUED

        while sub.qsize > 0:
            await translator.handle_outbound_event(sub.get_nowait())
        assert core.get_delivery_receipt(msg_id)["stage"] == DeliveryStage.DISPATCHED

        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "audio.played",
                {"message_id": msg_id, "played_samples": 16000},
                seq=20,
            )
        )
        final_receipt = core.get_delivery_receipt(msg_id)
        assert final_receipt is not None
        assert final_receipt["stage"] == DeliveryStage.PLAYED
        assert final_receipt["played_samples"] == 16000

        # 4. 审批超时同步广播 approval_resolved -> 网关下发 approval.revoke 通知固件撤卡
        sent_json.clear()
        apr_res = await core.mcp_ask_approval(
            node_id="node-en-1",
            bot_id="cloud-ok",
            action="demo.action",
            title="Timeout Test",
            summary="Verify revoke push",
            risk_level="high",
            timeout_seconds=0.05,
        )
        assert str(apr_res.decision) == "timeout"
        while sub.qsize > 0:
            await translator.handle_outbound_event(sub.get_nowait())
        revoke_frames = [m for m in sent_json if m["type"] == "approval.revoke"]
        assert len(revoke_frames) == 1
        assert revoke_frames[0]["payload"]["approval_id"] == apr_res.approval_id

        # 4b. 声明 approval_ack=true 的终端自行提交审批后，中枢回推 approval.result 确认闭环
        sent_json.clear()
        ask_ok_task = asyncio.create_task(
            core.mcp_ask_approval(
                node_id="node-en-1",
                bot_id="cloud-ok",
                action="demo.approve",
                title="Ack Test",
                summary="Verify approval.result ack",
                risk_level="medium",
                timeout_seconds=5.0,
            )
        )
        await asyncio.sleep(0.02)
        while sub.qsize > 0:
            await translator.handle_outbound_event(sub.get_nowait())
        req_frames = [m for m in sent_json if m["type"] == "approval.request"]
        assert len(req_frames) == 1
        req_p = req_frames[0]["payload"]
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "approval.decision",
                {
                    "approval_id": req_p["approval_id"],
                    "interaction_id": req_p["interaction_id"],
                    "nonce_token": req_p["nonce_token"],
                    "decision": "approve",
                    "source": "physical_button",
                    "decided_at_ms": req_p["expires_at_ms"] - 100,
                },
                seq=21,
            )
        )
        ok_res = await ask_ok_task
        assert str(ok_res.decision) == "approve"
        while sub.qsize > 0:
            await translator.handle_outbound_event(sub.get_nowait())
        result_frames = [m for m in sent_json if m["type"] == "approval.result"]
        assert len(result_frames) == 1
        assert result_frames[0]["payload"]["approval_id"] == req_p["approval_id"]
        assert result_frames[0]["payload"]["decision"] == "approve"

        # 5. 无接收端设备播报必须如实返回 delivered=False 与 no_receiver
        sub.close()
        spk_no_rx = await core.mcp_speak(
            node_id="node-en-1", bot_id="cloud-ok", text="Nobody listening"
        )
        assert spk_no_rx["delivered"] is False
        assert spk_no_rx["delivery_status"] == DeliveryStage.NO_RECEIVER
        no_rx_receipt = core.get_delivery_receipt(spk_no_rx["message_id"])
        assert no_rx_receipt is not None and no_rx_receipt["stage"] == DeliveryStage.NO_RECEIVER
    finally:
        await core.shutdown()


def test_mcp_tools_json_schemas_and_runtime_contracts_strictly_aligned() -> None:
    """验证 spec/mcp-physical/v1/tools.json、独立 schema 与运行时 load_mcp_contracts 三方一致。"""
    import json

    from botbod_hub.mcp_server.schemas import load_mcp_contracts

    repo_root = Path(__file__).resolve().parents[3]
    spec_dir = repo_root / "spec" / "mcp-physical" / "v1"
    tools_raw = json.loads((spec_dir / "tools.json").read_text(encoding="utf-8"))
    raw_by_name = {item["name"]: item for item in tools_raw["tools"]}

    load_mcp_contracts.cache_clear()
    contracts = load_mcp_contracts()
    assert set(contracts.tools.keys()) == set(raw_by_name.keys())

    for name, contract in contracts.tools.items():
        spec_item = raw_by_name[name]
        assert contract.description == spec_item["description"]
        assert contract.input_schema == spec_item["inputSchema"]
        assert contract.output_schema == spec_item["outputSchema"]

    # 验证 botbod_speak 同时兼容旧客户端（无 emotion/gesture）与新客户端（带 emotion/gesture），
    # 并拦截远程开麦和非法额外字段
    speak_contract = contracts.tools["botbod_speak"]
    speak_contract.input_validator.validate({"text": "旧客户端播报"})
    speak_contract.input_validator.validate(
        {"text": "新客户端带微表情播报", "emotion": "happy", "gesture": "wave"}
    )
    assert list(speak_contract.input_validator.iter_errors({"text": "非法", "open_mic": True}))
    assert set(speak_contract.output_schema["properties"].keys()) == {
        "delivered",
        "node_id",
        "applied_volume_pct",
        "duration_ms_est",
        "audit_entry_hash",
    }


def test_wardrobe_store_ready_in_clean_container_without_var_dir(tmp_path: Path) -> None:
    """验证在不含 var/ 的干净容器根目录下，WardrobeStore 仍能依托 web/firmware 资产开箱就绪。"""
    from botbod_hub.core.wardrobe import WardrobeStore

    repo_root = Path(__file__).resolve().parents[3]
    src_fw = repo_root / "web" / "firmware" / "botbod-waveshare-s3-175c"
    if not (src_fw / "mochi_plush_466.bbdv").is_file():
        pytest.skip("当前工作区未包含本地大体积 .bbdv 资产")

    fake_app = tmp_path / "app"
    fake_fw = fake_app / "web" / "firmware" / "botbod-waveshare-s3-175c"
    fake_fw.parent.mkdir(parents=True, exist_ok=True)
    fake_fw.symlink_to(src_fw)

    store = WardrobeStore(tmp_path / "runtime_wardrobe", repo_root=fake_app)
    outfits = {item.id: item for item in store.list_outfits()}
    for oid in ("default", "french_mime", "raincoat", "pajamas"):
        assert oid in outfits
        assert outfits[oid].ready is True, f"干净容器环境下套装 {oid} 应开箱可用"
        assert outfits[oid].size_bytes > 0
        assert outfits[oid].cover_path


async def test_console_api_device_allowed_bots_matrix_and_tiered_bot_health(
    tmp_path: Path,
) -> None:
    """验证控制台 API 支持修改设备授权云端 Bot 矩阵并在 /api/console/bots 暴露分层可用性。"""
    from fastapi.testclient import TestClient

    from botbod_hub.app import create_app

    cfg = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "hub.db",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": tmp_path / "empty_plugins",
            "media_stub_mode": "deterministic",
            "provisioning_hmac_secret": "stage1_console_test_hmac_secret_2026",
            "oauth_public_key": "stage1_console_test_oauth_secret_2026",
            "extra_sections": {
                "console": {
                    "data_dir": str(tmp_path / "console_data"),
                    "auto_bootstrap": True,
                }
            },
        },
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        core = app.state.runtime.core
        bot_a = _ControllableCloudBot("bot-one", auto_reply=True)
        bot_b = _ControllableCloudBot("bot-two", auto_reply=False)
        bot_b.health_state = HealthStatus(
            healthy=False,
            status=HealthState.UNAVAILABLE,
            latency_ms=0.0,
            detail="timeout",
        )
        core.router.register_adapter("bot-one", bot_a, make_default=True)
        core.router.register_adapter("bot-two", bot_b)
        await core.router.health_check()
        core.registry.register_or_update(
            DeviceRegistrationInput(
                node_id="console-dev-1",
                display_name="控制台测试屏",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32s3",
                device_family="desktop_companion",
                model_id="waveshare-s3-175c",
                firmware_version="0.3.2",
                active_bot_id="bot-one",
            )
        )

        setup_r = client.post(
            "/api/console/bootstrap/init",
            json={
                "hub_name": "Stage1Hub",
                "admin_password": "StrongPassword2026!",
                "network_mode": "lan",
            },
        )
        assert setup_r.status_code == 200, setup_r.text
        csrf = setup_r.json().get("csrf_token") or client.cookies.get("botbod_csrf") or ""
        hdrs = {"X-BotBod-CSRF": csrf}

        # 更新设备白名单为仅允许 bot-one，并确认持久化 node_bot_bindings 写入了 bot-one
        put_r = client.put(
            "/api/console/devices/console-dev-1",
            json={"allowed_bots": ["bot-one"], "allowed_bots_restricted": True},
            headers=hdrs,
        )
        assert put_r.status_code == 200, put_r.text
        dev_view = put_r.json()["device"]
        assert dev_view["allowed_bots"] == ["bot-one"]
        assert dev_view["allowed_bots_restricted"] is True
        console_handle = app.state.runtime.console_handle
        assert console_handle is not None
        assert (
            console_handle.store.get_state_copy()
            .get("routing", {})
            .get("node_bot_bindings", {})
            .get("console-dev-1")
            == "bot-one"
        )

        # 尝试切换到未授权 bot-two 必须被拒绝
        bad_sw = client.put(
            "/api/console/devices/console-dev-1",
            json={"active_bot_id": "bot-two"},
            headers=hdrs,
        )
        assert bad_sw.status_code == 400

        # 清空授权列表并保持 restricted=True，确认不会退化为全开放
        lock_r = client.put(
            "/api/console/devices/console-dev-1",
            json={"allowed_bots": [], "allowed_bots_restricted": True},
            headers=hdrs,
        )
        assert lock_r.status_code == 200
        assert lock_r.json()["device"]["allowed_bots"] == []
        assert lock_r.json()["device"]["allowed_bots_restricted"] is True
        assert core.router.is_bot_allowed_for_node("console-dev-1", "bot-one") is False

        # 检查 /api/console/bots 携带 availability_status 字段
        bots_r = client.get("/api/console/bots")
        assert bots_r.status_code == 200
        for item in bots_r.json()["bots"]:
            assert "availability_status" in item["health"]

        # 清空最后一个 Bot 后，控制台持久化 node_bot_bindings 也必须同步清空
        assert (
            console_handle.store.get_state_copy()
            .get("routing", {})
            .get("node_bot_bindings", {})
            .get("console-dev-1")
            is None
        )


async def test_revoked_device_reconnect_binding_bot_list_and_anonymous_mcp_isolation(
    tmp_path: Path,
) -> None:
    """回归测试：撤权重连、权威绑定越权、全撤权 bot.list、匿名枚举与全局慢订阅隔离。"""
    from botbod_hub.mcp_server.tools import _list_accessible_devices

    core = _build_core(tmp_path)
    bot_a = _ControllableCloudBot("bot-alpha", auto_reply=False)
    bot_b = _ControllableCloudBot("bot-beta", auto_reply=False)
    core.router.register_adapter("bot-alpha", bot_a, make_default=True)
    core.router.register_adapter("bot-beta", bot_b)
    core.router.set_voice_aliases({"bot-alpha": ["呼叫阿尔法"]})
    await core.startup()
    try:
        await core.register_device(
            DeviceRegistrationInput(
                node_id="node-hardening-1",
                display_name="加固测试机",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32s3",
                device_family="desktop_companion",
                model_id="waveshare-s3-175c",
                firmware_version="0.3.2",
                active_bot_id="bot-alpha",
                allowed_bots=("bot-alpha", "bot-beta"),
                allowed_bots_explicit=True,
            )
        )
        # 1. 撤销 bot-alpha，仅保留 bot-beta
        core.router.revoke_node_bot_access("node-hardening-1", "bot-alpha")

        # 权威绑定与初始绑定尝试绑定未授权 bot-alpha 必须被拒绝
        with pytest.raises(CoreError) as exc_auth:
            core.router.set_authoritative_node_binding("node-hardening-1", "bot-alpha")
        assert exc_auth.value.code == CoreErrorCode.POLICY_DENIED
        with pytest.raises(CoreError) as exc_init:
            core.router.bind_node_initial_bot("node-hardening-1", "bot-alpha")
        assert exc_init.value.code == CoreErrorCode.POLICY_DENIED

        # 设备携旧 NVS 里的 active_bot_id="bot-alpha" 断线重连，数据库与路由绝不能回退到 bot-alpha
        await core.mark_device_offline("node-hardening-1", reason="net_drop")
        reconn = await core.register_device(
            DeviceRegistrationInput(
                node_id="node-hardening-1",
                display_name="加固测试机",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32s3",
                device_family="desktop_companion",
                model_id="waveshare-s3-175c",
                firmware_version="0.3.2",
                active_bot_id="bot-alpha",
            )
        )
        assert reconn.active_bot_id == "bot-beta"
        assert core.router.get_active_bot("node-hardening-1") == "bot-beta"

        # 2. 语音转写命中未授权别名时抛 POLICY_DENIED 且状态机不卡在 LISTENING
        orig_transcribe = core.media.transcribe

        async def _alias_transcribe(*args: Any, **kwargs: Any) -> Any:
            res = await orig_transcribe(*args, **kwargs)
            return res.model_copy(update={"text": "呼叫阿尔法帮我查询"})

        core.media.transcribe = _alias_transcribe  # type: ignore[method-assign]
        wav_bytes = pack_pcm16_to_wav(bytes(3200), sample_rate_hz=16000, channels=1)
        with pytest.raises(CoreError) as exc_voice:
            await core.submit_turn(
                TurnRequest(
                    turn_id="t-unauth-alias",
                    node_id="node-hardening-1",
                    modality=TurnModality.VOICE,
                    audio_bytes=wav_bytes,
                    audio_mime_type="audio/wav",
                    audio_codec="wav",
                    sample_rate_hz=16000,
                )
            )
        assert exc_voice.value.code == CoreErrorCode.POLICY_DENIED
        assert core.state_machine.get_state("node-hardening-1", "bot-beta").value != "listening"

        # 3. 无关全局慢订阅溢出（drop_newest）不得误伤目标设备正常播报的 delivered=True
        sub_node = core.subscribe_events(node_id="node-hardening-1", event_types=("tts_audio",))
        sub_global_slow = core.event_bus.subscribe(
            node_id=None,
            event_types=("tts_audio",),
            maxsize=1,
            overflow_policy="drop_newest",
        )
        # 提前把无关全局订阅填满
        await core.event_bus.apublish(
            HubEvent(
                event_type="tts_audio",
                node_id="other-unrelated-node",
                bot_id="bot-beta",
                payload={},
            )
        )
        spk_ok = await core.mcp_speak(
            node_id="node-hardening-1",
            bot_id="bot-beta",
            text="目标设备正常播报不受全局慢订阅干扰",
        )
        assert spk_ok["delivered"] is True
        assert spk_ok["delivery_status"] == DeliveryStage.QUEUED
        sub_node.close()
        sub_global_slow.close()

        # 4. 撤掉最后一个 bot-beta 后：匿名 MCP 不得枚举该锁定设备；
        #    同时 bot.list 返回空列表且 active_bot_id=""
        core.router.revoke_node_bot_access("node-hardening-1", "bot-beta")
        anon_visible = _list_accessible_devices(core, include_offline=True, bot_id=None)
        assert all(d.node_id != "node-hardening-1" for d in anon_visible)

        sent_json: list[dict[str, Any]] = []
        seq = 0

        def _next_seq() -> int:
            nonlocal seq
            seq += 1
            return seq

        async def _send_json(obj: dict[str, Any]) -> None:
            sent_json.append(obj)

        async def _send_bytes(data: bytes) -> None:
            del data

        async def _on_reg(_nid: str) -> None:
            return None

        translator = BbpLiteTranslator(
            core=core,
            auth_device_id="node-hardening-1",
            send_json=_send_json,
            send_bytes=_send_bytes,
            next_seq=_next_seq,
            on_registered=_on_reg,
        )
        translator.node_id = "node-hardening-1"
        await translator._handle_bot_list({"direction": "request"}, ref_id=None)
        bl_frames = [m for m in sent_json if m.get("type") == "bot.list"]
        assert len(bl_frames) == 1
        assert bl_frames[0]["payload"]["bots"] == []
        assert bl_frames[0]["payload"]["active_bot_id"] == ""
    finally:
        await core.shutdown()


