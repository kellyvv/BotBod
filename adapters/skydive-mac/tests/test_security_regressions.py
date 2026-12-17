"""Skydive for Mac 适配器与原生桥接核 P1/P2 安全与可靠性回归测试。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import stat
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest
from botbod_adapter_skydive_mac import SkydiveMacAdapter, SkydiveMacConfig, evaluate_prompt
from botbod_adapter_skydive_mac.config import build_minimal_subprocess_env, redact_skydive_text
from botbod_adapter_skydive_mac.intents import classify_turn
from botbod_adapter_skydive_mac.relay import (
    SkydiveEdgeRelay,
    _extract_close_code,
    load_edge_token,
    sanitize_target_override_fields,
)
from botbod_adapter_skydive_mac.transport import (
    HostCallError,
    ReverseWsHostTransport,
    SkydiveTransport,
)

_HOST_BIN = (
    Path(__file__).resolve().parents[1] / "native" / "macos" / "build" / "botbod-skydive-host"
)
_TOK = "EdgeTok_Security_Test_0123456789abcdef0123456789"


def test_p1_5_minimal_subprocess_env_strips_secrets() -> None:
    fake_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/tmp/fake-home",
        "USER": "tester",
        "LANG": "zh_CN.UTF-8",
        "GEMINI_API_KEY": "AIzaSyFakeSecretValueForTesting123456789",
        "BOTBOD_MCP_BEARER_TOKEN": "bbdt_secret_should_not_leak_123456",
        "BOTBOD_SKYDIVE_EDGE_TOKEN": _TOK,
    }
    trimmed = build_minimal_subprocess_env(fake_env)
    assert set(trimmed.keys()) == {"PATH", "HOME", "USER", "LANG"}
    assert "GEMINI_API_KEY" not in trimmed
    assert "BOTBOD_MCP_BEARER_TOKEN" not in trimmed
    assert "BOTBOD_SKYDIVE_EDGE_TOKEN" not in trimmed


def test_p1_6_reverse_ws_omits_target_overrides_and_relay_blocks_them() -> None:
    cfg = SkydiveMacConfig.from_mapping(
        {"transport_mode": "reverse_ws", "edge_token": _TOK},
        env={},
    )
    assert cfg.base_host_params() == {}

    # 默认值允许通过并被剥离
    frame_default = {
        "id": "r1",
        "op": "health",
        "allow_unverified_host": False,
        "host_bundle_id": "com.openai.codex",
        "skydive_bundle_id": "com.openai.sky.dive",
        "team_identifier": "2DC432GLL2",
    }
    assert sanitize_target_override_fields(frame_default) is None
    assert set(frame_default.keys()) == {"id", "op"}

    # 任意企图覆盖的字段必须直接拒绝
    for bad_field in (
        {"allow_unverified_host": True},
        {"host_bundle_id": "com.apple.TextEdit"},
        {"skydive_bundle_id": "com.apple.Finder"},
        {"team_identifier": "EVILTEAM12"},
    ):
        frame = {"id": "r2", "op": "health", **bad_field}
        rej = sanitize_target_override_fields(frame)
        assert rej is not None
        assert rej["ok"] is False
        assert rej["error"]["kind"] == "target_config_override_forbidden"


def test_p1_7_write_keywords_inflections_and_secret_prefixes() -> None:
    # 中文新增写动词
    for zh in ("写入文件", "修改标题", "保存草稿", "创建日程", "执行脚本", "回复消息", "转发邮件"):
        dec = evaluate_prompt(zh)
        assert dec.allowed is True
        assert dec.requires_approval is True, zh

    # 英文词形变化
    for en in (
        "please write a note",
        "writing to disk",
        "sending the message now",
        "deleted the old file",
        "already paid invoice",
        "removed entry",
        "submitted form",
        "restarting service",
        "updating config",
    ):
        dec = evaluate_prompt(en)
        assert dec.allowed is True
        assert dec.requires_approval is True, en

    # 短 sk- 串不应误报为接口密钥
    short_dec = evaluate_prompt("查看编号 sk-1234 的说明")
    assert short_dec.allowed is True

    # 主流密钥前缀必须被拦截并被 redact_skydive_text 脱敏
    secrets_samples = [
        "AIzaSyDummyKeyValueForUnitTest0123456789",
        "ghp_DummyGitHubTokenValue1234567890abcd",
        "github_pat_11AAAAA0123456789abcdefghijklm",
        "AKIAIOSFODNN7EXAMPLE",
        "bbdt_oauth_dummy_value_1234567890abcdef",
        "sk-live_dummy_secret_value_1234567890",
    ]
    for sample in secrets_samples:
        dec = evaluate_prompt(f"帮我看下 {sample}")
        assert dec.allowed is False, sample
        redacted = redact_skydive_text(f"leak={sample}")
        assert sample not in redacted, sample


def test_p1_9_adapter_preserves_custom_bot_id_on_config_error() -> None:
    adapter = SkydiveMacAdapter(
        config={"bot_id": "skydive-office", "api_key": "forbidden"},
        env={},
        fail_fast=False,
    )
    assert adapter.bot_id == "skydive-office"


def test_p2_6_relay_http_403_invalid_utf8_and_token_reload(tmp_path: Path) -> None:
    class _ExcWithResp(Exception):
        class response:  # noqa: N801
            status_code = 403

    class _ExcWithStatus(Exception):
        status_code = 403

    assert _extract_close_code(_ExcWithResp()) == 403
    assert _extract_close_code(_ExcWithStatus()) == 403

    bad_file = tmp_path / "bad.token"
    bad_file.write_bytes(b"\xff\xfe\xfd" * 20)
    with pytest.raises(ValueError, match="UTF-8"):
        load_edge_token(token_file=bad_file)

    good_file = tmp_path / "edge.token"
    good_file.write_text(_TOK + "\n", encoding="utf-8")
    relay = SkydiveEdgeRelay(
        hub_url="wss://hub.example.com/ws/edge/v1/skydive-mac",
        token=_TOK,
        mode="stdio",
        host_binary=_HOST_BIN,
        socket_path=None,
        edge_id="test",
        token_file=good_file,
    )
    new_tok = "EdgeTok_Rotated_New_9876543210fedcba9876543210"
    good_file.write_text(new_tok + "\n", encoding="utf-8")
    relay._reload_token_if_configured()
    assert relay._token == new_tok


@pytest.mark.asyncio
async def test_p2_4_and_p2_8_adapter_and_transport_edge_cases() -> None:
    # 1. 写阶段 CancelledError 不泄漏 _pending；close 传 owner；run_task 提示核对桌面
    class _OwnerBridge:
        def __init__(self) -> None:
            self.owners: dict[str, Any] = {}
            self.connected = True
            self.cancel_send = False
            self.unreg_calls: list[tuple[str, Any]] = []

        def is_connected(self, bot_id: str) -> bool:
            return self.connected and bot_id in self.owners

        def register_channel(
            self, bot_id: str, *, token: str, on_message: Any, on_state_change: Any, owner: Any
        ) -> None:
            del token, on_message, on_state_change
            self.owners[bot_id] = owner

        async def unregister_channel(self, bot_id: str, *, owner: Any = None) -> None:
            self.unreg_calls.append((bot_id, owner))
            if self.owners.get(bot_id) is owner:
                self.owners.pop(bot_id, None)

        async def send_text(self, bot_id: str, payload: str) -> None:
            del bot_id, payload
            if self.cancel_send:
                raise asyncio.CancelledError()
            raise ConnectionError("mid-flight reset")

    bridge = _OwnerBridge()
    t1 = ReverseWsHostTransport("skydive-mac", _TOK, bridge)
    await t1.start()

    bridge.cancel_send = True
    with pytest.raises(asyncio.CancelledError):
        await t1.request("status", {}, timeout_s=1.0)
    assert t1._pending == {}

    bridge.cancel_send = False
    with pytest.raises(HostCallError) as exc_conn:
        await t1.request("run_task", {"prompt": "hi"}, timeout_s=1.0)
    assert exc_conn.value.retryable is False
    assert "核对桌面" in exc_conn.value.message
    assert t1._pending == {}

    # 新实例接管后，旧实例 close 绝不误注销新实例
    t2 = ReverseWsHostTransport("skydive-mac", _TOK, bridge)
    await t2.start()
    await t1.close()
    assert bridge.owners.get("skydive-mac") is t2
    await t2.close()

    # 2. blocked=True 优先保留 answer 而非被 fallback_reason 遮盖；start_voice 超时 >= 55s
    class _StubTransport:
        def __init__(self) -> None:
            self.is_connected = True
            self.calls: list[tuple[str, dict[str, Any], float]] = []
            self.handler: Any = None
            self.mode = "blocked"

        async def start(self, event_handler: Any = None) -> None:
            self.handler = event_handler
            self.is_connected = True

        async def request(
            self, op: str, params: Any = None, timeout_s: float = 20.0
        ) -> dict[str, Any]:
            self.calls.append((op, dict(params or {}), timeout_s))
            if op == "run_task":
                if self.handler:
                    await self.handler(
                        {"type": "stage", "task_id": params["task_id"], "stage": "launching"}
                    )
                return {
                    "blocked": True,
                    "answer": "需要先解锁目标窗口",
                    "fallback_reason": "shortcut_unavailable",
                }
            if op == "start_voice" and self.mode == "timeout":
                raise HostCallError("timeout", "timeout", submitted=False, retryable=False)
            return {"stopped": True}

        async def close(self) -> None:
            self.is_connected = False

    class _Sink:
        def __init__(self) -> None:
            self.q: asyncio.Queue[Any] = asyncio.Queue()

        async def emit(self, ev: Any) -> None:
            await self.q.put(ev)

    st = _StubTransport()
    sink = _Sink()
    adapter = SkydiveMacAdapter(config={}, env={}, transport=st)  # type: ignore[arg-type]
    await adapter.subscribe_events(sink)  # type: ignore[arg-type]
    try:
        await adapter.dispatch_turn(
            {
                "turn_id": "t1",
                "node_id": "n1",
                "bot_id": "skydive-mac",
                "session_id": "s1",
                "modality": "text",
                "text": "查看标题",
            }
        )  # type: ignore[arg-type]
        events = []
        for _ in range(5):
            ev = await asyncio.wait_for(sink.q.get(), timeout=1.0)
            events.append(ev)
            if str(ev.event_type.value) == "task_error":
                break
        err_ev = events[-1]
        assert "需要先解锁目标窗口" in err_ev.payload.message
        assert "shortcut_unavailable" not in err_ev.payload.message

        # start_voice 超时 >= 55s 并补发 stop
        st.calls.clear()
        st.mode = "timeout"
        await adapter.dispatch_turn(
            {
                "turn_id": "t2",
                "node_id": "n1",
                "bot_id": "skydive-mac",
                "session_id": "s1",
                "modality": "text",
                "text": "打开语音",
            }
        )  # type: ignore[arg-type]
        await asyncio.wait_for(sink.q.get(), timeout=1.0)
        assert st.calls[0][0] == "start_voice"
        assert st.calls[0][2] >= 55.0
        assert any(op == "stop" for op, _, _ in st.calls)

        # 纯标点不拉起 start_voice
        assert classify_turn({"text": "。。。"}).reason == "empty_punctuation"
        st.calls.clear()
        await adapter.dispatch_turn(
            {
                "turn_id": "t3",
                "node_id": "n1",
                "bot_id": "skydive-mac",
                "session_id": "s1",
                "modality": "text",
                "text": "。。。",
            }
        )  # type: ignore[arg-type]
        ev_txt = await asyncio.wait_for(sink.q.get(), timeout=1.0)
        ev_done = await asyncio.wait_for(sink.q.get(), timeout=1.0)
        assert "有效指令" in ev_txt.payload.text
        assert str(ev_done.event_type.value) == "task_done"
        assert st.calls == []
    finally:
        await adapter.close()


@pytest.mark.skipif(
    sys.platform != "darwin" or not _HOST_BIN.is_file(), reason="需要 macOS 原生桥接核"
)
def test_p1_6_and_p1_11_native_host_binary_rejects_override_and_locks_socket() -> None:
    # 1. stdio 模式下发送覆盖 allow_unverified_host 的只读请求，必须被拒绝（不触碰 Skydive）
    proc = subprocess.Popen(
        [str(_HOST_BIN)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        ready_line = proc.stdout.readline()
        assert '"ready"' in ready_line
        proc.stdin.write(
            json.dumps(
                {
                    "id": "ov-1",
                    "op": "health",
                    "allow_unverified_host": True,
                    "host_bundle_id": "com.apple.TextEdit",
                }
            )
            + "\n"
        )
        proc.stdin.flush()
        resp = json.loads(proc.stdout.readline())
        assert resp["ok"] is False
        assert resp["error"]["kind"] == "target_config_override_forbidden"
    finally:
        proc.terminate()
        proc.wait(timeout=5)

    # 2. Unix 套接字权限 0600、flock 互斥拒绝双实例、退出不误删被替换 inode 的新套接字
    short_dir = Path("/tmp") / f"bb-sock-{uuid.uuid4().hex[:8]}"
    short_dir.mkdir(mode=0o700, exist_ok=True)
    sock_path = short_dir / "host.sock"
    p1 = subprocess.Popen(
        [str(_HOST_BIN), "--socket", str(sock_path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        for _ in range(50):
            if sock_path.exists():
                break
            import time

            time.sleep(0.05)
        assert sock_path.exists()
        mode = stat.S_IMODE(os.lstat(sock_path).st_mode)
        assert mode == 0o600

        # 第二个实例应因 flock 互斥立即退出失败
        p2 = subprocess.run(
            [str(_HOST_BIN), "--socket", str(sock_path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        assert p2.returncode != 0

        # 验证能连接并拒绝覆盖请求
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
            cli.settimeout(3.0)
            cli.connect(str(sock_path))
            f = cli.makefile("rwb", buffering=0)
            assert b"ready" in f.readline()
            f.write(b'{"id":"s1","op":"health","allow_unverified_host":true}\n')
            s_resp = json.loads(f.readline().decode("utf-8"))
            assert s_resp["error"]["kind"] == "target_config_override_forbidden"

        # 替换同路径为新 inode，旧实例退出时不得误删
        sock_path.unlink()
        sentinel = sock_path
        sentinel.write_text("new-owner", encoding="utf-8")
        p1.terminate()
        p1.wait(timeout=5)
        assert sentinel.exists() and sentinel.read_text(encoding="utf-8") == "new-owner"
    finally:
        if p1.poll() is None:
            p1.kill()
            p1.wait(timeout=5)
        for child in short_dir.iterdir():
            child.unlink(missing_ok=True)
        short_dir.rmdir()


@pytest.mark.asyncio
async def test_follow_up_cancel_voice_focus_stage_and_stale_generation() -> None:
    class _BlockingTransport(SkydiveTransport):
        def __init__(self) -> None:
            self.calls: list[str] = []
            self.started = asyncio.Event()
            self._connected = True

        @property
        def is_connected(self) -> bool:
            return self._connected

        async def start(self, event_handler=None) -> None:  # type: ignore[no-untyped-def]
            _ = event_handler
            self._connected = True

        async def close(self) -> None:
            self._connected = False

        async def request(self, op, params=None, timeout_s=20.0):  # type: ignore[no-untyped-def]
            _ = (params, timeout_s)
            self.calls.append(op)
            if op in {"start_voice", "run_task"}:
                self.started.set()
                await asyncio.sleep(10)
            return {}

    class _Sink:
        async def emit(self, ev) -> None:  # type: ignore[no-untyped-def]
            _ = ev

    # 1. start_voice 进行中被 cancel_task 取消必须向已连接桥接核补发 stop
    bt = _BlockingTransport()
    ad = SkydiveMacAdapter(config={"transport_mode": "stdio"}, transport=bt)
    try:
        await ad.subscribe_events(_Sink())  # type: ignore[arg-type]
        ack = await ad.dispatch_turn(
            {
                "turn_id": "tv-cancel",
                "node_id": "n1",
                "bot_id": "skydive-mac",
                "session_id": "s1",
                "modality": "text",
                "text": "打开语音",
            }
        )  # type: ignore[arg-type]
        await asyncio.wait_for(bt.started.wait(), timeout=2.0)
        await ad.cancel_task(ack.task_id)
        assert "stop" in bt.calls
    finally:
        await ad.close()

    # 2. focus_verified 属于提交前阶段，不得提前标记 submitted=True
    bt2 = _BlockingTransport()
    ad2 = SkydiveMacAdapter(config={"transport_mode": "stdio"}, transport=bt2)
    try:
        await ad2.subscribe_events(_Sink())  # type: ignore[arg-type]
        ack2 = await ad2.dispatch_turn(
            {
                "turn_id": "tr-focus",
                "node_id": "n1",
                "bot_id": "skydive-mac",
                "session_id": "s1",
                "modality": "text",
                "text": "查看屏幕",
            }
        )  # type: ignore[arg-type]
        await asyncio.wait_for(bt2.started.wait(), timeout=2.0)
        await ad2._on_transport_event(
            {"type": "stage", "task_id": ack2.task_id, "stage": "focus_verified", "detail": "ok"}
        )
        assert ad2._active_tasks[ack2.task_id].submitted is False
    finally:
        await ad2.close()

    # 3. ReverseWsHostTransport 忽略晚于新连接建立的旧代次断连事件
    class _GenBridge:
        def __init__(self) -> None:
            self.on_state = None

        def register_channel(self, bot_id, *, token, on_message, on_state_change=None, owner=None):  # type: ignore[no-untyped-def]
            _ = (bot_id, token, on_message, owner)
            self.on_state = on_state_change

        async def unregister_channel(self, bot_id, *, owner=None) -> None:  # type: ignore[no-untyped-def]
            _ = (bot_id, owner)

        def is_connected(self, bot_id: str) -> bool:
            _ = bot_id
            return True

        async def send_text(self, bot_id: str, text: str) -> None:
            _ = (bot_id, text)

    gb = _GenBridge()
    rwt = ReverseWsHostTransport(bot_id="skydive-mac", edge_token="t" * 40, edge_bridge=gb)
    try:
        await rwt.start()
        assert gb.on_state is not None
        await gb.on_state(True, {"connected": True, "generation": 2})
        req_task = asyncio.create_task(rwt.request("status", {}, timeout_s=5.0))
        await asyncio.sleep(0.02)
        await gb.on_state(False, {"connected": False, "generation": 1})
        await asyncio.sleep(0.02)
        assert not req_task.done()
        req_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await req_task
    finally:
        await rwt.close()


@pytest.mark.skipif(
    sys.platform != "darwin" or not _HOST_BIN.is_file(), reason="需要 macOS 原生桥接核"
)
@pytest.mark.asyncio
async def test_p1_6_stdio_custom_config_forwarded_via_cli_args() -> None:
    ad = SkydiveMacAdapter(
        config={
            "transport_mode": "stdio",
            "host_binary_path": str(_HOST_BIN.resolve()),
            "host_bundle_id": "com.example.nonexistent.host",
            "allow_unverified_host": True,
        }
    )
    try:
        status = await ad.health_check()
        # 自定义宿主不存在，但不应因下行帧覆盖校验被拒绝
        assert "禁止通过下行控制帧覆盖" not in (status.detail or "")
    finally:
        await ad.close()
