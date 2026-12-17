"""BotBod 第四阶段确定性规则引擎与四句用户控制指令语义边界识别。

严格限定首批三类触发器（build_finished / timer_finished / device_online），
拒绝任何任意代码或脚本执行；提供自然语言到结构化规则草稿的确定性编译、
三分支离线预演（白天成功 / 白天失败 / 夜间静默）、同一 SQLite 事务内幂等触发去重、
编辑升版不追溯旧事件、物理删除后重启绝不复活，以及四句控制指令精准分类。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from botbod_hub.core.errors import CoreError, CoreErrorCode, sanitize_core_text, sanitize_core_value
from botbod_hub.core.identity import (
    DEFAULT_COMPANION_ID,
    DEFAULT_OWNER_ID,
    CompanionIdentityManager,
)
from botbod_hub.storage.sqlite import UnifiedStorage

# 首批严格限定的三类确定性触发器
ALLOWED_TRIGGERS: tuple[str, ...] = (
    "build_finished",
    "timer_finished",
    "device_online",
)

# 严格限定的安全动作模式白名单
ALLOWED_BRANCH_MODES: tuple[str, ...] = (
    "display_only",
    "speak_and_display",
    "silent_badge",
    "suppress",
    "notify_light",
)

# 明确禁止的脚本/代码执行键名，防范规则载荷夹带任意代码
_FORBIDDEN_SCRIPT_KEYS: frozenset[str] = frozenset(
    {
        "script",
        "code",
        "exec",
        "eval",
        "shell",
        "bash",
        "cmd",
        "command",
        "python",
        "javascript",
        "run_command",
        "subprocess",
        "webhook_script",
    }
)

# 自然语言与表达式中禁止的任意代码执行意图特征
_FORBIDDEN_SCRIPT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(执行|运行|跑一下|调用)\s*(任意)?(脚本|代码|命令|shell|bash|python|指令)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(exec|eval|subprocess|os\.system|bash\s+-c|sh\s+-c|rm\s+-rf|curl\s+.+\|\s*sh)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\brun\s+(a\s+)?(script|shell|bash|python|arbitrary\s+code)\b", re.IGNORECASE),
)

_DEFAULT_QUIET_START_HOUR = 22
_DEFAULT_QUIET_END_HOUR = 7


def _now_ms() -> int:
    return int(time.time() * 1000)


class RuleStatus(StrEnum):
    """确定性规则生命周期状态。"""

    DRAFT = "draft"
    ACTIVE = "active"
    PAUSED = "paused"
    EXPIRED = "expired"


class ControlIntentKind(StrEnum):
    """用户四句核心控制指令语义边界分类。"""

    STOP_PLAYOUT = "stop_playout"
    CANCEL_JOB = "cancel_job"
    PAUSE_RULE = "pause_rule"
    FORGET_MEMORY = "forget_memory"
    UNKNOWN = "unknown"


def _normalize_str_tuple(values: Sequence[str] | None, *, max_chars: int = 128) -> tuple[str, ...]:
    if not values:
        return ()
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in values:
        item = sanitize_core_text(str(raw), max_chars=max_chars, strip_whitespace=True)
        if item and item not in seen:
            seen.add(item)
            cleaned.append(item)
    return tuple(cleaned)


def _assert_no_arbitrary_code(value: Any, *, context: str) -> None:
    """递归校验自然语言或结构化字典中不包含任何脚本/代码执行字段与意图。"""
    if isinstance(value, str):
        for pat in _FORBIDDEN_SCRIPT_PATTERNS:
            if pat.search(value):
                raise CoreError(
                    CoreErrorCode.POLICY_DENIED,
                    f"确定性规则引擎禁止任意代码或脚本执行（{context}）",
                )
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            key_lower = str(k).strip().lower()
            if key_lower in _FORBIDDEN_SCRIPT_KEYS:
                raise CoreError(
                    CoreErrorCode.POLICY_DENIED,
                    f"规则字段禁止包含脚本执行键 '{key_lower}'（{context}）",
                )
            _assert_no_arbitrary_code(v, context=f"{context}.{key_lower}")
        return
    if isinstance(value, (list, tuple, set)):
        for idx, item in enumerate(value):
            _assert_no_arbitrary_code(item, context=f"{context}[{idx}]")


def _validate_trigger_type(trigger_type: str) -> str:
    cleaned = sanitize_core_text(trigger_type, max_chars=64, strip_whitespace=True)
    if cleaned not in ALLOWED_TRIGGERS:
        allowed_desc = "、".join(ALLOWED_TRIGGERS)
        raise CoreError(
            CoreErrorCode.INVALID_ARGUMENT,
            f"不支持的触发器类型 '{cleaned}'；首批仅开放：{allowed_desc}",
        )
    return cleaned


def _is_hour_in_quiet_window(hour_24: int, start_hour: int, end_hour: int) -> bool:
    h = int(hour_24) % 24
    start = int(start_hour) % 24
    end = int(end_hour) % 24
    if start == end:
        return False
    if start < end:
        return start <= h < end
    return h >= start or h < end


@dataclass(frozen=True, slots=True)
class RuleBranchAction:
    """单个分支的确定性动作契约。"""

    mode: str
    speak: bool
    display: bool
    wake_screen: bool
    badge_only: bool
    template: str
    data_access: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.mode not in ALLOWED_BRANCH_MODES:
            raise CoreError(
                CoreErrorCode.INVALID_ARGUMENT,
                f"不支持的分支动作模式: {self.mode}",
            )
        _assert_no_arbitrary_code(self.template, context="branch.template")

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "speak": self.speak,
            "display": self.display,
            "wake_screen": self.wake_screen,
            "badge_only": self.badge_only,
            "template": self.template,
            "data_access": list(self.data_access),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RuleBranchAction:
        _assert_no_arbitrary_code(data, context="branch")
        mode = sanitize_core_text(str(data.get("mode", "")), max_chars=32, strip_whitespace=True)
        template = sanitize_core_text(str(data.get("template", "")), max_chars=300)
        raw_access = data.get("data_access")
        access = (
            _normalize_str_tuple(raw_access, max_chars=64)
            if isinstance(raw_access, Sequence) and not isinstance(raw_access, (str, bytes))
            else ()
        )
        return cls(
            mode=mode,
            speak=bool(data.get("speak", False)),
            display=bool(data.get("display", False)),
            wake_screen=bool(data.get("wake_screen", False)),
            badge_only=bool(data.get("badge_only", False)),
            template=template,
            data_access=access,
        )


@dataclass(frozen=True, slots=True)
class RuleBranches:
    """确定性规则的三分支定义（白天成功、白天失败、夜间静默）。"""

    day_success: RuleBranchAction
    day_failure: RuleBranchAction
    night_quiet: RuleBranchAction

    def get(self, branch_name: str) -> RuleBranchAction:
        if branch_name == "day_success":
            return self.day_success
        if branch_name == "day_failure":
            return self.day_failure
        if branch_name == "night_quiet":
            return self.night_quiet
        raise CoreError(CoreErrorCode.INVALID_ARGUMENT, f"未知规则分支: {branch_name}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "day_success": self.day_success.to_dict(),
            "day_failure": self.day_failure.to_dict(),
            "night_quiet": self.night_quiet.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RuleBranches:
        _assert_no_arbitrary_code(data, context="branches")
        for required_key in ("day_success", "day_failure", "night_quiet"):
            if required_key not in data or not isinstance(data[required_key], Mapping):
                raise CoreError(
                    CoreErrorCode.INVALID_ARGUMENT,
                    f"规则缺少必要分支定义: {required_key}",
                )
        return cls(
            day_success=RuleBranchAction.from_dict(data["day_success"]),
            day_failure=RuleBranchAction.from_dict(data["day_failure"]),
            night_quiet=RuleBranchAction.from_dict(data["night_quiet"]),
        )


@dataclass(frozen=True, slots=True)
class RuleDraft:
    """自然语言编译得到的结构化规则草稿（须经预演与用户确认后方可激活）。"""

    name: str
    natural_text: str
    trigger_type: str
    match: dict[str, Any]
    branches: RuleBranches
    scope_nodes: tuple[str, ...]
    allowed_bots: tuple[str, ...]
    dependent_memory_ids: tuple[str, ...]
    expires_at_ms: int | None
    quiet_start_hour: int | None
    quiet_end_hour: int | None
    is_one_shot: bool
    needs_confirmation: bool = True
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "natural_text": self.natural_text,
            "trigger_type": self.trigger_type,
            "match": dict(self.match),
            "branches": self.branches.to_dict(),
            "scope_nodes": list(self.scope_nodes),
            "allowed_bots": list(self.allowed_bots),
            "dependent_memory_ids": list(self.dependent_memory_ids),
            "expires_at_ms": self.expires_at_ms,
            "quiet_start_hour": self.quiet_start_hour,
            "quiet_end_hour": self.quiet_end_hour,
            "is_one_shot": self.is_one_shot,
            "needs_confirmation": self.needs_confirmation,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True, slots=True)
class AutomationRule:
    """已持久化的确定性规则实体，与 automation_rules 表逐列对齐。"""

    rule_id: str
    owner_id: str
    companion_id: str
    name: str
    natural_text: str
    trigger_type: str
    match: dict[str, Any]
    branches: RuleBranches
    scope_nodes: tuple[str, ...]
    allowed_bots: tuple[str, ...]
    dependent_memory_ids: tuple[str, ...]
    status: str
    version: int
    expires_at_ms: int | None
    created_at_ms: int
    updated_at_ms: int

    def is_expired(self, now_ms: int | None = None) -> bool:
        if self.expires_at_ms is None:
            return False
        ts = _now_ms() if now_ms is None else int(now_ms)
        return ts >= self.expires_at_ms

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "owner_id": self.owner_id,
            "companion_id": self.companion_id,
            "name": self.name,
            "natural_text": self.natural_text,
            "trigger_type": self.trigger_type,
            "match": dict(self.match),
            "branches": self.branches.to_dict(),
            "scope_nodes": list(self.scope_nodes),
            "allowed_bots": list(self.allowed_bots),
            "dependent_memory_ids": list(self.dependent_memory_ids),
            "status": self.status,
            "version": self.version,
            "expires_at_ms": self.expires_at_ms,
            "created_at_ms": self.created_at_ms,
            "updated_at_ms": self.updated_at_ms,
        }


@dataclass(frozen=True, slots=True)
class BranchPreviewItem:
    """单个分支的离线预演结果。"""

    branch: str
    sample_event: dict[str, Any]
    target_nodes: tuple[str, ...]
    display_text: str
    speak_text: str
    will_speak: bool
    will_display: bool
    wake_screen: bool
    badge_only: bool
    data_accessed: tuple[str, ...]
    explanation: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "branch": self.branch,
            "sample_event": dict(self.sample_event),
            "target_nodes": list(self.target_nodes),
            "display_text": self.display_text,
            "speak_text": self.speak_text,
            "will_speak": self.will_speak,
            "will_display": self.will_display,
            "wake_screen": self.wake_screen,
            "badge_only": self.badge_only,
            "data_accessed": list(self.data_accessed),
            "explanation": self.explanation,
        }


@dataclass(frozen=True, slots=True)
class RulePreviewResult:
    """三分支离线预演总结果（仅基于样例推演，不落库、不触发真实设备）。"""

    rule_name: str
    trigger_type: str
    is_one_shot: bool
    expires_at_ms: int | None
    branches: dict[str, BranchPreviewItem]
    warnings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_name": self.rule_name,
            "trigger_type": self.trigger_type,
            "is_one_shot": self.is_one_shot,
            "expires_at_ms": self.expires_at_ms,
            "branches": {k: v.to_dict() for k, v in self.branches.items()},
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True, slots=True)
class RuleTriggerMatch:
    """事件命中的单条规则执行指令（已通过事务级去重）。"""

    rule_id: str
    rule_name: str
    rule_version: int
    trigger_type: str
    source_event_id: str
    branch: str
    target_nodes: tuple[str, ...]
    display_text: str
    speak_text: str
    will_speak: bool
    will_display: bool
    wake_screen: bool
    badge_only: bool
    data_accessed: tuple[str, ...]
    job_id: str
    triggered_at_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "rule_name": self.rule_name,
            "rule_version": self.rule_version,
            "trigger_type": self.trigger_type,
            "source_event_id": self.source_event_id,
            "branch": self.branch,
            "target_nodes": list(self.target_nodes),
            "display_text": self.display_text,
            "speak_text": self.speak_text,
            "will_speak": self.will_speak,
            "will_display": self.will_display,
            "wake_screen": self.wake_screen,
            "badge_only": self.badge_only,
            "data_accessed": list(self.data_accessed),
            "job_id": self.job_id,
            "triggered_at_ms": self.triggered_at_ms,
        }


@dataclass(frozen=True, slots=True)
class ControlIntentResult:
    """四句控制指令语义边界精准识别结果。"""

    intent: ControlIntentKind
    utterance: str
    scope_effects: tuple[str, ...]
    preserved_items: tuple[str, ...]
    requires_disambiguation: bool = False
    candidate_rule_ids: tuple[str, ...] = ()
    candidate_rules: tuple[dict[str, Any], ...] = ()
    candidate_memory_ids: tuple[str, ...] = ()
    confidence: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent": str(self.intent),
            "utterance": self.utterance,
            "scope_effects": list(self.scope_effects),
            "preserved_items": list(self.preserved_items),
            "requires_disambiguation": self.requires_disambiguation,
            "candidate_rule_ids": list(self.candidate_rule_ids),
            "candidate_rules": [dict(item) for item in self.candidate_rules],
            "candidate_memory_ids": list(self.candidate_memory_ids),
            "confidence": self.confidence,
        }


def _detect_trigger_from_text(text: str) -> str:
    lower = text.lower()
    if any(
        kw in lower
        for kw in ("构建", "编译", "流水线", "打包", "ci", "build", "pipeline", "compile")
    ):
        return "build_finished"
    if any(
        kw in lower
        for kw in (
            "定时",
            "计时",
            "倒计时",
            "专注",
            "闹钟",
            "每天",
            "timer",
            "countdown",
            "pomodoro",
            "alarm",
            "daily",
            "schedule",
        )
    ):
        return "timer_finished"
    if any(
        kw in lower
        for kw in (
            "上线",
            "重新上线",
            "连上",
            "重连",
            "在线",
            "online",
            "reconnect",
            "device back",
            "connected",
        )
    ):
        return "device_online"
    allowed_desc = "、".join(ALLOWED_TRIGGERS)
    raise CoreError(
        CoreErrorCode.INVALID_ARGUMENT,
        f"无法从描述中识别受支持的触发器；首批仅支持：{allowed_desc}",
    )


def _detect_one_shot(text: str) -> bool:
    """区分一次性委托与长期规则；默认保守，仅出现明确长期语义或周期词才判定为长期规则。"""
    lower = text.lower()
    permanent_markers = (
        "以后",
        "今后",
        "每次",
        "每当",
        "每天",
        "每周",
        "长期",
        "一直",
        "凡是",
        "所有",
        "always",
        "every time",
        "whenever",
        "daily",
        "from now on",
        "every build",
        "every timer",
    )
    one_shot_markers = (
        "这次",
        "这一次",
        "本次",
        "当前这次",
        "刚才这次",
        "只盯这次",
        "帮我盯着这次",
        "this build",
        "this time",
        "just once",
        "once",
        "this run",
    )
    has_permanent = any(m in lower for m in permanent_markers)
    has_one_shot = any(m in lower for m in one_shot_markers)
    if has_one_shot and not has_permanent:
        return True
    return False


def _parse_relative_expiry_ms(text: str, now_ms: int) -> int | None:
    lower = text.lower()
    day_match = re.search(r"(\d+)\s*(?:天|日|days?)", lower)
    if day_match:
        days = max(1, min(int(day_match.group(1)), 3650))
        return now_ms + days * 86_400_000
    week_match = re.search(r"(\d+)\s*(?:周|星期|weeks?)", lower)
    if week_match:
        weeks = max(1, min(int(week_match.group(1)), 520))
        return now_ms + weeks * 7 * 86_400_000
    hour_match = re.search(r"(\d+)\s*(?:小时|钟头|hours?)", lower)
    if hour_match:
        hours = max(1, min(int(hour_match.group(1)), 24 * 365))
        return now_ms + hours * 3_600_000
    if "本周" in text or "这周" in text:
        return now_ms + 7 * 86_400_000
    if "本月" in text or "这个月" in text:
        return now_ms + 30 * 86_400_000
    return None


def _extract_match_filters(text: str, trigger_type: str) -> dict[str, Any]:
    filters: dict[str, Any] = {}
    proj_match = re.search(
        r"(?:项目|仓库|工程|project|repo)\s*[:：]?\s*([A-Za-z0-9_./-]+)",
        text,
        re.IGNORECASE,
    )
    if proj_match:
        filters["project"] = proj_match.group(1).strip()

    node_match = re.search(
        r"(?:设备|终端|node)\s*[:：]?\s*([A-Za-z0-9_.-]+)",
        text,
        re.IGNORECASE,
    )
    if node_match:
        candidate = node_match.group(1).strip()
        if candidate.lower() not in ("online", "offline"):
            filters["target_device"] = candidate

    if trigger_type == "timer_finished":
        generic_timer_end = re.search(
            r"(?:专注|倒计时|计时)(?:计时)?(?:结束|完成|到期)",
            text,
        )
        label_match = re.search(r"(?:提醒我|关于)\s*([^\s，,。；;]{2,20})", text)
        if label_match:
            extracted_val = label_match.group(1).strip()
            if generic_timer_end and "关于" not in label_match.group(0):
                # 泛化“专注/计时结束，提醒我XXX”时，XXX 为提醒内容而非过滤特定标签
                filters["_reminder_text"] = extracted_val
            else:
                filters["label"] = extracted_val
    return filters


def _build_default_branches(trigger_type: str, natural_text: str) -> RuleBranches:
    lower = natural_text.lower()

    mentions_success_display_only = any(
        kw in lower
        for kw in (
            "成功只显示",
            "成功就显示",
            "成功时只显示",
            "成功静音",
            "只显示",
            "display only",
            "silent on success",
        )
    )
    mentions_success_suppress = any(
        kw in lower
        for kw in ("成功不提醒", "成功别提醒", "只报失败", "仅失败提醒", "only on failure")
    )
    mentions_failure_speak = any(
        kw in lower
        for kw in (
            "失败告诉我",
            "失败播报",
            "失败说",
            "失败提醒",
            "失败原因",
            "告诉我原因",
            "tell me why",
            "speak on failure",
            "notify on failure",
        )
    )
    mentions_speak_general = any(
        kw in lower
        for kw in (
            "通知我",
            "提醒我",
            "告诉我",
            "播报",
            "念出来",
            "remind me",
            "notify me",
            "speak",
        )
    )

    if trigger_type == "build_finished":
        if mentions_success_suppress:
            day_success = RuleBranchAction(
                mode="suppress",
                speak=False,
                display=False,
                wake_screen=False,
                badge_only=True,
                template="项目 {project} 第 {build_id} 次构建通过（静默留痕）",
                data_access=("project", "build_id", "status"),
            )
        elif mentions_success_display_only or not mentions_speak_general:
            day_success = RuleBranchAction(
                mode="display_only",
                speak=False,
                display=True,
                wake_screen=True,
                badge_only=False,
                template="项目 {project} 第 {build_id} 次构建通过",
                data_access=("project", "build_id", "status"),
            )
        else:
            day_success = RuleBranchAction(
                mode="speak_and_display",
                speak=True,
                display=True,
                wake_screen=True,
                badge_only=False,
                template="项目 {project} 第 {build_id} 次构建已通过",
                data_access=("project", "build_id", "status"),
            )

        fail_speak = mentions_failure_speak or not mentions_success_display_only
        day_failure = RuleBranchAction(
            mode="speak_and_display" if fail_speak else "display_only",
            speak=fail_speak,
            display=True,
            wake_screen=True,
            badge_only=False,
            template="第 {build_id} 次构建没通过，{error_reason}",
            data_access=("project", "build_id", "status", "error_reason"),
        )
        night_quiet = RuleBranchAction(
            mode="silent_badge",
            speak=False,
            display=False,
            wake_screen=False,
            badge_only=True,
            template=(
                "夜间待阅：项目 {project} 第 {build_id} 次构建结果"
                "（{status_label}，{error_reason}）"
            ),
            data_access=("project", "build_id", "status", "error_reason"),
        )
        return RuleBranches(
            day_success=day_success,
            day_failure=day_failure,
            night_quiet=night_quiet,
        )

    if trigger_type == "timer_finished":
        speak_day = not mentions_success_display_only
        generic_timer_end = re.search(
            r"(?:专注|倒计时|计时)(?:计时)?(?:结束|完成|到期)",
            natural_text,
        )
        rem_match = re.search(r"提醒我\s*([^\s，,。；;]{2,20})", natural_text)
        reminder_suffix = (
            f"，提醒你{sanitize_core_text(rem_match.group(1).strip(), max_chars=32)}"
            if (generic_timer_end and rem_match)
            else ""
        )
        day_success = RuleBranchAction(
            mode="speak_and_display" if speak_day else "display_only",
            speak=speak_day,
            display=True,
            wake_screen=True,
            badge_only=False,
            template=f"定时提醒「{{label}}」时间到{reminder_suffix}",
            data_access=("timer_id", "label", "status"),
        )
        day_failure = RuleBranchAction(
            mode="speak_and_display",
            speak=True,
            display=True,
            wake_screen=True,
            badge_only=False,
            template="定时任务「{label}」执行异常，{error_reason}",
            data_access=("timer_id", "label", "status", "error_reason"),
        )
        night_quiet = RuleBranchAction(
            mode="silent_badge",
            speak=False,
            display=False,
            wake_screen=False,
            badge_only=True,
            template="夜间待阅：定时提醒「{label}」已到期",
            data_access=("timer_id", "label", "status"),
        )
        return RuleBranches(
            day_success=day_success,
            day_failure=day_failure,
            night_quiet=night_quiet,
        )

    # device_online
    speak_online = mentions_speak_general and not mentions_success_display_only
    day_success = RuleBranchAction(
        mode="speak_and_display" if speak_online else "display_only",
        speak=speak_online,
        display=True,
        wake_screen=True,
        badge_only=False,
        template="设备 {device_name} 已重新上线",
        data_access=("device_id", "device_name", "status"),
    )
    day_failure = RuleBranchAction(
        mode="speak_and_display",
        speak=True,
        display=True,
        wake_screen=True,
        badge_only=False,
        template="设备 {device_name} 上线自检异常，{error_reason}",
        data_access=("device_id", "device_name", "status", "error_reason"),
    )
    night_quiet = RuleBranchAction(
        mode="silent_badge",
        speak=False,
        display=False,
        wake_screen=False,
        badge_only=True,
        template="夜间待阅：设备 {device_name} 已上线（{status_label}）",
        data_access=("device_id", "device_name", "status"),
    )
    return RuleBranches(
        day_success=day_success,
        day_failure=day_failure,
        night_quiet=night_quiet,
    )


def _default_rule_name(trigger_type: str, filters: Mapping[str, Any]) -> str:
    if trigger_type == "build_finished":
        proj = filters.get("project")
        return f"{proj} 构建结果提醒规则" if proj else "构建完成提醒规则"
    if trigger_type == "timer_finished":
        label = filters.get("label")
        return f"定时提醒规则（{label}）" if label else "定时结束提醒规则"
    dev = filters.get("target_device")
    return f"设备 {dev} 上线提醒规则" if dev else "设备上线提醒规则"


def compile_natural_rule(
    natural_text: str,
    *,
    trigger_type: str | None = None,
    name: str | None = None,
    match: Mapping[str, Any] | None = None,
    scope_nodes: Sequence[str] | None = None,
    allowed_bots: Sequence[str] | None = None,
    dependent_memory_ids: Sequence[str] | None = None,
    expires_at_ms: int | None = None,
    ttl_days: int | None = None,
    quiet_start_hour: int | None = None,
    quiet_end_hour: int | None = None,
    now_ms: int | None = None,
) -> RuleDraft:
    """将中英文自然语言口语确定性编译为严格校验的结构化规则草稿。"""
    cleaned_text = sanitize_core_text(natural_text, max_chars=500, strip_whitespace=True)
    if not cleaned_text:
        raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "规则描述不能为空")
    _assert_no_arbitrary_code(cleaned_text, context="natural_text")

    if match is not None:
        _assert_no_arbitrary_code(match, context="match")

    resolved_trigger = (
        _validate_trigger_type(trigger_type)
        if trigger_type is not None
        else _detect_trigger_from_text(cleaned_text)
    )

    ts = _now_ms() if now_ms is None else int(now_ms)
    extracted_match = _extract_match_filters(cleaned_text, resolved_trigger)
    merged_match: dict[str, Any] = dict(extracted_match)
    if match:
        for k, v in match.items():
            key_str = sanitize_core_text(str(k), max_chars=64, strip_whitespace=True)
            if key_str:
                merged_match[key_str] = sanitize_core_value(v)

    resolved_expiry = expires_at_ms
    if resolved_expiry is None and ttl_days is not None:
        if int(ttl_days) <= 0:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "规则有效天数必须大于 0")
        resolved_expiry = ts + int(ttl_days) * 86_400_000
    if resolved_expiry is None:
        resolved_expiry = _parse_relative_expiry_ms(cleaned_text, ts)

    is_one_shot = _detect_one_shot(cleaned_text)
    branches = _build_default_branches(resolved_trigger, cleaned_text)

    warnings: list[str] = []
    if is_one_shot:
        warnings.append(
            "检测到一次性委托语义，系统不会自动将其保存为永久规则；如需转成长期规则请单独确认范围与有效期。"
        )
    mentions_night = any(
        kw in cleaned_text.lower() for kw in ("晚上", "夜间", "夜里", "半夜", "night", "quiet")
    )
    if mentions_night and (quiet_start_hour is None or quiet_end_hour is None):
        warnings.append(
            "当前尚未绑定个人免打扰时段，预演暂按 22:00-07:00 推演，激活前请确认夜间起止时间。"
        )

    normalized_nodes = _normalize_str_tuple(scope_nodes)
    if not normalized_nodes:
        warnings.append("尚未限定具体接收设备，保存前请明确授权目标设备列表。")

    resolved_name = sanitize_core_text(
        name or _default_rule_name(resolved_trigger, merged_match),
        max_chars=96,
        strip_whitespace=True,
    )

    return RuleDraft(
        name=resolved_name,
        natural_text=cleaned_text,
        trigger_type=resolved_trigger,
        match=merged_match,
        branches=branches,
        scope_nodes=normalized_nodes,
        allowed_bots=_normalize_str_tuple(allowed_bots),
        dependent_memory_ids=_normalize_str_tuple(dependent_memory_ids),
        expires_at_ms=resolved_expiry,
        quiet_start_hour=quiet_start_hour,
        quiet_end_hour=quiet_end_hour,
        is_one_shot=is_one_shot,
        needs_confirmation=True,
        warnings=tuple(warnings),
    )


def _render_branch_text(template: str, trigger_type: str, event: Mapping[str, Any]) -> str:
    status_raw = str(event.get("status", "ok")).strip().lower()
    is_fail = _is_failure_event(event)
    status_label = "失败" if is_fail else "正常"

    raw_reason = str(event.get("error_reason") or event.get("reason") or "").strip()
    if is_fail and not raw_reason:
        error_reason = "原因尚未取到"
    elif raw_reason:
        error_reason = sanitize_core_text(raw_reason, max_chars=160)
    else:
        error_reason = "无异常"

    context = {
        "project": sanitize_core_text(str(event.get("project") or "默认项目"), max_chars=64),
        "build_id": sanitize_core_text(str(event.get("build_id") or "未知"), max_chars=32),
        "timer_id": sanitize_core_text(str(event.get("timer_id") or "timer-1"), max_chars=32),
        "label": sanitize_core_text(str(event.get("label") or "日常提醒"), max_chars=64),
        "device_id": sanitize_core_text(str(event.get("device_id") or "node-1"), max_chars=64),
        "device_name": sanitize_core_text(
            str(event.get("device_name") or event.get("device_id") or "目标设备"),
            max_chars=64,
        ),
        "status": sanitize_core_text(status_raw, max_chars=32),
        "status_label": status_label,
        "error_reason": error_reason,
        "trigger_type": trigger_type,
    }
    try:
        rendered = template.format(**context)
    except (KeyError, ValueError):
        rendered = template
    return sanitize_core_text(rendered, max_chars=300)


def _default_sample_events(
    trigger_type: str,
    match: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    if trigger_type == "build_finished":
        project = str(match.get("project") or "botbod-core")
        return {
            "day_success": {
                "project": project,
                "build_id": "42",
                "status": "success",
                "hour_24": 14,
            },
            "day_failure": {
                "project": project,
                "build_id": "42",
                "status": "failed",
                "error_reason": "测试超时了",
                "hour_24": 15,
            },
            "night_quiet": {
                "project": project,
                "build_id": "43",
                "status": "failed",
                "error_reason": "依赖拉取超时",
                "hour_24": 23,
            },
        }
    if trigger_type == "timer_finished":
        label = str(match.get("label") or "站立休息")
        return {
            "day_success": {
                "timer_id": "tm-01",
                "label": label,
                "status": "finished",
                "hour_24": 10,
            },
            "day_failure": {
                "timer_id": "tm-02",
                "label": label,
                "status": "failed",
                "error_reason": "计时同步中断",
                "hour_24": 16,
            },
            "night_quiet": {
                "timer_id": "tm-03",
                "label": label,
                "status": "finished",
                "hour_24": 23,
            },
        }
    dev = str(match.get("target_device") or "desk-round-01")
    return {
        "day_success": {
            "device_id": dev,
            "device_name": dev,
            "status": "online",
            "hour_24": 11,
        },
        "day_failure": {
            "device_id": dev,
            "device_name": dev,
            "status": "failed",
            "error_reason": "音频链路自检未通过",
            "hour_24": 15,
        },
        "night_quiet": {
            "device_id": dev,
            "device_name": dev,
            "status": "online",
            "hour_24": 23,
        },
    }


def preview_rule(
    rule_or_draft: RuleDraft | AutomationRule,
    *,
    sample_events: Mapping[str, Mapping[str, Any]] | None = None,
) -> RulePreviewResult:
    """纯离线三分支预演：展示每条分支的目标设备、播报/展示内容、是否亮屏与访问的数据字段。"""
    trigger_type = _validate_trigger_type(rule_or_draft.trigger_type)
    defaults = _default_sample_events(trigger_type, rule_or_draft.match)
    target_nodes = rule_or_draft.scope_nodes or ("未限定具体设备（待确认）",)
    nodes_desc = "、".join(target_nodes)

    preview_items: dict[str, BranchPreviewItem] = {}
    for branch_name in ("day_success", "day_failure", "night_quiet"):
        action = rule_or_draft.branches.get(branch_name)
        event_data = dict(defaults[branch_name])
        if sample_events and branch_name in sample_events:
            event_data.update(dict(sample_events[branch_name]))

        rendered = _render_branch_text(action.template, trigger_type, event_data)
        display_text = rendered if (action.display or action.badge_only) else ""
        speak_text = rendered if action.speak else ""
        wake_desc = "唤醒屏幕" if action.wake_screen else "不唤醒熄灭屏幕"
        if action.speak and action.display:
            channel_desc = f"语音播报并屏幕显示「{rendered}」"
        elif action.display:
            channel_desc = f"仅屏幕显示「{rendered}」（不发声）"
        elif action.badge_only:
            channel_desc = f"仅留安静待阅标记「{rendered}」（不发声）"
        else:
            channel_desc = "静默忽略，不发声也不展示"

        fields_desc = "、".join(action.data_access) if action.data_access else "无外部字段"
        explanation = (
            f"发往设备[{nodes_desc}]，{channel_desc}，{wake_desc}；访问数据字段：{fields_desc}。"
        )
        preview_items[branch_name] = BranchPreviewItem(
            branch=branch_name,
            sample_event=event_data,
            target_nodes=target_nodes,
            display_text=display_text,
            speak_text=speak_text,
            will_speak=action.speak,
            will_display=action.display,
            wake_screen=action.wake_screen,
            badge_only=action.badge_only,
            data_accessed=action.data_access,
            explanation=explanation,
        )

    is_one_shot = rule_or_draft.is_one_shot if isinstance(rule_or_draft, RuleDraft) else False
    warnings = rule_or_draft.warnings if isinstance(rule_or_draft, RuleDraft) else ()
    return RulePreviewResult(
        rule_name=rule_or_draft.name,
        trigger_type=trigger_type,
        is_one_shot=is_one_shot,
        expires_at_ms=rule_or_draft.expires_at_ms,
        branches=preview_items,
        warnings=warnings,
    )


def _is_failure_event(payload: Mapping[str, Any]) -> bool:
    if payload.get("success") is False or payload.get("ok") is False:
        return True
    status = str(payload.get("status", "")).strip().lower()
    return status in {"failed", "failure", "error", "timeout", "crashed", "aborted"}


def _payload_matches_filter(match_filter: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    for key, expected in match_filter.items():
        if str(key).startswith("_"):
            continue
        if key not in payload:
            # 针对 device_online 兼容 target_device 匹配 device_id 或 device_name
            if key == "target_device":
                actual = payload.get("device_id") or payload.get("device_name")
                if actual is None:
                    return False
            else:
                return False
        else:
            actual = payload[key]

        if isinstance(expected, (list, tuple, set)):
            normalized_set = {str(x).strip().lower() for x in expected}
            if str(actual).strip().lower() not in normalized_set:
                return False
        else:
            if str(actual).strip().lower() != str(expected).strip().lower():
                return False
    return True


def _match_candidate_rules_for_utterance(
    utterance: str,
    rules: Sequence[AutomationRule],
) -> list[AutomationRule]:
    active_list = [r for r in rules if r.status == RuleStatus.ACTIVE]
    if not active_list:
        return []
    lower = utterance.lower()
    matched: list[AutomationRule] = []
    for rule in active_list:
        if rule.rule_id.lower() in lower or rule.name.lower() in lower:
            matched.append(rule)
            continue
        if rule.trigger_type == "build_finished" and any(
            k in lower for k in ("构建", "编译", "build", "ci")
        ):
            matched.append(rule)
        elif rule.trigger_type == "timer_finished" and any(
            k in lower for k in ("定时", "计时", "闹钟", "timer")
        ):
            matched.append(rule)
        elif rule.trigger_type == "device_online" and any(
            k in lower for k in ("上线", "设备", "online")
        ):
            matched.append(rule)
    return matched if matched else active_list


def classify_user_control_intent(
    utterance: str,
    *,
    active_rules: Sequence[AutomationRule] | None = None,
    memories: Sequence[Mapping[str, Any]] | None = None,
) -> ControlIntentResult:
    """精准识别用户四句核心控制指令边界，杜绝停播/撤单/停规则/删记忆互相误伤。"""
    cleaned = sanitize_core_text(utterance, max_chars=300, strip_whitespace=True)
    lower = cleaned.lower()

    # 1. “忘掉我这个偏好” -> forget_memory（最高语义区分度：明确指向偏好/记忆撤销）
    forget_patterns = (
        r"(忘掉|忘记|删掉|删除|清除|清空|撤销|别记住|不要记).{0,10}(偏好|记忆|习惯|喜欢|设置)",
        r"(忘掉|忘记)(我这|这个|这条)",
        r"\b(forget|delete|clear|erase)\b.{0,20}\b(preference|memory|habit)\b",
    )
    if any(re.search(p, lower) for p in forget_patterns):
        cand_mem_ids: list[str] = []
        if memories:
            for item in memories:
                mid = str(item.get("memory_id", "")).strip()
                if not mid:
                    continue
                key_name = str(item.get("key_name", "")).lower()
                content = str(item.get("content", "")).lower()
                token_hit = bool(
                    content and any(tok in lower for tok in content.split() if len(tok) >= 2)
                )
                if (key_name and key_name in lower) or token_hit:
                    cand_mem_ids.append(mid)
            if not cand_mem_ids:
                cand_mem_ids = [
                    str(item.get("memory_id", "")).strip()
                    for item in memories
                    if str(item.get("memory_id", "")).strip()
                ]
        return ControlIntentResult(
            intent=ControlIntentKind.FORGET_MEMORY,
            utterance=cleaned,
            scope_effects=(
                "撤销并彻底删除对应长期偏好",
                "清理派生摘要、缓存与检索记录",
                "自动暂停依赖该偏好的关联规则并提示核查",
            ),
            preserved_items=(
                "明示仍需保留的最小审计记录与保留期",
                "已发往其他外部服务的内容需单独说明",
            ),
            requires_disambiguation=len(cand_mem_ids) > 1,
            candidate_memory_ids=tuple(cand_mem_ids),
            confidence=0.98,
        )

    # 2. “以后都别这样提醒” -> pause_rule（明确长期语义：以后/再也/长期/规则）
    pause_rule_patterns = (
        r"(以后|今后|再也|永远|长期|每次).{0,10}(别|不要|不用|停止|关掉|关闭).{0,10}(提醒|通知|播报|报|打扰|这样)",
        r"(暂停|停掉|停用|关闭|取消).{0,8}(这条|这个|长期|自动)?规则",
        r"\b(stop|pause|disable)\b.{0,20}\b(reminding|reminders|this rule|rule|alerts?)\b",
        r"\b(don'?t|never)\s+remind\s+me\s+(like\s+this|again)\b",
    )
    if any(re.search(p, lower) for p in pause_rule_patterns):
        candidates = _match_candidate_rules_for_utterance(cleaned, active_rules or ())
        cand_ids = tuple(r.rule_id for r in candidates)
        cand_summaries = tuple(
            {
                "rule_id": r.rule_id,
                "name": r.name,
                "trigger_type": r.trigger_type,
                "natural_text": r.natural_text,
            }
            for r in candidates
        )
        return ControlIntentResult(
            intent=ControlIntentKind.PAUSE_RULE,
            utterance=cleaned,
            scope_effects=(
                "暂停匹配的长期自动化规则",
                "停止生成新的自动提醒并清理未发送的同类提示",
            ),
            preserved_items=(
                "已完成任务事实与必要回执",
                "已确认长期偏好记忆",
            ),
            requires_disambiguation=len(candidates) > 1,
            candidate_rule_ids=cand_ids,
            candidate_rules=cand_summaries,
            confidence=0.97,
        )

    # 3. “这次不用盯了” -> cancel_job（明确本次/单次任务跟进语义）
    cancel_job_patterns = (
        r"(这次|这一次|本次|当前|刚才).{0,8}(不用|别|不要|停止|取消).{0,8}(盯|跟进|等|监控|管|看|提醒)",
        r"(取消|停止).{0,6}(这次|本次|当前)(跟进|任务|监控|构建跟踪)",
        r"\b(cancel|stop)\b.{0,16}\b(this\s+job|this\s+build|watching\s+this|tracking\s+this)\b",
        r"\bno\s+need\s+to\s+(watch|track|follow)\s+this\b",
    )
    if any(re.search(p, lower) for p in cancel_job_patterns):
        return ControlIntentResult(
            intent=ControlIntentKind.CANCEL_JOB,
            utterance=cleaned,
            scope_effects=(
                "取消本次任务跟进并撤销尚未发出的提醒",
            ),
            preserved_items=(
                "外部构建或远端任务继续执行（终止外部任务须另行授权）",
                "已获取的阶段结果与事实记录",
                "所有长期自动化规则不受影响",
            ),
            confidence=0.97,
        )

    # 4. “停，别念了” -> stop_playout（明确停声/闭嘴/停止当前播报）
    stop_playout_patterns = (
        r"(停[，,。!！\s]*别念|别念了|不要念了|别说了|闭嘴|停声|停止播报|先别念|先别说|静音这次|安静一下|停一下)",
        r"^(停|停下|暂停播报|停止朗读)[。!！]?$",
        r"\b(stop\s+(talking|reading|speaking|playout)|be\s+quiet|shut\s+up|mute\s+playout)\b",
    )
    if any(re.search(p, lower) for p in stop_playout_patterns):
        return ControlIntentResult(
            intent=ControlIntentKind.STOP_PLAYOUT,
            utterance=cleaned,
            scope_effects=(
                "立即停止当前语音播报与嘴形驱动",
                "清空当前代次播放队列并拒绝后续迟到音频帧",
            ),
            preserved_items=(
                "本次任务本身继续保留",
                "屏幕上可查看的结果摘要",
                "所有长期自动化规则与长期偏好",
            ),
            confidence=0.98,
        )

    return ControlIntentResult(
        intent=ControlIntentKind.UNKNOWN,
        utterance=cleaned,
        scope_effects=(),
        preserved_items=("未命中控制边界指令，保持当前所有状态不变",),
        confidence=0.0,
    )


class DeterministicRuleEngine:
    """基于 UnifiedStorage 的确定性规则生命周期与事务级幂等评估引擎。"""

    def __init__(
        self,
        storage: UnifiedStorage,
        *,
        identity_manager: CompanionIdentityManager | None = None,
    ) -> None:
        self._storage = storage
        self._identity = identity_manager

    @staticmethod
    def _row_to_rule(row: Any) -> AutomationRule:
        match_raw = json.loads(str(row["match_json"] or "{}"))
        branches_raw = json.loads(str(row["branches_json"] or "{}"))
        scope_nodes = tuple(json.loads(str(row["scope_nodes_json"] or "[]")))
        allowed_bots = tuple(json.loads(str(row["allowed_bots_json"] or "[]")))
        dep_mems = tuple(json.loads(str(row["dependent_memory_ids_json"] or "[]")))
        return AutomationRule(
            rule_id=str(row["rule_id"]),
            owner_id=str(row["owner_id"]),
            companion_id=str(row["companion_id"]),
            name=str(row["name"]),
            natural_text=str(row["natural_text"]),
            trigger_type=str(row["trigger_type"]),
            match=dict(match_raw) if isinstance(match_raw, dict) else {},
            branches=RuleBranches.from_dict(branches_raw),
            scope_nodes=scope_nodes,
            allowed_bots=allowed_bots,
            dependent_memory_ids=dep_mems,
            status=str(row["status"]),
            version=int(row["version"]),
            expires_at_ms=(
                int(row["expires_at_ms"]) if row["expires_at_ms"] is not None else None
            ),
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
        )

    def _resolve_quiet_window(
        self,
        *,
        companion_id: str,
        match: Mapping[str, Any],
    ) -> tuple[int, int]:
        if self._identity is not None:
            try:
                profile = self._identity.get_profile(companion_id)
                if profile.quiet_start_hour is not None and profile.quiet_end_hour is not None:
                    return profile.quiet_start_hour, profile.quiet_end_hour
            except CoreError:
                pass
        q_start = match.get("_quiet_start_hour")
        q_end = match.get("_quiet_end_hour")
        if q_start is not None and q_end is not None:
            return int(q_start) % 24, int(q_end) % 24
        return _DEFAULT_QUIET_START_HOUR, _DEFAULT_QUIET_END_HOUR

    def compile_natural_rule(
        self,
        natural_text: str,
        *,
        companion_id: str = DEFAULT_COMPANION_ID,
        trigger_type: str | None = None,
        name: str | None = None,
        match: Mapping[str, Any] | None = None,
        scope_nodes: Sequence[str] | None = None,
        allowed_bots: Sequence[str] | None = None,
        dependent_memory_ids: Sequence[str] | None = None,
        expires_at_ms: int | None = None,
        ttl_days: int | None = None,
        quiet_start_hour: int | None = None,
        quiet_end_hour: int | None = None,
        now_ms: int | None = None,
    ) -> RuleDraft:
        """结合伙伴静默时段配置，将自然语言编译为结构化规则草稿。"""
        q_start = quiet_start_hour
        q_end = quiet_end_hour
        if (q_start is None or q_end is None) and self._identity is not None:
            try:
                profile = self._identity.get_profile(companion_id)
                if profile.quiet_start_hour is not None and profile.quiet_end_hour is not None:
                    q_start = profile.quiet_start_hour
                    q_end = profile.quiet_end_hour
            except CoreError:
                pass
        return compile_natural_rule(
            natural_text,
            trigger_type=trigger_type,
            name=name,
            match=match,
            scope_nodes=scope_nodes,
            allowed_bots=allowed_bots,
            dependent_memory_ids=dependent_memory_ids,
            expires_at_ms=expires_at_ms,
            ttl_days=ttl_days,
            quiet_start_hour=q_start,
            quiet_end_hour=q_end,
            now_ms=now_ms,
        )

    def preview_rule(
        self,
        rule_or_draft: RuleDraft | AutomationRule,
        *,
        sample_events: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> RulePreviewResult:
        """离线推演白天成功、白天失败、夜间静默三个分支。"""
        return preview_rule(rule_or_draft, sample_events=sample_events)

    def save_rule(
        self,
        draft: RuleDraft,
        *,
        owner_id: str = DEFAULT_OWNER_ID,
        companion_id: str = DEFAULT_COMPANION_ID,
        activate: bool = True,
        allow_promote_one_shot: bool = False,
        rule_id: str | None = None,
        now_ms: int | None = None,
    ) -> AutomationRule:
        """校验并保存规则至 SQLite；一次性委托禁止自动变为永久规则。"""
        _validate_trigger_type(draft.trigger_type)
        _assert_no_arbitrary_code(draft.natural_text, context="draft.natural_text")
        _assert_no_arbitrary_code(draft.match, context="draft.match")
        _assert_no_arbitrary_code(draft.branches.to_dict(), context="draft.branches")

        if draft.is_one_shot and activate and not allow_promote_one_shot:
            raise CoreError(
                CoreErrorCode.POLICY_DENIED,
                "一次性委托不能自动转为长期生效规则，请由用户显式确认升级为长期规则",
            )

        ts = _now_ms() if now_ms is None else int(now_ms)
        if draft.expires_at_ms is not None and int(draft.expires_at_ms) <= ts:
            raise CoreError(
                CoreErrorCode.INVALID_ARGUMENT,
                "规则有效期必须晚于当前时间",
            )

        rid = sanitize_core_text(
            rule_id or f"rule_{uuid.uuid4().hex[:12]}",
            max_chars=64,
            strip_whitespace=True,
        )
        oid = sanitize_core_text(owner_id or DEFAULT_OWNER_ID, max_chars=64, strip_whitespace=True)
        cid = sanitize_core_text(
            companion_id or DEFAULT_COMPANION_ID,
            max_chars=64,
            strip_whitespace=True,
        )
        match_payload = dict(draft.match)
        if draft.quiet_start_hour is not None and draft.quiet_end_hour is not None:
            match_payload["_quiet_start_hour"] = int(draft.quiet_start_hour) % 24
            match_payload["_quiet_end_hour"] = int(draft.quiet_end_hour) % 24

        status = RuleStatus.ACTIVE.value if activate else RuleStatus.DRAFT.value

        with self._storage.transaction() as conn:
            conn.execute(
                """
                INSERT INTO automation_rules (
                    rule_id, owner_id, companion_id, name, natural_text,
                    trigger_type, match_json, branches_json,
                    scope_nodes_json, allowed_bots_json, dependent_memory_ids_json,
                    status, version, expires_at_ms, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rid,
                    oid,
                    cid,
                    sanitize_core_text(draft.name, max_chars=96, strip_whitespace=True),
                    sanitize_core_text(draft.natural_text, max_chars=500),
                    draft.trigger_type,
                    json.dumps(match_payload, ensure_ascii=False),
                    json.dumps(draft.branches.to_dict(), ensure_ascii=False),
                    json.dumps(list(draft.scope_nodes), ensure_ascii=False),
                    json.dumps(list(draft.allowed_bots), ensure_ascii=False),
                    json.dumps(list(draft.dependent_memory_ids), ensure_ascii=False),
                    status,
                    1,
                    draft.expires_at_ms,
                    ts,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM automation_rules WHERE rule_id = ?",
                (rid,),
            ).fetchone()
            assert row is not None
            return self._row_to_rule(row)

    def _expire_due_rules_in_tx(self, conn: Any, now_ms: int) -> int:
        cur = conn.execute(
            """
            UPDATE automation_rules
            SET status = ?, updated_at_ms = ?
            WHERE status = ? AND expires_at_ms IS NOT NULL AND expires_at_ms <= ?
            """,
            (RuleStatus.EXPIRED.value, now_ms, RuleStatus.ACTIVE.value, now_ms),
        )
        return int(cur.rowcount or 0)

    def get_rule(self, rule_id: str, *, now_ms: int | None = None) -> AutomationRule | None:
        ts = _now_ms() if now_ms is None else int(now_ms)
        with self._storage.transaction() as conn:
            self._expire_due_rules_in_tx(conn, ts)
            row = conn.execute(
                "SELECT * FROM automation_rules WHERE rule_id = ?",
                (rule_id,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_rule(row)

    def list_rules(
        self,
        *,
        owner_id: str | None = None,
        companion_id: str | None = None,
        trigger_type: str | None = None,
        status: str | None = None,
        include_expired: bool = True,
        now_ms: int | None = None,
    ) -> list[AutomationRule]:
        ts = _now_ms() if now_ms is None else int(now_ms)
        clauses: list[str] = []
        params: list[Any] = []
        if owner_id is not None:
            clauses.append("owner_id = ?")
            params.append(owner_id)
        if companion_id is not None:
            clauses.append("companion_id = ?")
            params.append(companion_id)
        if trigger_type is not None:
            clauses.append("trigger_type = ?")
            params.append(_validate_trigger_type(trigger_type))
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        elif not include_expired:
            clauses.append("status != ?")
            params.append(RuleStatus.EXPIRED.value)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._storage.transaction() as conn:
            self._expire_due_rules_in_tx(conn, ts)
            rows = conn.execute(
                f"SELECT * FROM automation_rules {where_sql} "
                "ORDER BY created_at_ms ASC, rule_id ASC",
                tuple(params),
            ).fetchall()
        return [self._row_to_rule(r) for r in rows]

    def pause_rule(self, rule_id: str, *, now_ms: int | None = None) -> AutomationRule:
        ts = _now_ms() if now_ms is None else int(now_ms)
        with self._storage.transaction() as conn:
            self._expire_due_rules_in_tx(conn, ts)
            row = conn.execute(
                "SELECT * FROM automation_rules WHERE rule_id = ?",
                (rule_id,),
            ).fetchone()
            if row is None:
                raise CoreError(
                    CoreErrorCode.INVALID_ARGUMENT,
                    f"规则不存在: {rule_id}",
                    http_status=404,
                )
            conn.execute(
                "UPDATE automation_rules SET status = ?, updated_at_ms = ? WHERE rule_id = ?",
                (RuleStatus.PAUSED.value, ts, rule_id),
            )
            updated = conn.execute(
                "SELECT * FROM automation_rules WHERE rule_id = ?",
                (rule_id,),
            ).fetchone()
            assert updated is not None
            return self._row_to_rule(updated)

    def resume_rule(self, rule_id: str, *, now_ms: int | None = None) -> AutomationRule:
        ts = _now_ms() if now_ms is None else int(now_ms)
        with self._storage.transaction() as conn:
            self._expire_due_rules_in_tx(conn, ts)
            row = conn.execute(
                "SELECT * FROM automation_rules WHERE rule_id = ?",
                (rule_id,),
            ).fetchone()
            if row is None:
                raise CoreError(
                    CoreErrorCode.INVALID_ARGUMENT,
                    f"规则不存在: {rule_id}",
                    http_status=404,
                )
            cur = self._row_to_rule(row)
            if cur.status == RuleStatus.EXPIRED.value or cur.is_expired(ts):
                raise CoreError(
                    CoreErrorCode.INVALID_STATE_TRANSITION,
                    f"规则 {rule_id} 已到期失效，请先延长有效期后再恢复",
                )
            conn.execute(
                "UPDATE automation_rules SET status = ?, updated_at_ms = ? WHERE rule_id = ?",
                (RuleStatus.ACTIVE.value, ts, rule_id),
            )
            updated = conn.execute(
                "SELECT * FROM automation_rules WHERE rule_id = ?",
                (rule_id,),
            ).fetchone()
            assert updated is not None
            return self._row_to_rule(updated)

    def update_rule(
        self,
        rule_id: str,
        *,
        name: str | None = None,
        natural_text: str | None = None,
        match: Mapping[str, Any] | None = None,
        branches: RuleBranches | None = None,
        scope_nodes: Sequence[str] | None = None,
        allowed_bots: Sequence[str] | None = None,
        dependent_memory_ids: Sequence[str] | None = None,
        expires_at_ms: int | None = None,
        clear_expiry: bool = False,
        now_ms: int | None = None,
    ) -> AutomationRule:
        """编辑规则并递增版本号，更新时间戳作为新版本生效水位线（不追溯执行旧事件）。"""
        ts = _now_ms() if now_ms is None else int(now_ms)
        if natural_text is not None:
            _assert_no_arbitrary_code(natural_text, context="update.natural_text")
        if match is not None:
            _assert_no_arbitrary_code(match, context="update.match")
        if branches is not None:
            _assert_no_arbitrary_code(branches.to_dict(), context="update.branches")

        with self._storage.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM automation_rules WHERE rule_id = ?",
                (rule_id,),
            ).fetchone()
            if row is None:
                raise CoreError(
                    CoreErrorCode.INVALID_ARGUMENT,
                    f"规则不存在: {rule_id}",
                    http_status=404,
                )
            cur = self._row_to_rule(row)
            next_name = (
                sanitize_core_text(name, max_chars=96, strip_whitespace=True)
                if name is not None
                else cur.name
            )
            next_text = (
                sanitize_core_text(natural_text, max_chars=500)
                if natural_text is not None
                else cur.natural_text
            )
            next_match = (
                {
                    sanitize_core_text(
                        str(k), max_chars=64, strip_whitespace=True
                    ): sanitize_core_value(v)
                    for k, v in match.items()
                }
                if match is not None
                else dict(cur.match)
            )
            next_branches = branches if branches is not None else cur.branches
            next_nodes = (
                _normalize_str_tuple(scope_nodes) if scope_nodes is not None else cur.scope_nodes
            )
            next_bots = (
                _normalize_str_tuple(allowed_bots) if allowed_bots is not None else cur.allowed_bots
            )
            next_deps = (
                _normalize_str_tuple(dependent_memory_ids)
                if dependent_memory_ids is not None
                else cur.dependent_memory_ids
            )
            if clear_expiry:
                next_expiry = None
            elif expires_at_ms is not None:
                if int(expires_at_ms) <= ts:
                    raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "新有效期必须晚于当前时间")
                next_expiry = int(expires_at_ms)
            else:
                next_expiry = cur.expires_at_ms

            next_version = cur.version + 1
            # 确保编辑水位线严格单调递增，便于精准拦截编辑前旧事件回放
            effective_ts = max(ts, cur.updated_at_ms + 1)

            conn.execute(
                """
                UPDATE automation_rules
                SET name = ?, natural_text = ?, match_json = ?, branches_json = ?,
                    scope_nodes_json = ?, allowed_bots_json = ?, dependent_memory_ids_json = ?,
                    version = ?, expires_at_ms = ?, updated_at_ms = ?
                WHERE rule_id = ?
                """,
                (
                    next_name,
                    next_text,
                    json.dumps(next_match, ensure_ascii=False),
                    json.dumps(next_branches.to_dict(), ensure_ascii=False),
                    json.dumps(list(next_nodes), ensure_ascii=False),
                    json.dumps(list(next_bots), ensure_ascii=False),
                    json.dumps(list(next_deps), ensure_ascii=False),
                    next_version,
                    next_expiry,
                    effective_ts,
                    rule_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM automation_rules WHERE rule_id = ?",
                (rule_id,),
            ).fetchone()
            assert updated is not None
            return self._row_to_rule(updated)

    def delete_rule(self, rule_id: str) -> bool:
        """彻底物理删除规则及去重痕迹，重启中枢后绝不复活。"""
        with self._storage.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM automation_rules WHERE rule_id = ?",
                (rule_id,),
            )
            conn.execute(
                "DELETE FROM rule_trigger_dedup WHERE rule_id = ?",
                (rule_id,),
            )
            return int(cur.rowcount or 0) > 0

    def evaluate_event(
        self,
        trigger_type: str,
        source_event_id: str,
        payload: Mapping[str, Any],
        *,
        owner_id: str = DEFAULT_OWNER_ID,
        companion_id: str = DEFAULT_COMPANION_ID,
        event_hour_24: int | None = None,
        occurred_at_ms: int | None = None,
        now_ms: int | None = None,
    ) -> list[RuleTriggerMatch]:
        """在单个 SQLite 原子事务内匹配生效规则并按 (rule_id, source_event_id) 幂等去重触发。"""
        resolved_trigger = _validate_trigger_type(trigger_type)
        evt_id = sanitize_core_text(source_event_id, max_chars=128, strip_whitespace=True)
        if not evt_id:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "source_event_id 不能为空")
        _assert_no_arbitrary_code(payload, context="event.payload")

        ts = _now_ms() if now_ms is None else int(now_ms)
        matches: list[RuleTriggerMatch] = []

        with self._storage.transaction() as conn:
            # 1. 先自动使所有到期规则失效
            self._expire_due_rules_in_tx(conn, ts)

            # 2. 检索当前同归属、同触发器的全部生效规则
            rows = conn.execute(
                """
                SELECT * FROM automation_rules
                WHERE owner_id = ? AND companion_id = ? AND trigger_type = ? AND status = ?
                ORDER BY created_at_ms ASC, rule_id ASC
                """,
                (owner_id, companion_id, resolved_trigger, RuleStatus.ACTIVE.value),
            ).fetchall()

            for row in rows:
                rule = self._row_to_rule(row)

                # 编辑升级版本后不追溯执行发生在规则当前版本生效前的旧事件
                if occurred_at_ms is not None and int(occurred_at_ms) < rule.updated_at_ms:
                    continue

                if not _payload_matches_filter(rule.match, payload):
                    continue

                # 判定夜间静默 / 白天失败 / 白天成功三分支
                if "is_night" in payload:
                    is_night = bool(payload["is_night"])
                elif event_hour_24 is not None:
                    q_start, q_end = self._resolve_quiet_window(
                        companion_id=companion_id,
                        match=rule.match,
                    )
                    is_night = _is_hour_in_quiet_window(int(event_hour_24), q_start, q_end)
                elif "hour_24" in payload and payload["hour_24"] is not None:
                    q_start, q_end = self._resolve_quiet_window(
                        companion_id=companion_id,
                        match=rule.match,
                    )
                    is_night = _is_hour_in_quiet_window(int(payload["hour_24"]), q_start, q_end)
                else:
                    is_night = False

                if is_night:
                    branch_name = "night_quiet"
                elif _is_failure_event(payload):
                    branch_name = "day_failure"
                else:
                    branch_name = "day_success"

                action = rule.branches.get(branch_name)
                job_id = f"rjob_{uuid.uuid4().hex[:12]}"

                # 3. 在同一事务内按 (rule_id, source_event_id) 写入去重表，保证至多触发一次
                dedup_cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO rule_trigger_dedup (
                        rule_id, source_event_id, job_id, triggered_at_ms
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (rule.rule_id, evt_id, job_id, ts),
                )
                if int(dedup_cur.rowcount or 0) == 0:
                    continue

                rendered = _render_branch_text(action.template, resolved_trigger, payload)
                display_text = rendered if (action.display or action.badge_only) else ""
                speak_text = rendered if action.speak else ""
                matches.append(
                    RuleTriggerMatch(
                        rule_id=rule.rule_id,
                        rule_name=rule.name,
                        rule_version=rule.version,
                        trigger_type=resolved_trigger,
                        source_event_id=evt_id,
                        branch=branch_name,
                        target_nodes=rule.scope_nodes,
                        display_text=display_text,
                        speak_text=speak_text,
                        will_speak=action.speak,
                        will_display=action.display,
                        wake_screen=action.wake_screen,
                        badge_only=action.badge_only,
                        data_accessed=action.data_access,
                        job_id=job_id,
                        triggered_at_ms=ts,
                    )
                )

        return matches

    def classify_user_control_intent(
        self,
        utterance: str,
        *,
        owner_id: str = DEFAULT_OWNER_ID,
        companion_id: str = DEFAULT_COMPANION_ID,
        memories: Sequence[Mapping[str, Any]] | None = None,
        now_ms: int | None = None,
    ) -> ControlIntentResult:
        """结合当前已生效规则列表识别四句控制指令语义边界。"""
        active_rules = self.list_rules(
            owner_id=owner_id,
            companion_id=companion_id,
            status=RuleStatus.ACTIVE.value,
            include_expired=False,
            now_ms=now_ms,
        )
        return classify_user_control_intent(
            utterance,
            active_rules=active_rules,
            memories=memories,
        )


__all__ = [
    "ALLOWED_BRANCH_MODES",
    "ALLOWED_TRIGGERS",
    "AutomationRule",
    "BranchPreviewItem",
    "ControlIntentKind",
    "ControlIntentResult",
    "DeterministicRuleEngine",
    "RuleBranchAction",
    "RuleBranches",
    "RuleDraft",
    "RulePreviewResult",
    "RuleStatus",
    "RuleTriggerMatch",
    "classify_user_control_intent",
    "compile_natural_rule",
    "preview_rule",
]
