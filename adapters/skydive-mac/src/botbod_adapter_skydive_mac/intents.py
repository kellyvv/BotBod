"""入站对话回合到 Skydive 标准动作的轻量意图归一化。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class SkydiveAction(StrEnum):
    """Skydive for Mac 适配器支持的四类核心动作。"""

    START_VOICE = "start_voice"
    STOP_SESSION = "stop_session"
    QUERY_STATUS = "query_status"
    RUN_TASK = "run_task"


@dataclass(frozen=True, slots=True)
class ParsedIntent:
    """意图归一化结果。"""

    action: SkydiveAction
    prompt: str = ""
    quit: bool = False
    reason: str = ""


_EDGE_PUNCT_RE = re.compile(
    r"^[\s。！？!?.,，；;:：~～\"'“”‘’()（）]+|[\s。！？!?.,，；;:：~～\"'“”‘’()（）]+$"
)
_INNER_SEP_RE = re.compile(r"[\s,，、；;]+")

# 明确要求彻底退出 Skydive 应用进程
_QUIT_APP_ZH_RE = re.compile(
    r"(?i)^(?:请|帮我|麻烦|先|立刻|马上)*"
    r"(?:退出skydive(?:应用|程序|客户端|app)"
    r"|完全关闭(?:skydive(?:应用|程序|客户端)?)?"
    r"|彻底关闭(?:skydive(?:应用|程序|客户端)?)?"
    r"|彻底退出(?:skydive(?:应用|程序|客户端)?)?)"
    r"(?:吧|了|一下|啊|呀)*$"
)
_QUIT_APP_EN_RE = re.compile(r"(?i)^(?:please\s+)?(?:quit|close|exit)\s+skydive\s+app$")

_STOP_ZH_RE = re.compile(
    r"(?i)^(?:请|帮我|麻烦|先|赶紧|立刻|马上)*"
    r"(?:关闭|停止|停下|退出|结束|别听了|别点了)"
    r"(?:skydive(?:应用|语音|对话|会话)?|语音(?:对话|会话|模式)?|对话|会话|监听|录音"
    r"|操作|执行|任务|它|吧|了|一下|啊|呀|别听了|别点了|停下|停止|关闭|退出|结束)*$"
)
_STOP_EN_RE = re.compile(
    r"(?i)^(?:please\s+)?(?:stop|quit|close)"
    r"(?:\s+(?:skydive(?:\s+app)?|voice(?:\s+(?:session|mode))?|session|listening|now|it|all))?$"
)

_START_ZH_RE = re.compile(
    r"(?i)^(?:请|帮我|麻烦|来|一起|和我|跟我|陪我)*"
    r"(?:打开|开启|启动|开始语音|聊聊|聊聊天|陪我看屏幕|开始对话)"
    r"(?:skydive(?:语音|对话|会话|应用)?|语音(?:模式|对话|会话|聊天)?"
    r"|对话|会话|聊聊天|聊聊|看屏幕|吧|一下|天|呀|啊)*$"
)
_START_EN_RE = re.compile(
    r"(?i)^(?:please\s+)?"
    r"(?:wake(?:\s+up)?(?:\s+skydive)?"
    r"|start\s+voice(?:\s+(?:mode|session|chat))?"
    r"|open\s+skydive(?:\s+voice)?)$"
)

_STATUS_ZH_RE = re.compile(
    r"(?i)^(?:请|帮我|查一下|查看|看看|问一下)*"
    r"(?:当前|现在|你|skydive的?|skydive)?"
    r"(?:状态|在干嘛|准备好了吗)"
    r"(?:怎么样|如何|吗|呢|呀|了)*$"
)
_STATUS_EN_RE = re.compile(r"(?i)^(?:check\s+)?(?:skydive\s+)?(?:status|health(?:\s+check)?)$")


def _read_optional_str(turn_ctx: Any, field_name: str) -> str | None:
    if isinstance(turn_ctx, Mapping):
        raw = turn_ctx.get(field_name)
    else:
        raw = getattr(turn_ctx, field_name, None)
    if raw is None:
        return None
    return str(raw)


def classify_turn(turn_ctx: Any) -> ParsedIntent:
    """将标准回合上下文归一化为四种 `SkydiveAction` 之一。"""
    raw_text = _read_optional_str(turn_ctx, "text")
    summary = (_read_optional_str(turn_ctx, "user_intent_summary") or "").strip().lower()

    if raw_text is None or not raw_text.strip():
        reason = "session_wake" if "session_wake" in summary else "empty_text"
        return ParsedIntent(action=SkydiveAction.START_VOICE, prompt="", reason=reason)

    original = raw_text.strip()
    cleaned = _EDGE_PUNCT_RE.sub("", original).strip()
    if not cleaned:
        reason = "session_wake" if "session_wake" in summary else "empty_punctuation"
        return ParsedIntent(action=SkydiveAction.START_VOICE, prompt="", reason=reason)

    compact_zh = _INNER_SEP_RE.sub("", cleaned)
    compact_en = re.sub(r"\s+", " ", cleaned)

    if _QUIT_APP_ZH_RE.fullmatch(compact_zh) or _QUIT_APP_EN_RE.fullmatch(compact_en):
        return ParsedIntent(
            action=SkydiveAction.STOP_SESSION,
            prompt="",
            quit=True,
            reason="explicit_quit_app",
        )

    if _STOP_ZH_RE.fullmatch(compact_zh) or _STOP_EN_RE.fullmatch(compact_en):
        return ParsedIntent(
            action=SkydiveAction.STOP_SESSION,
            prompt="",
            quit=False,
            reason="stop_command",
        )

    if _START_ZH_RE.fullmatch(compact_zh) or _START_EN_RE.fullmatch(compact_en):
        return ParsedIntent(
            action=SkydiveAction.START_VOICE,
            prompt="",
            reason="start_voice_command",
        )

    if _STATUS_ZH_RE.fullmatch(compact_zh) or _STATUS_EN_RE.fullmatch(compact_en):
        return ParsedIntent(
            action=SkydiveAction.QUERY_STATUS,
            prompt="",
            reason="query_status_command",
        )

    return ParsedIntent(action=SkydiveAction.RUN_TASK, prompt=original, reason="run_task")
