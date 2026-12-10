// BotBod 466x466 60 FPS 角色画廊与 Web Serial 受 NVS 保护热刷控制器
// 严格遵循纯文本安全节点构建、先过清单门控再启用烧录按钮的双重防护机制。

import { installFlasherHooks } from "./flasher-hooks.js";
import { message, setLanguage } from "./i18n.js";
import { validateManifest } from "./manifest-validator.js";

export const DEFAULT_CATALOG_PATH = "firmware/botbod-waveshare-s3-175c/avatars/catalog.json";
export const DEFAULT_BOARD_PREFIX = "firmware/botbod-waveshare-s3-175c/";
export const MEDIA_ONLY_MODE = "media";
export const FULL_INSTALL_MODE = "full";
const FLASH_THROUGHPUT_MIB_PER_SEC = 0.148;
const HOOKS_INSTALLED_FLAG = Symbol.for("botbod.avatarGallery.flasherHooksInstalled");

export const GALLERY_TEXT = {
  "zh-CN": {
    pageTitle: "BotBod 60 FPS 角色画廊 · 一键热刷换装",
    brandTitle: "BotBod 60 FPS 角色画廊",
    brandSub: "微雪 ESP32-S3-Touch-AMOLED-1.75C 圆屏媒体流一键热刷",
    navFlasher: "完整固件刷机台",
    navConsole: "统一控制台",
    heroKicker: "466×466 AMOLED · 原生 60 FPS · BC1 块级差分流",
    heroTitle: "点一下，免重编为你的 BotBod 热刷全新 60 FPS 灵魂",
    heroDesc: "全部角色均已通过纯黑居中归一化、分层柔体骨骼与三段式无缝衔接渲染、MMU 零拷贝热点前置及固件同源 C11 全帧零误差校验。支持直接通过浏览器 Web Serial 仅热刷 0xC20000 媒体分区。",
    filterAll: "全部角色",
    filterClassic7: "经典七重奏",
    filterBotbod: "BotBod 原创",
    searchPlaceholder: "搜索角色名或标签…",
    modeMedia: "极速热刷形象（推荐）",
    modeFull: "首次完整安装（固件+形象）",
    hintMedia: "极速热刷模式：仅向 0xC20000 媒体分区写入所选 .bbdv 文件（微雪 1.75C 在 921600 波特率下实测约 35~100 秒，依角色包体大小而定；浏览器若以较低波特率握手耗时会更长），绝不擦除已烧录固件、Wi-Fi 与 NVS 配对配置。",
    hintFull: "首次完整安装模式：按五分片真实偏移烧录引导、分区表、OTA、固件与所选角色媒体包，严格跳过 NVS [0x11000, 0x1D000) 保护区间。",
    btnPreview: "7 态预览",
    btnFlashMedia: "热刷此角色",
    btnFlashFull: "完整烧录此角色",
    btnChecking: "安全校验中…",
    btnBlocked: "清单校验未通过",
    stagePreviewLabel: "查看 7 态三段式预览：",
    unsupported: "请使用桌面端 Chrome 或 Edge（支持 Web Serial）",
    notAllowed: "Web Serial 需在 https 或 localhost 安全上下文运行",
    verifiedBadge: "C11 全帧 0 误差",
    mmuLabel: "MMU 零拷贝",
    framesUnit: "帧",
    estPrefix: "热刷约 ",
    estSuffix: " 秒",
    fullEstPrefix: "完整安装约 ",
    fullEstSuffix: " 秒",
    fullEstFwPrefix: "含 ",
    fullEstFwSuffix: " MiB 固件",
    fullEstFallback: "含完整固件五分片",
    emptySearch: "没有匹配该筛选条件的角色，请清空关键词重试。",
    loadFailed: "无法加载角色目录，请确认通过本地或静态 HTTP 服务访问（勿用 file:// 直接打开）：",
    manifestBlocked: "清单安全校验已拦截以下角色（对应按钮已锁定禁用）：",
    flashErasing: "正在擦除闪存，请勿拔出 USB 线…",
    flashConnected: "已连接开发板，正在烧录：",
    flashDone: "烧录完成！若板卡未自动重启，请轻按复位或重插 USB，开机即享 60 FPS 新形象。",
    modalClose: "关闭预览",
    modalSheetTitle: "7 态三段式 60 FPS 实拍连拍（起势 / 循环 / 收势）",
    metricSize: "媒体流体积",
    metricPeak: "单帧峰值",
    metricMmu: "MMU 热点命中",
    metricVerify: "C11 逐帧核验",
    metricOffset: "目标分区偏移",
    metricSha: "SHA-256 校验",
    cliHeading: "也支持命令行纯热刷换装（连接 USB 后单条命令直刷，无需压测等待）",
    footerNote: "提示：请先关闭其他占用串口的终端工具再点击热刷；所有清单均须先通过 NVS 区间 [0x11000, 0x1D000) 预检门控后方可解锁烧录。",
  },
  en: {
    pageTitle: "BotBod 60 FPS Avatar Gallery · Instant Hot-Flash",
    brandTitle: "BotBod 60 FPS Avatar Gallery",
    brandSub: "One-click BBDV01 hot-flash for Waveshare ESP32-S3-Touch-AMOLED-1.75C",
    navFlasher: "Full Web Flasher",
    navConsole: "BotBod Console",
    heroKicker: "466×466 AMOLED · Native 60 FPS · BC1 Block Delta Stream",
    heroTitle: "One-click 60 FPS avatar hot-swap for your BotBod",
    heroDesc: "Every character is normalized on pitch-black AMOLED canvas, rendered with 3-stage seamless loops, MMU hot-intro placement, and bit-exact C11 host decoder verification. Hot-flash only the 0xC20000 media partition straight from Chrome or Edge.",
    filterAll: "All Avatars",
    filterClassic7: "Classic 7 Set",
    filterBotbod: "BotBod Originals",
    searchPlaceholder: "Search avatar or tag…",
    modeMedia: "Hot-Flash Avatar Only",
    modeFull: "Full Install (FW + Avatar)",
    hintMedia: "Hot-flash mode writes only the selected .bbdv stream to 0xC20000 (~35–100 s measured at 921600 baud depending on pack size; lower browser baud rates take longer). Existing firmware, Wi-Fi and NVS pairing stay untouched.",
    hintFull: "Full install mode writes all 5 partition-offset images (bootloader, partition table, OTA, app, and avatar) while strictly protecting NVS [0x11000, 0x1D000).",
    btnPreview: "7-State Sheet",
    btnFlashMedia: "Hot-Flash Avatar",
    btnFlashFull: "Install Full Pack",
    btnChecking: "Verifying…",
    btnBlocked: "Manifest Blocked",
    stagePreviewLabel: "Inspect 7-state preview for ",
    unsupported: "Use desktop Chrome or Edge for Web Serial",
    notAllowed: "Web Serial requires https or localhost",
    verifiedBadge: "C11 0-Error Verified",
    mmuLabel: "MMU Zero-Copy",
    framesUnit: "frames",
    estPrefix: "~",
    estSuffix: "s hot-flash",
    fullEstPrefix: "~",
    fullEstSuffix: "s full",
    fullEstFwPrefix: "incl. ",
    fullEstFwSuffix: " MiB FW",
    fullEstFallback: "full 5-part install",
    emptySearch: "No avatars match your filter.",
    loadFailed: "Could not load avatar catalog. Serve web/ over http://localhost instead of file:// — ",
    manifestBlocked: "Manifest safety check blocked flashing for: ",
    flashErasing: "Erasing flash, keep USB connected…",
    flashConnected: "Connected to board, flashing: ",
    flashDone: "Flash finished! Reboot or replug USB if needed to enjoy your new 60 FPS avatar.",
    modalClose: "Close",
    modalSheetTitle: "7-State Three-Stage 60 FPS Contact Sheet (Intro / Loop / Outro)",
    metricSize: "Stream Size",
    metricPeak: "Peak Frame",
    metricMmu: "MMU Hot Frames",
    metricVerify: "C11 Verification",
    metricOffset: "Partition Offset",
    metricSha: "SHA-256",
    cliHeading: "Prefer terminal hot-flash over USB? Flash directly without running benchmarks:",
    footerNote: "Close any serial monitor before clicking flash. Every manifest must pass strict NVS [0x11000, 0x1D000) pre-validation before its flash button unlocks.",
  },
};

export function pickText(lang, key) {
  const dict = GALLERY_TEXT[lang] ?? GALLERY_TEXT["zh-CN"];
  return dict[key] ?? GALLERY_TEXT["zh-CN"][key] ?? key;
}

export function filterAvatars(avatars, { series = "all", query = "" } = {}) {
  if (!Array.isArray(avatars)) return [];
  const normSeries = String(series || "all").toLowerCase();
  const q = String(query || "").trim().toLowerCase();
  return avatars.filter((item) => {
    if (normSeries !== "all" && String(item.series || "").toLowerCase() !== normSeries) {
      return false;
    }
    if (!q) return true;
    const haystack = [
      item.pack_id,
      item.name_zh,
      item.name_en,
      item.tagline_zh,
      item.tagline_en,
      ...(Array.isArray(item.tags_zh) ? item.tags_zh : []),
      ...(Array.isArray(item.tags_en) ? item.tags_en : []),
    ]
      .filter(Boolean)
      .join(" ")
      .toLowerCase();
    return haystack.includes(q);
  });
}

export function resolveAvatarManifest(avatar, mode = MEDIA_ONLY_MODE, boardPrefix = DEFAULT_BOARD_PREFIX) {
  if (!avatar || typeof avatar !== "object") {
    throw new Error("avatar entry must be an object");
  }
  const rel = mode === FULL_INSTALL_MODE ? avatar.full_manifest : avatar.media_manifest;
  if (typeof rel !== "string" || !rel.trim()) {
    throw new Error(`avatar ${avatar.pack_id ?? "?"} missing manifest for mode ${mode}`);
  }
  return `${boardPrefix}${rel}`;
}

export function validateAvatarManifestPayload(manifest, catalog, mode = MEDIA_ONLY_MODE) {
  const options = {};
  if (catalog?.nvs_range) options.nvsRange = catalog.nvs_range;
  if (catalog?.partition_table_offset !== undefined && catalog?.partition_table_offset !== null) {
    options.partitionTableOffset = catalog.partition_table_offset;
  }
  validateManifest(manifest, options);

  if (mode === MEDIA_ONLY_MODE) {
    if (manifest.new_install_prompt_erase !== false) {
      throw new Error("media-only hot-flash manifest must set new_install_prompt_erase=false");
    }
    const parts = manifest.builds?.[0]?.parts ?? [];
    const expectedOffset = Number(catalog?.media_offset ?? 0xc20000);
    if (parts.length !== 1 || parts[0].offset !== expectedOffset) {
      throw new Error(
        `media-only hot-flash manifest must contain exactly one part at 0x${expectedOffset.toString(16)}`,
      );
    }
  }
  return true;
}

export function formatFlashEstimate(avatar, mode, lang, catalog = null) {
  const sizeMb = Number(avatar?.size_mb);
  if (mode === FULL_INSTALL_MODE) {
    const fwMb = Number(catalog?.fw_size_mb);
    const fullSec = Number.isFinite(Number(avatar?.est_full_flash_sec))
      ? Number(avatar.est_full_flash_sec)
      : Number.isFinite(sizeMb) && sizeMb > 0 && Number.isFinite(fwMb) && fwMb > 0
        ? Math.max(15, Math.round((sizeMb + fwMb) / FLASH_THROUGHPUT_MIB_PER_SEC))
        : null;
    if (fullSec !== null && Number.isFinite(fwMb) && fwMb > 0) {
      const fwNote = `${pickText(lang, "fullEstFwPrefix")}${fwMb.toFixed(2)}${pickText(lang, "fullEstFwSuffix")}`;
      return `${pickText(lang, "fullEstPrefix")}${fullSec}${pickText(lang, "fullEstSuffix")} (${fwNote})`;
    }
    if (fullSec !== null) {
      return `${pickText(lang, "fullEstPrefix")}${fullSec}${pickText(lang, "fullEstSuffix")}`;
    }
    return pickText(lang, "fullEstFallback");
  }
  const mediaSec = Number.isFinite(Number(avatar?.est_flash_sec))
    ? Number(avatar.est_flash_sec)
    : Number.isFinite(sizeMb) && sizeMb > 0
      ? Math.max(10, Math.round(sizeMb / FLASH_THROUGHPUT_MIB_PER_SEC))
      : 45;
  return `${pickText(lang, "estPrefix")}${mediaSec}${pickText(lang, "estSuffix")}`;
}

// 并发预检当前模式下所有角色清单，返回 Map<manifestUrl, { ok, error?, payload? }>。
export async function prevalidateModeManifests(
  avatars,
  catalog,
  mode,
  {
    fetchImpl = (...args) => globalThis.fetch(...args),
    boardPrefix = DEFAULT_BOARD_PREFIX,
    cache = new Map(),
  } = {},
) {
  const list = Array.isArray(avatars) ? avatars : [];
  const tasks = list.map(async (avatar) => {
    let url;
    try {
      url = resolveAvatarManifest(avatar, mode, boardPrefix);
    } catch (err) {
      return [avatar?.pack_id ?? "", { ok: false, error: err.message }];
    }
    if (cache.has(url)) {
      return [url, cache.get(url)];
    }
    try {
      const res = await fetchImpl(url);
      if (!res || !res.ok) {
        throw new Error(`HTTP ${res?.status ?? "ERR"} (${url})`);
      }
      const payload = await res.json();
      validateAvatarManifestPayload(payload, catalog, mode);
      const result = { ok: true, payload };
      cache.set(url, result);
      return [url, result];
    } catch (err) {
      const result = { ok: false, error: err?.message || String(err) };
      cache.set(url, result);
      return [url, result];
    }
  });
  const pairs = await Promise.all(tasks);
  return new Map(pairs);
}

function el(doc, tag, className = "", text = "") {
  const node = doc.createElement(tag);
  if (className) node.className = className;
  if (text) node.textContent = text;
  return node;
}

function createInstallButton(
  doc,
  { manifestUrl, buttonLabel, lang, disabled = false, onActivate = null },
) {
  const installer = doc.createElement("esp-web-install-button");
  // 只有清单预检通过且未禁用时才向底层刷机组件暴露 manifest 属性，从源头杜绝异步绕过。
  if (!disabled && manifestUrl) {
    installer.setAttribute("manifest", manifestUrl);
  }
  const btn = el(doc, "button", "btn primary", buttonLabel);
  btn.type = "button";
  btn.slot = "activate";
  btn.disabled = disabled;
  if (onActivate && !disabled) {
    btn.addEventListener("click", onActivate);
  }
  const unsupported = el(doc, "span", "unsupported-note", pickText(lang, "unsupported"));
  unsupported.slot = "unsupported";
  const notAllowed = el(doc, "span", "unsupported-note", pickText(lang, "notAllowed"));
  notAllowed.slot = "not-allowed";
  installer.append(btn, unsupported, notAllowed);
  return installer;
}

export async function bootAvatarGallery({
  doc = globalThis.document,
  win = globalThis.window,
  fetchImpl = (...args) => globalThis.fetch(...args),
  catalogPath = DEFAULT_CATALOG_PATH,
  boardPrefix = DEFAULT_BOARD_PREFIX,
} = {}) {
  if (!doc) return null;

  let lang = "zh-CN";
  let hasSavedLang = false;
  try {
    const saved = win?.localStorage?.getItem("botbod-avatar-gallery-lang");
    if (saved === "zh-CN" || saved === "en") {
      lang = saved;
      hasSavedLang = true;
    }
  } catch {
    // 忽略被策略禁用的存储访问
  }
  if (!hasSavedLang) {
    const browserLang = String(win?.navigator?.languages?.[0] ?? win?.navigator?.language ?? "").trim();
    if (browserLang && !/^zh\b/i.test(browserLang)) {
      lang = "en";
    }
  }
  // 同步运行期共享国际化词表语言，保证 manifest-validator 与 flasher-hooks 报错语言一致
  setLanguage(lang);

  let series = "all";
  let query = "";
  let mode = MEDIA_ONLY_MODE;
  let catalog = null;
  let activeAvatar = null;
  let modalAvatar = null;
  let lastTriggerEl = null;
  let validationEpoch = 0;
  const manifestState = new Map();

  const byId = (id) => doc.getElementById(id);
  const gridEl = byId("avatar-grid");
  const statusEl = byId("gallery-status");
  const hintEl = byId("mode-hint");
  const searchEl = byId("avatar-search");
  const modalBackdrop = byId("avatar-modal");
  const cliCodeEl = byId("cli-command");

  const setStatus = (text, kind = "") => {
    if (!statusEl) return;
    statusEl.textContent = text;
    statusEl.className = kind ? `status-banner ${kind}` : "status-banner";
    statusEl.hidden = !text;
  };

  const getManifestStatus = (avatar, targetMode) => {
    try {
      const url = resolveAvatarManifest(avatar, targetMode, boardPrefix);
      return { url, state: manifestState.get(url) ?? null };
    } catch (err) {
      return { url: "", state: { ok: false, error: err.message } };
    }
  };

  if (win && "SerialPort" in win && !win[HOOKS_INSTALLED_FLAG]) {
    win[HOOKS_INSTALLED_FLAG] = true;
    installFlasherHooks({
      getSelection: () => ({
        usb: catalog?.usb ?? ["303a:1001"],
        minFlashBytes: catalog?.min_flash_bytes ?? 32636928,
      }),
      onErase: () => {
        setStatus(pickText(lang, "flashErasing"), "");
      },
      onWrite: () => {
        if (activeAvatar) {
          const name = lang === "en" ? activeAvatar.name_en : activeAvatar.name_zh;
          setStatus(`${pickText(lang, "flashConnected")}${name} (${activeAvatar.bbdv_file})`, "");
        }
      },
      onInstalled: () => {
        setStatus(pickText(lang, "flashDone"), "ok");
      },
      dialog: {
        transferLines: () => [message("transfer.noTouch")],
        onFinished: () => {
          setStatus(pickText(lang, "flashDone"), "ok");
        },
      },
    });
  }

  const updateStaticLabels = () => {
    setLanguage(lang);
    if (doc.documentElement) doc.documentElement.lang = lang;
    doc.title = pickText(lang, "pageTitle");
    const pairs = [
      ["brand-title", "brandTitle"],
      ["brand-sub", "brandSub"],
      ["nav-flasher", "navFlasher"],
      ["nav-console", "navConsole"],
      ["hero-kicker", "heroKicker"],
      ["hero-title", "heroTitle"],
      ["hero-desc", "heroDesc"],
      ["filter-all", "filterAll"],
      ["filter-classic7", "filterClassic7"],
      ["filter-botbod", "filterBotbod"],
      ["mode-media", "modeMedia"],
      ["mode-full", "modeFull"],
      ["cli-heading", "cliHeading"],
      ["footer-note", "footerNote"],
    ];
    for (const [id, key] of pairs) {
      const node = byId(id);
      if (node) node.textContent = pickText(lang, key);
    }
    if (searchEl) searchEl.placeholder = pickText(lang, "searchPlaceholder");
    if (hintEl) {
      hintEl.textContent = pickText(lang, mode === FULL_INSTALL_MODE ? "hintFull" : "hintMedia");
      hintEl.className = mode === FULL_INSTALL_MODE ? "mode-hint warn" : "mode-hint";
    }
    for (const btn of doc.querySelectorAll("[data-gallery-lang]")) {
      btn.setAttribute("aria-pressed", String(btn.dataset.galleryLang === lang));
    }
    for (const btn of doc.querySelectorAll("[data-series]")) {
      btn.setAttribute("aria-pressed", String(btn.dataset.series === series));
    }
    for (const btn of doc.querySelectorAll("[data-mode]")) {
      btn.setAttribute("aria-pressed", String(btn.dataset.mode === mode));
    }
  };

  const updateCliSnippet = (avatar) => {
    if (!cliCodeEl || !avatar) return;
    const bbdvPath = `var/${avatar.bbdv_file}`;
    cliCodeEl.textContent = mode === FULL_INSTALL_MODE
      ? `.venv/bin/python var/flash_and_bench.py --flash --media ${bbdvPath} --baud 921600 --no-bench`
      : `.venv/bin/python var/flash_and_bench.py --media-only --media ${bbdvPath} --baud 921600 --no-bench`;
  };

  const resolveButtonProps = (avatar) => {
    const { url, state } = getManifestStatus(avatar, mode);
    if (!state) {
      return {
        manifestUrl: "",
        disabled: true,
        buttonLabel: pickText(lang, "btnChecking"),
      };
    }
    if (!state.ok) {
      return {
        manifestUrl: "",
        disabled: true,
        buttonLabel: pickText(lang, "btnBlocked"),
      };
    }
    return {
      manifestUrl: url,
      disabled: false,
      buttonLabel: pickText(lang, mode === FULL_INSTALL_MODE ? "btnFlashFull" : "btnFlashMedia"),
    };
  };

  const closeModal = () => {
    modalAvatar = null;
    if (modalBackdrop) {
      modalBackdrop.hidden = true;
      modalBackdrop.replaceChildren();
    }
    if (lastTriggerEl && typeof lastTriggerEl.focus === "function") {
      try {
        lastTriggerEl.focus();
      } catch {}
    }
    lastTriggerEl = null;
  };

  const openModal = (avatar, triggerEl = null) => {
    if (!modalBackdrop) return;
    if (triggerEl) lastTriggerEl = triggerEl;
    modalAvatar = avatar;
    updateCliSnippet(avatar);

    const panel = el(doc, "div", "modal-panel");
    const top = el(doc, "div", "modal-top");
    const titleBox = el(doc, "div");
    const title = el(
      doc,
      "h2",
      "modal-title",
      lang === "en" ? `${avatar.name_en} (${avatar.name_zh})` : `${avatar.name_zh} · ${avatar.name_en}`,
    );
    const sub = el(doc, "p", "card-tagline", lang === "en" ? avatar.tagline_en : avatar.tagline_zh);
    titleBox.append(title, sub);

    const closeBtn = el(doc, "button", "btn", pickText(lang, "modalClose"));
    closeBtn.type = "button";
    closeBtn.addEventListener("click", closeModal);
    top.append(titleBox, closeBtn);

    const metaGrid = el(doc, "div", "modal-meta-grid");
    const sizeText = `${Number(avatar.size_mb || 0).toFixed(2)} MiB (${formatFlashEstimate(avatar, mode, lang, catalog)})`;
    const peakKib = `${(Number(avatar.max_frame_bytes || 0) / 1024).toFixed(1)} KiB`;
    const metrics = [
      [pickText(lang, "metricSize"), sizeText],
      [pickText(lang, "metricPeak"), peakKib],
      [pickText(lang, "metricMmu"), `${avatar.mmu_hit_frames} / ${avatar.frame_count} ${pickText(lang, "framesUnit")}`],
      [pickText(lang, "metricVerify"), `${avatar.c_verified_frames}/${avatar.frame_count} ${pickText(lang, "verifiedBadge")}`],
      [pickText(lang, "metricOffset"), catalog?.media_offset_hex ?? "0xC20000"],
      [pickText(lang, "metricSha"), `${String(avatar.sha256 || "").slice(0, 12)}…`],
    ];
    for (const [label, val] of metrics) {
      const box = el(doc, "div", "metric-box");
      box.append(el(doc, "div", "metric-label", label), el(doc, "div", "metric-val", val));
      metaGrid.append(box);
    }

    const sheetHeading = el(doc, "p", "metric-label", pickText(lang, "modalSheetTitle"));
    const sheetWrap = el(doc, "div", "sheet-wrap");
    if (avatar.sheet) {
      const img = doc.createElement("img");
      img.src = `${boardPrefix}${avatar.sheet}`;
      img.alt = `${avatar.name_zh} 7-state preview sheet`;
      sheetWrap.append(img);
    }

    const footer = el(doc, "div", "modal-footer");
    const fileHint = el(doc, "span", "metric-label", `${avatar.bbdv_file} · 466×466 @ ${avatar.fps} FPS`);
    const btnProps = resolveButtonProps(avatar);
    const installBtn = createInstallButton(doc, {
      ...btnProps,
      lang,
      onActivate: () => {
        activeAvatar = avatar;
        updateCliSnippet(avatar);
      },
    });
    footer.append(fileHint, installBtn);

    panel.append(top, metaGrid, sheetHeading, sheetWrap, footer);
    modalBackdrop.replaceChildren(panel);
    modalBackdrop.hidden = false;
    if (typeof closeBtn.focus === "function") {
      closeBtn.focus();
    }
  };

  const renderGrid = () => {
    if (!gridEl || !catalog) return;
    const filtered = filterAvatars(catalog.avatars, { series, query });
    if (!filtered.length) {
      gridEl.replaceChildren(el(doc, "p", "status-banner", pickText(lang, "emptySearch")));
      return;
    }

    const cards = filtered.map((avatar) => {
      const card = el(doc, "article", "avatar-card");
      card.style.setProperty("--card-accent", avatar.accent || "#5b8ff9");

      const stage = el(doc, "button", "avatar-stage");
      stage.type = "button";
      const displayName = lang === "en" ? avatar.name_en : avatar.name_zh;
      stage.setAttribute("aria-label", `${pickText(lang, "stagePreviewLabel")}${displayName}`);
      stage.addEventListener("click", () => openModal(avatar, stage));
      const bezel = el(doc, "div", "amoled-bezel");
      const screen = el(doc, "div", "amoled-screen");
      if (avatar.thumb) {
        const img = doc.createElement("img");
        img.src = `${boardPrefix}${avatar.thumb}`;
        img.alt = displayName;
        img.loading = "lazy";
        screen.append(img);
      }
      bezel.append(screen);
      stage.append(
        el(doc, "span", "fps-pill", `${avatar.width}P · ${avatar.fps} FPS`),
        el(doc, "span", "size-pill", `${Number(avatar.size_mb || 0).toFixed(1)} MiB`),
        bezel,
      );

      const body = el(doc, "div", "card-body");
      const head = el(doc, "div", "card-head");
      head.append(
        el(doc, "h3", "card-title", displayName),
        el(doc, "span", "card-subname", lang === "en" ? avatar.name_zh : avatar.name_en),
      );
      const tagline = el(doc, "p", "card-tagline", lang === "en" ? avatar.tagline_en : avatar.tagline_zh);

      const tagRow = el(doc, "div", "tag-row");
      const tags = lang === "en" ? avatar.tags_en : avatar.tags_zh;
      for (const tag of tags || []) {
        tagRow.append(el(doc, "span", "tag", tag));
      }

      const metricsRow = el(doc, "div", "card-metrics");
      metricsRow.append(
        el(doc, "span", "", `${pickText(lang, "mmuLabel")} ${avatar.mmu_hit_frames} ${pickText(lang, "framesUnit")}`),
        el(doc, "span", "", formatFlashEstimate(avatar, mode, lang, catalog)),
      );

      const actions = el(doc, "div", "card-actions");
      const previewBtn = el(doc, "button", "btn", pickText(lang, "btnPreview"));
      previewBtn.type = "button";
      previewBtn.addEventListener("click", () => openModal(avatar, previewBtn));

      const btnProps = resolveButtonProps(avatar);
      const installBtn = createInstallButton(doc, {
        ...btnProps,
        lang,
        onActivate: () => {
          activeAvatar = avatar;
          updateCliSnippet(avatar);
        },
      });
      actions.append(previewBtn, installBtn);

      body.append(head, tagline, tagRow, metricsRow, actions);
      card.append(stage, body);
      return card;
    });

    gridEl.replaceChildren(...cards);
    if (!activeAvatar && filtered[0]) {
      updateCliSnippet(filtered[0]);
    }
  };

  const refreshModeValidation = async (targetMode) => {
    if (!catalog?.avatars?.length) return;
    const epoch = ++validationEpoch;
    renderGrid();
    if (modalAvatar) openModal(modalAvatar);

    const results = await prevalidateModeManifests(catalog.avatars, catalog, targetMode, {
      fetchImpl,
      boardPrefix,
      cache: manifestState,
    });
    if (epoch !== validationEpoch) return;

    const blockedNames = [];
    for (const avatar of catalog.avatars) {
      const { url } = getManifestStatus(avatar, targetMode);
      const st = results.get(url) ?? manifestState.get(url);
      if (!st || !st.ok) {
        const label = lang === "en" ? avatar.name_en : avatar.name_zh;
        blockedNames.push(`${label} (${st?.error ?? "invalid"})`);
      }
    }

    if (blockedNames.length) {
      setStatus(`${pickText(lang, "manifestBlocked")}${blockedNames.join("；")}`, "error");
    } else {
      setStatus("");
    }
    renderGrid();
    if (modalAvatar) openModal(modalAvatar);
  };

  for (const btn of doc.querySelectorAll("[data-gallery-lang]")) {
    btn.addEventListener("click", () => {
      lang = btn.dataset.galleryLang;
      try {
        win?.localStorage?.setItem("botbod-avatar-gallery-lang", lang);
      } catch {}
      updateStaticLabels();
      renderGrid();
      if (modalAvatar) openModal(modalAvatar);
    });
  }

  for (const btn of doc.querySelectorAll("[data-series]")) {
    btn.addEventListener("click", () => {
      series = btn.dataset.series;
      updateStaticLabels();
      renderGrid();
    });
  }

  for (const btn of doc.querySelectorAll("[data-mode]")) {
    btn.addEventListener("click", () => {
      mode = btn.dataset.mode;
      updateStaticLabels();
      if (activeAvatar || catalog?.avatars?.[0]) {
        updateCliSnippet(activeAvatar || catalog.avatars[0]);
      }
      void refreshModeValidation(mode);
    });
  }

  searchEl?.addEventListener("input", () => {
    query = searchEl.value;
    renderGrid();
  });

  modalBackdrop?.addEventListener("click", (evt) => {
    if (evt.target === modalBackdrop) closeModal();
  });

  doc.addEventListener("keydown", (evt) => {
    if (evt.key === "Escape" && modalAvatar) closeModal();
  });

  updateStaticLabels();

  try {
    const res = await fetchImpl(catalogPath);
    if (!res || !res.ok) {
      throw new Error(`HTTP ${res?.status ?? "ERR"}`);
    }
    catalog = await res.json();
    await refreshModeValidation(mode);
  } catch (err) {
    setStatus(`${pickText(lang, "loadFailed")}${err.message}`, "error");
  }

  return {
    getCatalog: () => catalog,
    getMode: () => mode,
    getManifestStatus: (avatar, targetMode = mode) => getManifestStatus(avatar, targetMode).state,
    refreshModeValidation,
  };
}

if (typeof globalThis.document !== "undefined" && globalThis.document.getElementById("avatar-grid")) {
  void bootAvatarGallery();
}
