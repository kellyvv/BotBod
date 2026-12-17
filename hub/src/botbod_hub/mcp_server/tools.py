"""BotBod 远端物理 MCP 六大工具注册、入参防绕过校验与 HubCore 契约桥接层。"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.tools.base import Tool
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field

from botbod_hub.core.errors import CoreError, CoreErrorCode
from botbod_hub.mcp_server.auth import extract_bot_id
from botbod_hub.mcp_server.schemas import (
    build_mcp_error_payload,
    load_mcp_contracts,
    validate_tool_input_or_error,
    validate_tool_output,
)
from botbod_hub.security.errors import (
    AuditLedgerError,
    InternalSecurityErrorCode,
    SecurityPolicyError,
)
from botbod_hub.security.policy import PolicyContext
from botbod_hub.security.redaction import RedactingLogFilter

if TYPE_CHECKING:
    from botbod_hub.core.hub_core import HubCore
    from botbod_hub.registry.models import DeviceRecord

logger = logging.getLogger(__name__)
if not any(isinstance(f, RedactingLogFilter) for f in logger.filters):
    logger.addFilter(RedactingLogFilter())

_MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024  # 2 MiB
_ALLOWED_IMAGE_MIME_TYPES = frozenset({"image/jpeg", "image/webp"})
_ALLOWED_SENSOR_STATUSES = frozenset({"ok", "stale", "unavailable"})

_SENSOR_DEFAULT_UNITS: dict[str, str] = {
    "temperature": "C",
    "temperature_c": "C",
    "temp": "C",
    "humidity": "%",
    "humidity_pct": "%",
    "ambient_lux": "lux",
    "lux": "lux",
    "battery": "%",
    "battery_pct": "%",
    "pressure": "hPa",
    "pressure_hpa": "hPa",
    "imu_accel_z": "g",
    "imu_flip_count": "count",
}


def _ok_result(payload: dict[str, Any]) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
        structured_content=payload,
        is_error=False,
    )


def _error_result(err_payload: dict[str, Any]) -> CallToolResult:
    validated = build_mcp_error_payload(
        code=str(err_payload.get("code", "FAIL_CLOSED_INTERNAL_ERROR")),
        message=str(err_payload.get("message", "操作被安全策略拒绝")),
        fail_closed=bool(err_payload.get("fail_closed", True)),
        retryable=bool(err_payload.get("retryable", False)),
        node_id=err_payload.get("node_id"),
        audit_entry_hash=err_payload.get("audit_entry_hash"),
    )
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(validated, ensure_ascii=False))],
        structured_content=validated,
        is_error=True,
    )


def _current_bot_id() -> str | None:
    token = get_access_token()
    if token is None:
        return None
    return extract_bot_id(token)


def _list_accessible_devices(
    core: HubCore,
    *,
    include_offline: bool,
    bot_id: str | None,
) -> list[Any]:
    """按 bot_id 严格列出当前主体可访问的设备；bot_id 为 None 时仅保留无绑定的公共设备。"""
    if bot_id is not None:
        return core.registry.list_devices(include_offline=include_offline, bot_id=bot_id)
    all_summaries = core.registry.list_devices(include_offline=include_offline, bot_id=None)
    public_only: list[Any] = []
    for summary in all_summaries:
        rec = core.registry.get_device(summary.node_id)
        if rec is not None and not rec.allowed_bots and not rec.allowed_bots_restricted:
            public_only.append(summary)
    return public_only


def _extract_reply_message_id(context: Any) -> str | None:
    """从 MCP 请求元信息或 HTTP 请求头提取可选回复消息编号（不触碰冻结参数契约）。"""
    if context is None:
        return None
    req_ctx = getattr(context, "request_context", None)
    if req_ctx is None:
        return None
    meta = getattr(req_ctx, "meta", None)
    if meta is not None:
        for attr in ("reply_message_id", "message_id"):
            val = (
                meta.get(attr)
                if isinstance(meta, Mapping)
                else getattr(meta, attr, None)
            )
            if isinstance(val, str) and val.strip():
                return val.strip()[:128]
    request = getattr(req_ctx, "request", None)
    headers = getattr(request, "headers", None) if request is not None else None
    if headers is not None:
        for h_key in ("x-botbod-reply-message-id", "x-reply-message-id"):
            val = headers.get(h_key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:128]
    return None


def _resolve_optional_node_id(
    core: HubCore,
    node_id: str | None,
    bot_id: str | None,
) -> str | None:
    """当可选 node_id 缺省时，按 bot_id 优先级检索默认在线或已绑定设备节点。"""
    if isinstance(node_id, str):
        cleaned = node_id.strip()
        if not cleaned:
            raise SecurityPolicyError(
                InternalSecurityErrorCode.POLICY_BLOCKED,
                "node_id 不能为空白字符串",
            )
        return cleaned

    online_devices = _list_accessible_devices(core, include_offline=False, bot_id=bot_id)
    if online_devices:
        return online_devices[0].node_id

    # 若授权或公共设备存在但全部离线，返回首台设备交由 HubCore/PolicyEngine 判 DEVICE_OFFLINE
    any_accessible = _list_accessible_devices(core, include_offline=True, bot_id=bot_id)
    if any_accessible:
        return any_accessible[0].node_id

    return None


def normalize_snapshot_result(
    res: Mapping[str, Any],
    *,
    node_id: str,
    ledger: Any = None,
) -> dict[str, Any]:
    """严格校验硬件拍照指示灯、Base64 载荷、字节长度与 SHA-256 摘要并导出 7 键结果。"""
    audit_hash = res.get("audit_entry_hash")
    # 物理指示灯未确认点亮（含缺失、False 或非布尔值）时强制故障闭锁并追加阻断审计
    if res.get("led_indicator_lit") is not True:
        block_hash = audit_hash
        if ledger is not None:
            try:
                block_hash = ledger.append(
                    command="botbod_capture_snapshot",
                    params={"node_id": node_id, "led_indicator_lit": res.get("led_indicator_lit")},
                    layer1="block",
                    layer2="allow",
                    final="block",
                    reason="硬件拍照指示灯未确认点亮，拒绝返回图像",
                )
            except Exception as exc:  # noqa: BLE001
                raise SecurityPolicyError(
                    InternalSecurityErrorCode.AUDIT_LEDGER_FAILURE,
                    f"拍照指示灯门控闭锁写入审计账本失败: {exc}",
                    node_id=node_id,
                ) from exc
        raise SecurityPolicyError(
            InternalSecurityErrorCode.CAMERA_DISABLED,
            "硬件拍照指示灯未确认点亮，拒绝返回图像",
            node_id=node_id,
            audit_entry_hash=block_hash,
        )

    raw_b64 = res.get("image_base64")
    if not isinstance(raw_b64, str) or not raw_b64.strip():
        raw_b64 = res.get("image_b64")
    if not isinstance(raw_b64, str) or len(raw_b64.strip()) < 4:
        raise SecurityPolicyError(
            InternalSecurityErrorCode.FAIL_CLOSED_INTERNAL_ERROR,
            "设备未返回有效图像 Base64 载荷",
            node_id=node_id,
            audit_entry_hash=audit_hash,
        )
    image_b64 = raw_b64.strip()
    try:
        decoded_bytes = base64.b64decode(image_b64, validate=True)
    except Exception as exc:
        raise SecurityPolicyError(
            InternalSecurityErrorCode.POLICY_BLOCKED,
            f"设备回传图像 Base64 解码失败: {exc}",
            node_id=node_id,
            audit_entry_hash=audit_hash,
        ) from exc

    actual_len = len(decoded_bytes)
    if actual_len < 1 or actual_len > _MAX_SNAPSHOT_BYTES:
        raise SecurityPolicyError(
            InternalSecurityErrorCode.POLICY_BLOCKED,
            f"图像字节长度 {actual_len} 超出协议允许范围 [1, {_MAX_SNAPSHOT_BYTES}]",
            node_id=node_id,
            audit_entry_hash=audit_hash,
        )

    actual_sha256 = hashlib.sha256(decoded_bytes).hexdigest()
    reported_len = res.get("byte_length")
    if reported_len is not None:
        if isinstance(reported_len, bool) or not isinstance(reported_len, int):
            raise SecurityPolicyError(
                InternalSecurityErrorCode.POLICY_BLOCKED,
                f"图像字节长度声明类型非法: {type(reported_len).__name__}",
                node_id=node_id,
                audit_entry_hash=audit_hash,
            )
        if reported_len != actual_len:
            raise SecurityPolicyError(
                InternalSecurityErrorCode.POLICY_BLOCKED,
                f"图像字节长度声明 ({reported_len}) 与实际载荷 ({actual_len}) 不符",
                node_id=node_id,
                audit_entry_hash=audit_hash,
            )

    reported_sha = res.get("image_sha256")
    if isinstance(reported_sha, str) and reported_sha.strip():
        if reported_sha.strip().lower() != actual_sha256:
            raise SecurityPolicyError(
                InternalSecurityErrorCode.POLICY_BLOCKED,
                "图像 SHA-256 摘要校验不一致，触发故障闭锁",
                node_id=node_id,
                audit_entry_hash=audit_hash,
            )

    mime_type = str(res.get("mime_type") or "image/jpeg").strip().lower()
    if mime_type not in _ALLOWED_IMAGE_MIME_TYPES:
        raise SecurityPolicyError(
            InternalSecurityErrorCode.POLICY_BLOCKED,
            f"不支持的图像 MIME 类型: {mime_type}",
            node_id=node_id,
            audit_entry_hash=audit_hash,
        )

    # 契约修正：剥离多余的 node_id / image_b64，严格导出 7 键
    return {
        "captured": True,
        "mime_type": mime_type,
        "image_base64": image_b64,
        "byte_length": actual_len,
        "image_sha256": actual_sha256,
        "led_indicator_lit": True,
        "audit_entry_hash": str(res["audit_entry_hash"]),
    }


def _compute_card_budget(device: DeviceRecord | None) -> int:
    """依据设备屏幕分辨率估算卡片字符容纳预算，用于精确判定 truncated。"""
    if device is None:
        return 512
    screen = device.screen
    if not screen.has_screen:
        return 128
    if screen.width > 0 and screen.height > 0:
        return max(128, (screen.width * screen.height) // 160)
    return 512


def _infer_sensor_unit(sensor_name: str) -> str:
    lowered = sensor_name.strip().lower()
    if lowered in _SENSOR_DEFAULT_UNITS:
        return _SENSOR_DEFAULT_UNITS[lowered]
    if "temp" in lowered:
        return "C"
    if "lux" in lowered:
        return "lux"
    if "humid" in lowered or "batt" in lowered or "pct" in lowered:
        return "%"
    return ""


def normalize_sensor_readings_payload(
    res: Mapping[str, Any],
    *,
    node_id: str,
    sensor_names: list[str] | None = None,
) -> dict[str, Any]:
    """统一规范化设备传感器载荷：兼容 readings/sensors 嵌套、严格剔除 settings 并按名过滤。"""
    raw_captured = res.get("captured_at_ms")
    if isinstance(raw_captured, int) and not isinstance(raw_captured, bool) and raw_captured >= 0:
        captured_at_ms = raw_captured
    else:
        captured_at_ms = int(time.time() * 1000)

    raw_readings = res.get("readings")
    raw_sensors = res.get("sensors")
    if isinstance(raw_readings, Mapping) and (raw_readings or not isinstance(raw_sensors, Mapping)):
        source_readings: Mapping[str, Any] = raw_readings
    elif isinstance(raw_sensors, Mapping):
        source_readings = raw_sensors
    else:
        metadata_keys = {
            "node_id",
            "captured_at_ms",
            "audit_entry_hash",
            "ok",
            "ts_ms",
            "settings",
            "sensors",
            "readings",
            "source",
            "online",
            "sensors_supported",
            "last_seen_at_ms",
        }
        source_readings = {str(k): v for k, v in res.items() if str(k) not in metadata_keys}

    requested_filter: list[str] | None = None
    requested_set: set[str] | None = None
    if sensor_names:
        requested_filter = [str(name).strip() for name in sensor_names if str(name).strip()]
        if requested_filter:
            requested_set = set(requested_filter)

    normalized_readings: dict[str, dict[str, Any]] = {}
    unavailable_groups: set[str] = set()
    for sensor_key, raw_val in source_readings.items():
        key_str = str(sensor_key).strip()
        if not key_str or key_str == "settings":
            continue
        if isinstance(raw_val, Mapping) and "value" in raw_val:
            status_raw = str(raw_val.get("status", "ok")).strip().lower()
            status = status_raw if status_raw in _ALLOWED_SENSOR_STATUSES else "ok"
            if status == "unavailable":
                unavailable_groups.add(key_str.lower())
            if requested_set is not None and key_str not in requested_set:
                continue
            val = raw_val["value"]
            if not isinstance(val, (bool, int, float, str)):
                continue
            unit = str(raw_val.get("unit", _infer_sensor_unit(key_str)))[:32]
            normalized_readings[key_str] = {
                "value": val,
                "unit": unit,
                "status": status,
            }
        elif isinstance(raw_val, (bool, int, float, str)):
            if requested_set is not None and key_str not in requested_set:
                continue
            normalized_readings[key_str] = {
                "value": raw_val,
                "unit": _infer_sensor_unit(key_str),
                "status": "ok",
            }

    # 若设备按分组上报不可用（如 IMU 离线返回 sensors.imu.status=="unavailable"），
    # 为按子传感器名请求的条目（如 imu_accel_z）补齐 unavailable，避免返回空字典误导。
    if requested_filter and unavailable_groups:
        for req_key in requested_filter:
            if req_key in normalized_readings or "_" not in req_key:
                continue
            group_prefix = req_key.split("_", 1)[0].lower()
            if group_prefix in unavailable_groups:
                normalized_readings[req_key] = {
                    "value": False,
                    "unit": _infer_sensor_unit(req_key)[:32],
                    "status": "unavailable",
                }

    return {
        "node_id": str(res.get("node_id") or node_id),
        "captured_at_ms": captured_at_ms,
        "readings": normalized_readings,
        "audit_entry_hash": str(res["audit_entry_hash"]),
    }


def _record_input_rejection_audit(
    core: HubCore,
    *,
    tool_name: str,
    arguments: Any,
    err_payload: dict[str, Any],
) -> dict[str, Any]:
    """将 Schema 校验拒绝与远程开麦拦截写入防篡改审计账本。"""
    ledger = getattr(core, "ledger", None)
    if ledger is None:
        return err_payload
    try:
        bot_id = _current_bot_id()
        safe_params = (
            dict(arguments)
            if isinstance(arguments, Mapping)
            else {"raw_type": type(arguments).__name__}
        )
        if bot_id and "bot_id" not in safe_params:
            safe_params["bot_id"] = bot_id
        entry_hash = ledger.append(
            command=tool_name,
            params=safe_params,
            layer1="block",
            layer2="not_evaluated",
            final="block",
            reason=str(err_payload.get("message", "入参不符合工具契约")),
        )
        updated = dict(err_payload)
        updated["audit_entry_hash"] = entry_hash
        return build_mcp_error_payload(**updated)
    except AuditLedgerError as exc:
        return exc.to_mcp_error()
    except Exception as exc:  # noqa: BLE001
        return build_mcp_error_payload(
            code="AUDIT_LEDGER_FAILURE",
            message=f"入参拦截写入审计账本失败: {exc}",
            fail_closed=True,
            retryable=False,
            node_id=err_payload.get("node_id"),
        )


class StrictSchemaTool(Tool):
    """在执行 Pydantic 模型之前拦截 tool.run，使用 Draft202012Validator 严格校验原始入参。"""

    hub_core: Any = Field(default=None, exclude=True)

    async def run(
        self,
        arguments: dict[str, Any],
        context: Context[Any, Any],
        convert_result: bool = False,
    ) -> CallToolResult:
        del convert_result
        err_payload = validate_tool_input_or_error(self.name, arguments)
        if err_payload is not None:
            if self.hub_core is not None:
                err_payload = _record_input_rejection_audit(
                    self.hub_core,
                    tool_name=self.name,
                    arguments=arguments,
                    err_payload=err_payload,
                )
            return _error_result(err_payload)

        kwargs = dict(arguments) if isinstance(arguments, Mapping) else {}
        if self.context_kwarg is not None:
            kwargs[self.context_kwarg] = context

        try:
            if self.is_async:
                result = await self.fn(**kwargs)
            else:
                result = self.fn(**kwargs)
        except SecurityPolicyError as exc:
            return _error_result(exc.to_mcp_error())
        except CoreError as exc:
            if exc.code == CoreErrorCode.DEVICE_INVOKE_TIMEOUT:
                return _error_result(
                    build_mcp_error_payload(
                        code="FAIL_CLOSED_INTERNAL_ERROR",
                        message=f"[{exc.code}] {exc.message}",
                        fail_closed=True,
                        retryable=True,
                        node_id=exc.node_id,
                    )
                )
            return _error_result(exc.to_mcp_error())
        except Exception as exc:  # noqa: BLE001
            logger.exception("物理 MCP 工具 %s 执行异常", self.name)
            return _error_result(
                build_mcp_error_payload(
                    code="FAIL_CLOSED_INTERNAL_ERROR",
                    message=f"工具 {self.name} 执行故障闭锁: {exc}",
                    fail_closed=True,
                    retryable=False,
                )
            )

        if isinstance(result, CallToolResult):
            return result
        if isinstance(result, dict):
            return _ok_result(result)
        return _ok_result({"result": result})


async def _run_core_call(
    tool_name: str,
    action: Callable[[], Awaitable[dict[str, Any]]],
    *,
    node_id: str | None = None,
) -> CallToolResult:
    """统一执行工具协程并捕获 SecurityPolicyError / CoreError / 未预期异常。"""
    try:
        out = await action()
        validate_tool_output(tool_name, out)
        return _ok_result(out)
    except SecurityPolicyError as exc:
        return _error_result(exc.to_mcp_error())
    except CoreError as exc:
        if exc.code == CoreErrorCode.DEVICE_INVOKE_TIMEOUT:
            return _error_result(
                build_mcp_error_payload(
                    code="FAIL_CLOSED_INTERNAL_ERROR",
                    message=f"[{exc.code}] {exc.message}",
                    fail_closed=True,
                    retryable=True,
                    node_id=exc.node_id or node_id,
                )
            )
        return _error_result(exc.to_mcp_error())
    except Exception as exc:  # noqa: BLE001
        logger.exception("物理 MCP 工具 %s 内部异常", tool_name)
        return _error_result(
            build_mcp_error_payload(
                code="FAIL_CLOSED_INTERNAL_ERROR",
                message=f"工具 {tool_name} 触发故障闭锁: {exc}",
                fail_closed=True,
                retryable=False,
                node_id=node_id,
            )
        )


def register_physical_tools(mcp_server: MCPServer, core: HubCore) -> None:
    """向 MCPServer 注册全部 6 个物理工具并严格对齐 tools.json 与防绕过规则。"""
    contracts = load_mcp_contracts()

    async def botbod_list_devices(
        context: Context[Any, Any],
        include_offline: bool = False,
        include_guide: bool = False,
    ) -> CallToolResult:
        del context
        bot_id = _current_bot_id()

        async def _exec() -> dict[str, Any]:
            res = await core.mcp_list_devices(
                include_offline=include_offline,
                include_guide=include_guide,
                bot_id=bot_id,
            )
            devices_list = list(res.get("devices") or [])
            if bot_id is None:
                # 匿名/无 bot_id 令牌绝不允许枚举绑定了 allowed_bots 的私有设备，仅保留公共设备
                public_devices: list[dict[str, Any]] = []
                for item in devices_list:
                    nid = item.get("node_id") if isinstance(item, Mapping) else None
                    rec = core.registry.get_device(nid) if isinstance(nid, str) else None
                    if (
                        rec is not None
                        and not rec.allowed_bots
                        and not rec.allowed_bots_restricted
                    ):
                        public_devices.append(item)
                devices_list = public_devices
            # 契约修正：botbod_list_devices.outputSchema 禁止顶层 audit_entry_hash
            return {"devices": devices_list}

        return await _run_core_call("botbod_list_devices", _exec)

    async def botbod_speak(
        context: Context[Any, Any],
        text: str,
        node_id: str | None = None,
        urgency: str = "normal",
        volume_pct: int = 70,
        voice_id: str | None = None,
        emotion: str | None = None,
        gesture: str | None = None,
    ) -> CallToolResult:
        """向物理终端下发语音播报与语境微表情动作。

        鼓励依据回复语境主动传入 emotion（neutral/happy/excited/curious/thinking/shy/surprised/
        alert/comfort）与 gesture（none/wave/celebrate/curious/stretch/bounce/pet/startle/
        ponder/blink）；留空时中枢会根据播报文本与紧急度自动推断贴合的表情动作。
        """
        bot_id = _current_bot_id()
        reply_msg_id = _extract_reply_message_id(context)
        resolved_node = _resolve_optional_node_id(core, node_id, bot_id)

        async def _exec() -> dict[str, Any]:
            matched_msg = (
                core.voice_inbox.find_reply_target(
                    message_id=reply_msg_id,
                    bot_id=bot_id,
                    node_id=resolved_node,
                    prefer_single_acked=True,
                )
                if bot_id
                else None
            )
            res = await core.mcp_speak(
                node_id=resolved_node,
                bot_id=bot_id,
                text=text,
                urgency=urgency,
                volume_pct=volume_pct,
                voice_id=voice_id,
                emotion=emotion,
                gesture=gesture,
                user_request=matched_msg.text if matched_msg else None,
            )
            spoken_node = str(res["node_id"])
            if matched_msg is None and bot_id:
                matched_msg = core.voice_inbox.find_reply_target(
                    message_id=reply_msg_id,
                    bot_id=bot_id,
                    node_id=spoken_node,
                    prefer_single_acked=True,
                )
            if matched_msg is not None:
                # 先标记本轮已通过 mcp_speak 播报，防止后续 text_delta 触发二次自动朗读
                core.mark_task_tts_delivered(
                    node_id=spoken_node,
                    bot_id=matched_msg.bot_id,
                    task_id=matched_msg.task_id,
                    session_id=matched_msg.session_id,
                    turn_id=matched_msg.turn_id,
                )
                await core.voice_inbox.mark_replied(
                    message_id=matched_msg.message_id,
                    bot_id=matched_msg.bot_id,
                    node_id=spoken_node,
                    reply_text=text,
                )
            # 契约修正：剥离内部 message_id，严格保留 5 键
            return {
                "delivered": bool(res.get("delivered", True)),
                "node_id": spoken_node,
                "applied_volume_pct": int(res["applied_volume_pct"]),
                "duration_ms_est": int(res["duration_ms_est"]),
                "audit_entry_hash": str(res["audit_entry_hash"]),
            }

        return await _run_core_call("botbod_speak", _exec, node_id=resolved_node)

    async def botbod_show_card(
        context: Context[Any, Any],
        title: str,
        body: str,
        node_id: str | None = None,
        urgency: str = "normal",
        ttl_seconds: int = 120,
        actions: list[dict[str, str]] | None = None,
    ) -> CallToolResult:
        del context
        bot_id = _current_bot_id()
        resolved_node = _resolve_optional_node_id(core, node_id, bot_id)

        async def _exec() -> dict[str, Any]:
            res = await core.mcp_show_card(
                node_id=resolved_node,
                bot_id=bot_id,
                title=title,
                body=body,
                urgency=urgency,
                ttl_seconds=ttl_seconds,
                actions=actions,
            )
            target_node = str(res["node_id"])
            rec = core.registry.get_device(target_node)
            budget = _compute_card_budget(rec)
            is_truncated = len(body) > budget
            # 契约修正：将 delivered 转为 displayed，补算 truncated 布尔值并剔除 delivered
            return {
                "displayed": bool(res.get("delivered", True)),
                "card_id": str(res["card_id"]),
                "truncated": is_truncated,
                "node_id": target_node,
                "audit_entry_hash": str(res["audit_entry_hash"]),
            }

        return await _run_core_call("botbod_show_card", _exec, node_id=resolved_node)

    async def botbod_ask_approval(
        context: Context[Any, Any],
        action: str,
        title: str,
        summary: str,
        risk_level: str,
        node_id: str | None = None,
        timeout_seconds: int | None = None,
        options: list[str] | None = None,
    ) -> CallToolResult:
        del context
        bot_id = _current_bot_id()
        resolved_node = _resolve_optional_node_id(core, node_id, bot_id)

        async def _exec() -> dict[str, Any]:
            result = await core.mcp_ask_approval(
                node_id=resolved_node,
                bot_id=bot_id,
                action=action,
                title=title,
                summary=summary,
                risk_level=risk_level,
                timeout_seconds=float(timeout_seconds) if timeout_seconds is not None else None,
                options=options,
            )
            # 契约修正：调用 to_mcp_output() 严格导出 7 键（满足 6 条 allOf 不变量）
            return result.to_mcp_output()

        return await _run_core_call("botbod_ask_approval", _exec, node_id=resolved_node)

    async def botbod_capture_snapshot(
        context: Context[Any, Any],
        node_id: str,
        reason: str,
        max_width: int = 640,
        require_fresh_confirm: bool = False,
    ) -> CallToolResult:
        del context
        bot_id = _current_bot_id()

        async def _exec() -> dict[str, Any]:
            clean_node = node_id.strip()
            # 契约修正：若 require_fresh_confirm=True，先做策略预检再发起物理确认审批
            if require_fresh_confirm:
                policy_state = core.registry.get_policy_state(clean_node)
                core.policy.evaluate_or_raise(
                    PolicyContext(
                        command="botbod_capture_snapshot",
                        node_id=clean_node,
                        bot_id=bot_id,
                        params={
                            "reason": reason,
                            "max_width": max_width,
                            "require_fresh_confirm": True,
                        },
                        device=policy_state,
                    )
                )
                confirm_result = await core.mcp_ask_approval(
                    node_id=clean_node,
                    bot_id=bot_id,
                    action="camera.capture_snapshot",
                    title="单帧拍照物理确认",
                    summary=f"应用请求拍摄单帧图像：{reason}"[:512],
                    risk_level="high",
                    timeout_seconds=min(float(core.config.approval_timeout_s), 30.0),
                )
                if not confirm_result.approved:
                    raise SecurityPolicyError(
                        InternalSecurityErrorCode.CAMERA_DISABLED,
                        f"单帧拍照新鲜物理确认未通过 ({confirm_result.decision})",
                        node_id=clean_node,
                        audit_entry_hash=confirm_result.audit_entry_hash,
                    )

            height = max(48, (max_width * 3) // 4)
            resolution = f"{max_width}x{height}"
            res = await core.mcp_capture_snapshot(
                node_id=clean_node,
                bot_id=bot_id,
                resolution=resolution,
                reason=reason,
            )
            return normalize_snapshot_result(
                res,
                node_id=clean_node,
                ledger=getattr(core, "ledger", None),
            )

        return await _run_core_call("botbod_capture_snapshot", _exec, node_id=node_id)

    async def botbod_read_sensors(
        context: Context[Any, Any],
        node_id: str,
        sensor_names: list[str] | None = None,
    ) -> CallToolResult:
        del context
        bot_id = _current_bot_id()

        async def _exec() -> dict[str, Any]:
            clean_node = node_id.strip()
            res = await core.mcp_read_sensors(
                node_id=clean_node,
                bot_id=bot_id,
                sensor_names=sensor_names,
            )
            return normalize_sensor_readings_payload(
                res,
                node_id=clean_node,
                sensor_names=sensor_names,
            )

        return await _run_core_call("botbod_read_sensors", _exec, node_id=node_id)

    fn_map: dict[str, Callable[..., Awaitable[CallToolResult]]] = {
        "botbod_list_devices": botbod_list_devices,
        "botbod_speak": botbod_speak,
        "botbod_show_card": botbod_show_card,
        "botbod_ask_approval": botbod_ask_approval,
        "botbod_capture_snapshot": botbod_capture_snapshot,
        "botbod_read_sensors": botbod_read_sensors,
    }

    for tool_name, fn in fn_map.items():
        spec = contracts.tools[tool_name]
        annotations = ToolAnnotations(**spec.annotations) if spec.annotations else None
        base_tool = Tool.from_function(
            fn,
            name=spec.name,
            title=spec.title,
            description=spec.description,
            annotations=annotations,
        )
        # 使用 StrictSchemaTool 覆写参数、输出 Schema 与运行时入参拦截器
        base_tool.parameters = dict(spec.input_schema)
        base_tool.fn_metadata.output_schema = dict(spec.output_schema)
        strict_tool = StrictSchemaTool(
            fn=base_tool.fn,
            name=base_tool.name,
            title=base_tool.title,
            description=base_tool.description,
            parameters=dict(spec.input_schema),
            fn_metadata=base_tool.fn_metadata,
            is_async=base_tool.is_async,
            context_kwarg=base_tool.context_kwarg,
            resolved_params=base_tool.resolved_params,
            resolver_plans=base_tool.resolver_plans,
            annotations=annotations,
            icons=base_tool.icons,
            meta=base_tool.meta,
            hub_core=core,
        )
        mcp_server._tool_manager._tools[spec.name] = strict_tool


__all__ = ["StrictSchemaTool", "normalize_snapshot_result", "register_physical_tools"]
