"""下一代北桥第一阶段测试：声明式 YAML 配方库、流式 HTTP/SSE 引擎与边吐字边合成 TTS。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from botbod_hub.config import HubConfig
from botbod_hub.core.hub_core import HubCore
from botbod_hub.core.models import (
    AdapterError,
    AdapterErrorCode,
    HealthState,
    OutboundEvent,
    TaskDoneFinalState,
    TurnContext,
    TurnModality,
)
from botbod_hub.media.models import SynthesizedAudio
from botbod_hub.northbridge import (
    HttpDeclarativeDriver,
    eval_stream_condition,
    extract_jsonpath,
    get_default_recipe_registry,
    render_template_string,
    render_template_value,
)
from botbod_hub.registry.models import DeviceProtocol, DeviceRegistrationInput


class _RecordingSink:
    def __init__(self) -> None:
        self.events: list[OutboundEvent] = []
        self.done_event = asyncio.Event()

    async def emit(self, event: OutboundEvent) -> None:
        self.events.append(event)
        if event.event_type in {"task_done", "task_error"}:
            self.done_event.set()


def test_builtin_yaml_recipes_catalog_integrity() -> None:
    """全部官方内置 YAML 配方均须合法解析，覆盖 5 大引擎且敏感字段全部标记 writeOnly。"""
    reg = get_default_recipe_registry()
    all_recipes = reg.load_all()
    assert len(all_recipes) >= 20

    # 验证首批核心生态配方与 5 大引擎全部就位
    expected_ids = {
        "gemini-direct",
        "openclaw",
        "dify",
        "fastgpt",
        "coze-api",
        "ollama",
        "open-webui",
        "n8n",
        "openai-compatible",
        "a2a-agent",
        "claude-code",
        "codex-cli",
        "gemini-cli",
        "openclaw-acp",
        "grok-mcp",
        "claude-channel",
        "chatgpt-mcp",
        "openai-dots-mcp",
        "feishu",
        "dingtalk",
        "discord",
        "telegram",
        "slack",
        "satori",
    }
    assert expected_ids.issubset(all_recipes.keys())

    drivers_covered = {r.driver for r in all_recipes.values()}
    assert drivers_covered == {
        "http-declarative",
        "a2a",
        "acp-local",
        "mcp-bidirectional",
        "im-gateway",
    }

    for recipe in all_recipes.values():
        schema = recipe.to_config_schema()
        props = schema["properties"]
        for field in recipe.fields:
            if field.secret:
                assert props[field.key].get("writeOnly") is True
        suggested = recipe.resolved_bot_id_suggestion()
        assert 3 <= len(suggested) <= 64


def test_safe_template_jsonpath_and_stream_conditions() -> None:
    """校验安全模板渲染、多候选 JSONPath 提取与逻辑组合流条件求值。"""
    ctx = {
        "base_url": "https://api.example.com",
        "session": {"remote_id": ""},
        "turn": {"text": "你好"},
    }
    assert (
        render_template_string("{{ base_url }}/v1/{{ session.remote_id | default('new') }}", ctx)
        == "https://api.example.com/v1/new"
    )
    rendered_body = render_template_value(
        {"q": "{{ turn.text }}", "cid": "{{ session.remote_id | default('') }}"},
        ctx,
    )
    assert rendered_body == {"q": "你好", "cid": ""}

    sample = {"choices": [{"delta": {"content": "世界"}}], "meta": {"id": "resp-1"}}
    assert extract_jsonpath(sample, "$.answer | $.choices[0].delta.content") == "世界"
    assert extract_jsonpath(sample, "$.missing[0].x") is None

    assert (
        eval_stream_condition(
            "event == 'conversation.message.delta' and $.type == 'answer'",
            event_name="conversation.message.delta",
            raw_data="{}",
            parsed_json={"type": "answer"},
        )
        is True
    )
    assert (
        eval_stream_condition(
            "event == 'conversation.message.delta' and $.type == 'answer'",
            event_name="conversation.message.delta",
            raw_data="{}",
            parsed_json={"type": "follow_up"},
        )
        is False
    )
    assert (
        eval_stream_condition(
            "event in ['message', 'agent_message']",
            event_name="agent_message",
            raw_data="{}",
            parsed_json={},
        )
        is True
    )


async def test_http_declarative_openai_chat_and_openresponses_streaming() -> None:
    """验证 OpenAI Chat 与 OpenClaw OpenResponses 流式吐字、多轮续传与 401 密钥脱敏。"""
    seen_requests: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        seen_requests.append(
            {"url": str(request.url), "headers": dict(request.headers), "body": body}
        )
        if request.url.path == "/v1/chat/completions":
            sse = (
                'data: {"id":"c1","choices":[{"delta":{"content":"你好，"}}]}\n\n'
                'data: {"id":"c1","choices":[{"delta":{"content":"我是开源流式助手！"}}]}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse.encode("utf-8"),
            )
        if request.url.path == "/v1/responses":
            sse = (
                "event: response.output_text.delta\n"
                'data: {"type":"response.output_text.delta",'
                '"delta":"OpenClaw ","response":{"id":"resp_99"}}\n\n'
                "event: response.output_text.delta\n"
                'data: {"type":"response.output_text.delta","delta":"已接通！"}\n\n'
                "event: response.completed\n"
                'data: {"type":"response.completed","response":{"id":"resp_99"}}\n\n'
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse.encode("utf-8"),
            )
        if request.url.path == "/unauthorized/v1/chat/completions":
            return httpx.Response(401, text="invalid key sk-top-secret-key-88888")
        return httpx.Response(200, json={"data": [{"id": "qwen2.5:7b"}]})

    transport = httpx.MockTransport(_handler)

    # 1. OpenAI Chat 预设流式 + 历史上下文延续
    chat_driver = HttpDeclarativeDriver(
        bot_id="ollama-bot",
        config={
            "base_url": "http://127.0.0.1:11434",
            "model": "qwen2.5:7b",
            "preset": "openai-chat",
        },
        http_transport=transport,
    )
    sink = _RecordingSink()
    await chat_driver.subscribe_events(sink)
    ack = await chat_driver.dispatch_turn(
        TurnContext(
            turn_id="t1",
            node_id="node-1",
            bot_id="ollama-bot",
            session_id="sess-1",
            modality=TurnModality.TEXT,
            text="介绍一下你自己",
        )
    )
    assert ack.accepted is True
    await asyncio.wait_for(sink.done_event.wait(), timeout=3.0)
    deltas = [e for e in sink.events if e.event_type == "text_delta"]
    assert [d.payload.text for d in deltas if not d.payload.final] == [
        "你好，",
        "我是开源流式助手！",
    ]
    assert any(d.payload.final and d.payload.text == "你好，我是开源流式助手！" for d in deltas)

    # 第二轮应自动附带上一轮 user + assistant 历史
    sink.done_event.clear()
    await chat_driver.dispatch_turn(
        TurnContext(
            turn_id="t2",
            node_id="node-1",
            bot_id="ollama-bot",
            session_id="sess-1",
            modality=TurnModality.TEXT,
            text="再说一句",
        )
    )
    await asyncio.wait_for(sink.done_event.wait(), timeout=3.0)
    second_messages = seen_requests[-1]["body"]["messages"]
    assert len(second_messages) == 3
    assert second_messages[1]["role"] == "assistant"
    await chat_driver.close()

    # 2. OpenClaw OpenResponses 配方：验证 previous_response_id 自动续传
    openclaw_recipe = get_default_recipe_registry().get("openclaw")
    assert openclaw_recipe is not None
    oc_driver = HttpDeclarativeDriver(
        bot_id="openclaw-bot",
        config={"base_url": "http://127.0.0.1:18789", "token": "gw-secret-001"},
        recipe=openclaw_recipe,
        http_transport=transport,
    )
    sink_oc = _RecordingSink()
    await oc_driver.subscribe_events(sink_oc)
    await oc_driver.dispatch_turn(
        TurnContext(
            turn_id="t3",
            node_id="node-1",
            bot_id="openclaw-bot",
            session_id="sess-oc",
            modality=TurnModality.TEXT,
            text="你好 OpenClaw",
        )
    )
    await asyncio.wait_for(sink_oc.done_event.wait(), timeout=3.0)
    assert any(
        e.event_type == "text_delta" and e.payload.final and e.payload.text == "OpenClaw 已接通！"
        for e in sink_oc.events
    )
    sink_oc.done_event.clear()
    await oc_driver.dispatch_turn(
        TurnContext(
            turn_id="t4",
            node_id="node-1",
            bot_id="openclaw-bot",
            session_id="sess-oc",
            modality=TurnModality.TEXT,
            text="继续",
        )
    )
    await asyncio.wait_for(sink_oc.done_event.wait(), timeout=3.0)
    assert seen_requests[-1]["body"].get("previous_response_id") == "resp_99"
    await oc_driver.close()

    # 3. 401 鉴权失败必须严格脱敏，严禁泄露 API Key 明文
    bad_driver = HttpDeclarativeDriver(
        bot_id="bad-auth",
        config={
            "base_url": "http://127.0.0.1:9999/unauthorized",
            "api_key": "sk-top-secret-key-88888",
            "preset": "openai-chat",
        },
        http_transport=transport,
    )
    sink_bad = _RecordingSink()
    await bad_driver.subscribe_events(sink_bad)
    await bad_driver.dispatch_turn(
        TurnContext(
            turn_id="t5",
            node_id="node-1",
            bot_id="bad-auth",
            session_id="sess-bad",
            modality=TurnModality.TEXT,
            text="测试",
        )
    )
    await asyncio.wait_for(sink_bad.done_event.wait(), timeout=3.0)
    err_ev = next(e for e in sink_bad.events if e.event_type == "task_error")
    assert err_ev.payload.code == AdapterErrorCode.AUTH_INVALID
    assert "sk-top-secret-key-88888" not in err_ev.payload.message
    await bad_driver.close()


async def test_declarative_dify_coze_and_n8n_recipes_end_to_end() -> None:
    """使用官方 YAML 配方零代码跑通 Dify SSE、Coze V3 过滤与 n8n 同步 JSON 响应。"""
    recorded_bodies: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        recorded_bodies.append(body)
        if request.url.path == "/v1/chat-messages":
            sse = (
                "event: message\n"
                'data: {"event":"message","answer":"今天北京晴天，",'
                '"conversation_id":"conv-dify-7"}\n\n'
                "event: message\n"
                'data: {"event":"message","answer":"气温 22 度。",'
                '"conversation_id":"conv-dify-7"}\n\n'
                "event: message_end\n"
                'data: {"event":"message_end","conversation_id":"conv-dify-7"}\n\n'
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse.encode()
            )
        if request.url.path == "/v3/chat":
            sse = (
                "event: conversation.message.delta\n"
                'data: {"type":"answer","content":"扣子回复成功","conversation_id":"cz-1"}\n\n'
                "event: conversation.message.delta\n"
                'data: {"type":"follow_up","content":"猜你想问：不应该朗读我"}\n\n'
                "event: done\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse.encode()
            )
        if request.url.path == "/webhook/botbod":
            return httpx.Response(200, json={"output": "n8n 工作流执行完毕"})
        return httpx.Response(404)

    transport = httpx.MockTransport(_handler)
    reg = get_default_recipe_registry()

    # Dify 两轮对话验证 conversation_id 自动携带
    dify_drv = HttpDeclarativeDriver(
        bot_id="dify-bot",
        config={"base_url": "https://dify.example.invalid", "api_key": "app-secret-1"},
        recipe=reg.get("dify"),
        http_transport=transport,
    )
    sink = _RecordingSink()
    await dify_drv.subscribe_events(sink)
    await dify_drv.dispatch_turn(
        TurnContext(
            turn_id="d1",
            node_id="esp32-01",
            bot_id="dify-bot",
            session_id="s-dify",
            modality=TurnModality.TEXT,
            text="查天气",
        )
    )
    await asyncio.wait_for(sink.done_event.wait(), timeout=3.0)
    assert any(
        e.event_type == "text_delta"
        and e.payload.final
        and e.payload.text == "今天北京晴天，气温 22 度。"
        for e in sink.events
    )
    sink.done_event.clear()
    await dify_drv.dispatch_turn(
        TurnContext(
            turn_id="d2",
            node_id="esp32-01",
            bot_id="dify-bot",
            session_id="s-dify",
            modality=TurnModality.TEXT,
            text="明天呢",
        )
    )
    await asyncio.wait_for(sink.done_event.wait(), timeout=3.0)
    assert recorded_bodies[-1]["conversation_id"] == "conv-dify-7"
    await dify_drv.close()

    # Coze V3：只提取 type=='answer'，过滤掉 follow_up
    coze_drv = HttpDeclarativeDriver(
        bot_id="coze-stream",
        config={"base_url": "https://api.coze.cn", "coze_bot_id": "73001", "api_key": "pat_12345"},
        recipe=reg.get("coze-api"),
        http_transport=transport,
    )
    sink_cz = _RecordingSink()
    await coze_drv.subscribe_events(sink_cz)
    await coze_drv.dispatch_turn(
        TurnContext(
            turn_id="c1",
            node_id="esp32-01",
            bot_id="coze-stream",
            session_id="s-cz",
            modality=TurnModality.TEXT,
            text="你好",
        )
    )
    await asyncio.wait_for(sink_cz.done_event.wait(), timeout=3.0)
    final_cz = [
        e.payload.text for e in sink_cz.events if e.event_type == "text_delta" and e.payload.final
    ]
    assert final_cz == ["扣子回复成功"]
    await coze_drv.close()

    # n8n 非流式 JSON 同步响应
    n8n_drv = HttpDeclarativeDriver(
        bot_id="n8n-bot",
        config={"webhook_url": "https://n8n.example.invalid/webhook/botbod"},
        recipe=reg.get("n8n"),
        http_transport=transport,
    )
    sink_n8n = _RecordingSink()
    await n8n_drv.subscribe_events(sink_n8n)
    await n8n_drv.dispatch_turn(
        TurnContext(
            turn_id="n1",
            node_id="esp32-01",
            bot_id="n8n-bot",
            session_id="s-n8n",
            modality=TurnModality.TEXT,
            text="触发日程",
        )
    )
    await asyncio.wait_for(sink_n8n.done_event.wait(), timeout=3.0)
    final_n8n = [
        e.payload.text for e in sink_n8n.events if e.event_type == "text_delta" and e.payload.final
    ]
    assert final_n8n == ["n8n 工作流执行完毕"]

    # 边界：空文本轮次抛出 INVALID_TURN_CONTEXT
    with pytest.raises(AdapterError) as exc_info:
        await n8n_drv.dispatch_turn(
            TurnContext(
                turn_id="n2",
                node_id="esp32-01",
                bot_id="n8n-bot",
                session_id="s-n8n",
                modality=TurnModality.TEXT,
                text="   ",
            )
        )
    assert exc_info.value.code == AdapterErrorCode.INVALID_TURN_CONTEXT
    await n8n_drv.close()


async def test_hub_core_streaming_sentence_tts_low_latency_without_duplication(
    tmp_path: Path,
) -> None:
    """验证 HubCore 边吐字边按句合成 TTS：首句即播、汇总帧不重播、尾句收口且完整不漏字。"""
    cfg = HubConfig(
        http_host="127.0.0.1",
        http_port=8080,
        db_path=tmp_path / "db" / "hub.sqlite3",
        audit_ledger_path=tmp_path / "audit" / "ledger.jsonl",
        media_stub_mode="enabled",
    )
    core = HubCore(cfg)
    core.media.config = core.media.config.model_copy(update={"auto_tts_on_bot_reply": True})

    spoken_chunks: list[str] = []

    async def _fake_synthesize(text: str, **_kwargs: Any) -> SynthesizedAudio:
        spoken_chunks.append(text)
        return SynthesizedAudio(
            audio_bytes=b"RIFF" + b"\x00" * 60,
            mime_type="audio/wav",
            codec="pcm16le",
            sample_rate_hz=16000,
            engine_id="fake-real-tts",
            duration_ms=300,
            text_sha256="0" * 64,
            sanitized_text=text,
            sanitized_text_bytes=len(text.encode("utf-8")),
        )

    core._has_real_tts_engine = lambda: True  # type: ignore[method-assign]
    core.media.synthesize = _fake_synthesize  # type: ignore[method-assign]

    await core.startup()
    try:
        node_id = "esp32-stream-01"
        await core.register_device(
            DeviceRegistrationInput(
                node_id=node_id,
                display_name="流式测试鸭",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32s3",
                device_family="desktop_companion",
                model_id="waveshare-s3-175c",
                firmware_version="0.2.0",
            )
        )
        sub = core.event_bus.subscribe(node_id=node_id, event_types=("tts_audio",))

        # 模拟流式引擎分片吐出两句话，外加最后一条汇总 final=True 与 task_done
        await core._on_adapter_outbound_event(
            OutboundEvent.text_delta(
                bot_id="openclaw-bot",
                session_id="sess-s1",
                text="今天北京天气晴朗，",
                final=False,
                task_id="tsk-1",
                node_id=node_id,
            )
        )
        await core._on_adapter_outbound_event(
            OutboundEvent.text_delta(
                bot_id="openclaw-bot",
                session_id="sess-s1",
                text="非常适合出门散步。",
                final=False,
                task_id="tsk-1",
                node_id=node_id,
            )
        )
        # 第一句刚吐出句号就应该立刻触发首句 TTS 音频，而无需等到 task_done！
        first_audio = sub.get_nowait()
        assert first_audio.payload["final"] is False
        assert first_audio.payload["source"] == "auto_bot_reply_stream"
        assert first_audio.payload["text"] == "今天北京天气晴朗，非常适合出门散步。"

        # 吐出第二句尾段（不带句号）+ 汇总帧 + task_done
        await core._on_adapter_outbound_event(
            OutboundEvent.text_delta(
                bot_id="openclaw-bot",
                session_id="sess-s1",
                text="记得带好太阳镜",
                final=False,
                task_id="tsk-1",
                node_id=node_id,
            )
        )
        await core._on_adapter_outbound_event(
            OutboundEvent.text_delta(
                bot_id="openclaw-bot",
                session_id="sess-s1",
                text="今天北京天气晴朗，非常适合出门散步。记得带好太阳镜",
                final=True,
                task_id="tsk-1",
                node_id=node_id,
            )
        )
        await core._on_adapter_outbound_event(
            OutboundEvent.task_done(
                bot_id="openclaw-bot",
                session_id="sess-s1",
                final_state=TaskDoneFinalState.COMPLETED,
                summary_text="今天北京天气晴朗，非常适合出门散步。记得带好太阳镜",
                task_id="tsk-1",
                node_id=node_id,
            )
        )

        tail_audio = sub.get_nowait()
        assert tail_audio.payload["final"] is True
        assert tail_audio.payload["text"] == "记得带好太阳镜"
        assert sub.qsize == 0
        # 全程严格只合成 2 段，零重复播报
        assert spoken_chunks == ["今天北京天气晴朗，非常适合出门散步。", "记得带好太阳镜"]
        sub.close()
    finally:
        await core.shutdown()


async def test_http_declarative_url_dedup_sse_spaces_openresponses_id_and_errors() -> None:
    """回归验证 URL 前缀去重、SSE 空格保留、OpenResponses 会话 ID 防污染与流内错误拦截。"""
    reg = get_default_recipe_registry()

    # 1. 模板 URL 多余斜杠规范化 + default 布尔字面量保类型
    assert (
        render_template_string("{{ base_url }}/v1/chat", {"base_url": "https://api.example.com/"})
        == "https://api.example.com/v1/chat"
    )
    rendered_typed = render_template_value({"stream": "{{ flag | default(false) }}"}, {})
    assert rendered_typed["stream"] is False

    # 2. Dify 填 /v1 后缀不再拼出 /v1/v1；FastGPT 填 /api 不再拼出 /api/api；n8n 探活同源 /healthz
    seen_urls: list[str] = []

    def _probe_handler(req: httpx.Request) -> httpx.Response:
        seen_urls.append(str(req.url))
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(_probe_handler)

    dify_drv = HttpDeclarativeDriver(
        bot_id="dify-dedup",
        config={"base_url": "http://192.168.1.10/v1", "api_key": "app-k"},
        recipe=reg.get("dify"),
        http_transport=transport,
    )
    _, dify_url, _, _, _, _ = dify_drv._resolve_request_and_stream(
        TurnContext(
            turn_id="1",
            node_id="n1",
            bot_id="dify-dedup",
            session_id="s1",
            modality=TurnModality.TEXT,
            text="hi",
        ),
        "hi",
    )
    assert dify_url == "http://192.168.1.10/v1/chat-messages"
    await dify_drv.health_check()
    await dify_drv.close()

    fg_drv = HttpDeclarativeDriver(
        bot_id="fg-dedup",
        config={"base_url": "https://api.fastgpt.in/api", "api_key": "fg-k"},
        recipe=reg.get("fastgpt"),
        http_transport=transport,
    )
    await fg_drv.health_check()
    await fg_drv.close()

    n8n_drv = HttpDeclarativeDriver(
        bot_id="n8n-dedup",
        config={"webhook_url": "http://127.0.0.1:5678/webhook/botbod"},
        recipe=reg.get("n8n"),
        http_transport=transport,
    )
    await n8n_drv.health_check()
    await n8n_drv.close()

    assert seen_urls == [
        "http://192.168.1.10/v1/parameters",
        "https://api.fastgpt.in/api/v1/models",
        "http://127.0.0.1:5678/healthz",
    ]

    # 3. OpenResponses 中间事件 item id 不污染 previous_response_id
    def _resp_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/responses":
            sse = (
                "event: response.created\n"
                'data: {"type":"response.created","response":{"id":"resp_correct"}}\n\n'
                "event: response.output_item.added\n"
                'data: {"type":"response.output_item.added","id":"item_wrong_999"}\n\n'
                "event: response.output_text.delta\n"
                'data: {"type":"response.output_text.delta","delta":"Hello"}\n\n'
                "event: response.output_text.delta\n"
                'data: {"type":"response.output_text.delta","delta":" world"}\n\n'
                "event: response.completed\n"
                'data: {"type":"response.completed"}\n\n'
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse.encode()
            )
        if req.url.path == "/v1/chat/completions":
            # 流内 HTTP 200 错误帧必须触发 task_error 而非静默成功
            sse = 'data: {"error":{"message":"rate limit exceeded"}}\n\n'
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse.encode()
            )
        if req.url.path == "/raw-sse":
            # 纯文本 SSE 保留 token 前导空格（W3C 仅剥离冒号后单空格）
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b"data: Hello\n\ndata:  world\n\n",
            )
        return httpx.Response(404)

    rt = httpx.MockTransport(_resp_handler)
    oc = HttpDeclarativeDriver(
        bot_id="oc-sess",
        config={"base_url": "http://127.0.0.1:18789", "preset": "openai-responses"},
        http_transport=rt,
    )
    sink = _RecordingSink()
    await oc.subscribe_events(sink)
    await oc.dispatch_turn(
        TurnContext(
            turn_id="r1",
            node_id="n1",
            bot_id="oc-sess",
            session_id="s-oc",
            modality=TurnModality.TEXT,
            text="hi",
        )
    )
    await asyncio.wait_for(sink.done_event.wait(), timeout=3.0)
    assert oc._remote_session_ids.get("s-oc") == "resp_correct"
    assert any(
        e.event_type == "text_delta" and e.payload.final and e.payload.text == "Hello world"
        for e in sink.events
    )
    await oc.close()

    # 4. 流内错误帧拦截
    err_drv = HttpDeclarativeDriver(
        bot_id="err-chat",
        config={"base_url": "http://127.0.0.1:4000", "preset": "openai-chat"},
        http_transport=rt,
    )
    sink_err = _RecordingSink()
    await err_drv.subscribe_events(sink_err)
    await err_drv.dispatch_turn(
        TurnContext(
            turn_id="e1",
            node_id="n1",
            bot_id="err-chat",
            session_id="s-e1",
            modality=TurnModality.TEXT,
            text="test",
        )
    )
    await asyncio.wait_for(sink_err.done_event.wait(), timeout=3.0)
    err_events = [e for e in sink_err.events if e.event_type == "task_error"]
    assert len(err_events) == 1
    assert "rate limit exceeded" in err_events[0].payload.message
    await err_drv.close()

    # 5. 英文句号与小数点保护 + 超长句逗号柔和切分
    en_sents, en_rem = HubCore._pop_ready_tts_sentences("Version 3.14 is ready. Next line")
    assert en_sents == ["Version 3.14 is ready."]
    assert en_rem == "Next line"

    long_no_period = (
        "这是一段非常非常长的没有句末标点的连续播报内容，"
        "后面紧跟着很长很长的补充说明文字用于验证首字延迟"
    )
    clause_sents, clause_rem = HubCore._pop_ready_tts_sentences(long_no_period)
    assert clause_sents == ["这是一段非常非常长的没有句末标点的连续播报内容，"]
    assert clause_rem.startswith("后面紧跟着")


def test_gemini_direct_recipe_catalog_and_schema() -> None:
    """验证 gemini-direct 首发配方正确加载、排在云端 API 首位且 api_key 标记 writeOnly。"""
    reg = get_default_recipe_registry()
    recipe = reg.get("gemini-direct")
    assert recipe is not None
    assert recipe.driver == "http-declarative"
    assert recipe.preset == "gemini-native"
    assert recipe.category == "cloud-api"
    assert recipe.priority == 1
    assert recipe.resolved_bot_id_suggestion() == "gemini-direct"

    cloud_recipes = [item for item in reg.list_sorted() if item.category == "cloud-api"]
    assert cloud_recipes
    assert cloud_recipes[0].id == "gemini-direct"

    schema = recipe.to_config_schema()
    props = schema["properties"]
    assert props["api_key"]["writeOnly"] is True
    assert "api_key" not in schema["required"]
    assert props["model"]["default"] == "gemini-3.5-flash-lite"
    assert props["base_url"]["default"] == "https://generativelanguage.googleapis.com/v1beta"
    assert props["base_url"]["x_advanced"] is True
    assert props["system_prompt"]["x_advanced"] is True
    assert props["system_prompt"]["default"]


async def test_http_declarative_gemini_native_streaming_and_multiturn() -> None:
    """验证 gemini-native 预设：请求头鉴权、多轮上下文转换、模型名规范化与 SSE 多块吐字。"""
    seen_requests: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        seen_requests.append(
            {
                "method": request.method,
                "url": str(request.url),
                "path": request.url.path,
                "query": dict(request.url.params),
                "headers": dict(request.headers),
                "body": body,
            }
        )
        if request.url.path.endswith("/models/gemini-2.5-flash:streamGenerateContent"):
            sse = (
                # 首包空文本应平滑跳过，不发空增量事件
                'data: {"candidates":[{"content":{"role":"model","parts":[{"text":""}]}}]}\n\n'
                # 单帧内同时包含思考草稿与多段正文 parts，应跳过思考并完整拼出两段正文
                'data: {"candidates":[{"content":{"role":"model","parts":['
                '{"text":"内部思考过程不应朗读","thought":true},'
                '{"text":"你好呀，"},'
                '{"text":"今天过得开心吗？"}]}}]}\n\n'
                # 后续文本分片
                'data: {"candidates":[{"content":{"role":"model","parts":['
                '{"text":"我随时陪你聊！"}]}}]}\n\n'
                # 结束元信息帧不含 content，安全收尾
                'data: {"candidates":[{"finishReason":"STOP","index":0}],'
                '"usageMetadata":{"totalTokenCount":20}}\n\n'
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse.encode("utf-8"),
            )
        return httpx.Response(404, text="not found")

    transport = httpx.MockTransport(_handler)
    recipe = get_default_recipe_registry().get("gemini-direct")
    assert recipe is not None

    driver = HttpDeclarativeDriver(
        bot_id="gemini-direct",
        config={
            "api_key": "test-gemini-direct-key-123456",
            "model": "models/gemini-2.5-flash",
            "system_prompt": "你是可爱的桌面语音精灵，回答简短温暖。",
        },
        recipe=recipe,
        http_transport=transport,
    )
    sink = _RecordingSink()
    await driver.subscribe_events(sink)

    ack = await driver.dispatch_turn(
        TurnContext(
            turn_id="g1",
            node_id="esp32-01",
            bot_id="gemini-direct",
            session_id="sess-gemini",
            modality=TurnModality.TEXT,
            text="打个招呼吧",
        )
    )
    assert ack.accepted is True
    await asyncio.wait_for(sink.done_event.wait(), timeout=3.0)

    # 校验首轮请求 URL、query 参数、请求头鉴权及请求体结构
    first_req = seen_requests[0]
    assert first_req["method"] == "POST"
    assert first_req["path"] == "/v1beta/models/gemini-2.5-flash:streamGenerateContent"
    assert "models/models/" not in first_req["url"]
    assert first_req["query"] == {"alt": "sse"}
    assert "test-gemini-direct-key-123456" not in first_req["url"]
    assert first_req["headers"].get("x-goog-api-key") == "test-gemini-direct-key-123456"
    assert "authorization" not in first_req["headers"]

    first_body = first_req["body"]
    assert first_body["contents"] == [{"role": "user", "parts": [{"text": "打个招呼吧"}]}]
    assert first_body["systemInstruction"] == {
        "parts": [{"text": "你是可爱的桌面语音精灵，回答简短温暖。"}]
    }
    assert first_body["generationConfig"] == {"maxOutputTokens": 512}

    # 校验流式增量吐字、汇总帧与 task_done 收尾
    deltas = [e for e in sink.events if e.event_type == "text_delta"]
    assert [d.payload.text for d in deltas if not d.payload.final] == [
        "你好呀，今天过得开心吗？",
        "我随时陪你聊！",
    ]
    assert all("内部思考" not in d.payload.text for d in deltas)
    assert [d.payload.text for d in deltas if d.payload.final] == [
        "你好呀，今天过得开心吗？我随时陪你聊！"
    ]
    done_ev = next(e for e in sink.events if e.event_type == "task_done")
    assert done_ev.payload.final_state == TaskDoneFinalState.COMPLETED

    # 第二轮应将上一轮 user/assistant 历史转换为 Gemini user/model 角色
    sink.done_event.clear()
    await driver.dispatch_turn(
        TurnContext(
            turn_id="g2",
            node_id="esp32-01",
            bot_id="gemini-direct",
            session_id="sess-gemini",
            modality=TurnModality.TEXT,
            text="讲个冷笑话",
        )
    )
    await asyncio.wait_for(sink.done_event.wait(), timeout=3.0)

    second_contents = seen_requests[-1]["body"]["contents"]
    assert second_contents == [
        {"role": "user", "parts": [{"text": "打个招呼吧"}]},
        {"role": "model", "parts": [{"text": "你好呀，今天过得开心吗？我随时陪你聊！"}]},
        {"role": "user", "parts": [{"text": "讲个冷笑话"}]},
    ]
    await driver.close()

    # 自定义反代基础地址与流内错误帧脱敏验证
    def _proxy_err_handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(
            {
                "method": request.method,
                "url": str(request.url),
                "path": request.url.path,
                "query": dict(request.url.params),
                "headers": dict(request.headers),
                "body": json.loads(request.content.decode("utf-8")) if request.content else {},
            }
        )
        sse = (
            'data: {"error":{"code":429,'
            '"message":"Quota exceeded for key test-gemini-proxy-key-556677"}}\n\n'
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=sse.encode("utf-8"),
        )

    proxy_drv = HttpDeclarativeDriver(
        bot_id="gemini-proxy",
        config={
            "base_url": "https://proxy.example.invalid/gemini/v1beta/",
            "api_key": "test-gemini-proxy-key-556677",
            "model": "gemini-3.5-flash",
        },
        recipe=recipe,
        http_transport=httpx.MockTransport(_proxy_err_handler),
    )
    sink_proxy = _RecordingSink()
    await proxy_drv.subscribe_events(sink_proxy)
    await proxy_drv.dispatch_turn(
        TurnContext(
            turn_id="g3",
            node_id="esp32-01",
            bot_id="gemini-proxy",
            session_id="sess-proxy",
            modality=TurnModality.TEXT,
            text="测试反代",
        )
    )
    await asyncio.wait_for(sink_proxy.done_event.wait(), timeout=3.0)
    assert seen_requests[-1]["url"] == (
        "https://proxy.example.invalid/gemini/v1beta/"
        "models/gemini-3.5-flash:streamGenerateContent?alt=sse"
    )
    proxy_err = next(e for e in sink_proxy.events if e.event_type == "task_error")
    assert "Quota exceeded" in proxy_err.payload.message
    assert "test-gemini-proxy-key-556677" not in proxy_err.payload.message
    await proxy_drv.close()


async def test_http_declarative_gemini_native_env_key_fallback_and_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证配置留空 api_key 时按序兜底环境变量，且 401/403 报错严密脱敏不泄露明文。"""
    seen_headers: list[dict[str, str]] = []
    seen_urls: list[str] = []

    def _auth_fail_handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        seen_urls.append(str(request.url))
        key_val = request.headers.get("x-goog-api-key", "")
        if request.url.path.endswith("gemini-403-model:streamGenerateContent"):
            return httpx.Response(403, text=f"Forbidden for caller key {key_val}")
        return httpx.Response(401, text=f"Unauthorized token {key_val}")

    transport = httpx.MockTransport(_auth_fail_handler)
    recipe = get_default_recipe_registry().get("gemini-direct")
    assert recipe is not None

    # 1. 未配 api_key 且无环境变量：health_check 返回清晰中文提示，dispatch_turn 抛出 AUTH_INVALID
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("BOTBOD_MEDIA_API_KEY", raising=False)

    empty_drv = HttpDeclarativeDriver(
        bot_id="gemini-empty",
        config={},
        recipe=recipe,
        http_transport=transport,
    )
    hs_empty = await empty_drv.health_check()
    assert hs_empty.healthy is False
    assert hs_empty.status == HealthState.UNAVAILABLE
    assert "Gemini API Key" in hs_empty.detail

    with pytest.raises(AdapterError) as exc_info:
        await empty_drv.dispatch_turn(
            TurnContext(
                turn_id="ge-1",
                node_id="esp32-01",
                bot_id="gemini-empty",
                session_id="s-ge",
                modality=TurnModality.TEXT,
                text="你好",
            )
        )
    assert exc_info.value.code == AdapterErrorCode.AUTH_INVALID
    assert not seen_urls
    await empty_drv.close()

    # 2. 留空 api_key 时优先兜底读取 GEMINI_API_KEY，且 HTTP 403 报错必须彻底脱敏
    primary_secret = "test-gemini-env-primary-998877"
    media_secret = "test-gemini-media-fallback-665544"
    monkeypatch.setenv("GEMINI_API_KEY", primary_secret)
    monkeypatch.setenv("BOTBOD_MEDIA_API_KEY", media_secret)

    drv_primary = HttpDeclarativeDriver(
        bot_id="gemini-env-primary",
        config={"model": "gemini-403-model"},
        recipe=recipe,
        http_transport=transport,
    )
    sink_403 = _RecordingSink()
    await drv_primary.subscribe_events(sink_403)
    await drv_primary.dispatch_turn(
        TurnContext(
            turn_id="ge-2",
            node_id="esp32-01",
            bot_id="gemini-env-primary",
            session_id="s-ge2",
            modality=TurnModality.TEXT,
            text="测试 403 脱敏",
        )
    )
    await asyncio.wait_for(sink_403.done_event.wait(), timeout=3.0)
    assert seen_headers[-1].get("x-goog-api-key") == primary_secret
    assert primary_secret not in seen_urls[-1]
    err_403 = next(e for e in sink_403.events if e.event_type == "task_error")
    assert err_403.payload.code == AdapterErrorCode.AUTH_INVALID
    assert primary_secret not in err_403.payload.message
    await drv_primary.close()

    # 3. GEMINI_API_KEY 为空时继续兜底读取 BOTBOD_MEDIA_API_KEY，且 HTTP 401 报错同样脱敏
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    drv_media = HttpDeclarativeDriver(
        bot_id="gemini-env-media",
        config={"model": "gemini-401-model"},
        recipe=recipe,
        http_transport=transport,
    )
    sink_401 = _RecordingSink()
    await drv_media.subscribe_events(sink_401)
    await drv_media.dispatch_turn(
        TurnContext(
            turn_id="ge-3",
            node_id="esp32-01",
            bot_id="gemini-env-media",
            session_id="s-ge3",
            modality=TurnModality.TEXT,
            text="测试 401 脱敏",
        )
    )
    await asyncio.wait_for(sink_401.done_event.wait(), timeout=3.0)
    assert seen_headers[-1].get("x-goog-api-key") == media_secret
    assert media_secret not in seen_urls[-1]
    err_401 = next(e for e in sink_401.events if e.event_type == "task_error")
    assert err_401.payload.code == AdapterErrorCode.AUTH_INVALID
    assert media_secret not in err_401.payload.message
    await drv_media.close()


async def test_http_declarative_gemini_native_health_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 gemini-native 探活：默认 base_url、模型名去重、x-goog-api-key 鉴权及异常状态分类。"""
    seen_probes: list[dict[str, Any]] = []

    def _probe_handler(request: httpx.Request) -> httpx.Response:
        seen_probes.append(
            {
                "method": request.method,
                "url": str(request.url),
                "headers": dict(request.headers),
            }
        )
        if request.url.path == "/v1beta/models/gemini-3.5-flash-lite":
            return httpx.Response(200, json={"name": "models/gemini-3.5-flash-lite"})
        if request.url.path == "/v1beta/models/gemini-2.5-flash-lite":
            return httpx.Response(200, json={"name": "models/gemini-2.5-flash-lite"})
        if request.url.path == "/v1beta/models/gemini-bad-key":
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": 400,
                        "message": "API key not valid: test-gemini-bad-health-112233",
                        "status": "INVALID_ARGUMENT",
                    }
                },
            )
        if request.url.path == "/v1beta/models/gemini-forbidden":
            return httpx.Response(403, text="forbidden")
        return httpx.Response(404, text="model not found")

    transport = httpx.MockTransport(_probe_handler)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("BOTBOD_MEDIA_API_KEY", raising=False)

    # 1. 不传 recipe 与 base_url 时自动落到官方默认 v1beta 地址并 200 健康
    ok_drv = HttpDeclarativeDriver(
        bot_id="gemini-ok",
        config={"preset": "gemini-native", "api_key": "test-gemini-health-ok-001"},
        http_transport=transport,
    )
    hs_ok = await ok_drv.health_check()
    assert hs_ok.healthy is True
    assert hs_ok.status == HealthState.OK
    assert seen_probes[-1]["method"] == "GET"
    assert (
        seen_probes[-1]["url"]
        == "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite"
    )
    assert seen_probes[-1]["headers"].get("x-goog-api-key") == "test-gemini-health-ok-001"
    assert "test-gemini-health-ok-001" not in seen_probes[-1]["url"]
    await ok_drv.close()

    # 2. 带 models/ 前缀的模型名自动规范化，不重复拼接 models/models/
    lite_drv = HttpDeclarativeDriver(
        bot_id="gemini-lite",
        config={
            "preset": "gemini-native",
            "api_key": "test-gemini-health-ok-002",
            "model": "models/gemini-2.5-flash-lite",
        },
        http_transport=transport,
    )
    hs_lite = await lite_drv.health_check()
    assert hs_lite.healthy is True
    assert (
        seen_probes[-1]["url"]
        == "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash-lite"
    )
    await lite_drv.close()

    # 3. 400 API_KEY_INVALID 返回 UNAVAILABLE 且不泄露密钥明文
    bad_key_drv = HttpDeclarativeDriver(
        bot_id="gemini-bad-key",
        config={
            "preset": "gemini-native",
            "api_key": "test-gemini-bad-health-112233",
            "model": "gemini-bad-key",
        },
        http_transport=transport,
    )
    hs_bad = await bad_key_drv.health_check()
    assert hs_bad.healthy is False
    assert hs_bad.status == HealthState.UNAVAILABLE
    assert "test-gemini-bad-health-112233" not in hs_bad.detail
    await bad_key_drv.close()

    # 4. 403 鉴权失败与 404 模型不存在分别返回 UNAVAILABLE 与 DEGRADED
    forb_drv = HttpDeclarativeDriver(
        bot_id="gemini-forb",
        config={
            "preset": "gemini-native",
            "api_key": "test-gemini-forb-key-445566",
            "model": "gemini-forbidden",
        },
        http_transport=transport,
    )
    hs_forb = await forb_drv.health_check()
    assert hs_forb.healthy is False
    assert hs_forb.status == HealthState.UNAVAILABLE
    await forb_drv.close()

    missing_drv = HttpDeclarativeDriver(
        bot_id="gemini-missing",
        config={
            "preset": "gemini-native",
            "api_key": "test-gemini-missing-key-778899",
            "model": "gemini-nonexistent",
        },
        http_transport=transport,
    )
    hs_missing = await missing_drv.health_check()
    assert hs_missing.healthy is False
    assert hs_missing.status == HealthState.DEGRADED
    await missing_drv.close()
