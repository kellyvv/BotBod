"""语音播报语境情绪与形象手势推断模块（纯标准库、零外部依赖）。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

# 标准情绪集合
VALID_EMOTIONS: tuple[str, ...] = (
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

# 标准手势集合
VALID_GESTURES: tuple[str, ...] = (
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

# 播报节奏档位
VALID_PACES: tuple[str, ...] = ("calm", "normal", "lively")

_VALID_EMOTION_SET: frozenset[str] = frozenset(VALID_EMOTIONS)
_VALID_GESTURE_SET: frozenset[str] = frozenset(VALID_GESTURES)
_VALID_PACE_SET: frozenset[str] = frozenset(VALID_PACES)

# 显式指定情绪但缺省手势时的默认搭配表
EMOTION_DEFAULT_GESTURE: dict[str, str] = {
    "neutral": "none",
    "happy": "wave",
    "excited": "celebrate",
    "curious": "curious",
    "thinking": "ponder",
    "shy": "pet",
    "comfort": "pet",
    "surprised": "startle",
    "alert": "startle",
}

# 各情绪对应的默认节奏档位与表现强度
_EMOTION_DEFAULT_PACE: dict[str, str] = {
    "neutral": "calm",
    "happy": "normal",
    "excited": "lively",
    "curious": "normal",
    "thinking": "calm",
    "shy": "calm",
    "surprised": "normal",
    "alert": "normal",
    "comfort": "calm",
}

_EMOTION_DEFAULT_INTENSITY: dict[str, float] = {
    "neutral": 0.35,
    "happy": 0.72,
    "excited": 0.92,
    "curious": 0.68,
    "thinking": 0.56,
    "shy": 0.70,
    "surprised": 0.84,
    "alert": 0.88,
    "comfort": 0.64,
}

# 明确表示走自动推断的占位词
_AUTO_TOKENS: frozenset[str] = frozenset({"", "auto", "default", "automatic", "自动", "默认"})

# 常见中英文情绪别名归一化映射
_EMOTION_ALIASES: dict[str, str] = {
    # neutral
    "neutral": "neutral",
    "calm": "neutral",
    "plain": "neutral",
    "normal": "neutral",
    "flat": "neutral",
    "informative": "neutral",
    "平静": "neutral",
    "中性": "neutral",
    "普通": "neutral",
    "淡定": "neutral",
    # happy
    "happy": "happy",
    "cheerful": "happy",
    "joy": "happy",
    "joyful": "happy",
    "glad": "happy",
    "smile": "happy",
    "smiling": "happy",
    "friendly": "happy",
    "pleasant": "happy",
    "delighted": "happy",
    "upbeat": "happy",
    "开心": "happy",
    "高兴": "happy",
    "愉快": "happy",
    "喜悦": "happy",
    "友好": "happy",
    "微笑": "happy",
    # excited
    "excited": "excited",
    "thrilled": "excited",
    "celebrate": "excited",
    "celebrating": "excited",
    "celebratory": "excited",
    "hype": "excited",
    "enthusiastic": "excited",
    "ecstatic": "excited",
    "overjoyed": "excited",
    "cheer": "excited",
    "cheers": "excited",
    "cheering": "excited",
    "bravo": "excited",
    "hurray": "excited",
    "yay": "excited",
    "woot": "excited",
    "兴奋": "excited",
    "激动": "excited",
    "庆祝": "excited",
    "欢呼": "excited",
    "振奋": "excited",
    # curious
    "curious": "curious",
    "confused": "curious",
    "question": "curious",
    "questioning": "curious",
    "inquisitive": "curious",
    "wondering": "curious",
    "interested": "curious",
    "puzzled": "curious",
    "好奇": "curious",
    "疑惑": "curious",
    "疑问": "curious",
    "困惑": "curious",
    # thinking
    "thinking": "thinking",
    "think": "thinking",
    "thoughtful": "thinking",
    "ponder": "thinking",
    "pondering": "thinking",
    "analytical": "thinking",
    "focus": "thinking",
    "focused": "thinking",
    "serious": "thinking",
    "contemplative": "thinking",
    "nod": "thinking",
    "nodding": "thinking",
    "思考": "thinking",
    "思索": "thinking",
    "分析": "thinking",
    "沉思": "thinking",
    "专注": "thinking",
    # shy
    "shy": "shy",
    "bashful": "shy",
    "blush": "shy",
    "blushing": "shy",
    "embarrassed": "shy",
    "cute": "shy",
    "affectionate": "shy",
    "sweet": "shy",
    "害羞": "shy",
    "腼腆": "shy",
    "脸红": "shy",
    "撒娇": "shy",
    "亲昵": "shy",
    # surprised
    "surprised": "surprised",
    "surprise": "surprised",
    "amazed": "surprised",
    "amazing": "surprised",
    "wow": "surprised",
    "shocked": "surprised",
    "astonished": "surprised",
    "startled": "surprised",
    "unexpected": "surprised",
    "惊讶": "surprised",
    "吃惊": "surprised",
    "惊喜": "surprised",
    "意外": "surprised",
    # alert
    "alert": "alert",
    "warn": "alert",
    "warning": "alert",
    "urgent": "alert",
    "critical": "alert",
    "alarm": "alert",
    "caution": "alert",
    "danger": "alert",
    "error": "alert",
    "emergency": "alert",
    "警惕": "alert",
    "警告": "alert",
    "告警": "alert",
    "紧急": "alert",
    "警觉": "alert",
    # comfort
    "comfort": "comfort",
    "comforting": "comfort",
    "warm": "comfort",
    "gentle": "comfort",
    "care": "comfort",
    "caring": "comfort",
    "soothing": "comfort",
    "empathetic": "comfort",
    "reassuring": "comfort",
    "sorry": "comfort",
    "apologetic": "comfort",
    "kind": "comfort",
    "sleepy": "comfort",
    "tired": "comfort",
    "drowsy": "comfort",
    "exhausted": "comfort",
    "sad": "comfort",
    "upset": "comfort",
    "down": "comfort",
    "lonely": "comfort",
    "melancholy": "comfort",
    "crying": "comfort",
    "disappointed": "comfort",
    "安慰": "comfort",
    "安抚": "comfort",
    "温柔": "comfort",
    "温暖": "comfort",
    "关心": "comfort",
    "体贴": "comfort",
    "抱歉": "comfort",
    "困": "comfort",
    "困了": "comfort",
    "疲倦": "comfort",
    "难过": "comfort",
    "伤心": "comfort",
    "委屈": "comfort",
}

# 常见中英文手势别名归一化映射
_GESTURE_ALIASES: dict[str, str] = {
    "none": "none",
    "idle": "none",
    "still": "none",
    "无": "none",
    "静止": "none",
    "wave": "wave",
    "waving": "wave",
    "wave_hand": "wave",
    "greet": "wave",
    "greeting": "wave",
    "hi": "wave",
    "hello": "wave",
    "挥手": "wave",
    "招手": "wave",
    "打招呼": "wave",
    "celebrate": "celebrate",
    "celebrating": "celebrate",
    "cheer": "celebrate",
    "cheering": "celebrate",
    "cheers": "celebrate",
    "party": "celebrate",
    "yay": "celebrate",
    "庆祝": "celebrate",
    "欢呼": "celebrate",
    "curious": "curious",
    "tilt": "curious",
    "head_tilt": "curious",
    "head-tilt": "curious",
    "歪头": "curious",
    "好奇": "curious",
    "stretch": "stretch",
    "stretching": "stretch",
    "yawn": "stretch",
    "yawning": "stretch",
    "sleepy": "stretch",
    "tired": "stretch",
    "nap": "stretch",
    "relax": "stretch",
    "伸懒腰": "stretch",
    "舒展": "stretch",
    "bounce": "bounce",
    "bouncing": "bounce",
    "hop": "bounce",
    "jump": "bounce",
    "跳一跳": "bounce",
    "蹦跶": "bounce",
    "弹跳": "bounce",
    "pet": "pet",
    "cuddle": "pet",
    "hug": "pet",
    "pat": "pet",
    "nuzzle": "pet",
    "摸摸": "pet",
    "抱抱": "pet",
    "贴贴": "pet",
    "抚摸": "pet",
    "startle": "startle",
    "startled": "startle",
    "jump_back": "startle",
    "shock": "startle",
    "alarm": "startle",
    "一惊": "startle",
    "吓一跳": "startle",
    "警觉": "startle",
    "ponder": "ponder",
    "pondering": "ponder",
    "think": "ponder",
    "thinking": "ponder",
    "nod": "ponder",
    "nodding": "ponder",
    "思索": "ponder",
    "思考": "ponder",
    "点头": "ponder",
    "blink": "blink",
    "blinking": "blink",
    "wink": "blink",
    "眨眼": "blink",
}

# --- 语境自动推断规则表（中文子串 + 英文词边界正则，零外部依赖） ---

_ALERT_ZH: tuple[str, ...] = (
    "紧急",
    "警告",
    "告警",
    "出错",
    "失败",
    "报错",
    "异常",
    "故障",
    "崩溃",
    "危险",
    "注意风险",
    "高风险",
    "风险提示",
    "警报",
    "断电",
    "无法连接",
    "超时失败",
    "请立即",
)
_ALERT_EN_RE = re.compile(
    r"\b(?:urgent|warning|warn|alert|error|failed|failure|critical|danger|dangerous|"
    r"caution|risk|emergency|watch out|be careful|crash|crashed|disconnected|offline|"
    r"timeout|timed out|low battery|battery low|overheating|high risk)\b",
    re.IGNORECASE,
)

_EXCITED_ZH: tuple[str, ...] = (
    "恭喜",
    "太棒了",
    "成功了",
    "好消息",
    "庆祝",
    "完成啦",
    "搞定",
    "太好了",
    "万岁",
    "赢了",
    "中奖",
    "发版成功",
    "🎉",
    "🥳",
    "🎊",
)
_EXCITED_EN_RE = re.compile(
    r"\b(?:congratulations|congrats|awesome|hooray|hurray|woohoo|woot|bravo|we did it|"
    r"you did it|nailed it|celebrate|celebrating|excited|thrilled|ecstatic|amazing news|"
    r"great news|fantastic|all done|well done|great job|good job|nice work|mission accomplished|"
    r"party time|cheer(?:\s+for|\s+on|s|ing)?(?!\s+up))\b",
    re.IGNORECASE,
)

_HAPPY_ZH: tuple[str, ...] = (
    "开心",
    "哈哈",
    "嘿嘿",
    "嘻嘻",
    "真棒",
    "真不错",
    "高兴",
    "愉快",
    "快乐",
    "好耶",
    "😄",
    "😊",
    "😁",
)
_HAPPY_EN_RE = re.compile(
    r"\b(?:happy|haha|hehe|yay|wonderful|glad to hear|glad|delighted|joyful|cheerful|"
    r"smiling|smile|lovely|sounds great|feeling good|good mood|have a great day|"
    r"have a nice day|wave|waving)\b",
    re.IGNORECASE,
)

_SHY_ZH: tuple[str, ...] = (
    "谢谢",
    "多谢",
    "感谢",
    "不客气",
    "夸奖",
    "过奖",
    "可爱",
    "喜欢",
    "爱你",
    "抱抱",
    "害羞",
    "摸摸",
    "贴贴",
    "脸红",
    "真甜",
    "比心",
    "😳",
    "🥰",
    "❤️",
)
_SHY_EN_RE = re.compile(
    r"\b(?:thank you|thanks|thanks a lot|thank you so much|you're welcome|you are welcome|"
    r"cute|adorable|love you|hug|cuddle|blush|blushing|shy|bashful|embarrassed|"
    r"flattered|sweet of you|too kind|appreciate it|aww)\b",
    re.IGNORECASE,
)

_SLEEPY_ZH: tuple[str, ...] = (
    "好困",
    "困了",
    "犯困",
    "打哈欠",
    "想睡觉",
    "该睡了",
    "伸懒腰",
    "😴",
    "🥱",
)
_SLEEPY_EN_RE = re.compile(
    r"\b(?:sleepy|drowsy|yawn|yawning|feeling tired|so tired|need sleep|time for bed|"
    r"bedtime|take a nap|nap time|go to sleep|exhausted)\b",
    re.IGNORECASE,
)

_COMFORT_ZH: tuple[str, ...] = (
    "抱歉",
    "对不起",
    "不好意思",
    "没关系",
    "别担心",
    "不要担心",
    "辛苦了",
    "休息一下",
    "早点休息",
    "安慰",
    "加油",
    "慢慢来",
    "保重",
    "别难过",
    "没事的",
    "我陪你",
    "陪着你",
    "难过",
    "伤心",
)
_COMFORT_EN_RE = re.compile(
    r"\b(?:sorry|apologize|apologies|no worries|don't worry|do not worry|"
    r"it's okay|it is okay|it'll be okay|it will be okay|take a rest|take a break|"
    r"cheer up|hang in there|comfort|you've got this|take care|sad|upset|feeling down|"
    r"lonely|miss you|don't be sad|rough day|tough day|feel better|here for you|i'm with you)\b",
    re.IGNORECASE,
)

_SURPRISED_ZH: tuple[str, ...] = (
    "哇",
    "居然",
    "竟然",
    "没想到",
    "真的吗",
    "吓一跳",
    "吓我一跳",
    "意外",
    "天哪",
    "天呐",
    "好家伙",
    "不可思议",
    "难以置信",
    "😮",
    "😲",
    "🤯",
)
_SURPRISED_EN_RE = re.compile(
    r"\b(?:wow|whoa|oh my|omg|no way|no kidding|unexpected|surprising|surprised|"
    r"unbelievable|incredible|amazed|astonishing|shocked|shocking|can't believe|"
    r"cannot believe|mind blown|didn't expect|did not expect)\b|\breally\s*\?",
    re.IGNORECASE,
)

_GREETING_ZH: tuple[str, ...] = (
    "你好",
    "您好",
    "早安",
    "早上好",
    "上午好",
    "中午好",
    "下午好",
    "晚上好",
    "晚安",
    "嗨",
    "在呢",
    "连通了",
    "连接成功",
    "收到啦",
    "收到咯",
    "欢迎回来",
    "哈喽",
    "哈啰",
    "拜拜",
    "再见",
    "👋",
)
_GREETING_EN_RE = re.compile(
    r"\b(?:hello|hi|hey|good morning|good afternoon|good evening|good night|"
    r"welcome back|nice to meet|see you|bye|greetings|connected)\b",
    re.IGNORECASE,
)

_CURIOUS_ZH: tuple[str, ...] = (
    "吗？",
    "吗?",
    "呢？",
    "呢?",
    "为什么",
    "为何",
    "怎么会",
    "要不要",
    "需要我",
    "想不想",
    "是不是",
    "能不能",
    "可以吗",
    "好奇",
    "猜测",
    "猜猜",
    "发现",
    "咦",
    "🤔",
)
_CURIOUS_EN_RE = re.compile(
    r"\b(?:why|what if|curious|wonder|wondering|guess|would you like|"
    r"do you want|need me to|should i|discovered|interesting|intriguing|"
    r"puzzled|confused|tell me more|any idea)\b",
    re.IGNORECASE,
)

_THINKING_ZH: tuple[str, ...] = (
    "分析",
    "查一下",
    "查询一下",
    "思考",
    "想想",
    "梳理",
    "建议",
    "步骤",
    "总结",
    "方案",
    "对比",
    "评估",
    "排查",
    "研判",
    "考虑",
    "推理",
    "结论",
)
_THINKING_EN_RE = re.compile(
    r"\b(?:analyze|analysis|let me check|checking|think|thinking|ponder|"
    r"consider|suggest|suggestion|recommend|step by step|steps|summary|"
    r"summarize|compare|evaluate|nod|nodding|hmm|let me figure|working on it|"
    r"looking into|makes sense|let's see|good point)\b",
    re.IGNORECASE,
)


def _clean_token(raw: str | None) -> str:
    if not isinstance(raw, str):
        return ""
    return raw.strip().lower().replace(" ", "_")


def normalize_emotion(raw: str | None) -> str | None:
    """将输入情绪名或中英文常见别名归一化为标准情绪；空值、auto 或未知值返回 None。"""
    token = _clean_token(raw)
    if token in _AUTO_TOKENS:
        return None
    if token in _VALID_EMOTION_SET:
        return token
    mapped = _EMOTION_ALIASES.get(token)
    if mapped is not None:
        return mapped
    compact = token.replace("-", "_")
    return _EMOTION_ALIASES.get(compact)


def normalize_gesture(raw: str | None) -> str | None:
    """将输入手势名或中英文常见别名归一化为标准手势；空值、auto 或未知值返回 None。"""
    token = _clean_token(raw)
    if token in _AUTO_TOKENS:
        return None
    if token in _VALID_GESTURE_SET:
        return token
    mapped = _GESTURE_ALIASES.get(token)
    if mapped is not None:
        return mapped
    compact = token.replace("-", "_")
    return _GESTURE_ALIASES.get(compact)


def _contains_any(text: str, keywords: tuple[str, ...]) -> bool:
    return any(kw in text for kw in keywords)


def _clamp_intensity(value: float) -> float:
    bounded = max(0.0, min(1.0, float(value)))
    return round(bounded, 2)


def _infer_cue_from_text(
    text: str,
    *,
    urgency: str = "normal",
) -> tuple[str, str, float, str]:
    """基于文本关键词与紧急度极速推断 (emotion, gesture, intensity, pace)。"""
    clean_text = (text or "").strip()
    norm_urgency = (urgency or "normal").strip().lower()

    # 1. 高紧急度或明确告警/出错语境优先触发警觉
    if norm_urgency in {"high", "critical"}:
        return ("alert", "startle", 0.95, "normal")
    if clean_text and (
        _contains_any(clean_text, _ALERT_ZH) or bool(_ALERT_EN_RE.search(clean_text))
    ):
        return ("alert", "startle", 0.86, "normal")

    if not clean_text:
        return ("neutral", "none", 0.35, "calm")

    # 2. 欢庆与开心语境
    if _contains_any(clean_text, _EXCITED_ZH) or bool(_EXCITED_EN_RE.search(clean_text)):
        return ("excited", "celebrate", 0.92, "lively")
    if _contains_any(clean_text, _HAPPY_ZH) or bool(_HAPPY_EN_RE.search(clean_text)):
        return ("happy", "wave", 0.78, "lively")

    # 3. 亲昵/害羞语境
    if _contains_any(clean_text, _SHY_ZH) or bool(_SHY_EN_RE.search(clean_text)):
        return ("shy", "pet", 0.72, "calm")

    # 3.5 困倦/舒展语境（驱动温柔伸懒腰动作）
    if _contains_any(clean_text, _SLEEPY_ZH) or bool(_SLEEPY_EN_RE.search(clean_text)):
        return ("comfort", "stretch", 0.62, "calm")

    # 4. 安抚/共情/低落语境
    if _contains_any(clean_text, _COMFORT_ZH) or bool(_COMFORT_EN_RE.search(clean_text)):
        return ("comfort", "pet", 0.66, "calm")

    # 5. 惊讶语境
    if _contains_any(clean_text, _SURPRISED_ZH) or bool(_SURPRISED_EN_RE.search(clean_text)):
        return ("surprised", "startle", 0.84, "normal")

    # 6. 问候语境
    if _contains_any(clean_text, _GREETING_ZH) or bool(_GREETING_EN_RE.search(clean_text)):
        return ("happy", "wave", 0.72, "normal")

    # 7. 疑问与好奇语境
    if (
        "？" in clean_text
        or "?" in clean_text
        or _contains_any(clean_text, _CURIOUS_ZH)
        or bool(_CURIOUS_EN_RE.search(clean_text))
    ):
        return ("curious", "curious", 0.68, "normal")

    # 8. 思索与分析语境
    if _contains_any(clean_text, _THINKING_ZH) or bool(_THINKING_EN_RE.search(clean_text)):
        return ("thinking", "ponder", 0.58, "calm")

    # 9. 默认日常客观播报
    return ("neutral", "none", 0.35, "calm")


def resolve_speech_cue(
    text: str,
    *,
    emotion: str | None = None,
    gesture: str | None = None,
    urgency: str = "normal",
) -> dict[str, Any]:
    """解析语音播报对应的情绪、手势、表现强度与播报节奏。

    当调用方显式提供有效 emotion 或 gesture（含常见中英文别名）时优先采纳，
    并在仅提供 emotion 时自动补齐默认手势；留空或传入 auto 时依据文本与紧急度极速推断。
    """
    explicit_emotion = normalize_emotion(emotion)
    explicit_gesture = normalize_gesture(gesture)
    norm_urgency = (urgency or "normal").strip().lower()

    if explicit_emotion is not None:
        resolved_emotion = explicit_emotion
        resolved_gesture = (
            explicit_gesture
            if explicit_gesture is not None
            else EMOTION_DEFAULT_GESTURE[resolved_emotion]
        )
        resolved_pace = _EMOTION_DEFAULT_PACE[resolved_emotion]
        base_intensity = _EMOTION_DEFAULT_INTENSITY[resolved_emotion]
        if resolved_emotion == "alert" and norm_urgency in {"high", "critical"}:
            base_intensity = 0.95
        return {
            "emotion": resolved_emotion,
            "gesture": resolved_gesture,
            "intensity": _clamp_intensity(base_intensity),
            "pace": resolved_pace,
            "source": "explicit",
        }

    inferred_emotion, inferred_gesture, inferred_intensity, inferred_pace = _infer_cue_from_text(
        text,
        urgency=urgency,
    )
    if explicit_gesture is not None:
        return {
            "emotion": inferred_emotion,
            "gesture": explicit_gesture,
            "intensity": _clamp_intensity(max(inferred_intensity, 0.55)),
            "pace": inferred_pace,
            "source": "explicit",
        }

    return {
        "emotion": inferred_emotion,
        "gesture": inferred_gesture,
        "intensity": _clamp_intensity(inferred_intensity),
        "pace": inferred_pace,
        "source": "inferred",
    }


def normalize_avatar_cue(
    raw_cue: Mapping[str, Any] | None,
    *,
    fallback_text: str = "",
    urgency: str = "normal",
) -> dict[str, Any] | None:
    """校验并规整外部传入的 avatar_cue 载荷，确保字段严格落入协议集合内。"""
    if isinstance(raw_cue, Mapping):
        raw_emotion = raw_cue.get("emotion")
        raw_gesture = raw_cue.get("gesture")
        norm_emotion = normalize_emotion(str(raw_emotion)) if raw_emotion is not None else None
        norm_gesture = normalize_gesture(str(raw_gesture)) if raw_gesture is not None else None
        if norm_emotion is not None:
            resolved_gesture = (
                norm_gesture
                if norm_gesture is not None
                else EMOTION_DEFAULT_GESTURE[norm_emotion]
            )
            raw_intensity = raw_cue.get("intensity")
            if isinstance(raw_intensity, (int, float)) and not isinstance(raw_intensity, bool):
                intensity = _clamp_intensity(float(raw_intensity))
            else:
                intensity = _clamp_intensity(_EMOTION_DEFAULT_INTENSITY[norm_emotion])

            raw_pace = str(raw_cue.get("pace") or "").strip().lower()
            pace = raw_pace if raw_pace in _VALID_PACE_SET else _EMOTION_DEFAULT_PACE[norm_emotion]

            raw_source = str(raw_cue.get("source") or "").strip().lower()
            source = raw_source if raw_source in {"explicit", "inferred"} else "explicit"
            return {
                "emotion": norm_emotion,
                "gesture": resolved_gesture,
                "intensity": intensity,
                "pace": pace,
                "source": source,
            }

    clean_fallback = (fallback_text or "").strip()
    if clean_fallback:
        return resolve_speech_cue(clean_fallback, urgency=urgency)
    return None


__all__ = [
    "EMOTION_DEFAULT_GESTURE",
    "VALID_EMOTIONS",
    "VALID_GESTURES",
    "VALID_PACES",
    "normalize_avatar_cue",
    "normalize_emotion",
    "normalize_gesture",
    "resolve_speech_cue",
]
