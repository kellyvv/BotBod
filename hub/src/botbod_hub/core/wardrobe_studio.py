"""BotBod AI 无限衣橱工坊：异步定制 60 FPS 全身一体化套装的任务状态机与生成后端。

支持：
1. 状态机：queued -> generating_cover -> generating_clips -> packing_bbdv -> installing -> done；
2. 真实锁脸定妆 + 60 FPS 渲染 + BBDV01 打包后端（密钥仅运行期按需读取，严禁硬编码）；
3. 可注入离线模拟后端协议，便于端到端自动化测试毫秒级验证整条制衣入库与无线变身闭环。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from botbod_hub.core.wardrobe import (
    BBDV_MAGIC,
    WardrobeOutfitRecord,
    WardrobeStore,
    _find_repo_root,
    _now_ms,
    validate_outfit_id,
)
from botbod_hub.i18n import normalize_lang, t

logger = logging.getLogger(__name__)

_STUDIO_STAGES: dict[str, tuple[int, str]] = {
    "queued": (5, "wardrobe.studio.stage.queued"),
    "generating_cover": (22, "wardrobe.studio.stage.generating_cover"),
    "generating_clips": (55, "wardrobe.studio.stage.generating_clips"),
    "packing_bbdv": (85, "wardrobe.studio.stage.packing_bbdv"),
    "installing": (95, "wardrobe.studio.stage.installing"),
    "completed": (100, "wardrobe.studio.stage.completed"),
    "failed": (0, "wardrobe.studio.stage.failed"),
}


def _stage_labels(status: str) -> tuple[int, str, str]:
    default_pct, key = _STUDIO_STAGES.get(status, (0, ""))
    if not key:
        return 0, status, status
    return default_pct, t(key, lang="zh-CN"), t(key, lang="en")

_ACCENT_PALETTE: tuple[tuple[str, int], ...] = (
    ("#a855f7", 0xA855F7),
    ("#ec4899", 0xEC4899),
    ("#06b6d4", 0x06B6D4),
    ("#10b981", 0x10B981),
    ("#f97316", 0xF97316),
    ("#3b82f6", 0x3B82F6),
)

_CUSTOM_8_CLIPS: tuple[dict[str, Any], ...] = (
    {
        "state_id": 0,
        "clip": "idle",
        "target_frames": 84,
        "is_loop": True,
        "blink_crop": False,
        "motion_desc": (
            "stands peacefully in place doing a gentle lifelike resting breath cycle, "
            "soft belly and chest rise and fall softly, headwear and fabric follow calm breathing"
        ),
    },
    {
        "state_id": 6,
        "clip": "idle_blink",
        "target_frames": 24,
        "is_loop": False,
        "blink_crop": True,
        "motion_desc": (
            "stays almost completely still in neutral centered pose and performs one clean "
            "adorable blink closing both glossy black dot eyes briefly and smoothly reopening"
        ),
    },
    {
        "state_id": 1,
        "clip": "waking",
        "target_frames": 88,
        "is_loop": True,
        "blink_crop": False,
        "motion_desc": (
            "perks up attentively to listen closely, leaning slightly forward, tilting its head "
            "eagerly to one side with natural fabric physics and an encouraging tiny nod"
        ),
    },
    {
        "state_id": 2,
        "clip": "working",
        "target_frames": 92,
        "is_loop": True,
        "blink_crop": False,
        "motion_desc": (
            "shifts into cozy focused work mode, tilting its head thoughtfully as both short paws "
            "gesture gently in front of its chest with a soft subtle creative glow"
        ),
    },
    {
        "state_id": 3,
        "clip": "making_something",
        "target_frames": 88,
        "is_loop": True,
        "blink_crop": False,
        "motion_desc": (
            "happily chats and explains with warmth, tiny mouth opening and closing naturally, "
            "head nodding expressively with conversational rhythm and cheerful paw gestures"
        ),
    },
    {
        "state_id": 4,
        "clip": "waiting_for_subagents",
        "target_frames": 88,
        "is_loop": True,
        "blink_crop": False,
        "motion_desc": (
            "tilts its round head curiously to the left, raising one fluffy paw near its cheek "
            "in adorable curiosity while blinking softly, then tilting slightly to the other side"
        ),
    },
    {
        "state_id": 5,
        "clip": "milestone_level_up",
        "target_frames": 88,
        "is_loop": False,
        "blink_crop": False,
        "motion_desc": (
            "does a delighted cheerful low celebration bounce in place raising both dressed arms "
            "to shoulder height with happy crescent smiling eyes before landing softly back"
        ),
    },
    {
        "state_id": 11,
        "clip": "touch_pet",
        "target_frames": 88,
        "is_loop": False,
        "blink_crop": False,
        "motion_desc": (
            "squishes down softly with pure cozy bliss, nuzzling side to side with happy curved "
            "crescent smiles and rosy cheeks, solo character centered on pure black background"
        ),
    },
)


def _slugify_outfit_id(prompt: str) -> str:
    ascii_part = re.sub(r"[^a-z0-9]+", "_", prompt.lower()).strip("_")
    suffix = hashlib.sha1(prompt.encode("utf-8")).hexdigest()[:6]
    if len(ascii_part) >= 3:
        cand = f"ai_{ascii_part[:22]}_{suffix}"
    else:
        cand = f"ai_outfit_{suffix}"
    return validate_outfit_id(cand[:40])


def _pick_accent(prompt: str) -> tuple[str, int]:
    idx = int(hashlib.md5(prompt.encode("utf-8")).hexdigest()[:4], 16) % len(_ACCENT_PALETTE)
    return _ACCENT_PALETTE[idx]


@dataclass
class GeneratedOutfitArtifact:
    """AI 生成器产出的单套全身穿搭实体成果。"""

    bbdv_path: Path
    cover_path: Path | None = None
    pack_id: str = ""
    clip_count: int = 8
    frame_count: int = 453
    default_effect: str = "none"
    name_zh: str = ""
    name_en: str = ""
    description_zh: str = ""


ProgressCallback = Callable[[str, int, str | None], Awaitable[None]]


class OutfitGeneratorBackend(Protocol):
    """可插拔 AI 全身服装生成后端协议（生产环境接 Gemini，测试可注入离线桩）。"""

    async def generate_outfit(
        self,
        *,
        job: WardrobeCustomJob,
        work_dir: Path,
        on_progress: ProgressCallback,
    ) -> GeneratedOutfitArtifact: ...


@dataclass
class WardrobeCustomJob:
    """单次 AI 定制全身新衣异步任务状态记录。"""

    job_id: str
    prompt: str
    outfit_id: str
    name_zh: str
    name_en: str
    node_id: str | None = None
    auto_install: bool = True
    status: str = "queued"
    progress_pct: int = 5
    stage_label_zh: str = "排队等待裁缝间空闲"
    stage_label_en: str = "Queued in studio"
    detail: str = ""
    detail_en: str = ""
    error: str = ""
    error_en: str = ""
    result_outfit_id: str | None = None
    created_at_ms: int = field(default_factory=_now_ms)
    updated_at_ms: int = field(default_factory=_now_ms)

    def to_dict(self, *, lang: str | None = None) -> dict[str, Any]:
        resolved = normalize_lang(lang) if lang is not None else "zh-CN"
        is_en = resolved == "en"
        stage_label = (
            (self.stage_label_en or self.stage_label_zh)
            if is_en
            else (self.stage_label_zh or self.stage_label_en)
        )
        detail_val = (self.detail_en or self.detail) if is_en else self.detail
        error_val = (self.error_en or self.error) if is_en else self.error
        return {
            "job_id": self.job_id,
            "prompt": self.prompt,
            "outfit_id": self.outfit_id,
            "name_zh": self.name_zh,
            "name_en": self.name_en,
            "node_id": self.node_id,
            "auto_install": bool(self.auto_install),
            "status": self.status,
            "progress_pct": int(self.progress_pct),
            "stage_label": stage_label,
            "stage_label_zh": self.stage_label_zh,
            "stage_label_en": self.stage_label_en,
            "detail": detail_val,
            "detail_zh": self.detail,
            "detail_en": self.detail_en or self.detail,
            "error": error_val,
            "error_zh": self.error,
            "error_en": self.error_en or self.error,
            "result_outfit_id": self.result_outfit_id,
            "created_at_ms": int(self.created_at_ms),
            "updated_at_ms": int(self.updated_at_ms),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> WardrobeCustomJob:
        return cls(
            job_id=str(raw.get("job_id") or ""),
            prompt=str(raw.get("prompt") or ""),
            outfit_id=str(raw.get("outfit_id") or ""),
            name_zh=str(raw.get("name_zh") or ""),
            name_en=str(raw.get("name_en") or ""),
            node_id=str(raw["node_id"]) if raw.get("node_id") else None,
            auto_install=bool(raw.get("auto_install", True)),
            status=str(raw.get("status") or "failed"),
            progress_pct=int(raw.get("progress_pct") or 0),
            stage_label_zh=str(raw.get("stage_label_zh") or ""),
            stage_label_en=str(raw.get("stage_label_en") or ""),
            detail=str(raw.get("detail_zh") or raw.get("detail") or ""),
            detail_en=str(raw.get("detail_en") or ""),
            error=str(raw.get("error_zh") or raw.get("error") or ""),
            error_en=str(raw.get("error_en") or ""),
            result_outfit_id=str(raw["result_outfit_id"]) if raw.get("result_outfit_id") else None,
            created_at_ms=int(raw.get("created_at_ms") or _now_ms()),
            updated_at_ms=int(raw.get("updated_at_ms") or _now_ms()),
        )


def _resolve_runtime_gemini_api_key() -> str | None:
    """运行期按需读取 Gemini API 密钥（环境变量优先，其次解析本机 YAML 配置；绝不硬编码）。"""
    env_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_key:
        return env_key
    cfg_path = Path.home() / ".config" / "gemini-api" / "config.yaml"
    if not cfg_path.is_file():
        return None
    try:
        raw_text = cfg_path.read_text(encoding="utf-8")
        try:
            import yaml

            parsed = yaml.safe_load(raw_text) or {}
            if isinstance(parsed, dict):
                sec = parsed.get("security")
                if isinstance(sec, dict) and str(sec.get("api_key") or "").strip():
                    return str(sec["api_key"]).strip()
                if str(parsed.get("api_key") or "").strip():
                    return str(parsed["api_key"]).strip()
        except Exception:  # noqa: BLE001
            pass
        for line in raw_text.splitlines():
            stripped = line.strip()
            if stripped.startswith("api_key:"):
                val = stripped.split(":", 1)[1].strip().strip('"').strip("'")
                if val:
                    return val
    except OSError:
        return None
    return None


def _clean_amoled_black_bg(arr: Any, *, bg_thresh: int = 14, feather: int = 12) -> Any:
    """纯黑 AMOLED 背景净化与柔边羽化（消除暗灰底噪，确保 466x466 圆屏无灰边）。"""
    import numpy as np

    f = arr.astype(np.float32)
    luma = f.max(axis=2)
    alpha = np.clip((luma - float(bg_thresh)) / float(max(1, feather)), 0.0, 1.0)
    out = np.clip(np.rint(f * alpha[:, :, None]), 0, 255).astype(np.uint8)
    out[luma <= bg_thresh] = 0
    return out


def _normalize_cover_and_16x9(
    src_img: Any,
    cover_path: Path,
    frame_16x9_path: Path,
    *,
    cover_size: int = 512,
    target_h_ratio: float = 0.725,
) -> None:
    """将 1:1 定妆原图纯黑净化并居中留边，输出 512x512 封面与 1280x720 纯黑基准帧。"""
    import numpy as np
    from PIL import Image

    arr = np.asarray(src_img.convert("RGB"), dtype=np.uint8)
    clean = _clean_amoled_black_bg(arr, bg_thresh=14, feather=12)
    mask = clean.max(axis=2) > 12
    ys, xs = np.nonzero(mask)
    if ys.size == 0:
        raise RuntimeError(t("wardrobe.studio.error.empty_cover_foreground"))
    x0, y0, x1, y1 = int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1
    crop = Image.fromarray(clean[y0:y1, x0:x1], mode="RGB")
    cw, ch = crop.size

    # 1. 输出 512x512 控制台高清定妆封面
    cover_scale = (cover_size * 0.82) / float(max(cw, ch))
    nw, nh = max(1, int(round(cw * cover_scale))), max(1, int(round(ch * cover_scale)))
    cover_canvas = Image.new("RGB", (cover_size, cover_size), (0, 0, 0))
    cover_canvas.paste(
        crop.resize((nw, nh), Image.Resampling.LANCZOS),
        ((cover_size - nw) // 2, (cover_size - nh) // 2),
    )
    cover_path.parent.mkdir(parents=True, exist_ok=True)
    cover_canvas.save(cover_path, "PNG")

    # 2. 输出 1280x720 纯黑 16:9 基准帧（严控角色落入中心 720x720 安全圆）
    w16, h16 = 1280, 720
    s16 = min((h16 * target_h_ratio) / float(ch), (h16 * 0.72) / float(cw))
    rw, rh = max(1, int(round(cw * s16))), max(1, int(round(ch * s16)))
    f16 = Image.new("RGB", (w16, h16), (0, 0, 0))
    px = (w16 - rw) // 2
    py = max(72, min(h16 - rh - 56, int(round(h16 * 0.515 - rh * 0.5))))
    f16.paste(crop.resize((rw, rh), Image.Resampling.LANCZOS), (px, py))
    frame_16x9_path.parent.mkdir(parents=True, exist_ok=True)
    f16.save(frame_16x9_path, "PNG")


def _blend_endpoints(frames: list[Any], anchor: Any, *, blend_n: int = 5) -> list[Any]:
    """将剪辑首尾数帧向锚点基准帧平滑融合，确保首尾无缝闭环。"""
    import numpy as np

    if not frames:
        return []
    out = [f.copy() for f in frames]
    bn = min(blend_n, max(1, len(out) // 6))
    a0 = anchor.astype(np.float32)
    for i in range(bn):
        t = i / float(bn)
        w = t * t * (3.0 - 2.0 * t)
        out[i] = np.clip(
            np.rint(a0 * (1.0 - w) + out[i].astype(np.float32) * w), 0, 255
        ).astype(np.uint8)
        idx = len(out) - 1 - i
        out[idx] = np.clip(
            np.rint(a0 * (1.0 - w) + out[idx].astype(np.float32) * w), 0, 255
        ).astype(np.uint8)
    out[0] = anchor.copy()
    out[-1] = anchor.copy()
    return out


class GeminiOutfitGeneratorBackend:
    """生产级 AI 制衣后端：母版锁脸定妆 -> 并发 60 FPS 动作生成 -> 纯黑归一化 -> pack_bbdv.py。"""

    def __init__(self, *, repo_root: Path | None = None) -> None:
        self._repo_root = repo_root or _find_repo_root()

    async def generate_outfit(
        self,
        *,
        job: WardrobeCustomJob,
        work_dir: Path,
        on_progress: ProgressCallback,
    ) -> GeneratedOutfitArtifact:
        api_key = _resolve_runtime_gemini_api_key()
        if not api_key:
            raise RuntimeError(t("wardrobe.studio.error.missing_api_key"))
        if self._repo_root is None:
            raise RuntimeError(t("wardrobe.studio.error.missing_repo_root"))

        anchor_path = self._repo_root / "var" / "jolly_video_poc" / "jolly_anchor_1x1.png"
        if not anchor_path.is_file():
            anchor_path = self._repo_root / "var" / "wardrobe_outfits" / "default" / "cover.png"
        pack_script = self._repo_root / "firmware" / "assets" / "avatar3d" / "pack_bbdv.py"
        if not anchor_path.is_file() or not pack_script.is_file():
            raise RuntimeError(t("wardrobe.studio.error.missing_anchor_or_packer"))

        work_dir.mkdir(parents=True, exist_ok=True)
        cover_path = work_dir / "cover.png"
        frame_16x9_path = work_dir / "frame_idle_16x9.png"
        bbdv_path = work_dir / f"{job.outfit_id}_466.bbdv"
        manifest_out = work_dir / f"{job.outfit_id}_466_manifest.json"

        await on_progress(
            "generating_cover",
            20,
            t("wardrobe.studio.detail.generating_cover", lang="zh-CN", name=job.name_zh),
        )
        await asyncio.to_thread(
            self._generate_cover_sync,
            api_key,
            anchor_path,
            cover_path,
            frame_16x9_path,
            job.prompt,
        )

        await on_progress(
            "generating_clips",
            45,
            t("wardrobe.studio.detail.generating_clips", lang="zh-CN"),
        )
        frames_root = work_dir / "bbdv_frames"
        await asyncio.to_thread(
            self._generate_and_normalize_clips_sync,
            api_key,
            frame_16x9_path,
            work_dir,
            frames_root,
            job.prompt,
        )

        await on_progress(
            "packing_bbdv",
            85,
            t("wardrobe.studio.detail.packing_bbdv", lang="zh-CN"),
        )
        pack_report = await asyncio.to_thread(
            self._pack_bbdv_sync,
            pack_script,
            frames_root,
            bbdv_path,
            manifest_out,
            job.outfit_id,
        )

        return GeneratedOutfitArtifact(
            bbdv_path=bbdv_path,
            cover_path=cover_path,
            pack_id=str(pack_report.get("pack_id") or job.outfit_id[:20]),
            clip_count=int(pack_report.get("clip_count") or len(_CUSTOM_8_CLIPS)),
            frame_count=int(pack_report.get("frame_count") or 453),
            default_effect="none",
            name_zh=job.name_zh,
            name_en=job.name_en,
            description_zh=t("wardrobe.studio.description", lang="zh-CN", prompt=job.prompt),
        )

    def _generate_cover_sync(
        self,
        api_key: str,
        anchor_path: Path,
        cover_path: Path,
        frame_16x9_path: Path,
        prompt: str,
    ) -> None:
        import io

        from google import genai
        from google.genai import types
        from PIL import Image

        client = genai.Client(api_key=api_key)
        anchor_img = Image.open(anchor_path).convert("RGB")
        full_prompt = (
            "Keep the exact same adorable plush white character face, small glossy solid black dot "
            "eyes (no white sclera), rosy blush cheeks, tiny curved smile, soft cream-white fur "
            f"proportions and head-to-body ratio from the reference image. Dress the character in "
            f"a cohesive 3D full-body outfit: {prompt}. Realistic soft fabric folds, natural fur "
            "compression and contact shadows, centered full-body portrait isolated on 100% pure "
            "solid pitch-black #000000 background, no text, no watermark."
        )
        resp = client.models.generate_content(
            model="gemini-2.5-flash-image",
            contents=[anchor_img, full_prompt],
            config=types.GenerateContentConfig(response_modalities=["IMAGE"]),
        )
        saved_img: Any = None
        for part in getattr(resp, "parts", []) or []:
            inline = getattr(part, "inline_data", None)
            if inline and getattr(inline, "data", None):
                saved_img = Image.open(io.BytesIO(inline.data)).convert("RGB")
                break
        if saved_img is None:
            raise RuntimeError(t("wardrobe.studio.error.no_cover_image"))
        _normalize_cover_and_16x9(saved_img, cover_path, frame_16x9_path)

    def _generate_and_normalize_clips_sync(
        self,
        api_key: str,
        frame_16x9_path: Path,
        work_dir: Path,
        frames_root: Path,
        prompt: str,
    ) -> None:
        """并发调用已实证的 gemini-omni-1.2-flash 生成 8 组 3s 720p 视频，补帧并输出标准目录。"""
        import shutil
        import tempfile
        import time
        from concurrent.futures import ThreadPoolExecutor, as_completed

        import numpy as np
        from google import genai
        from google.genai import types
        from PIL import Image

        ffmpeg_bin = shutil.which("ffmpeg") or "/opt/homebrew/opt/ffmpeg@4/bin/ffmpeg"
        ffprobe_bin = shutil.which("ffprobe") or "/opt/homebrew/opt/ffmpeg@4/bin/ffprobe"

        # 1. 上传纯黑 16:9 基准帧并等待 ACTIVE
        up_client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(api_version="v1beta", timeout=180_000),
        )
        up = up_client.files.upload(file=str(frame_16x9_path), config={"mime_type": "image/png"})
        anchor_uri = ""
        for _ in range(30):
            meta = up_client.files.get(name=up.name)
            st_str = str(getattr(meta, "state", "")).upper()
            if "ACTIVE" in st_str:
                anchor_uri = str(getattr(meta, "uri", None) or getattr(up, "uri", "") or "")
                break
            if "FAILED" in st_str:
                raise RuntimeError(t("wardrobe.studio.error.upload_failed"))
            time.sleep(1.0)
        if not anchor_uri:
            raise RuntimeError(t("wardrobe.studio.error.upload_timeout"))

        clips_dir = work_dir / "clips_mp4"
        clips_dir.mkdir(parents=True, exist_ok=True)
        frames_root.mkdir(parents=True, exist_ok=True)

        # 制作 466x466 中心锚点帧供首尾平滑归位融合
        im16 = Image.open(frame_16x9_path).convert("RGB")
        sw, sh = im16.size
        cs = min(sw, sh)
        anchor_466 = _clean_amoled_black_bg(
            np.asarray(
                im16.crop(((sw - cs) // 2, (sh - cs) // 2, (sw + cs) // 2, (sh + cs) // 2)).resize(
                    (466, 466), Image.Resampling.LANCZOS
                ),
                dtype=np.uint8,
            )
        )

        def _gen_one_clip(tpl: dict[str, Any]) -> tuple[dict[str, Any], Path]:
            clip_name = str(tpl["clip"])
            state_id = int(tpl["state_id"])
            mp4_out = clips_dir / f"{state_id:02d}_{clip_name}.mp4"
            full_prompt = (
                "Use this image as both the starting frame and the final frame for a seamless "
                f"loop. The dressed plush creature wearing {prompt} {tpl['motion_desc']}. "
                "Single unbroken static locked-off camera shot on a 100% pure solid pitch-black "
                "#000000 background, identical face and outfit, zero camera movement, keep head "
                "and headwear strictly inside the central safe circular zone. Silent, no text."
            )
            input_parts = [
                {"type": "image", "uri": anchor_uri, "mime_type": "image/png"},
                {"type": "image", "uri": anchor_uri, "mime_type": "image/png"},
                {"type": "text", "text": full_prompt},
            ]
            last_err = ""
            for attempt in range(1, 4):
                try:
                    cli = genai.Client(
                        api_key=api_key,
                        http_options=types.HttpOptions(api_version="v1beta", timeout=600_000),
                    )
                    inter = cli.interactions.create(
                        model="gemini-omni-1.2-flash",
                        input=input_parts,
                        response_format={
                            "type": "video",
                            "delivery": "uri",
                            "aspect_ratio": "16:9",
                            "duration": "3s",
                            "resolution": "720p",
                        },
                    )
                    out_vid = getattr(inter, "output_video", None)
                    vid_uri = getattr(out_vid, "uri", None) if out_vid is not None else None
                    if not vid_uri:
                        raise RuntimeError(
                            t("wardrobe.studio.error.clip_missing_uri", clip_name=clip_name)
                        )
                    video_bytes = cli.files.download(file=vid_uri)
                    if not video_bytes or len(video_bytes) < 40_000:
                        raise RuntimeError(
                            t("wardrobe.studio.error.clip_download_invalid", clip_name=clip_name)
                        )
                    mp4_out.write_bytes(video_bytes)
                    return tpl, mp4_out
                except Exception as exc:  # noqa: BLE001
                    last_err = str(exc).replace(api_key, "[REDACTED]")[:220]
                    if attempt < 3:
                        time.sleep(min(6, attempt * 2))
            raise RuntimeError(
                t("wardrobe.studio.error.clip_gen_failed", clip_name=clip_name, error=last_err)
            )

        # 2. 并发生成 8 段 3s 720p 视频
        generated: list[tuple[dict[str, Any], Path]] = []
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(_gen_one_clip, tpl) for tpl in _CUSTOM_8_CLIPS]
            for fut in as_completed(futs):
                generated.append(fut.result())

        # 3. 逐段中心正方形裁剪 + 60 FPS 插帧抽帧 + 纯黑归一化 + 首尾锚点平滑归位
        clips_meta: dict[str, Any] = {}
        for tpl, mp4_path in generated:
            clip_name = str(tpl["clip"])
            target_n = int(tpl["target_frames"])
            probe = subprocess.check_output(
                [
                    ffprobe_bin,
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=width,height",
                    "-of",
                    "json",
                    str(mp4_path),
                ],
                text=True,
            )
            st = json.loads(probe)["streams"][0]
            vw, vh = int(st["width"]), int(st["height"])
            crop_side = min(vw, vh)
            vf = (
                f"crop={crop_side}:{crop_side}:{(vw - crop_side) // 2}:{(vh - crop_side) // 2},"
                "scale=466:466:flags=lanczos,"
                "minterpolate=fps=60:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1"
            )
            with tempfile.TemporaryDirectory() as tmp_d:
                tmp_dir = Path(tmp_d)
                subprocess.run(
                    [
                        ffmpeg_bin,
                        "-y",
                        "-v",
                        "error",
                        "-i",
                        str(mp4_path),
                        "-vf",
                        vf,
                        str(tmp_dir / "raw_%04d.png"),
                    ],
                    check=True,
                    capture_output=True,
                )
                raw_files = sorted(tmp_dir.glob("raw_*.png"))
                if not raw_files:
                    raise RuntimeError(
                        t("wardrobe.studio.error.clip_frames_empty", clip_name=clip_name)
                    )
                raw_frames = [
                    _clean_amoled_black_bg(
                        np.asarray(Image.open(rf).convert("RGB"), dtype=np.uint8)
                    )
                    for rf in raw_files
                ]

            if tpl.get("blink_crop") and len(raw_frames) >= 24:
                eye_ref = anchor_466[115:235, 145:321].astype(np.float32)
                scores = [
                    float(np.abs(fr[115:235, 145:321].astype(np.float32) - eye_ref).mean())
                    for fr in raw_frames
                ]
                lo = min(6, len(scores) // 4)
                hi = max(lo + 1, len(scores) - lo)
                peak = lo + int(np.argmax(scores[lo:hi]))
                s0 = max(0, peak - 16)
                s1 = min(len(raw_frames), s0 + 32)
                s0 = max(0, s1 - 32)
                sub = raw_frames[s0:s1]
                idxs = np.linspace(0, len(sub) - 1, target_n).round().astype(int)
                final_frames = _blend_endpoints([sub[int(i)] for i in idxs], anchor_466, blend_n=4)
            else:
                idxs = np.linspace(0, len(raw_frames) - 1, target_n).round().astype(int)
                final_frames = _blend_endpoints(
                    [raw_frames[int(i)] for i in idxs], anchor_466, blend_n=5
                )

            clip_frame_dir = frames_root / clip_name
            clip_frame_dir.mkdir(parents=True, exist_ok=True)
            for old_png in clip_frame_dir.glob("frame_*.png"):
                old_png.unlink()
            for idx, fr in enumerate(final_frames):
                Image.fromarray(fr, mode="RGB").save(clip_frame_dir / f"frame_{idx:04d}.png")

            clips_meta[clip_name] = {
                "state_id": int(tpl["state_id"]),
                "is_loop": bool(tpl["is_loop"]),
                "total_frames": len(final_frames),
            }

        (frames_root / "clips_meta.json").write_text(
            json.dumps(clips_meta, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def _pack_bbdv_sync(
        self,
        pack_script: Path,
        frames_root: Path,
        bbdv_path: Path,
        manifest_out: Path,
        outfit_id: str,
        *,
        verify_c: bool = True,
    ) -> dict[str, Any]:
        """调用官方 pack_bbdv.py 执行 466x466@60fps BC1 块级差分打包与 C11 零误差核验。"""
        cmd = [
            sys.executable,
            str(pack_script),
            "--frames-dir",
            str(frames_root),
            "--out",
            str(bbdv_path),
            "--manifest",
            str(manifest_out),
            "--pack-id",
            outfit_id[:20],
            "--edge",
            "466",
            "--fps",
            "60",
            "--codec",
            "bc1",
            "--bc1-rmse",
            "3.4",
            "--roi-protect",
            "--smooth-loop-tail",
            "3",
            "--mmu-hot-intro",
            "8",
            "--circle-outer",
            "0.985",
        ]
        if not verify_c:
            cmd.append("--no-c-verify")
        subprocess.run(cmd, check=True, capture_output=True, text=True)
        if manifest_out.is_file():
            return dict(json.loads(manifest_out.read_text(encoding="utf-8")))
        return {"pack_id": outfit_id[:20], "clip_count": len(_CUSTOM_8_CLIPS), "frame_count": 453}


JobUpdateHook = Callable[[WardrobeCustomJob], Awaitable[None]]
InstallOutfitHook = Callable[[str, str, str], Awaitable[None]]


class WardrobeStudio:
    """AI 无限衣橱工坊：管理后台定制全身新衣任务队列、进度推送、入库与自动无线变身。"""

    def __init__(
        self,
        store: WardrobeStore,
        *,
        backend: OutfitGeneratorBackend | None = None,
        on_job_updated: JobUpdateHook | None = None,
        on_install_ready: InstallOutfitHook | None = None,
    ) -> None:
        self.store = store
        self._backend: OutfitGeneratorBackend = backend or GeminiOutfitGeneratorBackend()
        self._on_job_updated = on_job_updated
        self._on_install_ready = on_install_ready
        self._jobs_path = self.store.root_dir / "studio_jobs.json"
        self._lock = threading.RLock()
        self._jobs: dict[str, WardrobeCustomJob] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._load_jobs()

    def set_backend(self, backend: OutfitGeneratorBackend) -> None:
        """替换生成后端（用于测试注入离线模拟生成器或切换渲染引擎）。"""
        self._backend = backend

    def _load_jobs(self) -> None:
        if not self._jobs_path.is_file():
            return
        try:
            raw = json.loads(self._jobs_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                with self._lock:
                    for item in raw[-40:]:
                        if isinstance(item, dict) and item.get("job_id"):
                            job = WardrobeCustomJob.from_dict(item)
                            if job.status not in ("completed", "failed"):
                                job.status = "failed"
                                job.error = t(
                                    "wardrobe.studio.error.interrupted_restart", lang="zh-CN"
                                )
                                job.error_en = t(
                                    "wardrobe.studio.error.interrupted_restart", lang="en"
                                )
                            self._jobs[job.job_id] = job
        except (OSError, ValueError, TypeError):
            pass

    def _save_jobs_locked(self) -> None:
        ordered = sorted(self._jobs.values(), key=lambda j: j.created_at_ms, reverse=True)[:40]
        tmp = self._jobs_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps([j.to_dict() for j in ordered], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, self._jobs_path)

    def list_jobs(self, *, limit: int = 20, lang: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            ordered = sorted(self._jobs.values(), key=lambda j: j.created_at_ms, reverse=True)
            return [j.to_dict(lang=lang) for j in ordered[: max(1, int(limit))]]

    def get_job(self, job_id: str, *, lang: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(str(job_id or "").strip())
            return job.to_dict(lang=lang) if job is not None else None

    def active_job_summary(self) -> tuple[str, str]:
        """返回供微雪 1.75C 圆屏衣橱菜单展示的当前定制进度摘要（无进行中任务则返回空串）。"""
        with self._lock:
            active = [
                j
                for j in self._jobs.values()
                if j.status
                in ("queued", "generating_cover", "generating_clips", "packing_bbdv", "installing")
            ]
            if not active:
                return "", ""
            latest = max(active, key=lambda j: j.updated_at_ms)
            zh = f"定制中:{latest.name_zh} {latest.progress_pct}%"
            en = f"AI:{latest.progress_pct}%"
            return zh, en

    async def submit_custom_job(
        self,
        *,
        prompt: str,
        name_zh: str | None = None,
        name_en: str | None = None,
        node_id: str | None = None,
        auto_install: bool = True,
        lang: str | None = None,
    ) -> WardrobeCustomJob:
        """提交一件 AI 定制全身新衣异步任务并立即返回任务句柄。"""
        clean_prompt = str(prompt or "").strip()
        if len(clean_prompt) < 2 or len(clean_prompt) > 120:
            raise ValueError(t("wardrobe.studio.error.prompt_length", lang=lang))

        outfit_id = _slugify_outfit_id(clean_prompt)
        # 若同描述已重复定制，追加短随机后缀防 ID 冲突
        if self.store.get_outfit(outfit_id) is not None:
            outfit_id = validate_outfit_id(f"{outfit_id[:32]}_{uuid.uuid4().hex[:4]}")

        resolved_zh = (str(name_zh or "").strip() or clean_prompt)[:20]
        resolved_en = (str(name_en or "").strip() or outfit_id.replace("_", " ").title())[:24]
        job_id = f"wdjob-{uuid.uuid4().hex[:10]}"
        pct, lbl_zh, lbl_en = _stage_labels("queued")

        job = WardrobeCustomJob(
            job_id=job_id,
            prompt=clean_prompt,
            outfit_id=outfit_id,
            name_zh=resolved_zh,
            name_en=resolved_en,
            node_id=str(node_id).strip() if node_id and str(node_id).strip() else None,
            auto_install=bool(auto_install),
            status="queued",
            progress_pct=pct,
            stage_label_zh=lbl_zh,
            stage_label_en=lbl_en,
            detail=t("wardrobe.studio.detail.queued", lang="zh-CN", name=resolved_zh),
            detail_en=t("wardrobe.studio.detail.queued", lang="en", name=resolved_en),
        )
        with self._lock:
            self._jobs[job_id] = job
            self._save_jobs_locked()

        await self._emit_update(job)
        task = asyncio.create_task(self._run_job(job_id), name=f"wardrobe-studio-{job_id}")
        self._tasks[job_id] = task
        task.add_done_callback(lambda _t, jid=job_id: self._tasks.pop(jid, None))
        return job

    async def _emit_update(self, job: WardrobeCustomJob) -> None:
        if self._on_job_updated is not None:
            with contextlib.suppress(Exception):
                await self._on_job_updated(job)

    async def _set_stage(
        self,
        job: WardrobeCustomJob,
        status: str,
        pct: int | None = None,
        detail: str | None = None,
        detail_en: str | None = None,
        error: str | None = None,
        error_en: str | None = None,
    ) -> None:
        default_pct, lbl_zh, lbl_en = _stage_labels(status)
        with self._lock:
            job.status = status
            job.progress_pct = default_pct if pct is None else max(0, min(100, int(pct)))
            job.stage_label_zh = lbl_zh
            job.stage_label_en = lbl_en
            if detail is not None:
                job.detail = detail
            if detail_en is not None:
                job.detail_en = detail_en
            elif detail is not None:
                if status == "generating_cover":
                    job.detail_en = t(
                        "wardrobe.studio.detail.generating_cover", lang="en", name=job.name_en
                    )
                elif status == "generating_clips":
                    job.detail_en = t("wardrobe.studio.detail.generating_clips", lang="en")
                elif status == "packing_bbdv":
                    job.detail_en = t("wardrobe.studio.detail.packing_bbdv", lang="en")
                else:
                    job.detail_en = lbl_en
            if error is not None:
                job.error = error
            if error_en is not None:
                job.error_en = error_en
            elif error is not None:
                job.error_en = error
            job.updated_at_ms = _now_ms()
            self._save_jobs_locked()
        await self._emit_update(job)

    async def _run_job(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            return
        work_dir = self.store.outfits_dir / job.outfit_id

        async def _progress_cb(stage: str, pct: int, detail: str | None = None) -> None:
            await self._set_stage(job, stage, pct=pct, detail=detail)

        try:
            artifact = await self._backend.generate_outfit(
                job=job,
                work_dir=work_dir,
                on_progress=_progress_cb,
            )
            accent, accent_hex = _pick_accent(job.prompt)
            rec: WardrobeOutfitRecord = self.store.register_custom_outfit(
                outfit_id=job.outfit_id,
                name_zh=artifact.name_zh or job.name_zh,
                name_en=artifact.name_en or job.name_en,
                bbdv_path=artifact.bbdv_path,
                cover_path=artifact.cover_path,
                description_zh=artifact.description_zh
                or t("wardrobe.studio.description", lang="zh-CN", prompt=job.prompt),
                accent=accent,
                accent_hex=accent_hex,
                pack_id=artifact.pack_id or job.outfit_id[:20],
                clip_count=artifact.clip_count,
                frame_count=artifact.frame_count,
                default_effect=artifact.default_effect,
                tags=[job.prompt, job.name_zh, job.name_en],
                prompt=job.prompt,
            )
            with self._lock:
                job.result_outfit_id = rec.id
                job.updated_at_ms = _now_ms()
                self._save_jobs_locked()

            if job.auto_install and job.node_id and self._on_install_ready is not None:
                await self._set_stage(
                    job,
                    "installing",
                    pct=95,
                    detail=t(
                        "wardrobe.studio.detail.installing",
                        lang="zh-CN",
                        name=rec.name_zh,
                        node_id=job.node_id,
                    ),
                    detail_en=t(
                        "wardrobe.studio.detail.installing",
                        lang="en",
                        name=rec.name_en or rec.name_zh,
                        node_id=job.node_id,
                    ),
                )
                try:
                    await self._on_install_ready(job.node_id, rec.id, rec.default_effect)
                except Exception as inst_exc:  # noqa: BLE001
                    logger.warning(
                        "AI 定制新衣入库后自动推送失败（已入库可随时手动切换）: %s", inst_exc
                    )

            size_mb = round(rec.size_bytes / (1024 * 1024), 2)
            await self._set_stage(
                job,
                "completed",
                pct=100,
                detail=t(
                    "wardrobe.studio.detail.completed",
                    lang="zh-CN",
                    name=rec.name_zh,
                    size_mb=size_mb,
                ),
                detail_en=t(
                    "wardrobe.studio.detail.completed",
                    lang="en",
                    name=rec.name_en or rec.name_zh,
                    size_mb=size_mb,
                ),
            )
        except asyncio.CancelledError:
            await self._set_stage(
                job,
                "failed",
                pct=0,
                error=t("wardrobe.studio.error.cancelled", lang="zh-CN"),
                error_en=t("wardrobe.studio.error.cancelled", lang="en"),
            )
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("AI 定制全身新衣任务 %s 失败: %s", job_id, exc)
            err_msg = str(exc)[:240]
            await self._set_stage(job, "failed", pct=0, error=err_msg, error_en=err_msg)

    async def wait_for_job(self, job_id: str, *, timeout_s: float = 15.0) -> dict[str, Any] | None:
        """等待指定后台定制任务结束（供测试或同步调用使用）。"""
        task = self._tasks.get(job_id)
        if task is not None:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout_s)
        return self.get_job(job_id)

    async def shutdown(self) -> None:
        tasks = list(self._tasks.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()


def build_minimal_valid_bbdv_bytes(pack_id: str = "custom-ai") -> bytes:
    """构造最小合法 BBDV01 格式字节流（带真实魔数头，供离线测试模拟打包产物使用）。"""
    header = bytearray(64)
    header[0:6] = BBDV_MAGIC
    pid = pack_id.encode("ascii", errors="ignore")[:20]
    header[16 : 16 + len(pid)] = pid
    return bytes(header) + b"\x00" * 192


__all__ = [
    "GeminiOutfitGeneratorBackend",
    "GeneratedOutfitArtifact",
    "OutfitGeneratorBackend",
    "WardrobeCustomJob",
    "WardrobeStudio",
    "build_minimal_valid_bbdv_bytes",
]
