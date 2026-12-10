"""清单 Schema、版本兼容、隔离加载与五项合规红线自动化校验测试。"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

from botbod_adapter_bytedance_xiaodou._sdk_compat import (
    BotAdapter,
    HealthState,
    is_hub_compatible,
    load_adapters,
    load_manifest_file,
    validate_manifest_data,
)
from jsonschema import Draft202012Validator

ADAPTER_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = ADAPTER_DIR.parents[1]


def test_manifest_schema_and_hub_loader(tmp_path: Path) -> None:
    """M45-UT-04 / M45-UT-10: 清单必须严格通过冻结 Schema、标记 bridge-hybrid 且可隔离加载。"""
    schema_path = REPO_ROOT / "spec" / "adapter-abi" / "v1" / "manifest.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    manifest_raw = json.loads((ADAPTER_DIR / "manifest.json").read_text(encoding="utf-8"))

    # 1. JSON Schema Draft 2020-12 校验
    Draft202012Validator(schema).validate(manifest_raw)

    # 2. SDK 清单校验与关键字段核对
    manifest = load_manifest_file(ADAPTER_DIR / "manifest.json", schema=schema)
    assert manifest.id == "bytedance-xiaodou"
    assert manifest.maturity.value == "bridge-hybrid"
    assert is_hub_compatible(manifest.compatible_hub, "0.1.0") is True
    assert manifest.capabilities.async_task is True
    assert manifest.capabilities.realtime_voice is False
    assert manifest.capabilities.outbound_mcp is True
    assert manifest.capabilities.approval_native is True

    # 3. 验证涉密配置字段必须标注 writeOnly: true 且不设顶层凭据必填
    cfg_schema = manifest_raw["config_schema"]
    assert cfg_schema["required"] == []
    for channel_key, secret_fields in (
        (
            "feishu",
            (
                "app_secret",
                "verification_token",
                "encrypt_key",
                "access_token",
                "refresh_token",
            ),
        ),
        (
            "dingtalk",
            (
                "app_secret",
                "signing_secret",
                "verification_token",
                "access_token",
                "refresh_token",
                "robot_secret",
                "corp_secret",
            ),
        ),
        ("open_connector", ("client_secret", "access_token", "refresh_token")),
    ):
        props = cfg_schema["properties"][channel_key]["properties"]
        for field_name in secret_fields:
            assert props[field_name].get("writeOnly") is True, (
                f"{channel_key}.{field_name} 缺少 writeOnly: true"
            )

    # 4. 通过 load_adapters 加载真实目录并验证实例化不依赖外部凭据
    result = load_adapters(ADAPTER_DIR.parent, hub_version="0.1.0", schema=schema)
    matched = [item for item in result.loaded if item.manifest.id == "bytedance-xiaodou"]
    assert len(matched) == 1
    adapter_cls = matched[0].adapter_cls
    assert issubclass(adapter_cls, BotAdapter)
    instance = adapter_cls()
    assert instance.config.bot_id == "bytedance-xiaodou"


async def test_missing_creds_does_not_affect_sibling_plugins(tmp_path: Path) -> None:
    """M45-UT-10: 小豆缺凭据与受损兄弟目录并存时，兄弟正常插件不受影响且小豆健康态隔离。"""
    # 在临时隔离目录放置一个受损插件与一个正常兄弟插件及小豆清单副本
    broken_dir = tmp_path / "broken-bot"
    broken_dir.mkdir()
    (broken_dir / "manifest.json").write_text("{broken-json", encoding="utf-8")

    sibling_dir = tmp_path / "sibling-bot"
    (sibling_dir / "src" / "sibling_pkg").mkdir(parents=True)
    (sibling_dir / "src" / "sibling_pkg" / "__init__.py").write_text(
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

class SiblingAdapter(BotAdapter):
    async def health_check(self) -> HealthStatus:
        return HealthStatus(healthy=True, status=HealthState.OK, latency_ms=1.0, detail="ok")
    async def dispatch_turn(self, turn_ctx: TurnContext) -> DispatchAck:
        return DispatchAck(
            accepted=True, task_id="t1", status=DispatchTaskStatus.RUNNING, accepted_at_ms=1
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
    sibling_manifest = {
        "schema_version": "1.0",
        "id": "sibling-bot",
        "display_name": "Sibling Bot",
        "version": "0.1.0",
        "maturity": "native",
        "compatible_hub": ">=0.1.0,<0.2.0",
        "entrypoint": "sibling_pkg:SiblingAdapter",
        "capabilities": {
            "async_task": True,
            "realtime_voice": False,
            "outbound_mcp": True,
            "approval_native": True,
        },
    }
    validate_manifest_data(sibling_manifest)
    (sibling_dir / "manifest.json").write_text(json.dumps(sibling_manifest), encoding="utf-8")

    # 拷贝小豆清单与源码到隔离目录以验证与兄弟插件并存
    xiaodou_copy = tmp_path / "bytedance-xiaodou"
    xiaodou_copy.mkdir()
    (xiaodou_copy / "manifest.json").write_text(
        (ADAPTER_DIR / "manifest.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    shutil.copytree(ADAPTER_DIR / "src", xiaodou_copy / "src")

    res = load_adapters(tmp_path, hub_version="0.1.0")
    loaded_ids = {item.manifest.id for item in res.loaded}
    assert loaded_ids == {"bytedance-xiaodou", "sibling-bot"}
    assert any(issue.error_code == "MANIFEST_JSON_INVALID" for issue in res.skipped)

    xiaodou_cls = next(
        item.adapter_cls for item in res.loaded if item.manifest.id == "bytedance-xiaodou"
    )
    sibling_cls = next(
        item.adapter_cls for item in res.loaded if item.manifest.id == "sibling-bot"
    )

    xd_health = await xiaodou_cls().health_check()
    sib_health = await sibling_cls().health_check()
    assert xd_health.healthy is False
    assert xd_health.status == HealthState.UNAVAILABLE
    assert sib_health.healthy is True
    assert sib_health.status == HealthState.OK


def test_compliance_scan_zero_violations() -> None:
    """M45-UT-05: 字节小豆目录不得包含符号链接或任何合规红线违禁词/域名/私钥。"""
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "check_compliance.py"),
            "--root",
            str(REPO_ROOT),
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"合规检查失败: {proc.stdout}\n{proc.stderr}"
    report = json.loads(proc.stdout)
    assert report["passed"] is True
    xiaodou_violations = [
        v for v in report.get("violations", []) if "bytedance-xiaodou" in str(v.get("path", ""))
    ]
    assert xiaodou_violations == []
