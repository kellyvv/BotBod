"""BotBod 1.0 四大开源一键体验拼图端到端离线自动化测试。"""

from __future__ import annotations

import asyncio
import base64
import os
import stat
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from botbod_hub.app import create_app
from botbod_hub.config import HubConfig
from botbod_hub.console.bootstrap import apply_auto_bootstrap
from botbod_hub.console.tunnel_manager import PublicTunnelManager
from botbod_hub.network.mdns import (
    build_mdns_response_packet,
    encode_dns_name,
    parse_mdns_query_names,
)
from botbod_hub.registry.models import DeviceProtocol, DeviceRegistrationInput

REPO_ROOT = Path(__file__).resolve().parents[3]
ADAPTERS_DIR = REPO_ROOT / "adapters"


def _create_app_for_test(tmp_path: Path):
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
    app = create_app(cfg, mount_mcp=True, mount_console=True)
    return app, cfg


def _init_console(client: TestClient) -> str:
    resp = client.post(
        "/api/console/bootstrap/init",
        json={
            "hub_name": "开源体验测试中枢",
            "admin_password": "StrongPassword2026!",
            "network_mode": "lan",
        },
    )
    assert resp.status_code == 200, resp.text
    csrf = resp.json()["csrf_token"]
    assert csrf
    return str(csrf)


def _write_fake_cloudflared(tmp_path: Path, env_dump_file: Path) -> Path:
    script = tmp_path / "fake_cloudflared.py"
    script.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, sys, time\n"
        f"open({str(env_dump_file)!r}, 'w', encoding='utf-8').write(\n"
        "    'ARGV=' + ' '.join(sys.argv[1:]) + '\\n'\n"
        "    + 'ENV_TOKEN=' + os.environ.get('TUNNEL_TOKEN', '') + '\\n'\n"
        ")\n"
        "if 'run' in sys.argv:\n"
        "    sys.stderr.write('INF Registered tunnel connection connIndex=0\\n')\n"
        "else:\n"
        "    sys.stderr.write(\n"
        "        'INF |  https://botbod-offline-demo.trycloudflare.com  |\\n'\n"
        "    )\n"
        "sys.stderr.flush()\n"
        "stop = False\n"
        "def _h(_sig, _frm):\n"
        "    global stop\n"
        "    stop = True\n"
        "signal.signal(signal.SIGTERM, _h)\n"
        "signal.signal(signal.SIGINT, _h)\n"
        "deadline = time.time() + 15\n"
        "while not stop and time.time() < deadline:\n"
        "    time.sleep(0.05)\n",
        encoding="utf-8",
    )
    os.chmod(script, stat.S_IRWXU)
    return script


def test_puzzle1_one_click_tunnel_and_mcp_onboarding_with_live_static_token(
    tmp_path: Path,
) -> None:
    """拼图 1：一键免费临时隧道捕获公网地址、固定隧道密钥走环境变量、4 平台接入话术与令牌热验签。"""
    env_dump = tmp_path / "cf_dump.txt"
    fake_cf = _write_fake_cloudflared(tmp_path, env_dump)

    app, _cfg = _create_app_for_test(tmp_path)
    # 注入离线假 cloudflared 管理器替换默认隧道管理器
    c_handle = app.state.console_handle
    fake_mgr = PublicTunnelManager(
        local_target_url="http://127.0.0.1:8080",
        binary_finder=lambda: str(fake_cf),
        on_public_url=c_handle.orchestrator._on_tunnel_public_url,
    )
    c_handle.orchestrator._tunnel = fake_mgr
    c_handle.tunnel = fake_mgr

    with TestClient(app) as client:
        csrf = _init_console(client)
        hdrs = {"X-BotBod-CSRF": csrf}

        # 1. 启动免费临时隧道并自动捕获 trycloudflare.com 地址
        start_resp = client.post(
            "/api/console/network/tunnel/start",
            json={"mode": "quick_tunnel", "wait_timeout_s": 5.0},
            headers=hdrs,
        )
        assert start_resp.status_code == 200, start_resp.text
        st = start_resp.json()
        assert st["ok"] is True
        assert st["running"] is True
        assert st["public_base_url"] == "https://botbod-offline-demo.trycloudflare.com"
        assert st["mcp_url"] == "https://botbod-offline-demo.trycloudflare.com/mcp"

        # 2. 为 4 个主流 Bot 平台生成接入话术包并验证静态 MCP 令牌真实验签与轮转吊销
        verifier = app.state.runtime.mcp_handle.token_verifier
        assert verifier is not None

        first_static_token = ""
        for target in ("grok", "openclaw", "claude", "generic_mcp"):
            ob = client.post(
                "/api/console/mcp/onboarding",
                json={"target": target, "token_mode": "static"},
                headers=hdrs,
            )
            assert ob.status_code == 200, ob.text
            data = ob.json()
            assert data["ok"] is True
            assert data["target"] == target
            assert data["is_public_url"] is True
            assert data["mcp_url"] == "https://botbod-offline-demo.trycloudflare.com/mcp"
            assert data["token"] and data["token"] in data["auth_header"]
            assert data["config_snippet"] and data["prompt_text"] and data["steps"]
            if not first_static_token:
                first_static_token = data["token"]
            else:
                # 静态持久令牌在未请求轮转时保持一致，便于多平台挂接
                assert data["token"] == first_static_token

        # 真实通过 McpSecurityMiddleware 使用的验签器核验静态令牌
        claims = asyncio.run(verifier.verify_token(first_static_token))
        assert claims is not None and claims.subject and "botbod:physical" in claims.scopes

        # 轮转静态令牌后，旧令牌必须立即失效、新令牌生效
        rot = client.post(
            "/api/console/mcp/onboarding",
            json={"target": "grok", "token_mode": "static", "rotate_static": True},
            headers=hdrs,
        )
        assert rot.status_code == 200
        new_static_token = rot.json()["token"]
        assert new_static_token != first_static_token
        assert asyncio.run(verifier.verify_token(new_static_token)) is not None
        assert asyncio.run(verifier.verify_token(first_static_token)) is None

        # 3. 固定域名隧道必须通过子进程 TUNNEL_TOKEN 环境变量传参，严禁暴露在命令行参数
        fixed_resp = client.post(
            "/api/console/network/tunnel/start",
            json={
                "mode": "named_tunnel",
                "public_base_url": "https://hub.myhome.example",
                "tunnel_token": "cf-named-secret-token-xyz987",
                "wait_timeout_s": 3.0,
            },
            headers=hdrs,
        )
        assert fixed_resp.status_code == 200
        dumped = env_dump.read_text(encoding="utf-8")
        assert "ENV_TOKEN=cf-named-secret-token-xyz987" in dumped
        assert "cf-named-secret-token-xyz987" not in dumped.splitlines()[0]

        # 4. 一键停止隧道并切回纯局域网模式
        stop_resp = client.post(
            "/api/console/network/tunnel/stop",
            json={"reset_to_lan": True},
            headers=hdrs,
        )
        assert stop_resp.status_code == 200
        assert stop_resp.json()["running"] is False
        assert stop_resp.json()["mode"] == "lan"
        assert stop_resp.json()["public_base_url"] == ""


def test_puzzle1_missing_cloudflared_binary_degrades_gracefully(tmp_path: Path) -> None:
    """缺 cloudflared 二进制时返回清晰报错与跨平台安装命令，不抛出 500 崩溃。"""
    app, _cfg = _create_app_for_test(tmp_path)
    c_handle = app.state.console_handle
    missing_mgr = PublicTunnelManager(
        local_target_url="http://127.0.0.1:8080",
        binary_finder=lambda: None,
        on_public_url=c_handle.orchestrator._on_tunnel_public_url,
    )
    c_handle.orchestrator._tunnel = missing_mgr
    c_handle.tunnel = missing_mgr

    with TestClient(app) as client:
        csrf = _init_console(client)
        st = client.get("/api/console/network/tunnel/status").json()
        assert st["cloudflared_available"] is False
        assert st["install_hint"]

        res = client.post(
            "/api/console/network/tunnel/start",
            json={"mode": "quick_tunnel"},
            headers={"X-BotBod-CSRF": csrf},
        )
        assert res.status_code == 200
        assert res.json()["ok"] is False
        assert res.json()["state"] == "error"
        assert "cloudflared" in res.json()["last_error"]


def test_puzzle2_gui_create_delete_and_cold_restart_custom_bots(tmp_path: Path) -> None:
    """拼图 2：图形化新增 generic-webhook / im-socket 自定义 Bot、热挂载、冷重启恢复与安全删除。"""
    app1, _cfg1 = _create_app_for_test(tmp_path)
    with TestClient(app1) as client:
        csrf = _init_console(client)
        hdrs = {"X-BotBod-CSRF": csrf}

        # 1. 获取 Bot 模板列表应包含 generic-webhook 与 im-socket
        bots_res = client.get("/api/console/bots").json()
        tpl_ids = [t["template_id"] for t in bots_res["templates"]]
        assert "generic-webhook" in tpl_ids
        assert "im-socket" in tpl_ids

        # 2. 图形化新增自定义通用 Webhook Bot 与免穿透 IM Bot
        create_gwh = client.post(
            "/api/console/bots",
            json={
                "bot_id": "my-n8n-bot",
                "template_id": "generic-webhook",
                "display_name": "我的 n8n 工作流助手",
                "enabled": True,
                "make_default": True,
                "config": {
                    "webhook_url": "https://n8n.example.invalid/webhook/botbod",
                    "auth_mode": "bearer",
                    "auth_token": "n8n-super-secret-001",
                    "response_mode": "sync",
                },
            },
            headers=hdrs,
        )
        assert create_gwh.status_code == 201, create_gwh.text
        body_gwh = create_gwh.json()
        assert body_gwh["ok"] is True
        assert body_gwh["hot_reloaded"] is True
        assert "n8n-super-secret-001" not in create_gwh.text
        assert "my-n8n-bot" in app1.state.runtime.core.router.loaded_plugins

        create_im = client.post(
            "/api/console/bots",
            json={
                "bot_id": "my-tg-openclaw",
                "template_id": "im-socket",
                "display_name": "我的 Telegram OpenClaw",
                "enabled": True,
                "config": {
                    "provider": "telegram_polling",
                    "telegram_bot_token": "123456:fake-tg-token-xyz",
                    "telegram_chat_id": "-1008899",
                    "auto_start_listener": False,
                },
            },
            headers=hdrs,
        )
        assert create_im.status_code == 201, create_im.text
        assert create_im.json()["hot_reloaded"] is True
        assert "fake-tg-token-xyz" not in create_im.text

        # 生成一个静态 MCP 令牌供下方冷重启恢复验证
        ob = client.post(
            "/api/console/mcp/onboarding",
            json={"target": "openclaw", "token_mode": "static"},
            headers=hdrs,
        )
        saved_static_tok = ob.json()["token"]

        # 禁止删除内置模板适配器
        deny_builtin = client.delete("/api/console/bots/generic-webhook", headers=hdrs)
        assert deny_builtin.status_code == 400

    # 3. 模拟冷重启：使用相同持久化目录重建中枢实例，自定义 Bot 与静态 MCP 令牌应无损恢复
    app2, _cfg2 = _create_app_for_test(tmp_path)
    with TestClient(app2) as client2:
        login = client2.post(
            "/api/console/auth/login",
            json={"password": "StrongPassword2026!"},
        )
        assert login.status_code == 200
        csrf2 = login.json()["csrf_token"]

        loaded = app2.state.runtime.core.router.loaded_plugins
        assert "my-n8n-bot" in loaded
        assert "my-tg-openclaw" in loaded
        assert app2.state.runtime.core.router.default_bot_id == "my-n8n-bot"

        # 静态 MCP 令牌冷重启后立即可验签
        verifier2 = app2.state.runtime.mcp_handle.token_verifier
        assert asyncio.run(verifier2.verify_token(saved_static_tok)) is not None

        # 4. 删除自定义 Bot
        del_res = client2.delete(
            "/api/console/bots/my-n8n-bot",
            headers={"X-BotBod-CSRF": csrf2},
        )
        assert del_res.status_code == 200
        assert "my-n8n-bot" not in app2.state.runtime.core.router.loaded_plugins


def test_puzzle3_voice_engine_hot_switch_and_device_test_tts(tmp_path: Path) -> None:
    """拼图 3：开源语音引擎热切换、网页试听音频输出与在线物理硬件一键真机发声推送。"""
    app, _cfg = _create_app_for_test(tmp_path)
    with TestClient(app) as client:
        csrf = _init_console(client)
        hdrs = {"X-BotBod-CSRF": csrf}

        # 1. 读取当前语音能力视图
        view0 = client.get("/api/console/media").json()
        assert "capabilities" in view0
        assert "ffmpeg_available" in view0["capabilities"]

        # 2. 热切换为开源推荐组合（faster-whisper + edge-tts + 自动朗读）
        upd = client.put(
            "/api/console/media",
            json={
                "stt_engine": "faster-whisper",
                "tts_engine": "edge-tts",
                "whisper_model": "base",
                "tts_voice": "zh-CN-YunxiNeural",
                "auto_tts_on_bot_reply": True,
            },
            headers=hdrs,
        )
        assert upd.status_code == 200, upd.text
        live_media_cfg = app.state.runtime.core.media.config
        assert live_media_cfg.stt_engine == "faster-whisper"
        assert live_media_cfg.tts_engine == "edge-tts"
        assert live_media_cfg.whisper_model == "base"
        assert live_media_cfg.tts_voice == "zh-CN-YunxiNeural"
        assert live_media_cfg.auto_tts_on_bot_reply is True

        # 3. 切至离线确定性桩进行全离线试听（网页 + 无硬件拦截 + 在线真机下发）
        stub_upd = client.put(
            "/api/console/media",
            json={
                "stt_engine": "deterministic-local",
                "tts_engine": "deterministic-local",
                "auto_tts_on_bot_reply": True,
            },
            headers=hdrs,
        )
        assert stub_upd.status_code == 200

        # 3a. 网页试听返回完整 WAV base64
        browser_tts = client.post(
            "/api/console/media/test-tts",
            json={"text": "你好，这是网页语音试听测试。", "target": "browser"},
            headers=hdrs,
        )
        assert browser_tts.status_code == 200
        bdata = browser_tts.json()
        assert bdata["ok"] is True
        assert bdata["byte_length"] > 44
        raw_wav = base64.b64decode(bdata["audio_base64"])
        assert raw_wav[:4] == b"RIFF"

        # 3b. 无在线硬件时 target="device" 应清晰提示不崩溃
        no_dev = client.post(
            "/api/console/media/test-tts",
            json={"text": "尝试推给硬件", "target": "device"},
            headers=hdrs,
        )
        assert no_dev.status_code == 200
        assert no_dev.json()["ok"] is False

        # 3c. 注册在线物理硬件并订阅事件总线，验证一键真机试听通过 mcp_speak 真实推送音频与字幕
        core = app.state.runtime.core
        core.registry.register_or_update(
            DeviceRegistrationInput(
                node_id="node-waveshare-01",
                display_name="桌面圆屏鸭",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32s3",
                device_family="desktop_companion",
                model_id="waveshare-s3-175c",
                firmware_version="0.2.0",
            )
        )
        sub = core.event_bus.subscribe(
            node_id="node-waveshare-01",
            event_types=("tts_audio",),
        )

        both_tts = client.post(
            "/api/console/media/test-tts",
            json={
                "text": "桌面硬件试音成功！",
                "target": "both",
                "node_id": "node-waveshare-01",
                "volume_pct": 80,
            },
            headers=hdrs,
        )
        assert both_tts.status_code == 200, both_tts.text
        both_data = both_tts.json()
        assert both_data["ok"] is True
        assert both_data["device_delivery"]["delivered"] is True
        assert both_data["device_delivery"]["node_id"] == "node-waveshare-01"
        assert both_data["device_delivery"]["applied_volume_pct"] == 80
        assert both_data["byte_length"] > 44
        pushed_ev = sub.get_nowait()
        assert pushed_ev.node_id == "node-waveshare-01"
        assert pushed_ev.payload.get("text") == "桌面硬件试音成功！"
        sub.close()


def test_puzzle4_mdns_packets_discovery_endpoint_and_softap_provision(tmp_path: Path) -> None:
    """拼图 4：mDNS 报文构造/查询解析、免登录局域网发现接口与手机 SoftAP 配网凭据铸造。"""
    # 1. 验证 mDNS 查询解析与防压缩指针环保护
    q_hdr = b"\x00\x00\x00\x00\x00\x01\x00\x00\x00\x00\x00\x00"
    q_pkt = q_hdr + encode_dns_name("_botbod._tcp.local") + b"\x00\x0c\x00\x01"
    parsed_q = parse_mdns_query_names(q_pkt)
    assert parsed_q == [("_botbod._tcp.local", 12)]

    # 恶意压缩指针环报文绝不死循环且返回空列表
    loop_q = q_hdr + b"\xc0\x0c\x00\x01\x00\x01"
    assert parse_mdns_query_names(loop_q) == []

    resp_pkt = build_mdns_response_packet(
        hostname="botbod.local",
        ipv4="192.168.10.22",
        port=8080,
    )
    assert len(resp_pkt) > 60
    assert b"botbod" in resp_pkt

    # 2. 验证 /api/discovery/info 免登录访问、无敏感信息、/healthz 带 mDNS 元数据及 wifi_softap 配网
    app, _cfg = _create_app_for_test(tmp_path)
    with TestClient(app) as client:
        disc = client.get("/api/discovery/info")
        assert disc.status_code == 200
        djson = disc.json()
        assert djson["mdns_service_type"] == "_botbod._tcp.local"
        assert djson["mdns_hostname"].endswith(".local")
        assert djson["ws_path"] == "/ws/bbp-lite/v1"
        assert "secret" not in disc.text.lower()
        assert "password" not in disc.text.lower()

        hz = client.get("/healthz").json()
        assert "mdns_hostname" in hz and "mdns_active" in hz

        csrf = _init_console(client)
        prov = client.post(
            "/api/console/devices/provision",
            json={"device_name": "客厅桌面鸭", "mode": "wifi_softap"},
            headers={"X-BotBod-CSRF": csrf},
        )
        assert prov.status_code == 200, prov.text
        pdata = prov.json()
        assert pdata["ok"] is True
        assert pdata["mode"] == "wifi_softap"
        assert pdata["sdk_token"].startswith("bbsdk_")
        assert pdata["portal_url"] == "http://192.168.4.1"
        assert pdata["ap_ssid_prefix"] == "BotBod-Setup-"
        assert pdata["recommended_hub_url"] == "auto"
        assert "botbod.local" in pdata["mdns_url"]

        # 支持显式绑定自定义 device_id，与手机门户填写保持一致
        prov_custom = client.post(
            "/api/console/devices/provision",
            json={
                "device_name": "书房圆屏鸭",
                "mode": "wifi_softap",
                "device_id": "bb-esp32-study-01",
            },
            headers={"X-BotBod-CSRF": csrf},
        )
        assert prov_custom.status_code == 200, prov_custom.text
        assert prov_custom.json()["device_id"] == "bb-esp32-study-01"
        assert prov_custom.json()["sdk_token"].startswith("bbsdk_")


def _write_crashing_quick_cloudflared(tmp_path: Path) -> Path:
    script = tmp_path / "crashing_cloudflared.py"
    script.write_text(
        f"#!{sys.executable}\n"
        "import sys, time\n"
        "sys.stderr.write('INF |  https://ephemeral-crash-demo.trycloudflare.com  |\\n')\n"
        "sys.stderr.flush()\n"
        "time.sleep(0.35)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    os.chmod(script, stat.S_IRWXU)
    return script


def test_puzzle1_tunnel_error_isolation_partial_update_expiry_and_onboarding_bot_id(
    tmp_path: Path,
) -> None:
    """回归：缺二进制不破坏固定域名、部分更新不误 400、静态令牌不串 bot_id 与临时隧道崩退清 URL。"""
    app, _cfg = _create_app_for_test(tmp_path)
    c_handle = app.state.console_handle
    missing_mgr = PublicTunnelManager(
        local_target_url="http://127.0.0.1:8080",
        binary_finder=lambda: None,
        on_public_url=c_handle.orchestrator._on_tunnel_public_url,
        on_public_url_expired=c_handle.orchestrator._on_tunnel_public_url_expired,
    )
    c_handle.orchestrator._tunnel = missing_mgr
    c_handle.tunnel = missing_mgr

    with TestClient(app) as client:
        csrf = _init_console(client)
        hdrs = {"X-BotBod-CSRF": csrf}

        # 1. 先配置固定公网域名
        put1 = client.put(
            "/api/console/network/tunnel",
            json={"mode": "named_tunnel", "public_base_url": "https://saved.example.com"},
            headers=hdrs,
        )
        assert put1.status_code == 200, put1.text
        assert put1.json()["network"]["public_base_url"] == "https://saved.example.com"

        # 2. 在缺 cloudflared 时点击一键临时隧道：应报错但不覆盖原固定域名与模式
        fail_quick = client.post(
            "/api/console/network/tunnel/start",
            json={"mode": "quick_tunnel"},
            headers=hdrs,
        )
        assert fail_quick.status_code == 200
        fq = fail_quick.json()
        assert fq["ok"] is False
        assert fq["state"] == "error"
        assert fq["public_base_url"] == "https://saved.example.com"
        assert fq["mode"] == "named_tunnel"

        # 3. 随后仅修改 remote_console_enabled（不重复传 public_base_url）：应成功且清除残留错误态
        put2 = client.put(
            "/api/console/network/tunnel",
            json={"mode": "named_tunnel", "remote_console_enabled": True},
            headers=hdrs,
        )
        assert put2.status_code == 200, put2.text
        assert put2.json()["network"]["public_base_url"] == "https://saved.example.com"
        assert put2.json()["network"]["remote_console_enabled"] is True
        assert put2.json()["tunnel"]["state"] != "error"
        assert put2.json()["tunnel"]["last_error"] == ""

        # 4. 复用静态 MCP 令牌时，不同目标与自定义 bot_id 不串味
        ob_grok = client.post(
            "/api/console/mcp/onboarding",
            json={"target": "grok", "token_mode": "static"},
            headers=hdrs,
        ).json()
        ob_openclaw = client.post(
            "/api/console/mcp/onboarding",
            json={"target": "openclaw", "token_mode": "static"},
            headers=hdrs,
        ).json()
        ob_custom = client.post(
            "/api/console/mcp/onboarding",
            json={"target": "generic_mcp", "token_mode": "static", "bot_id": "my-n8n-bot"},
            headers=hdrs,
        ).json()
        assert ob_grok["token"] == ob_openclaw["token"] == ob_custom["token"]
        assert ob_grok["bot_id"] == "grok-bot"
        assert ob_openclaw["bot_id"] == "generic-webhook"
        assert ob_custom["bot_id"] == "my-n8n-bot"
        assert ob_grok["webhook_url"].endswith("/adapters/grok-bot/webhook")
        assert ob_openclaw["webhook_url"].endswith("/adapters/generic-webhook/webhook")
        assert ob_custom["webhook_url"].endswith("/adapters/my-n8n-bot/webhook")

        # 5. 临时隧道子进程异常退出后，失效的 trycloudflare.com 地址必须自动清空
        crash_cf = _write_crashing_quick_cloudflared(tmp_path)
        crash_mgr = PublicTunnelManager(
            local_target_url="http://127.0.0.1:8080",
            binary_finder=lambda: str(crash_cf),
            on_public_url=c_handle.orchestrator._on_tunnel_public_url,
            on_public_url_expired=c_handle.orchestrator._on_tunnel_public_url_expired,
        )
        c_handle.orchestrator._tunnel = crash_mgr
        c_handle.tunnel = crash_mgr

        st_start = client.post(
            "/api/console/network/tunnel/start",
            json={"mode": "quick_tunnel", "wait_timeout_s": 3.0},
            headers=hdrs,
        ).json()
        assert st_start["public_base_url"] == "https://ephemeral-crash-demo.trycloudflare.com"

        import time

        deadline = time.monotonic() + 3.0
        final_st = st_start
        while time.monotonic() < deadline:
            final_st = client.get("/api/console/network/tunnel/status").json()
            if not final_st["running"] and not final_st["public_base_url"]:
                break
            time.sleep(0.05)
        assert final_st["running"] is False
        assert final_st["public_base_url"] == ""
        assert final_st["state"] == "error"


def test_puzzle3_media_mixed_engines_capabilities_healthz_diagnostics_and_redaction(
    tmp_path: Path,
) -> None:
    """回归：语音能力字段对齐、healthz 实时同步、体检不误报开源免密语音、单边混搭可用与错误脱敏。"""
    app, _cfg = _create_app_for_test(tmp_path)
    with TestClient(app) as client:
        csrf = _init_console(client)
        hdrs = {"X-BotBod-CSRF": csrf}

        # 1. 能力探测必须暴露 system_tts_available 与前端一致
        view0 = client.get("/api/console/media").json()
        assert "system_tts_available" in view0["capabilities"]
        assert isinstance(view0["capabilities"]["system_tts_available"], bool)

        # 2. 热切换到开源免密钥引擎（faster-whisper + edge-tts），healthz 与体检应准确反映
        upd_os = client.put(
            "/api/console/media",
            json={
                "stt_engine": "faster-whisper",
                "tts_engine": "edge-tts",
                "whisper_compute_type": "int8",
                "auto_tts_on_bot_reply": True,
            },
            headers=hdrs,
        )
        assert upd_os.status_code == 200, upd_os.text
        assert client.get("/healthz").json()["media_stub_enabled"] is False

        diag = client.post("/api/console/diagnostics/run", headers=hdrs).json()
        media_check = next(c for c in diag["checks"] if c["id"] == "media")
        assert media_check["action_tab"] == "voice"
        assert "API Key" not in media_check["summary"]

        # 3. 单边混搭：faster-whisper + deterministic-local 不应报 503 且可正常网页试听
        upd_mix = client.put(
            "/api/console/media",
            json={
                "stt_engine": "faster-whisper",
                "tts_engine": "deterministic-local",
            },
            headers=hdrs,
        )
        assert upd_mix.status_code == 200, upd_mix.text
        mix_tts = client.post(
            "/api/console/media/test-tts",
            json={"text": "混搭模式试听", "target": "browser"},
            headers=hdrs,
        )
        assert mix_tts.status_code == 200
        assert mix_tts.json()["ok"] is True
        assert mix_tts.json()["byte_length"] > 44

        # 4. 试听路径发生异常时必须脱敏，不得泄露 Bearer / sk- 密钥明文
        async def _boom(*_args, **_kwargs):
            raise RuntimeError("upstream 401 Bearer sk-proj-superSecretKey999999 failed")

        orig_synth = app.state.runtime.core.media.synthesize
        app.state.runtime.core.media.synthesize = _boom  # type: ignore[method-assign]
        try:
            err_res = client.post(
                "/api/console/media/test-tts",
                json={"text": "触发异常脱敏", "target": "browser"},
                headers=hdrs,
            )
            assert err_res.status_code == 200
            err_json = err_res.json()
            assert err_json["ok"] is False
            assert "sk-proj-superSecretKey999999" not in err_json["detail"]
        finally:
            app.state.runtime.core.media.synthesize = orig_synth  # type: ignore[method-assign]


def test_console_favicon_routes_zero_404_and_security_headers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证站点图标声明、极简容器显式 MIME 兜底与非 ASCII CSRF 拒收行为。"""
    import mimetypes

    # 模拟精简容器中缺少系统 mime.types 导致 mimetypes.guess_type 返回 (None, None)
    monkeypatch.setattr(mimetypes, "guess_type", lambda *_a, **_kw: (None, None))

    app, _cfg = _create_app_for_test(tmp_path)
    with TestClient(app) as client:
        root_resp = client.get("/")
        assert root_resp.status_code == 200
        assert "text/html" in (root_resp.headers.get("content-type") or "")
        assert "./favicon.svg" in root_resp.text

        for path in ("/favicon.svg", "/favicon.ico", "/console/favicon.svg"):
            resp = client.get(path)
            assert resp.status_code == 200, f"{path} 返回了 {resp.status_code}"
            assert resp.headers.get("content-type") == "image/svg+xml"
            assert resp.headers.get("x-content-type-options") == "nosniff"
            assert resp.headers.get("x-frame-options") == "DENY"
            assert "<svg" in resp.text

            blocked = client.get(path, headers={"cf-connecting-ip": "198.51.100.42"})
            assert blocked.status_code == 403

        # 同源安全回归：传入原始非 ASCII 字节 X-BotBod-CSRF 头必须返回 403 而非 500
        _init_console(client)
        bad_csrf_resp = client.put(
            "/api/console/media",
            json={"auto_tts_on_bot_reply": True},
            headers=[(b"x-botbod-csrf", b"\xe9\x9d\x9eASCII\xff")],
        )
        assert bad_csrf_resp.status_code == 403
        assert bad_csrf_resp.json()["code"] == "INVALID_CSRF_TOKEN"


def test_quick_tunnel_ignores_reserved_api_domain_and_records_real_error(tmp_path: Path) -> None:
    """回归测试：绝不将 cloudflared 报错行里的 api.trycloudflare.com 误识别为公网隧道地址。"""
    from botbod_hub.console.tunnel_manager import _extract_quick_tunnel_url

    assert (
        _extract_quick_tunnel_url(
            'failed to request quick Tunnel: Post "https://api.trycloudflare.com/tunnel": '
            "tls: failed to verify certificate: x509: certificate signed by unknown authority"
        )
        is None
    )
    assert _extract_quick_tunnel_url("INF requesting https://api.trycloudflare.com/tunnel") is None
    assert (
        _extract_quick_tunnel_url(
            "INF |  https://bright-forest-river-stone.trycloudflare.com  |"
        )
        == "https://bright-forest-river-stone.trycloudflare.com"
    )

    fail_script = tmp_path / "fake_cloudflared_fail.py"
    fail_script.write_text(
        "import sys\n"
        'sys.stderr.write(\'failed to request quick Tunnel: Post '
        '"https://api.trycloudflare.com/tunnel": x509: unknown authority\\n\')\n'
        "sys.stderr.flush()\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    mgr = PublicTunnelManager(
        local_target_url="http://127.0.0.1:8080",
        binary_finder=lambda: str(fail_script),
        spawn_fn=lambda _bin, *args, **kwargs: asyncio.create_subprocess_exec(
            sys.executable,
            str(fail_script),
            *args,
            **kwargs,
        ),
    )
    res = asyncio.run(mgr.start(mode="quick_tunnel", wait_timeout_s=3.0))
    assert res["public_base_url"] == ""
    assert res["state"] == "error"
    assert "api.trycloudflare.com" in res["last_error"] or "退出码 1" in res["last_error"]
