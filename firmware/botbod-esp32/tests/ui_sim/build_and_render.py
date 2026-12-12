#!/usr/bin/env python3
# Copyright (c) BotBod Contributors
# SPDX-License-Identifier: Apache-2.0
"""BotBod 主机侧 LVGL 界面渲染预览器：一键构建并出图。

把固件的界面源码原样编译成主机可执行文件，逐个场景渲染 466x466 的 RGB565 帧，
再转成 PNG 效果图，全程不需要真机。

用法（在仓库根目录执行）：
    .venv/bin/python firmware/botbod-esp32/tests/ui_sim/build_and_render.py
    .venv/bin/python firmware/botbod-esp32/tests/ui_sim/build_and_render.py --scenes home,settings

全部产物都写到 firmware/botbod-esp32/build/ui_sim/，该目录已被版本管理忽略。
"""

import argparse
import ast
import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

_RUN_HINT = (
    "请在仓库根目录用虚拟环境运行：.venv/bin/python "
    "firmware/botbod-esp32/tests/ui_sim/build_and_render.py"
)

# 这个判断正是为“误用了系统自带的旧解释器”准备的，代码检查工具嫌它多余，这里明确保留
if sys.version_info < (3, 10):  # noqa: UP036
    print(f"[界面预览器] 失败：需要 Python 3.10 或更新的版本。{_RUN_HINT}", file=sys.stderr)
    raise SystemExit(1)

try:
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont, ImageOps
except ImportError:
    print(
        f"[界面预览器] 失败：当前的 Python 环境里没有 Pillow 或 numpy。{_RUN_HINT}",
        file=sys.stderr,
    )
    raise SystemExit(1) from None

# ---------------------------------------------------------------------------
# 路径与常量
# ---------------------------------------------------------------------------

SIM_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SIM_DIR.parent.parent
REPO_ROOT = PROJECT_DIR.parent.parent
OUT_DIR = PROJECT_DIR / "build" / "ui_sim"
LVGL_DIR = PROJECT_DIR / "managed_components" / "lvgl__lvgl"
LVGL_SRC_DIR = LVGL_DIR / "src"
MAIN_DIR = PROJECT_DIR / "main"
CORE_DIR = PROJECT_DIR / "components" / "botbod_core"
STUB_DIR = SIM_DIR / "stubs"
DEFAULT_AVATAR_IMAGE = REPO_ROOT / "firmware" / "assets" / "src" / "starling" / "master.jpg"

SCREEN_W = 466
SCREEN_H = 466
FRAME_BYTES = SCREEN_W * SCREEN_H * 2

# 单个场景的运行时限（秒）；正常情况下一个场景只需要零点几秒
SCENE_TIMEOUT_S = 120

# 给总览图标注中文说明用的系统字体候选（路径，字体集合内的序号）；一个都找不到时只标场景名
CJK_FONT_CANDIDATES = [
    ("/System/Library/Fonts/Hiragino Sans GB.ttc", 0),
    ("/System/Library/Fonts/PingFang.ttc", 0),
    ("/System/Library/Fonts/STHeiti Medium.ttc", 1),
    ("/System/Library/Fonts/Supplemental/Arial Unicode.ttf", 0),
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 2),
    ("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc", 0),
    ("/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf", 0),
]

# lv_conf.h 里有意与固件配置不同的项，做配置漂移检查时跳过
# 其中 LV_USE_DRAW_SW_ASM 在固件启用 ESP32-S3 自定义汇编宏，主机侧用等效 C 软件渲染，像素结果一致
LV_CONF_INTENTIONAL_DIFF_PREFIXES = (
    "LV_USE_LOG",
    "LV_LOG_",
    "LV_USE_OS",
    "LV_USE_ASSERT_",
    "LV_USE_FREERTOS_TASK_NOTIFY",
    "LV_DRAW_THREAD_",
    "LV_BUILD_",
    "LV_USE_DRAW_SW_ASM",
)

# 这些前缀在固件配置里是“多选一”的选项名，在 LVGL 里却是同名的取值常量，两者不是一回事，不比较
LV_CONF_CHOICE_NAME_PREFIXES = ("LV_OS_", "LV_DRAW_SW_ASM_", "LV_STDLIB_", "LV_TXT_ENC_")

C_KEYWORDS = frozenset(
    "void char short int long float double signed unsigned const volatile static extern inline "
    "struct union enum bool _Bool register restrict return sizeof typedef".split()
)


class BuildError(Exception):
    """构建或渲染失败；异常文本就是给用户看的中文说明。"""


def info(message: str) -> None:
    print(f"[界面预览器] {message}", flush=True)


def warn(message: str) -> None:
    print(f"[界面预览器] 警告：{message}", file=sys.stderr, flush=True)


def passthrough(text: str) -> None:
    """把编译器、链接器或可执行文件的输出原样转给用户，一个字都不改。"""
    if text:
        sys.stderr.write(text if text.endswith("\n") else text + "\n")
        sys.stderr.flush()


def rel(path: Path) -> str:
    """把路径显示成相对仓库根目录的形式，便于阅读。"""
    try:
        return path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return str(path)


# ---------------------------------------------------------------------------
# 工具链与并行编译
# ---------------------------------------------------------------------------


@dataclass
class Toolchain:
    cc: str
    ar: str
    nm: str
    cc_version: str
    std: str
    jobs: int
    verbose: bool


@dataclass
class CompileJob:
    src: Path
    obj: Path
    flags: list[str]
    dep: Path | None = None


@dataclass
class CompileResult:
    job: CompileJob
    returncode: int
    output: str


def find_toolchain(args: argparse.Namespace) -> Toolchain:
    cc = args.cc or os.environ.get("CC") or "cc"
    cc_path = shutil.which(cc)
    if not cc_path:
        raise BuildError(f"找不到 C 编译器 {cc}，请先安装命令行开发工具，或用 --cc 指定编译器")
    tools = {}
    for name in ("ar", "nm"):
        path = shutil.which(name)
        if not path:
            raise BuildError(f"找不到系统工具 {name}，请先安装命令行开发工具")
        tools[name] = path
    proc = subprocess.run([cc_path, "--version"], capture_output=True, text=True, errors="replace")
    version = (proc.stdout or proc.stderr).strip().splitlines()
    return Toolchain(
        cc=cc_path,
        ar=tools["ar"],
        nm=tools["nm"],
        cc_version=version[0] if version else "未知版本",
        std=args.std,
        jobs=max(1, args.jobs),
        verbose=args.verbose,
    )


def compile_one(tc: Toolchain, job: CompileJob) -> CompileResult:
    cmd = [tc.cc, "-c", *job.flags, str(job.src), "-o", str(job.obj)]
    if job.dep is not None:
        cmd += ["-MMD", "-MF", str(job.dep)]
    if tc.verbose:
        info("执行：" + " ".join(cmd))
    proc = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace"
    )
    return CompileResult(job, proc.returncode, proc.stdout or "")


def compile_all(
    tc: Toolchain, jobs: list[CompileJob], progress_every: int = 0
) -> list[CompileResult]:
    """并行编译；有文件失败后不再启动新的编译，已经在跑的让它跑完。"""
    stop = threading.Event()

    def task(job: CompileJob) -> CompileResult | None:
        if stop.is_set():
            return None
        result = compile_one(tc, job)
        if result.returncode != 0:
            stop.set()
        return result

    results: list[CompileResult] = []
    with ThreadPoolExecutor(max_workers=tc.jobs) as pool:
        futures = [pool.submit(task, job) for job in jobs]
        for future in as_completed(futures):
            result = future.result()
            if result is None:
                continue
            results.append(result)
            if progress_every and len(results) % progress_every == 0:
                info(f"  已编译 {len(results)}/{len(jobs)} 个文件")
    return results


# ---------------------------------------------------------------------------
# 第一步：LVGL 静态库（带增量缓存）
# ---------------------------------------------------------------------------


def lvgl_cflags(tc: Toolchain) -> list[str]:
    return [
        f"-std={tc.std}",
        "-O2",
        "-w",
        "-DLV_CONF_INCLUDE_SIMPLE",
        f"-I{SIM_DIR}",
        f"-I{LVGL_DIR}",
        f"-I{LVGL_SRC_DIR}",
    ]


def lvgl_signature(tc: Toolchain, cflags: list[str]) -> str:
    """编译参数签名：编译器、参数、lv_conf.h 内容或任何 LVGL 头文件变了，就整库重编。"""
    digest = hashlib.sha256()
    digest.update(tc.cc.encode())
    digest.update(tc.cc_version.encode())
    digest.update("\0".join(cflags).encode())
    digest.update(hashlib.sha256((SIM_DIR / "lv_conf.h").read_bytes()).digest())
    headers = sorted([*LVGL_DIR.glob("*.h"), *LVGL_SRC_DIR.rglob("*.h")])
    for header in headers:
        stat = header.stat()
        line = f"{header.relative_to(LVGL_DIR).as_posix()}|{stat.st_mtime_ns}|{stat.st_size}\n"
        digest.update(line.encode())
    return digest.hexdigest()


def build_lvgl(tc: Toolchain) -> Path:
    if not LVGL_SRC_DIR.is_dir():
        raise BuildError(
            f"找不到 LVGL 源码目录 {rel(LVGL_SRC_DIR)}。"
            "请先在固件工程里完整构建一次，让构建系统把托管组件准备好"
        )
    sources = sorted(LVGL_SRC_DIR.rglob("*.c"))
    if not sources:
        raise BuildError(f"{rel(LVGL_SRC_DIR)} 下没有任何 .c 文件")

    obj_dir = OUT_DIR / "lvgl_obj"
    obj_dir.mkdir(parents=True, exist_ok=True)
    lib_path = OUT_DIR / "liblvgl.a"
    manifest_path = OUT_DIR / "lvgl_cache.json"

    cflags = lvgl_cflags(tc)
    signature = lvgl_signature(tc, cflags)
    manifest: dict = {}
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            manifest = {}
    signature_changed = manifest.get("signature") != signature
    old_files: dict[str, list[int]] = {} if signature_changed else manifest.get("files", {})

    # 目标文件用“相对路径里的斜杠换成双下划线”的扁平名字，保证静态库里的成员名不会重复
    todo: list[tuple[str, list[int], CompileJob]] = []
    new_files: dict[str, list[int]] = {}
    expected_objs: set[str] = set()
    for src in sources:
        key = src.relative_to(LVGL_SRC_DIR).as_posix()
        stat = src.stat()
        stamp = [stat.st_mtime_ns, stat.st_size]
        obj = obj_dir / (key[:-2].replace("/", "__") + ".o")
        expected_objs.add(obj.name)
        if old_files.get(key) == stamp and obj.is_file():
            new_files[key] = stamp
        else:
            todo.append((key, stamp, CompileJob(src, obj, cflags)))

    removed = 0
    for stale in obj_dir.glob("*.o"):
        if stale.name not in expected_objs:
            stale.unlink()
            removed += 1

    if todo:
        if len(todo) == len(sources):
            reason = "编译参数或头文件有变化" if manifest and signature_changed else "首次构建"
            info(f"编译 LVGL：共 {len(sources)} 个源文件（{reason}，{tc.jobs} 个进程并行）")
        else:
            info(f"编译 LVGL：{len(todo)} 个源文件有变化，其余 {len(new_files)} 个沿用缓存")
        stamps = {id(job): (key, stamp) for key, stamp, job in todo}
        results = compile_all(tc, [job for _, _, job in todo], progress_every=100)
        failed = [r for r in results if r.returncode != 0]
        for result in results:
            if result.returncode == 0:
                key, stamp = stamps[id(result.job)]
                new_files[key] = stamp
        # 即使有文件失败，也把已经编好的记进缓存，修好以后不用从头再来
        manifest_path.write_text(
            json.dumps({"signature": signature, "files": new_files}, indent=0), encoding="utf-8"
        )
        if failed:
            for result in failed:
                passthrough(result.output)
            names = "、".join(rel(r.job.src) for r in failed)
            raise BuildError(
                f"LVGL 有 {len(failed)} 个源文件编译失败：{names}。编译器的报错原文见上方；"
                "多半是 lv_conf.h 的配置组合不被支持，或主机编译器不认识当前的语言标准"
                f"（现在是 {tc.std}，可用 --std 更换）"
            )
    else:
        info(f"LVGL 静态库：{len(sources)} 个源文件都没有变化，直接沿用缓存")

    needs_archive = (
        bool(todo) or removed > 0 or not lib_path.is_file() or set(old_files) != set(new_files)
    )
    if needs_archive:
        tmp_path = OUT_DIR / "liblvgl.a.tmp"
        tmp_path.unlink(missing_ok=True)
        proc = subprocess.run(
            [tc.ar, "rcs", str(tmp_path), *sorted(expected_objs)],
            cwd=obj_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
        # 没启用的功能对应的源文件会编出空目标文件，归档工具为此打印的提示没有意义，过滤掉
        noise = [line for line in proc.stdout.splitlines() if "has no symbols" not in line]
        if proc.returncode != 0:
            passthrough("\n".join(noise))
            raise BuildError("归档 LVGL 静态库失败，归档工具的报错原文见上方")
        if noise:
            passthrough("\n".join(noise))
        os.replace(tmp_path, lib_path)
        manifest_path.write_text(
            json.dumps({"signature": signature, "files": new_files}, indent=0), encoding="utf-8"
        )
    return lib_path


# ---------------------------------------------------------------------------
# 第二步：界面侧源文件（每次都重新编译）
# ---------------------------------------------------------------------------


def read_fw_version() -> str:
    version_file = PROJECT_DIR / "version.txt"
    try:
        version = version_file.read_text(encoding="utf-8").strip()
    except OSError:
        return "0.3.0"
    return version if re.fullmatch(r"[0-9A-Za-z.+_-]{1,31}", version) else "0.3.0"


def collect_ui_sources() -> list[tuple[str, Path]]:
    """按通配规则收集界面侧源文件，返回（来源标记，路径）列表。"""
    ui_sources = sorted(MAIN_DIR.glob("botbod_ui_*.c"))
    font_sources = sorted(MAIN_DIR.glob("botbod_font_*.c"))
    i18n_source = MAIN_DIR / "botbod_i18n.c"
    wardrobe_source = MAIN_DIR / "botbod_wardrobe.c"
    core_source = CORE_DIR / "src" / "botbod_ui_core.c"
    sim_source = SIM_DIR / "sim_main.c"
    if not ui_sources:
        raise BuildError(f"{rel(MAIN_DIR)} 下找不到任何 botbod_ui_*.c，没有界面源码可以预览")
    if not font_sources:
        warn(f"{rel(MAIN_DIR)} 下找不到任何 botbod_font_*.c；界面若引用了自带字库，链接会失败")
    for required in (core_source, sim_source):
        if not required.is_file():
            raise BuildError(f"缺少必需的源文件：{rel(required)}")
    tagged = [("main", p) for p in ui_sources] + [("main", p) for p in font_sources]
    if i18n_source.is_file():
        tagged.append(("main", i18n_source))
    if wardrobe_source.is_file():
        tagged.append(("main", wardrobe_source))
    return [*tagged, ("core", core_source), ("sim", sim_source)]


def ui_cflags(tc: Toolchain, sanitize: bool) -> list[str]:
    flags = [
        f"-std={tc.std}",
        "-O2",
        "-g",
        "-Wall",
        "-Wextra",
        # 下面两项与固件的编译参数保持一致，免得主机上多出固件里没有的告警
        "-Wno-unused-parameter",
        "-Wno-sign-compare",
        "-DLV_CONF_INCLUDE_SIMPLE",
        f'-DUI_SIM_FW_VERSION="{read_fw_version()}"',
        "-include",
        str(STUB_DIR / "ui_sim_compat.h"),
        f"-I{STUB_DIR}",
        f"-I{SIM_DIR}",
        f"-I{MAIN_DIR}",
        f"-I{CORE_DIR / 'include'}",
        f"-I{LVGL_DIR}",
        f"-I{LVGL_SRC_DIR}",
    ]
    if sanitize:
        flags += ["-fsanitize=address,undefined", "-fno-omit-frame-pointer"]
    return flags


def explain_compile_failure(output: str, failed_sources: list[Path]) -> str:
    """根据编译器报错给出有针对性的中文提示。"""
    hints: list[str] = []
    missing_headers = sorted(set(re.findall(r"'([^']+)' file not found", output)))
    if missing_headers:
        hints.append(
            "界面源码包含了预览器还没有准备的头文件："
            + "、".join(missing_headers)
            + f"。如果是固件平台的头文件，请在 {rel(STUB_DIR)}/ 下新增同名的头文件桩"
        )
    elif any(p.name == "sim_main.c" for p in failed_sources):
        hints.append(
            "出错的文件里有 sim_main.c：如果报的是类型冲突或找不到某个函数，"
            "多半是头文件里的声明改了名字或参数，"
            "请按最新的头文件同步修改 sim_main.c 里的桩与场景代码"
        )
    if re.search(r"undeclared identifier '(?:lv_font_|LV_)|unknown type name 'lv_", output):
        hints.append(
            f"如果界面用到了新的 LVGL 字体或控件，请在 {rel(SIM_DIR / 'lv_conf.h')} 里"
            "打开与固件 sdkconfig 相同的开关"
        )
    if not hints:
        hints.append("请根据上方编译器的报错原文修改界面源码或预览器的桩")
    return "；".join(hints)


def compile_ui(tc: Toolchain, sanitize: bool) -> tuple[list[Path], list[Path]]:
    """编译界面侧全部源文件，返回（目标文件列表，依赖文件列表）。"""
    obj_dir = OUT_DIR / ("obj_san" if sanitize else "obj")
    if obj_dir.is_dir():
        shutil.rmtree(obj_dir)
    obj_dir.mkdir(parents=True)

    cflags = ui_cflags(tc, sanitize)
    jobs = []
    for tag, src in collect_ui_sources():
        stem = f"{tag}__{src.stem}"
        jobs.append(CompileJob(src, obj_dir / f"{stem}.o", cflags, obj_dir / f"{stem}.d"))
    info(f"编译界面侧源文件：共 {len(jobs)} 个（" + "、".join(job.src.name for job in jobs) + "）")
    results = compile_all(tc, jobs)
    order = {id(job): index for index, job in enumerate(jobs)}
    results.sort(key=lambda r: order[id(r.job)])
    failed = [r for r in results if r.returncode != 0]
    for result in results:
        if result.output.strip():
            passthrough(result.output)
    if failed or len(results) != len(jobs):
        output = "\n".join(r.output for r in failed)
        names = "、".join(rel(r.job.src) for r in failed)
        hint = explain_compile_failure(output, [r.job.src for r in failed])
        raise BuildError(f"界面侧有 {len(failed)} 个源文件编译失败：{names}。{hint}")
    return [job.obj for job in jobs], [job.dep for job in jobs if job.dep is not None]


# ---------------------------------------------------------------------------
# 第三步：核对桩是否齐全，必要时生成兜底的空桩
# ---------------------------------------------------------------------------

_COMMENT_RE = re.compile(r"/\*.*?\*/|//[^\n]*", re.S)
_PREPROC_RE = re.compile(r"^[ \t]*#(?:\\\n|[^\n])*", re.M)
_EXTERN_C_RE = re.compile(r'extern\s+"C"\s*\{')
_ATTRIBUTE_RE = re.compile(r"__attribute__\s*\(\((?:[^()]|\([^()]*\))*\)\)")


def _declaration_from_statement(statement: str) -> tuple[str, str] | None:
    """从一条顶层语句里取出函数名与返回类型；不是函数声明时返回 None。"""
    text = " ".join(statement.split())
    if "(" not in text or text.startswith("typedef"):
        return None
    head = text.split("(", 1)[0].rstrip()
    if "=" in head:
        return None
    match = re.search(r"([A-Za-z_]\w*)$", head)
    if not match:
        return None
    name = match.group(1)
    return_type = head[: match.start()].strip()
    if not return_type or name in C_KEYWORDS or name.isupper():
        return None
    return name, return_type


def parse_function_declarations(header: Path) -> dict[str, str]:
    """解析头文件里“只有声明、没有函数体”的函数，返回 {函数名: 返回类型}。"""
    text = header.read_text(encoding="utf-8", errors="replace")
    text = _COMMENT_RE.sub(" ", text)
    text = _PREPROC_RE.sub(" ", text)
    text = _EXTERN_C_RE.sub(" ", text)
    text = _ATTRIBUTE_RE.sub(" ", text)

    declarations: dict[str, str] = {}
    depth = 0
    statement: list[str] = []
    for char in text:
        if char == "{":
            depth += 1
        elif char == "}":
            if depth > 0:
                depth -= 1
                # 花括号闭合时，前面若是“名字(参数)”就是带函数体的定义，它自己有实现，直接丢弃
                if depth == 0 and "".join(statement).rstrip().endswith(")"):
                    statement = []
        elif depth == 0:
            if char == ";":
                found = _declaration_from_statement("".join(statement))
                if found:
                    declarations.setdefault(found[0], found[1])
                statement = []
            else:
                statement.append(char)
    return declarations


def read_dep_headers(dep_file: Path) -> list[Path]:
    """解析编译器生成的依赖文件，取出这个源文件实际包含的全部头文件。"""
    text = dep_file.read_text(encoding="utf-8", errors="replace").replace("\\\n", " ")
    _, _, deps = text.partition(":")
    paths = []
    for token in re.split(r"(?<!\\)\s+", deps.strip()):
        if token.endswith(".h"):
            paths.append(Path(token.replace("\\ ", " ")))
    return paths


def project_headers(dep_files: list[Path]) -> list[Path]:
    """界面侧源文件实际包含的、属于固件工程自己的头文件（不含第三方组件与预览器的桩）。"""
    found: set[Path] = set()
    for dep_file in dep_files:
        for header in read_dep_headers(dep_file):
            resolved = header.resolve()
            if not resolved.is_relative_to(PROJECT_DIR) or resolved.is_relative_to(SIM_DIR):
                continue
            if resolved.relative_to(PROJECT_DIR).parts[0] in ("managed_components", "build"):
                continue
            found.add(resolved)
    return sorted(found)


def read_symbols(tc: Toolchain, obj: Path) -> tuple[set[str], set[str]]:
    """返回目标文件的（已定义的全局符号，未定义的符号）。"""
    proc = subprocess.run([tc.nm, "-g", str(obj)], capture_output=True, text=True, errors="replace")
    if proc.returncode != 0:
        passthrough(proc.stderr)
        raise BuildError(f"读取目标文件的符号表失败：{rel(obj)}")
    strip_underscore = sys.platform == "darwin"
    defined: set[str] = set()
    undefined: set[str] = set()
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        kind, name = parts[-2], parts[-1]
        if strip_underscore and name.startswith("_"):
            name = name[1:]
        if kind == "U":
            undefined.add(name)
        elif kind.isalpha() and kind.isupper():
            defined.add(name)
    return defined, undefined


def write_auto_stubs(tc: Toolchain, names: dict[str, str], obj_dir: Path) -> Path:
    """为缺桩的函数生成“什么也不做并返回 0”的兜底空桩，并编译成目标文件。"""
    lines = [
        "/*",
        " * 本文件由 build_and_render.py 自动生成，每次构建都会覆盖，请勿手工修改。",
        " * 下面这些函数在头文件里有声明、界面源码也调用了，但 sim_main.c 里还没有正式的桩，",
        " * 这里先用“什么也不做并返回 0”的空桩顶替，让预览器能继续出图。",
        " */",
        "",
    ]
    for name, return_type in sorted(names.items()):
        if re.search(r"\b(float|double)\b", return_type) and "*" not in return_type:
            lines += [f"double {name}(void);", f"double {name}(void) {{ return 0.0; }}", ""]
        else:
            lines += [f"long {name}(void);", f"long {name}(void) {{ return 0; }}", ""]
    source = obj_dir / "auto_stubs.c"
    source.write_text("\n".join(lines), encoding="utf-8")
    job = CompileJob(source, obj_dir / "auto_stubs.o", [f"-std={tc.std}", "-O2", "-w"])
    result = compile_one(tc, job)
    if result.returncode != 0:
        passthrough(result.output)
        raise BuildError("编译自动生成的空桩失败，编译器的报错原文见上方")
    return job.obj


def audit_stubs(
    tc: Toolchain, objs: list[Path], dep_files: list[Path], auto_stub: bool
) -> tuple[list[Path], list[str]]:
    """核对头文件里声明的函数是否都有实现；返回（需要追加链接的目标文件，自动空桩的函数名）。"""
    headers = project_headers(dep_files)
    declared: dict[str, tuple[str, Path]] = {}
    per_header: list[str] = []
    for header in headers:
        found = parse_function_declarations(header)
        per_header.append(f"{header.name} {len(found)} 个")
        for name, return_type in found.items():
            declared.setdefault(name, (return_type, header))

    defined: set[str] = set()
    undefined: set[str] = set()
    sim_defined: set[str] = set()
    for obj in objs:
        obj_defined, obj_undefined = read_symbols(tc, obj)
        defined |= obj_defined
        undefined |= obj_undefined
        if obj.name.startswith("sim__"):
            sim_defined = obj_defined
    undefined -= defined

    missing_used = {n: t for n, (t, _) in declared.items() if n in undefined}
    missing_idle = sorted(
        n
        for n, (_, header) in declared.items()
        if n not in defined and n not in undefined and header.is_relative_to(MAIN_DIR)
    )
    stale_stubs = sorted(n for n in sim_defined if n.startswith("botbod_") and n not in declared)

    # 界面源码自己应该实现的接口缺失时，空桩顶替没有意义，直接报错
    not_implemented = sorted(n for n in missing_used if n.startswith("botbod_ui_menu_"))
    if not_implemented:
        raise BuildError(
            "头文件里声明了这些界面接口，预览器也要用，但界面源码没有实现："
            + "、".join(not_implemented)
        )

    if missing_idle:
        info(
            f"提示：main/ 的头文件里有 {len(missing_idle)} 个函数还没有桩（界面源码目前没有调用）："
            + "、".join(missing_idle)
        )
    if stale_stubs:
        info(
            f"提示：sim_main.c 里有 {len(stale_stubs)} 个桩在头文件中已经没有声明，可以删除："
            + "、".join(stale_stubs)
        )

    if not missing_used:
        info(
            "桩覆盖核对：界面源码包含的工程头文件（"
            + "，".join(per_header)
            + "）里声明的函数全部有实现"
        )
        return [], []

    names = "、".join(sorted(missing_used))
    where = f"{rel(SIM_DIR / 'sim_main.c')} 的第三部分"
    problem = (
        f"有 {len(missing_used)} 个函数在头文件里有声明、界面源码也调用了，"
        f"但预览器没有对应的桩：{names}"
    )
    if not auto_stub:
        raise BuildError(f"{problem}。请到 {where}补上")
    warn(
        f"{problem}。本次用自动生成的空桩顶替（什么也不做并返回 0），画面可能与真机不一致，"
        f"请尽快到 {where}补上正式的桩"
    )
    return [write_auto_stubs(tc, missing_used, objs[0].parent)], sorted(missing_used)


# ---------------------------------------------------------------------------
# 第四步：链接
# ---------------------------------------------------------------------------


def link_executable(tc: Toolchain, objs: list[Path], lib: Path, exe: Path, sanitize: bool) -> None:
    cmd = [tc.cc, "-o", str(exe), *[str(obj) for obj in objs], str(lib), "-lm", "-lpthread"]
    if sanitize:
        cmd.insert(1, "-fsanitize=address,undefined")
    if tc.verbose:
        info("执行：" + " ".join(cmd))
    proc = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace"
    )
    if proc.returncode == 0:
        if proc.stdout.strip():
            passthrough(proc.stdout)
        return
    passthrough(proc.stdout)
    undefined = set(re.findall(r'"_?([A-Za-z_]\w*)", referenced from', proc.stdout))
    undefined |= set(re.findall(r"undefined reference to [`']([A-Za-z_]\w*)'", proc.stdout))
    duplicated = set(re.findall(r"duplicate symbol '_?([A-Za-z_]\w*)'", proc.stdout))
    duplicated |= set(re.findall(r"multiple definition of [`']([A-Za-z_]\w*)'", proc.stdout))
    hints = []
    if undefined:
        hints.append(
            f"有 {len(undefined)} 个符号找不到实现："
            + "、".join(sorted(undefined))
            + f"。如果是界面源码调用的固件其它模块的函数，请到 {rel(SIM_DIR / 'sim_main.c')} "
            "的第三部分补桩；如果是字库、图标之类的数据，请确认定义它的源文件名符合 "
            "main/botbod_ui_*.c 或 main/botbod_font_*.c 的通配规则"
        )
    if duplicated:
        hints.append(
            f"有 {len(duplicated)} 个符号重复定义："
            + "、".join(sorted(duplicated))
            + "。多半是界面源文件自己实现了某个函数，而 sim_main.c 里还留着同名的桩，删掉桩即可"
        )
    if not hints:
        hints.append("请根据上方链接器的报错原文处理")
    raise BuildError("链接预览器可执行文件失败。" + "；".join(hints))


# ---------------------------------------------------------------------------
# 第五步：形象画布、场景渲染与出图
# ---------------------------------------------------------------------------


def make_canvas(image_path: Path, out_path: Path) -> None:
    """把形象原图缩放成 466x466，量化成 RGB565（小端，每像素两字节）写到文件。"""
    if not image_path.is_file():
        raise BuildError(f"找不到形象原图：{image_path}。可以用 --avatar-image 指定另一张图片")
    try:
        with Image.open(image_path) as image:
            fitted = ImageOps.fit(
                image.convert("RGB"), (SCREEN_W, SCREEN_H), Image.Resampling.LANCZOS
            )
    except OSError as exc:
        raise BuildError(f"读取形象原图失败：{image_path}（{exc}）") from exc
    rgb = np.asarray(fitted, dtype=np.uint32)
    # 四舍五入量化：红蓝各 5 位、绿 6 位；红在高位、蓝在低位
    red = (rgb[..., 0] * 31 + 127) // 255
    green = (rgb[..., 1] * 63 + 127) // 255
    blue = (rgb[..., 2] * 31 + 127) // 255
    pixels = ((red << 11) | (green << 5) | blue).astype("<u2")
    out_path.write_bytes(pixels.tobytes())


def frame_to_rgb(frame_path: Path) -> np.ndarray:
    """把原始 RGB565 帧（小端）转成 8 位 RGB 数组；低位用高位复制补齐，纯白还是纯白。"""
    raw = np.fromfile(frame_path, dtype="<u2")
    if raw.size != SCREEN_W * SCREEN_H:
        raise BuildError(
            f"帧文件大小不对：{rel(frame_path)} 应为 {FRAME_BYTES} 字节，实际 {raw.size * 2} 字节"
        )
    pixels = raw.reshape(SCREEN_H, SCREEN_W).astype(np.uint16)
    red = (pixels >> 11) & 0x1F
    green = (pixels >> 5) & 0x3F
    blue = pixels & 0x1F
    rgb = np.dstack(
        [(red << 3) | (red >> 2), (green << 2) | (green >> 4), (blue << 3) | (blue >> 2)]
    )
    return rgb.astype(np.uint8)


def circle_mask(size: int) -> np.ndarray:
    """圆形屏幕的遮罩：圆内为 1、圆外为 0，边缘一个像素做抗锯齿过渡。"""
    center = size / 2.0
    ys, xs = np.mgrid[0:size, 0:size]
    distance = np.hypot(xs + 0.5 - center, ys + 0.5 - center)
    return np.clip(center - distance + 0.5, 0.0, 1.0).astype(np.float32)


def make_round_image(rgb: np.ndarray, scale: int) -> Image.Image:
    """圆形遮罩图：按整数倍放大后把圆外涂成纯黑，模拟圆屏上真正看得见的区域。"""
    image = Image.fromarray(rgb)
    if scale != 1:
        size = (SCREEN_W * scale, SCREEN_H * scale)
        image = image.resize(size, Image.Resampling.LANCZOS)
    masked = np.asarray(image, dtype=np.float32) * circle_mask(image.width)[..., None]
    return Image.fromarray(np.clip(masked + 0.5, 0, 255).astype(np.uint8))


@dataclass
class SceneResult:
    name: str
    desc: str
    ok: bool = False
    error: str = ""
    log: str = ""
    stats: dict[str, str] = field(default_factory=dict)
    seconds: float = 0.0
    square_png: Path | None = None
    round_png: Path | None = None
    rgb: np.ndarray | None = None


def list_scenes(exe: Path) -> list[tuple[str, str]]:
    proc = subprocess.run(
        [str(exe), "--list-scenes"], capture_output=True, text=True, errors="replace", timeout=30
    )
    if proc.returncode != 0:
        passthrough(proc.stderr)
        raise BuildError("向预览器可执行文件查询场景清单失败")
    scenes = []
    for line in proc.stdout.splitlines():
        if line.strip():
            name, _, desc = line.partition("\t")
            scenes.append((name.strip(), desc.strip()))
    if not scenes:
        raise BuildError("预览器可执行文件没有报告任何场景，请检查 sim_main.c 里的场景表")
    return scenes


def run_scene(exe: Path, name: str, desc: str, canvas: Path, verbose: bool) -> SceneResult:
    """渲染一个场景：每个场景独占一个进程，互不影响。"""
    result = SceneResult(name=name, desc=desc)
    frame_path = OUT_DIR / "frames" / f"{name}.rgb565"
    log_path = OUT_DIR / "logs" / f"{name}.log"
    frame_path.unlink(missing_ok=True)
    cmd = [str(exe), "--scene", name, "--out", str(frame_path), "--canvas", str(canvas)]
    if verbose:
        cmd.append("--verbose")
    # 内存检查版本在退出时不做泄漏扫描：界面对象本来就不释放，报出来只是噪声
    env = dict(os.environ)
    env.setdefault("ASAN_OPTIONS", "detect_leaks=0")
    started = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=SCENE_TIMEOUT_S,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        stderr = (
            exc.stderr
            if isinstance(exc.stderr, str)
            else (exc.stderr or b"").decode("utf-8", "replace")
        )
        result.log = stderr
        result.error = f"运行超过 {SCENE_TIMEOUT_S} 秒仍未结束，可能陷入了死循环或死锁"
        log_path.write_text(result.log, encoding="utf-8")
        return result
    result.seconds = time.monotonic() - started
    result.log = proc.stderr
    log_path.write_text(result.log, encoding="utf-8")
    for line in proc.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            result.stats[key.strip()] = value.strip()

    if proc.returncode < 0:
        try:
            signal_name = signal.Signals(-proc.returncode).name
        except ValueError:
            signal_name = f"信号 {-proc.returncode}"
        result.error = f"进程被 {signal_name} 终止（崩溃）"
        return result
    if proc.returncode != 0:
        result.error = f"进程以退出码 {proc.returncode} 结束"
        return result
    if not frame_path.is_file() or frame_path.stat().st_size != FRAME_BYTES:
        result.error = "进程正常结束，但没有写出大小正确的帧文件"
        return result
    result.ok = True
    return result


def render_scene_images(result: SceneResult, round_scale: int) -> None:
    """把一个场景的原始帧转成两张 PNG：方形原图，以及圆形遮罩图。"""
    frame_path = OUT_DIR / "frames" / f"{result.name}.rgb565"
    result.rgb = frame_to_rgb(frame_path)
    result.square_png = OUT_DIR / "png" / f"{result.name}.png"
    result.round_png = OUT_DIR / "png" / f"{result.name}_round.png"
    Image.fromarray(result.rgb).save(result.square_png)
    make_round_image(result.rgb, round_scale).save(result.round_png)


def load_label_fonts() -> tuple[ImageFont.FreeTypeFont, ImageFont.FreeTypeFont | None]:
    """总览图标注用的字体：返回（场景名字体，中文说明字体）；没有中文字体时第二项为 None。"""
    for path, index in CJK_FONT_CANDIDATES:
        if not Path(path).is_file():
            continue
        try:
            name_font = ImageFont.truetype(path, 24, index=index)
            desc_font = ImageFont.truetype(path, 19, index=index)
        except OSError:
            continue
        return name_font, desc_font
    return ImageFont.load_default(size=24), None


def make_overview(results: list[SceneResult], out_path: Path) -> None:
    """把全部场景拼成一张总览图，每格下方标注场景名与中文说明。"""
    count = len(results)
    cols = max(1, math.ceil(math.sqrt(count)))
    rows = math.ceil(count / cols)
    cell = SCREEN_W
    pad = 24
    label_h = 66
    width = pad + cols * (cell + pad)
    height = pad + rows * (cell + label_h + pad)
    sheet = Image.new("RGB", (width, height), (34, 36, 42))
    draw = ImageDraw.Draw(sheet)
    name_font, desc_font = load_label_fonts()
    mask = Image.fromarray((circle_mask(cell) * 255).astype(np.uint8))

    for index, result in enumerate(results):
        x = pad + (index % cols) * (cell + pad)
        y = pad + (index // cols) * (cell + label_h + pad)
        if result.ok and result.rgb is not None:
            sheet.paste(Image.fromarray(result.rgb), (x, y), mask)
        else:
            sheet.paste(Image.new("RGB", (cell, cell), (96, 24, 24)), (x, y), mask)
            failed_text = "渲染失败" if desc_font is not None else "FAILED"
            center = (x + cell // 2, y + cell // 2)
            draw.text(center, failed_text, font=name_font, fill="white", anchor="mm")
        center_x = x + cell // 2
        draw.text(
            (center_x, y + cell + 8), result.name, font=name_font, fill=(236, 238, 242), anchor="ma"
        )
        if desc_font is not None and result.desc:
            draw.text(
                (center_x, y + cell + 38),
                result.desc,
                font=desc_font,
                fill=(150, 156, 168),
                anchor="ma",
            )
    sheet.save(out_path)


# ---------------------------------------------------------------------------
# 附加检查：lv_conf.h 与固件 sdkconfig 的配置漂移
# ---------------------------------------------------------------------------


def _eval_c_int(text: str) -> int | None:
    """计算预处理展开后的整型常量表达式；含有标识符等算不出来的内容时返回 None。"""
    cleaned = re.sub(r"(?<=[0-9a-fA-F])[uUlL]+\b", "", text.strip()).replace("/", "//")
    try:
        tree = ast.parse(cleaned, mode="eval")
    except SyntaxError:
        return None

    def walk(node: ast.AST) -> int:
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.Constant) and type(node.value) is int:
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub | ast.UAdd):
            value = walk(node.operand)
            return -value if isinstance(node.op, ast.USub) else value
        if isinstance(node, ast.BinOp):
            left, right = walk(node.left), walk(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.FloorDiv):
                return left // right
            if isinstance(node.op, ast.LShift):
                return left << right
            if isinstance(node.op, ast.RShift):
                return left >> right
        raise ValueError(ast.dump(node))

    try:
        return walk(tree)
    except (ValueError, ZeroDivisionError):
        return None


def check_lv_conf_drift(tc: Toolchain) -> None:
    """固件改了 LVGL 配置而 lv_conf.h 没同步时给出提示；只做提示，不影响构建结果。

    做法：读出固件 sdkconfig 里全部取值为开关或整数的 LVGL 配置项，再让预处理器把
    同名的宏按预览器的 lv_conf.h 展开，逐项比较。只能比较两边同名的开关与整数项，
    “多选一”的配置（默认字体、内存分配方式等）不在比较范围内。
    还没有构建过固件、没有 sdkconfig 时，退而只比较 sdkconfig.defaults 里写明的那几项。
    """
    candidates = [PROJECT_DIR / "sdkconfig", PROJECT_DIR / "sdkconfig.defaults"]
    sdkconfig = next((path for path in candidates if path.is_file()), None)
    if sdkconfig is None:
        return
    switches = {"y": 1, "n": 0}
    firmware: dict[str, int] = {}
    for line in sdkconfig.read_text(encoding="utf-8", errors="replace").splitlines():
        match = re.fullmatch(r"CONFIG_(LV_\w+)=(y|n|-?\d+)", line.strip())
        if match:
            value = match.group(2)
            firmware[match.group(1)] = switches[value] if value in switches else int(value)
            continue
        match = re.fullmatch(r"# CONFIG_(LV_\w+) is not set", line.strip())
        if match:
            firmware[match.group(1)] = 0
    if not firmware:
        return

    probe = OUT_DIR / "lv_conf_probe.c"
    probe.write_text(
        '#include "lv_conf_internal.h"\n'
        + "".join(f'@@ "{key}" = {key}\n' for key in sorted(firmware)),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            tc.cc,
            "-E",
            "-P",
            f"-std={tc.std}",
            "-DLV_CONF_INCLUDE_SIMPLE",
            f"-I{SIM_DIR}",
            f"-I{LVGL_DIR}",
            f"-I{LVGL_SRC_DIR}",
            str(probe),
        ],
        capture_output=True,
        text=True,
        errors="replace",
    )
    if proc.returncode != 0:
        # 配置本身有问题时，随后编译 LVGL 会给出完整的报错，这里不重复
        return
    drift = []
    for line in proc.stdout.splitlines():
        match = re.fullmatch(r'@@ "(LV_\w+)" = (.*)', line.strip())
        if not match:
            continue
        key, expansion = match.group(1), match.group(2).strip()
        # 展开后还是自己，说明预览器这边没有这个宏：它是“多选一”的选项名，或所属功能没有启用
        if expansion == key or key.startswith(LV_CONF_INTENTIONAL_DIFF_PREFIXES):
            continue
        if key.startswith(LV_CONF_CHOICE_NAME_PREFIXES):
            continue
        value = _eval_c_int(expansion)
        if value is not None and value != firmware[key]:
            drift.append(f"{key}（固件 {firmware[key]}，预览器 {value}）")
    if drift:
        warn(
            f"预览器的 LVGL 配置有 {len(drift)} 项与固件的 {sdkconfig.name} 不一致，"
            f"预览效果可能与真机有出入，请到 {rel(SIM_DIR / 'lv_conf.h')} 同步：" + "、".join(drift)
        )


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


class _ChineseHelpFormatter(argparse.HelpFormatter):
    """把帮助信息开头的英文前缀换成中文。"""

    def add_usage(self, usage, actions, groups, prefix=None):
        super().add_usage(usage, actions, groups, prefix="用法：")


class _ChineseArgumentParser(argparse.ArgumentParser):
    """把命令行解析器自带的英文报错换成中文。"""

    _RULES = [
        (r"unrecognized arguments: (.*)", r"无法识别的参数：\1"),
        (r"argument (\S+): expected one argument", r"参数 \1 后面需要跟一个取值"),
        (r"argument (\S+): invalid int value: (.*)", r"参数 \1 需要整数，实际给的是 \2"),
        (r"argument (\S+): ignored explicit argument (.*)", r"参数 \1 不接受取值 \2"),
        (r"ambiguous option: (\S+) could match (.*)", r"参数 \1 有歧义，可能是 \2"),
    ]

    def error(self, message: str):
        for pattern, replacement in self._RULES:
            if re.fullmatch(pattern, message):
                message = re.sub(pattern, replacement, message)
                break
        self.print_usage(sys.stderr)
        self.exit(2, f"[界面预览器] 参数错误：{message}\n")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = _ChineseArgumentParser(
        description="BotBod 主机侧 LVGL 界面渲染预览器：编译固件界面源码并把各个场景渲染成 PNG",
        formatter_class=_ChineseHelpFormatter,
        add_help=False,
    )
    group = parser.add_argument_group("选项")
    group.add_argument("-h", "--help", action="help", help="显示这份帮助后退出")
    group.add_argument(
        "--scenes",
        metavar="场景列表",
        help="只渲染指定的场景，逗号分隔，例如 home,settings；缺省渲染全部",
    )
    group.add_argument("--list-scenes", action="store_true", help="构建后只列出全部场景，不渲染")
    group.add_argument("--build-only", action="store_true", help="只构建可执行文件，不渲染")
    group.add_argument("--clean", action="store_true", help="先删除整个产物目录，再从头全量构建")
    group.add_argument(
        "--jobs",
        type=int,
        default=os.cpu_count() or 4,
        metavar="进程数",
        help="并行编译的进程数，缺省为处理器核数",
    )
    group.add_argument(
        "--round-scale", type=int, default=2, metavar="倍数", help="圆形遮罩图的放大倍数，缺省 2"
    )
    group.add_argument(
        "--avatar-image",
        type=Path,
        default=DEFAULT_AVATAR_IMAGE,
        metavar="图片路径",
        help="主页形象画布使用的原图",
    )
    group.add_argument(
        "--std", default="gnu23", metavar="标准", help="C 语言标准，缺省 gnu23，与固件一致"
    )
    group.add_argument("--cc", metavar="编译器", help="C 编译器，缺省取环境变量 CC，再缺省为 cc")
    group.add_argument(
        "--sanitize",
        action="store_true",
        help="界面侧代码打开地址与未定义行为检查，用来排查内存错误",
    )
    group.add_argument(
        "--no-auto-stub", action="store_true", help="缺桩时直接报错，不用自动生成的空桩顶替"
    )
    group.add_argument(
        "--strict", action="store_true", help="出现缺字、LVGL 错误日志或自动空桩时返回非零退出码"
    )
    group.add_argument(
        "--verbose", action="store_true", help="打印编译命令、固件信息级日志与桩调用跟踪"
    )
    args = parser.parse_args(argv)
    if not 1 <= args.round_scale <= 4:
        parser.error("--round-scale 只接受 1 到 4 之间的整数")
    return args


def print_scene_log(result: SceneResult) -> None:
    if result.log.strip():
        print(f"  ┌─ 场景 {result.name} 的输出", file=sys.stderr)
        for line in result.log.splitlines():
            if line.strip():
                print(f"  │ {line}", file=sys.stderr)
        print("  └─", file=sys.stderr, flush=True)


def run(args: argparse.Namespace) -> int:
    timings: list[tuple[str, float]] = []
    tc = find_toolchain(args)

    if args.clean and OUT_DIR.is_dir():
        info(f"清理产物目录 {rel(OUT_DIR)}")
        shutil.rmtree(OUT_DIR)
    for sub in ("frames", "logs", "png"):
        (OUT_DIR / sub).mkdir(parents=True, exist_ok=True)

    info(f"编译器：{tc.cc_version}；语言标准 {tc.std}")
    check_lv_conf_drift(tc)

    started = time.monotonic()
    lib_path = build_lvgl(tc)
    timings.append(("LVGL 静态库", time.monotonic() - started))

    started = time.monotonic()
    objs, dep_files = compile_ui(tc, args.sanitize)
    extra_objs, auto_stubbed = audit_stubs(tc, objs, dep_files, not args.no_auto_stub)
    timings.append(("界面侧编译", time.monotonic() - started))

    started = time.monotonic()
    exe_path = OUT_DIR / ("ui_sim_san" if args.sanitize else "ui_sim")
    link_executable(tc, [*objs, *extra_objs], lib_path, exe_path, args.sanitize)
    timings.append(("链接", time.monotonic() - started))
    info(f"可执行文件：{rel(exe_path)}")

    all_scenes = list_scenes(exe_path)
    if args.list_scenes:
        for name, desc in all_scenes:
            print(f"{name}\t{desc}")
        return 0
    if args.build_only:
        info("只构建不渲染，到此结束")
        return 1 if (args.strict and auto_stubbed) else 0

    scenes = all_scenes
    if args.scenes:
        wanted = [item.strip() for item in args.scenes.split(",") if item.strip()]
        known = dict(all_scenes)
        unknown = [name for name in wanted if name not in known]
        if unknown or not wanted:
            raise BuildError(
                "没有这些场景："
                + "、".join(unknown or ["（空）"])
                + "。可用场景："
                + "、".join(known)
            )
        scenes = [(name, known[name]) for name in dict.fromkeys(wanted)]

    canvas_path = OUT_DIR / "canvas_466x466.rgb565"
    make_canvas(args.avatar_image, canvas_path)

    # 若仓库存在全身穿搭实盘帧，为魔法变身与全身实穿场景绑定真实 466x466 底图
    def _opt_canvas(src_png: Path, dst_name: str, fallback: Path) -> Path:
        if src_png.is_file():
            dst = OUT_DIR / dst_name
            make_canvas(src_png, dst)
            return dst
        return fallback

    jolly_idle_canvas = _opt_canvas(
        REPO_ROOT / "var" / "jolly_sprite_16" / "bbdv_frames" / "idle" / "frame_0000.png",
        "canvas_jolly_idle_466x466.rgb565",
        canvas_path,
    )
    outfits_dir = REPO_ROOT / "var" / "wardrobe_outfits"
    mime_canvas = _opt_canvas(
        outfits_dir / "french_mime" / "bbdv_frames" / "idle" / "frame_0000.png",
        "canvas_mime_466x466.rgb565",
        jolly_idle_canvas,
    )
    raincoat_canvas = _opt_canvas(
        outfits_dir / "raincoat" / "bbdv_frames" / "idle" / "frame_0000.png",
        "canvas_raincoat_466x466.rgb565",
        jolly_idle_canvas,
    )
    pajamas_canvas = _opt_canvas(
        outfits_dir / "pajamas" / "bbdv_frames" / "idle" / "frame_0000.png",
        "canvas_pajamas_466x466.rgb565",
        jolly_idle_canvas,
    )

    def _scene_canvas(scene_name: str) -> Path:
        if scene_name == "wardrobe_transform_weave":
            return jolly_idle_canvas
        if scene_name == "wardrobe_transform_burst":
            return mime_canvas
        if scene_name == "wardrobe_raincoat_rain":
            return raincoat_canvas
        if scene_name == "wardrobe_pajamas_stars":
            return pajamas_canvas
        if scene_name.startswith("wardrobe_"):
            return jolly_idle_canvas
        return canvas_path

    started = time.monotonic()
    info(f"渲染 {len(scenes)} 个场景（每个场景一个独立进程）")
    results: dict[str, SceneResult] = {}
    with ThreadPoolExecutor(max_workers=min(tc.jobs, len(scenes))) as pool:
        futures = [
            pool.submit(run_scene, exe_path, name, desc, _scene_canvas(name), args.verbose)
            for name, desc in scenes
        ]
        for future in as_completed(futures):
            result = future.result()
            results[result.name] = result
    ordered = [results[name] for name, _ in scenes]
    timings.append(("场景渲染", time.monotonic() - started))

    started = time.monotonic()
    for result in ordered:
        if result.ok:
            render_scene_images(result, args.round_scale)
        else:
            for stale in (f"{result.name}.png", f"{result.name}_round.png"):
                (OUT_DIR / "png" / stale).unlink(missing_ok=True)
    overview_path = OUT_DIR / "overview.png"
    make_overview(ordered, overview_path)
    timings.append(("转换出图", time.monotonic() - started))

    failed = [r for r in ordered if not r.ok]
    glyph_problems = 0
    lvgl_errors = 0
    info("场景结果：")
    for result in ordered:
        missing = int(result.stats.get("missing_glyphs", "0") or 0)
        warnings = int(result.stats.get("lvgl_warnings", "0") or 0)
        errors = int(result.stats.get("lvgl_errors", "0") or 0)
        glyph_problems += missing
        lvgl_errors += errors
        if result.ok:
            notes = []
            if missing:
                notes.append(f"缺字 {missing} 个")
            if warnings:
                notes.append(f"LVGL 警告 {warnings} 条")
            if errors:
                notes.append(f"LVGL 错误 {errors} 条")
            status = "正常" if not notes else "正常，但有" + "、".join(notes)
            print(f"  {result.name:<14} {status}（{result.desc}）", flush=True)
        else:
            print(f"  {result.name:<14} 失败：{result.error}（{result.desc}）", flush=True)
        print_scene_log(result)

    summary = "，".join(f"{label} {seconds:.1f} 秒" for label, seconds in timings)
    total = sum(seconds for _, seconds in timings)
    info(f"耗时：{summary}，合计 {total:.1f} 秒")
    info(f"产物目录：{OUT_DIR}")
    info(f"  总览图：{overview_path}")
    info(f"  单张图：{OUT_DIR / 'png'}/<场景名>.png 为方形原图，<场景名>_round.png 为圆形遮罩图")
    if auto_stubbed:
        warn("本次有函数用自动空桩顶替：" + "、".join(auto_stubbed))

    if failed:
        names = "、".join(r.name for r in failed)
        raise BuildError(
            f"{len(failed)} 个场景渲染失败：{names}。"
            f"各场景的输出见上方，也保存在 {rel(OUT_DIR / 'logs')}/ 下"
        )
    if args.strict and (glyph_problems or lvgl_errors or auto_stubbed):
        raise BuildError("严格模式：存在缺字、LVGL 错误日志或自动空桩，详见上方输出")
    info(f"完成：{len(ordered)} 个场景全部渲染成功")
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        return run(parse_args(argv))
    except BuildError as exc:
        print(f"[界面预览器] 失败：{exc}", file=sys.stderr, flush=True)
        return 1
    except KeyboardInterrupt:
        print("[界面预览器] 已被用户中断", file=sys.stderr, flush=True)
        return 130


if __name__ == "__main__":
    sys.exit(main())
