"""P0-1 ~ P0-5 与 P1-1 ~ P1-5 全量整改端到端与边界负例回归测试。"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

import pytest

from botbod_hub.config import load_config
from botbod_hub.core.errors import CoreError, CoreErrorCode
from botbod_hub.core.hub_core import HubCore
from botbod_hub.core.jobs import OutboxStatus
from botbod_hub.core.models import (
    OutboundEvent,
    TerminalState,
    TurnContext,
    TurnModality,
    TurnRequest,
)
from botbod_hub.gateways.bbp_lite.models import build_bbp_envelope
from botbod_hub.gateways.bbp_lite.translator import BbpLiteTranslator
from botbod_hub.registry.models import DeviceCapabilities, DeviceProtocol, DeviceRegistrationInput


class _RecordingAdapter:
    """实现 BotAdapterProtocol 六大标准异步接口的测试适配器，记录提示词并经真实事件通道回传回复。"""

    def __init__(self, bot_id: str, reply_prefix: str = "收到", *, emit_tts: bool = False) -> None:
        self.bot_id = bot_id
        self._reply_prefix = reply_prefix
        self._emit_tts = emit_tts
        self._sinks: list[Any] = []
        self.received_turns: list[TurnContext] = []
        self.cancelled_tasks: list[str] = []

    async def health_check(self) -> dict[str, Any]:
        return {"healthy": True, "status": "ok", "latency_ms": 1.0, "detail": "ok"}

    async def dispatch_turn(self, turn_ctx: TurnContext) -> dict[str, Any]:
        self.received_turns.append(turn_ctx)
        task_id = f"task-{turn_ctx.turn_id}"
        reply = f"{self._reply_prefix}：{turn_ctx.text or ''}"

        async def _emit() -> None:
            for sink in list(self._sinks):
                emit_fn = getattr(sink, "emit", sink)
                await emit_fn(
                    OutboundEvent.text_delta(
                        node_id=turn_ctx.node_id,
                        bot_id=self.bot_id,
                        session_id=turn_ctx.session_id,
                        text=reply,
                        task_id=task_id,
                        final=True,
                        turn_id=turn_ctx.turn_id,
                    )
                )
                if self._emit_tts:
                    pcm_bytes = b"\x00\x01" * 1600
                    await emit_fn(
                        OutboundEvent.tts_audio(
                            node_id=turn_ctx.node_id,
                            bot_id=self.bot_id,
                            session_id=turn_ctx.session_id,
                            task_id=task_id,
                            mime_type="audio/pcm",
                            chunk_b64=base64.b64encode(pcm_bytes).decode("ascii"),
                            final=True,
                            turn_id=turn_ctx.turn_id,
                            message_id=f"tts-{turn_ctx.turn_id}",
                            text=reply,
                        )
                    )
                await emit_fn(
                    OutboundEvent.task_done(
                        node_id=turn_ctx.node_id,
                        bot_id=self.bot_id,
                        session_id=turn_ctx.session_id,
                        task_id=task_id,
                        summary_text=reply,
                        turn_id=turn_ctx.turn_id,
                    )
                )

        asyncio.create_task(_emit())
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
        self._sinks.append(sink)

    async def open_voice_stream(self, session: Any) -> dict[str, Any]:
        del session
        return {"stream_id": "vs-1", "session_id": "s-1", "active": True}


def _make_core(tmp_path: Path, *, auto_tts: bool = True) -> HubCore:
    cfg = load_config(
        env={"BOTBOD_AUTO_TTS_ON_BOT_REPLY": "true" if auto_tts else "false"},
        overrides={
            "db_path": tmp_path / "hub.sqlite3",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": tmp_path / "empty_plugins",
            "media_stub_mode": "deterministic",
        },
    )
    return HubCore(cfg)


async def _register_bbp_node(
    core: HubCore,
    node_id: str,
    *,
    audio_played_ack: bool = True,
    clear_initial: bool = True,
) -> tuple[BbpLiteTranslator, list[dict[str, Any]], list[bytes], Any]:
    sent_json: list[dict[str, Any]] = []
    sent_bytes: list[bytes] = []
    seq = 0
    sub_holder: list[Any] = []

    def _next_seq() -> int:
        nonlocal seq
        val = seq
        seq += 1
        return val

    async def _send_json(obj: dict[str, Any]) -> None:
        sent_json.append(obj)

    async def _send_bytes(raw: bytes) -> None:
        sent_bytes.append(raw)

    async def _on_reg(nid: str) -> None:
        sub_holder.append(core.subscribe_events(node_id=nid))

    translator = BbpLiteTranslator(
        core=core,
        auth_device_id=node_id,
        send_json=_send_json,
        send_bytes=_send_bytes,
        next_seq=_next_seq,
        on_registered=_on_reg,
    )
    caps: dict[str, Any] = {
        "buttons": True,
        "sensors": True,
        "camera": False,
        "offline_queue": False,
        "approval_ack": True,
    }
    if audio_played_ack:
        caps["audio_played_ack"] = True
    await translator.handle_inbound_envelope(
        build_bbp_envelope(
            "device.manifest",
            {
                "node_id": node_id,
                "model_id": "botbod-waveshare-s3-175c",
                "display_name": f"圆屏-{node_id}",
                "firmware_version": "0.3.0",
                "audio": {"codecs": ["pcm16le"], "sample_rates": [16000], "frame_ms": 20},
                "capabilities": caps,
            },
            seq=0,
        )
    )
    sub = sub_holder[0]
    while sub.qsize > 0:
        ev = await sub.get(timeout=0.5)
        await translator.handle_outbound_event(ev)
    if clear_initial:
        sent_json.clear()
        sent_bytes.clear()
    return translator, sent_json, sent_bytes, sub


async def _drain_to_translator(translator: BbpLiteTranslator, sub: Any) -> int:
    count = 0
    while sub.qsize > 0:
        ev = await sub.get(timeout=0.5)
        await translator.handle_outbound_event(ev)
        count += 1
    return count


@pytest.mark.asyncio
async def test_p0_2_and_p0_5_stop_playout_generation_sync_and_mcp_speak_state_machine(
    tmp_path: Path,
) -> None:
    """验证停声代次递增拦截推帧、两轮非零代次对齐、mcp_speak 双重状态机修复与无接收端回滚。"""
    core = _make_core(tmp_path)
    bot = _RecordingAdapter("bot-alpha")
    core.router.register_adapter("bot-alpha", bot, make_default=True)
    await core.startup()
    try:
        # 1. 无接收端场景：mcp_speak 不得卡死在 SPEAKING，必须立即回滚 IDLE
        await core.register_device(
            {
                "node_id": "offline-sub-node",
                "model_id": "botbod-waveshare-s3-175c",
                "display_name": "无订阅端",
                "firmware_version": "0.3.0",
                "audio": {"codecs": ["pcm16le"], "sample_rates": [16000], "frame_ms": 20},
                "capabilities": {
                    "buttons": True,
                    "sensors": False,
                    "camera": False,
                    "offline_queue": False,
                    "audio_played_ack": True,
                },
            },
            protocol=DeviceProtocol.BBP_LITE,
        )
        res_no_sub = await core.mcp_speak(
            node_id="offline-sub-node",
            bot_id="bot-alpha",
            text="无人订阅的语音",
        )
        assert res_no_sub["delivered"] is False
        assert core.state_machine.get_state("offline-sub-node", "bot-alpha") == TerminalState.IDLE

        # 2. 声明 audio_played_ack 的在线终端：mcp_speak 后保持 SPEAKING，
        #    直至收到真实 audio.played 才归回 IDLE
        translator, sent_json, sent_bytes, sub = await _register_bbp_node(
            core, "round-p05", audio_played_ack=True
        )
        res1 = await core.mcp_speak(
            node_id="round-p05",
            bot_id="bot-alpha",
            text="第一轮播报测试字幕与采样时钟对齐",
        )
        assert res1["delivered"] is True
        mid1 = str(res1["message_id"])
        assert core.state_machine.get_state("round-p05", "bot-alpha") == TerminalState.SPEAKING

        await _drain_to_translator(translator, sub)
        cfg_frames_1 = [m for m in sent_json if m["type"] == "audio.config"]
        assert len(cfg_frames_1) == 1
        gen1 = int(cfg_frames_1[0]["payload"]["generation"])
        assert gen1 >= 1
        assert cfg_frames_1[0]["payload"]["message_id"] == mid1
        assert len(sent_bytes) >= 1

        # 字幕采样时钟已写入完整文本且 audio.progress 可推进 subtitle_cursor_chars
        snap1 = core.playout_clock.get_message_snapshot(mid1)
        assert snap1 is not None
        assert snap1["subtitle_chars_total"] > 0
        half_samples = max(1, int(snap1["total_sent_samples"]) // 2)
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "audio.progress",
                {
                    "message_id": mid1,
                    "generation": gen1,
                    "played_samples": half_samples,
                    "buffer_ms": 120,
                    "sample_rate_hz": 16000,
                    "underruns": 0,
                    "state": "playing",
                },
                seq=10,
            )
        )
        snap1_mid = core.playout_clock.get_message_snapshot(mid1)
        assert snap1_mid is not None and snap1_mid["subtitle_cursor_chars"] > 0

        # 模拟用户在播报中途按 PWR 停声（stopped_by_user=True）
        gen_before_stop = translator._downlink_audio_gen
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "audio.played",
                {
                    "message_id": mid1,
                    "generation": gen1,
                    "played_samples": half_samples,
                    "buffer_ms": 100,
                    "sample_rate_hz": 16000,
                    "underruns": 0,
                    "stopped_by_user": True,
                },
                seq=11,
            )
        )
        # 停声后：网关代次递增、playout_clock 拒收旧代次继续推帧、状态机安全回落 IDLE
        assert translator._downlink_audio_gen > gen_before_stop
        assert (
            core.playout_clock.record_sent_samples(
                node_id="round-p05",
                message_id=mid1,
                generation=gen1,
                samples=320,
            )
            is False
        )
        assert core.state_machine.get_state("round-p05", "bot-alpha") == TerminalState.IDLE

        # 3. 第二轮播报：网关必须下发新代次 gen2 > gen1，且用 gen2 回报 audio.played 精准入账不丢弃
        sent_json.clear()
        sent_bytes.clear()
        res2 = await core.mcp_speak(
            node_id="round-p05",
            bot_id="bot-alpha",
            text="第二轮播报验证非零代次递增不会丢回执",
        )
        assert res2["delivered"] is True
        mid2 = str(res2["message_id"])
        await _drain_to_translator(translator, sub)
        cfg_frames_2 = [m for m in sent_json if m["type"] == "audio.config"]
        assert len(cfg_frames_2) == 1
        gen2 = int(cfg_frames_2[0]["payload"]["generation"])
        assert gen2 > gen1
        assert cfg_frames_2[0]["payload"]["message_id"] == mid2

        snap2 = core.playout_clock.get_message_snapshot(mid2)
        assert snap2 is not None
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "audio.played",
                {
                    "message_id": mid2,
                    "generation": gen2,
                    "played_samples": int(snap2["total_sent_samples"]),
                    "buffer_ms": 0,
                    "sample_rate_hz": 16000,
                    "underruns": 0,
                    "stopped_by_user": False,
                },
                seq=12,
            )
        )
        snap2_done = core.playout_clock.get_message_snapshot(mid2)
        assert snap2_done is not None and snap2_done["completed"] is True
        assert core.state_machine.get_state("round-p05", "bot-alpha") == TerminalState.IDLE
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_p0_1_p0_4_p1_3_jobs_focus_build_reconnect_handoff_and_ui_ack(
    tmp_path: Path,
) -> None:
    """验证离线不伪造 dispatched、白天失败带正文朗读、专注折叠与到期规则、
    重连补发、交接先停原端与圆屏已阅确认。
    """
    core = _make_core(tmp_path)
    bot = _RecordingAdapter("bot-alpha")
    core.router.register_adapter("bot-alpha", bot, make_default=True)
    await core.startup()
    try:
        # 1. 设备尚未在线时启动专注会话：绝不伪造 dispatched，诚实落 pending_offline
        focus, job_f, cmd_f, disp_f = await core.start_focus_session(
            node_id="round-jobs",
            duration_sec=120,
            purpose="深度研发",
        )
        assert focus.purpose == "深度研发"
        assert disp_f["dispatched"] is False
        assert cmd_f.status == OutboxStatus.PENDING
        assert job_f.notify_fact.delivery_state == "pending_offline"

        # 专注期内普通主动通知应被折叠归档而非打扰
        ntc_folded = await core.send_proactive_notice(
            node_id="round-jobs",
            title="周报提醒",
            summary="请整理本周进展",
            category="proactive",
            urgency="normal",
            hour_24=14,
        )
        assert ntc_folded["buffered_by_focus"] is True
        assert ntc_folded["delivered_to_bus"] is False

        # 2. 创建一条 device_online 规则，随后让设备上线注册：
        #    应冲刷待发出箱并执行 device_online 规则
        online_draft = core.rules.compile_natural_rule(
            "以后每次设备上线，提醒我查收消息",
            trigger_type="device_online",
            scope_nodes=["round-jobs"],
        )
        core.rules.save_rule(online_draft, activate=True)

        translator, sent_json, sent_bytes, sub = await _register_bbp_node(
            core, "round-jobs", audio_played_ack=True, clear_initial=False
        )
        await _drain_to_translator(translator, sub)
        assert any(m["type"] == "proactive.notice" for m in sent_json)

        # 结束专注会话并验证 timer_finished 规则联动
        timer_draft = core.rules.compile_natural_rule(
            "以后每次专注计时结束，提醒我喝口水",
            trigger_type="timer_finished",
            scope_nodes=["round-jobs"],
        )
        core.rules.save_rule(timer_draft, activate=True)
        done_res, _disp_done, rule_execs = await core.complete_focus_session(focus.session_id)
        assert done_res.session.status == "completed"
        assert len(rule_execs) >= 1
        await _drain_to_translator(translator, sub)

        # 3. 白天构建失败事件：正文不得为空且自动开启语音朗读（生成真实下行音频帧）
        sent_json.clear()
        sent_bytes.clear()
        build_out = await core.ingest_build_event_and_notify(
            source="github_actions",
            source_event_id="evt-day-fail-1",
            project="botbod",
            build_number="88",
            outcome="failed",
            error_reason="编译单元测试断言失败",
            target_node_id="round-jobs",
            local_hour=14,
        )
        await _drain_to_translator(translator, sub)
        build_notices = [
            m
            for m in sent_json
            if m["type"] == "proactive.notice" and m["payload"].get("category") == "build"
        ]
        assert len(build_notices) == 1
        assert "编译单元测试断言失败" in build_notices[0]["payload"]["summary"]
        assert build_notices[0]["payload"]["job_id"] == build_out["ingest"]["job"]["job_id"]
        assert len(sent_bytes) >= 1, "白天构建失败必须真实下发朗读音频帧"

        # 4. 固件回传 ui.state(proactive.notice, state=shown) -> 回写 notify_fact；
        #    点按待阅胶囊回传 state=acknowledged -> 闭环 user_ack
        pn_pl = build_notices[0]["payload"]
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "ui.state",
                {
                    "widget_id": "proactive.notice",
                    "card_id": pn_pl["notice_id"],
                    "notice_id": pn_pl["notice_id"],
                    "job_id": pn_pl["job_id"],
                    "command_id": pn_pl["command_id"],
                    "generation": pn_pl["generation"],
                    "state": "shown",
                    "badge_count": 1,
                },
                seq=20,
            )
        )
        await asyncio.sleep(0.05)
        job_after_show = core.jobs.get_job(pn_pl["job_id"])
        assert job_after_show is not None
        # 有语音朗读的构建失败通知在卡片刚展示时绝不提前虚报 spoken_completed，先忠实处于 running
        assert job_after_show.notify_fact.delivery_state == "running"

        # 硬件播完语音上报 audio.played 后，才闭环推进至 spoken_completed
        cfg_build = [m for m in sent_json if m["type"] == "audio.config"]
        assert cfg_build
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "audio.played",
                {
                    "message_id": cfg_build[-1]["payload"]["message_id"],
                    "generation": cfg_build[-1]["payload"]["generation"],
                    "played_samples": 1600,
                    "buffer_ms": 0,
                    "sample_rate_hz": 16000,
                    "underruns": 0,
                    "stopped_by_user": False,
                },
                seq=20,
            )
        )
        await asyncio.sleep(0.05)
        job_after_spoken = core.jobs.get_job(pn_pl["job_id"])
        assert job_after_spoken is not None
        assert job_after_spoken.notify_fact.delivery_state == "spoken_completed"

        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "ui.state",
                {
                    "widget_id": "proactive.notice",
                    "card_id": pn_pl["notice_id"],
                    "notice_id": pn_pl["notice_id"],
                    "job_id": pn_pl["job_id"],
                    "command_id": pn_pl["command_id"],
                    "generation": pn_pl["generation"],
                    "state": "interacted",
                    "selected_action_id": "proactive_ack",
                    "badge_count": 0,
                    "ack_text": "已在圆屏查看",
                },
                seq=21,
            )
        )
        await asyncio.sleep(0.05)
        job_after_ack = core.jobs.get_job(pn_pl["job_id"])
        assert job_after_ack is not None
        assert job_after_ack.user_ack.acknowledged is True
        assert job_after_ack.user_ack.ack_text == "已在圆屏查看"

        # 5. 跨端交接：先向新旧两节点注册，再验证交接前主动向原端发送
        #    handoff_stop_origin 并递增原端代次
        translator_2, sent_json_2, _sb2, sub_2 = await _register_bbp_node(
            core, "round-jobs-2", audio_played_ack=True
        )
        del translator_2, sent_json_2, sub_2
        watch_res = core.jobs.create_build_watch(
            project="botbod",
            build_number="90",
            target_node_id="round-jobs",
            require_confirm=False,
        )
        assert watch_res.job is not None
        sent_json.clear()
        ho = await core.handoff_job(watch_res.job.job_id, new_node_id="round-jobs-2")
        assert ho["origin_stop_requested"] is True
        await _drain_to_translator(translator, sub)
        assert any(
            m["type"] == "audio.config" and m["payload"].get("reason") == "handoff_stop_origin"
            for m in sent_json
        )
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_p0_4_p1_2_p1_5_voice_control_intents_memory_handoff_tracer_and_grants(
    tmp_path: Path,
) -> None:
    """验证语音延迟 7 项指标全非空、四句控制指令语音真实执行、
    跨 Bot 记忆摘要注入、点名清残留态与跨端授权防伪造。
    """
    core = _make_core(tmp_path, auto_tts=True)
    bot_a = _RecordingAdapter("bot-alpha", "甲回复", emit_tts=True)
    bot_b = _RecordingAdapter("bot-beta", "乙回复", emit_tts=True)
    core.router.register_adapter("bot-alpha", bot_a, make_default=True)
    core.router.register_adapter("bot-beta", bot_b)
    await core.startup()
    try:
        translator, sent_json, sent_bytes, sub = await _register_bbp_node(
            core, "round-voice", audio_played_ack=True
        )
        # 1. 预置已确认长期记忆（显式授权节点与 bot-beta）及一条未授权记忆，
        #    验证点名切到 bot-beta 时仅注入最小授权摘要且原 bot-alpha 不残留 LISTENING
        core.router.set_voice_aliases({"bot-beta": ["贝塔"]})
        mem = core.long_memory.propose_memory(
            category="preference",
            key_name="reply_tone",
            content="回答一律简洁控制在两句话以内",
            scope_nodes=["round-voice"],
            allowed_bots=["bot-beta"],
        )
        core.long_memory.confirm_memory(mem.memory_id)
        mem_secret = core.long_memory.propose_memory(
            category="fact",
            key_name="private_note",
            content="绝密财务口令禁止泄露给贝塔",
            scope_nodes=["round-voice"],
            allowed_bots=["bot-alpha"],
        )
        core.long_memory.confirm_memory(mem_secret.memory_id)

        # 通过 BBP-Lite 完整走一轮语音回合，触发 voice_tracer 核心延迟指标埋点
        turn_id = "turn-trace-7metrics"
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "turn.start",
                {"turn_id": turn_id, "modality": "text"},
                seq=1,
            )
        )
        assert core.state_machine.get_state("round-voice", "bot-alpha") == TerminalState.LISTENING
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "turn.text",
                {"turn_id": turn_id, "role": "user", "text": "让贝塔帮我看下进度"},
                seq=2,
            )
        )
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "turn.end",
                {"turn_id": turn_id, "total_audio_frames": 0, "reason": "button_released"},
                seq=3,
            )
        )
        await asyncio.sleep(0.15)
        await _drain_to_translator(translator, sub)

        # P1-5：点名切到 bot-beta 后，原 bot-alpha 绝不残留 LISTENING
        assert core.state_machine.get_state("round-voice", "bot-alpha") == TerminalState.IDLE
        # P0-4：bot-beta 收到的上下文必须仅包含经授权的长期记忆最小摘要，
        # 绝不泄露未授权给 bot-beta 的隐私记忆
        assert len(bot_b.received_turns) == 1
        intent_summary = bot_b.received_turns[0].user_intent_summary or ""
        assert "两句话以内" in intent_summary
        assert "绝密财务口令" not in intent_summary

        # 上报首段播放进度（device_first_audio）与正常播完（playout_done），
        # 再测按停延迟（interrupt_stop_ms）
        cfg_frames = [m for m in sent_json if m["type"] == "audio.config"]
        assert cfg_frames
        play_mid = cfg_frames[-1]["payload"]["message_id"]
        play_gen = cfg_frames[-1]["payload"]["generation"]
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "audio.progress",
                {
                    "message_id": play_mid,
                    "generation": play_gen,
                    "played_samples": 320,
                    "buffer_ms": 120,
                    "sample_rate_hz": 16000,
                    "underruns": 0,
                    "state": "playing",
                },
                seq=4,
            )
        )
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "audio.played",
                {
                    "message_id": play_mid,
                    "generation": play_gen,
                    "played_samples": 1600,
                    "buffer_ms": 0,
                    "sample_rate_hz": 16000,
                    "underruns": 0,
                    "stopped_by_user": False,
                },
                seq=5,
            )
        )
        # P1-2：核对正常播放链路 6 项核心延迟指标全部非空
        trace = core.voice_tracer.get_trace(turn_id)
        assert trace is not None
        metrics = trace["metrics_ms"]
        for metric_key in (
            "stt_ms",
            "first_token_ms",
            "tts_ready_ms",
            "gateway_first_frame_ms",
            "device_first_audio_ms",
            "total_playout_ms",
        ):
            assert metrics[metric_key] is not None, f"语音延迟追踪指标 {metric_key} 不得为 null"
            assert metrics[metric_key] >= 0.0

        # 另发起一轮播报后用户按停，核对第 7 项指标 interrupt_stop_ms 非空
        sent_json.clear()
        turn_stop = "turn-trace-stop"
        await translator.handle_inbound_envelope(
            build_bbp_envelope("turn.start", {"turn_id": turn_stop, "modality": "text"}, seq=6)
        )
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "turn.text",
                {"turn_id": turn_stop, "role": "user", "text": "给我读一段长说明"},
                seq=7,
            )
        )
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "turn.end",
                {"turn_id": turn_stop, "total_audio_frames": 0, "reason": "button_released"},
                seq=8,
            )
        )
        await asyncio.sleep(0.15)
        await _drain_to_translator(translator, sub)
        cfg_stop = [m for m in sent_json if m["type"] == "audio.config"]
        assert cfg_stop
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "audio.played",
                {
                    "message_id": cfg_stop[-1]["payload"]["message_id"],
                    "generation": cfg_stop[-1]["payload"]["generation"],
                    "played_samples": 320,
                    "buffer_ms": 80,
                    "sample_rate_hz": 16000,
                    "underruns": 0,
                    "stopped_by_user": True,
                },
                seq=9,
            )
        )
        trace_stop = core.voice_tracer.get_trace(turn_stop)
        assert trace_stop is not None
        assert trace_stop["metrics_ms"]["interrupt_stop_ms"] is not None
        assert trace_stop["metrics_ms"]["interrupt_stop_ms"] >= 0.0

        # 2. 四句控制指令语音主路径真实动作验证（删记忆 + 级联暂停依赖规则）
        dep_rule = core.rules.save_rule(
            core.rules.compile_natural_rule(
                "以后每次项目构建完成，失败告诉我原因",
                dependent_memory_ids=[mem.memory_id],
            ),
            activate=True,
        )
        ack_del = await core.submit_turn(
            TurnRequest(
                turn_id="turn-forget-mem",
                node_id="round-voice",
                modality=TurnModality.TEXT,
                text="忘掉我之前说的偏好：回答一律简洁控制在两句话以内",
            )
        )
        assert ack_del.accepted is True
        assert core.long_memory.get_memory(mem.memory_id) is None
        paused_rule = core.rules.get_rule(dep_rule.rule_id)
        assert paused_rule is not None and paused_rule.status == "paused"

        # 3. 设备授权硬校验：跨设备读取必须校验持久化 can_handoff=True，
        #    禁止盲信 explicit_cross_device_grant
        assert (
            core.identity.can_read_device_history(
                requester_node_id="node-b",
                target_node_id="node-a",
                explicit_cross_device_grant=True,
            )
            is False
        )
        core.identity.set_device_grant(node_id="node-a", can_handoff=True)
        core.identity.set_device_grant(node_id="node-b", can_handoff=False)
        assert (
            core.identity.can_read_device_history(
                requester_node_id="node-b",
                target_node_id="node-a",
                explicit_cross_device_grant=True,
            )
            is False
        )
        core.identity.set_device_grant(node_id="node-b", can_handoff=True)
        assert (
            core.identity.can_read_device_history(
                requester_node_id="node-b",
                target_node_id="node-a",
                explicit_cross_device_grant=True,
            )
            is True
        )

        # 4. 设备授权禁止发声时 mcp_speak 返回 POLICY_DENIED
        core.identity.set_device_grant(node_id="round-voice", can_speak=False)
        with pytest.raises(CoreError) as exc_deny:
            await core.mcp_speak(node_id="round-voice", bot_id="bot-alpha", text="应被授权拦截")
        assert exc_deny.value.code == CoreErrorCode.POLICY_DENIED
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_p1_5_mcp_inbox_multi_message_disambiguation_and_strict_tools_schema(
    tmp_path: Path,
) -> None:
    """验证多条未回复消息时按已领取或指定编号精准消账，
    且 spec/mcp-physical/v1/tools.json 契约未被破坏。
    """
    core = _make_core(tmp_path)
    m1 = core.voice_inbox.push_message(
        bot_id="bot-alpha",
        node_id="node-1",
        text="第一条消息",
        turn_id="t1",
        task_id="task-t1",
        session_id="sess-1",
    )
    m2 = core.voice_inbox.push_message(
        bot_id="bot-alpha",
        node_id="node-1",
        text="第二条消息",
        turn_id="t2",
        task_id="task-t2",
        session_id="sess-1",
    )

    # 均未领取且未传 message_id 时保持严格不盲猜（返回 None）
    assert (
        core.voice_inbox.find_reply_target(
            bot_id="bot-alpha", node_id="node-1", prefer_single_acked=True
        )
        is None
    )
    # 仅领取第二条消息后，prefer_single_acked=True 可精准定位第二条消账
    fetched = core.voice_inbox.list_messages(
        bot_id="bot-alpha", node_id="node-1", limit=1, mark_acked=True
    )
    assert len(fetched) == 1 and fetched[0]["message_id"] == m2.message_id
    target = core.voice_inbox.find_reply_target(
        bot_id="bot-alpha",
        node_id="node-1",
        prefer_single_acked=True,
    )
    assert target is not None and target.message_id == m2.message_id

    # 显式传入 message_id 时精准命中第一条
    explicit_target = core.voice_inbox.find_reply_target(
        message_id=m1.message_id,
        bot_id="bot-alpha",
        node_id="node-1",
    )
    assert explicit_target is not None and explicit_target.message_id == m1.message_id

    # 验证 6 个物理 MCP 工具严格契约保持完好
    repo_root = Path(__file__).resolve().parents[3]
    tools_json_path = repo_root / "spec" / "mcp-physical" / "v1" / "tools.json"
    tools_json = json.loads(tools_json_path.read_text(encoding="utf-8"))
    tool_names = [item["name"] for item in tools_json["tools"]]
    assert len(tool_names) == 6
    assert "botbod_speak" in tool_names
    speak_schema = next(
        item["inputSchema"] for item in tools_json["tools"] if item["name"] == "botbod_speak"
    )
    assert speak_schema.get("additionalProperties") is False


def test_p0_3_online_device_physical_approval_gate_and_p1_4_wardrobe_fallback_visibility(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证在线物理设备协作审批必须经物理门控裁决，且衣橱替身资产显式标注并可禁用。"""
    import threading

    from fastapi.testclient import TestClient

    from botbod_hub.app import create_app
    from botbod_hub.config import HubConfig
    from botbod_hub.console.bootstrap import apply_auto_bootstrap
    from botbod_hub.core.wardrobe import WardrobeStore

    # 1. P1-4：缺少真实服装文件时显式标注 is_fallback=True；禁用替身时标为 missing/not ready
    fake_root = tmp_path / "fake_assets"
    fallback_bbdv = (
        fake_root
        / "web"
        / "firmware"
        / "botbod-waveshare-s3-175c"
        / "blackcat_vinyl_466.bbdv"
    )
    fallback_bbdv.parent.mkdir(parents=True, exist_ok=True)
    fallback_bbdv.write_bytes(b"BBDV01" + b"\x00" * 64)

    monkeypatch.setenv("BOTBOD_WARDROBE_ASSETS_ROOT", str(fake_root))
    monkeypatch.setenv("BOTBOD_WARDROBE_ALLOW_FALLBACK", "true")
    store_fb = WardrobeStore(tmp_path / "wd_fb")
    mime_fb = next(o.to_public_dict() for o in store_fb.list_outfits() if o.id == "french_mime")
    assert mime_fb["ready"] is True
    assert mime_fb["is_fallback"] is True
    assert mime_fb["asset_source"] == "fallback"

    monkeypatch.setenv("BOTBOD_WARDROBE_ALLOW_FALLBACK", "false")
    store_strict = WardrobeStore(tmp_path / "wd_strict")
    mime_strict = next(
        o.to_public_dict() for o in store_strict.list_outfits() if o.id == "french_mime"
    )
    assert mime_strict["ready"] is False
    assert mime_strict["asset_source"] == "missing"

    # 2. P0-3：在线设备发起协作审批时，物理门控拒绝必须阻断协作执行并返回 403
    base_cfg = HubConfig(
        http_host="127.0.0.1",
        http_port=8080,
        mcp_port=8081,
        db_path=tmp_path / "collab_gate.sqlite3",
        audit_ledger_path=tmp_path / "collab_audit.jsonl",
        media_stub_mode="enabled",
    )
    cfg, _ = apply_auto_bootstrap(base_cfg, auto_bootstrap=True)
    extra = dict(cfg.extra_sections or {})
    extra["console"] = {"auto_bootstrapped": True}
    cfg = cfg.model_copy(update={"extra_sections": extra})
    app = create_app(cfg, mount_mcp=False, mount_console=True)
    bot_a = _RecordingAdapter("bot-a", "甲")
    app.state.core.router.register_adapter("bot-a", bot_a, make_default=True)

    with TestClient(app) as client:
        boot = client.post(
            "/api/console/bootstrap/init",
            json={
                "hub_name": "门控测试中枢",
                "admin_password": "safe-password-123",
                "network_mode": "lan",
                "public_base_url": "",
            },
        )
        assert boot.status_code == 200
        headers = {"X-BotBod-CSRF": boot.json()["csrf_token"]}

        core = app.state.core
        core.registry.register_or_update(
            DeviceRegistrationInput(
                node_id="phys-screen-1",
                display_name="物理圆屏",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32-s3",
                firmware_version="0.3.0",
                device_family="waveshare",
                model_id="botbod-waveshare-s3-175c",
                capabilities=DeviceCapabilities(buttons=True, extra={"audio_played_ack": True}),
            ),
        )

        # 监听中枢审批挂起记录并按指令模拟物理按键裁决（拒绝或批准）
        def _decide_on_prompt(decision_val: str) -> None:
            import time

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                with core.approval_gate._lock:
                    pending_items = list(core.approval_gate._pending.values())
                if pending_items:
                    p = pending_items[0].prompt
                    core.approval_gate.resolve(
                        approval_id=p.approval_id,
                        node_id=p.node_id,
                        decision=decision_val,
                        interaction_id=p.interaction_id,
                        nonce_token=p.nonce_token,
                        source="physical_button",
                    )
                    return
                time.sleep(0.02)

        r_prop = client.post(
            "/api/console/evolution/collaborations",
            headers=headers,
            json={
                "goal": "物理门控测试",
                "shared_summary": "仅测试物理拒绝阻断",
                "node_id": "phys-screen-1",
                "roles": [{"bot_id": "bot-a", "role": "总结者", "instruction": "总结"}],
            },
        )
        assert r_prop.status_code == 200
        cid = r_prop.json()["session"]["collab_id"]
        aid = r_prop.json()["session"]["approval_id"]

        t = threading.Thread(target=_decide_on_prompt, args=("deny",), daemon=True)
        t.start()
        r_run = client.post(
            f"/api/console/evolution/collaborations/{cid}/approve",
            headers=headers,
            json={
                "approval_id": aid,
                "approved": True,
                "physical_approval_timeout_s": 5.0,
            },
        )
        t.join(timeout=3.0)
        assert r_run.status_code == 403, r_run.text
        assert r_run.json()["physical_approval"]["decision"] == "deny"
        assert r_run.json()["session"]["status"] == "rejected"
        assert len(bot_a.received_turns) == 0, "物理审批拒绝后绝不得向北桥智能体派发摘要"

        # 正向对照：设备物理按键确认批准后，才真实派发北桥智能体并返回 completed
        r_prop_ok = client.post(
            "/api/console/evolution/collaborations",
            headers=headers,
            json={
                "goal": "物理门控正向放行测试",
                "shared_summary": "用户物理按键确认后派发",
                "node_id": "phys-screen-1",
                "roles": [{"bot_id": "bot-a", "role": "总结者", "instruction": "总结"}],
            },
        )
        assert r_prop_ok.status_code == 200
        cid_ok = r_prop_ok.json()["session"]["collab_id"]
        aid_ok = r_prop_ok.json()["session"]["approval_id"]

        t_ok = threading.Thread(target=_decide_on_prompt, args=("approve",), daemon=True)
        t_ok.start()
        r_run_ok = client.post(
            f"/api/console/evolution/collaborations/{cid_ok}/approve",
            headers=headers,
            json={
                "approval_id": aid_ok,
                "approved": True,
                "physical_approval_timeout_s": 5.0,
            },
        )
        t_ok.join(timeout=3.0)
        assert r_run_ok.status_code == 200, r_run_ok.text
        assert r_run_ok.json()["physical_approval"]["decision"] == "approve"
        assert r_run_ok.json()["session"]["status"] == "completed"
        assert len(bot_a.received_turns) == 1

        # 3. 安全回归：在线设备时传入 require_physical_approval=False 绝不允许绕过物理审批门控
        r_prop_bypass = client.post(
            "/api/console/evolution/collaborations",
            headers=headers,
            json={
                "goal": "尝试绕过在线物理审批",
                "shared_summary": "测试 require_physical_approval=false 拦截",
                "node_id": "phys-screen-1",
                "roles": [{"bot_id": "bot-a", "role": "总结者", "instruction": "总结"}],
            },
        )
        assert r_prop_bypass.status_code == 200
        cid_bp = r_prop_bypass.json()["session"]["collab_id"]
        aid_bp = r_prop_bypass.json()["session"]["approval_id"]
        t_bp = threading.Thread(target=_decide_on_prompt, args=("deny",), daemon=True)
        t_bp.start()
        r_run_bp = client.post(
            f"/api/console/evolution/collaborations/{cid_bp}/approve",
            headers=headers,
            json={
                "approval_id": aid_bp,
                "approved": True,
                "require_physical_approval": False,
                "physical_approval_timeout_s": 5.0,
            },
        )
        t_bp.join(timeout=3.0)
        assert r_run_bp.status_code == 403, (
            f"在线设备不得被 require_physical_approval=false 绕过: {r_run_bp.text}"
        )
        assert r_run_bp.json()["physical_approval"]["mode"] == "physical_gate"
        assert len(bot_a.received_turns) == 1

        # 4. 设备授权禁止物理审批（can_approve=False）直接返回 403 POLICY_DENIED
        r_grant_deny = client.put(
            "/api/console/evolution/device-grants/phys-screen-1",
            headers=headers,
            json={"can_approve": False},
        )
        assert r_grant_deny.status_code == 200
        r_prop_noapr = client.post(
            "/api/console/evolution/collaborations",
            headers=headers,
            json={
                "goal": "禁审批设备协作拦截",
                "shared_summary": "设备无物理审批权限",
                "node_id": "phys-screen-1",
                "roles": [{"bot_id": "bot-a", "role": "总结者", "instruction": "总结"}],
            },
        )
        cid_na = r_prop_noapr.json()["session"]["collab_id"]
        aid_na = r_prop_noapr.json()["session"]["approval_id"]
        r_run_na = client.post(
            f"/api/console/evolution/collaborations/{cid_na}/approve",
            headers=headers,
            json={"approval_id": aid_na, "approved": True},
        )
        assert r_run_na.status_code == 403
        assert r_run_na.json()["code"] == str(CoreErrorCode.POLICY_DENIED)

        # 5. 外部构建 Webhook 推送 outcome="cancelled" 正常落库不崩溃（200 且状态为 cancelled）
        import hashlib
        import hmac

        monkeypatch.setenv("BOTBOD_BUILD_WEBHOOK_SECRET", "review-secret-xyz")
        cancel_body = json.dumps(
            {
                "source": "github_actions",
                "source_event_id": "evt-cancelled-001",
                "project": "botbod/hub",
                "build_number": "777",
                "outcome": "cancelled",
                "error_reason": "手动取消工作流",
                "target_node_id": "phys-screen-1",
                "local_hour": 15,
            }
        ).encode("utf-8")
        sig = "sha256=" + hmac.new(b"review-secret-xyz", cancel_body, hashlib.sha256).hexdigest()
        r_wh = client.post(
            "/webhooks/build-events",
            content=cancel_body,
            headers={"Content-Type": "application/json", "X-BotBod-Signature": sig},
        )
        assert r_wh.status_code == 200, r_wh.text
        assert r_wh.json()["ingest"]["job"]["task_fact"]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_review_regressions_stt_mention_intents_focus_isolation_and_multi_sentence(
    tmp_path: Path,
) -> None:
    """复核专项回归：纯音频 STT 点名切流清残留、四句控制指令、无关播报不误结专注任务、
    夜间时区白天构建不吞音、多句字幕同步与空追问判错。
    """
    import datetime

    from botbod_hub.core.jobs import JobStatus
    from botbod_hub.media.codecs.wav import pack_pcm16_to_wav
    from botbod_hub.media.models import TranscriptResult

    core = _make_core(tmp_path)
    bot_alpha = _RecordingAdapter("bot-alpha", "小甲")
    bot_beta = _RecordingAdapter("bot-beta", "小乙")
    core.router.register_adapter("bot-alpha", bot_alpha, make_default=True)
    core.router.register_adapter("bot-beta", bot_beta, make_default=False)
    core.router.set_voice_aliases({"bot-beta": ["小乙"]})

    translator, sent_json, sent_bin, sub = await _register_bbp_node(
        core, "round-reg", audio_played_ack=True
    )

    try:
        # 1. 纯音频 WAV 走异步 STT 转写后语音点名切 Bot：
        #    必须将原默认 bot-alpha 从 LISTENING 退回 IDLE
        async def _fake_stt(*_args: Any, **_kwargs: Any) -> TranscriptResult:
            return TranscriptResult(
                text="让小乙帮我看下现在的状态",
                engine_id="test-stt",
                codec="wav",
                sample_rate_hz=16000,
                channels=1,
                byte_length=3244,
                audio_sha256="a" * 64,
                duration_ms=100.0,
                confidence=0.98,
                language="zh",
            )

        core.media.transcribe = _fake_stt  # type: ignore[method-assign]
        wav_bytes = pack_pcm16_to_wav(b"\x01\x00" * 1600, sample_rate_hz=16000, channels=1)
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "turn.start",
                {"turn_id": "turn-wav-mention", "modality": "voice"},
                seq=1,
            )
        )
        assert core.state_machine.get_state("round-reg", "bot-alpha") == TerminalState.LISTENING
        ack_wav = await core.submit_turn(
            TurnRequest(
                turn_id="turn-wav-mention",
                node_id="round-reg",
                modality=TurnModality.VOICE,
                audio_bytes=wav_bytes,
                audio_mime_type="audio/wav",
            )
        )
        assert ack_wav.bot_id == "bot-beta"
        assert core.state_machine.get_state("round-reg", "bot-alpha") == TerminalState.IDLE
        assert len(bot_beta.received_turns) == 1

        # 2. 四句控制指令剩余三句（stop_playout / cancel_job / pause_rule 含单规则与多规则消歧）
        # 2a. stop_playout 语音停声：作废播放时钟并下发 voice_stop_playout
        core.playout_clock.open_stream(
            node_id="round-reg",
            message_id="tts-active-1",
            turn_id="turn-active-1",
            full_text="正在朗读",
        )
        sent_json.clear()
        ack_stop = await core.submit_turn(
            TurnRequest(
                turn_id="turn-cmd-stop",
                node_id="round-reg",
                modality=TurnModality.TEXT,
                text="别说了，停一下",
            )
        )
        assert ack_stop.accepted is True
        await _drain_to_translator(translator, sub)
        assert any(
            m["type"] == "audio.config" and m["payload"].get("reason") == "voice_stop_playout"
            for m in sent_json
        )
        # 2b. cancel_job 取消进行中专注任务（同时关闭活跃 focus_sessions，防僵尸专注锁）
        focus_c, job_c, _cmd_c, _disp_c = await core.start_focus_session(
            node_id="round-reg", duration_sec=600, purpose="语音取消测试专注"
        )
        ack_cancel = await core.submit_turn(
            TurnRequest(
                turn_id="turn-cmd-cancel-job",
                node_id="round-reg",
                modality=TurnModality.TEXT,
                text="取消本次任务",
            )
        )
        assert ack_cancel.accepted is True
        reloaded_jc = core.jobs.get_job(job_c.job_id)
        assert reloaded_jc is not None and reloaded_jc.status == JobStatus.CANCELLED
        assert core.jobs.list_focus_sessions(node_id="round-reg", status="active") == []
        # 2c. pause_rule 单规则直停 + 多规则消歧保留原状
        r1 = core.rules.save_rule(
            core.rules.compile_natural_rule("以后每次项目构建完成，失败告诉我原因"),
            activate=True,
        )
        ack_pause_1 = await core.submit_turn(
            TurnRequest(
                turn_id="turn-cmd-pause-1",
                node_id="round-reg",
                modality=TurnModality.TEXT,
                text="以后都别这样提醒",
            )
        )
        assert ack_pause_1.accepted is True
        r1_after = core.rules.get_rule(r1.rule_id)
        assert r1_after is not None and r1_after.status == "paused"

        core.rules.resume_rule(r1.rule_id)
        r2 = core.rules.save_rule(
            core.rules.compile_natural_rule("以后每次专注计时结束，提醒我喝口水"),
            activate=True,
        )
        ack_pause_amb = await core.submit_turn(
            TurnRequest(
                turn_id="turn-cmd-pause-amb",
                node_id="round-reg",
                modality=TurnModality.TEXT,
                text="暂停自动规则",
            )
        )
        assert ack_pause_amb.accepted is True
        # 多条活跃规则未指定哪条时必须进入消歧，不误删/不误停
        assert core.rules.get_rule(r1.rule_id).status == "active"  # type: ignore[union-attr]
        assert core.rules.get_rule(r2.rule_id).status == "active"  # type: ignore[union-attr]

        # 3. 活跃专注任务绝不被无关语音 audio.played 误结单
        focus_iso, job_iso, _cmd_iso, _ = await core.start_focus_session(
            node_id="round-reg", duration_sec=900, purpose="深度写代码"
        )
        await _drain_to_translator(translator, sub)
        spk = await core.mcp_speak(
            node_id="round-reg", bot_id="bot-alpha", text="这是一句与专注无关的播报"
        )
        await _drain_to_translator(translator, sub)
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "audio.played",
                {
                    "message_id": spk["message_id"],
                    "generation": core.playout_clock.get_node_snapshot("round-reg")["generation"],  # type: ignore[index]
                    "played_samples": 1600,
                    "buffer_ms": 0,
                    "underruns": 0,
                    "stopped_by_user": False,
                },
                seq=30,
            )
        )
        still_running_focus = core.jobs.get_job(job_iso.job_id)
        assert still_running_focus is not None and still_running_focus.status == JobStatus.RUNNING
        # 清理该专注以免拦截后续测试通知
        await core.complete_focus_session(focus_iso.session_id, cancelled=True)
        await _drain_to_translator(translator, sub)

        # 4. 宿主机当前小时落在静默时段时，显式传入 local_hour=14 的白天构建失败仍须正常朗读
        cur_h = datetime.datetime.now().hour
        quiet_start = cur_h
        quiet_end = (cur_h + 2) % 24
        if quiet_start <= 14 < quiet_end or (
            quiet_start > quiet_end and (14 >= quiet_start or 14 < quiet_end)
        ):
            test_day_hour = (quiet_end + 2) % 24
        else:
            test_day_hour = 14
        core.identity.upsert_profile(quiet_start_hour=quiet_start, quiet_end_hour=quiet_end)
        build_res = await core.ingest_build_event_and_notify(
            source="github_actions",
            source_event_id="evt-day-in-night-host",
            project="botbod/hub",
            build_number="888",
            outcome="failed",
            error_reason="编译单元测试失败",
            target_node_id="round-reg",
            local_hour=test_day_hour,
        )
        assert build_res["dispatch"]["dispatched"] is True
        assert build_res["dispatch"]["notice_result"]["quiet_suppressed"] is False
        assert build_res["dispatch"]["notice_result"]["spoken"] is True
        assert build_res["dispatch"]["notice_result"]["spoken_message_id"] != ""

        # 5. 流式多句回复 playout_clock.full_text 跨句持续同步 + 被中断推帧不回写 dispatched
        sent_bin.clear()
        pcm_chunk = b"\x02\x00" * 960
        ok1 = await translator._emit_downlink_tts_frames(
            pcm_chunk,
            mime_type="audio/pcm",
            is_final=False,
            is_stub=True,
            turn_id="turn-multi-sent",
            message_id="mid-multi-sent",
            spoken_text="第一句话。",
            gen_guard=translator._downlink_audio_gen,
        )
        ok2 = await translator._emit_downlink_tts_frames(
            pcm_chunk,
            mime_type="audio/pcm",
            is_final=True,
            is_stub=True,
            turn_id="turn-multi-sent",
            message_id="mid-multi-sent",
            spoken_text="第二句话继续同步。",
            gen_guard=translator._downlink_audio_gen,
        )
        assert ok1 is True and ok2 is True
        multi_snap = core.playout_clock.get_message_snapshot("mid-multi-sent")
        assert multi_snap is not None
        assert multi_snap["subtitle_chars_total"] == len("第一句话。第二句话继续同步。")
        # 已取消流调用 _emit_downlink_tts_frames 返回 False
        translator._cancelled_turns.add("turn-cancelled-mid")
        ok_cancelled = await translator._emit_downlink_tts_frames(
            pcm_chunk,
            mime_type="audio/pcm",
            is_final=True,
            is_stub=True,
            turn_id="turn-cancelled-mid",
            message_id="mid-cancelled-mid",
            spoken_text="不应发出",
            gen_guard=translator._downlink_audio_gen,
        )
        assert ok_cancelled is False

        # 6. can_display=False 严格拦截 mcp_show_card 且压制主动通知屏显
        core.identity.set_device_grant(node_id="round-reg", can_speak=True, can_display=False)
        with pytest.raises(CoreError) as card_err:
            await core.mcp_show_card(
                node_id="round-reg",
                bot_id="bot-alpha",
                title="禁屏显测试",
                body="不应展示",
            )
        assert card_err.value.code == CoreErrorCode.POLICY_DENIED
        notice_no_disp = await core.send_proactive_notice(
            node_id="round-reg",
            title="仅播报不屏显",
            summary="允许声音但禁止屏幕显示",
            hour_24=test_day_hour,
            speak_when_allowed=True,
        )
        assert notice_no_disp["display_suppressed"] is True
        assert notice_no_disp["delivered_to_bus"] is False
        assert notice_no_disp["spoken"] is True

        # 7. 未登记陌生设备请求端跨端历史读取必须拒绝
        core.identity.set_device_grant(node_id="round-reg", can_handoff=True)
        assert (
            core.identity.can_read_device_history(
                requester_node_id="unregistered-stranger-node",
                target_node_id="round-reg",
                explicit_cross_device_grant=True,
            )
            is False
        )

        # 8. collaboration.followup_role 收到空响应必须判 error 而非 ok
        sess_empty = core.collaboration.propose_collaboration(
            goal="空响应定向测试",
            shared_summary="摘要",
            roles=[{"bot_id": "bot-alpha", "role": "评审", "instruction": "评审"}],
        )
        call_cnt = 0

        async def _ok_then_empty(bot_id: str, role: str, prompt: str) -> Any:
            nonlocal call_cnt
            del bot_id, role, prompt
            call_cnt += 1
            if call_cnt >= 2:
                return {"summary": "", "points": []}
            return {"ok": True, "summary": "首轮正常结果", "points": ["点1"]}

        await core.collaboration.approve_and_run(
            sess_empty.collab_id,
            _ok_then_empty,
            approval_id=sess_empty.approval_id,
            approved=True,
        )
        fup_res = await core.collaboration.followup_role(
            sess_empty.collab_id,
            target_bot_id="bot-alpha",
            question="请给出细节",
            dispatch_fn=_ok_then_empty,
        )
        assert fup_res["status"] == "error"
        assert fup_res["answer"] == ""
    finally:
        sub.close()
        await core.shutdown()


