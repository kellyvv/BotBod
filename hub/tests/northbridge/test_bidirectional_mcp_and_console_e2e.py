"""下一代北桥双向 MCP 信道端点、Claude Channels 推送桥与控制台全链路 E2E 测试。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from botbod_hub.app import create_app
from botbod_hub.config import HubConfig
from botbod_hub.console.bootstrap import apply_auto_bootstrap
from botbod_hub.core.models import TurnContext, TurnModality
from botbod_hub.mcp_channel import McpChannelBridge
from botbod_hub.registry.models import DeviceProtocol, DeviceRegistrationInput

REPO_ROOT = Path(__file__).resolve().parents[3]
ADAPTERS_DIR = REPO_ROOT / "adapters"


def _create_test_app(tmp_path: Path):
    base_cfg = HubConfig(
        http_host="127.0.0.1",
        http_port=8080,
        mcp_port=8081,
        db_path=tmp_path / "db" / "botbod.sqlite3",
        audit_ledger_path=tmp_path / "audit" / "ledger.jsonl",
        plugins_dir=ADAPTERS_DIR,
        media_stub_mode="enabled",
    )
    cfg, _ = apply_auto_bootstrap(base_cfg, auto_bootstrap=True)
    extra = dict(cfg.extra_sections or {})
    extra["console"] = {"auto_bootstrapped": True}
    cfg = cfg.model_copy(update={"extra_sections": extra})
    return create_app(cfg, mount_mcp=True, mount_console=True), cfg


def _init_console(client: TestClient) -> str:
    resp = client.post(
        "/api/console/bootstrap/init",
        json={
            "hub_name": "北桥 E2E 测试中枢",
            "admin_password": "StrongPassword2026!",
            "network_mode": "lan",
        },
    )
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrf_token"])


def test_console_northbridge_recipes_create_restart_and_greet_e2e(tmp_path: Path) -> None:
    """验证配方市场接口、北桥配方创建、密钥脱敏、冷重启恢复及一键打招呼验收闭环。"""
    app1, _cfg1 = _create_test_app(tmp_path)
    with TestClient(app1) as client:
        csrf = _init_console(client)
        hdrs = {"X-BotBod-CSRF": csrf}

        # 1. 拉取北桥配方市场与本机发现接口
        rec_resp = client.get("/api/console/northbridge/recipes")
        assert rec_resp.status_code == 200
        rec_data = rec_resp.json()
        assert len(rec_data["drivers"]) == 5
        assert len(rec_data["recipes"]) >= 20

        # 缺 CSRF 调嗅探必须 403；带 CSRF 传非法协议必须 400
        assert (
            client.post(
                "/api/console/northbridge/sniff", json={"url": "http://127.0.0.1"}
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/console/northbridge/sniff",
                json={"url": "ftp://evil.example.invalid"},
                headers=hdrs,
            ).status_code
            == 400
        )

        # 未知北桥配方应返回 400 结构化错误
        bad_rec = client.post(
            "/api/console/bots",
            json={
                "bot_id": "bad-recipe-bot",
                "recipe_id": "nonexistent-recipe-xyz",
                "display_name": "非法配方",
                "enabled": True,
                "config": {},
            },
            headers=hdrs,
        )
        assert bad_rec.status_code == 400

        # 创建禁用态 Bot 后调用打招呼必须优雅返回 ok=False，而非 500 崩溃
        disabled_res = client.post(
            "/api/console/bots",
            json={
                "bot_id": "disabled-dify",
                "recipe_id": "dify",
                "display_name": "已禁用测试",
                "enabled": False,
                "config": {"base_url": "https://dify.example.invalid"},
            },
            headers=hdrs,
        )
        assert disabled_res.status_code == 201
        disabled_greet = client.post(
            "/api/console/bots/disabled-dify/greet",
            json={"speak_on_device": False},
            headers=hdrs,
        )
        assert disabled_greet.status_code == 200
        assert disabled_greet.json()["ok"] is False

        # 2. 通过 recipe_id 创建 Dify 声明式 Bot 与 Claude 双向信道 Bot
        create_dify = client.post(
            "/api/console/bots",
            json={
                "bot_id": "my-dify-agent",
                "recipe_id": "dify",
                "display_name": "我的 Dify 知识库",
                "enabled": True,
                "make_default": True,
                "config": {
                    "base_url": "https://dify.example.invalid",
                    "api_key": "app-dify-top-secret-999",
                },
            },
            headers=hdrs,
        )
        assert create_dify.status_code == 201, create_dify.text
        assert "app-dify-top-secret-999" not in create_dify.text
        dify_card = create_dify.json()["bot"]
        assert dify_card["recipe_id"] == "dify"
        assert dify_card["driver"] == "http-declarative"
        assert dify_card["driver_label"] == "HTTP 流式"
        assert "api_key" in dify_card["secret_fields_configured"]

        create_ch = client.post(
            "/api/console/bots",
            json={
                "bot_id": "claude-channel",
                "recipe_id": "claude-channel",
                "display_name": "Claude 双向信道",
                "enabled": True,
                "config": {"client_kind": "claude_channel"},
            },
            headers=hdrs,
        )
        assert create_ch.status_code == 201, create_ch.text
        assert create_ch.json()["hot_reloaded"] is True

        # 3. 对双向 MCP Bot 执行一键打招呼验收（应写入语音信箱并返回网页音频试听）
        greet_resp = client.post(
            "/api/console/bots/claude-channel/greet",
            json={"prompt": "你好 Claude，请跟桌面小鸭打个招呼", "speak_on_device": False},
            headers=hdrs,
        )
        assert greet_resp.status_code == 200, greet_resp.text
        gdata = greet_resp.json()
        assert gdata["ok"] is True
        assert gdata["tts"]["ok"] is True
        assert gdata["tts"]["byte_length"] > 44

        # 确认消息确实落入中枢 voice_inbox
        inbox_msgs = app1.state.core.voice_inbox.list_messages(
            bot_id="claude-channel", unread_only=True
        )
        assert len(inbox_msgs) == 1
        assert "打个招呼" in inbox_msgs[0]["text"]

        # 4. 验证扩展的 onboarding 目标 claude_channel 与 chatgpt 返回 /mcp/channel 与桥接命令
        ob_ch = client.post(
            "/api/console/mcp/onboarding",
            json={"target": "claude_channel", "token_mode": "static", "bot_id": "claude-channel"},
            headers=hdrs,
        )
        assert ob_ch.status_code == 200, ob_ch.text
        ob_json = ob_ch.json()
        assert ob_json["channel_mcp_url"].endswith("/mcp/channel")
        assert "python -m botbod_hub.mcp_channel" in ob_json["channel_bridge_cmd"]

    # 5. 模拟冷重启：北桥配方 Bot 必须 100% 无损恢复并自动注册到路由器
    app2, _cfg2 = _create_test_app(tmp_path)
    with TestClient(app2) as client2:
        login = client2.post(
            "/api/console/auth/login",
            json={"password": "StrongPassword2026!"},
        )
        assert login.status_code == 200
        loaded = app2.state.core.router.loaded_plugins
        assert "my-dify-agent" in loaded
        assert "claude-channel" in loaded
        assert app2.state.core.router.default_bot_id == "my-dify-agent"


async def test_bidirectional_mcp_channel_endpoint_preserves_6_tools_and_unlocks_inbox(
    tmp_path: Path,
) -> None:
    """验证 /mcp 严守 6 工具冻结契约，/mcp/channel 解锁 9 工具并跑通双向收听与防开麦拦截。"""
    app, _cfg = _create_test_app(tmp_path)

    async with app.router.lifespan_context(app):
        core = app.state.core
        c_handle = app.state.console_handle
        # 签发静态 Bearer 令牌（同时在 /mcp 与 /mcp/channel 生效）
        tok, owner_bot, _prev = c_handle.store.get_or_create_mcp_static_token(bot_id="grok-mcp")
        c_handle.orchestrator._sync_static_mcp_token(tok, owner_bot)

        # 注册一台在线物理硬件
        await core.register_device(
            DeviceRegistrationInput(
                node_id="esp32-bidir-01",
                display_name="桌面圆屏",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32s3",
                device_family="desktop_companion",
                model_id="waveshare-s3-175c",
                firmware_version="0.2.0",
            )
        )
        # 创建双向 MCP Bot
        await c_handle.orchestrator.create_custom_bot(
            bot_id="grok-mcp",
            recipe_id="grok-mcp",
            display_name="Grok 双向信箱",
            enabled=True,
            raw_config={"client_kind": "grok"},
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            auth_headers = {
                "Authorization": f"Bearer {tok}",
                "Accept": "application/json, text/event-stream",
            }

            async def _init_session(endpoint: str) -> str:
                init_resp = await client.post(
                    endpoint,
                    headers=auth_headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {"name": "pytest", "version": "1.0"},
                        },
                    },
                )
                assert init_resp.status_code == 200, init_resp.text
                sid = init_resp.headers["mcp-session-id"]
                await client.post(
                    endpoint,
                    headers={**auth_headers, "mcp-session-id": sid},
                    json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                )
                return sid

            # 1. 原 /mcp 端点严格保持 6 大冻结物理工具（零破坏）
            sid_base = await _init_session("/mcp")
            list_base = await client.post(
                "/mcp",
                headers={**auth_headers, "mcp-session-id": sid_base},
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            assert list_base.status_code == 200
            base_tools = [t["name"] for t in list_base.json()["result"]["tools"]]
            assert len(base_tools) == 6

            # 2. 新 /mcp/channel 端点无令牌返回 401，认证后暴露 9 大工具（含 3 项反向听觉工具）
            unauth = await client.post(
                "/mcp/channel", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            )
            assert unauth.status_code == 401

            sid_ch = await _init_session("/mcp/channel")
            list_ch = await client.post(
                "/mcp/channel",
                headers={**auth_headers, "mcp-session-id": sid_ch},
                json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
            )
            assert list_ch.status_code == 200
            ch_tools = {t["name"] for t in list_ch.json()["result"]["tools"]}
            assert len(ch_tools) == 9
            assert {
                "botbod_hardware_inbox",
                "botbod_wait_for_voice",
                "botbod_hardware_reply",
            }.issubset(ch_tools)

            # 3. 禁区安全校验：botbod_wait_for_voice 夹带 open_mic 必须硬拦截
            bad_mic = await client.post(
                "/mcp/channel",
                headers={**auth_headers, "mcp-session-id": sid_ch},
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "botbod_wait_for_voice",
                        "arguments": {"timeout_seconds": 2, "open_mic": True},
                    },
                },
            )
            assert bad_mic.status_code == 200
            assert bad_mic.json()["result"]["isError"] is True
            assert "MIC_REMOTE_ACTIVATION_FORBIDDEN" in bad_mic.text

            # 4. 完整双向闭环：硬件说话 -> 落入信箱 -> MCP 客户端读取
            # -> 调用 botbod_hardware_reply 播报
            await core.router.dispatch_turn(
                TurnContext(
                    turn_id="v1",
                    node_id="esp32-bidir-01",
                    bot_id="grok-mcp",
                    session_id="sess-g1",
                    modality=TurnModality.TEXT,
                    text="帮我定明天早上八点的闹钟",
                )
            )
            inbox_call = await client.post(
                "/mcp/channel",
                headers={**auth_headers, "mcp-session-id": sid_ch},
                json={
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "botbod_hardware_inbox", "arguments": {"unread_only": True}},
                },
            )
            inbox_res = inbox_call.json()["result"]["structuredContent"]
            assert inbox_res["count"] == 1
            msg_id = inbox_res["messages"][0]["message_id"]
            assert inbox_res["messages"][0]["text"] == "帮我定明天早上八点的闹钟"

            sub_tts = core.event_bus.subscribe(node_id="esp32-bidir-01", event_types=("tts_audio",))
            reply_call = await client.post(
                "/mcp/channel",
                headers={**auth_headers, "mcp-session-id": sid_ch},
                json={
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {
                        "name": "botbod_hardware_reply",
                        "arguments": {
                            "message_id": msg_id,
                            "text": "好的，明天早上八点的闹钟已经帮你定好了！",
                        },
                    },
                },
            )
            assert reply_call.status_code == 200
            reply_sc = reply_call.json()["result"]["structuredContent"]
            assert reply_sc["delivered"] is True
            assert reply_sc["node_id"] == "esp32-bidir-01"
            tts_ev = sub_tts.get_nowait()
            assert "闹钟已经帮你定好了" in tts_ev.payload["text"]

            # 5. 验证 Claude Code Channels 轻量桥接器（McpChannelBridge）JSON-RPC 与工具转发
            pushed_frames: list[dict[str, Any]] = []

            async def _capture(frame: dict[str, Any]) -> None:
                pushed_frames.append(frame)

            bridge = McpChannelBridge(
                hub_url="http://testserver",
                token=tok,
                bot_id="grok-mcp",
                emit_frame=_capture,
                http_client=client,
            )
            init_r = await bridge.handle_jsonrpc_message(
                {"jsonrpc": "2.0", "id": 10, "method": "initialize"}
            )
            assert init_r is not None
            assert "claude/channel" in init_r["result"]["capabilities"]["experimental"]

            # 验证反向通道通知帧结构
            notif = bridge.build_channel_notification(inbox_res["messages"][0])
            assert notif["method"] == "notifications/claude/channel"
            assert notif["params"]["content"] == "帮我定明天早上八点的闹钟"
            assert notif["params"]["meta"]["node_id"] == "esp32-bidir-01"

            # 通过桥接器工具调用 /api/mcp-channel/reply 真实验证推送硬件发声（保持设备端订阅在线）
            call_r = await bridge.handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {
                        "name": "reply_to_hardware",
                        "arguments": {
                            "node_id": "esp32-bidir-01",
                            "text": "来自 Claude Code 反向信道的问候！",
                        },
                    },
                }
            )
            assert call_r is not None
            assert call_r["result"]["isError"] is False
            parsed_reply = json.loads(call_r["result"]["content"][0]["text"])
            assert parsed_reply["ok"] is True
            assert parsed_reply["delivered"] is True
            bridge_tts_ev = sub_tts.get_nowait()
            assert "来自 Claude Code 反向信道的问候" in bridge_tts_ev.payload["text"]
            sub_tts.close()
            await bridge.close()


async def test_greet_bot_uses_preview_node_and_avoids_duplicate_device_tts(
    tmp_path: Path,
) -> None:
    """验证主动型 Bot 打招呼试探回合隔离在线设备，严格遵循 speak_on_device 且零重复播报。"""
    from botbod_hub.northbridge.drivers.http_declarative import HttpDeclarativeDriver

    app, _cfg = _create_test_app(tmp_path)
    async with app.router.lifespan_context(app):
        core = app.state.core
        orch = app.state.console_handle.orchestrator
        await core.register_device(
            DeviceRegistrationInput(
                node_id="esp32-greet-01",
                display_name="验收音箱",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32s3",
                device_family="desktop_companion",
                model_id="waveshare-s3-175c",
                firmware_version="0.2.0",
            )
        )

        # 用内存模拟传输层构造主动型 HTTP 配方驱动并注册进路由器
        def _handler(_req: httpx.Request) -> httpx.Response:
            sse = (
                'data: {"id":"g1","choices":[{"delta":{"content":"你好主人，我已上线！"}}]}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse.encode("utf-8"),
            )

        await orch.create_custom_bot(
            bot_id="greet-http-bot",
            recipe_id="ollama",
            display_name="本地打招呼助手",
            enabled=True,
            raw_config={"base_url": "http://127.0.0.1:11434", "model": "qwen2.5:7b"},
        )
        mock_driver = HttpDeclarativeDriver(
            bot_id="greet-http-bot",
            config={
                "base_url": "http://127.0.0.1:11434",
                "model": "qwen2.5:7b",
                "preset": "openai-chat",
            },
            http_transport=httpx.MockTransport(_handler),
        )
        old_manifest = core.router.loaded_plugins["greet-http-bot"].manifest
        await core.router.unload_adapter("greet-http-bot")
        core.router.register_adapter(
            "greet-http-bot", mock_driver, manifest=old_manifest, overwrite=True
        )
        await core.router.subscribe_all_events(core._on_adapter_outbound_event)

        import asyncio

        # 1. speak_on_device=False 时绝不向真实在线设备推送任何 tts_audio
        sub_dev = core.event_bus.subscribe(node_id="esp32-greet-01", event_types=("tts_audio",))
        res_silent = await orch.greet_bot(
            "greet-http-bot",
            speak_on_device=False,
            node_id="esp32-greet-01",
        )
        assert res_silent["ok"] is True
        assert "我已上线" in res_silent["reply_text"]
        unexpected: list[Any] = []
        while True:
            try:
                unexpected.append(sub_dev.get_nowait())
            except asyncio.QueueEmpty:
                break
        assert unexpected == []

        # 2. speak_on_device=True 时仅向真实在线设备播报唯一一次（绝不重复播报两遍）
        res_loud = await orch.greet_bot(
            "greet-http-bot",
            speak_on_device=True,
            node_id="esp32-greet-01",
        )
        assert res_loud["ok"] is True
        emitted: list[Any] = []
        while True:
            try:
                emitted.append(sub_dev.get_nowait())
            except asyncio.QueueEmpty:
                break
        sub_dev.close()
        assert len(emitted) == 1
        assert "我已上线" in emitted[0].payload["text"]


async def test_bidirectional_mcp_single_speak_cross_bot_isolation_and_required_fields(
    tmp_path: Path,
) -> None:
    """回归验证双向 MCP 零双重播报、跨 Bot 越权窃听拦截、渠道专属令牌与配方必填项拦截。"""
    import asyncio

    from botbod_hub.media.models import SynthesizedAudio

    app, _cfg = _create_test_app(tmp_path)
    async with app.router.lifespan_context(app):
        core = app.state.core
        c_handle = app.state.console_handle
        orch = c_handle.orchestrator

        # 开启 auto_tts_on_bot_reply 与模拟真实 TTS 引擎（专门压测双重播报漏洞）
        core.media.config = core.media.config.model_copy(update={"auto_tts_on_bot_reply": True})

        async def _fake_synth(text: str, **_kw: Any) -> SynthesizedAudio:
            return SynthesizedAudio(
                audio_bytes=b"RIFF" + b"\x00" * 60,
                mime_type="audio/wav",
                codec="pcm16le",
                sample_rate_hz=16000,
                engine_id="fake-real",
                duration_ms=200,
                text_sha256="0" * 64,
                sanitized_text=text,
                sanitized_text_bytes=len(text.encode("utf-8")),
            )

        core._has_real_tts_engine = lambda: True  # type: ignore[method-assign]
        core.media.synthesize = _fake_synth  # type: ignore[method-assign]

        await core.register_device(
            DeviceRegistrationInput(
                node_id="esp32-sec-01",
                display_name="安全测试鸭",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32s3",
                device_family="desktop_companion",
                model_id="waveshare-s3-175c",
                firmware_version="0.2.0",
            )
        )

        # 1. 北桥配方漏填必填项（dify 缺 api_key）时必须报告热加载失败而非假就绪
        missing_res = await orch.create_custom_bot(
            bot_id="dify-missing-key",
            recipe_id="dify",
            display_name="缺密钥 Dify",
            enabled=True,
            raw_config={"base_url": "https://dify.example.invalid"},
        )
        assert missing_res["ok"] is False
        assert missing_res["hot_reloaded"] is False
        assert "缺少必填配置项" in str(missing_res["error"])

        # 2. 创建两个彼此隔离的双向 MCP Bot：grok-mcp 与 claude-channel
        await orch.create_custom_bot(
            bot_id="grok-mcp",
            recipe_id="grok-mcp",
            display_name="Grok 双向信箱",
            enabled=True,
            raw_config={},
        )
        await orch.create_custom_bot(
            bot_id="claude-channel",
            recipe_id="claude-channel",
            display_name="Claude 反向信道",
            enabled=True,
            raw_config={},
        )

        # 生成 claude_channel 接入包（不传 bot_id），应默认绑定 claude-channel 并签发专属静态令牌
        ob_claude = orch.build_mcp_onboarding(target="claude_channel", token_mode="static")
        assert ob_claude["bot_id"] == "claude-channel"
        tok_claude = ob_claude["token"]

        tok_grok, owner_grok, _ = c_handle.store.get_or_create_mcp_static_token(bot_id="grok-mcp")
        orch._sync_static_mcp_token(tok_grok, owner_grok)
        assert tok_claude != tok_grok

        # 分别向两个 Bot 发送硬件语音
        await core.router.dispatch_turn(
            TurnContext(
                turn_id="t-grok",
                node_id="esp32-sec-01",
                bot_id="grok-mcp",
                session_id="s-g",
                modality=TurnModality.TEXT,
                text="Grok 听见了吗",
            )
        )
        await core.router.dispatch_turn(
            TurnContext(
                turn_id="t-claude",
                node_id="esp32-sec-01",
                bot_id="claude-channel",
                session_id="s-c",
                modality=TurnModality.TEXT,
                text="Claude 私密语音内容",
            )
        )
        claude_msg_id = core.voice_inbox.list_messages(bot_id="claude-channel")[0]["message_id"]

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as cli:
            # 3. 验证单次播报（零双重播报）：auto_tts_on_bot_reply=True 时仅发 1 条 tts_audio
            sub_tts = core.event_bus.subscribe(node_id="esp32-sec-01", event_types=("tts_audio",))
            rep_ok = await cli.post(
                "/api/mcp-channel/reply",
                headers={"Authorization": f"Bearer {tok_grok}"},
                json={"text": "收到啦，今天晴天"},
            )
            assert rep_ok.status_code == 200, rep_ok.text
            await asyncio.sleep(0.05)
            spoken_evs: list[Any] = []
            while True:
                try:
                    spoken_evs.append(sub_tts.get_nowait())
                except asyncio.QueueEmpty:
                    break
            sub_tts.close()
            assert len(spoken_evs) == 1
            assert spoken_evs[0].payload["text"] == "收到啦，今天晴天"

            # 4. 跨 Bot 越权窃听与冒充必须全部 403 硬拦截
            steal_inbox = await cli.get(
                "/api/mcp-channel/inbox?bot_id=claude-channel",
                headers={"Authorization": f"Bearer {tok_grok}"},
            )
            assert steal_inbox.status_code == 403

            steal_stream = await cli.get(
                "/api/mcp-channel/stream?bot_id=claude-channel",
                headers={"Authorization": f"Bearer {tok_grok}"},
            )
            assert steal_stream.status_code == 403

            forge_reply_bot = await cli.post(
                "/api/mcp-channel/reply",
                headers={"Authorization": f"Bearer {tok_grok}"},
                json={"bot_id": "claude-channel", "text": "冒充回复"},
            )
            assert forge_reply_bot.status_code == 403

            forge_reply_msg = await cli.post(
                "/api/mcp-channel/reply",
                headers={"Authorization": f"Bearer {tok_grok}"},
                json={"message_id": claude_msg_id, "text": "篡改他人消息"},
            )
            assert forge_reply_msg.status_code == 403

            # 5. 合法主体使用专属令牌可正常读取并单次回复自己的语音信箱
            own_inbox = await cli.get(
                "/api/mcp-channel/inbox",
                headers={"Authorization": f"Bearer {tok_claude}"},
            )
            assert own_inbox.status_code == 200
            assert own_inbox.json()["count"] == 1
            assert own_inbox.json()["messages"][0]["text"] == "Claude 私密语音内容"


async def test_bidirectional_mcp_offline_listener_emits_clear_notice_and_preserves_queue(
    tmp_path: Path,
) -> None:
    """验证双向 MCP 无订阅且无在线等待者时，仍正常入箱并向硬件发人话提示且解除思考态。"""
    import asyncio
    import base64

    from botbod_hub.core.models import (
        DispatchTaskStatus,
        TerminalState,
        TurnRequest,
    )
    from botbod_hub.gateways.bbp_lite.translator import BbpLiteTranslator
    from botbod_hub.mcp_server.events import EventsSubscribeParams, WebhookDeliveryInput

    app, _cfg = _create_test_app(tmp_path)
    async with app.router.lifespan_context(app):
        core = app.state.core
        orch = app.state.console_handle.orchestrator

        await orch.create_custom_bot(
            bot_id="openai-dots-mcp",
            recipe_id="openai-dots-mcp",
            display_name="OpenAI Dots (MCP)",
            enabled=True,
            make_default=True,
            raw_config={"client_kind": "openai_dots"},
        )
        await core.register_device(
            DeviceRegistrationInput(
                node_id="esp32-dots-offline-01",
                display_name="微雪桌面圆屏",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32s3",
                device_family="desktop_companion",
                model_id="waveshare-s3-175c",
                firmware_version="0.2.0",
                active_bot_id="openai-dots-mcp",
            )
        )

        # 1. 无 MCP Events 订阅且无 wait_for_voice / SSE 等待者
        assert core.has_active_mcp_listener("openai-dots-mcp") is False

        sent_frames: list[dict[str, Any]] = []
        seq_box = [0]

        def _next_seq() -> int:
            seq_box[0] += 1
            return seq_box[0]

        async def _send_json(frame: dict[str, Any]) -> None:
            sent_frames.append(frame)

        async def _send_bytes(_b: bytes) -> None:
            return None

        async def _on_reg(_nid: str) -> None:
            return None

        translator = BbpLiteTranslator(
            core=core,
            auth_device_id="esp32-dots-offline-01",
            send_json=_send_json,
            send_bytes=_send_bytes,
            next_seq=_next_seq,
            on_registered=_on_reg,
        )
        translator.node_id = "esp32-dots-offline-01"

        sub_ev = core.event_bus.subscribe(node_id="esp32-dots-offline-01")
        try:
            # 直接验证驱动 dispatch_turn 返回 QUEUED 且正常入箱
            drv_ack = await core.router.dispatch_turn(
                TurnContext(
                    turn_id="t-offline-direct",
                    node_id="esp32-dots-offline-01",
                    bot_id="openai-dots-mcp",
                    session_id="sess-dots-off",
                    modality=TurnModality.TEXT,
                    text="帮我查下今天提醒",
                )
            )
            assert drv_ack.accepted is True
            assert drv_ack.status == DispatchTaskStatus.QUEUED

            # 语音必须已正常写入收件箱，外部重连后仍可读取
            queued_msgs = core.voice_inbox.list_messages(bot_id="openai-dots-mcp", unread_only=True)
            assert len(queued_msgs) == 1
            assert queued_msgs[0]["text"] == "帮我查下今天提醒"

            # 收集总线事件并通过 BbpLiteTranslator 投影为微雪帧
            bus_evs = []
            while sub_ev.qsize > 0:
                ev = sub_ev.get_nowait()
                bus_evs.append(ev)
                await translator._project_outbound_event(ev)

            cards = [e for e in bus_evs if e.event_type == "assistant_card"]
            assert len(cards) == 1
            assert "暂未连线" in cards[0].payload["body"]
            assert "Dots" in cards[0].payload["body"]

            # 硬件会收到 ui.card（解除思考态并显示清晰人话提示）与 ui.state(idle)
            ui_cards = [f for f in sent_frames if f.get("type") == "ui.card"]
            ui_states = [f for f in sent_frames if f.get("type") == "ui.state"]
            assert len(ui_cards) == 1
            assert "暂未连线" in ui_cards[0]["payload"]["body"]
            assert any(f["payload"].get("state") == "idle" for f in ui_states)

            # 端到端通过 HubCore.submit_turn 验证状态机不会卡死在 THINKING，而是恢复到 IDLE
            turn_ack = await core.submit_turn(
                TurnRequest(
                    turn_id="t-offline-submit",
                    node_id="esp32-dots-offline-01",
                    bot_id="openai-dots-mcp",
                    modality=TurnModality.TEXT,
                    text="第二句离线语音",
                )
            )
            assert turn_ack.accepted is True
            assert (
                core.state_machine.get_state("esp32-dots-offline-01", "openai-dots-mcp")
                == TerminalState.IDLE
            )
            # 清空队列准备下一阶段断言
            while sub_ev.qsize > 0:
                sub_ev.get_nowait()

            # 2. 当存在在线 wait_for_message 监听者时，不发离线提示，保持正常思考态
            # 先把前面两条未读消息标记为已确认，使 wait_for_message 进入阻塞等待
            core.voice_inbox.list_messages(
                bot_id="openai-dots-mcp", unread_only=True, mark_acked=True
            )
            waiter_task = asyncio.create_task(
                core.voice_inbox.wait_for_message(
                    bot_id="openai-dots-mcp",
                    timeout_s=3.0,
                    mark_acked=True,
                )
            )
            await asyncio.sleep(0.05)
            assert core.has_active_mcp_listener("openai-dots-mcp") is True

            ack_online = await core.router.dispatch_turn(
                TurnContext(
                    turn_id="t-online-waiter",
                    node_id="esp32-dots-offline-01",
                    bot_id="openai-dots-mcp",
                    session_id="sess-dots-on",
                    modality=TurnModality.TEXT,
                    text="在线等待时说话",
                )
            )
            assert ack_online.status == DispatchTaskStatus.QUEUED
            waited_msg = await asyncio.wait_for(waiter_task, timeout=2.0)
            assert waited_msg is not None
            assert waited_msg["text"] == "在线等待时说话"

            online_evs = []
            while sub_ev.qsize > 0:
                online_evs.append(sub_ev.get_nowait())
            assert not any(e.event_type == "assistant_card" for e in online_evs)
            assert any(
                e.event_type == "agent_status" and e.payload.get("state") == "thinking"
                for e in online_evs
            )

            # 3. 当存在活跃 MCP 2.0 Events 订阅时，同样视为在线且不发离线提示
            from mcp.server.auth.provider import AccessToken

            fake_tok = AccessToken(
                token="t",
                client_id="dots-client",
                scopes=["physical:read"],
                subject="openai-dots-mcp",
            )
            whsec = "whsec_" + base64.b64encode(b"dots-active-sub-secret-key-0001").decode("ascii")
            sub_res = await core.mcp_events.subscribe(
                EventsSubscribeParams(
                    name="hardware.voice_message",
                    arguments={},
                    delivery=WebhookDeliveryInput(
                        mode="webhook",
                        url="https://dots.online.example/events",
                        secret=whsec,
                    ),
                ),
                access_token=fake_tok,
            )
            assert sub_res["status"] == "active"
            assert core.has_active_mcp_listener("openai-dots-mcp") is True
            await core.router.dispatch_turn(
                TurnContext(
                    turn_id="t-online-sub",
                    node_id="esp32-dots-offline-01",
                    bot_id="openai-dots-mcp",
                    session_id="sess-dots-sub",
                    modality=TurnModality.TEXT,
                    text="有活跃订阅时说话",
                )
            )
            sub_evs = []
            while sub_ev.qsize > 0:
                sub_evs.append(sub_ev.get_nowait())
            assert not any(e.event_type == "assistant_card" for e in sub_evs)
        finally:
            sub_ev.close()


