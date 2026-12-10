// 五项串口硬件参数校验、禁止键拦截、读写闭环、限速写与防 XSS 渲染单元测试

import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const load = (name) => import(new URL(`../${name}`, import.meta.url));
const { DeviceSettingsSession, SETTINGS, flattenStatus, parseStatus, statusRows, validateSetting } =
  await load("device-settings.js");
const { installPacedSerial } = await load("paced-serial.js");
const html = await readFile(new URL("../index.html", import.meta.url), "utf8");

const initial = () => ({
  board: "M5Stack StickS3",
  chat: true,
  device: { name: "BotBod-test", fw: "test", sleep: 0, brightness: 80, volume: 70, mic_gain: 30, speaker: true },
});

class Port {
  constructor() {
    this.state = initial();
    this.commands = [];
    this.chunks = [];
    this.pending = "";
    this._readable = new ReadableStream({ start: (c) => { this.controller = c; } });
    this._writable = new WritableStream({
      write: (bytes) => {
        this.chunks.push(bytes.length);
        this.pending += new TextDecoder().decode(bytes);
        let nl;
        let result;
        while ((nl = this.pending.indexOf("\n")) >= 0) {
          const command = this.pending.slice(0, nl).trim();
          this.pending = this.pending.slice(nl + 1);
          if (command) result = this.command(command);
        }
        return result;
      },
    });
  }
  get readable() { return this._readable; }
  get writable() { return this._writable; }
  command(command) {
    this.commands.push(command);
    if (this.onWrite) return this.onWrite(command);
    if (command === ">status") return this.status();
    const [key, raw] = command.slice(1).split("=");
    this.state.device[key] = key === "speaker" ? raw === "1" : Number(raw);
    this.emit(`\x1b[0;32mI (12) botbod_ble: cmd ${key}=${raw} -> ok\x1b[0m\r\n`);
  }
  async open(options) { this.options = options; }
  async setSignals(signals) { this.signals = signals; }
  async close() {
    if (this._readable.locked || this._writable.locked) throw new TypeError("locked stream");
    this.closed = true;
  }
  emit(text) {
    for (const byte of new TextEncoder().encode(text)) this.controller.enqueue(Uint8Array.of(byte));
  }
  status() { this.emit(`I (5) other: log line\n@status ${JSON.stringify(this.state)}\r\n`); }
}

async function connect(port = new Port(), options = {}) {
  const session = new DeviceSettingsSession(port, { timeout: 50, ...options });
  await session.connect({ readyTimeout: 100 });
  return { port, session };
}

test("连接时仅读取 @status 且保持 115200 与 DTR/RTS 保护", async (t) => {
  const port = new Port();
  port.state.board = "中文测试设备";
  const { session } = await connect(port);
  t.after(() => session.close());
  assert.equal((await session.query()).board, "中文测试设备");
  assert.deepEqual(port.commands, [">status", ">status"]);
  assert.equal(port.options.baudRate, 115200);
  assert.deepEqual(port.signals, { dataTerminalReady: false, requestToSend: false });
});

test("五项参数写入均等待 ok 并回读校验（包含 0 与 false 边界）", async (t) => {
  const { port, session } = await connect();
  t.after(() => session.close());
  assert.equal((await session.set("brightness", 10)).device.brightness, 10);
  assert.equal((await session.set("brightness", 100)).device.brightness, 100);
  assert.equal((await session.set("sleep", 0)).device.sleep, 0);
  assert.equal((await session.set("sleep", 3600)).device.sleep, 3600);
  assert.equal((await session.set("volume", 0)).device.volume, 0);
  assert.equal((await session.set("speaker", false)).device.speaker, false);
  assert.equal((await session.set("mic_gain", 36)).device.mic_gain, 36);
  assert.deepEqual(port.commands, [
    ">status",
    ">brightness=10", ">status",
    ">brightness=100", ">status",
    ">sleep=0", ">status",
    ">sleep=3600", ">status",
    ">volume=0", ">status",
    ">speaker=0", ">status",
    ">mic_gain=36", ">status",
  ]);
});

test("并发修改请求自动串行排队执行", async (t) => {
  const { port, session } = await connect();
  t.after(() => session.close());
  await Promise.all([session.set("brightness", 55), session.set("volume", 42)]);
  assert.deepEqual(port.commands.slice(1), [">brightness=55", ">status", ">volume=42", ">status"]);
});

test("越界数值、非法布尔类型与禁止键在写串口前全部拒绝", async (t) => {
  const { port, session } = await connect();
  t.after(() => session.close());
  const bad = [
    ["brightness", 9],
    ["brightness", 105],
    ["sleep", -1],
    ["sleep", 3601],
    ["sleep", NaN],
    ["sleep", 1.5],
    ["sleep", "10"],
    ["volume", -1],
    ["volume", 101],
    ["mic_gain", -1],
    ["mic_gain", 50],
    ["speaker", "true"],
    ["speaker", 1],
    ["wifi_ssid", "HomeNet"],
    ["wifi.ssid", "HomeNet"],
    ["wifi.forget", 1],
    ["wifi.pass", "x"],
    ["botbod_token", "bbsdk_test_1234"],
    ["__proto__", 0],
    ["constructor", 0],
    ["toString", 0],
  ];
  for (const [key, value] of bad) {
    assert.throws(() => session.set(key, value), `${key}=${JSON.stringify(value)}`);
  }
  assert.deepEqual(port.commands, [">status"]);
  assert.equal(validateSetting("speaker", true), 1);
});

test("下位机拒绝值时抛出 REJECTED 错误", async (t) => {
  const { port, session } = await connect();
  t.after(() => session.close());
  port.onWrite = () => port.emit("I (9) botbod_ble: cmd volume=20 -> error: bad value\n");
  await assert.rejects(session.set("volume", 20), { code: "REJECTED" });
});

test("下位机回读不一致时抛出 READBACK 错误", async (t) => {
  const { port, session } = await connect();
  t.after(() => session.close());
  port.onWrite = (c) => (c === ">status" ? port.status() : port.emit("botbod_ble: cmd volume=20 -> ok\n"));
  await assert.rejects(session.set("volume", 20), { code: "READBACK" });
});

test("其他键的 ok 回执不误判成功且超时后清理监听器", async (t) => {
  const { port, session } = await connect();
  t.after(() => session.close());
  port.onWrite = () => port.emit("botbod_ble: cmd sleep=0 -> ok\n");
  await assert.rejects(session.set("volume", 20), { code: "TIMEOUT" });
  assert.equal(session.waiters.size, 0);
});

test("写流阻塞超时并在关闭时安全释放端口", async () => {
  const { port, session } = await connect();
  let finish;
  port.onWrite = () => new Promise((resolve) => { finish = resolve; });
  await assert.rejects(session.query(15), { code: "TIMEOUT" });
  await session.close();
  assert.ok(port.closed);
  finish();
});

test("未连接控制台设备连接超时自动关闭端口", async () => {
  const port = new Port();
  port.onWrite = () => {};
  const session = new DeviceSettingsSession(port);
  await assert.rejects(session.connect({ readyTimeout: 20 }), { code: "CONNECT_TIMEOUT" });
  assert.ok(port.closed);
  assert.deepEqual(port.commands, [">status"]);
});

test("畸形或越界 @status 报文抛出 STATUS 错误", () => {
  assert.equal(parseStatus("some log"), null);
  assert.throws(() => parseStatus("@status {bad}"), { code: "STATUS" });
  assert.throws(() => parseStatus('@status {"board":"x","device":{}}'), { code: "STATUS" });
  assert.throws(() => parseStatus('@status {"board":"x","device":{"sleep":0,"brightness":5,"volume":0,"mic_gain":0,"speaker":true}}'), { code: "STATUS" });
});

test("CH342 串口分片限速写入与流锁释放机制完整生效", async (t) => {
  class PacedPort extends Port {
    get writable() { return this._writable; }
    async open(options) { return super.open(options); }
  }
  const pacing = installPacedSerial(PacedPort);
  pacing.set({ chunk: 4, factor: 0 });
  const port = new PacedPort();
  const { session } = await connect(port);
  t.after(() => session.close());
  await session.set("volume", 42);
  assert.deepEqual(port.commands, [">status", ">volume=42", ">status"]);
  assert.ok(port.chunks.length > 3 && port.chunks.every((n) => n <= 4), String(port.chunks));
});

test("statusRows 完整展平状态并支持自主 hub 标签映射且限制过深嵌套", () => {
  const status = {
    board: "StickS3", chat: false,
    device: {
      name: "BotBod", fw: "1.0.0", battery: 90,
      wifi: { on: true, state: "connected", ssid: "Office_WiFi", ip: "192.0.2.1", rssi: -54 },
      hub: { host: "https://hub.botbod.invalid", vm: "grok-bot", token: true, state: "Connected" },
      link: { paired: true, state: "ready" },
      volume: 0, speaker: false, mic_gain: 30, brightness: 100, sleep: 0, last: "ready", future: { list: [] },
    },
  };
  const rows = statusRows(status);
  assert.equal(rows.length, flattenStatus(status).length);
  const shown = Object.fromEntries(rows);
  assert.equal(shown["Has hub credential"], "true");
  assert.equal(shown["Hub VM"], "grok-bot");
  assert.equal(shown["Hub host"], "https://hub.botbod.invalid");
  assert.equal(shown["Speaker on"], "false");
  assert.equal(shown["device.future.list"], "[]");

  assert.deepEqual(statusRows({ constructor: 1, toString: 2 }), [["constructor", "1"], ["toString", "2"]]);
  let deep = {};
  for (let i = 0; i < 5000; i++) deep = { d: deep };
  assert.equal(statusRows(deep).length, 1);
});

test("表单控件严格设置 step=1 及边界属性，且脚本禁用危险注入接口", () => {
  for (const key of Object.keys(SETTINGS).filter((k) => k !== "speaker")) {
    const input = html.match(new RegExp(`<input id="set-${key}"[^>]*>`))?.[0];
    assert.ok(input, key);
    assert.match(input, /\bstep="1"/, key);
    assert.match(input, new RegExp(`\\bmin="${SETTINGS[key].min}"`), key);
    assert.match(input, new RegExp(`\\bmax="${SETTINGS[key].max}"`), key);
  }
  assert.match(html, /<input id="set-speaker" type="checkbox">/);
  const inlineStart = html.lastIndexOf('<script type="module">');
  const inlineEnd = html.lastIndexOf("</script>");
  const script = html.slice(inlineStart, inlineEnd);
  assert.ok(inlineStart > 0 && inlineEnd > inlineStart && script.length > 1000);
  const forbiddenSink = new RegExp(
    ["inner" + "HTML", "insertAdjacent" + "HTML", "outer" + "HTML", "ev" + "al\\(", "console\\."].join("|"),
  );
  assert.doesNotMatch(script, forbiddenSink);
});

test("获取 writer 失败时必须释放自身已持有的 reader 锁", async () => {
  const port = new Port();
  const otherWriter = port.writable.getWriter();
  const session = new DeviceSettingsSession(port);
  try {
    await assert.rejects(session.connect(), TypeError);
    assert.equal(port.readable.locked, false);
    assert.equal(port.writable.locked, true);
  } finally {
    otherWriter.releaseLock();
    session.reader?.releaseLock();
  }
  await port.close();
  assert.equal(port.closed, true);
});
