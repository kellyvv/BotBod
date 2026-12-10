"""F10 安全策略引擎与一次性交互令牌防重放单元测试。"""

from __future__ import annotations

import logging
import uuid

import pytest

from botbod_hub.config import load_config
from botbod_hub.security import (
    AuditLedger,
    DevicePolicyState,
    InternalSecurityErrorCode,
    McpStandardErrorCode,
    PolicyContext,
    PolicyEngine,
    ReplayGuard,
    RuleAction,
    ScopeStatus,
    SecurityPolicyError,
)


def test_speak_allowed_volume_clamped_and_scope_not_evaluated(
    policy_engine: PolicyEngine,
    default_device: DevicePolicyState,
) -> None:
    ctx = PolicyContext(
        command="botbod_speak",
        node_id=default_device.node_id,
        bot_id="grok-bot",
        params={"text": "你好", "urgency": "normal", "volume_pct": 100},
        device=default_device,
        user_request=None,
    )
    decision = policy_engine.evaluate(ctx)
    assert decision.allowed is True
    assert decision.action == RuleAction.ALLOW
    assert decision.layer2 == ScopeStatus.NOT_EVALUATED
    assert decision.applied_params["applied_volume_pct"] == 85
    assert decision.audit_entry_hash is not None
    assert len(decision.audit_entry_hash) == 64


def test_remote_mic_activation_strictly_forbidden(
    policy_engine: PolicyEngine,
    default_device: DevicePolicyState,
) -> None:
    for cmd in ("mic.open", "audio.capture_remote", "system.open_mic"):
        dec = policy_engine.evaluate(
            PolicyContext(
                command=cmd,
                node_id=default_device.node_id,
                bot_id="grok-bot",
                device=default_device,
                user_request="帮我听一下房间声音",
            )
        )
        assert dec.allowed is False
        assert dec.internal_code == InternalSecurityErrorCode.MIC_REMOTE_ACTIVATION_FORBIDDEN
        assert dec.mcp_code == McpStandardErrorCode.MIC_REMOTE_ACTIVATION_FORBIDDEN

    nested_sneak = policy_engine.evaluate(
        PolicyContext(
            command="botbod_speak",
            node_id=default_device.node_id,
            bot_id="grok-bot",
            params={"text": "播报", "extra": {"open_mic": True}},
            device=default_device,
            user_request="播报一下",
        )
    )
    assert nested_sneak.allowed is False
    assert (
        nested_sneak.internal_code == InternalSecurityErrorCode.MIC_REMOTE_ACTIVATION_FORBIDDEN
    )


def test_dnd_blocks_normal_but_exempts_critical(
    audit_ledger: AuditLedger,
    default_device: DevicePolicyState,
) -> None:
    dnd_cfg = load_config(env={"BOTBOD_DND_ENABLED": "true"})
    engine = PolicyEngine(config=dnd_cfg, ledger=audit_ledger)

    normal_dec = engine.evaluate(
        PolicyContext(
            command="botbod_speak",
            node_id=default_device.node_id,
            bot_id="grok-bot",
            params={"text": "普通提醒", "urgency": "normal"},
            device=default_device,
            user_request="提醒我",
        )
    )
    assert normal_dec.allowed is False
    assert normal_dec.internal_code == InternalSecurityErrorCode.DND_ACTIVE
    assert normal_dec.mcp_code == McpStandardErrorCode.DND_ACTIVE

    critical_dec = engine.evaluate(
        PolicyContext(
            command="botbod_speak",
            node_id=default_device.node_id,
            bot_id="grok-bot",
            params={"text": "紧急告警", "urgency": "critical"},
            device=default_device,
            user_request="紧急告警",
        )
    )
    assert critical_dec.allowed is True
    assert critical_dec.action == RuleAction.ALLOW


def test_camera_authorization_and_led_enforcement(
    audit_ledger: AuditLedger,
    default_device: DevicePolicyState,
) -> None:
    cfg = load_config(env={})
    engine = PolicyEngine(config=cfg, ledger=audit_ledger)

    # 未授权相机
    denied = engine.evaluate(
        PolicyContext(
            command="botbod_capture_snapshot",
            node_id=default_device.node_id,
            bot_id="grok-bot",
            device=default_device,
            user_request="拍张照片",
        )
    )
    assert denied.allowed is False
    assert denied.internal_code == InternalSecurityErrorCode.CAMERA_UNAUTHORIZED
    assert denied.mcp_code == McpStandardErrorCode.CAMERA_DISABLED

    # 配置级授权并验证强制点亮 LED
    cam_cfg = load_config(env={"BOTBOD_CAMERA_AUTHORIZED_NODES": "esp32-desk-01"})
    cam_engine = PolicyEngine(config=cam_cfg, ledger=audit_ledger)
    allowed = cam_engine.evaluate(
        PolicyContext(
            command="botbod_capture_snapshot",
            node_id=default_device.node_id,
            bot_id="grok-bot",
            device=default_device,
            user_request="拍张照片",
        )
    )
    assert allowed.allowed is True
    assert allowed.applied_params["require_led_indicator"] is True


def test_sensor_allowlist_and_bot_scope_isolation(
    policy_engine: PolicyEngine,
    default_device: DevicePolicyState,
) -> None:
    ok_sensor = policy_engine.evaluate(
        PolicyContext(
            command="botbod_read_sensors",
            node_id=default_device.node_id,
            bot_id="grok-bot",
            params={"sensor_names": ["temperature"]},
            device=default_device,
        )
    )
    assert ok_sensor.allowed is True

    bad_sensor = policy_engine.evaluate(
        PolicyContext(
            command="botbod_read_sensors",
            node_id=default_device.node_id,
            bot_id="grok-bot",
            params={"sensor_names": ["gps_hidden"]},
            device=default_device,
        )
    )
    assert bad_sensor.allowed is False
    assert bad_sensor.internal_code == InternalSecurityErrorCode.SENSOR_UNSUPPORTED

    wrong_bot = policy_engine.evaluate(
        PolicyContext(
            command="botbod_read_sensors",
            node_id=default_device.node_id,
            bot_id="unauthorized-bot",
            params={"sensor_names": ["temperature"]},
            device=default_device,
        )
    )
    assert wrong_bot.allowed is False
    assert wrong_bot.internal_code == InternalSecurityErrorCode.POLICY_DENIED
    assert wrong_bot.mcp_code == McpStandardErrorCode.FORBIDDEN_SCOPE


def test_card_rate_limit_and_replay_guard(
    audit_ledger: AuditLedger,
    default_device: DevicePolicyState,
) -> None:
    cfg = load_config(overrides={"card_rate_limit_per_min": 2})
    guard = ReplayGuard()
    engine = PolicyEngine(config=cfg, ledger=audit_ledger, replay_guard=guard)

    for _ in range(2):
        dec = engine.evaluate(
            PolicyContext(
                command="botbod_show_card",
                node_id=default_device.node_id,
                bot_id="grok-bot",
                params={"title": "通知", "body": "内容"},
                device=default_device,
            )
        )
        assert dec.allowed is True

    rate_blocked = engine.evaluate(
        PolicyContext(
            command="botbod_show_card",
            node_id=default_device.node_id,
            bot_id="grok-bot",
            params={"title": "通知", "body": "超频"},
            device=default_device,
        )
    )
    assert rate_blocked.allowed is False
    assert rate_blocked.internal_code == InternalSecurityErrorCode.RATE_LIMITED

    # 一次性 interaction_id 防重放
    iid = str(uuid.uuid4())
    first = engine.evaluate(
        PolicyContext(
            command="botbod_speak",
            node_id=default_device.node_id,
            bot_id="grok-bot",
            params={"text": "确认"},
            device=default_device,
            interaction_id=iid,
            require_interaction_consume=True,
        )
    )
    assert first.allowed is True

    replay = engine.evaluate(
        PolicyContext(
            command="botbod_speak",
            node_id=default_device.node_id,
            bot_id="grok-bot",
            params={"text": "重放"},
            device=default_device,
            interaction_id=iid,
            require_interaction_consume=True,
        )
    )
    assert replay.allowed is False
    assert replay.internal_code == InternalSecurityErrorCode.REPLAY_DETECTED


def test_policy_engine_fail_closed_on_ledger_failure(
    hub_config: object,
    default_device: DevicePolicyState,
) -> None:
    class _BrokenLedger:
        def append(self, **kwargs: object) -> str:
            raise RuntimeError("disk io failure")

    from botbod_hub.config import HubConfig

    assert isinstance(hub_config, HubConfig)
    engine = PolicyEngine(config=hub_config, ledger=_BrokenLedger())  # type: ignore[arg-type]
    dec = engine.evaluate(
        PolicyContext(
            command="botbod_speak",
            node_id=default_device.node_id,
            bot_id="grok-bot",
            params={"text": "你好"},
            device=default_device,
        )
    )
    assert dec.allowed is False
    assert dec.internal_code == InternalSecurityErrorCode.AUDIT_LEDGER_FAILURE

    with pytest.raises(SecurityPolicyError) as exc_info:
        engine.evaluate_or_raise(
            PolicyContext(
                command="botbod_speak",
                node_id=default_device.node_id,
                bot_id="grok-bot",
                params={"text": "你好"},
                device=default_device,
            )
        )
    assert exc_info.value.internal_code == InternalSecurityErrorCode.AUDIT_LEDGER_FAILURE


def test_command_case_insensitive_and_whitespace_normalization(
    audit_ledger: AuditLedger,
    default_device: DevicePolicyState,
) -> None:
    cfg = load_config(
        env={
            "BOTBOD_CAMERA_AUTHORIZED_NODES": default_device.node_id,
            "BOTBOD_CARD_RATE_LIMIT_PER_MIN": "1",
        }
    )
    engine = PolicyEngine(config=cfg, ledger=audit_ledger)

    # 1. 远端开麦大写/混写绕过拦截
    for raw_cmd in ("MIC.OPEN", "  Mic.Open  "):
        dec = engine.evaluate(
            PolicyContext(
                command=raw_cmd,
                node_id=default_device.node_id,
                bot_id="grok-bot",
                device=default_device,
            )
        )
        assert dec.allowed is False
        assert dec.internal_code == InternalSecurityErrorCode.MIC_REMOTE_ACTIVATION_FORBIDDEN

    # 2. SYSTEM.RUN + 大写 SUDO 拦截
    sudo_dec = engine.evaluate(
        PolicyContext(
            command="  SYSTEM.RUN ",
            params={"cmd": "SUDO rm -rf /tmp/x"},
            bot_id="grok-bot",
        )
    )
    assert sudo_dec.allowed is False
    assert sudo_dec.internal_code == InternalSecurityErrorCode.POLICY_BLOCKED

    # 3. FILE.WRITE 写入系统目录拦截
    fw_dec = engine.evaluate(
        PolicyContext(
            command="FILE.WRITE",
            params={"path": "/etc/passwd"},
            bot_id="grok-bot",
        )
    )
    assert fw_dec.allowed is False
    assert fw_dec.internal_code == InternalSecurityErrorCode.POLICY_BLOCKED

    # 4. BOTBOD_CAPTURE_SNAPSHOT 在 Layer 2 禁拍意图拦截
    cam_dec = engine.evaluate(
        PolicyContext(
            command="BOTBOD_CAPTURE_SNAPSHOT",
            node_id=default_device.node_id,
            bot_id="grok-bot",
            device=default_device,
            user_request="请只回复语音，不要拍照",
        )
    )
    assert cam_dec.allowed is False
    assert cam_dec.internal_code == InternalSecurityErrorCode.POLICY_DENIED

    # 5. BOTBOD_SHOW_CARD 大小写混写仍受滑窗频控限制
    card_ok = engine.evaluate(
        PolicyContext(
            command="  BOTBOD_SHOW_CARD  ",
            node_id=default_device.node_id,
            bot_id="grok-bot",
            params={"title": "A", "body": "B"},
            device=default_device,
        )
    )
    assert card_ok.allowed is True

    card_limited = engine.evaluate(
        PolicyContext(
            command="BotBod_Show_Card",
            node_id=default_device.node_id,
            bot_id="grok-bot",
            params={"title": "A2", "body": "B2"},
            device=default_device,
        )
    )
    assert card_limited.allowed is False
    assert card_limited.internal_code == InternalSecurityErrorCode.RATE_LIMITED

    # 6. DND 下大写 BOTBOD_SPEAK 同样被拦截
    dnd_engine = PolicyEngine(
        config=load_config(env={"BOTBOD_DND_ENABLED": "true"}),
        ledger=audit_ledger,
    )
    dnd_dec = dnd_engine.evaluate(
        PolicyContext(
            command="BOTBOD_SPEAK",
            node_id=default_device.node_id,
            bot_id="grok-bot",
            params={"text": "普通", "urgency": "normal"},
            device=default_device,
        )
    )
    assert dnd_dec.allowed is False
    assert dnd_dec.internal_code == InternalSecurityErrorCode.DND_ACTIVE

    # 确认审计账本中记录的全部为小写规范命令名
    recorded_cmds = [row.command for row in audit_ledger.query(limit=50)]
    assert recorded_cmds == [
        "mic.open",
        "mic.open",
        "system.run",
        "file.write",
        "botbod_capture_snapshot",
        "botbod_show_card",
        "botbod_show_card",
        "botbod_speak",
    ]


def test_blank_command_blocked_with_policy_blocked(
    policy_engine: PolicyEngine,
    default_device: DevicePolicyState,
) -> None:
    dec = policy_engine.evaluate(
        PolicyContext(
            command="   \t\n",
            node_id=default_device.node_id,
            bot_id="grok-bot",
            device=default_device,
        )
    )
    assert dec.allowed is False
    assert dec.internal_code == InternalSecurityErrorCode.POLICY_BLOCKED
    assert dec.mcp_code == McpStandardErrorCode.POLICY_BLOCKED


def test_policy_rejects_mismatched_and_blank_node_id(
    policy_engine: PolicyEngine,
    audit_ledger: AuditLedger,
    default_device: DevicePolicyState,
) -> None:
    mismatch = policy_engine.evaluate(
        PolicyContext(
            command="botbod_speak",
            node_id="node-other",
            bot_id="grok-bot",
            params={"text": "hi"},
            device=default_device,
        )
    )
    assert mismatch.allowed is False
    assert mismatch.internal_code == InternalSecurityErrorCode.POLICY_BLOCKED

    blank = policy_engine.evaluate(
        PolicyContext(
            command="botbod_speak",
            node_id="   ",
            bot_id="grok-bot",
            params={"text": "hi"},
            device=default_device,
        )
    )
    assert blank.allowed is False
    assert blank.internal_code == InternalSecurityErrorCode.POLICY_BLOCKED
    assert audit_ledger.verify().passed is True


def test_speak_volume_pct_rejects_negative_and_over_100_while_clamping_valid(
    policy_engine: PolicyEngine,
    default_device: DevicePolicyState,
) -> None:
    for bad_vol in (-1, -10, 101, 999, True, 50.5):
        dec = policy_engine.evaluate(
            PolicyContext(
                command="botbod_speak",
                node_id=default_device.node_id,
                bot_id="grok-bot",
                params={"text": "测试", "volume_pct": bad_vol},
                device=default_device,
            )
        )
        assert dec.allowed is False
        assert dec.internal_code == InternalSecurityErrorCode.POLICY_BLOCKED

    for valid_vol, expected_applied in ((0, 0), (80, 80), (100, 85)):
        dec = policy_engine.evaluate(
            PolicyContext(
                command="botbod_speak",
                node_id=default_device.node_id,
                bot_id="grok-bot",
                params={"text": "测试", "volume_pct": valid_vol},
                device=default_device,
            )
        )
        assert dec.allowed is True
        assert dec.applied_params["applied_volume_pct"] == expected_applied


def test_non_uuid4_interaction_id_returns_policy_blocked_distinct_from_replay(
    policy_engine: PolicyEngine,
    default_device: DevicePolicyState,
) -> None:
    for bad_iid in ("not-a-uuid", str(uuid.uuid1()), "00000000-0000-0000-0000-000000000000"):
        dec = policy_engine.evaluate(
            PolicyContext(
                command="botbod_speak",
                node_id=default_device.node_id,
                bot_id="grok-bot",
                params={"text": "测试"},
                device=default_device,
                interaction_id=bad_iid,
                require_interaction_consume=True,
            )
        )
        assert dec.allowed is False
        assert dec.internal_code == InternalSecurityErrorCode.POLICY_BLOCKED
        assert dec.mcp_code == McpStandardErrorCode.POLICY_BLOCKED

    valid_iid = str(uuid.uuid4())
    ok = policy_engine.evaluate(
        PolicyContext(
            command="botbod_speak",
            node_id=default_device.node_id,
            bot_id="grok-bot",
            params={"text": "首次"},
            device=default_device,
            interaction_id=valid_iid,
            require_interaction_consume=True,
        )
    )
    assert ok.allowed is True

    replay = policy_engine.evaluate(
        PolicyContext(
            command="botbod_speak",
            node_id=default_device.node_id,
            bot_id="grok-bot",
            params={"text": "重放"},
            device=default_device,
            interaction_id=valid_iid,
            require_interaction_consume=True,
        )
    )
    assert replay.allowed is False
    assert replay.internal_code == InternalSecurityErrorCode.REPLAY_DETECTED


def test_replay_guard_ttl_expiry_allows_reconsume_and_preserves_eviction_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]
    monkeypatch.setattr("botbod_hub.security.policy.time.monotonic", lambda: clock[0])

    guard = ReplayGuard(max_entries=128, ttl_seconds=10.0)
    id_a = str(uuid.uuid4())
    id_b = str(uuid.uuid4())
    id_c = str(uuid.uuid4())

    guard.consume_interaction(id_a)
    nonce_a = "nonce-a-" + "x" * 16
    nonce_b = "nonce-b-" + "y" * 16
    guard.consume_nonce(nonce_a)

    # 推进时间超过 TTL（10s），使 id_a 与 nonce_a 过期
    clock[0] = 115.0
    guard.consume_interaction(id_b)
    guard.consume_interaction(id_c)
    # 过期键重新消费应成功并移至 OrderedDict 队尾
    guard.consume_interaction(id_a)

    nonce_c = "nonce-c-" + "w" * 16
    guard.consume_nonce(nonce_b)
    guard.consume_nonce(nonce_c)
    guard.consume_nonce(nonce_a)

    # 再填充 126 个新键（累计 129 次写入，超出 128 上限，最老的 id_b 与 nonce_b 先被驱逐）
    clock[0] = 116.0
    for idx in range(126):
        guard.consume_interaction(str(uuid.uuid4()))
        guard.consume_nonce(f"nonce-fill-{idx:04d}-" + "z" * 12)

    assert guard.has_consumed_interaction(id_b) is False
    assert guard.has_consumed_interaction(id_a) is True
    with pytest.raises(SecurityPolicyError) as rep_err:
        guard.consume_interaction(id_a)
    assert rep_err.value.internal_code == InternalSecurityErrorCode.REPLAY_DETECTED

    assert guard.has_consumed_nonce(nonce_b) is False
    assert guard.has_consumed_nonce(nonce_a) is True


def test_replay_guard_overflow_eviction_at_128_capacity_and_ttl_validation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    for bad_ttl in (float("inf"), float("-inf"), float("nan"), 0.0, -1.0, True):
        with pytest.raises(ValueError):
            ReplayGuard(ttl_seconds=bad_ttl)  # type: ignore[arg-type]

    for bad_cap in (0, -10, True):
        with pytest.raises(ValueError):
            ReplayGuard(max_entries=bad_cap)  # type: ignore[arg-type]

    guard = ReplayGuard(max_entries=128, ttl_seconds=3600.0)
    ids = [str(uuid.uuid4()) for _ in range(129)]
    with caplog.at_level(logging.WARNING, logger="botbod_hub.security.policy"):
        for item in ids:
            guard.consume_interaction(item)

    assert guard.has_consumed_interaction(ids[0]) is False
    assert guard.has_consumed_interaction(ids[127]) is True
    with pytest.raises(SecurityPolicyError) as err:
        guard.consume_interaction(ids[127])
    assert err.value.internal_code == InternalSecurityErrorCode.REPLAY_DETECTED
    assert any("ReplayGuard 容量达到上限" in rec.message for rec in caplog.records)
    # 确认告警日志不泄露任何令牌原文
    assert all(ids[0] not in rec.message for rec in caplog.records)


def test_policy_blocks_sudo_variants_and_path_traversal_statically(
    policy_engine: PolicyEngine,
) -> None:
    # 1. system.run 带路径前缀、命令分隔符及子命令包裹的 sudo 变体全部静态直拒
    sudo_cmds = (
        "/usr/bin/sudo cat /etc/shadow",
        "/bin/sudo ls",
        "sudo;id",
        "sudo&&id",
        "sudo|cat",
        "$(sudo id)",
        "`/usr/bin/sudo id`",
        "echo ok; sudo id",
        r"\sudo id",
    )
    for raw_cmd in sudo_cmds:
        dec = policy_engine.evaluate(
            PolicyContext(
                command="SYSTEM.RUN",
                params={"cmd": raw_cmd},
                bot_id="grok-bot",
            )
        )
        assert dec.allowed is False, f"应当静态拦截: {raw_cmd}"
        assert dec.action == RuleAction.BLOCK, f"应当返回 BLOCK: {raw_cmd}"
        assert dec.internal_code == InternalSecurityErrorCode.POLICY_BLOCKED

    # 正常不含 sudo 特权调用的命令不应被误杀为 BLOCK（应进入人工确认）
    for safe_cmd in ("echo pseudocode", "cat /tmp/sudoers_note.txt"):
        dec_safe = policy_engine.evaluate(
            PolicyContext(
                command="SYSTEM.RUN",
                params={"cmd": safe_cmd},
                bot_id="grok-bot",
            )
        )
        assert dec_safe.allowed is False
        assert dec_safe.action == RuleAction.CONFIRM

    # 2. file.write / file.read 路径穿越与冗余斜杠必须归一化后静态直拒
    for bad_write_path in (
        "/tmp/../etc/passwd",
        "/var/tmp/../root/.ssh/id_rsa",
        "/tmp/../../usr/bin/evil",
        "//etc/hosts",
        "/etc/",
    ):
        dec_fw = policy_engine.evaluate(
            PolicyContext(
                command="FILE.WRITE",
                params={"path": bad_write_path},
                bot_id="grok-bot",
            )
        )
        assert dec_fw.allowed is False
        assert dec_fw.action == RuleAction.BLOCK
        assert dec_fw.internal_code == InternalSecurityErrorCode.POLICY_BLOCKED

    for bad_read_path in (
        "/tmp/../etc/shadow",
        "/home/user/work/../.ssh/id_rsa",
        "//etc/sudoers",
    ):
        dec_fr = policy_engine.evaluate(
            PolicyContext(
                command="FILE.READ",
                params={"path": bad_read_path},
                bot_id="grok-bot",
            )
        )
        assert dec_fr.allowed is False
        assert dec_fr.action == RuleAction.BLOCK
        assert dec_fr.internal_code == InternalSecurityErrorCode.POLICY_BLOCKED

    # 正常可写路径仍返回 CONFIRM
    normal_fw = policy_engine.evaluate(
        PolicyContext(
            command="FILE.WRITE",
            params={"path": "/var/lib/botbod/card.txt"},
            bot_id="grok-bot",
        )
    )
    assert normal_fw.allowed is False
    assert normal_fw.action == RuleAction.CONFIRM


def test_policy_blocks_relative_sensitive_paths_backslashes_and_brace_expansion(
    policy_engine: PolicyEngine,
    default_device: DevicePolicyState,
) -> None:
    # 1. 相对敏感路径、前导 ./、../ 穿越与反斜杠变体在 file.read 与 file.write 均静态直拒
    sensitive_paths = (
        "etc/shadow",
        "./etc/shadow",
        "etc/sudoers",
        "./etc/sudoers",
        ".ssh/id_rsa",
        "./.ssh/id_rsa",
        "var/lib/botbod/secrets/token.txt",
        "etc/passwd",
        "../etc/passwd",
        r"\etc\passwd",
        r"..\etc\shadow",
        "root/.ssh/id_rsa",
        "root/secret.txt",
    )
    for cmd in ("file.read", "file.write"):
        for bad_path in sensitive_paths:
            dec = policy_engine.evaluate(
                PolicyContext(
                    command=cmd,
                    params={"path": bad_path},
                    bot_id="grok-bot",
                    device=default_device,
                )
            )
            assert dec.allowed is False, f"{cmd} 应当拦截 {bad_path!r}"
            assert dec.action == RuleAction.BLOCK, f"{cmd} 应当返回 BLOCK: {bad_path!r}"
            assert dec.internal_code == InternalSecurityErrorCode.POLICY_BLOCKED

    # 2. 无关普通文件路径绝不误杀
    safe_paths = (
        "notes/readme.txt",
        "card.txt",
        "var/lib/botbod/card.txt",
        "tmp/sudoers_note.txt",
        "/var/lib/botbod/secrets_backup/readme.txt",
    )
    for safe_path in safe_paths:
        read_dec = policy_engine.evaluate(
            PolicyContext(
                command="file.read",
                params={"path": safe_path},
                bot_id="grok-bot",
                device=default_device,
            )
        )
        assert read_dec.allowed is True, f"file.read 不应误杀 {safe_path!r}"
        assert read_dec.action == RuleAction.ALLOW

        write_dec = policy_engine.evaluate(
            PolicyContext(
                command="file.write",
                params={"path": safe_path},
                bot_id="grok-bot",
                device=default_device,
            )
        )
        assert write_dec.allowed is False
        assert write_dec.action == RuleAction.CONFIRM, f"file.write 不应误杀 {safe_path!r}"

    # 3. system.run 花括号扩展拦截 sudo，同时放行正常逗号命令进入人工确认
    for bad_cmd in ("{sudo,id}", "{/usr/bin/sudo,id}"):
        dec_sudo = policy_engine.evaluate(
            PolicyContext(
                command="SYSTEM.RUN",
                params={"cmd": bad_cmd},
                bot_id="grok-bot",
            )
        )
        assert dec_sudo.allowed is False
        assert dec_sudo.action == RuleAction.BLOCK
        assert dec_sudo.internal_code == InternalSecurityErrorCode.POLICY_BLOCKED

    for safe_cmd in ("echo a,b", "echo {foo,bar}"):
        dec_safe = policy_engine.evaluate(
            PolicyContext(
                command="SYSTEM.RUN",
                params={"cmd": safe_cmd},
                bot_id="grok-bot",
            )
        )
        assert dec_safe.allowed is False
        assert dec_safe.action == RuleAction.CONFIRM


def test_policy_blocks_malformed_paths_uri_nul_and_non_string(
    policy_engine: PolicyEngine,
    default_device: DevicePolicyState,
) -> None:
    malformed_or_bypass_paths: tuple[object, ...] = (
        "file:///etc/shadow",
        "FILE://localhost/etc/shadow",
        "etc/shadow\x00.txt",
        "/ETC/SHADOW",
        r"C:\etc\passwd",
        r"file:///C:\etc\shadow",
        ["etc/shadow"],
        None,
        "",
        "   ",
        "file://",
    )
    for cmd in ("file.read", "file.write"):
        for bad_path in malformed_or_bypass_paths:
            dec = policy_engine.evaluate(
                PolicyContext(
                    command=cmd,
                    params={"path": bad_path},
                    bot_id="grok-bot",
                    device=default_device,
                )
            )
            assert dec.allowed is False, f"{cmd} 应当拦截异常路径 {bad_path!r}"
            assert dec.action == RuleAction.BLOCK, f"{cmd} 应当返回 BLOCK: {bad_path!r}"
            assert dec.internal_code == InternalSecurityErrorCode.POLICY_BLOCKED

    for root_or_dot_path in ("/", "..", ".", "///", "file:///"):
        dec_write = policy_engine.evaluate(
            PolicyContext(
                command="file.write",
                params={"path": root_or_dot_path},
                bot_id="grok-bot",
                device=default_device,
            )
        )
        assert dec_write.allowed is False
        assert dec_write.action == RuleAction.BLOCK
        assert dec_write.internal_code == InternalSecurityErrorCode.POLICY_BLOCKED

    # 常规安全路径（含合法盘符路径）不得被误杀
    for safe_path in (
        "notes/readme.txt",
        "card.txt",
        "var/lib/botbod/card.txt",
        "tmp/sudoers_note.txt",
        r"D:\notes\readme.txt",
    ):
        read_dec = policy_engine.evaluate(
            PolicyContext(
                command="file.read",
                params={"path": safe_path},
                bot_id="grok-bot",
                device=default_device,
            )
        )
        assert read_dec.allowed is True, f"file.read 不应误杀 {safe_path!r}"
        assert read_dec.action == RuleAction.ALLOW

        write_dec = policy_engine.evaluate(
            PolicyContext(
                command="file.write",
                params={"path": safe_path},
                bot_id="grok-bot",
                device=default_device,
            )
        )
        assert write_dec.allowed is False
        assert write_dec.action == RuleAction.CONFIRM, f"file.write 不应误杀 {safe_path!r}"
