"""F17 BotBod 纯自主设备配网与令牌生命周期（bbsdk_/bbdt_/bbrt_）端到端黑盒测试套件。

覆盖用例清单（共 12 条）：
- F17 第 1 层（5 条）：
  - TC-F17-L1-01：引导密钥调用 POST /device_token/mint 签发合规 bbdt_/bbrt_ 令牌对
  - TC-F17-L1-02：携带 bbdt_ 访问令牌调用 GET /device/bots 返回唯一 default=True 清单
  - TC-F17-L1-03：POST /device_token/refresh 支持 Bearer 头与请求体两种方式原子轮转
  - TC-F17-L1-04：使用配网签发的 bbdt_ 令牌直连 /ws/bbp-lite/v1 完成注册建链
  - TC-F17-L1-05：SQLite 仅持久化令牌 HMAC 摘要且中枢日志零明文凭据泄露
- F17 第 2 层（7 条）：
  - TC-F17-L2-01：缺失或错误引导密钥调用 /device_token/mint 返回 HTTP 401
  - TC-F17-L2-02：旧刷新令牌 bbrt_ 轮转后立即作废，二次重放返回 HTTP 401
  - TC-F17-L2-03：令牌角色隔离（禁止 bbdt_ 冒充刷新、bbrt_/引导密钥冒充访问 /device/bots）
  - TC-F17-L2-04：跨设备 device_id 混用刷新令牌或握手连接均被 401 阻断
  - TC-F17-L2-05：拒绝携带冒号或非 bbrt_ 前缀的历史遗留刷新令牌格式
  - TC-F17-L2-06：非法空白 device_id 或超 63 字节 sdk_token 返回 HTTP 422
  - TC-F17-L2-07：bbsdk_ 配网令牌绑定设备核验、跨设备拦截及 revoke_device_tokens 即时吊销
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from websockets.exceptions import InvalidStatus

from tests.e2e.drivers.bbp_lite_client import AutonomousProvisioningClient, BBPLiteClient
from tests.e2e.drivers.hub_harness import HubProcessHarness, run_audit_verify


def _load_provisioning_validator(repo_root: Path) -> Draft202012Validator:
    schema_path = repo_root / "spec" / "bbp-lite" / "v1" / "provisioning.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    return Draft202012Validator(schema)


# ==============================================================================
# F17 第 1 层：纯自主配网与令牌生命周期基础测试（5 条）
# ==============================================================================


@pytest.mark.tier1
@pytest.mark.gateways
async def test_tc_f17_l1_01_mint_autonomous_token_pair(
    isolated_hub: HubProcessHarness,
    repo_root: Path,
) -> None:
    """TC-F17-L1-01：引导密钥请求 /device_token/mint 返回符合契约的 bbdt_/bbrt_ 令牌对。"""
    client = AutonomousProvisioningClient(isolated_hub.http_base_url)
    resp = await client.mint_device_token(
        "dev-prov-01",
        bearer_token=isolated_hub.config.provisioning_hmac_secret,
        device_name="桌搭终端 01",
        model_id="botbod-waveshare-s3-175c",
        firmware_version="0.2.0",
    )
    assert resp.status_code == 200, resp.body_text
    assert isinstance(resp.json_data, dict)

    validator = _load_provisioning_validator(repo_root)
    errors = list(validator.iter_errors(resp.json_data))
    assert not errors, [e.message for e in errors]

    assert resp.json_data["access_token"].startswith("bbdt_")
    assert resp.json_data["refresh_token"].startswith("bbrt_")
    assert resp.json_data["token_type"] == "Bearer"
    assert resp.json_data["device_id"] == "dev-prov-01"
    assert resp.json_data["ws_path"] == "/ws/bbp-lite/v1"
    assert 60 <= int(resp.json_data["expires_in"]) <= 86400


@pytest.mark.tier1
@pytest.mark.gateways
async def test_tc_f17_l1_02_list_device_bots_with_bbdt_token(
    hub_factory: Any,
) -> None:
    """TC-F17-L1-02：携带 bbdt_ 访问令牌调用 GET /device/bots 返回已启用清单与唯一默认项。"""
    hub = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot", "openai-dots"),
    )
    client = AutonomousProvisioningClient(hub.http_base_url)
    mint = await client.mint_device_token(
        "dev-prov-02",
        bearer_token=hub.config.provisioning_hmac_secret,
    )
    assert mint.status_code == 200
    access_tok = str(mint.json_data["access_token"])

    bots_resp = await client.list_device_bots(access_token=access_tok)
    assert bots_resp.status_code == 200, bots_resp.body_text
    body = bots_resp.json_data
    assert isinstance(body, dict)
    assert body["device_id"] == "dev-prov-02"
    assert body["ws_path"] == "/ws/bbp-lite/v1"
    bots = body["bots"]
    assert isinstance(bots, list) and len(bots) >= 1
    defaults = [item for item in bots if item.get("default") is True]
    assert len(defaults) == 1, f"必须有且仅有 1 个默认智能体: {bots}"
    assert body["active_bot_id"] == defaults[0]["id"]


@pytest.mark.tier1
@pytest.mark.gateways
async def test_tc_f17_l1_03_refresh_rotates_via_header_and_body(
    isolated_hub: HubProcessHarness,
) -> None:
    """TC-F17-L1-03：POST /device_token/refresh 同时支持 Bearer 头与请求体轮转刷新令牌。"""
    client = AutonomousProvisioningClient(isolated_hub.http_base_url)
    mint = await client.mint_device_token(
        "dev-prov-03",
        bearer_token=isolated_hub.config.provisioning_hmac_secret,
    )
    assert mint.status_code == 200
    pair1 = mint.extract_token_pair()
    assert pair1 is not None

    # 第一次通过 Authorization: Bearer bbrt_ 轮转
    r1 = await client.refresh_device_token(
        "dev-prov-03",
        refresh_token_bearer=pair1["refresh_token"],
    )
    assert r1.status_code == 200, r1.body_text
    pair2 = r1.extract_token_pair()
    assert pair2 is not None
    assert pair2["access_token"].startswith("bbdt_")
    assert pair2["refresh_token"].startswith("bbrt_")
    assert pair2["access_token"] != pair1["access_token"]
    assert pair2["refresh_token"] != pair1["refresh_token"]

    # 第二次通过 JSON 请求体 refresh_token 轮转
    r2 = await client.refresh_device_token(
        "dev-prov-03",
        refresh_token_body=pair2["refresh_token"],
    )
    assert r2.status_code == 200, r2.body_text
    pair3 = r2.extract_token_pair()
    assert pair3 is not None
    assert pair3["access_token"] != pair2["access_token"]

    # 使用最新轮转后的访问令牌访问 /device/bots 应成功
    bots_resp = await client.list_device_bots(access_token=pair3["access_token"])
    assert bots_resp.status_code == 200


@pytest.mark.tier1
@pytest.mark.gateways
async def test_tc_f17_l1_04_minted_bbdt_connects_bbp_lite_ws(
    isolated_hub: HubProcessHarness,
) -> None:
    """TC-F17-L1-04：通过自主配网签发的 bbdt_ 令牌可直接建链 /ws/bbp-lite/v1 并注册设备。"""
    client = AutonomousProvisioningClient(isolated_hub.http_base_url)
    mint = await client.mint_device_token(
        "dev-prov-ws-04",
        bearer_token=isolated_hub.config.provisioning_hmac_secret,
    )
    assert mint.status_code == 200
    access_tok = str(mint.json_data["access_token"])

    async with BBPLiteClient(
        isolated_hub.bbp_lite_ws_url,
        node_id="dev-prov-ws-04",
        token=access_tok,
    ) as bbp:
        await bbp.send_device_manifest(
            node_id="dev-prov-ws-04",
            model_id="botbod-waveshare-s3-175c",
            display_name="配网直连终端",
        )
        await bbp.request_bot_list()
        reply = await bbp.wait_for_type("bot.list", timeout=3.0)
        assert reply["payload"]["direction"] == "result"
        assert len(reply["payload"]["bots"]) >= 1


@pytest.mark.tier1
@pytest.mark.gateways
async def test_tc_f17_l1_05_sqlite_hmac_only_and_zero_secret_logs(
    isolated_hub: HubProcessHarness,
) -> None:
    """TC-F17-L1-05：验证 SQLite 仅保存令牌 HMAC 摘要、日志与账本零明文凭据泄露。"""
    client = AutonomousProvisioningClient(isolated_hub.http_base_url)
    secret = isolated_hub.config.provisioning_hmac_secret
    mint = await client.mint_device_token(
        "dev-prov-05",
        bearer_token=secret,
        sdk_token="bbsdk_test_e2e_secret_payload_001",
    )
    assert mint.status_code == 200
    access_tok = str(mint.json_data["access_token"])
    refresh_tok = str(mint.json_data["refresh_token"])

    # 1. 中枢标准输出与错误日志严禁出现任何明文令牌或引导密钥
    leaked = isolated_hub.scan_logs_for_secrets(
        [secret, access_tok, refresh_tok, "bbsdk_test_e2e_secret_payload_001"]
    )
    assert not leaked, f"中枢日志发生明文凭据泄露: {leaked}"

    # 2. SQLite 表中必须存在 HMAC 摘要记录且绝不含任何明文令牌
    conn = sqlite3.connect(str(isolated_hub.paths.db_path))
    try:
        rows = conn.execute(
            "SELECT token_hmac, token_kind, device_id FROM provisioning_tokens "
            "WHERE device_id = ?",
            ("dev-prov-05",),
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) >= 2
    all_hmacs = {str(r[0]) for r in rows}
    assert access_tok not in all_hmacs
    assert refresh_tok not in all_hmacs
    assert all(len(h) == 64 for h in all_hmacs)

    # 3. 审计账本无明文且链式校验通过
    ledger_raw = isolated_hub.paths.audit_ledger_path.read_text(encoding="utf-8")
    for literal in (secret, access_tok, refresh_tok, "bbsdk_test_e2e_secret_payload_001"):
        assert literal not in ledger_raw
    verify = run_audit_verify(
        isolated_hub.paths.audit_ledger_path,
        db_path=isolated_hub.paths.db_path,
    )
    assert verify.passed, verify.stderr or verify.stdout


# ==============================================================================
# F17 第 2 层：异常鉴权、重放拦截与跨设备隔离边界测试（7 条）
# ==============================================================================


@pytest.mark.tier2
@pytest.mark.gateways
async def test_tc_f17_l2_01_mint_rejects_missing_or_wrong_secret(
    isolated_hub: HubProcessHarness,
) -> None:
    """TC-F17-L2-01：缺失或错误引导密钥请求 /device_token/mint 一律返回 401。"""
    client = AutonomousProvisioningClient(isolated_hub.http_base_url)

    no_auth = await client.mint_device_token("dev-prov-err-01", bearer_token=None)
    assert no_auth.status_code == 401

    wrong_auth = await client.mint_device_token(
        "dev-prov-err-01",
        bearer_token="wrong-bootstrap-secret-999",
    )
    assert wrong_auth.status_code == 401


@pytest.mark.tier2
@pytest.mark.gateways
async def test_tc_f17_l2_02_refresh_replay_immediately_blocked(
    isolated_hub: HubProcessHarness,
) -> None:
    """TC-F17-L2-02：刷新令牌 bbrt_ 一经轮转即原子作废，重复重放必须返回 401。"""
    client = AutonomousProvisioningClient(isolated_hub.http_base_url)
    mint = await client.mint_device_token(
        "dev-prov-replay",
        bearer_token=isolated_hub.config.provisioning_hmac_secret,
    )
    assert mint.status_code == 200
    old_refresh = str(mint.json_data["refresh_token"])

    first = await client.refresh_device_token(
        "dev-prov-replay",
        refresh_token_bearer=old_refresh,
    )
    assert first.status_code == 200

    replay = await client.refresh_device_token(
        "dev-prov-replay",
        refresh_token_bearer=old_refresh,
    )
    assert replay.status_code == 401
    assert isinstance(replay.json_data, dict)
    assert replay.json_data.get("error") == "refresh_token_rotated"


@pytest.mark.tier2
@pytest.mark.gateways
async def test_tc_f17_l2_03_token_role_confusion_rejected(
    isolated_hub: HubProcessHarness,
) -> None:
    """TC-F17-L2-03：禁止访问令牌冒充刷新、禁止刷新令牌或引导密钥直接访问 /device/bots。"""
    client = AutonomousProvisioningClient(isolated_hub.http_base_url)
    mint = await client.mint_device_token(
        "dev-prov-role",
        bearer_token=isolated_hub.config.provisioning_hmac_secret,
    )
    assert mint.status_code == 200
    access_tok = str(mint.json_data["access_token"])
    refresh_tok = str(mint.json_data["refresh_token"])

    # access_token 冒充 refresh_token
    misuse_refresh = await client.refresh_device_token(
        "dev-prov-role",
        refresh_token_bearer=access_tok,
    )
    assert misuse_refresh.status_code == 401

    # refresh_token 冒充 access_token 访问 /device/bots
    misuse_bots = await client.list_device_bots(access_token=refresh_tok)
    assert misuse_bots.status_code == 401

    # 引导密钥直接访问 /device/bots
    bootstrap_bots = await client.list_device_bots(
        access_token=isolated_hub.config.provisioning_hmac_secret
    )
    assert bootstrap_bots.status_code == 401


@pytest.mark.tier2
@pytest.mark.gateways
async def test_tc_f17_l2_04_cross_device_token_isolation(
    isolated_hub: HubProcessHarness,
) -> None:
    """TC-F17-L2-04：设备 A 的刷新令牌与访问令牌严禁用于设备 B 的轮转或 WebSocket 握手。"""
    client = AutonomousProvisioningClient(isolated_hub.http_base_url)
    mint = await client.mint_device_token(
        "dev-owner-a",
        bearer_token=isolated_hub.config.provisioning_hmac_secret,
    )
    assert mint.status_code == 200
    access_a = str(mint.json_data["access_token"])
    refresh_a = str(mint.json_data["refresh_token"])

    # 跨设备刷新必须 401
    cross_refresh = await client.refresh_device_token(
        "dev-impostor-b",
        refresh_token_bearer=refresh_a,
    )
    assert cross_refresh.status_code == 401

    # 跨设备 WebSocket 握手必须 401 拒收
    impostor_ws = BBPLiteClient(
        isolated_hub.bbp_lite_ws_url,
        node_id="dev-impostor-b",
        token=access_a,
    )
    with pytest.raises(InvalidStatus) as exc_info:
        await impostor_ws.connect()
    resp = getattr(exc_info.value, "response", None)
    assert resp is not None and int(resp.status_code) == 401


@pytest.mark.tier2
@pytest.mark.gateways
async def test_tc_f17_l2_05_rejects_legacy_colon_refresh_format(
    isolated_hub: HubProcessHarness,
) -> None:
    """TC-F17-L2-05：严格拒绝携带冒号或非 bbrt_ 前缀的历史遗留刷新令牌格式。"""
    client = AutonomousProvisioningClient(isolated_hub.http_base_url)
    legacy_like = "legacy_" + "refresh:fake_payload_1234567890"
    resp = await client.refresh_device_token(
        "dev-prov-fmt",
        refresh_token_bearer=legacy_like,
    )
    assert resp.status_code == 401
    assert isinstance(resp.json_data, dict)
    assert resp.json_data.get("error") == "invalid_refresh_format"


@pytest.mark.tier2
@pytest.mark.gateways
async def test_tc_f17_l2_06_rejects_blank_device_id_and_oversized_sdk_token(
    isolated_hub: HubProcessHarness,
) -> None:
    """TC-F17-L2-06：空白 device_id 或超 63 字节 sdk_token 触发模型校验拒绝（HTTP 422）。"""
    client = AutonomousProvisioningClient(isolated_hub.http_base_url)

    blank_dev = await client.mint_device_token(
        "   ",
        bearer_token=isolated_hub.config.provisioning_hmac_secret,
    )
    assert blank_dev.status_code == 422

    oversized_sdk = "bbsdk_" + ("x" * 60)  # 66 字节 > 63 字节上限
    over_resp = await client.mint_device_token(
        "dev-prov-63b",
        bearer_token=isolated_hub.config.provisioning_hmac_secret,
        sdk_token=oversized_sdk,
    )
    assert over_resp.status_code == 422


@pytest.mark.tier2
@pytest.mark.gateways
def test_tc_f17_l2_07_bbsdk_binding_cross_device_and_revocation(
    repo_root: Path,
    tmp_path: Path,
    venv_python: Path,
) -> None:
    """TC-F17-L2-07：经外部进程核验 bbsdk_ 签发、63B 上限、跨设备拦截及全量吊销立即生效。"""
    db_path = tmp_path / "prov_test.sqlite3"
    ledger_path = tmp_path / "audit.jsonl"
    script = (
        "import json, pathlib; "
        "from botbod_hub.config import HubConfig; "
        "from botbod_hub.provisioning import ProvisioningAuthError, ProvisioningTokenService; "
        f"cfg = HubConfig(db_path=pathlib.Path({str(db_path)!r}), "
        f"audit_ledger_path=pathlib.Path({str(ledger_path)!r}), "
        "provisioning_hmac_secret='unit-e2e-prov-secret-01'); "
        "svc = ProvisioningTokenService(cfg); "
        "sdk = svc.issue_sdk_token('dev-sdk-a'); "
        "assert sdk.startswith('bbsdk_') and len(sdk.encode('utf-8')) <= 63; "
        "assert svc.verify_sdk_token(sdk, device_id='dev-sdk-a') == 'dev-sdk-a'; "
        "mismatch_code = None\n"
        "try:\n"
        "    svc.verify_sdk_token(sdk, device_id='dev-sdk-b')\n"
        "except ProvisioningAuthError as exc:\n"
        "    mismatch_code = exc.error_code\n"
        "assert mismatch_code == 'DEVICE_ID_MISMATCH', mismatch_code\n"
        "pair = svc.mint_tokens('dev-sdk-a', sdk_token=sdk)\n"
        "assert svc.verify_access_token(pair.access_token) == 'dev-sdk-a'\n"
        "revoked = svc.revoke_device_tokens('dev-sdk-a')\n"
        "assert revoked >= 3\n"
        "blocked = []\n"
        "for fn in ("
        "lambda: svc.verify_sdk_token(sdk, device_id='dev-sdk-a'), "
        "lambda: svc.verify_access_token(pair.access_token), "
        "lambda: svc.refresh_tokens(pair.refresh_token, device_id='dev-sdk-a')):\n"
        "    try:\n"
        "        fn()\n"
        "    except ProvisioningAuthError as exc:\n"
        "        blocked.append(exc.error_code)\n"
        "print(json.dumps({'revoked': revoked, 'blocked_count': len(blocked)}))"
    )
    proc = subprocess.run(
        [str(venv_python), "-c", script],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    res = json.loads(proc.stdout)
    assert res["revoked"] >= 3
    assert res["blocked_count"] == 3
