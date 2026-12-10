// 网页端自主凭据与中枢地址浏览器存储记忆管理（无 DOM 依赖，支持离线单元测试）
// 默认不持久化存储；仅当用户主动勾选“记住”且凭据已成功送达设备后，才写入浏览器本地存储。

export const STORAGE_KEY = "botbod-web-flasher:sdk-token";
export const HUB_URL_KEY = "botbod-web-flasher:hub-url";

export function createTokenMemory(storage, isValid, isValidHubUrl = () => true) {
  const get = (key = STORAGE_KEY) => {
    try {
      return storage?.getItem(key) ?? null;
    } catch {
      return null;
    }
  };
  const set = (key, value) => {
    try {
      storage?.setItem(key, value);
    } catch {
      // 本地存储空间受限或被策略禁用时静默跳过。
    }
  };
  const remove = (key = STORAGE_KEY) => {
    try {
      storage?.removeItem(key);
    } catch {
      // 忽略清理异常。
    }
  };

  let storedToken = get(STORAGE_KEY);
  if (storedToken !== null && !isValid(storedToken)) {
    remove(STORAGE_KEY);
    storedToken = null;
  }

  let storedHub = get(HUB_URL_KEY);
  if (storedHub !== null && !isValidHubUrl(storedHub)) {
    remove(HUB_URL_KEY);
    storedHub = null;
  }

  let token = storedToken;
  let hubUrl = storedHub ?? "";
  let delivered = storedToken !== null;
  let remember = storedToken !== null || storedHub !== null;

  const sync = () => {
    if (!remember) {
      remove(STORAGE_KEY);
      remove(HUB_URL_KEY);
      return;
    }
    if (token && delivered) {
      set(STORAGE_KEY, token);
      if (hubUrl) set(HUB_URL_KEY, hubUrl);
      else remove(HUB_URL_KEY);
    }
  };

  return {
    token: () => token,
    hubUrl: () => hubUrl,
    remember: () => remember,
    saved: () => get(STORAGE_KEY) !== null || get(HUB_URL_KEY) !== null,
    enter(value) {
      if (!isValid(value)) return false;
      if (value !== token) {
        token = value;
        delivered = false;
      }
      return true;
    },
    enterHubUrl(value) {
      const clean = typeof value === "string" ? value.trim() : "";
      if (!clean) {
        hubUrl = "";
        if (remember && delivered) remove(HUB_URL_KEY);
        return true;
      }
      if (!isValidHubUrl(clean)) return false;
      if (clean !== hubUrl) {
        hubUrl = clean;
        if (token) delivered = false;
      }
      return true;
    },
    sent(value) {
      if (value !== token) return;
      delivered = true;
      sync();
    },
    setRemember(on) {
      remember = Boolean(on);
      sync();
    },
    forget() {
      remember = false;
      sync();
    },
    clear() {
      token = null;
      hubUrl = "";
      delivered = false;
      remember = false;
      sync();
    },
  };
}
