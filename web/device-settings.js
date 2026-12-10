// 设备串口参数读取与白名单调参会话管理模块
// 仅支持 ">status" 查询与五项受控参数（brightness、sleep、volume、speaker、mic_gain）修改，
// 写前严格校验键名白名单与范围类型，写后等待 "cmd <key>=<wire> -> ok" 并再次 ">status" 回读确认。

import { LocalizedError, hasString, t } from "./i18n.js";

export class DeviceSettingsError extends LocalizedError {
  constructor(code, params = {}) {
    super(`error.${code}`, params);
    this.code = code;
  }
}

export const SETTINGS = Object.freeze({
  brightness: Object.freeze({ min: 10, max: 100 }),
  sleep: Object.freeze({ min: 0, max: 3600 }),
  volume: Object.freeze({ min: 0, max: 100 }),
  speaker: Object.freeze({ boolean: true }),
  mic_gain: Object.freeze({ min: 0, max: 36 }),
});

// 使用 Object.hasOwn 防止原型链污染，严格拦截越界值、非整数与非布尔类型。
export function validateSetting(key, value) {
  const rule = Object.hasOwn(SETTINGS, key) ? SETTINGS[key] : null;
  if (!rule) throw new DeviceSettingsError("KEY");
  const ok = rule.boolean
    ? typeof value === "boolean"
    : Number.isInteger(value) && value >= rule.min && value <= rule.max;
  if (!ok) throw new DeviceSettingsError("VALUE");
  return rule.boolean ? Number(value) : value;
}

export function parseStatus(line) {
  const at = line.indexOf("@status ");
  if (at < 0) return null;
  let status;
  try {
    status = JSON.parse(line.slice(at + 8));
  } catch {
    status = null;
  }
  if (typeof status?.board !== "string" || !status.device || typeof status.device !== "object") {
    throw new DeviceSettingsError("STATUS");
  }
  for (const key of Object.keys(SETTINGS)) {
    try {
      validateSetting(key, status.device[key]);
    } catch {
      throw new DeviceSettingsError("STATUS");
    }
  }
  return status;
}

const MAX_DEPTH = 6;
export function flattenStatus(value, path = "", depth = 0) {
  if (value !== null && typeof value === "object" && Object.keys(value).length) {
    if (depth >= MAX_DEPTH) return [{ path, value: "…" }];
    return Object.entries(value).flatMap(([key, child]) =>
      flattenStatus(child, Array.isArray(value) ? `${path}[${key}]` : path ? `${path}.${key}` : key, depth + 1),
    );
  }
  return [{ path, value }];
}

// 将状态对象展平为纯文本表格行，标签通过 i18n 映射。
export function statusRows(status) {
  return flattenStatus(status).map(({ path, value }) => [
    hasString(`status.${path}`) ? t(`status.${path}`) : path,
    typeof value === "string" ? value : JSON.stringify(value),
  ]);
}

// eslint-disable-next-line no-control-regex
const ESCAPES = /\x1b\[[0-?]*[ -/]*[@-~]/g;
const MAX_LINE = 65536;

export class DeviceSettingsSession {
  constructor(port, { timeout = 4000, onDisconnect = () => {}, onCloseStuck = () => {} } = {}) {
    this.port = port;
    this.timeout = timeout;
    this.onDisconnect = onDisconnect;
    this.onCloseStuck = onCloseStuck;
    this.online = false;
    this.waiters = new Set();
    this.queue = Promise.resolve();
    this.buffer = "";
    this.decoder = new TextDecoder();
    this.closing = false;
    this.opening = null;
    this.writing = Promise.resolve();
  }

  async connect({ readyTimeout = 18000 } = {}) {
    try {
      this.opening = this.port.open({ baudRate: 115200 });
      try {
        await this.opening;
      } catch (e) {
        this.opening = null;
        throw new DeviceSettingsError("OPEN", { error: e.message });
      }
      if (this.closing) throw new DeviceSettingsError("CLOSED");
      await this.port.setSignals?.({ dataTerminalReady: false, requestToSend: false }).catch(() => {});
      if (this.closing) throw new DeviceSettingsError("CLOSED");
      this.reader = this.port.readable.getReader();
      this.writer = this.port.writable.getWriter();
      this.online = true;
      this.reading = this.readLoop();
      const deadline = Date.now() + readyTimeout;
      do {
        try {
          return await this.query(Math.min(2500, Math.max(1, deadline - Date.now())));
        } catch (error) {
          if (error.code !== "TIMEOUT" || !this.online) throw error;
        }
      } while (Date.now() < deadline);
      throw new DeviceSettingsError("CONNECT_TIMEOUT");
    } catch (error) {
      await this.close().catch(() => {});
      throw error;
    }
  }

  async readLoop() {
    try {
      while (this.online) {
        const { value, done } = await this.reader.read();
        if (done) break;
        this.feed(value);
      }
      if (this.online) this.fail(new DeviceSettingsError("DISCONNECTED"));
    } catch (error) {
      if (this.online) this.fail(error);
    } finally {
      this.reader.releaseLock();
    }
  }

  feed(bytes) {
    this.buffer += this.decoder.decode(bytes, { stream: true });
    let nl;
    while ((nl = this.buffer.indexOf("\n")) >= 0) {
      const line = this.buffer.slice(0, nl).replace(ESCAPES, "").replace(/\r$/, "");
      this.buffer = this.buffer.slice(nl + 1);
      for (const waiter of [...this.waiters]) {
        try {
          const answer = waiter.match(line);
          if (answer !== null) waiter.resolve(answer);
        } catch (error) {
          waiter.reject(error);
        }
      }
    }
    if (this.buffer.length > MAX_LINE) this.buffer = "";
  }

  fail(error) {
    this.online = false;
    for (const waiter of [...this.waiters]) waiter.reject(error);
    this.onDisconnect(error);
  }

  enqueue(action) {
    const task = this.queue.then(() => {
      if (!this.online) throw new DeviceSettingsError("NOT_CONNECTED");
      return action();
    });
    this.queue = task.catch(() => {});
    return task;
  }

  request(command, match, timeout = this.timeout) {
    let waiter;
    const response = new Promise((resolve, reject) => {
      const finish = (fn, result) => {
        clearTimeout(waiter.timer);
        this.waiters.delete(waiter);
        fn(result);
      };
      waiter = { match, resolve: (v) => finish(resolve, v), reject: (e) => finish(reject, e) };
      waiter.timer = setTimeout(
        () => waiter.reject(new DeviceSettingsError("TIMEOUT")),
        timeout,
      );
      this.waiters.add(waiter);
    });
    const write = this.writer.write(new TextEncoder().encode(`\n>${command}\n`));
    write.catch((e) => waiter.reject(e));
    this.writing = write.catch(() => {});
    return response;
  }

  query(timeout) {
    return this.enqueue(() => this.request("status", parseStatus, timeout));
  }

  set(key, value) {
    const wire = validateSetting(key, value);
    return this.enqueue(async () => {
      const command = `${key}=${wire}`;
      const prefix = `cmd ${command} -> `;
      await this.request(command, (line) => {
        const at = line.indexOf(prefix);
        if (at < 0) return null;
        if (line.slice(at + prefix.length).trim() !== "ok") {
          throw new DeviceSettingsError("REJECTED");
        }
        return true;
      });
      const status = await this.request("status", parseStatus);
      if (status.device[key] !== value) {
        throw new DeviceSettingsError("READBACK");
      }
      return status;
    });
  }

  async close() {
    if (this.closed) return this.closed;
    this.closing = true;
    this.online = false;
    for (const waiter of [...this.waiters]) {
      waiter.reject(new DeviceSettingsError("CLOSED"));
    }
    this.closed = (async () => {
      const opened = await this.opening?.then(() => true, () => false);
      if (!opened) return;
      await this.reader?.cancel().catch(() => {});
      if (this.reading) {
        await this.reading;
      } else {
        this.reader?.releaseLock();
      }
      let timer;
      await Promise.race([this.writing, new Promise((resolve) => { timer = setTimeout(resolve, this.timeout); })]);
      clearTimeout(timer);
      this.writer?.releaseLock();
      try {
        await this.port.close();
        return;
      } catch (e) {
        this.onCloseStuck(new DeviceSettingsError("CLOSE", { error: e.message }));
      }
      await this.writing;
      try {
        await this.port.close();
      } catch (e) {
        throw new DeviceSettingsError("CLOSE", { error: e.message });
      }
    })();
    return this.closed;
  }
}
