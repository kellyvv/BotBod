"""BotBod 控制面管理员口令哈希、会话鉴权、CSRF 守卫与来源访问边界控制。"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from fastapi import Request, Response

from botbod_hub.i18n import resolve_request_lang, t

SESSION_COOKIE_NAME = "botbod_console_session"
CSRF_HEADER_NAME = "x-botbod-csrf"
_SESSION_TTL_S = 12 * 3600
_MAX_FAILURES_BEFORE_LOCK = 5
_LOCKOUT_BASE_S = 30.0
_FAILURE_TTL_S = 3600.0
_MAX_FAILURE_ENTRIES = 4096
_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1


class ConsoleAuthError(Exception):
    """控制面鉴权与访问边界异常。"""

    def __init__(
        self, message: str, *, status_code: int = 401, code: str = "CONSOLE_AUTH_ERROR"
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


@dataclass
class _SessionRecord:
    session_id: str
    csrf_token: str
    created_at: float
    expires_at: float
    client_ip: str


def hash_admin_password(password: str, *, lang: str = "zh-CN") -> str:
    """使用标准库 scrypt 算法与随机盐值生成管理员口令哈希。"""
    cleaned = password.strip()
    if len(cleaned) < 6 or len(cleaned) > 128:
        raise ConsoleAuthError(
            t("console.auth.password_length", lang=lang),
            status_code=400,
            code="INVALID_PASSWORD_LENGTH",
        )
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        cleaned.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=32,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${derived.hex()}"


def verify_admin_password(password: str, stored_hash: str) -> bool:
    """常量时间核验管理员口令与落盘哈希是否匹配。"""
    if not password or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n_val = int(parts[1])
        r_val = int(parts[2])
        p_val = int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected = bytes.fromhex(parts[5])
    except ValueError:
        return False
    derived = hashlib.scrypt(
        password.strip().encode("utf-8"),
        salt=salt,
        n=n_val,
        r=r_val,
        p=p_val,
        dklen=len(expected),
    )
    return hmac.compare_digest(derived, expected)


def extract_client_ip(request: Request) -> str:
    """解析请求来源客户端地址（优先取直连对端地址，防止伪造代理头绕过局域网限制）。"""
    if request.client and request.client.host:
        return str(request.client.host).strip()
    return "127.0.0.1"


_LOCAL_PRIVATE_V4_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
)
_LOCAL_PRIVATE_V6_NETS = (
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def is_local_or_private_ip(host: str) -> bool:
    """精确判断地址是否为本机回环或 RFC 1918 / ULA / 链路本地私有局域网地址。"""
    cleaned = (host or "").strip().lower()
    if cleaned in {"127.0.0.1", "::1", "localhost", "testclient"}:
        return True
    try:
        ip_obj = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    if isinstance(ip_obj, ipaddress.IPv4Address):
        return any(ip_obj in net for net in _LOCAL_PRIVATE_V4_NETS)
    return any(ip_obj in net for net in _LOCAL_PRIVATE_V6_NETS)


def is_loopback_ip(host: str) -> bool:
    """判断地址是否为本机回环地址（首次无密码初始化默认限定本机）。"""
    cleaned = (host or "").strip().lower()
    if cleaned in {"127.0.0.1", "::1", "localhost", "testclient"}:
        return True
    try:
        return bool(ipaddress.ip_address(cleaned).is_loopback)
    except ValueError:
        return False


def request_has_forwarded_public_origin(request: Any) -> bool:
    """识别 HTTP 或 WebSocket 请求是否经由外部公网反向代理或隧道转入。"""
    headers = request.headers
    if headers.get("cf-connecting-ip") or headers.get("cf-ray"):
        return True
    forwarded_for = headers.get("x-forwarded-for", "").strip()
    if forwarded_for:
        first_hop = forwarded_for.split(",", 1)[0].strip()
        if first_hop and not is_local_or_private_ip(first_hop):
            return True
    real_ip = headers.get("x-real-ip", "").strip()
    if real_ip and not is_local_or_private_ip(real_ip):
        return True
    return False


class ConsoleAuthManager:
    """管理控制台内存会话池、防爆破锁定与跨站请求伪造双重校验。"""

    def __init__(self, *, session_ttl_s: int = _SESSION_TTL_S) -> None:
        self._session_ttl_s = max(300, int(session_ttl_s))
        self._lock = threading.RLock()
        self._sessions: dict[str, _SessionRecord] = {}
        # client_ip -> (连续失败次数, 锁定截止时间戳, 最近失败时间戳)
        self._failures: OrderedDict[str, tuple[int, float, float]] = OrderedDict()

    def _evict_expired_locked(self, now: float) -> None:
        expired = [sid for sid, rec in self._sessions.items() if rec.expires_at <= now]
        for sid in expired:
            self._sessions.pop(sid, None)

    def _evict_stale_failures_locked(self, now: float, *, enforce_cap: bool = False) -> None:
        stale = [
            ip
            for ip, (_cnt, lock_until, last_at) in self._failures.items()
            if lock_until <= now and (now - last_at) >= _FAILURE_TTL_S
        ]
        for ip in stale:
            self._failures.pop(ip, None)
        if not enforce_cap:
            return
        while len(self._failures) >= _MAX_FAILURE_ENTRIES:
            # 优先淘汰最早的未锁定记录，避免大量单次失败 IP 挤出处于锁定态的攻击源
            victim = next(
                (
                    ip
                    for ip, (_cnt, lock_until, _last) in self._failures.items()
                    if lock_until <= now
                ),
                None,
            )
            if victim is None:
                victim = min(self._failures.items(), key=lambda item: item[1][1])[0]
            self._failures.pop(victim, None)

    def check_rate_limit(self, client_ip: str, *, lang: str = "zh-CN") -> None:
        now = time.monotonic()
        with self._lock:
            self._evict_stale_failures_locked(now, enforce_cap=False)
            rec = self._failures.get(client_ip)
            if rec is not None and rec[1] > now:
                wait_s = int(rec[1] - now) + 1
                raise ConsoleAuthError(
                    t("console.auth.rate_limited", lang=lang, wait_s=wait_s),
                    status_code=429,
                    code="LOGIN_RATE_LIMITED",
                )

    def record_login_failure(self, client_ip: str) -> None:
        now = time.monotonic()
        with self._lock:
            prev = self._failures.get(client_ip)
            if prev is None:
                self._evict_stale_failures_locked(now, enforce_cap=True)
                count = 0
            else:
                count = 0 if (prev[1] <= now and (now - prev[2]) >= _FAILURE_TTL_S) else prev[0]
            next_count = count + 1
            lock_until = 0.0
            if next_count >= _MAX_FAILURES_BEFORE_LOCK:
                exponent = min(next_count - _MAX_FAILURES_BEFORE_LOCK, 4)
                lock_until = now + (_LOCKOUT_BASE_S * (2**exponent))
            self._failures[client_ip] = (next_count, lock_until, now)
            self._failures.move_to_end(client_ip)

    def reset_login_failures(self, client_ip: str) -> None:
        with self._lock:
            self._failures.pop(client_ip, None)

    def create_session(self, client_ip: str) -> _SessionRecord:
        now = time.monotonic()
        rec = _SessionRecord(
            session_id=secrets.token_urlsafe(32),
            csrf_token=secrets.token_urlsafe(24),
            created_at=now,
            expires_at=now + self._session_ttl_s,
            client_ip=client_ip,
        )
        with self._lock:
            self._evict_expired_locked(now)
            self._sessions[rec.session_id] = rec
        return rec

    def set_session_cookie(self, response: Response, rec: _SessionRecord, *, secure: bool) -> None:
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=rec.session_id,
            max_age=self._session_ttl_s,
            httponly=True,
            samesite="strict",
            secure=secure,
            path="/",
        )

    def clear_session_cookie(self, response: Response) -> None:
        response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")

    def get_session(self, request: Any) -> _SessionRecord | None:
        session_id = request.cookies.get(SESSION_COOKIE_NAME, "").strip()
        if not session_id:
            return None
        now = time.monotonic()
        with self._lock:
            self._evict_expired_locked(now)
            rec = self._sessions.get(session_id)
            if rec is None:
                return None
            if not hmac.compare_digest(rec.session_id.encode("utf-8"), session_id.encode("utf-8")):
                return None
            return rec

    def revoke_session(self, request: Request) -> None:
        session_id = request.cookies.get(SESSION_COOKIE_NAME, "").strip()
        if not session_id:
            return
        with self._lock:
            self._sessions.pop(session_id, None)

    def enforce_access_boundary(
        self,
        request: Request,
        *,
        remote_console_enabled: bool,
        require_loopback: bool = False,
        lang: str | None = None,
    ) -> None:
        """强制拦截来自公网隧道的未授权控制台访问，默认仅放行局域网与本机。"""
        resolved_lang = lang or resolve_request_lang(request)
        client_ip = extract_client_ip(request)
        if require_loopback:
            if request_has_forwarded_public_origin(request) or not is_loopback_ip(client_ip):
                raise ConsoleAuthError(
                    t("console.auth.bootstrap_local_only", lang=resolved_lang),
                    status_code=403,
                    code="BOOTSTRAP_LOCAL_ONLY",
                )
            return

        if not remote_console_enabled:
            if request_has_forwarded_public_origin(request) or not is_local_or_private_ip(
                client_ip
            ):
                raise ConsoleAuthError(
                    t("console.auth.remote_disabled", lang=resolved_lang),
                    status_code=403,
                    code="CONSOLE_REMOTE_DISABLED",
                )

    def require_authenticated(
        self,
        request: Request,
        *,
        remote_console_enabled: bool,
        require_csrf: bool = False,
        lang: str | None = None,
    ) -> _SessionRecord:
        resolved_lang = lang or resolve_request_lang(request)
        self.enforce_access_boundary(
            request,
            remote_console_enabled=remote_console_enabled,
            lang=resolved_lang,
        )
        rec = self.get_session(request)
        if rec is None:
            raise ConsoleAuthError(
                t("console.auth.unauthorized", lang=resolved_lang),
                status_code=401,
                code="CONSOLE_UNAUTHORIZED",
            )
        if require_csrf:
            supplied = request.headers.get(CSRF_HEADER_NAME, "").strip()
            if not supplied or not hmac.compare_digest(
                supplied.encode("utf-8"),
                rec.csrf_token.encode("utf-8"),
            ):
                raise ConsoleAuthError(
                    t("console.auth.invalid_csrf", lang=resolved_lang),
                    status_code=403,
                    code="INVALID_CSRF_TOKEN",
                )
        return rec
