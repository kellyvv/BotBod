#!/usr/bin/env python3
"""BotBod 自主 Zephyr 固件通用嵌入式 C 静态安全扫描器。

从原包装层安全扫描器演进而来，聚焦通用嵌入式 C 安全基线：
1. 防密钥与认证凭据日志泄露（阻断 LOG_HEXDUMP_*、%*ph 及带标志/宽度/下标/偏移的敏感参数打印）；
2. 受控串口调试命令全词匹配审查（阻断前缀/子串匹配绕过与未登记白名单命令）；
3. CMake 与 Kconfig 构建安全基线（阻断危险警告降级/静默标志、裸明文私钥引用与受限依赖）；
4. 可选严格目录骨架检查。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

# 敏感变量命名正则（覆盖预共享密钥、认证令牌、随机数、消息认证码与凭据缓冲）
SECRET_NAME_RE = re.compile(
    r"(^|[._>])(sdk_|bb_|ble_)?(token|tok|key|k|secret|nonce|mac|hmac|seal|password|"
    r"cred|creds|credentials|access|refresh|psk)(_buf|_raw)?$",
    re.IGNORECASE,
)

# 日志与格式化调用识别正则
LOG_CALL_RE = re.compile(
    r"\b(LOG_(?:INF|WRN|ERR|DBG|HEXDUMP_\w+)|printk|snprintk|printf)\s*\("
)

# 危险格式占位符：覆盖 C99 标准标志、可选宽度/精度（含动态 *）、长度修饰符及 s/p/x/X
UNSAFE_FMT_RE = re.compile(
    r"%(?:[#\-+ 0']*(?:\*|[0-9]+)?(?:\.(?:\*|[0-9]*))?(?:hh|ll|[hljzt])?[xXsp])"
)

# 标识符与结构体成员提取正则
IDENT_RE = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]*(?:(?:\.|->)[A-Za-z_][A-Za-z0-9_]*)*"
)

# 前导 C 类型强转剥离正则
CAST_PREFIX_RE = re.compile(
    r"^\(\s*[A-Za-z_][A-Za-z0-9_\s\*]*\)\s*(?=\S)"
)

# 串口相关字符串比较函数识别正则
CONSOLE_CMP_CALL_RE = re.compile(
    r"\b(strcmp|strcasecmp|strncmp|strncasecmp|memcmp|bcmp|strstr|strcasestr)\s*\("
)

# 单字符下标前缀绕过正则
INDEX_CHAR_CMP_RE = re.compile(
    r"(?:\b[A-Za-z_][A-Za-z0-9_]*\s*\[\s*\d+\s*\]\s*(?:==|!=)\s*'[^']+'|"
    r"'[^']+'\s*(?:==|!=)\s*[A-Za-z_][A-Za-z0-9_]*\s*\[\s*\d+\s*\])"
)

# CMake 危险警告屏蔽与降级标志正则
UNSAFE_WARN_RE = re.compile(
    r"(?:^|[\s\"';(])(?:-Wno-incompatible-pointer-types|-Wno-error(?:=[A-Za-z0-9_-]+)?)"
    r"(?=$|[\s\"';)])",
    re.IGNORECASE,
)
SUPPRESS_ALL_WARN_RE = re.compile(r"(?:^|[\s\"';(])-w(?=$|[\s\"';)])")

# 构建配置中禁止引入的通用风险项（分段拼接避免脚本自扫误报）
_FORBIDDEN_KEY_FILE = "dev_signing_" + "key.pem"
_FORBIDDEN_CODEC = "lib" + "x" + "264"
_PEM_HEADER_MARKER = "-" * 5 + "BEGIN "


@dataclass(frozen=True)
class SafetyViolation:
    """单条固件静态安全违规记录。"""

    rule_id: str
    path: str
    line: int
    detail: str


def _split_c_args(arg_text: str) -> list[str]:
    """按顶层逗号安全拆分 C 函数调用参数，忽略引号与嵌套括号内部逗号。"""
    out: list[str] = []
    depth = 0
    cur: list[str] = []
    quote: str | None = None
    escaped = False

    for ch in arg_text:
        if quote is not None:
            cur.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue

        if ch in ('"', "'"):
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            out.append("".join(cur).strip())
            cur = []
            continue
        cur.append(ch)

    out.append("".join(cur).strip())
    return out


def _strip_c_comments(text: str) -> str:
    """将 C 源码注释替换为等量换行符以保留精确行号。"""
    pattern = re.compile(r"//[^\n]*|/\*[\s\S]*?\*/")

    def _repl(match: re.Match[str]) -> str:
        return "\n" * match.group(0).count("\n")

    return pattern.sub(_repl, text)


def _strip_outer_parens(expr: str) -> str:
    """仅当首尾圆括号确实互相配对时才剥离最外层括号。"""
    s = expr.strip()
    while len(s) >= 2 and s[0] == "(" and s[-1] == ")":
        depth = 0
        quote: str | None = None
        escaped = False
        matched_at_end = True
        for i, ch in enumerate(s):
            if quote is not None:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == quote:
                    quote = None
                continue
            if ch in ('"', "'"):
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i < len(s) - 1:
                    matched_at_end = False
                    break
        if matched_at_end and depth == 0:
            s = s[1:-1].strip()
        else:
            break
    return s


def _strip_subscript_blocks(expr: str) -> str:
    """剥离表达式中成对的数组下标块 [...]（忽略引号内部）。"""
    out: list[str] = []
    bracket_depth = 0
    quote: str | None = None
    escaped = False

    for ch in expr:
        if quote is not None:
            if bracket_depth == 0:
                out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue

        if ch in ('"', "'"):
            quote = ch
            if bracket_depth == 0:
                out.append(ch)
        elif ch == "[":
            bracket_depth += 1
        elif ch == "]":
            if bracket_depth > 0:
                bracket_depth -= 1
            else:
                out.append(ch)
        elif bracket_depth == 0:
            out.append(ch)

    return "".join(out).strip()


def _split_top_level_add_sub(expr: str) -> list[str]:
    """按顶层二元算术与按位运算符（保留 -> 成员操作符）拆分偏移或掩码表达式。"""
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    quote: str | None = None
    escaped = False
    n = len(expr)
    i = 0

    while i < n:
        ch = expr[i]
        if quote is not None:
            cur.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            i += 1
            continue

        if ch in ('"', "'"):
            quote = ch
            cur.append(ch)
        elif ch in "([{":
            depth += 1
            cur.append(ch)
        elif ch in ")]}":
            depth = max(0, depth - 1)
            cur.append(ch)
        elif depth == 0 and ch == "-" and i + 1 < n and expr[i + 1] == ">":
            cur.append("->")
            i += 2
            continue
        elif depth == 0 and (
            (ch in "<>" and i + 1 < n and expr[i + 1] == ch)
            or ch in "+-&|^*/%"
        ):
            if i + 1 < n and expr[i + 1] == ch:
                i += 2
            else:
                i += 1
            token = "".join(cur).strip()
            if token:
                parts.append(token)
            cur = []
            continue
        else:
            cur.append(ch)
        i += 1

    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def _normalize_arg_expr(expr: str) -> str:
    """剥离外层括号、前导类型强转、一元运算符及数组下标。"""
    cleaned = expr.strip()
    while True:
        prev = cleaned
        cleaned = _strip_outer_parens(cleaned)
        cleaned = CAST_PREFIX_RE.sub("", cleaned).strip()
        cleaned = _strip_outer_parens(cleaned)
        cleaned = cleaned.lstrip("&*+-~!").strip()
        cleaned = _strip_subscript_blocks(cleaned)
        cleaned = _strip_outer_parens(cleaned)
        if cleaned == prev:
            break
    return cleaned


def _extract_secret_idents(expr: str) -> list[str]:
    """从日志格式化实参表达式中提取全部命中的敏感变量或成员路径。"""
    found: list[str] = []
    seen: set[str] = set()
    queue = [expr]

    while queue:
        cur = _normalize_arg_expr(queue.pop(0))
        if not cur:
            continue
        parts = _split_top_level_add_sub(cur)
        if len(parts) > 1:
            queue.extend(parts)
            continue
        if IDENT_RE.fullmatch(cur) and SECRET_NAME_RE.search(cur):
            if cur not in seen:
                seen.add(cur)
                found.append(cur)

    return found


def scan_c_log_secrets(path: Path) -> list[SafetyViolation]:
    """扫描单个 C 文件的秘密日志与十六进制密钥打印漏洞。"""
    violations: list[SafetyViolation] = []
    raw_text = path.read_text(encoding="utf-8")
    text = _strip_c_comments(raw_text)

    if _PEM_HEADER_MARKER in raw_text and "PRIVATE KEY" in raw_text:
        violations.append(
            SafetyViolation(
                rule_id="SECRET-EMBEDDED-KEY",
                path=str(path),
                line=1,
                detail="禁止在固件源码中硬编码明文 PEM 私钥",
            )
        )

    for match in LOG_CALL_RE.finditer(text):
        func_name = match.group(1)
        idx = match.end()
        depth = 1
        quote: str | None = None
        escaped = False

        while idx < len(text) and depth > 0:
            ch = text[idx]
            if quote is not None:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == quote:
                    quote = None
            else:
                if ch in ('"', "'"):
                    quote = ch
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
            idx += 1

        args = _split_c_args(text[match.end() : idx - 1])
        line_no = text.count("\n", 0, match.start()) + 1

        if func_name.startswith("LOG_HEXDUMP"):
            violations.append(
                SafetyViolation(
                    rule_id="LOG-HEXDUMP",
                    path=str(path),
                    line=line_no,
                    detail=f"禁止使用十六进制转储日志宏 {func_name}",
                )
            )
            continue

        fmt_arg_index = 2 if func_name == "snprintk" else 0
        fmt_arg = args[fmt_arg_index] if len(args) > fmt_arg_index else ""
        fmt = "".join(re.findall(r'"((?:[^"\\]|\\.)*)"', fmt_arg))
        fmt_clean = fmt.replace("%%", "")

        if "%*ph" in fmt_clean:
            violations.append(
                SafetyViolation(
                    rule_id="LOG-HEXBUF",
                    path=str(path),
                    line=line_no,
                    detail="禁止使用 %*ph 打印十六进制缓冲区",
                )
            )

        if not UNSAFE_FMT_RE.search(fmt_clean):
            continue

        for raw_arg in args[fmt_arg_index + 1 :]:
            for ident in _extract_secret_idents(raw_arg):
                violations.append(
                    SafetyViolation(
                        rule_id="LOG-SECRET-FORMAT",
                        path=str(path),
                        line=line_no,
                        detail=f"日志格式化禁止传入敏感变量 '{ident}'",
                    )
                )

    return violations


def _mask_c_string_literals(text: str) -> str:
    """将 C 字符串与字符字面量内容替换为等长空格，防止干扰函数调用位置匹配。"""
    out: list[str] = []
    quote: str | None = None
    escaped = False

    for ch in text:
        if quote is not None:
            out.append("\n" if ch == "\n" else " ")
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue

        if ch in ('"', "'"):
            quote = ch
            out.append(" ")
        else:
            out.append(ch)

    return "".join(out)


def _iter_console_cmp_calls(text: str) -> list[tuple[str, int, list[str]]]:
    """遍历文本中全部 strcmp/strncmp/memcmp/strstr 调用及其偏移与拆分参数。"""
    masked = _mask_c_string_literals(text)
    calls: list[tuple[str, int, list[str]]] = []

    for match in CONSOLE_CMP_CALL_RE.finditer(masked):
        func_name = match.group(1)
        idx = match.end()
        depth = 1
        quote: str | None = None
        escaped = False

        while idx < len(text) and depth > 0:
            ch = text[idx]
            if quote is not None:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == quote:
                    quote = None
            else:
                if ch in ('"', "'"):
                    quote = ch
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
            idx += 1

        if depth == 0:
            raw_args = text[match.end() : idx - 1]
            calls.append((func_name, match.start(), _split_c_args(raw_args)))

    return calls


def _extract_c_string_literal(arg: str) -> str | None:
    """若参数完全由一个或多个相邻 C 字符串字面量组成，则返回合并后的字符串。"""
    stripped = _strip_outer_parens(arg.strip())
    if not stripped:
        return None
    full_str_re = re.compile(r'^(?:"(?:[^"\\]|\\.)*"\s*)+$')
    if not full_str_re.fullmatch(stripped):
        return None
    return "".join(re.findall(r'"((?:[^"\\]|\\.)*)"', stripped))


def _collect_classified_words(text: str) -> set[str]:
    """从 C 源码文本中提取 BB_CONSOLE_CLASS_* 白名单登记词。"""
    return set(re.findall(r'\{\s*"([^"]+)"\s*,\s*BB_CONSOLE_CLASS_\w+\s*\}', text))


def scan_c_console_words(
    path: Path, *, extra_classified_words: set[str] | None = None
) -> list[SafetyViolation]:
    """全文件扫描串口命令实现：拦截前缀/子串比较并校验全部 strcmp 字面量已归类。"""
    violations: list[SafetyViolation] = []
    raw_text = path.read_text(encoding="utf-8")
    text = _strip_c_comments(raw_text)

    classified_words = _collect_classified_words(text)
    if extra_classified_words:
        classified_words |= extra_classified_words

    for m in INDEX_CHAR_CMP_RE.finditer(text):
        line_no = text.count("\n", 0, m.start()) + 1
        violations.append(
            SafetyViolation(
                rule_id="CONSOLE-PREFIX-MATCH",
                path=str(path),
                line=line_no,
                detail="禁止使用下标单字符比较进行串口命令前缀匹配",
            )
        )

    for func_name, offset, args in _iter_console_cmp_calls(text):
        line_no = text.count("\n", 0, offset) + 1

        if func_name in ("strncmp", "strncasecmp", "strstr", "strcasestr"):
            violations.append(
                SafetyViolation(
                    rule_id="CONSOLE-PREFIX-MATCH",
                    path=str(path),
                    line=line_no,
                    detail=f"禁止在固件源码中使用 {func_name} 进行前缀或子串匹配",
                )
            )
            continue

        if func_name in ("memcmp", "bcmp"):
            has_str_lit = any(_extract_c_string_literal(a) is not None for a in args[:2])
            has_cmd_var = any(
                re.search(r"\b(?:cmd|word|console|line|p)\b", a) for a in args[:2]
            )
            if has_str_lit or has_cmd_var:
                violations.append(
                    SafetyViolation(
                        rule_id="CONSOLE-PREFIX-MATCH",
                        path=str(path),
                        line=line_no,
                        detail=f"禁止在固件源码中使用 {func_name} 对字符串或命令缓冲做前缀比较",
                    )
                )
            continue

        if func_name in ("strcmp", "strcasecmp") and len(args) == 2:
            lit0 = _extract_c_string_literal(args[0])
            lit1 = _extract_c_string_literal(args[1])
            word: str | None = None
            if lit0 is not None and lit1 is None:
                word = lit0
            elif lit1 is not None and lit0 is None:
                word = lit1
            if word is not None and word not in classified_words:
                violations.append(
                    SafetyViolation(
                        rule_id="CONSOLE-UNCLASSIFIED-WORD",
                        path=str(path),
                        line=line_no,
                        detail=f"串口命令 '{word}' 未在 k_bb_console_words[] 白名单分类表中登记",
                    )
                )

    return violations


def _strip_cmake_line_comment(line: str) -> str:
    """剥离 CMake 单行中引号外部的 # 注释内容。"""
    quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch == '"':
            quote = '"'
        elif ch == "#":
            return line[:idx]
    return line


def scan_build_files(firmware_dir: Path) -> list[SafetyViolation]:
    """校验 CMakeLists.txt、Kconfig 与 prj.conf 构建安全基线。"""
    violations: list[SafetyViolation] = []
    cmake_file = firmware_dir / "CMakeLists.txt"

    if cmake_file.exists():
        content = cmake_file.read_text(encoding="utf-8")
        lines = content.splitlines()
        if "${CMAKE_CURRENT_LIST_DIR}" not in content:
            violations.append(
                SafetyViolation(
                    rule_id="CMAKE-PATH-ISOLATION",
                    path=str(cmake_file),
                    line=1,
                    detail="CMakeLists.txt 必须使用 ${CMAKE_CURRENT_LIST_DIR} 引用自身源码路径",
                )
            )

        for idx, line in enumerate(lines, start=1):
            stripped = _strip_cmake_line_comment(line).strip()
            if not stripped:
                continue
            lower = stripped.lower()
            if UNSAFE_WARN_RE.search(stripped) or SUPPRESS_ALL_WARN_RE.search(stripped):
                violations.append(
                    SafetyViolation(
                        rule_id="CMAKE-UNSAFE-WARNING-FLAG",
                        path=str(cmake_file),
                        line=idx,
                        detail="禁止屏蔽或降级编译期原型校验与警告检查标志",
                    )
                )
            for forbidden in (_FORBIDDEN_CODEC, _FORBIDDEN_KEY_FILE):
                if forbidden in lower:
                    violations.append(
                        SafetyViolation(
                            rule_id="CMAKE-FORBIDDEN-DIRECTIVE",
                            path=str(cmake_file),
                            line=idx,
                            detail=f"CMakeLists.txt 包含受限指令或开发测试私钥 '{forbidden}'",
                        )
                    )

    for cfg_name in ("Kconfig", "prj.conf"):
        cfg_file = firmware_dir / cfg_name
        if not cfg_file.exists():
            continue
        for idx, line in enumerate(cfg_file.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if _FORBIDDEN_KEY_FILE in stripped.lower():
                violations.append(
                    SafetyViolation(
                        rule_id="CONFIG-FORBIDDEN-KEY",
                        path=str(cfg_file),
                        line=idx,
                        detail=f"{cfg_name} 禁止引用公开开发测试签名私钥",
                    )
                )

    return violations


def _is_host_test_file(target_root: Path, c_file: Path) -> bool:
    """判定是否为 tests/ 下的主机侧测试驱动文件。"""
    try:
        rel = c_file.relative_to(target_root)
    except ValueError:
        return False
    return bool(rel.parts) and rel.parts[0] == "tests"


def run_safety_check(
    target: Path, *, require_firmware_layout: bool = False
) -> list[SafetyViolation]:
    """执行自主 Zephyr 固件目录或单文件完整静态安全扫描。"""
    violations: list[SafetyViolation] = []

    if target.is_file():
        if target.suffix == ".c":
            violations.extend(scan_c_log_secrets(target))
            violations.extend(scan_c_console_words(target))
        elif target.name in ("CMakeLists.txt", "Kconfig", "prj.conf"):
            violations.extend(scan_build_files(target.parent))
        return violations

    if require_firmware_layout:
        required = (
            "CMakeLists.txt",
            "Kconfig",
            "prj.conf",
            "version.txt",
            "README.md",
            "include/botbod_ble_proto.h",
            "include/botbod_zephyr_app.h",
            "src/botbod_ble_proto.c",
            "src/botbod_zephyr_app.c",
        )
        for req in required:
            if not (target / req).exists():
                violations.append(
                    SafetyViolation(
                        rule_id="FIRMWARE-MISSING-FILE",
                        path=str(target / req),
                        line=0,
                        detail=f"缺少独立固件工程必需文件：{req}",
                    )
                )

    c_files = sorted(target.rglob("*.c"))
    global_classified: set[str] = set()
    for c_file in c_files:
        if not _is_host_test_file(target, c_file):
            global_classified |= _collect_classified_words(
                _strip_c_comments(c_file.read_text(encoding="utf-8"))
            )

    for c_file in c_files:
        violations.extend(scan_c_log_secrets(c_file))
        if not _is_host_test_file(target, c_file):
            violations.extend(
                scan_c_console_words(c_file, extra_classified_words=global_classified)
            )

    violations.extend(scan_build_files(target))
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="BotBod 自主 Zephyr 固件通用嵌入式 C 静态安全扫描器"
    )
    default_root = Path(__file__).resolve().parent.parent
    parser.add_argument(
        "target",
        nargs="?",
        default=str(default_root),
        help="待扫描的固件根目录、源码目录或 C 文件路径",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="输出格式（text 或 json）",
    )
    parser.add_argument(
        "--strict-layout",
        action="store_true",
        help="强制校验完整独立固件工程目录布局",
    )
    args = parser.parse_args(argv)
    target = Path(args.target)

    if not target.exists():
        msg = f"目标路径不存在：{target}"
        if args.format == "json":
            print(json.dumps({"passed": False, "error": msg}, ensure_ascii=False))
        else:
            print(f"check_firmware_safety: {msg}", file=sys.stderr)
        return 2

    violations = run_safety_check(target, require_firmware_layout=args.strict_layout)
    passed = len(violations) == 0

    if args.format == "json":
        payload = {
            "target": str(target),
            "passed": passed,
            "violations": [asdict(v) for v in violations],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        if violations:
            print("check_firmware_safety: 发现安全违规：", file=sys.stderr)
            for item in violations:
                print(
                    f"  {item.path}:{item.line}: [{item.rule_id}] {item.detail}",
                    file=sys.stderr,
                )
        else:
            print(f"check_firmware_safety: 通过静态安全检查（目标：{target}）")

    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
