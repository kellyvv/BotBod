"""BotBod 自主设备配网令牌服务与 BBP-Lite/1.0 富终端扩展原语全量单测。"""

from __future__ import annotations

import base64
import ipaddress
import struct
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from botbod_hub.config import HubConfig
from botbod_hub.core import HubCore
from botbod_hub.core.models import AdapterCapabilities, AdapterManifest, AdapterMaturity
from botbod_hub.gateways import register_all_gateways
from botbod_hub.gateways.bbp_lite import create_bbp_lite_router
from botbod_hub.provisioning import ProvisioningTokenService, sanitize_model_name
from botbod_hub.registry.tunnel import TUNNEL_HUB_VIRTUAL_IPV4


def _build_ipv4_packet(
    src_ip: str,
    dst_ip: str,
    payload: bytes = b"ping",
    *,
    proto: int = 17,
) -> bytes:
    total_len = 20 + len(payload)
    header = struct.pack(
        "!BBHHHBBH4s4s",
        0x45,
        0,
        total_len,
        1,
        0,
        64,
        proto,
        0,
        ipaddress.IPv4Address(src_ip).packed,
        ipaddress.IPv4Address(dst_ip).packed,
    )
    return header + payload


def _encode_batch(packets: list[bytes]) -> str:
    buf = bytearray()
    for pkt in packets:
        buf.extend(len(pkt).to_bytes(2, "little"))
        buf.extend(pkt)
    return base64.b64encode(bytes(buf)).decode("ascii")


class _StubVoiceAdapter:
    async def health_check(self) -> Any:
        return {"healthy": True, "status": "ok", "latency_ms": 1.0, "detail": "ok"}

    async def dispatch_turn(self, turn_ctx: Any) -> Any:
        return {"accepted": True, "task_id": "t-1", "status": "running", "accepted_at_ms": 1}

    async def cancel_task(self, task_id: str) -> Any:
        return {"cancelled": True, "final_state": "cancelled"}

    async def submit_approval(self, approval_id: str, decision: Any) -> Any:
        return {"accepted": True, "approval_id": approval_id}

    async def subscribe_events(self, sink: Any) -> None:
        return None

    async def open_voice_stream(self, session: Any) -> Any:
        return {"session": session}


def _make_app(tmp_path: Path) -> tuple[FastAPI, HubCore, ProvisioningTokenService]:
    cfg = HubConfig(
        db_path=tmp_path / "hub.sqlite3",
        audit_ledger_path=tmp_path / "audit.jsonl",
        provisioning_hmac_secret="test-bootstrap-secret-0123456789abcdef",
        media_stub_mode="enabled",
    )
    core = HubCore(cfg)
    core.router.register_adapter(
        "grok-bot",
        _StubVoiceAdapter(),
        manifest=AdapterManifest(
            id="grok-bot",
            display_name="Grok Bot",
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
        make_default=True,
    )
    core.router.register_adapter(
        "coze",
        _StubVoiceAdapter(),
        manifest=AdapterManifest(
            id="coze",
            display_name="字节扣子",
            version="0.1.0",
            maturity=AdapterMaturity.NATIVE,
            compatible_hub=">=0.1.0,<0.2.0",
            capabilities=AdapterCapabilities(
                async_task=True,
                realtime_voice=True,
                outbound_mcp=True,
                approval_native=True,
            ),
        ),
    )
    app = FastAPI()
    mounted = register_all_gateways(app, core)
    return app, core, mounted.token_service


def test_autonomous_provisioning_mint_refresh_bots_and_revocation(tmp_path: Path) -> None:
    app, _core, token_svc = _make_app(tmp_path)
    client = TestClient(app)

    # 1. 使用自主 bbsdk_ 令牌换取 bbdt_ / bbrt_ 对
    sdk_tok = token_svc.issue_sdk_token("botbod-175c-01")
    r_mint = client.post(
        "/device_token/mint",
        headers={"Authorization": f"Bearer {sdk_tok}"},
        json={"device_id": "botbod-175c-01"},
    )
    assert r_mint.status_code == 200
    mint_data = r_mint.json()
    assert mint_data["access_token"].startswith("bbdt_")
    assert mint_data["refresh_token"].startswith("bbrt_")
    assert mint_data["token_type"] == "Bearer"
    assert mint_data["ws_path"] == "/ws/bbp-lite/v1"

    # 2. 跨设备冒充 bbsdk_ 立即 401 拒收
    r_cross = client.post(
        "/device_token/mint",
        headers={"Authorization": f"Bearer {sdk_tok}"},
        json={"device_id": "other-device"},
    )
    assert r_cross.status_code == 401

    # 3. 使用 bbdt_ 查询自主 /device/bots 清单
    r_bots = client.get(
        "/device/bots",
        headers={"Authorization": f"Bearer {mint_data['access_token']}"},
    )
    assert r_bots.status_code == 200
    bots_body = r_bots.json()
    assert bots_body["active_bot_id"] == "grok-bot"
    assert sum(1 for b in bots_body["bots"] if b["default"]) == 1

    # 4. 刷新令牌原子轮转与旧令牌重放拦截（同时拒绝非法冒号前缀与 access 冒充）
    r_bad_prefix = client.post(
        "/device_token/refresh",
        headers={"Authorization": f"Bearer legacy:{mint_data['refresh_token']}"},
        json={"device_id": "botbod-175c-01"},
    )
    assert r_bad_prefix.status_code == 401

    r_ref = client.post(
        "/device_token/refresh",
        headers={"Authorization": f"Bearer {mint_data['refresh_token']}"},
        json={"device_id": "botbod-175c-01"},
    )
    assert r_ref.status_code == 200
    ref_data = r_ref.json()
    assert ref_data["access_token"].startswith("bbdt_")
    assert ref_data["refresh_token"] != mint_data["refresh_token"]

    r_replay = client.post(
        "/device_token/refresh",
        headers={"Authorization": f"Bearer {mint_data['refresh_token']}"},
        json={"device_id": "botbod-175c-01"},
    )
    assert r_replay.status_code == 401

    # 5. 设备吊销后全部令牌立即可持久化失效
    assert token_svc.revoke_device_tokens("botbod-175c-01") >= 1
    r_after = client.get(
        "/device/bots",
        headers={"Authorization": f"Bearer {ref_data['access_token']}"},
    )
    assert r_after.status_code == 401


def test_bbp_lite_rich_extensions_bot_list_voice_tunnel_and_error(tmp_path: Path) -> None:
    app, core, token_svc = _make_app(tmp_path)
    pair = token_svc.mint_tokens("botbod-175c-rich")
    client = TestClient(app)

    headers = {
        "Authorization": f"Bearer {pair.access_token}",
        "X-BotBod-Device-Id": "botbod-175c-rich",
        "X-BBP-Version": "1.0",
    }
    with client.websocket_connect("/ws/bbp-lite/v1", headers=headers) as ws:
        # 1. 带隧道元数据与 commands_v2 注册富终端
        ws.send_json(
            {
                "version": "1.0",
                "type": "device.manifest",
                "id": "m-1",
                "ts": 1000,
                "seq": 0,
                "payload": {
                    "node_id": "botbod-175c-rich",
                    "model_id": "botbod-waveshare-s3-175c",
                    "display_name": "微雪 1.75C 标杆机",
                    "firmware_version": "0.2.0",
                    "audio": {
                        "codecs": ["opus", "pcm16le"],
                        "sample_rates": [16000, 24000],
                        "frame_ms": 20,
                    },
                    "screen": {
                        "has_screen": True,
                        "shape": "round",
                        "width": 466,
                        "height": 466,
                        "touch": True,
                    },
                    "capabilities": {
                        "buttons": True,
                        "sensors": True,
                        "camera": False,
                        "offline_queue": True,
                    },
                    "metadata": {
                        "lan_ipv4": "192.168.50.12",
                        "lan_prefix": 24,
                        "network_ssid": "LabWiFi",
                    },
                    "commands_v2": {"botbod.list_bots": {"description": "列举智能体"}},
                },
            }
        )

        # 2. bot.list 扩展原语
        ws.send_json(
            {
                "version": "1.0",
                "type": "bot.list",
                "id": "bl-1",
                "ts": 1001,
                "seq": 1,
                "payload": {"direction": "request"},
            }
        )
        bot_list_resp = ws.receive_json()
        assert bot_list_resp["type"] == "bot.list"
        assert bot_list_resp["payload"]["active_bot_id"] == "grok-bot"
        assert {b["id"] for b in bot_list_resp["payload"]["bots"]} == {"grok-bot", "coze"}

        # 3. voice.session 扩展原语：无实时语音能力被拒，支持实时语音的 coze 成功开启与关闭
        ws.send_json(
            {
                "version": "1.0",
                "type": "voice.session",
                "id": "vs-deny",
                "ts": 1002,
                "seq": 2,
                "payload": {"session_id": "vs-1", "action": "open", "bot_id": "grok-bot"},
            }
        )
        vs_err = ws.receive_json()
        assert vs_err["type"] == "voice.session"
        assert vs_err["payload"]["action"] == "error"

        ws.send_json(
            {
                "version": "1.0",
                "type": "voice.session",
                "id": "vs-ok",
                "ts": 1003,
                "seq": 3,
                "payload": {
                    "session_id": "vs-2",
                    "action": "open",
                    "bot_id": "coze",
                    "codec": "opus",
                    "sample_rate": 24000,
                    "frame_ms": 20,
                },
            }
        )
        vs_open = ws.receive_json()
        assert vs_open["payload"]["action"] == "opened"

        ws.send_json(
            {
                "version": "1.0",
                "type": "voice.session",
                "id": "vs-close",
                "ts": 1004,
                "seq": 4,
                "payload": {"session_id": "vs-2", "action": "close"},
            }
        )
        vs_closed = ws.receive_json()
        assert vs_closed["payload"]["action"] == "closed"

        # 4. tunnel.frame 扩展原语：开启三层隧道、发送合法与违规 IPv4 包、保活与关闭
        ws.send_json(
            {
                "version": "1.0",
                "type": "tunnel.frame",
                "id": "tun-open",
                "ts": 1005,
                "seq": 5,
                "payload": {"tunnel_id": "tun-01", "kind": "open", "mtu": 1400},
            }
        )
        tun_opened = ws.receive_json()
        assert tun_opened["type"] == "tunnel.frame"
        assert tun_opened["payload"]["kind"] == "opened"
        assert tun_opened["payload"]["device_ip"] == "192.168.50.12"

        # 设备自身局域网地址是 192.168.50.12，合法上行包应来自同子网其他主机（例如 192.168.50.25）
        icmp_echo_req = struct.pack("!BBHHH", 8, 0, 0, 1, 1) + b"ping"
        ok_pkt = _build_ipv4_packet(
            "192.168.50.25",
            TUNNEL_HUB_VIRTUAL_IPV4,
            payload=icmp_echo_req,
            proto=1,
        )
        bad_pkt = _build_ipv4_packet("8.8.8.8", TUNNEL_HUB_VIRTUAL_IPV4)
        ws.send_json(
            {
                "version": "1.0",
                "type": "tunnel.frame",
                "id": "tun-batch",
                "ts": 1006,
                "seq": 6,
                "payload": {
                    "tunnel_id": "tun-01",
                    "kind": "batch",
                    "batch_b64": _encode_batch([ok_pkt, bad_pkt]),
                    "packet_count": 2,
                },
            }
        )
        # 合法上行包应收到中枢 10.42.0.2 返回的真实虚拟回包 batch，非法包触发 error 告警
        tun_reply = ws.receive_json()
        assert tun_reply["type"] == "tunnel.frame"
        assert tun_reply["payload"]["kind"] == "batch"
        assert tun_reply["payload"]["packet_count"] == 1
        tun_warn = ws.receive_json()
        assert tun_warn["type"] == "tunnel.frame"
        assert tun_warn["payload"]["kind"] == "error"

        tun_info = core.registry.get_tunnel_info("botbod-175c-rich")
        assert tun_info.active_session is not None
        assert tun_info.active_session.rx_packets >= 1
        assert tun_info.active_session.tx_packets >= 1
        assert tun_info.active_session.rejected_packets >= 1

        ws.send_json(
            {
                "version": "1.0",
                "type": "tunnel.frame",
                "id": "tun-close",
                "ts": 1007,
                "seq": 7,
                "payload": {"tunnel_id": "tun-01", "kind": "close"},
            }
        )
        tun_closed = ws.receive_json()
        assert tun_closed["payload"]["kind"] == "close"

        # 5. device.error 扩展原语记录到审计账本
        ws.send_json(
            {
                "version": "1.0",
                "type": "device.error",
                "id": "err-1",
                "ts": 1008,
                "seq": 8,
                "payload": {
                    "category": "display",
                    "code": "FPS_DROP",
                    "message": "圆屏帧率短暂抖动",
                    "reboot_count": 0,
                },
            }
        )

    assert core.registry.supports_botbod_extensions("botbod-175c-rich") is True
    assert sanitize_model_name("中文名称", fallback="BotBod") == "BotBod"
    assert (tmp_path / "audit.jsonl").is_file()
    assert "FPS_DROP" in (tmp_path / "audit.jsonl").read_text(encoding="utf-8")


def test_provisioning_multiprocess_revocation_replay_family_and_zero_plaintext(
    tmp_path: Path,
) -> None:
    """验证多进程共享 SQLite 吊销同步、刷新重放家族吊销、内存零明文与错误码契约。"""
    import json

    db_file = tmp_path / "shared_prov.sqlite3"
    shared_cfg = HubConfig(
        db_path=db_file,
        audit_ledger_path=tmp_path / "shared_audit.jsonl",
        provisioning_hmac_secret="shared-secret-0123456789abcdef0123456789",
    )
    svc_a = ProvisioningTokenService(shared_cfg)
    svc_b = ProvisioningTokenService(shared_cfg)

    sdk = svc_a.issue_sdk_token("dev-mp-1")
    pair1 = svc_a.mint_tokens("dev-mp-1", sdk_token=sdk)

    # 1. 内存三大缓存键和记录体绝不含明文令牌
    assert sdk not in svc_a._sdk_tokens
    assert pair1.access_token not in svc_a._access_tokens
    assert pair1.refresh_token not in svc_a._refresh_tokens
    for rec in svc_a._access_tokens.values():
        assert not hasattr(rec, "token")
    for rec in svc_a._refresh_tokens.values():
        assert not hasattr(rec, "token")

    # 2. 实例 B 跨进程吊销后，实例 A（尽管缓存有热点记录）必须立即拒收且精确返回 TOKEN_REVOKED
    assert svc_a.verify_access_token(pair1.access_token) == "dev-mp-1"
    assert svc_b.revoke_device_tokens("dev-mp-1") >= 1
    try:
        svc_a.verify_access_token(pair1.access_token)
        raise AssertionError("跨进程吊销后实例 A 必须立即拒收")
    except Exception as exc:  # noqa: BLE001
        assert getattr(exc, "error_code", "") == "TOKEN_REVOKED"

    # 3. 刷新令牌重放攻击自动吊销该设备全部活跃访问与刷新令牌家族
    pair2 = svc_a.mint_tokens("dev-replay-1")
    pair3 = svc_a.refresh_tokens(pair2.refresh_token, device_id="dev-replay-1")
    assert svc_a.verify_access_token(pair3.access_token) == "dev-replay-1"

    try:
        svc_a.refresh_tokens(pair2.refresh_token, device_id="dev-replay-1")
        raise AssertionError("旧刷新令牌重放必须失败")
    except Exception as exc:  # noqa: BLE001
        assert getattr(exc, "error_code", "") == "REFRESH_TOKEN_ROTATED"

    # 重放后新轮转出的 access_token 与 refresh_token 必须一并作废并返回精确吊销码
    try:
        svc_a.verify_access_token(pair3.access_token)
        raise AssertionError("重放触发家族吊销后，新签发的 access_token 也必须失效")
    except Exception as exc:  # noqa: BLE001
        assert getattr(exc, "error_code", "") == "TOKEN_REVOKED"

    try:
        svc_a.refresh_tokens(pair3.refresh_token, device_id="dev-replay-1")
        raise AssertionError("重放触发家族吊销后，新签发的 refresh_token 也必须失效")
    except Exception as exc:  # noqa: BLE001
        assert getattr(exc, "error_code", "") == "REFRESH_TOKEN_REVOKED"

    # 3b. 多实例共享 SQLite 并发刷新 TOCTOU 竞态对抗：仅允许唯一 1 个调用方成功
    from concurrent.futures import ThreadPoolExecutor

    pair_race = svc_a.mint_tokens("dev-race-1")

    def _race_refresh(svc: ProvisioningTokenService) -> str:
        try:
            svc.refresh_tokens(pair_race.refresh_token, device_id="dev-race-1")
            return "ok"
        except Exception as exc:  # noqa: BLE001
            return str(getattr(exc, "error_code", "ERR"))

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_race_refresh, svc_a)
        f2 = pool.submit(_race_refresh, svc_b)
        race_results = sorted([f1.result(), f2.result()])
    assert race_results == ["REFRESH_TOKEN_ROTATED", "ok"]

    # 4. 配网 HTTP 错误码必须严格符合 spec/bbp-lite/v1/provisioning.schema.json 枚举
    repo_root = Path(__file__).resolve().parents[3]
    schema = json.loads(
        (repo_root / "spec" / "bbp-lite" / "v1" / "provisioning.schema.json").read_text(
            encoding="utf-8"
        )
    )
    allowed_errors = set(schema["$defs"]["provisioningError"]["properties"]["error"]["enum"])

    app, _core, app_tok = _make_app(tmp_path / "schema_err")
    client = TestClient(app)
    r_unauth = client.post("/device_token/mint", json={"device_id": "d1"})
    assert r_unauth.status_code == 401
    assert r_unauth.json()["error"] in allowed_errors
    r_bad_req = client.post(
        "/device_token/mint",
        headers={"Authorization": "Bearer test-bootstrap-secret-0123456789abcdef"},
        json={"device_id": "bad id with spaces!"},
    )
    assert r_bad_req.status_code == 400
    assert r_bad_req.json()["error"] in allowed_errors
    r_bad_ref = client.post(
        "/device_token/refresh",
        json={"device_id": "bad id with spaces!", "refresh_token": "bbrt_dummy_1234567890123456"},
    )
    assert r_bad_ref.status_code == 400
    assert r_bad_ref.json()["error"] == "invalid_request"
    # 被吊销的访问令牌在 /device/bots 返回标准 token_revoked
    pair_rev = app_tok.mint_tokens("dev-http-rev")
    app_tok.revoke_device_tokens("dev-http-rev")
    r_rev = client.get(
        "/device/bots",
        headers={"Authorization": f"Bearer {pair_rev.access_token}"},
    )
    assert r_rev.status_code == 401
    assert r_rev.json()["error"] == "token_revoked"


def test_voice_session_live_duplex_barge_in_and_tunnel_fail_closed_cleanup(
    tmp_path: Path,
) -> None:
    """验证 voice.session 真流桥接/打断/断连清理，以及隧道缺 LAN 元数据故障闭锁与断连清理。"""
    import asyncio

    from botbod_hub.media.bbp_audio import encode_bbp_audio_frame, parse_bbp_audio_frame

    class _RecordingVoiceHandle:
        def __init__(self, session: Any) -> None:
            self.stream_id = f"stream-{session.session_id}"
            self.session_id = session.session_id
            self.active = True
            self.codec = session.codec
            self.sample_rate = session.sample_rate
            self.received_chunks: list[bytes] = []
            self.interrupted = 0
            self.closed = False
            self._queue: asyncio.Queue[bytes | None] = asyncio.Queue()

        def model_dump(self, **_kwargs: Any) -> dict[str, Any]:
            return {
                "stream_id": self.stream_id,
                "session_id": self.session_id,
                "active": self.active,
                "codec": str(self.codec.value if hasattr(self.codec, "value") else self.codec),
                "sample_rate": self.sample_rate,
            }

        async def send_audio(self, pcm_or_encoded: bytes) -> None:
            self.received_chunks.append(bytes(pcm_or_encoded))
            # 收到上行帧即推送一段下行回复音频
            await self._queue.put(b"\x11\x22" * 80)

        async def interrupt(self, reason: str = "user_interrupt") -> None:
            self.interrupted += 1

        async def iter_audio(self):
            while True:
                item = await self._queue.get()
                if item is None:
                    break
                yield item

        async def close(self) -> None:
            self.active = False
            self.closed = True
            await self._queue.put(None)

    live_handles: list[_RecordingVoiceHandle] = []

    class _DuplexVoiceAdapter(_StubVoiceAdapter):
        async def open_voice_stream(self, session: Any) -> Any:
            h = _RecordingVoiceHandle(session)
            live_handles.append(h)
            return h

    app, core, token_svc = _make_app(tmp_path)
    # 替换为真实全双工语音流适配器
    core.router.register_adapter(
        "coze-live",
        _DuplexVoiceAdapter(),
        manifest=AdapterManifest(
            id="coze-live",
            display_name="实时语音扣子",
            version="0.1.0",
            maturity=AdapterMaturity.NATIVE,
            compatible_hub=">=0.1.0,<0.2.0",
            capabilities=AdapterCapabilities(
                async_task=True,
                realtime_voice=True,
                outbound_mcp=True,
                approval_native=True,
            ),
        ),
    )

    # 场景 A：无 lan_ipv4 元数据的设备开启隧道或发送 batch 必须故障闭锁拒绝
    pair_no_lan = token_svc.mint_tokens("dev-no-lan")
    client = TestClient(app)
    with client.websocket_connect(
        "/ws/bbp-lite/v1",
        headers={
            "Authorization": f"Bearer {pair_no_lan.access_token}",
            "X-BotBod-Device-Id": "dev-no-lan",
        },
    ) as ws:
        ws.send_json(
            {
                "version": "1.0",
                "type": "device.manifest",
                "id": "m-nolan",
                "ts": 1,
                "seq": 0,
                "payload": {
                    "node_id": "dev-no-lan",
                    "model_id": "botbod-waveshare-s3-175c",
                    "display_name": "无局域网配置设备",
                    "firmware_version": "0.2.0",
                    "audio": {"codecs": ["pcm16le"], "sample_rates": [16000], "frame_ms": 20},
                    "screen": {
                        "has_screen": True,
                        "shape": "round",
                        "width": 466,
                        "height": 466,
                        "touch": True,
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
        # 1. 未注册 lan_ipv4 直接发 tunnel.frame batch 必须拒绝，绝不故障开放
        spoof_pkt = _build_ipv4_packet("192.168.1.9", TUNNEL_HUB_VIRTUAL_IPV4)
        ws.send_json(
            {
                "version": "1.0",
                "type": "tunnel.frame",
                "id": "t-bypass",
                "ts": 2,
                "seq": 1,
                "payload": {
                    "tunnel_id": "tun-spoof",
                    "kind": "batch",
                    "batch_b64": _encode_batch([spoof_pkt]),
                    "packet_count": 1,
                },
            }
        )
        t_err = ws.receive_json()
        assert t_err["type"] == "tunnel.frame"
        assert t_err["payload"]["kind"] == "error"

        # 2. voice.session 真实全双工音频收发与 barge_in 打断
        ws.send_json(
            {
                "version": "1.0",
                "type": "voice.session",
                "id": "vs-open-live",
                "ts": 3,
                "seq": 2,
                "payload": {
                    "session_id": "vs-live-1",
                    "action": "open",
                    "bot_id": "coze-live",
                    "codec": "pcm16le",
                    "sample_rate": 16000,
                    "frame_ms": 20,
                },
            }
        )
        opened = ws.receive_json()
        assert opened["type"] == "voice.session"
        assert opened["payload"]["action"] == "opened"

        up_frame = encode_bbp_audio_frame(
            b"\x01\x02" * 160,
            codec="pcm16le",
            sample_rate_hz=16000,
            channels=1,
            frame_ms=20,
            seq=1,
            timestamp_ms=20,
        )
        ws.send_bytes(up_frame)
        down_raw = ws.receive_bytes()
        down_decoded = parse_bbp_audio_frame(down_raw)
        assert down_decoded.payload == b"\x11\x22" * 80
        assert len(live_handles) == 1
        assert len(live_handles[0].received_chunks) == 1

        ws.send_json(
            {
                "version": "1.0",
                "type": "voice.session",
                "id": "vs-barge",
                "ts": 4,
                "seq": 3,
                "payload": {"session_id": "vs-live-1", "action": "barge_in"},
            }
        )
        barge_ack = ws.receive_json()
        assert barge_ack["type"] == "voice.session"
        assert barge_ack["payload"]["reason"] == "barge_in_acknowledged"
        assert live_handles[0].interrupted >= 1
        # 不显式发 close，直接退出 WebSocket 检验断连自动清理

    assert live_handles[0].closed is True

    # 场景 B：隧道开启后未发 close 直接断连，cleanup() 必须自动关闭注册表活跃会话
    pair_lan = token_svc.mint_tokens("dev-lan-cleanup")
    with client.websocket_connect(
        "/ws/bbp-lite/v1",
        headers={
            "Authorization": f"Bearer {pair_lan.access_token}",
            "X-BotBod-Device-Id": "dev-lan-cleanup",
        },
    ) as ws2:
        ws2.send_json(
            {
                "version": "1.0",
                "type": "device.manifest",
                "id": "m-lan",
                "ts": 1,
                "seq": 0,
                "payload": {
                    "node_id": "dev-lan-cleanup",
                    "model_id": "botbod-waveshare-s3-175c",
                    "display_name": "隧道清理测试机",
                    "firmware_version": "0.2.0",
                    "audio": {"codecs": ["pcm16le"], "sample_rates": [16000], "frame_ms": 20},
                    "screen": {
                        "has_screen": True,
                        "shape": "round",
                        "width": 466,
                        "height": 466,
                        "touch": True,
                    },
                    "capabilities": {
                        "buttons": True,
                        "sensors": False,
                        "camera": False,
                        "offline_queue": False,
                    },
                    "metadata": {"lan_ipv4": "192.168.66.10", "lan_prefix": 24},
                },
            }
        )
        ws2.send_json(
            {
                "version": "1.0",
                "type": "tunnel.frame",
                "id": "tun-open-2",
                "ts": 2,
                "seq": 1,
                "payload": {"tunnel_id": "tun-leak-check", "kind": "open", "mtu": 1400},
            }
        )
        assert ws2.receive_json()["payload"]["kind"] == "opened"
        assert core.registry.get_tunnel_info("dev-lan-cleanup").active_session is not None
        # 模拟意外断连退出

    assert core.registry.get_tunnel_info("dev-lan-cleanup").active_session is None

    # 场景 C：已开启隧道但设备运行时缺失 LAN 元数据，发 batch 必须命中故障闭锁分支并写审计账本
    pair_meta_lost = token_svc.mint_tokens("dev-meta-lost")
    with client.websocket_connect(
        "/ws/bbp-lite/v1",
        headers={
            "Authorization": f"Bearer {pair_meta_lost.access_token}",
            "X-BotBod-Device-Id": "dev-meta-lost",
        },
    ) as ws3:
        ws3.send_json(
            {
                "version": "1.0",
                "type": "device.manifest",
                "id": "m-ml",
                "ts": 1,
                "seq": 0,
                "payload": {
                    "node_id": "dev-meta-lost",
                    "model_id": "botbod-waveshare-s3-175c",
                    "display_name": "元数据丢失测试机",
                    "firmware_version": "0.2.0",
                    "audio": {"codecs": ["pcm16le"], "sample_rates": [16000], "frame_ms": 20},
                    "screen": {
                        "has_screen": True,
                        "shape": "round",
                        "width": 466,
                        "height": 466,
                        "touch": True,
                    },
                    "capabilities": {
                        "buttons": True,
                        "sensors": False,
                        "camera": False,
                        "offline_queue": False,
                    },
                    "metadata": {"lan_ipv4": "192.168.77.10", "lan_prefix": 24},
                },
            }
        )
        ws3.send_json(
            {
                "version": "1.0",
                "type": "tunnel.frame",
                "id": "tun-open-3",
                "ts": 2,
                "seq": 1,
                "payload": {"tunnel_id": "tun-meta-lost", "kind": "open", "mtu": 1400},
            }
        )
        assert ws3.receive_json()["payload"]["kind"] == "opened"
        # 模拟运行期注册表侧 LAN 元数据缺失，验证 batch 故障闭锁拒绝而非放行
        orig_get_dev = core.registry.get_device

        def _missing_lan_get_device(nid: str) -> Any:
            rec = orig_get_dev(nid)
            if nid == "dev-meta-lost" and rec is not None:
                return rec.model_copy(update={"lan_ipv4": None, "lan_prefix": None})
            return rec

        core.registry.get_device = _missing_lan_get_device  # type: ignore[method-assign]
        try:
            spoof2 = _build_ipv4_packet("192.168.77.22", TUNNEL_HUB_VIRTUAL_IPV4)
            ws3.send_json(
                {
                    "version": "1.0",
                    "type": "tunnel.frame",
                    "id": "tun-batch-ml",
                    "ts": 3,
                    "seq": 2,
                    "payload": {
                        "tunnel_id": "tun-meta-lost",
                        "kind": "batch",
                        "batch_b64": _encode_batch([spoof2]),
                        "packet_count": 1,
                    },
                }
            )
            fc_err = ws3.receive_json()
            assert fc_err["type"] == "tunnel.frame"
            assert fc_err["payload"]["kind"] == "error"
            assert "局域网子网元数据" in fc_err["payload"]["reason"]
        finally:
            core.registry.get_device = orig_get_dev  # type: ignore[method-assign]

    assert core.registry.get_tunnel_info("dev-meta-lost").active_session is None

    # 场景 D：验证 create_bbp_lite_router 透传 tunnel_uplink_hook 与 tunnel_half_open_timeout_s
    # 以及 recv_audio() 协程下行语音流泵（非 iter_audio 生成器）正常收包并发送 eos 尾帧
    hook_seen: list[bytes] = []

    async def _custom_uplink_hook(_nid: str, pkt: bytes) -> list[bytes]:
        hook_seen.append(pkt)
        # 构造从 10.42.0.2 回发至源地址 192.168.88.25 的合法 UDP 下行响应包
        return [_build_ipv4_packet(TUNNEL_HUB_VIRTUAL_IPV4, "192.168.88.25", payload=b"pong")]

    class _RecvOnlyVoiceHandle:
        def __init__(self, session: Any) -> None:
            self.stream_id = f"recv-{session.session_id}"
            self.session_id = session.session_id
            self.active = True
            self.codec = session.codec
            self.sample_rate = session.sample_rate
            self._q: asyncio.Queue[bytes | None] = asyncio.Queue()

        def model_dump(self, **_kwargs: Any) -> dict[str, Any]:
            return {
                "stream_id": self.stream_id,
                "session_id": self.session_id,
                "active": self.active,
                "codec": str(self.codec.value if hasattr(self.codec, "value") else self.codec),
                "sample_rate": self.sample_rate,
            }

        async def send_audio(self, pcm_or_encoded: bytes) -> None:
            del pcm_or_encoded
            await self._q.put(b"\x33\x44" * 40)
            await self._q.put(None)

        async def recv_audio(self) -> bytes | None:
            return await self._q.get()

        async def close(self) -> None:
            self.active = False
            await self._q.put(None)

    class _RecvVoiceAdapter(_StubVoiceAdapter):
        async def open_voice_stream(self, session: Any) -> Any:
            return _RecvOnlyVoiceHandle(session)

    app_hook = FastAPI()
    core_hook = HubCore(
        config=HubConfig(
            db_path=tmp_path / "hook.sqlite3",
            audit_ledger_path=tmp_path / "hook_audit.jsonl",
            provisioning_hmac_secret="hook-secret-0123456789abcdef",
        )
    )
    core_hook.router.register_adapter(
        "coze-recv",
        _RecvVoiceAdapter(),
        manifest=AdapterManifest(
            id="coze-recv",
            display_name="协程收音扣子",
            version="0.1.0",
            maturity=AdapterMaturity.NATIVE,
            compatible_hub=">=0.1.0,<0.2.0",
            capabilities=AdapterCapabilities(
                async_task=True,
                realtime_voice=True,
                outbound_mcp=True,
                approval_native=True,
            ),
        ),
    )
    tok_hook = ProvisioningTokenService(core_hook.config, ledger=core_hook.ledger)
    app_hook.include_router(
        create_bbp_lite_router(
            core_hook,
            token_validator=tok_hook.verify_access_token,
            tunnel_uplink_hook=_custom_uplink_hook,
            tunnel_half_open_timeout_s=0.12,
        )
    )
    pair_hook = tok_hook.mint_tokens("dev-hook-wdt")
    c_hook = TestClient(app_hook)
    with c_hook.websocket_connect(
        "/ws/bbp-lite/v1",
        headers={
            "Authorization": f"Bearer {pair_hook.access_token}",
            "X-BotBod-Device-Id": "dev-hook-wdt",
        },
    ) as ws4:
        ws4.send_json(
            {
                "version": "1.0",
                "type": "device.manifest",
                "id": "m-hook",
                "ts": 1,
                "seq": 0,
                "payload": {
                    "node_id": "dev-hook-wdt",
                    "model_id": "botbod-waveshare-s3-175c",
                    "display_name": "钩子与看门狗测试机",
                    "firmware_version": "0.2.0",
                    "audio": {"codecs": ["pcm16le"], "sample_rates": [16000], "frame_ms": 20},
                    "screen": {
                        "has_screen": True,
                        "shape": "round",
                        "width": 466,
                        "height": 466,
                        "touch": True,
                    },
                    "capabilities": {
                        "buttons": True,
                        "sensors": False,
                        "camera": False,
                        "offline_queue": False,
                    },
                    "metadata": {"lan_ipv4": "192.168.88.10", "lan_prefix": 24},
                },
            }
        )
        # 1. 验证 recv_audio 协程泵推送数据帧 + eos 尾帧
        ws4.send_json(
            {
                "version": "1.0",
                "type": "voice.session",
                "id": "vs-recv-open",
                "ts": 2,
                "seq": 1,
                "payload": {
                    "session_id": "vs-recv-1",
                    "action": "open",
                    "bot_id": "coze-recv",
                    "codec": "pcm16le",
                    "sample_rate": 16000,
                    "frame_ms": 20,
                },
            }
        )
        assert ws4.receive_json()["payload"]["action"] == "opened"
        ws4.send_bytes(
            encode_bbp_audio_frame(
                b"\x01\x02" * 80,
                codec="pcm16le",
                sample_rate_hz=16000,
                channels=1,
                frame_ms=20,
                seq=1,
                timestamp_ms=20,
            )
        )
        dl_data = parse_bbp_audio_frame(ws4.receive_bytes())
        assert dl_data.payload == b"\x33\x44" * 40
        dl_eos = parse_bbp_audio_frame(ws4.receive_bytes())
        assert dl_eos.header.flags.end_of_stream is True

        # 2. 验证 tunnel_uplink_hook 与半开超时自动关闭
        ws4.send_json(
            {
                "version": "1.0",
                "type": "tunnel.frame",
                "id": "tun-hook-open",
                "ts": 3,
                "seq": 2,
                "payload": {"tunnel_id": "tun-hook-1", "kind": "open", "mtu": 1400},
            }
        )
        assert ws4.receive_json()["payload"]["kind"] == "opened"
        udp_up = _build_ipv4_packet("192.168.88.25", TUNNEL_HUB_VIRTUAL_IPV4, payload=b"ping")
        ws4.send_json(
            {
                "version": "1.0",
                "type": "tunnel.frame",
                "id": "tun-hook-batch",
                "ts": 4,
                "seq": 3,
                "payload": {
                    "tunnel_id": "tun-hook-1",
                    "kind": "batch",
                    "batch_b64": _encode_batch([udp_up]),
                    "packet_count": 1,
                },
            }
        )
        down_batch = ws4.receive_json()
        assert down_batch["payload"]["kind"] == "batch"
        assert down_batch["payload"]["packet_count"] == 1
        assert len(hook_seen) == 1

        # 静默等待半开超时看门狗自动发 error 并关闭隧道会话
        wdt_msg = ws4.receive_json()
        assert wdt_msg["type"] == "tunnel.frame"
        assert wdt_msg["payload"]["kind"] == "error"
        assert "半开超时" in wdt_msg["payload"]["reason"]
    assert core_hook.registry.get_tunnel_info("dev-hook-wdt").active_session is None

