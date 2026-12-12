// BotBod 466x466 60 FPS 角色画廊与 Web Serial 受 NVS 保护热刷控制器
// 严格遵循纯文本安全节点构建、先过清单门控再启用烧录按钮的双重防护机制。

import {
  AVATAR_LOCALE_META,
  STRINGS as GALLERY_STRINGS,
  getAvatarLocaleMeta,
  initLanguage as initGalleryLanguage,
  pickText,
  setLanguage as setGalleryLanguage,
  translateGallery,
} from "./avatars-i18n.js";
import { installFlasherHooks } from "./flasher-hooks.js";
import { message, setLanguage as setFlasherLanguage } from "./i18n.js";
import { validateManifest } from "./manifest-validator.js";

export const DEFAULT_CATALOG_PATH = "firmware/botbod-waveshare-s3-175c/avatars/catalog.json";
export const DEFAULT_BOARD_PREFIX = "firmware/botbod-waveshare-s3-175c/";
export const MEDIA_ONLY_MODE = "media";
export const FULL_INSTALL_MODE = "full";
const FLASH_THROUGHPUT_MIB_PER_SEC = 0.148;
const HOOKS_INSTALLED_FLAG = Symbol.for("botbod.avatarGallery.flasherHooksInstalled");

export const GALLERY_TEXT = GALLERY_STRINGS;
export { pickText };

export function filterAvatars(avatars, { series = "all", query = "" } = {}) {
  if (!Array.isArray(avatars)) return [];
  const normSeries = String(series || "all").toLowerCase();
  const q = String(query || "").trim().toLowerCase();
  return avatars.filter((item) => {
    if (normSeries !== "all" && String(item.series || "").toLowerCase() !== normSeries) {
      return false;
    }
    if (!q) return true;
    const builtin = Object.hasOwn(AVATAR_LOCALE_META, item.pack_id)
      ? AVATAR_LOCALE_META[item.pack_id]
      : null;
    const haystack = [
      item.pack_id,
      item.name_zh,
      item.name_en,
      item.name_ja,
      item.tagline_zh,
      item.tagline_en,
      item.tagline_ja,
      ...(Array.isArray(item.tags_zh) ? item.tags_zh : []),
      ...(Array.isArray(item.tags_en) ? item.tags_en : []),
      ...(Array.isArray(item.tags_ja) ? item.tags_ja : []),
      builtin?.["zh-CN"]?.name,
      builtin?.en?.name,
      builtin?.ja?.name,
      builtin?.["zh-CN"]?.tagline,
      builtin?.en?.tagline,
      builtin?.ja?.tagline,
      ...(builtin?.["zh-CN"]?.tags ?? []),
      ...(builtin?.en?.tags ?? []),
      ...(builtin?.ja?.tags ?? []),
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

function readWindowStorage(win) {
  try {
    return win?.localStorage ?? null;
  } catch {
    return null;
  }
}

function readWindowLanguages(win) {
  try {
    const nav = win?.navigator;
    if (!nav) return [];
    if (Array.isArray(nav.languages) && nav.languages.length > 0) return nav.languages;
    return nav.language ? [nav.language] : [];
  } catch {
    return [];
  }
}

function readWindowSearch(win) {
  try {
    return win?.location?.search ?? "";
  } catch {
    return "";
  }
}

export async function bootAvatarGallery({
  doc = globalThis.document,
  win = globalThis.window,
  fetchImpl = (...args) => globalThis.fetch(...args),
  catalogPath = DEFAULT_CATALOG_PATH,
  boardPrefix = DEFAULT_BOARD_PREFIX,
} = {}) {
  if (!doc) return null;

  const storage = readWindowStorage(win);
  let lang = initGalleryLanguage({
    storage,
    search: readWindowSearch(win),
    languages: readWindowLanguages(win),
  });
  // 同步运行期共享国际化词表语言，保证 manifest-validator 与 flasher-hooks 报错语言一致
  setFlasherLanguage(lang);

  let series = "all";
  let query = "";
  let mode = MEDIA_ONLY_MODE;
  let catalog = null;
  let activeAvatar = null;
  let modalAvatar = null;
  let lastTriggerEl = null;
  let validationEpoch = 0;
  let lastBlockedItems = [];
  let lastLoadError = "";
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

  const renderBlockedBanner = () => {
    if (lastLoadError) {
      setStatus(`${pickText(lang, "loadFailed")}${lastLoadError}`, "error");
      return;
    }
    if (!lastBlockedItems.length) {
      setStatus("");
      return;
    }
    const sep = pickText(lang, "listSeparator");
    const fallbackReason = pickText(lang, "manifestInvalidFallback");
    const summary = lastBlockedItems
      .map(({ avatar, error }) => `${getAvatarLocaleMeta(avatar, lang).name} (${error || fallbackReason})`)
      .join(sep);
    setStatus(`${pickText(lang, "manifestBlocked")}${summary}`, "error");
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
          const meta = getAvatarLocaleMeta(activeAvatar, lang);
          setStatus(`${pickText(lang, "flashConnected")}${meta.name} (${activeAvatar.bbdv_file})`, "");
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
    setFlasherLanguage(lang);
    translateGallery(doc);
    // 同时兼容无 data-i18n 属性的最小测试 mock DOM
    const idPairs = [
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
    for (const [id, key] of idPairs) {
      const node = byId(id);
      if (node) node.textContent = pickText(lang, key);
    }
    if (searchEl) searchEl.placeholder = pickText(lang, "searchPlaceholder");
    if (hintEl) {
      hintEl.textContent = pickText(lang, mode === FULL_INSTALL_MODE ? "hintFull" : "hintMedia");
      hintEl.className = mode === FULL_INSTALL_MODE ? "mode-hint warn" : "mode-hint";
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
    const dir = "web/firmware/botbod-waveshare-s3-175c";
    const bbdvPath = `${dir}/${avatar.bbdv_file}`;
    cliCodeEl.textContent = mode === FULL_INSTALL_MODE
      ? `python -m esptool --chip esp32s3 -b 921600 write-flash 0x0 ${dir}/bootloader.bin 0x10000 ${dir}/partition-table.bin 0x1D000 ${dir}/ota_data_initial.bin 0x20000 ${dir}/botbod-esp32.bin 0xC20000 ${bbdvPath}`
      : `python -m esptool --chip esp32s3 -b 921600 write-flash 0xC20000 ${bbdvPath}`;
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

    const meta = getAvatarLocaleMeta(avatar, lang);
    const modalHeading = meta.subname ? `${meta.name} · ${meta.subname}` : meta.name;

    const panel = el(doc, "div", "modal-panel");
    const top = el(doc, "div", "modal-top");
    const titleBox = el(doc, "div");
    const title = el(doc, "h2", "modal-title", modalHeading);
    const sub = el(doc, "p", "card-tagline", meta.tagline);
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
      img.alt = pickText(lang, "modalSheetAlt", { name: meta.name });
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
      const meta = getAvatarLocaleMeta(avatar, lang);
      const card = el(doc, "article", "avatar-card");
      card.style.setProperty("--card-accent", avatar.accent || "#5b8ff9");

      const stage = el(doc, "button", "avatar-stage");
      stage.type = "button";
      stage.setAttribute("aria-label", `${pickText(lang, "stagePreviewLabel")}${meta.name}`);
      stage.addEventListener("click", () => openModal(avatar, stage));
      const bezel = el(doc, "div", "amoled-bezel");
      const screen = el(doc, "div", "amoled-screen");
      if (avatar.thumb) {
        const img = doc.createElement("img");
        img.src = `${boardPrefix}${avatar.thumb}`;
        img.alt = meta.name;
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
        el(doc, "h3", "card-title", meta.name),
        el(doc, "span", "card-subname", meta.subname),
      );
      const tagline = el(doc, "p", "card-tagline", meta.tagline);

      const tagRow = el(doc, "div", "tag-row");
      for (const tag of meta.tags || []) {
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

    const blocked = [];
    for (const avatar of catalog.avatars) {
      const { url } = getManifestStatus(avatar, targetMode);
      const st = results.get(url) ?? manifestState.get(url);
      if (!st || !st.ok) {
        blocked.push({ avatar, error: st?.error || "" });
      }
    }
    lastBlockedItems = blocked;
    renderBlockedBanner();
    renderGrid();
    if (modalAvatar) openModal(modalAvatar);
  };

  const applyLanguageChoice = (nextLang) => {
    lang = setGalleryLanguage(nextLang, {
      storage,
      history: win?.history,
      location: win?.location,
    });
    setFlasherLanguage(lang);
    updateStaticLabels();
    renderBlockedBanner();
    renderGrid();
    if (modalAvatar) openModal(modalAvatar);
  };

  for (const selectEl of doc.querySelectorAll("[data-lang-select]")) {
    selectEl.addEventListener("change", () => {
      applyLanguageChoice(selectEl.value);
    });
  }

  for (const btn of doc.querySelectorAll("[data-gallery-lang]")) {
    btn.addEventListener("click", () => {
      applyLanguageChoice(btn.dataset.galleryLang);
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
    lastLoadError = "";
    await refreshModeValidation(mode);
  } catch (err) {
    lastLoadError = err.message;
    renderBlockedBanner();
  }

  return {
    getCatalog: () => catalog,
    getLanguage: () => lang,
    getMode: () => mode,
    getManifestStatus: (avatar, targetMode = mode) => getManifestStatus(avatar, targetMode).state,
    refreshModeValidation,
  };
}

if (typeof globalThis.document !== "undefined" && globalThis.document.getElementById("avatar-grid")) {
  void bootAvatarGallery();
}
