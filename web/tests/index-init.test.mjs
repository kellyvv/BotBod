// 验证 web/index.html 完整内联模块脚本的顶层初始化流程（覆盖 HTTP 200、404、500 清单加载分支，防止暂时性死区崩溃）

import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const webDirUrl = new URL("../", import.meta.url);
const htmlPath = new URL("../index.html", import.meta.url);
const boardsPath = new URL("../boards.json", import.meta.url);

function createMockEnvironment(fetchHandler, initialStorage = {}) {
  const elements = new Map();
  const listeners = new Map();
  let lastFocusedId = null;
  let serialRequestCount = 0;

  const makeElement = (id = "") => {
    const el = {
      id,
      value: "",
      checked: false,
      hidden: false,
      disabled: false,
      textContent: "",
      className: "",
      dataset: {},
      options: [],
      attributes: new Map(),
      listeners: new Map(),
      children: [],
      ownerDocument: null,
      add(option) {
        this.options.push(option);
        if (this.options.length === 1 && !this.value) {
          this.value = option.value;
        }
      },
      setAttribute(name, val) {
        this.attributes.set(name, String(val));
      },
      removeAttribute(name) {
        this.attributes.delete(name);
      },
      getAttribute(name) {
        return this.attributes.get(name) ?? null;
      },
      addEventListener(type, fn) {
        if (!this.listeners.has(type)) this.listeners.set(type, []);
        this.listeners.get(type).push(fn);
      },
      async dispatch(type, event = { preventDefault() {} }) {
        for (const fn of this.listeners.get(type) ?? []) {
          await fn(event);
        }
      },
      replaceChildren(...nodes) {
        this.children = nodes;
      },
      append(...nodes) {
        this.children.push(...nodes);
      },
      checkValidity() {
        return true;
      },
      reportValidity() {
        return true;
      },
      focus() {
        lastFocusedId = this.id;
      },
      click() {},
    };
    return el;
  };

  const langButtons = ["zh-CN", "en", "ja"].map((lang) => {
    const btn = makeElement(`lang-${lang}`);
    btn.dataset.lang = lang;
    return btn;
  });

  const doc = {
    documentElement: { lang: "en" },
    title: "",
    getElementById(id) {
      if (!elements.has(id)) {
        const el = makeElement(id);
        el.ownerDocument = doc;
        elements.set(id, el);
      }
      return elements.get(id);
    },
    querySelectorAll(selector) {
      if (selector === "[data-lang]") return langButtons;
      return [];
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    createElement(tag) {
      const node = makeElement(tag);
      node.tagName = tag.toUpperCase();
      node.ownerDocument = doc;
      return node;
    },
    createTextNode(text) {
      return { textContent: String(text) };
    },
  };

  const store = new Map(Object.entries(initialStorage));
  const storage = {
    getItem: (k) => store.get(k) ?? null,
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };

  class MockSerialPort {
    get writable() {
      return null;
    }
    async open() {}
  }

  class MockOption {
    constructor(text, value) {
      this.text = text;
      this.value = value;
    }
  }

  const win = {
    localStorage: storage,
    SerialPort: MockSerialPort,
    addEventListener() {},
  };

  const nav = {
    userAgent: "BotBodNodeTest/1.0",
    languages: ["en"],
    language: "en",
    serial: {
      requestPort: async () => {
        serialRequestCount++;
        return null;
      },
    },
  };

  const prevConsole = {
    log: console.log,
    info: console.info,
    warn: console.warn,
    error: console.error,
    debug: console.debug,
  };
  const prevDescriptors = new Map();
  for (const key of ["window", "document", "navigator", "SerialPort", "Option", "fetch"]) {
    prevDescriptors.set(key, Object.getOwnPropertyDescriptor(globalThis, key));
  }

  const setGlobal = (key, value) => {
    Object.defineProperty(globalThis, key, {
      configurable: true,
      writable: true,
      value,
    });
  };

  setGlobal("window", win);
  setGlobal("document", doc);
  setGlobal("navigator", nav);
  setGlobal("SerialPort", MockSerialPort);
  setGlobal("Option", MockOption);
  setGlobal("fetch", fetchHandler);

  return {
    elements,
    getLastFocusedId: () => lastFocusedId,
    getSerialRequestCount: () => serialRequestCount,
    restore() {
      for (const level of Object.keys(prevConsole)) {
        console[level] = prevConsole[level];
      }
      for (const [key, desc] of prevDescriptors) {
        if (desc) Object.defineProperty(globalThis, key, desc);
        else delete globalThis[key];
      }
    },
  };
}

async function runIndexInlineScript(fetchHandler, nonce, initialStorage = {}) {
  const html = await readFile(htmlPath, "utf8");
  const match = html.match(/<script type="module">\s*([\s\S]*?)\s*<\/script>/);
  assert.ok(match, "expected inline <script type=\"module\"> in web/index.html");

  // 将所有相对模块导入重写为绝对 file:// URL，从而通过标准 ESM 加载器直接运行原始内联代码
  const rewritten = match[1].replace(
    /from\s+"(\.[^"]+)"/g,
    (_, rel) => `from "${new URL(rel, webDirUrl).href}"`,
  );
  const env = createMockEnvironment(fetchHandler, initialStorage);
  try {
    const dataUrl = `data:text/javascript;charset=utf-8,${encodeURIComponent(`// run:${nonce}\n${rewritten}`)}`;
    await import(dataUrl);
    return env.elements;
  } finally {
    env.restore();
  }
}

const validManifestPayload = {
  name: "BotBod Waveshare 1.75C",
  version: "1.2.3",
  new_install_improv_wait_time: 0,
  min_flash_bytes: 16 * 1024 * 1024,
  builds: [
    {
      chipFamily: "ESP32-S3",
      parts: [
        { path: "bootloader.bin", offset: 0x0, size: 0x5400 },
        { path: "partition-table.bin", offset: 0x10000, size: 0xc00 },
        { path: "ota_data_initial.bin", offset: 0x1d000, size: 0x2000 },
        { path: "botbod-esp32.bin", offset: 0x20000, size: 0x200000 },
      ],
    },
  ],
};

test("web/index.html 顶层初始化在 HTTP 200 初始板卡加载分支下零报错完成并启用安装按钮", async () => {
  const boards = JSON.parse(await readFile(boardsPath, "utf8"));
  const elements = await runIndexInlineScript(async (url) => {
    if (url === "boards.json") return { ok: true, status: 200, json: async () => boards.slice(0, 2) };
    if (url === "build.json") return { ok: true, status: 200, json: async () => ({ commit: "abcdef1234" }) };
    if (String(url).startsWith("firmware/")) {
      return { ok: true, status: 200, json: async () => validManifestPayload };
    }
    return { ok: false, status: 404 };
  }, "http-200");

  assert.equal(elements.get("install-activate").disabled, false);
  assert.equal(elements.get("install").getAttribute("manifest"), `firmware/${boards[0].board}/manifest.json`);
  assert.equal(elements.get("commit").textContent, "abcdef1");
});

test("web/index.html 顶层初始化在 HTTP 404 缺清单分支下零报错完成并严格禁用安装按钮", async () => {
  const boards = JSON.parse(await readFile(boardsPath, "utf8"));
  const elements = await runIndexInlineScript(async (url) => {
    if (url === "boards.json") return { ok: true, status: 200, json: async () => boards.slice(0, 1) };
    if (url === "build.json") return { ok: false, status: 404 };
    return { ok: false, status: 404 };
  }, "http-404");

  assert.equal(elements.get("install-activate").disabled, true);
  assert.equal(elements.get("install-status").className, "status error");
  assert.ok(elements.get("install-status").textContent.length > 0);
});

test("web/index.html 顶层初始化在 HTTP 500 异常分支下零报错完成并禁用安装按钮", async () => {
  const boards = JSON.parse(await readFile(boardsPath, "utf8"));
  const elements = await runIndexInlineScript(async (url) => {
    if (url === "boards.json") return { ok: true, status: 200, json: async () => boards.slice(0, 1) };
    if (url === "build.json") return { ok: false, status: 404 };
    return { ok: false, status: 500 };
  }, "http-500");

  assert.equal(elements.get("install-activate").disabled, true);
  assert.equal(elements.get("install-status").className, "status error");
  assert.ok(elements.get("install-status").textContent.length > 0);
});

test("点击 #send-token 拦截非法中枢地址时自动展开已折叠的 #token-entry 面板并聚焦报错", async () => {
  const boards = JSON.parse(await readFile(boardsPath, "utf8"));
  const html = await readFile(htmlPath, "utf8");
  const match = html.match(/<script type="module">\s*([\s\S]*?)\s*<\/script>/);
  assert.ok(match);
  const rewritten = match[1].replace(
    /from\s+"(\.[^"]+)"/g,
    (_, rel) => `from "${new URL(rel, webDirUrl).href}"`,
  );

  const env = createMockEnvironment(
    async (url) => {
      if (url === "boards.json") return { ok: true, status: 200, json: async () => boards.slice(0, 1) };
      if (url === "build.json") return { ok: false, status: 404 };
      return { ok: true, status: 200, json: async () => validManifestPayload };
    },
    {
      "botbod-web-flasher:sdk-token": "bbsdk_saved_token_123456",
      "botbod-web-flasher:hub-url": "https://saved.botbod.invalid:8443",
    },
  );

  try {
    const dataUrl = `data:text/javascript;charset=utf-8,${encodeURIComponent(`// run:send-token-expand\n${rewritten}`)}`;
    await import(dataUrl);

    const { elements } = env;
    // 初始已保存凭据状态：#token-entry 应处于折叠状态
    assert.equal(elements.get("token-entry").hidden, true);

    // 展开编辑并输入非法地址，随后触发 #token 失焦重新折叠面板
    await elements.get("change-token").dispatch("click");
    assert.equal(elements.get("token-entry").hidden, false);

    elements.get("hub-url").value = "http://user:pass@evil.invalid";
    await elements.get("hub-url").dispatch("input");
    assert.equal(elements.get("hub-check").className, "status error");

    await elements.get("token").dispatch("blur");
    assert.equal(elements.get("token-entry").hidden, true);

    // 点击 #send-token 应拦截串口请求、展开面板、更新报错状态并聚焦 #hub-url
    await elements.get("send-token").dispatch("click");
    assert.equal(env.getSerialRequestCount(), 0);
    assert.equal(elements.get("token-entry").hidden, false);
    assert.equal(elements.get("hub-check").className, "status error");
    assert.equal(elements.get("token-status").className, "status error");
    assert.ok(elements.get("token-status").textContent.length > 0);
    assert.equal(env.getLastFocusedId(), "hub-url");
  } finally {
    env.restore();
  }
});
