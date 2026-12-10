"""adapters/openai-dots 离线测试夹具与源码路径引导。"""

from __future__ import annotations

import hashlib
import hmac
import json
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

_ADAPTER_ROOT = Path(__file__).resolve().parent.parent
_ADAPTER_SRC = _ADAPTER_ROOT / "src"
_REPO_ROOT = _ADAPTER_ROOT.parent.parent
_SDK_SRC = _REPO_ROOT / "adapters" / "_sdk" / "src"

for _entry in (str(_ADAPTER_SRC), str(_SDK_SRC), str(_REPO_ROOT)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return _REPO_ROOT


@pytest.fixture(scope="session")
def adapter_root() -> Path:
    return _ADAPTER_ROOT


@pytest.fixture(scope="session")
def spec_v1_dir(repo_root: Path) -> Path:
    return repo_root / "spec" / "adapter-abi" / "v1"


@pytest.fixture(scope="session")
def abi_vectors(repo_root: Path) -> dict[str, Any]:
    path = repo_root / "spec" / "test-vectors" / "vectors" / "adapter_abi_cases.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def manifest_schema(spec_v1_dir: Path) -> dict[str, Any]:
    return json.loads((spec_v1_dir / "manifest.schema.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def events_schema(spec_v1_dir: Path) -> dict[str, Any]:
    return json.loads((spec_v1_dir / "events.schema.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def errors_schema(spec_v1_dir: Path) -> dict[str, Any]:
    return json.loads((spec_v1_dir / "errors.schema.json").read_text(encoding="utf-8"))


@pytest.fixture
def sign_slack_request() -> Callable[..., tuple[dict[str, str], bytes]]:
    """构造带合法 X-Slack-Signature 与 X-Slack-Request-Timestamp 请求头的测试辅助函数。"""

    def _build(
        payload: Mapping[str, Any] | bytes | str,
        *,
        signing_secret: str = "test-slack-signing-secret-abcdef123456",
        timestamp: int | None = None,
        lowercase_headers: bool = False,
    ) -> tuple[dict[str, str], bytes]:
        ts = int(time.time()) if timestamp is None else int(timestamp)
        if isinstance(payload, bytes):
            raw_body = payload
        elif isinstance(payload, str):
            raw_body = payload.encode("utf-8")
        else:
            raw_body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
        base = f"v0:{ts}:".encode() + raw_body
        digest = hmac.new(signing_secret.encode("utf-8"), base, hashlib.sha256).hexdigest()
        sig = f"v0={digest}"
        if lowercase_headers:
            headers = {
                "x-slack-request-timestamp": str(ts),
                "x-slack-signature": sig,
                "content-type": "application/json",
            }
        else:
            headers = {
                "X-Slack-Request-Timestamp": str(ts),
                "X-Slack-Signature": sig,
                "Content-Type": "application/json",
            }
        return headers, raw_body

    return _build
