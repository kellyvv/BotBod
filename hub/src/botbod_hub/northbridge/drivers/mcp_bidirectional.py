"""北桥引擎四：双向 MCP 信道引擎（让 Grok / ChatGPT / Claude 等纯 MCP 客户端听得见、答得出）。"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Mapping
from typing import Any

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
from botbod_hub.i18n import detect_text_lang, t
from botbod_hub.northbridge.drivers.base import (
    NorthbridgeDriverBase,
    validate_turn_context,
)
from botbod_hub.northbridge.mcp_inbox import HardwareVoiceInbox, VoiceInboxMessage

ActiveListenerChecker = Callable[[str], bool]


def _friendly_channel_label(bot_id: str, client_kind: str) -> str:
    """将双向 MCP 通道标识映射为适合硬件屏幕短提示的中文/品牌简称。"""
    combined = f"{client_kind} {bot_id}".lower()
    if "dots" in combined:
        return "Dots"
    if "grok" in combined:
        return "Grok"
    if "chatgpt" in combined:
        return "ChatGPT"
    if "claude" in combined:
        return "Claude"
    return bot_id


class McpBidirectionalDriver(NorthbridgeDriverBase):
    """双向 MCP 信道适配器：将硬件语音投入共享加密收件箱并由 MCP 监听工具或反向通道桥回传答复。"""

    def __init__(
        self,
        *,
        bot_id: str,
        inbox: HardwareVoiceInbox,
        config: Mapping[str, Any] | None = None,
        has_active_listener: ActiveListenerChecker | None = None,
    ) -> None:
        super().__init__(bot_id=bot_id)
        self._inbox = inbox
        cfg = dict(config or {})
        self._client_kind: str = str(cfg.get("client_kind") or "mcp_connector").strip()
        self._inbox_mode: str = str(cfg.get("inbox_mode") or "wait_or_channel").strip()
        self._has_active_listener: ActiveListenerChecker | None = has_active_listener
        self._inbox.register_reply_callback(self.bot_id, self._on_mcp_reply_received)

    def set_active_listener_checker(self, checker: ActiveListenerChecker | None) -> None:
        """动态绑定或替换只读监听在线状态探测回调。"""
        self._has_active_listener = checker

    def _is_listener_online(self) -> bool:
        """检测外部是否已有活跃 MCP Events 订阅或在线拉取监听者（未注入回调时默认视为在线）。"""
        checker = self._has_active_listener
        if checker is None:
            return True
        try:
            return bool(checker(self.bot_id))
        except Exception:  # noqa: BLE001
            return True

    @property
    def inbox(self) -> HardwareVoiceInbox:
        return self._inbox

    async def _on_mcp_reply_received(self, msg: VoiceInboxMessage, reply_text: str) -> None:
        """当外部 MCP 客户端或 Claude Code Channel 回发答复时，完成该轮硬件任务闭环。"""
        clean = (reply_text or "").strip()
        await self._mark_task_status(msg.task_id, "completed")
        if clean:
            await self._emit(
                OutboundEvent.text_delta(
                    bot_id=self.bot_id,
                    session_id=msg.session_id,
                    text=clean,
                    final=True,
                    task_id=msg.task_id,
                    node_id=msg.node_id,
                )
            )
        await self._emit(
            OutboundEvent.task_done(
                bot_id=self.bot_id,
                session_id=msg.session_id,
                final_state=TaskDoneFinalState.COMPLETED,
                summary_text=clean[:256] or t("northbridge.driver_err.mcp_replied"),
                task_id=msg.task_id,
                node_id=msg.node_id,
            )
        )

    async def health_check(self, *, lang: str | None = None) -> HealthStatus:
        unread = self._inbox.list_messages(bot_id=self.bot_id, unread_only=True, limit=50)
        return HealthStatus(
            healthy=True,
            status=HealthState.OK,
            latency_ms=0.2,
            detail=t(
                "northbridge.driver_err.mcp_inbox_ready",
                lang=lang,
                client_kind=self._client_kind,
                count=len(unread),
            ),
        )

    async def dispatch_turn(self, turn_ctx: TurnContext | Mapping[str, Any]) -> DispatchAck:
        ctx = validate_turn_context(turn_ctx)
        user_text = (ctx.text or "").strip()
        turn_lang = detect_text_lang(user_text) if user_text else None
        if ctx.modality == TurnModality.TEXT and not user_text:
            raise AdapterError(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                t("northbridge.driver_err.blank_text_turn", lang=turn_lang),
                retryable=False,
            )

        task_id = f"mcpb-{uuid.uuid4().hex[:14]}"
        accepted_at_ms = int(time.time() * 1000)
        await self._track_task(
            task_id=task_id,
            session_id=ctx.session_id,
            node_id=ctx.node_id,
            status="running",
        )
        self._inbox.push_message(
            bot_id=self.bot_id,
            node_id=ctx.node_id,
            session_id=ctx.session_id,
            turn_id=ctx.turn_id,
            task_id=task_id,
            text=user_text or f"[{ctx.modality}]",
        )
        if self._is_listener_online():
            await self._emit(
                OutboundEvent.agent_status(
                    bot_id=self.bot_id,
                    session_id=ctx.session_id,
                    state=TerminalState.THINKING,
                    detail=t("northbridge.driver_err.mcp_queued_waiting", lang=turn_lang),
                    task_id=task_id,
                    node_id=ctx.node_id,
                )
            )
        else:
            channel_label = _friendly_channel_label(self.bot_id, self._client_kind)
            notice_text = t(
                "northbridge.driver_err.mcp_offline_body",
                lang=turn_lang,
                channel_label=channel_label,
            )
            await self._emit(
                OutboundEvent.assistant_card(
                    bot_id=self.bot_id,
                    session_id=ctx.session_id,
                    card_id=f"mcp-offline-{task_id}",
                    title=t(
                        "northbridge.driver_err.mcp_offline_title",
                        lang=turn_lang,
                        channel_label=channel_label,
                    ),
                    body=notice_text,
                    urgency="normal",
                    ttl_seconds=20,
                    task_id=task_id,
                    node_id=ctx.node_id,
                )
            )
            await self._emit(
                OutboundEvent.agent_status(
                    bot_id=self.bot_id,
                    session_id=ctx.session_id,
                    state=TerminalState.IDLE,
                    detail="mcp_listener_offline",
                    task_id=task_id,
                    node_id=ctx.node_id,
                )
            )
        return DispatchAck(
            accepted=True,
            task_id=task_id,
            status=DispatchTaskStatus.QUEUED,
            accepted_at_ms=accepted_at_ms,
        )

    async def close(self) -> None:
        self._inbox.unregister_reply_callback(self.bot_id)
        await super().close()


__all__ = ["McpBidirectionalDriver"]
