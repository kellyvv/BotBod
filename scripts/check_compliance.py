#!/usr/bin/env python3
"""BotBod 五项合规剥离与许可证自动扫描门控脚本。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import unicodedata
from dataclasses import asdict, dataclass
from pathlib import Path

# 按路径段精确排除构建/缓存目录，保留 dist/（确保 firmware/assets/dist 纳入审计）与 scripts/、docs/
EXCLUDED_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "node_modules",
        "managed_components",
        "build",
        ".agents",
    }
)

# 仅在扫描根目录顶层排除被 .gitignore 忽略的运行时与本地暂存目录（绝不放过源码子树中的同名目录）
ROOT_EXCLUDED_DIR_NAMES: frozenset[str] = frozenset({"var"})

# 规则编号常量（R4 通过拼接避免自身标识符命中正则）
_RULE_R1 = "R1-AVATAR"
_RULE_R2 = "R2-WAKEWORD"
_RULE_R3 = "R3-SIGNKEY"
_RULE_R4 = "R4-" + "X" + "264"
_RULE_R5 = "R5-MUSEBIND"
_RULE_SYMLINK = "SYMLINK-GUARD"

# 通过分段拼接与中性变量命名构造全部敏感关键字，确保脚本自身接受全量扫描且零误报
_AVATAR_BRAND = "jolly" + "bot"
_OLD_ANIM = "happy_" + "anim"
_AVATAR_DIR_REF = "esp32/ava" + "tar/"
_AVATAR_REL_REF = "../ava" + "tar/happy_" + "anim"
_AVATAR_PIXEL_REF = "ava" + "tar/muse_" + "pixel.c"
_GEN_OLD_ANIM = "gen_happy_" + "anim.py"

_WW_STEM = "hey_" + "muse"
_WW_PTE = _WW_STEM + ".pte"
_WW_JSON = _WW_STEM + ".json"
_WW_S_IN = _WW_STEM + "_pte.S.in"
_WW_S = _WW_STEM + "_pte.S"
_WW_PHRASE = "hey " + "muse"

_DEV_PEM_NAME = "dev_signing_" + "key.pem"

_CODEC_BASE = "x" + "264"
_CODEC_LIB = "lib" + _CODEC_BASE
_CODEC_MG = "mg" + _CODEC_BASE
_CODEC_LIBMG = "libmg" + _CODEC_BASE
_BUILD_CODEC_SH = "build_" + _CODEC_BASE + ".sh"
_CHECK_CODEC_SH = "check_" + _CODEC_BASE + ".sh"

_TOKEN_PFX = "mg" + "st_"
_PROPRIETARY_DOMAINS: tuple[str, ...] = (
    "gadgets." + "muse.ai",
    "api." + "muse.ai",
    "hatch-api." + "meta.ai",
    "hatch." + "metaaivm.com",
)
# ADR-0006：仅在独立北向插件 adapters/muse-gadget/ 内放行 2 个可配置官方默认端点
_MUSE_GADGET_ALLOWED_DEFAULT_DOMAINS: frozenset[str] = frozenset(
    {
        "api." + "muse.ai",
        "hatch." + "metaaivm.com",
    }
)

# 上游五项合规红线实盘 SHA-256 指纹集合
FORBIDDEN_AVATAR_SHA256S: set[str] = {
    "0d0081161592406e47a29f3b6f507aec48b247c0dd74010231c8060b0d1f0cfe",  # 上游默认 GIF 形象
    "547e5201bcf8667a6603d3323d4f973059bbf605f20461bc09f67b30a34c5c21",  # 上游动画 C 源码
    "50721fcdbaffdcf277e5b5713dbeb5d98b7f1ec7da8b4da3d67b425e165b34c1",  # 上游动画头文件
    "9495dbf389fe02ce66ff6fcadf5b71f5bd31f4be44ec05a99437f4707adb94f7",  # 上游像素形象驱动
}

FORBIDDEN_WAKEWORD_SHA256S: set[str] = {
    "ad31331ef5d1782b60952df634c32a4c065492a8c635b240982bb681b6b95cbc",  # 上游品牌唤醒词模型
    "8f49de99f6aae3f0d34c988a7560ee87d754364622034bf73b8e48c598368536",  # 上游唤醒词配置
}

FORBIDDEN_KEY_FILE_SHA256S: set[str] = {
    "e57311281ea0478a80be57036768ef71481804eab73182b2b70255311a2ded6a",  # 上游公开开发测试私钥文件
}

FORBIDDEN_KEY_PUB_SHA256S: set[str] = {
    "ad81bb60d2b0428e64da51fbe748c33053bc16ff7191c5078acc75ed95adc66b",  # 上游开发测试私钥公钥 DER
}

# 预编译正则表达式
_FORBIDDEN_AVATAR_FILENAMES = frozenset(
    {
        _OLD_ANIM + ".c",
        _OLD_ANIM + ".h",
        _GEN_OLD_ANIM,
    }
)
_FORBIDDEN_WW_FILENAMES = frozenset(
    {
        _WW_PTE,
        _WW_JSON,
        _WW_S_IN,
        _WW_S,
    }
)

_WW_KEY_GROUP = (
    r"(?:CONFIG_MUSE_WAKEWORD_ENABLE"
    r"|CONFIG_MUSE_WAKEWORD_EXECUTORCH"
    r"|MUSE_WAKEWORD)"
)
_WW_ENABLE_VALUES = r"(?:y|Y|1|[Oo][Nn]|[Tt][Rr][Uu][Ee]|[Yy][Ee][Ss])"
# 赋值左侧允许汉字与中文全角标点邻接，排除英文标识符前缀粘连与 !<> 运算符，同时保留 -D 宏参数
_WW_LEFT_ASSIGN = r"(?<![A-Za-z0-9_!<>])(?:-D)?"
# 赋值右侧禁止紧跟字母数字下划线点减号或单斜杠（放行 // 行内注释与中文全角标点）
_WW_RIGHT_BOUND = r"(?![A-Za-z0-9_.-]|/(?!/))"
# CMake 参数间隙：单个空白或行内 # 注释（首字符 \s 与 # 严格互斥，消除正则回溯风险）
_CMAKE_SEP = r"(?:\s|#[^\n]*)+"
_WW_ENABLE_RE = re.compile(
    r"(?:"
    + _WW_LEFT_ASSIGN
    + _WW_KEY_GROUP
    + r"\s*[:?]?=\s*(?:[\"']?"
    + _WW_ENABLE_VALUES
    + r"[\"']?)"
    + _WW_RIGHT_BOUND
    + r"|(?<![A-Za-z0-9_!<>])(?:[\"']?)"
    + _WW_KEY_GROUP
    + r"(?:[\"']?)\s*:\s*(?:[\"']?"
    + _WW_ENABLE_VALUES
    + r"[\"']?)"
    + _WW_RIGHT_BOUND
    + r"|(?:^|\s)#\s*define\s+"
    + _WW_KEY_GROUP
    + r"\s+(?:"
    + _WW_ENABLE_VALUES
    + r"|\(\s*"
    + _WW_ENABLE_VALUES
    + r"\s*\))(?=\s|$|//|/\*)"
    + r"|(?<![A-Za-z0-9_])os\.(?:environ|getenv)(?:\s*\[\s*|[\s\S]{0,8}?)[\"']"
    + _WW_KEY_GROUP
    + r"[\"']\s*\]\s*=\s*[\"']?"
    + _WW_ENABLE_VALUES
    + r"[\"']?"
    + _WW_RIGHT_BOUND
    + r"|^[ \t]*ENV[ \t]+"
    + _WW_KEY_GROUP
    + r"[ \t]+[\"']?"
    + _WW_ENABLE_VALUES
    + r"[\"']?"
    + _WW_RIGHT_BOUND
    + r"|(?:^|[\s;])[Ss][Ee][Tt]\s*\("
    + r"(?:" + _CMAKE_SEP + r")?"
    + r"(?:[\"']?(?:ENV\s*\{\s*"
    + _WW_KEY_GROUP
    + r"\s*\}|"
    + _WW_KEY_GROUP
    + r")[\"']?)"
    + _CMAKE_SEP
    + r"(?:[\"']?"
    + _WW_ENABLE_VALUES
    + r"[\"']?)(?=\s|\)|#|$)"
    + r"|(?:^|[\s;])[Oo][Pp][Tt][Ii][Oo][Nn]\s*\("
    + r"(?:" + _CMAKE_SEP + r")?"
    + r"(?:[\"']?)"
    + _WW_KEY_GROUP
    + r"(?:[\"']?)"
    + _CMAKE_SEP
    + r"(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s)#]+)"
    + _CMAKE_SEP
    + r"(?:[\"']?"
    + _WW_ENABLE_VALUES
    + r"[\"']?)(?:\s|#[^\n]*)*(?:\)|$)"
    + r")",
    re.MULTILINE,
)
# 非 Markdown 源码中无右值开关宏（严格排除 #undef、行首 // 注释以及带 0/n/OFF/FALSE 值的定义）
_WW_DEFINE_NOVAL_RE = re.compile(
    r"^[ \t]*#[ \t]*define[ \t]+"
    + _WW_KEY_GROUP
    + r"[ \t]*(?:(?://|/\*).*)?$",
    re.MULTILINE,
)
_WW_PHRASE_RE = re.compile(
    r"""(["'])""" + re.escape(_WW_PHRASE) + r"""\1""",
    re.IGNORECASE,
)

_PEM_BEGIN_MARK = "-" * 5 + "BEGIN "
_PEM_END_MARK = "-" * 5 + "END "
_PEM_KEY_LABEL = r"[A-Z0-9 ]*PRIVATE KEY"
_PEM_PRIVATE_KEY_RE = re.compile(
    re.escape(_PEM_BEGIN_MARK)
    + _PEM_KEY_LABEL
    + r"-----"
    + r"(?:(?!"
    + re.escape(_PEM_BEGIN_MARK)
    + r")[\s\S])+?"
    + re.escape(_PEM_END_MARK)
    + _PEM_KEY_LABEL
    + r"-----"
)
_SIGNING_KEY_CONFIG_RE = re.compile(
    r"(?:"
    r"CONFIG_SECURE_BOOT_SIGNING_KEY[\"']?\s*(?:[:?]?=|:)\s*[\"']?[^\n\"']*"
    + re.escape(_DEV_PEM_NAME)
    + r"|(?:^|[\s;])[Ss][Ee][Tt]\s*\(\s*(?:[\"']?(?:ENV\s*\{\s*)?"
    r"CONFIG_SECURE_BOOT_SIGNING_KEY(?:\s*\})?[\"']?)"
    + _CMAKE_SEP
    + r"[^)]*?"
    + re.escape(_DEV_PEM_NAME)
    + r")",
    re.IGNORECASE,
)

_CODEC_PY = "py" + _CODEC_BASE
_CODEC_WORD_RE = re.compile(
    r"(?:-l\s*(?:lib)?(?:mg)?"
    + _CODEC_BASE
    + r"|(?<![0-9a-zA-Z])(?:"
    + "|".join([_CODEC_LIBMG, _CODEC_LIB, _CODEC_MG, _CODEC_PY, _CODEC_BASE])
    + r")(?![0-9]))",
    re.IGNORECASE,
)


# 仅具备反斜杠十六进制字节转义语义的编程语言源码白名单，模板与配置文件一律严禁放行
_HEX_BYTE_ESCAPE_EXTS = frozenset(
    {
        ".py",
        ".pyi",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".cxx",
        ".hpp",
        ".hh",
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".jsx",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".swift",
    }
)


def _supports_hex_byte_escape(rel_path: Path | None) -> bool:
    """判断文件类型是否属于具备反斜杠十六进制字节转义语义的编程语言源码白名单。"""
    if rel_path is None:
        return False
    return rel_path.suffix.lower() in _HEX_BYTE_ESCAPE_EXTS


def _contains_forbidden_codec_identifier(
    text: str, *, allow_hex_escape: bool = True
) -> bool:
    """检测禁止的 GPL 视频编码标识符，仅对具备字节转义语义的源码放行严格小写 x 奇数反斜杠转义。"""
    for match in _CODEC_WORD_RE.finditer(text):
        token = match.group(0)
        if allow_hex_escape and token.startswith(_CODEC_BASE):
            idx = match.start() - 1
            backslash_count = 0
            while idx >= 0 and text[idx] == "\\":
                backslash_count += 1
                idx -= 1
            if backslash_count % 2 == 1:
                continue
        return True
    return False
_CODEC_MD_BUILD_RE = re.compile(
    r"(?:-l\s*(?:lib)?(?:mg)?" + _CODEC_BASE
    + r"|--enable-" + _CODEC_LIB
    + r"|#include\s*<(?:lib)?(?:mg)?" + _CODEC_BASE + r"\.h>"
    + r"|" + re.escape(_BUILD_CODEC_SH)
    + r"|" + re.escape(_CHECK_CODEC_SH)
    + r")",
    re.IGNORECASE,
)

_REAL_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])" + re.escape(_TOKEN_PFX) + r"[A-Za-z0-9_-]{16,}(?![A-Za-z0-9])"
)
_TOKEN_PFX_RE = re.compile(r"(?<![A-Za-z0-9])" + re.escape(_TOKEN_PFX))


@dataclass(frozen=True)
class ComplianceViolation:
    """单条合规违规记录。"""

    rule_id: str
    path: str
    detail: str


@dataclass(frozen=True)
class ComplianceReport:
    """全仓合规检查聚合报告。"""

    root: str
    scanned_files: int
    excluded_dirs: list[str]
    passed: bool
    violations: list[ComplianceViolation]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


_KEY_CANDIDATE_EXTS = frozenset({".pem", ".key", ".der", ".p8", ".pkcs8", ".bin", ".crt"})
_DER_SNIFF_MAX_BYTES = 32 * 1024

_TEXT_SOURCE_EXTS = frozenset(
    {
        ".py",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".cxx",
        ".hpp",
        ".sh",
        ".bash",
        ".zsh",
        ".md",
        ".txt",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".conf",
        ".cmake",
        ".defaults",
        ".js",
        ".ts",
        ".mjs",
        ".cjs",
        ".jsx",
        ".tsx",
        ".java",
        ".kt",
        ".swift",
        ".xcconfig",
        ".pbxproj",
        ".proto",
        ".mk",
        ".env",
        ".local",
        ".xml",
        ".html",
        ".css",
        ".s",
        ".in",
    }
)
_TEXT_SOURCE_FILENAMES = frozenset(
    {
        "cmakelists.txt",
        "makefile",
        "dockerfile",
        "sdkconfig",
        "sdkconfig.defaults",
        ".gitignore",
        ".env",
        "license",
    }
)


def _is_known_text_path(rel_path: Path) -> bool:
    name_lower = rel_path.name.lower()
    return (
        rel_path.suffix.lower() in _TEXT_SOURCE_EXTS
        or name_lower in _TEXT_SOURCE_FILENAMES
        or name_lower.startswith(".env.")
        or ".env." in name_lower
    )


def _extract_leading_der_sequence(data: bytes) -> bytes | None:
    """若字节流以合法 ASN.1 DER SEQUENCE 开头，返回其精确 TLV 切片（剥离尾部填充）。"""
    if len(data) < 2 or data[0] != 0x30:
        return None
    length_byte = data[1]
    if length_byte < 0x80:
        total_len = 2 + length_byte
    else:
        num_len_bytes = length_byte & 0x7F
        if num_len_bytes == 0 or num_len_bytes > 4 or len(data) < 2 + num_len_bytes:
            return None
        content_len = int.from_bytes(data[2 : 2 + num_len_bytes], "big")
        total_len = 2 + num_len_bytes + content_len
    if total_len < 4 or total_len > len(data):
        return None
    return data[:total_len]


def _extract_public_spki_sha256(
    key_bytes: bytes, *, allow_openssl_fallback: bool = True
) -> str | None:
    """尝试从 PEM 或 DER 私钥字节中提取 SubjectPublicKeyInfo DER 的 SHA-256 指纹。"""
    der_candidates: list[bytes] = [key_bytes]
    leading_der = _extract_leading_der_sequence(key_bytes)
    if leading_der is not None and len(leading_der) != len(key_bytes):
        der_candidates.append(leading_der)

    try:
        from cryptography.hazmat.primitives import serialization
    except ImportError:
        serialization = None

    if serialization is not None:
        private_key = None
        loaders: list[tuple[object, bytes]] = [
            (serialization.load_pem_private_key, key_bytes),
        ]
        for candidate in der_candidates:
            loaders.append((serialization.load_der_private_key, candidate))

        for loader, payload in loaders:
            try:
                private_key = loader(payload, password=None)
                break
            except Exception:
                continue

        if private_key is None:
            return None

        spki_der = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        return _sha256_bytes(spki_der)

    if not allow_openssl_fallback:
        return None

    # 仅在环境未安装 cryptography 依赖时，降级尝试系统 openssl 命令
    for candidate in der_candidates:
        try:
            proc = subprocess.run(
                ["openssl", "pkey", "-pubout", "-outform", "DER"],
                input=candidate,
                capture_output=True,
                check=False,
                timeout=5,
            )
            if proc.returncode == 0 and proc.stdout:
                return _sha256_bytes(proc.stdout)
        except Exception:
            continue
    return None


def inspect_signing_key_bytes(key_bytes: bytes) -> tuple[str, str | None]:
    """计算私钥文件 SHA-256 与公钥 DER SHA-256（供扫描及单测复用）。"""
    file_hash = _sha256_bytes(key_bytes)
    pub_hash = _extract_public_spki_sha256(key_bytes)
    return file_hash, pub_hash


def _is_meta_muse_path(rel_path: Path) -> bool:
    """全面自主化后全仓零外部品牌豁免白名单，一律返回 False。"""
    del rel_path
    return False


def _is_muse_gadget_adapter_path(rel_path: Path) -> bool:
    """精确判定路径是否位于独立北向插件 adapters/muse-gadget/ 物理目录段内。"""
    return (
        len(rel_path.parts) >= 2
        and rel_path.parts[0] == "adapters"
        and rel_path.parts[1] == "muse-gadget"
    )


def _is_governance_doc(rel_path: Path) -> bool:
    if rel_path.suffix.lower() != ".md":
        return False
    if rel_path == Path("README.md"):
        return True
    if rel_path.parts and rel_path.parts[0] == "docs":
        return True
    if _is_meta_muse_path(rel_path):
        return True
    return False


_UTF16_CONSECUTIVE_ASCII_RE = re.compile(r"[\t\n\r\x20-\x7e]{2,}")
_UTF16LE_SLIDE_RE = re.compile(rb"(?:[\t\n\r\x20-\x7e]\x00){4,}")
_UTF16BE_SLIDE_RE = re.compile(rb"(?:\x00[\t\n\r\x20-\x7e]){4,}")
_BAD_TEXT_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ufffd]")
_UTF16_SCORE_SAMPLE_SEGMENT_CHARS = 16384


def _score_utf16_text(text: str) -> tuple[float, int] | None:
    """基于 unicodedata 评估 UTF-16 解码文本的可打印合法率，剔除成对空字符并允许极微量异常符。"""
    if not text:
        return None
    stripped = text.replace("\x00", "")
    if len(stripped) < 2:
        return None

    # 超大文本采样首、中、尾三段评分，兼顾全段识别精度与亚秒级扫描性能
    if len(stripped) > _UTF16_SCORE_SAMPLE_SEGMENT_CHARS * 3:
        mid = (len(stripped) // 2) - (_UTF16_SCORE_SAMPLE_SEGMENT_CHARS // 2)
        sample = (
            stripped[:_UTF16_SCORE_SAMPLE_SEGMENT_CHARS]
            + stripped[mid : mid + _UTF16_SCORE_SAMPLE_SEGMENT_CHARS]
            + stripped[-_UTF16_SCORE_SAMPLE_SEGMENT_CHARS:]
        )
    else:
        sample = stripped

    valid_count = 0
    ascii_count = 0
    minor_anomaly_count = 0
    for ch in sample:
        if ch == "\ufffd":
            return None
        code = ord(ch)
        if ch in "\t\n\r":
            valid_count += 1
            ascii_count += 1
            continue
        cat = unicodedata.category(ch)
        if cat in ("Cs", "Cn"):
            return None
        if cat == "Cc":
            if ch in "\f\v":
                minor_anomaly_count += 1
                continue
            return None
        if cat in ("Co", "Cf"):
            minor_anomaly_count += 1
            continue
        if cat[0] in ("L", "N", "P", "S", "Z"):
            valid_count += 1
            if 32 <= code <= 126:
                ascii_count += 1
            continue
        return None

    max_minor = max(1, int(len(sample) * 0.05))
    if minor_anomaly_count > max_minor:
        return None

    ratio = valid_count / len(sample)
    if ratio < 0.85:
        return None
    return (ratio, ascii_count)


_MIXED_ASCII_CHUNK_RE = re.compile(
    rb"(?:[\t\n\r\x20-\x7e]|\x00(?=[\t\n\r\x20-\x7e])){6,}"
)


def _find_utf16_slide_matches_by_offset(
    raw: bytes, pattern: re.Pattern[bytes], encoding: str
) -> dict[int, list[str]]:
    """按奇偶偏移分别扫描滑窗并去重收集局部连续 UTF-16 ASCII 片段（不设数量上限截断）。"""
    by_offset: dict[int, list[str]] = {}
    seen_by_offset: dict[int, set[str]] = {}
    for match in pattern.finditer(raw):
        offset = match.start() % 2
        frag = match.group(0).decode(encoding, errors="replace").replace("\x00", "")
        if not frag:
            continue
        bucket = by_offset.setdefault(offset, [])
        seen = seen_by_offset.setdefault(offset, set())
        if frag not in seen:
            seen.add(frag)
            bucket.append(frag)
    return by_offset


def _find_utf16_slide_matches(
    raw: bytes, pattern: re.Pattern[bytes], encoding: str
) -> tuple[list[int], list[str]]:
    """扫描字节流滑窗，返回命中奇偶偏移列表及去重后的局部连续 UTF-16 ASCII 片段文本。"""
    by_offset = _find_utf16_slide_matches_by_offset(raw, pattern, encoding)
    merged: list[str] = []
    seen: set[str] = set()
    for offset in sorted(by_offset):
        for frag in by_offset[offset]:
            if frag not in seen:
                seen.add(frag)
                merged.append(frag)
    return sorted(by_offset), merged


def _detect_utf16_candidates_with_fragments(
    raw: bytes,
) -> tuple[bool, list[tuple[str, int]], list[str]]:
    """探测有 BOM 或无 BOM 双偏移（0 与 1）的 UTF-16 编码候选列表及滑窗兜底片段。"""
    has_bom = False
    bom_pair: tuple[str, int] | None = None
    if raw.startswith(b"\xff\xfe") and not raw.startswith(b"\xff\xfe\x00\x00"):
        has_bom = True
        bom_pair = ("utf-16-le", 2)
    elif raw.startswith(b"\xfe\xff"):
        has_bom = True
        bom_pair = ("utf-16-be", 2)

    # 无 BOM 且纯非空字节流绝不可能是包含 ASCII 规则关键字的 UTF-16
    if not has_bom and b"\x00" not in raw:
        return (False, [], [])

    scan_base = 2 if has_bom else 0
    scan_bytes = raw[scan_base:]

    candidates: list[tuple[str, int]] = []
    seen_pairs: set[tuple[str, int]] = set()
    if bom_pair is not None:
        candidates.append(bom_pair)
        seen_pairs.add(bom_pair)

    scored: list[tuple[tuple[float, int], str, int]] = []
    if b"\x00" in scan_bytes:
        # 对双偏移（相对于 scan_bytes 为 0 与 1）分别做全段严格解码与通用字符评分
        for rel_offset in (0, 1):
            even_end = rel_offset + ((len(scan_bytes) - rel_offset) // 2) * 2
            if even_end - rel_offset < 4:
                continue
            even_slice = scan_bytes[rel_offset:even_end]
            for enc in ("utf-16-le", "utf-16-be"):
                try:
                    decoded = even_slice.decode(enc, errors="strict")
                except UnicodeDecodeError:
                    continue
                score = _score_utf16_text(decoded)
                if score is None:
                    continue
                stripped = decoded.replace("\x00", "")
                if not _UTF16_CONSECUTIVE_ASCII_RE.search(stripped):
                    continue
                scored.append((score, enc, scan_base + rel_offset))

    scored.sort(key=lambda item: item[0], reverse=True)
    for _, enc, abs_offset in scored:
        pair = (enc, abs_offset)
        if pair not in seen_pairs:
            candidates.append(pair)
            seen_pairs.add(pair)

    slide_fragments: list[str] = []
    seen_slide_frags: set[str] = set()
    if b"\x00" in scan_bytes:
        # 局部滑窗特征保底：按偏移分别去重收集，不与全文件评分集合互斥跳过，且无数量上限截断；
        # 对于 >256 KiB 且未通过全文件 UTF-16 评分的大体积纯二进制资产，仅保留滑窗片段视图，
        # 避免将数十 MB 压缩媒体反复整文件盲解为乱码字符串导致合规扫描超时。
        allow_full_slide_decode = has_bom or bool(scored) or len(raw) <= 256 * 1024
        for enc, slide_re in (
            ("utf-16-le", _UTF16LE_SLIDE_RE),
            ("utf-16-be", _UTF16BE_SLIDE_RE),
        ):
            by_offset = _find_utf16_slide_matches_by_offset(scan_bytes, slide_re, enc)
            for rel_offset in sorted(by_offset):
                if allow_full_slide_decode:
                    abs_pair = (enc, scan_base + rel_offset)
                    if abs_pair not in seen_pairs:
                        candidates.append(abs_pair)
                        seen_pairs.add(abs_pair)
                for frag in by_offset[rel_offset]:
                    if frag not in seen_slide_frags:
                        seen_slide_frags.add(frag)
                        slide_fragments.append(frag)

    return (has_bom, candidates, slide_fragments)


def _detect_utf16_candidates(raw: bytes) -> tuple[bool, list[tuple[str, int]]]:
    """探测有 BOM 或无 BOM 双偏移（0 与 1）的 UTF-16 编码候选列表（含滑窗兜底）。"""
    has_bom, candidates, _ = _detect_utf16_candidates_with_fragments(raw)
    return (has_bom, candidates)


def _detect_utf16_encoding(raw: bytes) -> tuple[str, int] | None:
    """识别带 BOM 或具有显著 UTF-16 特征（含双偏移与多语言文本）的最佳编码格式。"""
    _, candidates = _detect_utf16_candidates(raw)
    return candidates[0] if candidates else None


def _is_likely_text_with_nulls(raw: bytes, rel_path: Path | None) -> bool:
    """区分含局部或大段前导空字节的源码文本与真正的纯二进制图像/模型文件。"""
    if rel_path is not None and _is_known_text_path(rel_path):
        return True

    # 超大非文本后缀文件先取首/中/尾三段快速判别，避免对数十 MB 压缩媒体做全量正则替换
    if len(raw) > 131072:
        seg = 16384
        mid = (len(raw) // 2) - (seg // 2)
        sample_raw = raw[:seg] + raw[mid : mid + seg] + raw[-seg:]
        sample_stripped = sample_raw.replace(b"\x00", b"")
        if not sample_stripped:
            return False
        sample_dec = sample_stripped.decode("utf-8", errors="replace")
        sample_good = len(_BAD_TEXT_CHAR_RE.sub("", sample_dec))
        if (sample_good / len(sample_dec)) < 0.70:
            return False

    stripped = raw.replace(b"\x00", b"")
    if not stripped:
        return False
    decoded = stripped.decode("utf-8", errors="replace")
    good_chars = len(_BAD_TEXT_CHAR_RE.sub("", decoded))
    return (good_chars / len(decoded)) >= 0.85


_LARGE_FAST_SKIP_THRESHOLD_BYTES = 256 * 1024
# C 级 bytes.find 极速必要特征表（ASCII + UTF-16LE/BE，均已小写化）
_SUSPICIOUS_ASCII_NEEDLES: tuple[bytes, ...] = (
    _AVATAR_BRAND.encode("ascii"),
    _OLD_ANIM.encode("ascii"),
    b"ava" + b"tar/",
    b"muse",
    b"private key",
    _DEV_PEM_NAME.encode("ascii"),
    _CODEC_BASE.encode("ascii"),
    _TOKEN_PFX.encode("ascii"),
    b"meta.ai",
    b"metaaivm",
)
_SUSPICIOUS_UTF16_NEEDLES: tuple[bytes, ...] = tuple(
    needle
    for token in (
        _AVATAR_BRAND,
        _OLD_ANIM,
        "ava" + "tar/",
        "muse",
        "private",
        _DEV_PEM_NAME[:8],
        _CODEC_BASE,
        _TOKEN_PFX,
        "meta.ai",
        "metaaivm",
    )
    for needle in (
        token.encode("utf-16-le"),
        token.encode("utf-16-be"),
    )
)


def _raw_contains_suspicious_needle(raw: bytes) -> bool:
    """使用纯 C 级子串搜索快筛超大文件，严格覆盖 ASCII、UTF-16 及任意空字节穿插形式。"""
    raw_lower = raw.lower()
    if any(needle in raw_lower for needle in _SUSPICIOUS_ASCII_NEEDLES):
        return True
    if b"\x00" in raw_lower:
        if any(needle in raw_lower for needle in _SUSPICIOUS_UTF16_NEEDLES):
            return True
        # 剥离全部空字节后再次做 C 级匹配，彻底杜绝奇偶错位或非均匀空字节穿插绕过快筛
        stripped = raw_lower.replace(b"\x00", b"")
        if any(needle in stripped for needle in _SUSPICIOUS_ASCII_NEEDLES):
            return True
    return False


def _decode_text_views(raw: bytes, rel_path: Path | None = None) -> list[str]:
    """提取用于合规扫描的文本视图列表；纯二进制图像或模型文件返回空列表。"""
    # 大体积文件（>256 KiB）先做一次 C 级原始字节必要特征快筛（含 ASCII + UTF-16LE/BE）：
    # 若全文件原始字节均不含任何规则必要关键词特征，则不可能命中文本级违规，直接跳过昂贵解码。
    if (
        len(raw) > _LARGE_FAST_SKIP_THRESHOLD_BYTES
        and not (rel_path is not None and _is_known_text_path(rel_path) and b"\x00" in raw)
        and not _raw_contains_suspicious_needle(raw)
    ):
        return []
    has_bom, utf16_candidates, slide_fragments = _detect_utf16_candidates_with_fragments(raw)
    if not has_bom and b"\x00" not in raw:
        encoding = "utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8"
        return [raw.decode(encoding, errors="replace")]

    views: list[str] = []
    seen_views: set[str] = set()

    def _add_view(text: str) -> None:
        if text and text not in seen_views:
            seen_views.add(text)
            views.append(text)

    # 1. 保留原端序 BOM 偶数切片、双偏移容错解码及反向端序候选视图
    for encoding, offset in utf16_candidates:
        even_end = offset + ((len(raw) - offset) // 2) * 2
        if even_end - offset < 2:
            continue
        decoded = raw[offset:even_end].decode(encoding, errors="replace").replace("\x00", "")
        _add_view(decoded)

    # 2. 合并局部滑窗连续 ASCII 片段视图
    if slide_fragments:
        _add_view("\n".join(slide_fragments))

    # 3. 处理带 BOM 剥离后的 tail 与含空字节文本视图（杜绝伪 BOM、混合 UTF-8 与对齐错位致盲）
    if has_bom:
        tail = raw[2:]
        if b"\x00" not in tail:
            _add_view(tail.decode("utf-8", errors="replace"))
        else:
            if _is_likely_text_with_nulls(tail, rel_path):
                _add_view(tail.decode("utf-8", errors="replace"))
                _add_view(tail.replace(b"\x00", b" ").decode("utf-8", errors="replace"))
                _add_view(tail.replace(b"\x00", b"").decode("utf-8", errors="replace"))
            # 对未知扩展名混入 UTF-8 或错位交错 ASCII 的尾部，提取连续可读片段兜底
            mixed_chunks: list[str] = []
            seen_chunks: set[str] = set()
            for match in _MIXED_ASCII_CHUNK_RE.finditer(tail):
                chunk = match.group(0).replace(b"\x00", b"").decode("utf-8", errors="replace")
                if chunk and chunk not in seen_chunks:
                    seen_chunks.add(chunk)
                    mixed_chunks.append(chunk)
            if mixed_chunks:
                _add_view("\n".join(mixed_chunks))
    elif _is_likely_text_with_nulls(raw, rel_path):
        _add_view(raw.replace(b"\x00", b" ").decode("utf-8", errors="replace"))
        _add_view(raw.replace(b"\x00", b"").decode("utf-8", errors="replace"))

    return views


def _decode_text_if_possible(raw: bytes, rel_path: Path | None = None) -> str | None:
    """向后兼容的单视图文本解码辅助函数。"""
    views = _decode_text_views(raw, rel_path)
    return views[0] if views else None


def _scan_text_violations(
    text: str,
    rel_path: Path,
    is_md: bool,
    in_meta_muse: bool,
    *,
    in_muse_gadget: bool = False,
) -> list[ComplianceViolation]:
    """执行基于文本内容的 R1-R5 合规检查。"""
    violations: list[ComplianceViolation] = []
    rel_str = rel_path.as_posix()
    lowered = text.lower()

    # R1 文本引用检查
    if not is_md:
        for pattern in (
            _AVATAR_BRAND,
            _OLD_ANIM,
            _AVATAR_DIR_REF,
            _AVATAR_REL_REF,
            _AVATAR_PIXEL_REF,
        ):
            if pattern in lowered:
                violations.append(
                    ComplianceViolation(
                        rule_id=_RULE_R1,
                        path=rel_str,
                        detail=f"工程或资产文件包含禁止的默认形象引用 ({pattern})",
                    )
                )
                break
    else:
        for pattern in (_AVATAR_REL_REF, _AVATAR_DIR_REF, _GEN_OLD_ANIM):
            if pattern in lowered:
                violations.append(
                    ComplianceViolation(
                        rule_id=_RULE_R1,
                        path=rel_str,
                        detail=f"文档中包含禁止的默认形象构建或引入路径 ({pattern})",
                    )
                )
                break

    # R2 文本与配置检查（先以必要子串 O(n) 快筛，与正则语义 100% 严格等价）
    if "muse_wakeword" in lowered and (
        _WW_ENABLE_RE.search(text) or (not is_md and _WW_DEFINE_NOVAL_RE.search(text))
    ):
        violations.append(
            ComplianceViolation(
                rule_id=_RULE_R2,
                path=rel_str,
                detail=(
                    "文档中包含了启用上游品牌唤醒词的配置命令"
                    if is_md
                    else "检测到启用上游品牌唤醒词的配置或环境变量"
                ),
            )
        )
    if not is_md and (
        _WW_PTE in lowered
        or _WW_JSON in lowered
        or (_WW_PHRASE in lowered and _WW_PHRASE_RE.search(text))
    ):
        violations.append(
            ComplianceViolation(
                rule_id=_RULE_R2,
                path=rel_str,
                detail="工程源码或配置引用了上游品牌唤醒词模型或短语",
            )
        )

    # R3 多段 PEM 私钥原文与配置绑定检查
    pem_matches = list(_PEM_PRIVATE_KEY_RE.finditer(text)) if "private key" in lowered else []
    if pem_matches:
        if is_md:
            violations.append(
                ComplianceViolation(
                    rule_id=_RULE_R3,
                    path=rel_str,
                    detail="Markdown 文档中禁止出现任何 PEM 私钥块原文",
                )
            )
        for match in pem_matches:
            block_bytes = match.group(0).encode("utf-8")
            block_file_hash, block_pub_hash = inspect_signing_key_bytes(block_bytes)
            if block_file_hash in FORBIDDEN_KEY_FILE_SHA256S:
                violations.append(
                    ComplianceViolation(
                        rule_id=_RULE_R3,
                        path=rel_str,
                        detail=(
                            f"私钥块 SHA-256 命中上游公开开发私钥 ({block_file_hash[:12]}...)"
                        ),
                    )
                )
                break
            if block_pub_hash is not None and block_pub_hash in FORBIDDEN_KEY_PUB_SHA256S:
                violations.append(
                    ComplianceViolation(
                        rule_id=_RULE_R3,
                        path=rel_str,
                        detail=(
                            "私钥块对应的公钥 DER SHA-256 命中上游公开开发密钥 "
                            f"({block_pub_hash[:12]}...)"
                        ),
                    )
                )
                break

    if _DEV_PEM_NAME in lowered and _SIGNING_KEY_CONFIG_RE.search(text):
        violations.append(
            ComplianceViolation(
                rule_id=_RULE_R3,
                path=rel_str,
                detail="配置或文档将签名密钥指向了禁止的公开开发测试私钥",
            )
        )

    # R4 文本标识符或文档构建指令检查
    if not is_md:
        if _CODEC_BASE in lowered and _contains_forbidden_codec_identifier(
            text, allow_hex_escape=_supports_hex_byte_escape(rel_path)
        ):
            violations.append(
                ComplianceViolation(
                    rule_id=_RULE_R4,
                    path=rel_str,
                    detail="工程代码、脚本或配置中包含禁止的 GPL 视频编码标识符",
                )
            )
    else:
        if _CODEC_BASE in lowered and _CODEC_MD_BUILD_RE.search(text):
            violations.append(
                ComplianceViolation(
                    rule_id=_RULE_R4,
                    path=rel_str,
                    detail="文档中包含禁止的 GPL 视频编码编译、链接或构建指示",
                )
            )

    # R5 专有令牌与域名解绑检查
    if _TOKEN_PFX in text and _REAL_TOKEN_RE.search(text):
        violations.append(
            ComplianceViolation(
                rule_id=_RULE_R5,
                path=rel_str,
                detail="检测到疑似真实个人服务令牌硬编码实例（全仓零容忍）",
            )
        )
    else:
        if not is_md:
            # 非隔离工程拦截前缀；含隔离目录在内的全部非 Markdown 源码均禁硬编码专有域名
            if not in_meta_muse and _TOKEN_PFX in text and _TOKEN_PFX_RE.search(text):
                violations.append(
                    ComplianceViolation(
                        rule_id=_RULE_R5,
                        path=rel_str,
                        detail="通用主干或非隔离插件中禁止出现专有令牌前缀",
                    )
                )
            else:
                domains_to_block = (
                    d
                    for d in _PROPRIETARY_DOMAINS
                    if not (in_muse_gadget and d in _MUSE_GADGET_ALLOWED_DEFAULT_DOMAINS)
                )
                for domain in domains_to_block:
                    if domain in lowered:
                        violations.append(
                            ComplianceViolation(
                                rule_id=_RULE_R5,
                                path=rel_str,
                                detail=f"工程源码中禁止硬编码专有控制面域名 ({domain})",
                            )
                        )
                        break
        elif not _is_governance_doc(rel_path):
            # 非治理、非隔离的普通 Markdown 文档同样拦截短前缀与专有域名
            if _TOKEN_PFX_RE.search(text):
                violations.append(
                    ComplianceViolation(
                        rule_id=_RULE_R5,
                        path=rel_str,
                        detail="普通文档中禁止出现专有令牌前缀",
                    )
                )
            else:
                domains_to_block = (
                    d
                    for d in _PROPRIETARY_DOMAINS
                    if not (in_muse_gadget and d in _MUSE_GADGET_ALLOWED_DEFAULT_DOMAINS)
                )
                for domain in domains_to_block:
                    if domain in lowered:
                        violations.append(
                            ComplianceViolation(
                                rule_id=_RULE_R5,
                                path=rel_str,
                                detail=f"普通文档中禁止硬编码专有控制面域名 ({domain})",
                            )
                        )
                        break

    return violations


def _check_single_file(file_path: Path, rel_path: Path) -> list[ComplianceViolation]:
    violations: list[ComplianceViolation] = []
    rel_str = rel_path.as_posix()
    name_lower = rel_path.name.lower()
    is_md = rel_path.suffix.lower() == ".md"
    in_meta_muse = _is_meta_muse_path(rel_path)
    in_muse_gadget = _is_muse_gadget_adapter_path(rel_path)

    raw = file_path.read_bytes()
    file_hash = _sha256_bytes(raw)
    text_views = _decode_text_views(raw, rel_path)

    # ---- 二进制与文件名级检查（R1 / R2 / R3 / R4） ----
    if not is_md:
        if name_lower.startswith(_AVATAR_BRAND) or name_lower in _FORBIDDEN_AVATAR_FILENAMES:
            violations.append(
                ComplianceViolation(
                    rule_id=_RULE_R1,
                    path=rel_str,
                    detail=f"命中禁止的默认形象资产文件名: {rel_path.name}",
                )
            )
        elif file_hash in FORBIDDEN_AVATAR_SHA256S:
            violations.append(
                ComplianceViolation(
                    rule_id=_RULE_R1,
                    path=rel_str,
                    detail=f"文件内容 SHA-256 命中禁止的默认形象资产指纹 ({file_hash[:12]}...)",
                )
            )

        if name_lower in _FORBIDDEN_WW_FILENAMES:
            violations.append(
                ComplianceViolation(
                    rule_id=_RULE_R2,
                    path=rel_str,
                    detail=f"命中禁止的品牌唤醒词模型文件: {rel_path.name}",
                )
            )
        elif file_hash in FORBIDDEN_WAKEWORD_SHA256S:
            violations.append(
                ComplianceViolation(
                    rule_id=_RULE_R2,
                    path=rel_str,
                    detail=f"文件内容 SHA-256 命中禁止的品牌唤醒词模型指纹 ({file_hash[:12]}...)",
                )
            )

        if _CODEC_BASE in name_lower:
            violations.append(
                ComplianceViolation(
                    rule_id=_RULE_R4,
                    path=rel_str,
                    detail=f"文件名包含禁止的 GPL 视频编码标识 ({_CODEC_BASE}): {rel_path.name}",
                )
            )

    if name_lower == _DEV_PEM_NAME:
        violations.append(
            ComplianceViolation(
                rule_id=_RULE_R3,
                path=rel_str,
                detail=f"命中禁止的公开开发测试私钥文件名: {rel_path.name}",
            )
        )

    if file_hash in FORBIDDEN_KEY_FILE_SHA256S:
        violations.append(
            ComplianceViolation(
                rule_id=_RULE_R3,
                path=rel_str,
                detail=f"文件 SHA-256 命中上游公开开发私钥 ({file_hash[:12]}...)",
            )
        )

    # ---- 文本级综合扫描（含多视图去重，防空字节与 UTF-16 致盲） ----
    seen_rules: set[tuple[str, str]] = {(v.rule_id, v.detail) for v in violations}
    for view in text_views:
        for item in _scan_text_violations(
            view, rel_path, is_md, in_meta_muse, in_muse_gadget=in_muse_gadget
        ):
            key = (item.rule_id, item.detail)
            if key not in seen_rules:
                seen_rules.add(key)
                violations.append(item)

    # ---- 全扩展名 DER 私钥 ASN.1 结构兜底嗅探 ----
    is_ext_candidate = rel_path.suffix.lower() in _KEY_CANDIDATE_EXTS
    is_asn1_der_candidate = len(raw) >= 2 and raw[0] == 0x30
    already_hit_r3 = any(v.rule_id == _RULE_R3 for v in violations)
    if (is_ext_candidate or is_asn1_der_candidate) and not already_hit_r3:
        sniff_bytes = raw if is_ext_candidate else raw[:_DER_SNIFF_MAX_BYTES]
        pub_hash = _extract_public_spki_sha256(
            sniff_bytes, allow_openssl_fallback=is_ext_candidate or not text_views
        )
        if pub_hash is not None and pub_hash in FORBIDDEN_KEY_PUB_SHA256S:
            violations.append(
                ComplianceViolation(
                    rule_id=_RULE_R3,
                    path=rel_str,
                    detail=f"私钥对应的公钥 DER SHA-256 命中上游公开开发密钥 ({pub_hash[:12]}...)",
                )
            )

    return violations


def _check_esp32_wrapper_avatar_config(root: Path) -> list[ComplianceViolation]:
    """同时审计历史 firmware/esp32-wrapper/ 与纯自主原生 firmware/botbod-esp32/ 形象与配置防线。"""
    violations: list[ComplianceViolation] = []
    firmware_dir = root / "firmware"
    if firmware_dir.is_symlink():
        return [
            ComplianceViolation(
                rule_id=_RULE_R1,
                path="firmware",
                detail="禁止将 firmware 目录设为符号链接以防合规检查穿透绕过",
            )
        ]

    # 1. 审计当前纯自主原生工程 firmware/botbod-esp32/
    native_dir = firmware_dir / "botbod-esp32"
    if native_dir.is_symlink():
        violations.append(
            ComplianceViolation(
                rule_id=_RULE_R1,
                path="firmware/botbod-esp32",
                detail="禁止将 firmware/botbod-esp32 设为符号链接以防合规检查穿透绕过",
            )
        )
    elif native_dir.is_dir():
        native_sdk = native_dir / "sdkconfig.defaults"
        native_sdk_rel = "firmware/botbod-esp32/sdkconfig.defaults"
        if native_sdk.is_symlink():
            violations.append(
                ComplianceViolation(
                    rule_id=_RULE_R1,
                    path=native_sdk_rel,
                    detail="禁止将原生固件 sdkconfig.defaults 设为符号链接以防配置穿透绕过",
                )
            )
        elif not native_sdk.is_file():
            violations.append(
                ComplianceViolation(
                    rule_id=_RULE_R1,
                    path=native_sdk_rel,
                    detail="存在原生固件工程 firmware/botbod-esp32 时必须提供 sdkconfig.defaults",
                )
            )
        else:
            native_content = _decode_text_if_possible(
                native_sdk.read_bytes(), Path(native_sdk_rel)
            )
            if native_content is None:
                violations.append(
                    ComplianceViolation(
                        rule_id=_RULE_R1,
                        path=native_sdk_rel,
                        detail="原生固件 sdkconfig.defaults 无法解析为有效文本配置",
                    )
                )
            else:
                legacy_cfg_pfx = "CONFIG_" + "MUSE_"
                for raw_line in native_content.splitlines():
                    stripped = raw_line.strip()
                    if stripped.startswith(legacy_cfg_pfx):
                        violations.append(
                            ComplianceViolation(
                                rule_id=_RULE_R5,
                                path=native_sdk_rel,
                                detail="原生固件 sdkconfig.defaults 严禁残留历史外部私有配置宏",
                            )
                        )
                        break

        bbhd_cmake = native_dir / "components" / "botbod_bbhd" / "CMakeLists.txt"
        bbhd_rel = "firmware/botbod-esp32/components/botbod_bbhd/CMakeLists.txt"
        if bbhd_cmake.is_symlink():
            violations.append(
                ComplianceViolation(
                    rule_id=_RULE_R1,
                    path=bbhd_rel,
                    detail="禁止将 botbod_bbhd/CMakeLists.txt 设为符号链接",
                )
            )
        elif bbhd_cmake.is_file():
            cmake_text = _decode_text_if_possible(bbhd_cmake.read_bytes(), Path(bbhd_rel)) or ""
            if "botbod_idle.bbpix" not in cmake_text and ".bbhd" not in cmake_text:
                violations.append(
                    ComplianceViolation(
                        rule_id=_RULE_R1,
                        path=bbhd_rel,
                        detail="原生固件 botbod_bbhd 组件必须内嵌自主 BBPIX01 或 BBHD01 形象资产",
                    )
                )

    # 2. 兼容审计历史外部包装目录 firmware/esp32-wrapper/（若存在）
    wrapper_dir = firmware_dir / "esp32-wrapper"
    if wrapper_dir.is_symlink():
        violations.append(
            ComplianceViolation(
                rule_id=_RULE_R1,
                path="firmware/esp32-wrapper",
                detail="禁止将 firmware/esp32-wrapper 设为符号链接以防合规检查穿透绕过",
            )
        )
        return violations

    if not wrapper_dir.is_dir():
        return violations

    sdkconfig_defaults = wrapper_dir / "sdkconfig.defaults"
    rel_str = "firmware/esp32-wrapper/sdkconfig.defaults"
    if sdkconfig_defaults.is_symlink():
        violations.append(
            ComplianceViolation(
                rule_id=_RULE_R1,
                path=rel_str,
                detail="禁止将 sdkconfig.defaults 设为符号链接以防外部配置穿透绕过",
            )
        )
        return violations

    if not sdkconfig_defaults.is_file():
        violations.append(
            ComplianceViolation(
                rule_id=_RULE_R1,
                path=rel_str,
                detail=(
                    "存在 ESP32 外部包装工程时必须提供 sdkconfig.defaults "
                    "并显式开启开源像素形象"
                ),
            )
        )
        return violations

    content = _decode_text_if_possible(sdkconfig_defaults.read_bytes(), Path(rel_str))
    if content is None:
        violations.append(
            ComplianceViolation(
                rule_id=_RULE_R1,
                path=rel_str,
                detail="ESP32 外部包装工程 sdkconfig.defaults 无法解析为有效文本配置",
            )
        )
        return violations

    # 按 Kconfig 顺序覆盖规则提取最后一条有效配置终值（支持行尾 # 注释）
    final_value: str | None = None
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if re.match(r"^#\s*CONFIG_MUSE_PIXEL_AVATAR\s+is\s+not\s+set(?:\s*#.*)?$", stripped):
            final_value = "n"
            continue
        match = re.match(
            r"^CONFIG_MUSE_PIXEL_AVATAR\s*=\s*([^\s#]+)(?:\s*#.*)?$",
            stripped,
        )
        if match:
            final_value = match.group(1).strip("\"'")

    if final_value != "y":
        violations.append(
            ComplianceViolation(
                rule_id=_RULE_R1,
                path=rel_str,
                detail=(
                    "ESP32 外部包装工程 sdkconfig.defaults 最终未启用 "
                    "CONFIG_MUSE_PIXEL_AVATAR=y"
                ),
            )
        )
    return violations


def _check_muse_gadget_plugin_boundaries(root: Path) -> list[ComplianceViolation]:
    """若仓库存在 adapters/muse-gadget/，按 ADR-0006 故障闭锁校验清单结构边界。"""
    violations: list[ComplianceViolation] = []
    plugin_dir = root / "adapters" / "muse-gadget"
    rel_dir = "adapters/muse-gadget"
    rel_manifest = "adapters/muse-gadget/manifest.json"

    if not os.path.lexists(plugin_dir):
        return violations

    if plugin_dir.is_symlink() or not plugin_dir.is_dir():
        violations.append(
            ComplianceViolation(
                rule_id=_RULE_R5,
                path=rel_dir,
                detail="adapters/muse-gadget 必须为受管物理目录，禁止为符号链接或非常规目录",
            )
        )
        return violations

    manifest_path = plugin_dir / "manifest.json"
    if not os.path.lexists(manifest_path):
        violations.append(
            ComplianceViolation(
                rule_id=_RULE_R5,
                path=rel_manifest,
                detail="adapters/muse-gadget 必须提供合法 manifest.json 以满足 ADR-0006 边界门禁",
            )
        )
        return violations

    if manifest_path.is_symlink() or not manifest_path.is_file():
        violations.append(
            ComplianceViolation(
                rule_id=_RULE_R5,
                path=rel_manifest,
                detail="adapters/muse-gadget/manifest.json 禁止为符号链接或非常规文件",
            )
        )
        return violations

    try:
        raw_text = manifest_path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except Exception as exc:  # noqa: BLE001
        violations.append(
            ComplianceViolation(
                rule_id=_RULE_R5,
                path=rel_manifest,
                detail=(
                    f"adapters/muse-gadget/manifest.json 读取或 JSON 解析失败（故障闭锁）: {exc}"
                ),
            )
        )
        return violations

    if not isinstance(data, dict):
        violations.append(
            ComplianceViolation(
                rule_id=_RULE_R5,
                path=rel_manifest,
                detail="adapters/muse-gadget/manifest.json 顶层必须为 JSON 对象",
            )
        )
        return violations

    if data.get("id") != "muse-gadget":
        violations.append(
            ComplianceViolation(
                rule_id=_RULE_R5,
                path=rel_manifest,
                detail='adapters/muse-gadget/manifest.json 的 id 必须严格等于 "muse-gadget"',
            )
        )

    if data.get("maturity") != "companion-sdk":
        violations.append(
            ComplianceViolation(
                rule_id=_RULE_R5,
                path=rel_manifest,
                detail=(
                    "adapters/muse-gadget/manifest.json 的 maturity 必须严格锁定为 "
                    '"companion-sdk" 以保持默认不自启隔离策略'
                ),
            )
        )

    config_schema = data.get("config_schema")
    properties = config_schema.get("properties") if isinstance(config_schema, dict) else None
    if not isinstance(properties, dict):
        violations.append(
            ComplianceViolation(
                rule_id=_RULE_R5,
                path=rel_manifest,
                detail=(
                    "adapters/muse-gadget/manifest.json 缺少有效的 config_schema.properties 对象"
                ),
            )
        )
        return violations

    for endpoint_key in ("api_url_v2", "noise_host"):
        field_spec = properties.get(endpoint_key)
        raw_enum = field_spec.get("enum") if isinstance(field_spec, dict) else None
        is_locked_enum = isinstance(raw_enum, list) and len(raw_enum) <= 1
        if (
            not isinstance(field_spec, dict)
            or field_spec.get("type") != "string"
            or field_spec.get("readOnly") is True
            or "const" in field_spec
            or is_locked_enum
        ):
            violations.append(
                ComplianceViolation(
                    rule_id=_RULE_R5,
                    path=rel_manifest,
                    detail=(
                        f"adapters/muse-gadget/manifest.json 必须声明可覆写字符串端点字段 "
                        f"{endpoint_key}（禁止 const/readOnly/单值枚举锁死）"
                    ),
                )
            )

    for required_secret in ("access_token", "refresh_token"):
        field_spec = properties.get(required_secret)
        if not isinstance(field_spec, dict) or field_spec.get("writeOnly") is not True:
            violations.append(
                ComplianceViolation(
                    rule_id=_RULE_R5,
                    path=rel_manifest,
                    detail=(
                        f"adapters/muse-gadget/manifest.json 的令牌字段 {required_secret} "
                        "必须声明 writeOnly: true"
                    ),
                )
            )

    for optional_secret in ("credentials_json", "sdk_token"):
        if optional_secret in properties:
            field_spec = properties.get(optional_secret)
            if not isinstance(field_spec, dict) or field_spec.get("writeOnly") is not True:
                violations.append(
                    ComplianceViolation(
                        rule_id=_RULE_R5,
                        path=rel_manifest,
                        detail=(
                            "adapters/muse-gadget/manifest.json 已声明的凭据字段 "
                            f"{optional_secret} 必须声明 writeOnly: true"
                        ),
                    )
                )

    return violations


def run_compliance_scan(root: Path) -> ComplianceReport:
    """对指定根目录执行五项合规剥离扫描。"""
    resolved_root = root.resolve()
    if not resolved_root.exists() or not resolved_root.is_dir():
        raise FileNotFoundError(f"扫描根目录不存在或不是目录: {root}")

    violations: list[ComplianceViolation] = []
    scanned_files = 0
    excluded_sorted = sorted(EXCLUDED_DIR_NAMES)

    for dirpath, dirnames, filenames in os.walk(resolved_root, topdown=True, followlinks=False):
        current_dir = Path(dirpath)
        # 在遍历目录层精确剪枝，拦截非排除目录内的目录符号链接且绝不跟随防死循环
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in EXCLUDED_DIR_NAMES:
                continue
            if current_dir == resolved_root and d in ROOT_EXCLUDED_DIR_NAMES:
                continue
            # 排除固件工程下的构建产物目录（如 build_sf32lb52-* / build_test_*），绝不放过源码目录
            rel_cur = current_dir.relative_to(resolved_root)
            if rel_cur.parts and rel_cur.parts[0] == "firmware" and d.startswith("build_"):
                continue
            dir_path = current_dir / d
            if dir_path.is_symlink():
                rel_dir = dir_path.relative_to(resolved_root)
                violations.append(
                    ComplianceViolation(
                        rule_id=_RULE_SYMLINK,
                        path=rel_dir.as_posix(),
                        detail="受管工程目录内禁止放置目录符号链接以防偷渡外部内容",
                    )
                )
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            file_path = current_dir / fname
            rel_path = file_path.relative_to(resolved_root)
            if set(rel_path.parts[:-1]) & EXCLUDED_DIR_NAMES:
                continue
            if file_path.is_symlink():
                violations.append(
                    ComplianceViolation(
                        rule_id=_RULE_SYMLINK,
                        path=rel_path.as_posix(),
                        detail="受管工程目录内禁止放置文件或悬空符号链接以防偷渡外部内容",
                    )
                )
                continue
            scanned_files += 1
            violations.extend(_check_single_file(file_path, rel_path))

    violations.extend(_check_esp32_wrapper_avatar_config(resolved_root))
    violations.extend(_check_muse_gadget_plugin_boundaries(resolved_root))

    return ComplianceReport(
        root=str(resolved_root),
        scanned_files=scanned_files,
        excluded_dirs=excluded_sorted,
        passed=len(violations) == 0,
        violations=violations,
    )


def _format_text(report: ComplianceReport, verbose: bool) -> str:
    lines: list[str] = []
    if verbose:
        lines.append(f"扫描根目录: {report.root}")
        lines.append(f"排除目录段: {', '.join(report.excluded_dirs)}")
        lines.append(f"已扫描文件数: {report.scanned_files}")

    if report.passed:
        lines.append(
            f"[通过] 五项合规剥离检查全部通过（共扫描 {report.scanned_files} 个文件，0 项违规）。"
        )
    else:
        lines.append(f"[失败] 发现 {len(report.violations)} 项合规违规：")
        for item in report.violations:
            lines.append(f"  - [{item.rule_id}] {item.path}: {item.detail}")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="BotBod 五项合规剥离与许可证自动扫描门控工具",
    )
    parser.add_argument(
        "--root",
        default=".",
        help="待扫描仓库或目录根路径（默认为当前目录）",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="输出格式：text（默认）或 json",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="输出详细扫描统计与排除目录信息",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code != 0 else 0

    try:
        report = run_compliance_scan(Path(args.root))
    except Exception as exc:
        if args.format == "json":
            print(json.dumps({"error": str(exc), "passed": False}, ensure_ascii=False))
        else:
            print(f"[错误] 合规检查执行异常（故障闭锁拒绝）: {exc}", file=sys.stderr)
        return 2

    if args.format == "json":
        payload = {
            "root": report.root,
            "scanned_files": report.scanned_files,
            "excluded_dirs": report.excluded_dirs,
            "passed": report.passed,
            "violations": [asdict(v) for v in report.violations],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(_format_text(report, verbose=args.verbose))

    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
