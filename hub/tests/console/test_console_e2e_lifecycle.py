"""BotBod 端到端全链路活体测试：一键初始化、冷重启、真 MCP、真配网与 BBP-Lite 握手。"""

from __future__ import annotations

import base64
import subprocess
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from botbod_hub.app import create_app, load_runtime_config
from botbod_hub.core.models import (
    AdapterCapabilities,
    AdapterManifest,
    AdapterMaturity,
    DispatchAck,
    HealthStatus,
    TurnModality,
    TurnRequest,
)
from botbod_hub.registry.models import DeviceProtocol, DeviceRegistrationInput


def _parse_env_file(path: Path) -> dict[str, str]:
    env_map: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env_map[k.strip()] = v.strip().strip('"').strip("'")
    return env_map


class _RecordingAdapter:
    """记录实际路由命中情况的最小内存适配器桩。"""

    def __init__(self, bot_id: str) -> None:
        self.bot_id = bot_id
        self.received_texts: list[str] = []

    async def dispatch_turn(self, turn_ctx: Any) -> DispatchAck:
        self.received_texts.append(str(turn_ctx.text or ""))
        return DispatchAck(
            task_id=f"task-{self.bot_id}-1",
            accepted=True,
            status="queued",
            accepted_at_ms=int(time.time() * 1000),
        )

    async def cancel_task(self, task_id: str) -> Any:
        return {"cancelled": True, "task_id": task_id}

    async def submit_approval(self, approval_result: Any) -> None:
        del approval_result

    async def subscribe_events(self, cb: Any) -> None:
        del cb

    async def open_voice_stream(self, session: Any) -> Any:
        del session
        return None

    async def health_check(self) -> HealthStatus:
        return HealthStatus(bot_id=self.bot_id, healthy=True, detail="ok")

    async def close(self) -> None:
        return None


def test_e2e_quickstart_to_mcp_device_mint_bbp_lite_alias_and_cold_restart(
    tmp_path: Path,
) -> None:
    """从 quickstart.sh 初始化到冷重启恢复、真 /mcp、真 bbsdk_ 换令牌与 BBP-Lite 握手的闭环。"""
    repo_root = Path(__file__).resolve().parents[3]
    quickstart = repo_root / "deploy" / "quickstart.sh"
    data_dir = tmp_path / "user-home-botbod"

    # 1. 真实运行 quickstart.sh --init-only 初始化用户数据目录与高熵密钥
    proc = subprocess.run(
        ["bash", str(quickstart), "--init-only", "--data-dir", str(data_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"quickstart --init-only 失败: {proc.stderr}\n{proc.stdout}"
    env_path = data_dir / "botbod.env"
    assert env_path.is_file()
    env_vars = _parse_env_file(env_path)
    env_vars["BOTBOD_MEDIA_STUB_MODE"] = "enabled"

    # 2. 用 quickstart.sh 产出的真实环境拉起第 1 个中枢实例
    cfg1, dirs1 = load_runtime_config(env=env_vars)
    app1 = create_app(cfg1, plugin_dirs=dirs1, mount_mcp=True, mount_console=True)
    with TestClient(app1) as c1:
        # 2.1 首次 3 步向导：初始化管理员口令、配置隧道、语音试音必须拿到真 WAV 音频
        init_r = c1.post(
            "/api/console/bootstrap/init",
            json={"hub_name": "端到端审核中枢", "admin_password": "e2e-strong-password"},
        )
        assert init_r.status_code == 200
        csrf1 = init_r.json()["csrf_token"]
        h1 = {"X-BotBod-CSRF": csrf1}

        tts_r = c1.post(
            "/api/console/media/test-tts",
            json={"text": "你好，这是一句真实端到端试音"},
            headers=h1,
        )
        assert tts_r.status_code == 200
        tts_body = tts_r.json()
        assert tts_body["ok"] is True
        assert tts_body["byte_length"] > 44
        raw_wav = base64.b64decode(tts_body["audio_base64"])
        assert raw_wav[:4] == b"RIFF"

        # 2.2 配置 Grok Bot、语音点名别名与全局安全主权策略
        save_grok = c1.put(
            "/api/console/bots/grok-bot",
            json={
                "enabled": True,
                "make_default": True,
                "config": {
                    "transport": "webhook",
                    "webhook_url": "https://grok.example.com/hook",
                    "webhook_secret": "whsec_"
                    + base64.b64encode(b"secret_value_1234567890123456").decode("ascii"),
                },
            },
            headers=h1,
        )
        assert save_grok.status_code == 200

        route_r = c1.put(
            "/api/console/routing",
            json={
                "default_bot_id": "grok-bot",
                "voice_aliases": {
                    "grok-bot": ["格罗克", "grok"],
                    "coze": ["扣子", "问扣子"],
                },
            },
            headers=h1,
        )
        assert route_r.status_code == 200

        sec_r = c1.put(
            "/api/console/security/policy",
            json={
                "dnd_enabled": True,
                "approval_timeout_s": 42.0,
                "camera_authorized_nodes": ["desk-cam-01"],
            },
            headers=h1,
        )
        assert sec_r.status_code == 200

        # 2.3 一键签发 MCP EdDSA JWT 并直接调用真实 HTTP POST /mcp（initialize）验证放行
        mcp_tok_r = c1.post("/api/console/bots/grok-bot/mcp-token", headers=h1)
        assert mcp_tok_r.status_code == 200
        mcp_jwt = mcp_tok_r.json()["access_token"]

        mcp_unauth = c1.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            headers={"Accept": "application/json, text/event-stream"},
        )
        assert mcp_unauth.status_code == 401

        mcp_auth = c1.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "grok-bot-e2e", "version": "1.0"},
                },
            },
            headers={
                "Authorization": f"Bearer {mcp_jwt}",
                "Accept": "application/json, text/event-stream",
            },
        )
        assert mcp_auth.status_code == 200, (
            f"/mcp 真鉴权失败: {mcp_auth.status_code} {mcp_auth.text}"
        )

        # 2.4 控制台铸造 USB-C 设备配网 bbsdk_ -> 模拟真固件调用 /device_token/mint -> /device/bots
        usb_prov = c1.post(
            "/api/console/devices/provision",
            json={
                "device_name": "书桌圆屏",
                "board_id": "waveshare-amoled-175c",
                "default_bot_id": "grok-bot",
                "mode": "usb_serial",
            },
            headers=h1,
        )
        assert usb_prov.status_code == 200
        usb_device_id = usb_prov.json()["device_id"]
        usb_sdk_token = usb_prov.json()["sdk_token"]
        assert usb_sdk_token.startswith("bbsdk_")

        # 冒充他人 device_id 必须 401/403 拦截
        spoof_mint = c1.post(
            "/device_token/mint",
            json={"device_id": "other-evil-device"},
            headers={"Authorization": f"Bearer {usb_sdk_token}"},
        )
        assert spoof_mint.status_code in (401, 403)

        # 正确 device_id 换取 bbdt_ / bbrt_ 并拉取 /device/bots 智能体清单
        real_mint = c1.post(
            "/device_token/mint",
            json={"device_id": usb_device_id},
            headers={"Authorization": f"Bearer {usb_sdk_token}"},
        )
        assert real_mint.status_code == 200, real_mint.text
        bbdt_token = real_mint.json()["access_token"]
        assert bbdt_token.startswith("bbdt_")

        bots_r = c1.get("/device/bots", headers={"Authorization": f"Bearer {bbdt_token}"})
        assert bots_r.status_code == 200
        bots_payload = bots_r.json()
        assert bots_payload["active_bot_id"] == "grok-bot"
        assert bots_payload["ws_path"] == "/ws/bbp-lite/v1"
        assert len(bots_payload["bots"]) >= 1

        # 2.5 控制台铸造 BBP-Lite 轻量板三件套（显式设备编号）并真连 /ws/bbp-lite/v1 完成注册握手
        bbp_dev_id = "bb-4g-cat1-01"
        bbp_prov = c1.post(
            "/api/console/devices/provision",
            json={
                "device_name": "客厅4G轻量板",
                "device_id": bbp_dev_id,
                "default_bot_id": "grok-bot",
                "mode": "bbp_lite",
            },
            headers=h1,
        )
        assert bbp_prov.status_code == 200
        assert bbp_prov.json()["device_id"] == bbp_dev_id
        bbp_token = bbp_prov.json()["bbp_lite_token"]

        with c1.websocket_connect(
            "/ws/bbp-lite/v1",
            headers={
                "Authorization": f"Bearer {bbp_token}",
                "Device-Id": bbp_dev_id,
            },
        ) as bbp_ws:
            now_ms = int(time.time() * 1000)
            bbp_ws.send_json(
                {
                    "version": "1.0",
                    "type": "device.manifest",
                    "id": "msg-manifest-1",
                    "ts": now_ms,
                    "seq": 1,
                    "payload": {
                        "node_id": bbp_dev_id,
                        "model_id": "esp32-4g-cat1",
                        "display_name": "客厅4G轻量板",
                        "firmware_version": "1.0.0",
                        "audio": {
                            "codecs": ["pcm16le"],
                            "sample_rates": [16000],
                            "frame_ms": 20,
                        },
                        "capabilities": {
                            "buttons": True,
                            "sensors": False,
                            "camera": False,
                            "offline_queue": False,
                        },
                    },
                }
            )
            bbp_ws.send_json(
                {
                    "version": "1.0",
                    "type": "bot.switch",
                    "id": "msg-switch-2",
                    "ts": now_ms + 1,
                    "seq": 2,
                    "payload": {"direction": "request", "target_bot_id": "grok-bot"},
                }
            )
            first_msg = bbp_ws.receive_json()
            assert first_msg.get("type") in ("ui.state", "bot.switch"), first_msg
            reg_dev = app1.state.core.registry.get_device(bbp_dev_id)
            assert reg_dev is not None
            assert reg_dev.protocol == DeviceProtocol.BBP_LITE

        # 2.6 验证语音口语点名别名在 HubCore.submit_turn 真实对话流中生效
        rec_grok = _RecordingAdapter("grok-bot")
        rec_coze = _RecordingAdapter("coze")
        app1.state.core.router.register_adapter(
            "grok-bot",
            rec_grok,
            manifest=AdapterManifest(
                id="grok-bot",
                display_name="Grok",
                version="0.1.0",
                maturity=AdapterMaturity.NATIVE,
                compatible_hub=">=0.1.0,<0.2.0",
                capabilities=AdapterCapabilities(
                    async_task=True,
                    realtime_voice=False,
                    outbound_mcp=True,
                    approval_native=True,
                ),
            ),
            overwrite=True,
            make_default=True,
        )
        app1.state.core.router.register_adapter(
            "coze",
            rec_coze,
            manifest=AdapterManifest(
                id="coze",
                display_name="Coze",
                version="0.1.0",
                maturity=AdapterMaturity.NATIVE,
                compatible_hub=">=0.1.0,<0.2.0",
                capabilities=AdapterCapabilities(
                    async_task=True,
                    realtime_voice=False,
                    outbound_mcp=True,
                    approval_native=True,
                ),
            ),
            overwrite=True,
        )
        app1.state.core.registry.register_or_update(
            DeviceRegistrationInput(
                node_id=usb_device_id,
                display_name="书桌圆屏",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32s3",
                firmware_version="0.1.0",
                device_family="esp32-s3",
                model_id="waveshare-amoled-175c",
            )
        )
        import asyncio

        ack = asyncio.run(
            app1.state.core.submit_turn(
                TurnRequest(
                    turn_id="turn-alias-001",
                    node_id=usb_device_id,
                    modality=TurnModality.TEXT,
                    text="让扣子帮我总结今天日程",
                )
            )
        )
        assert ack.accepted is True
        assert ack.bot_id == "coze"
        assert rec_coze.received_texts == ["让扣子帮我总结今天日程"]
        assert rec_grok.received_texts == []

    # 3. 模拟中枢彻底冷重启：使用相同持久化数据目录启动全新第 2 个实例
    cfg2, dirs2 = load_runtime_config(env=env_vars)
    app2 = create_app(cfg2, plugin_dirs=dirs2, mount_mcp=True, mount_console=True)
    with TestClient(app2) as c2:
        # 3.1 重启后无需重新初始化，原密码直接登录成功
        st2 = c2.get("/api/console/bootstrap/status").json()
        assert st2["initialized"] is True
        assert st2["hub_name"] == "端到端审核中枢"

        login_r = c2.post("/api/console/auth/login", json={"password": "e2e-strong-password"})
        assert login_r.status_code == 200
        csrf2 = login_r.json()["csrf_token"]
        h2 = {"X-BotBod-CSRF": csrf2}

        # 3.2 验证运行期安全策略（免打扰/拍照白名单/审批超时）与 Bot 配置/密钥/别名全部无损恢复
        assert app2.state.core.policy.config.dnd_enabled is True
        assert app2.state.core.approval_gate.config.approval_timeout_s == 42.0
        assert "desk-cam-01" in app2.state.core.policy.config.camera_authorized_nodes
        assert app2.state.core.router.default_bot_id == "grok-bot"
        assert app2.state.core.router.match_voice_alias("问扣子明天几点开会") == "coze"

        bots2 = {b["bot_id"]: b for b in c2.get("/api/console/bots").json()["bots"]}
        assert "webhook_secret" in bots2["grok-bot"]["secret_fields_configured"]

        # 3.3 重启后硬件原 bbsdk_ 令牌仍然有效可换新令牌
        mint_after_restart = c2.post(
            "/device_token/mint",
            json={"device_id": usb_device_id},
            headers={"Authorization": f"Bearer {usb_sdk_token}"},
        )
        assert mint_after_restart.status_code == 200

        # 3.4 在控制台解除绑定后，旧 bbsdk_ 立即彻底吊销失效
        del_r = c2.delete(f"/api/console/devices/{usb_device_id}", headers=h2)
        assert del_r.status_code == 200
        mint_after_revoke = c2.post(
            "/device_token/mint",
            json={"device_id": usb_device_id},
            headers={"Authorization": f"Bearer {usb_sdk_token}"},
        )
        assert mint_after_revoke.status_code == 401
