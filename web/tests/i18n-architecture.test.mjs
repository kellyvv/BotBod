// BotBod 前端统一多语言架构契约、三套三语词典完整性与 X-BotBod-Lang 请求头注入验证

import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import {
  AVATAR_LOCALE_META,
  LANGUAGES as AVATAR_LANGS,
  STORAGE_KEY as AVATAR_STORAGE_KEY,
  STRINGS as AVATAR_STRINGS,
  getAvatarLocaleMeta,
  initLanguage as initAvatarLang,
  setLanguage as setAvatarLang,
} from "../avatars-i18n.js";
import { LANG_HEADER_NAME, createConsoleApi } from "../console-api.js";
import {
  LANGUAGES as CONSOLE_LANGS,
  STORAGE_KEY as CONSOLE_STORAGE_KEY,
  STRINGS as CONSOLE_STRINGS,
  initLanguage as initConsoleLang,
  setLanguage as setConsoleLang,
} from "../console-i18n.js";
import {
  DEFAULT_LEGACY_LANG_KEYS,
  SUPPORTED_LANGS,
  UI_LANG_STORAGE_KEY,
  applyDocumentTranslations,
  createTranslator,
  detectInitialLang,
  normalizeLang,
  persistLang,
  readLangFromSearch,
  syncLangToUrl,
  tryNormalizeLang,
} from "../i18n-core.js";
import {
  LANGUAGES as FLASHER_LANGS,
  STORAGE_KEY as FLASHER_STORAGE_KEY,
  STRINGS as FLASHER_STRINGS,
  initLanguage as initFlasherLang,
  setLanguage as setFlasherLang,
} from "../i18n.js";

const webDir = new URL("../", import.meta.url);
const CJK_RE = /[\u4e00-\u9fff]/;
const FULLWIDTH_CN_PUNCT_RE = /[，。；：！？、（）【】《》]/;
const placeholdersOf = (text) => [...String(text).matchAll(/\{(\w+)\}/g)].map((m) => m[1]).sort();

function createMemoryStorage(initial = {}) {
  const map = new Map(Object.entries(initial));
  return {
    map,
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => {
      map.set(k, String(v));
    },
    removeItem: (k) => {
      map.delete(k);
    },
  };
}

test("normalizeLang 与 tryNormalizeLang 严格遵守全栈语言归一化与国际兜底契约", () => {
  assert.deepEqual(SUPPORTED_LANGS, ["zh-CN", "en", "ja"]);
  assert.equal(UI_LANG_STORAGE_KEY, "botbod.ui.lang");

  for (const raw of ["zh", "zh-cn", "zh_CN", "zh-hans", "ZH-HANS-CN", "zh-TW", " zh_cn "]) {
    assert.equal(normalizeLang(raw), "zh-CN", `expected zh-CN for ${raw}`);
    assert.equal(tryNormalizeLang(raw), "zh-CN", `expected tryNormalizeLang zh-CN for ${raw}`);
  }
  for (const raw of ["en", "en-us", "en-gb", "EN_US", " en-AU "]) {
    assert.equal(normalizeLang(raw), "en", `expected en for ${raw}`);
    assert.equal(tryNormalizeLang(raw), "en", `expected tryNormalizeLang en for ${raw}`);
  }
  for (const raw of ["ja", "ja-jp", "JA_JP", " ja "]) {
    assert.equal(normalizeLang(raw), "ja", `expected ja for ${raw}`);
    assert.equal(tryNormalizeLang(raw), "ja", `expected tryNormalizeLang ja for ${raw}`);
  }
  for (const unknown of ["", "   ", "fr", "fr-FR", "de-DE", "ko-KR", "__proto__", "constructor", null, undefined, 42]) {
    assert.equal(normalizeLang(unknown), "en", `expected fallback en for ${String(unknown)}`);
    assert.equal(tryNormalizeLang(unknown), null, `expected null for ${String(unknown)}`);
  }
  assert.equal(normalizeLang("fr-FR", "ja"), "ja");
  assert.equal(normalizeLang("fr-FR", "invalid"), "en");
});

test("detectInitialLang 与 persistLang 支持 URL ?lang 覆盖、共享键、旧键迁移与跨页面同步", () => {
  assert.equal(readLangFromSearch("?foo=1&lang=zh_CN"), "zh-CN");
  assert.equal(readLangFromSearch("lang=ja-JP#section"), "ja");
  assert.equal(readLangFromSearch("?lang=fr-FR"), null);
  assert.equal(readLangFromSearch(""), null);

  // 1. URL ?lang 优先级最高，覆盖本地存储与浏览器语言
  const s1 = createMemoryStorage({ [UI_LANG_STORAGE_KEY]: "zh-CN" });
  assert.equal(
    detectInitialLang(DEFAULT_LEGACY_LANG_KEYS, {
      storage: s1,
      search: "?lang=en-gb",
      languages: ["ja-JP"],
    }),
    "en",
  );

  // 2. 兼容迁移各类旧键（botbod_lang / botbod.lang / botbod_console_lang / 各页旧键）并自动回写 botbod.ui.lang
  for (const legacyKey of [
    "botbod_lang",
    "botbod.lang",
    "botbod_console_lang",
    "botbod-flasher-language",
    "botbod-console-language",
    "botbod-avatar-gallery-lang",
  ]) {
    const store = createMemoryStorage({ [legacyKey]: "zh-hans" });
    const detected = detectInitialLang(DEFAULT_LEGACY_LANG_KEYS, {
      storage: store,
      search: "",
      languages: ["en-US"],
    });
    assert.equal(detected, "zh-CN", `legacy migration failed for ${legacyKey}`);
    assert.equal(store.getItem(UI_LANG_STORAGE_KEY), "zh-CN", `shared key not migrated for ${legacyKey}`);
  }

  // 3. 首次访问无存储时按浏览器语言列表探测，未知语言回退 en 且不污染存储
  const emptyStore = createMemoryStorage();
  assert.equal(detectInitialLang({ storage: emptyStore, search: "", languages: ["fr-FR", "ja-JP"] }), "ja");
  assert.equal(detectInitialLang({ storage: emptyStore, search: "", languages: ["fr-FR", "de-DE"] }), "en");
  assert.equal(emptyStore.map.size, 0);

  // 4. persistLang 拒绝非法语言并归一化持久化合法语言
  assert.equal(persistLang("fr-FR", { storage: emptyStore }), null);
  assert.equal(emptyStore.map.size, 0);
  assert.equal(persistLang("en-US", { storage: emptyStore }), "en");
  assert.equal(emptyStore.getItem(UI_LANG_STORAGE_KEY), "en");

  // 5. 跨页面共享偏好验证：刷机台写入 -> 控制台与角色画廊立即读到同一语言
  const shared = createMemoryStorage();
  assert.equal(FLASHER_STORAGE_KEY, UI_LANG_STORAGE_KEY);
  assert.equal(CONSOLE_STORAGE_KEY, UI_LANG_STORAGE_KEY);
  assert.equal(AVATAR_STORAGE_KEY, UI_LANG_STORAGE_KEY);

  setFlasherLang("ja", { storage: shared });
  assert.equal(initConsoleLang({ storage: shared, languages: ["en-US"] }), "ja");
  assert.equal(initAvatarLang({ storage: shared, languages: ["zh-CN"] }), "ja");

  setAvatarLang("en", { storage: shared });
  assert.equal(initFlasherLang({ storage: shared, languages: ["zh-CN"] }), "en");
  assert.equal(initConsoleLang({ storage: shared, languages: ["zh-CN"] }), "en");

  // 恢复默认测试状态
  setConsoleLang("en");
  setFlasherLang("en");
  setAvatarLang("en");
});

test("createTranslator 支持插值、缺失键先回退英文再回退键名，及 applyDocumentTranslations 纯文本写入", () => {
  const dict = {
    "zh-CN": {
      greet: "你好，{name}！共 {count} 台设备。",
    },
    en: {
      greet: "Hello, {name}! {count} device(s).",
      onlyEn: "English fallback {item}",
    },
    ja: {
      greet: "こんにちは、{name}さん（{count}台）",
    },
  };

  const t = createTranslator(dict, "en");
  assert.equal(t.getLang(), "en");
  assert.equal(t("greet", { name: "BotBod", count: 3 }), "Hello, BotBod! 3 device(s).");

  t.setLang("zh_CN");
  assert.equal(t.getLang(), "zh-CN");
  assert.equal(t("greet", { name: "小鸭", count: 2 }), "你好，小鸭！共 2 台设备。");
  // 当前语种缺失键优雅回退英文
  assert.equal(t("onlyEn", { item: "OK" }), "English fallback OK");
  // 三语皆缺失键原样回退键名
  assert.equal(t("missing.key.name"), "missing.key.name");
  // 缺失插值参数保留原占位符
  assert.equal(t("greet", { name: "小鸭" }), "你好，小鸭！共 {count} 台设备。");

  // applyDocumentTranslations 仅纯文本写入，绝不解析 HTML
  const makeNode = (attrs = {}) => {
    const map = new Map(Object.entries(attrs));
    return {
      textContent: "",
      value: "",
      dataset: Object.fromEntries(
        Object.entries(attrs)
          .filter(([k]) => k.startsWith("data-"))
          .map(([k, v]) => [k.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase()), v]),
      ),
      setAttribute: (k, v) => map.set(k, String(v)),
      getAttribute: (k) => (map.has(k) ? map.get(k) : null),
    };
  };

  const payloadDict = {
    en: {
      "x.text": "<img src=x onerror=alert(1)>",
      "x.label": "Label text",
      "x.ph": "Search here",
      "x.title": "Tooltip title",
      "x.docTitle": "Page Title",
    },
  };
  const pt = createTranslator(payloadDict, "en");
  const nText = makeNode({ "data-i18n": "x.text" });
  const nLabel = makeNode({ "data-i18n-label": "x.label" });
  const nPh = makeNode({ "data-i18n-placeholder": "x.ph" });
  const nTitle = makeNode({ "data-i18n-title": "x.title" });
  const nSel = makeNode({ "data-lang-select": "" });

  const fakeDoc = {
    documentElement: { lang: "" },
    title: "",
    querySelectorAll(sel) {
      if (sel === "[data-i18n]") return [nText];
      if (sel === "[data-i18n-label]") return [nLabel];
      if (sel === "[data-i18n-placeholder]") return [nPh];
      if (sel === "[data-i18n-title]") return [nTitle];
      if (sel === "[data-lang-select]") return [nSel];
      return [];
    },
  };

  applyDocumentTranslations(fakeDoc, pt, { lang: "en", titleKey: "x.docTitle" });
  assert.equal(fakeDoc.documentElement.lang, "en");
  assert.equal(fakeDoc.title, "Page Title");
  assert.equal(nText.textContent, "<img src=x onerror=alert(1)>");
  assert.equal(nLabel.getAttribute("aria-label"), "Label text");
  assert.equal(nPh.getAttribute("placeholder"), "Search here");
  assert.equal(nTitle.getAttribute("title"), "Tooltip title");
  assert.equal(nSel.value, "en");
});

test("三套前端词典（i18n / console-i18n / avatars-i18n）在 zh-CN / en / ja 间 100% 键对齐、无缺译、占位符一致且英文零中文", () => {
  const suites = [
    {
      name: "web/i18n.js",
      langs: FLASHER_LANGS,
      strings: FLASHER_STRINGS,
      // i18n.js 既有语法拼接/提示豁免键（与 i18n.test.mjs 契约一致）
      allowedEmpty: new Set(["en:install.dialogLanguage", "zh-CN:footer.built.after", "ja:footer.built.after"]),
    },
    {
      name: "web/console-i18n.js",
      langs: CONSOLE_LANGS,
      strings: CONSOLE_STRINGS,
      allowedEmpty: new Set(),
    },
    {
      name: "web/avatars-i18n.js",
      langs: AVATAR_LANGS,
      strings: AVATAR_STRINGS,
      allowedEmpty: new Set(),
    },
  ];

  for (const suite of suites) {
    assert.deepEqual(suite.langs, SUPPORTED_LANGS, `${suite.name} languages mismatch`);
    const enKeys = Object.keys(suite.strings.en).sort();
    const zhKeys = Object.keys(suite.strings["zh-CN"]).sort();
    const jaKeys = Object.keys(suite.strings.ja).sort();

    assert.deepEqual(zhKeys, enKeys, `${suite.name} zh-CN keys diverge from en`);
    assert.deepEqual(jaKeys, enKeys, `${suite.name} ja keys diverge from en`);

    for (const key of enKeys) {
      const enVal = suite.strings.en[key];
      const zhVal = suite.strings["zh-CN"][key];
      const jaVal = suite.strings.ja[key];

      for (const [lang, val] of [
        ["en", enVal],
        ["zh-CN", zhVal],
        ["ja", jaVal],
      ]) {
        assert.equal(typeof val, "string", `${suite.name} ${lang}.${key} must be string`);
        if (!suite.allowedEmpty.has(`${lang}:${key}`)) {
          assert.ok(val.trim().length > 0, `${suite.name} empty value at ${lang}.${key}`);
        }
      }

      // 占位符集合三语严格对称
      assert.deepEqual(placeholdersOf(zhVal), placeholdersOf(enVal), `${suite.name} zh-CN placeholders mismatch at ${key}`);
      assert.deepEqual(placeholdersOf(jaVal), placeholdersOf(enVal), `${suite.name} ja placeholders mismatch at ${key}`);

      // 英文词条严禁包含任何中文字符或中文全角标点
      assert.doesNotMatch(enVal, CJK_RE, `${suite.name} en.${key} contains Chinese chars: ${enVal}`);
      assert.doesNotMatch(enVal, FULLWIDTH_CN_PUNCT_RE, `${suite.name} en.${key} contains fullwidth Chinese punctuation: ${enVal}`);
    }
  }
});

test("角色画廊元数据映射与静态页面英文模式 0 中文泄露", async () => {
  // 1. 验证全部 10 个内置角色三语元数据完整且英文无中文字符
  assert.equal(Object.keys(AVATAR_LOCALE_META).length, 10);
  for (const [packId, locales] of Object.entries(AVATAR_LOCALE_META)) {
    for (const lang of SUPPORTED_LANGS) {
      assert.ok(locales[lang]?.name?.trim(), `${packId}.${lang}.name missing`);
      assert.ok(locales[lang]?.tagline?.trim(), `${packId}.${lang}.tagline missing`);
      assert.ok(Array.isArray(locales[lang]?.tags) && locales[lang].tags.length > 0, `${packId}.${lang}.tags missing`);
    }
    assert.doesNotMatch(locales.en.name, CJK_RE, `${packId}.en.name has Chinese`);
    assert.doesNotMatch(locales.en.tagline, CJK_RE, `${packId}.en.tagline has Chinese`);
    for (const tag of locales.en.tags) {
      assert.doesNotMatch(tag, CJK_RE, `${packId}.en.tags has Chinese: ${tag}`);
    }
  }

  // 2. 即使外部角色条目仅含中文字段，英文模式也必须安全回退且不泄露汉字
  const zhOnlyAvatar = {
    pack_id: "jelly-blob",
    name_zh: "果冻怪",
    tagline_zh: "纯中文简介",
    tags_zh: ["纯中文标签"],
    series: "classic7",
  };
  const enMeta = getAvatarLocaleMeta(zhOnlyAvatar, "en");
  assert.equal(enMeta.name, "Jelly");
  assert.doesNotMatch(`${enMeta.name} ${enMeta.subname} ${enMeta.tagline} ${enMeta.tags.join(" ")}`, CJK_RE);

  const customZhOnly = {
    pack_id: "cyber-duck",
    name_zh: "赛博小鸭",
    tagline_zh: "未提供英文介绍",
    tags_zh: ["测试"],
    series: "botbod",
  };
  const customEnMeta = getAvatarLocaleMeta(customZhOnly, "en");
  assert.equal(customEnMeta.name, "Cyber Duck");
  assert.doesNotMatch(`${customEnMeta.name} ${customEnMeta.subname} ${customEnMeta.tagline}`, CJK_RE);

  // 3. 验证 avatars.html、console.html 与 avatars-gallery.js 静态引用的翻译键全部有效且默认英文首屏无硬编码中文
  const avatarsHtml = await readFile(new URL("avatars.html", webDir), "utf8");
  const consoleHtml = await readFile(new URL("console.html", webDir), "utf8");

  for (const [, key] of avatarsHtml.matchAll(/data-i18n(?:-(?:label|placeholder|title))?="([^"]+)"/g)) {
    assert.ok(Object.hasOwn(AVATAR_STRINGS.en, key), `avatars.html references unknown key: ${key}`);
  }
  assert.ok(avatarsHtml.includes("data-lang-select"), "avatars.html should include language selector dropdown");

  // 剔除 HTML 注释、<noscript> 与固定语言名称选项（简体中文 / 日本語）后，默认页面源码应为 0 汉字
  const stripExpectedMultiLang = (html) =>
    html
      .replace(/<!--[\s\S]*?-->/g, "")
      .replace(/<noscript>[\s\S]*?<\/noscript>/g, "")
      .replace(/简体中文/g, "")
      .replace(/日本語/g, "");

  assert.doesNotMatch(stripExpectedMultiLang(avatarsHtml), CJK_RE, "avatars.html default markup leaks Chinese");
  assert.doesNotMatch(stripExpectedMultiLang(consoleHtml), CJK_RE, "console.html default markup leaks Chinese");
});

test("console-api.js 自动对所有 /api/console/* 请求注入实时 X-BotBod-Lang 请求头", async () => {
  assert.equal(LANG_HEADER_NAME, "X-BotBod-Lang");
  const recorded = [];
  const fetchImpl = async (url, init) => {
    recorded.push({ url, headers: init.headers });
    return {
      ok: true,
      status: 200,
      headers: { get: (k) => (k.toLowerCase() === "content-type" ? "application/json" : null) },
      async json() {
        return { ok: true };
      },
      async text() {
        return '{"ok":true}';
      },
    };
  };

  // 默认绑定 console-i18n 当前语言，并随 setLanguage 实时变更
  setConsoleLang("en");
  const api = createConsoleApi({
    baseUrl: "http://127.0.0.1:8080",
    getCookie: () => "botbod_csrf=csrf_lang_01",
    fetchImpl,
  });

  await api.getOverview();
  assert.equal(recorded[0].headers[LANG_HEADER_NAME], "en");

  setConsoleLang("zh-CN");
  await api.runDiagnostics();
  assert.equal(recorded[1].headers[LANG_HEADER_NAME], "zh-CN");

  setConsoleLang("ja");
  await api.getBots();
  assert.equal(recorded[2].headers[LANG_HEADER_NAME], "ja");

  // 支持自定义 getLanguage 并自动归一化
  const apiCustom = createConsoleApi({
    baseUrl: "http://127.0.0.1:8080",
    getLanguage: () => "zh_CN",
    fetchImpl,
  });
  await apiCustom.getDevices();
  assert.equal(recorded[3].headers[LANG_HEADER_NAME], "zh-CN");

  // 显式在单次请求中传入 X-BotBod-Lang 时不被覆写
  await apiCustom.request("/api/console/overview", {
    headers: { "X-BotBod-Lang": "en" },
  });
  assert.equal(recorded[4].headers["X-BotBod-Lang"], "en");

  // 还原默认语言
  setConsoleLang("en");
});

test("syncLangToUrl 与三端 setLanguage 同步 URL ?lang= 参数，避免刷新回弹旧语种", () => {
  const calls = [];
  const history = {
    replaceState: (_state, _title, url) => calls.push(url),
  };
  const locWithLang = {
    pathname: "/console.html",
    search: "?tab=bots&lang=en",
    hash: "#top",
  };
  assert.equal(syncLangToUrl("zh-CN", { history, location: locWithLang }), true);
  assert.equal(calls.at(-1), "/console.html?tab=bots&lang=zh-CN#top");

  // 无 ?lang= 查询参数时不污染干净 URL
  const locClean = { pathname: "/avatars.html", search: "?series=botbod", hash: "" };
  const beforeLen = calls.length;
  assert.equal(syncLangToUrl("ja", { history, location: locClean }), false);
  assert.equal(calls.length, beforeLen);

  // 三端 setLanguage 透传 history/location 时均同步 URL
  const locFlasher = { pathname: "/index.html", search: "?lang=zh-CN", hash: "" };
  setFlasherLang("en", { storage: createMemoryStorage(), history, location: locFlasher });
  assert.equal(calls.at(-1), "/index.html?lang=en");

  const locConsole = { pathname: "/", search: "?lang=en", hash: "" };
  setConsoleLang("ja", { storage: createMemoryStorage(), history, location: locConsole });
  assert.equal(calls.at(-1), "/?lang=ja");

  const locAvatar = { pathname: "/avatars.html", search: "?lang=en", hash: "" };
  setAvatarLang("zh-CN", { storage: createMemoryStorage(), history, location: locAvatar });
  assert.equal(calls.at(-1), "/avatars.html?lang=zh-CN");

  // 还原默认语言
  setFlasherLang("en");
  setConsoleLang("en");
  setAvatarLang("en");
});
