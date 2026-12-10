"""F35 端到端测试基础设施与黑盒纯洁度自检套件。

验证目标：
1. AST 静态审计 `tests/e2e/` 全量 `.py` 文件，确保零 `botbod_hub` 与 `adapters` 白盒导入；
2. 校验 `abi_probe_plugin/manifest.json` 与 `plugin.py` 严格对齐 `spec/adapter-abi/v1/` 契约；
3. 实测五大纯离线云端仿真桩（S1–S5）与媒体确定性桩本地启动、环回往返、故障注入与优雅关闭；
4. 实测 `safe_samples.py` 生成的 `BBPIX01`、`AudioFrame` 与参数化清单变体符合对应契约。
"""

from __future__ import annotations

import ast
import importlib.util
import json
from pathlib import Path
from typing import Any

import httpx
import jsonschema
import pytest
import websockets

from tests.e2e.fixtures.safe_samples import (
    build_bbpix01_pack,
    build_safe_audio_frame,
    generate_manifest_variants,
    inspect_bbpix01_pack,
    parse_bbp_audio_header,
)
from tests.e2e.stubs.cloud_simulators import (
    CloudSimulatorCluster,
    CozeStreamSimulator,
    FeishuDingtalkSimulator,
    GrokWebhookSimulator,
    LocalCompanionSocketSimulator,
    SlackDotsSimulator,
)
from tests.e2e.stubs.media_stubs import (
    MAX_TTS_TEXT_BYTES,
    MAX_VOICE_BYTES,
    DeterministicMediaStubServer,
    synthesize_silence_pcm16,
    synthesize_wav_for_phrase,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
E2E_ROOT = REPO_ROOT / "tests" / "e2e"
SPEC_ADAPTER_DIR = REPO_ROOT / "spec" / "adapter-abi" / "v1"
SPEC_BBP_DIR = REPO_ROOT / "spec" / "bbp-lite" / "v1"
ABI_PROBE_DIR = E2E_ROOT / "stubs" / "abi_probe_plugin"

# 使用分段拼接构造禁止导入根包名，避免静态检查或字符串匹配干扰
_FORBIDDEN_ROOT_PACKAGES = frozenset({"botbod_" + "hub", "adap" + "ters"})


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _load_abi_probe_module() -> Any:
    plugin_path = ABI_PROBE_DIR / "plugin.py"
    spec = importlib.util.spec_from_file_location("e2e_abi_probe_plugin", plugin_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.tier1
@pytest.mark.meta
def test_e2e_ast_zero_whitebox_imports() -> None:
    """使用 AST 扫描 `tests/e2e/` 全部 Python 文件，断言零私有中枢或适配器导入。"""
    py_files = sorted(E2E_ROOT.rglob("*.py"))
    assert py_files, "tests/e2e 下未发现任何 Python 文件"

    violations: list[str] = []
    for py_file in py_files:
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root_pkg = alias.name.split(".", 1)[0]
                    if root_pkg in _FORBIDDEN_ROOT_PACKAGES:
                        violations.append(f"{rel}:{node.lineno} import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                root_pkg = node.module.split(".", 1)[0]
                if root_pkg in _FORBIDDEN_ROOT_PACKAGES:
                    violations.append(f"{rel}:{node.lineno} from {node.module} import ...")

    assert not violations, f"检测到白盒私有导入违规: {violations}"


@pytest.mark.tier1
@pytest.mark.meta
def test_abi_probe_manifest_and_variants_schema() -> None:
    """实测 `abi_probe_plugin/manifest.json` 及变体生成器严格符合 `Adapter-ABI/1.0` Schema。"""
    manifest_schema = _load_json(SPEC_ADAPTER_DIR / "manifest.schema.json")
    validator = jsonschema.Draft202012Validator(manifest_schema)

    probe_manifest = _load_json(ABI_PROBE_DIR / "manifest.json")
    errors = list(validator.iter_errors(probe_manifest))
    assert not errors, f"abi_probe_plugin/manifest.json 校验失败: {errors}"

    variants = generate_manifest_variants()
    assert len(variants["valid"]) == 4
    for item in variants["valid"]:
        item_errors = list(validator.iter_errors(item))
        assert not item_errors, f"合法清单变体校验失败: {item_errors}"

    for bad in variants["invalid"]:
        bad_errors = list(validator.iter_errors(bad["manifest"]))
        assert bad_errors, f"非法清单变体 {bad['case_name']} 应当校验失败但通过"


@pytest.mark.tier1
@pytest.mark.meta
async def test_abi_probe_plugin_six_async_contracts_and_errors() -> None:
    """实测虚拟试验插件完整覆盖 `Adapter-ABI/1.0` 六大异步接口、事件 Schema 与 13 项错误码。"""
    plugin_mod = _load_abi_probe_module()
    errors_schema = _load_json(SPEC_ADAPTER_DIR / "errors.schema.json")
    events_schema = _load_json(SPEC_ADAPTER_DIR / "events.schema.json")
    err_validator = jsonschema.Draft202012Validator(errors_schema)
    ev_validator = jsonschema.Draft202012Validator(events_schema)

    # 校验 13 项冻结错误码均能生成合法误差信封
    assert len(plugin_mod.FROZEN_ERROR_CODES) == 13
    for code in plugin_mod.FROZEN_ERROR_CODES:
        err_obj = plugin_mod.AbiProbeError(code, f"校验错误码 {code}")
        err_dict = err_obj.to_dict()
        assert not list(err_validator.iter_errors(err_dict)), f"错误码 {code} 不符合 Schema"

    async with GrokWebhookSimulator() as s1:
        plugin = plugin_mod.create_adapter(
            {
                "webhook_url": s1.webhook_url,
                "webhook_secret": s1.primary_secret,
                "secondary_secret": s1.secondary_secret,
                "realtime_voice": True,
            }
        )
        captured_events: list[dict[str, Any]] = []
        await plugin.subscribe_events(captured_events)

        # 1. health_check
        health = await plugin.health_check()
        assert health["healthy"] is True
        assert health["status"] == "ok"

        # 2. dispatch_turn
        ack = await plugin.dispatch_turn(
            {
                "turn_id": "turn-f35-01",
                "node_id": "esp32-f35-01",
                "bot_id": "abi-probe",
                "session_id": "sess-f35-01",
                "modality": "text",
                "text": "自检测试回合",
            }
        )
        assert ack["accepted"] is True
        assert len(s1.received_requests) == 1
        assert s1.received_requests[0]["verified"] is True

        # 校验推送出的全部事件符合 events.schema.json
        assert [ev["event_type"] for ev in captured_events] == [
            "agent_status",
            "text_delta",
            "task_done",
        ]
        for ev in captured_events:
            ev_errs = list(ev_validator.iter_errors(ev))
            assert not ev_errs, f"事件不符合 events.schema.json: {ev_errs}"

        # 3. cancel_task（已完成任务返回 already_finished）
        cancel_ack = await plugin.cancel_task(ack["task_id"])
        assert cancel_ack["task_id"] == ack["task_id"]
        assert cancel_ack["final_state"] == "already_finished"

        # 4. submit_approval
        approval_ack = await plugin.submit_approval(
            "99999999-9999-4999-8999-999999999999",
            {
                "interaction_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                "decision": "approve",
                "nonce_token": "nonce_f35_0123456789abcdef0123456789abcdef",
                "source": "touch_widget",
            },
        )
        assert approval_ack["accepted"] is True
        assert len(s1.received_requests) == 2

        # 5. open_voice_stream
        vs = await plugin.open_voice_stream(
            {
                "session_id": "vs-f35-01",
                "node_id": "esp32-f35-01",
                "sample_rate": 24000,
                "channels": 1,
                "frame_samples": 960,
                "codec": "pcm16le",
            }
        )
        assert vs["active"] is True
        assert vs["sample_rate"] == 24000


@pytest.mark.tier1
@pytest.mark.meta
async def test_five_cloud_simulators_loopback_roundtrip(tmp_path: Path) -> None:
    """实测 S1–S5 五大纯离线仿真桩在 `127.0.0.1` 与临时目录启动、往返与优雅关闭。"""
    import asyncio
    import json as _json

    async with CloudSimulatorCluster(tmp_path) as cluster:
        # S1：Standard Webhooks 签名验证（含双密钥与 5 分钟窗内重放检测）
        s1: GrokWebhookSimulator = cluster.s1
        body = b'{"turn_id":"t-s1","text":"hello"}'
        hdrs_sec = s1.sign_payload(body, webhook_id="msg_s1_01", dual_signature=True)
        async with httpx.AsyncClient() as client:
            r1 = await client.post(s1.webhook_url, content=body, headers=hdrs_sec)
            assert r1.status_code == 200
            assert r1.json()["replay"] is False
            r2 = await client.post(s1.webhook_url, content=body, headers=hdrs_sec)
            assert r2.status_code == 200
            assert r2.json()["replay"] is True

        # S2：本地伴侣守护进程 AF_UNIX 套接字握手与流式订阅
        s2: LocalCompanionSocketSimulator = cluster.s2
        reader, writer = await asyncio.open_unix_connection(str(s2.socket_path))
        writer.write(b'{"op":"companion_info"}\n')
        await writer.drain()
        line1 = _json.loads((await reader.readline()).decode("utf-8"))
        assert line1["companion_name"] == s2.companion_name
        writer.write(b'{"op":"subscribe_chat"}\n')
        await writer.drain()
        ready = _json.loads((await reader.readline()).decode("utf-8"))
        assert ready["type"] == "ready"
        writer.write(b'{"message":"hi companion","session_id":"s2-sess","wait":true}\n')
        await writer.drain()
        reply = _json.loads((await reader.readline()).decode("utf-8"))
        assert reply["ok"] is True
        writer.close()
        await writer.wait_closed()

        # S3：Slack Dots 频道发消息与线程历史查询
        s3: SlackDotsSimulator = cluster.s3
        async with httpx.AsyncClient() as client:
            post_resp = await client.post(
                f"{s3.base_url}/api/chat.postMessage",
                headers={"Authorization": f"Bearer {s3.bot_token}"},
                json={"channel": "C123", "text": "hello dots"},
            )
            assert post_resp.status_code == 200
            ts = post_resp.json()["ts"]
            replies_resp = await client.get(
                f"{s3.base_url}/api/conversations.replies",
                params={"ts": ts},
            )
            assert replies_resp.status_code == 200
            assert len(replies_resp.json()["messages"]) == 1

        # S4：飞书/钉钉令牌签发、消息发送与记录检查
        s4: FeishuDingtalkSimulator = cluster.s4
        async with httpx.AsyncClient() as client:
            tok_resp = await client.post(
                f"{s4.base_url}/open-apis/auth/v3/tenant_access_token/internal",
                json={"app_id": s4.app_id, "app_secret": s4.app_secret},
            )
            assert tok_resp.status_code == 200
            assert tok_resp.json()["code"] == 0
            msg_resp = await client.post(
                f"{s4.base_url}/open-apis/im/v1/messages",
                json={"receive_id": "ou_123", "content": "测试消息"},
            )
            assert msg_resp.status_code == 200
            assert len(s4.sent_messages) == 1

        # S5：Coze SSE 流式对话与 WebSocket 实时语音打断
        s5: CozeStreamSimulator = cluster.s5
        async with httpx.AsyncClient() as client:
            sse_resp = await client.post(
                f"{s5.base_url}/v3/chat",
                headers={"Authorization": f"Bearer {s5.access_token}"},
                json={"session_id": "coze-sess-1", "query": "你好"},
            )
            assert sse_resp.status_code == 200
            sse_text = sse_resp.text
            assert ": ping" in sse_text
            assert "conversation.future.beta" in sse_text
            assert "conversation.chat.completed" in sse_text

        ws_url = f"{s5.ws_base_url}/v1/audio/speech"
        async with websockets.connect(
            ws_url,
            additional_headers={"Authorization": f"Bearer {s5.access_token}"},
        ) as ws:
            await ws.send(b"\x01\x00" * 160)
            await ws.send(_json.dumps({"type": "response.cancel"}))
            got_interrupted = False
            for _ in range(8):
                msg = _json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                if msg.get("event_type") == "response.interrupted":
                    got_interrupted = True
                    break
            assert got_interrupted is True
            assert s5.interrupted_count == 1

    # 离开上下文后确认端口已优雅释放且 S2 套接字文件已清理
    assert cluster.s1.port == 0
    assert not cluster.s2.socket_path.exists()


@pytest.mark.tier1
@pytest.mark.meta
async def test_media_stub_and_safe_samples_roundtrip() -> None:
    """实测媒体确定性桩、BBPIX01 合成与校验器及 AudioFrame 契约。"""
    audio_header_schema = _load_json(SPEC_BBP_DIR / "audio-frame-header.schema.json")
    header_validator = jsonschema.Draft202012Validator(audio_header_schema)

    valid_pack = build_bbpix01_pack(width=64, height=64, palette_count=4)
    info = inspect_bbpix01_pack(valid_pack)
    assert info["valid"] is True
    assert info["valid_header_crc"] is True
    assert info["valid_payload_crc"] is True

    sample_frame = build_safe_audio_frame(
        codec="pcm16le",
        sample_rate_hz=16000,
        channels=1,
        frame_ms=20,
        seq=7,
        timestamp_ms=2048,
        end_of_stream=True,
    )
    decoded_header = parse_bbp_audio_header(sample_frame["wire_frame"])
    assert decoded_header == sample_frame["metadata"]
    assert not list(header_validator.iter_errors(decoded_header))

    async with DeterministicMediaStubServer() as media:
        wav_report = synthesize_wav_for_phrase("weekly_report")
        silence_pcm = synthesize_silence_pcm16(duration_ms=100)
        async with httpx.AsyncClient() as client:
            r_stt = await client.post(
                f"{media.base_url}/stt/transcribe",
                content=wav_report,
                headers={"Content-Type": "audio/wav"},
            )
            assert r_stt.status_code == 200
            assert r_stt.json()["text"] == "发送周报邮件"

            r_silence = await client.post(
                f"{media.base_url}/stt/transcribe",
                content=silence_pcm,
                headers={"Content-Type": "audio/pcm"},
            )
            assert r_silence.status_code == 200
            assert r_silence.json()["text"] == ""

            r_tts = await client.post(
                f"{media.base_url}/tts/synthesize",
                json={"text": "控制字符\x00测试\x1b完毕", "format": "mp3", "sample_rate": 16000},
            )
            assert r_tts.status_code == 200
            assert r_tts.content[:2] == b"\xff\xfb"
            assert media.tts_requests[-1]["cleaned_text"] == "控制字符测试完毕"


@pytest.mark.tier2
@pytest.mark.meta
async def test_simulators_and_probe_fault_injection_boundaries(tmp_path: Path) -> None:
    """第 2 层基础设施边界验证：S1–S5 故障注入、媒体越界拒绝、虚拟插件异常映射与样本破损校验。"""
    import asyncio
    import json as _json
    import time as _time

    plugin_mod = _load_abi_probe_module()
    errors_schema = _load_json(SPEC_ADAPTER_DIR / "errors.schema.json")
    err_validator = jsonschema.Draft202012Validator(errors_schema)

    # 1. BBPIX01 负向边界校验
    bad_crc_info = inspect_bbpix01_pack(build_bbpix01_pack(corrupt_header_crc=True))
    assert bad_crc_info["valid_header_crc"] is False
    assert inspect_bbpix01_pack(build_bbpix01_pack(alpha_value=0))["nonempty_alpha"] is False
    bad_idx_info = inspect_bbpix01_pack(build_bbpix01_pack(out_of_range_index=True))
    assert bad_idx_info["valid_indices"] is False
    assert inspect_bbpix01_pack(build_bbpix01_pack(trailing_bytes=b"\x00"))["valid_size"] is False

    # 2. 虚拟插件能力门控、非法 TurnContext 与 429 错误映射
    no_voice_plugin = plugin_mod.create_adapter({"realtime_voice": False})
    with pytest.raises(plugin_mod.AbiProbeError) as cap_exc:
        await no_voice_plugin.open_voice_stream(
            {
                "session_id": "vs-disabled",
                "node_id": "n1",
                "sample_rate": 24000,
                "channels": 1,
                "frame_samples": 960,
                "codec": "pcm16le",
            }
        )
    assert cap_exc.value.code == "UNSUPPORTED_CAPABILITY"

    with pytest.raises(plugin_mod.AbiProbeError) as ctx_exc:
        await no_voice_plugin.dispatch_turn({"session_id": "s1", "modality": "bad"})
    assert ctx_exc.value.code == "INVALID_TURN_CONTEXT"

    # 3. 媒体桩第 2 层边界拒绝（坏 WAV 400、不支持媒体 415、超 2 MiB 413、超长文本 422）
    async with DeterministicMediaStubServer() as media:
        async with httpx.AsyncClient() as client:
            r_bad = await client.post(
                f"{media.base_url}/stt/transcribe",
                content=b"RIFF_TRUNCATED",
                headers={"Content-Type": "audio/wav"},
            )
            assert r_bad.status_code == 400
            assert r_bad.json()["error"] == "INVALID_AUDIO_PAYLOAD"

            r_unsup = await client.post(
                f"{media.base_url}/stt/transcribe",
                content=b"\x01\x02",
                headers={"Content-Type": "audio/x-unknown-codec"},
            )
            assert r_unsup.status_code == 415

            r_big = await client.post(
                f"{media.base_url}/stt/transcribe",
                content=b"\x01" * (MAX_VOICE_BYTES + 1),
                headers={"Content-Type": "audio/pcm"},
            )
            assert r_big.status_code == 413

            r_long_tts = await client.post(
                f"{media.base_url}/tts/synthesize",
                json={"text": "A" * (MAX_TTS_TEXT_BYTES + 1), "format": "wav"},
            )
            assert r_long_tts.status_code == 422

    # 4. S1–S5 故障注入边界验证
    async with CloudSimulatorCluster(tmp_path) as cluster:
        # S1 错签、超窗与 429 映射
        bad_hdrs = cluster.s1.sign_payload(b"{}", bad_signature=True)
        expired_hdrs = cluster.s1.sign_payload(b"{}", timestamp=int(_time.time()) - 600)
        async with httpx.AsyncClient() as client:
            r_bad_sig = await client.post(
                cluster.s1.webhook_url, content=b"{}", headers=bad_hdrs
            )
            assert r_bad_sig.status_code == 401
            r_exp_sig = await client.post(
                cluster.s1.webhook_url, content=b"{}", headers=expired_hdrs
            )
            assert r_exp_sig.status_code == 401

        cluster.s1.configure_fault(status_code=429)
        probe = plugin_mod.create_adapter(
            {"webhook_url": cluster.s1.webhook_url, "webhook_secret": cluster.s1.primary_secret}
        )
        with pytest.raises(plugin_mod.AbiProbeError) as rate_exc:
            await probe.dispatch_turn(
                {
                    "turn_id": "t-429",
                    "node_id": "n-1",
                    "bot_id": "abi-probe",
                    "session_id": "s-1",
                    "modality": "text",
                    "text": "限流测试",
                }
            )
        assert rate_exc.value.code == "RATE_LIMITED"
        assert not list(err_validator.iter_errors(rate_exc.value.to_dict()))

        # S2 主动推送 error 并断流
        cluster.s2.configure_chat_error("companion_error_injected")
        r2, w2 = await asyncio.open_unix_connection(str(cluster.s2.socket_path))
        w2.write(b'{"op":"subscribe_chat"}\n')
        await w2.drain()
        _ = _json.loads((await r2.readline()).decode("utf-8"))
        err_ev = _json.loads((await r2.readline()).decode("utf-8"))
        assert err_ev["type"] == "error"
        w2.close()
        await w2.wait_closed()

        # S3 429 Retry-After 故障注入
        cluster.s3.configure_fault(status_code=429, retry_after=1, slack_error="ratelimited")
        async with httpx.AsyncClient() as client:
            r3 = await client.post(f"{cluster.s3.base_url}/api/chat.postMessage", json={})
            assert r3.status_code == 429
            assert r3.headers["Retry-After"] == "1"

        # S4 令牌过期一次触发刷新重试
        cluster.s4.configure_fault(expire_next_message_call=True)
        async with httpx.AsyncClient() as client:
            r4_first = await client.post(f"{cluster.s4.base_url}/open-apis/im/v1/messages", json={})
            assert r4_first.status_code == 401
            assert r4_first.json()["code"] == 99991663
            r4_second = await client.post(
                f"{cluster.s4.base_url}/open-apis/im/v1/messages", json={}
            )
            assert r4_second.status_code == 200

        # S5 SSE 鉴权失败 401
        async with httpx.AsyncClient() as client:
            r5 = await client.post(
                f"{cluster.s5.base_url}/v3/chat",
                headers={"Authorization": "Bearer wrong-token"},
                json={"session_id": "bad"},
            )
            assert r5.status_code == 401
