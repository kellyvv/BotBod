"""BotBod 下一代北桥声明式 YAML 配方引擎、安全模板渲染器与轻量 JSONPath 提取器。"""

from __future__ import annotations

import copy
import logging
import re
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from botbod_hub.i18n import load_locale_catalog, normalize_lang, t, t_list

logger = logging.getLogger(__name__)

DriverId = Literal[
    "http-declarative",
    "a2a",
    "acp-local",
    "mcp-bidirectional",
    "im-gateway",
]

RecipeCategory = Literal[
    "local-agent",
    "selfhost-workflow",
    "cloud-api",
    "multi-agent-mcp",
    "im-channel",
]

DRIVER_METADATA: dict[str, dict[str, Any]] = {
    "http-declarative": {
        "id": "http-declarative",
        "name": "流式 HTTP & 声明式映射引擎",
        "short_label": "HTTP 流式",
        "description": (
            "原生支持 OpenAI / OpenResponses 流式接口，并通过 YAML 模板零代码映射 "
            "Dify、Coze、FastGPT、n8n 与任意内部服务。"
        ),
        "capabilities": {
            "async_task": True,
            "realtime_voice": False,
            "outbound_mcp": False,
            "approval_native": False,
        },
    },
    "a2a": {
        "id": "a2a",
        "name": "A2A 智能体互联引擎",
        "short_label": "A2A 互联",
        "description": (
            "粘贴地址自动抓取 /.well-known/agent-card.json 名片，"
            "自动识别技能、流式能力与鉴权，支持异步长任务状态流转。"
        ),
        "capabilities": {
            "async_task": True,
            "realtime_voice": False,
            "outbound_mcp": False,
            "approval_native": False,
        },
    },
    "acp-local": {
        "id": "acp-local",
        "name": "ACP 本机自主代理直连引擎",
        "short_label": "ACP 本机",
        "description": (
            "零公网、零隧道、零 API 费直连本机已登录订阅的 "
            "Claude Code、Codex、Gemini CLI 与 OpenClaw，支持实体按键物理确认。"
        ),
        "capabilities": {
            "async_task": True,
            "realtime_voice": False,
            "outbound_mcp": False,
            "approval_native": True,
        },
    },
    "mcp-bidirectional": {
        "id": "mcp-bidirectional",
        "name": "双向 MCP 信道与事件订阅引擎",
        "short_label": "双向 MCP",
        "description": (
            "保留六大物理控制工具，原生支持 MCP 2.0（2026-07-28）事件订阅与 Standard Webhooks "
            "签名推送（OpenAI Dots 等），同时支持 Claude Code Channels 实时推流与 "
            "Grok / ChatGPT 语音收件箱监听。"
        ),
        "capabilities": {
            "async_task": True,
            "realtime_voice": False,
            "outbound_mcp": True,
            "approval_native": True,
        },
    },
    "im-gateway": {
        "id": "im-gateway",
        "name": "IM 免穿透通用长连网关",
        "short_label": "IM 长连",
        "description": (
            "免公网穿透出站长连 Telegram、Slack、Discord、飞书、钉钉与 "
            "Satori 统一协议（QQ / 微信 / 企微 / Matrix）。"
        ),
        "capabilities": {
            "async_task": True,
            "realtime_voice": False,
            "outbound_mcp": True,
            "approval_native": True,
        },
    },
}

CATEGORY_LABELS: dict[str, dict[str, str]] = {
    "local-agent": {
        "id": "local-agent",
        "title": "本机全能代理",
        "subtitle": "零公网、免 API Key，直接复用本机订阅与工具链",
    },
    "selfhost-workflow": {
        "id": "selfhost-workflow",
        "title": "开源网关与工作流",
        "subtitle": "OpenClaw、Dify、FastGPT、Ollama、Open WebUI、n8n 一键流式接入",
    },
    "cloud-api": {
        "id": "cloud-api",
        "title": "云端大厂与兼容接口",
        "subtitle": "OpenAI / OpenResponses / Coze 与任意兼容网关",
    },
    "multi-agent-mcp": {
        "id": "multi-agent-mcp",
        "title": "多智能体 A2A 与双向 MCP",
        "subtitle": "贴地址自动发现名片，或让纯 MCP 客户端真正听得见、答得出",
    },
    "im-channel": {
        "id": "im-channel",
        "title": "免穿透聊天软件 Bot",
        "subtitle": "飞书、钉钉、Discord、Telegram、Slack、Satori 出站长连零穿透",
    },
}


def _lookup_recipe_i18n(key: str, lang: str, fallback: Any) -> Any:
    """按语言查找北桥配方/驱动词典条目，未登记时回退原始值（兼容用户自定义 YAML 配方）。"""
    resolved = normalize_lang(lang, default="zh-CN")
    cat = load_locale_catalog(resolved)
    if key in cat:
        return cat[key]
    return fallback


def get_driver_metadata(driver_id: str, *, lang: str = "zh-CN") -> dict[str, Any]:
    """返回指定协议驱动的本地化元数据副本。"""
    base = DRIVER_METADATA.get(driver_id)
    if base is None:
        return {"id": driver_id, "name": driver_id, "short_label": driver_id, "description": ""}
    resolved = normalize_lang(lang, default="zh-CN")
    item = copy.deepcopy(base)
    if resolved != "zh-CN":
        item["name"] = t(f"northbridge.driver.{driver_id}.name", lang=resolved)
        item["short_label"] = t(f"northbridge.driver.{driver_id}.short_label", lang=resolved)
        item["description"] = t(f"northbridge.driver.{driver_id}.description", lang=resolved)
    return item


def list_driver_metadata(*, lang: str = "zh-CN") -> list[dict[str, Any]]:
    """返回全部 5 大协议驱动的本地化元数据列表。"""
    return [get_driver_metadata(did, lang=lang) for did in DRIVER_METADATA]


def list_category_labels(*, lang: str = "zh-CN") -> list[dict[str, str]]:
    """返回北桥配方全部分类的本地化标题与副标题列表。"""
    resolved = normalize_lang(lang, default="zh-CN")
    out: list[dict[str, str]] = []
    for cid, meta in CATEGORY_LABELS.items():
        if resolved == "zh-CN":
            out.append(dict(meta))
        else:
            out.append(
                {
                    "id": cid,
                    "title": t(f"northbridge.category.{cid}.title", lang=resolved),
                    "subtitle": t(f"northbridge.category.{cid}.subtitle", lang=resolved),
                }
            )
    return out


class RecipeField(BaseModel):
    """声明式配方表单字段定义。"""

    model_config = ConfigDict(extra="ignore")

    key: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=96)
    type: Literal["string", "integer", "number", "boolean", "array"] = "string"
    default: Any = None
    required: bool = False
    secret: bool = False
    description: str = ""
    placeholder: str = ""
    enum: list[str] | None = None
    advanced: bool = False


class RecipeDiscovery(BaseModel):
    """配方自动发现与探活线索。"""

    model_config = ConfigDict(extra="ignore")

    default_urls: list[str] = Field(default_factory=list)
    probe_path: str = ""
    cli_binary: str = ""
    cli_args: list[str] = Field(default_factory=list)
    port_hints: list[int] = Field(default_factory=list)


class RecipeRequestSpec(BaseModel):
    """声明式 HTTP 请求模板配置。"""

    model_config = ConfigDict(extra="ignore")

    method: str = "POST"
    url: str = ""
    query_params: dict[str, str] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    body: Any = None
    timeout_s: float = Field(default=60.0, ge=1.0, le=300.0)


class RecipeStreamSpec(BaseModel):
    """声明式流式或非流式响应提取规则。"""

    model_config = ConfigDict(extra="ignore")

    format: Literal["sse", "ndjson", "json", "text"] = "sse"
    delta_when: str = ""
    delta_text: str = ""
    reasoning_text: str = ""
    session_id: str = ""
    done_when: str = ""
    error_text: str = ""
    fallback_text: str = ""


class BotRecipe(BaseModel):
    """单份声明式 Bot 接入配方模型。"""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=2, max_length=64)
    name: str = Field(min_length=1, max_length=64)
    driver: DriverId
    description: str = ""
    icon: str = "bot"
    category: RecipeCategory = "selfhost-workflow"
    tags: list[str] = Field(default_factory=list)
    preset: str = ""
    suggested_bot_id: str = ""
    requires_public_url: bool = False
    priority: int = 100
    discovery: RecipeDiscovery = Field(default_factory=RecipeDiscovery)
    fields: list[RecipeField] = Field(default_factory=list)
    defaults: dict[str, Any] = Field(default_factory=dict)
    request: RecipeRequestSpec | None = None
    stream: RecipeStreamSpec | None = None
    onboarding_hint: str = ""

    @field_validator("id", mode="before")
    @classmethod
    def _clean_id(cls, value: Any) -> str:
        return str(value or "").strip().lower()

    def resolved_bot_id_suggestion(self) -> str:
        """返回符合 Adapter-ABI/1.0 规范（3..64 位小写连字符）的默认 bot_id 建议。"""
        cand = (self.suggested_bot_id or self.id).strip().lower()
        cand = re.sub(r"[^a-z0-9-]+", "-", cand).strip("-")
        if len(cand) < 3:
            cand = f"{cand}-bot" if cand else "custom-bot"
        return cand[:64]

    def secret_field_keys(self) -> set[str]:
        """提取该配方中全部标记为 secret 的字段键名。"""
        return {field.key for field in self.fields if field.secret}

    def _localize_field_dict(self, field: RecipeField, *, lang: str = "zh-CN") -> dict[str, Any]:
        """按请求语言渲染单个配方字段（兼容用户自定义 YAML 配方平滑回退）。"""
        dumped = field.model_dump(mode="json")
        resolved = normalize_lang(lang, default="zh-CN")
        if resolved == "zh-CN":
            return dumped
        prefix = f"northbridge.recipe.{self.id}.field.{field.key}"
        dumped["label"] = str(_lookup_recipe_i18n(f"{prefix}.label", resolved, field.label))
        if field.description:
            dumped["description"] = str(
                _lookup_recipe_i18n(f"{prefix}.description", resolved, field.description)
            )
        if field.placeholder:
            dumped["placeholder"] = str(
                _lookup_recipe_i18n(f"{prefix}.placeholder", resolved, field.placeholder)
            )
        if field.default is not None:
            loc_default = _lookup_recipe_i18n(f"{prefix}.default", resolved, None)
            if loc_default is not None:
                dumped["default"] = loc_default
        return dumped

    def to_config_schema(self, *, lang: str = "zh-CN") -> dict[str, Any]:
        """将配方字段转为与现有控制台兼容的 JSON Schema 结构（支持双语渲染）。"""
        properties: dict[str, Any] = {}
        required: list[str] = []
        for field in self.fields:
            localized = self._localize_field_dict(field, lang=lang)
            prop: dict[str, Any] = {
                "type": localized["type"],
                "title": localized["label"],
                "description": (
                    localized["description"] or localized["placeholder"] or localized["label"]
                ),
            }
            if localized.get("default") is not None:
                prop["default"] = localized["default"]
            if field.secret:
                prop["writeOnly"] = True
            if field.enum:
                prop["enum"] = list(field.enum)
            if localized.get("placeholder"):
                prop["placeholder"] = localized["placeholder"]
            if field.advanced:
                prop["x_advanced"] = True
            properties[field.key] = prop
            if field.required:
                required.append(field.key)
        return {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": True,
        }

    def to_catalog_dict(self, *, lang: str = "zh-CN") -> dict[str, Any]:
        """导出面向前端配方市场的精简脱敏结构（支持中英文动态渲染）。"""
        resolved = normalize_lang(lang, default="zh-CN")
        driver_meta = get_driver_metadata(self.driver, lang=resolved)
        prefix = f"northbridge.recipe.{self.id}"

        if resolved == "zh-CN":
            name = self.name
            description = self.description
            tags = list(self.tags)
            onboarding_hint = self.onboarding_hint
        else:
            name = str(_lookup_recipe_i18n(f"{prefix}.name", resolved, self.name))
            description = str(
                _lookup_recipe_i18n(f"{prefix}.description", resolved, self.description)
            )
            loc_tags = t_list(f"{prefix}.tags", lang=resolved)
            tags = loc_tags if loc_tags else list(self.tags)
            onboarding_hint = (
                str(
                    _lookup_recipe_i18n(
                        f"{prefix}.onboarding_hint", resolved, self.onboarding_hint
                    )
                )
                if self.onboarding_hint
                else ""
            )

        localized_fields = [self._localize_field_dict(f, lang=resolved) for f in self.fields]
        return {
            "id": self.id,
            "name": name,
            "driver": self.driver,
            "driver_label": driver_meta.get("short_label", self.driver),
            "description": description,
            "icon": self.icon,
            "category": self.category,
            "tags": tags,
            "preset": self.preset,
            "suggested_bot_id": self.resolved_bot_id_suggestion(),
            "requires_public_url": self.requires_public_url,
            "priority": self.priority,
            "onboarding_hint": onboarding_hint,
            "discovery": self.discovery.model_dump(mode="json"),
            "fields": localized_fields,
            "defaults": copy.deepcopy(self.defaults),
            "config_schema": self.to_config_schema(lang=resolved),
        }


# ----------------------------------------------------------------------
# 安全模板渲染与轻量 JSONPath 提取器（严格禁用 eval/exec）
# ----------------------------------------------------------------------

_EXPR_RE = re.compile(r"\{\{\s*(.+?)\s*\}\}")
_DEFAULT_FILTER_RE = re.compile(
    r"^([a-zA-Z0-9_.-]+)\s*\|\s*default\(\s*(?:'([^']*)'|\"([^\"]*)\"|([^)]*))\s*\)$"
)
_PATH_TOKEN_RE = re.compile(r"([a-zA-Z0-9_@-]+)|\[(\d+)\]|\[(?:'([^']*)'|\"([^\"]*)\")\]")
_COND_EQ_RE = re.compile(
    r"^\s*([a-zA-Z0-9_$.\[\]-]+)\s*(==|!=)\s*(?:'([^']*)'|\"([^\"]*)\"|(\S+))\s*$"
)
_COND_IN_RE = re.compile(r"^\s*([a-zA-Z0-9_$.\[\]-]+)\s+in\s+\[(.+)\]\s*$")


def _lookup_dotted(context: Mapping[str, Any], path: str) -> Any:
    """按点号路径在上下文字典中安全取值，缺失返回 None。"""
    current: Any = context
    for part in path.split("."):
        if isinstance(current, Mapping) and part in current:
            current = current[part]
        else:
            return None
    return current


def _parse_unquoted_literal(raw: str) -> Any:
    """将模板 default(...) 中未加引号的布尔/数值字面量还原为对应基础类型。"""
    low = raw.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in {"null", "none"}:
        return None
    if re.fullmatch(r"-?\d+", raw):
        return int(raw)
    if re.fullmatch(r"-?\d+\.\d+", raw):
        return float(raw)
    return raw


def _eval_template_expr(expr: str, context: Mapping[str, Any]) -> Any:
    """安全求值 {{ var }} 或 {{ var | default('fallback') }} 模板表达式。"""
    cleaned = expr.strip()
    m_def = _DEFAULT_FILTER_RE.match(cleaned)
    if m_def:
        key_path = m_def.group(1)
        if m_def.group(2) is not None:
            fallback: Any = m_def.group(2)
        elif m_def.group(3) is not None:
            fallback = m_def.group(3)
        else:
            fallback = _parse_unquoted_literal((m_def.group(4) or "").strip())
        val = _lookup_dotted(context, key_path)
        if val is None or val == "":
            return fallback
        return val
    return _lookup_dotted(context, cleaned)


def render_template_string(template: str, context: Mapping[str, Any]) -> str:
    """渲染字符串模板；当结果为 http(s) URL 时自动合并协议前缀外的多余连续斜杠。"""
    if "{{" not in template:
        rendered = template
    else:

        def _replace(match: re.Match[str]) -> str:
            val = _eval_template_expr(match.group(1), context)
            return "" if val is None else str(val)

        rendered = _EXPR_RE.sub(_replace, template)

    if rendered.startswith(("http://", "https://")):
        scheme, rest = rendered.split("://", 1)
        while "//" in rest:
            rest = rest.replace("//", "/")
        rendered = f"{scheme}://{rest}"
    return rendered


def render_template_value(value: Any, context: Mapping[str, Any]) -> Any:
    """递归渲染任意 JSON 兼容结构（字典/列表/字符串）中的模板变量。"""
    if isinstance(value, str):
        stripped = value.strip()
        full_match = _EXPR_RE.fullmatch(stripped)
        if full_match:
            resolved = _eval_template_expr(full_match.group(1), context)
            return "" if resolved is None else resolved
        return render_template_string(value, context)
    if isinstance(value, Mapping):
        return {str(k): render_template_value(v, context) for k, v in value.items()}
    if isinstance(value, list):
        return [render_template_value(item, context) for item in value]
    return value


def extract_jsonpath(data: Any, path: str) -> Any:
    """支持 $.a.b[0].c 与多候选 | 分隔（如 $.answer | $.output | $.text）的安全提取器。"""
    if not path or data is None:
        return None
    for candidate in path.split("|"):
        expr = candidate.strip()
        if not expr:
            continue
        if expr == "$":
            return data
        if expr.startswith("$."):
            expr = expr[2:]
        elif expr.startswith("$"):
            expr = expr[1:]

        current: Any = data
        matched_any = False
        ok = True
        for token in _PATH_TOKEN_RE.finditer(expr):
            matched_any = True
            key_ident, idx_str, sq_key, dq_key = token.groups()
            if idx_str is not None:
                idx = int(idx_str)
                if isinstance(current, Sequence) and not isinstance(current, (str, bytes)):
                    if 0 <= idx < len(current):
                        current = current[idx]
                    else:
                        ok = False
                        break
                else:
                    ok = False
                    break
            else:
                key = (
                    key_ident
                    if key_ident is not None
                    else (sq_key if sq_key is not None else dq_key)
                )
                if isinstance(current, Mapping) and key in current:
                    current = current[key]
                else:
                    ok = False
                    break
        if ok and matched_any and current is not None:
            return current
    return None


def eval_stream_condition(
    condition: str,
    *,
    event_name: str,
    raw_data: str,
    parsed_json: Any,
) -> bool:
    """安全求值流式帧过滤条件（如 event == 'message'、$.event == 'done'、data == '[DONE]'）。"""
    expr = (condition or "").strip()
    if not expr:
        return True

    def _resolve_lhs(lhs: str) -> Any:
        if lhs == "event":
            return event_name
        if lhs == "data":
            return raw_data
        if lhs.startswith("$"):
            return extract_jsonpath(parsed_json, lhs)
        if isinstance(parsed_json, Mapping) and lhs in parsed_json:
            return parsed_json[lhs]
        return None

    # 支持逻辑或（or）与逻辑与（and），and 优先级高于 or
    if " or " in expr:
        return any(
            eval_stream_condition(
                part,
                event_name=event_name,
                raw_data=raw_data,
                parsed_json=parsed_json,
            )
            for part in expr.split(" or ")
        )

    if " and " in expr:
        return all(
            eval_stream_condition(
                part,
                event_name=event_name,
                raw_data=raw_data,
                parsed_json=parsed_json,
            )
            for part in expr.split(" and ")
        )

    m_in = _COND_IN_RE.match(expr)
    if m_in:
        lhs_val = _resolve_lhs(m_in.group(1))
        raw_items = m_in.group(2)
        items = [item.strip().strip("'\"") for item in raw_items.split(",") if item.strip()]
        return str(lhs_val) in items if lhs_val is not None else False

    m_eq = _COND_EQ_RE.match(expr)
    if m_eq:
        lhs_val = _resolve_lhs(m_eq.group(1))
        op = m_eq.group(2)
        rhs_raw = (
            m_eq.group(3)
            if m_eq.group(3) is not None
            else (m_eq.group(4) if m_eq.group(4) is not None else (m_eq.group(5) or ""))
        )
        if rhs_raw.lower() in {"true", "false"} and isinstance(lhs_val, bool):
            matched = lhs_val is (rhs_raw.lower() == "true")
        elif rhs_raw.lower() == "null":
            matched = lhs_val is None
        else:
            matched = (lhs_val is not None) and (str(lhs_val) == rhs_raw)
        return matched if op == "==" else not matched

    # 纯路径存在性判断（如 $.choices[0].delta.content）
    if expr.startswith("$"):
        return bool(extract_jsonpath(parsed_json, expr))
    return False


# ----------------------------------------------------------------------
# 官方配方目录加载器
# ----------------------------------------------------------------------


def builtin_recipes_dir() -> Path:
    """定位内置官方 YAML 配方目录。"""
    return Path(__file__).resolve().parent / "recipes"


def load_recipe_file(path: Path) -> BotRecipe:
    """解析并校验单份 YAML 配方文件。"""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError(f"配方文件 {path.name} 顶层必须为 YAML 映射对象")
    return BotRecipe.model_validate(dict(raw))


class RecipeRegistry:
    """北桥声明式配方注册表（合并官方内置配方与用户自定义 YAML 目录，带文件指纹自动失效缓存）。"""

    def __init__(self, extra_dirs: Sequence[Path] | None = None) -> None:
        self._dirs: list[Path] = [builtin_recipes_dir()]
        for d in extra_dirs or ():
            if d not in self._dirs:
                self._dirs.append(d)
        self._lock = threading.RLock()
        self._cache_fingerprint: tuple[tuple[str, int, int], ...] | None = None
        self._cached_recipes: dict[str, BotRecipe] = {}

    def _compute_fingerprint(self) -> tuple[tuple[str, int, int], ...]:
        items: list[tuple[str, int, int]] = []
        for directory in self._dirs:
            if not directory.is_dir():
                continue
            for file_path in sorted(directory.iterdir(), key=lambda p: p.name):
                if file_path.is_symlink() or not file_path.is_file():
                    continue
                if file_path.suffix.lower() not in {".yaml", ".yml"}:
                    continue
                try:
                    st = file_path.stat()
                except OSError:
                    continue
                items.append((str(file_path), int(st.st_mtime_ns), int(st.st_size)))
        return tuple(items)

    def load_all(self) -> dict[str, BotRecipe]:
        """按优先级加载全部合法 YAML 配方，文件未变动时命中内存缓存。"""
        with self._lock:
            fp = self._compute_fingerprint()
            if self._cache_fingerprint == fp and self._cached_recipes:
                return dict(self._cached_recipes)
            recipes: dict[str, BotRecipe] = {}
            for path_str, _mtime, _size in fp:
                file_path = Path(path_str)
                try:
                    recipe = load_recipe_file(file_path)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("跳过损坏的北桥配方文件 %s: %s", file_path.name, exc)
                    continue
                recipes[recipe.id] = recipe
            self._cache_fingerprint = fp
            self._cached_recipes = recipes
            return dict(recipes)

    def list_sorted(self) -> list[BotRecipe]:
        """按预设优先级与名称稳定排序返回配方列表。"""
        return sorted(
            self.load_all().values(),
            key=lambda item: (item.priority, item.category, item.name),
        )

    def get(self, recipe_id: str) -> BotRecipe | None:
        clean = (recipe_id or "").strip().lower()
        if not clean:
            return None
        return self.load_all().get(clean)

    def build_catalog_payload(self, *, lang: str = "zh-CN") -> dict[str, Any]:
        """构建控制台配方市场 API 返回载荷（支持中英文动态渲染）。"""
        resolved = normalize_lang(lang, default="zh-CN")
        ordered = self.list_sorted()
        return {
            "drivers": list_driver_metadata(lang=resolved),
            "categories": list_category_labels(lang=resolved),
            "recipes": [recipe.to_catalog_dict(lang=resolved) for recipe in ordered],
        }


_DEFAULT_REGISTRY = RecipeRegistry()


def get_default_recipe_registry() -> RecipeRegistry:
    """获取共享默认北桥配方注册表。"""
    return _DEFAULT_REGISTRY


__all__ = [
    "BotRecipe",
    "CATEGORY_LABELS",
    "DRIVER_METADATA",
    "DriverId",
    "RecipeCategory",
    "RecipeDiscovery",
    "RecipeField",
    "RecipeRegistry",
    "RecipeRequestSpec",
    "RecipeStreamSpec",
    "builtin_recipes_dir",
    "eval_stream_condition",
    "extract_jsonpath",
    "get_default_recipe_registry",
    "get_driver_metadata",
    "list_category_labels",
    "list_driver_metadata",
    "load_recipe_file",
    "render_template_string",
    "render_template_value",
]
