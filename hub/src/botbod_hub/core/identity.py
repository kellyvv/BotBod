"""BotBod 伙伴主体身份与设备授权映射管理。

在既有设备隔离之上提供伙伴连续身份（名称、个性、声线、免打扰时段与主动陪伴开关），
换角色形象只换表演，换智能体只换处理者；严禁仅凭伙伴编号越权读取其他设备的原始对话历史。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from botbod_hub.core.errors import CoreError, CoreErrorCode, sanitize_core_text
from botbod_hub.storage.sqlite import UnifiedStorage

DEFAULT_COMPANION_ID = "default"
DEFAULT_OWNER_ID = "default"


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclass(frozen=True, slots=True)
class CompanionProfile:
    """用户所属的唯一智能伙伴身份配置。"""

    companion_id: str
    owner_id: str
    display_name: str
    persona_style: str
    voice_pref: str
    active_avatar_pack: str
    proactive_enabled: bool
    quiet_start_hour: int | None
    quiet_end_hour: int | None
    created_at_ms: int
    updated_at_ms: int

    def is_quiet_hour(self, hour_24: int) -> bool:
        """判断给定 24 小时制整点是否落入用户确认的静默时段（支持跨午夜，如 22..7）。"""
        if self.quiet_start_hour is None or self.quiet_end_hour is None:
            return False
        h = int(hour_24) % 24
        start = int(self.quiet_start_hour) % 24
        end = int(self.quiet_end_hour) % 24
        if start == end:
            return False
        if start < end:
            return start <= h < end
        return h >= start or h < end

    def to_dict(self) -> dict[str, Any]:
        return {
            "companion_id": self.companion_id,
            "owner_id": self.owner_id,
            "display_name": self.display_name,
            "persona_style": self.persona_style,
            "voice_pref": self.voice_pref,
            "active_avatar_pack": self.active_avatar_pack,
            "proactive_enabled": self.proactive_enabled,
            "quiet_start_hour": self.quiet_start_hour,
            "quiet_end_hour": self.quiet_end_hour,
            "created_at_ms": self.created_at_ms,
            "updated_at_ms": self.updated_at_ms,
        }


@dataclass(frozen=True, slots=True)
class CompanionDeviceGrant:
    """伙伴主体在单台终端上的细粒度能力授权。"""

    companion_id: str
    node_id: str
    can_speak: bool
    can_display: bool
    can_approve: bool
    can_handoff: bool
    updated_at_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "companion_id": self.companion_id,
            "node_id": self.node_id,
            "can_speak": self.can_speak,
            "can_display": self.can_display,
            "can_approve": self.can_approve,
            "can_handoff": self.can_handoff,
            "updated_at_ms": self.updated_at_ms,
        }


class CompanionIdentityManager:
    """管理伙伴身份配置与设备权限映射，保证跨设备权限边界不穿透。"""

    def __init__(self, storage: UnifiedStorage) -> None:
        self._storage = storage
        self.ensure_default_profile()

    @staticmethod
    def _row_to_profile(row: Any) -> CompanionProfile:
        return CompanionProfile(
            companion_id=str(row["companion_id"]),
            owner_id=str(row["owner_id"]),
            display_name=str(row["display_name"]),
            persona_style=str(row["persona_style"]),
            voice_pref=str(row["voice_pref"]),
            active_avatar_pack=str(row["active_avatar_pack"]),
            proactive_enabled=bool(row["proactive_enabled"]),
            quiet_start_hour=(
                int(row["quiet_start_hour"]) if row["quiet_start_hour"] is not None else None
            ),
            quiet_end_hour=(
                int(row["quiet_end_hour"]) if row["quiet_end_hour"] is not None else None
            ),
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
        )

    def ensure_default_profile(self) -> CompanionProfile:
        now = _now_ms()
        with self._storage.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM companion_profiles WHERE companion_id = ?",
                (DEFAULT_COMPANION_ID,),
            ).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO companion_profiles (
                        companion_id, owner_id, display_name, persona_style,
                        voice_pref, active_avatar_pack, proactive_enabled,
                        quiet_start_hour, quiet_end_hour, created_at_ms, updated_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        DEFAULT_COMPANION_ID,
                        DEFAULT_OWNER_ID,
                        "BotBod 伙伴",
                        "克制、简洁、有依据",
                        "auto",
                        "starling-fluff",
                        1,
                        None,
                        None,
                        now,
                        now,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM companion_profiles WHERE companion_id = ?",
                    (DEFAULT_COMPANION_ID,),
                ).fetchone()
            assert row is not None
            return self._row_to_profile(row)

    def get_profile(self, companion_id: str = DEFAULT_COMPANION_ID) -> CompanionProfile:
        cid = sanitize_core_text(companion_id or DEFAULT_COMPANION_ID, max_chars=64)
        with self._storage.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM companion_profiles WHERE companion_id = ?",
                (cid,),
            ).fetchone()
        if row is None:
            if cid == DEFAULT_COMPANION_ID:
                return self.ensure_default_profile()
            raise CoreError(
                CoreErrorCode.INVALID_ARGUMENT,
                f"伙伴主体不存在: {cid}",
                http_status=404,
            )
        return self._row_to_profile(row)

    def upsert_profile(
        self,
        *,
        companion_id: str = DEFAULT_COMPANION_ID,
        owner_id: str = DEFAULT_OWNER_ID,
        display_name: str | None = None,
        persona_style: str | None = None,
        voice_pref: str | None = None,
        active_avatar_pack: str | None = None,
        proactive_enabled: bool | None = None,
        quiet_start_hour: int | None = None,
        quiet_end_hour: int | None = None,
        clear_quiet_hours: bool = False,
    ) -> CompanionProfile:
        cid = sanitize_core_text(companion_id or DEFAULT_COMPANION_ID, max_chars=64)
        if quiet_start_hour is not None and not (0 <= int(quiet_start_hour) <= 23):
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "静默开始小时须在 0..23 之间")
        if quiet_end_hour is not None and not (0 <= int(quiet_end_hour) <= 23):
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "静默结束小时须在 0..23 之间")

        now = _now_ms()
        with self._storage.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM companion_profiles WHERE companion_id = ?",
                (cid,),
            ).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO companion_profiles (
                        companion_id, owner_id, display_name, persona_style,
                        voice_pref, active_avatar_pack, proactive_enabled,
                        quiet_start_hour, quiet_end_hour, created_at_ms, updated_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cid,
                        sanitize_core_text(owner_id or DEFAULT_OWNER_ID, max_chars=64),
                        sanitize_core_text(display_name or "BotBod 伙伴", max_chars=64),
                        sanitize_core_text(persona_style or "", max_chars=256),
                        sanitize_core_text(voice_pref or "auto", max_chars=64),
                        sanitize_core_text(active_avatar_pack or "starling-fluff", max_chars=64),
                        1 if proactive_enabled is None else (1 if proactive_enabled else 0),
                        None if clear_quiet_hours else quiet_start_hour,
                        None if clear_quiet_hours else quiet_end_hour,
                        now,
                        now,
                    ),
                )
            else:
                cur = self._row_to_profile(row)
                next_q_start = (
                    None
                    if clear_quiet_hours
                    else (
                        cur.quiet_start_hour
                        if quiet_start_hour is None
                        else int(quiet_start_hour)
                    )
                )
                next_q_end = (
                    None
                    if clear_quiet_hours
                    else (cur.quiet_end_hour if quiet_end_hour is None else int(quiet_end_hour))
                )
                conn.execute(
                    """
                    UPDATE companion_profiles
                    SET display_name = ?, persona_style = ?, voice_pref = ?,
                        active_avatar_pack = ?, proactive_enabled = ?,
                        quiet_start_hour = ?, quiet_end_hour = ?, updated_at_ms = ?
                    WHERE companion_id = ?
                    """,
                    (
                        sanitize_core_text(display_name, max_chars=64)
                        if display_name is not None
                        else cur.display_name,
                        sanitize_core_text(persona_style, max_chars=256)
                        if persona_style is not None
                        else cur.persona_style,
                        sanitize_core_text(voice_pref, max_chars=64)
                        if voice_pref is not None
                        else cur.voice_pref,
                        sanitize_core_text(active_avatar_pack, max_chars=64)
                        if active_avatar_pack is not None
                        else cur.active_avatar_pack,
                        (1 if proactive_enabled else 0)
                        if proactive_enabled is not None
                        else (1 if cur.proactive_enabled else 0),
                        next_q_start,
                        next_q_end,
                        now,
                        cid,
                    ),
                )
            updated = conn.execute(
                "SELECT * FROM companion_profiles WHERE companion_id = ?",
                (cid,),
            ).fetchone()
            assert updated is not None
            return self._row_to_profile(updated)

    def set_device_grant(
        self,
        *,
        node_id: str,
        companion_id: str = DEFAULT_COMPANION_ID,
        can_speak: bool = True,
        can_display: bool = True,
        can_approve: bool = True,
        can_handoff: bool = True,
    ) -> CompanionDeviceGrant:
        cid = sanitize_core_text(companion_id or DEFAULT_COMPANION_ID, max_chars=64)
        nid = sanitize_core_text(node_id, max_chars=128)
        if not nid:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "node_id 不能为空")
        now = _now_ms()
        with self._storage.transaction() as conn:
            conn.execute(
                """
                INSERT INTO companion_device_grants (
                    companion_id, node_id, can_speak, can_display,
                    can_approve, can_handoff, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(companion_id, node_id) DO UPDATE SET
                    can_speak = excluded.can_speak,
                    can_display = excluded.can_display,
                    can_approve = excluded.can_approve,
                    can_handoff = excluded.can_handoff,
                    updated_at_ms = excluded.updated_at_ms
                """,
                (
                    cid,
                    nid,
                    1 if can_speak else 0,
                    1 if can_display else 0,
                    1 if can_approve else 0,
                    1 if can_handoff else 0,
                    now,
                ),
            )
        return CompanionDeviceGrant(
            companion_id=cid,
            node_id=nid,
            can_speak=can_speak,
            can_display=can_display,
            can_approve=can_approve,
            can_handoff=can_handoff,
            updated_at_ms=now,
        )

    def get_device_grant(
        self,
        node_id: str,
        *,
        companion_id: str = DEFAULT_COMPANION_ID,
    ) -> CompanionDeviceGrant | None:
        with self._storage.read_conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM companion_device_grants
                WHERE companion_id = ? AND node_id = ?
                """,
                (companion_id, node_id),
            ).fetchone()
        if row is None:
            return None
        return CompanionDeviceGrant(
            companion_id=str(row["companion_id"]),
            node_id=str(row["node_id"]),
            can_speak=bool(row["can_speak"]),
            can_display=bool(row["can_display"]),
            can_approve=bool(row["can_approve"]),
            can_handoff=bool(row["can_handoff"]),
            updated_at_ms=int(row["updated_at_ms"]),
        )

    def list_device_grants(
        self, *, companion_id: str = DEFAULT_COMPANION_ID
    ) -> list[CompanionDeviceGrant]:
        with self._storage.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM companion_device_grants
                WHERE companion_id = ?
                ORDER BY node_id ASC
                """,
                (companion_id,),
            ).fetchall()
        return [
            CompanionDeviceGrant(
                companion_id=str(r["companion_id"]),
                node_id=str(r["node_id"]),
                can_speak=bool(r["can_speak"]),
                can_display=bool(r["can_display"]),
                can_approve=bool(r["can_approve"]),
                can_handoff=bool(r["can_handoff"]),
                updated_at_ms=int(r["updated_at_ms"]),
            )
            for r in rows
        ]

    def can_read_device_history(
        self,
        *,
        requester_node_id: str,
        target_node_id: str,
        explicit_cross_device_grant: bool = False,
        companion_id: str = DEFAULT_COMPANION_ID,
    ) -> bool:
        """铁律：禁止仅凭伙伴编号读取其他设备的原始会话历史，跨端必须同时具备显式授权与持久化设备授权记录。"""
        req_node = str(requester_node_id or "").strip()
        tgt_node = str(target_node_id or "").strip()
        if not req_node or not tgt_node:
            return False
        if req_node == tgt_node:
            return True
        if not explicit_cross_device_grant:
            return False
        target_grant = self.get_device_grant(tgt_node, companion_id=companion_id)
        if target_grant is None or not target_grant.can_handoff:
            return False
        requester_grant = self.get_device_grant(req_node, companion_id=companion_id)
        if requester_grant is None or not requester_grant.can_handoff:
            return False
        return True


__all__ = [
    "CompanionDeviceGrant",
    "CompanionIdentityManager",
    "CompanionProfile",
    "DEFAULT_COMPANION_ID",
    "DEFAULT_OWNER_ID",
]
