"""BotBod 中枢统一多语言基础设施（外置 JSON 词典、语言码归一化、请求语言解析与安全插值）。

统一全栈语言契约：
- 标准语言码：``en``（国际兜底回退语言）、``zh-CN``（简体中文）。
- 变体自动归一：``zh`` / ``zh-cn`` / ``zh_CN`` / ``zh-hans`` 等 -> ``zh-CN``；
  ``en`` / ``en-us`` / ``en-gb`` 等 -> ``en``；未知非空语言回退 ``en``。
- 请求语言解析优先级：
  ``?lang=`` 查询参数 > ``X-BotBod-Lang`` 请求头 > ``Accept-Language`` 请求头 >
  环境变量 ``BOTBOD_DEFAULT_LANG`` > 调用方默认值。
"""

from __future__ import annotations

import json
import os
import re
import string
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

FALLBACK_LANG = "en"
DEFAULT_LANG_ENV = "BOTBOD_DEFAULT_LANG"
DEFAULT_LANG_FALLBACK = "zh-CN"

_LOCALES_DIR = Path(__file__).resolve().parent / "locales"
_LOCALE_ALIASES: dict[str, str] = {
    "chinese": "zh-CN",
    "cn": "zh-CN",
    "hans": "zh-CN",
    "zh-hans": "zh-CN",
    "english": "en",
}
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _stem_to_bcp47(stem: str) -> str:
    """将语言包文件名（如 zh_CN、en、ja、pt_BR）规范化为标准 BCP-47 代码。"""
    parts = [p for p in stem.replace("-", "_").split("_") if p]
    if not parts:
        return FALLBACK_LANG
    out: list[str] = [parts[0].lower()]
    for sub in parts[1:]:
        if len(sub) == 2 and sub.isalpha():
            out.append(sub.upper())
        elif len(sub) == 4 and sub.isalpha():
            out.append(sub.title())
        else:
            out.append(sub.lower())
    return "-".join(out)


def _discover_locale_files(locales_dir: Path | None = None) -> dict[str, Path]:
    """动态扫描 locales/*.json 目录构建受支持语言包映射，扩展新语种无需修改白名单。"""
    target_dir = locales_dir or _LOCALES_DIR
    discovered: dict[str, Path] = {}
    if target_dir.is_dir():
        for jf in sorted(target_dir.glob("*.json")):
            code = _stem_to_bcp47(jf.stem)
            discovered[code] = jf
    if not discovered:
        return {
            "en": target_dir / "en.json",
            "zh-CN": target_dir / "zh_CN.json",
        }
    # 保证 en 与 zh-CN 处于稳定优先顺序，其余扩展语言按字母序排列
    ordered: dict[str, Path] = {}
    for pinned in ("en", "zh-CN"):
        if pinned in discovered:
            ordered[pinned] = discovered.pop(pinned)
    for code in sorted(discovered):
        ordered[code] = discovered[code]
    return ordered


def _get_locale_registry() -> dict[str, Path]:
    return _discover_locale_files(_LOCALES_DIR)


SUPPORTED_LANGS: tuple[str, ...] = tuple(_get_locale_registry().keys())


class _SafeFormatDict(dict[str, Any]):
    """安全插值字典：缺失占位符时原样保留 ``{name}``，绝不抛出 KeyError。"""

    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


class _SafeFormatter(string.Formatter):
    """安全格式化器：兼容缺失参数、格式说明符异常与位置占位符，永不崩溃。"""

    def get_value(self, key: int | str, args: Any, kwargs: Any) -> Any:
        if isinstance(key, str):
            return kwargs.get(key, "{" + key + "}")
        try:
            return args[key]
        except (IndexError, TypeError):
            return "{" + str(key) + "}"

    def format_field(self, value: Any, format_spec: str) -> str:
        try:
            return super().format_field(value, format_spec)
        except (ValueError, TypeError):
            return str(value)


_SAFE_FORMATTER = _SafeFormatter()


def supported_langs() -> tuple[str, ...]:
    """返回动态发现的受支持标准语言码元组。"""
    return tuple(_get_locale_registry().keys())


def _match_supported_lang(raw: str) -> str | None:
    """将单个非空语言标签动态匹配到已注册标准语言码，无法识别时返回 None。"""
    cleaned = raw.strip().replace("_", "-").lower()
    if not cleaned or cleaned == "*":
        return None

    registry = _get_locale_registry()
    lower_to_canonical = {code.lower(): code for code in registry}
    if cleaned in lower_to_canonical:
        return lower_to_canonical[cleaned]

    alias_target = _LOCALE_ALIASES.get(cleaned)
    if alias_target and alias_target in registry:
        return alias_target

    primary = cleaned.split("-", 1)[0]
    if primary in lower_to_canonical:
        return lower_to_canonical[primary]

    # 主语种前缀匹配（例如 zh-hans-cn -> zh-CN，pt-pt -> pt-BR 等）
    for code in registry:
        if code.lower().split("-", 1)[0] == primary:
            return code
    return None


def get_default_lang(*, fallback: str = DEFAULT_LANG_FALLBACK) -> str:
    """获取中枢全局默认语言：优先读取环境变量 ``BOTBOD_DEFAULT_LANG``，未设时回退 ``fallback``。"""
    env_lang = os.environ.get(DEFAULT_LANG_ENV, "").strip()
    if env_lang:
        return normalize_lang(env_lang, default=fallback)
    return normalize_lang(None, default=fallback)


def normalize_lang(raw: str | None, default: str | None = None) -> str:
    """将任意语言码或区域变体归一化为受支持的标准语言码。

    - 当 ``raw`` 为空或 ``None`` 时，回退至归一化后的 ``default``
      （未显式传 ``default`` 时优先读 ``BOTBOD_DEFAULT_LANG``，再回退默认语种）。
    - 当 ``raw`` 为非空未知语种（如未安装的 ``fr``、``ja``）时，统一回退 ``en``。
    """
    if default is None:
        env_raw = os.environ.get(DEFAULT_LANG_ENV, "").strip()
        effective_default = env_raw if env_raw else DEFAULT_LANG_FALLBACK
    else:
        effective_default = default
    fallback = (
        _match_supported_lang(effective_default) if isinstance(effective_default, str) else None
    )
    resolved_default = fallback or FALLBACK_LANG

    if raw is None or not isinstance(raw, str):
        return resolved_default
    stripped = raw.strip()
    if not stripped or stripped == "*":
        return resolved_default
    matched = _match_supported_lang(stripped)
    return matched if matched is not None else FALLBACK_LANG


def parse_accept_language(header_value: str | None) -> str | None:
    """按 RFC 9110 q 权重解析 ``Accept-Language`` 请求头。

    - 若头为空或仅含通配 ``*``，返回 ``None``（交由下一优先级处理）。
    - 若按权重命中受支持语言，返回首个命中的标准语言码。
    - 若请求头明确指定了非通配语言但全都不受支持，按契约回退 ``en``。
    """
    if not header_value or not isinstance(header_value, str):
        return None
    raw = header_value.strip()
    if not raw:
        return None

    candidates: list[tuple[float, int, str]] = []
    rejected_langs: set[str] = set()
    has_explicit_tag = False
    for idx, part in enumerate(raw.split(",")):
        piece = part.strip()
        if not piece:
            continue
        segments = [seg.strip() for seg in piece.split(";")]
        tag = segments[0]
        if not tag:
            continue
        q = 1.0
        for param in segments[1:]:
            if "=" not in param:
                continue
            k, v = param.split("=", 1)
            if k.strip().lower() == "q":
                try:
                    q = float(v.strip())
                except ValueError:
                    q = 0.0
        if q <= 0.0:
            if tag != "*":
                matched_rej = _match_supported_lang(tag)
                if matched_rej is not None:
                    rejected_langs.add(matched_rej)
            continue
        if tag != "*":
            has_explicit_tag = True
        candidates.append((min(1.0, q), idx, tag))

    if not candidates:
        if rejected_langs:
            for code in supported_langs():
                if code not in rejected_langs:
                    return code
            return FALLBACK_LANG
        return None

    # 权重降序、原始位置升序稳定排序
    candidates.sort(key=lambda item: (-item[0], item[1]))
    for _q, _idx, tag in candidates:
        if tag == "*":
            for code in supported_langs():
                if code not in rejected_langs:
                    return code
            continue
        matched = _match_supported_lang(tag)
        if matched is not None and matched not in rejected_langs:
            return matched

    if has_explicit_tag or rejected_langs:
        for code in supported_langs():
            if code not in rejected_langs:
                return code
        return FALLBACK_LANG
    return None


def resolve_request_lang(
    request: Any | None,
    default: str | None = None,
    *,
    explicit_lang: str | None = None,
) -> str:
    """按统一优先级解析本次请求语言。

    优先级：
    1. 查询参数 ``?lang=`` 或显式参数 ``explicit_lang``（如表单隐藏域）；
    2. 请求头 ``X-BotBod-Lang``；
    3. 请求头 ``Accept-Language``；
    4. 环境变量 ``BOTBOD_DEFAULT_LANG``；
    5. ``default`` 回退值（未传时为 ``DEFAULT_LANG_FALLBACK``）。
    """
    # 1. 查询参数 ?lang= 拥有最高优先级，其次是调用方传入的 explicit_lang
    query_lang: str | None = None
    headers: Mapping[str, str] | None = None
    if request is not None:
        qp = getattr(request, "query_params", None)
        if qp is not None:
            raw_q = qp.get("lang")
            if isinstance(raw_q, str) and raw_q.strip():
                query_lang = raw_q.strip()
        hdrs = getattr(request, "headers", None)
        if hdrs is not None:
            headers = hdrs

    if query_lang:
        return normalize_lang(query_lang, default=default)

    if isinstance(explicit_lang, str) and explicit_lang.strip():
        return normalize_lang(explicit_lang, default=default)

    # 2. X-BotBod-Lang 请求头
    if headers is not None:
        x_lang = headers.get("x-botbod-lang") or headers.get("X-BotBod-Lang")
        if isinstance(x_lang, str) and x_lang.strip():
            return normalize_lang(x_lang, default=default)

        # 3. Accept-Language 请求头
        accept_lang = headers.get("accept-language") or headers.get("Accept-Language")
        parsed_accept = parse_accept_language(accept_lang)
        if parsed_accept is not None:
            return parsed_accept

    # 4. 环境变量 BOTBOD_DEFAULT_LANG
    env_lang = os.environ.get(DEFAULT_LANG_ENV, "").strip()
    if env_lang:
        return normalize_lang(env_lang, default=default)

    # 5. 默认兜底
    return normalize_lang(None, default=default)


@lru_cache(maxsize=32)
def load_locale_catalog(lang: str) -> dict[str, Any]:
    """加载并缓存指定标准语言码的外置 JSON 词典（动态映射 locales/*.json）。"""
    registry = _get_locale_registry()
    norm = normalize_lang(lang, default=FALLBACK_LANG)
    path = registry.get(norm) or registry.get(FALLBACK_LANG)
    if path is None or not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    return dict(raw) if isinstance(raw, Mapping) else {}


def clear_locale_cache() -> None:
    """清空词典内存缓存（供测试热加载使用）。"""
    load_locale_catalog.cache_clear()


def _lookup_catalog_entry(key: str, lang: str | None) -> Any:
    """按 目标语言 -> en -> zh-CN 顺序查找词典条目，支持字符串或字符串列表。"""
    resolved = normalize_lang(lang)
    search_order: list[str] = [resolved]
    for fb in (FALLBACK_LANG, DEFAULT_LANG_FALLBACK):
        if fb not in search_order:
            search_order.append(fb)
    for code in search_order:
        cat = load_locale_catalog(code)
        if key in cat:
            return cat[key]
    return None


def safe_format(template: str, params: Mapping[str, Any]) -> str:
    """对模板字符串执行容错插值，缺参数或格式非法时绝不抛出异常。"""
    if not params or "{" not in template:
        return template
    try:
        return _SAFE_FORMATTER.vformat(template, (), _SafeFormatDict(params))
    except Exception:  # noqa: BLE001
        return template


def t(key: str, lang: str | None = None, **params: Any) -> str:
    """按语言与键名获取翻译文案并安全插值。

    缺失键回退顺序：目标语言 -> ``en`` -> ``zh-CN`` -> 原始 ``key``。
    """
    entry = _lookup_catalog_entry(key, lang)
    if entry is None:
        return key
    if isinstance(entry, str):
        return safe_format(entry, params)
    if isinstance(entry, list):
        return "\n".join(safe_format(str(item), params) for item in entry)
    return safe_format(str(entry), params)


def t_list(key: str, lang: str | None = None, **params: Any) -> list[str]:
    """按语言与键名获取列表型翻译文案（如分步引导、标签列表），每项安全插值。"""
    entry = _lookup_catalog_entry(key, lang)
    if entry is None:
        return []
    if isinstance(entry, list):
        return [safe_format(str(item), params) for item in entry]
    if isinstance(entry, str):
        return [safe_format(entry, params)]
    return [safe_format(str(entry), params)]


def pick_text(zh: str, en: str, lang: str | None = None) -> str:
    """在双语字面量之间按标准语言码选择合适文本，空值时自动交叉回退。"""
    resolved = normalize_lang(lang)
    if resolved == "en":
        return en if en else zh
    return zh if zh else en


def detect_text_lang(text: str | None, *, default: str | None = None) -> str:
    """根据文本是否包含中文字符做轻量语种判别，用于无显式设备语言时的语音回复贴合。"""
    if not text or not isinstance(text, str):
        return normalize_lang(None, default=default)
    if _CJK_RE.search(text):
        return "zh-CN"
    if any(ch.isascii() and ch.isalpha() for ch in text):
        return "en"
    return normalize_lang(None, default=default)


__all__ = [
    "DEFAULT_LANG_ENV",
    "DEFAULT_LANG_FALLBACK",
    "FALLBACK_LANG",
    "SUPPORTED_LANGS",
    "clear_locale_cache",
    "detect_text_lang",
    "get_default_lang",
    "load_locale_catalog",
    "normalize_lang",
    "parse_accept_language",
    "pick_text",
    "resolve_request_lang",
    "safe_format",
    "supported_langs",
    "t",
    "t_list",
]
