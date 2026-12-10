"""北桥引擎四：双向 MCP 信道引擎（让 Grok / ChatGPT / Claude 等纯 MCP 客户端听得见、答得出）。"""

from __future__ import annotations

import time
import uuid
from collections.abc import Mapping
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
from botbod_hub.northbridge.drivers.base import (
    NorthbridgeDriverBase,
    validate_turn_context,
)
from botbod_hub.northbridge.mcp_inbox import HardwareVoiceInbox, VoiceInboxMessage


class McpBidirectionalDriver(NorthbridgeDriverBase):
    """双向 MCP 信道适配器：将硬件语音投入共享加密收件箱并由 MCP 监听工具或反向通道桥回传答复。"""

    def __init__(
        self,
        *,
        bot_id: str,
        inbox: HardwareVoiceInbox,
        config: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(bot_id=bot_id)
        self._inbox = inbox
        cfg = dict(config or {})
        self._client_kind: str = str(cfg.get("client_kind") or "mcp_connector").strip()
        self._inbox_mode: str = str(cfg.get("inbox_mode") or "wait_or_channel").strip()
        self._inbox.register_reply_callback(self.bot_id, self._on_mcp_reply_received)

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
                summary_text=clean[:256] or "已通过双向 MCP 信道完成回复",
                task_id=msg.task_id,
                node_id=msg.node_id,
            )
        )

    async def health_check(self) -> HealthStatus:
        unread = self._inbox.list_messages(bot_id=self.bot_id, unread_only=True, limit=50)
        return HealthStatus(
            healthy=True,
            status=HealthState.OK,
            latency_ms=0.2,
            detail=(
                f"双向 MCP 语音信箱已就绪（模式：{self._client_kind}，"
                f"当前待读硬件消息 {len(unread)} 条）"
            ),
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
        await self._emit(
            OutboundEvent.agent_status(
                bot_id=self.bot_id,
                session_id=ctx.session_id,
                state=TerminalState.THINKING,
                detail="硬件语音已写入双向 MCP 信箱，等待智能体监听并回复",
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
