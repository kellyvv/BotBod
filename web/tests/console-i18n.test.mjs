// BotBod 统一控制台三语词典对称性、占位符一致性与页面引用完整性单元测试

import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import {
  LANGUAGES,
  STORAGE_KEY,
  STRINGS,
  hasString,
  initLanguage,
  language,
  setLanguage,
  tr,
  translateConsole,
} from "../console-i18n.js";

const webDir = new URL("../", import.meta.url);
const placeholders = (text) => [...text.matchAll(/\{(\w+)\}/g)].map((m) => m[1]).sort();
const CHINESE = /[\u4e00-\u9fff]/;
const JAPANESE = /[\u3040-\u30ff\u4e00-\u9fff]/;

test("console-i18n 三语键名集合与排列顺序 100% 完全一致", () => {
  assert.deepEqual(LANGUAGES, ["zh-CN", "en", "ja"]);
  const baseKeys = Object.keys(STRINGS["zh-CN"]);
  assert.ok(baseKeys.length >= 160, `expected rich console dictionary, got ${baseKeys.length}`);
  assert.deepEqual(Object.keys(STRINGS.en), baseKeys);
  assert.deepEqual(Object.keys(STRINGS.ja), baseKeys);

  for (const lang of LANGUAGES) {
    for (const [key, value] of Object.entries(STRINGS[lang])) {
      assert.equal(typeof value, "string", `${lang}.${key}`);
      assert.ok(value.trim().length > 0, `empty translation at ${lang}.${key}`);
    }
  }
});

test("console-i18n 三语占位符 100% 对等且简中/日文完成本地化", () => {
  const identicalUrlKeys = new Set(["wizard.net.publicUrlPlaceholder"]);
  for (const [key, zh] of Object.entries(STRINGS["zh-CN"])) {
    const en = STRINGS.en[key];
    const ja = STRINGS.ja[key];
    assert.deepEqual(placeholders(en), placeholders(zh), `en placeholder mismatch: ${key}`);
    assert.deepEqual(placeholders(ja), placeholders(zh), `ja placeholder mismatch: ${key}`);
    if (identicalUrlKeys.has(key)) {
      assert.equal(zh, en, `zh-CN url placeholder mismatch: ${key}`);
      assert.equal(ja, en, `ja url placeholder mismatch: ${key}`);
      assert.match(en, /^https:\/\//, `expected https placeholder: ${key}`);
    } else {
      assert.match(zh, CHINESE, `zh-CN missing Chinese chars: ${key}`);
      assert.match(ja, JAPANESE, `ja missing Japanese chars: ${key}`);
    }
  }
});

test("console.html 与 console-app.js 引用的全部静态翻译键均存在于三语词表", async () => {
  const html = await readFile(new URL("console.html", webDir), "utf8");
  const appSource = await readFile(new URL("console-app.js", webDir), "utf8");

  const usedKeys = new Set();
  for (const [, key] of html.matchAll(/data-ci18n(?:-(?:label|placeholder))?="([^"]+)"/g)) {
    usedKeys.add(key);
  }
  for (const [, key] of appSource.matchAll(/\btr\(\s*"([^"]+)"/g)) {
    usedKeys.add(key);
  }
  assert.ok(usedKeys.size > 120, `expected >120 console i18n keys used, got ${usedKeys.size}`);

  for (const key of usedKeys) {
    assert.equal(hasString(key), true, `missing console i18n key: ${key}`);
    for (const lang of LANGUAGES) {
      assert.ok(Object.hasOwn(STRINGS[lang], key), `${lang} missing ${key}`);
    }
  }
});

test("浏览器语言自动识别默认回落英文国际兜底，并支持旧键平滑迁移、共享持久化与异常容错", () => {
  const store = new Map();
  const storage = {
    getItem: (k) => store.get(k) ?? null,
    setItem: (k, v) => store.set(k, String(v)),
  };

  assert.equal(STORAGE_KEY, "botbod.ui.lang");
  assert.equal(initLanguage({ storage, languages: ["zh-TW", "en"] }), "zh-CN");
  assert.equal(initLanguage({ storage, languages: ["en-US", "zh-CN"] }), "en");
  assert.equal(initLanguage({ storage, languages: ["ja-JP"] }), "ja");
  assert.equal(initLanguage({ storage, languages: ["fr-FR"] }), "en");
  assert.equal(initLanguage({ storage, languages: [] }), "en");

  // 首次读取兼容旧存储键 botbod-console-language 并自动迁移至 botbod.ui.lang
  store.set("botbod-console-language", "zh-CN");
  assert.equal(initLanguage({ storage, languages: ["en-US"] }), "zh-CN");
  assert.equal(store.get(STORAGE_KEY), "zh-CN");
  store.clear();

  setLanguage("en", { storage });
  assert.equal(store.get(STORAGE_KEY), "en");
  assert.equal(language(), "en");
  assert.equal(initLanguage({ storage, languages: ["ja-JP"] }), "en");
  assert.equal(tr("top.devicesOnline", { online: 2, total: 3 }), "Devices 2/3");

  setLanguage("ja", { storage });
  assert.equal(tr("top.devicesOnline", { online: 2, total: 3 }), "オンライン実機 2/3");

  // URL ?lang= 参数优先覆盖存储偏好
  assert.equal(initLanguage({ storage, languages: ["ja-JP"], search: "?lang=zh_CN" }), "zh-CN");

  // 非法语言忽略，损坏存储不抛异常
  setLanguage("ja", { storage });
  assert.equal(setLanguage("de-DE", { storage }), "ja");
  const broken = {
    getItem() { throw new Error("denied"); },
    setItem() { throw new Error("denied"); },
  };
  assert.equal(initLanguage({ storage: broken, languages: [] }), "en");
  assert.equal(setLanguage("zh-CN", { storage: broken }), "zh-CN");
});

test("translateConsole 同步刷新页面标题、语言属性、静态文本与按钮状态", () => {
  const attrsOf = (initial = {}) => {
    const map = new Map(Object.entries(initial));
    return {
      textContent: "",
      dataset: Object.fromEntries(
        Object.entries(initial)
          .filter(([k]) => k.startsWith("data-"))
          .map(([k, v]) => [k.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase()), v]),
      ),
      setAttribute: (k, v) => map.set(k, String(v)),
      getAttribute: (k) => map.get(k) ?? null,
    };
  };

  const titleEl = attrsOf({ "data-ci18n": "nav.bots" });
  const inputEl = attrsOf({ "data-ci18n-placeholder": "auth.passwordPlaceholder" });
  const navEl = attrsOf({ "data-ci18n-label": "nav.label" });
  const zhBtn = attrsOf({ "data-console-lang": "zh-CN" });
  const enBtn = attrsOf({ "data-console-lang": "en" });

  const doc = {
    documentElement: { lang: "zh-CN" },
    title: "",
    querySelectorAll(sel) {
      if (sel === "[data-ci18n]") return [titleEl];
      if (sel === "[data-ci18n-placeholder]") return [inputEl];
      if (sel === "[data-ci18n-label]") return [navEl];
      if (sel === "[data-console-lang]") return [zhBtn, enBtn];
      return [];
    },
  };

  setLanguage("en");
  translateConsole(doc);
  assert.equal(doc.documentElement.lang, "en");
  assert.equal(doc.title, STRINGS.en["app.title"]);
  assert.equal(titleEl.textContent, STRINGS.en["nav.bots"]);
  assert.equal(inputEl.getAttribute("placeholder"), STRINGS.en["auth.passwordPlaceholder"]);
  assert.equal(navEl.getAttribute("aria-label"), STRINGS.en["nav.label"]);
  assert.equal(enBtn.getAttribute("aria-pressed"), "true");
  assert.equal(zhBtn.getAttribute("aria-pressed"), "false");

  setLanguage("zh-CN");
  translateConsole(doc);
  assert.equal(doc.documentElement.lang, "zh-CN");
  assert.equal(zhBtn.getAttribute("aria-pressed"), "true");
});
