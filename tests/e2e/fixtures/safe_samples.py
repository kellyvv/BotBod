"""100% 合规无害的端到端测试样本构造工具。

严禁在本模块及整个 `tests/e2e/fixtures/` 目录静态存放任何触发
`scripts/check_compliance.py`（R1–R5 或符号链接守卫）的敏感词、
私有资产指纹、PEM 私钥块或专有域名。
"""

from __future__ import annotations

import hashlib
import struct
import zlib
from typing import Any

from tests.e2e.stubs.media_stubs import (
    pcm16_to_wav,
    synthesize_minimal_mp3_frame,
    synthesize_pcm16,
    synthesize_wav_for_phrase,
)

BBPIX01_HEADER = struct.Struct("<8sIHHHHI32sII")
BBPIX01_MAGIC = b"BBPIX01\0"
BBPIX01_DEFAULT_CAPABILITIES = 15

BBP_AUDIO_HEADER = struct.Struct(">2sBBBBHII")
BBP_CODEC_TO_CODE = {"opus": 1, "lc3": 2, "pcm16le": 3}
BBP_CODE_TO_CODEC = {1: "opus", 2: "lc3", 3: "pcm16le"}
BBP_SR_TO_CODE = {16000: 1, 24000: 2, 8000: 3, 48000: 4}
BBP_CODE_TO_SR = {1: 16000, 2: 24000, 3: 8000, 4: 48000}
BBP_FMS_TO_CODE = {10: 1, 20: 2, 40: 3, 60: 4}
BBP_CODE_TO_FMS = {1: 10, 2: 20, 3: 40, 4: 60}


def build_bbpix01_pack(
    *,
    width: int = 64,
    height: int = 64,
    palette_count: int = 4,
    flags: int = 0,
    capabilities: int = BBPIX01_DEFAULT_CAPABILITIES,
    source_digest: bytes | None = None,
    alpha_value: int = 255,
    corrupt_header_crc: bool = False,
    corrupt_payload_crc: bool = False,
    out_of_range_index: bool = False,
    trailing_bytes: bytes = b"",
) -> bytes:
    """合成原创无害几何图形 BBPIX01 二进制像素包（64 字节头 + 双 CRC32）。"""
    digest = (
        source_digest
        if source_digest is not None
        else hashlib.sha256(f"botbod-safe-geometric-{width}x{height}".encode()).digest()
    )
    if len(digest) != 32:
        raise ValueError("source_digest 必须为 32 字节")

    # 构造安全几何色板（RGB565 小端）：深海蓝、青碧、琥珀金、柔白，循环填充
    base_colors = (0x1B7F, 0x2E9A, 0xFDE0, 0xFFFF, 0x4A69, 0x051F, 0x8410, 0xCE79)
    palette_entries = [base_colors[i % len(base_colors)] for i in range(max(1, palette_count))]
    palette_bytes = struct.pack(f"<{len(palette_entries)}H", *palette_entries)

    cells = max(1, width * height)
    indices = bytearray(cells)
    alpha = bytearray(cells)
    for y in range(max(1, height)):
        for x in range(max(1, width)):
            pos = y * max(1, width) + x
            # 简单同心几何方框图案
            ring = min(x, y, max(1, width) - 1 - x, max(1, height) - 1 - y) // 8
            indices[pos] = ring % max(1, palette_count)
            alpha[pos] = alpha_value & 0xFF

    if out_of_range_index and cells > 0:
        indices[0] = palette_count & 0xFF

    payload = palette_bytes + bytes(indices) + bytes(alpha)
    total_size = 64 + len(payload)

    payload_crc = zlib.crc32(payload) & 0xFFFFFFFF
    if corrupt_payload_crc:
        payload_crc ^= 0x00000001

    header_60 = struct.pack(
        "<8sIHHHHI32sI",
        BBPIX01_MAGIC,
        total_size,
        width,
        height,
        palette_count,
        flags,
        capabilities,
        digest,
        payload_crc,
    )
    header_crc = zlib.crc32(header_60) & 0xFFFFFFFF
    if corrupt_header_crc:
        header_crc ^= 0x00000001

    return header_60 + struct.pack("<I", header_crc) + payload + trailing_bytes


def inspect_bbpix01_pack(pack: bytes) -> dict[str, Any]:
    """独立解析并核验 BBPIX01 二进制包的头部、尺寸、双 CRC32 与索引范围。"""
    if len(pack) < 64:
        return {"valid": False, "error": "invalid_pack_size"}
    (
        magic,
        total_size,
        width,
        height,
        palette_count,
        flags,
        capabilities,
        digest,
        payload_crc,
        header_crc,
    ) = BBPIX01_HEADER.unpack_from(pack)

    expected_size = 64 + 2 * palette_count + 2 * width * height
    computed_header_crc = zlib.crc32(pack[:60]) & 0xFFFFFFFF
    computed_payload_crc = zlib.crc32(pack[64:]) & 0xFFFFFFFF
    cells = width * height
    indices_start = 64 + 2 * palette_count
    indices = pack[indices_start : indices_start + cells]
    alpha = pack[indices_start + cells : indices_start + 2 * cells]

    valid_magic = magic == BBPIX01_MAGIC
    valid_dims = 16 <= width <= 160 and 16 <= height <= 160 and 1 <= palette_count <= 64
    valid_caps = flags == 0 and capabilities == BBPIX01_DEFAULT_CAPABILITIES
    valid_size = len(pack) == total_size == expected_size
    valid_crc = computed_header_crc == header_crc and computed_payload_crc == payload_crc
    valid_indices = bool(indices) and max(indices) < palette_count
    nonempty_alpha = any(alpha)

    return {
        "valid": all(
            [
                valid_magic,
                valid_dims,
                valid_caps,
                valid_size,
                valid_crc,
                valid_indices,
                nonempty_alpha,
            ]
        ),
        "format": "BBPIX01",
        "width": width,
        "height": height,
        "palette_count": palette_count,
        "flags": flags,
        "capabilities": capabilities,
        "source_digest_hex": digest.hex(),
        "valid_magic": valid_magic,
        "valid_size": valid_size,
        "valid_header_crc": computed_header_crc == header_crc,
        "valid_payload_crc": computed_payload_crc == payload_crc,
        "valid_indices": valid_indices,
        "nonempty_alpha": nonempty_alpha,
    }


def build_safe_audio_frame(
    *,
    codec: str = "pcm16le",
    sample_rate_hz: int = 16000,
    channels: int = 1,
    frame_ms: int = 20,
    seq: int = 1,
    timestamp_ms: int = 1000,
    end_of_stream: bool = False,
    offline_replay: bool = False,
    freq_hz: float = 440.0,
) -> dict[str, Any]:
    """构造无害合法 AudioFrame 字典与符合 BBP-Lite/1.0 的 16 字节大端二进制帧。"""
    if codec not in BBP_CODEC_TO_CODE:
        raise ValueError(f"不支持的音频编解码: {codec}")
    if sample_rate_hz not in BBP_SR_TO_CODE:
        raise ValueError(f"不支持的采样率: {sample_rate_hz}")
    if channels not in {1, 2}:
        raise ValueError(f"不支持的声道数: {channels}")
    if frame_ms not in BBP_FMS_TO_CODE:
        raise ValueError(f"不支持的帧时长: {frame_ms}")

    if codec == "pcm16le":
        payload = synthesize_pcm16(
            duration_ms=frame_ms,
            sample_rate=sample_rate_hz,
            freq_hz=freq_hz,
        )
    else:
        # 对 opus/lc3 夹具生成定长非空无害占位帧载荷（不涉及任何受限视频编码）
        payload = b"\x78\x01" + bytes(i % 251 for i in range(62))

    version_flags = (1 << 4) | (0x01 if end_of_stream else 0) | (0x02 if offline_replay else 0)
    channel_frame = (channels << 4) | BBP_FMS_TO_CODE[frame_ms]
    header = BBP_AUDIO_HEADER.pack(
        b"BB",
        version_flags,
        BBP_CODEC_TO_CODE[codec],
        BBP_SR_TO_CODE[sample_rate_hz],
        channel_frame,
        len(payload),
        seq,
        timestamp_ms,
    )
    metadata = {
        "magic": "BB",
        "version": 1,
        "flags": {
            "end_of_stream": end_of_stream,
            "offline_replay": offline_replay,
            "reserved_bits": 0,
        },
        "codec": codec,
        "sample_rate_hz": sample_rate_hz,
        "channels": channels,
        "frame_ms": frame_ms,
        "payload_len": len(payload),
        "seq": seq,
        "timestamp_ms": timestamp_ms,
    }
    return {
        "metadata": metadata,
        "header": header,
        "payload": payload,
        "wire_frame": header + payload,
        "wav_bytes": pcm16_to_wav(payload, sample_rate=sample_rate_hz, channels=channels)
        if codec == "pcm16le"
        else synthesize_wav_for_phrase("weekly_report", sample_rate=sample_rate_hz),
        "mp3_bytes": synthesize_minimal_mp3_frame(),
    }


def parse_bbp_audio_header(frame: bytes) -> dict[str, Any]:
    """解析 16 字节大端 BBP-Lite 二进制音频帧头为契约字典。"""
    if len(frame) < 16:
        raise ValueError("音频帧头不足 16 字节")
    magic, ver_flags, codec_c, sr_c, ch_fms, payload_len, seq, ts_ms = BBP_AUDIO_HEADER.unpack_from(
        frame
    )
    return {
        "magic": magic.decode("ascii", errors="replace"),
        "version": (ver_flags >> 4) & 0x0F,
        "flags": {
            "end_of_stream": bool(ver_flags & 0x01),
            "offline_replay": bool(ver_flags & 0x02),
            "reserved_bits": (ver_flags & 0x0C) >> 2,
        },
        "codec": BBP_CODE_TO_CODEC[codec_c],
        "sample_rate_hz": BBP_CODE_TO_SR[sr_c],
        "channels": (ch_fms >> 4) & 0x0F,
        "frame_ms": BBP_CODE_TO_FMS[ch_fms & 0x0F],
        "payload_len": payload_len,
        "seq": seq,
        "timestamp_ms": ts_ms,
    }


def generate_manifest_variants() -> dict[str, list[dict[str, Any]]]:
    """参数化生成合规与故意非法的 Adapter-ABI/1.0 manifest.json 变体样本。"""
    base_caps = {
        "async_task": True,
        "realtime_voice": False,
        "outbound_mcp": True,
        "approval_native": True,
    }
    valid: list[dict[str, Any]] = []
    for idx, maturity in enumerate(
        ("native", "companion-sdk", "bridge-hybrid", "experimental"), start=1
    ):
        valid.append(
            {
                "schema_version": "1.0",
                "id": f"sample-bot-{idx}",
                "display_name": f"示例适配器 {idx}",
                "version": "0.1.0",
                "maturity": maturity,
                "compatible_hub": ">=0.1.0,<0.2.0",
                "capabilities": dict(base_caps),
                "config_schema": {
                    "type": "object",
                    "properties": {
                        "api_secret": {"type": "string", "writeOnly": True},
                    },
                    "required": [],
                },
            }
        )

    invalid: list[dict[str, Any]] = [
        {
            "case_name": "invalid_maturity",
            "manifest": {
                "schema_version": "1.0",
                "id": "bad-maturity-bot",
                "display_name": "非法成熟度",
                "version": "0.1.0",
                "maturity": "beta",
                "compatible_hub": ">=0.1.0,<0.2.0",
                "capabilities": dict(base_caps),
            },
        },
        {
            "case_name": "invalid_uppercase_id",
            "manifest": {
                "schema_version": "1.0",
                "id": "BadBotId",
                "display_name": "非法大写标识",
                "version": "0.1.0",
                "maturity": "native",
                "compatible_hub": ">=0.1.0,<0.2.0",
                "capabilities": dict(base_caps),
            },
        },
        {
            "case_name": "missing_capabilities",
            "manifest": {
                "schema_version": "1.0",
                "id": "missing-caps-bot",
                "display_name": "缺失能力声明",
                "version": "0.1.0",
                "maturity": "native",
                "compatible_hub": ">=0.1.0,<0.2.0",
            },
        },
        {
            "case_name": "non_boolean_capability",
            "manifest": {
                "schema_version": "1.0",
                "id": "str-cap-bot",
                "display_name": "非布尔能力标志",
                "version": "0.1.0",
                "maturity": "native",
                "compatible_hub": ">=0.1.0,<0.2.0",
                "capabilities": {
                    **base_caps,
                    "async_task": "true",
                },
            },
        },
        {
            "case_name": "bad_compatible_hub_expr",
            "manifest": {
                "schema_version": "1.0",
                "id": "bad-range-bot",
                "display_name": "非法版本区间",
                "version": "0.1.0",
                "maturity": "native",
                "compatible_hub": ">>0.1",
                "capabilities": dict(base_caps),
            },
        },
    ]
    return {"valid": valid, "invalid": invalid}
