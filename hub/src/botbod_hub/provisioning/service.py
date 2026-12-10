"""BotBod 自主设备配网与令牌生命周期认证服务（bbsdk_ / bbdt_ / bbrt_）。

提供以下纯自主 HTTP 引导与认证接口（对齐 spec/bbp-lite/v1/provisioning.schema.json）：
1. POST /device_token/mint    — 引导密钥或 bbsdk_ 配网令牌鉴权签发设备访问/刷新令牌对。
2. POST /device_token/refresh — 刷新令牌（bbrt_）原子轮转作废，防重放与冒充。
3. GET  /device/bots          — 使用 bbdt_ 访问令牌枚举已启用个人智能体与默认项。
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from botbod_hub.config import HubConfig
from botbod_hub.registry.models import MODEL_NAME_RE
from botbod_hub.security.redaction import RedactingLogFilter

logger = logging.getLogger(__name__)
if not any(isinstance(flt, RedactingLogFilter) for flt in logger.filters):
    logger.addFilter(RedactingLogFilter())

DEFAULT_TOKEN_TTL_SECONDS = 3600
MAX_TOKEN_TTL_SECONDS = 316224000
MAX_DEVICE_ID_LENGTH = 128
MAX_SDK_TOKEN_LENGTH = 63
MAX_TOKEN_CACHE_ENTRIES = 4096

ACCESS_TOKEN_PREFIX = "bbdt_"
REFRESH_TOKEN_PREFIX = "bbrt_"
SDK_TOKEN_PREFIX = "bbsdk_"

# 将内部细分错误码规范映射至 spec/bbp-lite/v1/provisioning.schema.json 枚举值
_SCHEMA_ERROR_CODE_MAP: dict[str, str] = {
    "INVALID_SDK_TOKEN": "invalid_sdk_token",
    "SDK_TOKEN_REVOKED": "token_revoked",
    "SDK_TOKEN_EXPIRED": "token_expired",
    "DEVICE_ID_MISMATCH": "device_mismatch",
    "MISSING_AUTH": "invalid_sdk_token",
    "BOOTSTRAP_UNSET": "invalid_sdk_token",
    "INVALID_BOOTSTRAP_SECRET": "invalid_sdk_token",
    "ACCESS_TOKEN_MISUSED_FOR_REFRESH": "invalid_refresh_token",
    "INVALID_REFRESH_FORMAT": "invalid_refresh_format",
    "INVALID_REFRESH_TOKEN": "invalid_refresh_token",
    "REFRESH_TOKEN_ROTATED": "refresh_token_rotated",
    "REFRESH_TOKEN_REVOKED": "token_revoked",
    "REFRESH_TOKEN_EXPIRED": "token_expired",
    "MISSING_ACCESS_TOKEN": "invalid_sdk_token",
    "REFRESH_TOKEN_MISUSED": "invalid_refresh_token",
    "BOOTSTRAP_SECRET_MISUSED": "invalid_sdk_token",
    "INVALID_ACCESS_TOKEN": "invalid_sdk_token",
    "TOKEN_REVOKED": "token_revoked",
    "ACCESS_TOKEN_EXPIRED": "token_expired",
    "INVALID_DEVICE_ID": "invalid_request",
}


def _to_schema_error_code(error_code: str) -> str:
    return _SCHEMA_ERROR_CODE_MAP.get(error_code, "invalid_request")


class ProvisioningAuthError(Exception):
    """配网鉴权或令牌校验失败异常，映射为 HTTP 401/403。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 401,
        error_code: str = "UNAUTHORIZED",
    ) -> None:
        self.status_code = status_code
        self.error_code = error_code
        super().__init__(message)


@dataclass(frozen=True)
class TokenPair:
    """设备配网访问与刷新令牌对。"""

    access_token: str
    refresh_token: str
    expires_in: int = DEFAULT_TOKEN_TTL_SECONDS


@dataclass
class _AccessTokenRecord:
    """仅以不可逆 HMAC 摘要索引，绝不在内存缓存明文访问令牌。"""

    token_hmac: str
    device_id: str
    sdk_token_hmac: str | None
    issued_at: float
    expires_at: float
    revoked: bool = False


@dataclass
class _RefreshTokenRecord:
    """仅以不可逆 HMAC 摘要索引，绝不在内存缓存明文刷新令牌。"""

    token_hmac: str
    device_id: str
    sdk_token_hmac: str | None
    issued_at: float
    expires_at: float
    used: bool = False
    revoked: bool = False


@dataclass(frozen=True)
class RuntimeComponents:
    """从 HubCore 或运行容器对象解析出的中枢核心组件句柄。"""

    core: Any | None
    config: HubConfig
    ledger: Any | None
    router: Any | None


def resolve_runtime_components(runtime: Any) -> RuntimeComponents:
    """兼容提取 HubCore 或外层运行容器中的 config、ledger 与 router。"""
    if runtime is None:
        return RuntimeComponents(core=None, config=HubConfig(), ledger=None, router=None)

    core_obj = getattr(runtime, "core", None) or getattr(runtime, "hub_core", None) or runtime
    config = getattr(core_obj, "config", None) or getattr(runtime, "config", None)
    if not isinstance(config, HubConfig):
        config = HubConfig()
    ledger = getattr(core_obj, "ledger", None) or getattr(runtime, "ledger", None)
    router = getattr(core_obj, "router", None) or getattr(runtime, "router", None)
    return RuntimeComponents(core=core_obj, config=config, ledger=ledger, router=router)


def extract_bearer_token(authorization: str | None) -> str | None:
    """从 Authorization 请求头提取 Bearer 凭据，格式不合法返回 None。"""
    if not authorization or not isinstance(authorization, str):
        return None
    parts = authorization.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    candidate = parts[1].strip()
    return candidate if candidate else None


def parse_refresh_bearer_token(raw_bearer: str | None) -> str | None:
    """解析纯自主刷新令牌（严格禁止携带冒号或非 bbrt_ 遗留前缀）。"""
    if not raw_bearer or not isinstance(raw_bearer, str):
        return None
    cleaned = raw_bearer.strip()
    if not cleaned or ":" in cleaned:
        return None
    if not cleaned.startswith(REFRESH_TOKEN_PREFIX):
        return None
    return cleaned


class DeviceTokenRequest(BaseModel):
    """设备访问/刷新令牌铸造请求体模型。"""

    model_config = ConfigDict(extra="allow")

    device_id: str = Field(min_length=1, max_length=MAX_DEVICE_ID_LENGTH)
    sdk_token: str | None = Field(default=None, min_length=1, max_length=MAX_SDK_TOKEN_LENGTH)
    device_name: str | None = Field(default=None, max_length=128)
    model_id: str | None = Field(default=None, max_length=64)
    firmware_version: str | None = Field(default=None, max_length=64)

    @field_validator("device_id")
    @classmethod
    def _validate_non_blank_device_id(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("device_id 不能为空白字符串")
        return value

    @field_validator("sdk_token")
    @classmethod
    def _validate_non_blank_sdk_token(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip():
            raise ValueError("sdk_token 若提供则不能为空白字符串")
        if len(value.encode("utf-8")) > MAX_SDK_TOKEN_LENGTH:
            raise ValueError("sdk_token UTF-8 长度不得超过 63 字节")
        return value


class DeviceRefreshRequest(BaseModel):
    """设备刷新令牌轮转请求体模型（支持 Bearer 头或请求体 refresh_token）。"""

    model_config = ConfigDict(extra="allow")

    device_id: str = Field(min_length=1, max_length=MAX_DEVICE_ID_LENGTH)
    refresh_token: str | None = Field(default=None, min_length=1, max_length=256)
    sdk_token: str | None = Field(default=None, min_length=1, max_length=MAX_SDK_TOKEN_LENGTH)

    @field_validator("device_id")
    @classmethod
    def _validate_non_blank_device_id(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("device_id 不能为空白字符串")
        return value


_PROVISIONING_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS provisioning_tokens (
    token_hmac TEXT PRIMARY KEY,
    token_kind TEXT NOT NULL,
    device_id TEXT NOT NULL,
    sdk_token_hmac TEXT,
    issued_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    used INTEGER NOT NULL DEFAULT 0,
    revoked INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_provisioning_tokens_device_kind
    ON provisioning_tokens(device_id, token_kind);
"""


class ProvisioningTokenService:
    """线程安全的 BotBod 自主设备配网令牌签发、轮转作废与吊销服务。"""

    def __init__(
        self,
        config: HubConfig,
        *,
        ledger: Any | None = None,
        token_ttl_seconds: int = DEFAULT_TOKEN_TTL_SECONDS,
    ) -> None:
        if token_ttl_seconds < 1 or token_ttl_seconds > MAX_TOKEN_TTL_SECONDS:
            raise ValueError(f"token_ttl_seconds 超出范围: {token_ttl_seconds}")
        self._config = config
        self._ledger = ledger
        self._token_ttl_seconds = int(token_ttl_seconds)

        configured_secret = (config.provisioning_hmac_secret or "").strip()
        if configured_secret:
            self._bootstrap_secret_bytes = configured_secret.encode("utf-8")
            self._hmac_key = hashlib.sha256(self._bootstrap_secret_bytes).digest()
            self._has_explicit_bootstrap_secret = True
        else:
            runtime_random = secrets.token_bytes(32)
            self._bootstrap_secret_bytes = runtime_random
            self._hmac_key = runtime_random
            self._has_explicit_bootstrap_secret = False

        self._lock = threading.RLock()
        # 有界 LRU 摘要缓存：键与记录体均只保存不可逆 HMAC-SHA256，严禁明文留存内存
        self._access_tokens: OrderedDict[str, _AccessTokenRecord] = OrderedDict()
        self._refresh_tokens: OrderedDict[str, _RefreshTokenRecord] = OrderedDict()
        self._sdk_tokens: OrderedDict[str, tuple[str, float, bool]] = OrderedDict()

        raw_db_path = getattr(config, "db_path", None)
        self._db_is_memory = str(raw_db_path) == ":memory:" if raw_db_path is not None else False
        self._db_path: Path | None = (
            None if (raw_db_path is None or self._db_is_memory) else Path(raw_db_path)
        )
        self._memory_conn: sqlite3.Connection | None = None
        self._init_sqlite()

    @staticmethod
    def _cache_put(cache: OrderedDict[str, Any], key: str, value: Any) -> None:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > MAX_TOKEN_CACHE_ENTRIES:
            cache.popitem(last=False)

    def _open_connection(self, *, set_wal: bool = False) -> sqlite3.Connection:
        if self._db_is_memory:
            if self._memory_conn is None:
                conn = sqlite3.connect(
                    ":memory:",
                    timeout=5.0,
                    isolation_level=None,
                    check_same_thread=False,
                )
                conn.row_factory = sqlite3.Row
                self._memory_conn = conn
            return self._memory_conn
        assert self._db_path is not None
        conn = sqlite3.connect(
            str(self._db_path),
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000;")
        if set_wal:
            conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _close_connection(self, conn: sqlite3.Connection) -> None:
        if not self._db_is_memory:
            conn.close()

    def _init_sqlite(self) -> None:
        if self._db_path is None and not self._db_is_memory:
            return
        with self._lock:
            if self._db_path is not None:
                self._db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = self._open_connection(set_wal=True)
            try:
                conn.executescript(_PROVISIONING_SCHEMA_SQL)
            finally:
                self._close_connection(conn)

    def _hash_token(self, token: str) -> str:
        """计算令牌不可逆 HMAC-SHA256 摘要，数据库仅落盘摘要，严禁存明文。"""
        return hmac.new(self._hmac_key, token.encode("utf-8"), hashlib.sha256).hexdigest()

    def _persist_token_rows(
        self,
        rows: Sequence[tuple[str, str, str, str | None, float, float, int, int]],
        *,
        mark_used_hmac: str | None = None,
    ) -> None:
        if self._db_path is None and not self._db_is_memory:
            return
        conn = self._open_connection()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            if mark_used_hmac is not None:
                conn.execute(
                    "UPDATE provisioning_tokens SET used = 1 WHERE token_hmac = ?",
                    (mark_used_hmac,),
                )
            conn.executemany(
                """
                INSERT OR REPLACE INTO provisioning_tokens (
                    token_hmac,
                    token_kind,
                    device_id,
                    sdk_token_hmac,
                    issued_at,
                    expires_at,
                    used,
                    revoked
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            self._close_connection(conn)

    def _load_token_row(self, token: str) -> sqlite3.Row | None:
        if self._db_path is None and not self._db_is_memory:
            return None
        expected_hmac = self._hash_token(token)
        conn = self._open_connection()
        try:
            row = conn.execute(
                """
                SELECT
                    token_hmac,
                    token_kind,
                    device_id,
                    sdk_token_hmac,
                    issued_at,
                    expires_at,
                    used,
                    revoked
                FROM provisioning_tokens
                WHERE token_hmac = ?
                """,
                (expected_hmac,),
            ).fetchone()
        finally:
            self._close_connection(conn)
        if row is None:
            return None
        if not hmac.compare_digest(str(row["token_hmac"]), expected_hmac):
            return None
        return row

    @property
    def token_ttl_seconds(self) -> int:
        return self._token_ttl_seconds

    def _hash_sdk_token(self, sdk_token: str | None) -> str | None:
        if sdk_token is None:
            return None
        return hmac.new(self._hmac_key, sdk_token.encode("utf-8"), hashlib.sha256).hexdigest()

    def _sign_token_body(self, prefix: str, device_id: str) -> str:
        nonce_part = secrets.token_urlsafe(24)
        msg = f"{prefix}:{nonce_part}:{device_id}".encode()
        sig = hmac.new(self._hmac_key, msg, hashlib.sha256).hexdigest()[:20]
        return f"{prefix}{nonce_part}.{sig}"

    def issue_sdk_token(
        self,
        device_id: str,
        *,
        ttl_seconds: int = 86400 * 365,
    ) -> str:
        """签发与特定 device_id 绑定的设备配网令牌（bbsdk_，<=63 字节，仅落盘 HMAC 摘要）。"""
        clean_device_id = device_id.strip()
        if not clean_device_id:
            raise ProvisioningAuthError("device_id 不能为空", error_code="INVALID_DEVICE_ID")
        now = time.time()
        expires_at = now + max(300, int(ttl_seconds))
        sdk_token = f"{SDK_TOKEN_PREFIX}{secrets.token_urlsafe(24)}"
        token_hmac = self._hash_token(sdk_token)
        with self._lock:
            self._cache_put(self._sdk_tokens, token_hmac, (clean_device_id, expires_at, False))
            self._persist_token_rows(
                [
                    (
                        token_hmac,
                        "sdk",
                        clean_device_id,
                        token_hmac,
                        now,
                        expires_at,
                        0,
                        0,
                    )
                ]
            )
        return sdk_token

    def verify_sdk_token(
        self,
        sdk_token: str | None,
        *,
        device_id: str | None = None,
    ) -> str:
        """核验设备配网令牌（bbsdk_）有效性并强制校对绑定设备标识。"""
        candidate = (sdk_token or "").strip()
        if not candidate or not candidate.startswith(SDK_TOKEN_PREFIX):
            raise ProvisioningAuthError("设备配网令牌格式非法", error_code="INVALID_SDK_TOKEN")
        now = time.time()
        tok_hmac = self._hash_token(candidate)
        with self._lock:
            bound_device_id: str | None = None
            expires_at = 0.0
            revoked = False
            # 启用持久化 SQLite 时优先读取磁盘单一事实源，保证多进程共享库吊销即时一致
            if self._db_path is not None:
                row = self._load_token_row(candidate)
                if row is not None and str(row["token_kind"]) == "sdk":
                    bound_device_id = str(row["device_id"])
                    expires_at = float(row["expires_at"])
                    revoked = bool(row["revoked"])
                    self._cache_put(
                        self._sdk_tokens,
                        tok_hmac,
                        (bound_device_id, expires_at, revoked),
                    )
            else:
                mem = self._sdk_tokens.get(tok_hmac)
                if mem is not None:
                    bound_device_id, expires_at, revoked = mem
                else:
                    row = self._load_token_row(candidate)
                    if row is not None and str(row["token_kind"]) == "sdk":
                        bound_device_id = str(row["device_id"])
                        expires_at = float(row["expires_at"])
                        revoked = bool(row["revoked"])
                        self._cache_put(
                            self._sdk_tokens, tok_hmac, (bound_device_id, expires_at, revoked)
                        )
            if not bound_device_id:
                raise ProvisioningAuthError("设备配网令牌无效", error_code="INVALID_SDK_TOKEN")
            if revoked:
                raise ProvisioningAuthError("设备配网令牌已被吊销", error_code="SDK_TOKEN_REVOKED")
            if now >= expires_at:
                raise ProvisioningAuthError("设备配网令牌已过期", error_code="SDK_TOKEN_EXPIRED")
            if device_id is not None and device_id.strip():
                if not hmac.compare_digest(bound_device_id, device_id.strip()):
                    raise ProvisioningAuthError(
                        "设备配网令牌与声明的 device_id 不匹配",
                        error_code="DEVICE_ID_MISMATCH",
                    )
            return bound_device_id

    def _revoke_device_session_tokens_locked(self, device_id: str) -> int:
        """在检测到刷新令牌重放攻击时，吊销该设备名下全部活跃访问/刷新令牌家族。"""
        clean_id = device_id.strip()
        if not clean_id:
            return 0
        revoked_count = 0
        for rec in list(self._access_tokens.values()):
            if rec.device_id == clean_id and not rec.revoked:
                rec.revoked = True
                revoked_count += 1
        for rec in list(self._refresh_tokens.values()):
            if rec.device_id == clean_id and not rec.revoked:
                rec.revoked = True
                revoked_count += 1
        if self._db_path is not None or self._db_is_memory:
            conn = self._open_connection()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                cur = conn.execute(
                    "UPDATE provisioning_tokens SET revoked = 1 "
                    "WHERE device_id = ? AND token_kind IN ('access', 'refresh')",
                    (clean_id,),
                )
                revoked_count = max(revoked_count, cur.rowcount or 0)
                conn.execute("COMMIT;")
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                self._close_connection(conn)
        return revoked_count

    def revoke_device_tokens(self, device_id: str) -> int:
        """吊销指定设备关联的全部配网、访问与刷新令牌。"""
        clean_id = device_id.strip()
        if not clean_id:
            return 0
        revoked_count = 0
        with self._lock:
            for rec in list(self._access_tokens.values()):
                if rec.device_id == clean_id and not rec.revoked:
                    rec.revoked = True
                    revoked_count += 1
            for rec in list(self._refresh_tokens.values()):
                if rec.device_id == clean_id and not rec.revoked:
                    rec.revoked = True
                    revoked_count += 1
            for tok_h, (did, exp, is_rev) in list(self._sdk_tokens.items()):
                if did == clean_id and not is_rev:
                    self._sdk_tokens[tok_h] = (did, exp, True)
                    revoked_count += 1
            if self._db_path is not None or self._db_is_memory:
                conn = self._open_connection()
                try:
                    conn.execute("BEGIN IMMEDIATE;")
                    cur = conn.execute(
                        "UPDATE provisioning_tokens SET revoked = 1 WHERE device_id = ?",
                        (clean_id,),
                    )
                    revoked_count = max(revoked_count, cur.rowcount or 0)
                    conn.execute("COMMIT;")
                except Exception:
                    try:
                        conn.execute("ROLLBACK;")
                    except sqlite3.Error:
                        pass
                    raise
                finally:
                    self._close_connection(conn)
        return revoked_count

    def verify_bootstrap_secret(self, bearer_secret: str | None) -> None:
        """常量时间校验 POST /device_token/mint 的引导 Bearer 密钥。"""
        if not bearer_secret:
            raise ProvisioningAuthError("缺少引导认证凭据", error_code="MISSING_AUTH")
        if not self._has_explicit_bootstrap_secret:
            raise ProvisioningAuthError("中枢未配置引导认证密钥", error_code="BOOTSTRAP_UNSET")
        candidate_bytes = bearer_secret.encode("utf-8")
        if not hmac.compare_digest(candidate_bytes, self._bootstrap_secret_bytes):
            raise ProvisioningAuthError("引导认证密钥无效", error_code="INVALID_BOOTSTRAP_SECRET")

    def mint_tokens(self, device_id: str, *, sdk_token: str | None = None) -> TokenPair:
        """为指定设备铸造全新的访问令牌与刷新令牌对。"""
        now = time.time()
        expires_at = now + self._token_ttl_seconds
        refresh_expires_at = expires_at + self._token_ttl_seconds
        sdk_digest = self._hash_sdk_token(sdk_token)

        access_tok = self._sign_token_body(ACCESS_TOKEN_PREFIX, device_id)
        refresh_tok = self._sign_token_body(REFRESH_TOKEN_PREFIX, device_id)
        access_hmac = self._hash_token(access_tok)
        refresh_hmac = self._hash_token(refresh_tok)

        with self._lock:
            self._cache_put(
                self._access_tokens,
                access_hmac,
                _AccessTokenRecord(
                    token_hmac=access_hmac,
                    device_id=device_id,
                    sdk_token_hmac=sdk_digest,
                    issued_at=now,
                    expires_at=expires_at,
                ),
            )
            self._cache_put(
                self._refresh_tokens,
                refresh_hmac,
                _RefreshTokenRecord(
                    token_hmac=refresh_hmac,
                    device_id=device_id,
                    sdk_token_hmac=sdk_digest,
                    issued_at=now,
                    expires_at=refresh_expires_at,
                ),
            )
            self._persist_token_rows(
                [
                    (
                        access_hmac,
                        "access",
                        device_id,
                        sdk_digest,
                        now,
                        expires_at,
                        0,
                        0,
                    ),
                    (
                        refresh_hmac,
                        "refresh",
                        device_id,
                        sdk_digest,
                        now,
                        refresh_expires_at,
                        0,
                        0,
                    ),
                ]
            )

        return TokenPair(
            access_token=access_tok,
            refresh_token=refresh_tok,
            expires_in=self._token_ttl_seconds,
        )

    def refresh_tokens(
        self,
        raw_refresh_bearer: str | None,
        *,
        device_id: str,
        sdk_token: str | None = None,
    ) -> TokenPair:
        """校验刷新令牌并原子执行旧令牌作废与新令牌对签发（检测重放自动吊销令牌家族）。"""
        raw_clean = (raw_refresh_bearer or "").strip()
        raw_hmac = self._hash_token(raw_clean) if raw_clean else ""
        if raw_clean and (
            raw_hmac in self._access_tokens or raw_clean.startswith(ACCESS_TOKEN_PREFIX)
        ):
            raise ProvisioningAuthError(
                "禁止使用 access_token 冒充 refresh_token",
                error_code="ACCESS_TOKEN_MISUSED_FOR_REFRESH",
            )

        candidate = parse_refresh_bearer_token(raw_clean)
        if not candidate:
            raise ProvisioningAuthError(
                "刷新令牌格式非法，必须使用纯自主 bbrt_ 刷新令牌",
                error_code="INVALID_REFRESH_FORMAT",
            )

        now = time.time()
        cand_hmac = self._hash_token(candidate)
        with self._lock:
            if self._db_path is not None or self._db_is_memory:
                conn = self._open_connection()
                try:
                    conn.execute("BEGIN IMMEDIATE;")
                    row = conn.execute(
                        """
                        SELECT
                            token_hmac,
                            token_kind,
                            device_id,
                            sdk_token_hmac,
                            issued_at,
                            expires_at,
                            used,
                            revoked
                        FROM provisioning_tokens
                        WHERE token_hmac = ?
                        """,
                        (cand_hmac,),
                    ).fetchone()
                    if row is None or not hmac.compare_digest(str(row["token_hmac"]), cand_hmac):
                        conn.execute("ROLLBACK;")
                        raise ProvisioningAuthError(
                            "刷新令牌无效", error_code="INVALID_REFRESH_TOKEN"
                        )
                    kind = str(row["token_kind"])
                    if kind == "access":
                        conn.execute("ROLLBACK;")
                        raise ProvisioningAuthError(
                            "禁止使用 access_token 冒充 refresh_token",
                            error_code="ACCESS_TOKEN_MISUSED_FOR_REFRESH",
                        )
                    if kind != "refresh":
                        conn.execute("ROLLBACK;")
                        raise ProvisioningAuthError(
                            "刷新令牌无效", error_code="INVALID_REFRESH_TOKEN"
                        )

                    row_device_id = str(row["device_id"])
                    row_used = bool(row["used"])
                    row_revoked = bool(row["revoked"])
                    row_expires = float(row["expires_at"])
                    row_sdk_hmac = row["sdk_token_hmac"]

                    if row_used:
                        # 原子重放检测：同事务内吊销该设备全部活跃访问与刷新令牌家族
                        conn.execute(
                            "UPDATE provisioning_tokens SET revoked = 1 "
                            "WHERE device_id = ? AND token_kind IN ('access', 'refresh')",
                            (row_device_id,),
                        )
                        conn.execute("COMMIT;")
                        for a_rec in list(self._access_tokens.values()):
                            if a_rec.device_id == row_device_id:
                                a_rec.revoked = True
                        for r_rec in list(self._refresh_tokens.values()):
                            if r_rec.device_id == row_device_id:
                                r_rec.revoked = True
                        logger.warning(
                            "检测到设备 %s 已轮转刷新令牌重放，已吊销其全部活跃令牌家族",
                            row_device_id,
                        )
                        raise ProvisioningAuthError(
                            "检测到刷新令牌重放，已吊销该设备当前会话令牌家族",
                            error_code="REFRESH_TOKEN_ROTATED",
                        )
                    if row_revoked:
                        conn.execute("ROLLBACK;")
                        raise ProvisioningAuthError(
                            "刷新令牌已被吊销", error_code="REFRESH_TOKEN_REVOKED"
                        )
                    if now >= row_expires:
                        conn.execute("ROLLBACK;")
                        raise ProvisioningAuthError(
                            "刷新令牌已过期", error_code="REFRESH_TOKEN_EXPIRED"
                        )
                    if not hmac.compare_digest(row_device_id, device_id):
                        conn.execute("ROLLBACK;")
                        raise ProvisioningAuthError(
                            "刷新令牌与请求 device_id 不匹配",
                            error_code="DEVICE_ID_MISMATCH",
                        )

                    cur = conn.execute(
                        "UPDATE provisioning_tokens SET used = 1 "
                        "WHERE token_hmac = ? AND used = 0 AND revoked = 0",
                        (cand_hmac,),
                    )
                    if (cur.rowcount or 0) != 1:
                        conn.execute(
                            "UPDATE provisioning_tokens SET revoked = 1 "
                            "WHERE device_id = ? AND token_kind IN ('access', 'refresh')",
                            (row_device_id,),
                        )
                        conn.execute("COMMIT;")
                        raise ProvisioningAuthError(
                            "检测到刷新令牌并发重放，已吊销该设备当前会话令牌家族",
                            error_code="REFRESH_TOKEN_ROTATED",
                        )

                    new_sdk_digest = (
                        self._hash_sdk_token(sdk_token) if sdk_token is not None else row_sdk_hmac
                    )
                    expires_at = now + self._token_ttl_seconds
                    refresh_expires_at = expires_at + self._token_ttl_seconds
                    new_access = self._sign_token_body(ACCESS_TOKEN_PREFIX, device_id)
                    new_refresh = self._sign_token_body(REFRESH_TOKEN_PREFIX, device_id)
                    new_access_hmac = self._hash_token(new_access)
                    new_refresh_hmac = self._hash_token(new_refresh)

                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO provisioning_tokens (
                            token_hmac,
                            token_kind,
                            device_id,
                            sdk_token_hmac,
                            issued_at,
                            expires_at,
                            used,
                            revoked
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                new_access_hmac,
                                "access",
                                device_id,
                                new_sdk_digest,
                                now,
                                expires_at,
                                0,
                                0,
                            ),
                            (
                                new_refresh_hmac,
                                "refresh",
                                device_id,
                                new_sdk_digest,
                                now,
                                refresh_expires_at,
                                0,
                                0,
                            ),
                        ],
                    )
                    conn.execute("COMMIT;")
                except ProvisioningAuthError:
                    raise
                except Exception:
                    try:
                        conn.execute("ROLLBACK;")
                    except sqlite3.Error:
                        pass
                    raise
                finally:
                    self._close_connection(conn)

                old_mem = self._refresh_tokens.get(cand_hmac)
                if old_mem is not None:
                    old_mem.used = True
                self._cache_put(
                    self._access_tokens,
                    new_access_hmac,
                    _AccessTokenRecord(
                        token_hmac=new_access_hmac,
                        device_id=device_id,
                        sdk_token_hmac=new_sdk_digest,
                        issued_at=now,
                        expires_at=expires_at,
                    ),
                )
                self._cache_put(
                    self._refresh_tokens,
                    new_refresh_hmac,
                    _RefreshTokenRecord(
                        token_hmac=new_refresh_hmac,
                        device_id=device_id,
                        sdk_token_hmac=new_sdk_digest,
                        issued_at=now,
                        expires_at=refresh_expires_at,
                    ),
                )
                return TokenPair(
                    access_token=new_access,
                    refresh_token=new_refresh,
                    expires_in=self._token_ttl_seconds,
                )

            rec = self._refresh_tokens.get(cand_hmac)
            if rec is None or not hmac.compare_digest(rec.token_hmac, cand_hmac):
                raise ProvisioningAuthError("刷新令牌无效", error_code="INVALID_REFRESH_TOKEN")
            if rec.used:
                self._revoke_device_session_tokens_locked(rec.device_id)
                logger.warning(
                    "检测到设备 %s 的已轮转刷新令牌重放，已吊销其全部活跃访问与刷新令牌家族",
                    rec.device_id,
                )
                raise ProvisioningAuthError(
                    "检测到刷新令牌重放，已吊销该设备当前会话令牌家族",
                    error_code="REFRESH_TOKEN_ROTATED",
                )
            if rec.revoked:
                raise ProvisioningAuthError("刷新令牌已被吊销", error_code="REFRESH_TOKEN_REVOKED")
            if now >= rec.expires_at:
                raise ProvisioningAuthError("刷新令牌已过期", error_code="REFRESH_TOKEN_EXPIRED")
            if not hmac.compare_digest(rec.device_id, device_id):
                raise ProvisioningAuthError(
                    "刷新令牌与请求 device_id 不匹配",
                    error_code="DEVICE_ID_MISMATCH",
                )

            rec.used = True
            new_sdk_digest = (
                self._hash_sdk_token(sdk_token) if sdk_token is not None else rec.sdk_token_hmac
            )
            expires_at = now + self._token_ttl_seconds
            refresh_expires_at = expires_at + self._token_ttl_seconds
            new_access = self._sign_token_body(ACCESS_TOKEN_PREFIX, device_id)
            new_refresh = self._sign_token_body(REFRESH_TOKEN_PREFIX, device_id)
            new_access_hmac = self._hash_token(new_access)
            new_refresh_hmac = self._hash_token(new_refresh)

            self._cache_put(
                self._access_tokens,
                new_access_hmac,
                _AccessTokenRecord(
                    token_hmac=new_access_hmac,
                    device_id=device_id,
                    sdk_token_hmac=new_sdk_digest,
                    issued_at=now,
                    expires_at=expires_at,
                ),
            )
            self._cache_put(
                self._refresh_tokens,
                new_refresh_hmac,
                _RefreshTokenRecord(
                    token_hmac=new_refresh_hmac,
                    device_id=device_id,
                    sdk_token_hmac=new_sdk_digest,
                    issued_at=now,
                    expires_at=refresh_expires_at,
                ),
            )

        return TokenPair(
            access_token=new_access,
            refresh_token=new_refresh,
            expires_in=self._token_ttl_seconds,
        )

    def verify_access_token(self, access_token: str | None) -> str:
        """校验访问令牌有效性并归属返回绑定的 device_id。"""
        if not access_token:
            raise ProvisioningAuthError("缺少访问令牌", error_code="MISSING_ACCESS_TOKEN")
        now = time.time()
        tok_hmac = self._hash_token(access_token)
        with self._lock:
            if tok_hmac in self._refresh_tokens or access_token.startswith(REFRESH_TOKEN_PREFIX):
                raise ProvisioningAuthError(
                    "禁止使用 refresh_token 访问受保护资源",
                    error_code="REFRESH_TOKEN_MISUSED",
                )
            if self._has_explicit_bootstrap_secret and hmac.compare_digest(
                access_token.encode("utf-8"), self._bootstrap_secret_bytes
            ):
                raise ProvisioningAuthError(
                    "禁止直接使用引导密钥访问设备资源",
                    error_code="BOOTSTRAP_SECRET_MISUSED",
                )

            rec: _AccessTokenRecord | None = None
            if self._db_path is not None:
                row = self._load_token_row(access_token)
                if row is not None:
                    kind = str(row["token_kind"])
                    if kind == "refresh":
                        raise ProvisioningAuthError(
                            "禁止使用 refresh_token 访问受保护资源",
                            error_code="REFRESH_TOKEN_MISUSED",
                        )
                    if kind == "access":
                        rec = _AccessTokenRecord(
                            token_hmac=tok_hmac,
                            device_id=str(row["device_id"]),
                            sdk_token_hmac=row["sdk_token_hmac"],
                            issued_at=float(row["issued_at"]),
                            expires_at=float(row["expires_at"]),
                            revoked=bool(row["revoked"]),
                        )
                        self._cache_put(self._access_tokens, tok_hmac, rec)
            else:
                rec = self._access_tokens.get(tok_hmac)
                if rec is None:
                    row = self._load_token_row(access_token)
                    if row is not None:
                        kind = str(row["token_kind"])
                        if kind == "refresh":
                            raise ProvisioningAuthError(
                                "禁止使用 refresh_token 访问受保护资源",
                                error_code="REFRESH_TOKEN_MISUSED",
                            )
                        if kind == "access":
                            rec = _AccessTokenRecord(
                                token_hmac=tok_hmac,
                                device_id=str(row["device_id"]),
                                sdk_token_hmac=row["sdk_token_hmac"],
                                issued_at=float(row["issued_at"]),
                                expires_at=float(row["expires_at"]),
                                revoked=bool(row["revoked"]),
                            )
                            self._cache_put(self._access_tokens, tok_hmac, rec)

            if rec is None or not hmac.compare_digest(rec.token_hmac, tok_hmac):
                raise ProvisioningAuthError("访问令牌无效", error_code="INVALID_ACCESS_TOKEN")
            if rec.revoked:
                raise ProvisioningAuthError("访问令牌已被吊销", error_code="TOKEN_REVOKED")
            if now >= rec.expires_at:
                raise ProvisioningAuthError("访问令牌已过期", error_code="ACCESS_TOKEN_EXPIRED")
            return rec.device_id

    def revoke_token(self, token: str | None) -> bool:
        """原子吊销指定访问或刷新令牌并同步落盘（仅按 HMAC 更新）。"""
        if not token:
            return False
        tok_hmac = self._hash_token(token)
        with self._lock:
            found = False
            acc = self._access_tokens.get(tok_hmac)
            if acc is not None:
                acc.revoked = True
                found = True
            ref = self._refresh_tokens.get(tok_hmac)
            if ref is not None:
                ref.revoked = True
                found = True
            sdk_ent = self._sdk_tokens.get(tok_hmac)
            if sdk_ent is not None:
                self._sdk_tokens[tok_hmac] = (sdk_ent[0], sdk_ent[1], True)
                found = True

            if self._db_path is not None or self._db_is_memory:
                conn = self._open_connection()
                try:
                    conn.execute("BEGIN IMMEDIATE;")
                    cur = conn.execute(
                        "UPDATE provisioning_tokens SET revoked = 1 WHERE token_hmac = ?",
                        (tok_hmac,),
                    )
                    if cur.rowcount > 0:
                        found = True
                    conn.execute("COMMIT;")
                except Exception:
                    try:
                        conn.execute("ROLLBACK;")
                    except sqlite3.Error:
                        pass
                    raise
                finally:
                    self._close_connection(conn)
            return found


_RUNTIME_TOKEN_SERVICES: WeakKeyDictionary[Any, ProvisioningTokenService] = WeakKeyDictionary()
_SERVICE_REGISTRY_LOCK = threading.Lock()


def get_or_create_token_service(
    runtime: Any,
    *,
    token_service: ProvisioningTokenService | None = None,
) -> ProvisioningTokenService:
    """为同一运行时共享同一个 ProvisioningTokenService 实例。"""
    components = resolve_runtime_components(runtime)
    key_obj = components.core if components.core is not None else runtime

    if token_service is not None:
        if key_obj is not None:
            with _SERVICE_REGISTRY_LOCK:
                _RUNTIME_TOKEN_SERVICES[key_obj] = token_service
        return token_service

    for holder in (runtime, components.core):
        existing = getattr(holder, "token_service", None) or getattr(
            holder, "provisioning_token_service", None
        )
        if isinstance(existing, ProvisioningTokenService):
            return existing

    if key_obj is not None:
        with _SERVICE_REGISTRY_LOCK:
            cached = _RUNTIME_TOKEN_SERVICES.get(key_obj)
            if cached is None:
                cached = ProvisioningTokenService(components.config, ledger=components.ledger)
                _RUNTIME_TOKEN_SERVICES[key_obj] = cached
            return cached

    return ProvisioningTokenService(components.config, ledger=components.ledger)


def _collect_enabled_bots(components: RuntimeComponents) -> list[dict[str, Any]]:
    """收集已加载或配置的个人智能体列表，并确保有且仅有 1 项 default=True。"""
    items: list[dict[str, Any]] = []
    router = components.router
    if router is not None and hasattr(router, "list_bots"):
        try:
            bot_list_res = router.list_bots()
            bots = getattr(bot_list_res, "bots", None) or []
            active_id = getattr(bot_list_res, "active_bot_id", None)
            default_id = getattr(bot_list_res, "default_bot_id", None)
            for bot in bots:
                bid = str(getattr(bot, "bot_id", "")).strip()
                if not bid:
                    continue
                bname = str(getattr(bot, "display_name", "") or bid).strip() or bid
                is_def = bool(getattr(bot, "active", False))
                if active_id is None and default_id is not None:
                    is_def = bid == str(default_id)
                caps = getattr(bot, "capabilities", None)
                rt_voice = bool(getattr(caps, "realtime_voice", False)) if caps else False
                items.append(
                    {
                        "id": bid,
                        "display_name": bname,
                        "enabled": True,
                        "healthy": bool(getattr(bot, "healthy", True)),
                        "realtime_voice": rt_voice,
                        "default": is_def,
                    }
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("从 BotRouter 读取智能体列表失败，将启用配置回退: %s", exc)

    if not items:
        bots_sec = components.config.extra_sections.get("bots")
        enabled: list[str] = []
        default_bot: str | None = None
        if isinstance(bots_sec, Mapping):
            raw_enabled = bots_sec.get("enabled_bots")
            if isinstance(raw_enabled, Sequence) and not isinstance(raw_enabled, (str, bytes)):
                enabled = [str(item).strip() for item in raw_enabled if str(item).strip()]
            raw_def = bots_sec.get("default_bot_id")
            if isinstance(raw_def, str) and raw_def.strip():
                default_bot = raw_def.strip()
        if not enabled and default_bot:
            enabled = [default_bot]
        if not enabled:
            enabled = ["grok-bot"]
        if default_bot is None or default_bot not in enabled:
            default_bot = enabled[0]
        for bid in enabled:
            items.append(
                {
                    "id": bid,
                    "display_name": "Grok Bot" if bid == "grok-bot" else bid,
                    "enabled": True,
                    "healthy": True,
                    "realtime_voice": bid == "coze",
                    "default": bid == default_bot,
                }
            )

    default_indices = [idx for idx, item in enumerate(items) if item["default"]]
    chosen_default_idx = default_indices[0] if default_indices else 0
    for idx, item in enumerate(items):
        item["default"] = idx == chosen_default_idx
    return items


async def _append_audit_safe(
    ledger: Any | None,
    *,
    command: str,
    params: dict[str, Any],
    final: str,
    reason: str,
) -> None:
    """安全写入审计账本，确保参数与原因零明文令牌泄露。"""
    if ledger is None:
        return
    try:
        if hasattr(ledger, "aappend"):
            await ledger.aappend(
                command=command,
                params=params,
                layer1="allow" if final == "allow" else "deny",
                layer2="allow" if final == "allow" else "deny",
                final=final,
                reason=reason,
            )
        elif hasattr(ledger, "append"):
            ledger.append(
                command=command,
                params=params,
                layer1="allow" if final == "allow" else "deny",
                layer2="allow" if final == "allow" else "deny",
                final=final,
                reason=reason,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("记录配网审计账本失败: %s", exc)


_DEVICE_ID_SCHEMA_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def create_provisioning_router(
    runtime: Any,
    *,
    token_service: ProvisioningTokenService | None = None,
) -> APIRouter:
    """构建并暴露 BotBod 纯自主设备配网与令牌轮换 HTTP 路由器。"""
    components = resolve_runtime_components(runtime)
    service = get_or_create_token_service(runtime, token_service=token_service)
    router = APIRouter(tags=["botbod_provisioning"])

    @router.post("/device_token/mint")
    async def mint_device_token(request: Request, body: DeviceTokenRequest) -> JSONResponse:
        if not _DEVICE_ID_SCHEMA_RE.fullmatch(body.device_id):
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_request",
                    "code": "INVALID_DEVICE_ID",
                    "detail": "device_id 仅允许 1..128 位字母、数字及 . _ : - 字符",
                },
            )
        bearer = extract_bearer_token(request.headers.get("authorization"))
        effective_sdk_token = body.sdk_token
        try:
            if bearer and bearer.startswith(SDK_TOKEN_PREFIX):
                service.verify_sdk_token(bearer, device_id=body.device_id)
                if effective_sdk_token is None:
                    effective_sdk_token = bearer
            else:
                service.verify_bootstrap_secret(bearer)
        except ProvisioningAuthError as exc:
            await _append_audit_safe(
                components.ledger,
                command="botbod.provisioning.mint",
                params={"device_id": body.device_id, "error_code": exc.error_code},
                final="deny",
                reason=f"设备配网签发鉴权失败: {exc.error_code}",
            )
            return JSONResponse(
                status_code=exc.status_code,
                content={
                    "error": _to_schema_error_code(exc.error_code),
                    "code": exc.error_code,
                    "detail": str(exc),
                },
            )

        pair = service.mint_tokens(body.device_id, sdk_token=effective_sdk_token)
        await _append_audit_safe(
            components.ledger,
            command="botbod.provisioning.mint",
            params={
                "device_id": body.device_id,
                "has_sdk_token": effective_sdk_token is not None,
                "expires_in": pair.expires_in,
            },
            final="allow",
            reason="设备配网令牌对签发成功",
        )
        return JSONResponse(
            status_code=200,
            content={
                "access_token": pair.access_token,
                "refresh_token": pair.refresh_token,
                "expires_in": pair.expires_in,
                "token_type": "Bearer",
                "device_id": body.device_id,
                "ws_path": "/ws/bbp-lite/v1",
            },
        )

    @router.post("/device_token/refresh")
    async def refresh_device_token(request: Request, body: DeviceRefreshRequest) -> JSONResponse:
        if not _DEVICE_ID_SCHEMA_RE.fullmatch(body.device_id):
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_request",
                    "code": "INVALID_DEVICE_ID",
                    "detail": "device_id 仅允许 1..128 位字母、数字及 . _ : - 字符",
                },
            )
        bearer = extract_bearer_token(request.headers.get("authorization")) or body.refresh_token
        try:
            pair = service.refresh_tokens(
                bearer,
                device_id=body.device_id,
                sdk_token=body.sdk_token,
            )
        except ProvisioningAuthError as exc:
            await _append_audit_safe(
                components.ledger,
                command="botbod.provisioning.refresh",
                params={"device_id": body.device_id, "error_code": exc.error_code},
                final="deny",
                reason=f"设备刷新令牌轮转被拒绝: {exc.error_code}",
            )
            return JSONResponse(
                status_code=exc.status_code,
                content={
                    "error": _to_schema_error_code(exc.error_code),
                    "code": exc.error_code,
                    "detail": str(exc),
                },
            )

        await _append_audit_safe(
            components.ledger,
            command="botbod.provisioning.refresh",
            params={
                "device_id": body.device_id,
                "has_sdk_token": body.sdk_token is not None,
                "expires_in": pair.expires_in,
            },
            final="allow",
            reason="设备令牌刷新轮转成功并作废旧刷新令牌",
        )
        return JSONResponse(
            status_code=200,
            content={
                "access_token": pair.access_token,
                "refresh_token": pair.refresh_token,
                "expires_in": pair.expires_in,
                "token_type": "Bearer",
                "device_id": body.device_id,
                "ws_path": "/ws/bbp-lite/v1",
            },
        )

    @router.get("/device/bots")
    async def list_device_bots(request: Request) -> JSONResponse:
        bearer = extract_bearer_token(request.headers.get("authorization"))
        try:
            device_id = service.verify_access_token(bearer)
        except ProvisioningAuthError as exc:
            await _append_audit_safe(
                components.ledger,
                command="botbod.provisioning.bots",
                params={"error_code": exc.error_code},
                final="deny",
                reason=f"设备查询智能体清单鉴权拒绝: {exc.error_code}",
            )
            return JSONResponse(
                status_code=exc.status_code,
                content={
                    "error": _to_schema_error_code(exc.error_code),
                    "code": exc.error_code,
                    "detail": str(exc),
                },
            )

        bots = _collect_enabled_bots(components)
        active_bot = next((b["id"] for b in bots if b["default"]), bots[0]["id"])
        await _append_audit_safe(
            components.ledger,
            command="botbod.provisioning.bots",
            params={"device_id": device_id, "bot_count": len(bots)},
            final="allow",
            reason="设备智能体清单查询成功",
        )
        return JSONResponse(
            status_code=200,
            content={
                "device_id": device_id,
                "active_bot_id": active_bot,
                "ws_path": "/ws/bbp-lite/v1",
                "bots": bots,
            },
        )

    return router


def sanitize_model_name(
    raw_name: str | None,
    *,
    bot_id: str | None = None,
    fallback: str = "BotBod",
) -> str:
    """将可能含中文或全角字符的名称清洗为符合 MODEL_NAME_RE 的安全 ASCII 型号名。"""

    def _clean(value: str | None) -> str:
        if not isinstance(value, str):
            return ""
        allowed = "".join(ch for ch in value if (" " <= ch <= "~") and ch not in {'"', "\\"})
        collapsed = re.sub(r"\s+", " ", allowed).strip()[:128]
        if collapsed and MODEL_NAME_RE.fullmatch(collapsed):
            return collapsed
        return ""

    cleaned = _clean(raw_name)
    if cleaned:
        return cleaned
    cleaned_bot = _clean(bot_id)
    if cleaned_bot:
        return cleaned_bot
    cleaned_fallback = _clean(fallback)
    return cleaned_fallback or "BotBod"
