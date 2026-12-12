// BotBod 60 FPS 角色画廊筛选、清单路径解析、NVS 安全校验与真实 10 套角色目录端到端验证

import assert from "node:assert/strict";
import { readFile, stat } from "node:fs/promises";
import test from "node:test";

import {
  DEFAULT_BOARD_PREFIX,
  FULL_INSTALL_MODE,
  MEDIA_ONLY_MODE,
  bootAvatarGallery,
  filterAvatars,
  formatFlashEstimate,
  pickText,
  prevalidateModeManifests,
  resolveAvatarManifest,
  validateAvatarManifestPayload,
} from "../avatars-gallery.js";

const webDir = new URL("../", import.meta.url);
const boardDir = new URL("../firmware/botbod-waveshare-s3-175c/", import.meta.url);

test("filterAvatars 支持系列筛选、中英文与标签模糊检索及空输入边界", () => {
  const sample = [
    {
      pack_id: "jelly-blob",
      name_zh: "果冻怪",
      name_en: "Jelly",
      series: "classic7",
      tags_zh: ["晶透水感"],
      tags_en: ["Translucent"],
      tagline_zh: "气泡果冻",
      tagline_en: "Jelly blob",
    },
    {
      pack_id: "mochi-plush",
      name_zh: "软云豆",
      name_en: "Mochi",
      series: "botbod",
      tags_zh: ["羊羔毛绒"],
      tags_en: ["Lambswool"],
      tagline_zh: "软萌团子",
      tagline_en: "Fluffy plush",
    },
  ];

  assert.equal(filterAvatars(null).length, 0);
  assert.equal(filterAvatars(sample, { series: "all", query: "" }).length, 2);
  assert.equal(filterAvatars(sample, { series: "classic7" }).length, 1);
  assert.equal(filterAvatars(sample, { series: "botbod" })[0].pack_id, "mochi-plush");
  assert.equal(filterAvatars(sample, { query: "果冻" })[0].pack_id, "jelly-blob");
  assert.equal(filterAvatars(sample, { query: "lambswool" })[0].pack_id, "mochi-plush");
  assert.equal(filterAvatars(sample, { query: "不存在的关键词" }).length, 0);
});

test("resolveAvatarManifest 与 formatFlashEstimate 区分极速热刷与完整安装模式", () => {
  const item = {
    pack_id: "fox-plush",
    size_mb: 8.1,
    est_flash_sec: 55,
    est_full_flash_sec: 72,
    media_manifest: "avatars/fox-plush-media.manifest.json",
    full_manifest: "avatars/fox-plush-full.manifest.json",
  };
  const catalog = { fw_size_mb: 2.6 };
  assert.equal(
    resolveAvatarManifest(item, MEDIA_ONLY_MODE),
    `${DEFAULT_BOARD_PREFIX}avatars/fox-plush-media.manifest.json`,
  );
  assert.equal(
    resolveAvatarManifest(item, FULL_INSTALL_MODE),
    `${DEFAULT_BOARD_PREFIX}avatars/fox-plush-full.manifest.json`,
  );
  assert.throws(() => resolveAvatarManifest(null, MEDIA_ONLY_MODE));
  assert.throws(() => resolveAvatarManifest({ pack_id: "broken" }, MEDIA_ONLY_MODE));

  assert.match(formatFlashEstimate(item, MEDIA_ONLY_MODE, "zh-CN", catalog), /55/);
  assert.match(formatFlashEstimate(item, MEDIA_ONLY_MODE, "en", catalog), /55/);
  assert.match(formatFlashEstimate(item, FULL_INSTALL_MODE, "zh-CN", catalog), /72.*2\.60 MiB/);
  assert.match(formatFlashEstimate(item, FULL_INSTALL_MODE, "en", catalog), /72s.*2\.60 MiB/);
  assert.equal(
    formatFlashEstimate({ pack_id: "x" }, FULL_INSTALL_MODE, "zh-CN"),
    pickText("zh-CN", "fullEstFallback"),
  );
});

test("validateAvatarManifestPayload 放行合法热刷单分片并硬拦截误擦整片或侵占 NVS", () => {
  const catalog = {
    media_offset: 0xc20000,
    nvs_range: [0x11000, 0x1d000],
    partition_table_offset: 0x10000,
  };
  const validMedia = {
    name: "Hot Flash",
    version: "0.2.0",
    new_install_prompt_erase: false,
    new_install_improv_wait_time: 0,
    min_flash_bytes: 32636928,
    builds: [
      {
        chipFamily: "ESP32-S3",
        parts: [{ path: "../jelly_blob_466.bbdv", offset: 0xc20000, size: 11786492 }],
      },
    ],
  };
  assert.equal(validateAvatarManifestPayload(validMedia, catalog, MEDIA_ONLY_MODE), true);

  // 热刷清单若误启整片擦除必须硬拦截
  assert.throws(
    () =>
      validateAvatarManifestPayload(
        { ...validMedia, new_install_prompt_erase: true },
        catalog,
        MEDIA_ONLY_MODE,
      ),
    /new_install_prompt_erase=false/,
  );

  // 热刷清单若偏移偏离 0xC20000 或误写入 NVS 区间必须硬拦截
  assert.throws(() =>
    validateAvatarManifestPayload(
      {
        ...validMedia,
        builds: [{ chipFamily: "ESP32-S3", parts: [{ path: "../x.bbdv", offset: 0x12000, size: 4096 }] }],
      },
      catalog,
      MEDIA_ONLY_MODE,
    ),
  );

  // 完整安装清单严禁单个 0x0 合并全片镜像
  assert.throws(() =>
    validateAvatarManifestPayload(
      {
        ...validMedia,
        new_install_prompt_erase: true,
        builds: [{ chipFamily: "ESP32-S3", parts: [{ path: "../merged.bin", offset: 0, size: 0x200000 }] }],
      },
      catalog,
      FULL_INSTALL_MODE,
    ),
  );
});

test("实盘校验 catalog.json 全部 10 套 60 FPS 角色资产、预览图与 20 份受 NVS 保护刷机清单", async () => {
  const catalog = JSON.parse(await readFile(new URL("avatars/catalog.json", boardDir), "utf8"));
  assert.equal(catalog.board, "botbod-waveshare-s3-175c");
  assert.equal(catalog.media_offset, 0xc20000);
  assert.deepEqual(catalog.nvs_range, [0x11000, 0x1d000]);
  assert.equal(catalog.avatar_count, 10);
  assert.equal(catalog.avatars.length, 10);

  const expectedClassic7 = [
    "jelly-blob",
    "fox-plush",
    "blackcat-vinyl",
    "mech-robot",
    "astro-buddy",
    "crystal-prism",
    "sage-philosopher",
  ];
  const ids = new Set(catalog.avatars.map((a) => a.pack_id));
  for (const id of expectedClassic7) {
    assert.ok(ids.has(id), `catalog missing required 60 FPS avatar ${id}`);
  }

  // 校验磁盘存在的二进制文件体积与清单 100% 匹配；在 CI 洁净检出无忽略大二进制时跳过 stat，改验清单间互洽
  async function tryStatSize(url) {
    try {
      return (await stat(url)).size;
    } catch (err) {
      if (err && err.code === "ENOENT") return null;
      throw err;
    }
  }

  // 校验板卡基础 manifest.json 版本与源码 version.txt 一致，且所有分片体积与磁盘字节 100% 匹配
  const fwVersionTxt = (
    await readFile(new URL("../firmware/botbod-esp32/version.txt", webDir), "utf8")
  ).trim();
  const baseManifest = JSON.parse(await readFile(new URL("manifest.json", boardDir), "utf8"));
  assert.equal(baseManifest.version, fwVersionTxt, "基础 manifest.json 版本须与固件 version.txt 一致");
  assert.equal(catalog.firmware_version, baseManifest.version, "catalog.json 固件版本须与基础 manifest.json 一致");
  const basePartSizes = new Map();
  for (const part of baseManifest.builds[0].parts) {
    assert.ok(Number.isInteger(part.size) && part.size > 0, `基础清单分片 ${part.path} 须声明正整数 size`);
    basePartSizes.set(`${part.offset}:${part.path}`, part.size);
    const actualSize = await tryStatSize(new URL(part.path, boardDir));
    if (actualSize !== null) {
      assert.equal(
        part.size,
        actualSize,
        `基础清单分片 ${part.path} 声明字节 (${part.size}) 与磁盘实际 (${actualSize}) 不一致`,
      );
    }
  }

  for (const avatar of catalog.avatars) {
    assert.equal(avatar.width, 466, avatar.pack_id);
    assert.equal(avatar.height, 466, avatar.pack_id);
    assert.equal(avatar.fps, 60, avatar.pack_id);
    assert.equal(avatar.c_verified_frames, avatar.frame_count, `${avatar.pack_id} C11 full frame check`);
    assert.ok(avatar.size_bytes > 1024 * 1024 && avatar.size_bytes <= 19 * 1024 * 1024, avatar.pack_id);
    assert.ok(avatar.mmu_hit_frames >= 120, `${avatar.pack_id} MMU hot intro frames`);

    // 封面图与 7 态连拍图必须随仓库落盘；大体积 .bbdv 仅在磁盘存在时校验精确字节
    const bbdvSize = await tryStatSize(new URL(avatar.bbdv_file, boardDir));
    if (bbdvSize !== null) {
      assert.equal(bbdvSize, avatar.size_bytes, avatar.pack_id);
    }
    assert.ok((await stat(new URL(avatar.thumb, boardDir))).size > 1000, avatar.pack_id);
    assert.ok((await stat(new URL(avatar.sheet, boardDir))).size > 5000, avatar.pack_id);

    // 验证热刷清单与完整五分片清单双双通过 NVS 防护门控、版本同步及分片字节一致性校验
    const mediaManifestUrl = new URL(avatar.media_manifest, boardDir);
    const mediaManifest = JSON.parse(await readFile(mediaManifestUrl, "utf8"));
    assert.equal(validateAvatarManifestPayload(mediaManifest, catalog, MEDIA_ONLY_MODE), true);
    assert.equal(mediaManifest.version, baseManifest.version, `${avatar.pack_id} media manifest version`);
    for (const part of mediaManifest.builds[0].parts) {
      assert.equal(part.size, avatar.size_bytes, `${avatar.pack_id} media part size vs catalog`);
      const actualSize = await tryStatSize(new URL(part.path, mediaManifestUrl));
      if (actualSize !== null) {
        assert.equal(part.size, actualSize, `${avatar.pack_id} media part ${part.path} size mismatch`);
      }
    }

    const fullManifestUrl = new URL(avatar.full_manifest, boardDir);
    const fullManifest = JSON.parse(await readFile(fullManifestUrl, "utf8"));
    assert.equal(validateAvatarManifestPayload(fullManifest, catalog, FULL_INSTALL_MODE), true);
    assert.equal(fullManifest.builds[0].parts.length, 5, avatar.pack_id);
    assert.equal(fullManifest.version, baseManifest.version, `${avatar.pack_id} full manifest version`);
    for (const part of fullManifest.builds[0].parts) {
      if (part.path.endsWith(".bbdv")) {
        assert.equal(part.size, avatar.size_bytes, `${avatar.pack_id} full bbdv size vs catalog`);
      } else {
        const baseName = part.path.replace(/^\.\.\//, "");
        assert.equal(
          part.size,
          basePartSizes.get(`${part.offset}:${baseName}`),
          `${avatar.pack_id} full firmware part ${part.path} size vs base manifest`,
        );
      }
      const actualSize = await tryStatSize(new URL(part.path, fullManifestUrl));
      if (actualSize !== null) {
        assert.equal(part.size, actualSize, `${avatar.pack_id} full part ${part.path} size mismatch`);
      }
    }
  }

  // 验证 avatars.html 存在、引用 avatars-gallery.js、无过时失实耗时文案且不暴露私有脚本
  const html = await readFile(new URL("avatars.html", webDir), "utf8");
  assert.ok(html.includes('src="./avatars-gallery.js"'));
  assert.ok(html.includes('id="avatar-grid"'));
  assert.doesNotMatch(html, /7~18|7–18/);
  assert.doesNotMatch(html, /var\/flash_and_bench\.py/);

  const js = await readFile(new URL("avatars-gallery.js", webDir), "utf8");
  assert.doesNotMatch(js, /7~18|7–18/);
  assert.doesNotMatch(js, /var\/flash_and_bench\.py/);
});

test("bootAvatarGallery 在解锁按钮前强制预检全部角色清单，拦截非法清单不暴露 manifest 属性", async () => {
  // 构造最小模拟 DOM 以实盘验证点击前预检门控（杜绝异步旁路漏洞）
  class FakeNode {
    constructor(tag) {
      this.tagName = tag.toUpperCase();
      this.attrs = new Map();
      this.children = [];
      this.listeners = new Map();
      this.dataset = {};
      this.style = { setProperty: () => {} };
      this.className = "";
      this.textContent = "";
      this.hidden = false;
      this.disabled = false;
    }
    setAttribute(k, v) {
      this.attrs.set(k, String(v));
    }
    getAttribute(k) {
      return this.attrs.get(k) ?? null;
    }
    hasAttribute(k) {
      return this.attrs.has(k);
    }
    append(...nodes) {
      this.children.push(...nodes);
    }
    replaceChildren(...nodes) {
      this.children = [...nodes];
    }
    addEventListener(evt, fn) {
      if (!this.listeners.has(evt)) this.listeners.set(evt, []);
      this.listeners.get(evt).push(fn);
    }
    findAll(tag) {
      const target = tag.toUpperCase();
      const out = [];
      const walk = (n) => {
        if (n.tagName === target) out.push(n);
        for (const ch of n.children || []) walk(ch);
      };
      walk(this);
      return out;
    }
  }

  const grid = new FakeNode("section");
  const status = new FakeNode("p");
  status.hidden = true;
  const hint = new FakeNode("p");
  const cli = new FakeNode("code");
  const modeFullBtn = new FakeNode("button");
  modeFullBtn.dataset.mode = FULL_INSTALL_MODE;

  const idMap = new Map([
    ["avatar-grid", grid],
    ["gallery-status", status],
    ["mode-hint", hint],
    ["cli-command", cli],
  ]);
  const doc = {
    documentElement: { lang: "zh-CN" },
    title: "",
    createElement: (tag) => new FakeNode(tag),
    getElementById: (id) => idMap.get(id) ?? null,
    querySelectorAll: (sel) => (sel === "[data-mode]" ? [modeFullBtn] : []),
    addEventListener: () => {},
  };

  const catalog = {
    media_offset: 0xc20000,
    media_offset_hex: "0xC20000",
    nvs_range: [0x11000, 0x1d000],
    partition_table_offset: 0x10000,
    min_flash_bytes: 32636928,
    fw_size_mb: 2.6,
    avatars: [
      {
        pack_id: "safe-one",
        name_zh: "安全角色",
        name_en: "Safe",
        series: "classic7",
        bbdv_file: "safe.bbdv",
        size_mb: 6.0,
        est_flash_sec: 41,
        est_full_flash_sec: 58,
        width: 466,
        fps: 60,
        frame_count: 469,
        mmu_hit_frames: 200,
        c_verified_frames: 469,
        max_frame_bytes: 20480,
        media_manifest: "avatars/safe-media.manifest.json",
        full_manifest: "avatars/safe-full.manifest.json",
      },
      {
        pack_id: "evil-nvs",
        name_zh: "恶意篡改包",
        name_en: "Evil",
        series: "classic7",
        bbdv_file: "evil.bbdv",
        size_mb: 6.0,
        est_flash_sec: 41,
        est_full_flash_sec: 58,
        width: 466,
        fps: 60,
        frame_count: 469,
        mmu_hit_frames: 200,
        c_verified_frames: 469,
        max_frame_bytes: 20480,
        media_manifest: "avatars/evil-media.manifest.json",
        full_manifest: "avatars/evil-full.manifest.json",
      },
    ],
  };

  const payloads = {
    "cat.json": catalog,
    "p/avatars/safe-media.manifest.json": {
      name: "Safe Media",
      version: "0.2.0",
      new_install_prompt_erase: false,
      new_install_improv_wait_time: 0,
      min_flash_bytes: 32636928,
      builds: [{ chipFamily: "ESP32-S3", parts: [{ path: "../safe.bbdv", offset: 0xc20000, size: 1024 }] }],
    },
    // 故意篡改：误启整片擦除，必须被预检拦截
    "p/avatars/evil-media.manifest.json": {
      name: "Evil Media",
      version: "0.2.0",
      new_install_prompt_erase: true,
      new_install_improv_wait_time: 0,
      min_flash_bytes: 32636928,
      builds: [{ chipFamily: "ESP32-S3", parts: [{ path: "../evil.bbdv", offset: 0xc20000, size: 1024 }] }],
    },
  };

  const fetchImpl = async (url) => {
    if (Object.hasOwn(payloads, url)) {
      return { ok: true, status: 200, json: async () => payloads[url] };
    }
    return { ok: false, status: 500, json: async () => ({}) };
  };

  const mapRes = await prevalidateModeManifests(catalog.avatars, catalog, MEDIA_ONLY_MODE, {
    fetchImpl,
    boardPrefix: "p/",
  });
  assert.equal(mapRes.get("p/avatars/safe-media.manifest.json")?.ok, true);
  assert.equal(mapRes.get("p/avatars/evil-media.manifest.json")?.ok, false);

  await bootAvatarGallery({
    doc,
    win: { navigator: { languages: ["zh-CN"] } },
    fetchImpl,
    catalogPath: "cat.json",
    boardPrefix: "p/",
  });

  const installers = grid.findAll("esp-web-install-button");
  assert.equal(installers.length, 2);
  // 第 1 张合法卡片：已挂 manifest 且按钮启用
  assert.equal(installers[0].getAttribute("manifest"), "p/avatars/safe-media.manifest.json");
  assert.equal(installers[0].findAll("button")[0].disabled, false);
  // 第 2 张非法卡片：严禁暴露 manifest 属性且按钮必须禁用
  assert.equal(installers[1].hasAttribute("manifest"), false);
  assert.equal(installers[1].findAll("button")[0].disabled, true);
  // 状态横幅明确可见告警
  assert.equal(status.hidden, false);
  assert.match(status.className, /error/);
  assert.match(status.textContent, /恶意篡改包/);

  // 默认英文国际兜底下启动时，界面和阻断告警零中文泄露
  await bootAvatarGallery({
    doc,
    win: {},
    fetchImpl,
    catalogPath: "cat.json",
    boardPrefix: "p/",
  });
  assert.match(status.textContent, /Evil/);
  assert.doesNotMatch(status.textContent, /[\u4e00-\u9fff]/);
});
