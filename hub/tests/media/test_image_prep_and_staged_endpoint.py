"""屏幕图片转码 (image_prep.py) 与受控暂存拉图端点 (/v1/media/staged/{sha256}) 单测。"""

from __future__ import annotations

import io
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from botbod_hub.config import HubConfig
from botbod_hub.media.errors import MediaErrorCode, MediaPipelineError
from botbod_hub.media.image_prep import (
    DEFAULT_MAX_OUTPUT_JPEG_BYTES,
    MAX_IMAGE_PIXELS,
    MAX_RAW_IMAGE_BYTES,
    _is_valid_baseline_jpeg,
    prepare_display_image,
)
from botbod_hub.media.pipeline import MediaPipeline
from botbod_hub.media.router import create_media_router
from botbod_hub.provisioning.service import ProvisioningTokenService
from botbod_hub.security.ledger import AuditLedger


def _make_png_bytes(width: int, height: int, *, rgba: bool = True) -> bytes:
    mode = "RGBA" if rgba else "RGB"
    color = (60, 140, 220, 180) if rgba else (60, 140, 220)
    img = Image.new(mode, (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_prepare_display_image_scales_to_baseline_jpeg_under_64k() -> None:
    """验证 PNG/WebP 缩放为目标屏幕 466x466 非渐进式 Baseline JPEG 且 <=64 KiB。"""
    raw_png = _make_png_bytes(900, 600, rgba=True)
    prepared = prepare_display_image(raw_png, target_width=466, target_height=466)
    assert prepared.mime_type == "image/jpeg"
    assert prepared.width == 466
    assert prepared.height == 466
    assert prepared.byte_length == len(prepared.jpeg_bytes)
    assert prepared.byte_length <= DEFAULT_MAX_OUTPUT_JPEG_BYTES
    assert _is_valid_baseline_jpeg(prepared.jpeg_bytes) is True
    assert len(prepared.sha256) == 64

    # 验证输出图可用 Pillow 正确解码且尺寸匹配
    with Image.open(io.BytesIO(prepared.jpeg_bytes)) as out_img:
        assert out_img.format == "JPEG"
        assert out_img.size == (466, 466)
        assert out_img.mode == "RGB"

    # 验证 WebP 与自定义矩形屏幕也能转码
    webp_buf = io.BytesIO()
    Image.new("RGB", (320, 480), (180, 90, 40)).save(webp_buf, format="WEBP")
    prep_rect = prepare_display_image(
        webp_buf.getvalue(), target_width=240, target_height=320, fit_mode="contain"
    )
    assert prep_rect.width == 240
    assert prep_rect.height == 320
    assert prep_rect.byte_length <= DEFAULT_MAX_OUTPUT_JPEG_BYTES


def test_prepare_display_image_blocks_oversize_and_pixel_bomb() -> None:
    """验证拦截超过 6 MiB 的原始载荷与超过 16,000,000 像素的解压炸弹。"""
    with pytest.raises(MediaPipelineError) as exc_size:
        prepare_display_image(b"\xff\xd8\xff" + b"\x00" * (MAX_RAW_IMAGE_BYTES + 1))
    assert exc_size.value.code == MediaErrorCode.PAYLOAD_TOO_LARGE

    # 构造 4500 x 4500 = 20,250,000 像素（> 16,000,000）的极高压缩比纯色 PNG 解压炸弹
    bomb_img = Image.new("1", (4500, 4500), 0)
    bomb_buf = io.BytesIO()
    bomb_img.save(bomb_buf, format="PNG")
    bomb_bytes = bomb_buf.getvalue()
    assert len(bomb_bytes) < MAX_RAW_IMAGE_BYTES
    assert 4500 * 4500 > MAX_IMAGE_PIXELS

    with pytest.raises(MediaPipelineError) as exc_bomb:
        prepare_display_image(bomb_bytes)
    assert exc_bomb.value.code == MediaErrorCode.PAYLOAD_TOO_LARGE


def test_staged_media_endpoint_auth_binding_one_time_and_no_cache(tmp_path: Path) -> None:
    """验证 GET /v1/media/staged/{sha256}?tok=... 的 Bearer 鉴权、设备绑定与消费即失效。"""
    cfg = HubConfig(
        db_path=tmp_path / "hub.sqlite3",
        audit_ledger_path=tmp_path / "audit.jsonl",
        provisioning_hmac_secret="test-bootstrap-secret-for-staged-media-0123456789",
    )
    ledger = AuditLedger(jsonl_path=cfg.audit_ledger_path, db_path=cfg.db_path)
    token_service = ProvisioningTokenService(cfg, ledger=ledger)
    pair_a = token_service.mint_tokens("dev-a")
    pair_b = token_service.mint_tokens("dev-b")

    pipeline = MediaPipeline.from_hub_config(cfg)
    prep = prepare_display_image(_make_png_bytes(128, 128), target_width=128, target_height=128)
    sha256, _ref = pipeline.stage_media_bytes(prep.jpeg_bytes, mime_type="image/jpeg")
    tok = pipeline.issue_staged_download_ticket(node_id="dev-a", sha256=sha256, ttl_seconds=60.0)

    app = FastAPI()
    app.include_router(
        create_media_router(pipeline, token_service=token_service, ledger=ledger)
    )
    client = TestClient(app)

    # 1. 无 Bearer 头拒收 401
    r_no_auth = client.get(f"/v1/media/staged/{sha256}?tok={tok}")
    assert r_no_auth.status_code == 401
    assert tok not in r_no_auth.text

    # 2. 跨设备 Bearer（dev-b 拿 dev-a 的票据）拒收 403 且票据不被误消费
    r_wrong_dev = client.get(
        f"/v1/media/staged/{sha256}?tok={tok}",
        headers={"Authorization": f"Bearer {pair_b.access_token}"},
    )
    assert r_wrong_dev.status_code == 403
    assert tok not in r_wrong_dev.text

    # 3. 合法设备 dev-a 首次拉取成功 200，且带禁止缓存与严格 Content-Length 头
    r_ok = client.get(
        f"/v1/media/staged/{sha256}?tok={tok}",
        headers={"Authorization": f"Bearer {pair_a.access_token}"},
    )
    assert r_ok.status_code == 200
    assert r_ok.content == prep.jpeg_bytes
    assert r_ok.headers.get("content-type", "").startswith("image/jpeg")
    assert r_ok.headers.get("cache-control") == "no-store"
    assert r_ok.headers.get("pragma") == "no-cache"
    assert r_ok.headers.get("x-content-type-options") == "nosniff"
    assert int(r_ok.headers["content-length"]) == len(prep.jpeg_bytes)

    # 4. 同一票据二次重放必须立即拒收 403（消费即失效）
    r_replay = client.get(
        f"/v1/media/staged/{sha256}?tok={tok}",
        headers={"Authorization": f"Bearer {pair_a.access_token}"},
    )
    assert r_replay.status_code == 403

    # 5. 非法 sha256 路径参数（含大写十六进制）均返回 400
    r_bad_sha = client.get(
        f"/v1/media/staged/not-a-sha?tok={tok}",
        headers={"Authorization": f"Bearer {pair_a.access_token}"},
    )
    assert r_bad_sha.status_code == 400

    tok_upper = pipeline.issue_staged_download_ticket(
        node_id="dev-a", sha256=sha256, ttl_seconds=60.0
    )
    r_upper_sha = client.get(
        f"/v1/media/staged/{sha256.upper()}?tok={tok_upper}",
        headers={"Authorization": f"Bearer {pair_a.access_token}"},
    )
    assert r_upper_sha.status_code == 400

    # 5b. 1 秒短 TTL 边界立即拉取必须成功（防止 exp_unix 向下取整导致瞬时过期）
    tok_short = pipeline.issue_staged_download_ticket(
        node_id="dev-a", sha256=sha256, ttl_seconds=1.0
    )
    r_short = client.get(
        f"/v1/media/staged/{sha256}?tok={tok_short}",
        headers={"Authorization": f"Bearer {pair_a.access_token}"},
    )
    assert r_short.status_code == 200

    # 6. 过期票据返回 403
    tok_exp = pipeline.issue_staged_download_ticket(
        node_id="dev-a", sha256=sha256, ttl_seconds=1.0
    )
    # 人工把内部过期时间戳调到过去验证过期拒收
    jti = tok_exp.split(".")[1]
    with pipeline._blob_lock:
        node_bound, sha_bound, _ = pipeline._staged_tickets[jti]
        pipeline._staged_tickets[jti] = (node_bound, sha_bound, time.time() - 5.0)
    r_expired = client.get(
        f"/v1/media/staged/{sha256}?tok={tok_exp}",
        headers={"Authorization": f"Bearer {pair_a.access_token}"},
    )
    assert r_expired.status_code == 403
