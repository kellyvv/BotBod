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
