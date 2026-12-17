"""BotBod 内置标准 MCP OAuth 2.1 授权服务器（RFC 9728 / RFC 8414 / RFC 7591 / PKCE S256）。

面向 ChatGPT / OpenAI Dots、Claude、Grok 等标准远端 MCP 客户端提供开箱即用的
OAuth 2.1 自动发现、动态客户端注册、管理员口令确认授权页及令牌签发/刷新闭环。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import math
import os
import re
import secrets
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from botbod_hub.console.auth import extract_client_ip, verify_admin_password
from botbod_hub.console.bootstrap import resolve_data_root
from botbod_hub.i18n import normalize_lang, resolve_request_lang, t
from botbod_hub.mcp_server.auth import JwtTokenVerifier
from botbod_hub.security.redaction import redact_value

_SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9.\-:\[\]]{1,255}$")
_SAFE_BOT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{1,63}$")
_MAX_REGISTERED_CLIENTS = 256
_MAX_PENDING_CODES = 512
_MAX_PENDING_CSRF = 512
_MAX_CSRF_PER_IP = 32
_MAX_ISSUED_TOKENS = 512
_CODE_TTL_S = 180
_CSRF_TTL_S = 600
_ACCESS_TOKEN_TTL_S = 30 * 24 * 3600
_REFRESH_TOKEN_TTL_S = 90 * 24 * 3600
_REGISTER_WINDOW_S = 600.0
_REGISTER_MAX_PER_IP = 10
_REGISTER_GLOBAL_WINDOW_S = 60.0
_REGISTER_GLOBAL_MAX = 30
_AUTHORIZE_WINDOW_S = 60.0
_AUTHORIZE_MAX_PER_IP = 30
_MAX_RATE_LIMIT_IPS = 4096

_SUPPORTED_SCOPES: tuple[str, ...] = (
    "botbod:physical",
    "mcp:tools",
    "physical:read",
    "physical:speak",
    "physical:ui",
    "physical:approve",
    "physical:camera",
)
_SUPPORTED_SCOPE_SET: frozenset[str] = frozenset(_SUPPORTED_SCOPES)
_FULL_SCOPE_STR = " ".join(_SUPPORTED_SCOPES)
_HTTPS_TUNNEL_SUFFIXES: tuple[str, ...] = (
    ".trycloudflare.com",
    ".pinggy-free.link",
    ".free.pinggy.net",
    ".pinggy.link",
    ".lhr.life",
    ".localhost.run",
    ".ts.net",
)
logger = logging.getLogger(__name__)


def _sha256_hex(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _is_sha256_hex(raw: str) -> bool:
    return len(raw) == 64 and all(ch in "0123456789abcdef" for ch in raw)


def _safe_timestamp_int(value: Any) -> int | None:
    """安全解析整数时间戳，拒绝 bool、NaN、Infinity 与非法类型。"""
    if value is None:
        return 0
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _safe_timestamp_float(value: Any) -> float | None:
    """安全解析有限浮点时间戳，拒绝 bool、NaN、Infinity 与非法类型。"""
    if value is None:
        return 0.0
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) else None


def _valid_refresh_hash(value: Any) -> str:
    """仅接受合法的 64 位小写 SHA-256 十六进制刷新令牌摘要，其余返回空串。"""
    return value if isinstance(value, str) and _is_sha256_hex(value) else ""


def _normalize_granted_scope(requested: Any, *, allow_default: bool = False) -> str:
    """将请求的空格分隔 scope 严格收敛到服务端支持白名单内并去重保序。

    默认采用故障闭锁语义（非字符串、空串或仅含不支持项均返回空串），仅在客户端
    初次发起授权请求省略 scope 时由调用方显式传入 allow_default=True 才回退全量 scope。
    """
    if requested is None:
        return _FULL_SCOPE_STR if allow_default else ""
    if not isinstance(requested, str):
        return ""
    cleaned = requested.strip()
    if not cleaned:
        return _FULL_SCOPE_STR if allow_default else ""
    granted: list[str] = []
    seen: set[str] = set()
    for part in cleaned.split():
        if part in _SUPPORTED_SCOPE_SET and part not in seen:
            seen.add(part)
            granted.append(part)
    return " ".join(granted)


def _pkce_s256_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _is_allowed_redirect_uri(uri: str) -> bool:
    """严格校验 OAuth 回调地址：仅允许 HTTPS 或本机回环 HTTP，杜绝开放重定向与脚本注入。"""
    cleaned = uri.strip()
    if not cleaned or len(cleaned) > 1024 or any(ch in cleaned for ch in ("\r", "\n", " ", "\t")):
        return False
    parsed = urlparse(cleaned)
    if parsed.scheme == "https" and bool(parsed.netloc):
        return True
    if parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}:
        return True
    return False


def _append_query_params(base_uri: str, params: Mapping[str, str]) -> str:
    parsed = urlparse(base_uri)
    existing = parse_qsl(parsed.query, keep_blank_values=True)
    merged = existing + [(k, v) for k, v in params.items() if v is not None]
    return urlunparse(parsed._replace(query=urlencode(merged)))


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    raw = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def resolve_public_origin(request: Request, runtime: Any | None = None) -> str:
    """结合反代头与控制台公网隧道配置推导当前对外可达的规范源地址（scheme://host）。"""
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").strip()
    if "," in host:
        host = host.split(",", 1)[0].strip()

    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http").strip()
    if "," in proto:
        proto = proto.split(",", 1)[0].strip()
    proto = proto.lower()
    if proto not in {"http", "https"}:
        proto = "http"

    if host and _SAFE_HOST_RE.match(host):
        low_host = host.lower()
        # 经 Cloudflare / 常见公网隧道进入时统一使用 https 源地址
        if low_host.endswith(_HTTPS_TUNNEL_SUFFIXES) or request.headers.get("cf-connecting-ip"):
            proto = "https"
        if not low_host.startswith(("0.0.0.0", "testserver")):
            return f"{proto}://{host}".rstrip("/")

    # 回退使用控制台已配置的公网根地址
    c_handle = getattr(runtime, "console_handle", None) if runtime is not None else None
    if c_handle is not None:
        try:
            pub = str(
                (c_handle.store.get_state_copy().get("network") or {}).get("public_base_url") or ""
            ).strip()
            if pub.startswith(("https://", "http://")):
                return pub.rstrip("/")
        except Exception:  # noqa: BLE001
            pass

    return str(request.base_url).rstrip("/")


_BUILTIN_BOT_EN_LABELS: dict[str, str] = {
    "bytedance-xiaodou": "ByteDance Xiaodou",
    "coze": "Coze Bot",
    "grok-bot": "xAI Grok Bot",
    "generic-webhook": "Generic Webhook Bot",
    "im-socket": "Zero-Tunnel IM Bot",
    "local-companion": "Local Companion",
    "muse-gadget": "Muse Gadget",
    "openai-dots": "OpenAI Dots",
    "skydive-mac": "Skydive for Mac",
}
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")

_SCOPE_DESC_KEYS: dict[str, str] = {
    "botbod:physical": "oauth.scope.botbod_physical",
    "mcp:tools": "oauth.scope.mcp_tools",
    "physical:read": "oauth.scope.physical_read",
    "physical:speak": "oauth.scope.physical_speak",
    "physical:ui": "oauth.scope.physical_ui",
    "physical:approve": "oauth.scope.physical_approve",
    "physical:camera": "oauth.scope.physical_camera",
}


def _build_oauth_lang_switch_urls(query_params: Mapping[str, str]) -> dict[str, str]:
    """构建保留全部当前 OAuth 查询参数且仅切换 lang 参数的授权页链接。"""
    base_items = [(str(k), str(v)) for k, v in query_params.items() if str(k) != "lang"]
    return {
        "en": f"/oauth/authorize?{urlencode([*base_items, ('lang', 'en')])}",
        "zh-CN": f"/oauth/authorize?{urlencode([*base_items, ('lang', 'zh-CN')])}",
    }


def _describe_scope_items(scope_display: str, lang: str) -> list[tuple[str, str]]:
    """将空格分隔的 OAuth 权限串展开为去重保序的 (scope, 本地化说明) 列表。"""
    seen: set[str] = set()
    items: list[tuple[str, str]] = []
    for raw_token in (scope_display or _FULL_SCOPE_STR).split():
        tok = raw_token.strip()
        if not tok or tok in seen:
            continue
        seen.add(tok)
        key = _SCOPE_DESC_KEYS.get(tok)
        if key:
            desc = t(key, lang=lang)
        else:
            desc = t("oauth.scope.unknown", lang=lang, scope=tok)
        items.append((tok, desc))
    return items


def _render_authorize_html(
    *,
    client_name: str,
    redirect_host: str,
    scope_display: str,
    bot_options: list[tuple[str, str]],
    selected_bot_id: str,
    csrf_token: str,
    hidden_fields: Mapping[str, str],
    error_message: str = "",
    lang: str = "zh-CN",
    lang_switch_urls: Mapping[str, str] | None = None,
) -> str:
    resolved_lang = normalize_lang(lang, default="zh-CN")
    esc_client = html.escape(client_name)
    esc_host = html.escape(redirect_host)
    esc_scope = html.escape(scope_display)
    esc_err = html.escape(error_message)

    options_html = []
    for bid, label in bot_options:
        sel = " selected" if bid == selected_bot_id else ""
        esc_bid = html.escape(bid)
        esc_lbl = html.escape(label)
        options_html.append(f'<option value="{esc_bid}"{sel}>{esc_lbl} ({esc_bid})</option>')

    merged_hidden = dict(hidden_fields)
    merged_hidden["lang"] = resolved_lang
    hidden_html = "\n".join(
        f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}" />'
        for k, v in merged_hidden.items()
    )
    err_block = f'<div class="err">{esc_err}</div>' if error_message else ""

    switch_urls = (
        dict(lang_switch_urls)
        if lang_switch_urls is not None
        else _build_oauth_lang_switch_urls(
            {
                "response_type": "code",
                **{k: v for k, v in hidden_fields.items() if k != "lang"},
            }
        )
    )
    en_href = html.escape(switch_urls.get("en", "/oauth/authorize?lang=en"))
    zh_href = html.escape(switch_urls.get("zh-CN", "/oauth/authorize?lang=zh-CN"))
    en_item = (
        '<span class="lang-active">English</span>'
        if resolved_lang == "en"
        else f'<a href="{en_href}">English</a>'
    )
    zh_item = (
        '<span class="lang-active">简体中文</span>'
        if resolved_lang == "zh-CN"
        else f'<a href="{zh_href}">简体中文</a>'
    )

    perm_items_html = "\n".join(
        f"<li><code>{html.escape(tok)}</code><span>{html.escape(desc)}</span></li>"
        for tok, desc in _describe_scope_items(scope_display, resolved_lang)
    )

    page_title = html.escape(t("oauth.page.title", lang=resolved_lang))
    heading = html.escape(t("oauth.page.heading", lang=resolved_lang))
    subtitle = html.escape(t("oauth.page.subtitle", lang=resolved_lang))
    lang_aria = html.escape(t("oauth.page.lang_switch_aria", lang=resolved_lang))
    client_label = html.escape(t("oauth.page.client_label", lang=resolved_lang))
    redirect_label = html.escape(t("oauth.page.redirect_label", lang=resolved_lang))
    scope_label = html.escape(t("oauth.page.scope_label", lang=resolved_lang))
    perms_title = html.escape(t("oauth.page.permissions_title", lang=resolved_lang))
    bot_label = html.escape(t("oauth.page.bot_label", lang=resolved_lang))
    pwd_label = html.escape(t("oauth.page.password_label", lang=resolved_lang))
    pwd_placeholder = html.escape(t("oauth.page.password_placeholder", lang=resolved_lang))
    approve_btn = html.escape(t("oauth.page.approve_btn", lang=resolved_lang))
    deny_btn = html.escape(t("oauth.page.deny_btn", lang=resolved_lang))
    footer_note = html.escape(t("oauth.page.footer_note", lang=resolved_lang))

    return f"""<!doctype html>
<html lang="{html.escape(resolved_lang)}">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{page_title}</title>
  <style>
    body {{
      margin:0; background:#0b0f17; color:#e6edf7; display:flex;
      min-height:100vh; align-items:center; justify-content:center; padding:16px;
      font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Segoe UI",sans-serif;
    }}
    .card {{
      width:100%; max-width:460px; background:#141b29; border:1px solid #263248;
      border-radius:16px; padding:24px; box-shadow:0 16px 40px rgba(0,0,0,.45);
    }}
    .topbar {{
      display:flex; justify-content:space-between; align-items:center;
      margin-bottom:14px; font-size:12px; color:#8ca3c4;
    }}
    .brand {{ font-weight:700; letter-spacing:.04em; color:#7cc4ff; }}
    .lang-switch {{ display:inline-flex; align-items:center; gap:6px; }}
    .lang-switch a {{ color:#9bb0cf; text-decoration:none; }}
    .lang-switch a:hover {{ color:#fff; text-decoration:underline; }}
    .lang-switch .lang-active {{ color:#fff; font-weight:600; }}
    .lang-switch .sep {{ color:#465978; }}
    h1 {{ margin:0 0 8px; font-size:20px; color:#fff; }}
    p.sub {{ margin:0 0 16px; font-size:13px; color:#9bb0cf; line-height:1.6; }}
    .box {{
      background:#0e1420; border:1px solid #222e44; border-radius:10px;
      padding:12px 14px; margin-bottom:14px; font-size:13px; line-height:1.7;
    }}
    .box b {{ color:#7cc4ff; word-break:break-word; }}
    .perms-title {{ font-size:12px; color:#8ca3c4; margin:8px 0 6px; font-weight:600; }}
    ul.perms {{
      list-style:none; margin:0; padding:0; display:flex; flex-direction:column; gap:6px;
    }}
    ul.perms li {{
      display:flex; gap:8px; align-items:flex-start; font-size:12px;
      color:#b8c7de; line-height:1.45;
    }}
    ul.perms code {{
      flex:0 0 auto; font-size:11px; color:#7cc4ff; background:#152033;
      border:1px solid #253652; border-radius:6px; padding:1px 6px;
    }}
    label {{ display:block; font-size:13px; margin:12px 0 6px; color:#c8d6eb; }}
    input[type=password], select {{
      width:100%; box-sizing:border-box; padding:10px 12px; border-radius:10px;
      border:1px solid #30415f; background:#0b101b; color:#fff; font-size:14px;
    }}
    .err {{
      background:#3a1620; border:1px solid #9b2c43; color:#ffd4dc;
      border-radius:10px; padding:10px 12px; font-size:13px; margin-bottom:14px;
    }}
    .actions {{ display:flex; flex-direction:row-reverse; gap:10px; margin-top:18px; }}
    button {{
      flex:1; padding:11px 14px; border-radius:10px; border:0;
      font-size:14px; font-weight:600; cursor:pointer;
    }}
    .btn-ok {{ background:#2f81f7; color:#fff; }}
    .btn-deny {{ background:#243047; color:#cbd7eb; }}
    .footer-note {{
      margin:14px 0 0; font-size:11.5px; color:#768aa8; line-height:1.5; text-align:center;
    }}
  </style>
</head>
<body>
  <form class="card" method="post" action="/oauth/authorize">
    <div class="topbar">
      <span class="brand">BotBod OAuth 2.1</span>
      <nav class="lang-switch" aria-label="{lang_aria}">
        {en_item}<span class="sep">|</span>{zh_item}
      </nav>
    </div>
    <h1>{heading}</h1>
    <p class="sub">{subtitle}</p>
    {err_block}
    <div class="box">
      <div>{client_label}<b>{esc_client}</b></div>
      <div>{redirect_label}<b>{esc_host}</b></div>
      <div>{scope_label}<b>{esc_scope}</b></div>
      <div class="perms-title">{perms_title}</div>
      <ul class="perms">
        {perm_items_html}
      </ul>
    </div>
    {hidden_html}
    <input type="hidden" name="csrf_token" value="{html.escape(csrf_token)}" />
    <label for="bot_id">{bot_label}</label>
    <select id="bot_id" name="bot_id">
      {"".join(options_html)}
    </select>
    <label for="admin_password">{pwd_label}</label>
    <input
      id="admin_password"
      name="admin_password"
      type="password"
      autocomplete="current-password"
      placeholder="{pwd_placeholder}"
    />
    <div class="actions">
      <button type="submit" name="decision" value="approve" class="btn-ok">{approve_btn}</button>
      <button type="submit" name="decision" value="deny" class="btn-deny">{deny_btn}</button>
    </div>
    <p class="footer-note">{footer_note}</p>
  </form>
  <script>
    (function () {{
      var form = document.querySelector("form.card");
      if (!form) return;
      var submitted = false;
      form.addEventListener("submit", function (ev) {{
        if (submitted) {{
          ev.preventDefault();
          return;
        }}
        submitted = true;
        var btns = form.querySelectorAll("button[type=submit]");
        window.setTimeout(function () {{
          btns.forEach(function (b) {{ b.disabled = true; }});
        }}, 0);
      }});
    }})();
  </script>
</body>
</html>
"""


class McpOAuthServer:
    """内置 OAuth 2.1 授权服务状态管理器（支持持久化动态客户端与令牌恢复）。"""

    def __init__(
        self,
        *,
        runtime: Any,
        token_verifier: JwtTokenVerifier,
        state_path: Path | None = None,
    ) -> None:
        self._runtime = runtime
        self._verifier = token_verifier
        self._lock = threading.RLock()
        self._clients: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._auth_codes: OrderedDict[str, dict[str, Any]] = OrderedDict()
        # csrf_token -> (expires_at, client_ip)
        self._csrf_tokens: OrderedDict[str, tuple[float, str]] = OrderedDict()
        # 仅以 access_token 的 SHA-256 十六进制摘要（或 revoked_ 哨兵）作为键存储，严禁明文作键
        self._tokens: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._refresh_index: dict[str, str] = {}
        self._register_hits_by_ip: OrderedDict[str, list[float]] = OrderedDict()
        self._register_hits_global: list[float] = []
        self._authorize_hits_by_ip: OrderedDict[str, list[float]] = OrderedDict()

        if state_path is not None:
            self._state_path: Path | None = state_path
        elif str(runtime.config.db_path) == ":memory:":
            self._state_path = None
        else:
            self._state_path = (
                resolve_data_root(runtime.config) / "secrets" / "mcp_oauth_state.json"
            )

        self._load_persisted_state()

    def _load_persisted_state(self) -> None:
        if self._state_path is None or not self._state_path.is_file():
            return
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(data, Mapping):
            return

        now = int(time.time())
        migrated = False
        with self._lock:
            raw_clients = data.get("clients")
            if isinstance(raw_clients, Mapping):
                for cid, cmeta in raw_clients.items():
                    if isinstance(cid, str) and isinstance(cmeta, Mapping):
                        self._clients[cid] = dict(cmeta)
                    else:
                        migrated = True
            elif raw_clients is not None:
                migrated = True

            raw_tokens = data.get("tokens")
            if not isinstance(raw_tokens, Mapping):
                if raw_tokens is not None:
                    migrated = True
                raw_tokens = {}

            # 预先收集所有规范键（64 位摘要与 revoked_<摘要>），
            # 避免陈旧明文键或未撤销副本复活已撤销/已过期记录
            canonical_hashes: set[str] = set()
            revoked_canonical_hashes: set[str] = set()
            canonical_items: list[tuple[Any, Any]] = []
            legacy_items: list[tuple[Any, Any]] = []
            for tok_key, tmeta in raw_tokens.items():
                if isinstance(tok_key, str) and _is_sha256_hex(tok_key):
                    canonical_hashes.add(tok_key)
                    canonical_items.append((tok_key, tmeta))
                elif isinstance(tok_key, str) and tok_key.startswith("revoked_"):
                    suffix = tok_key[len("revoked_") :]
                    if _is_sha256_hex(suffix):
                        canonical_hashes.add(suffix)
                        revoked_canonical_hashes.add(suffix)
                    canonical_items.append((tok_key, tmeta))
                else:
                    legacy_items.append((tok_key, tmeta))

            for is_legacy, items in ((False, canonical_items), (True, legacy_items)):
                for tok_key, tmeta in items:
                    if not isinstance(tok_key, str) or not isinstance(tmeta, Mapping):
                        migrated = True
                        continue
                    if is_legacy:
                        legacy_digest = _sha256_hex(tok_key)
                        if legacy_digest in canonical_hashes:
                            migrated = True
                            continue
                        canonical_hashes.add(legacy_digest)
                    elif _is_sha256_hex(tok_key) and tok_key in revoked_canonical_hashes:
                        migrated = True
                        continue
                    rec = dict(tmeta)
                    exp = _safe_timestamp_int(rec.get("expires_at"))
                    rt_exp = _safe_timestamp_int(rec.get("refresh_expires_at"))
                    if exp is None or rt_exp is None:
                        migrated = True
                        continue
                    access_revoked = bool(rec.get("access_token_revoked")) or tok_key.startswith(
                        "revoked_"
                    )
                    raw_rt_hash = rec.get("refresh_token_hash")
                    rt_hash = _valid_refresh_hash(raw_rt_hash)
                    if not rt_hash and (raw_rt_hash not in (None, "") or rt_exp > 0):
                        rec.pop("refresh_token_hash", None)
                        rt_exp = 0
                        rec["refresh_expires_at"] = 0
                        migrated = True
                    elif rt_hash and rt_hash in self._refresh_index:
                        rec.pop("refresh_token_hash", None)
                        rt_hash = ""
                        rt_exp = 0
                        rec["refresh_expires_at"] = 0
                        migrated = True
                    access_usable = exp > now and not access_revoked
                    refresh_usable = rt_exp > now and bool(rt_hash)
                    if not access_usable and not refresh_usable:
                        migrated = True
                        continue
                    if access_revoked:
                        if tok_key.startswith("revoked_") or _is_sha256_hex(tok_key):
                            stored_key = tok_key
                        else:
                            # 历史明文已撤销键必须改写为摘要哨兵，严禁明文令牌残留磁盘
                            stored_key = f"revoked_{_sha256_hex(tok_key)}"
                            migrated = True
                    elif _is_sha256_hex(tok_key):
                        stored_key = tok_key
                    else:
                        # 兼容迁移历史明文 access_token 键为 SHA-256 摘要，并立即重写落盘文件
                        stored_key = _sha256_hex(tok_key)
                        migrated = True
                    if stored_key in self._tokens:
                        migrated = True
                        continue
                    # 持久化记录绝不因 scope 非字符串、为空或缺失而回退全量权限，
                    # 防止二次冷启动提权与类型混淆
                    granted_scope = _normalize_granted_scope(rec.get("scope"))
                    if not granted_scope:
                        if not refresh_usable:
                            migrated = True
                            continue
                        if not rec.get("access_token_revoked"):
                            rec["access_token_revoked"] = True
                            migrated = True
                        if exp != 0:
                            exp = 0
                            rec["expires_at"] = 0
                            migrated = True
                        access_revoked = True
                        access_usable = False
                    if granted_scope != rec.get("scope"):
                        rec["scope"] = granted_scope
                        migrated = True
                    self._tokens[stored_key] = rec
                    if refresh_usable:
                        self._refresh_index[rt_hash] = stored_key
                    if access_usable and granted_scope and _is_sha256_hex(stored_key):
                        self._verifier.register_opaque_token_hash(
                            stored_key,
                            bot_id=str(rec.get("bot_id") or "openai-dots-mcp"),
                            scope=granted_scope,
                            ttl_s=max(1, exp - now),
                        )
            if migrated:
                self._persist_locked()

    def _persist_locked(self) -> None:
        if self._state_path is None:
            return
        payload = {
            "clients": dict(self._clients),
            "tokens": dict(self._tokens),
            "updated_at_ms": int(time.time() * 1000),
        }
        try:
            _atomic_write_json(self._state_path, payload)
        except OSError:
            pass

    def _audit(
        self, command: str, params: Mapping[str, Any], reason: str, final: str = "allow"
    ) -> None:
        ledger = getattr(getattr(self._runtime, "core", None), "ledger", None)
        if ledger is None:
            return
        try:
            ledger.append(
                command=command,
                params=redact_value(dict(params)),
                layer1="allow",
                layer2="allow",
                final=final,
                reason=reason,
            )
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _prune_ip_buckets_locked(
        buckets: OrderedDict[str, list[float]], *, now_mono: float, window_s: float
    ) -> None:
        cutoff = now_mono - window_s
        empty_keys = [ip for ip, stamps in buckets.items() if not stamps or stamps[-1] <= cutoff]
        for ip in empty_keys:
            buckets.pop(ip, None)
        while len(buckets) >= _MAX_RATE_LIMIT_IPS:
            buckets.popitem(last=False)

    def _consume_rate_limit_locked(
        self,
        *,
        buckets: OrderedDict[str, list[float]],
        client_ip: str,
        window_s: float,
        max_hits: int,
    ) -> int | None:
        now_mono = time.monotonic()
        cutoff = now_mono - window_s
        stamps = [ts for ts in buckets.get(client_ip, ()) if ts > cutoff]
        if len(stamps) >= max_hits:
            buckets[client_ip] = stamps
            buckets.move_to_end(client_ip)
            return max(1, int(window_s - (now_mono - stamps[0])) + 1)
        if client_ip not in buckets:
            self._prune_ip_buckets_locked(buckets, now_mono=now_mono, window_s=window_s)
        stamps.append(now_mono)
        buckets[client_ip] = stamps
        buckets.move_to_end(client_ip)
        return None

    def check_register_rate_limit(self, client_ip: str) -> int | None:
        """校验动态客户端注册速率（单 IP 与全局双窗），超限时返回建议重试秒数。"""
        clean_ip = (client_ip or "").strip() or "unknown"
        now_mono = time.monotonic()
        with self._lock:
            g_cutoff = now_mono - _REGISTER_GLOBAL_WINDOW_S
            self._register_hits_global = [ts for ts in self._register_hits_global if ts > g_cutoff]
            if len(self._register_hits_global) >= _REGISTER_GLOBAL_MAX:
                return max(
                    1,
                    int(_REGISTER_GLOBAL_WINDOW_S - (now_mono - self._register_hits_global[0])) + 1,
                )
            retry_ip = self._consume_rate_limit_locked(
                buckets=self._register_hits_by_ip,
                client_ip=clean_ip,
                window_s=_REGISTER_WINDOW_S,
                max_hits=_REGISTER_MAX_PER_IP,
            )
            if retry_ip is not None:
                return retry_ip
            self._register_hits_global.append(now_mono)
            return None

    def check_authorize_rate_limit(self, client_ip: str) -> int | None:
        """校验授权页 GET 速率，超限时返回建议重试秒数。"""
        clean_ip = (client_ip or "").strip() or "unknown"
        with self._lock:
            return self._consume_rate_limit_locked(
                buckets=self._authorize_hits_by_ip,
                client_ip=clean_ip,
                window_s=_AUTHORIZE_WINDOW_S,
                max_hits=_AUTHORIZE_MAX_PER_IP,
            )

    def _drop_token_locked(self, token_key: str) -> None:
        old_meta = self._tokens.pop(token_key, None)
        self._verifier.revoke_opaque_token_hash(token_key)
        if isinstance(old_meta, Mapping):
            old_rt = _valid_refresh_hash(old_meta.get("refresh_token_hash"))
            if old_rt and self._refresh_index.get(old_rt) == token_key:
                self._refresh_index.pop(old_rt, None)

    def _evict_inactive_client_locked(self, now: int) -> bool:
        """淘汰最早一个未持有活跃令牌或授权码的客户端，严禁驱逐已授权合法客户端。"""
        protected: set[str] = set()
        now_f = float(now)
        for tok_key, tmeta in self._tokens.items():
            if not isinstance(tmeta, Mapping):
                continue
            exp = _safe_timestamp_int(tmeta.get("expires_at"))
            rt_exp = _safe_timestamp_int(tmeta.get("refresh_expires_at"))
            access_revoked = bool(tmeta.get("access_token_revoked")) or tok_key.startswith(
                "revoked_"
            )
            if "scope" in tmeta and not _normalize_granted_scope(tmeta.get("scope")):
                continue
            access_active = exp is not None and exp > now and not access_revoked
            refresh_active = (
                rt_exp is not None
                and rt_exp > now
                and bool(_valid_refresh_hash(tmeta.get("refresh_token_hash")))
            )
            if access_active or refresh_active:
                cid = str(tmeta.get("client_id") or "")
                if cid:
                    protected.add(cid)
        for cmeta in self._auth_codes.values():
            if not isinstance(cmeta, Mapping):
                continue
            c_exp = _safe_timestamp_float(cmeta.get("expires_at"))
            if (
                c_exp is not None
                and c_exp >= now_f
                and ("scope" not in cmeta or bool(_normalize_granted_scope(cmeta.get("scope"))))
            ):
                cid = str(cmeta.get("client_id") or "")
                if cid:
                    protected.add(cid)
        for cid in list(self._clients.keys()):
            if cid not in protected:
                self._clients.pop(cid, None)
                return True
        return False

    def register_client(
        self,
        payload: Mapping[str, Any],
        *,
        lang: str = "zh-CN",
        client_ip: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if client_ip is not None:
            retry_after = self.check_register_rate_limit(client_ip)
            if retry_after is not None:
                return 429, {
                    "error": "rate_limit_exceeded",
                    "error_description": (
                        f"Too many registration requests; retry after {retry_after}s"
                    ),
                    "retry_after": retry_after,
                }
        raw_uris = payload.get("redirect_uris")
        if not isinstance(raw_uris, list) or not raw_uris:
            return 400, {
                "error": "invalid_redirect_uri",
                "error_description": t("oauth.error.redirect_uris_empty", lang=lang),
            }
        clean_uris: list[str] = []
        for raw_u in raw_uris:
            if not isinstance(raw_u, str) or not _is_allowed_redirect_uri(raw_u):
                return 400, {
                    "error": "invalid_redirect_uri",
                    "error_description": t("oauth.error.redirect_uri_not_allowed", lang=lang),
                }
            if raw_u.strip() not in clean_uris:
                clean_uris.append(raw_u.strip())

        default_client_name = t("oauth.default_client_name", lang=lang)
        client_name = (
            str(payload.get("client_name") or default_client_name).strip()[:96]
            or default_client_name
        )
        auth_method = str(payload.get("token_endpoint_auth_method") or "none").strip()
        if auth_method not in {"none", "client_secret_post", "client_secret_basic"}:
            auth_method = "none"

        client_id = f"bb_oauth_{secrets.token_urlsafe(18)}"
        client_secret = ""
        secret_hash = ""
        if auth_method != "none":
            client_secret = f"bb_ocs_{secrets.token_urlsafe(24)}"
            secret_hash = _sha256_hex(client_secret)

        now = int(time.time())
        record = {
            "client_id": client_id,
            "client_name": client_name,
            "redirect_uris": clean_uris,
            "token_endpoint_auth_method": auth_method,
            "client_secret_hash": secret_hash,
            "created_at": now,
        }
        with self._lock:
            while len(self._clients) >= _MAX_REGISTERED_CLIENTS:
                if not self._evict_inactive_client_locked(now):
                    return 429, {
                        "error": "too_many_clients",
                        "error_description": (
                            "Registered client capacity is full with active authorized clients"
                        ),
                        "retry_after": 60,
                    }
            self._clients[client_id] = record
            self._persist_locked()

        self._audit(
            "mcp.oauth.register",
            {"client_id": client_id, "client_name": client_name, "redirect_count": len(clean_uris)},
            f"MCP OAuth 动态注册客户端：{client_name}",
        )
        resp: dict[str, Any] = {
            "client_id": client_id,
            "client_id_issued_at": now,
            "client_name": client_name,
            "redirect_uris": clean_uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": auth_method,
        }
        if client_secret:
            resp["client_secret"] = client_secret
            resp["client_secret_expires_at"] = 0
        return 201, resp

    def get_client(self, client_id: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self._clients.get(client_id)
            return dict(rec) if rec is not None else None

    def issue_csrf(self, client_ip: str = "") -> str | None:
        now = time.time()
        clean_ip = (client_ip or "").strip()
        tok = secrets.token_urlsafe(24)
        with self._lock:
            expired = [k for k, (exp, _ip) in self._csrf_tokens.items() if exp < now]
            for k in expired:
                self._csrf_tokens.pop(k, None)
            if clean_ip:
                same_ip_keys = [k for k, (_exp, ip) in self._csrf_tokens.items() if ip == clean_ip]
                while len(same_ip_keys) >= _MAX_CSRF_PER_IP:
                    self._csrf_tokens.pop(same_ip_keys.pop(0), None)
            while len(self._csrf_tokens) >= _MAX_PENDING_CSRF:
                if clean_ip:
                    victim = next(
                        (k for k, (_exp, ip) in self._csrf_tokens.items() if ip == clean_ip),
                        None,
                    )
                    if victim is None:
                        return None
                    self._csrf_tokens.pop(victim, None)
                else:
                    return None
            self._csrf_tokens[tok] = (now + _CSRF_TTL_S, clean_ip)
        return tok

    def consume_csrf(self, token: str) -> bool:
        now = time.time()
        with self._lock:
            entry = self._csrf_tokens.pop(token, None)
            return entry is not None and entry[0] >= now

    def list_bot_options(self, *, lang: str = "zh-CN") -> tuple[list[tuple[str, str]], str]:
        """收集当前中枢已加载 Bot 列表，并自动推选最匹配的默认绑定身份。"""
        resolved_lang = normalize_lang(lang, default="zh-CN")
        options: list[tuple[str, str]] = []
        seen: set[str] = set()
        default_bot = ""
        c_handle = getattr(self._runtime, "console_handle", None)
        if c_handle is not None:
            try:
                cards = c_handle.orchestrator.list_bot_cards(lang=resolved_lang)
                default_bot = str(cards.get("default_bot_id") or "")
                for item in cards.get("bots") or []:
                    bid = str(item.get("bot_id") or "").strip()
                    if not bid or bid in seen:
                        continue
                    if item.get("enabled"):
                        seen.add(bid)
                        label = str(item.get("display_name") or bid)
                        if resolved_lang == "en" and _CJK_CHAR_RE.search(label):
                            label = _BUILTIN_BOT_EN_LABELS.get(bid, bid)
                        options.append((bid, label))
            except Exception:  # noqa: BLE001
                pass

        if not options:
            for bid in ("openai-dots-mcp", "grok-mcp", "chatgpt-mcp", "grok-bot"):
                options.append((bid, bid))
        if not default_bot or default_bot not in {o[0] for o in options}:
            for pref in ("openai-dots-mcp", "chatgpt-mcp", "grok-mcp", "grok-bot"):
                if pref in {o[0] for o in options}:
                    default_bot = pref
                    break
            else:
                default_bot = options[0][0]
        return options, default_bot

    def verify_console_admin(
        self, password: str, client_ip: str, *, lang: str = "zh-CN"
    ) -> tuple[bool, str]:
        c_handle = getattr(self._runtime, "console_handle", None)
        if c_handle is None or not c_handle.store.is_initialized():
            return False, t("oauth.error.console_not_initialized", lang=lang)
        try:
            c_handle.auth.check_rate_limit(client_ip, lang=lang)
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)
        if not verify_admin_password(password, c_handle.store.get_admin_password_hash()):
            c_handle.auth.record_login_failure(client_ip)
            return False, t("oauth.error.invalid_password", lang=lang)
        c_handle.auth.reset_login_failures(client_ip)
        return True, ""

    def create_authorization_code(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        bot_id: str,
        scope: str,
    ) -> str:
        granted_scope = _normalize_granted_scope(scope)
        if not granted_scope:
            raise ValueError("Authorization code scope must include at least one supported scope")
        now = time.time()
        code = f"bboc_{secrets.token_urlsafe(24)}"
        with self._lock:
            expired = [k for k, v in self._auth_codes.items() if v["expires_at"] < now]
            for k in expired:
                self._auth_codes.pop(k, None)
            while len(self._auth_codes) >= _MAX_PENDING_CODES:
                self._auth_codes.popitem(last=False)
            self._auth_codes[code] = {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": code_challenge,
                "bot_id": bot_id,
                "scope": granted_scope,
                "expires_at": now + _CODE_TTL_S,
            }
        self._audit(
            "mcp.oauth.authorize",
            {"client_id": client_id, "bot_id": bot_id},
            f"管理员批准 MCP OAuth 授权并绑定身份 {bot_id}",
        )
        return code

    def _authenticate_token_client(
        self,
        *,
        client_id: str,
        client_secret: str,
        lang: str = "zh-CN",
    ) -> tuple[dict[str, Any] | None, str | None]:
        client = self.get_client(client_id)
        if client is None:
            return None, t("oauth.error.unknown_client_id", lang=lang)
        method = str(client.get("token_endpoint_auth_method") or "none")
        if method != "none":
            expected_hash = str(client.get("client_secret_hash") or "")
            if not client_secret or not hmac.compare_digest(
                _sha256_hex(client_secret), expected_hash
            ):
                return None, t("oauth.error.invalid_client_secret", lang=lang)
        return client, None

    def _mint_token_pair_locked(
        self,
        *,
        client_id: str,
        bot_id: str,
        scope: str,
    ) -> dict[str, Any]:
        granted_scope = _normalize_granted_scope(scope)
        if not granted_scope:
            raise ValueError("Cannot mint token pair without a valid supported scope")
        now = int(time.time())
        access_token = f"bbdt_oauth_{secrets.token_urlsafe(32)}"
        refresh_token = f"bbrt_oauth_{secrets.token_urlsafe(32)}"
        access_hash = _sha256_hex(access_token)
        rt_hash = _sha256_hex(refresh_token)

        # 优先清理完全过期、或已撤销且无有效未过期刷新令牌的记录，避免误驱逐仍活跃的令牌
        expired_keys: list[str] = []
        for k, meta in self._tokens.items():
            if not isinstance(meta, Mapping):
                expired_keys.append(k)
                continue
            exp = _safe_timestamp_int(meta.get("expires_at"))
            rt_exp = _safe_timestamp_int(meta.get("refresh_expires_at"))
            access_revoked = bool(meta.get("access_token_revoked")) or k.startswith("revoked_")
            access_live = exp is not None and exp > now and not access_revoked
            refresh_live = (
                rt_exp is not None
                and rt_exp > now
                and bool(_valid_refresh_hash(meta.get("refresh_token_hash")))
            )
            if not access_live and not refresh_live:
                expired_keys.append(k)
        for k in expired_keys:
            self._drop_token_locked(k)

        # 容量仍满时优先清理携带空/无效 scope 的僵尸记录，防止挤掉合法活跃令牌
        if len(self._tokens) >= _MAX_ISSUED_TOKENS:
            zombie_keys = [
                k
                for k, meta in self._tokens.items()
                if isinstance(meta, Mapping)
                and "scope" in meta
                and not _normalize_granted_scope(meta.get("scope"))
            ]
            for k in zombie_keys:
                self._drop_token_locked(k)
                if len(self._tokens) < _MAX_ISSUED_TOKENS:
                    break

        while len(self._tokens) >= _MAX_ISSUED_TOKENS:
            old_key = next(iter(self._tokens))
            self._drop_token_locked(old_key)

        rec = {
            "client_id": client_id,
            "bot_id": bot_id,
            "scope": granted_scope,
            "issued_at": now,
            "expires_at": now + _ACCESS_TOKEN_TTL_S,
            "refresh_expires_at": now + _REFRESH_TOKEN_TTL_S,
            "refresh_token_hash": rt_hash,
        }
        self._tokens[access_hash] = rec
        self._refresh_index[rt_hash] = access_hash
        self._verifier.register_opaque_token_hash(
            access_hash,
            bot_id=bot_id,
            scope=granted_scope,
            ttl_s=_ACCESS_TOKEN_TTL_S,
        )
        self._persist_locked()

        return {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": _ACCESS_TOKEN_TTL_S,
            "refresh_token": refresh_token,
            "scope": granted_scope,
        }

    def exchange_token(
        self,
        *,
        grant_type: str,
        client_id: str,
        client_secret: str,
        code: str = "",
        redirect_uri: str = "",
        code_verifier: str = "",
        refresh_token: str = "",
        lang: str = "zh-CN",
    ) -> tuple[int, dict[str, Any]]:
        if grant_type == "authorization_code":
            if not code or not client_id or not code_verifier:
                return 400, {
                    "error": "invalid_request",
                    "error_description": t("oauth.error.missing_code_params", lang=lang),
                }
            _client, auth_err = self._authenticate_token_client(
                client_id=client_id,
                client_secret=client_secret,
                lang=lang,
            )
            if auth_err is not None:
                return 401, {"error": "invalid_client", "error_description": auth_err}

            with self._lock:
                code_rec = self._auth_codes.pop(code, None)
            if code_rec is None or code_rec["expires_at"] < time.time():
                return 400, {
                    "error": "invalid_grant",
                    "error_description": t("oauth.error.invalid_auth_code", lang=lang),
                }
            if code_rec["client_id"] != client_id:
                return 400, {
                    "error": "invalid_grant",
                    "error_description": t("oauth.error.client_id_mismatch", lang=lang),
                }
            if redirect_uri and code_rec["redirect_uri"] != redirect_uri:
                return 400, {
                    "error": "invalid_grant",
                    "error_description": t("oauth.error.redirect_uri_mismatch", lang=lang),
                }

            try:
                computed = _pkce_s256_challenge(code_verifier)
            except UnicodeEncodeError:
                return 400, {
                    "error": "invalid_grant",
                    "error_description": t("oauth.error.invalid_pkce_format", lang=lang),
                }
            if not hmac.compare_digest(computed, str(code_rec["code_challenge"])):
                return 400, {
                    "error": "invalid_grant",
                    "error_description": t("oauth.error.pkce_verify_failed", lang=lang),
                }

            granted_scope = _normalize_granted_scope(code_rec.get("scope"))
            if not granted_scope:
                return 400, {
                    "error": "invalid_scope",
                    "error_description": "Authorization code has no valid supported scope",
                }

            with self._lock:
                tok_resp = self._mint_token_pair_locked(
                    client_id=client_id,
                    bot_id=str(code_rec["bot_id"]),
                    scope=granted_scope,
                )
            self._audit(
                "mcp.oauth.token",
                {
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "bot_id": code_rec["bot_id"],
                },
                "通过 OAuth 2.1 PKCE 授权码签发物理 MCP 访问令牌",
            )
            return 200, tok_resp

        if grant_type == "refresh_token":
            if not refresh_token or not client_id:
                return 400, {
                    "error": "invalid_request",
                    "error_description": t("oauth.error.missing_refresh_params", lang=lang),
                }
            _client, auth_err = self._authenticate_token_client(
                client_id=client_id,
                client_secret=client_secret,
                lang=lang,
            )
            if auth_err is not None:
                return 401, {"error": "invalid_client", "error_description": auth_err}

            rt_hash = _sha256_hex(refresh_token)
            with self._lock:
                old_access_key = self._refresh_index.get(rt_hash)
                if old_access_key is None:
                    return 400, {
                        "error": "invalid_grant",
                        "error_description": t("oauth.error.invalid_refresh_token", lang=lang),
                    }
                old_rec = self._tokens.get(old_access_key)
                now_ts = int(time.time())
                rt_exp = (
                    _safe_timestamp_int(old_rec.get("refresh_expires_at"))
                    if isinstance(old_rec, Mapping)
                    else None
                )
                if old_rec is None or rt_exp is None or rt_exp <= now_ts:
                    self._refresh_index.pop(rt_hash, None)
                    self._drop_token_locked(old_access_key)
                    self._persist_locked()
                    return 400, {
                        "error": "invalid_grant",
                        "error_description": t("oauth.error.expired_refresh_token", lang=lang),
                    }
                # 确认 client_id 归属匹配后再消费并吊销旧令牌，避免误毁合法刷新令牌
                if old_rec.get("client_id") != client_id:
                    return 400, {
                        "error": "invalid_grant",
                        "error_description": t("oauth.error.client_id_mismatch", lang=lang),
                    }
                granted_scope = _normalize_granted_scope(old_rec.get("scope"))
                if not granted_scope:
                    return 400, {
                        "error": "invalid_scope",
                        "error_description": "Refresh token has no valid supported scope",
                    }
                self._refresh_index.pop(rt_hash, None)
                self._drop_token_locked(old_access_key)
                tok_resp = self._mint_token_pair_locked(
                    client_id=client_id,
                    bot_id=str(old_rec.get("bot_id") or "openai-dots-mcp"),
                    scope=granted_scope,
                )
            self._audit(
                "mcp.oauth.refresh",
                {
                    "grant_type": "refresh_token",
                    "client_id": client_id,
                    "bot_id": old_rec.get("bot_id"),
                },
                "轮转刷新 MCP OAuth 访问令牌",
            )
            return 200, tok_resp

        return 400, {
            "error": "unsupported_grant_type",
            "error_description": t(
                "oauth.error.unsupported_grant_type",
                lang=lang,
                grant_type=grant_type,
            ),
        }


def _extract_basic_auth(request: Request) -> tuple[str, str]:
    auth = (request.headers.get("authorization") or "").strip()
    if not auth.lower().startswith("basic "):
        return "", ""
    try:
        decoded = base64.b64decode(auth[6:].strip()).decode("utf-8")
        if ":" in decoded:
            cid, csec = decoded.split(":", 1)
            return cid, csec
    except Exception:  # noqa: BLE001
        pass
    return "", ""


def mount_mcp_oauth_to_fastapi(
    app: FastAPI,
    *,
    runtime: Any,
    token_verifier: JwtTokenVerifier,
) -> McpOAuthServer:
    """在 FastAPI 主应用上挂载标准 MCP OAuth 2.1 发现、动态注册、授权与发证端点。"""
    oauth = McpOAuthServer(runtime=runtime, token_verifier=token_verifier)
    cfg = runtime.config

    if getattr(cfg, "disable_public_endpoints", False):
        return oauth

    # 移除底层 MCPServer 注册的静态 0.0.0.0:8081 元数据路由，改由动态源地址元数据接管
    app.router.routes[:] = [
        r
        for r in app.router.routes
        if getattr(r, "path", None)
        not in {
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
            "/.well-known/oauth-protected-resource/mcp/channel",
            "/.well-known/oauth-authorization-server",
            "/.well-known/openid-configuration",
        }
    ]

    def _protected_resource_doc(request: Request, suffix: str = "/mcp") -> JSONResponse:
        origin = resolve_public_origin(request, runtime)
        return JSONResponse(
            status_code=200,
            content={
                "resource": f"{origin}{suffix}",
                "authorization_servers": [origin],
                "bearer_methods_supported": ["header"],
                "scopes_supported": list(_SUPPORTED_SCOPES),
            },
        )

    @app.get("/.well-known/oauth-protected-resource", include_in_schema=False)
    async def get_oauth_protected_resource_root(request: Request) -> JSONResponse:
        return _protected_resource_doc(request, "/mcp")

    @app.get("/.well-known/oauth-protected-resource/mcp", include_in_schema=False)
    async def get_oauth_protected_resource_mcp(request: Request) -> JSONResponse:
        return _protected_resource_doc(request, "/mcp")

    @app.get("/.well-known/oauth-protected-resource/mcp/channel", include_in_schema=False)
    async def get_oauth_protected_resource_channel(request: Request) -> JSONResponse:
        return _protected_resource_doc(request, "/mcp/channel")

    def _auth_server_doc(request: Request) -> JSONResponse:
        origin = resolve_public_origin(request, runtime)
        return JSONResponse(
            status_code=200,
            content={
                "issuer": origin,
                "authorization_endpoint": f"{origin}/oauth/authorize",
                "token_endpoint": f"{origin}/oauth/token",
                "registration_endpoint": f"{origin}/oauth/register",
                "response_types_supported": ["code"],
                "response_modes_supported": ["query"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": [
                    "none",
                    "client_secret_post",
                    "client_secret_basic",
                ],
                "scopes_supported": list(_SUPPORTED_SCOPES),
            },
        )

    @app.get("/.well-known/oauth-authorization-server", include_in_schema=False)
    async def get_oauth_authorization_server(request: Request) -> JSONResponse:
        return _auth_server_doc(request)

    @app.get("/.well-known/openid-configuration", include_in_schema=False)
    async def get_openid_configuration(request: Request) -> JSONResponse:
        return _auth_server_doc(request)

    @app.post("/oauth/register", include_in_schema=False)
    async def post_oauth_register(request: Request) -> JSONResponse:
        lang = resolve_request_lang(request)
        client_ip = extract_client_ip(request)
        retry_after = oauth.check_register_rate_limit(client_ip)
        if retry_after is not None:
            return JSONResponse(
                status_code=429,
                content={
                    "error": "rate_limit_exceeded",
                    "error_description": (
                        f"Too many registration requests; retry after {retry_after}s"
                    ),
                },
                headers={"Retry-After": str(retry_after)},
            )
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_client_metadata",
                    "error_description": t("oauth.error.invalid_json", lang=lang),
                },
            )
        if not isinstance(body, Mapping):
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_client_metadata",
                    "error_description": t("oauth.error.invalid_json_object", lang=lang),
                },
            )
        status_code, resp = oauth.register_client(body, lang=lang)
        headers = (
            {"Retry-After": str(resp["retry_after"])}
            if status_code == 429 and "retry_after" in resp
            else None
        )
        return JSONResponse(status_code=status_code, content=resp, headers=headers)

    @app.get("/oauth/authorize", include_in_schema=False)
    async def get_oauth_authorize(request: Request) -> Response:
        lang = resolve_request_lang(request)
        client_ip = extract_client_ip(request)
        retry_after = oauth.check_authorize_rate_limit(client_ip)
        if retry_after is not None:
            return JSONResponse(
                status_code=429,
                content={
                    "error": "rate_limit_exceeded",
                    "error_description": f"Too many authorize requests; retry after {retry_after}s",
                },
                headers={"Retry-After": str(retry_after)},
            )
        qp = request.query_params
        response_type = (qp.get("response_type") or "").strip()
        client_id = (qp.get("client_id") or "").strip()
        redirect_uri = (qp.get("redirect_uri") or "").strip()
        state = qp.get("state") or ""
        scope_omitted = "scope" not in qp
        raw_scope_param = qp.get("scope")
        code_challenge = (qp.get("code_challenge") or "").strip()
        code_challenge_method = (qp.get("code_challenge_method") or "").strip()

        client = oauth.get_client(client_id)
        if client is None or redirect_uri not in client["redirect_uris"]:
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_request",
                    "error_description": t("oauth.error.unknown_client_or_redirect", lang=lang),
                },
            )
        if response_type != "code":
            err_url = _append_query_params(
                redirect_uri, {"error": "unsupported_response_type", "state": state}
            )
            return RedirectResponse(url=err_url, status_code=302)
        if code_challenge_method != "S256" or len(code_challenge) < 32:
            err_url = _append_query_params(
                redirect_uri,
                {
                    "error": "invalid_request",
                    "error_description": "PKCE S256 required",
                    "state": state,
                },
            )
            return RedirectResponse(url=err_url, status_code=302)

        granted_scope = _normalize_granted_scope(raw_scope_param, allow_default=scope_omitted)
        if not granted_scope:
            err_url = _append_query_params(
                redirect_uri,
                {"error": "invalid_scope", "state": state},
            )
            return RedirectResponse(url=err_url, status_code=302)

        bot_options, default_bot = oauth.list_bot_options(lang=lang)
        csrf_tok = oauth.issue_csrf(client_ip=client_ip)
        if csrf_tok is None:
            return JSONResponse(
                status_code=429,
                content={
                    "error": "temporarily_unavailable",
                    "error_description": "Too many pending authorization requests; please retry",
                },
                headers={"Retry-After": "15"},
            )
        page = _render_authorize_html(
            client_name=str(client["client_name"]),
            redirect_host=urlparse(redirect_uri).netloc or redirect_uri,
            scope_display=granted_scope,
            bot_options=bot_options,
            selected_bot_id=default_bot,
            csrf_token=csrf_tok,
            hidden_fields={
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "state": state,
                "scope": granted_scope,
                "code_challenge": code_challenge,
                "code_challenge_method": code_challenge_method,
            },
            lang=lang,
            lang_switch_urls=_build_oauth_lang_switch_urls(qp),
        )
        return HTMLResponse(
            content=page,
            status_code=200,
            headers={
                "Cache-Control": "no-store",
                "X-Frame-Options": "DENY",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post("/oauth/authorize", include_in_schema=False)
    async def post_oauth_authorize(request: Request) -> Response:
        raw_body = (await request.body()).decode("utf-8", errors="ignore")
        form = dict(parse_qsl(raw_body, keep_blank_values=True))
        lang = resolve_request_lang(request, explicit_lang=form.get("lang"))
        client_id = form.get("client_id", "").strip()
        redirect_uri = form.get("redirect_uri", "").strip()
        state = form.get("state", "")
        code_challenge = form.get("code_challenge", "").strip()
        code_challenge_method = form.get("code_challenge_method", "").strip()
        csrf_token = form.get("csrf_token", "").strip()
        decision = form.get("decision", "").strip()
        admin_password = form.get("admin_password", "")
        bot_id = form.get("bot_id", "").strip()

        client = oauth.get_client(client_id)
        if client is None or redirect_uri not in client["redirect_uris"]:
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_request",
                    "error_description": t("oauth.error.invalid_client_or_redirect", lang=lang),
                },
            )
        if not oauth.consume_csrf(csrf_token):
            return JSONResponse(
                status_code=403,
                content={
                    "error": "invalid_request",
                    "error_description": t("oauth.error.csrf_invalid", lang=lang),
                },
            )
        if decision != "approve":
            logger.info(
                "OAuth 授权页收到拒绝决定 (client_id=%s, decision=%s)",
                client_id,
                decision or "empty",
            )
            return RedirectResponse(
                url=_append_query_params(redirect_uri, {"error": "access_denied", "state": state}),
                status_code=302,
            )

        if code_challenge_method != "S256" or len(code_challenge) < 32:
            return RedirectResponse(
                url=_append_query_params(
                    redirect_uri,
                    {
                        "error": "invalid_request",
                        "error_description": "PKCE S256 required",
                        "state": state,
                    },
                ),
                status_code=302,
            )

        bot_options, default_bot = oauth.list_bot_options(lang=lang)
        if not _SAFE_BOT_ID_RE.match(bot_id):
            bot_id = default_bot

        granted_scope = _normalize_granted_scope(form.get("scope"))
        if not granted_scope:
            return RedirectResponse(
                url=_append_query_params(redirect_uri, {"error": "invalid_scope", "state": state}),
                status_code=302,
            )

        client_ip = extract_client_ip(request)
        ok, err_msg = oauth.verify_console_admin(admin_password, client_ip, lang=lang)
        if not ok:
            logger.warning(
                "OAuth 授权页口令校验未通过 (client_id=%s, bot_id=%s)",
                client_id,
                bot_id,
            )
            new_csrf = oauth.issue_csrf(client_ip=client_ip)
            if new_csrf is None:
                return JSONResponse(
                    status_code=429,
                    content={
                        "error": "temporarily_unavailable",
                        "error_description": (
                            "Too many pending authorization requests; please retry"
                        ),
                    },
                    headers={"Retry-After": "15"},
                )
            switch_params = {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "state": state,
                "scope": granted_scope,
                "code_challenge": code_challenge,
                "code_challenge_method": code_challenge_method,
            }
            page = _render_authorize_html(
                client_name=str(client["client_name"]),
                redirect_host=urlparse(redirect_uri).netloc or redirect_uri,
                scope_display=granted_scope,
                bot_options=bot_options,
                selected_bot_id=bot_id,
                csrf_token=new_csrf,
                hidden_fields={
                    "client_id": client_id,
                    "redirect_uri": redirect_uri,
                    "state": state,
                    "scope": granted_scope,
                    "code_challenge": code_challenge,
                    "code_challenge_method": code_challenge_method,
                },
                error_message=err_msg,
                lang=lang,
                lang_switch_urls=_build_oauth_lang_switch_urls(switch_params),
            )
            return HTMLResponse(
                content=page,
                status_code=401,
                headers={
                    "Cache-Control": "no-store",
                    "X-Frame-Options": "DENY",
                    "X-Content-Type-Options": "nosniff",
                },
            )

        code = oauth.create_authorization_code(
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            bot_id=bot_id,
            scope=granted_scope,
        )
        logger.info(
            "OAuth 授权已签发授权码并重定向回客户端 (client_id=%s, bot_id=%s)",
            client_id,
            bot_id,
        )
        return RedirectResponse(
            url=_append_query_params(redirect_uri, {"code": code, "state": state}),
            status_code=302,
        )

    @app.post("/oauth/token", include_in_schema=False)
    async def post_oauth_token(request: Request) -> JSONResponse:
        lang = resolve_request_lang(request)
        ctype = (request.headers.get("content-type") or "").lower()
        params: dict[str, str] = {}
        if "application/json" in ctype:
            try:
                raw_json = await request.json()
                if isinstance(raw_json, Mapping):
                    params = {str(k): str(v) for k, v in raw_json.items() if v is not None}
            except Exception:  # noqa: BLE001
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "invalid_request",
                        "error_description": t("oauth.error.invalid_json_token_request", lang=lang),
                    },
                )
        else:
            raw_body = (await request.body()).decode("utf-8", errors="ignore")
            params = dict(parse_qsl(raw_body, keep_blank_values=True))

        basic_id, basic_secret = _extract_basic_auth(request)
        client_id = (params.get("client_id") or basic_id or "").strip()
        client_secret = params.get("client_secret") or basic_secret or ""

        status_code, body = oauth.exchange_token(
            grant_type=(params.get("grant_type") or "").strip(),
            client_id=client_id,
            client_secret=client_secret,
            code=(params.get("code") or "").strip(),
            redirect_uri=(params.get("redirect_uri") or "").strip(),
            code_verifier=(params.get("code_verifier") or "").strip(),
            refresh_token=(params.get("refresh_token") or "").strip(),
            lang=lang,
        )
        return JSONResponse(
            status_code=status_code,
            content=body,
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )

    app.state.mcp_oauth_server = oauth
    return oauth


__all__ = ["McpOAuthServer", "mount_mcp_oauth_to_fastapi", "resolve_public_origin"]
