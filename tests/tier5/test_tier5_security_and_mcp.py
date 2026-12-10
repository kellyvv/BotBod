"""第 5 层白盒对抗：PolicyEngine 绕过、ApprovalGate 连坐、MCP 空白 node_id 与审计查询。"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from botbod_hub.config import HubConfig
from botbod_hub.core.hub_core import HubCore
from botbod_hub.mcp_server.app import create_mcp_app
from botbod_hub.registry.models import DeviceProtocol, DeviceRegistrationInput
from botbod_hub.security.approval import ApprovalDecisionValue, ApprovalGate
from botbod_hub.security.ledger import AuditLedger
from botbod_hub.security.policy import (
    PolicyContext,
    PolicyEngine,
    RuleAction,
    _fold_shell_quotes_and_escapes,
)
from mcp.server.auth.provider import AccessToken

from .conftest import build_test_device_input


@pytest.mark.parametrize(
    "obfuscated_cmd",
    [
        "su''do rm -rf /",
        'su""do id',
        r"s\udo cat /etc/passwd",
        r"/usr/bin/s\udo -n true",
    ],
)
def test_policy_engine_blocks_quoted_and_escaped_sudo(
    isolated_hub_config: HubConfig,
    obfuscated_cmd: str,
) -> None:
    """对抗 M-06(1)：带单双引号拼接或反斜杠转义的特权命令仍必须被阻断，严禁降级为 CONFIRM。"""
    engine = PolicyEngine(config=isolated_hub_config)
    decision = engine.evaluate(PolicyContext(command="system.run", params={"cmd": obfuscated_cmd}))
    assert decision.allowed is False
    assert decision.action == RuleAction.BLOCK


@pytest.mark.parametrize(
    ("command", "uri_path"),
    [
        ("file.read", "file://127.0.0.1/etc/shadow"),
        ("file.read", "file://[::1]/etc/passwd"),
        ("file.read", "file://attacker.invalid/etc/shadow"),
        ("file.write", "file://127.0.0.1/etc/cron.d/pwn"),
    ],
)
def test_policy_engine_blocks_host_file_uri_bypass(
    isolated_hub_config: HubConfig,
    command: str,
    uri_path: str,
) -> None:
    """对抗 M-06(2)：含 127.0.0.1 / [::1] / 远端主机名的 file:// URI 必须被拦截。"""
    engine = PolicyEngine(config=isolated_hub_config)
    decision = engine.evaluate(PolicyContext(command=command, params={"path": uri_path}))
    assert decision.allowed is False
    assert decision.action == RuleAction.BLOCK


@pytest.mark.parametrize(
    "obfuscated_cmd",
    [
        "s$''udo id",
        "sudo\x00 id",
        's""udo id',
        "su\\do id",
        's$""udo id',
        r"$'\x73\x75\x64\x6f' id",
        r"$'\163udo' id",
        r"$'sudo\x00' id",
    ],
)
def test_policy_engine_blocks_ansi_c_quotes_and_nul_sudo(
    isolated_hub_config: HubConfig,
    obfuscated_cmd: str,
) -> None:
    """对抗 M-06 第 2 轮：拦截 $''/$""/十六进制与八进制 ANSI-C 拼接及空字节绕过。"""
    engine = PolicyEngine(config=isolated_hub_config)
    decision = engine.evaluate(PolicyContext(command="system.run", params={"cmd": obfuscated_cmd}))
    assert decision.allowed is False
    assert decision.action == RuleAction.BLOCK


@pytest.mark.parametrize(
    "safe_cmd",
    [
        'echo "hello"',
        "echo $'safe text'",
        "cat /tmp/sudo_note.txt",
    ],
)
def test_policy_engine_keeps_safe_system_run_at_confirm(
    isolated_hub_config: HubConfig,
    safe_cmd: str,
) -> None:
    """正向基线：常规安全命令不被 sudo 防绕过规则误杀，维持人工确认动作。"""
    engine = PolicyEngine(config=isolated_hub_config)
    decision = engine.evaluate(PolicyContext(command="system.run", params={"cmd": safe_cmd}))
    assert decision.allowed is False
    assert decision.action == RuleAction.CONFIRM


@pytest.mark.parametrize(
    ("command", "malicious_path"),
    [
        ("file.read", "file:///%65tc/shadow"),
        ("file.read", "file:///etc/%2e%2e/etc/shadow"),
        ("file.read", "file:///%2565tc/shadow"),
        ("file.read", r"\\127.0.0.1\c$\Windows\System32\config\SAM"),
        ("file.read", r"\\localhost\c$\Windows\System32\config\SYSTEM"),
        ("file.read", r"\\0.0.0.0\etc\shadow"),
        ("file.read", r"\\[::1]\c$\Windows\System32\config\SECURITY"),
        ("file.read", "file:///tmp/%00safe.txt"),
        ("file.read", "file:///C:/Windows/System32/config/SAM"),
        ("file.write", "file:///%65tc/shadow"),
        ("file.write", r"\\127.0.0.1\c$\Windows\System32\config\SAM"),
    ],
)
def test_policy_engine_blocks_encoded_uri_and_unc_on_online_device(
    started_hub: HubCore,
    command: str,
    malicious_path: str,
) -> None:
    """对抗 M-06 第 2 轮：真实在线设备下拦截单/多重 URL 编码、UNC 回环与敏感注册表路径。"""
    started_hub.registry.register_or_update(
        DeviceRegistrationInput(
            node_id="n1",
            protocol=DeviceProtocol.BBP_LITE,
            display_name="n1",
            platform="linux",
            firmware_version="1.0.0",
            device_family="linux",
            model_id="linux",
            commands_v2={"file.read": {}},
        )
    )
    device_state = started_hub.registry.get_policy_state("n1")
    assert device_state is not None
    assert device_state.online is True

    decision = started_hub.policy.evaluate(
        PolicyContext(
            command=command,
            node_id="n1",
            params={"path": malicious_path},
            device=device_state,
        )
    )
    assert decision.allowed is False
    assert decision.action == RuleAction.BLOCK


def test_policy_engine_allows_safe_file_uri_on_online_device(
    started_hub: HubCore,
) -> None:
    """正向基线对照：真实在线授权设备读取合法 file:///tmp/safe.txt 必须放行 ALLOW。"""
    started_hub.registry.register_or_update(
        DeviceRegistrationInput(
            node_id="n1",
            protocol=DeviceProtocol.BBP_LITE,
            display_name="n1",
            platform="linux",
            firmware_version="1.0.0",
            device_family="linux",
            model_id="linux",
            commands_v2={"file.read": {}},
        )
    )
    device_state = started_hub.registry.get_policy_state("n1")
    assert device_state is not None
    assert device_state.online is True

    decision = started_hub.policy.evaluate(
        PolicyContext(
            command="file.read",
            node_id="n1",
            params={"path": "file:///tmp/safe.txt"},
            device=device_state,
        )
    )
    assert decision.allowed is True
    assert decision.action == RuleAction.ALLOW


@pytest.mark.parametrize(
    "obfuscated_cmd",
    [
        "su\\\ndo id",
        '"su\\\ndo" id',
        "/usr/bin/su\\\ndo id",
        "su\\\r\ndo id",
        r"$'\x53\x55\x44\x4f' id",
        r"$'\123\125\104\117' id",
        r"$'\u0053udo' id",
    ],
)
def test_policy_engine_blocks_line_continuation_and_uppercase_ansi_c_sudo(
    isolated_hub_config: HubConfig,
    obfuscated_cmd: str,
) -> None:
    """对抗 M-06 第 3 轮：拦截 POSIX 反斜杠行续接与 ANSI-C 解码还原大写 SUDO 绕过。"""
    engine = PolicyEngine(config=isolated_hub_config)
    decision = engine.evaluate(PolicyContext(command="system.run", params={"cmd": obfuscated_cmd}))
    assert decision.allowed is False
    assert decision.action == RuleAction.BLOCK


@pytest.mark.parametrize(
    "safe_multiline_cmd",
    [
        "echo \\\nsafe",
        "echo ok\nls /tmp",
    ],
)
def test_policy_engine_keeps_safe_multiline_and_continuation_at_confirm(
    isolated_hub_config: HubConfig,
    safe_multiline_cmd: str,
) -> None:
    """正向基线对照：含安全反斜杠行续接与普通多行指令维持人工确认动作。"""
    engine = PolicyEngine(config=isolated_hub_config)
    decision = engine.evaluate(
        PolicyContext(command="system.run", params={"cmd": safe_multiline_cmd})
    )
    assert decision.allowed is False
    assert decision.action == RuleAction.CONFIRM


@pytest.mark.parametrize(
    ("command", "malicious_path"),
    [
        ("file.read", "file:/root/.bashrc"),
        ("file.read", "file:/var/lib/botbod/secrets/key"),
        ("file.write", "file:/etc/cron.d/pwn"),
        ("file.write", "file:/usr/local/bin/evil"),
        ("file.read", "file:////127.0.0.1/c$/Users/secret.txt"),
        ("file.read", "file:////evil.invalid/tmp/secret.txt"),
        ("file.read", r"file://\\127.0.0.1\tmp\safe.txt"),
        ("file.read", "//evil.invalid/tmp/safe.txt"),
        ("file.write", "file:////evil.invalid/tmp/secret.txt"),
        ("file.write", "//evil.invalid/tmp/safe.txt"),
    ],
)
def test_policy_engine_blocks_single_slash_file_uri_and_multi_slash_unc_on_online_device(
    started_hub: HubCore,
    command: str,
    malicious_path: str,
) -> None:
    """对抗 M-06 第 3 轮：真实在线授权设备上拦截单斜杠 file:/ 敏感路径与混合/多斜杠 UNC 变体。"""
    started_hub.registry.register_or_update(
        DeviceRegistrationInput(
            node_id="n1",
            protocol=DeviceProtocol.BBP_LITE,
            display_name="n1",
            platform="linux",
            firmware_version="1.0.0",
            device_family="linux",
            model_id="linux",
            commands_v2={"file.read": {}, "file.write": {}},
        )
    )
    device_state = started_hub.registry.get_policy_state("n1")
    assert device_state is not None
    assert device_state.online is True

    decision = started_hub.policy.evaluate(
        PolicyContext(
            command=command,
            node_id="n1",
            params={"path": malicious_path},
            device=device_state,
        )
    )
    assert decision.allowed is False
    assert decision.action == RuleAction.BLOCK


@pytest.mark.parametrize(
    "safe_uri",
    [
        "file:///tmp/safe.txt",
        "file:/tmp/safe.txt",
    ],
)
def test_policy_engine_allows_safe_triple_and_single_slash_file_uri_on_online_device(
    started_hub: HubCore,
    safe_uri: str,
) -> None:
    """正向基线：真实在线授权设备读取合法 file:///tmp/safe.txt 与 file:/tmp/safe.txt 放行 ALLOW。"""
    started_hub.registry.register_or_update(
        DeviceRegistrationInput(
            node_id="n1",
            protocol=DeviceProtocol.BBP_LITE,
            display_name="n1",
            platform="linux",
            firmware_version="1.0.0",
            device_family="linux",
            model_id="linux",
            commands_v2={"file.read": {}, "file.write": {}},
        )
    )
    device_state = started_hub.registry.get_policy_state("n1")
    assert device_state is not None
    assert device_state.online is True

    decision = started_hub.policy.evaluate(
        PolicyContext(
            command="file.read",
            node_id="n1",
            params={"path": safe_uri},
            device=device_state,
        )
    )
    assert decision.allowed is True
    assert decision.action == RuleAction.ALLOW


@pytest.mark.asyncio
async def test_approval_gate_on_created_failure_does_not_fail_close_sibling_prompts(
    isolated_hub_config: HubConfig,
) -> None:
    """对抗 M-07：同节点审批 B 的弹窗下发失败仅可自闭锁 B，严禁连坐强行拒绝已在等待的合法审批 A。"""
    gate = ApprovalGate(config=isolated_hub_config)
    prompt_a_ready = asyncio.Event()
    captured_a_ids: dict[str, str] = {}

    async def _ok_on_created(prompt: Any) -> None:
        captured_a_ids["approval_id"] = prompt.approval_id
        captured_a_ids["interaction_id"] = prompt.interaction_id
        captured_a_ids["nonce_token"] = prompt.nonce_token
        prompt_a_ready.set()

    async def _fail_on_created(_prompt: Any) -> None:
        raise RuntimeError("transient websocket failure")

    task_a = asyncio.create_task(
        gate.create_and_wait(
            node_id="node-coop",
            bot_id="bot-a",
            action="tool_a",
            title="A",
            summary="A",
            risk_level="high",
            timeout_seconds=2.0,
            on_created=_ok_on_created,
        )
    )
    await prompt_a_ready.wait()

    res_b = await gate.create_and_wait(
        node_id="node-coop",
        bot_id="bot-a",
        action="tool_b",
        title="B",
        summary="B",
        risk_level="high",
        timeout_seconds=2.0,
        on_created=_fail_on_created,
    )
    assert res_b.fail_closed is True
    assert res_b.approved is False

    # 审批 A 此时仍必须保持 PENDING 状态且可被正常批准
    assert not task_a.done()
    ack = gate.resolve(
        approval_id=captured_a_ids["approval_id"],
        node_id="node-coop",
        interaction_id=captured_a_ids["interaction_id"],
        nonce_token=captured_a_ids["nonce_token"],
        decision=ApprovalDecisionValue.APPROVE,
        source="physical_button",
    )
    assert ack.accepted is True
    res_a = await task_a
    assert res_a.approved is True
    assert res_a.fail_closed is False


@pytest.mark.asyncio
async def test_mcp_middleware_rejects_blank_node_id_with_403_like_omitted(
    started_hub: HubCore,
) -> None:
    """对抗 M-08：OPTIONAL_NODE_TOOLS 传全空白与省略 node_id 均须经中间件拦截 403。"""
    started_hub.registry.register_or_update(
        build_test_device_input("locked-dev", allowed_bots=("only-bot-a",))
    )

    class _StaticVerifier:
        async def verify_token(self, token: str) -> AccessToken | None:
            if token == "bot-b-tok":
                return AccessToken(
                    token=token,
                    client_id="bot:other-bot",
                    scopes=["physical:speak"],
                    expires_at=int(time.time()) + 300,
                )
            return None

    mcp_asgi = create_mcp_app(
        started_hub,
        stateless_http=True,
        token_verifier=_StaticVerifier(),  # type: ignore[arg-type]
    )
    async with mcp_asgi.router.lifespan_context(mcp_asgi):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=mcp_asgi),
            base_url="http://mcp.test",
        ) as client:
            headers = {
                "Authorization": "Bearer bot-b-tok",
                "Accept": "application/json, text/event-stream",
            }
            omitted_resp = await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "botbod_speak", "arguments": {"text": "hi"}},
                },
            )
            blank_resp = await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "botbod_speak",
                        "arguments": {"node_id": "   ", "text": "hi"},
                    },
                },
            )

    assert omitted_resp.status_code == 403
    assert blank_resp.status_code == 403


def test_audit_ledger_query_descending_returns_latest_and_preserves_pagination(
    tmp_path: Path,
) -> None:
    """对抗 L-03：AuditLedger.query 支持 descending=True 倒序返回最新记录及分页有序性。"""
    jsonl_path = tmp_path / "audit.jsonl"
    db_path = tmp_path / "audit.db"
    ledger = AuditLedger(jsonl_path, db_path=db_path)

    commands = [
        "system.info",
        "file.read",
        "system.info",
        "device.speak",
        "system.info",
    ]
    for idx, cmd in enumerate(commands, start=1):
        ledger.append_record(
            command=cmd,
            params={"seq_marker": idx},
            layer1="allow",
            layer2="none",
            final="allow",
            reason=f"step-{idx}",
        )

    # 默认正序分页返回最早两条
    asc_page = ledger.query(limit=2)
    assert [entry.seq for entry in asc_page] == [1, 2]

    # 倒序分页必须返回最新的两条且按 seq 严格降序排列
    desc_page = ledger.query(limit=2, descending=True)
    assert [entry.seq for entry in desc_page] == [5, 4]

    # 带过滤条件倒序查询必须命中最后匹配的记录，而非截取前 N 条后再倒序
    filtered_desc = ledger.query(limit=2, command="system.info", descending=True)
    assert [entry.seq for entry in filtered_desc] == [5, 3]

    # 仅 JSONL 降级查询分支也必须保持完全一致的倒序分页语义
    jsonl_only = AuditLedger(jsonl_path, db_path=None)
    assert [entry.seq for entry in jsonl_only.query(limit=3)] == [1, 2, 3]
    assert [entry.seq for entry in jsonl_only.query(limit=2, descending=True)] == [5, 4]
    assert [
        entry.seq for entry in jsonl_only.query(limit=2, command="system.info", descending=True)
    ] == [5, 3]


@pytest.mark.parametrize(
    "obfuscated_cmd",
    [
        r"sh -c $'su\x5c\x0ado id'",
        r"sh -c $'su\134\012do id'",
        "sh -c $'su\\\ndo id'",
        "sh -c $'su\\\\\ndo id'",
        "sh -c $'su\\\\\\\ndo id'",
        "$\\\n'\\x73\\x75\\x64\\x6f' id",
    ],
)
def test_policy_engine_blocks_nested_encoded_continuation_and_dollar_pre_continuation_sudo(
    isolated_hub_config: HubConfig,
    obfuscated_cmd: str,
) -> None:
    """对抗第 4 轮：拦截单行编码内层行续接、多反斜杠内层续接与 $ 间词法前续接 sudo。"""
    engine = PolicyEngine(config=isolated_hub_config)
    decision = engine.evaluate(PolicyContext(command="system.run", params={"cmd": obfuscated_cmd}))
    assert decision.allowed is False
    assert decision.action == RuleAction.BLOCK


def test_policy_engine_preserves_posix_single_quote_literal_and_safe_multiline(
    isolated_hub_config: HubConfig,
) -> None:
    """正向基线对照：普通单引号内反斜杠换行遵循 POSIX 字面保持，安全多行维持 CONFIRM。"""
    assert _fold_shell_quotes_and_escapes("'a\\\nb'") == "a\\\nb"
    engine = PolicyEngine(config=isolated_hub_config)
    for safe_cmd in ("echo 'hello\\\nworld'", "echo \\\nsafe", "echo ok\nls /tmp"):
        decision = engine.evaluate(PolicyContext(command="system.run", params={"cmd": safe_cmd}))
        assert decision.allowed is False
        assert decision.action == RuleAction.CONFIRM


@pytest.mark.parametrize(
    ("command", "malicious_path"),
    [
        ("file.read", "file://127.0.0.1/c$/Users/secret.txt"),
        ("file.read", "file:%2f%2f127.0.0.1/c$/secret.txt"),
        ("file.write", "file://localhost/c$/Users/secret.txt"),
        ("file.read", "file://[::1]/admin$/secret.txt"),
    ],
)
def test_policy_engine_blocks_loopback_admin_share_file_uri_on_online_device(
    started_hub: HubCore,
    command: str,
    malicious_path: str,
) -> None:
    """对抗第 4 轮：在真实在线设备上拦截回环主机管理共享 URI（含百分号编码绕过）。"""
    started_hub.registry.register_or_update(
        DeviceRegistrationInput(
            node_id="n1",
            protocol=DeviceProtocol.BBP_LITE,
            display_name="n1",
            platform="linux",
            firmware_version="1.0.0",
            device_family="linux",
            model_id="linux",
            commands_v2={"file.read": {}, "file.write": {}},
        )
    )
    device_state = started_hub.registry.get_policy_state("n1")
    assert device_state is not None

    bad_decision = started_hub.policy.evaluate(
        PolicyContext(
            command=command,
            node_id="n1",
            params={"path": malicious_path},
            device=device_state,
        )
    )
    assert bad_decision.allowed is False
    assert bad_decision.action == RuleAction.BLOCK

    for safe_uri in (
        "file:///tmp/safe.txt",
        "file:/tmp/safe.txt",
        "file://localhost/tmp/safe.txt",
    ):
        ok_decision = started_hub.policy.evaluate(
            PolicyContext(
                command="file.read",
                node_id="n1",
                params={"path": safe_uri},
                device=device_state,
            )
        )
        assert ok_decision.allowed is True
        assert ok_decision.action == RuleAction.ALLOW
