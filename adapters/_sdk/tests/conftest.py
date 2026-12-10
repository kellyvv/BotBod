"""adapters/_sdk 离线测试通用夹具与源码路径兜底。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

_SDK_ROOT = Path(__file__).resolve().parent.parent
_SDK_SRC = _SDK_ROOT / "src"
_REPO_ROOT = _SDK_ROOT.parent.parent

for _path_entry in (str(_SDK_SRC), str(_REPO_ROOT)):
    if _path_entry not in sys.path:
        sys.path.insert(0, _path_entry)


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return _REPO_ROOT


@pytest.fixture(scope="session")
def spec_v1_dir(repo_root: Path) -> Path:
    return repo_root / "spec" / "adapter-abi" / "v1"


@pytest.fixture(scope="session")
def abi_vectors(repo_root: Path) -> dict[str, Any]:
    vector_path = repo_root / "spec" / "test-vectors" / "vectors" / "adapter_abi_cases.json"
    return json.loads(vector_path.read_text(encoding="utf-8"))
