// BotBod 统一控制台前端 API 客户端与 WebSocket 实时事件流管理器
// 自动携带同源凭据、X-BotBod-Lang 当前语言头与 X-BotBod-CSRF 防跨站请求伪造令牌，提供结构化错误与指数退避重连。

import { language as getConsoleLanguage } from "./console-i18n.js";
import { LANG_HEADER_NAME, normalizeLang } from "./i18n-core.js";

export { LANG_HEADER_NAME };
export const CSRF_HEADER_NAME = "X-BotBod-CSRF";
const MUTATING_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);
const CSRF_COOKIE_NAMES = ["botbod_csrf", "bb_csrf", "csrf_token"];

export class ConsoleApiError extends Error {
  constructor(status, message, { code = "", detail = null } = {}) {
    super(message || `HTTP ${status}`);
    this.name = "ConsoleApiError";
    this.status = status;
    this.code = code;
    this.detail = detail;
  }
}

// 从 Cookie 字符串解析后端下发的双提交 CSRF 令牌。
export function extractCsrfFromCookie(cookieString = "") {
  if (typeof cookieString !== "string" || !cookieString) return "";
  const pairs = cookieString.split(";");
  for (const name of CSRF_COOKIE_NAMES) {
    const prefix = `${name}=`;
    for (const part of pairs) {
      const trimmed = part.trim();
      if (trimmed.startsWith(prefix)) {
        const raw = trimmed.slice(prefix.length).trim();
        if (!raw) continue;
        try {
          return decodeURIComponent(raw);
        } catch {
          return raw;
        }
      }
    }
  }
  return "";
}

function readHeader(headers, key) {
  if (!headers) return "";
  if (typeof headers.get === "function") {
    return headers.get(key) ?? headers.get(key.toLowerCase()) ?? "";
  }
  const lower = key.toLowerCase();
  for (const [k, v] of Object.entries(headers)) {
    if (k.toLowerCase() === lower) return String(v ?? "");
  }
  return "";
}

function formatBackendError(status, payload) {
  if (payload && typeof payload === "object") {
    if (typeof payload.message === "string" && payload.message.trim()) return payload.message.trim();
    if (typeof payload.detail === "string" && payload.detail.trim()) return payload.detail.trim();
    if (Array.isArray(payload.detail) && payload.detail.length > 0) {
      const first = payload.detail[0];
      if (typeof first?.msg === "string") {
        const loc = Array.isArray(first.loc) ? first.loc.join(".") : "";
        return loc ? `${loc}: ${first.msg}` : first.msg;
      }
    }
    if (typeof payload.error === "string" && payload.error.trim()) return payload.error.trim();
  }
  if (status === 401) return "Unauthorized";
  if (status === 403) return "Forbidden";
  if (status === 404) return "Not Found";
  if (status >= 500) return `Server Error (${status})`;
  return `HTTP ${status}`;
}

export function createConsoleApi({
  baseUrl = "",
  fetchImpl = (...args) => globalThis.fetch(...args),
  getCookie = () => (typeof document !== "undefined" ? document.cookie : ""),
  getLanguage = () => getConsoleLanguage(),
  onUnauthorized = () => {},
  onCsrfUpdate = () => {},
} = {}) {
  const cleanBase = String(baseUrl || "").replace(/\/+$/, "");
  let csrfToken = "";

  const setCsrfToken = (next) => {
    const clean = typeof next === "string" ? next.trim() : "";
    if (clean && clean !== csrfToken) {
      csrfToken = clean;
      onCsrfUpdate(clean);
    }
  };

  const getCsrfToken = () => {
    if (csrfToken) return csrfToken;
    const fromCookie = extractCsrfFromCookie(getCookie());
    if (fromCookie) csrfToken = fromCookie;
    return csrfToken;
  };

  const captureCsrf = (response, payload) => {
    const headerVal = readHeader(response?.headers, CSRF_HEADER_NAME);
    if (headerVal) setCsrfToken(headerVal);
    if (payload && typeof payload === "object") {
      const bodyVal = payload.csrf_token || payload.csrfToken || "";
      if (typeof bodyVal === "string" && bodyVal.trim()) setCsrfToken(bodyVal);
    }
  };

  async function request(path, { method = "GET", body, headers = {}, expectBinary = false, signal } = {}) {
    const upper = method.toUpperCase();
    const safeHeaders = headers && typeof headers === "object" ? headers : {};
    const hasExplicitLang = Object.keys(safeHeaders).some(
      (key) => key.toLowerCase() === LANG_HEADER_NAME.toLowerCase(),
    );
    const activeLang = normalizeLang(
      typeof getLanguage === "function" ? getLanguage() : getConsoleLanguage(),
    );
    const reqHeaders = {
      Accept: expectBinary ? "*/*" : "application/json",
      ...(hasExplicitLang ? {} : { [LANG_HEADER_NAME]: activeLang }),
      ...safeHeaders,
    };
    let reqBody;

    if (body !== undefined) {
      reqHeaders["Content-Type"] = "application/json";
      reqBody = JSON.stringify(body);
    }
    if (MUTATING_METHODS.has(upper)) {
      const token = getCsrfToken();
      if (token) reqHeaders[CSRF_HEADER_NAME] = token;
    }

    const url = `${cleanBase}${path.startsWith("/") ? path : `/${path}`}`;
    let response;
    try {
      response = await fetchImpl(url, {
        method: upper,
        credentials: "same-origin",
        headers: reqHeaders,
        body: reqBody,
        signal,
      });
    } catch (err) {
      throw new ConsoleApiError(0, err?.message || "Network error", { code: "NETWORK_ERROR" });
    }

    const contentType = readHeader(response.headers, "content-type").toLowerCase();
    if (expectBinary && response.ok && (contentType.startsWith("audio/") || contentType.includes("octet-stream"))) {
      captureCsrf(response, null);
      const blob = typeof response.blob === "function" ? await response.blob() : null;
      return { kind: "audio", blob, contentType };
    }

    let payload = null;
    if (response.status !== 204) {
      if (contentType.includes("application/json") || typeof response.text !== "function") {
        try {
          payload = await response.json();
        } catch {
          payload = null;
        }
      } else {
        const text = await response.text().catch(() => "");
        if (text) {
          try {
            payload = JSON.parse(text);
          } catch {
            payload = { message: text };
          }
        }
      }
    }

    captureCsrf(response, payload);

    if (!response.ok) {
      const errCode = (payload && typeof payload === "object" && (payload.code || payload.error_code)) || "";
      const errMsg = formatBackendError(response.status, payload);
      const apiError = new ConsoleApiError(response.status, errMsg, {
        code: String(errCode || ""),
        detail: payload,
      });
      if (
        response.status === 401 &&
        !path.includes("/auth/login") &&
        !path.includes("/bootstrap/init")
      ) {
        onUnauthorized(apiError);
      }
      throw apiError;
    }

    return payload ?? {};
  }

  return {
    getCsrfToken,
    setCsrfToken,
    request,

    // 鉴权与首次初始化（严格对齐后端 /api/console/bootstrap/* 与 /api/console/auth/*）
    getAuthStatus: () => request("/api/console/bootstrap/status"),
    getBootstrapStatus: () => request("/api/console/bootstrap/status"),
    setupHub: ({ hub_name, admin_password, password, network_mode = "lan", public_base_url = "" }) =>
      request("/api/console/bootstrap/init", {
        method: "POST",
        body: {
          hub_name,
          admin_password: admin_password ?? password,
          network_mode,
          public_base_url,
        },
      }),
    login: (password) =>
      request("/api/console/auth/login", {
        method: "POST",
        body: { password },
      }),
    logout: () =>
      request("/api/console/auth/logout", {
        method: "POST",
        body: {},
      }),

    // 总览、网络隧道与语音引擎
    getOverview: () => request("/api/console/overview"),
    getTunnelStatus: () => request("/api/console/network/tunnel/status"),
    startTunnel: (payload = {}) =>
      request("/api/console/network/tunnel/start", {
        method: "POST",
        body: payload,
      }),
    stopTunnel: (payload = {}) =>
      request("/api/console/network/tunnel/stop", {
        method: "POST",
        body: payload,
      }),
    createMcpOnboarding: (payload = {}) =>
      request("/api/console/mcp/onboarding", {
        method: "POST",
        body: payload,
      }),
    updateNetwork: (payload) =>
      request("/api/console/network/tunnel", {
        method: "PUT",
        body: payload,
      }),
    getMedia: () => request("/api/console/media"),
    updateMedia: (payload) =>
      request("/api/console/media", {
        method: "PUT",
        body: payload,
      }),
    testTts: (payload = {}) => {
      const body = { text: payload.text };
      if (payload.target !== undefined) body.target = payload.target;
      if (payload.node_id !== undefined && payload.node_id !== "") body.node_id = payload.node_id;
      if (payload.voice_id !== undefined && payload.voice_id !== "") body.voice_id = payload.voice_id;
      if (payload.volume_pct !== undefined) body.volume_pct = payload.volume_pct;
      return request("/api/console/media/test-tts", {
        method: "POST",
        body,
        expectBinary: true,
      });
    },

    // 我的 Bot 卡片墙、下一代北桥配方与智能嗅探、自定义增删及别名路由
    getNorthbridgeRecipes: () => request("/api/console/northbridge/recipes"),
    discoverLocalBots: () => request("/api/console/northbridge/discover"),
    sniffBotUrl: (payload) =>
      request("/api/console/northbridge/sniff", {
        method: "POST",
        body: payload,
      }),
    listRemoteAssistants: (payload) =>
      request("/api/console/northbridge/remote-assistants", {
        method: "POST",
        body: payload,
      }),
    getBots: () => request("/api/console/bots"),
    createBot: (payload) =>
      request("/api/console/bots", {
        method: "POST",
        body: payload,
      }),
    deleteBot: (botId) =>
      request(`/api/console/bots/${encodeURIComponent(botId)}`, {
        method: "DELETE",
      }),
    updateBot: (botId, payload) =>
      request(`/api/console/bots/${encodeURIComponent(botId)}`, {
        method: "PUT",
        body: payload,
      }),
    testBot: (botId) =>
      request(`/api/console/bots/${encodeURIComponent(botId)}/test`, {
        method: "POST",
        body: {},
      }),
    greetBot: (botId, payload = {}) =>
      request(`/api/console/bots/${encodeURIComponent(botId)}/greet`, {
        method: "POST",
        body: payload,
      }),
    createBotMcpToken: (botId) =>
      request(`/api/console/bots/${encodeURIComponent(botId)}/mcp-token`, {
        method: "POST",
        body: {},
      }),
    updateRouting: (payload) =>
      request("/api/console/routing", {
        method: "PUT",
        body: payload,
      }),

    // 我的硬件设备与凭据铸造
    getDevices: () => request("/api/console/devices"),
    provisionDevice: (payload) =>
      request("/api/console/devices/provision", {
        method: "POST",
        body: payload,
      }),
    updateDevice: (nodeId, payload) =>
      request(`/api/console/devices/${encodeURIComponent(nodeId)}`, {
        method: "PUT",
        body: payload,
      }),
    deleteDevice: (nodeId) =>
      request(`/api/console/devices/${encodeURIComponent(nodeId)}`, {
        method: "DELETE",
      }),
    getWardrobeCatalog: () => request("/api/console/wardrobe/catalog"),
    getDeviceWardrobe: (nodeId) =>
      request(`/api/console/devices/${encodeURIComponent(nodeId)}/wardrobe`),
    updateDeviceWardrobe: (nodeId, payload) =>
      request(`/api/console/devices/${encodeURIComponent(nodeId)}/wardrobe`, {
        method: "PUT",
        body: payload,
      }),
    submitCustomWardrobe: (payload) =>
      request("/api/console/wardrobe/custom", {
        method: "POST",
        body: payload,
      }),
    getWardrobeJobs: () => request("/api/console/wardrobe/jobs"),
    deleteCustomWardrobe: (outfitId) =>
      request(`/api/console/wardrobe/outfits/${encodeURIComponent(outfitId)}`, {
        method: "DELETE",
      }),
    getWardrobeAutoRules: () => request("/api/console/wardrobe/auto-rules"),
    updateWardrobeAutoRules: (payload) =>
      request("/api/console/wardrobe/auto-rules", {
        method: "PUT",
        body: payload,
      }),

    // 安全主权与防篡改审计
    getSecurityPolicy: () => request("/api/console/security/policy"),
    updateSecurityPolicy: (payload) =>
      request("/api/console/security/policy", {
        method: "PUT",
        body: payload,
      }),
    getSecurityAudit: (params = {}) => {
      const qs = new URLSearchParams();
      for (const [k, v] of Object.entries(params)) {
        if (v !== undefined && v !== null && String(v).trim() !== "") {
          qs.set(k, String(v).trim());
        }
      }
      const query = qs.toString();
      return request(`/api/console/security/audit${query ? `?${query}` : ""}`);
    },
    verifySecurityAudit: () =>
      request("/api/console/security/audit/verify", {
        method: "POST",
        body: {},
      }),

    // 实时对话历史与一键 6 项体检
    getStreamHistory: (params = {}) => {
      const qs = new URLSearchParams();
      for (const [k, v] of Object.entries(params)) {
        if (v !== undefined && v !== null && String(v).trim() !== "") {
          qs.set(k, String(v).trim());
        }
      }
      const query = qs.toString();
      return request(`/api/console/stream/history${query ? `?${query}` : ""}`);
    },
    runDiagnostics: () =>
      request("/api/console/diagnostics/run", {
        method: "POST",
        body: {},
      }),

    // 第二/三/四阶段演进接口：伙伴身份、实时播控、持续任务、规则引擎、长期记忆与多方协作
    getEvolutionOverview: () => request("/api/console/evolution/overview"),
    updateCompanionProfile: (payload) =>
      request("/api/console/evolution/profile", {
        method: "PUT",
        body: payload,
      }),
    setPlayoutBuffer: (payload) =>
      request("/api/console/evolution/playout/buffer", {
        method: "POST",
        body: payload,
      }),
    sendProactiveNotice: (payload) =>
      request("/api/console/evolution/proactive/notice", {
        method: "POST",
        body: payload,
      }),
    getEvolutionJobs: (params = {}) => {
      const qs = new URLSearchParams();
      for (const [k, v] of Object.entries(params)) {
        if (v !== undefined && v !== null && String(v).trim() !== "") {
          qs.set(k, String(v).trim());
        }
      }
      const query = qs.toString();
      return request(`/api/console/evolution/jobs${query ? `?${query}` : ""}`);
    },
    startFocusSession: (payload) =>
      request("/api/console/evolution/jobs/focus", {
        method: "POST",
        body: payload,
      }),
    completeFocusSession: (sessionId, { cancelled = false } = {}) =>
      request(
        `/api/console/evolution/jobs/focus/${encodeURIComponent(sessionId)}/complete${
          cancelled ? "?cancelled=true" : ""
        }`,
        {
          method: "POST",
          body: {},
        },
      ),
    createBuildWatch: (payload) =>
      request("/api/console/evolution/jobs/build-watch", {
        method: "POST",
        body: payload,
      }),
    ingestBuildEvent: (payload) =>
      request("/api/console/evolution/jobs/build-event", {
        method: "POST",
        body: payload,
      }),
    ackJob: (jobId, payload = {}) =>
      request(`/api/console/evolution/jobs/${encodeURIComponent(jobId)}/ack`, {
        method: "POST",
        body: payload,
      }),
    cancelJob: (jobId) =>
      request(`/api/console/evolution/jobs/${encodeURIComponent(jobId)}/cancel`, {
        method: "POST",
        body: {},
      }),
    handoffJob: (jobId, payload) =>
      request(`/api/console/evolution/jobs/${encodeURIComponent(jobId)}/handoff`, {
        method: "POST",
        body: payload,
      }),
    queryJobFollowup: (params = {}) => {
      const qs = new URLSearchParams();
      for (const [k, v] of Object.entries(params)) {
        if (v !== undefined && v !== null && String(v).trim() !== "") {
          qs.set(k, String(v).trim());
        }
      }
      const query = qs.toString();
      return request(`/api/console/evolution/jobs/followup${query ? `?${query}` : ""}`);
    },
    getEvolutionRules: () => request("/api/console/evolution/rules"),
    compileRule: (payload) =>
      request("/api/console/evolution/rules/compile", {
        method: "POST",
        body: payload,
      }),
    saveRule: (payload) =>
      request("/api/console/evolution/rules", {
        method: "POST",
        body: payload,
      }),
    toggleRule: (ruleId, action) =>
      request(
        `/api/console/evolution/rules/${encodeURIComponent(ruleId)}/toggle?action=${encodeURIComponent(action)}`,
        {
          method: "POST",
          body: {},
        },
      ),
    deleteRule: (ruleId) =>
      request(`/api/console/evolution/rules/${encodeURIComponent(ruleId)}`, {
        method: "DELETE",
      }),
    classifyControlIntent: (payload) =>
      request("/api/console/evolution/control-intent", {
        method: "POST",
        body: payload,
      }),
    getLongMemories: (params = {}) => {
      const qs = new URLSearchParams();
      for (const [k, v] of Object.entries(params)) {
        if (v !== undefined && v !== null && String(v).trim() !== "") {
          qs.set(k, String(v).trim());
        }
      }
      const query = qs.toString();
      return request(`/api/console/evolution/memories${query ? `?${query}` : ""}`);
    },
    proposeLongMemory: (payload) =>
      request("/api/console/evolution/memories", {
        method: "POST",
        body: payload,
      }),
    confirmLongMemory: (memoryId) =>
      request(`/api/console/evolution/memories/${encodeURIComponent(memoryId)}/confirm`, {
        method: "POST",
        body: {},
      }),
    correctLongMemory: (memoryId, payload) =>
      request(`/api/console/evolution/memories/${encodeURIComponent(memoryId)}`, {
        method: "PUT",
        body: payload,
      }),
    deleteLongMemory: (memoryId) =>
      request(`/api/console/evolution/memories/${encodeURIComponent(memoryId)}`, {
        method: "DELETE",
      }),
    exportLongMemories: () => request("/api/console/evolution/memories/export"),
    getCollaborations: () => request("/api/console/evolution/collaborations"),
    proposeCollaboration: (payload) =>
      request("/api/console/evolution/collaborations", {
        method: "POST",
        body: payload,
      }),
    approveCollaboration: (collabId, payload) =>
      request(`/api/console/evolution/collaborations/${encodeURIComponent(collabId)}/approve`, {
        method: "POST",
        body: payload,
      }),
    followupCollaboration: (collabId, payload) =>
      request(`/api/console/evolution/collaborations/${encodeURIComponent(collabId)}/followup`, {
        method: "POST",
        body: payload,
      }),
    getDeviceGrants: () => request("/api/console/evolution/device-grants"),
    updateDeviceGrant: (nodeId, payload) =>
      request(`/api/console/evolution/device-grants/${encodeURIComponent(nodeId)}`, {
        method: "PUT",
        body: payload,
      }),
  };
}

// 依据当前页面或自定义基址构造 WebSocket 实时事件流地址（可选携带 lang 查询参数）。
export function buildStreamWsUrl({
  baseUrl = "",
  locationObj = globalThis.location,
  lang = "",
} = {}) {
  let wsUrl = "";
  if (baseUrl) {
    const clean = baseUrl.replace(/\/+$/, "");
    if (/^wss?:\/\//i.test(clean)) wsUrl = `${clean}/api/console/stream`;
    else if (/^https?:\/\//i.test(clean)) {
      wsUrl = `${clean.replace(/^http/i, "ws")}/api/console/stream`;
    }
  }
  if (!wsUrl) {
    const proto = locationObj?.protocol === "https:" ? "wss:" : "ws:";
    const host = locationObj?.host || "127.0.0.1:8080";
    wsUrl = `${proto}//${host}/api/console/stream`;
  }
  const cleanLang = typeof lang === "string" ? lang.trim() : "";
  if (cleanLang) {
    return `${wsUrl}?lang=${encodeURIComponent(normalizeLang(cleanLang))}`;
  }
  return wsUrl;
}

// WebSocket 断线指数退避重连客户端（自动限制最大退避窗口，彻底避免重连风暴）。
export function createConsoleStream({
  baseUrl = "",
  locationObj = globalThis.location,
  WebSocketImpl = globalThis.WebSocket,
  getLanguage = null,
  minDelayMs = 1000,
  maxDelayMs = 30000,
  jitterRatio = 0.15,
  onEvent = () => {},
  onStatus = () => {},
} = {}) {
  let ws = null;
  let stopped = true;
  let attempt = 0;
  let timer = null;
  let state = "disconnected";
  let pendingLang = "";

  const resolveStreamLang = () => {
    if (pendingLang) return pendingLang;
    if (typeof getLanguage === "function") {
      const current = getLanguage();
      return typeof current === "string" && current.trim() ? normalizeLang(current) : "";
    }
    return "";
  };

  const sendLangFrame = (socket, langCode) => {
    if (!socket || typeof socket.send !== "function" || !langCode) return false;
    if (typeof socket.readyState === "number" && socket.readyState !== 1) return false;
    try {
      socket.send(JSON.stringify({ type: "set_lang", lang: normalizeLang(langCode) }));
      return true;
    } catch {
      return false;
    }
  };

  const emitStatus = (nextState, extra = {}) => {
    state = nextState;
    onStatus({ state: nextState, attempt, ...extra });
  };

  const computeDelay = (retryAttempt) => {
    const base = Math.min(maxDelayMs, minDelayMs * Math.pow(2, Math.max(0, retryAttempt - 1)));
    const spread = Math.round(base * jitterRatio * Math.random());
    return Math.min(maxDelayMs, base + spread);
  };

  const clearTimer = () => {
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
  };

  const scheduleReconnect = () => {
    if (stopped) return;
    attempt += 1;
    const delayMs = computeDelay(attempt);
    emitStatus("reconnecting", { delayMs });
    clearTimer();
    timer = setTimeout(() => {
      timer = null;
      if (!stopped) openSocket();
    }, delayMs);
  };

  const openSocket = () => {
    if (stopped || typeof WebSocketImpl !== "function") {
      emitStatus("disconnected");
      return;
    }
    emitStatus(attempt === 0 ? "connecting" : "reconnecting");
    const url = buildStreamWsUrl({ baseUrl, locationObj, lang: resolveStreamLang() });
    let socket;
    try {
      socket = new WebSocketImpl(url);
    } catch {
      scheduleReconnect();
      return;
    }
    ws = socket;

    const handleOpen = () => {
      if (ws !== socket) return;
      attempt = 0;
      emitStatus("connected");
      const activeLang = resolveStreamLang();
      if (activeLang) sendLangFrame(socket, activeLang);
    };
    const handleMessage = (ev) => {
      if (ws !== socket) return;
      let parsed = null;
      try {
        parsed = typeof ev?.data === "string" ? JSON.parse(ev.data) : ev?.data;
      } catch {
        parsed = { type: "system", summary: String(ev?.data ?? "") };
      }
      if (parsed) onEvent(parsed);
    };
    const handleClose = () => {
      if (ws !== socket) return;
      ws = null;
      if (!stopped) scheduleReconnect();
    };
    const handleError = () => {
      // 由随后的 close 事件统一触发指数退避重连，防止重复调度。
    };

    if (typeof socket.addEventListener === "function") {
      socket.addEventListener("open", handleOpen);
      socket.addEventListener("message", handleMessage);
      socket.addEventListener("close", handleClose);
      socket.addEventListener("error", handleError);
    } else {
      socket.onopen = handleOpen;
      socket.onmessage = handleMessage;
      socket.onclose = handleClose;
      socket.onerror = handleError;
    }
  };

  return {
    connect() {
      if (!stopped && ws) return;
      stopped = false;
      attempt = 0;
      clearTimer();
      openSocket();
    },
    setLang(nextLang) {
      const normalized = normalizeLang(nextLang);
      pendingLang = normalized;
      return sendLangFrame(ws, normalized);
    },
    disconnect() {
      stopped = true;
      attempt = 0;
      clearTimer();
      const prev = ws;
      ws = null;
      try {
        prev?.close?.();
      } catch {
        // 忽略关闭期间异常。
      }
      emitStatus("disconnected");
    },
    getState: () => state,
    getAttempt: () => attempt,
  };
}
