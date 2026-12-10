// BotBod 自主中枢地址校验、bbsdk_ 令牌校验、串口下发与本地记忆单元测试

import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import { installPacedSerial } from "../paced-serial.js";
import { isBotBodToken, isSdkToken, sendProvisioning, sendSdkToken, validateHubUrl } from "../botbod-provisioning.js";
import { createTokenMemory, HUB_URL_KEY, STORAGE_KEY } from "../token-memory.js";

const VALID_TOKEN = "bbsdk_example_token_01";
const VALID_TOKEN_LONG = "bbsdk_" + "A".repeat(57);
const VALID_HUB = "https://hub.botbod.invalid";

test("validateHubUrl 仅放行合规 http/https 地址，拒绝空串、内嵌账密、非法协议与控制字符", () => {
  assert.equal(validateHubUrl(VALID_HUB), true);
  assert.equal(validateHubUrl("http://127.0.0.1:8000"), true);
  assert.equal(validateHubUrl("https://[::1]:8000/api"), true);
  assert.equal(validateHubUrl("https://my-hub.local:8443/prefix"), true);
  assert.equal(validateHubUrl("https://hub.botbod.invalid/@device"), true);
  assert.equal(validateHubUrl("https://hub.botbod.invalid/path?a=1#frag"), true);

  for (const bad of [
    "",
    "   ",
    "ftp://hub.botbod.invalid",
    "javascript:alert(1)",
    "https://user:pass@hub.botbod.invalid",
    "http://:@hub.invalid",
    "http://@hub.invalid",
    "http://user@hub.invalid",
    "http://:pass@hub.invalid",
    "https://hub.botbod.invalid/\u00ad",
    "https://hub.botbod.invalid/\u034f",
    "https://hub.botbod.invalid/\u061c",
    "https://hub.botbod.invalid/\u180e",
    "https://hub.botbod.invalid/\ufe00",
    "https://hub.botbod.invalid/\ufe0f",
    "https://hub.botbod.invalid/\ufff9",
    "https://hub.botbod.invalid/\ufffb",
    "https://hub.botbod.invalid/\u200b",
    "https://hub.botbod.invalid/\u200f",
    "https://hub.botbod.invalid/\u202a",
    "https://hub.botbod.invalid/\u202eevil",
    "https://hub.botbod.invalid/\u2060evil",
    "https://hub.botbod.invalid/\ufeffevil",
    "https://hub.botbod.invalid/\x80evil",
    "https://hub.botbod.invalid/\x85evil",
    "https://hub.botbod.invalid/\x9fevil",
    "https://hub.botbod.invalid/\x7fevil",
    "https://hub.botbod.invalid\n>evil=1",
    "https://hub.botbod.invalid\r",
    "https://hub.botbod.invalid/a b",
    'https://hub.botbod.invalid/"',
    "not-a-url",
  ]) {
    assert.equal(validateHubUrl(bad), false, `expected reject for ${JSON.stringify(bad)}`);
  }
});

test("isBotBodToken 放行 10..63 位 bbsdk_ 自主令牌并拦截非法格式", () => {
  assert.equal(isSdkToken, isBotBodToken);
  assert.equal(isBotBodToken(VALID_TOKEN), true);
  assert.equal(isBotBodToken("bbsdk_1234"), true);
  assert.equal(isBotBodToken(VALID_TOKEN_LONG), true);

  for (const bad of [
    "",
    "bbsdk_123",
    "bbsdk_" + "A".repeat(58),
    "invalid_prefix_token_01",
    "bbsdk_token\n>evil=1",
    "bbsdk_token\r",
    "bbsdk_token with space",
    "bbsdk_token\x00null",
    null,
    12345,
  ]) {
    assert.equal(isBotBodToken(bad), false, `expected reject for ${JSON.stringify(bad)}`);
  }
});

test("sendProvisioning 按序通过串口下发中枢地址与自主令牌并校验确认回执", async () => {
  let reader;
  let closed = false;
  const writes = [];
  const port = {
    readable: new ReadableStream({ start: (controller) => { reader = controller; } }),
    writable: new WritableStream({
      write(bytes) {
        const chunk = new TextDecoder().decode(bytes);
        writes.push(chunk);
        if (chunk.includes(">botbod_hub=")) {
          reader.enqueue(new TextEncoder().encode("@botbod_hub ok\n"));
        } else if (chunk.includes(">botbod_token=")) {
          reader.enqueue(new TextEncoder().encode("@botbod_token ok\n"));
        }
      },
    }),
    async open() {},
    async setSignals() {},
    async close() { closed = true; },
  };

  await sendProvisioning(port, { hubUrl: VALID_HUB, token: VALID_TOKEN }, { bootWaitMs: 0 });
  assert.deepEqual(writes, [
    `\n>botbod_hub=${VALID_HUB}\n`,
    `\n>botbod_token=${VALID_TOKEN}\n`,
  ]);
  assert.equal(closed, true);
  assert.equal(port.readable.locked, false);
  assert.equal(port.writable.locked, false);
});

test("未填写 hubUrl 时仅下发 >botbod_token= 指令", async () => {
  let reader;
  const writes = [];
  const port = {
    readable: new ReadableStream({ start: (controller) => { reader = controller; } }),
    writable: new WritableStream({
      write(bytes) {
        const chunk = new TextDecoder().decode(bytes);
        writes.push(chunk);
        reader.enqueue(new TextEncoder().encode("@botbod_token ok\n"));
      },
    }),
    async open() {},
    async setSignals() {},
    async close() {},
  };

  await sendSdkToken(port, VALID_TOKEN, { bootWaitMs: 0 });
  assert.deepEqual(writes, [`\n>botbod_token=${VALID_TOKEN}\n`]);
});

test("阻塞写流超时先汇报 token.writeTimeout 并等待底层流释放后关闭端口", { timeout: 5000 }, async () => {
  let finishWrite;
  let closed = false;
  class Port {
    constructor() {
      this.readable = new ReadableStream();
      this.serialWritable = new WritableStream({
        write: () => new Promise((resolve) => { finishWrite = resolve; }),
      });
    }
    get writable() { return this.serialWritable; }
    async open() {}
    async setSignals() {}
    async close() {
      assert.equal(this.readable.locked, false);
      assert.equal(this.serialWritable.locked, false);
      assert.equal(this.writable.locked, false);
      closed = true;
    }
  }
  installPacedSerial(Port).set({ chunk: 128, factor: 0 });
  const port = new Port();
  let reportTimeout;
  const reported = new Promise((resolve) => { reportTimeout = resolve; });
  const send = sendProvisioning(port, { token: VALID_TOKEN }, {
    timeoutMs: 1200,
    bootWaitMs: 0,
    onWriteTimeout: reportTimeout,
  });
  const rejected = assert.rejects(send, (error) => error.i18n?.key === "token.writeTimeout");
  try {
    const error = await Promise.race([reported, send]);
    assert.equal(error.i18n.key, "token.writeTimeout");
    assert.equal(port.serialWritable.locked, true);
    assert.equal(closed, false);
  } finally {
    finishWrite?.();
  }
  await rejected;
  assert.equal(closed, true);
});

function createRetryPort(failures = 0, errorName = "InvalidStateError") {
  let controller;
  const p = {
    calls: 0, writes: [], signals: [], closes: 0,
    readable: null, writable: null,
    async open() {
      this.calls++;
      if (this.calls <= failures) {
        throw new DOMException("The port is already open.", errorName);
      }
      this.readable = new ReadableStream({ start(c) { controller = c; } });
      this.writable = new WritableStream({
        write(value) {
          const text = new TextDecoder().decode(value);
          p.writes.push(text);
          controller.enqueue(new TextEncoder().encode("@botbod_token ok\n"));
        },
      });
    },
    async setSignals(signals) { this.signals.push(signals); },
    async close() {
      this.closes++;
      this.readable = this.writable = null;
    },
  };
  return p;
}

test("异步关闭竞态下的 InvalidStateError 可在限时内重试打开", async () => {
  const p = createRetryPort(2);
  await sendSdkToken(p, VALID_TOKEN, { retryMs: 10, openRetryMs: 1, bootWaitMs: 0 });
  assert.equal(p.calls, 3);
  assert.deepEqual(p.writes, [`\n>botbod_token=${VALID_TOKEN}\n`]);
  assert.equal(p.closes, 1);
  assert.deepEqual(p.signals, [{ dataTerminalReady: false, requestToSend: false }]);
});

test("权限或硬件 I/O 错误不重试且不误关闭他人占用的串口", async () => {
  for (const name of ["SecurityError", "NetworkError"]) {
    const p = createRetryPort(1, name);
    await assert.rejects(sendSdkToken(p, VALID_TOKEN, { bootWaitMs: 0 }), (error) => error.i18n?.key === "token.openFailed");
    assert.equal(p.calls, 1);
    assert.equal(p.closes, 0);
    assert.equal(p.writes.length, 0);
  }
});

test("打开端口前即拦截非法令牌与非法中枢地址，绝不触发端口打开", async () => {
  const p = createRetryPort();
  await assert.rejects(sendProvisioning(p, { token: "bad\ntoken" }), (e) => e.i18n?.key === "token.invalid");
  for (const badHub of [
    "ftp://bad.host",
    "http://:@hub.invalid",
    "https://hub.botbod.invalid/\u00ad",
    "https://hub.botbod.invalid/\u034f",
    "https://hub.botbod.invalid/\ufe00",
    "https://hub.botbod.invalid/\ufff9",
    "https://hub.botbod.invalid/\u200b",
    "https://hub.botbod.invalid/\x85evil",
    "https://hub.botbod.invalid/\u202eevil",
  ]) {
    await assert.rejects(sendProvisioning(p, { hubUrl: badHub, token: VALID_TOKEN }), (e) => e.i18n?.key === "hub.invalid");
  }
  assert.equal(p.calls, 0);
});

test("index.html 烧录完成自动配网同步读取并校验 hubUrlInput 当前值", async () => {
  const html = await readFile(new URL("../index.html", import.meta.url), "utf8");
  const sendMatch = html.match(/const send = async \(port, statusEl, says = \{\}\) => \{[\s\S]*?\n    \};/);
  assert.ok(sendMatch, "expected send() helper in index.html");
  assert.equal(sendMatch[0].includes("hubUrlInput.value.trim()"), true);
  assert.equal(sendMatch[0].includes("validateHubUrl(targetHub)"), true);
  assert.equal(sendMatch[0].includes("const targetHub = hubUrl()"), false);
});

test("token-memory 严格遵守自主存储键名且在记住并送达前不落盘", () => {
  const store = new Map();
  const storage = {
    getItem: (k) => store.get(k) ?? null,
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };

  assert.equal(STORAGE_KEY, "botbod-web-flasher:sdk-token");
  assert.equal(HUB_URL_KEY, "botbod-web-flasher:hub-url");

  // 启动时自动清理本地存储中被污染的非法条目
  store.set(STORAGE_KEY, "bad_token");
  store.set(HUB_URL_KEY, "javascript:alert(1)");
  const mem = createTokenMemory(storage, isBotBodToken, validateHubUrl);
  assert.equal(mem.token(), null);
  assert.equal(mem.hubUrl(), "");
  assert.equal(store.size, 0);

  assert.equal(mem.enterHubUrl(VALID_HUB), true);
  assert.equal(mem.enter(VALID_TOKEN), true);
  assert.equal(mem.saved(), false);

  mem.setRemember(true);
  assert.equal(mem.saved(), false);

  mem.sent(VALID_TOKEN);
  assert.equal(mem.saved(), true);
  assert.equal(store.get(STORAGE_KEY), VALID_TOKEN);
  assert.equal(store.get(HUB_URL_KEY), VALID_HUB);

  mem.forget();
  assert.equal(mem.saved(), false);
  assert.equal(mem.token(), VALID_TOKEN);

  mem.setRemember(true);
  assert.equal(mem.saved(), true);
  mem.clear();
  assert.equal(mem.saved(), false);
  assert.equal(mem.token(), null);
  assert.equal(mem.hubUrl(), "");
});
