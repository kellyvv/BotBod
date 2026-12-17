"""BotBod 安全策略引擎与一次性交互令牌防重放门控（F10）。"""

from __future__ import annotations

import logging
import math
import posixpath
import re
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Sequence
from enum import StrEnum
from typing import Any
from urllib.parse import unquote

from pydantic import BaseModel, ConfigDict, Field

from botbod_hub.config import HubConfig
from botbod_hub.security.errors import (
    AuditLedgerError,
    InternalSecurityErrorCode,
    McpStandardErrorCode,
    SecurityPolicyError,
)
from botbod_hub.security.ledger import AuditLedgerProtocol

logger = logging.getLogger(__name__)

_UUID4_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-4[0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$"
)

# 严禁远程静默开麦的命令黑名单与参数禁用键名集合
_FORBIDDEN_MIC_COMMANDS: frozenset[str] = frozenset(
    {
        "mic.open",
        "audio.capture_remote",
        "system.open_mic",
        "remote_mic",
        "mic_gate.bypass",
    }
)
_FORBIDDEN_MIC_PARAM_KEYS: frozenset[str] = frozenset(
    {
        "open_mic",
        "listen_after",
        "enable_mic",
        "auto_listen",
        "bypass_mic_gate",
        "remote_mic",
    }
)

# 上游 command_guard 危险系统路径与指令参考基线
_SENSITIVE_PATH_PREFIXES: tuple[str, ...] = (
    "/etc/shadow",
    "/etc/sudoers",
    "/etc/sudoers.d",
    "/etc/passwd",
    "/root",
    "/var/lib/botbod/secrets",
    "/windows/system32/config/sam",
    "/windows/system32/config/system",
    "/windows/system32/config/security",
    "/windows/system32/config/software",
    "/windows/system32/config/default",
    "/windows/repair/sam",
    "/windows/repair/system",
    "/windows/repair/security",
)
_WINDOWS_SENSITIVE_SUBPATH_RE = re.compile(
    r"(?:^|/)(?:windows/(?:system32/config|repair)|system32/config)/"
    r"(?:sam|system|security|software|default)(?:/|$)",
    re.IGNORECASE,
)
_UNIX_SENSITIVE_SUBPATH_RE = re.compile(
    r"(?:^|/)etc/(?:shadow|sudoers|sudoers\.d|passwd)(?:/|$)",
    re.IGNORECASE,
)
_LOCAL_LOOPBACK_HOSTS: frozenset[str] = frozenset(
    {
        "localhost",
        "localhost.",
        "127.0.0.1",
        "0.0.0.0",
        "[::1]",
        "::1",
        "2130706433",
    }
)
_WINDOWS_ADMIN_SHARE_RE = re.compile(
    r"^(?:[a-z]\$|admin\$|ipc\$|print\$)$",
    re.IGNORECASE,
)
_SYSTEM_WRITE_PREFIXES: tuple[str, ...] = (
    "/etc/",
    "/root/",
    "/usr/",
    "/opt/",
    "/bin/",
    "/sbin/",
)
_CMD_TOKEN_SPLIT_RE = re.compile(r"[;|&()`$<>{},\s]+")
_DEVICE_TARGETED_COMMANDS: frozenset[str] = frozenset(
    {
        "botbod_speak",
        "botbod_show_card",
        "botbod_show_image",
        "botbod_clear_display",
        "botbod_clock_control",
        "botbod_set_wardrobe",
        "botbod_ask_approval",
        "botbod_capture_snapshot",
        "botbod_read_sensors",
    }
)


class RuleAction(StrEnum):
    """单层或最终策略动作枚举。"""

    ALLOW = "allow"
    CONFIRM = "confirm"
    BLOCK = "block"


class ScopeStatus(StrEnum):
    """第二层作用域校验状态枚举。"""

    ALLOW = "allow"
    CONFIRM = "confirm"
    BLOCK = "block"
    NOT_EVALUATED = "not_evaluated"
    ERROR = "error"


class DevicePolicyState(BaseModel):
    """参与策略评估的设备实时安全与能力快照。"""

    model_config = ConfigDict(frozen=True)

    node_id: str = Field(min_length=1, max_length=128)
    online: bool = True
    dnd_active: bool = False
    screen_locked: bool = False
    has_camera: bool = False
    camera_authorized: bool = False
    sensors: tuple[str, ...] = ()
    allowed_bots: tuple[str, ...] = ()
    allowed_bots_restricted: bool = False


class PolicyContext(BaseModel):
    """传入 PolicyEngine.evaluate 的操作上下文。"""

    command: str = Field(min_length=1, max_length=128)
    node_id: str | None = None
    bot_id: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    device: DevicePolicyState | None = None
    user_request: str | None = None
    interaction_id: str | None = None
    nonce_token: str | None = None
    require_interaction_consume: bool = False


class PolicyDecision(BaseModel):
    """策略引擎双层裁决输出模型。"""

    model_config = ConfigDict(frozen=True)

    allowed: bool
    action: RuleAction
    layer1: RuleAction
    layer2: ScopeStatus
    reason: str
    internal_code: InternalSecurityErrorCode | None = None
    mcp_code: McpStandardErrorCode | None = None
    applied_params: dict[str, Any] = Field(default_factory=dict)
    audit_entry_hash: str | None = None


class ReplayGuard:
    """线程安全的 UUIDv4 一次性 interaction_id 与 nonce_token 防重放守卫。"""

    def __init__(self, *, max_entries: int = 65536, ttl_seconds: float = 3600.0) -> None:
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries <= 0:
            raise ValueError(f"max_entries 必须为大于 0 的整数: {max_entries!r}")
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)):
            raise ValueError(f"ttl_seconds 必须为数值: {ttl_seconds!r}")
        ttl_val = float(ttl_seconds)
        if not math.isfinite(ttl_val) or ttl_val <= 0.0:
            raise ValueError(f"ttl_seconds 必须为大于 0 的有限浮点数: {ttl_seconds!r}")
        self._max_entries = max(128, max_entries)
        self._ttl_seconds = max(1.0, ttl_val)
        self._lock = threading.Lock()
        self._interactions: OrderedDict[str, float] = OrderedDict()
        self._nonces: OrderedDict[str, float] = OrderedDict()

    @staticmethod
    def is_uuid4(value: str) -> bool:
        """校验字符串是否为严格 UUIDv4 格式。"""
        return isinstance(value, str) and bool(_UUID4_RE.fullmatch(value.strip()))

    def _evict_expired_and_overflow(self, store: OrderedDict[str, float], now: float) -> None:
        cutoff = now - self._ttl_seconds
        overflow_evicted = False
        while store:
            _, ts = next(iter(store.items()))
            if ts < cutoff:
                store.popitem(last=False)
                continue
            if len(store) >= self._max_entries:
                store.popitem(last=False)
                overflow_evicted = True
                continue
            break
        if overflow_evicted:
            logger.warning(
                "ReplayGuard 容量达到上限 (%d)，已提前驱逐未过期防重放条目",
                self._max_entries,
            )

    def has_consumed_interaction(self, interaction_id: str) -> bool:
        """只读检查 interaction_id 是否已被消费过。"""
        if not isinstance(interaction_id, str):
            return False
        normalized = interaction_id.strip().lower()
        with self._lock:
            now = time.monotonic()
            ts = self._interactions.get(normalized)
            if ts is None:
                return False
            if now - ts > self._ttl_seconds:
                self._interactions.pop(normalized, None)
                return False
            return True

    def consume_interaction(self, interaction_id: str) -> None:
        """校验并一次性消费 UUIDv4 interaction_id，重复消费即抛 REPLAY_DETECTED。"""
        if not self.is_uuid4(interaction_id):
            raise SecurityPolicyError(
                InternalSecurityErrorCode.POLICY_BLOCKED,
                f"interaction_id 必须为合法 UUIDv4 格式: {interaction_id!r}",
            )
        normalized = interaction_id.strip().lower()
        with self._lock:
            now = time.monotonic()
            prev_ts = self._interactions.get(normalized)
            if prev_ts is not None and (now - prev_ts) <= self._ttl_seconds:
                raise SecurityPolicyError(
                    InternalSecurityErrorCode.REPLAY_DETECTED,
                    f"检测到 interaction_id 重放攻击: {normalized}",
                )
            self._evict_expired_and_overflow(self._interactions, now)
            self._interactions[normalized] = now
            self._interactions.move_to_end(normalized)

    def has_consumed_nonce(self, nonce_token: str) -> bool:
        """只读检查 nonce_token 是否已被消费过。"""
        if not isinstance(nonce_token, str):
            return False
        normalized = nonce_token.strip()
        with self._lock:
            now = time.monotonic()
            ts = self._nonces.get(normalized)
            if ts is None:
                return False
            if now - ts > self._ttl_seconds:
                self._nonces.pop(normalized, None)
                return False
            return True

    def consume_nonce(self, nonce_token: str) -> None:
        """校验并一次性消费 nonce_token，重复消费即抛 REPLAY_DETECTED。"""
        if not isinstance(nonce_token, str) or len(nonce_token.strip()) < 16:
            raise SecurityPolicyError(
                InternalSecurityErrorCode.POLICY_BLOCKED,
                "nonce_token 缺失或长度不足",
            )
        normalized = nonce_token.strip()
        with self._lock:
            now = time.monotonic()
            prev_ts = self._nonces.get(normalized)
            if prev_ts is not None and (now - prev_ts) <= self._ttl_seconds:
                raise SecurityPolicyError(
                    InternalSecurityErrorCode.REPLAY_DETECTED,
                    "检测到 nonce_token 重放攻击",
                )
            self._evict_expired_and_overflow(self._nonces, now)
            self._nonces[normalized] = now
            self._nonces.move_to_end(normalized)


def _normalize_command(raw_command: str) -> str:
    """统一剥离首尾空白并转为小写规范命令名。"""
    return raw_command.strip().lower()


_ANSI_SIMPLE_ESCAPES: dict[str, str] = {
    "a": "\a",
    "b": "\b",
    "e": "\x1b",
    "E": "\x1b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "\\": "\\",
    "'": "'",
    '"': '"',
    "?": "?",
}


def _decode_ansi_c_escape(text: str, slash_idx: int) -> tuple[str, int]:
    """解码 ANSI-C 单引号（$'...'）内的转义序列，返回（解码字符，下一索引）。"""
    n = len(text)
    if slash_idx + 1 >= n:
        return "\\", slash_idx + 1
    esc = text[slash_idx + 1]
    if esc in _ANSI_SIMPLE_ESCAPES:
        return _ANSI_SIMPLE_ESCAPES[esc], slash_idx + 2
    if esc in {"x", "X"}:
        j = slash_idx + 2
        hex_chars: list[str] = []
        while j < n and len(hex_chars) < 2 and text[j] in "0123456789abcdefABCDEF":
            hex_chars.append(text[j])
            j += 1
        if hex_chars:
            return chr(int("".join(hex_chars), 16)), j
        return esc, slash_idx + 2
    if esc in {"u", "U"}:
        max_len = 4 if esc == "u" else 8
        j = slash_idx + 2
        hex_chars = []
        while j < n and len(hex_chars) < max_len and text[j] in "0123456789abcdefABCDEF":
            hex_chars.append(text[j])
            j += 1
        if hex_chars:
            codepoint = int("".join(hex_chars), 16)
            if 0 <= codepoint <= 0x10FFFF:
                return chr(codepoint), j
        return esc, slash_idx + 2
    if esc in "01234567":
        j = slash_idx + 1
        oct_chars: list[str] = []
        while j < n and len(oct_chars) < 3 and text[j] in "01234567":
            oct_chars.append(text[j])
            j += 1
        return chr(int("".join(oct_chars), 8) & 0xFF), j
    if esc == "c" and slash_idx + 2 < n:
        ctrl_ch = text[slash_idx + 2]
        return chr(ord(ctrl_ch.upper()) & 0x1F), slash_idx + 3
    if esc in {"\n", "\r"}:
        # ANSI-C 引号内反斜杠紧邻物理换行并非有效转义，保留反斜杠与换行供后续层按 POSIX 解析
        return "\\" + esc, slash_idx + 2
    return esc, slash_idx + 2


def _strip_posix_line_continuations(text: str) -> str:
    """在 POSIX 非单引号态词法前消去反斜杠行续接，严格保留单引号与 $'...' 内部字面。"""
    out: list[str] = []
    in_single = False
    in_ansi_single = False
    in_double = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_ansi_single:
            if ch == "'":
                in_ansi_single = False
                out.append(ch)
                i += 1
            elif ch == "\\" and i + 1 < n:
                out.append(ch)
                out.append(text[i + 1])
                i += 2
            else:
                out.append(ch)
                i += 1
        elif in_single:
            if ch == "'":
                in_single = False
            out.append(ch)
            i += 1
        elif in_double:
            if ch == '"':
                in_double = False
                out.append(ch)
                i += 1
            elif ch == "\\" and i + 1 < n:
                if text[i + 1] == "\n":
                    i += 2
                elif text[i + 1] == "\r" and i + 2 < n and text[i + 2] == "\n":
                    i += 3
                else:
                    out.append(ch)
                    out.append(text[i + 1])
                    i += 2
            else:
                out.append(ch)
                i += 1
        else:
            if ch == "$":
                look = i + 1
                while look + 1 < n and text[look] == "\\":
                    if text[look + 1] == "\n":
                        look += 2
                    elif text[look + 1] == "\r" and look + 2 < n and text[look + 2] == "\n":
                        look += 3
                    else:
                        break
                if look < n and text[look] == "'":
                    in_ansi_single = True
                    out.append("$'")
                    i = look + 1
                    continue
                if look < n and text[look] == '"':
                    in_double = True
                    out.append('$"')
                    i = look + 1
                    continue
                out.append(ch)
                i += 1
            elif ch == "'":
                in_single = True
                out.append(ch)
                i += 1
            elif ch == '"':
                in_double = True
                out.append(ch)
                i += 1
            elif ch == "\\" and i + 1 < n:
                if text[i + 1] == "\n":
                    i += 2
                elif text[i + 1] == "\r" and i + 2 < n and text[i + 2] == "\n":
                    i += 3
                else:
                    out.append(ch)
                    out.append(text[i + 1])
                    i += 2
            else:
                out.append(ch)
                i += 1
    return "".join(out)


def _fold_shell_quotes_and_escapes(text: str) -> str:
    """按 Shell 引号（含 $'...' 与 $"..."）及反斜杠语义折叠拼接字符。"""
    text = _strip_posix_line_continuations(text)
    out: list[str] = []
    in_single = False
    in_ansi_single = False
    in_double = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_ansi_single:
            if ch == "'":
                in_ansi_single = False
                i += 1
            elif ch == "\\":
                decoded, i = _decode_ansi_c_escape(text, i)
                out.append(decoded)
            else:
                out.append(ch)
                i += 1
        elif in_single:
            if ch == "'":
                in_single = False
            else:
                out.append(ch)
            i += 1
        elif in_double:
            if ch == '"':
                in_double = False
                i += 1
            elif ch == "\\" and i + 1 < n:
                if text[i + 1] == "\n":
                    # POSIX 双引号内反斜杠紧邻换行符构成行续接，词法阶段直接消去
                    i += 2
                elif text[i + 1] == "\r" and i + 2 < n and text[i + 2] == "\n":
                    i += 3
                else:
                    out.append(text[i + 1])
                    i += 2
            else:
                out.append(ch)
                i += 1
        else:
            if ch == "$" and i + 1 < n and text[i + 1] == "'":
                in_ansi_single = True
                i += 2
            elif ch == "$" and i + 1 < n and text[i + 1] == '"':
                in_double = True
                i += 2
            elif ch == "'":
                in_single = True
                i += 1
            elif ch == '"':
                in_double = True
                i += 1
            elif ch == "\\" and i + 1 < n:
                if text[i + 1] == "\n":
                    # POSIX 默认态反斜杠紧邻换行符构成行续接，直接粘合前后字符
                    i += 2
                elif text[i + 1] == "\r" and i + 2 < n and text[i + 2] == "\n":
                    i += 3
                else:
                    out.append(text[i + 1])
                    i += 2
            else:
                out.append(ch)
                i += 1
    return "".join(out)


def _contains_sudo_invocation(cmd_text: str) -> bool:
    """识别含空白、路径前缀、引号拼接、反斜杠转义或分隔符包裹的 sudo 特权命令调用。"""
    stripped = cmd_text.strip()
    if not stripped:
        return False
    # 循环折叠至收敛（上限 4 轮），确保内层解码出的行续接先整串粘合再切词
    folded = stripped
    for _ in range(4):
        next_folded = _fold_shell_quotes_and_escapes(folded)
        if next_folded == folded:
            break
        folded = next_folded
    folded = folded.lower()
    if "sudo" in folded.split() or folded.startswith("sudo "):
        return True
    for raw_token in _CMD_TOKEN_SPLIT_RE.split(folded):
        if not raw_token:
            continue
        token = raw_token
        for _ in range(2):
            next_token = _fold_shell_quotes_and_escapes(token).lower()
            if next_token == token:
                break
            token = next_token
        cleaned = token.rstrip("/")
        if not cleaned:
            continue
        if posixpath.basename(cleaned) == "sudo":
            return True
    return False


# 兼容 RFC 8089 file://localhost/、file:/// 与单斜杠 file:/ 本地文件 URI（保留后续根斜杠）
_FILE_URI_PREFIX_RE = re.compile(
    r"^file:(?://(?:(?:localhost|127\.0\.0\.1|\[::1\])(?=/|$))?|(?=/))",
    re.IGNORECASE,
)
_WINDOWS_DRIVE_PREFIX_RE = re.compile(r"^/?[A-Za-z]:")


def _unquote_path_iteratively(raw_path: str, *, max_rounds: int = 8) -> tuple[str, bool]:
    """循环执行 URL 百分号解码直至不再变化，防止单重或多重编码绕过路径校验。"""
    current = raw_path
    for _ in range(max_rounds):
        decoded = unquote(current)
        if decoded == current:
            return current, True
        current = decoded
    return current, unquote(current) == current


def _is_loopback_host(host: str) -> bool:
    """判断主机名是否为常见本地回环或特殊全零地址变体。"""
    lowered = host.strip().lower()
    if lowered in _LOCAL_LOOPBACK_HOSTS:
        return True
    return lowered.startswith("127.")


def _check_unc_or_loopback_share(path_str: str) -> str | None:
    """识别并拦截 Windows UNC 路径、混合斜杠共享、设备命名空间与本地回环网络共享访问。"""
    stripped = path_str.strip()
    if stripped.startswith(("\\\\", "/\\", "\\/")):
        rest = stripped[2:].replace("\\", "/")
        parts = rest.split("/")
        host = parts[0].strip().lower() if parts else ""
        if not host or host in {"?", "."}:
            return f"禁止访问 Windows 设备命名空间或非法 UNC 路径: {path_str}"
        if _is_loopback_host(host):
            return f"禁止访问本地回环 UNC 共享路径: {path_str}"
        return f"禁止访问远程 UNC 网络共享路径: {path_str}"
    if stripped.startswith("//"):
        rest = stripped[2:].replace("\\", "/")
        parts = rest.split("/")
        host = parts[0].strip().lower() if parts else ""
        if host:
            if host in {"?", "."}:
                return f"禁止访问 Windows 设备命名空间或非法 UNC 路径: {path_str}"
            if _is_loopback_host(host):
                return f"禁止访问本地回环网络共享路径: {path_str}"
            if len(parts) >= 2 and _WINDOWS_ADMIN_SHARE_RE.fullmatch(parts[1].strip()):
                return f"禁止访问 Windows 管理共享路径: {path_str}"
            return f"禁止访问远程 UNC 或双斜杠网络共享路径: {path_str}"
    return None


def _extract_file_uri_host(raw_path: str) -> str | None:
    """提取 file:// URI 主机段（file:/// 与 file:/ 返回空串，非 file URI 返回 None）。"""
    stripped = raw_path.strip()
    lowered = stripped.lower()
    if lowered.startswith("file://"):
        rest = stripped[7:].replace("\\", "/")
        slash_idx = rest.find("/")
        return rest if slash_idx == -1 else rest[:slash_idx]
    if lowered.startswith(("file:/", "file:\\")):
        return ""
    return None


def _validate_file_uri_safety(path_str: str) -> str | None:
    """校验 file: URI 协议格式、主机段及剥离协议前缀后的多斜杠/混合斜杠 UNC 变体。"""
    lowered = path_str.lower()
    if not lowered.startswith("file:"):
        return None
    if not lowered.startswith(("file:/", "file:\\")):
        return f"禁止使用非规范 file URI: {path_str}"
    if lowered.startswith("file://"):
        after_double_slash = path_str[7:]
        if not after_double_slash:
            return f"file URI 缺少目标路径: {path_str}"
        if after_double_slash[0] not in {"/", "\\"}:
            uri_host = _extract_file_uri_host(path_str)
            if uri_host is not None:
                host_lower = uri_host.lower()
                if host_lower not in {"", "localhost", "127.0.0.1", "[::1]"}:
                    return f"禁止访问非本地主机 file URI: {path_str}"
                rest_after_host = after_double_slash[len(uri_host) :].replace("\\", "/").lstrip("/")
                first_seg = rest_after_host.split("/", 1)[0].strip() if rest_after_host else ""
                if first_seg and _WINDOWS_ADMIN_SHARE_RE.fullmatch(first_seg):
                    return f"禁止访问本地回环管理共享 file URI: {path_str}"
            return None
        if after_double_slash.startswith(("\\\\", "/\\", "\\/", "//")):
            return _check_unc_or_loopback_share(after_double_slash)
        return None
    # 单斜杠 file:/ 或 file:\ 情况：若紧跟多斜杠或反斜杠（如 file:/\127.0.0.1\...）同样拦截
    after_single_scheme = path_str[5:]
    if after_single_scheme.startswith(("\\\\", "/\\", "\\/", "//")):
        return _check_unc_or_loopback_share(after_single_scheme)
    return None


def _normalize_posix_path(raw_path: str) -> str:
    """剥离 URI 与盘符前缀、折叠斜杠并使用 posixpath.normpath 消除路径穿越。"""
    stripped = raw_path.strip()
    if not stripped:
        return ""
    slashed = stripped.replace("\\", "/")
    slashed = _FILE_URI_PREFIX_RE.sub("", slashed)
    slashed = _WINDOWS_DRIVE_PREFIX_RE.sub("", slashed)
    if not slashed:
        return ""
    collapsed = re.sub(r"/+", "/", slashed)
    normalized = posixpath.normpath(collapsed)
    return re.sub(r"^/+", "/", normalized)


def _anchor_path_for_security_check(norm_path: str) -> str:
    """将绝对或相对（含前导 ../）路径锚定为以 / 开头的规范路径，供静态安全校验使用。"""
    if not norm_path:
        return ""
    rel = norm_path.lstrip("/")
    while rel == ".." or rel.startswith("../"):
        rel = rel[3:] if rel.startswith("../") else ""
    if rel == ".":
        rel = ""
    return f"/{rel}" if rel else "/"


def _is_sensitive_target_path(norm_path: str) -> bool:
    """判断规范路径（绝对、相对、前导 ./ 或 ../ 穿越）是否命中敏感凭据目标。"""
    anchored = _anchor_path_for_security_check(norm_path).lower()
    if not anchored:
        return False
    if ".ssh" in anchored.split("/"):
        return True
    if _WINDOWS_SENSITIVE_SUBPATH_RE.search(anchored) or _UNIX_SENSITIVE_SUBPATH_RE.search(
        anchored
    ):
        return True
    return any(
        anchored == target or anchored.startswith(f"{target}/")
        for target in _SENSITIVE_PATH_PREFIXES
    )


def _contains_forbidden_mic_key(value: Any, *, _depth: int = 0) -> str | None:
    """递归检查任意嵌套参数中是否夹带远程开麦禁用字段。"""
    if _depth > 32:
        return "嵌套深度超限触发开麦防绕过阻断"
    if isinstance(value, dict):
        for raw_key, item in value.items():
            key_lower = str(raw_key).strip().lower()
            if key_lower in _FORBIDDEN_MIC_PARAM_KEYS:
                return f"检测到禁止的远程开麦参数字段: {raw_key}"
            nested = _contains_forbidden_mic_key(item, _depth=_depth + 1)
            if nested is not None:
                return nested
    elif isinstance(value, (list, tuple)):
        for item in value:
            nested = _contains_forbidden_mic_key(item, _depth=_depth + 1)
            if nested is not None:
                return nested
    return None


class PolicyEngine:
    """F10 双层安全策略引擎：静态物理规则 + Bot/意图作用域校验 + 审计兜底。"""

    def __init__(
        self,
        *,
        config: HubConfig,
        ledger: AuditLedgerProtocol | None = None,
        replay_guard: ReplayGuard | None = None,
    ) -> None:
        self.config = config
        self.ledger = ledger
        self.replay_guard = replay_guard or ReplayGuard()
        self._rate_lock = threading.Lock()
        self._card_timestamps: dict[str, deque[float]] = {}

    def _check_card_rate_limit(self, node_id: str, *, record_if_ok: bool = True) -> bool:
        """滑动窗口检查指定节点的卡片刷新频率，超限返回 False。"""
        now = time.monotonic()
        window_s = self.config.card_rate_window_s
        limit = self.config.card_rate_limit_per_min
        with self._rate_lock:
            bucket = self._card_timestamps.setdefault(node_id, deque())
            cutoff = now - window_s
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                return False
            if record_if_ok:
                bucket.append(now)
            return True

    def _evaluate_layer1(
        self, ctx: PolicyContext
    ) -> tuple[RuleAction, InternalSecurityErrorCode | None, str, dict[str, Any]]:
        command = _normalize_command(ctx.command)
        params = ctx.params or {}
        applied: dict[str, Any] = {}
        if not command:
            return (
                RuleAction.BLOCK,
                InternalSecurityErrorCode.POLICY_BLOCKED,
                "command 不能为空白字符串",
                applied,
            )

        # 1. 绝对禁止远程静默开麦
        if command in _FORBIDDEN_MIC_COMMANDS:
            return (
                RuleAction.BLOCK,
                InternalSecurityErrorCode.MIC_REMOTE_ACTIVATION_FORBIDDEN,
                f"严禁云端触发远程开麦指令: {command}",
                applied,
            )
        mic_violation = _contains_forbidden_mic_key(params)
        if mic_violation is not None:
            return (
                RuleAction.BLOCK,
                InternalSecurityErrorCode.MIC_REMOTE_ACTIVATION_FORBIDDEN,
                mic_violation,
                applied,
            )

        # 2. 高危系统或文件底层命令防护
        if command == "system.run":
            raw_cmd = params.get("cmd", "")
            raw_cmd_str = raw_cmd if isinstance(raw_cmd, str) else str(raw_cmd)
            if "\x00" in raw_cmd_str:
                return (
                    RuleAction.BLOCK,
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    "命令参数包含非法空字节",
                    applied,
                )
            cmd_text = raw_cmd_str.strip()
            if "\x00" in _fold_shell_quotes_and_escapes(cmd_text):
                return (
                    RuleAction.BLOCK,
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    "命令参数包含编码空字节",
                    applied,
                )
            if _contains_sudo_invocation(cmd_text):
                return (
                    RuleAction.BLOCK,
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    "禁止执行含 sudo 的特权命令",
                    applied,
                )
            return (
                RuleAction.CONFIRM,
                None,
                "底层命令执行需要物理确认",
                applied,
            )
        if command in {"file.read", "file.write"}:
            raw_path = params.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                return (
                    RuleAction.BLOCK,
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    "文件路径参数缺失或必须为非空字符串",
                    applied,
                )
            if "\x00" in raw_path:
                return (
                    RuleAction.BLOCK,
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    "文件路径包含非法空字节",
                    applied,
                )
            decoded_path, unquote_converged = _unquote_path_iteratively(raw_path.strip())
            if not unquote_converged:
                return (
                    RuleAction.BLOCK,
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    f"文件路径存在过深 URL 嵌套编码混淆: {raw_path}",
                    applied,
                )
            if "\x00" in decoded_path or not decoded_path.strip():
                return (
                    RuleAction.BLOCK,
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    "文件路径解码后包含非法空字节或为空",
                    applied,
                )
            path_str = decoded_path.strip()
            unc_violation = _check_unc_or_loopback_share(path_str)
            if unc_violation is not None:
                return (
                    RuleAction.BLOCK,
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    unc_violation,
                    applied,
                )
            file_uri_violation = _validate_file_uri_safety(path_str)
            if file_uri_violation is not None:
                return (
                    RuleAction.BLOCK,
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    file_uri_violation,
                    applied,
                )
            norm_path = _normalize_posix_path(path_str)
            if not norm_path:
                return (
                    RuleAction.BLOCK,
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    f"文件路径无效: {raw_path}",
                    applied,
                )
            anchored_lower = _anchor_path_for_security_check(norm_path).lower()
            if _is_sensitive_target_path(norm_path):
                return (
                    RuleAction.BLOCK,
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    f"禁止访问敏感凭据路径: {raw_path}",
                    applied,
                )
            if command == "file.write" and (
                anchored_lower == "/"
                or any(
                    anchored_lower.startswith(prefix)
                    or anchored_lower == prefix.rstrip("/")
                    for prefix in _SYSTEM_WRITE_PREFIXES
                )
            ):
                return (
                    RuleAction.BLOCK,
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    f"禁止写入系统目录: {path_str}",
                    applied,
                )
            if command == "file.write":
                return RuleAction.CONFIRM, None, "文件写入需人工确认", applied

        # 2.5 双 node_id 空白与一致性校验
        norm_ctx_node: str | None = None
        if ctx.node_id is not None:
            norm_ctx_node = ctx.node_id.strip()
            if not norm_ctx_node:
                return (
                    RuleAction.BLOCK,
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    "ctx.node_id 不能为空白字符串",
                    applied,
                )
        if norm_ctx_node is not None and ctx.device is not None:
            if norm_ctx_node != ctx.device.node_id.strip():
                return (
                    RuleAction.BLOCK,
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    f"上下文 node_id ({norm_ctx_node}) 与设备 ({ctx.device.node_id}) 不一致",
                    applied,
                )

        # 3. 目标设备存在性与在线态校验
        requires_device = command in _DEVICE_TARGETED_COMMANDS or ctx.node_id is not None
        if requires_device and command != "botbod_list_devices":
            if ctx.device is None:
                return (
                    RuleAction.BLOCK,
                    InternalSecurityErrorCode.DEVICE_NOT_FOUND,
                    f"未找到目标物理设备: {norm_ctx_node or '<unspecified>'}",
                    applied,
                )
            if not ctx.device.online:
                return (
                    RuleAction.BLOCK,
                    InternalSecurityErrorCode.DEVICE_OFFLINE,
                    f"目标物理设备 {ctx.device.node_id} 当前离线",
                    applied,
                )

        # 4. 免打扰模式校验
        effective_dnd = self.config.dnd_enabled or (
            ctx.device is not None and ctx.device.dnd_active
        )
        if effective_dnd:
            if command == "botbod_speak":
                urgency = str(params.get("urgency", "normal")).strip().lower()
                if urgency != "critical":
                    return (
                        RuleAction.BLOCK,
                        InternalSecurityErrorCode.DND_ACTIVE,
                        "免打扰模式已激活，仅 critical 紧急级别语音允许豁免",
                        applied,
                    )
            elif command in {"botbod_show_card", "botbod_show_image"}:
                urgency = str(params.get("urgency", "normal")).strip().lower()
                if urgency != "high":
                    return (
                        RuleAction.BLOCK,
                        InternalSecurityErrorCode.DND_ACTIVE,
                        "免打扰模式已激活，仅 high 紧急度屏幕卡片或图片允许豁免",
                        applied,
                    )

        # 5. 语音音量契约域与安全限幅
        if command == "botbod_speak":
            raw_vol = params.get("volume_pct", 70)
            if isinstance(raw_vol, bool) or not isinstance(raw_vol, int):
                return (
                    RuleAction.BLOCK,
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    f"volume_pct 参数非法: {raw_vol!r}",
                    applied,
                )
            if raw_vol < 0 or raw_vol > 100:
                return (
                    RuleAction.BLOCK,
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    f"volume_pct 超出协议允许范围 [0, 100]: {raw_vol}",
                    applied,
                )
            applied_vol = min(raw_vol, self.config.max_volume_pct)
            applied["applied_volume_pct"] = applied_vol

        # 6. 相机硬件、锁屏保护与本地授权开关校验
        if command == "botbod_capture_snapshot":
            assert ctx.device is not None
            if not ctx.device.has_camera:
                return (
                    RuleAction.BLOCK,
                    InternalSecurityErrorCode.CAMERA_DISABLED,
                    f"设备 {ctx.device.node_id} 未配备或已禁用相机硬件",
                    applied,
                )
            if ctx.device.screen_locked:
                return (
                    RuleAction.BLOCK,
                    InternalSecurityErrorCode.CAMERA_DISABLED,
                    f"设备 {ctx.device.node_id} 当前处于锁屏状态 (device_locked)，拒绝拍照",
                    applied,
                )
            is_cam_authorized = (
                ctx.device.camera_authorized
                or ctx.device.node_id in self.config.camera_authorized_nodes
                or "*" in self.config.camera_authorized_nodes
            )
            if not is_cam_authorized:
                return (
                    RuleAction.BLOCK,
                    InternalSecurityErrorCode.CAMERA_UNAUTHORIZED,
                    f"设备 {ctx.device.node_id} 尚未开启本地相机授权开关",
                    applied,
                )
            applied["require_led_indicator"] = True
            applied["led_indicator_lit"] = True

        # 7. 传感器白名单校验
        if command == "botbod_read_sensors":
            assert ctx.device is not None
            raw_sensors = params.get("sensor_names")
            if raw_sensors is not None:
                if not isinstance(raw_sensors, Sequence) or isinstance(raw_sensors, (str, bytes)):
                    return (
                        RuleAction.BLOCK,
                        InternalSecurityErrorCode.SENSOR_UNSUPPORTED,
                        "sensor_names 必须为传感器名称列表",
                        applied,
                    )
                supported = set(ctx.device.sensors)
                unsupported = [str(s) for s in raw_sensors if str(s) not in supported]
                if unsupported:
                    return (
                        RuleAction.BLOCK,
                        InternalSecurityErrorCode.SENSOR_UNSUPPORTED,
                        f"请求的传感器未在设备能力中声明: {', '.join(unsupported)}",
                        applied,
                    )

        # 8. 物理审批高危默认标识
        if command == "botbod_ask_approval":
            return RuleAction.CONFIRM, None, "物理审批需实体交互确认", applied

        # 9. 一次性交互令牌防重放校验（若显式要求消费）
        if ctx.require_interaction_consume:
            if ctx.interaction_id is None:
                return (
                    RuleAction.BLOCK,
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    "缺失一次性 interaction_id",
                    applied,
                )
            try:
                self.replay_guard.consume_interaction(ctx.interaction_id)
                if ctx.nonce_token is not None:
                    self.replay_guard.consume_nonce(ctx.nonce_token)
            except SecurityPolicyError as exc:
                return RuleAction.BLOCK, exc.internal_code, exc.message, applied

        return RuleAction.ALLOW, None, "静态安全策略校验通过", applied

    def _evaluate_layer2(
        self, ctx: PolicyContext
    ) -> tuple[ScopeStatus, InternalSecurityErrorCode | None, str]:
        # 1. Bot 访问控制与设备级白名单隔离（显式撤权清空时同样严格拒绝）
        if ctx.device is not None and (
            ctx.device.allowed_bots or ctx.device.allowed_bots_restricted
        ):
            if not ctx.bot_id or ctx.bot_id not in ctx.device.allowed_bots:
                return (
                    ScopeStatus.BLOCK,
                    InternalSecurityErrorCode.POLICY_DENIED,
                    f"Bot {ctx.bot_id or '<anonymous>'} 无权访问设备 {ctx.device.node_id}",
                )

        # 2. 用户请求上下文缺失时必须如实标注 not_evaluated，严禁伪造 allow
        if ctx.user_request is None or not ctx.user_request.strip():
            return ScopeStatus.NOT_EVALUATED, None, "缺少用户请求上下文，作用域未评估"

        req_lower = ctx.user_request.strip().lower()
        normalized_command = _normalize_command(ctx.command)
        # 若用户请求明确只允许查询或明确禁止外设动作，拦截越界控制
        if normalized_command == "botbod_capture_snapshot" and any(
            kw in req_lower for kw in ("不要拍照", "禁止拍照", "only speak", "do not capture")
        ):
            return (
                ScopeStatus.BLOCK,
                InternalSecurityErrorCode.POLICY_DENIED,
                "用户当次请求作用域明确禁止拍照",
            )

        return ScopeStatus.ALLOW, None, "作用域校验放行"

    def _record_audit(
        self,
        *,
        ctx: PolicyContext,
        layer1: str,
        layer2: str,
        final: str,
        reason: str,
    ) -> str | None:
        if self.ledger is None:
            return None
        audit_params = dict(ctx.params or {})
        effective_node_id = (
            ctx.node_id.strip()
            if ctx.node_id is not None and ctx.node_id.strip()
            else (ctx.device.node_id if ctx.device is not None else None)
        )
        if effective_node_id is not None and "node_id" not in audit_params:
            audit_params["node_id"] = effective_node_id
        if ctx.bot_id is not None and "bot_id" not in audit_params:
            audit_params["bot_id"] = ctx.bot_id
        normalized_command = _normalize_command(ctx.command) or "<empty>"
        return self.ledger.append(
            command=normalized_command,
            params=audit_params,
            layer1=layer1,
            layer2=layer2,
            final=final,
            reason=reason,
        )

    def evaluate(self, ctx: PolicyContext) -> PolicyDecision:
        """执行双层安全策略校验并先记账后放行；任何内部异常一律故障闭锁拒绝。"""
        try:
            l1_action, l1_code, l1_reason, applied = self._evaluate_layer1(ctx)
            l2_status, l2_code, l2_reason = self._evaluate_layer2(ctx)

            # 仅在静态规则与作用域均非阻塞时，对 botbod_show_card/botbod_show_image 扣减滑窗频控
            normalized_command = _normalize_command(ctx.command)
            if (
                normalized_command in {"botbod_show_card", "botbod_show_image"}
                and l1_action != RuleAction.BLOCK
                and l2_status != ScopeStatus.BLOCK
                and ctx.device is not None
            ):
                if not self._check_card_rate_limit(ctx.device.node_id, record_if_ok=True):
                    l1_action = RuleAction.BLOCK
                    l1_code = InternalSecurityErrorCode.RATE_LIMITED
                    l1_reason = f"设备 {ctx.device.node_id} 屏幕卡片刷新频率超出上限"

            if l1_action == RuleAction.BLOCK or l2_status == ScopeStatus.BLOCK:
                final_action = RuleAction.BLOCK
                allowed = False
                if l1_action == RuleAction.BLOCK:
                    final_code = l1_code or InternalSecurityErrorCode.POLICY_BLOCKED
                    final_reason = l1_reason
                else:
                    final_code = l2_code or InternalSecurityErrorCode.POLICY_DENIED
                    final_reason = l2_reason
                mcp_code = SecurityPolicyError(final_code, final_reason).mcp_code
            elif l1_action == RuleAction.CONFIRM or l2_status == ScopeStatus.CONFIRM:
                final_action = RuleAction.CONFIRM
                allowed = False
                final_code = None
                mcp_code = None
                final_reason = l1_reason if l1_action == RuleAction.CONFIRM else l2_reason
            else:
                final_action = RuleAction.ALLOW
                allowed = True
                final_code = None
                mcp_code = None
                final_reason = f"{l1_reason}；{l2_reason}"

            try:
                entry_hash = self._record_audit(
                    ctx=ctx,
                    layer1=str(l1_action),
                    layer2=str(l2_status),
                    final=str(final_action),
                    reason=final_reason,
                )
            except (AuditLedgerError, Exception) as exc:
                return PolicyDecision(
                    allowed=False,
                    action=RuleAction.BLOCK,
                    layer1=l1_action,
                    layer2=ScopeStatus.ERROR,
                    reason=f"审计账本写入失败触发故障闭锁: {exc}",
                    internal_code=InternalSecurityErrorCode.AUDIT_LEDGER_FAILURE,
                    mcp_code=McpStandardErrorCode.AUDIT_LEDGER_FAILURE,
                    applied_params={},
                    audit_entry_hash=None,
                )

            return PolicyDecision(
                allowed=allowed,
                action=final_action,
                layer1=l1_action,
                layer2=l2_status,
                reason=final_reason,
                internal_code=final_code,
                mcp_code=mcp_code,
                applied_params=applied,
                audit_entry_hash=entry_hash,
            )
        except Exception as exc:
            # 永不向外抛出未捕获异常，任何内部崩溃必须故障闭锁返回拒绝
            fail_reason = f"策略引擎内部异常触发故障闭锁: {exc}"
            entry_hash: str | None = None
            try:
                entry_hash = self._record_audit(
                    ctx=ctx,
                    layer1=str(RuleAction.BLOCK),
                    layer2=str(ScopeStatus.ERROR),
                    final=str(RuleAction.BLOCK),
                    reason=fail_reason,
                )
            except Exception:
                entry_hash = None
            return PolicyDecision(
                allowed=False,
                action=RuleAction.BLOCK,
                layer1=RuleAction.BLOCK,
                layer2=ScopeStatus.ERROR,
                reason=fail_reason,
                internal_code=InternalSecurityErrorCode.FAIL_CLOSED_INTERNAL_ERROR,
                mcp_code=McpStandardErrorCode.FAIL_CLOSED_INTERNAL_ERROR,
                applied_params={},
                audit_entry_hash=entry_hash,
            )

    def evaluate_or_raise(self, ctx: PolicyContext) -> PolicyDecision:
        """执行策略校验；若被阻断则直接抛出带标准 MCP 映射的 SecurityPolicyError。"""
        decision = self.evaluate(ctx)
        if decision.action == RuleAction.BLOCK:
            effective_node_id = (
                ctx.node_id.strip()
                if isinstance(ctx.node_id, str) and ctx.node_id.strip()
                else None
            ) or (ctx.device.node_id if ctx.device else None)
            raise SecurityPolicyError(
                decision.internal_code or InternalSecurityErrorCode.POLICY_BLOCKED,
                decision.reason,
                node_id=effective_node_id,
                audit_entry_hash=decision.audit_entry_hash,
            )
        return decision
