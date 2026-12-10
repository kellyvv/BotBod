"""BBP-Lite/1.0 WebSocket 握手前置鉴权与运行时解析辅助模块。"""

from __future__ import annotations

import hmac
import inspect
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, WebSocket

from botbod_hub.security.redaction import RedactingLogFilter

logger = logging.getLogger(__name__)
if not any(isinstance(flt, RedactingLogFilter) for flt in logger.filters):
    logger.addFilter(RedactingLogFilter())


class _DeviceBindingMismatchError(Exception):
    """访问令牌绑定设备与握手声明 X-BotBod-Device-Id 不一致的内部哨兵异常。"""


class _MissingDeviceIdForProvisioningError(Exception):
    """使用全局引导密钥接入 BBP-Lite 但缺失 X-BotBod-Device-Id 的内部哨兵异常。"""


@dataclass(frozen=True, slots=True)
class BbpAuthContext:
    """通过前置握手鉴权后的 BBP-Lite 连接上下文。"""

    token_redacted: str
    device_id: str | None
    bbp_version: str
    auth_source: str


def resolve_runtime(runtime: Any) -> tuple[Any, Any | None, Any | None]:
    """统一解包 HubCore 或包含 .core 的 HubRuntime 容器对象。"""
    if runtime is None:
        raise TypeError("网关运行时对象 runtime 不能为空")

    core = getattr(runtime, "core", None) if hasattr(runtime, "core") else None
    resolved_core = core if core is not None else runtime

    for required_attr in ("register_device", "submit_turn", "subscribe_events"):
        if not hasattr(resolved_core, required_attr):
            raise TypeError(
                f"runtime/core 缺少必要的中枢接口方法: {required_attr}"
            )

    config = getattr(runtime, "config", None) or getattr(resolved_core, "config", None)
    return resolved_core, config, runtime


def _redact_token(token: str) -> str:
    if len(token) <= 8:
        return "***"
    return f"{token[:4]}...{token[-4:]}"


def _extract_bearer_token(auth_header: str | None) -> str | None:
    if not isinstance(auth_header, str):
        return None
    stripped = auth_header.strip()
    if not stripped:
        return None
    parts = stripped.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    if not token or any(ch.isspace() for ch in token):
        return None
    return token


async def _invoke_validator(
    fn: Callable[..., Any],
    token: str,
    device_id: str | None,
) -> bool:
    """兼容单参 (token) 或双参 (token, device_id) 同步/异步令牌校验回调。"""
    try:
        sig = inspect.signature(fn)
        positional = [
            p
            for p in sig.parameters.values()
            if p.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(
            p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values()
        )
        if has_varargs or len(positional) >= 2:
            result = fn(token, device_id)
        else:
            result = fn(token)
    except (TypeError, ValueError):
        result = fn(token)

    if inspect.isawaitable(result):
        result = await result
    return bool(result)


async def _record_auth_failure(
    core: Any,
    *,
    device_id: str | None,
    reason: str,
    bbp_version: str | None,
) -> None:
    ledger = getattr(core, "ledger", None)
    if ledger is None:
        return
    append_fn = getattr(ledger, "aappend", None) or getattr(ledger, "append", None)
    if not callable(append_fn):
        return
    try:
        res = append_fn(
            command="bbp_lite.ws_handshake",
            params={
                "node_id": device_id or "unknown",
                "bbp_version": bbp_version or "unspecified",
                "authorization": "<REDACTED>",
            },
            layer1="block",
            layer2="block",
            final="block",
            reason=reason,
        )
        if inspect.isawaitable(res):
            await res
    except Exception as exc:  # noqa: BLE001
        logger.debug("记录 BBP-Lite 鉴权失败审计条目异常已忽略: %s", exc)


def _resolve_provisioning_service(runtime: Any, core: Any) -> Any | None:
    """按显式挂载 -> M3-1 共享注册表顺序解析 ProvisioningTokenService 实例。"""
    for holder in (runtime, core):
        if holder is None:
            continue
        for attr_name in ("token_service", "provisioning_token_service", "provisioning"):
            candidate = getattr(holder, attr_name, None)
            if candidate is not None:
                return candidate

    try:
        from botbod_hub.provisioning import get_or_create_token_service

        return get_or_create_token_service(runtime)
    except Exception as exc:  # noqa: BLE001
        logger.debug("解析共享 ProvisioningTokenService 失败: %s", exc)
        return None


def _count_positional_params(fn: Callable[..., Any]) -> tuple[int, bool]:
    """统计可调用对象的位置参数数量及是否存在可变位置参数。"""
    sig = inspect.signature(fn)
    positional = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    return len(positional), has_varargs


async def _verify_with_provisioning_service(
    prov_service: Any,
    *,
    token: str,
    device_id: str | None,
) -> tuple[str | None, str | None]:
    """委托 M3-1 配网令牌服务或自定义配网桩完成校验与设备绑定核查。"""
    try:
        from botbod_hub.provisioning import ProvisioningAuthError
    except Exception:  # noqa: BLE001
        ProvisioningAuthError = Exception  # type: ignore[assignment,misc]

    verify_access_fn = getattr(prov_service, "verify_access_token", None)
    if callable(verify_access_fn):
        try:
            pos_count, has_varargs = _count_positional_params(verify_access_fn)
            if pos_count == 1 and not has_varargs:
                result = verify_access_fn(token)
            elif has_varargs or pos_count >= 2:
                result = verify_access_fn(token, device_id)
            else:
                result = verify_access_fn(token)
            if inspect.isawaitable(result):
                result = await result
        except ProvisioningAuthError:
            return None, None
        except Exception:  # noqa: BLE001
            return None, None

        if isinstance(result, bool):
            return ("provisioning_token_service", device_id) if result else (None, None)
        if isinstance(result, str):
            bound_device_id = result.strip()
            if not bound_device_id:
                return None, None
            if device_id and not hmac.compare_digest(
                bound_device_id.encode("utf-8"), device_id.encode("utf-8")
            ):
                raise _DeviceBindingMismatchError(
                    f"访问令牌绑定设备 {bound_device_id} 与声明设备 {device_id} 不一致"
                )
            return "provisioning_token_service", bound_device_id
        return None, None

    for method_name in ("verify_token", "authenticate_device_token"):
        fn = getattr(prov_service, method_name, None)
        if callable(fn):
            try:
                ok = await _invoke_validator(fn, token, device_id)
            except Exception:  # noqa: BLE001
                return None, None
            return (f"provisioning.{method_name}", device_id) if ok else (None, None)

    return None, None


async def _verify_token(
    *,
    token: str,
    device_id: str | None,
    core: Any,
    config: Any | None,
    runtime: Any,
    token_validator: Callable[..., Any] | None,
) -> tuple[str | None, str | None]:
    """严格 5 层默认拒绝鉴权流水线，返回 (auth_source, verified_device_id)。"""
    # 1. 显式注入 token_validator（存在即独占裁决，不穿透）
    if token_validator is not None:
        try:
            ok = await _invoke_validator(token_validator, token, device_id)
        except Exception:  # noqa: BLE001
            return None, None
        return ("injected_validator", device_id) if ok else (None, None)

    # 2. 运行时显式挂载校验回调（存在即独占裁决，不穿透）
    for attr_name in ("verify_bbp_token", "verify_device_token"):
        fn = getattr(runtime, attr_name, None)
        if callable(fn):
            try:
                ok = await _invoke_validator(fn, token, device_id)
            except Exception:  # noqa: BLE001
                return None, None
            return (f"runtime.{attr_name}", device_id) if ok else (None, None)

    # 3. 中枢配置静态白名单（支持字符串或 {token, device_id} 映射）
    extra_sections = getattr(config, "extra_sections", None) if config is not None else None
    if isinstance(extra_sections, Mapping):
        gateways_sec = extra_sections.get("gateways")
        if isinstance(gateways_sec, Mapping):
            bbp_sec = gateways_sec.get("bbp_lite")
            if isinstance(bbp_sec, Mapping):
                allowed = (
                    bbp_sec.get("allowed_tokens")
                    if "allowed_tokens" in bbp_sec
                    else bbp_sec.get("tokens")
                )
                if isinstance(allowed, Sequence) and not isinstance(allowed, (str, bytes)):
                    token_bytes = token.encode("utf-8")
                    for item in allowed:
                        if isinstance(item, str) and item:
                            if hmac.compare_digest(token_bytes, item.encode("utf-8")):
                                return "config_whitelist", device_id
                        elif isinstance(item, Mapping):
                            item_tok = item.get("token")
                            if (
                                isinstance(item_tok, str)
                                and item_tok
                                and hmac.compare_digest(token_bytes, item_tok.encode("utf-8"))
                            ):
                                raw_bound = item.get("device_id")
                                bound_id = (
                                    raw_bound.strip()
                                    if isinstance(raw_bound, str) and raw_bound.strip()
                                    else None
                                )
                                if (
                                    bound_id
                                    and device_id
                                    and not hmac.compare_digest(
                                        bound_id.encode("utf-8"), device_id.encode("utf-8")
                                    )
                                ):
                                    raise _DeviceBindingMismatchError(
                                        "静态白名单令牌绑定设备与请求头不一致"
                                    )
                                return "config_whitelist", bound_id or device_id

    # 4. M3-1 共享 ProvisioningTokenService 真实校验
    prov_service = _resolve_provisioning_service(runtime, core)
    if prov_service is not None:
        auth_source, bound_device_id = await _verify_with_provisioning_service(
            prov_service,
            token=token,
            device_id=device_id,
        )
        if auth_source is not None:
            return auth_source, bound_device_id

    # 5. 显式非空引导密钥常数时间比对（必须提供非空 X-BotBod-Device-Id 防止首帧跨设备篡改）
    provisioning_secret = (
        getattr(config, "provisioning_hmac_secret", None) if config is not None else None
    )
    if isinstance(provisioning_secret, str):
        secret_clean = provisioning_secret.strip()
        if secret_clean and hmac.compare_digest(
            token.encode("utf-8"), secret_clean.encode("utf-8")
        ):
            if not device_id:
                raise _MissingDeviceIdForProvisioningError(
                    "使用引导密钥接入 BBP-Lite 必须提供非空 X-BotBod-Device-Id 请求头"
                )
            return "provisioning_secret", device_id

    # 6. 默认拒绝终点
    return None, None


async def authenticate_bbp_websocket(
    websocket: WebSocket,
    runtime: Any,
    *,
    token_validator: Callable[..., Any] | None = None,
) -> BbpAuthContext:
    """在 websocket.accept() 前执行严格的 HTTP 401 鉴权，绝不接受未授权升级。"""
    core, config, resolved_runtime = resolve_runtime(runtime)
    headers = websocket.headers
    auth_header = headers.get("authorization")
    device_id_raw = headers.get("x-botbod-device-id")
    device_id = (
        device_id_raw.strip()
        if isinstance(device_id_raw, str) and device_id_raw.strip()
        else None
    )
    bbp_version_raw = headers.get("x-bbp-version")
    bbp_version = (
        bbp_version_raw.strip()
        if isinstance(bbp_version_raw, str) and bbp_version_raw.strip()
        else "1.0"
    )

    if bbp_version != "1.0":
        await _record_auth_failure(
            core,
            device_id=device_id,
            reason=f"不支持的 BBP 版本头: {bbp_version}",
            bbp_version=bbp_version,
        )
        raise HTTPException(status_code=401, detail="不支持的 X-BBP-Version 版本")

    token = _extract_bearer_token(auth_header)
    if token is None:
        await _record_auth_failure(
            core,
            device_id=device_id,
            reason="缺失或畸形的 Bearer Authorization 请求头",
            bbp_version=bbp_version,
        )
        raise HTTPException(status_code=401, detail="缺失或无效的 Bearer 认证令牌")

    try:
        auth_source, verified_device_id = await _verify_token(
            token=token,
            device_id=device_id,
            core=core,
            config=config,
            runtime=resolved_runtime,
            token_validator=token_validator,
        )
    except _DeviceBindingMismatchError:
        await _record_auth_failure(
            core,
            device_id=device_id,
            reason="BBP-Lite 访问令牌与请求 X-BotBod-Device-Id 不匹配",
            bbp_version=bbp_version,
        )
        raise HTTPException(
            status_code=401, detail="设备访问令牌与声明设备标识不匹配"
        ) from None
    except _MissingDeviceIdForProvisioningError:
        await _record_auth_failure(
            core,
            device_id=None,
            reason="使用全局引导密钥接入 BBP-Lite 缺失 X-BotBod-Device-Id 请求头",
            bbp_version=bbp_version,
        )
        raise HTTPException(
            status_code=401, detail="使用引导密钥接入 BBP-Lite 必须提供 X-BotBod-Device-Id 请求头"
        ) from None

    if auth_source is None:
        await _record_auth_failure(
            core,
            device_id=device_id,
            reason="BBP-Lite Bearer 令牌校验未通过",
            bbp_version=bbp_version,
        )
        raise HTTPException(status_code=401, detail="BBP-Lite 访问令牌无效或已失效")

    return BbpAuthContext(
        token_redacted=_redact_token(token),
        device_id=device_id or verified_device_id,
        bbp_version=bbp_version,
        auth_source=auth_source,
    )


__all__ = [
    "BbpAuthContext",
    "authenticate_bbp_websocket",
    "resolve_runtime",
]
