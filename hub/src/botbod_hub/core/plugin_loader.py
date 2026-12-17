"""BotBod 北向 Adapter-ABI/1.0 插件发现、SemVer 校验、故障隔离加载与能力门控代理。"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import inspect
import json
import logging
import re
import sys
import threading
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import jsonschema

import botbod_hub
from botbod_hub.config import HubConfig
from botbod_hub.core.errors import CoreError, CoreErrorCode, sanitize_core_text
from botbod_hub.core.models import (
    AdapterCapabilities,
    AdapterError,
    AdapterErrorCode,
    AdapterManifest,
    AdapterMaturity,
    ApprovalAck,
    ApprovalDecision,
    CancelAck,
    DispatchAck,
    HealthStatus,
    OutboundEvent,
    TurnContext,
    VoiceSession,
    VoiceStreamHandle,
)
from botbod_hub.security.redaction import RedactingLogFilter

logger = logging.getLogger(__name__)
if not any(isinstance(f, RedactingLogFilter) for f in logger.filters):
    logger.addFilter(RedactingLogFilter())

_SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
_SPEC_CLAUSE_RE = re.compile(r"^(>=|<=|>|<|==|~=|!=)\s*(\d+)\.(\d+)\.(\d+)$")

_PROTECTED_ROOT_MODULES: frozenset[str] = frozenset(
    sys.stdlib_module_names
    | {
        "botbod_hub",
        "botbod_adapter_sdk",
        "adapters",
        "pydantic",
        "pydantic_core",
        "annotated_types",
        "typing_extensions",
        "httpx",
        "httpcore",
        "anyio",
        "sniffio",
        "h11",
        "certifi",
        "idna",
        "jsonschema",
        "referencing",
        "rpds",
        "attrs",
        "yaml",
        "fastapi",
        "starlette",
        "uvicorn",
        "mcp",
        "cryptography",
        "websockets",
        "PIL",
        "jwt",
        "google",
    }
)

_FALLBACK_MANIFEST_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "required": [
        "id",
        "display_name",
        "version",
        "maturity",
        "compatible_hub",
        "capabilities",
    ],
    "properties": {
        "schema_version": {"const": "1.0"},
        "id": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$"},
        "display_name": {"type": "string", "minLength": 1, "maxLength": 64},
        "version": {
            "type": "string",
            "pattern": (
                "^(0|[1-9]\\d*)\\.(0|[1-9]\\d*)\\.(0|[1-9]\\d*)"
                "(?:-[0-9A-Za-z-]+(?:\\.[0-9A-Za-z-]+)*)?"
                "(?:\\+[0-9A-Za-z-]+(?:\\.[0-9A-Za-z-]+)*)?$"
            ),
        },
        "maturity": {
            "type": "string",
            "enum": ["native", "companion-sdk", "bridge-hybrid", "experimental"],
        },
        "compatible_hub": {
            "type": "string",
            "pattern": (
                "^(>=|<=|>|<|==|~=|!=)\\s*\\d+\\.\\d+\\.\\d+"
                "(?:\\s*,\\s*(>=|<=|>|<|==|~=|!=)\\s*\\d+\\.\\d+\\.\\d+)*$"
            ),
        },
        "capabilities": {
            "type": "object",
            "required": [
                "async_task",
                "realtime_voice",
                "outbound_mcp",
                "approval_native",
            ],
            "properties": {
                "async_task": {"type": "boolean"},
                "realtime_voice": {"type": "boolean"},
                "outbound_mcp": {"type": "boolean"},
                "approval_native": {"type": "boolean"},
            },
            "additionalProperties": {"type": "boolean"},
        },
        "description": {"type": "string", "minLength": 1, "maxLength": 512},
        "entrypoint": {
            "type": "string",
            "pattern": "^[a-zA-Z_][a-zA-Z0-9_.]*:[a-zA-Z_][a-zA-Z0-9_]*$",
        },
        "config_schema": {"type": "object"},
        "author": {"type": "string", "minLength": 1, "maxLength": 128},
        "license": {"type": "string", "minLength": 1, "maxLength": 64},
    },
    "additionalProperties": False,
}

_IMPORT_LOCK = threading.RLock()


def _find_repo_root() -> Path | None:
    cur = Path(__file__).resolve()
    for parent in cur.parents:
        if (parent / "spec" / "adapter-abi" / "v1" / "manifest.schema.json").is_file():
            return parent
    return None


def _load_manifest_schema() -> dict[str, Any]:
    repo_root = _find_repo_root()
    if repo_root is not None:
        schema_file = repo_root / "spec" / "adapter-abi" / "v1" / "manifest.schema.json"
        try:
            loaded = json.loads(schema_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                return loaded
        except Exception:  # noqa: BLE001
            pass
    return _FALLBACK_MANIFEST_SCHEMA


def _parse_semver(version_str: str) -> tuple[tuple[int, int, int], tuple[str, ...] | None]:
    match = _SEMVER_RE.fullmatch(version_str.strip())
    if match is None:
        raise ValueError(f"非法 SemVer 版本号: {version_str!r}")
    core = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    pre_raw = match.group(4)
    pre = tuple(pre_raw.split(".")) if pre_raw else None
    return core, pre


def _compare_prerelease(left: tuple[str, ...] | None, right: tuple[str, ...] | None) -> int:
    if left is None and right is None:
        return 0
    if left is None:
        return 1
    if right is None:
        return -1
    for l_part, r_part in zip(left, right, strict=False):
        l_num = l_part.isdigit()
        r_num = r_part.isdigit()
        if l_num and r_num:
            li, ri = int(l_part), int(r_part)
            if li != ri:
                return -1 if li < ri else 1
        elif l_num != r_num:
            return -1 if l_num else 1
        elif l_part != r_part:
            return -1 if l_part < r_part else 1
    if len(left) == len(right):
        return 0
    return -1 if len(left) < len(right) else 1


def _compare_semver(left_str: str, right_str: str) -> int:
    l_core, l_pre = _parse_semver(left_str)
    r_core, r_pre = _parse_semver(right_str)
    if l_core != r_core:
        return -1 if l_core < r_core else 1
    return _compare_prerelease(l_pre, r_pre)


def is_hub_version_compatible(spec: str, hub_version: str | None = None) -> bool:
    """使用纯标准库 SemVer 比较器校验 hub_version 是否落入 compatible_hub 区间。"""
    current_ver = (hub_version or getattr(botbod_hub, "__version__", "0.1.0")).strip()
    _parse_semver(current_ver)
    clauses = [item.strip() for item in spec.split(",") if item.strip()]
    if not clauses:
        raise ValueError("compatible_hub 版本区间不能为空")

    for clause in clauses:
        match = _SPEC_CLAUSE_RE.fullmatch(clause)
        if match is None:
            raise ValueError(f"非法版本比较子句: {clause!r}")
        op, maj_s, min_s, pat_s = match.groups()
        target_str = f"{int(maj_s)}.{int(min_s)}.{int(pat_s)}"
        cmp_val = _compare_semver(current_ver, target_str)
        if op == ">=" and cmp_val < 0:
            return False
        if op == "<=" and cmp_val > 0:
            return False
        if op == ">" and cmp_val <= 0:
            return False
        if op == "<" and cmp_val >= 0:
            return False
        if op == "==" and cmp_val != 0:
            return False
        if op == "!=" and cmp_val == 0:
            return False
        if op == "~=":
            upper = f"{int(maj_s)}.{int(min_s) + 1}.0"
            if cmp_val < 0 or _compare_semver(current_ver, upper) >= 0:
                return False
    return True


@runtime_checkable
class BotAdapterProtocol(Protocol):
    """北向适配器鸭子类型运行时协议（兼容 BotAdapter 子类与黑盒纯字典插件）。"""

    async def health_check(self) -> HealthStatus | Mapping[str, Any]: ...

    async def dispatch_turn(self, turn_ctx: Any) -> DispatchAck | Mapping[str, Any]: ...

    async def cancel_task(self, task_id: str) -> CancelAck | Mapping[str, Any]: ...

    async def submit_approval(
        self, approval_id: str, decision: Any
    ) -> ApprovalAck | Mapping[str, Any]: ...

    async def subscribe_events(self, sink: Any) -> None: ...

    async def open_voice_stream(self, session: Any) -> VoiceStreamHandle | Mapping[str, Any]: ...


def _is_protected_module(mod_name: str) -> bool:
    root = mod_name.split(".", 1)[0]
    return root in _PROTECTED_ROOT_MODULES


def _is_under_dir(mod: Any, base_dir: Path) -> bool:
    mod_file = getattr(mod, "__file__", None)
    if not isinstance(mod_file, str) or not mod_file:
        return False
    try:
        resolved = Path(mod_file).resolve()
        return resolved.is_relative_to(base_dir.resolve())
    except Exception:  # noqa: BLE001
        return False


def _ensure_adapter_sdk_preloaded(plugins_dir: Path | None) -> None:
    if "botbod_adapter_sdk" in sys.modules:
        return
    candidates: list[Path] = []
    if plugins_dir is not None:
        candidates.append(plugins_dir / "_sdk" / "src")
    repo_root = _find_repo_root()
    if repo_root is not None:
        candidates.append(repo_root / "adapters" / "_sdk" / "src")
    for candidate in candidates:
        if (candidate / "botbod_adapter_sdk").is_dir():
            cand_str = str(candidate.resolve())
            if cand_str not in sys.path:
                sys.path.insert(0, cand_str)
            importlib.import_module("botbod_adapter_sdk")
            return


def _convert_error_to_adapter_error(exc: BaseException) -> AdapterError:
    if isinstance(exc, AdapterError):
        return exc
    if hasattr(exc, "to_dict") and callable(exc.to_dict):
        try:
            raw = exc.to_dict()
            if isinstance(raw, Mapping) and raw.get("code"):
                return AdapterError(
                    str(raw["code"]),
                    str(raw.get("message") or str(exc)),
                    retryable=raw.get("retryable"),
                    retry_after_ms=raw.get("retry_after_ms"),
                    upstream_status=raw.get("upstream_status"),
                    cause=exc,
                )
        except Exception:  # noqa: BLE001
            pass
    if hasattr(exc, "code"):
        raw_code = getattr(exc, "code", None)
        raw_msg = getattr(exc, "message", None) or str(exc)
        try:
            code_enum = AdapterErrorCode(str(raw_code))
            return AdapterError(
                code_enum,
                str(raw_msg),
                retryable=getattr(exc, "retryable", None),
                retry_after_ms=getattr(exc, "retry_after_ms", None),
                upstream_status=getattr(exc, "upstream_status", None),
                cause=exc,
            )
        except ValueError:
            pass
    return AdapterError(
        AdapterErrorCode.INTERNAL_ERROR,
        sanitize_core_text(str(exc), max_chars=512, fallback=exc.__class__.__name__),
        cause=exc,
    )


def normalize_webhook_response(res: Any) -> dict[str, Any]:
    """统一归一化适配器入站回调返回值，兼容 (status_code, body) 元组与字典结构。"""
    if (
        isinstance(res, tuple)
        and len(res) == 2
        and isinstance(res[0], int)
        and not isinstance(res[0], bool)
    ):
        status_code, raw_body = res
        body_obj = dict(raw_body) if isinstance(raw_body, Mapping) else {"result": raw_body}
        return {
            "status_code": int(status_code),
            "body": body_obj,
            "payload": body_obj,
        }
    if isinstance(res, Mapping):
        raw_map = dict(res)
        raw_status = raw_map.get("status_code")
        status_val = (
            int(raw_status)
            if isinstance(raw_status, int) and not isinstance(raw_status, bool)
            else 200
        )
        raw_body = raw_map.get("body")
        body_obj = dict(raw_body) if isinstance(raw_body, Mapping) else dict(raw_map)
        raw_payload = raw_map.get("payload")
        payload_obj = dict(raw_payload) if isinstance(raw_payload, Mapping) else body_obj
        out = dict(raw_map)
        out["status_code"] = status_val
        out["body"] = body_obj
        out["payload"] = payload_obj
        return out
    body_fallback = {"result": res}
    return {
        "status_code": 200,
        "body": body_fallback,
        "payload": body_fallback,
        "result": res,
    }


def _extract_model_dict(obj: Any) -> dict[str, Any]:
    if isinstance(obj, Mapping):
        return dict(obj)
    if hasattr(obj, "to_abi_dict") and callable(obj.to_abi_dict):
        return dict(obj.to_abi_dict())
    if hasattr(obj, "model_dump") and callable(obj.model_dump):
        return dict(obj.model_dump(mode="json"))
    raise TypeError(f"无法序列化返回对象: {type(obj).__name__}")


class _BridgeEventSink:
    """适配器事件接收槽代理：统一归一化模型与原生字典事件并投递给核心回调。"""

    def __init__(
        self,
        bot_id: str,
        forwarder: Callable[[OutboundEvent], Awaitable[None] | None],
    ) -> None:
        self._bot_id = bot_id
        self._forwarder = forwarder

    async def emit(self, event: Any) -> None:
        if isinstance(event, OutboundEvent):
            normalized = event
        elif isinstance(event, Mapping):
            payload = dict(event)
            payload.setdefault("bot_id", self._bot_id)
            normalized = OutboundEvent.model_validate(payload)
        else:
            raw = _extract_model_dict(event)
            raw.setdefault("bot_id", self._bot_id)
            normalized = OutboundEvent.model_validate(raw)

        outcome = self._forwarder(normalized)
        if inspect.isawaitable(outcome):
            await outcome

    async def put(self, event: Any) -> None:
        await self.emit(event)


class CapabilityGatedAdapterProxy:
    """能力门控、模型桥接、超时与异常脱敏统一适配器代理。"""

    def __init__(
        self,
        *,
        manifest: AdapterManifest,
        adapter: Any,
        dispatch_timeout_s: float = 5.0,
    ) -> None:
        self.manifest = manifest
        self.bot_id = manifest.id
        self.adapter = adapter
        self._dispatch_timeout_s = max(0.1, float(dispatch_timeout_s))
        self._subscribed_sinks: list[Callable[[OutboundEvent], Awaitable[None] | None]] = []

    def _uses_external_sdk(self) -> Any | None:
        sdk_models = sys.modules.get("botbod_adapter_sdk.models")
        if sdk_models is None:
            return None
        bot_adapter_cls = getattr(sdk_models, "BotAdapter", None)
        if bot_adapter_cls is not None and isinstance(self.adapter, bot_adapter_cls):
            return sdk_models
        return None

    def _adapt_arg(self, method_name: str, core_obj: Any, sdk_model_name: str) -> Any:
        sdk_models = self._uses_external_sdk()
        if sdk_models is not None:
            sdk_cls = getattr(sdk_models, sdk_model_name, None)
            if sdk_cls is not None:
                return sdk_cls.model_validate(core_obj.to_abi_dict())

        method = getattr(self.adapter, method_name, None)
        if method is not None:
            try:
                sig = inspect.signature(method)
                params = [p for p in sig.parameters.values() if p.name != "self"]
                ann = str(params[-1].annotation) if params else ""
                if ("dict" in ann or "Mapping" in ann) and "Any" not in ann:
                    return core_obj.to_abi_dict()
            except (TypeError, ValueError):
                pass
        return core_obj

    async def health_check(self) -> HealthStatus:
        """执行适配器健康检查并归一化为 HealthStatus。"""
        try:
            raw = await self.adapter.health_check()
            return HealthStatus.model_validate(_extract_model_dict(raw))
        except Exception as exc:  # noqa: BLE001
            raise _convert_error_to_adapter_error(exc) from exc

    async def dispatch_turn(self, turn_ctx: TurnContext) -> DispatchAck:
        """派发一轮对话，强制执行 5 秒契约超时保护与异常脱敏转换。"""
        arg = self._adapt_arg("dispatch_turn", turn_ctx, "TurnContext")
        try:
            raw = await asyncio.wait_for(
                self.adapter.dispatch_turn(arg),
                timeout=self._dispatch_timeout_s,
            )
            return DispatchAck.model_validate(_extract_model_dict(raw))
        except TimeoutError as exc:
            raise AdapterError(
                AdapterErrorCode.UPSTREAM_TIMEOUT,
                f"适配器 {self.bot_id} dispatch_turn 超时 ({self._dispatch_timeout_s:.1f}s)",
                retryable=True,
                cause=exc,
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise _convert_error_to_adapter_error(exc) from exc

    async def cancel_task(self, task_id: str) -> CancelAck:
        """取消进行中的适配器任务并归一化为 CancelAck。"""
        try:
            raw = await self.adapter.cancel_task(task_id)
            return CancelAck.model_validate(_extract_model_dict(raw))
        except Exception as exc:  # noqa: BLE001
            raise _convert_error_to_adapter_error(exc) from exc

    async def submit_approval(
        self,
        approval_id: str,
        decision: ApprovalDecision,
    ) -> ApprovalAck:
        """向适配器回传投影为 Adapter-ABI 枚举的物理审批裁决。"""
        sdk_models = self._uses_external_sdk()
        if sdk_models is not None:
            sdk_cls = getattr(sdk_models, "ApprovalDecisionInput", None)
            abi_payload = decision.to_abi_dict(include_option_selection=True)
            arg: Any = sdk_cls.model_validate(abi_payload) if sdk_cls is not None else abi_payload
        else:
            arg = decision.to_abi_dict()
            method = getattr(self.adapter, "submit_approval", None)
            if method is not None:
                try:
                    sig = inspect.signature(method)
                    params = [p for p in sig.parameters.values() if p.name != "self"]
                    ann = str(params[-1].annotation) if params else ""
                    if "ApprovalDecision" in ann and "Mapping" not in ann:
                        arg = decision
                except (TypeError, ValueError):
                    pass
        try:
            raw = await self.adapter.submit_approval(approval_id, arg)
            return ApprovalAck.model_validate(_extract_model_dict(raw))
        except Exception as exc:  # noqa: BLE001
            raise _convert_error_to_adapter_error(exc) from exc

    async def subscribe_events(
        self,
        forwarder: Callable[[OutboundEvent], Awaitable[None] | None],
    ) -> None:
        """为适配器绑定中枢归一化事件接收槽。"""
        self._subscribed_sinks.append(forwarder)
        sink = _BridgeEventSink(self.bot_id, forwarder)
        try:
            await self.adapter.subscribe_events(sink)
        except Exception as exc:  # noqa: BLE001
            raise _convert_error_to_adapter_error(exc) from exc

    async def open_voice_stream(self, session: VoiceSession) -> VoiceStreamHandle:
        """前置核验 realtime_voice 能力开关后建立实时语音流句柄。"""
        if not self.manifest.capabilities.realtime_voice:
            raise AdapterError(
                AdapterErrorCode.UNSUPPORTED_CAPABILITY,
                f"适配器 {self.bot_id} 未声明 realtime_voice 能力",
                retryable=False,
            )
        open_fn = getattr(self.adapter, "open_voice_stream", None)
        if open_fn is None:
            raise AdapterError(
                AdapterErrorCode.UNSUPPORTED_CAPABILITY,
                f"适配器 {self.bot_id} 未实现 open_voice_stream 接口",
                retryable=False,
            )
        arg = self._adapt_arg("open_voice_stream", session, "VoiceSessionInput")
        try:
            raw = await open_fn(arg)
            handle = VoiceStreamHandle.model_validate(_extract_model_dict(raw))
            handle.bind_upstream(raw, adapter=self.adapter)
            return handle
        except Exception as exc:  # noqa: BLE001
            raise _convert_error_to_adapter_error(exc) from exc

    async def send_voice_audio(self, stream_or_session_id: str, audio_bytes: bytes) -> None:
        """通过底层适配器发送实时语音上行帧。"""
        fn = getattr(self.adapter, "send_voice_audio", None)
        if not callable(fn):
            raise AdapterError(
                AdapterErrorCode.UNSUPPORTED_CAPABILITY,
                f"适配器 {self.bot_id} 未提供 send_voice_audio 接口",
                retryable=False,
            )
        try:
            res = fn(stream_or_session_id, audio_bytes)
            if inspect.isawaitable(res):
                await res
        except Exception as exc:  # noqa: BLE001
            raise _convert_error_to_adapter_error(exc) from exc

    async def interrupt_voice_stream(
        self, stream_or_session_id: str, *, reason: str = "user_interrupt"
    ) -> None:
        """通过底层适配器触发实时语音流打断。"""
        fn = getattr(self.adapter, "interrupt_voice_stream", None)
        if not callable(fn):
            raise AdapterError(
                AdapterErrorCode.UNSUPPORTED_CAPABILITY,
                f"适配器 {self.bot_id} 未提供 interrupt_voice_stream 接口",
                retryable=False,
            )
        try:
            res = fn(stream_or_session_id, reason=reason)
            if inspect.isawaitable(res):
                await res
        except Exception as exc:  # noqa: BLE001
            raise _convert_error_to_adapter_error(exc) from exc

    async def close_voice_stream(self, stream_or_session_id: str) -> None:
        """通过底层适配器关闭实时语音流。"""
        fn = getattr(self.adapter, "close_voice_stream", None)
        if not callable(fn):
            raise AdapterError(
                AdapterErrorCode.UNSUPPORTED_CAPABILITY,
                f"适配器 {self.bot_id} 未提供 close_voice_stream 接口",
                retryable=False,
            )
        try:
            res = fn(stream_or_session_id)
            if inspect.isawaitable(res):
                await res
        except Exception as exc:  # noqa: BLE001
            raise _convert_error_to_adapter_error(exc) from exc

    async def handle_inbound_webhook(
        self,
        headers: Mapping[str, str],
        raw_body: bytes | str,
    ) -> dict[str, Any]:
        """统一转发入站回调请求并自动将验签结果转为出站事件（适配 M3 HTTP 路由）。"""
        body_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else bytes(raw_body)
        for method_name in (
            "handle_webhook",
            "handle_inbound_webhook",
            "handle_webhook_event",
            "handle_inbound_callback",
        ):
            fn = getattr(self.adapter, method_name, None)
            if callable(fn):
                try:
                    res = fn(headers, body_bytes)
                    if inspect.isawaitable(res):
                        res = await res
                    return normalize_webhook_response(res)
                except Exception as exc:  # noqa: BLE001
                    raise _convert_error_to_adapter_error(exc) from exc

        verify_fn = getattr(self.adapter, "verify_and_dedup_inbound_webhook", None)
        if callable(verify_fn):
            try:
                res = verify_fn(headers, body_bytes)
                if inspect.isawaitable(res):
                    res = await res
            except Exception as exc:  # noqa: BLE001
                raise _convert_error_to_adapter_error(exc) from exc

            result_dict = dict(res) if isinstance(res, Mapping) else {"accepted": True}
            if result_dict.get("accepted") and not result_dict.get("duplicate"):
                payload_obj = result_dict.get("payload")
                if isinstance(payload_obj, Mapping):
                    text_val = payload_obj.get("text")
                    node_val = payload_obj.get("node_id")
                    session_val = str(payload_obj.get("session_id") or node_val or "default")
                    if isinstance(text_val, str) and text_val:
                        ev = OutboundEvent.text_delta(
                            bot_id=self.bot_id,
                            session_id=session_val,
                            text=text_val,
                            final=True,
                            node_id=str(node_val) if node_val else None,
                        )
                        for sink in list(self._subscribed_sinks):
                            out = sink(ev)
                            if inspect.isawaitable(out):
                                await out
            return result_dict

        raise AdapterError(
            AdapterErrorCode.UNSUPPORTED_CAPABILITY,
            f"适配器 {self.bot_id} 未提供入站回调处理接口",
            retryable=False,
        )

    async def resolve_device_invoke(self, invoke_id: str, output: Any) -> bool:
        """向支持工具结果回填的适配器回传 device_invoke 执行结果。"""
        fn = getattr(self.adapter, "resolve_device_invoke", None)
        if not callable(fn):
            return False
        try:
            res = fn(invoke_id, output)
            if inspect.isawaitable(res):
                res = await res
            return bool(res)
        except Exception as exc:  # noqa: BLE001
            raise _convert_error_to_adapter_error(exc) from exc

    async def close(self) -> None:
        """安全释放底层适配器持有的连接资源。"""
        close_fn = getattr(self.adapter, "close", None)
        if callable(close_fn):
            res = close_fn()
            if inspect.isawaitable(res):
                await res


@dataclass(frozen=True, slots=True)
class SkippedPluginRecord:
    """被故障隔离或版本/合规跳过加载的插件记录。"""

    plugin_dir: Path
    bot_id: str | None
    error_code: str
    reason: str


@dataclass(frozen=True, slots=True)
class LoadedPluginRecord:
    """成功加载并包装为能力门控代理的插件记录。"""

    bot_id: str
    manifest: AdapterManifest
    proxy: CapabilityGatedAdapterProxy
    plugin_dir: Path | None = None
    source: str = "disk"


@dataclass
class PluginLoadResult:
    """插件发现与加载批量结果汇总。"""

    loaded: dict[str, LoadedPluginRecord] = field(default_factory=dict)
    skipped: list[SkippedPluginRecord] = field(default_factory=list)


def _archive_isolated_modules(
    *,
    newly_loaded: list[str],
    plugin_dir: Path,
    bot_id: str,
) -> None:
    """若插件加载了非保护顶层模块（如扁平 plugin.py），将其隔离归档防止同名冲突。"""
    digest = hashlib.sha256(f"{bot_id}:{plugin_dir.resolve()}".encode()).hexdigest()[:16]
    ns_prefix = f"_botbod_hub_plugin_{digest}"
    for mod_name in newly_loaded:
        if _is_protected_module(mod_name):
            continue
        mod = sys.modules.get(mod_name)
        if mod is None or not _is_under_dir(mod, plugin_dir):
            continue
        archived_name = f"{ns_prefix}.{mod_name}"
        sys.modules[archived_name] = mod
        if mod_name in sys.modules and sys.modules[mod_name] is mod:
            sys.modules.pop(mod_name, None)


def _instantiate_plugin_from_dir(
    plugin_dir: Path,
    manifest: AdapterManifest,
    adapter_config: Mapping[str, Any],
    *,
    media_resolver: Callable[[Any], Any] | None = None,
    edge_bridge: Any | None = None,
    fail_fast: bool = False,
) -> Any:
    entrypoint = manifest.entrypoint
    if not entrypoint or ":" not in entrypoint:
        raise CoreError(
            CoreErrorCode.PLUGIN_LOAD_ERROR,
            f"插件 {manifest.id} 清单缺少合法 entrypoint",
            bot_id=manifest.id,
        )
    mod_path, attr_name = entrypoint.split(":", 1)

    search_roots: list[str] = []
    src_dir = plugin_dir / "src"
    if src_dir.is_dir():
        search_roots.append(str(src_dir.resolve()))
    search_roots.append(str(plugin_dir.resolve()))

    with _IMPORT_LOCK:
        _ensure_adapter_sdk_preloaded(plugin_dir.parent)
        orig_sys_path = list(sys.path)
        stashed_modules: dict[str, Any] = {}
        root_pkg = mod_path.split(".", 1)[0]
        if not _is_protected_module(root_pkg):
            for existing_name in list(sys.modules.keys()):
                if existing_name == root_pkg or existing_name.startswith(f"{root_pkg}."):
                    stashed_modules[existing_name] = sys.modules.pop(existing_name)

        before_keys = set(sys.modules.keys())
        try:
            for idx, rpath in enumerate(search_roots):
                if rpath not in sys.path:
                    sys.path.insert(idx, rpath)
            importlib.invalidate_caches()
            module = importlib.import_module(mod_path)
            target = getattr(module, attr_name, None)
            if target is None:
                factory = getattr(module, "create_adapter", None)
                if callable(factory):
                    target = factory
                else:
                    raise AttributeError(f"模块 {mod_path} 缺少入口属性 {attr_name}")

            if inspect.isclass(target):
                sig = inspect.signature(target.__init__)
                params = sig.parameters
                injected_kw: dict[str, Any] = {}
                if media_resolver is not None and "media_resolver" in params:
                    injected_kw["media_resolver"] = media_resolver
                if edge_bridge is not None and "edge_bridge" in params:
                    injected_kw["edge_bridge"] = edge_bridge
                if fail_fast and "fail_fast" in params:
                    injected_kw["fail_fast"] = True
                if "config" in params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                ):
                    instance = target(config=dict(adapter_config), **injected_kw)
                else:
                    positional = [
                        p
                        for p in params.values()
                        if p.name != "self"
                        and p.kind
                        in (
                            inspect.Parameter.POSITIONAL_ONLY,
                            inspect.Parameter.POSITIONAL_OR_KEYWORD,
                        )
                    ]
                    instance = (
                        target(dict(adapter_config), **injected_kw)
                        if positional
                        else target(**injected_kw)
                    )
            elif callable(target):
                sig = inspect.signature(target)
                params = sig.parameters
                injected_kw = {}
                if media_resolver is not None and "media_resolver" in params:
                    injected_kw["media_resolver"] = media_resolver
                if edge_bridge is not None and "edge_bridge" in params:
                    injected_kw["edge_bridge"] = edge_bridge
                if fail_fast and "fail_fast" in params:
                    injected_kw["fail_fast"] = True
                if "config" in params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                ):
                    instance = target(config=dict(adapter_config), **injected_kw)
                else:
                    instance = target(**injected_kw)
            else:
                raise TypeError(f"入口 {entrypoint} 不是可调用类或工厂函数")

            if not isinstance(instance, BotAdapterProtocol):
                raise TypeError(
                    f"插件 {manifest.id} 实例 {type(instance).__name__} 未完整实现六大异步标准方法"
                )

            newly_loaded = [k for k in sys.modules.keys() if k not in before_keys]
            _archive_isolated_modules(
                newly_loaded=newly_loaded,
                plugin_dir=plugin_dir,
                bot_id=manifest.id,
            )
            return instance
        except Exception:
            for mod_name in list(sys.modules.keys()):
                if mod_name not in before_keys and not _is_protected_module(mod_name):
                    sys.modules.pop(mod_name, None)
            raise
        finally:
            for k, v in stashed_modules.items():
                if k not in sys.modules:
                    sys.modules[k] = v
            sys.path[:] = orig_sys_path


def _merge_adapter_config(
    bot_id: str,
    adapters_section: Mapping[str, Any],
    manifest: AdapterManifest,
) -> dict[str, Any]:
    raw_bot_cfg = adapters_section.get(bot_id)
    merged: dict[str, Any] = dict(raw_bot_cfg) if isinstance(raw_bot_cfg, Mapping) else {}

    endpoints = adapters_section.get("endpoints")
    endpoint_url = (
        str(endpoints.get(bot_id)).strip()
        if isinstance(endpoints, Mapping) and endpoints.get(bot_id)
        else ""
    )

    if endpoint_url:
        if bot_id in {"grok-bot", "abi-probe"}:
            merged.setdefault("webhook_url", endpoint_url)
        elif bot_id == "openai-dots":
            if "api_base_url" not in merged:
                if endpoint_url.endswith("/api/chat.postMessage"):
                    merged["api_base_url"] = endpoint_url[: -len("/api/chat.postMessage")]
                else:
                    merged["api_base_url"] = endpoint_url
        elif bot_id == "bytedance-xiaodou":
            mode = str(merged.get("transport_mode") or "feishu").strip().lower()
            if mode == "dingtalk":
                dingtalk_cfg = (
                    dict(merged.get("dingtalk"))
                    if isinstance(merged.get("dingtalk"), Mapping)
                    else {}
                )
                dingtalk_cfg.setdefault("base_url", endpoint_url)
                merged["dingtalk"] = dingtalk_cfg
            elif mode == "open_connector":
                oc_cfg = (
                    dict(merged.get("open_connector"))
                    if isinstance(merged.get("open_connector"), Mapping)
                    else {}
                )
                oc_cfg.setdefault("endpoint_url", endpoint_url)
                merged["open_connector"] = oc_cfg
            else:
                feishu_cfg = (
                    dict(merged.get("feishu")) if isinstance(merged.get("feishu"), Mapping) else {}
                )
                feishu_cfg.setdefault("base_url", endpoint_url)
                merged["feishu"] = feishu_cfg
        elif bot_id == "coze":
            merged.setdefault("api_base", endpoint_url)
        elif bot_id == "local-companion":
            if "socket_path" not in merged and endpoint_url.startswith("unix://"):
                merged["socket_path"] = endpoint_url[len("unix://") :]
        else:
            merged.setdefault("endpoint_url", endpoint_url)

    sockets_dir = adapters_section.get("sockets_dir")
    if (
        bot_id == "local-companion"
        and "socket_path" not in merged
        and isinstance(sockets_dir, (str, Path))
        and str(sockets_dir).strip()
    ):
        candidate = Path(str(sockets_dir).strip()) / "local-companion.sock"
        merged.setdefault("socket_path", str(candidate))

    del manifest
    return merged


class PluginLoader:
    """Adapter-ABI/1.0 插件发现、故障隔离加载与内存测试注册管理器。"""

    def __init__(
        self,
        config: HubConfig,
        *,
        hub_version: str | None = None,
        fallback_adapters_dir: Path | None = None,
        dispatch_timeout_s: float = 5.0,
        media_resolver: Callable[[Any], Any] | None = None,
        edge_bridge: Any | None = None,
        fail_fast: bool = False,
    ) -> None:
        self._config = config
        self._hub_version = hub_version or getattr(botbod_hub, "__version__", "0.1.0")
        if fallback_adapters_dir is not None:
            self._fallback_adapters_dir: Path | None = fallback_adapters_dir
        else:
            repo_root = _find_repo_root()
            self._fallback_adapters_dir = (
                (repo_root / "adapters") if repo_root is not None else None
            )
        self._dispatch_timeout_s = max(0.1, float(dispatch_timeout_s))
        self._media_resolver = media_resolver
        self._edge_bridge = edge_bridge
        self._fail_fast = bool(fail_fast)
        self._manifest_schema = _load_manifest_schema()
        self._validator = jsonschema.Draft202012Validator(self._manifest_schema)
        self._lock = threading.RLock()
        self._loaded: dict[str, LoadedPluginRecord] = {}
        self._skipped: list[SkippedPluginRecord] = []

    @property
    def media_resolver(self) -> Callable[[Any], Any] | None:
        """返回注入给支持适配器的受控媒体解析器。"""
        return self._media_resolver

    @property
    def edge_bridge(self) -> Any | None:
        """返回注入给支持适配器的通用边缘反向桥接网关注册表。"""
        return self._edge_bridge

    @property
    def loaded_plugins(self) -> dict[str, LoadedPluginRecord]:
        """返回已成功加载并激活的插件字典只读副本。"""
        with self._lock:
            return dict(self._loaded)

    def unregister_adapter(self, bot_id: str) -> LoadedPluginRecord | None:
        """线程安全地从内部已加载映射中卸载指定适配器，并返回被移除的记录。"""
        with self._lock:
            return self._loaded.pop(bot_id, None)

    @property
    def skipped_plugins(self) -> list[SkippedPluginRecord]:
        """返回被故障隔离或版本不兼容跳过的插件记录列表。"""
        with self._lock:
            return list(self._skipped)

    def _record_skip(
        self,
        plugin_dir: Path,
        bot_id: str | None,
        error_code: str,
        reason: str,
    ) -> SkippedPluginRecord:
        safe_reason = sanitize_core_text(reason, max_chars=512)
        rec = SkippedPluginRecord(
            plugin_dir=plugin_dir,
            bot_id=bot_id,
            error_code=error_code,
            reason=safe_reason,
        )
        logger.warning(
            "隔离跳过适配器插件 dir=%s bot_id=%s code=%s reason=%s",
            plugin_dir.name,
            bot_id or plugin_dir.name,
            error_code,
            safe_reason,
        )
        return rec

    def _try_load_single_dir(
        self,
        plugin_dir: Path,
        *,
        explicit_enabled: set[str] | None,
        adapters_section: Mapping[str, Any],
        source_tag: str,
    ) -> LoadedPluginRecord | SkippedPluginRecord | None:
        manifest_path = plugin_dir / "manifest.json"
        if not manifest_path.is_file():
            return self._record_skip(
                plugin_dir,
                None,
                "MANIFEST_MISSING",
                f"插件目录 {plugin_dir.name} 缺少 manifest.json",
            )

        try:
            raw_text = manifest_path.read_text(encoding="utf-8")
            raw_manifest = json.loads(raw_text)
        except Exception as exc:  # noqa: BLE001
            return self._record_skip(
                plugin_dir,
                None,
                "MANIFEST_JSON_INVALID",
                f"解析 {plugin_dir.name}/manifest.json 失败: {exc}",
            )

        raw_bot_id = (
            str(raw_manifest.get("id"))
            if isinstance(raw_manifest, Mapping) and raw_manifest.get("id")
            else None
        )

        schema_errors = list(self._validator.iter_errors(raw_manifest))
        if schema_errors:
            first_err = schema_errors[0].message
            return self._record_skip(
                plugin_dir,
                raw_bot_id,
                "MANIFEST_SCHEMA_INVALID",
                f"{plugin_dir.name} 清单不符合 Schema: {first_err}",
            )

        try:
            manifest = AdapterManifest.model_validate(raw_manifest)
        except Exception as exc:  # noqa: BLE001
            return self._record_skip(
                plugin_dir,
                raw_bot_id,
                "MANIFEST_SCHEMA_INVALID",
                f"{plugin_dir.name} 清单模型验证失败: {exc}",
            )

        # 未显式启用的 companion-sdk 插件绝不自动加载
        if explicit_enabled is not None and manifest.id not in explicit_enabled:
            return None
        if (
            explicit_enabled is None
            and manifest.maturity == AdapterMaturity.COMPANION_SDK
            and manifest.id not in adapters_section
            and source_tag == "fallback"
        ):
            return None
        if (
            explicit_enabled is None
            and manifest.maturity == AdapterMaturity.COMPANION_SDK
            and manifest.id not in adapters_section
        ):
            logger.info(
                "未显式配置启用 companion-sdk 插件 %s，按默认合规策略跳过自动加载",
                manifest.id,
            )
            return None

        try:
            compatible = is_hub_version_compatible(
                manifest.compatible_hub,
                hub_version=self._hub_version,
            )
        except ValueError as exc:
            return self._record_skip(
                plugin_dir,
                manifest.id,
                "HUB_VERSION_SPEC_INVALID",
                f"{manifest.id} compatible_hub 格式非法: {exc}",
            )

        if not compatible:
            return self._record_skip(
                plugin_dir,
                manifest.id,
                "HUB_VERSION_INCOMPATIBLE",
                (
                    f"{manifest.id} 要求 compatible_hub={manifest.compatible_hub}，"
                    f"当前中枢为 {self._hub_version}"
                ),
            )

        if not manifest.entrypoint:
            return self._record_skip(
                plugin_dir,
                manifest.id,
                "ENTRYPOINT_MISSING",
                f"{manifest.id} 未在 manifest.json 声明 entrypoint",
            )

        merged_cfg = _merge_adapter_config(manifest.id, adapters_section, manifest)
        try:
            instance = _instantiate_plugin_from_dir(
                plugin_dir,
                manifest,
                merged_cfg,
                media_resolver=self._media_resolver,
                edge_bridge=self._edge_bridge,
                fail_fast=self._fail_fast,
            )
        except Exception as exc:  # noqa: BLE001
            err_code = (
                "ENTRYPOINT_LOAD_FAILED"
                if isinstance(exc, (ImportError, AttributeError, TypeError, CoreError))
                else "ADAPTER_INIT_FAILED"
            )
            return self._record_skip(
                plugin_dir,
                manifest.id,
                err_code,
                f"插件 {manifest.id} ({plugin_dir.name}) 加载或实例化失败: {exc}",
            )

        proxy = CapabilityGatedAdapterProxy(
            manifest=manifest,
            adapter=instance,
            dispatch_timeout_s=self._dispatch_timeout_s,
        )
        return LoadedPluginRecord(
            bot_id=manifest.id,
            manifest=manifest,
            proxy=proxy,
            plugin_dir=plugin_dir,
            source=source_tag,
        )

    def discover_and_load(
        self,
        *,
        enabled_bots: Iterable[str] | None = None,
        clear_disk_plugins: bool = True,
    ) -> PluginLoadResult:
        """扫描 plugins_dir 并按启用白名单回退扫描内置适配器目录。"""
        bots_section = self._config.extra_sections.get("bots", {})
        if enabled_bots is not None:
            explicit_list = [str(b).strip() for b in enabled_bots if str(b).strip()]
            explicit_enabled: set[str] | None = set(explicit_list) if explicit_list else None
        elif isinstance(bots_section, Mapping) and bots_section.get("enabled_bots"):
            raw_enabled = bots_section.get("enabled_bots")
            explicit_list = [str(b).strip() for b in raw_enabled if str(b).strip()]
            explicit_enabled = set(explicit_list) if explicit_list else None
        else:
            explicit_enabled = None

        adapters_raw = self._config.extra_sections.get("adapters", {})
        adapters_section = dict(adapters_raw) if isinstance(adapters_raw, Mapping) else {}

        result = PluginLoadResult()
        with self._lock:
            if clear_disk_plugins:
                self._loaded = {
                    bid: rec for bid, rec in self._loaded.items() if rec.source == "memory"
                }
                self._skipped.clear()

            plugins_dir = self._config.plugins_dir
            if plugins_dir.is_dir():
                for child in sorted(plugins_dir.iterdir(), key=lambda p: p.name):
                    if child.is_symlink() or not child.is_dir():
                        continue
                    if child.name.startswith(("_", ".")):
                        continue
                    outcome = self._try_load_single_dir(
                        child,
                        explicit_enabled=explicit_enabled,
                        adapters_section=adapters_section,
                        source_tag="plugins_dir",
                    )
                    if isinstance(outcome, SkippedPluginRecord):
                        self._skipped.append(outcome)
                        result.skipped.append(outcome)
                    elif isinstance(outcome, LoadedPluginRecord):
                        if outcome.bot_id not in self._loaded:
                            self._loaded[outcome.bot_id] = outcome
                        result.loaded[outcome.bot_id] = outcome

            # 仅当显式启用清单中有尚未加载到的插件时，回退扫描内置 adapters/ 目录
            if (
                explicit_enabled
                and self._fallback_adapters_dir is not None
                and self._fallback_adapters_dir.is_dir()
                and self._fallback_adapters_dir.resolve() != plugins_dir.resolve()
            ):
                missing_ids = explicit_enabled - set(self._loaded.keys())
                if missing_ids:
                    for child in sorted(
                        self._fallback_adapters_dir.iterdir(), key=lambda p: p.name
                    ):
                        if child.is_symlink() or not child.is_dir():
                            continue
                        if child.name.startswith(("_", ".")):
                            continue
                        outcome = self._try_load_single_dir(
                            child,
                            explicit_enabled=missing_ids,
                            adapters_section=adapters_section,
                            source_tag="fallback",
                        )
                        if isinstance(outcome, SkippedPluginRecord):
                            self._skipped.append(outcome)
                            result.skipped.append(outcome)
                        elif isinstance(outcome, LoadedPluginRecord):
                            if outcome.bot_id not in self._loaded:
                                self._loaded[outcome.bot_id] = outcome
                            result.loaded[outcome.bot_id] = outcome
                            missing_ids.discard(outcome.bot_id)

        return result

    def register_adapter(
        self,
        bot_id: str,
        adapter: Any,
        *,
        manifest: AdapterManifest | None = None,
        overwrite: bool = False,
    ) -> LoadedPluginRecord:
        """直接注册内存适配器实例（供单元测试与本地仿真桩使用）。"""
        if not isinstance(adapter, BotAdapterProtocol):
            raise CoreError(
                CoreErrorCode.PLUGIN_LOAD_ERROR,
                f"注册的适配器 {bot_id} 未完整实现六大异步标准接口",
                bot_id=bot_id,
            )
        if manifest is None:
            manifest = AdapterManifest(
                id=bot_id,
                display_name=bot_id,
                version="0.1.0",
                maturity=AdapterMaturity.NATIVE,
                compatible_hub=">=0.1.0,<1.0.0",
                capabilities=AdapterCapabilities(
                    async_task=True,
                    realtime_voice=bool(getattr(adapter, "realtime_voice_enabled", True)),
                    outbound_mcp=True,
                    approval_native=True,
                ),
            )
        with self._lock:
            if bot_id in self._loaded and not overwrite:
                raise CoreError(
                    CoreErrorCode.PLUGIN_LOAD_ERROR,
                    f"适配器 {bot_id} 已注册，设置 overwrite=True 才可覆盖",
                    bot_id=bot_id,
                )
            proxy = CapabilityGatedAdapterProxy(
                manifest=manifest,
                adapter=adapter,
                dispatch_timeout_s=self._dispatch_timeout_s,
            )
            record = LoadedPluginRecord(
                bot_id=bot_id,
                manifest=manifest,
                proxy=proxy,
                plugin_dir=None,
                source="memory",
            )
            self._loaded[bot_id] = record
            return record

    def get_proxy(self, bot_id: str) -> CapabilityGatedAdapterProxy | None:
        """按 bot_id 查询托管适配器代理。"""
        with self._lock:
            rec = self._loaded.get(bot_id)
            return rec.proxy if rec is not None else None


__all__ = [
    "BotAdapterProtocol",
    "CapabilityGatedAdapterProxy",
    "LoadedPluginRecord",
    "PluginLoadResult",
    "PluginLoader",
    "SkippedPluginRecord",
    "is_hub_version_compatible",
    "normalize_webhook_response",
]
