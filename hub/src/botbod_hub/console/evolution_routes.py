"""BotBod 第二、三、四阶段演进能力统一控制台接口模块。

覆盖：
- 第二阶段：伙伴身份档案、实时语音分阶段追踪、播放时钟快照、自适应缓冲档位下发、主动消息分级推送；
- 第三阶段：持久任务与三事实追溯、专注计时、远程构建委托与事件接收、次日换智能体追问、跨端交接；
- 第四阶段：自然语言确定性规则编译/三分支预演/启停删除、四句指令边界识别、可控长期记忆管理与导出、
  受控多智能体协作草案/审批执行/定向追问。
"""

from __future__ import annotations

import asyncio
import re
import secrets
import time
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from botbod_hub.console.auth import ConsoleAuthManager
from botbod_hub.core.errors import CoreError, CoreErrorCode
from botbod_hub.core.models import TurnContext, TurnModality
from botbod_hub.i18n import resolve_request_lang
from botbod_hub.security.redaction import mask_secrets


class ProfileUpdateBody(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=64)
    persona_style: str | None = Field(default=None, max_length=256)
    voice_pref: str | None = Field(default=None, max_length=64)
    active_avatar_pack: str | None = Field(default=None, max_length=64)
    proactive_enabled: bool | None = None
    quiet_start_hour: int | None = Field(default=None, ge=0, le=23)
    quiet_end_hour: int | None = Field(default=None, ge=0, le=23)
    clear_quiet_hours: bool = False


class BufferTierBody(BaseModel):
    node_id: str = Field(min_length=1, max_length=128)
    prebuf_ms: int = Field(description="仅允许 120 / 240 / 560 毫秒档位")
    rebuf_ms: int | None = Field(default=None, ge=80, le=560)
    short_eos_immediate: bool = True
    reason: str = Field(default="console_manual", max_length=128)


class ProactiveNoticeBody(BaseModel):
    node_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=128)
    summary: str = Field(default="", max_length=1024)
    category: str = Field(
        default="proactive",
        pattern="^(reply|proactive|approval|focus|build)$",
    )
    urgency: str = Field(default="normal", pattern="^(low|normal|high|critical)$")
    job_id: str = Field(default="", max_length=128)
    source: str = Field(default="console", max_length=128)
    reason: str = Field(default="", max_length=256)
    hour_24: int | None = Field(default=None, ge=0, le=23)
    silent_only: bool | None = None
    wake_screen: bool | None = None
    speak_when_allowed: bool = False


class DeviceGrantUpdateBody(BaseModel):
    can_speak: bool | None = None
    can_display: bool | None = None
    can_approve: bool | None = None
    can_handoff: bool | None = None


class FocusStartBody(BaseModel):
    node_id: str = Field(min_length=1, max_length=128)
    duration_sec: int = Field(default=1500, ge=10, le=14400)
    purpose: str | None = Field(default=None, max_length=256)


class BuildWatchCreateBody(BaseModel):
    project: str = Field(min_length=1, max_length=128)
    build_number: str = Field(min_length=1, max_length=64)
    target_node_id: str = Field(min_length=1, max_length=128)
    source: str = Field(default="github_actions", max_length=64)
    bot_id: str = Field(default="", max_length=64)
    require_confirm: bool = False
    allowed_followup_bots: list[str] | None = None


class BuildEventIngestBody(BaseModel):
    source: str = Field(default="github_actions", max_length=64)
    source_event_id: str = Field(min_length=1, max_length=128)
    project: str = Field(min_length=1, max_length=128)
    build_number: str = Field(min_length=1, max_length=64)
    outcome: str = Field(pattern="^(passed|succeeded|success|failed|error|cancelled)$")
    error_reason: str | None = Field(default=None, max_length=512)
    raw_ref: str = Field(default="", max_length=256)
    target_node_id: str | None = Field(default=None, max_length=128)
    watch_job_id: str | None = Field(default=None, max_length=128)
    local_hour: int | None = Field(default=None, ge=0, le=23)
    device_dnd: bool = False


class JobAckBody(BaseModel):
    ack_text: str = Field(default="知道了", max_length=128)
    ack_node_id: str = Field(default="", max_length=128)


class JobHandoffBody(BaseModel):
    new_node_id: str = Field(min_length=1, max_length=128)


class RuleCompileBody(BaseModel):
    natural_text: str = Field(min_length=1, max_length=512)
    trigger_type: str | None = Field(default=None, max_length=32)
    name: str | None = Field(default=None, max_length=128)
    scope_nodes: list[str] | None = None
    allowed_bots: list[str] | None = None
    ttl_days: int | None = Field(default=None, ge=1, le=365)
    quiet_start_hour: int | None = Field(default=None, ge=0, le=23)
    quiet_end_hour: int | None = Field(default=None, ge=0, le=23)


class RuleSaveBody(RuleCompileBody):
    activate: bool = True
    allow_promote_one_shot: bool = False
    dependent_memory_ids: list[str] | None = None


class ControlIntentBody(BaseModel):
    utterance: str = Field(min_length=1, max_length=512)


class MemoryProposeBody(BaseModel):
    category: str = Field(pattern="^(preference|fact|relationship)$")
    content: str = Field(min_length=1, max_length=512)
    key_name: str = Field(default="", max_length=64)
    source: str = Field(default="console_user", max_length=64)
    source_ref: str = Field(default="", max_length=128)
    scope_nodes: list[str] | None = None
    allowed_bots: list[str] | None = None
    confirm_immediately: bool = False


class MemoryCorrectBody(BaseModel):
    content: str | None = Field(default=None, min_length=1, max_length=512)
    key_name: str | None = Field(default=None, max_length=64)
    scope_nodes: list[str] | None = None
    allowed_bots: list[str] | None = None


class CollabRoleBody(BaseModel):
    bot_id: str = Field(min_length=1, max_length=128)
    role: str = Field(min_length=1, max_length=64)
    instruction: str = Field(default="", max_length=400)


class CollabProposeBody(BaseModel):
    goal: str = Field(min_length=1, max_length=256)
    shared_summary: str = Field(min_length=1, max_length=2048)
    node_id: str = Field(default="", max_length=128)
    roles: list[CollabRoleBody] = Field(min_length=1, max_length=6)


class CollabApproveBody(BaseModel):
    approval_id: str | None = Field(default=None, max_length=128)
    approved: bool = True
    timeout_s: float = Field(default=8.0, ge=0.5, le=60.0)
    require_physical_approval: bool | None = None
    physical_approval_timeout_s: float = Field(default=30.0, ge=2.0, le=120.0)


class CollabFollowupBody(BaseModel):
    target_bot_id: str = Field(min_length=1, max_length=128)
    question: str = Field(min_length=1, max_length=512)
    timeout_s: float = Field(default=8.0, ge=0.5, le=60.0)


def _core_error_response(exc: CoreError) -> JSONResponse:
    return JSONResponse(
        status_code=getattr(exc, "http_status", 400),
        content={"ok": False, "code": str(exc.code), "detail": exc.message},
    )


def build_evolution_router(
    *,
    core: Any,
    auth: ConsoleAuthManager,
    remote_enabled: Callable[[], bool],
) -> APIRouter:
    """构建挂载在 /api/console/evolution 下的第二、三、四阶段演进控制台路由。"""
    router = APIRouter(prefix="/api/console/evolution", tags=["botbod-console-evolution"])

    def _auth_read(request: Request) -> str:
        lang = resolve_request_lang(request)
        auth.require_authenticated(request, remote_console_enabled=remote_enabled(), lang=lang)
        return lang

    def _auth_write(request: Request) -> str:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        return lang

    _BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*•●·]+|\d+[.)、])\s*")

    def _extract_collab_points(reply_text: str) -> tuple[str, list[str]]:
        lines = [line.strip() for line in reply_text.splitlines() if line.strip()]
        cleaned_points: list[str] = []
        for ln in lines:
            item = _BULLET_PREFIX_RE.sub("", ln).strip()
            if item and item not in cleaned_points:
                cleaned_points.append(item[:240])
            if len(cleaned_points) >= 8:
                break
        summary = lines[0][:300] if lines else reply_text.strip()[:300]
        return summary, cleaned_points

    async def _dispatch_collab_bot(bot_id: str, role: str, prompt: str) -> dict[str, Any]:
        """受控协作真实北桥分派器：经 router.dispatch_turn + event_bus 调用真实智能体，
        未加载或报错时严格返回失败。
        """
        loaded = getattr(core.router, "loaded_plugins", {})
        if bot_id not in loaded:
            return {
                "ok": False,
                "status": "missing",
                "missing": True,
                "error": f"智能体 {bot_id} 当前未加载（角色：{role}）",
            }
        turn_id = f"collab-{secrets.token_hex(6)}"
        sess_id = f"collab-sess-{bot_id}-{secrets.token_hex(3)}"
        sub = core.event_bus.subscribe(
            bot_id=bot_id,
            event_types=("text_delta", "task_done", "task_error"),
        )
        chunks: list[str] = []
        final_text = ""
        error_msg = ""
        try:
            ack = await core.router.dispatch_turn(
                TurnContext(
                    turn_id=turn_id,
                    node_id="collab-hub",
                    bot_id=bot_id,
                    session_id=sess_id,
                    modality=TurnModality.TEXT,
                    text=prompt,
                )
            )
            deadline = time.monotonic() + 55.0
            while time.monotonic() < deadline:
                remain = max(0.05, deadline - time.monotonic())
                try:
                    ev = await sub.get(timeout=min(remain, 0.5))
                except TimeoutError:
                    continue
                if ev.turn_id and ev.turn_id != turn_id:
                    continue
                if ev.task_id and ack.task_id and ev.task_id != ack.task_id:
                    continue
                if ev.event_type == "text_delta":
                    txt = str(ev.payload.get("text") or "")
                    if ev.payload.get("final") is True and txt:
                        final_text = txt
                    elif txt:
                        chunks.append(txt)
                elif ev.event_type == "task_done":
                    if not final_text:
                        final_text = "".join(chunks).strip() or str(
                            ev.payload.get("summary_text") or ""
                        ).strip()
                    break
                elif ev.event_type == "task_error":
                    error_msg = str(
                        ev.payload.get("message") or ev.payload.get("code") or "智能体返回错误"
                    )
                    break
            else:
                return {
                    "ok": False,
                    "status": "timeout",
                    "error": f"智能体 {bot_id}（{role}）协作执行超时",
                }
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "status": "error",
                "error": f"智能体 {bot_id} 调度异常：{mask_secrets(str(exc))}",
            }
        finally:
            sub.close()

        reply_text = (final_text or "".join(chunks)).strip()
        if error_msg and not reply_text:
            return {
                "ok": False,
                "status": "error",
                "error": f"智能体 {bot_id} 返回错误：{mask_secrets(error_msg)}",
            }
        if not reply_text:
            return {
                "ok": False,
                "status": "error",
                "error": f"智能体 {bot_id}（{role}）返回空回复",
            }
        summary, points = _extract_collab_points(reply_text)
        return {
            "ok": True,
            "status": "ok",
            "summary": summary,
            "points": points,
        }

    # --- 总览与伙伴身份（第二阶段） ---

    @router.get("/overview")
    async def get_evolution_overview(request: Request) -> JSONResponse:
        _auth_read(request)
        profile = core.identity.get_profile().to_dict()
        devices = core.registry.list_devices(include_offline=True)
        playout_nodes: list[dict[str, Any]] = []
        for dev in devices:
            snap = core.playout_clock.get_node_snapshot(dev.node_id)
            tier = core.buffer_advisor.get_tier(dev.node_id)
            playout_nodes.append(
                {
                    "node_id": dev.node_id,
                    "display_name": dev.display_name,
                    "online": dev.online,
                    "prebuf_ms": tier.prebuf_ms,
                    "rebuf_ms": tier.rebuf_ms,
                    "playout": snap,
                }
            )
        jobs = [j.to_dict() for j in core.jobs.list_jobs(limit=30)]
        focus_list = [f.to_dict() for f in core.jobs.list_focus_sessions(limit=10)]
        rules = [r.to_dict() for r in core.rules.list_rules(include_expired=True)]
        memories = [m.to_dict() for m in core.long_memory.list_memories(include_expired=True)]
        collabs = [c.to_dict() for c in core.collaboration.list_sessions()]
        traces = core.voice_tracer.list_recent(limit=20)
        device_grants = [g.to_dict() for g in core.identity.list_device_grants()]
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "profile": profile,
                "device_grants": device_grants,
                "playout_nodes": playout_nodes,
                "voice_traces": traces,
                "jobs": jobs,
                "focus_sessions": focus_list,
                "rules": rules,
                "memories": memories,
                "collaborations": collabs,
            },
        )

    @router.get("/device-grants")
    async def get_device_grants(request: Request) -> JSONResponse:
        _auth_read(request)
        grants = [g.to_dict() for g in core.identity.list_device_grants()]
        return JSONResponse(status_code=200, content={"ok": True, "device_grants": grants})

    @router.put("/device-grants/{node_id}")
    async def put_device_grant(
        request: Request, node_id: str, body: DeviceGrantUpdateBody
    ) -> JSONResponse:
        _auth_write(request)
        try:
            cur = core.identity.get_device_grant(node_id)
            grant = core.identity.set_device_grant(
                node_id=node_id,
                can_speak=(
                    (cur.can_speak if cur is not None else True)
                    if body.can_speak is None
                    else body.can_speak
                ),
                can_display=(
                    (cur.can_display if cur is not None else True)
                    if body.can_display is None
                    else body.can_display
                ),
                can_approve=(
                    (cur.can_approve if cur is not None else True)
                    if body.can_approve is None
                    else body.can_approve
                ),
                can_handoff=(
                    (cur.can_handoff if cur is not None else True)
                    if body.can_handoff is None
                    else body.can_handoff
                ),
            )
        except CoreError as exc:
            return _core_error_response(exc)
        return JSONResponse(status_code=200, content={"ok": True, "grant": grant.to_dict()})

    @router.put("/profile")
    async def put_companion_profile(request: Request, body: ProfileUpdateBody) -> JSONResponse:
        _auth_write(request)
        try:
            updated = core.identity.upsert_profile(
                display_name=body.display_name,
                persona_style=body.persona_style,
                voice_pref=body.voice_pref,
                active_avatar_pack=body.active_avatar_pack,
                proactive_enabled=body.proactive_enabled,
                quiet_start_hour=body.quiet_start_hour,
                quiet_end_hour=body.quiet_end_hour,
                clear_quiet_hours=body.clear_quiet_hours,
            )
        except CoreError as exc:
            return _core_error_response(exc)
        return JSONResponse(status_code=200, content={"ok": True, "profile": updated.to_dict()})

    @router.post("/playout/buffer")
    async def post_playout_buffer(request: Request, body: BufferTierBody) -> JSONResponse:
        _auth_write(request)
        try:
            payload = await core.push_audio_buffer_config(
                body.node_id,
                prebuf_ms=body.prebuf_ms,
                rebuf_ms=body.rebuf_ms,
                short_eos_immediate=body.short_eos_immediate,
                reason=body.reason,
            )
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"ok": False, "detail": str(exc)})
        return JSONResponse(status_code=200, content={"ok": True, "config": payload})

    @router.post("/proactive/notice")
    async def post_proactive_notice(request: Request, body: ProactiveNoticeBody) -> JSONResponse:
        _auth_write(request)
        try:
            res = await core.send_proactive_notice(
                node_id=body.node_id,
                title=body.title,
                summary=body.summary,
                category=body.category,
                urgency=body.urgency,
                job_id=body.job_id,
                source=body.source,
                reason=body.reason,
                hour_24=body.hour_24,
                silent_only=body.silent_only,
                wake_screen=body.wake_screen,
                speak_when_allowed=body.speak_when_allowed,
            )
        except CoreError as exc:
            return _core_error_response(exc)
        return JSONResponse(status_code=200, content={"ok": True, **res})

    # --- 第三阶段：持久任务、专注计时、远程构建委托与跨端交接 ---

    @router.get("/jobs")
    async def get_jobs(
        request: Request,
        node_id: str | None = Query(default=None),
        status: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> JSONResponse:
        _auth_read(request)
        items = [
            j.to_dict()
            for j in core.jobs.list_jobs(node_id=node_id, status=status, limit=limit)
        ]
        focus_items = [
            f.to_dict()
            for f in core.jobs.list_focus_sessions(node_id=node_id, limit=20)
        ]
        return JSONResponse(
            status_code=200,
            content={"ok": True, "jobs": items, "focus_sessions": focus_items},
        )

    @router.post("/jobs/focus")
    async def post_start_focus(request: Request, body: FocusStartBody) -> JSONResponse:
        _auth_write(request)
        try:
            focus, job, cmd, dispatch_res = await core.start_focus_session(
                node_id=body.node_id,
                duration_sec=body.duration_sec,
                purpose=body.purpose,
            )
        except CoreError as exc:
            return _core_error_response(exc)
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "focus_session": focus.to_dict(),
                "job": job.to_dict(),
                "command": cmd.to_dict(),
                "dispatch": dispatch_res,
            },
        )

    @router.post("/jobs/focus/{session_id}/complete")
    async def post_complete_focus(
        request: Request, session_id: str, cancelled: bool = Query(default=False)
    ) -> JSONResponse:
        _auth_write(request)
        try:
            res, dispatch_res, rule_execs = await core.complete_focus_session(
                session_id, cancelled=cancelled
            )
        except CoreError as exc:
            return _core_error_response(exc)
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "result": res.to_dict(),
                "dispatch": dispatch_res,
                "rule_executions": rule_execs,
            },
        )

    @router.post("/jobs/build-watch")
    async def post_build_watch(request: Request, body: BuildWatchCreateBody) -> JSONResponse:
        _auth_write(request)
        try:
            res = core.jobs.create_build_watch(
                project=body.project,
                build_number=body.build_number,
                target_node_id=body.target_node_id,
                source=body.source,
                bot_id=body.bot_id,
                require_confirm=body.require_confirm,
                allowed_followup_bots=body.allowed_followup_bots,
            )
        except CoreError as exc:
            return _core_error_response(exc)
        return JSONResponse(status_code=200, content={"ok": True, "result": res.to_dict()})

    @router.post("/jobs/build-event")
    async def post_build_event(request: Request, body: BuildEventIngestBody) -> JSONResponse:
        _auth_write(request)
        try:
            outcome_res = await core.ingest_build_event_and_notify(
                source=body.source,
                source_event_id=body.source_event_id,
                project=body.project,
                build_number=body.build_number,
                outcome=body.outcome,
                error_reason=body.error_reason,
                raw_ref=body.raw_ref,
                target_node_id=body.target_node_id,
                watch_job_id=body.watch_job_id,
                local_hour=body.local_hour,
                device_dnd=body.device_dnd,
            )
        except CoreError as exc:
            return _core_error_response(exc)
        return JSONResponse(
            status_code=200,
            content={"ok": True, **outcome_res},
        )

    @router.post("/jobs/{job_id}/ack")
    async def post_job_ack(request: Request, job_id: str, body: JobAckBody) -> JSONResponse:
        _auth_write(request)
        try:
            res = core.jobs.record_user_ack(
                job_id, ack_text=body.ack_text, ack_node_id=body.ack_node_id
            )
        except CoreError as exc:
            return _core_error_response(exc)
        return JSONResponse(status_code=200, content={"ok": True, "result": res.to_dict()})

    @router.post("/jobs/{job_id}/cancel")
    async def post_job_cancel(request: Request, job_id: str) -> JSONResponse:
        _auth_write(request)
        try:
            res = core.jobs.cancel_job(job_id, reason="console_cancelled")
        except CoreError as exc:
            return _core_error_response(exc)
        return JSONResponse(status_code=200, content={"ok": True, "result": res.to_dict()})

    @router.post("/jobs/{job_id}/handoff")
    async def post_job_handoff(
        request: Request, job_id: str, body: JobHandoffBody
    ) -> JSONResponse:
        _auth_write(request)
        try:
            handoff_out = await core.handoff_job(job_id, new_node_id=body.new_node_id)
        except CoreError as exc:
            return _core_error_response(exc)
        return JSONResponse(status_code=200, content={"ok": True, **handoff_out})

    @router.get("/jobs/followup")
    async def get_job_followup(
        request: Request,
        query: str = Query(min_length=1, max_length=256),
        bot_id: str = Query(default="default-bot", max_length=64),
        node_id: str = Query(default="", max_length=128),
        cross_device_grant: bool = Query(default=False),
    ) -> JSONResponse:
        _auth_read(request)
        try:
            report = core.jobs.query_job_for_followup(
                query,
                requester_bot_id=bot_id,
                requester_node_id=node_id,
                explicit_cross_device_grant=cross_device_grant,
            )
        except CoreError as exc:
            return _core_error_response(exc)
        return JSONResponse(status_code=200, content={"ok": True, "followup": report.to_dict()})

    # --- 第四阶段：确定性规则引擎、长期记忆与受控协作 ---

    @router.get("/rules")
    async def get_rules(request: Request) -> JSONResponse:
        _auth_read(request)
        rules = [r.to_dict() for r in core.rules.list_rules(include_expired=True)]
        return JSONResponse(status_code=200, content={"ok": True, "rules": rules})

    @router.post("/rules/compile")
    async def post_compile_rule(request: Request, body: RuleCompileBody) -> JSONResponse:
        _auth_write(request)
        try:
            draft = core.rules.compile_natural_rule(
                body.natural_text,
                trigger_type=body.trigger_type,
                name=body.name,
                scope_nodes=body.scope_nodes,
                allowed_bots=body.allowed_bots,
                ttl_days=body.ttl_days,
                quiet_start_hour=body.quiet_start_hour,
                quiet_end_hour=body.quiet_end_hour,
            )
            preview = core.rules.preview_rule(draft)
        except CoreError as exc:
            return _core_error_response(exc)
        return JSONResponse(
            status_code=200,
            content={"ok": True, "draft": draft.to_dict(), "preview": preview.to_dict()},
        )

    @router.post("/rules")
    async def post_save_rule(request: Request, body: RuleSaveBody) -> JSONResponse:
        _auth_write(request)
        try:
            draft = core.rules.compile_natural_rule(
                body.natural_text,
                trigger_type=body.trigger_type,
                name=body.name,
                scope_nodes=body.scope_nodes,
                allowed_bots=body.allowed_bots,
                dependent_memory_ids=body.dependent_memory_ids,
                ttl_days=body.ttl_days,
                quiet_start_hour=body.quiet_start_hour,
                quiet_end_hour=body.quiet_end_hour,
            )
            saved = core.rules.save_rule(
                draft,
                activate=body.activate,
                allow_promote_one_shot=body.allow_promote_one_shot,
            )
        except CoreError as exc:
            return _core_error_response(exc)
        return JSONResponse(status_code=200, content={"ok": True, "rule": saved.to_dict()})

    @router.post("/rules/{rule_id}/toggle")
    async def post_toggle_rule(
        request: Request, rule_id: str, action: str = Query(pattern="^(pause|resume)$")
    ) -> JSONResponse:
        _auth_write(request)
        try:
            updated = (
                core.rules.pause_rule(rule_id)
                if action == "pause"
                else core.rules.resume_rule(rule_id)
            )
        except CoreError as exc:
            return _core_error_response(exc)
        return JSONResponse(status_code=200, content={"ok": True, "rule": updated.to_dict()})

    @router.delete("/rules/{rule_id}")
    async def delete_rule(request: Request, rule_id: str) -> JSONResponse:
        _auth_write(request)
        deleted = core.rules.delete_rule(rule_id)
        return JSONResponse(status_code=200, content={"ok": True, "deleted": deleted})

    @router.post("/control-intent")
    async def post_control_intent(request: Request, body: ControlIntentBody) -> JSONResponse:
        _auth_write(request)
        mems = [m.to_dict() for m in core.long_memory.list_memories(confirmed_only=False)]
        res = core.rules.classify_user_control_intent(body.utterance, memories=mems)
        return JSONResponse(status_code=200, content={"ok": True, "intent": res.to_dict()})

    @router.get("/memories")
    async def get_memories(
        request: Request,
        category: str | None = Query(default=None),
        confirmed_only: bool = Query(default=False),
    ) -> JSONResponse:
        _auth_read(request)
        items = [
            m.to_dict()
            for m in core.long_memory.list_memories(
                category=category, confirmed_only=confirmed_only, include_expired=True
            )
        ]
        return JSONResponse(status_code=200, content={"ok": True, "memories": items})

    @router.post("/memories")
    async def post_memory(request: Request, body: MemoryProposeBody) -> JSONResponse:
        _auth_write(request)
        try:
            rec = core.long_memory.propose_memory(
                category=body.category,
                content=body.content,
                key_name=body.key_name,
                source=body.source,
                source_ref=body.source_ref,
                scope_nodes=body.scope_nodes,
                allowed_bots=body.allowed_bots,
            )
            if body.confirm_immediately:
                rec = core.long_memory.confirm_memory(rec.memory_id)
        except CoreError as exc:
            return _core_error_response(exc)
        return JSONResponse(status_code=200, content={"ok": True, "memory": rec.to_dict()})

    @router.post("/memories/{memory_id}/confirm")
    async def post_confirm_memory(request: Request, memory_id: str) -> JSONResponse:
        _auth_write(request)
        try:
            rec = core.long_memory.confirm_memory(memory_id)
        except CoreError as exc:
            return _core_error_response(exc)
        return JSONResponse(status_code=200, content={"ok": True, "memory": rec.to_dict()})

    @router.put("/memories/{memory_id}")
    async def put_correct_memory(
        request: Request, memory_id: str, body: MemoryCorrectBody
    ) -> JSONResponse:
        _auth_write(request)
        try:
            rec = core.long_memory.correct_memory(
                memory_id,
                content=body.content,
                key_name=body.key_name,
                scope_nodes=body.scope_nodes,
                allowed_bots=body.allowed_bots,
            )
        except CoreError as exc:
            return _core_error_response(exc)
        return JSONResponse(status_code=200, content={"ok": True, "memory": rec.to_dict()})

    @router.delete("/memories/{memory_id}")
    async def delete_memory(request: Request, memory_id: str) -> JSONResponse:
        _auth_write(request)
        try:
            receipt = core.long_memory.delete_memory(memory_id)
        except CoreError as exc:
            return _core_error_response(exc)
        return JSONResponse(status_code=200, content={"ok": True, "receipt": receipt.to_dict()})

    @router.get("/memories/export")
    async def export_memories(request: Request) -> JSONResponse:
        _auth_read(request)
        exported = core.long_memory.export_memories_dict(
            include_unconfirmed=True, include_expired=True
        )
        return JSONResponse(status_code=200, content={"ok": True, "export": exported})

    @router.get("/collaborations")
    async def get_collaborations(request: Request) -> JSONResponse:
        _auth_read(request)
        items = [s.to_dict() for s in core.collaboration.list_sessions()]
        return JSONResponse(status_code=200, content={"ok": True, "collaborations": items})

    @router.post("/collaborations")
    async def post_propose_collaboration(
        request: Request, body: CollabProposeBody
    ) -> JSONResponse:
        _auth_write(request)
        try:
            sess = core.collaboration.propose_collaboration(
                goal=body.goal,
                shared_summary=body.shared_summary,
                roles=[r.model_dump() for r in body.roles],
                node_id=body.node_id,
            )
        except CoreError as exc:
            return _core_error_response(exc)
        return JSONResponse(status_code=200, content={"ok": True, "session": sess.to_dict()})

    @router.post("/collaborations/{collab_id}/approve")
    async def post_approve_collaboration(
        request: Request, collab_id: str, body: CollabApproveBody
    ) -> JSONResponse:
        _auth_write(request)
        try:
            if not body.approved:
                sess = core.collaboration.reject_collaboration(collab_id)
                return JSONResponse(
                    status_code=200,
                    content={"ok": True, "session": sess.to_dict()},
                )

            if not body.approval_id or not body.approval_id.strip():
                raise CoreError(
                    CoreErrorCode.APPROVAL_FAILED,
                    "批准多智能体协作必须提供与草案一致的 approval_id，严禁空值绕过",
                )
            existing = core.collaboration.get_session(collab_id)
            if existing is None:
                raise CoreError(
                    CoreErrorCode.APPROVAL_FAILED,
                    f"未找到协作会话 {collab_id}",
                )
            if body.approval_id.strip() != existing.approval_id:
                raise CoreError(
                    CoreErrorCode.APPROVAL_FAILED,
                    "审批编号与协作草案不一致，拒绝执行",
                )

            # 物理审批门控接线：绑定设备在线时强制物理确认（禁止请求体以 false 降级绕过），
            # 且严格校验该设备的 can_approve 持久化授权。
            physical_approval_info: dict[str, Any] = {"mode": "console_only_no_online_device"}
            target_node = str(existing.node_id or "").strip()
            dev = core.registry.get_device(target_node) if target_node else None
            device_online = bool(dev is not None and dev.online)
            need_physical = bool(device_online or body.require_physical_approval is True)
            if need_physical:
                if not target_node or not device_online:
                    raise CoreError(
                        CoreErrorCode.APPROVAL_FAILED,
                        (
                            f"已要求物理审批门控，但目标设备 {target_node or '(未指定)'} "
                            "当前不在线，拒绝执行协作"
                        ),
                    )
                dev_grant = core.identity.get_device_grant(target_node)
                if dev_grant is not None and not dev_grant.can_approve:
                    raise CoreError(
                        CoreErrorCode.POLICY_DENIED,
                        f"设备 {target_node} 已被伙伴授权禁止物理审批，拒绝执行协作",
                        node_id=target_node,
                    )
                primary_bot = existing.roles[0].bot_id if existing.roles else None
                role_desc = "、".join(f"{r.bot_id}({r.role})" for r in existing.roles)
                phys_res = await core.mcp_ask_approval(
                    node_id=target_node,
                    bot_id=primary_bot,
                    action="collaboration_execute",
                    title=f"协作确认：{existing.goal[:32]}",
                    summary=(
                        f"参与智能体：{role_desc}；"
                        f"共享摘要：{existing.shared_summary[:180]}"
                    ),
                    risk_level="medium",
                    timeout_seconds=body.physical_approval_timeout_s,
                    notify_adapter=False,
                )
                physical_approval_info = {
                    "mode": "physical_gate",
                    "node_id": target_node,
                    "approval_id": phys_res.approval_id,
                    "decision": phys_res.decision,
                    "source": phys_res.source,
                }
                if phys_res.decision != "approve":
                    rejected = core.collaboration.reject_collaboration(collab_id)
                    return JSONResponse(
                        status_code=403,
                        content={
                            "ok": False,
                            "code": str(CoreErrorCode.APPROVAL_FAILED),
                            "detail": (
                                f"物理设备审批未通过（decision={phys_res.decision}），"
                                "协作已拒绝"
                            ),
                            "physical_approval": physical_approval_info,
                            "session": rejected.to_dict(),
                        },
                    )

            sess = await core.collaboration.approve_and_run(
                collab_id,
                _dispatch_collab_bot,
                approval_id=body.approval_id,
                approved=True,
                timeout_s=body.timeout_s,
            )
        except CoreError as exc:
            return _core_error_response(exc)
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "session": sess.to_dict(),
                "physical_approval": physical_approval_info,
            },
        )

    @router.post("/collaborations/{collab_id}/followup")
    async def post_followup_collaboration(
        request: Request, collab_id: str, body: CollabFollowupBody
    ) -> JSONResponse:
        _auth_write(request)
        try:
            res = await core.collaboration.followup_role(
                collab_id,
                target_bot_id=body.target_bot_id,
                question=body.question,
                dispatch_fn=_dispatch_collab_bot,
                timeout_s=body.timeout_s,
            )
        except CoreError as exc:
            return _core_error_response(exc)
        return JSONResponse(status_code=200, content={"ok": True, "followup": res})

    return router


__all__ = ["build_evolution_router"]
