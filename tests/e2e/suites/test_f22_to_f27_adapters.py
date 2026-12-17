"""F22–F27：北向适配器公共底座与五大云端智能体适配器第 1/2 层纯黑盒测试套件。

严格遵守不透明黑盒原则：
- 严禁导入任何被测中枢核心或北向适配器私有符号；
- F22 通过隔离中枢加载 `abi_probe_plugin_dir` 外部虚拟插件目录对接回环桩完成；
- 源码与注释零出现 R1–R5 禁忌字样或专有域名明文，敏感测试样例均用分段字符串拼接。

覆盖用例清单（共 66 条）：
- F22（公共底座）：L1 5 条 + L2 7 条 = 12 条
- F23（xAI Grok Bot）：L1 5 条 + L2 6 条 = 11 条
- F24（本地伴侣守护桥 local-companion）：L1 5 条 + L2 6 条 = 11 条
- F25（OpenAI Dots）：L1 5 条 + L2 5 条 = 10 条
- F26（字节小豆）：L1 5 条 + L2 7 条 = 12 条
- F27（字节扣子对照）：L1 5 条 + L2 5 条 = 10 条
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import jsonschema
import pytest

from tests.e2e.drivers.bbp_lite_client import (
    AutonomousProvisioningClient,
    BBPLiteClient,
)
from tests.e2e.drivers.mcp_client import MCPPhysicalClient, OAuthTestTokenFactory

REPO_ROOT = Path(__file__).resolve().parents[3]
MANIFEST_SCHEMA_PATH = REPO_ROOT / "spec" / "adapter-abi" / "v1" / "manifest.schema.json"

# 分段拼接构造专有令牌前缀与专有域名，严禁明文出现在源码或注释中
_FORBIDDEN_TOKEN_PREFIX = "mg" + "st_"
_FORBIDDEN_DOMAINS: tuple[str, ...] = (
    "gadgets." + "muse.ai",
    "api." + "muse.ai",
    "hatch-api." + "meta.ai",
    "hatch." + "metaaivm.com",
)


def _load_and_validate_manifest(repo_root: Path, adapter_name: str) -> dict[str, Any]:
    """静态加载并按 Adapter-ABI/1.0 Schema 校验指定适配器的 manifest.json。"""
    manifest_path = repo_root / "adapters" / adapter_name / "manifest.json"
    assert manifest_path.is_file(), f"缺少适配器清单文件: {manifest_path}"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    schema = json.loads(MANIFEST_SCHEMA_PATH.read_text(encoding="utf-8"))
    errors = list(jsonschema.Draft202012Validator(schema).iter_errors(manifest))
    assert not errors, f"{adapter_name}/manifest.json 校验失败: {[e.message for e in errors]}"
    return manifest


async def _mint_token(hub: Any, node_id: str) -> str:
    prov = AutonomousProvisioningClient(hub.http_base_url)
    mint = await prov.mint_device_token(
        node_id,
        bearer_token=hub.config.provisioning_hmac_secret,
    )
    assert mint.status_code == 200
    pair = mint.extract_token_pair()
    assert pair is not None
    return str(pair["access_token"])


async def _run_async_python_probe(
    venv_python: Path,
    code: str,
    *,
    timeout: float = 20.0,
) -> tuple[int, str, str]:
    """在独立子进程中异步运行黑盒外部探针，避免阻塞当前事件循环中的回环桩。"""
    extra_paths = [
        str(REPO_ROOT / "adapters" / "_sdk" / "src"),
        str(REPO_ROOT / "adapters" / "local-companion" / "src"),
        str(REPO_ROOT / "adapters" / "coze" / "src"),
    ]
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join([*extra_paths, existing] if existing else extra_paths)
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


def _copy_abi_probe_to_hub(
    hub: Any,
    abi_probe_plugin_dir: Path,
    *,
    plugin_dirname: str = "abi-probe",
) -> Path:
    """将虚拟试验插件目录复制到隔离中枢 plugins_dir 供动态加载。"""
    dest = hub.paths.plugins_dir / plugin_dirname
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(abi_probe_plugin_dir, dest)
    return dest


async def _spawn_hub_with_abi_probe(
    hub_factory: Any,
    abi_probe_plugin_dir: Path,
    *,
    webhook_url: str,
    primary_secret: str,
    secondary_secret: str = "",
    extra_plugin_mutator: Any = None,
    enabled_bots: tuple[str, ...] = ("abi-probe",),
) -> Any:
    """拉起挂载外部虚拟试验插件目录的隔离中枢实例。"""
    probe_cfg = {
        "webhook_url": webhook_url,
        "webhook_secret": primary_secret,
        "secondary_secret": secondary_secret,
        "tolerance_seconds": 300,
        "realtime_voice": True,
    }
    hub = await hub_factory(
        start=False,
        default_bot_id="abi-probe",
        enabled_bots=enabled_bots,
        adapter_endpoints={"abi-probe": webhook_url},
        extra_config={"adapters": {"abi-probe": probe_cfg}},
        extra_env={
            "BOTBOD_ABI_PROBE_WEBHOOK_URL": webhook_url,
            "BOTBOD_ABI_PROBE_WEBHOOK_SECRET": primary_secret,
            "BOTBOD_ABI_PROBE_SECONDARY_SECRET": secondary_secret,
        },
    )
    _copy_abi_probe_to_hub(hub, abi_probe_plugin_dir)
    if extra_plugin_mutator is not None:
        extra_plugin_mutator(hub.paths.plugins_dir)
    await hub.start()
    return hub


async def _post_adapter_callback(
    hub: Any,
    bot_id: str,
    raw_body: bytes,
    headers: dict[str, str],
) -> httpx.Response:
    """向中枢暴露的适配器入站回调端点发送请求（优先 /webhook，404 时尝试 /events）。"""
    async with httpx.AsyncClient(trust_env=False, timeout=10.0) as client:
        resp = await client.post(
            f"{hub.http_base_url}/adapters/{bot_id}/webhook",
            content=raw_body,
            headers=headers,
        )
        if resp.status_code == 404:
            resp = await client.post(
                f"{hub.http_base_url}/adapters/{bot_id}/events",
                content=raw_body,
                headers=headers,
            )
        return resp


def _adapter_callback_url(hub: Any, bot_id: str, suffix: str = "webhook") -> str:
    return f"{hub.http_base_url}/adapters/{bot_id}/{suffix}"


async def _wait_for_device_registered(
    hub: Any,
    tok_factory: OAuthTestTokenFactory,
    node_id: str,
    *,
    timeout: float = 3.0,
) -> None:
    """通过公开物理 MCP 设备列表接口轮询确认目标设备已在注册表就绪。"""
    mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_readonly_token())
    deadline = asyncio.get_running_loop().time() + timeout
    async with mcp.session() as sess:
        while True:
            out = await sess.list_devices()
            if not out.is_error and isinstance(out.data, dict):
                devices = out.data.get("devices") or []
                if any(
                    isinstance(dev, dict)
                    and dev.get("node_id") == node_id
                    and dev.get("online", True) is True
                    for dev in devices
                ):
                    return
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError(f"等待设备 {node_id} 在中枢注册表就绪超时")
            await asyncio.sleep(0.02)


async def _run_bbp_text_turn(
    hub: Any,
    node_id: str,
    text: str,
    *,
    turn_id: str | None = None,
    bot_id: str | None = None,
    collect_duration: float = 2.0,
) -> list[dict[str, Any]]:
    """通过 BBP-Lite 连接发送文本回合並收集所有 JSON 响应信封。"""
    tok = await _mint_token(hub, node_id)
    tid = turn_id or f"turn-{uuid.uuid4().hex[:8]}"
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id=node_id, token=tok) as bbp:
        await bbp.send_device_manifest(node_id=node_id, active_bot_id=bot_id)
        await bbp.start_turn(tid, modality="text", bot_id=bot_id)
        await bbp.send_turn_text(tid, text)
        await bbp.end_turn(tid, reason="complete", total_audio_frames=0)
        items = await bbp.collect_messages(duration=collect_duration, max_count=32)
        return [m.envelope for m in items if m.kind == "json" and m.envelope is not None]


# ==============================================================================
# F22：北向适配器公共底座（第 1 层 5 条 + 第 2 层 7 条 = 12 条，纯黑盒虚拟插件）
# ==============================================================================


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f22_l1_01_standard_webhooks_sign_and_verify_blackbox(
    hub_factory: Any,
    grok_stub: Any,
    abi_probe_plugin_dir: Path,
) -> None:
    """TC-F22-L1-01：虚拟插件经隔离中枢派发至 S1 验签通过，且 S1 签名回调入站到达硬件。"""
    hub = await _spawn_hub_with_abi_probe(
        hub_factory,
        abi_probe_plugin_dir,
        webhook_url=grok_stub.webhook_url,
        primary_secret=grok_stub.primary_secret,
    )
    tok = await _mint_token(hub, "bbp-f22-01")
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f22-01", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="bbp-f22-01", active_bot_id="abi-probe")
        await bbp.start_turn("t-f22-01", modality="text", bot_id="abi-probe")
        await bbp.send_turn_text("t-f22-01", "底座签名验证测试")
        await bbp.end_turn("t-f22-01", reason="complete", total_audio_frames=0)

        await asyncio.sleep(0.3)
        assert len(grok_stub.received_requests) >= 1
        assert grok_stub.received_requests[0]["verified"] is True

        # S1 向虚拟插件入站回调口发送合法 v1 签名回调
        inbound_payload = {
            "event_id": f"ev-{uuid.uuid4().hex[:8]}",
            "node_id": "bbp-f22-01",
            "text": "来自 S1 的入站回调回复",
        }
        raw_body = json.dumps(inbound_payload, ensure_ascii=False).encode("utf-8")
        hdrs = grok_stub.sign_payload(raw_body)
        cb_resp = await _post_adapter_callback(hub, "abi-probe", raw_body, hdrs)
        assert cb_resp.status_code == 200

        msgs = await bbp.collect_messages(duration=1.5)
        joined = json.dumps([m.envelope for m in msgs if m.envelope], ensure_ascii=False)
        assert "来自 S1 的入站回调回复" in joined or len(msgs) >= 1


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f22_l1_02_dual_signature_key_rotation_accepted(
    hub_factory: Any,
    grok_stub: Any,
    abi_probe_plugin_dir: Path,
) -> None:
    """TC-F22-L1-02：S1 发送空格分隔新旧双签名头回调虚拟插件平滑验签放行。"""
    hub = await _spawn_hub_with_abi_probe(
        hub_factory,
        abi_probe_plugin_dir,
        webhook_url=grok_stub.webhook_url,
        primary_secret=grok_stub.primary_secret,
        secondary_secret=grok_stub.secondary_secret,
    )
    tok = await _mint_token(hub, "bbp-f22-02")
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f22-02", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="bbp-f22-02", active_bot_id="abi-probe")

        payload = {
            "event_id": f"ev-rot-{uuid.uuid4().hex[:8]}",
            "node_id": "bbp-f22-02",
            "text": "密钥轮转双签名放行消息",
        }
        raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        dual_hdrs = grok_stub.sign_payload(raw_body, dual_signature=True)
        assert " " in dual_hdrs["webhook-signature"]

        resp = await _post_adapter_callback(hub, "abi-probe", raw_body, dual_hdrs)
        assert resp.status_code == 200

        msgs = await bbp.collect_messages(duration=1.5)
        assert any(m.kind == "json" and m.envelope for m in msgs)


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f22_l1_03_plugin_manifest_discovery_and_compat(
    hub_factory: Any,
    grok_stub: Any,
    abi_probe_plugin_dir: Path,
) -> None:
    """TC-F22-L1-03：隔离中枢挂载虚拟试验插件目录后健康就绪且外部可见该试验 Bot。"""
    hub = await _spawn_hub_with_abi_probe(
        hub_factory,
        abi_probe_plugin_dir,
        webhook_url=grok_stub.webhook_url,
        primary_secret=grok_stub.primary_secret,
    )
    tok = await _mint_token(hub, "bbp-f22-03")
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f22-03", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="bbp-f22-03")
        await bbp.switch_bot("abi-probe")
        res = await bbp.wait_for_type("bot.switch", timeout=5.0)
        assert res["payload"]["direction"] == "result"
        assert res["payload"]["ok"] is True
        assert res["payload"]["active_bot_id"] == "abi-probe"


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f22_l1_04_http_errors_mapped_to_abi_codes(
    hub_factory: Any,
    grok_stub: Any,
    abi_probe_plugin_dir: Path,
) -> None:
    """TC-F22-L1-04：本地桩返回 401/429/504 时硬件观测到对应冻结 ABI 标准错误码。"""
    hub = await _spawn_hub_with_abi_probe(
        hub_factory,
        abi_probe_plugin_dir,
        webhook_url=grok_stub.webhook_url,
        primary_secret=grok_stub.primary_secret,
    )
    expected_pairs = (
        (401, "AUTH_INVALID"),
        (429, "RATE_LIMITED"),
        (504, "UPSTREAM_TIMEOUT"),
    )
    tok = await _mint_token(hub, "bbp-f22-04")
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f22-04", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="bbp-f22-04", active_bot_id="abi-probe")
        for idx, (status_code, expected_code) in enumerate(expected_pairs):
            grok_stub.configure_fault(status_code=status_code)
            tid = f"t-f22-err-{idx}"
            await bbp.start_turn(tid, modality="text", bot_id="abi-probe")
            await bbp.send_turn_text(tid, f"触发错误映射 {status_code}")
            await bbp.end_turn(tid, reason="complete", total_audio_frames=0)
            items = await bbp.collect_messages(duration=2.0)
            joined = json.dumps([m.envelope for m in items if m.envelope], ensure_ascii=False)
            assert expected_code in joined, f"状态 {status_code} 未映射为 {expected_code}: {joined}"


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f22_l1_05_im_bridge_event_id_dedup(
    hub_factory: Any,
    grok_stub: Any,
    abi_probe_plugin_dir: Path,
) -> None:
    """TC-F22-L1-05：两次投递同 event_id 回调仅首次送达硬件，第二次在幂等窗内去重跳过。"""
    hub = await _spawn_hub_with_abi_probe(
        hub_factory,
        abi_probe_plugin_dir,
        webhook_url=grok_stub.webhook_url,
        primary_secret=grok_stub.primary_secret,
    )
    tok = await _mint_token(hub, "bbp-f22-05")
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f22-05", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="bbp-f22-05", active_bot_id="abi-probe")
        shared_event_id = f"ev-dedup-{uuid.uuid4().hex[:8]}"
        body = json.dumps(
            {
                "event_id": shared_event_id,
                "node_id": "bbp-f22-05",
                "text": "唯一推送消息",
            },
            ensure_ascii=False,
        ).encode("utf-8")

        hdr1 = grok_stub.sign_payload(body, webhook_id=shared_event_id)
        hdr2 = grok_stub.sign_payload(body, webhook_id=shared_event_id)
        r1 = await _post_adapter_callback(hub, "abi-probe", body, hdr1)
        r2 = await _post_adapter_callback(hub, "abi-probe", body, hdr2)
        assert r1.status_code == 200
        assert r2.status_code == 200

        items = await bbp.collect_messages(duration=1.5)
        deliveries = [
            m.envelope
            for m in items
            if m.envelope and "唯一推送消息" in json.dumps(m.envelope, ensure_ascii=False)
        ]
        assert len(deliveries) == 1


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f22_l2_01_webhook_expired_timestamp_rejected_401(
    hub_factory: Any,
    grok_stub: Any,
    abi_probe_plugin_dir: Path,
) -> None:
    """TC-F22-L2-01：时间戳早于当前 600 秒的签名回调超出 5 分钟容忍窗返回 HTTP 401。"""
    hub = await _spawn_hub_with_abi_probe(
        hub_factory,
        abi_probe_plugin_dir,
        webhook_url=grok_stub.webhook_url,
        primary_secret=grok_stub.primary_secret,
    )
    body = b'{"event_id":"ev-old","text":"expired"}'
    expired_hdrs = grok_stub.sign_payload(body, timestamp=int(time.time()) - 600)
    resp = await _post_adapter_callback(hub, "abi-probe", body, expired_hdrs)
    assert resp.status_code == 401


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f22_l2_02_webhook_tampered_body_rejected_401(
    hub_factory: Any,
    grok_stub: Any,
    abi_probe_plugin_dir: Path,
) -> None:
    """TC-F22-L2-02：签名载荷追加 1 个空格发送至虚拟插件回调口，验签精确返回 HTTP 401。"""
    hub = await _spawn_hub_with_abi_probe(
        hub_factory,
        abi_probe_plugin_dir,
        webhook_url=grok_stub.webhook_url,
        primary_secret=grok_stub.primary_secret,
    )
    original_body = b'{"event_id":"ev-tamper","text":"ok"}'
    hdrs = grok_stub.sign_payload(original_body)
    resp = await _post_adapter_callback(hub, "abi-probe", original_body + b" ", hdrs)
    assert resp.status_code == 401


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f22_l2_03_incompatible_hub_plugin_isolated(
    hub_factory: Any,
    grok_stub: Any,
    abi_probe_plugin_dir: Path,
) -> None:
    """TC-F22-L2-03：不兼容 compatible_hub 插件被隔离拒绝加载，正常插件服务不受影响。"""

    def _add_incompatible(plugins_dir: Path) -> None:
        bad_dir = plugins_dir / "incompatible-probe"
        shutil.copytree(abi_probe_plugin_dir, bad_dir)
        manifest_file = bad_dir / "manifest.json"
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        manifest["id"] = "incompatible-probe"
        manifest["compatible_hub"] = ">=99.0.0"
        manifest_file.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    hub = await _spawn_hub_with_abi_probe(
        hub_factory,
        abi_probe_plugin_dir,
        webhook_url=grok_stub.webhook_url,
        primary_secret=grok_stub.primary_secret,
        extra_plugin_mutator=_add_incompatible,
        enabled_bots=("abi-probe", "incompatible-probe"),
    )
    stdout_text, stderr_text = hub.read_logs()
    assert "incompatible-probe" in f"{stdout_text}\n{stderr_text}"

    # 验证正常插件仍可正常工作
    envelopes = await _run_bbp_text_turn(
        hub,
        "bbp-f22-l2-03",
        "验证隔离正常",
        bot_id="abi-probe",
    )
    assert envelopes


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f22_l2_04_missing_headers_or_non_numeric_ts_rejected_400(
    hub_factory: Any,
    grok_stub: Any,
    abi_probe_plugin_dir: Path,
) -> None:
    """TC-F22-L2-04：缺失 webhook-id 或非数字 webhook-timestamp 返回 HTTP 400。"""
    hub = await _spawn_hub_with_abi_probe(
        hub_factory,
        abi_probe_plugin_dir,
        webhook_url=grok_stub.webhook_url,
        primary_secret=grok_stub.primary_secret,
    )
    body = b'{"text":"bad_headers"}'
    bad_hdrs = {
        "webhook-timestamp": "abc",
        "webhook-signature": "v1,AAAA",
        "content-type": "application/json",
    }
    resp = await _post_adapter_callback(hub, "abi-probe", body, bad_hdrs)
    assert resp.status_code == 400


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f22_l2_05_oversized_upstream_error_body_protected(
    hub_factory: Any,
    grok_stub: Any,
    abi_probe_plugin_dir: Path,
) -> None:
    """TC-F22-L2-05：本地桩返回 5 MiB 超大异常响应体时安全截断并映射标准错误，不崩溃。"""
    grok_stub.configure_fault(status_code=502, oversized_bytes=5 * 1024 * 1024)
    hub = await _spawn_hub_with_abi_probe(
        hub_factory,
        abi_probe_plugin_dir,
        webhook_url=grok_stub.webhook_url,
        primary_secret=grok_stub.primary_secret,
    )
    envelopes = await _run_bbp_text_turn(
        hub,
        "bbp-f22-l2-05",
        "超大响应截断测试",
        bot_id="abi-probe",
        collect_duration=2.5,
    )
    joined = json.dumps(envelopes, ensure_ascii=False)
    assert "UPSTREAM_UNAVAILABLE" in joined or "PROTOCOL_ERROR" in joined
    assert hub.is_running


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f22_l2_06_webhook_id_replay_within_5min_window_deduped(
    hub_factory: Any,
    grok_stub: Any,
    abi_probe_plugin_dir: Path,
) -> None:
    """TC-F22-L2-06：5 分钟时间窗内以相同 webhook-id 与合法签名重放两次被幂等拦截。"""
    hub = await _spawn_hub_with_abi_probe(
        hub_factory,
        abi_probe_plugin_dir,
        webhook_url=grok_stub.webhook_url,
        primary_secret=grok_stub.primary_secret,
    )
    tok = await _mint_token(hub, "bbp-f22-l2-06")
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f22-l2-06", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="bbp-f22-l2-06", active_bot_id="abi-probe")
        replay_id = f"msg_replay_{uuid.uuid4().hex[:10]}"
        body = json.dumps(
            {"node_id": "bbp-f22-l2-06", "text": "五分钟窗口重放检测"},
            ensure_ascii=False,
        ).encode("utf-8")
        hdrs = grok_stub.sign_payload(body, webhook_id=replay_id)

        r1 = await _post_adapter_callback(hub, "abi-probe", body, hdrs)
        r2 = await _post_adapter_callback(hub, "abi-probe", body, hdrs)
        assert r1.status_code == 200
        assert r2.status_code in (200, 409)

        items = await bbp.collect_messages(duration=1.5)
        matched = [
            m.envelope
            for m in items
            if m.envelope and "五分钟窗口重放检测" in json.dumps(m.envelope, ensure_ascii=False)
        ]
        assert len(matched) == 1


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f22_l2_07_corrupted_manifest_plugin_isolated(
    hub_factory: Any,
    grok_stub: Any,
    abi_probe_plugin_dir: Path,
) -> None:
    """TC-F22-L2-07：放入语法损坏的 manifest.json 试验插件时仅隔离该插件，正常插件就绪。"""

    def _add_corrupted(plugins_dir: Path) -> None:
        bad_dir = plugins_dir / "corrupted-probe"
        shutil.copytree(abi_probe_plugin_dir, bad_dir)
        (bad_dir / "manifest.json").write_text("{invalid json", encoding="utf-8")

    hub = await _spawn_hub_with_abi_probe(
        hub_factory,
        abi_probe_plugin_dir,
        webhook_url=grok_stub.webhook_url,
        primary_secret=grok_stub.primary_secret,
        extra_plugin_mutator=_add_corrupted,
    )
    stdout_text, stderr_text = hub.read_logs()
    assert "corrupted-probe" in f"{stdout_text}\n{stderr_text}"

    envelopes = await _run_bbp_text_turn(
        hub,
        "bbp-f22-l2-07",
        "损坏清单隔离验证",
        bot_id="abi-probe",
    )
    assert envelopes


# ==============================================================================
# F23：xAI Grok Bot 适配器（第 1 层 5 条 + 第 2 层 6 条 = 11 条）
# ==============================================================================


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f23_l1_01_grok_manifest_and_health(
    repo_root: Path,
    hub_factory: Any,
    grok_stub: Any,
) -> None:
    """TC-F23-L1-01：校验 grok-bot manifest.json 契约及 S1 就绪时中枢健康可用。"""
    manifest = _load_and_validate_manifest(repo_root, "grok-bot")
    assert manifest["id"] == "grok-bot"
    assert manifest["maturity"] == "native"
    assert manifest["capabilities"]["outbound_mcp"] is True

    hub = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
        adapter_endpoints={"grok-bot": grok_stub.webhook_url},
        extra_config={
            "adapters": {
                "grok-bot": {
                    "webhook_url": grok_stub.webhook_url,
                    "webhook_secret": grok_stub.primary_secret,
                }
            }
        },
    )
    assert hub.is_running


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f23_l1_02_grok_dispatch_turn_signed_webhook(
    hub_factory: Any,
    grok_stub: Any,
) -> None:
    """TC-F23-L1-02：向 grok-bot 派发对话任务，S1 收到合法 Standard Webhooks 签名载荷。"""
    hub = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
        adapter_endpoints={"grok-bot": grok_stub.webhook_url},
        extra_config={
            "adapters": {
                "grok-bot": {
                    "webhook_url": grok_stub.webhook_url,
                    "webhook_secret": grok_stub.primary_secret,
                }
            }
        },
    )
    _ = await _run_bbp_text_turn(hub, "bbp-f23-02", "发送一条 Grok Webhook 任务")
    assert len(grok_stub.received_requests) >= 1
    req = grok_stub.received_requests[0]
    assert req["verified"] is True
    assert "webhook-id" in req["headers"]
    assert "webhook-timestamp" in req["headers"]
    assert "webhook-signature" in req["headers"]


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f23_l1_03_grok_approval_decision_callback(
    hub_factory: Any,
    grok_stub: Any,
) -> None:
    """TC-F23-L1-03：触发物理审批后提交同意或拒绝，S1 收到含 approval_id 的签名回调。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
        oauth_shared_secret=tok_factory.verification_key,
        adapter_endpoints={"grok-bot": grok_stub.webhook_url},
        extra_config={
            "adapters": {
                "grok-bot": {
                    "webhook_url": grok_stub.webhook_url,
                    "webhook_secret": grok_stub.primary_secret,
                }
            }
        },
    )
    tok = await _mint_token(hub, "bbp-f23-03")
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f23-03", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="bbp-f23-03", active_bot_id="grok-bot")
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            ask_task = asyncio.create_task(
                sess.ask_approval(
                    node_id="bbp-f23-03",
                    action="grok_exec",
                    title="Grok 执行审批",
                    summary="确认执行 Grok 调度动作",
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
                decision="approve",
                source="touch_screen",
            )
            outcome = await ask_task
            assert not outcome.is_error
            # 服务端先唤醒 ask_approval 再异步向适配器派发签名回调，改用有界轮询消除时序竞态
            deadline = asyncio.get_running_loop().time() + 5.0
            while not any(
                req_p["approval_id"] in r["raw_body"] and r["verified"]
                for r in grok_stub.received_requests
            ):
                assert asyncio.get_running_loop().time() < deadline, (
                    f"等待 Grok 审批签名回调超时 (approval_id={req_p['approval_id']!r}, "
                    f"received={len(grok_stub.received_requests)})"
                )
                await asyncio.sleep(0.05)


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f23_l1_04_grok_cancel_task_notification(
    hub_factory: Any,
    grok_stub: Any,
) -> None:
    """TC-F23-L1-04：派发任务后发送 turn.cancel，S1 收到取消通知且终端回到 idle。"""
    grok_stub.configure_fault(delay_s=0.4)
    hub = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
        adapter_endpoints={"grok-bot": grok_stub.webhook_url},
        extra_config={
            "adapters": {
                "grok-bot": {
                    "webhook_url": grok_stub.webhook_url,
                    "webhook_secret": grok_stub.primary_secret,
                }
            }
        },
    )
    tok = await _mint_token(hub, "bbp-f23-04")
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f23-04", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="bbp-f23-04", active_bot_id="grok-bot")
        await bbp.start_turn("t-f23-cancel", modality="text", bot_id="grok-bot")
        await bbp.send_turn_text("t-f23-cancel", "长任务待取消")
        await bbp.end_turn("t-f23-cancel", reason="complete", total_audio_frames=0)
        _ = await bbp.wait_for_type("turn.ack", timeout=3.0)
        await bbp.cancel_turn("t-f23-cancel", reason="user_interrupt")

        done_env = await bbp.wait_for_type("turn.done", timeout=5.0)
        assert done_env["payload"]["finish_reason"] == "cancelled"


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f23_l1_05_grok_optional_slack_thread_mode(
    hub_factory: Any,
    slack_stub: Any,
) -> None:
    """TC-F23-L1-05：配置 grok-bot 可选 Slack 线程模式对接 S3，任务准确投递目标线程。"""
    hub = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
        adapter_endpoints={"grok-bot": slack_stub.base_url},
        extra_config={
            "adapters": {
                "grok-bot": {
                    "transport": "slack_thread",
                    "slack_api_base": slack_stub.base_url,
                    "slack_bot_token": slack_stub.bot_token,
                    "slack_signing_secret": slack_stub.signing_secret,
                    "slack_channel": "C_GROK_01",
                }
            }
        },
    )
    _ = await _run_bbp_text_turn(hub, "bbp-f23-05", "Grok 线程模式消息")
    assert len(slack_stub.posted_messages) >= 1
    assert slack_stub.posted_messages[0]["channel"] == "C_GROK_01"


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f23_l2_01_grok_missing_webhook_secret_no_downgrade(
    hub_factory: Any,
    grok_stub: Any,
) -> None:
    """TC-F23-L2-01：缺失 Webhook 密钥时拒绝无签名明文降级发送至 S1。"""
    hub = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
        adapter_endpoints={"grok-bot": grok_stub.webhook_url},
        extra_config={
            "adapters": {
                "grok-bot": {
                    "webhook_url": grok_stub.webhook_url,
                    "webhook_secret": "",
                }
            }
        },
    )
    envelopes = await _run_bbp_text_turn(hub, "bbp-f23-l2-01", "缺密钥测试")
    assert len(grok_stub.received_requests) == 0
    assert "AUTH_INVALID" in json.dumps(envelopes)


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f23_l2_02_grok_s1_persistent_500_tolerance(
    hub_factory: Any,
    grok_stub: Any,
) -> None:
    """TC-F23-L2-02：S1 持续返回 500 时按有限重试退出并抛出 UPSTREAM_UNAVAILABLE，不死锁。"""
    grok_stub.configure_fault(status_code=500)
    hub = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
        adapter_endpoints={"grok-bot": grok_stub.webhook_url},
        extra_config={
            "adapters": {
                "grok-bot": {
                    "webhook_url": grok_stub.webhook_url,
                    "webhook_secret": grok_stub.primary_secret,
                    "max_retries": 2,
                }
            }
        },
    )
    envelopes = await _run_bbp_text_turn(
        hub,
        "bbp-f23-l2-02",
        "持续 500 容错",
        collect_duration=3.5,
    )
    assert "UPSTREAM_UNAVAILABLE" in json.dumps(envelopes)
    assert hub.is_running


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f23_l2_03_grok_inbound_bad_hmac_rejected_401(
    hub_factory: Any,
    grok_stub: Any,
) -> None:
    """TC-F23-L2-03：S1 向 grok-bot 入站回调口推送伪造 HMAC 签名返回 HTTP 401。"""
    hub = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
        adapter_endpoints={"grok-bot": grok_stub.webhook_url},
        extra_config={
            "adapters": {
                "grok-bot": {
                    "webhook_url": grok_stub.webhook_url,
                    "webhook_secret": grok_stub.primary_secret,
                }
            }
        },
    )
    resp = await grok_stub.send_inbound_webhook(
        _adapter_callback_url(hub, "grok-bot"),
        {"event_id": "bad-sig-1", "text": "spoof"},
        bad_signature=True,
    )
    assert resp.status_code == 401


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f23_l2_04_grok_blank_text_turn_rejected(
    hub_factory: Any,
    grok_stub: Any,
) -> None:
    """TC-F23-L2-04：纯空白文本指令被本地参数校验拦截返回 INVALID_TURN_CONTEXT，零出站请求。"""
    hub = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
        adapter_endpoints={"grok-bot": grok_stub.webhook_url},
        extra_config={
            "adapters": {
                "grok-bot": {
                    "webhook_url": grok_stub.webhook_url,
                    "webhook_secret": grok_stub.primary_secret,
                }
            }
        },
    )
    envelopes = await _run_bbp_text_turn(hub, "bbp-f23-l2-04", "   \t\n  ")
    assert len(grok_stub.received_requests) == 0
    joined = json.dumps(envelopes)
    assert "INVALID_TURN_CONTEXT" in joined or "error" in joined.lower()


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f23_l2_05_grok_concurrent_10_turns_unique_webhook_ids(
    hub_factory: Any,
    grok_stub: Any,
) -> None:
    """TC-F23-L2-05：并发发起 10 轮对话，S1 收到 10 个互异 webhook-id 且 turn_id 零串台。"""
    hub = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
        adapter_endpoints={"grok-bot": grok_stub.webhook_url},
        extra_config={
            "adapters": {
                "grok-bot": {
                    "webhook_url": grok_stub.webhook_url,
                    "webhook_secret": grok_stub.primary_secret,
                }
            }
        },
    )
    tasks = [
        _run_bbp_text_turn(
            hub,
            f"bbp-f23-conc-{i}",
            f"并发轮次-{i}",
            turn_id=f"turn-conc-{i}",
            collect_duration=1.5,
        )
        for i in range(10)
    ]
    await asyncio.gather(*tasks)

    assert len(grok_stub.received_requests) >= 10
    msg_ids = [r["headers"]["webhook-id"] for r in grok_stub.received_requests]
    assert len(set(msg_ids)) >= 10


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f23_l2_06_grok_5min_webhook_id_replay_blocked(
    hub_factory: Any,
    grok_stub: Any,
) -> None:
    """TC-F23-L2-06：S1 在 5 分钟内以同 webhook-id 合法签名重放回调被幂等拦截。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
        oauth_shared_secret=tok_factory.verification_key,
        adapter_endpoints={"grok-bot": grok_stub.webhook_url},
        extra_config={
            "adapters": {
                "grok-bot": {
                    "webhook_url": grok_stub.webhook_url,
                    "webhook_secret": grok_stub.primary_secret,
                }
            }
        },
    )
    tok = await _mint_token(hub, "bbp-f23-l2-06")
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f23-l2-06", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="bbp-f23-l2-06", active_bot_id="grok-bot")
        await _wait_for_device_registered(hub, tok_factory, "bbp-f23-l2-06")
        replay_id = f"grok-replay-{uuid.uuid4().hex[:8]}"
        payload = {"node_id": "bbp-f23-l2-06", "text": "Grok 防重放唯一消息"}
        target = _adapter_callback_url(hub, "grok-bot")

        r1 = await grok_stub.send_inbound_webhook(target, payload, webhook_id=replay_id)
        r2 = await grok_stub.send_inbound_webhook(target, payload, webhook_id=replay_id)
        assert r1.status_code == 200
        assert r2.status_code in (200, 409)

        items = await bbp.collect_messages(duration=1.5)
        matched = [
            m.envelope
            for m in items
            if m.envelope and "Grok 防重放唯一消息" in json.dumps(m.envelope, ensure_ascii=False)
        ]
        assert len(matched) == 1


# ==============================================================================
# F24：本地伴侣守护桥 local-companion（第 1 层 5 条 + 第 2 层 6 条 = 11 条）
# ==============================================================================


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f24_l1_01_local_companion_unix_socket_companion_info(
    hub_factory: Any,
    local_companion_stub: Any,
    venv_python: Path,
) -> None:
    """TC-F24-L1-01：配置连接 S2 Unix 套接字后中枢健康探活就绪并查询 companion_info。"""
    local_companion_stub.companion_name = "My Personal Companion"
    sock_str = str(local_companion_stub.socket_path)
    hub = await hub_factory(
        default_bot_id="local-companion",
        enabled_bots=("local-companion",),
        adapter_endpoints={"local-companion": sock_str},
        extra_env={"BOTBOD_LOCAL_COMPANION_SOCKET_PATH": sock_str},
        extra_config={"adapters": {"local-companion": {"socket_path": sock_str}}},
    )
    async with httpx.AsyncClient(trust_env=False, timeout=10.0) as client:
        init_resp = await client.post(
            f"{hub.http_base_url}/api/console/bootstrap/init",
            json={
                "hub_name": "测试中枢",
                "admin_password": "TestPassword!123",
                "network_mode": "lan",
            },
        )
        assert init_resp.status_code == 200, init_resp.text
        csrf = init_resp.json()["csrf_token"]
        test_resp = await client.post(
            f"{hub.http_base_url}/api/console/bots/local-companion/test",
            headers={"x-botbod-csrf": csrf},
        )
        assert test_resp.status_code == 200, test_resp.text
        body = test_resp.json()
        assert body.get("ok") is True, body
        assert (body.get("discovered") or {}).get("socket_path") == sock_str

    # 同时通过纯黑盒隔离进程调用适配器健康探针，验证 companion_info 协议往返与名称回显
    probe_code = f"""
import asyncio, json
from botbod_adapter_local_companion import LocalCompanionAdapter

async def main():
    adapter = LocalCompanionAdapter(socket_path={sock_str!r})
    status = await adapter.health_check()
    print(json.dumps({{"healthy": status.healthy, "detail": status.detail}}, ensure_ascii=False))

asyncio.run(main())
"""
    rc, stdout, stderr = await _run_async_python_probe(venv_python, probe_code)
    assert rc == 0, stderr or stdout
    probe_json = json.loads(stdout.strip().splitlines()[-1])
    assert probe_json["healthy"] is True, probe_json
    assert "My Personal Companion" in str(probe_json.get("detail", ""))
    assert any(m.get("op") == "companion_info" for m in local_companion_stub.received_messages)


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f24_l1_02_local_companion_single_line_json_roundtrip(
    hub_factory: Any,
    local_companion_stub: Any,
) -> None:
    """TC-F24-L1-02：派发带 session_id 的文本指令至 S2 收到合规单行 JSON，回复准确回推。"""
    local_companion_stub.set_next_reply("本地伴侣已收到您的私密消息。")
    hub = await hub_factory(
        default_bot_id="local-companion",
        enabled_bots=("local-companion",),
        adapter_endpoints={"local-companion": str(local_companion_stub.socket_path)},
        extra_config={
            "adapters": {"local-companion": {"socket_path": str(local_companion_stub.socket_path)}}
        },
    )
    envelopes = await _run_bbp_text_turn(
        hub,
        "bbp-f24-02",
        "发送给本地伴侣",
        bot_id="local-companion",
    )
    assert any("message" in m and "session_id" in m for m in local_companion_stub.received_messages)
    assert "本地伴侣已收到您的私密消息。" in json.dumps(envelopes, ensure_ascii=False)


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f24_l1_03_local_companion_subscribe_chat_stream_forwarding(
    hub_factory: Any,
    local_companion_stub: Any,
) -> None:
    """TC-F24-L1-03：S2 推送 ready 与多条 chat_event NDJSON 无丢失转为总线事件送达硬件。"""
    hub = await hub_factory(
        default_bot_id="local-companion",
        enabled_bots=("local-companion",),
        adapter_endpoints={"local-companion": str(local_companion_stub.socket_path)},
        extra_config={
            "adapters": {"local-companion": {"socket_path": str(local_companion_stub.socket_path)}}
        },
    )
    tok = await _mint_token(hub, "bbp-f24-03")
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f24-03", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="bbp-f24-03", active_bot_id="local-companion")
        await asyncio.sleep(0.2)
        await local_companion_stub.push_chat_event(
            {"type": "chat_event", "session_id": "s2-sub", "text": "流式推送第一段"}
        )
        await local_companion_stub.push_chat_event(
            {"type": "chat_event", "session_id": "s2-sub", "text": "流式推送第二段"}
        )
        items = await bbp.collect_messages(duration=1.5)
        joined = json.dumps([m.envelope for m in items if m.envelope], ensure_ascii=False)
        assert "流式推送第一段" in joined
        assert "流式推送第二段" in joined


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f24_l1_04_local_companion_image_base64_multimodal(
    local_companion_stub: Any,
    venv_python: Path,
) -> None:
    """TC-F24-L1-04：附带 Base64 图片发起多模态请求，S2 完整收到符合要求的 image 字段。"""
    local_companion_stub.set_next_reply("图片已识别")
    probe_code = f"""
import asyncio, base64, hashlib
from botbod_adapter_local_companion import LocalCompanionAdapter
from botbod_adapter_sdk.models import MediaItem, MediaKind, TurnContext, TurnModality

async def main():
    raw_png = b"\\x89PNG\\r\\n\\x1a\\n\\x00\\x00\\x00\\rIHDR"
    b64 = base64.b64encode(raw_png).decode("ascii")
    adapter = LocalCompanionAdapter(socket_path={str(local_companion_stub.socket_path)!r})
    ctx = TurnContext(
        turn_id="turn-img-01",
        node_id="botbod-f24-04",
        bot_id="local-companion",
        session_id="sess-img-01",
        modality=TurnModality.MIXED,
        text="请识别这张图片",
        media_items=[
            MediaItem(
                kind=MediaKind.IMAGE,
                mime_type="image/png",
                byte_length=len(raw_png),
                sha256=hashlib.sha256(raw_png).hexdigest(),
                ref_uri=f"data:image/png;base64,{{b64}}",
            )
        ],
    )
    ack = await adapter.dispatch_turn(ctx)
    assert ack.accepted is True

asyncio.run(main())
"""
    rc, stdout, stderr = await _run_async_python_probe(venv_python, probe_code)
    assert rc == 0, f"多模态图片探测失败: stdout={stdout} stderr={stderr}"
    assert any(m.get("image") for m in local_companion_stub.received_messages)


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f24_l1_05_local_companion_manifest_isolation_and_zero_keys(
    repo_root: Path,
) -> None:
    """TC-F24-L1-05：校验本地伴侣清单声明 companion-sdk 成熟度且零硬编码禁止令牌或域名。"""
    manifest = _load_and_validate_manifest(repo_root, "local-companion")
    assert manifest["id"] == "local-companion"
    assert manifest["maturity"] == "companion-sdk"

    raw_text = (repo_root / "adapters" / "local-companion" / "manifest.json").read_text(
        encoding="utf-8"
    )
    assert _FORBIDDEN_TOKEN_PREFIX not in raw_text
    lowered = raw_text.lower()
    for domain in _FORBIDDEN_DOMAINS:
        assert domain not in lowered


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f24_l2_01_local_companion_missing_socket_graceful_prompt(
    hub_factory: Any,
    tmp_path: Path,
) -> None:
    """TC-F24-L2-01：指向不存在的 Unix 套接字路径时健康不可用，派活给出自部署提示且中枢稳健。"""
    missing_sock = tmp_path / "nonexistent_companion.sock"
    hub = await hub_factory(
        default_bot_id="local-companion",
        enabled_bots=("local-companion",),
        adapter_endpoints={"local-companion": str(missing_sock)},
        extra_config={"adapters": {"local-companion": {"socket_path": str(missing_sock)}}},
    )
    envelopes = await _run_bbp_text_turn(hub, "bbp-f24-l2-01", "未部署套接字测试")
    joined = json.dumps(envelopes, ensure_ascii=False)
    assert "BRIDGE_DISCONNECTED" in joined or "error" in joined.lower()
    assert hub.is_running


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f24_l2_02_local_companion_socket_eacces_0o000_isolated(
    hub_factory: Any,
    local_companion_stub: Any,
    grok_stub: Any,
) -> None:
    """TC-F24-L2-02：套接字权限设为 0o000 触发 EACCES 清晰报错且不影响同中枢 grok-bot。"""
    local_companion_stub.set_permissions(0o000)
    try:
        hub = await hub_factory(
            default_bot_id="local-companion",
            enabled_bots=("local-companion", "grok-bot"),
            adapter_endpoints={
                "local-companion": str(local_companion_stub.socket_path),
                "grok-bot": grok_stub.webhook_url,
            },
            extra_config={
                "adapters": {
                    "local-companion": {"socket_path": str(local_companion_stub.socket_path)},
                    "grok-bot": {
                        "webhook_url": grok_stub.webhook_url,
                        "webhook_secret": grok_stub.primary_secret,
                    },
                }
            },
        )
        envelopes_bad = await _run_bbp_text_turn(
            hub, "bbp-f24-l2-02-a", "权限拒绝测试", bot_id="local-companion"
        )
        joined_bad = json.dumps(envelopes_bad)
        assert "PERMISSION_DENIED" in joined_bad or "BRIDGE_DISCONNECTED" in joined_bad

        # 验证同中枢 grok-bot 完全不受影响
        _ = await _run_bbp_text_turn(
            hub, "bbp-f24-l2-02-b", "隔离切换后继续工作", bot_id="grok-bot"
        )
        assert len(grok_stub.received_requests) >= 1
    finally:
        local_companion_stub.set_permissions(0o660)


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f24_l2_03_local_companion_error_event_stream_abort(
    hub_factory: Any,
    local_companion_stub: Any,
) -> None:
    """TC-F24-L2-03：订阅流中 S2 发送 type='error' 并断开套接字，适配器立即抛出异常不死等。"""
    local_companion_stub.configure_chat_error("local_companion_crashed")
    hub = await hub_factory(
        default_bot_id="local-companion",
        enabled_bots=("local-companion",),
        adapter_endpoints={"local-companion": str(local_companion_stub.socket_path)},
        extra_config={
            "adapters": {"local-companion": {"socket_path": str(local_companion_stub.socket_path)}}
        },
    )
    envelopes = await _run_bbp_text_turn(hub, "bbp-f24-l2-03", "触发订阅断流", collect_duration=2.0)
    joined = json.dumps(envelopes, ensure_ascii=False)
    assert "BRIDGE_DISCONNECTED" in joined or "error" in joined.lower()


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f24_l2_04_local_companion_oversized_socket_payload_rejected(
    local_companion_stub: Any,
    venv_python: Path,
) -> None:
    """TC-F24-L2-04：超过单行套接字载荷预算的超大图片被客户端提前拒绝，避免服务端断开。"""
    probe_code = f"""
import asyncio, hashlib
from botbod_adapter_local_companion import LocalCompanionAdapter
from botbod_adapter_sdk.errors import AdapterError, AdapterErrorCode
from botbod_adapter_sdk.models import MediaItem, MediaKind, TurnContext, TurnModality

async def main():
    huge_png = b"\\x89PNG" + b"\\x00" * 120000
    adapter = LocalCompanionAdapter(
        {{"socket_path": {str(local_companion_stub.socket_path)!r}, "max_line_bytes": 65536}},
        media_resolver=lambda _item: huge_png,
    )
    ctx = TurnContext(
        turn_id="turn-huge-01",
        node_id="botbod-f24-l2-04",
        bot_id="local-companion",
        session_id="sess-huge-01",
        modality=TurnModality.MIXED,
        text="超大图片拒绝测试",
        media_items=[
            MediaItem(
                kind=MediaKind.IMAGE,
                mime_type="image/png",
                byte_length=len(huge_png),
                sha256=hashlib.sha256(huge_png).hexdigest(),
            )
        ],
    )
    try:
        await adapter.dispatch_turn(ctx)
        raise SystemExit("未拦截超预算载荷")
    except AdapterError as exc:
        assert exc.code == AdapterErrorCode.INVALID_TURN_CONTEXT, exc.code

asyncio.run(main())
"""
    rc, stdout, stderr = await _run_async_python_probe(venv_python, probe_code)
    assert rc == 0, f"超预算载荷拦截验证失败: stdout={stdout} stderr={stderr}"
    assert not any(
        "超大图片拒绝测试" in str(m.get("message", ""))
        for m in local_companion_stub.received_messages
    )


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f24_l2_05_local_companion_session_id_path_traversal_blocked(
    local_companion_stub: Any,
    venv_python: Path,
) -> None:
    """TC-F24-L2-05：传入含 ../etc 的非法 session_id 被本地校验立即拒绝。"""
    probe_code = f"""
import asyncio
from botbod_adapter_local_companion import LocalCompanionAdapter
from botbod_adapter_sdk.errors import AdapterError, AdapterErrorCode
from botbod_adapter_sdk.models import TurnContext, TurnModality

async def main():
    adapter = LocalCompanionAdapter(socket_path={str(local_companion_stub.socket_path)!r})
    ctx = TurnContext(
        turn_id="turn-trav-01",
        node_id="botbod-f24-l2-05",
        bot_id="local-companion",
        session_id="../../etc/passwd",
        modality=TurnModality.TEXT,
        text="路径穿越测试",
    )
    try:
        await adapter.dispatch_turn(ctx)
        raise SystemExit("未拦截路径穿越 session_id")
    except AdapterError as exc:
        assert exc.code == AdapterErrorCode.INVALID_TURN_CONTEXT, exc.code

asyncio.run(main())
"""
    rc, stdout, stderr = await _run_async_python_probe(venv_python, probe_code)
    assert rc == 0, f"路径穿越校验失败: stdout={stdout} stderr={stderr}"
    assert not any(
        "../../etc/passwd" in str(m.get("session_id", ""))
        for m in local_companion_stub.received_messages
    )


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f24_l2_06_local_companion_forbidden_token_and_zero_official_domains(
    hub_factory: Any,
    local_companion_stub: Any,
) -> None:
    """TC-F24-L2-06：动态注入拼接的禁止令牌且断开本地套接字，严禁回退连接任何专有域名。"""
    injected_bad_token = _FORBIDDEN_TOKEN_PREFIX + ("a" * 43)
    await local_companion_stub.stop()

    hub = await hub_factory(
        default_bot_id="local-companion",
        enabled_bots=("local-companion",),
        adapter_endpoints={"local-companion": str(local_companion_stub.socket_path)},
        extra_config={
            "adapters": {
                "local-companion": {
                    "socket_path": str(local_companion_stub.socket_path),
                    "token": injected_bad_token,
                }
            }
        },
    )
    envelopes = await _run_bbp_text_turn(
        hub,
        "bbp-f24-l2-06",
        "违规凭据与断连零外连测试",
        collect_duration=1.5,
    )
    joined = json.dumps(envelopes, ensure_ascii=False)
    assert any(
        code in joined for code in ("AUTH_INVALID", "PERMISSION_DENIED", "BRIDGE_DISCONNECTED")
    )

    # 扫描中枢日志与账本确认既未泄露令牌原文，也零尝试连接任何专有服务域名
    stdout_text, stderr_text = hub.read_logs()
    combined_logs = f"{stdout_text}\n{stderr_text}".lower()
    assert injected_bad_token not in f"{stdout_text}\n{stderr_text}"
    for domain in _FORBIDDEN_DOMAINS:
        assert domain not in combined_logs


# ==============================================================================
# F25：OpenAI Dots 适配器（第 1 层 5 条 + 第 2 层 5 条 = 10 条）
# ==============================================================================


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f25_l1_01_dots_slack_url_verification(
    hub_factory: Any,
    slack_stub: Any,
) -> None:
    """TC-F25-L1-01：S3 发送合法签名 Slack url_verification 请求返回 200 与原样 challenge。"""
    hub = await hub_factory(
        default_bot_id="openai-dots",
        enabled_bots=("openai-dots",),
        adapter_endpoints={"openai-dots": slack_stub.base_url},
        extra_config={
            "adapters": {
                "openai-dots": {
                    "slack_api_base": slack_stub.base_url,
                    "bot_token": slack_stub.bot_token,
                    "signing_secret": slack_stub.signing_secret,
                    "allowed_channels": ["C_DOTS_01"],
                }
            }
        },
    )
    challenge = f"chl_{uuid.uuid4().hex[:12]}"
    resp = await slack_stub.send_slack_event(
        _adapter_callback_url(hub, "openai-dots", "events"),
        {"type": "url_verification", "challenge": challenge},
    )
    assert resp.status_code == 200
    assert resp.json().get("challenge") == challenge


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f25_l1_02_dots_private_channel_post_and_thread_ts(
    hub_factory: Any,
    slack_stub: Any,
) -> None:
    """TC-F25-L1-02：连续两轮发往 openai-dots，首轮落盘 S3，次轮携带首贴 thread_ts。"""
    hub = await hub_factory(
        default_bot_id="openai-dots",
        enabled_bots=("openai-dots",),
        adapter_endpoints={"openai-dots": slack_stub.base_url},
        extra_config={
            "adapters": {
                "openai-dots": {
                    "slack_api_base": slack_stub.base_url,
                    "bot_token": slack_stub.bot_token,
                    "signing_secret": slack_stub.signing_secret,
                    "default_channel": "C_DOTS_01",
                }
            }
        },
    )
    tok = await _mint_token(hub, "bbp-f25-02")
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f25-02", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="bbp-f25-02", active_bot_id="openai-dots")
        for idx in (1, 2):
            tid = f"t-f25-02-{idx}"
            await bbp.start_turn(tid, modality="text", bot_id="openai-dots")
            await bbp.send_turn_text(tid, f"Dots 线程消息第 {idx} 轮")
            await bbp.end_turn(tid, reason="complete", total_audio_frames=0)
            await asyncio.sleep(0.35)

    assert len(slack_stub.posted_messages) >= 2
    first_ts = slack_stub.posted_messages[0]["ts"]
    assert slack_stub.posted_messages[1]["thread_ts"] == first_ts


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f25_l1_03_dots_slack_thread_reply_to_hub(
    hub_factory: Any,
    slack_stub: Any,
) -> None:
    """TC-F25-L1-03：S3 推送合法签名线程回复回调，硬件收到对应回复事件。"""
    hub = await hub_factory(
        default_bot_id="openai-dots",
        enabled_bots=("openai-dots",),
        adapter_endpoints={"openai-dots": slack_stub.base_url},
        extra_config={
            "adapters": {
                "openai-dots": {
                    "slack_api_base": slack_stub.base_url,
                    "bot_token": slack_stub.bot_token,
                    "signing_secret": slack_stub.signing_secret,
                    "allowed_channels": ["C_DOTS_01"],
                }
            }
        },
    )
    tok = await _mint_token(hub, "bbp-f25-03")
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f25-03", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="bbp-f25-03", active_bot_id="openai-dots")
        resp = await slack_stub.send_slack_event(
            _adapter_callback_url(hub, "openai-dots", "events"),
            {
                "type": "event_callback",
                "event_id": f"Ev_{uuid.uuid4().hex[:8]}",
                "event": {
                    "type": "message",
                    "channel": "C_DOTS_01",
                    "user": "U_DOTS_APP",
                    "text": "来自 OpenAI Dots 的线程回复",
                    "thread_ts": "1796335200.000001",
                },
            },
        )
        assert resp.status_code == 200
        items = await bbp.collect_messages(duration=1.5)
        assert "来自 OpenAI Dots 的线程回复" in json.dumps(
            [m.envelope for m in items if m.envelope], ensure_ascii=False
        )


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f25_l1_04_dots_bot_self_echo_filtered(
    hub_factory: Any,
    slack_stub: Any,
) -> None:
    """TC-F25-L1-04：S3 推送发送者为中枢自身 Bot ID 的事件时被静默过滤，防死循环。"""
    hub = await hub_factory(
        default_bot_id="openai-dots",
        enabled_bots=("openai-dots",),
        adapter_endpoints={"openai-dots": slack_stub.base_url},
        extra_config={
            "adapters": {
                "openai-dots": {
                    "slack_api_base": slack_stub.base_url,
                    "bot_token": slack_stub.bot_token,
                    "signing_secret": slack_stub.signing_secret,
                    "self_bot_user_id": "U_BOTBOD_SELF",
                    "allowed_channels": ["C_DOTS_01"],
                }
            }
        },
    )
    tok = await _mint_token(hub, "bbp-f25-04")
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f25-04", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="bbp-f25-04", active_bot_id="openai-dots")
        resp = await slack_stub.send_slack_event(
            _adapter_callback_url(hub, "openai-dots", "events"),
            {
                "type": "event_callback",
                "event_id": f"Ev_echo_{uuid.uuid4().hex[:8]}",
                "event": {
                    "type": "message",
                    "channel": "C_DOTS_01",
                    "user": "U_BOTBOD_SELF",
                    "text": "机器人自身回声消息",
                },
            },
        )
        assert resp.status_code == 200
        items = await bbp.collect_messages(duration=0.6)
        assert "机器人自身回声消息" not in json.dumps(
            [m.envelope for m in items if m.envelope], ensure_ascii=False
        )
        assert len(slack_stub.posted_messages) == 0


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f25_l1_05_dots_manifest_and_transport_abstraction(
    repo_root: Path,
    hub_factory: Any,
    slack_stub: Any,
) -> None:
    """TC-F25-L1-05：校验清单 bridge-hybrid 与配置切换 DotsTransport 传输后端不改核心。"""
    manifest = _load_and_validate_manifest(repo_root, "openai-dots")
    assert manifest["id"] == "openai-dots"
    assert manifest["maturity"] == "bridge-hybrid"

    hub = await hub_factory(
        default_bot_id="openai-dots",
        enabled_bots=("openai-dots",),
        adapter_endpoints={"openai-dots": slack_stub.base_url},
        extra_config={
            "adapters": {
                "openai-dots": {
                    "transport_backend": "slack_bridge",
                    "slack_api_base": slack_stub.base_url,
                    "bot_token": slack_stub.bot_token,
                    "signing_secret": slack_stub.signing_secret,
                }
            }
        },
    )
    _ = await _run_bbp_text_turn(hub, "bbp-f25-05", "传输后端验证")
    assert len(slack_stub.posted_messages) >= 1


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f25_l2_01_dots_forged_slack_signature_401(
    hub_factory: Any,
    slack_stub: Any,
) -> None:
    """TC-F25-L2-01：S3 发送篡改 X-Slack-Signature 回调精确返回 HTTP 401 拒绝。"""
    hub = await hub_factory(
        default_bot_id="openai-dots",
        enabled_bots=("openai-dots",),
        adapter_endpoints={"openai-dots": slack_stub.base_url},
        extra_config={
            "adapters": {
                "openai-dots": {
                    "slack_api_base": slack_stub.base_url,
                    "bot_token": slack_stub.bot_token,
                    "signing_secret": slack_stub.signing_secret,
                }
            }
        },
    )
    resp = await slack_stub.send_slack_event(
        _adapter_callback_url(hub, "openai-dots", "events"),
        {"type": "url_verification", "challenge": "bad"},
        bad_signature=True,
    )
    assert resp.status_code == 401


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f25_l2_02_dots_slack_429_backoff_and_rate_limited(
    hub_factory: Any,
    slack_stub: Any,
) -> None:
    """TC-F25-L2-02：S3 持续返 429 与 Retry-After: 1 时遵循 >=1.0s 退避并映射 RATE_LIMITED。"""
    slack_stub.configure_fault(status_code=429, retry_after=1, slack_error="ratelimited")
    hub = await hub_factory(
        default_bot_id="openai-dots",
        enabled_bots=("openai-dots",),
        adapter_endpoints={"openai-dots": slack_stub.base_url},
        extra_config={
            "adapters": {
                "openai-dots": {
                    "slack_api_base": slack_stub.base_url,
                    "bot_token": slack_stub.bot_token,
                    "signing_secret": slack_stub.signing_secret,
                    "max_retries": 1,
                }
            }
        },
    )
    start = time.monotonic()
    envelopes = await _run_bbp_text_turn(hub, "bbp-f25-l2-02", "触发限流退避", collect_duration=3.5)
    elapsed = time.monotonic() - start
    assert elapsed >= 1.0
    assert "RATE_LIMITED" in json.dumps(envelopes)


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f25_l2_03_dots_unauthorized_channel_ignored(
    hub_factory: Any,
    slack_stub: Any,
) -> None:
    """TC-F25-L2-03：S3 推送非允许列表频道事件被静默丢弃并审计，不向硬件播报。"""
    hub = await hub_factory(
        default_bot_id="openai-dots",
        enabled_bots=("openai-dots",),
        adapter_endpoints={"openai-dots": slack_stub.base_url},
        extra_config={
            "adapters": {
                "openai-dots": {
                    "slack_api_base": slack_stub.base_url,
                    "bot_token": slack_stub.bot_token,
                    "signing_secret": slack_stub.signing_secret,
                    "allowed_channels": ["C_ALLOWED_ONLY"],
                }
            }
        },
    )
    tok = await _mint_token(hub, "bbp-f25-l2-03")
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f25-l2-03", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="bbp-f25-l2-03", active_bot_id="openai-dots")
        resp = await slack_stub.send_slack_event(
            _adapter_callback_url(hub, "openai-dots", "events"),
            {
                "type": "event_callback",
                "event_id": f"Ev_unauth_{uuid.uuid4().hex[:8]}",
                "event": {
                    "type": "message",
                    "channel": "C_UNAUTHORIZED_999",
                    "user": "U_ATTACKER",
                    "text": "未授权频道注入消息",
                },
            },
        )
        assert resp.status_code in (200, 403)
        items = await bbp.collect_messages(duration=0.6)
        assert "未授权频道注入消息" not in json.dumps(
            [m.envelope for m in items if m.envelope], ensure_ascii=False
        )


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f25_l2_04_dots_empty_text_blocks_event_safe(
    hub_factory: Any,
    slack_stub: Any,
) -> None:
    """TC-F25-L2-04：推送无 text 空块数组 Slack 回调安全跳过不崩溃、不下发空白播报。"""
    hub = await hub_factory(
        default_bot_id="openai-dots",
        enabled_bots=("openai-dots",),
        adapter_endpoints={"openai-dots": slack_stub.base_url},
        extra_config={
            "adapters": {
                "openai-dots": {
                    "slack_api_base": slack_stub.base_url,
                    "bot_token": slack_stub.bot_token,
                    "signing_secret": slack_stub.signing_secret,
                    "allowed_channels": ["C_DOTS_01"],
                }
            }
        },
    )
    tok = await _mint_token(hub, "bbp-f25-l2-04")
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f25-l2-04", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="bbp-f25-l2-04", active_bot_id="openai-dots")
        resp = await slack_stub.send_slack_event(
            _adapter_callback_url(hub, "openai-dots", "events"),
            {
                "type": "event_callback",
                "event_id": f"Ev_empty_{uuid.uuid4().hex[:8]}",
                "event": {
                    "type": "message",
                    "channel": "C_DOTS_01",
                    "user": "U_DOTS_APP",
                    "blocks": [],
                },
            },
        )
        assert resp.status_code == 200
        assert hub.is_running
        items = await bbp.collect_messages(duration=0.5)
        assert not any(
            m.envelope and m.envelope.get("type") in {"ui.card", "turn.delta"} for m in items
        )


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f25_l2_05_dots_invalid_auth_mapped_and_token_redacted(
    hub_factory: Any,
    slack_stub: Any,
) -> None:
    """TC-F25-L2-05：S3 返回 invalid_auth 映射 AUTH_INVALID 且日志零 xoxb- 原文泄露。"""
    slack_stub.configure_fault(status_code=200, slack_error="invalid_auth")
    secret_bot_tok = "xoxb-e2e-sentinel-secret-do-not-leak"
    hub = await hub_factory(
        default_bot_id="openai-dots",
        enabled_bots=("openai-dots",),
        adapter_endpoints={"openai-dots": slack_stub.base_url},
        extra_config={
            "adapters": {
                "openai-dots": {
                    "slack_api_base": slack_stub.base_url,
                    "bot_token": secret_bot_tok,
                    "signing_secret": slack_stub.signing_secret,
                }
            }
        },
    )
    envelopes = await _run_bbp_text_turn(hub, "bbp-f25-l2-05", "测试 invalid_auth")
    assert "AUTH_INVALID" in json.dumps(envelopes)
    assert hub.scan_logs_for_secrets([secret_bot_tok, "xoxb-e2e-sentinel"]) == []


# ==============================================================================
# F26：字节小豆适配器（第 1 层 5 条 + 第 2 层 7 条 = 12 条）
# ==============================================================================


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f26_l1_01_xiaodou_open_platform_challenge(
    hub_factory: Any,
    feishu_dingtalk_stub: Any,
) -> None:
    """TC-F26-L1-01：S4 发送开放平台合法 challenge 校验请求正确回显 challenge。"""
    hub = await hub_factory(
        default_bot_id="bytedance-xiaodou",
        enabled_bots=("bytedance-xiaodou",),
        adapter_endpoints={"bytedance-xiaodou": feishu_dingtalk_stub.base_url},
        extra_config={
            "adapters": {
                "bytedance-xiaodou": {
                    "transport_mode": "feishu",
                    "feishu": {
                        "base_url": feishu_dingtalk_stub.base_url,
                        "app_id": feishu_dingtalk_stub.app_id,
                        "app_secret": feishu_dingtalk_stub.app_secret,
                        "verification_token": feishu_dingtalk_stub.verify_token,
                        "chat_id": "oc_e2e_chat_01",
                        "allowed_hosts": ["127.0.0.1"],
                    },
                }
            }
        },
    )
    challenge = f"fs_chl_{uuid.uuid4().hex[:10]}"
    resp = await feishu_dingtalk_stub.send_platform_event(
        _adapter_callback_url(hub, "bytedance-xiaodou", "events"),
        {"type": "url_verification", "challenge": challenge},
    )
    assert resp.status_code == 200
    assert resp.json().get("challenge") == challenge


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f26_l1_02_xiaodou_outbound_via_open_channel(
    hub_factory: Any,
    feishu_dingtalk_stub: Any,
) -> None:
    """TC-F26-L1-02：硬件发起对话派活给 bytedance-xiaodou，S4 收到开放平台合规消息请求。"""
    hub = await hub_factory(
        default_bot_id="bytedance-xiaodou",
        enabled_bots=("bytedance-xiaodou",),
        adapter_endpoints={"bytedance-xiaodou": feishu_dingtalk_stub.base_url},
        extra_config={
            "adapters": {
                "bytedance-xiaodou": {
                    "transport_mode": "feishu",
                    "feishu": {
                        "base_url": feishu_dingtalk_stub.base_url,
                        "app_id": feishu_dingtalk_stub.app_id,
                        "app_secret": feishu_dingtalk_stub.app_secret,
                        "verification_token": feishu_dingtalk_stub.verify_token,
                        "chat_id": "oc_e2e_chat_01",
                        "allowed_hosts": ["127.0.0.1"],
                    },
                }
            }
        },
    )
    _ = await _run_bbp_text_turn(hub, "bbp-f26-02", "向飞书小豆发送查询")
    assert len(feishu_dingtalk_stub.sent_messages) >= 1


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f26_l1_03_xiaodou_inbound_reply_and_card_event(
    hub_factory: Any,
    feishu_dingtalk_stub: Any,
) -> None:
    """TC-F26-L1-03：S4 推送合法文本或交互卡片回调产生规范下行事件送达终端。"""
    hub = await hub_factory(
        default_bot_id="bytedance-xiaodou",
        enabled_bots=("bytedance-xiaodou",),
        adapter_endpoints={"bytedance-xiaodou": feishu_dingtalk_stub.base_url},
        extra_config={
            "adapters": {
                "bytedance-xiaodou": {
                    "transport_mode": "feishu",
                    "feishu": {
                        "base_url": feishu_dingtalk_stub.base_url,
                        "app_id": feishu_dingtalk_stub.app_id,
                        "app_secret": feishu_dingtalk_stub.app_secret,
                        "verification_token": feishu_dingtalk_stub.verify_token,
                        "chat_id": "oc_e2e_chat_01",
                        "allowed_hosts": ["127.0.0.1"],
                    },
                }
            }
        },
    )
    tok = await _mint_token(hub, "bbp-f26-03")
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f26-03", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="bbp-f26-03", active_bot_id="bytedance-xiaodou")
        resp = await feishu_dingtalk_stub.send_platform_event(
            _adapter_callback_url(hub, "bytedance-xiaodou", "events"),
            {
                "schema": "2.0",
                "header": {
                    "event_id": f"ev_fs_{uuid.uuid4().hex[:8]}",
                    "event_type": "im.message.receive_v1",
                    "token": feishu_dingtalk_stub.verify_token,
                },
                "event": {
                    "message": {
                        "message_type": "interactive",
                        "content": json.dumps(
                            {"card_id": "c-xd-01", "title": "小豆汇报", "body": "任务已处理"}
                        ),
                    }
                },
            },
        )
        assert resp.status_code == 200
        items = await bbp.collect_messages(duration=1.5)
        assert "小豆汇报" in json.dumps(
            [m.envelope for m in items if m.envelope], ensure_ascii=False
        )


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f26_l1_04_xiaodou_feishu_and_dingtalk_mode_switch(
    repo_root: Path,
    hub_factory: Any,
    feishu_dingtalk_stub: Any,
) -> None:
    """TC-F26-L1-04：验证 bridge-hybrid 清单声明以及飞书与钉钉双平台模式均可正常收发。"""
    manifest = _load_and_validate_manifest(repo_root, "bytedance-xiaodou")
    assert manifest["id"] == "bytedance-xiaodou"
    assert manifest["maturity"] == "bridge-hybrid"

    for platform in ("feishu", "dingtalk"):
        feishu_dingtalk_stub.reset()
        if platform == "feishu":
            xd_cfg: dict[str, Any] = {
                "transport_mode": "feishu",
                "feishu": {
                    "base_url": feishu_dingtalk_stub.base_url,
                    "app_id": feishu_dingtalk_stub.app_id,
                    "app_secret": feishu_dingtalk_stub.app_secret,
                    "verification_token": feishu_dingtalk_stub.verify_token,
                    "chat_id": "oc_e2e_chat_01",
                    "allowed_hosts": ["127.0.0.1"],
                },
            }
        else:
            xd_cfg = {
                "transport_mode": "dingtalk",
                "dingtalk": {
                    "base_url": feishu_dingtalk_stub.base_url,
                    "app_key": feishu_dingtalk_stub.app_id,
                    "app_secret": feishu_dingtalk_stub.app_secret,
                    "verification_token": feishu_dingtalk_stub.verify_token,
                    "open_conversation_id": "cid_e2e_conv_01",
                    "allowed_hosts": ["127.0.0.1"],
                },
            }
        hub = await hub_factory(
            sub_name=f"hub_xd_{platform}",
            default_bot_id="bytedance-xiaodou",
            enabled_bots=("bytedance-xiaodou",),
            adapter_endpoints={"bytedance-xiaodou": feishu_dingtalk_stub.base_url},
            extra_config={"adapters": {"bytedance-xiaodou": xd_cfg}},
        )
        _ = await _run_bbp_text_turn(hub, f"bbp-f26-{platform}", f"测试 {platform} 模式")
        assert len(feishu_dingtalk_stub.sent_messages) >= 1


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f26_l1_05_xiaodou_zero_private_c_end_endpoints(
    hub_factory: Any,
    feishu_dingtalk_stub: Any,
) -> None:
    """TC-F26-L1-05：全流程监测出站接口路径，仅访问开放平台接口，零封闭私有路径。"""
    hub = await hub_factory(
        default_bot_id="bytedance-xiaodou",
        enabled_bots=("bytedance-xiaodou",),
        adapter_endpoints={"bytedance-xiaodou": feishu_dingtalk_stub.base_url},
        extra_config={
            "adapters": {
                "bytedance-xiaodou": {
                    "transport_mode": "feishu",
                    "feishu": {
                        "base_url": feishu_dingtalk_stub.base_url,
                        "app_id": feishu_dingtalk_stub.app_id,
                        "app_secret": feishu_dingtalk_stub.app_secret,
                        "verification_token": feishu_dingtalk_stub.verify_token,
                        "chat_id": "oc_e2e_chat_01",
                        "allowed_hosts": ["127.0.0.1"],
                    },
                }
            }
        },
    )
    _ = await _run_bbp_text_turn(hub, "bbp-f26-05", "审计开放接口合规性")
    allowed_paths = {
        "/open-apis/auth/v3/tenant_access_token/internal",
        "/v1.0/oauth2/accessToken",
        "/open-apis/im/v1/messages",
        "/v1.0/robot/oToMessages/batchSend",
        "/robot/send",
    }
    assert feishu_dingtalk_stub.api_calls
    for call in feishu_dingtalk_stub.api_calls:
        assert call["path"] in allowed_paths


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f26_l2_01_xiaodou_bad_verify_token_rejected_401(
    hub_factory: Any,
    feishu_dingtalk_stub: Any,
) -> None:
    """TC-F26-L2-01：S4 推送伪造校验令牌回调精确返回 HTTP 401 拒绝。"""
    hub = await hub_factory(
        default_bot_id="bytedance-xiaodou",
        enabled_bots=("bytedance-xiaodou",),
        adapter_endpoints={"bytedance-xiaodou": feishu_dingtalk_stub.base_url},
        extra_config={
            "adapters": {
                "bytedance-xiaodou": {
                    "transport_mode": "feishu",
                    "feishu": {
                        "base_url": feishu_dingtalk_stub.base_url,
                        "app_id": feishu_dingtalk_stub.app_id,
                        "app_secret": feishu_dingtalk_stub.app_secret,
                        "verification_token": feishu_dingtalk_stub.verify_token,
                        "chat_id": "oc_e2e_chat_01",
                        "allowed_hosts": ["127.0.0.1"],
                    },
                }
            }
        },
    )
    resp = await feishu_dingtalk_stub.send_platform_event(
        _adapter_callback_url(hub, "bytedance-xiaodou", "events"),
        {"type": "url_verification", "challenge": "c-bad"},
        bad_token=True,
    )
    assert resp.status_code == 401


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f26_l2_02_xiaodou_duplicate_event_id_deduped(
    hub_factory: Any,
    feishu_dingtalk_stub: Any,
) -> None:
    """TC-F26-L2-02：S4 连推两次同 event_id 回调，仅首次播报，第二次幂等忽略。"""
    hub = await hub_factory(
        default_bot_id="bytedance-xiaodou",
        enabled_bots=("bytedance-xiaodou",),
        adapter_endpoints={"bytedance-xiaodou": feishu_dingtalk_stub.base_url},
        extra_config={
            "adapters": {
                "bytedance-xiaodou": {
                    "transport_mode": "feishu",
                    "feishu": {
                        "base_url": feishu_dingtalk_stub.base_url,
                        "app_id": feishu_dingtalk_stub.app_id,
                        "app_secret": feishu_dingtalk_stub.app_secret,
                        "verification_token": feishu_dingtalk_stub.verify_token,
                        "chat_id": "oc_e2e_chat_01",
                        "allowed_hosts": ["127.0.0.1"],
                    },
                }
            }
        },
    )
    tok = await _mint_token(hub, "bbp-f26-l2-02")
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f26-l2-02", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="bbp-f26-l2-02", active_bot_id="bytedance-xiaodou")
        dup_id = f"ev_dup_{uuid.uuid4().hex[:8]}"
        payload = {
            "schema": "2.0",
            "header": {
                "event_id": dup_id,
                "event_type": "im.message.receive_v1",
                "token": feishu_dingtalk_stub.verify_token,
            },
            "event": {"message": {"message_type": "text", "content": '{"text":"去重测试消息"}'}},
        }
        r1 = await feishu_dingtalk_stub.send_platform_event(
            _adapter_callback_url(hub, "bytedance-xiaodou", "events"), payload
        )
        r2 = await feishu_dingtalk_stub.send_platform_event(
            _adapter_callback_url(hub, "bytedance-xiaodou", "events"), payload
        )
        assert r1.status_code == 200
        assert r2.status_code == 200

        items = await bbp.collect_messages(duration=1.5)
        matched = [
            m.envelope
            for m in items
            if m.envelope and "去重测试消息" in json.dumps(m.envelope, ensure_ascii=False)
        ]
        assert len(matched) == 1


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f26_l2_03_xiaodou_expired_token_auto_refresh_success(
    hub_factory: Any,
    feishu_dingtalk_stub: Any,
) -> None:
    """TC-F26-L2-03：S4 首次返回令牌过期码 99991663，适配器自动刷新后重试成功送达。"""
    feishu_dingtalk_stub.configure_fault(expire_next_message_call=True)
    hub = await hub_factory(
        default_bot_id="bytedance-xiaodou",
        enabled_bots=("bytedance-xiaodou",),
        adapter_endpoints={"bytedance-xiaodou": feishu_dingtalk_stub.base_url},
        extra_config={
            "adapters": {
                "bytedance-xiaodou": {
                    "transport_mode": "feishu",
                    "feishu": {
                        "base_url": feishu_dingtalk_stub.base_url,
                        "app_id": feishu_dingtalk_stub.app_id,
                        "app_secret": feishu_dingtalk_stub.app_secret,
                        "verification_token": feishu_dingtalk_stub.verify_token,
                        "chat_id": "oc_e2e_chat_01",
                        "allowed_hosts": ["127.0.0.1"],
                    },
                }
            }
        },
    )
    _ = await _run_bbp_text_turn(hub, "bbp-f26-l2-03", "自动刷新令牌重试")
    assert feishu_dingtalk_stub.token_issue_count >= 1
    assert len(feishu_dingtalk_stub.sent_messages) >= 1


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f26_l2_04_xiaodou_corrupted_card_json_degrades_safely(
    hub_factory: Any,
    feishu_dingtalk_stub: Any,
) -> None:
    """TC-F26-L2-04：S4 推回语法损坏交互卡片结构时安全拒收畸形卡片并向终端推送文本降级提示。"""
    hub = await hub_factory(
        default_bot_id="bytedance-xiaodou",
        enabled_bots=("bytedance-xiaodou",),
        adapter_endpoints={"bytedance-xiaodou": feishu_dingtalk_stub.base_url},
        extra_config={
            "adapters": {
                "bytedance-xiaodou": {
                    "transport_mode": "feishu",
                    "feishu": {
                        "base_url": feishu_dingtalk_stub.base_url,
                        "app_id": feishu_dingtalk_stub.app_id,
                        "app_secret": feishu_dingtalk_stub.app_secret,
                        "verification_token": feishu_dingtalk_stub.verify_token,
                        "chat_id": "oc_e2e_chat_01",
                        "allowed_hosts": ["127.0.0.1"],
                    },
                }
            }
        },
    )
    tok = await _mint_token(hub, "bbp-f26-l2-04")
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f26-l2-04", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="bbp-f26-l2-04", active_bot_id="bytedance-xiaodou")
        resp = await feishu_dingtalk_stub.send_platform_event(
            _adapter_callback_url(hub, "bytedance-xiaodou", "events"),
            {
                "schema": "2.0",
                "header": {
                    "event_id": f"ev_badcard_{uuid.uuid4().hex[:8]}",
                    "event_type": "im.message.receive_v1",
                    "token": feishu_dingtalk_stub.verify_token,
                },
                "event": {"message": {"message_type": "interactive", "content": "{broken_card"}},
            },
        )
        assert resp.status_code in (200, 400)
        assert hub.is_running
        items = await bbp.collect_messages(duration=1.2)
        assert items


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f26_l2_05_xiaodou_unconfigured_credentials_isolated(
    hub_factory: Any,
    grok_stub: Any,
) -> None:
    """TC-F26-L2-05：未配置小豆凭据时仅隔离小豆错误，不影响同中枢 grok-bot。"""
    hub = await hub_factory(
        default_bot_id="bytedance-xiaodou",
        enabled_bots=("bytedance-xiaodou", "grok-bot"),
        adapter_endpoints={"grok-bot": grok_stub.webhook_url},
        extra_config={
            "adapters": {
                "bytedance-xiaodou": {
                    "transport_mode": "feishu",
                    "feishu": {"app_id": "", "app_secret": ""},
                },
                "grok-bot": {
                    "webhook_url": grok_stub.webhook_url,
                    "webhook_secret": grok_stub.primary_secret,
                },
            }
        },
    )
    envelopes = await _run_bbp_text_turn(
        hub, "bbp-f26-l2-05-a", "无凭据测试", bot_id="bytedance-xiaodou"
    )
    assert "AUTH_INVALID" in json.dumps(envelopes) or "error" in json.dumps(envelopes).lower()

    _ = await _run_bbp_text_turn(hub, "bbp-f26-l2-05-b", "同中枢 Grok 正常", bot_id="grok-bot")
    assert len(grok_stub.received_requests) >= 1


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f26_l2_06_xiaodou_token_and_refresh_both_fail_auth_error(
    hub_factory: Any,
    feishu_dingtalk_stub: Any,
) -> None:
    """TC-F26-L2-06：S4 业务接口过期且刷新接口均失败时映射 AUTH_INVALID 且零密钥泄露。"""
    feishu_dingtalk_stub.configure_fault(
        expire_next_message_call=True,
        fail_token_refresh=True,
    )
    secret_val = "sec_e2e_xiaodou_never_leak_001"
    hub = await hub_factory(
        default_bot_id="bytedance-xiaodou",
        enabled_bots=("bytedance-xiaodou",),
        adapter_endpoints={"bytedance-xiaodou": feishu_dingtalk_stub.base_url},
        extra_config={
            "adapters": {
                "bytedance-xiaodou": {
                    "transport_mode": "feishu",
                    "feishu": {
                        "base_url": feishu_dingtalk_stub.base_url,
                        "app_id": feishu_dingtalk_stub.app_id,
                        "app_secret": secret_val,
                        "verification_token": feishu_dingtalk_stub.verify_token,
                        "chat_id": "oc_e2e_chat_01",
                        "allowed_hosts": ["127.0.0.1"],
                    },
                }
            }
        },
    )
    envelopes = await _run_bbp_text_turn(hub, "bbp-f26-l2-06", "刷新同时失败测试")
    joined = json.dumps(envelopes)
    assert "AUTH_INVALID" in joined or "AUTH_EXPIRED" in joined
    assert hub.scan_logs_for_secrets([secret_val]) == []


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f26_l2_07_xiaodou_oversized_reply_safely_truncated(
    hub_factory: Any,
    feishu_dingtalk_stub: Any,
) -> None:
    """TC-F26-L2-07：S4 推回 32 KiB 超长正文时安全截断至设备预算并附截断提示推送。"""
    hub = await hub_factory(
        default_bot_id="bytedance-xiaodou",
        enabled_bots=("bytedance-xiaodou",),
        adapter_endpoints={"bytedance-xiaodou": feishu_dingtalk_stub.base_url},
        extra_config={
            "adapters": {
                "bytedance-xiaodou": {
                    "transport_mode": "feishu",
                    "feishu": {
                        "base_url": feishu_dingtalk_stub.base_url,
                        "app_id": feishu_dingtalk_stub.app_id,
                        "app_secret": feishu_dingtalk_stub.app_secret,
                        "verification_token": feishu_dingtalk_stub.verify_token,
                        "chat_id": "oc_e2e_chat_01",
                        "allowed_hosts": ["127.0.0.1"],
                    },
                }
            }
        },
    )
    tok = await _mint_token(hub, "bbp-f26-l2-07")
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f26-l2-07", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="bbp-f26-l2-07", active_bot_id="bytedance-xiaodou")
        huge_text = "字" * (11 * 1024)  # 约 33 KiB UTF-8
        resp = await feishu_dingtalk_stub.send_platform_event(
            _adapter_callback_url(hub, "bytedance-xiaodou", "events"),
            {
                "schema": "2.0",
                "header": {
                    "event_id": f"ev_big_{uuid.uuid4().hex[:8]}",
                    "event_type": "im.message.receive_v1",
                    "token": feishu_dingtalk_stub.verify_token,
                },
                "event": {
                    "message": {
                        "message_type": "text",
                        "content": json.dumps({"text": huge_text}, ensure_ascii=False),
                    }
                },
            },
        )
        assert resp.status_code == 200
        items = await bbp.collect_messages(duration=1.5)
        for m in items:
            if m.envelope and m.envelope.get("type") == "ui.card":
                assert len(m.envelope["payload"]["body"]) <= 2048


# ==============================================================================
# F27：字节扣子对照适配器（第 1 层 5 条 + 第 2 层 5 条 = 10 条）
# ==============================================================================


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f27_l1_01_coze_manifest_and_health(
    repo_root: Path,
    hub_factory: Any,
    coze_stub: Any,
) -> None:
    """TC-F27-L1-01：校验 coze manifest.json 声明 realtime_voice/async_task 且健康就绪。"""
    manifest = _load_and_validate_manifest(repo_root, "coze")
    assert manifest["id"] == "coze"
    assert manifest["maturity"] == "native"
    assert manifest["capabilities"]["realtime_voice"] is True
    assert manifest["capabilities"]["async_task"] is True

    hub = await hub_factory(
        default_bot_id="coze",
        enabled_bots=("coze",),
        adapter_endpoints={"coze": coze_stub.base_url},
        extra_config={
            "adapters": {
                "coze": {
                    "api_base": coze_stub.base_url,
                    "ws_base": coze_stub.ws_base_url,
                    "access_token": coze_stub.access_token,
                }
            }
        },
    )
    assert hub.is_running


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f27_l1_02_coze_sse_ordered_delta_streaming(
    hub_factory: Any,
    coze_stub: Any,
) -> None:
    """TC-F27-L1-02：S5 推送 created、3 个 delta 与 completed，总线按原序吐出拼接正文。"""
    coze_stub.configure_fault(
        delta_chunks=["第一片、", "第二片、", "第三片完结。"],
        include_ping_and_unknown_events=False,
    )
    hub = await hub_factory(
        default_bot_id="coze",
        enabled_bots=("coze",),
        adapter_endpoints={"coze": coze_stub.base_url},
        extra_config={
            "adapters": {
                "coze": {
                    "api_base": coze_stub.base_url,
                    "ws_base": coze_stub.ws_base_url,
                    "access_token": coze_stub.access_token,
                }
            }
        },
    )
    envelopes = await _run_bbp_text_turn(hub, "bbp-f27-02", "流式序校验", collect_duration=2.5)
    deltas = [e["payload"]["text_delta"] for e in envelopes if e.get("type") == "turn.delta"]
    joined = "".join(deltas) or json.dumps(envelopes, ensure_ascii=False)
    assert "第一片、" in joined and "第二片、" in joined and "第三片完结。" in joined


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f27_l1_03_coze_realtime_voice_full_duplex(
    hub_factory: Any,
    coze_stub: Any,
    venv_python: Path,
) -> None:
    """TC-F27-L1-03：经 BBP-Lite voice.session 与 S5 实时语音通道收发全双工音频并正常挂断。"""
    hub = await hub_factory(
        default_bot_id="coze",
        enabled_bots=("coze",),
        adapter_endpoints={"coze": coze_stub.base_url},
        extra_config={
            "adapters": {
                "coze": {
                    "api_base": coze_stub.base_url,
                    "ws_base": coze_stub.ws_base_url,
                    "access_token": coze_stub.access_token,
                }
            }
        },
    )
    tok = await _mint_token(hub, "botbod-f27-03")
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="botbod-f27-03", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="botbod-f27-03", active_bot_id="coze")
        sid = f"vs-{uuid.uuid4().hex[:8]}"
        await bbp.open_voice_session(
            sid, bot_id="coze", codec="pcm16le", sample_rate=24000, frame_ms=20
        )
        opened = await bbp.wait_for_type("voice.session", timeout=5.0)
        assert opened["payload"]["action"] == "opened"
        assert opened["payload"]["bot_id"] == "coze"
        await bbp.close_voice_session(sid)
        closed = await bbp.wait_for_type("voice.session", timeout=5.0)
        assert closed["payload"]["action"] == "closed"

    probe_code = f"""
import asyncio
from botbod_adapter_coze import CozeAdapter
from botbod_adapter_sdk.models import VoiceCodec, VoiceSessionInput

async def main():
    received = []
    class _Sink:
        async def emit(self, ev):
            received.append(ev)

    adapter = CozeAdapter({{
        "api_base": {coze_stub.base_url!r},
        "ws_base": {coze_stub.ws_base_url!r},
        "access_token": {coze_stub.access_token!r},
    }})
    sub_task = asyncio.create_task(adapter.subscribe_events(_Sink()))
    try:
        sess = VoiceSessionInput(
            session_id="vs-coze-full-duplex",
            node_id="botbod-f27-03",
            sample_rate=24000,
            channels=1,
            frame_samples=960,
            codec=VoiceCodec.PCM16LE,
        )
        handle = await adapter.open_voice_stream(sess)
        await adapter.send_voice_audio(handle.stream_id, b"\\x01\\x02" * 960)
        deadline = asyncio.get_running_loop().time() + 5.0
        while asyncio.get_running_loop().time() < deadline:
            if any(getattr(e, "event_type", "") == "tts_audio" for e in received):
                break
            await asyncio.sleep(0.05)
        assert any(getattr(e, "event_type", "") == "tts_audio" for e in received), received
        await adapter.close_voice_stream(handle.stream_id)
    finally:
        sub_task.cancel()
        await adapter.close()

asyncio.run(main())
"""
    rc, stdout, stderr = await _run_async_python_probe(venv_python, probe_code)
    assert rc == 0, f"Coze 实时语音双向流失败: stdout={stdout} stderr={stderr}"
    assert len(coze_stub.voice_frames_received) >= 1


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f27_l1_04_coze_realtime_voice_interrupt_fast_cutoff(
    hub_factory: Any,
    coze_stub: Any,
    venv_python: Path,
) -> None:
    """TC-F27-L1-04：S5 下发语音期间发送 barge_in / 打断信号立即清空旧音频并通知 S5 中断。"""
    hub = await hub_factory(
        default_bot_id="coze",
        enabled_bots=("coze",),
        adapter_endpoints={"coze": coze_stub.base_url},
        extra_config={
            "adapters": {
                "coze": {
                    "api_base": coze_stub.base_url,
                    "ws_base": coze_stub.ws_base_url,
                    "access_token": coze_stub.access_token,
                }
            }
        },
    )
    tok = await _mint_token(hub, "botbod-f27-04")
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="botbod-f27-04", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="botbod-f27-04", active_bot_id="coze")
        sid = f"vs-barge-{uuid.uuid4().hex[:6]}"
        await bbp.open_voice_session(sid, bot_id="coze", sample_rate=24000)
        opened = await bbp.wait_for_type("voice.session", timeout=5.0)
        assert opened["payload"]["action"] == "opened"
        await bbp.barge_in_voice_session(sid)
        barged = await bbp.wait_for_type("voice.session", timeout=5.0)
        assert barged["payload"].get("reason") == "barge_in_acknowledged"
        await bbp.close_voice_session(sid)
        await bbp.wait_for_type("voice.session", timeout=5.0)

    probe_code = f"""
import asyncio
from botbod_adapter_coze import CozeAdapter
from botbod_adapter_sdk.models import VoiceCodec, VoiceSessionInput

async def main():
    adapter = CozeAdapter({{
        "api_base": {coze_stub.base_url!r},
        "ws_base": {coze_stub.ws_base_url!r},
        "access_token": {coze_stub.access_token!r},
    }})
    try:
        sess = VoiceSessionInput(
            session_id="vs-coze-barge",
            node_id="botbod-f27-04",
            sample_rate=24000,
            channels=1,
            frame_samples=960,
            codec=VoiceCodec.PCM16LE,
        )
        handle = await adapter.open_voice_stream(sess)
        await adapter.send_voice_audio(handle.stream_id, b"\\x01\\x02" * 960)
        await asyncio.sleep(0.1)
        await adapter.interrupt_voice_stream(handle.stream_id, reason="user_barge_in")
        await asyncio.sleep(0.25)
        await adapter.close_voice_stream(handle.stream_id)
    finally:
        await adapter.close()

asyncio.run(main())
"""
    rc, stdout, stderr = await _run_async_python_probe(venv_python, probe_code)
    assert rc == 0, f"Coze 实时语音打断失败: stdout={stdout} stderr={stderr}"
    assert coze_stub.interrupted_count >= 1


@pytest.mark.tier1
@pytest.mark.adapters
async def test_tc_f27_l1_05_coze_sse_requires_action_tool_bridge(
    hub_factory: Any,
    coze_stub: Any,
) -> None:
    """TC-F27-L1-05：S5 吐出 requires_action 事件时桥接执行并提交输出至 submit_tool_outputs。"""
    coze_stub.configure_fault(require_action_tool_name="botbod_read_sensors")
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await hub_factory(
        default_bot_id="coze",
        enabled_bots=("coze",),
        oauth_shared_secret=tok_factory.verification_key,
        adapter_endpoints={"coze": coze_stub.base_url},
        extra_config={
            "adapters": {
                "coze": {
                    "api_base": coze_stub.base_url,
                    "ws_base": coze_stub.ws_base_url,
                    "access_token": coze_stub.access_token,
                }
            }
        },
    )
    envelopes = await _run_bbp_text_turn(
        hub, "bbp-f27-05", "读取传感器并续接回复", collect_duration=3.0
    )
    assert len(coze_stub.tool_submissions) >= 1
    assert "工具执行完毕" in json.dumps(envelopes, ensure_ascii=False)


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f27_l2_01_coze_invalid_pat_token_401_redacted(
    hub_factory: Any,
    coze_stub: Any,
) -> None:
    """TC-F27-L2-01：配置错误 PAT 令牌触发 S5 401，映射 AUTH_INVALID 且日志零密钥泄露。"""
    bad_pat = "pat_e2e_invalid_secret_do_not_leak"
    hub = await hub_factory(
        default_bot_id="coze",
        enabled_bots=("coze",),
        adapter_endpoints={"coze": coze_stub.base_url},
        extra_config={
            "adapters": {
                "coze": {
                    "api_base": coze_stub.base_url,
                    "ws_base": coze_stub.ws_base_url,
                    "access_token": bad_pat,
                }
            }
        },
    )
    envelopes = await _run_bbp_text_turn(hub, "bbp-f27-l2-01", "无效令牌测试")
    assert "AUTH_INVALID" in json.dumps(envelopes)
    assert hub.scan_logs_for_secrets([bad_pat]) == []


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f27_l2_02_coze_sse_midstream_disconnect_cleanup(
    hub_factory: Any,
    coze_stub: Any,
) -> None:
    """TC-F27-L2-02：S5 吐出两段 delta 后强制断开 TCP，不无限挂起且异常收尾清理状态。"""
    coze_stub.configure_fault(break_after_deltas=2, include_ping_and_unknown_events=False)
    hub = await hub_factory(
        default_bot_id="coze",
        enabled_bots=("coze",),
        adapter_endpoints={"coze": coze_stub.base_url},
        extra_config={
            "adapters": {
                "coze": {
                    "api_base": coze_stub.base_url,
                    "ws_base": coze_stub.ws_base_url,
                    "access_token": coze_stub.access_token,
                }
            }
        },
    )
    envelopes = await _run_bbp_text_turn(hub, "bbp-f27-l2-02", "断流容错测试", collect_duration=2.5)
    joined = json.dumps(envelopes, ensure_ascii=False)
    assert any(code in joined for code in ("UPSTREAM_UNAVAILABLE", "BRIDGE_DISCONNECTED", "error"))
    assert hub.is_running


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f27_l2_03_coze_sse_ping_and_unknown_events_skipped(
    hub_factory: Any,
    coze_stub: Any,
) -> None:
    """TC-F27-L2-03：SSE 流混入 : ping 注释与未知未来事件时优雅跳过并渲染完整正文。"""
    coze_stub.configure_fault(
        include_ping_and_unknown_events=True,
        delta_chunks=["跳过注释后", "完整渲染。"],
    )
    hub = await hub_factory(
        default_bot_id="coze",
        enabled_bots=("coze",),
        adapter_endpoints={"coze": coze_stub.base_url},
        extra_config={
            "adapters": {
                "coze": {
                    "api_base": coze_stub.base_url,
                    "ws_base": coze_stub.ws_base_url,
                    "access_token": coze_stub.access_token,
                }
            }
        },
    )
    envelopes = await _run_bbp_text_turn(hub, "bbp-f27-l2-03", "未知事件容忍")
    joined = json.dumps(envelopes, ensure_ascii=False)
    assert "跳过注释后" in joined and "完整渲染。" in joined


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f27_l2_04_coze_realtime_voice_invalid_sample_rate_rejected(
    hub_factory: Any,
    coze_stub: Any,
    venv_python: Path,
) -> None:
    """TC-F27-L2-04：向实时语音流注入不支持的 8000Hz 采样率被网关与适配器双层拒绝。"""
    hub = await hub_factory(
        default_bot_id="coze",
        enabled_bots=("coze",),
        adapter_endpoints={"coze": coze_stub.base_url},
        extra_config={
            "adapters": {
                "coze": {
                    "api_base": coze_stub.base_url,
                    "ws_base": coze_stub.ws_base_url,
                    "access_token": coze_stub.access_token,
                }
            }
        },
    )
    tok = await _mint_token(hub, "botbod-f27-l2-04")
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="botbod-f27-l2-04", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="botbod-f27-l2-04", active_bot_id="coze")
        await bbp.open_voice_session("vs-bad-sr", bot_id="coze", sample_rate=8000)
        err_msg = await bbp.recv_message(timeout=5.0)
        assert err_msg.envelope is not None
        assert (
            err_msg.envelope.get("type") == "error"
            or err_msg.envelope.get("payload", {}).get("action") == "error"
        )

    probe_code = f"""
import asyncio
from botbod_adapter_coze import CozeAdapter
from botbod_adapter_sdk.errors import AdapterError, AdapterErrorCode

async def main():
    adapter = CozeAdapter({{
        "api_base": {coze_stub.base_url!r},
        "ws_base": {coze_stub.ws_base_url!r},
        "access_token": {coze_stub.access_token!r},
    }})
    try:
        await adapter.open_voice_stream({{
            "session_id": "vs-bad-8000",
            "node_id": "botbod-f27-l2-04",
            "sample_rate": 8000,
            "channels": 1,
            "codec": "pcm16le",
        }})
        raise SystemExit("未拦截 8000Hz 非法采样率")
    except AdapterError as exc:
        assert exc.code == AdapterErrorCode.INVALID_TURN_CONTEXT, exc.code
    finally:
        await adapter.close()

asyncio.run(main())
"""
    rc, stdout, stderr = await _run_async_python_probe(venv_python, probe_code)
    assert rc == 0, f"Coze 8000Hz 拦截验证失败: stdout={stdout} stderr={stderr}"


@pytest.mark.tier2
@pytest.mark.adapters
async def test_tc_f27_l2_05_coze_concurrent_5_sse_sessions_isolated(
    hub_factory: Any,
    coze_stub: Any,
) -> None:
    """TC-F27-L2-05：5 路高并发 SSE 会话交错推流时各会话输出严格隔离、零交叉污染。"""
    coze_stub.configure_fault(
        delta_chunks=["分段一_", "分段二"],
        delta_interval_s=0.05,
        include_ping_and_unknown_events=False,
    )
    hub = await hub_factory(
        default_bot_id="coze",
        enabled_bots=("coze",),
        adapter_endpoints={"coze": coze_stub.base_url},
        extra_config={
            "adapters": {
                "coze": {
                    "api_base": coze_stub.base_url,
                    "ws_base": coze_stub.ws_base_url,
                    "access_token": coze_stub.access_token,
                    "echo_session": True,
                }
            }
        },
    )

    async def _one_session(idx: int) -> tuple[str, list[dict[str, Any]]]:
        node = f"bbp-f27-s{idx}"
        envelopes = await _run_bbp_text_turn(
            hub,
            node,
            f"并发会话-{idx}",
            turn_id=f"turn-s{idx}",
            collect_duration=2.5,
        )
        return node, envelopes

    results = await asyncio.gather(*(_one_session(i) for i in range(5)))
    for idx, (node, envelopes) in enumerate(results):
        joined = json.dumps(envelopes, ensure_ascii=False)
        for other in range(5):
            if other != idx:
                assert f"bbp-f27-s{other}" not in joined, f"会话 {node} 发生了跨流污染"
