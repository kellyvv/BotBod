"""BotBod Python 中枢全栈多语言架构、词典一致性与端到端双语回归测试。"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import string
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from botbod_hub.app import create_app
from botbod_hub.config import HubConfig
from botbod_hub.console.bootstrap import apply_auto_bootstrap
from botbod_hub.console.onboarding import SUPPORTED_ONBOARDING_TARGETS, build_bot_onboarding_bundle
from botbod_hub.core.emotion import normalize_emotion, normalize_gesture, resolve_speech_cue
from botbod_hub.core.models import HubEvent, TurnModality, TurnRequest
from botbod_hub.core.wardrobe import (
    BUILTIN_OUTFIT_SPECS,
    WardrobeStore,
    describe_wardrobe,
    get_wardrobe_catalog,
    parse_wardrobe_voice_intent,
)
from botbod_hub.core.wardrobe_studio import build_minimal_valid_bbdv_bytes
from botbod_hub.gateways.bbp_lite.translator import BbpLiteTranslator
from botbod_hub.i18n import (
    load_locale_catalog,
    normalize_lang,
    pick_text,
    resolve_request_lang,
    supported_langs,
    t,
)

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_CN_PUNCT_RE = re.compile(r"[。，、；：？！「」『』【】（）“”‘’]")
_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _extract_placeholders(val: Any) -> set[str]:
    fmt = string.Formatter()
    if isinstance(val, list):
        out: set[str] = set()
        for item in val:
            out |= _extract_placeholders(item)
        return out
    return {fname for _, fname, _, _ in fmt.parse(str(val)) if fname is not None}


def _make_pkce_pair() -> tuple[str, str]:
    verifier = "botbod-i18n-pkce-verifier-0123456789abcdefghijklmnopqrstuvwxyz"
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .decode("ascii")
        .rstrip("=")
    )
    return verifier, challenge


def _build_app(tmp_path: Path):
    base_cfg = HubConfig(
        http_host="127.0.0.1",
        http_port=8080,
        mcp_port=8081,
        db_path=tmp_path / "botbod.sqlite3",
        audit_ledger_path=tmp_path / "audit-ledger.jsonl",
        media_stub_mode="enabled",
    )
    cfg, _ = apply_auto_bootstrap(base_cfg, auto_bootstrap=True)
    return create_app(cfg, mount_mcp=True, mount_console=True)


def _ensure_starter_assets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stage = tmp_path / "_starter_assets"
    for spec in BUILTIN_OUTFIT_SPECS:
        bbdv_p = stage / str(spec["rel_bbdv"])
        bbdv_p.parent.mkdir(parents=True, exist_ok=True)
        bbdv_p.write_bytes(build_minimal_valid_bbdv_bytes(pack_id=str(spec["pack_id"])))
        cov_p = stage / str(spec["rel_cover"])
        cov_p.parent.mkdir(parents=True, exist_ok=True)
        cov_p.write_bytes(_TINY_PNG)
    monkeypatch.setenv("BOTBOD_WARDROBE_ASSETS_ROOT", str(stage))


# ----------------------------------------------------------------------
# 1. 语言归一化、请求解析优先级与外置词典完整性校验
# ----------------------------------------------------------------------


def test_normalize_lang_variants_and_fallback() -> None:
    assert supported_langs() == ("en", "zh-CN")

    for raw in ("zh", "zh-cn", "zh_CN", "zh-hans", "zh-Hans-CN", "ZH_cn", "zh-sg"):
        assert normalize_lang(raw) == "zh-CN"

    for raw in ("en", "en-us", "en_GB", "EN-AU", "en-US"):
        assert normalize_lang(raw) == "en"

    # 未知非空语言统一回退国际兜底语言 en
    for raw in ("fr", "fr-FR", "ja", "de-DE", "ko", "es-ES", "unknown-lang"):
        assert normalize_lang(raw) == "en"
        assert normalize_lang(raw, default="zh-CN") == "en"

    # 空值或 None 尊重 default；若 default 本身未知则回退 en
    assert normalize_lang(None, default="zh-CN") == "zh-CN"
    assert normalize_lang("", default="en") == "en"
    assert normalize_lang("   ", default="zh-CN") == "zh-CN"
    assert normalize_lang(None, default="fr") == "en"


def test_resolve_request_lang_precedence_and_accept_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BOTBOD_DEFAULT_LANG", raising=False)

    def _req(query: dict[str, str] | None = None, headers: dict[str, str] | None = None):
        return SimpleNamespace(query_params=query or {}, headers=headers or {})

    # 1. ?lang= 最高优先级
    req_all = _req(
        query={"lang": "en-US"},
        headers={"X-BotBod-Lang": "zh-CN", "Accept-Language": "zh-CN,zh;q=0.9"},
    )
    assert resolve_request_lang(req_all) == "en"

    # 2. X-BotBod-Lang 优于 Accept-Language 与环境变量
    monkeypatch.setenv("BOTBOD_DEFAULT_LANG", "zh-CN")
    req_hdr = _req(
        headers={"X-BotBod-Lang": "en-GB", "Accept-Language": "zh-CN,zh;q=0.9"},
    )
    assert resolve_request_lang(req_hdr) == "en"

    # 3. Accept-Language q 权重排序解析
    assert (
        resolve_request_lang(_req(headers={"Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8"}))
        == "en"
    )
    assert (
        resolve_request_lang(_req(headers={"Accept-Language": "en;q=0.5,zh-CN;q=0.9"})) == "zh-CN"
    )
    assert (
        resolve_request_lang(_req(headers={"Accept-Language": "fr-FR,fr;q=0.9,zh-Hans;q=0.7"}))
        == "zh-CN"
    )
    # 全部为未知语言时回退 en
    assert resolve_request_lang(_req(headers={"Accept-Language": "fr-FR,de;q=0.8"})) == "en"
    # q=0 被忽略
    assert (
        resolve_request_lang(_req(headers={"Accept-Language": "en;q=0,zh-CN;q=0.5"})) == "zh-CN"
    )

    # 4. 环境变量 BOTBOD_DEFAULT_LANG
    monkeypatch.setenv("BOTBOD_DEFAULT_LANG", "en")
    assert resolve_request_lang(_req()) == "en"

    # 5. 无头无环境变量回退默认参数
    monkeypatch.delenv("BOTBOD_DEFAULT_LANG", raising=False)
    assert resolve_request_lang(_req(), default="zh-CN") == "zh-CN"
    assert resolve_request_lang(_req(), default="en") == "en"


def test_t_safe_formatting_and_pick_text() -> None:
    # 缺失占位符绝不抛 KeyError
    missing_res = t("console.common.device_not_found", lang="en")
    assert "{node_id}" in missing_res

    formatted = t("console.common.device_not_found", lang="en", node_id="esp32-01")
    assert formatted == "Device not found: esp32-01"

    # 未知键安全回退原键
    assert t("nonexistent.demo.key", lang="en") == "nonexistent.demo.key"

    assert pick_text("中文", "English", "en") == "English"
    assert pick_text("中文", "English", "zh-CN") == "中文"
    assert pick_text("中文", "", "en") == "中文"


def test_locale_catalogs_key_placeholder_parity_and_zero_cjk_in_en() -> None:
    zh_cat = load_locale_catalog("zh-CN")
    en_cat = load_locale_catalog("en")

    assert zh_cat and en_cat
    assert set(zh_cat.keys()) == set(en_cat.keys())

    for key in sorted(zh_cat):
        zh_val = zh_cat[key]
        en_val = en_cat[key]
        assert type(zh_val) is type(en_val), f"键 {key} 类型不一致"
        assert _extract_placeholders(zh_val) == _extract_placeholders(en_val), (
            f"键 {key} 占位符不一致"
        )
        en_joined = "\n".join(en_val) if isinstance(en_val, list) else str(en_val)
        assert not _CJK_RE.search(en_joined), f"en.json[{key}] 残留中文字符: {en_joined}"
        assert not _CN_PUNCT_RE.search(en_joined), f"en.json[{key}] 残留中文标点: {en_joined}"

    # 确认 hub/pyproject.toml 将 locales/*.json 纳入包数据
    pyproject_text = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(
        encoding="utf-8"
    )
    assert "locales/*.json" in pyproject_text


# ----------------------------------------------------------------------
# 2. OAuth 2.1 授权页双语渲染、切换链接与错误提示测试
# ----------------------------------------------------------------------


def test_oauth_authorize_page_bilingual_and_lang_switcher(tmp_path: Path) -> None:
    app = _build_app(tmp_path)
    with TestClient(app) as client:
        init_r = client.post(
            "/api/console/bootstrap/init",
            json={
                "hub_name": "I18N OAuth Hub",
                "admin_password": "secret-admin-pass-123",
                "network_mode": "lan",
                "public_base_url": "",
            },
        )
        assert init_r.status_code == 200

        redirect_uri = "https://chatgpt.com/connector_platform_oauth_redirect"
        reg = client.post(
            "/oauth/register",
            json={
                "client_name": "OpenAI Dots",
                "redirect_uris": [redirect_uri],
                "token_endpoint_auth_method": "none",
            },
        )
        assert reg.status_code == 201
        client_id = reg.json()["client_id"]

        _, challenge = _make_pkce_pair()
        auth_params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": "state-i18n-42",
            "scope": "botbod:physical physical:speak physical:approve",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }

        # 1. ?lang=en 渲染英文授权页，且语言切换链接完整保留全部 OAuth 参数
        en_page = client.get("/oauth/authorize", params={**auth_params, "lang": "en"})
        assert en_page.status_code == 200
        assert '<html lang="en">' in en_page.text
        assert "Authorize BotBod Physical Hardware Access" in en_page.text
        assert "Approve Access" in en_page.text
        assert "Deny" in en_page.text
        assert "Permissions Requested" in en_page.text
        # 除语言切换链接中的“简体中文”字样外，页面零中文残留
        cleaned_en_html = en_page.text.replace("简体中文", "")
        assert not _CJK_RE.search(cleaned_en_html), "英文 OAuth 授权页不应残留中文正文"

        m_zh_link = re.search(r'<a href="([^"]+)">简体中文</a>', en_page.text)
        assert m_zh_link is not None
        zh_href = m_zh_link.group(1).replace("&amp;", "&")
        parsed_zh = urlparse(zh_href)
        qs_zh = parse_qs(parsed_zh.query)
        assert parsed_zh.path == "/oauth/authorize"
        assert qs_zh["lang"] == ["zh-CN"]
        for k, v in auth_params.items():
            assert qs_zh[k] == [v], f"切换链接丢失参数 {k}"

        # 2. 通过 Accept-Language: en-US 自动渲染英文页
        en_by_hdr = client.get(
            "/oauth/authorize",
            params=auth_params,
            headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        assert en_by_hdr.status_code == 200
        assert '<html lang="en">' in en_by_hdr.text
        assert "Approve Access" in en_by_hdr.text

        # 3. 切回简体中文页并校验英文切换链接完整保留 OAuth 参数
        zh_page = client.get(zh_href)
        assert zh_page.status_code == 200
        assert '<html lang="zh-CN">' in zh_page.text
        assert "授权连接 BotBod 物理硬件" in zh_page.text
        m_en_link = re.search(r'<a href="([^"]+)">English</a>', zh_page.text)
        assert m_en_link is not None
        en_href = m_en_link.group(1).replace("&amp;", "&")
        qs_en = parse_qs(urlparse(en_href).query)
        assert qs_en["lang"] == ["en"]
        assert qs_en["state"] == ["state-i18n-42"]
        assert qs_en["code_challenge"] == [challenge]

        # 4. 英文页提交错误口令后仍保持英文并展示英文错误提示
        m_csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', en_page.text)
        assert m_csrf is not None
        wrong_pwd = client.post(
            "/oauth/authorize",
            data={
                **auth_params,
                "lang": "en",
                "csrf_token": m_csrf.group(1),
                "decision": "approve",
                "bot_id": "openai-dots-mcp",
                "admin_password": "wrong-password",
            },
            follow_redirects=False,
        )
        assert wrong_pwd.status_code == 401
        assert '<html lang="en">' in wrong_pwd.text
        assert "Incorrect admin password" in wrong_pwd.text

        # 5. CSRF 失效在英文请求头下返回英文错误描述
        csrf_bad = client.post(
            "/oauth/authorize",
            headers={"Accept-Language": "en-US"},
            data={
                **auth_params,
                "csrf_token": "expired-csrf-token",
                "decision": "approve",
                "admin_password": "secret-admin-pass-123",
            },
        )
        assert csrf_bad.status_code == 403
        err_desc = csrf_bad.json()["error_description"]
        assert "CSRF" in err_desc and not _CJK_RE.search(err_desc)


# ----------------------------------------------------------------------
# 3. 控制台引导、北向配方目录与核心控制台接口双语化测试
# ----------------------------------------------------------------------


def test_onboarding_bundles_all_targets_bilingual() -> None:
    for target in sorted(SUPPORTED_ONBOARDING_TARGETS):
        zh_bundle = build_bot_onboarding_bundle(
            target=target,
            mcp_url="https://hub.example.ts.net/mcp",
            webhook_url="https://hub.example.ts.net/adapters/demo/webhook",
            token="bbmcp_demo_token_123",
            token_mode="static",
            expires_in=None,
            bot_id="demo-bot",
            is_public_url=True,
            lang="zh-CN",
        )
        en_bundle = build_bot_onboarding_bundle(
            target=target,
            mcp_url="https://hub.example.ts.net/mcp",
            webhook_url="https://hub.example.ts.net/adapters/demo/webhook",
            token="bbmcp_demo_token_123",
            token_mode="static",
            expires_in=None,
            bot_id="demo-bot",
            is_public_url=True,
            lang="en",
        )
        assert set(zh_bundle.keys()) == set(en_bundle.keys())
        for field in ("snippet_label", "config_snippet", "prompt_text"):
            assert en_bundle[field]
            assert not _CJK_RE.search(en_bundle[field]), f"{target}.{field} 残留中文"
        assert en_bundle["steps"]
        for step in en_bundle["steps"]:
            assert not _CJK_RE.search(step), f"{target}.steps 残留中文: {step}"


def test_console_api_bilingual_recipes_onboarding_diagnostics_and_tts(tmp_path: Path) -> None:
    app = _build_app(tmp_path)
    with TestClient(app) as client:
        init_r = client.post(
            "/api/console/bootstrap/init",
            headers={"X-BotBod-Lang": "en"},
            json={
                "admin_password": "StrongPassword2026!",
                "network_mode": "lan",
            },
        )
        assert init_r.status_code == 200
        assert init_r.json()["hub_name"] == "My BotBod Hub"
        csrf = init_r.json()["csrf_token"]
        en_headers = {"X-BotBod-CSRF": csrf, "X-BotBod-Lang": "en"}

        # 1. 北向配方目录英文渲染（含 gemini-direct 免隧道配方与 openai-dots-mcp）
        rec_en = client.get("/api/console/northbridge/recipes", headers={"X-BotBod-Lang": "en"})
        assert rec_en.status_code == 200
        rec_payload = rec_en.json()
        assert len(rec_payload["drivers"]) == 5
        assert len(rec_payload["categories"]) == 5
        assert len(rec_payload["recipes"]) >= 20
        serialized_en = json.dumps(rec_payload, ensure_ascii=False)
        assert not _CJK_RE.search(serialized_en), "英文北向配方目录中不应出现任何中文字符"

        gemini_recipe = next(r for r in rec_payload["recipes"] if r["id"] == "gemini-direct")
        assert "Gemini" in gemini_recipe["name"]
        sys_prompt_field = next(
            f for f in gemini_recipe["fields"] if f["key"] == "system_prompt"
        )
        assert "companion" in str(sys_prompt_field["default"])
        assert not _CJK_RE.search(str(sys_prompt_field["default"]))

        # 2. OpenAI Dots 英文引导载荷
        ob_en = client.post(
            "/api/console/mcp/onboarding",
            headers=en_headers,
            json={"target": "openai_dots", "token_mode": "static"},
        )
        assert ob_en.status_code == 200
        ob_data = ob_en.json()
        assert "OpenAI Dots" in ob_data["snippet_label"]
        assert "botbod_speak" in ob_data["prompt_text"]
        assert not _CJK_RE.search(ob_data["prompt_text"])
        assert all(not _CJK_RE.search(s) for s in ob_data["steps"])

        # 3. 测试播报默认英文试音语句与英文 detail
        tts_en = client.post(
            "/api/console/media/test-tts",
            headers=en_headers,
            json={"target": "browser"},
        )
        assert tts_en.status_code == 200
        tts_data = tts_en.json()
        assert tts_data["ok"] is True
        assert not _CJK_RE.search(tts_data["detail"])

        # 4. 6 项全链路体检报告英文输出
        diag_en = client.post("/api/console/diagnostics/run", headers=en_headers)
        assert diag_en.status_code == 200
        diag_data = diag_en.json()
        assert len(diag_data["checks"]) == 6
        for item in diag_data["checks"]:
            assert not _CJK_RE.search(item["title"]), f"体检标题残留中文: {item}"
            assert not _CJK_RE.search(item["summary"]), f"体检摘要残留中文: {item}"

        # 5. 审计校验与中文默认兼容
        audit_en = client.post("/api/console/security/audit/verify", headers=en_headers)
        assert audit_en.status_code == 200
        assert not _CJK_RE.search(audit_en.json()["detail"])

        audit_zh = client.post(
            "/api/console/security/audit/verify",
            headers={"X-BotBod-CSRF": csrf},
        )
        assert audit_zh.status_code == 200
        assert _CJK_RE.search(audit_zh.json()["detail"])


# ----------------------------------------------------------------------
# 4. 衣橱英文描述、英文语音换装与防误触守卫测试
# ----------------------------------------------------------------------


def test_wardrobe_bilingual_catalog_english_voice_intents_and_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_starter_assets(tmp_path, monkeypatch)
    store = WardrobeStore(tmp_path / "wardrobe")
    outfits = store.list_outfits()
    catalog = get_wardrobe_catalog(store)

    # 1. 每套首发穿搭均提供中英文名称与描述，且 description_en 零中文
    assert len(catalog["outfits"]) == 4
    for item in catalog["outfits"]:
        assert item["name_zh"] and item["name_en"]
        assert item["description_zh"] and item["description_en"]
        assert not _CJK_RE.search(item["name_en"])
        assert not _CJK_RE.search(item["description_en"])

    # 2. 状态摘要英文渲染
    summary_en = describe_wardrobe(
        {"outfit_id": "raincoat", "outfit_name": "亮黄小雨衣", "effect": "rain"},
        lang="en",
    )
    assert "Sunny Raincoat" in summary_en and "Rain" in summary_en
    assert not _CJK_RE.search(summary_en)

    # 3. 英文换装 / 氛围特效 / 脱装 / AI 定制意图全命中
    cases = [
        ("put on raincoat", "install_outfit", "raincoat", "rain"),
        ("wear pajamas", "install_outfit", "pajamas", "sparkles"),
        ("french mime", "install_outfit", "french_mime", "none"),
        ("snow", "set_effect", None, "snow"),
        ("rain", "set_effect", None, "rain"),
        ("sparkles", "set_effect", None, "sparkles"),
        ("turn off snow", "set_effect", None, "none"),
        ("take off outfit", "clear_all", "default", "none"),
        ("back to default", "clear_all", "default", "none"),
    ]
    for utterance, exp_action, exp_outfit, exp_fx in cases:
        intent = parse_wardrobe_voice_intent(utterance, known_outfits=outfits)
        assert intent is not None, f"未能识别英文换装指令: {utterance!r}"
        assert intent.action == exp_action
        assert intent.outfit_id == exp_outfit
        assert intent.effect == exp_fx
        reply_en = intent.reply_for("en")
        assert reply_en and not _CJK_RE.search(reply_en)

    custom = parse_wardrobe_voice_intent(
        "make me a cyberpunk astronaut suit", known_outfits=outfits
    )
    assert custom is not None and custom.action == "custom_outfit"
    assert custom.custom_prompt and "astronaut" in custom.custom_prompt.lower()
    assert not _CJK_RE.search(custom.reply_for("en"))

    # 4. 严守防误触规则：普通设置 / Grok / 天气问答 / 闲聊绝不劫持
    non_intents = (
        "back to default grok",
        "back to default settings",
        "default config",
        "switch to default model",
        "let's discuss grok settings",
        "is it going to rain today?",
        "will it snow tomorrow",
        "how much is that yellow raincoat",
        "I walked in the rain yesterday",
        "恢复默认 Grok",
        "恢复默认设置",
        "切回默认模型",
    )
    for phrase in non_intents:
        assert parse_wardrobe_voice_intent(phrase, known_outfits=outfits) is None, (
            f"误劫持了非衣橱语句: {phrase!r}"
        )


# ----------------------------------------------------------------------
# 5. 情绪语境引擎英文关键词覆盖测试
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected_emotion", "expected_gesture"),
    [
        ("I am so happy today!", "happy", "wave"),
        ("I am super excited, let's cheer for the launch!", "excited", "celebrate"),
        ("Hmm, let me think carefully and analyze this.", "thinking", "ponder"),
        ("Whoa, I can't believe that happened!", "surprised", "startle"),
        ("Aww, thank you so much, I'm blushing!", "shy", "pet"),
        ("I'm getting so sleepy, time for a nap.", "comfort", "stretch"),
        ("I feel really sad and lonely today.", "comfort", "pet"),
        ("Cheer up, it will be okay, I'm with you.", "comfort", "pet"),
        ("Wave hello to everyone!", "happy", "wave"),
        ("Nodding along, that makes sense.", "thinking", "ponder"),
        ("Critical alert: battery low and disconnected.", "alert", "startle"),
        ("Could you tell me more? I am curious about it.", "curious", "curious"),
        ("The report lists three items for Tuesday.", "neutral", "none"),
    ],
)
def test_emotion_engine_english_keywords_and_gestures(
    text: str,
    expected_emotion: str,
    expected_gesture: str,
) -> None:
    cue = resolve_speech_cue(text)
    assert cue["emotion"] == expected_emotion
    assert cue["gesture"] == expected_gesture
    assert cue["source"] == "inferred"


def test_emotion_aliases_extended_english() -> None:
    assert normalize_emotion("sleepy") == "comfort"
    assert normalize_emotion("sad") == "comfort"
    assert normalize_emotion("cheer") == "excited"
    assert normalize_gesture("nod") == "ponder"
    assert normalize_gesture("cheer") == "celebrate"
    assert normalize_gesture("sleepy") == "stretch"
    assert normalize_gesture("wave") == "wave"


# ----------------------------------------------------------------------
# 6. 设备在 device.manifest 上报 lang="en" 时端到端双语反馈测试
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_device_manifest_reported_lang_drives_system_and_wardrobe_replies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_starter_assets(tmp_path, monkeypatch)
    app = _build_app(tmp_path)
    async with app.router.lifespan_context(app):
        core = app.state.core
        sent_frames: list[dict[str, Any]] = []
        seq = 0

        def _next_seq() -> int:
            nonlocal seq
            seq += 1
            return seq

        async def _send_json(obj: dict[str, Any]) -> None:
            sent_frames.append(obj)

        async def _send_bytes(_raw: bytes) -> None:
            return None

        async def _on_registered(_node_id: str) -> None:
            return None

        node_id = "waveshare-en-01"
        translator = BbpLiteTranslator(
            core=core,
            auth_device_id=node_id,
            send_json=_send_json,
            send_bytes=_send_bytes,
            next_seq=_next_seq,
            on_registered=_on_registered,
        )

        # 1. 设备在 device.manifest 上报 lang="en"
        await translator.handle_inbound_envelope(
            {
                "version": "1.0",
                "type": "device.manifest",
                "id": "m-en-1",
                "ts": 1000,
                "seq": 1,
                "payload": {
                    "node_id": node_id,
                    "model_id": "waveshare-esp32-s3-amoled-175c",
                    "display_name": "Waveshare EN",
                    "platform": "esp32-s3",
                    "firmware_version": "0.2.0",
                    "lang": "en-US",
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
                    },
                },
            }
        )
        assert core.get_node_lang(node_id) == "en"
        dev_rec = core.registry.get_device(node_id)
        assert dev_rec is not None and dev_rec.extra_metadata.get("lang") == "en"

        # 2. 设备触发系统短提示（例如未开启回合的合法 turn.text）应收到英文错误提示
        await translator.handle_inbound_envelope(
            {
                "version": "1.0",
                "type": "turn.text",
                "id": "t-err-1",
                "ts": 1001,
                "seq": 2,
                "payload": {"turn_id": "missing-turn", "role": "user", "text": "hello"},
            }
        )
        err_frames = [f for f in sent_frames if f.get("type") == "error"]
        assert err_frames
        assert "missing-turn" in err_frames[-1]["payload"]["message"]
        assert not _CJK_RE.search(err_frames[-1]["payload"]["message"])

        # 3. 语音换装回复与设备侧 install_outfit 名称均贴合英文设备语言
        sub = core.event_bus.subscribe(node_id=node_id, maxsize=64)
        try:
            ack = await core.submit_turn(
                TurnRequest(
                    turn_id="turn-en-raincoat",
                    node_id=node_id,
                    modality=TurnModality.TEXT,
                    text="put on raincoat",
                )
            )
            assert ack.accepted is True
            events = []
            while True:
                try:
                    ev = await sub.get(timeout=0.2)
                    events.append(ev)
                    if ev.event_type == "task_done":
                        break
                except TimeoutError:
                    break

            invoke_ev = next(
                e
                for e in events
                if e.event_type == "device_invoke"
                and e.payload.get("command") == "wardrobe.install_outfit"
            )
            assert invoke_ev.payload["params"]["name"] == "Sunny Raincoat"

            delta_ev = next(e for e in events if e.event_type == "text_delta")
            reply_text = delta_ev.payload["text"]
            assert "Sunny Raincoat" in reply_text
            assert not _CJK_RE.search(reply_text)
        finally:
            sub.close()


# ----------------------------------------------------------------------
# 7. P0-1 / P1-1 / P1-2 / P1-3 / P2-2 / P2-4 专项深度回归测试
# ----------------------------------------------------------------------


def test_p0_static_routes_whitelist_and_avatar_gallery_extensions(tmp_path: Path) -> None:
    """P0-1：直连中枢放行 i18n-core.js、角色画廊全套资源、.jpg/.bbdv 后缀及双语错误提示。"""
    from botbod_hub.console.router import (
        _ALLOWED_FIRMWARE_EXTENSIONS,
        _ALLOWED_STATIC_EXTENSIONS,
        _EXPLICIT_STATIC_MEDIA_TYPES,
    )

    assert ".bbdv" in _ALLOWED_STATIC_EXTENSIONS
    assert ".bbdv" in _ALLOWED_FIRMWARE_EXTENSIONS
    assert _EXPLICIT_STATIC_MEDIA_TYPES[".bbdv"] == "application/octet-stream"

    app = _build_app(tmp_path)
    repo_root = Path(__file__).resolve().parents[2]
    bbdv_disk = (
        repo_root / "web" / "firmware" / "botbod-waveshare-s3-175c" / "jelly_blob_466.bbdv"
    )
    with TestClient(app) as client:
        for route in (
            "/i18n-core.js",
            "/avatars.html",
            "/avatars",
            "/avatars-i18n.js",
            "/avatars-gallery.js",
            "/avatars-gallery.css",
            "/firmware/botbod-waveshare-s3-175c/manifest.json",
            "/firmware/botbod-waveshare-s3-175c/avatars/catalog.json",
            "/firmware/botbod-waveshare-s3-175c/avatars/jelly-blob.jpg",
            "/console/firmware/botbod-waveshare-s3-175c/avatars/jelly-blob.jpg",
        ):
            resp = client.get(route)
            assert resp.status_code == 200, (
                f"路由 {route} 返回 {resp.status_code}: {resp.text[:120]}"
            )

        # 大体积 .bbdv 在公开洁净仓库通过 Release 分发：磁盘存在时须 200，缺失时须 404 而非 403
        for bbdv_route in (
            "/firmware/botbod-waveshare-s3-175c/jelly_blob_466.bbdv",
            "/console/firmware/botbod-waveshare-s3-175c/jelly_blob_466.bbdv",
        ):
            resp = client.get(bbdv_route, headers={"X-BotBod-Lang": "en"})
            if bbdv_disk.is_file():
                assert resp.status_code == 200, (
                    f"路由 {bbdv_route} 返回 {resp.status_code}: {resp.text[:120]}"
                )
            else:
                assert resp.status_code == 404, (
                    f"公开洁净仓路由 {bbdv_route} 应放行后缀并返回 404，实际 {resp.status_code}"
                )
                assert not _CJK_RE.search(resp.text)

        # 非白名单后缀文件禁止直接下载（保持 403 安全边界），且英文请求返回英文错误
        bad_ext = client.get(
            "/console/make_manifest.py",
            headers={"X-BotBod-Lang": "en"},
        )
        assert bad_ext.status_code == 403
        assert not _CJK_RE.search(bad_ext.text)

        # 不存在的资源在英文请求下返回英文 404
        not_found = client.get(
            "/firmware/botbod-waveshare-s3-175c/missing_999.jpg",
            headers={"X-BotBod-Lang": "en"},
        )
        assert not_found.status_code == 404
        assert not _CJK_RE.search(not_found.text)


def test_p1_2_voice_english_segment_join_auto_tts_prompt_and_aliases() -> None:
    """P1-2：验证英文多段拼接空格、auto 语种归一、自动音色、Gemini 提示词与英文唤醒别名。"""
    from botbod_hub.console.bootstrap import _DEFAULT_VOICE_ALIASES
    from botbod_hub.media.cloud_providers import GeminiSttEngine
    from botbod_hub.media.providers import (
        EdgeTtsEngine,
        _join_transcript_segments,
        _normalize_stt_language,
    )

    joined_en = _join_transcript_segments(["Hello world.", "How are you?"])
    assert joined_en == "Hello world. How are you?"
    assert _join_transcript_segments(["今天", "天气很好"]) == "今天天气很好"
    assert _join_transcript_segments(["Check", "ESP32", "status"]) == "Check ESP32 status"
    assert _normalize_stt_language("auto") is None
    assert _normalize_stt_language("AUTO") is None
    assert _normalize_stt_language("en") == "en"

    tts = EdgeTtsEngine(default_voice_id="auto")
    assert tts._select_voice("Hello BotBod", None) == "en-US-AriaNeural"
    assert tts._select_voice("你好小椋", None) == "zh-CN-XiaoxiaoNeural"

    prompt_en = GeminiSttEngine._build_transcription_prompt("en")
    assert prompt_en and not _CJK_RE.search(prompt_en)
    prompt_auto = GeminiSttEngine._build_transcription_prompt("auto")
    assert prompt_auto and not _CJK_RE.search(prompt_auto)

    # 默认唤醒别名覆盖主要内置 Bot 的英文与中文表达
    for bot_key in ("grok-bot", "openai-dots", "openai-dots-mcp"):
        aliases = _DEFAULT_VOICE_ALIASES.get(bot_key, [])
        assert any(not _CJK_RE.search(a) for a in aliases), f"{bot_key} 缺少英文唤醒别名"
    assert "hey grok" in _DEFAULT_VOICE_ALIASES["grok-bot"]
    assert "hey dots" in _DEFAULT_VOICE_ALIASES["openai-dots"]


@pytest.mark.asyncio
async def test_p1_1_and_p1_3_hosted_clock_stream_mdns_discovery_english(
    tmp_path: Path,
) -> None:
    """P1-1 & P1-3：托管闹钟、控制台实时流、mDNS 详情、北桥嗅探在英文语境下均 0 中文泄露。"""
    from botbod_hub.console.stream import ConsoleEventStream
    from botbod_hub.core.event_bus import EventBus
    from botbod_hub.core.models import HubEvent
    from botbod_hub.network.mdns import MdnsBroadcaster
    from botbod_hub.northbridge.discovery import sniff_bot_url

    # 1. 控制台实时事件流按 lang 本地化标题
    stream = ConsoleEventStream(EventBus(), max_history=16)
    formatted_en = stream._format_hub_event(
        HubEvent(event_type="turn_started", node_id="bb-01", payload={"summary": "Hello"}),
        lang="en",
    )
    formatted_zh = stream._format_hub_event(
        HubEvent(event_type="turn_started", node_id="bb-01", payload={"summary": "Hello"}),
        lang="zh-CN",
    )
    assert formatted_en["title"] and not _CJK_RE.search(formatted_en["title"])
    assert _CJK_RE.search(formatted_zh["title"])
    stream._history.append(formatted_zh)
    en_hist = stream.get_history(lang="en")
    assert len(en_hist) == 1
    assert en_hist[0]["title"] and not _CJK_RE.search(en_hist[0]["title"])

    # 2. mDNS 状态详情按语言渲染
    broadcaster = MdnsBroadcaster(http_host="127.0.0.1", http_port=8080)
    en_mdns = broadcaster.status(lang="en").to_dict()
    zh_mdns = broadcaster.status(lang="zh-CN").to_dict()
    assert en_mdns["detail"] and not _CJK_RE.search(en_mdns["detail"])
    assert _CJK_RE.search(zh_mdns["detail"])

    # 3. 北桥地址嗅探在英文模式下抛出英文协议错误（零中文泄露）
    from botbod_hub.core.models import AdapterError

    with pytest.raises(AdapterError) as sniff_exc:
        await sniff_bot_url("ftp://invalid.example.com", lang="en")
    assert "http://" in str(sniff_exc.value)
    assert not _CJK_RE.search(str(sniff_exc.value))

    # 4. 托管闹钟对设为 en 的设备推送英文卡片与播报
    app = _build_app(tmp_path)
    async with app.router.lifespan_context(app):
        core = app.state.core
        node_id = "clock-en-01"
        core.set_node_lang(node_id, "en")
        core._hosted_clocks.setdefault(node_id, {})["tm-en-1"] = None  # type: ignore[assignment]
        sub = core.event_bus.subscribe(node_id=node_id, maxsize=16)
        try:
            await core._fire_hosted_clock(
                node_id=node_id,
                bot_id="grok-bot",
                alarm_id="tm-en-1",
                kind="alarm",
                label="",
                delay_s=0.0,
            )
            ev = await sub.get(timeout=0.5)
            assert ev.event_type == "assistant_card"
            assert ev.payload["title"] and not _CJK_RE.search(ev.payload["title"])
            assert ev.payload["body"] and not _CJK_RE.search(ev.payload["body"])
        finally:
            sub.close()


def test_p2_default_lang_env_and_oauth_401_security_headers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2-1/P2-2/P2-4：BOTBOD_DEFAULT_LANG 动态生效，OAuth 401 响应补全点击劫持与嗅探安全头。"""
    from botbod_hub.i18n import get_default_lang

    monkeypatch.setenv("BOTBOD_DEFAULT_LANG", "en")
    assert get_default_lang() == "en"
    monkeypatch.setenv("BOTBOD_DEFAULT_LANG", "zh-CN")
    assert get_default_lang() == "zh-CN"

    app = _build_app(tmp_path)
    with TestClient(app) as client:
        _, challenge = _make_pkce_pair()
        reg = client.post(
            "/oauth/register",
            json={
                "client_name": "SecHeaderClient",
                "redirect_uris": ["http://127.0.0.1:9999/cb"],
                "grant_types": ["authorization_code"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
        )
        assert reg.status_code == 201
        cid = reg.json()["client_id"]
        get_resp = client.get(
            "/oauth/authorize",
            params={
                "response_type": "code",
                "client_id": cid,
                "redirect_uri": "http://127.0.0.1:9999/cb",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "st-sec-1",
                "lang": "en",
            },
        )
        assert get_resp.status_code == 200
        csrf_m = re.search(r'name="csrf_token"\s+value="([^"]+)"', get_resp.text)
        assert csrf_m is not None
        post_resp = client.post(
            "/oauth/authorize",
            data={
                "client_id": cid,
                "redirect_uri": "http://127.0.0.1:9999/cb",
                "state": "st-sec-1",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "scope": "mcp:tools",
                "csrf_token": csrf_m.group(1),
                "decision": "approve",
                "admin_password": "wrong-password-12345",
                "lang": "en",
            },
            follow_redirects=False,
        )
        assert post_resp.status_code == 401
        assert post_resp.headers.get("x-frame-options") == "DENY"
        assert post_resp.headers.get("x-content-type-options") == "nosniff"
        body_without_switcher = post_resp.text.replace("简体中文", "")
        assert not _CJK_RE.search(body_without_switcher)


def test_accept_language_q0_rejection_and_ws_live_set_lang(tmp_path: Path) -> None:
    """校验 Accept-Language 的 q=0 拒绝语义及控制台 WebSocket 无断连在线切语推送。"""
    from botbod_hub.i18n import parse_accept_language

    assert parse_accept_language("zh-CN;q=0") == "en"
    assert parse_accept_language("en;q=0") == "zh-CN"
    assert parse_accept_language("zh-CN;q=0, *;q=0.5") == "en"

    app = _build_app(tmp_path)
    with TestClient(app) as client:
        init_res = client.post(
            "/api/console/bootstrap/init",
            json={
                "hub_name": "WS Lang Hub",
                "admin_password": "TestPassword123!",
                "network_mode": "lan",
            },
        )
        assert init_res.status_code == 200
        with client.websocket_connect("/api/console/stream?lang=zh-CN") as ws:
            # 不断连直接发送切语控制帧切换为英文
            ws.send_json({"type": "set_lang", "lang": "en"})
            # 给事件循环一个切换时间片确保 set_lang 控制帧先被消费
            import time

            time.sleep(0.05)
            # 触发一个标准事件，验证收到的标题已切换为英文且无中文
            app.state.core.event_bus.publish(
                HubEvent(
                    event_type="reply_final",
                    node_id="node-ws-lang",
                    bot_id="grok-bot",
                    payload={"text": "Hello from live stream"},
                )
            )
            received = None
            for _ in range(10):
                item = ws.receive_json()
                if item.get("summary") == "Hello from live stream":
                    received = item
                    break
            assert received is not None
            assert received["type"] == "turn"
            assert received["title"] and not _CJK_RE.search(received["title"])


def test_all_media_engines_auto_voice_and_language_normalization() -> None:
    """校验全系 STT/TTS 引擎正确处理 auto 音色与语种，绝不将 auto 原样发往云端或硬退中文。"""
    from botbod_hub.media.cloud_providers import (
        DEFAULT_DASHSCOPE_TTS_VOICE,
        DEFAULT_GEMINI_TTS_VOICE,
        DEFAULT_XAI_TTS_VOICE,
        DashScopeTtsEngine,
        GeminiTtsEngine,
        XaiTtsEngine,
        _normalize_cloud_stt_lang,
        _resolve_cloud_voice,
    )
    from botbod_hub.media.providers import (
        EdgeTtsEngine,
        OpenAiCompatibleTtsEngine,
        _join_transcript_segments,
    )

    # 1. EdgeTtsEngine 尊重显式 voice_id="auto" 且识别日/中/英
    edge_fixed = EdgeTtsEngine(default_voice_id="zh-CN-XiaoxiaoNeural")
    assert edge_fixed._select_voice("Hello world", "auto") == "en-US-AriaNeural"
    assert edge_fixed._select_voice("こんにちは世界", "auto") == "ja-JP-NanamiNeural"
    assert edge_fixed._select_voice("你好世界", "auto") == "zh-CN-XiaoxiaoNeural"

    # 2. OpenAI 兼容与三大云端 TTS 将 auto 归一为合法默认音色
    oa_tts = OpenAiCompatibleTtsEngine(api_base="http://127.0.0.1:9999/v1", default_voice_id="auto")
    assert oa_tts._default_voice == "alloy"
    assert (
        _resolve_cloud_voice("auto", "auto", DEFAULT_GEMINI_TTS_VOICE)
        == DEFAULT_GEMINI_TTS_VOICE
    )
    assert (
        GeminiTtsEngine(api_key="k", default_voice_id="auto")._default_voice_id
        == DEFAULT_GEMINI_TTS_VOICE
    )
    assert (
        DashScopeTtsEngine(api_key="k", default_voice_id="auto")._default_voice_id
        == DEFAULT_DASHSCOPE_TTS_VOICE
    )
    xai_tts = XaiTtsEngine(api_key="k", default_voice_id="auto", default_language="auto")
    assert xai_tts._default_voice_id == DEFAULT_XAI_TTS_VOICE
    assert xai_tts._default_language == "auto"
    assert _normalize_cloud_stt_lang("auto") == ""
    assert _normalize_cloud_stt_lang("en") == "en"

    # 3. 多段转写拼接：日文紧凑、英文补空格、括号标点不误插空格
    assert _join_transcript_segments(["こんにちは", "世界"]) == "こんにちは世界"
    assert _join_transcript_segments(["(", "Hello", "world", ")"]) == "(Hello world)"


def test_external_mcp_contracts_have_zero_cjk_leak() -> None:
    """核验对外公开 MCP 协议文件、衣橱扩展工具、双向信道工具描述均无中文残留。"""
    from botbod_hub.mcp_channel import CHANNEL_TOOLS_SCHEMA
    from botbod_hub.mcp_server.schemas import _SPEAK_CUE_DESCRIPTION_SUFFIX
    from botbod_hub.mcp_server.wardrobe import WARDROBE_MCP_TOOL_SPEC

    assert not _CJK_RE.search(_SPEAK_CUE_DESCRIPTION_SUFFIX)
    assert not _CJK_RE.search(json.dumps(WARDROBE_MCP_TOOL_SPEC, ensure_ascii=False))
    assert not _CJK_RE.search(json.dumps(CHANNEL_TOOLS_SCHEMA, ensure_ascii=False))


