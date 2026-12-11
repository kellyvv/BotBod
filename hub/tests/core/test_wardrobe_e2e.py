"""BotBod 全身一体化 60 FPS 衣橱端到端测试：
覆盖 4 套开箱套装与封面、一次性令牌流下载、语音意图与 AI 定制工坊状态机、
每日/昼夜/天气自动换装调度、/mcp 冻结零回归 + /mcp/wardrobe 鉴权审计，
以及真实 /v1/bbp-lite WebSocket 全闭环。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import socket
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
import websockets
from fastapi.testclient import TestClient

from botbod_hub.app import create_app
from botbod_hub.config import HubConfig
from botbod_hub.console.bootstrap import apply_auto_bootstrap
from botbod_hub.core.models import TurnModality, TurnRequest
from botbod_hub.core.wardrobe import (
    BBDV_MAGIC,
    BUILTIN_OUTFIT_SPECS,
    WARDROBE_EFFECTS,
    WardrobeAutoRules,
    WardrobeStore,
    evaluate_auto_wardrobe_rule,
    normalize_effect_value,
    parse_wardrobe_voice_intent,
)
from botbod_hub.core.wardrobe_studio import (
    GeneratedOutfitArtifact,
    ProgressCallback,
    WardrobeCustomJob,
    build_minimal_valid_bbdv_bytes,
)
from botbod_hub.registry.models import DeviceProtocol, DeviceRegistrationInput

REPO_ROOT = Path(__file__).resolve().parents[3]
ADAPTERS_DIR = REPO_ROOT / "adapters"

# 1x1 合法 PNG 字节（供离线测试模拟 AI 定制封面图）
_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _MockOfflineGeneratorBackend:
    """离线测试用 AI 制衣后端：毫秒级推进全阶段并产出合法 BBDV01 + PNG 封面。"""

    def __init__(self, *, should_fail: bool = False) -> None:
        self.should_fail = should_fail
        self.observed_stages: list[str] = []

    async def generate_outfit(
        self,
        *,
        job: WardrobeCustomJob,
        work_dir: Path,
        on_progress: ProgressCallback,
    ) -> GeneratedOutfitArtifact:
        work_dir.mkdir(parents=True, exist_ok=True)
        self.observed_stages.append("generating_cover")
        await on_progress("generating_cover", 25, f"锁脸绘制「{job.name_zh}」定妆图")
        if self.should_fail:
            raise RuntimeError("模拟 AI 渲染服务暂时不可用")
        cover_path = work_dir / "cover.png"
        cover_path.write_bytes(_TINY_PNG)

        self.observed_stages.append("generating_clips")
        await on_progress("generating_clips", 60, "并行生成 8 组 60 FPS 全身动作")

        self.observed_stages.append("packing_bbdv")
        await on_progress("packing_bbdv", 88, "打包 BBDV01 块级差分媒体包")
        bbdv_path = work_dir / f"{job.outfit_id}_466.bbdv"
        bbdv_path.write_bytes(build_minimal_valid_bbdv_bytes(pack_id=job.outfit_id[:16]))

        return GeneratedOutfitArtifact(
            bbdv_path=bbdv_path,
            cover_path=cover_path,
            pack_id=job.outfit_id[:16],
            clip_count=8,
            frame_count=453,
            default_effect="sparkles",
            name_zh=job.name_zh,
            name_en=job.name_en,
            description_zh=f"离线测试定制全身套装：{job.prompt}",
        )


@pytest.fixture(autouse=True)
def _ensure_starter_wardrobe_assets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """开发机复用真实 var/ 大包；公开仓纯净克隆 / CI 自动生成自包含合法 BBDV01 与封面夹具。"""
    all_real = all(
        (REPO_ROOT / str(spec["rel_bbdv"])).is_file()
        and (REPO_ROOT / str(spec["rel_cover"])).is_file()
        for spec in BUILTIN_OUTFIT_SPECS
    )
    if all_real:
        return
    stage = tmp_path / "_starter_assets_root"
    for spec in BUILTIN_OUTFIT_SPECS:
        bbdv_p = stage / str(spec["rel_bbdv"])
        bbdv_p.parent.mkdir(parents=True, exist_ok=True)
        bbdv_p.write_bytes(build_minimal_valid_bbdv_bytes(pack_id=str(spec["pack_id"])))
        cov_p = stage / str(spec["rel_cover"])
        cov_p.parent.mkdir(parents=True, exist_ok=True)
        cov_p.write_bytes(_TINY_PNG)
    monkeypatch.setenv("BOTBOD_WARDROBE_ASSETS_ROOT", str(stage))


def _create_test_app(tmp_path: Path, *, http_port: int = 8080):
    base_cfg = HubConfig(
        http_host="127.0.0.1",
        http_port=http_port,
        mcp_port=8081,
        db_path=tmp_path / "db" / "botbod.sqlite3",
        audit_ledger_path=tmp_path / "audit" / "ledger.jsonl",
        plugins_dir=ADAPTERS_DIR,
        media_stub_mode="enabled",
    )
    cfg, _ = apply_auto_bootstrap(base_cfg, auto_bootstrap=True)
    extra = dict(cfg.extra_sections or {})
    extra["console"] = {"auto_bootstrapped": True}
    cfg = cfg.model_copy(update={"extra_sections": extra})
    return create_app(cfg, mount_mcp=True, mount_console=True), cfg


def _init_console(client: TestClient) -> str:
    resp = client.post(
        "/api/console/bootstrap/init",
        json={
            "hub_name": "全身衣橱测试中枢",
            "admin_password": "StrongPassword2026!",
            "network_mode": "lan",
        },
    )
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrf_token"])


def test_wardrobe_store_starter_outfits_and_voice_intent_edges(tmp_path: Path) -> None:
    """校验 4 套开箱全身套装与实体包、一次性流令牌防重放、自动穿搭调度与自然语言语音路由。"""
    store = WardrobeStore(tmp_path / "wardrobe")
    outfits = store.list_outfits()
    ids = [o.id for o in outfits]
    assert ids == ["default", "french_mime", "raincoat", "pajamas"]
    assert len(BUILTIN_OUTFIT_SPECS) == 4
    assert len(WARDROBE_EFFECTS) == 6

    # 1. 仓库内或隔离夹具的 4 套实体 BBDV01 与高清封面均应完整就绪
    for rec in outfits:
        assert rec.ready is True, f"首发套装未就绪: {rec.id}"
        assert rec.size_bytes >= 64
        assert len(rec.sha256) == 64
        assert Path(rec.bbdv_path).read_bytes()[:6] == BBDV_MAGIC
        assert rec.cover_path and Path(rec.cover_path).is_file()

    # 2. 一次性流下载令牌：合法消费 1 次 -> 二次重放失效 -> 跨套装绑定拒绝
    tok, rec = store.issue_stream_token("french_mime", "esp32-wd-01", ttl_s=60.0, max_uses=1)
    assert rec.id == "french_mime"
    assert store.consume_stream_token(tok, "raincoat") is None  # 跨套装必拒
    consumed = store.consume_stream_token(tok, "french_mime")
    assert consumed is not None and consumed.id == "french_mime"
    assert store.consume_stream_token(tok, "french_mime") is None  # 单次消费后重放必拒
    assert store.consume_stream_token("invalid-token-xxx", "french_mime") is None

    # 3. 氛围粒子归一化与非法值拦截
    assert normalize_effect_value("细雨") == "rain"
    assert normalize_effect_value("微雪") == "snow"
    assert normalize_effect_value("星光") == "sparkles"
    with pytest.raises(ValueError):
        normalize_effect_value("laser_beam")

    # 4. 语音意图路由：已有套装秒换 / 恢复原版 / 氛围粒子 / 未知新造型 AI 定制 / 闲聊防误触
    i_mime = parse_wardrobe_voice_intent("穿法式默剧装", known_outfits=outfits)
    assert (
        i_mime is not None
        and i_mime.action == "install_outfit"
        and i_mime.outfit_id == "french_mime"
    )

    i_rain = parse_wardrobe_voice_intent("下雨了换小黄雨衣", known_outfits=outfits)
    assert (
        i_rain is not None
        and i_rain.action == "install_outfit"
        and i_rain.outfit_id == "raincoat"
        and i_rain.effect == "rain"
    )

    i_pj = parse_wardrobe_voice_intent("晚上换星空睡衣", known_outfits=outfits)
    assert (
        i_pj is not None
        and i_pj.action == "install_outfit"
        and i_pj.outfit_id == "pajamas"
        and i_pj.effect == "sparkles"
    )

    i_reset = parse_wardrobe_voice_intent("换回原版", known_outfits=outfits)
    assert (
        i_reset is not None
        and i_reset.action == "clear_all"
        and i_reset.outfit_id == "default"
        and i_reset.clear_all is True
    )
    i_reset2 = parse_wardrobe_voice_intent("恢复默认造型", known_outfits=outfits)
    assert (
        i_reset2 is not None
        and i_reset2.action == "clear_all"
        and i_reset2.outfit_id == "default"
        and i_reset2.clear_all is True
    )

    i_fx = parse_wardrobe_voice_intent("来点细雨", known_outfits=outfits)
    assert i_fx is not None and i_fx.action == "set_effect" and i_fx.effect == "rain"

    i_stop_fx = parse_wardrobe_voice_intent("停雪吧", known_outfits=outfits)
    assert i_stop_fx is not None and i_stop_fx.action == "set_effect" and i_stop_fx.effect == "none"

    i_custom1 = parse_wardrobe_voice_intent("帮我做一套宇航员太空服", known_outfits=outfits)
    assert (
        i_custom1 is not None
        and i_custom1.action == "custom_outfit"
        and i_custom1.custom_prompt == "宇航员太空服"
    )

    i_custom2 = parse_wardrobe_voice_intent("给我换一件红色汉服", known_outfits=outfits)
    assert (
        i_custom2 is not None
        and i_custom2.action == "custom_outfit"
        and i_custom2.custom_prompt == "红色汉服"
    )

    # 非换装问句、查天气、问价格、普通动作及通用“恢复默认”语句绝不可误拦截
    for non_cmd in (
        "",
        "今天北京下雨了吗？",
        "明天天气预报会不会下雪",
        "这件小黄雨衣多少钱",
        "穿星空睡衣好看吗？",
        "帮我做一道数学题",
        "换一个话题聊天吧",
        "帮我写一段 Python 快速排序",
        "恢复默认 Grok",
        "恢复默认设置",
        "切回默认模型",
        "一首经典老歌",
        "default config",
    ):
        assert parse_wardrobe_voice_intent(non_cmd, known_outfits=outfits) is None, (
            f"误触发非换装语句: {non_cmd}"
        )

    # 5. 每日穿搭 / 昼夜时段 / 天气联动自动换装调度全分支校验
    rules_off = WardrobeAutoRules(auto_enabled=False)
    assert evaluate_auto_wardrobe_rule(rules_off, outfits, now=datetime(2026, 6, 1, 22, 30)) is None

    rules_on = WardrobeAutoRules(
        auto_enabled=True,
        daily_enabled=True,
        day_night_enabled=True,
        weather_enabled=True,
        current_weather="clear",
    )
    # 夜间 22:30 -> 自动换雾蓝星空睡衣 + 星光微尘
    rec_night = evaluate_auto_wardrobe_rule(
        rules_on, outfits, now=datetime(2026, 6, 1, 22, 30), current_outfit="default"
    )
    assert (
        rec_night is not None
        and rec_night.outfit_id == "pajamas"
        and rec_night.effect == "sparkles"
    )
    # 跨午夜 03:00 已穿着睡衣配星光 -> 不重复刷 Flash，返回 None
    assert (
        evaluate_auto_wardrobe_rule(
            rules_on,
            outfits,
            now=datetime(2026, 6, 2, 3, 0),
            current_outfit="pajamas",
            current_effect="sparkles",
        )
        is None
    )
    # 雨天优先于夜间与每日轮换 -> 自动换亮黄小雨衣 + 细雨
    rec_rain = evaluate_auto_wardrobe_rule(
        rules_on,
        outfits,
        now=datetime(2026, 6, 1, 22, 30),
        weather="rain",
        current_outfit="pajamas",
    )
    assert rec_rain is not None and rec_rain.outfit_id == "raincoat" and rec_rain.effect == "rain"
    # 雪天 -> 自动换法式默剧装 + 微雪
    rec_snow = evaluate_auto_wardrobe_rule(
        rules_on,
        outfits,
        now=datetime(2026, 12, 20, 14, 0),
        weather="snow",
        current_outfit="default",
    )
    assert (
        rec_snow is not None
        and rec_snow.outfit_id == "french_mime"
        and rec_snow.effect == "snow"
    )
    # 每日穿搭跨日轮换
    day1 = evaluate_auto_wardrobe_rule(
        rules_on, outfits, now=datetime(2026, 6, 1, 10, 0), current_outfit="pajamas"
    )
    day2 = evaluate_auto_wardrobe_rule(
        rules_on, outfits, now=datetime(2026, 6, 2, 10, 0), current_outfit="pajamas"
    )
    assert day1 is not None and day2 is not None and day1.outfit_id != day2.outfit_id


@pytest.mark.asyncio
async def test_wardrobe_studio_mcp_oauth_and_stream_endpoint_e2e(tmp_path: Path) -> None:
    """验证 AI 无限衣橱状态机、一次性流端点、/mcp 冻结 6 工具零回归与 /mcp/wardrobe OAuth 审计。"""
    app, _cfg = _create_test_app(tmp_path)
    async with app.router.lifespan_context(app):
        core = app.state.core
        mcp_handle = app.state.mcp_handle
        mock_backend = _MockOfflineGeneratorBackend()
        core.wardrobe_studio.set_backend(mock_backend)

        await core.register_device(
            DeviceRegistrationInput(
                node_id="esp32-wd-01",
                display_name="微雪测试圆屏",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32-s3",
                firmware_version="0.2.0",
                device_family="waveshare-amoled-175c",
                model_id="esp32-s3-175c",
                capabilities={"screen": True, "speaker": True, "mic": True},
            ),
            protocol=DeviceProtocol.BBP_LITE,
        )

        invoked_cmds: list[dict[str, Any]] = []
        sub = core.event_bus.subscribe(maxsize=128)

        async def _device_responder() -> None:
            while True:
                ev = await sub.get()
                if ev.event_type == "device_invoke":
                    invoked_cmds.append(dict(ev.payload))
                    inv_id = str(ev.payload["invoke_id"])
                    cmd = str(ev.payload.get("command") or "")
                    if cmd == "wardrobe.install_outfit":
                        await core.submit_device_result(
                            node_id="esp32-wd-01",
                            invoke_id=inv_id,
                            ok=True,
                            payload={
                                "ok": True,
                                "status": "installing",
                                "outfit_id": ev.payload["params"]["outfit_id"],
                            },
                        )
                    elif cmd == "wardrobe.set":
                        await core.submit_device_result(
                            node_id="esp32-wd-01",
                            invoke_id=inv_id,
                            ok=True,
                            payload={
                                "ok": True,
                                "wardrobe": {
                                    **core.get_wardrobe_state("esp32-wd-01"),
                                    "effect": ev.payload["params"].get("effect", "none"),
                                },
                            },
                        )

        responder_task = asyncio.create_task(_device_responder())
        try:
            # 1. 语音回合命中已有套装 -> 立即无线下发 wardrobe.install_outfit
            ack = await core.submit_turn(
                TurnRequest(
                    turn_id="turn-wd-mime",
                    node_id="esp32-wd-01",
                    modality=TurnModality.TEXT,
                    text="穿法式默剧装",
                )
            )
            assert ack.accepted is True
            assert ack.task_id.startswith("wd-")
            await asyncio.sleep(0.05)
            install_cmds = [
                c for c in invoked_cmds if c.get("command") == "wardrobe.install_outfit"
            ]
            assert install_cmds
            first_params = install_cmds[-1]["params"]
            assert first_params["outfit_id"] == "french_mime"
            assert "/v1/wardrobe/outfits/french_mime/stream?tok=" in first_params["url"]
            assert len(first_params["sha256"]) == 64

            # 2. 通过 ASGI HTTP 客户端真实拉取该一次性令牌流并校验 SHA-256 + 一次性重放拦截
            stream_path = first_params["url"].split("/v1/wardrobe/", 1)[1]
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:8080"
            ) as client:
                r_stream = await client.get(f"/v1/wardrobe/{stream_path}")
                assert r_stream.status_code == 200
                assert r_stream.content[:6] == BBDV_MAGIC
                assert len(r_stream.content) == first_params["size_bytes"]
                assert hashlib.sha256(r_stream.content).hexdigest() == first_params["sha256"]
                assert r_stream.headers["x-botbod-sha256"] == first_params["sha256"]

                # 二次重放同一一次性令牌必须 401 拒绝
                r_replay = await client.get(f"/v1/wardrobe/{stream_path}")
                assert r_replay.status_code == 401

                # 无令牌访问必须 401 拒绝
                r_notok = await client.get("/v1/wardrobe/outfits/french_mime/stream")
                assert r_notok.status_code == 401

                # 3. 语音说出未知新造型 -> 触发 AI 无限衣橱工坊后台定制 -> 入库并自动推送设备
                ack_custom = await core.submit_turn(
                    TurnRequest(
                        turn_id="turn-wd-custom",
                        node_id="esp32-wd-01",
                        modality=TurnModality.TEXT,
                        text="帮我做一套宇航员太空服",
                    )
                )
                assert ack_custom.accepted is True
                jobs = core.wardrobe_studio.list_jobs()
                assert jobs
                done_job = await core.wardrobe_studio.wait_for_job(jobs[0]["job_id"], timeout_s=5.0)
                assert done_job is not None and done_job["status"] == "completed"
                assert mock_backend.observed_stages == [
                    "generating_cover",
                    "generating_clips",
                    "packing_bbdv",
                ]
                new_oid = done_job["result_outfit_id"]
                assert new_oid is not None
                assert core.wardrobe_store.get_outfit(new_oid) is not None
                await asyncio.sleep(0.05)
                assert any(
                    c.get("command") == "wardrobe.install_outfit"
                    and c["params"]["outfit_id"] == new_oid
                    for c in invoked_cmds
                )

                # 失败路径校验：后端抛异常时任务 cleanly 进入 failed 且不破坏衣橱
                core.wardrobe_studio.set_backend(_MockOfflineGeneratorBackend(should_fail=True))
                fail_job_res = await core.submit_custom_wardrobe_outfit(
                    prompt="失败测试蒸汽朋克装", node_id="esp32-wd-01"
                )
                failed_state = await core.wardrobe_studio.wait_for_job(
                    fail_job_res["job"]["job_id"], timeout_s=5.0
                )
                assert failed_state is not None and failed_state["status"] == "failed"
                assert "模拟 AI 渲染服务暂时不可用" in failed_state["error"]
                core.wardrobe_studio.set_backend(mock_backend)

                # 4. /mcp 冻结 6 工具零回归 + /mcp/wardrobe OAuth 2.1 鉴权与防远程开麦拦截
                verifier = mcp_handle.token_verifier
                ui_token = "bbmcp_test_wardrobe_ui_token_001"
                readonly_token = "bbmcp_test_wardrobe_readonly_002"
                verifier.register_opaque_token(
                    ui_token,
                    bot_id="wardrobe-agent",
                    scope="mcp:tools physical:ui physical:read physical:speak",
                )
                verifier.register_opaque_token(
                    readonly_token,
                    bot_id="readonly-agent",
                    scope="mcp:tools physical:read",
                )

                async def _init_session(endpoint: str, token: str) -> str:
                    hdrs = {
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/json, text/event-stream",
                    }
                    init_resp = await client.post(
                        endpoint,
                        headers=hdrs,
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {
                                "protocolVersion": "2025-06-18",
                                "capabilities": {},
                                "clientInfo": {"name": "wardrobe-test", "version": "1.0.0"},
                            },
                        },
                    )
                    assert init_resp.status_code == 200, init_resp.text
                    sid = init_resp.headers["mcp-session-id"]
                    await client.post(
                        endpoint,
                        headers={**hdrs, "mcp-session-id": sid},
                        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                    )
                    return sid

                sid_base = await _init_session("/mcp", ui_token)
                r_base = await client.post(
                    "/mcp",
                    headers={
                        "Authorization": f"Bearer {ui_token}",
                        "Accept": "application/json, text/event-stream",
                        "mcp-session-id": sid_base,
                    },
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                )
                assert r_base.status_code == 200
                assert len(r_base.json()["result"]["tools"]) == 6

                unauth = await client.post(
                    "/mcp/wardrobe",
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                )
                assert unauth.status_code == 401

                sid_wd = await _init_session("/mcp/wardrobe", ui_token)
                wd_hdrs = {
                    "Authorization": f"Bearer {ui_token}",
                    "Accept": "application/json, text/event-stream",
                    "mcp-session-id": sid_wd,
                }
                r_list = await client.post(
                    "/mcp/wardrobe",
                    headers=wd_hdrs,
                    json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
                )
                assert r_list.status_code == 200
                wd_tools = {t["name"] for t in r_list.json()["result"]["tools"]}
                assert len(wd_tools) == 7 and "botbod_set_wardrobe" in wd_tools

                # 合法调用 botbod_set_wardrobe 切换全身套装 raincoat + rain
                r_call = await client.post(
                    "/mcp/wardrobe",
                    headers=wd_hdrs,
                    json={
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "botbod_set_wardrobe",
                            "arguments": {
                                "node_id": "esp32-wd-01",
                                "outfit_id": "raincoat",
                                "effect": "rain",
                            },
                        },
                    },
                )
                assert r_call.status_code == 200, r_call.text
                res_obj = r_call.json()["result"]
                assert res_obj["isError"] is False
                sc = res_obj["structuredContent"]
                assert sc["applied"] is True
                assert sc["mode"] == "install_outfit"
                assert sc["wardrobe"]["outfit_id"] == "raincoat"
                assert sc["wardrobe"]["effect"] == "rain"
                assert len(sc["audit_entry_hash"]) == 64

                # 防远程开麦禁区
                r_mic = await client.post(
                    "/mcp/wardrobe",
                    headers=wd_hdrs,
                    json={
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {
                            "name": "botbod_set_wardrobe",
                            "arguments": {"outfit_id": "pajamas", "open_mic": True},
                        },
                    },
                )
                assert r_mic.status_code == 200
                assert r_mic.json()["result"]["isError"] is True
                assert "MIC_REMOTE_ACTIVATION_FORBIDDEN" in r_mic.text

                # 缺少 physical:ui 作用域必须拒绝
                sid_ro = await _init_session("/mcp/wardrobe", readonly_token)
                r_forbid = await client.post(
                    "/mcp/wardrobe",
                    headers={
                        "Authorization": f"Bearer {readonly_token}",
                        "Accept": "application/json, text/event-stream",
                        "mcp-session-id": sid_ro,
                    },
                    json={
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {
                            "name": "botbod_set_wardrobe",
                            "arguments": {"outfit_id": "pajamas"},
                        },
                    },
                )
                assert r_forbid.status_code in (200, 403)
                if r_forbid.status_code == 200:
                    assert r_forbid.json()["result"]["isError"] is True

            # 5. 审计链完整性校验
            verify = core.ledger.verify()
            assert verify.ok is True
            assert verify.row_count >= 2
        finally:
            responder_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await responder_task
            sub.close()


def test_wardrobe_console_api_full_flow(tmp_path: Path) -> None:
    """验证网页控制台衣橱全部 API：全身目录、高清封面 PNG、无线推衣、AI 定制、自动规则与删除。"""
    app, _cfg = _create_test_app(tmp_path)
    with TestClient(app) as client:
        core = app.state.core
        core.wardrobe_studio.set_backend(_MockOfflineGeneratorBackend())
        csrf = _init_console(client)
        headers = {"X-BotBod-CSRF": csrf}

        # 1. 拉取目录与 4 套高清封面 PNG
        cat = client.get("/api/console/wardrobe/catalog")
        assert cat.status_code == 200
        body = cat.json()
        assert body["ok"] is True
        assert [o["id"] for o in body["outfits"]] == [
            "default",
            "french_mime",
            "raincoat",
            "pajamas",
        ]
        assert len(body["effects"]) == 6

        for oid in ("default", "french_mime", "raincoat", "pajamas"):
            cov = client.get(f"/api/console/wardrobe/outfits/{oid}/cover")
            assert cov.status_code == 200
            assert cov.headers["content-type"].startswith("image/png")
            assert cov.content[:8] == b"\x89PNG\r\n\x1a\n"

        # 2. 注册设备并调用控制台无线切换与自动规则接口
        prov = client.post(
            "/api/console/devices/provision",
            headers=headers,
            json={"device_name": "客厅小精灵", "mode": "usb_serial", "device_id": "esp32-con-01"},
        )
        assert prov.status_code == 200
        # 设为在线以便测试控制台无线下发
        core.registry.register_or_update(
            DeviceRegistrationInput(
                node_id="esp32-con-01",
                display_name="客厅小精灵",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32-s3",
                firmware_version="0.2.0",
                device_family="waveshare-amoled-175c",
                model_id="esp32-s3-175c",
                capabilities={"screen": True, "speaker": True, "mic": True},
            ),
            protocol=DeviceProtocol.BBP_LITE,
        )

        # 更新自动换装规则（开启 + 雨天联动）
        r_rules = client.put(
            "/api/console/wardrobe/auto-rules",
            headers=headers,
            json={
                "auto_enabled": True,
                "weather_enabled": True,
                "current_weather": "rain",
                "apply_now": True,
            },
        )
        assert r_rules.status_code == 200
        assert r_rules.json()["auto_rules"]["auto_enabled"] is True
        assert r_rules.json()["applied_nodes"][0]["outfit_id"] == "raincoat"

        # 提交 AI 定制新衣并查询任务接口
        r_cust = client.post(
            "/api/console/wardrobe/custom",
            headers=headers,
            json={"prompt": "复古侦探风衣", "node_id": "esp32-con-01", "auto_install": False},
        )
        assert r_cust.status_code == 200
        job_id = r_cust.json()["job"]["job_id"]
        # TestClient 内置异步后台任务很快跑完，轮询确认完成入库
        done_job = None
        for _ in range(30):
            r_jobs = client.get("/api/console/wardrobe/jobs")
            assert r_jobs.status_code == 200
            found = [j for j in r_jobs.json()["jobs"] if j["job_id"] == job_id]
            if found and found[0]["status"] == "completed":
                done_job = found[0]
                break
        assert done_job is not None
        custom_oid = done_job["result_outfit_id"]
        assert custom_oid

        # 删除自定义套装成功，删除内置套装被拒绝
        r_del_builtin = client.delete("/api/console/wardrobe/outfits/french_mime", headers=headers)
        assert r_del_builtin.status_code == 400
        r_del_custom = client.delete(f"/api/console/wardrobe/outfits/{custom_oid}", headers=headers)
        assert r_del_custom.status_code == 200


@pytest.mark.asyncio
async def test_wardrobe_real_bbp_lite_ws_wireless_transform_loop(tmp_path: Path) -> None:
    """真实 /v1/bbp-lite WebSocket 全链路闭环：
    模拟微雪 1.75C 连接 -> catalog_req 收目录 -> select_outfit 收 wardrobe.install_outfit ->
    真实 HTTP 拉流下载验 BBDV01 与 SHA-256 -> 回报 install_done -> 状态闭环一致。
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])

    app, _cfg = _create_test_app(tmp_path, http_port=port)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    serve_task = asyncio.create_task(server.serve())

    try:
        for _ in range(50):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started

        runtime = app.state.runtime
        core = app.state.core
        node_id = "esp32-ws-175c"
        dev_token = runtime.token_service.mint_tokens(node_id).access_token

        ws_url = f"ws://127.0.0.1:{port}/v1/bbp-lite"
        async with websockets.connect(
            ws_url,
            additional_headers={"Authorization": f"Bearer {dev_token}"},
            proxy=None,
        ) as ws:
            # 1. 发送 device.manifest 完成上线注册
            await ws.send(
                json.dumps(
                    {
                        "version": "1.0",
                        "type": "device.manifest",
                        "id": "m-1",
                        "ts": 1000,
                        "seq": 1,
                        "payload": {
                            "node_id": node_id,
                            "model_id": "waveshare-esp32-s3-amoled-175c",
                            "display_name": "微雪实机模拟",
                            "platform": "esp32-s3",
                            "firmware_version": "0.2.0",
                            "audio": {
                                "codecs": ["pcm16le"],
                                "sample_rates": [16000],
                                "frame_ms": 20,
                                "channels": 1,
                            },
                            "capabilities": {
                                "buttons": True,
                                "sensors": True,
                                "camera": False,
                                "offline_queue": True,
                                "screen": True,
                                "speaker": True,
                                "mic": True,
                                "touch": True,
                            },
                        },
                    }
                )
            )
            await asyncio.sleep(0.1)

            # 2. 发送 wardrobe.event (catalog_req) 请求衣橱目录
            await ws.send(
                json.dumps(
                    {
                        "version": "1.0",
                        "type": "wardrobe.event",
                        "id": "wc-1",
                        "ts": 1001,
                        "seq": 2,
                        "payload": {"action": "catalog_req", "outfit_id": "default"},
                    }
                )
            )
            sync_frame = None
            for _ in range(10):
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                if (
                    msg.get("type") == "device.invoke"
                    and msg.get("payload", {}).get("command") == "wardrobe.sync_catalog"
                ):
                    sync_frame = msg
                    break
            assert sync_frame is not None
            synced_outfits = sync_frame["payload"]["params"]["outfits"]
            assert [o["id"] for o in synced_outfits] == [
                "default",
                "french_mime",
                "raincoat",
                "pajamas",
            ]

            # 3. 模拟用户在微雪圆屏衣橱菜单点击「法式默剧装」
            await ws.send(
                json.dumps(
                    {
                        "version": "1.0",
                        "type": "wardrobe.event",
                        "id": "ws-1",
                        "ts": 1002,
                        "seq": 3,
                        "payload": {"action": "select_outfit", "outfit_id": "french_mime"},
                    }
                )
            )
            install_frame = None
            for _ in range(10):
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                if (
                    msg.get("type") == "device.invoke"
                    and msg.get("payload", {}).get("command") == "wardrobe.install_outfit"
                ):
                    install_frame = msg
                    break
            assert install_frame is not None
            inst_params = install_frame["payload"]["params"]
            assert inst_params["outfit_id"] == "french_mime"
            assert inst_params["url"].startswith(f"http://127.0.0.1:{port}/v1/wardrobe/outfits/")

            # 4. 模拟固件真实通过 HTTP 下载 `.bbdv` 流并校验 BBDV01 魔数头与 SHA-256
            async with httpx.AsyncClient(timeout=15.0, trust_env=False) as http_cli:
                dl = await http_cli.get(inst_params["url"])
                assert dl.status_code == 200
                assert dl.content[:6] == BBDV_MAGIC
                assert len(dl.content) == inst_params["size_bytes"]
                assert hashlib.sha256(dl.content).hexdigest() == inst_params["sha256"]

            # 5. 模拟固件写完 bb_media 并热重载 15 帧双槽叠化后，上行 install_done
            await ws.send(
                json.dumps(
                    {
                        "version": "1.0",
                        "type": "wardrobe.event",
                        "id": "wd-1",
                        "ts": 4500,
                        "seq": 4,
                        "payload": {
                            "action": "install_done",
                            "outfit_id": "french_mime",
                            "ok": True,
                            "pack_id": "jolly-mime",
                            "elapsed_ms": 3420,
                        },
                    }
                )
            )
            await asyncio.sleep(0.15)
            final_state = core.get_wardrobe_state(node_id)
            assert final_state["outfit_id"] == "french_mime"
            assert final_state["installing"] is False
            assert final_state["pack_id"] == "jolly-mime"

            # 6. 验证圆屏切换氛围粒子 set_effect 实时同步
            await ws.send(
                json.dumps(
                    {
                        "version": "1.0",
                        "type": "wardrobe.event",
                        "id": "wf-1",
                        "ts": 4600,
                        "seq": 5,
                        "payload": {"action": "set_effect", "effect": "sparkles"},
                    }
                )
            )
            await asyncio.sleep(0.12)
            assert core.get_wardrobe_state(node_id)["effect"] == "sparkles"

            # 7. 验证换装断流失败回滚：发起换装 raincoat 后上报失败并回退 default
            await core.mcp_set_wardrobe(
                node_id=node_id,
                bot_id="system",
                outfit_id="raincoat",
                wait_device_result=False,
            )
            assert core.get_wardrobe_state(node_id)["installing"] is True
            await ws.send(
                json.dumps(
                    {
                        "version": "1.0",
                        "type": "wardrobe.event",
                        "id": "wd-fail-1",
                        "ts": 5200,
                        "seq": 6,
                        "payload": {
                            "action": "install_done",
                            "outfit_id": "raincoat",
                            "current_outfit_id": "default",
                            "ok": False,
                            "pack_id": "",
                            "elapsed_ms": 1200,
                            "error": "无线流对端提前断开",
                        },
                    }
                )
            )
            await asyncio.sleep(0.15)
            rolled = core.get_wardrobe_state(node_id)
            assert rolled["installing"] is False
            assert rolled["outfit_id"] == "default"
            assert rolled["progress_pct"] == 0
    finally:
        server.should_exit = True
        await serve_task


def test_wardrobe_lan_base_protection(tmp_path: Path) -> None:
    """回归校验：控制台回环地址不覆写设备局域网基址（零可选媒体依赖，精简 CI 必跑）。"""
    app, _cfg = _create_test_app(tmp_path)
    core = app.state.core
    core.set_node_http_base("esp32-lan-01", "http://192.168.50.20:8080")
    core.set_node_http_base("esp32-lan-01", "http://127.0.0.1:8080")
    assert core.get_node_http_base("esp32-lan-01") == "http://192.168.50.20:8080"
    assert (
        core.resolve_wardrobe_stream_base_url(
            "esp32-lan-01", override_base_url="http://127.0.0.1:8080"
        )
        == "http://192.168.50.20:8080"
    )


def test_wardrobe_real_pack_bbdv_pipeline(tmp_path: Path) -> None:
    """回归校验：后端可真实驱动 pack_bbdv.py 打包并通过 C11 同源校验。"""
    np = pytest.importorskip("numpy")
    pil_image = pytest.importorskip("PIL.Image")

    from botbod_hub.core.wardrobe_studio import _CUSTOM_8_CLIPS, GeminiOutfitGeneratorBackend

    # 真实驱动 _pack_bbdv_sync() 调用官方 pack_bbdv.py + C11 同源校验
    frames_root = tmp_path / "bbdv_frames"
    clips_meta: dict[str, Any] = {}
    for tpl in _CUSTOM_8_CLIPS:
        clip_name = str(tpl["clip"])
        cdir = frames_root / clip_name
        cdir.mkdir(parents=True, exist_ok=True)
        for fi in range(2):
            arr = np.zeros((466, 466, 3), dtype=np.uint8)
            arr[180:280, 180:280, 0] = 200 + fi * 10
            arr[180:280, 180:280, 1] = 160
            arr[180:280, 180:280, 2] = 120
            pil_image.fromarray(arr, mode="RGB").save(cdir / f"frame_{fi:04d}.png")
        clips_meta[clip_name] = {
            "state_id": int(tpl["state_id"]),
            "is_loop": bool(tpl["is_loop"]),
            "total_frames": 2,
        }
    (frames_root / "clips_meta.json").write_text(
        json.dumps(clips_meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    backend = GeminiOutfitGeneratorBackend(repo_root=REPO_ROOT)
    out_bbdv = tmp_path / "ai_test_466.bbdv"
    out_manifest = tmp_path / "ai_test_manifest.json"
    pack_script = REPO_ROOT / "firmware" / "assets" / "avatar3d" / "pack_bbdv.py"
    rep = backend._pack_bbdv_sync(
        pack_script, frames_root, out_bbdv, out_manifest, "ai_space_test", verify_c=True
    )
    assert out_bbdv.is_file()
    assert out_bbdv.read_bytes()[:6] == BBDV_MAGIC
    assert rep["clip_count"] == 8
    assert rep["fps"] == 60
    assert rep["c_verified"] is not None
    assert rep["c_verified"]["verified_frames"] == rep["frame_count"]
