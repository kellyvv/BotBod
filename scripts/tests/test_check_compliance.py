"""五项合规剥离门控脚本的正反例单元测试套件。"""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from PIL import Image

from scripts import check_compliance

_RULE_R1 = "R1-AVATAR"
_RULE_R2 = "R2-WAKEWORD"
_RULE_R3 = "R3-SIGNKEY"
_RULE_R4 = "R4-" + "X" + "264"
_RULE_R5 = "R5-MUSEBIND"
_RULE_SYMLINK = "SYMLINK-GUARD"


def _write_text(base: Path, rel: str, content: str) -> Path:
    target = base / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _make_fake_proprietary_token() -> str:
    prefix = "mg" + "st_"
    return prefix + ("A" * 42) + "E"


def test_clean_repo_passes(tmp_path: Path) -> None:
    """合法工程目录、合规说明文档及独立生成签名密钥应当全绿通过。"""
    _write_text(tmp_path, "hub/app.py", "print('botbod hub')\n")
    _write_text(tmp_path, "spec/v1/schema.json", '{"title": "BotBod Spec"}\n')
    _write_text(
        tmp_path,
        "docs/adr/ADR-0001.md",
        "# ADR-0001\n\n剥离上游非开源默认动画形象、品牌唤醒词、测试私钥与 GPL 视频编码。\n",
    )
    _write_text(
        tmp_path,
        "firmware/esp32-wrapper/sdkconfig.defaults",
        (
            "CONFIG_HOMEHUB_CUSTOM_SERVER_HOSTS=y\n"
            "CONFIG_MUSE_PIXEL_AVATAR=y\n"
            "CONFIG_MUSE_WAKEWORD_ENABLE=n\n"
        ),
    )

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    custom_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    key_path = tmp_path / "certs" / "botbod_release_signing.pem"
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.write_bytes(custom_pem)

    exit_code = check_compliance.main(["--root", str(tmp_path), "--verbose"])
    assert exit_code == 0


def test_excluded_dirs_ignored_safely(tmp_path: Path) -> None:
    """精确路径段排除构建缓存目录，且全面自主化后不再排除 upstream 目录。"""
    evil_avatar = "jolly" + "bot.gif"
    avatar_dir = "esp32/ava" + "tar"
    _write_text(
        tmp_path,
        f"build/cache/{evil_avatar}",
        "build cache content",
    )
    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    _write_text(
        tmp_path,
        f"upstream/muse-gadget-sdk/{avatar_dir}/{evil_avatar}",
        "forbidden legacy upstream content",
    )
    _write_text(
        tmp_path,
        "hub/my_upstream_guard.py",
        "AVATAR = '" + ("jolly" + "bot") + "'\n",
    )
    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r1_paths = {v.path for v in report.violations if v.rule_id == _RULE_R1}
    assert f"upstream/muse-gadget-sdk/{avatar_dir}/{evil_avatar}" in r1_paths
    assert "hub/my_upstream_guard.py" in r1_paths


def test_real_script_and_docs_scanned_without_exemption(tmp_path: Path) -> None:
    """脚本自身与 docs/ 均参与扫描；合法文档通过，文档内写硬红线则拦截。"""
    repo_root = Path(__file__).resolve().parents[2]
    self_script = repo_root / "scripts" / "check_compliance.py"
    _write_text(
        tmp_path,
        "scripts/check_compliance.py",
        self_script.read_text(encoding="utf-8"),
    )
    _write_text(
        tmp_path,
        "docs/security.md",
        "# 安全模型\n\n默认保持 CONFIG_MUSE_WAKEWORD_ENABLE=n。\n",
    )
    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    ww_en = "CONFIG_MUSE_" + "WAKEWORD_ENABLE"
    _write_text(
        tmp_path,
        "docs/evil.md",
        f"# 误泄漏\n\ntoken={_make_fake_proprietary_token()}\n{ww_en}=y\n",
    )
    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    evil_rules = {v.rule_id for v in report.violations if v.path == "docs/evil.md"}
    assert _RULE_R5 in evil_rules
    assert _RULE_R2 in evil_rules


def test_rejects_forbidden_avatar_filenames(tmp_path: Path) -> None:
    """R1 反例：违禁动画文件名被准确拦截。"""
    _write_text(tmp_path, "firmware/assets/" + ("jolly" + "bot.gif"), "gif")
    _write_text(tmp_path, "firmware/esp32-wrapper/" + ("happy_" + "anim.c"), "c")

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r1_paths = {v.path for v in report.violations if v.rule_id == _RULE_R1}
    assert "firmware/assets/" + ("jolly" + "bot.gif") in r1_paths
    assert "firmware/esp32-wrapper/" + ("happy_" + "anim.c") in r1_paths


def test_rejects_renamed_avatar_by_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1 反例：违禁形象资产即使改名为 custom.bin，仍通过 SHA-256 拦截。"""
    fake_asset = b"SYNTHETIC_AVATAR_BYTES_FOR_HASH_TEST"
    fake_hash = hashlib.sha256(fake_asset).hexdigest()
    monkeypatch.setattr(
        check_compliance,
        "FORBIDDEN_AVATAR_SHA256S",
        check_compliance.FORBIDDEN_AVATAR_SHA256S | {fake_hash},
    )

    target = tmp_path / "firmware" / "assets" / "custom.bin"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(fake_asset)

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    assert any(
        v.rule_id == _RULE_R1 and v.path == "firmware/assets/custom.bin"
        for v in report.violations
    )


def test_rejects_esp32_avatar_ref_and_missing_pixel_avatar(tmp_path: Path) -> None:
    """R1 反例：源码引用旧动画路径及 ESP32 包装工程未启用像素形象均被拦截。"""
    _write_text(
        tmp_path,
        "firmware/esp32-wrapper/CMakeLists.txt",
        "set(SRCS ../" + "ava" + "tar/" + ("happy_" + "anim.c") + ")\n",
    )
    _write_text(
        tmp_path,
        "firmware/esp32-wrapper/sdkconfig.defaults",
        "CONFIG_HOMEHUB_CUSTOM_SERVER_HOSTS=y\n",
    )

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r1_paths = {v.path for v in report.violations if v.rule_id == _RULE_R1}
    assert "firmware/esp32-wrapper/CMakeLists.txt" in r1_paths
    assert "firmware/esp32-wrapper/sdkconfig.defaults" in r1_paths


def test_rejects_forbidden_wakeword_model_files(tmp_path: Path) -> None:
    """R2 反例：禁止的品牌唤醒词模型文件必须拦截。"""
    stem = "hey_" + "muse"
    _write_text(tmp_path, f"firmware/assets/{stem}.pte", "pte")
    _write_text(tmp_path, f"firmware/assets/{stem}.json", "{}")

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r2_paths = {v.path for v in report.violations if v.rule_id == _RULE_R2}
    assert f"firmware/assets/{stem}.pte" in r2_paths
    assert f"firmware/assets/{stem}.json" in r2_paths


def test_rejects_wakeword_enabled_in_sdkconfig_and_env(tmp_path: Path) -> None:
    """R2 正反例：启用唤醒词配置被拦截，显式关闭或未设置注释则合法放行。"""
    ww_en = "CONFIG_MUSE_" + "WAKEWORD_ENABLE"
    ww_env = "MUSE_" + "WAKEWORD"
    _write_text(
        tmp_path,
        "clean/sdkconfig.defaults",
        f"{ww_en}=n\n# {ww_en} is not set\n",
    )
    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    _write_text(tmp_path, "bad1/sdkconfig.defaults", f"{ww_en}=y\n")
    _write_text(tmp_path, "bad2/sdkconfig.defaults", f"{ww_en}=1\n")
    _write_text(tmp_path, "bad3/env.sh", f"export {ww_env}=1\n")

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r2_paths = {v.path for v in report.violations if v.rule_id == _RULE_R2}
    assert r2_paths == {
        "bad1/sdkconfig.defaults",
        "bad2/sdkconfig.defaults",
        "bad3/env.sh",
    }


def test_rejects_dev_signing_key_filename_and_config(tmp_path: Path) -> None:
    """R3 反例：开发测试私钥文件名及 sdkconfig 绑定配置必须拦截。"""
    pem_name = "dev_signing_" + "key.pem"
    _write_text(tmp_path, f"firmware/esp32-wrapper/{pem_name}", "not-a-real-pem")
    _write_text(
        tmp_path,
        "firmware/esp32-wrapper/sdkconfig.defaults",
        (
            "CONFIG_MUSE_PIXEL_AVATAR=y\n"
            f'CONFIG_SECURE_BOOT_SIGNING_KEY="{pem_name}"\n'
        ),
    )

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r3_paths = {v.path for v in report.violations if v.rule_id == _RULE_R3}
    assert f"firmware/esp32-wrapper/{pem_name}" in r3_paths
    assert "firmware/esp32-wrapper/sdkconfig.defaults" in r3_paths


def test_rejects_renamed_or_reencoded_signing_key_by_pub_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3 反例：即使开发测试私钥被重命名且重编码为 PKCS#1，公钥 DER 指纹仍能精准穿透识别。"""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    spki_der = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    pub_sha256 = hashlib.sha256(spki_der).hexdigest()
    monkeypatch.setattr(
        check_compliance,
        "FORBIDDEN_KEY_PUB_SHA256S",
        check_compliance.FORBIDDEN_KEY_PUB_SHA256S | {pub_sha256},
    )

    pkcs1_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    )
    renamed_key = tmp_path / "certs" / "release_key.pem"
    renamed_key.parent.mkdir(parents=True, exist_ok=True)
    renamed_key.write_bytes(pkcs1_pem)

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    assert any(
        v.rule_id == _RULE_R3 and v.path == "certs/release_key.pem"
        for v in report.violations
    )

    # 若仓库只读上游子模块中存在原始开发密钥，额外核验提取函数与真实上游双指纹匹配
    upstream_key = (
        Path(__file__).resolve().parents[2]
        / "upstream"
        / "muse-gadget-sdk"
        / "esp32"
        / ("dev_signing_" + "key.pem")
    )
    if upstream_key.is_file():
        file_hash, real_pub_hash = check_compliance.inspect_signing_key_bytes(
            upstream_key.read_bytes()
        )
        assert file_hash in check_compliance.FORBIDDEN_KEY_FILE_SHA256S
        assert real_pub_hash in check_compliance.FORBIDDEN_KEY_PUB_SHA256S


def test_rejects_gpl_video_codec_files_and_build_flags(tmp_path: Path) -> None:
    """R4 反例：违禁 GPL 视频编码文件与构建链接标记均被拦截。"""
    x_tag = "x" + "264"
    _write_text(tmp_path, f"companion/jni/mg{x_tag}.c", "/* c */")
    _write_text(tmp_path, f"companion/build_{x_tag}.sh", "#!/bin/sh\n")
    _write_text(tmp_path, "hub/CMakeLists.txt", f"target_link_libraries(app -l{x_tag})\n")
    _write_text(tmp_path, "companion/Config.xcconfig", f"OTHER_LDFLAGS = -lmg{x_tag}\n")
    _write_text(tmp_path, "hub/pyproject.toml", f'dependencies = ["py{x_tag}"]\n')
    _write_text(tmp_path, "hub/video.c", f"#include <{x_tag}.h>\n")

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r4_paths = {v.path for v in report.violations if v.rule_id == _RULE_R4}
    assert {
        f"companion/jni/mg{x_tag}.c",
        f"companion/build_{x_tag}.sh",
        "hub/CMakeLists.txt",
        "companion/Config.xcconfig",
        "hub/pyproject.toml",
        "hub/video.c",
    }.issubset(r4_paths)


def test_allows_vp8_and_tinyh264(tmp_path: Path) -> None:
    """R4 正例：合法的 libvpx_vp8 与 tinyh264 引用应当正常放行。"""
    _write_text(
        tmp_path,
        "hub/media/codec.py",
        "SUPPORTED_VIDEO_CODECS = ('libvpx_vp8', 'tinyh264')\n",
    )
    _write_text(
        tmp_path,
        "companion/CMakeLists.txt",
        "target_link_libraries(companion PRIVATE libvpx_vp8 tinyh264)\n",
    )
    assert check_compliance.main(["--root", str(tmp_path)]) == 0


def test_rejects_proprietary_token_and_domains_in_core_and_web(tmp_path: Path) -> None:
    """R5 反例：通用主干、网页端、契约及其他插件中禁止出现专有令牌与四个域名。"""
    prefix = "mg" + "st_"
    _write_text(tmp_path, "hub/auth.py", f"TOKEN_PREFIX = '{prefix}'\n")
    _write_text(tmp_path, "web/sdk-token.js", f"const url = 'https://{'gadgets.' + 'muse.ai'}';\n")
    _write_text(
        tmp_path,
        "spec/v1/schema.json",
        f'{{"host": "{"api." + "muse.ai"}"}}\n',
    )
    _write_text(
        tmp_path,
        "adapters/grok-bot/adapter.py",
        f"BACKUP_A = 'https://{'hatch-api.' + 'meta.ai'}'\n"
        f"BACKUP_B = 'https://{'hatch.' + 'metaaivm.com'}'\n",
    )

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r5_paths = {v.path for v in report.violations if v.rule_id == _RULE_R5}
    assert r5_paths == {
        "hub/auth.py",
        "web/sdk-token.js",
        "spec/v1/schema.json",
        "adapters/grok-bot/adapter.py",
    }


def test_allows_meta_muse_doc_isolation_but_blocks_hardcoded_token(tmp_path: Path) -> None:
    """R5 隔离边界：meta-muse 说明文档允许，但硬编码真实 48 位令牌依然全仓阻断。"""
    _write_text(
        tmp_path,
        "adapters/meta-muse/README.md",
        "# Meta Muse 个人伴侣插件\n\n请在本机配置用户自主申请的个人环境变量，禁止提交仓库。\n",
    )
    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    _write_text(
        tmp_path,
        "adapters/meta-muse/plugin.py",
        f"HARDCODED = '{_make_fake_proprietary_token()}'\n",
    )
    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    assert any(
        v.rule_id == _RULE_R5 and v.path == "adapters/meta-muse/plugin.py"
        for v in report.violations
    )


def test_allows_hatch_refresh_compat(tmp_path: Path) -> None:
    """R5 正例：中枢网关兼容解析只读上游固件发出的刷新前缀应当合法放行。"""
    _write_text(
        tmp_path,
        "hub/gateways/muse_wire/http.py",
        'REFRESH_PREFIX = "hatch_refresh:"\n',
    )
    assert check_compliance.main(["--root", str(tmp_path)]) == 0


def test_cli_json_output_and_missing_root_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """验证 JSON 格式输出结构完整，以及不存在目录时退出码为 2。"""
    _write_text(tmp_path, "hub/ok.py", "x = 1\n")
    exit_ok = check_compliance.main(["--root", str(tmp_path), "--format", "json"])
    assert exit_ok == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["passed"] is True
    assert data["scanned_files"] == 1
    assert isinstance(data["excluded_dirs"], list)
    assert data["violations"] == []

    missing_dir = tmp_path / "does_not_exist"
    exit_err = check_compliance.main(["--root", str(missing_dir)])
    assert exit_err == 2


def test_blocks_null_byte_and_utf16_evasion_without_binary_false_positives(
    tmp_path: Path,
) -> None:
    """高危对抗：前导空字节、词内空字节及 UTF-16LE/BE 编码逃逸必拦，真图片不误报。"""
    # 先放入真实 PNG 与 GIF 纯二进制图像，确认单独扫描不误报文本规则
    for name, fmt in (("assets/logo.png", "PNG"), ("assets/anim.gif", "GIF")):
        buf = io.BytesIO()
        Image.new("RGB", (16, 16), (12, 34, 56)).save(buf, format=fmt)
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(buf.getvalue())

    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    ww_cfg_enable = "CONFIG_MUSE_" + "WAKEWORD_ENABLE"
    x_tag = "x" + "264"
    prefix = "mg" + "st_"
    fake_tok = _make_fake_proprietary_token()

    # 1. 首字节加空字节 + 隐藏违禁内容
    null_py = tmp_path / "hub" / "evil_null.py"
    null_py.parent.mkdir(parents=True, exist_ok=True)
    null_py.write_bytes(
        b"\x00# -l" + x_tag.encode() + b"\nTOKEN = '" + fake_tok.encode() + b"'\n"
    )

    # 2. 单词内部掺杂单个空字节
    inner_null = tmp_path / "hub" / "evil_inner_null.py"
    inner_null.write_bytes(
        b"T = '" + prefix[:2].encode() + b"\x00" + prefix[2:].encode() + b"1234'\n"
    )

    # 3. UTF-16LE 带 BOM、无 BOM UTF-16LE、UTF-16BE 带 BOM
    (tmp_path / "hub" / "evil_utf16le.txt").write_bytes(
        f"{ww_cfg_enable}=y\n{fake_tok}\n".encode("utf-16")
    )
    (tmp_path / "hub" / "evil_utf16le_nobom.cfg").write_bytes(
        f"{ww_cfg_enable}=1\n".encode("utf-16-le")
    )
    (tmp_path / "hub" / "evil_utf16be.txt").write_bytes(
        b"\xfe\xff" + f"{ww_cfg_enable}=y\n".encode("utf-16-be")
    )

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    by_path: dict[str, set[str]] = {}
    for v in report.violations:
        by_path.setdefault(v.path, set()).add(v.rule_id)

    assert "assets/logo.png" not in by_path
    assert "assets/anim.gif" not in by_path
    assert {_RULE_R4, _RULE_R5}.issubset(by_path.get("hub/evil_null.py", set()))
    assert _RULE_R5 in by_path.get("hub/evil_inner_null.py", set())
    assert {_RULE_R2, _RULE_R5}.issubset(by_path.get("hub/evil_utf16le.txt", set()))
    assert _RULE_R2 in by_path.get("hub/evil_utf16le_nobom.cfg", set())
    assert _RULE_R2 in by_path.get("hub/evil_utf16be.txt", set())


def test_rejects_wakeword_macro_quoted_semicolon_and_json_variants(
    tmp_path: Path,
) -> None:
    """R2 边界：拦截 -D 宏、引号数字、分号连写及 JSON 赋值，继续放行 =n/=0/not set。"""
    ww_en = "CONFIG_MUSE_" + "WAKEWORD_ENABLE"
    ww_ex = "CONFIG_MUSE_" + "WAKEWORD_EXECUTORCH"
    ww_env = "MUSE_" + "WAKEWORD"

    _write_text(
        tmp_path,
        "clean/sdkconfig.defaults",
        (
            f"{ww_en}=n\n"
            f"{ww_en}=0\n"
            f"{ww_env}=0\n"
            f"# {ww_en} is not set\n"
            f'{{"{ww_env}": "0", "{ww_en}": "n"}}\n'
        ),
    )
    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    _write_text(tmp_path, "bad/CMakeLists.txt", f"add_definitions(-D{ww_en}=1)\n")
    _write_text(
        tmp_path,
        "bad/build.sh",
        f"cmake -D{ww_ex}=y -D{ww_env}=1 ..\n",
    )
    _write_text(tmp_path, "bad/cfg1.sh", f'export {ww_env}="1"\n')
    _write_text(tmp_path, "bad/cfg2.sh", f"{ww_env}='y'\n")
    _write_text(tmp_path, "bad/cfg3.sh", f"{ww_env}=1; echo ok\n")
    _write_text(
        tmp_path,
        "bad/cfg4.json",
        json.dumps({ww_env: "1", ww_en: "y"}),
    )

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r2_paths = {v.path for v in report.violations if v.rule_id == _RULE_R2}
    assert r2_paths == {
        "bad/CMakeLists.txt",
        "bad/build.sh",
        "bad/cfg1.sh",
        "bad/cfg2.sh",
        "bad/cfg3.sh",
        "bad/cfg4.json",
    }


def test_blocks_symlinks_including_sdkconfig_dangling_and_cycles(
    tmp_path: Path,
) -> None:
    """软链接安全：禁止工程内文件/目录软链接及 sdkconfig 穿透，悬空与循环链不崩溃。"""
    outside = tmp_path / "_outside"
    outside.mkdir()
    outside_cfg = outside / "sdkconfig.defaults"
    outside_cfg.write_text(
        "CONFIG_MUSE_PIXEL_AVATAR=y\n" + ("CONFIG_MUSE_" + "WAKEWORD_ENABLE=y\n"),
        encoding="utf-8",
    )
    outside_sub = outside / "secret_dir"
    outside_sub.mkdir()
    (outside_sub / "leak.py").write_text("X = 1\n", encoding="utf-8")

    repo = tmp_path / "repo"
    (repo / "firmware" / "esp32-wrapper").mkdir(parents=True)
    (repo / "hub").mkdir(parents=True)

    # 1. 穿透 sdkconfig.defaults 软链接
    os.symlink(outside_cfg, repo / "firmware" / "esp32-wrapper" / "sdkconfig.defaults")
    # 2. 目录软链接
    os.symlink(outside_sub, repo / "hub" / "ext_dir_link")
    # 3. 悬空软链接
    os.symlink("/nonexistent/botbod/target.py", repo / "hub" / "dangling.py")
    # 4. 双向循环软链接
    os.symlink(repo / "hub" / "loop_b", repo / "hub" / "loop_a")
    os.symlink(repo / "hub" / "loop_a", repo / "hub" / "loop_b")

    report = check_compliance.run_compliance_scan(repo)
    assert not report.passed
    paths = {v.path for v in report.violations}
    assert "firmware/esp32-wrapper/sdkconfig.defaults" in paths
    assert "hub/ext_dir_link" in paths
    assert "hub/dangling.py" in paths
    assert "hub/loop_a" in paths
    assert "hub/loop_b" in paths
    # 验证 sdkconfig.defaults 绝未穿透放行（存在 R1 违规阻止穿透）
    assert any(
        v.rule_id == _RULE_R1 and v.path == "firmware/esp32-wrapper/sdkconfig.defaults"
        for v in report.violations
    )


def test_rejects_multi_pem_bundle_and_any_ext_der_private_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3 深入对抗：多块 PEM 拼接逃逸与 .p8/.bin/.dat 无标准后缀 DER 私钥必拦。"""
    good_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    good_pem = good_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")

    banned_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    banned_spki = banned_key.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    banned_pub_hash = hashlib.sha256(banned_spki).hexdigest()
    monkeypatch.setattr(
        check_compliance,
        "FORBIDDEN_KEY_PUB_SHA256S",
        check_compliance.FORBIDDEN_KEY_PUB_SHA256S | {banned_pub_hash},
    )

    banned_pem = banned_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    banned_der = banned_key.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )

    # 先放入正常以 '0' (0x30) 开头的小文本，验证不误报、不崩溃
    _write_text(tmp_path, "hub/numbers.txt", "0123456789\n")
    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    # 1. 多段 PEM 拼接：合法私钥在前，禁止私钥在后
    _write_text(tmp_path, "hub/bundle.pem", f"{good_pem}\n{banned_pem}\n")
    _write_text(
        tmp_path,
        "hub/multi_keys.py",
        f'KEY_A = """{good_pem}"""\nKEY_B = """{banned_pem}"""\n',
    )
    _write_text(tmp_path, "docs/key_leak.md", f"```pem\n{good_pem}\n{banned_pem}\n```\n")

    # 2. DER 私钥保存为 .p8 / .bin / 非标准 .dat 扩展名（体积 <= 32 KiB 且首字节 0x30）
    assert banned_der[0] == 0x30
    for rel in ("certs/prod_cert.p8", "certs/signing.bin", "certs/opaque_blob.dat"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(banned_der)

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r3_paths = {v.path for v in report.violations if v.rule_id == _RULE_R3}
    assert "hub/numbers.txt" not in r3_paths
    assert {
        "hub/bundle.pem",
        "hub/multi_keys.py",
        "docs/key_leak.md",
        "certs/prod_cert.p8",
        "certs/signing.bin",
        "certs/opaque_blob.dat",
    }.issubset(r3_paths)


def test_rejects_upstream_avatar_and_wakeword_full_hashes(tmp_path: Path) -> None:
    """R1/R2 资产指纹全覆盖：校验上游真实资产全套 SHA-256 指纹并验证改名拷贝必拦。"""
    repo_root = Path(__file__).resolve().parents[2]
    avatar_dir = repo_root / "upstream" / "muse-gadget-sdk" / "esp32" / ("ava" + "tar")
    ww_dir = (
        repo_root
        / "upstream"
        / "muse-gadget-sdk"
        / "esp32"
        / "components"
        / "muse_wakeword"
        / "models"
    )

    expected_avatar_hashes = {
        "50721fcdbaffdcf277e5b5713dbeb5d98b7f1ec7da8b4da3d67b425e165b34c1",
        "9495dbf389fe02ce66ff6fcadf5b71f5bd31f4be44ec05a99437f4707adb94f7",
    }
    expected_ww_hashes = {
        "8f49de99f6aae3f0d34c988a7560ee87d754364622034bf73b8e48c598368536",
    }
    assert expected_avatar_hashes.issubset(check_compliance.FORBIDDEN_AVATAR_SHA256S)
    assert expected_ww_hashes.issubset(check_compliance.FORBIDDEN_WAKEWORD_SHA256S)

    if avatar_dir.is_dir() and ww_dir.is_dir():
        anim_h = avatar_dir / ("happy_" + "anim.h")
        pixel_c = avatar_dir / ("muse_" + "pixel.c")
        ww_json = ww_dir / ("hey_" + "muse.json")
        (tmp_path / "hub").mkdir(parents=True, exist_ok=True)
        (tmp_path / "hub" / "renamed_header.h").write_bytes(anim_h.read_bytes())
        (tmp_path / "hub" / "renamed_driver.c").write_bytes(pixel_c.read_bytes())
        (tmp_path / "hub" / "renamed_model_cfg.json").write_bytes(ww_json.read_bytes())

        report = check_compliance.run_compliance_scan(tmp_path)
        assert not report.passed
        r1_paths = {v.path for v in report.violations if v.rule_id == _RULE_R1}
        r2_paths = {v.path for v in report.violations if v.rule_id == _RULE_R2}
        assert "hub/renamed_header.h" in r1_paths
        assert "hub/renamed_driver.c" in r1_paths
        assert "hub/renamed_model_cfg.json" in r2_paths


def test_esp32_sdkconfig_inline_comment_allowed_and_override_rejected(
    tmp_path: Path,
) -> None:
    """R1 Kconfig 终值判定：行尾注释合法放行，后行覆盖关闭或取消设置必须拦截。"""
    sdk_rel = "firmware/esp32-wrapper/sdkconfig.defaults"

    # 1. 行尾带注释应当合法放行
    _write_text(
        tmp_path,
        sdk_rel,
        "CONFIG_HOMEHUB_CUSTOM_SERVER_HOSTS=y\nCONFIG_MUSE_PIXEL_AVATAR=y # 启用开源像素形象\n",
    )
    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    # 2. 前行 =y 后行 =n 覆盖关闭必须拦截
    _write_text(
        tmp_path,
        sdk_rel,
        "CONFIG_MUSE_PIXEL_AVATAR=y\nCONFIG_MUSE_PIXEL_AVATAR=n\n",
    )
    rep_override_n = check_compliance.run_compliance_scan(tmp_path)
    assert not rep_override_n.passed
    assert any(v.rule_id == _RULE_R1 and v.path == sdk_rel for v in rep_override_n.violations)

    # 3. 前行 =y 后行 # ... is not set 取消设置必须拦截
    _write_text(
        tmp_path,
        sdk_rel,
        "CONFIG_MUSE_PIXEL_AVATAR=y\n# CONFIG_MUSE_PIXEL_AVATAR is not set\n",
    )
    rep_not_set = check_compliance.run_compliance_scan(tmp_path)
    assert not rep_not_set.passed
    assert any(v.rule_id == _RULE_R1 and v.path == sdk_rel for v in rep_not_set.violations)


def test_rejects_gpl_codec_component_suffixes_and_allows_hex_0x2640(
    tmp_path: Path,
) -> None:
    """R4 词尾边界：捕获带组件后缀的禁止 GPL 编码标识符，十六进制 0x2640 零误报。"""
    x_tag = "x" + "264"
    _write_text(tmp_path, "hub/regs.c", "static const unsigned int REG = 0x2640;\n")
    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    _write_text(tmp_path, "hub/gst_pipeline.py", f'EL = "{x_tag}enc"\n')
    _write_text(tmp_path, "hub/Factory.java", f"class {x_tag.upper()}Codec {{}}\n")

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r4_paths = {v.path for v in report.violations if v.rule_id == _RULE_R4}
    assert r4_paths == {"hub/gst_pipeline.py", "hub/Factory.java"}


def test_r5_blocks_prefix_in_plain_md_and_domains_without_legacy_exemption(
    tmp_path: Path,
) -> None:
    """R5 收紧边界：全面自主化后零品牌目录豁免，普通文档与所有插件目录均禁短前缀与专有域名。"""
    prefix = "mg" + "st_"
    domain = "gadgets." + "muse.ai"

    # 纯自主本地伴侣适配器不写专有域名与真实令牌时合法放行
    _write_text(
        tmp_path,
        "adapters/local-companion/README.md",
        "# 本地伴侣适配器\n\n通过本地套接字连接自主伴侣服务，禁止硬编码第三方凭证。\n",
    )
    _write_text(
        tmp_path,
        "adapters/local-companion/env_check.py",
        "import os\nSOCK = os.environ.get('BOTBOD_LOCAL_COMPANION_SOCKET_PATH', '')\n",
    )
    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    # 1. 非治理普通 Markdown 出现短前缀必须拦截
    _write_text(tmp_path, "hub/notes.md", f"# 备忘\n\n前缀示例: {prefix}\n")
    # 2. 任何插件目录 Markdown 与非 Markdown 源码硬编码专有域名均必须拦截（不再有豁免）
    _write_text(
        tmp_path,
        "adapters/meta-muse/README.md",
        f"# 历史遗留\n\n禁止写入 {domain} 域名。\n",
    )
    _write_text(
        tmp_path,
        "adapters/meta-muse/client.py",
        f'ENDPOINT = "https://{domain}/api"\n',
    )

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r5_paths = {v.path for v in report.violations if v.rule_id == _RULE_R5}
    assert r5_paths == {
        "hub/notes.md",
        "adapters/meta-muse/README.md",
        "adapters/meta-muse/client.py",
    }


def test_rejects_unclosed_pem_header_shadowing_and_over_32k_padded_der(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3 加固：未闭合 PEM 伪头不吞噬后置私钥，且超 32 KiB 尾填充 DER 私钥仍被拦截。"""
    good_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    good_pem = good_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")

    banned_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    banned_spki = banned_key.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    banned_pub_hash = hashlib.sha256(banned_spki).hexdigest()
    monkeypatch.setattr(
        check_compliance,
        "FORBIDDEN_KEY_PUB_SHA256S",
        check_compliance.FORBIDDEN_KEY_PUB_SHA256S | {banned_pub_hash},
    )

    banned_pem = banned_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    banned_der = banned_key.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )

    fake_pkcs8_hdr = ("-" * 5) + "BEGIN PRIVATE KEY" + ("-" * 5)
    fake_ec_hdr = ("-" * 5) + "BEGIN EC PRIVATE KEY" + ("-" * 5)

    # 先放入含未闭合伪头但末尾为合法私钥的对照组，以及以 '0'(0x30) 开头超 36 KiB 文本
    _write_text(tmp_path, "certs/clean_with_comment.pem", f"# {fake_pkcs8_hdr}\n{good_pem}\n")
    _write_text(tmp_path, "logs/numbers_large.txt", ("0123456789\n") * 3400)
    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    # 1. 未闭合伪头遮挡真实违禁 PEM 私钥（多段 .pem / 源码 .py / 普通 .txt）
    _write_text(
        tmp_path,
        "certs/bundle2.pem",
        f"{good_pem}\n# {fake_pkcs8_hdr}\n{banned_pem}\n",
    )
    _write_text(tmp_path, "hub/tricky.py", f"# {fake_pkcs8_hdr}\nKEY = '''\n{banned_pem}'''\n")
    _write_text(tmp_path, "hub/key.txt", f"// {fake_ec_hdr}\n{banned_pem}\n")

    # 2. 首字节 0x30 且尾部填充超过 32 KiB 的非候选扩展名 DER 私钥
    padded_der = tmp_path / "certs" / "padded.dat"
    padded_der.parent.mkdir(parents=True, exist_ok=True)
    padded_der.write_bytes(banned_der + (b"\x00" * 35000))
    assert padded_der.stat().st_size > 32 * 1024

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r3_paths = {v.path for v in report.violations if v.rule_id == _RULE_R3}
    assert "certs/clean_with_comment.pem" not in r3_paths
    assert "logs/numbers_large.txt" not in r3_paths
    assert {
        "certs/bundle2.pem",
        "hub/tricky.py",
        "hub/key.txt",
        "certs/padded.dat",
    }.issubset(r3_paths)


def test_blocks_20k_leading_nulls_and_nobom_utf16_cjk_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """编码与填充加固：20 KiB 前导空字节及无 BOM UTF-16 中文前缀必拦，正常二进制与 UTF-8 零误报。"""
    # 合法对照：合法 UTF-8 中文文档 + 含 20 KiB 空字节前缀的纯随机二进制权重文件
    _write_text(
        tmp_path,
        "docs/zh_guide.md",
        "# 中文说明\n\n配置保持关闭，不触发误报。\n" * 20,
    )
    _write_text(tmp_path, "hub/zh_logic.py", "# 中文注释：纯正常业务模块\nVALUE = 42\n")
    rand_bin = bytes((i * 73 + 19) % 256 for i in range(4096))
    weights = tmp_path / "assets" / "weights.bin"
    weights.parent.mkdir(parents=True, exist_ok=True)
    weights.write_bytes((b"\x00" * 20480) + rand_bin)
    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    banned_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    banned_spki = banned_key.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    banned_pub_hash = hashlib.sha256(banned_spki).hexdigest()
    monkeypatch.setattr(
        check_compliance,
        "FORBIDDEN_KEY_PUB_SHA256S",
        check_compliance.FORBIDDEN_KEY_PUB_SHA256S | {banned_pub_hash},
    )
    banned_pem = banned_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )

    # 1. 20 KiB 前导空字节后隐藏 PEM 私钥与唤醒词配置
    (tmp_path / "certs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "certs" / "blob.dat").write_bytes((b"\x00" * 20480) + banned_pem)

    ww_en = "CONFIG_MUSE_" + "WAKEWORD_ENABLE"
    ww_env = "MUSE_" + "WAKEWORD"
    (tmp_path / "hub" / "blob.dat").write_bytes(
        (b"\x00" * 20480) + f"{ww_en}=y\n".encode()
    )

    # 2. 无 BOM UTF-16LE 与 UTF-16BE 带 20 遍中文注释前缀稀释零字节率
    cjk_prefix = "# 中文配置说明：此处故意包含大量汉字用于稀释空字节比例。\n" * 20
    (tmp_path / "hub" / "cjk_cfg.dat").write_bytes(
        (cjk_prefix + f"{ww_en}=y\n").encode("utf-16-le")
    )
    (tmp_path / "hub" / ".env.local").write_bytes(
        (cjk_prefix + f"{ww_env}=1\n").encode("utf-16-le")
    )
    (tmp_path / "hub" / "cjk_be.dat").write_bytes(
        (cjk_prefix + f"{ww_env}=true\n").encode("utf-16-be")
    )

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    by_path: dict[str, set[str]] = {}
    for v in report.violations:
        by_path.setdefault(v.path, set()).add(v.rule_id)

    assert "assets/weights.bin" not in by_path
    assert "docs/zh_guide.md" not in by_path
    assert "hub/zh_logic.py" not in by_path
    assert _RULE_R3 in by_path.get("certs/blob.dat", set())
    assert _RULE_R2 in by_path.get("hub/blob.dat", set())
    assert _RULE_R2 in by_path.get("hub/cjk_cfg.dat", set())
    assert _RULE_R2 in by_path.get("hub/.env.local", set())
    assert _RULE_R2 in by_path.get("hub/cjk_be.dat", set())


def test_rejects_wakeword_yaml_cmake_on_true_and_shell_chain(tmp_path: Path) -> None:
    """R2 语法扩充：拦截无引号 YAML、CMake =ON/true 与 &&/| 链路，放行 false/off/n/0。"""
    ww_en = "CONFIG_MUSE_" + "WAKEWORD_ENABLE"
    ww_env = "MUSE_" + "WAKEWORD"

    _write_text(
        tmp_path,
        "clean/config.yaml",
        f"{ww_en}: false\n{ww_env}: off\n{ww_en}: n\n{ww_env}: 0\n",
    )
    _write_text(
        tmp_path,
        "clean/CMakeLists.txt",
        f"add_definitions(-D{ww_en}=OFF)\n",
    )
    _write_text(
        tmp_path,
        "clean/run.sh",
        f"{ww_env}=0&& ./run\n{ww_env}=false|cat\n",
    )
    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    _write_text(
        tmp_path,
        "hub/config.yaml",
        f"{ww_en}: y\n{ww_env}: true\n",
    )
    _write_text(
        tmp_path,
        "hub/config_on.yaml",
        f"features:\n  {ww_en}: on # comment\n",
    )
    _write_text(
        tmp_path,
        "firmware/CMakeLists.txt",
        f"add_definitions(-D{ww_en}=ON)\n",
    )
    _write_text(
        tmp_path,
        "hub/cm_true.cmake",
        f'add_definitions(-D{ww_env}="true")\n',
    )
    _write_text(tmp_path, "hub/run.sh", f"{ww_env}=1&& ./run\n")
    _write_text(tmp_path, "hub/pipe.sh", f"{ww_env}=on|cat\n")

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r2_paths = {v.path for v in report.violations if v.rule_id == _RULE_R2}
    assert r2_paths == {
        "hub/config.yaml",
        "hub/config_on.yaml",
        "firmware/CMakeLists.txt",
        "hub/cm_true.cmake",
        "hub/run.sh",
        "hub/pipe.sh",
    }


def test_r4_allows_hex_byte_escape_but_blocks_even_backslashes(tmp_path: Path) -> None:
    """R4 防误报边界：放行奇数个反斜杠引导的十六进制字节转义，拦截零或偶数反斜杠。"""
    x_tag = "x" + "264"
    # 奇数反斜杠十六进制转义与合法相似标识符均应放行
    _write_text(
        tmp_path,
        "hub/bytes.py",
        'AMP = b"\\' + x_tag + '"\nMIX = "\\\\x41\\' + x_tag + '"\n',
    )
    _write_text(
        tmp_path,
        "hub/regs.cpp",
        f"const unsigned int A = 0{x_tag}abc;\n"
        f"const unsigned int B = 0{x_tag.upper()}DEF;\n"
        "class TinyH264Wrapper {};\n"
        f"int p{x_tag}_dummy = 0;\n",
    )
    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    # 偶数反斜杠（转义反斜杠本身）、同行混合真违规以及常规结构标识符必须拦截
    _write_text(
        tmp_path,
        "hub/win_path.py",
        'PATH = "C:\\\\' + x_tag + '\\\\lib"\n',
    )
    _write_text(
        tmp_path,
        "hub/mixed_escape.py",
        'S = b"\\' + x_tag + '" + " -l' + x_tag + '"\n',
    )
    _write_text(
        tmp_path,
        "hub/bad.cpp",
        f"{x_tag}_param_t p; {x_tag}_param_default(&p);\n",
    )

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r4_paths = {v.path for v in report.violations if v.rule_id == _RULE_R4}
    assert "hub/bytes.py" not in r4_paths
    assert "hub/regs.cpp" not in r4_paths
    assert r4_paths == {"hub/win_path.py", "hub/mixed_escape.py", "hub/bad.cpp"}


def test_blocks_nobom_utf16_ascii_cjk_collision_and_odd_tail(tmp_path: Path) -> None:
    """编码深层加固：全 ASCII 码位汉字前缀碰撞与 UTF-16 奇数尾部单字节必拦，正例零误报。"""
    ww_en = "CONFIG_MUSE_" + "WAKEWORD_ENABLE"
    ww_env = "MUSE_" + "WAKEWORD"
    x_tag = "x" + "264"
    tok = ("mg" + "st_") + "1234567890abcdef"

    # 合法对照：前导 20 KiB 空字节 + 合法汉字 UTF-8、50K 纯 '0' 文本、
    # 无 BOM UTF-16LE 关闭配置以及合法 GIF 图像均应放行
    (tmp_path / "hub").mkdir(parents=True, exist_ok=True)
    (tmp_path / "hub" / "clean_null_zh.txt").write_bytes(
        (b"\x00" * 20480) + "数据启用打字，全部合法。\n".encode()
    )
    (tmp_path / "hub" / "zeros_50k.txt").write_bytes(b"0" * 50000)
    (tmp_path / "hub" / "clean_cjk_utf16.dat").write_bytes(
        ("数据启用打字" * 20 + f"\u3000{ww_en}=n\n").encode("utf-16-le")
    )
    gif_buf = io.BytesIO()
    Image.new("RGB", (16, 16), (10, 20, 30)).save(gif_buf, format="GIF")
    (tmp_path / "assets").mkdir(parents=True, exist_ok=True)
    (tmp_path / "assets" / "clean.gif").write_bytes(gif_buf.getvalue())
    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    # 1. 全 ASCII 码位汉字前缀碰撞（无 BOM UTF-16LE 与 UTF-16BE，击穿 R2 / R4 / R5）
    (tmp_path / "hub" / "cjk_ascii_r2.dat").write_bytes(
        ("数据启用打字" * 20 + f"\u3000{ww_env}=1\n").encode("utf-16-le")
    )
    (tmp_path / "hub" / "cjk_ascii_be.dat").write_bytes(
        ("数据启用打字" * 20 + f"\u3000{ww_env}=1\n").encode("utf-16-be")
    )
    (tmp_path / "hub" / "cjk_u3000_codec.py").write_bytes(
        ("数据启用打字" * 20 + f"\u3000{x_tag}\n").encode("utf-16-le")
    )
    (tmp_path / "hub" / "cjk_plain_codec.py").write_bytes(
        ("本据在用" * 10 + f"本据在用{x_tag}\n").encode("utf-16-le")
    )
    (tmp_path / "hub" / "cjk_ascii_tok.py").write_bytes(
        ("数据启用打字" * 20 + f"\u3000{tok}\n").encode("utf-16-le")
    )

    # 2. 无 BOM 与有 BOM UTF-16 末尾附带奇数单字节（杜绝 \ufffd 破坏结尾边界）
    (tmp_path / "hub" / "odd_tail_nobom.dat").write_bytes(
        ("# 中文配置说明\n" * 10 + f"{ww_env}=1").encode("utf-16-le") + b"\n"
    )
    (tmp_path / "hub" / "odd_tail_bom.dat").write_bytes(
        f"# 中文配置说明\n{ww_env}=1".encode("utf-16") + b"x"
    )

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    by_path: dict[str, set[str]] = {}
    for v in report.violations:
        by_path.setdefault(v.path, set()).add(v.rule_id)

    assert "hub/clean_null_zh.txt" not in by_path
    assert "hub/zeros_50k.txt" not in by_path
    assert "hub/clean_cjk_utf16.dat" not in by_path
    assert "assets/clean.gif" not in by_path
    assert _RULE_R2 in by_path.get("hub/cjk_ascii_r2.dat", set())
    assert _RULE_R2 in by_path.get("hub/cjk_ascii_be.dat", set())
    assert _RULE_R4 in by_path.get("hub/cjk_u3000_codec.py", set())
    assert _RULE_R4 in by_path.get("hub/cjk_plain_codec.py", set())
    assert _RULE_R5 in by_path.get("hub/cjk_ascii_tok.py", set())
    assert _RULE_R2 in by_path.get("hub/odd_tail_nobom.dat", set())
    assert _RULE_R2 in by_path.get("hub/odd_tail_bom.dat", set())


def test_rejects_wakeword_yaml_yes_and_cmake_set_option(tmp_path: Path) -> None:
    """R2 语法扩充：拦截 YAML yes/YES 与 CMake set/option 开启语句，文档与 OFF 放行。"""
    ww_en = "CONFIG_MUSE_" + "WAKEWORD_ENABLE"
    ww_env = "MUSE_" + "WAKEWORD"

    _write_text(
        tmp_path,
        "README.md",
        f"# BotBod\n\n默认保持 `{ww_en}=n`，禁止开启唤醒词。\n",
    )
    _write_text(
        tmp_path,
        "docs/build.md",
        f"# 构建\n\n```cmake\nset({ww_en} OFF)\noption({ww_env} \"desc\" OFF)\n```\n",
    )
    _write_text(
        tmp_path,
        "clean/config.yaml",
        f"{ww_en}: no\n{ww_env}: false\n",
    )
    _write_text(
        tmp_path,
        "clean/CMakeLists.txt",
        f'set({ww_en} OFF CACHE BOOL "Turn ON if needed")\n'
        f'option({ww_en} "Enable ON wakeword" OFF)\n'
        f'option({ww_env} "Only desc")\n',
    )
    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    _write_text(tmp_path, "hub/yes.yaml", f"{ww_en}: yes\n")
    _write_text(tmp_path, "hub/yes_upper.yaml", f'{ww_env}: "YES"\n')
    _write_text(tmp_path, "firmware/CMakeLists.txt", f"set({ww_en} ON)\n")
    _write_text(
        tmp_path,
        "firmware/cache.cmake",
        f'set({ww_env} "y" CACHE STRING "desc")\n',
    )
    _write_text(
        tmp_path,
        "firmware/opt_on.cmake",
        f'option({ww_en} "Enable wakeword" ON)\n',
    )
    _write_text(
        tmp_path,
        "firmware/opt_true.cmake",
        f'option({ww_env} "Enable wakeword" TRUE)\n',
    )

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r2_paths = {v.path for v in report.violations if v.rule_id == _RULE_R2}
    assert r2_paths == {
        "hub/yes.yaml",
        "hub/yes_upper.yaml",
        "firmware/CMakeLists.txt",
        "firmware/cache.cmake",
        "firmware/opt_on.cmake",
        "firmware/opt_true.cmake",
    }


def test_skips_openssl_subprocess_when_cryptography_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """性能与解析回归：cryptography 存在时零 subprocess.run 回退，且尾填 DER 仍被穿透拦截。"""
    call_count = 0
    orig_run = check_compliance.subprocess.run

    def counting_run(*args: object, **kwargs: object) -> object:
        nonlocal call_count
        call_count += 1
        return orig_run(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(check_compliance.subprocess, "run", counting_run)

    # 批量生成 20 个首字节 0x30 的 10 KiB 随机二进制资产，确认零误报且零子进程拉起
    assets_dir = tmp_path / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    for i in range(20):
        blob = bytes([0x30]) + bytes(((j * 37 + i * 13) % 256) for j in range(10 * 1024 - 1))
        (assets_dir / f"blob_{i:02d}.bin").write_bytes(blob)

    clean_report = check_compliance.run_compliance_scan(tmp_path)
    assert clean_report.passed
    assert call_count == 0

    # 加入带 35,000 字节尾填的禁用 DER 私钥，验证不依赖 openssl 回退即可纯内存穿透捕获
    banned_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    banned_spki = banned_key.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    banned_pub_hash = hashlib.sha256(banned_spki).hexdigest()
    monkeypatch.setattr(
        check_compliance,
        "FORBIDDEN_KEY_PUB_SHA256S",
        check_compliance.FORBIDDEN_KEY_PUB_SHA256S | {banned_pub_hash},
    )
    banned_der = banned_key.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    (tmp_path / "certs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "certs" / "padded_der.dat").write_bytes(banned_der + (b"\xff" * 35000))

    bad_report = check_compliance.run_compliance_scan(tmp_path)
    assert not bad_report.passed
    assert call_count == 0
    assert any(
        v.rule_id == _RULE_R3 and v.path == "certs/padded_der.dat"
        for v in bad_report.violations
    )


def test_r4_blocks_uppercase_x_escape_and_shell_build_backslash(tmp_path: Path) -> None:
    """R4 转义收紧：拦截大写 X 前缀与 Shell/Makefile/CMake 反斜杠逃逸，保留 C/Py 小写转义。"""
    x_lower = "x" + "264"
    x_upper = "X" + "264"

    _write_text(tmp_path, "hub/bytes.py", f'B = b"\\{x_lower}"\n')
    _write_text(tmp_path, "hub/bytes.c", f'const char *S = "\\{x_lower}";\n')
    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    _write_text(tmp_path, "hub/upper.py", f'C = "\\{x_upper}"\n')
    _write_text(tmp_path, "hub/build.sh", f"ffmpeg -c:v \\{x_lower} out.mp4\n")
    _write_text(tmp_path, "Makefile", f"CODEC=\\{x_lower}\n")
    _write_text(tmp_path, "CMakeLists.txt", f"set(CODEC \\{x_lower})\n")

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r4_paths = {v.path for v in report.violations if v.rule_id == _RULE_R4}
    assert r4_paths == {
        "hub/upper.py",
        "hub/build.sh",
        "Makefile",
        "CMakeLists.txt",
    }


def test_blocks_utf16_null_padding_offset_shift_and_multilingual_variants(
    tmp_path: Path,
) -> None:
    """UTF-16 滑窗与双偏移加固：覆盖头尾空字符、1/16字节偏移、扩展A/假名/图标/控制符稀释。"""
    ww_en = "CONFIG_MUSE_" + "WAKEWORD_ENABLE"
    ww_env = "MUSE_" + "WAKEWORD"
    x_tag = "x" + "264"
    tok = ("mg" + "st_") + "1234567890abcdef"

    # 1. 合法对照组：含多语言扩展符、头尾 U+0000、16 字节前导空字节及 1 MiB UTF-16 与 0x30 二进制
    (tmp_path / "hub").mkdir(parents=True, exist_ok=True)
    (tmp_path / "assets").mkdir(parents=True, exist_ok=True)
    clean_multi = (
        "データ" * 10
        + "㑁㑂㑃" * 10
        + "✓✕✅\u00a0\f\u3000"
        + f"{ww_en}=n\n"
    ).encode("utf-16-le")
    (tmp_path / "hub" / "clean_multi_utf16.dat").write_bytes(
        b"\x00\x00" + clean_multi + b"\x00\x00"
    )
    (tmp_path / "hub" / "clean_16null_utf16.dat").write_bytes(
        (b"\x00" * 16) + f"\u3000{ww_en}=0\n".encode("utf-16-le")
    )
    (tmp_path / "hub" / "clean_1mib_utf16.dat").write_bytes(
        ("数据启用打字" * 80000 + f"\u3000{ww_en}=n\n").encode("utf-16-le")
    )
    # 512 KiB 以 0x30 开头的伪随机二进制文件（含随机 0x00），确认不误报且迅速通过
    rand_0x30 = bytes([0x30]) + bytes(((i * 97 + 31) % 256) for i in range(512 * 1024 - 1))
    (tmp_path / "assets" / "weights_0x30.bin").write_bytes(rand_0x30)
    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    # 2. 全部 12 项无 BOM UTF-16LE/BE 对抗变体 + 混合坏字节滑窗保底场景
    cases: dict[str, tuple[bytes, str]] = {
        "hub/atk_a1_tail_nul.dat": (
            ("数据启用打字" * 20 + f"\u3000{ww_env}=1\n").encode("utf-16-le") + b"\x00\x00",
            _RULE_R2,
        ),
        "hub/atk_a1b_head_nul.dat": (
            b"\x00\x00" + ("数据启用打字" * 20 + f"\u3000{x_tag}\n").encode("utf-16-le"),
            _RULE_R4,
        ),
        "hub/u2_plain_cjk_tail_nul.dat": (
            ("本据在用" * 10 + f"本据在用{x_tag}\n").encode("utf-16-le") + b"\x00\x00",
            _RULE_R4,
        ),
        "hub/u6_be_tail_nul.dat": (
            ("数据启用打字" * 20 + f"\u3000{ww_env}=1\n").encode("utf-16-be") + b"\x00\x00",
            _RULE_R2,
        ),
        "hub/u1_16nulls_u3000.dat": (
            (b"\x00" * 16) + f"\u3000{ww_env}=1\n".encode("utf-16-le"),
            _RULE_R2,
        ),
        "hub/atk_a2_odd_offset.dat": (
            b"\x00" + ("数据启用打字" * 20 + f"\u3000{ww_env}=1\n").encode("utf-16-le"),
            _RULE_R2,
        ),
        "hub/atk_a3_ext_a.dat": (
            ("㑁㑂㑃㑄㑅" * 20 + "数据启用打字" * 2 + f"\u3000{ww_env}=1\n").encode("utf-16-le"),
            _RULE_R2,
        ),
        "hub/atk_a3b_symbols.dat": (
            ("✓✕✅" * 30 + "数据启用打字" * 2 + f"\u3000{x_tag}\n").encode("utf-16-le"),
            _RULE_R4,
        ),
        "hub/atk_a4_pua.py": (
            ("数据启用打字" * 20 + f"\ue000\u3000{tok}\n").encode("utf-16-le"),
            _RULE_R5,
        ),
        "hub/u3_nbsp_4k.py": (
            ("数据启用打字" * 2050 + f"\u00a0\u3000{tok}\n").encode("utf-16-le"),
            _RULE_R5,
        ),
        "hub/u4_katakana.dat": (
            ("データ" * 10 + "数据启用打字" * 15 + f"\u3000{ww_env}=1\n").encode("utf-16-le"),
            _RULE_R2,
        ),
        "hub/u5_formfeed.py": (
            ("数据启用打字" * 20 + f"\f\u3000{x_tag}\n").encode("utf-16-le"),
            _RULE_R4,
        ),
        "hub/slide_mixed_bin.dat": (
            bytes(((i * 53 + 7) % 256) for i in range(513))
            + f"{ww_env}=1\n".encode("utf-16-le"),
            _RULE_R2,
        ),
    }

    for rel, (payload, _) in cases.items():
        (tmp_path / rel).write_bytes(payload)

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    by_path: dict[str, set[str]] = {}
    for v in report.violations:
        by_path.setdefault(v.path, set()).add(v.rule_id)

    assert "hub/clean_multi_utf16.dat" not in by_path
    assert "hub/clean_16null_utf16.dat" not in by_path
    assert "hub/clean_1mib_utf16.dat" not in by_path
    assert "assets/weights_0x30.bin" not in by_path
    for rel, (_, expected_rule) in cases.items():
        assert expected_rule in by_path.get(rel, set()), f"{rel} 未命中预期规则 {expected_rule}"


def test_r4_hex_escape_strict_source_whitelist(tmp_path: Path) -> None:
    """R4 严格源码白名单：仅编程语言源码放行小写 \\x 转义，模板/配置/文档一律拦截。"""
    x_lower = "x" + "264"

    # 允许的源码后缀
    _write_text(tmp_path, "hub/ok.py", f'B = b"\\{x_lower}"\n')
    _write_text(tmp_path, "hub/ok.cpp", f'const char* s = "\\{x_lower}";\n')
    _write_text(tmp_path, "web/ok.ts", f'const s = "\\{x_lower}";\n')
    _write_text(tmp_path, "hub/ok.go", f'var s = "\\{x_lower}"\n')
    _write_text(tmp_path, "hub/ok.rs", f'let s = "\\{x_lower}";\n')
    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    # 模板、配置、环境文件与构建脚本全部拦截
    bad_files = [
        ("hub/build.sh.in", f"ffmpeg -c:v \\{x_lower} out.mp4\n"),
        ("hub/codec.yaml", f"codec: \\{x_lower}\n"),
        ("hub/codec.yml", f"codec: \\{x_lower}\n"),
        ("hub/.env", f"CODEC=\\{x_lower}\n"),
        ("hub/notes.txt", f"use \\{x_lower}\n"),
        ("hub/app.cfg", f"codec=\\{x_lower}\n"),
    ]
    for rel, content in bad_files:
        _write_text(tmp_path, rel, content)

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r4_paths = {v.path for v in report.violations if v.rule_id == _RULE_R4}
    assert r4_paths == {rel for rel, _ in bad_files}


def test_r2_cmake_define_syntax_and_r5_underscore_left_boundary(tmp_path: Path) -> None:
    """R2 与 R5 语法边界加固：转义引号/ENV{}/括号宏必拦，下划线左粘连令牌全仓必拦。"""
    ww_en = "CONFIG_MUSE_" + "WAKEWORD_ENABLE"
    ww_env = "MUSE_" + "WAKEWORD"
    prefix = "mg" + "st_"
    tok = prefix + "1234567890abcdef"

    # 合法正例：关闭值与字母前缀变量名（imgst_... 非令牌边界）
    _write_text(
        tmp_path,
        "clean/CMakeLists.txt",
        f'option({ww_env} "Disable \\"ON\\" wakeword" OFF)\n'
        f"set(ENV{{{ww_env}}} OFF)\n"
        f"set(ENV{{{ww_en}}} 0)\n",
    )
    _write_text(
        tmp_path,
        "clean/hdr.h",
        f"#define {ww_env} (0)\n#define {ww_en} (n)\n",
    )
    _write_text(tmp_path, "clean/state.py", "imgst_ready = True\n")
    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    # R2 反例
    r2_bad = [
        ("bad/opt_escaped.cmake", f'option({ww_env} "Enable \\"muse\\" wakeword" ON)\n'),
        ("bad/set_env_1.cmake", f"set(ENV{{{ww_env}}} 1)\n"),
        ("bad/set_env_on.cmake", f"set(ENV{{{ww_en}}} ON)\n"),
        ("bad/def_paren_1.h", f"#define {ww_env} (1)\n"),
        ("bad/def_paren_y.h", f"#define {ww_en} (y)\n"),
    ]
    for rel, content in r2_bad:
        _write_text(tmp_path, rel, content)

    # R5 反例：下划线左侧粘连真令牌（含通用主干与隔离目录）及短前缀
    r5_bad = [
        ("hub/tok.py", f'TOK = "foo_{tok}"\n'),
        ("hub/pfx.py", f'PFX = "bar_{prefix}v1"\n'),
        ("adapters/meta-muse/tok.py", f'LEAK = "foo_{tok}"\n'),
    ]
    for rel, content in r5_bad:
        _write_text(tmp_path, rel, content)

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r2_paths = {v.path for v in report.violations if v.rule_id == _RULE_R2}
    r5_paths = {v.path for v in report.violations if v.rule_id == _RULE_R5}
    assert r2_paths == {rel for rel, _ in r2_bad}
    assert r5_paths == {rel for rel, _ in r5_bad}


def test_compliance_workflow_installs_all_required_dependencies() -> None:
    """校验 .github/workflows/compliance.yml 语法合法且涵盖本测试所需全部第三方依赖。"""
    import yaml

    repo_root = Path(__file__).resolve().parents[2]
    workflow_path = repo_root / ".github" / "workflows" / "compliance.yml"
    data = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)

    steps = data["jobs"]["compliance-gate"]["steps"]
    install_cmds = [
        step.get("run", "")
        for step in steps
        if isinstance(step, dict) and "pip install" in str(step.get("run", ""))
    ]
    assert install_cmds, "未在 compliance.yml 中找到 pip install 安装步骤"
    joined_cmd = " ".join(install_cmds).lower()
    for pkg in ("pytest", "pyyaml", "cryptography", "ruff", "pillow"):
        assert pkg in joined_cmd, f"compliance.yml 缺少第三方依赖: {pkg}"


def test_blocks_utf16_bom_fake_mixed_utf8_and_1byte_shift(tmp_path: Path) -> None:
    """高危对抗：伪 BOM 头、BOM 混 UTF-8 与 1 字节错位全必拦，BOM+随机二进制零误报。"""
    ww_en = "CONFIG_MUSE_" + "WAKEWORD_ENABLE"
    ww_env = "MUSE_" + "WAKEWORD"
    x_tag = "x" + "264"
    tok = ("mg" + "st_") + "1234567890abcdef"

    # 合法对照：仅含 2 字节空 BOM 文件与 BOM+64KiB 随机纯二进制（零误报）
    (tmp_path / "assets").mkdir(parents=True, exist_ok=True)
    (tmp_path / "assets" / "empty_bom.bin").write_bytes(b"\xff\xfe")
    (tmp_path / "assets" / "rand_fffe.bin").write_bytes(b"\xff\xfe" + os.urandom(65536))
    (tmp_path / "assets" / "rand_feff.bin").write_bytes(b"\xfe\xff" + os.urandom(65536))
    (tmp_path / "hub").mkdir(parents=True, exist_ok=True)
    (tmp_path / "hub" / "clean_bom_zh.cfg").write_bytes(
        b"\xff\xfe" + f"# 合法中文注释\n{ww_en}=n\n".encode("utf-16-le")
    )
    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    # 1. 伪 LE/BE BOM 头直插 ASCII/UTF-8 载荷（击穿 R2 / R4 / R5）
    (tmp_path / "hub" / "bom_fake_r2.txt").write_bytes(
        b"\xff\xfe" + f"{ww_en}=y\n".encode()
    )
    (tmp_path / "hub" / "bom_fake_r4.py").write_bytes(
        b"\xff\xfe" + f"FLAGS = '-l{x_tag}'\n".encode()
    )
    (tmp_path / "hub" / "bom_fake_r5.py").write_bytes(
        b"\xff\xfe" + f"TOK = '{tok}'\n".encode()
    )
    (tmp_path / "hub" / "bom_fake_be.txt").write_bytes(
        b"\xfe\xff" + f"{ww_en}=y\n".encode()
    )

    # 2. 正常 BOM UTF-16LE 中段混入 UTF-8 片段（含已知后缀 .cfg 与未知后缀 .dat）
    (tmp_path / "hub" / "bom_mixed.cfg").write_bytes(
        b"\xff\xfe" + "# 合法中文注释\n".encode("utf-16-le") + f"{ww_env}=1\n".encode()
    )
    (tmp_path / "hub" / "bom_mixed_long.dat").write_bytes(
        b"\xff\xfe"
        + ("# 合法中文注释说明\n" * 200).encode("utf-16-le")
        + f"{ww_env}=1\n".encode()
    )

    # 3. BOM UTF-16LE 插入单字节 0x00 对齐错位后接交错 UTF-16 与 ASCII（.cfg 与 .dat）
    shifted_tail = (
        "合法\n".encode("utf-16-le")
        + b"\x00"
        + ("M\x00U\x00S\x00E\x00_" + ("WAKEWORD" + "=1\n")).encode("latin1")
    )
    (tmp_path / "hub" / "bom_shift.cfg").write_bytes(b"\xff\xfe" + shifted_tail)
    (tmp_path / "hub" / "bom_shift_long.dat").write_bytes(
        b"\xff\xfe" + ("合法配置说明\n" * 50).encode("utf-16-le") + shifted_tail
    )

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    by_path: dict[str, set[str]] = {}
    for v in report.violations:
        by_path.setdefault(v.path, set()).add(v.rule_id)

    assert "assets/empty_bom.bin" not in by_path
    assert "assets/rand_fffe.bin" not in by_path
    assert "assets/rand_feff.bin" not in by_path
    assert "hub/clean_bom_zh.cfg" not in by_path
    assert _RULE_R2 in by_path.get("hub/bom_fake_r2.txt", set())
    assert _RULE_R4 in by_path.get("hub/bom_fake_r4.py", set())
    assert _RULE_R5 in by_path.get("hub/bom_fake_r5.py", set())
    assert _RULE_R2 in by_path.get("hub/bom_fake_be.txt", set())
    assert _RULE_R2 in by_path.get("hub/bom_mixed.cfg", set())
    assert _RULE_R2 in by_path.get("hub/bom_mixed_long.dat", set())
    assert _RULE_R2 in by_path.get("hub/bom_shift.cfg", set())
    assert _RULE_R2 in by_path.get("hub/bom_shift_long.dat", set())


def test_blocks_unbounded_utf16_slide_and_zh_left_adjacent_wakeword(
    tmp_path: Path,
) -> None:
    """中危对抗：65+ 片段滑窗无截断不互斥，且中文字符与中文标点左邻接唤醒词全拦截。"""
    ww_en = "CONFIG_MUSE_" + "WAKEWORD_ENABLE"
    ww_env = "MUSE_" + "WAKEWORD"

    # 合法对照：中文标点与汉字后明确关闭唤醒词及合法比较语句
    _write_text(
        tmp_path,
        "docs/zh_safe.md",
        f"启用唤醒词：{ww_env}=0\n（{ww_en}=n）\n条件：{ww_env} != 1 且 {ww_en}=y/n\n",
    )
    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    # 1. 前部 65 个无害短 UTF-16LE 片段 + 单字节错位 0x80 + 汉字碰撞前缀 + 真实载荷
    benign_65 = "".join(f"OK{i:02d}=0\n" for i in range(65)).encode("utf-16-le")
    slide_payload = (
        benign_65
        + b"\x80"
        + ("数据启用打字" * 5 + f"{ww_env}=1\n").encode("utf-16-le")
    )
    (tmp_path / "hub").mkdir(parents=True, exist_ok=True)
    (tmp_path / "hub" / "slide_65_odd_mix.dat").write_bytes(slide_payload)

    # 2. 中文冒号、中文括号及直接汉字邻接（UTF-8 与 UTF-16LE）
    _write_text(tmp_path, "hub/zh_colon.txt", f"启用唤醒词：{ww_env}=1\n")
    _write_text(tmp_path, "hub/zh_paren.txt", f"（{ww_en}=y）\n")
    _write_text(tmp_path, "hub/zh_direct.txt", f"开启{ww_env}=1生效\n")
    (tmp_path / "hub" / "zh_colon_utf16le.dat").write_bytes(
        f"启用唤醒词：{ww_env}=1\n".encode("utf-16-le")
    )

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r2_paths = {v.path for v in report.violations if v.rule_id == _RULE_R2}
    assert "docs/zh_safe.md" not in r2_paths
    assert {
        "hub/slide_65_odd_mix.dat",
        "hub/zh_colon.txt",
        "hub/zh_paren.txt",
        "hub/zh_direct.txt",
        "hub/zh_colon_utf16le.dat",
    }.issubset(r2_paths)


def test_blocks_extended_r2_r3_r4_build_env_and_doc_syntaxes(tmp_path: Path) -> None:
    """中危对抗：补齐 Makefile/os.environ/Dockerfile/无右值宏/跨行CMake 与 R3/R4 新语法。"""
    ww_en = "CONFIG_MUSE_" + "WAKEWORD_ENABLE"
    ww_env = "MUSE_" + "WAKEWORD"
    pem_name = "dev_signing_" + "key.pem"
    x_tag = "x" + "264"

    # 合法对照组：关闭值、#undef、注释掉的 #define、Markdown 中的 #define、安全签名与合法库
    _write_text(
        tmp_path,
        "clean/Makefile",
        f"{ww_env} := 0\n{ww_en} ?= n\n{ww_env} != 1\n",
    )
    _write_text(
        tmp_path,
        "clean/env.py",
        f'import os\nos.environ["{ww_env}"] = "0"\n',
    )
    _write_text(
        tmp_path,
        "clean/Dockerfile",
        f"FROM python:3.12\nENV {ww_env} 0\n# ENV {ww_env} 1\n",
    )
    _write_text(
        tmp_path,
        "clean/cfg.h",
        (
            f"#undef {ww_en}\n"
            f"// #define {ww_en}\n"
            f"/* #define {ww_env} */\n"
            f"#define {ww_en} 0\n"
            f"#define {ww_env} OFF\n"
            f"#define {ww_en} (FALSE)\n"
        ),
    )
    _write_text(
        tmp_path,
        "clean/CMakeLists.txt",
        (
            f"set({ww_env} # disable\n OFF)\n"
            'set(CONFIG_SECURE_BOOT_SIGNING_KEY "certs/botbod_release.pem")\n'
        ),
    )
    _write_text(
        tmp_path,
        "clean/cfg.yaml",
        'CONFIG_SECURE_BOOT_SIGNING_KEY: "certs/botbod_release.pem"\n',
    )
    _write_text(
        tmp_path,
        "docs/safe_macros.md",
        f"# 宏说明\n\n# define {ww_en}\n禁止使用 libvpx 以外的非授权链接。\n",
    )
    assert check_compliance.main(["--root", str(tmp_path)]) == 0

    # 1. R2 扩展工程启用语法
    _write_text(tmp_path, "bad_make_colon/Makefile", f"{ww_env} := 1\n")
    _write_text(tmp_path, "bad_make_qmark/Makefile", f"{ww_en} ?= y\n")
    _write_text(tmp_path, "bad_py/env.py", f'os.environ["{ww_env}"] = "1"\n')
    _write_text(tmp_path, "bad_c/include/cfg.h", f"#define {ww_en}\n")
    _write_text(tmp_path, "bad_c/include/comment.h", f"  # define {ww_env} // enable\n")
    _write_text(tmp_path, "bad_docker/Dockerfile", f"ENV {ww_env} 1\n")
    _write_text(
        tmp_path,
        "bad_cmake/CMakeLists.txt",
        f"set({ww_env} # enable\n ON)\n",
    )
    _write_text(
        tmp_path,
        "bad_cmake_opt/CMakeLists.txt",
        f'option({ww_en} # comment\n "enable" ON)\n',
    )

    # 2. R3 YAML 与 CMake 私钥绑定
    _write_text(
        tmp_path,
        "bad_r3/cfg.yaml",
        f"CONFIG_SECURE_BOOT_SIGNING_KEY: {pem_name}\n",
    )
    _write_text(
        tmp_path,
        "bad_r3/CMakeLists.txt",
        f'set(CONFIG_SECURE_BOOT_SIGNING_KEY "../{pem_name}")\n',
    )

    # 3. R4 Markdown 文档 -llib 链接形式
    _write_text(
        tmp_path,
        "docs/bad_build.md",
        f"# 构建说明\n\n```sh\nLDFLAGS=-llib{x_tag}\n```\n",
    )

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r2_paths = {v.path for v in report.violations if v.rule_id == _RULE_R2}
    r3_paths = {v.path for v in report.violations if v.rule_id == _RULE_R3}
    r4_paths = {v.path for v in report.violations if v.rule_id == _RULE_R4}

    assert r2_paths == {
        "bad_make_colon/Makefile",
        "bad_make_qmark/Makefile",
        "bad_py/env.py",
        "bad_c/include/cfg.h",
        "bad_c/include/comment.h",
        "bad_docker/Dockerfile",
        "bad_cmake/CMakeLists.txt",
        "bad_cmake_opt/CMakeLists.txt",
    }
    assert r3_paths == {
        "bad_r3/cfg.yaml",
        "bad_r3/CMakeLists.txt",
    }
    assert r4_paths == {
        "docs/bad_build.md",
    }


def test_dist_directory_not_exempt_and_native_esp32_audited(tmp_path: Path) -> None:
    """确认 firmware/assets/dist 纳入全量扫描不留盲区，且 firmware/botbod-esp32 接受独立审计。"""
    evil_avatar = "jolly" + "bot.gif"
    _write_text(tmp_path, f"firmware/assets/dist/{evil_avatar}", "forbidden")
    _write_text(
        tmp_path,
        "firmware/botbod-esp32/components/botbod_bbhd/CMakeLists.txt",
        "idf_component_register(SRCS src/empty.c)\n",
    )

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r1_paths = {v.path for v in report.violations if v.rule_id == _RULE_R1}
    assert f"firmware/assets/dist/{evil_avatar}" in r1_paths
    assert "firmware/botbod-esp32/sdkconfig.defaults" in r1_paths
    assert "firmware/botbod-esp32/components/botbod_bbhd/CMakeLists.txt" in r1_paths


def _write_valid_muse_gadget_manifest(base: Path) -> Path:
    """生成满足 ADR-0006 全部边界要求的最小合规 adapters/muse-gadget/manifest.json 夹具。"""
    api_default = "https://" + "api." + "muse.ai"
    noise_default = "hatch." + "metaaivm.com"
    manifest = {
        "schema_version": "1.0",
        "id": "muse-gadget",
        "display_name": "Meta MUSE",
        "version": "0.1.0",
        "maturity": "companion-sdk",
        "compatible_hub": ">=0.1.0,<0.2.0",
        "entrypoint": "botbod_adapter_muse_gadget:MuseGadgetAdapter",
        "capabilities": {
            "async_task": True,
            "realtime_voice": False,
            "outbound_mcp": True,
            "approval_native": True,
        },
        "config_schema": {
            "type": "object",
            "required": [],
            "properties": {
                "credentials_json": {"type": "string", "writeOnly": True},
                "access_token": {"type": "string", "writeOnly": True},
                "refresh_token": {"type": "string", "writeOnly": True},
                "sdk_token": {"type": "string", "writeOnly": True, "x_advanced": True},
                "api_url_v2": {"type": "string", "default": api_default, "x_advanced": True},
                "noise_host": {"type": "string", "default": noise_default, "x_advanced": True},
            },
            "additionalProperties": False,
        },
        "author": "BotBod Contributors",
        "license": "Apache-2.0",
    }
    return _write_text(
        base,
        "adapters/muse-gadget/manifest.json",
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
    )


def test_r5_allows_muse_gadget_configurable_default_endpoints(tmp_path: Path) -> None:
    """ADR-0006：隔离插件 adapters/muse-gadget/ 内的 2 个可配置官方默认端点应当合规放行。"""
    api_host = "api." + "muse.ai"
    noise_host = "hatch." + "metaaivm.com"
    _write_valid_muse_gadget_manifest(tmp_path)
    _write_text(
        tmp_path,
        "adapters/muse-gadget/src/botbod_adapter_muse_gadget/config.py",
        (
            f'DEFAULT_API_URL_V2 = "https://{api_host}"\n'
            f'DEFAULT_NOISE_HOST = "{noise_host}"\n'
        ),
    )
    _write_text(
        tmp_path,
        "adapters/muse-gadget/README.md",
        f"# Meta MUSE 插件\n\n默认账号端点：`https://{api_host}`，默认网关：`{noise_host}`。\n",
    )
    report = check_compliance.run_compliance_scan(tmp_path)
    assert report.passed, f"合法默认端点不应误报: {report.violations}"
    assert check_compliance.main(["--root", str(tmp_path)]) == 0


def test_r5_blocks_hardcoded_real_token_and_prefix_inside_muse_gadget(tmp_path: Path) -> None:
    """R5 真实令牌硬编码与短前缀在 adapters/muse-gadget/ 内依然 100% 零容忍拦截。"""
    _write_valid_muse_gadget_manifest(tmp_path)
    fake_token = _make_fake_proprietary_token()
    pfx = "mg" + "st_"

    _write_text(tmp_path, "adapters/muse-gadget/leak_py.py", f'TOKEN = "{fake_token}"\n')
    _write_text(tmp_path, "adapters/muse-gadget/leak_json.json", f'{{"token": "{fake_token}"}}\n')
    _write_text(tmp_path, "adapters/muse-gadget/leak_md.md", f"示例令牌：{fake_token}\n")
    _write_text(tmp_path, "adapters/muse-gadget/sticky.py", f'VAL = "x_{fake_token}"\n')
    utf16_target = tmp_path / "adapters/muse-gadget/utf16_leak.bin"
    utf16_target.write_bytes(f'TOKEN = "{fake_token}"\n'.encode("utf-16le"))
    _write_text(tmp_path, "adapters/muse-gadget/pfx_only.py", f'PREFIX = "{pfx}"\n')
    _write_text(tmp_path, "adapters/muse-gadget/README.md", f"# 说明\n\n短前缀 {pfx} 不可出现。\n")

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r5_paths = {v.path for v in report.violations if v.rule_id == _RULE_R5}
    assert "adapters/muse-gadget/manifest.json" not in r5_paths
    assert r5_paths == {
        "adapters/muse-gadget/leak_py.py",
        "adapters/muse-gadget/leak_json.json",
        "adapters/muse-gadget/leak_md.md",
        "adapters/muse-gadget/sticky.py",
        "adapters/muse-gadget/utf16_leak.bin",
        "adapters/muse-gadget/pfx_only.py",
        "adapters/muse-gadget/README.md",
    }


def test_r5_blocks_non_essential_proprietary_domains_inside_muse_gadget(tmp_path: Path) -> None:
    """adapters/muse-gadget/ 内仍严格拦截非必需历史专有域名。"""
    _write_valid_muse_gadget_manifest(tmp_path)
    gadgets_host = "gadgets." + "muse.ai"
    hatch_api_host = "hatch-api." + "meta.ai"

    _write_text(tmp_path, "adapters/muse-gadget/client.py", f'URL = "https://{gadgets_host}"\n')
    _write_text(tmp_path, "adapters/muse-gadget/extra.py", f'URL = "https://{hatch_api_host}"\n')
    _write_text(tmp_path, "adapters/muse-gadget/README.md", f"历史域名 {gadgets_host}\n")

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r5_paths = {v.path for v in report.violations if v.rule_id == _RULE_R5}
    assert r5_paths == {
        "adapters/muse-gadget/client.py",
        "adapters/muse-gadget/extra.py",
        "adapters/muse-gadget/README.md",
    }


def test_r5_blocks_muse_domains_leaking_to_core_southbound_firmware_and_other_adapters(
    tmp_path: Path,
) -> None:
    """严防 MUSE 默认端点向中枢核心、南向网关、固件、契约、前端及其他插件泄漏。"""
    api_host = "api." + "muse.ai"
    noise_host = "hatch." + "metaaivm.com"
    leaked_files = [
        ("hub/src/botbod_hub/core/hub_core.py", f'HOST = "{api_host}"\n'),
        ("hub/src/botbod_hub/gateways/bbp_lite/translator.py", f'HOST = "{noise_host}"\n'),
        ("firmware/botbod-esp32/main/app.c", f'const char *h = "{api_host}";\n'),
        ("companion/relay.py", f'HOST = "{noise_host}"\n'),
        ("spec/bbp-lite/v1/ext.json", f'{{"host": "{api_host}"}}\n'),
        ("web/console-app.js", f'const h = "{noise_host}";\n'),
        ("console-ui/src/pages/BotsPage.tsx", f'export const H = "{api_host}";\n'),
        ("adapters/grok-bot/adapter.py", f'HOST = "{noise_host}"\n'),
        ("adapters/local-companion/adapter.py", f'HOST = "{api_host}"\n'),
        ("adapters/meta-muse/client.py", f'HOST = "{api_host}"\n'),
    ]
    for rel, content in leaked_files:
        _write_text(tmp_path, rel, content)

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r5_paths = {v.path for v in report.violations if v.rule_id == _RULE_R5}
    assert r5_paths == {rel for rel, _ in leaked_files}


def test_r1_to_r4_and_symlinks_remain_strictly_enforced_inside_muse_gadget(
    tmp_path: Path,
) -> None:
    """R1～R4 与符号链接防穿透守卫在 adapters/muse-gadget/ 内零豁免、零后门。"""
    _write_valid_muse_gadget_manifest(tmp_path)
    evil_avatar = "jolly" + "bot.gif"
    ww_en = "CONFIG_MUSE_WAKEWORD_ENABLE"
    x_tag = "x" + "264"
    dev_pem = "dev_signing_" + "key.pem"

    _write_text(tmp_path, f"adapters/muse-gadget/{evil_avatar}", "bad avatar")
    _write_text(tmp_path, "adapters/muse-gadget/sdkconfig.defaults", f"{ww_en}=y\n")
    _write_text(tmp_path, f"adapters/muse-gadget/{dev_pem}", "-----BEGIN PRIVATE KEY-----\n")
    _write_text(tmp_path, "adapters/muse-gadget/Makefile", f"LDFLAGS += -l{x_tag}\n")

    ext_dir = tmp_path.parent / f"ext_sym_target_{tmp_path.name}"
    ext_dir.mkdir(exist_ok=True)
    sym_link = tmp_path / "adapters/muse-gadget/linked_ext"
    sym_link.symlink_to(ext_dir)
    try:
        report = check_compliance.run_compliance_scan(tmp_path)
    finally:
        if sym_link.is_symlink():
            sym_link.unlink()
        if ext_dir.exists():
            ext_dir.rmdir()

    assert not report.passed
    rules = {v.rule_id for v in report.violations}
    assert _RULE_R1 in rules
    assert _RULE_R2 in rules
    assert _RULE_R3 in rules
    assert _RULE_R4 in rules
    assert _RULE_SYMLINK in rules
    assert _RULE_R5 not in rules


def test_r5_enforces_muse_gadget_manifest_maturity_and_configurable_endpoints(
    tmp_path: Path,
) -> None:
    """校验 adapters/muse-gadget/manifest.json 故障闭锁结构门禁（稳定退出码 1）。"""
    # 1. maturity 越级（native / experimental）
    for bad_maturity in ("native", "experimental"):
        case_dir = tmp_path / f"case_mat_{bad_maturity}"
        manifest_path = _write_valid_muse_gadget_manifest(case_dir)
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        data["maturity"] = bad_maturity
        manifest_path.write_text(json.dumps(data), encoding="utf-8")
        assert check_compliance.main(["--root", str(case_dir)]) == 1
        report = check_compliance.run_compliance_scan(case_dir)
        assert not report.passed
        assert any(
            v.rule_id == _RULE_R5 and v.path == "adapters/muse-gadget/manifest.json"
            for v in report.violations
        )

    # 2. 缺少可覆写端点字段 api_url_v2 或 noise_host，或以 const/readOnly/单值枚举锁死
    for missing_ep in ("api_url_v2", "noise_host"):
        case_dir = tmp_path / f"case_ep_{missing_ep}"
        manifest_path = _write_valid_muse_gadget_manifest(case_dir)
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        del data["config_schema"]["properties"][missing_ep]
        manifest_path.write_text(json.dumps(data), encoding="utf-8")
        assert check_compliance.main(["--root", str(case_dir)]) == 1
        report = check_compliance.run_compliance_scan(case_dir)
        assert any(v.rule_id == _RULE_R5 for v in report.violations)

    for lock_name, lock_patch in (
        ("const", {"const": "https://" + "api." + "muse.ai"}),
        ("readonly", {"readOnly": True}),
        ("enum", {"enum": ["https://" + "api." + "muse.ai"]}),
    ):
        case_dir = tmp_path / f"case_lock_{lock_name}"
        manifest_path = _write_valid_muse_gadget_manifest(case_dir)
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        data["config_schema"]["properties"]["api_url_v2"].update(lock_patch)
        manifest_path.write_text(json.dumps(data), encoding="utf-8")
        assert check_compliance.main(["--root", str(case_dir)]) == 1
        report = check_compliance.run_compliance_scan(case_dir)
        assert any(v.rule_id == _RULE_R5 for v in report.violations)

    # 2b. id 被篡改
    case_id = tmp_path / "case_bad_id"
    manifest_path = _write_valid_muse_gadget_manifest(case_id)
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["id"] = "other-bot"
    manifest_path.write_text(json.dumps(data), encoding="utf-8")
    assert check_compliance.main(["--root", str(case_id)]) == 1

    # 3. 令牌字段缺少 writeOnly: true
    for secret_key in ("access_token", "refresh_token", "credentials_json"):
        case_dir = tmp_path / f"case_wo_{secret_key}"
        manifest_path = _write_valid_muse_gadget_manifest(case_dir)
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        data["config_schema"]["properties"][secret_key].pop("writeOnly", None)
        manifest_path.write_text(json.dumps(data), encoding="utf-8")
        assert check_compliance.main(["--root", str(case_dir)]) == 1
        report = check_compliance.run_compliance_scan(case_dir)
        assert any(v.rule_id == _RULE_R5 for v in report.violations)

    # 4. 损坏 JSON 或顶层 JSON 数组（严禁崩溃返 2）
    for name, raw in (("broken", "{not-json"), ("array", "[]")):
        case_dir = tmp_path / f"case_json_{name}"
        _write_text(case_dir, "adapters/muse-gadget/manifest.json", raw)
        assert check_compliance.main(["--root", str(case_dir)]) == 1
        report = check_compliance.run_compliance_scan(case_dir)
        assert any(
            v.rule_id == _RULE_R5 and v.path == "adapters/muse-gadget/manifest.json"
            for v in report.violations
        )

    # 5. manifest.json 为符号链接
    case_sym = tmp_path / "case_manifest_symlink"
    (case_sym / "adapters/muse-gadget").mkdir(parents=True)
    target_manifest = tmp_path / "real_manifest.json"
    target_manifest.write_text("{}", encoding="utf-8")
    (case_sym / "adapters/muse-gadget/manifest.json").symlink_to(target_manifest)
    assert check_compliance.main(["--root", str(case_sym)]) == 1
    report = check_compliance.run_compliance_scan(case_sym)
    assert any(
        v.rule_id == _RULE_R5 and v.path == "adapters/muse-gadget/manifest.json"
        for v in report.violations
    )


def test_r5_rejects_path_prefix_spoofing_like_muse_gadget_evil(tmp_path: Path) -> None:
    """精确校验路径段全等，防 adapters/muse-gadget-evil 等前缀伪造绕过。"""
    api_host = "api." + "muse.ai"
    _write_text(tmp_path, "adapters/muse-gadget-evil/client.py", f'API = "https://{api_host}"\n')
    _write_text(tmp_path, "adapters/muse-gadget2/client.py", f'API = "https://{api_host}"\n')

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    r5_paths = {v.path for v in report.violations if v.rule_id == _RULE_R5}
    assert r5_paths == {
        "adapters/muse-gadget-evil/client.py",
        "adapters/muse-gadget2/client.py",
    }


def test_large_file_fast_filter_catches_interleaved_null_byte_smuggling(tmp_path: Path) -> None:
    """超过 256 KiB 的未知扩展名大文件内穿插非均匀空字节时，快筛绝不漏放 R2/R4 违规。"""
    pad = b"safe_ascii_payload_line\n" * 12000  # ~288 KiB > 256 KiB 快筛阈值
    codec_smuggled = b"x\x00264\n"
    (tmp_path / "hub").mkdir(parents=True, exist_ok=True)
    (tmp_path / "hub" / "large_smuggled.dat").write_bytes(pad + codec_smuggled)

    report = check_compliance.run_compliance_scan(tmp_path)
    assert not report.passed
    assert any(
        v.rule_id == _RULE_R4 and v.path == "hub/large_smuggled.dat" for v in report.violations
    )




