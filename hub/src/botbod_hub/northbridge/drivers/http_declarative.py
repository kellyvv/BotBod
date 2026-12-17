"""北桥引擎一：流式 HTTP 与声明式映射引擎（OpenAI / Responses / Gemini / Dify / Coze / n8n）。"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections import OrderedDict
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from botbod_hub.core.models import (
    AdapterError,
    AdapterErrorCode,
    DispatchAck,
    DispatchTaskStatus,
    HealthState,
    HealthStatus,
    OutboundEvent,
    TaskDoneFinalState,
    TerminalState,
    TurnContext,
    TurnModality,
)
from botbod_hub.northbridge.drivers.base import (
    NorthbridgeDriverBase,
    is_loopback_url,
    validate_http_url,
    validate_turn_context,
)
from botbod_hub.northbridge.recipes import (
    BotRecipe,
    RecipeRequestSpec,
    RecipeStreamSpec,
    eval_stream_condition,
    extract_jsonpath,
    render_template_string,
    render_template_value,
)

_MAX_SESSIONS = 512
_MAX_HISTORY_TURNS = 16
_GEMINI_DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
_GEMINI_DEFAULT_MODEL = "gemini-3.5-flash-lite"
_GEMINI_DEFAULT_MAX_OUTPUT_TOKENS = 512
_GEMINI_ENV_KEY_NAMES = ("GEMINI_API_KEY", "BOTBOD_MEDIA_API_KEY")
_ERROR_EVENT_NAMES = frozenset(
    {"error", "conversation.chat.failed", "response.failed", "run.failed"}
)


class _ZeroOutputUpstreamError(Exception):
    """上游在尚未向终端输出正文前返回业务/流内错误，供会话失效重建重试捕获。"""

    def __init__(self, adapter_error: AdapterError, raw_message: str) -> None:
        super().__init__(raw_message)
        self.adapter_error = adapter_error
        self.raw_message = raw_message


def _normalize_gemini_model(raw_model: Any) -> str:
    """规范化 Gemini 模型名称，移除多余前导斜杠与重复的 models/ 前缀。"""
    model = str(raw_model or "").strip().lstrip("/")
    while model.lower().startswith("models/"):
        model = model[7:].lstrip("/")
    return model or _GEMINI_DEFAULT_MODEL


def _extract_gemini_parts_text(parsed: Any) -> str:
    """提取 Gemini 响应帧中全部非思考文本分片，兼容多 parts 与首包空文本。"""
    if isinstance(parsed, list):
        return "".join(_extract_gemini_parts_text(item) for item in parsed)
    if not isinstance(parsed, Mapping):
        return ""
    candidates = parsed.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return ""
    first = candidates[0]
    if not isinstance(first, Mapping):
        return ""
    content = first.get("content")
    if not isinstance(content, Mapping):
        return ""
    parts = content.get("parts")
    if not isinstance(parts, list):
        return ""
    chunks: list[str] = []
    for part in parts:
        if not isinstance(part, Mapping):
            continue
        # 跳过 Gemini 思考模型的内部推理片段，避免直接播报思考草稿
        if part.get("thought") is True:
            continue
        text = part.get("text")
        if isinstance(text, str) and text:
            chunks.append(text)
    return "".join(chunks)


def _normalize_url_slashes(url: str) -> str:
    """合并除协议前缀外的多余连续斜杠（如 http://host//v1/chat -> http://host/v1/chat）。"""
    if "://" not in url:
        return url
    scheme, rest = url.split("://", 1)
    while "//" in rest:
        rest = rest.replace("//", "/")
    return f"{scheme}://{rest}"


def _join_url_dedup_prefix(base: str, suffix_path: str) -> str:
    """安全拼接基础地址与后缀路径，自动消除 /v1/v1 或 /api/api 等重复前缀段。"""
    clean_base = base.strip().rstrip("/")
    clean_suffix = suffix_path.strip()
    if not clean_suffix:
        return clean_base
    if not clean_suffix.startswith("/"):
        clean_suffix = f"/{clean_suffix}"
    if clean_base.lower().endswith(clean_suffix.lower()):
        return clean_base

    # 检查 base 末尾 1..2 段路径是否与 suffix 头部重合（如 /v1 + /v1/chat-messages）
    base_parts = [p for p in urlsplit(clean_base).path.split("/") if p]
    suffix_parts = [p for p in clean_suffix.split("/") if p]
    max_overlap = min(len(base_parts), len(suffix_parts), 2)
    for overlap in range(max_overlap, 0, -1):
        if [p.lower() for p in base_parts[-overlap:]] == [
            p.lower() for p in suffix_parts[:overlap]
        ]:
            trimmed = "/".join(suffix_parts[overlap:])
            return _normalize_url_slashes(f"{clean_base}/{trimmed}" if trimmed else clean_base)
    return _normalize_url_slashes(f"{clean_base}/{clean_suffix.lstrip('/')}")


def _dedup_rendered_url_prefix(base_url: str, rendered_url: str) -> str:
    """对声明式模板 {{ base_url }}/v1/... 渲染结果消除 /v1/v1 或 /api/api 重复拼接。"""
    norm = _normalize_url_slashes(rendered_url)
    clean_base = base_url.strip().rstrip("/")
    if not clean_base or not norm.startswith(clean_base):
        return norm
    tail = norm[len(clean_base) :]
    if tail.startswith("/"):
        return _join_url_dedup_prefix(clean_base, tail)
    return norm


class HttpDeclarativeDriver(NorthbridgeDriverBase):
    """基于声明式配方或 OpenAI/OpenResponses 内建预设的统一流式 HTTP/SSE 引擎。"""

    def __init__(
        self,
        *,
        bot_id: str,
        config: Mapping[str, Any] | None = None,
        recipe: BotRecipe | None = None,
        http_client: httpx.AsyncClient | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
        memory_store: Any | None = None,
    ) -> None:
        self._recipe = recipe
        merged: dict[str, Any] = {}
        if recipe is not None:
            for field in recipe.fields:
                if field.default is not None:
                    merged[field.key] = field.default
            merged.update(recipe.defaults)
        if config:
            for k, v in config.items():
                if v is not None and v != "":
                    merged[str(k)] = v.strip() if isinstance(v, str) else v

        preset = (
            str(merged.get("preset") or (recipe.preset if recipe is not None else "") or "")
            .strip()
            .lower()
        )
        secret_vals = [
            str(merged[k])
            for k in ("api_key", "token", "auth_token", "access_token", "webhook_secret")
            if isinstance(merged.get(k), str) and merged[k]
        ]
        if recipe is not None:
            for sk in recipe.secret_field_keys():
                if isinstance(merged.get(sk), str) and merged[sk]:
                    secret_vals.append(str(merged[sk]))
        if preset == "gemini-native":
            for env_name in _GEMINI_ENV_KEY_NAMES:
                env_val = os.environ.get(env_name, "").strip()
                if env_val:
                    secret_vals.append(env_val)

        super().__init__(bot_id=bot_id, secrets_to_mask=secret_vals)
        self._config: dict[str, Any] = merged
        self._preset: str = preset
        self._timeout_s: float = float(
            merged.get("timeout_s")
            or (recipe.request.timeout_s if recipe and recipe.request else 60.0)
        )
        self._base_url: str = (
            str(merged.get("base_url") or merged.get("webhook_url") or "").strip().rstrip("/")
        )
        if self._preset == "gemini-native" and not self._base_url:
            self._base_url = _GEMINI_DEFAULT_BASE_URL

        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            transport=http_transport,
            timeout=httpx.Timeout(self._timeout_s, connect=min(10.0, self._timeout_s)),
            trust_env=not is_loopback_url(self._base_url),
        )

        # 多轮会话状态：按 (node_id, session_id) 隔离云端会话标识与历史，支持 SQLite 恢复
        self._memory_store: Any | None = memory_store
        self._scoped_remote_session_ids: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._remote_session_ids: OrderedDict[str, str] = OrderedDict()
        self._scoped_chat_histories: OrderedDict[tuple[str, str], list[dict[str, str]]] = (
            OrderedDict()
        )
        self._chat_histories: OrderedDict[str, list[dict[str, str]]] = OrderedDict()

    def bind_memory_store(self, memory_store: Any | None) -> None:
        """在注册或热重载阶段按需挂载持久化会话存储，用于恢复云端会话标识。"""
        if memory_store is not None and self._memory_store is None:
            self._memory_store = memory_store

    @staticmethod
    def _session_scope_key(node_id: str, session_id: str) -> tuple[str, str]:
        clean_node = (node_id or "").strip() or "default"
        clean_sess = (session_id or "").strip() or "default"
        return clean_node, clean_sess

    def _get_remote_session_id(self, node_id: str, session_id: str) -> str:
        """按 (node_id, bot_id, session_id) 隔离读取云端会话标识，未命中时回查 SQLite。"""
        scope_key = self._session_scope_key(node_id, session_id)
        cached = self._scoped_remote_session_ids.get(scope_key)
        if cached:
            self._scoped_remote_session_ids.move_to_end(scope_key)
            return cached

        store = self._memory_store
        if store is not None and callable(getattr(store, "get_remote_session_id", None)):
            try:
                persisted = store.get_remote_session_id(scope_key[0], self.bot_id, scope_key[1])
            except Exception:  # noqa: BLE001
                persisted = None
            if isinstance(persisted, str) and persisted.strip():
                clean = persisted.strip()
                self._scoped_remote_session_ids[scope_key] = clean
                self._scoped_remote_session_ids.move_to_end(scope_key)
                while len(self._scoped_remote_session_ids) > _MAX_SESSIONS:
                    self._scoped_remote_session_ids.popitem(last=False)
                self._remote_session_ids[scope_key[1]] = clean
                self._remote_session_ids.move_to_end(scope_key[1])
                while len(self._remote_session_ids) > _MAX_SESSIONS:
                    self._remote_session_ids.popitem(last=False)
                return clean

        # 兼容单设备或旧测试手动注入 self._remote_session_ids[session_id] 的场景；
        # 一旦已有其他 node_id 为同一 session_id 建立作用域记录，则严格禁止跨设备回退复用。
        has_other_node_scope = any(
            sess == scope_key[1] and nid != scope_key[0]
            for nid, sess in self._scoped_remote_session_ids
        )
        if not has_other_node_scope:
            fallback = self._remote_session_ids.get(scope_key[1], "")
            if isinstance(fallback, str) and fallback.strip():
                return fallback.strip()
        return ""

    def _clear_remote_session_id(self, node_id: str, session_id: str) -> None:
        """清除已失效的云端会话标识（同步清理内存缓存与 SQLite 持久化记录）。"""
        scope_key = self._session_scope_key(node_id, session_id)
        removed = self._scoped_remote_session_ids.pop(scope_key, None)
        if removed is None or self._remote_session_ids.get(scope_key[1]) == removed:
            self._remote_session_ids.pop(scope_key[1], None)
        store = self._memory_store
        if store is not None and callable(getattr(store, "delete_remote_session_id", None)):
            try:
                store.delete_remote_session_id(scope_key[0], self.bot_id, scope_key[1])
            except Exception:  # noqa: BLE001
                pass

    def _get_chat_history(self, node_id: str, session_id: str) -> list[dict[str, str]]:
        scope_key = self._session_scope_key(node_id, session_id)
        scoped = self._scoped_chat_histories.get(scope_key)
        if scoped is not None:
            return list(scoped)
        has_other_node_scope = any(
            sess == scope_key[1] and nid != scope_key[0]
            for nid, sess in self._scoped_chat_histories
        )
        if not has_other_node_scope:
            return list(self._chat_histories.get(scope_key[1], []))
        return []

    @staticmethod
    def _is_stale_remote_session_error(status_code: int, err_body: str) -> bool:
        """判定上游错误（含 HTTP 4xx 与 HTTP 200 业务/流内错误）是否属于已保存云端会话失效。"""
        if status_code not in {200, 400, 404, 410, 422}:
            return False
        low = (err_body or "").lower()
        session_markers = (
            "conversation",
            "previous_response_id",
            "previous response",
            "response_id",
            "session",
            "thread",
            "会话",
        )
        failure_markers = (
            "not found",
            "not exist",
            "not exists",
            "does not exist",
            "not_found",
            "expired",
            "invalid",
            "deleted",
            "unknown",
            "不存在",
            "已过期",
            "过期",
            "已失效",
            "失效",
            "无效",
            "找不到",
        )
        return any(m in low for m in session_markers) and any(m in low for m in failure_markers)

    def _extract_stream_frame_error(
        self,
        parsed: Any,
        stream_spec: RecipeStreamSpec,
        *,
        event_name: str = "",
    ) -> tuple[str | None, bool]:
        """提取流内错误帧文本及是否属于鉴权错误，避免将 code==0 的成功事件误判为错误。"""
        if parsed is None:
            return None, False
        ev_low = (event_name or "").strip().lower()
        is_err_event = ev_low in _ERROR_EVENT_NAMES
        if isinstance(parsed, Mapping):
            raw_code = parsed.get("code")
            has_last_err = isinstance(parsed.get("last_error"), Mapping) and bool(
                parsed.get("last_error")
            )
            has_err_obj = parsed.get("error") is not None and parsed.get("error") != ""
            body_ev = str(parsed.get("event") or parsed.get("type") or "").strip().lower()
            if body_ev in _ERROR_EVENT_NAMES:
                is_err_event = True
            if (
                isinstance(raw_code, int)
                and not isinstance(raw_code, bool)
                and raw_code == 0
                and not has_last_err
                and not has_err_obj
                and not is_err_event
            ):
                return None, False
            if isinstance(raw_code, int) and not isinstance(raw_code, bool) and raw_code != 0:
                msg_val = (
                    extract_jsonpath(parsed, stream_spec.error_text)
                    if stream_spec.error_text
                    else None
                )
                msg_str = str(
                    msg_val or parsed.get("msg") or parsed.get("message") or f"code={raw_code}"
                ).strip()
                is_auth = raw_code in {401, 403, 4100, 4101} or any(
                    kw in msg_str.lower()
                    for kw in ("unauthorized", "invalid token", "invalid bearer", "api_key_invalid")
                )
                return msg_str, is_auth

        if stream_spec.error_text:
            err_val = extract_jsonpath(parsed, stream_spec.error_text)
            if (
                err_val is None
                and self._preset == "gemini-native"
                and isinstance(parsed, list)
                and parsed
            ):
                err_val = extract_jsonpath(parsed[0], stream_spec.error_text)
            if isinstance(err_val, str) and err_val.strip():
                msg_str = err_val.strip()
                is_auth = any(
                    kw in msg_str.lower()
                    for kw in ("unauthorized", "invalid token", "invalid bearer", "api_key_invalid")
                )
                return msg_str, is_auth
        return None, False

    def _extract_non_stream_error(
        self,
        parsed: Any,
        stream_spec: RecipeStreamSpec,
    ) -> tuple[str | None, bool]:
        """识别非流式 HTTP 200 JSON 业务错误，绝不把原始错误 JSON 当作正常回复播报。"""
        if not isinstance(parsed, Mapping):
            return None, False
        raw_code = parsed.get("code")
        if isinstance(raw_code, int) and not isinstance(raw_code, bool) and raw_code != 0:
            msg_val = (
                extract_jsonpath(parsed, stream_spec.error_text)
                if stream_spec.error_text
                else None
            )
            msg_str = str(
                msg_val or parsed.get("msg") or parsed.get("message") or f"code={raw_code}"
            ).strip()
            is_auth = raw_code in {401, 403, 4100, 4101} or any(
                kw in msg_str.lower()
                for kw in ("unauthorized", "invalid token", "invalid bearer", "api_key_invalid")
            )
            return msg_str, is_auth

        last_err = parsed.get("last_error")
        if isinstance(last_err, Mapping):
            le_msg = str(last_err.get("msg") or last_err.get("message") or "").strip()
            if le_msg:
                return le_msg, False

        err_obj = parsed.get("error")
        if isinstance(err_obj, Mapping):
            eo_msg = str(err_obj.get("message") or err_obj.get("msg") or "").strip()
            if eo_msg:
                is_auth = any(
                    kw in eo_msg.lower()
                    for kw in (
                        "unauthorized",
                        "invalid api key",
                        "api_key_invalid",
                        "invalid token",
                    )
                )
                return eo_msg, is_auth
        elif isinstance(err_obj, str) and err_obj.strip():
            return err_obj.strip(), False

        raw_status = parsed.get("status")
        body_ev = str(parsed.get("event") or parsed.get("type") or "").strip().lower()
        if (
            (isinstance(raw_status, int) and not isinstance(raw_status, bool) and raw_status >= 400)
            or body_ev in _ERROR_EVENT_NAMES
        ):
            msg_str = str(parsed.get("message") or parsed.get("msg") or "").strip()
            if msg_str:
                is_auth = raw_status in {401, 403}
                return msg_str, is_auth
        return None, False

    def _effective_api_key(self) -> str:
        for key in ("api_key", "token", "auth_token", "access_token"):
            val = self._config.get(key)
            if isinstance(val, str) and val.strip():
                cleaned = val.strip()
                self.register_secrets((cleaned,))
                return cleaned
        if self._preset == "gemini-native":
            for env_name in _GEMINI_ENV_KEY_NAMES:
                env_val = os.environ.get(env_name, "").strip()
                if env_val:
                    self.register_secrets((env_val,))
                    return env_val
        return ""

    def _resolve_request_and_stream(
        self,
        ctx: TurnContext,
        user_text: str,
    ) -> tuple[str, str, dict[str, str], dict[str, str], Any, RecipeStreamSpec]:
        """依据预设或声明式 YAML 配方渲染本次请求的 method/url/params/headers/body 与流提取规格。"""
        remote_id = self._get_remote_session_id(ctx.node_id, ctx.session_id)
        history = self._get_chat_history(ctx.node_id, ctx.session_id)
        system_prompt = str(self._config.get("system_prompt") or "").strip()

        # 组装 OpenAI 风格消息数组
        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.extend(history[-_MAX_HISTORY_TURNS * 2 :])
        messages.append({"role": "user", "content": user_text})

        preset = self._preset
        if not preset and self._recipe is None:
            preset = "openai-chat"

        # 预设 1：OpenAI Chat Completions 流式接口（/v1/chat/completions 或自定义 chat_path）
        if preset == "openai-chat":
            base = validate_http_url(self._base_url, field_name="base_url")
            chat_path = str(self._config.get("chat_path") or "/v1/chat/completions").strip()
            if base.endswith("/chat/completions") or base.endswith("/completions"):
                url = base
            else:
                url = _join_url_dedup_prefix(base, chat_path)

            headers: dict[str, str] = {"Content-Type": "application/json"}
            token = self._effective_api_key()
            if token:
                headers["Authorization"] = f"Bearer {token}"

            model = str(self._config.get("model") or "gpt-4o-mini").strip()
            body: dict[str, Any] = {
                "model": model,
                "messages": messages,
                "stream": True,
            }
            if self._config.get("chat_id_field"):
                body[str(self._config["chat_id_field"])] = ctx.session_id
            elif self._recipe and self._recipe.id == "fastgpt":
                body["chatId"] = ctx.session_id
                body["detail"] = False

            stream_spec = RecipeStreamSpec(
                format="sse",
                delta_text="$.choices[0].delta.content | $.message.content",
                reasoning_text="$.choices[0].delta.reasoning_content",
                session_id="$.id",
                done_when="data == '[DONE]'",
                error_text="$.error.message | $.error",
                fallback_text=(
                    "$.choices[0].message.content | $.message.content"
                    " | $.answer | $.text | $.reply"
                ),
            )
            return "POST", url, {}, headers, body, stream_spec

        # 预设 2：OpenResponses 流式接口（/v1/responses，如 OpenClaw Gateway 与 OpenAI Responses）
        if preset == "openai-responses":
            base = validate_http_url(self._base_url, field_name="base_url")
            resp_path = str(self._config.get("responses_path") or "/v1/responses").strip()
            if base.endswith("/responses"):
                url = base
            else:
                url = _join_url_dedup_prefix(base, resp_path)

            headers = {"Content-Type": "application/json"}
            token = self._effective_api_key()
            if token:
                headers["Authorization"] = f"Bearer {token}"

            model = str(self._config.get("model") or "openclaw/default").strip()
            body = {
                "model": model,
                "input": user_text,
                "stream": True,
            }
            if system_prompt:
                body["instructions"] = system_prompt
            if remote_id:
                body["previous_response_id"] = remote_id
            if ctx.session_id:
                body["metadata"] = {"session_id": ctx.session_id, "node_id": ctx.node_id}

            stream_spec = RecipeStreamSpec(
                format="sse",
                delta_when=(
                    "event == 'response.output_text.delta' or "
                    "$.type == 'response.output_text.delta' or "
                    "$.choices[0].delta.content"
                ),
                delta_text="$.delta | $.choices[0].delta.content | $.text",
                # 严格提取 response.id / response_id，避免被中间事件 item id 污染
                session_id="$.response.id | $.response_id",
                done_when=(
                    "event == 'response.completed' or "
                    "$.type == 'response.completed' or "
                    "data == '[DONE]'"
                ),
                error_text="$.error.message | $.response.error.message | $.error",
                fallback_text=(
                    "$.output_text | $.output[0].content[0].text | "
                    "$.choices[0].message.content | $.text"
                ),
            )
            return "POST", url, {}, headers, body, stream_spec

        # 预设 3：Google Gemini 原生流式接口（:streamGenerateContent?alt=sse）
        if preset == "gemini-native":
            base = validate_http_url(
                self._base_url or _GEMINI_DEFAULT_BASE_URL,
                field_name="base_url",
            )
            token = self._effective_api_key()
            if not token:
                raise AdapterError(
                    AdapterErrorCode.AUTH_INVALID,
                    (
                        "尚未配置 Gemini API Key，请填写 api_key "
                        "或设置环境变量 GEMINI_API_KEY / BOTBOD_MEDIA_API_KEY"
                    ),
                    retryable=False,
                )

            model = _normalize_gemini_model(self._config.get("model"))
            url = validate_http_url(
                _join_url_dedup_prefix(base, f"/models/{model}:streamGenerateContent"),
                field_name="url",
            )
            query_params = {"alt": "sse"}
            headers = {
                "Content-Type": "application/json",
                "x-goog-api-key": token,
            }

            contents: list[dict[str, Any]] = []
            for item in history[-_MAX_HISTORY_TURNS * 2 :]:
                hist_text = str(item.get("content") or "")
                if not hist_text:
                    continue
                raw_role = str(item.get("role") or "").strip().lower()
                gemini_role = "model" if raw_role in {"assistant", "model"} else "user"
                contents.append({"role": gemini_role, "parts": [{"text": hist_text}]})
            contents.append({"role": "user", "parts": [{"text": user_text}]})

            body = {"contents": contents}
            if system_prompt:
                body["systemInstruction"] = {"parts": [{"text": system_prompt}]}

            max_output_tokens = _GEMINI_DEFAULT_MAX_OUTPUT_TOKENS
            raw_max_tokens = self._config.get("max_output_tokens")
            if raw_max_tokens is None or raw_max_tokens == "":
                raw_max_tokens = self._config.get("maxOutputTokens")
            if raw_max_tokens is not None and raw_max_tokens != "":
                try:
                    parsed_tokens = int(raw_max_tokens)
                    if parsed_tokens > 0:
                        max_output_tokens = parsed_tokens
                except (TypeError, ValueError):
                    pass
            body["generationConfig"] = {"maxOutputTokens": max_output_tokens}

            stream_spec = RecipeStreamSpec(
                format="sse",
                delta_text="$.candidates[0].content.parts[0].text",
                error_text="$.error.message",
                fallback_text="$.candidates[0].content.parts[0].text",
            )
            return "POST", url, query_params, headers, body, stream_spec

        # 声明式自定义 YAML 配方模式
        req_spec: RecipeRequestSpec | None = self._recipe.request if self._recipe else None
        if req_spec is None:
            # 未显式给 request 块时退化为向 webhook_url 发送标准 JSON
            target_url = validate_http_url(self._base_url, field_name="webhook_url")
            req_spec = RecipeRequestSpec(
                method="POST",
                url=target_url,
                body={
                    "text": "{{ turn.text }}",
                    "session_id": "{{ turn.session_id }}",
                    "node_id": "{{ turn.node_id }}",
                    "turn_id": "{{ turn.turn_id }}",
                },
            )

        context: dict[str, Any] = {
            **self._config,
            "base_url": self._base_url,
            "api_key": self._effective_api_key(),
            "token": self._effective_api_key(),
            "turn": {
                "text": user_text,
                "node_id": ctx.node_id,
                "session_id": ctx.session_id,
                "turn_id": ctx.turn_id,
                "bot_id": self.bot_id,
            },
            "session": {
                "id": ctx.session_id,
                "remote_id": remote_id,
            },
            "messages": messages,
        }

        raw_url = render_template_string(req_spec.url, context)
        url = validate_http_url(
            _dedup_rendered_url_prefix(self._base_url, raw_url),
            field_name="url",
        )
        query_params: dict[str, str] = {}
        for q_key, q_tmpl in req_spec.query_params.items():
            q_val = render_template_string(q_tmpl, context).strip()
            if q_val:
                query_params[str(q_key)] = q_val

        headers = {}
        for h_key, h_tmpl in req_spec.headers.items():
            rendered = render_template_string(h_tmpl, context).strip()
            # 若鉴权密钥未填导致 "Bearer " 为空，自动跳过避免发畸形头
            if rendered and rendered not in {"Bearer", "Basic"}:
                headers[h_key] = rendered
        headers.setdefault("Content-Type", "application/json")

        body = render_template_value(req_spec.body, context) if req_spec.body is not None else {}
        stream_spec = (
            self._recipe.stream
            if (self._recipe and self._recipe.stream is not None)
            else RecipeStreamSpec(
                format="json",
                fallback_text="$.reply | $.text | $.answer | $.output | $.message | $.data.text",
            )
        )
        return req_spec.method.upper(), url, query_params, headers, body, stream_spec

    def _record_session_state(
        self,
        session_id: str,
        *,
        remote_id: str | None = None,
        node_id: str = "",
    ) -> None:
        clean_remote = (remote_id or "").strip()
        if not clean_remote:
            return
        scope_key = self._session_scope_key(node_id, session_id)
        self._scoped_remote_session_ids[scope_key] = clean_remote
        self._scoped_remote_session_ids.move_to_end(scope_key)
        while len(self._scoped_remote_session_ids) > _MAX_SESSIONS:
            self._scoped_remote_session_ids.popitem(last=False)

        self._remote_session_ids[scope_key[1]] = clean_remote
        self._remote_session_ids.move_to_end(scope_key[1])
        while len(self._remote_session_ids) > _MAX_SESSIONS:
            self._remote_session_ids.popitem(last=False)

        store = self._memory_store
        if store is not None and callable(getattr(store, "set_remote_session_id", None)):
            try:
                store.set_remote_session_id(scope_key[0], self.bot_id, scope_key[1], clean_remote)
            except Exception:  # noqa: BLE001
                pass

    def _append_history(
        self,
        session_id: str,
        user_text: str,
        assistant_text: str,
        *,
        node_id: str = "",
    ) -> None:
        scope_key = self._session_scope_key(node_id, session_id)
        hist = self._scoped_chat_histories.setdefault(scope_key, [])
        hist.append({"role": "user", "content": user_text})
        if assistant_text.strip():
            hist.append({"role": "assistant", "content": assistant_text.strip()})
        if len(hist) > _MAX_HISTORY_TURNS * 2:
            del hist[: len(hist) - _MAX_HISTORY_TURNS * 2]
        self._scoped_chat_histories.move_to_end(scope_key)
        while len(self._scoped_chat_histories) > _MAX_SESSIONS:
            self._scoped_chat_histories.popitem(last=False)

        self._chat_histories[scope_key[1]] = list(hist)
        self._chat_histories.move_to_end(scope_key[1])
        while len(self._chat_histories) > _MAX_SESSIONS:
            self._chat_histories.popitem(last=False)

    async def _consume_sse_response(
        self,
        resp: httpx.Response,
        *,
        ctx: TurnContext,
        task_id: str,
        stream_spec: RecipeStreamSpec,
        leading_notice: str = "",
    ) -> str:
        """严格按 W3C SSE 规范逐行解析流，保留 token 前导空格并边吐字边发射 text_delta。"""
        accumulated: list[str] = []
        current_event = "message"
        data_lines: list[str] = []
        saw_sse_prefix = False
        non_sse_lines: list[str] = []
        notice_emitted = False

        async def _flush_event() -> bool:
            nonlocal current_event, data_lines, notice_emitted
            if not data_lines:
                current_event = "message"
                return False
            raw_data = "\n".join(data_lines)
            raw_stripped = raw_data.strip()
            ev_name = current_event or "message"
            current_event = "message"
            data_lines = []

            if not raw_data:
                return False
            if raw_stripped == "[DONE]":
                return True

            parsed: Any = None
            try:
                parsed = json.loads(raw_stripped)
            except ValueError:
                parsed = None

            # 1. 先检测上游流内错误帧，避免误记录坏帧里的失效会话 ID
            err_msg, is_auth_err = self._extract_stream_frame_error(
                parsed,
                stream_spec,
                event_name=ev_name,
            )
            if err_msg:
                adapter_err = AdapterError(
                    AdapterErrorCode.AUTH_INVALID
                    if is_auth_err
                    else AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                    self.sanitize_text(err_msg),
                    retryable=not is_auth_err,
                )
                if not accumulated:
                    raise _ZeroOutputUpstreamError(adapter_err, err_msg)
                raise adapter_err

            # 2. 提取会话 ID（OpenResponses 非流式对象兼容 object == 'response'）
            if stream_spec.session_id and parsed is not None:
                sid = extract_jsonpath(parsed, stream_spec.session_id)
                if (
                    not sid
                    and self._preset == "openai-responses"
                    and isinstance(parsed, Mapping)
                    and parsed.get("object") == "response"
                ):
                    sid = parsed.get("id")
                if isinstance(sid, str) and sid.strip():
                    self._record_session_state(
                        ctx.session_id,
                        remote_id=sid.strip(),
                        node_id=ctx.node_id,
                    )

            # 3. 先按 delta_when 抽取并下发本帧增量，防止结束帧同时携带末尾文本时被丢弃
            should_extract = not stream_spec.delta_when or eval_stream_condition(
                stream_spec.delta_when,
                event_name=ev_name,
                raw_data=raw_stripped,
                parsed_json=parsed,
            )
            if should_extract:
                piece: Any = None
                if parsed is not None:
                    if self._preset == "gemini-native":
                        piece = _extract_gemini_parts_text(parsed)
                        if not piece and stream_spec.delta_text:
                            has_gemini_envelope = (
                                isinstance(parsed, Mapping) and "candidates" in parsed
                            ) or isinstance(parsed, list)
                            if not has_gemini_envelope:
                                piece = extract_jsonpath(parsed, stream_spec.delta_text)
                    elif stream_spec.delta_text:
                        piece = extract_jsonpath(parsed, stream_spec.delta_text)
                elif not stream_spec.delta_when:
                    piece = raw_data

                if isinstance(piece, str) and piece:
                    if leading_notice and not notice_emitted:
                        notice_emitted = True
                        await self._emit(
                            OutboundEvent.text_delta(
                                bot_id=self.bot_id,
                                session_id=ctx.session_id,
                                text=leading_notice,
                                final=False,
                                task_id=task_id,
                                node_id=ctx.node_id,
                            )
                        )
                    accumulated.append(piece)
                    await self._emit(
                        OutboundEvent.text_delta(
                            bot_id=self.bot_id,
                            session_id=ctx.session_id,
                            text=piece,
                            final=False,
                            task_id=task_id,
                            node_id=ctx.node_id,
                        )
                    )

            # 4. 检测结束条件
            if stream_spec.done_when and eval_stream_condition(
                stream_spec.done_when,
                event_name=ev_name,
                raw_data=raw_stripped,
                parsed_json=parsed,
            ):
                return True
            return False

        async for raw_line in resp.aiter_lines():
            line = raw_line.rstrip("\r")
            if line == "":
                if saw_sse_prefix and await _flush_event():
                    break
                continue
            if line.startswith(":"):
                saw_sse_prefix = True
                continue
            if line.startswith("event:"):
                saw_sse_prefix = True
                current_event = line[6:].strip()
            elif line.startswith("data:"):
                saw_sse_prefix = True
                # W3C SSE 规范：仅剥离冒号后紧邻的至多一个空格，绝不破坏英文 token 前导空格
                payload_part = line[6:] if line.startswith("data: ") else line[5:]
                data_lines.append(payload_part)
            elif not saw_sse_prefix:
                # 若尚未见过 SSE 前缀，先收集原行：可能是 NDJSON 单行也可能是多行格式化 JSON
                non_sse_lines.append(line)
                stripped_line = line.strip()
                if stripped_line.startswith("{") and stripped_line.endswith("}"):
                    try:
                        json.loads(stripped_line)
                    except ValueError:
                        continue
                    data_lines.append(stripped_line)
                    non_sse_lines.clear()
                    if await _flush_event():
                        break

        if saw_sse_prefix:
            await _flush_event()
        elif non_sse_lines and not accumulated:
            # 兜底处理未标注 application/json 的多行格式化 JSON 或纯文本响应
            raw_joined = "\n".join(non_sse_lines).encode("utf-8")
            fallback_extracted = self._extract_non_stream_text(
                raw_joined, stream_spec, ctx.session_id, node_id=ctx.node_id
            )
            if fallback_extracted:
                accumulated.append(fallback_extracted)
        return "".join(accumulated)

    async def _consume_ndjson_response(
        self,
        resp: httpx.Response,
        *,
        ctx: TurnContext,
        task_id: str,
        stream_spec: RecipeStreamSpec,
        leading_notice: str = "",
    ) -> str:
        accumulated: list[str] = []
        notice_emitted = False
        async for raw_line in resp.aiter_lines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            err_msg, is_auth_err = self._extract_stream_frame_error(parsed, stream_spec)
            if err_msg:
                adapter_err = AdapterError(
                    AdapterErrorCode.AUTH_INVALID
                    if is_auth_err
                    else AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                    self.sanitize_text(err_msg),
                    retryable=not is_auth_err,
                )
                if not accumulated:
                    raise _ZeroOutputUpstreamError(adapter_err, err_msg)
                raise adapter_err
            if stream_spec.session_id:
                sid = extract_jsonpath(parsed, stream_spec.session_id)
                if isinstance(sid, str) and sid.strip():
                    self._record_session_state(
                        ctx.session_id,
                        remote_id=sid.strip(),
                        node_id=ctx.node_id,
                    )
            if stream_spec.delta_when and not eval_stream_condition(
                stream_spec.delta_when,
                event_name="message",
                raw_data=line,
                parsed_json=parsed,
            ):
                continue
            piece = extract_jsonpath(parsed, stream_spec.delta_text or stream_spec.fallback_text)
            if isinstance(piece, str) and piece:
                if leading_notice and not notice_emitted:
                    notice_emitted = True
                    await self._emit(
                        OutboundEvent.text_delta(
                            bot_id=self.bot_id,
                            session_id=ctx.session_id,
                            text=leading_notice,
                            final=False,
                            task_id=task_id,
                            node_id=ctx.node_id,
                        )
                    )
                accumulated.append(piece)
                await self._emit(
                    OutboundEvent.text_delta(
                        bot_id=self.bot_id,
                        session_id=ctx.session_id,
                        text=piece,
                        final=False,
                        task_id=task_id,
                        node_id=ctx.node_id,
                    )
                )
            if stream_spec.done_when and eval_stream_condition(
                stream_spec.done_when,
                event_name="message",
                raw_data=line,
                parsed_json=parsed,
            ):
                break
        return "".join(accumulated)

    def _extract_non_stream_text(
        self,
        body_bytes: bytes,
        stream_spec: RecipeStreamSpec,
        session_id: str,
        *,
        node_id: str = "",
    ) -> str:
        raw_text = body_bytes.decode("utf-8", errors="replace").strip()
        if not raw_text:
            return ""
        try:
            parsed = json.loads(raw_text)
        except ValueError:
            return raw_text

        err_msg, is_auth_err = self._extract_non_stream_error(parsed, stream_spec)
        if err_msg:
            adapter_err = AdapterError(
                AdapterErrorCode.AUTH_INVALID
                if is_auth_err
                else AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                self.sanitize_text(err_msg),
                retryable=not is_auth_err,
            )
            raise _ZeroOutputUpstreamError(adapter_err, err_msg)

        if stream_spec.session_id:
            sid = extract_jsonpath(parsed, stream_spec.session_id)
            if isinstance(sid, str) and sid.strip():
                self._record_session_state(session_id, remote_id=sid.strip(), node_id=node_id)

        if self._preset == "gemini-native":
            gemini_text = _extract_gemini_parts_text(parsed)
            if gemini_text:
                return gemini_text.strip()
            if isinstance(parsed, Mapping) and "candidates" in parsed:
                return ""
            if isinstance(parsed, list) and any(
                isinstance(item, Mapping) and "candidates" in item for item in parsed
            ):
                return ""

        expr = (
            stream_spec.fallback_text
            or stream_spec.delta_text
            or (
                "$.choices[0].message.content | $.output_text"
                " | $.answer | $.reply | $.text | $.output | $.message"
            )
        )
        extracted = extract_jsonpath(parsed, expr)
        if isinstance(extracted, str):
            return extracted.strip()
        if isinstance(extracted, list):
            parts = [str(item) for item in extracted if isinstance(item, str)]
            if parts:
                return "\n".join(parts).strip()
        if isinstance(parsed, Mapping):
            for fallback_key in ("reply", "answer", "text", "output", "content", "message"):
                val = parsed.get(fallback_key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        return raw_text

    async def _run_turn_stream(
        self,
        *,
        ctx: TurnContext,
        task_id: str,
        user_text: str,
        method: str,
        url: str,
        query_params: dict[str, str],
        headers: dict[str, str],
        body: Any,
        stream_spec: RecipeStreamSpec,
        used_remote_id: str = "",
    ) -> None:
        try:
            await self._emit(
                OutboundEvent.agent_status(
                    bot_id=self.bot_id,
                    session_id=ctx.session_id,
                    state=TerminalState.THINKING,
                    detail="正在请求流式对话接口",
                    task_id=task_id,
                    node_id=ctx.node_id,
                )
            )
            req_method = method
            req_url = url
            req_query_params = query_params
            req_headers = headers
            req_body = body
            req_stream_spec = stream_spec
            active_remote_id = used_remote_id
            started_new_session_notice = ""
            full_text = ""

            for attempt in range(2):
                try:
                    async with self._client.stream(
                        req_method,
                        req_url,
                        params=req_query_params or None,
                        headers=req_headers,
                        json=req_body if req_method in {"POST", "PUT", "PATCH"} else None,
                    ) as resp:
                        if resp.status_code in {401, 403}:
                            err_body = (await resp.aread()).decode("utf-8", errors="replace")[:200]
                            raise AdapterError(
                                AdapterErrorCode.AUTH_INVALID,
                                self.sanitize_text(
                                    f"上游鉴权失败（HTTP {resp.status_code}）: {err_body}"
                                ),
                                upstream_status=resp.status_code,
                                retryable=False,
                            )
                        if resp.status_code == 429:
                            raise AdapterError(
                                AdapterErrorCode.RATE_LIMITED,
                                "上游接口触发频率限制（HTTP 429）",
                                upstream_status=429,
                                retryable=True,
                            )
                        if resp.status_code >= 400:
                            err_body = (await resp.aread()).decode("utf-8", errors="replace")[:240]
                            if (
                                attempt == 0
                                and active_remote_id
                                and self._is_stale_remote_session_error(resp.status_code, err_body)
                            ):
                                self._clear_remote_session_id(ctx.node_id, ctx.session_id)
                                active_remote_id = ""
                                started_new_session_notice = (
                                    "（原云端会话无法恢复，已开启新会话）\n"
                                )
                                await self._emit(
                                    OutboundEvent.agent_status(
                                        bot_id=self.bot_id,
                                        session_id=ctx.session_id,
                                        state=TerminalState.THINKING,
                                        detail="原云端会话无法恢复，已开启新会话",
                                        task_id=task_id,
                                        node_id=ctx.node_id,
                                    )
                                )
                                (
                                    req_method,
                                    req_url,
                                    req_query_params,
                                    req_headers,
                                    req_body,
                                    req_stream_spec,
                                ) = self._resolve_request_and_stream(ctx, user_text)
                                continue
                            raise AdapterError(
                                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                                self.sanitize_text(
                                    f"上游接口返回 HTTP {resp.status_code}: {err_body}"
                                ),
                                upstream_status=resp.status_code,
                                retryable=resp.status_code >= 500,
                            )

                        ctype = (resp.headers.get("content-type") or "").lower()
                        if "text/event-stream" in ctype or (
                            req_stream_spec.format == "sse" and "application/json" not in ctype
                        ):
                            raw_reply = await self._consume_sse_response(
                                resp,
                                ctx=ctx,
                                task_id=task_id,
                                stream_spec=req_stream_spec,
                                leading_notice=started_new_session_notice,
                            )
                            full_text = (
                                f"{started_new_session_notice}{raw_reply}" if raw_reply else ""
                            )
                            if full_text:
                                await self._emit(
                                    OutboundEvent.text_delta(
                                        bot_id=self.bot_id,
                                        session_id=ctx.session_id,
                                        text=full_text,
                                        final=True,
                                        task_id=task_id,
                                        node_id=ctx.node_id,
                                    )
                                )
                        elif "application/x-ndjson" in ctype or req_stream_spec.format == "ndjson":
                            raw_reply = await self._consume_ndjson_response(
                                resp,
                                ctx=ctx,
                                task_id=task_id,
                                stream_spec=req_stream_spec,
                                leading_notice=started_new_session_notice,
                            )
                            full_text = (
                                f"{started_new_session_notice}{raw_reply}" if raw_reply else ""
                            )
                            if full_text:
                                await self._emit(
                                    OutboundEvent.text_delta(
                                        bot_id=self.bot_id,
                                        session_id=ctx.session_id,
                                        text=full_text,
                                        final=True,
                                        task_id=task_id,
                                        node_id=ctx.node_id,
                                    )
                                )
                        else:
                            raw_bytes = await resp.aread()
                            raw_reply = self._extract_non_stream_text(
                                raw_bytes,
                                req_stream_spec,
                                ctx.session_id,
                                node_id=ctx.node_id,
                            )
                            full_text = (
                                f"{started_new_session_notice}{raw_reply}" if raw_reply else ""
                            )
                            if full_text:
                                await self._emit(
                                    OutboundEvent.text_delta(
                                        bot_id=self.bot_id,
                                        session_id=ctx.session_id,
                                        text=full_text,
                                        final=True,
                                        task_id=task_id,
                                        node_id=ctx.node_id,
                                    )
                                )
                        break
                except _ZeroOutputUpstreamError as zero_err:
                    if (
                        attempt == 0
                        and active_remote_id
                        and self._is_stale_remote_session_error(200, zero_err.raw_message)
                    ):
                        self._clear_remote_session_id(ctx.node_id, ctx.session_id)
                        active_remote_id = ""
                        started_new_session_notice = "（原云端会话无法恢复，已开启新会话）\n"
                        await self._emit(
                            OutboundEvent.agent_status(
                                bot_id=self.bot_id,
                                session_id=ctx.session_id,
                                state=TerminalState.THINKING,
                                detail="原云端会话无法恢复，已开启新会话",
                                task_id=task_id,
                                node_id=ctx.node_id,
                            )
                        )
                        (
                            req_method,
                            req_url,
                            req_query_params,
                            req_headers,
                            req_body,
                            req_stream_spec,
                        ) = self._resolve_request_and_stream(ctx, user_text)
                        continue
                    raise zero_err.adapter_error from zero_err

            self._append_history(ctx.session_id, user_text, full_text, node_id=ctx.node_id)
            await self._mark_task_status(task_id, "completed")
            await self._emit(
                OutboundEvent.task_done(
                    bot_id=self.bot_id,
                    session_id=ctx.session_id,
                    final_state=TaskDoneFinalState.COMPLETED,
                    summary_text=full_text[:256] if full_text else "已完成对话",
                    task_id=task_id,
                    node_id=ctx.node_id,
                )
            )
        except asyncio.CancelledError:
            raise
        except AdapterError as exc:
            await self._mark_task_status(task_id, "error")
            await self._emit(
                OutboundEvent.task_error(
                    bot_id=self.bot_id,
                    session_id=ctx.session_id,
                    error=exc,
                    task_id=task_id,
                    node_id=ctx.node_id,
                )
            )
        except httpx.TimeoutException as exc:
            await self._mark_task_status(task_id, "error")
            await self._emit(
                OutboundEvent.task_error(
                    bot_id=self.bot_id,
                    session_id=ctx.session_id,
                    error=AdapterError(
                        AdapterErrorCode.UPSTREAM_TIMEOUT,
                        self.sanitize_text(f"流式请求超时: {exc}"),
                        retryable=True,
                        cause=exc,
                    ),
                    task_id=task_id,
                    node_id=ctx.node_id,
                )
            )
        except Exception as exc:  # noqa: BLE001
            await self._mark_task_status(task_id, "error")
            await self._emit(
                OutboundEvent.task_error(
                    bot_id=self.bot_id,
                    session_id=ctx.session_id,
                    error=AdapterError(
                        AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                        self.sanitize_text(f"流式请求异常: {exc}"),
                        retryable=True,
                        cause=exc,
                    ),
                    task_id=task_id,
                    node_id=ctx.node_id,
                )
            )

    # ------------------------------------------------------------------
    # Adapter-ABI/1.0 标准接口
    # ------------------------------------------------------------------

    async def health_check(self) -> HealthStatus:
        start = time.monotonic()
        if not self._base_url:
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=0.0,
                detail="尚未配置目标服务地址（base_url / webhook_url）",
            )
        try:
            base = validate_http_url(self._base_url)
        except AdapterError as exc:
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=0.0,
                detail=exc.message,
            )

        if self._preset == "gemini-native":
            token = self._effective_api_key()
            if not token:
                return HealthStatus(
                    healthy=False,
                    status=HealthState.UNAVAILABLE,
                    latency_ms=0.0,
                    detail=(
                        "尚未配置 Gemini API Key，请填写 api_key "
                        "或设置环境变量 GEMINI_API_KEY / BOTBOD_MEDIA_API_KEY"
                    ),
                )
            model = _normalize_gemini_model(self._config.get("model"))
            try:
                probe_url = validate_http_url(
                    _join_url_dedup_prefix(base, f"/models/{model}"),
                    field_name="url",
                )
            except AdapterError as exc:
                return HealthStatus(
                    healthy=False,
                    status=HealthState.UNAVAILABLE,
                    latency_ms=0.0,
                    detail=self.sanitize_text(exc.message),
                )
            try:
                resp = await self._client.get(
                    probe_url,
                    headers={"x-goog-api-key": token},
                    timeout=6.0,
                )
                elapsed = (time.monotonic() - start) * 1000.0
                if resp.status_code == 200:
                    return HealthStatus(
                        healthy=True,
                        status=HealthState.OK,
                        latency_ms=elapsed,
                        detail=f"Gemini 原生接口连通正常（模型 {model}，HTTP 200）",
                    )
                if resp.status_code in {401, 403}:
                    return HealthStatus(
                        healthy=False,
                        status=HealthState.UNAVAILABLE,
                        latency_ms=elapsed,
                        detail=(
                            f"Gemini 接口鉴权失败（HTTP {resp.status_code}），"
                            "请核对 Gemini API Key"
                        ),
                    )
                if resp.status_code == 400:
                    err_text = self.sanitize_text(resp.text[:200])
                    lowered = err_text.lower()
                    if "api_key_invalid" in lowered or "api key not valid" in lowered:
                        return HealthStatus(
                            healthy=False,
                            status=HealthState.UNAVAILABLE,
                            latency_ms=elapsed,
                            detail="Gemini API Key 无效（HTTP 400），请核对密钥是否正确",
                        )
                    return HealthStatus(
                        healthy=False,
                        status=HealthState.DEGRADED,
                        latency_ms=elapsed,
                        detail=f"Gemini 探活请求无效（HTTP 400）：{err_text}",
                    )
                if resp.status_code == 404:
                    return HealthStatus(
                        healthy=False,
                        status=HealthState.DEGRADED,
                        latency_ms=elapsed,
                        detail=f"未找到 Gemini 模型 {model} 或接口地址有误（HTTP 404）",
                    )
                return HealthStatus(
                    healthy=False,
                    status=HealthState.DEGRADED,
                    latency_ms=elapsed,
                    detail=f"Gemini 探活端点返回 HTTP {resp.status_code}",
                )
            except httpx.HTTPError as exc:
                return HealthStatus(
                    healthy=False,
                    status=HealthState.UNAVAILABLE,
                    latency_ms=(time.monotonic() - start) * 1000.0,
                    detail=f"Gemini 服务暂不可达：{self.sanitize_text(str(exc))}",
                )

        probe_path = (
            self._recipe.discovery.probe_path.strip()
            if (self._recipe and self._recipe.discovery.probe_path)
            else ("/v1/models" if self._preset in {"openai-chat", "openai-responses"} else "")
        )
        headers: dict[str, str] = {}
        token = self._effective_api_key()
        if token:
            headers["Authorization"] = f"Bearer {token}"

        if probe_path:
            parsed_base = urlsplit(base)
            # 当配置为完整 Webhook 路径（如 n8n /webhook/botbod）且探活路径为根级健康端点时，
            # 应探测同源根路径，避免拼出 /webhook/botbod/healthz 必然 404。
            if (
                "webhook_url" in self._config
                and not self._config.get("base_url")
                and parsed_base.path.strip("/")
                and probe_path in {"/health", "/healthz"}
            ):
                origin = urlunsplit((parsed_base.scheme, parsed_base.netloc, "", "", ""))
                probe_url = _join_url_dedup_prefix(origin, probe_path)
            else:
                probe_url = _join_url_dedup_prefix(base, probe_path)
        else:
            probe_url = base
        try:
            resp = await self._client.get(probe_url, headers=headers, timeout=6.0)
            elapsed = (time.monotonic() - start) * 1000.0
            if resp.status_code in {401, 403}:
                return HealthStatus(
                    healthy=False,
                    status=HealthState.UNAVAILABLE,
                    latency_ms=elapsed,
                    detail=(
                        f"服务端可达但鉴权被拒（HTTP {resp.status_code}），"
                        "请核对 API Key / Token"
                    ),
                )
            if resp.status_code < 400 or resp.status_code == 405:
                return HealthStatus(
                    healthy=True,
                    status=HealthState.OK,
                    latency_ms=elapsed,
                    detail=f"流式接口连通正常（HTTP {resp.status_code}）",
                )
            return HealthStatus(
                healthy=False,
                status=HealthState.DEGRADED,
                latency_ms=elapsed,
                detail=f"探活端点返回 HTTP {resp.status_code}",
            )
        except httpx.HTTPError as exc:
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=(time.monotonic() - start) * 1000.0,
                detail=f"服务暂不可达：{self.sanitize_text(str(exc))}",
            )

    async def dispatch_turn(self, turn_ctx: TurnContext | Mapping[str, Any]) -> DispatchAck:
        ctx = validate_turn_context(turn_ctx)
        user_text = (ctx.text or "").strip()
        if ctx.modality == TurnModality.TEXT and not user_text:
            raise AdapterError(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "文本轮次内容不能为空",
                retryable=False,
            )

        used_remote_id = self._get_remote_session_id(ctx.node_id, ctx.session_id)
        method, url, query_params, headers, body, stream_spec = self._resolve_request_and_stream(
            ctx, user_text
        )
        task_id = f"hdec-{uuid.uuid4().hex[:14]}"
        accepted_at_ms = int(time.time() * 1000)
        await self._track_task(
            task_id=task_id,
            session_id=ctx.session_id,
            node_id=ctx.node_id,
            status="running",
        )
        self._spawn_task_coro(
            task_id,
            self._run_turn_stream(
                ctx=ctx,
                task_id=task_id,
                user_text=user_text,
                method=method,
                url=url,
                query_params=query_params,
                headers=headers,
                body=body,
                stream_spec=stream_spec,
                used_remote_id=used_remote_id,
            ),
        )
        return DispatchAck(
            accepted=True,
            task_id=task_id,
            status=DispatchTaskStatus.RUNNING,
            accepted_at_ms=accepted_at_ms,
        )

    async def close(self) -> None:
        await super().close()
        if self._owns_client:
            await self._client.aclose()


__all__ = ["HttpDeclarativeDriver"]
