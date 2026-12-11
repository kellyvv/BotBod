"""BotBod 中枢稳定性回归测试：权威设备路由绑定、空壳旧插件卸载与冷启动隧道状态。"""

from __future__ import annotations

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
from botbod_hub.registry.models import DeviceProtocol, DeviceRegistrationInput

REPO_ROOT = Path(__file__).resolve().parents[3]
ADAPTERS_DIR = REPO_ROOT / "adapters"


def _build_app(tmp_path: Path):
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
            "hub_name": "稳定性验收中枢",
            "admin_password": "StrongPassword2026!",
            "network_mode": "lan",
        },
    )
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrf_token"])


def _write_fake_named_cloudflared(tmp_path: Path, dump_path: Path) -> Path:
    script = tmp_path / "fake_named_cf.py"
    script.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, sys, time\n"
        f"open({str(dump_path)!r}, 'w', encoding='utf-8').write(\n"
        "    'ARGV=' + ' '.join(sys.argv[1:]) + '\\n'\n"
        "    + 'ENV_TOKEN=' + os.environ.get('TUNNEL_TOKEN', '') + '\\n'\n"
        ")\n"
        "sys.stderr.write('INF Registered tunnel connection connIndex=0\\n')\n"
        "sys.stderr.flush()\n"
        "stop = False\n"
        "def _h(_s, _f):\n"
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


@pytest.mark.asyncio
async def test_authoritative_binding_blocks_stale_device_nvs_and_unloads_unused_legacy_plugins(
    tmp_path: Path,
) -> None:
    """验证冷重启自动卸载未启用空壳旧插件，且设备旧 NVS manifest 绝不覆写控制台权威绑定。"""
    app1, _cfg1 = _build_app(tmp_path)
    with TestClient(app1) as c1:
        csrf = _init_console(c1)
        hdrs = {"X-BotBod-CSRF": csrf}

        # 1. 控制台仅启用 openai-dots-mcp（设为默认）以及一个用于交叉测试的 grok-bot
        create_dots = c1.post(
            "/api/console/bots",
            json={
                "bot_id": "openai-dots-mcp",
                "recipe_id": "openai-dots-mcp",
                "display_name": "OpenAI Dots (MCP)",
                "enabled": True,
                "make_default": True,
                "config": {"client_kind": "openai_dots"},
            },
            headers=hdrs,
        )
        assert create_dots.status_code == 201, create_dots.text

        # 注册设备并经控制台权威绑定到 openai-dots-mcp
        app1.state.core.registry.register_or_update(
            DeviceRegistrationInput(
                node_id="waveshare-nvs-01",
                display_name="微雪桌面圆屏",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32s3",
                device_family="desktop_companion",
                model_id="waveshare-s3-175c",
                firmware_version="0.2.0",
                active_bot_id="openai-dots",
            )
        )
        upd = c1.put(
            "/api/console/devices/waveshare-nvs-01",
            json={"active_bot_id": "openai-dots-mcp"},
            headers=hdrs,
        )
        assert upd.status_code == 200, upd.text
        assert upd.json()["device"]["active_bot_id"] == "openai-dots-mcp"

    # 2. 冷重启：构造全新中枢实例并执行完整 lifespan（含插件发现与状态恢复）
    app2, _cfg2 = _build_app(tmp_path)
    async with app2.router.lifespan_context(app2):
        core2 = app2.state.core
        loaded_ids = set(core2.router.loaded_plugins.keys())
        assert "openai-dots-mcp" in loaded_ids
        # 未在控制台启用且未通过环境变量配置的旧内置空壳插件必须自动卸载
        for legacy_id in (
            "openai-dots",
            "bytedance-xiaodou",
            "coze",
            "generic-webhook",
            "im-socket",
            "grok-bot",
        ):
            assert legacy_id not in loaded_ids, f"未启用旧插件 {legacy_id} 应被冷重启卸载"

        assert core2.router.get_authoritative_node_binding("waveshare-nvs-01") == "openai-dots-mcp"
        assert core2.router.get_active_bot("waveshare-nvs-01") == "openai-dots-mcp"
        assert core2.memory.get_active_bot("waveshare-nvs-01") == "openai-dots-mcp"
        assert core2.registry.get_device("waveshare-nvs-01").active_bot_id == "openai-dots-mcp"

        # 3. 模拟硬件重连携带旧 NVS 缓存 active_bot_id="openai-dots"：绝不可覆写控制台绑定
        rec1 = await core2.register_device(
            DeviceRegistrationInput(
                node_id="waveshare-nvs-01",
                display_name="微雪桌面圆屏",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32s3",
                device_family="desktop_companion",
                model_id="waveshare-s3-175c",
                firmware_version="0.2.0",
                active_bot_id="openai-dots",
            )
        )
        assert rec1.active_bot_id == "openai-dots-mcp"
        assert core2.registry.get_device("waveshare-nvs-01").active_bot_id == "openai-dots-mcp"
        assert core2.router.get_active_bot("waveshare-nvs-01") == "openai-dots-mcp"
        assert core2.router.list_bots("waveshare-nvs-01").active_bot_id == "openai-dots-mcp"

        # 4. 即便此时额外启用并加载了另一个合法 Bot（claude-channel），
        #    设备重连 manifest 携带该已加载 Bot 仍绝不能反向覆写控制台权威绑定！
        orch2 = app2.state.console_handle.orchestrator
        await orch2.create_custom_bot(
            bot_id="claude-channel",
            recipe_id="claude-channel",
            display_name="Claude 信道",
            enabled=True,
            raw_config={},
        )
        assert "claude-channel" in core2.router.loaded_plugins

        rec2 = await core2.register_device(
            DeviceRegistrationInput(
                node_id="waveshare-nvs-01",
                display_name="微雪桌面圆屏",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32s3",
                device_family="desktop_companion",
                model_id="waveshare-s3-175c",
                firmware_version="0.2.0",
                active_bot_id="claude-channel",
            )
        )
        assert rec2.active_bot_id == "openai-dots-mcp"
        assert core2.registry.get_device("waveshare-nvs-01").active_bot_id == "openai-dots-mcp"
        assert core2.router.get_active_bot("waveshare-nvs-01") == "openai-dots-mcp"
        assert core2.memory.get_active_bot("waveshare-nvs-01") == "openai-dots-mcp"


@pytest.mark.asyncio
async def test_restore_keeps_env_configured_builtin_bot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证通过环境变量显式配置的内置插件在冷重启清理时会被完整保留。"""
    app1, _ = _build_app(tmp_path)
    with TestClient(app1) as c1:
        csrf = _init_console(c1)
        r = c1.post(
            "/api/console/bots",
            json={
                "bot_id": "openai-dots-mcp",
                "recipe_id": "openai-dots-mcp",
                "display_name": "OpenAI Dots (MCP)",
                "enabled": True,
                "make_default": True,
                "config": {},
            },
            headers={"X-BotBod-CSRF": csrf},
        )
        assert r.status_code == 201

    monkeypatch.setenv("BOTBOD_GROK_WEBHOOK_URL", "https://grok.env.example/hook")
    app2, _ = _build_app(tmp_path)
    async with app2.router.lifespan_context(app2):
        loaded = set(app2.state.core.router.loaded_plugins.keys())
        assert "openai-dots-mcp" in loaded
        assert "grok-bot" in loaded
        assert "openai-dots" not in loaded


@pytest.mark.asyncio
async def test_cold_restart_clears_stale_trycloudflare_and_autostarts_named_tunnel(
    tmp_path: Path,
) -> None:
    """验证冷启动时：遗留失效临时域名清晰报告未运行；配置了令牌的固定隧道自动尝试拉起。"""
    # 场景 A：上次异常退出遗留 *.trycloudflare.com 临时地址
    dir_a = tmp_path / "stale_quick"
    app_a1, _ = _build_app(dir_a)
    with TestClient(app_a1) as c_a1:
        _init_console(c_a1)
        app_a1.state.console_handle.store.update_network(
            mode="quick_tunnel",
            public_base_url="https://stale-ghost-demo.trycloudflare.com",
        )

    app_a2, _ = _build_app(dir_a)
    async with app_a2.router.lifespan_context(app_a2):
        orch_a2 = app_a2.state.console_handle.orchestrator
        st = orch_a2.get_tunnel_status()
        assert st["running"] is False
        assert st["public_base_url"] == ""
        assert st["state"] == "stopped"
        assert "未运行" in st["last_error"] or "失效" in st["last_error"]
        assert "trycloudflare.com" not in st["mcp_url"]

        diag = await orch_a2.run_diagnostics()
        net_check = next(item for item in diag["checks"] if item["id"] == "network")
        assert net_check["status"] != "pass"

    # 场景 B：持久化 named_tunnel + tunnel_token 冷启动时自动尝试拉起固定隧道
    dir_b = tmp_path / "named_auto"
    app_b1, _ = _build_app(dir_b)
    with TestClient(app_b1) as c_b1:
        csrf = _init_console(c_b1)
        put_res = c_b1.put(
            "/api/console/network/tunnel",
            json={
                "mode": "named_tunnel",
                "public_base_url": "https://hub.fixed-demo.example",
                "tunnel_token": "cf-auto-start-secret-token-99",
            },
            headers={"X-BotBod-CSRF": csrf},
        )
        assert put_res.status_code == 200

    env_dump = tmp_path / "named_auto_cf_dump.txt"
    fake_cf = _write_fake_named_cloudflared(tmp_path, env_dump)

    app_b2, _ = _build_app(dir_b)
    c_handle_b2 = app_b2.state.console_handle
    fake_mgr = PublicTunnelManager(
        local_target_url="http://127.0.0.1:8080",
        binary_finder=lambda: str(fake_cf),
        on_public_url=c_handle_b2.orchestrator._on_tunnel_public_url,
    )
    c_handle_b2.orchestrator._tunnel = fake_mgr
    c_handle_b2.tunnel = fake_mgr

    async with app_b2.router.lifespan_context(app_b2):
        st_b2 = c_handle_b2.orchestrator.get_tunnel_status()
        assert st_b2["running"] is True
        assert st_b2["state"] == "running"
        assert st_b2["mode"] == "named_tunnel"
        assert st_b2["public_base_url"] == "https://hub.fixed-demo.example"
        dumped = env_dump.read_text(encoding="utf-8")
        assert "ENV_TOKEN=cf-auto-start-secret-token-99" in dumped
        assert "cf-auto-start-secret-token-99" not in dumped.splitlines()[0]
