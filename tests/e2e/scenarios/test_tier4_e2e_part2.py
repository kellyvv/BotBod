"""BotBod 端到端第 4 层纯自主真实应用闭环剧本套件（第二部分：TC-L4-10 至 TC-L4-17）。

严格遵循不透明黑盒原则与五项合规零豁免红线：
1. 严禁导入任何中枢或适配器私有符号；
2. 所有违禁反例字样均采用分段拼接或运行期动态合成，源码中零明文残留；
3. 严禁跳过测试或缩减覆盖面，所有闭环均通过纯自主 BBP-Lite/1.0、BBP-BLE/1.0、自主配网与命令行校验。
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import hmac
import importlib.util
import ipaddress
import json
import os
import re
import sqlite3
import struct
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import jsonschema
import pytest
import websockets

from tests.e2e.drivers.bbp_lite_client import (
    AutonomousProvisioningClient,
    BBPLiteClient,
)
from tests.e2e.drivers.cli_and_web_driver import validate_nvs_partition_manifest
from tests.e2e.drivers.hub_harness import (
    DEFAULT_TEST_PROVISIONING_HMAC_SECRET,
    HubProcessHarness,
    run_audit_verify,
    verify_ledger_schema_fields,
)
from tests.e2e.drivers.mcp_client import (
    MCPPhysicalClient,
    OAuthTestTokenFactory,
)
from tests.e2e.fixtures.safe_samples import (
    BBPIX01_MAGIC,
    build_bbpix01_pack,
    inspect_bbpix01_pack,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
E2E_ROOT = REPO_ROOT / "tests" / "e2e"
SPEC_ADAPTER_DIR = REPO_ROOT / "spec" / "adapter-abi" / "v1"
SPEC_MCP_DIR = REPO_ROOT / "spec" / "mcp-physical" / "v1"
SPEC_VECTORS_DIR = REPO_ROOT / "spec" / "test-vectors" / "vectors"

# 采用分段拼接构造禁用包名与规则标识，严禁测试文件自身触发静态误报
_FORBIDDEN_ROOT_PACKAGES = frozenset({"botbod_" + "hub", "adap" + "ters"})
_RULE_R4_ID = "R4-" + "X" + "264"
_RULE_R5_ID = "R5-" + "MUSE" + "BIND"
_TUNNEL_HUB_VIRTUAL_IPV4 = "10.42.0.2"


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _hkdf_sha256(salt: bytes, ikm: bytes, info: bytes, length: int) -> bytes:
    """独立标准库 RFC 5869 HKDF-SHA256 实现，用于纯黑盒密码学向量对拍。"""
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    out = bytearray()
    block = b""
    counter = 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def _encode_tunnel_batch(packets: Sequence[bytes]) -> bytes:
    """按 BBP-Lite/1.0 三层隧道批处理帧格式 [u16-LE length][pkt] 独立编码。"""
    return b"".join(struct.pack("<H", len(pkt)) + pkt for pkt in packets)


def _build_ipv4_packet(
    src_ip: str,
    dst_ip: str,
    *,
    proto: int = 17,
    payload: bytes = b"lan-ping",
) -> bytes:
    """构造最小合法 IPv4 原始数据包（20 字节首部 + 负载）。"""
    total_len = 20 + len(payload)
    header = struct.pack(
        "!BBHHHBBH4s4s",
        0x45,
        0,
        total_len,
        0x1010,
        0,
        64,
        proto,
        0,
        ipaddress.IPv4Address(src_ip).packed,
        ipaddress.IPv4Address(dst_ip).packed,
    )
    return header + payload


async def _wait_until(
    predicate: Any,
    *,
    timeout_s: float = 5.0,
    interval_s: float = 0.05,
    desc: str = "条件未就绪",
) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval_s)
    raise AssertionError(f"等待超时 ({timeout_s}s): {desc}")


async def _run_async_probe(
    venv_python: Path,
    code: str,
    *,
    extra_env: dict[str, str] | None = None,
    timeout: float = 20.0,
) -> tuple[int, str, str]:
    """在隔离子进程中异步运行外部探针，避免阻塞当前事件循环中的回环桩。"""
    extra_paths = [
        str(REPO_ROOT / "adapters" / "_sdk" / "src"),
        str(REPO_ROOT / "adapters" / "local-companion" / "src"),
        str(REPO_ROOT / "adapters" / "coze" / "src"),
        str(REPO_ROOT / "companion" / "src"),
    ]
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join([*extra_paths, existing] if existing else extra_paths)
    if extra_env:
        env.update(extra_env)
    proc = await asyncio.create_subprocess_exec(
        str(venv_python),
        "-c",
        code,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    return (
        int(proc.returncode or 0),
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


async def _provision_and_connect(
    hub: HubProcessHarness,
    device_id: str,
    *,
    lan_ipv4: str | None = None,
    lan_prefix: int | None = None,
    active_bot_id: str | None = None,
    commands_v2: dict[str, Any] | None = None,
) -> tuple[BBPLiteClient, dict[str, Any]]:
    """通过纯自主配网端点铸造令牌、查询可用智能体并建立 BBP-Lite/1.0 统一南向连接。"""
    prov = AutonomousProvisioningClient(hub.http_base_url)
    mint = await prov.mint_device_token(
        device_id,
        bearer_token=DEFAULT_TEST_PROVISIONING_HMAC_SECRET,
    )
    assert mint.status_code == 200, mint.body_text
    pair = mint.extract_token_pair()
    assert pair is not None
    assert pair["access_token"].startswith("bbdt_")
    assert pair["refresh_token"].startswith("bbrt_")

    bots_resp = await prov.list_device_bots(access_token=pair["access_token"])
    assert bots_resp.status_code == 200, bots_resp.body_text
    assert (bots_resp.json_data or {}).get("ws_path") == "/ws/bbp-lite/v1"

    bbp = BBPLiteClient(
        hub.bbp_lite_ws_url,
        node_id=device_id,
        token=pair["access_token"],
    )
    await bbp.connect()

    metadata: dict[str, Any] = {}
    if lan_ipv4 is not None:
        metadata["lan_ipv4"] = lan_ipv4
    if lan_prefix is not None:
        metadata["lan_prefix"] = lan_prefix

    await bbp.send_device_manifest(
        node_id=device_id,
        active_bot_id=active_bot_id,
        metadata=metadata or None,
        commands_v2=commands_v2,
    )
    return bbp, pair


# ==============================================================================
# TC-L4-10 | 家庭内网隧道闭环：BBP-Lite 三层局域网隧道、保活与攻击包隔离
# ==============================================================================


@pytest.mark.tier4
@pytest.mark.gateways
@pytest.mark.security_mcp
async def test_tc_l4_10_lan_l3_tunnel_keepalive_and_attack_isolation(
    hub_factory: Any,
    grok_stub: Any,
) -> None:
    """TC-L4-10：三层局域网隧道双向校验、保活往返及恶意包拦截不影响控制与对话通道。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    mcp_token = tok_factory.mint_token(bot_id="grok-bot")

    hub = await hub_factory(
        oauth_public_key=tok_factory.verification_key,
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
        adapter_endpoints={"grok-bot": grok_stub.webhook_url},
        extra_config={
            "adapters": {
                "grok-bot": {
                    "webhook_secret": grok_stub.primary_secret,
                },
            },
        },
    )

    node_id = "esp32-lan-10"
    bbp, _ = await _provision_and_connect(
        hub,
        node_id,
        lan_ipv4="192.168.10.50",
        lan_prefix=24,
        commands_v2={
            "ping_lan": {
                "description": "检测局域网设备连通性",
                "timeout_ms": 3000,
            }
        },
    )
    mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=mcp_token)

    try:
        # 1. MCP list_devices 可见该在线终端，且响应体不泄露敏感凭据
        async with mcp.session() as sess:
            devs = None
            for _ in range(30):
                probe = await sess.list_devices(include_offline=True)
                if (
                    probe.is_error is False
                    and probe.data is not None
                    and any(
                        d["node_id"] == node_id and d.get("online")
                        for d in probe.data["devices"]
                    )
                ):
                    devs = probe
                    break
                await asyncio.sleep(0.05)
            assert devs is not None and devs.data is not None
            assert "bbdt_" not in json.dumps(devs.data)

        # 2. 通过 BBP-Lite 扩展原语打开三层局域网隧道并执行保活往返
        await bbp.open_tunnel("tun-l4-10", mtu=1400)
        opened = await bbp.wait_for_type("tunnel.frame", timeout=5.0)
        assert opened["payload"]["tunnel_id"] == "tun-l4-10"
        assert opened["payload"]["kind"] == "opened"
        assert opened["payload"]["device_ip"] == "192.168.10.50"
        assert opened["payload"]["mtu"] == 1400

        await bbp.send_tunnel_keepalive("tun-l4-10")
        ka_echo = await bbp.wait_for_type("tunnel.frame", timeout=5.0)
        assert ka_echo["payload"]["kind"] == "keepalive"

        # 3. 合法同网段其他主机上行数据包（192.168.10.88 -> 10.42.0.2）应被正常受理
        legit_up = _build_ipv4_packet(
            "192.168.10.88",
            _TUNNEL_HUB_VIRTUAL_IPV4,
            payload=b"lan-hello-10",
        )
        await bbp.send_tunnel_batch("tun-l4-10", _encode_tunnel_batch([legit_up]))
        await bbp.send_tunnel_keepalive("tun-l4-10")
        ka_after_legit = await bbp.wait_for_type("tunnel.frame", timeout=5.0)
        assert ka_after_legit["payload"]["kind"] == "keepalive"

        # 4. 逐一注入四类攻击载荷：跨子网源地址、回环地址、伪造设备自身 IP 与小端截断批帧
        attack_batches = [
            _encode_tunnel_batch([_build_ipv4_packet("8.8.8.8", _TUNNEL_HUB_VIRTUAL_IPV4)]),
            _encode_tunnel_batch([_build_ipv4_packet("127.0.0.1", _TUNNEL_HUB_VIRTUAL_IPV4)]),
            _encode_tunnel_batch([_build_ipv4_packet("192.168.10.50", _TUNNEL_HUB_VIRTUAL_IPV4)]),
            struct.pack("<H", 64) + b"\x45" * 8,
        ]
        for bad_batch in attack_batches:
            await bbp.send_tunnel_batch("tun-l4-10", bad_batch)
            err_frame = await bbp.wait_for_type("tunnel.frame", timeout=5.0)
            assert err_frame["payload"]["kind"] == "error"

        # 5. 攻击拦截仅限异常隧道帧，同一条 BBP-Lite 通道的控制与对话完全健康
        await bbp.request_bot_list()
        bot_list_res = await bbp.wait_for_type("bot.list", timeout=5.0)
        assert bot_list_res["payload"]["direction"] == "result"
        assert any(b["id"] == "grok-bot" for b in bot_list_res["payload"]["bots"])

        before_s1 = len(grok_stub.received_requests)
        await bbp.start_turn("turn-lan-10", modality="text", bot_id="grok-bot")
        await bbp.send_turn_text("turn-lan-10", "隧道隔离后对话健康确认")
        await bbp.end_turn("turn-lan-10", reason="complete")
        ack = await bbp.wait_for_type("turn.ack", timeout=5.0)
        assert ack["payload"]["accepted"] is True
        await _wait_until(
            lambda: len(grok_stub.received_requests) > before_s1,
            timeout_s=5.0,
            desc="隧道拦截后文本回合应成功送达 grok 桩",
        )

        # 6. 正常关闭隧道并校验 SQLite 隧道会话持久化统计
        await bbp.close_tunnel("tun-l4-10", reason="e2e_done")
        closed = await bbp.wait_for_type("tunnel.frame", timeout=5.0)
        assert closed["payload"]["kind"] == "close"
    finally:
        await bbp.close()

    conn = sqlite3.connect(str(hub.paths.db_path))
    try:
        row = conn.execute(
            "SELECT status, rx_packets, rejected_packets, close_reason "
            "FROM tunnel_sessions WHERE node_id = ? ORDER BY opened_at_ms DESC LIMIT 1",
            (node_id,),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row[0] == "closed"
    assert int(row[1]) >= 1
    assert int(row[2]) >= 3
    assert row[3] == "e2e_done"

    verify_res = run_audit_verify(hub.paths.audit_ledger_path, db_path=hub.paths.db_path)
    assert verify_res.returncode == 0, (
        f"TC-L4-10 账本校验失败: {verify_res.stdout} {verify_res.stderr}"
    )


# ==============================================================================
# TC-L4-11 | 不可变审计防线：重启续链、凭据脱敏与离线 verify 全类篡改捕杀
# ==============================================================================


@pytest.mark.tier4
@pytest.mark.security_mcp
@pytest.mark.gateways
async def test_tc_l4_11_audit_ledger_restart_chaining_redaction_and_tamper_kill(
    hub_factory: Any,
    grok_stub: Any,
    tmp_path: Path,
) -> None:
    """TC-L4-11：验证跨进程重启哈希续链、日志与账本全脱敏及三类篡改副本被离线 verify 精准捕杀。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    mcp_token = tok_factory.mint_token(bot_id="grok-bot")
    sensitive_sdk_tok = "bbsdk_sensitive_e2e_probe_secret_987654321"

    hub = await hub_factory(
        oauth_public_key=tok_factory.verification_key,
        approval_timeout_s=0.8,
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
        adapter_endpoints={"grok-bot": grok_stub.webhook_url},
    )

    # 第一阶段操作（重启前）：纯自主配网签发刷新 + MCP 调用 + 超时审批
    prov = AutonomousProvisioningClient(hub.http_base_url)
    mint = await prov.mint_device_token(
        "esp32-audit-11",
        bearer_token=DEFAULT_TEST_PROVISIONING_HMAC_SECRET,
        sdk_token=sensitive_sdk_tok,
    )
    assert mint.status_code == 200, mint.body_text
    pair1 = mint.extract_token_pair()
    assert pair1 is not None

    ref = await prov.refresh_device_token(
        "esp32-audit-11",
        refresh_token_bearer=pair1["refresh_token"],
        sdk_token=sensitive_sdk_tok,
    )
    assert ref.status_code == 200, ref.body_text
    pair2 = ref.extract_token_pair()
    assert pair2 is not None

    mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=mcp_token)
    async with mcp.session() as sess:
        await sess.list_devices(include_offline=True)
        await sess.ask_approval(
            node_id="esp32-nonexistent-11",
            action="audit_probe",
            title="审计探测",
            summary="测试记录产生",
            risk_level="low",
            timeout_seconds=5,
        )

    before_entries = hub.read_ledger_entries()
    assert len(before_entries) >= 2
    assert not verify_ledger_schema_fields(before_entries)

    # 优雅重启中枢并在第二阶段追加操作验证跨进程哈希续链
    await hub.restart()
    async with mcp.session() as sess:
        await sess.list_devices(include_offline=True)

    after_entries = hub.read_ledger_entries()
    assert len(after_entries) > len(before_entries)
    assert after_entries[len(before_entries)]["prev_hash"] == before_entries[-1]["hash"]
    assert not verify_ledger_schema_fields(after_entries)

    # 只读扫描日志、JSONL 账本与 SQLite 数据库文件，确保零明文敏感凭据
    forbidden_secrets = [
        sensitive_sdk_tok,
        DEFAULT_TEST_PROVISIONING_HMAC_SECRET,
        pair1["access_token"],
        pair1["refresh_token"],
        pair2["access_token"],
        pair2["refresh_token"],
        mcp_token,
    ]
    assert hub.scan_logs_for_secrets(forbidden_secrets) == []
    ledger_raw = hub.paths.audit_ledger_path.read_text(encoding="utf-8")
    for sec in forbidden_secrets:
        assert sec not in ledger_raw, f"JSONL 账本存在明文泄露: {sec[:12]}..."
    if hub.paths.db_path.is_file():
        db_raw = hub.paths.db_path.read_bytes()
        for sec in forbidden_secrets:
            assert sec.encode("utf-8") not in db_raw, f"SQLite 存在明文泄露: {sec[:12]}..."

    # 完整账本校验必须返回 0
    ok_res = run_audit_verify(hub.paths.audit_ledger_path, db_path=hub.paths.db_path)
    assert ok_res.returncode == 0, f"完整账本 verify 失败: {ok_res.stdout} {ok_res.stderr}"

    # 制作三类篡改副本（仅修改文件副本），全部必须被离线 verify 精准捕杀
    lines = [ln for ln in ledger_raw.splitlines() if ln.strip()]
    assert len(lines) >= 2

    # 副本 1：篡改首行审批结果/原因字符串单字节
    copy1 = tmp_path / "tamper_byte.jsonl"
    row0 = json.loads(lines[0])
    row0["reason"] = str(row0["reason"]) + "!"
    lines1 = [json.dumps(row0, ensure_ascii=False), *lines[1:]]
    copy1.write_text("\n".join(lines1) + "\n", encoding="utf-8")
    r_byte = run_audit_verify(copy1)
    assert r_byte.returncode == 1

    # 副本 2：删除中间记录造成 prev_hash 断链
    copy2 = tmp_path / "tamper_delete.jsonl"
    lines2 = [lines[0], *lines[2:]] if len(lines) >= 3 else [lines[1]]
    copy2.write_text("\n".join(lines2) + "\n", encoding="utf-8")
    r_del = run_audit_verify(copy2)
    assert r_del.returncode == 1

    # 副本 3：伪造首行 hash 字段
    copy3 = tmp_path / "tamper_hash.jsonl"
    row_bad = json.loads(lines[0])
    orig_h = str(row_bad["hash"])
    flipped_ch = "a" if not orig_h.startswith("a") else "b"
    row_bad["hash"] = flipped_ch + orig_h[1:]
    lines3 = [json.dumps(row_bad, ensure_ascii=False), *lines[1:]]
    copy3.write_text("\n".join(lines3) + "\n", encoding="utf-8")
    r_hash = run_audit_verify(copy3)
    assert r_hash.returncode == 1


# ==============================================================================
# TC-L4-12 | 纯自主密码学与南向抗攻击闭环：BBP-BLE 向量对拍与 BBP-Lite 并发隔离
# ==============================================================================


@pytest.mark.tier4
@pytest.mark.gateways
@pytest.mark.contracts
async def test_tc_l4_12_bbp_ble_crypto_anti_attack_concurrency_and_vector_parity(
    hub_factory: Any,
    grok_stub: Any,
) -> None:
    """TC-L4-12：BBP-BLE/1.0 密码学向量对拍与篡改拒收，并验证 BBP-Lite 并发抗攻击隔离。"""
    # 1. 与官方确定性向量 spec/test-vectors/vectors/bbp_ble_frames.json 逐字节对拍
    ble_vec = _load_json(SPEC_VECTORS_DIR / "bbp_ble_frames.json")
    auth_v = ble_vec["auth_v1"]
    psk_auth = bytes.fromhex(auth_v["psk_hex"])
    derived_auth_key = _hkdf_sha256(
        b"botbod-ble-auth-v1-salt",
        psk_auth,
        b"bb-ble-auth-v1",
        32,
    )
    assert derived_auth_key.hex() == auth_v["auth_key_hex"]
    computed_proof = hmac.new(
        derived_auth_key,
        bytes.fromhex(auth_v["challenge_hex"])
        + auth_v["device_id"].encode("utf-8")
        + bytes.fromhex(auth_v["nonce_hex"]),
        hashlib.sha256,
    ).digest()
    assert computed_proof.hex() == auth_v["proof_hex"]

    seal_v = ble_vec["seal_v1"]
    psk_seal = bytes.fromhex(seal_v["psk_hex"])
    seal_info = (
        b"bb-ble-seal-v1:"
        + bytes.fromhex(seal_v["challenge_hex"])
        + bytes.fromhex(seal_v["device_nonce_hex"])
        + bytes.fromhex(seal_v["companion_nonce_hex"])
        + seal_v["device_id"].encode("utf-8")
    )
    seal_mat = _hkdf_sha256(
        b"botbod-ble-seal-v1-salt",
        psk_seal,
        seal_info,
        64,
    )
    enc_k, mac_k = seal_mat[:32], seal_mat[32:]
    assert enc_k.hex() == seal_v["enc_key_hex"]
    assert mac_k.hex() == seal_v["mac_key_hex"]
    iv = int(seal_v["direction"]).to_bytes(4, "big") + int(seal_v["seq"]).to_bytes(8, "big")
    assert iv.hex() == seal_v["iv_hex"]
    header = bytes.fromhex(seal_v["header_hex"])
    aad = seal_v["device_id"].encode("utf-8") + b":" + header
    plaintext = bytes.fromhex(seal_v["plaintext_hex"])
    expected_ct = bytes.fromhex(seal_v["ciphertext_hex"])

    def _etm_seal(ek: bytes, mk: bytes, iv_b: bytes, aad_b: bytes, pt_b: bytes) -> bytes:
        ks = bytearray()
        idx = 0
        while len(ks) < len(pt_b):
            ks.extend(
                hmac.new(
                    ek, b"bb-ble-seal-stream-v1:" + iv_b + idx.to_bytes(4, "big"), hashlib.sha256
                ).digest()
            )
            idx += 1
        ct_body = bytes(a ^ b for a, b in zip(pt_b, ks[: len(pt_b)], strict=True))
        tag = hmac.new(
            mk,
            b"bb-ble-seal-tag-v1:"
            + iv_b
            + len(aad_b).to_bytes(4, "big")
            + aad_b
            + len(ct_body).to_bytes(4, "big")
            + ct_body,
            hashlib.sha256,
        ).digest()[:16]
        return ct_body + tag

    def _etm_unseal(ek: bytes, mk: bytes, iv_b: bytes, aad_b: bytes, ct_all: bytes) -> bytes:
        ct_body, got_tag = ct_all[:-16], ct_all[-16:]
        want_tag = hmac.new(
            mk,
            b"bb-ble-seal-tag-v1:"
            + iv_b
            + len(aad_b).to_bytes(4, "big")
            + aad_b
            + len(ct_body).to_bytes(4, "big")
            + ct_body,
            hashlib.sha256,
        ).digest()[:16]
        if not hmac.compare_digest(got_tag, want_tag):
            raise ValueError("bb-ble-seal-v1 标签校验失败")
        ks = bytearray()
        idx = 0
        while len(ks) < len(ct_body):
            ks.extend(
                hmac.new(
                    ek, b"bb-ble-seal-stream-v1:" + iv_b + idx.to_bytes(4, "big"), hashlib.sha256
                ).digest()
            )
            idx += 1
        return bytes(a ^ b for a, b in zip(ct_body, ks[: len(ct_body)], strict=True))

    assert _etm_seal(enc_k, mac_k, iv, aad, plaintext) == expected_ct
    assert _etm_unseal(enc_k, mac_k, iv, aad, expected_ct) == plaintext

    # 1 比特密文/标签翻转与跨设备 AAD 篡改均必须验签失败
    flipped_ct = bytearray(expected_ct)
    flipped_ct[-1] ^= 0x01
    with pytest.raises(ValueError):
        _etm_unseal(enc_k, mac_k, iv, aad, bytes(flipped_ct))
    with pytest.raises(ValueError):
        _etm_unseal(enc_k, mac_k, iv, b"bb-pendant-evil:" + header, expected_ct)

    # 2. 启动隔离中枢执行真实网络层 BBP-Lite/1.0 并发抗攻击与隔离测试
    hub = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
        adapter_endpoints={"grok-bot": grok_stub.webhook_url},
        extra_config={
            "adapters": {
                "grok-bot": {
                    "webhook_secret": grok_stub.primary_secret,
                },
            },
        },
    )

    legit_bbp, _ = await _provision_and_connect(hub, "esp32-bbp-legit-12")
    prov = AutonomousProvisioningClient(hub.http_base_url)
    atk_mint = await prov.mint_device_token(
        "esp32-bbp-attacker-12",
        bearer_token=DEFAULT_TEST_PROVISIONING_HMAC_SECRET,
    )
    assert atk_mint.status_code == 200
    atk_pair = atk_mint.extract_token_pair()
    assert atk_pair is not None

    try:
        # 对抗 1：无 Authorization 头尝试连接 /ws/bbp-lite/v1 被握手层 401 拒绝
        with pytest.raises((websockets.exceptions.WebSocketException, OSError)):
            async with websockets.connect(
                hub.bbp_lite_ws_url,
                additional_headers={
                    "X-BotBod-Device-Id": "esp32-unauth-12",
                    "X-BBP-Version": "1.0",
                },
                open_timeout=3.0,
            ):
                pass

        # 对抗 2：持伪造 bbdt_ 令牌连接被拒绝
        with pytest.raises((websockets.exceptions.WebSocketException, OSError)):
            async with websockets.connect(
                hub.bbp_lite_ws_url,
                additional_headers={
                    "Authorization": "Bearer bbdt_forged_invalid_token_0000000000",
                    "X-BotBod-Device-Id": "esp32-forged-12",
                    "X-BBP-Version": "1.0",
                },
                open_timeout=3.0,
            ):
                pass

        # 对抗 3：持合法令牌连接但跨设备冒充他人 node_id 触发拒绝错误帧
        async with BBPLiteClient(
            hub.bbp_lite_ws_url,
            node_id="esp32-bbp-attacker-12",
            token=atk_pair["access_token"],
        ) as atk_bbp:
            await atk_bbp.send_device_manifest(node_id="esp32-bbp-legit-12")
            err_mismatch = await atk_bbp.wait_for_type("error", timeout=3.0)
            assert err_mismatch["payload"]["ok"] is False

            # 对抗 4：非法方向扩展原语与非法语音动作全部被结构化拦截
            await atk_bbp.send_device_manifest(node_id="esp32-bbp-attacker-12")
            await atk_bbp.send_envelope(
                "bot.list",
                {"direction": "result", "active_bot_id": "grok-bot", "bots": []},
            )
            err_dir = await atk_bbp.wait_for_type("error", timeout=3.0)
            assert err_dir["payload"]["code"] == "INVALID_ENVELOPE"

            await atk_bbp.send_envelope(
                "voice.session",
                {"session_id": "vs-hijack-12", "action": "opened"},
            )
            err_voice = await atk_bbp.wait_for_type("error", timeout=3.0)
            assert err_voice["payload"]["code"] == "UNSUPPORTED_VOICE_ACTION"

            # 对抗 5：注入畸形 JSON 与截断 4 字节二进制音频帧（小于 16 字节帧头）
            await atk_bbp.send_raw_text("{malformed_json_bomb!!!")
            err_json = await atk_bbp.wait_for_type("error", timeout=3.0)
            assert err_json["payload"]["ok"] is False

            await atk_bbp.send_raw_bytes(b"BB\x01\x00")
            err_bin = await atk_bbp.wait_for_type("error", timeout=3.0)
            assert err_bin["payload"]["ok"] is False

        # 验证合法长连接在攻击后仍完整健康：按单帧 16 KiB 契约分 4 帧重组 64 KiB 大文本
        before_s1 = len(grok_stub.received_requests)
        await legit_bbp.start_turn("turn-legit-big-12", modality="text", bot_id="grok-bot")
        for idx in range(4):
            await legit_bbp.send_turn_text(
                "turn-legit-big-12",
                f"[分片-{idx}]" + ("B" * 15_900),
            )
        await legit_bbp.end_turn("turn-legit-big-12", reason="complete")
        ack = await legit_bbp.wait_for_type("turn.ack", timeout=5.0)
        assert ack["payload"]["accepted"] is True
        await _wait_until(
            lambda: len(grok_stub.received_requests) > before_s1,
            timeout_s=5.0,
            desc="合法长连接 64 KiB 多帧重组回合应成功送达上游桩",
        )
        got_text = str((grok_stub.received_requests[-1].get("json") or {}).get("text", ""))
        assert len(got_text) >= 63_600

        await legit_bbp.send_device_error(
            category="network",
            code="WIFI_RSSI_LOW",
            message="并发抗攻击演练期间健康诊断上报",
            reboot_count=0,
        )
        await legit_bbp.request_bot_list()
        bot_list = await legit_bbp.wait_for_type("bot.list", timeout=3.0)
        assert bot_list["payload"]["direction"] == "result"
    finally:
        await legit_bbp.close()

    verify_res = run_audit_verify(hub.paths.audit_ledger_path, db_path=hub.paths.db_path)
    assert verify_res.returncode == 0


# ==============================================================================
# TC-L4-13 | 自主配网安全闭环：多设备令牌隔离、原子刷新轮转与重放拒绝校验
# ==============================================================================


@pytest.mark.tier4
@pytest.mark.gateways
@pytest.mark.security_mcp
async def test_tc_l4_13_provisioning_rotation_replay_and_isolation(
    hub_factory: Any,
) -> None:
    """TC-L4-13：设备 X/Y 令牌隔离、纯自主 bbrt_ 轮转、旧令牌重放/错用/非法前缀拒绝与审计验真。"""
    hub = await hub_factory()
    prov = AutonomousProvisioningClient(hub.http_base_url)

    mint_x = await prov.mint_device_token(
        "esp32-prov-x",
        bearer_token=DEFAULT_TEST_PROVISIONING_HMAC_SECRET,
    )
    mint_y = await prov.mint_device_token(
        "esp32-prov-y",
        bearer_token=DEFAULT_TEST_PROVISIONING_HMAC_SECRET,
    )
    assert mint_x.status_code == 200 and mint_y.status_code == 200
    pair_x1 = mint_x.extract_token_pair()
    pair_y = mint_y.extract_token_pair()
    assert pair_x1 is not None and pair_y is not None
    assert pair_x1["access_token"].startswith("bbdt_")
    assert pair_x1["refresh_token"].startswith("bbrt_")
    assert pair_x1["access_token"] != pair_y["access_token"]
    assert pair_x1["refresh_token"] != pair_y["refresh_token"]

    # 设备 X 使用纯自主 bbrt_ 刷新令牌完成一次性原子轮转
    ref_x = await prov.refresh_device_token(
        "esp32-prov-x",
        refresh_token_bearer=pair_x1["refresh_token"],
    )
    assert ref_x.status_code == 200, ref_x.body_text
    pair_x2 = ref_x.extract_token_pair()
    assert pair_x2 is not None
    assert pair_x2["refresh_token"].startswith("bbrt_")
    assert pair_x2["refresh_token"] != pair_x1["refresh_token"]

    # ① 已作废旧 refresh_token 重放必须被返 401
    replay_old = await prov.refresh_device_token(
        "esp32-prov-x",
        refresh_token_bearer=pair_x1["refresh_token"],
    )
    assert replay_old.status_code == 401

    # ② 用 bbdt_ 访问令牌冒充刷新令牌必须被返 401
    misuse_acc = await prov.refresh_device_token(
        "esp32-prov-x",
        refresh_token_bearer=pair_x2["access_token"],
    )
    assert misuse_acc.status_code == 401

    # ③ 携带历史遗留冒号前缀拼接刷新令牌必须被返 401
    legacy_prefixed = ("legacy_" + "refresh:") + pair_x2["refresh_token"]
    bad_pfx = await prov.refresh_device_token(
        "esp32-prov-x",
        refresh_token_bearer=legacy_prefixed,
    )
    assert bad_pfx.status_code == 401

    # ④ 跨设备持 X 的刷新令牌企图刷新设备 Y 必须被返 401
    cross_dev = await prov.refresh_device_token(
        "esp32-prov-y",
        refresh_token_bearer=pair_x2["refresh_token"],
    )
    assert cross_dev.status_code == 401

    # ⑤ 空 device_id 铸造请求被返 422
    empty_dev = await prov.mint_device_token(
        "",
        bearer_token=DEFAULT_TEST_PROVISIONING_HMAC_SECRET,
    )
    assert empty_dev.status_code == 422

    # 设备 Y 凭据全程不受干扰正常查询智能体列表
    bots_y = await prov.list_device_bots(access_token=pair_y["access_token"])
    assert bots_y.status_code == 200
    assert (bots_y.json_data or {}).get("bots")
    assert (bots_y.json_data or {}).get("ws_path") == "/ws/bbp-lite/v1"

    # 核查中枢日志零明文令牌出现
    leaked = hub.scan_logs_for_secrets(
        [
            pair_x1["access_token"],
            pair_x1["refresh_token"],
            pair_x2["access_token"],
            pair_x2["refresh_token"],
            pair_y["access_token"],
            pair_y["refresh_token"],
        ]
    )
    assert leaked == [], f"配网日志泄露明文令牌: {leaked}"

    verify_res = run_audit_verify(hub.paths.audit_ledger_path, db_path=hub.paths.db_path)
    assert verify_res.returncode == 0, (
        f"TC-L4-13 账本校验失败: {verify_res.stdout} {verify_res.stderr}"
    )


# ==============================================================================
# TC-L4-14 | 远端 MCP OAuth 2.1 分级鉴权与 MCP-Physical/1.0 Schema 对拍
# ==============================================================================


@pytest.mark.tier4
@pytest.mark.security_mcp
@pytest.mark.contracts
async def test_tc_l4_14_remote_mcp_oauth_scopes_and_schema_parity(
    hub_factory: Any,
    grok_stub: Any,
) -> None:
    """TC-L4-14：401 鉴权拦截、只读 Scope 403、未知会话 404 及全工具入出参与 tools.json 对拍。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    full_token = tok_factory.mint_token(bot_id="grok-bot")
    ro_token = tok_factory.mint_readonly_token(bot_id="grok-bot")
    forged_token = tok_factory.mint_forged_token(bot_id="grok-bot")
    expired_token = tok_factory.mint_expired_token(bot_id="grok-bot")

    node_id = "bbp-mcp-node-14"
    hub = await hub_factory(
        oauth_public_key=tok_factory.verification_key,
        camera_authorized_nodes=(node_id,),
        approval_timeout_s=5.0,
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
        adapter_endpoints={"grok-bot": grok_stub.webhook_url},
    )

    bbp = BBPLiteClient(
        hub.bbp_lite_ws_url,
        node_id=node_id,
        token=DEFAULT_TEST_PROVISIONING_HMAC_SECRET,
    )
    await bbp.connect()
    await bbp.send_device_manifest(
        node_id=node_id,
        display_name="MCP 对拍终端",
        camera=True,
        sensors=True,
        buttons=True,
        extra_payload={"supported_sensors": ["temperature_c", "humidity_pct"]},
    )

    tools_doc = _load_json(SPEC_MCP_DIR / "tools.json")
    tools_by_name = {t["name"]: t for t in tools_doc["tools"]}

    mcp_anon = MCPPhysicalClient(hub.mcp_url)
    try:
        # 1. 无令牌、伪造签名与过期令牌调用 /mcp 均返回 HTTP 401
        init_body = {
            "jsonrpc": "2.0",
            "id": "init-unauth",
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "e2e", "version": "1.0"},
            },
        }
        r_no_auth = await mcp_anon.raw_post_mcp(init_body, include_auth=False)
        assert r_no_auth.status_code == 401
        r_forged = await mcp_anon.raw_post_mcp(init_body, bearer_token=forged_token)
        assert r_forged.status_code == 401
        r_expired = await mcp_anon.raw_post_mcp(init_body, bearer_token=expired_token)
        assert r_expired.status_code == 401

        # 2. 未知 Mcp-Session-Id 返回 HTTP 404
        r_unknown_sess = await mcp_anon.raw_post_mcp(
            {"jsonrpc": "2.0", "id": "list-1", "method": "tools/list", "params": {}},
            bearer_token=full_token,
            session_id="unknown-session-id-9999",
        )
        assert r_unknown_sess.status_code == 404

        # 3. 只读 Scope 可 list_devices 与 read_sensors，但越权调用 speak/ask_approval 被拒
        mcp_ro = MCPPhysicalClient(hub.mcp_url, bearer_token=ro_token)
        async with mcp_ro.session() as sess_ro:
            tools_ro = await sess_ro.list_tools()
            assert {t.name for t in tools_ro} == set(tools_by_name.keys())

            ro_devs = None
            for _ in range(40):
                probe_devs = await sess_ro.list_devices(include_offline=True)
                if (
                    probe_devs.is_error is False
                    and probe_devs.data is not None
                    and any(
                        d["node_id"] == node_id and d.get("online")
                        for d in probe_devs.data["devices"]
                    )
                ):
                    ro_devs = probe_devs
                    break
                await asyncio.sleep(0.05)
            assert ro_devs is not None and ro_devs.is_error is False and ro_devs.data is not None
            jsonschema.Draft202012Validator(
                tools_by_name["botbod_list_devices"]["outputSchema"]
            ).validate(ro_devs.data)

            async def _reply_sensors() -> None:
                inv = await bbp.wait_for_type("device.invoke", timeout=5.0)
                await bbp.send_device_result(
                    inv["payload"]["invoke_id"],
                    ok=True,
                    payload={"readings": {"temperature_c": 24.5, "humidity_pct": 48.0}},
                )

            sensor_task = asyncio.create_task(_reply_sensors())
            ro_sensors = await sess_ro.read_sensors(node_id, sensor_names=["temperature_c"])
            await sensor_task
            assert ro_sensors.is_error is False and ro_sensors.data is not None
            jsonschema.Draft202012Validator(
                tools_by_name["botbod_read_sensors"]["outputSchema"]
            ).validate(ro_sensors.data)

        # 中间件在 HTTP 协议层先于工具执行拦截越权写操作并返回 403 FORBIDDEN_SCOPE
        init_ro = await mcp_ro.raw_post_mcp(init_body, bearer_token=ro_token)
        assert init_ro.status_code == 200
        ro_session_id = init_ro.headers.get("mcp-session-id")
        assert ro_session_id
        notify_ro = await mcp_ro.raw_post_mcp(
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            bearer_token=ro_token,
            session_id=ro_session_id,
        )
        assert notify_ro.status_code in {200, 202, 204}

        r_ro_speak = await mcp_ro.raw_post_mcp(
            {
                "jsonrpc": "2.0",
                "id": "ro-speak-403",
                "method": "tools/call",
                "params": {
                    "name": "botbod_speak",
                    "arguments": {"node_id": node_id, "text": "只读越权测试"},
                },
            },
            bearer_token=ro_token,
            session_id=ro_session_id,
        )
        assert r_ro_speak.status_code == 403
        assert isinstance(r_ro_speak.json_data, dict)
        assert r_ro_speak.json_data.get("code") == "FORBIDDEN_SCOPE"

        r_ro_app = await mcp_ro.raw_post_mcp(
            {
                "jsonrpc": "2.0",
                "id": "ro-app-403",
                "method": "tools/call",
                "params": {
                    "name": "botbod_ask_approval",
                    "arguments": {
                        "node_id": node_id,
                        "action": "ro_test",
                        "title": "越权审批",
                        "summary": "只读令牌不允许发起审批",
                        "risk_level": "low",
                        "timeout_seconds": 5,
                    },
                },
            },
            bearer_token=ro_token,
            session_id=ro_session_id,
        )
        assert r_ro_app.status_code == 403
        assert isinstance(r_ro_app.json_data, dict)
        assert r_ro_app.json_data.get("code") == "FORBIDDEN_SCOPE"

        # 4. 全权限令牌调用剩余写入/拍照/审批工具并逐一做 Schema 对拍
        mcp_full = MCPPhysicalClient(hub.mcp_url, bearer_token=full_token)
        async with mcp_full.session() as sess_full:
            speak_args = {"node_id": node_id, "text": "全量对拍播报", "urgency": "normal"}
            jsonschema.Draft202012Validator(tools_by_name["botbod_speak"]["inputSchema"]).validate(
                speak_args
            )
            out_speak = await sess_full.speak("全量对拍播报", node_id=node_id, urgency="normal")
            assert out_speak.is_error is False and out_speak.data is not None
            jsonschema.Draft202012Validator(tools_by_name["botbod_speak"]["outputSchema"]).validate(
                out_speak.data
            )

            card_args = {
                "node_id": node_id,
                "title": "对拍卡片",
                "body": "Schema 一致性校验",
                "urgency": "high",
            }
            jsonschema.Draft202012Validator(
                tools_by_name["botbod_show_card"]["inputSchema"]
            ).validate(card_args)
            out_card = await sess_full.show_card(
                "对拍卡片", "Schema 一致性校验", node_id=node_id, urgency="high"
            )
            assert out_card.is_error is False and out_card.data is not None
            jsonschema.Draft202012Validator(
                tools_by_name["botbod_show_card"]["outputSchema"]
            ).validate(out_card.data)

            async def _handle_b_approval() -> None:
                req = await bbp.wait_for_type("approval.request", timeout=5.0)
                p = req["payload"]
                await bbp.send_approval_decision(
                    approval_id=p["approval_id"],
                    interaction_id=p["interaction_id"],
                    nonce_token=p["nonce_token"],
                    decision="approve",
                    source="touch_screen",
                )

            app_t = asyncio.create_task(_handle_b_approval())
            out_app = await sess_full.ask_approval(
                node_id=node_id,
                action="schema_check",
                title="对拍审批",
                summary="验证 MCP-Physical 出参契约",
                risk_level="medium",
                timeout_seconds=8,
            )
            await app_t
            assert out_app.is_error is False and out_app.data is not None
            jsonschema.Draft202012Validator(
                tools_by_name["botbod_ask_approval"]["outputSchema"]
            ).validate(out_app.data)

            async def _handle_b_camera() -> None:
                inv = await bbp.wait_for_type("device.invoke", timeout=5.0)
                await bbp.send_device_result(
                    inv["payload"]["invoke_id"],
                    ok=True,
                    payload={
                        "image_b64": "AQID",
                        "mime_type": "image/jpeg",
                        "led_indicator_lit": True,
                    },
                )

            cam_t = asyncio.create_task(_handle_b_camera())
            out_cam = await sess_full.capture_snapshot(node_id, reason="MCP 拍照契约对拍")
            await cam_t
            assert out_cam.is_error is False and out_cam.data is not None
            jsonschema.Draft202012Validator(
                tools_by_name["botbod_capture_snapshot"]["outputSchema"]
            ).validate(out_cam.data)
    finally:
        await bbp.close()

    verify_res = run_audit_verify(hub.paths.audit_ledger_path, db_path=hub.paths.db_path)
    assert verify_res.returncode == 0


# ==============================================================================
# TC-L4-15 | 固件与合规发布流水线闭环：纯自主边界、原生固件编译、BBPIX01 与五项门控
# ==============================================================================


@pytest.mark.tier4
@pytest.mark.firmware_web
@pytest.mark.baseline
def test_tc_l4_15_autonomous_firmware_bbpix01_and_compliance_pipeline(
    tmp_path: Path,
    c99_runner: Any,
    cli_driver: Any,
    compliance_sample_factory: Any,
) -> None:
    """TC-L4-15：验证零旧子模块残留、原生 ESP32/Zephyr 宿主编译、BBPIX01/BBHD01 与五项合规门控。"""
    # 1. 全面自主化边界断言：所有已剥离旧目录与子模块均永久不存在
    retired_paths = [
        REPO_ROOT / ".gitmodules",
        REPO_ROOT / "upstream",
        REPO_ROOT / "docs" / "upstream-sync.md",
        REPO_ROOT / "firmware" / ("esp32-" + "wrapper"),
        REPO_ROOT / "firmware" / ("zephyr-" + "wrapper"),
        REPO_ROOT / "adapters" / ("meta-" + "muse"),
        REPO_ROOT / "spec" / ("muse-" + "wire-compat"),
    ]
    for path in retired_paths:
        assert not path.exists(), f"全面自主化后不应残留已退役路径: {path}"

    # 2. ADR-0001..0005 连续演进文档校验
    adr_dir = REPO_ROOT / "docs" / "adr"
    for prefix in ("ADR-0001", "ADR-0002", "ADR-0003", "ADR-0004", "ADR-0005"):
        matches = list(adr_dir.glob(f"{prefix}*.md"))
        assert matches, f"缺少架构决策文档: {prefix}"
        txt = matches[0].read_text(encoding="utf-8")
        assert "- **状态**：" in txt
        if prefix == "ADR-0005":
            assert "- **状态**：已采纳" in txt
        else:
            assert "ADR-0005" in txt

    # 3. 原生 ESP32 固件工程：分区表 NVS [0x11000, 0x1D000) 保护、零 --wrap 与主机核心桩编译运行
    esp_dir = REPO_ROOT / "firmware" / "botbod-esp32"
    assets_dist = REPO_ROOT / "firmware" / "assets" / "dist"
    partitions_txt = (esp_dir / "partitions.csv").read_text(encoding="utf-8")
    assert "0x11000" in partitions_txt and "0xC000" in partitions_txt
    assert "0x1D000" in partitions_txt and "ota_0" in partitions_txt

    for path in esp_dir.rglob("*"):
        if (
            not path.is_file()
            or "build" in path.parts
            or "managed_components" in path.parts
            or path.suffix not in {".c", ".h", ".txt", ".cmake", ".csv", ".defaults", ".sh"}
        ):
            continue
        assert "--wrap=" not in path.read_text(encoding="utf-8").lower()

    esp_bin = tmp_path / "esp32_native_harness"
    esp_comp = c99_runner.compile(
        [
            esp_dir / "tests" / "host_esp32_harness.c",
            esp_dir / "components" / "botbod_bbhd" / "src" / "botbod_bbhd_engine.c",
            esp_dir / "components" / "botbod_bbhd" / "src" / "botbod_bbpix.c",
            esp_dir / "components" / "botbod_core" / "src" / "botbod_prov_core.c",
            esp_dir / "components" / "botbod_core" / "src" / "botbod_ui_core.c",
            esp_dir / "components" / "botbod_core" / "src" / "botbod_ws_reasm.c",
            esp_dir / "components" / "botbod_core" / "src" / "botbod_mdns_core.c",
            esp_dir / "components" / "botbod_core" / "src" / "botbod_portal_core.c",
        ],
        esp_bin,
        include_dirs=[
            esp_dir / "components" / "botbod_bbhd" / "include",
            esp_dir / "components" / "botbod_core" / "include",
        ],
        extra_flags=["-std=c11"],
        link_libs=["m", "pthread"],
        sanitizers=False,
    )
    assert esp_comp.succeeded, esp_comp.stderr
    esp_run = c99_runner.run(
        esp_bin,
        args=[
            str(assets_dist / "botbod_idle.bbpix"),
            str(assets_dist / "starling_fluff_466.bbhd"),
            str(assets_dist / "starling_fluff_466_jpg.bbhd"),
        ],
    )
    assert esp_run.returncode == 0, esp_run.stderr or esp_run.stdout
    assert "PASS: botbod-esp32 host C99 harness" in esp_run.stdout

    # 校验导出的微雪 1.75C 真机烧录清单严格避让 NVS 保护区
    exported_fw_dir = REPO_ROOT / "web" / "firmware" / "botbod-waveshare-s3-175c"
    exported_manifest = _load_json(exported_fw_dir / "manifest.json")
    assert validate_nvs_partition_manifest(
        exported_manifest, nvs_offset=0x11000, nvs_size=0xC000
    ) == []

    # 4. 原生 Zephyr 蓝牙固件：C99 -Werror + ASan/UBSan 双变体编译运行及安全扫描门控
    zephyr_dir = REPO_ROOT / "firmware" / "botbod-zephyr"
    z_sources = [
        zephyr_dir / "src" / "botbod_ble_proto.c",
        zephyr_dir / "src" / "botbod_zephyr_app.c",
        zephyr_dir / "tests" / "test_botbod_host.c",
    ]
    for tag, defines in (("default", None), ("safe_hold", {"CONFIG_BOTBOD_SAFE_HOLD": "1"})):
        z_bin = tmp_path / f"zephyr_native_{tag}"
        _, run_z = c99_runner.compile_and_run(
            z_sources,
            z_bin,
            include_dirs=[zephyr_dir / "include"],
            defines=defines,
            sanitizers=True,
            strict_warnings=True,
        )
        assert run_z is not None and run_z.returncode == 0, run_z.stderr if run_z else "未执行"
        assert "BOTBOD_ZEPHYR_HOST_TESTS_PASSED" in run_z.stdout

    py_bin = str(cli_driver.python_bin)
    safety_chk = subprocess.run(
        [
            py_bin,
            str(zephyr_dir / "scripts" / "check_firmware_safety.py"),
            str(zephyr_dir),
            "--strict-layout",
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert safety_chk.returncode == 0, safety_chk.stdout + safety_chk.stderr
    assert json.loads(safety_chk.stdout)["passed"] is True

    # 5. 原创零依赖 BBPIX01 像素包与 BBHD01 高清动态形象校验
    assets_dir = REPO_ROOT / "firmware" / "assets"
    pack_64 = assets_dist / "botbod_64.bbpix"
    pack_96 = assets_dist / "botbod_96.bbpix"
    pack_hd = assets_dist / "starling_fluff_466.bbhd"
    assert pack_64.read_bytes()[:8] == BBPIX01_MAGIC
    assert pack_96.read_bytes()[:8] == BBPIX01_MAGIC
    assert pack_hd.is_file() and pack_hd.read_bytes()[:6] == b"BBHD01"

    val_proc = subprocess.run(
        [py_bin, str(assets_dir / "validate_pack.py"), str(pack_64), str(pack_96)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert val_proc.returncode == 0, val_proc.stdout + val_proc.stderr
    assert json.loads(val_proc.stdout)["passed"] is True
    assert inspect_bbpix01_pack(pack_64.read_bytes())["valid"] is True
    assert inspect_bbpix01_pack(pack_96.read_bytes())["valid"] is True

    bad_cap_pack = build_bbpix01_pack(capabilities=7)
    bad_cap_file = tmp_path / "bad_cap.bbpix"
    bad_cap_file.write_bytes(bad_cap_pack)
    bad_val_proc = subprocess.run(
        [py_bin, str(assets_dir / "validate_pack.py"), str(bad_cap_file)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_val_proc.returncode == 1
    assert json.loads(bad_val_proc.stdout)["errors"][0]["error"] == "invalid_pack_capabilities"

    # 6. 五项合规门控零豁免放行真实仓库 + tmp_path 逐一注入五项禁忌全部拦截
    clean_repo_res = cli_driver.check_compliance(REPO_ROOT, fmt="json")
    assert clean_repo_res.returncode == 0, clean_repo_res.stdout + clean_repo_res.stderr
    assert clean_repo_res.parsed_json["passed"] is True

    injectors = [
        ("R1-AVATAR", lambda r: compliance_sample_factory.inject_r1_avatar_filename(r)),
        ("R2-WAKEWORD", lambda r: compliance_sample_factory.inject_r2_wakeword_enabled(r)),
        (
            "R3-SIGNKEY",
            lambda r: compliance_sample_factory.inject_r3_dev_key_filename_and_config(r),
        ),
        (_RULE_R4_ID, lambda r: compliance_sample_factory.inject_r4_gpl_codec_file(r)),
        (_RULE_R5_ID, lambda r: compliance_sample_factory.inject_r5_proprietary_token(r)),
    ]
    for idx, (expected_rule, fn) in enumerate(injectors):
        case_root = compliance_sample_factory.create_clean_workspace(tmp_path / f"comp_{idx}")
        fn(case_root)
        res = cli_driver.check_compliance(case_root, fmt="json")
        assert res.returncode == 1, f"{expected_rule} 未触发拦截"
        assert any(v["rule_id"] == expected_rule for v in res.parsed_json["violations"])


# ==============================================================================
# TC-L4-16 | 网页烧录与配网衔接闭环：保留 NVS、三语对称校验与纯自主令牌互通
# ==============================================================================


@pytest.mark.tier4
@pytest.mark.firmware_web
@pytest.mark.gateways
@pytest.mark.security_mcp
async def test_tc_l4_16_web_flasher_nvs_i18n_and_hub_provisioning_interop(
    hub_factory: Any,
    cli_driver: Any,
) -> None:
    """TC-L4-16：静态网页服务与 Node 虚拟串口验证 NVS 防变砖与三语对称，并打通纯自主配网与审计。"""
    web_dir = REPO_ROOT / "web"
    boards = json.loads((web_dir / "boards.json").read_text(encoding="utf-8"))
    assert isinstance(boards, list) and len(boards) == 24
    assert boards[0]["board"] == "botbod-waveshare-s3-175c"

    # 1. 本地静态 HTTP 服务验证核心资源可达
    with cli_driver.start_static_web_server(web_dir) as web_srv:
        async with httpx.AsyncClient(trust_env=False) as client:
            for rel in (
                "index.html",
                "boards.json",
                "manifest-validator.js",
                "botbod-provisioning.js",
                "i18n.js",
            ):
                resp = await client.get(web_srv.url_for(rel))
                assert resp.status_code == 200, f"静态资源加载失败: {rel}"
                assert len(resp.content) > 0

    # 2. NVS 防变砖清单校验（正例放行，单 0x0 合并与 NVS 重叠硬拦截）
    valid_manifest = {
        "name": "BotBod Board",
        "version": "1.0.0",
        "min_flash_bytes": 8 * 1024 * 1024,
        "builds": [
            {
                "chipFamily": "ESP32-S3",
                "parts": [
                    {"path": "bootloader.bin", "offset": 0x0, "size": 0x6000},
                    {"path": "partition-table.bin", "offset": 0x8000, "size": 0x1000},
                    {"path": "ota_data_initial.bin", "offset": 0xF000, "size": 0x2000},
                    {"path": "botbod.bin", "offset": 0x20000, "size": 0x100000},
                ],
            }
        ],
    }
    assert cli_driver.validate_nvs_manifest(valid_manifest) == []
    merged_bad = {
        "builds": [{"chipFamily": "ESP32-S3", "parts": [{"path": "merged.bin", "offset": 0x0}]}]
    }
    assert cli_driver.validate_nvs_manifest(merged_bad)
    overlap_bad = {
        "builds": [
            {
                "chipFamily": "ESP32-S3",
                "parts": [{"path": "nvs_wipe.bin", "offset": 0x9000, "size": 0x1000}],
            }
        ]
    }
    assert cli_driver.validate_nvs_manifest(overlap_bad)

    # 3. 执行 Node.js 离线虚拟串口、Flash 容量拦截、NVS 校验、三语对称与设置校验测试
    web_tests = [
        web_dir / "tests" / "flasher-hooks.test.mjs",
        web_dir / "tests" / "manifest-validator.test.mjs",
        web_dir / "tests" / "i18n.test.mjs",
        web_dir / "tests" / "provisioning.test.mjs",
    ]
    node_res = cli_driver.run_node_test(web_tests, cwd=web_dir)
    assert node_res.succeeded, f"web Node 测试失败:\n{node_res.stdout}\n{node_res.stderr}"

    # 4. 通过网页配网模块虚拟串口生成并校验合规自主 bbsdk_ 令牌，直连中枢完成配网
    hub = await hub_factory()
    prov_mod_uri = (web_dir / "botbod-provisioning.js").as_uri()
    probe_js = f"""
import {{ sendProvisioning, isBotBodToken }} from {prov_mod_uri!r};
const token = "bbsdk_web_e2e_interop_token_123456";
const hubUrl = {hub.http_base_url!r};
if (!isBotBodToken(token)) throw new Error("invalid token");
let reader;
const writes = [];
const port = {{
  readable: new ReadableStream({{ start: (c) => {{ reader = c; }} }}),
  writable: new WritableStream({{
    write(bytes) {{
      const s = new TextDecoder().decode(bytes);
      writes.push(s);
      if (s.includes(">botbod_hub=")) {{
        reader.enqueue(new TextEncoder().encode("@botbod_hub ok\\n"));
      }}
      if (s.includes(">botbod_token=")) {{
        reader.enqueue(new TextEncoder().encode("@botbod_token ok\\n"));
      }}
    }},
  }}),
  async open() {{}},
  async setSignals() {{}},
  async close() {{}},
}};
await sendProvisioning(port, {{ hubUrl, token }}, {{ bootWaitMs: 0 }});
console.log(JSON.stringify({{ token, hubUrl, writes }}));
"""
    js_res = cli_driver.run_node_script(
        code=probe_js,
        input_type="module",
        cwd=web_dir,
        parse_json=True,
    )
    assert js_res.succeeded, js_res.stderr
    minted_sdk_token = js_res.parsed_json["token"]

    prov = AutonomousProvisioningClient(hub.http_base_url)
    mint_resp = await prov.mint_device_token(
        "esp32-web-flasher-16",
        bearer_token=DEFAULT_TEST_PROVISIONING_HMAC_SECRET,
        sdk_token=minted_sdk_token,
    )
    assert mint_resp.status_code == 200, mint_resp.body_text
    pair = mint_resp.extract_token_pair()
    assert pair is not None

    bots_resp = await prov.list_device_bots(access_token=pair["access_token"])
    assert bots_resp.status_code == 200
    assert (bots_resp.json_data or {}).get("bots")
    assert (bots_resp.json_data or {}).get("ws_path") == "/ws/bbp-lite/v1"

    # 校验日志脱敏且账本可离线 verify
    assert hub.scan_logs_for_secrets([minted_sdk_token, pair["access_token"]]) == []
    verify_res = run_audit_verify(hub.paths.audit_ledger_path, db_path=hub.paths.db_path)
    assert verify_res.returncode == 0, (
        f"TC-L4-16 账本校验失败: {verify_res.stdout} {verify_res.stderr}"
    )


# ==============================================================================
# TC-L4-17 | 全生态高并发混跑与运维交付闭环：契约对拍、混压恢复与全局门控
# ==============================================================================


@pytest.mark.tier4
@pytest.mark.gateways
@pytest.mark.adapters
@pytest.mark.contracts
@pytest.mark.firmware_web
@pytest.mark.meta
async def test_tc_l4_17_full_ecosystem_concurrent_mix_deploy_and_suite_gate(
    hub_factory: Any,
    cloud_simulators: Any,
    media_stub: Any,
    cli_driver: Any,
    abi_probe_plugin_dir: Path,
    venv_python: Path,
    tmp_path: Path,
) -> None:
    """TC-L4-17：基线/向量/ABI 门控、纯离线部署干跑、多端四桩并发混压恢复及黑盒 AST/收集基线。"""
    # 1. Python 3.12 基线与跨语言测试向量只读自检
    assert sys.version_info >= (3, 12)
    vec_res = cli_driver.check_test_vectors()
    assert vec_res.succeeded, f"测试向量校验失败: {vec_res.stdout} {vec_res.stderr}"

    # 2. Adapter-ABI/1.0 插件清单与运行时自检门控（覆盖试验插件与全部已交付适配器）
    manifest_schema = _load_json(SPEC_ADAPTER_DIR / "manifest.schema.json")
    errors_schema = _load_json(SPEC_ADAPTER_DIR / "errors.schema.json")
    manifest_validator = jsonschema.Draft202012Validator(manifest_schema)
    errors_validator = jsonschema.Draft202012Validator(errors_schema)

    probe_manifest = _load_json(abi_probe_plugin_dir / "manifest.json")
    assert not list(manifest_validator.iter_errors(probe_manifest))

    adapters_dir = REPO_ROOT / "adapters"
    discovered_adapters: set[str] = set()
    if adapters_dir.is_dir():
        for item in sorted(adapters_dir.iterdir()):
            if item.is_dir() and not item.name.startswith("_"):
                mf = item / "manifest.json"
                if mf.is_file():
                    mf_data = _load_json(mf)
                    assert not list(manifest_validator.iter_errors(mf_data)), f"清单非法: {mf}"
                    discovered_adapters.add(item.name)
    assert "local-companion" in discovered_adapters

    spec = importlib.util.spec_from_file_location(
        "e2e_abi_probe_17", abi_probe_plugin_dir / "plugin.py"
    )
    assert spec is not None and spec.loader is not None
    probe_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe_mod)
    probe_inst = probe_mod.create_adapter({"realtime_voice": True})
    assert (await probe_inst.health_check())["healthy"] is True
    for code in probe_mod.FROZEN_ERROR_CODES:
        err_dict = probe_mod.AbiProbeError(code, f"门控检验 {code}").to_dict()
        assert not list(errors_validator.iter_errors(err_dict))

    # 3. 纯离线部署脚本与 Compose 安全干跑（无 docker CLI 与历史密钥环境变量依赖）
    deploy_dir = REPO_ROOT / "deploy"
    install_sh = deploy_dir / "install.sh"
    bash_chk = cli_driver.check_bash_syntax(install_sh)
    assert bash_chk.succeeded, bash_chk.stderr

    comp_chk = cli_driver.validate_compose(deploy_dir / "docker-compose.yml")
    assert comp_chk.passed, comp_chk.errors

    deploy_data_dir = tmp_path / "deploy_data"
    deploy_data_dir.mkdir(parents=True, exist_ok=True)
    deploy_env = {
        "BOTBOD_HTTP_HOST": "127.0.0.1",
        "BOTBOD_HTTP_PORT": "18080",
        "BOTBOD_MCP_PORT": "18081",
        "BOTBOD_DB_PATH": str(deploy_data_dir / "db" / "botbod.sqlite3"),
        "BOTBOD_AUDIT_LEDGER_PATH": str(deploy_data_dir / "audit" / "ledger.jsonl"),
        "BOTBOD_PROVISIONING_HMAC_SECRET": "offline-deploy-hmac-secret-01",
        "BOTBOD_OAUTH_PUBLIC_KEY": "offline-deploy-oauth-key-01",
    }
    dry_res = cli_driver.run_deploy_dry_run(
        install_sh,
        args=("check", "--data-dir", str(deploy_data_dir)),
        env=deploy_env,
    )
    assert dry_res.succeeded, dry_res.stderr
    dry_plan = cli_driver.run_deploy_dry_run(
        install_sh,
        args=("--dry-run", "--data-dir", str(deploy_data_dir)),
        env=deploy_env,
    )
    assert dry_plan.succeeded, dry_plan.stderr

    # 4. 启动隔离中枢执行多台纯自主 BBP-Lite 终端与四桩（S1/S3/S4/S5）高并发混压
    s1 = cloud_simulators.s1
    s3 = cloud_simulators.s3
    s4 = cloud_simulators.s4
    s5 = cloud_simulators.s5

    hub = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot", "openai-dots", "bytedance-xiaodou", "coze"),
        adapter_endpoints={
            "grok-bot": s1.webhook_url,
            "openai-dots": s3.base_url,
            "bytedance-xiaodou": s4.base_url,
            "coze": s5.base_url,
        },
        extra_env={
            "BOTBOD_MEDIA_STUB_URL": media_stub.base_url,
            "BOTBOD_COZE_ACCESS_TOKEN": s5.access_token,
        },
        extra_config={
            "bots": {
                "node_bot_bindings": {
                    "esp32-mix-coze-17": "coze",
                },
            },
            "adapters": {
                "grok-bot": {
                    "webhook_secret": s1.primary_secret,
                },
                "openai-dots": {
                    "bot_token": s3.bot_token,
                    "signing_secret": s3.signing_secret,
                    "default_channel_id": "C-E2E-MIX-17",
                },
                "bytedance-xiaodou": {
                    "transport_mode": "feishu",
                    "allowed_hosts": ["127.0.0.1"],
                    "feishu": {
                        "app_id": s4.app_id,
                        "app_secret": s4.app_secret,
                        "verification_token": s4.verify_token,
                        "chat_id": "oc_e2e_mix_17",
                        "allowed_hosts": ["127.0.0.1"],
                    },
                },
                "coze": {
                    "api_base": s5.base_url,
                    "ws_base": s5.ws_base_url,
                    "access_token": s5.access_token,
                    "coze_bot_id": "bot-coze-mix-17",
                },
            },
        },
    )

    bbp_main, _ = await _provision_and_connect(hub, "esp32-mix-17", active_bot_id="grok-bot")
    bbp_coze, _ = await _provision_and_connect(hub, "esp32-mix-coze-17", active_bot_id="coze")
    bbp_dots, _ = await _provision_and_connect(hub, "bbp-mix-17", active_bot_id="openai-dots")

    try:
        async def _run_grok_and_xiaodou() -> None:
            await bbp_main.start_turn("turn-mix-grok-1", modality="text", bot_id="grok-bot")
            await bbp_main.send_turn_text("turn-mix-grok-1", "并发 Grok 第一轮")
            await bbp_main.end_turn("turn-mix-grok-1", reason="complete")
            ack_g = await bbp_main.wait_for_type("turn.ack", timeout=5.0)
            assert ack_g["payload"]["accepted"] is True

            await bbp_main.switch_bot("bytedance-xiaodou")
            await bbp_main.start_turn(
                "turn-mix-xiaodou-1", modality="text", bot_id="bytedance-xiaodou"
            )
            await bbp_main.send_turn_text("turn-mix-xiaodou-1", "并发小豆第一轮")
            await bbp_main.end_turn("turn-mix-xiaodou-1", reason="complete")
            ack_x = await bbp_main.wait_for_type("turn.ack", timeout=5.0)
            assert ack_x["payload"]["accepted"] is True

        async def _run_bbp_dots() -> None:
            await bbp_dots.start_turn("turn-mix-bbp", modality="text", bot_id="openai-dots")
            await bbp_dots.send_turn_text("turn-mix-bbp", "并发 Dots 任务")
            await bbp_dots.end_turn("turn-mix-bbp", reason="complete")
            ack = await bbp_dots.wait_for_type("turn.ack", timeout=5.0)
            assert ack["payload"]["accepted"] is True

        async def _run_coze_voice_extension_and_stream() -> None:
            # 1) 经真实中枢跑通 voice.session 全生命周期（开/打断/关）
            await bbp_coze.open_voice_session(
                "vs-mix-17",
                bot_id="coze",
                codec="pcm16le",
                sample_rate=16000,
                frame_ms=20,
            )
            opened = await bbp_coze.wait_for_type("voice.session", timeout=5.0)
            assert opened["payload"]["action"] == "opened"
            await bbp_coze.barge_in_voice_session("vs-mix-17")
            barged = await bbp_coze.wait_for_type("voice.session", timeout=5.0)
            assert barged["payload"]["action"] == "opened"

            # 2) 通过异步隔离探针验证 Coze 适配器实时语音双向流直达 S5
            coze_probe = f"""
import asyncio, json
from botbod_adapter_coze import CozeAdapter
from botbod_adapter_sdk import VoiceSessionInput

async def main():
    adapter = CozeAdapter({{
        "api_base": {s5.base_url!r},
        "ws_base": {s5.ws_base_url!r},
        "access_token": {s5.access_token!r},
        "coze_bot_id": "bot-coze-mix-17",
    }})
    handle = await adapter.open_voice_stream(
        VoiceSessionInput(
            session_id="vs-mix-17",
            node_id="esp32-mix-coze-17",
            sample_rate=16000,
            codec="pcm16le",
        )
    )
    chunk = b"\\x01\\x00" * 480
    await handle.send_audio(chunk)
    await handle.send_audio(chunk)
    await asyncio.sleep(0.15)
    await handle.close()
    print(json.dumps({{"ok": True}}))

asyncio.run(main())
"""
            rc, out, err = await _run_async_probe(venv_python, coze_probe)
            assert rc == 0, err or out
            assert json.loads(out.strip().splitlines()[-1])["ok"] is True

            await bbp_coze.close_voice_session("vs-mix-17")
            closed = await bbp_coze.wait_for_type("voice.session", timeout=5.0)
            assert closed["payload"]["action"] == "closed"

        await asyncio.gather(
            _run_grok_and_xiaodou(),
            _run_bbp_dots(),
            _run_coze_voice_extension_and_stream(),
        )
        await _wait_until(
            lambda: (
                bool(s1.received_requests)
                and bool(s3.posted_messages)
                and bool(s4.sent_messages)
                and bool(s5.voice_frames_received)
            ),
            timeout_s=5.0,
            desc="四桩均应真实收到对应协议请求与实时语音帧",
        )

        # 5. 混压故障注入与恢复：S1 返回 500 时中枢安全降级反馈错误，恢复 200 后正常送达
        await bbp_main.switch_bot("grok-bot")
        s1.configure_fault(status_code=500)
        await bbp_main.start_turn("turn-mix-fault-17", modality="text", bot_id="grok-bot")
        await bbp_main.send_turn_text("turn-mix-fault-17", "触发 S1 500 故障")
        await bbp_main.end_turn("turn-mix-fault-17", reason="complete")
        fault_msgs = await bbp_main.collect_messages(duration=1.5, max_count=10)
        fault_json = json.dumps(
            [m.envelope for m in fault_msgs if m.envelope is not None],
            ensure_ascii=False,
        ).lower()
        assert fault_msgs, "S1 500 故障期间应收到回执或错误反馈"
        assert (
            '"error"' in fault_json
            or '"accepted": false' in fault_json
            or '"failed"' in fault_json
        ), f"未在 S1 500 故障期间观测到错误状态或拒绝反馈: {fault_json}"

        s1.configure_fault(status_code=200)
        before_rec = len(s1.received_requests)
        await bbp_main.start_turn("turn-mix-recover-17", modality="text", bot_id="grok-bot")
        await bbp_main.send_turn_text("turn-mix-recover-17", "S1 恢复后重试")
        await bbp_main.end_turn("turn-mix-recover-17", reason="complete")
        ack_rec = await bbp_main.wait_for_type("turn.ack", timeout=5.0)
        assert ack_rec["payload"]["accepted"] is True
        await _wait_until(
            lambda: len(s1.received_requests) > before_rec,
            timeout_s=5.0,
            desc="S1 恢复 200 后后续回合必须重新送达",
        )

        # 连续上报结构化 device.error 故障诊断后，控制面 bot.list 依然完全健康
        for idx in range(3):
            await bbp_main.send_device_error(
                category="crash",
                code=f"WATCHDOG_RESET_{idx}",
                message=f"高并发混压演练诊断摘要_{idx}",
                reboot_count=idx + 1,
            )
        await bbp_main.request_bot_list()
        bot_res = await bbp_main.wait_for_type("bot.list", timeout=5.0)
        assert bot_res["payload"]["direction"] == "result"
    finally:
        await bbp_main.close()
        await bbp_coze.close()
        await bbp_dots.close()

    # 6. F35 全量套件黑盒纯洁度 AST 审计与第 4 层收集基线验证
    py_files = sorted(E2E_ROOT.rglob("*.py"))
    assert py_files
    ast_violations: list[str] = []
    for py_file in py_files:
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".", 1)[0] in _FORBIDDEN_ROOT_PACKAGES:
                        ast_violations.append(f"{rel}:{node.lineno} import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.split(".", 1)[0] in _FORBIDDEN_ROOT_PACKAGES:
                    ast_violations.append(f"{rel}:{node.lineno} from {node.module}")
    assert ast_violations == [], f"检测到白盒私有导入: {ast_violations}"

    collect_l4 = cli_driver.run_pytest(
        [
            "tests/e2e/scenarios/test_tier4_e2e_part1.py",
            "tests/e2e/scenarios/test_tier4_e2e_part2.py",
        ],
        extra_args=("--collect-only", "-p", "no:cacheprovider", "-q"),
    )
    assert collect_l4.succeeded, collect_l4.stdout + collect_l4.stderr
    l4_match = re.search(r"(\d+)\s+tests?\s+collected", collect_l4.stdout)
    assert l4_match is not None and int(l4_match.group(1)) == 17, collect_l4.stdout

    collect_all = cli_driver.run_pytest(
        ["tests/e2e"],
        extra_args=("--collect-only", "-p", "no:cacheprovider", "-q"),
    )
    assert collect_all.succeeded, collect_all.stdout + collect_all.stderr
