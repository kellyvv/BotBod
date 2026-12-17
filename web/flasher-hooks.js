// ESP Web Tools 10.4.0 网页烧录运行期拦截钩子
// 核心职责：
// 1. 为串口选择器注入当前板卡 USB VID/PID 过滤条件；
// 2. 拦截 window.esploader，在擦除与写入前读取 Flash ID 并核对 min_flash_bytes 容量硬门槛；
// 3. 修补 ewt-install-dialog 原型方法以实现写前版本读取、写中防触碰提示及写后版本号接管回读。

import { LocalizedError, render, t } from "./i18n.js";

const usbFilter = (id) => {
  const [vid, pid] = id.split(":").map((h) => parseInt(h, 16));
  return { usbVendorId: vid, usbProductId: pid };
};

const MB = 1024 * 1024;

// 严格提取 ESP 芯片家族主标识，杜绝 "ESP32-S3".startsWith("ESP32") 导致的跨家族错刷漏洞。
function normalizeChipFamily(rawName) {
  if (typeof rawName !== "string") return "";
  const head = rawName.trim().toUpperCase().split(/[\s(]/, 1)[0] || "";
  const compact = head.replace(/[^A-Z0-9]/g, "");
  const espMatch = compact.match(/^(ESP32(?:S[0-9]+|C[0-9]+|H[0-9]+|P[0-9]+)?|ESP8266)/);
  return espMatch ? espMatch[1] : compact;
}

export function installFlasherHooks({ getSelection, onInstalled, onErase, onWrite, dialog = {}, log = () => {} }) {
  patchInstallDialog(dialog, log);

  let lastPort = null;

  const requestPort = navigator.serial.requestPort.bind(navigator.serial);
  navigator.serial.requestPort = async (options = {}) => {
    const { usb } = getSelection();
    const filters = options.filters ?? (usb ? usb.map(usbFilter) : undefined);
    lastPort = await requestPort(filters ? { ...options, filters } : options);
    return lastPort;
  };

  let loader;
  Object.defineProperty(window, "esploader", {
    configurable: true,
    get: () => loader,
    set(value) {
      loader = value;
      // 仅缓存物理芯片探测容量；读取失败时不缓存以允许重试，每次按当前板卡最新门槛实时比对。
      let detectedSize;
      const checkFlash = async () => {
        const selection = getSelection() || {};
        const { minFlashBytes, expectedChipFamily } = selection;
        if (expectedChipFamily) {
          const detectedName = value.chip?.CHIP_NAME;
          const normDetected = normalizeChipFamily(detectedName);
          const normExpected = normalizeChipFamily(expectedChipFamily);
          if (!normDetected || (normExpected && normDetected !== normExpected)) {
            return {
              code: "flash.chipMismatch",
              params: { detected: detectedName || "unknown", expected: expectedChipFamily },
            };
          }
        }
        if (!minFlashBytes) return null;
        if (detectedSize === undefined) {
          const id = await value.readFlashId();
          detectedSize = value.flashSizeBytes(value.DETECTED_FLASH_SIZES[(id >> 16) & 0xff] ?? "");
        }
        let needed = MB;
        while (needed < minFlashBytes) needed *= 2;
        if (!Number.isFinite(detectedSize) || detectedSize <= 0) {
          // 容量未知时拒绝写入，严禁盲刷损坏硬件
          return { code: "flash.unknownSize", params: { needed: needed / MB } };
        }
        if (detectedSize < minFlashBytes) {
          return { code: "flash.tooSmall", params: { needed: needed / MB, size: detectedSize / MB } };
        }
        return null;
      };
      const eraseFlash = value.eraseFlash.bind(value);
      value.eraseFlash = async (...args) => {
        if (await checkFlash()) return;
        onErase?.();
        return eraseFlash(...args);
      };
      const writeFlash = value.writeFlash.bind(value);
      value.writeFlash = async (options) => {
        const problem = await checkFlash();
        if (problem) throw new LocalizedError(problem.code, problem.params);
        onWrite?.();
        await writeFlash(options);
        onInstalled?.(lastPort);
      };
    },
  });
}

function patchInstallDialog({ onConnected, beforeInstall, onState, transferLines, onFinished }, log) {
  const registry = globalThis.customElements;
  if (!registry) return;
  registry.whenDefined("ewt-install-dialog").then(() => {
    const proto = registry.get("ewt-install-dialog").prototype;
    const missing = (name) => {
      const ok = name in proto;
      if (!ok) log(`installer: no ${name} to patch; the page's own checks still run`);
      return !ok;
    };

    if (!missing("_initialize")) {
      const initialize = proto._initialize;
      proto._initialize = async function (justInstalled = false, ...rest) {
        await initialize.call(this, justInstalled, ...rest);
        if (!justInstalled && this._state !== "ERROR") onConnected?.(this);
      };
    }

    if (!missing("_confirmInstall")) {
      const confirmInstall = proto._confirmInstall;
      proto._confirmInstall = async function (...args) {
        await beforeInstall?.();
        return confirmInstall.apply(this, args);
      };
    }

    const desc = Object.getOwnPropertyDescriptor(proto, "_installState");
    if (desc?.set && desc?.get) {
      Object.defineProperty(proto, "_installState", {
        configurable: true,
        get: desc.get,
        set(value) {
          desc.set.call(this, value);
          if (value) onState?.(value);
        },
      });
    } else {
      log("installer: no _installState accessor; install states aren't logged");
    }

    if (!missing("_renderProgress")) {
      const renderProgress = proto._renderProgress;
      proto._renderProgress = function (label, progress) {
        if (this._state !== "INSTALL" || !this._installConfirmed) return renderProgress.call(this, label, progress);
        const extra = document.createElement("span");
        for (const line of transferLines?.() ?? []) {
          const strong = document.createElement("strong");
          strong.textContent = render(line);
          extra.append(document.createElement("br"), document.createElement("br"), strong);
        }
        return renderProgress.call(this, [label, extra], progress);
      };
    }

    if (!missing("_renderInstall")) {
      const renderInstall = proto._renderInstall;
      const closing = new WeakSet();
      proto._renderInstall = function (...args) {
        if (this._installState?.state !== "finished" || this._client === undefined) {
          return renderInstall.apply(this, args);
        }
        if (!closing.has(this)) {
          closing.add(this);
          setTimeout(() => {
            onFinished?.(this);
            this._closeDialog?.();
          }, 0);
        }
        return ["Installing", this._renderProgress(t("install.written")), false];
      };
    }
  });
}
