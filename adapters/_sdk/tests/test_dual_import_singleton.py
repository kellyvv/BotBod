"""双路径导入顺序矩阵与类/异常/模块内存单例一致性测试。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _run_isolated_import_probe(probe_code: str) -> None:
    result = subprocess.run(
        [sys.executable, "-c", probe_code],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"双路径导入探测失败:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )


@pytest.mark.parametrize(
    "import_prologue",
    [
        "import botbod_adapter_sdk; import adapters._sdk",
        "import adapters._sdk; import botbod_adapter_sdk",
        "import adapters._sdk.errors; import botbod_adapter_sdk.errors",
        "import botbod_adapter_sdk.models; import adapters._sdk.models",
    ],
)
def test_dual_import_singleton_identity(import_prologue: str) -> None:
    probe = f"""
import sys
from pathlib import Path
repo = Path({str(_REPO_ROOT)!r})
if str(repo) not in sys.path:
    sys.path.insert(0, str(repo))
src = repo / "adapters" / "_sdk" / "src"
if "adapters._sdk" not in {import_prologue!r}.split(";")[0] and str(src) not in sys.path:
    sys.path.insert(0, str(src))

{import_prologue}

import adapters._sdk as alias_pkg
import botbod_adapter_sdk as canon_pkg
import adapters._sdk.errors as alias_err
import botbod_adapter_sdk.errors as canon_err
import adapters._sdk.models as alias_mod
import botbod_adapter_sdk.models as canon_mod
import adapters._sdk.manifest as alias_man
import botbod_adapter_sdk.manifest as canon_man
import adapters._sdk.webhooks as alias_wh
import botbod_adapter_sdk.webhooks as canon_wh
import adapters._sdk.im_bridge as alias_im
import botbod_adapter_sdk.im_bridge as canon_im
import adapters._sdk.http_client as alias_http
import botbod_adapter_sdk.http_client as canon_http

assert alias_err is canon_err
assert alias_mod is canon_mod
assert alias_man is canon_man
assert alias_wh is canon_wh
assert alias_im is canon_im
assert alias_http is canon_http

assert alias_pkg.BotAdapter is canon_pkg.BotAdapter
assert alias_pkg.AdapterError is canon_pkg.AdapterError
assert alias_pkg.AdapterErrorCode is canon_pkg.AdapterErrorCode
assert alias_pkg.SafeHttpClient is canon_pkg.SafeHttpClient
assert alias_pkg.ReplayGuard is canon_pkg.ReplayGuard

try:
    raise alias_pkg.AdapterError(alias_pkg.AdapterErrorCode.AUTH_INVALID, "test")
except canon_pkg.AdapterError as caught:
    assert isinstance(caught, alias_pkg.AdapterError)
    assert caught.code is canon_pkg.AdapterErrorCode.AUTH_INVALID
"""
    _run_isolated_import_probe(probe)


def test_adapters_sdk_works_without_pre_injecting_src() -> None:
    probe = f"""
import sys
from pathlib import Path
repo = Path({str(_REPO_ROOT)!r})
sys.path = [p for p in sys.path if "adapters/_sdk/src" not in p]
sys.path.insert(0, str(repo))

from adapters._sdk import BotAdapter, AdapterError, AdapterErrorCode
from botbod_adapter_sdk import BotAdapter as CanonBotAdapter, AdapterError as CanonError

assert BotAdapter is CanonBotAdapter
assert AdapterError is CanonError
"""
    _run_isolated_import_probe(probe)
