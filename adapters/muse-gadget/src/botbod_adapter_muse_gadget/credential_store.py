"""MUSE 轮转凭证 0600 原子持久化、多代指纹仲裁、单飞刷新锁与跨进程单活防互踢锁。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import socket
import tempfile
import threading
import time
import weakref
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - 仅非 POSIX 平台回退
    _fcntl = None  # type: ignore[assignment]

from ._sdk_compat import AdapterErrorCode
from .config import (
    DEFAULT_API_URL_V2,
    DEFAULT_NOISE_HOST,
    MuseGadgetConfig,
    parse_credentials_json,
)
from .errors import make_muse_error

SCHEMA_VERSION = 1
MAX_KNOWN_FINGERPRINTS = 8
_CREDENTIAL_SECRET_KEYS = frozenset({"access_token", "refresh_token", "credentials_json"})

SecretPersister = Callable[[Mapping[str, str], Mapping[str, str] | None], bool]

# 按事件循环 + 状态文件路径索引的模块级单飞刷新锁（跨实例共享，防止热重载并发双刷与跨循环污染）
_MODULE_REFRESH_LOCKS_GUARD = threading.Lock()
_MODULE_REFRESH_LOCKS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[str, asyncio.Lock]
] = weakref.WeakKeyDictionary()
# 非 POSIX 平台跨线程/单活降级锁表
_FALLBACK_ACTIVE_LOCKS_GUARD = threading.Lock()
_FALLBACK_ACTIVE_LOCK_PATHS: set[str] = set()
_FALLBACK_REFRESH_THREAD_LOCKS: dict[str, threading.Lock] = {}
# 同进程内跨协程正在持有刷新文件锁的路径集合与延迟清密标记（杜绝事件循环主线程自锁）
_IN_PROCESS_FLOCK_GUARD = threading.Lock()
_IN_PROCESS_FLOCK_HELD: set[str] = set()
_PENDING_CLEAR_PATHS: set[str] = set()


def _get_module_refresh_lock(lock_key: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    with _MODULE_REFRESH_LOCKS_GUARD:
        per_loop = _MODULE_REFRESH_LOCKS.get(loop)
        if per_loop is None:
            per_loop = {}
            _MODULE_REFRESH_LOCKS[loop] = per_loop
        lock = per_loop.get(lock_key)
        if lock is None:
            lock = asyncio.Lock()
            per_loop[lock_key] = lock
        return lock


def _flock_ex_blocking(fd: int) -> None:
    if _fcntl is not None:
        _fcntl.flock(fd, _fcntl.LOCK_EX)


def _flock_ex_nonblocking(fd: int) -> None:
    if _fcntl is not None:
        _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)


def _flock_unlock(fd: int) -> None:
    if _fcntl is not None:
        _fcntl.flock(fd, _fcntl.LOCK_UN)


def _get_fallback_refresh_lock(lock_path: Path) -> threading.Lock:
    key = str(lock_path.resolve())
    with _FALLBACK_ACTIVE_LOCKS_GUARD:
        lock = _FALLBACK_REFRESH_THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _FALLBACK_REFRESH_THREAD_LOCKS[key] = lock
        return lock


def normalize_refresh_token_raw(refresh_token: str) -> str:
    """剥离可选的 hatch_refresh: 前缀并去除首尾空白。"""
    cleaned = refresh_token.strip()
    if ":" in cleaned:
        return cleaned.rsplit(":", 1)[-1].strip()
    return cleaned


def compute_refresh_fingerprint(refresh_token: str) -> str:
    """计算刷新令牌单向 SHA-256 指纹（前 32 位十六进制），绝不保存明文旧令牌。"""
    raw = normalize_refresh_token_raw(refresh_token)
    if not raw:
        return ""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _chmod_best_effort(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def atomic_write_json_0600(target: Path, payload: Mapping[str, Any]) -> None:
    """按 0700 目录 + 临时文件先 fchmod(0600) 再写入 fsync + os.replace 原子落盘。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    _chmod_best_effort(target.parent, 0o700)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        _chmod_best_effort(target, 0o600)
        try:
            dir_fd = os.open(str(target.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@dataclass(slots=True)
class StoredCredentials:
    """内存与磁盘共享的轮转凭证实体。"""

    node_id: str
    access_token: str
    refresh_token: str
    device_id: str = ""
    sdk_token: str = ""
    api_url_v2: str = DEFAULT_API_URL_V2
    noise_host: str = DEFAULT_NOISE_HOST
    generation: int = 1
    seed_fingerprint: str = ""
    known_refresh_fingerprints: list[str] = field(default_factory=list)
    rotated_at_ms: int = 0

    def is_usable(self) -> bool:
        return bool(self.access_token and self.refresh_token and self.node_id)

    def all_known_fingerprints(self) -> set[str]:
        fps: set[str] = set()
        current_fp = compute_refresh_fingerprint(self.refresh_token)
        if current_fp:
            fps.add(current_fp)
        if self.seed_fingerprint:
            fps.add(self.seed_fingerprint)
        for item in self.known_refresh_fingerprints:
            if item:
                fps.add(item)
        return fps

    def to_disk_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "generation": self.generation,
            "seed_fingerprint": self.seed_fingerprint,
            "known_refresh_fingerprints": list(self.known_refresh_fingerprints)[
                -MAX_KNOWN_FINGERPRINTS:
            ],
            "node_id": self.node_id,
            "device_id": self.device_id,
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "sdk_token": self.sdk_token,
            "api_url_v2": self.api_url_v2,
            "noise_host": self.noise_host,
            "rotated_at_ms": self.rotated_at_ms,
        }

    @classmethod
    def from_disk_dict(cls, data: Mapping[str, Any]) -> StoredCredentials | None:
        access = str(data.get("access_token") or data.get("accessToken") or "").strip()
        refresh = str(data.get("refresh_token") or data.get("refreshToken") or "").strip()
        node_id = str(data.get("node_id") or data.get("nodeId") or "").strip()
        if not access or not refresh or not node_id:
            return None
        fp = compute_refresh_fingerprint(refresh)
        raw_known = data.get("known_refresh_fingerprints")
        known_list = (
            [str(x).strip() for x in raw_known if isinstance(x, str) and x.strip()]
            if isinstance(raw_known, list)
            else []
        )
        if fp and fp not in known_list:
            known_list.append(fp)
        seed_fp = str(data.get("seed_fingerprint") or "").strip() or (
            known_list[0] if known_list else fp
        )
        gen = data.get("generation")
        generation = (
            int(gen) if isinstance(gen, int) and not isinstance(gen, bool) and gen >= 1 else 1
        )
        rotated = data.get("rotated_at_ms")
        rotated_at_ms = (
            int(rotated) if isinstance(rotated, int) and not isinstance(rotated, bool) else 0
        )
        return cls(
            node_id=node_id,
            access_token=access,
            refresh_token=refresh,
            device_id=str(data.get("device_id") or data.get("deviceId") or "").strip(),
            sdk_token=str(data.get("sdk_token") or data.get("sdkToken") or "").strip(),
            api_url_v2=str(
                data.get("api_url_v2") or data.get("apiUrlV2") or DEFAULT_API_URL_V2
            ).strip(),
            noise_host=str(
                data.get("noise_host") or data.get("noiseHost") or DEFAULT_NOISE_HOST
            ).strip(),
            generation=generation,
            seed_fingerprint=seed_fp,
            known_refresh_fingerprints=known_list[-MAX_KNOWN_FINGERPRINTS:],
            rotated_at_ms=rotated_at_ms,
        )


class ActiveSessionFileLock:
    """跨进程单活独占文件锁（仅在建连/订阅阶段获取，绝不在适配器 __init__ 获取）。"""

    def __init__(self, state_dir: Path, node_id: str) -> None:
        node_hash = hashlib.sha256(node_id.encode("utf-8")).hexdigest()[:16]
        self.lock_path = state_dir / f"active-{node_hash}.lock"
        self._fd: int | None = None

    @property
    def acquired(self) -> bool:
        return self._fd is not None

    def acquire(self) -> None:
        if self._fd is not None:
            return
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        _chmod_best_effort(self.lock_path.parent, 0o700)
        if _fcntl is None:  # pragma: no cover - 仅非 POSIX 平台回退
            lock_key = str(self.lock_path.resolve())
            with _FALLBACK_ACTIVE_LOCKS_GUARD:
                if lock_key in _FALLBACK_ACTIVE_LOCK_PATHS:
                    raise make_muse_error(
                        AdapterErrorCode.BRIDGE_DISCONNECTED,
                        "检测到同机已存在活跃 MUSE 会话，已拒绝双连防互踢",
                        retryable=False,
                    )
                _FALLBACK_ACTIVE_LOCK_PATHS.add(lock_key)
            self._fd = -1
            return

        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            _flock_ex_nonblocking(fd)
        except BlockingIOError as exc:
            os.close(fd)
            raise make_muse_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                "检测到同机已存在活跃 MUSE 会话，已拒绝双连防互踢",
                retryable=False,
                cause=exc,
            ) from exc
        except OSError as exc:
            os.close(fd)
            raise make_muse_error(
                AdapterErrorCode.INTERNAL_ERROR,
                f"获取跨进程 MUSE 单活锁失败: {exc}",
                retryable=False,
                cause=exc,
            ) from exc
        try:
            meta = json.dumps(
                {
                    "pid": os.getpid(),
                    "host": socket.gethostname(),
                    "acquired_at_ms": int(time.time() * 1000),
                },
                ensure_ascii=False,
            )
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, meta.encode("utf-8"))
        except OSError:
            pass
        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        if fd < 0:  # pragma: no cover - 仅非 POSIX 平台回退
            with _FALLBACK_ACTIVE_LOCKS_GUARD:
                _FALLBACK_ACTIVE_LOCK_PATHS.discard(str(self.lock_path.resolve()))
            return
        try:
            _flock_unlock(fd)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


class MuseCredentialStore:
    """轮转凭证管理器：原子持久化、多代指纹仲裁、CAS 控制台回写与显式清密。"""

    def __init__(self, config: MuseGadgetConfig) -> None:
        self._config = config
        self._state_path = config.resolved_state_path()
        self._refresh_lock_path = self._state_path.parent / ".refresh.lock"
        self._current: StoredCredentials | None = None
        self._persister: SecretPersister | None = None
        self._initialized = False
        self._imported_from_file: str | None = None
        self._cleared_explicitly = False

    @property
    def state_path(self) -> Path:
        return self._state_path

    @property
    def imported_from_file(self) -> str | None:
        return self._imported_from_file

    def bind_secret_persister(self, persister: SecretPersister) -> None:
        """绑定控制面通用 CAS 秘密回写器。"""
        self._persister = persister

    def current_credentials(self) -> StoredCredentials | None:
        return self._current

    def _read_disk_unlocked(self) -> StoredCredentials | None:
        if not self._state_path.is_file():
            return None
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(raw, dict):
            return None
        return StoredCredentials.from_disk_dict(raw)

    def _with_cross_process_refresh_lock(self, fn: Callable[[], Any]) -> Any:
        lock_key = self._lock_key()
        with _IN_PROCESS_FLOCK_GUARD:
            if lock_key in _IN_PROCESS_FLOCK_HELD:
                # 同进程另一协程正异步刷新并持有同文件锁，严禁主线程阻塞等 flock 致死锁
                return fn()
        self._refresh_lock_path.parent.mkdir(parents=True, exist_ok=True)
        _chmod_best_effort(self._refresh_lock_path.parent, 0o700)
        if _fcntl is None:  # pragma: no cover - 仅非 POSIX 平台回退
            with _get_fallback_refresh_lock(self._refresh_lock_path):
                return fn()
        fd = os.open(str(self._refresh_lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            _flock_ex_blocking(fd)
            return fn()
        finally:
            try:
                _flock_unlock(fd)
            except OSError:
                pass
            os.close(fd)

    def _load_import_file_bundle(self) -> dict[str, str]:
        import_path_str = self._config.credentials_import_file
        if not import_path_str:
            return {}
        import_path = Path(import_path_str).expanduser()
        if not import_path.is_file():
            return {}
        raw_text = import_path.read_text(encoding="utf-8")
        bundle = parse_credentials_json(raw_text)
        if bundle:
            self._imported_from_file = str(import_path)
        return bundle

    def resolve_and_sync(self) -> StoredCredentials | None:
        """执行启动/热重载四分支合并仲裁（惰性调用，绝不在 __init__ 内执行）。"""
        if self._cleared_explicitly:
            self._current = None
            self._initialized = True
            return None

        def _do_resolve() -> StoredCredentials | None:
            disk = self._read_disk_unlocked()

            access = self._config.access_token
            refresh = self._config.refresh_token
            node_id = self._config.node_id
            device_id = self._config.device_id
            sdk_token = self._config.sdk_token

            # 若提供一次性导入文件且主入参未提供明文令牌，则读取导入文件
            if not (access and refresh) and self._config.explicit_import_file_provided:
                imported = self._load_import_file_bundle()
                access = access or imported.get("access_token", "")
                refresh = refresh or imported.get("refresh_token", "")
                node_id = node_id or imported.get("node_id", "")
                device_id = device_id or imported.get("device_id", "")
                sdk_token = sdk_token or imported.get("sdk_token", "")

            has_incoming_tokens = bool(access or refresh)

            # 情况 A：控制台托管模式且入参无任何凭证 -> 绝不复活磁盘旧态（含配置自定义状态路径场景）
            if not has_incoming_tokens:
                if self._persister is not None and not self._config.explicit_import_file_provided:
                    self._remove_state_file_unlocked()
                    return None
                # 情况 B：纯 CLI / 独立状态文件路径模式 -> 合法加载磁盘持久化凭证
                if disk is not None and disk.is_usable():
                    return disk
                return None

            incoming_fp = compute_refresh_fingerprint(refresh)
            matches_disk_lineage = bool(
                disk is not None and incoming_fp and incoming_fp in disk.all_known_fingerprints()
            )

            # 情况 C：入参指纹命中历史代 -> 沿用最新轮转对并 CAS 反向回写控制台（可补齐 node_id）
            if matches_disk_lineage:
                assert disk is not None
                if self._persister is not None and (
                    disk.refresh_token != refresh or disk.access_token != access
                ):
                    try:
                        self._persister(
                            {
                                "access_token": disk.access_token,
                                "refresh_token": disk.refresh_token,
                            },
                            {"refresh_token": refresh},
                        )
                    except Exception:  # noqa: BLE001
                        pass
                return disk

            # 全新凭证严禁借用磁盘上旧账号的 node_id，必须显式提供或由 device_id 推导
            if not (access and refresh and node_id):
                return None

            # 情况 D：全新凭证 -> 重置代际 generation=1 与种子指纹并 0600 原子落盘
            fresh = StoredCredentials(
                node_id=node_id,
                access_token=access,
                refresh_token=refresh,
                device_id=device_id,
                sdk_token=sdk_token,
                api_url_v2=self._config.api_url_v2,
                noise_host=self._config.noise_host,
                generation=1,
                seed_fingerprint=incoming_fp,
                known_refresh_fingerprints=[incoming_fp] if incoming_fp else [],
                rotated_at_ms=int(time.time() * 1000),
            )
            atomic_write_json_0600(self._state_path, fresh.to_disk_dict())
            return fresh

        self._current = self._with_cross_process_refresh_lock(_do_resolve)
        self._initialized = True
        return self._current

    def _remove_state_file_unlocked(self) -> None:
        try:
            self._state_path.unlink(missing_ok=True)
        except OSError:
            pass

    def clear_persisted_secrets(self, cleared_keys: Collection[str] | None = None) -> None:
        """控制台显式清密钩子：清理本地轮转状态文件，彻底杜绝旧缓存复活与同进程事件循环死锁。"""
        if cleared_keys is not None:
            normalized = {str(k).strip() for k in cleared_keys if str(k).strip()}
            if normalized and not (normalized & _CREDENTIAL_SECRET_KEYS):
                return

        self._current = None
        self._cleared_explicitly = True
        lock_key = self._lock_key()
        with _IN_PROCESS_FLOCK_GUARD:
            in_flight_here = lock_key in _IN_PROCESS_FLOCK_HELD
            if in_flight_here:
                _PENDING_CLEAR_PATHS.add(lock_key)
        if in_flight_here:
            # 同进程正处于在途刷新，立即可见地删除旧状态文件，并由刷新收尾阶段二次强制校验拒写
            self._remove_state_file_unlocked()
            return

        def _do_clear() -> None:
            self._remove_state_file_unlocked()

        self._with_cross_process_refresh_lock(_do_clear)

    def _lock_key(self) -> str:
        # 统一以规范化状态文件路径为键，避免刷新前后 node_id 尚未加载导致锁键漂移
        return str(self._state_path.resolve())

    async def wait_inflight_refresh(self) -> None:
        """等待同一状态文件正在进行的刷新写盘临界区完成后再退出。"""
        async_lock = _get_module_refresh_lock(self._lock_key())
        async with async_lock:
            return None

    async def refresh_if_stale(
        self,
        seen_generation: int,
        refresher: Callable[[StoredCredentials], Awaitable[tuple[str, str]]],
    ) -> StoredCredentials:
        """进程内 Single-Flight + 异步化跨进程文件锁串行执行一次性令牌轮转与 0600 原子落盘。"""
        if not self._initialized:
            self.resolve_and_sync()
        if self._current is None or not self._current.is_usable():
            raise make_muse_error(
                AdapterErrorCode.AUTH_INVALID,
                "未配置有效的 MUSE 配对凭证，无法刷新令牌",
                retryable=False,
            )

        lock_key = self._lock_key()
        async_lock = _get_module_refresh_lock(lock_key)
        async with async_lock:
            # 1. 先检查同进程其他协程是否已率先完成轮转
            if self._cleared_explicitly:
                raise make_muse_error(
                    AdapterErrorCode.AUTH_INVALID,
                    "当前凭证已被清除，拒绝执行令牌轮转",
                    retryable=False,
                )
            if self._current is not None and self._current.generation > seen_generation:
                return self._current

            # 2. 在工作线程获取跨进程排他锁（绝不阻塞 asyncio 事件循环），再重读磁盘核验
            self._refresh_lock_path.parent.mkdir(parents=True, exist_ok=True)
            _chmod_best_effort(self._refresh_lock_path.parent, 0o700)
            fd: int | None = None
            fallback_lock: threading.Lock | None = None
            if _fcntl is not None:
                fd = os.open(str(self._refresh_lock_path), os.O_CREAT | os.O_RDWR, 0o600)
                await asyncio.to_thread(_flock_ex_blocking, fd)
            else:  # pragma: no cover - 仅非 POSIX 平台回退
                fallback_lock = _get_fallback_refresh_lock(self._refresh_lock_path)
                await asyncio.to_thread(fallback_lock.acquire)

            with _IN_PROCESS_FLOCK_GUARD:
                _IN_PROCESS_FLOCK_HELD.add(lock_key)

            try:
                disk = self._read_disk_unlocked()
                active = self._current
                if active is None or not active.is_usable() or self._cleared_explicitly:
                    raise make_muse_error(
                        AdapterErrorCode.AUTH_INVALID,
                        "当前凭证已失效或被清除，无法刷新令牌",
                        retryable=False,
                    )
                if disk is not None and disk.node_id == active.node_id:
                    disk_fp = compute_refresh_fingerprint(disk.refresh_token)
                    active_fp = compute_refresh_fingerprint(active.refresh_token)
                    if disk.generation > seen_generation or (disk_fp and disk_fp != active_fp):
                        self._current = disk
                        return disk

                old_refresh = active.refresh_token

                new_access, new_refresh = await refresher(active)
                new_access = new_access.strip()
                new_refresh = new_refresh.strip()
                if not new_access or not new_refresh:
                    raise make_muse_error(
                        AdapterErrorCode.PROTOCOL_ERROR,
                        "MUSE 刷新响应缺少有效的 access_token 或 refresh_token",
                        secrets=(
                            active.access_token,
                            active.refresh_token,
                            new_access,
                            new_refresh,
                        ),
                    )

                # 刷新返回后复检：期间若已清密或管理员换绑全新凭证，严禁写盘覆盖/复活
                with _IN_PROCESS_FLOCK_GUARD:
                    pending_cleared = lock_key in _PENDING_CLEAR_PATHS
                if self._cleared_explicitly or pending_cleared:
                    self._remove_state_file_unlocked()
                    self._current = None
                    raise make_muse_error(
                        AdapterErrorCode.AUTH_INVALID,
                        "凭证在令牌轮转期间已被显式清除，已丢弃旧轮转结果防止复活",
                        retryable=False,
                    )

                new_fp = compute_refresh_fingerprint(new_refresh)
                latest_disk = self._read_disk_unlocked()
                if latest_disk is not None:
                    latest_fp = compute_refresh_fingerprint(latest_disk.refresh_token)
                    known_before = active.all_known_fingerprints()
                    if (
                        latest_fp
                        and latest_fp not in known_before
                        and latest_fp != new_fp
                    ):
                        # 磁盘上已被写入与本次刷新无血缘关系的全新凭证（管理员手工换绑），拒绝覆盖
                        self._current = latest_disk
                        return latest_disk

                known = list(active.known_refresh_fingerprints)
                old_fp = compute_refresh_fingerprint(old_refresh)
                if old_fp and old_fp not in known:
                    known.append(old_fp)
                if new_fp and new_fp not in known:
                    known.append(new_fp)
                known = known[-MAX_KNOWN_FINGERPRINTS:]

                updated = StoredCredentials(
                    node_id=active.node_id,
                    access_token=new_access,
                    refresh_token=new_refresh,
                    device_id=active.device_id,
                    sdk_token=active.sdk_token,
                    api_url_v2=active.api_url_v2,
                    noise_host=active.noise_host,
                    generation=active.generation + 1,
                    seed_fingerprint=active.seed_fingerprint or old_fp or new_fp,
                    known_refresh_fingerprints=known,
                    rotated_at_ms=int(time.time() * 1000),
                )

                # 先 0600 原子写盘，再更新内存对象，最后尽力 CAS 回写控制台
                atomic_write_json_0600(self._state_path, updated.to_disk_dict())
                self._current = updated
                if self._persister is not None:
                    try:
                        self._persister(
                            {
                                "access_token": updated.access_token,
                                "refresh_token": updated.refresh_token,
                            },
                            {"refresh_token": old_refresh},
                        )
                    except Exception:  # noqa: BLE001
                        pass
                return updated
            finally:
                with _IN_PROCESS_FLOCK_GUARD:
                    if lock_key in _PENDING_CLEAR_PATHS:
                        _PENDING_CLEAR_PATHS.discard(lock_key)
                        self._remove_state_file_unlocked()
                    _IN_PROCESS_FLOCK_HELD.discard(lock_key)
                if fd is not None:
                    try:
                        _flock_unlock(fd)
                    except OSError:
                        pass
                    os.close(fd)
                elif fallback_lock is not None:  # pragma: no cover
                    fallback_lock.release()


__all__ = [
    "MAX_KNOWN_FINGERPRINTS",
    "SCHEMA_VERSION",
    "ActiveSessionFileLock",
    "MuseCredentialStore",
    "SecretPersister",
    "StoredCredentials",
    "atomic_write_json_0600",
    "compute_refresh_fingerprint",
    "normalize_refresh_token_raw",
]
