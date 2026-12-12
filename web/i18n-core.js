// BotBod Web 前端统一多语言基础设施模块（纯标准 ES 模块，零外部依赖）
// 供在线刷机台（index.html）、统一控制台（console.html）与 60 FPS 角色画廊（avatars.html）共用：
// 1. 统一标准语言码（zh-CN / en / ja）与归一化规则（未知语言国际兜底回退 en）；
// 2. 跨页面共享偏好存储键 botbod.ui.lang，首次读取时平滑迁移各类历史旧键；
// 3. 支持 URL 查询参数 ?lang=en|zh-CN|ja 最高优先级覆盖与浏览器首选语言自动探测；
// 4. 提供纯函数翻译器工厂与纯文本安全 DOM 批量渲染器（严禁当作 HTML 解析）。

export const SUPPORTED_LANGS = Object.freeze(["zh-CN", "en", "ja"]);
export const DEFAULT_LANG = "en";
export const UI_LANG_STORAGE_KEY = "botbod.ui.lang";
export const LANG_HEADER_NAME = "X-BotBod-Lang";

// 跨页面历史遗留存储键列表：首次读取共享键为空时依次尝试迁移写入 botbod.ui.lang。
export const DEFAULT_LEGACY_LANG_KEYS = Object.freeze([
  "botbod-flasher-language",
  "botbod-console-language",
  "botbod-avatar-gallery-lang",
  "botbod_lang",
  "botbod.lang",
  "botbod_console_lang",
]);

// 尝试将任意原始语言字符串归一化为标准语言码，无法识别时返回 null。
export function tryNormalizeLang(raw) {
  if (typeof raw !== "string") return null;
  const cleaned = raw.trim().toLowerCase().replace(/_/g, "-");
  if (!cleaned) return null;
  if (/^zh(?:-|$)/.test(cleaned)) return "zh-CN";
  if (/^en(?:-|$)/.test(cleaned)) return "en";
  if (/^ja(?:-|$)/.test(cleaned)) return "ja";
  return null;
}

// 统一语言归一化：未知或非法语言码一律回退至 fallback（默认 "en"）。
export function normalizeLang(raw, fallback = DEFAULT_LANG) {
  const matched = tryNormalizeLang(raw);
  if (matched) return matched;
  const safeFallback = tryNormalizeLang(fallback);
  return safeFallback ?? DEFAULT_LANG;
}

function getDefaultStorage() {
  try {
    return globalThis.window?.localStorage ?? globalThis.localStorage ?? null;
  } catch {
    return null;
  }
}

function getDefaultSearch() {
  try {
    return globalThis.location?.search ?? "";
  } catch {
    return "";
  }
}

function getDefaultNavigatorLanguages() {
  try {
    const nav = globalThis.navigator;
    if (!nav) return [];
    if (Array.isArray(nav.languages) && nav.languages.length > 0) {
      return nav.languages;
    }
    return nav.language ? [nav.language] : [];
  } catch {
    return [];
  }
}

function safeGetItem(storage, key) {
  if (!storage || typeof storage.getItem !== "function") return null;
  try {
    return storage.getItem(key);
  } catch {
    return null;
  }
}

function safeSetItem(storage, key, value) {
  if (!storage || typeof storage.setItem !== "function") return false;
  try {
    storage.setItem(key, value);
    return true;
  } catch {
    return false;
  }
}

// 从 URL 查询字符串中读取 ?lang=... 并归一化，不存在或非法时返回 null。
export function readLangFromSearch(search = getDefaultSearch()) {
  if (typeof search !== "string" || !search.trim()) return null;
  let query = search.trim();
  const qIndex = query.indexOf("?");
  if (qIndex >= 0) query = query.slice(qIndex + 1);
  const hashIndex = query.indexOf("#");
  if (hashIndex >= 0) query = query.slice(0, hashIndex);
  try {
    const params = new URLSearchParams(query);
    return tryNormalizeLang(params.get("lang"));
  } catch {
    return null;
  }
}

// 持久化标准语言码至跨页面共享存储键 botbod.ui.lang，非法语言码拒绝写入并返回 null。
export function persistLang(lang, { storage = getDefaultStorage() } = {}) {
  const normalized = tryNormalizeLang(lang);
  if (!normalized) return null;
  safeSetItem(storage, UI_LANG_STORAGE_KEY, normalized);
  return normalized;
}

// 当当前页面 URL 已显式携带 ?lang=... 查询参数时，通过 history.replaceState 同步更新参数值，
// 防止用户手动切换语言后再刷新页面时被旧 ?lang= 回弹覆盖。
export function syncLangToUrl(
  lang,
  {
    history = globalThis.history ?? null,
    location = globalThis.location ?? null,
  } = {},
) {
  const normalized = tryNormalizeLang(lang);
  if (!normalized) return false;
  if (!history || typeof history.replaceState !== "function" || !location) return false;
  try {
    const search = typeof location.search === "string" ? location.search : "";
    if (!search || !search.includes("lang=")) return false;
    const params = new URLSearchParams(search);
    if (!params.has("lang")) return false;
    if (params.get("lang") === normalized) return false;
    params.set("lang", normalized);
    const qs = params.toString();
    const pathname = typeof location.pathname === "string" ? location.pathname : "";
    const hash = typeof location.hash === "string" ? location.hash : "";
    const nextUrl = `${pathname}${qs ? `?${qs}` : ""}${hash}`;
    history.replaceState(history.state ?? null, "", nextUrl);
    return true;
  } catch {
    return false;
  }
}

// 按统一优先级探测初始语言：
// 1. URL 查询参数 ?lang=en|zh-CN|ja；
// 2. 共享存储键 botbod.ui.lang；
// 3. 历史旧键列表（命中后自动平滑迁移写入 botbod.ui.lang）；
// 4. 浏览器首选语言列表 navigator.languages / navigator.language；
// 5. 国际兜底默认语言 en。
// 兼容 detectInitialLang(legacyKeys, options) 与 detectInitialLang(options) 两种调用签名。
export function detectInitialLang(legacyKeysOrOptions = DEFAULT_LEGACY_LANG_KEYS, maybeOptions = {}) {
  let legacyKeys = DEFAULT_LEGACY_LANG_KEYS;
  let options = maybeOptions;

  if (Array.isArray(legacyKeysOrOptions)) {
    legacyKeys = legacyKeysOrOptions;
  } else if (legacyKeysOrOptions && typeof legacyKeysOrOptions === "object") {
    options = legacyKeysOrOptions;
    if (Array.isArray(options.legacyKeys)) {
      legacyKeys = options.legacyKeys;
    }
  }

  const storage = options.storage === undefined ? getDefaultStorage() : options.storage;
  const search = options.search === undefined ? getDefaultSearch() : options.search;
  const languages =
    options.languages === undefined ? getDefaultNavigatorLanguages() : options.languages;
  const fallbackLang = normalizeLang(options.defaultLang, DEFAULT_LANG);

  // 1. URL 查询参数 ?lang=... 最高优先级覆盖
  const fromUrl = readLangFromSearch(search);
  if (fromUrl) return fromUrl;

  // 2. 读取跨页面共享存储键 botbod.ui.lang
  const storedPrimary = tryNormalizeLang(safeGetItem(storage, UI_LANG_STORAGE_KEY));
  if (storedPrimary) return storedPrimary;

  // 3. 兼容迁移历史旧键，命中首个有效语言码即平滑写入共享键
  const seenKeys = new Set([UI_LANG_STORAGE_KEY]);
  for (const rawKey of legacyKeys) {
    const key = typeof rawKey === "string" ? rawKey.trim() : "";
    if (!key || seenKeys.has(key)) continue;
    seenKeys.add(key);
    const legacyVal = tryNormalizeLang(safeGetItem(storage, key));
    if (legacyVal) {
      safeSetItem(storage, UI_LANG_STORAGE_KEY, legacyVal);
      return legacyVal;
    }
  }

  // 4. 按浏览器语言偏好列表顺序探测
  if (Array.isArray(languages)) {
    for (const candidate of languages) {
      const matched = tryNormalizeLang(candidate);
      if (matched) return matched;
    }
  } else if (typeof languages === "string") {
    const matched = tryNormalizeLang(languages);
    if (matched) return matched;
  }

  // 5. 兜底回退英文
  return fallbackLang;
}

// 构造带占位符插值与多级回退机制的翻译函数。
// 回退顺序：当前语言词表 -> fallbackLang 词表 -> en 词表 -> 原样键名。
export function createTranslator(stringsMap, fallbackLang = DEFAULT_LANG, options = {}) {
  const safeMap = stringsMap && typeof stringsMap === "object" ? stringsMap : {};
  const normFallback = normalizeLang(fallbackLang, DEFAULT_LANG);
  const formatParam =
    typeof options.formatParam === "function" ? options.formatParam : (value) => String(value);
  let internalLang = normFallback;

  const getActiveLang = () =>
    typeof options.getLang === "function"
      ? normalizeLang(options.getLang(), normFallback)
      : internalLang;

  const lookup = (lang, key) => {
    const k = String(key);
    const table = Object.hasOwn(safeMap, lang) ? safeMap[lang] : null;
    if (table && Object.hasOwn(table, k)) return table[k];
    const fbTable = Object.hasOwn(safeMap, normFallback) ? safeMap[normFallback] : null;
    if (fbTable && Object.hasOwn(fbTable, k)) return fbTable[k];
    const enTable = Object.hasOwn(safeMap, "en") ? safeMap.en : null;
    if (enTable && Object.hasOwn(enTable, k)) return enTable[k];
    return k;
  };

  const translateFor = (lang, key, params = {}) => {
    const targetLang = normalizeLang(lang, normFallback);
    const template = String(lookup(targetLang, key));
    if (!params || typeof params !== "object") return template;
    return template.replace(/\{(\w+)\}/g, (all, name) => {
      if (!Object.hasOwn(params, name)) return all;
      const val = params[name];
      if (val === undefined || val === null) return all;
      return formatParam(val, targetLang);
    });
  };

  const translator = (key, params = {}) => translateFor(getActiveLang(), key, params);
  translator.translate = translateFor;
  translator.getLang = getActiveLang;
  translator.setLang = (nextLang) => {
    const matched = tryNormalizeLang(nextLang);
    if (matched) internalLang = matched;
    return internalLang;
  };
  translator.has = (key, lang = normFallback) => {
    const target = normalizeLang(lang, normFallback);
    const table = Object.hasOwn(safeMap, target) ? safeMap[target] : null;
    return Boolean(table && Object.hasOwn(table, String(key)));
  };

  return translator;
}

function toCamelAttrKey(attrName) {
  return attrName.slice(5).replace(/-(\w)/g, (_, ch) => ch.toUpperCase());
}

function readDataAttr(el, attrName) {
  if (!el) return "";
  if (typeof el.getAttribute === "function") {
    const direct = el.getAttribute(attrName);
    if (direct !== null && direct !== undefined && direct !== "") return String(direct);
  }
  const camel = toCamelAttrKey(attrName);
  const fromDataset = el.dataset?.[camel];
  return fromDataset ? String(fromDataset) : "";
}

// 批量将词条以纯文本形式写入 DOM 节点，严禁解析任何 HTML 片段。
// 默认扫描 data-i18n、data-i18n-label、data-i18n-placeholder、data-i18n-title；
// 若指定其他前缀（如 prefix: "ci18n"），同时兼容标准 data-i18n* 与指定前缀属性。
export function applyDocumentTranslations(root, translator, options = {}) {
  if (!root || typeof root.querySelectorAll !== "function") return;
  const fn =
    typeof translator === "function"
      ? translator
      : typeof translator?.t === "function"
        ? (k, p) => translator.t(k, p)
        : (k) => String(k);

  const activeLang =
    options.lang !== undefined
      ? normalizeLang(options.lang, DEFAULT_LANG)
      : typeof translator?.getLang === "function"
        ? translator.getLang()
        : null;

  if (activeLang && root.documentElement) {
    root.documentElement.lang = activeLang;
  }
  if (options.titleKey && "title" in root) {
    root.title = fn(options.titleKey);
  }

  const prefixes = [];
  const primaryPrefix = typeof options.prefix === "string" && options.prefix.trim() ? options.prefix.trim() : "i18n";
  prefixes.push(primaryPrefix);
  if (primaryPrefix !== "i18n") prefixes.push("i18n");

  for (const prefix of prefixes) {
    const textAttr = `data-${prefix}`;
    const labelAttr = `data-${prefix}-label`;
    const placeholderAttr = `data-${prefix}-placeholder`;
    const titleAttr = `data-${prefix}-title`;

    for (const el of root.querySelectorAll(`[${textAttr}]`)) {
      const key = readDataAttr(el, textAttr);
      if (key) el.textContent = fn(key);
    }
    for (const el of root.querySelectorAll(`[${labelAttr}]`)) {
      const key = readDataAttr(el, labelAttr);
      if (key) el.setAttribute("aria-label", fn(key));
    }
    for (const el of root.querySelectorAll(`[${placeholderAttr}]`)) {
      const key = readDataAttr(el, placeholderAttr);
      if (key) el.setAttribute("placeholder", fn(key));
    }
    for (const el of root.querySelectorAll(`[${titleAttr}]`)) {
      const key = readDataAttr(el, titleAttr);
      if (key) el.setAttribute("title", fn(key));
    }
  }

  if (activeLang && options.langButtonAttr) {
    const btnAttr = options.langButtonAttr;
    for (const el of root.querySelectorAll(`[${btnAttr}]`)) {
      const btnLang = tryNormalizeLang(readDataAttr(el, btnAttr));
      el.setAttribute("aria-pressed", String(btnLang === activeLang));
    }
  }

  if (activeLang) {
    const selectAttr = options.langSelectAttr || "data-lang-select";
    for (const el of root.querySelectorAll(`[${selectAttr}]`)) {
      if ("value" in el) el.value = activeLang;
    }
  }
}
