# Copyright 2026 BotBod Contributors
# SPDX-License-Identifier: Apache-2.0
"""BotBod 原创 BBPIX01 像素形象生成器与自主编译工具。"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

ASSETS_DIR = Path(__file__).resolve().parent
if str(ASSETS_DIR) not in sys.path:
    sys.path.insert(0, str(ASSETS_DIR))

from pixel_pack import (  # noqa: E402
    ALLOWED_FORMATS,
    MAX_IMAGE_BYTES,
    AvatarError,
    Compilation,
    compile_image,
    validate_image_bounds,
    validate_pack,
)

DEFAULT_CANVAS_SIZE = 128


def _encode_png_deterministic(image: Image.Image) -> bytes:
    """以确定性参数将图像编码为静态 PNG 字节流，不附带时间戳等元信息。"""
    buf = io.BytesIO()
    image.save(buf, format="PNG", compress_level=9, optimize=False)
    return buf.getvalue()


def draw_botbod_avatar(size: int = DEFAULT_CANVAS_SIZE) -> Image.Image:
    """确定性绘制完全原创的 BotBod“小搭档”机械友伴徽章像素形象。

    设计要素：
    - 四周留白为严格透明背景 (0, 0, 0, 0)；
    - 底部半透明青蓝投影光晕体现局部 A8 半透明混合；
    - 深海军青轮廓描边、科技蓝主体与高光分层；
    - 暗夜护目镜体现可见黑色像素 (0, 0, 0, 255)；
    - 琥珀金电子笑眼、柔光微笑弧线与顶部能量天线灯。
    """
    if size != DEFAULT_CANVAS_SIZE:
        raise ValueError(
            f"当前生成器仅支持固定基准尺寸 {DEFAULT_CANVAS_SIZE}x{DEFAULT_CANVAS_SIZE}"
        )

    # 严格全透明底布
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    # 核心调色板（精选少于 20 色，清晰利落呈现分层光影）
    outline = (18, 35, 56, 255)          # 深海军青描边 #122338
    body_dark = (29, 78, 216, 255)       # 阴影科技蓝 #1D4ED8
    body_main = (37, 99, 235, 255)       # 主体科技蓝 #2563EB
    body_light = (96, 165, 250, 255)     # 顶部高光天蓝 #60A5FA
    visor_black = (0, 0, 0, 255)         # 纯黑护目镜内框（体现黑色可见非透明）
    visor_dark = (11, 19, 32, 255)       # 深曜石护目镜 #0B1320
    visor_sheen = (30, 41, 59, 255)      # 镜面斜反射光 #1E293B
    eye_amber = (251, 191, 36, 255)      # 琥珀金电子笑眼 #FBBF24
    eye_bright = (253, 230, 138, 255)    # 笑眼高光 #FDE68A
    smile_cyan = (56, 189, 248, 255)     # 微笑弧光 #38BDF8
    beak_gold = (245, 158, 11, 255)      # 徽章小嘴/鼻尖 #F59E0B
    antenna_teal = (45, 212, 191, 255)   # 顶部能量灯 #2DD4BF
    antenna_glow = (153, 246, 228, 255)  # 能量灯芯 #99F6E4
    cheek_coral = (251, 113, 133, 220)   # 柔和微红颊光（含半透明）

    # 1. 底部半透明 Alpha 投影光晕（展示局部 A8 渐变混合）
    draw.ellipse((24, 108, 104, 122), fill=(56, 189, 248, 52))
    draw.ellipse((34, 111, 94, 119), fill=(37, 99, 235, 96))
    draw.ellipse((44, 113, 84, 117), fill=(18, 35, 56, 132))

    # 2. 顶部天线杆与能量灯
    draw.rectangle((61, 18, 66, 30), fill=outline)
    draw.rectangle((62, 20, 65, 29), fill=body_light)
    draw.ellipse((55, 8, 72, 22), fill=outline)
    draw.ellipse((57, 10, 70, 20), fill=antenna_teal)
    draw.ellipse((60, 12, 66, 17), fill=antenna_glow)
    # 能量灯外圈微光晕
    draw.arc((51, 5, 76, 25), start=200, end=340, fill=(45, 212, 191, 110), width=2)

    # 3. 两侧机械灵动耳翼（兼顾机械小鸭/小狗友伴轮廓）
    # 左耳翼
    draw.polygon([(18, 50), (32, 42), (32, 76), (18, 68)], fill=outline)
    draw.polygon([(21, 52), (30, 46), (30, 72), (21, 66)], fill=body_dark)
    draw.rectangle((23, 55, 27, 63), fill=antenna_teal)
    # 右耳翼
    draw.polygon([(109, 50), (95, 42), (95, 76), (109, 68)], fill=outline)
    draw.polygon([(106, 52), (97, 46), (97, 72), (106, 66)], fill=body_dark)
    draw.rectangle((100, 55, 104, 63), fill=antenna_teal)

    # 4. 胶囊圆角主体外框与渐变蓝层叠
    draw.rounded_rectangle((28, 28, 99, 102), radius=24, fill=outline)
    draw.rounded_rectangle((31, 31, 96, 99), radius=21, fill=body_dark)
    draw.rounded_rectangle((31, 31, 96, 94), radius=20, fill=body_main)
    # 顶部圆弧高光条
    draw.rounded_rectangle((38, 33, 89, 44), radius=6, fill=body_light)

    # 5. 暗夜护目镜面罩区（包含纯黑可见像素框）
    draw.rounded_rectangle((36, 44, 91, 77), radius=12, fill=visor_black)
    draw.rounded_rectangle((39, 47, 88, 74), radius=10, fill=visor_dark)
    # 护目镜左上角斜向反光带
    draw.polygon([(43, 49), (53, 49), (44, 58), (41, 55)], fill=visor_sheen)

    # 6. 琥珀金电子笑眼（对称像素弧形眼）
    # 左眼
    draw.arc((44, 52, 60, 68), start=195, end=345, fill=eye_amber, width=4)
    draw.point((49, 54), fill=eye_bright)
    draw.point((50, 54), fill=eye_bright)
    # 右眼
    draw.arc((67, 52, 83, 68), start=195, end=345, fill=eye_amber, width=4)
    draw.point((72, 54), fill=eye_bright)
    draw.point((73, 54), fill=eye_bright)

    # 7. 小巧琥珀徽章嘴/鼻尖与微笑弧光
    draw.polygon([(60, 65), (67, 65), (63, 70)], fill=beak_gold)
    draw.arc((53, 64, 74, 74), start=20, end=160, fill=smile_cyan, width=2)

    # 8. 腮部微光（半透明像素）与底部胸前核心菱形徽记
    draw.ellipse((40, 65, 46, 69), fill=cheek_coral)
    draw.ellipse((81, 65, 87, 69), fill=cheek_coral)

    # 底部徽章菱形核心
    draw.polygon([(64, 81), (72, 88), (64, 95), (56, 88)], fill=outline)
    draw.polygon([(64, 83), (70, 88), (64, 93), (58, 88)], fill=smile_cyan)
    draw.polygon([(64, 85), (67, 88), (64, 91), (61, 88)], fill=antenna_glow)

    return canvas


def validate_encoded_image_bounds(encoded: bytes) -> None:
    """在不调用 load() 解压全部像素的前提下校验图像尺寸、格式与帧数。"""
    validate_image_bounds(encoded)


def read_and_validate_input_image(input_path: Path) -> bytes:
    """安全读取并执行防高分辨率解压炸弹前置门控校验。

    在载入像素数据前先校验普通文件属性、字节大小上限、格式、单帧性及边界尺寸，
    严防超大分辨率图像在像素解码阶段耗尽内存。
    """
    if input_path.is_symlink():
        raise AvatarError("input_not_regular_file")

    try:
        fd = os.open(input_path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except OSError as exc:
        raise AvatarError("invalid_image") from exc

    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise AvatarError("input_not_regular_file")
        if info.st_size > MAX_IMAGE_BYTES:
            raise AvatarError("image_bytes_exceeded")
        raw = handle.read(MAX_IMAGE_BYTES + 1)

    if not raw:
        raise AvatarError("invalid_image")
    if len(raw) > MAX_IMAGE_BYTES:
        raise AvatarError("image_bytes_exceeded")

    validate_encoded_image_bounds(raw)
    return raw


def compile_avatar_bytes(
    encoded: bytes,
    *,
    profile: int = 64,
    colors: int = 24,
    dither: bool = False,
    source_key: str | None = None,
    remove_white_background: bool = False,
) -> Compilation:
    """执行前置尺寸炸弹门控后调用自主 BBPIX01 编译器。"""
    validate_encoded_image_bounds(encoded)
    return compile_image(
        encoded,
        profile=profile,
        colors=colors,
        dither=dither,
        source_key=source_key,
        remove_white_background=remove_white_background,
    )


def _write_output_file(path: Path, data: bytes, *, overwrite: bool) -> None:
    """安全写入输出文件，严禁跟随符号链接。"""
    if path.is_symlink() or path.parent.is_symlink():
        raise AvatarError("symlink_not_allowed")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and not overwrite:
        raise FileExistsError(f"输出文件已存在且未指定 --overwrite: {path}")
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    flags |= os.O_TRUNC if overwrite else os.O_EXCL
    fd = os.open(path, flags, 0o644)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def _build_entry_metadata(
    compilation: Compilation,
    *,
    pack_rel_path: str,
    preview_rel_path: str | None = None,
) -> dict[str, Any]:
    """构造单规格资产清单记录。"""
    checked = validate_pack(compilation.pack)
    entry: dict[str, Any] = {
        "path": pack_rel_path,
        "format": checked["format"],
        "width": checked["width"],
        "height": checked["height"],
        "palette_count": checked["palette_count"],
        "flags": checked["flags"],
        "capabilities": checked["capabilities"],
        "total_size": checked["total_size"],
        "header_crc32": checked["header_crc32"],
        "header_crc32_hex": checked["header_crc32_hex"],
        "payload_crc32": checked["payload_crc32"],
        "payload_crc32_hex": checked["payload_crc32_hex"],
        "source_key": checked["source_key"],
        "pack_sha256": checked["pack_sha256"],
        "content_box": compilation.manifest["content_box"],
        "requested_colors": compilation.manifest["requested_colors"],
        "dither": compilation.manifest["dither"],
    }
    if preview_rel_path is not None:
        entry["preview_path"] = preview_rel_path
        entry["preview_width"] = compilation.manifest["preview_width"]
        entry["preview_height"] = compilation.manifest["preview_height"]
        entry["preview_size"] = compilation.manifest["preview_size"]
    return entry


def generate_default_assets(assets_dir: Path = ASSETS_DIR) -> dict[str, Any]:
    """生成 BotBod 原创静态源图、64x64/96x96/idle BBPIX01 二进制包、预览图与构建清单。"""
    src_dir = assets_dir / "src"
    dist_dir = assets_dir / "dist"
    src_path = src_dir / "botbod_idle.png"

    avatar_img = draw_botbod_avatar(DEFAULT_CANVAS_SIZE)
    try:
        src_png = _encode_png_deterministic(avatar_img)
    finally:
        avatar_img.close()

    _write_output_file(src_path, src_png, overwrite=True)

    comp_64 = compile_avatar_bytes(src_png, profile=64, colors=24, dither=False)
    comp_96 = compile_avatar_bytes(src_png, profile=96, colors=24, dither=False)

    pack_64_path = dist_dir / "botbod_64.bbpix"
    preview_64_path = dist_dir / "botbod_64_preview.png"
    pack_96_path = dist_dir / "botbod_96.bbpix"
    preview_96_path = dist_dir / "botbod_96_preview.png"
    pack_idle_path = dist_dir / "botbod_idle.bbpix"
    manifest_path = dist_dir / "manifest.json"

    _write_output_file(pack_64_path, comp_64.pack, overwrite=True)
    _write_output_file(preview_64_path, comp_64.preview_png, overwrite=True)
    _write_output_file(pack_96_path, comp_96.pack, overwrite=True)
    _write_output_file(preview_96_path, comp_96.preview_png, overwrite=True)
    # 严禁使用符号链接：以独立真实文件副本写入默认待机入口
    _write_output_file(pack_idle_path, comp_64.pack, overwrite=True)

    manifest: dict[str, Any] = {
        "schema_version": "1.0",
        "license": "Apache-2.0",
        "asset_name": "botbod_idle",
        "source_image": {
            "path": "firmware/assets/src/botbod_idle.png",
            "width": DEFAULT_CANVAS_SIZE,
            "height": DEFAULT_CANVAS_SIZE,
            "sha256": hashlib.sha256(src_png).hexdigest(),
            "size_bytes": len(src_png),
        },
        "default_entry": "firmware/assets/dist/botbod_idle.bbpix",
        "profiles": {
            "64": _build_entry_metadata(
                comp_64,
                pack_rel_path="firmware/assets/dist/botbod_64.bbpix",
                preview_rel_path="firmware/assets/dist/botbod_64_preview.png",
            ),
            "96": _build_entry_metadata(
                comp_96,
                pack_rel_path="firmware/assets/dist/botbod_96.bbpix",
                preview_rel_path="firmware/assets/dist/botbod_96_preview.png",
            ),
            "idle": _build_entry_metadata(
                comp_64,
                pack_rel_path="firmware/assets/dist/botbod_idle.bbpix",
                preview_rel_path="firmware/assets/dist/botbod_64_preview.png",
            ),
        },
    }
    manifest_bytes = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    _write_output_file(manifest_path, manifest_bytes, overwrite=True)
    return manifest


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="BotBod 原创 BBPIX01 像素形象生成与自主安全编译工具"
    )
    parser.add_argument(
        "--generate-default",
        action="store_true",
        help="生成默认 BotBod 原创源图与 64/96/idle 标准包（无参数时默认执行）",
    )
    parser.add_argument(
        "--input",
        type=Path,
        help=f"自定义输入静态 {'/'.join(ALLOWED_FORMATS)} 图像路径",
    )
    parser.add_argument("--output", type=Path, help="自定义输出 .bbpix 文件路径")
    parser.add_argument("--profile", type=int, choices=(64, 96), default=64, help="输出像素档位")
    parser.add_argument("--colors", type=int, default=24, help="调色板最大颜色数（2..64）")
    parser.add_argument("--dither", action="store_true", help="启用 Floyd-Steinberg 误差扩散")
    parser.add_argument(
        "--remove-white-background",
        action="store_true",
        help="启用边缘连通纯白底色保守抠除",
    )
    parser.add_argument("--source-key", help="可选 64 位十六进制不透明 source_key 摘要")
    parser.add_argument("--preview", type=Path, help="可选预览 PNG 输出路径")
    parser.add_argument("--manifest", type=Path, help="可选元数据 JSON 输出路径")
    parser.add_argument("--overwrite", action="store_true", help="允许覆写已有目标输出文件")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    # 未传 --input 时默认生成原创 BotBod 标准资产集
    if args.input is None:
        if args.output is not None:
            print("error: 指定 --output 时必须同时指定 --input", file=sys.stderr)
            return 2
        try:
            manifest = generate_default_assets(ASSETS_DIR)
        except (AvatarError, OSError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(manifest, ensure_ascii=False, indent=2))
        return 0

    if args.output is None:
        print("error: 指定 --input 时必须同时指定 --output", file=sys.stderr)
        return 2

    try:
        raw = read_and_validate_input_image(args.input)
        compiled = compile_avatar_bytes(
            raw,
            profile=args.profile,
            colors=args.colors,
            dither=args.dither,
            source_key=args.source_key,
            remove_white_background=args.remove_white_background,
        )
        _write_output_file(args.output, compiled.pack, overwrite=args.overwrite)
        if args.preview is not None:
            _write_output_file(args.preview, compiled.preview_png, overwrite=args.overwrite)
        if args.manifest is not None:
            meta = dict(compiled.manifest)
            meta["pack_sha256"] = hashlib.sha256(compiled.pack).hexdigest()
            meta["license"] = "Apache-2.0"
            _write_output_file(
                args.manifest,
                (json.dumps(meta, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
                overwrite=args.overwrite,
            )
        print(json.dumps(compiled.manifest, ensure_ascii=False))
        return 0
    except AvatarError as exc:
        print(f"error: {exc.code}", file=sys.stderr)
        return 2
    except (FileExistsError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
