"""BotBod 中枢命令行启动入口（支持单端口复用、双端口分离与 TLS 优雅启停）。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import ssl
import sys
from collections.abc import Iterator, Sequence
from typing import Any

import uvicorn

from botbod_hub.app import (
    HubRuntime,
    build_hub_runtime,
    create_app,
    install_redacting_log_filters,
    load_runtime_config,
    start_core_with_plugins,
)
from botbod_hub.config import ConfigError, HubConfig
from botbod_hub.mcp_server import create_mcp_app
from botbod_hub.security.redaction import mask_secrets


class _ManagedUvicornServer(uvicorn.Server):
    """禁用 Uvicorn 自带信号捕获与重抛，将 SIGINT/SIGTERM 统一交由主循环协调。"""

    def install_signal_handlers(self) -> None:  # pragma: no cover - 兼容旧版 Uvicorn 钩子
        return

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def _build_ssl_kwargs(config: HubConfig) -> dict[str, Any]:
    if not config.tls_enabled:
        return {}
    kwargs: dict[str, Any] = {
        "ssl_certfile": str(config.tls_cert_path),
        "ssl_keyfile": str(config.tls_key_path),
        # 测试驾驶器与默认客户端采用单向 TLS 验证服务端证书，严禁开启强制客户端证书校验
        "ssl_cert_reqs": ssl.CERT_NONE,
    }
    if config.tls_ca_path is not None:
        kwargs["ssl_ca_certs"] = str(config.tls_ca_path)
    return kwargs


def _make_uvicorn_config(
    target_app: Any,
    *,
    host: str,
    port: int,
    config: HubConfig,
) -> uvicorn.Config:
    ssl_kwargs = _build_ssl_kwargs(config)
    return uvicorn.Config(
        target_app,
        host=host,
        port=port,
        log_config=None,
        ws_per_message_deflate=False,
        timeout_graceful_shutdown=3,
        **ssl_kwargs,
    )


def _install_loop_signal_handlers(
    loop: asyncio.AbstractEventLoop,
    on_stop: Any,
) -> list[int]:
    installed: list[int] = []
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, on_stop, sig)
            installed.append(sig)
        except (NotImplementedError, RuntimeError):
            continue
    return installed


async def _serve_single_port(
    config: HubConfig,
    runtime: HubRuntime,
    plugin_dirs: Sequence[Any],
) -> None:
    """单端口模式：HTTP、WebSocket 网关与 /mcp 复用同一监听端口。"""
    main_app = create_app(
        config,
        runtime=runtime,
        plugin_dirs=plugin_dirs,
        mount_mcp=True,
        manage_core_lifecycle=True,
    )
    server = _ManagedUvicornServer(
        _make_uvicorn_config(
            main_app,
            host=config.http_host,
            port=config.http_port,
            config=config,
        )
    )
    install_redacting_log_filters()

    loop = asyncio.get_running_loop()

    def _on_signal(sig: int) -> None:
        if server.should_exit and sig == signal.SIGINT:
            server.force_exit = True
        server.should_exit = True

    installed = _install_loop_signal_handlers(loop, _on_signal)
    try:
        await server.serve()
    finally:
        for sig in installed:
            with contextlib.suppress(Exception):
                loop.remove_signal_handler(sig)


async def _serve_dual_port(
    config: HubConfig,
    runtime: HubRuntime,
    plugin_dirs: Sequence[Any],
) -> None:
    """双端口模式：先就绪核心与 mcp_port，再启动 http_port，停机时统一清理。"""
    await start_core_with_plugins(runtime.core, plugin_dirs)

    http_app = create_app(
        config,
        runtime=runtime,
        plugin_dirs=plugin_dirs,
        mount_mcp=False,
        manage_core_lifecycle=False,
    )
    mcp_app = create_mcp_app(runtime.core, config=config, mcp_path="/mcp")

    mcp_server = _ManagedUvicornServer(
        _make_uvicorn_config(
            mcp_app,
            host=config.http_host,
            port=config.mcp_port,
            config=config,
        )
    )
    http_server = _ManagedUvicornServer(
        _make_uvicorn_config(
            http_app,
            host=config.http_host,
            port=config.http_port,
            config=config,
        )
    )
    install_redacting_log_filters()

    loop = asyncio.get_running_loop()
    stop_requested = False

    def _on_signal(sig: int) -> None:
        nonlocal stop_requested
        if stop_requested and sig == signal.SIGINT:
            mcp_server.force_exit = True
            http_server.force_exit = True
        stop_requested = True
        mcp_server.should_exit = True
        http_server.should_exit = True

    installed = _install_loop_signal_handlers(loop, _on_signal)
    mcp_task: asyncio.Task[None] | None = None
    http_task: asyncio.Task[None] | None = None

    try:
        mcp_task = asyncio.create_task(mcp_server.serve(), name="botbod-mcp-server")
        # 严格等待 mcp_port 监听就绪后再启动 http_port，保证 /healthz 返回 200 时 MCP 已可连通
        while not mcp_server.started and not mcp_task.done() and not stop_requested:
            await asyncio.sleep(0.02)

        if mcp_task.done():
            # mcp_server 异常提前退出，主动检索异常并拒绝继续启动 http_server
            mcp_task.result()
            return

        if not stop_requested:
            http_task = asyncio.create_task(http_server.serve(), name="botbod-http-server")
            done, pending = await asyncio.wait(
                {mcp_task, http_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            # 若任一服务先行结束（含异常），联动另一方优雅退出并回收
            if pending:
                mcp_server.should_exit = True
                http_server.should_exit = True
                await asyncio.gather(*pending, return_exceptions=False)
            for finished in done:
                finished.result()
        else:
            mcp_server.should_exit = True
            await mcp_task
    finally:
        for task, srv in ((http_task, http_server), (mcp_task, mcp_server)):
            if task is not None and not task.done():
                srv.should_exit = True
                with contextlib.suppress(BaseException):
                    await task
        for sig in installed:
            with contextlib.suppress(Exception):
                loop.remove_signal_handler(sig)
        await runtime.core.shutdown()


def main(argv: Sequence[str] | None = None) -> int:
    """BotBod 中枢守护进程主入口。"""
    del argv
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    install_redacting_log_filters()

    try:
        config, plugin_dirs = load_runtime_config()
    except ConfigError as exc:
        print(f"配置加载失败: {mask_secrets(str(exc))}", file=sys.stderr)
        return 1

    runtime = build_hub_runtime(config)
    try:
        if config.mcp_port == config.http_port:
            asyncio.run(_serve_single_port(config, runtime, plugin_dirs))
        else:
            asyncio.run(_serve_dual_port(config, runtime, plugin_dirs))
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
        return code
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
