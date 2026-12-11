"""纯标准库 WireCodec 黄金 hex 向量、64 KiB 分片与防 DoS 重组器单元测试。"""

from __future__ import annotations

import pytest
from botbod_adapter_muse_gadget.errors import MuseProtocolError
from botbod_adapter_muse_gadget.wire_codec import (
    ASSEMBLY_TTL_S,
    GADGET_SERVICE,
    MAX_ASSEMBLY,
    MAX_CHUNK,
    MAX_PENDING_ASSEMBLIES,
    ApplicationRequest,
    ApplicationResponse,
    Header,
    NoiseFrame,
    NoiseReassembler,
    ServiceFrame,
    decode_noise_frame,
    decode_request_envelope,
    decode_response_envelope,
    encode_noise_frame,
    encode_request_envelope,
    split_to_noise_frames,
)


def test_request_and_response_match_independent_golden_vectors() -> None:
    """精确对拍 WireCodecTest.kt 三组黄金十六进制向量。"""
    # 1. RequestEnvelope 黄金向量（service=0 省略）
    encoded_req = encode_request_envelope(
        ServiceFrame(1, ApplicationRequest("GET", "/x", [Header("a", "b")], b"\x7f", True))
    )
    assert encoded_req == bytes.fromhex(
        "121a080112160a0347455412022f781a060a016112016222017f2801"
    )

    # 验证 service=6 编码与解码往返
    encoded_gadget = encode_request_envelope(
        ServiceFrame(2, ApplicationRequest("POST", "/api/gadget/control", [], b"", False)),
        service=GADGET_SERVICE,
    )
    svc, decoded_req = decode_request_envelope(encoded_gadget)
    assert svc == GADGET_SERVICE
    assert decoded_req.stream_id == 2
    assert isinstance(decoded_req.value, ApplicationRequest)
    assert decoded_req.value.path == "/api/gadget/control"
    assert decoded_req.value.end is False

    # 2. ResponseEnvelope 黄金向量
    frame = decode_response_envelope(bytes.fromhex("0a0d08071a0908c8011a026f6b2001"))
    assert frame.stream_id == 7
    assert isinstance(frame.value, ApplicationResponse)
    assert frame.value.status == 200
    assert frame.value.body == b"ok"
    assert frame.value.end is True

    # 3. NoiseFrame 黄金向量
    encoded_noise = encode_noise_frame(NoiseFrame(123, 0, 1, b"abc"))
    assert encoded_noise == bytes.fromhex("087b18012203616263")


def test_chunking_boundary_and_out_of_order_reassembly() -> None:
    """校验 MAX_CHUNK=65489 切分边界、乱序重组与 60s 过期槽位自动回收。"""
    frames = split_to_noise_frames(b"x" * (MAX_CHUNK + 1), chunk_id=4)
    assert len(frames) == 2
    assert len(decode_noise_frame(frames[0]).payload) == MAX_CHUNK
    assert len(decode_noise_frame(frames[1]).payload) == 1

    clock = [100.0]
    reasm = NoiseReassembler(now_fn=lambda: clock[0])
    part_a = encode_noise_frame(NoiseFrame(9, 0, 2, b"hello "))
    part_b = encode_noise_frame(NoiseFrame(9, 1, 2, b"world"))
    assert reasm.add(part_b) is None
    assert reasm.add(part_a) == b"hello world"

    # 半截过期清理
    assert reasm.add(encode_noise_frame(NoiseFrame(77, 0, 2, b"stale"))) is None
    assert reasm.pending_count() == 1
    clock[0] += ASSEMBLY_TTL_S + 1.0
    assert reasm.add(encode_noise_frame(NoiseFrame(88, 0, 1, b"fresh"))) == b"fresh"
    assert reasm.pending_count() == 0


def test_reassembler_and_decoder_reject_malformed_or_dos_inputs() -> None:
    """拦截重复分片、矛盾 total、截断字段、畸形 varint、超 16 并发组与超 16 MiB 攻击。"""
    # 重复分片
    reasm = NoiseReassembler()
    dup = encode_noise_frame(NoiseFrame(9, 0, 2, b"\x01"))
    assert reasm.add(dup) is None
    with pytest.raises(MuseProtocolError):
        reasm.add(dup)

    # 矛盾 total
    reasm2 = NoiseReassembler()
    assert reasm2.add(encode_noise_frame(NoiseFrame(10, 0, 2, b"a"))) is None
    with pytest.raises(MuseProtocolError):
        reasm2.add(encode_noise_frame(NoiseFrame(10, 1, 3, b"b")))

    # 截断 length-delimited 字段
    with pytest.raises(MuseProtocolError):
        decode_noise_frame(bytes.fromhex("22050102"))

    # 超长畸形 varint（10 字节第 10 字节 > 1）
    with pytest.raises(MuseProtocolError):
        decode_noise_frame(b"\x08" + b"\x80" * 9 + b"\x02")

    # 并发重组槽超过 16 拒绝
    reasm3 = NoiseReassembler()
    for cid in range(1, MAX_PENDING_ASSEMBLIES + 1):
        assert reasm3.add(encode_noise_frame(NoiseFrame(cid, 0, 2, b"x"))) is None
    with pytest.raises(MuseProtocolError):
        reasm3.add(encode_noise_frame(NoiseFrame(MAX_PENDING_ASSEMBLIES + 1, 0, 2, b"y")))

    # 超过 16 MiB 总上限拒绝
    reasm4 = NoiseReassembler()
    big_chunk = b"\xaa" * MAX_CHUNK
    total_chunks = (MAX_ASSEMBLY // MAX_CHUNK) + 2
    with pytest.raises(MuseProtocolError):
        for idx in range(total_chunks):
            reasm4.add(encode_noise_frame(NoiseFrame(999, idx, total_chunks, big_chunk)))
