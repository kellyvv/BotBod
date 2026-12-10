"""manifest.json 校验、纯标准库 SemVer 区间匹配与故障隔离加载测试。"""

from __future__ import annotations

import inspect
import json
import logging
import subprocess
import sys
import types
from pathlib import Path
from typing import Any, get_type_hints

import pytest
from jsonschema import Draft202012Validator

from adapters._sdk import (
    AdapterError,
    AdapterErrorCode,
    discover_adapters,
    is_hub_compatible,
    load_adapter_entrypoint,
    load_adapters,
    load_manifest_file,
    validate_manifest_data,
)


def _cleanup_test_modules(*prefixes: str) -> None:
    """清理测试期间加载到 sys.modules 中的临时插件模块与隔离命名空间。"""
    for key in list(sys.modules.keys()):
        if key.startswith("_botbod_adapter_ns_"):
            sys.modules.pop(key, None)
            continue
        for prefix in prefixes:
            if key == prefix or key.startswith(f"{prefix}."):
                sys.modules.pop(key, None)
                break


def test_manifest_schema_matches_spec_and_vectors(
    spec_v1_dir: Path,
    abi_vectors: dict[str, Any],
) -> None:
    spec_schema = json.loads((spec_v1_dir / "manifest.schema.json").read_text(encoding="utf-8"))
    spec_validator = Draft202012Validator(spec_schema)

    for raw_valid in abi_vectors["valid_manifests"]:
        manifest = validate_manifest_data(raw_valid)
        dumped = manifest.to_abi_dict()
        spec_validator.validate(dumped)

    for bad_case in abi_vectors["invalid_manifests"]:
        with pytest.raises(AdapterError) as exc_info:
            validate_manifest_data(bad_case["data"])
        assert exc_info.value.code == AdapterErrorCode.PROTOCOL_ERROR


def test_pure_stdlib_compatible_hub_semver_matcher() -> None:
    assert is_hub_compatible(">=0.1.0,<0.2.0", "0.1.0") is True
    assert is_hub_compatible(">=0.1.0,<0.2.0", "0.1.9") is True
    assert is_hub_compatible(">=0.1.0,<0.2.0", "0.2.0") is False
    assert is_hub_compatible(">=0.1.0,<0.2.0", "0.0.9") is False
    assert is_hub_compatible("~=0.1.2", "0.1.2") is True
    assert is_hub_compatible("~=0.1.2", "0.1.8") is True
    assert is_hub_compatible("~=0.1.2", "0.1.1") is False
    assert is_hub_compatible("~=0.1.2", "0.2.0") is False
    assert is_hub_compatible("==0.1.0", "0.1.0") is True
    assert is_hub_compatible("!=0.1.5,>=0.1.0", "0.1.5") is False
    assert is_hub_compatible("!=0.1.5,>=0.1.0", "0.1.6") is True
    # 预发布版本号按 SemVer 小于同核正式版
    assert is_hub_compatible(">=0.1.0", "0.1.0-alpha.1") is False
    assert is_hub_compatible(">=0.1.0,<0.2.0", "0.1.5-rc.1") is True
    # ~= 兼容释放必须严格限制在同一 X.Y 系列，拒绝下一系列预发布版
    assert is_hub_compatible("~=0.1.0", "0.1.0") is True
    assert is_hub_compatible("~=0.1.0", "0.1.5-rc.1") is True
    assert is_hub_compatible("~=0.1.0", "0.1.0-alpha.1") is False
    assert is_hub_compatible("~=0.1.0", "0.2.0-alpha.1") is False
    assert is_hub_compatible("~=1.2.3", "1.3.0-beta.1") is False

    with pytest.raises(AdapterError):
        is_hub_compatible("invalid-spec", "0.1.0")
    with pytest.raises(AdapterError):
        is_hub_compatible(">=0.1.0", "not-a-version")


def test_discover_and_load_adapters_isolates_broken_and_incompatible(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 1. 下划线私有目录（例如 _sdk）必须被跳过
    (tmp_path / "_sdk").mkdir()
    (tmp_path / "_sdk" / "manifest.json").write_text("{not-json", encoding="utf-8")

    # 2. 合法插件并附带可加载入口
    good_dir = tmp_path / "good-bot"
    (good_dir / "src" / "good_bot_pkg").mkdir(parents=True)
    (good_dir / "src" / "good_bot_pkg" / "__init__.py").write_text(
        """
from botbod_adapter_sdk import (
    ApprovalAck,
    ApprovalDecisionInput,
    BotAdapter,
    CancelAck,
    CancelFinalState,
    DispatchAck,
    DispatchTaskStatus,
    EventSink,
    HealthState,
    HealthStatus,
    TurnContext,
)

class GoodBotAdapter(BotAdapter):
    async def health_check(self) -> HealthStatus:
        return HealthStatus(healthy=True, status=HealthState.OK, latency_ms=1.0, detail="ok")
    async def dispatch_turn(self, turn_ctx: TurnContext) -> DispatchAck:
        return DispatchAck(
            accepted=True, task_id="t1", status=DispatchTaskStatus.QUEUED, accepted_at_ms=1
        )
    async def cancel_task(self, task_id: str) -> CancelAck:
        return CancelAck(task_id=task_id, cancelled=True, final_state=CancelFinalState.CANCELLED)
    async def submit_approval(
        self, approval_id: str, decision: ApprovalDecisionInput
    ) -> ApprovalAck:
        return ApprovalAck(accepted=True, approval_id=approval_id)
    async def subscribe_events(self, sink: EventSink) -> None:
        return None
""",
        encoding="utf-8",
    )
    (good_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "id": "good-bot",
                "display_name": "Good Bot",
                "version": "0.1.0",
                "maturity": "native",
                "compatible_hub": ">=0.1.0,<0.2.0",
                "entrypoint": "good_bot_pkg:GoodBotAdapter",
                "capabilities": {
                    "async_task": True,
                    "realtime_voice": False,
                    "outbound_mcp": True,
                    "approval_native": True,
                    "custom_flag": True,
                },
            }
        ),
        encoding="utf-8",
    )

    # 3. 语法损坏插件（TC-F22-L2-07）
    corrupt_dir = tmp_path / "corrupt-bot"
    corrupt_dir.mkdir()
    (corrupt_dir / "manifest.json").write_text("{bad json", encoding="utf-8")

    # 4. 版本不兼容插件（TC-F22-L2-03）
    future_dir = tmp_path / "future-bot"
    future_dir.mkdir()
    (future_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "id": "future-bot",
                "display_name": "Future Bot",
                "version": "9.0.0",
                "maturity": "experimental",
                "compatible_hub": ">=99.0.0",
                "capabilities": {
                    "async_task": True,
                    "realtime_voice": False,
                    "outbound_mcp": False,
                    "approval_native": False,
                },
            }
        ),
        encoding="utf-8",
    )

    # 5. 入口模块不存在但清单合法的插件
    missing_ep_dir = tmp_path / "broken-entry-bot"
    missing_ep_dir.mkdir()
    (missing_ep_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "id": "broken-entry-bot",
                "display_name": "Broken Entry",
                "version": "0.1.0",
                "maturity": "native",
                "compatible_hub": ">=0.1.0,<0.2.0",
                "entrypoint": "non_existent_mod_xyz:NoSuchAdapter",
                "capabilities": {
                    "async_task": True,
                    "realtime_voice": False,
                    "outbound_mcp": False,
                    "approval_native": False,
                },
            }
        ),
        encoding="utf-8",
    )

    caplog.set_level(logging.WARNING)
    try:
        discovery = discover_adapters(tmp_path, hub_version="0.1.0")
        valid_ids = [item.manifest.id for item in discovery.valid]
        assert valid_ids == ["broken-entry-bot", "good-bot"]
        assert discovery.valid[1].manifest.capabilities.model_extra == {"custom_flag": True}

        issue_codes = {issue.error_code for issue in discovery.skipped}
        assert "MANIFEST_JSON_INVALID" in issue_codes
        assert "HUB_VERSION_INCOMPATIBLE" in issue_codes

        loaded_res = load_adapters(tmp_path, hub_version="0.1.0")
        assert [item.manifest.id for item in loaded_res.loaded] == ["good-bot"]
        loaded_codes = {issue.error_code for issue in loaded_res.skipped}
        assert "MANIFEST_JSON_INVALID" in loaded_codes
        assert "HUB_VERSION_INCOMPATIBLE" in loaded_codes
        assert "ENTRYPOINT_LOAD_FAILED" in loaded_codes

        loaded_cls = loaded_res.loaded[0].adapter_cls
        assert loaded_cls.__name__ == "GoodBotAdapter"
        assert "隔离跳过" in caplog.text
    finally:
        sys.modules.pop("good_bot_pkg", None)
        sys.path = [p for p in sys.path if str(good_dir) not in p]


def test_load_manifest_file_errors(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    with pytest.raises(AdapterError) as exc_info:
        load_manifest_file(missing)
    assert exc_info.value.code == AdapterErrorCode.PROTOCOL_ERROR


def _write_test_manifest(plugin_dir: Path, bot_id: str, entrypoint: str) -> None:
    (plugin_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "id": bot_id,
                "display_name": bot_id,
                "version": "0.1.0",
                "maturity": "native",
                "compatible_hub": ">=0.1.0,<0.2.0",
                "entrypoint": entrypoint,
                "capabilities": {
                    "async_task": True,
                    "realtime_voice": False,
                    "outbound_mcp": False,
                    "approval_native": False,
                },
            }
        ),
        encoding="utf-8",
    )


_MINIMAL_ADAPTER_METHODS = """
    async def health_check(self) -> HealthStatus:
        return HealthStatus(healthy=True, status=HealthState.OK, latency_ms=1.0, detail="ok")
    async def dispatch_turn(self, turn_ctx: TurnContext) -> DispatchAck:
        return DispatchAck(
            accepted=True, task_id="t1", status=DispatchTaskStatus.QUEUED, accepted_at_ms=1
        )
    async def cancel_task(self, task_id: str) -> CancelAck:
        return CancelAck(task_id=task_id, cancelled=True, final_state=CancelFinalState.CANCELLED)
    async def submit_approval(
        self, approval_id: str, decision: ApprovalDecisionInput
    ) -> ApprovalAck:
        return ApprovalAck(accepted=True, approval_id=approval_id)
    async def subscribe_events(self, sink: EventSink) -> None:
        return None
"""

_SDK_ADAPTER_IMPORTS = """
from botbod_adapter_sdk import (
    ApprovalAck,
    ApprovalDecisionInput,
    BotAdapter,
    CancelAck,
    CancelFinalState,
    DispatchAck,
    DispatchTaskStatus,
    EventSink,
    HealthState,
    HealthStatus,
    TurnContext,
)
"""


def test_load_adapters_isolates_same_module_name_collisions_and_restores_sys_path(
    tmp_path: Path,
) -> None:
    baseline_sys_path = list(sys.path)
    assert "shared_entry_mod" not in sys.modules
    assert "shared_pkg" not in sys.modules

    valid_adapter_body = (
        f"{_SDK_ADAPTER_IMPORTS}\nclass PluginAdapter(BotAdapter):\n{_MINIMAL_ADAPTER_METHODS}\n"
    )

    # 1. 同名顶层模块碰撞：坏插件排在首位，随后两个同名合法插件按需共存隔离
    bad_single = tmp_path / "a_bad_collision"
    bad_single.mkdir()
    (bad_single / "shared_entry_mod.py").write_text(
        "class PluginAdapter:\n    pass\n", encoding="utf-8"
    )
    _write_test_manifest(bad_single, "a-bad-collision", "shared_entry_mod:PluginAdapter")

    good_single_1 = tmp_path / "m_good_collision_1"
    good_single_1.mkdir()
    (good_single_1 / "shared_entry_mod.py").write_text(
        valid_adapter_body + "ORIGIN_TAG = 'single_1'\n", encoding="utf-8"
    )
    _write_test_manifest(good_single_1, "m-good-collision-1", "shared_entry_mod:PluginAdapter")

    good_single_2 = tmp_path / "z_good_collision_2"
    good_single_2.mkdir()
    (good_single_2 / "shared_entry_mod.py").write_text(
        valid_adapter_body + "ORIGIN_TAG = 'single_2'\n", encoding="utf-8"
    )
    _write_test_manifest(good_single_2, "z-good-collision-2", "shared_entry_mod:PluginAdapter")

    # 2. 同名多级包碰撞：坏包排在前面，随后两个合法同名包均通过相对导入加载并共存
    bad_pkg = tmp_path / "b_bad_pkg"
    (bad_pkg / "src" / "shared_pkg").mkdir(parents=True)
    (bad_pkg / "src" / "shared_pkg" / "__init__.py").write_text("", encoding="utf-8")
    (bad_pkg / "src" / "shared_pkg" / "sub.py").write_text(
        "raise RuntimeError('broken package init')\n", encoding="utf-8"
    )
    _write_test_manifest(bad_pkg, "b-bad-pkg", "shared_pkg.sub:PluginAdapter")

    for dir_name, bot_id, tag in (
        ("n_good_pkg_1", "n-good-pkg-1", "pkg_1"),
        ("y_good_pkg_2", "y-good-pkg-2", "pkg_2"),
    ):
        good_pkg = tmp_path / dir_name
        (good_pkg / "src" / "shared_pkg").mkdir(parents=True)
        (good_pkg / "src" / "shared_pkg" / "__init__.py").write_text("", encoding="utf-8")
        (good_pkg / "src" / "shared_pkg" / "helper.py").write_text(
            f"TAG = '{tag}'\n", encoding="utf-8"
        )
        (good_pkg / "src" / "shared_pkg" / "sub.py").write_text(
            "from .helper import TAG\n" + valid_adapter_body,
            encoding="utf-8",
        )
        _write_test_manifest(good_pkg, bot_id, "shared_pkg.sub:PluginAdapter")

    try:
        res = load_adapters(tmp_path, hub_version="0.1.0")
        loaded_by_id = {item.manifest.id: item for item in res.loaded}
        assert sorted(loaded_by_id.keys()) == [
            "m-good-collision-1",
            "n-good-pkg-1",
            "y-good-pkg-2",
            "z-good-collision-2",
        ]
        skipped_ids = {Path(issue.adapter_dir).name: issue.error_code for issue in res.skipped}
        assert skipped_ids == {
            "a_bad_collision": "ENTRYPOINT_LOAD_FAILED",
            "b_bad_pkg": "ENTRYPOINT_LOAD_FAILED",
        }

        assert str(good_single_1.resolve()) in inspect.getfile(
            loaded_by_id["m-good-collision-1"].adapter_cls
        )
        assert str(good_single_2.resolve()) in inspect.getfile(
            loaded_by_id["z-good-collision-2"].adapter_cls
        )
        assert str((tmp_path / "n_good_pkg_1").resolve()) in inspect.getfile(
            loaded_by_id["n-good-pkg-1"].adapter_cls
        )
        assert str((tmp_path / "y_good_pkg_2").resolve()) in inspect.getfile(
            loaded_by_id["y-good-pkg-2"].adapter_cls
        )
        # 无冲突首个合法插件保留在原名，第二个冲突插件自动归档到隔离命名空间，互不覆盖
        assert loaded_by_id["m-good-collision-1"].adapter_cls.__module__ == "shared_entry_mod"
        assert loaded_by_id["z-good-collision-2"].adapter_cls.__module__.startswith(
            "_botbod_adapter_ns_"
        )
        assert sys.path == baseline_sys_path
    finally:
        _cleanup_test_modules("shared_entry_mod", "shared_pkg")


async def test_lazy_relative_imports_and_nested_type_hints_unique_and_conflicting(
    tmp_path: Path,
) -> None:
    def _build_rich_plugin(plugin_dir: Path, pkg_name: str, bot_id: str, tag: str) -> None:
        pkg_root = plugin_dir / "src" / pkg_name
        sub_dir = pkg_root / "sub"
        sub_dir.mkdir(parents=True)
        (pkg_root / "__init__.py").write_text("", encoding="utf-8")
        (sub_dir / "__init__.py").write_text("", encoding="utf-8")
        (pkg_root / "top_helper.py").write_text(f"TOP_VAL = 'top_{tag}'\n", encoding="utf-8")
        (sub_dir / "lazy_sub.py").write_text(f"LAZY_VAL = 'lazy_{tag}'\n", encoding="utf-8")
        (sub_dir / "lazy_mod.py").write_text(f"MOD_VAL = 'mod_{tag}'\n", encoding="utf-8")
        (sub_dir / "entry.py").write_text(
            f"""from __future__ import annotations
from dataclasses import dataclass
from pydantic import BaseModel
{_SDK_ADAPTER_IMPORTS}

class InnerModel(BaseModel):
    label: str

@dataclass
class NodeDC:
    inner: InnerModel

class OuterModel(BaseModel):
    inner: InnerModel

class RichAdapter(BotAdapter):
    class NestedCfg(BaseModel):
        inner: InnerModel

{_MINIMAL_ADAPTER_METHODS}

    async def resolve_lazy_data(self) -> tuple[str, str, str]:
        from .lazy_sub import LAZY_VAL
        from . import lazy_mod
        from ..top_helper import TOP_VAL
        return LAZY_VAL, lazy_mod.MOD_VAL, TOP_VAL
""",
            encoding="utf-8",
        )
        _write_test_manifest(plugin_dir, bot_id, f"{pkg_name}.sub.entry:RichAdapter")

    # 1. 唯一包名场景（无冲突，保留原名）
    unique_dir = tmp_path / "a_unique_rich"
    _build_rich_plugin(unique_dir, "unique_rich_pkg", "unique-rich", "u1")

    # 2. 同名冲突包名场景（前后两个插件共享 rich_shared_pkg，后者触发隔离归档）
    conflict_1 = tmp_path / "b_conflict_rich_1"
    _build_rich_plugin(conflict_1, "rich_shared_pkg", "conflict-rich-1", "c1")
    conflict_2 = tmp_path / "c_conflict_rich_2"
    _build_rich_plugin(conflict_2, "rich_shared_pkg", "conflict-rich-2", "c2")

    try:
        res = load_adapters(tmp_path, hub_version="0.1.0")
        loaded_by_id = {item.manifest.id: item for item in res.loaded}
        assert sorted(loaded_by_id.keys()) == [
            "conflict-rich-1",
            "conflict-rich-2",
            "unique-rich",
        ]

        # 验证冲突后第二个插件被归档到独立命名空间且已同步 __package__
        cls_u = loaded_by_id["unique-rich"].adapter_cls
        cls_c1 = loaded_by_id["conflict-rich-1"].adapter_cls
        cls_c2 = loaded_by_id["conflict-rich-2"].adapter_cls
        assert cls_u.__module__ == "unique_rich_pkg.sub.entry"
        assert cls_c1.__module__ == "rich_shared_pkg.sub.entry"
        assert cls_c2.__module__.startswith("_botbod_adapter_ns_")

        # 验证运行期延迟相对导入（同级、from . import、跨级 ..）全部精准命中自身插件目录
        assert await cls_u().resolve_lazy_data() == ("lazy_u1", "mod_u1", "top_u1")
        assert await cls_c1().resolve_lazy_data() == ("lazy_c1", "mod_c1", "top_c1")
        assert await cls_c2().resolve_lazy_data() == ("lazy_c2", "mod_c2", "top_c2")

        # 验证嵌套类与顶层前向引用类在无冲突及冲突归档下 get_type_hints 均正常
        for adapter_cls in (cls_u, cls_c1, cls_c2):
            entry_mod = sys.modules[adapter_cls.__module__]
            hints_nested = get_type_hints(adapter_cls.NestedCfg)
            hints_outer = get_type_hints(entry_mod.OuterModel)
            hints_dc = get_type_hints(entry_mod.NodeDC)
            assert hints_nested["inner"] is entry_mod.InnerModel
            assert hints_outer["inner"] is entry_mod.InnerModel
            assert hints_dc["inner"] is entry_mod.InnerModel
            cfg = adapter_cls.NestedCfg.model_validate({"inner": {"label": "ok"}})
            assert cfg.inner.label == "ok"
    finally:
        _cleanup_test_modules("unique_rich_pkg", "rich_shared_pkg")


def test_same_origin_preload_and_multi_entrypoint_identity(tmp_path: Path) -> None:
    plugin_dir = tmp_path / "same_origin_plugin"
    pkg_dir = plugin_dir / "src" / "coze_sim_pkg"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text(
        "INIT_CALLS = globals().get('INIT_CALLS', 0) + 1\n",
        encoding="utf-8",
    )
    adapter_src = f"""{_SDK_ADAPTER_IMPORTS}
class CozeSimAdapter(BotAdapter):
{_MINIMAL_ADAPTER_METHODS}
class SecondAdapter(BotAdapter):
{_MINIMAL_ADAPTER_METHODS}
"""
    (pkg_dir / "adapter.py").write_text(adapter_src, encoding="utf-8")
    (pkg_dir / "extra.py").write_text(adapter_src, encoding="utf-8")

    _write_test_manifest(plugin_dir, "coze-sim", "coze_sim_pkg.adapter:CozeSimAdapter")
    manifest_1 = load_manifest_file(plugin_dir / "manifest.json")
    manifest_2 = manifest_1.model_copy(update={"entrypoint": "coze_sim_pkg.extra:SecondAdapter"})

    src_str = str((plugin_dir / "src").resolve())
    sys.path.insert(0, src_str)
    try:
        direct_mod = __import__("coze_sim_pkg.adapter", fromlist=["CozeSimAdapter"])
        cls_direct = direct_mod.CozeSimAdapter
        cls_loader = load_adapter_entrypoint(manifest_1, adapter_dir=plugin_dir)
        assert cls_loader is cls_direct

        cls_second = load_adapter_entrypoint(manifest_2, adapter_dir=plugin_dir)
        assert cls_second.__name__ == "SecondAdapter"
        assert sys.modules["coze_sim_pkg"].INIT_CALLS == 1
    finally:
        if src_str in sys.path:
            sys.path.remove(src_str)
        _cleanup_test_modules("coze_sim_pkg")


def test_shared_top_helper_rollback_and_isolation(tmp_path: Path) -> None:
    # 1. 坏插件先导入 shared_top_helper 后在入口失败，好插件后加载必须彻底不受污染
    bad_dir = tmp_path / "a_bad_th"
    (bad_dir / "src" / "pkg_a").mkdir(parents=True)
    (bad_dir / "src" / "shared_top_helper.py").write_text(
        "TAG = 'BAD_POLLUTED'\n", encoding="utf-8"
    )
    (bad_dir / "src" / "pkg_a" / "__init__.py").write_text("", encoding="utf-8")
    (bad_dir / "src" / "pkg_a" / "entry.py").write_text(
        "import shared_top_helper\nraise RuntimeError('boom after helper import')\n",
        encoding="utf-8",
    )
    _write_test_manifest(bad_dir, "a-bad-th", "pkg_a.entry:A")

    good_dir = tmp_path / "z_good_th"
    (good_dir / "src" / "pkg_b").mkdir(parents=True)
    (good_dir / "src" / "shared_top_helper.py").write_text(
        "TAG = 'GOOD_CLEAN'\n", encoding="utf-8"
    )
    (good_dir / "src" / "pkg_b" / "__init__.py").write_text("", encoding="utf-8")
    (good_dir / "src" / "pkg_b" / "entry.py").write_text(
        f"import shared_top_helper\n{_SDK_ADAPTER_IMPORTS}\n"
        f"class B(BotAdapter):\n"
        f"    HELPER_TAG = shared_top_helper.TAG\n"
        f"{_MINIMAL_ADAPTER_METHODS}\n",
        encoding="utf-8",
    )
    _write_test_manifest(good_dir, "z-good-th", "pkg_b.entry:B")

    # 2. 再验证好插件先占位时，后续同 helper 坏插件在非子类校验失败也能完整回滚不伤先加载者
    late_bad_dir = tmp_path / "zz_late_bad_th"
    (late_bad_dir / "src" / "pkg_c").mkdir(parents=True)
    (late_bad_dir / "src" / "shared_top_helper.py").write_text(
        "TAG = 'LATE_BAD_POLLUTED'\n", encoding="utf-8"
    )
    (late_bad_dir / "src" / "pkg_c" / "__init__.py").write_text("", encoding="utf-8")
    (late_bad_dir / "src" / "pkg_c" / "entry.py").write_text(
        "import shared_top_helper\nclass NotAdapter:\n    pass\n",
        encoding="utf-8",
    )
    _write_test_manifest(late_bad_dir, "zz-late-bad-th", "pkg_c.entry:NotAdapter")

    try:
        res = load_adapters(tmp_path, hub_version="0.1.0")
        assert [item.manifest.id for item in res.loaded] == ["z-good-th"]
        assert len(res.skipped) == 2
        assert res.loaded[0].adapter_cls.HELPER_TAG == "GOOD_CLEAN"
        assert "pkg_a" not in sys.modules
        assert "pkg_c" not in sys.modules
        assert sys.modules["shared_top_helper"].TAG == "GOOD_CLEAN"
    finally:
        _cleanup_test_modules("shared_top_helper", "pkg_a", "pkg_b", "pkg_c")


async def test_pep420_namespace_package_collision_isolation_and_lazy_import(
    tmp_path: Path,
) -> None:
    # 故意不创建 __init__.py，构造纯 PEP 420 命名空间包碰撞
    bad_ns = tmp_path / "a_bad_ns"
    (bad_ns / "src" / "ns_pkg").mkdir(parents=True)
    (bad_ns / "src" / "ns_pkg" / "adp.py").write_text(
        "class NsAdapter:\n    pass\n", encoding="utf-8"
    )
    _write_test_manifest(bad_ns, "a-bad-ns", "ns_pkg.adp:NsAdapter")

    def _build_good_ns(plugin_dir: Path, bot_id: str, tag: str) -> None:
        (plugin_dir / "src" / "ns_pkg").mkdir(parents=True)
        (plugin_dir / "src" / "ns_pkg" / "ns_lazy.py").write_text(
            f"NS_VAL = '{tag}'\n", encoding="utf-8"
        )
        (plugin_dir / "src" / "ns_pkg" / "adp.py").write_text(
            f"""{_SDK_ADAPTER_IMPORTS}
class NsAdapter(BotAdapter):
{_MINIMAL_ADAPTER_METHODS}

    async def get_ns_val(self) -> str:
        from . import ns_lazy
        return ns_lazy.NS_VAL
""",
            encoding="utf-8",
        )
        _write_test_manifest(plugin_dir, bot_id, "ns_pkg.adp:NsAdapter")

    good_ns_1 = tmp_path / "m_good_ns_1"
    _build_good_ns(good_ns_1, "m-good-ns-1", "ns_one")
    good_ns_2 = tmp_path / "z_good_ns_2"
    _build_good_ns(good_ns_2, "z-good-ns-2", "ns_two")

    try:
        res = load_adapters(tmp_path, hub_version="0.1.0")
        loaded_by_id = {item.manifest.id: item for item in res.loaded}
        assert sorted(loaded_by_id.keys()) == ["m-good-ns-1", "z-good-ns-2"]
        assert [Path(issue.adapter_dir).name for issue in res.skipped] == ["a_bad_ns"]

        cls_1 = loaded_by_id["m-good-ns-1"].adapter_cls
        cls_2 = loaded_by_id["z-good-ns-2"].adapter_cls
        assert str(good_ns_1.resolve()) in inspect.getfile(cls_1)
        assert str(good_ns_2.resolve()) in inspect.getfile(cls_2)
        assert await cls_1().get_ns_val() == "ns_one"
        assert await cls_2().get_ns_val() == "ns_two"
    finally:
        _cleanup_test_modules("ns_pkg")


def test_unique_plugin_with_tests_dir_not_archived_when_global_tests_loaded(
    tmp_path: Path,
) -> None:
    had_tests = "tests" in sys.modules
    orig_tests = sys.modules.get("tests")
    had_dummy = "tests.e2e_dummy" in sys.modules
    orig_dummy = sys.modules.get("tests.e2e_dummy")

    fake_tests = types.ModuleType("tests")
    fake_tests.__path__ = [str(tmp_path / "repo_tests")]
    sys.modules["tests"] = fake_tests
    sys.modules["tests.e2e_dummy"] = types.ModuleType("tests.e2e_dummy")

    plugin_dir = tmp_path / "grok-bot"
    pkg_dir = plugin_dir / "src" / "botbod_grok_bot"
    pkg_dir.mkdir(parents=True)
    (plugin_dir / "tests").mkdir()
    (plugin_dir / "tests" / "test_grok.py").write_text("assert True\n", encoding="utf-8")
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "voice.py").write_text("V = 'VOICE_OK'\n", encoding="utf-8")
    (pkg_dir / "adapter.py").write_text(
        f"""{_SDK_ADAPTER_IMPORTS}
class GrokAdapter(BotAdapter):
{_MINIMAL_ADAPTER_METHODS}

    def lazy_voice(self) -> str:
        from botbod_grok_bot.voice import V
        return V
""",
        encoding="utf-8",
    )
    _write_test_manifest(plugin_dir, "grok-bot", "botbod_grok_bot.adapter:GrokAdapter")
    manifest = load_manifest_file(plugin_dir / "manifest.json")

    try:
        cls = load_adapter_entrypoint(manifest, adapter_dir=plugin_dir)
        assert cls.__module__ == "botbod_grok_bot.adapter"
        assert "_botbod_adapter_ns_" not in cls.__module__
        assert cls().lazy_voice() == "VOICE_OK"
        assert sys.modules["tests"] is fake_tests
    finally:
        _cleanup_test_modules("botbod_grok_bot")
        if had_tests:
            sys.modules["tests"] = orig_tests
        else:
            sys.modules.pop("tests", None)
        if had_dummy:
            sys.modules["tests.e2e_dummy"] = orig_dummy
        else:
            sys.modules.pop("tests.e2e_dummy", None)


def test_protected_stdlib_idle_files_and_bad_json_plugin_isolation(tmp_path: Path) -> None:
    orig_json = sys.modules["json"]
    orig_pydantic = sys.modules["pydantic"]

    good_dir = tmp_path / "a_good_idle_libs"
    (good_dir / "src" / "idle_ok_pkg").mkdir(parents=True)
    for idle_name in ("json.py", "http.py", "dataclasses.py", "pydantic.py"):
        (good_dir / idle_name).write_text(
            "raise RuntimeError('root idle file must not shadow stdlib/deps')\n",
            encoding="utf-8",
        )
        (good_dir / "src" / idle_name).write_text(
            "raise RuntimeError('src idle file must not shadow stdlib/deps')\n",
            encoding="utf-8",
        )
    (good_dir / "src" / "idle_ok_pkg" / "__init__.py").write_text("", encoding="utf-8")
    (good_dir / "src" / "idle_ok_pkg" / "adp.py").write_text(
        f"""import http.client
import json
from dataclasses import dataclass
from pydantic import BaseModel
{_SDK_ADAPTER_IMPORTS}

@dataclass
class DC:
    x: int

class BM(BaseModel):
    y: str

class IdleOkAdapter(BotAdapter):
{_MINIMAL_ADAPTER_METHODS}

    def check_libs(self) -> str:
        return json.dumps({{"x": DC(1).x, "y": BM(y="ok").y, "http": http.client.OK}})
""",
        encoding="utf-8",
    )
    _write_test_manifest(good_dir, "a-good-idle-libs", "idle_ok_pkg.adp:IdleOkAdapter")

    bad_dir = tmp_path / "b_bad_json"
    (bad_dir / "src").mkdir(parents=True)
    (bad_dir / "src" / "json.py").write_text(
        "raise RuntimeError('evil json must not execute')\n",
        encoding="utf-8",
    )
    _write_test_manifest(bad_dir, "b-bad-json", "json:EvilAdapter")

    try:
        res = load_adapters(tmp_path, hub_version="0.1.0")
        assert [item.manifest.id for item in res.loaded] == ["a-good-idle-libs"]
        assert [Path(issue.adapter_dir).name for issue in res.skipped] == ["b_bad_json"]

        cls = res.loaded[0].adapter_cls
        assert cls.__module__ == "idle_ok_pkg.adp"
        assert cls().check_libs() == '{"x": 1, "y": "ok", "http": 200}'
        assert sys.modules["json"] is orig_json
        assert sys.modules["pydantic"] is orig_pydantic
    finally:
        _cleanup_test_modules("idle_ok_pkg")


def test_conflicting_plugin_multi_entrypoint_reuses_archived_parent_package(
    tmp_path: Path,
) -> None:
    ext_pkg = types.ModuleType("pkg")
    ext_pkg.__path__ = [str(tmp_path / "external_pkg")]
    sys.modules["pkg"] = ext_pkg

    plugin_dir = tmp_path / "multi-entry-conflict"
    pkg_dir = plugin_dir / "src" / "pkg"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text(
        "INIT_CALLS = globals().get('INIT_CALLS', 0) + 1\n",
        encoding="utf-8",
    )
    (pkg_dir / "entry1.py").write_text(
        f"""import pkg
{_SDK_ADAPTER_IMPORTS}

class A1(BotAdapter):
{_MINIMAL_ADAPTER_METHODS}
""",
        encoding="utf-8",
    )
    (pkg_dir / "entry2.py").write_text(
        f"""import pkg
from . import entry1
{_SDK_ADAPTER_IMPORTS}

class A2(BotAdapter):
{_MINIMAL_ADAPTER_METHODS}

    def peer_cls(self) -> type[BotAdapter]:
        return entry1.A1
""",
        encoding="utf-8",
    )
    _write_test_manifest(plugin_dir, "multi-entry-conflict", "pkg.entry1:A1")
    manifest_1 = load_manifest_file(plugin_dir / "manifest.json")
    manifest_2 = manifest_1.model_copy(update={"entrypoint": "pkg.entry2:A2"})

    try:
        cls_1 = load_adapter_entrypoint(manifest_1, adapter_dir=plugin_dir)
        cls_2 = load_adapter_entrypoint(manifest_2, adapter_dir=plugin_dir)
        assert cls_1.__module__.startswith("_botbod_adapter_ns_")
        assert cls_2.__module__.startswith("_botbod_adapter_ns_")

        mod_1 = sys.modules[cls_1.__module__]
        mod_2 = sys.modules[cls_2.__module__]
        assert mod_1.pkg is mod_2.pkg
        assert mod_1.pkg.INIT_CALLS == 1
        assert cls_2().peer_cls() is cls_1
        assert sys.modules["pkg"] is ext_pkg
    finally:
        _cleanup_test_modules("pkg")


def test_multilayer_namespace_package_collision_does_not_raise_keyerror(
    tmp_path: Path,
) -> None:
    global_root = tmp_path / "global_ns"
    (global_root / "ns_multi" / "sub").mkdir(parents=True)
    (global_root / "ns_multi" / "sub" / "g.py").write_text(
        "GLOBAL_VAL = 'NS_MULTI_OK'\n", encoding="utf-8"
    )

    plugins_root = tmp_path / "plugins"
    bad_plugin = plugins_root / "a_ns_bad"
    (bad_plugin / "src" / "ns_multi").mkdir(parents=True)
    _write_test_manifest(bad_plugin, "a-ns-bad", "ns_multi.custom:NoSuchAdapter")

    good_plugin = plugins_root / "b_ns_good"
    (good_plugin / "src" / "ns_multi").mkdir(parents=True)
    (good_plugin / "src" / "ns_multi" / "custom.py").write_text(
        f"""{_SDK_ADAPTER_IMPORTS}
class MultiNsAdapter(BotAdapter):
{_MINIMAL_ADAPTER_METHODS}
""",
        encoding="utf-8",
    )
    _write_test_manifest(good_plugin, "b-ns-good", "ns_multi.custom:MultiNsAdapter")

    sys.path.insert(0, str(global_root))
    try:
        import importlib

        global_leaf = importlib.import_module("ns_multi.sub.g")
        orig_top = sys.modules["ns_multi"]
        orig_sub = sys.modules["ns_multi.sub"]

        res = load_adapters(plugins_root, hub_version="0.1.0")
        assert [item.manifest.id for item in res.loaded] == ["b-ns-good"]
        assert [item.error_code for item in res.skipped] == ["ENTRYPOINT_LOAD_FAILED"]
        assert res.loaded[0].adapter_cls.__module__.startswith("_botbod_adapter_ns_")
        assert sys.modules["ns_multi"] is orig_top
        assert sys.modules["ns_multi.sub"] is orig_sub
        assert sys.modules["ns_multi.sub.g"] is global_leaf
        assert sys.modules["ns_multi.sub.g"].GLOBAL_VAL == "NS_MULTI_OK"
    finally:
        if str(global_root) in sys.path:
            sys.path.remove(str(global_root))
        _cleanup_test_modules("ns_multi")


def test_cwd_at_plugin_root_with_empty_sys_path_protects_idle_stdlib(
    tmp_path: Path,
) -> None:
    plugin_dir = tmp_path / "cwd_poison_plugin"
    pkg_dir = plugin_dir / "src" / "cwd_safe_pkg"
    pkg_dir.mkdir(parents=True)
    (plugin_dir / "sqlite3.py").write_text(
        "raise RuntimeError('POISON CWD sqlite3.py')\n", encoding="utf-8"
    )
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "adp.py").write_text(
        f"""import sqlite3
{_SDK_ADAPTER_IMPORTS}

class CwdSafeAdapter(BotAdapter):
{_MINIMAL_ADAPTER_METHODS}

    def sqlite_ver(self) -> str:
        return sqlite3.sqlite_version
""",
        encoding="utf-8",
    )
    _write_test_manifest(plugin_dir, "cwd-safe", "cwd_safe_pkg.adp:CwdSafeAdapter")

    sdk_src = str(Path(__file__).resolve().parents[1] / "src")
    probe_script = (
        "import sys; "
        f"sys.path.insert(1, {sdk_src!r}); "
        "assert sys.path[0] == ''; "
        "from pathlib import Path; "
        "from botbod_adapter_sdk.manifest import load_manifest_file, load_adapter_entrypoint; "
        "m = load_manifest_file(Path('manifest.json')); "
        "cls = load_adapter_entrypoint(m, adapter_dir=Path('.')); "
        "assert cls().sqlite_ver()"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe_script],
        cwd=str(plugin_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

