"""BotBod 品牌中立全身一体化 60 FPS 衣橱域模型、持久化衣橱库、自动穿搭规则与语音换装意图解析。"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from botbod_hub.i18n import normalize_lang, pick_text, t

# 硬件 bb_media 分区硬上限（19 MiB）与 BBDV01 魔数头
BBDV_MAGIC = b"BBDV01"
MAX_OUTFIT_BBDV_BYTES = 19 * 1024 * 1024
MIN_OUTFIT_BBDV_BYTES = 64

_SAFE_OUTFIT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")

# 6 种极简纯程序化 60 FPS 氛围粒子（与微雪 1.75C 固件 botbod_wardrobe.c 100% 严格对齐）
WARDROBE_EFFECTS: tuple[dict[str, Any], ...] = (
    {"id": "none", "name_zh": "无氛围粒子", "name_en": "None", "accent": "#64748b"},
    {"id": "snow", "name_zh": "微雪飘落", "name_en": "Snow", "accent": "#e0f2fe"},
    {"id": "rain", "name_zh": "细雨滴落", "name_en": "Rain", "accent": "#60a5fa"},
    {"id": "sparkles", "name_zh": "星光微尘", "name_en": "Sparkles", "accent": "#fde047"},
    {"id": "sakura", "name_zh": "樱花花瓣", "name_en": "Sakura", "accent": "#f9a8d4"},
    {"id": "bubbles", "name_zh": "轻盈气泡", "name_en": "Bubbles", "accent": "#67e8f9"},
)

WARDROBE_EFFECT_IDS: frozenset[str] = frozenset(item["id"] for item in WARDROBE_EFFECTS)
WARDROBE_EFFECT_LABELS_ZH: dict[str, str] = {
    str(item["id"]): str(item["name_zh"]) for item in WARDROBE_EFFECTS
}
WARDROBE_EFFECT_LABELS_EN: dict[str, str] = {
    str(item["id"]): str(item["name_en"]) for item in WARDROBE_EFFECTS
}

_EFFECT_ALIASES: dict[str, str] = {
    "none": "none",
    "off": "none",
    "clear": "none",
    "无": "none",
    "snow": "snow",
    "snowfall": "snow",
    "微雪": "snow",
    "飘雪": "snow",
    "下雪": "snow",
    "雪花": "snow",
    "rain": "rain",
    "raindrop": "rain",
    "raindrops": "rain",
    "细雨": "rain",
    "雨滴": "rain",
    "微雨": "rain",
    "下雨": "rain",
    "sparkles": "sparkles",
    "sparkle": "sparkles",
    "stars": "sparkles",
    "stardust": "sparkles",
    "星光": "sparkles",
    "星尘": "sparkles",
    "星星": "sparkles",
    "sakura": "sakura",
    "cherry_blossom": "sakura",
    "樱花": "sakura",
    "樱花雨": "sakura",
    "bubbles": "bubbles",
    "bubble": "bubbles",
    "气泡": "bubbles",
    "泡泡": "bubbles",
}

WARDROBE_WEATHER_OPTIONS: tuple[dict[str, str], ...] = (
    {"id": "clear", "name_zh": "晴朗", "name_en": "Clear"},
    {"id": "cloudy", "name_zh": "多云", "name_en": "Cloudy"},
    {"id": "rain", "name_zh": "小雨/阵雨", "name_en": "Rain"},
    {"id": "storm", "name_zh": "雷阵雨", "name_en": "Storm"},
    {"id": "snow", "name_zh": "下雪", "name_en": "Snow"},
)
WARDROBE_ALLOWED_WEATHERS: frozenset[str] = frozenset(w["id"] for w in WARDROBE_WEATHER_OPTIONS)

# 4 套开箱即换全身一体化 60 FPS 首发套装定义（16 剪辑原版 + 3 套 8 剪辑精致全身穿搭）
BUILTIN_OUTFIT_SPECS: tuple[dict[str, Any], ...] = (
    {
        "id": "default",
        "name_zh": "原版软绒白",
        "name_en": "Classic Plush",
        "description_zh": "16 剪辑原版纯白毛绒精灵，含完整全姿态与情绪反应，随时一键无损切回。",
        "description_en": (
            "Classic 16-clip soft white plush sprite with full expressions and motions; "
            "restore losslessly anytime."
        ),
        "accent": "#e2e8f0",
        "accent_hex": 0xE2E8F0,
        "pack_id": "jolly-sprite",
        "clip_count": 16,
        "frame_count": 1661,
        "default_effect": "none",
        "tags": [
            "原版",
            "默认",
            "纯白",
            "经典",
            "classic",
            "classic plush",
            "default",
            "original",
            "soft white",
        ],
        "rel_bbdv": "var/jolly_sprite_16/jolly_sprite_16_466.bbdv",
        "rel_cover": "var/wardrobe_outfits/default/cover.png",
        "fallback_bbdv": (
            "web/firmware/botbod-waveshare-s3-175c/mochi_plush_466.bbdv",
            "web/firmware/botbod-waveshare-s3-175c/starling_fluff_466.bbdv",
        ),
        "fallback_cover": "web/firmware/botbod-waveshare-s3-175c/avatars/mochi-plush.jpg",
    },
    {
        "id": "french_mime",
        "name_zh": "法式默剧装",
        "name_en": "French Mime",
        "description_zh": "酒红羊毛贝雷帽、黑白条纹针织衫与小红领巾，3D 衣褶光影全身一体。",
        "description_en": (
            "Burgundy wool beret, black-and-white striped sweater, and red neckerchief "
            "in seamless full-body 3D motion."
        ),
        "accent": "#9f2b42",
        "accent_hex": 0x9F2B42,
        "pack_id": "jolly-mime",
        "clip_count": 8,
        "frame_count": 453,
        "default_effect": "none",
        "tags": [
            "法式默剧装",
            "法式条纹默剧装",
            "默剧装",
            "默剧",
            "法式装",
            "法式穿搭",
            "条纹衫",
            "贝雷帽",
            "french mime",
            "mime outfit",
            "mime",
            "french",
            "beret",
        ],
        "rel_bbdv": "var/wardrobe_outfits/french_mime/french_mime_466.bbdv",
        "rel_cover": "var/wardrobe_outfits/french_mime/cover.png",
        "fallback_bbdv": (
            "web/firmware/botbod-waveshare-s3-175c/blackcat_vinyl_466.bbdv",
        ),
        "fallback_cover": "web/firmware/botbod-waveshare-s3-175c/avatars/blackcat-vinyl.jpg",
    },
    {
        "id": "raincoat",
        "name_zh": "亮黄小雨衣",
        "name_en": "Sunny Raincoat",
        "description_zh": "明黄色连帽防水小雨衣与细腻纽扣质感，雨天自动出勤元气满满。",
        "description_en": (
            "Bright yellow hooded waterproof raincoat with crisp button details, "
            "automatically ready for rainy weather."
        ),
        "accent": "#facc15",
        "accent_hex": 0xFACC15,
        "pack_id": "jolly-rain",
        "clip_count": 8,
        "frame_count": 453,
        "default_effect": "rain",
        "tags": [
            "亮黄小雨衣",
            "亮黄连帽小雨衣",
            "小黄雨衣",
            "黄雨衣",
            "黄色雨衣",
            "连帽雨衣",
            "雨衣",
            "raincoat",
            "rain coat",
            "yellow raincoat",
            "sunny raincoat",
        ],
        "rel_bbdv": "var/wardrobe_outfits/raincoat/raincoat_466.bbdv",
        "rel_cover": "var/wardrobe_outfits/raincoat/cover.png",
        "fallback_bbdv": (
            "web/firmware/botbod-waveshare-s3-175c/fox_plush_466.bbdv",
        ),
        "fallback_cover": "web/firmware/botbod-waveshare-s3-175c/avatars/fox-plush.jpg",
    },
    {
        "id": "pajamas",
        "name_zh": "雾蓝星空睡衣",
        "name_en": "Starry Pajamas",
        "description_zh": "雾蓝色星空印花连体睡衣配绒球小睡帽，夜幕降临温柔伴睡。",
        "description_en": (
            "Misty-blue starry onesie pajamas with a cozy pom-pom nightcap "
            "for peaceful bedtime companionship."
        ),
        "accent": "#6366f1",
        "accent_hex": 0x6366F1,
        "pack_id": "jolly-pajamas",
        "clip_count": 8,
        "frame_count": 453,
        "default_effect": "sparkles",
        "tags": [
            "雾蓝星空睡衣",
            "雾蓝星空连体睡衣",
            "星空睡衣",
            "连体睡衣",
            "小睡衣",
            "睡衣",
            "晚安睡衣",
            "睡帽睡衣",
            "pajamas",
            "pyjamas",
            "pjs",
            "starry pajamas",
            "sleepwear",
            "nightwear",
        ],
        "rel_bbdv": "var/wardrobe_outfits/pajamas/pajamas_466.bbdv",
        "rel_cover": "var/wardrobe_outfits/pajamas/cover.png",
        "fallback_bbdv": (
            "web/firmware/botbod-waveshare-s3-175c/astro_buddy_466.bbdv",
        ),
        "fallback_cover": "web/firmware/botbod-waveshare-s3-175c/avatars/astro-buddy.jpg",
    },
)

_BUILTIN_SPECS_BY_ID: dict[str, dict[str, Any]] = {
    str(spec["id"]): spec for spec in BUILTIN_OUTFIT_SPECS
}

# 按 (path_str, size_bytes, mtime_ns) 缓存大文件 SHA-256，避免测试与启动反复全量哈希 40 MB
_SHA256_CACHE_LOCK = threading.Lock()
_SHA256_CACHE: dict[tuple[str, int, int], str] = {}


def _now_ms() -> int:
    return int(time.time() * 1000)


def _find_repo_root() -> Path | None:
    cur = Path(__file__).resolve()
    for parent in cur.parents:
        if (
            (parent / "var" / "wardrobe_outfits").is_dir()
            or (parent / "firmware" / "botbod-esp32").is_dir()
            or (parent / "web" / "firmware").is_dir()
            or (parent / "hub" / "src" / "botbod_hub").is_dir()
        ):
            return parent
    return None


def _resolve_wardrobe_assets_root(explicit_root: Path | None = None) -> Path | None:
    if explicit_root is not None:
        return explicit_root
    env_root = os.environ.get("BOTBOD_WARDROBE_ASSETS_ROOT", "").strip()
    if env_root:
        cand = Path(env_root).expanduser()
        if cand.is_dir():
            return cand
    return _find_repo_root()


def compute_file_sha256_cached(path: Path) -> tuple[int, str]:
    """计算文件字节数与 SHA-256（带 stat 缓存）。"""
    st = path.stat()
    key = (str(path.resolve()), int(st.st_size), int(st.st_mtime_ns))
    with _SHA256_CACHE_LOCK:
        cached = _SHA256_CACHE.get(key)
    if cached is not None:
        return int(st.st_size), cached
    h = hashlib.sha256()
    with path.open("rb") as fp:
        while True:
            chunk = fp.read(256 * 1024)
            if not chunk:
                break
            h.update(chunk)
    digest = h.hexdigest()
    with _SHA256_CACHE_LOCK:
        if len(_SHA256_CACHE) > 128:
            _SHA256_CACHE.clear()
        _SHA256_CACHE[key] = digest
    return int(st.st_size), digest


def validate_outfit_id(outfit_id: str) -> str:
    """校验并归一化全身套装标识，彻底杜绝路径穿越或非法字符。"""
    clean = str(outfit_id or "").strip().lower()
    if not clean or not _SAFE_OUTFIT_ID_RE.match(clean):
        raise ValueError(f"非法的套装编号 outfit_id={outfit_id!r}")
    return clean


def normalize_effect_value(raw_effect: str | None) -> str:
    """将中英文氛围粒子名称归一为固件白名单枚举值。"""
    if raw_effect is None:
        return "none"
    if not isinstance(raw_effect, str):
        raise ValueError("氛围特效参数 effect 必须为字符串")
    key = raw_effect.strip().lower().replace("-", "_").replace(" ", "_")
    mapped = _EFFECT_ALIASES.get(key) or _EFFECT_ALIASES.get(raw_effect.strip().lower())
    if mapped is None or mapped not in WARDROBE_EFFECT_IDS:
        allowed = ", ".join(sorted(WARDROBE_EFFECT_IDS))
        raise ValueError(f"不支持的氛围粒子 effect={raw_effect!r}，可选: {allowed}")
    return mapped


def default_wardrobe_state() -> dict[str, Any]:
    """返回设备默认全身衣橱状态（严格对齐固件 wardrobe.get 格式）。"""
    return {
        "outfit_id": "default",
        "outfit_name": "原版软绒白",
        "effect": "none",
        "auto_enabled": False,
        "installing": False,
        "progress_pct": 0,
        "pack_id": "jolly-sprite",
    }


def merge_wardrobe_state(
    current: Mapping[str, Any] | None,
    patch: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """合并设备全身衣橱状态并保持全部字段类型干净合规。"""
    merged = default_wardrobe_state()
    for src in (current, patch):
        if not isinstance(src, Mapping):
            continue
        oid = src.get("outfit_id")
        if isinstance(oid, str) and _SAFE_OUTFIT_ID_RE.match(oid.strip().lower()):
            merged["outfit_id"] = oid.strip().lower()
            spec = _BUILTIN_SPECS_BY_ID.get(merged["outfit_id"])
            if spec and not src.get("outfit_name"):
                merged["outfit_name"] = str(spec["name_zh"])
        oname = src.get("outfit_name")
        if isinstance(oname, str) and oname.strip():
            merged["outfit_name"] = oname.strip()[:64]
        fx = src.get("effect")
        if isinstance(fx, str) and fx.strip():
            try:
                merged["effect"] = normalize_effect_value(fx)
            except ValueError:
                pass
        if isinstance(src.get("auto_enabled"), bool):
            merged["auto_enabled"] = bool(src["auto_enabled"])
        if isinstance(src.get("installing"), bool):
            merged["installing"] = bool(src["installing"])
        pct = src.get("progress_pct")
        if isinstance(pct, (int, float)) and not isinstance(pct, bool):
            merged["progress_pct"] = max(0, min(100, int(pct)))
        pack_id = src.get("pack_id")
        if isinstance(pack_id, str) and pack_id.strip():
            merged["pack_id"] = pack_id.strip()[:48]
    return merged


def effect_label(effect_id: str, lang: str = "zh-CN") -> str:
    """按语言返回氛围粒子的友好展示名称。"""
    clean = str(effect_id or "none").strip().lower()
    if normalize_lang(lang, default="zh-CN") == "en":
        return WARDROBE_EFFECT_LABELS_EN.get(clean, clean)
    return WARDROBE_EFFECT_LABELS_ZH.get(clean, clean)


def describe_wardrobe(
    state: Mapping[str, Any],
    *,
    lang: str = "zh-CN",
    outfit_name_override: str | None = None,
) -> str:
    """将设备当前全身衣橱状态按目标语言渲染为自然亲切的摘要。"""
    resolved_lang = normalize_lang(lang, default="zh-CN")
    oid = str(state.get("outfit_id") or "default").strip().lower()
    builtin_spec = _BUILTIN_SPECS_BY_ID.get(oid, {})
    if outfit_name_override:
        oname = outfit_name_override
    elif resolved_lang == "en":
        raw_name = str(state.get("outfit_name") or "").strip()
        if builtin_spec and (not raw_name or raw_name == str(builtin_spec.get("name_zh") or "")):
            oname = str(builtin_spec.get("name_en") or oid)
        else:
            oname = raw_name or str(builtin_spec.get("name_en") or oid)
    else:
        oname = (
            str(state.get("outfit_name") or "").strip()
            or str(builtin_spec.get("name_zh") or oid)
        )

    fx = str(state.get("effect") or "none").strip().lower()
    installing = bool(state.get("installing"))
    pct = int(state.get("progress_pct") or 0)
    if installing:
        return t("wardrobe.summary.installing", lang=resolved_lang, outfit_name=oname, pct=pct)
    if fx != "none":
        return t(
            "wardrobe.summary.with_effect",
            lang=resolved_lang,
            outfit_name=oname,
            effect_label=effect_label(fx, resolved_lang),
        )
    if oid == "default":
        return t("wardrobe.summary.default", lang=resolved_lang, outfit_name=oname)
    return t("wardrobe.summary.equipped", lang=resolved_lang, outfit_name=oname)


def describe_wardrobe_zh(
    state: Mapping[str, Any],
    *,
    outfit_name_override: str | None = None,
) -> str:
    """将设备当前全身衣橱状态渲染为自然亲切的中文摘要（兼容历史调用入口）。"""
    return describe_wardrobe(
        state,
        lang="zh-CN",
        outfit_name_override=outfit_name_override,
    )


@dataclass
class WardrobeOutfitRecord:
    """持久化衣橱中的单套全身 60 FPS 穿搭元数据与实体路径。"""

    id: str
    name_zh: str
    name_en: str
    description_zh: str = ""
    description_en: str = ""
    accent: str = "#f59e0b"
    accent_hex: int = 0xF59E0B
    pack_id: str = ""
    clip_count: int = 8
    frame_count: int = 453
    size_bytes: int = 0
    sha256: str = ""
    bbdv_path: str = ""
    cover_path: str = ""
    is_builtin: bool = False
    is_custom: bool = False
    ready: bool = False
    is_fallback: bool = False
    asset_source: str = "primary"
    default_effect: str = "none"
    tags: list[str] = field(default_factory=list)
    prompt: str = ""
    created_at_ms: int = field(default_factory=_now_ms)

    def display_name(self, lang: str = "zh-CN") -> str:
        return pick_text(self.name_zh, self.name_en, lang)

    def display_description(self, lang: str = "zh-CN") -> str:
        fallback_en = self.description_en or (
            f"Custom outfit: {self.prompt}" if self.prompt else self.description_zh
        )
        return pick_text(self.description_zh, fallback_en, lang)

    def to_public_dict(self) -> dict[str, Any]:
        """导出供控制台与 API 消费的安全只读字典（绝不泄露宿主机内部绝对路径）。"""
        has_cover = bool(self.cover_path) and Path(self.cover_path).is_file()
        resolved_desc_en = self.description_en or (
            f"Custom AI wardrobe outfit: {self.prompt}" if self.prompt else self.description_zh
        )
        return {
            "id": self.id,
            "name_zh": self.name_zh,
            "name_en": self.name_en,
            "description_zh": self.description_zh,
            "description_en": resolved_desc_en,
            "accent": self.accent,
            "accent_hex": int(self.accent_hex),
            "pack_id": self.pack_id,
            "clip_count": int(self.clip_count),
            "frame_count": int(self.frame_count),
            "size_bytes": int(self.size_bytes),
            "size_mb": round(self.size_bytes / (1024 * 1024), 2) if self.size_bytes > 0 else 0.0,
            "sha256": self.sha256,
            "is_builtin": bool(self.is_builtin),
            "is_custom": bool(self.is_custom),
            "ready": bool(self.ready),
            "is_fallback": bool(self.is_fallback),
            "asset_source": str(self.asset_source or "primary"),
            "has_cover": has_cover,
            "cover_url": f"/api/console/wardrobe/outfits/{self.id}/cover" if has_cover else None,
            "default_effect": self.default_effect,
            "tags": list(self.tags),
            "prompt": self.prompt,
            "created_at_ms": int(self.created_at_ms),
        }

    def to_device_catalog_entry(self) -> dict[str, Any]:
        """导出供 BBP-Lite 下发给微雪 1.75C 圆屏衣橱菜单的精简条目。"""
        return {
            "id": self.id,
            "name_zh": self.name_zh,
            "name_en": self.name_en,
            "accent_hex": int(self.accent_hex),
            "ready": bool(self.ready),
            "is_custom": bool(self.is_custom),
            "is_fallback": bool(self.is_fallback),
            "asset_source": str(self.asset_source or "primary"),
        }

    def to_persisted_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name_zh": self.name_zh,
            "name_en": self.name_en,
            "description_zh": self.description_zh,
            "description_en": self.description_en,
            "accent": self.accent,
            "accent_hex": int(self.accent_hex),
            "pack_id": self.pack_id,
            "clip_count": int(self.clip_count),
            "frame_count": int(self.frame_count),
            "size_bytes": int(self.size_bytes),
            "sha256": self.sha256,
            "bbdv_path": self.bbdv_path,
            "cover_path": self.cover_path,
            "is_builtin": False,
            "is_custom": True,
            "ready": bool(self.ready),
            "default_effect": self.default_effect,
            "tags": list(self.tags),
            "prompt": self.prompt,
            "created_at_ms": int(self.created_at_ms),
        }


@dataclass
class WardrobeAutoRules:
    """每日穿搭 / 昼夜时段 / 天气联动自动换装规则配置。"""

    auto_enabled: bool = False
    daily_enabled: bool = False
    day_night_enabled: bool = True
    weather_enabled: bool = True
    current_weather: str = "clear"
    night_start_hour: int = 21
    night_end_hour: int = 7
    day_outfit_id: str = "default"
    night_outfit_id: str = "pajamas"
    rain_outfit_id: str = "raincoat"
    snow_outfit_id: str = "french_mime"
    daily_pool: list[str] = field(default_factory=lambda: ["default", "french_mime", "raincoat"])
    updated_at_ms: int = field(default_factory=_now_ms)

    def to_dict(self) -> dict[str, Any]:
        return {
            "auto_enabled": bool(self.auto_enabled),
            "daily_enabled": bool(self.daily_enabled),
            "day_night_enabled": bool(self.day_night_enabled),
            "weather_enabled": bool(self.weather_enabled),
            "current_weather": self.current_weather,
            "night_start_hour": int(self.night_start_hour),
            "night_end_hour": int(self.night_end_hour),
            "day_outfit_id": self.day_outfit_id,
            "night_outfit_id": self.night_outfit_id,
            "rain_outfit_id": self.rain_outfit_id,
            "snow_outfit_id": self.snow_outfit_id,
            "daily_pool": list(self.daily_pool),
            "updated_at_ms": int(self.updated_at_ms),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> WardrobeAutoRules:
        base = cls()
        if not isinstance(raw, Mapping):
            return base
        for bfield in ("auto_enabled", "daily_enabled", "day_night_enabled", "weather_enabled"):
            if isinstance(raw.get(bfield), bool):
                setattr(base, bfield, bool(raw[bfield]))
        weather = str(raw.get("current_weather") or base.current_weather).strip().lower()
        if weather in WARDROBE_ALLOWED_WEATHERS:
            base.current_weather = weather
        for hfield in ("night_start_hour", "night_end_hour"):
            hval = raw.get(hfield)
            if isinstance(hval, int) and not isinstance(hval, bool) and 0 <= hval <= 23:
                setattr(base, hfield, hval)
        for ofield in ("day_outfit_id", "night_outfit_id", "rain_outfit_id", "snow_outfit_id"):
            oval = raw.get(ofield)
            if isinstance(oval, str) and _SAFE_OUTFIT_ID_RE.match(oval.strip().lower()):
                setattr(base, ofield, oval.strip().lower())
        pool = raw.get("daily_pool")
        if isinstance(pool, list):
            clean_pool = [
                str(x).strip().lower()
                for x in pool
                if isinstance(x, str) and _SAFE_OUTFIT_ID_RE.match(str(x).strip().lower())
            ]
            if clean_pool:
                base.daily_pool = clean_pool[:16]
        if isinstance(raw.get("updated_at_ms"), int):
            base.updated_at_ms = int(raw["updated_at_ms"])
        return base


@dataclass(frozen=True)
class AutoWardrobeRecommendation:
    """自动穿搭规则评估产出的单次目标穿搭建议。"""

    outfit_id: str
    effect: str
    reason_code: str
    reason_zh: str
    reason_en: str = ""

    def reason_for(self, lang: str = "zh-CN") -> str:
        return pick_text(self.reason_zh, self.reason_en, lang)


def _is_night_hour(hour: int, start_hour: int, end_hour: int) -> bool:
    if start_hour == end_hour:
        return False
    if start_hour > end_hour:
        return hour >= start_hour or hour < end_hour
    return start_hour <= hour < end_hour


def evaluate_auto_wardrobe_rule(
    rules: WardrobeAutoRules,
    available_outfits: Sequence[WardrobeOutfitRecord],
    *,
    now: datetime | None = None,
    weather: str | None = None,
    current_outfit: str = "default",
    current_effect: str = "none",
    ignore_enabled_flag: bool = False,
) -> AutoWardrobeRecommendation | None:
    """按「天气联动 > 昼夜夜间 > 每日轮换 > 白天默认」确定性评估是否需要自动换装。"""
    if not ignore_enabled_flag and not rules.auto_enabled:
        return None

    ready_ids = {item.id for item in available_outfits if item.ready}
    if not ready_ids:
        return None

    dt = now or datetime.now()
    eff_weather = (weather or rules.current_weather or "clear").strip().lower()
    target_outfit: str | None = None
    target_effect = "none"
    reason_code = ""
    reason_zh = ""
    reason_en = ""

    # 1. 天气联动优先级最高（雨/雷阵雨自动换小黄雨衣配细雨，雪天换法式贝雷配微雪）
    if rules.weather_enabled:
        if eff_weather in {"rain", "storm"} and rules.rain_outfit_id in ready_ids:
            target_outfit = rules.rain_outfit_id
            target_effect = "rain"
            reason_code = f"weather_{eff_weather}"
            reason_zh = t("wardrobe.auto.weather_rain", lang="zh-CN")
            reason_en = t("wardrobe.auto.weather_rain", lang="en")
        elif eff_weather == "snow" and rules.snow_outfit_id in ready_ids:
            target_outfit = rules.snow_outfit_id
            target_effect = "snow"
            reason_code = "weather_snow"
            reason_zh = t("wardrobe.auto.weather_snow", lang="zh-CN")
            reason_en = t("wardrobe.auto.weather_snow", lang="en")

    # 2. 昼夜夜间时段（默认 21:00–07:00 自动换雾蓝星空睡衣 + 星光微尘）
    if target_outfit is None and rules.day_night_enabled:
        if _is_night_hour(dt.hour, rules.night_start_hour, rules.night_end_hour):
            if rules.night_outfit_id in ready_ids:
                target_outfit = rules.night_outfit_id
                target_effect = "sparkles"
                reason_code = "night_mode"
                reason_zh = t("wardrobe.auto.night_mode", lang="zh-CN")
                reason_en = t("wardrobe.auto.night_mode", lang="en")

    # 3. 每日穿搭轮换（按公历日期序号稳定轮换就绪池）
    if target_outfit is None and rules.daily_enabled:
        pool = [oid for oid in rules.daily_pool if oid in ready_ids]
        if not pool:
            pool = [item.id for item in available_outfits if item.ready]
        if pool:
            day_ordinal = dt.date().toordinal()
            chosen = pool[day_ordinal % len(pool)]
            target_outfit = chosen
            target_effect = "none"
            reason_code = "daily_rotation"
            reason_zh = t("wardrobe.auto.daily_rotation", lang="zh-CN")
            reason_en = t("wardrobe.auto.daily_rotation", lang="en")

    # 4. 昼夜白天回落默认造型
    if target_outfit is None and rules.day_night_enabled:
        if rules.day_outfit_id in ready_ids:
            target_outfit = rules.day_outfit_id
            target_effect = "none"
            reason_code = "day_mode"
            reason_zh = t("wardrobe.auto.day_mode", lang="zh-CN")
            reason_en = t("wardrobe.auto.day_mode", lang="en")

    if target_outfit is None:
        return None
    if target_outfit == current_outfit and target_effect == current_effect:
        return None
    return AutoWardrobeRecommendation(
        outfit_id=target_outfit,
        effect=target_effect,
        reason_code=reason_code,
        reason_zh=reason_zh,
        reason_en=reason_en,
    )


@dataclass
class _StreamTokenEntry:
    token: str
    outfit_id: str
    node_id: str
    expires_at: float
    remaining_uses: int


class WardrobeStore:
    """持久化衣橱库：管理 4 套开箱全身套装、用户 AI 定制套装、自动规则与受控一次性流下载令牌。"""

    def __init__(
        self,
        root_dir: Path,
        *,
        repo_root: Path | None = None,
    ) -> None:
        self.root_dir = Path(root_dir)
        self.outfits_dir = self.root_dir / "outfits"
        self.catalog_path = self.root_dir / "catalog.json"
        self.auto_rules_path = self.root_dir / "auto_rules.json"
        self._repo_root = _resolve_wardrobe_assets_root(repo_root)
        self._lock = threading.RLock()
        self._custom_outfits: dict[str, WardrobeOutfitRecord] = {}
        self._auto_rules = WardrobeAutoRules()
        self._tokens: dict[str, _StreamTokenEntry] = {}

        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.outfits_dir.mkdir(parents=True, exist_ok=True)
        self._load_persisted_state()

    def _build_builtin_record(self, spec: Mapping[str, Any]) -> WardrobeOutfitRecord:
        bbdv_path = ""
        cover_path = ""
        size_bytes = 0
        sha256_hex = ""
        ready = False
        is_fallback = False
        asset_source = "missing"
        allow_fallback = (
            os.environ.get("BOTBOD_WARDROBE_ALLOW_FALLBACK", "true").strip().lower()
            not in {"0", "false", "no", "off"}
        )
        if self._repo_root is not None:
            primary_bbdv = self._repo_root / str(spec["rel_bbdv"])
            cand_entries: list[tuple[Path, bool]] = [(primary_bbdv, False)]
            if allow_fallback:
                for fb_rel in spec.get("fallback_bbdv") or ():
                    cand_entries.append((self._repo_root / str(fb_rel), True))
            for cand_bbdv, is_fb in cand_entries:
                if cand_bbdv.is_file():
                    try:
                        sz, dig = compute_file_sha256_cached(cand_bbdv)
                        if MIN_OUTFIT_BBDV_BYTES <= sz <= MAX_OUTFIT_BBDV_BYTES:
                            bbdv_path = str(cand_bbdv.resolve())
                            size_bytes = sz
                            sha256_hex = dig
                            ready = True
                            is_fallback = is_fb
                            asset_source = "fallback" if is_fb else "primary"
                            if is_fb:
                                import logging

                                logging.getLogger(__name__).warning(
                                    "衣橱套装 %s 缺少原生服装包 (%s)，已降级使用替身角色包 (%s)",
                                    spec["id"],
                                    spec["rel_bbdv"],
                                    cand_bbdv.name,
                                )
                            break
                    except OSError:
                        pass
            cover_cands = [self._repo_root / str(spec["rel_cover"])]
            if allow_fallback and spec.get("fallback_cover"):
                cover_cands.append(self._repo_root / str(spec["fallback_cover"]))
            for cand_cover in cover_cands:
                if cand_cover.is_file():
                    cover_path = str(cand_cover.resolve())
                    break

        return WardrobeOutfitRecord(
            id=str(spec["id"]),
            name_zh=str(spec["name_zh"]),
            name_en=str(spec["name_en"]),
            description_zh=str(spec.get("description_zh") or ""),
            description_en=str(spec.get("description_en") or ""),
            accent=str(spec.get("accent") or "#f59e0b"),
            accent_hex=int(spec.get("accent_hex") or 0xF59E0B),
            pack_id=str(spec.get("pack_id") or spec["id"]),
            clip_count=int(spec.get("clip_count") or 8),
            frame_count=int(spec.get("frame_count") or 453),
            size_bytes=size_bytes,
            sha256=sha256_hex,
            bbdv_path=bbdv_path,
            cover_path=cover_path,
            is_builtin=True,
            is_custom=False,
            ready=ready,
            is_fallback=is_fallback,
            asset_source=asset_source,
            default_effect=str(spec.get("default_effect") or "none"),
            tags=list(spec.get("tags") or []),
            created_at_ms=0,
        )

    def _load_persisted_state(self) -> None:
        with self._lock:
            if self.catalog_path.is_file():
                try:
                    raw = json.loads(self.catalog_path.read_text(encoding="utf-8"))
                    items = raw.get("custom_outfits") if isinstance(raw, Mapping) else None
                    if isinstance(items, list):
                        for item in items:
                            if not isinstance(item, Mapping):
                                continue
                            oid = str(item.get("id") or "").strip().lower()
                            if not _SAFE_OUTFIT_ID_RE.match(oid) or oid in _BUILTIN_SPECS_BY_ID:
                                continue
                            bbdv_p = str(item.get("bbdv_path") or "")
                            cover_p = str(item.get("cover_path") or "")
                            ready = False
                            size_b = int(item.get("size_bytes") or 0)
                            sha_h = str(item.get("sha256") or "")
                            if bbdv_p and Path(bbdv_p).is_file():
                                size_b, sha_h = compute_file_sha256_cached(Path(bbdv_p))
                                ready = MIN_OUTFIT_BBDV_BYTES <= size_b <= MAX_OUTFIT_BBDV_BYTES
                            self._custom_outfits[oid] = WardrobeOutfitRecord(
                                id=oid,
                                name_zh=str(item.get("name_zh") or oid),
                                name_en=str(item.get("name_en") or oid),
                                description_zh=str(item.get("description_zh") or ""),
                                description_en=str(item.get("description_en") or ""),
                                accent=str(item.get("accent") or "#a855f7"),
                                accent_hex=int(item.get("accent_hex") or 0xA855F7),
                                pack_id=str(item.get("pack_id") or oid),
                                clip_count=int(item.get("clip_count") or 8),
                                frame_count=int(item.get("frame_count") or 453),
                                size_bytes=size_b,
                                sha256=sha_h,
                                bbdv_path=bbdv_p,
                                cover_path=cover_p,
                                is_builtin=False,
                                is_custom=True,
                                ready=ready,
                                default_effect=str(item.get("default_effect") or "none"),
                                tags=[str(t) for t in (item.get("tags") or []) if str(t).strip()],
                                prompt=str(item.get("prompt") or ""),
                                created_at_ms=int(item.get("created_at_ms") or _now_ms()),
                            )
                except (OSError, ValueError, TypeError):
                    pass

            if self.auto_rules_path.is_file():
                try:
                    raw_rules = json.loads(self.auto_rules_path.read_text(encoding="utf-8"))
                    self._auto_rules = WardrobeAutoRules.from_mapping(raw_rules)
                except (OSError, ValueError, TypeError):
                    self._auto_rules = WardrobeAutoRules()

    def _save_catalog_locked(self) -> None:
        payload = {
            "version": 2,
            "custom_outfits": [rec.to_persisted_dict() for rec in self._custom_outfits.values()],
        }
        tmp = self.catalog_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.catalog_path)

    def _save_auto_rules_locked(self) -> None:
        tmp = self.auto_rules_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(self._auto_rules.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, self.auto_rules_path)

    def list_outfits(self) -> list[WardrobeOutfitRecord]:
        """返回内置 4 套 + 用户定制套装完整清单。"""
        with self._lock:
            result = [self._build_builtin_record(spec) for spec in BUILTIN_OUTFIT_SPECS]
            customs = sorted(
                self._custom_outfits.values(),
                key=lambda r: r.created_at_ms,
                reverse=True,
            )
            result.extend(customs)
            return result

    def get_outfit(self, outfit_id: str) -> WardrobeOutfitRecord | None:
        clean = str(outfit_id or "").strip().lower()
        if not clean or not _SAFE_OUTFIT_ID_RE.match(clean):
            return None
        with self._lock:
            spec = _BUILTIN_SPECS_BY_ID.get(clean)
            if spec is not None:
                return self._build_builtin_record(spec)
            return self._custom_outfits.get(clean)

    def register_custom_outfit(
        self,
        *,
        outfit_id: str,
        name_zh: str,
        name_en: str,
        bbdv_path: Path,
        cover_path: Path | None = None,
        description_zh: str = "",
        description_en: str = "",
        accent: str = "#a855f7",
        accent_hex: int = 0xA855F7,
        pack_id: str = "",
        clip_count: int = 8,
        frame_count: int = 453,
        default_effect: str = "none",
        tags: Sequence[str] = (),
        prompt: str = "",
    ) -> WardrobeOutfitRecord:
        """校验并入库 AI 定制生成的全身 BBDV01 套装。"""
        clean_id = validate_outfit_id(outfit_id)
        if clean_id in _BUILTIN_SPECS_BY_ID:
            raise ValueError(f"套装编号 {clean_id!r} 为内置保留编号，不可覆写")
        src_bbdv = Path(bbdv_path).resolve()
        if not src_bbdv.is_file():
            raise ValueError(f"定制套装 BBDV 文件不存在: {src_bbdv}")
        header = src_bbdv.read_bytes()[:6]
        if header != BBDV_MAGIC:
            raise ValueError("定制套装文件头部不是合法 BBDV01 格式")
        size_bytes, sha256_hex = compute_file_sha256_cached(src_bbdv)
        if size_bytes < MIN_OUTFIT_BBDV_BYTES or size_bytes > MAX_OUTFIT_BBDV_BYTES:
            raise ValueError(f"定制套装体积 {size_bytes} 字节超出 bb_media 19 MiB 安全范围")

        clean_fx = normalize_effect_value(default_effect)
        tag_list = list(
            dict.fromkeys(
                [name_zh.strip(), name_en.strip(), prompt.strip(), *(str(t).strip() for t in tags)]
            )
        )
        tag_list = [t for t in tag_list if t]

        resolved_desc_en = (
            description_en.strip()[:160]
            or (f"Custom AI wardrobe outfit: {prompt.strip()[:120]}" if prompt.strip() else "")
        )

        rec = WardrobeOutfitRecord(
            id=clean_id,
            name_zh=name_zh.strip()[:32] or clean_id,
            name_en=name_en.strip()[:32] or clean_id,
            description_zh=description_zh.strip()[:160],
            description_en=resolved_desc_en,
            accent=accent.strip() or "#a855f7",
            accent_hex=int(accent_hex),
            pack_id=(pack_id.strip() or clean_id)[:32],
            clip_count=max(1, int(clip_count)),
            frame_count=max(1, int(frame_count)),
            size_bytes=size_bytes,
            sha256=sha256_hex,
            bbdv_path=str(src_bbdv),
            cover_path=str(Path(cover_path).resolve())
            if cover_path and Path(cover_path).is_file()
            else "",
            is_builtin=False,
            is_custom=True,
            ready=True,
            default_effect=clean_fx,
            tags=tag_list,
            prompt=prompt.strip()[:160],
            created_at_ms=_now_ms(),
        )
        with self._lock:
            self._custom_outfits[clean_id] = rec
            self._save_catalog_locked()
        return rec

    def delete_custom_outfit(self, outfit_id: str) -> bool:
        clean_id = validate_outfit_id(outfit_id)
        if clean_id in _BUILTIN_SPECS_BY_ID:
            raise ValueError("内置首发套装不可删除")
        with self._lock:
            removed = self._custom_outfits.pop(clean_id, None)
            if removed is None:
                return False
            self._save_catalog_locked()
            return True

    def get_auto_rules(self) -> WardrobeAutoRules:
        with self._lock:
            return WardrobeAutoRules.from_mapping(self._auto_rules.to_dict())

    def update_auto_rules(self, patch: Mapping[str, Any]) -> WardrobeAutoRules:
        with self._lock:
            merged = self._auto_rules.to_dict()
            for key, val in patch.items():
                if val is not None:
                    merged[key] = val
            merged["updated_at_ms"] = _now_ms()
            self._auto_rules = WardrobeAutoRules.from_mapping(merged)
            self._save_auto_rules_locked()
            return WardrobeAutoRules.from_mapping(self._auto_rules.to_dict())

    def _prune_expired_tokens_locked(self, now_mono: float) -> None:
        expired = [
            k
            for k, v in self._tokens.items()
            if v.expires_at <= now_mono or v.remaining_uses <= 0
        ]
        for k in expired:
            self._tokens.pop(k, None)
        while len(self._tokens) > 256:
            oldest_key = min(self._tokens.keys(), key=lambda k: self._tokens[k].expires_at)
            self._tokens.pop(oldest_key, None)

    def issue_stream_token(
        self,
        outfit_id: str,
        node_id: str,
        *,
        ttl_s: float = 180.0,
        max_uses: int = 1,
    ) -> tuple[str, WardrobeOutfitRecord]:
        """为指定在线设备签发受控一次性 `.bbdv` 流式下载令牌。"""
        clean_id = validate_outfit_id(outfit_id)
        rec = self.get_outfit(clean_id)
        if rec is None:
            raise ValueError(f"衣橱中未找到套装 {clean_id!r}")
        if not rec.ready or not rec.bbdv_path or not Path(rec.bbdv_path).is_file():
            raise ValueError(f"套装 {clean_id!r} 的 60 FPS 实体包尚未就绪")
        if rec.size_bytes < MIN_OUTFIT_BBDV_BYTES or rec.size_bytes > MAX_OUTFIT_BBDV_BYTES:
            raise ValueError(f"套装 {clean_id!r} 体积 {rec.size_bytes} 超出硬件分区安全上限")

        token = secrets.token_urlsafe(24)
        now_mono = time.monotonic()
        with self._lock:
            self._prune_expired_tokens_locked(now_mono)
            self._tokens[token] = _StreamTokenEntry(
                token=token,
                outfit_id=clean_id,
                node_id=str(node_id or "").strip(),
                expires_at=now_mono + max(5.0, float(ttl_s)),
                remaining_uses=max(1, int(max_uses)),
            )
        return token, rec

    def consume_stream_token(
        self,
        token: str | None,
        outfit_id: str,
    ) -> WardrobeOutfitRecord | None:
        """校验并消费一次性流下载令牌（恒定时间比对 + 绑定 outfit_id + TTL 失效）。"""
        if not token or not isinstance(token, str):
            return None
        try:
            clean_id = validate_outfit_id(outfit_id)
        except ValueError:
            return None
        now_mono = time.monotonic()
        with self._lock:
            self._prune_expired_tokens_locked(now_mono)
            matched_key: str | None = None
            for k in list(self._tokens.keys()):
                if hmac.compare_digest(k, token):
                    matched_key = k
                    break
            if matched_key is None:
                return None
            entry = self._tokens[matched_key]
            if entry.expires_at <= now_mono or entry.remaining_uses <= 0:
                self._tokens.pop(matched_key, None)
                return None
            if entry.outfit_id != clean_id:
                return None
            entry.remaining_uses -= 1
            if entry.remaining_uses <= 0:
                self._tokens.pop(matched_key, None)
        rec = self.get_outfit(clean_id)
        if rec is None or not rec.ready or not rec.bbdv_path or not Path(rec.bbdv_path).is_file():
            return None
        return rec

    def build_catalog_payload(
        self,
        *,
        jobs: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        """构建完整控制台衣橱目录响应结构。"""
        outfits = [rec.to_public_dict() for rec in self.list_outfits()]
        return {
            "outfits": outfits,
            "effects": [dict(fx) for fx in WARDROBE_EFFECTS],
            "weather_options": [dict(w) for w in WARDROBE_WEATHER_OPTIONS],
            "auto_rules": self.get_auto_rules().to_dict(),
            "jobs": [dict(j) for j in jobs],
        }


def get_wardrobe_catalog(store: WardrobeStore | None = None) -> dict[str, Any]:
    """返回完整品牌中立全身衣橱目录（兼容直接调用与持久化实例调用）。"""
    if store is not None:
        return store.build_catalog_payload()
    repo_root = _find_repo_root()
    tmp_outfits: list[dict[str, Any]] = []
    for spec in BUILTIN_OUTFIT_SPECS:
        size_b = 0
        sha_h = ""
        ready = False
        has_cover = False
        if repo_root is not None:
            p_bbdv = repo_root / str(spec["rel_bbdv"])
            if p_bbdv.is_file():
                size_b, sha_h = compute_file_sha256_cached(p_bbdv)
                ready = MIN_OUTFIT_BBDV_BYTES <= size_b <= MAX_OUTFIT_BBDV_BYTES
            has_cover = (repo_root / str(spec["rel_cover"])).is_file()
        tmp_outfits.append(
            {
                "id": spec["id"],
                "name_zh": spec["name_zh"],
                "name_en": spec["name_en"],
                "description_zh": spec["description_zh"],
                "description_en": spec.get("description_en", ""),
                "accent": spec["accent"],
                "accent_hex": spec["accent_hex"],
                "pack_id": spec["pack_id"],
                "clip_count": spec["clip_count"],
                "frame_count": spec["frame_count"],
                "size_bytes": size_b,
                "size_mb": round(size_b / (1024 * 1024), 2) if size_b > 0 else 0.0,
                "sha256": sha_h,
                "is_builtin": True,
                "is_custom": False,
                "ready": ready,
                "has_cover": has_cover,
                "cover_url": f"/api/console/wardrobe/outfits/{spec['id']}/cover"
                if has_cover
                else None,
                "default_effect": spec["default_effect"],
                "tags": list(spec["tags"]),
            }
        )
    return {
        "outfits": tmp_outfits,
        "effects": [dict(fx) for fx in WARDROBE_EFFECTS],
        "weather_options": [dict(w) for w in WARDROBE_WEATHER_OPTIONS],
        "auto_rules": WardrobeAutoRules().to_dict(),
        "jobs": [],
    }


@dataclass(frozen=True)
class WardrobeVoiceIntent:
    """从自然语言口语中解析出的全身衣橱变装 / 氛围粒子 / AI 定制新衣意图。"""

    action: str  # "install_outfit" | "set_effect" | "custom_outfit" | "clear_all"
    outfit_id: str | None = None
    effect: str | None = None
    custom_prompt: str | None = None
    clear_all: bool = False
    reply_zh: str = ""
    reply_en: str = ""

    def reply_for(self, lang: str = "zh-CN") -> str:
        """按目标语言返回自然口语换装回复。"""
        return pick_text(self.reply_zh, self.reply_en, lang)


# 明显属于纯问答/天气预报/价格/购物咨询的语句守卫（杜绝误拦截普通对话）
_QUESTION_GUARD_RE = re.compile(
    r"(?:下雪了吗|下雨了吗|会下雪|会下雨|有没有下雪|有没有下雨|天气预报|查一下天气|查天气|"
    r"气温|温度|多少钱|怎么买|哪里买|在哪买|好不好看|好看吗|是什么|为什么|"
    r"吗[？?]?$|[？?]$|\bweather\b|\bforecast\b|\btemperature\b|\bprice\b|"
    r"\bhow\s+much\b|\bwhere\s+to\s+buy\b|\bis\s+it\s+(?:raining|snowing)\b|"
    r"\bwill\s+it\s+(?:rain|snow)\b|\bgoing\s+to\s+(?:rain|snow)\b|"
    r"\bdo\s+you\s+like\b|\btell\s+me\s+about\b)",
    re.IGNORECASE,
)

# 系统设置 / 模型 / Grok / 闲聊语境守卫（防止“恢复默认设置”“back to default settings”被误劫持）
_NON_WARDROBE_CONTEXT_RE = re.compile(
    r"(?:设置|配置|模型|音量|网络|话题|老歌|代码|算法|"
    r"\bgrok\b|\bmodel\b|\bconfig\b|\bconfiguration\b|\bsettings?\b|\bpreferences?\b|"
    r"\bbot\b|\bagent\b|\bvoice\b|\bvolume\b|\blanguage\b|\bnetwork\b|\bwifi\b|"
    r"\btopic\b|\bcode\b|\bpython\b|\bsong\b|\bmusic\b|\byesterday\b|\boutside\b)",
    re.IGNORECASE,
)

# 明确指向衣橱/服装外观的语境词
_EXPLICIT_WARDROBE_HINT_RE = re.compile(
    r"(?:衣橱|装扮|造型|穿搭|外观|形态|衣服|皮肤|变装|套装|换装|雨衣|睡衣|默剧|软绒白|纯白|"
    r"\boutfit\b|\bcostume\b|\bwardrobe\b|\bclothes\b|\blook\b|\bplush\b|"
    r"\braincoat\b|\bpajamas\b|\bpyjamas\b|\bsleepwear\b|\bmime\b)",
    re.IGNORECASE,
)

# 一键切回原版软绒白并清空氛围粒子表达（避免“恢复默认 Grok/设置”等通用对话被误劫持）
_RESET_TO_DEFAULT_PATTERNS: tuple[str, ...] = (
    "换回原版",
    "切回原版",
    "恢复原版",
    "变回原版",
    "换回默认装",
    "换回默认造型",
    "换回默认装扮",
    "切回默认装",
    "切回默认造型",
    "切回默认装扮",
    "恢复默认装",
    "恢复默认造型",
    "恢复默认装扮",
    "恢复默认外观",
    "恢复默认穿搭",
    "恢复默认衣服",
    "恢复默认形态",
    "恢复原样",
    "变回原样",
    "换回纯白",
    "原版造型",
    "默认造型",
    "脱掉衣服",
    "脱下衣服",
    "清空衣橱",
    "reset outfit",
    "default outfit",
    "back to default look",
    "back to default outfit",
    "back to original look",
    "back to original outfit",
    "back to original",
    "back to default",
    "go back to default",
    "original look",
    "original outfit",
    "take off outfit",
    "take off your outfit",
    "take off the outfit",
    "take off clothes",
    "take off your clothes",
    "remove outfit",
    "remove your outfit",
    "clear wardrobe",
    "clear outfit",
    "undress",
)

# 匹配默认套装 default 时要求的显式外观/衣橱语境，防止“恢复默认 Grok”“经典老歌”误触发变装
_DEFAULT_OUTFIT_CONTEXT_RE = re.compile(
    r"(?:软绒白|纯白|装扮|造型|穿搭|外观|形态|衣服|皮肤|变装|衣橱|套装|换装|"
    r"\boutfit\b|\bcostume\b|\blook\b|\bplush\b|\bwardrobe\b)",
    re.IGNORECASE,
)

# 氛围粒子关闭表达
_STOP_EFFECT_RE = re.compile(
    r"(?:关掉|关闭|停掉|停止|取消|去掉|不要|别再|别)(?:所有|全部)?(?:氛围|粒子|飘雪|雪花|下雪|细雨|下雨|雨滴|星光|星尘|樱花|气泡|泡泡|特效)"
    r"|(?:停雪|雪停(?:了|吧)?|停雨|雨停(?:了|吧)?|不飘雪|别下雪|别下雨)"
    r"|\b(?:turn\s+off|stop|disable|clear|remove|no\s+more|no)\s+(?:all\s+|the\s+)?(?:snow|rain|sparkles?|sakura|bubbles?|effects?|particles?)\b",
    re.IGNORECASE,
)

# 氛围粒子显式开启表达（用于英文长句区分意图与闲聊）
_EFFECT_ACTION_RE = re.compile(
    r"(?:来点|开启|打开|加上|点亮|来个|放点|"
    r"\b(?:turn\s+on|switch\s+on|enable|start|show|add|play|activate|let\s+it|make\s+it|give\s+me)\b)",
    re.IGNORECASE,
)

# 氛围粒子开启词表
_EFFECT_VOICE_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "snow",
        (
            "微雪飘落",
            "浪漫飘雪",
            "来点微雪",
            "来点雪",
            "飘雪",
            "下雪",
            "雪花特效",
            "微雪",
            "let it snow",
            "make it snow",
            "snowfall",
            "snow effect",
            "snowflakes",
            "snow",
        ),
    ),
    (
        "rain",
        (
            "细雨滴落",
            "来点细雨",
            "下细雨",
            "细雨特效",
            "雨滴特效",
            "雨滴",
            "微雨",
            "细雨",
            "make it rain",
            "raindrops",
            "raindrop",
            "rain effect",
            "rain",
        ),
    ),
    (
        "sparkles",
        (
            "星光微尘",
            "星尘闪烁",
            "来点星光",
            "开星光",
            "星光特效",
            "星尘",
            "闪闪发光",
            "星光",
            "sparkle effect",
            "sparkles",
            "sparkle",
            "stardust",
            "starlight",
        ),
    ),
    (
        "sakura",
        (
            "樱花花瓣",
            "樱花雨",
            "下樱花",
            "飘樱花",
            "樱花特效",
            "樱花",
            "cherry blossoms",
            "cherry blossom",
            "sakura",
        ),
    ),
    (
        "bubbles",
        (
            "轻盈气泡",
            "梦幻气泡",
            "吹泡泡",
            "吐泡泡",
            "气泡特效",
            "泡泡特效",
            "气泡",
            "泡泡",
            "blow bubbles",
            "bubble effect",
            "bubbles",
            "bubble",
        ),
    ),
)

# 显式换装动词
_DRESS_ACTION_RE = re.compile(
    r"(?:帮我|给我|请你|请|快|现在|马上|立即)?"
    r"(?:做一套|定制一套|做一件|定制一件|设计一套|生成一套|新做一套|"
    r"换上|换成|换一套|换一件|换个|换装成|变身成|变身为|穿一套|穿一件|穿上|穿个|穿|来一套|来一件|切到|切换成|切换到|"
    r"\bwear\b|\bput\s+on\b|\bswitch\s+to\b|\bchange\s+into\b|\bdress\s+(?:up\s+as|in|as)\b|"
    r"\btry\s+on\b|\bequip\b|\bmake\s+me\b|\bcreate\b|\bdesign\b|\bcraft\b)",
    re.IGNORECASE,
)

# 定制新衣抽词正则（衣橱里尚无该套装时触发 AI 无限衣橱工坊）
_CUSTOM_OUTFIT_EXTRACT_RES: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:帮我|给我|请你|请)?(?:做|定制|设计|生成|新做)(?:一套|一件|一个|个)?"
        r"([A-Za-z0-9\u4e00-\u9fff·\-\s]{2,28})",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:帮我|给我|请你|请)?(?:换上|换成|换一套|换一件|穿上|穿一套|穿一件|来一套|来一件|变身成|变身为)"
        r"(?:一套|一件|一个|个)?"
        r"([A-Za-z0-9\u4e00-\u9fff·\-\s]{2,28})",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:make\s+me|create|design|craft|put\s+on|wear|change\s+into|dress\s+up\s+as|dress\s+in|try\s+on)"
        r"\s+(?:a|an|the|some)?\s*"
        r"([A-Za-z0-9\-\s]{3,36})",
        re.IGNORECASE,
    ),
)

# 确认提取结果确实像服装/造型描述，避免“帮我做一道数学题”“换一个话题”误触发 AI 制衣
_OUTFIT_NOUN_HINT_RE = re.compile(
    r"(?:服|装|衣|裙|袍|衫|袄|帽|甲|风衣|卫衣|毛衣|夹克|西装|礼服|汉服|和服|旗袍|睡衣|雨衣|"
    r"太空服|宇航服|宇航员|机甲|魔法师|巫师|侦探|海盗|厨师|医生|护士|牛仔|超人|公主|王子|骑士|"
    r"熊猫|恐龙|猫咪|兔子|小熊|圣诞|万圣节|古风|赛博|校园|运动|制服|斗篷|披风|围巾|背带裤|"
    r"outfit|costume|suit|spacesuit|dress|robe|coat|raincoat|jacket|hoodie|sweater|cape|cloak|"
    r"kimono|hanfu|armor|uniform|tuxedo|pajamas|pyjamas|astronaut|wizard|detective|pirate|knight|"
    r"princess|ninja|samurai|chef|santa|halloween|cyberpunk)",
    re.IGNORECASE,
)

_TRAILING_FILLER_RE = re.compile(
    r"(?:吧|呀|啊|哦|呢|好不好|好吗|看看|试试|的衣服|衣服|\s+please|\s+now)$",
    re.IGNORECASE,
)


def _match_phrase(text: str, phrase: str) -> bool:
    if not phrase:
        return False
    if phrase.isascii():
        return bool(
            re.search(rf"(?<![a-z0-9_]){re.escape(phrase)}(?![a-z0-9_])", text, re.IGNORECASE)
        )
    return phrase in text


def parse_wardrobe_voice_intent(
    text: str | None,
    *,
    known_outfits: Iterable[WardrobeOutfitRecord] | None = None,
) -> WardrobeVoiceIntent | None:
    """从自然语言口语中解析全身换装、氛围粒子或 AI 定制新衣意图；非换装对话返回 None。"""
    if not text or not isinstance(text, str):
        return None
    cleaned = text.strip()
    if not cleaned or len(cleaned) > 120:
        return None

    # 1. 问答 / 查天气 / 问价闲聊一律放行，绝不误触发变装
    if _QUESTION_GUARD_RE.search(cleaned):
        return None

    # 1.5 非衣橱上下文（讨论 Grok/模型/系统设置/代码/话题等）且无显式服装词时严禁误劫持
    if _NON_WARDROBE_CONTEXT_RE.search(cleaned) and not _EXPLICIT_WARDROBE_HINT_RE.search(cleaned):
        return None

    lowered = cleaned.lower()

    # 2. 切回原版 / 恢复默认 / 脱装
    for kw in _RESET_TO_DEFAULT_PATTERNS:
        if _match_phrase(lowered, kw):
            return WardrobeVoiceIntent(
                action="clear_all",
                outfit_id="default",
                effect="none",
                clear_all=True,
                reply_zh=t("wardrobe.voice.clear_all", lang="zh-CN"),
                reply_en=t("wardrobe.voice.clear_all", lang="en"),
            )

    has_action = bool(_DRESS_ACTION_RE.search(cleaned))
    has_effect_action = bool(_EFFECT_ACTION_RE.search(cleaned))

    # 3. 检查同时提到的氛围粒子（可能单独开/关，也可能与全身穿搭伴随）
    detected_effect: str | None = None
    matched_effect_len = 0
    if _STOP_EFFECT_RE.search(cleaned):
        detected_effect = "none"
    else:
        for fx_id, phrases in _EFFECT_VOICE_PATTERNS:
            for p in phrases:
                if _match_phrase(lowered, p):
                    detected_effect = fx_id
                    matched_effect_len = max(matched_effect_len, len(p))
                    break
            if detected_effect is not None:
                break

    # 4. 优先匹配衣橱中已有套装（动态涵盖 4 套内置 + 用户未来 AI 定制的全部全身套装）
    candidates: list[tuple[str, str, str, str, list[str]]] = []
    if known_outfits is not None:
        for rec in known_outfits:
            kws = [rec.name_zh, rec.name_en, rec.id, *rec.tags]
            candidates.append((rec.id, rec.name_zh, rec.name_en, rec.default_effect, kws))
    else:
        for spec in BUILTIN_OUTFIT_SPECS:
            kws = [str(spec["name_zh"]), str(spec["name_en"]), str(spec["id"]), *spec["tags"]]
            candidates.append(
                (
                    str(spec["id"]),
                    str(spec["name_zh"]),
                    str(spec["name_en"]),
                    str(spec["default_effect"]),
                    kws,
                )
            )

    matched_outfit: tuple[str, str, str, str] | None = None
    best_kw_len = 0
    for oid, name_zh, name_en, default_fx, kws in candidates:
        for kw in kws:
            kw_clean = kw.strip().lower()
            if len(kw_clean) < 2:
                continue
            if _match_phrase(lowered, kw_clean) and len(kw_clean) > best_kw_len:
                matched_outfit = (oid, name_zh, name_en, default_fx)
                best_kw_len = len(kw_clean)

    if matched_outfit is not None:
        oid, name_zh, name_en, default_fx = matched_outfit
        # 默认套装标签（如“默认/经典/default/original”）较泛，必须伴随明确外观/衣橱语境
        if oid == "default" and not _DEFAULT_OUTFIT_CONTEXT_RE.search(cleaned):
            return None
        # 较长句若没有明确换装动词且只擦边提到短词（如“今天看到一件雨衣很好玩”），不误触发
        stripped_core = cleaned.strip(" .,!?;:，。！？；：")
        is_direct_name = len(stripped_core) <= best_kw_len + 4
        if not has_action and not is_direct_name and len(cleaned) > 14:
            return None
        eff = detected_effect if detected_effect is not None else default_fx
        if oid == "default":
            reply_zh = t("wardrobe.voice.default_outfit", lang="zh-CN")
            reply_en = t("wardrobe.voice.default_outfit", lang="en")
        elif eff != "none":
            reply_zh = t(
                "wardrobe.voice.install_with_effect",
                lang="zh-CN",
                outfit_name=name_zh,
                effect_label=effect_label(eff, "zh-CN"),
            )
            reply_en = t(
                "wardrobe.voice.install_with_effect",
                lang="en",
                outfit_name=name_en,
                effect_label=effect_label(eff, "en"),
            )
        else:
            reply_zh = t("wardrobe.voice.install_outfit", lang="zh-CN", outfit_name=name_zh)
            reply_en = t("wardrobe.voice.install_outfit", lang="en", outfit_name=name_en)
        return WardrobeVoiceIntent(
            action="install_outfit",
            outfit_id=oid,
            effect=eff,
            clear_all=False,
            reply_zh=reply_zh,
            reply_en=reply_en,
        )

    # 5. 纯氛围粒子指令（未命中套装）
    if detected_effect is not None:
        if detected_effect == "none":
            return WardrobeVoiceIntent(
                action="set_effect",
                effect="none",
                reply_zh=t("wardrobe.voice.effect_off", lang="zh-CN"),
                reply_en=t("wardrobe.voice.effect_off", lang="en"),
            )
        stripped_core = cleaned.strip(" .,!?;:，。！？；：")
        is_direct_effect = len(stripped_core) <= matched_effect_len + 4
        if not has_action and not has_effect_action and not is_direct_effect and len(cleaned) > 14:
            return None
        return WardrobeVoiceIntent(
            action="set_effect",
            effect=detected_effect,
            reply_zh=t(
                "wardrobe.voice.effect_on",
                lang="zh-CN",
                effect_label=effect_label(detected_effect, "zh-CN"),
            ),
            reply_en=t(
                "wardrobe.voice.effect_on",
                lang="en",
                effect_label=effect_label(detected_effect, "en"),
            ),
        )

    # 6. 衣橱里没有的新造型 → 触发 AI 无限衣橱工坊后台现做
    if has_action:
        for rx in _CUSTOM_OUTFIT_EXTRACT_RES:
            m = rx.search(cleaned)
            if not m:
                continue
            raw_desc = m.group(1).strip(" ，。,.!！?？\"'「」《》")
            raw_desc = _TRAILING_FILLER_RE.sub("", raw_desc).strip()
            if len(raw_desc) < 2:
                continue
            if not _OUTFIT_NOUN_HINT_RE.search(raw_desc):
                continue
            return WardrobeVoiceIntent(
                action="custom_outfit",
                custom_prompt=raw_desc,
                reply_zh=t("wardrobe.voice.custom_outfit", lang="zh-CN", prompt=raw_desc),
                reply_en=t("wardrobe.voice.custom_outfit", lang="en", prompt=raw_desc),
            )

    return None


__all__ = [
    "BBDV_MAGIC",
    "BUILTIN_OUTFIT_SPECS",
    "MAX_OUTFIT_BBDV_BYTES",
    "MIN_OUTFIT_BBDV_BYTES",
    "WARDROBE_ALLOWED_WEATHERS",
    "WARDROBE_EFFECTS",
    "WARDROBE_EFFECT_IDS",
    "WARDROBE_EFFECT_LABELS_EN",
    "WARDROBE_EFFECT_LABELS_ZH",
    "WARDROBE_WEATHER_OPTIONS",
    "AutoWardrobeRecommendation",
    "WardrobeAutoRules",
    "WardrobeOutfitRecord",
    "WardrobeStore",
    "WardrobeVoiceIntent",
    "compute_file_sha256_cached",
    "default_wardrobe_state",
    "describe_wardrobe",
    "describe_wardrobe_zh",
    "effect_label",
    "evaluate_auto_wardrobe_rule",
    "get_wardrobe_catalog",
    "merge_wardrobe_state",
    "normalize_effect_value",
    "parse_wardrobe_voice_intent",
    "validate_outfit_id",
]
