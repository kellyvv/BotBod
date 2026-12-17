"""BotBod 设备能力注册表 SQLite WAL 持久化存储与生命周期管理。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from botbod_hub.config import HubConfig
from botbod_hub.registry.errors import (
    RegistryError,
    RegistryErrorCode,
    RegistryValidationError,
)
from botbod_hub.registry.models import (
    AudioCapability,
    DeviceCapabilities,
    DeviceProtocol,
    DevicePublicSummary,
    DeviceRecord,
    DeviceRegistrationInput,
    ScreenSpec,
    _ensure_valid_utf8,
    extract_capabilities_and_views,
    normalize_sensors,
    sanitize_metadata_mapping,
    validate_battery_pct,
    validate_bot_id,
    validate_guide_bytes,
    validate_node_id,
    validate_node_id_silent,
)
from botbod_hub.registry.tunnel import (
    TUNNEL_DEFAULT_STREAM_ID,
    TUNNEL_DEVICE_VIRTUAL_IPV4,
    TUNNEL_HALF_OPEN_TIMEOUT_S,
    TUNNEL_HUB_VIRTUAL_IPV4,
    TUNNEL_KEEPALIVE_INTERVAL_S,
    TUNNEL_MAX_BATCH_BYTES,
    TUNNEL_SERVICE_TYPE,
    TUNNEL_VIRTUAL_SUBNET,
    TunnelInfo,
    TunnelPacketCheckResult,
    TunnelSessionRecord,
    validate_tunnel_ipv4_packet,
)
from botbod_hub.security.ledger import AuditLedgerProtocol
from botbod_hub.security.policy import DevicePolicyState

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS devices (
    node_id TEXT PRIMARY KEY,
    protocol TEXT NOT NULL DEFAULT 'bbp_lite',
    display_name TEXT NOT NULL,
    platform TEXT NOT NULL DEFAULT 'esp32',
    firmware_version TEXT NOT NULL DEFAULT '',
    device_family TEXT NOT NULL DEFAULT 'botbod',
    model_id TEXT NOT NULL,
    model_name TEXT,
    is_wakeup_supported INTEGER NOT NULL DEFAULT 0,
    online INTEGER NOT NULL DEFAULT 0,
    unregistered INTEGER NOT NULL DEFAULT 0,
    active_bot_id TEXT,
    allowed_bots_json TEXT NOT NULL DEFAULT '[]',
    allowed_bots_restricted INTEGER NOT NULL DEFAULT 0,
    dnd_active INTEGER NOT NULL DEFAULT 0,
    screen_locked INTEGER NOT NULL DEFAULT 0,
    has_camera INTEGER NOT NULL DEFAULT 0,
    camera_authorized INTEGER NOT NULL DEFAULT 0,
    battery_pct INTEGER,
    battery_mv INTEGER,
    charging INTEGER,
    usb_present INTEGER,
    battery_present INTEGER,
    screen_json TEXT NOT NULL DEFAULT '{}',
    audio_json TEXT,
    sensors_json TEXT NOT NULL DEFAULT '[]',
    capabilities_json TEXT NOT NULL DEFAULT '{}',
    commands_v2_json TEXT NOT NULL DEFAULT '{}',
    guide_markdown TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    lan_ipv4 TEXT,
    lan_prefix INTEGER,
    lan_cidr TEXT,
    network_ssid TEXT,
    hub_virtual_ipv4 TEXT NOT NULL DEFAULT '10.42.0.2',
    tunnel_enabled INTEGER NOT NULL DEFAULT 0,
    registered_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    last_seen_at_ms INTEGER NOT NULL,
    offline_at_ms INTEGER,
    unregistered_at_ms INTEGER
);

CREATE INDEX IF NOT EXISTS idx_devices_online ON devices(online);
CREATE INDEX IF NOT EXISTS idx_devices_active_bot ON devices(active_bot_id);
CREATE INDEX IF NOT EXISTS idx_devices_model_id ON devices(model_id);

CREATE TABLE IF NOT EXISTS tunnel_sessions (
    session_id TEXT PRIMARY KEY,
    node_id TEXT NOT NULL REFERENCES devices(node_id) ON DELETE CASCADE,
    stream_id INTEGER NOT NULL,
    service_type INTEGER NOT NULL DEFAULT 6,
    device_lan_ipv4 TEXT NOT NULL,
    device_lan_prefix INTEGER NOT NULL,
    hub_virtual_ipv4 TEXT NOT NULL DEFAULT '10.42.0.2',
    status TEXT NOT NULL DEFAULT 'active',
    keepalive_interval_s INTEGER NOT NULL DEFAULT 20,
    half_open_timeout_s INTEGER NOT NULL DEFAULT 65,
    max_batch_bytes INTEGER NOT NULL DEFAULT 8192,
    rx_packets INTEGER NOT NULL DEFAULT 0,
    tx_packets INTEGER NOT NULL DEFAULT 0,
    rx_bytes INTEGER NOT NULL DEFAULT 0,
    tx_bytes INTEGER NOT NULL DEFAULT 0,
    rejected_packets INTEGER NOT NULL DEFAULT 0,
    opened_at_ms INTEGER NOT NULL,
    last_activity_at_ms INTEGER NOT NULL,
    closed_at_ms INTEGER,
    close_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_tunnel_sessions_node_status
    ON tunnel_sessions(node_id, status);
CREATE INDEX IF NOT EXISTS idx_tunnel_sessions_last_activity
    ON tunnel_sessions(last_activity_at_ms);
"""


def _now_ms() -> int:
    return int(time.time() * 1000)


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


class DeviceRegistry:
    """F13 设备能力注册表与三层隧道元数据持久化仓库（SQLite WAL）。"""

    def __init__(
        self,
        config: HubConfig,
        *,
        ledger: AuditLedgerProtocol | None = None,
        on_node_offline: Callable[[str, str], Any] | None = None,
    ) -> None:
        self._config = config
        self._db_path = Path(config.db_path)
        self._ledger = ledger
        self._on_node_offline = on_node_offline
        self._lock = threading.RLock()
        self._init_sqlite()

    def _connect(self, *, set_wal: bool = False) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(
                str(self._db_path),
                timeout=5.0,
                isolation_level=None,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000;")
            if set_wal:
                conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            return conn
        except sqlite3.Error as exc:
            raise RegistryError(
                RegistryErrorCode.REGISTRY_STORAGE_ERROR,
                f"连接 SQLite 注册表数据库失败: {exc}",
            ) from exc

    def _init_sqlite(self) -> None:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            conn = self._connect(set_wal=True)
            try:
                conn.executescript(_SCHEMA_SQL)
                # 兼容既有旧库增量迁移电源遥测与锁屏字段
                existing_cols = {
                    str(r["name"])
                    for r in conn.execute("PRAGMA table_info(devices)").fetchall()
                }
                for col_name, col_ddl in (
                    ("screen_locked", "INTEGER NOT NULL DEFAULT 0"),
                    ("battery_mv", "INTEGER"),
                    ("charging", "INTEGER"),
                    ("usb_present", "INTEGER"),
                    ("battery_present", "INTEGER"),
                    ("allowed_bots_restricted", "INTEGER NOT NULL DEFAULT 0"),
                ):
                    if col_name not in existing_cols:
                        conn.execute(f"ALTER TABLE devices ADD COLUMN {col_name} {col_ddl}")
            except sqlite3.Error as exc:
                raise RegistryError(
                    RegistryErrorCode.REGISTRY_STORAGE_ERROR,
                    f"初始化注册表 SQLite 表结构失败: {exc}",
                ) from exc
            finally:
                conn.close()

    def _record_audit_safe(
        self,
        *,
        command: str,
        params: dict[str, Any],
        final: str,
        reason: str,
    ) -> None:
        """在释放数据库连接与内部锁后安全记账，避免与 AuditLedger 产生交叉锁死。"""
        if self._ledger is None:
            return
        safe_params = sanitize_metadata_mapping(params)
        self._ledger.append(
            command=command,
            params=safe_params,
            layer1="allow" if final == "allow" else "block",
            layer2="not_evaluated",
            final=final,
            reason=reason,
        )

    @staticmethod
    def _row_to_device_record(row: sqlite3.Row) -> DeviceRecord:
        screen_data = json.loads(row["screen_json"]) if row["screen_json"] else {}
        audio_data = json.loads(row["audio_json"]) if row["audio_json"] else None
        sensors_list = json.loads(row["sensors_json"]) if row["sensors_json"] else []
        caps_data = json.loads(row["capabilities_json"]) if row["capabilities_json"] else {}
        commands_data = json.loads(row["commands_v2_json"]) if row["commands_v2_json"] else {}
        meta_data = json.loads(row["metadata_json"]) if row["metadata_json"] else {}
        allowed_bots_list = json.loads(row["allowed_bots_json"]) if row["allowed_bots_json"] else []

        row_keys = set(row.keys())
        raw_screen_locked = row["screen_locked"] if "screen_locked" in row_keys else 0
        raw_battery_mv = row["battery_mv"] if "battery_mv" in row_keys else None
        raw_charging = row["charging"] if "charging" in row_keys else None
        raw_usb_present = row["usb_present"] if "usb_present" in row_keys else None
        raw_battery_present = row["battery_present"] if "battery_present" in row_keys else None
        raw_allowed_restricted = (
            row["allowed_bots_restricted"] if "allowed_bots_restricted" in row_keys else 0
        )

        return DeviceRecord(
            node_id=str(row["node_id"]),
            protocol=DeviceProtocol(str(row["protocol"])),
            display_name=str(row["display_name"]),
            platform=str(row["platform"]),
            firmware_version=str(row["firmware_version"]),
            device_family=str(row["device_family"]),
            model_id=str(row["model_id"]),
            model_name=str(row["model_name"]) if row["model_name"] is not None else None,
            is_wakeup_supported=bool(row["is_wakeup_supported"]),
            online=bool(row["online"]),
            unregistered=bool(row["unregistered"]),
            active_bot_id=str(row["active_bot_id"]) if row["active_bot_id"] is not None else None,
            allowed_bots=tuple(str(b) for b in allowed_bots_list),
            allowed_bots_restricted=bool(raw_allowed_restricted),
            dnd_active=bool(row["dnd_active"]),
            screen_locked=bool(raw_screen_locked),
            has_camera=bool(row["has_camera"]),
            camera_authorized=bool(row["camera_authorized"]),
            battery_pct=int(row["battery_pct"]) if row["battery_pct"] is not None else None,
            battery_mv=int(raw_battery_mv) if raw_battery_mv is not None else None,
            charging=bool(raw_charging) if raw_charging is not None else None,
            usb_present=bool(raw_usb_present) if raw_usb_present is not None else None,
            battery_present=bool(raw_battery_present) if raw_battery_present is not None else None,
            screen=ScreenSpec.model_validate(screen_data),
            audio=AudioCapability.model_validate(audio_data) if audio_data is not None else None,
            sensors=tuple(str(s) for s in sensors_list),
            capabilities=DeviceCapabilities.model_validate(caps_data),
            commands_v2=dict(commands_data),
            guide=str(row["guide_markdown"]) if row["guide_markdown"] is not None else None,
            extra_metadata=dict(meta_data),
            lan_ipv4=str(row["lan_ipv4"]) if row["lan_ipv4"] is not None else None,
            lan_prefix=int(row["lan_prefix"]) if row["lan_prefix"] is not None else None,
            lan_cidr=str(row["lan_cidr"]) if row["lan_cidr"] is not None else None,
            network_ssid=str(row["network_ssid"]) if row["network_ssid"] is not None else None,
            hub_virtual_ipv4=str(row["hub_virtual_ipv4"]),
            tunnel_enabled=bool(row["tunnel_enabled"]),
            registered_at_ms=int(row["registered_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
            last_seen_at_ms=int(row["last_seen_at_ms"]),
            offline_at_ms=int(row["offline_at_ms"]) if row["offline_at_ms"] is not None else None,
            unregistered_at_ms=(
                int(row["unregistered_at_ms"]) if row["unregistered_at_ms"] is not None else None
            ),
        )

    @staticmethod
    def _row_to_tunnel_session(row: sqlite3.Row) -> TunnelSessionRecord:
        status_val: Literal["active", "closed"] = (
            "active" if str(row["status"]) == "active" else "closed"
        )
        return TunnelSessionRecord(
            session_id=str(row["session_id"]),
            node_id=str(row["node_id"]),
            stream_id=int(row["stream_id"]),
            service_type=int(row["service_type"]),
            device_lan_ipv4=str(row["device_lan_ipv4"]),
            device_lan_prefix=int(row["device_lan_prefix"]),
            hub_virtual_ipv4=str(row["hub_virtual_ipv4"]),
            status=status_val,
            keepalive_interval_s=int(row["keepalive_interval_s"]),
            half_open_timeout_s=int(row["half_open_timeout_s"]),
            max_batch_bytes=int(row["max_batch_bytes"]),
            rx_packets=int(row["rx_packets"]),
            tx_packets=int(row["tx_packets"]),
            rx_bytes=int(row["rx_bytes"]),
            tx_bytes=int(row["tx_bytes"]),
            rejected_packets=int(row["rejected_packets"]),
            opened_at_ms=int(row["opened_at_ms"]),
            last_activity_at_ms=int(row["last_activity_at_ms"]),
            closed_at_ms=int(row["closed_at_ms"]) if row["closed_at_ms"] is not None else None,
            close_reason=str(row["close_reason"]) if row["close_reason"] is not None else None,
        )

    @staticmethod
    def _normalize_registration(
        registration: DeviceRegistrationInput | Mapping[str, Any],
        *,
        protocol: DeviceProtocol | str | None = None,
    ) -> DeviceRegistrationInput:
        if isinstance(registration, DeviceRegistrationInput):
            return registration
        if not isinstance(registration, Mapping):
            raise RegistryValidationError(
                RegistryErrorCode.INVALID_NODE_ID,
                "设备注册入参必须为 DeviceRegistrationInput 或映射对象",
            )
        resolved_proto: DeviceProtocol = DeviceProtocol.BBP_LITE
        if protocol is not None:
            resolved_proto = (
                protocol if isinstance(protocol, DeviceProtocol) else DeviceProtocol(str(protocol))
            )
        reg = DeviceRegistrationInput.from_bbp_manifest(registration)
        if resolved_proto != reg.protocol:
            reg = reg.model_copy(update={"protocol": resolved_proto})
        return reg

    def _fetch_device_in_conn(self, conn: sqlite3.Connection, node_id: str) -> DeviceRecord | None:
        row = conn.execute("SELECT * FROM devices WHERE node_id = ?", (node_id,)).fetchone()
        return self._row_to_device_record(row) if row is not None else None

    def register_or_update(
        self,
        registration: DeviceRegistrationInput | Mapping[str, Any],
        *,
        protocol: DeviceProtocol | str | None = None,
    ) -> DeviceRecord:
        """校验并原子写入或平滑重连更新设备记录（严禁在校验失败时损坏已有记录）。"""
        # 事务前执行全量字段与字节边界校验
        reg = self._normalize_registration(registration, protocol=protocol)
        now = _now_ms()

        screen_json = _json_dumps(reg.screen.model_dump(mode="json"))
        audio_json = (
            _json_dumps(reg.audio.model_dump(mode="json")) if reg.audio is not None else None
        )
        sensors_json = _json_dumps(list(reg.sensors))
        caps_json = _json_dumps(reg.capabilities.model_dump(mode="json"))
        commands_json = _json_dumps(reg.commands_v2)
        meta_json = _json_dumps(reg.extra_metadata)
        allowed_bots_json = _json_dumps(list(reg.allowed_bots))

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                # 重连时同步关闭该节点此前遗留的活跃隧道会话
                conn.execute(
                    """
                    UPDATE tunnel_sessions
                    SET status = 'closed', closed_at_ms = ?, close_reason = 'reconnected'
                    WHERE node_id = ? AND status = 'active'
                    """,
                    (now, reg.node_id),
                )
                conn.execute(
                    """
                    INSERT INTO devices (
                        node_id, protocol, display_name, platform, firmware_version,
                        device_family, model_id, model_name, is_wakeup_supported,
                        online, unregistered, active_bot_id, allowed_bots_json,
                        allowed_bots_restricted,
                        dnd_active, has_camera, camera_authorized, battery_pct,
                        screen_json, audio_json, sensors_json, capabilities_json,
                        commands_v2_json, guide_markdown, metadata_json,
                        lan_ipv4, lan_prefix, lan_cidr, network_ssid,
                        hub_virtual_ipv4, tunnel_enabled,
                        registered_at_ms, updated_at_ms, last_seen_at_ms,
                        offline_at_ms, unregistered_at_ms
                    ) VALUES (
                        ?, ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        1, 0, ?, ?,
                        ?,
                        0, ?, 0, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?,
                        ?, ?, ?,
                        NULL, NULL
                    )
                    ON CONFLICT(node_id) DO UPDATE SET
                        protocol = excluded.protocol,
                        display_name = excluded.display_name,
                        platform = excluded.platform,
                        firmware_version = excluded.firmware_version,
                        device_family = excluded.device_family,
                        model_id = excluded.model_id,
                        model_name = COALESCE(excluded.model_name, devices.model_name),
                        is_wakeup_supported = excluded.is_wakeup_supported,
                        online = 1,
                        unregistered = 0,
                        active_bot_id = COALESCE(excluded.active_bot_id, devices.active_bot_id),
                        allowed_bots_json = CASE
                            WHEN ? THEN excluded.allowed_bots_json
                            ELSE devices.allowed_bots_json
                        END,
                        allowed_bots_restricted = CASE
                            WHEN ? THEN excluded.allowed_bots_restricted
                            ELSE devices.allowed_bots_restricted
                        END,
                        has_camera = excluded.has_camera,
                        battery_pct = COALESCE(excluded.battery_pct, devices.battery_pct),
                        screen_json = excluded.screen_json,
                        audio_json = COALESCE(excluded.audio_json, devices.audio_json),
                        sensors_json = excluded.sensors_json,
                        capabilities_json = excluded.capabilities_json,
                        commands_v2_json = excluded.commands_v2_json,
                        guide_markdown = COALESCE(excluded.guide_markdown, devices.guide_markdown),
                        metadata_json = excluded.metadata_json,
                        lan_ipv4 = excluded.lan_ipv4,
                        lan_prefix = excluded.lan_prefix,
                        lan_cidr = excluded.lan_cidr,
                        network_ssid = excluded.network_ssid,
                        tunnel_enabled = excluded.tunnel_enabled,
                        updated_at_ms = excluded.updated_at_ms,
                        last_seen_at_ms = excluded.last_seen_at_ms,
                        offline_at_ms = NULL,
                        unregistered_at_ms = NULL
                    """,
                    (
                        reg.node_id,
                        str(reg.protocol),
                        reg.display_name,
                        reg.platform,
                        reg.firmware_version,
                        reg.device_family,
                        reg.model_id,
                        reg.model_name,
                        1 if reg.is_wakeup_supported else 0,
                        reg.active_bot_id,
                        allowed_bots_json,
                        1 if (reg.allowed_bots_restricted or bool(reg.allowed_bots)) else 0,
                        1 if reg.has_camera else 0,
                        reg.battery_pct,
                        screen_json,
                        audio_json,
                        sensors_json,
                        caps_json,
                        commands_json,
                        reg.guide,
                        meta_json,
                        reg.lan_ipv4,
                        reg.lan_prefix,
                        reg.lan_cidr,
                        reg.network_ssid,
                        TUNNEL_HUB_VIRTUAL_IPV4,
                        1 if reg.tunnel_enabled else 0,
                        now,
                        now,
                        now,
                        1 if reg.allowed_bots_explicit else 0,
                        1 if reg.allowed_bots_explicit else 0,
                    ),
                )
                record = self._fetch_device_in_conn(conn, reg.node_id)
                if (
                    record is not None
                    and (record.allowed_bots or record.allowed_bots_restricted)
                    and record.active_bot_id not in record.allowed_bots
                ):
                    safe_active = record.allowed_bots[0] if record.allowed_bots else None
                    conn.execute(
                        "UPDATE devices SET active_bot_id = ?, updated_at_ms = ? WHERE node_id = ?",
                        (safe_active, now, reg.node_id),
                    )
                    record = self._fetch_device_in_conn(conn, reg.node_id)
                conn.execute("COMMIT;")
            except RegistryError:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            except sqlite3.Error as exc:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise RegistryError(
                    RegistryErrorCode.REGISTRY_STORAGE_ERROR,
                    f"写入设备注册表失败: {exc}",
                    node_id=reg.node_id,
                ) from exc
            finally:
                conn.close()

        assert record is not None
        self._record_audit_safe(
            command="registry.register",
            params={
                "node_id": record.node_id,
                "protocol": str(record.protocol),
                "model_id": record.model_id,
                "tunnel_enabled": record.tunnel_enabled,
            },
            final="allow",
            reason=f"设备 {record.node_id} 完成注册或平滑重连更新",
        )
        return record

    def update_device_guide(
        self,
        node_id: str,
        guide: str,
        *,
        capabilities: Mapping[str, Any] | None = None,
        format: str = "markdown",
    ) -> DeviceRecord:
        """异步补充更新 device.guide 与可选结构化能力（超 4096 UTF-8 B 事务前直接拒收）。"""
        clean_node = validate_node_id(node_id)
        if format != "markdown":
            raise RegistryValidationError(
                RegistryErrorCode.INVALID_GUIDE,
                f"device.guide format 必须为 markdown，实际为 {format!r}",
                field="format",
                node_id=clean_node,
            )
        clean_guide = validate_guide_bytes(guide, required=True)
        parsed_caps: tuple[DeviceCapabilities, ScreenSpec, tuple[str, ...], bool] | None = None
        if capabilities is not None:
            parsed_caps = extract_capabilities_and_views(capabilities)

        now = _now_ms()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                existing = self._fetch_device_in_conn(conn, clean_node)
                if existing is None:
                    raise RegistryError(
                        RegistryErrorCode.DEVICE_NOT_FOUND,
                        f"设备 {clean_node} 不存在",
                        node_id=clean_node,
                    )

                next_caps = existing.capabilities
                next_screen = existing.screen
                next_sensors = existing.sensors
                next_has_camera = existing.has_camera

                if parsed_caps is not None:
                    new_caps, new_screen, new_sensors, new_cam = parsed_caps
                    next_caps = new_caps
                    if new_caps.board is not None or new_screen.has_screen:
                        next_screen = new_screen
                    if new_sensors:
                        next_sensors = new_sensors
                    if new_cam:
                        next_has_camera = True

                conn.execute(
                    """
                    UPDATE devices
                    SET guide_markdown = ?,
                        capabilities_json = ?,
                        screen_json = ?,
                        sensors_json = ?,
                        has_camera = ?,
                        updated_at_ms = ?,
                        last_seen_at_ms = ?
                    WHERE node_id = ?
                    """,
                    (
                        clean_guide,
                        _json_dumps(next_caps.model_dump(mode="json")),
                        _json_dumps(next_screen.model_dump(mode="json")),
                        _json_dumps(list(next_sensors)),
                        1 if next_has_camera else 0,
                        now,
                        now,
                        clean_node,
                    ),
                )
                updated = self._fetch_device_in_conn(conn, clean_node)
                conn.execute("COMMIT;")
            except RegistryError:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            except sqlite3.Error as exc:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise RegistryError(
                    RegistryErrorCode.REGISTRY_STORAGE_ERROR,
                    f"更新 device.guide 失败: {exc}",
                    node_id=clean_node,
                ) from exc
            finally:
                conn.close()

        assert updated is not None
        return updated

    def update_telemetry(
        self,
        node_id: str,
        *,
        battery_pct: int | None = None,
        battery_mv: int | None = None,
        charging: bool | None = None,
        usb_present: bool | None = None,
        battery_present: bool | None = None,
        screen_locked: bool | None = None,
        sensors: Sequence[str] | None = None,
    ) -> DeviceRecord:
        """更新设备心跳时间戳、电量/电源遥测、锁屏状态或传感器列表。"""
        clean_node = validate_node_id(node_id)
        validated_battery = (
            validate_battery_pct(battery_pct) if battery_pct is not None else None
        )
        validated_mv: int | None = None
        if battery_mv is not None:
            if isinstance(battery_mv, bool) or not isinstance(battery_mv, int) or battery_mv < 0:
                raise RegistryValidationError(
                    RegistryErrorCode.INVALID_BATTERY_PCT,
                    f"battery_mv 必须为非负整数: {battery_mv!r}",
                    field="battery_mv",
                )
            validated_mv = battery_mv
        validated_sensors = normalize_sensors(sensors) if sensors is not None else None
        now = _now_ms()

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                existing = self._fetch_device_in_conn(conn, clean_node)
                if existing is None:
                    raise RegistryError(
                        RegistryErrorCode.DEVICE_NOT_FOUND,
                        f"设备 {clean_node} 不存在",
                        node_id=clean_node,
                    )
                next_battery = (
                    validated_battery if validated_battery is not None else existing.battery_pct
                )
                next_mv = validated_mv if validated_mv is not None else existing.battery_mv
                next_charging = (
                    charging if isinstance(charging, bool) else existing.charging
                )
                next_usb = (
                    usb_present if isinstance(usb_present, bool) else existing.usb_present
                )
                next_bat_present = (
                    battery_present
                    if isinstance(battery_present, bool)
                    else existing.battery_present
                )
                next_locked = (
                    screen_locked
                    if isinstance(screen_locked, bool)
                    else existing.screen_locked
                )
                next_sensors = (
                    validated_sensors if validated_sensors is not None else existing.sensors
                )
                conn.execute(
                    """
                    UPDATE devices
                    SET battery_pct = ?,
                        battery_mv = ?,
                        charging = ?,
                        usb_present = ?,
                        battery_present = ?,
                        screen_locked = ?,
                        sensors_json = ?,
                        updated_at_ms = ?,
                        last_seen_at_ms = ?
                    WHERE node_id = ?
                    """,
                    (
                        next_battery,
                        next_mv,
                        (1 if next_charging else 0) if next_charging is not None else None,
                        (1 if next_usb else 0) if next_usb is not None else None,
                        (
                            (1 if next_bat_present else 0)
                            if next_bat_present is not None
                            else None
                        ),
                        1 if next_locked else 0,
                        _json_dumps(list(next_sensors)),
                        now,
                        now,
                        clean_node,
                    ),
                )
                updated = self._fetch_device_in_conn(conn, clean_node)
                conn.execute("COMMIT;")
            except RegistryError:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            except sqlite3.Error as exc:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise RegistryError(
                    RegistryErrorCode.REGISTRY_STORAGE_ERROR,
                    f"更新设备遥测信息失败: {exc}",
                    node_id=clean_node,
                ) from exc
            finally:
                conn.close()

        assert updated is not None
        return updated

    def set_screen_locked(self, node_id: str, locked: bool) -> DeviceRecord:
        """更新设备锁屏/休眠保护态（锁屏时策略引擎将强制拒绝拍照）。"""
        if not isinstance(locked, bool):
            raise RegistryValidationError(
                RegistryErrorCode.INVALID_CAPABILITIES,
                "locked 必须为布尔值",
                field="screen_locked",
            )
        return self.update_telemetry(node_id, screen_locked=locked)

    def get_device(self, node_id: str) -> DeviceRecord | None:
        """按 node_id 查询内部完整设备记录（不存在或格式非法返回 None）。"""
        clean_node = validate_node_id_silent(node_id)
        if clean_node is None:
            return None
        with self._lock:
            conn = self._connect()
            try:
                return self._fetch_device_in_conn(conn, clean_node)
            except sqlite3.Error as exc:
                raise RegistryError(
                    RegistryErrorCode.REGISTRY_STORAGE_ERROR,
                    f"查询设备失败: {exc}",
                    node_id=clean_node,
                ) from exc
            finally:
                conn.close()

    def list_devices(
        self,
        *,
        include_offline: bool = False,
        include_guide: bool = False,
        bot_id: str | None = None,
    ) -> list[DevicePublicSummary]:
        """返回严格符合 botbod_list_devices 封闭 Schema 的脱敏公共设备摘要列表。"""
        with self._lock:
            conn = self._connect()
            try:
                if include_offline:
                    rows = conn.execute(
                        "SELECT * FROM devices ORDER BY registered_at_ms ASC, node_id ASC"
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT * FROM devices
                        WHERE online = 1 AND unregistered = 0
                        ORDER BY registered_at_ms ASC, node_id ASC
                        """
                    ).fetchall()
                records = [self._row_to_device_record(r) for r in rows]
            except sqlite3.Error as exc:
                raise RegistryError(
                    RegistryErrorCode.REGISTRY_STORAGE_ERROR,
                    f"列出设备列表失败: {exc}",
                ) from exc
            finally:
                conn.close()

        summaries: list[DevicePublicSummary] = []
        for rec in records:
            if (
                bot_id is not None
                and (rec.allowed_bots or rec.allowed_bots_restricted)
                and bot_id not in rec.allowed_bots
            ):
                continue
            summaries.append(
                rec.to_public_summary(
                    include_guide=include_guide,
                    global_dnd_enabled=self._config.dnd_enabled,
                )
            )
        return summaries

    def is_node_online(self, node_id: str) -> bool:
        """只读判断节点当前是否处于在线且未注销状态（供 ApprovalGate 注入）。"""
        clean_node = validate_node_id_silent(node_id)
        if clean_node is None:
            return False
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT online, unregistered FROM devices WHERE node_id = ?",
                    (clean_node,),
                ).fetchone()
                if row is None:
                    return False
                return bool(row["online"]) and not bool(row["unregistered"])
            except sqlite3.Error as exc:
                raise RegistryError(
                    RegistryErrorCode.REGISTRY_STORAGE_ERROR,
                    f"查询节点在线态失败: {exc}",
                    node_id=clean_node,
                ) from exc
            finally:
                conn.close()

    def get_policy_state(self, node_id: str) -> DevicePolicyState | None:
        """导出供 PolicyEngine 使用的安全策略快照。"""
        rec = self.get_device(node_id)
        return rec.to_policy_state() if rec is not None else None

    def supports_botbod_extensions(self, node_id: str) -> bool:
        """检查目标设备是否声明了 botbod.* 扩展指令。"""
        rec = self.get_device(node_id)
        return rec.supports_botbod_extensions if rec is not None else False

    def is_camera_authorized(self, node_id: str) -> bool:
        """综合持久化本地相机开关与 HubConfig.camera_authorized_nodes 判断授权态。"""
        rec = self.get_device(node_id)
        if rec is None:
            return False
        return bool(
            rec.camera_authorized
            or rec.node_id in self._config.camera_authorized_nodes
            or "*" in self._config.camera_authorized_nodes
        )

    def set_camera_authorized(self, node_id: str, enabled: bool) -> DeviceRecord:
        """修改设备本地持久化相机授权开关。"""
        clean_node = validate_node_id(node_id)
        if not isinstance(enabled, bool):
            raise RegistryValidationError(
                RegistryErrorCode.INVALID_CAPABILITIES,
                "enabled 必须为布尔值",
                field="enabled",
                node_id=clean_node,
            )
        now = _now_ms()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                existing = self._fetch_device_in_conn(conn, clean_node)
                if existing is None:
                    raise RegistryError(
                        RegistryErrorCode.DEVICE_NOT_FOUND,
                        f"设备 {clean_node} 不存在",
                        node_id=clean_node,
                    )
                conn.execute(
                    "UPDATE devices SET camera_authorized = ?, updated_at_ms = ? WHERE node_id = ?",
                    (1 if enabled else 0, now, clean_node),
                )
                updated = self._fetch_device_in_conn(conn, clean_node)
                conn.execute("COMMIT;")
            except RegistryError:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            except sqlite3.Error as exc:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise RegistryError(
                    RegistryErrorCode.REGISTRY_STORAGE_ERROR,
                    f"更新相机授权状态失败: {exc}",
                    node_id=clean_node,
                ) from exc
            finally:
                conn.close()

        assert updated is not None
        self._record_audit_safe(
            command="registry.set_camera_authorized",
            params={"node_id": clean_node, "camera_authorized": enabled},
            final="allow",
            reason=f"设备 {clean_node} 相机授权状态更新为 {enabled}",
        )
        return updated

    def set_dnd(self, node_id: str, enabled: bool) -> DeviceRecord:
        """修改设备级持久化免打扰开关。"""
        clean_node = validate_node_id(node_id)
        if not isinstance(enabled, bool):
            raise RegistryValidationError(
                RegistryErrorCode.INVALID_CAPABILITIES,
                "enabled 必须为布尔值",
                field="enabled",
                node_id=clean_node,
            )
        now = _now_ms()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                existing = self._fetch_device_in_conn(conn, clean_node)
                if existing is None:
                    raise RegistryError(
                        RegistryErrorCode.DEVICE_NOT_FOUND,
                        f"设备 {clean_node} 不存在",
                        node_id=clean_node,
                    )
                conn.execute(
                    "UPDATE devices SET dnd_active = ?, updated_at_ms = ? WHERE node_id = ?",
                    (1 if enabled else 0, now, clean_node),
                )
                updated = self._fetch_device_in_conn(conn, clean_node)
                conn.execute("COMMIT;")
            except RegistryError:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            except sqlite3.Error as exc:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise RegistryError(
                    RegistryErrorCode.REGISTRY_STORAGE_ERROR,
                    f"更新免打扰状态失败: {exc}",
                    node_id=clean_node,
                ) from exc
            finally:
                conn.close()

        assert updated is not None
        self._record_audit_safe(
            command="registry.set_dnd",
            params={"node_id": clean_node, "dnd_active": enabled},
            final="allow",
            reason=f"设备 {clean_node} 免打扰状态更新为 {enabled}",
        )
        return updated

    def set_active_bot(self, node_id: str, bot_id: str) -> DeviceRecord:
        """校验 Bot 格式与设备级 allowed_bots 白名单后更新激活 Bot。"""
        clean_node = validate_node_id(node_id)
        clean_bot = validate_bot_id(bot_id, required=True)
        assert clean_bot is not None
        now = _now_ms()

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                existing = self._fetch_device_in_conn(conn, clean_node)
                if existing is None:
                    raise RegistryError(
                        RegistryErrorCode.DEVICE_NOT_FOUND,
                        f"设备 {clean_node} 不存在",
                        node_id=clean_node,
                    )
                if (
                    (existing.allowed_bots or existing.allowed_bots_restricted)
                    and clean_bot not in existing.allowed_bots
                ):
                    raise RegistryError(
                        RegistryErrorCode.POLICY_DENIED,
                        f"Bot {clean_bot} 不在设备 {clean_node} 的 allowed_bots 白名单内",
                        field="bot_id",
                        node_id=clean_node,
                    )
                conn.execute(
                    "UPDATE devices SET active_bot_id = ?, updated_at_ms = ? WHERE node_id = ?",
                    (clean_bot, now, clean_node),
                )
                updated = self._fetch_device_in_conn(conn, clean_node)
                conn.execute("COMMIT;")
            except RegistryError:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            except sqlite3.Error as exc:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise RegistryError(
                    RegistryErrorCode.REGISTRY_STORAGE_ERROR,
                    f"切换设备 active_bot_id 失败: {exc}",
                    node_id=clean_node,
                ) from exc
            finally:
                conn.close()

        assert updated is not None
        self._record_audit_safe(
            command="registry.set_active_bot",
            params={"node_id": clean_node, "active_bot_id": clean_bot},
            final="allow",
            reason=f"设备 {clean_node} 激活 Bot 切换为 {clean_bot}",
        )
        return updated

    def set_allowed_bots(
        self,
        node_id: str,
        allowed_bots: Sequence[str] | None,
        *,
        restricted: bool | None = None,
    ) -> DeviceRecord:
        """更新设备获准连接的云端 Bot 白名单；支持显式撤权清空（禁止自动退化为全开放）。"""
        clean_node = validate_node_id(node_id)
        normalized: list[str] = []
        if allowed_bots is not None:
            if isinstance(allowed_bots, (str, bytes)):
                raise RegistryValidationError(
                    RegistryErrorCode.INVALID_BOT_ID,
                    "allowed_bots 必须为字符串列表",
                    field="allowed_bots",
                    node_id=clean_node,
                )
            seen: set[str] = set()
            for raw_bot in allowed_bots:
                bid = validate_bot_id(raw_bot, required=True)
                if bid and bid not in seen:
                    seen.add(bid)
                    normalized.append(bid)
        if restricted is None:
            # 传 None 表示取消白名单限制；传列表（含空列表 []）表示严格启用白名单限制
            effective_restricted = allowed_bots is not None
        else:
            effective_restricted = bool(restricted) or bool(normalized)
        now = _now_ms()

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                existing = self._fetch_device_in_conn(conn, clean_node)
                if existing is None:
                    raise RegistryError(
                        RegistryErrorCode.DEVICE_NOT_FOUND,
                        f"设备 {clean_node} 不存在",
                        node_id=clean_node,
                    )
                next_active = existing.active_bot_id
                if effective_restricted:
                    if next_active not in normalized:
                        next_active = normalized[0] if normalized else None
                conn.execute(
                    """
                    UPDATE devices
                    SET allowed_bots_json = ?,
                        allowed_bots_restricted = ?,
                        active_bot_id = ?,
                        updated_at_ms = ?
                    WHERE node_id = ?
                    """,
                    (
                        _json_dumps(normalized),
                        1 if effective_restricted else 0,
                        next_active,
                        now,
                        clean_node,
                    ),
                )
                updated = self._fetch_device_in_conn(conn, clean_node)
                conn.execute("COMMIT;")
            except RegistryError:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            except sqlite3.Error as exc:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise RegistryError(
                    RegistryErrorCode.REGISTRY_STORAGE_ERROR,
                    f"更新设备 allowed_bots 授权矩阵失败: {exc}",
                    node_id=clean_node,
                ) from exc
            finally:
                conn.close()

        assert updated is not None
        self._record_audit_safe(
            command="registry.set_allowed_bots",
            params={
                "node_id": clean_node,
                "allowed_bots": normalized,
                "restricted": effective_restricted,
                "active_bot_id": updated.active_bot_id,
            },
            final="allow",
            reason=(
                f"设备 {clean_node} 授权 Bot 列表更新为 {normalized} "
                f"(restricted={effective_restricted})"
            ),
        )
        return updated

    def revoke_bot_access(
        self,
        node_id: str,
        bot_id: str,
        *,
        known_bots: Sequence[str] | None = None,
    ) -> DeviceRecord:
        """撤销指定设备对某一 Bot 的访问授权，并阻止退化为全开放状态。"""
        clean_node = validate_node_id(node_id)
        clean_bot = validate_bot_id(bot_id, required=True)
        assert clean_bot is not None
        existing = self.get_device(clean_node)
        if existing is None:
            raise RegistryError(
                RegistryErrorCode.DEVICE_NOT_FOUND,
                f"设备 {clean_node} 不存在",
                node_id=clean_node,
            )
        if existing.allowed_bots or existing.allowed_bots_restricted:
            remaining = [b for b in existing.allowed_bots if b != clean_bot]
        else:
            remaining = [b for b in (known_bots or ()) if b and b != clean_bot]
        return self.set_allowed_bots(clean_node, remaining, restricted=True)

    def _mark_disconnected(
        self,
        node_id: str,
        *,
        mark_unregistered: bool,
        reason: str,
    ) -> DeviceRecord | None:
        if not isinstance(reason, str):
            raise RegistryValidationError(
                RegistryErrorCode.INVALID_CAPABILITIES,
                "reason 必须为字符串",
                field="reason",
            )
        _ensure_valid_utf8(reason, field="reason")
        clean_node = validate_node_id_silent(node_id)
        if clean_node is None:
            return None
        now = _now_ms()
        updated: DeviceRecord | None = None

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                existing = self._fetch_device_in_conn(conn, clean_node)
                if existing is None:
                    conn.execute("COMMIT;")
                    return None

                if mark_unregistered:
                    conn.execute(
                        """
                        UPDATE devices
                        SET online = 0,
                            unregistered = 1,
                            offline_at_ms = COALESCE(offline_at_ms, ?),
                            unregistered_at_ms = ?,
                            updated_at_ms = ?
                        WHERE node_id = ?
                        """,
                        (now, now, now, clean_node),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE devices
                        SET online = 0,
                            offline_at_ms = ?,
                            updated_at_ms = ?
                        WHERE node_id = ?
                        """,
                        (now, now, clean_node),
                    )
                conn.execute(
                    """
                    UPDATE tunnel_sessions
                    SET status = 'closed',
                        closed_at_ms = ?,
                        close_reason = ?
                    WHERE node_id = ? AND status = 'active'
                    """,
                    (now, reason, clean_node),
                )
                updated = self._fetch_device_in_conn(conn, clean_node)
                conn.execute("COMMIT;")
            except sqlite3.Error as exc:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise RegistryError(
                    RegistryErrorCode.REGISTRY_STORAGE_ERROR,
                    f"设备离线/注销事务失败: {exc}",
                    node_id=clean_node,
                ) from exc
            finally:
                conn.close()

        # 释放数据库与线程锁后再触发外部回调及审计，严防跨组件死锁
        if self._on_node_offline is not None:
            self._on_node_offline(clean_node, reason)

        self._record_audit_safe(
            command="registry.unregister" if mark_unregistered else "registry.set_offline",
            params={"node_id": clean_node, "reason": reason},
            final="allow",
            reason=f"设备 {clean_node} 已{'注销' if mark_unregistered else '置离线'}: {reason}",
        )
        return updated

    def set_offline(self, node_id: str, *, reason: str = "disconnected") -> DeviceRecord | None:
        """将设备置为离线态、同一事务内关闭全部活跃隧道并锁外触发断线回调。"""
        return self._mark_disconnected(node_id, mark_unregistered=False, reason=reason)

    def unregister(self, node_id: str, *, reason: str = "unpaired") -> DeviceRecord | None:
        """显式注销设备、同一事务内关闭全部活跃隧道并锁外触发断线回调。"""
        return self._mark_disconnected(node_id, mark_unregistered=True, reason=reason)

    def get_tunnel_info(self, node_id: str) -> TunnelInfo | None:
        """查询设备内部三层隧道元数据与当前活跃会话（严禁用于外部 MCP 出参）。"""
        clean_node = validate_node_id_silent(node_id)
        if clean_node is None:
            return None
        with self._lock:
            conn = self._connect()
            try:
                rec = self._fetch_device_in_conn(conn, clean_node)
                if rec is None:
                    return None
                sess_row = conn.execute(
                    """
                    SELECT * FROM tunnel_sessions
                    WHERE node_id = ? AND status = 'active'
                    ORDER BY opened_at_ms DESC
                    LIMIT 1
                    """,
                    (clean_node,),
                ).fetchone()
                active_session = (
                    self._row_to_tunnel_session(sess_row) if sess_row is not None else None
                )
            except sqlite3.Error as exc:
                raise RegistryError(
                    RegistryErrorCode.REGISTRY_STORAGE_ERROR,
                    f"查询设备隧道元数据失败: {exc}",
                    node_id=clean_node,
                ) from exc
            finally:
                conn.close()

        return TunnelInfo(
            node_id=rec.node_id,
            online=bool(rec.online and not rec.unregistered),
            tunnel_enabled=rec.tunnel_enabled,
            tunnel_ready=rec.tunnel_ready,
            lan_ipv4=rec.lan_ipv4,
            lan_prefix=rec.lan_prefix,
            lan_cidr=rec.lan_cidr,
            hub_virtual_ipv4=TUNNEL_HUB_VIRTUAL_IPV4,
            device_virtual_ipv4=TUNNEL_DEVICE_VIRTUAL_IPV4,
            virtual_subnet=TUNNEL_VIRTUAL_SUBNET,
            active_session=active_session,
        )

    def record_tunnel_session(
        self,
        node_id: str,
        stream_id: int = TUNNEL_DEFAULT_STREAM_ID,
        *,
        service_type: int = TUNNEL_SERVICE_TYPE,
        session_id: str | None = None,
    ) -> TunnelSessionRecord:
        """校验设备在线且隧道已就绪后持久化新建三层隧道会话（自动顶替旧会话）。"""
        clean_node = validate_node_id(node_id)
        if isinstance(stream_id, bool) or not isinstance(stream_id, int) or stream_id < 1:
            raise RegistryError(
                RegistryErrorCode.TUNNEL_SESSION_INVALID,
                f"tunnel stream_id 必须为 >= 1 的整数: {stream_id!r}",
                field="stream_id",
                node_id=clean_node,
            )
        if (
            isinstance(service_type, bool)
            or not isinstance(service_type, int)
            or service_type != TUNNEL_SERVICE_TYPE
        ):
            raise RegistryError(
                RegistryErrorCode.TUNNEL_SESSION_INVALID,
                f"tunnel service_type 必须为 {TUNNEL_SERVICE_TYPE}: {service_type!r}",
                field="service_type",
                node_id=clean_node,
            )
        if session_id is not None:
            if not isinstance(session_id, str):
                raise RegistryValidationError(
                    RegistryErrorCode.TUNNEL_SESSION_INVALID,
                    "tunnel session_id 必须为字符串",
                    field="session_id",
                    node_id=clean_node,
                )
            _ensure_valid_utf8(
                session_id,
                code=RegistryErrorCode.TUNNEL_SESSION_INVALID,
                field="session_id",
            )
        sid = (
            session_id.strip()
            if isinstance(session_id, str) and session_id.strip()
            else str(uuid.uuid4())
        )
        now = _now_ms()

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                rec = self._fetch_device_in_conn(conn, clean_node)
                if rec is None:
                    raise RegistryError(
                        RegistryErrorCode.DEVICE_NOT_FOUND,
                        f"设备 {clean_node} 不存在，拒绝开启隧道",
                        node_id=clean_node,
                    )
                if not rec.online or rec.unregistered:
                    raise RegistryError(
                        RegistryErrorCode.DEVICE_OFFLINE,
                        f"设备 {clean_node} 当前离线或已注销，拒绝开启隧道",
                        node_id=clean_node,
                    )
                if not rec.tunnel_ready or rec.lan_ipv4 is None or rec.lan_prefix is None:
                    raise RegistryError(
                        RegistryErrorCode.TUNNEL_NOT_READY,
                        f"设备 {clean_node} 未注册合法 lan_ipv4/lan_prefix 元数据，拒绝开启隧道",
                        node_id=clean_node,
                    )

                conn.execute(
                    """
                    UPDATE tunnel_sessions
                    SET status = 'closed',
                        closed_at_ms = ?,
                        close_reason = 'superseded'
                    WHERE node_id = ? AND status = 'active'
                    """,
                    (now, clean_node),
                )
                conn.execute(
                    """
                    INSERT INTO tunnel_sessions (
                        session_id, node_id, stream_id, service_type,
                        device_lan_ipv4, device_lan_prefix, hub_virtual_ipv4,
                        status, keepalive_interval_s, half_open_timeout_s, max_batch_bytes,
                        rx_packets, tx_packets, rx_bytes, tx_bytes, rejected_packets,
                        opened_at_ms, last_activity_at_ms, closed_at_ms, close_reason
                    ) VALUES (
                        ?, ?, ?, ?,
                        ?, ?, ?,
                        'active', ?, ?, ?,
                        0, 0, 0, 0, 0,
                        ?, ?, NULL, NULL
                    )
                    """,
                    (
                        sid,
                        clean_node,
                        stream_id,
                        service_type,
                        rec.lan_ipv4,
                        rec.lan_prefix,
                        TUNNEL_HUB_VIRTUAL_IPV4,
                        TUNNEL_KEEPALIVE_INTERVAL_S,
                        TUNNEL_HALF_OPEN_TIMEOUT_S,
                        TUNNEL_MAX_BATCH_BYTES,
                        now,
                        now,
                    ),
                )
                sess_row = conn.execute(
                    "SELECT * FROM tunnel_sessions WHERE session_id = ?",
                    (sid,),
                ).fetchone()
                conn.execute("COMMIT;")
            except RegistryError:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            except sqlite3.Error as exc:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise RegistryError(
                    RegistryErrorCode.REGISTRY_STORAGE_ERROR,
                    f"创建隧道会话失败: {exc}",
                    node_id=clean_node,
                ) from exc
            finally:
                conn.close()

        assert sess_row is not None
        session = self._row_to_tunnel_session(sess_row)
        self._record_audit_safe(
            command="registry.tunnel_open",
            params={
                "node_id": clean_node,
                "session_id": sid,
                "stream_id": stream_id,
                "service_type": service_type,
            },
            final="allow",
            reason=f"设备 {clean_node} 建立三层隧道会话 stream_id={stream_id}",
        )
        return session

    def touch_tunnel_session(
        self,
        session_id: str,
        *,
        rx_packets: int = 0,
        tx_packets: int = 0,
        rx_bytes: int = 0,
        tx_bytes: int = 0,
        rejected_packets: int = 0,
        now_ms: int | None = None,
    ) -> TunnelSessionRecord | None:
        """刷新隧道会话活跃时间并累加流量/拦截包计数，超过半开超时则自动关闭。"""
        if not isinstance(session_id, str) or not session_id.strip():
            return None
        sid = session_id.strip()
        try:
            sid.encode("utf-8")
        except UnicodeEncodeError:
            return None
        ts_ms = _now_ms() if now_ms is None else int(now_ms)

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                row = conn.execute(
                    "SELECT * FROM tunnel_sessions WHERE session_id = ?",
                    (sid,),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT;")
                    return None
                if str(row["status"]) != "active":
                    session = self._row_to_tunnel_session(row)
                    conn.execute("COMMIT;")
                    return session

                last_act = int(row["last_activity_at_ms"])
                timeout_ms = int(row["half_open_timeout_s"]) * 1000
                if ts_ms - last_act > timeout_ms:
                    conn.execute(
                        """
                        UPDATE tunnel_sessions
                        SET status = 'closed',
                            closed_at_ms = ?,
                            close_reason = 'half_open_timeout'
                        WHERE session_id = ?
                        """,
                        (ts_ms, sid),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE tunnel_sessions
                        SET rx_packets = rx_packets + ?,
                            tx_packets = tx_packets + ?,
                            rx_bytes = rx_bytes + ?,
                            tx_bytes = tx_bytes + ?,
                            rejected_packets = rejected_packets + ?,
                            last_activity_at_ms = ?
                        WHERE session_id = ?
                        """,
                        (
                            max(0, int(rx_packets)),
                            max(0, int(tx_packets)),
                            max(0, int(rx_bytes)),
                            max(0, int(tx_bytes)),
                            max(0, int(rejected_packets)),
                            ts_ms,
                            sid,
                        ),
                    )
                updated_row = conn.execute(
                    "SELECT * FROM tunnel_sessions WHERE session_id = ?",
                    (sid,),
                ).fetchone()
                conn.execute("COMMIT;")
            except sqlite3.Error as exc:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise RegistryError(
                    RegistryErrorCode.REGISTRY_STORAGE_ERROR,
                    f"更新隧道会话状态失败: {exc}",
                ) from exc
            finally:
                conn.close()

        return self._row_to_tunnel_session(updated_row) if updated_row is not None else None

    def close_tunnel_session(
        self,
        session_id: str,
        *,
        reason: str = "closed",
    ) -> TunnelSessionRecord | None:
        """显式关闭或复位指定隧道会话。"""
        if not isinstance(reason, str):
            raise RegistryValidationError(
                RegistryErrorCode.TUNNEL_SESSION_INVALID,
                "reason 必须为字符串",
                field="reason",
            )
        _ensure_valid_utf8(
            reason,
            code=RegistryErrorCode.TUNNEL_SESSION_INVALID,
            field="reason",
        )
        if not isinstance(session_id, str) or not session_id.strip():
            return None
        sid = session_id.strip()
        try:
            sid.encode("utf-8")
        except UnicodeEncodeError:
            return None
        now = _now_ms()

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                row = conn.execute(
                    "SELECT * FROM tunnel_sessions WHERE session_id = ?",
                    (sid,),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT;")
                    return None
                if str(row["status"]) == "active":
                    conn.execute(
                        """
                        UPDATE tunnel_sessions
                        SET status = 'closed',
                            closed_at_ms = ?,
                            close_reason = ?
                        WHERE session_id = ?
                        """,
                        (now, reason, sid),
                    )
                updated_row = conn.execute(
                    "SELECT * FROM tunnel_sessions WHERE session_id = ?",
                    (sid,),
                ).fetchone()
                conn.execute("COMMIT;")
            except sqlite3.Error as exc:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise RegistryError(
                    RegistryErrorCode.REGISTRY_STORAGE_ERROR,
                    f"关闭隧道会话失败: {exc}",
                ) from exc
            finally:
                conn.close()

        return self._row_to_tunnel_session(updated_row) if updated_row is not None else None

    def validate_tunnel_packet_addrs(
        self,
        node_id: str,
        packet: bytes | bytearray | memoryview,
        *,
        direction: Literal["uplink", "downlink"],
    ) -> TunnelPacketCheckResult:
        """结合节点已注册局域网段校验三层隧道上下行 IPv4 数据包合法性。"""
        clean_node = validate_node_id(node_id)
        rec = self.get_device(clean_node)
        if rec is None:
            raise RegistryError(
                RegistryErrorCode.DEVICE_NOT_FOUND,
                f"设备 {clean_node} 不存在",
                node_id=clean_node,
            )
        if not rec.online or rec.unregistered:
            raise RegistryError(
                RegistryErrorCode.DEVICE_OFFLINE,
                f"设备 {clean_node} 当前离线或已注销",
                node_id=clean_node,
            )
        if not rec.tunnel_ready or rec.lan_ipv4 is None or rec.lan_prefix is None:
            raise RegistryError(
                RegistryErrorCode.TUNNEL_NOT_READY,
                f"设备 {clean_node} 未配置合法隧道子网元数据",
                node_id=clean_node,
            )
        return validate_tunnel_ipv4_packet(
            lan_ipv4=rec.lan_ipv4,
            lan_prefix=rec.lan_prefix,
            packet=packet,
            direction=direction,
        )

    async def aregister_or_update(
        self,
        registration: DeviceRegistrationInput | Mapping[str, Any],
        *,
        protocol: DeviceProtocol | str | None = None,
    ) -> DeviceRecord:
        """异步安全注册或更新设备。"""
        return await asyncio.to_thread(
            self.register_or_update, registration, protocol=protocol
        )

    async def aget_device(self, node_id: str) -> DeviceRecord | None:
        """异步查询完整设备记录。"""
        return await asyncio.to_thread(self.get_device, node_id)

    async def alist_devices(
        self,
        *,
        include_offline: bool = False,
        include_guide: bool = False,
        bot_id: str | None = None,
    ) -> list[DevicePublicSummary]:
        """异步返回脱敏公共设备摘要列表。"""
        return await asyncio.to_thread(
            self.list_devices,
            include_offline=include_offline,
            include_guide=include_guide,
            bot_id=bot_id,
        )

    async def aset_offline(
        self, node_id: str, *, reason: str = "disconnected"
    ) -> DeviceRecord | None:
        """异步将设备置离线并关闭活跃隧道。"""
        return await asyncio.to_thread(self.set_offline, node_id, reason=reason)

    async def aunregister(
        self, node_id: str, *, reason: str = "unpaired"
    ) -> DeviceRecord | None:
        """异步显式注销设备并关闭活跃隧道。"""
        return await asyncio.to_thread(self.unregister, node_id, reason=reason)
