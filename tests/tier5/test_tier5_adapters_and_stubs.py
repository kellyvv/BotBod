"""第 5 层白盒对抗：适配器并发取消/审批破坏/重复错误上报与测试桩 HTTP-200 错误边界。"""

from __future__ import annotations

import asyncio
import socket
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from botbod_adapter_bytedance_xiaodou.adapter import XiaodouAdapter
from botbod_adapter_bytedance_xiaodou.models import TaskRecord as XiaodouTaskRecord
from botbod_adapter_coze.adapter import CozeAdapter, _PendingApprovalState
from botbod_adapter_local_companion.adapter import ActiveTaskRecord, LocalCompanionAdapter
from botbod_adapter_openai_dots.adapter import OpenAIDotsAdapter
from botbod_adapter_openai_dots.adapter import _TaskRecord as DotsTaskRecord
from botbod_adapter_sdk.errors import AdapterError, AdapterErrorCode
from botbod_adapter_sdk.models import (
    ApprovalDecisionInput,
    ApprovalDecisionValue,
    ApprovalSource,
    DispatchTaskStatus,
)
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from tests.e2e.stubs.cloud_simulators import GrokWebhookSimulator


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _FakeSink:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def emit(self, ev: Any) -> None:
        self.events.append(ev)


@pytest.mark.asyncio
async def test_local_companion_non_bridge_stream_error_emits_single_task_error(
    tmp_path: Path,
) -> None:
    """对抗 L-01：非 BRIDGE_DISCONNECTED 断流不得对同一任务重复报两次 task_error。"""
    adapter = LocalCompanionAdapter({"socket_path": str(tmp_path / "lc.sock")})
    sink = _FakeSink()
    adapter._sink = sink  # noqa: SLF001
    adapter._active_tasks["task-lc-1"] = ActiveTaskRecord(  # noqa: SLF001
        task_id="task-lc-1",
        session_id="sess-1",
        node_id="node-1",
        message_id="msg-1",
    )
    proto_err = AdapterError(AdapterErrorCode.PROTOCOL_ERROR, "bad ndjson", retryable=False)
    adapter._last_stream_error = proto_err  # noqa: SLF001
    adapter._sub_faulted = True  # noqa: SLF001

    await adapter._emit_stream_error(sink, proto_err)  # noqa: SLF001
    await adapter._abort_turn_on_broken_subscription(  # noqa: SLF001
        task_id="task-lc-1",
        session_id="sess-1",
        node_id="node-1",
    )

    errors = [e for e in sink.events if e.event_type == "task_error" and e.task_id == "task-lc-1"]
    assert len(errors) == 1
    await adapter.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bad_cfg", "expected_code"),
    [
        (
            {"socket_path": "/tmp/lc.sock", "apiKey": "sk_test_12345678"},
            AdapterErrorCode.AUTH_INVALID,
        ),
        (
            {"socket_path": "/tmp/lc.sock", "token": "pat_abc123456789"},
            AdapterErrorCode.AUTH_INVALID,
        ),
        ({"socket_path": "https://evil.example.com/sock"}, AdapterErrorCode.PERMISSION_DENIED),
        (
            {"socket_path": "/tmp/lc.sock", "serverHost": "api.example.com"},
            AdapterErrorCode.PERMISSION_DENIED,
        ),
        (
            {"socket_path": "/tmp/lc.sock", "extra": {"nested": "wss://remote.invalid/ws"}},
            AdapterErrorCode.PERMISSION_DENIED,
        ),
    ],
)
async def test_local_companion_rejects_credential_keys_and_remote_urls(
    bad_cfg: dict[str, Any],
    expected_code: AdapterErrorCode,
) -> None:
    """对抗 L-01(2)：LocalCompanionAdapter 必须拦截任何凭据键、嵌套远程 URL 与非本机协议。"""
    adapter = LocalCompanionAdapter(bad_cfg)
    status = await adapter.health_check()
    assert status.healthy is False
    with pytest.raises(AdapterError) as exc_info:
        await adapter.ping_heartbeat()
    assert exc_info.value.code == expected_code
    await adapter.close()


@pytest.mark.asyncio
async def test_coze_bad_interaction_id_does_not_destroy_pending_approval() -> None:
    """对抗 M-10：错误 interaction_id 调用 submit_approval 失败后，原挂起审批仍必须可被正确批准。"""
    coze = CozeAdapter(
        {
            "bot_id": "coze",
            "api_base": "https://api.coze.cn",
            "access_token": "tok",
            "coze_bot_id": "123",
        }
    )
    fut = asyncio.get_running_loop().create_future()
    aid, iid_ok, iid_bad = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    coze._pending_approvals[aid] = _PendingApprovalState(  # noqa: SLF001
        approval_id=aid,
        interaction_id=iid_ok,
        invoke_id="inv-1",
        future=fut,
    )
    try:
        with pytest.raises(AdapterError) as exc_info:
            await coze.submit_approval(
                aid,
                ApprovalDecisionInput(
                    approval_id=aid,
                    interaction_id=iid_bad,
                    nonce_token="a" * 32,
                    decision=ApprovalDecisionValue.APPROVE,
                    source=ApprovalSource.PHYSICAL_BUTTON,
                ),
            )
        assert exc_info.value.code == AdapterErrorCode.APPROVAL_EXPIRED

        ack = await coze.submit_approval(
            aid,
            ApprovalDecisionInput(
                approval_id=aid,
                interaction_id=iid_ok,
                nonce_token="b" * 32,
                decision=ApprovalDecisionValue.APPROVE,
                source=ApprovalSource.PHYSICAL_BUTTON,
            ),
        )
        assert ack.accepted is True
    finally:
        await coze.close()


@pytest.mark.asyncio
async def test_openai_dots_cancel_failure_remains_retryable() -> None:
    """对抗 M-11：OpenAIDotsAdapter 远端取消首次失败抛错后，不得锁定状态而阻断重试。"""
    class _FlakyDotsTransport:
        def __init__(self) -> None:
            self.calls = 0

        async def dispatch_turn(self, *_a: Any, **_kw: Any) -> Any:
            return None

        async def cancel_remote_task(self, *_a: Any, **_kw: Any) -> None:
            self.calls += 1
            if self.calls == 1:
                raise AdapterError(
                    AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                    "transient net err",
                    retryable=True,
                )

        async def check_health(self) -> Any:
            return None

        async def close(self) -> None:
            return None

    tr = _FlakyDotsTransport()
    dots = OpenAIDotsAdapter(
        {"bot_token": "xoxb-1", "signing_secret": "sec-1"},
        transport=tr,  # type: ignore[arg-type]
    )
    dots._tasks["dt-1"] = DotsTaskRecord(  # noqa: SLF001
        task_id="dt-1",
        turn_id="t1",
        session_id="s1",
        node_id="n1",
        bot_id="openai-dots",
        channel_ref="C1",
        thread_ref="1.1",
        status="running",
        created_at_ms=1,
    )
    try:
        with pytest.raises(AdapterError) as exc_info:
            await dots.cancel_task("dt-1")
        assert exc_info.value.code == AdapterErrorCode.UPSTREAM_UNAVAILABLE

        ack2 = await dots.cancel_task("dt-1")
        assert ack2.cancelled is True
        assert tr.calls == 2
    finally:
        await dots.close()


@pytest.mark.asyncio
async def test_xiaodou_concurrent_cancel_executes_remote_once() -> None:
    """对抗 M-12：XiaodouAdapter 并发 cancel_task 仅可向远端发起一次取消请求。"""
    class _SlowXiaodouTransport:
        def __init__(self) -> None:
            self.cancel_calls = 0

        async def cancel_task(self, **_kw: Any) -> None:
            self.cancel_calls += 1
            await asyncio.sleep(0.05)

        async def close(self) -> None:
            return None

    tr = _SlowXiaodouTransport()
    xd = XiaodouAdapter(None, transport=tr)  # type: ignore[arg-type]
    xd._tasks["xt-1"] = XiaodouTaskRecord(  # noqa: SLF001
        task_id="xt-1",
        turn_id="t1",
        session_id="s1",
        node_id="n1",
        bot_id="bytedance-xiaodou",
        status=DispatchTaskStatus.RUNNING,
    )
    try:
        r1, r2 = await asyncio.gather(xd.cancel_task("xt-1"), xd.cancel_task("xt-1"))
        assert tr.cancel_calls == 1
        assert (r1.cancelled, r2.cancelled).count(True) == 1
    finally:
        await xd.close()


@pytest.mark.asyncio
async def test_cloud_simulator_stops_on_http_200_jsonrpc_error_and_handles_concurrency() -> None:
    """对抗 M-03：GrokWebhookSimulator 遇 HTTP 200 JSON-RPC 错误中止且并发重放不重派发。"""
    calls_seen: list[str] = []
    mcp_app = FastAPI()

    @mcp_app.post("/mcp")
    async def mock_mcp(req: Request) -> JSONResponse:
        body = await req.json()
        calls_seen.append(str(body.get("method")))
        if body.get("method") == "initialize":
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "error": {"code": -32600, "message": "init err on 200"},
                },
                status_code=200,
                headers={"Mcp-Session-Id": "sess-bad-200"},
            )
        return JSONResponse({"jsonrpc": "2.0", "id": body.get("id"), "result": {"ok": True}})

    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(mcp_app, host="127.0.0.1", port=port, log_level="warning"))
    srv_task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.02)

    sim = GrokWebhookSimulator()
    await sim.start()
    try:
        sim.fault.verify_inbound_signature = False
        sim.fault.mcp_target_url = f"http://127.0.0.1:{port}/mcp"
        sim.fault.mcp_auto_actions = [{"name": "botbod_list_devices", "arguments": {}}]

        async with httpx.AsyncClient(trust_env=False) as client:
            await client.post(
                sim.webhook_url,
                json={"turn_id": "t-200", "text": "go"},
                headers={"webhook-id": "wh-init-err"},
            )
            await asyncio.sleep(0.15)
        assert calls_seen == ["initialize"]
        assert sim.mcp_traces and sim.mcp_traces[-1]["stage"] == "initialize"

        sim.mcp_traces.clear()
        calls_seen.clear()
        async with httpx.AsyncClient(trust_env=False) as client:
            resps = await asyncio.gather(
                *[
                    client.post(
                        sim.webhook_url,
                        json={"turn_id": f"t-c-{i}", "text": "c"},
                        headers={"webhook-id": "wh-same-race"},
                    )
                    for i in range(15)
                ]
            )
            await asyncio.sleep(0.2)
        non_replays = [r.json().get("replay") for r in resps].count(False)
        assert non_replays == 1
        assert len(sim.mcp_traces) == 1
    finally:
        await sim.stop()
        srv.should_exit = True
        await srv_task


@pytest.mark.asyncio
async def test_cloud_simulator_captures_bg_task_exception_and_cleans_up_on_stop() -> None:
    """对抗 M-03(2)：后台 MCP 动作键缺失异常须写入 mcp_traces 且 stop() 无未检索任务异常。"""
    mcp_app = FastAPI()

    @mcp_app.post("/mcp")
    async def mock_mcp(req: Request) -> JSONResponse:
        body = await req.json()
        return JSONResponse(
            {"jsonrpc": "2.0", "id": body.get("id"), "result": {}},
            status_code=200,
            headers={"Mcp-Session-Id": "sess-ok"},
        )

    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(mcp_app, host="127.0.0.1", port=port, log_level="warning"))
    srv_task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.02)

    loop = asyncio.get_running_loop()
    loop_exceptions: list[dict[str, Any]] = []
    prev_handler = loop.get_exception_handler()

    def _capture_exc(_loop: asyncio.AbstractEventLoop, ctx: dict[str, Any]) -> None:
        loop_exceptions.append(ctx)

    loop.set_exception_handler(_capture_exc)
    sim = GrokWebhookSimulator()
    await sim.start()
    try:
        sim.fault.verify_inbound_signature = False
        sim.fault.mcp_target_url = f"http://127.0.0.1:{port}/mcp"
        # 故意传入缺少 name 键的动作触发后台任务 KeyError
        sim.fault.mcp_auto_actions = [{"arguments": {}}]

        async with httpx.AsyncClient(trust_env=False) as client:
            resp = await client.post(
                sim.webhook_url,
                json={"turn_id": "t-bad-key", "text": "go"},
                headers={"webhook-id": "wh-bad-key"},
            )
            assert resp.status_code == 200
            await asyncio.sleep(0.15)

        assert any(t.get("stage") == "mcp_hook_error" for t in sim.mcp_traces)
        assert loop_exceptions == []
    finally:
        loop.set_exception_handler(prev_handler)
        await sim.stop()
        srv.should_exit = True
        await srv_task
