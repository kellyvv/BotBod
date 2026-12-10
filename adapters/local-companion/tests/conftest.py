"""adapters/local-companion 离线单元测试夹具与本地短路径 Unix 套接字管理。"""

from __future__ import annotations

import contextlib
import os
import sys
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

_TESTS_DIR = Path(__file__).resolve().parent
_ADAPTER_ROOT = _TESTS_DIR.parent
_ADAPTER_SRC = _ADAPTER_ROOT / "src"
_REPO_ROOT = _ADAPTER_ROOT.parent.parent

for _path_entry in (str(_TESTS_DIR), str(_ADAPTER_SRC), str(_REPO_ROOT)):
    if _path_entry not in sys.path:
        sys.path.insert(0, _path_entry)

try:
    import botbod_adapter_sdk  # noqa: F401
except ModuleNotFoundError:
    import adapters._sdk  # noqa: F401

from _local_companion_test_helpers import FakeCompanionSocketServer  # noqa: E402
from botbod_adapter_sdk import AsyncQueueEventSink  # noqa: E402


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return _REPO_ROOT


@pytest.fixture(scope="session")
def adapter_dir() -> Path:
    return _ADAPTER_ROOT


@pytest.fixture(scope="session")
def spec_v1_dir(repo_root: Path) -> Path:
    return repo_root / "spec" / "adapter-abi" / "v1"


@pytest.fixture
def event_sink() -> AsyncQueueEventSink:
    return AsyncQueueEventSink()


@pytest.fixture
async def fake_companion_server() -> AsyncIterator[FakeCompanionSocketServer]:
    """创建符合 macOS AF_UNIX 长度限制且在退出时彻底恢复权限并清理的本地套接字桩。"""
    tmp_dir = tempfile.TemporaryDirectory(dir="/tmp", prefix="bblc_")
    sock_path = Path(tmp_dir.name) / "lc.sock"
    server = FakeCompanionSocketServer(sock_path)
    await server.start()
    try:
        yield server
    finally:
        with contextlib.suppress(OSError):
            if sock_path.exists():
                os.chmod(sock_path, 0o600)
        await server.stop()
        with contextlib.suppress(OSError):
            tmp_dir.cleanup()
