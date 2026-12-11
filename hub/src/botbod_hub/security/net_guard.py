"""BotBod 品牌中立六层防 SSRF 公共安全外链拉取器。

严格落实以下六层纵深防御：
1. 协议与 URL 语法白名单：仅允许 https://、默认 443 端口、无内嵌凭据、无控制符/空白/反斜杠；
2. 全量 DNS 解析与私网/保留地址拦截：含 IPv4 映射 IPv6（::ffff:）、6to4、Teredo、回环、链路本地
   （含 169.254.169.254）、CGNAT（100.64.0.0/10）、IPv6 ULA（fc00::/7）、组播、保留与未指定网段；
3. 防 DNS 重绑定：TCP 直连已核验公网 IP，TLS 握手显式绑定 server_hostname 与 Host 头；
4. 重定向逐跳手动重检：禁自动跟随，最多 3 跳，每跳 Location 从第 1 层起完整重跑校验；
5. 流式限流与图像魔数校验：连接 8s、读取 12s、边读边计硬上限 6 MiB（不信任 Content-Length），
   校验 Content-Type 与真实二进制图像魔数（JPEG / PNG / WebP）；
6. 审计脱敏摘要：失败与成功均生成不含查询凭据的安全目标摘要供审计账本落盘。
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import socket
import ssl
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

MAX_IMAGE_DOWNLOAD_BYTES: int = 6 * 1024 * 1024
MAX_REDIRECT_HOPS: int = 3
DEFAULT_CONNECT_TIMEOUT_S: float = 8.0
DEFAULT_READ_TIMEOUT_S: float = 12.0
MAX_RESPONSE_HEADER_BYTES: int = 64 * 1024
MAX_CHUNK_LINE_BYTES: int = 4096

_ALLOWED_IMAGE_MIMES: frozenset[str] = frozenset(
    {
        "image/jpeg",
        "image/jpg",
        "image/png",
        "image/webp",
    }
)
_REDIRECT_STATUSES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_IPV6_ULA_NET = ipaddress.ip_network("fc00::/7")
_IPV4_BENCHMARK_NET = ipaddress.ip_network("198.18.0.0/15")
_HEX_DIGITS_BYTES = frozenset(b"0123456789abcdefABCDEF")


class NetGuardError(RuntimeError):
    """六层防 SSRF 安全校验或安全拉取失败异常。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        safe_url_summary: str = "",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.safe_url_summary = safe_url_summary


@dataclass(frozen=True, slots=True)
class SafeFetchResult:
    """六层防 SSRF 校验通过后的安全图像拉取结果。"""

    data: bytes
    mime_type: str
    final_host: str
    resolved_ip: str
    redirects: int
    download_ms: int
    safe_url_summary: str


DnsResolverFn = Callable[[str, int], Awaitable[list[str]]]
HttpExchangeFn = Callable[
    [str, str, int, str, float, float, int, ssl.SSLContext | None],
    Awaitable[tuple[int, dict[str, str], bytes]],
]


def _format_host_header(host: str) -> str:
    """按 RFC 9110 规范格式化 Host 头（IPv6 字面量必须使用方括号包裹）。"""
    if ":" in host and not host.startswith("["):
        return f"[{host}]"
    return host


def summarize_url_for_audit(raw_url: str) -> str:
    """生成写入审计账本的脱敏 URL 摘要（仅保留协议、主机与路径，剥离凭据与查询参数）。"""
    try:
        parsed = urlsplit(raw_url)
        host = (parsed.hostname or "").strip().lower()
        path = parsed.path or "/"
        if len(path) > 120:
            path = path[:117] + "..."
        if not host:
            return "<invalid-url>"
        return f"{parsed.scheme.lower() or 'unknown'}://{_format_host_header(host)}{path}"
    except Exception:  # noqa: BLE001
        return "<invalid-url>"


def validate_https_url_syntax(raw_url: str) -> tuple[str, str, int, str]:
    """第 1 层：严格校验 URL 语法，仅允许 ASCII https:// 443 端口且无凭据/空白/控制符/反斜杠。"""
    if not isinstance(raw_url, str) or not raw_url:
        raise NetGuardError("SSRF_INVALID_URL", "URL 必须为非空字符串")
    if len(raw_url) > 2048:
        raise NetGuardError("SSRF_INVALID_URL", "URL 长度超出 2048 字符上限")
    if "\\" in raw_url:
        raise NetGuardError(
            "SSRF_INVALID_URL",
            "URL 禁止包含反斜杠字符",
            safe_url_summary=summarize_url_for_audit(raw_url),
        )
    if any(ord(ch) <= 0x20 or ord(ch) >= 0x7F for ch in raw_url):
        raise NetGuardError(
            "SSRF_INVALID_URL",
            "URL 仅允许可见 ASCII 字符，禁止包含空白、控制符或未编码非 ASCII 字符",
            safe_url_summary=summarize_url_for_audit(raw_url),
        )

    parsed = urlsplit(raw_url)
    summary = summarize_url_for_audit(raw_url)
    if parsed.scheme.lower() != "https":
        raise NetGuardError(
            "SSRF_SCHEME_BLOCKED",
            f"仅允许 https:// 协议，已拒绝: {parsed.scheme or '<empty>'}",
            safe_url_summary=summary,
        )
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise NetGuardError(
            "SSRF_CREDENTIALS_BLOCKED",
            "URL 禁止内嵌用户名或密码凭据",
            safe_url_summary=summary,
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise NetGuardError(
            "SSRF_PORT_BLOCKED",
            "URL 端口格式非法",
            safe_url_summary=summary,
        ) from exc
    if port is not None and port != 443:
        raise NetGuardError(
            "SSRF_PORT_BLOCKED",
            f"仅允许默认 443 端口，已拒绝端口: {port}",
            safe_url_summary=summary,
        )

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or len(host) > 253:
        raise NetGuardError(
            "SSRF_INVALID_HOST",
            "URL 主机名缺失或过长",
            safe_url_summary=summary,
        )

    request_target = parsed.path or "/"
    if not request_target.startswith("/"):
        request_target = "/" + request_target
    if parsed.query:
        request_target = f"{request_target}?{parsed.query}"
    return host, request_target, 443, summary


def is_public_routable_ip(ip_text: str) -> bool:
    """第 2 层核心：判断单个 IPv4/IPv6 地址（含映射/隧道解包）是否为严格公网可路由地址。"""
    try:
        addr = ipaddress.ip_address(ip_text.strip())
    except ValueError:
        return False

    # 递归解包 IPv4 映射 IPv6（::ffff:127.0.0.1）、6to4 与 Teredo，杜绝 IPv6 包装绕过
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return is_public_routable_ip(str(addr.ipv4_mapped))
        if addr.sixtofour is not None and not is_public_routable_ip(str(addr.sixtofour)):
            return False
        if addr.teredo is not None:
            server_ip, client_ip = addr.teredo
            if not is_public_routable_ip(str(server_ip)) or not is_public_routable_ip(
                str(client_ip)
            ):
                return False
        if addr in _IPV6_ULA_NET:
            return False

    if isinstance(addr, ipaddress.IPv4Address):
        if addr in _CGNAT_NET or addr in _IPV4_BENCHMARK_NET:
            return False

    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        return False

    return bool(addr.is_global)


async def default_dns_resolver(host: str, port: int) -> list[str]:
    """执行全量 TCP DNS 解析并返回去重保序的 IPv4/IPv6 地址列表。"""

    def _resolve() -> list[str]:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        ips: list[str] = []
        seen: set[str] = set()
        for _family, _socktype, _proto, _canon, sockaddr in infos:
            ip_val = str(sockaddr[0])
            # 剔除带区域索引的 IPv6 链路本地后缀（如 fe80::1%en0）以统一检测
            clean_ip = ip_val.split("%", 1)[0]
            if clean_ip not in seen:
                seen.add(clean_ip)
                ips.append(clean_ip)
        return ips

    return await asyncio.to_thread(_resolve)


async def resolve_and_validate_public_ips(
    host: str,
    port: int,
    *,
    resolver: DnsResolverFn | None = None,
    safe_url_summary: str = "",
) -> list[str]:
    """第 2 层：解析全部地址并校验全集均为公网可路由 IP（任一私网即全量拒绝）。"""
    # 若 host 本身已是 IP 字面量，先直接校验，避免触发多余解析或绕过
    try:
        ipaddress.ip_address(host)
        if not is_public_routable_ip(host):
            raise NetGuardError(
                "SSRF_PRIVATE_IP_BLOCKED",
                f"禁止访问非公网 IP 地址: {host}",
                safe_url_summary=safe_url_summary,
            )
        return [host]
    except ValueError:
        pass

    resolve_fn = resolver or default_dns_resolver
    try:
        ips = await resolve_fn(host, port)
    except OSError as exc:
        raise NetGuardError(
            "SSRF_DNS_FAILED",
            f"域名解析失败: {host}",
            safe_url_summary=safe_url_summary,
        ) from exc

    if not ips:
        raise NetGuardError(
            "SSRF_DNS_EMPTY",
            f"域名解析结果为空: {host}",
            safe_url_summary=safe_url_summary,
        )

    for ip_str in ips:
        if not is_public_routable_ip(ip_str):
            raise NetGuardError(
                "SSRF_PRIVATE_IP_BLOCKED",
                f"域名 {host} 解析到受限非公网地址，已按防 SSRF 策略拦截",
                safe_url_summary=safe_url_summary,
            )
    return ips


def detect_image_mime_from_magic(data: bytes) -> str | None:
    """通过真实二进制文件头魔数识别 JPEG / PNG / WebP。"""
    if len(data) >= 3 and data[0] == 0xFF and data[1] == 0xD8 and data[2] == 0xFF:
        return "image/jpeg"
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


class _PrefixedStreamReader:
    """零后台协程、按需拉取的预读字节前缀流包装器，彻底杜绝无界缓冲内存放大。"""

    def __init__(self, prefix: bytes, reader: asyncio.StreamReader) -> None:
        self._buf = bytearray(prefix)
        self._reader = reader

    async def read(self, n: int, *, timeout: float) -> bytes:
        if self._buf:
            take = min(n, len(self._buf))
            out = bytes(self._buf[:take])
            del self._buf[:take]
            return out
        return await asyncio.wait_for(self._reader.read(n), timeout=timeout)

    async def readexactly(self, n: int, *, deadline: float, safe_url_summary: str) -> bytes:
        out = bytearray()
        while len(out) < n:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise NetGuardError(
                    "SSRF_READ_TIMEOUT",
                    "读取远端分块响应超时",
                    safe_url_summary=safe_url_summary,
                )
            need = n - len(out)
            try:
                piece = await self.read(min(65536, need), timeout=rem)
            except TimeoutError as exc:
                raise NetGuardError(
                    "SSRF_READ_TIMEOUT",
                    "读取远端分块响应超时",
                    safe_url_summary=safe_url_summary,
                ) from exc
            except (OSError, ssl.SSLError) as exc:
                raise NetGuardError(
                    "SSRF_MALFORMED_RESPONSE",
                    f"读取远端分块数据连接异常: {exc}",
                    safe_url_summary=safe_url_summary,
                ) from exc
            if not piece:
                raise NetGuardError(
                    "SSRF_MALFORMED_RESPONSE",
                    "远端分块数据意外提前结束",
                    safe_url_summary=safe_url_summary,
                )
            out.extend(piece)
        return bytes(out)

    async def readline_bounded(
        self,
        *,
        max_line_bytes: int,
        deadline: float,
        safe_url_summary: str,
    ) -> bytes:
        while True:
            nl_idx = self._buf.find(b"\n")
            if nl_idx != -1:
                if nl_idx + 1 > max_line_bytes:
                    raise NetGuardError(
                        "SSRF_MALFORMED_RESPONSE",
                        "分块长度行超过安全字节上限",
                        safe_url_summary=safe_url_summary,
                    )
                line = bytes(self._buf[: nl_idx + 1])
                del self._buf[: nl_idx + 1]
                return line
            if len(self._buf) >= max_line_bytes:
                raise NetGuardError(
                    "SSRF_MALFORMED_RESPONSE",
                    "分块长度行超过安全字节上限",
                    safe_url_summary=safe_url_summary,
                )
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise NetGuardError(
                    "SSRF_READ_TIMEOUT",
                    "读取远端分块长度行超时",
                    safe_url_summary=safe_url_summary,
                )
            try:
                more = await asyncio.wait_for(
                    self._reader.read(min(4096, max_line_bytes - len(self._buf) + 1)),
                    timeout=rem,
                )
            except TimeoutError as exc:
                raise NetGuardError(
                    "SSRF_READ_TIMEOUT",
                    "读取远端分块长度行超时",
                    safe_url_summary=safe_url_summary,
                ) from exc
            except (OSError, ssl.SSLError) as exc:
                raise NetGuardError(
                    "SSRF_MALFORMED_RESPONSE",
                    f"读取远端分块长度行连接异常: {exc}",
                    safe_url_summary=safe_url_summary,
                ) from exc
            if not more:
                raise NetGuardError(
                    "SSRF_MALFORMED_RESPONSE",
                    "分块响应意外截断",
                    safe_url_summary=safe_url_summary,
                )
            self._buf.extend(more)


async def _read_bounded_chunked_body(
    reader: asyncio.StreamReader | _PrefixedStreamReader,
    *,
    max_bytes: int,
    deadline: float,
    safe_url_summary: str,
) -> bytes:
    stream = (
        reader
        if isinstance(reader, _PrefixedStreamReader)
        else _PrefixedStreamReader(b"", reader)
    )
    out = bytearray()
    while True:
        size_line = await stream.readline_bounded(
            max_line_bytes=MAX_CHUNK_LINE_BYTES,
            deadline=deadline,
            safe_url_summary=safe_url_summary,
        )
        if not size_line.endswith(b"\r\n"):
            raise NetGuardError(
                "SSRF_MALFORMED_RESPONSE",
                "分块长度行缺少标准 CRLF 结束符",
                safe_url_summary=safe_url_summary,
            )
        size_token = size_line[:-2].split(b";", 1)[0].strip()
        if (
            not size_token
            or len(size_token) > 16
            or any(b not in _HEX_DIGITS_BYTES for b in size_token)
        ):
            raise NetGuardError(
                "SSRF_MALFORMED_RESPONSE",
                "分块响应长度字段非法（仅允许纯十六进制数字）",
                safe_url_summary=safe_url_summary,
            )
        chunk_len = int(size_token, 16)
        if chunk_len == 0:
            break
        if len(out) + chunk_len > max_bytes:
            raise NetGuardError(
                "SSRF_PAYLOAD_TOO_LARGE",
                f"远端图像体积超过 {max_bytes} 字节上限",
                safe_url_summary=safe_url_summary,
            )
        data_piece = await stream.readexactly(
            chunk_len,
            deadline=deadline,
            safe_url_summary=safe_url_summary,
        )
        out.extend(data_piece)
        # 严格校验每块尾部必须为 CRLF
        crlf = await stream.readexactly(
            2,
            deadline=deadline,
            safe_url_summary=safe_url_summary,
        )
        if crlf != b"\r\n":
            raise NetGuardError(
                "SSRF_MALFORMED_RESPONSE",
                "远端分块数据尾部缺少标准 CRLF 分隔符",
                safe_url_summary=safe_url_summary,
            )
    return bytes(out)


async def _default_pinned_https_get(
    resolved_ip: str,
    host: str,
    port: int,
    request_target: str,
    connect_timeout_s: float,
    read_timeout_s: float,
    max_bytes: int,
    ssl_context: ssl.SSLContext | None,
) -> tuple[int, dict[str, str], bytes]:
    """第 3 & 5 层：直连已核验 IP + 绑定原域名 SNI + 流式硬限读取（零二次 DNS）。"""
    host_header = _format_host_header(host)
    summary = f"https://{host_header}{request_target.split('?', 1)[0]}"
    ctx = ssl_context or ssl.create_default_context()
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(
                host=resolved_ip,
                port=port,
                ssl=ctx,
                server_hostname=host,
            ),
            timeout=connect_timeout_s,
        )
    except TimeoutError as exc:
        raise NetGuardError(
            "SSRF_CONNECT_TIMEOUT",
            f"连接远端主机 {host} 超时",
            safe_url_summary=summary,
        ) from exc
    except ssl.SSLError as exc:
        raise NetGuardError(
            "SSRF_TLS_ERROR",
            f"远端主机 {host} TLS 证书校验失败: {exc}",
            safe_url_summary=summary,
        ) from exc
    except OSError as exc:
        raise NetGuardError(
            "SSRF_CONNECT_FAILED",
            f"连接远端主机 {host} 失败: {exc}",
            safe_url_summary=summary,
        ) from exc

    try:
        req_lines = (
            f"GET {request_target} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            "User-Agent: BotBod-Hub/1.0\r\n"
            "Accept: image/jpeg, image/png, image/webp\r\n"
            "Accept-Encoding: identity\r\n"
            "Connection: close\r\n\r\n"
        )
        try:
            req_bytes = req_lines.encode("ascii")
        except UnicodeEncodeError as exc:
            raise NetGuardError(
                "SSRF_INVALID_URL",
                "请求目标包含非法非 ASCII 字符",
                safe_url_summary=summary,
            ) from exc
        try:
            writer.write(req_bytes)
            await asyncio.wait_for(writer.drain(), timeout=connect_timeout_s)
        except TimeoutError as exc:
            raise NetGuardError(
                "SSRF_CONNECT_TIMEOUT",
                f"向远端主机 {host} 发送请求超时",
                safe_url_summary=summary,
            ) from exc
        except (OSError, ssl.SSLError) as exc:
            raise NetGuardError(
                "SSRF_CONNECT_FAILED",
                f"向远端主机 {host} 发送请求失败: {exc}",
                safe_url_summary=summary,
            ) from exc

        deadline = time.monotonic() + read_timeout_s
        header_buf = bytearray()
        while b"\r\n\r\n" not in header_buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise NetGuardError(
                    "SSRF_READ_TIMEOUT",
                    "读取远端响应头超时",
                    safe_url_summary=summary,
                )
            try:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=remaining)
            except TimeoutError as exc:
                raise NetGuardError(
                    "SSRF_READ_TIMEOUT",
                    "读取远端响应头超时",
                    safe_url_summary=summary,
                ) from exc
            except (OSError, ssl.SSLError) as exc:
                raise NetGuardError(
                    "SSRF_MALFORMED_RESPONSE",
                    f"读取远端响应头连接异常: {exc}",
                    safe_url_summary=summary,
                ) from exc
            if not chunk:
                raise NetGuardError(
                    "SSRF_MALFORMED_RESPONSE",
                    "远端未返回完整 HTTP 响应头",
                    safe_url_summary=summary,
                )
            header_buf.extend(chunk)
            if len(header_buf) > MAX_RESPONSE_HEADER_BYTES:
                raise NetGuardError(
                    "SSRF_MALFORMED_RESPONSE",
                    "远端响应头超过 64 KiB 上限",
                    safe_url_summary=summary,
                )

        sep_idx = header_buf.index(b"\r\n\r\n")
        raw_head = bytes(header_buf[:sep_idx])
        body_prefix = bytes(header_buf[sep_idx + 4 :])

        lines = raw_head.split(b"\r\n")
        if not lines:
            raise NetGuardError(
                "SSRF_MALFORMED_RESPONSE",
                "缺少 HTTP 状态行",
                safe_url_summary=summary,
            )
        status_parts = lines[0].decode("latin-1", errors="replace").split(" ", 2)
        if (
            len(status_parts) < 2
            or not status_parts[0].upper().startswith("HTTP/1.")
            or not status_parts[1].isdigit()
        ):
            raise NetGuardError(
                "SSRF_MALFORMED_RESPONSE",
                "HTTP 状态行格式非法",
                safe_url_summary=summary,
            )
        status_code = int(status_parts[1])

        headers: dict[str, str] = {}
        content_lengths: list[str] = []
        transfer_encodings: list[str] = []
        for hline in lines[1:]:
            if not hline:
                continue
            if hline[0] in (0x20, 0x09) or b":" not in hline:
                raise NetGuardError(
                    "SSRF_MALFORMED_RESPONSE",
                    "远端 HTTP 响应头格式非法（含折行或无冒号头行）",
                    safe_url_summary=summary,
                )
            k_raw, v_raw = hline.split(b":", 1)
            k = k_raw.decode("latin-1").strip().lower()
            v = v_raw.decode("latin-1").strip()
            if not k:
                raise NetGuardError(
                    "SSRF_MALFORMED_RESPONSE",
                    "远端 HTTP 响应头键名为空",
                    safe_url_summary=summary,
                )
            if k == "content-length":
                content_lengths.append(v)
            elif k == "transfer-encoding":
                transfer_encodings.append(v)
            if k in headers and k in {"content-encoding", "transfer-encoding"}:
                headers[k] = f"{headers[k]}, {v}"
            else:
                headers[k] = v

        # 重定向响应无需读取响应体
        if status_code in _REDIRECT_STATUSES:
            return status_code, headers, b""

        # 拒绝压缩编码响应（已显式声明 Accept-Encoding: identity，防范压缩炸弹与内容混淆）
        ce_raw = headers.get("content-encoding", "").strip().lower()
        if ce_raw and ce_raw != "identity":
            raise NetGuardError(
                "SSRF_UNSUPPORTED_ENCODING",
                f"不支持压缩编码响应 Content-Encoding: {ce_raw}",
                safe_url_summary=summary,
            )

        # 规范解析全部 Transfer-Encoding 头：仅接受纯 chunked（含大小写变体），拒绝混合压缩传输
        te_tokens: list[str] = []
        for te_item in transfer_encodings:
            for part in te_item.split(","):
                tok = part.strip().lower()
                if tok:
                    te_tokens.append(tok)
        is_chunked = False
        if te_tokens:
            if te_tokens == ["chunked"]:
                is_chunked = True
            else:
                raise NetGuardError(
                    "SSRF_UNSUPPORTED_ENCODING",
                    f"不支持非纯 chunked 的 Transfer-Encoding: {','.join(te_tokens)}",
                    safe_url_summary=summary,
                )

        # 校验重复或非法的 Content-Length（仅非 chunked 响应使用）
        declared_len: int | None = None
        if content_lengths and not is_chunked:
            parsed_cls: set[int] = set()
            for cl_entry in content_lengths:
                for cl_part in cl_entry.split(","):
                    cl_tok = cl_part.strip()
                    if not cl_tok.isdigit():
                        raise NetGuardError(
                            "SSRF_MALFORMED_RESPONSE",
                            f"远端 Content-Length 格式非法: {cl_tok!r}",
                            safe_url_summary=summary,
                        )
                    parsed_cls.add(int(cl_tok))
            if len(parsed_cls) != 1:
                raise NetGuardError(
                    "SSRF_MALFORMED_RESPONSE",
                    "远端返回多个冲突的 Content-Length 头",
                    safe_url_summary=summary,
                )
            declared_len = next(iter(parsed_cls))
            if declared_len > max_bytes:
                raise NetGuardError(
                    "SSRF_PAYLOAD_TOO_LARGE",
                    f"远端声明内容长度 {declared_len} 字节超过 {max_bytes} 字节上限",
                    safe_url_summary=summary,
                )

        if is_chunked:
            prefixed = _PrefixedStreamReader(body_prefix, reader)
            body = await _read_bounded_chunked_body(
                prefixed,
                max_bytes=max_bytes,
                deadline=deadline,
                safe_url_summary=summary,
            )
            return status_code, headers, body

        out = bytearray()
        if body_prefix:
            if len(body_prefix) > max_bytes:
                raise NetGuardError(
                    "SSRF_PAYLOAD_TOO_LARGE",
                    f"远端图像体积超过 {max_bytes} 字节上限",
                    safe_url_summary=summary,
                )
            out.extend(body_prefix)

        while True:
            if declared_len is not None and len(out) >= declared_len:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise NetGuardError(
                    "SSRF_READ_TIMEOUT",
                    "读取远端图像流超时",
                    safe_url_summary=summary,
                )
            try:
                chunk = await asyncio.wait_for(reader.read(65536), timeout=remaining)
            except TimeoutError as exc:
                raise NetGuardError(
                    "SSRF_READ_TIMEOUT",
                    "读取远端图像流超时",
                    safe_url_summary=summary,
                ) from exc
            except (OSError, ssl.SSLError) as exc:
                raise NetGuardError(
                    "SSRF_MALFORMED_RESPONSE",
                    f"读取远端图像流连接异常: {exc}",
                    safe_url_summary=summary,
                ) from exc
            if not chunk:
                break
            if len(out) + len(chunk) > max_bytes:
                raise NetGuardError(
                    "SSRF_PAYLOAD_TOO_LARGE",
                    f"远端图像流超过 {max_bytes} 字节上限，已中止下载",
                    safe_url_summary=summary,
                )
            out.extend(chunk)

        if declared_len is not None and len(out) > declared_len:
            del out[declared_len:]
        return status_code, headers, bytes(out)
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


async def safe_fetch_remote_image(
    url: str,
    *,
    max_bytes: int = MAX_IMAGE_DOWNLOAD_BYTES,
    max_redirects: int = MAX_REDIRECT_HOPS,
    connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
    read_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
    resolver: DnsResolverFn | None = None,
    exchange: HttpExchangeFn | None = None,
    ssl_context: ssl.SSLContext | None = None,
    audit_ledger: Any | None = None,
    audit_node_id: str | None = None,
    audit_bot_id: str | None = None,
) -> SafeFetchResult:
    """执行六层防 SSRF 校验并安全拉取远端图像字节（自动写防篡改审计账本）。"""
    started = time.monotonic()
    current_url = url
    redirects = 0
    http_exchange = exchange or _default_pinned_https_get
    last_summary = summarize_url_for_audit(url)

    def _audit(final: str, reason: str, summary: str) -> None:
        if audit_ledger is None:
            return
        with contextlib.suppress(Exception):
            audit_ledger.append(
                command="net_guard.fetch_image",
                params={
                    "node_id": audit_node_id,
                    "bot_id": audit_bot_id,
                    "url_summary": summary,
                    "redirects": redirects,
                },
                layer1="allow" if final == "allow" else "block",
                layer2="allow" if final == "allow" else "block",
                final=final,
                reason=reason,
            )

    try:
        while True:
            host, request_target, port, summary = validate_https_url_syntax(current_url)
            last_summary = summary
            public_ips = await resolve_and_validate_public_ips(
                host,
                port,
                resolver=resolver,
                safe_url_summary=summary,
            )
            chosen_ip = public_ips[0]

            status_code, headers, body = await http_exchange(
                chosen_ip,
                host,
                port,
                request_target,
                connect_timeout_s,
                read_timeout_s,
                max_bytes,
                ssl_context,
            )

            if status_code in _REDIRECT_STATUSES:
                location = headers.get("location", "").strip()
                if not location:
                    raise NetGuardError(
                        "SSRF_REDIRECT_MISSING_LOCATION",
                        f"重定向响应 ({status_code}) 缺少 Location 头",
                        safe_url_summary=summary,
                    )
                if redirects >= max_redirects:
                    raise NetGuardError(
                        "SSRF_TOO_MANY_REDIRECTS",
                        f"重定向次数超过上限 ({max_redirects} 跳)",
                        safe_url_summary=summary,
                    )
                redirects += 1
                current_url = urljoin(current_url, location)
                continue

            if status_code != 200:
                raise NetGuardError(
                    "SSRF_UPSTREAM_HTTP_ERROR",
                    f"远端图片服务返回非 200 状态码: HTTP {status_code}",
                    safe_url_summary=summary,
                )

            if not body:
                raise NetGuardError(
                    "SSRF_EMPTY_BODY",
                    "远端返回空图片载荷",
                    safe_url_summary=summary,
                )
            if len(body) > max_bytes:
                raise NetGuardError(
                    "SSRF_PAYLOAD_TOO_LARGE",
                    f"远端图像体积 ({len(body)} 字节) 超过上限 ({max_bytes} 字节)",
                    safe_url_summary=summary,
                )

            raw_ctype = headers.get("content-type", "")
            base_ctype = raw_ctype.split(";", 1)[0].strip().lower()
            if base_ctype not in _ALLOWED_IMAGE_MIMES:
                raise NetGuardError(
                    "SSRF_UNSUPPORTED_CONTENT_TYPE",
                    f"不支持的图片 Content-Type: {base_ctype or '<empty>'}",
                    safe_url_summary=summary,
                )

            detected_mime = detect_image_mime_from_magic(body)
            if detected_mime is None:
                raise NetGuardError(
                    "SSRF_INVALID_IMAGE_MAGIC",
                    "远端载荷未通过 JPEG/PNG/WebP 二进制魔数校验",
                    safe_url_summary=summary,
                )

            elapsed_ms = int((time.monotonic() - started) * 1000)
            _audit("allow", f"防 SSRF 安全拉取通过 ({len(body)} 字节)", summary)
            return SafeFetchResult(
                data=body,
                mime_type=detected_mime,
                final_host=host,
                resolved_ip=chosen_ip,
                redirects=redirects,
                download_ms=elapsed_ms,
                safe_url_summary=summary,
            )
    except NetGuardError as exc:
        _audit("block", f"[{exc.code}] {exc.message}", exc.safe_url_summary or last_summary)
        raise


__all__ = [
    "DEFAULT_CONNECT_TIMEOUT_S",
    "DEFAULT_READ_TIMEOUT_S",
    "MAX_IMAGE_DOWNLOAD_BYTES",
    "MAX_REDIRECT_HOPS",
    "NetGuardError",
    "SafeFetchResult",
    "default_dns_resolver",
    "detect_image_mime_from_magic",
    "is_public_routable_ip",
    "resolve_and_validate_public_ips",
    "safe_fetch_remote_image",
    "summarize_url_for_audit",
    "validate_https_url_syntax",
]
