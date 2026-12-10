"""BotBod 自主伴侣离线录音完整性校验与原子落盘存储模块。

完整保留三层防丢核验与原子落盘机制：
1. 累计接收字节数精确等于 ``segment_info.total_bytes`` 且大于 0；
2. 若 ``frame_bytes > 0``，校验字节总数必须能被 ``frame_bytes`` 整除；
3. 按编码格式执行帧边界同步校验（LC3 校验同步标记 ``0xA5``，PCM16LE 校验 2 字节对齐）。
仅当临时文件写入、``os.fsync``、体积核验与 ``os.replace`` 原子落盘全部通过，
且已成功经 ``BBP-Lite/1.0`` 转发中枢后，上层才允许向挂件发送 ``queue_ack(ACK_CLEAR)``。
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .constants import BBP_LC3_SYNC_BYTE, BbpLiteCodec
from .exceptions import ClipIntegrityError
from .framing import OfflineSegmentInfo


@dataclass(frozen=True)
class OfflineClipRecord:
    """已通过三层完整性核验并原子落盘的离线录音记录。"""

    node_id: str
    segment_id: int
    codec: BbpLiteCodec
    sample_rate_hz: int
    channels: int
    frame_bytes: int
    frame_duration_us: int
    start_unix_ms: int
    total_bytes: int
    sha256: str
    payload: bytes
    file_path: Path | None = None


def verify_clip_payload(segment_info: OfflineSegmentInfo, payload: bytes) -> None:
    """执行三层离线录音完整性核验，防止截断、错位或同步字损坏。"""
    if len(payload) != segment_info.total_bytes:
        raise ClipIntegrityError(
            f"离线段 {segment_info.segment_id} 字节数不匹配："
            f"期望 {segment_info.total_bytes} 字节，实际收到 {len(payload)} 字节"
        )
    if segment_info.total_bytes == 0:
        raise ClipIntegrityError(f"离线段 {segment_info.segment_id} 长度为 0，拒绝视为有效录音")

    if segment_info.frame_bytes > 0 and (len(payload) % segment_info.frame_bytes) != 0:
        raise ClipIntegrityError(
            f"离线段 {segment_info.segment_id} 长度 {len(payload)} "
            f"无法被帧长 {segment_info.frame_bytes} 整除"
        )

    if segment_info.codec == BbpLiteCodec.LC3 and segment_info.frame_bytes > 0:
        for offset in range(0, len(payload), segment_info.frame_bytes):
            if payload[offset] != BBP_LC3_SYNC_BYTE:
                raise ClipIntegrityError(
                    f"离线段 {segment_info.segment_id} 在偏移 {offset} 处缺少 LC3 帧同步标记 0xA5"
                )
    elif segment_info.codec == BbpLiteCodec.PCM16LE and (len(payload) % 2) != 0:
        raise ClipIntegrityError(
            f"离线段 {segment_info.segment_id} 为 PCM16LE 编码但字节数非 2 字节对齐"
        )


class ClipStore(Protocol):
    """离线录音原子落盘存储抽象接口。"""

    def save_verified(
        self,
        node_id: str,
        segment_info: OfflineSegmentInfo,
        payload: bytes,
    ) -> OfflineClipRecord: ...


class InMemoryClipStore:
    """纯内存三层校验与存储实现，适用于无磁盘单元测试。"""

    def __init__(self, *, fail_on_save: bool = False) -> None:
        self.fail_on_save = fail_on_save
        self.records: list[OfflineClipRecord] = []

    def save_verified(
        self,
        node_id: str,
        segment_info: OfflineSegmentInfo,
        payload: bytes,
    ) -> OfflineClipRecord:
        verify_clip_payload(segment_info, payload)
        if self.fail_on_save:
            raise ClipIntegrityError("模拟持久化存储写入失败")
        digest = hashlib.sha256(payload).hexdigest()
        record = OfflineClipRecord(
            node_id=node_id,
            segment_id=segment_info.segment_id,
            codec=segment_info.codec,
            sample_rate_hz=segment_info.sample_rate_hz,
            channels=segment_info.channels,
            frame_bytes=segment_info.frame_bytes,
            frame_duration_us=segment_info.frame_duration_us,
            start_unix_ms=segment_info.start_unix_ms,
            total_bytes=segment_info.total_bytes,
            sha256=digest,
            payload=payload,
            file_path=None,
        )
        self.records.append(record)
        return record


class LocalFileClipStore:
    """基于临时文件写入 + fsync + 体积复核 + ``os.replace`` 原子替换的本地存储。"""

    def __init__(self, root_dir: str | Path) -> None:
        self.root_dir = Path(root_dir)
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.records: list[OfflineClipRecord] = []

    def save_verified(
        self,
        node_id: str,
        segment_info: OfflineSegmentInfo,
        payload: bytes,
    ) -> OfflineClipRecord:
        verify_clip_payload(segment_info, payload)
        safe_node = "".join(c if c.isalnum() or c in "-_" else "_" for c in node_id)
        stem = f"{safe_node}_seg_{segment_info.segment_id:04d}_{segment_info.start_unix_ms}"
        audio_path = self.root_dir / f"{stem}.bin"
        meta_path = self.root_dir / f"{stem}.json"
        tmp_audio = self.root_dir / f".{stem}.bin.tmp"
        tmp_meta = self.root_dir / f".{stem}.json.tmp"

        digest = hashlib.sha256(payload).hexdigest()
        try:
            with open(tmp_audio, "wb") as fp:
                fp.write(payload)
                fp.flush()
                os.fsync(fp.fileno())
            if tmp_audio.stat().st_size != segment_info.total_bytes:
                raise ClipIntegrityError("原子落盘字节数核验失配")
            os.replace(tmp_audio, audio_path)

            meta = {
                "node_id": node_id,
                "segment_id": segment_info.segment_id,
                "codec": segment_info.codec_name,
                "sample_rate_hz": segment_info.sample_rate_hz,
                "channels": segment_info.channels,
                "frame_bytes": segment_info.frame_bytes,
                "frame_duration_us": segment_info.frame_duration_us,
                "start_unix_ms": segment_info.start_unix_ms,
                "total_bytes": segment_info.total_bytes,
                "sha256": digest,
            }
            with open(tmp_meta, "w", encoding="utf-8") as fp:
                json.dump(meta, fp, ensure_ascii=False, indent=2)
                fp.flush()
                os.fsync(fp.fileno())
            os.replace(tmp_meta, meta_path)
        except Exception as exc:
            for tmp in (tmp_audio, tmp_meta):
                if tmp.exists():
                    tmp.unlink(missing_ok=True)
            if isinstance(exc, ClipIntegrityError):
                raise
            raise ClipIntegrityError(f"离线录音落盘失败: {exc}") from exc

        record = OfflineClipRecord(
            node_id=node_id,
            segment_id=segment_info.segment_id,
            codec=segment_info.codec,
            sample_rate_hz=segment_info.sample_rate_hz,
            channels=segment_info.channels,
            frame_bytes=segment_info.frame_bytes,
            frame_duration_us=segment_info.frame_duration_us,
            start_unix_ms=segment_info.start_unix_ms,
            total_bytes=segment_info.total_bytes,
            sha256=digest,
            payload=payload,
            file_path=audio_path,
        )
        self.records.append(record)
        return record
