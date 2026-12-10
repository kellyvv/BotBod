"""第 5 层白盒对抗测试公共隔离夹具与路径注入（不修改 tests/e2e）。"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from botbod_hub.config import HubConfig
from botbod_hub.core.hub_core import HubCore
from botbod_hub.registry.models import DeviceProtocol, DeviceRegistrationInput

_REPO_ROOT = Path(__file__).resolve().parents[2]
_EXTRA_SRC_DIRS = (
    _REPO_ROOT,
    _REPO_ROOT / "adapters" / "_sdk" / "src",
    _REPO_ROOT / "adapters" / "coze" / "src",
    _REPO_ROOT / "adapters" / "local-companion" / "src",
    _REPO_ROOT / "adapters" / "openai-dots" / "src",
    _REPO_ROOT / "adapters" / "bytedance-xiaodou" / "src",
    _REPO_ROOT / "adapters" / "grok-bot" / "src",
    _REPO_ROOT / "companion" / "src",
)
for _src_dir in _EXTRA_SRC_DIRS:
    _s = str(_src_dir)
    if _s not in sys.path:
        sys.path.insert(0, _s)


@pytest.fixture
def repo_root() -> Path:
    """返回仓库根目录路径。"""
    return _REPO_ROOT


@pytest.fixture
def isolated_hub_config(tmp_path: Path) -> HubConfig:
    """构造完全隔离且含空插件目录的临时 HubConfig。"""
    plugins_dir = tmp_path / "empty_plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    return HubConfig(
        db_path=str(tmp_path / "hub.db"),
        audit_ledger_path=str(tmp_path / "audit.jsonl"),
        plugins_dir=str(plugins_dir),
    )


def build_test_device_input(
    node_id: str,
    *,
    protocol: DeviceProtocol = DeviceProtocol.BBP_LITE,
    allowed_bots: tuple[str, ...] | None = None,
) -> DeviceRegistrationInput:
    """构造符合 Pydantic 必填契约的设备注册输入对象。"""
    kw: dict[str, Any] = {
        "node_id": node_id,
        "protocol": protocol,
        "display_name": node_id,
        "platform": "esp32-s3",
        "firmware_version": "1.0.0",
        "device_family": "esp32s3",
        "model_id": "esp32s3",
    }
    if allowed_bots is not None:
        kw["allowed_bots"] = allowed_bots
        kw["allowed_bots_explicit"] = True
    return DeviceRegistrationInput(**kw)


@pytest.fixture
async def started_hub(isolated_hub_config: HubConfig) -> AsyncIterator[HubCore]:
    """启动并自动回收隔离态 HubCore 实例。"""
    core = HubCore(isolated_hub_config)
    await core.startup()
    try:
        yield core
    finally:
        await core.shutdown()
