"""音频编解码插件注册表与默认六大格式装配。"""

from __future__ import annotations

from botbod_hub.media.codecs.base import AudioCodecPlugin, NativeCodecBackend
from botbod_hub.media.codecs.lc3 import Lc3CodecPlugin
from botbod_hub.media.codecs.mp3 import Mp3CodecPlugin
from botbod_hub.media.codecs.opus import OpusCodecPlugin
from botbod_hub.media.codecs.pcm16 import Pcm16LeCodecPlugin
from botbod_hub.media.codecs.sbc import SbcCodecPlugin
from botbod_hub.media.codecs.wav import WavCodecPlugin
from botbod_hub.media.errors import MediaErrorCode, MediaPipelineError


def _normalize_mime_and_codec_param(raw_mime: str) -> tuple[str, str | None]:
    parts = [part.strip() for part in raw_mime.split(";") if part.strip()]
    base_mime = parts[0].lower() if parts else ""
    codec_param: str | None = None
    for part in parts[1:]:
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip().lower() == "codecs":
                codec_param = v.strip().strip("\"'").lower()
    return base_mime, codec_param


class CodecRegistry:
    """可插拔音频编解码注册中心，内置 pcm16le/wav/mp3/opus/lc3/sbc 六大插件。"""

    def __init__(
        self,
        *,
        strict_sbc_crc: bool = False,
        strict_opus_dtx: bool = False,
    ) -> None:
        self._plugins: dict[str, AudioCodecPlugin] = {}
        self._mime_to_codec: dict[str, str] = {}

        self.register(Pcm16LeCodecPlugin())
        self.register(WavCodecPlugin())
        self.register(Mp3CodecPlugin())
        self.register(OpusCodecPlugin(strict_dtx=strict_opus_dtx))
        self.register(Lc3CodecPlugin())
        self.register(SbcCodecPlugin(strict_crc=strict_sbc_crc))

        # 常见别名补充映射
        self._alias_to_codec: dict[str, str] = {
            "pcm": "pcm16le",
            "pcm16": "pcm16le",
            "pcm16le": "pcm16le",
            "l16": "pcm16le",
            "wav": "wav",
            "wave": "wav",
            "mp3": "mp3",
            "mpeg": "mp3",
            "opus": "opus",
            "lc3": "lc3",
            "sbc": "sbc",
            "msbc": "sbc",
        }

    def register(self, plugin: AudioCodecPlugin) -> None:
        """注册或热替换指定编码 ID 的编解码插件。"""
        cid = plugin.codec_id.strip().lower()
        if not cid:
            raise ValueError("codec_id 不能为空")
        self._plugins[cid] = plugin
        for mime in plugin.mime_types:
            self._mime_to_codec[mime.strip().lower()] = cid

    def list_codecs(self) -> tuple[str, ...]:
        """返回当前已注册的所有编码标识。"""
        return tuple(sorted(self._plugins.keys()))

    def get(self, codec_id: str) -> AudioCodecPlugin:
        """按编码标识或别名获取编解码插件，未找到抛出 UNSUPPORTED_MEDIA_TYPE。"""
        key = codec_id.strip().lower()
        resolved = self._alias_to_codec.get(key, key)
        plugin = self._plugins.get(resolved)
        if plugin is None:
            raise MediaPipelineError(
                MediaErrorCode.UNSUPPORTED_MEDIA_TYPE,
                f"不支持的音频编码格式: {codec_id!r}",
            )
        return plugin

    def resolve(
        self,
        *,
        mime_type: str | None = None,
        codec_hint: str | None = None,
        data: bytes | None = None,
    ) -> AudioCodecPlugin:
        """根据 MIME 类型、显式编码提示或字节魔数解析目标编解码插件。"""
        if mime_type is not None and mime_type.strip():
            base_mime, codec_param = _normalize_mime_and_codec_param(mime_type)
            if codec_param and codec_param in self._alias_to_codec:
                return self.get(codec_param)
            if base_mime in self._mime_to_codec:
                return self.get(self._mime_to_codec[base_mime])
            if base_mime == "application/octet-stream":
                if codec_hint:
                    return self.get(codec_hint)
                if data is not None:
                    return self._sniff_codec_by_bytes(data)
                return self.get("pcm16le")
            raise MediaPipelineError(
                MediaErrorCode.UNSUPPORTED_MEDIA_TYPE,
                f"不支持的媒体 MIME 类型: {mime_type!r}",
            )

        if codec_hint is not None and codec_hint.strip():
            return self.get(codec_hint)

        if data is not None:
            return self._sniff_codec_by_bytes(data)

        return self.get("pcm16le")

    def _sniff_codec_by_bytes(self, data: bytes) -> AudioCodecPlugin:
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
            return self.get("wav")
        if len(data) >= 3 and data[:3] == b"ID3":
            return self.get("mp3")
        if len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0:
            return self.get("mp3")
        if len(data) >= 4 and data[:4] == b"OggS":
            return self.get("opus")
        if len(data) >= 4 and data[0] in (0x9C, 0xAD):
            return self.get("sbc")
        return self.get("pcm16le")


__all__ = [
    "AudioCodecPlugin",
    "CodecRegistry",
    "Lc3CodecPlugin",
    "Mp3CodecPlugin",
    "NativeCodecBackend",
    "OpusCodecPlugin",
    "Pcm16LeCodecPlugin",
    "SbcCodecPlugin",
    "WavCodecPlugin",
]
