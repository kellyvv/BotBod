"""字节小豆适配器 pytest 夹具入口与路径兜底初始化。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_TESTS_DIR = Path(__file__).resolve().parent
_ADAPTER_ROOT = _TESTS_DIR.parent
_ADAPTER_SRC = _ADAPTER_ROOT / "src"
_REPO_ROOT = _ADAPTER_ROOT.parents[1]

for _path_str in (str(_TESTS_DIR), str(_ADAPTER_SRC), str(_REPO_ROOT)):
    if _path_str not in sys.path:
        sys.path.insert(0, _path_str)

from _xiaodou_test_support import MockOpenPlatformServer, MutableClock  # noqa: E402


@pytest.fixture
def mock_clock() -> MutableClock:
    return MutableClock()


@pytest.fixture
def open_platform_server() -> MockOpenPlatformServer:
    return MockOpenPlatformServer()
