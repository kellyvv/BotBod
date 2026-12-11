"""MUSE 凭证生命周期、Single-Flight 并发刷新、0600 落盘、防热重载覆写与单活锁测试。"""

from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path
from typing import Any

import pytest
from _muse_test_harness import LocalMuseNoiseServer, make_mock_account_http_client
from botbod_adapter_muse_gadget.account_client import MuseAccountClient
from botbod_adapter_muse_gadget.adapter import MuseGadgetAdapter
from botbod_adapter_muse_gadget.config import MuseGadgetConfig
from botbod_adapter_muse_gadget.credential_store import (
    ActiveSessionFileLock,
    MuseCredentialStore,
    compute_refresh_fingerprint,
)
from botbod_adapter_sdk.errors import AdapterError, AdapterErrorCode
from botbod_adapter_sdk.models import (
    AgentLifecycleState,
    AsyncQueueEventSink,
    EventType,
    HealthState,
)


@pytest.mark.asyncio
async def test_fetch_vms_selects_default_and_never_blind_refreshes(tmp_path: Path) -> None:
    """启动先查 fetch_vms，有效时不盲刷；优先挑选 default=true 实例。"""
    calls: list[tuple[str, str, dict[str, Any]]] = []
    client = make_mock_account_http_client(
        valid_access_tokens={"acc_live_1"},
        valid_refresh_tokens={"ref_1": ("acc_live_2", "ref_2")},
        vm_list=[
            {
                "vm_id": "vm-secondary",
                "vm_auth_token": "tok_sec",
                "vm_ws_url": "wss://127.0.0.1/v1/noise",
                "vm_state": "RUNNING",
                "default": False,
            },
            {
                "vm_id": "vm-primary",
                "vm_auth_token": "tok_pri",
                "vm_ws_url": "wss://127.0.0.1/v1/noise",
                "vm_state": "RUNNING",
                "default": True,
            },
        ],
        calls_log=calls,
    )
    cfg = MuseGadgetConfig.from_mapping(
        {
            "access_token": "acc_live_1",
            "refresh_token": "hatch_refresh:ref_1",
            "node_id": "homelink-aa1122",
            "api_url_v2": "http://127.0.0.1:18080",
            "credentials_state_path": str(tmp_path / "credentials.json"),
        }
    )
    store = MuseCredentialStore(cfg)
    account = MuseAccountClient(cfg, store, http_client=client)
    try:
        vm, creds = await account.discover_vm()
        assert vm.vm_id == "vm-primary"
        assert vm.vm_auth_token == "tok_pri"
        assert creds.access_token == "acc_live_1"
        assert [c[1] for c in calls] == ["/fetch_vms"]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_single_flight_concurrent_refresh_and_0600_persistence(tmp_path: Path) -> None:
    """10 协程并发遇 401 仅发起 1 次 HTTP 刷新；请求体 device_id 填 node_id，落盘权限 0600。"""
    refresh_calls: list[dict[str, Any]] = []
    state_path = tmp_path / "state" / "credentials.json"
    cfg = MuseGadgetConfig.from_mapping(
        {
            "access_token": "acc_expired_0",
            "refresh_token": "hatch_refresh:ref_seed_0",
            "node_id": "homelink-bb2233",
            "device_id": "hatch-link:02:11:22:bb:22:33",
            "sdk_token": "sdk_extra_01",
            "api_url_v2": "http://127.0.0.1:18080",
            "credentials_state_path": str(state_path),
        }
    )

    valid_access = {"acc_fresh_1"}
    valid_refresh = {"ref_seed_0": ("acc_fresh_1", "ref_next_1")}
    raw_calls: list[tuple[str, str, dict[str, Any]]] = []
    client = make_mock_account_http_client(
        valid_access_tokens=valid_access,
        valid_refresh_tokens=valid_refresh,
        calls_log=raw_calls,
    )
    store = MuseCredentialStore(cfg)
    store.resolve_and_sync()
    account = MuseAccountClient(cfg, store, http_client=client)

    cas_writes: list[tuple[dict[str, str], dict[str, str] | None]] = []

    def _persister(updates: dict[str, str], expected: dict[str, str] | None) -> bool:
        cas_writes.append((dict(updates), dict(expected) if expected else None))
        return True

    store.bind_secret_persister(_persister)  # type: ignore[arg-type]

    try:
        results = await asyncio.gather(*(account.discover_vm() for _ in range(10)))
        assert len(results) == 10
        for vm, creds in results:
            assert vm.vm_id == "vm-test-001"
            assert creds.access_token == "acc_fresh_1"
            assert creds.refresh_token == "hatch_refresh:ref_next_1"
            assert creds.generation == 2

        refresh_calls = [c[2] for c in raw_calls if c[1].endswith("/device_token/refresh")]
        assert len(refresh_calls) == 1
        assert refresh_calls[0]["auth"] == "Bearer hatch_refresh:ref_seed_0"
        assert refresh_calls[0]["body"]["device_id"] == "homelink-bb2233"
        assert refresh_calls[0]["body"]["sdk_token"] == "sdk_extra_01"

        assert state_path.is_file()
        assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
        assert len(cas_writes) == 1
        assert cas_writes[0][0]["access_token"] == "acc_fresh_1"
        assert cas_writes[0][1] == {"refresh_token": "hatch_refresh:ref_seed_0"}
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_fingerprint_arbitration_and_explicit_clear(
    tmp_path: Path,
) -> None:
    """多代指纹防热重载旧快照覆写 + 新配对覆盖 + 显式清密防复活 + 纯 CLI 模式兼容。"""
    state_path = tmp_path / "credentials.json"
    cfg_v0 = MuseGadgetConfig.from_mapping(
        {
            "access_token": "acc_0",
            "refresh_token": "hatch_refresh:ref_0",
            "node_id": "homelink-cc3344",
            "credentials_state_path": str(state_path),
        }
    )
    store = MuseCredentialStore(cfg_v0)
    creds0 = store.resolve_and_sync()
    assert creds0 is not None and creds0.generation == 1

    # 连续轮转 3 代 (ref_0 -> ref_1 -> ref_2 -> ref_3)
    for gen in range(1, 4):
        async def _rotator(_cur: Any, g: int = gen) -> tuple[str, str]:
            return f"acc_{g}", f"hatch_refresh:ref_{g}"

        updated = await store.refresh_if_stale(gen, _rotator)
        assert updated.generation == gen + 1

    # 1. 热重载回灌最初滞后快照 ref_0 或中间代 ref_1 -> 必须沿用最新 ref_3 并 CAS 反向补写控制台
    for stale_ref in ("hatch_refresh:ref_0", "hatch_refresh:ref_1"):
        cfg_stale = MuseGadgetConfig.from_mapping(
            {
                "access_token": "acc_0",
                "refresh_token": stale_ref,
                "node_id": "homelink-cc3344",
                "credentials_state_path": str(state_path),
            }
        )
        store_reload = MuseCredentialStore(cfg_stale)
        sync_back: list[dict[str, str]] = []

        def _capture(
            updates: dict[str, str],
            _expected: dict[str, str] | None = None,
            sink_list: list[dict[str, str]] = sync_back,
        ) -> bool:
            sink_list.append(dict(updates))
            return True

        store_reload.bind_secret_persister(_capture)  # type: ignore[arg-type]
        resolved = store_reload.resolve_and_sync()
        assert resolved is not None
        assert resolved.refresh_token == "hatch_refresh:ref_3"
        assert resolved.access_token == "acc_3"
        assert sync_back and sync_back[0]["refresh_token"] == "hatch_refresh:ref_3"

    # 2. 纯 CLI 仅指定 credentials_state_path 无明文令牌 -> 合法从磁盘载入最新对
    cfg_cli = MuseGadgetConfig.from_mapping({"credentials_state_path": str(state_path)})
    store_cli = MuseCredentialStore(cfg_cli)
    resolved_cli = store_cli.resolve_and_sync()
    assert resolved_cli is not None
    assert resolved_cli.refresh_token == "hatch_refresh:ref_3"

    # 3. 管理员粘贴全新重新配对凭证 ref_brand_new -> 立即切换并重置 generation=1
    cfg_new = MuseGadgetConfig.from_mapping(
        {
            "access_token": "acc_brand_new",
            "refresh_token": "hatch_refresh:ref_brand_new",
            "node_id": "homelink-cc3344",
            "credentials_state_path": str(state_path),
        }
    )
    store_new = MuseCredentialStore(cfg_new)
    resolved_new = store_new.resolve_and_sync()
    assert resolved_new is not None
    assert resolved_new.generation == 1
    assert resolved_new.refresh_token == "hatch_refresh:ref_brand_new"
    assert resolved_new.seed_fingerprint == compute_refresh_fingerprint("ref_brand_new")

    # 4. 控制台托管模式（含 persister）即便显式配置 credentials_state_path，空入参也不复活旧凭证
    cfg_console_empty = MuseGadgetConfig.from_mapping({"credentials_state_path": str(state_path)})
    store_console_empty = MuseCredentialStore(cfg_console_empty)
    store_console_empty.bind_secret_persister(lambda _u, _e=None: True)
    assert store_console_empty.resolve_and_sync() is None
    assert not state_path.exists()

    # 5. 重建磁盘后验证：全新刷新令牌若缺 node_id 严禁借用磁盘上旧账号的 node_id
    store_new2 = MuseCredentialStore(cfg_new)
    assert store_new2.resolve_and_sync() is not None
    cfg_missing_node = MuseGadgetConfig.from_mapping(
        {
            "access_token": "acc_other_account",
            "refresh_token": "hatch_refresh:ref_other_account",
            "credentials_state_path": str(state_path),
        }
    )
    store_missing_node = MuseCredentialStore(cfg_missing_node)
    assert store_missing_node.resolve_and_sync() is None

    # 6. 控制台显式清除密钥 -> 清理本地磁盘文件，后续启动绝不复活旧缓存
    store_new2.clear_persisted_secrets(["refresh_token"])
    assert not state_path.exists()
    assert store_new2.resolve_and_sync() is None


@pytest.mark.asyncio
async def test_hot_reload_sequence_never_self_deadlocks_and_init_is_strictly_lazy(
    tmp_path: Path,
    muse_noise_server: LocalMuseNoiseServer,
) -> None:
    """复现 hot_reload.py 顺序：先 __init__ 新实例 -> 再 close 旧实例 -> 最后 subscribe_events。"""
    state_path = tmp_path / "credentials.json"
    calls: list[tuple[str, str, dict[str, Any]]] = []
    base_cfg = {
        "access_token": "acc_hr_1",
        "refresh_token": "hatch_refresh:ref_hr_1",
        "node_id": "homelink-dd4455",
        "api_url_v2": "http://127.0.0.1:18080",
        "noise_ws_url_override": muse_noise_server.ws_url,
        "credentials_state_path": str(state_path),
    }

    http1 = make_mock_account_http_client(
        valid_access_tokens={"acc_hr_1"}, valid_refresh_tokens={}, calls_log=calls
    )
    http2 = make_mock_account_http_client(
        valid_access_tokens={"acc_hr_1"}, valid_refresh_tokens={}, calls_log=calls
    )
    try:
        old_adapter = MuseGadgetAdapter(base_cfg, http_client=http1)
        # __init__ 严禁拿锁或发起任何网络请求
        assert old_adapter._session_lock is None
        assert calls == []

        sink1 = AsyncQueueEventSink()
        await old_adapter.subscribe_events(sink1)
        await asyncio.wait_for(muse_noise_server.connected_event.wait(), timeout=3.0)
        assert old_adapter._session_lock is not None and old_adapter._session_lock.acquired

        # 热重载步骤 1：在旧实例仍持锁连接时实例化新实例，严禁自锁报错
        new_adapter = MuseGadgetAdapter(base_cfg, http_client=http2)
        assert new_adapter._session_lock is None

        # 热重载步骤 2：卸载关闭旧实例释放单活锁
        await old_adapter.close()
        assert old_adapter._session_lock is None

        # 热重载步骤 3：新实例 subscribe_events 顺利拿锁建连
        muse_noise_server.connected_event.clear()
        sink2 = AsyncQueueEventSink()
        await new_adapter.subscribe_events(sink2)
        await asyncio.wait_for(muse_noise_server.connected_event.wait(), timeout=3.0)
        health = await new_adapter.health_check()
        assert health.healthy is True
        await new_adapter.close()
    finally:
        await http1.aclose()
        await http2.aclose()


@pytest.mark.asyncio
async def test_suspended_vm_reports_degraded_never_offline_and_refresh_401_stops_retry(
    tmp_path: Path,
) -> None:
    """SUSPENDED 上报 DEGRADED 且严禁发射 offline；刷新返回 401 立即止损报 AUTH_INVALID。"""
    # 1. SUSPENDED 实例健康检查返回 DEGRADED
    http_susp = make_mock_account_http_client(
        valid_access_tokens={"acc_susp"},
        valid_refresh_tokens={},
        vm_list=[
            {
                "vm_id": "vm-sleep-1",
                "vm_auth_token": "tok_sleep",
                "vm_ws_url": "wss://127.0.0.1/v1/noise",
                "vm_state": "SUSPENDED",
                "default": True,
            }
        ],
    )
    adapter_susp = MuseGadgetAdapter(
        {
            "access_token": "acc_susp",
            "refresh_token": "hatch_refresh:ref_susp",
            "node_id": "homelink-ee5566",
            "api_url_v2": "http://127.0.0.1:18080",
            "credentials_state_path": str(tmp_path / "susp.json"),
        },
        http_client=http_susp,
    )
    try:
        health = await adapter_susp.health_check()
        assert health.healthy is False
        assert health.status == HealthState.DEGRADED
        assert "休眠" in health.detail
    finally:
        await adapter_susp.close()
        await http_susp.aclose()

    # 2. 刷新返回 401 时后台重连立即停止并发射 AUTH_INVALID + ERROR，绝不发 offline
    calls_401: list[tuple[str, str, dict[str, Any]]] = []
    http_401 = make_mock_account_http_client(
        valid_access_tokens=set(),
        valid_refresh_tokens={},
        calls_log=calls_401,
    )
    adapter_401 = MuseGadgetAdapter(
        {
            "access_token": "acc_bad",
            "refresh_token": "hatch_refresh:ref_revoked",
            "node_id": "homelink-ff6677",
            "api_url_v2": "http://127.0.0.1:18080",
            "credentials_state_path": str(tmp_path / "revoked.json"),
        },
        http_client=http_401,
    )
    sink = AsyncQueueEventSink()
    try:
        await adapter_401.subscribe_events(sink)
        assert adapter_401._reconnect_task is not None
        await asyncio.wait_for(adapter_401._reconnect_task, timeout=3.0)
        events = sink.drain()
        assert any(
            e.event_type == EventType.TASK_ERROR
            and e.to_abi_dict()["payload"]["code"] == AdapterErrorCode.AUTH_INVALID.value
            for e in events
        )
        assert not any(
            e.event_type == EventType.AGENT_STATUS
            and e.to_abi_dict()["payload"]["state"] == AgentLifecycleState.OFFLINE.value
            for e in events
        )
        # 仅尝试一次 fetch_vms + 一次 refresh 即止损，无无限重试风暴
        assert len(calls_401) == 2
        health_after = await adapter_401.health_check()
        assert health_after.status == HealthState.UNAVAILABLE
    finally:
        await adapter_401.close()
        await http_401.aclose()


def test_cross_process_single_active_file_lock_blocks_duplicate_session(tmp_path: Path) -> None:
    """同机两个独立文件句柄竞争同一 node_id 单活锁时，第二个必须立即以 BRIDGE_DISCONNECTED 拒绝。"""
    lock_a = ActiveSessionFileLock(tmp_path, "homelink-998877")
    lock_b = ActiveSessionFileLock(tmp_path, "homelink-998877")
    lock_a.acquire()
    try:
        with pytest.raises(AdapterError) as exc_info:
            lock_b.acquire()
        assert exc_info.value.code == AdapterErrorCode.BRIDGE_DISCONNECTED
        assert exc_info.value.retryable is False
    finally:
        lock_a.release()

    # 释放后第二个可正常获取
    lock_b.acquire()
    lock_b.release()


@pytest.mark.asyncio
async def test_concurrent_clear_and_rebind_during_inflight_refresh_no_deadlock_no_overwrite(
    tmp_path: Path,
) -> None:
    """验证刷新持锁期间清密绝不造成事件循环死锁、绝不复活旧缓存，且刷新绝不覆盖管理员换绑新凭证。"""
    # 场景 A：刷新挂起期间同进程直接调用 clear_persisted_secrets -> 零死锁且丢弃旧刷新不复活
    st_clear = tmp_path / "inflight_clear.json"
    cfg_a = MuseGadgetConfig.from_mapping(
        {
            "access_token": "acc_old_1",
            "refresh_token": "hatch_refresh:ref_old_1",
            "node_id": "homelink-c1c1c1",
            "credentials_state_path": str(st_clear),
        }
    )
    store_a = MuseCredentialStore(cfg_a)
    store_a.resolve_and_sync()
    assert st_clear.is_file()

    entered = asyncio.Event()
    release = asyncio.Event()

    async def _slow_refresh(_cur: Any) -> tuple[str, str]:
        entered.set()
        await release.wait()
        return "acc_old_2", "hatch_refresh:ref_old_2"

    refresh_task = asyncio.create_task(store_a.refresh_if_stale(1, _slow_refresh))
    await asyncio.wait_for(entered.wait(), timeout=2.0)

    # 在同一事件循环线程同步调用清密（修复前会因 flock 自锁永久卡死整个进程！）
    store_a.clear_persisted_secrets(["refresh_token"])
    assert not st_clear.exists()

    release.set()
    with pytest.raises(AdapterError) as exc_cleared:
        await asyncio.wait_for(refresh_task, timeout=2.0)
    assert exc_cleared.value.code == AdapterErrorCode.AUTH_INVALID
    assert not st_clear.exists()
    assert store_a.current_credentials() is None

    # 场景 B：刷新挂起期间管理员通过新配置将全新凭证写入磁盘 -> 旧刷新返回后绝不覆盖新凭证
    st_rebind = tmp_path / "inflight_rebind.json"
    cfg_b1 = MuseGadgetConfig.from_mapping(
        {
            "access_token": "acc_b1",
            "refresh_token": "hatch_refresh:ref_b1",
            "node_id": "homelink-b2b2b2",
            "credentials_state_path": str(st_rebind),
        }
    )
    store_b1 = MuseCredentialStore(cfg_b1)
    store_b1.resolve_and_sync()

    entered_b = asyncio.Event()
    release_b = asyncio.Event()

    async def _slow_refresh_b(_cur: Any) -> tuple[str, str]:
        entered_b.set()
        await release_b.wait()
        return "acc_b_stale_v2", "hatch_refresh:ref_b_stale_v2"

    t_b = asyncio.create_task(store_b1.refresh_if_stale(1, _slow_refresh_b))
    await asyncio.wait_for(entered_b.wait(), timeout=2.0)

    # 管理员手工换绑全新凭证并同步落盘（零死锁）
    cfg_b_admin = MuseGadgetConfig.from_mapping(
        {
            "access_token": "acc_admin_brand_new",
            "refresh_token": "hatch_refresh:ref_admin_brand_new",
            "node_id": "homelink-b2b2b2",
            "credentials_state_path": str(st_rebind),
        }
    )
    store_b_admin = MuseCredentialStore(cfg_b_admin)
    store_b_admin.resolve_and_sync()

    release_b.set()
    result_b = await asyncio.wait_for(t_b, timeout=2.0)
    assert result_b.refresh_token == "hatch_refresh:ref_admin_brand_new"
    on_disk = json.loads(st_rebind.read_text(encoding="utf-8"))
    assert on_disk["refresh_token"] == "hatch_refresh:ref_admin_brand_new"
    assert on_disk["access_token"] == "acc_admin_brand_new"
