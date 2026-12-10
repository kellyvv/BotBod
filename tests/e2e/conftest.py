"""BotBod 端到端黑盒测试全局公共夹具与隔离沙箱配置。"""

from __future__ import annotations

import contextlib
import importlib
import ipaddress
import socket
import tempfile
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from tests.e2e.drivers.c99_runner import C99Runner
from tests.e2e.drivers.cli_and_web_driver import (
    DEFAULT_REPO_ROOT,
    CliAndWebDriver,
    resolve_venv_python,
)
from tests.e2e.drivers.hub_harness import (
    HubConfigSpec,
    HubProcessHarness,
    IsolatedHubPaths,
    alloc_free_port,
    alloc_free_ports,
)

REPO_ROOT = DEFAULT_REPO_ROOT
E2E_ROOT = Path(__file__).resolve().parent
FIXTURES_DIR = E2E_ROOT / "fixtures"

_LOOPBACK_HOST_LITERALS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0", "::", ""})


def _is_loopback_target(host: Any) -> bool:
    """判定连接目标主机是否属于本地环回安全地址。"""
    if not isinstance(host, str):
        return True
    cleaned = host.strip().lower()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0]
    if cleaned in _LOOPBACK_HOST_LITERALS:
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def _enforce_loopback_address(sock: socket.socket, address: Any) -> None:
    """在离线测试期间阻断向非环回外部地址发起 TCP/UDP 直连。"""
    if sock.family not in (socket.AF_INET, socket.AF_INET6):
        return
    if isinstance(address, tuple) and address:
        host = address[0]
        if not _is_loopback_target(host):
            raise RuntimeError(
                f"离线测试沙箱禁止直连非环回外部地址: {address!r}"
            )


@pytest.fixture(autouse=True)
def offline_env_guard(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """每个测试用例自动生效的纯离线环境变量清理与外部直连阻断守卫。"""
    for proxy_var in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        monkeypatch.delenv(proxy_var, raising=False)

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,::1")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost,::1")
    monkeypatch.setenv("BOTBOD_DISABLE_PUBLIC_ENDPOINTS", "1")
    monkeypatch.setenv("BOTBOD_OFFLINE_TEST", "1")

    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex

    def _guarded_connect(self: socket.socket, address: Any) -> None:
        _enforce_loopback_address(self, address)
        return orig_connect(self, address)

    def _guarded_connect_ex(self: socket.socket, address: Any) -> int:
        _enforce_loopback_address(self, address)
        return orig_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _guarded_connect_ex)
    yield


@pytest.fixture(scope="session")
def repo_root() -> Path:
    """返回 BotBod 仓库根目录路径。"""
    return REPO_ROOT


@pytest.fixture(scope="session")
def venv_python() -> Path:
    """返回项目虚拟环境 Python 解释器路径。"""
    return resolve_venv_python(REPO_ROOT)


@pytest.fixture(scope="session")
def fixtures_dir() -> Path:
    """返回静态无害测试夹具目录路径。"""
    return FIXTURES_DIR


@pytest.fixture
def free_port() -> int:
    """分配单个本地回环空闲 TCP 端口。"""
    return alloc_free_port()


@pytest.fixture
def free_port_factory() -> Callable[[int], list[int]]:
    """返回批量分配互不冲突本地回环端口的工厂函数。"""

    def _alloc(count: int = 1) -> list[int]:
        return alloc_free_ports(count)

    return _alloc


@pytest.fixture(scope="session")
def cli_driver() -> CliAndWebDriver:
    """提供合规扫描、向量自检、Node 网页测试与部署验证驾驶器。"""
    return CliAndWebDriver(repo_root=REPO_ROOT)


@pytest.fixture(scope="session")
def c99_runner() -> C99Runner:
    """提供支持 -Werror 与内存检测的 C99 宿主侧编译执行器。"""
    return C99Runner()


@pytest.fixture
def hub_paths(tmp_path: Path) -> IsolatedHubPaths:
    """为单个测试提供全新的隔离中枢运行目录集合。"""
    return IsolatedHubPaths.create(tmp_path / "hub_sandbox")


@pytest.fixture
async def hub_factory(tmp_path: Path) -> AsyncIterator[Callable[..., Any]]:
    """提供可按测试需求多次拉起隔离中枢并确保退出自动回收的异步工厂夹具。"""
    created: list[HubProcessHarness] = []
    counter = 0

    async def _spawn_hub(
        config: HubConfigSpec | None = None,
        *,
        sub_name: str | None = None,
        start: bool = True,
        startup_timeout_s: float = 10.0,
        **overrides: Any,
    ) -> HubProcessHarness:
        nonlocal counter
        counter += 1
        sandbox_name = sub_name or f"hub_instance_{counter}"
        paths = IsolatedHubPaths.create(tmp_path / sandbox_name)

        effective_cfg = config if config is not None else HubConfigSpec()
        if overrides:
            effective_cfg = replace(effective_cfg, **overrides)

        harness = HubProcessHarness(
            paths=paths,
            config=effective_cfg,
            repo_root=REPO_ROOT,
        )
        created.append(harness)
        if start:
            await harness.start(startup_timeout_s=startup_timeout_s)
        return harness

    try:
        yield _spawn_hub
    finally:
        for harness in reversed(created):
            with contextlib.suppress(Exception):
                await harness.stop()
            harness.stop_sync()


@pytest.fixture
async def isolated_hub(hub_factory: Callable[..., Any]) -> AsyncIterator[HubProcessHarness]:
    """提供默认配置且已就绪的单个隔离中枢实例。"""
    harness = await hub_factory()
    yield harness


class ComplianceSampleFactory:
    """在 tmp_path 动态合成五项合规正反例测试样本的工厂，源码零禁忌明文。"""

    def __init__(self, repo_root: Path = REPO_ROOT) -> None:
        self.repo_root = repo_root

    @staticmethod
    def write_text(root: Path, rel_path: str, content: str) -> Path:
        """在目标根目录内安全写入文本样本文件。"""
        target = root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    @staticmethod
    def write_bytes(root: Path, rel_path: str, data: bytes) -> Path:
        """在目标根目录内安全写入二进制样本文件。"""
        target = root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def create_clean_workspace(self, root: Path) -> Path:
        """在指定临时根目录创建一套完全合规的纯自主模拟工程文件树。"""
        self.write_text(root, "hub/app.py", "print('botbod isolated test')\n")
        self.write_text(root, "spec/v1/schema.json", '{"title": "BotBod"}\n')
        self.write_text(
            root,
            "docs/adr/ADR-0001.md",
            "# ADR-0001\n\nBotBod 全面自主化架构与五项合规守卫策略。\n",
        )
        self.write_text(
            root,
            "firmware/botbod-esp32/sdkconfig.defaults",
            (
                "CONFIG_IDF_TARGET=\"esp32s3\"\n"
                "CONFIG_PARTITION_TABLE_CUSTOM=y\n"
                "CONFIG_PARTITION_TABLE_CUSTOM_FILENAME=\"partitions.csv\"\n"
            ),
        )
        return root

    def inject_r1_avatar_filename(
        self, root: Path, rel_path: str | None = None
    ) -> Path:
        """合成触发 R1 非开源形象文件名拦截的样本文件。"""
        target_rel = rel_path or ("firmware/assets/" + ("jolly" + "bot") + ".gif")
        return self.write_text(root, target_rel, "synthetic-avatar-data")

    def inject_r1_avatar_reference(
        self, root: Path, rel_path: str = "hub/avatar_ref.py"
    ) -> Path:
        """合成触发 R1 禁用形象源码引用的样本文件。"""
        brand = "jolly" + "bot"
        return self.write_text(root, rel_path, f"DEFAULT_AVATAR = '{brand}'\n")

    def inject_r1_legacy_wrapper_missing_pixel_avatar(self, root: Path) -> Path:
        """合成触发遗留包装目录缺少开源像素形象启用配置的合规反例样本。"""
        legacy_dir = "firmware/" + "esp32-" + "wrapper"
        cfg_key = "CONFIG_" + "MUSE" + "_PIXEL_AVATAR"
        return self.write_text(
            root,
            f"{legacy_dir}/sdkconfig.defaults",
            f"CONFIG_HOMEHUB_CUSTOM_SERVER_HOSTS=y\n{cfg_key}=n\n",
        )

    def inject_r2_wakeword_enabled(
        self,
        root: Path,
        rel_path: str = "firmware/botbod-esp32/sdkconfig.defaults",
    ) -> Path:
        """合成触发 R2 启用违禁唤醒词开关的配置样本。"""
        ww_key = "CONFIG_" + "MUSE_" + "WAKEWORD_ENABLE"
        return self.write_text(
            root,
            rel_path,
            f"CONFIG_PARTITION_TABLE_CUSTOM=y\n{ww_key}=y\n",
        )

    def inject_r2_wakeword_model(self, root: Path) -> Path:
        """合成触发 R2 唤醒词模型文件名的样本。"""
        stem = "hey_" + "muse"
        return self.write_text(root, f"firmware/assets/{stem}.pte", "synthetic-pte")

    def inject_r2_wakeword_phrase(
        self, root: Path, rel_path: str = "hub/wake_phrase.py"
    ) -> Path:
        """合成触发 R2 品牌唤醒词短语文本拦截的样本。"""
        phrase = "hey " + "muse"
        return self.write_text(root, rel_path, f'WAKE_WORD = "{phrase}"\n')

    def inject_r3_dev_key_filename_and_config(
        self,
        root: Path,
        *,
        key_dir: str = "certs",
        config_rel: str = "firmware/botbod-esp32/sdkconfig.defaults",
    ) -> tuple[Path, Path]:
        """合成触发 R3 违禁公开开发私钥文件名与安全启动配置绑定的样本。"""
        dev_name = "dev_signing_" + "key.pem"
        key_path = self.write_text(root, f"{key_dir}/{dev_name}", "synthetic-dev-key-placeholder\n")
        cfg_path = self.write_text(
            root,
            config_rel,
            f'CONFIG_SECURE_BOOT_SIGNING_KEY="{dev_name}"\n',
        )
        return key_path, cfg_path

    def inject_r3_markdown_pem_block(
        self,
        root: Path,
        rel_path: str = "docs/leaked_key.md",
    ) -> Path:
        """现场生成临时 RSA PEM 私钥并写入 Markdown，验证 R3 文档私钥块零容忍拦截。"""
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem_text = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("ascii")
        return self.write_text(root, rel_path, f"# 误贴私钥\n\n```\n{pem_text}```\n")

    def create_clean_custom_key_pem(
        self, root: Path, rel_path: str = "certs/botbod_custom_release.pem"
    ) -> Path:
        """现场生成全新自主 RSA PEM 文件，作为合规正例。"""
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        return self.write_bytes(root, rel_path, pem)

    def inject_r4_gpl_codec_file(self, root: Path) -> Path:
        """合成触发 R4 禁用 GPL 视频编码文件名规则的样本。"""
        codec = "x" + "264"
        return self.write_text(root, f"companion/mg{codec}.c", "/* synthetic */\n")

    def inject_r4_gpl_codec_flag(
        self, root: Path, rel_path: str = "companion/CMakeLists.txt"
    ) -> Path:
        """合成触发 R4 禁用 GPL 视频编码链接参数规则的样本。"""
        codec = "x" + "264"
        return self.write_text(root, rel_path, f"target_link_libraries(app -l{codec})\n")

    def inject_r5_proprietary_token(
        self,
        root: Path,
        rel_path: str = "hub/leaked_auth.py",
        *,
        token_body_len: int = 43,
    ) -> tuple[Path, str]:
        """在隔离目录动态拼接写入疑似真实专有令牌，返回文件路径与动态字符串。"""
        prefix = "mg" + "st_"
        token = prefix + ("A" * token_body_len)
        path = self.write_text(root, rel_path, f'TOKEN = "{token}"\n')
        return path, token

    def inject_r5_proprietary_prefix(
        self, root: Path, rel_path: str = "hub/prefix_ref.py"
    ) -> Path:
        """在隔离目录动态拼接写入专有令牌短前缀样本。"""
        prefix = "mg" + "st_"
        return self.write_text(root, rel_path, f'PFX = "{prefix}"\n')

    def inject_r5_proprietary_domain(
        self,
        root: Path,
        *,
        domain_index: int = 0,
        rel_path: str = "hub/domain_ref.py",
    ) -> tuple[Path, str]:
        """在隔离目录动态拼接写入四个专有控制面域名之一。"""
        domains = (
            "gadgets." + "muse.ai",
            "api." + "muse.ai",
            "hatch-api." + "meta.ai",
            "hatch." + "metaaivm.com",
        )
        domain = domains[domain_index]
        path = self.write_text(root, rel_path, f'ENDPOINT = "https://{domain}/v1"\n')
        return path, domain

    def inject_symlink_escape(
        self,
        root: Path,
        outside_dir: Path,
        rel_path: str = "hub/escape_link",
    ) -> Path:
        """在临时目录内创建软链接，用于黑盒验证 SYMLINK-GUARD 拦截能力。"""
        target = root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(outside_dir)
        return target


@pytest.fixture(scope="session")
def compliance_sample_factory() -> ComplianceSampleFactory:
    """提供合规扫描正反例动态合成工厂夹具。"""
    return ComplianceSampleFactory(repo_root=REPO_ROOT)


def _resolve_stub_object(
    module_candidates: tuple[str, ...],
    symbol_candidates: tuple[str, ...],
) -> Any:
    """延迟导入测试桩符号，兼容聚合模块与按桩拆分模块布局。"""
    last_error: Exception | None = None
    for mod_name in module_candidates:
        try:
            module = importlib.import_module(mod_name)
        except ModuleNotFoundError as exc:
            last_error = exc
            continue
        for sym in symbol_candidates:
            if hasattr(module, sym):
                return getattr(module, sym)
    raise RuntimeError(
        f"未找到仿真桩实现（已尝试模块: {module_candidates}, 符号: {symbol_candidates}, "
        f"最后错误: {last_error}）"
    )


async def _enter_stub_lifecycle(stub_obj: Any, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
    """统一托管仿真桩对象的创建、启动与清理生命周期。"""
    instance = stub_obj(*args, **kwargs) if callable(stub_obj) else stub_obj
    if hasattr(instance, "__aenter__") and hasattr(instance, "__aexit__"):
        async with instance as entered:
            yield entered
        return
    if hasattr(instance, "start"):
        res = instance.start()
        if hasattr(res, "__await__"):
            await res
    try:
        yield instance
    finally:
        if hasattr(instance, "stop"):
            stop_res = instance.stop()
            if hasattr(stop_res, "__await__"):
                await stop_res
        elif hasattr(instance, "close"):
            close_res = instance.close()
            if hasattr(close_res, "__await__"):
                await close_res


@pytest.fixture
async def grok_stub() -> AsyncIterator[Any]:
    """S1 xAI Grok Bot Standard Webhooks 仿真桩夹具。"""
    cls = _resolve_stub_object(
        ("tests.e2e.stubs.cloud_simulators", "tests.e2e.stubs.grok_webhook_stub"),
        ("GrokWebhookSimulator", "GrokWebhookStub", "GrokStub"),
    )
    async for inst in _enter_stub_lifecycle(cls):
        yield inst


@contextlib.contextmanager
def _short_unix_socket_dir(
    tmp_path: Path, filename: str = "local_companion.sock"
) -> Iterator[Path]:
    """确保 Unix 域套接字完整路径不超过 macOS 104 字节 sun_path 上限。"""
    preferred = tmp_path / "sockets"
    preferred.mkdir(parents=True, exist_ok=True)
    if len(str(preferred / filename).encode("utf-8")) <= 92:
        yield preferred
        return
    with tempfile.TemporaryDirectory(prefix="bb_s_") as short_dir:
        yield Path(short_dir)


@pytest.fixture
async def local_companion_stub(tmp_path: Path) -> AsyncIterator[Any]:
    """S2 本地伴侣 Unix 域套接字守护进程仿真桩夹具。"""
    cls = _resolve_stub_object(
        ("tests.e2e.stubs.cloud_simulators",),
        ("LocalCompanionSocketSimulator",),
    )
    with _short_unix_socket_dir(tmp_path, "lc.sock") as sock_dir:
        socket_path = sock_dir / "lc.sock"
        async for inst in _enter_stub_lifecycle(cls, socket_path=socket_path):
            yield inst


@pytest.fixture
async def slack_stub() -> AsyncIterator[Any]:
    """S3 OpenAI Dots Slack 频道桥仿真桩夹具。"""
    cls = _resolve_stub_object(
        ("tests.e2e.stubs.cloud_simulators", "tests.e2e.stubs.slack_dots_stub"),
        ("SlackDotsSimulator", "SlackDotsStub", "SlackStub"),
    )
    async for inst in _enter_stub_lifecycle(cls):
        yield inst


@pytest.fixture
async def feishu_dingtalk_stub() -> AsyncIterator[Any]:
    """S4 字节小豆飞书/钉钉开放平台仿真桩夹具。"""
    cls = _resolve_stub_object(
        ("tests.e2e.stubs.cloud_simulators", "tests.e2e.stubs.feishu_dingtalk_stub"),
        ("FeishuDingtalkSimulator", "FeishuDingtalkStub", "XiaodouBridgeStub"),
    )
    async for inst in _enter_stub_lifecycle(cls):
        yield inst


@pytest.fixture
async def coze_stub() -> AsyncIterator[Any]:
    """S5 字节扣子 SSE 与实时语音 WSS 仿真桩夹具。"""
    cls = _resolve_stub_object(
        ("tests.e2e.stubs.cloud_simulators", "tests.e2e.stubs.coze_stream_stub"),
        ("CozeStreamSimulator", "CozeStreamStub", "CozeStub"),
    )
    async for inst in _enter_stub_lifecycle(cls):
        yield inst


@pytest.fixture
async def media_stub() -> AsyncIterator[Any]:
    """确定性本地 STT 与 TTS 媒体仿真桩夹具。"""
    cls = _resolve_stub_object(
        ("tests.e2e.stubs.media_stubs", "tests.e2e.stubs.deterministic_media_stub"),
        ("DeterministicMediaStubServer", "DeterministicMediaStub", "MediaStub"),
    )
    async for inst in _enter_stub_lifecycle(cls):
        yield inst


@pytest.fixture
async def cloud_simulators(tmp_path: Path) -> AsyncIterator[Any]:
    """一次性聚合启停全部五大云端仿真桩的集群夹具（含 .s1 至 .s5）。"""
    cls = _resolve_stub_object(
        ("tests.e2e.stubs.cloud_simulators",),
        ("CloudSimulatorCluster",),
    )
    with _short_unix_socket_dir(tmp_path, "local_companion.sock") as sock_dir:
        async for inst in _enter_stub_lifecycle(cls, tmp_dir=sock_dir):
            yield inst


@pytest.fixture(scope="session")
def abi_probe_plugin_dir() -> Path:
    """返回用于黑盒验证 Adapter-ABI/1.0 公共底座的虚拟试验插件目录路径。"""
    target = E2E_ROOT / "stubs" / "abi_probe_plugin"
    if not target.is_dir():
        raise RuntimeError(f"虚拟试验插件目录尚未就绪: {target}")
    return target
