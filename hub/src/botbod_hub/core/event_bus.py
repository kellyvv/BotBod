"""BotBod 中枢多播事件总线：多维过滤订阅、有界队列与慢消费者非阻塞保护。"""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from botbod_hub.core.models import HubEvent, OutboundEvent
from botbod_hub.security.redaction import RedactingLogFilter

logger = logging.getLogger(__name__)
if not any(isinstance(f, RedactingLogFilter) for f in logger.filters):
    logger.addFilter(RedactingLogFilter())

OverflowPolicy = Literal["drop_oldest", "drop_newest"]


@dataclass(frozen=True)
class PublishReport:
    """事件总线单次发布后的真实投递与溢出统计报告。"""

    event: HubEvent
    matched_subscribers: int = 0
    matched_node_subscribers: int = 0
    clean_node_deliveries: int = 0
    overflow_node_deliveries: int = 0
    dropped_new_count: int = 0
    dropped_node_new_count: int = 0
    active_node_consumers: int = 0
    evicted_events: tuple[HubEvent, ...] = ()
    callback_invocations: int = 0


class EventSubscription:
    """面向网关或内部组件的独立有界异步事件订阅句柄。"""

    def __init__(
        self,
        bus: EventBus,
        *,
        subscription_id: str,
        node_id: str | None = None,
        session_id: str | None = None,
        bot_id: str | None = None,
        event_types: frozenset[str] | None = None,
        maxsize: int = 256,
        overflow_policy: OverflowPolicy = "drop_oldest",
        is_device_channel: bool = False,
    ) -> None:
        self._bus = bus
        self.subscription_id = subscription_id
        self.node_id = node_id
        self.session_id = session_id
        self.bot_id = bot_id
        self.event_types = event_types
        self.overflow_policy: OverflowPolicy = overflow_policy
        self.is_device_channel: bool = bool(is_device_channel)
        self._queue: asyncio.Queue[HubEvent | None] = asyncio.Queue(maxsize=max(1, maxsize))
        self._lock = threading.RLock()
        self._closed = False
        try:
            self._loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None
        self.delivered_count: int = 0
        self.dropped_count: int = 0
        self.consumed_count: int = 0
        self.active_waiters: int = 0
        self._last_drop_warn_ts: float = 0.0

    @property
    def closed(self) -> bool:
        """订阅句柄是否已关闭。"""
        with self._lock:
            return self._closed

    @property
    def qsize(self) -> int:
        """当前积压未消费事件数。"""
        with self._lock:
            return self._queue.qsize()

    def matches(self, event: HubEvent) -> bool:
        """判断事件是否满足当前订阅的全部非空过滤条件。"""
        if self.node_id is not None and event.node_id != self.node_id:
            return False
        if self.session_id is not None and event.session_id != self.session_id:
            return False
        if self.bot_id is not None and event.bot_id != self.bot_id:
            return False
        if self.event_types is not None and event.event_type not in self.event_types:
            return False
        return True

    def try_deliver_detailed(self, event: HubEvent) -> tuple[bool, bool, bool, HubEvent | None]:
        """非阻塞投递事件并返回 (是否匹配, 是否入队成功, 是否发生队列溢出, 被挤出丢弃的旧事件)。"""
        with self._lock:
            if self._closed or not self.matches(event):
                return False, False, False, None
            try:
                self._queue.put_nowait(event)
                self.delivered_count += 1
                return True, True, False, None
            except asyncio.QueueFull:
                self.dropped_count += 1
                now = time.monotonic()
                if now - self._last_drop_warn_ts >= 5.0:
                    self._last_drop_warn_ts = now
                    logger.warning(
                        "事件订阅队列已满 (sub=%s node=%s policy=%s dropped=%d)",
                        self.subscription_id,
                        self.node_id or "*",
                        self.overflow_policy,
                        self.dropped_count,
                    )
                if self.overflow_policy == "drop_oldest":
                    evicted: HubEvent | None = None
                    try:
                        raw_evicted = self._queue.get_nowait()
                        if isinstance(raw_evicted, HubEvent):
                            evicted = raw_evicted
                    except asyncio.QueueEmpty:
                        return True, False, True, None
                    try:
                        self._queue.put_nowait(event)
                        self.delivered_count += 1
                        return True, True, True, evicted
                    except asyncio.QueueFull:
                        return True, False, True, evicted
                return True, False, True, None

    def try_deliver(self, event: HubEvent) -> bool:
        """非阻塞投递事件；队列满时按溢出策略安全丢弃并计数，绝不阻塞发布方。"""
        _matched, delivered, _overflow, _evicted = self.try_deliver_detailed(event)
        return delivered

    async def get(self, timeout: float | None = None) -> HubEvent:
        """异步拉取下一条事件（可选超时秒数）。"""
        with self._lock:
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                pass
            if self._closed and self._queue.empty():
                raise StopAsyncIteration("事件订阅已关闭")
            self.active_waiters += 1
        try:
            coro = self._queue.get()
            item = await (asyncio.wait_for(coro, timeout=timeout) if timeout is not None else coro)
        finally:
            with self._lock:
                self.active_waiters = max(0, self.active_waiters - 1)
        if item is None:
            raise StopAsyncIteration("事件订阅已关闭")
        with self._lock:
            self.consumed_count += 1
        return item

    def get_nowait(self) -> HubEvent:
        """非阻塞拉取一条事件；空队列或已关闭抛出对应异常。"""
        with self._lock:
            item = self._queue.get_nowait()
            if item is not None:
                self.consumed_count += 1
        if item is None:
            raise StopAsyncIteration("事件订阅已关闭")
        return item

    def _put_close_sentinel(self) -> None:
        """向订阅队列安全注入 None 终结哨兵；队列满时先腾空最旧项。"""
        try:
            self._queue.put_nowait(None)
        except asyncio.QueueFull:
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                self._queue.put_nowait(None)
            except asyncio.QueueFull:
                pass

    def _mark_closed_and_wake(self) -> bool:
        """幂等置关闭态并向消费者事件循环线程安全投递终结哨兵。"""
        with self._lock:
            if self._closed:
                return False
            self._closed = True
            target_loop = self._loop

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if (
            target_loop is not None
            and not target_loop.is_closed()
            and target_loop.is_running()
            and running_loop is not target_loop
        ):
            try:
                target_loop.call_soon_threadsafe(self._put_close_sentinel)
                return True
            except RuntimeError:
                pass

        self._put_close_sentinel()
        return True

    def close(self) -> None:
        """关闭订阅并从总线注销，唤醒阻塞等待中的消费者退出迭代。"""
        if not self._mark_closed_and_wake():
            return
        self._bus.unsubscribe(self.subscription_id)

    def __aiter__(self) -> EventSubscription:
        return self

    async def __anext__(self) -> HubEvent:
        return await self.get()

    async def __aenter__(self) -> EventSubscription:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class _CallbackSubscription:
    def __init__(
        self,
        *,
        callback_id: str,
        handler: Callable[[HubEvent], Awaitable[None] | None],
        node_id: str | None = None,
        session_id: str | None = None,
        bot_id: str | None = None,
        event_types: frozenset[str] | None = None,
    ) -> None:
        self.callback_id = callback_id
        self.handler = handler
        self.node_id = node_id
        self.session_id = session_id
        self.bot_id = bot_id
        self.event_types = event_types

    def matches(self, event: HubEvent) -> bool:
        if self.node_id is not None and event.node_id != self.node_id:
            return False
        if self.session_id is not None and event.session_id != self.session_id:
            return False
        if self.bot_id is not None and event.bot_id != self.bot_id:
            return False
        if self.event_types is not None and event.event_type not in self.event_types:
            return False
        return True


class EventBus:
    """线程安全且非阻塞的统一中枢事件多播总线。"""

    def __init__(
        self,
        *,
        subscriber_queue_size: int = 256,
        overflow_policy: OverflowPolicy = "drop_oldest",
    ) -> None:
        if subscriber_queue_size < 1:
            raise ValueError("subscriber_queue_size 必须大于等于 1")
        self._default_queue_size = subscriber_queue_size
        self._default_overflow_policy: OverflowPolicy = overflow_policy
        self._lock = threading.RLock()
        self._seq: int = 0
        self._subscriptions: dict[str, EventSubscription] = {}
        self._callbacks: dict[str, _CallbackSubscription] = {}
        try:
            self._loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None

    def _capture_running_loop(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        with self._lock:
            self._loop = loop

    def _get_running_target_loop(self) -> asyncio.AbstractEventLoop | None:
        with self._lock:
            loop = self._loop
        if loop is not None and not loop.is_closed() and loop.is_running():
            return loop
        return None

    @property
    def subscriber_count(self) -> int:
        """当前活跃队列订阅者数量。"""
        with self._lock:
            return len(self._subscriptions)

    @property
    def total_dropped_count(self) -> int:
        """所有活跃订阅者累计因队列溢出丢弃的事件数。"""
        with self._lock:
            subs = list(self._subscriptions.values())
        total = 0
        for sub in subs:
            with sub._lock:
                total += sub.dropped_count
        return total

    def subscribe(
        self,
        *,
        node_id: str | None = None,
        session_id: str | None = None,
        bot_id: str | None = None,
        event_types: Iterable[str] | None = None,
        maxsize: int | None = None,
        overflow_policy: OverflowPolicy | None = None,
        is_device_channel: bool = False,
    ) -> EventSubscription:
        """创建一个带多维度过滤器的独立有界事件订阅句柄。"""
        self._capture_running_loop()
        types_set = (
            frozenset(str(item) for item in event_types) if event_types is not None else None
        )
        sub_id = f"sub-{uuid.uuid4().hex[:12]}"
        sub = EventSubscription(
            self,
            subscription_id=sub_id,
            node_id=node_id,
            session_id=session_id,
            bot_id=bot_id,
            event_types=types_set,
            maxsize=self._default_queue_size if maxsize is None else maxsize,
            overflow_policy=(
                self._default_overflow_policy if overflow_policy is None else overflow_policy
            ),
            is_device_channel=is_device_channel,
        )
        with self._lock:
            self._subscriptions[sub_id] = sub
        return sub

    def unsubscribe(self, subscription_id: str) -> bool:
        """注销指定订阅句柄并立即唤醒阻塞等待中的消费者。"""
        with self._lock:
            removed = self._subscriptions.pop(subscription_id, None)
        if removed is not None:
            removed._mark_closed_and_wake()
            return True
        return False

    def add_callback(
        self,
        handler: Callable[[HubEvent], Awaitable[None] | None],
        *,
        node_id: str | None = None,
        session_id: str | None = None,
        bot_id: str | None = None,
        event_types: Iterable[str] | None = None,
    ) -> str:
        """注册内部同步或异步监听回调，返回回调编号以便注销。"""
        self._capture_running_loop()
        types_set = (
            frozenset(str(item) for item in event_types) if event_types is not None else None
        )
        cb_id = f"cb-{uuid.uuid4().hex[:12]}"
        rec = _CallbackSubscription(
            callback_id=cb_id,
            handler=handler,
            node_id=node_id,
            session_id=session_id,
            bot_id=bot_id,
            event_types=types_set,
        )
        with self._lock:
            self._callbacks[cb_id] = rec
        return cb_id

    def remove_callback(self, callback_id: str) -> bool:
        """注销监听回调。"""
        with self._lock:
            return self._callbacks.pop(callback_id, None) is not None

    def _normalize_event(
        self,
        raw: HubEvent | OutboundEvent | Mapping[str, Any],
    ) -> HubEvent:
        if isinstance(raw, HubEvent):
            event = raw
        elif isinstance(raw, OutboundEvent) or isinstance(raw, Mapping):
            event = HubEvent.from_adapter_event(raw)
        else:
            raise TypeError(f"不支持发布该类型事件: {type(raw).__name__}")

        with self._lock:
            self._seq += 1
            seq_val = self._seq
        return event.model_copy(update={"seq": seq_val})

    def publish(self, raw: HubEvent | OutboundEvent | Mapping[str, Any]) -> HubEvent:
        """同步非阻塞广播事件至全部匹配订阅队列（同步回调即时执行，协程回调调度执行）。"""
        event = self._normalize_event(raw)
        with self._lock:
            subs = list(self._subscriptions.values())
            callbacks = list(self._callbacks.values())

        for sub in subs:
            sub.try_deliver(event)

        for cb in callbacks:
            if not cb.matches(event):
                continue
            try:
                outcome = cb.handler(event)
                if inspect.isawaitable(outcome):
                    try:
                        loop = asyncio.get_running_loop()
                        loop.create_task(outcome)  # type: ignore[arg-type]
                    except RuntimeError:
                        target_loop = self._get_running_target_loop()
                        scheduled = False
                        if target_loop is not None:
                            try:
                                if inspect.iscoroutine(outcome):
                                    asyncio.run_coroutine_threadsafe(outcome, target_loop)
                                else:
                                    async def _await_cb(
                                        awaitable: Awaitable[Any] = outcome,
                                    ) -> None:
                                        await awaitable

                                    asyncio.run_coroutine_threadsafe(_await_cb(), target_loop)
                                scheduled = True
                            except RuntimeError:
                                scheduled = False
                        if not scheduled:
                            if inspect.iscoroutine(outcome):
                                outcome.close()
                            logger.debug(
                                "当前无运行中事件循环，已安全清理异步回调 %s",
                                cb.callback_id,
                            )
            except Exception as exc:  # noqa: BLE001
                logger.warning("事件总线回调 %s 执行异常已隔离: %s", cb.callback_id, exc)

        return event

    async def apublish_with_report(
        self, raw: HubEvent | OutboundEvent | Mapping[str, Any]
    ) -> PublishReport:
        """异步广播事件并返回精准的订阅投递、溢出丢弃及被挤出事件报告。"""
        self._capture_running_loop()
        event = self._normalize_event(raw)
        with self._lock:
            subs = list(self._subscriptions.values())
            callbacks = list(self._callbacks.values())

        matched_subscribers = 0
        matched_node_subscribers = 0
        clean_node_deliveries = 0
        overflow_node_deliveries = 0
        dropped_new_count = 0
        dropped_node_new_count = 0
        active_node_consumers = 0
        evicted_events: list[HubEvent] = []

        for sub in subs:
            matched, enqueued, overflowed, evicted = sub.try_deliver_detailed(event)
            if not matched:
                continue
            matched_subscribers += 1
            is_node_sub = event.node_id is not None and sub.node_id == event.node_id
            if is_node_sub:
                matched_node_subscribers += 1
                if sub.is_device_channel or sub.consumed_count > 0 or sub.active_waiters > 0:
                    active_node_consumers += 1
                if overflowed:
                    overflow_node_deliveries += 1
                elif enqueued:
                    clean_node_deliveries += 1
                if not enqueued:
                    dropped_node_new_count += 1
            if not enqueued:
                dropped_new_count += 1
            if evicted is not None:
                evicted_events.append(evicted)

        callback_invocations = 0
        for cb in callbacks:
            if not cb.matches(event):
                continue
            callback_invocations += 1
            try:
                outcome = cb.handler(event)
                if inspect.isawaitable(outcome):
                    await outcome
            except Exception as exc:  # noqa: BLE001
                logger.warning("事件总线异步回调 %s 执行异常已隔离: %s", cb.callback_id, exc)

        return PublishReport(
            event=event,
            matched_subscribers=matched_subscribers,
            matched_node_subscribers=matched_node_subscribers,
            clean_node_deliveries=clean_node_deliveries,
            overflow_node_deliveries=overflow_node_deliveries,
            dropped_new_count=dropped_new_count,
            dropped_node_new_count=dropped_node_new_count,
            active_node_consumers=active_node_consumers,
            evicted_events=tuple(evicted_events),
            callback_invocations=callback_invocations,
        )

    async def apublish(self, raw: HubEvent | OutboundEvent | Mapping[str, Any]) -> HubEvent:
        """异步广播事件：非阻塞投递队列订阅者并逐一安全等待匹配的异步回调。"""
        report = await self.apublish_with_report(raw)
        return report.event

    def close_all(self) -> None:
        """关闭所有队列订阅句柄并清空回调注册表。"""
        with self._lock:
            subs = list(self._subscriptions.values())
            self._callbacks.clear()
        for sub in subs:
            sub.close()


__all__ = [
    "EventBus",
    "EventSubscription",
    "OverflowPolicy",
    "PublishReport",
]
