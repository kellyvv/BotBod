"""语境情绪与手势推断模块（emotion.py）及自动朗读 avatar_cue 集成测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from botbod_hub.config import load_config
from botbod_hub.core.emotion import (
    EMOTION_DEFAULT_GESTURE,
    VALID_EMOTIONS,
    VALID_GESTURES,
    VALID_PACES,
    normalize_avatar_cue,
    normalize_emotion,
    normalize_gesture,
    resolve_speech_cue,
)
from botbod_hub.core.hub_core import HubCore
from botbod_hub.media.models import SynthesizedAudio
from botbod_hub.registry.models import DeviceProtocol, DeviceRegistrationInput


def test_emotion_constants_and_default_gesture_coverage() -> None:
    """校验标准情绪、手势、节奏集合完整性及默认手势全覆盖。"""
    assert VALID_EMOTIONS == (
        "neutral",
        "happy",
        "excited",
        "curious",
        "thinking",
        "shy",
        "surprised",
        "alert",
        "comfort",
    )
    assert VALID_GESTURES == (
        "none",
        "wave",
        "celebrate",
        "curious",
        "stretch",
        "bounce",
        "pet",
        "startle",
        "ponder",
        "blink",
    )
    assert VALID_PACES == ("calm", "normal", "lively")
    assert set(EMOTION_DEFAULT_GESTURE.keys()) == set(VALID_EMOTIONS)
    assert set(EMOTION_DEFAULT_GESTURE.values()).issubset(set(VALID_GESTURES))


@pytest.mark.parametrize(
    ("text", "urgency", "expected_emotions", "expected_gestures", "expected_pace"),
    [
        ("注意风险，数据库连接失败了", "normal", {"alert"}, {"startle"}, "normal"),
        ("系统状态播报", "high", {"alert"}, {"startle"}, "normal"),
        ("电量不足请立即充电", "critical", {"alert"}, {"startle"}, "normal"),
        (
            "恭喜你，发版任务全部完成啦！🎉",
            "normal",
            {"excited", "happy"},
            {"celebrate", "wave"},
            "lively",
        ),
        (
            "太棒了，这个方案终于搞定了！",
            "normal",
            {"excited", "happy"},
            {"celebrate", "wave"},
            "lively",
        ),
        ("哈哈，今天真是太开心了", "normal", {"happy", "excited"}, {"wave", "celebrate"}, "lively"),
        ("你好，欢迎回来，已经连通了", "normal", {"happy"}, {"wave"}, "normal"),
        ("早安，收到啦，我一直在呢", "normal", {"happy"}, {"wave"}, "normal"),
        ("谢谢你的夸奖，有点害羞呢，摸摸头", "normal", {"shy"}, {"pet"}, "calm"),
        ("不客气啦，你真可爱，抱抱", "normal", {"shy"}, {"pet"}, "calm"),
        ("抱歉让你久等了，别担心，先休息一下吧", "normal", {"comfort"}, {"pet"}, "calm"),
        ("辛苦了，没关系的，加油！", "normal", {"comfort"}, {"pet"}, "calm"),
        ("哇，没想到你居然这么快就到了，真的吗", "normal", {"surprised"}, {"startle"}, "normal"),
        ("吓一跳，这结果太意外了", "normal", {"surprised"}, {"startle"}, "normal"),
        ("你需要我帮你查一下明天的日程吗？", "normal", {"curious"}, {"curious"}, "normal"),
        ("为什么这个指标会突然上升呢？真好奇", "normal", {"curious"}, {"curious"}, "normal"),
        (
            "我先帮你查一下日志，梳理三个建议步骤并做个总结",
            "normal",
            {"thinking"},
            {"ponder"},
            "calm",
        ),
        ("正在分析这段架构方案的利弊", "normal", {"thinking"}, {"ponder"}, "calm"),
        ("现在是下午三点整，今天下午有两场例会", "normal", {"neutral"}, {"none"}, "calm"),
        ("你有三封未读邮件，来自财务与产品团队", "normal", {"neutral"}, {"none"}, "calm"),
        ("", "normal", {"neutral"}, {"none"}, "calm"),
    ],
)
def test_infer_chinese_speech_cues(
    text: str,
    urgency: str,
    expected_emotions: set[str],
    expected_gestures: set[str],
    expected_pace: str,
) -> None:
    """全量覆盖中文对话场景语境自动推断。"""
    cue = resolve_speech_cue(text, urgency=urgency)
    assert cue["emotion"] in expected_emotions
    assert cue["gesture"] in expected_gestures
    assert cue["pace"] == expected_pace
    assert cue["source"] == "inferred"
    assert isinstance(cue["intensity"], float)
    assert 0.0 <= cue["intensity"] <= 1.0


@pytest.mark.parametrize(
    ("text", "expected_emotion", "expected_gesture", "expected_pace"),
    [
        ("Warning: disk usage exceeded 95 percent.", "alert", "startle", "normal"),
        ("Congratulations! We did it, all tests passed!", "excited", "celebrate", "lively"),
        ("Haha, I am so happy to hear that.", "happy", "wave", "lively"),
        ("Hello! Welcome back to your desk.", "happy", "wave", "normal"),
        ("Thank you, that is so sweet of you!", "shy", "pet", "calm"),
        ("Sorry about the delay, no worries, take a break.", "comfort", "pet", "calm"),
        ("Wow, that is completely unexpected!", "surprised", "startle", "normal"),
        ("Would you like me to check the calendar?", "curious", "curious", "normal"),
        ("Let me analyze the logs and summarize the next steps.", "thinking", "ponder", "calm"),
        ("This report shows high throughput for Tuesday.", "neutral", "none", "calm"),
    ],
)
def test_infer_english_speech_cues_and_word_boundary_safety(
    text: str,
    expected_emotion: str,
    expected_gesture: str,
    expected_pace: str,
) -> None:
    """覆盖英文对话语境推断，并验证 this/high 不会误命中 hi 问候词。"""
    cue = resolve_speech_cue(text)
    assert cue["emotion"] == expected_emotion
    assert cue["gesture"] == expected_gesture
    assert cue["pace"] == expected_pace
    assert cue["source"] == "inferred"
    assert 0.0 <= cue["intensity"] <= 1.0


def test_explicit_emotion_gesture_override_and_default_gesture_backfill() -> None:
    """验证显式参数优先、仅传 emotion 时自动补齐默认 gesture，以及仅传 gesture 混合生效。"""
    # 1. 遍历所有标准情绪，未传 gesture 时严格补齐默认手势
    for emotion_name, default_gesture in EMOTION_DEFAULT_GESTURE.items():
        cue = resolve_speech_cue("普通日程播报", emotion=emotion_name)
        assert cue["emotion"] == emotion_name
        assert cue["gesture"] == default_gesture
        assert cue["source"] == "explicit"
        assert cue["pace"] in VALID_PACES
        assert 0.0 <= cue["intensity"] <= 1.0

    # 2. 显式 emotion + gesture 覆盖文本自动推断（即便文本含告警词也尊重显式指定）
    cue_override = resolve_speech_cue(
        "警告！出错啦！",
        emotion="happy",
        gesture="bounce",
    )
    assert cue_override["emotion"] == "happy"
    assert cue_override["gesture"] == "bounce"
    assert cue_override["source"] == "explicit"

    # 3. 仅显式传入 gesture 时，emotion 走文本推断，gesture 保留显式值
    cue_gesture_only = resolve_speech_cue(
        "恭喜完成啦！",
        emotion="auto",
        gesture="blink",
    )
    assert cue_gesture_only["emotion"] == "excited"
    assert cue_gesture_only["gesture"] == "blink"
    assert cue_gesture_only["source"] == "explicit"


def test_aliases_auto_and_unknown_fallback() -> None:
    """覆盖常见中英文别名归一、auto/空值与未知参数安全回退。"""
    emotion_alias_cases = {
        "cheerful": "happy",
        "JOY": "happy",
        "warn": "alert",
        "urgent": "alert",
        "warning": "alert",
        "warm": "comfort",
        "gentle": "comfort",
        "care": "comfort",
        "confused": "curious",
        "question": "curious",
        "amazed": "surprised",
        "wow": "surprised",
        "bashful": "shy",
        "blush": "shy",
        "开心": "happy",
        "害羞": "shy",
        "安慰": "comfort",
        "警惕": "alert",
    }
    for alias, canonical in emotion_alias_cases.items():
        assert normalize_emotion(alias) == canonical
        cue = resolve_speech_cue("普通播报", emotion=alias)
        assert cue["emotion"] == canonical
        assert cue["gesture"] == EMOTION_DEFAULT_GESTURE[canonical]
        assert cue["source"] == "explicit"

    assert normalize_gesture("head-tilt") == "curious"
    assert normalize_gesture("挥手") == "wave"
    assert normalize_gesture("抱抱") == "pet"
    assert normalize_gesture("auto") is None
    assert normalize_emotion("auto") is None
    assert normalize_emotion("   ") is None
    assert normalize_emotion("unrecognized_mood") is None

    # 未知情绪与空值回退自动推断，绝不抛异常
    cue_fallback = resolve_speech_cue("早安，欢迎回来", emotion="unrecognized_mood", gesture="   ")
    assert cue_fallback["emotion"] == "happy"
    assert cue_fallback["gesture"] == "wave"
    assert cue_fallback["source"] == "inferred"


def test_normalize_avatar_cue_sanitization() -> None:
    """验证外部 avatar_cue 清洗与兜底推断。"""
    cleaned = normalize_avatar_cue(
        {
            "emotion": "JOY",
            "gesture": "head_tilt",
            "intensity": 2.5,
            "pace": "invalid_pace",
            "source": "explicit",
        }
    )
    assert cleaned == {
        "emotion": "happy",
        "gesture": "curious",
        "intensity": 1.0,
        "pace": "normal",
        "source": "explicit",
    }

    fallback = normalize_avatar_cue(None, fallback_text="太棒了，成功了！")
    assert fallback is not None
    assert fallback["emotion"] == "excited"
    assert fallback["gesture"] == "celebrate"
    assert fallback["source"] == "inferred"

    assert normalize_avatar_cue(None, fallback_text="   ") is None


@pytest.mark.asyncio
async def test_hub_core_auto_tts_and_mcp_speak_attach_avatar_cue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 HubCore 的自动朗读路径（gemini-direct 等）与 mcp_speak 均附带规范 avatar_cue。"""
    cfg = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "hub.sqlite3",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": tmp_path / "plugins",
            "media_stub_mode": "deterministic",
        },
    )
    core = HubCore(cfg)
    await core.startup()
    try:
        node_id = "node-emotion-01"
        await core.register_device(
            DeviceRegistrationInput(
                node_id=node_id,
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32",
                device_family="esp32s3",
                model_id="esp32s3-round-lcd",
                display_name="情绪测试圆屏",
                firmware_version="1.0.0",
            )
        )
        sub = core.subscribe_events(node_id=node_id, event_types=("tts_audio",))

        # 1. mcp_speak 显式传入别名 emotion="warm"（缺省 gesture 自动补齐 pet）
        res = await core.mcp_speak(
            node_id=node_id,
            bot_id="openai-dots",
            text="别担心，慢慢来就好",
            emotion="warm",
        )
        assert res["emotion"] == "comfort"
        assert res["gesture"] == "pet"
        assert res["avatar_cue"]["source"] == "explicit"

        ev1 = await asyncio.wait_for(sub.get(), timeout=1.0)
        assert ev1.payload["avatar_cue"]["emotion"] == "comfort"
        assert ev1.payload["avatar_cue"]["gesture"] == "pet"
        assert ev1.payload["avatar_cue"]["source"] == "explicit"

        # 2. 自动朗读路径 _synthesize_and_publish_auto_tts（模拟 gemini-direct 文本自动合成）
        async def _fake_synth(text: str, *_args: Any, **_kwargs: Any) -> SynthesizedAudio:
            encoded = text.encode("utf-8")
            return SynthesizedAudio(
                audio_bytes=b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32,
                mime_type="audio/wav",
                codec="wav",
                sample_rate_hz=16000,
                duration_ms=200,
                engine_id="edge-tts-test",
                text_sha256="a" * 64,
                sanitized_text=text,
                sanitized_text_bytes=len(encoded),
            )

        monkeypatch.setattr(core.media, "synthesize", _fake_synth)
        await core._synthesize_and_publish_auto_tts(
            text="恭喜你，构建全部成功了！🎉",
            node_id=node_id,
            bot_id="gemini-direct",
            session_id="sess-gemini-1",
            turn_id="turn-1",
            task_id="task-1",
            final=True,
            source="auto_bot_reply",
        )
        ev2 = await asyncio.wait_for(sub.get(), timeout=1.0)
        assert ev2.payload["avatar_cue"]["emotion"] == "excited"
        assert ev2.payload["avatar_cue"]["gesture"] == "celebrate"
        assert ev2.payload["avatar_cue"]["pace"] == "lively"
        assert ev2.payload["avatar_cue"]["source"] == "inferred"
        assert ev2.payload["engine_id"] == "edge-tts-test"
        sub.close()
    finally:
        await core.shutdown()
