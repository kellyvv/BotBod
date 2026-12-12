"""BBP-Lite/1.0 WSS 网关完整单元测试套件（F20 契约、鉴权、媒体、审批与断连闭锁）。"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import math
import socket
import struct
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import uvicorn
import websockets
from fastapi import FastAPI
from jsonschema import Draft202012Validator
from starlette.testclient import TestClient, WebSocketDenialResponse

from botbod_hub.config import load_config
from botbod_hub.core import (
    CoreErrorCode,
    HubCore,
    HubEvent,
    OutboundEvent,
    TerminalState,
)
from botbod_hub.gateways.bbp_lite import (
    BbpProtocolError,
    create_bbp_lite_router,
    validate_bbp_envelope,
)
from botbod_hub.gateways.bbp_lite.translator import BbpLiteTranslator
from botbod_hub.media.bbp_audio import encode_bbp_audio_frame, parse_bbp_audio_frame
from botbod_hub.provisioning import (
    create_provisioning_router,
    get_or_create_token_service,
)

SPEC_ROOT = Path(__file__).resolve().parents[3] / "spec"
ENVELOPE_SCHEMA = json.loads(
    (SPEC_ROOT / "bbp-lite" / "v1" / "envelope.schema.json").read_text(encoding="utf-8")
)
AUDIO_HEADER_SCHEMA = json.loads(
    (SPEC_ROOT / "bbp-lite" / "v1" / "audio-frame-header.schema.json").read_text(encoding="utf-8")
)
PRIMITIVES_VECTORS = json.loads(
    (SPEC_ROOT / "test-vectors" / "vectors" / "bbp_lite_primitives.json").read_text(
        encoding="utf-8"
    )
)


def _synth_pcm16le(
    freq_hz: float = 440.0,
    duration_ms: int = 20,
    sample_rate: int = 16000,
) -> bytes:
    n_samples = int(sample_rate * duration_ms / 1000)
    return b"".join(
        struct.pack("<h", int(12000 * math.sin(2.0 * math.pi * freq_hz * idx / sample_rate)))
        for idx in range(n_samples)
    )


def _build_env(
    msg_type: str,
    payload: Mapping[str, Any],
    *,
    seq: int = 1,
    version: str = "1.0",
    msg_id: str | None = None,
    extra_top: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    env: dict[str, Any] = {
        "version": version,
        "type": msg_type,
        "id": msg_id or f"cli-{uuid.uuid4().hex[:10]}",
        "ts": int(time.time() * 1000),
        "seq": seq,
        "payload": dict(payload),
    }
    if extra_top:
        env.update(extra_top)
    return env


def _manifest_payload(
    node_id: str,
    *,
    active_bot_id: str | None = "grok-bot",
    guide: str | None = "支持语音回合与物理确认",
    codecs: tuple[str, ...] = ("pcm16le", "opus", "lc3"),
    sample_rates: tuple[int, ...] = (16000,),
    camera: bool = True,
    sensors: bool = True,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "node_id": node_id,
        "model_id": "esp32-4g-cat1",
        "display_name": f"测试工牌-{node_id}",
        "firmware_version": "1.0.0",
        "audio": {
            "codecs": list(codecs),
            "sample_rates": list(sample_rates),
            "frame_ms": 20,
        },
        "capabilities": {
            "buttons": True,
            "sensors": sensors,
            "camera": camera,
            "offline_queue": True,
        },
    }
    if active_bot_id is not None:
        payload["active_bot_id"] = active_bot_id
    if guide is not None:
        payload["guide"] = guide
    if extra:
        payload.update(extra)
    return payload


class _MockAdapter:
    """支持事件推送与音频下行的内存仿真适配器。"""

    def __init__(self, bot_id: str, *, emit_tts: bool = True, emit_card: bool = True) -> None:
        self.bot_id = bot_id
        self.emit_tts = emit_tts
        self.emit_card = emit_card
        self.dispatched: list[Any] = []
        self.cancelled: list[str] = []
        self._sinks: list[Any] = []

    async def health_check(self) -> dict[str, Any]:
        return {"healthy": True, "status": "ok", "latency_ms": 1.0, "detail": "ok"}

    async def dispatch_turn(self, turn_ctx: Any) -> dict[str, Any]:
        self.dispatched.append(turn_ctx)
        task_id = f"task-{self.bot_id}-{turn_ctx.turn_id}"

        async def _emit_reply() -> None:
            await asyncio.sleep(0.01)
            reply_text = f"[{self.bot_id}] 收到: {turn_ctx.text or '语音'}"
            for sink in list(self._sinks):
                await sink.emit(
                    OutboundEvent.text_delta(
                        bot_id=self.bot_id,
                        session_id=turn_ctx.session_id,
                        task_id=task_id,
                        node_id=turn_ctx.node_id,
                        text=reply_text,
                        final=True,
                    )
                )
                if self.emit_card:
                    await sink.emit(
                        OutboundEvent.assistant_card(
                            bot_id=self.bot_id,
                            session_id=turn_ctx.session_id,
                            task_id=task_id,
                            node_id=turn_ctx.node_id,
                            card_id=f"card-{turn_ctx.turn_id[:12]}",
                            title="智能回复",
                            body=reply_text,
                            actions=[{"action_id": "ack", "label": "确认"}],
                        )
                    )
                if self.emit_tts:
                    pcm = _synth_pcm16le(duration_ms=20)
                    await sink.emit(
                        OutboundEvent.tts_audio(
                            bot_id=self.bot_id,
                            session_id=turn_ctx.session_id,
                            task_id=task_id,
                            node_id=turn_ctx.node_id,
                            mime_type="audio/pcm",
                            chunk_b64=base64.b64encode(pcm).decode("ascii"),
                            final=True,
                        )
                    )
                await sink.emit(
                    OutboundEvent.task_done(
                        bot_id=self.bot_id,
                        session_id=turn_ctx.session_id,
                        task_id=task_id,
                        node_id=turn_ctx.node_id,
                        final_state="completed",
                        summary_text=reply_text,
                    )
                )

        asyncio.create_task(_emit_reply())
        return {
            "accepted": True,
            "task_id": task_id,
            "status": "running",
            "accepted_at_ms": int(time.time() * 1000),
        }

    async def cancel_task(self, task_id: str) -> dict[str, Any]:
        self.cancelled.append(task_id)
        return {"task_id": task_id, "cancelled": True, "final_state": "cancelled"}

    async def submit_approval(self, approval_id: str, decision: Any) -> dict[str, Any]:
        del decision
        return {"accepted": True, "approval_id": approval_id}

    async def subscribe_events(self, sink: Any) -> None:
        self._sinks.append(sink)

    async def open_voice_stream(self, session: Any) -> dict[str, Any]:
        return {
            "stream_id": f"vs-{session.session_id}",
            "session_id": session.session_id,
            "active": True,
            "codec": session.codec,
            "sample_rate": session.sample_rate,
        }


def _make_hub_core(
    tmp_path: Path,
    *,
    secret: str | None = "test-provisioning-secret-01",
    extra_sections: dict[str, Any] | None = None,
) -> HubCore:
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    cfg = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "hub.sqlite3",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": plugins_dir,
            "media_stub_mode": "deterministic",
            "provisioning_hmac_secret": secret,
            "approval_timeout_s": 1.5,
            "camera_authorized_nodes": frozenset({"node-cam-ok"}),
            "extra_sections": extra_sections or {},
        },
    )
    core = HubCore(cfg)
    core.router.register_adapter("grok-bot", _MockAdapter("grok-bot"), make_default=True)
    core.router.register_adapter("coze", _MockAdapter("coze"))
    return core


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.asynccontextmanager
async def _running_bbp_server(
    core: HubCore,
    *,
    runtime_wrapper: Any = None,
    token_validator: Any = None,
) -> AsyncIterator[str]:
    await core.startup()
    app = FastAPI()
    app.include_router(
        create_bbp_lite_router(
            runtime_wrapper if runtime_wrapper is not None else core,
            token_validator=token_validator,
        )
    )
    port = _find_free_port()
    uv_config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(uv_config)
    serve_task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            await asyncio.sleep(0.01)
        yield f"ws://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await serve_task
        await core.shutdown()


# ------------------------------------------------------------------------------
# 1. 双路径挂载、前置 401 鉴权与运行时容器兼容性
# ------------------------------------------------------------------------------


def test_bbp_lite_dual_routes_and_401_handshake_gates(tmp_path: Path) -> None:
    """验证 /v1/bbp-lite 与 /ws/bbp-lite/v1 双路由、401 拒连与容器兼容。"""
    secret = "test-prov-secret-999"
    core = _make_hub_core(tmp_path, secret=secret)
    runtime_obj = SimpleNamespace(
        core=core,
        config=core.config,
        verify_bbp_token=lambda tok, dev_id: tok == secret or tok == f"bbdt_e2e_{dev_id}_01",
    )

    app = FastAPI()
    app.include_router(create_bbp_lite_router(runtime_obj))
    client = TestClient(app)

    # 缺失 Authorization 精确在握手阶段返回 401
    for path in ("/v1/bbp-lite", "/ws/bbp-lite/v1"):
        with pytest.raises(WebSocketDenialResponse) as exc_info:
            with client.websocket_connect(path):
                pass
        assert exc_info.value.status_code == 401

    # 非 Bearer、空串、版本错误与非法令牌均返 401
    bad_headers_list = [
        {"Authorization": "Basic abcdefg"},
        {"Authorization": "Bearer    "},
        {"Authorization": "Bearer wrong-token-value"},
        {"Authorization": f"Bearer {secret}", "X-BBP-Version": "2.0"},
        {"Authorization": "Bearer bbdt_e2e_node-a_01", "X-BotBod-Device-Id": "node-b"},
    ]
    for hdrs in bad_headers_list:
        with pytest.raises(WebSocketDenialResponse) as exc_info:
            with client.websocket_connect("/ws/bbp-lite/v1", headers=hdrs):
                pass
        assert exc_info.value.status_code == 401

    # 校验脱敏审计记录存在且不泄露明文
    ledger_raw = core.config.audit_ledger_path.read_text(encoding="utf-8")
    assert "bbp_lite.ws_handshake" in ledger_raw
    assert "wrong-token-value" not in ledger_raw

    # 双路径使用合法令牌均可建连并完成注册
    for idx, path in enumerate(("/v1/bbp-lite", "/ws/bbp-lite/v1")):
        nid = f"dual-route-{idx}"
        with client.websocket_connect(
            path,
            headers={
                "Authorization": f"Bearer bbdt_e2e_{nid}_01",
                "X-BotBod-Device-Id": nid,
                "X-BBP-Version": "1.0",
            },
        ) as ws:
            ws.send_json(_build_env("device.manifest", _manifest_payload(nid)))
            # 发送无效包仅验证连接可用，未崩溃
            ws.send_text("{bad json")
            err = ws.receive_json()
            assert err["payload"]["code"] == "INVALID_JSON"


def test_bbp_lite_injected_token_validator_and_vector_contract(tmp_path: Path) -> None:
    """验证外部注入 token_validator 优先权及 16 种官方测试向量全过。"""
    core = _make_hub_core(tmp_path)
    app = FastAPI()
    app.include_router(
        create_bbp_lite_router(core, token_validator=lambda tok, _: tok == "custom-allowed-tok")
    )
    client = TestClient(app)

    with pytest.raises(WebSocketDenialResponse) as exc_info:
        with client.websocket_connect(
            "/ws/bbp-lite/v1", headers={"Authorization": "Bearer test-provisioning-secret-01"}
        ):
            pass
    assert exc_info.value.status_code == 401

    with client.websocket_connect(
        "/v1/bbp-lite", headers={"Authorization": "Bearer custom-allowed-tok"}
    ) as ws:
        ws.send_json(_build_env("device.manifest", _manifest_payload("custom-node-1")))

    # 官方 16 种合法信封 + 未知顶层扩展字段全部通过，3 组非法向量及超限汉字 guide 拦截
    for env in PRIMITIVES_VECTORS["valid_envelopes"]:
        validated = validate_bbp_envelope(env)
        assert validated["type"] == env["type"]

    for bad in PRIMITIVES_VECTORS["invalid_envelopes"]:
        with pytest.raises(BbpProtocolError):
            validate_bbp_envelope(bad["data"])

    with pytest.raises(BbpProtocolError, match="4096 UTF-8 字节"):
        validate_bbp_envelope(PRIMITIVES_VECTORS["guide_utf8_cjk_oversize"])

    # ui.card 按钮 label 与 approval.request options 超 191 UTF-8 字节红线拦截
    bad_card = _build_env(
        "ui.card",
        {
            "card_id": "c1",
            "title": "标题",
            "body": "正文",
            "urgency": "normal",
            "ttl_seconds": 60,
            "actions": [{"action_id": "ok", "label": "汉" * 64}],
        },
    )
    with pytest.raises(BbpProtocolError, match="191 UTF-8 字节"):
        validate_bbp_envelope(bad_card)

    bad_approval = _build_env(
        "approval.request",
        {
            "approval_id": str(uuid.uuid4()),
            "interaction_id": str(uuid.uuid4()),
            "nonce_token": "n" * 32,
            "bot_id": "grok-bot",
            "action": "act",
            "title": "标题",
            "summary": "摘要",
            "risk_level": "high",
            "ttl_seconds": 30,
            "expires_at_ms": 1000,
            "options": ["同意", "汉" * 64],
        },
    )
    with pytest.raises(BbpProtocolError, match="191 UTF-8 字节"):
        validate_bbp_envelope(bad_approval)


# ------------------------------------------------------------------------------
# 2. 注册门控、畸形 JSON 并发隔离、16B 音频帧与混合回合兜底
# ------------------------------------------------------------------------------


async def test_bbp_lite_registration_gate_malformed_json_and_audio_flow(tmp_path: Path) -> None:
    """验证未注册阻断、畸形 JSON 隔离、16B 二进制帧、混合占位 Opus 兜底与 Schema 对拍。"""
    core = _make_hub_core(tmp_path)
    env_validator = Draft202012Validator(ENVELOPE_SCHEMA)
    hdr_validator = Draft202012Validator(AUDIO_HEADER_SCHEMA)

    async with _running_bbp_server(core) as ws_base:
        hdr_bad = {
            "Authorization": f"Bearer {core.config.provisioning_hmac_secret}",
            "X-BotBod-Device-Id": "bbp-bad-cli",
        }
        hdr_ok = {
            "Authorization": f"Bearer {core.config.provisioning_hmac_secret}",
            "X-BotBod-Device-Id": "bbp-ok-cli",
        }

        async with (
            websockets.connect(
                f"{ws_base}/ws/bbp-lite/v1", additional_headers=hdr_bad, proxy=None
            ) as ws_bad,
            websockets.connect(
                f"{ws_base}/v1/bbp-lite", additional_headers=hdr_ok, proxy=None
            ) as ws_ok,
        ):
            # 1. 未注册先发 turn.start 必须返 DEVICE_NOT_REGISTERED
            await ws_bad.send(
                json.dumps(_build_env("turn.start", {"turn_id": "t-unreg", "modality": "text"}))
            )
            unreg_err = json.loads(await asyncio.wait_for(ws_bad.recv(), timeout=2.0))
            assert unreg_err["payload"]["code"] == "DEVICE_NOT_REGISTERED"

            # 2. 发送畸形 JSON 返回 INVALID_JSON 且连接不断，不影响正常连接
            await ws_bad.send("{bad json")
            json_err = json.loads(await asyncio.wait_for(ws_bad.recv(), timeout=2.0))
            assert json_err["payload"]["code"] == "INVALID_JSON"

            # 3. 正常连接发送带未知扩展字段的 manifest 注册
            manifest_env = _build_env(
                "device.manifest",
                _manifest_payload("bbp-ok-cli", extra={"future_hw_rev": "rev3"}),
                extra_top={"future_ext_hint": "keep-alive"},
            )
            await ws_ok.send(json.dumps(manifest_env))
            await asyncio.sleep(0.05)
            dev = await core.registry.aget_device("bbp-ok-cli")
            assert dev is not None and dev.online is True

            # 4. 正常连接发送 0 字节帧与坏魔数帧，控制通道不崩溃
            await ws_ok.send(b"")
            err_empty = json.loads(await asyncio.wait_for(ws_ok.recv(), timeout=2.0))
            assert err_empty["payload"]["code"] == "INVALID_AUDIO_FRAME"

            await ws_ok.send(b"XX" + b"\x00" * 18)
            err_bad_magic = json.loads(await asyncio.wait_for(ws_ok.recv(), timeout=2.0))
            assert err_bad_magic["payload"]["code"] == "INVALID_AUDIO_PAYLOAD"

            # 5. 纯语音 16B 二进制 PCM16LE 回合与下行 Schema/16B 帧对拍
            pcm = _synth_pcm16le(duration_ms=20)
            await ws_ok.send(
                json.dumps(
                    _build_env(
                        "turn.start",
                        {
                            "turn_id": "t-voice-1",
                            "modality": "voice",
                            "codec": "pcm16le",
                            "sample_rate": 16000,
                            "offline_queued": True,
                            "queued_at_ms": 1700000000000,
                        },
                    )
                )
            )
            ack1 = json.loads(await asyncio.wait_for(ws_ok.recv(), timeout=2.0))
            env_validator.validate(ack1)
            assert ack1["payload"]["state"] == "listening"

            bin_frame = encode_bbp_audio_frame(
                pcm,
                codec="pcm16le",
                sample_rate_hz=16000,
                channels=1,
                frame_ms=20,
                seq=0,
                timestamp_ms=0,
                end_of_stream=True,
                offline_replay=True,
            )
            await ws_ok.send(bin_frame)
            await ws_ok.send(
                json.dumps(
                    _build_env(
                        "turn.end",
                        {
                            "turn_id": "t-voice-1",
                            "reason": "button_released",
                            "total_audio_frames": 1,
                        },
                    )
                )
            )

            seen_types: list[str] = []
            got_audio = False
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                try:
                    raw_msg = await asyncio.wait_for(ws_ok.recv(), timeout=0.4)
                except TimeoutError:
                    break
                if isinstance(raw_msg, bytes):
                    parsed = parse_bbp_audio_frame(raw_msg)
                    assert parsed.header.magic == "BB"
                    assert parsed.header.flags.reserved_bits == 0
                    hdr_validator.validate(parsed.header.model_dump(mode="json"))
                    got_audio = True
                else:
                    env = json.loads(raw_msg)
                    env_validator.validate(env)
                    seen_types.append(env["type"])
                    if env["type"] == "turn.done" and got_audio:
                        break

            assert "turn.ack" in seen_types
            assert "turn.delta" in seen_types
            assert "ui.card" in seen_types
            assert "turn.done" in seen_types
            assert got_audio is True

            # 6. 混合文本回合携带 4 字节占位 Opus 帧 (b"\x01\x02\x03\x04") 必须兜底放行文本
            await ws_ok.send(
                json.dumps(
                    _build_env(
                        "turn.start",
                        {"turn_id": "t-mixed-fallback", "modality": "voice", "codec": "opus"},
                    )
                )
            )
            _ = await asyncio.wait_for(ws_ok.recv(), timeout=2.0)  # listening ack
            await ws_ok.send(
                json.dumps(
                    _build_env(
                        "turn.audio",
                        {
                            "turn_id": "t-mixed-fallback",
                            "seq": 0,
                            "encoding": "opus",
                            "data_b64": base64.b64encode(b"\x01\x02\x03\x04").decode("ascii"),
                        },
                    )
                )
            )
            await ws_ok.send(
                json.dumps(
                    _build_env(
                        "turn.text",
                        {
                            "turn_id": "t-mixed-fallback",
                            "text": "混合文本兜底测试",
                            "role": "user",
                        },
                    )
                )
            )
            await ws_ok.send(
                json.dumps(
                    _build_env(
                        "turn.end",
                        {
                            "turn_id": "t-mixed-fallback",
                            "reason": "complete",
                            "total_audio_frames": 1,
                        },
                    )
                )
            )
            ack_mixed = json.loads(await asyncio.wait_for(ws_ok.recv(), timeout=2.0))
            assert ack_mixed["type"] == "turn.ack"
            assert ack_mixed["payload"]["accepted"] is True

            # 消费完后续输出以便下一段洁净测试
            while True:
                try:
                    raw_msg = await asyncio.wait_for(ws_ok.recv(), timeout=0.3)
                except TimeoutError:
                    break
                if isinstance(raw_msg, str):
                    env_validator.validate(json.loads(raw_msg))

            # 7. 纯语音无文本携带坏 Opus 占位帧必须严格拒收返回媒体错误帧
            await ws_ok.send(
                json.dumps(
                    _build_env(
                        "turn.start",
                        {"turn_id": "t-pure-bad-voice", "modality": "voice", "codec": "opus"},
                    )
                )
            )
            _ = await asyncio.wait_for(ws_ok.recv(), timeout=2.0)
            await ws_ok.send(
                encode_bbp_audio_frame(b"\x01\x02\x03\x04", codec="opus", end_of_stream=True)
            )
            await ws_ok.send(
                json.dumps(
                    _build_env(
                        "turn.end",
                        {
                            "turn_id": "t-pure-bad-voice",
                            "reason": "button_released",
                            "total_audio_frames": 1,
                        },
                    )
                )
            )
            media_err = json.loads(await asyncio.wait_for(ws_ok.recv(), timeout=2.0))
            assert media_err["type"] == "error"
            err_code = media_err["payload"]["code"]
            assert "AUDIO" in err_code or "MEDIA" in err_code

            # 8. 保留位非零帧与超 16384 B 载荷帧均被拒收，且控制通道不断开
            bad_reserved = bytearray(encode_bbp_audio_frame(b"\x11\x22", codec="pcm16le"))
            bad_reserved[2] = bad_reserved[2] | 0x04
            await ws_ok.send(bytes(bad_reserved))
            err_res = json.loads(await asyncio.wait_for(ws_ok.recv(), timeout=2.0))
            assert err_res["type"] == "error"

            oversize_hdr = bytearray(encode_bbp_audio_frame(b"\x11" * 16, codec="pcm16le"))
            struct.pack_into(">H", oversize_hdr, 6, 16385)
            await ws_ok.send(bytes(oversize_hdr))
            err_over = json.loads(await asyncio.wait_for(ws_ok.recv(), timeout=2.0))
            assert err_over["type"] == "error"


# ------------------------------------------------------------------------------
# 3. 取消零派发、孤立 turn.end、bot.switch 与物理审批/设备反控全链路
# ------------------------------------------------------------------------------


async def test_bbp_lite_cancel_orphan_end_and_bot_switch(tmp_path: Path) -> None:
    """验证 LISTENING 取消零派发补充 ui.state(idle)、孤立 turn.end 与 bot.switch。"""
    core = _make_hub_core(tmp_path)
    grok_adapter = core.router.loaded_plugins["grok-bot"].proxy.adapter

    async with _running_bbp_server(core) as ws_base:
        hdrs = {
            "Authorization": f"Bearer {core.config.provisioning_hmac_secret}",
            "X-BotBod-Device-Id": "bbp-ctrl-01",
        }
        async with websockets.connect(
            f"{ws_base}/ws/bbp-lite/v1", additional_headers=hdrs, proxy=None
        ) as ws:
            manifest_env = _build_env("device.manifest", _manifest_payload("bbp-ctrl-01"))
            await ws.send(json.dumps(manifest_env))
            await asyncio.sleep(0.05)

            # 1. idle 态发送孤立 turn.end 精确返回 INVALID_STATE_TRANSITION
            await ws.send(
                json.dumps(
                    _build_env(
                        "turn.end",
                        {"turn_id": "t-orphan", "reason": "complete", "total_audio_frames": 0},
                    )
                )
            )
            orphan_err = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert orphan_err["payload"]["code"] == CoreErrorCode.INVALID_STATE_TRANSITION.value
            assert core.state_machine.get_state("bbp-ctrl-01") == TerminalState.IDLE

            # 2. turn.start 后立即 turn.cancel：零派发 + turn.done(cancelled) + ui.state(idle)
            before_count = len(grok_adapter.dispatched)
            await ws.send(
                json.dumps(
                    _build_env(
                        "turn.start",
                        {"turn_id": "t-cancel-01", "modality": "voice"},
                    )
                )
            )
            _ = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))  # listening ack

            await ws.send(
                json.dumps(
                    _build_env(
                        "turn.cancel",
                        {"turn_id": "t-cancel-01", "reason": "user_interrupt"},
                    )
                )
            )
            done_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            state_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert done_msg["type"] == "turn.done"
            assert done_msg["payload"]["finish_reason"] == "cancelled"
            assert state_msg["type"] == "ui.state"
            assert state_msg["payload"] == {"widget_id": "terminal_state", "state": "idle"}
            assert len(grok_adapter.dispatched) == before_count

            # 3. bot.switch 成功与 BOT_NOT_FOUND 失败
            await ws.send(
                json.dumps(
                    _build_env("bot.switch", {"direction": "request", "target_bot_id": "coze"})
                )
            )
            sw_ok = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert sw_ok["payload"]["ok"] is True
            assert sw_ok["payload"]["active_bot_id"] == "coze"

            await ws.send(
                json.dumps(
                    _build_env(
                        "bot.switch",
                        {"direction": "request", "target_bot_id": "no-such-bot"},
                    )
                )
            )
            sw_bad = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert sw_bad["payload"]["ok"] is False
            assert "BOT_NOT_FOUND" in sw_bad["payload"]["error"]


async def test_bbp_lite_approval_security_and_disconnect_fail_closed(tmp_path: Path) -> None:
    """验证审批防重放/跨节点/超时/未知ID/断线闭锁、重连即时恢复及 device.invoke。"""
    core = _make_hub_core(tmp_path)

    async with _running_bbp_server(core) as ws_base:
        hdr_a = {
            "Authorization": f"Bearer {core.config.provisioning_hmac_secret}",
            "X-BotBod-Device-Id": "node-cam-ok",
        }
        hdr_b = {
            "Authorization": f"Bearer {core.config.provisioning_hmac_secret}",
            "X-BotBod-Device-Id": "node-b-hijack",
        }

        async with (
            websockets.connect(
                f"{ws_base}/ws/bbp-lite/v1", additional_headers=hdr_a, proxy=None
            ) as ws_a,
            websockets.connect(
                f"{ws_base}/ws/bbp-lite/v1", additional_headers=hdr_b, proxy=None
            ) as ws_b,
        ):
            await ws_a.send(
                json.dumps(
                    _build_env(
                        "device.manifest",
                        _manifest_payload(
                            "node-cam-ok",
                            extra={"sensors": ["temperature", "battery"]},
                        ),
                    )
                )
            )
            await ws_b.send(
                json.dumps(_build_env("device.manifest", _manifest_payload("node-b-hijack")))
            )
            await asyncio.sleep(0.05)

            # 1. idle 态提交未知 approval_id 返回 APPROVAL_NOT_FOUND
            await ws_b.send(
                json.dumps(
                    _build_env(
                        "approval.decision",
                        {
                            "approval_id": str(uuid.uuid4()),
                            "interaction_id": str(uuid.uuid4()),
                            "nonce_token": "n" * 32,
                            "decision": "approve",
                            "source": "touch_screen",
                            "decided_at_ms": int(time.time() * 1000),
                        },
                    )
                )
            )
            err_unknown = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=2.0))
            assert err_unknown["payload"]["code"] == "APPROVAL_NOT_FOUND"

            # 2. node-cam-ok 接收审批，node-b-hijack 跨节点劫持被拒，随后 node-cam-ok 同意并防重放
            ask_task = asyncio.create_task(
                core.mcp_ask_approval(
                    node_id="node-cam-ok",
                    bot_id="grok-bot",
                    action="deploy_release",
                    title="发布审批",
                    summary="确认向生产环境推送版本",
                    risk_level="high",
                    timeout_seconds=5.0,
                    options=("批准发布", "拒绝发布"),
                )
            )
            req_env = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=2.0))
            assert req_env["type"] == "approval.request"
            req_p = req_env["payload"]

            # 跨节点窃取提交
            await ws_b.send(
                json.dumps(
                    _build_env(
                        "approval.decision",
                        {
                            "approval_id": req_p["approval_id"],
                            "interaction_id": req_p["interaction_id"],
                            "nonce_token": req_p["nonce_token"],
                            "decision": "approve",
                            "source": "touch_screen",
                            "decided_at_ms": int(time.time() * 1000),
                        },
                    )
                )
            )
            mismatch_err = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=2.0))
            assert mismatch_err["payload"]["code"] == "APPROVAL_NODE_MISMATCH"

            # 原设备合法同意（多选项审批需指定合法选项索引）
            await ws_a.send(
                json.dumps(
                    _build_env(
                        "approval.decision",
                        {
                            "approval_id": req_p["approval_id"],
                            "interaction_id": req_p["interaction_id"],
                            "nonce_token": req_p["nonce_token"],
                            "decision": "approve",
                            "source": "physical_button",
                            "selected_option_index": 0,
                            "decided_at_ms": req_p["expires_at_ms"] - 100,
                        },
                    )
                )
            )
            ask_res = await ask_task
            assert ask_res.decision == "approve"

            # 重放同 approval_id/nonce_token 必须拒绝
            await ws_a.send(
                json.dumps(
                    _build_env(
                        "approval.decision",
                        {
                            "approval_id": req_p["approval_id"],
                            "interaction_id": req_p["interaction_id"],
                            "nonce_token": req_p["nonce_token"],
                            "decision": "approve",
                            "source": "physical_button",
                            "decided_at_ms": req_p["expires_at_ms"] - 50,
                        },
                    )
                )
            )
            replay_err = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=2.0))
            assert replay_err["payload"]["code"] in {"APPROVAL_ALREADY_RESOLVED", "REPLAY_DETECTED"}

            # 3. decided_at_ms > expires_at_ms 触发超时故障闭锁
            ask_timeout_task = asyncio.create_task(
                core.mcp_ask_approval(
                    node_id="node-cam-ok",
                    bot_id="grok-bot",
                    action="sync_data",
                    title="超时审批",
                    summary="验证客户端超时闭锁",
                    risk_level="medium",
                    timeout_seconds=5.0,
                )
            )
            req2_env = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=2.0))
            req2_p = req2_env["payload"]
            await ws_a.send(
                json.dumps(
                    _build_env(
                        "approval.decision",
                        {
                            "approval_id": req2_p["approval_id"],
                            "interaction_id": req2_p["interaction_id"],
                            "nonce_token": req2_p["nonce_token"],
                            "decision": "approve",
                            "source": "touch_screen",
                            "decided_at_ms": req2_p["expires_at_ms"] + 500,
                        },
                    )
                )
            )
            timeout_err = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=2.0))
            assert timeout_err["payload"]["code"] == "APPROVAL_TIMEOUT"
            res_timeout = await ask_timeout_task
            assert res_timeout.decision == "timeout"
            assert res_timeout.fail_closed is True

            # 4. device.invoke / device.result 解除 mcp_read_sensors 阻塞
            sensor_task = asyncio.create_task(
                core.mcp_read_sensors(
                    node_id="node-cam-ok",
                    bot_id="grok-bot",
                    sensor_names=("temperature",),
                )
            )
            inv_env = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=2.0))
            assert inv_env["type"] == "device.invoke"
            await ws_a.send(
                json.dumps(
                    _build_env(
                        "device.result",
                        {
                            "invoke_id": inv_env["payload"]["invoke_id"],
                            "ok": True,
                            "payload": {"temperature": 25.2},
                        },
                    )
                )
            )
            sensor_res = await sensor_task
            assert sensor_res["temperature"] == 25.2

            # 5. 审批等待中强制断连触发 fail_close_node，且同 node_id 立即重连可用
            ask_dc_task = asyncio.create_task(
                core.mcp_ask_approval(
                    node_id="node-cam-ok",
                    bot_id="grok-bot",
                    action="op_dc",
                    title="断连测试",
                    summary="断连即闭锁",
                    risk_level="critical",
                    timeout_seconds=10.0,
                )
            )
            _ = await asyncio.wait_for(ws_a.recv(), timeout=2.0)

        dc_res = await asyncio.wait_for(ask_dc_task, timeout=2.0)
        assert dc_res.fail_closed is True
        await asyncio.sleep(0.05)
        dev_off = await core.registry.aget_device("node-cam-ok")
        assert dev_off is not None and dev_off.online is False

        # 同 node_id 立即重连立即可用，且审批 deny 与 ui.state 上行回传生效
        async with websockets.connect(
            f"{ws_base}/ws/bbp-lite/v1", additional_headers=hdr_a, proxy=None
        ) as ws_re:
            await ws_re.send(
                json.dumps(_build_env("device.manifest", _manifest_payload("node-cam-ok")))
            )
            await asyncio.sleep(0.05)
            dev_re = await core.registry.aget_device("node-cam-ok")
            assert dev_re is not None and dev_re.online is True

            await ws_re.send(
                json.dumps(
                    _build_env(
                        "ui.state",
                        {"card_id": "card-ui-1", "state": "interacted", "selected_action_id": "ok"},
                    )
                )
            )
            ask_deny_task = asyncio.create_task(
                core.mcp_ask_approval(
                    node_id="node-cam-ok",
                    bot_id="grok-bot",
                    action="op_deny",
                    title="拒绝测试",
                    summary="验证物理拒绝闭环",
                    risk_level="high",
                    timeout_seconds=5.0,
                )
            )
            deny_req = json.loads(await asyncio.wait_for(ws_re.recv(), timeout=2.0))
            deny_p = deny_req["payload"]
            await ws_re.send(
                json.dumps(
                    _build_env(
                        "approval.decision",
                        {
                            "approval_id": deny_p["approval_id"],
                            "interaction_id": deny_p["interaction_id"],
                            "nonce_token": deny_p["nonce_token"],
                            "decision": "deny",
                            "source": "touch_screen",
                            "decided_at_ms": deny_p["expires_at_ms"] - 10,
                        },
                    )
                )
            )
            deny_res = await ask_deny_task
            assert deny_res.approved is False
            assert deny_res.decision == "deny"


# ------------------------------------------------------------------------------
# 4. 默认拒绝鉴权、M3-1 真实联调防越权/吊销与无文本 mixed 坏 Opus 拦截
# ------------------------------------------------------------------------------


def test_bbp_lite_fail_closed_under_empty_and_configured_secret(tmp_path: Path) -> None:
    """验证默认空密钥及显式密钥下非黑名单随机串与伪造前缀全返 401，仅真密钥与白名单放行。"""
    forged_cases = [
        ("arbitrary-attacker-token-123", {}),
        ("totally-wrong-hacker-token", {}),
        ("dev_local_token", {}),
        ("bbdt_forged_hacker_token", {}),
        ("bbp_fake_token", {}),
        ("bb_forged_123", {}),
        ("eyJforgedjwt.payload.sig", {}),
        ("bbdt_e2e_node-a_01", {"X-BotBod-Device-Id": "node-a"}),
    ]

    # 场景 A：默认空密钥（provisioning_hmac_secret=None）下全量默认拒绝
    core_empty = _make_hub_core(tmp_path / "empty_sec", secret=None)
    app_empty = FastAPI()
    app_empty.include_router(create_bbp_lite_router(core_empty))
    client_empty = TestClient(app_empty)

    for path in ("/v1/bbp-lite", "/ws/bbp-lite/v1"):
        for tok, extra_hdrs in forged_cases:
            hdrs = {"Authorization": f"Bearer {tok}", **extra_hdrs}
            with pytest.raises(WebSocketDenialResponse) as exc_info:
                with client_empty.websocket_connect(path, headers=hdrs):
                    pass
            assert exc_info.value.status_code == 401

    # 场景 B：配置显式引导密钥后，伪造串全返 401，仅真实密钥可建连
    real_secret = "real-provisioning-secret-99"
    core_sec = _make_hub_core(tmp_path / "with_sec", secret=real_secret)
    app_sec = FastAPI()
    app_sec.include_router(create_bbp_lite_router(core_sec))
    client_sec = TestClient(app_sec)

    for tok, extra_hdrs in forged_cases:
        hdrs = {"Authorization": f"Bearer {tok}", **extra_hdrs}
        with pytest.raises(WebSocketDenialResponse) as exc_info:
            with client_sec.websocket_connect("/ws/bbp-lite/v1", headers=hdrs):
                pass
        assert exc_info.value.status_code == 401

    with client_sec.websocket_connect(
        "/ws/bbp-lite/v1",
        headers={"Authorization": f"Bearer {real_secret}", "X-BotBod-Device-Id": "sec-node-1"},
    ) as ws_ok:
        ws_ok.send_text("{bad json")
        err = ws_ok.receive_json()
        assert err["payload"]["code"] == "INVALID_JSON"

    # 场景 C：未配置引导密钥时，仅静态白名单及匹配绑定的设备放行
    core_wl = _make_hub_core(
        tmp_path / "whitelist",
        secret=None,
        extra_sections={
            "gateways": {
                "bbp_lite": {
                    "allowed_tokens": [
                        "static-wl-token-alpha",
                        {"token": "bound-wl-token-beta", "device_id": "wl-node-beta"},
                    ]
                }
            }
        },
    )
    app_wl = FastAPI()
    app_wl.include_router(create_bbp_lite_router(core_wl))
    client_wl = TestClient(app_wl)

    with pytest.raises(WebSocketDenialResponse) as exc_out:
        with client_wl.websocket_connect(
            "/ws/bbp-lite/v1", headers={"Authorization": "Bearer outsider-token-xyz"}
        ):
            pass
    assert exc_out.value.status_code == 401

    with pytest.raises(WebSocketDenialResponse) as exc_mismatch:
        with client_wl.websocket_connect(
            "/ws/bbp-lite/v1",
            headers={
                "Authorization": "Bearer bound-wl-token-beta",
                "X-BotBod-Device-Id": "wl-node-evil",
            },
        ):
            pass
    assert exc_mismatch.value.status_code == 401

    with client_wl.websocket_connect(
        "/ws/bbp-lite/v1", headers={"Authorization": "Bearer static-wl-token-alpha"}
    ) as ws_wl_a:
        ws_wl_a.send_text("{bad json")
        assert ws_wl_a.receive_json()["payload"]["code"] == "INVALID_JSON"

    with client_wl.websocket_connect(
        "/ws/bbp-lite/v1",
        headers={
            "Authorization": "Bearer bound-wl-token-beta",
            "X-BotBod-Device-Id": "wl-node-beta",
        },
    ) as ws_wl_b:
        ws_wl_b.send_text("{bad json")
        assert ws_wl_b.receive_json()["payload"]["code"] == "INVALID_JSON"


def test_bbp_lite_m3_1_provisioning_integration_cross_device_and_revocation(
    tmp_path: Path,
) -> None:
    """挂载真实 M3-1 配网与 BBP-Lite 路由，验证真令牌放行、跨设备盗用、刷新冒充、吊销及清单劫持。"""
    bootstrap_secret = "m3-1-bbp-bootstrap-secret"
    core = _make_hub_core(tmp_path, secret=bootstrap_secret)
    app = FastAPI()
    app.include_router(create_provisioning_router(core))
    app.include_router(create_bbp_lite_router(core))

    with TestClient(app) as client:
        mint_resp = client.post(
            "/device_token/mint",
            headers={"Authorization": f"Bearer {bootstrap_secret}"},
            json={"device_id": "dev-alpha"},
        )
        assert mint_resp.status_code == 200
        minted = mint_resp.json()
        token_a = minted["access_token"]
        refresh_a = minted["refresh_token"]

        # 1. 真令牌 + 匹配设备标识放行并注册成功
        with client.websocket_connect(
            "/ws/bbp-lite/v1",
            headers={
                "Authorization": f"Bearer {token_a}",
                "X-BotBod-Device-Id": "dev-alpha",
            },
        ) as ws_ok:
            ws_ok.send_json(_build_env("device.manifest", _manifest_payload("dev-alpha")))
            ws_ok.send_text("{bad json")
            assert ws_ok.receive_json()["payload"]["code"] == "INVALID_JSON"

        # 2. 跨设备盗用必须立即拒绝返回 401（绝不回退到引导密钥）
        with pytest.raises(WebSocketDenialResponse) as exc_cross:
            with client.websocket_connect(
                "/ws/bbp-lite/v1",
                headers={
                    "Authorization": f"Bearer {token_a}",
                    "X-BotBod-Device-Id": "dev-beta",
                },
            ):
                pass
        assert exc_cross.value.status_code == 401

        # 3. 使用 refresh_token 冒充接入返回 401
        with pytest.raises(WebSocketDenialResponse) as exc_ref:
            with client.websocket_connect(
                "/ws/bbp-lite/v1",
                headers={
                    "Authorization": f"Bearer {refresh_a}",
                    "X-BotBod-Device-Id": "dev-alpha",
                },
            ):
                pass
        assert exc_ref.value.status_code == 401

        # 4. 吊销访问令牌后重连返回 401（并验证内存缓存绝不存放明文令牌键）
        token_svc = get_or_create_token_service(core)
        assert token_a not in token_svc._access_tokens
        assert token_svc.revoke_device_tokens("dev-alpha") >= 1
        with pytest.raises(WebSocketDenialResponse) as exc_rev:
            with client.websocket_connect(
                "/ws/bbp-lite/v1",
                headers={
                    "Authorization": f"Bearer {token_a}",
                    "X-BotBod-Device-Id": "dev-alpha",
                },
            ):
                pass
        assert exc_rev.value.status_code == 401

        # 5. 无设备头建连后尝试在 device.manifest 中冒充异名节点，必须返 DEVICE_ID_MISMATCH
        mint_gamma = client.post(
            "/device_token/mint",
            headers={"Authorization": f"Bearer {bootstrap_secret}"},
            json={"device_id": "dev-gamma"},
        )
        assert mint_gamma.status_code == 200
        token_gamma = mint_gamma.json()["access_token"]

        with client.websocket_connect(
            "/ws/bbp-lite/v1",
            headers={"Authorization": f"Bearer {token_gamma}"},
        ) as ws_unbound:
            ws_unbound.send_json(_build_env("device.manifest", _manifest_payload("dev-evil")))
            err_mismatch = ws_unbound.receive_json()
            assert err_mismatch["type"] == "error"
            assert err_mismatch["payload"]["code"] == "DEVICE_ID_MISMATCH"


async def test_bbp_lite_mixed_without_text_rejects_bad_opus(tmp_path: Path) -> None:
    """验证声明 mixed 但无有效文本时，坏 Opus 必须返回 INVALID_AUDIO_PAYLOAD 且状态机归零。"""
    core = _make_hub_core(tmp_path)

    async with _running_bbp_server(core) as ws_base:
        hdrs = {
            "Authorization": f"Bearer {core.config.provisioning_hmac_secret}",
            "X-BotBod-Device-Id": "bbp-mixed-bad",
        }
        async with websockets.connect(
            f"{ws_base}/ws/bbp-lite/v1", additional_headers=hdrs, proxy=None
        ) as ws:
            await ws.send(
                json.dumps(_build_env("device.manifest", _manifest_payload("bbp-mixed-bad")))
            )
            await asyncio.sleep(0.05)

            # 用例 1：声明 mixed 但未发送任何 turn.text，仅发送坏 Opus 帧
            await ws.send(
                json.dumps(
                    _build_env(
                        "turn.start",
                        {"turn_id": "t-mixed-no-text", "modality": "mixed", "codec": "opus"},
                    )
                )
            )
            ack1 = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert ack1["type"] == "turn.ack"

            await ws.send(
                encode_bbp_audio_frame(b"\x01\x02\x03\x04", codec="opus", end_of_stream=True)
            )
            await ws.send(
                json.dumps(
                    _build_env(
                        "turn.end",
                        {
                            "turn_id": "t-mixed-no-text",
                            "reason": "complete",
                            "total_audio_frames": 1,
                        },
                    )
                )
            )
            err1 = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert err1["type"] == "error"
            assert err1["payload"]["code"] == "INVALID_AUDIO_PAYLOAD"
            assert core.state_machine.get_state("bbp-mixed-bad") == TerminalState.IDLE

            # 用例 2：声明 mixed 仅发送纯空白 turn.text，随后发送坏 Opus 帧同样拒收
            await ws.send(
                json.dumps(
                    _build_env(
                        "turn.start",
                        {"turn_id": "t-mixed-blank-text", "modality": "mixed", "codec": "opus"},
                    )
                )
            )
            ack2 = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert ack2["type"] == "turn.ack"

            await ws.send(
                json.dumps(
                    _build_env(
                        "turn.text",
                        {"turn_id": "t-mixed-blank-text", "text": "   \t\n", "role": "user"},
                    )
                )
            )
            await ws.send(
                encode_bbp_audio_frame(b"\x01\x02\x03\x04", codec="opus", end_of_stream=True)
            )
            await ws.send(
                json.dumps(
                    _build_env(
                        "turn.end",
                        {
                            "turn_id": "t-mixed-blank-text",
                            "reason": "complete",
                            "total_audio_frames": 1,
                        },
                    )
                )
            )
            err2 = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert err2["type"] == "error"
            assert err2["payload"]["code"] == "INVALID_AUDIO_PAYLOAD"
            assert core.state_machine.get_state("bbp-mixed-bad") == TerminalState.IDLE


async def test_bbp_lite_blank_text_rejected_vs_empty_voice_cancel(tmp_path: Path) -> None:
    """验证显式纯空白 turn.text 返 INVALID_TURN_CONTEXT 并复位，空语音取消仍平滑返回 empty_turn。"""
    core = _make_hub_core(tmp_path)
    grok_adapter = core.router.loaded_plugins["grok-bot"].proxy.adapter

    async with _running_bbp_server(core) as ws_base:
        hdrs = {
            "Authorization": f"Bearer {core.config.provisioning_hmac_secret}",
            "X-BotBod-Device-Id": "bbp-blank-text",
        }
        async with websockets.connect(
            f"{ws_base}/ws/bbp-lite/v1", additional_headers=hdrs, proxy=None
        ) as ws:
            await ws.send(
                json.dumps(_build_env("device.manifest", _manifest_payload("bbp-blank-text")))
            )
            await asyncio.sleep(0.05)

            # 1. 显式纯空白 turn.text 必须拦截报 INVALID_TURN_CONTEXT，零适配器派发，状态归零
            before_dispatched = len(grok_adapter.dispatched)
            await ws.send(
                json.dumps(
                    _build_env("turn.start", {"turn_id": "t-blank-text", "modality": "text"})
                )
            )
            ack1 = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert ack1["type"] == "turn.ack"

            await ws.send(
                json.dumps(
                    _build_env(
                        "turn.text",
                        {"turn_id": "t-blank-text", "text": "   \t\n  ", "role": "user"},
                    )
                )
            )
            await ws.send(
                json.dumps(
                    _build_env(
                        "turn.end",
                        {"turn_id": "t-blank-text", "reason": "complete", "total_audio_frames": 0},
                    )
                )
            )
            err_frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert err_frame["type"] == "error"
            assert err_frame["payload"]["code"] == "INVALID_TURN_CONTEXT"
            assert err_frame["payload"]["turn_id"] == "t-blank-text"
            assert len(grok_adapter.dispatched) == before_dispatched
            assert core.state_machine.get_state("bbp-blank-text") == TerminalState.IDLE

            # 2. 纯语音空按松开取消（未发 turn.text 且无音频）保留原有 empty_turn 平滑取消
            await ws.send(
                json.dumps(
                    _build_env("turn.start", {"turn_id": "t-empty-voice", "modality": "voice"})
                )
            )
            ack2 = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert ack2["type"] == "turn.ack"
            await ws.send(
                json.dumps(
                    _build_env(
                        "turn.end",
                        {
                            "turn_id": "t-empty-voice",
                            "reason": "button_released",
                            "total_audio_frames": 0,
                        },
                    )
                )
            )
            done_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert done_msg["type"] == "turn.done"
            assert done_msg["payload"]["finish_reason"] == "completed"
            assert done_msg["payload"]["final_text"] == ""
            assert len(grok_adapter.dispatched) == before_dispatched
            # 消费可能伴随 cancel_turn 下发的 ui.state(idle)
            try:
                maybe_idle = json.loads(await asyncio.wait_for(ws.recv(), timeout=0.3))
                assert maybe_idle["type"] == "ui.state"
            except TimeoutError:
                pass
            assert core.state_machine.get_state("bbp-blank-text") == TerminalState.IDLE

            # 3. 随后正常文本回合仍可正常派发并收到回复
            await ws.send(
                json.dumps(
                    _build_env("turn.start", {"turn_id": "t-valid-after", "modality": "text"})
                )
            )
            _ = await asyncio.wait_for(ws.recv(), timeout=2.0)
            await ws.send(
                json.dumps(
                    _build_env(
                        "turn.text",
                        {"turn_id": "t-valid-after", "text": "恢复正常文本", "role": "user"},
                    )
                )
            )
            await ws.send(
                json.dumps(
                    _build_env(
                        "turn.end",
                        {"turn_id": "t-valid-after", "reason": "complete", "total_audio_frames": 0},
                    )
                )
            )
            ack3 = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert ack3["type"] == "turn.ack"
            assert ack3["payload"]["accepted"] is True
            assert len(grok_adapter.dispatched) == before_dispatched + 1


async def test_bbp_lite_auth_window_buffers_target_events_without_cross_device_leak(
    tmp_path: Path,
) -> None:
    """验证建连后注册前窗口事件不丢失、FIFO 保序投递且严防跨设备或匿名广播泄露。"""
    core = _make_hub_core(tmp_path)
    await core.startup()
    try:
        sent_frames: list[dict[str, Any]] = []
        seq_counter = 0

        def _next_seq() -> int:
            nonlocal seq_counter
            val = seq_counter
            seq_counter += 1
            return val

        async def _send_json(data: dict[str, Any]) -> None:
            sent_frames.append(data)

        async def _send_bytes(data: bytes) -> None:
            del data

        async def _on_registered(node_id: str) -> None:
            del node_id

        translator = BbpLiteTranslator(
            core=core,
            auth_device_id="win-node-01",
            send_json=_send_json,
            send_bytes=_send_bytes,
            next_seq=_next_seq,
            on_registered=_on_registered,
        )

        # 注册完成前到达的目标设备事件应暂存，跨设备及广播事件应被严格拦截
        await translator.handle_outbound_event(
            HubEvent(
                event_type="text_delta",
                node_id="other-node-99",
                bot_id="grok-bot",
                payload={"text": "跨设备泄露内容", "final": True},
            )
        )
        await translator.handle_outbound_event(
            HubEvent(
                event_type="text_delta",
                node_id=None,
                bot_id="grok-bot",
                payload={"text": "匿名广播内容", "final": True},
            )
        )
        await translator.handle_outbound_event(
            HubEvent(
                event_type="text_delta",
                node_id="win-node-01",
                bot_id="grok-bot",
                payload={"text": "窗口消息1", "final": False},
            )
        )
        await translator.handle_outbound_event(
            HubEvent(
                event_type="text_delta",
                node_id="win-node-01",
                bot_id="grok-bot",
                payload={"text": "窗口消息2", "final": True},
            )
        )
        assert sent_frames == []

        # 发送 device.manifest 完成注册后立即按 FIFO 顺序投递目标设备事件
        await translator.handle_inbound_envelope(
            _build_env("device.manifest", _manifest_payload("win-node-01"))
        )
        deltas = [f["payload"]["text_delta"] for f in sent_frames if f["type"] == "turn.delta"]
        assert deltas == ["窗口消息1", "窗口消息2"]
        assert "跨设备泄露内容" not in json.dumps(sent_frames, ensure_ascii=False)
        assert "匿名广播内容" not in json.dumps(sent_frames, ensure_ascii=False)

        # 真实 WebSocket 注册异步窗口竞争测试：register_device 慢速落库期间到达的事件不丢失
        orig_register = core.register_device
        reg_entered = asyncio.Event()
        reg_proceed = asyncio.Event()

        async def _slow_register_device(reg_input: Any, **kwargs: Any) -> Any:
            if reg_input.node_id == "win-ws-race":
                reg_entered.set()
                await reg_proceed.wait()
            return await orig_register(reg_input, **kwargs)

        core.register_device = _slow_register_device  # type: ignore[method-assign]
        try:
            async with _running_bbp_server(core) as ws_base:
                hdrs = {
                    "Authorization": f"Bearer {core.config.provisioning_hmac_secret}",
                    "X-BotBod-Device-Id": "win-ws-race",
                }
                async with websockets.connect(
                    f"{ws_base}/ws/bbp-lite/v1", additional_headers=hdrs, proxy=None
                ) as ws:
                    await ws.send(
                        json.dumps(_build_env("device.manifest", _manifest_payload("win-ws-race")))
                    )
                    await asyncio.wait_for(reg_entered.wait(), timeout=2.0)

                    # 注册尚未完成（translator.node_id 仍为 None）时投递目标事件与无关设备事件
                    core.event_bus.publish(
                        HubEvent(
                            event_type="text_delta",
                            node_id="win-ws-race",
                            bot_id="grok-bot",
                            payload={"text": "竞态窗口不丢失消息", "final": True},
                        )
                    )
                    core.event_bus.publish(
                        HubEvent(
                            event_type="text_delta",
                            node_id="win-ws-other",
                            bot_id="grok-bot",
                            payload={"text": "竞态跨设备越权消息", "final": True},
                        )
                    )
                    await asyncio.sleep(0.05)
                    reg_proceed.set()

                    received = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                    assert received["type"] == "turn.delta"
                    assert received["payload"]["text_delta"] == "竞态窗口不丢失消息"
        finally:
            core.register_device = orig_register  # type: ignore[method-assign]
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_downlink_real_mp3_decodes_via_ffmpeg_even_with_stub_tts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0 通用修复：即便中枢处于默认离线桩 TTS，带真实 MP3 帧头仍走 ffmpeg 真解码。"""
    from botbod_hub.media import providers as media_providers

    core = _make_hub_core(tmp_path)
    await core.startup()
    try:
        # 明确核实当前中枢处于默认离线桩模式（无真实本地 TTS 引擎）
        assert core._has_real_tts_engine() is False

        sent_bytes: list[bytes] = []
        seq_counter = 0

        def _next_seq() -> int:
            nonlocal seq_counter
            val = seq_counter
            seq_counter += 1
            return val

        async def _send_json(_data: dict[str, Any]) -> None:
            return None

        async def _send_bytes(raw: bytes) -> None:
            sent_bytes.append(raw)

        async def _on_registered(_node_id: str) -> None:
            return None

        translator = BbpLiteTranslator(
            core=core,
            auth_device_id="node-mp3-01",
            send_json=_send_json,
            send_bytes=_send_bytes,
            next_seq=_next_seq,
            on_registered=_on_registered,
        )
        await translator.handle_inbound_envelope(
            _build_env("device.manifest", _manifest_payload("node-mp3-01"))
        )

        ffmpeg_calls: list[tuple[bytes, str, int, int]] = []
        expected_pcm = b"\x11\x22" * 160

        async def _fake_decode_ffmpeg(
            raw_audio: bytes,
            *,
            input_format: str = "mp3",
            sample_rate_hz: int = 16000,
            channels: int = 1,
        ) -> bytes:
            ffmpeg_calls.append((raw_audio, input_format, sample_rate_hz, channels))
            return expected_pcm

        monkeypatch.setattr(media_providers, "find_ffmpeg_binary", lambda: "/usr/bin/ffmpeg")
        monkeypatch.setattr(media_providers, "decode_audio_with_ffmpeg", _fake_decode_ffmpeg)

        # 1. 带 ID3 头和 0xFF 0xFB 同步字的真实 MP3 必须进入 ffmpeg 解码
        for sample in (b"ID3\x03\x00\x00\x00\x00\x00\x00fake-mp3", b"\xff\xfb\x90\x00fake-sync"):
            sent_bytes.clear()
            ffmpeg_calls.clear()
            await translator.handle_outbound_event(
                HubEvent(
                    event_type="tts_audio",
                    node_id="node-mp3-01",
                    bot_id="grok-bot",
                    payload={
                        "mime_type": "audio/mpeg",
                        "chunk_b64": base64.b64encode(sample).decode("ascii"),
                        "final": True,
                    },
                )
            )
            assert len(ffmpeg_calls) == 1
            assert ffmpeg_calls[0][1] == "mp3"
            assert ffmpeg_calls[0][2] == translator._preferred_rate_hz
            assert len(sent_bytes) == 1
            decoded = parse_bbp_audio_frame(sent_bytes[0])
            assert decoded.header.codec == "pcm16le"
            assert decoded.payload == expected_pcm

        # 2. 不具备 MP3 帧头特征的离线桩伪载荷必须被帧头快检短路，绝不调用 ffmpeg
        sent_bytes.clear()
        ffmpeg_calls.clear()
        await translator.handle_outbound_event(
            HubEvent(
                event_type="tts_audio",
                node_id="node-mp3-01",
                bot_id="grok-bot",
                payload={
                    "mime_type": "audio/mpeg",
                    "chunk_b64": base64.b64encode(b"NOT_MP3_STUB_PAYLOAD").decode("ascii"),
                    "final": True,
                },
            )
        )
        assert ffmpeg_calls == []
        assert len(sent_bytes) >= 1

        # 3. 多片 MP3（> 24 KiB，第 2 片开头非帧头魔数）必须完整聚合后再调用 1 次 ffmpeg 真解码
        sent_bytes.clear()
        ffmpeg_calls.clear()
        chunk_a = b"ID3\x04\x00\x00\x00\x00\x00\x00" + (b"\xaa" * 24576)
        chunk_b = b"\x6b\x0d\xa8\xc2" + (b"\xbb" * 16384)
        await translator.handle_outbound_event(
            HubEvent(
                event_type="tts_audio",
                node_id="node-mp3-01",
                bot_id="grok-bot",
                payload={
                    "mime_type": "audio/mpeg",
                    "chunk_b64": base64.b64encode(chunk_a).decode("ascii"),
                    "final": False,
                    "message_id": "mp3-multi-1",
                },
            )
        )
        assert ffmpeg_calls == []
        assert sent_bytes == []
        await translator.handle_outbound_event(
            HubEvent(
                event_type="tts_audio",
                node_id="node-mp3-01",
                bot_id="grok-bot",
                payload={
                    "mime_type": "audio/mpeg",
                    "chunk_b64": base64.b64encode(chunk_b).decode("ascii"),
                    "final": True,
                    "message_id": "mp3-multi-1",
                },
            )
        )
        assert len(ffmpeg_calls) == 1
        assert ffmpeg_calls[0][0] == chunk_a + chunk_b
        assert len(sent_bytes) == 1
        assert parse_bbp_audio_frame(sent_bytes[0]).payload == expected_pcm

        # 4. 多片 MP3 途中收到 interrupted=True 必须清空挂起缓冲，防止残余串音
        sent_bytes.clear()
        ffmpeg_calls.clear()
        await translator.handle_outbound_event(
            HubEvent(
                event_type="tts_audio",
                node_id="node-mp3-01",
                bot_id="grok-bot",
                payload={
                    "mime_type": "audio/mpeg",
                    "chunk_b64": base64.b64encode(chunk_a).decode("ascii"),
                    "final": False,
                    "message_id": "mp3-interrupted",
                },
            )
        )
        await translator.handle_outbound_event(
            HubEvent(
                event_type="tts_audio",
                node_id="node-mp3-01",
                bot_id="grok-bot",
                payload={"interrupted": True},
            )
        )
        await translator.handle_outbound_event(
            HubEvent(
                event_type="tts_audio",
                node_id="node-mp3-01",
                bot_id="grok-bot",
                payload={
                    "mime_type": "audio/mpeg",
                    "chunk_b64": base64.b64encode(b"ID3\x03\x00\x00\x00\x00\x00\x00clean").decode(
                        "ascii"
                    ),
                    "final": True,
                    "message_id": "mp3-interrupted",
                },
            )
        )
        assert len(ffmpeg_calls) == 1
        assert ffmpeg_calls[0][0] == b"ID3\x03\x00\x00\x00\x00\x00\x00clean"
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_downlink_avatar_cue_ordering_dedup_and_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 avatar.cue 先于音频帧下发、多片 MP3 仅发一次、中断不空发及信封强校验。"""
    from botbod_hub.gateways.bbp_lite.models import build_bbp_envelope
    from botbod_hub.media import providers as media_providers

    # 1. 合法与非法 avatar.cue 信封校验
    valid_cue_env = build_bbp_envelope(
        "avatar.cue",
        {
            "emotion": "happy",
            "gesture": "wave",
            "intensity": 0.72,
            "pace": "normal",
            "source": "explicit",
        },
        seq=1,
    )
    assert validate_bbp_envelope(valid_cue_env)["type"] == "avatar.cue"

    with pytest.raises(BbpProtocolError):
        build_bbp_envelope(
            "avatar.cue",
            {"emotion": "invalid_mood", "gesture": "wave"},
            seq=2,
        )

    core = _make_hub_core(tmp_path)
    await core.startup()
    try:
        timeline: list[tuple[str, Any]] = []
        seq_counter = 0

        def _next_seq() -> int:
            nonlocal seq_counter
            val = seq_counter
            seq_counter += 1
            return val

        async def _send_json(data: dict[str, Any]) -> None:
            timeline.append(("json", data))

        async def _send_bytes(raw: bytes) -> None:
            timeline.append(("bytes", raw))

        async def _on_registered(_node_id: str) -> None:
            return None

        translator = BbpLiteTranslator(
            core=core,
            auth_device_id="node-cue-01",
            send_json=_send_json,
            send_bytes=_send_bytes,
            next_seq=_next_seq,
            on_registered=_on_registered,
        )
        await translator.handle_inbound_envelope(
            _build_env("device.manifest", _manifest_payload("node-cue-01"))
        )

        # 2. 单包 mcp_speak 带 avatar_cue：avatar.cue 必须先于音频二进制帧发出
        timeline.clear()
        pcm_short = _synth_pcm16le(duration_ms=60, sample_rate=16000)
        await translator.handle_outbound_event(
            HubEvent(
                event_type="tts_audio",
                node_id="node-cue-01",
                bot_id="grok-bot",
                payload={
                    "mime_type": "audio/pcm",
                    "chunk_b64": base64.b64encode(pcm_short).decode("ascii"),
                    "final": True,
                    "message_id": "spk-cue-1",
                    "text": "你好，欢迎回来！",
                    "source": "mcp_speak",
                    "avatar_cue": {
                        "emotion": "happy",
                        "gesture": "wave",
                        "intensity": 0.72,
                        "pace": "normal",
                        "source": "explicit",
                    },
                },
            )
        )
        cue_indices = [
            idx
            for idx, (kind, item) in enumerate(timeline)
            if kind == "json" and item["type"] == "avatar.cue"
        ]
        byte_indices = [idx for idx, (kind, _item) in enumerate(timeline) if kind == "bytes"]
        assert len(cue_indices) == 1
        assert byte_indices and cue_indices[0] < byte_indices[0]
        cue_frame = timeline[cue_indices[0]][1]
        validate_bbp_envelope(cue_frame)
        assert cue_frame["payload"]["emotion"] == "happy"
        assert cue_frame["payload"]["gesture"] == "wave"

        # 3. 多片 MP3 播报流：缓存期间绝不重复发，合并出帧前仅发 1 条 avatar.cue
        async def _fake_decode_ffmpeg(
            raw_audio: bytes,
            *,
            input_format: str = "mp3",
            sample_rate_hz: int = 16000,
            channels: int = 1,
        ) -> bytes:
            del raw_audio, input_format, sample_rate_hz, channels
            return pcm_short

        monkeypatch.setattr(media_providers, "find_ffmpeg_binary", lambda: "/usr/bin/ffmpeg")
        monkeypatch.setattr(media_providers, "decode_audio_with_ffmpeg", _fake_decode_ffmpeg)

        timeline.clear()
        mp3_p1 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + (b"\xaa" * 512)
        mp3_p2 = b"\xbb" * 512
        mp3_p3 = b"\xcc" * 512
        for idx, (piece, is_fin) in enumerate(((mp3_p1, False), (mp3_p2, False), (mp3_p3, True))):
            await translator.handle_outbound_event(
                HubEvent(
                    event_type="tts_audio",
                    node_id="node-cue-01",
                    bot_id="grok-bot",
                    payload={
                        "mime_type": "audio/mpeg",
                        "chunk_b64": base64.b64encode(piece).decode("ascii"),
                        "final": is_fin,
                        "message_id": "mp3-cue-stream-1",
                        "text": "恭喜发版成功了！",
                        "avatar_cue": {
                            "emotion": "excited",
                            "gesture": "celebrate",
                            "intensity": 0.92,
                            "pace": "lively",
                            "source": "inferred",
                        },
                    },
                )
            )
            if idx < 2:
                assert timeline == [], "MP3 非尾包缓存期间不得提前或重复下发 avatar.cue"

        mp3_cues = [
            (idx, item)
            for idx, (kind, item) in enumerate(timeline)
            if kind == "json" and item["type"] == "avatar.cue"
        ]
        mp3_bytes = [idx for idx, (kind, _item) in enumerate(timeline) if kind == "bytes"]
        assert len(mp3_cues) == 1
        assert mp3_bytes and mp3_cues[0][0] < mp3_bytes[0]
        assert mp3_cues[0][1]["payload"]["emotion"] == "excited"
        assert mp3_cues[0][1]["payload"]["gesture"] == "celebrate"

        # 4. 多片 MP3 缓存期间收到 interrupted=True 不得发出作废 avatar.cue
        timeline.clear()
        await translator.handle_outbound_event(
            HubEvent(
                event_type="tts_audio",
                node_id="node-cue-01",
                bot_id="grok-bot",
                payload={
                    "mime_type": "audio/mpeg",
                    "chunk_b64": base64.b64encode(mp3_p1).decode("ascii"),
                    "final": False,
                    "message_id": "mp3-cue-interrupted",
                    "text": "这段将被打断",
                },
            )
        )
        await translator.handle_outbound_event(
            HubEvent(
                event_type="tts_audio",
                node_id="node-cue-01",
                bot_id="grok-bot",
                payload={"interrupted": True, "message_id": "mp3-cue-interrupted"},
            )
        )
        assert timeline == []
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_downlink_pcm_60ms_slicing_and_streaming_pacing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 60 ms PCM 切片字节数、帧头参数、前 6 片预缓冲零等待及环境变量节拍控制。"""
    import botbod_hub.gateways.bbp_lite.translator as translator_mod

    core = _make_hub_core(tmp_path)
    await core.startup()
    try:
        sent_bytes: list[bytes] = []
        seq_counter = 0

        def _next_seq() -> int:
            nonlocal seq_counter
            val = seq_counter
            seq_counter += 1
            return val

        async def _send_json(_data: dict[str, Any]) -> None:
            return None

        async def _send_bytes(raw: bytes) -> None:
            sent_bytes.append(raw)

        async def _on_registered(_node_id: str) -> None:
            return None

        translator = BbpLiteTranslator(
            core=core,
            auth_device_id="node-pcm60-16k",
            send_json=_send_json,
            send_bytes=_send_bytes,
            next_seq=_next_seq,
            on_registered=_on_registered,
        )
        await translator.handle_inbound_envelope(
            _build_env(
                "device.manifest",
                _manifest_payload("node-pcm60-16k", sample_rates=(16000,)),
            )
        )

        # 监听 asyncio.sleep 记录节拍调用（不实际阻塞）
        sleep_calls: list[float] = []

        async def _fake_sleep(delay: float) -> None:
            sleep_calls.append(delay)

        monkeypatch.setattr(translator_mod.asyncio, "sleep", _fake_sleep)
        monkeypatch.delenv("BOTBOD_BBP_DOWNLINK_PACING_MS", raising=False)

        # 1. 16 kHz 单声道 1200 ms（38400 字节）-> 20 片 × 1920 字节，frame_ms=60
        #    前 16 片（960 ms）零等待公网抗抖预缓冲，第 17..20 片（4 次）按默认 12 ms 节拍休眠
        pcm_1200ms_16k = _synth_pcm16le(duration_ms=1200, sample_rate=16000)
        assert len(pcm_1200ms_16k) == 38400
        await translator.handle_outbound_event(
            HubEvent(
                event_type="tts_audio",
                node_id="node-pcm60-16k",
                bot_id="grok-bot",
                payload={
                    "mime_type": "audio/pcm",
                    "chunk_b64": base64.b64encode(pcm_1200ms_16k).decode("ascii"),
                    "final": True,
                    "message_id": "pcm16k-1200ms",
                    "engine_id": "edge-tts",
                },
            )
        )
        assert len(sent_bytes) == 20
        parsed_frames = [parse_bbp_audio_frame(raw) for raw in sent_bytes]
        for idx, frame in enumerate(parsed_frames):
            assert frame.header.codec == "pcm16le"
            assert frame.header.sample_rate_hz == 16000
            assert frame.header.channels == 1
            assert frame.header.frame_ms == 60
            assert len(frame.payload) == 1920
            assert frame.header.flags.end_of_stream is (idx == 19)
        assert [f.header.timestamp_ms for f in parsed_frames] == [idx * 60 for idx in range(20)]
        assert b"".join(f.payload for f in parsed_frames) == pcm_1200ms_16k
        assert len(sleep_calls) == 4
        assert all(math.isclose(val, 0.012, rel_tol=1e-6) for val in sleep_calls)

        # 2. 环境变量 BOTBOD_BBP_DOWNLINK_PACING_MS=0 -> 零等待
        sent_bytes.clear()
        sleep_calls.clear()
        monkeypatch.setenv("BOTBOD_BBP_DOWNLINK_PACING_MS", "0")
        await translator.handle_outbound_event(
            HubEvent(
                event_type="tts_audio",
                node_id="node-pcm60-16k",
                bot_id="grok-bot",
                payload={
                    "mime_type": "audio/pcm",
                    "chunk_b64": base64.b64encode(pcm_1200ms_16k).decode("ascii"),
                    "final": True,
                    "message_id": "pcm16k-zero-pace",
                    "engine_id": "edge-tts",
                },
            )
        )
        assert len(sent_bytes) == 20
        assert sleep_calls == []

        # 3. stub 合成或短于 1000 ms 短句自动零延迟（即使未设置环境变量）
        monkeypatch.delenv("BOTBOD_BBP_DOWNLINK_PACING_MS", raising=False)
        sleep_calls.clear()
        pcm_600ms_16k = _synth_pcm16le(duration_ms=600, sample_rate=16000)
        await translator.handle_outbound_event(
            HubEvent(
                event_type="tts_audio",
                node_id="node-pcm60-16k",
                bot_id="grok-bot",
                payload={
                    "mime_type": "audio/pcm",
                    "chunk_b64": base64.b64encode(pcm_600ms_16k).decode("ascii"),
                    "final": True,
                    "message_id": "pcm16k-stub",
                    "engine_id": "deterministic-local",
                },
            )
        )
        assert sleep_calls == []

        # 短于 8 片（4 片 240 ms）自动零延迟
        pcm_240ms_16k = _synth_pcm16le(duration_ms=240, sample_rate=16000)
        sent_bytes.clear()
        sleep_calls.clear()
        await translator.handle_outbound_event(
            HubEvent(
                event_type="tts_audio",
                node_id="node-pcm60-16k",
                bot_id="grok-bot",
                payload={
                    "mime_type": "audio/pcm",
                    "chunk_b64": base64.b64encode(pcm_240ms_16k).decode("ascii"),
                    "final": True,
                    "message_id": "pcm16k-short",
                    "engine_id": "edge-tts",
                },
            )
        )
        assert len(sent_bytes) == 4
        assert sleep_calls == []

        # 4. 24 kHz 单声道 240 ms（11520 字节）-> 4 片 × 2880 字节，frame_ms=60
        sent_bytes_24k: list[bytes] = []

        async def _send_bytes_24k(raw: bytes) -> None:
            sent_bytes_24k.append(raw)

        translator_24k = BbpLiteTranslator(
            core=core,
            auth_device_id="node-pcm60-24k",
            send_json=_send_json,
            send_bytes=_send_bytes_24k,
            next_seq=_next_seq,
            on_registered=_on_registered,
        )
        await translator_24k.handle_inbound_envelope(
            _build_env(
                "device.manifest",
                _manifest_payload("node-pcm60-24k", sample_rates=(24000,)),
            )
        )
        pcm_240ms_24k = _synth_pcm16le(duration_ms=240, sample_rate=24000)
        assert len(pcm_240ms_24k) == 11520
        await translator_24k.handle_outbound_event(
            HubEvent(
                event_type="tts_audio",
                node_id="node-pcm60-24k",
                bot_id="grok-bot",
                payload={
                    "mime_type": "audio/pcm",
                    "chunk_b64": base64.b64encode(pcm_240ms_24k).decode("ascii"),
                    "final": True,
                    "message_id": "pcm24k-240ms",
                    "engine_id": "edge-tts",
                },
            )
        )
        assert len(sent_bytes_24k) == 4
        for raw in sent_bytes_24k:
            frame = parse_bbp_audio_frame(raw)
            assert frame.header.sample_rate_hz == 24000
            assert frame.header.frame_ms == 60
            assert len(frame.payload) == 2880
    finally:
        await core.shutdown()

