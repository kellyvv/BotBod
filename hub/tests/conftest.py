"""BotBod 中枢共享测试夹具与合规安全测试样本生成器。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from botbod_hub.config import HubConfig, load_config
from botbod_hub.security import (
    ApprovalGate,
    AuditLedger,
    DevicePolicyState,
    PolicyEngine,
    ReplayGuard,
)


def build_legacy_test_token(suffix_len: int = 43) -> str:
    """运行期分段拼接合规模拟遗留令牌，避免源码出现连续敏感字面量。"""
    prefix = "mg" + "st_"
    return prefix + ("A9xZ_" * ((suffix_len // 5) + 1))[:suffix_len]


def build_secret_samples() -> dict[str, str]:
    """运行期动态生成多形态模拟凭据用于脱敏测试。"""
    return {
        "legacy_token": build_legacy_test_token(),
        "bearer_bbdt": "Bearer bbdt_secret_01",
        "authorization_header": "Authorization: Bearer secret-xyz-9999",
        "hatch_refresh": "hatch_refresh:rt_demo_token_abc123",
        "bb_refresh": "bbrt_refresh_secret_value_001",
        "bb_vm": "bbvm_node_token_value_002",
        "openai_like": "sk-" + "projDemoSecretKey12345678",
        "slack_like": "xox" + "b-123456-abcdef-secret",
        "webhook_secret": "whsec_" + "demoWebhookSecretValue98765",
        "kv_api_key": "api_key=demo_key_9988",
        "kv_password": "password=my_super_secret_pw",
    }


@pytest.fixture
def legacy_test_token() -> str:
    """提供合规动态拼接的模拟遗留令牌夹具。"""
    return build_legacy_test_token()


@pytest.fixture
def secret_samples() -> dict[str, str]:
    """提供全形态模拟凭据样本夹具。"""
    return build_secret_samples()


@pytest.fixture
def isolated_hub_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """清理环境并构造完全隔离的临时配置与路径。"""
    for key in list(monkeypatch._setattr) if hasattr(monkeypatch, "_setattr") else []:
        del key
    import os

    for env_key in list(os.environ.keys()):
        if env_key.startswith("BOTBOD_"):
            monkeypatch.delenv(env_key, raising=False)

    db_path = tmp_path / "db" / "botbod.sqlite3"
    ledger_path = tmp_path / "audit" / "ledger.jsonl"
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)

    cfg = load_config(
        env={},
        overrides={
            "db_path": db_path,
            "audit_ledger_path": ledger_path,
            "plugins_dir": plugins_dir,
            "approval_timeout_s": 0.3,
        },
    )
    return {
        "tmp_path": tmp_path,
        "db_path": db_path,
        "ledger_path": ledger_path,
        "plugins_dir": plugins_dir,
        "config": cfg,
    }


@pytest.fixture
def hub_config(isolated_hub_env: dict[str, Any]) -> HubConfig:
    """返回隔离默认 HubConfig。"""
    return isolated_hub_env["config"]


@pytest.fixture
def audit_ledger(isolated_hub_env: dict[str, Any]) -> AuditLedger:
    """返回基于 SQLite WAL + JSONL 的双态审计账本夹具。"""
    return AuditLedger(
        jsonl_path=isolated_hub_env["ledger_path"],
        db_path=isolated_hub_env["db_path"],
    )


@pytest.fixture
def replay_guard() -> ReplayGuard:
    """返回独立一次性交互令牌防重放守卫。"""
    return ReplayGuard()


@pytest.fixture
def policy_engine(
    hub_config: HubConfig,
    audit_ledger: AuditLedger,
    replay_guard: ReplayGuard,
) -> PolicyEngine:
    """返回绑定双态账本的策略引擎。"""
    return PolicyEngine(config=hub_config, ledger=audit_ledger, replay_guard=replay_guard)


@pytest.fixture
def approval_gate(
    hub_config: HubConfig,
    audit_ledger: AuditLedger,
    replay_guard: ReplayGuard,
) -> ApprovalGate:
    """返回绑定双态账本与防重放守卫的物理审批门控器。"""
    return ApprovalGate(config=hub_config, ledger=audit_ledger, replay_guard=replay_guard)


@pytest.fixture
def default_device() -> DevicePolicyState:
    """返回标准测试物理终端能力快照。"""
    return DevicePolicyState(
        node_id="esp32-desk-01",
        online=True,
        dnd_active=False,
        has_camera=True,
        camera_authorized=False,
        sensors=("temperature", "humidity", "battery"),
        allowed_bots=("grok-bot", "openai-dots"),
    )
