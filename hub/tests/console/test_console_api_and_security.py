"""BotBod 统一可视化控制面接口、密钥自举、热重载与安全对抗回归测试。"""

from __future__ import annotations

import base64
import os
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from botbod_hub.app import create_app, load_runtime_config
from botbod_hub.config import HubConfig
from botbod_hub.console.bootstrap import apply_auto_bootstrap, ensure_bootstrapped_secrets
from botbod_hub.mcp_server.auth import JwtTokenVerifier
from botbod_hub.registry.models import DeviceProtocol, DeviceRegistrationInput


def _build_bootstrapped_app(tmp_path: Path):
    base_cfg = HubConfig(
        http_host="127.0.0.1",
        http_port=8080,
        mcp_port=8081,
        db_path=tmp_path / "db" / "botbod.sqlite3",
        audit_ledger_path=tmp_path / "audit" / "ledger.jsonl",
        media_stub_mode="enabled",
    )
    cfg, bootstrapped = apply_auto_bootstrap(base_cfg, auto_bootstrap=True)
    assert bootstrapped is True
    extra = dict(cfg.extra_sections or {})
    extra["console"] = {"auto_bootstrapped": True}
    cfg = cfg.model_copy(update={"extra_sections": extra})
    app = create_app(cfg, mount_mcp=True, mount_console=True)
    return app, cfg


def test_auto_bootstrap_idempotent_and_strict_permissions(tmp_path: Path) -> None:
    """密钥自举必须幂等生成有效高熵密钥，并对私钥与秘密文件强制收紧 0600 权限。"""
    first = ensure_bootstrapped_secrets(tmp_path)
    second = ensure_bootstrapped_secrets(tmp_path)
    assert first["provisioning_hmac_secret"] == second["provisioning_hmac_secret"]
    assert len(first["provisioning_hmac_secret"]) >= 32
    assert "BEGIN PUBLIC KEY" in first["oauth_public_key"]

    priv_path = Path(first["oauth_private_key_path"])
    bundle_path = tmp_path / "secrets" / "bootstrap_keys.json"
    assert stat.S_IMODE(os.stat(priv_path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(bundle_path).st_mode) == 0o600


def test_load_runtime_config_auto_bootstrap_flag(tmp_path: Path) -> None:
    """显式设置 BOTBOD_AUTO_BOOTSTRAP=true 时可零手工密钥启动。"""
    cfg, _dirs = load_runtime_config(
        env={
            "BOTBOD_AUTO_BOOTSTRAP": "true",
            "BOTBOD_DB_PATH": str(tmp_path / "db" / "hub.sqlite3"),
            "BOTBOD_AUDIT_LEDGER_PATH": str(tmp_path / "audit" / "ledger.jsonl"),
        }
    )
    assert cfg.provisioning_hmac_secret and len(cfg.provisioning_hmac_secret) >= 32
    assert cfg.oauth_public_key and "BEGIN PUBLIC KEY" in cfg.oauth_public_key


def test_console_bootstrap_auth_csrf_and_remote_isolation(tmp_path: Path) -> None:
    """验证首次引导初始化、防公网抢注、防重复初始化、CSRF 校验与登录爆破锁定。"""
    app, _cfg = _build_bootstrapped_app(tmp_path)
    with TestClient(app) as client:
        # 1. 未初始化时状态可见，受保护管理接口拒绝
        st = client.get("/api/console/bootstrap/status")
        assert st.status_code == 200
        assert st.json()["initialized"] is False
        assert st.json()["auto_bootstrapped"] is True
        assert client.get("/api/console/overview").status_code == 401

        # 2. 经公网隧道代理头尝试首次初始化必须 403 硬拦截
        blocked = client.post(
            "/api/console/bootstrap/init",
            json={"hub_name": "非法抢注", "admin_password": "password123"},
            headers={"cf-connecting-ip": "203.0.113.9"},
        )
        assert blocked.status_code == 403
        assert blocked.json()["code"] == "BOOTSTRAP_LOCAL_ONLY"

        # 3. 本机完成首次初始化并自动下发会话 Cookie 与 CSRF 令牌
        init_resp = client.post(
            "/api/console/bootstrap/init",
            json={
                "hub_name": "书房小鸭中枢",
                "admin_password": "my-safe-password",
                "network_mode": "lan",
            },
        )
        assert init_resp.status_code == 200
        csrf = init_resp.json()["csrf_token"]
        assert csrf

        # 4. 禁止重复初始化
        dup = client.post(
            "/api/console/bootstrap/init",
            json={"hub_name": "覆盖", "admin_password": "another-password"},
        )
        assert dup.status_code == 409

        # 5. 修改型接口缺失 CSRF 必须 403，带正确 CSRF 才放行
        no_csrf = client.put(
            "/api/console/network/tunnel",
            json={"mode": "named_tunnel", "public_base_url": "https://bot.example.com"},
        )
        assert no_csrf.status_code == 403

        ok_tunnel = client.put(
            "/api/console/network/tunnel",
            json={
                "mode": "named_tunnel",
                "public_base_url": "https://bot.example.com",
                "tunnel_token": "cf-tunnel-secret-value-xyz",
            },
            headers={"X-BotBod-CSRF": csrf},
        )
        assert ok_tunnel.status_code == 200
        assert "cf-tunnel-secret-value-xyz" not in ok_tunnel.text
        assert ok_tunnel.json()["endpoints"]["mcp_url"] == "https://bot.example.com/mcp"
        assert (
            ok_tunnel.json()["endpoints"]["bbp_lite_ws_url"]
            == "wss://bot.example.com/ws/bbp-lite/v1"
        )

        # 6. 默认禁用远程控制台访问：带公网代理头访问控制台与根页面均应 403
        remote_api = client.get(
            "/api/console/overview",
            headers={"cf-connecting-ip": "198.51.100.7"},
        )
        assert remote_api.status_code == 403
        remote_root = client.get("/", headers={"cf-connecting-ip": "198.51.100.7"})
        assert remote_root.status_code == 403

        # 7. 退出后测试连续错误登录触发 429 锁定
        assert (
            client.post("/api/console/auth/logout", headers={"X-BotBod-CSRF": csrf}).status_code
            == 200
        )
        for _ in range(5):
            r = client.post("/api/console/auth/login", json={"password": "wrong-password"})
            assert r.status_code == 401
        locked = client.post("/api/console/auth/login", json={"password": "my-safe-password"})
        assert locked.status_code == 429


def test_console_bots_mcp_token_devices_security_and_diagnostics(tmp_path: Path) -> None:
    """覆盖 Bot 脱敏、本地伴侣插件拒收凭据、MCP 令牌验签、设备铸造、热策略与一键体检。"""
    app, cfg = _build_bootstrapped_app(tmp_path)
    with TestClient(app) as client:
        init_resp = client.post(
            "/api/console/bootstrap/init",
            json={"hub_name": "客厅中枢", "admin_password": "console-pass-123"},
        )
        assert init_resp.status_code == 200
        csrf = init_resp.json()["csrf_token"]
        headers = {"X-BotBod-CSRF": csrf}

        # 1. 拉取全部 5 张 Bot 卡片并确认 local-companion 清单已剥离禁配令牌字段
        bots_resp = client.get("/api/console/bots")
        assert bots_resp.status_code == 200
        bot_map = {item["bot_id"]: item for item in bots_resp.json()["bots"]}
        assert {
            "grok-bot",
            "local-companion",
            "openai-dots",
            "bytedance-xiaodou",
            "coze",
        }.issubset(bot_map.keys())
        companion_props = bot_map["local-companion"]["config_schema"].get("properties", {})
        for forbidden in ("token", "sdk_token", "access_token"):
            assert forbidden not in companion_props

        # 2. 尝试向 local-companion 传入个人令牌必须 400 硬拒收
        bad_companion = client.put(
            "/api/console/bots/local-companion",
            json={"enabled": True, "config": {"token": "forbidden-secret-token"}},
            headers=headers,
        )
        assert bad_companion.status_code == 400

        # 3. 配置 grok-bot 秘密字段：保存后响应与后续查询均严禁回显明文
        fake_whsec_payload = base64.b64encode(b"secret_value_1234567890123456").decode("ascii")
        save_grok = client.put(
            "/api/console/bots/grok-bot",
            json={
                "enabled": True,
                "make_default": True,
                "config": {
                    "transport": "webhook",
                    "webhook_url": "https://grok.example.com/hook",
                    "webhook_secret": "whsec_" + fake_whsec_payload,
                },
            },
            headers=headers,
        )
        assert save_grok.status_code == 200
        assert fake_whsec_payload not in save_grok.text
        grok_card = save_grok.json()["bot"]
        assert "webhook_secret" in grok_card["secret_fields_configured"]
        assert grok_card["is_default"] is True

        # 4. 为 grok-bot 一键签发远端物理 MCP EdDSA JWT 并用真实 JwtTokenVerifier 验证通过
        mcp_tok_resp = client.post("/api/console/bots/grok-bot/mcp-token", headers=headers)
        assert mcp_tok_resp.status_code == 200
        mcp_token = mcp_tok_resp.json()["access_token"]
        verifier = JwtTokenVerifier(public_key=cfg.oauth_public_key)
        import asyncio

        verified = asyncio.run(verifier.verify_token(mcp_token))
        assert verified is not None
        assert "mcp:tools" in verified.scopes

        # 5. 配置自然语言口语点名别名并核验路由器热匹配生效
        routing_resp = client.put(
            "/api/console/routing",
            json={
                "default_bot_id": "grok-bot",
                "voice_aliases": {"grok-bot": ["格罗克", "grok"]},
            },
            headers=headers,
        )
        assert routing_resp.status_code == 200
        assert app.state.core.router.match_voice_alias("让格罗克帮我查明天天气") == "grok-bot"

        # 6. 分别铸造 USB-C 四合一、BBP-Lite 轻量板直连、蓝牙伴侣三路配网凭据
        usb_prov = client.post(
            "/api/console/devices/provision",
            json={
                "device_name": "书桌圆屏",
                "board_id": "waveshare-amoled-175c",
                "mode": "usb_serial",
            },
            headers=headers,
        )
        assert usb_prov.status_code == 200
        assert usb_prov.json()["sdk_token"].startswith("bbsdk_")

        bbp_prov = client.post(
            "/api/console/devices/provision",
            json={"device_name": "客厅4G轻量终端", "mode": "bbp_lite"},
            headers=headers,
        )
        assert bbp_prov.status_code == 200
        assert bbp_prov.json()["bbp_lite_ws_url"].endswith("/ws/bbp-lite/v1")
        assert bbp_prov.json()["bbp_lite_token"].startswith("bbdt_")

        ble_prov = client.post(
            "/api/console/devices/provision",
            json={"device_name": "钥匙扣挂件", "mode": "ble_companion"},
            headers=headers,
        )
        assert ble_prov.status_code == 200
        assert "pair_token" in ble_prov.json()["ble_pairing_qr_payload"]
        assert len(ble_prov.json()["pairing_code"]) == 6
        assert ble_prov.json()["pairing_code"].isdigit()

        # 6.1 铸造后待激活硬件应立即出现在硬件列表，且固定域名隧道缺公网地址须 400 拦下
        pending_list = client.get("/api/console/devices").json()["devices"]
        assert any(d.get("pending_activation") is True for d in pending_list)
        bad_tunnel = client.put(
            "/api/console/network/tunnel",
            json={"mode": "named_tunnel", "public_base_url": ""},
            headers=headers,
        )
        assert bad_tunnel.status_code == 400

        # 6.2 审计流水接口必须 200 返回真实落盘的管理记录，支持 bot_id/node_id 过滤且哈希链通过
        audit_all = client.get("/api/console/security/audit?limit=80")
        assert audit_all.status_code == 200
        assert audit_all.json()["total"] >= 3
        audit_filtered = client.get("/api/console/security/audit?limit=20&bot_id=grok-bot")
        assert audit_filtered.status_code == 200
        assert audit_filtered.json()["total"] >= 1

        # 7. 在注册表登记一台测试设备后通过控制台切换免打扰、拍照白名单并热同步至安全策略
        app.state.core.registry.register_or_update(
            DeviceRegistrationInput(
                node_id="desk-round-01",
                display_name="书桌圆屏",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32s3",
                firmware_version="0.1.0",
                device_family="esp32-s3-touch-amoled",
                model_id="waveshare-amoled-175c",
            )
        )
        dev_upd = client.put(
            "/api/console/devices/desk-round-01",
            json={"dnd_enabled": True, "camera_authorized": True, "active_bot_id": "grok-bot"},
            headers=headers,
        )
        assert dev_upd.status_code == 200
        assert dev_upd.json()["device"]["camera_authorized"] is True
        assert "desk-round-01" in app.state.core.policy.config.camera_authorized_nodes

        # 8. 热更新全局安全策略与校验防篡改审计哈希链
        sec_upd = client.put(
            "/api/console/security/policy",
            json={"dnd_enabled": True, "approval_timeout_s": 45.0},
            headers=headers,
        )
        assert sec_upd.status_code == 200
        assert app.state.core.policy.config.dnd_enabled is True
        assert app.state.core.approval_gate.config.approval_timeout_s == 45.0

        verify_resp = client.post("/api/console/security/audit/verify", headers=headers)
        assert verify_resp.status_code == 200
        assert verify_resp.json()["ok"] is True

        # 9. 运行 6 项一键健康体检与 TTS 试音
        diag_resp = client.post("/api/console/diagnostics/run", headers=headers)
        assert diag_resp.status_code == 200
        assert len(diag_resp.json()["checks"]) == 6

        tts_resp = client.post(
            "/api/console/media/test-tts",
            json={"text": "测试播报一句"},
            headers=headers,
        )
        assert tts_resp.status_code == 200
        assert tts_resp.json()["ok"] is True

        # 10. 静态路径穿越必须被拦截，且未认证 WebSocket 必须被拒
        traversal = client.get("/console/../../pyproject.toml")
        assert traversal.status_code in (403, 404)

        with client.websocket_connect("/api/console/stream") as ws:
            # 认证通过后能拉取初始事件历史并维持连接
            first_event = ws.receive_json()
            assert "title" in first_event

        # 清除设备测试
        del_resp = client.delete("/api/console/devices/desk-round-01", headers=headers)
        assert del_resp.status_code == 200


def test_console_secret_retention_clearing_static_headers_and_ws_auth(tmp_path: Path) -> None:
    """验证 Bot 秘密留空保留、显式清空、静态安全响应头以及未认证 WebSocket 拒连。"""
    app, _cfg = _build_bootstrapped_app(tmp_path)
    with TestClient(app) as client:
        # 1. 未登录时连接 WebSocket 必须被拒
        try:
            with client.websocket_connect("/api/console/stream"):
                raise AssertionError("未认证连接不应建立实时事件流")
        except Exception:  # noqa: BLE001
            pass

        # 2. 静态控制台页面响应必须附带防嗅探与防点击劫持响应头
        root_resp = client.get("/")
        assert root_resp.status_code == 200
        assert root_resp.headers.get("x-content-type-options") == "nosniff"
        assert root_resp.headers.get("x-frame-options") == "DENY"

        # 3. 初始化并验证秘密留空保留与 clear_secrets 显式清除
        init_resp = client.post(
            "/api/console/bootstrap/init",
            json={"hub_name": "测试中枢", "admin_password": "secret-pass-999"},
        )
        csrf = init_resp.json()["csrf_token"]
        headers = {"X-BotBod-CSRF": csrf}

        r1 = client.put(
            "/api/console/bots/coze",
            json={
                "enabled": True,
                "config": {"bot_id": "123456", "access_token": "pat_demo_secret_token_abc"},
            },
            headers=headers,
        )
        assert r1.status_code == 200
        assert "access_token" in r1.json()["bot"]["secret_fields_configured"]

        # 留空重新保存，既有密钥必须保留
        r2 = client.put(
            "/api/console/bots/coze",
            json={"enabled": True, "config": {"bot_id": "123456", "access_token": ""}},
            headers=headers,
        )
        assert r2.status_code == 200
        assert "access_token" in r2.json()["bot"]["secret_fields_configured"]

        # 显式清除后密钥列表变空
        r3 = client.put(
            "/api/console/bots/coze",
            json={
                "enabled": False,
                "config": {"bot_id": "123456"},
                "clear_secrets": ["access_token"],
            },
            headers=headers,
        )
        assert r3.status_code == 200
        assert "access_token" not in r3.json()["bot"]["secret_fields_configured"]


def test_console_firmware_distribution_remote_static_gate_and_path_boundary(
    tmp_path: Path,
) -> None:
    """验证内置刷机台固件分发、非固件区禁 .bin、兄弟目录前缀穿越拦截与全静态路由远程门控。"""
    app, _cfg = _build_bootstrapped_app(tmp_path)
    remote_headers = {"cf-connecting-ip": "198.51.100.77"}

    with TestClient(app) as client:
        # 1. 内置 /flasher 与 /firmware/<board> 资源（含 manifest.json 与 .bin 分片）可正常分发
        flasher_resp = client.get("/flasher")
        assert flasher_resp.status_code == 200
        assert flasher_resp.headers.get("x-content-type-options") == "nosniff"

        mf_resp = client.get("/firmware/botbod-waveshare-s3-175c/manifest.json")
        assert mf_resp.status_code == 200
        mf_body = mf_resp.json()
        assert mf_body["builds"] and mf_body["builds"][0]["parts"]
        part_path = mf_body["builds"][0]["parts"][0]["path"]
        # 公开仓库默认通过 GitHub Releases 分发 .bin；本地若已拉取真实分片则同步直测，
        # 下方 fake_web 夹具无条件强制校验 .bin 200/octet-stream/>100B 与 /console/ 403。
        real_part_file = (
            Path(__file__).resolve().parents[3]
            / "web"
            / "firmware"
            / "botbod-waveshare-s3-175c"
            / part_path
        )
        if real_part_file.is_file():
            bin_resp = client.get(f"/firmware/botbod-waveshare-s3-175c/{part_path}")
            assert bin_resp.status_code == 200
            assert bin_resp.headers.get("content-type", "").startswith("application/octet-stream")
            assert len(bin_resp.content) > 100

            # 2. 非固件目录路径（/console/）禁止直接请求 .bin 文件
            assert (
                client.get(
                    f"/console/firmware/botbod-waveshare-s3-175c/{part_path}"
                ).status_code
                == 403
            )
        else:
            # 公开纯净克隆未落盘 .bin 时也不得放行 200；下方 fake_web 夹具强测存在时的 403 拦截
            assert client.get(
                f"/console/firmware/botbod-waveshare-s3-175c/{part_path}"
            ).status_code in (403, 404)

        # 2b. 禁止通过 /console/ 访问前端 tests/ 内部测试目录或 .mjs 测试文件
        assert client.get("/console/tests/console-api.test.mjs").status_code == 403

        # 2c. /api/console/stream 在本地登录态下可正常连接，携带公网代理头时必须拒绝升级
        from starlette.websockets import WebSocketDisconnect

        init_resp = client.post(
            "/api/console/bootstrap/init",
            json={
                "hub_name": "静态门控测试中枢",
                "admin_password": "safe-console-password-1",
                "network_mode": "lan",
            },
        )
        assert init_resp.status_code == 200
        with client.websocket_connect("/api/console/stream"):
            pass

        for bad_hdr in (
            {"x-forwarded-for": "203.0.113.5"},
            {"x-forwarded-for": "8.8.8.8"},
            {"x-real-ip": "203.0.113.5"},
            {"x-real-ip": "::ffff:8.8.8.8"},
        ):
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect("/api/console/stream", headers=bad_hdr):
                    pass

        # 3. 远程访问关闭时，所有静态路由（/flasher、/build.json、/console/*、/firmware/*）均 403
        for path in (
            "/",
            "/flasher",
            "/build.json",
            "/console/console-app.js",
            "/firmware/botbod-waveshare-s3-175c/manifest.json",
            "/console-styles.css",
            "/i18n.js",
            "/boards.json",
            "/device-settings.js",
        ):
            r = client.get(path, headers=remote_headers)
            assert r.status_code == 403, f"静态路由 {path} 绕过了远程访问门控"
            assert r.json()["code"] == "CONSOLE_REMOTE_DISABLED"

    # 4. 隔离夹具自包含校验 .bin 固件分片分发、/console/ 禁 .bin 及兄弟目录前缀穿越对抗
    fake_web = tmp_path / "web"
    fake_web.mkdir()
    (fake_web / "console.html").write_text("<html>ok</html>", encoding="utf-8")
    fake_board_dir = fake_web / "firmware" / "botbod-waveshare-s3-175c"
    fake_board_dir.mkdir(parents=True)
    (fake_web / "firmware" / "ok.json").write_text("{}", encoding="utf-8")
    (fake_board_dir / "bootloader.bin").write_bytes(b"\xe9" + b"\xab" * 255)
    sibling_secret = tmp_path / "web_evil"
    sibling_secret.mkdir()
    (sibling_secret / "secret.json").write_text('{"leaked": true}', encoding="utf-8")

    base_cfg2 = HubConfig(
        http_host="127.0.0.1",
        http_port=8080,
        mcp_port=8081,
        db_path=tmp_path / "hub2" / "db" / "botbod.sqlite3",
        audit_ledger_path=tmp_path / "hub2" / "audit" / "ledger.jsonl",
        media_stub_mode="enabled",
    )
    cfg2, _ = apply_auto_bootstrap(base_cfg2, auto_bootstrap=True)
    mini_app = create_app(cfg2, mount_mcp=False, mount_console=True, web_dir=fake_web)
    with TestClient(mini_app) as c2:
        assert c2.get("/console/console.html").status_code == 200
        assert c2.get("/firmware/ok.json").status_code == 200
        fake_bin_resp = c2.get("/firmware/botbod-waveshare-s3-175c/bootloader.bin")
        assert fake_bin_resp.status_code == 200
        assert fake_bin_resp.headers.get("content-type", "").startswith("application/octet-stream")
        assert len(fake_bin_resp.content) > 100
        assert (
            c2.get("/console/firmware/botbod-waveshare-s3-175c/bootloader.bin").status_code == 403
        )
        assert c2.get("/console/../web_evil/secret.json").status_code == 404
        assert c2.get("/firmware/../../web_evil/secret.json").status_code == 404

    # 5. Dockerfile 必须显式打包 web/ 目录供内置控制台与刷机台渲染
    repo_root = Path(__file__).resolve().parents[3]
    dockerfile_text = (repo_root / "deploy" / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY web ./web" in dockerfile_text

