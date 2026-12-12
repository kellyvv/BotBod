// 三语对称性、网页文本零绕过、语言自动检测与防跨站脚本纯文本渲染测试

import assert from "node:assert/strict";
import { readFile, readdir } from "node:fs/promises";
import test from "node:test";

const dir = new URL("../", import.meta.url);
const load = (name) => import(new URL(name, dir));
const i18n = await load("i18n.js");
const { STRINGS, LANGUAGES, STORAGE_KEY, initLanguage, setLanguage, t, message, render, LocalizedError, translatePage, renderRich } = i18n;
const { DeviceSettingsError, SETTINGS, statusRows } = await load("device-settings.js");
const html = await readFile(new URL("index.html", dir), "utf8");
const boards = JSON.parse(await readFile(new URL("boards.json", dir), "utf8"));
const scripts = Object.fromEntries(
  await Promise.all(
    (await readdir(dir)).filter((f) => f.endsWith(".js")).map(async (f) => [f, await readFile(new URL(f, dir), "utf8")]),
  ),
);
const pageScript = html.slice(html.indexOf('<script type="module">\n'), html.lastIndexOf("</script>"));

const withLang = (lang, fn) => () => {
  setLanguage(lang);
  try {
    return fn();
  } finally {
    setLanguage("en");
  }
};

const placeholders = (text) => [...text.matchAll(/\{(\w+)\}/g)].map((m) => m[1]).sort();
const codeSpans = (text) => [...text.matchAll(/`[^`]+`/g)].map((m) => m[0]);
const CHINESE = /[\u4e00-\u9fff]/;
const JAPANESE = /[\u3040-\u30ff\u4e00-\u9fff]/;
const KEEP = [
  "BotBod", "ESP32", "Chrome", "Edge", "Web Serial", "USB", "Wi-Fi",
  "https", "Seeed", "Watcher", "Dual_Serial", "PORT", "MB", "dBm", "IP", "bbsdk_", "NVS",
];
const REWORDED = { "status.chat": ["USB"], "footer.built.after": ["."] };
const decode = (text) =>
  text.replace(/&gt;/g, ">").replace(/&lt;/g, "<").replace(/&quot;/g, '"').replace(/&amp;/g, "&");
const squash = (text) => text.replace(/\s+/g, " ");

test("三语词表键名与排列顺序必须完全一致", () => {
  assert.deepEqual(LANGUAGES, ["zh-CN", "en", "ja"]);
  const baseKeys = Object.keys(STRINGS.en);
  assert.deepEqual(Object.keys(STRINGS["zh-CN"]), baseKeys);
  assert.deepEqual(Object.keys(STRINGS.ja), baseKeys);
  for (const lang of LANGUAGES) {
    for (const [key, value] of Object.entries(STRINGS[lang])) {
      assert.equal(typeof value, "string", `${lang} ${key}`);
    }
  }
});

test("三语占位符、代码段、加粗标记与专有保留词完全对称", () => {
  for (const [key, en] of Object.entries(STRINGS.en)) {
    for (const lang of ["zh-CN", "ja"]) {
      const target = STRINGS[lang][key];
      assert.deepEqual(placeholders(target), placeholders(en), `${lang} ${key}`);
      assert.deepEqual(codeSpans(target), codeSpans(en), `${lang} ${key}`);
      assert.equal(target.split("**").length, en.split("**").length, `${lang} ${key}`);
      for (const word of KEEP) {
        if (en.includes(word) && !REWORDED[key]?.includes(word)) {
          assert.ok(target.includes(word), `${lang} ${key}: missing ${word}`);
        }
      }
    }
  }
});

test("简体中文与日文词表均已完成本地化翻译", () => {
  const emptyEn = ["install.dialogLanguage"];
  const emptyNonEn = ["footer.built.after"];
  const identical = ["hub.placeholder"];
  for (const [key, en] of Object.entries(STRINGS.en)) {
    const zhText = STRINGS["zh-CN"][key];
    const jaText = STRINGS.ja[key];
    if (emptyEn.includes(key)) assert.equal(en, "", key);
    else assert.ok(en.trim(), key);

    if (emptyNonEn.includes(key)) {
      assert.equal(zhText, "", `zh-CN ${key}`);
      assert.equal(jaText, "", `ja ${key}`);
    } else if (identical.includes(key)) {
      assert.equal(zhText, en, `zh-CN ${key}`);
      assert.equal(jaText, en, `ja ${key}`);
    } else {
      assert.match(zhText, CHINESE, `zh-CN ${key}`);
      assert.match(jaText, JAPANESE, `ja ${key}`);
    }
  }
});

test("页面与脚本引用的全部翻译键均存在于三语词表中", () => {
  const used = new Set();
  for (const [, key] of html.matchAll(/data-i18n(?:-label)?="([^"]+)"/g)) used.add(key);
  for (const source of [pageScript, ...Object.values(scripts)]) {
    for (const [, key] of source.matchAll(/\b(?:t|message|LocalizedError)\(\s*"([^"]+)"/g)) used.add(key);
    for (const [, code] of source.matchAll(/new DeviceSettingsError\("(\w+)"/g)) used.add(`error.${code}`);
  }
  for (const key of Object.keys(SETTINGS)) used.add(`setting.${key}`);
  assert.ok(used.size > 75, String(used.size));
  for (const key of used) {
    for (const lang of LANGUAGES) {
      assert.ok(Object.hasOwn(STRINGS[lang], key), `${lang} missing ${key}`);
    }
  }
});

test("页面英文默认文本与词表严格一致且无绕过翻译的可见文本", () => {
  const body = html.slice(html.indexOf("<body>"), html.indexOf('<script type="module">'));
  const leaf = /<(\w+)([^>]*?)\sdata-i18n="([^"]+)"([^>]*)>([^<]*)<\/\1>/g;
  let count = 0;
  for (const [, , , key, , text] of body.matchAll(leaf)) {
    assert.equal(squash(decode(text)), squash(STRINGS.en[key]), key);
    count++;
  }
  assert.ok(count > 40, String(count));
  for (const [, label, key] of body.matchAll(/aria-label="([^"]+)" data-i18n-label="([^"]+)"/g)) {
    assert.equal(label, STRINGS.en[key], key);
  }
  const rest = body
    .replace(/<noscript>[\s\S]*?<\/noscript>/, "")
    .replace(leaf, "")
    .replace(/<[^>]+>/g, " ");
  const words = squash(decode(rest)).trim().split(" ").filter(Boolean);
  assert.deepEqual(words.sort(), ["1", "2", "BOOT", "EN", "bbsdk_", "main", "简体中文", "日本語"].sort());
});

test("三语 noscript 提示与词表严格一致", () => {
  const noscript = html.match(/<noscript>([\s\S]*?)<\/noscript>/)[1];
  for (const lang of LANGUAGES) {
    const text = noscript.match(new RegExp(`<p class="warning" lang="${lang}">([^<]*)</p>`))?.[1];
    assert.equal(decode(text ?? ""), STRINGS[lang]["page.noscript"], lang);
  }
});

test("板卡备注全部收敛在词表中且不污染 boards.json", () => {
  const ids = new Set(boards.map((b) => b.board));
  for (const key of Object.keys(STRINGS.en).filter((k) => k.startsWith("note."))) {
    assert.ok(ids.has(key.slice(5)), key);
  }
  for (const b of boards) assert.ok(!("note" in b), b.board);
});

test("全站源码与 HTML 严禁出现危险 DOM 与代码注入接口", () => {
  const forbiddenSink = new RegExp(
    [
      "inner" + "HTML",
      "insertAdjacent" + "HTML",
      "outer" + "HTML",
      "document\\." + "write",
      "ev" + "al\\(",
      "new Func" + "tion\\(",
    ].join("|"),
  );
  for (const [name, source] of Object.entries({ "index.html": pageScript, ...scripts })) {
    assert.doesNotMatch(source, forbiddenSink, name);
  }
});

class FakeElement {
  constructor(doc, tag, attrs = {}) {
    this.ownerDocument = doc;
    this.localName = tag;
    this.attrs = { ...attrs };
    this.children = [];
    this.text = "";
  }
  get dataset() {
    const out = {};
    for (const [k, v] of Object.entries(this.attrs)) {
      if (k.startsWith("data-")) out[k.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase())] = v;
    }
    return out;
  }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
  }
  getAttribute(k) {
    return this.attrs[k] ?? null;
  }
  set textContent(v) {
    this.text = String(v);
    this.children = [];
  }
  get textContent() {
    return this.children.length ? this.children.map((c) => c.textContent).join("") : this.text;
  }
  replaceChildren(...nodes) {
    this.text = "";
    this.children = nodes;
  }
}

class FakeDocument {
  constructor(elements) {
    this.documentElement = { lang: "en" };
    this.title = "";
    this.elements = elements.map(([tag, attrs]) => new FakeElement(this, tag, attrs));
  }
  querySelectorAll(selector) {
    const attr = selector.match(/^\[([\w-]+)\]$/)[1];
    return this.elements.filter((el) => attr in el.attrs);
  }
  createElement(tag) {
    return new FakeElement(this, tag);
  }
  createTextNode(text) {
    return { nodeType: 3, textContent: text };
  }
}

const pageDocument = () => {
  const elements = [];
  for (const [, tag, attrs] of html.matchAll(/<(\w+)((?:\s[\w-]+(?:="[^"]*")?)*)\s*>/g)) {
    const parsed = Object.fromEntries([...attrs.matchAll(/([\w-]+)(?:="([^"]*)")?/g)].map(([, k, v]) => [k, v ?? ""]));
    if ("data-i18n" in parsed || "data-i18n-label" in parsed || "data-lang" in parsed) elements.push([tag, parsed]);
  }
  return new FakeDocument(elements);
};

test("切换语言会同步更新全部页面元素、标题与 html lang 属性", () => {
  const doc = pageDocument();
  assert.ok(doc.elements.length > 45);
  for (const lang of ["zh-CN", "ja", "en", "zh-CN"]) {
    setLanguage(lang);
    translatePage(doc);
    assert.equal(doc.documentElement.lang, lang);
    assert.equal(doc.title, STRINGS[lang]["page.title"]);
    for (const el of doc.elements) {
      if (el.attrs["data-i18n"]) assert.equal(el.textContent, STRINGS[lang][el.attrs["data-i18n"]], el.attrs["data-i18n"]);
      if (el.attrs["data-i18n-label"]) assert.equal(el.getAttribute("aria-label"), STRINGS[lang][el.attrs["data-i18n-label"]]);
      if (el.attrs["data-lang"]) assert.equal(el.getAttribute("aria-pressed"), String(el.attrs["data-lang"] === lang));
    }
  }
  setLanguage("en");
});

test("浏览器语言自动识别与本地存储持久化（含旧键平滑迁移与异常容错）", () => {
  const store = new Map();
  const storage = { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, String(v)) };
  assert.equal(STORAGE_KEY, "botbod.ui.lang");
  assert.equal(initLanguage({ storage, languages: ["zh-CN", "en"] }), "zh-CN");
  assert.equal(initLanguage({ storage, languages: ["zh-TW"] }), "zh-CN");
  assert.equal(initLanguage({ storage, languages: ["ja-JP", "en"] }), "ja");
  assert.equal(initLanguage({ storage, languages: ["en-US", "zh-CN"] }), "en");
  assert.equal(initLanguage({ storage, languages: ["fr-FR"] }), "en");
  assert.equal(store.size, 0);

  // 旧存储键自动迁移写入跨页共享键 botbod.ui.lang
  store.set("botbod-flasher-language", "ja");
  assert.equal(initLanguage({ storage, languages: ["en-US"] }), "ja");
  assert.equal(store.get(STORAGE_KEY), "ja");
  store.clear();

  setLanguage("zh-CN", { storage });
  assert.equal(store.get(STORAGE_KEY), "zh-CN");
  assert.equal(initLanguage({ storage, languages: ["ja-JP"] }), "zh-CN");

  setLanguage("ja", { storage });
  assert.equal(initLanguage({ storage, languages: ["en-US"] }), "ja");

  assert.equal(setLanguage("fr", { storage }), "ja");
  store.set(STORAGE_KEY, "__proto__");
  assert.equal(initLanguage({ storage, languages: [] }), "en");

  // URL ?lang= 参数最高优先级覆盖
  setLanguage("zh-CN", { storage });
  assert.equal(initLanguage({ storage, languages: ["zh-CN"], search: "?lang=en-US" }), "en");

  const broken = { getItem: () => { throw new Error("blocked"); }, setItem: () => { throw new Error("blocked"); } };
  assert.equal(initLanguage({ storage: broken, languages: ["zh"] }), "zh-CN");
  assert.equal(setLanguage("en", { storage: broken }), "en");
});

test("延迟消息与 LocalizedError 随语言切换动态重绘", () => {
  const status = message("settings.saveFailed", { setting: message("setting.brightness"), error: new DeviceSettingsError("TIMEOUT") });
  const err = new LocalizedError("token.storeFailed", { answer: "error nvs" });
  assert.equal(render(status), "Brightness: The device didn't answer. Reload to see its settings.");
  assert.equal(err.message, "The device couldn't store the token (error nvs).");

  withLang("zh-CN", () => {
    assert.equal(render(status), "屏幕亮度保存失败：等待设备响应超时，请点击“重新读取”确认状态。");
    assert.equal(err.message, "设备保存令牌失败（error nvs）。");
  })();

  withLang("ja", () => {
    assert.equal(render(status), "明るさの保存に失敗しました：応答タイムアウトです。再読み込みして値を確認してください。");
    assert.equal(err.message, "実機にトークンを保存できませんでした（error nvs）。");
    assert.equal(t("flash.tooSmall", { needed: 16, size: 8 }).includes("16 MB"), true);
  })();
});

test("statusRows 支持三语中枢标签与防跨站脚本纯文本渲染", withLang("zh-CN", () => {
  const payload = "<script>alert(1)</script>";
  const rows = statusRows({
    board: payload,
    device: { brightness: 80, hub: { host: "https://hub.botbod.invalid", token: true } },
    constructor: 1,
  });
  assert.deepEqual(rows, [
    ["开发板", payload],
    ["屏幕亮度（%）", "80"],
    ["中枢主机", "https://hub.botbod.invalid"],
    ["已配置中枢凭据", "true"],
    ["constructor", "1"],
  ]);
}));

test("renderRich 对板卡说明仅建 strong/code 节点，注入脚本标签保持纯文本", () => {
  const doc = new FakeDocument([]);
  const el = doc.createElement("p");
  renderRich(el, "Pick **second** port: `read-flash` <script>alert(1)</script> <img src=x onerror=alert(1)>");
  assert.deepEqual(
    el.children.map((c) => [c.localName ?? "#text", c.textContent]),
    [
      ["#text", "Pick "],
      ["strong", "second"],
      ["#text", " port: "],
      ["code", "read-flash"],
      ["#text", " <script>alert(1)</script> <img src=x onerror=alert(1)>"],
    ],
  );
  withLang("zh-CN", () => {
    renderRich(el, t("note.botbod-sensecap-watcher"));
    assert.deepEqual(el.children.filter((c) => c.localName).map((c) => c.localName), ["strong", "strong", "code"]);
  })();
});
