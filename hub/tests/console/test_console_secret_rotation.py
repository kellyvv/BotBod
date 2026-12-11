"""控制台令牌轮转 CAS 回写与显式清密钩子单元测试。"""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from botbod_hub.app import build_hub_runtime
from botbod_hub.config import HubConfig
from botbod_hub.console.bootstrap import ConsoleStateStore
from botbod_hub.console.hot_reload import ConsoleOrchestrator


def _make_config(tmp_path: Path) -> HubConfig:
    return HubConfig(
        db_path=tmp_path / "hub.sqlite3",
        audit_ledger_path=tmp_path / "audit.jsonl",
        plugins_dir=tmp_path / "plugins",
    )


def test_console_store_update_bot_rotated_secrets_cas(tmp_path: Path) -> None:
    """验证 ConsoleStateStore.update_bot_rotated_secrets 的原子回写与 CAS 防覆盖能力。"""
    cfg = _make_config(tmp_path)
    store = ConsoleStateStore(cfg)

    # 1. 初始保存管理员配置的旧凭证
    store.save_bot_entry(
        "sample-bot",
        enabled=True,
        public_config={"node_id": "node-1"},
        secret_updates={"access_token": "acc_v1", "refresh_token": "ref_v1"},
    )

    # 2. 预期旧值匹配时允许原子轮转回写，并保持 0600 权限
    ok = store.update_bot_rotated_secrets(
        "sample-bot",
        {"access_token": "acc_v2", "refresh_token": "ref_v2"},
        expected_previous={"refresh_token": "ref_v1"},
    )
    assert ok is True
    _, sec = store.get_bot_entry("sample-bot")
    assert sec["access_token"] == "acc_v2"
    assert sec["refresh_token"] == "ref_v2"

    sec_file = tmp_path / "secrets" / "console_secrets.json"
    assert stat.S_IMODE(sec_file.stat().st_mode) == 0o600

    # 3. 管理员手工换绑新凭证后，滞后的旧轮转回写必须被 CAS 拒绝
    store.save_bot_entry(
        "sample-bot",
        enabled=True,
        public_config={"node_id": "node-1"},
        secret_updates={"access_token": "acc_admin", "refresh_token": "ref_admin"},
    )
    stale_ok = store.update_bot_rotated_secrets(
        "sample-bot",
        {"access_token": "acc_v3", "refresh_token": "ref_v3"},
        expected_previous={"refresh_token": "ref_v2"},
    )
    assert stale_ok is False
    _, sec_after = store.get_bot_entry("sample-bot")
    assert sec_after["access_token"] == "acc_admin"
    assert sec_after["refresh_token"] == "ref_admin"

    # 4. 首次由整包配置导入（无单项 refresh_token）时，expected_previous 允许首次补写
    store.save_bot_entry(
        "bundle-bot",
        enabled=True,
        public_config={},
        secret_updates={"credentials_json": '{"refresh_token":"ref_b0"}'},
    )
    first_write = store.update_bot_rotated_secrets(
        "bundle-bot",
        {"access_token": "acc_b1", "refresh_token": "ref_b1"},
        expected_previous={"refresh_token": "ref_b0"},
    )
    assert first_write is True
    _, b_sec = store.get_bot_entry("bundle-bot")
    assert b_sec["refresh_token"] == "ref_b1"


def _write_rotating_test_plugin(plugins_dir: Path, bot_id: str = "rotator-bot") -> Path:
    """创建一个最小合规插件用于测试热重载通用鸭子类型钩子。"""
    plugin_dir = plugins_dir / bot_id
    src_dir = plugin_dir / "src" / "rotator_bot_pkg"
    src_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": "1.0",
        "id": bot_id,
        "display_name": "Rotator Bot",
        "version": "0.1.0",
        "maturity": "companion-sdk",
        "compatible_hub": ">=0.1.0,<0.2.0",
        "entrypoint": "rotator_bot_pkg:RotatorAdapter",
        "capabilities": {
            "async_task": True,
            "realtime_voice": False,
            "outbound_mcp": False,
            "approval_native": False,
        },
        "config_schema": {
            "type": "object",
            "required": [],
            "properties": {
                "access_token": {"type": "string", "writeOnly": True},
                "refresh_token": {"type": "string", "writeOnly": True},
                "state_file": {"type": "string"},
            },
            "additionalProperties": False,
        },
    }
    (plugin_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (src_dir / "__init__.py").write_text(
        """
from __future__ import annotations
import json
from pathlib import Path
from typing import Any
from botbod_adapter_sdk import BotAdapter, HealthState, HealthStatus

class RotatorAdapter(BotAdapter):
    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = dict(config or {})
        self.persister = None
        self.cleared_calls: list[list[str]] = []

    def bind_secret_persister(self, persister: Any) -> None:
        self.persister = persister

    async def clear_persisted_secrets(self, cleared_keys: list[str] | None = None) -> None:
        self.cleared_calls.append(list(cleared_keys or []))
        sf = self.config.get("state_file")
        if sf:
            Path(sf).unlink(missing_ok=True)

    def rotate_now(self, new_access: str, new_refresh: str, old_refresh: str) -> bool:
        sf = self.config.get("state_file")
        if sf:
            Path(sf).write_text(
                json.dumps({"access_token": new_access, "refresh_token": new_refresh}),
                encoding="utf-8",
            )
        if self.persister is not None:
            return bool(
                self.persister(
                    {"access_token": new_access, "refresh_token": new_refresh},
                    {"refresh_token": old_refresh},
                )
            )
        return False

    async def health_check(self) -> HealthStatus:
        return HealthStatus(healthy=True, status=HealthState.OK, latency_ms=1.0, detail="ok")

    async def dispatch_turn(self, turn_ctx: Any) -> Any:
        raise NotImplementedError

    async def cancel_task(self, task_id: str) -> Any:
        raise NotImplementedError

    async def submit_approval(self, approval_id: str, decision: Any) -> Any:
        raise NotImplementedError

    async def subscribe_events(self, sink: Any) -> None:
        return None

    async def close(self) -> None:
        return None
""",
        encoding="utf-8",
    )
    return plugin_dir


@pytest.mark.asyncio
async def test_hot_reload_binds_secret_persister_and_clears_on_clear_secrets(
    tmp_path: Path,
) -> None:
    """验证热重载自动装配 bind_secret_persister，且 clear_secrets 显式触发本地清密防复活。"""
    plugins_dir = tmp_path / "plugins"
    _write_rotating_test_plugin(plugins_dir)
    state_file = tmp_path / "rotator_state.json"

    cfg = HubConfig(
        db_path=tmp_path / "hub.sqlite3",
        audit_ledger_path=tmp_path / "audit.jsonl",
        plugins_dir=plugins_dir,
    )
    runtime = build_hub_runtime(cfg)
    await runtime.core.startup()
    try:
        store = ConsoleStateStore(cfg)
        orch = ConsoleOrchestrator(runtime=runtime, store=store, plugin_dirs=[plugins_dir])

        # 1. 启用并保存初始凭证，验证热加载后已绑定 persister
        res = await orch.save_and_reload_bot(
            "rotator-bot",
            enabled=True,
            raw_config={
                "access_token": "tok_a1",
                "refresh_token": "tok_r1",
                "state_file": str(state_file),
            },
        )
        assert res["ok"] is True
        adapter = runtime.core.router.get_proxy("rotator-bot").adapter
        assert adapter.persister is not None

        # 2. 触发轮转，验证控制台秘密库已同步为新对，本地文件已落盘
        assert adapter.rotate_now("tok_a2", "tok_r2", "tok_r1") is True
        assert state_file.is_file()
        _, stored_sec = store.get_bot_entry("rotator-bot")
        assert stored_sec["refresh_token"] == "tok_r2"

        # 2b. 模拟冷重启 restore_persisted_state，验证新实例同样自动挂载 persister 且拿到新凭证
        await runtime.core.router.unload_adapter("rotator-bot")
        await orch.restore_persisted_state()
        restored_adapter = runtime.core.router.get_proxy("rotator-bot").adapter
        assert restored_adapter.persister is not None
        assert restored_adapter.config["refresh_token"] == "tok_r2"
        assert restored_adapter.rotate_now("tok_a3", "tok_r3", "tok_r2") is True
        _, stored_sec3 = store.get_bot_entry("rotator-bot")
        assert stored_sec3["refresh_token"] == "tok_r3"

        # 3. 控制台显式 clear_secrets，验证旧实例收到清密且本地轮转文件已被删除防复活
        res_clear = await orch.save_and_reload_bot(
            "rotator-bot",
            enabled=True,
            raw_config={"state_file": str(state_file)},
            clear_secrets=["access_token", "refresh_token"],
        )
        assert res_clear["ok"] is True
        assert not state_file.exists()
        assert restored_adapter.cleared_calls == [["access_token", "refresh_token"]]
        _, cleared_sec = store.get_bot_entry("rotator-bot")
        assert cleared_sec == {}

        # 4. 停用状态下再次写回本地残留文件并执行 clear_secrets + enabled=False，依然彻底清除
        state_file.write_text('{"refresh_token": "stale"}', encoding="utf-8")
        await orch.save_and_reload_bot(
            "rotator-bot",
            enabled=False,
            raw_config={"state_file": str(state_file)},
        )
        assert state_file.is_file()
        await orch.save_and_reload_bot(
            "rotator-bot",
            enabled=False,
            raw_config={"state_file": str(state_file)},
            clear_secrets=["refresh_token"],
        )
        assert not state_file.exists()

        # 5. 清密同时填入新凭证换绑时，不得误清刚填入的新凭证
        res_rebind = await orch.save_and_reload_bot(
            "rotator-bot",
            enabled=True,
            raw_config={
                "access_token": "tok_new_a",
                "refresh_token": "tok_new_r",
                "state_file": str(state_file),
            },
            clear_secrets=["refresh_token"],
        )
        assert res_rebind["ok"] is True
        _, rebind_sec = store.get_bot_entry("rotator-bot")
        assert rebind_sec["refresh_token"] == "tok_new_r"
        rebind_adapter = runtime.core.router.get_proxy("rotator-bot").adapter
        assert rebind_adapter.cleared_calls == []
    finally:
        await runtime.core.shutdown()
