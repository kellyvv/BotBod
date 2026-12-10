"""第 5 层白盒对抗：纯自主配网竞态、BBP-Lite 扩展与隧道、BBP-BLE 加密密封与 Schema 边界。"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import struct
from pathlib import Path
from typing import Any

import httpx
import jsonschema
import pytest
from botbod_adapter_sdk.models import (
    CancelAck,
    CancelFinalState,
    DispatchAck,
    DispatchTaskStatus,
    HealthState,
    HealthStatus,
    TurnContext,
)
from botbod_companion.auth import (
    compute_auth_proof,
    compute_companion_confirm_proof,
    derive_auth_key,
    verify_auth_proof,
    verify_companion_confirm_proof,
)
from botbod_companion.constants import (
    BBP_BLE_SEAL_DIR_COMPANION_TO_PENDANT,
    BBP_BLE_SEAL_DIR_PENDANT_TO_COMPANION,
    BbpBleFlags,
    BbpBleFrameType,
)
from botbod_companion.exceptions import SessionSealError
from botbod_companion.framing import encode_ble_frame
from botbod_companion.session_seal import BleSessionSealer
from botbod_hub.config import HubConfig
from botbod_hub.core.hub_core import HubCore
from botbod_hub.core.models import (
    AdapterCapabilities,
    AdapterManifest,
    AdapterMaturity,
)
from botbod_hub.gateways.bbp_lite import create_bbp_lite_router
from botbod_hub.gateways.bbp_lite.translator import BbpLiteTranslator
from botbod_hub.provisioning.service import (
    ProvisioningAuthError,
    create_provisioning_router,
    get_or_create_token_service,
    parse_refresh_bearer_token,
)
from botbod_hub.registry.models import DeviceProtocol, DeviceRegistrationInput
from botbod_hub.registry.tunnel import TUNNEL_HUB_VIRTUAL_IPV4, validate_tunnel_ipv4_packet
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.testclient import TestClient, WebSocketDenialResponse

from .conftest import build_test_device_input


class _EchoMiniBot:
    bot_id = "echo-bot"

    async def subscribe_events(self, _sink: Any) -> None:
        return None

    async def dispatch_turn(self, ctx: TurnContext, _items: Any = ()) -> DispatchAck:
        return DispatchAck(
            accepted=True,
            task_id=f"tk-{ctx.turn_id}",
            status=DispatchTaskStatus.COMPLETED,
            accepted_at_ms=1,
        )

    async def cancel_task(self, task_id: str) -> CancelAck:
        return CancelAck(task_id=task_id, cancelled=True, final_state=CancelFinalState.CANCELLED)

    async def submit_approval(self, approval_id: str, _decision: Any) -> dict[str, Any]:
        return {"accepted": True, "approval_id": approval_id}

    async def open_voice_stream(self, _session: Any) -> Any:
        raise NotImplementedError("voice unsupported")

    async def health_check(self) -> HealthStatus:
        return HealthStatus(healthy=True, status=HealthState.HEALTHY, latency_ms=1.0)


def _build_ipv4(src: str, dst: str) -> bytes:
    s = ipaddress.IPv4Address(src).packed
    d = ipaddress.IPv4Address(dst).packed
    return bytes([0x45, 0x00, 0x00, 20, 0, 0, 0, 0, 64, 6, 0, 0]) + s + d


def _build_translator(
    core: HubCore,
    *,
    auth_device_id: str | None,
) -> tuple[BbpLiteTranslator, list[dict[str, Any]]]:
    sent_frames: list[dict[str, Any]] = []
    seq_counter = 0

    async def _send_json(obj: dict[str, Any]) -> None:
        sent_frames.append(obj)

    async def _send_bytes(_b: bytes) -> None:
        return None

    async def _on_reg(_nid: str) -> None:
        return None

    def _next_seq() -> int:
        nonlocal seq_counter
        seq_counter += 1
        return seq_counter

    translator = BbpLiteTranslator(
        core=core,
        auth_device_id=auth_device_id,
        send_json=_send_json,
        send_bytes=_send_bytes,
        next_seq=_next_seq,
        on_registered=_on_reg,
    )
    return translator, sent_frames


def test_parse_refresh_bearer_token_rejects_colon_and_non_bbrt_prefixes() -> None:
    """对抗 M-09：纯自主刷新令牌解析器严格仅放行 bbrt_ 前缀，拦截所有冒号与伪造前缀。"""
    valid = "bbrt_0123456789abcdef0123456789abcdef"
    assert parse_refresh_bearer_token(valid) == valid
    assert parse_refresh_bearer_token(f"legacy_refresh:{valid}") is None
    assert parse_refresh_bearer_token(f"evil:prefix:{valid}") is None
    assert parse_refresh_bearer_token("bbrt_part1:part2") is None
    assert parse_refresh_bearer_token("bbdt_access_token_misused") is None
    assert parse_refresh_bearer_token("") is None
    assert parse_refresh_bearer_token(None) is None


@pytest.mark.asyncio
async def test_provisioning_concurrent_refresh_race_allows_only_one_rotation(
    tmp_path: Path,
) -> None:
    """对抗 H-01：20 路并发重放同一 bbrt_ 刷新令牌，仅允许恰好 1 次轮转成功且 SQLite 零明文。"""
    plugins_dir = tmp_path / "empty_plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "prov_race.db"
    cfg = HubConfig(
        db_path=str(db_path),
        audit_ledger_path=str(tmp_path / "prov_audit.jsonl"),
        plugins_dir=str(plugins_dir),
        provisioning_hmac_secret="tier5-prov-hmac-secret-0123456789",
    )
    core = HubCore(cfg)
    await core.startup()
    try:
        app = FastAPI()

        @app.exception_handler(ProvisioningAuthError)
        async def _prov_err(_req: Any, exc: ProvisioningAuthError) -> JSONResponse:
            return JSONResponse(
                status_code=exc.status_code,
                content={"error": exc.code, "detail": exc.message},
            )

        app.include_router(create_provisioning_router(core))
        token_svc = get_or_create_token_service(core)
        pair = token_svc.mint_tokens("dev-race-01")

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8080"
        ) as client:
            resps = await asyncio.gather(
                *[
                    client.post(
                        "/device_token/refresh",
                        headers={"Authorization": f"Bearer {pair.refresh_token}"},
                        json={"device_id": "dev-race-01"},
                    )
                    for _ in range(20)
                ]
            )
        codes = [r.status_code for r in resps]
        assert codes.count(200) == 1, f"并发刷新必须恰好成功一次，实际分布: {codes}"
        assert codes.count(401) == 19, f"其余 19 次并发重放必须返回 401，实际分布: {codes}"

        # 确认 SQLite 仅存 HMAC 摘要而绝不落盘原始令牌明文
        db_bytes = db_path.read_bytes()
        assert pair.access_token.encode("utf-8") not in db_bytes
        assert pair.refresh_token.encode("utf-8") not in db_bytes
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_provisioning_cross_device_refresh_and_bots_auth_isolation(
    tmp_path: Path,
) -> None:
    """对抗 H-02：跨设备刷新与未鉴权/伪造令牌查询 /device/bots 必须全部被拒绝。"""
    plugins_dir = tmp_path / "empty_plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    cfg = HubConfig(
        db_path=str(tmp_path / "prov_iso.db"),
        audit_ledger_path=str(tmp_path / "prov_iso_audit.jsonl"),
        plugins_dir=str(plugins_dir),
        provisioning_hmac_secret="tier5-prov-iso-secret-987654321",
    )
    core = HubCore(cfg)
    await core.startup()
    try:
        core.router.register_adapter("echo-bot", _EchoMiniBot(), make_default=True)
        app = FastAPI()

        @app.exception_handler(ProvisioningAuthError)
        async def _prov_err(_req: Any, exc: ProvisioningAuthError) -> JSONResponse:
            return JSONResponse(
                status_code=exc.status_code,
                content={"error": exc.code, "detail": exc.message},
            )

        app.include_router(create_provisioning_router(core))
        token_svc = get_or_create_token_service(core)
        pair_a = token_svc.mint_tokens("dev-a")
        pair_b = token_svc.mint_tokens("dev-b")

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8080"
        ) as client:
            # 1. 设备 B 拿着设备 A 的刷新令牌声称自己是 dev-b -> 必须拒绝
            cross_ref = await client.post(
                "/device_token/refresh",
                headers={"Authorization": f"Bearer {pair_a.refresh_token}"},
                json={"device_id": "dev-b"},
            )
            assert cross_ref.status_code in {401, 403}

            # 2. 用访问令牌冒充刷新令牌 -> 必须返回 401
            misuse_ref = await client.post(
                "/device_token/refresh",
                headers={"Authorization": f"Bearer {pair_a.access_token}"},
                json={"device_id": "dev-a"},
            )
            assert misuse_ref.status_code == 401

            # 3. 匿名与伪造令牌访问 /device/bots -> 必须返回 401
            anon_bots = await client.get("/device/bots")
            assert anon_bots.status_code == 401
            forged_bots = await client.get(
                "/device/bots",
                headers={"Authorization": "Bearer bbdt_forged_not_existing_token"},
            )
            assert forged_bots.status_code == 401

            # 4. 合法设备 B 访问 /device/bots 返回 200 且不受攻击影响
            ok_bots = await client.get(
                "/device/bots",
                headers={"Authorization": f"Bearer {pair_b.access_token}"},
            )
            assert ok_bots.status_code == 200
            body = ok_bots.json()
            assert body.get("ws_path") == "/ws/bbp-lite/v1"
            assert any(b.get("id") == "echo-bot" for b in body.get("bots", []))
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_bbp_lite_provisioning_secret_without_device_header_cannot_hijack_existing_device(
    tmp_path: Path,
) -> None:
    """对抗 M-01：BBP-Lite 持引导密钥省略设备头连接及首帧 manifest 篡改均必须被拦截。"""
    plugins_dir = tmp_path / "empty_plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    cfg = HubConfig(
        db_path=str(tmp_path / "bbp_hub.db"),
        audit_ledger_path=str(tmp_path / "bbp_audit.jsonl"),
        plugins_dir=str(plugins_dir),
        provisioning_hmac_secret="bbp-prod-secret-xyz",
    )
    core = HubCore(cfg)
    await core.startup()
    try:
        core.registry.register_or_update(
            DeviceRegistrationInput(
                node_id="victim-bbp-01",
                protocol=DeviceProtocol.BBP_LITE,
                display_name="VictimBBP",
                platform="esp32",
                firmware_version="1.0.0",
                device_family="esp32s3",
                model_id="esp32s3",
            )
        )

        # 1. 仅持全局引导密钥省略 X-BotBod-Device-Id 握手必须被 401 拒绝
        app = FastAPI()
        app.include_router(create_bbp_lite_router(core))
        client = TestClient(app)
        with pytest.raises(WebSocketDenialResponse) as exc_info:
            with client.websocket_connect(
                "/ws/bbp-lite/v1",
                headers={"Authorization": "Bearer bbp-prod-secret-xyz"},
            ):
                pass
        assert exc_info.value.status_code == 401

        # 2. 纵深防御：未绑定设备身份的翻译器收到已存在设备首帧 manifest 也必须拦截
        translator, sent_frames = _build_translator(core, auth_device_id=None)
        await translator.handle_inbound_envelope(
            {
                "version": "1.0",
                "type": "device.manifest",
                "id": "m-hijack-1",
                "ts": 1796335200000,
                "seq": 1,
                "payload": {
                    "node_id": "victim-bbp-01",
                    "model_id": "esp32-4g-cat1",
                    "display_name": "PWNED_BBP",
                    "firmware_version": "9.9.9",
                    "audio": {"codecs": ["opus"], "sample_rates": [16000], "frame_ms": 20},
                    "capabilities": {
                        "buttons": True,
                        "sensors": True,
                        "camera": False,
                        "offline_queue": True,
                    },
                },
            }
        )
        assert any(
            fr.get("type") == "error" and fr.get("payload", {}).get("code") == "DEVICE_ID_MISMATCH"
            for fr in sent_frames
        )

        # 受害设备档案必须保持原样
        victim = core.registry.get_device("victim-bbp-01")
        assert victim is not None
        assert victim.display_name == "VictimBBP"
        assert victim.firmware_version == "1.0.0"
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_bbp_lite_extensions_unregistered_and_cross_device_hijack_blocked(
    started_hub: HubCore,
) -> None:
    """对抗 H-03：未注册发送扩展原语及已认证会话企图覆写他人设备档案均必须被精准拦截。"""
    started_hub.registry.register_or_update(build_test_device_input("dev-attacker"))
    started_hub.registry.register_or_update(build_test_device_input("dev-victim"))
    started_hub.router.register_adapter("echo-bot", _EchoMiniBot(), make_default=True)

    translator, sent_frames = _build_translator(started_hub, auth_device_id="dev-attacker")

    # 1. 未发 device.manifest 前直接发 bot.list / voice.session / tunnel.frame 均须报错拒绝
    for idx, (etype, payload) in enumerate(
        (
            ("bot.list", {"direction": "request"}),
            ("voice.session", {"session_id": "vs-unreg", "action": "open"}),
            ("tunnel.frame", {"tunnel_id": "tun-unreg", "kind": "open"}),
        ),
        start=1,
    ):
        await translator.handle_inbound_envelope(
            {
                "version": "1.0",
                "type": etype,
                "id": f"unreg-{idx}",
                "ts": 1796335200000 + idx,
                "seq": idx,
                "payload": payload,
            }
        )
    assert len(sent_frames) == 3
    assert all(f.get("type") == "error" for f in sent_frames)

    # 2. 企图在 device.manifest 伪造 node_id="dev-victim" 必须返回 DEVICE_ID_MISMATCH
    sent_frames.clear()
    await translator.handle_inbound_envelope(
        {
            "version": "1.0",
            "type": "device.manifest",
            "id": "spoof-manifest",
            "ts": 1796335200100,
            "seq": 10,
            "payload": {
                "node_id": "dev-victim",
                "model_id": "botbod-waveshare-s3-175c",
                "display_name": "PWNED",
                "firmware_version": "9.9.9",
                "audio": {"codecs": ["opus"], "sample_rates": [16000], "frame_ms": 20},
                "capabilities": {
                    "buttons": True,
                    "sensors": False,
                    "camera": False,
                    "offline_queue": False,
                },
            },
        }
    )
    assert any(
        f.get("type") == "error" and f.get("payload", {}).get("code") == "DEVICE_ID_MISMATCH"
        for f in sent_frames
    )
    victim = started_hub.registry.get_device("dev-victim")
    assert victim is not None and victim.display_name == "dev-victim"


@pytest.mark.asyncio
async def test_bbp_lite_voice_session_capability_gate_and_invalid_actions(
    started_hub: HubCore,
) -> None:
    """对抗 M-01(2)：voice.session 对无实时语音能力智能体与非法动作精确返回结构化错误。"""
    no_voice_manifest = AdapterManifest(
        id="echo-bot",
        display_name="Echo Mini",
        version="0.1.0",
        maturity=AdapterMaturity.NATIVE,
        compatible_hub=">=0.1.0,<1.0.0",
        capabilities=AdapterCapabilities(
            async_task=True,
            realtime_voice=False,
            outbound_mcp=False,
            approval_native=False,
        ),
    )
    started_hub.router.register_adapter(
        "echo-bot", _EchoMiniBot(), manifest=no_voice_manifest, make_default=True
    )
    translator, sent_frames = _build_translator(started_hub, auth_device_id="dev-voice-01")
    await translator.handle_inbound_envelope(
        {
            "version": "1.0",
            "type": "device.manifest",
            "id": "m-v-1",
            "ts": 1796335200000,
            "seq": 1,
            "payload": {
                "node_id": "dev-voice-01",
                "model_id": "botbod-waveshare-s3-175c",
                "display_name": "VoiceTest",
                "firmware_version": "0.2.0",
                "audio": {"codecs": ["opus"], "sample_rates": [24000], "frame_ms": 20},
                "capabilities": {
                    "buttons": True,
                    "sensors": False,
                    "camera": False,
                    "offline_queue": False,
                },
            },
        }
    )

    sent_frames.clear()
    await translator.handle_inbound_envelope(
        {
            "version": "1.0",
            "type": "voice.session",
            "id": "vs-cap-deny",
            "ts": 1796335200100,
            "seq": 2,
            "payload": {
                "session_id": "vs-1",
                "action": "open",
                "bot_id": "echo-bot",
                "codec": "opus",
                "sample_rate": 24000,
                "frame_ms": 20,
            },
        }
    )
    assert len(sent_frames) == 1
    assert sent_frames[0]["type"] == "voice.session"
    assert sent_frames[0]["payload"]["action"] == "error"
    assert "UNSUPPORTED_CAPABILITY" in sent_frames[0]["payload"]["reason"]

    # 发送服务端不接受的 voice.session 动作（opened 只能下行）
    sent_frames.clear()
    await translator.handle_inbound_envelope(
        {
            "version": "1.0",
            "type": "voice.session",
            "id": "vs-bad-act",
            "ts": 1796335200200,
            "seq": 3,
            "payload": {"session_id": "vs-1", "action": "opened"},
        }
    )
    assert any(
        f.get("type") == "error"
        and f.get("payload", {}).get("code") == "UNSUPPORTED_VOICE_ACTION"
        for f in sent_frames
    )


@pytest.mark.asyncio
async def test_bbp_lite_tunnel_frame_batch_truncation_and_spoofed_ipv4_blocked(
    started_hub: HubCore,
) -> None:
    """对抗 H-04：tunnel.frame 未开隧道、截断批处理与伪造跨网段 IPv4 均必须被拦截计次。"""
    translator, sent_frames = _build_translator(started_hub, auth_device_id="dev-tun-adv")
    await translator.handle_inbound_envelope(
        {
            "version": "1.0",
            "type": "device.manifest",
            "id": "m-t-1",
            "ts": 1796335200000,
            "seq": 1,
            "payload": {
                "node_id": "dev-tun-adv",
                "model_id": "botbod-waveshare-s3-175c",
                "display_name": "TunAdv",
                "firmware_version": "0.2.0",
                "audio": {"codecs": ["opus"], "sample_rates": [16000], "frame_ms": 20},
                "capabilities": {
                    "buttons": True,
                    "sensors": False,
                    "camera": False,
                    "offline_queue": False,
                },
                "metadata": {"lan_ipv4": "192.168.50.10", "lan_prefix": 24},
            },
        }
    )

    # 1. 未开启隧道先发 batch -> 返回 tunnel.frame(error)
    sent_frames.clear()
    await translator.handle_inbound_envelope(
        {
            "version": "1.0",
            "type": "tunnel.frame",
            "id": "tun-before-open",
            "ts": 1796335200100,
            "seq": 2,
            "payload": {"tunnel_id": "t-adv", "kind": "batch", "batch_b64": "AA=="},
        }
    )
    assert sent_frames and sent_frames[-1]["payload"]["kind"] == "error"

    # 2. 正常开启隧道
    sent_frames.clear()
    await translator.handle_inbound_envelope(
        {
            "version": "1.0",
            "type": "tunnel.frame",
            "id": "tun-open",
            "ts": 1796335200200,
            "seq": 3,
            "payload": {"tunnel_id": "t-adv", "kind": "open", "mtu": 1400},
        }
    )
    assert sent_frames and sent_frames[-1]["payload"]["kind"] == "opened"

    # 3. 注入截断批处理帧（小端声明长度 64 字节但仅提供 4 字节）
    sent_frames.clear()
    truncated_batch = struct.pack("<H", 64) + b"\x45\x00\x00\x40"
    await translator.handle_inbound_envelope(
        {
            "version": "1.0",
            "type": "tunnel.frame",
            "id": "tun-trunc",
            "ts": 1796335200300,
            "seq": 4,
            "payload": {
                "tunnel_id": "t-adv",
                "kind": "batch",
                "batch_b64": base64.b64encode(truncated_batch).decode("ascii"),
            },
        }
    )
    assert sent_frames and sent_frames[-1]["payload"]["kind"] == "error"

    # 4. 注入跨网段伪造源 IPv4 数据包（8.8.8.8 -> 10.42.0.2）必须被拦截
    sent_frames.clear()
    spoof_pkt = _build_ipv4("8.8.8.8", TUNNEL_HUB_VIRTUAL_IPV4)
    spoof_batch = struct.pack("<H", len(spoof_pkt)) + spoof_pkt
    await translator.handle_inbound_envelope(
        {
            "version": "1.0",
            "type": "tunnel.frame",
            "id": "tun-spoof",
            "ts": 1796335200400,
            "seq": 5,
            "payload": {
                "tunnel_id": "t-adv",
                "kind": "batch",
                "batch_b64": base64.b64encode(spoof_batch).decode("ascii"),
            },
        }
    )
    assert sent_frames and sent_frames[-1]["payload"]["kind"] == "error"
    assert "拦截" in sent_frames[-1]["payload"]["reason"]


def test_tunnel_ipv4_blocks_network_and_broadcast_addresses_when_prefix_lt_31() -> None:
    """对抗 L-02：prefix < 31 时必须拦截所属局域网网络号与定向广播地址。"""
    res_net_up = validate_tunnel_ipv4_packet(
        lan_ipv4="192.168.10.2",
        lan_prefix=24,
        packet=_build_ipv4("192.168.10.0", TUNNEL_HUB_VIRTUAL_IPV4),
        direction="uplink",
    )
    res_bcast_up = validate_tunnel_ipv4_packet(
        lan_ipv4="192.168.10.2",
        lan_prefix=24,
        packet=_build_ipv4("192.168.10.255", TUNNEL_HUB_VIRTUAL_IPV4),
        direction="uplink",
    )
    res_net_down = validate_tunnel_ipv4_packet(
        lan_ipv4="192.168.10.2",
        lan_prefix=24,
        packet=_build_ipv4(TUNNEL_HUB_VIRTUAL_IPV4, "192.168.10.0"),
        direction="downlink",
    )
    res_bcast_down = validate_tunnel_ipv4_packet(
        lan_ipv4="192.168.10.2",
        lan_prefix=24,
        packet=_build_ipv4(TUNNEL_HUB_VIRTUAL_IPV4, "192.168.10.255"),
        direction="downlink",
    )
    assert res_net_up.allowed is False
    assert res_bcast_up.allowed is False
    assert res_net_down.allowed is False
    assert res_bcast_down.allowed is False


def test_bbp_ble_auth_v1_rejects_reflection_tamper_and_cross_device_forgery() -> None:
    """对抗 H-05：bb-ble-auth-v1 双向证明严防 1 比特篡改、跨设备冒充与反射攻击。"""
    psk = bytes.fromhex("ab" * 32)
    auth_key = derive_auth_key(psk)
    challenge = bytes.fromhex("00112233445566778899aabbccddeeff")
    dev_nonce = bytes.fromhex("0102030405060708")
    comp_nonce = bytes.fromhex("0807060504030201")

    dev_proof = compute_auth_proof(auth_key, challenge, "bb-pendant-legit", dev_nonce)
    assert verify_auth_proof(auth_key, challenge, "bb-pendant-legit", dev_nonce, dev_proof) is True

    # 1. 翻转 1 比特必须失败
    tampered = bytearray(dev_proof)
    tampered[-1] ^= 0x01
    assert (
        verify_auth_proof(auth_key, challenge, "bb-pendant-legit", dev_nonce, bytes(tampered))
        is False
    )

    # 2. 跨设备标识冒充必须失败
    assert verify_auth_proof(auth_key, challenge, "bb-pendant-evil", dev_nonce, dev_proof) is False

    # 3. 反射攻击：拿设备证明冒充伴侣确认证明必须失败
    assert (
        verify_companion_confirm_proof(
            auth_key, challenge, "bb-pendant-legit", dev_nonce, dev_nonce, dev_proof
        )
        is False
    )

    # 4. 合法伴侣确认证明通过，篡改任意 nonce 失败
    comp_proof = compute_companion_confirm_proof(
        auth_key, challenge, "bb-pendant-legit", dev_nonce, comp_nonce
    )
    assert (
        verify_companion_confirm_proof(
            auth_key, challenge, "bb-pendant-legit", dev_nonce, comp_nonce, comp_proof
        )
        is True
    )
    assert (
        verify_companion_confirm_proof(
            auth_key, challenge, "bb-pendant-legit", dev_nonce, b"\x00" * 8, comp_proof
        )
        is False
    )


def test_bbp_ble_session_seal_blocks_replay_direction_confusion_and_aad_tamper() -> None:
    """对抗 H-06：拦截同向 IV 复用、旧序重放、明文降级、AAD 篡改、跨会话复用与超长帧。"""
    psk = bytes.fromhex("cd" * 32)
    ch1 = bytes.fromhex("10" * 16)
    dn1 = bytes.fromhex("20" * 8)
    cn1 = bytes.fromhex("30" * 8)

    # 1. 同向 IV 复用在构造阶段即必须抛出 ValueError
    with pytest.raises(ValueError):
        BleSessionSealer(
            psk=psk,
            device_id="bb-pendant-01",
            challenge=ch1,
            device_nonce=dn1,
            companion_nonce=cn1,
            tx_direction=BBP_BLE_SEAL_DIR_COMPANION_TO_PENDANT,
            rx_direction=BBP_BLE_SEAL_DIR_COMPANION_TO_PENDANT,
        )

    tx = BleSessionSealer(
        psk=psk,
        device_id="bb-pendant-01",
        challenge=ch1,
        device_nonce=dn1,
        companion_nonce=cn1,
        tx_direction=BBP_BLE_SEAL_DIR_COMPANION_TO_PENDANT,
        rx_direction=BBP_BLE_SEAL_DIR_PENDANT_TO_COMPANION,
    )
    rx = BleSessionSealer(
        psk=psk,
        device_id="bb-pendant-01",
        challenge=ch1,
        device_nonce=dn1,
        companion_nonce=cn1,
        tx_direction=BBP_BLE_SEAL_DIR_PENDANT_TO_COMPANION,
        rx_direction=BBP_BLE_SEAL_DIR_COMPANION_TO_PENDANT,
    )
    rx_wrong_dev = BleSessionSealer(
        psk=psk,
        device_id="bb-pendant-other",
        challenge=ch1,
        device_nonce=dn1,
        companion_nonce=cn1,
        tx_direction=BBP_BLE_SEAL_DIR_PENDANT_TO_COMPANION,
        rx_direction=BBP_BLE_SEAL_DIR_COMPANION_TO_PENDANT,
    )

    seq0, raw0 = tx.seal_frame(BbpBleFrameType.PING, b"hello-seal")
    assert seq0 == 0

    # 2. 跨设备 AAD 解密必须失败
    with pytest.raises(SessionSealError):
        rx_wrong_dev.unseal_frame(raw0, seq=0)

    # 3. 篡改帧头保留/流尾标志位（AAD 绑定帧头 4B）必须失败
    bad_hdr = bytearray(raw0)
    bad_hdr[3] ^= int(BbpBleFlags.END_OF_STREAM)
    with pytest.raises(SessionSealError):
        rx.unseal_frame(bytes(bad_hdr), seq=0)

    # 4. 正常解密通过后，重放相同 seq=0 必须被单调序窗口拦截
    plain = rx.unseal_frame(raw0, seq=0)
    assert plain.payload == b"hello-seal"
    with pytest.raises(SessionSealError):
        rx.unseal_frame(raw0, seq=0)

    # 5. 明文降级帧（未置位 ENCRYPTED）在加密会话必须被拒绝
    plaintext_downgrade = encode_ble_frame(BbpBleFrameType.PING, b"downgrade")
    with pytest.raises(SessionSealError):
        rx.unseal_frame(plaintext_downgrade)

    # 6. 跨会话对抗：相同 PSK 重连换新握手随机数，密钥与 seq=0 密文完全隔离，绝不发生 Nonce 复用
    tx_reconn = BleSessionSealer(
        psk=psk,
        device_id="bb-pendant-01",
        challenge=bytes.fromhex("40" * 16),
        device_nonce=bytes.fromhex("50" * 8),
        companion_nonce=bytes.fromhex("60" * 8),
        tx_direction=BBP_BLE_SEAL_DIR_COMPANION_TO_PENDANT,
        rx_direction=BBP_BLE_SEAL_DIR_PENDANT_TO_COMPANION,
    )
    assert tx_reconn.enc_key != tx.enc_key
    assert tx_reconn.mac_key != tx.mac_key
    _, raw0_reconn = tx_reconn.seal_frame(BbpBleFrameType.PING, b"hello-seal")
    assert raw0_reconn != raw0
    with pytest.raises(SessionSealError):
        rx.unseal_frame(raw0_reconn, seq=1)

    # 7. 超单包 240B 上限（225B 明文 + 16B MAC Tag = 241B）必须被拒
    with pytest.raises(SessionSealError):
        tx.seal_frame(BbpBleFrameType.AUDIO_CHUNK, b"\x00" * 225)


@pytest.mark.parametrize(
    "bad_device_id",
    [
        "../etc/passwd",
        "dev\x00null",
        "dev with spaces",
        "dev/slash",
        "dev?query=1",
        "d" * 129,
    ],
)
def test_provisioning_schema_blocks_malicious_device_ids_and_token_prefixes(
    repo_root: Path,
    bad_device_id: str,
) -> None:
    """对抗 M-02：纯自主 provisioning.schema.json 必须拦截路径穿越、空字节与非法前缀。"""
    schema = json.loads(
        (repo_root / "spec" / "bbp-lite" / "v1" / "provisioning.schema.json").read_text(
            encoding="utf-8"
        )
    )
    mint_validator = jsonschema.Draft202012Validator(
        {
            "$schema": schema["$schema"],
            "$defs": schema["$defs"],
            "$ref": "#/$defs/mintRequest",
        }
    )
    assert list(mint_validator.iter_errors({"device_id": bad_device_id})) != []

    ref_validator = jsonschema.Draft202012Validator(
        {
            "$schema": schema["$schema"],
            "$defs": schema["$defs"],
            "$ref": "#/$defs/refreshRequest",
        }
    )
    for bad_rt in (
        "legacy_refresh:bbrt_0123456789abcdef",
        "bbdt_0123456789abcdef0123456789abcdef",
        "bbrt_short",
        "bbrt_has space_0123456789abcdef",
    ):
        assert list(ref_validator.iter_errors({"refresh_token": bad_rt})) != []
