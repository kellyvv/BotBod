"""PluginLoader 隔离加载、SemVer 核验与 BotRouter 多 Bot 路由切换测试。"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import pytest

from botbod_hub.config import load_config
from botbod_hub.core import (
    AdapterError,
    AdapterErrorCode,
    BotRouter,
    CoreError,
    CoreErrorCode,
    PluginLoader,
    TurnContext,
    TurnModality,
    VoiceCodec,
    VoiceSession,
    is_hub_version_compatible,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


def _write_duck_plugin(
    base_dir: Path,
    dir_name: str,
    *,
    bot_id: str,
    compatible_hub: str = ">=0.1.0,<0.2.0",
    realtime_voice: bool = True,
    delay_s: float = 0.0,
    echo_prefix: str = "duck",
) -> Path:
    pdir = base_dir / dir_name
    pdir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": "1.0",
        "id": bot_id,
        "display_name": f"Plugin {bot_id}",
        "version": "0.1.0",
        "maturity": "experimental",
        "compatible_hub": compatible_hub,
        "entrypoint": "plugin:DuckProbeAdapter",
        "capabilities": {
            "async_task": True,
            "realtime_voice": realtime_voice,
            "outbound_mcp": False,
            "approval_native": True,
        },
    }
    (pdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (pdir / "plugin.py").write_text(
        f"""
import asyncio

class DuckProbeAdapter:
    def __init__(self, config=None):
        self.config = dict(config or {{}})
        self._sinks = []
        self.dispatched = []

    async def health_check(self):
        return {{"healthy": True, "status": "ok", "latency_ms": 1.0, "detail": "{echo_prefix}"}}

    async def dispatch_turn(self, turn_ctx):
        if {delay_s} > 0:
            await asyncio.sleep({delay_s})
        tid = turn_ctx["turn_id"] if isinstance(turn_ctx, dict) else turn_ctx.turn_id
        sid = turn_ctx["session_id"] if isinstance(turn_ctx, dict) else turn_ctx.session_id
        nid = turn_ctx["node_id"] if isinstance(turn_ctx, dict) else turn_ctx.node_id
        txt = turn_ctx.get("text", "") if isinstance(turn_ctx, dict) else (turn_ctx.text or "")
        self.dispatched.append(tid)
        task_id = f"task-{bot_id}-{{tid}}"
        ev = {{
            "event_type": "text_delta",
            "bot_id": "{bot_id}",
            "session_id": sid,
            "node_id": nid,
            "task_id": task_id,
            "ts_ms": 1000,
            "payload": {{"text": f"{echo_prefix}: {{txt}}", "final": True}},
        }}
        for sink in list(self._sinks):
            await sink.emit(ev)
        return {{
            "accepted": True,
            "task_id": task_id,
            "status": "queued",
            "accepted_at_ms": 1000,
        }}

    async def cancel_task(self, task_id):
        return {{"task_id": task_id, "cancelled": True, "final_state": "cancelled"}}

    async def submit_approval(self, approval_id, decision):
        return {{"accepted": True, "approval_id": approval_id}}

    async def subscribe_events(self, sink):
        self._sinks.append(sink)

    async def open_voice_stream(self, session):
        sid = session["session_id"] if isinstance(session, dict) else session.session_id
        return {{
            "stream_id": f"vs-{{sid}}",
            "session_id": sid,
            "active": True,
            "codec": "pcm16le",
            "sample_rate": 24000,
        }}
""",
        encoding="utf-8",
    )
    return pdir


def test_semver_compatible_hub_evaluator() -> None:
    """验证纯标准库 SemVer 解析及七类比较运算符（含预发布版本）。"""
    assert is_hub_version_compatible(">=0.1.0,<0.2.0", "0.1.0") is True
    assert is_hub_version_compatible("~=0.1.0", "0.1.5") is True
    assert is_hub_version_compatible("~=0.1.0", "0.2.0") is False
    assert is_hub_version_compatible("==0.1.0", "0.1.0") is True
    assert is_hub_version_compatible("!=0.1.0", "0.1.0") is False
    assert is_hub_version_compatible(">=0.1.0", "0.1.0-alpha.1") is False
    assert is_hub_version_compatible(">=99.0.0", "0.1.0") is False

    with pytest.raises(ValueError):
        is_hub_version_compatible("invalid-spec", "0.1.0")


async def test_plugin_loader_fault_isolation_and_same_module_name_isolation(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TC-F22-L2-03 & TC-F22-L2-07：坏插件、不兼容版本被隔离并记录日志，同名正常插件共存加载。"""
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    # 1. 两个均采用扁平 plugin.py 的正常鸭子插件
    _write_duck_plugin(plugins_dir, "alpha-bot", bot_id="alpha-bot", echo_prefix="alpha")
    _write_duck_plugin(
        plugins_dir, "beta-bot", bot_id="beta-bot", echo_prefix="beta", realtime_voice=False
    )

    # 2. 不兼容版本插件
    _write_duck_plugin(
        plugins_dir,
        "incompatible-probe",
        bot_id="incompatible-probe",
        compatible_hub=">=99.0.0",
    )

    # 3. 损坏 JSON 清单插件
    corrupted_dir = plugins_dir / "corrupted-probe"
    corrupted_dir.mkdir()
    (corrupted_dir / "manifest.json").write_text("{invalid json", encoding="utf-8")

    # 4. 缺失 manifest.json 与 entrypoint 崩溃插件
    (plugins_dir / "missing-manifest").mkdir()
    broken_init = plugins_dir / "broken-init"
    broken_init.mkdir()
    (broken_init / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "id": "broken-init",
                "display_name": "Broken",
                "version": "0.1.0",
                "maturity": "experimental",
                "compatible_hub": ">=0.1.0,<0.2.0",
                "entrypoint": "plugin:Broken",
                "capabilities": {
                    "async_task": True,
                    "realtime_voice": False,
                    "outbound_mcp": False,
                    "approval_native": False,
                },
            }
        ),
        encoding="utf-8",
    )
    (broken_init / "plugin.py").write_text(
        "class Broken:\n    def __init__(self, config=None):\n        raise RuntimeError('boom')\n",
        encoding="utf-8",
    )

    # 5. 下划线目录 _sdk 应被静默跳过
    (plugins_dir / "_sdk").mkdir()

    cfg = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "hub.sqlite3",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": plugins_dir,
        },
    )
    loader = PluginLoader(cfg, fallback_adapters_dir=tmp_path / "no_fallback")

    with caplog.at_level(logging.WARNING, logger="botbod_hub.core.plugin_loader"):
        res = loader.discover_and_load()

    assert set(res.loaded.keys()) == {"alpha-bot", "beta-bot"}
    skipped_dirs = {item.plugin_dir.name: item.error_code for item in res.skipped}
    assert skipped_dirs["incompatible-probe"] == "HUB_VERSION_INCOMPATIBLE"
    assert skipped_dirs["corrupted-probe"] == "MANIFEST_JSON_INVALID"
    assert skipped_dirs["missing-manifest"] == "MANIFEST_MISSING"
    assert skipped_dirs["broken-init"] in {"ENTRYPOINT_LOAD_FAILED", "ADAPTER_INIT_FAILED"}
    assert "_sdk" not in skipped_dirs

    warn_text = "\n".join(r.getMessage() for r in caplog.records)
    assert "incompatible-probe" in warn_text
    assert "corrupted-probe" in warn_text

    # 验证两个同名 plugin.py 模块互不覆写
    collected: list[Any] = []
    await res.loaded["alpha-bot"].proxy.subscribe_events(collected.append)
    await res.loaded["beta-bot"].proxy.subscribe_events(collected.append)
    await res.loaded["alpha-bot"].proxy.dispatch_turn(
        TurnContext(
            turn_id="t1",
            node_id="n1",
            bot_id="alpha-bot",
            session_id="s1",
            modality=TurnModality.TEXT,
            text="hi",
        )
    )
    await res.loaded["beta-bot"].proxy.dispatch_turn(
        TurnContext(
            turn_id="t2",
            node_id="n1",
            bot_id="beta-bot",
            session_id="s1",
            modality=TurnModality.TEXT,
            text="hello",
        )
    )
    assert [ev.payload.text for ev in collected] == ["alpha: hi", "beta: hello"]

    # 能力门控：beta-bot 未启用 realtime_voice 必须抛 UNSUPPORTED_CAPABILITY
    with pytest.raises(AdapterError) as exc_cap:
        await res.loaded["beta-bot"].proxy.open_voice_stream(
            VoiceSession(session_id="s1", node_id="n1", sample_rate=24000, codec=VoiceCodec.PCM16LE)
        )
    assert exc_cap.value.code == AdapterErrorCode.UNSUPPORTED_CAPABILITY


async def test_capability_proxy_timeout_and_secret_redaction(
    tmp_path: Path,
    secret_samples: dict[str, str],
) -> None:
    """验证代理 5 秒契约超时保护以及未知异常 512 字符脱敏截断。"""
    plugins_dir = tmp_path / "plugins"
    _write_duck_plugin(plugins_dir, "slow-bot", bot_id="slow-bot", delay_s=0.3)

    cfg = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "hub.sqlite3",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": plugins_dir,
        },
    )
    loader = PluginLoader(
        cfg,
        fallback_adapters_dir=tmp_path / "no_fallback",
        dispatch_timeout_s=0.1,
    )
    res = loader.discover_and_load()
    proxy = res.loaded["slow-bot"].proxy

    with pytest.raises(AdapterError) as exc_to:
        await proxy.dispatch_turn(
            TurnContext(
                turn_id="t-to",
                node_id="n1",
                bot_id="slow-bot",
                session_id="s1",
                modality=TurnModality.TEXT,
                text="timeout",
            )
        )
    assert exc_to.value.code == AdapterErrorCode.UPSTREAM_TIMEOUT

    # 验证异常脱敏与 512 截断
    class _LeakyAdapter:
        async def health_check(self) -> dict[str, Any]:
            raise RuntimeError(f"密钥泄漏 {secret_samples['openai_like']} " + ("Z" * 700))

        async def dispatch_turn(self, turn_ctx: Any) -> dict[str, Any]:
            del turn_ctx
            return {}

        async def cancel_task(self, task_id: str) -> dict[str, Any]:
            return {"task_id": task_id, "cancelled": True, "final_state": "cancelled"}

        async def submit_approval(self, approval_id: str, decision: Any) -> dict[str, Any]:
            del decision
            return {"accepted": True, "approval_id": approval_id}

        async def subscribe_events(self, sink: Any) -> None:
            del sink

        async def open_voice_stream(self, session: Any) -> dict[str, Any]:
            del session
            return {}

    mem_rec = loader.register_adapter("leaky-bot", _LeakyAdapter())
    with pytest.raises(AdapterError) as exc_leak:
        await mem_rec.proxy.health_check()
    assert exc_leak.value.code == AdapterErrorCode.INTERNAL_ERROR
    assert len(exc_leak.value.message) <= 512
    assert secret_samples["openai_like"] not in exc_leak.value.message


def test_builtin_adapters_fallback_whitelist_excludes_unconfigured_companion_sdk(
    tmp_path: Path,
) -> None:
    """验证空 plugins_dir 按 enabled_bots 回退加载真实内置插件，且绝不自动加载未启用伴侣插件。"""
    empty_plugins = tmp_path / "empty_plugins"
    empty_plugins.mkdir()

    cfg = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "hub.sqlite3",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": empty_plugins,
            "extra_sections": {
                "bots": {
                    "default_bot_id": "grok-bot",
                    "enabled_bots": ["grok-bot", "openai-dots"],
                },
                "adapters": {
                    "endpoints": {
                        "grok-bot": "http://127.0.0.1:18080/webhook",
                        "openai-dots": "http://127.0.0.1:18081/api/chat.postMessage",
                    },
                    "openai-dots": {
                        "bot_token": "xox" + "b-test-token",
                        "signing_secret": "test-slack-secret",
                        "channel": "C123",
                    },
                },
            },
        },
    )
    loader = PluginLoader(cfg, fallback_adapters_dir=REPO_ROOT / "adapters")
    res = loader.discover_and_load()
    assert set(res.loaded.keys()) == {"grok-bot", "openai-dots"}
    assert "local-companion" not in res.loaded

    # 当 plugins_dir 直接指向内置 adapters/ 且未传 enabled_bots 时，同样跳过 companion-sdk
    cfg_all = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "hub2.sqlite3",
            "audit_ledger_path": tmp_path / "audit2.jsonl",
            "plugins_dir": REPO_ROOT / "adapters",
        },
    )
    res_all = PluginLoader(cfg_all).discover_and_load()
    assert "grok-bot" in res_all.loaded
    assert "local-companion" not in res_all.loaded


async def test_bot_router_list_switch_unknown_reject_and_turn_override(tmp_path: Path) -> None:
    """F15 L1-01/02/03 & L2-01/06：唯一激活标记、动态切换、不存在保留原态及单轮覆盖。"""
    plugins_dir = tmp_path / "plugins"
    _write_duck_plugin(plugins_dir, "alpha-bot", bot_id="alpha-bot", echo_prefix="alpha")
    _write_duck_plugin(plugins_dir, "beta-bot", bot_id="beta-bot", echo_prefix="beta")

    cfg = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "router.sqlite3",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": plugins_dir,
            "extra_sections": {
                "bots": {
                    "default_bot_id": "alpha-bot",
                    "enabled_bots": ["alpha-bot", "beta-bot"],
                }
            },
        },
    )
    router = BotRouter(cfg)
    router.load_all()

    # 唯一激活标记
    listing = router.list_bots("node-r1")
    assert listing.active_bot_id == "alpha-bot"
    active_items = [b for b in listing.bots if b.active]
    assert len(active_items) == 1
    assert active_items[0].bot_id == "alpha-bot"

    # 单轮覆盖不影响默认激活 Bot
    assert router.resolve_bot_for_turn("node-r1", explicit_bot_id="beta-bot") == "beta-bot"
    assert router.get_active_bot("node-r1") == "alpha-bot"

    # 未知 Bot 单轮覆盖抛 BOT_NOT_FOUND
    with pytest.raises(CoreError) as exc_turn:
        router.resolve_bot_for_turn("node-r1", explicit_bot_id="ghost-bot-99")
    assert exc_turn.value.code == CoreErrorCode.BOT_NOT_FOUND

    # 切换不存在的 Bot 返回 BOT_NOT_FOUND 且原激活不变
    bad_sw = router.switch_bot("node-r1", "nonexistent-bot")
    assert bad_sw.ok is False
    assert bad_sw.error_code == CoreErrorCode.BOT_NOT_FOUND
    assert bad_sw.active_bot_id == "alpha-bot"
    assert router.get_active_bot("node-r1") == "alpha-bot"

    # 合法切换改道至 beta-bot
    good_sw = router.switch_bot("node-r1", "beta-bot")
    assert good_sw.ok is True
    assert good_sw.previous_bot_id == "alpha-bot"
    assert good_sw.active_bot_id == "beta-bot"
    assert router.resolve_bot_for_turn("node-r1") == "beta-bot"

    await asyncio.sleep(0)
    await router.close_all()
