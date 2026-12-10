"""F13 设备注册表 SQLite WAL 持久化、原子回滚、重连更新与并发安全测试。"""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from botbod_hub.config import HubConfig
from botbod_hub.registry import (
    DeviceProtocol,
    DeviceRegistry,
    RegistryError,
    RegistryErrorCode,
    RegistryValidationError,
)
from botbod_hub.security import AuditLedger


def _bbp_params(
    node_id: str = "esp32-desk-01",
    *,
    version: str = "1.0.0",
    model_id: str = "botbod-desk",
    active_bot_id: str | None = "grok-bot",
    allowed_bots: list[str] | None = None,
) -> dict:
    payload: dict = {
        "node_id": node_id,
        "display_name": f"桌宠-{node_id}",
        "platform": "esp32",
        "firmware_version": version,
        "device_family": "gadget",
        "model_id": model_id,
        "audio": {"codecs": ["opus"], "sample_rates": [16000], "frame_ms": 20},
        "capabilities": {
            "buttons": False,
            "sensors": False,
            "camera": False,
            "offline_queue": False,
        },
        "metadata": {
            "model_name": "BotBod ESP32-S3",
        },
        "commands_v2": {
            "device.guide": {"description": "读取设备能力说明"},
            "botbod.list_bots": {"description": "列出云端智能体"},
        },
    }
    if active_bot_id is not None:
        payload["active_bot_id"] = active_bot_id
    if allowed_bots is not None:
        payload["allowed_bots"] = allowed_bots
    return payload


def test_sqlite_wal_pragma_and_non_wasm_capabilities_extraction(
    hub_config: HubConfig,
    audit_ledger: AuditLedger,
) -> None:
    registry = DeviceRegistry(hub_config, ledger=audit_ledger)

    # 校验 WAL 模式已持久化开启
    conn = sqlite3.connect(str(hub_config.db_path))
    try:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"
    finally:
        conn.close()

    # 1. 注册时不带 capabilities，必须容忍缺失不报错
    rec = registry.register_or_update(_bbp_params())
    assert rec.online is True
    assert rec.supports_botbod_extensions is True
    assert rec.screen.has_screen is False

    # 2. 异步补充 device.guide（含 board/devices/wasm 及未知未来字段）
    updated = registry.update_device_guide(
        "esp32-desk-01",
        "# 设备说明\n支持圆形触摸屏与温湿度读取。",
        capabilities={
            "board": {
                "name": "esp32-s3-round",
                "width": 240,
                "height": 240,
                "round": True,
                "touch": True,
                "buttons": ["ptt", "action"],
            },
            "devices": [
                {
                    "name": "env_sensor",
                    "desc": "温湿度传感器",
                    "fields": [
                        {"name": "temperature", "unit": "C"},
                        {"name": "humidity", "unit": "%"},
                    ],
                },
                {"name": "front_camera", "fields": []},
            ],
            "wasm": {"enabled": True, "api": "1.0", "budget_kb": 128},
            "future_ext_object": {"v": 99},
        },
    )
    assert updated.screen.has_screen is True
    assert updated.screen.shape == "round"
    assert updated.screen.width == 240
    assert updated.screen.touch is True
    assert updated.sensors == ("temperature", "humidity")
    assert updated.has_camera is True
    assert updated.capabilities.wasm is not None and updated.capabilities.wasm.enabled is True

    # 3. 非 WASM 后续更新仅带 Markdown 而不带 capabilities 时，不破坏已有 screen/sensors
    md_only = registry.update_device_guide("esp32-desk-01", "# 仅更新文本")
    assert md_only.guide == "# 仅更新文本"
    assert md_only.screen.width == 240
    assert md_only.sensors == ("temperature", "humidity")


def test_reconnect_upsert_no_duplicates_and_preserves_security_flags(
    hub_config: HubConfig,
) -> None:
    registry = DeviceRegistry(hub_config)
    registry.register_or_update(
        _bbp_params(version="1.0.0", active_bot_id="grok-bot", allowed_bots=["grok-bot", "coze"])
    )
    registry.set_camera_authorized("esp32-desk-01", True)
    registry.set_dnd("esp32-desk-01", True)
    registry.set_offline("esp32-desk-01", reason="wifi_drop")
    assert registry.is_node_online("esp32-desk-01") is False

    # 同 node_id 换新版本重连（不传 active_bot_id 与 allowed_bots）
    reconnected = registry.register_or_update(
        _bbp_params(version="1.1.0", active_bot_id=None, allowed_bots=None)
    )
    assert reconnected.online is True
    assert reconnected.firmware_version == "1.1.0"
    assert reconnected.camera_authorized is True
    assert reconnected.dnd_active is True
    assert reconnected.active_bot_id == "grok-bot"
    assert reconnected.allowed_bots == ("grok-bot", "coze")

    # 确认数据库中仅有 1 行，无重复脏行
    conn = sqlite3.connect(str(hub_config.db_path))
    try:
        cnt = conn.execute(
            "SELECT COUNT(*) FROM devices WHERE node_id = 'esp32-desk-01'"
        ).fetchone()[0]
        assert cnt == 1
    finally:
        conn.close()

    # 跨实例持久化恢复校验
    reopened = DeviceRegistry(hub_config)
    loaded = reopened.get_device("esp32-desk-01")
    assert loaded is not None
    assert loaded.firmware_version == "1.1.0"
    assert loaded.camera_authorized is True


def test_oversize_guide_or_invalid_update_never_corrupts_existing_record(
    hub_config: HubConfig,
) -> None:
    registry = DeviceRegistry(hub_config)
    registry.register_or_update(_bbp_params(version="2.0.0"))
    registry.update_device_guide("esp32-desk-01", "# 合法指南原文")

    # 1. 尝试更新 4098 UTF-8 字节超限 guide（1366 汉字）
    with pytest.raises(RegistryValidationError) as exc_info:
        registry.update_device_guide("esp32-desk-01", "中" * 1366)
    assert exc_info.value.code == RegistryErrorCode.GUIDE_TOO_LARGE

    # 2. 尝试以非法 model_id 覆盖注册
    bad_params = _bbp_params(version="9.9.9", model_id="INVALID_UPPER")
    with pytest.raises(RegistryValidationError) as model_exc:
        registry.register_or_update(bad_params)
    assert model_exc.value.code == RegistryErrorCode.INVALID_MODEL_ID

    # 3. 核验既有记录与旧 guide 字节级完整无损
    intact = registry.get_device("esp32-desk-01")
    assert intact is not None
    assert intact.firmware_version == "2.0.0"
    assert intact.guide == "# 合法指南原文"
    assert intact.online is True


def test_unregister_and_bot_switching_policy(hub_config: HubConfig) -> None:
    registry = DeviceRegistry(hub_config)
    registry.register_or_update(
        _bbp_params(active_bot_id="grok-bot", allowed_bots=["grok-bot", "openai-dots"])
    )

    switched = registry.set_active_bot("esp32-desk-01", "openai-dots")
    assert switched.active_bot_id == "openai-dots"

    with pytest.raises(RegistryError) as denied_exc:
        registry.set_active_bot("esp32-desk-01", "coze")
    assert denied_exc.value.code == RegistryErrorCode.POLICY_DENIED

    # 显式注销后在线态立即为 False，默认列表不再返回，但 include_offline=True 可查
    unreg = registry.unregister("esp32-desk-01", reason="link.unpaired")
    assert unreg is not None and unreg.online is False and unreg.unregistered is True
    assert registry.is_node_online("esp32-desk-01") is False
    assert registry.list_devices(include_offline=False) == []
    assert len(registry.list_devices(include_offline=True)) == 1

    # 注销后同节点重新连接可平滑恢复
    restored = registry.register_or_update(_bbp_params(version="2.1.0"))
    assert restored.online is True and restored.unregistered is False


def test_concurrent_registry_and_shared_db_audit_ledger(
    hub_config: HubConfig,
    audit_ledger: AuditLedger,
) -> None:
    registry = DeviceRegistry(hub_config, ledger=audit_ledger)

    def _worker(idx: int) -> str:
        nid = f"worker-node-{idx:02d}"
        if idx % 2 == 0:
            registry.register_or_update(_bbp_params(node_id=nid, version=f"1.0.{idx}"))
            registry.update_telemetry(nid, battery_pct=(idx * 7) % 101, sensors=["temperature"])
        else:
            registry.register_or_update(
                {
                    "node_id": nid,
                    "model_id": "bbp-badge",
                    "display_name": f"BBP-{idx}",
                    "firmware_version": "1.0.0",
                    "audio": {"codecs": ["opus"], "sample_rates": [16000], "frame_ms": 20},
                    "capabilities": {
                        "buttons": True,
                        "sensors": False,
                        "camera": False,
                        "offline_queue": True,
                    },
                },
                protocol=DeviceProtocol.BBP_LITE,
            )
        assert registry.is_node_online(nid) is True
        return nid

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_worker, range(24)))

    assert len(results) == 24
    listed = registry.list_devices()
    assert len(listed) == 24

    # 确认同库 AuditLedger 哈希链与双态完全一致无锁报错
    verify_res = audit_ledger.verify()
    assert verify_res.passed is True
    assert verify_res.row_count >= 24
    assert Path(hub_config.db_path).exists()


async def test_async_wrappers_and_bot_id_filtering(hub_config: HubConfig) -> None:
    registry = DeviceRegistry(hub_config)
    await registry.aregister_or_update(
        _bbp_params(node_id="n-grok-only", allowed_bots=["grok-bot"])
    )
    await registry.aregister_or_update(
        _bbp_params(node_id="n-open-all", allowed_bots=[])
    )

    grok_visible = await registry.alist_devices(bot_id="grok-bot")
    assert {d.node_id for d in grok_visible} == {"n-grok-only", "n-open-all"}

    coze_visible = await registry.alist_devices(bot_id="coze")
    assert [d.node_id for d in coze_visible] == ["n-open-all"]

    await registry.aunregister("n-grok-only", reason="test_done")
    rec = await registry.aget_device("n-grok-only")
    assert rec is not None and rec.unregistered is True and rec.online is False


async def test_offline_and_unregister_reject_surrogate_reason(hub_config: HubConfig) -> None:
    """set_offline / unregister 及异步封装入口传入含孤立代理项 reason 必须抛出结构化异常。"""
    registry = DeviceRegistry(hub_config)
    registry.register_or_update(_bbp_params(node_id="surrogate-reason-node"))

    with pytest.raises(RegistryValidationError) as off_exc:
        registry.set_offline("surrogate-reason-node", reason="drop_\ud800")
    assert off_exc.value.field == "reason"

    with pytest.raises(RegistryValidationError) as unreg_exc:
        registry.unregister("surrogate-reason-node", reason="unpair_\ud800")
    assert unreg_exc.value.field == "reason"

    with pytest.raises(RegistryValidationError) as aoff_exc:
        await registry.aset_offline("surrogate-reason-node", reason="async_drop_\ud800")
    assert aoff_exc.value.field == "reason"

    with pytest.raises(RegistryValidationError) as aunreg_exc:
        await registry.aunregister("surrogate-reason-node", reason="async_unpair_\ud800")
    assert aunreg_exc.value.field == "reason"

    # 校验失败绝不破坏既有设备在线状态
    intact = registry.get_device("surrogate-reason-node")
    assert intact is not None and intact.online is True and intact.unregistered is False
