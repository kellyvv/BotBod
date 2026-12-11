"""Noise_XX_25519_AESGCM_SHA256 黄金向量与双向加密状态机单元测试。"""

from __future__ import annotations

import pytest
from botbod_adapter_muse_gadget.errors import MuseProtocolError
from botbod_adapter_muse_gadget.noise_xx import (
    MAX_NONCE,
    NoiseCipherState,
    NoiseHandshakeInitiator,
    NoiseHandshakeResponder,
    build_big_endian_nonce,
)
from botbod_adapter_muse_gadget.wire_codec import (
    ApplicationRequest,
    ApplicationResponse,
    ServiceFrame,
    decode_request_envelope,
    decode_response_envelope,
    encode_request_envelope,
    encode_response_envelope,
)


def test_cipher_matches_independent_big_endian_nonce_golden() -> None:
    """精确对拍 NoiseSessionTest.kt 黄金向量（key=00..1f, n=257 大端 Nonce）。"""
    assert build_big_endian_nonce(257) == bytes.fromhex("000000000000000000000101")

    cipher = NoiseCipherState(bytes(range(32)), nonce=257)
    out = cipher.encrypt_with_ad(b"Muse test", b"nonce must be big endian")
    golden = bytes.fromhex(
        "0662ee15af9ad79b7e0eef8984dd6c43a7b88b01bd3184727eb5330f34c7d7932e32e75cca8fa586"
    )
    assert out == golden
    assert cipher.nonce == 258
    cipher.destroy()


def test_handshake_xx_and_bidirectional_transport() -> None:
    """完整 Noise XX 三步握手（m1=32B, m2=96B, m3=64B）与双向信封加解密。"""
    initiator = NoiseHandshakeInitiator()
    responder = NoiseHandshakeResponder()

    m1 = initiator.write_message_1()
    assert len(m1) == 32
    m2 = responder.read_message_1_and_write_message_2(m1)
    assert len(m2) == 96
    m3, client_pair = initiator.read_message_2_and_write_message_3(m2)
    assert len(m3) == 64
    server_pair = responder.read_message_3(m3)

    resp_env = encode_response_envelope(
        ServiceFrame(7, ApplicationResponse(200, [], "Muse π".encode(), True))
    )
    ct_resp = server_pair.encrypt_chunk(resp_env)
    pt_resp = client_pair.decrypt_chunk(ct_resp)
    assert pt_resp == resp_env
    decoded_resp = decode_response_envelope(pt_resp)
    assert decoded_resp.stream_id == 7

    req_env = encode_request_envelope(
        ServiceFrame(11, ApplicationRequest("GET", "/probe", [], b"", True))
    )
    ct_req = client_pair.encrypt_chunk(req_env)
    pt_req = server_pair.decrypt_chunk(ct_req)
    assert pt_req == req_env
    svc, decoded_req = decode_request_envelope(pt_req)
    assert svc == 0
    assert decoded_req.stream_id == 11

    client_pair.destroy()
    server_pair.destroy()


def test_tampered_handshake_and_nonce_overflow_rejected() -> None:
    """篡改握手密文标签、非预期长度及 Nonce 溢出必须严格抛出 MuseProtocolError。"""
    initiator = NoiseHandshakeInitiator()
    responder = NoiseHandshakeResponder()
    m1 = initiator.write_message_1()
    m2 = bytearray(responder.read_message_1_and_write_message_2(m1))
    m2[-1] ^= 0xFF
    with pytest.raises(MuseProtocolError):
        initiator.read_message_2_and_write_message_3(bytes(m2))

    # 篡改 m3
    ini2 = NoiseHandshakeInitiator()
    rsp2 = NoiseHandshakeResponder()
    m2_ok = rsp2.read_message_1_and_write_message_2(ini2.write_message_1())
    m3_ok, _ = ini2.read_message_2_and_write_message_3(m2_ok)
    bad_m3 = bytearray(m3_ok)
    bad_m3[10] ^= 0x01
    with pytest.raises(MuseProtocolError):
        rsp2.read_message_3(bytes(bad_m3))

    # Nonce 溢出与销毁后复用
    with pytest.raises(MuseProtocolError):
        build_big_endian_nonce(MAX_NONCE)
    st = NoiseCipherState(b"\x01" * 32)
    st.destroy()
    with pytest.raises(MuseProtocolError):
        st.encrypt_with_ad(b"", b"hello")
