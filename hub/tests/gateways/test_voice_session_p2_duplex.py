"""P2 全双工实时语音南向网关测试：24 kHz 优先协商、16k<->24k 单点重采样与云端 VAD 双向打断。"""

from __future__ import annotations

import asyncio
import math
import struct
from pathlib import Path
from typing import Any

import pytest
from botbod_adapter_sdk import (
    BotAdapter,
    CancelAck,
    CancelFinalState,
    DispatchAck,
    DispatchTaskStatus,
    HealthState,
    HealthStatus,
    VoiceCodec,
    VoiceSessionInput,
    VoiceStreamHandle,
)

from botbod_hub.config import HubConfig
from botbod_hub.core.hub_core import HubCore
from botbod_hub.core.models import AdapterCapabilities, AdapterManifest
from botbod_hub.gateways.bbp_lite.models import build_bbp_envelope
from botbod_hub.gateways.bbp_lite.translator import BbpLiteTranslator
from botbod_hub.media.bbp_audio import encode_bbp_audio_frame, parse_bbp_audio_frame


def _make_sine_pcm16le(sample_rate_hz: int, duration_ms: int, freq_hz: float = 440.0) -> bytes:
    n_samples = int(sample_rate_hz * duration_ms // 1000)
    buf = bytearray()
    for idx in range(n_samples):
        val = int(12000 * math.sin(2.0 * math.pi * freq_hz * idx / sample_rate_hz))
        buf.extend(struct.pack("<h", val))
    return bytes(buf)


class _Native24kHandle(VoiceStreamHandle):
    """模拟原生 24 kHz PCM16LE 实时语音流句柄（支持 iter_audio、iter_events 与打断）。"""

    def __init__(self, session_id: str) -> None:
        super().__init__(
            stream_id=f"live24k-{session_id}",
            session_id=session_id,
            active=True,
            codec=VoiceCodec.PCM16LE,
            sample_rate=24000,
        )
        self._rx_uplink: list[bytes] = []
        self._dl_audio_q: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._ev_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._on_upstream_barge_in: Any = None
        self._gen: int = 0
        self._interrupted: int = 0

    def set_on_upstream_barge_in(self, cb: Any) -> None:
        self._on_upstream_barge_in = cb

    async def send_audio(self, data: bytes) -> None:
        self._rx_uplink.append(bytes(data))

    async def push_downlink_24k(self, pcm_24k: bytes) -> None:
        await self._dl_audio_q.put(pcm_24k)

    async def trigger_upstream_vad_barge_in(self) -> None:
        self._gen += 1
        while not self._dl_audio_q.empty():
            self._dl_audio_q.get_nowait()
        await self._ev_q.put(
            {"type": "barge_in", "source": "upstream_vad", "generation_id": self._gen}
        )
        if callable(self._on_upstream_barge_in):
            self._on_upstream_barge_in("upstream_vad_interrupt", self._gen)

    async def iter_audio(self):
        while True:
            item = await self._dl_audio_q.get()
            if item is None:
                break
            yield item

    async def iter_events(self):
        while True:
            item = await self._ev_q.get()
            if item is None:
                break
            yield item

    async def interrupt(self, reason: str = "user_interrupt") -> None:
        del reason
        self._interrupted += 1
        self._gen += 1

    async def close(self) -> None:
        self.active = False
        await self._dl_audio_q.put(None)
        await self._ev_q.put(None)


class _Native24kAdapter(BotAdapter):
    """声明 preferred_voice_sample_rate=24000 的品牌中立全双工语音适配器。"""

    preferred_voice_sample_rate = 24000

    def __init__(self) -> None:
        self.opened_sessions: list[VoiceSessionInput] = []
        self.handles: list[_Native24kHandle] = []

    async def health_check(self) -> HealthStatus:
        return HealthStatus(healthy=True, status=HealthState.OK, latency_ms=1.0, detail="ok")

    async def dispatch_turn(self, turn_ctx: Any) -> DispatchAck:
        del turn_ctx
        return DispatchAck(
            accepted=True,
            task_id="t-1",
            status=DispatchTaskStatus.RUNNING,
            accepted_at_ms=1000,
        )

    async def cancel_task(self, task_id: str) -> CancelAck:
        return CancelAck(
            task_id=task_id,
            cancelled=True,
            final_state=CancelFinalState.CANCELLED,
        )

    async def submit_approval(self, approval_id: str, decision: Any) -> Any:
        del approval_id, decision
        raise NotImplementedError

    async def subscribe_events(self, sink: Any) -> None:
        del sink

    async def open_voice_stream(self, session: VoiceSessionInput) -> VoiceStreamHandle:
        self.opened_sessions.append(session)
        h = _Native24kHandle(session.session_id)
        self.handles.append(h)
        return h

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_gateway_voice_session_24k_negotiation_16k_24k_resample_and_bidirectional_barge_in(
    tmp_path: Path,
) -> None:
    """验证网关优先按 24kHz 协商北向、单点 16k<->24k 重采样、40ms 切片及云端 VAD 打断下行。"""
    cfg = HubConfig(
        db_path=tmp_path / "hub.sqlite3",
        audit_ledger_path=tmp_path / "audit.jsonl",
        plugins_dir=tmp_path / "empty",
    )
    core = HubCore(cfg)
    await core.startup()
    try:
        adapter = _Native24kAdapter()
        core.router.register_adapter(
            "duplex-24k",
            adapter,
            manifest=AdapterManifest(
                schema_version="1.0",
                id="duplex-24k",
                display_name="Duplex 24k",
                version="0.1.0",
                maturity="native",
                compatible_hub=">=0.1.0,<0.2.0",
                capabilities=AdapterCapabilities(
                    async_task=True,
                    realtime_voice=True,
                    outbound_mcp=False,
                    approval_native=False,
                ),
            ),
            make_default=True,
        )

        sent_json: list[dict[str, Any]] = []
        sent_bytes: list[bytes] = []
        seq = 0

        def next_seq() -> int:
            nonlocal seq
            seq += 1
            return seq

        async def send_json(obj: dict[str, Any]) -> None:
            sent_json.append(obj)

        async def send_bytes(raw: bytes) -> None:
            sent_bytes.append(raw)

        async def on_reg(_nid: str) -> None:
            return None

        translator = BbpLiteTranslator(
            core=core,
            auth_device_id="esp-16k",
            send_json=send_json,
            send_bytes=send_bytes,
            next_seq=next_seq,
            on_registered=on_reg,
        )

        # 注册 16 kHz 微雪圆屏设备
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "device.manifest",
                {
                    "node_id": "esp-16k",
                    "model_id": "waveshare-s3-175c",
                    "display_name": "16k 设备",
                    "firmware_version": "1.0.0",
                    "audio": {"codecs": ["pcm16le"], "sample_rates": [16000], "frame_ms": 20},
                    "capabilities": {
                        "buttons": True,
                        "sensors": True,
                        "camera": False,
                        "offline_queue": False,
                    },
                },
                seq=1,
            )
        )

        # 1. 设备按 16 kHz 打开 voice.session -> 网关协商北向为 24000 Hz PCM16LE，回设备 16000 Hz
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "voice.session",
                {
                    "session_id": "vs-p2-01",
                    "action": "open",
                    "bot_id": "duplex-24k",
                    "codec": "pcm16le",
                    "sample_rate": 16000,
                    "frame_ms": 20,
                },
                seq=2,
            )
        )
        assert len(adapter.opened_sessions) == 1
        assert adapter.opened_sessions[0].sample_rate == 24000
        assert adapter.opened_sessions[0].codec == VoiceCodec.PCM16LE
        assert sent_json[-1]["type"] == "voice.session"
        assert sent_json[-1]["payload"]["action"] == "opened"
        assert sent_json[-1]["payload"]["sample_rate"] == 16000

        # 2. 上行 20ms @ 16kHz (640B) -> 网关单点升采样为 20ms @ 24kHz (960B) 交给北向
        up_16k = _make_sine_pcm16le(16000, 20)
        assert len(up_16k) == 640
        await translator.handle_inbound_binary(
            encode_bbp_audio_frame(
                up_16k,
                codec="pcm16le",
                sample_rate_hz=16000,
                channels=1,
                frame_ms=20,
                seq=1,
                timestamp_ms=20,
            )
        )
        handle = adapter.handles[0]
        assert len(handle._rx_uplink) == 1
        assert len(handle._rx_uplink[0]) == 960  # 16k 640B 精确升采为 24k 960B

        # 3. 下行 80ms @ 24kHz (3840B) -> 降采样为 80ms @ 16kHz (2560B) 按 40ms 切 2 帧
        down_24k = _make_sine_pcm16le(24000, 80)
        assert len(down_24k) == 3840
        await handle.push_downlink_24k(down_24k)
        for _ in range(30):
            if len(sent_bytes) >= 2:
                break
            await asyncio.sleep(0.02)
        assert len(sent_bytes) == 2
        f0 = parse_bbp_audio_frame(sent_bytes[0])
        f1 = parse_bbp_audio_frame(sent_bytes[1])
        assert f0.header.sample_rate_hz == 16000
        assert f1.header.sample_rate_hz == 16000
        assert len(f0.payload) == 1280
        assert len(f1.payload) == 1280
        assert f0.header.frame_ms == 40
        assert f1.header.frame_ms == 40
        assert f1.header.timestamp_ms - f0.header.timestamp_ms == 40

        # 4. 云端 VAD 打断（含带 gen 与无 gen 双通道去重）-> 下行仅发 1 条 voice.session(barge_in)
        sent_json.clear()
        await handle.trigger_upstream_vad_barge_in()
        await asyncio.sleep(0.05)
        barge_msgs = [
            m
            for m in sent_json
            if m.get("type") == "voice.session" and m["payload"].get("action") == "barge_in"
        ]
        assert len(barge_msgs) == 1
        assert barge_msgs[0]["payload"]["session_id"] == "vs-p2-01"
        assert "upstream_vad" in barge_msgs[0]["payload"]["reason"]

        # 4b. 模拟不带 generation_id 的双通道同时触发云端打断，50ms 防抖窗口内依然去重为 1 条
        sent_json.clear()
        bridge_live = translator._active_voice_sessions["vs-p2-01"]
        await translator._handle_upstream_voice_barge_in(
            bridge_live, reason="no_gen_ev", upstream_gen=None
        )
        await translator._handle_upstream_voice_barge_in(
            bridge_live, reason="no_gen_cb", upstream_gen=None
        )
        barge_msgs_nogen = [
            m
            for m in sent_json
            if m.get("type") == "voice.session" and m["payload"].get("action") == "barge_in"
        ]
        assert len(barge_msgs_nogen) == 1

        # 5. 优雅关闭 voice.session
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "voice.session",
                {"session_id": "vs-p2-01", "action": "close"},
                seq=3,
            )
        )
        assert handle.active is False
    finally:
        await core.shutdown()
