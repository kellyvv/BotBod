"""第 5 层白盒对抗：HubCore 异步派发/取消竞态与 EventBus 生命期挂死测试。"""

from __future__ import annotations

import asyncio
import concurrent.futures
import gc
import warnings
from typing import Any

import pytest
from botbod_adapter_sdk.models import (
    CancelAck,
    CancelFinalState,
    DispatchAck,
    DispatchTaskStatus,
    HealthState,
    HealthStatus,
    TurnContext,
)
from botbod_hub.core.event_bus import EventBus
from botbod_hub.core.hub_core import HubCore
from botbod_hub.core.models import HubEvent, TurnModality, TurnRequest

from .conftest import build_test_device_input


class _SlowCancelTrackBot:
    def __init__(self, bot_id: str, started: asyncio.Event, gate: asyncio.Event) -> None:
        self.bot_id = bot_id
        self._started = started
        self._gate = gate
        self.cancelled_tasks: list[str] = []

    async def subscribe_events(self, _sink: Any) -> None:
        return None

    async def dispatch_turn(self, _ctx: TurnContext, _items: Any = ()) -> DispatchAck:
        self._started.set()
        await self._gate.wait()
        return DispatchAck(
            accepted=True,
            task_id="slow-orphan-task-1",
            status=DispatchTaskStatus.RUNNING,
            accepted_at_ms=1,
        )

    async def cancel_task(self, task_id: str) -> CancelAck:
        self.cancelled_tasks.append(task_id)
        return CancelAck(task_id=task_id, cancelled=True, final_state=CancelFinalState.CANCELLED)

    async def submit_approval(self, approval_id: str, _decision: Any) -> dict[str, Any]:
        return {"accepted": True, "approval_id": approval_id}

    async def open_voice_stream(self, _session: Any) -> Any:
        raise NotImplementedError("voice unsupported")

    async def health_check(self) -> HealthStatus:
        return HealthStatus(healthy=True, status=HealthState.HEALTHY, latency_ms=1.0)


class _FastIdleBot:
    def __init__(self, bot_id: str) -> None:
        self.bot_id = bot_id
        self.cancelled_tasks: list[str] = []

    async def subscribe_events(self, _sink: Any) -> None:
        return None

    async def dispatch_turn(self, ctx: TurnContext, _items: Any = ()) -> DispatchAck:
        return DispatchAck(
            accepted=True,
            task_id=f"fast-{ctx.turn_id}",
            status=DispatchTaskStatus.COMPLETED,
            accepted_at_ms=1,
        )

    async def cancel_task(self, task_id: str) -> CancelAck:
        self.cancelled_tasks.append(task_id)
        return CancelAck(task_id=task_id, cancelled=True, final_state=CancelFinalState.CANCELLED)

    async def submit_approval(self, approval_id: str, _decision: Any) -> dict[str, Any]:
        return {"accepted": True, "approval_id": approval_id}

    async def open_voice_stream(self, _session: Any) -> Any:
        raise NotImplementedError("voice unsupported")

    async def health_check(self) -> HealthStatus:
        return HealthStatus(healthy=True, status=HealthState.HEALTHY, latency_ms=1.0)


@pytest.mark.asyncio
async def test_cancel_turn_during_slow_dispatch_and_bot_switch_does_not_leak_orphan(
    started_hub: HubCore,
) -> None:
    """对抗 M-04：慢派发期间切换默认 Bot 并取消，必须命中原 Bot 并清理孤儿任务。"""
    started_hub.registry.register_or_update(build_test_device_input("node-race-1"))
    disp_started = asyncio.Event()
    allow_finish = asyncio.Event()
    slow_bot = _SlowCancelTrackBot("slow-bot", disp_started, allow_finish)
    other_bot = _FastIdleBot("other-bot")
    started_hub.router.register_adapter("slow-bot", slow_bot, make_default=True)
    started_hub.router.register_adapter("other-bot", other_bot, make_default=False)

    turn_task = asyncio.create_task(
        started_hub.submit_turn(
            TurnRequest(
                turn_id="race-turn-1",
                node_id="node-race-1",
                bot_id="slow-bot",
                modality=TurnModality.TEXT,
                text="slow task",
            )
        )
    )
    await disp_started.wait()
    started_hub.router.switch_bot("node-race-1", "other-bot")

    cancel_res = await started_hub.cancel_turn("node-race-1", "race-turn-1")
    assert cancel_res.bot_id == "slow-bot"
    assert cancel_res.cancelled is True

    allow_finish.set()
    await turn_task
    assert "slow-orphan-task-1" in slow_bot.cancelled_tasks
    assert other_bot.cancelled_tasks == []


@pytest.mark.asyncio
async def test_event_bus_unsubscribe_wakes_blocked_async_iterator() -> None:
    """对抗 M-05(1)：当消费者阻塞于 async for 时调用 unsubscribe，消费者必须立刻优雅退出不挂死。"""
    bus = EventBus()
    sub = bus.subscribe(node_id="node-hang-check")
    next_task = asyncio.create_task(sub.__anext__())
    await asyncio.sleep(0.02)

    assert bus.unsubscribe(sub.subscription_id) is True
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(next_task, timeout=0.5)


def test_event_bus_publish_async_callback_without_loop_closes_coroutine_cleanly() -> None:
    """对抗 M-05(2)：在无运行事件循环线程同步发布事件触发异步回调时，不得泄漏未等待协程警告。"""
    bus = EventBus()

    async def _async_handler(_ev: HubEvent) -> None:
        return None

    bus.add_callback(_async_handler)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(
                bus.publish,
                HubEvent(
                    event_type="agent_status",
                    node_id="node-eb",
                    bot_id="echo-bot",
                    session_id="sess-eb",
                    payload={"state": "idle"},
                ),
            ).result()
        gc.collect()

    leaked = [str(w.message) for w in caught if "was never awaited" in str(w.message)]
    assert leaked == []
