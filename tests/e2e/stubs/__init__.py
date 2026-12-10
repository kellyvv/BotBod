"""BotBod 端到端测试桩导出包（纯离线黑盒仿真）。"""

from tests.e2e.stubs.cloud_simulators import (
    CloudSimulatorCluster,
    CozeStreamSimulator,
    FeishuDingtalkSimulator,
    GrokFaultConfig,
    GrokWebhookSimulator,
    LocalCompanionSocketSimulator,
    SlackDotsSimulator,
)
from tests.e2e.stubs.media_stubs import (
    DEFAULT_FREQ_PHRASE_MAP,
    MAX_TTS_TEXT_BYTES,
    MAX_VOICE_BYTES,
    PHRASE_FREQ_PRESETS,
    DeterministicMediaStubServer,
    detect_dominant_freq_pcm16,
    pcm16_to_wav,
    sanitize_tts_text,
    synthesize_minimal_mp3_frame,
    synthesize_pcm16,
    synthesize_silence_pcm16,
    synthesize_wav_for_phrase,
)

__all__ = [
    "CloudSimulatorCluster",
    "CozeStreamSimulator",
    "DEFAULT_FREQ_PHRASE_MAP",
    "DeterministicMediaStubServer",
    "FeishuDingtalkSimulator",
    "GrokFaultConfig",
    "GrokWebhookSimulator",
    "LocalCompanionSocketSimulator",
    "MAX_TTS_TEXT_BYTES",
    "MAX_VOICE_BYTES",
    "PHRASE_FREQ_PRESETS",
    "SlackDotsSimulator",
    "detect_dominant_freq_pcm16",
    "pcm16_to_wav",
    "sanitize_tts_text",
    "synthesize_minimal_mp3_frame",
    "synthesize_pcm16",
    "synthesize_silence_pcm16",
    "synthesize_wav_for_phrase",
]
