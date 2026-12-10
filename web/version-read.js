// 固件版本号 Web Serial 115200 波特率读取模块
// 周期性写出 ">version" 查询指令并监听 "@version X" 与启动日志横幅，先到先得。

import { parseVersionLine } from "./flasher-core.js";
import { LocalizedError } from "./i18n.js";

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

export async function readGadgetVersion(
  port,
  {
    open = true,
    timeoutMs = 20000,
    askEveryMs = 2000,
    firstAskMs = 300,
    openTimeoutMs = 3000,
    openRetryMs = 100,
    signal,
    onLine,
    onWriteTimeout,
  } = {},
) {
  if (open) {
    const openingDeadline = Date.now() + openTimeoutMs;
    for (;;) {
      try {
        await port.open({ baudRate: 115200 });
        break;
      } catch (e) {
        const remaining = openingDeadline - Date.now();
        if (e.name === "InvalidStateError" && !port.readable && !port.writable && remaining > 0 && !signal?.aborted) {
          await sleep(Math.min(openRetryMs, remaining));
          continue;
        }
        throw new Error(`Couldn't open the port (${e.message}).`);
      }
    }
    await port.setSignals({ dataTerminalReady: false, requestToSend: false }).catch(() => {});
  }

  let found = null;
  let reader;
  try {
    reader = port.readable.getReader();
  } catch (e) {
    if (open) await port.close().catch(() => {});
    throw new Error(`Couldn't read the port (${e.message}).`);
  }
  const onAbort = () => reader.cancel().catch(() => {});
  signal?.addEventListener("abort", onAbort);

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
        onLine?.(line);
        found ??= parseVersionLine(line);
      }
      if (text.length > 4096) text = text.slice(-4096);
    }
  })().catch(() => {});

  try {
    const deadline = Date.now() + timeoutMs;
    let ask = Date.now() + firstAskMs;
    while (!found && !signal?.aborted && Date.now() < deadline) {
      if (Date.now() >= ask) {
        const writer = port.writable.getWriter();
        let timer;
        let stop;
        let write;
        try {
          write = writer.write(new TextEncoder().encode("\n>version\n"));
          const finished = await Promise.race([
            write.then(() => true),
            new Promise((resolve) => {
              timer = setTimeout(() => resolve(false), Math.max(0, deadline - Date.now()));
              stop = () => resolve(false);
              signal?.addEventListener("abort", stop);
            }),
          ]);
          if (!finished && !signal?.aborted) {
            const error = new LocalizedError("version.writeTimeout");
            onWriteTimeout?.(error);
            throw error;
          }
        } finally {
          clearTimeout(timer);
          signal?.removeEventListener("abort", stop);
          await write?.catch(() => {});
          writer.releaseLock();
        }
        ask = Date.now() + askEveryMs;
      }
      await sleep(50);
    }
  } catch (e) {
    if (e instanceof LocalizedError) throw e;
  } finally {
    signal?.removeEventListener("abort", onAbort);
    await reader.cancel().catch(() => {});
    await reading;
    reader.releaseLock();
    if (open) await port.close().catch(() => {});
  }
  return found;
}
