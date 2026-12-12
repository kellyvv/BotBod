"""全栈跨端多语言完整性与缺译门控脚本的单元测试套件。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts import check_i18n


def _write(base: Path, rel: str, content: str) -> Path:
    target = base / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _populate_valid_synthetic_repo(root: Path) -> None:
    """在临时目录构造一套四端齐全且 100% 合规的合成多语言仓库。"""
    # 1. Web 前端词典（包含 i18n.js、console-i18n.js、avatars-i18n.js）
    _write(
        root,
        "web/i18n.js",
        """export const STRINGS = Object.freeze({
  "zh-CN": Object.freeze({
    "page.title": "刷机台",
    "status.count": "在线 {online}/{total}",
    "install.dialogLanguage": "弹窗以英文显示",
    "footer.built.after": "",
  }),
  en: Object.freeze({
    "page.title": "Web Flasher",
    "status.count": "Online {online}/{total}",
    "install.dialogLanguage": "",
    "footer.built.after": ".",
  }),
  ja: Object.freeze({
    "page.title": "フラッシャー",
    "status.count": "オンライン {online}/{total}",
    "install.dialogLanguage": "ダイアログは英語です",
    "footer.built.after": "",
  }),
});
""",
    )
    _write(
        root,
        "web/console-i18n.js",
        """export const STRINGS = Object.freeze({
  "zh-CN": Object.freeze({
    "app.title": "统一控制台",
    "greet": "你好 {name}",
  }),
  en: Object.freeze({
    "app.title": "Unified Console",
    "greet": "Hello {name}",
  }),
  ja: Object.freeze({
    "app.title": "コンソール",
    "greet": "こんにちは {name}",
  }),
});
""",
    )
    _write(
        root,
        "web/avatars-i18n.js",
        """export const STRINGS = Object.freeze({
  "zh-CN": Object.freeze({
    "gallery.title": "角色画廊",
    "gallery.count": "共 {count} 套",
  }),
  en: Object.freeze({
    "gallery.title": "Avatar Gallery",
    "gallery.count": "{count} outfits",
  }),
  ja: Object.freeze({
    "gallery.title": "ギャラリー",
    "gallery.count": "{count} 件",
  }),
});
""",
    )

    # 2. Hub 后端 JSON 语言包（覆盖字符串、嵌套对象与字符串列表）
    _write(
        root,
        "hub/src/botbod_hub/locales/en.json",
        json.dumps(
            {
                "hub.ready": "Hub ready on {host}",
                "approval": {"approved": "Action approved"},
                "onboarding.steps": ["1. Open {url}", "2. Confirm"],
            },
            ensure_ascii=False,
            indent=2,
        ),
    )
    _write(
        root,
        "hub/src/botbod_hub/locales/zh_CN.json",
        json.dumps(
            {
                "hub.ready": "中枢已就绪：{host}",
                "approval": {"approved": "已批准执行"},
                "onboarding.steps": ["1. 打开 {url}", "2. 确认"],
            },
            ensure_ascii=False,
            indent=2,
        ),
    )
    _write(
        root,
        "hub/src/botbod_hub/locales/ja.json",
        json.dumps(
            {
                "hub.ready": "ハブ準備完了：{host}",
                "approval": {"approved": "承認しました"},
                "onboarding.steps": ["1. {url} を開く", "2. 確認"],
            },
            ensure_ascii=False,
            indent=2,
        ),
    )

    # 3. ESP32 原生固件词典（包含 3 种语言扩展与 %% 转义验证）
    _write(
        root,
        "firmware/botbod-esp32/main/botbod_i18n.h",
        """#pragma once
typedef enum {
    BOTBOD_LANG_ZH_CN = 0,
    BOTBOD_LANG_EN = 1,
    BOTBOD_LANG_FR = 2,
    BOTBOD_LANG_COUNT
} botbod_lang_t;

typedef enum {
    BB_STR_HELLO = 0,
    BB_STR_PROGRESS_FMT,
    BB_STR_TIMER_FMT,
    BB_STR_COUNT
} bb_str_id_t;
""",
    )
    _write(
        root,
        "firmware/botbod-esp32/main/botbod_i18n.c",
        """#include "botbod_i18n.h"
static const botbod_lang_meta_t k_lang_meta[BOTBOD_LANG_COUNT] = {
    [BOTBOD_LANG_ZH_CN] = {"zh", "zh-CN", "简体中文"},
    [BOTBOD_LANG_EN]    = {"en", "en",    "English"},
    [BOTBOD_LANG_FR]    = {"fr", "fr",    "Français"},
};

static const char *const k_i18n_table[BOTBOD_LANG_COUNT][BB_STR_COUNT] = {
    [BOTBOD_LANG_ZH_CN] = {
        [BB_STR_HELLO]        = "你好",
        [BB_STR_PROGRESS_FMT] = "进度 %u%%（%s）",
        [BB_STR_TIMER_FMT]    = "%02u 分 %02u 秒",
    },
    [BOTBOD_LANG_EN] = {
        [BB_STR_HELLO]        = "Hello " "world",
        [BB_STR_PROGRESS_FMT] = "Progress %u%% (%s)",
        [BB_STR_TIMER_FMT]    = "%02u min %02u sec",
    },
    [BOTBOD_LANG_FR] = {
        [BB_STR_HELLO]        = "Bonjour",
        [BB_STR_PROGRESS_FMT] = "Progression %u%% (%s)",
        [BB_STR_TIMER_FMT]    = "%02u min %02u s",
    },
};
""",
    )

    # 4. 双语文档与互链
    _write(
        root,
        "README.md",
        "# BotBod\n\n> Language: **English** | [简体中文](README.zh-CN.md)\n\n"
        "- [Setup](docs/guides/en/openai-dots-setup.md)\n"
        "- [External](https://example.com/ok)\n"
        "```md\n[ignored](nonexistent-inside-fence.md)\n```\n",
    )
    _write(
        root,
        "README.zh-CN.md",
        "# BotBod\n\n> 语言：[English](README.md) | **简体中文**\n\n"
        "- [教程](docs/guides/openai-dots-setup.md)\n",
    )
    for fname in check_i18n.CORE_BILINGUAL_GUIDES:
        _write(
            root,
            f"docs/guides/{fname}",
            f"# 中文指南\n\n> 语言：**简体中文** | [English](en/{fname})\n",
        )
        _write(
            root,
            f"docs/guides/en/{fname}",
            f"# English Guide\n\n> Language: **English** | [简体中文](../{fname})\n",
        )


def test_full_synthetic_repo_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """四端齐全且一致的合成目录应当 0 违规通过，且支持 JSON 输出。"""
    _populate_valid_synthetic_repo(tmp_path)

    exit_code = check_i18n.main(["--root", str(tmp_path), "--format", "json"])
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert payload["violations"] == []
    assert "web/i18n.js" in payload["checked_targets"]
    assert "web/avatars-i18n.js" in payload["checked_targets"]
    assert "hub/src/botbod_hub/locales/en.json" in payload["checked_targets"]
    assert "firmware/botbod-esp32/main/botbod_i18n.c" in payload["checked_targets"]
    assert "README.md" in payload["checked_targets"]


def test_web_missing_key_and_extra_key_blocked(tmp_path: Path) -> None:
    """Web 词典漏键与多余键必须被 WEB-KEYS 精准拦截。"""
    _write(
        tmp_path,
        "web/console-i18n.js",
        """export const STRINGS = Object.freeze({
  "zh-CN": Object.freeze({
    "a": "甲",
    "extra_only_zh": "多余键",
  }),
  en: Object.freeze({
    "a": "Alpha",
    "b": "Beta",
  }),
});
""",
    )
    report = check_i18n.run_i18n_audit(tmp_path)
    assert not report.passed
    rules = [v.rule_id for v in report.violations]
    assert rules.count("WEB-KEYS") == 2
    details = "\n".join(v.detail for v in report.violations)
    assert "b" in details
    assert "extra_only_zh" in details


def test_web_empty_placeholder_and_en_cjk_blocked(tmp_path: Path) -> None:
    """Web 词典空串、占位符不匹配、英文混入汉字必须全部拦截。"""
    _write(
        tmp_path,
        "web/avatars-i18n.js",
        """export const STRINGS = Object.freeze({
  "zh-CN": Object.freeze({
    "title": "   ",
    "fmt": "共 {total} 项",
    "clean": "正常",
  }),
  en: Object.freeze({
    "title": "Gallery",
    "fmt": "Total {count} items",
    "clean": "Clean 混入中文",
  }),
});
""",
    )
    report = check_i18n.run_i18n_audit(tmp_path)
    assert not report.passed
    rule_ids = {v.rule_id for v in report.violations}
    assert {"WEB-EMPTY", "WEB-PLACEHOLDER", "WEB-EN-CJK"} <= rule_ids


def test_hub_locales_missing_key_placeholder_empty_and_cjk(tmp_path: Path) -> None:
    """Hub 语言包缺键、空串、列表类型不一致、占位符错配、英文混汉字与重复键全部拦截。"""
    _write(
        tmp_path,
        "hub/src/botbod_hub/locales/en.json",
        '{\n'
        '  "ok": "OK 中文",\n'
        '  "fmt": "Hello {user}",\n'
        '  "steps": ["Step 1 {url}", "Step 2 泄露"],\n'
        '  "miss": "Only in en"\n'
        '}\n',
    )
    _write(
        tmp_path,
        "hub/src/botbod_hub/locales/zh_CN.json",
        '{\n'
        '  "ok": "",\n'
        '  "fmt": "你好 {name}",\n'
        '  "fmt": "重复 {name}",\n'
        '  "steps": "不应退化为字符串"\n'
        '}\n',
    )
    report = check_i18n.run_i18n_audit(tmp_path)
    assert not report.passed
    rule_ids = {v.rule_id for v in report.violations}
    assert {
        "HUB-EN-CJK",
        "HUB-KEYS",
        "HUB-EMPTY",
        "HUB-PLACEHOLDER",
        "HUB-DUP-KEY",
        "HUB-TYPE",
    } <= rule_ids


def test_firmware_missing_key_empty_placeholder_order_and_en_cjk(tmp_path: Path) -> None:
    """固件词典缺枚举、空串/NULL、printf 占位符顺序/类型错配与英文混汉字全部拦截。"""
    _write(
        tmp_path,
        "firmware/botbod-esp32/main/botbod_i18n.h",
        """typedef enum {
    BOTBOD_LANG_ZH_CN = 0,
    BOTBOD_LANG_EN = 1,
    BOTBOD_LANG_COUNT
} botbod_lang_t;

typedef enum {
    BB_STR_A = 0,
    BB_STR_B,
    BB_STR_C,
    BB_STR_D,
    BB_STR_COUNT
} bb_str_id_t;
""",
    )
    _write(
        tmp_path,
        "firmware/botbod-esp32/main/botbod_i18n.c",
        """static const char *const k_i18n_table[BOTBOD_LANG_COUNT][BB_STR_COUNT] = {
    [BOTBOD_LANG_ZH_CN] = {
        [BB_STR_A] = "顺序错位：%d 和 %s",
        [BB_STR_B] = "",
        [BB_STR_C] = "正常",
    },
    [BOTBOD_LANG_EN] = {
        [BB_STR_A] = "Order: %s then %d",
        [BB_STR_B] = "Non empty",
        [BB_STR_C] = "Leak 汉字",
        [BB_STR_D] = "Only EN",
    },
};
""",
    )
    report = check_i18n.run_i18n_audit(tmp_path)
    assert not report.passed
    rule_ids = {v.rule_id for v in report.violations}
    assert {"FW-KEYS", "FW-EMPTY", "FW-PLACEHOLDER", "FW-EN-CJK"} <= rule_ids


def test_docs_missing_crosslink_and_broken_link_blocked(tmp_path: Path) -> None:
    """README 缺少双向互链与英文指南站内断链必须被拦截。"""
    _write(tmp_path, "README.md", "# BotBod\n\nNo Chinese link here.\n")
    _write(tmp_path, "README.zh-CN.md", "# BotBod\n\n[English](README.md)\n")
    _write(
        tmp_path,
        "docs/guides/openai-dots-setup.md",
        "# 中文教程\n\n[English](en/openai-dots-setup.md)\n",
    )
    _write(
        tmp_path,
        "docs/guides/en/openai-dots-setup.md",
        "# English Guide\n\n[简体中文](../openai-dots-setup.md)\n\n"
        "[Broken](./does-not-exist.md)\n",
    )

    report = check_i18n.run_i18n_audit(tmp_path)
    assert not report.passed
    rule_ids = {v.rule_id for v in report.violations}
    assert "DOCS-CROSSLINK" in rule_ids
    assert "DOCS-LINK" in rule_ids


def test_cli_exit_codes(tmp_path: Path) -> None:
    """验证 CLI 返回码：违规返回 1，无效目录返回 2。"""
    _write(tmp_path, "README.md", "# Only English README\n")
    assert check_i18n.main(["--root", str(tmp_path)]) == 1
    assert check_i18n.main(["--root", str(tmp_path / "missing-dir")]) == 2


def test_real_repository_passes() -> None:
    """当前真实 BotBod 仓库必须全绿通过严格全栈多语言门控检查。"""
    repo_root = Path(__file__).resolve().parents[2]
    report = check_i18n.run_i18n_audit(repo_root, strict_full=True)
    assert report.passed, f"真实仓库多语言门控失败: {report.violations}"


def test_fail_closed_on_empty_or_missing_structure(tmp_path: Path) -> None:
    """空目录、缺失核心语言目录或严格全栈缺端时必须故障闭锁，严禁静默通过。"""
    # 1. 空目录必须报 AUDIT-EMPTY
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    rep_empty = check_i18n.run_i18n_audit(empty_dir)
    assert not rep_empty.passed
    assert any(v.rule_id == "AUDIT-EMPTY" for v in rep_empty.violations)

    # 2. 存在模块容器但缺失对应多语言文件必须报 AUDIT-MISSING / DOCS-MISSING
    partial = tmp_path / "partial"
    _write(partial, "web/avatars.html", "<html></html>")
    _write(partial, "hub/src/botbod_hub/__init__.py", "")
    _write(partial, "firmware/botbod-esp32/main/app_main.c", "")
    _write(partial, "docs/guides/board-flashing.md", "# 烧录指南\n")
    rep_partial = check_i18n.run_i18n_audit(partial)
    assert not rep_partial.passed
    rule_ids = {v.rule_id for v in rep_partial.violations}
    assert "AUDIT-MISSING" in rule_ids
    assert "DOCS-MISSING" in rule_ids

    # 3. 仅有单个词典时，strict_full=True 必须拦截缺失的其他端
    only_web = tmp_path / "only_web"
    _write(
        only_web,
        "web/i18n.js",
        'export const STRINGS = { en: { a: "A" }, "zh-CN": { a: "甲" } };\n',
    )
    assert check_i18n.run_i18n_audit(only_web).passed
    strict_rep = check_i18n.run_i18n_audit(only_web, strict_full=True)
    assert not strict_rep.passed
    assert any(v.rule_id == "AUDIT-MISSING" for v in strict_rep.violations)


def test_format_specifier_and_hub_list_item_parity_blocked(tmp_path: Path) -> None:
    """Python/JS 格式说明符、C printf 宽度标志及 Hub 列表长度与逐项占位符错配必须全部拦截。"""
    _write(
        tmp_path,
        "hub/src/botbod_hub/locales/en.json",
        json.dumps(
            {
                "metric": "Latency {ms:.1f} ms",
                "steps": ["Open {url}", "Confirm {code}"],
                "len_mismatch": ["Step 1", "Step 2"],
            }
        ),
    )
    _write(
        tmp_path,
        "hub/src/botbod_hub/locales/zh_CN.json",
        json.dumps(
            {
                "metric": "延迟 {ms:.2f} 毫秒",
                "steps": ["确认 {code}", "打开 {url}"],
                "len_mismatch": ["第一步"],
            },
            ensure_ascii=False,
        ),
    )
    _write(
        tmp_path,
        "firmware/botbod-esp32/main/botbod_i18n.h",
        "typedef enum { BOTBOD_LANG_ZH_CN = 0, BOTBOD_LANG_EN = 1, "
        "BOTBOD_LANG_COUNT } botbod_lang_t;\n"
        "typedef enum { BB_STR_T = 0, BB_STR_COUNT } bb_str_id_t;\n",
    )
    _write(
        tmp_path,
        "firmware/botbod-esp32/main/botbod_i18n.c",
        "static const char *const k_i18n_table[BOTBOD_LANG_COUNT][BB_STR_COUNT] = {\n"
        '  [BOTBOD_LANG_ZH_CN] = { [BB_STR_T] = "%u 秒" },\n'
        '  [BOTBOD_LANG_EN] = { [BB_STR_T] = "%02u sec" },\n'
        "};\n",
    )

    rep = check_i18n.run_i18n_audit(tmp_path)
    assert not rep.passed
    rule_ids = {v.rule_id for v in rep.violations}
    assert {"HUB-PLACEHOLDER", "HUB-LIST-LEN", "FW-PLACEHOLDER"} <= rule_ids
    details = "\n".join(v.detail for v in rep.violations)
    assert "ms:.2f" in details
    assert "steps'[0]" in details or "steps" in details
    assert "%02u" in details


def test_en_docs_cjk_leak_and_console_ui_dist_guards(tmp_path: Path) -> None:
    """英文文档正文中文泄露、console-ui 硬编码中文与 console-dist 缺失/过期均须拦截。"""
    _write(
        tmp_path,
        "README.md",
        "# BotBod\n\n> Language: **English** | [简体中文](README.zh-CN.md)\n\n"
        "Here is a leaked 中文 paragraph.\n",
    )
    _write(tmp_path, "README.zh-CN.md", "# BotBod\n\n[English](README.md)\n")
    _write(
        tmp_path,
        "console-ui/src/App.tsx",
        '// 合法中文注释不受影响\n'
        'const LANGS = [{ value: "zh-CN", label: "中文" }];\n'
        'export const bad = "硬编码未国际化中文";\n',
    )
    _write(
        tmp_path,
        "console-dist/index.html",
        '<script type="module" src="./console-assets/index-old.js"></script>\n',
    )
    _write(
        tmp_path,
        "console-dist/console-assets/index-old.js",
        'console.log("stale bundle without i18n headers");\n',
    )

    rep = check_i18n.run_i18n_audit(tmp_path)
    assert not rep.passed
    rule_ids = {v.rule_id for v in rep.violations}
    assert {"DOCS-EN-CJK", "CONSOLE-UI-CJK", "CONSOLE-DIST-SYNC"} <= rule_ids


def test_console_ui_missing_key_and_mcp_spec_cjk_guards(tmp_path: Path) -> None:
    """console-ui 引用未定义翻译键与 MCP 协议契约混入中文均须被门控拦截。"""
    _write(
        tmp_path,
        "web/console-i18n.js",
        'const STRINGS = {\n'
        '  en: { "voice.title": "Voice" },\n'
        '  "zh-CN": { "voice.title": "语音" },\n'
        '};\n',
    )
    _write(
        tmp_path,
        "console-ui/src/pages/VoicePage.tsx",
        'const OPTS = [{ value: "w", labelKey: "voice.nonexistentKey" }];\n'
        'export const label = t("voice.anotherMissingKey");\n',
    )
    _write(
        tmp_path,
        "console-dist/index.html",
        '<script type="module" src="./console-assets/index-x.js"></script>\n',
    )
    _write(
        tmp_path,
        "console-dist/console-assets/index-x.js",
        'const h = "X-BotBod-Lang"; const g = "avatars.html"; const m = "set_lang";\n',
    )
    _write(
        tmp_path,
        "spec/mcp-physical/v1/error.schema.json",
        '{"title": "错误模型"}\n',
    )

    rep = check_i18n.run_i18n_audit(tmp_path)
    assert not rep.passed
    rule_ids = {v.rule_id for v in rep.violations}
    assert "CONSOLE-UI-KEYS" in rule_ids
    assert "SPEC-EN-CJK" in rule_ids
    details = "\n".join(v.detail for v in rep.violations)
    assert "voice.nonexistentKey" in details
    assert "voice.anotherMissingKey" in details


