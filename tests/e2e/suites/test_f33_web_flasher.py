"""特性 F33 端到端黑盒测试套件（定制网页烧录与配置台）。

覆盖 TEST_INFRA.md 第 5/6 章：
- F33 第 1 层（TC-F33-L1-01 .. TC-F33-L1-05）；
- F33 第 2 层（TC-F33-L2-01 .. TC-F33-L2-07）。
严禁导入 botbod_hub / adapters.*，严禁在源码中出现 R1–R5 禁忌明文。
"""

from __future__ import annotations

import json
import re
import struct
import subprocess
from pathlib import Path

import httpx
import pytest

from tests.e2e.drivers.cli_and_web_driver import CliAndWebDriver, StaticWebServer


def _write_and_run_node_test(
    cli_driver: CliAndWebDriver,
    repo_root: Path,
    tmp_path: Path,
    name: str,
    js_body: str,
) -> None:
    """在 tmp_path 生成导入 web/*.js 的独立 ES 模块测试文件并通过 node --test 执行。"""
    web_uri = (repo_root / "web").resolve().as_uri()
    test_file = tmp_path / f"{name}.test.mjs"
    rendered = js_body.replace("__WEB_URI__", web_uri)
    test_file.write_text(rendered, encoding="utf-8")

    res = cli_driver.run_node_test([test_file], cwd=repo_root)
    assert res.returncode == 0, (
        f"Node 离线测试 {name} 失败（退出码 {res.returncode}）:\n"
        f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    )


_VIRTUAL_SERIAL_HELPER_JS = r"""
function makeVirtualSerialPort({
  responder,
  failOpen = false,
} = {}) {
  const rxQueue = [];
  const waiters = [];
  const writtenChunks = [];
  let closed = false;
  let opened = false;
  let signals = null;
  const decoder = new TextDecoder();
  let rxLineBuf = "";

  const pushOutput = (str) => {
    const bytes = new TextEncoder().encode(str);
    if (waiters.length > 0) {
      const resolve = waiters.shift();
      resolve({ value: bytes, done: false });
    } else {
      rxQueue.push(bytes);
    }
  };

  return {
    writtenChunks,
    get opened() { return opened; },
    get signals() { return signals; },
    get writtenText() {
      return writtenChunks.map((c) => decoder.decode(c)).join("");
    },
    pushLine(line) {
      pushOutput(line + "\n");
    },
    readable: {
      getReader() {
        return {
          async read() {
            if (rxQueue.length > 0) {
              return { value: rxQueue.shift(), done: false };
            }
            if (closed) {
              return { value: undefined, done: true };
            }
            return new Promise((resolve) => waiters.push(resolve));
          },
          async cancel() {
            closed = true;
            while (waiters.length > 0) {
              waiters.shift()({ value: undefined, done: true });
            }
          },
          releaseLock() {},
        };
      },
    },
    writable: {
      getWriter() {
        return {
          async write(chunk) {
            writtenChunks.push(chunk);
            rxLineBuf += decoder.decode(chunk, { stream: true });
            let nl;
            while ((nl = rxLineBuf.indexOf("\n")) >= 0) {
              const line = rxLineBuf.slice(0, nl).trim();
              rxLineBuf = rxLineBuf.slice(nl + 1);
              if (line && responder) {
                const replies = responder(line);
                if (Array.isArray(replies)) {
                  for (const r of replies) pushOutput(r + "\n");
                }
              }
            }
          },
          releaseLock() {},
        };
      },
    },
    async open() {
      if (failOpen) throw new Error("port busy");
      opened = true;
      closed = false;
    },
    async setSignals(sig) {
      signals = sig;
    },
    async close() {
      closed = true;
      while (waiters.length > 0) {
        waiters.shift()({ value: undefined, done: true });
      }
    },
  };
}
"""


# ==============================================================================
# F33：定制网页烧录与配置台（第 1 层 5 条 + 第 2 层 7 条）
# ==============================================================================


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_f33_l1_01_static_assets_and_nvs_preserving_manifest(
    repo_root: Path,
    venv_python: Path,
    cli_driver: CliAndWebDriver,
    tmp_path: Path,
) -> None:
    """TC-F33-L1-01：静态 HTTP 服务返回 200，且生成的分段 manifest 跳过 NVS 保留区。"""
    web_dir = repo_root / "web"
    with StaticWebServer(web_dir) as srv:
        with httpx.Client(trust_env=False) as client:
            for rel in (
                "index.html",
                "boards.json",
                "i18n.js",
                "manifest-validator.js",
                "botbod-provisioning.js",
                "device-settings.js",
                "flasher-hooks.js",
                "flasher-core.js",
            ):
                resp = client.get(srv.url_for(rel))
                assert resp.status_code == 200, f"{rel} 静态资源请求失败"
                if rel == "boards.json":
                    boards = resp.json()
                    assert isinstance(boards, list) and len(boards) >= 24
                    assert boards[0]["board"] == "botbod-waveshare-s3-175c"
                    legacy_prefix = "mu" + "se-"
                    for b in boards:
                        assert not str(b.get("board", "")).startswith(legacy_prefix)

    # 在 tmp_path 构造模拟 ESP-IDF 构建目录并运行 make_manifest.py
    build_dir = tmp_path / "idf_build"
    (build_dir / "bootloader").mkdir(parents=True)
    (build_dir / "partition_table").mkdir(parents=True)
    (build_dir / "bootloader" / "bootloader.bin").write_bytes(b"\xe9\x00" * 64)

    # 构造合规 ESP-IDF 二进制分区表（NVS: 0x9000..0xf000, app: 0x20000..0x220000）
    pt_entries = bytearray()
    pt_entries += struct.pack("<HBBII16sI", 0x50AA, 0x01, 0x02, 0x9000, 0x6000, b"nvs", 0)
    pt_entries += struct.pack("<HBBII16sI", 0x50AA, 0x00, 0x10, 0x20000, 0x200000, b"factory", 0)
    pt_entries += b"\xff" * 32
    (build_dir / "partition_table" / "partition-table.bin").write_bytes(bytes(pt_entries))

    # 构造含 esp_app_desc_t 头部与版本号的模拟应用镜像
    app_img = bytearray(128)
    app_img[0] = 0xE9
    struct.pack_into("<I", app_img, 32, 0xABCD5432)
    app_img[48 : 48 + 5] = b"0.1.0"
    (build_dir / "app.bin").write_bytes(bytes(app_img))
    (build_dir / "ota_data_initial.bin").write_bytes(b"\xff" * 64)

    flasher_args = {
        "write_flash_args": ["--flash_mode", "dio", "--flash_size", "16MB"],
        "extra_esptool_args": {"chip": "esp32s3"},
        "app": {"file": "app.bin"},
        "partition-table": {"file": "partition_table/partition-table.bin"},
        "flash_files": {
            "0x0": "bootloader/bootloader.bin",
            "0x8000": "partition_table/partition-table.bin",
            "0x10000": "ota_data_initial.bin",
            "0x20000": "app.bin",
        },
        "flash_settings": {"flash_size": "16MB"},
    }
    (build_dir / "flasher_args.json").write_text(json.dumps(flasher_args), encoding="utf-8")

    out_dir = tmp_path / "dist"
    proc = subprocess.run(
        [
            str(venv_python),
            str(web_dir / "make_manifest.py"),
            str(build_dir),
            str(out_dir),
            "devkit",
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    manifest_path = out_dir / "manifest.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    errors = cli_driver.validate_nvs_manifest(manifest, nvs_offset=0x9000, nvs_size=0x5000)
    assert errors == [], f"生成的清单应当保留 NVS 且零告警: {errors}"
    assert manifest.get("new_install_improv_wait_time") == 0


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_f33_l1_02_botbod_token_serial_provisioning_and_redacted_log(
    repo_root: Path, cli_driver: CliAndWebDriver, tmp_path: Path
) -> None:
    """TC-F33-L1-02：虚拟串口下发合法 BotBod 令牌并生成脱敏会话日志。"""
    js = _VIRTUAL_SERIAL_HELPER_JS + r"""
import test from "node:test";
import assert from "node:assert/strict";
import { sendProvisioning } from "__WEB_URI__/botbod-provisioning.js";
import { createSessionLog } from "__WEB_URI__/flasher-core.js";

test("BotBod 令牌下发与日志脱敏", async () => {
  const token = "bbsdk_test_token_0123456789abcdef";
  const hubUrl = "https://hub.botbod.invalid";
  const port = makeVirtualSerialPort({
    responder(line) {
      if (line.startsWith(">botbod_hub=")) return ["@botbod_hub ok"];
      if (line.startsWith(">botbod_token=")) return ["@botbod_token ok"];
      return [];
    },
  });

  await sendProvisioning(
    port,
    { hubUrl, token },
    { timeoutMs: 2000, retryMs: 100, bootWaitMs: 5 },
  );

  assert.ok(port.writtenText.includes(`>botbod_hub=${hubUrl}`));
  assert.ok(port.writtenText.includes(`>botbod_token=${token}`));
  assert.equal(port.signals.dataTerminalReady, false);
  assert.equal(port.signals.requestToSend, false);

  const log = createSessionLog();
  log.add("serial", `write >botbod_token=${token}`);
  const dumped = log.text();
  assert.equal(dumped.includes(token), false);
  assert.match(dumped, /<redacted: \d+ chars, sha256 [0-9a-f]{8}>/);
});
"""
    _write_and_run_node_test(cli_driver, repo_root, tmp_path, "f33_l1_02", js)


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_f33_l1_03_i18n_zh_en_ja_key_and_placeholder_symmetry(
    repo_root: Path, cli_driver: CliAndWebDriver, tmp_path: Path
) -> None:
    """TC-F33-L1-03：中英日三语词条键集、{param} 占位符及 index.html 绑定 100% 对等。"""
    html_text = (repo_root / "web" / "index.html").read_text(encoding="utf-8")
    data_keys = set(re.findall(r'data-i18n="([^"]+)"', html_text))
    label_keys = set(re.findall(r'data-i18n-label="([^"]+)"', html_text))
    html_keys = sorted(data_keys | label_keys)
    assert len(html_keys) > 0

    js = f"""
import test from "node:test";
import assert from "node:assert/strict";
import {{ LANGUAGES, STRINGS, hasString }} from "__WEB_URI__/i18n.js";

const HTML_KEYS = {json.dumps(html_keys)};

const placeholders = (text) =>
  [...new Set([...text.matchAll(/\\{{(\\w+)\\}}/g)].map((m) => m[1]))].sort();

test("三语键集与占位符完全对称", () => {{
  assert.deepEqual([...LANGUAGES].sort(), ["en", "ja", "zh-CN"]);
  const enKeys = Object.keys(STRINGS.en).sort();
  for (const lang of LANGUAGES) {{
    assert.deepEqual(Object.keys(STRINGS[lang]).sort(), enKeys);
    const allowEmpty = new Set(["footer.built.after", "install.dialogLanguage"]);
    for (const key of enKeys) {{
      assert.equal(typeof STRINGS[lang][key], "string", `${{lang}}:${{key}} 必须为字符串`);
      if (!allowEmpty.has(key)) {{
        assert.ok(STRINGS[lang][key].length > 0, `${{lang}}:${{key}} 不能为空`);
      }}
      assert.deepEqual(
        placeholders(STRINGS[lang][key]),
        placeholders(STRINGS.en[key]),
        `${{lang}}:${{key}} 占位符不一致`,
      );
    }}
  }}
  for (const key of HTML_KEYS) {{
    assert.ok(hasString(key), `index.html 引用了缺失词条: ${{key}}`);
  }}
}});
"""
    _write_and_run_node_test(cli_driver, repo_root, tmp_path, "f33_l1_03", js)


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_f33_l1_04_five_hardware_settings_read_write_roundtrip(
    repo_root: Path, cli_driver: CliAndWebDriver, tmp_path: Path
) -> None:
    """TC-F33-L1-04：虚拟串口读写 @status 并完成五项白名单硬件参数设置与回读。"""
    js = _VIRTUAL_SERIAL_HELPER_JS + r"""
import test from "node:test";
import assert from "node:assert/strict";
import { DeviceSettingsSession, statusRows } from "__WEB_URI__/device-settings.js";

test("五项串口硬件参数读写闭环", async () => {
  const deviceState = {
    brightness: 60,
    sleep: 120,
    volume: 50,
    speaker: true,
    mic_gain: 18,
  };

  const port = makeVirtualSerialPort({
    responder(line) {
      if (line === ">status") {
        return [`@status ${JSON.stringify({ board: "devkit", device: deviceState })}`];
      }
      if (line.startsWith(">")) {
        const body = line.slice(1);
        const eq = body.indexOf("=");
        const k = body.slice(0, eq);
        const v = body.slice(eq + 1);
        if (k === "speaker") {
          deviceState.speaker = v === "1";
        } else {
          deviceState[k] = Number(v);
        }
        return [`cmd ${body} -> ok`];
      }
      return [];
    },
  });

  const session = new DeviceSettingsSession(port, { timeout: 1500 });
  const initial = await session.connect({ readyTimeout: 2000 });
  const rows = statusRows(initial);
  assert.ok(rows.length >= 6);

  await session.set("brightness", 10);
  await session.set("sleep", 3600);
  await session.set("volume", 85);
  await session.set("speaker", false);
  await session.set("mic_gain", 24);

  assert.deepEqual(deviceState, {
    brightness: 10,
    sleep: 3600,
    volume: 85,
    speaker: false,
    mic_gain: 24,
  });
  await session.close();
});
"""
    _write_and_run_node_test(cli_driver, repo_root, tmp_path, "f33_l1_04", js)


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_f33_l1_05_version_consistency_and_abort_messages(
    repo_root: Path, cli_driver: CliAndWebDriver, tmp_path: Path
) -> None:
    """TC-F33-L1-05：@version 一致性校验与写前取消、写前失败、擦除后中断差异提示。"""
    js = _VIRTUAL_SERIAL_HELPER_JS + r"""
import test from "node:test";
import assert from "node:assert/strict";
import { readGadgetVersion } from "__WEB_URI__/version-read.js";
import { versionsMatch, stopMessage } from "__WEB_URI__/flasher-core.js";
import { setLanguage, render } from "__WEB_URI__/i18n.js";

test("版本一致性回读与中止提示分级", async () => {
  setLanguage("zh-CN");
  const port = makeVirtualSerialPort({
    responder(line) {
      if (line === ">version") return ["@version 0.1.0+g1234567"];
      return [];
    },
  });

  const result = await readGadgetVersion(port, {
    timeoutMs: 1500,
    firstAskMs: 10,
    askEveryMs: 200,
  });
  assert.equal(result?.version, "0.1.0+g1234567");
  assert.equal(versionsMatch("0.1.0+g1234567", result.version), true);

  const mCancelled = render(stopMessage({ cancelled: true }));
  const mPreWrite = render(stopMessage({ erased: false, writeStarted: false }));
  const mErased = render(stopMessage({ erased: true, writeStarted: false }));
  const mPartial = render(stopMessage({ erased: true, writeStarted: true }));

  assert.equal(new Set([mCancelled, mPreWrite, mErased, mPartial]).size, 4);
});
"""
    _write_and_run_node_test(cli_driver, repo_root, tmp_path, "f33_l1_05", js)


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_f33_l2_01_flash_smaller_than_min_flash_bytes_blocked(
    repo_root: Path, cli_driver: CliAndWebDriver, tmp_path: Path
) -> None:
    """TC-F33-L2-01：虚拟设备仅 4 MB Flash 而清单要求 8 MB 时，在擦写前硬拦截。"""
    js = r"""
import test from "node:test";
import assert from "node:assert/strict";
import { installFlasherHooks } from "__WEB_URI__/flasher-hooks.js";

test("4MB 设备烧录 8MB 固件前硬拦截", async () => {
  globalThis.window = {};
  Object.defineProperty(globalThis, "navigator", {
    value: {
      serial: {
        async requestPort() { return {}; },
      },
    },
    configurable: true,
  });
  let erased = false;
  let written = false;

  installFlasherHooks({
    getSelection: () => ({ minFlashBytes: 8 * 1024 * 1024, usb: null }),
  });

  globalThis.window.esploader = {
    DETECTED_FLASH_SIZES: { 0x16: "4MB" },
    flashSizeBytes: (s) => (s === "4MB" ? 4 * 1024 * 1024 : 0),
    async readFlashId() { return 0x1640ef; },
    async eraseFlash() { erased = true; },
    async writeFlash() { written = true; },
  };

  await globalThis.window.esploader.eraseFlash();
  assert.equal(erased, false);

  await assert.rejects(
    () => globalThis.window.esploader.writeFlash({}),
    (err) => err?.i18n?.key === "flash.tooSmall",
  );
  assert.equal(written, false);
});
"""
    _write_and_run_node_test(cli_driver, repo_root, tmp_path, "f33_l2_01", js)


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_f33_l2_02_reject_invalid_tokens_and_allow_botbod_tokens(
    repo_root: Path, cli_driver: CliAndWebDriver, tmp_path: Path
) -> None:
    """TC-F33-L2-02：拒绝空串/含换行非法令牌，同时放行合法 BotBod 自主令牌。"""
    legacy_pfx = "mg" + "st_"
    legacy_token = legacy_pfx + ("A" * 43)
    js = f"""
import test from "node:test";
import assert from "node:assert/strict";
import {{ isBotBodToken, validateHubUrl }} from "__WEB_URI__/botbod-provisioning.js";

test("令牌与中枢地址格式严格校验", () => {{
  assert.equal(isBotBodToken("bbsdk_valid_token_0123456789"), true);
  assert.equal(isBotBodToken(""), false);
  assert.equal(isBotBodToken("bbsdk_bad\\nline"), false);
  assert.equal(isBotBodToken("bbsdk_bad space"), false);
  assert.equal(isBotBodToken({json.dumps(legacy_token)}), false);

  assert.equal(validateHubUrl("http://127.0.0.1:8080"), true);
  assert.equal(validateHubUrl("https://hub.botbod.invalid"), true);
  assert.equal(validateHubUrl("ftp://hub.botbod.invalid"), false);
  assert.equal(validateHubUrl("https://user:pass@hub.botbod.invalid"), false);
  assert.equal(validateHubUrl("https://bad\\nhost"), false);
}});
"""
    _write_and_run_node_test(cli_driver, repo_root, tmp_path, "f33_l2_02", js)


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_f33_l2_03_out_of_range_settings_and_forbidden_keys_blocked(
    repo_root: Path, cli_driver: CliAndWebDriver, tmp_path: Path
) -> None:
    """TC-F33-L2-03：拦截 brightness=9/105、sleep=-1、mic_gain=50 与禁止键 wifi_ssid。"""
    js = _VIRTUAL_SERIAL_HELPER_JS + r"""
import test from "node:test";
import assert from "node:assert/strict";
import { DeviceSettingsSession, DeviceSettingsError } from "__WEB_URI__/device-settings.js";

test("越界参数与禁止键写串口前全部拦截", async () => {
  const port = makeVirtualSerialPort({
    responder(line) {
      if (line === ">status") {
        return [`@status ${JSON.stringify({
          board: "devkit",
          device: { brightness: 50, sleep: 60, volume: 70, speaker: true, mic_gain: 10 },
        })}`];
      }
      return [];
    },
  });

  const session = new DeviceSettingsSession(port, { timeout: 1000 });
  await session.connect({ readyTimeout: 1500 });
  const beforeWrites = port.writtenChunks.length;

  for (const [k, v, code] of [
    ["brightness", 9, "VALUE"],
    ["brightness", 105, "VALUE"],
    ["sleep", -1, "VALUE"],
    ["mic_gain", 50, "VALUE"],
    ["wifi_ssid", "evil", "KEY"],
    ["__proto__", 1, "KEY"],
  ]) {
    assert.throws(
      () => session.set(k, v),
      (err) => err instanceof DeviceSettingsError && err.code === code,
    );
  }
  assert.equal(port.writtenChunks.length, beforeWrites);
  await session.close();
});
"""
    _write_and_run_node_test(cli_driver, repo_root, tmp_path, "f33_l2_03", js)


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_f33_l2_04_version_mismatch_never_reports_success(
    repo_root: Path, cli_driver: CliAndWebDriver, tmp_path: Path
) -> None:
    """TC-F33-L2-04：烧录后回读 @version 与预期不一致时严禁报安装成功。"""
    js = _VIRTUAL_SERIAL_HELPER_JS + r"""
import test from "node:test";
import assert from "node:assert/strict";
import { readGadgetVersion } from "__WEB_URI__/version-read.js";
import { versionsMatch } from "__WEB_URI__/flasher-core.js";

test("回读版本不一致返回不匹配", async () => {
  const port = makeVirtualSerialPort({
    responder(line) {
      if (line === ">version") return ["@version 0.0.1-stale"];
      return [];
    },
  });
  const reported = await readGadgetVersion(port, {
    timeoutMs: 1000,
    firstAskMs: 10,
    askEveryMs: 100,
  });
  assert.equal(reported?.version, "0.0.1-stale");
  assert.equal(versionsMatch("0.2.0", reported.version), false);
  assert.equal(versionsMatch("0.2.0", null), false);
});
"""
    _write_and_run_node_test(cli_driver, repo_root, tmp_path, "f33_l2_04", js)


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_f33_l2_05_log_redaction_and_xss_plaintext_rendering(
    repo_root: Path, cli_driver: CliAndWebDriver, tmp_path: Path
) -> None:
    """TC-F33-L2-05：日志全量脱敏且 <script> 负载仅按纯文本渲染，源码零危险 DOM 槽。"""
    web_dir = repo_root / "web"
    for js_file in sorted(web_dir.glob("*.js")):
        text = js_file.read_text(encoding="utf-8")
        for forbidden in (
            "innerHTML",
            "insertAdjacentHTML",
            "outerHTML",
            "document.write",
            "eval(",
        ):
            assert forbidden not in text, f"{js_file.name} 违规使用 {forbidden}"

    js = r"""
import test from "node:test";
import assert from "node:assert/strict";
import { redactText } from "__WEB_URI__/flasher-core.js";
import { renderRich } from "__WEB_URI__/i18n.js";

test("日志脱敏与 XSS 纯文本防御", () => {
  const secretToken = "bbsdk_secret_token_9876543210abcdef";
  const redacted = redactText(
    `Authorization: Bearer ${secretToken} >botbod_token=${secretToken}`,
  );
  assert.equal(redacted.includes(secretToken), false);
  assert.match(redacted, /<redacted:/);

  const createdTags = [];
  const children = [];
  const mockEl = {
    ownerDocument: {
      createTextNode: (t) => ({ nodeType: 3, textContent: t }),
      createElement: (tag) => {
        createdTags.push(tag);
        return { nodeType: 1, tagName: tag, textContent: "" };
      },
    },
    replaceChildren(...nodes) {
      children.splice(0, children.length, ...nodes);
    },
  };

  renderRich(mockEl, "<script>alert(1)</script> **safe** `code`");
  assert.equal(createdTags.includes("script"), false);
  assert.equal(children[0].nodeType, 3);
  assert.equal(children[0].textContent, "<script>alert(1)</script> ");
});
"""
    _write_and_run_node_test(cli_driver, repo_root, tmp_path, "f33_l2_05", js)


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_f33_l2_06_invalid_boolean_setting_type_rejected(
    repo_root: Path, cli_driver: CliAndWebDriver, tmp_path: Path
) -> None:
    """TC-F33-L2-06：向 speaker 提交字符串 \"true\" 或整型 1 等非法布尔类型在写前拒绝。"""
    js = r"""
import test from "node:test";
import assert from "node:assert/strict";
import { validateSetting, DeviceSettingsError } from "__WEB_URI__/device-settings.js";

test("非法布尔类型精确拦截", () => {
  assert.equal(validateSetting("speaker", true), 1);
  assert.equal(validateSetting("speaker", false), 0);

  for (const badVal of ["true", "false", 1, 0, null]) {
    assert.throws(
      () => validateSetting("speaker", badVal),
      (err) => err instanceof DeviceSettingsError && err.code === "VALUE",
    );
  }
});
"""
    _write_and_run_node_test(cli_driver, repo_root, tmp_path, "f33_l2_06", js)


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_f33_l2_07_merged_image_and_nvs_overlap_hard_blocked(
    repo_root: Path, cli_driver: CliAndWebDriver, tmp_path: Path
) -> None:
    """TC-F33-L2-07：合并全片镜像及与 NVS 分区重叠的清单在 Python 与 JS 双重校验均硬拦截。"""
    merged_single = {
        "new_install_improv_wait_time": 0,
        "builds": [
            {
                "chipFamily": "ESP32-S3",
                "parts": [{"path": "merged-firmware.bin", "offset": 0x0}],
            }
        ],
    }
    nvs_overlap = {
        "new_install_improv_wait_time": 0,
        "builds": [
            {
                "chipFamily": "ESP32-S3",
                "parts": [
                    {"path": "bootloader.bin", "offset": 0x0, "size": 0x8000},
                    {"path": "nvs_evil.bin", "offset": 0xA000, "size": 0x2000},
                    {"path": "app.bin", "offset": 0x20000, "size": 0x100000},
                ],
            }
        ],
    }
    assert len(cli_driver.validate_nvs_manifest(merged_single)) > 0
    assert len(cli_driver.validate_nvs_manifest(nvs_overlap)) > 0

    js = f"""
import test from "node:test";
import assert from "node:assert/strict";
import {{ validateManifest }} from "__WEB_URI__/manifest-validator.js";

test("JS 校验器拦截单全片镜像与 NVS 重叠", () => {{
  assert.throws(() => validateManifest({json.dumps(merged_single)}));
  assert.throws(() => validateManifest({json.dumps(nvs_overlap)}));
}});
"""
    _write_and_run_node_test(cli_driver, repo_root, tmp_path, "f33_l2_07", js)
