"""MUSE 账号控制面客户端：fetch_vms 实例挑选、SUSPENDED 状态感知与一次性令牌刷新。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import httpx

from ._sdk_compat import AdapterErrorCode, parse_retry_after_ms, read_bounded_bytes
from .config import MuseGadgetConfig
from .credential_store import MuseCredentialStore, StoredCredentials, normalize_refresh_token_raw
from .errors import make_muse_error, map_muse_http_error

MAX_ACCOUNT_RESPONSE_BYTES = 256 * 1024


@dataclass(frozen=True, slots=True)
class VmDescriptor:
    """fetch_vms 返回的可用 MUSE 云端虚拟机实例描述。"""

    vm_id: str
    vm_auth_token: str
    vm_ws_url: str
    vm_state: str = ""
    is_default: bool = False


class MuseAccountClient:
    """严格遵循“先查 fetch_vms，仅 401 时触发受锁轮转”铁律的账号控制面客户端。"""

    def __init__(
        self,
        config: MuseGadgetConfig,
        store: MuseCredentialStore,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._config = config
        self._store = store
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(
            timeout=config.connect_timeout_s,
            follow_redirects=False,
            trust_env=config.should_trust_env(),
        )
        self.pairing_rejected = False
        self.auth_rejected = False
        self.last_vm_state = ""

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    def _secrets(self, creds: StoredCredentials | None = None) -> tuple[str, ...]:
        items: list[str] = list(self._config.secret_values())
        if creds is not None:
            items.extend([creds.access_token, creds.refresh_token, creds.sdk_token])
        return tuple(v for v in items if v)

    async def fetch_vm_once(self, creds: StoredCredentials) -> tuple[VmDescriptor | None, int]:
        """携带当前 access_token 查询 GET /fetch_vms；401 返回 (None, 401) 交由上层触发单飞刷新。"""
        url = f"{self._config.api_url_v2}/fetch_vms"
        headers = {
            "Authorization": f"Bearer {creds.access_token}",
            "X-API-Version": "1.0.0",
        }
        try:
            async with self._http.stream("GET", url, headers=headers) as response:
                status = response.status_code
                retry_after_ms = parse_retry_after_ms(response.headers.get("retry-after"))
                body_bytes, truncated = await read_bounded_bytes(
                    response, max_bytes=MAX_ACCOUNT_RESPONSE_BYTES
                )
        except httpx.TimeoutException as exc:
            raise make_muse_error(
                AdapterErrorCode.UPSTREAM_TIMEOUT,
                f"MUSE fetch_vms 请求超时: {exc}",
                secrets=self._secrets(creds),
                retryable=True,
                cause=exc,
            ) from exc
        except httpx.HTTPError as exc:
            raise make_muse_error(
                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                f"MUSE fetch_vms 网络异常: {exc}",
                secrets=self._secrets(creds),
                retryable=True,
                cause=exc,
            ) from exc

        if status == 401:
            self.auth_rejected = True
            return None, 401
        if status == 403:
            self.auth_rejected = True
            raise map_muse_http_error(
                403,
                "MUSE 账号控制面拒绝访问 (HTTP 403)",
                secrets=self._secrets(creds),
                retry_after_ms=retry_after_ms,
            )
        if not (200 <= status < 300):
            raise map_muse_http_error(
                status,
                f"MUSE fetch_vms 返回异常状态码 (HTTP {status})",
                secrets=self._secrets(creds),
                retry_after_ms=retry_after_ms,
            )
        if truncated:
            raise make_muse_error(
                AdapterErrorCode.PROTOCOL_ERROR,
                "MUSE fetch_vms 响应超过安全体积上限",
                secrets=self._secrets(creds),
                upstream_status=status,
            )

        try:
            data = json.loads(body_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise make_muse_error(
                AdapterErrorCode.PROTOCOL_ERROR,
                f"MUSE fetch_vms JSON 解析失败: {exc}",
                secrets=self._secrets(creds),
                upstream_status=status,
                cause=exc,
            ) from exc

        vm_list = data.get("vm_list") if isinstance(data, dict) else None
        if not isinstance(vm_list, list):
            raise make_muse_error(
                AdapterErrorCode.PROTOCOL_ERROR,
                "MUSE fetch_vms 响应缺少 vm_list 数组",
                secrets=self._secrets(creds),
                upstream_status=status,
            )

        first_valid: VmDescriptor | None = None
        selected_state = ""
        for item in vm_list:
            if not isinstance(item, dict):
                continue
            is_default = bool(item.get("default"))
            item_state = str(item.get("vm_state") or "").strip()
            if is_default or len(vm_list) == 1:
                selected_state = item_state
            vm_id = str(item.get("vm_id") or "").strip()
            vm_token = str(item.get("vm_auth_token") or "").strip()
            vm_ws_url = str(item.get("vm_ws_url") or item.get("vm_url") or "").strip()
            if not (vm_id and vm_token and vm_ws_url):
                continue
            desc = VmDescriptor(
                vm_id=vm_id,
                vm_auth_token=vm_token,
                vm_ws_url=vm_ws_url,
                vm_state=item_state,
                is_default=is_default,
            )
            if first_valid is None:
                first_valid = desc
            if is_default:
                self.last_vm_state = item_state
                self.auth_rejected = False
                return desc, status

        self.last_vm_state = selected_state or (first_valid.vm_state if first_valid else "")
        if first_valid is None:
            raise make_muse_error(
                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                "MUSE 账号名下暂无可用云端虚拟机实例",
                secrets=self._secrets(creds),
                retryable=True,
                retry_after_ms=5000,
                upstream_status=status,
            )
        self.auth_rejected = False
        return first_valid, status

    async def _perform_refresh_http(self, creds: StoredCredentials) -> tuple[str, str]:
        """执行 POST /device_token/refresh，请求体 device_id 严格填入 node_id。"""
        raw_refresh = normalize_refresh_token_raw(creds.refresh_token)
        if not raw_refresh:
            self.pairing_rejected = True
            raise make_muse_error(
                AdapterErrorCode.AUTH_INVALID,
                "刷新令牌为空，无法执行轮转",
                secrets=self._secrets(creds),
                retryable=False,
            )
        url = f"{self._config.api_url_v2}/device_token/refresh"
        payload: dict[str, Any] = {"device_id": creds.node_id}
        if creds.sdk_token:
            payload["sdk_token"] = creds.sdk_token
        headers = {
            "Authorization": f"Bearer hatch_refresh:{raw_refresh}",
            "Content-Type": "application/json",
        }
        try:
            async with self._http.stream("POST", url, headers=headers, json=payload) as response:
                status = response.status_code
                retry_after_ms = parse_retry_after_ms(response.headers.get("retry-after"))
                body_bytes, truncated = await read_bounded_bytes(
                    response, max_bytes=MAX_ACCOUNT_RESPONSE_BYTES
                )
        except httpx.TimeoutException as exc:
            raise make_muse_error(
                AdapterErrorCode.UPSTREAM_TIMEOUT,
                f"MUSE 刷新令牌请求超时: {exc}",
                secrets=self._secrets(creds),
                retryable=True,
                cause=exc,
            ) from exc
        except httpx.HTTPError as exc:
            raise make_muse_error(
                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                f"MUSE 刷新令牌网络不可用: {exc}",
                secrets=self._secrets(creds),
                retryable=True,
                cause=exc,
            ) from exc

        if status == 401:
            self.pairing_rejected = True
            self.auth_rejected = True
            raise make_muse_error(
                AdapterErrorCode.AUTH_INVALID,
                "MUSE 刷新令牌已失效（HTTP 401），请重新导入凭证或重新配对",
                secrets=self._secrets(creds),
                retryable=False,
                upstream_status=401,
            )
        if not (200 <= status < 300):
            raise map_muse_http_error(
                status,
                f"MUSE 刷新令牌失败 (HTTP {status})",
                secrets=self._secrets(creds),
                retry_after_ms=retry_after_ms,
            )
        if truncated:
            raise make_muse_error(
                AdapterErrorCode.PROTOCOL_ERROR,
                "MUSE 刷新令牌响应体积超限",
                secrets=self._secrets(creds),
                upstream_status=status,
            )

        try:
            parsed = json.loads(body_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise make_muse_error(
                AdapterErrorCode.PROTOCOL_ERROR,
                f"MUSE 刷新响应 JSON 解析失败: {exc}",
                secrets=self._secrets(creds),
                upstream_status=status,
                cause=exc,
            ) from exc

        if not isinstance(parsed, dict):
            raise make_muse_error(
                AdapterErrorCode.PROTOCOL_ERROR,
                "MUSE 刷新响应不是 JSON 对象",
                secrets=self._secrets(creds),
                upstream_status=status,
            )
        node = parsed.get("payload") if isinstance(parsed.get("payload"), dict) else parsed
        new_access = str(node.get("access_token") or "").strip()
        new_refresh = str(node.get("refresh_token") or "").strip()
        if not (new_access and new_refresh):
            raise make_muse_error(
                AdapterErrorCode.PROTOCOL_ERROR,
                "MUSE 刷新响应缺少 access_token 或 refresh_token",
                secrets=self._secrets(creds),
                upstream_status=status,
            )
        self.pairing_rejected = False
        return new_access, new_refresh

    async def discover_vm(self) -> tuple[VmDescriptor, StoredCredentials]:
        """先查 fetch_vms，仅当返回 401 时走单飞刷新锁并重试一次 fetch_vms。"""
        creds = self._store.current_credentials() or self._store.resolve_and_sync()
        if creds is None or not creds.is_usable():
            raise make_muse_error(
                AdapterErrorCode.AUTH_INVALID,
                "尚未配置完整的 MUSE 配对凭证（需要 access_token、refresh_token 与 node_id）",
                retryable=False,
            )

        vm, status = await self.fetch_vm_once(creds)
        if vm is not None:
            self.pairing_rejected = False
            return vm, creds

        if status != 401:
            raise map_muse_http_error(
                status,
                f"MUSE fetch_vms 返回非预期状态码 (HTTP {status})",
                secrets=self._secrets(creds),
            )
        refreshed = await self._store.refresh_if_stale(
            creds.generation, self._perform_refresh_http
        )
        vm2, status2 = await self.fetch_vm_once(refreshed)
        if vm2 is not None:
            self.pairing_rejected = False
            return vm2, refreshed

        self.pairing_rejected = True
        raise make_muse_error(
            AdapterErrorCode.AUTH_INVALID,
            f"MUSE 刷新令牌后复查 fetch_vms 仍鉴权失败 (HTTP {status2})，请重新导入凭证",
            secrets=self._secrets(refreshed),
            retryable=False,
            upstream_status=status2,
        )


__all__ = [
    "MAX_ACCOUNT_RESPONSE_BYTES",
    "MuseAccountClient",
    "VmDescriptor",
]
