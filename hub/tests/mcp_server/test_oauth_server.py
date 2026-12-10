"""BotBod 内置标准 MCP OAuth 2.1 授权服务器全流程与安全防回归测试。"""

from __future__ import annotations

import base64
import hashlib
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from botbod_hub.app import create_app
from botbod_hub.config import HubConfig
from botbod_hub.console.bootstrap import apply_auto_bootstrap


def _make_pkce_pair() -> tuple[str, str]:
    verifier = "botbod-pkce-verifier-0123456789abcdefghijklmnopqrstuvwxyz"
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .decode("ascii")
        .rstrip("=")
    )
    return verifier, challenge


def _build_app(tmp_path: Path):
    base_cfg = HubConfig(
        http_host="0.0.0.0",
        http_port=8080,
        mcp_port=8081,
        db_path=tmp_path / "botbod.sqlite3",
        audit_ledger_path=tmp_path / "audit-ledger.jsonl",
        media_stub_mode="enabled",
    )
    cfg, _ = apply_auto_bootstrap(base_cfg, auto_bootstrap=True)
    return create_app(cfg, mount_mcp=True, mount_console=True)


def test_mcp_oauth21_full_discovery_dcr_pkce_refresh_and_restart(tmp_path: Path) -> None:
    """完整验证 RFC 9728/8414 自动发现、动态注册、PKCE S256 授权码换证、刷新及冷重启恢复。"""
    app = _build_app(tmp_path)
    pub_headers = {
        "Host": "demo-public.trycloudflare.com",
        "X-Forwarded-Proto": "https",
    }

    with TestClient(app) as client:
        # 1. 初始化本地管理员口令
        init_r = client.post(
            "/api/console/bootstrap/init",
            json={
                "hub_name": "OAuth 测试中枢",
                "admin_password": "secret-admin-pass-123",
                "network_mode": "lan",
                "public_base_url": "",
            },
        )
        assert init_r.status_code == 200

        # 2. 未带令牌访问 /mcp 应返回 401，且 WWW-Authenticate 指向真实公网元数据地址
        unauth = client.post(
            "/mcp",
            headers={**pub_headers, "Content-Type": "application/json"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        assert unauth.status_code == 401
        www_auth = unauth.headers.get("www-authenticate", "")
        assert (
            "https://demo-public.trycloudflare.com/.well-known/oauth-protected-resource/mcp"
            in www_auth
        )

        # 3. 校验 RFC 9728 与 RFC 8414 动态公网元数据
        pr = client.get("/.well-known/oauth-protected-resource/mcp", headers=pub_headers)
        assert pr.status_code == 200
        pr_json = pr.json()
        assert pr_json["resource"] == "https://demo-public.trycloudflare.com/mcp"
        assert pr_json["authorization_servers"] == ["https://demo-public.trycloudflare.com"]

        as_meta = client.get("/.well-known/oauth-authorization-server", headers=pub_headers)
        assert as_meta.status_code == 200
        as_json = as_meta.json()
        assert as_json["issuer"] == "https://demo-public.trycloudflare.com"
        assert (
            as_json["registration_endpoint"]
            == "https://demo-public.trycloudflare.com/oauth/register"
        )
        assert (
            as_json["authorization_endpoint"]
            == "https://demo-public.trycloudflare.com/oauth/authorize"
        )
        assert as_json["token_endpoint"] == "https://demo-public.trycloudflare.com/oauth/token"
        assert "S256" in as_json["code_challenge_methods_supported"]

        # 4. 动态客户端注册：拒绝非 HTTPS 公网回调，放行合法 HTTPS 回调
        bad_reg = client.post(
            "/oauth/register",
            json={"client_name": "Evil", "redirect_uris": ["http://evil.example.com/cb"]},
        )
        assert bad_reg.status_code == 400

        redirect_uri = "https://chatgpt.com/connector_platform_oauth_redirect"
        reg = client.post(
            "/oauth/register",
            json={
                "client_name": "OpenAI Dots",
                "redirect_uris": [redirect_uri],
                "token_endpoint_auth_method": "none",
            },
        )
        assert reg.status_code == 201
        client_id = reg.json()["client_id"]

        # 5. GET /oauth/authorize 渲染授权页并提取一次性 CSRF
        verifier, challenge = _make_pkce_pair()
        auth_params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": "xyz-state-999",
            "scope": "botbod:physical mcp:tools",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        auth_page = client.get("/oauth/authorize", params=auth_params)
        assert auth_page.status_code == 200
        assert "OpenAI Dots" in auth_page.text
        m_csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', auth_page.text)
        assert m_csrf is not None
        csrf_1 = m_csrf.group(1)

        # 5a. 错误管理员口令必须拒绝并返回 401
        wrong_pwd = client.post(
            "/oauth/authorize",
            data={
                **auth_params,
                "csrf_token": csrf_1,
                "decision": "approve",
                "bot_id": "openai-dots-mcp",
                "admin_password": "wrong-password",
            },
            follow_redirects=False,
        )
        assert wrong_pwd.status_code == 401
        m_csrf2 = re.search(r'name="csrf_token"\s+value="([^"]+)"', wrong_pwd.text)
        assert m_csrf2 is not None
        csrf_2 = m_csrf2.group(1)

        # 5b. 正确管理员口令批准授权并 302 回跳携带 code 与 state
        ok_auth = client.post(
            "/oauth/authorize",
            data={
                **auth_params,
                "csrf_token": csrf_2,
                "decision": "approve",
                "bot_id": "openai-dots-mcp",
                "admin_password": "secret-admin-pass-123",
            },
            follow_redirects=False,
        )
        assert ok_auth.status_code == 302
        loc = ok_auth.headers["location"]
        parsed_cb = urlparse(loc)
        qs = parse_qs(parsed_cb.query)
        assert parsed_cb.scheme == "https" and parsed_cb.netloc == "chatgpt.com"
        assert qs["state"] == ["xyz-state-999"]
        auth_code = qs["code"][0]

        # 6. 令牌换取：错误 PKCE 校验器必须被拒，正确 PKCE 签发真实令牌，且授权码一次性消费
        bad_tok = client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": auth_code,
                "redirect_uri": redirect_uri,
                "code_verifier": "wrong-verifier-value",
            },
        )
        assert bad_tok.status_code == 400

        # 重新授权获取一枚新 code 做正常换证
        auth_page2 = client.get("/oauth/authorize", params=auth_params)
        csrf_3 = re.search(r'name="csrf_token"\s+value="([^"]+)"', auth_page2.text).group(1)  # type: ignore[union-attr]
        ok_auth2 = client.post(
            "/oauth/authorize",
            data={
                **auth_params,
                "csrf_token": csrf_3,
                "decision": "approve",
                "bot_id": "openai-dots-mcp",
                "admin_password": "secret-admin-pass-123",
            },
            follow_redirects=False,
        )
        auth_code2 = parse_qs(urlparse(ok_auth2.headers["location"]).query)["code"][0]

        tok_resp = client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": auth_code2,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            },
        )
        assert tok_resp.status_code == 200
        tok_data = tok_resp.json()
        access_token = tok_data["access_token"]
        refresh_token = tok_data["refresh_token"]
        assert tok_data["token_type"] == "Bearer"

        # 重放同一授权码必须拒绝
        replay = client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": auth_code2,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            },
        )
        assert replay.status_code == 400

        # 7. 携 OAuth 签发的 Bearer 令牌直接调用 /mcp 握手成功
        mcp_init = client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "openai-dots-test", "version": "1.0"},
                },
            },
        )
        assert mcp_init.status_code == 200
        assert mcp_init.headers.get("mcp-session-id")

        # 8. 使用 refresh_token 轮转令牌，旧令牌立即失效、新令牌生效
        ref_resp = client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": refresh_token,
            },
        )
        assert ref_resp.status_code == 200
        new_access = ref_resp.json()["access_token"]
        assert new_access != access_token

        old_call = client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}},
        )
        assert old_call.status_code == 401

    # 9. 模拟中枢冷重启，已签发 OAuth 令牌应自动恢复并保持有效
    app2 = _build_app(tmp_path)
    with TestClient(app2) as client2:
        mcp_after_restart = client2.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {new_access}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "openai-dots-restarted", "version": "1.0"},
                },
            },
        )
        assert mcp_after_restart.status_code == 200
        init_caps = mcp_after_restart.json()["result"]["capabilities"]
        assert init_caps.get("events") == {}
        assert "io.modelcontextprotocol/events" in init_caps.get("extensions", {})
        ext_meta = init_caps["extensions"]["io.modelcontextprotocol/events"]
        assert ext_meta["deliveryModes"] == ["webhook"]


def test_mcp_events_allowed_hosts_env_and_wildcard(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证环境变量显式放行官方回调域名的通配匹配，同时严防内网与环回绕过。"""
    from botbod_hub.config import HubConfig
    from botbod_hub.mcp_server.events import McpEventsConfig, validate_webhook_url

    monkeypatch.setenv(
        "BOTBOD_MCP_EVENTS_ALLOWED_HOSTS",
        "chatgpt.com, *.chatgpt.com, *.openai.com",
    )
    ev_cfg = McpEventsConfig.from_hub_config(HubConfig())
    assert "chatgpt.com" in ev_cfg.allowed_webhook_hosts
    assert "*.openai.com" in ev_cfg.allowed_webhook_hosts

    assert (
        validate_webhook_url(
            "https://events.chatgpt.com/v1/hook",
            allowed_hosts=ev_cfg.allowed_webhook_hosts,
        )
        == "https://events.chatgpt.com/v1/hook"
    )
    assert (
        validate_webhook_url(
            "https://api.openai.com/v1/mcp/callback",
            allowed_hosts=ev_cfg.allowed_webhook_hosts,
        )
        == "https://api.openai.com/v1/mcp/callback"
    )
    with pytest.raises(ValueError):
        validate_webhook_url(
            "https://127.0.0.1/hook",
            allowed_hosts=ev_cfg.allowed_webhook_hosts,
        )
    with pytest.raises(ValueError):
        validate_webhook_url(
            "https://foo.localhost/hook",
            allowed_hosts=frozenset({"*.localhost"}),
        )


def test_mcp_events_strict_wire_format_and_verification_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 OpenAI 2026-07-28 严格 5 字段推送格式与 challenge 环境变量配置生效。"""
    import json

    from botbod_hub.config import HubConfig
    from botbod_hub.mcp_server.events import McpEventsConfig, _serialize_bounded_event_body

    monkeypatch.setenv("BOTBOD_MCP_EVENTS_VERIFY_CHALLENGE", "true")
    monkeypatch.setenv("BOTBOD_MCP_EVENTS_VERIFICATION_TYPE", "verification")
    monkeypatch.setenv("BOTBOD_MCP_EVENTS_STRICT_WIRE_FORMAT", "true")

    ev_cfg = McpEventsConfig.from_hub_config(HubConfig())
    assert ev_cfg.verify_webhook_challenge is True
    assert ev_cfg.verification_event_type == "verification"
    assert ev_cfg.strict_wire_format is True

    strict_raw = _serialize_bounded_event_body(
        event_id="evt_01",
        subscription_id="sub_01",
        name="hardware.voice_message",
        timestamp="2026-12-09T16:45:00Z",
        cursor="cur_0001",
        data={"text": "你好"},
        strict_wire_format=True,
    )
    parsed = json.loads(strict_raw.decode("utf-8"))
    assert set(parsed.keys()) == {"eventId", "name", "timestamp", "cursor", "data"}
    assert "type" not in parsed
    assert "subscriptionId" not in parsed
