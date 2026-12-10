"""C99 协议核与固件宿主侧扩展编译执行驾驶器。"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CompileResult:
    """C99 编译执行结果。"""

    compiler: str
    command: list[str]
    returncode: int
    stdout: str
    stderr: str
    output_path: Path
    duration_s: float

    @property
    def succeeded(self) -> bool:
        """返回编译是否成功。"""
        return self.returncode == 0


@dataclass(frozen=True)
class ExecResult:
    """已编译二进制可执行程序的运行结果。"""

    command: list[str]
    returncode: int
    stdout: str
    stderr: str
    duration_s: float


class C99CompilationError(RuntimeError):
    """C99 编译失败异常，携带完整的编译器外部输出诊断信息。"""

    def __init__(self, result: CompileResult) -> None:
        self.result = result
        cmd_str = " ".join(result.command)
        super().__init__(
            f"C99 编译失败（退出码 {result.returncode}）\n"
            f"命令: {cmd_str}\n"
            f"标准输出:\n{result.stdout}\n"
            f"标准错误:\n{result.stderr}"
        )


def find_c_compiler(prefer: Sequence[str] = ("clang", "gcc")) -> str:
    """按优先级探测可用的系统 C 编译器。"""
    for candidate in prefer:
        found = shutil.which(candidate)
        if found:
            return found
    raise RuntimeError(f"未找到可用 C 编译器（已尝试: {', '.join(prefer)}）")


class C99Runner:
    """面向 4G C99 协议核及固件宿主扩展夹具的黑盒编译执行器。"""

    def __init__(
        self,
        compiler: str | None = None,
        *,
        default_sanitizers: bool = True,
        default_strict: bool = True,
    ) -> None:
        self.compiler = compiler or find_c_compiler()
        self.default_sanitizers = default_sanitizers
        self.default_strict = default_strict

    def compile(
        self,
        sources: Sequence[Path | str],
        output_path: Path,
        *,
        include_dirs: Sequence[Path | str] = (),
        defines: dict[str, str | None] | None = None,
        extra_flags: Sequence[str] = (),
        sanitizers: bool | None = None,
        strict_warnings: bool | None = None,
        link_libs: Sequence[str] = (),
        compile_only: bool = False,
        cwd: Path | None = None,
        timeout_s: float = 60.0,
        check: bool = True,
    ) -> CompileResult:
        """使用 C99 标准编译指定源文件集合至隔离输出路径。"""
        if not sources:
            raise ValueError("sources 不能为空")

        out_path = Path(output_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        use_strict = self.default_strict if strict_warnings is None else strict_warnings
        use_san = self.default_sanitizers if sanitizers is None else sanitizers

        cmd: list[str] = [self.compiler, "-std=c99"]
        if use_strict:
            cmd.extend(["-Wall", "-Wextra", "-Werror"])
        if use_san:
            cmd.extend(["-fsanitize=address,undefined", "-fno-omit-frame-pointer"])
        if compile_only:
            cmd.append("-c")

        for inc in include_dirs:
            cmd.extend(["-I", str(inc)])

        if defines:
            for key, val in defines.items():
                if val is None:
                    cmd.append(f"-D{key}")
                else:
                    cmd.append(f"-D{key}={val}")

        cmd.extend(extra_flags)
        cmd.extend(str(Path(src)) for src in sources)
        cmd.extend(["-o", str(out_path)])
        if not compile_only:
            for lib in link_libs:
                cmd.append(f"-l{lib}")

        started = time.monotonic()
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        duration = time.monotonic() - started

        result = CompileResult(
            compiler=self.compiler,
            command=cmd,
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            output_path=out_path,
            duration_s=duration,
        )
        if check and not result.succeeded:
            raise C99CompilationError(result)
        return result

    def run(
        self,
        binary_path: Path,
        *,
        args: Sequence[str] = (),
        stdin_data: bytes | str | None = None,
        env: dict[str, str] | None = None,
        cwd: Path | None = None,
        timeout_s: float = 30.0,
    ) -> ExecResult:
        """执行已编译的宿主二进制程序并捕获标准输出、标准错误与退出码。"""
        bin_path = Path(binary_path)
        if not bin_path.is_file():
            raise FileNotFoundError(f"待执行的可执行文件不存在: {bin_path}")

        run_env = os.environ.copy()
        for proxy_var in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
        ):
            run_env.pop(proxy_var, None)
        run_env.setdefault("UBSAN_OPTIONS", "print_stacktrace=1:halt_on_error=1")
        if env:
            run_env.update(env)

        cmd = [str(bin_path), *args]
        input_bytes = (
            stdin_data.encode("utf-8") if isinstance(stdin_data, str) else stdin_data
        )

        started = time.monotonic()
        proc = subprocess.run(
            cmd,
            input=input_bytes,
            cwd=str(cwd) if cwd else None,
            env=run_env,
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )
        duration = time.monotonic() - started

        return ExecResult(
            command=cmd,
            returncode=proc.returncode,
            stdout=proc.stdout.decode("utf-8", errors="replace"),
            stderr=proc.stderr.decode("utf-8", errors="replace"),
            duration_s=duration,
        )

    def compile_and_run(
        self,
        sources: Sequence[Path | str],
        output_binary: Path,
        *,
        include_dirs: Sequence[Path | str] = (),
        defines: dict[str, str | None] | None = None,
        extra_flags: Sequence[str] = (),
        sanitizers: bool | None = None,
        strict_warnings: bool | None = None,
        link_libs: Sequence[str] = (),
        args: Sequence[str] = (),
        stdin_data: bytes | str | None = None,
        env: dict[str, str] | None = None,
        cwd: Path | None = None,
        compile_timeout_s: float = 60.0,
        run_timeout_s: float = 30.0,
        check_compile: bool = True,
    ) -> tuple[CompileResult, ExecResult | None]:
        """将源文件编译为二进制并在隔离环境运行，返回编译与运行双结果。"""
        compile_res = self.compile(
            sources,
            output_binary,
            include_dirs=include_dirs,
            defines=defines,
            extra_flags=extra_flags,
            sanitizers=sanitizers,
            strict_warnings=strict_warnings,
            link_libs=link_libs,
            compile_only=False,
            cwd=cwd,
            timeout_s=compile_timeout_s,
            check=check_compile,
        )
        if not compile_res.succeeded:
            return compile_res, None
        exec_res = self.run(
            compile_res.output_path,
            args=args,
            stdin_data=stdin_data,
            env=env,
            cwd=cwd,
            timeout_s=run_timeout_s,
        )
        return compile_res, exec_res
