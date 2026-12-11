"""全链路递归脱敏器与日志过滤器单元测试。"""

from __future__ import annotations

import base64
import hashlib
import logging
import time
from pathlib import Path

from botbod_hub.config import load_config
from botbod_hub.security import (
    AuditLedger,
    DevicePolicyState,
    PolicyContext,
    PolicyEngine,
    RedactingLogFilter,
    contains_unredacted_secret,
    mask_secrets,
    redact_value,
    summarize_params,
)
from botbod_hub.security.redaction import MAX_REDACT_TEXT_CHARS


def test_mask_secrets_covers_all_token_formats(secret_samples: dict[str, str]) -> None:
    for name, raw in secret_samples.items():
        masked = mask_secrets(f"prefix {raw} suffix")
        assert raw not in masked, f"{name} 未被完整脱敏: {masked}"
        assert "***" in masked


def test_redact_value_recursive_data_b64_and_sensitive_keys(
    secret_samples: dict[str, str],
) -> None:
    raw_bytes = b"snapshot-frame-bytes"
    b64_str = base64.b64encode(raw_bytes).decode("ascii")
    nested = {
        "node_id": "esp32-desk-01",
        "payload": {
            "items": [
                {"data_b64": b64_str, "sdk_token": secret_samples["legacy_token"]},
                {"nested_auth": secret_samples["authorization_header"]},
            ],
            "blob": b"raw-binary-chunk",
        },
        "tuple_vals": (secret_samples["openai_like"], 42, True, None),
    }

    redacted = redact_value(nested)
    item0 = redacted["payload"]["items"][0]
    assert "data_b64" not in item0
    assert item0["data_len"] == len(raw_bytes)
    assert item0["data_sha256"] == hashlib.sha256(raw_bytes).hexdigest()
    assert item0["sdk_token"] == "***"
    assert redacted["payload"]["items"][1]["nested_auth"] == "Authorization: ***"
    assert redacted["payload"]["blob"] == {
        "data_len": 16,
        "data_sha256": hashlib.sha256(b"raw-binary-chunk").hexdigest(),
    }
    assert redacted["tuple_vals"] == ["***", 42, True, None]

    found, detail = contains_unredacted_secret(redacted)
    assert not found, f"已脱敏结构不应误报: {detail}"


def test_contains_unredacted_secret_detects_leaks_and_ignores_redacted(
    secret_samples: dict[str, str],
) -> None:
    assert contains_unredacted_secret({"data_b64": "YWJj"})[0] is True
    assert contains_unredacted_secret({"sdk_token": "plain_secret_value"})[0] is True
    assert contains_unredacted_secret({"nested": [secret_samples["legacy_token"]]})[0] is True
    assert contains_unredacted_secret({"header": secret_samples["kv_api_key"]})[0] is True

    # 已脱敏输出不应被误判
    clean = summarize_params(
        "botbod_speak",
        {
            "auth": secret_samples["bearer_bbdt"],
            "header": secret_samples["kv_api_key"],
            "sdk_token": secret_samples["legacy_token"],
        },
    )
    assert clean == {"auth": "***", "header": "api_key=***", "sdk_token": "***"}
    assert contains_unredacted_secret(clean) == (False, None)


def test_redact_value_handles_cycles_depth_and_multiline() -> None:
    cyclic: dict[str, object] = {"ok": "hello"}
    cyclic["self"] = cyclic
    res = redact_value(cyclic)
    assert res["self"] == "<redacted:cycle>"

    deep: dict[str, object] = {"leaf": "Bearer bbdt_secret_99"}
    for _ in range(40):
        deep = {"next": deep}
    deep_res = redact_value(deep, _max_depth=10)
    assert "bbdt_secret_99" not in str(deep_res)

    multiline = "第一行\nAuthorization: Bearer top_secret_val\r\n第二行中文"
    masked_multiline = mask_secrets(multiline)
    assert "top_secret_val" not in masked_multiline
    assert "Authorization: ***" in masked_multiline


def test_redacting_log_filter(secret_samples: dict[str, str]) -> None:
    filt = RedactingLogFilter()
    record = logging.LogRecord(
        name="botbod.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="请求失败 token=%s header=%s",
        args=(secret_samples["legacy_token"], secret_samples["authorization_header"]),
        exc_info=None,
    )
    assert filt.filter(record) is True
    rendered = record.getMessage()
    assert secret_samples["legacy_token"] not in rendered
    assert "secret-xyz-9999" not in rendered
    assert "***" in rendered


def test_redact_and_detect_data_b64_case_variants() -> None:
    raw = b"case-variant-payload"
    b64 = base64.b64encode(raw).decode("ascii")
    expected_sha = hashlib.sha256(raw).hexdigest()

    for key_variant in ("DATA_B64", "Data_b64", "dAtA_b64"):
        summary = summarize_params("botbod_capture_snapshot", {key_variant: b64})
        assert key_variant not in summary
        assert all(k.lower() != "data_b64" for k in summary)
        assert summary["data_len"] == len(raw)
        assert summary["data_sha256"] == expected_sha
        assert contains_unredacted_secret(summary) == (False, None)

        detected, detail = contains_unredacted_secret({key_variant: b64})
        assert detected is True
        assert detail is not None

    # 正常中文描述中出现 data_b64 字样不可误报
    assert contains_unredacted_secret("本地相机已授权且指示灯点亮（通用 data_b64 已脱敏）") == (
        False,
        None,
    )


def test_redact_value_non_string_data_b64_types() -> None:
    cases = [
        {"data_b64": b"raw-bytes"},
        {"DATA_B64": bytearray(b"raw-bytearray")},
        {"data_b64": ["Bearer bbdt_list_secret_01", {"token": "plain-list-tok"}]},
        {"Data_b64": {"nested_data_b64": "YWJj", "api_key": "sk-" + "nestedSecret1234"}},
        {"data_b64": 12345},
        {"DATA_B64": None},
    ]
    for payload in cases:
        redacted = redact_value(payload)
        assert isinstance(redacted, dict)
        assert all(k.lower() != "data_b64" for k in redacted)
        assert contains_unredacted_secret(redacted) == (False, None)
        assert "bbdt_list_secret_01" not in str(redacted)
        assert "plain-list-tok" not in str(redacted)
        assert "nestedSecret1234" not in str(redacted)


def test_mask_secrets_truncation_boundary_never_triggers_false_positive(
    tmp_path: Path,
) -> None:
    # 1. 构造恰好落在 16384 边界切碎占位符的各类长文本
    boundary_payloads = [
        ("x " * 8185) + "Authorization: Bearer secret123",
        ("x " * 8188) + "api_key=secret123",
        ("x " * 8189) + 'token="secret123"',
        ("x " * 8186) + "hatch_refresh:rt_secret_boundary_123",
    ]
    ledger = AuditLedger(tmp_path / "boundary.jsonl", tmp_path / "boundary.sqlite3")
    for text in boundary_payloads:
        masked = mask_secrets(text)
        assert len(masked) <= MAX_REDACT_TEXT_CHARS + len("...<truncated>")
        assert "secret123" not in masked
        assert "rt_secret_boundary_123" not in masked
        assert contains_unredacted_secret(masked) == (False, None)
        ledger.append(
            command="botbod_speak",
            params={"text": text},
            layer1="allow",
            layer2="allow",
            final="allow",
            reason=text,
        )

    assert ledger.verify().passed is True

    # 2. 自定义小 max_chars 精确压在占位星号内部
    short_masked = mask_secrets("prefix api_key=demo_secret_val", max_chars=16)
    assert "demo_secret_val" not in short_masked
    assert contains_unredacted_secret(short_masked) == (False, None)


def test_mask_secrets_no_redos_on_long_contiguous_alnum() -> None:
    payload = "a" * 32768
    start = time.monotonic()
    masked = mask_secrets(payload)
    detected = contains_unredacted_secret(payload)
    elapsed = time.monotonic() - start
    assert elapsed < 2.0
    assert detected == (False, None)
    assert masked.endswith("...<truncated>")


def test_mask_secrets_long_whitespace_across_truncation_never_poisons_ledger(
    tmp_path: Path,
) -> None:
    from botbod_hub.security import verify_ledger

    poison_candidates = [
        ("A" * (MAX_REDACT_TEXT_CHARS - 315))
        + "Authorization:"
        + (" " * 300)
        + "Bearer secret_token_xyz",
        ("A" * (MAX_REDACT_TEXT_CHARS - 309))
        + "api_key="
        + (" " * 300)
        + "secret_value_123",
        ("中" * (MAX_REDACT_TEXT_CHARS - 320))
        + "Authorization: Bearer "
        + (" " * 320)
        + "secret_cn_99",
    ]
    jsonl_path = tmp_path / "no_self_poison.jsonl"
    db_path = tmp_path / "no_self_poison.sqlite3"
    ledger = AuditLedger(jsonl_path, db_path)

    start = time.monotonic()
    for idx, payload in enumerate(poison_candidates):
        masked = mask_secrets(payload)
        assert "secret_token_xyz" not in masked
        assert "secret_value_123" not in masked
        assert "secret_cn_99" not in masked
        assert contains_unredacted_secret(masked) == (False, None)
        ledger.append(
            command="botbod_speak",
            params={"text": payload, "idx": idx},
            layer1="allow",
            layer2="allow",
            final="allow",
            reason=payload,
        )
    elapsed = time.monotonic() - start
    assert elapsed < 1.0

    # 校验首次离线核验通过，且可继续正常追加后续记录
    vr1 = verify_ledger(jsonl_path, db_path)
    assert vr1.exit_code == 0
    assert vr1.passed is True
    assert vr1.row_count == len(poison_candidates)

    ledger.append(
        command="botbod_speak",
        params={"text": "followup-ok"},
        layer1="allow",
        layer2="allow",
        final="allow",
        reason="后续正常条目",
    )
    vr2 = verify_ledger(jsonl_path, db_path)
    assert vr2.exit_code == 0
    assert vr2.passed is True
    assert vr2.row_count == len(poison_candidates) + 1


def test_multiline_quoted_credentials_redacted_across_mask_log_truncation_and_policy(
    tmp_path: Path,
) -> None:
    cases = [
        ('token="ab\ncd"', 'token="***"'),
        ("api_key='xy\nzz'", "api_key='***'"),
        ('password="line1\r\nline2"', 'password="***"'),
        (
            'first token="ab\ncd" and second api_key=\'xy\nzz\'',
            'first token="***" and second api_key=\'***\'',
        ),
    ]
    for raw, expected in cases:
        masked = mask_secrets(raw)
        assert masked == expected
        assert contains_unredacted_secret(masked) == (False, None)

        # 日志过滤器同样必须完整脱敏多行带引号凭据
        filt = RedactingLogFilter()
        rec = logging.LogRecord(
            name="botbod.test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="config %s",
            args=(raw,),
            exc_info=None,
        )
        assert filt.filter(rec) is True
        rendered = rec.getMessage()
        assert rendered == f"config {expected}"
        assert contains_unredacted_secret(rendered) == (False, None)

    # 超长文本前置多行凭据在先脱敏后截断时应保留主体载荷且无残留
    long_payload = 'prefix token="ab\ncd" ' + ("Z" * 16434)
    long_masked = mask_secrets(long_payload)
    assert long_masked.startswith('prefix token="***" ZZZ')
    assert len(long_masked) > 16000
    assert long_masked.endswith("...<truncated>")
    assert contains_unredacted_secret(long_masked) == (False, None)

    # 策略引擎写入账本链路不得因多行凭据误触发 AUDIT_LEDGER_FAILURE
    jsonl_path = tmp_path / "multiline_policy.jsonl"
    db_path = tmp_path / "multiline_policy.sqlite3"
    ledger = AuditLedger(jsonl_path, db_path)
    engine = PolicyEngine(config=load_config(), ledger=ledger)
    dev = DevicePolicyState(node_id="node-a", online=True)

    decision = engine.evaluate(
        PolicyContext(
            command="botbod_speak",
            node_id="node-a",
            params={"text": 'note: token="abc\ndef"\napi_key=\'xy\nzz\''},
            device=dev,
        )
    )
    assert decision.allowed is True
    assert decision.internal_code is None
    assert decision.audit_entry_hash is not None
    assert ledger.verify().passed is True


def test_mask_secrets_no_redos_on_unclosed_quote_long_text() -> None:
    # 1. 不含空白分隔的未闭合引号超长串应直接兜底脱敏且线性耗时
    unclosed_direct = [
        ('token="' + ("a" * 65536), 'token="***'),
        ("api_key='" + ("b" * 65536), "api_key='***"),
        ('token="' + (r'\"' * 32768), 'token="***'),
        (("token_" * 50) + 'token="' + ("a" * 65536), ("token_" * 50) + 'token="***'),
    ]
    start = time.monotonic()
    for payload, expected in unclosed_direct:
        raw_pass = mask_secrets(payload, max_chars=0)
        assert raw_pass == expected
        assert contains_unredacted_secret(raw_pass) == (False, None)
        truncated = mask_secrets(payload)
        assert truncated == expected
        assert contains_unredacted_secret(truncated) == (False, None)

    # 2. 带前置主体或带引号内空白的 64K 串（迫使 7a/7b/9c 扫描全串）必须保持线性耗时且保留截断主体
    unclosed_body = [
        ("a" * 32768) + ' token="' + ("b" * 32768),
        'token=" ' + ("a" * 65536),
        'token=" ' + (r'\"' * 32768),
        ("token_" * 200) + '="' + (r'\"' * 32768),
        r'payload="{\"token\":\"' + ("a" * 65536),
    ]
    for payload in unclosed_body:
        raw_pass = mask_secrets(payload, max_chars=0)
        assert len(raw_pass) >= 32768
        truncated = mask_secrets(payload)
        assert len(truncated) > 16000
        assert truncated.endswith("...<truncated>")
        assert contains_unredacted_secret(truncated) == (False, None)
    elapsed = time.monotonic() - start
    assert elapsed < 2.0


def test_unclosed_escaped_and_multiline_colon_credentials(tmp_path: Path) -> None:
    # 1. 短/跨行/单字符未闭合引号、空引号保留、转义引号闭合与跨行冒号 JSON/YAML 脱敏
    cases = [
        ('token="secret123', 'token="***'),
        ("api_key='secret456", "api_key='***"),
        ('token="a', 'token="***'),
        ('token="ab\ncd', 'token="***\ncd'),
        ("api_key='xy\nzz", "api_key='***\nzz"),
        ('token=""', 'token=""'),
        ("token=''", "token=''"),
        (r'token="ab\"cd_leaked_secret"', 'token="***"'),
        (r"api_key='xy\'zz_leaked_secret'", "api_key='***'"),
        (r'token="ab\"cd_unclosed', 'token="***'),
        ('password="line1\\"line2_leak\nline3"', 'password="***"'),
        ('{"token": "ab\ncd"}', '{"token": "***"}'),
        ("{'api_key': 'xy\nzz'}", "{'api_key': '***'}"),
        ('"password": "line1\r\nline2"', '"password": "***"'),
        (r'{"token": "ab\"cd_leak"}', '{"token": "***"}'),
        (
            r'payload="{\"token\":\"secret123\",\"note\":\"ok\"}"',
            r'payload="{\"token\":\"***\",\"note\":\"ok\"}"',
        ),
        ('token: plain_secret_99', 'token: ***'),
        ('{"token": ""}', '{"token": ""}'),
        ("{'api_key': ''}", "{'api_key': ''}"),
        ('{"token": null}', '{"token": null}'),
        ('{"token": {"nested": "ok"}}', '{"token": {"nested": "ok"}}'),
    ]
    filt = RedactingLogFilter()
    for raw, expected in cases:
        masked = mask_secrets(raw)
        assert masked == expected, f"脱敏结果不符: {raw!r} -> {masked!r}"
        assert contains_unredacted_secret(masked) == (False, None)

        rec = logging.LogRecord(
            name="botbod.test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="payload %s",
            args=(raw,),
            exc_info=None,
        )
        assert filt.filter(rec) is True
        rendered = rec.getMessage()
        assert rendered == f"payload {expected}"
        assert contains_unredacted_secret(rendered) == (False, None)

    # 2. 超长未闭合引号跨 16K 截断保留有效载荷主体，不砍光后续文本
    long_unclosed = 'prefix token="ab ' + ("Z" * 16434)
    long_masked = mask_secrets(long_unclosed)
    assert long_masked.startswith('prefix token="*** ZZZ')
    assert len(long_masked) > 16000
    assert long_masked.endswith("...<truncated>")
    assert contains_unredacted_secret(long_masked) == (False, None)

    # 3. 策略引擎写入账本链路不得触发 AUDIT_LEDGER_FAILURE 且账本校验通过
    ledger = AuditLedger(tmp_path / "unclosed_policy.jsonl", tmp_path / "unclosed_policy.sqlite3")
    engine = PolicyEngine(config=load_config(), ledger=ledger)
    dev = DevicePolicyState(node_id="node-a", online=True)
    for raw in (
        'token="secret123',
        'token="ab\ncd',
        "api_key='xy\nzz",
        'token="a',
        r'token="ab\"cd_leaked_secret"',
        '{"token": "ab\ncd"}',
    ):
        dec = engine.evaluate(
            PolicyContext(
                command="botbod_speak",
                node_id="node-a",
                params={"text": raw},
                device=dev,
            )
        )
        assert dec.allowed is True, f"不应误触发闭锁: {raw!r} -> {dec}"
        assert dec.internal_code is None
        assert dec.audit_entry_hash is not None
    assert ledger.verify().passed is True


def test_redact_value_and_leak_detector_cover_data_base64_and_credentials_json() -> None:
    """验证 data_base64 与 credentials_json 均自动脱敏且被泄漏检测器拦截。"""
    raw_bytes = b"\xff\xd8\xff\xe0camera-jpeg-frame\xff\xd9"
    b64_str = base64.b64encode(raw_bytes).decode("ascii")
    payload = {
        "format": "jpeg-base64",
        "data_base64": b64_str,
        "credentials_json": '{"access_token":"secret_a","refresh_token":"hatch_refresh:secret_r"}',
    }
    assert contains_unredacted_secret(payload)[0] is True
    assert contains_unredacted_secret({"data_base64": b64_str})[0] is True
    assert contains_unredacted_secret({"credentials_json": '{"access_token":"abc"}'})[0] is True

    redacted = redact_value(payload)
    assert "data_base64" not in redacted
    assert redacted["data_len"] == len(raw_bytes)
    assert redacted["data_sha256"] == hashlib.sha256(raw_bytes).hexdigest()
    assert redacted["credentials_json"] == "***"
    assert contains_unredacted_secret(redacted) == (False, None)


def test_redacting_log_filter_preserves_uvicorn_access_5_tuple_and_formats_cleanly() -> None:
    """验证 uvicorn.access 5 元组日志保留模板与非字符串类型、逐项脱敏且 AccessFormatter 零报错。"""
    from uvicorn.logging import AccessFormatter

    filt = RedactingLogFilter()
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=(
            "127.0.0.1:54321",
            "GET",
            "/v1/items?token=bbdt_secret_9988&api_key=sk-testSecretKey9999",
            "1.1",
            200,
        ),
        exc_info=None,
    )

    # 连续经过两次过滤（模拟同时挂载于 logger 与 handler）仍须保持幂等且保留 5 元组结构
    assert filt.filter(record) is True
    assert filt.filter(record) is True
    assert record.msg == '%s - "%s %s HTTP/%s" %d'
    assert isinstance(record.args, tuple)
    assert len(record.args) == 5
    assert isinstance(record.args[4], int)
    assert record.args[4] == 200
    assert "bbdt_secret_9988" not in record.args[2]
    assert "sk-testSecretKey9999" not in record.args[2]
    assert "***" in record.args[2]

    # 真实交由 uvicorn AccessFormatter 解包 5 元组渲染，绝不得抛出 ValueError
    formatter = AccessFormatter(
        fmt='%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s',
        use_colors=False,
    )
    rendered = formatter.format(record)
    assert "127.0.0.1:54321" in rendered
    assert "GET /v1/items?" in rendered
    assert "200" in rendered
    assert "bbdt_secret_9988" not in rendered
    assert "sk-testSecretKey9999" not in rendered
    assert contains_unredacted_secret(rendered) == (False, None)

    # 普通非 uvicorn.access 日志保持既有拼接脱敏并清空 args 的行为不变
    normal = logging.LogRecord(
        name="botbod_hub.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=2,
        msg="普通请求 %s %s %s %s %d",
        args=("a", "b", "Bearer bbdt_normal_secret_1", "d", 200),
        exc_info=None,
    )
    assert filt.filter(normal) is True
    assert normal.args == ()
    assert "bbdt_normal_secret_1" not in normal.getMessage()
    assert "***" in normal.getMessage()


