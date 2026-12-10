// 烧录清单分段保护与 NVS 隔离区间硬拦截单元测试

import assert from "node:assert/strict";
import test from "node:test";

const { validateManifest, hasNvsOverlap, NVS_RANGE_START, NVS_RANGE_END } = await import(
  new URL("../manifest-validator.js", import.meta.url)
);

const validManifest = () => ({
  name: "BotBod Board",
  version: "1.0.0",
  new_install_prompt_erase: true,
  new_install_improv_wait_time: 0,
  min_flash_bytes: 8 * 1024 * 1024,
  builds: [
    {
      chipFamily: "ESP32-S3",
      parts: [
        { path: "bootloader.bin", offset: 0x0 },
        { path: "partition-table.bin", offset: 0x8000 },
        { path: "ota_data_initial.bin", offset: 0xf000 },
        { path: "botbod.bin", offset: 0x20000 },
      ],
    },
  ],
});

test("合法逐分区偏移清单（跳过 NVS 区间）校验通过", () => {
  assert.equal(validateManifest(validManifest()), true);

  const withSafeSizes = {
    ...validManifest(),
    builds: [
      {
        chipFamily: "ESP32",
        parts: [
          { path: "bootloader.bin", offset: 0x1000, size: 0x6000 },
          { path: "partition-table.bin", offset: 0x8000, size: 0x1000 },
          { path: "botbod.bin", offset: 0x10000, size: 0x180000 },
        ],
      },
    ],
  };
  assert.equal(validateManifest(withSafeSizes), true);
  assert.equal(hasNvsOverlap(withSafeSizes.builds[0].parts), false);
});

test("拒绝非对象、空 builds、缺失 parts、非零 improv_wait_time 及非法 min_flash_bytes", () => {
  for (const badRoot of [null, undefined, "str", 123, []]) {
    assert.throws(() => validateManifest(badRoot), (e) => e.i18n?.key === "manifest.invalid");
  }

  const badImprov = validManifest();
  badImprov.new_install_improv_wait_time = 5;
  assert.throws(() => validateManifest(badImprov), (e) => e.i18n?.key === "manifest.invalid");

  for (const badFlash of [0, -1, 1.5, "8388608", null, undefined]) {
    const m = validManifest();
    m.min_flash_bytes = badFlash;
    assert.throws(() => validateManifest(m), (e) => e.i18n?.key === "manifest.invalid");
  }

  const emptyBuilds = validManifest();
  emptyBuilds.builds = [];
  assert.throws(() => validateManifest(emptyBuilds), (e) => e.i18n?.key === "manifest.invalid");

  const emptyParts = validManifest();
  emptyParts.builds = [{ chipFamily: "ESP32-S3", parts: [] }];
  assert.throws(() => validateManifest(emptyParts), (e) => e.i18n?.key === "manifest.invalid");
});

test("硬拦截单个 0x0 合并全片镜像", () => {
  const merged = validManifest();
  merged.builds[0].parts = [{ path: "merged-flash.bin", offset: 0x0 }];
  assert.throws(() => validateManifest(merged), (e) => e.i18n?.key === "manifest.nvsProtected");
  assert.equal(hasNvsOverlap(merged.builds[0].parts), true);
});

test("硬拦截偏移直接落入 [0x9000, 0xf000) NVS 保护区间的清单", () => {
  for (const badOffset of [NVS_RANGE_START, 0xa000, 0xd000, NVS_RANGE_END - 1]) {
    const m = validManifest();
    m.builds[0].parts.splice(2, 0, { path: "nvs_wipe.bin", offset: badOffset });
    assert.throws(
      () => validateManifest(m),
      (e) => e.i18n?.key === "manifest.nvsProtected",
      `offset 0x${badOffset.toString(16)}`,
    );
  }
});

test("硬拦截携带 size 与 NVS [0x9000, 0xf000) 发生交集的清单", () => {
  const crossFromBoot = validManifest();
  crossFromBoot.builds[0].parts[0] = { path: "bootloader_huge.bin", offset: 0x0, size: 0xa000 };
  assert.throws(() => validateManifest(crossFromBoot), (e) => e.i18n?.key === "manifest.nvsProtected");

  const crossFromPt = validManifest();
  crossFromPt.builds[0].parts[1] = { path: "pt_oversize.bin", offset: 0x8000, size: 0x1001 };
  assert.throws(() => validateManifest(crossFromPt), (e) => e.i18n?.key === "manifest.nvsProtected");
});

test("硬拦截未限定安全大小且无分区表界标的前导分片跨越 NVS 风险", () => {
  const noPtMarker = validManifest();
  noPtMarker.builds[0].parts = [
    { path: "combined_low.bin", offset: 0x0 },
    { path: "app.bin", offset: 0x10000 },
  ];
  assert.throws(() => validateManifest(noPtMarker), (e) => e.i18n?.key === "manifest.nvsProtected");

  const weirdMidOffset = validManifest();
  weirdMidOffset.builds[0].parts = [
    { path: "bootloader.bin", offset: 0x0 },
    { path: "partition-table.bin", offset: 0x8000 },
    { path: "mystery.bin", offset: 0x8200 },
    { path: "app.bin", offset: 0x10000 },
  ];
  assert.throws(() => validateManifest(weirdMidOffset), (e) => e.i18n?.key === "manifest.nvsProtected");
});

test("支持动态自定义高地址 NVS 区间并拦截未知尺寸前导分片跨越", () => {
  const customRanges = [{ start: 0x20000, end: 0x26000 }];
  const dualRanges = [
    { start: 0x9000, end: 0xf000 },
    { start: 0x20000, end: 0x26000 },
  ];

  // 0x10000 无 size 且缺少 >= 0x26000 后续分片，应被动态界标拦截
  const unguardedHigh = {
    ...validManifest(),
    builds: [
      {
        chipFamily: "ESP32-S3",
        parts: [
          { path: "bootloader.bin", offset: 0x0 },
          { path: "partition-table.bin", offset: 0x8000 },
          { path: "pre_app.bin", offset: 0x10000 },
        ],
      },
    ],
  };
  assert.throws(
    () => validateManifest(unguardedHigh, { nvsRanges: customRanges }),
    (e) => e.i18n?.key === "manifest.nvsProtected",
  );
  assert.throws(
    () => validateManifest(unguardedHigh, { nvsRanges: dualRanges }),
    (e) => e.i18n?.key === "manifest.nvsProtected",
  );

  // 即使存在 0x26000 后续分片，处于 0x8000 与 0x20000 之间且缺 size 的 0x10000 仍可能跨越 NVS
  const unguardedMid = {
    ...validManifest(),
    builds: [
      {
        chipFamily: "ESP32-S3",
        parts: [
          { path: "bootloader.bin", offset: 0x0 },
          { path: "partition-table.bin", offset: 0x8000 },
          { path: "pre_app.bin", offset: 0x10000 },
          { path: "main_app.bin", offset: 0x26000 },
        ],
      },
    ],
  };
  assert.throws(
    () => validateManifest(unguardedMid, { nvsRanges: customRanges }),
    (e) => e.i18n?.key === "manifest.nvsProtected",
  );

  // 显式声明安全尺寸且具备 >= 0x26000 后续分区时校验通过
  const safeHigh = {
    ...validManifest(),
    builds: [
      {
        chipFamily: "ESP32-S3",
        parts: [
          { path: "bootloader.bin", offset: 0x0 },
          { path: "partition-table.bin", offset: 0x8000 },
          { path: "pre_app.bin", offset: 0x10000, size: 0x10000 },
          { path: "main_app.bin", offset: 0x26000, size: 0x100000 },
        ],
      },
    ],
  };
  assert.equal(validateManifest(safeHigh, { nvsRanges: customRanges }), true);
  assert.equal(validateManifest(safeHigh, { nvsRanges: dualRanges }), true);

  // 即使传入自定义高地址区间，默认 [0x9000, 0xf000) 保护防线依然有效（与 Python 校验器策略一致）
  const hitDefaultNvs = {
    ...validManifest(),
    builds: [
      {
        chipFamily: "ESP32-S3",
        parts: [
          { path: "bootloader.bin", offset: 0x0, size: 0x4000 },
          { path: "partition-table.bin", offset: 0x8000, size: 0x1000 },
          { path: "wipe_default_nvs.bin", offset: 0x9000, size: 0x6000 },
          { path: "main_app.bin", offset: 0x26000, size: 0x100000 },
        ],
      },
    ],
  };
  assert.throws(
    () => validateManifest(hitDefaultNvs, { nvsRanges: customRanges }),
    (e) => e.i18n?.key === "manifest.nvsProtected",
  );
});

test("支持 0x10000 分区表布局与精确 size 放行，并严防越界或单 0x0 合并镜像", () => {
  const customOffsetRanges = [{ start: 0x11000, end: 0x1d000 }];

  // 1. 携带真实精确 size 的微雪 1.75C（0x10000 分区表 + [0x11000, 0x1d000) NVS）无需任何 options 即可放行
  const waveshareSized = {
    ...validManifest(),
    min_flash_bytes: 16 * 1024 * 1024,
    builds: [
      {
        chipFamily: "ESP32-S3",
        parts: [
          { path: "bootloader.bin", offset: 0x0, size: 0x5200 },
          { path: "partition-table.bin", offset: 0x10000, size: 0xc00 },
          { path: "ota_data_initial.bin", offset: 0x1d000, size: 0x2000 },
          { path: "botbod-esp32.bin", offset: 0x20000, size: 0x180000 },
        ],
      },
    ],
  };
  assert.equal(validateManifest(waveshareSized), true);
  assert.equal(validateManifest(waveshareSized, { nvsRanges: customOffsetRanges }), true);
  assert.equal(hasNvsOverlap(waveshareSized.builds[0].parts, customOffsetRanges), false);

  // 2. 即使不存在 0x8000 界标，只要全部前导分片带有明确合法 size 且零交集，即可精确放行
  const sizedNoPtMarker = {
    ...validManifest(),
    builds: [
      {
        chipFamily: "ESP32-S3",
        parts: [
          { path: "bootloader.bin", offset: 0x0, size: 0x5200 },
          { path: "botbod-esp32.bin", offset: 0x20000, size: 0x180000 },
        ],
      },
    ],
  };
  assert.equal(validateManifest(sizedNoPtMarker), true);
  assert.equal(validateManifest(sizedNoPtMarker, { nvsRanges: customOffsetRanges }), true);

  // 3. 历史或外部无 size 清单在具备 0x10000 分区表及后续分片（或显式 partitionTableOffset）时可准确识别
  const waveshareUnsized = {
    ...validManifest(),
    min_flash_bytes: 16 * 1024 * 1024,
    builds: [
      {
        chipFamily: "ESP32-S3",
        parts: [
          { path: "bootloader.bin", offset: 0x0 },
          { path: "partition-table.bin", offset: 0x10000 },
          { path: "ota_data_initial.bin", offset: 0x1d000 },
          { path: "botbod-esp32.bin", offset: 0x20000 },
        ],
      },
    ],
  };
  assert.equal(validateManifest(waveshareUnsized), true);
  assert.equal(
    validateManifest(waveshareUnsized, { nvsRanges: customOffsetRanges, partitionTableOffset: 0x10000 }),
    true,
  );
  assert.equal(
    hasNvsOverlap(waveshareUnsized.builds[0].parts, customOffsetRanges, { partitionTableOffset: 0x10000 }),
    false,
  );

  // 4. 恶意越界与非法边界必须永远拦截
  // 4.1 单分片 0x0 即使带合法正整数 size 也永远拦截
  const singleMergedWithSize = {
    ...validManifest(),
    builds: [{ chipFamily: "ESP32-S3", parts: [{ path: "merged.bin", offset: 0x0, size: 0x4000 }] }],
  };
  assert.throws(() => validateManifest(singleMergedWithSize), (e) => e.i18n?.key === "manifest.nvsProtected");
  assert.equal(hasNvsOverlap(singleMergedWithSize.builds[0].parts, customOffsetRanges), true);

  // 4.2 0x0 bootloader 尺寸触碰默认 [0x9000, 0xf000) 必须拦截
  const bootHitDefault = structuredClone(waveshareSized);
  bootHitDefault.builds[0].parts[0].size = 0x9001;
  assert.throws(
    () => validateManifest(bootHitDefault, { nvsRanges: customOffsetRanges }),
    (e) => e.i18n?.key === "manifest.nvsProtected",
  );

  // 4.3 0x10000 partition-table 尺寸触碰 [0x11000, 0x1d000) 必须拦截
  const ptHitCustomNvs = structuredClone(waveshareSized);
  ptHitCustomNvs.builds[0].parts[1].size = 0x1001;
  assert.throws(
    () => validateManifest(ptHitCustomNvs, { nvsRanges: customOffsetRanges }),
    (e) => e.i18n?.key === "manifest.nvsProtected",
  );

  // 4.4 落入 [0x11000, 0x1d000) 或 [0x9000, 0xf000) 的分片必须拦截
  const directHitCustomNvs = structuredClone(waveshareSized);
  directHitCustomNvs.builds[0].parts.splice(2, 0, { path: "nvs_wipe.bin", offset: 0x12000, size: 0x1000 });
  assert.throws(
    () => validateManifest(directHitCustomNvs, { nvsRanges: customOffsetRanges }),
    (e) => e.i18n?.key === "manifest.nvsProtected",
  );

  const directHitDefaultNvs = structuredClone(waveshareSized);
  directHitDefaultNvs.builds[0].parts.splice(1, 0, { path: "nvs_wipe.bin", offset: 0x9000, size: 0x1000 });
  assert.throws(
    () => validateManifest(directHitDefaultNvs, { nvsRanges: customOffsetRanges }),
    (e) => e.i18n?.key === "manifest.nvsProtected",
  );

  // 4.5 无 size 且找不到对应分区表界标，或存在未限定尺寸的中间分片（如 0x8200 / 0x10200）必须拦截
  assert.throws(
    () => validateManifest(waveshareUnsized, { nvsRanges: customOffsetRanges, partitionTableOffset: 0x8000 }),
    (e) => e.i18n?.key === "manifest.nvsProtected",
  );
  const unsizedMidBoot = structuredClone(waveshareUnsized);
  unsizedMidBoot.builds[0].parts.splice(1, 0, { path: "mystery_low.bin", offset: 0x8200 });
  assert.throws(
    () => validateManifest(unsizedMidBoot, { nvsRanges: customOffsetRanges, partitionTableOffset: 0x10000 }),
    (e) => e.i18n?.key === "manifest.nvsProtected",
  );
  const unsizedAfterPt = structuredClone(waveshareUnsized);
  unsizedAfterPt.builds[0].parts.splice(2, 0, { path: "mystery_after_pt.bin", offset: 0x10200 });
  assert.throws(
    () => validateManifest(unsizedAfterPt, { nvsRanges: customOffsetRanges, partitionTableOffset: 0x10000 }),
    (e) => e.i18n?.key === "manifest.nvsProtected",
  );

  // 4.6 非法 partitionTableOffset 或直接调用 hasNvsOverlap 传入非法 size 必须拦截或报错
  assert.throws(
    () => validateManifest(waveshareUnsized, { partitionTableOffset: -1 }),
    (e) => e.i18n?.key === "manifest.invalid",
  );
  assert.equal(
    hasNvsOverlap([
      { path: "bootloader.bin", offset: 0x0, size: -1 },
      { path: "botbod-esp32.bin", offset: 0x20000, size: 0x1000 },
    ]),
    true,
  );
});

test("支持单区间 nvsRange 选项并硬拦截相邻分片自重叠、重复偏移与超 min_flash_bytes", () => {
  const waveshareManifest = () => ({
    name: "BotBod Waveshare 1.75C",
    version: "0.2.0",
    new_install_prompt_erase: true,
    new_install_improv_wait_time: 0,
    min_flash_bytes: 0x1c20000,
    builds: [
      {
        chipFamily: "ESP32-S3",
        parts: [
          { path: "bootloader.bin", offset: 0x0, size: 0x5400 },
          { path: "partition-table.bin", offset: 0x10000, size: 0xc00 },
          { path: "ota_data_initial.bin", offset: 0x1d000, size: 0x2000 },
          { path: "botbod-esp32.bin", offset: 0x20000, size: 0x280000 },
        ],
      },
    ],
  });

  const opts175c = { nvsRange: [0x11000, 0x1d000], partitionTableOffset: 0x10000 };
  assert.equal(validateManifest(waveshareManifest(), opts175c), true);

  // 1. 注入覆盖 0x11000 的分片必须被 1.75C 专属 nvsRange 严格拦截
  const hit175cNvs = waveshareManifest();
  hit175cNvs.builds[0].parts.splice(2, 0, { path: "evil_nvs.bin", offset: 0x11000, size: 0x1000 });
  assert.throws(
    () => validateManifest(hit175cNvs, opts175c),
    (e) => e.i18n?.key === "manifest.nvsProtected",
  );

  // 2. partition-table.bin 膨胀击穿 [0x11000, 0x1D000) 必须被严格拦截
  const ptOverflow = waveshareManifest();
  ptOverflow.builds[0].parts[1].size = 0x1001;
  assert.throws(
    () => validateManifest(ptOverflow, opts175c),
    (e) => e.i18n?.key === "manifest.nvsProtected",
  );

  // 3. 相邻非 NVS 分片区间自重叠（ota_data_initial 侵入 botbod-esp32 起点 0x20000）必须被严格拦截
  const selfOverlap = waveshareManifest();
  selfOverlap.builds[0].parts[2].size = 0x3001;
  assert.throws(
    () => validateManifest(selfOverlap, opts175c),
    (e) => e.i18n?.key === "manifest.invalid" && /overlapping parts/i.test(e.i18n?.params?.reason || ""),
  );

  // 4. 重复起始偏移分片必须被严格拦截
  const dupOffset = waveshareManifest();
  dupOffset.builds[0].parts.push({ path: "dup_app.bin", offset: 0x20000, size: 0x1000 });
  assert.throws(
    () => validateManifest(dupOffset, opts175c),
    (e) => e.i18n?.key === "manifest.invalid",
  );

  // 5. 分片末尾超出 min_flash_bytes 必须被严格拦截
  const exceedFlash = waveshareManifest();
  exceedFlash.min_flash_bytes = 0x200000;
  assert.throws(
    () => validateManifest(exceedFlash, opts175c),
    (e) => e.i18n?.key === "manifest.invalid" && /min_flash_bytes/i.test(e.i18n?.params?.reason || ""),
  );

  // 6. 非法 nvsRange 格式必须报错拒绝
  assert.throws(
    () => validateManifest(waveshareManifest(), { nvsRange: [0x1d000, 0x11000] }),
    (e) => e.i18n?.key === "manifest.invalid",
  );

  // 7. 带 size 的前序分片覆盖后续省略 size 的分片同样必须按自重叠拦截
  const mixedUnsizedOverlap = waveshareManifest();
  mixedUnsizedOverlap.builds[0].parts[2].size = 0x4000;
  delete mixedUnsizedOverlap.builds[0].parts[3].size;
  assert.throws(
    () => validateManifest(mixedUnsizedOverlap, opts175c),
    (e) => e.i18n?.key === "manifest.invalid" && /overlapping parts/i.test(e.i18n?.params?.reason || ""),
  );

  // 8. 省略 size 的分片起始偏移 >= min_flash_bytes 必须被拦截
  const unsizedOob = waveshareManifest();
  unsizedOob.builds[0].parts.push({ path: "oob_unsized.bin", offset: 0x1c20000 });
  assert.throws(
    () => validateManifest(unsizedOob, opts175c),
    (e) => e.i18n?.key === "manifest.invalid" && /min_flash_bytes/i.test(e.i18n?.params?.reason || ""),
  );
});
