"""通用 Webhook 智能体适配器离线单元测试公共夹具。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_ADAPTER_ROOT = Path(__file__).resolve().parent.parent
_ADAPTER_SRC = _ADAPTER_ROOT / "src"
_REPO_ROOT = _ADAPTER_ROOT.parent.parent

for _entry in (str(_ADAPTER_SRC), str(_REPO_ROOT)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

try:
    import botbod_adapter_sdk  # noqa: F401
except ModuleNotFoundError:
    import adapters._sdk as botbod_adapter_sdk  # noqa: F401


@pytest.fixture
def repo_root() -> Path:
    return _REPO_ROOT


@pytest.fixture
def adapter_dir() -> Path:
    return _ADAPTER_ROOT
