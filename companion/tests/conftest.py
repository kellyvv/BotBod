"""BotBod 自主蓝牙伴侣单元测试公共夹具与本地规范测试向量加载。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

COMPANION_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = COMPANION_ROOT / "src"
REPO_ROOT = COMPANION_ROOT.parent
SPEC_VECTORS_DIR = REPO_ROOT / "spec" / "test-vectors" / "vectors"
BBP_LITE_ENVELOPE_SCHEMA_PATH = REPO_ROOT / "spec" / "bbp-lite" / "v1" / "envelope.schema.json"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


@pytest.fixture
def bbp_ble_vectors() -> dict[str, Any]:
    """加载冻结的自主 ``bbp_ble_frames.json`` 测试向量（绝不跳过）。"""
    vec_file = SPEC_VECTORS_DIR / "bbp_ble_frames.json"
    return json.loads(vec_file.read_text(encoding="utf-8"))


@pytest.fixture
def bbp_lite_vectors() -> dict[str, Any]:
    """加载冻结的自主 ``bbp_lite_primitives.json`` 测试向量（绝不跳过）。"""
    vec_file = SPEC_VECTORS_DIR / "bbp_lite_primitives.json"
    return json.loads(vec_file.read_text(encoding="utf-8"))


@pytest.fixture
def bbp_lite_envelope_schema() -> dict[str, Any]:
    """加载 ``spec/bbp-lite/v1/envelope.schema.json`` 控制信封契约。"""
    return json.loads(BBP_LITE_ENVELOPE_SCHEMA_PATH.read_text(encoding="utf-8"))
