"""适配器插件清单校验、纯标准库 SemVer 兼容区间核验与故障隔离加载器。"""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import json
import logging
import re
import sys
import threading
import types
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from jsonschema import Draft202012Validator
from jsonschema import ValidationError as JsonSchemaValidationError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .errors import AdapterError, AdapterErrorCode
from .models import BOT_ID_PATTERN, BotAdapter

_LOGGER = logging.getLogger(__name__)
_IMPORT_LOCK = threading.RLock()

_SEMVER_VERSION_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
_COMPATIBLE_HUB_RE = re.compile(
    r"^(>=|<=|>|<|==|~=|!=)\s*\d+\.\d+\.\d+"
    r"(?:\s*,\s*(>=|<=|>|<|==|~=|!=)\s*\d+\.\d+\.\d+)*$"
)
_COMPARATOR_TOKEN_RE = re.compile(r"^\s*(>=|<=|>|<|==|~=|!=)\s*(\d+)\.(\d+)\.(\d+)\s*$")
_ENTRYPOINT_PATTERN = r"^[a-zA-Z_][a-zA-Z0-9_.]*:[a-zA-Z_][a-zA-Z0-9_]*$"

_NON_RUNTIME_DIRS: frozenset[str] = frozenset(
    {"tests", "test", "docs", "examples", "build", "dist"}
)
_CORE_SHARED_DEPENDENCIES: frozenset[str] = frozenset(
    {
        "botbod_adapter_sdk",
        "adapters",
        "pydantic",
        "pydantic_core",
        "httpx",
        "httpcore",
        "anyio",
        "jsonschema",
        "certifi",
        "idna",
        "sniffio",
        "h11",
        "typing_extensions",
        "annotated_types",
        "rpds",
        "referencing",
        "attrs",
    }
)
_PROTECTED_TOP_MODULES: frozenset[str] = (
    frozenset(sys.stdlib_module_names) | _CORE_SHARED_DEPENDENCIES
)

MANIFEST_JSON_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://botbod.dev/spec/adapter-abi/v1/manifest.schema.json",
    "title": "Adapter-ABI/1.0 插件清单契约",
    "type": "object",
    "required": [
        "id",
        "display_name",
        "version",
        "maturity",
        "compatible_hub",
        "capabilities",
    ],
    "properties": {
        "schema_version": {"const": "1.0"},
        "id": {"type": "string", "pattern": BOT_ID_PATTERN},
        "display_name": {"type": "string", "minLength": 1, "maxLength": 64},
        "version": {
            "type": "string",
            "pattern": (
                r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
                r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
                r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
            ),
        },
        "maturity": {
            "type": "string",
            "enum": ["native", "companion-sdk", "bridge-hybrid", "experimental"],
        },
        "compatible_hub": {
            "type": "string",
            "pattern": (
                r"^(>=|<=|>|<|==|~=|!=)\s*\d+\.\d+\.\d+"
                r"(?:\s*,\s*(>=|<=|>|<|==|~=|!=)\s*\d+\.\d+\.\d+)*$"
            ),
        },
        "capabilities": {
            "type": "object",
            "required": [
                "async_task",
                "realtime_voice",
                "outbound_mcp",
                "approval_native",
            ],
            "properties": {
                "async_task": {"type": "boolean"},
                "realtime_voice": {"type": "boolean"},
                "outbound_mcp": {"type": "boolean"},
                "approval_native": {"type": "boolean"},
            },
            "additionalProperties": {"type": "boolean"},
        },
        "description": {"type": "string", "minLength": 1, "maxLength": 512},
        "entrypoint": {"type": "string", "pattern": _ENTRYPOINT_PATTERN},
        "config_schema": {
            "type": "object",
            "properties": {
                "type": {"const": "object"},
                "properties": {"type": "object"},
                "required": {"type": "array", "items": {"type": "string"}},
            },
            "additionalProperties": True,
        },
        "author": {"type": "string", "minLength": 1, "maxLength": 128},
        "license": {"type": "string", "minLength": 1, "maxLength": 64},
    },
    "additionalProperties": False,
}


class AdapterMaturity(StrEnum):
    """适配器成熟度分级枚举。"""

    NATIVE = "native"
    COMPANION_SDK = "companion-sdk"
    BRIDGE_HYBRID = "bridge-hybrid"
    EXPERIMENTAL = "experimental"


class AdapterCapabilities(BaseModel):
    """适配器能力声明模型，支持附加布尔扩展键。"""

    model_config = ConfigDict(extra="allow")

    async_task: bool
    realtime_voice: bool
    outbound_mcp: bool
    approval_native: bool

    @model_validator(mode="after")
    def _validate_extra_booleans(self) -> AdapterCapabilities:
        if self.model_extra:
            for key, value in self.model_extra.items():
                if not isinstance(value, bool):
                    raise ValueError(f"扩展能力字段 {key} 必须为布尔值")
        return self


class AdapterManifest(BaseModel):
    """严格对齐 manifest.schema.json 的插件清单模型。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    id: str = Field(pattern=BOT_ID_PATTERN)
    display_name: str = Field(min_length=1, max_length=64)
    version: str = Field(pattern=_SEMVER_VERSION_RE.pattern)
    maturity: AdapterMaturity
    compatible_hub: str = Field(pattern=_COMPATIBLE_HUB_RE.pattern)
    capabilities: AdapterCapabilities
    description: str | None = Field(default=None, min_length=1, max_length=512)
    entrypoint: str | None = Field(default=None, pattern=_ENTRYPOINT_PATTERN)
    config_schema: dict[str, Any] | None = None
    author: str | None = Field(default=None, min_length=1, max_length=128)
    license: str | None = Field(default=None, min_length=1, max_length=64)

    def to_abi_dict(self) -> dict[str, Any]:
        """导出符合 manifest.schema.json 的清单字典。"""
        return self.model_dump(mode="json", exclude_none=True)


class AdapterDiscoveryIssue(BaseModel):
    """单个受损或不兼容插件的隔离告警记录。"""

    model_config = ConfigDict(extra="forbid")

    adapter_dir: str
    manifest_path: str
    error_code: str
    reason: str


class DiscoveredAdapter(BaseModel):
    """已通过清单与版本核验的适配器发现条目。"""

    model_config = ConfigDict(extra="forbid")

    manifest: AdapterManifest
    adapter_dir: Path
    manifest_path: Path


class DiscoveryResult(BaseModel):
    """插件目录扫描聚合结果。"""

    model_config = ConfigDict(extra="forbid")

    valid: list[DiscoveredAdapter] = Field(default_factory=list)
    skipped: list[AdapterDiscoveryIssue] = Field(default_factory=list)


class LoadedAdapter(BaseModel):
    """已完成入口类加载的适配器条目。"""

    model_config = ConfigDict(extra="forbid")

    manifest: AdapterManifest
    adapter_dir: Path
    adapter_cls: type[BotAdapter]


class LoadAdaptersResult(BaseModel):
    """插件批量加载聚合结果。"""

    model_config = ConfigDict(extra="forbid")

    loaded: list[LoadedAdapter] = Field(default_factory=list)
    skipped: list[AdapterDiscoveryIssue] = Field(default_factory=list)


def _parse_semver_version(version_str: str) -> tuple[tuple[int, int, int], bool, tuple[Any, ...]]:
    """使用纯标准库解析 SemVer 版本字符串，返回核心三元组与预发布比较键。"""
    if not isinstance(version_str, str):
        raise AdapterError(AdapterErrorCode.PROTOCOL_ERROR, "hub_version 必须为字符串")
    match = _SEMVER_VERSION_RE.match(version_str.strip())
    if not match:
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            f"非法的语义化版本号: {version_str!r}",
        )
    major = int(match.group(1))
    minor = int(match.group(2))
    patch = int(match.group(3))
    pre_raw = match.group(4)
    if pre_raw is None:
        return (major, minor, patch), False, ()
    pre_parts: list[tuple[int, int | str]] = []
    for ident in pre_raw.split("."):
        if ident.isdigit():
            pre_parts.append((0, int(ident)))
        else:
            pre_parts.append((1, ident))
    return (major, minor, patch), True, tuple(pre_parts)


def _compare_semver_with_triplet(
    hub_parsed: tuple[tuple[int, int, int], bool, tuple[Any, ...]],
    target: tuple[int, int, int],
) -> int:
    """比较已解析的 SemVer 版本与目标三元组，返回 -1 / 0 / 1。"""
    hub_core, hub_is_pre, _ = hub_parsed
    if hub_core < target:
        return -1
    if hub_core > target:
        return 1
    if hub_is_pre:
        # 根据 SemVer 规范，相同核心版本的预发布版低于正式版
        return -1
    return 0


def parse_compatible_hub_spec(compatible_hub: str) -> list[tuple[str, tuple[int, int, int]]]:
    """解析逗号分隔的 compatible_hub 版本区间表达式，纯标准库实现。"""
    if not isinstance(compatible_hub, str) or not _COMPATIBLE_HUB_RE.match(compatible_hub.strip()):
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            f"非法的 compatible_hub 版本区间表达式: {compatible_hub!r}",
        )
    comparators: list[tuple[str, tuple[int, int, int]]] = []
    for raw_part in compatible_hub.split(","):
        token_match = _COMPARATOR_TOKEN_RE.match(raw_part)
        if not token_match:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                f"无法解析的版本比较器: {raw_part!r}",
            )
        op = token_match.group(1)
        ver_tuple = (
            int(token_match.group(2)),
            int(token_match.group(3)),
            int(token_match.group(4)),
        )
        comparators.append((op, ver_tuple))
    return comparators


def is_hub_compatible(compatible_hub: str, hub_version: str) -> bool:
    """判断给定中枢版本是否满足插件声明的 compatible_hub 版本区间。"""
    hub_parsed = _parse_semver_version(hub_version)
    comparators = parse_compatible_hub_spec(compatible_hub)

    for op, target in comparators:
        cmp_val = _compare_semver_with_triplet(hub_parsed, target)
        if op == ">=":
            ok = cmp_val >= 0
        elif op == "<=":
            ok = cmp_val <= 0
        elif op == ">":
            ok = cmp_val > 0
        elif op == "<":
            ok = cmp_val < 0
        elif op == "==":
            ok = cmp_val == 0
        elif op == "!=":
            ok = cmp_val != 0
        elif op == "~=":
            # 兼容释放语义：对于 X.Y.Z 必须 >= X.Y.Z 且严格属于同一 X.Y 系列
            # （排除 X.(Y+1).0 及其全部预发布版）
            hub_core = hub_parsed[0]
            ok = cmp_val >= 0 and hub_core[0] == target[0] and hub_core[1] == target[1]
        else:  # pragma: no cover
            raise AdapterError(AdapterErrorCode.PROTOCOL_ERROR, f"不支持的比较符: {op}")
        if not ok:
            return False
    return True


def validate_manifest_data(
    data: Mapping[str, Any],
    *,
    schema: Mapping[str, Any] | None = None,
) -> AdapterManifest:
    """使用 JSON Schema (Draft 2020-12) 与 Pydantic 双重校验插件清单数据。"""
    if not isinstance(data, Mapping):
        raise AdapterError(AdapterErrorCode.PROTOCOL_ERROR, "插件清单必须为 JSON 对象")

    active_schema = dict(schema) if schema is not None else MANIFEST_JSON_SCHEMA
    try:
        Draft202012Validator(active_schema).validate(dict(data))
        return AdapterManifest.model_validate(dict(data))
    except (JsonSchemaValidationError, ValidationError) as exc:
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            f"插件清单校验失败: {exc}",
            cause=exc,
        ) from exc


def load_manifest_file(
    manifest_path: Path,
    *,
    schema: Mapping[str, Any] | None = None,
) -> AdapterManifest:
    """读取并校验单个 manifest.json 文件。"""
    try:
        raw_text = manifest_path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            f"读取或解析清单文件失败 ({manifest_path.name}): {exc}",
            cause=exc,
        ) from exc
    return validate_manifest_data(data, schema=schema)


def discover_adapters(
    adapters_root: Path,
    *,
    hub_version: str = "0.1.0",
    schema: Mapping[str, Any] | None = None,
) -> DiscoveryResult:
    """扫描 adapters/*/manifest.json，隔离跳过损坏或不兼容插件。"""
    # 先校验 hub_version 本身合法性
    _parse_semver_version(hub_version)

    result = DiscoveryResult()
    if not adapters_root.is_dir():
        return result

    for entry in sorted(adapters_root.iterdir(), key=lambda p: p.name):
        if not entry.is_dir():
            continue
        if entry.name.startswith("_") or entry.name.startswith("."):
            continue

        manifest_path = entry / "manifest.json"
        if not manifest_path.is_file():
            issue = AdapterDiscoveryIssue(
                adapter_dir=str(entry),
                manifest_path=str(manifest_path),
                error_code="MANIFEST_MISSING",
                reason="目录缺少 manifest.json 文件",
            )
            _LOGGER.warning("跳过无效适配器目录 %s: %s", entry.name, issue.reason)
            result.skipped.append(issue)
            continue

        try:
            raw_text = manifest_path.read_text(encoding="utf-8")
            raw_data = json.loads(raw_text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            issue = AdapterDiscoveryIssue(
                adapter_dir=str(entry),
                manifest_path=str(manifest_path),
                error_code="MANIFEST_JSON_INVALID",
                reason=f"manifest.json 解析失败: {exc}",
            )
            _LOGGER.warning("隔离跳过语法损坏的适配器 %s: %s", entry.name, issue.reason)
            result.skipped.append(issue)
            continue

        try:
            manifest = validate_manifest_data(raw_data, schema=schema)
        except AdapterError as exc:
            issue = AdapterDiscoveryIssue(
                adapter_dir=str(entry),
                manifest_path=str(manifest_path),
                error_code="MANIFEST_SCHEMA_INVALID",
                reason=exc.message,
            )
            _LOGGER.warning("隔离跳过清单契约非法适配器 %s: %s", entry.name, issue.reason)
            result.skipped.append(issue)
            continue

        try:
            compatible = is_hub_compatible(manifest.compatible_hub, hub_version)
        except AdapterError as exc:
            issue = AdapterDiscoveryIssue(
                adapter_dir=str(entry),
                manifest_path=str(manifest_path),
                error_code="HUB_VERSION_SPEC_INVALID",
                reason=exc.message,
            )
            _LOGGER.warning("隔离跳过版本区间非法适配器 %s: %s", entry.name, issue.reason)
            result.skipped.append(issue)
            continue

        if not compatible:
            issue = AdapterDiscoveryIssue(
                adapter_dir=str(entry),
                manifest_path=str(manifest_path),
                error_code="HUB_VERSION_INCOMPATIBLE",
                reason=(
                    f"插件 {manifest.id} 要求中枢版本 {manifest.compatible_hub}，"
                    f"与当前版本 {hub_version} 不兼容"
                ),
            )
            _LOGGER.warning("隔离跳过版本不兼容适配器 %s: %s", entry.name, issue.reason)
            result.skipped.append(issue)
            continue

        result.valid.append(
            DiscoveredAdapter(
                manifest=manifest,
                adapter_dir=entry,
                manifest_path=manifest_path,
            )
        )

    return result


def _scan_local_top_names(
    search_roots: list[Path],
    *,
    adapter_dir: Path | None = None,
    entry_top_pkg: str | None = None,
) -> set[str]:
    """扫描插件搜索根目录下的全部顶层模块文件及顶层包目录（含 PEP 420 命名空间包）。"""
    names: set[str] = set()
    resolved_roots = {root.resolve() for root in search_roots}
    resolved_adapter_dir = adapter_dir.resolve() if adapter_dir is not None else None
    for root in search_roots:
        if not root.is_dir():
            continue
        is_non_src_root = (
            resolved_adapter_dir is not None and root.resolve() == resolved_adapter_dir
        )
        try:
            children = list(root.iterdir())
        except OSError:
            continue
        for child in children:
            if child.name.startswith(".") or child.name == "__pycache__":
                continue
            if child.is_file():
                if (
                    child.suffix == ".py"
                    and child.stem != "__init__"
                    and child.stem.isidentifier()
                ):
                    names.add(child.stem)
            elif child.is_dir():
                with contextlib.suppress(OSError):
                    if child.resolve() in resolved_roots:
                        # 避免将 adapter_dir/src 搜索根自身误当作 PEP 420 命名空间包
                        continue
                if (
                    is_non_src_root
                    and child.name in _NON_RUNTIME_DIRS
                    and child.name != entry_top_pkg
                ):
                    # 跳过插件根目录下非运行期测试与文档目录，防止无冲突时误暂存全局包
                    continue
                if child.name.isidentifier():
                    names.add(child.name)
    return names


def _path_in_roots(path_like: Any, search_roots: list[Path]) -> bool:
    """判断给定文件系统路径是否归属于当前插件搜索根目录树内。"""
    if not isinstance(path_like, (str, Path)):
        return False
    try:
        resolved = Path(path_like).resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    return any(resolved == root or resolved.is_relative_to(root) for root in search_roots)


def _module_belongs_to_roots(mod_obj: Any, search_roots: list[Path]) -> bool:
    """判断已加载模块对象（含 PEP 420 命名空间包）是否完全归属于当前搜索根目录。"""
    if mod_obj is None or not search_roots:
        return False
    mod_file = getattr(mod_obj, "__file__", None)
    if mod_file is not None and _path_in_roots(mod_file, search_roots):
        return True
    mod_path = getattr(mod_obj, "__path__", None)
    if mod_path is not None:
        try:
            path_entries = list(mod_path)
        except TypeError:
            path_entries = []
        if path_entries and all(_path_in_roots(entry, search_roots) for entry in path_entries):
            return True
    return False


def _remove_added_sys_paths(added_paths: list[str]) -> None:
    """精准回滚本次临时注入到 sys.path 的路径。"""
    for path_str in added_paths:
        with contextlib.suppress(ValueError):
            sys.path.remove(path_str)


def _rebind_class_module(
    cls_obj: type[Any],
    orig_name: str,
    isolated_name: str,
    visited: set[int],
) -> None:
    """递归更新模块内自定义类及其嵌套类的 __module__（仅限本模块类且防环）。"""
    obj_id = id(cls_obj)
    if obj_id in visited:
        return
    visited.add(obj_id)
    if getattr(cls_obj, "__module__", None) != orig_name:
        return
    with contextlib.suppress(AttributeError, TypeError):
        cls_obj.__module__ = isolated_name
    for attr_val in vars(cls_obj).values():
        if isinstance(attr_val, type):
            _rebind_class_module(attr_val, orig_name, isolated_name, visited)


def _ensure_namespace_parent(parent_name: str) -> types.ModuleType:
    """确保隔离命名空间树中的父包条目存在于 sys.modules 且可支持子模块解析。"""
    existing = sys.modules.get(parent_name)
    if existing is not None:
        if not hasattr(existing, "__path__"):
            with contextlib.suppress(AttributeError, TypeError):
                existing.__path__ = []
        return existing
    pkg_mod = types.ModuleType(parent_name)
    pkg_mod.__path__ = []
    pkg_mod.__package__ = parent_name
    sys.modules[parent_name] = pkg_mod
    if "." in parent_name:
        grandparent_name, child_attr = parent_name.rsplit(".", 1)
        grandparent_mod = _ensure_namespace_parent(grandparent_name)
        with contextlib.suppress(AttributeError, TypeError):
            setattr(grandparent_mod, child_attr, pkg_mod)
    return pkg_mod


def _archive_isolated_modules(
    loaded_local_modules: dict[str, Any],
    ns_prefix: str,
) -> None:
    """将验证通过的局部插件模块完整归档至隔离命名空间并同步包链与嵌套类属主。"""
    ns_root = ns_prefix.rstrip(".")
    _ensure_namespace_parent(ns_root)

    sorted_items = sorted(
        loaded_local_modules.items(),
        key=lambda item: (item[0].count("."), item[0]),
    )
    for orig_name, mod_obj in sorted_items:
        isolated_name = f"{ns_prefix}{orig_name}"
        mod_obj.__name__ = isolated_name

        orig_pkg = getattr(mod_obj, "__package__", None)
        if isinstance(orig_pkg, str) and orig_pkg:
            mod_obj.__package__ = f"{ns_prefix}{orig_pkg}"

        spec = getattr(mod_obj, "__spec__", None)
        if spec is not None:
            with contextlib.suppress(AttributeError, TypeError):
                spec.name = isolated_name

        visited_classes: set[int] = set()
        for obj in list(mod_obj.__dict__.values()):
            if isinstance(obj, type):
                _rebind_class_module(obj, orig_name, isolated_name, visited_classes)

        sys.modules[isolated_name] = mod_obj
        parent_name, child_attr = isolated_name.rsplit(".", 1)
        parent_mod = _ensure_namespace_parent(parent_name)
        with contextlib.suppress(AttributeError, TypeError):
            setattr(parent_mod, child_attr, mod_obj)

    # 补齐同隔离命名空间下既有子模块在父包上的属性挂载
    for mod_key, mod_obj in list(sys.modules.items()):
        if mod_key.startswith(ns_prefix) and "." in mod_key:
            parent_name, child_attr = mod_key.rsplit(".", 1)
            parent_mod = sys.modules.get(parent_name)
            if parent_mod is not None and not hasattr(parent_mod, child_attr):
                with contextlib.suppress(AttributeError, TypeError):
                    setattr(parent_mod, child_attr, mod_obj)


def _validate_adapter_class(
    target: Any,
    entrypoint: str,
    class_name: str,
) -> type[BotAdapter]:
    """校验入口对象为完整实现抽象方法的 BotAdapter 子类。"""
    if not isinstance(target, type) or not issubclass(target, BotAdapter):
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            f"入口 {entrypoint} 不是 BotAdapter 的子类",
        )
    if getattr(target, "__abstractmethods__", None):
        missing = sorted(target.__abstractmethods__)
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            f"适配器类 {class_name} 未实现抽象方法: {', '.join(missing)}",
        )
    return target


def load_adapter_entrypoint(
    manifest: AdapterManifest,
    *,
    adapter_dir: Path | None = None,
) -> type[BotAdapter]:
    """根据 manifest.entrypoint 动态加载并验证 BotAdapter 子类（按需隔离防串台）。"""
    if not manifest.entrypoint:
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            f"适配器 {manifest.id} 未声明 entrypoint",
        )
    if ":" not in manifest.entrypoint:
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            f"适配器 {manifest.id} 的 entrypoint 格式非法: {manifest.entrypoint}",
        )
    module_name, class_name = manifest.entrypoint.split(":", 1)
    with _IMPORT_LOCK:
        return _load_adapter_entrypoint_locked(
            manifest,
            module_name=module_name,
            class_name=class_name,
            adapter_dir=adapter_dir,
        )


def _load_adapter_entrypoint_locked(
    manifest: AdapterManifest,
    *,
    module_name: str,
    class_name: str,
    adapter_dir: Path | None,
) -> type[BotAdapter]:
    """在模块导入锁保护下执行动态入口加载与隔离事务。"""
    top_pkg = module_name.split(".", 1)[0]

    search_roots: list[Path] = []
    if adapter_dir is not None:
        search_roots = [
            candidate.resolve()
            for candidate in (adapter_dir / "src", adapter_dir)
            if candidate.is_dir()
        ]

    scanned_top_names = (
        _scan_local_top_names(
            search_roots,
            adapter_dir=adapter_dir,
            entry_top_pkg=top_pkg,
        )
        if search_roots
        else set()
    )
    is_local = adapter_dir is not None and bool(search_roots) and top_pkg in scanned_top_names

    if is_local:
        assert adapter_dir is not None
        local_top_names = scanned_top_names | {top_pkg}
        dir_hash = hashlib.sha256(str(adapter_dir.resolve()).encode("utf-8")).hexdigest()[:16]
        ns_prefix = f"_botbod_adapter_ns_{dir_hash}."

        # 1. 若该目录此前因冲突已归档于隔离命名空间，直接复用
        cached_isolated = sys.modules.get(f"{ns_prefix}{module_name}")
        if cached_isolated is not None:
            try:
                target = getattr(cached_isolated, class_name)
            except Exception as exc:
                raise AdapterError(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    f"加载适配器 {manifest.id} 入口 {manifest.entrypoint} 失败: {exc}",
                    cause=exc,
                ) from exc
            return _validate_adapter_class(target, manifest.entrypoint, class_name)

        # 2. 同源模块复用：已存在于 sys.modules 且确认归属于当前插件目录树时直接复用
        existing_global = sys.modules.get(module_name)
        if existing_global is not None and _module_belongs_to_roots(
            existing_global, search_roots
        ):
            try:
                target = getattr(existing_global, class_name)
            except Exception as exc:
                raise AdapterError(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    f"加载适配器 {manifest.id} 入口 {manifest.entrypoint} 失败: {exc}",
                    cause=exc,
                ) from exc
            return _validate_adapter_class(target, manifest.entrypoint, class_name)

        # 3. 保护尚未加载的 Python 标准库与核心公共依赖：
        #    对于非入口的局部同名闲置文件，先从纯净标准路径预导入，防止被局部文件劫持
        protected_idle_names = (local_top_names & _PROTECTED_TOP_MODULES) - {top_pkg}
        if protected_idle_names:
            missing_protected = [
                prot_name for prot_name in protected_idle_names if prot_name not in sys.modules
            ]
            if missing_protected:
                search_root_strs = {str(root) for root in search_roots}
                saved_sys_path = list(sys.path)
                sys.path[:] = [
                    p
                    for p in saved_sys_path
                    if p not in search_root_strs
                    and not _path_in_roots(p or ".", search_roots)
                ]
                try:
                    importlib.invalidate_caches()
                    for prot_name in sorted(missing_protected):
                        with contextlib.suppress(Exception):
                            importlib.import_module(prot_name)
                finally:
                    sys.path[:] = saved_sys_path

        # 4. 收集同源已归档命名空间下的兄弟模块（用于多入口协同复用同一父包）
        archived_siblings: dict[str, Any] = {}
        for mod_key, mod_obj in list(sys.modules.items()):
            if mod_key.startswith(ns_prefix):
                orig_mod_name = mod_key[len(ns_prefix) :]
                if orig_mod_name:
                    archived_siblings[orig_mod_name] = mod_obj

        effective_local_top_names = local_top_names - _PROTECTED_TOP_MODULES
        archived_top_names = {
            orig_key.split(".", 1)[0] for orig_key in archived_siblings
        } - _PROTECTED_TOP_MODULES
        conflict_scan_names = effective_local_top_names | archived_top_names

        # 5. 精确冲突检测与事务暂存：先在完整 sys.modules 上只读收集待暂存键，再由子及父统一弹出
        keys_to_stash: list[str] = []
        for mod_key, existing_mod in list(sys.modules.items()):
            mod_top = mod_key.split(".", 1)[0]
            if mod_top in _PROTECTED_TOP_MODULES:
                continue
            if mod_top in conflict_scan_names and not _module_belongs_to_roots(
                existing_mod, search_roots
            ):
                keys_to_stash.append(mod_key)

        stashed_modules: dict[str, Any] = {}
        for mod_key in sorted(keys_to_stash, key=lambda key: (-key.count("."), key)):
            stashed_modules[mod_key] = sys.modules.pop(mod_key)

        def _restore_stashed_modules() -> None:
            for stash_key in sorted(stashed_modules, key=lambda key: (key.count("."), key)):
                sys.modules[stash_key] = stashed_modules[stash_key]

        # 6. 在事务加载窗口将同源已归档模块临时映射回原名，确保多入口共享同一父包对象
        archived_saved_meta: list[tuple[str, Any, Any, Any, Any, Any]] = []
        for orig_mod_name, mod_obj in sorted(
            archived_siblings.items(), key=lambda item: (item[0].count("."), item[0])
        ):
            prev_name = getattr(mod_obj, "__name__", None)
            prev_pkg = getattr(mod_obj, "__package__", None)
            spec = getattr(mod_obj, "__spec__", None)
            prev_spec_name = getattr(spec, "name", None) if spec is not None else None
            archived_saved_meta.append(
                (orig_mod_name, mod_obj, prev_name, prev_pkg, spec, prev_spec_name)
            )
            with contextlib.suppress(AttributeError, TypeError):
                mod_obj.__name__ = orig_mod_name
            if isinstance(prev_pkg, str) and prev_pkg.startswith(ns_prefix):
                with contextlib.suppress(AttributeError, TypeError):
                    mod_obj.__package__ = prev_pkg[len(ns_prefix) :]
            if (
                spec is not None
                and isinstance(prev_spec_name, str)
                and prev_spec_name.startswith(ns_prefix)
            ):
                with contextlib.suppress(AttributeError, TypeError):
                    spec.name = prev_spec_name[len(ns_prefix) :]
            sys.modules[orig_mod_name] = mod_obj

        pre_import_keys = set(sys.modules.keys())
        added_paths: list[str] = []
        for root in reversed(search_roots):
            root_str = str(root)
            if root_str not in sys.path:
                sys.path.insert(0, root_str)
                added_paths.append(root_str)

        validated_target: type[BotAdapter] | None = None
        try:
            importlib.invalidate_caches()
            module = importlib.import_module(module_name)
            target = getattr(module, class_name)
            validated_target = _validate_adapter_class(target, manifest.entrypoint, class_name)
        except AdapterError:
            raise
        except Exception as exc:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                f"加载适配器 {manifest.id} 入口 {manifest.entrypoint} 失败: {exc}",
                cause=exc,
            ) from exc
        finally:
            new_keys = set(sys.modules.keys()) - pre_import_keys
            local_new_keys: list[str] = []
            for mod_key in new_keys:
                mod_obj = sys.modules.get(mod_key)
                if mod_obj is None:
                    continue
                mod_top = mod_key.split(".", 1)[0]
                if _module_belongs_to_roots(mod_obj, search_roots) or (
                    mod_top in effective_local_top_names
                    and mod_top not in _PROTECTED_TOP_MODULES
                ):
                    local_new_keys.append(mod_key)

            # 先撤销同源已归档模块的临时原名映射，还原其隔离态元数据
            for (
                orig_mod_name,
                mod_obj,
                prev_name,
                prev_pkg,
                spec,
                prev_spec_name,
            ) in reversed(archived_saved_meta):
                if sys.modules.get(orig_mod_name) is mod_obj:
                    sys.modules.pop(orig_mod_name, None)
                with contextlib.suppress(AttributeError, TypeError):
                    if prev_name is not None:
                        mod_obj.__name__ = prev_name
                    mod_obj.__package__ = prev_pkg
                if spec is not None and prev_spec_name is not None:
                    with contextlib.suppress(AttributeError, TypeError):
                        spec.name = prev_spec_name

            if validated_target is None:
                # 导入或子类校验失败：全范围差集按由子及父顺序弹出局部模块并恢复冲突模块
                for mod_key in sorted(
                    local_new_keys, key=lambda key: (-key.count("."), key)
                ):
                    failed_mod = sys.modules.pop(mod_key, None)
                    if failed_mod is not None and "." in mod_key:
                        parent_orig, child_attr = mod_key.rsplit(".", 1)
                        archived_parent = archived_siblings.get(parent_orig)
                        if (
                            archived_parent is not None
                            and getattr(archived_parent, child_attr, None) is failed_mod
                        ):
                            with contextlib.suppress(AttributeError):
                                delattr(archived_parent, child_attr)
                _restore_stashed_modules()
            else:
                loaded_top_names = {mod_key.split(".", 1)[0] for mod_key in local_new_keys}
                stashed_top_names = {mod_key.split(".", 1)[0] for mod_key in stashed_modules}
                has_real_conflict = bool(loaded_top_names & stashed_top_names)
                if has_real_conflict or archived_siblings:
                    # 存在实际同名冲突或协同已归档隔离态：归档至隔离命名空间并还原冲突模块
                    loaded_local_modules = {
                        mod_key: sys.modules.pop(mod_key)
                        for mod_key in sorted(
                            local_new_keys, key=lambda key: (-key.count("."), key)
                        )
                        if mod_key in sys.modules
                    }
                    _restore_stashed_modules()
                    if loaded_local_modules:
                        _archive_isolated_modules(loaded_local_modules, ns_prefix)
                elif stashed_modules:
                    # 无实际冲突交集：保留在原名，仅还原暂存的无关外部模块
                    _restore_stashed_modules()
            _remove_added_sys_paths(added_paths)

        assert validated_target is not None
        return validated_target

    added_paths = []
    for root in reversed(search_roots):
        root_str = str(root)
        if root_str not in sys.path:
            sys.path.insert(0, root_str)
            added_paths.append(root_str)
    try:
        importlib.invalidate_caches()
        module = importlib.import_module(module_name)
        target = getattr(module, class_name)
    except Exception as exc:
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            f"加载适配器 {manifest.id} 入口 {manifest.entrypoint} 失败: {exc}",
            cause=exc,
        ) from exc
    finally:
        _remove_added_sys_paths(added_paths)

    return _validate_adapter_class(target, manifest.entrypoint, class_name)


def load_adapters(
    adapters_root: Path,
    *,
    hub_version: str = "0.1.0",
    require_entrypoint: bool = True,
    schema: Mapping[str, Any] | None = None,
) -> LoadAdaptersResult:
    """发现并隔离加载全部合法适配器入口类，单插件故障绝不影响其余插件。"""
    discovery = discover_adapters(adapters_root, hub_version=hub_version, schema=schema)
    result = LoadAdaptersResult(skipped=list(discovery.skipped))

    for item in discovery.valid:
        if not item.manifest.entrypoint:
            if require_entrypoint:
                issue = AdapterDiscoveryIssue(
                    adapter_dir=str(item.adapter_dir),
                    manifest_path=str(item.manifest_path),
                    error_code="ENTRYPOINT_MISSING",
                    reason=f"插件 {item.manifest.id} 缺少 entrypoint 配置",
                )
                _LOGGER.warning("跳过无入口适配器 %s: %s", item.manifest.id, issue.reason)
                result.skipped.append(issue)
            continue

        try:
            adapter_cls = load_adapter_entrypoint(item.manifest, adapter_dir=item.adapter_dir)
        except AdapterError as exc:
            issue = AdapterDiscoveryIssue(
                adapter_dir=str(item.adapter_dir),
                manifest_path=str(item.manifest_path),
                error_code="ENTRYPOINT_LOAD_FAILED",
                reason=exc.message,
            )
            _LOGGER.warning("隔离跳过入口加载失败适配器 %s: %s", item.manifest.id, issue.reason)
            result.skipped.append(issue)
            continue

        result.loaded.append(
            LoadedAdapter(
                manifest=item.manifest,
                adapter_dir=item.adapter_dir,
                adapter_cls=adapter_cls,
            )
        )

    return result


__all__ = [
    "AdapterCapabilities",
    "AdapterDiscoveryIssue",
    "AdapterManifest",
    "AdapterMaturity",
    "DiscoveredAdapter",
    "DiscoveryResult",
    "LoadAdaptersResult",
    "LoadedAdapter",
    "MANIFEST_JSON_SCHEMA",
    "discover_adapters",
    "is_hub_compatible",
    "load_adapter_entrypoint",
    "load_adapters",
    "load_manifest_file",
    "parse_compatible_hub_spec",
    "validate_manifest_data",
]
