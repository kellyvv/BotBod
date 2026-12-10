"""第 2 轮安全加固与边界回归单元测试（覆盖 SSRF、验签绕过、审批重放、异常链与单飞锁）。"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import httpx
import pytest
from _xiaodou_test_support import (
    MockOpenPlatformServer,
    MutableClock,
    make_approval_decision,
    make_turn_context,
    sign_dingtalk_callback,
    sign_feishu_callback,
)
from botbod_adapter_bytedance_xiaodou import (
    DEFAULT_FEISHU_ALLOWED_HOSTS,
    DingTalkConfig,
    FeishuConfig,
    OpenConnectorConfig,
    TransportMode,
    XiaodouAdapter,
    XiaodouConfig,
    XiaodouRedactingFilter,
    validate_outbound_base_url,
)
from botbod_adapter_bytedance_xiaodou._sdk_compat import (
    AdapterError,
    AdapterErrorCode,
    ApprovalDecisionValue,
    AsyncQueueEventSink,
    EventType,
    OriginWidget,
    TurnContext,
    TurnModality,
)
from jsonschema import Draft202012Validator

REPO_ROOT = Path(__file__).resolve().parents[3]
EVENTS_SCHEMA = json.loads(
    (REPO_ROOT / "spec" / "adapter-abi" / "v1" / "events.schema.json").read_text(encoding="utf-8")
)
EVENTS_VALIDATOR = Draft202012Validator(EVENTS_SCHEMA)


async def test_ssrf_private_ip_query_fragment_and_open_connector_blocked() -> None:
    """R2-SEC-01: 阻断云元数据/内网 IP（即使列入 allowed_hosts）、查询串锚点与非本地 HTTP。"""
    forbidden_hosts = [
        ("http://169.254.169.254/latest/meta-data", "169.254.169.254"),
        ("https://169.254.169.254", "169.254.169.254"),
        ("http://10.0.0.1", "10.0.0.1"),
        ("http://172.16.0.10", "172.16.0.10"),
        ("http://192.168.1.1", "192.168.1.1"),
        ("http://[fe80::1]", "fe80::1"),
        ("http://[fc00::1]", "fc00::1"),
        ("http://[::ffff:169.254.169.254]", "::ffff:169.254.169.254"),
        ("https://metadata.google.internal", "metadata.google.internal"),
    ]
    for bad_url, bad_host in forbidden_hosts:
        with pytest.raises(AdapterError) as exc_info:
            XiaodouAdapter(
                XiaodouConfig(
                    transport_mode=TransportMode.FEISHU,
                    allowed_hosts=[bad_host],
                    feishu=FeishuConfig(base_url=bad_url),
                )
            )
        assert exc_info.value.code == AdapterErrorCode.PERMISSION_DENIED

    # 严格禁止查询参数与锚点片段
    for bad_suffix_url in (
        "https://open.feishu.cn/custom?leak=1",
        "https://open.feishu.cn/custom#frag",
        "https://open.feishu.cn?",
        "https://open.feishu.cn#",
    ):
        with pytest.raises(AdapterError) as suffix_exc:
            validate_outbound_base_url(
                bad_suffix_url,
                default_hosts=DEFAULT_FEISHU_ALLOWED_HOSTS,
            )
        assert suffix_exc.value.code == AdapterErrorCode.PERMISSION_DENIED

    # 非本地测试桩域名禁止走明文 HTTP，必须使用 HTTPS
    with pytest.raises(AdapterError) as http_exc:
        validate_outbound_base_url(
            "http://proxy.feishu-corp.example:8443",
            default_hosts=DEFAULT_FEISHU_ALLOWED_HOSTS,
            extra_allowed_hosts=["proxy.feishu-corp.example"],
        )
    assert http_exc.value.code == AdapterErrorCode.PERMISSION_DENIED
    assert (
        validate_outbound_base_url(
            "https://proxy.feishu-corp.example:8443",
            default_hosts=DEFAULT_FEISHU_ALLOWED_HOSTS,
            extra_allowed_hosts=["proxy.feishu-corp.example"],
        )
        == "https://proxy.feishu-corp.example:8443"
    )

    # 合法本机回环/测试桩显式放行时允许 HTTP
    for stub_url, stub_host in (
        ("http://127.0.0.1:8080", "127.0.0.1"),
        ("http://[::1]:8080", "::1"),
        ("http://localhost:9000", "localhost"),
        ("http://stub.feishu.test", "stub.feishu.test"),
    ):
        assert (
            validate_outbound_base_url(
                stub_url,
                default_hosts=DEFAULT_FEISHU_ALLOWED_HOSTS,
                extra_allowed_hosts=[stub_host],
            )
            == stub_url
        )

    # OpenConnectorConfig.endpoint_url 必须经过同等严格的校验
    for bad_oc_url, oc_hosts in (
        ("http://169.254.169.254/latest/meta-data/", []),
        ("http://169.254.169.254/latest/meta-data/", ["169.254.169.254"]),
        ("https://open.feishu.cn?token=1", ["open.feishu.cn"]),
        ("http://evil.connector.example", ["evil.connector.example"]),
    ):
        with pytest.raises(AdapterError) as oc_exc:
            OpenConnectorConfig(endpoint_url=bad_oc_url, allowed_hosts=oc_hosts)
        assert oc_exc.value.code == AdapterErrorCode.PERMISSION_DENIED

    valid_oc = OpenConnectorConfig(
        endpoint_url="https://connector.xiaodou.example:8443/",
        allowed_hosts=["connector.xiaodou.example"],
    )
    assert valid_oc.endpoint_url == "https://connector.xiaodou.example:8443"


async def test_feishu_strip_signature_bypass_blocked_and_zero_inbound_creds_fail_closed(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """R2-SEC-02: 飞书双配禁止剥离签名头降级绕过；双平台零入站凭据安全闭锁。"""
    # 1. 飞书同时配置 encrypt_key 与 verification_token
    feishu_adapter = XiaodouAdapter(
        XiaodouConfig(
            transport_mode=TransportMode.FEISHU,
            feishu=FeishuConfig(
                app_id="cli_1",
                app_secret="sec_1",
                encrypt_key="enc_key_secret",
                verification_token="vtok_secret",
            ),
        ),
        http_transport=open_platform_server.build_transport(),
        clock=mock_clock,
    )
    sink = AsyncQueueEventSink()
    await feishu_adapter.subscribe_events(sink)

    # url_verification 挑战握手允许走明文 verification_token
    challenge_body = json.dumps(
        {"type": "url_verification", "token": "vtok_secret", "challenge": "chal-ok"}
    ).encode("utf-8")
    assert await feishu_adapter.handle_inbound_callback(
        {}, challenge_body, now=int(mock_clock.now)
    ) == {"challenge": "chal-ok"}

    # 普通事件剥离 X-Lark-Signature 等签名头但携带正确 token -> 必须拒绝返回 401
    event_body = json.dumps(
        {
            "schema": "2.0",
            "header": {"event_id": "evt-strip-sig-1", "token": "vtok_secret"},
            "event": {
                "message": {
                    "chat_id": "oc_1",
                    "message_type": "text",
                    "content": '{"text":"恶意剥离签名头"}',
                }
            },
        }
    ).encode("utf-8")
    with pytest.raises(AdapterError) as strip_exc:
        await feishu_adapter.handle_inbound_callback({}, event_body, now=int(mock_clock.now))
    assert strip_exc.value.code == AdapterErrorCode.AUTH_INVALID
    assert strip_exc.value.http_status == 401
    assert sink.qsize() == 0

    # 补全有效签名三请求头后同一 event_id 可正常处理
    valid_headers = sign_feishu_callback(
        timestamp=str(int(mock_clock.now)),
        nonce="n-ok",
        encrypt_key="enc_key_secret",
        body_bytes=event_body,
    )
    ok_res = await feishu_adapter.handle_inbound_callback(
        valid_headers, event_body, now=int(mock_clock.now)
    )
    assert ok_res["emitted_count"] == 1
    await feishu_adapter.close()

    # 2. 飞书零入站凭据默认安全闭锁
    feishu_no_inbound = XiaodouAdapter(
        XiaodouConfig(
            transport_mode=TransportMode.FEISHU,
            feishu=FeishuConfig(app_id="cli_1", app_secret="sec_1"),
        ),
        clock=mock_clock,
    )
    with pytest.raises(AdapterError) as f_closed:
        await feishu_no_inbound.handle_inbound_callback({}, event_body, now=int(mock_clock.now))
    assert f_closed.value.code == AdapterErrorCode.AUTH_INVALID
    assert f_closed.value.http_status == 401
    await feishu_no_inbound.close()

    # 3. 钉钉零入站凭据默认安全闭锁
    ding_no_inbound = XiaodouAdapter(
        XiaodouConfig(
            transport_mode=TransportMode.DINGTALK,
            dingtalk=DingTalkConfig(app_key="dk_1", app_secret="sec_1"),
        ),
        clock=mock_clock,
    )
    ding_body = json.dumps(
        {
            "eventId": "dt-no-auth-1",
            "conversationId": "cid_1",
            "msgtype": "text",
            "text": {"content": "hello"},
        }
    ).encode("utf-8")
    with pytest.raises(AdapterError) as d_closed:
        await ding_no_inbound.handle_inbound_callback({}, ding_body, now=int(mock_clock.now))
    assert d_closed.value.code == AdapterErrorCode.AUTH_INVALID
    assert d_closed.value.http_status == 401
    await ding_no_inbound.close()


async def test_approval_terminal_state_immutable_against_replay_and_bounded_caches(
    open_platform_server: MockOpenPlatformServer,
    mock_clock: MutableClock,
) -> None:
    """R2-SEC-03: 物理审批 DENY 后重放 APPROVE 必须拒绝且持续拦截；内部缓存有界淘汰。"""
    adapter = XiaodouAdapter(
        XiaodouConfig(
            transport_mode=TransportMode.FEISHU,
            feishu=FeishuConfig(app_id="cli_1", app_secret="sec_1", chat_id="oc_1"),
        ),
        http_transport=open_platform_server.build_transport(),
        clock=mock_clock,
    )

    deny_id = "44444444-4444-4444-8444-444444444444"
    adapter.register_pending_approval(
        approval_id=deny_id,
        session_id="oc_1",
        pending_text="绝不能因重放而放行的正文",
    )
    await adapter.submit_approval(
        deny_id,
        make_approval_decision(approval_id=deny_id, decision=ApprovalDecisionValue.DENY),
    )
    assert open_platform_server.feishu_send_calls == 0

    # 重放 APPROVE 试图翻盘 -> 必须拒绝且不可修改终态
    with pytest.raises(AdapterError) as replay_exc:
        await adapter.submit_approval(
            deny_id,
            make_approval_decision(approval_id=deny_id, decision=ApprovalDecisionValue.APPROVE),
        )
    assert replay_exc.value.code == AdapterErrorCode.PERMISSION_DENIED
    assert open_platform_server.feishu_send_calls == 0

    # 随后携带同一 approval_id 派发回合仍然必须被 PERMISSION_DENIED 阻断
    with pytest.raises(AdapterError) as dispatch_exc:
        await adapter.dispatch_turn(
            TurnContext(
                turn_id="turn-replay-blocked",
                node_id="esp32-1",
                bot_id="bytedance-xiaodou",
                session_id="oc_1",
                modality=TurnModality.TEXT,
                text="企图借重放绕过审批",
                origin_widget=OriginWidget(
                    widget_id="btn-1",
                    interaction_id="55555555-5555-4555-8555-555555555555",
                    option_index=0,
                    approval_id=deny_id,
                ),
            )
        )
    assert dispatch_exc.value.code == AdapterErrorCode.PERMISSION_DENIED
    assert open_platform_server.feishu_send_calls == 0

    # 禁止通过 register_pending_approval 覆盖已终态审批单
    with pytest.raises(AdapterError) as rereg_exc:
        adapter.register_pending_approval(
            approval_id=deny_id,
            session_id="oc_1",
            pending_text="覆写企图",
        )
    assert rereg_exc.value.code == AdapterErrorCode.PERMISSION_DENIED

    # 已批准审批单同样禁止重复提交二次外发
    ok_id = "66666666-6666-4666-8666-666666666666"
    adapter.register_pending_approval(
        approval_id=ok_id,
        session_id="oc_1",
        pending_text="只准发一次",
    )
    await adapter.submit_approval(
        ok_id,
        make_approval_decision(approval_id=ok_id, decision=ApprovalDecisionValue.APPROVE),
    )
    assert open_platform_server.feishu_send_calls == 1
    with pytest.raises(AdapterError) as dup_approve_exc:
        await adapter.submit_approval(
            ok_id,
            make_approval_decision(approval_id=ok_id, decision=ApprovalDecisionValue.APPROVE),
        )
    assert dup_approve_exc.value.code == AdapterErrorCode.APPROVAL_EXPIRED
    assert open_platform_server.feishu_send_calls == 1

    # 缓存容量上限淘汰验证（不超过 4096）
    for idx in range(4105):
        adapter.register_pending_approval(approval_id=f"bulk-{idx}", session_id="oc_1")
    assert len(adapter._approvals) <= 4096

    await adapter.close()


async def test_error_cause_chain_and_package_subloggers_redacted(
    mock_clock: MutableClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R2-SEC-04: AdapterError.cause/__cause__/__context__ 零明文泄露且全包日志器脱敏动态令牌。"""
    raw_app_secret = "RAW_APP_SECRET_991122"
    raw_init_token = "RAW_INIT_TOKEN_334455"

    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/open-apis/auth/v3/tenant_access_token/internal":
            return httpx.Response(
                401,
                json={
                    "code": 10014,
                    "msg": (
                        f"bad creds app_secret={raw_app_secret} "
                        f"tenant_access_token={raw_init_token} "
                        f"raw_echo={raw_app_secret}"
                    ),
                },
            )
        return httpx.Response(200, json={"code": 0})

    adapter = XiaodouAdapter(
        XiaodouConfig(
            transport_mode=TransportMode.FEISHU,
            feishu=FeishuConfig(
                app_id="cli_redaction",
                app_secret=raw_app_secret,
                access_token=raw_init_token,
            ),
        ),
        http_transport=httpx.MockTransport(_handler),
        clock=mock_clock,
    )

    with pytest.raises(AdapterError) as exc_info:
        await adapter.transport.ensure_access_token(force_refresh=True)

    err = exc_info.value
    for leaked in (raw_app_secret, raw_init_token):
        assert leaked not in err.message
        assert leaked not in err.to_envelope().message
        assert leaked not in str(err.cause)
        assert leaked not in str(err.__cause__)
        assert leaked not in str(err.__context__)

    # 确认包顶层与各子模块日志器挂载且不重复挂载过滤器
    for logger_name in (
        "botbod_adapter_bytedance_xiaodou",
        "botbod_adapter_bytedance_xiaodou.feishu",
        "botbod_adapter_bytedance_xiaodou.dingtalk",
        "botbod_adapter_bytedance_xiaodou.adapter",
    ):
        flt_count = sum(
            isinstance(f, XiaodouRedactingFilter) for f in logging.getLogger(logger_name).filters
        )
        assert flt_count == 1

    # 动态刷新得到新令牌后，应自动加入全包日志脱敏黑名单
    server = MockOpenPlatformServer()
    server.active_feishu_token = "dynamic_secret_feishu_tok_888"
    feishu_ok = XiaodouAdapter(
        XiaodouConfig(
            transport_mode=TransportMode.FEISHU,
            feishu=FeishuConfig(app_id="cli_ok", app_secret="STATIC_SEC_FEISHU_001"),
        ),
        http_transport=server.build_transport(),
        clock=mock_clock,
    )
    fresh_token = await feishu_ok.transport.ensure_access_token()
    assert fresh_token == "t-feishu-token-v1"

    with caplog.at_level(logging.INFO):
        logging.getLogger("botbod_adapter_bytedance_xiaodou").info(
            "pkg log secret=STATIC_SEC_FEISHU_001 tok=%s", fresh_token
        )
        logging.getLogger("botbod_adapter_bytedance_xiaodou.feishu").warning(
            "feishu sublog secret=STATIC_SEC_FEISHU_001 tok=%s", fresh_token
        )
        logging.getLogger("botbod_adapter_bytedance_xiaodou.dingtalk").warning(
            "dingtalk sublog raw=%s", raw_app_secret
        )

    assert "STATIC_SEC_FEISHU_001" not in caplog.text
    assert fresh_token not in caplog.text
    assert raw_app_secret not in caplog.text

    await adapter.close()
    await feishu_ok.close()


async def test_short_ttl_token_singleflight_prevents_stampede(
    mock_clock: MutableClock,
) -> None:
    """R2-SEC-05: 当服务端返回 expire=20s 短有效期令牌时，10 并发仅刷新 1 次不发生雪崩。"""
    feishu_token_calls = 0
    dingtalk_token_calls = 0

    async def _short_ttl_handler(request: httpx.Request) -> httpx.Response:
        nonlocal feishu_token_calls, dingtalk_token_calls
        if request.url.path == "/open-apis/auth/v3/tenant_access_token/internal":
            feishu_token_calls += 1
            await asyncio.sleep(0.01)
            return httpx.Response(
                200,
                json={"code": 0, "tenant_access_token": "t-short-20s", "expire": 20},
            )
        if request.url.path == "/open-apis/im/v1/messages":
            return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_short_ok"}})
        if request.url.path == "/v1.0/oauth2/accessToken":
            dingtalk_token_calls += 1
            await asyncio.sleep(0.01)
            return httpx.Response(200, json={"accessToken": "dt-short-20s", "expireIn": 20})
        if request.url.path == "/v1.0/robot/groupMessages/send":
            return httpx.Response(200, json={"processQueryKey": "dt_short_ok"})
        return httpx.Response(404)

    transport = httpx.MockTransport(_short_ttl_handler)
    feishu_adapter = XiaodouAdapter(
        XiaodouConfig(
            transport_mode=TransportMode.FEISHU,
            feishu=FeishuConfig(app_id="cli_short", app_secret="sec_short", chat_id="oc_1"),
        ),
        http_transport=transport,
        clock=mock_clock,
    )
    ding_adapter = XiaodouAdapter(
        XiaodouConfig(
            transport_mode=TransportMode.DINGTALK,
            dingtalk=DingTalkConfig(
                app_key="dk_short", app_secret="sec_short_d", open_conversation_id="cid_1"
            ),
        ),
        http_transport=transport,
        clock=mock_clock,
    )

    barrier_f = asyncio.Barrier(10)

    async def _run_f(i: int):
        await barrier_f.wait()
        return await feishu_adapter.dispatch_turn(
            make_turn_context(turn_id=f"f-short-{i}", text=f"短TTL并发{i}")
        )

    f_acks = await asyncio.gather(*(_run_f(i) for i in range(10)))
    assert all(a.accepted for a in f_acks)
    assert feishu_token_calls == 1

    # 推进 10 秒仍在 16s 新鲜窗口内，再次并发派发也不应重刷
    mock_clock.advance(10.0)
    await feishu_adapter.dispatch_turn(make_turn_context(turn_id="f-short-reuse", text="复用"))
    assert feishu_token_calls == 1

    barrier_d = asyncio.Barrier(10)

    async def _run_d(i: int):
        await barrier_d.wait()
        return await ding_adapter.dispatch_turn(
            make_turn_context(turn_id=f"d-short-{i}", text=f"钉钉短TTL并发{i}")
        )

    d_acks = await asyncio.gather(*(_run_d(i) for i in range(10)))
    assert all(a.accepted for a in d_acks)
    assert dingtalk_token_calls == 1

    await feishu_adapter.close()
    await ding_adapter.close()


async def test_card_byte_clip_nested_dict_degrade_and_approval_notify_failure_logged(
    mock_clock: MutableClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R2-SEC-06: 2050 字节预算卡片裁剪不越界、嵌套字典卡片标题降级及审批通知失败告警。"""
    # 1. 2050 字节预算卡片二次字符裁剪兜底
    clip_adapter = XiaodouAdapter(
        XiaodouConfig(
            transport_mode=TransportMode.FEISHU,
            max_device_text_bytes=2050,
            feishu=FeishuConfig(verification_token="vtok"),
        ),
        clock=mock_clock,
    )
    sink = AsyncQueueEventSink()
    await clip_adapter.subscribe_events(sink)

    long_card_body = json.dumps(
        {
            "schema": "2.0",
            "header": {"event_id": "evt-card-2050", "token": "vtok"},
            "event": {
                "message": {
                    "chat_id": "oc_1",
                    "message_type": "interactive",
                    "content": json.dumps(
                        {
                            "card_id": "c-2050",
                            "header": {"title": {"content": "超长卡片测试"}},
                            "elements": [{"tag": "markdown", "content": "a" * 2049}],
                        }
                    ),
                }
            },
        }
    ).encode("utf-8")
    await clip_adapter.handle_inbound_callback({}, long_card_body, now=int(mock_clock.now))
    card_ev = sink.drain()[0]
    assert card_ev.event_type == EventType.ASSISTANT_CARD
    assert len(card_ev.payload.body) <= 2048
    assert len(card_ev.payload.body.encode("utf-8")) <= 2050
    EVENTS_VALIDATOR.validate(card_ev.to_abi_dict())

    # 2. 飞书嵌套字典卡片标题强制走 CARD_DEGRADED 降级分支
    nested_feishu_card = json.dumps(
        {
            "schema": "2.0",
            "header": {"event_id": "evt-feishu-nested-title", "token": "vtok"},
            "event": {
                "message": {
                    "chat_id": "oc_1",
                    "message_type": "interactive",
                    "content": json.dumps(
                        {
                            "header": {"title": {"content": {"unexpected": 123}}},
                            "elements": [{"tag": "markdown", "content": "正常正文"}],
                        },
                        ensure_ascii=False,
                    ),
                }
            },
        }
    ).encode("utf-8")
    await clip_adapter.handle_inbound_callback({}, nested_feishu_card, now=int(mock_clock.now))
    degraded_f = sink.drain()[0]
    assert degraded_f.event_type == EventType.TEXT_DELTA
    assert "交互卡片" in degraded_f.payload.text
    EVENTS_VALIDATOR.validate(degraded_f.to_abi_dict())
    await clip_adapter.close()

    # 3. 钉钉嵌套字典卡片标题强制走 CARD_DEGRADED 降级分支
    ding_adapter = XiaodouAdapter(
        XiaodouConfig(
            transport_mode=TransportMode.DINGTALK,
            dingtalk=DingTalkConfig(signing_secret="ding_sec"),
        ),
        clock=mock_clock,
    )
    ding_sink = AsyncQueueEventSink()
    await ding_adapter.subscribe_events(ding_sink)
    ts_ms = str(int(mock_clock.now) * 1000)
    ding_headers = sign_dingtalk_callback(timestamp_ms=ts_ms, signing_secret="ding_sec")
    nested_ding_card = json.dumps(
        {
            "eventId": "dt-nested-title-1",
            "conversationId": "cid_1",
            "msgtype": "interactiveCard",
            "cardData": {
                "title": {"unexpected_nested": [1, 2, 3]},
                "markdown": "普通正文不应掩盖标题异常",
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")
    await ding_adapter.handle_inbound_callback(
        ding_headers, nested_ding_card, now=int(mock_clock.now)
    )
    degraded_d = ding_sink.drain()[0]
    assert degraded_d.event_type == EventType.TEXT_DELTA
    assert "交互卡片" in degraded_d.payload.text
    EVENTS_VALIDATOR.validate(degraded_d.to_abi_dict())
    await ding_adapter.close()

    # 4. 远端审批通知端点返回 500 时不再静默返回 delivered=True，打印脱敏告警并保持本地阻断
    async def _approval_500_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/open-apis/auth/v3/tenant_access_token/internal":
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-ok-500"})
        if request.url.path == "/open-apis/im/v1/approvals/notify":
            return httpx.Response(500, json={"error": "upstream down app_secret=APP_SEC_500"})
        return httpx.Response(404)

    notify_fail_adapter = XiaodouAdapter(
        XiaodouConfig(
            transport_mode=TransportMode.FEISHU,
            feishu=FeishuConfig(app_id="cli_500", app_secret="APP_SEC_500"),
        ),
        http_transport=httpx.MockTransport(_approval_500_handler),
        clock=mock_clock,
    )
    with caplog.at_level(logging.WARNING):
        res = await notify_fail_adapter.transport.send_approval_decision(
            approval_id="77777777-7777-4777-8777-777777777777",
            decision=make_approval_decision(
                approval_id="77777777-7777-4777-8777-777777777777",
                decision=ApprovalDecisionValue.DENY,
            ),
            aborted_outbound=True,
        )
    assert res.delivered is False
    assert res.aborted_outbound is True
    assert "APP_SEC_500" not in caplog.text
    assert "审批状态通知失败" in caplog.text
    await notify_fail_adapter.close()
