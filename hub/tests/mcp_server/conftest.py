"""BotBod M2-5 远端物理 MCP 服务 pytest 夹具配置。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from mcp_test_helpers import TokenMintFactory  # noqa: E402


@pytest.fixture
def token_factory() -> TokenMintFactory:
    return TokenMintFactory(algorithm="HS256")
