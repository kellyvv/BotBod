"""BotBod 双向 MCP 语音收件箱与实时信道广播器（只收用户主动发话，零远程静默开麦）。"""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

_MAX_INBOX_MESSAGES = 512


@dataclass
class VoiceInboxMessage:
    """硬件用户主动按侧键说出并转写后的单条语音信箱消息。"""

    message_id: str
    bot_id: str
    node_id: str
    session_id: str
    turn_id: str
    task_id: str
    text: str
    created_at_ms: int = field(default_factory=lambda: int(time.time() * 1000))
    acked: bool = False
    replied: bool = False
    reply_text: str = ""
    replied_at_ms: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "message_id": self.message_id,
            "bot_id": self.bot_id,
            "node_id": self.node_id,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "task_id": self.task_id,
            "text": self.text,
            "created_at_ms": self.created_at_ms,
            "acked": self.acked,
            "replied": self.replied,
            "reply_text": self.reply_text,
            "replied_at_ms": self.replied_at_ms,
        }


ReplyCallback = Callable[[VoiceInboxMessage, str], Awaitable[None] | None]
MessageListener = Callable[[VoiceInboxMessage], Any]


class HardwareVoiceInbox:
    """线程/协程安全的硬件语音信箱：供纯 MCP 客户端监听及 Claude Code Channels 实时推送。"""

    def __init__(self, *, max_messages: int = _MAX_INBOX_MESSAGES) -> None:
        self._max_messages = max(32, int(max_messages))
        self._lock = threading.RLock()
        self._messages: OrderedDict[str, VoiceInboxMessage] = OrderedDict()
        # 挂起等待新消息的阻塞监听器：(loop, queue, bot_filter, node_filter)
        self._subscribers: list[
            tuple[
                asyncio.AbstractEventLoop, asyncio.Queue[VoiceInboxMessage], str | None, str | None
            ]
        ] = []
        # 按 bot_id 注册回复完成回调，用于通知 MpcBidirectionalDriver 完成对应任务
        self._reply_callbacks: dict[str, ReplyCallback] = {}
        # 同步只读入箱监听器（供 MCP 2.0 Events 等下游事件引擎实时订阅）
        self._message_listeners: list[MessageListener] = []

    def add_message_listener(self, listener: MessageListener) -> None:
        """注册新语音消息入箱监听器（幂等去重）。"""
        with self._lock:
            if listener not in self._message_listeners:
                self._message_listeners.append(listener)

    def remove_message_listener(self, listener: MessageListener) -> None:
        """注销新语音消息入箱监听器。"""
        with self._lock:
            try:
                self._message_listeners.remove(listener)
            except ValueError:
                pass

    def register_reply_callback(self, bot_id: str, callback: ReplyCallback) -> None:
        with self._lock:
            self._reply_callbacks[bot_id] = callback

    def unregister_reply_callback(self, bot_id: str) -> None:
        with self._lock:
            self._reply_callbacks.pop(bot_id, None)

    def has_active_waiter(
        self,
        *,
        bot_id: str | None = None,
        node_id: str | None = None,
    ) -> bool:
        """只读检测是否存在活跃等待语音的 MCP 客户端（含 wait_for_voice 与 SSE 订阅）。"""
        clean_bot = bot_id.strip() if isinstance(bot_id, str) and bot_id.strip() else None
        clean_node = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        with self._lock:
            for loop, _queue, bot_filter, node_filter in self._subscribers:
                if loop.is_closed():
                    continue
                if clean_bot and bot_filter and bot_filter != clean_bot:
                    continue
                if clean_node and node_filter and node_filter != clean_node:
                    continue
                return True
            return False

    def push_message(
        self,
        *,
        bot_id: str,
        node_id: str,
        session_id: str,
        turn_id: str,
        task_id: str,
        text: str,
        message_id: str | None = None,
    ) -> VoiceInboxMessage:
        """写入一条硬件用户主动发出的语音文本并立即唤醒全部匹配的订阅者。"""
        clean_text = (text or "").strip()
        msg = VoiceInboxMessage(
            message_id=message_id or f"vin-{uuid.uuid4().hex[:14]}",
            bot_id=bot_id.strip(),
            node_id=node_id.strip(),
            session_id=session_id.strip() or f"sess-{node_id}-{bot_id}",
            turn_id=turn_id.strip() or f"turn-{uuid.uuid4().hex[:8]}",
            task_id=task_id.strip() or f"mcpb-{uuid.uuid4().hex[:12]}",
            text=clean_text,
        )
        with self._lock:
            self._messages[msg.message_id] = msg
            while len(self._messages) > self._max_messages:
                self._messages.popitem(last=False)
            subs_snapshot = list(self._subscribers)
            listeners_snapshot = list(self._message_listeners)

        for loop, queue, bot_filter, node_filter in subs_snapshot:
            if bot_filter and bot_filter != msg.bot_id:
                continue
            if node_filter and node_filter != msg.node_id:
                continue
            if loop.is_closed():
                continue
            try:
                loop.call_soon_threadsafe(self._safe_put_nowait, queue, msg)
            except RuntimeError:
                pass

        for listener in listeners_snapshot:
            try:
                listener(msg)
            except Exception:  # noqa: BLE001
                pass
        return msg

    @staticmethod
    def _safe_put_nowait(queue: asyncio.Queue[VoiceInboxMessage], msg: VoiceInboxMessage) -> None:
        try:
            queue.put_nowait(msg)
        except asyncio.QueueFull:
            pass

    def get_message(self, message_id: str) -> VoiceInboxMessage | None:
        with self._lock:
            return self._messages.get(message_id)

    def find_reply_target(
        self,
        *,
        message_id: str | None = None,
        bot_id: str | None = None,
        node_id: str | None = None,
        prefer_single_acked: bool = False,
    ) -> VoiceInboxMessage | None:
        """只读定位即将被回复的语音信箱消息：存在多条未回复消息且未指定编号时拒绝盲选；
        当开启 prefer_single_acked 且仅有一条已领取未回复消息时精准命中该消息。"""
        clean_bot = bot_id.strip() if isinstance(bot_id, str) and bot_id.strip() else None
        clean_node = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        with self._lock:
            if message_id and message_id.strip():
                msg = self._messages.get(message_id.strip())
                if msg is None:
                    return None
                if clean_bot and msg.bot_id != clean_bot:
                    return None
                if clean_node and msg.node_id != clean_node:
                    return None
                return msg
            candidates: list[VoiceInboxMessage] = []
            for msg in self._messages.values():
                if clean_bot and msg.bot_id != clean_bot:
                    continue
                if clean_node and msg.node_id != clean_node:
                    continue
                if not msg.replied:
                    candidates.append(msg)
            if len(candidates) == 1:
                return candidates[0]
            if prefer_single_acked and len(candidates) > 1:
                acked_candidates = [m for m in candidates if m.acked]
                if len(acked_candidates) == 1:
                    return acked_candidates[0]
            return None

    def count_pending_reply_targets(
        self,
        *,
        bot_id: str | None = None,
        node_id: str | None = None,
    ) -> int:
        """统计符合过滤条件且尚未回复的语音消息数量，便于调用方识别歧义。"""
        clean_bot = bot_id.strip() if isinstance(bot_id, str) and bot_id.strip() else None
        clean_node = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        with self._lock:
            return sum(
                1
                for msg in self._messages.values()
                if (not clean_bot or msg.bot_id == clean_bot)
                and (not clean_node or msg.node_id == clean_node)
                and not msg.replied
            )

    def list_messages(
        self,
        *,
        bot_id: str | None = None,
        node_id: str | None = None,
        unread_only: bool = True,
        limit: int = 20,
        mark_acked: bool = False,
    ) -> list[dict[str, Any]]:
        """按过滤条件读取信箱消息列表（新消息按时间先后排序返回）。"""
        clean_bot = bot_id.strip() if isinstance(bot_id, str) and bot_id.strip() else None
        clean_node = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        bounded_limit = max(1, min(100, int(limit)))
        with self._lock:
            matched: list[VoiceInboxMessage] = []
            for msg in self._messages.values():
                if clean_bot and msg.bot_id != clean_bot:
                    continue
                if clean_node and msg.node_id != clean_node:
                    continue
                if unread_only and (msg.replied or msg.acked):
                    continue
                matched.append(msg)
            selected = matched[-bounded_limit:]
            if mark_acked:
                for item in selected:
                    item.acked = True
            return [item.to_dict() for item in selected]

    async def wait_for_message(
        self,
        *,
        bot_id: str | None = None,
        node_id: str | None = None,
        timeout_s: float = 25.0,
        mark_acked: bool = True,
    ) -> dict[str, Any] | None:
        """若已有未读消息立即返回最早一条；否则阻塞等待直到新语音到来或超时。"""
        clean_bot = bot_id.strip() if isinstance(bot_id, str) and bot_id.strip() else None
        clean_node = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        bounded_timeout = max(0.05, min(55.0, float(timeout_s)))

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[VoiceInboxMessage] = asyncio.Queue(maxsize=32)
        sub_entry = (loop, queue, clean_bot, clean_node)

        with self._lock:
            for msg in self._messages.values():
                if clean_bot and msg.bot_id != clean_bot:
                    continue
                if clean_node and msg.node_id != clean_node:
                    continue
                if not msg.replied and not msg.acked:
                    if mark_acked:
                        msg.acked = True
                    return msg.to_dict()
            self._subscribers.append(sub_entry)

        try:
            arrived = await asyncio.wait_for(queue.get(), timeout=bounded_timeout)
            with self._lock:
                if mark_acked:
                    arrived.acked = True
                return arrived.to_dict()
        except TimeoutError:
            return None
        finally:
            with self._lock:
                try:
                    self._subscribers.remove(sub_entry)
                except ValueError:
                    pass

    def subscribe_queue(
        self,
        *,
        bot_id: str | None = None,
        node_id: str | None = None,
    ) -> tuple[asyncio.Queue[VoiceInboxMessage], Callable[[], None]]:
        """为 SSE 推送桥接器创建持久实时队列订阅句柄。"""
        clean_bot = bot_id.strip() if isinstance(bot_id, str) and bot_id.strip() else None
        clean_node = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[VoiceInboxMessage] = asyncio.Queue(maxsize=128)
        entry = (loop, queue, clean_bot, clean_node)
        with self._lock:
            self._subscribers.append(entry)

        def _close() -> None:
            with self._lock:
                try:
                    self._subscribers.remove(entry)
                except ValueError:
                    pass

        return queue, _close

    async def mark_replied(
        self,
        *,
        message_id: str | None = None,
        bot_id: str | None = None,
        node_id: str | None = None,
        reply_text: str,
    ) -> VoiceInboxMessage | None:
        """标记目标语音消息已完成回复，并触发对应双向 MCP 驱动收尾任务。"""
        target: VoiceInboxMessage | None = None
        cb: ReplyCallback | None = None
        clean_bot = bot_id.strip() if isinstance(bot_id, str) and bot_id.strip() else None
        clean_node = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        with self._lock:
            if message_id and message_id.strip():
                candidate = self._messages.get(message_id.strip())
                if candidate is not None:
                    if (not clean_bot or candidate.bot_id == clean_bot) and (
                        not clean_node or candidate.node_id == clean_node
                    ):
                        target = candidate
            else:
                # 未指定 message_id 时仅待回复消息唯一才自动匹配，存在多条歧义时禁止盲选
                candidates = [
                    msg
                    for msg in self._messages.values()
                    if (not clean_bot or msg.bot_id == clean_bot)
                    and (not clean_node or msg.node_id == clean_node)
                    and not msg.replied
                ]
                if len(candidates) == 1:
                    target = candidates[0]
            if target is not None:
                target.acked = True
                target.replied = True
                target.reply_text = (reply_text or "").strip()
                target.replied_at_ms = int(time.time() * 1000)
                cb = self._reply_callbacks.get(target.bot_id)

        if target is not None and cb is not None:
            res = cb(target, reply_text)
            if asyncio.iscoroutine(res):
                await res
        return target


__all__ = ["HardwareVoiceInbox", "VoiceInboxMessage"]
