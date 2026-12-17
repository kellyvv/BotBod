"""BotBod 第二阶段播放代次控制、自适应缓冲决策、字幕同步时钟与分阶段语音追踪模块。"""

from __future__ import annotations

import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Literal

BufferTierMs = Literal[120, 240, 560]
ALLOWED_PREBUF_TIERS_MS: tuple[BufferTierMs, ...] = (120, 240, 560)
DEFAULT_SAMPLE_RATE_HZ = 16000


def _mono_ms() -> float:
    return time.monotonic() * 1000.0


def _wall_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class VoiceStageTrace:
    """单回合分阶段语音延迟追踪记录（全部采用单调时钟计算耗时，避免跨机时钟相减）。"""

    trace_id: str
    node_id: str
    bot_id: str
    turn_id: str
    lang: str = ""
    network_profile: str = "lan"
    created_at_ms: int = field(default_factory=_wall_ms)
    stages_mono_ms: dict[str, float] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def mark(self, stage: str, *, mono_ms: float | None = None, **extra: Any) -> float:
        ts = _mono_ms() if mono_ms is None else float(mono_ms)
        if stage not in self.stages_mono_ms:
            self.stages_mono_ms[stage] = ts
        if extra:
            self.metadata.update(extra)
        return ts

    def elapsed_ms(self, start_stage: str, end_stage: str) -> float | None:
        t0 = self.stages_mono_ms.get(start_stage)
        t1 = self.stages_mono_ms.get(end_stage)
        if t0 is None or t1 is None:
            return None
        return round(max(0.0, t1 - t0), 2)

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "node_id": self.node_id,
            "bot_id": self.bot_id,
            "turn_id": self.turn_id,
            "lang": self.lang,
            "network_profile": self.network_profile,
            "created_at_ms": self.created_at_ms,
            "stages": sorted(self.stages_mono_ms.keys()),
            "metrics_ms": {
                "stt_ms": self.elapsed_ms("capture_end", "stt_done"),
                "first_token_ms": self.elapsed_ms("stt_done", "first_token"),
                "tts_ready_ms": self.elapsed_ms("first_token", "tts_ready"),
                "gateway_first_frame_ms": self.elapsed_ms("capture_end", "gateway_first_frame"),
                "device_first_audio_ms": self.elapsed_ms("capture_end", "device_first_audio"),
                "total_playout_ms": self.elapsed_ms("capture_end", "playout_done"),
                "interrupt_stop_ms": self.elapsed_ms("interrupt_requested", "interrupt_confirmed"),
            },
            "metadata": dict(self.metadata),
        }


class VoicePipelineTracer:
    """线程安全的分阶段语音事件追踪器（按 turn_id 归档，有界环形保留）。"""

    def __init__(self, *, max_traces: int = 256) -> None:
        self._max_traces = max(16, int(max_traces))
        self._lock = threading.RLock()
        self._traces: OrderedDict[str, VoiceStageTrace] = OrderedDict()

    def start_trace(
        self,
        *,
        node_id: str,
        bot_id: str,
        turn_id: str,
        lang: str = "",
        network_profile: str = "lan",
        trace_id: str | None = None,
    ) -> VoiceStageTrace:
        tid = str(turn_id or "").strip() or f"turn-{uuid.uuid4().hex[:10]}"
        with self._lock:
            existing = self._traces.get(tid)
            if existing is not None:
                self._traces.move_to_end(tid)
                return existing
            trace = VoiceStageTrace(
                trace_id=trace_id or f"vtr_{uuid.uuid4().hex[:12]}",
                node_id=str(node_id or ""),
                bot_id=str(bot_id or ""),
                turn_id=tid,
                lang=str(lang or ""),
                network_profile=str(network_profile or "lan"),
            )
            trace.mark("capture_start")
            self._traces[tid] = trace
            while len(self._traces) > self._max_traces:
                self._traces.popitem(last=False)
            return trace

    def mark_stage(
        self,
        turn_id: str,
        stage: str,
        *,
        node_id: str = "",
        bot_id: str = "",
        mono_ms: float | None = None,
        **extra: Any,
    ) -> VoiceStageTrace:
        tid = str(turn_id or "").strip()
        with self._lock:
            trace = self._traces.get(tid)
            if trace is None:
                trace = VoiceStageTrace(
                    trace_id=f"vtr_{uuid.uuid4().hex[:12]}",
                    node_id=str(node_id or ""),
                    bot_id=str(bot_id or ""),
                    turn_id=tid or f"turn-{uuid.uuid4().hex[:10]}",
                )
                self._traces[trace.turn_id] = trace
                while len(self._traces) > self._max_traces:
                    self._traces.popitem(last=False)
            else:
                self._traces.move_to_end(tid)
            trace.mark(stage, mono_ms=mono_ms, **extra)
            return trace

    def get_trace(self, turn_id: str) -> dict[str, Any] | None:
        with self._lock:
            trace = self._traces.get(str(turn_id or "").strip())
            return trace.to_dict() if trace is not None else None

    def list_recent(self, *, node_id: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        clean_node = str(node_id or "").strip()
        cap = max(1, min(200, int(limit)))
        with self._lock:
            items = list(reversed(self._traces.values()))
        if clean_node:
            items = [it for it in items if it.node_id == clean_node]
        return [it.to_dict() for it in items[:cap]]


@dataclass
class AdaptiveBufferDecision:
    """推荐下发给终端的自适应缓冲档位与理由。"""

    prebuf_ms: BufferTierMs
    rebuf_ms: int
    short_eos_immediate: bool
    reason: str
    changed: bool = False

    def to_payload(self, *, generation: int = 0) -> dict[str, Any]:
        return {
            "prebuf_ms": int(self.prebuf_ms),
            "rebuf_ms": int(self.rebuf_ms),
            "short_eos_immediate": bool(self.short_eos_immediate),
            "generation": max(0, int(generation)),
            "reason": self.reason,
        }


class AdaptiveBufferAdvisor:
    """依据欠载与网络质量在 120 / 240 / 560 ms 三档间自适应升降级。"""

    def __init__(self, *, default_tier_ms: BufferTierMs = 240) -> None:
        self._default_tier: BufferTierMs = (
            default_tier_ms if default_tier_ms in ALLOWED_PREBUF_TIERS_MS else 240
        )
        self._lock = threading.RLock()
        self._node_tier: dict[str, BufferTierMs] = {}
        self._clean_streaks: dict[str, int] = {}

    @staticmethod
    def _rebuf_for_tier(tier_ms: BufferTierMs) -> int:
        if tier_ms == 120:
            return 100
        if tier_ms == 240:
            return 180
        return 320

    def get_tier(self, node_id: str, *, network_profile: str = "lan") -> AdaptiveBufferDecision:
        clean_node = str(node_id or "").strip()
        with self._lock:
            tier = self._node_tier.get(clean_node)
            if tier is None:
                prof = str(network_profile or "lan").strip().lower()
                if prof in {"lan", "local"}:
                    tier = 120
                elif prof in {"cross_region", "wan_slow", "cellular"}:
                    tier = 560
                else:
                    tier = self._default_tier
                self._node_tier[clean_node] = tier
            return AdaptiveBufferDecision(
                prebuf_ms=tier,
                rebuf_ms=self._rebuf_for_tier(tier),
                short_eos_immediate=True,
                reason=f"profile:{network_profile}",
                changed=False,
            )

    def set_tier(
        self, node_id: str, tier_ms: int, *, reason: str = "manual"
    ) -> AdaptiveBufferDecision:
        if tier_ms not in ALLOWED_PREBUF_TIERS_MS:
            raise ValueError(f"缓冲档位仅允许 {ALLOWED_PREBUF_TIERS_MS}，当前收到: {tier_ms}")
        clean_node = str(node_id or "").strip()
        typed_tier: BufferTierMs = tier_ms  # type: ignore[assignment]
        with self._lock:
            prev = self._node_tier.get(clean_node)
            self._node_tier[clean_node] = typed_tier
            self._clean_streaks[clean_node] = 0
        return AdaptiveBufferDecision(
            prebuf_ms=typed_tier,
            rebuf_ms=self._rebuf_for_tier(typed_tier),
            short_eos_immediate=True,
            reason=reason,
            changed=(prev != typed_tier),
        )

    def observe_playout(
        self,
        node_id: str,
        *,
        underruns: int,
        buffer_ms: int | None = None,
        stopped_by_user: bool = False,
    ) -> AdaptiveBufferDecision:
        """根据实报欠载次数与余量平滑升级/降级缓冲水线。"""
        clean_node = str(node_id or "").strip()
        with self._lock:
            cur = self._node_tier.get(clean_node, self._default_tier)
            idx = ALLOWED_PREBUF_TIERS_MS.index(cur)
            next_idx = idx
            reason = "stable"

            if int(underruns) >= 2:
                next_idx = min(len(ALLOWED_PREBUF_TIERS_MS) - 1, idx + 1)
                self._clean_streaks[clean_node] = 0
                reason = f"upgrade_underruns:{underruns}"
            elif int(underruns) == 1:
                self._clean_streaks[clean_node] = 0
                if idx == 0:
                    next_idx = 1
                    reason = "upgrade_mild_underrun"
            elif not stopped_by_user:
                streak = self._clean_streaks.get(clean_node, 0) + 1
                self._clean_streaks[clean_node] = streak
                # 连续 3 次零欠载且缓冲充裕时降档降低首声延迟
                if streak >= 3 and idx > 0 and (buffer_ms is None or buffer_ms >= 80):
                    next_idx = idx - 1
                    self._clean_streaks[clean_node] = 0
                    reason = "downgrade_clean_streak"

            next_tier = ALLOWED_PREBUF_TIERS_MS[next_idx]
            changed = next_tier != cur
            self._node_tier[clean_node] = next_tier
            return AdaptiveBufferDecision(
                prebuf_ms=next_tier,
                rebuf_ms=self._rebuf_for_tier(next_tier),
                short_eos_immediate=True,
                reason=reason,
                changed=changed,
            )


@dataclass
class PlayoutStreamState:
    """单台终端当前活跃或最近停止的下行音频播放时钟状态。"""

    node_id: str
    message_id: str
    turn_id: str
    generation: int
    full_text: str = ""
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ
    total_sent_samples: int = 0
    played_samples: int = 0
    buffer_ms: int = 0
    underruns: int = 0
    eos_sent: bool = False
    active: bool = True
    stopped_by_user: bool = False
    completed: bool = False
    updated_at_ms: int = field(default_factory=_wall_ms)

    @property
    def played_ms(self) -> int:
        rate = max(8000, int(self.sample_rate_hz or DEFAULT_SAMPLE_RATE_HZ))
        return int((max(0, self.played_samples) * 1000) // rate)

    @property
    def total_sent_ms(self) -> int:
        rate = max(8000, int(self.sample_rate_hz or DEFAULT_SAMPLE_RATE_HZ))
        return int((max(0, self.total_sent_samples) * 1000) // rate)

    def subtitle_cursor_chars(self) -> int:
        """按已播采样数与已发总采样数之比估算字幕同步推进位置。"""
        text_len = len(self.full_text)
        if text_len == 0:
            return 0
        if self.completed:
            return text_len
        if self.total_sent_samples <= 0:
            return 0
        ratio = max(0.0, min(1.0, float(self.played_samples) / float(self.total_sent_samples)))
        return int(round(text_len * ratio))

    def to_snapshot(self) -> dict[str, Any]:
        cursor = self.subtitle_cursor_chars()
        return {
            "node_id": self.node_id,
            "message_id": self.message_id,
            "turn_id": self.turn_id,
            "generation": self.generation,
            "sample_rate_hz": self.sample_rate_hz,
            "total_sent_samples": self.total_sent_samples,
            "total_sent_ms": self.total_sent_ms,
            "played_samples": self.played_samples,
            "played_ms": self.played_ms,
            "buffer_ms": self.buffer_ms,
            "underruns": self.underruns,
            "eos_sent": self.eos_sent,
            "active": self.active,
            "stopped_by_user": self.stopped_by_user,
            "completed": self.completed,
            "subtitle_chars_total": len(self.full_text),
            "subtitle_cursor_chars": cursor,
            "subtitle_read_text": self.full_text[:cursor],
            "subtitle_remaining_text": self.full_text[cursor:],
            "updated_at_ms": self.updated_at_ms,
        }


class PlayoutClockCoordinator:
    """维护每台终端唯一的下行播放代次、取消失权校验、字幕采样时钟与跨端交接进度。"""

    def __init__(self, *, max_history: int = 256) -> None:
        self._lock = threading.RLock()
        self._node_gen: dict[str, int] = {}
        self._active_stream: dict[str, PlayoutStreamState] = {}
        self._by_message: OrderedDict[str, PlayoutStreamState] = OrderedDict()
        self._max_history = max(32, int(max_history))

    def open_stream(
        self,
        *,
        node_id: str,
        message_id: str,
        turn_id: str,
        full_text: str = "",
        sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
    ) -> PlayoutStreamState:
        """为节点开启新一代播放流，同时令旧生产者立刻失权。"""
        clean_node = str(node_id or "").strip()
        clean_mid = str(message_id or "").strip() or f"play_{uuid.uuid4().hex[:10]}"
        with self._lock:
            prev = self._active_stream.get(clean_node)
            if prev is not None and prev.active:
                prev.active = False
                prev.updated_at_ms = _wall_ms()
            next_gen = self._node_gen.get(clean_node, 0) + 1
            self._node_gen[clean_node] = next_gen
            state = PlayoutStreamState(
                node_id=clean_node,
                message_id=clean_mid,
                turn_id=str(turn_id or ""),
                generation=next_gen,
                full_text=str(full_text or ""),
                sample_rate_hz=int(sample_rate_hz or DEFAULT_SAMPLE_RATE_HZ),
            )
            self._active_stream[clean_node] = state
            self._by_message[clean_mid] = state
            self._by_message.move_to_end(clean_mid)
            while len(self._by_message) > self._max_history:
                self._by_message.popitem(last=False)
            return state

    def is_generation_current(self, node_id: str, generation: int) -> bool:
        with self._lock:
            return self._node_gen.get(str(node_id or "").strip(), 0) == int(generation)

    def invalidate_node(self, node_id: str, *, stopped_by_user: bool = False) -> int:
        """作废节点当前播放流（用于重连清空旧流或用户抢停），返回新代次。"""
        clean_node = str(node_id or "").strip()
        with self._lock:
            prev = self._active_stream.get(clean_node)
            if prev is not None and prev.active:
                prev.active = False
                if stopped_by_user:
                    prev.stopped_by_user = True
                prev.updated_at_ms = _wall_ms()
            next_gen = self._node_gen.get(clean_node, 0) + 1
            self._node_gen[clean_node] = next_gen
            return next_gen

    def record_sent_samples(
        self,
        *,
        node_id: str,
        message_id: str,
        generation: int,
        samples: int,
        eos: bool = False,
        append_text: str = "",
        sync_text: str = "",
    ) -> bool:
        """记录发往设备的样本数；若生产者已失权（旧代次），返回 False 拦截继续推帧。"""
        clean_node = str(node_id or "").strip()
        clean_mid = str(message_id or "").strip()
        with self._lock:
            if self._node_gen.get(clean_node, 0) != int(generation):
                return False
            st = self._by_message.get(clean_mid)
            if st is None or st.node_id != clean_node or st.generation != int(generation):
                return False
            if not st.active or st.stopped_by_user:
                return False
            st.total_sent_samples += max(0, int(samples))
            if sync_text:
                clean_sync = str(sync_text)
                if not st.full_text:
                    st.full_text = clean_sync
                elif clean_sync.startswith(st.full_text):
                    st.full_text = clean_sync
                elif not st.full_text.endswith(clean_sync):
                    st.full_text = f"{st.full_text}{clean_sync}"
            elif append_text:
                st.full_text = f"{st.full_text}{append_text}"
            if eos:
                st.eos_sent = True
            st.updated_at_ms = _wall_ms()
            return True

    def report_progress(
        self,
        *,
        node_id: str,
        message_id: str,
        played_samples: int,
        buffer_ms: int = 0,
        underruns: int = 0,
        generation: int | None = None,
        sample_rate_hz: int | None = None,
        stopped_by_user: bool = False,
        completed: bool = False,
    ) -> dict[str, Any] | None:
        """吸收设备实报的播放采样点、余量与欠载次数，拒收旧代次回执。"""
        clean_node = str(node_id or "").strip()
        clean_mid = str(message_id or "").strip()
        with self._lock:
            st = self._by_message.get(clean_mid)
            if st is None:
                cur = self._active_stream.get(clean_node)
                if cur is not None and (cur.message_id == clean_mid or cur.turn_id == clean_mid):
                    st = cur
                else:
                    return None
            if st.node_id != clean_node:
                return None
            if generation is not None and int(generation) > 0 and int(generation) != st.generation:
                return None
            st.played_samples = max(st.played_samples, max(0, int(played_samples)))
            st.buffer_ms = max(0, int(buffer_ms))
            st.underruns = max(st.underruns, max(0, int(underruns)))
            if sample_rate_hz and int(sample_rate_hz) > 0:
                st.sample_rate_hz = int(sample_rate_hz)
            if stopped_by_user:
                st.stopped_by_user = True
                st.active = False
                # 用户停声立即递增节点代次，确保仍在途的生产者立刻失权禁发后续帧
                cur_gen = self._node_gen.get(clean_node, 0)
                self._node_gen[clean_node] = max(cur_gen, st.generation) + 1
            if completed:
                st.completed = True
                st.active = False
            st.updated_at_ms = _wall_ms()
            return st.to_snapshot()

    def get_node_snapshot(self, node_id: str) -> dict[str, Any] | None:
        with self._lock:
            st = self._active_stream.get(str(node_id or "").strip())
            return st.to_snapshot() if st is not None else None

    def get_message_snapshot(self, message_id: str) -> dict[str, Any] | None:
        with self._lock:
            st = self._by_message.get(str(message_id or "").strip())
            return st.to_snapshot() if st is not None else None


__all__ = [
    "ALLOWED_PREBUF_TIERS_MS",
    "AdaptiveBufferAdvisor",
    "AdaptiveBufferDecision",
    "BufferTierMs",
    "PlayoutClockCoordinator",
    "PlayoutStreamState",
    "VoicePipelineTracer",
    "VoiceStageTrace",
]
