"""TtsStreamStore 缓存管理、404 检查、8 MiB 防护与毫秒级打断清空测试。"""

from __future__ import annotations

import asyncio

import pytest

from botbod_hub.media import (
    MAX_TTS_STREAM_BYTES,
    MediaErrorCode,
    MediaPipeline,
    MediaPipelineError,
    TtsStreamStore,
)


async def test_tts_store_missing_404_and_8mib_limit() -> None:
    """未知或已删除 message_id 必须抛出 404 TTS_MESSAGE_NOT_FOUND，超 8 MiB 必须拒绝。"""
    store = TtsStreamStore()
    with pytest.raises(MediaPipelineError) as exc_404:
        store.get_entry("nonexistent-tts-msg-9999")
    assert exc_404.value.code == MediaErrorCode.TTS_MESSAGE_NOT_FOUND
    assert exc_404.value.http_status == 404

    with pytest.raises(MediaPipelineError) as exc_limit:
        await store.put_bytes("too-big", b"\x00" * (MAX_TTS_STREAM_BYTES + 1))
    assert exc_limit.value.code == MediaErrorCode.PAYLOAD_TOO_LARGE


async def test_tts_store_ttl_expiration() -> None:
    """超过 TTL 的流条目自动清理，再次访问返回 404。"""
    store = TtsStreamStore(ttl_s=1.0)
    entry = store.register_stream("ttl-msg", ttl_s=0.05)
    await store.append_chunk(entry, b"abc")
    await store.mark_completed(entry)
    assert store.get_entry("ttl-msg").total_bytes == 3
    await asyncio.sleep(0.08)
    with pytest.raises(MediaPipelineError) as expired_exc:
        store.get_entry("ttl-msg")
    assert expired_exc.value.code == MediaErrorCode.TTS_MESSAGE_NOT_FOUND


async def test_tts_store_concurrent_streaming_and_instant_interrupt() -> None:
    """模拟流式合成过程中触发打断，立即清空缓冲区、取消后台任务并让后续查询返回 404。"""
    pipeline = MediaPipeline.from_hub_config(None, env={})
    store = pipeline.tts_store
    entry = store.register_stream("msg-interrupt-1", session_id="sess-a", turn_id="turn-1")

    cancelled_flag = asyncio.Event()

    async def _slow_producer() -> None:
        try:
            for idx in range(20):
                await store.append_chunk(entry, f"chunk-{idx}-".encode())
                await asyncio.sleep(0.05)
            await store.mark_completed(entry)
        except asyncio.CancelledError:
            cancelled_flag.set()
            raise

    entry.producer_task = asyncio.create_task(_slow_producer())
    received: list[bytes] = []

    async def _consumer() -> None:
        async for piece in store.stream_chunks("msg-interrupt-1", chunk_size=8):
            received.append(piece)

    consumer_task = asyncio.create_task(_consumer())
    await asyncio.sleep(0.08)

    interrupted = await pipeline.interrupt_playback(session_id="sess-a")
    assert interrupted == 1
    await asyncio.wait_for(consumer_task, timeout=1.0)
    await asyncio.wait_for(cancelled_flag.wait(), timeout=1.0)

    assert len(received) >= 1
    assert len(entry.chunks) == 0
    assert entry.total_bytes == 0
    with pytest.raises(MediaPipelineError) as after_exc:
        store.get_entry("msg-interrupt-1")
    assert after_exc.value.code == MediaErrorCode.TTS_MESSAGE_NOT_FOUND


async def test_tts_store_eviction_and_overwrite_wake_consumers_without_deadlock() -> None:
    """容量驱逐、TTL 过期清理及同步覆写同名未完结条目时，均必须即时唤醒消费者退出不死锁。"""
    # 1. max_entries 容量驱逐
    cap_store = TtsStreamStore(max_entries=2)
    old_entry = cap_store.register_stream("old-active")
    await cap_store.append_chunk(old_entry, b"head")

    async def _consume(target_store: TtsStreamStore, mid: str, *, raise_err: bool = False) -> bytes:
        buf = bytearray()
        async for chunk in target_store.stream_chunks(
            mid, chunk_size=4, raise_on_interrupt=raise_err
        ):
            buf.extend(chunk)
        return bytes(buf)

    consumer_cap = asyncio.create_task(_consume(cap_store, "old-active", raise_err=True))
    await asyncio.sleep(0.02)
    cap_store.register_stream("new-1")
    cap_store.register_stream("new-2")
    with pytest.raises(MediaPipelineError) as cap_exc:
        await asyncio.wait_for(consumer_cap, timeout=0.4)
    assert cap_exc.value.code == MediaErrorCode.MEDIA_STREAM_INTERRUPTED

    # 2. TTL 过期驱逐活跃未完结流
    ttl_store = TtsStreamStore(ttl_s=0.05)
    ttl_store.register_stream("exp-active", ttl_s=0.05)
    consumer_ttl = asyncio.create_task(_consume(ttl_store, "exp-active"))
    await asyncio.sleep(0.08)
    assert ttl_store.count_active() == 0
    out_ttl = await asyncio.wait_for(consumer_ttl, timeout=0.4)
    assert out_ttl == b""

    # 3. 同步 register_stream 覆写同 message_id 未完结旧条目
    ow_store = TtsStreamStore()
    ow_store.register_stream("dup-msg")
    consumer_old = asyncio.create_task(_consume(ow_store, "dup-msg"))
    await asyncio.sleep(0.02)
    new_entry = ow_store.register_stream("dup-msg")
    out_old = await asyncio.wait_for(consumer_old, timeout=0.4)
    assert out_old == b""
    await ow_store.append_chunk(new_entry, b"fresh")
    await ow_store.mark_completed(new_entry)
    assert await asyncio.wait_for(_consume(ow_store, "dup-msg"), timeout=0.4) == b"fresh"
