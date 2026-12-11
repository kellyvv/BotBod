"""MUSE /chat/subscribe NDJSON 事件追踪状态机（乱序 ack 绑定、去重、选项/卡片/主动推送）。"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

from .errors import MuseProtocolError

MAX_EARLY_EVENTS = 128
MAX_REPLY_MESSAGES = 16
MAX_OUTSIDE_SEEN = 200
_BIDI_ISOLATE_RE = re.compile(r"[\u2066-\u2069]")
_STORED_EVENTS = frozenset({"message.user", "message.assistant", "delta.presentation"})
_TURN_EVENTS = frozenset(
    {
        "message.user",
        "delta.message_start",
        "delta.text_append",
        "delta.message_done",
        "message.assistant",
    }
)


def _clean_text(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = _BIDI_ISOLATE_RE.sub("", raw)
    if cleaned == "null":
        return ""
    return cleaned.strip()


def _as_dict(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return None
        if isinstance(parsed, dict):
            return parsed
    return None


def _opt_str(mapping: dict[str, Any] | None, key: str) -> str:
    if not mapping:
        return ""
    val = mapping.get(key)
    return val if isinstance(val, str) else ""


def _transcription_text(payload: dict[str, Any]) -> str | None:
    display = payload.get("display_text")
    if not isinstance(display, str):
        return None
    cleaned = display.split("\n[file:", 1)[0].strip()
    if not cleaned or cleaned == "[Voice note]":
        return None
    return cleaned


def extract_user_transcript(history: dict[str, Any], message_id: str) -> str | None:
    """从 /chat/history 结果中提取与确认 user message_id 严格匹配的语音转写文本。"""
    if not message_id or not message_id.strip():
        return None
    if not history.get("ok"):
        return None
    result = history.get("result")
    if not isinstance(result, dict):
        return None
    events = result.get("chat_events")
    if not isinstance(events, list):
        return None
    for item in events:
        if not isinstance(item, dict):
            continue
        if item.get("event_name") != "message.user" or item.get("message_id") != message_id:
            continue
        text = _transcription_text(item)
        if text is not None:
            return text
    return None


def extract_reply_text(payload: dict[str, Any]) -> str:
    """按 display_text -> content -> transcript.messages 优先级抽取助手回复全文。"""
    for key in ("display_text", "content"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val
    transcript = payload.get("transcript")
    if not isinstance(transcript, dict):
        return ""
    messages = transcript.get("messages")
    if not isinstance(messages, list):
        return ""
    parts: list[str] = []
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        blocks = msg.get("content")
        if not isinstance(blocks, list):
            continue
        block_texts: list[str] = []
        for blk in blocks:
            if isinstance(blk, dict) and blk.get("type") == "text":
                txt = blk.get("text")
                if isinstance(txt, str):
                    block_texts.append(txt)
        joined = "".join(block_texts)
        if joined:
            parts.append(joined)
    return "\n\n".join(parts)


class ReplyTracker:
    """将 /chat/subscribe NDJSON 实时事件精确绑定到已确认用户轮次并识别外部主动推送。"""

    def __init__(
        self,
        *,
        on_reply: Callable[[str, str, bool], None],
        on_user_transcript: Callable[[str], None] | None = None,
        on_outside: Callable[[str, str, bool], None] | None = None,
        on_options: Callable[[str, str, list[str]], None] | None = None,
        on_activity: Callable[[str, str], None] | None = None,
        on_images: Callable[[str, list[str]], None] | None = None,
        on_extra: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self._on_reply = on_reply
        self._on_user_transcript = on_user_transcript
        self._on_outside = on_outside
        self._on_options = on_options
        self._on_activity = on_activity
        self._on_images = on_images
        self._on_extra = on_extra

        self._active = False
        self._acked = False
        self.last_seq: int = 0
        self.user_message_id: str | None = None
        self._user_ids: set[str] = set()
        self._message_ids: set[str] = set()
        self._finished: set[str] = set()
        self._lengths: dict[str, int] = {}
        self._pending: list[dict[str, Any]] = []
        self._user_text: str | None = None

        self._options_seen: set[str] = set()
        self._cards_seen: set[str] = set()
        self._images_seen: set[str] = set()
        self._outside_seen: set[str] = set()

    def begin(self) -> None:
        """开启新一轮用户对话等待窗口（在发 /chat/stream 前调用）。"""
        self._active = True
        self._acked = False
        self.user_message_id = None
        self._user_text = None
        self._user_ids.clear()
        self._message_ids.clear()
        self._finished.clear()
        self._lengths.clear()
        self._pending.clear()

    def cancel(self) -> None:
        """取消当前轮次并清空早到缓存。"""
        self._active = False
        self._pending.clear()

    def end_turn(self) -> None:
        """正常结束当前活跃轮次，恢复非活跃态以接收后续无父消息的主动外推提醒。"""
        self._active = False
        self._pending.clear()

    def ack(self, ack_json_text: str) -> None:
        """喂入 /chat/stream 响应 JSON，确认本轮 message_id 并回放早到分片。"""
        try:
            data = json.loads(ack_json_text)
        except json.JSONDecodeError as exc:
            raise MuseProtocolError(f"/chat/stream 确认响应 JSON 非法: {exc}") from exc
        if not isinstance(data, dict):
            raise MuseProtocolError("/chat/stream 确认响应必须为对象")
        payload = data.get("result") if isinstance(data.get("result"), dict) else data
        msg_id = _opt_str(payload, "message_id").strip()
        self.user_message_id = msg_id or None
        for key in ("message_id", "reply_to_message_id"):
            val = _opt_str(payload, key).strip()
            if val:
                self._user_ids.add(val)
        if not self._user_ids:
            raise MuseProtocolError("missing turn acknowledgement")
        self._acked = True
        buffered = list(self._pending)
        self._pending.clear()
        for item in buffered:
            self._deliver(item)

    def feed_event(self, line: str) -> None:
        """喂入一条 /chat/subscribe NDJSON 行。"""
        if not line or not line.strip():
            return
        try:
            data = json.loads(line)
        except json.JSONDecodeError as exc:
            raise MuseProtocolError("invalid subscription event") from exc
        if not isinstance(data, dict) or data.get("type") != "event":
            return

        event_name = _opt_str(data, "event")
        raw_seq = data.get("seq", 0)
        seq = raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else 0
        stored = event_name in _STORED_EVENTS
        if seq > 0 and seq <= self.last_seq and not stored:
            return
        if seq > self.last_seq:
            self.last_seq = seq

        payload = data.get("payload")
        payload_dict = payload if isinstance(payload, dict) else None

        if event_name == "agent.status" and payload_dict is not None:
            activity_code = _opt_str(payload_dict, "activity_code").strip()
            detail = _clean_text(payload_dict.get("activity_detail")) or _clean_text(
                payload_dict.get("activity_text")
            )
            if activity_code and self._on_activity is not None:
                self._on_activity(activity_code, detail if activity_code == "working" else "")
            if self._on_extra is not None:
                self._on_extra(
                    "status",
                    {"text": detail if activity_code == "working" else "", "code": activity_code},
                )

        if event_name in {"message.assistant", "delta.message_done"} and payload_dict is not None:
            self._extract_cards(payload_dict)

        if event_name == "delta.presentation":
            if payload_dict is not None:
                self._handle_presentation(payload_dict)
            return

        if not self._active:
            self._handle_outside(data)
            return

        if not self._acked:
            if len(self._pending) >= MAX_EARLY_EVENTS:
                raise MuseProtocolError("too many early events")
            self._pending.append(data)
        else:
            self._deliver(data)

    def _deliver(self, data: dict[str, Any]) -> None:
        event_name = _opt_str(data, "event")
        if event_name not in _TURN_EVENTS:
            return
        payload = data.get("payload")
        if not isinstance(payload, dict):
            return

        msg_id = (
            _opt_str(payload, "message_id").strip()
            or _opt_str(data, "message_id").strip()
            or _opt_str(payload, "id").strip()
        )
        if event_name == "message.user":
            if msg_id == self.user_message_id:
                transcript = _transcription_text(payload)
                if transcript is not None and transcript != self._user_text:
                    self._user_text = transcript
                    if self._on_user_transcript is not None:
                        self._on_user_transcript(transcript)
            return

        parent = (
            _opt_str(payload, "reply_to_message_id").strip()
            or _opt_str(payload, "parent_message_id").strip()
        )
        if not msg_id or msg_id in self._finished:
            return
        if msg_id not in self._message_ids:
            if parent and parent not in self._user_ids and parent not in self._message_ids:
                self._handle_outside(data)
                return
            if len(self._message_ids) >= MAX_REPLY_MESSAGES:
                raise MuseProtocolError("too many reply messages")
            self._message_ids.add(msg_id)

        if event_name == "delta.text_append":
            text = _opt_str(payload, "text")
            self._lengths[msg_id] = self._lengths.get(msg_id, 0) + len(text)
            self._on_reply(msg_id, text, False)

        is_done = event_name == "delta.message_done" or (
            event_name == "message.assistant" and payload.get("display_text_ready") is not False
        )
        if is_done:
            text = extract_reply_text(payload)
            self._extract_options(payload, msg_id)
            if not text and self._lengths.get(msg_id, 0) == 0:
                return
            self._finished.add(msg_id)
            self._on_reply(msg_id, text, True)

    def _handle_outside(self, data: dict[str, Any]) -> None:
        event_name = _opt_str(data, "event")
        payload = data.get("payload")
        if not isinstance(payload, dict):
            return
        is_done = event_name == "delta.message_done" or (
            event_name == "message.assistant" and payload.get("display_text_ready") is not False
        )
        if not is_done:
            return
        msg_id = (
            _opt_str(payload, "message_id").strip()
            or _opt_str(data, "message_id").strip()
            or _opt_str(payload, "id").strip()
        )
        if (
            not msg_id
            or msg_id in self._finished
            or msg_id in self._message_ids
            or msg_id in self._outside_seen
        ):
            return
        if len(self._outside_seen) >= MAX_OUTSIDE_SEEN:
            self._outside_seen.clear()
        self._outside_seen.add(msg_id)

        text = extract_reply_text(payload)
        self._extract_options(payload, msg_id)
        parent = (
            _opt_str(payload, "reply_to_message_id").strip()
            or _opt_str(payload, "parent_message_id").strip()
        )
        if text and self._on_outside is not None:
            self._on_outside(msg_id, text, not bool(parent))

    def _extract_options(self, payload: dict[str, Any], message_id: str) -> None:
        widgets = payload.get("widgets")
        if not isinstance(widgets, list):
            return
        for widget in reversed(widgets):
            if not isinstance(widget, dict) or widget.get("kind") != "option":
                continue
            widget_id = _opt_str(widget, "widget_id").strip() or _opt_str(widget, "id").strip()
            data_node = _as_dict(widget.get("data"))
            if not widget_id or data_node is None:
                continue
            options_list = data_node.get("options")
            if not isinstance(options_list, list):
                continue
            option_actions = data_node.get("option_actions")
            if isinstance(option_actions, list) and len(option_actions) > 0:
                continue
            labels = [
                item for item in options_list if isinstance(item, str) and bool(item.strip())
            ]
            if (
                not labels
                or len(labels) > 8
                or len(labels) != len(options_list)
                or len(set(labels)) != len(labels)
            ):
                continue
            state_node = _as_dict(widget.get("state"))
            state_inner = _as_dict(state_node.get("data")) if state_node else None
            chosen = _opt_str(state_inner or state_node, "selectedText").strip()
            seen_key = f"{message_id}/{widget_id}"
            if chosen or seen_key in self._options_seen:
                return
            self._options_seen.add(seen_key)
            if self._on_options is not None:
                self._on_options(message_id, widget_id, labels)
            return

    def _extract_cards(self, payload: dict[str, Any], suffix: str = "") -> None:
        widgets = payload.get("widgets")
        if not isinstance(widgets, list) or self._on_extra is None:
            return
        for widget in widgets:
            if not isinstance(widget, dict):
                continue
            kind = _opt_str(widget, "kind")
            if kind == "option":
                continue
            wid = _opt_str(widget, "widget_id").strip() or _opt_str(widget, "id").strip()
            card_key = f"{wid}{suffix}"
            if not wid or card_key in self._cards_seen:
                continue
            self._cards_seen.add(card_key)
            data_node = _as_dict(widget.get("data"))
            hotels = data_node.get("hotels") if data_node else None
            text = ""
            if kind == "hotel_results" and isinstance(hotels, list) and hotels:
                assert data_node is not None
                trip = _as_dict(data_node.get("trip")) or {}
                attr = _as_dict(data_node.get("attribution")) or {}
                head_parts = [
                    _clean_text(attr.get("title")),
                    f"Hotels in {_clean_text(data_node.get('location'))}".strip(),
                ]
                head = " · ".join(p for p in head_parts if p and p != "Hotels in")
                dates = " to ".join(
                    p
                    for p in (
                        _clean_text(trip.get("check_in")),
                        _clean_text(trip.get("check_out")),
                    )
                    if p
                )
                row_lines: list[str] = []
                for hotel in hotels:
                    if not isinstance(hotel, dict):
                        continue
                    price = _as_dict(hotel.get("total_price")) or {}
                    amount_raw = _clean_text(price.get("amount"))
                    currency = _clean_text(price.get("currency"))
                    price_str = ""
                    if amount_raw:
                        prefix = "$" if currency == "USD" else (f"{currency} " if currency else "")
                        price_str = f"{prefix}{amount_raw} total"
                    detail_line = " · ".join(
                        p for p in (_clean_text(hotel.get("room_name")), price_str) if p
                    )
                    row_lines.append(f"**{_clean_text(hotel.get('name'))}**\n{detail_line}".strip())
                text = "\n".join(p for p in (head, dates, "\n\n".join(row_lines)) if p)
            else:
                text = _clean_text(widget.get("fallback_text")) or _clean_text(
                    data_node.get("fallback_text") if data_node else ""
                )
            if text:
                self._on_extra("card", {"id": card_key, "text": text})

    def _handle_presentation(self, payload: dict[str, Any]) -> None:
        data_node = _as_dict(payload.get("data"))
        pres_id = _opt_str(payload, "id").strip() or _opt_str(payload, "message_id").strip()
        if payload.get("kind") == "browser_task" and data_node is not None:
            if self._on_extra is not None:
                site = _as_dict(data_node.get("current_site")) or _as_dict(
                    data_node.get("latest_tab")
                )
                shot = _as_dict(data_node.get("latest_screenshot"))
                self._on_extra(
                    "browser",
                    {
                        "id": pres_id,
                        "title": _clean_text(data_node.get("activity_title"))
                        or _clean_text(payload.get("display_text")),
                        "state": _opt_str(data_node, "display_state"),
                        "domain": _clean_text(site.get("domain") if site else ""),
                        "url": _clean_text(site.get("url") if site else ""),
                        "shot": _clean_text(shot.get("url") if shot else ""),
                    },
                )
            return

        paths: list[str] = []
        images = data_node.get("images") if data_node else None
        if isinstance(images, list):
            for img in images:
                if isinstance(img, dict):
                    p = _opt_str(img, "path").strip()
                    if p and p != "null" and p not in paths:
                        paths.append(p)
        for candidate in (
            _opt_str(payload, "image_path").strip(),
            _opt_str(data_node, "image_path").strip(),
            _opt_str(data_node, "path").strip(),
        ):
            if candidate and candidate != "null" and candidate not in paths:
                paths.append(candidate)

        if pres_id and paths and pres_id not in self._images_seen:
            self._images_seen.add(pres_id)
            if self._on_images is not None:
                self._on_images(pres_id, paths)


__all__ = [
    "MAX_EARLY_EVENTS",
    "MAX_OUTSIDE_SEEN",
    "MAX_REPLY_MESSAGES",
    "ReplyTracker",
    "extract_reply_text",
    "extract_user_transcript",
]
