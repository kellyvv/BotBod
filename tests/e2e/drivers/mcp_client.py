"""MCP-Physical/1.0 远端物理 MCP 服务与 OAuth 2.1 黑盒客户端驱动。

覆盖范围：
1. OAuth 2.1 测试 JWT 令牌签发器（支持 HS256/RS256、五大 Scope、只读、过期与篡改签名样本）。
2. 基于官方 mcp==2.3.0 SDK Streamable HTTP 与 httpx2 的 /mcp 会话客户端。
3. 六大冻结物理工具调用封装（严格对齐 tools.json 与 D3/D4/D12 契约校准）。
4. 14 项冻结错误码与 error.schema.json 校验模型。
5. 原始 HTTP POST /mcp 探测方法（覆盖 401/403/404/400 及损坏 JSON-RPC -32700 验证）。
"""

from __future__ import annotations

import contextlib
import json
import re
import ssl
import time
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import httpx2
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client

# ---- MCP-Physical/1.0 冻结常量 ----

MCP_ENDPOINT_PATH = "/mcp"

PHYSICAL_SCOPES: tuple[str, ...] = (
    "physical:read",
    "physical:speak",
    "physical:ui",
    "physical:approve",
    "physical:camera",
)
ALL_PHYSICAL_SCOPES: tuple[str, ...] = PHYSICAL_SCOPES
READONLY_SCOPES: tuple[str, ...] = ("physical:read",)

MCP_TOOL_NAMES: tuple[str, ...] = (
    "botbod_list_devices",
    "botbod_speak",
    "botbod_show_card",
    "botbod_ask_approval",
    "botbod_capture_snapshot",
    "botbod_read_sensors",
)

MCP_ERROR_CODES: tuple[str, ...] = (
    "UNAUTHORIZED",
    "FORBIDDEN_SCOPE",
    "DEVICE_OFFLINE",
    "DEVICE_NOT_FOUND",
    "DND_ACTIVE",
    "RATE_LIMITED",
    "CAMERA_DISABLED",
    "MIC_REMOTE_ACTIVATION_FORBIDDEN",
    "SENSOR_UNSUPPORTED",
    "APPROVAL_TIMEOUT",
    "APPROVAL_REJECTED",
    "AUDIT_LEDGER_FAILURE",
    "POLICY_BLOCKED",
    "FAIL_CLOSED_INTERNAL_ERROR",
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_ALLOWED_ERROR_KEYS = frozenset(
    {"code", "message", "fail_closed", "retryable", "node_id", "audit_entry_hash"}
)


# ---- 异常与数据模型 ----


class MCPClientError(Exception):
    """MCP 黑盒客户端基础异常。"""


class MCPErrorSchemaViolation(MCPClientError):
    """MCP 工具错误体不符合 spec/mcp-physical/v1/error.schema.json。"""


@dataclass(frozen=True)
class MCPToolError:
    """对齐 error.schema.json 的结构化物理工具错误模型。"""

    code: str
    message: str
    fail_closed: bool
    retryable: bool
    node_id: str | None = None
    audit_entry_hash: str | None = None


@dataclass(frozen=True)
class MCPCallOutcome:
    """一次 tools/call 执行后的归一化观测结果。"""

    tool_name: str
    is_error: bool
    data: dict[str, Any] | None
    error: MCPToolError | None
    raw_text: str
    raw_result: types.CallToolResult


@dataclass(frozen=True)
class MCPRawHTTPResponse:
    """原始 HTTP POST /mcp 探测响应。"""

    status_code: int
    headers: dict[str, str]
    body_bytes: bytes
    json_data: Any | None


def validate_mcp_error_payload(payload: Mapping[str, Any]) -> MCPToolError:
    """严格按 spec/mcp-physical/v1/error.schema.json 校验错误字典并转换为 MCPToolError。"""
    if not isinstance(payload, Mapping):
        raise MCPErrorSchemaViolation("错误载荷必须为 JSON 对象")
    extra_keys = set(payload.keys()) - _ALLOWED_ERROR_KEYS
    if extra_keys:
        raise MCPErrorSchemaViolation(f"错误载荷包含未定义字段: {sorted(extra_keys)}")
    for required_key in ("code", "message", "fail_closed", "retryable"):
        if required_key not in payload:
            raise MCPErrorSchemaViolation(f"错误载荷缺少必填字段: {required_key}")

    code = payload["code"]
    if not isinstance(code, str) or code not in MCP_ERROR_CODES:
        raise MCPErrorSchemaViolation(f"非法 MCP 错误码: {code!r}")
    message = payload["message"]
    if not isinstance(message, str) or not (1 <= len(message) <= 512):
        raise MCPErrorSchemaViolation("message 必须为 1..512 字符字符串")
    fail_closed = payload["fail_closed"]
    retryable = payload["retryable"]
    if not isinstance(fail_closed, bool) or not isinstance(retryable, bool):
        raise MCPErrorSchemaViolation("fail_closed 与 retryable 必须为布尔值")

    node_id = payload.get("node_id")
    if node_id is not None and (not isinstance(node_id, str) or not (1 <= len(node_id) <= 128)):
        raise MCPErrorSchemaViolation("node_id 必须为 1..128 字符字符串")

    audit_hash = payload.get("audit_entry_hash")
    if audit_hash is not None and (
        not isinstance(audit_hash, str) or not _SHA256_HEX_RE.match(audit_hash)
    ):
        raise MCPErrorSchemaViolation("audit_entry_hash 必须为 64 位小写十六进制 SHA-256")

    return MCPToolError(
        code=code,
        message=message,
        fail_closed=fail_closed,
        retryable=retryable,
        node_id=node_id,
        audit_entry_hash=audit_hash,
    )


def try_parse_mcp_error(payload: Any) -> MCPToolError | None:
    """若载荷符合错误体结构则返回 MCPToolError，否则返回 None。"""
    if not isinstance(payload, Mapping):
        return None
    try:
        return validate_mcp_error_payload(payload)
    except MCPErrorSchemaViolation:
        return None


# ---- OAuth 2.1 测试令牌签发助手 ----


class OAuthTestTokenFactory:
    """生成用于端到端隔离测试的 OAuth 2.1 JWT Bearer 令牌。

    默认支持运行期动态生成临时 RSA 密钥对（RS256）或使用显式注入的测试对称密钥（HS256），
    不在源码中硬编码任何私钥文本。
    """

    def __init__(
        self,
        *,
        algorithm: str = "HS256",
        hmac_secret: str = "botbod-e2e-oauth-test-secret-001",
        issuer: str = "https://auth.botbod.invalid",
        audience: str = "botbod-mcp-physical",
    ) -> None:
        self.algorithm = algorithm
        self.hmac_secret = hmac_secret
        self.issuer = issuer
        self.audience = audience
        self._rsa_private_key: rsa.RSAPrivateKey | None = None
        if algorithm.startswith("RS"):
            self._rsa_private_key = rsa.generate_private_key(
                public_exponent=65537,
                key_size=2048,
            )

    @property
    def verification_key(self) -> str:
        """返回供隔离中枢注入 BOTBOD_OAUTH_PUBLIC_KEY 环境变量的公钥或对称测试密钥。"""
        if self._rsa_private_key is not None:
            pub_pem = self._rsa_private_key.public_key().public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            return pub_pem.decode("ascii")
        return self.hmac_secret

    @property
    def _signing_key(self) -> Any:
        if self._rsa_private_key is not None:
            return self._rsa_private_key
        return self.hmac_secret

    def mint_token(
        self,
        *,
        scopes: Sequence[str] = ALL_PHYSICAL_SCOPES,
        subject: str = "bot-tester",
        bot_id: str | None = "grok-bot",
        ttl_seconds: int = 3600,
        issued_at: int | None = None,
        extra_claims: Mapping[str, Any] | None = None,
    ) -> str:
        """签发指定 Scope 与有效期的测试 JWT。"""
        now = int(time.time()) if issued_at is None else issued_at
        scope_str = " ".join(scopes)
        claims: dict[str, Any] = {
            "iss": self.issuer,
            "aud": self.audience,
            "sub": subject,
            "iat": now,
            "exp": now + ttl_seconds,
            "jti": uuid.uuid4().hex,
            "scope": scope_str,
            "scopes": list(scopes),
        }
        if bot_id is not None:
            claims["bot_id"] = bot_id
        if extra_claims:
            claims.update(extra_claims)
        return jwt.encode(claims, self._signing_key, algorithm=self.algorithm)

    def mint_readonly_token(
        self, *, subject: str = "bot-readonly", bot_id: str | None = "grok-bot"
    ) -> str:
        """签发仅含 physical:read 的只读作用域令牌。"""
        return self.mint_token(scopes=READONLY_SCOPES, subject=subject, bot_id=bot_id)

    def mint_expired_token(
        self,
        *,
        scopes: Sequence[str] = ALL_PHYSICAL_SCOPES,
        expired_ago_seconds: int = 600,
        bot_id: str | None = "grok-bot",
    ) -> str:
        """签发已过期的测试令牌（用于 401 拒绝测试）。"""
        now = int(time.time())
        return self.mint_token(
            scopes=scopes,
            bot_id=bot_id,
            issued_at=now - expired_ago_seconds - 60,
            ttl_seconds=60,
        )

    def mint_forged_token(
        self,
        *,
        scopes: Sequence[str] = ALL_PHYSICAL_SCOPES,
        bot_id: str | None = "grok-bot",
    ) -> str:
        """签发签名被篡改的伪造 JWT（用于 401 验签拦截测试）。"""
        valid = self.mint_token(scopes=scopes, bot_id=bot_id)
        header_b64, payload_b64, sig_b64 = valid.split(".")
        flipped_char = "A" if not sig_b64.startswith("A") else "B"
        tampered_sig = flipped_char + sig_b64[1:]
        return f"{header_b64}.{payload_b64}.{tampered_sig}"


# ---- MCP-Physical/1.0 Streamable HTTP 客户端 ----


def _build_ssl_context(ca_cert_path: str | Path | None) -> ssl.SSLContext | bool:
    if ca_cert_path is None:
        return True
    return ssl.create_default_context(cafile=str(ca_cert_path))


def _extract_call_result(tool_name: str, result: types.CallToolResult) -> MCPCallOutcome:
    """将官方 CallToolResult 归一化解析为结构化数据与冻结错误模型。"""
    text_parts: list[str] = []
    for block in result.content:
        if isinstance(block, types.TextContent):
            text_parts.append(block.text)
    raw_text = "\n".join(text_parts)

    raw_structured = getattr(result, "structured_content", None)
    if raw_structured is None:
        raw_structured = getattr(result, "structuredContent", None)

    structured: dict[str, Any] | None = None
    if isinstance(raw_structured, dict):
        structured = dict(raw_structured)
    elif raw_text:
        with contextlib.suppress(ValueError):
            parsed = json.loads(raw_text)
            if isinstance(parsed, dict):
                structured = parsed

    is_err_val = getattr(result, "is_error", None)
    if is_err_val is None:
        is_err_val = getattr(result, "isError", False)
    is_err = bool(is_err_val)

    parsed_error = try_parse_mcp_error(structured) if is_err else None
    return MCPCallOutcome(
        tool_name=tool_name,
        is_error=is_err,
        data=structured,
        error=parsed_error,
        raw_text=raw_text,
        raw_result=result,
    )


class MCPPhysicalSession:
    """已初始化的 MCP-Physical/1.0 会话操作封装。"""

    def __init__(self, sdk_session: ClientSession) -> None:
        self.sdk_session = sdk_session
        self.init_result: types.InitializeResult | None = None

    async def initialize(self) -> types.InitializeResult:
        self.init_result = await self.sdk_session.initialize()
        return self.init_result

    async def list_tools(self) -> list[types.Tool]:
        resp = await self.sdk_session.list_tools()
        return list(resp.tools)

    async def call_tool(
        self, name: str, arguments: Mapping[str, Any] | None = None
    ) -> MCPCallOutcome:
        raw_res = await self.sdk_session.call_tool(name, dict(arguments or {}))
        return _extract_call_result(name, raw_res)

    # ---- 六大远端物理工具强类型快捷方法 ----

    async def list_devices(
        self,
        *,
        include_offline: bool | None = None,
        include_guide: bool | None = None,
        extra_args: Mapping[str, Any] | None = None,
    ) -> MCPCallOutcome:
        args: dict[str, Any] = {}
        if include_offline is not None:
            args["include_offline"] = include_offline
        if include_guide is not None:
            args["include_guide"] = include_guide
        if extra_args:
            args.update(extra_args)
        return await self.call_tool("botbod_list_devices", args)

    async def speak(
        self,
        text: str,
        *,
        node_id: str | None = None,
        urgency: str | None = "normal",
        volume_pct: int | None = None,
        voice_id: str | None = None,
        extra_args: Mapping[str, Any] | None = None,
    ) -> MCPCallOutcome:
        args: dict[str, Any] = {"text": text}
        if node_id is not None:
            args["node_id"] = node_id
        if urgency is not None:
            args["urgency"] = urgency
        if volume_pct is not None:
            args["volume_pct"] = volume_pct
        if voice_id is not None:
            args["voice_id"] = voice_id
        if extra_args:
            args.update(extra_args)
        return await self.call_tool("botbod_speak", args)

    async def show_card(
        self,
        title: str,
        body: str,
        *,
        node_id: str | None = None,
        urgency: str | None = "normal",
        ttl_seconds: int | None = None,
        actions: Sequence[Mapping[str, str]] | None = None,
        extra_args: Mapping[str, Any] | None = None,
    ) -> MCPCallOutcome:
        args: dict[str, Any] = {"title": title, "body": body}
        if node_id is not None:
            args["node_id"] = node_id
        if urgency is not None:
            args["urgency"] = urgency
        if ttl_seconds is not None:
            args["ttl_seconds"] = ttl_seconds
        if actions is not None:
            args["actions"] = [dict(a) for a in actions]
        if extra_args:
            args.update(extra_args)
        return await self.call_tool("botbod_show_card", args)

    async def ask_approval(
        self,
        *,
        action: str,
        title: str,
        summary: str,
        risk_level: str = "high",
        timeout_seconds: int | None = None,
        node_id: str | None = None,
        options: Sequence[str] | None = None,
        extra_args: Mapping[str, Any] | None = None,
    ) -> MCPCallOutcome:
        """调用 botbod_ask_approval，严格对齐 action/title/summary/risk_level/timeout_seconds。"""
        args: dict[str, Any] = {
            "action": action,
            "title": title,
            "summary": summary,
            "risk_level": risk_level,
        }
        if timeout_seconds is not None:
            args["timeout_seconds"] = timeout_seconds
        if node_id is not None:
            args["node_id"] = node_id
        if options is not None:
            args["options"] = list(options)
        if extra_args:
            args.update(extra_args)
        return await self.call_tool("botbod_ask_approval", args)

    async def capture_snapshot(
        self,
        node_id: str,
        reason: str,
        *,
        max_width: int | None = None,
        require_fresh_confirm: bool | None = None,
        extra_args: Mapping[str, Any] | None = None,
    ) -> MCPCallOutcome:
        args: dict[str, Any] = {"node_id": node_id, "reason": reason}
        if max_width is not None:
            args["max_width"] = max_width
        if require_fresh_confirm is not None:
            args["require_fresh_confirm"] = require_fresh_confirm
        if extra_args:
            args.update(extra_args)
        return await self.call_tool("botbod_capture_snapshot", args)

    async def read_sensors(
        self,
        node_id: str,
        *,
        sensor_names: Sequence[str] | None = None,
        extra_args: Mapping[str, Any] | None = None,
    ) -> MCPCallOutcome:
        args: dict[str, Any] = {"node_id": node_id}
        if sensor_names is not None:
            args["sensor_names"] = list(sensor_names)
        if extra_args:
            args.update(extra_args)
        return await self.call_tool("botbod_read_sensors", args)


class MCPPhysicalClient:
    """对接远端物理 MCP 服务 /mcp 的黑盒客户端驾驶器。"""

    def __init__(
        self,
        mcp_url: str,
        *,
        bearer_token: str | None = None,
        ca_cert_path: str | Path | None = None,
        timeout: float = 30.0,
        sse_read_timeout: float = 120.0,
        extra_headers: Mapping[str, str] | None = None,
    ) -> None:
        self.mcp_url = self._normalize_url(mcp_url)
        self.bearer_token = bearer_token
        self._verify = _build_ssl_context(ca_cert_path)
        self._timeout = timeout
        self._sse_read_timeout = sse_read_timeout
        self._extra_headers = dict(extra_headers) if extra_headers else {}

    @staticmethod
    def _normalize_url(url: str) -> str:
        stripped = url.rstrip("/")
        if stripped.endswith(MCP_ENDPOINT_PATH):
            return stripped
        return f"{stripped}{MCP_ENDPOINT_PATH}"

    def _build_headers(
        self,
        *,
        bearer_token: str | None = None,
        include_auth: bool = True,
        extra_headers: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        headers = dict(self._extra_headers)
        tok = bearer_token if bearer_token is not None else self.bearer_token
        if include_auth and tok is not None:
            headers["Authorization"] = f"Bearer {tok}"
        if extra_headers:
            headers.update(extra_headers)
        return headers

    @contextlib.asynccontextmanager
    async def session(
        self,
        *,
        bearer_token: str | None = None,
        auto_initialize: bool = True,
        terminate_on_close: bool = True,
    ) -> AsyncIterator[MCPPhysicalSession]:
        """打开官方 SDK Streamable HTTP 会话上下文。"""
        headers = self._build_headers(bearer_token=bearer_token)
        http2_client = httpx2.AsyncClient(
            headers=headers,
            verify=self._verify,
            timeout=httpx2.Timeout(self._timeout, read=self._sse_read_timeout),
            trust_env=False,
        )
        async with http2_client:
            async with streamable_http_client(
                self.mcp_url,
                http_client=http2_client,
                terminate_on_close=terminate_on_close,
            ) as (read_stream, write_stream, *_):
                async with ClientSession(read_stream, write_stream) as sdk_session:
                    wrapped = MCPPhysicalSession(sdk_session)
                    if auto_initialize:
                        await wrapped.initialize()
                    yield wrapped

    async def raw_post_mcp(
        self,
        body: bytes | str | Mapping[str, Any],
        *,
        bearer_token: str | None = None,
        include_auth: bool = True,
        session_id: str | None = None,
        accept: str = "application/json, text/event-stream",
        content_type: str = "application/json",
        extra_headers: Mapping[str, str] | None = None,
    ) -> MCPRawHTTPResponse:
        """发送原始 HTTP POST 到 /mcp，用于测试 401/403/404/400 及损坏 JSON-RPC 报文。"""
        headers = self._build_headers(
            bearer_token=bearer_token,
            include_auth=include_auth,
            extra_headers=extra_headers,
        )
        headers.setdefault("Accept", accept)
        headers.setdefault("Content-Type", content_type)
        if session_id is not None:
            headers["Mcp-Session-Id"] = session_id

        if isinstance(body, Mapping):
            raw_bytes = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
        elif isinstance(body, str):
            raw_bytes = body.encode("utf-8")
        else:
            raw_bytes = body

        async with httpx.AsyncClient(
            verify=self._verify,
            timeout=self._timeout,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            resp = await client.post(self.mcp_url, content=raw_bytes, headers=headers)

        parsed: Any | None = None
        if resp.content:
            with contextlib.suppress(ValueError):
                parsed = json.loads(resp.content.decode("utf-8"))
        return MCPRawHTTPResponse(
            status_code=resp.status_code,
            headers={k.lower(): v for k, v in resp.headers.items()},
            body_bytes=resp.content,
            json_data=parsed,
        )


# ---- 离线自检入口 ----


def _self_check() -> None:
    """无须中枢运行即可校验 JWT 签发、错误体 Schema 模型及工具名常量对齐。"""
    factory = OAuthTestTokenFactory(algorithm="HS256")
    tok_full = factory.mint_token()
    decoded_full = jwt.decode(
        tok_full,
        factory.verification_key,
        algorithms=["HS256"],
        audience=factory.audience,
        issuer=factory.issuer,
    )
    assert set(decoded_full["scopes"]) == set(ALL_PHYSICAL_SCOPES)

    tok_ro = factory.mint_readonly_token()
    decoded_ro = jwt.decode(
        tok_ro,
        factory.verification_key,
        algorithms=["HS256"],
        audience=factory.audience,
        issuer=factory.issuer,
    )
    assert decoded_ro["scopes"] == ["physical:read"]

    tok_exp = factory.mint_expired_token()
    try:
        jwt.decode(
            tok_exp,
            factory.verification_key,
            algorithms=["HS256"],
            audience=factory.audience,
            issuer=factory.issuer,
        )
        raise AssertionError("过期令牌未触发 ExpiredSignatureError")
    except jwt.ExpiredSignatureError:
        pass

    tok_forged = factory.mint_forged_token()
    try:
        jwt.decode(
            tok_forged,
            factory.verification_key,
            algorithms=["HS256"],
            audience=factory.audience,
            issuer=factory.issuer,
        )
        raise AssertionError("篡改签名令牌未触发 InvalidSignatureError")
    except jwt.InvalidSignatureError:
        pass

    # 验证 RS256 运行期动态密钥签发与验签
    rsa_factory = OAuthTestTokenFactory(algorithm="RS256")
    tok_rsa = rsa_factory.mint_token(scopes=["physical:approve"])
    decoded_rsa = jwt.decode(
        tok_rsa,
        rsa_factory.verification_key,
        algorithms=["RS256"],
        audience=rsa_factory.audience,
        issuer=rsa_factory.issuer,
    )
    assert decoded_rsa["scopes"] == ["physical:approve"]

    # 验证 14 项冻结错误码校验器
    assert len(MCP_ERROR_CODES) == 14
    for code in MCP_ERROR_CODES:
        err = validate_mcp_error_payload(
            {
                "code": code,
                "message": f"拒绝: {code}",
                "fail_closed": True,
                "retryable": False,
            }
        )
        assert err.code == code

    try:
        validate_mcp_error_payload(
            {
                "code": "POLICY_DENIED",
                "message": "非法旧错误码",
                "fail_closed": True,
                "retryable": False,
            }
        )
        raise AssertionError("非冻结错误码未被拦截")
    except MCPErrorSchemaViolation:
        pass


if __name__ == "__main__":
    _self_check()
