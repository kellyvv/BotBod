"""双路径单例桥接入口：将 adapters._sdk 及其子模块直接绑定至权威包 botbod_adapter_sdk。"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

_SRC_DIR = Path(__file__).resolve().parent / "src"
if _SRC_DIR.is_dir():
    _src_str = str(_SRC_DIR)
    if _src_str not in sys.path:
        sys.path.insert(0, _src_str)

_CANONICAL_PKG_NAME = "botbod_adapter_sdk"
_canonical = importlib.import_module(_CANONICAL_PKG_NAME)

_SUBMODULES = (
    "errors",
    "models",
    "manifest",
    "webhooks",
    "im_bridge",
    "http_client",
)

for _sub in _SUBMODULES:
    _sub_mod = importlib.import_module(f"{_CANONICAL_PKG_NAME}.{_sub}")
    sys.modules[f"{__name__}.{_sub}"] = _sub_mod
    globals()[_sub] = _sub_mod

__version__ = getattr(_canonical, "__version__", "0.1.0")
__all__ = list(getattr(_canonical, "__all__", []))

for _symbol in __all__:
    globals()[_symbol] = getattr(_canonical, _symbol)
