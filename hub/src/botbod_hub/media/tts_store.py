"""按 message_id 管理的流式 TTS 缓存库（8 MiB 上限防护、TTL 过期与毫秒级打断清空）。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from botbod_hub.media.errors import (
    DEFAULT_STREAM_CHUNK_BYTES,
    MAX_TTS_STREAM_BYTES,
    MediaErrorCode,
    MediaPipelineError,
)


@dataclass
class TtsStreamEntry:
    """单条 TTS 流缓存条目（支持边生产边消费与即时打断释放）。"""

    message_id: str
    mime_type: str
    codec: str
    engine_id: str
    session_id: str | None = None
    turn_id: str | None = None
    node_id: str | None = None
    created_mono: float = field(default_factory=time.monotonic)
    expires_mono: float = 0.0
    chunks: list[bytes] = field(default_factory=list)
    total_bytes: int = 0
    completed: bool = False
    interrupted: bool = False
    error: MediaPipelineError | None = None
    notify: asyncio.Condition = field(default_factory=asyncio.Condition)
    producer_task: asyncio.Task[None] | None = None
    wake_tasks: set[asyncio.Task[None]] = field(default_factory=set, repr=False)


def _schedule_notify_entry(entry: TtsStreamEntry) -> None:
    """在同步驱逐/覆写路径中安全调度异步唤醒任务，防止等待协程永久挂死。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _wake() -> None:
        async with entry.notify:
            entry.notify.notify_all()

    task = loop.create_task(_wake())
    entry.wake_tasks.add(task)
    task.add_done_callback(entry.wake_tasks.discard)


class TtsStreamStore:
    """流式 TTS 缓存仓库，支撑 /api/voice/tts-stream 与实时打断语义。"""

    def __init__(
        self,
        *,
        ttl_s: float = 300.0,
        max_stream_bytes: int = MAX_TTS_STREAM_BYTES,
        max_entries: int = 256,
    ) -> None:
        self._ttl_s = max(0.05, float(ttl_s))
        self._max_stream_bytes = max_stream_bytes
        self._max_entries = max(1, max_entries)
        self._entries: dict[str, TtsStreamEntry] = {}

    def _finalize_evicted_entry(self, entry: TtsStreamEntry) -> None:
        entry.interrupted = True
        entry.chunks.clear()
        entry.total_bytes = 0
        if entry.producer_task is not None and not entry.producer_task.done():
            entry.producer_task.cancel()
        _schedule_notify_entry(entry)

    def _evict_expired_locked(self, now: float | None = None) -> None:
        cur = time.monotonic() if now is None else now
        expired_ids = [
            mid
            for mid, entry in self._entries.items()
            if entry.expires_mono > 0.0 and cur >= entry.expires_mono
        ]
        for mid in expired_ids:
            entry = self._entries.pop(mid, None)
            if entry is not None:
                self._finalize_evicted_entry(entry)

    def _evict_oldest_if_full(self) -> None:
        while len(self._entries) >= self._max_entries:
            oldest_id = min(
                self._entries,
                key=lambda k: self._entries[k].created_mono,
            )
            entry = self._entries.pop(oldest_id)
            self._finalize_evicted_entry(entry)

    def register_stream(
        self,
        message_id: str,
        *,
        mime_type: str = "audio/mpeg",
        codec: str = "mp3",
        engine_id: str = "deterministic-local",
        session_id: str | None = None,
        turn_id: str | None = None,
        node_id: str | None = None,
        ttl_s: float | None = None,
    ) -> TtsStreamEntry:
        """创建并注册一条新的可流式追加 TTS 条目。"""
        mid = message_id.strip()
        if not mid:
            raise MediaPipelineError(
                MediaErrorCode.TTS_MESSAGE_NOT_FOUND,
                "message_id 不能为空",
            )
        now = time.monotonic()
        self._evict_expired_locked(now)
        self._evict_oldest_if_full()

        old = self._entries.pop(mid, None)
        if old is not None:
            self._finalize_evicted_entry(old)

        clean_node_id = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        effective_ttl = self._ttl_s if ttl_s is None else max(0.05, float(ttl_s))
        entry = TtsStreamEntry(
            message_id=mid,
            mime_type=mime_type,
            codec=codec,
            engine_id=engine_id,
            session_id=session_id,
            turn_id=turn_id,
            node_id=clean_node_id,
            created_mono=now,
            expires_mono=now + effective_ttl,
        )
        self._entries[mid] = entry
        return entry

    async def put_bytes(
        self,
        message_id: str,
        audio_bytes: bytes,
        *,
        mime_type: str = "audio/mpeg",
        codec: str = "mp3",
        engine_id: str = "deterministic-local",
        session_id: str | None = None,
        turn_id: str | None = None,
        node_id: str | None = None,
        ttl_s: float | None = None,
    ) -> TtsStreamEntry:
        """一次性写入完整 TTS 音频并标记完成（强制 8 MiB 上限）。"""
        if len(audio_bytes) > self._max_stream_bytes:
            raise MediaPipelineError(
                MediaErrorCode.PAYLOAD_TOO_LARGE,
                f"TTS 流长度超过 {self._max_stream_bytes} 字节上限: {len(audio_bytes)}",
            )
        entry = self.register_stream(
            message_id,
            mime_type=mime_type,
            codec=codec,
            engine_id=engine_id,
            session_id=session_id,
            turn_id=turn_id,
            node_id=node_id,
            ttl_s=ttl_s,
        )
        async with entry.notify:
            if audio_bytes:
                entry.chunks.append(audio_bytes)
                entry.total_bytes = len(audio_bytes)
            entry.completed = True
            entry.notify.notify_all()
        return entry

    async def append_chunk(self, entry: TtsStreamEntry, chunk: bytes) -> None:
        """向流条目追加分块并唤醒全部等待消费的协程。"""
        if not chunk:
            return
        async with entry.notify:
            if entry.interrupted:
                raise MediaPipelineError(
                    MediaErrorCode.MEDIA_STREAM_INTERRUPTED,
                    f"TTS 流 {entry.message_id} 已被打断",
                )
            if entry.total_bytes + len(chunk) > self._max_stream_bytes:
                err = MediaPipelineError(
                    MediaErrorCode.PAYLOAD_TOO_LARGE,
                    f"TTS 流累计字节超过 {self._max_stream_bytes} 上限",
                )
                entry.error = err
                entry.completed = True
                entry.chunks.clear()
                entry.notify.notify_all()
                raise err
            entry.chunks.append(chunk)
            entry.total_bytes += len(chunk)
            entry.notify.notify_all()

    async def mark_completed(self, entry: TtsStreamEntry) -> None:
        """标记流条目正常完成。"""
        async with entry.notify:
            entry.completed = True
            entry.notify.notify_all()

    async def mark_failed(self, entry: TtsStreamEntry, error: MediaPipelineError) -> None:
        """记录流生产异常并唤醒全部等待方。"""
        async with entry.notify:
            entry.error = error
            entry.completed = True
            entry.notify.notify_all()

    def get_entry(self, message_id: str) -> TtsStreamEntry:
        """获取未过期且未被打断的流条目，否则抛出 404 TTS_MESSAGE_NOT_FOUND。"""
        self._evict_expired_locked()
        entry = self._entries.get(message_id.strip())
        if entry is None or entry.interrupted:
            raise MediaPipelineError(
                MediaErrorCode.TTS_MESSAGE_NOT_FOUND,
                f"未找到对应的 TTS 语音流: {message_id!r}",
            )
        return entry

    async def stream_chunks(
        self,
        message_id: str,
        *,
        chunk_size: int = DEFAULT_STREAM_CHUNK_BYTES,
        raise_on_interrupt: bool = False,
    ) -> AsyncIterator[bytes]:
        """流式切片产出音频字节，支持边生产边拉取与毫秒级打断退出。"""
        entry = self.get_entry(message_id)
        step = max(1, chunk_size)
        cursor = 0
        pending_buf = bytearray()

        while True:
            to_yield: list[bytes] = []
            done = False
            async with entry.notify:
                while (
                    cursor >= len(entry.chunks)
                    and not entry.completed
                    and not entry.interrupted
                    and entry.error is None
                ):
                    try:
                        await asyncio.wait_for(entry.notify.wait(), timeout=0.05)
                    except TimeoutError:
                        continue

                if entry.interrupted:
                    pending_buf.clear()
                    if raise_on_interrupt:
                        raise MediaPipelineError(
                            MediaErrorCode.MEDIA_STREAM_INTERRUPTED,
                            f"TTS 流 {message_id} 已被打断清空",
                        )
                    return

                while cursor < len(entry.chunks):
                    pending_buf.extend(entry.chunks[cursor])
                    cursor += 1

                while len(pending_buf) >= step:
                    to_yield.append(bytes(pending_buf[:step]))
                    del pending_buf[:step]

                if entry.error is not None:
                    raise entry.error

                if entry.completed and cursor >= len(entry.chunks):
                    if pending_buf:
                        to_yield.append(bytes(pending_buf))
                        pending_buf.clear()
                    done = True

            for piece in to_yield:
                yield piece
            if done:
                return

    async def interrupt(
        self,
        *,
        message_id: str | None = None,
        session_id: str | None = None,
        turn_id: str | None = None,
    ) -> int:
        """毫秒级打断并清空匹配流的缓冲与后台生成任务，返回中断数量。"""
        if message_id is None and session_id is None and turn_id is None:
            return 0

        matched_ids: list[str] = []
        for mid, entry in list(self._entries.items()):
            if message_id is not None and entry.message_id != message_id:
                continue
            if session_id is not None and entry.session_id != session_id:
                continue
            if turn_id is not None and entry.turn_id != turn_id:
                continue
            matched_ids.append(mid)

        tasks_to_cancel: list[asyncio.Task[None]] = []
        for mid in matched_ids:
            entry = self._entries.pop(mid, None)
            if entry is None:
                continue
            async with entry.notify:
                entry.interrupted = True
                entry.chunks.clear()
                entry.total_bytes = 0
                if entry.producer_task is not None and not entry.producer_task.done():
                    tasks_to_cancel.append(entry.producer_task)
                entry.notify.notify_all()

        for task in tasks_to_cancel:
            task.cancel()

        return len(matched_ids)

    def count_active(self) -> int:
        """清理过期条目后返回当前活跃流数量。"""
        self._evict_expired_locked()
        return len(self._entries)
