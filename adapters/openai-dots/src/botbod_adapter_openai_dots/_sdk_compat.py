"""公共底座导入兼容引导：确保未可编辑安装 botbod-adapter-sdk 时自动触发双路径绑定。"""

from __future__ import annotations

import sys
from pathlib import Path


def _find_repo_root() -> Path:
    resolved = Path(__file__).resolve()
    for parent in resolved.parents:
        if (parent / "adapters" / "_sdk" / "src" / "botbod_adapter_sdk").is_dir():
            return parent
    return resolved.parents[4]


try:
    import botbod_adapter_sdk
except ModuleNotFoundError:
    _repo_root = _find_repo_root()
    if str(_repo_root) not in sys.path:
        sys.path.insert(0, str(_repo_root))
    try:
        import adapters._sdk as botbod_adapter_sdk  # 触发双路径单例绑定
    except ModuleNotFoundError:
        _sdk_src = _repo_root / "adapters" / "_sdk" / "src"
        if _sdk_src.is_dir() and str(_sdk_src) not in sys.path:
            sys.path.insert(0, str(_sdk_src))
        import botbod_adapter_sdk

__all__ = ["botbod_adapter_sdk"]
