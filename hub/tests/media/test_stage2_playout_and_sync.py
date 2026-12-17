"""第二阶段实时播控、自适应缓冲、字幕同步时钟、分阶段语音追踪与主动消息回归测试。"""

from __future__ import annotations

import itertools
from pathlib import Path
from typing import Any

import pytest

from botbod_hub.config import load_config
from botbod_hub.core.hub_core import HubCore
from botbod_hub.core.identity import CompanionIdentityManager
from botbod_hub.core.models import HubEvent
from botbod_hub.gateways.bbp_lite.models import build_bbp_envelope, validate_bbp_envelope
from botbod_hub.gateways.bbp_lite.translator import BbpLiteTranslator
from botbod_hub.media.config import MediaConfig
from botbod_hub.media.pipeline import MediaPipeline
from botbod_hub.media.playout import (
    AdaptiveBufferAdvisor,
    PlayoutClockCoordinator,
    VoicePipelineTracer,
)
from botbod_hub.storage.sqlite import CURRENT_SCHEMA_VERSION, UnifiedStorage


def _build_core(tmp_path: Path) -> HubCore:
    cfg = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "stage2.db",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": tmp_path / "empty_plugins",
            "media_stub_mode": "deterministic",
        },
    )
    return HubCore(cfg, media=MediaPipeline(config=MediaConfig(stub_enabled=True)))


def test_unified_storage_migration_and_companion_identity_isolation(tmp_path: Path) -> None:
    """验证统一 SQLite WAL 迁移版本、静默时段跨午夜判断及跨设备历史访问隔离。"""
    db_file = tmp_path / "unified.db"
    storage = UnifiedStorage(db_file)
    try:
        assert storage.schema_version() == CURRENT_SCHEMA_VERSION
        identity = CompanionIdentityManager(storage)
        profile = identity.upsert_profile(
            display_name="桌边小伴",
            persona_style="简洁稳重",
            quiet_start_hour=22,
            quiet_end_hour=7,
        )
        assert profile.display_name == "桌边小伴"
        assert profile.is_quiet_hour(23) is True
        assert profile.is_quiet_hour(2) is True
        assert profile.is_quiet_hour(10) is False

        grant = identity.set_device_grant(
            node_id="screen-1", can_speak=True, can_display=True, can_approve=True
        )
        assert grant.can_speak is True
        assert identity.can_read_device_history(
            requester_node_id="screen-1", target_node_id="screen-1"
        )
        assert not identity.can_read_device_history(
            requester_node_id="screen-2", target_node_id="screen-1"
        )
        # 未登记持久化设备授权的陌生请求端，即便显式传参也绝不允许跨端读取
        assert not identity.can_read_device_history(
            requester_node_id="screen-2",
            target_node_id="screen-1",
            explicit_cross_device_grant=True,
        )
        identity.set_device_grant(
            node_id="screen-2",
            can_speak=True,
            can_display=True,
            can_approve=True,
            can_handoff=True,
        )
        assert identity.can_read_device_history(
            requester_node_id="screen-2",
            target_node_id="screen-1",
            explicit_cross_device_grant=True,
        )
        identity.set_device_grant(
            node_id="screen-2",
            can_speak=True,
            can_display=True,
            can_approve=True,
            can_handoff=False,
        )
        assert not identity.can_read_device_history(
            requester_node_id="screen-2",
            target_node_id="screen-1",
            explicit_cross_device_grant=True,
        )
    finally:
        storage.close()


def test_adaptive_buffer_advisor_three_tiers_upgrade_and_downgrade() -> None:
    """验证 120 / 240 / 560 ms 三档自适应缓冲的欠载升档与连续洁净降档。"""
    advisor = AdaptiveBufferAdvisor(default_tier_ms=240)
    d0 = advisor.get_tier("node-lan", network_profile="lan")
    assert d0.prebuf_ms == 120
    assert d0.short_eos_immediate is True

    # 轻度欠载从 120 升到 240
    d1 = advisor.observe_playout("node-lan", underruns=1, buffer_ms=40)
    assert d1.prebuf_ms == 240 and d1.changed is True

    # 严重欠载从 240 升到 560
    d2 = advisor.observe_playout("node-lan", underruns=3, buffer_ms=0)
    assert d2.prebuf_ms == 560 and d2.changed is True

    # 连续 3 次零欠载平滑降档回 240
    assert advisor.observe_playout("node-lan", underruns=0, buffer_ms=200).prebuf_ms == 560
    assert advisor.observe_playout("node-lan", underruns=0, buffer_ms=200).prebuf_ms == 560
    d_down = advisor.observe_playout("node-lan", underruns=0, buffer_ms=200)
    assert d_down.prebuf_ms == 240 and d_down.changed is True


def test_playout_clock_generation_guard_and_subtitle_cursor() -> None:
    """验证旧代次生产者失权拦截、按实报采样点推进字幕游标及停声保留剩余文字。"""
    clock = PlayoutClockCoordinator()
    s1 = clock.open_stream(
        node_id="dev-1",
        message_id="msg-1",
        turn_id="turn-1",
        full_text="你好世界这是第二段播报测试",
        sample_rate_hz=16000,
    )
    assert clock.record_sent_samples(
        node_id="dev-1",
        message_id="msg-1",
        generation=s1.generation,
        samples=32000,
        eos=True,
    )
    # 实报播放一半（16000 样本 = 1000 ms），字幕同步推进到一半
    snap_half = clock.report_progress(
        node_id="dev-1",
        message_id="msg-1",
        played_samples=16000,
        buffer_ms=400,
        generation=s1.generation,
    )
    assert snap_half is not None
    assert snap_half["played_ms"] == 1000
    assert snap_half["subtitle_cursor_chars"] == 6
    assert snap_half["subtitle_read_text"] == "你好世界这是"
    assert snap_half["subtitle_remaining_text"] == "第二段播报测试"

    # 开启新代次后，旧生产者继续写样本被立即拦截，旧代次迟到回执被拒收
    s2 = clock.open_stream(
        node_id="dev-1",
        message_id="msg-2",
        turn_id="turn-2",
        full_text="新回复",
        sample_rate_hz=16000,
    )
    assert s2.generation > s1.generation
    assert not clock.record_sent_samples(
        node_id="dev-1",
        message_id="msg-1",
        generation=s1.generation,
        samples=1600,
    )
    assert (
        clock.report_progress(
            node_id="dev-1",
            message_id="msg-2",
            played_samples=8000,
            generation=s1.generation,
        )
        is None
    )


def test_voice_pipeline_tracer_monotonic_breakdown() -> None:
    """验证单调时钟分阶段语音延迟分解。"""
    tracer = VoicePipelineTracer()
    tracer.start_trace(node_id="dev-1", bot_id="coze", turn_id="t-1", lang="zh-CN")
    tracer.mark_stage("t-1", "capture_end", mono_ms=1000.0)
    tracer.mark_stage("t-1", "stt_done", mono_ms=1280.0)
    tracer.mark_stage("t-1", "first_token", mono_ms=1620.0)
    tracer.mark_stage("t-1", "tts_ready", mono_ms=1850.0)
    tracer.mark_stage("t-1", "gateway_first_frame", mono_ms=1870.0)
    tracer.mark_stage("t-1", "device_first_audio", mono_ms=2020.0)
    tracer.mark_stage("t-1", "playout_done", mono_ms=3400.0)
    data = tracer.get_trace("t-1")
    assert data is not None
    m = data["metrics_ms"]
    assert m["stt_ms"] == 280.0
    assert m["first_token_ms"] == 340.0
    assert m["device_first_audio_ms"] == 1020.0
    assert m["total_playout_ms"] == 2400.0


@pytest.mark.asyncio
async def test_gateway_stage2_audio_progress_adaptive_config_and_proactive_quiet(
    tmp_path: Path,
) -> None:
    """端到端验证网关音频进度与播放回执触发缓冲升档及夜间静默主动通知。"""
    core = _build_core(tmp_path)
    sent_json: list[dict[str, Any]] = []
    sent_bytes: list[bytes] = []
    seq = itertools.count(1)

    async def _send_json(obj: dict[str, Any]) -> None:
        sent_json.append(obj)

    async def _send_bytes(raw: bytes) -> None:
        sent_bytes.append(raw)

    async def _on_reg(_nid: str) -> None:
        return None

    try:
        await core.register_device(
            {
                "node_id": "screen-stage2",
                "model_id": "waveshare-s3-175c",
                "display_name": "微雪圆屏",
                "firmware_version": "0.3.2",
                "audio": {"codecs": ["pcm16le"], "sample_rates": [16000], "frame_ms": 20},
                "capabilities": {
                    "buttons": True,
                    "sensors": True,
                    "camera": False,
                    "offline_queue": False,
                },
            }
        )
        gateway = BbpLiteTranslator(
            core=core,
            auth_device_id="screen-stage2",
            send_json=_send_json,
            send_bytes=_send_bytes,
            next_seq=seq.__next__,
            on_registered=_on_reg,
        )
        gateway.node_id = "screen-stage2"

        # 订阅出站事件直连网关
        sub = core.event_bus.subscribe(node_id="screen-stage2")

        # 1. 开启播放流并接收进度与严重欠载播完回执 -> 自动下发 audio.config 升档
        opened = core.playout_clock.open_stream(
            node_id="screen-stage2",
            message_id="msg-adapt-1",
            turn_id="turn-adapt-1",
            full_text="这是一句用于测试自适应缓冲与字幕时钟同步的回复。",
            sample_rate_hz=16000,
        )
        core.playout_clock.record_sent_samples(
            node_id="screen-stage2",
            message_id="msg-adapt-1",
            generation=opened.generation,
            samples=32000,
            eos=True,
        )
        prog_env = build_bbp_envelope(
            "audio.progress",
            {
                "message_id": "msg-adapt-1",
                "generation": opened.generation,
                "played_samples": 12000,
                "buffer_ms": 180,
                "sample_rate_hz": 16000,
                "underruns": 0,
                "state": "playing",
            },
            seq=1,
        )
        validate_bbp_envelope(prog_env)
        await gateway.handle_inbound_envelope(prog_env)

        snap = core.playout_clock.get_message_snapshot("msg-adapt-1")
        assert snap is not None and snap["played_samples"] == 12000

        played_env = build_bbp_envelope(
            "audio.played",
            {
                "message_id": "msg-adapt-1",
                "generation": opened.generation,
                "played_samples": 32000,
                "buffer_ms": 0,
                "sample_rate_hz": 16000,
                "underruns": 3,
                "stopped_by_user": False,
                "prebuf_ms": 240,
            },
            seq=2,
        )
        validate_bbp_envelope(played_env)
        await gateway.handle_inbound_envelope(played_env)

        # 泵取队列中的 audio_config 下发至网关
        while sub.qsize > 0:
            ev = sub.get_nowait()
            assert isinstance(ev, HubEvent)
            await gateway.handle_outbound_event(ev)

        cfg_frames = [m for m in sent_json if m["type"] == "audio.config"]
        assert len(cfg_frames) == 1
        assert cfg_frames[0]["payload"]["prebuf_ms"] == 560
        validate_bbp_envelope(cfg_frames[0])

        # 2. 夜间静默主动消息：绝不亮屏唤醒、绝不发声
        core.identity.upsert_profile(quiet_start_hour=22, quiet_end_hour=7)
        res = await core.send_proactive_notice(
            node_id="screen-stage2",
            title="构建 #42 失败",
            summary="单元测试超时",
            category="build",
            urgency="normal",
            job_id="job-42",
            hour_24=23,
            speak_when_allowed=True,
        )
        assert res["quiet_suppressed"] is True
        assert res["spoken"] is False
        assert res["notice"]["silent_only"] is True
        assert res["notice"]["wake_screen"] is False

        while sub.qsize > 0:
            ev = sub.get_nowait()
            await gateway.handle_outbound_event(ev)

        notice_frames = [m for m in sent_json if m["type"] == "proactive.notice"]
        assert len(notice_frames) == 1
        assert notice_frames[0]["payload"]["silent_only"] is True
        assert notice_frames[0]["payload"]["wake_screen"] is False
        validate_bbp_envelope(notice_frames[0])
    finally:
        await core.shutdown()
