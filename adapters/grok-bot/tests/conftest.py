"""xAI Grok Bot 适配器离线单元测试公共夹具与路径自举。"""

from __future__ import annotations

import base64
import sys
from pathlib import Path

import pytest

_ADAPTER_ROOT = Path(__file__).resolve().parent.parent
_ADAPTER_SRC = _ADAPTER_ROOT / "src"
_REPO_ROOT = _ADAPTER_ROOT.parent.parent

for _path_entry in (str(_ADAPTER_SRC), str(_REPO_ROOT)):
    if _path_entry not in sys.path:
        sys.path.insert(0, _path_entry)

try:
    import botbod_adapter_sdk  # noqa: F401
except ModuleNotFoundError:
    import adapters._sdk as botbod_adapter_sdk  # noqa: F401


def make_whsec(raw_seed: bytes) -> str:
    """构造符合 Standard Webhooks 规范的 whsec_ Base64 密钥。"""
    return "whsec_" + base64.b64encode(raw_seed).decode("ascii")


@pytest.fixture
def primary_secret() -> str:
    return make_whsec(b"grok-bot-unit-test-primary-key32")


@pytest.fixture
def secondary_secret() -> str:
    return make_whsec(b"grok-bot-unit-test-second-key-32")


@pytest.fixture
def repo_root() -> Path:
    return _REPO_ROOT


@pytest.fixture
def adapter_dir() -> Path:
    return _ADAPTER_ROOT


async def noop_sleep(_delay: float) -> None:
    """离线测试用无等待退避函数，避免单测拖慢执行。"""
    return None
