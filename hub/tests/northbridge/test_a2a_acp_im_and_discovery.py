"""下一代北桥第二、三阶段测试：A2A 自动发现、ACP 本机子进程物理审批、IM 通用长连与智能嗅探。"""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from botbod_hub.core.models import (
    AdapterError,
    ApprovalDecision,
    ApprovalDecisionValue,
    OutboundEvent,
    TurnContext,
    TurnModality,
)
from botbod_hub.northbridge import (
    A2ADriver,
    AcpLocalDriver,
    ImGatewayDriver,
    discover_local_bots,
    sniff_bot_url,
)
from botbod_hub.security.approval import ApprovalSource


class _RecordingSink:
    def __init__(self) -> None:
        self.events: list[OutboundEvent] = []
        self.done_event = asyncio.Event()
        self.approval_event = asyncio.Event()

    async def emit(self, event: OutboundEvent) -> None:
        self.events.append(event)
        if event.event_type == "approval_prompt":
            self.approval_event.set()
        if event.event_type in {"task_done", "task_error"}:
            self.done_event.set()


class _FakeWebSocket:
    def __init__(self, frames: list[dict[str, Any]]) -> None:
        self._frames = [json.dumps(f, ensure_ascii=False) for f in frames]
        self.sent: list[dict[str, Any]] = []

    async def send(self, text: str) -> None:
        self.sent.append(json.loads(text))

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        if not self._frames:
            raise StopAsyncIteration
        return self._frames.pop(0)


async def test_a2a_agent_card_discovery_streaming_and_context_continuity() -> None:
    """验证 A2A 自动抓取 Agent Card、SSE 长任务状态流转、contextId 续传与任务取消。"""
    rpc_calls: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/agent-card.json":
            return httpx.Response(
                200,
                json={
                    "name": "LangGraph 旅行规划师",
                    "description": "支持流式多步规划的 A2A 智能体",
                    "url": "https://agent.example.invalid/rpc",
                    "version": "1.2.0",
                    "capabilities": {"streaming": True, "pushNotifications": False},
                    "skills": [{"id": "trip", "name": "行程规划", "description": "规划机酒"}],
                },
            )
        if request.url.path == "/rpc":
            payload = json.loads(request.content.decode("utf-8"))
            rpc_calls.append(payload)
            if payload["method"] == "message/stream":
                ev1 = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": "1",
                        "result": {
                            "id": "rtask-1",
                            "contextId": "ctx-77",
                            "status": {"state": "working"},
                        },
                    },
                    ensure_ascii=False,
                )
                ev2 = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": "1",
                        "result": {
                            "id": "rtask-1",
                            "contextId": "ctx-77",
                            "artifact": {"parts": [{"kind": "text", "text": "建议先游西湖，"}]},
                        },
                    },
                    ensure_ascii=False,
                )
                ev3 = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": "1",
                        "result": {
                            "id": "rtask-1",
                            "contextId": "ctx-77",
                            "status": {
                                "state": "completed",
                                "message": {"parts": [{"kind": "text", "text": "晚上逛河坊街。"}]},
                            },
                            "final": True,
                        },
                    },
                    ensure_ascii=False,
                )
                sse = f"data: {ev1}\n\ndata: {ev2}\n\ndata: {ev3}\n\n"
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=sse.encode("utf-8"),
                )
            if payload["method"] == "tasks/cancel":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": payload["id"],
                        "result": {"status": {"state": "canceled"}},
                    },
                )
        return httpx.Response(404)

    drv = A2ADriver(
        bot_id="a2a-trip",
        config={"agent_url": "https://agent.example.invalid", "api_key": "a2a-secret-token"},
        http_transport=httpx.MockTransport(_handler),
    )
    health = await drv.health_check()
    assert health.healthy is True
    assert "LangGraph 旅行规划师" in health.detail

    sink = _RecordingSink()
    await drv.subscribe_events(sink)
    await drv.dispatch_turn(
        TurnContext(
            turn_id="a1",
            node_id="esp32-01",
            bot_id="a2a-trip",
            session_id="sess-trip",
            modality=TurnModality.TEXT,
            text="杭州一日游怎么安排",
        )
    )
    await asyncio.wait_for(sink.done_event.wait(), timeout=3.0)
    finals = [
        e.payload.text for e in sink.events if e.event_type == "text_delta" and e.payload.final
    ]
    assert finals == ["建议先游西湖，晚上逛河坊街。"]

    # 第二轮自动带回 contextId=ctx-77
    sink.done_event.clear()
    await drv.dispatch_turn(
        TurnContext(
            turn_id="a2",
            node_id="esp32-01",
            bot_id="a2a-trip",
            session_id="sess-trip",
            modality=TurnModality.TEXT,
            text="加上美食推荐",
        )
    )
    await asyncio.wait_for(sink.done_event.wait(), timeout=3.0)
    assert rpc_calls[-1]["params"]["message"]["contextId"] == "ctx-77"
    await drv.close()


async def test_acp_local_real_subprocess_streaming_and_physical_permission_approval(
    tmp_path: Path,
) -> None:
    """使用真实 Python 子进程模拟标准 ACP JSON-RPC 代理，验证流式吐字与实体按键物理审批闭环。"""
    fake_acp = tmp_path / "fake_acp_agent.py"
    fake_acp.write_text(
        "\n".join(
            [
                "import json, sys",
                "def emit(obj):",
                "    print(json.dumps(obj, ensure_ascii=False), flush=True)",
                "for raw in sys.stdin:",
                "    line = raw.strip()",
                "    if not line:",
                "        continue",
                "    msg = json.loads(line)",
                "    method = msg.get('method')",
                "    rid = msg.get('id')",
                "    if method == 'initialize':",
                "        emit({'jsonrpc': '2.0', 'id': rid, 'result': {'protocolVersion': 1}})",
                "    elif method == 'session/new':",
                "        emit({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': 'acp-s-1'}})",
                "    elif method == 'session/prompt':",
                "        emit({",
                "            'jsonrpc': '2.0', 'method': 'session/update',",
                "            'params': {'update': {",
                "                'sessionUpdate': 'agent_message_chunk',",
                "                'content': {'type': 'text', 'text': '正在检查桌面文件，'},",
                "            }},",
                "        })",
                "        emit({",
                "            'jsonrpc': '2.0', 'id': 9001, 'method': 'session/request_permission',",
                "            'params': {",
                "                'toolCall': {",
                "                    'title': '删除临时日志', 'kind': 'delete',",
                "                    'rawInput': 'rm demo.log',",
                "                },",
                "                'options': [",
                "                    {'optionId': 'opt-allow', 'kind': 'allow_once'},",
                "                    {'optionId': 'opt-deny', 'kind': 'reject_once'},",
                "                ],",
                "            },",
                "        })",
                "        perm_resp = json.loads(sys.stdin.readline().strip())",
                "        outcome = perm_resp.get('result', {}).get('outcome', {})",
                "        chosen = outcome.get('optionId', '')",
                "        tail = (",
                "            '已获物理按键批准并执行完成！'",
                "            if chosen == 'opt-allow'",
                "            else '用户按键拒绝了操作。'",
                "        )",
                "        emit({",
                "            'jsonrpc': '2.0', 'method': 'session/update',",
                "            'params': {'update': {",
                "                'sessionUpdate': 'agent_message_chunk',",
                "                'content': {'type': 'text', 'text': tail},",
                "            }},",
                "        })",
                "        emit({'jsonrpc': '2.0', 'id': rid, 'result': {'stopReason': 'end_turn'}})",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    drv = AcpLocalDriver(
        bot_id="claude-code",
        config={
            "command": sys.executable,
            "args": [str(fake_acp)],
            "protocol_mode": "acp",
            "working_dir": str(tmp_path),
        },
    )
    hc = await drv.health_check()
    assert hc.healthy is True

    sink = _RecordingSink()
    await drv.subscribe_events(sink)
    ack = await drv.dispatch_turn(
        TurnContext(
            turn_id="acp-1",
            node_id="esp32-desk",
            bot_id="claude-code",
            session_id="sess-acp",
            modality=TurnModality.TEXT,
            text="帮我清理临时日志",
        )
    )
    assert ack.accepted is True

    # 等待子进程发来 session/request_permission 并转化为标准 approval_prompt 事件
    await asyncio.wait_for(sink.approval_event.wait(), timeout=5.0)
    ap_ev = next(e for e in sink.events if e.event_type == "approval_prompt")
    assert ap_ev.payload.title == "删除临时日志"

    # 模拟用户按下桌宠实体确认键，向 ACP 子进程回写批准裁决
    ap_ack = await drv.submit_approval(
        ap_ev.payload.approval_id,
        ApprovalDecision(
            approval_id=ap_ev.payload.approval_id,
            interaction_id=ap_ev.payload.interaction_id,
            decision=ApprovalDecisionValue.APPROVE,
            nonce_token="n" * 40,
            source=ApprovalSource.PHYSICAL_BUTTON,
            node_id="esp32-desk",
        ),
    )
    assert ap_ack.accepted is True

    await asyncio.wait_for(sink.done_event.wait(), timeout=5.0)
    finals = [
        e.payload.text for e in sink.events if e.event_type == "text_delta" and e.payload.final
    ]
    assert finals == ["正在检查桌面文件，已获物理按键批准并执行完成！"]
    await drv.close()

    # 边界：不存在的 CLI 命令 health_check 清晰报错不崩溃
    missing_drv = AcpLocalDriver(
        bot_id="missing-cli",
        config={"command": "nonexistent_botbod_cli_xyz_999"},
    )
    miss_hc = await missing_drv.health_check()
    assert miss_hc.healthy is False
    assert "nonexistent_botbod_cli_xyz_999" in miss_hc.detail
    await missing_drv.close()


async def test_im_gateway_discord_feishu_dingtalk_and_satori_protocols() -> None:
    """验证 IM 通用长连网关新增 4 大协议：Discord Gateway、飞书 WS、钉钉 Stream 与 Satori v1。"""
    # 1. Discord Gateway：HELLO -> IDENTIFY + 过滤自身 + 回流消息
    fake_discord_ws = _FakeWebSocket(
        [
            {"op": 10, "d": {"heartbeat_interval": 41250}},
            {"op": 0, "t": "READY", "d": {"user": {"id": "bot-self-1"}}},
            {
                "op": 0,
                "t": "MESSAGE_CREATE",
                "d": {
                    "id": "m-self",
                    "channel_id": "ch-1",
                    "author": {"id": "bot-self-1"},
                    "content": "忽略我",
                },
            },
            {
                "op": 0,
                "t": "MESSAGE_CREATE",
                "d": {
                    "id": "m-2",
                    "channel_id": "ch-1",
                    "author": {"id": "ai-9"},
                    "content": "Discord 机器人回复",
                },
            },
        ]
    )

    @asynccontextmanager
    async def _dc_ws(_url: str):
        yield fake_discord_ws

    dc_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json={"url": "wss://gateway.discord.gg", "id": "m-sent"})
    )
    dc = ImGatewayDriver(
        bot_id="discord-bot",
        config={
            "provider": "discord_gateway",
            "discord_bot_token": "dc-secret-tok",
            "discord_channel_id": "ch-1",
            "auto_start_listener": False,
        },
        http_transport=dc_transport,
        ws_connector=_dc_ws,
    )
    sink_dc = _RecordingSink()
    await dc.subscribe_events(sink_dc)
    count = await dc.run_discord_gateway_once()
    assert count == 1
    assert fake_discord_ws.sent[0]["op"] == 2  # 自动回复 IDENTIFY
    assert any(
        e.event_type == "text_delta" and e.payload.text == "Discord 机器人回复"
        for e in sink_dc.events
    )
    await dc.close()

    # 2. 飞书 WebSocket 长连：发消息 + 收 im.message.receive_v1 + 回发 ACK
    fake_fs_ws = _FakeWebSocket(
        [
            {
                "header": {"event_id": "ev-fs-1", "event_type": "im.message.receive_v1"},
                "event": {
                    "sender": {"sender_type": "user"},
                    "message": {
                        "message_id": "om_2",
                        "chat_id": "oc_chat_1",
                        "content": json.dumps({"text": "飞书助手已收到"}),
                    },
                },
            }
        ]
    )

    @asynccontextmanager
    async def _fs_ws(_url: str):
        yield fake_fs_ws

    def _fs_http(req: httpx.Request) -> httpx.Response:
        if "tenant_access_token" in req.url.path:
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "t-feishu-sec", "expire": 7200}
            )
        if "callback/ws/endpoint" in req.url.path:
            return httpx.Response(
                200, json={"code": 0, "data": {"URL": "wss://msg-frontier.feishu.cn/ws"}}
            )
        return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_1"}})

    fs = ImGatewayDriver(
        bot_id="feishu-bot",
        config={
            "provider": "feishu_ws",
            "feishu_app_id": "cli_123",
            "feishu_app_secret": "fs-secret-999",
            "feishu_chat_id": "oc_chat_1",
            "auto_start_listener": False,
        },
        http_transport=httpx.MockTransport(_fs_http),
        ws_connector=_fs_ws,
    )
    sink_fs = _RecordingSink()
    await fs.subscribe_events(sink_fs)
    await fs.dispatch_turn(
        TurnContext(
            turn_id="fs1",
            node_id="esp32-1",
            bot_id="feishu-bot",
            session_id="s-fs",
            modality=TurnModality.TEXT,
            text="查周报",
        )
    )
    assert await fs.run_feishu_ws_once() == 1
    assert fake_fs_ws.sent[0]["event_id"] == "ev-fs-1"
    assert any(
        e.event_type == "text_delta" and e.payload.text == "飞书助手已收到" for e in sink_fs.events
    )
    await fs.close()

    # 3. 钉钉 Stream 模式：connections/open + CALLBACK 解析 + 200 ACK
    fake_dt_ws = _FakeWebSocket(
        [
            {"type": "SYSTEM", "headers": {"messageId": "ping-1"}, "data": "{}"},
            {
                "type": "CALLBACK",
                "headers": {"messageId": "dt-msg-2"},
                "data": json.dumps({"text": {"content": "钉钉助理回复"}}),
            },
        ]
    )

    @asynccontextmanager
    async def _dt_ws(_url: str):
        yield fake_dt_ws

    dt_http = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            json={
                "accessToken": "dt-tok-1",
                "expireIn": 7200,
                "endpoint": "wss://wss-open-connection.dingtalk.com/connect",
                "ticket": "tkt-1",
            },
        )
    )
    dt = ImGatewayDriver(
        bot_id="dingtalk-bot",
        config={
            "provider": "dingtalk_stream",
            "dingtalk_client_id": "ding_cid",
            "dingtalk_client_secret": "ding_sec",
            "auto_start_listener": False,
        },
        http_transport=dt_http,
        ws_connector=_dt_ws,
    )
    sink_dt = _RecordingSink()
    await dt.subscribe_events(sink_dt)
    assert await dt.run_dingtalk_stream_once() == 1
    assert len(fake_dt_ws.sent) == 2
    assert fake_dt_ws.sent[1]["headers"]["messageId"] == "dt-msg-2"
    assert any(
        e.event_type == "text_delta" and e.payload.text == "钉钉助理回复" for e in sink_dt.events
    )
    await dt.close()

    # 4. Satori v1 统一协议客户端：IDENTIFY -> READY -> message-created -> message.create
    fake_sat_ws = _FakeWebSocket(
        [
            {"op": 4, "body": {"logins": [{"self_id": "qq-bot-1", "platform": "onebot"}]}},
            {
                "op": 0,
                "body": {
                    "type": "message-created",
                    "channel": {"id": "grp-99"},
                    "user": {"id": "qq-bot-1"},
                    "message": {"id": "m-echo", "content": "自身回声应忽略"},
                },
            },
            {
                "op": 0,
                "body": {
                    "type": "message-created",
                    "channel": {"id": "grp-99"},
                    "user": {"id": "ai-peer"},
                    "message": {"id": "m-ok", "content": "QQ 群里的 AI 回复来啦"},
                },
            },
        ]
    )

    @asynccontextmanager
    async def _sat_ws(_url: str):
        yield fake_sat_ws

    sat_sent_bodies: list[dict[str, Any]] = []

    def _sat_http(req: httpx.Request) -> httpx.Response:
        sat_sent_bodies.append(json.loads(req.content.decode("utf-8")) if req.content else {})
        return httpx.Response(200, json=[{"id": "sat-sent-1"}])

    sat = ImGatewayDriver(
        bot_id="satori-bot",
        config={
            "provider": "satori",
            "satori_base_url": "http://127.0.0.1:5140",
            "satori_channel_id": "grp-99",
            "satori_token": "sat-secret",
            "auto_start_listener": False,
        },
        http_transport=httpx.MockTransport(_sat_http),
        ws_connector=_sat_ws,
    )
    sink_sat = _RecordingSink()
    await sat.subscribe_events(sink_sat)
    assert await sat.run_satori_ws_once() == 1
    assert fake_sat_ws.sent[0] == {"op": 3, "body": {"token": "sat-secret"}}
    assert any(
        e.event_type == "text_delta" and e.payload.text == "QQ 群里的 AI 回复来啦"
        for e in sink_sat.events
    )
    await sat.dispatch_turn(
        TurnContext(
            turn_id="s1",
            node_id="esp32-1",
            bot_id="satori-bot",
            session_id="sess-sat",
            modality=TurnModality.TEXT,
            text="发一条测试消息",
        )
    )
    assert sat_sent_bodies[-1]["channel_id"] == "grp-99"
    await sat.close()


async def test_local_discovery_and_paste_anything_url_sniffer() -> None:
    """验证本机 CLI/端口自动发现与 Paste Anything 多协议智能地址嗅探。"""

    # 1. 自动发现本机 CLI 与本地 Ollama / OpenClaw
    def _mock_local_http(req: httpx.Request) -> httpx.Response:
        if req.url.port == 11434 and req.url.path == "/api/tags":
            return httpx.Response(
                200, json={"models": [{"name": "qwen2.5:7b"}, {"name": "llama3.2"}]}
            )
        if req.url.port == 18789 and req.url.path == "/health":
            return httpx.Response(200, text="openclaw gateway ok")
        raise httpx.ConnectError("refused")

    disc = await discover_local_bots(
        which_fn=lambda name: f"/usr/local/bin/{name}" if name in {"claude", "openclaw"} else None,
        http_transport=httpx.MockTransport(_mock_local_http),
    )
    ids = {item["id"] for item in disc["candidates"]}
    assert {"claude-code", "openclaw-acp", "ollama-local", "openclaw-local"}.issubset(ids)
    ollama_item = next(i for i in disc["candidates"] if i["id"] == "ollama-local")
    assert ollama_item["models"] == ["qwen2.5:7b", "llama3.2"]

    # 2. Paste Anything 嗅探各协议
    def _mock_sniff(req: httpx.Request) -> httpx.Response:
        host = req.url.host
        if host == "a2a.example.invalid" and req.url.path == "/.well-known/agent-card.json":
            return httpx.Response(
                200,
                json={
                    "name": "CrewAI 助手",
                    "url": "https://a2a.example.invalid",
                    "skills": [{"id": "s1", "name": "检索"}],
                },
            )
        if host == "dify.example.invalid" and req.url.path == "/v1/parameters":
            return httpx.Response(200, json={"opening_statement": "欢迎", "user_input_form": []})
        if host == "llm.example.invalid" and req.url.path == "/v1/models":
            return httpx.Response(200, json={"object": "list", "data": [{"id": "deepseek-chat"}]})
        if host == "satori.example.invalid" and req.url.path == "/v1/login.get":
            return httpx.Response(200, json={"platform": "onebot", "self_id": "10086"})
        return httpx.Response(404)

    transport = httpx.MockTransport(_mock_sniff)

    r_a2a = await sniff_bot_url("https://a2a.example.invalid", http_transport=transport)
    assert r_a2a["protocol"] == "a2a" and r_a2a["recipe_id"] == "a2a-agent"

    r_dify = await sniff_bot_url("https://dify.example.invalid", http_transport=transport)
    assert r_dify["protocol"] == "dify" and r_dify["recipe_id"] == "dify"

    r_llm = await sniff_bot_url(
        "https://llm.example.invalid/v1/chat/completions", http_transport=transport
    )
    assert r_llm["recipe_id"] == "openai-compatible" and r_llm["models"] == ["deepseek-chat"]

    r_sat = await sniff_bot_url("https://satori.example.invalid", http_transport=transport)
    assert r_sat["protocol"] == "satori" and r_sat["recipe_id"] == "satori"

    r_mcp = await sniff_bot_url("https://hub.example.invalid/mcp", http_transport=transport)
    assert r_mcp["protocol"] == "mcp" and r_mcp["driver"] == "mcp-bidirectional"

    r_fallback = await sniff_bot_url(
        "https://flow.example.invalid/webhook/abc", http_transport=transport
    )
    assert r_fallback["protocol"] == "n8n" and r_fallback["recipe_id"] == "n8n"

    # 边界：拒绝内嵌账号密码或非法协议 URL
    with pytest.raises(AdapterError):
        await sniff_bot_url("https://user:pass@evil.example.invalid", http_transport=transport)
    with pytest.raises(AdapterError):
        await sniff_bot_url("file:///etc/passwd", http_transport=transport)
    # 避免未使用变量告警
    assert uuid.uuid4().hex


async def test_a2a_cancel_input_required_dedup_and_cleanup() -> None:
    """回归验证 A2A canceled 映射、input-required 追问续传、尾帧去重与内存回收。"""
    rpc_seen: list[dict[str, Any]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        if "agent-card" in req.url.path:
            return httpx.Response(
                200,
                json={
                    "name": "规划智能体",
                    "url": "https://a2a.example.invalid/rpc",
                    "capabilities": {"streaming": True},
                },
            )
        payload = json.loads(req.content.decode("utf-8"))
        rpc_seen.append(payload)
        user_txt = payload["params"]["message"]["parts"][0]["text"]
        if user_txt == "cancel-me":
            sse = (
                'data: {"jsonrpc":"2.0","id":"1","result":'
                '{"id":"rt-c","status":{"state":"canceled"},"final":true}}\n\n'
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse.encode()
            )
        if user_txt == "need-input":
            sse = (
                'data: {"jsonrpc":"2.0","id":"1","result":'
                '{"id":"rt-ask","contextId":"ctx-ask",'
                '"artifact":{"parts":[{"kind":"text","text":"请问出发日期是哪天？"}]}}}\n\n'
                'data: {"jsonrpc":"2.0","id":"1","result":'
                '{"id":"rt-ask","contextId":"ctx-ask",'
                '"status":{"state":"input-required",'
                '"message":{"parts":[{"kind":"text","text":"请问出发日期是哪天？"}]}},'
                '"final":true}}\n\n'
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse.encode()
            )
        sse = (
            'data: {"jsonrpc":"2.0","id":"1","result":'
            '{"id":"rt-done","contextId":"ctx-ask",'
            '"status":{"state":"completed",'
            '"message":{"parts":[{"kind":"text","text":"已记录明天出发"}]}},"final":true}}\n\n'
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse.encode()
        )

    drv = A2ADriver(
        bot_id="a2a-reg",
        config={"agent_url": "https://a2a.example.invalid/.well-known/agent-card.json"},
        http_transport=httpx.MockTransport(_handler),
    )
    sink = _RecordingSink()
    await drv.subscribe_events(sink)

    # 1. canceled 状态准确映射为 TaskDoneFinalState.CANCELLED 且回收 _remote_task_ids
    await drv.dispatch_turn(
        TurnContext(
            turn_id="c1",
            node_id="n1",
            bot_id="a2a-reg",
            session_id="s-c",
            modality=TurnModality.TEXT,
            text="cancel-me",
        )
    )
    await asyncio.wait_for(sink.done_event.wait(), timeout=3.0)
    done_ev = [e for e in sink.events if e.event_type == "task_done"][-1]
    assert done_ev.payload.final_state.value == "cancelled"
    assert drv._remote_task_ids == {}

    # 2. input-required 去重尾帧文本 + 发射 LISTENING 状态 + 下轮自动透传 taskId
    sink.events.clear()
    sink.done_event.clear()
    await drv.dispatch_turn(
        TurnContext(
            turn_id="c2",
            node_id="n1",
            bot_id="a2a-reg",
            session_id="s-ask",
            modality=TurnModality.TEXT,
            text="need-input",
        )
    )
    await asyncio.wait_for(sink.done_event.wait(), timeout=3.0)
    finals = [
        e.payload.text for e in sink.events if e.event_type == "text_delta" and e.payload.final
    ]
    assert finals == ["请问出发日期是哪天？"]
    assert any(
        e.event_type == "agent_status" and e.payload.state.value == "listening"
        for e in sink.events
    )

    sink.done_event.clear()
    await drv.dispatch_turn(
        TurnContext(
            turn_id="c3",
            node_id="n1",
            bot_id="a2a-reg",
            session_id="s-ask",
            modality=TurnModality.TEXT,
            text="明天",
        )
    )
    await asyncio.wait_for(sink.done_event.wait(), timeout=3.0)
    assert rpc_seen[-1]["params"]["message"].get("taskId") == "rt-ask"
    assert rpc_seen[-1]["params"]["message"].get("contextId") == "ctx-ask"
    await drv.close()


async def test_acp_local_large_frame_stderr_drain_and_approval_errors(tmp_path: Path) -> None:
    """回归验证 ACP 超 64KB 响应行、256KB stderr 排空防死锁与未知审批拒收。"""
    big_acp = tmp_path / "big_acp.py"
    big_acp.write_text(
        "\n".join(
            [
                "import json, sys",
                "def emit(o):",
                "    print(json.dumps(o), flush=True)",
                "for raw in sys.stdin:",
                "    msg = json.loads(raw)",
                "    m, rid = msg.get('method'), msg.get('id')",
                "    if m == 'initialize':",
                "        emit({'jsonrpc':'2.0','id':rid,'result':{'protocolVersion':1}})",
                "    elif m == 'session/new':",
                "        emit({'jsonrpc':'2.0','id':rid,'result':{'sessionId':'s-big'}})",
                "    elif m == 'session/prompt':",
                "        sys.stderr.write('E' * (256 * 1024)); sys.stderr.flush()",
                "        upd = {'sessionUpdate':'agent_message_chunk',"
                "'content':{'type':'text','text':'A'*90000}}",
                "        emit({'jsonrpc':'2.0','method':'session/update',"
                "'params':{'update':upd}})",
                "        emit({'jsonrpc':'2.0','id':rid,'result':{'stopReason':'end_turn'}})",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    drv = AcpLocalDriver(
        bot_id="acp-big-ok",
        config={"command": sys.executable, "args": [str(big_acp)], "timeout_s": 5.0},
    )
    sink = _RecordingSink()
    await drv.subscribe_events(sink)
    await drv.dispatch_turn(
        TurnContext(
            turn_id="b1",
            node_id="n1",
            bot_id="acp-big-ok",
            session_id="s-b1",
            modality=TurnModality.TEXT,
            text="big",
        )
    )
    await asyncio.wait_for(sink.done_event.wait(), timeout=5.0)
    finals = [
        e.payload.text for e in sink.events if e.event_type == "text_delta" and e.payload.final
    ]
    assert len(finals) == 1 and len(finals[0]) == 90000

    # 未知 approval_id 必须抛 APPROVAL_EXPIRED 而非假装接受
    unknown_aid = str(uuid.uuid4())
    with pytest.raises(AdapterError) as exc_info:
        await drv.submit_approval(
            unknown_aid,
            ApprovalDecision(
                approval_id=unknown_aid,
                interaction_id=str(uuid.uuid4()),
                decision=ApprovalDecisionValue.APPROVE,
                nonce_token="n" * 40,
                source=ApprovalSource.PHYSICAL_BUTTON,
                node_id="n1",
            ),
        )
    assert exc_info.value.code.value == "APPROVAL_EXPIRED"
    await drv.close()


async def test_im_gateway_feishu_pb_discord_heartbeat_dingtalk_guard_and_fifo() -> None:
    """回归验证飞书 Protobuf 二进制帧、Discord 心跳、钉钉空目标拦截与 FIFO 匹配。"""
    from botbod_hub.northbridge.drivers.im_gateway import (
        decode_feishu_pb_frame,
        encode_feishu_pb_frame,
    )

    # 1. 飞书真实二进制 Protobuf 帧（ping -> pong + data event -> 回流文本与二进制 200 ACK）
    pb_ping = encode_feishu_pb_frame(
        seq_id=1, log_id=10, service=1, method=0, headers={"type": "ping"}
    )
    fs_event_json = json.dumps(
        {
            "header": {"event_id": "ev-pb-1", "event_type": "im.message.receive_v1"},
            "event": {
                "sender": {"sender_type": "user"},
                "message": {
                    "message_id": "om_pb_1",
                    "chat_id": "oc_1",
                    "content": json.dumps({"text": "飞书 Protobuf 解码成功"}),
                },
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")
    pb_data = encode_feishu_pb_frame(
        seq_id=2,
        log_id=11,
        service=1,
        method=1,
        headers={"type": "event"},
        payload=fs_event_json,
    )

    class _RawWs:
        def __init__(self, frames: list[Any]) -> None:
            self._frames = list(frames)
            self.sent: list[Any] = []

        async def send(self, frame: Any) -> None:
            self.sent.append(frame)

        def __aiter__(self):
            return self

        async def __anext__(self) -> Any:
            if not self._frames:
                raise StopAsyncIteration
            return self._frames.pop(0)

    raw_fs_ws = _RawWs([pb_ping, pb_data])

    @asynccontextmanager
    async def _fs_pb_conn(_url: str):
        yield raw_fs_ws

    fs = ImGatewayDriver(
        bot_id="feishu-pb",
        config={
            "provider": "feishu_ws",
            "feishu_app_id": "cli_pb",
            "feishu_app_secret": "sec_pb",
            "feishu_chat_id": "oc_1",
            "auto_start_listener": False,
        },
        http_transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json={"code": 0, "data": {"URL": "wss://fs.test/ws"}})
        ),
        ws_connector=_fs_pb_conn,
    )
    sink_fs = _RecordingSink()
    await fs.subscribe_events(sink_fs)
    assert await fs.run_feishu_ws_once() == 1
    assert len(raw_fs_ws.sent) == 2
    pong_dec = decode_feishu_pb_frame(raw_fs_ws.sent[0])
    assert pong_dec["headers"].get("type") == "pong"
    ack_dec = decode_feishu_pb_frame(raw_fs_ws.sent[1])
    assert json.loads(ack_dec["payload"].decode("utf-8"))["code"] == 200
    assert any(
        e.event_type == "text_delta" and e.payload.text == "飞书 Protobuf 解码成功"
        for e in sink_fs.events
    )
    await fs.close()

    # 2. Discord Gateway 记录序列号 s 并在 op=1 请求时携带最新 last_seq
    dc = ImGatewayDriver(
        bot_id="dc-seq",
        config={
            "provider": "discord_gateway",
            "discord_bot_token": "tok",
            "discord_channel_id": "ch-1",
            "auto_start_listener": False,
        },
        http_transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})),
    )
    await dc.process_discord_payload({"op": 0, "s": 42, "t": "READY", "d": {"user": {"id": "u1"}}})
    hb_reply, _ = await dc.process_discord_payload({"op": 1, "d": None})
    assert hb_reply == {"op": 1, "d": 42}
    await dc.close()

    # 3. 钉钉缺少发送目标时抛明确错误，收到入站 sessionWebhook 后可自动用于回发
    dt_posts: list[str] = []
    dt = ImGatewayDriver(
        bot_id="dt-guard",
        config={
            "provider": "dingtalk_stream",
            "dingtalk_client_id": "c1",
            "dingtalk_client_secret": "s1",
            "auto_start_listener": False,
        },
        http_transport=httpx.MockTransport(
            lambda req: (dt_posts.append(str(req.url)), httpx.Response(200, json={"ok": True}))[1]
        ),
    )
    with pytest.raises(AdapterError) as dt_exc:
        await dt.dispatch_turn(
            TurnContext(
                turn_id="d1",
                node_id="n1",
                bot_id="dt-guard",
                session_id="s1",
                modality=TurnModality.TEXT,
                text="无目标应报错",
            )
        )
    assert dt_exc.value.code.value == "PROTOCOL_ERROR"

    # 收到入站 sessionWebhook 后再次派发应自动走 sessionWebhook 成功发送
    await dt.process_dingtalk_stream_frame(
        {
            "type": "CALLBACK",
            "headers": {"messageId": "m-1"},
            "data": json.dumps(
                {
                    "text": {"content": "你好"},
                    "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=abc",
                }
            ),
        }
    )
    ack_ok = await dt.dispatch_turn(
        TurnContext(
            turn_id="d2",
            node_id="n1",
            bot_id="dt-guard",
            session_id="s1",
            modality=TurnModality.TEXT,
            text="已缓存会话 webhook",
        )
    )
    assert ack_ok.accepted is True
    assert any("sendBySession" in u for u in dt_posts)
    await dt.close()


async def test_discovery_no_404_false_positive_and_no_cors_responses_misdetection() -> None:
    """回归验证 404 端口零误报、CORS 网关不误判 OpenResponses 与 Open WebUI 识别。"""
    # 1. 所有本地端口返回 404 时，本地服务发现数量必须严格为 0
    disc_404 = await discover_local_bots(
        which_fn=lambda _: None,
        http_transport=httpx.MockTransport(lambda _r: httpx.Response(404, text="not found")),
    )
    assert disc_404["count"] == 0

    # 2. n8n 本地发现预填 webhook_url（匹配 n8n.yaml 真实字段名）
    def _n8n_local(req: httpx.Request) -> httpx.Response:
        if req.url.port == 5678 and req.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        raise httpx.ConnectError("refused")

    disc_n8n = await discover_local_bots(
        which_fn=lambda _: None,
        http_transport=httpx.MockTransport(_n8n_local),
    )
    n8n_cand = next(c for c in disc_n8n["candidates"] if c["id"] == "n8n-local")
    assert n8n_cand["prefill"]["webhook_url"] == "http://127.0.0.1:5678/webhook/botbod"

    # 3. 启用 CORS 预检（OPTIONS -> 204）但不支持 /v1/responses 的普通网关必须识别为 openai-chat
    def _mock_sniff(req: httpx.Request) -> httpx.Response:
        if req.method == "OPTIONS":
            return httpx.Response(204)
        if req.url.host == "chat-only.example.invalid" and req.url.path == "/v1/models":
            return httpx.Response(200, json={"object": "list", "data": [{"id": "gpt-4o-mini"}]})
        if req.url.host == "owui.example.invalid" and req.url.path == "/api/config":
            return httpx.Response(
                200,
                json={"name": "Open WebUI", "default_models": "llama3.2", "features": {}},
            )
        return httpx.Response(404)

    tr = httpx.MockTransport(_mock_sniff)
    r_chat = await sniff_bot_url("https://chat-only.example.invalid", http_transport=tr)
    assert r_chat["protocol"] == "openai-chat"
    assert r_chat["prefill"]["preset"] == "openai-chat"

    r_owui = await sniff_bot_url("https://owui.example.invalid", http_transport=tr)
    assert r_owui["protocol"] == "open-webui"
    assert r_owui["recipe_id"] == "open-webui"
    assert r_owui["prefill"]["model"] == "llama3.2"
