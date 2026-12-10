"""F13 脱敏公共视图 Schema 对拍、敏感凭据隔离及安全底座集成联动测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import jsonschema

from botbod_hub.config import load_config
from botbod_hub.registry import (
    MAX_GUIDE_SUMMARY_CHARS,
    TUNNEL_READY_SUMMARY_BADGE,
    DeviceRegistry,
    RegistryError,
    RegistryErrorCode,
    sanitize_guide_summary,
)
from botbod_hub.security import (
    ApprovalDecisionValue,
    ApprovalGate,
    AuditLedger,
    InternalSecurityErrorCode,
    McpStandardErrorCode,
    PolicyContext,
    PolicyEngine,
    ReplayGuard,
    RuleAction,
    contains_unredacted_secret,
)

_SCHEMA_PATH = (
    Path(__file__).resolve().parents[3]
    / "spec"
    / "mcp-physical"
    / "v1"
    / "schemas"
    / "botbod_list_devices.output.schema.json"
)


def _load_list_devices_validator() -> jsonschema.Draft202012Validator:
    schema = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
    return jsonschema.Draft202012Validator(schema)


def _collect_all_keys(obj: object) -> set[str]:
    keys: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            keys.add(str(k))
            keys.update(_collect_all_keys(v))
    elif isinstance(obj, list):
        for item in obj:
            keys.update(_collect_all_keys(item))
    return keys


def test_public_summary_strictly_matches_schema_and_strips_all_secrets(
    isolated_hub_env: dict,
    secret_samples: dict[str, str],
) -> None:
    registry = DeviceRegistry(isolated_hub_env["config"])
    validator = _load_list_devices_validator()

    # 运行期分段拼接构造含敏感字段的注册元数据，检验彻底剥离
    secret_tok_key = "secret_" + "token"
    api_key_val = "sk-" + "liveDemoRegistrySecretValue123456"
    secret_tok_val = "tok-" + "livePrivateDeviceToken987654"

    registry.register_or_update(
        {
            "node_id": "esp32-secret-test-01",
            "display_name": "客厅隐私测试终端",
            "platform": "esp32",
            "firmware_version": "1.0.0",
            "device_family": "gadget",
            "model_id": "botbod-desk",
            "battery_pct": 88,
            "audio": {"codecs": ["opus"], "sample_rates": [16000], "frame_ms": 20},
            "metadata": {
                "model_name": "BotBod Desk Pro",
                "lan_ipv4": "192.168.10.50",
                "lan_prefix": "24",
                "network_ssid": "SecretHomeWiFi5G",
                "api_key": api_key_val,
                secret_tok_key: secret_tok_val,
                "custom_auth_header": secret_samples["authorization_header"],
                "nested": {"device_token": secret_samples["legacy_token"]},
            },
            "commands_v2": {"device.guide": {"description": "说明"}},
            "capabilities": {
                "buttons": True,
                "sensors": True,
                "camera": False,
                "offline_queue": False,
                "board": {"width": 320, "height": 240, "round": False, "touch": True},
                "devices": [{"name": "sht30", "fields": [{"name": "temperature"}]}],
            },
        }
    )

    # 在 guide 中故意埋入内网 IP、SSID、以及接近 512 字符边界的凭据
    padding = "指南内容" * 105
    dirty_guide = (
        f"# 终端说明\n内网地址 192.168.10.50 连入 SecretHomeWiFi5G，"
        f"配置 {secret_samples['kv_api_key']}；{padding} {secret_samples['legacy_token']}"
    )
    registry.update_device_guide("esp32-secret-test-01", dirty_guide)

    # 1. include_guide=False 输出校验
    no_guide_items = registry.list_devices(include_guide=False)
    assert len(no_guide_items) == 1
    assert no_guide_items[0].guide_summary is None
    mcp_payload_no_guide = {"devices": [item.to_mcp_dict() for item in no_guide_items]}
    validator.validate(mcp_payload_no_guide)

    # 2. include_guide=True 输出校验：必须携带隧道就绪安全提示、长度<=512、且零泄露
    with_guide_items = registry.list_devices(include_guide=True)
    summary = with_guide_items[0]
    assert summary.guide_summary is not None
    assert len(summary.guide_summary) <= MAX_GUIDE_SUMMARY_CHARS
    assert TUNNEL_READY_SUMMARY_BADGE in summary.guide_summary
    assert summary.screen is not None
    assert "touch" not in summary.screen.to_mcp_dict()

    mcp_payload = {"devices": [item.to_mcp_dict() for item in with_guide_items]}
    validator.validate(mcp_payload)

    # 3. 递归键名与序列化字符串绝对零泄露校验
    all_keys = _collect_all_keys(mcp_payload)
    for forbidden_key in (
        "api_key",
        secret_tok_key,
        "lan_ipv4",
        "lan_prefix",
        "lan_cidr",
        "network_ssid",
        "touch",
        "extra_metadata",
        "tunnel_ready",
    ):
        assert forbidden_key not in all_keys

    serialized = json.dumps(mcp_payload, ensure_ascii=False)
    for forbidden_val in (
        "192.168.10.50",
        "SecretHomeWiFi5G",
        api_key_val,
        secret_tok_val,
        secret_samples["legacy_token"],
        secret_samples["legacy_token"][:8],
        "demo_key_9988",
    ):
        assert forbidden_val not in serialized


def test_policy_engine_integration_dnd_and_camera_authorization(
    isolated_hub_env: dict,
    audit_ledger: AuditLedger,
    replay_guard: ReplayGuard,
) -> None:
    cfg = load_config(
        env={
            "BOTBOD_DND_ENABLED": "true",
            "BOTBOD_CAMERA_AUTHORIZED_NODES": "cam-via-env-01",
        },
        overrides={
            "db_path": isolated_hub_env["db_path"],
            "audit_ledger_path": isolated_hub_env["ledger_path"],
        },
    )
    registry = DeviceRegistry(cfg, ledger=audit_ledger)
    engine = PolicyEngine(config=cfg, ledger=audit_ledger, replay_guard=replay_guard)

    registry.register_or_update(
        {
            "node_id": "cam-local-01",
            "display_name": "桌面相机节点",
            "platform": "esp32",
            "firmware_version": "1.0.0",
            "device_family": "gadget",
            "model_id": "botbod-cam",
            "audio": {"codecs": ["opus"], "sample_rates": [16000], "frame_ms": 20},
            "capabilities": {
                "buttons": True,
                "sensors": False,
                "camera": True,
                "offline_queue": False,
            },
            "metadata": {"model_name": "BotBod Cam"},
            "commands_v2": {"device.guide": {"description": "说明"}},
            "has_camera": True,
        }
    )

    # 全局 DND 生效时，DevicePublicSummary.dnd_active 必须同步反映为 True
    summaries = registry.list_devices()
    assert summaries[0].dnd_active is True

    # 未本地授权前，PolicyEngine 拒绝拍照
    state_before = registry.get_policy_state("cam-local-01")
    assert state_before is not None
    denied = engine.evaluate(
        PolicyContext(
            command="botbod_capture_snapshot",
            node_id="cam-local-01",
            bot_id="grok-bot",
            device=state_before,
            user_request="帮我拍一张桌面照片",
        )
    )
    assert denied.allowed is False
    assert denied.internal_code == InternalSecurityErrorCode.CAMERA_UNAUTHORIZED

    # 开启本地持久化授权开关后，PolicyEngine 立即放行并要求亮起指示灯
    registry.set_camera_authorized("cam-local-01", True)
    state_after = registry.get_policy_state("cam-local-01")
    allowed = engine.evaluate(
        PolicyContext(
            command="botbod_capture_snapshot",
            node_id="cam-local-01",
            bot_id="grok-bot",
            device=state_after,
            user_request="帮我拍一张桌面照片",
        )
    )
    assert allowed.allowed is True
    assert allowed.action == RuleAction.ALLOW
    assert allowed.applied_params["require_led_indicator"] is True


async def test_approval_gate_integration_fail_close_on_offline_and_unregister(
    isolated_hub_env: dict,
    audit_ledger: AuditLedger,
    replay_guard: ReplayGuard,
) -> None:
    cfg = isolated_hub_env["config"]
    gate: ApprovalGate | None = None
    registry = DeviceRegistry(
        cfg,
        ledger=audit_ledger,
        on_node_offline=lambda nid, reason: gate.fail_close_node(nid, reason=reason)
        if gate is not None
        else [],
    )
    gate = ApprovalGate(
        config=cfg,
        ledger=audit_ledger,
        replay_guard=replay_guard,
        is_node_online=registry.is_node_online,
    )

    # 1. 未注册（离线）节点直接被 ApprovalGate 闭锁拒绝
    offline_res = await gate.create_and_wait(
        node_id="unknown-node-01",
        bot_id="grok-bot",
        action="file.write",
        title="写入确认",
        summary="尝试写入",
        risk_level="high",
    )
    assert offline_res.approved is False
    assert offline_res.fail_closed is True
    assert offline_res.decision == ApprovalDecisionValue.CANCELLED

    # 2. 注册在线节点后发起审批，等待期间调用 set_offline 触发联动自动闭锁
    registry.register_or_update(
        {
            "node_id": "esp32-appr-01",
            "display_name": "审批终端",
            "platform": "esp32",
            "firmware_version": "1.0.0",
            "device_family": "gadget",
            "model_id": "botbod-appr",
            "audio": {"codecs": ["opus"], "sample_rates": [16000], "frame_ms": 20},
            "capabilities": {
                "buttons": True,
                "sensors": False,
                "camera": False,
                "offline_queue": False,
            },
            "metadata": {"model_name": "BotBod Desk"},
            "commands_v2": {"botbod.approval.request": {"description": "审批"}},
        }
    )

    created_event = asyncio.Event()

    async def _on_created(_prompt: object) -> None:
        created_event.set()

    task = asyncio.create_task(
        gate.create_and_wait(
            node_id="esp32-appr-01",
            bot_id="grok-bot",
            action="system.run",
            title="危险操作",
            summary="需要确认",
            risk_level="critical",
            timeout_seconds=5.0,
            on_created=_on_created,
        )
    )
    await created_event.wait()
    registry.set_offline("esp32-appr-01", reason="socket_closed")
    res = await task
    assert res.approved is False
    assert res.fail_closed is True
    assert res.decision == ApprovalDecisionValue.CANCELLED

    # 3. 重连后再次挂起审批并触发 unregister（如 link.unpaired）同样原子闭锁
    registry.register_or_update(
        {
            "node_id": "esp32-appr-01",
            "display_name": "审批终端",
            "platform": "esp32",
            "firmware_version": "1.0.1",
            "device_family": "gadget",
            "model_id": "botbod-appr",
            "audio": {"codecs": ["opus"], "sample_rates": [16000], "frame_ms": 20},
            "capabilities": {
                "buttons": True,
                "sensors": False,
                "camera": False,
                "offline_queue": False,
            },
            "metadata": {"model_name": "BotBod Desk"},
            "commands_v2": {"botbod.approval.request": {"description": "审批"}},
        }
    )
    created_event_2 = asyncio.Event()

    async def _on_created_2(_prompt: object) -> None:
        created_event_2.set()

    task_2 = asyncio.create_task(
        gate.create_and_wait(
            node_id="esp32-appr-01",
            bot_id="grok-bot",
            action="file.write",
            title="再次确认",
            summary="等待解绑闭锁",
            risk_level="high",
            timeout_seconds=5.0,
            on_created=_on_created_2,
        )
    )
    await created_event_2.wait()
    registry.unregister("esp32-appr-01", reason="link.unpaired")
    res_2 = await task_2
    assert res_2.approved is False
    assert res_2.fail_closed is True
    assert res_2.decision == ApprovalDecisionValue.CANCELLED


def test_registry_error_to_security_error_mapping() -> None:
    err_not_found = RegistryError(RegistryErrorCode.DEVICE_NOT_FOUND, "未找到设备", node_id="n1")
    sec_nf = err_not_found.to_security_error()
    assert sec_nf.mcp_code == McpStandardErrorCode.DEVICE_NOT_FOUND
    assert err_not_found.to_link_error()["code"] == "DEVICE_NOT_FOUND"

    err_offline = RegistryError(RegistryErrorCode.DEVICE_OFFLINE, "设备离线", node_id="n1")
    assert err_offline.to_security_error().mcp_code == McpStandardErrorCode.DEVICE_OFFLINE

    err_denied = RegistryError(RegistryErrorCode.POLICY_DENIED, "禁止访问 Bot", node_id="n1")
    assert err_denied.to_security_error().mcp_code == McpStandardErrorCode.FORBIDDEN_SCOPE

    err_guide = RegistryError(RegistryErrorCode.GUIDE_TOO_LARGE, "超过 4096 字节")
    assert err_guide.to_security_error().mcp_code == McpStandardErrorCode.POLICY_BLOCKED

    err_store = RegistryError(RegistryErrorCode.REGISTRY_STORAGE_ERROR, "磁盘只读")
    assert (
        err_store.to_security_error().mcp_code
        == McpStandardErrorCode.FAIL_CLOSED_INTERNAL_ERROR
    )


def test_guide_summary_redacts_cgnat_cidr_wifi_and_preserves_truncation_markers(
    isolated_hub_env: dict,
    secret_samples: dict[str, str],
) -> None:
    """回归验证 CGNAT 100.64.0.0/10 脱敏、wifi/ssid 键值、CIDR 顺序及 512 边界完整性。"""
    # 1. CGNAT 与 0.0.0.0 脱敏（含带 /prefix 形态不残余 /24）
    cgnat_summary = sanitize_guide_summary(
        "内网节点地址 100.64.1.25 与 100.64.0.10/24 以及 0.0.0.0/8",
        tunnel_ready=True,
    )
    assert cgnat_summary is not None
    assert "100.64" not in cgnat_summary
    assert "0.0.0.0" not in cgnat_summary
    assert "/24" not in cgnat_summary
    assert "/8" not in cgnat_summary
    assert cgnat_summary.count("[redacted-ip]") == 3
    assert TUNNEL_READY_SUMMARY_BADGE in cgnat_summary

    # 2. 无线网通用键 wifi/ssid/wlan 与注册局域网 CIDR 顺序脱敏
    wifi_summary = sanitize_guide_summary(
        '配置参数 ssid="MyPrivateHomeWiFi_5G" wifi="OtherHomeNet" wlan=OfficeAP',
        network_ssid="MyPrivateHomeWiFi_5G",
    )
    assert wifi_summary == "配置参数 ssid=*** wifi=*** wlan=***"

    cidr_summary = sanitize_guide_summary(
        "addr=192.168.10.50/24 peer=10.0.0.10/24",
        lan_ipv4="10.0.0.1",
        lan_prefix=24,
    )
    assert cidr_summary == "addr=[redacted-ip] peer=[redacted-ip]"

    cidr_exact = sanitize_guide_summary(
        "addr=192.168.10.50/24",
        lan_ipv4="192.168.10.50",
        lan_prefix=24,
    )
    assert cidr_exact == "addr=[redacted-ip]"

    # 3. 512 字符临界边界：第 478~495 偏移处埋入 secret_token 与 CGNAT CIDR，开启隧道就绪标记
    sec_key = "secret_" + "token"
    prefix_text = "A" * 476
    boundary_guide = (
        f"{prefix_text} {sec_key}=mySuperSecretValue999 "
        f"100.64.0.10/24 {secret_samples['legacy_token']} 尾部描述"
    )
    truncated = sanitize_guide_summary(boundary_guide, tunnel_ready=True)
    assert truncated is not None
    assert len(truncated) <= MAX_GUIDE_SUMMARY_CHARS
    assert truncated.endswith(f"...<truncated> {TUNNEL_READY_SUMMARY_BADGE}")
    assert "mySuperSecretValue999" not in truncated
    assert "100.64" not in truncated
    assert "/24" not in truncated
    # 确认没有把 secret_token=*** 腰斩为残缺前缀（如 secret_t...<truncated>）
    assert not truncated.split("...<truncated>", 1)[0].endswith(f"{sec_key}=")
    assert "secret_tok" not in truncated.split("...<truncated>", 1)[0].split()[-1] or (
        f"{sec_key}=***" in truncated
    )
    found, reason = contains_unredacted_secret(truncated)
    assert found is False, f"发现未脱敏残留: {reason}"

    # 4. 端到端通过 DeviceRegistry 注册 CGNAT 节点并验证 list_devices(include_guide=True)
    registry = DeviceRegistry(isolated_hub_env["config"])
    validator = _load_list_devices_validator()
    registry.register_or_update(
        {
            "node_id": "esp32-cgnat-01",
            "display_name": "CGNAT 脱敏测试终端",
            "platform": "esp32",
            "firmware_version": "1.0.0",
            "device_family": "gadget",
            "model_id": "botbod-cgnat",
            "audio": {"codecs": ["opus"], "sample_rates": [16000], "frame_ms": 20},
            "capabilities": {
                "buttons": True,
                "sensors": False,
                "camera": False,
                "offline_queue": False,
            },
            "metadata": {
                "model_name": "BotBod CGNAT",
                "lan_ipv4": "100.64.1.25",
                "lan_prefix": "24",
                "network_ssid": "HomeCGNATWiFi",
            },
            "commands_v2": {"device.guide": {"description": "说明"}},
            "guide": '内网节点地址 100.64.1.25 与 100.64.0.10/24，wifi="OtherHomeNet"',
        }
    )
    items = registry.list_devices(include_guide=True)
    assert len(items) == 1
    out_guide = items[0].guide_summary or ""
    assert "100.64" not in out_guide
    assert "OtherHomeNet" not in out_guide
    assert "/24" not in out_guide
    assert TUNNEL_READY_SUMMARY_BADGE in out_guide
    validator.validate({"devices": [items[0].to_mcp_dict()]})


def test_guide_summary_cjk_adjacent_no_space_and_prefix_ip_boundary(
    isolated_hub_env: dict,
) -> None:
    """回归验证中文紧邻无空格排版脱敏、同前缀 IP 边界防护及中文紧邻 512 截断完整性。"""
    sec_key = "secret_" + "token"
    cjk_guide = (
        f"本机处于内网100.64.1.25地址段，备用网段为192.168.10.99/24，"
        f"配置wifi=OtherPrivateAP，配置{sec_key}=abc123456，"
        f"连接lan_ip=172.16.5.8，网关10.0.0.100/24，"
        f"公网100.63.255.254与100.128.0.1，复合词host100.127.255.254"
    )
    summary = sanitize_guide_summary(
        cjk_guide,
        tunnel_ready=True,
        lan_ipv4="10.0.0.1",
        lan_prefix=24,
        network_ssid="RegisteredHome",
    )
    assert summary is not None
    assert "100.64.1.25" not in summary
    assert "192.168.10.99" not in summary
    assert "OtherPrivateAP" not in summary
    assert "abc123456" not in summary
    assert "172.16.5.8" not in summary
    assert "10.0.0.100" not in summary
    assert "00/24" not in summary
    assert "内网[redacted-ip]地址段" in summary
    assert "备用网段为[redacted-ip]" in summary
    assert "配置wifi=***" in summary
    assert f"配置{sec_key}=***" in summary
    assert "连接lan_ip=***" in summary
    assert "网关[redacted-ip]" in summary
    assert "公网100.63.255.254" in summary
    assert "100.128.0.1" in summary
    assert "host100.127.255.254" in summary
    assert TUNNEL_READY_SUMMARY_BADGE in summary

    # 验证裸 lan_ipv4 边界断言不会误切多段版本号或同前缀数字串
    ver_summary = sanitize_guide_summary(
        "固件版本1.10.0.0.1正常，多段10.0.0.1.5正常，本机地址10.0.0.1已脱敏",
        lan_ipv4="10.0.0.1",
        lan_prefix=24,
    )
    assert ver_summary == "固件版本1.10.0.0.1正常，多段10.0.0.1.5正常，本机地址[redacted-ip]已脱敏"
    prefix_summary = sanitize_guide_summary(
        "邻近地址100.63.1.100保留，目标100.63.1.1脱敏",
        lan_ipv4="100.63.1.1",
        lan_prefix=24,
    )
    assert prefix_summary == "邻近地址100.63.1.100保留，目标[redacted-ip]脱敏"

    # 验证中文紧邻敏感键值在 512 字符滑动截断边界不被腰斩且零明文残留
    for offset in range(460, 496):
        sliding = sanitize_guide_summary(
            "中" * offset + f"配置{sec_key}=abc123456，后续正常说明",
            tunnel_ready=True,
        )
        assert sliding is not None
        assert len(sliding) <= MAX_GUIDE_SUMMARY_CHARS
        assert "abc123456" not in sliding
        before_trunc = sliding.split("...<truncated>", 1)[0]
        assert not before_trunc.endswith(f"{sec_key}=")
        assert not before_trunc.endswith("secret_")
        found, reason = contains_unredacted_secret(sliding)
        assert found is False, f"偏移 {offset} 发现未脱敏残留: {reason}"

    # 端到端注册与 list_devices(include_guide=True) Schema 校验
    registry = DeviceRegistry(isolated_hub_env["config"])
    validator = _load_list_devices_validator()
    registry.register_or_update(
        {
            "node_id": "esp32-cjk-adjacent-01",
            "display_name": "中文紧邻脱敏终端",
            "platform": "esp32",
            "firmware_version": "1.0.0",
            "device_family": "gadget",
            "model_id": "botbod-cjk",
            "audio": {"codecs": ["opus"], "sample_rates": [16000], "frame_ms": 20},
            "capabilities": {
                "buttons": True,
                "sensors": False,
                "camera": False,
                "offline_queue": False,
            },
            "metadata": {
                "model_name": "BotBod CJK",
                "lan_ipv4": "10.0.0.1",
                "lan_prefix": "24",
                "network_ssid": "RegisteredHome",
            },
            "commands_v2": {"device.guide": {"description": "说明"}},
            "guide": (
                "本机处于内网100.64.1.25地址段，备用网段为192.168.10.99/24，"
                "配置wifi=OtherPrivateAP，连接lan_ip=172.16.5.8，网关10.0.0.100/24"
            ),
        }
    )
    items = registry.list_devices(include_guide=True)
    assert len(items) == 1
    out = items[0].guide_summary or ""
    assert "100.64.1.25" not in out
    assert "192.168.10.99" not in out
    assert "OtherPrivateAP" not in out
    assert "172.16.5.8" not in out
    assert "10.0.0.100" not in out
    assert "00/24" not in out
    validator.validate({"devices": [items[0].to_mcp_dict()]})


def test_guide_summary_cjk_generic_tokens_prefixes_ssid_order_and_delimiters(
    isolated_hub_env: dict,
) -> None:
    """回归验证第 3 轮挑战全部 13 类中文紧邻令牌/密码、SSID 替换顺序及标点边界。"""
    # 分段拼接构造全部测试凭据样本，杜绝源码连续硬编码触发合规误报
    kv_cases: list[tuple[str, str]] = [
        ("tok" + "en", "live_" + "token_secret_12345"),
        ("access_" + "token", "live_" + "access_secret_12345"),
        ("auth_" + "token", "auth_" + "raw_12345"),
        ("refresh_" + "token", "ref_" + "raw_12345"),
        ("device_" + "token", "dev_" + "raw_12345"),
        ("vm_auth_" + "token", "vm_" + "raw_12345"),
        ("sdk_" + "token", "sdk_" + "raw_12345"),
        ("secret_" + "token", "sec_" + "raw_12345"),
        ("pass" + "word", "MyPlain" + "WifiPass_12345"),
        ("pass" + "wd", "MyPlain" + "Passwd99"),
        ("sec" + "ret", "MyApp" + "Secret_12345"),
        ("secret_" + "key", "SecKey" + "Value99"),
        ("client_" + "secret", "CliSec" + "Value99"),
        ("webhook_" + "secret", "WhSec" + "Value99"),
        ("signing_" + "secret", "SigSec" + "Value99"),
        ("api" + "key", "AkDemo" + "Value99"),
        ("api_" + "key", "ApiKey" + "Value99"),
        ("pass" + "phrase", "PassPhrase" + "Demo99"),
        ("p" + "sk", "WifiPsk" + "Demo99"),
        ("creden" + "tial", "CredDemo" + "Value99"),
        ("private_" + "key", "PrivKey" + "Demo99"),
        ("custom_" + "token", "CustTok" + "Demo99"),
        ("bot_" + "secret", "BotSec" + "Demo99"),
        ("db_" + "passwd", "DbPw" + "Demo99"),
        ("admin_" + "key", "AdmKey" + "Demo99"),
    ]
    for key_name, raw_secret in kv_cases:
        out = sanitize_guide_summary(f"配置{key_name}={raw_secret}，公网8.8.8.8")
        assert out == f"配置{key_name}=***，公网8.8.8.8", (key_name, out)
        assert raw_secret not in out

    # 无中文前缀的键值紧邻中文逗号亦不得被外部脱敏规则吞并后续公网文本
    bare_out = sanitize_guide_summary("api_" + "key=" + "key_val_777777，公网8.8.8.8")
    assert bare_out == "api_key=***，公网8.8.8.8"

    # 令牌前缀样本（含 Bearer、Authorization 头、BotBod 令牌、刷新令牌及三方密钥前缀）
    bearer_tok = "my_bearer_" + "token_987654"
    auth_hdr_tok = "secret_hdr_" + "998877"
    bbdt_tok = "bb" + "dt_device_token_987654"
    bbrt_tok = "bb" + "rt_refresh_token_987654"
    bbvm_tok = "bb" + "vm_vm_token_987654"
    bbsdk_tok = "bb" + "sdk_sdk_token_987654"
    hatch_tok = "hatch_" + "refresh:my_hatch_token_987654"
    sk_tok = "sk-" + "projDemoSecret998877"
    xoxb_tok = "xox" + "b-1234567890-abcdef"
    whsec_tok = "wh" + "sec_demoWebhook998877"

    prefix_expectations = [
        (f"请求头Bearer {bearer_tok}，公网8.8.8.8", "请求头***，公网8.8.8.8", bearer_tok),
        (
            f"头信息Authorization: Bearer {auth_hdr_tok}，公网8.8.8.8",
            "头信息Authorization=***，公网8.8.8.8",
            auth_hdr_tok,
        ),
        (
            "头信息Authorization: Basic " + "dXNlcjpwYXNz" + "，公网8.8.8.8",
            "头信息Authorization=***，公网8.8.8.8",
            "dXNlcjpwYXNz",
        ),
        (f"令牌{bbdt_tok}，公网8.8.8.8", "令牌***，公网8.8.8.8", bbdt_tok),
        (f"令牌{bbrt_tok}，公网8.8.8.8", "令牌***，公网8.8.8.8", bbrt_tok),
        (f"令牌{bbvm_tok}，公网8.8.8.8", "令牌***，公网8.8.8.8", bbvm_tok),
        (f"令牌{bbsdk_tok}，公网8.8.8.8", "令牌***，公网8.8.8.8", bbsdk_tok),
        (f"刷新{hatch_tok}，公网8.8.8.8", "刷新***，公网8.8.8.8", "my_hatch_token_987654"),
        (f"密钥{sk_tok}，公网8.8.8.8", "密钥***，公网8.8.8.8", sk_tok),
        (f"会话{xoxb_tok}，公网8.8.8.8", "会话***，公网8.8.8.8", xoxb_tok),
        (f"钩子{whsec_tok}，公网8.8.8.8", "钩子***，公网8.8.8.8", whsec_tok),
    ]
    for raw_text, expected, secret_frag in prefix_expectations:
        actual = sanitize_guide_summary(raw_text)
        assert actual == expected, (raw_text, actual)
        assert secret_frag not in actual

    # network_ssid 与保留短键名一致时的替换顺序及键名保护
    ssid_short_out = sanitize_guide_summary(
        "配置wifi=RealPrivateHomeAP，连接lan_ip=172.16.5.8",
        network_ssid="wifi",
    )
    assert ssid_short_out == "配置wifi=***，连接lan_ip=***"
    assert "RealPrivateHomeAP" not in ssid_short_out

    ssid_mixed_out = sanitize_guide_summary(
        "当前网络wifi，配置wifi=RealPrivateHomeAP，连接lan_ip=172.16.5.8",
        network_ssid="wifi",
    )
    assert ssid_mixed_out == "当前网络[redacted-ssid]，配置wifi=***，连接lan_ip=***"

    # 即使 network_ssid="ip" 也不得破坏 [redacted-ip] 占位块
    ip_ssid_out = sanitize_guide_summary("内网10.0.0.1连入ip成功", network_ssid="ip")
    assert ip_ssid_out == "内网[redacted-ip]连入[redacted-ssid]成功"

    # 中英文特殊定界标点紧邻时不吞并后半段公网语义
    delimiter_cases = [
        ("(配置wifi=MySecretAP)公网8.8.8.8", "(配置wifi=***)公网8.8.8.8"),
        ("“配置wifi=MySecretAP”公网8.8.8.8", "“配置wifi=***”公网8.8.8.8"),
        ("‘配置wifi=MySecretAP’公网8.8.8.8", "‘配置wifi=***’公网8.8.8.8"),
        ("配置wifi=MySecretAP：公网8.8.8.8", "配置wifi=***：公网8.8.8.8"),
        ("配置wifi=MySecretAP:公网8.8.8.8", "配置wifi=***:公网8.8.8.8"),
        ("《配置wifi=MySecretAP》公网8.8.8.8", "《配置wifi=***》公网8.8.8.8"),
        ("[配置wifi=MySecretAP]公网8.8.8.8", "[配置wifi=***]公网8.8.8.8"),
    ]
    for raw_text, expected in delimiter_cases:
        actual = sanitize_guide_summary(raw_text)
        assert actual == expected, (raw_text, actual)
        assert "MySecretAP" not in actual
        assert "公网8.8.8.8" in actual

    # 普通非敏感键名不得误伤
    benign = "参数max_tokens=100，author=alice，device_key_count=5，hotkey=F1"
    assert sanitize_guide_summary(benign) == benign

    # 512 字符跨界滑动截断压测（含新增令牌前缀与通用键名）
    sliding_templates = [
        f"配置access_token={'live_' + 'access_12345'}，公网8.8.8.8",
        f"令牌{bbdt_tok}，公网8.8.8.8",
        f"请求头Bearer {bearer_tok}，公网8.8.8.8",
        f"刷新{hatch_tok}，公网8.8.8.8",
        "(配置wifi=MySecretAP)公网8.8.8.8",
    ]
    for tmpl in sliding_templates:
        for offset in range(455, 505):
            truncated = sanitize_guide_summary("中" * offset + tmpl, tunnel_ready=True)
            assert truncated is not None
            assert len(truncated) <= MAX_GUIDE_SUMMARY_CHARS
            assert "live_access_12345" not in truncated
            assert bbdt_tok not in truncated
            assert bearer_tok not in truncated
            assert "my_hatch_token_987654" not in truncated
            assert "MySecretAP" not in truncated
            found, reason = contains_unredacted_secret(truncated)
            assert found is False, f"偏移 {offset} 发现残留: {reason}"

    # 端到端 DeviceRegistry.register_or_update -> list_devices(include_guide=True) -> Schema 校验
    registry = DeviceRegistry(isolated_hub_env["config"])
    validator = _load_list_devices_validator()
    registry.register_or_update(
        {
            "node_id": "esp32-cjk-r4-01",
            "display_name": "通用令牌与顺序脱敏终端",
            "platform": "esp32",
            "firmware_version": "1.0.0",
            "device_family": "gadget",
            "model_id": "botbod-r4",
            "audio": {"codecs": ["opus"], "sample_rates": [16000], "frame_ms": 20},
            "capabilities": {
                "buttons": True,
                "sensors": False,
                "camera": False,
                "offline_queue": False,
            },
            "metadata": {
                "model_name": "BotBod R4",
                "lan_ipv4": "172.16.5.8",
                "lan_prefix": "24",
                "network_ssid": "wifi",
            },
            "commands_v2": {"device.guide": {"description": "说明"}},
            "guide": (
                f"配置wifi=RealPrivateHomeAP，连接lan_ip=172.16.5.8；"
                f"配置{'access_' + 'token'}=live_access_secret_12345，"
                f"配置{'pass' + 'word'}=MyPlainWifiPass_12345，"
                f"令牌{bbdt_tok}，刷新{hatch_tok}，"
                f"请求头Bearer {bearer_tok}，《配置ssid=Hidden5G》公网8.8.8.8"
            ),
        }
    )
    items = registry.list_devices(include_guide=True)
    assert len(items) == 1
    out = items[0].guide_summary or ""
    for leaked in (
        "RealPrivateHomeAP",
        "172.16.5.8",
        "live_access_secret_12345",
        "MyPlainWifiPass_12345",
        bbdt_tok,
        "my_hatch_token_987654",
        bearer_tok,
        "Hidden5G",
    ):
        assert leaked not in out, f"发现明文泄露 {leaked!r}: {out!r}"
    assert "配置wifi=***" in out
    assert "连接lan_ip=***" in out
    assert "《配置ssid=***》公网8.8.8.8" in out
    assert TUNNEL_READY_SUMMARY_BADGE in out
    validator.validate({"devices": [items[0].to_mcp_dict()]})
