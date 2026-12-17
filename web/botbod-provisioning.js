// BotBod 自主中枢配网、Wi-Fi 四合一写入与设备令牌串口下发模块
// 在烧录后、统一控制台一键激活或“已安装固件？”面板中，将 Wi-Fi 凭据、自主中枢地址与 bbsdk_ 令牌写入设备 NVS。

import { LocalizedError } from "./i18n.js";

const UTF8_ENCODER = new TextEncoder();

// 自主设备令牌正则：须以 bbsdk_ 开头，总长 10..63 字节，仅含 ASCII URL 安全令牌字符，绝不含控制符或空白。
export const isBotBodToken = (token) =>
  typeof token === "string" &&
  token.length >= 10 &&
  token.length <= 63 &&
  // eslint-disable-next-line no-control-regex
  !/[\s\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]/.test(token) &&
  /^bbsdk_[A-Za-z0-9._~+/-]{4,57}$/.test(token);

export const isSdkToken = isBotBodToken;

// 严格拦截空白、Unicode 控制符/格式符/隐形修饰符及引号反斜杠，并仅放行 ASCII 可见安全字符。
// eslint-disable-next-line no-control-regex
const FORBIDDEN_HUB_CHARS = /[\s\p{Cc}\p{Cf}\p{Cs}\p{Co}\p{Cn}\p{Mn}\p{Default_Ignorable_Code_Point}"'<>\\]/u;
const VISIBLE_ASCII_RE = /^[\x21-\x7e]+$/;

// 严格拒绝换行与 ASCII / C1 控制字符，防止串口命令注入。
// eslint-disable-next-line no-control-regex
const WIFI_CONTROL_RE = /[\r\n\x00-\x1f\x7f-\x9f]/;

// 校验 Wi-Fi 名称（SSID）：1..32 字节 UTF-8，拒绝换行与控制字符。
export function validateWifiSsid(ssid) {
  if (typeof ssid !== "string" || ssid.length === 0) return false;
  if (WIFI_CONTROL_RE.test(ssid)) return false;
  const byteLength = UTF8_ENCODER.encode(ssid).length;
  return byteLength >= 1 && byteLength <= 32;
}

// 校验 Wi-Fi 密码：允许空串表示开放热点，加密网络须为 8..63 字节 UTF-8，拒绝换行与控制字符。
export function validateWifiPassword(pass) {
  if (typeof pass !== "string") return false;
  if (pass.length === 0) return true;
  if (WIFI_CONTROL_RE.test(pass)) return false;
  const byteLength = UTF8_ENCODER.encode(pass).length;
  return byteLength >= 8 && byteLength <= 63;
}

// 严格校验自主中枢地址：仅允许 http:// 或 https://，拒绝空白、控制与格式字符、不可见字符、引号及权威段内嵌 @ 账密。
export function validateHubUrl(url) {
  if (typeof url !== "string" || url.length === 0 || url.length > 255) return false;
  if (FORBIDDEN_HUB_CHARS.test(url)) return false;
  if (!VISIBLE_ASCII_RE.test(url)) return false;
  if (!/^https?:\/\//i.test(url)) return false;
  const authority = url.slice(url.indexOf("://") + 3).split(/[/?#]/, 1)[0];
  if (!authority || authority.includes("@")) return false;
  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    return false;
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return false;
  if (parsed.username || parsed.password) return false;
  if (!parsed.hostname) return false;
  return true;
}

export const isValidHubUrl = validateHubUrl;

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// 在已打开的端口上写入单行串口指令（附带写流阻塞超时保护）。
async function writeLineWithTimeout({ port, commandLine, deadline, onWriteTimeout }) {
  const writer = port.writable.getWriter();
  let timer;
  let write;
  try {
    write = writer.write(UTF8_ENCODER.encode(`\n${commandLine}\n`));
    const finished = await Promise.race([
      write.then(() => true),
      new Promise((resolve) => {
        timer = setTimeout(() => resolve(false), Math.max(0, deadline - Date.now()));
      }),
    ]);
    if (!finished) {
      const error = new LocalizedError("token.writeTimeout");
      onWriteTimeout(error);
      throw error;
    }
  } finally {
    clearTimeout(timer);
    await write?.catch(() => {});
    writer.releaseLock();
  }
}

// 在已打开的端口上发送一条必选串口配置行并循环重试等待确认响应。
async function sendCommandAndWait({
  port,
  getAnswer,
  commandLine,
  deadline,
  retryMs,
  onWriteTimeout,
}) {
  while (!getAnswer() && Date.now() < deadline) {
    await writeLineWithTimeout({ port, commandLine, deadline, onWriteTimeout });
    const wait = Math.min(deadline, Date.now() + retryMs);
    while (!getAnswer() && Date.now() < wait) await sleep(Math.min(100, wait - Date.now()));
  }
}

// 发送可选 Wi-Fi 扩展命令：等待 ok 确认或在短超时后静默降级以兼容未实现该回执的固件。
async function sendOptionalWifiCommand({
  port,
  getAnswer,
  commandLine,
  deadline,
  stepTimeoutMs,
  onWriteTimeout,
}) {
  if (Date.now() >= deadline) return;
  await writeLineWithTimeout({ port, commandLine, deadline, onWriteTimeout });
  const waitUntil = Math.min(deadline, Date.now() + Math.max(0, stepTimeoutMs));
  while (!getAnswer() && Date.now() < waitUntil) {
    await sleep(Math.min(50, Math.max(0, waitUntil - Date.now())));
  }
}

// 校验自主设备标识：仅允许 ASCII 字母数字及 . _ : -，总长 1..128 字符，杜绝串口注入。
export function validateDeviceId(deviceId) {
  return typeof deviceId === "string" && /^[A-Za-z0-9._:-]{1,128}$/.test(deviceId);
}

// 统一规范固件串口错误前缀：同时兼容 `error <reason>` 与旧版 `err <reason>`。
function normalizeSerialAnswer(raw) {
  if (!raw) return null;
  const trimmed = String(raw).trim();
  if (/^err\s+/i.test(trimmed)) {
    return trimmed.replace(/^err\s+/i, "error ");
  }
  return trimmed;
}

// 通过串口安全读取固件 @status 状态 JSON（用于在铸造配网令牌前读取真实 node_id）。
export async function probeSerialStatus(
  port,
  {
    timeoutMs = 2500,
    openTimeoutMs = 3000,
    openRetryMs = 100,
  } = {},
) {
  const openingDeadline = Date.now() + openTimeoutMs;
  for (;;) {
    try {
      await port.open({ baudRate: 115200 });
      break;
    } catch (e) {
      const remaining = openingDeadline - Date.now();
      if (e.name === "InvalidStateError" && !port.readable && !port.writable && remaining > 0) {
        await sleep(Math.min(openRetryMs, remaining));
        continue;
      }
      return null;
    }
  }
  await port.setSignals({ dataTerminalReady: false, requestToSend: false }).catch(() => {});

  const reader = port.readable.getReader();
  let parsedStatus = null;
  const reading = (async () => {
    const decoder = new TextDecoder();
    let text = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) return;
      text += decoder.decode(value, { stream: true });
      let nl;
      while ((nl = text.indexOf("\n")) >= 0) {
        const line = text.slice(0, nl).replace(/\r$/, "").trim();
        text = text.slice(nl + 1);
        const idx = line.indexOf("@status ");
        if (idx >= 0) {
          const jsonPart = line.slice(idx + "@status ".length).trim();
          try {
            const obj = JSON.parse(jsonPart);
            if (obj && typeof obj === "object") {
              parsedStatus = obj;
              return;
            }
          } catch {
            // 忽略截断或不完整日志行，继续等待
          }
        }
      }
    }
  })().catch(() => {});

  try {
    const deadline = Date.now() + timeoutMs;
    await writeLineWithTimeout({
      port,
      commandLine: ">status",
      deadline,
      onWriteTimeout: () => {},
    }).catch(() => {});
    while (!parsedStatus && Date.now() < deadline) {
      await sleep(Math.min(50, Math.max(0, deadline - Date.now())));
    }
  } finally {
    await reader.cancel().catch(() => {});
    await reading;
    reader.releaseLock();
    await port.close().catch(() => {});
  }
  return parsedStatus;
}

// 通过串口安全下发可选 Wi-Fi 凭据、设备标识、自主中枢地址、设备令牌及自动联网指令。
export async function sendProvisioning(
  port,
  {
    hubUrl = "",
    token,
    deviceId = "",
    wifiSsid = "",
    wifiPassword = "",
    autoConnectWifi = false,
  } = {},
  {
    timeoutMs = 25000,
    retryMs = 3000,
    openTimeoutMs = 3000,
    openRetryMs = 100,
    bootWaitMs = 1000,
    wifiStepTimeoutMs = 1500,
    onWriteTimeout = () => {},
  } = {},
) {
  const cleanHubUrl = typeof hubUrl === "string" ? hubUrl.trim() : "";
  if (hubUrl !== "" && hubUrl !== null && hubUrl !== undefined && !validateHubUrl(hubUrl)) {
    throw new LocalizedError("hub.invalid");
  }
  const cleanDeviceId = typeof deviceId === "string" ? deviceId.trim() : "";
  if (deviceId !== "" && deviceId !== null && deviceId !== undefined && !validateDeviceId(cleanDeviceId)) {
    throw new LocalizedError("token.invalid");
  }
  if (!isBotBodToken(token)) {
    throw new LocalizedError("token.invalid");
  }
  const hasWifiSsid = wifiSsid !== "" && wifiSsid !== null && wifiSsid !== undefined;
  if (hasWifiSsid && !validateWifiSsid(wifiSsid)) {
    throw new LocalizedError("wifi.invalidSsid");
  }
  const hasWifiPassword = wifiPassword !== "" && wifiPassword !== null && wifiPassword !== undefined;
  if (hasWifiPassword && !validateWifiPassword(wifiPassword)) {
    throw new LocalizedError("wifi.invalidPassword");
  }
  if (wifiPassword !== undefined && wifiPassword !== null && typeof wifiPassword !== "string") {
    throw new LocalizedError("wifi.invalidPassword");
  }

  // 若此前串口尚在异步关闭过程中，允许在限时内对双流已空时的 InvalidStateError 重试打开。
  const openingDeadline = Date.now() + openTimeoutMs;
  for (;;) {
    try {
      await port.open({ baudRate: 115200 });
      break;
    } catch (e) {
      const remaining = openingDeadline - Date.now();
      if (e.name === "InvalidStateError" && !port.readable && !port.writable && remaining > 0) {
        await sleep(Math.min(openRetryMs, remaining));
        continue;
      }
      throw new LocalizedError("token.openFailed", { error: e.message });
    }
  }

  // 关闭 DTR 与 RTS 避免串口流控脚误触开发板复位。
  await port.setSignals({ dataTerminalReady: false, requestToSend: false }).catch(() => {});

  const reader = port.readable.getReader();
  let wifiSsidAnswer = null;
  let wifiPassAnswer = null;
  let wifiConnectAnswer = null;
  let deviceIdAnswer = null;
  let hubAnswer = null;
  let tokenAnswer = null;
  const reading = (async () => {
    const decoder = new TextDecoder();
    let text = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) return;
      text += decoder.decode(value, { stream: true });
      let nl;
      while ((nl = text.indexOf("\n")) >= 0) {
        const line = text.slice(0, nl).replace(/\r$/, "");
        text = text.slice(nl + 1);
        const ssidMatch =
          line.match(/@wifi\.ssid (ok|(?:error|err)(?:\s+\S+)?)/i) ||
          line.match(/cmd wifi\.ssid=.*->\s*(ok|(?:error|err)(?:\s+\S+)?)/i);
        if (ssidMatch) wifiSsidAnswer = normalizeSerialAnswer(ssidMatch[1]).toLowerCase();
        const passMatch =
          line.match(/@wifi\.pass (ok|(?:error|err)(?:\s+\S+)?)/i) ||
          line.match(/cmd wifi\.pass=.*->\s*(ok|(?:error|err)(?:\s+\S+)?)/i);
        if (passMatch) wifiPassAnswer = normalizeSerialAnswer(passMatch[1]).toLowerCase();
        const connMatch =
          line.match(/@wifi\.connect (ok|(?:error|err)(?:\s+\S+)?)/i) ||
          line.match(/cmd wifi\.connect\s*->\s*(ok|(?:error|err)(?:\s+\S+)?)/i);
        if (connMatch) wifiConnectAnswer = normalizeSerialAnswer(connMatch[1]).toLowerCase();
        const devIdMatch = line.match(/@botbod_device_id (ok|(?:error|err)(?:\s+\S+)?)/i);
        if (devIdMatch) deviceIdAnswer = normalizeSerialAnswer(devIdMatch[1]);
        const hubMatch = line.match(/@botbod_hub (ok|(?:error|err)(?:\s+\S+)?)/);
        if (hubMatch) hubAnswer = normalizeSerialAnswer(hubMatch[1]);
        const tokenMatch = line.match(/@botbod_token (ok|(?:error|err)(?:\s+\S+)?)/);
        if (tokenMatch) tokenAnswer = normalizeSerialAnswer(tokenMatch[1]);
      }
    }
  })().catch(() => {});

  const steps = {
    wifiSsid: hasWifiSsid ? "pending" : "skipped",
    wifiPassword: hasWifiSsid && hasWifiPassword ? "pending" : "skipped",
    deviceId: cleanDeviceId ? "pending" : "skipped",
    hubUrl: cleanHubUrl ? "pending" : "skipped",
    token: "pending",
    wifiConnect: autoConnectWifi ? "pending" : "skipped",
  };

  try {
    const deadline = Date.now() + timeoutMs;
    if (bootWaitMs > 0) {
      await sleep(Math.min(bootWaitMs, Math.max(0, deadline - Date.now())));
    }

    if (hasWifiSsid) {
      await sendOptionalWifiCommand({
        port,
        getAnswer: () => wifiSsidAnswer,
        commandLine: `>wifi.ssid=${wifiSsid}`,
        deadline,
        stepTimeoutMs: wifiStepTimeoutMs,
        onWriteTimeout,
      });
      if (wifiSsidAnswer && wifiSsidAnswer !== "ok") {
        steps.wifiSsid = "rejected";
        throw new LocalizedError("wifi.ssidFailed", { answer: wifiSsidAnswer });
      }
      steps.wifiSsid = wifiSsidAnswer === "ok" ? "ok" : "unconfirmed";
      if (hasWifiPassword) {
        await sendOptionalWifiCommand({
          port,
          getAnswer: () => wifiPassAnswer,
          commandLine: `>wifi.pass=${wifiPassword}`,
          deadline,
          stepTimeoutMs: wifiStepTimeoutMs,
          onWriteTimeout,
        });
        if (wifiPassAnswer && wifiPassAnswer !== "ok") {
          steps.wifiPassword = "rejected";
          throw new LocalizedError("wifi.passFailed", { answer: wifiPassAnswer });
        }
        steps.wifiPassword = wifiPassAnswer === "ok" ? "ok" : "unconfirmed";
      }
    }

    if (cleanDeviceId) {
      await sendOptionalWifiCommand({
        port,
        getAnswer: () => deviceIdAnswer,
        commandLine: `>botbod_device_id=${cleanDeviceId}`,
        deadline,
        stepTimeoutMs: wifiStepTimeoutMs,
        onWriteTimeout,
      });
      if (deviceIdAnswer && deviceIdAnswer !== "ok") {
        steps.deviceId = "rejected";
        throw new LocalizedError("token.storeFailed", { answer: deviceIdAnswer });
      }
      steps.deviceId = deviceIdAnswer === "ok" ? "ok" : "unconfirmed";
    }

    if (cleanHubUrl) {
      await sendCommandAndWait({
        port,
        getAnswer: () => hubAnswer,
        commandLine: `>botbod_hub=${cleanHubUrl}`,
        deadline,
        retryMs,
        onWriteTimeout,
      });
      if (hubAnswer === "error invalid") throw new LocalizedError("hub.rejected");
      if (hubAnswer && hubAnswer !== "ok") throw new LocalizedError("hub.storeFailed", { answer: hubAnswer });
      if (!hubAnswer) throw new LocalizedError("hub.noAnswer");
      steps.hubUrl = "ok";
    }

    await sendCommandAndWait({
      port,
      getAnswer: () => tokenAnswer,
      commandLine: `>botbod_token=${token}`,
      deadline,
      retryMs,
      onWriteTimeout,
    });

    if (tokenAnswer === "ok") {
      steps.token = "ok";
    }

    if (tokenAnswer === "ok" && autoConnectWifi) {
      await sendOptionalWifiCommand({
        port,
        getAnswer: () => wifiConnectAnswer,
        commandLine: ">wifi.connect",
        deadline,
        stepTimeoutMs: wifiStepTimeoutMs,
        onWriteTimeout,
      });
      if (wifiConnectAnswer && wifiConnectAnswer !== "ok") {
        steps.wifiConnect = "rejected";
        throw new LocalizedError("wifi.connectFailed", { answer: wifiConnectAnswer });
      }
      steps.wifiConnect = wifiConnectAnswer === "ok" ? "ok" : "unconfirmed";
    }
  } finally {
    await reader.cancel().catch(() => {});
    await reading;
    reader.releaseLock();
    await port.close().catch(() => {});
  }

  if (tokenAnswer === "ok") {
    const unconfirmedSteps = Object.entries(steps)
      .filter(([, state]) => state === "unconfirmed")
      .map(([name]) => name);
    return {
      confirmed: unconfirmedSteps.length === 0,
      unconfirmedSteps,
      steps,
    };
  }
  if (tokenAnswer === "error invalid") throw new LocalizedError("token.rejected");
  if (tokenAnswer) throw new LocalizedError("token.storeFailed", { answer: tokenAnswer });
  throw new LocalizedError("token.noAnswer");
}

// 仅下发自主设备令牌的便捷入口。
export function sendSdkToken(port, token, options = {}) {
  return sendProvisioning(port, { token }, options);
}
