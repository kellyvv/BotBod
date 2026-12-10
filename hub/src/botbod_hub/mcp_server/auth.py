"""BotBod 远端物理 MCP OAuth 2.1 Bearer 令牌验签与主体提取模块。"""

from __future__ import annotations

import inspect
import logging
import math
import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import jwt
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec, ed448, ed25519, rsa
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from jwt.exceptions import InvalidTokenError
from mcp.server.auth.provider import AccessToken, TokenVerifier

from botbod_hub.config import HubConfig
from botbod_hub.security.redaction import RedactingLogFilter

logger = logging.getLogger(__name__)
if not any(isinstance(f, RedactingLogFilter) for f in logger.filters):
    logger.addFilter(RedactingLogFilter())

_HMAC_ALGORITHMS: tuple[str, ...] = ("HS256", "HS384", "HS512")
_RSA_ALGORITHMS: tuple[str, ...] = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512")
_EC_ALGORITHMS: tuple[str, ...] = ("ES256", "ES384", "ES512")
_ED_ALGORITHMS: tuple[str, ...] = ("EdDSA",)


def _is_pem_public_key_text(raw: str) -> bool:
    return "-----BEGIN " in raw and "PUBLIC KEY-----" in raw


def _parse_scopes(claims: Mapping[str, Any]) -> list[str]:
    """同时兼容 OAuth 2.1 scope 字符串与 scopes 数组声明并去重保序。"""
    collected: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        cleaned = val.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            collected.append(cleaned)

    raw_scope = claims.get("scope")
    if isinstance(raw_scope, str):
        for part in raw_scope.split():
            _add(part)
    elif isinstance(raw_scope, Sequence) and not isinstance(raw_scope, (bytes, bytearray)):
        for part in raw_scope:
            if isinstance(part, str):
                _add(part)

    raw_scopes = claims.get("scopes")
    if isinstance(raw_scopes, str):
        for part in raw_scopes.split():
            _add(part)
    elif isinstance(raw_scopes, Sequence) and not isinstance(raw_scopes, (bytes, bytearray)):
        for part in raw_scopes:
            if isinstance(part, str):
                _add(part)

    return collected


def extract_bot_id(access_token: AccessToken) -> str | None:
    """从 AccessToken 中提取调用方 Bot 归属标识（优先 claims.bot_id）。"""
    claims = access_token.claims or {}
    for key in ("bot_id", "client_id"):
        raw = claims.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    if access_token.subject and access_token.subject.strip():
        return access_token.subject.strip()
    if access_token.client_id and access_token.client_id.strip():
        cid = access_token.client_id.strip()
        if cid != "mcp-client":
            return cid
    return None


class JwtTokenVerifier(TokenVerifier):
    """OAuth 2.1 Bearer JWT 与不透明令牌验签器（严格防止 alg=none 与公钥混淆）。"""

    def __init__(
        self,
        *,
        public_key: str | None = None,
        shared_secret: str | None = None,
        issuer: str | None = None,
        audience: str | None = None,
        opaque_tokens: Mapping[str, Mapping[str, Any]] | None = None,
        introspect_fn: Callable[[str], Any] | None = None,
        leeway_seconds: float = 0.0,
    ) -> None:
        self._issuer = issuer.strip() if isinstance(issuer, str) and issuer.strip() else None
        self._audience = (
            audience.strip() if isinstance(audience, str) and audience.strip() else None
        )
        self._leeway_seconds = max(0.0, float(leeway_seconds))
        self._introspect_fn = introspect_fn

        self._hmac_secrets: list[str] = []
        self._asymmetric_keys: list[tuple[Any, tuple[str, ...]]] = []

        if isinstance(shared_secret, str) and shared_secret.strip():
            self._hmac_secrets.append(shared_secret.strip())

        if isinstance(public_key, str) and public_key.strip():
            pk_text = public_key.strip()
            if "-----BEGIN " in pk_text:
                if _is_pem_public_key_text(pk_text):
                    try:
                        loaded_key = load_pem_public_key(pk_text.encode("utf-8"))
                    except Exception as exc:
                        raise ValueError(f"无法解析 PEM 格式 oauth_public_key: {exc}") from exc
                elif "-----BEGIN CERTIFICATE-----" in pk_text:
                    try:
                        cert = x509.load_pem_x509_certificate(pk_text.encode("utf-8"))
                        loaded_key = cert.public_key()
                    except Exception as exc:
                        raise ValueError(f"无法从 X.509 证书提取公钥: {exc}") from exc
                else:
                    raise ValueError(
                        "oauth_public_key 包含不支持的 PEM 非公钥块，拒绝作为对称密钥使用"
                    )

                if isinstance(loaded_key, rsa.RSAPublicKey):
                    self._asymmetric_keys.append((loaded_key, _RSA_ALGORITHMS))
                elif isinstance(loaded_key, ec.EllipticCurvePublicKey):
                    self._asymmetric_keys.append((loaded_key, _EC_ALGORITHMS))
                elif isinstance(loaded_key, (ed25519.Ed25519PublicKey, ed448.Ed448PublicKey)):
                    self._asymmetric_keys.append((loaded_key, _ED_ALGORITHMS))
                else:
                    raise ValueError(f"不支持的非对称公钥类型: {type(loaded_key).__name__}")
            else:
                # 兼容测试环境把 HS256 对称密钥直接写入 oauth_public_key 字段
                if pk_text not in self._hmac_secrets:
                    self._hmac_secrets.append(pk_text)

        self._opaque_lock = threading.RLock()
        self._opaque_tokens: dict[str, dict[str, Any]] = {}
        if opaque_tokens:
            for tok_str, meta in opaque_tokens.items():
                if isinstance(tok_str, str) and tok_str.strip() and isinstance(meta, Mapping):
                    self._opaque_tokens[tok_str.strip()] = dict(meta)

    @classmethod
    def from_hub_config(cls, config: HubConfig) -> JwtTokenVerifier:
        """从 HubConfig（含 extra_sections['mcp'] 与可选静态 Bearer 环境变量）构建验签器实例。"""
        mcp_cfg = (
            config.extra_sections.get("mcp")
            if isinstance(config.extra_sections, Mapping)
            else None
        )
        mcp_map = mcp_cfg if isinstance(mcp_cfg, Mapping) else {}
        opaque_raw = mcp_map.get("opaque_tokens")
        opaque_map: dict[str, dict[str, Any]] = (
            {
                str(k): dict(v)
                for k, v in opaque_raw.items()
                if isinstance(k, str) and k.strip() and isinstance(v, Mapping)
            }
            if isinstance(opaque_raw, Mapping)
            else {}
        )

        # 开源自托管便捷接入：支持通过 BOTBOD_MCP_BEARER_TOKEN 直接配置静态远端 MCP 令牌
        env_bearer = os.environ.get("BOTBOD_MCP_BEARER_TOKEN", "").strip()
        if env_bearer and env_bearer not in opaque_map:
            env_bot_id = os.environ.get("BOTBOD_MCP_BEARER_BOT_ID", "").strip() or "grok-bot"
            opaque_map[env_bearer] = {
                "sub": env_bot_id,
                "bot_id": env_bot_id,
                "client_id": env_bot_id,
                "scope": (
                    "mcp:tools physical:read physical:speak physical:ui "
                    "physical:approve physical:camera botbod:physical"
                ),
                "exp": int(time.time()) + 10 * 365 * 24 * 3600,
            }

        return cls(
            public_key=config.oauth_public_key,
            shared_secret=config.oauth_shared_secret,
            issuer=mcp_map.get("issuer"),
            audience=mcp_map.get("audience"),
            opaque_tokens=opaque_map or None,
        )

    @property
    def has_verification_material(self) -> bool:
        """判断是否已配置至少一种合法验签材料。"""
        with self._opaque_lock:
            has_opaque = bool(self._opaque_tokens)
        return bool(
            self._hmac_secrets
            or self._asymmetric_keys
            or has_opaque
            or self._introspect_fn is not None
        )

    def register_opaque_token(
        self,
        token: str,
        *,
        bot_id: str = "grok-bot",
        scope: str = (
            "mcp:tools physical:read physical:speak physical:ui "
            "physical:approve physical:camera physical:write "
            "physical:approval botbod:physical"
        ),
        ttl_s: int = 10 * 365 * 24 * 3600,
    ) -> None:
        """线程安全热注册控制台静态 MCP Bearer 令牌，立即对 /mcp 请求生效。"""
        clean = str(token or "").strip()
        if not clean:
            return
        clean_bot = str(bot_id or "grok-bot").strip() or "grok-bot"
        with self._opaque_lock:
            self._opaque_tokens[clean] = {
                "sub": f"bot:{clean_bot}",
                "bot_id": clean_bot,
                "client_id": clean_bot,
                "scope": scope,
                "exp": int(time.time()) + max(300, int(ttl_s)),
            }

    def revoke_opaque_token(self, token: str) -> bool:
        """线程安全撤销指定的运行时静态 MCP 令牌。"""
        clean = str(token or "").strip()
        if not clean:
            return False
        with self._opaque_lock:
            return self._opaque_tokens.pop(clean, None) is not None

    def _claims_to_access_token(
        self, raw_token: str, claims: Mapping[str, Any]
    ) -> AccessToken | None:
        exp_raw = claims.get("exp")
        if (
            exp_raw is None
            or isinstance(exp_raw, bool)
            or not isinstance(exp_raw, (int, float))
        ):
            return None
        exp_float = float(exp_raw)
        if not math.isfinite(exp_float):
            return None
        expires_at = int(exp_float)
        if expires_at < int(time.time() - self._leeway_seconds):
            return None

        if self._issuer is not None and claims.get("iss") != self._issuer:
            return None

        if self._audience is not None:
            aud_claim = claims.get("aud")
            if isinstance(aud_claim, str):
                if aud_claim != self._audience:
                    return None
            elif isinstance(aud_claim, Sequence) and not isinstance(aud_claim, (bytes, bytearray)):
                if self._audience not in aud_claim:
                    return None
            else:
                return None

        sub_raw = claims.get("sub")
        subject = str(sub_raw).strip() if isinstance(sub_raw, str) and sub_raw.strip() else None

        client_id = None
        for key in ("client_id", "azp", "bot_id", "sub"):
            val = claims.get(key)
            if isinstance(val, str) and val.strip():
                client_id = val.strip()
                break
        if client_id is None:
            client_id = "mcp-client"

        scopes = _parse_scopes(claims)
        resource_raw = claims.get("aud")
        resource: str | None = None
        if isinstance(resource_raw, str):
            resource = resource_raw
        elif (
            isinstance(resource_raw, Sequence)
            and resource_raw
            and isinstance(resource_raw[0], str)
        ):
            resource = resource_raw[0]

        return AccessToken(
            token=raw_token,
            client_id=client_id,
            scopes=scopes,
            expires_at=expires_at,
            resource=resource,
            subject=subject,
            claims=dict(claims),
        )

    async def _verify_opaque(self, token: str) -> AccessToken | None:
        with self._opaque_lock:
            record = self._opaque_tokens.get(token)
        if record is not None:
            return self._claims_to_access_token(token, record)

        if self._introspect_fn is not None:
            res = self._introspect_fn(token)
            if inspect.isawaitable(res):
                res = await res
            if isinstance(res, AccessToken):
                if (
                    res.expires_at is None
                    or isinstance(res.expires_at, bool)
                    or not isinstance(res.expires_at, int)
                    or res.expires_at < int(time.time() - self._leeway_seconds)
                ):
                    return None
                return res
            if isinstance(res, Mapping) and res.get("active", True):
                return self._claims_to_access_token(token, res)
        return None

    async def verify_token(self, token: str) -> AccessToken | None:
        """验证 Bearer JWT 或不透明令牌，失败一律返回 None（触发 401）。"""
        if not isinstance(token, str):
            return None
        clean_token = token.strip()
        if not clean_token:
            return None

        # 优先校验不透明令牌配置或自省回调
        if "." not in clean_token or clean_token.count(".") != 2:
            return await self._verify_opaque(clean_token)

        # 读取未签名头部并严格阻断 alg=none 与未声明算法
        try:
            header = jwt.get_unverified_header(clean_token)
        except InvalidTokenError:
            return await self._verify_opaque(clean_token)

        alg = header.get("alg")
        if not isinstance(alg, str) or not alg.strip() or alg.strip().lower() == "none":
            return None

        decode_options = {
            "verify_signature": True,
            "verify_exp": True,
            "require": ["exp"],
            "verify_aud": self._audience is not None,
            "verify_iss": self._issuer is not None,
        }
        decode_kwargs: dict[str, Any] = {
            "options": decode_options,
            "leeway": self._leeway_seconds,
        }
        if self._audience is not None:
            decode_kwargs["audience"] = self._audience
        if self._issuer is not None:
            decode_kwargs["issuer"] = self._issuer

        # 根据签名算法精确路由至对应密钥材料，严防公钥混淆攻击
        if alg in _HMAC_ALGORITHMS:
            for secret in self._hmac_secrets:
                try:
                    claims = jwt.decode(
                        clean_token,
                        secret,
                        algorithms=[alg],
                        **decode_kwargs,
                    )
                    return self._claims_to_access_token(clean_token, claims)
                except InvalidTokenError:
                    continue
            return None

        for pub_key, allowed_algs in self._asymmetric_keys:
            if alg not in allowed_algs:
                continue
            try:
                claims = jwt.decode(
                    clean_token,
                    pub_key,
                    algorithms=[alg],
                    **decode_kwargs,
                )
                return self._claims_to_access_token(clean_token, claims)
            except InvalidTokenError:
                continue

        return None


__all__ = ["JwtTokenVerifier", "extract_bot_id"]
