"""零 protobuf 依赖的手写 MUSE 线格式编解码与 64 KiB 分片重组器。"""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .errors import MuseProtocolError

MAX_CHUNK = 65_489
MAX_CHUNKS = 256
MAX_ASSEMBLY = 16 * 1024 * 1024
MAX_PENDING_ASSEMBLIES = 16
ASSEMBLY_TTL_S = 60.0

GADGET_SERVICE = 6
DAEMON_SERVICE = 0

_U64_MASK = (1 << 64) - 1


@dataclass(frozen=True, slots=True)
class Header:
    key: str
    value: str


@dataclass(frozen=True, slots=True)
class ApplicationRequest:
    verb: str
    path: str
    headers: list[Header] = field(default_factory=list)
    body: bytes = b""
    end: bool = True


@dataclass(frozen=True, slots=True)
class ApplicationResponse:
    status: int
    headers: list[Header] = field(default_factory=list)
    body: bytes = b""
    end: bool = True

    def header(self, name: str) -> str | None:
        target = name.lower()
        for item in self.headers:
            if item.key.lower() == target:
                return item.value
        return None


@dataclass(frozen=True, slots=True)
class BodyChunk:
    data: bytes
    end: bool = False


@dataclass(frozen=True, slots=True)
class Reset:
    code: int
    reason: str = ""


ServiceValue = ApplicationRequest | ApplicationResponse | BodyChunk | Reset


@dataclass(frozen=True, slots=True)
class ServiceFrame:
    stream_id: int
    value: ServiceValue


@dataclass(frozen=True, slots=True)
class NoiseFrame:
    chunk_id: int
    index: int
    total: int
    payload: bytes


def _encode_varint(value: int) -> bytes:
    """编码 64 位无符号整数为 Protobuf varint。"""
    v = value & _U64_MASK
    out = bytearray()
    while True:
        byte = v & 0x7F
        v >>= 7
        if v:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _encode_varint_field(field_num: int, value: int) -> bytes:
    return _encode_varint(field_num << 3) + _encode_varint(value)


def _encode_bytes_field(field_num: int, payload: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(payload)) + payload


def _encode_str_field(field_num: int, text: str) -> bytes:
    return _encode_bytes_field(field_num, text.encode("utf-8"))


def _encode_header(header: Header) -> bytes:
    parts: list[bytes] = []
    if header.key:
        parts.append(_encode_str_field(1, header.key))
    if header.value:
        parts.append(_encode_str_field(2, header.value))
    return b"".join(parts)


class _ProtoReader:
    """严格边界检查的 Protobuf 线格式解码游标。"""

    def __init__(self, data: bytes) -> None:
        self._buf = data
        self.pos = 0
        self._end = len(data)

    def read_varint(self) -> int:
        result = 0
        shift = 0
        for step in range(10):
            if self.pos >= self._end:
                raise MuseProtocolError("Protobuf varint 被截断")
            b = self._buf[self.pos]
            self.pos += 1
            if step == 9 and b > 1:
                raise MuseProtocolError("Protobuf 64 位 varint 溢出畸形")
            result |= (b & 0x7F) << shift
            if (b & 0x80) == 0:
                return result
            shift += 7
        raise MuseProtocolError("Protobuf varint 超过 10 字节上限")

    def read_delimited(self) -> bytes:
        length = self.read_varint()
        if length > 0x7FFFFFFF or self.pos + length > self._end:
            raise MuseProtocolError("Protobuf length-delimited 字段越界截断")
        start = self.pos
        self.pos += length
        return self._buf[start : self.pos]

    def skip_field(self, wire_type: int) -> None:
        if wire_type == 0:
            self.read_varint()
        elif wire_type == 1:
            self.pos += 8
        elif wire_type == 2:
            self.read_delimited()
        elif wire_type == 5:
            self.pos += 4
        else:
            raise MuseProtocolError(f"非法的 Protobuf wire type: {wire_type}")
        if self.pos > self._end:
            raise MuseProtocolError("跳过未知字段时发生越界截断")

    def iter_fields(self) -> list[tuple[int, int, bytes | int]]:
        """遍历全部字段，返回 (field_num, wire_type, value_or_raw)。"""
        out: list[tuple[int, int, bytes | int]] = []
        while self.pos < self._end:
            key = self.read_varint()
            field_num = key >> 3
            wire_type = key & 7
            if field_num == 0:
                raise MuseProtocolError("Protobuf 字段号不能为 0")
            if wire_type == 0:
                out.append((field_num, wire_type, self.read_varint()))
            elif wire_type == 2:
                out.append((field_num, wire_type, self.read_delimited()))
            else:
                self.skip_field(wire_type)
                out.append((field_num, wire_type, b""))
        return out


def encode_service_frame(frame: ServiceFrame) -> bytes:
    """编码 ServiceFrame（stream_id + 2..5 四选一负载）。"""
    val = frame.value
    inner_parts: list[bytes] = []
    if isinstance(val, ApplicationRequest):
        kind = 2
        if val.verb:
            inner_parts.append(_encode_str_field(1, val.verb))
        if val.path:
            inner_parts.append(_encode_str_field(2, val.path))
        for hdr in val.headers:
            inner_parts.append(_encode_bytes_field(3, _encode_header(hdr)))
        if val.body:
            inner_parts.append(_encode_bytes_field(4, val.body))
        if val.end:
            inner_parts.append(_encode_varint_field(5, 1))
    elif isinstance(val, ApplicationResponse):
        kind = 3
        if val.status != 0:
            inner_parts.append(_encode_varint_field(1, val.status))
        for hdr in val.headers:
            inner_parts.append(_encode_bytes_field(2, _encode_header(hdr)))
        if val.body:
            inner_parts.append(_encode_bytes_field(3, val.body))
        if val.end:
            inner_parts.append(_encode_varint_field(4, 1))
    elif isinstance(val, BodyChunk):
        kind = 4
        if val.data:
            inner_parts.append(_encode_bytes_field(1, val.data))
        if val.end:
            inner_parts.append(_encode_varint_field(2, 1))
    elif isinstance(val, Reset):
        kind = 5
        if val.code != 0:
            inner_parts.append(_encode_varint_field(1, val.code))
        if val.reason:
            inner_parts.append(_encode_str_field(2, val.reason))
    else:  # pragma: no cover
        raise MuseProtocolError(f"不支持的 ServiceValue 类型: {type(val).__name__}")

    parts: list[bytes] = []
    if frame.stream_id != 0:
        parts.append(_encode_varint_field(1, frame.stream_id))
    parts.append(_encode_bytes_field(kind, b"".join(inner_parts)))
    return b"".join(parts)


def encode_request_envelope(frame: ServiceFrame, *, service: int = DAEMON_SERVICE) -> bytes:
    """编码 RequestEnvelope（service=0 省略，service=6 路由至 Gadget API）。"""
    parts: list[bytes] = []
    if service != 0:
        parts.append(_encode_varint_field(1, service))
    parts.append(_encode_bytes_field(2, encode_service_frame(frame)))
    return b"".join(parts)


def encode_response_envelope(frame: ServiceFrame) -> bytes:
    """编码 ResponseEnvelope。"""
    return _encode_bytes_field(1, encode_service_frame(frame))


def encode_noise_frame(frame: NoiseFrame) -> bytes:
    """编码单条 NoiseFrame（total 恒显式编码，与 WireCodec.kt 保持逐字节一致）。"""
    parts: list[bytes] = []
    if frame.chunk_id != 0:
        parts.append(_encode_varint_field(1, frame.chunk_id))
    if frame.index != 0:
        parts.append(_encode_varint_field(2, frame.index))
    parts.append(_encode_varint_field(3, frame.total))
    if frame.payload:
        parts.append(_encode_bytes_field(4, frame.payload))
    return b"".join(parts)


def split_to_noise_frames(data: bytes, *, chunk_id: int | None = None) -> list[bytes]:
    """将待发送信封按 MAX_CHUNK（65,489 字节）切分为 NoiseFrame 列表。"""
    cid = secrets.randbits(64) if chunk_id is None else (chunk_id & _U64_MASK)
    total = max(1, (len(data) + MAX_CHUNK - 1) // MAX_CHUNK)
    if total > MAX_CHUNKS:
        raise MuseProtocolError(f"载荷分片数 {total} 超过上限 {MAX_CHUNKS}")
    frames: list[bytes] = []
    for index in range(total):
        piece = data[index * MAX_CHUNK : min(len(data), (index + 1) * MAX_CHUNK)]
        frames.append(encode_noise_frame(NoiseFrame(cid, index, total, piece)))
    return frames


def decode_noise_frame(data: bytes) -> NoiseFrame:
    """解码单条 NoiseFrame。"""
    chunk_id = 0
    index = 0
    total = 1
    payload = b""
    for field_num, wire_type, raw_val in _ProtoReader(data).iter_fields():
        if field_num == 1 and wire_type == 0:
            assert isinstance(raw_val, int)
            chunk_id = raw_val
        elif field_num == 2 and wire_type == 0:
            assert isinstance(raw_val, int)
            index = raw_val
        elif field_num == 3 and wire_type == 0:
            assert isinstance(raw_val, int)
            total = raw_val
        elif field_num == 4 and wire_type == 2:
            assert isinstance(raw_val, bytes)
            payload = raw_val
        elif field_num in (1, 2, 3, 4):
            raise MuseProtocolError(f"NoiseFrame 字段 {field_num} wire type 不匹配: {wire_type}")
    return NoiseFrame(chunk_id=chunk_id, index=index, total=total, payload=payload)


def _decode_header(data: bytes) -> Header:
    key = ""
    value = ""
    for field_num, wire_type, raw_val in _ProtoReader(data).iter_fields():
        if field_num == 1 and wire_type == 2:
            assert isinstance(raw_val, bytes)
            key = raw_val.decode("utf-8", errors="replace")
        elif field_num == 2 and wire_type == 2:
            assert isinstance(raw_val, bytes)
            value = raw_val.decode("utf-8", errors="replace")
    return Header(key=key, value=value)


def decode_service_frame(data: bytes, *, allow_request: bool = False) -> ServiceFrame:
    """解码 ServiceFrame（默认严格仅接受服务端下行帧 3/4/5；仿真服务端可开启 allow_request）。"""
    stream_id = 0
    kind = 0
    raw_body = b""
    for field_num, wire_type, raw_val in _ProtoReader(data).iter_fields():
        if field_num == 1 and wire_type == 0:
            assert isinstance(raw_val, int)
            stream_id = raw_val
        elif field_num in (2, 3, 4, 5) and wire_type == 2:
            assert isinstance(raw_val, bytes)
            kind = field_num
            raw_body = raw_val

    if kind == 2 and allow_request:
        verb = ""
        path = ""
        headers: list[Header] = []
        body = b""
        end = False
        for field_num, wire_type, raw_val in _ProtoReader(raw_body).iter_fields():
            if field_num == 1 and wire_type == 2:
                assert isinstance(raw_val, bytes)
                verb = raw_val.decode("utf-8", errors="replace")
            elif field_num == 2 and wire_type == 2:
                assert isinstance(raw_val, bytes)
                path = raw_val.decode("utf-8", errors="replace")
            elif field_num == 3 and wire_type == 2:
                assert isinstance(raw_val, bytes)
                headers.append(_decode_header(raw_val))
            elif field_num == 4 and wire_type == 2:
                assert isinstance(raw_val, bytes)
                body = raw_val
            elif field_num == 5 and wire_type == 0:
                assert isinstance(raw_val, int)
                end = raw_val != 0
        return ServiceFrame(stream_id, ApplicationRequest(verb, path, headers, body, end))

    if kind == 3:
        status = 0
        headers = []
        body = b""
        end = False
        for field_num, wire_type, raw_val in _ProtoReader(raw_body).iter_fields():
            if field_num == 1 and wire_type == 0:
                assert isinstance(raw_val, int)
                status = raw_val
            elif field_num == 2 and wire_type == 2:
                assert isinstance(raw_val, bytes)
                headers.append(_decode_header(raw_val))
            elif field_num == 3 and wire_type == 2:
                assert isinstance(raw_val, bytes)
                body = raw_val
            elif field_num == 4 and wire_type == 0:
                assert isinstance(raw_val, int)
                end = raw_val != 0
        return ServiceFrame(stream_id, ApplicationResponse(status, headers, body, end))

    if kind == 4:
        chunk_data = b""
        end = False
        for field_num, wire_type, raw_val in _ProtoReader(raw_body).iter_fields():
            if field_num == 1 and wire_type == 2:
                assert isinstance(raw_val, bytes)
                chunk_data = raw_val
            elif field_num == 2 and wire_type == 0:
                assert isinstance(raw_val, int)
                end = raw_val != 0
        return ServiceFrame(stream_id, BodyChunk(chunk_data, end))

    if kind == 5:
        code = 0
        reason = ""
        for field_num, wire_type, raw_val in _ProtoReader(raw_body).iter_fields():
            if field_num == 1 and wire_type == 0:
                assert isinstance(raw_val, int)
                code = raw_val
            elif field_num == 2 and wire_type == 2:
                assert isinstance(raw_val, bytes)
                reason = raw_val.decode("utf-8", errors="replace")
        return ServiceFrame(stream_id, Reset(code, reason))

    raise MuseProtocolError(f"非预期的 ServiceFrame 类型: {kind}")


def decode_response_envelope(data: bytes) -> ServiceFrame:
    """解码服务端下行的 ResponseEnvelope。"""
    payload: bytes | None = None
    for field_num, wire_type, raw_val in _ProtoReader(data).iter_fields():
        if field_num == 1 and wire_type == 2:
            assert isinstance(raw_val, bytes)
            payload = raw_val
    if payload is None:
        raise MuseProtocolError("ResponseEnvelope 缺少内层 ServiceFrame")
    return decode_service_frame(payload, allow_request=False)


def decode_request_envelope(data: bytes) -> tuple[int, ServiceFrame]:
    """解码客户端上行的 RequestEnvelope（供本地回环仿真服务端使用）。"""
    service = 0
    payload: bytes | None = None
    for field_num, wire_type, raw_val in _ProtoReader(data).iter_fields():
        if field_num == 1 and wire_type == 0:
            assert isinstance(raw_val, int)
            service = raw_val
        elif field_num == 2 and wire_type == 2:
            assert isinstance(raw_val, bytes)
            payload = raw_val
    if payload is None:
        raise MuseProtocolError("RequestEnvelope 缺少内层 ServiceFrame")
    return service, decode_service_frame(payload, allow_request=True)


@dataclass(slots=True)
class _PendingAssembly:
    total: int
    created_at: float
    chunks: dict[int, bytes]
    total_bytes: int = 0


class NoiseReassembler:
    """具备乱序重组、重复拦截、并发组限流与 60 秒过期清理的防 DoS 分片重组器。"""

    def __init__(self, *, now_fn: Callable[[], float] | None = None) -> None:
        self._now = now_fn or time.monotonic
        self._pending: dict[int, _PendingAssembly] = {}

    def add(self, encoded_frame: bytes) -> bytes | None:
        now = self._now()
        expired_ids = [
            cid for cid, asm in self._pending.items() if now - asm.created_at > ASSEMBLY_TTL_S
        ]
        for cid in expired_ids:
            self._pending.pop(cid, None)

        frame = decode_noise_frame(encoded_frame)
        if (
            frame.total < 1
            or frame.total > MAX_CHUNKS
            or frame.index < 0
            or frame.index >= frame.total
            or len(frame.payload) > MAX_CHUNK
        ):
            raise MuseProtocolError("NoiseFrame 分片参数超出合法边界")

        # 单片快路径，无需分配重组槽
        if frame.total == 1 and frame.chunk_id not in self._pending:
            return frame.payload

        asm = self._pending.get(frame.chunk_id)
        if asm is None:
            if len(self._pending) >= MAX_PENDING_ASSEMBLIES:
                raise MuseProtocolError("并发分片重组槽位已达上限")
            asm = _PendingAssembly(total=frame.total, created_at=now, chunks={})
            self._pending[frame.chunk_id] = asm

        if asm.total != frame.total or frame.index in asm.chunks:
            self._pending.pop(frame.chunk_id, None)
            raise MuseProtocolError("NoiseFrame 分片总数矛盾或出现重复序号")

        asm.chunks[frame.index] = frame.payload
        asm.total_bytes += len(frame.payload)
        if asm.total_bytes > MAX_ASSEMBLY:
            self._pending.pop(frame.chunk_id, None)
            raise MuseProtocolError("重组载荷体积超过 16 MiB 安全上限")

        if len(asm.chunks) < asm.total:
            return None

        self._pending.pop(frame.chunk_id, None)
        return b"".join(asm.chunks[i] for i in range(asm.total))

    def pending_count(self) -> int:
        return len(self._pending)


__all__ = [
    "ASSEMBLY_TTL_S",
    "DAEMON_SERVICE",
    "GADGET_SERVICE",
    "MAX_ASSEMBLY",
    "MAX_CHUNK",
    "MAX_CHUNKS",
    "MAX_PENDING_ASSEMBLIES",
    "ApplicationRequest",
    "ApplicationResponse",
    "BodyChunk",
    "Header",
    "NoiseFrame",
    "NoiseReassembler",
    "Reset",
    "ServiceFrame",
    "ServiceValue",
    "decode_noise_frame",
    "decode_request_envelope",
    "decode_response_envelope",
    "decode_service_frame",
    "encode_noise_frame",
    "encode_request_envelope",
    "encode_response_envelope",
    "encode_service_frame",
    "split_to_noise_frames",
]
