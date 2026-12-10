"""北桥引擎二：A2A（Agent2Agent）智能体互联引擎与 Agent Card 自动发现。"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from botbod_hub.core.models import (
    AdapterError,
    AdapterErrorCode,
    CancelAck,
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

_CARD_PATHS = ("/.well-known/agent-card.json", "/.well-known/agent.json")
_MAX_CONTEXTS = 512


@dataclass
class AgentCardInfo:
    """解析后的 A2A Agent Card 关键元数据。"""

    name: str
    description: str
    service_url: str
    version: str = "1.0"
    streaming: bool = True
    push_notifications: bool = False
    skills: list[dict[str, str]] = field(default_factory=list)
    auth_schemes: list[str] = field(default_factory=list)
    card_url: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "service_url": self.service_url,
            "version": self.version,
            "streaming": self.streaming,
            "push_notifications": self.push_notifications,
            "skills": list(self.skills),
            "auth_schemes": list(self.auth_schemes),
            "card_url": self.card_url,
        }


def parse_agent_card(
    raw: Mapping[str, Any], *, fallback_base_url: str, card_url: str = ""
) -> AgentCardInfo:
    """规范化解析 A2A Agent Card JSON（兼容 0.2/0.3/1.0 规范演进字段）。"""
    name = str(raw.get("name") or "").strip() or "A2A 智能体"
    desc = str(raw.get("description") or "").strip()
    service_url = str(raw.get("url") or fallback_base_url).strip().rstrip("/")
    version = str(raw.get("version") or "1.0").strip()

    caps = raw.get("capabilities")
    streaming = bool(caps.get("streaming", True)) if isinstance(caps, Mapping) else True
    push_notif = bool(caps.get("pushNotifications", False)) if isinstance(caps, Mapping) else False

    skills: list[dict[str, str]] = []
    raw_skills = raw.get("skills")
    if isinstance(raw_skills, Sequence) and not isinstance(raw_skills, (str, bytes)):
        for item in raw_skills[:20]:
            if isinstance(item, Mapping):
                skills.append(
                    {
                        "id": str(item.get("id") or item.get("name") or ""),
                        "name": str(item.get("name") or item.get("id") or ""),
                        "description": str(item.get("description") or "")[:200],
                    }
                )

    auth_schemes: list[str] = []
    sec_schemes = raw.get("securitySchemes") or raw.get("authentication")
    if isinstance(sec_schemes, Mapping):
        if isinstance(sec_schemes.get("schemes"), Sequence):
            auth_schemes = [str(s) for s in sec_schemes["schemes"]]
        else:
            auth_schemes = [str(k) for k in sec_schemes.keys()]

    return AgentCardInfo(
        name=name,
        description=desc,
        service_url=service_url or fallback_base_url,
        version=version,
        streaming=streaming,
        push_notifications=push_notif,
        skills=skills,
        auth_schemes=auth_schemes,
        card_url=card_url,
        raw=dict(raw),
    )


async def fetch_agent_card(
    base_url: str,
    *,
    client: httpx.AsyncClient,
    headers: Mapping[str, str] | None = None,
    timeout_s: float = 5.0,
) -> AgentCardInfo | None:
    """按 A2A 规范依次探测 Agent Card 名片，成功返回 AgentCardInfo，否则返回 None。"""
    cleaned = base_url.strip().rstrip("/")
    if not cleaned:
        return None
    candidates: list[str]
    if cleaned.endswith(".json"):
        candidates = [cleaned]
    else:
        candidates = [f"{cleaned}{path}" for path in _CARD_PATHS]

    req_headers = dict(headers or {})
    req_headers.setdefault("Accept", "application/json")
    for card_url in candidates:
        try:
            resp = await client.get(card_url, headers=req_headers, timeout=timeout_s)
            if resp.status_code != 200:
                continue
            parsed = resp.json()
            if isinstance(parsed, Mapping) and (
                "name" in parsed
                and ("url" in parsed or "skills" in parsed or "capabilities" in parsed)
            ):
                fallback_root = (
                    cleaned.rsplit("/.well-known/", 1)[0] if "/.well-known/" in cleaned else cleaned
                )
                return parse_agent_card(parsed, fallback_base_url=fallback_root, card_url=card_url)
        except Exception:  # noqa: BLE001
            continue
    return None


def _extract_a2a_parts_text(parts: Any) -> str:
    """从 A2A Message.parts / Artifact.parts 列表中提取纯文本片段。"""
    if not isinstance(parts, Sequence) or isinstance(parts, (str, bytes)):
        return ""
    texts: list[str] = []
    for part in parts:
        if not isinstance(part, Mapping):
            continue
        kind = str(part.get("kind") or part.get("type") or "").strip().lower()
        if kind in {"text", ""} and isinstance(part.get("text"), str) and part["text"]:
            texts.append(part["text"])
    return "".join(texts)


def _extract_text_from_a2a_result(
    result: Mapping[str, Any],
) -> tuple[str, str, str | None, str | None]:
    """解析 A2A 响应体，返回 (文本内容, 任务状态, remote_task_id, context_id)。"""
    remote_task_id = str(result.get("id") or result.get("taskId") or "").strip() or None
    context_id = str(result.get("contextId") or "").strip() or None
    state = ""
    texts: list[str] = []

    # 1. TaskArtifactUpdateEvent（增量 artifact.parts）
    artifact = result.get("artifact")
    if isinstance(artifact, Mapping):
        t = _extract_a2a_parts_text(artifact.get("parts"))
        if t:
            texts.append(t)

    # 2. TaskStatusUpdateEvent 或 Task.status
    status_obj = result.get("status")
    if isinstance(status_obj, Mapping):
        state = str(status_obj.get("state") or "").strip().lower()
        msg = status_obj.get("message")
        if isinstance(msg, Mapping):
            t = _extract_a2a_parts_text(msg.get("parts"))
            if t:
                texts.append(t)

    # 3. 完整 Task.artifacts 列表
    artifacts = result.get("artifacts")
    if isinstance(artifacts, Sequence) and not isinstance(artifacts, (str, bytes)):
        for art in artifacts:
            if isinstance(art, Mapping):
                t = _extract_a2a_parts_text(art.get("parts"))
                if t:
                    texts.append(t)

    # 4. 直接返回 Message 对象（result.kind == "message"）
    if "parts" in result:
        t = _extract_a2a_parts_text(result.get("parts"))
        if t:
            texts.append(t)

    return "".join(texts), state, remote_task_id, context_id


class A2ADriver(NorthbridgeDriverBase):
    """A2A 智能体互联协议驱动：支持名片自动发现、JSON-RPC 流式与异步长任务状态映射。"""

    def __init__(
        self,
        *,
        bot_id: str,
        config: Mapping[str, Any] | None = None,
        http_client: httpx.AsyncClient | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        cfg = dict(config or {})
        raw_url = str(cfg.get("agent_url") or cfg.get("base_url") or "").strip().rstrip("/")
        api_key = str(cfg.get("api_key") or cfg.get("token") or "").strip()
        auth_header_name = (
            str(cfg.get("auth_header_name") or "Authorization").strip() or "Authorization"
        )
        super().__init__(bot_id=bot_id, secrets_to_mask=[api_key] if api_key else ())

        self._agent_url: str = raw_url
        self._api_key: str = api_key
        self._auth_header_name: str = auth_header_name
        self._prefer_streaming: bool = bool(cfg.get("prefer_streaming", True))
        self._timeout_s: float = float(cfg.get("timeout_s") or 60.0)

        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            transport=http_transport,
            timeout=httpx.Timeout(self._timeout_s, connect=min(10.0, self._timeout_s)),
            trust_env=not is_loopback_url(self._agent_url),
        )
        self._card: AgentCardInfo | None = None
        self._context_ids: OrderedDict[str, str] = OrderedDict()
        self._pending_input_task_ids: OrderedDict[str, str] = OrderedDict()
        self._remote_task_ids: dict[str, str] = {}

    def _build_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            if self._auth_header_name.lower() == "authorization":
                headers["Authorization"] = (
                    self._api_key
                    if self._api_key.lower().startswith("bearer ")
                    else f"Bearer {self._api_key}"
                )
            else:
                headers[self._auth_header_name] = self._api_key
        return headers

    async def discover_card(self, *, force_refresh: bool = False) -> AgentCardInfo | None:
        """拉取并缓存远端 A2A Agent Card。"""
        if self._card is not None and not force_refresh:
            return self._card
        if not self._agent_url:
            return None
        base = validate_http_url(self._agent_url, field_name="agent_url")
        card = await fetch_agent_card(
            base,
            client=self._client,
            headers=self._build_headers(),
            timeout_s=min(8.0, self._timeout_s),
        )
        if card is not None:
            self._card = card
        return card

    def _save_context_id(self, session_id: str, context_id: str | None) -> None:
        if not context_id:
            return
        self._context_ids[session_id] = context_id
        self._context_ids.move_to_end(session_id)
        while len(self._context_ids) > _MAX_CONTEXTS:
            self._context_ids.popitem(last=False)

    def _save_pending_input_task(self, session_id: str, remote_task_id: str | None) -> None:
        if not remote_task_id:
            self._pending_input_task_ids.pop(session_id, None)
            return
        self._pending_input_task_ids[session_id] = remote_task_id
        self._pending_input_task_ids.move_to_end(session_id)
        while len(self._pending_input_task_ids) > _MAX_CONTEXTS:
            self._pending_input_task_ids.popitem(last=False)

    @staticmethod
    def _fallback_endpoint_url(raw_url: str) -> str:
        """若用户粘贴了 /.well-known/agent-card.json 路径，回退 RPC 端点时剥离名片后缀。"""
        cleaned = raw_url.strip().rstrip("/")
        if "/.well-known/" in cleaned:
            return cleaned.rsplit("/.well-known/", 1)[0].rstrip("/") or cleaned
        return cleaned

    @staticmethod
    def _dedup_stream_piece(accumulated: list[str], incoming: str) -> str:
        """去重 A2A 流式尾帧重复下发的完整汇总文本，仅提取尚未发出的增量后缀。"""
        if not incoming:
            return ""
        if not accumulated:
            return incoming
        already = "".join(accumulated)
        if incoming == already:
            return ""
        if already and incoming.startswith(already):
            return incoming[len(already) :]
        return incoming

    async def _run_a2a_turn(
        self,
        *,
        ctx: TurnContext,
        task_id: str,
        user_text: str,
    ) -> None:
        keep_remote_tid = False
        try:
            card = await self.discover_card()
            endpoint_url = validate_http_url(
                card.service_url
                if card is not None
                else self._fallback_endpoint_url(self._agent_url),
                field_name="agent_url",
            )
            use_stream = self._prefer_streaming and (card.streaming if card is not None else True)
            context_id = self._context_ids.get(ctx.session_id)
            pending_task_id = self._pending_input_task_ids.pop(ctx.session_id, None)

            message_obj: dict[str, Any] = {
                "role": "user",
                "messageId": f"msg-{uuid.uuid4().hex[:12]}",
                "parts": [{"kind": "text", "text": user_text}],
            }
            if context_id:
                message_obj["contextId"] = context_id
            if pending_task_id:
                message_obj["taskId"] = pending_task_id

            rpc_body = {
                "jsonrpc": "2.0",
                "id": task_id,
                "method": "message/stream" if use_stream else "message/send",
                "params": {
                    "message": message_obj,
                    "metadata": {"node_id": ctx.node_id, "session_id": ctx.session_id},
                },
            }

            await self._emit(
                OutboundEvent.agent_status(
                    bot_id=self.bot_id,
                    session_id=ctx.session_id,
                    state=TerminalState.THINKING,
                    detail=f"正在与 A2A 智能体（{card.name if card else self.bot_id}）通信",
                    task_id=task_id,
                    node_id=ctx.node_id,
                )
            )

            headers = self._build_headers()
            accumulated: list[str] = []
            final_state_label = "completed"
            last_remote_tid: str | None = None

            async with self._client.stream(
                "POST",
                endpoint_url,
                headers=headers,
                json=rpc_body,
            ) as resp:
                if resp.status_code in {401, 403}:
                    raise AdapterError(
                        AdapterErrorCode.AUTH_INVALID,
                        f"A2A 远端鉴权失败（HTTP {resp.status_code}）",
                        upstream_status=resp.status_code,
                        retryable=False,
                    )
                if resp.status_code >= 400:
                    err_body = (await resp.aread()).decode("utf-8", errors="replace")[:240]
                    raise AdapterError(
                        AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                        self.sanitize_text(f"A2A 端点返回 HTTP {resp.status_code}: {err_body}"),
                        upstream_status=resp.status_code,
                        retryable=resp.status_code >= 500,
                    )

                ctype = (resp.headers.get("content-type") or "").lower()
                if "text/event-stream" in ctype:
                    data_lines: list[str] = []

                    async def _process_sse_chunk() -> bool:
                        nonlocal data_lines, final_state_label, last_remote_tid
                        if not data_lines:
                            return False
                        raw_data = "\n".join(data_lines).strip()
                        data_lines = []
                        if not raw_data or raw_data == "[DONE]":
                            return raw_data == "[DONE]"
                        try:
                            frame = json.loads(raw_data)
                        except ValueError:
                            return False
                        if not isinstance(frame, Mapping):
                            return False
                        if isinstance(frame.get("error"), Mapping):
                            err_msg = str(frame["error"].get("message") or "A2A 任务执行失败")
                            raise AdapterError(
                                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                                self.sanitize_text(err_msg),
                                retryable=True,
                            )
                        res_obj = frame.get("result")
                        if not isinstance(res_obj, Mapping):
                            return False

                        text_piece, state, remote_tid, new_ctx_id = _extract_text_from_a2a_result(
                            res_obj
                        )
                        if remote_tid:
                            last_remote_tid = remote_tid
                            self._remote_task_ids[task_id] = remote_tid
                        self._save_context_id(ctx.session_id, new_ctx_id)

                        if state in {"submitted", "working"}:
                            await self._emit(
                                OutboundEvent.agent_status(
                                    bot_id=self.bot_id,
                                    session_id=ctx.session_id,
                                    state=TerminalState.THINKING,
                                    detail=f"A2A 任务状态：{state}",
                                    task_id=task_id,
                                    node_id=ctx.node_id,
                                )
                            )
                        elif state == "input-required":
                            final_state_label = "input-required"
                            await self._emit(
                                OutboundEvent.agent_status(
                                    bot_id=self.bot_id,
                                    session_id=ctx.session_id,
                                    state=TerminalState.LISTENING,
                                    detail="A2A 智能体等待你补充信息",
                                    task_id=task_id,
                                    node_id=ctx.node_id,
                                )
                            )
                        elif state in {"canceled", "cancelled"}:
                            final_state_label = "cancelled"

                        dedup_piece = self._dedup_stream_piece(accumulated, text_piece)
                        if dedup_piece:
                            accumulated.append(dedup_piece)
                            await self._emit(
                                OutboundEvent.text_delta(
                                    bot_id=self.bot_id,
                                    session_id=ctx.session_id,
                                    text=dedup_piece,
                                    final=False,
                                    task_id=task_id,
                                    node_id=ctx.node_id,
                                )
                            )

                        if state == "failed":
                            raise AdapterError(
                                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                                self.sanitize_text(text_piece or "A2A 远端任务失败"),
                                retryable=True,
                            )
                        if state in {
                            "completed",
                            "canceled",
                            "cancelled",
                            "input-required",
                        } or bool(res_obj.get("final")):
                            return True
                        return False

                    async for raw_line in resp.aiter_lines():
                        line = raw_line.rstrip("\r")
                        if line == "":
                            if await _process_sse_chunk():
                                break
                        elif line.startswith("data:"):
                            payload_part = line[6:] if line.startswith("data: ") else line[5:]
                            data_lines.append(payload_part)
                    await _process_sse_chunk()
                else:
                    body_bytes = await resp.aread()
                    raw_text = body_bytes.decode("utf-8", errors="replace").strip()
                    if not raw_text:
                        parsed: Any = {}
                    else:
                        try:
                            parsed = json.loads(raw_text)
                        except ValueError as exc:
                            raise AdapterError(
                                AdapterErrorCode.PROTOCOL_ERROR,
                                self.sanitize_text(f"A2A 端点返回非 JSON 载荷: {raw_text[:160]}"),
                                retryable=False,
                                cause=exc,
                            ) from exc
                    if isinstance(parsed, Mapping) and isinstance(parsed.get("error"), Mapping):
                        err_msg = str(parsed["error"].get("message") or "A2A 调用失败")
                        raise AdapterError(
                            AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                            self.sanitize_text(err_msg),
                            retryable=True,
                        )
                    res_obj = parsed.get("result") if isinstance(parsed, Mapping) else None
                    if isinstance(res_obj, Mapping):
                        text_piece, state, remote_tid, new_ctx_id = _extract_text_from_a2a_result(
                            res_obj
                        )
                        if remote_tid:
                            last_remote_tid = remote_tid
                            self._remote_task_ids[task_id] = remote_tid
                        self._save_context_id(ctx.session_id, new_ctx_id)
                        if state == "failed":
                            raise AdapterError(
                                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                                self.sanitize_text(text_piece or "A2A 远端任务失败"),
                                retryable=True,
                            )
                        if state in {"canceled", "cancelled"}:
                            final_state_label = "cancelled"
                        elif state == "input-required":
                            final_state_label = "input-required"
                            await self._emit(
                                OutboundEvent.agent_status(
                                    bot_id=self.bot_id,
                                    session_id=ctx.session_id,
                                    state=TerminalState.LISTENING,
                                    detail="A2A 智能体等待你补充信息",
                                    task_id=task_id,
                                    node_id=ctx.node_id,
                                )
                            )
                        if text_piece:
                            accumulated.append(text_piece)

            if final_state_label == "input-required" and last_remote_tid:
                self._save_pending_input_task(ctx.session_id, last_remote_tid)
                keep_remote_tid = False

            full_text = "".join(accumulated).strip()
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
            done_final_state = (
                TaskDoneFinalState.CANCELLED
                if final_state_label == "cancelled"
                else TaskDoneFinalState.COMPLETED
            )
            await self._mark_task_status(
                task_id, "cancelled" if final_state_label == "cancelled" else "completed"
            )
            await self._emit(
                OutboundEvent.task_done(
                    bot_id=self.bot_id,
                    session_id=ctx.session_id,
                    final_state=done_final_state,
                    summary_text=(full_text or f"A2A 状态：{final_state_label}")[:256],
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
        except Exception as exc:  # noqa: BLE001
            await self._mark_task_status(task_id, "error")
            await self._emit(
                OutboundEvent.task_error(
                    bot_id=self.bot_id,
                    session_id=ctx.session_id,
                    error=AdapterError(
                        AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                        self.sanitize_text(f"A2A 请求异常: {exc}"),
                        retryable=True,
                        cause=exc,
                    ),
                    task_id=task_id,
                    node_id=ctx.node_id,
                )
            )
        finally:
            if not keep_remote_tid:
                self._remote_task_ids.pop(task_id, None)

    async def health_check(self) -> HealthStatus:
        start = time.monotonic()
        if not self._agent_url:
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=0.0,
                detail="尚未填写 A2A 智能体地址（agent_url）",
            )
        try:
            card = await self.discover_card(force_refresh=True)
            elapsed = (time.monotonic() - start) * 1000.0
            if card is not None:
                skills_cnt = len(card.skills)
                return HealthStatus(
                    healthy=True,
                    status=HealthState.OK,
                    latency_ms=elapsed,
                    detail=(
                        f"已发现 A2A 智能体「{card.name}」"
                        f"（v{card.version}，{skills_cnt} 项技能，"
                        f"{'支持流式' if card.streaming else '同步模式'}）"
                    ),
                )
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=elapsed,
                detail="未能从 /.well-known/agent-card.json 获取合法的 A2A 智能体名片",
            )
        except Exception as exc:  # noqa: BLE001
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=(time.monotonic() - start) * 1000.0,
                detail=f"A2A 探活异常：{self.sanitize_text(str(exc))}",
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
        validate_http_url(self._agent_url, field_name="agent_url")
        task_id = f"a2a-{uuid.uuid4().hex[:14]}"
        accepted_at_ms = int(time.time() * 1000)
        await self._track_task(
            task_id=task_id,
            session_id=ctx.session_id,
            node_id=ctx.node_id,
            status="running",
        )
        self._spawn_task_coro(
            task_id,
            self._run_a2a_turn(ctx=ctx, task_id=task_id, user_text=user_text),
        )
        return DispatchAck(
            accepted=True,
            task_id=task_id,
            status=DispatchTaskStatus.RUNNING,
            accepted_at_ms=accepted_at_ms,
        )

    async def cancel_task(self, task_id: str) -> CancelAck:
        remote_tid: str | None = None
        async with self._tasks_lock:
            entry = self._tasks.get(task_id)
            if entry is not None and entry.get("status") not in {"completed", "cancelled", "error"}:
                remote_tid = self._remote_task_ids.pop(task_id, None)
        if remote_tid and self._agent_url:
            try:
                endpoint_url = (
                    self._card.service_url
                    if self._card
                    else self._fallback_endpoint_url(self._agent_url)
                )
                await self._client.post(
                    endpoint_url,
                    headers=self._build_headers(),
                    json={
                        "jsonrpc": "2.0",
                        "id": f"cancel-{task_id}",
                        "method": "tasks/cancel",
                        "params": {"id": remote_tid},
                    },
                    timeout=3.0,
                )
            except Exception:  # noqa: BLE001
                pass
        return await super().cancel_task(task_id)

    async def close(self) -> None:
        await super().close()
        if self._owns_client:
            await self._client.aclose()


__all__ = ["A2ADriver", "AgentCardInfo", "fetch_agent_card", "parse_agent_card"]
