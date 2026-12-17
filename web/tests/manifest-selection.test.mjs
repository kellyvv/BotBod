// 板卡快速切换防竞态覆盖与加载期清单校验拦截测试

import assert from "node:assert/strict";
import test from "node:test";

const { createManifestLoader } = await import(new URL("../manifest-loader.js", import.meta.url));

const goodManifest = (bytes) => ({
  name: "Test",
  version: "1.0.0",
  new_install_improv_wait_time: 0,
  min_flash_bytes: bytes,
  builds: [
    {
      chipFamily: "ESP32-S3",
      parts: [
        { path: "bootloader.bin", offset: 0x0 },
        { path: "partition-table.bin", offset: 0x8000 },
        { path: "app.bin", offset: 0x10000 },
      ],
    },
  ],
});

for (const latest of ["second", "first"]) {
  test(`快速切换板卡至 ${latest} 时，过期响应无法覆盖最新选中的清单与容量门槛`, async () => {
    const select = { value: "first" };
    const boards = [{ board: "first" }, { board: "second" }];
    const resolvers = [];
    let activeManifestPath = null;

    const loader = createManifestLoader({
      boards,
      select,
      button: {
        setAttribute: (_, value) => { activeManifestPath = value; },
        removeAttribute: () => { activeManifestPath = null; },
      },
      fetchImpl: () =>
        new Promise((resolve) =>
          resolvers.push((bytes) => resolve({ ok: true, json: async () => goodManifest(bytes) })),
        ),
    });

    const stale = loader.update();
    select.value = "second";
    const second = loader.update();
    select.value = latest;
    const current = latest === "second" ? second : loader.update();

    resolvers.at(-1)(16 * 1024 * 1024);
    assert.equal(await current, true);

    resolvers[0](4 * 1024 * 1024);
    assert.equal(await stale, false);

    if (second !== current) {
      resolvers[1](8 * 1024 * 1024);
      assert.equal(await second, false);
    }

    assert.equal(activeManifestPath, `firmware/${latest}/manifest.json`);
    assert.equal(loader.minimumFlashBytes(), 16 * 1024 * 1024);
  });
}

test("加载器检测到单个 0x0 合并镜像时明确报错并禁用烧录", async () => {
  const select = { value: "bad-board" };
  const boards = [{ board: "bad-board" }];
  let manifestErr = null;
  let disabled = false;
  let attr = "initial";

  const loader = createManifestLoader({
    boards,
    select,
    button: {
      setAttribute: (_, v) => { attr = v; },
      removeAttribute: () => { attr = null; },
    },
    onManifestError: (err) => { manifestErr = err; },
    onInstallDisabled: (flag) => { disabled = flag; },
    fetchImpl: async () => ({
      ok: true,
      json: async () => ({
        version: "1.0.0",
        new_install_improv_wait_time: 0,
        min_flash_bytes: 4 * 1024 * 1024,
        builds: [{ chipFamily: "ESP32-S3", parts: [{ path: "merged.bin", offset: 0x0 }] }],
      }),
    }),
  });

  await loader.update();
  assert.equal(disabled, true);
  assert.equal(attr, null);
  assert.equal(loader.minimumFlashBytes(), 0);
  assert.equal(loader.currentManifest(), null);
  assert.equal(manifestErr?.i18n?.key, "manifest.nvsProtected");
});

test("HTTP 404 缺清单、HTTP 200 语法损坏及非 404 错误均明确报错并禁用安装", async () => {
  const select = { value: "board-a" };
  const boards = [{ board: "board-a" }];
  let manifestErr = "";
  let disabled = false;
  let attr = null;

  const makeLoader = (fetchImpl) =>
    createManifestLoader({
      boards,
      select,
      button: {
        setAttribute: (_, v) => { attr = v; },
        removeAttribute: () => { attr = null; },
      },
      onManifestError: (err) => { manifestErr = err; },
      onInstallDisabled: (flag) => { disabled = flag; },
      fetchImpl,
    });

  // 1. HTTP 404：缺清单必须禁用烧录并提示缺包，绝不允许放行安装
  const missingLoader = makeLoader(async () => ({ ok: false, status: 404 }));
  await missingLoader.update();
  assert.equal(disabled, true);
  assert.equal(attr, null);
  assert.equal(manifestErr?.i18n?.key, "manifest.missing");
  assert.equal(missingLoader.boardStatus(), "missing");

  // 2. HTTP 200 但 JSON 语法损坏：明确报错并禁用安装
  await makeLoader(async () => ({
    ok: true,
    status: 200,
    json: async () => { throw new SyntaxError("Unexpected token } in JSON"); },
  })).update();
  assert.equal(disabled, true);
  assert.equal(attr, null);
  assert.equal(manifestErr?.i18n?.key, "manifest.invalid");

  // 3. HTTP 500 服务端错误：明确报错并禁用安装
  await makeLoader(async () => ({ ok: false, status: 500 })).update();
  assert.equal(disabled, true);
  assert.equal(attr, null);
  assert.equal(manifestErr?.i18n?.key, "manifest.invalid");

  // 4. fetch 抛出网络错误：明确报错并禁用安装
  await makeLoader(async () => { throw new Error("network down"); }).update();
  assert.equal(disabled, true);
  assert.equal(attr, null);
  assert.equal(manifestErr?.i18n?.key, "manifest.invalid");
});

test("微雪 1.75C 真实 boards.json 配置自动透传 [0x11000, 0x1D000) NVS 防护与自重叠拦截", async () => {
  const fs = await import("node:fs");
  const boards = JSON.parse(fs.readFileSync(new URL("../boards.json", import.meta.url), "utf8"));
  const board175c = boards.find((b) => b.board === "botbod-waveshare-s3-175c");
  assert.ok(board175c, "boards.json 必须包含 botbod-waveshare-s3-175c");
  assert.deepEqual(board175c.nvs_range, [0x11000, 0x1d000]);
  assert.equal(board175c.partition_table_offset, 0x10000);

  const runCase = async (manifest) => {
    let manifestErr = "";
    let disabled = false;
    let attr = null;
    const loader = createManifestLoader({
      boards,
      select: { value: "botbod-waveshare-s3-175c" },
      button: {
        setAttribute: (_, v) => { attr = v; },
        removeAttribute: () => { attr = null; },
      },
      onManifestError: (err) => { manifestErr = err; },
      onInstallDisabled: (flag) => { disabled = flag; },
      fetchImpl: async () => ({ ok: true, status: 200, json: async () => manifest }),
    });
    await loader.update();
    return { manifestErr, disabled, attr, loaded: loader.currentManifest() };
  };

  const base175c = () => ({
    name: "BotBod Waveshare 1.75C",
    version: "0.2.0",
    new_install_improv_wait_time: 0,
    min_flash_bytes: 0x1c20000,
    builds: [
      {
        chipFamily: "ESP32-S3",
        parts: [
          { path: "bootloader.bin", offset: 0x0, size: 0x5400 },
          { path: "partition-table.bin", offset: 0x10000, size: 0xc00 },
          { path: "ota_data_initial.bin", offset: 0x1d000, size: 0x2000 },
          { path: "botbod-esp32.bin", offset: 0x20000, size: 0x2a0000 },
        ],
      },
    ],
  });

  // 合法四分片应放行
  const okRes = await runCase(base175c());
  assert.equal(okRes.disabled, false);
  assert.equal(okRes.manifestErr, "");
  assert.equal(okRes.attr, "firmware/botbod-waveshare-s3-175c/manifest.json");
  assert.ok(okRes.loaded);

  // 覆盖 0x11000 必须拦截
  const badInject = base175c();
  badInject.builds[0].parts.splice(2, 0, { path: "wipe_nvs.bin", offset: 0x11000, size: 0x1000 });
  const r1 = await runCase(badInject);
  assert.equal(r1.disabled, true);
  assert.equal(r1.attr, null);
  assert.equal(r1.manifestErr?.i18n?.key, "manifest.nvsProtected");

  // partition-table.bin 膨胀击穿 [0x11000, 0x1D000) 必须拦截
  const badPt = base175c();
  badPt.builds[0].parts[1].size = 0x1001;
  const r2 = await runCase(badPt);
  assert.equal(r2.disabled, true);
  assert.equal(r2.attr, null);
  assert.equal(r2.manifestErr?.i18n?.key, "manifest.nvsProtected");

  // 相邻分片自重叠必须拦截
  const badOverlap = base175c();
  badOverlap.builds[0].parts[2].size = 0x4000;
  const r3 = await runCase(badOverlap);
  assert.equal(r3.disabled, true);
  assert.equal(r3.attr, null);
  assert.equal(r3.manifestErr?.i18n?.key, "manifest.invalid");
});
