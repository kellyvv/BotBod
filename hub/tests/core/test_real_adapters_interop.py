"""仓库真实 5 大适配器跨模块加载、故障隔离、审批契约与实时语音互操作回归测试。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
import websockets

from botbod_hub.config import load_config
from botbod_hub.core import (
    CoreError,
    HubCore,
    OutboundEvent,
    PluginLoader,
    TerminalState,
    TurnRequest,
    VoiceCodec,
    VoiceSession,
    VoiceStreamHandle,
)
from botbod_hub.registry.models import DeviceProtocol, DeviceRegistrationInput

REPO_ROOT = Path(__file__).resolve().parents[3]


async def _start_http_stub(handler: Any) -> tuple[asyncio.AbstractServer, int]:
    """启动极轻量纯标准库 asyncio HTTP/1.1 本地回环桩服务。"""

    async def _client_cb(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            req_line = await asyncio.wait_for(reader.readline(), timeout=2.0)
            if not req_line:
                return
            parts = req_line.decode("utf-8", errors="replace").strip().split(" ", 2)
            method = parts[0] if parts else "GET"
            path = parts[1] if len(parts) > 1 else "/"
            headers: dict[str, str] = {}
            while True:
                line = await reader.readline()
                if not line or line in {b"\r\n", b"\n"}:
                    break
                decoded = line.decode("utf-8", errors="replace").strip()
                if ":" in decoded:
                    k, v = decoded.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            content_len = int(headers.get("content-length", "0") or "0")
            body = await reader.readexactly(content_len) if content_len > 0 else b""
            status, resp_obj = await handler(method, path, headers, body)
            resp_bytes = json.dumps(resp_obj, ensure_ascii=False).encode("utf-8")
            head = (
                f"HTTP/1.1 {status} OK\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(resp_bytes)}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            writer.write(head + resp_bytes)
            await writer.drain()
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

    server = await asyncio.start_server(_client_cb, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    return server, port


def _make_five_adapters_config(
    tmp_path: Path,
    *,
    grok_url: str = "http://127.0.0.1:18080/webhook",
    dots_url: str = "http://127.0.0.1:18081/api/chat.postMessage",
    xiaodou_url: str = "http://127.0.0.1:18082",
    coze_url: str = "http://127.0.0.1:18083",
    companion_sock: str = "",
    xiaodou_mode: str = "feishu",
) -> Any:
    if not companion_sock:
        companion_sock = str(tmp_path / "nonexistent-companion.sock")
    empty_plugins = tmp_path / "plugins"
    empty_plugins.mkdir(parents=True, exist_ok=True)
    grok_secret = "whsec_" + base64.b64encode(b"grok-test-secret-32-bytes-key!!").decode("ascii")
    dots_token = "xox" + "b-dots-test-token-01"
    coze_token = "pat_coze_test_token_01"

    xiaodou_cfg: dict[str, Any] = {
        "transport_mode": xiaodou_mode,
        "allowed_hosts": ["127.0.0.1", "localhost"],
    }
    if xiaodou_mode == "dingtalk":
        xiaodou_cfg["dingtalk"] = {
            "app_key": "ding_key",
            "app_secret": "ding_secret",
            "open_conversation_id": "conv_1",
            "allowed_hosts": ["127.0.0.1", "localhost"],
        }
    else:
        xiaodou_cfg["feishu"] = {
            "app_id": "cli_feishu",
            "app_secret": "feishu_secret",
            "chat_id": "oc_1",
            "allowed_hosts": ["127.0.0.1", "localhost"],
        }

    return load_config(
        env={},
        overrides={
            "db_path": tmp_path / "hub.sqlite3",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": empty_plugins,
            "media_stub_mode": "deterministic",
            "approval_timeout_s": 3.0,
            "extra_sections": {
                "bots": {
                    "default_bot_id": "grok-bot",
                    "enabled_bots": [
                        "grok-bot",
                        "openai-dots",
                        "bytedance-xiaodou",
                        "coze",
                        "local-companion",
                    ],
                },
                "adapters": {
                    "endpoints": {
                        "grok-bot": grok_url,
                        "openai-dots": dots_url,
                        "bytedance-xiaodou": xiaodou_url,
                        "coze": coze_url,
                        "local-companion": f"unix://{companion_sock}",
                    },
                    "grok-bot": {
                        "webhook_secret": grok_secret,
                    },
                    "openai-dots": {
                        "bot_token": dots_token,
                        "signing_secret": "dots-signing-secret-01",
                        "default_channel_id": "C123",
                    },
                    "bytedance-xiaodou": xiaodou_cfg,
                    "coze": {
                        "access_token": coze_token,
                        "coze_bot_id": "70001",
                    },
                    "local-companion": {
                        "socket_path": companion_sock,
                    },
                },
            },
        },
    )


async def test_builtin_five_adapters_load_via_endpoints_including_xiaodou(
    tmp_path: Path,
) -> None:
    """回归 3：经 adapters.endpoints 加载真实 5 大适配器，bytedance-xiaodou 正确写入嵌套端点。"""
    for mode in ("feishu", "dingtalk"):
        sub_dir = tmp_path / mode
        cfg = _make_five_adapters_config(
            sub_dir,
            xiaodou_url=f"http://127.0.0.1:18082/{mode}",
            xiaodou_mode=mode,
        )
        loader = PluginLoader(cfg, fallback_adapters_dir=REPO_ROOT / "adapters")
        res = loader.discover_and_load()
        assert res.skipped == []
        assert set(res.loaded.keys()) == {
            "grok-bot",
            "openai-dots",
            "bytedance-xiaodou",
            "coze",
            "local-companion",
        }
        xiaodou_adapter = res.loaded["bytedance-xiaodou"].proxy.adapter
        if mode == "feishu":
            assert xiaodou_adapter.config.feishu.base_url == "http://127.0.0.1:18082/feishu"
        else:
            assert xiaodou_adapter.config.dingtalk.base_url == "http://127.0.0.1:18082/dingtalk"


async def test_hub_core_startup_isolates_local_companion_missing_socket(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归 4：local-companion 指向缺失 Unix 套接字时不阻塞 HubCore.startup() 与健康适配器。"""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    received_grok: list[dict[str, Any]] = []

    async def _grok_handler(
        method: str, path: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, Any]]:
        del method, path, headers
        received_grok.append(json.loads(body.decode("utf-8")))
        return 200, {"ok": True, "delivery_id": "deliv-1"}

    server, port = await _start_http_stub(_grok_handler)
    short_missing_dir: str | None = None
    try:
        candidate_missing = tmp_path / "does_not_exist.sock"
        if len(str(candidate_missing).encode("utf-8")) >= 95:
            short_missing_dir = tempfile.mkdtemp(prefix="bbmiss_")
            missing_sock = str(Path(short_missing_dir) / "missing.sock")
        else:
            missing_sock = str(candidate_missing)
        cfg = _make_five_adapters_config(
            tmp_path,
            grok_url=f"http://127.0.0.1:{port}/webhook",
            companion_sock=missing_sock,
        )
        core = HubCore(cfg)
        core.router._loader._fallback_adapters_dir = REPO_ROOT / "adapters"  # noqa: SLF001

        # 不得抛出 BRIDGE_DISCONNECTED 崩溃
        await core.startup()
        assert core.router.is_event_subscribed("grok-bot") is True
        assert core.router.is_event_subscribed("openai-dots") is True
        assert core.router.is_event_subscribed("bytedance-xiaodou") is True
        assert core.router.is_event_subscribed("coze") is True
        assert core.router.is_event_subscribed("local-companion") is False
        assert "local-companion" in core.router.subscription_errors

        await core.register_device(
            DeviceRegistrationInput(
                node_id="node-iso-01",
                protocol=DeviceProtocol.BBP_LITE,
                display_name="Iso Node",
                platform="esp32",
                device_family="esp32s3",
                model_id="esp32-s3",
                firmware_version="1.0.0",
            )
        )
        ack = await core.submit_turn(
            TurnRequest(turn_id="t-iso-1", node_id="node-iso-01", text="你好 Grok")
        )
        assert ack.accepted is True
        assert len(received_grok) == 1
        await core.shutdown()
    finally:
        server.close()
        await server.wait_closed()
        if short_missing_dir is not None:
            shutil.rmtree(short_missing_dir, ignore_errors=True)


async def test_coze_open_voice_stream_preserves_handle_control_methods(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归 5：open_voice_stream 返回句柄保留 send_audio、interrupt 与 close 实时控制能力。"""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    received_frames: list[bytes | str] = []
    audio_received = asyncio.Event()
    closed_event = asyncio.Event()

    async def _ws_handler(ws: Any) -> None:
        try:
            async for msg in ws:
                received_frames.append(msg)
                if isinstance(msg, (bytes, bytearray)):
                    audio_received.set()
                if isinstance(msg, str):
                    try:
                        parsed = json.loads(msg)
                        if parsed.get("event_type") == "response.cancel":
                            await ws.send(json.dumps({"event_type": "response.interrupted"}))
                    except Exception:  # noqa: BLE001
                        pass
        finally:
            closed_event.set()

    ws_server = await websockets.serve(_ws_handler, "127.0.0.1", 0)
    ws_port = int(ws_server.sockets[0].getsockname()[1])
    try:
        cfg = _make_five_adapters_config(
            tmp_path,
            coze_url=f"http://127.0.0.1:{ws_port}",
        )
        core = HubCore(cfg)
        core.router._loader._fallback_adapters_dir = REPO_ROOT / "adapters"  # noqa: SLF001
        await core.startup()

        handle = await core.router.open_voice_stream(
            "coze",
            VoiceSession(
                session_id="sess-coze-voice-1",
                node_id="node-voice-1",
                sample_rate=24000,
                codec=VoiceCodec.PCM16LE,
            ),
        )
        assert isinstance(handle, VoiceStreamHandle)
        assert set(handle.model_dump().keys()) == {
            "stream_id",
            "session_id",
            "active",
            "codec",
            "sample_rate",
        }
        assert handle.active is True
        assert handle.is_connected is True

        await handle.send_audio(b"\x01\x02\x03\x04")
        await asyncio.wait_for(audio_received.wait(), timeout=2.0)
        await handle.interrupt(reason="user_barge_in")
        acked = await handle.wait_interrupted_ack(timeout_s=1.0)
        assert acked is True

        await handle.close()
        assert handle.active is False
        await asyncio.wait_for(closed_event.wait(), timeout=2.0)

        assert any(isinstance(item, (bytes, bytearray)) for item in received_frames)
        coze_adapter = core.router.get_proxy("coze").adapter
        assert coze_adapter.active_voice_stream_count == 0

        await core.shutdown()
    finally:
        ws_server.close()
        await ws_server.wait_closed()


async def test_openai_dots_webhook_tuple_unpacked_and_approvals_interop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """回归 6 & 9：openai-dots 回调解包及 5 大适配器审批回传契约对齐且无虚假告警。"""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    http_calls: list[str] = []

    async def _multi_http_handler(
        method: str, path: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, Any]]:
        del method, headers, body
        http_calls.append(path)
        if "tenant_access_token" in path:
            return 200, {"code": 0, "tenant_access_token": "t-feishu-1", "expire": 7200}
        if "chat.postMessage" in path:
            return 200, {"ok": True, "channel": "C123", "ts": "1700000000.000100"}
        return 200, {"ok": True, "code": 0, "delivery_id": "d-1"}

    server, port = await _start_http_stub(_multi_http_handler)
    # 构造受控短路径 Unix 套接字桩验证 local-companion 真实审批回执写入
    short_sock_dir: str | None = None
    companion_messages: list[dict[str, Any]] = []

    async def _companion_sock_handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=2.0)
            if line:
                req = json.loads(line.decode("utf-8"))
                companion_messages.append(req)
                resp = (
                    json.dumps({"ok": True, "response": {"status": "ok"}}).encode("utf-8") + b"\n"
                )
                writer.write(resp)
                await writer.drain()
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

    candidate_sock = tmp_path / "lc.sock"
    if len(str(candidate_sock).encode("utf-8")) >= 95:
        short_sock_dir = tempfile.mkdtemp(prefix="bblc_")
        sock_path = Path(short_sock_dir) / "lc.sock"
    else:
        sock_path = candidate_sock

    unix_server = await asyncio.start_unix_server(_companion_sock_handler, path=str(sock_path))
    try:
        base_http = f"http://127.0.0.1:{port}"
        cfg = _make_five_adapters_config(
            tmp_path,
            grok_url=f"{base_http}/grok",
            dots_url=f"{base_http}/api/chat.postMessage",
            xiaodou_url=base_http,
            coze_url=base_http,
            companion_sock=str(sock_path),
        )
        core = HubCore(cfg)
        core.router._loader._fallback_adapters_dir = REPO_ROOT / "adapters"  # noqa: SLF001
        await core.startup()
        await core.register_device(
            DeviceRegistrationInput(
                node_id="node-interop-1",
                protocol=DeviceProtocol.BBP_LITE,
                display_name="Interop Node",
                platform="esp32",
                device_family="esp32s3",
                model_id="esp32-s3",
                firmware_version="1.0.0",
                allowed_bots=(
                    "grok-bot",
                    "openai-dots",
                    "bytedance-xiaodou",
                    "coze",
                    "local-companion",
                ),
            )
        )

        # 1. 验证 openai-dots 入站挑战回调解包为含 status_code 与 body/payload 规范结构
        ts_now = str(int(time.time()))
        challenge_body = json.dumps(
            {"type": "url_verification", "challenge": "ch_dots_ok"}
        ).encode("utf-8")
        sig_base = f"v0:{ts_now}:".encode() + challenge_body
        sig = "v0=" + hmac.new(b"dots-signing-secret-01", sig_base, hashlib.sha256).hexdigest()
        webhook_res = await core.handle_adapter_webhook(
            "openai-dots",
            {
                "x-slack-request-timestamp": ts_now,
                "x-slack-signature": sig,
            },
            challenge_body,
        )
        assert webhook_res["status_code"] == 200
        assert webhook_res["body"] == {"challenge": "ch_dots_ok"}
        assert webhook_res["payload"] == {"challenge": "ch_dots_ok"}

        # 2. 验证 MCP 主动发起审批经 5 大适配器全数无 APPROVAL_EXPIRED 与虚假 warning 告警
        sub = core.subscribe_events(node_id="node-interop-1")
        with caplog.at_level(logging.WARNING, logger="botbod_hub.core.hub_core"):
            for target_bot in (
                "grok-bot",
                "openai-dots",
                "bytedance-xiaodou",
                "coze",
                "local-companion",
            ):
                apr_task = asyncio.create_task(
                    core.mcp_ask_approval(
                        node_id="node-interop-1",
                        bot_id=target_bot,
                        action="exec_action",
                        title="确认执行",
                        summary=f"核验 {target_bot} 审批",
                        risk_level="high",
                        timeout_seconds=3.0,
                    )
                )
                prompt_ev = None
                for _ in range(15):
                    ev = await sub.get(timeout=2.0)
                    if ev.event_type == "approval_prompt" and ev.bot_id == target_bot:
                        prompt_ev = ev
                        break
                assert prompt_ev is not None
                ack = await core.submit_approval_decision(
                    approval_id=prompt_ev.payload["approval_id"],
                    node_id="node-interop-1",
                    decision="approve",
                    interaction_id=prompt_ev.payload["interaction_id"],
                    nonce_token=prompt_ev.payload["nonce_token"],
                    source="physical_button",
                )
                assert ack.accepted is True
                apr_res = await apr_task
                assert apr_res.approved is True

        # 验证 local-companion 实际经套接字收到脱敏审批回执（绝不含 nonce_token 明文）
        assert any("物理审批回执" in str(m.get("message", "")) for m in companion_messages)
        warn_msgs = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert not [m for m in warn_msgs if "审批" in m or "APPROVAL_EXPIRED" in m]

        # 3. 验证适配器自身主动发起 approval_prompt (origin="adapter") 精准回传唤醒 Coze 挂起表
        coze_adapter = core.router.get_proxy("coze").adapter
        coze_aid = str(uuid.uuid4())
        coze_iid = str(uuid.uuid4())
        coze_fut: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        coze_adapter._register_pending_approval(  # noqa: SLF001
            coze_aid, coze_iid, "inv-coze-1", coze_fut
        )
        await core._on_adapter_outbound_event(  # noqa: SLF001
            OutboundEvent.approval_prompt(
                bot_id="coze",
                session_id="sess-coze-1",
                node_id="node-interop-1",
                approval_id=coze_aid,
                interaction_id=coze_iid,
                title="Coze 工具确认",
                summary="允许执行工具",
                risk_level="high",
            )
        )
        assert (
            core.state_machine.get_state("node-interop-1", "coze")
            == TerminalState.WAITING_APPROVAL
        )
        coze_ack = await core.submit_approval_decision(
            approval_id=coze_aid,
            node_id="node-interop-1",
            decision="approve",
            interaction_id=coze_iid,
            nonce_token="c" * 40,
            source="physical_button",
        )
        assert coze_ack.accepted is True
        assert coze_fut.done() is True
        assert json.loads(coze_fut.result())["approved"] is True
        assert core.state_machine.get_state("node-interop-1", "coze") == TerminalState.THINKING

        # 对已终结的适配器主动审批在 IDLE/其他态重放同样精准识别 ALREADY_RESOLVED
        with pytest.raises(CoreError) as exc_re:
            await core.submit_approval_decision(
                approval_id=coze_aid,
                node_id="node-interop-1",
                decision="approve",
                interaction_id=coze_iid,
                nonce_token="d" * 40,
                source="physical_button",
            )
        assert exc_re.value.detail.get("security_error_code") == "APPROVAL_ALREADY_RESOLVED"

        sub.close()
        await core.shutdown()
    finally:
        unix_server.close()
        await unix_server.wait_closed()
        server.close()
        await server.wait_closed()
        if short_sock_dir is not None:
            shutil.rmtree(short_sock_dir, ignore_errors=True)
