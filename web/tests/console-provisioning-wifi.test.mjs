// BotBod USB-C 四合一串口配网（Wi-Fi 校验、按序下发、老固件降级与日志脱敏）单元测试

import assert from "node:assert/strict";
import test from "node:test";

import {
  probeSerialStatus,
  sendProvisioning,
  validateDeviceId,
  validateWifiPassword,
  validateWifiSsid,
} from "../botbod-provisioning.js";
import { createSessionLog, redactText } from "../flasher-core.js";

const VALID_TOKEN = "bbsdk_wifi_combo_token_01";
const VALID_HUB = "https://hub.botbod.invalid";

test("validateWifiSsid 放行 1..32 UTF-8 字节并拦截空串、超长字节及换行控制字符", () => {
  assert.equal(validateWifiSsid("MyHomeWiFi"), true);
  assert.equal(validateWifiSsid("BotBod 客厅 2.4G"), true);
  assert.equal(validateWifiSsid("A".repeat(32)), true);
  // 10 个汉字 = 30 UTF-8 字节（放行）；11 个汉字 = 33 UTF-8 字节（拦截）
  assert.equal(validateWifiSsid("中".repeat(10)), true);
  assert.equal(validateWifiSsid("中".repeat(11)), false);

  for (const bad of [
    "",
    "A".repeat(33),
    "Home\n>botbod_token=evil",
    "Home\rWiFi",
    "Home\tWiFi",
    "Home\x00WiFi",
    "Home\x7fWiFi",
    "Home\x85WiFi",
    null,
    undefined,
    12345,
  ]) {
    assert.equal(validateWifiSsid(bad), false, `expected SSID reject for ${JSON.stringify(bad)}`);
  }
});

test("validateWifiPassword 放行开放热点空串与 8..63 字节 UTF-8 密码，拦截短密码、超长多字节密码与换行控制字符", () => {
  assert.equal(validateWifiPassword(""), true);
  assert.equal(validateWifiPassword("12345678"), true);
  assert.equal(validateWifiPassword("pass with spaces 99"), true);
  assert.equal(validateWifiPassword("P".repeat(63)), true);
  // 21 个汉字 = 63 UTF-8 字节（放行）；22 个汉字 = 66 UTF-8 字节（超出固件 63 字节上限，必须拦截）
  assert.equal(validateWifiPassword("测".repeat(21)), true);
  assert.equal(validateWifiPassword("测".repeat(22)), false);

  for (const bad of [
    "short7!",
    "1234567",
    "P".repeat(64),
    "goodpass\n>evil=1",
    "goodpass\r123",
    "goodpass\x00123",
    "goodpass\x1b123",
    "goodpass\x7f123",
    null,
    12345678,
  ]) {
    assert.equal(validateWifiPassword(bad), false, `expected password reject for ${JSON.stringify(bad)}`);
  }
});

test("非法 Wi-Fi SSID 或密码在打开串口前即拦截，绝不调用 port.open", async () => {
  let opened = 0;
  const port = {
    async open() { opened += 1; },
    async setSignals() {},
    async close() {},
  };

  await assert.rejects(
    sendProvisioning(port, {
      hubUrl: VALID_HUB,
      token: VALID_TOKEN,
      wifiSsid: "Bad\nSsid",
      wifiPassword: "ValidPassword123",
    }),
    (err) => err.i18n?.key === "wifi.invalidSsid",
  );
  await assert.rejects(
    sendProvisioning(port, {
      hubUrl: VALID_HUB,
      token: VALID_TOKEN,
      wifiSsid: "GoodHome",
      wifiPassword: "123",
    }),
    (err) => err.i18n?.key === "wifi.invalidPassword",
  );
  await assert.rejects(
    sendProvisioning(port, {
      hubUrl: VALID_HUB,
      token: VALID_TOKEN,
      wifiSsid: "GoodHome",
      wifiPassword: "goodpass\n>wifi.connect",
    }),
    (err) => err.i18n?.key === "wifi.invalidPassword",
  );
  assert.equal(opened, 0);
});

function createMockPort(responder) {
  let controller;
  const writes = [];
  let closed = false;
  const port = {
    readable: new ReadableStream({ start: (c) => { controller = c; } }),
    writable: new WritableStream({
      write(bytes) {
        const text = new TextDecoder().decode(bytes);
        writes.push(text);
        const reply = responder(text);
        if (reply) controller.enqueue(new TextEncoder().encode(reply));
      },
    }),
    async open() {},
    async setSignals() {},
    async close() { closed = true; },
  };
  return { port, writes, isClosed: () => closed };
}

test("sendProvisioning 按序四合一写入 Wi-Fi、密码、中枢地址、设备令牌与 >wifi.connect", async () => {
  const { port, writes, isClosed } = createMockPort((chunk) => {
    if (chunk.includes(">wifi.ssid=")) return "@wifi.ssid ok\n";
    if (chunk.includes(">wifi.pass=")) return "@wifi.pass ok\n";
    if (chunk.includes(">botbod_hub=")) return "@botbod_hub ok\n";
    if (chunk.includes(">botbod_token=")) return "@botbod_token ok\n";
    if (chunk.includes(">wifi.connect")) return "@wifi.connect ok\n";
    return null;
  });

  await sendProvisioning(
    port,
    {
      hubUrl: VALID_HUB,
      token: VALID_TOKEN,
      wifiSsid: "StudioWiFi",
      wifiPassword: "My Super Secret 2026",
      autoConnectWifi: true,
    },
    { bootWaitMs: 0, wifiStepTimeoutMs: 200 },
  );

  assert.deepEqual(writes, [
    "\n>wifi.ssid=StudioWiFi\n",
    "\n>wifi.pass=My Super Secret 2026\n",
    `\n>botbod_hub=${VALID_HUB}\n`,
    `\n>botbod_token=${VALID_TOKEN}\n`,
    "\n>wifi.connect\n",
  ]);
  assert.equal(isClosed(), true);
});

test("开放热点留空密码跳过 >wifi.pass=，且旧固件无 Wi-Fi 回执时短超时降级兼容", async () => {
  const { port, writes, isClosed } = createMockPort((chunk) => {
    // 模拟旧固件不回复 @wifi.ssid 与 @wifi.connect，但正常响应 hub 与 token
    if (chunk.includes(">botbod_hub=")) return "@botbod_hub ok\n";
    if (chunk.includes(">botbod_token=")) return "@botbod_token ok\n";
    return null;
  });

  const res = await sendProvisioning(
    port,
    {
      hubUrl: VALID_HUB,
      token: VALID_TOKEN,
      wifiSsid: "GuestOpenNet",
      wifiPassword: "",
      autoConnectWifi: true,
    },
    { bootWaitMs: 0, wifiStepTimeoutMs: 25 },
  );

  assert.deepEqual(writes, [
    "\n>wifi.ssid=GuestOpenNet\n",
    `\n>botbod_hub=${VALID_HUB}\n`,
    `\n>botbod_token=${VALID_TOKEN}\n`,
    "\n>wifi.connect\n",
  ]);
  assert.equal(res?.confirmed, false);
  assert.deepEqual(res?.unconfirmedSteps, ["wifiSsid", "wifiConnect"]);
  assert.equal(isClosed(), true);
});

test("Wi-Fi SSID/密码/联网任一步被设备明确拒绝时立即报错终止，绝不谎报成功", async () => {
  for (const [rejectCmd, expectedKey] of [
    ["wifi.ssid", "wifi.ssidFailed"],
    ["wifi.pass", "wifi.passFailed"],
    ["wifi.connect", "wifi.connectFailed"],
  ]) {
    const { port, isClosed } = createMockPort((chunk) => {
      const m = chunk.trim().match(/^>([^=\s]+)/);
      if (!m) return null;
      const key = m[1];
      return `@${key} ${key === rejectCmd ? "error invalid" : "ok"}\n`;
    });
    await assert.rejects(
      sendProvisioning(
        port,
        {
          hubUrl: VALID_HUB,
          token: VALID_TOKEN,
          wifiSsid: "LabNet",
          wifiPassword: "ValidPassword123",
          autoConnectWifi: true,
        },
        { bootWaitMs: 0, wifiStepTimeoutMs: 200 },
      ),
      (err) => err.i18n?.key === expectedKey,
    );
    assert.equal(isClosed(), true);
  }
});

test("flasher-core 日志脱敏彻底屏蔽 >wifi.pass=、管理员密码与各类控制台令牌", () => {
  const wifiSecret = "HomeWiFi Pass 987654";
  const adminSecret = "AdminConsole#2026";
  const mcpTok = "bbmcp_live_secret_token_999";
  const conTok = "bbcon_session_secret_888";
  const sdkTok = "bbsdk_device_secret_777";

  const rawLines = [
    `>wifi.pass=${wifiSecret}`,
    `{"admin_password":"${adminSecret}","console_password":"${adminSecret}","mcp_token":"${mcpTok}"}`,
    `admin_password=${adminSecret} bot_token=xoxb-secret-12345 signing_secret=whsec_99887766`,
    `issued ${mcpTok} and ${conTok} and ${sdkTok}`,
  ].join("\n");

  const masked = redactText(rawLines);
  for (const plain of [wifiSecret, adminSecret, mcpTok, conTok, sdkTok, "xoxb-secret-12345", "whsec_99887766"]) {
    assert.equal(masked.includes(plain), false, `plaintext secret leaked: ${plain}`);
  }
  assert.ok(masked.includes(">wifi.pass=<redacted:"), "wifi.pass line must keep command prefix and redact value");

  const sessionLog = createSessionLog();
  sessionLog.add("serial", `>wifi.pass=${wifiSecret}`);
  sessionLog.add("console", { admin_password: adminSecret, token: mcpTok });
  const text = sessionLog.text();
  assert.equal(text.includes(wifiSecret), false);
  assert.equal(text.includes(adminSecret), false);
  assert.equal(text.includes(mcpTok), false);
});

test("probeSerialStatus 读取固件 @status 真实 node_id，sendProvisioning 下发 >botbod_device_id 并兼容 err/error 报错", async () => {
  assert.equal(validateDeviceId("bb-175c-a1b2c3"), true);
  assert.equal(validateDeviceId("bad id\n>evil"), false);

  const probeMock = createMockPort((chunk) => {
    if (chunk.includes(">status")) {
      return '@status {"node_id":"bb-175c-a1b2c3","board":"botbod-waveshare-s3-175c","device":{"brightness":80}}\n';
    }
    return null;
  });
  const st = await probeSerialStatus(probeMock.port, { timeoutMs: 500 });
  assert.equal(st?.node_id, "bb-175c-a1b2c3");
  assert.equal(probeMock.isClosed(), true);

  const bindMock = createMockPort((chunk) => {
    if (chunk.includes(">botbod_device_id=")) return "@botbod_device_id ok\n";
    if (chunk.includes(">botbod_hub=")) return "@botbod_hub ok\n";
    if (chunk.includes(">botbod_token=")) return "@botbod_token ok\n";
    return null;
  });
  await sendProvisioning(
    bindMock.port,
    { deviceId: "bb-175c-a1b2c3", hubUrl: VALID_HUB, token: VALID_TOKEN },
    { bootWaitMs: 0, wifiStepTimeoutMs: 200 },
  );
  assert.deepEqual(bindMock.writes, [
    "\n>botbod_device_id=bb-175c-a1b2c3\n",
    `\n>botbod_hub=${VALID_HUB}\n`,
    `\n>botbod_token=${VALID_TOKEN}\n`,
  ]);

  // 同时兼容旧版 err invalid 与新版 error invalid，绝不干等超时
  for (const errLine of ["@botbod_token err invalid\n", "@botbod_token error invalid\n"]) {
    const errMock = createMockPort((chunk) => {
      if (chunk.includes(">botbod_token=")) return errLine;
      return null;
    });
    await assert.rejects(
      sendProvisioning(errMock.port, { token: VALID_TOKEN }, { bootWaitMs: 0, timeoutMs: 1500 }),
      (err) => err.i18n?.key === "token.rejected",
    );
  }
});
