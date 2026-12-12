#!/usr/bin/env python3
"""BotBod 全栈跨端多语言完整性与缺译 CI 自动门控脚本（纯标准库实现）。

审计范围（按仓库实际存在情况自动启用，单测可通过 --root 隔离）：
1. Web 前端词典：web/i18n.js、web/console-i18n.js、web/avatars-i18n.js（若存在）
2. Hub 中枢词典：hub/src/botbod_hub/locales/*.json（若存在）
3. ESP32 原生固件词典：firmware/botbod-esp32/main/botbod_i18n.{h,c}（若存在）
4. 开源双语文档互链：README.md <-> README.zh-CN.md 与 docs/guides/en/ 站内链接
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote

# 受控白名单：因语言语法或底层第三方弹窗语言特性而有意置空的极少数词条
INTENTIONALLY_EMPTY_WEB_KEYS: frozenset[tuple[str, str, str]] = frozenset(
    {
        ("web/i18n.js", "zh-CN", "footer.built.after"),
        ("web/i18n.js", "ja", "footer.built.after"),
        ("web/i18n.js", "en", "install.dialogLanguage"),
    }
)

WEB_I18N_FILES: tuple[str, ...] = (
    "web/i18n.js",
    "web/console-i18n.js",
    "web/avatars-i18n.js",
)

CORE_BILINGUAL_GUIDES: tuple[str, ...] = (
    "openai-dots-setup.md",
    "board-flashing.md",
    "voice-and-grok-bot-setup.md",
    "adapter-development.md",
)

# 中文汉字区间（CJK 扩展 A、基本汉字、兼容汉字）
_CJK_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")

# JS / Hub 命名占位符 {name} / {name:spec} / {name!r:spec}（排除转义双花括号 {{name}}）
_BRACE_PLACEHOLDER_RE = re.compile(
    r"(?<!\{)\{([A-Za-z_][A-Za-z0-9_]*)(![rsa])?(:[^{}]*)?\}(?!\})"
)

# 兼容捕获非双百分号的旧式 printf 风格占位符（如 %s / %d / %.1f）
_PERCENT_FORMAT_RE = re.compile(
    r"%%|%([-+ #0]*)(\*|\d+)?(\.(?:\*|\d+))?(hh|h|ll|l|j|z|t|L)?([diuoxXfFeEgGaAcspn])"
)

# C printf 格式化占位符（跳过字面 %%）
_C_PRINTF_TOKEN_RE = _PERCENT_FORMAT_RE

# Markdown 围栏代码块、行内代码、链接与英文文档中允许的中文语言切换链接
_MD_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_MD_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)]+)\)")
_MD_LANG_SWITCH_CJK_LINK_RE = re.compile(
    r"\[[^\]]*[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff][^\]]*\]"
    r"\([^)]*(?:README\.zh-CN\.md|\.\./[^)]+\.md)\)"
)

# console-ui 中允许保留的语言选择器原生自称字面量
_CONSOLE_UI_ALLOWED_NATIVE_LABELS: frozenset[str] = frozenset({"中文", "简体中文", "日本語"})
_TS_QUOTED_LITERAL_RE = re.compile(r"""(?:"((?:\\.|[^"\\])*)"|'((?:\\.|[^'\\])*)')""")
_CONSOLE_UI_TR_CALL_RE = re.compile(r"""(?:\bt|\bi18n\.tr)\(\s*([^,\)]+)""")
_CONSOLE_UI_KEY_PROP_RE = re.compile(
    r"""(?:Key|key)\s*:\s*["']([A-Za-z][A-Za-z0-9_]*\.[A-Za-z0-9_.-]+)["']"""
)
_CONSOLE_UI_KEY_LIT_RE = re.compile(r"""["']([A-Za-z][A-Za-z0-9_]*\.[A-Za-z0-9_.-]+)["']""")


@dataclass(frozen=True)
class I18nViolation:
    """单条多语言违规记录。"""

    rule_id: str
    path: str
    detail: str


@dataclass(frozen=True)
class I18nReport:
    """全栈多语言审计聚合报告。"""

    root: str
    checked_targets: list[str]
    passed: bool
    violations: list[I18nViolation]


def _contains_cjk(text: str) -> bool:
    return _CJK_CHAR_RE.search(text) is not None


def _is_english_locale(locale: str) -> bool:
    norm = locale.strip().lower().replace("_", "-")
    return (
        norm in ("en", "botbod-lang-en")
        or norm.startswith("en-")
        or norm.endswith("-lang-en")
    )


def _extract_brace_placeholders(text: str) -> set[str]:
    """提取命名占位符及其格式/转换说明符（如 {count}、{val:.1f}、{name!r}）以及 % 格式说明符。"""
    tokens: set[str] = set()
    for match in _BRACE_PLACEHOLDER_RE.finditer(text):
        name = match.group(1)
        conv = match.group(2) or ""
        spec = match.group(3) or ""
        tokens.add(f"{name}{conv}{spec}")
    for match in _PERCENT_FORMAT_RE.finditer(text):
        if match.group(0) == "%%":
            continue
        tokens.add(match.group(0))
    return tokens


def _extract_c_printf_signature(text: str) -> list[tuple[str, str, str, str, str]]:
    """提取 C printf 格式符完整有序签名：(标志, 宽度, 精度, 长度修饰符, 转换说明符)。"""
    signature: list[tuple[str, str, str, str, str]] = []
    for match in _C_PRINTF_TOKEN_RE.finditer(text):
        if match.group(0) == "%%":
            continue
        flags = match.group(1) or ""
        width = match.group(2) or ""
        prec = match.group(3) or ""
        length = match.group(4) or ""
        spec = match.group(5)
        signature.append((flags, width, prec, length, spec))
    return signature


def _format_c_signature(sig: list[tuple[str, str, str, str, str]]) -> str:
    parts = [f"%{flags}{width}{prec}{length}{spec}" for flags, width, prec, length, spec in sig]
    return "[" + ", ".join(parts) + "]"


# ---------------------------------------------------------------------------
# 通用词法辅助：处理注释、花括号匹配与字符串字面量解码（JS 与 C 共用）
# ---------------------------------------------------------------------------


def _decode_quoted_string(raw: str, quote: str) -> str:
    """解码双引号或单引号内的常见转义序列，返回真实字符串内容。"""
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch != "\\" or i + 1 >= n:
            out.append(ch)
            i += 1
            continue
        nxt = raw[i + 1]
        simple_map = {
            "n": "\n",
            "r": "\r",
            "t": "\t",
            "\\": "\\",
            '"': '"',
            "'": "'",
            "0": "\x00",
            "b": "\b",
            "f": "\f",
            "v": "\v",
        }
        if nxt in simple_map:
            out.append(simple_map[nxt])
            i += 2
        elif nxt == "u" and i + 5 < n:
            hex_part = raw[i + 2 : i + 6]
            if re.fullmatch(r"[0-9a-fA-F]{4}", hex_part):
                out.append(chr(int(hex_part, 16)))
                i += 6
            else:
                out.append(nxt)
                i += 2
        elif nxt == "x" and i + 3 < n:
            hex_part = raw[i + 2 : i + 4]
            if re.fullmatch(r"[0-9a-fA-F]{2}", hex_part):
                out.append(chr(int(hex_part, 16)))
                i += 4
            else:
                out.append(nxt)
                i += 2
        elif nxt == "\n":
            # C/JS 行尾反斜杠续行
            i += 2
        elif nxt == quote:
            out.append(quote)
            i += 2
        else:
            out.append(nxt)
            i += 2
    return "".join(out)


def _skip_ws_and_comments(text: str, pos: int) -> int:
    n = len(text)
    while pos < n:
        ch = text[pos]
        if ch in " \t\r\n":
            pos += 1
        elif ch == "/" and pos + 1 < n and text[pos + 1] == "/":
            nl = text.find("\n", pos + 2)
            pos = n if nl == -1 else nl + 1
        elif ch == "/" and pos + 1 < n and text[pos + 1] == "*":
            end = text.find("*/", pos + 2)
            pos = n if end == -1 else end + 2
        else:
            break
    return pos


def _read_quoted_literal(text: str, pos: int) -> tuple[str, int]:
    """从 pos 处读取引号字符串（支持转义），返回 (解码后字符串, 结束索引)。"""
    quote = text[pos]
    i = pos + 1
    n = len(text)
    buf_start = i
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == quote:
            decoded = _decode_quoted_string(text[buf_start:i], quote)
            return decoded, i + 1
        i += 1
    raise ValueError(f"字符串字面量未闭合（起始偏移 {pos}）")


def _find_matching_brace(text: str, open_pos: int) -> int:
    """给定 '{' 索引，跳过注释与字符串返回匹配的 '}' 索引。"""
    if open_pos < 0 or open_pos >= len(text) or text[open_pos] != "{":
        raise ValueError("起始位置不是 '{'")
    depth = 0
    i = open_pos
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            nl = text.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        if ch in ('"', "'"):
            _, i = _read_quoted_literal(text, i)
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError(f"花括号未闭合（起始偏移 {open_pos}）")


# ---------------------------------------------------------------------------
# 1. Web 前端 JS 词典解析与校验
# ---------------------------------------------------------------------------

_JS_STRINGS_DECL_RE = re.compile(
    r"\b(?:export\s+)?const\s+(?:STRINGS|[A-Z0-9_]*STRINGS|MESSAGES|TRANSLATIONS)\s*="
    r"\s*(?:Object\.freeze\s*\(\s*)?\{"
)
_JS_IDENT_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$-]*")


def _parse_js_flat_object(
    body: str,
) -> tuple[dict[str, str], list[str]]:
    """解析单语种 JS 扁平对象体，返回 ({key: value}, 重复键列表)。"""
    entries: dict[str, str] = {}
    duplicates: list[str] = []
    pos = 0
    n = len(body)
    while pos < n:
        pos = _skip_ws_and_comments(body, pos)
        if pos >= n:
            break
        if body[pos] == ",":
            pos += 1
            continue
        if body[pos] in ('"', "'"):
            key, pos = _read_quoted_literal(body, pos)
        else:
            m = _JS_IDENT_RE.match(body, pos)
            if not m:
                raise ValueError(f"无法解析键名（附近文本: {body[pos : pos + 24]!r}）")
            key = m.group(0)
            pos = m.end()

        pos = _skip_ws_and_comments(body, pos)
        if pos >= n or body[pos] != ":":
            raise ValueError(f"键 {key!r} 后缺少冒号")
        pos = _skip_ws_and_comments(body, pos + 1)

        if pos >= n or body[pos] not in ('"', "'"):
            raise ValueError(f"键 {key!r} 的值不是字符串字面量")
        val_parts: list[str] = []
        part, pos = _read_quoted_literal(body, pos)
        val_parts.append(part)
        while True:
            nxt = _skip_ws_and_comments(body, pos)
            if nxt < n and body[nxt] == "+":
                nxt2 = _skip_ws_and_comments(body, nxt + 1)
                if nxt2 < n and body[nxt2] in ('"', "'"):
                    part, pos = _read_quoted_literal(body, nxt2)
                    val_parts.append(part)
                    continue
            break
        value = "".join(val_parts)
        if key in entries:
            duplicates.append(key)
        entries[key] = value

        pos = _skip_ws_and_comments(body, pos)
        if pos < n and body[pos] == ",":
            pos += 1
    return entries, duplicates


def parse_web_i18n_js(text: str) -> tuple[dict[str, dict[str, str]], dict[str, list[str]]]:
    """解析 web/*i18n.js 中的 STRINGS 多语言词典。"""
    decl = _JS_STRINGS_DECL_RE.search(text)
    if not decl:
        raise ValueError("未找到 STRINGS 词典对象定义")
    outer_open = decl.end() - 1
    outer_close = _find_matching_brace(text, outer_open)
    outer_body = text[outer_open + 1 : outer_close]

    locales: dict[str, dict[str, str]] = {}
    duplicates_by_locale: dict[str, list[str]] = {}
    pos = 0
    n = len(outer_body)
    while pos < n:
        pos = _skip_ws_and_comments(outer_body, pos)
        if pos >= n:
            break
        if outer_body[pos] == ",":
            pos += 1
            continue
        if outer_body[pos] in ('"', "'"):
            lang, pos = _read_quoted_literal(outer_body, pos)
        else:
            m = _JS_IDENT_RE.match(outer_body, pos)
            if not m:
                raise ValueError(
                    f"无法解析语言区块名（附近文本: {outer_body[pos : pos + 24]!r}）"
                )
            lang = m.group(0)
            pos = m.end()

        pos = _skip_ws_and_comments(outer_body, pos)
        if pos >= n or outer_body[pos] != ":":
            raise ValueError(f"语言区块 {lang!r} 后缺少冒号")
        pos = _skip_ws_and_comments(outer_body, pos + 1)

        if outer_body.startswith("Object.freeze", pos):
            pos += len("Object.freeze")
            pos = _skip_ws_and_comments(outer_body, pos)
            if pos >= n or outer_body[pos] != "(":
                raise ValueError(f"语言区块 {lang!r} 的 Object.freeze 缺少 '('")
            pos = _skip_ws_and_comments(outer_body, pos + 1)
            if pos >= n or outer_body[pos] != "{":
                raise ValueError(f"语言区块 {lang!r} 缺少对象起始 '{{'")
            inner_close = _find_matching_brace(outer_body, pos)
            inner_body = outer_body[pos + 1 : inner_close]
            pos = _skip_ws_and_comments(outer_body, inner_close + 1)
            if pos >= n or outer_body[pos] != ")":
                raise ValueError(f"语言区块 {lang!r} 的 Object.freeze 缺少 ')'")
            pos += 1
        elif pos < n and outer_body[pos] == "{":
            inner_close = _find_matching_brace(outer_body, pos)
            inner_body = outer_body[pos + 1 : inner_close]
            pos = inner_close + 1
        else:
            raise ValueError(f"语言区块 {lang!r} 不是有效的对象字面量")

        entries, dups = _parse_js_flat_object(inner_body)
        locales[lang] = entries
        if dups:
            duplicates_by_locale[lang] = dups

        pos = _skip_ws_and_comments(outer_body, pos)
        if pos < n and outer_body[pos] == ",":
            pos += 1

    if not locales:
        raise ValueError("STRINGS 对象未解析出任何语言区块")
    return locales, duplicates_by_locale


def _check_web_i18n(root: Path) -> tuple[list[str], list[I18nViolation]]:
    checked: list[str] = []
    violations: list[I18nViolation] = []

    # 故障闭锁：页面入口存在但对应词典文件缺失时，严禁静默跳过
    page_dict_pairs = (
        ("web/index.html", "web/i18n.js"),
        ("web/console.html", "web/console-i18n.js"),
        ("web/avatars.html", "web/avatars-i18n.js"),
    )
    for page_rel, dict_rel in page_dict_pairs:
        if (root / page_rel).is_file() and not (root / dict_rel).is_file():
            violations.append(
                I18nViolation(
                    "AUDIT-MISSING",
                    dict_rel,
                    f"检测到入口页面 {page_rel} 但缺少对应词典文件 {dict_rel}",
                )
            )

    for rel_str in WEB_I18N_FILES:
        file_path = root / rel_str
        if not file_path.is_file():
            continue
        checked.append(rel_str)
        try:
            text = file_path.read_text(encoding="utf-8")
            locales, dups_by_lang = parse_web_i18n_js(text)
        except Exception as exc:  # noqa: BLE001
            violations.append(
                I18nViolation("WEB-PARSE", rel_str, f"解析 JS 词典失败: {exc}")
            )
            continue

        for lang, dups in dups_by_lang.items():
            violations.append(
                I18nViolation(
                    "WEB-DUP-KEY",
                    rel_str,
                    f"语言 {lang} 存在重复键: {', '.join(sorted(set(dups)))}",
                )
            )

        base_lang = "en" if "en" in locales else next(iter(locales))
        base_keys = set(locales[base_lang].keys())

        for lang, entries in locales.items():
            cur_keys = set(entries.keys())
            missing = sorted(base_keys - cur_keys)
            extra = sorted(cur_keys - base_keys)
            if missing:
                violations.append(
                    I18nViolation(
                        "WEB-KEYS",
                        rel_str,
                        f"语言 {lang} 缺少 {len(missing)} 个键（相对 {base_lang}）: "
                        + ", ".join(missing[:10])
                        + (" ..." if len(missing) > 10 else ""),
                    )
                )
            if extra:
                violations.append(
                    I18nViolation(
                        "WEB-KEYS",
                        rel_str,
                        f"语言 {lang} 多出 {len(extra)} 个键（相对 {base_lang}）: "
                        + ", ".join(extra[:10])
                        + (" ..." if len(extra) > 10 else ""),
                    )
                )

            for key, val in entries.items():
                if not val.strip():
                    if (rel_str, lang, key) not in INTENTIONALLY_EMPTY_WEB_KEYS:
                        violations.append(
                            I18nViolation(
                                "WEB-EMPTY",
                                rel_str,
                                f"语言 {lang} 的键 {key!r} 值为空串",
                            )
                        )
                if _is_english_locale(lang) and _contains_cjk(val):
                    violations.append(
                        I18nViolation(
                            "WEB-EN-CJK",
                            rel_str,
                            f"英文语言 {lang} 的键 {key!r} 混入中文字符: {val!r}",
                        )
                    )

        # 跨语言占位符集合核对（仅针对所有语言共同拥有的键）
        common_keys = set.intersection(*(set(v.keys()) for v in locales.values()))
        for key in sorted(common_keys):
            base_ph = _extract_brace_placeholders(locales[base_lang][key])
            for lang, entries in locales.items():
                if lang == base_lang:
                    continue
                cur_ph = _extract_brace_placeholders(entries[key])
                if cur_ph != base_ph:
                    violations.append(
                        I18nViolation(
                            "WEB-PLACEHOLDER",
                            rel_str,
                            f"键 {key!r} 在 {lang} 中的占位符 {sorted(cur_ph)} "
                            f"与基准 {base_lang} {sorted(base_ph)} 不一致",
                        )
                    )

    return checked, violations


# ---------------------------------------------------------------------------
# 2. Hub 后端 JSON 语言包校验
# ---------------------------------------------------------------------------


def _flatten_json_locale(
    data: dict[str, Any], prefix: str = ""
) -> tuple[dict[str, str | list[str]], list[str]]:
    """支持扁平、嵌套及字符串列表 JSON 词典，收集非法值类型错误。"""
    flat: dict[str, str | list[str]] = {}
    type_errors: list[str] = []
    for k, v in data.items():
        full_key = f"{prefix}.{k}" if prefix else str(k)
        if isinstance(v, dict):
            sub_flat, sub_errs = _flatten_json_locale(v, full_key)
            flat.update(sub_flat)
            type_errors.extend(sub_errs)
        elif isinstance(v, str):
            flat[full_key] = v
        elif isinstance(v, list):
            if all(isinstance(item, str) for item in v):
                flat[full_key] = v
            else:
                bad_types = sorted({type(item).__name__ for item in v if not isinstance(item, str)})
                type_errors.append(
                    f"{full_key} (字符串列表包含非法元素类型: {', '.join(bad_types)})"
                )
        else:
            type_errors.append(f"{full_key} (期望 str 或 list[str]，实际 {type(v).__name__})")
    return flat, type_errors


def _load_json_detect_dups(raw_text: str) -> tuple[Any, list[str]]:
    """解析 JSON 同时捕获同一对象层级的重复键名。"""
    duplicates: list[str] = []

    def _pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for k, v in pairs:
            if k in obj:
                duplicates.append(k)
            obj[k] = v
        return obj

    parsed = json.loads(raw_text, object_pairs_hook=_pairs_hook)
    return parsed, duplicates


def _hub_value_placeholders(val: str | list[str]) -> set[str]:
    if isinstance(val, str):
        return _extract_brace_placeholders(val)
    merged: set[str] = set()
    for item in val:
        merged.update(_extract_brace_placeholders(item))
    return merged


def _check_hub_locales(root: Path) -> tuple[list[str], list[I18nViolation]]:
    checked: list[str] = []
    violations: list[I18nViolation] = []
    hub_pkg_dir = root / "hub" / "src" / "botbod_hub"
    locales_dir = hub_pkg_dir / "locales"
    if not locales_dir.is_dir():
        if hub_pkg_dir.is_dir():
            violations.append(
                I18nViolation(
                    "AUDIT-MISSING",
                    "hub/src/botbod_hub/locales",
                    "检测到中枢源码目录 hub/src/botbod_hub 但缺少 locales/ 语言包目录",
                )
            )
        return checked, violations

    json_files = sorted(locales_dir.glob("*.json"))
    if not json_files:
        violations.append(
            I18nViolation(
                "AUDIT-MISSING",
                "hub/src/botbod_hub/locales",
                "中枢语言包目录存在但未包含任何 *.json 语言文件",
            )
        )
        return checked, violations

    parsed: dict[str, dict[str, str | list[str]]] = {}
    rel_map: dict[str, str] = {}
    for jf in json_files:
        rel_str = jf.relative_to(root).as_posix()
        checked.append(rel_str)
        locale_name = jf.stem
        rel_map[locale_name] = rel_str
        try:
            raw, dup_keys = _load_json_detect_dups(jf.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            violations.append(
                I18nViolation("HUB-PARSE", rel_str, f"JSON 解析失败: {exc}")
            )
            continue
        if dup_keys:
            violations.append(
                I18nViolation(
                    "HUB-DUP-KEY",
                    rel_str,
                    f"存在重复 JSON 键: {', '.join(sorted(set(dup_keys)))}",
                )
            )
        if not isinstance(raw, dict):
            violations.append(
                I18nViolation("HUB-PARSE", rel_str, "语言包顶层必须为 JSON 对象")
            )
            continue
        flat, type_errs = _flatten_json_locale(raw)
        for err in type_errs:
            violations.append(
                I18nViolation("HUB-TYPE", rel_str, f"词条类型非法: {err}")
            )
        parsed[locale_name] = flat

    if "en" not in parsed:
        violations.append(
            I18nViolation(
                "HUB-BASE",
                "hub/src/botbod_hub/locales/en.json",
                "缺少基准英文语言包 en.json",
            )
        )
        return checked, violations

    base_entries = parsed["en"]
    base_keys = set(base_entries.keys())

    for locale_name, entries in parsed.items():
        rel_str = rel_map[locale_name]
        cur_keys = set(entries.keys())
        missing = sorted(base_keys - cur_keys)
        extra = sorted(cur_keys - base_keys)
        if missing:
            violations.append(
                I18nViolation(
                    "HUB-KEYS",
                    rel_str,
                    f"相对 en.json 缺少 {len(missing)} 个键: "
                    + ", ".join(missing[:10])
                    + (" ..." if len(missing) > 10 else ""),
                )
            )
        if extra:
            violations.append(
                I18nViolation(
                    "HUB-KEYS",
                    rel_str,
                    f"相对 en.json 多出 {len(extra)} 个键: "
                    + ", ".join(extra[:10])
                    + (" ..." if len(extra) > 10 else ""),
                )
            )

        is_en = _is_english_locale(locale_name)
        for key, val in entries.items():
            if isinstance(val, str):
                if not val.strip():
                    violations.append(
                        I18nViolation("HUB-EMPTY", rel_str, f"键 {key!r} 值为空串")
                    )
                if is_en and _contains_cjk(val):
                    violations.append(
                        I18nViolation(
                            "HUB-EN-CJK",
                            rel_str,
                            f"英文语言包键 {key!r} 混入中文字符: {val!r}",
                        )
                    )
            else:
                if not val:
                    violations.append(
                        I18nViolation("HUB-EMPTY", rel_str, f"键 {key!r} 字符串列表为空")
                    )
                for idx, item in enumerate(val):
                    if not item.strip():
                        violations.append(
                            I18nViolation(
                                "HUB-EMPTY",
                                rel_str,
                                f"键 {key!r}[{idx}] 值为空串",
                            )
                        )
                    if is_en and _contains_cjk(item):
                        violations.append(
                            I18nViolation(
                                "HUB-EN-CJK",
                                rel_str,
                                f"英文语言包键 {key!r}[{idx}] 混入中文字符: {item!r}",
                            )
                        )

        if locale_name != "en":
            for key in sorted(base_keys & cur_keys):
                base_val = base_entries[key]
                cur_val = entries[key]
                if type(base_val) is not type(cur_val):
                    violations.append(
                        I18nViolation(
                            "HUB-TYPE",
                            rel_str,
                            f"键 {key!r} 类型 {type(cur_val).__name__} "
                            f"与 en.json 类型 {type(base_val).__name__} 不一致",
                        )
                    )
                    continue
                if isinstance(base_val, list) and isinstance(cur_val, list):
                    if len(cur_val) != len(base_val):
                        violations.append(
                            I18nViolation(
                                "HUB-LIST-LEN",
                                rel_str,
                                f"键 {key!r} 列表长度 ({len(cur_val)}) "
                                f"与 en.json ({len(base_val)}) 不一致",
                            )
                        )
                    for idx, (b_item, c_item) in enumerate(zip(base_val, cur_val, strict=False)):
                        b_ph = _extract_brace_placeholders(b_item)
                        c_ph = _extract_brace_placeholders(c_item)
                        if c_ph != b_ph:
                            violations.append(
                                I18nViolation(
                                    "HUB-PLACEHOLDER",
                                    rel_str,
                                    f"键 {key!r}[{idx}] 占位符 {sorted(c_ph)} "
                                    f"与 en.json {sorted(b_ph)} 不一致",
                                )
                            )
                    continue
                base_ph = _hub_value_placeholders(base_val)
                cur_ph = _hub_value_placeholders(cur_val)
                if cur_ph != base_ph:
                    violations.append(
                        I18nViolation(
                            "HUB-PLACEHOLDER",
                            rel_str,
                            f"键 {key!r} 占位符 {sorted(cur_ph)} "
                            f"与 en.json {sorted(base_ph)} 不一致",
                        )
                    )

    return checked, violations


# ---------------------------------------------------------------------------
# 3. ESP32 原生固件 C 词典解析与校验
# ---------------------------------------------------------------------------

_C_TYPEDEF_ENUM_RE = re.compile(
    r"typedef\s+enum\s*(?:\w+\s*)?\{([^}]*)\}\s*(\w+)\s*;", re.DOTALL
)
_C_ENUM_ITEM_RE = re.compile(r"\b([A-Z][A-Z0-9_]*)\b")
_C_I18N_TABLE_RE = re.compile(
    r"\bk_i18n_table\s*\[[^\]]*\]\s*\[[^\]]*\]\s*=\s*\{"
)
_C_LANG_META_RE = re.compile(r"\bk_lang_meta\s*\[[^\]]*\]\s*=\s*\{")


def _strip_c_comments(text: str) -> str:
    """移除 C 风格注释同时保留字符串字面量内的字符。"""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in ('"', "'"):
            start = i
            i += 1
            while i < n:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == ch:
                    i += 1
                    break
                i += 1
            out.append(text[start:i])
        elif ch == "/" and i + 1 < n and text[i + 1] == "/":
            nl = text.find("\n", i + 2)
            i = n if nl == -1 else nl
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            i = n if end == -1 else end + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _parse_c_enums(header_text: str) -> tuple[list[str], list[str]]:
    """从 botbod_i18n.h 提取语言枚举列表与 BB_STR_* 键列表。"""
    clean = _strip_c_comments(header_text)
    langs: list[str] = []
    str_keys: list[str] = []

    for body, typedef_name in _C_TYPEDEF_ENUM_RE.findall(clean):
        items: list[str] = []
        for raw_entry in body.split(","):
            entry = raw_entry.strip()
            if not entry:
                continue
            head = entry.split("=", 1)[0].strip()
            m = _C_ENUM_ITEM_RE.fullmatch(head)
            if m:
                items.append(m.group(1))
        if typedef_name == "botbod_lang_t" or any(x.startswith("BOTBOD_LANG_") for x in items):
            langs = [x for x in items if not x.endswith("_COUNT")]
        if typedef_name == "bb_str_id_t" or any(x.startswith("BB_STR_") for x in items):
            str_keys = [x for x in items if x.startswith("BB_STR_") and x != "BB_STR_COUNT"]

    # 兜底：若头文件中枚举未用 typedef enum 包裹，也直接提取全部 BB_STR_* 项
    if not str_keys:
        seen: set[str] = set()
        for m in re.finditer(r"\b(BB_STR_[A-Z0-9_]+)\b", clean):
            sym = m.group(1)
            if sym != "BB_STR_COUNT" and sym not in seen:
                seen.add(sym)
                str_keys.append(sym)
    return langs, str_keys


def _read_c_string_concat(text: str, pos: int) -> tuple[str | None, int]:
    """读取一个或多个相邻 C 字符串字面量，或识别 NULL。"""
    pos = _skip_ws_and_comments(text, pos)
    if text.startswith("NULL", pos) and (
        pos + 4 >= len(text) or not (text[pos + 4].isalnum() or text[pos + 4] == "_")
    ):
        return None, pos + 4
    if pos >= len(text) or text[pos] != '"':
        raise ValueError(f"期望 C 字符串字面量或 NULL（附近文本: {text[pos : pos + 24]!r}）")
    parts: list[str] = []
    while pos < len(text) and text[pos] == '"':
        part, pos = _read_quoted_literal(text, pos)
        parts.append(part)
        pos = _skip_ws_and_comments(text, pos)
    return "".join(parts), pos


def _parse_c_designated_str_block(
    body: str,
) -> tuple[dict[str, str | None], list[str]]:
    """解析 `{ [BB_STR_XXX] = "...", ... }` 初始化块。"""
    entries: dict[str, str | None] = {}
    duplicates: list[str] = []
    pos = 0
    n = len(body)
    while pos < n:
        pos = _skip_ws_and_comments(body, pos)
        if pos >= n:
            break
        if body[pos] == ",":
            pos += 1
            continue
        if body[pos] != "[":
            raise ValueError(f"期望指定初始化 '['（附近文本: {body[pos : pos + 24]!r}）")
        rb = body.find("]", pos + 1)
        if rb == -1:
            raise ValueError("指定初始化缺少 ']'")
        key = body[pos + 1 : rb].strip()
        pos = _skip_ws_and_comments(body, rb + 1)
        if pos >= n or body[pos] != "=":
            raise ValueError(f"键 {key} 后缺少 '='")
        val, pos = _read_c_string_concat(body, pos + 1)
        if key in entries:
            duplicates.append(key)
        entries[key] = val
        pos = _skip_ws_and_comments(body, pos)
        if pos < n and body[pos] == ",":
            pos += 1
    return entries, duplicates


def _parse_c_lang_meta(c_text: str) -> dict[str, tuple[str, str]]:
    """解析 k_lang_meta 获取每个语言枚举对应的 (short_code, bcp47_code)。"""
    m = _C_LANG_META_RE.search(c_text)
    if not m:
        return {}
    open_pos = m.end() - 1
    close_pos = _find_matching_brace(c_text, open_pos)
    body = c_text[open_pos + 1 : close_pos]
    meta: dict[str, tuple[str, str]] = {}
    pos = 0
    n = len(body)
    while pos < n:
        pos = _skip_ws_and_comments(body, pos)
        if pos >= n:
            break
        if body[pos] == ",":
            pos += 1
            continue
        if body[pos] != "[":
            break
        rb = body.find("]", pos + 1)
        if rb == -1:
            break
        lang_sym = body[pos + 1 : rb].strip()
        pos = _skip_ws_and_comments(body, rb + 1)
        if pos >= n or body[pos] != "=":
            break
        pos = _skip_ws_and_comments(body, pos + 1)
        if pos >= n or body[pos] != "{":
            break
        sub_close = _find_matching_brace(body, pos)
        sub_body = body[pos + 1 : sub_close]
        strs: list[str] = []
        sp = 0
        while sp < len(sub_body):
            sp = _skip_ws_and_comments(sub_body, sp)
            if sp < len(sub_body) and sub_body[sp] == '"':
                lit, sp = _read_quoted_literal(sub_body, sp)
                strs.append(lit)
            else:
                sp += 1
        if len(strs) >= 2:
            meta[lang_sym] = (strs[0], strs[1])
        pos = sub_close + 1
    return meta


def parse_firmware_i18n_c(
    c_text: str,
) -> tuple[dict[str, dict[str, str | None]], dict[str, list[str]], dict[str, tuple[str, str]]]:
    """解析 botbod_i18n.c 中的 k_i18n_table 二维表及语言元数据。"""
    meta = _parse_c_lang_meta(c_text)
    m = _C_I18N_TABLE_RE.search(c_text)
    if not m:
        raise ValueError("未找到 k_i18n_table 词典初始化表")
    outer_open = m.end() - 1
    outer_close = _find_matching_brace(c_text, outer_open)
    outer_body = c_text[outer_open + 1 : outer_close]

    tables: dict[str, dict[str, str | None]] = {}
    dups_by_lang: dict[str, list[str]] = {}
    pos = 0
    n = len(outer_body)
    while pos < n:
        pos = _skip_ws_and_comments(outer_body, pos)
        if pos >= n:
            break
        if outer_body[pos] == ",":
            pos += 1
            continue
        if outer_body[pos] != "[":
            raise ValueError(
                f"k_i18n_table 顶层期望语言索引 '['（附近文本: {outer_body[pos : pos + 24]!r}）"
            )
        rb = outer_body.find("]", pos + 1)
        if rb == -1:
            raise ValueError("k_i18n_table 语言索引缺少 ']'")
        lang_sym = outer_body[pos + 1 : rb].strip()
        pos = _skip_ws_and_comments(outer_body, rb + 1)
        if pos >= n or outer_body[pos] != "=":
            raise ValueError(f"语言表 {lang_sym} 后缺少 '='")
        pos = _skip_ws_and_comments(outer_body, pos + 1)
        if pos >= n or outer_body[pos] != "{":
            raise ValueError(f"语言表 {lang_sym} 缺少 '{{'")
        sub_close = _find_matching_brace(outer_body, pos)
        sub_body = outer_body[pos + 1 : sub_close]
        entries, dups = _parse_c_designated_str_block(sub_body)
        tables[lang_sym] = entries
        if dups:
            dups_by_lang[lang_sym] = dups
        pos = sub_close + 1
        pos = _skip_ws_and_comments(outer_body, pos)
        if pos < n and outer_body[pos] == ",":
            pos += 1

    if not tables:
        raise ValueError("k_i18n_table 未解析出任何语言子表")
    return tables, dups_by_lang, meta


def _check_firmware_i18n(root: Path) -> tuple[list[str], list[I18nViolation]]:
    checked: list[str] = []
    violations: list[I18nViolation] = []
    h_rel = "firmware/botbod-esp32/main/botbod_i18n.h"
    c_rel = "firmware/botbod-esp32/main/botbod_i18n.c"
    h_path = root / h_rel
    c_path = root / c_rel

    if not h_path.is_file() and not c_path.is_file():
        fw_main_dir = root / "firmware" / "botbod-esp32" / "main"
        if fw_main_dir.is_dir():
            violations.append(
                I18nViolation(
                    "AUDIT-MISSING",
                    h_rel,
                    "检测到固件主目录 firmware/botbod-esp32/main 但缺少 botbod_i18n.{h,c}",
                )
            )
        return checked, violations

    if not h_path.is_file() or not c_path.is_file():
        missing_rel = h_rel if not h_path.is_file() else c_rel
        violations.append(
            I18nViolation("FW-PAIR", missing_rel, "固件多语言头文件与源文件必须成对存在")
        )
        return checked, violations

    checked.extend([h_rel, c_rel])
    try:
        lang_enums, str_enums = _parse_c_enums(h_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        violations.append(I18nViolation("FW-PARSE", h_rel, f"解析固件头文件失败: {exc}"))
        return checked, violations

    if not str_enums:
        violations.append(
            I18nViolation("FW-PARSE", h_rel, "未在 botbod_i18n.h 中找到任何 BB_STR_* 枚举项")
        )
        return checked, violations

    try:
        tables, dups_by_lang, lang_meta = parse_firmware_i18n_c(c_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        violations.append(I18nViolation("FW-PARSE", c_rel, f"解析固件词典表失败: {exc}"))
        return checked, violations

    for lang_sym, dups in dups_by_lang.items():
        violations.append(
            I18nViolation(
                "FW-DUP-KEY",
                c_rel,
                f"语言表 {lang_sym} 存在重复键: {', '.join(sorted(set(dups)))}",
            )
        )

    expected_langs = lang_enums if lang_enums else list(tables.keys())
    for lang_sym in expected_langs:
        if lang_sym not in tables:
            violations.append(
                I18nViolation(
                    "FW-LANGS",
                    c_rel,
                    f"语言枚举 {lang_sym} 在 k_i18n_table 中缺少初始化表",
                )
            )
        if lang_meta and lang_sym not in lang_meta:
            violations.append(
                I18nViolation(
                    "FW-LANGS",
                    c_rel,
                    f"语言枚举 {lang_sym} 在 k_lang_meta 中缺少元数据条目",
                )
            )

    enum_set = set(str_enums)

    def _is_fw_english(lang_sym: str) -> bool:
        if _is_english_locale(lang_sym):
            return True
        if lang_sym in lang_meta:
            short_code, bcp47 = lang_meta[lang_sym]
            return _is_english_locale(short_code) or _is_english_locale(bcp47)
        return False

    for lang_sym, entries in tables.items():
        cur_keys = set(entries.keys())
        missing = [k for k in str_enums if k not in cur_keys]
        extra = sorted(cur_keys - enum_set)
        if missing:
            violations.append(
                I18nViolation(
                    "FW-KEYS",
                    c_rel,
                    f"语言表 {lang_sym} 缺少 {len(missing)} 个枚举定义: "
                    + ", ".join(missing[:10])
                    + (" ..." if len(missing) > 10 else ""),
                )
            )
        if extra:
            violations.append(
                I18nViolation(
                    "FW-KEYS",
                    c_rel,
                    f"语言表 {lang_sym} 存在未在头文件声明的键: "
                    + ", ".join(extra[:10])
                    + (" ..." if len(extra) > 10 else ""),
                )
            )

        is_en = _is_fw_english(lang_sym)
        for key, val in entries.items():
            if val is None or not val.strip():
                violations.append(
                    I18nViolation(
                        "FW-EMPTY",
                        c_rel,
                        f"语言表 {lang_sym} 的键 {key} 为空串或 NULL",
                    )
                )
                continue
            if is_en and _contains_cjk(val):
                violations.append(
                    I18nViolation(
                        "FW-EN-CJK",
                        c_rel,
                        f"英文表 {lang_sym} 的键 {key} 混入中文字符: {val!r}",
                    )
                )

    # 跨语言校验 C printf 占位符数量、类型与顺序（优先以英文为基准）
    en_candidates = [sym for sym in tables if _is_fw_english(sym)]
    base_lang_sym = en_candidates[0] if en_candidates else next(iter(tables))
    base_table = tables[base_lang_sym]

    for key in str_enums:
        base_val = base_table.get(key)
        if not base_val:
            continue
        base_sig = _extract_c_printf_signature(base_val)
        for lang_sym, entries in tables.items():
            if lang_sym == base_lang_sym:
                continue
            val = entries.get(key)
            if not val:
                continue
            cur_sig = _extract_c_printf_signature(val)
            if cur_sig != base_sig:
                violations.append(
                    I18nViolation(
                        "FW-PLACEHOLDER",
                        c_rel,
                        f"键 {key} 在 {lang_sym} 中的格式占位符 {_format_c_signature(cur_sig)} "
                        f"与基准 {base_lang_sym} {_format_c_signature(base_sig)} 不一致",
                    )
                )

    return checked, violations


# ---------------------------------------------------------------------------
# 4. 双语文档互链与站内链接完整性检查
# ---------------------------------------------------------------------------


def _extract_markdown_links(text: str) -> list[str]:
    """提取 Markdown 正文中的链接目标（忽略围栏代码块和行内代码）。"""
    links: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in text.splitlines():
        fm = _MD_FENCE_RE.match(line)
        if fm:
            marker = fm.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                in_fence = False
            continue
        if in_fence:
            continue
        cleaned = _MD_INLINE_CODE_RE.sub("", line)
        for m in _MD_LINK_RE.finditer(cleaned):
            raw_target = m.group(1).strip()
            # 去掉可选标题部分，例如 `(path/to/file.md "title")`
            if raw_target.startswith("<") and ">" in raw_target:
                target = raw_target[1 : raw_target.index(">")].strip()
            else:
                target = raw_target.split()[0] if raw_target else ""
            if target:
                links.append(target)
    return links


def _is_external_or_anchor_link(target: str) -> bool:
    lower = target.lower()
    if target.startswith("#"):
        return True
    return any(
        lower.startswith(prefix)
        for prefix in ("http://", "https://", "mailto:", "tel:", "data:", "javascript:")
    )


def _resolve_doc_target(root: Path, doc_path: Path, target: str) -> Path | None:
    """将文档内相对链接解析为规范路径；如越出 root 边界则返回 None。"""
    clean_target = unquote(target.split("#", 1)[0].split("?", 1)[0]).strip()
    if not clean_target:
        return doc_path.resolve()
    candidate = (doc_path.parent / clean_target).resolve()
    resolved_root = root.resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError:
        return None
    return candidate


def _check_docs_links(root: Path) -> tuple[list[str], list[I18nViolation]]:
    checked: list[str] = []
    violations: list[I18nViolation] = []

    readme_en = root / "README.md"
    readme_zh = root / "README.zh-CN.md"
    en_guides_dir = root / "docs" / "guides" / "en"
    zh_guides_dir = root / "docs" / "guides"

    docs_to_verify: list[Path] = []

    if readme_en.is_file() or readme_zh.is_file():
        if not readme_en.is_file():
            violations.append(
                I18nViolation(
                    "DOCS-CROSSLINK", "README.md", "存在 README.zh-CN.md 但缺少英文 README.md"
                )
            )
        if not readme_zh.is_file():
            violations.append(
                I18nViolation(
                    "DOCS-CROSSLINK",
                    "README.zh-CN.md",
                    "存在 README.md 但缺少简体中文 README.zh-CN.md",
                )
            )
        if readme_en.is_file() and readme_zh.is_file():
            docs_to_verify.extend([readme_en, readme_zh])
            en_targets = {
                t.split("#", 1)[0].lstrip("./")
                for t in _extract_markdown_links(readme_en.read_text(encoding="utf-8"))
            }
            zh_targets = {
                t.split("#", 1)[0].lstrip("./")
                for t in _extract_markdown_links(readme_zh.read_text(encoding="utf-8"))
            }
            if "README.zh-CN.md" not in en_targets:
                violations.append(
                    I18nViolation(
                        "DOCS-CROSSLINK",
                        "README.md",
                        "README.md 缺少指向 README.zh-CN.md 的语言切换链接",
                    )
                )
            if "README.md" not in zh_targets:
                violations.append(
                    I18nViolation(
                        "DOCS-CROSSLINK",
                        "README.zh-CN.md",
                        "README.zh-CN.md 缺少指向 README.md 的语言切换链接",
                    )
                )

    if en_guides_dir.is_dir():
        en_guide_files = sorted(en_guides_dir.glob("*.md"))
        docs_to_verify.extend(en_guide_files)

        # 核验所有在 docs/guides/en/ 中存在英文版的成对指南双向互链
        for en_doc in en_guide_files:
            fname = en_doc.name
            zh_doc = zh_guides_dir / fname
            if zh_doc.is_file():
                docs_to_verify.append(zh_doc)
                en_links = {
                    t.split("#", 1)[0]
                    for t in _extract_markdown_links(en_doc.read_text(encoding="utf-8"))
                }
                zh_links = {
                    t.split("#", 1)[0]
                    for t in _extract_markdown_links(zh_doc.read_text(encoding="utf-8"))
                }
                if f"../{fname}" not in en_links:
                    violations.append(
                        I18nViolation(
                            "DOCS-CROSSLINK",
                            f"docs/guides/en/{fname}",
                            f"英文指南缺少指向中文原稿 ../{fname} 的切换链接",
                        )
                    )
                if f"en/{fname}" not in zh_links:
                    violations.append(
                        I18nViolation(
                            "DOCS-CROSSLINK",
                            f"docs/guides/{fname}",
                            f"中文指南缺少指向英文版 en/{fname} 的切换链接",
                        )
                    )

        # 核验 4 篇核心指南若存在中文原稿则必须提供对应英文版
        for fname in CORE_BILINGUAL_GUIDES:
            zh_doc = zh_guides_dir / fname
            en_doc = en_guides_dir / fname
            if zh_doc.is_file() and not en_doc.is_file():
                violations.append(
                    I18nViolation(
                        "DOCS-MISSING",
                        f"docs/guides/en/{fname}",
                        f"存在中文核心指南 docs/guides/{fname} 但缺少英文版",
                    )
                )
    elif zh_guides_dir.is_dir():
        # 故障闭锁：存在核心中文指南但整个 docs/guides/en/ 目录缺失时不得静默跳过
        for fname in CORE_BILINGUAL_GUIDES:
            if (zh_guides_dir / fname).is_file():
                violations.append(
                    I18nViolation(
                        "DOCS-MISSING",
                        f"docs/guides/en/{fname}",
                        f"存在中文核心指南 docs/guides/{fname} 但缺少英文指南目录 docs/guides/en/",
                    )
                )

    # 英文文档中文泄露检测（跳过围栏代码块与语言切换链接标签）
    en_docs_for_cjk: list[Path] = []
    if readme_en.is_file():
        en_docs_for_cjk.append(readme_en)
    if en_guides_dir.is_dir():
        en_docs_for_cjk.extend(sorted(en_guides_dir.glob("*.md")))
    for en_doc in en_docs_for_cjk:
        rel_str = en_doc.relative_to(root).as_posix()
        in_fence = False
        fence_char = ""
        fence_len = 0
        for lineno, line in enumerate(en_doc.read_text(encoding="utf-8").splitlines(), 1):
            fm = _MD_FENCE_RE.match(line)
            if fm:
                marker = fm.group(1)
                if not in_fence:
                    in_fence = True
                    fence_char = marker[0]
                    fence_len = len(marker)
                elif marker[0] == fence_char and len(marker) >= fence_len:
                    in_fence = False
                continue
            if in_fence:
                continue
            stripped_line = _MD_LANG_SWITCH_CJK_LINK_RE.sub("", line)
            if _contains_cjk(stripped_line):
                violations.append(
                    I18nViolation(
                        "DOCS-EN-CJK",
                        f"{rel_str}:{lineno}",
                        f"英文文档正文混入中文字符: {stripped_line.strip()[:80]!r}",
                    )
                )

    # 去重后逐篇核验所有站内相对链接
    seen_docs: set[Path] = set()
    for doc_path in docs_to_verify:
        resolved = doc_path.resolve()
        if resolved in seen_docs:
            continue
        seen_docs.add(resolved)
        rel_str = doc_path.relative_to(root).as_posix()
        checked.append(rel_str)
        content = doc_path.read_text(encoding="utf-8")
        for target in _extract_markdown_links(content):
            if _is_external_or_anchor_link(target):
                continue
            resolved_target = _resolve_doc_target(root, doc_path, target)
            if resolved_target is None:
                violations.append(
                    I18nViolation(
                        "DOCS-LINK",
                        rel_str,
                        f"站内链接越出仓库根目录边界: {target}",
                    )
                )
            elif not resolved_target.exists():
                violations.append(
                    I18nViolation(
                        "DOCS-LINK",
                        rel_str,
                        f"站内链接目标不存在（断链）: {target}",
                    )
                )

    return checked, violations


# ---------------------------------------------------------------------------
# 5. React 主控制台源码硬编码中文与 console-dist 构建产物同步门控
# ---------------------------------------------------------------------------


def _check_console_ui_and_dist(root: Path) -> tuple[list[str], list[I18nViolation]]:
    checked: list[str] = []
    violations: list[I18nViolation] = []

    ui_src = root / "console-ui" / "src"
    dist_dir = root / "console-dist"

    if ui_src.is_dir():
        ts_files = sorted(
            p for p in ui_src.rglob("*") if p.is_file() and p.suffix in {".ts", ".tsx"}
        )
        if ts_files:
            checked.append("console-ui/src")

        # 若同时存在 web/console-i18n.js，解析其基准英文键集合以核验 console-ui 引用键 100% 存在
        console_dict_keys: set[str] | None = None
        console_i18n_file = root / "web" / "console-i18n.js"
        if console_i18n_file.is_file():
            try:
                parsed_console_locales, _ = parse_web_i18n_js(
                    console_i18n_file.read_text(encoding="utf-8")
                )
                base_loc = (
                    "en"
                    if "en" in parsed_console_locales
                    else next(iter(parsed_console_locales))
                )
                console_dict_keys = set(parsed_console_locales[base_loc].keys())
            except Exception:  # noqa: BLE001
                console_dict_keys = None

        for ts_file in ts_files:
            rel_str = ts_file.relative_to(root).as_posix()
            raw = ts_file.read_text(encoding="utf-8")
            no_block = re.sub(
                r"/\*[\s\S]*?\*/", lambda m: "\n" * m.group(0).count("\n"), raw
            )
            cleaned_lines: list[str] = []
            for lineno, line in enumerate(no_block.splitlines(), 1):
                code = re.sub(r"(^|[^:])//.*$", r"\1", line)
                cleaned_lines.append(code)
                if not _contains_cjk(code):
                    continue
                # 仅放行明确允许的语言选择器原生自称字面量（如 "中文" / "日本語"）
                remainder = code
                for lit_match in _TS_QUOTED_LITERAL_RE.finditer(code):
                    lit_val = (
                        lit_match.group(1) if lit_match.group(1) is not None else lit_match.group(2)
                    )
                    if lit_val in _CONSOLE_UI_ALLOWED_NATIVE_LABELS:
                        remainder = remainder.replace(lit_match.group(0), '""', 1)
                if _contains_cjk(remainder):
                    violations.append(
                        I18nViolation(
                            "CONSOLE-UI-CJK",
                            f"{rel_str}:{lineno}",
                            f"主控制台源码存在面向用户的硬编码中文: {code.strip()[:80]!r}",
                        )
                    )

            if console_dict_keys is not None:
                cleaned_src = "\n".join(cleaned_lines)
                missing_ui_keys: list[str] = []
                seen_missing: set[str] = set()
                for m in _CONSOLE_UI_TR_CALL_RE.finditer(cleaned_src):
                    arg1 = m.group(1)
                    for km in _CONSOLE_UI_KEY_LIT_RE.finditer(arg1):
                        key_name = km.group(1)
                        if key_name not in console_dict_keys and key_name not in seen_missing:
                            seen_missing.add(key_name)
                            missing_ui_keys.append(key_name)
                for m in _CONSOLE_UI_KEY_PROP_RE.finditer(cleaned_src):
                    key_name = m.group(1)
                    if key_name not in console_dict_keys and key_name not in seen_missing:
                        seen_missing.add(key_name)
                        missing_ui_keys.append(key_name)
                if missing_ui_keys:
                    violations.append(
                        I18nViolation(
                            "CONSOLE-UI-KEYS",
                            rel_str,
                            "引用了未在 web/console-i18n.js 定义的翻译键: "
                            + ", ".join(missing_ui_keys[:10])
                            + (" ..." if len(missing_ui_keys) > 10 else ""),
                        )
                    )

        # 源码存在时，生产构建目录 console-dist 必须存在且包含最新多语言打包产物
        index_html = dist_dir / "index.html"
        if not index_html.is_file():
            violations.append(
                I18nViolation(
                    "CONSOLE-DIST-SYNC",
                    "console-dist/index.html",
                    "存在 console-ui/src 但缺少生产构建产物 console-dist/index.html",
                )
            )
        else:
            checked.append("console-dist/index.html")
            html_text = index_html.read_text(encoding="utf-8")
            asset_refs = re.findall(
                r"""(?:src|href)=["']([^"']*console-assets/[^"']+)["']""",
                html_text,
            )
            if not asset_refs:
                violations.append(
                    I18nViolation(
                        "CONSOLE-DIST-SYNC",
                        "console-dist/index.html",
                        "console-dist/index.html 未引用任何 console-assets 构建资源",
                    )
                )
            js_bundle_texts: list[str] = []
            for ref in asset_refs:
                clean_ref = ref.lstrip("./").lstrip("/")
                asset_path = dist_dir / clean_ref
                if not asset_path.is_file():
                    violations.append(
                        I18nViolation(
                            "CONSOLE-DIST-SYNC",
                            f"console-dist/{clean_ref}",
                            f"console-dist/index.html 引用的构建资源缺失: {ref}",
                        )
                    )
                elif asset_path.suffix == ".js":
                    js_bundle_texts.append(asset_path.read_text(encoding="utf-8", errors="ignore"))
            if js_bundle_texts:
                merged_js = "\n".join(js_bundle_texts)
                for required_sym in ("X-BotBod-Lang", "avatars.html", "set_lang"):
                    if required_sym not in merged_js:
                        violations.append(
                            I18nViolation(
                                "CONSOLE-DIST-SYNC",
                                "console-dist/console-assets",
                                f"console-dist 生产产物过期，缺少关键多语言符号: {required_sym}",
                            )
                        )

    return checked, violations


def _check_mcp_specs_en(root: Path) -> tuple[list[str], list[I18nViolation]]:
    """校验对外公开 MCP 物理契约 JSON（spec/mcp-physical/v1/**）零中文字符泄露。"""
    checked: list[str] = []
    violations: list[I18nViolation] = []
    spec_dir = root / "spec" / "mcp-physical" / "v1"
    if not spec_dir.is_dir():
        return checked, violations

    json_files = sorted(spec_dir.rglob("*.json"))
    for jf in json_files:
        rel_str = jf.relative_to(root).as_posix()
        checked.append(rel_str)
        text = jf.read_text(encoding="utf-8")
        if _contains_cjk(text):
            m = _CJK_CHAR_RE.search(text)
            snippet = text[max(0, m.start() - 16) : m.end() + 24] if m else ""
            violations.append(
                I18nViolation(
                    "SPEC-EN-CJK",
                    rel_str,
                    f"对外公开 MCP 协议契约混入中文字符: {snippet!r}",
                )
            )
    return checked, violations


# ---------------------------------------------------------------------------
# 聚合入口与 CLI
# ---------------------------------------------------------------------------


def run_i18n_audit(root: Path, *, strict_full: bool = False) -> I18nReport:
    """对指定根目录执行全栈跨端多语言完整性审计。"""
    resolved_root = root.resolve()
    if not resolved_root.exists() or not resolved_root.is_dir():
        raise FileNotFoundError(f"扫描根目录不存在或不是目录: {root}")

    checked_targets: list[str] = []
    violations: list[I18nViolation] = []

    for checker in (
        _check_web_i18n,
        _check_hub_locales,
        _check_firmware_i18n,
        _check_docs_links,
        _check_console_ui_and_dist,
        _check_mcp_specs_en,
    ):
        part_checked, part_violations = checker(resolved_root)
        checked_targets.extend(part_checked)
        violations.extend(part_violations)

    if strict_full:
        required_targets = (
            "web/i18n.js",
            "web/console-i18n.js",
            "web/avatars-i18n.js",
            "hub/src/botbod_hub/locales/en.json",
            "firmware/botbod-esp32/main/botbod_i18n.h",
            "firmware/botbod-esp32/main/botbod_i18n.c",
            "README.md",
            "README.zh-CN.md",
            "console-ui/src",
            "console-dist/index.html",
            "spec/mcp-physical/v1/tools.json",
            "spec/mcp-physical/v1/error.schema.json",
        )
        checked_set = set(checked_targets)
        for req in required_targets:
            if req not in checked_set:
                violations.append(
                    I18nViolation(
                        "AUDIT-MISSING",
                        req,
                        f"严格全栈模式要求审计核心目标 {req}，但该目标缺失或未被扫描",
                    )
                )

    if not checked_targets and not violations:
        violations.append(
            I18nViolation(
                "AUDIT-EMPTY",
                str(resolved_root),
                "扫描目录未发现任何受检多语言目标（故障闭锁，禁止空目录静默通过）",
            )
        )

    return I18nReport(
        root=str(resolved_root),
        checked_targets=checked_targets,
        passed=len(violations) == 0,
        violations=violations,
    )


def _format_text(report: I18nReport, verbose: bool) -> str:
    lines: list[str] = []
    if verbose:
        lines.append(f"扫描根目录: {report.root}")
        lines.append(f"已审计目标数: {len(report.checked_targets)}")
        for target in report.checked_targets:
            lines.append(f"  * {target}")

    if report.passed:
        lines.append(
            f"[通过] 全栈多语言完整性检查全部通过"
            f"（共审计 {len(report.checked_targets)} 项，0 项违规）。"
        )
    else:
        lines.append(f"[失败] 发现 {len(report.violations)} 项多语言违规：")
        for item in report.violations:
            lines.append(f"  - [{item.rule_id}] {item.path}: {item.detail}")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="BotBod 全栈跨端多语言完整性与缺译自动门控工具",
    )
    parser.add_argument(
        "--root",
        default=".",
        help="待扫描仓库或测试目录根路径（默认为当前目录）",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="输出格式：text（默认）或 json",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="输出所有已审计的多语言目标清单",
    )
    parser.add_argument(
        "--strict-full",
        action="store_true",
        help="严格全栈模式：要求 Web/Hub/固件/文档/主控制台全部核心目标齐全（供 CI 门控使用）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code != 0 else 0

    try:
        report = run_i18n_audit(Path(args.root), strict_full=bool(args.strict_full))
    except Exception as exc:  # noqa: BLE001
        if args.format == "json":
            print(json.dumps({"error": str(exc), "passed": False}, ensure_ascii=False))
        else:
            print(f"[错误] 多语言门控执行异常（故障闭锁）: {exc}", file=sys.stderr)
        return 2

    if args.format == "json":
        payload = {
            "root": report.root,
            "checked_targets": report.checked_targets,
            "passed": report.passed,
            "violations": [asdict(v) for v in report.violations],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(_format_text(report, verbose=args.verbose))

    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
