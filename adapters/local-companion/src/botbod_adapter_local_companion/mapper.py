"""本地伴侣守护进程 NDJSON 聊天事件到 Adapter-ABI/1.0 出站事件的双向转换器。"""

from __future__ import annotations

import re
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Any

from ._sdk_compat import (
    AdapterError,
    AdapterErrorCode,
    AgentLifecycleState,
    OutboundEvent,
    TaskDoneFinalState,
)
from .config import SESSION_ID_RE, redact_companion_text

# 剔除终端控制字符与响铃退格等危险字符，保留正常换行与制表符
_DANGEROUS_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_ACTIVITY_TO_LIFECYCLE: dict[str, AgentLifecycleState] = {
    "thinking": AgentLifecycleState.THINKING,
    "researching": AgentLifecycleState.THINKING,
    "planning": AgentLifecycleState.THINKING,
    "working": AgentLifecycleState.RESPONDING,
    "executing": AgentLifecycleState.RESPONDING,
    "processing": AgentLifecycleState.RESPONDING,
    "generating": AgentLifecycleState.RESPONDING,
    "responding": AgentLifecycleState.RESPONDING,
    "listening": AgentLifecycleState.LISTENING,
    "speaking": AgentLifecycleState.SPEAKING,
    "idle": AgentLifecycleState.IDLE,
    "online": AgentLifecycleState.IDLE,
    "waiting_approval": AgentLifecycleState.WAITING_APPROVAL,
    "error": AgentLifecycleState.ERROR,
    "offline": AgentLifecycleState.OFFLINE,
}


@dataclass
class ActiveTaskRecord:
    """适配器内部跟踪的活跃对话任务映射记录。"""

    task_id: str
    session_id: str
    node_id: str
    message_id: str | None = None
    cancelled: bool = False


class EchoFilter:
    """有界回声过滤器，避免将用户自身上行消息当作助手回复回推。"""

    def __init__(self, *, max_entries: int = 512) -> None:
        self._seen_ids: set[str] = set()
        self._order: deque[str] = deque()
        self._max_entries = max_entries

    def remember(self, message_id: str | None) -> None:
        if not message_id:
            return
        if message_id in self._seen_ids:
            return
        if len(self._order) >= self._max_entries:
            oldest = self._order.popleft()
            self._seen_ids.discard(oldest)
        self._seen_ids.add(message_id)
        self._order.append(message_id)

    def is_echo(self, message_id: str | None) -> bool:
        return bool(message_id and message_id in self._seen_ids)


def sanitize_text(raw: Any, *, max_len: int | None = None) -> str:
    """清洗控制字符并执行增强凭据与外部地址脱敏。"""
    if raw is None:
        return ""
    cleaned = _DANGEROUS_CTRL_RE.sub("", str(raw))
    redacted = redact_companion_text(cleaned)
    if max_len is not None and len(redacted) > max_len:
        return redacted[:max_len]
    return redacted


def _sanitize_inbound_session_id(raw_sid: Any, default_session_id: str) -> tuple[str, bool]:
    """清洗并校验入站 session_id；纯空白回退默认会话，非法字符返回拒绝标记。"""
    safe_default = (
        default_session_id
        if isinstance(default_session_id, str) and SESSION_ID_RE.fullmatch(default_session_id)
        else "default"
    )
    if raw_sid is None:
        return safe_default, True
    if not isinstance(raw_sid, str):
        return safe_default, False

    cleaned = _DANGEROUS_CTRL_RE.sub("", raw_sid).strip()
    if not cleaned:
        return safe_default, True
    if not SESSION_ID_RE.fullmatch(cleaned):
        return safe_default, False
    return cleaned, True


def _extract_transcript_text(transcript: Any, *, message_id: str | None = None) -> str:
    """从结构化对话记录字典（messages 列表）提取 assistant 角色文本内容。"""
    if isinstance(transcript, str):
        return transcript
    if not isinstance(transcript, dict):
        return ""

    messages = transcript.get("messages")
    if not isinstance(messages, list):
        return ""

    assistants = [
        msg
        for msg in messages
        if isinstance(msg, dict) and msg.get("role") == "assistant"
    ]
    if not assistants:
        return ""

    if message_id:
        matched = [msg for msg in assistants if msg.get("id") == message_id]
        if matched:
            assistants = matched

    target = assistants[-1]
    content = target.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                item_type = item.get("type")
                text_val = item.get("text")
                if item_type in (None, "text") and isinstance(text_val, str):
                    texts.append(text_val)
            elif isinstance(item, str):
                texts.append(item)
        if texts:
            return "\n".join(texts)

    fallback_text = target.get("text")
    return fallback_text if isinstance(fallback_text, str) else ""


def _resolve_task_context(
    *,
    session_id: str,
    message_id: str | None,
    active_tasks_by_id: dict[str, ActiveTaskRecord],
) -> tuple[str | None, str | None, ActiveTaskRecord | None]:
    """根据 message_id 或 session_id 匹配活跃任务；同会话优先匹配未取消任务。"""
    tasks_reversed = list(reversed(list(active_tasks_by_id.values())))
    if message_id:
        for task in tasks_reversed:
            if task.message_id == message_id:
                return task.task_id, task.node_id, task

    # 第一阶段：优先匹配同会话尚未被取消的活跃任务，避免被后发取消占位误遮蔽
    for task in tasks_reversed:
        if task.session_id == session_id and not task.cancelled:
            return task.task_id, task.node_id, task

    # 第二阶段：同会话不存在活跃任务时，返回末尾已取消占位用于阻断迟到推流
    for task in tasks_reversed:
        if task.session_id == session_id:
            return task.task_id, task.node_id, task

    return None, None, None


def map_chat_frame_to_events(
    frame: dict[str, Any],
    *,
    bot_id: str,
    active_tasks_by_id: dict[str, ActiveTaskRecord],
    echo_filter: EchoFilter,
    cancelled_filter: EchoFilter | None = None,
    default_session_id: str = "default",
) -> tuple[list[OutboundEvent], str | None]:
    """将本机套接字 chat_event 帧转换为标准化 OutboundEvent 列表及已完结 task_id。"""
    nested = frame.get("event")
    if isinstance(nested, dict):
        return _map_nested_event(
            nested,
            bot_id=bot_id,
            active_tasks_by_id=active_tasks_by_id,
            echo_filter=echo_filter,
            cancelled_filter=cancelled_filter,
            default_session_id=default_session_id,
        )

    # 兼容扁平化 chat_event 帧，如 {"type": "chat_event", "session_id": ..., "text": ...}
    session_id, sid_valid = _sanitize_inbound_session_id(
        frame.get("session_id"),
        default_session_id,
    )
    if not sid_valid:
        return [], None

    msg_id_raw = frame.get("message_id")
    msg_id = str(msg_id_raw).strip() if isinstance(msg_id_raw, str) and msg_id_raw.strip() else None
    if msg_id and echo_filter.is_echo(msg_id):
        return [], None
    if cancelled_filter is not None and cancelled_filter.is_echo(msg_id):
        return [], None
    task_id, node_id, task_rec = _resolve_task_context(
        session_id=session_id,
        message_id=msg_id,
        active_tasks_by_id=active_tasks_by_id,
    )
    if task_rec is not None and task_rec.cancelled:
        return [], None

    raw_text = frame.get("text") if isinstance(frame.get("text"), str) else frame.get("delta")
    text = sanitize_text(raw_text if isinstance(raw_text, str) else "")
    is_final = bool(frame.get("final", False))
    events: list[OutboundEvent] = []
    if text:
        events.append(
            OutboundEvent.text_delta(
                bot_id=bot_id,
                session_id=session_id,
                text=text,
                final=is_final,
                task_id=task_id,
                node_id=node_id,
            )
        )
    finished_task_id: str | None = None
    if is_final and task_id is not None:
        events.append(
            OutboundEvent.task_done(
                bot_id=bot_id,
                session_id=session_id,
                final_state=TaskDoneFinalState.COMPLETED,
                summary_text=text or None,
                task_id=task_id,
                node_id=node_id,
            )
        )
        finished_task_id = task_id
    return events, finished_task_id


def _collect_nonempty_ids(*candidates: Any) -> list[str]:
    result: list[str] = []
    for item in candidates:
        if isinstance(item, str):
            stripped = item.strip()
            if stripped and stripped not in result:
                result.append(stripped)
    return result


def _map_nested_event(
    ev: dict[str, Any],
    *,
    bot_id: str,
    active_tasks_by_id: dict[str, ActiveTaskRecord],
    echo_filter: EchoFilter,
    cancelled_filter: EchoFilter | None,
    default_session_id: str,
) -> tuple[list[OutboundEvent], str | None]:
    """转换本机伴侣守护进程的完整嵌套 chat_event 结构。"""
    ev_name = str(ev.get("event") or "").strip()
    payload = ev.get("payload")
    if not isinstance(payload, dict):
        payload = {}

    raw_sid = (
        ev.get("session_id")
        if ev.get("session_id") is not None
        else payload.get("session_id")
    )
    session_id, sid_valid = _sanitize_inbound_session_id(raw_sid, default_session_id)
    if not sid_valid:
        return [], None

    own_ids = _collect_nonempty_ids(
        ev.get("message_id"),
        payload.get("message_id"),
        payload.get("id"),
    )

    if ev_name == "message.user" or payload.get("role") == "user":
        for oid in own_ids:
            echo_filter.remember(oid)
        return [], None

    if any(echo_filter.is_echo(oid) for oid in own_ids):
        return [], None

    all_related_ids = _collect_nonempty_ids(
        ev.get("message_id"),
        payload.get("message_id"),
        payload.get("id"),
        payload.get("reply_to_message_id"),
        payload.get("parent_message_id"),
    )
    if cancelled_filter is not None and any(
        cancelled_filter.is_echo(cid) for cid in all_related_ids
    ):
        return [], None

    msg_id_for_ctx = (
        payload.get("reply_to_message_id")
        or payload.get("parent_message_id")
        or ev.get("message_id")
        or payload.get("message_id")
        or payload.get("id")
    )
    msg_id = (
        str(msg_id_for_ctx).strip()
        if isinstance(msg_id_for_ctx, str) and msg_id_for_ctx.strip()
        else None
    )

    task_id, node_id, task_rec = _resolve_task_context(
        session_id=session_id,
        message_id=msg_id,
        active_tasks_by_id=active_tasks_by_id,
    )
    if task_rec is not None and task_rec.cancelled:
        return [], None

    events: list[OutboundEvent] = []
    finished_task_id: str | None = None

    if ev_name == "agent.status":
        activity_code = str(payload.get("activity_code") or "thinking").strip().lower()
        state = _ACTIVITY_TO_LIFECYCLE.get(activity_code, AgentLifecycleState.THINKING)
        detail = sanitize_text(payload.get("activity_text"), max_len=256) or None
        events.append(
            OutboundEvent.agent_status(
                bot_id=bot_id,
                session_id=session_id,
                state=state,
                detail=detail,
                task_id=task_id,
                node_id=node_id,
            )
        )
    elif ev_name == "delta.message_start":
        events.append(
            OutboundEvent.agent_status(
                bot_id=bot_id,
                session_id=session_id,
                state=AgentLifecycleState.RESPONDING,
                task_id=task_id,
                node_id=node_id,
            )
        )
    elif ev_name == "delta.text_append":
        raw_chunk = payload.get("text")
        chunk = sanitize_text(raw_chunk) if isinstance(raw_chunk, str) else ""
        if chunk:
            events.append(
                OutboundEvent.text_delta(
                    bot_id=bot_id,
                    session_id=session_id,
                    text=chunk,
                    final=False,
                    task_id=task_id,
                    node_id=node_id,
                )
            )
    elif ev_name in {"delta.message_done", "message.assistant"}:
        ev_msg_id = own_ids[0] if own_ids else None
        raw_full = ""
        if isinstance(payload.get("display_text"), str):
            raw_full = payload["display_text"]
        else:
            transcript_val = payload.get("transcript")
            if isinstance(transcript_val, str):
                raw_full = transcript_val
            elif isinstance(transcript_val, dict):
                raw_full = _extract_transcript_text(transcript_val, message_id=ev_msg_id)
            if not raw_full and not isinstance(transcript_val, str):
                for fallback_key in ("content", "text"):
                    cand = payload.get(fallback_key)
                    if isinstance(cand, str) and cand:
                        raw_full = cand
                        break

        full_text = sanitize_text(raw_full)
        raw_title = payload.get("title")
        card_title = sanitize_text(raw_title, max_len=128) if isinstance(raw_title, str) else ""
        if full_text and card_title:
            events.append(
                OutboundEvent.assistant_card(
                    bot_id=bot_id,
                    session_id=session_id,
                    card_id=f"card-{uuid.uuid4().hex[:12]}",
                    title=card_title,
                    body=full_text[:2048],
                    task_id=task_id,
                    node_id=node_id,
                )
            )
        elif full_text:
            is_ready = (
                ev_name == "delta.message_done"
                or payload.get("display_text_ready") is not False
            )
            events.append(
                OutboundEvent.text_delta(
                    bot_id=bot_id,
                    session_id=session_id,
                    text=full_text,
                    final=is_ready,
                    task_id=task_id,
                    node_id=node_id,
                )
            )
    elif ev_name == "task.status":
        status_str = str(payload.get("status") or "").strip().lower()
        upstream_task_id = (
            sanitize_text(payload.get("task_id"), max_len=128)
            if isinstance(payload.get("task_id"), str)
            else ""
        ) or None
        # 优先保持本地派发匹配到的 task_id，避免守护进程自有 task_id 覆盖导致终态失联
        mapped_task_id = task_id or upstream_task_id
        if status_str == "running":
            events.append(
                OutboundEvent.agent_status(
                    bot_id=bot_id,
                    session_id=session_id,
                    state=AgentLifecycleState.THINKING,
                    task_id=mapped_task_id,
                    node_id=node_id,
                )
            )
        elif status_str == "completed":
            raw_summary = payload.get("summary") or payload.get("text")
            summary = sanitize_text(raw_summary) if isinstance(raw_summary, str) else ""
            events.append(
                OutboundEvent.task_done(
                    bot_id=bot_id,
                    session_id=session_id,
                    final_state=TaskDoneFinalState.COMPLETED,
                    summary_text=summary or None,
                    task_id=mapped_task_id,
                    node_id=node_id,
                )
            )
            finished_task_id = task_id or upstream_task_id
        elif status_str in {"cancelled", "canceled"}:
            events.append(
                OutboundEvent.task_done(
                    bot_id=bot_id,
                    session_id=session_id,
                    final_state=TaskDoneFinalState.CANCELLED,
                    task_id=mapped_task_id,
                    node_id=node_id,
                )
            )
            finished_task_id = task_id or upstream_task_id
        elif status_str in {"failed", "errored"}:
            raw_err = payload.get("error") or payload.get("detail")
            err_detail = (
                sanitize_text(raw_err) if isinstance(raw_err, str) else ""
            ) or "任务执行失败"
            events.append(
                OutboundEvent.task_error(
                    bot_id=bot_id,
                    session_id=session_id,
                    error=AdapterError(
                        AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                        err_detail,
                        retryable=True,
                    ),
                    task_id=mapped_task_id,
                    node_id=node_id,
                )
            )
            finished_task_id = task_id or upstream_task_id

    return events, finished_task_id
