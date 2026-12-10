"""EventBus 多维度订阅过滤、有界慢消费者保护与事件兼容性测试。"""

from __future__ import annotations

import asyncio

from botbod_hub.core import EventBus, HubEvent, OutboundEvent, TerminalState


async def test_event_bus_multidimensional_filtering() -> None:
    """验证按 node_id、session_id、bot_id、event_types 及全局订阅精确路由。"""
    bus = EventBus(subscriber_queue_size=16)
    sub_node1 = bus.subscribe(node_id="n1")
    sub_sess2 = bus.subscribe(session_id="s2")
    sub_all = bus.subscribe()

    bus.publish(
        OutboundEvent.text_delta(
            bot_id="grok-bot",
            session_id="s1",
            node_id="n1",
            text="发给 n1",
            final=True,
        )
    )
    bus.publish(
        {
            "event_type": "agent_status",
            "bot_id": "openai-dots",
            "session_id": "s2",
            "node_id": "n2",
            "ts_ms": 1000,
            "payload": {"state": TerminalState.THINKING.value},
        }
    )

    ev_n1 = await sub_node1.get(timeout=1.0)
    assert ev_n1.node_id == "n1"
    assert ev_n1.payload["text"] == "发给 n1"
    assert sub_node1.qsize == 0

    ev_s2 = await sub_sess2.get(timeout=1.0)
    assert ev_s2.session_id == "s2"
    assert ev_s2.bot_id == "openai-dots"
    assert sub_sess2.qsize == 0

    g1 = await sub_all.get(timeout=1.0)
    g2 = await sub_all.get(timeout=1.0)
    assert g1.seq < g2.seq

    sub_node1.close()
    sub_sess2.close()
    sub_all.close()
    assert bus.subscriber_count == 0


async def test_event_bus_slow_consumer_never_blocks_and_counts_drops() -> None:
    """慢消费者队列满时非阻塞按策略丢弃并计数，健康订阅者零丢失。"""
    bus = EventBus(subscriber_queue_size=2, overflow_policy="drop_oldest")
    slow = bus.subscribe(node_id="n1", maxsize=2, overflow_policy="drop_oldest")
    slow_drop_newest = bus.subscribe(node_id="n1", maxsize=2, overflow_policy="drop_newest")
    fast = bus.subscribe(node_id="n1", maxsize=16)

    for idx in range(5):
        await bus.apublish(
            HubEvent(
                event_type="text_delta",
                node_id="n1",
                bot_id="grok-bot",
                session_id="s1",
                payload={"text": f"msg-{idx}", "final": False},
            )
        )

    assert slow.dropped_count == 3
    assert slow_drop_newest.dropped_count == 3
    assert bus.total_dropped_count == 6
    assert fast.dropped_count == 0

    # drop_oldest 保留最新的两条 msg-3, msg-4
    slow_items = [slow.get_nowait().payload["text"] for _ in range(2)]
    assert slow_items == ["msg-3", "msg-4"]

    # drop_newest 保留最早的两条 msg-0, msg-1
    newest_items = [slow_drop_newest.get_nowait().payload["text"] for _ in range(2)]
    assert newest_items == ["msg-0", "msg-1"]

    fast_items = [await asyncio.wait_for(fast.get(), timeout=0.5) for _ in range(5)]
    assert len(fast_items) == 5

    bus.close_all()


async def test_event_bus_multithread_concurrent_publish_and_drop_consistency() -> None:
    """回归 9：8 线程并发高频 publish 验证线程安全锁、序号单调与投递丢弃计数一致性。"""
    import threading

    bus = EventBus(subscriber_queue_size=4096)
    fast = bus.subscribe(node_id="n-mt", maxsize=4096)
    slow = bus.subscribe(node_id="n-mt", maxsize=32, overflow_policy="drop_newest")

    num_threads = 8
    per_thread = 300
    errors: list[BaseException] = []
    barrier = threading.Barrier(num_threads)

    def _worker(tid: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            for idx in range(per_thread):
                bus.publish(
                    HubEvent(
                        event_type="text_delta",
                        node_id="n-mt",
                        bot_id="grok-bot",
                        session_id=f"s-{tid}",
                        payload={"text": f"{tid}-{idx}", "final": False},
                    )
                )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert not errors
    total_events = num_threads * per_thread
    assert fast.qsize == total_events
    assert fast.delivered_count == total_events
    assert fast.dropped_count == 0
    assert slow.qsize == 32
    assert slow.delivered_count == 32
    assert slow.dropped_count == total_events - 32
    assert bus.total_dropped_count == total_events - 32

    bus.close_all()
