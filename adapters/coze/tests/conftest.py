"""adapters/coze pytest 夹具入口与路径兜底初始化。"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

_TESTS_DIR = Path(__file__).resolve().parent
_ADAPTER_ROOT = _TESTS_DIR.parent
_COZE_SRC = _ADAPTER_ROOT / "src"
_REPO_ROOT = _ADAPTER_ROOT.parents[1]
_SDK_SRC = _REPO_ROOT / "adapters" / "_sdk" / "src"

for _path in (_TESTS_DIR, _COZE_SRC, _SDK_SRC, _REPO_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from _coze_test_harness import LocalCozeHttpServer, LocalCozeWsServer  # noqa: E402


@pytest.fixture
async def coze_http_server() -> AsyncIterator[LocalCozeHttpServer]:
    srv = LocalCozeHttpServer()
    await srv.start()
    try:
        yield srv
    finally:
        await srv.stop()


@pytest.fixture
async def coze_ws_server() -> AsyncIterator[LocalCozeWsServer]:
    srv = LocalCozeWsServer()
    await srv.start()
    try:
        yield srv
    finally:
        await srv.stop()
