"""Standard Webhooks 签发、双密钥轮转验签、时间窗与 ReplayGuard 防重放测试。"""

from __future__ import annotations

import base64
import concurrent.futures

import pytest

from adapters._sdk import (
    ReplayGuard,
    WebhookBadRequestError,
    WebhookReplayError,
    WebhookUnauthorizedError,
    compute_webhook_signature,
    decode_webhook_secret,
    sign_webhook,
    verify_webhook,
)


def _make_whsec(raw: bytes) -> str:
    return "whsec_" + base64.b64encode(raw).decode("ascii")


def test_sign_and_verify_webhook_roundtrip() -> None:
    secret = _make_whsec(b"botbod-unit-test-secret-01")
    payload = b'{"event":"task.done","ok":true}'
    fixed_now = 1_796_335_200

    headers = sign_webhook(secret, payload, msg_id="msg_fixed_001", timestamp=fixed_now)
    assert set(headers.keys()) == {"webhook-id", "webhook-timestamp", "webhook-signature"}
    assert headers["webhook-signature"].startswith("v1,")

    # 校验大小写不敏感请求头同样放行
    mixed_case_headers = {
        "Webhook-Id": headers["webhook-id"],
        "WEBHOOK-TIMESTAMP": headers["webhook-timestamp"],
        "Webhook-Signature": headers["webhook-signature"],
    }
    verified = verify_webhook(mixed_case_headers, payload, secret, now=fixed_now + 120)
    assert verified.msg_id == "msg_fixed_001"
    assert verified.timestamp == fixed_now
    assert verified.payload == payload
    assert verified.matched_version == "v1"


def test_key_rotation_multiple_space_separated_signatures() -> None:
    old_secret = _make_whsec(b"old-key-material-0001")
    new_secret = _make_whsec(b"new-key-material-0002")
    payload = '{"hello":"rotation"}'
    ts = 1_796_335_300

    sig_old = compute_webhook_signature(old_secret, "msg_rot_1", ts, payload)
    sig_new = compute_webhook_signature(new_secret, "msg_rot_1", ts, payload)
    headers = {
        "webhook-id": "msg_rot_1",
        "webhook-timestamp": str(ts),
        "webhook-signature": f"{sig_old} {sig_new}",
    }

    # 仅配置旧密钥或仅配置新密钥均可验签放行
    assert verify_webhook(headers, payload, [old_secret], now=ts).msg_id == "msg_rot_1"
    assert verify_webhook(headers, payload, [new_secret], now=ts).msg_id == "msg_rot_1"

    # 带有干扰无效签名 + 合法新签名也应放行
    headers_with_noise = {
        **headers,
        "webhook-signature": f"v1,AAAAinvalidBase64== {sig_new}",
    }
    assert verify_webhook(headers_with_noise, payload, [new_secret], now=ts).msg_id == "msg_rot_1"


def test_missing_headers_or_bad_timestamp_returns_400() -> None:
    secret = _make_whsec(b"bad-req-secret-key")
    payload = b"{}"
    ts = 1_796_335_400
    valid_headers = sign_webhook(secret, payload, msg_id="msg_400", timestamp=ts)

    for missing_key in ("webhook-id", "webhook-timestamp", "webhook-signature"):
        bad = {k: v for k, v in valid_headers.items() if k != missing_key}
        with pytest.raises(WebhookBadRequestError) as exc_info:
            verify_webhook(bad, payload, secret, now=ts)
        assert exc_info.value.http_status == 400

    for bad_ts in ("abc", "12.34", "true", "1796335400ms"):
        bad = {**valid_headers, "webhook-timestamp": bad_ts}
        with pytest.raises(WebhookBadRequestError) as exc_info:
            verify_webhook(bad, payload, secret, now=ts)
        assert exc_info.value.http_status == 400


def test_expired_window_or_tampered_payload_or_bad_sig_returns_401() -> None:
    secret = _make_whsec(b"unauth-secret-key")
    payload = b'{"amount":100}'
    ts = 1_796_335_500
    headers = sign_webhook(secret, payload, msg_id="msg_401", timestamp=ts)

    # 早于当前 600 秒超出 300s 容差窗 -> 401
    with pytest.raises(WebhookUnauthorizedError) as exc_expired:
        verify_webhook(headers, payload, secret, tolerance_seconds=300, now=ts + 600)
    assert exc_expired.value.http_status == 401

    # 载荷篡改 1 字节 -> 401
    with pytest.raises(WebhookUnauthorizedError) as exc_tampered:
        verify_webhook(headers, b'{"amount":101}', secret, now=ts)
    assert exc_tampered.value.http_status == 401

    # 错签名格式或无效签名 -> 401
    with pytest.raises(WebhookUnauthorizedError) as exc_fmt:
        verify_webhook({**headers, "webhook-signature": "v2,notv1"}, payload, secret, now=ts)
    assert exc_fmt.value.http_status == 401

    # 拒绝空密钥与无 whsec_ 前缀密钥降级
    for bad_secret in ("", "   ", b"", "whsec_", "whsec_!invalid!", "plain-raw-secret"):
        with pytest.raises(WebhookUnauthorizedError):
            decode_webhook_secret(bad_secret)


def test_replay_guard_blocks_duplicate_after_valid_sig_and_thread_safe() -> None:
    now_clock = [1000.0]
    guard = ReplayGuard(ttl_seconds=300.0, max_entries=100, clock=lambda: now_clock[0])
    secret = _make_whsec(b"replay-secret-key")
    payload = b'{"event":"ping"}'
    ts = 1_796_335_600
    headers = sign_webhook(secret, payload, msg_id="msg_replay_1", timestamp=ts)

    # 先发送一次未通过验签的伪造请求，绝不可污染防重放缓存
    with pytest.raises(WebhookUnauthorizedError):
        verify_webhook(headers, b'{"event":"tampered"}', secret, now=ts, replay_guard=guard)
    assert guard.size() == 0

    # 首次合法请求通过
    verified = verify_webhook(headers, payload, secret, now=ts, replay_guard=guard)
    assert verified.msg_id == "msg_replay_1"
    assert guard.size() == 1

    # 5 分钟内重复投递同 webhook-id 被拦截 -> 409
    with pytest.raises(WebhookReplayError) as exc_replay:
        verify_webhook(headers, payload, secret, now=ts + 10, replay_guard=guard)
    assert exc_replay.value.http_status == 409

    # 超过 300s 过期后缓存清除
    now_clock[0] += 301.0
    assert guard.size() == 0

    # 并发场景下同一 key 仅允许恰好 1 个线程通过
    race_guard = ReplayGuard(ttl_seconds=300.0)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(lambda _: race_guard.check_and_record_sync("race_key"), range(16)))
    assert outcomes.count(True) == 1
    assert outcomes.count(False) == 15


def test_non_ascii_signature_and_extreme_or_negative_timestamps() -> None:
    secret = _make_whsec(b"hardening-secret-key")
    payload = b'{"event":"hardening"}'
    ts = 1_796_335_700
    valid_headers = sign_webhook(secret, payload, msg_id="msg_hard_1", timestamp=ts)

    # 非 ASCII 签名串绝不触发 hmac.compare_digest TypeError，统一返回 401
    for bad_sig in ("v1,你好", "v1,αβγδ", "v1,AAAA== v1,中文签名"):
        with pytest.raises(WebhookUnauthorizedError) as exc_sig:
            verify_webhook(
                {**valid_headers, "webhook-signature": bad_sig},
                payload,
                secret,
                now=ts,
            )
        assert exc_sig.value.http_status == 401

    # 5000 位超长数字、超 20 位数字、阿拉伯文数字及负整数时间戳一律返回 400
    for bad_ts in ("9" * 5000, "1" * 21, "١٨٠٠٠٠٠٠٠٠", "-100", "+1796335700"):
        with pytest.raises(WebhookBadRequestError) as exc_ts:
            verify_webhook(
                {**valid_headers, "webhook-timestamp": bad_ts},
                payload,
                secret,
                now=0 if bad_ts == "-100" else ts,
            )
        assert exc_ts.value.http_status == 400

    # 签发函数拒绝负整数与布尔时间戳
    with pytest.raises(WebhookBadRequestError):
        compute_webhook_signature(secret, "msg_neg", -100, payload)
    with pytest.raises(WebhookBadRequestError):
        compute_webhook_signature(secret, "msg_bool", True, payload)  # type: ignore[arg-type]
    with pytest.raises(WebhookBadRequestError):
        sign_webhook(secret, payload, msg_id="msg_neg_2", timestamp=-1)
