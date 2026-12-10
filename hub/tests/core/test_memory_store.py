"""SessionMemoryStore 纯标准库 SQLite WAL 隔离、并发安全、持久化与脱敏单元测试。"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path

from botbod_hub.core import SessionMemoryStore
from botbod_hub.core import memory as memory_module


def test_memory_store_uses_only_stdlib_sqlite3_without_aiosqlite() -> None:
    """确认 memory 模块零导入 aiosqlite 且仅依赖标准库 sqlite3。"""
    source = Path(memory_module.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "aiosqlite" not in imported
    assert "sqlite3" in imported


async def test_memory_store_three_tuple_isolation_and_persistence(tmp_path: Path) -> None:
    """验证 (node_id, bot_id, session_id) 三元组严格隔离及关闭重开持久化。"""
    db_file = tmp_path / "memory.sqlite3"
    store = SessionMemoryStore(db_file)

    await store.aappend_message(
        node_id="n1",
        bot_id="grok-bot",
        session_id="s1",
        turn_id="t1",
        role="user",
        content="Grok 第一轮",
    )
    await store.aappend_message(
        node_id="n1",
        bot_id="openai-dots",
        session_id="s1",
        turn_id="t2",
        role="user",
        content="Dots 第一轮",
    )
    await store.aappend_message(
        node_id="n2",
        bot_id="grok-bot",
        session_id="s1",
        turn_id="t3",
        role="user",
        content="节点2 消息",
    )
    await store.aappend_message(
        node_id="n1",
        bot_id="grok-bot",
        session_id="s2",
        turn_id="t4",
        role="user",
        content="会话2 消息",
    )

    await store.aset_active_bot("n1", "openai-dots")
    store.close()

    # 重新打开数据库实例验证持久化与隔离
    reopened = SessionMemoryStore(db_file)
    h1 = await reopened.aget_history("n1", "grok-bot", "s1")
    h2 = await reopened.aget_history("n1", "openai-dots", "s1")
    h3 = await reopened.aget_history("n2", "grok-bot", "s1")
    h4 = await reopened.aget_history("n1", "grok-bot", "s2")

    assert [m.content for m in h1] == ["Grok 第一轮"]
    assert [m.content for m in h2] == ["Dots 第一轮"]
    assert [m.content for m in h3] == ["节点2 消息"]
    assert [m.content for m in h4] == ["会话2 消息"]
    assert await reopened.aget_active_bot("n1") == "openai-dots"

    deleted = await reopened.aclear_session("n1", "grok-bot", "s1")
    assert deleted == 1
    assert await reopened.aget_history("n1", "grok-bot", "s1") == []
    assert len(await reopened.aget_history("n1", "openai-dots", "s1")) == 1
    reopened.close()


async def test_memory_store_redacts_secrets_and_concurrent_writes(
    tmp_path: Path,
    secret_samples: dict[str, str],
) -> None:
    """写入敏感凭据自动脱敏，且高并发异步写入零数据库锁冲突。"""
    store = SessionMemoryStore(tmp_path / "concurrent.sqlite3")

    await store.aappend_message(
        node_id="n1",
        bot_id="grok-bot",
        session_id="sec",
        turn_id="t-sec",
        role="user",
        content=f"请保管 {secret_samples['legacy_token']} 与 {secret_samples['openai_like']}",
        metadata={"webhook_secret": secret_samples["webhook_secret"]},
    )
    rows = await store.aget_history("n1", "grok-bot", "sec")
    assert len(rows) == 1
    assert secret_samples["legacy_token"] not in rows[0].content
    assert secret_samples["openai_like"] not in rows[0].content
    assert rows[0].metadata["webhook_secret"] == "***"

    # 并发 20 条异步写入
    await asyncio.gather(
        *[
            store.aappend_message(
                node_id="n-conc",
                bot_id="grok-bot",
                session_id="s-conc",
                turn_id=f"t-{i}",
                role="user",
                content=f"并发消息-{i}",
            )
            for i in range(20)
        ]
    )
    all_conc = await store.aget_history("n-conc", "grok-bot", "s-conc", limit=30)
    assert len(all_conc) == 20
    store.close()


async def test_memory_store_sanitizes_surrogates_and_null_bytes(
    tmp_path: Path,
    secret_samples: dict[str, str],
) -> None:
    """回归 9：孤立代理项与空字节 \\x00 在写入前清洗，不抛 UnicodeEncodeError 且无残留。"""
    store = SessionMemoryStore(tmp_path / "encoding.sqlite3")
    saved = await store.aappend_message(
        node_id="n-enc",
        bot_id="grok-bot",
        session_id="s-enc",
        turn_id="t-enc",
        role="user",
        content=f"消息\ud800包含\x00空字节与\udfff密钥 {secret_samples['bearer_bbdt']}",
        metadata={"raw": "元\ud800数据\x00字段"},
    )
    assert "\x00" not in saved.content
    assert "\x00" not in saved.metadata["raw"]
    saved.content.encode("utf-8", errors="strict")
    saved.metadata["raw"].encode("utf-8", errors="strict")
    assert secret_samples["bearer_bbdt"] not in saved.content

    history = await store.aget_history("n-enc", "grok-bot", "s-enc")
    assert len(history) == 1
    assert "\x00" not in history[0].content
    store.close()
