// Flash 容量硬拦截、读取异常重试与未知容量放行单元测试

import assert from "node:assert/strict";
import test from "node:test";

const { installFlasherHooks } = await import(new URL("../flasher-hooks.js", import.meta.url));
const MB = 1024 * 1024;

function fixture({ minFlashBytes = 4 * MB, size = MB, failures = 0 } = {}) {
  const calls = { reads: 0, erases: [], writes: [], installed: [] };
  const port = {};
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { serial: { requestPort: async () => port } },
  });
  globalThis.window = {};
  installFlasherHooks({
    getSelection: () => ({ usb: null, minFlashBytes }),
    onInstalled: (installedPort) => calls.installed.push(installedPort),
  });
  const loader = {
    DETECTED_FLASH_SIZES: { 0x14: "1MB" },
    async readFlashId() {
      calls.reads++;
      if (calls.reads <= failures) throw new Error("chip ID read failed");
      return 0x140000;
    },
    flashSizeBytes: () => size,
    async eraseFlash(...args) { calls.erases.push(args); },
    async writeFlash(options) { calls.writes.push(options); },
  };
  window.esploader = loader;
  return { calls, loader, port };
}

for (const retry of ["eraseFlash", "writeFlash"]) {
  test(`读取 Flash 容量失败后不缓存，在 ${retry} 前会重新探测`, async () => {
    const { calls, loader } = fixture({ failures: 1 });
    await assert.rejects(loader.eraseFlash(), /chip ID read failed/);
    if (retry === "writeFlash") {
      await assert.rejects(loader.writeFlash({}), /needs 4 MB.*has 1 MB/);
    } else {
      await loader.eraseFlash();
    }
    assert.equal(calls.reads, 2);
    assert.deepEqual(calls.erases, []);
    assert.deepEqual(calls.writes, []);
    assert.deepEqual(calls.installed, []);
  });
}

test("持续读取 Flash ID 失败时绝不放行擦除或写入", async () => {
  const { calls, loader } = fixture({ failures: Infinity });
  await assert.rejects(loader.eraseFlash(), /chip ID read failed/);
  await assert.rejects(loader.writeFlash({}), /chip ID read failed/);
  assert.equal(calls.reads, 2);
  assert.deepEqual(calls.erases, []);
  assert.deepEqual(calls.writes, []);
});

test("首次读取失败后若实机容量达标可在重试写入时恢复通过", async () => {
  const { calls, loader } = fixture({ failures: 1, size: 4 * MB });
  await assert.rejects(loader.writeFlash({}), /chip ID read failed/);
  const options = { fileArray: [] };
  await loader.writeFlash(options);
  assert.equal(calls.reads, 2);
  assert.deepEqual(calls.writes, [options]);
});

test("容量校验通过后会缓存结果并完整透传擦写参数与安装回调", async () => {
  const { calls, loader, port } = fixture({ size: 4 * MB });
  await navigator.serial.requestPort();
  await loader.eraseFlash("erase argument");
  const options = { fileArray: [] };
  await loader.writeFlash(options);
  assert.equal(calls.reads, 1);
  assert.deepEqual(calls.erases, [["erase argument"]]);
  assert.deepEqual(calls.writes, [options]);
  assert.deepEqual(calls.installed, [port]);
});

test("4 MB 实机对接 8 MB 清单在 eraseFlash 跳过且 writeFlash 抛错硬拦截", async () => {
  const { calls, loader } = fixture({ minFlashBytes: 8 * MB, size: 4 * MB });
  await loader.eraseFlash();
  await assert.rejects(loader.writeFlash({}), /needs 8 MB.*has 4 MB/);
  assert.equal(calls.reads, 1);
  assert.deepEqual(calls.erases, []);
  assert.deepEqual(calls.writes, []);
});

test("未知容量芯片（返回 0）硬拦截禁止擦除与写入", async () => {
  const { calls, loader } = fixture({ size: 0 });
  await loader.eraseFlash();
  await assert.rejects(loader.writeFlash({}), (err) => err.i18n?.key === "flash.unknownSize");
  assert.equal(calls.reads, 1);
  assert.deepEqual(calls.erases, []);
  assert.deepEqual(calls.writes, []);
});

test("未配置 min_flash_bytes 时不触发芯片 ID 探测直接烧录", async () => {
  const { calls, loader } = fixture({ minFlashBytes: 0 });
  await loader.eraseFlash();
  await loader.writeFlash({});
  assert.equal(calls.reads, 0);
  assert.equal(calls.erases.length, 1);
  assert.equal(calls.writes.length, 1);
});

test("同一 esploader 实例切换板卡容量门槛时实时重判且不重复读取芯片 ID", async () => {
  let minFlashBytes = 4 * MB;
  const calls = { reads: 0, erases: 0, writes: 0 };
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { serial: { requestPort: async () => ({}) } },
  });
  globalThis.window = {};
  installFlasherHooks({
    getSelection: () => ({ usb: null, minFlashBytes }),
  });
  const loader = {
    DETECTED_FLASH_SIZES: { 0x16: "4MB" },
    async readFlashId() {
      calls.reads++;
      return 0x160000;
    },
    flashSizeBytes: () => 4 * MB,
    async eraseFlash() { calls.erases++; },
    async writeFlash() { calls.writes++; },
  };
  window.esploader = loader;

  // 首次 4 MB 清单在 4 MB 芯片上通过
  await loader.eraseFlash();
  await loader.writeFlash({});
  assert.equal(calls.reads, 1);
  assert.equal(calls.erases, 1);
  assert.equal(calls.writes, 1);

  // 切换至 8 MB 板卡清单后立即拦截擦除与写入，且复用物理容量无需重复读取芯片
  minFlashBytes = 8 * MB;
  await loader.eraseFlash();
  await assert.rejects(loader.writeFlash({}), /needs 8 MB.*has 4 MB/);
  assert.equal(calls.reads, 1);
  assert.equal(calls.erases, 1);
  assert.equal(calls.writes, 1);

  // 切回 4 MB 板卡后恢复放行
  minFlashBytes = 4 * MB;
  await loader.writeFlash({});
  assert.equal(calls.writes, 2);
});

test("首次无 min_flash_bytes 放行后切换至 8 MB 清单仍会补测芯片容量并拦截", async () => {
  let minFlashBytes = 0;
  const calls = { reads: 0, writes: 0 };
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { serial: { requestPort: async () => ({}) } },
  });
  globalThis.window = {};
  installFlasherHooks({
    getSelection: () => ({ usb: null, minFlashBytes }),
  });
  const loader = {
    DETECTED_FLASH_SIZES: { 0x16: "4MB" },
    async readFlashId() {
      calls.reads++;
      return 0x160000;
    },
    flashSizeBytes: () => 4 * MB,
    async eraseFlash() {},
    async writeFlash() { calls.writes++; },
  };
  window.esploader = loader;

  await loader.writeFlash({});
  assert.equal(calls.reads, 0);
  assert.equal(calls.writes, 1);

  minFlashBytes = 8 * MB;
  await assert.rejects(loader.writeFlash({}), /needs 8 MB.*has 4 MB/);
  assert.equal(calls.reads, 1);
  assert.equal(calls.writes, 1);
});

test("跨芯片家族硬拦截：选 ESP32 清单插 ESP32-S3/ESP32-C3 实机禁止擦除与写入", async () => {
  for (const detectedChip of ["ESP32-S3", "ESP32-C3", "ESP32-S3 (QFN56)", ""]) {
    const calls = { erases: 0, writes: 0 };
    Object.defineProperty(globalThis, "navigator", {
      configurable: true,
      value: { serial: { requestPort: async () => ({}) } },
    });
    globalThis.window = {};
    installFlasherHooks({
      getSelection: () => ({ usb: null, minFlashBytes: 4 * MB, expectedChipFamily: "ESP32" }),
    });
    const loader = {
      chip: detectedChip ? { CHIP_NAME: detectedChip } : undefined,
      DETECTED_FLASH_SIZES: { 0x16: "4MB" },
      async readFlashId() { return 0x160000; },
      flashSizeBytes: () => 4 * MB,
      async eraseFlash() { calls.erases++; },
      async writeFlash() { calls.writes++; },
    };
    window.esploader = loader;
    await loader.eraseFlash();
    await assert.rejects(loader.writeFlash({}), (err) => err.i18n?.key === "flash.chipMismatch");
    assert.equal(calls.erases, 0);
    assert.equal(calls.writes, 0);
  }
});

test("同芯片家族带封装后缀（ESP32-S3 (QFN56) 对齐 ESP32-S3）正常放行写入", async () => {
  const calls = { writes: 0 };
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { serial: { requestPort: async () => ({}) } },
  });
  globalThis.window = {};
  installFlasherHooks({
    getSelection: () => ({ usb: null, minFlashBytes: 4 * MB, expectedChipFamily: "ESP32-S3" }),
  });
  const loader = {
    chip: { CHIP_NAME: "ESP32-S3 (QFN56)" },
    DETECTED_FLASH_SIZES: { 0x16: "4MB" },
    async readFlashId() { return 0x160000; },
    flashSizeBytes: () => 4 * MB,
    async eraseFlash() {},
    async writeFlash() { calls.writes++; },
  };
  window.esploader = loader;
  await loader.writeFlash({});
  assert.equal(calls.writes, 1);
});
