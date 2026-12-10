"""字节小豆适配器离线仿真测试辅助模块与双平台可控模拟桩。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sys
from pathlib import Path
from typing import Any

import httpx

_ADAPTER_ROOT = Path(__file__).resolve().parents[1]
_ADAPTER_SRC = _ADAPTER_ROOT / "src"
_REPO_ROOT = _ADAPTER_ROOT.parents[1]

for _path_str in (str(_ADAPTER_SRC), str(_REPO_ROOT)):
    if _path_str not in sys.path:
        sys.path.insert(0, _path_str)

from botbod_adapter_bytedance_xiaodou._sdk_compat import (  # noqa: E402
    ApprovalDecisionInput,
    ApprovalDecisionValue,
    ApprovalSource,
    TurnContext,
    TurnModality,
)


class MutableClock:
    """确定性可控时钟，用于令牌过期与去重 TTL 窗口测试。"""

    def __init__(self, initial: float = 1_700_000_000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class MockOpenPlatformServer:
    """飞书与钉钉开放平台可编程离线 HTTP 仿真服务端（记录全部请求与异常注入）。"""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.feishu_token_calls = 0
        self.feishu_send_calls = 0
        self.feishu_approval_notify_calls = 0
        self.dingtalk_token_calls = 0
        self.dingtalk_send_calls = 0
        self.dingtalk_approval_notify_calls = 0

        self.active_feishu_token = "t-feishu-token-v1"
        self.active_dingtalk_token = "dt-access-token-v1"
        self.feishu_expire_first_send_tokens: set[str] = set()
        self.dingtalk_expire_first_send_tokens: set[str] = set()
        self.feishu_fail_token_refresh = False
        self.feishu_token_refresh_http_401 = False
        self.dingtalk_fail_token_refresh = False
        self.dingtalk_token_refresh_http_401 = False

    def build_transport(self) -> httpx.MockTransport:
        async def _handler(request: httpx.Request) -> httpx.Response:
            raw_body = request.content.decode("utf-8", errors="replace")
            try:
                body_json = json.loads(raw_body) if raw_body else {}
            except json.JSONDecodeError:
                body_json = {"_raw": raw_body}

            self.requests.append(
                {
                    "method": request.method,
                    "host": request.url.host,
                    "path": request.url.path,
                    "query": str(request.url.query),
                    "headers": {k.lower(): v for k, v in request.headers.items()},
                    "json": body_json,
                }
            )

            path = request.url.path
            # 飞书令牌获取端点
            if path == "/open-apis/auth/v3/tenant_access_token/internal":
                self.feishu_token_calls += 1
                if self.feishu_token_refresh_http_401:
                    return httpx.Response(
                        401,
                        json={
                            "code": 10014,
                            "msg": (
                                f"invalid app_secret={body_json.get('app_secret', '')} "
                                f"token={self.active_feishu_token}"
                            ),
                        },
                    )
                if self.feishu_fail_token_refresh:
                    return httpx.Response(
                        200,
                        json={
                            "code": 99991664,
                            "msg": (
                                f"tenant_access_token expired for secret="
                                f"{body_json.get('app_secret', '')}"
                            ),
                        },
                    )
                self.active_feishu_token = f"t-feishu-token-v{self.feishu_token_calls}"
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "msg": "ok",
                        "tenant_access_token": self.active_feishu_token,
                        "expire": 7200,
                    },
                )

            # 飞书发送消息端点
            if path == "/open-apis/im/v1/messages":
                self.feishu_send_calls += 1
                auth_header = request.headers.get("authorization", "")
                token = auth_header.removeprefix("Bearer ").strip()
                if token in self.feishu_expire_first_send_tokens or token == "t-expired-token":
                    return httpx.Response(
                        200,
                        json={
                            "code": 99991663,
                            "msg": f"tenant_access_token expired: {token}",
                        },
                    )
                if token != self.active_feishu_token:
                    return httpx.Response(
                        401,
                        json={"code": 99991661, "msg": "invalid access token"},
                    )
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "msg": "success",
                        "data": {"message_id": f"om_feishu_{self.feishu_send_calls}"},
                    },
                )

            # 飞书独立审批状态通知端点
            if path == "/open-apis/im/v1/approvals/notify":
                self.feishu_approval_notify_calls += 1
                return httpx.Response(200, json={"code": 0, "msg": "recorded"})

            # 钉钉令牌获取端点
            if path == "/v1.0/oauth2/accessToken":
                self.dingtalk_token_calls += 1
                if self.dingtalk_token_refresh_http_401:
                    return httpx.Response(
                        401,
                        json={
                            "code": "invalidClient",
                            "message": (
                                f"bad appSecret={body_json.get('appSecret', '')} "
                                f"accessToken={self.active_dingtalk_token}"
                            ),
                        },
                    )
                if self.dingtalk_fail_token_refresh:
                    return httpx.Response(
                        200,
                        json={
                            "code": "InvalidAuthentication",
                            "message": (
                                f"token expired for appSecret={body_json.get('appSecret', '')}"
                            ),
                        },
                    )
                self.active_dingtalk_token = f"dt-access-token-v{self.dingtalk_token_calls}"
                return httpx.Response(
                    200,
                    json={
                        "accessToken": self.active_dingtalk_token,
                        "expireIn": 7200,
                    },
                )

            # 钉钉机器人发送群消息端点
            if path == "/v1.0/robot/groupMessages/send":
                self.dingtalk_send_calls += 1
                token = request.headers.get("x-acs-dingtalk-access-token", "").strip()
                if token in self.dingtalk_expire_first_send_tokens or token == "dt-expired-token":
                    return httpx.Response(
                        200,
                        json={
                            "code": "InvalidAuthentication",
                            "message": f"accessToken expired: {token}",
                        },
                    )
                if token != self.active_dingtalk_token:
                    return httpx.Response(
                        401,
                        json={"code": "invalidAccessToken", "message": "unauthorized"},
                    )
                return httpx.Response(
                    200,
                    json={"processQueryKey": f"dt_msg_{self.dingtalk_send_calls}"},
                )

            # 钉钉独立审批状态通知端点
            if path == "/v1.0/robot/approvals/notify":
                self.dingtalk_approval_notify_calls += 1
                return httpx.Response(200, json={"status": "recorded"})

            return httpx.Response(404, json={"error": "not_found"})

        return httpx.MockTransport(_handler)


def sign_feishu_callback(
    *,
    timestamp: str,
    nonce: str,
    encrypt_key: str,
    body_bytes: bytes,
) -> dict[str, str]:
    """按飞书开放平台规范生成回调签名请求头。"""
    prefix = f"{timestamp}{nonce}{encrypt_key}".encode()
    sig = hashlib.sha256(prefix + body_bytes).hexdigest()
    return {
        "X-Lark-Request-Timestamp": timestamp,
        "X-Lark-Request-Nonce": nonce,
        "X-Lark-Signature": sig,
    }


def sign_dingtalk_callback(*, timestamp_ms: str, signing_secret: str) -> dict[str, str]:
    """按钉钉开放平台规范生成回调加签请求头。"""
    string_to_sign = f"{timestamp_ms}\n{signing_secret}"
    digest = hmac.new(
        signing_secret.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return {
        "timestamp": timestamp_ms,
        "sign": base64.b64encode(digest).decode("utf-8"),
    }


def make_turn_context(
    *,
    turn_id: str = "turn-001",
    session_id: str = "oc_session_001",
    text: str = "你好，请播报今日天气",
    modality: TurnModality = TurnModality.TEXT,
) -> TurnContext:
    return TurnContext(
        turn_id=turn_id,
        node_id="esp32-s3-box-01",
        bot_id="bytedance-xiaodou",
        session_id=session_id,
        modality=modality,
        text=text,
    )


def make_approval_decision(
    *,
    approval_id: str = "11111111-1111-4111-8111-111111111111",
    interaction_id: str = "22222222-2222-4222-8222-222222222222",
    decision: ApprovalDecisionValue = ApprovalDecisionValue.DENY,
) -> ApprovalDecisionInput:
    return ApprovalDecisionInput(
        approval_id=approval_id,
        interaction_id=interaction_id,
        decision=decision,
        nonce_token="nonce-abcdef-0123456789-abcdef-0123456789",
        source=ApprovalSource.PHYSICAL_BUTTON,
    )
