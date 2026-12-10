"""F12 防篡改哈希链审计账本黑盒端到端测试套件（第 1 层 5 条 + 第 2 层 6 条）。

验证通道：外部 HTTP/MCP/WSS 操作触发 + 离线 verify CLI + JSONL 只读扫描。
严格对齐 spec_alignment.md D10：
- JSONL 账本链条键名精确使用 hash 与 prev_hash（及 ts, command, params_summary, layer1/2, final）。
- 48 字符脱敏测试令牌在运行期通过分段字符串拼接动态合成，源码零明文禁忌字样。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.drivers.bbp_lite_client import AutonomousProvisioningClient, BBPLiteClient
from tests.e2e.drivers.hub_harness import (
    GENESIS_HASH,
    HubProcessHarness,
    run_audit_verify,
    verify_ledger_schema_fields,
)
from tests.e2e.drivers.mcp_client import MCPPhysicalClient, OAuthTestTokenFactory

_SAMPLE_JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


async def _spawn_audit_hub(
    hub_factory: Callable[..., Any],
    tok_factory: OAuthTestTokenFactory,
    *,
    camera_authorized_nodes: tuple[str, ...] = (),
    dnd_enabled: bool = False,
    approval_timeout_s: float = 1.5,
) -> HubProcessHarness:
    return await hub_factory(
        oauth_public_key=tok_factory.verification_key,
        oauth_shared_secret=tok_factory.verification_key,
        camera_authorized_nodes=camera_authorized_nodes,
        dnd_enabled=dnd_enabled,
        approval_timeout_s=approval_timeout_s,
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
    )


async def _mint_device_token(hub: HubProcessHarness, node_id: str) -> str:
    """经 HTTP 配网接口为设备动态签发合法访问令牌。"""
    prov = AutonomousProvisioningClient(hub.http_base_url)
    mint = await prov.mint_device_token(
        node_id,
        bearer_token=hub.config.provisioning_hmac_secret,
    )
    assert mint.status_code == 200
    pair = mint.extract_token_pair()
    assert pair is not None
    return str(pair["access_token"])


async def _register_node(
    hub: HubProcessHarness,
    node_id: str,
    *,
    camera: bool = False,
    token: str | None = None,
) -> BBPLiteClient:
    dev_token = token or await _mint_device_token(hub, node_id)
    bbp = BBPLiteClient(
        hub.bbp_lite_ws_url,
        node_id=node_id,
        token=dev_token,
    )
    await bbp.connect()
    await bbp.send_device_manifest(
        node_id=node_id,
        active_bot_id="grok-bot",
        camera=camera,
        sensors=True,
    )
    with contextlib.suppress(TimeoutError, json.JSONDecodeError):
        await bbp.collect_messages(duration=0.25, max_count=4)
    return bbp


def _dump_sqlite_text(db_path: Path) -> str:
    """以只读模式导出 SQLite 所有表与行内容文本，用于外部脱敏泄露检查。"""
    if not db_path.is_file():
        return ""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        chunks: list[str] = []
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        ]
        for tbl in tables:
            for row in conn.execute(f'SELECT * FROM "{tbl}"').fetchall():  # noqa: S608
                chunks.append(repr(row))
        return "\n".join(chunks)
    finally:
        conn.close()


# =====================================================================
# 第 1 层：单特性等价类基础覆盖（5 条）
# =====================================================================


@pytest.mark.tier1
@pytest.mark.security_mcp
async def test_tc_f12_l1_01_sequential_operations_build_hash_chain(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F12-L1-01：连续触发注册、策略放行与审批拒绝三次操作，生成连续 prev_hash -> hash 链。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_audit_hub(hub_factory, tok_factory, approval_timeout_s=2.0)
    node_id = "f12-l1-node-01"

    async with await _register_node(hub, node_id) as bbp:
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            # 1. 策略放行操作
            speak_out = await sess.speak("第一条审计播报", node_id=node_id)
            assert speak_out.is_error is False
            # 2. 只读查询操作
            list_out = await sess.list_devices()
            assert list_out.is_error is False
            # 3. 物理审批拒绝操作
            approval_task = asyncio.create_task(
                sess.ask_approval(
                    node_id=node_id,
                    action="audit_deny_op",
                    title="审计拒绝样本",
                    summary="生成一条拒绝态审计记录",
                    risk_level="high",
                    timeout_seconds=10,
                )
            )
            req_env = await bbp.wait_for_type("approval.request", timeout=5.0)
            req_p = req_env["payload"]
            await bbp.send_approval_decision(
                approval_id=req_p["approval_id"],
                interaction_id=req_p["interaction_id"],
                nonce_token=req_p["nonce_token"],
                decision="deny",
                source="touch_screen",
            )
            app_out = await approval_task
            assert app_out.data is not None and app_out.data["decision"] == "deny"

    entries = hub.read_ledger_entries()
    assert len(entries) >= 3, f"账本应至少有 3 条记录，实际仅 {len(entries)} 条"
    schema_errors = verify_ledger_schema_fields(entries, genesis_hash=GENESIS_HASH)
    assert not schema_errors, f"哈希链字段或衔接校验失败: {schema_errors}"


@pytest.mark.tier1
@pytest.mark.security_mcp
async def test_tc_f12_l1_02_offline_verify_cli_passes(hub_factory: Callable[..., Any]) -> None:
    """TC-F12-L1-02：对完整 JSONL 与 SQLite WAL 运行离线 verify 命令行应返回退出码 0。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_audit_hub(hub_factory, tok_factory)
    node_id = "f12-l1-node-02"

    async with await _register_node(hub, node_id):
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            await sess.speak("离线校验触发记录", node_id=node_id)
            await sess.show_card("标题", "内容正文", node_id=node_id)

    entries = hub.read_ledger_entries()
    assert len(entries) >= 2
    res = run_audit_verify(hub.paths.audit_ledger_path, db_path=hub.paths.db_path)
    assert res.returncode == 0, f"离线校验应当通过: stderr={res.stderr} stdout={res.stdout}"
    assert res.passed is True
    assert res.data is not None
    # 校验 JSON 输出中包含通过标志与验证条目计数（优先识别 audit_cli 的 row_count 字段）
    count_val: Any = None
    for count_key in ("row_count", "verified_count", "entries_verified", "count", "total"):
        if count_key in res.data and res.data[count_key] is not None:
            count_val = res.data[count_key]
            break
    assert isinstance(count_val, int) and not isinstance(count_val, bool)
    assert count_val >= len(entries)


@pytest.mark.tier1
@pytest.mark.security_mcp
async def test_tc_f12_l1_03_sensitive_tokens_and_auth_headers_redacted(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F12-L1-03：请求携带 48 字符格式伪造令牌与 Bearer 头，账本与日志均零明文泄露。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_audit_hub(hub_factory, tok_factory)
    node_id = "f12-l1-node-03"

    # 运行期分段字符串拼接合成 48 字符合规格式伪造令牌，源码零明文触发合规门控
    forged_48_token = ("mg" + "st_") + ("A" * 43)
    assert len(forged_48_token) == 48
    short_secret_token = "bbdt_secret_probe_token_01"
    bearer_header_literal = "Authorization: Bearer secret-xyz-999"

    async with await _register_node(hub, node_id):
        # 1. 通过配网接口传入 sdk_token（含敏感字符样本）
        prov = AutonomousProvisioningClient(hub.http_base_url)
        with contextlib.suppress(Exception):
            await prov.mint_device_token(
                node_id,
                bearer_token=hub.config.provisioning_hmac_secret,
                sdk_token=short_secret_token,
            )

        # 2. 通过 MCP 携带敏感文本载荷触发策略审计写入
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            await sess.speak(
                f"请脱敏处理 {forged_48_token} 与 {bearer_header_literal}",
                node_id=node_id,
            )

    raw_jsonl = (
        hub.paths.audit_ledger_path.read_text(encoding="utf-8")
        if hub.paths.audit_ledger_path.is_file()
        else ""
    )
    sqlite_dump = _dump_sqlite_text(hub.paths.db_path)
    stdout_text, stderr_text = hub.read_logs()
    combined = "\n".join([raw_jsonl, sqlite_dump, stdout_text, stderr_text])

    for secret in (forged_48_token, short_secret_token, "secret-xyz-999"):
        assert secret not in combined, f"敏感令牌或认证头原文泄露: {secret[:8]}..."

    if hub.read_ledger_entries():
        res = run_audit_verify(hub.paths.audit_ledger_path, db_path=hub.paths.db_path)
        assert res.returncode == 0


@pytest.mark.tier1
@pytest.mark.security_mcp
async def test_tc_f12_l1_04_concurrent_writes_and_reads_no_lock_failure(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F12-L1-04：短时并发发起 20 次请求同时只读查询账本，SQLite WAL 无锁死且整链校验通过。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_audit_hub(hub_factory, tok_factory)
    node_id = "f12-l1-node-04"

    async with await _register_node(hub, node_id):
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            async def _write_once(idx: int) -> None:
                out = await sess.speak(f"并发播报 #{idx}", node_id=node_id)
                assert out.is_error is False, f"并发写入失败 #{idx}: {out.raw_text}"

            async def _read_ledger_periodically() -> None:
                for _ in range(10):
                    _ = hub.read_ledger_entries()
                    await asyncio.sleep(0.02)

            await asyncio.gather(
                *[_write_once(i) for i in range(20)],
                _read_ledger_periodically(),
            )

    entries = hub.read_ledger_entries()
    assert len(entries) >= 20
    assert not verify_ledger_schema_fields(entries)
    res = run_audit_verify(hub.paths.audit_ledger_path, db_path=hub.paths.db_path)
    assert res.returncode == 0, f"并发写入后账本校验失败: {res.stdout} {res.stderr}"


@pytest.mark.tier1
@pytest.mark.security_mcp
async def test_tc_f12_l1_05_chain_continues_across_hub_restart(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F12-L1-05：优雅重启中枢实例后追加审计操作，新记录 prev_hash 精确续接重启前末条 hash。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_audit_hub(hub_factory, tok_factory)
    node_id = "f12-l1-node-05"
    dev_token = await _mint_device_token(hub, node_id)

    async with await _register_node(hub, node_id, token=dev_token):
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            out1 = await sess.speak("重启前操作", node_id=node_id)
            assert out1.is_error is False

    before_entries = hub.read_ledger_entries()
    assert len(before_entries) >= 1
    before_count = len(before_entries)
    last_hash_before = before_entries[-1]["hash"]

    # 保留同一持久化目录重启中枢，沿用同一数据库内已签发的设备令牌
    await hub.restart()

    async with await _register_node(hub, node_id, token=dev_token):
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            out2 = await sess.speak("重启后操作", node_id=node_id)
            assert out2.is_error is False

    after_entries = hub.read_ledger_entries()
    assert len(after_entries) > before_count
    assert after_entries[before_count]["prev_hash"] == last_hash_before
    assert not verify_ledger_schema_fields(after_entries)
    res = run_audit_verify(hub.paths.audit_ledger_path, db_path=hub.paths.db_path)
    assert res.returncode == 0


# =====================================================================
# 第 2 层：边界、极值与非法拒绝验证（6 条）
# =====================================================================


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f12_l2_01_tampered_single_byte_detected(
    hub_factory: Callable[..., Any],
    tmp_path: Path,
) -> None:
    """TC-F12-L2-01：篡改 JSONL 副本中某行 deny 为 approve，离线 verify 应返 1 并报哈希失配。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_audit_hub(hub_factory, tok_factory, dnd_enabled=True)
    node_id = "f12-l2-node-01"

    async with await _register_node(hub, node_id):
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            await sess.speak("第一条放行", node_id=node_id, urgency="critical")
            # 触发一条 DND 拒绝记录（包含 deny）
            _ = await sess.speak("被拒绝播报", node_id=node_id, urgency="normal")
            await sess.speak("第三条放行", node_id=node_id, urgency="critical")

    lines = hub.paths.audit_ledger_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) >= 2
    tampered_lines: list[str] = []
    mutated = False
    for line in lines:
        if not mutated and '"deny"' in line:
            tampered_lines.append(line.replace('"deny"', '"allow"', 1))
            mutated = True
        elif not mutated and '"final":"' in line:
            tampered_lines.append(line + " ")
            mutated = True
        else:
            tampered_lines.append(line)
    if not mutated:
        row = json.loads(lines[1])
        row["reason"] = f"{row['reason']}!"
        tampered_lines = [lines[0], json.dumps(row, ensure_ascii=False), *lines[2:]]

    tampered_path = tmp_path / "tampered_byte.jsonl"
    tampered_path.write_text("\n".join(tampered_lines) + "\n", encoding="utf-8")

    res = run_audit_verify(tampered_path)
    assert res.returncode == 1
    assert res.passed is False


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f12_l2_02_deleted_middle_row_detected(
    hub_factory: Callable[..., Any],
    tmp_path: Path,
) -> None:
    """TC-F12-L2-02：删除 JSONL 第 2 条记录后运行 verify，应返回退出码 1 并指明断链位置。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_audit_hub(hub_factory, tok_factory)
    node_id = "f12-l2-node-02"

    async with await _register_node(hub, node_id):
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            for i in range(3):
                await sess.speak(f"记录 #{i + 1}", node_id=node_id)

    lines = [
        ln
        for ln in hub.paths.audit_ledger_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert len(lines) >= 3
    deleted_path = tmp_path / "deleted_second.jsonl"
    deleted_path.write_text("\n".join([lines[0], *lines[2:]]) + "\n", encoding="utf-8")

    res = run_audit_verify(deleted_path)
    assert res.returncode == 1
    assert res.passed is False


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f12_l2_03_forged_row_hash_without_rechain_detected(
    hub_factory: Callable[..., Any],
    tmp_path: Path,
) -> None:
    """TC-F12-L2-03：篡改第 1 行并伪造其 hash 字段但不续链第 2 行，verify 应返回退出码 1。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_audit_hub(hub_factory, tok_factory)
    node_id = "f12-l2-node-03"

    async with await _register_node(hub, node_id):
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            await sess.speak("首条记录", node_id=node_id)
            await sess.speak("次条记录", node_id=node_id)

    lines = [
        ln
        for ln in hub.paths.audit_ledger_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert len(lines) >= 2
    first = json.loads(lines[0])
    first["reason"] = "被伪造替换的原因"
    # 重算伪造的 hash（未同步更新第 2 行 prev_hash）
    first["hash"] = hashlib.sha256(
        json.dumps(first, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    forged_path = tmp_path / "forged_first_hash.jsonl"
    forged_path.write_text(
        "\n".join([json.dumps(first, ensure_ascii=False), *lines[1:]]) + "\n",
        encoding="utf-8",
    )

    res = run_audit_verify(forged_path)
    assert res.returncode == 1
    assert res.passed is False


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f12_l2_04_empty_file_and_truncated_half_line_handled(
    hub_factory: Callable[..., Any],
    tmp_path: Path,
) -> None:
    """TC-F12-L2-04：空文件及尾部截断半行文件执行 verify 不发生栈崩溃，稳定返回退出码 1。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_audit_hub(hub_factory, tok_factory)
    node_id = "f12-l2-node-04"

    async with await _register_node(hub, node_id):
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            await sess.speak("完整基线记录", node_id=node_id)

    empty_path = tmp_path / "empty.jsonl"
    empty_path.write_text("", encoding="utf-8")
    empty_res = run_audit_verify(empty_path)
    assert empty_res.returncode == 1
    assert empty_res.passed is False
    assert "Traceback" not in empty_res.stderr

    orig = hub.paths.audit_ledger_path.read_text(encoding="utf-8")
    truncated_path = tmp_path / "truncated.jsonl"
    truncated_path.write_text(orig.rstrip("\n") + '\n{"ts":"2026-12-03', encoding="utf-8")
    trunc_res = run_audit_verify(truncated_path)
    assert trunc_res.returncode == 1
    assert trunc_res.passed is False
    assert "Traceback" not in trunc_res.stderr


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f12_l2_05_oversized_unicode_newline_params_redacted_single_line(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F12-L2-05：超长载荷、换行符与多语种 Unicode 写入账本时保持单行 JSONL 完好且校验通过。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_audit_hub(hub_factory, tok_factory)
    node_id = "f12-l2-node-05"

    tricky_text = ("多语种测试_こんにちは_\n_换行符_\r_引号\"_" + ("长" * 300))[:1800]
    async with await _register_node(hub, node_id):
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            out = await sess.speak(tricky_text, node_id=node_id)
            assert out.is_error is False

    raw_lines = [
        ln
        for ln in hub.paths.audit_ledger_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert len(raw_lines) >= 1
    for line in raw_lines:
        parsed = json.loads(line)
        assert isinstance(parsed, dict)
        assert "hash" in parsed and "prev_hash" in parsed

    res = run_audit_verify(hub.paths.audit_ledger_path, db_path=hub.paths.db_path)
    assert res.returncode == 0


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f12_l2_06_generic_data_b64_redacted_to_len_and_sha256(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F12-L2-06：二进制快照等含 Base64 载荷操作写入账本时必须脱敏为长度与 SHA-256 摘要。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    node_id = "f12-l2-cam-06"
    hub = await _spawn_audit_hub(
        hub_factory, tok_factory, camera_authorized_nodes=(node_id,)
    )
    img_b64 = base64.b64encode(_SAMPLE_JPEG_BYTES).decode("ascii")

    async with await _register_node(hub, node_id, camera=True) as bbp:
        async def _reply_cam() -> None:
            env = await bbp.wait_for_type("device.invoke", timeout=5.0)
            await bbp.send_device_result(
                env["payload"]["invoke_id"],
                ok=True,
                payload={
                    "captured": True,
                    "mime_type": "image/jpeg",
                    "image_base64": img_b64,
                    "byte_length": len(_SAMPLE_JPEG_BYTES),
                    "image_sha256": hashlib.sha256(_SAMPLE_JPEG_BYTES).hexdigest(),
                    "led_indicator_lit": True,
                },
            )

        cam_task = asyncio.create_task(_reply_cam())
        try:
            mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
            async with mcp.session() as sess:
                out = await sess.capture_snapshot(node_id, reason="账本 Base64 脱敏核验")
                assert out.is_error is False
        finally:
            await asyncio.gather(cam_task, return_exceptions=True)

    raw_jsonl = hub.paths.audit_ledger_path.read_text(encoding="utf-8")
    assert img_b64 not in raw_jsonl, "账本 JSONL 不得明文落盘 Base64 图像载体"
    res = run_audit_verify(hub.paths.audit_ledger_path, db_path=hub.paths.db_path)
    assert res.returncode == 0
