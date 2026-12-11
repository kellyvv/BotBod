"""品牌中立六层防 SSRF 安全拉取器 (net_guard.py) 对抗与边界单元测试。"""

from __future__ import annotations

import asyncio
import datetime
import io
import json
import ssl
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from PIL import Image

from botbod_hub.security.ledger import AuditLedger
from botbod_hub.security.net_guard import (
    NetGuardError,
    _default_pinned_https_get,
    is_public_routable_ip,
    safe_fetch_remote_image,
    summarize_url_for_audit,
    validate_https_url_syntax,
)


def _sample_jpeg_bytes(width: int = 32, height: int = 32) -> bytes:
    img = Image.new("RGB", (width, height), (20, 120, 220))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("bad_url", "expected_code"),
    [
        ("http://example.com/a.jpg", "SSRF_SCHEME_BLOCKED"),
        ("file:///etc/passwd", "SSRF_SCHEME_BLOCKED"),
        ("ftp://example.com/a.jpg", "SSRF_SCHEME_BLOCKED"),
        ("gopher://127.0.0.1:70/_x", "SSRF_SCHEME_BLOCKED"),
        ("data:image/png;base64,AAAA", "SSRF_SCHEME_BLOCKED"),
        ("https://user:pass@example.com/a.jpg", "SSRF_CREDENTIALS_BLOCKED"),
        ("https://example.com:8443/a.jpg", "SSRF_PORT_BLOCKED"),
        ("https://example.com:80/a.jpg", "SSRF_PORT_BLOCKED"),
        ("https://example.com\\@127.0.0.1/a.jpg", "SSRF_INVALID_URL"),
        ("https://example.com/a.jpg\r\nX-Inject: 1", "SSRF_INVALID_URL"),
        ("https://example.com/has space.jpg", "SSRF_INVALID_URL"),
        ("", "SSRF_INVALID_URL"),
    ],
)
def test_layer1_url_syntax_whitelist(bad_url: str, expected_code: str) -> None:
    """第 1 层：协议、端口、凭据、反斜杠与控制符全量拦截。"""
    with pytest.raises(NetGuardError) as exc_info:
        validate_https_url_syntax(bad_url)
    assert exc_info.value.code == expected_code


@pytest.mark.parametrize(
    ("ip_str", "expected_public"),
    [
        ("93.184.216.34", True),
        ("1.1.1.1", True),
        ("2606:2800:220:1:248:1893:25c8:1946", True),
        ("127.0.0.1", False),
        ("10.0.0.1", False),
        ("172.16.0.5", False),
        ("192.168.1.10", False),
        ("169.254.169.254", False),
        ("100.64.0.1", False),
        ("100.127.255.254", False),
        ("0.0.0.0", False),
        ("224.0.0.1", False),
        ("::1", False),
        ("fc00::1", False),
        ("fd12:3456::1", False),
        ("fe80::1", False),
        ("::ffff:127.0.0.1", False),
        ("::ffff:169.254.169.254", False),
        ("::ffff:10.0.0.8", False),
        ("::ffff:100.64.0.1", False),
        ("2002:7f00:0001::1", False),  # 6to4 包装 127.0.0.1
    ],
)
def test_layer2_public_ip_classifier(ip_str: str, expected_public: bool) -> None:
    """第 2 层：IPv4/IPv6 与映射/隧道地址公网判定无漏网。"""
    assert is_public_routable_ip(ip_str) is expected_public


@pytest.mark.asyncio
async def test_layer2_rejects_mixed_public_and_private_dns_results(tmp_path: Path) -> None:
    """只要 DNS 解析结果中混入任意一个私网/元数据地址，必须全量拒绝且记录审计账本。"""
    ledger = AuditLedger(
        jsonl_path=tmp_path / "audit.jsonl",
        db_path=tmp_path / "audit.sqlite3",
    )

    async def fake_dns(host: str, port: int) -> list[str]:
        del host, port
        return ["93.184.216.34", "::ffff:169.254.169.254"]

    called_exchange = False

    async def fake_exchange(*args: Any) -> tuple[int, dict[str, str], bytes]:
        nonlocal called_exchange
        called_exchange = True
        return 200, {"content-type": "image/jpeg"}, _sample_jpeg_bytes()

    with pytest.raises(NetGuardError) as exc_info:
        await safe_fetch_remote_image(
            "https://dual-dns.example.com/pic.jpg?token=secret123",
            resolver=fake_dns,
            exchange=fake_exchange,
            audit_ledger=ledger,
            audit_node_id="dev-1",
            audit_bot_id="test-bot",
        )
    assert exc_info.value.code == "SSRF_PRIVATE_IP_BLOCKED"
    assert called_exchange is False
    raw_lines = (tmp_path / "audit.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(raw_lines) == 1
    entry = json.loads(raw_lines[0])
    assert entry["final"] == "block"
    assert "secret123" not in raw_lines[0]
    assert ledger.verify().ok is True


@pytest.mark.asyncio
async def test_layer3_and_layer4_pinned_ip_redirects_and_rebinding_protection() -> None:
    """第 3/4 层：验证每跳仅解析一次直连已验 IP、最多 3 跳重定向、超 3 跳或跳内网立即拦截。"""
    jpeg = _sample_jpeg_bytes()
    dns_calls: list[str] = []
    exchange_calls: list[tuple[str, str, str]] = []

    async def fake_dns(host: str, port: int) -> list[str]:
        del port
        dns_calls.append(host)
        if host == "hop1.example.com":
            return ["93.184.216.1"]
        if host == "hop2.example.com":
            return ["93.184.216.2"]
        if host == "hop3.example.com":
            return ["93.184.216.3"]
        if host == "hop4.example.com":
            return ["93.184.216.4"]
        if host == "evil-internal.example.com":
            return ["127.0.0.1"]
        return []

    async def fake_exchange(
        resolved_ip: str,
        host: str,
        port: int,
        target: str,
        connect_t: float,
        read_t: float,
        max_b: int,
        ssl_ctx: ssl.SSLContext | None,
    ) -> tuple[int, dict[str, str], bytes]:
        del port, connect_t, read_t, max_b, ssl_ctx
        exchange_calls.append((resolved_ip, host, target))
        if host == "hop1.example.com":
            return 302, {"location": "https://hop2.example.com/step2"}, b""
        if host == "hop2.example.com":
            return 307, {"location": "https://hop3.example.com/step3"}, b""
        if host == "hop3.example.com" and target == "/step3":
            return 301, {"location": "https://hop4.example.com/final.jpg"}, b""
        if host == "hop3.example.com" and target == "/to-internal":
            return 302, {"location": "https://evil-internal.example.com/secret.jpg"}, b""
        if host == "hop4.example.com" and target == "/final.jpg":
            return 200, {"content-type": "image/jpeg; charset=binary"}, jpeg
        if host == "hop4.example.com" and target == "/too-many":
            return 302, {"location": "https://hop1.example.com/loop"}, b""
        return 404, {}, b""

    # 恰好 3 跳重定向（hop1 -> hop2 -> hop3 -> hop4）应成功并精确绑定解析 IP
    res = await safe_fetch_remote_image(
        "https://hop1.example.com/start",
        resolver=fake_dns,
        exchange=fake_exchange,
    )
    assert res.data == jpeg
    assert res.mime_type == "image/jpeg"
    assert res.redirects == 3
    assert res.resolved_ip == "93.184.216.4"
    assert res.final_host == "hop4.example.com"
    assert exchange_calls[0] == ("93.184.216.1", "hop1.example.com", "/start")
    assert exchange_calls[-1] == ("93.184.216.4", "hop4.example.com", "/final.jpg")

    # 重定向跳到私网域名必须被第 2 层拦下
    with pytest.raises(NetGuardError) as exc_internal:
        await safe_fetch_remote_image(
            "https://hop3.example.com/to-internal",
            resolver=fake_dns,
            exchange=fake_exchange,
        )
    assert exc_internal.value.code == "SSRF_PRIVATE_IP_BLOCKED"

    # 超过 3 跳必须被拦截
    with pytest.raises(NetGuardError) as exc_hops:
        await safe_fetch_remote_image(
            "https://hop4.example.com/too-many",
            max_redirects=2,
            resolver=fake_dns,
            exchange=fake_exchange,
        )
    assert exc_hops.value.code == "SSRF_TOO_MANY_REDIRECTS"


@pytest.mark.asyncio
async def test_layer5_size_limit_content_type_and_magic_validation() -> None:
    """第 5 层：验证 6 MiB 硬限、非图片 Content-Type 与伪造魔数拦截。"""

    async def fake_dns(host: str, port: int) -> list[str]:
        del host, port
        return ["93.184.216.34"]

    # 伪造 image/jpeg 头但实际为 HTML 载荷
    async def html_exchange(*args: Any) -> tuple[int, dict[str, str], bytes]:
        return 200, {"content-type": "image/jpeg"}, b"<html>not an image</html>"

    with pytest.raises(NetGuardError) as exc_magic:
        await safe_fetch_remote_image(
            "https://cdn.example.com/fake.jpg",
            resolver=fake_dns,
            exchange=html_exchange,
        )
    assert exc_magic.value.code == "SSRF_INVALID_IMAGE_MAGIC"

    # 非图片 Content-Type 拒绝
    async def text_exchange(*args: Any) -> tuple[int, dict[str, str], bytes]:
        return 200, {"content-type": "text/plain"}, _sample_jpeg_bytes()

    with pytest.raises(NetGuardError) as exc_ctype:
        await safe_fetch_remote_image(
            "https://cdn.example.com/text.jpg",
            resolver=fake_dns,
            exchange=text_exchange,
        )
    assert exc_ctype.value.code == "SSRF_UNSUPPORTED_CONTENT_TYPE"

    # 超出大小上限拒绝
    async def huge_exchange(*args: Any) -> tuple[int, dict[str, str], bytes]:
        return 200, {"content-type": "image/jpeg"}, _sample_jpeg_bytes() + b"\x00" * 2048

    with pytest.raises(NetGuardError) as exc_big:
        await safe_fetch_remote_image(
            "https://cdn.example.com/huge.jpg",
            max_bytes=512,
            resolver=fake_dns,
            exchange=huge_exchange,
        )
    assert exc_big.value.code == "SSRF_PAYLOAD_TOO_LARGE"

    assert summarize_url_for_audit("https://u:p@cdn.example.com/a/b.png?sig=xyz") == (
        "https://cdn.example.com/a/b.png"
    )


@pytest.mark.asyncio
async def test_pinned_https_get_real_tls_sni_chunked_and_streaming_limit(tmp_path: Path) -> None:
    """实测真实本地 TLS 连接绑定 SNI、Host 头、chunked 响应体与流式超限即刻中断。"""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.datetime.now(datetime.UTC)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "pinned.example.test")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("pinned.example.test")]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "cert.pem"
    key_path = tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(str(cert_path), str(key_path))
    client_ctx = ssl.create_default_context(cafile=str(cert_path))

    jpeg = _sample_jpeg_bytes(40, 40)
    seen_hosts: list[str] = []

    async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            req_bytes = await reader.readuntil(b"\r\n\r\n")
            req_text = req_bytes.decode("latin-1")
            first_line = req_text.splitlines()[0]
            for line in req_text.splitlines()[1:]:
                if line.lower().startswith("host:"):
                    seen_hosts.append(line.split(":", 1)[1].strip())
            if " /chunked.jpg " in first_line:
                half = len(jpeg) // 2
                part1, part2 = jpeg[:half], jpeg[half:]
                resp = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    b"Transfer-Encoding: chunked\r\n"
                    b"Connection: close\r\n\r\n"
                    + f"{len(part1):x}\r\n".encode("ascii")
                    + part1
                    + b"\r\n"
                    + f"{len(part2):x}\r\n".encode("ascii")
                    + part2
                    + b"\r\n0\r\n\r\n"
                )
            else:
                # 故意不发 Content-Length，连续吐出超出限额的流式数据
                resp = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    b"Connection: close\r\n\r\n"
                    + jpeg
                    + (b"\x00" * 4096)
                )
            writer.write(resp)
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0, ssl=server_ctx)
    port = server.sockets[0].getsockname()[1]
    async with server:
        # 1. 正常分块响应 + 绑定原域名 SNI（连的是 127.0.0.1，证书校验的是 pinned.example.test）
        status, headers, body = await _default_pinned_https_get(
            "127.0.0.1",
            "pinned.example.test",
            port,
            "/chunked.jpg",
            5.0,
            5.0,
            1024 * 1024,
            client_ctx,
        )
        assert status == 200
        assert headers["content-type"] == "image/jpeg"
        assert body == jpeg
        assert seen_hosts[-1] == "pinned.example.test"

        # 2. 无 Content-Length 的流式超限载荷必须边读边拦截
        with pytest.raises(NetGuardError) as exc_stream:
            await _default_pinned_https_get(
                "127.0.0.1",
                "pinned.example.test",
                port,
                "/oversize.jpg",
                5.0,
                5.0,
                512,
                client_ctx,
            )
        assert exc_stream.value.code == "SSRF_PAYLOAD_TOO_LARGE"


@pytest.mark.asyncio
async def test_net_guard_adversarial_http11_chunked_timeouts_ipv6_and_encoding_guards(
    tmp_path: Path,
) -> None:
    """对抗测试：非 ASCII 拦截、IPv6 Host 方括号、畸形 chunked、读超时与压缩/冲突头拒绝。"""
    from botbod_hub.security.net_guard import (
        _format_host_header,
        _read_bounded_chunked_body,
    )

    # 1. 非 ASCII URL 直接在语法层按 SSRF_INVALID_URL 拦截，绝不逃逸 UnicodeEncodeError
    with pytest.raises(NetGuardError) as exc_non_ascii:
        validate_https_url_syntax("https://cdn.example.com/图片.jpg")
    assert exc_non_ascii.value.code == "SSRF_INVALID_URL"

    # 2. IPv6 字面量 URL 规范生成带方括号的 Host 头与审计摘要
    host_v6, target_v6, port_v6, summary_v6 = validate_https_url_syntax(
        "https://[2606:2800:220:1:248:1893:25c8:1946]/img.png?k=secret"
    )
    assert host_v6 == "2606:2800:220:1:248:1893:25c8:1946"
    assert _format_host_header(host_v6) == "[2606:2800:220:1:248:1893:25c8:1946]"
    assert target_v6 == "/img.png?k=secret"
    assert port_v6 == 443
    assert summary_v6 == "https://[2606:2800:220:1:248:1893:25c8:1946]/img.png"

    # 3. 畸形 chunked 帧（0x 前缀、尾部非 CRLF、截断、超长长度行）均转为 NetGuardError
    for bad_chunked in (
        b"0x5\r\nhello\r\n0\r\n\r\n",
        b"5\r\nhelloXX0\r\n\r\n",
        b"5\r\nhello",
        b"5\nhello\r\n0\r\n\r\n",
        b"1" * 5000 + b"\r\n",
    ):
        reader = asyncio.StreamReader()
        reader.feed_data(bad_chunked)
        reader.feed_eof()
        with pytest.raises(NetGuardError) as exc_bad:
            await _read_bounded_chunked_body(
                reader,
                max_bytes=1024,
                deadline=asyncio.get_running_loop().time() + 100.0,
                safe_url_summary="https://cdn.example.com/chunked",
            )
        assert exc_bad.value.code == "SSRF_MALFORMED_RESPONSE"

    # 4. 真实本地 TLS 服务：压缩编码拒绝、冲突双 Content-Length 拒绝、响应头超时归口 NetGuardError
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.datetime.now(datetime.UTC)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "adv.example.test")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("adv.example.test")]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "adv_cert.pem"
    key_path = tmp_path / "adv_key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(str(cert_path), str(key_path))
    client_ctx = ssl.create_default_context(cafile=str(cert_path))

    async def handle_adv(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            req = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            first = req.splitlines()[0]
            if " /gzip " in first:
                resp = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    b"Content-Encoding: gzip\r\n"
                    b"Content-Length: 4\r\n\r\n1234"
                )
            elif " /te-gzip " in first:
                resp = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    b"Transfer-Encoding: gzip, chunked\r\n\r\n0\r\n\r\n"
                )
            elif " /dup-cl " in first:
                resp = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    b"Content-Length: 10\r\n"
                    b"Content-Length: 20\r\n\r\n0123456789"
                )
            elif " /slow-head " in first:
                await asyncio.sleep(0.5)
                resp = b"HTTP/1.1 200 OK\r\n\r\n"
            elif " /chunked-oversize " in first:
                # 响应头与第一块合并发送触发预读分支，流式超限立即中断
                resp = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    b"Transfer-Encoding: CHUNKED\r\n\r\n"
                    + b"400\r\n"
                    + (b"A" * 1024)
                    + b"\r\n0\r\n\r\n"
                )
            else:
                resp = b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n"
            writer.write(resp)
            await writer.drain()
        except Exception:  # noqa: BLE001
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle_adv, "127.0.0.1", 0, ssl=server_ctx)
    port = server.sockets[0].getsockname()[1]
    async with server:
        for path, exp_code, read_t, max_b in (
            ("/gzip", "SSRF_UNSUPPORTED_ENCODING", 5.0, 4096),
            ("/te-gzip", "SSRF_UNSUPPORTED_ENCODING", 5.0, 4096),
            ("/dup-cl", "SSRF_MALFORMED_RESPONSE", 5.0, 4096),
            ("/slow-head", "SSRF_READ_TIMEOUT", 0.1, 4096),
            ("/chunked-oversize", "SSRF_PAYLOAD_TOO_LARGE", 5.0, 256),
        ):
            with pytest.raises(NetGuardError) as exc_case:
                await _default_pinned_https_get(
                    "127.0.0.1",
                    "adv.example.test",
                    port,
                    path,
                    5.0,
                    read_t,
                    max_b,
                    client_ctx,
                )
            assert exc_case.value.code == exp_code
