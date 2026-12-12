// BotBod 五页统一网页控制台主应用（纯安全 DOM 构建，零危险注入调用）

import {
  probeSerialStatus,
  sendProvisioning,
  validateDeviceId,
  validateHubUrl,
  validateWifiPassword,
  validateWifiSsid,
} from "./botbod-provisioning.js";
import { createConsoleApi, createConsoleStream } from "./console-api.js";
import {
  initLanguage,
  language,
  setLanguage,
  tr,
  translateConsole,
} from "./console-i18n.js";
import { DeviceSettingsSession } from "./device-settings.js";
import { setLanguage as setFlasherLanguage } from "./i18n.js";

const ESSENTIAL_SCHEMA_KEYS = new Set([
  "api_base",
  "api_base_url",
  "app_id",
  "app_secret",
  "auth_header_name",
  "auth_mode",
  "auth_token",
  "bot_id",
  "bot_token",
  "channel_id",
  "chat_id",
  "coze_bot_id",
  "access_token",
  "hmac_secret",
  "provider",
  "response_mode",
  "signing_secret",
  "slack_app_token",
  "slack_bot_token",
  "slack_channel_id",
  "socket_path",
  "telegram_bot_token",
  "telegram_chat_id",
  "transport",
  "transport_backend",
  "transport_mode",
  "webhook_auth_mode",
  "webhook_bearer_token",
  "webhook_secret",
  "webhook_url",
]);

const KNOWN_STORAGE = (() => {
  try {
    return window.localStorage;
  } catch {
    return null;
  }
})();

// 安全创建 DOM 节点，全程仅使用 createElement / textContent / createTextNode。
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "className") node.className = String(value);
    else if (key === "text") node.textContent = String(value);
    else if (key === "value") node.value = String(value);
    else if (key === "checked") node.checked = Boolean(value);
    else if (key === "disabled") node.disabled = Boolean(value);
    else if (key === "hidden") node.hidden = Boolean(value);
    else if (key === "open") node.open = Boolean(value);
    else if (key === "dataset" && typeof value === "object") {
      for (const [dk, dv] of Object.entries(value)) node.dataset[dk] = String(dv);
    } else if (key.startsWith("on") && typeof value === "function") {
      node.addEventListener(key.slice(2).toLowerCase(), value);
    } else if (value === true) {
      node.setAttribute(key, "");
    } else {
      node.setAttribute(key, String(value));
    }
  }
  for (const child of children.flat()) {
    if (child === undefined || child === null || child === false) continue;
    if (typeof child === "string" || typeof child === "number") {
      node.appendChild(document.createTextNode(String(child)));
    } else {
      node.appendChild(child);
    }
  }
  return node;
}

const byId = (id) => document.getElementById(id);

function showToast(text, kind = "ok", durationMs = 3400) {
  const root = byId("toast-root");
  if (!root) return;
  const item = el("div", { className: `toast ${kind}`, text });
  root.appendChild(item);
  setTimeout(() => item.remove(), durationMs);
}

async function copyText(text, triggerBtn = null) {
  const str = String(text ?? "");
  if (!str) return;
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(str);
    } else {
      const area = el("textarea", { value: str });
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.select();
      document.execCommand("copy");
      area.remove();
    }
    showToast(tr("common.copied"), "ok", 1800);
    if (triggerBtn) {
      const prev = triggerBtn.textContent;
      triggerBtn.textContent = tr("common.copied");
      setTimeout(() => {
        triggerBtn.textContent = prev;
      }, 1400);
    }
  } catch {
    showToast(tr("common.copyFailed"), "warn");
  }
}

function formatTime(raw) {
  if (!raw) return "--:--:--";
  const date = new Date(raw);
  if (Number.isNaN(date.getTime())) return String(raw);
  return date.toLocaleTimeString([], { hour12: false });
}

function formatShortHash(raw) {
  const str = String(raw || "");
  if (str.length <= 16) return str || "--";
  return `${str.slice(0, 10)}…${str.slice(-6)}`;
}

// 解析 USB VID:PID 十六进制过滤数组，供 Web Serial 选择窗口使用。
function parseUsbFilters(board) {
  if (!Array.isArray(board?.usb) || board.usb.length === 0) return [];
  const filters = [];
  for (const pair of board.usb) {
    const [vidHex, pidHex] = String(pair).split(":");
    const usbVendorId = Number.parseInt(vidHex, 16);
    const usbProductId = Number.parseInt(pidHex, 16);
    if (Number.isInteger(usbVendorId) && Number.isInteger(usbProductId)) {
      filters.push({ usbVendorId, usbProductId });
    }
  }
  return filters;
}

// 在本地 Canvas 上绘制确定性矩阵二维码风格视觉图（不依赖外部 CDN 脚本）。
function renderPayloadMatrixCanvas(payload) {
  const canvas = el("canvas", { width: "168", height: "168" });
  const ctx = canvas.getContext?.("2d");
  if (!ctx) return canvas;
  const cells = 21;
  const scale = 8;
  ctx.fillStyle = "#ffffff";
  ctx.fillRect(0, 0, cells * scale, cells * scale);

  const drawFinder = (ox, oy) => {
    ctx.fillStyle = "#0f172a";
    ctx.fillRect(ox * scale, oy * scale, 7 * scale, 7 * scale);
    ctx.fillStyle = "#ffffff";
    ctx.fillRect((ox + 1) * scale, (oy + 1) * scale, 5 * scale, 5 * scale);
    ctx.fillStyle = "#0f172a";
    ctx.fillRect((ox + 2) * scale, (oy + 2) * scale, 3 * scale, 3 * scale);
  };
  drawFinder(0, 0);
  drawFinder(cells - 7, 0);
  drawFinder(0, cells - 7);

  let hash = 2166136261;
  const text = String(payload || "botbod");
  for (let i = 0; i < text.length; i++) {
    hash ^= text.charCodeAt(i);
    hash = Math.imul(hash, 16777619) >>> 0;
  }
  ctx.fillStyle = "#0f172a";
  for (let y = 0; y < cells; y++) {
    for (let x = 0; x < cells; x++) {
      const inFinder =
        (x < 8 && y < 8) || (x >= cells - 8 && y < 8) || (x < 8 && y >= cells - 8);
      if (inFinder) continue;
      hash = (Math.imul(hash ^ (x * 31 + y * 17), 1664525) + 1013904223) >>> 0;
      if ((hash >>> 29) & 1) {
        ctx.fillRect(x * scale, y * scale, scale, scale);
      }
    }
  }
  return canvas;
}

// ---------- 全局应用状态 ----------
const state = {
  auth: { initialized: false, authenticated: false, hubName: "BotBod Hub" },
  overview: {
    health: "ok",
    networkMode: "lan",
    publicBaseUrl: "",
    mcpBaseUrl: "",
    mediaMode: "stub",
    mediaVoice: "",
    dndEnabled: false,
    onlineDevices: 0,
    totalDevices: 0,
  },
  activePage: "bots",
  wizardStep: 1,
  wizardNetMode: "lan",
  wizardPublicUrl: "",
  wizardTtsUrl: "",
  tunnel: null,
  onboarding: {
    target: "grok",
    tokenMode: "static",
    bundle: null,
  },
  media: null,
  voiceTest: {
    target: "browser",
    nodeId: "",
    volumePct: 75,
    audioUrl: "",
    text: "",
    lastStatus: null,
  },
  bots: [],
  botTemplates: [],
  botTests: {},
  routing: { default_bot_id: "", aliases: {} },
  devices: [],
  boards: [],
  policy: {
    dnd_enabled: false,
    dnd_start: "23:00",
    dnd_end: "07:00",
    approval_timeout_s: 60,
    max_volume_pct: 85,
    camera_authorized_nodes: [],
    pending_approvals: [],
  },
  auditEntries: [],
  auditVerify: null,
  auditFilterDecision: "",
  auditFilterQuery: "",
  streamEvents: [],
  streamStatus: { state: "disconnected", attempt: 0 },
  streamDeviceFilter: "",
  diagnostics: [],
  diagnosticsRan: false,
  activeTuneSession: null,
};

const api = createConsoleApi({
  getLanguage: () => language(),
  onUnauthorized: () => {
    if (state.auth.authenticated) {
      state.auth.authenticated = false;
      streamClient.disconnect();
      closeModal();
      showToast(tr("common.sessionExpired"), "warn");
      renderAll();
    }
  },
});

const streamClient = createConsoleStream({
  getLanguage: () => language(),
  onEvent: (event) => {
    pushStreamEvent(event);
    if (state.activePage === "stream") renderStreamFeedOnly();
  },
  onStatus: (status) => {
    state.streamStatus = status;
    if (state.activePage === "stream") updateWsStatusBadge();
  },
});

function normalizeBotsResponse(res) {
  const list = Array.isArray(res) ? res : Array.isArray(res?.bots) ? res.bots : Array.isArray(res?.items) ? res.items : [];
  const defaultBotId =
    res?.default_bot_id ||
    res?.routing?.default_bot_id ||
    list.find((b) => b.is_default)?.bot_id ||
    list.find((b) => b.is_default)?.id ||
    "";

  // 兼容后端 voice_aliases（{ bot_id: ["别名1", "别名2"] }）与旧式 { alias: bot_id } 映射
  const aliasToBot = {};
  const rawVoiceAliases = res?.voice_aliases || res?.routing?.voice_aliases;
  if (rawVoiceAliases && typeof rawVoiceAliases === "object") {
    for (const [botId, aliasList] of Object.entries(rawVoiceAliases)) {
      if (Array.isArray(aliasList)) {
        for (const alias of aliasList) {
          const clean = String(alias || "").trim();
          if (clean) aliasToBot[clean] = botId;
        }
      }
    }
  } else if (res?.aliases && typeof res.aliases === "object") {
    Object.assign(aliasToBot, res.aliases);
  }

  state.bots = list.map((b) => {
    const id = b.bot_id || b.id;
    const rawCfg = b.configured_values || b.config || {};
    const secretsList = Array.isArray(b.secret_fields_configured)
      ? b.secret_fields_configured
      : Array.isArray(b.configured_secrets)
        ? b.configured_secrets
        : [];
    return {
      ...b,
      id,
      display_name: b.display_name || b.name || id,
      enabled: b.enabled !== false,
      config: rawCfg && typeof rawCfg === "object" ? rawCfg : {},
      config_schema: b.config_schema && typeof b.config_schema === "object" ? b.config_schema : { properties: {} },
      configured_secrets: secretsList,
      secret_status: b.secret_status && typeof b.secret_status === "object" ? b.secret_status : {},
      callback_url: b.auto_endpoints?.webhook_url || b.callback_url || "",
      mcp_url: b.auto_endpoints?.mcp_url || b.mcp_url || "",
      oauth_token_available: b.auto_endpoints?.oauth_token_available !== false,
      is_custom: Boolean(b.is_custom),
      template_id: b.template_id || "",
    };
  });
  state.botTemplates = Array.isArray(res?.templates) ? res.templates : [];
  state.routing = {
    default_bot_id: defaultBotId,
    aliases: aliasToBot,
  };
}

function normalizeDevicesResponse(res) {
  const list = Array.isArray(res) ? res : Array.isArray(res?.devices) ? res.devices : Array.isArray(res?.items) ? res.items : [];
  state.devices = list.map((d) => ({
    ...d,
    node_id: d.node_id || d.id,
    display_name: d.display_name || d.name || d.node_id || d.id,
    online: Boolean(d.online),
    pending_activation: Boolean(d.pending_activation),
    channel: d.transport || d.channel || d.protocol || "bbp_lite",
    firmware_version: d.firmware_version || d.version || tr("common.unknown"),
    default_bot_id: d.active_bot_id || d.default_bot_id || "",
    camera_authorized: Boolean(d.camera_authorized),
    dnd_active: Boolean(d.dnd_enabled ?? d.dnd_active),
  }));
  state.overview.totalDevices = state.devices.length;
  state.overview.onlineDevices = state.devices.filter((d) => d.online).length;
}

function normalizePolicyResponse(res) {
  const p = res?.policy && typeof res.policy === "object" ? res.policy : res || {};
  const qh = p.quiet_hours && typeof p.quiet_hours === "object" ? p.quiet_hours : {};
  state.policy = {
    dnd_enabled: Boolean(p.dnd_enabled),
    quiet_hours_enabled: Boolean(qh.enabled ?? p.dnd_enabled),
    dnd_start: qh.start || p.dnd_start || "23:00",
    dnd_end: qh.end || p.dnd_end || "07:30",
    approval_timeout_s: Number(p.approval_timeout_s ?? 60),
    max_volume_pct: Number(p.max_volume_pct ?? 85),
    require_physical_for_high_risk: p.require_physical_for_high_risk !== false,
    camera_authorized_nodes: Array.isArray(p.camera_authorized_nodes) ? [...p.camera_authorized_nodes] : [],
    pending_approvals: Array.isArray(p.pending_approvals)
      ? p.pending_approvals
      : Array.isArray(res?.pending_approvals)
        ? res.pending_approvals
        : [],
  };
  state.overview.dndEnabled = state.policy.dnd_enabled;
}

function normalizeAuditResponse(res) {
  const rows = Array.isArray(res) ? res : Array.isArray(res?.entries) ? res.entries : Array.isArray(res?.items) ? res.items : [];
  state.auditEntries = rows;
}

function inferStreamRole(raw) {
  if (["user", "route", "bot", "tool", "system"].includes(raw.role)) return raw.role;
  const rawType = String(raw.raw_event_type || raw.type || "").toLowerCase();
  if (rawType === "turn_dispatched") return "user";
  if (rawType === "bot_switched" || rawType === "bot") return "route";
  if (rawType === "reply_chunk" || rawType === "reply_final" || rawType === "turn") return "bot";
  if (rawType === "device_invoke" || rawType.startsWith("approval")) return "tool";
  return "system";
}

function pushStreamEvent(raw) {
  if (!raw || typeof raw !== "object") return;
  const tsVal = raw.ts || raw.timestamp || (raw.timestamp_ms ? new Date(raw.timestamp_ms).toISOString() : new Date().toISOString());
  const titleSep = language() === "en" ? ": " : "：";
  const titlePart = raw.title ? `${raw.title}${titleSep}` : "";
  const bodyPart = raw.text || raw.content || raw.summary || raw.message || "";
  const item = {
    id: raw.id || `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
    ts: tsVal,
    role: inferStreamRole(raw),
    node_id: raw.node_id || raw.device_id || "",
    device_name: raw.device_name || raw.node_id || "",
    bot_id: raw.bot_id || raw.target_bot || "",
    tool_name: raw.tool_name || raw.command || raw.raw_event_type || "",
    text: titlePart && bodyPart && !bodyPart.startsWith(raw.title) ? `${titlePart}${bodyPart}` : (bodyPart || raw.title || ""),
  };
  state.streamEvents.push(item);
  if (state.streamEvents.length > 200) {
    state.streamEvents = state.streamEvents.slice(-200);
  }
}

async function loadBoardsCatalog() {
  if (state.boards.length > 0) return state.boards;
  try {
    const resp = await fetch("./boards.json");
    if (resp.ok) {
      const data = await resp.json();
      if (Array.isArray(data)) state.boards = data;
    }
  } catch {
    // 忽略离线读取失败，维持空列表兜底。
  }
  return state.boards;
}

async function refreshAllData({ silent = false } = {}) {
  const results = await Promise.allSettled([
    api.getOverview(),
    api.getBots(),
    api.getDevices(),
    api.getSecurityPolicy(),
    api.getSecurityAudit({ limit: 80 }),
    api.getStreamHistory({ limit: 80 }),
    loadBoardsCatalog(),
    api.getTunnelStatus(),
    api.getMedia(),
  ]);

  const [ovRes, botsRes, devRes, polRes, audRes, histRes, _boardsRes, tunnelRes, mediaRes] = results;
  if (ovRes.status === "fulfilled" && ovRes.value) {
    const ov = ovRes.value;
    const net = ov.network && typeof ov.network === "object" ? ov.network : {};
    state.overview.health = ov.health || (ov.ok === false ? "error" : "ok");
    state.overview.networkMode = net.mode || ov.network_mode || ov.tunnel_mode || state.overview.networkMode;
    state.overview.publicBaseUrl = net.public_base_url ?? ov.public_base_url ?? ov.callback_base_url ?? state.overview.publicBaseUrl;
    state.overview.mcpBaseUrl = ov.mcp_url || state.overview.mcpBaseUrl;
    if (ov.media && typeof ov.media === "object") {
      if (ov.media.mode) state.overview.mediaMode = ov.media.mode;
      if (ov.media.voice) state.overview.mediaVoice = ov.media.voice;
      if (!state.media) state.media = ov.media;
    }
    if (typeof ov.dnd_enabled === "boolean") state.overview.dndEnabled = ov.dnd_enabled;
    if (ov.hub_name) state.auth.hubName = ov.hub_name;
    state.wizardNetMode = state.overview.networkMode || "lan";
    state.wizardPublicUrl = state.overview.publicBaseUrl || "";
  }
  if (tunnelRes.status === "fulfilled" && tunnelRes.value) {
    state.tunnel = tunnelRes.value;
    if (tunnelRes.value.public_base_url !== undefined) {
      state.overview.publicBaseUrl = tunnelRes.value.public_base_url || "";
    }
    if (tunnelRes.value.mcp_url) {
      state.overview.mcpBaseUrl = tunnelRes.value.mcp_url;
    }
  }
  if (mediaRes.status === "fulfilled" && mediaRes.value) {
    state.media = mediaRes.value;
    if (mediaRes.value.mode) state.overview.mediaMode = mediaRes.value.mode;
    if (mediaRes.value.tts_voice || mediaRes.value.voice) {
      state.overview.mediaVoice = mediaRes.value.tts_voice || mediaRes.value.voice;
    }
  }
  if (botsRes.status === "fulfilled") normalizeBotsResponse(botsRes.value);
  if (devRes.status === "fulfilled") normalizeDevicesResponse(devRes.value);
  if (polRes.status === "fulfilled") normalizePolicyResponse(polRes.value);
  if (audRes.status === "fulfilled") normalizeAuditResponse(audRes.value);
  if (histRes.status === "fulfilled") {
    const rows = Array.isArray(histRes.value)
      ? histRes.value
      : Array.isArray(histRes.value?.events)
        ? histRes.value.events
        : Array.isArray(histRes.value?.items)
          ? histRes.value.items
          : [];
    state.streamEvents = [];
    for (const item of rows) pushStreamEvent(item);
  }

  if (!silent) renderAll();
}

// ---------- 顶部状态栏渲染 ----------
function renderTopbar() {
  const statusGroup = byId("top-status-group");
  const hubNameEl = byId("top-hub-name");
  if (hubNameEl) {
    hubNameEl.textContent = state.auth.hubName || tr("app.subtitle");
  }
  if (!statusGroup) return;
  statusGroup.hidden = !state.auth.authenticated;
  if (!state.auth.authenticated) return;

  const healthBtn = byId("pill-health");
  const healthText = byId("pill-health-text");
  const healthKey =
    state.overview.health === "error"
      ? "top.health.error"
      : state.overview.health === "warn" || state.overview.health === "degraded"
        ? "top.health.warn"
        : "top.health.ok";
  healthBtn.className = `pill ${state.overview.health === "error" ? "danger" : state.overview.health === "warn" ? "warn" : "ok"}`;
  healthText.textContent = tr(healthKey);

  const cbBtn = byId("pill-callback");
  const cbText = byId("pill-callback-text");
  if (state.overview.publicBaseUrl) {
    cbBtn.className = "pill ok";
    cbText.textContent = `${tr("top.callback.public")}: ${state.overview.publicBaseUrl}`;
  } else if (state.overview.networkMode === "lan") {
    cbBtn.className = "pill";
    cbText.textContent = tr("top.callback.lan");
  } else {
    cbBtn.className = "pill warn";
    cbText.textContent = tr("top.callback.none");
  }

  byId("pill-devices-text").textContent = tr("top.devicesOnline", {
    online: state.overview.onlineDevices,
    total: state.overview.totalDevices,
  });

  const dndBtn = byId("pill-dnd");
  const dndText = byId("pill-dnd-text");
  dndBtn.className = `pill ${state.overview.dndEnabled ? "warn" : ""}`;
  dndBtn.setAttribute("aria-pressed", String(state.overview.dndEnabled));
  dndText.textContent = tr(state.overview.dndEnabled ? "top.dnd.on" : "top.dnd.off");

  // 侧边栏计数角标
  const botBadge = byId("nav-badge-bots");
  if (botBadge) botBadge.textContent = String(state.bots.length);
  const devBadge = byId("nav-badge-devices");
  if (devBadge) devBadge.textContent = String(state.devices.length);
  const pendingBadge = byId("nav-badge-pending");
  if (pendingBadge) {
    const cnt = state.policy.pending_approvals.length;
    pendingBadge.hidden = cnt === 0;
    pendingBadge.textContent = String(cnt);
  }
}

// ---------- 锁屏页 ----------
function renderAuthScreen() {
  const screen = byId("auth-screen");
  const passInput = el("input", {
    id: "login-password",
    type: "password",
    className: "input",
    autocomplete: "current-password",
    placeholder: tr("auth.passwordPlaceholder"),
  });
  const statusEl = el("p", { className: "status-line", hidden: true });
  const submitBtn = el("button", { type: "submit", className: "btn", text: tr("auth.loginBtn") });

  const form = el(
    "form",
    {
      onSubmit: async (ev) => {
        ev.preventDefault();
        const password = passInput.value;
        if (!password) {
          statusEl.hidden = false;
          statusEl.className = "status-line error";
          statusEl.textContent = tr("auth.passwordRequired");
          passInput.focus();
          return;
        }
        submitBtn.disabled = true;
        submitBtn.textContent = tr("auth.loggingIn");
        statusEl.hidden = true;
        try {
          await api.login(password);
          passInput.value = "";
          state.auth.authenticated = true;
          state.activePage = "bots";
          await refreshAllData({ silent: true });
          streamClient.connect();
          renderAll();
        } catch (err) {
          statusEl.hidden = false;
          statusEl.className = "status-line error";
          statusEl.textContent = tr("auth.loginFailed", { error: err.message });
        } finally {
          submitBtn.disabled = false;
          submitBtn.textContent = tr("auth.loginBtn");
        }
      },
    },
    el(
      "div",
      { className: "field" },
      el("label", { className: "field-label", for: "login-password", text: tr("auth.passwordLabel") }),
      passInput,
    ),
    el("div", { className: "btn-row" }, submitBtn),
    statusEl,
  );

  const card = el(
    "section",
    { className: "glass-card auth-card" },
    el("div", { className: "auth-badge", text: tr("auth.badge") }),
    el("h1", { className: "section-title", text: tr("auth.lockTitle") }),
    el("p", { className: "section-sub", text: tr("auth.lockSubtitle") }),
    el("div", { style: "height: 1rem" }),
    form,
  );
  screen.replaceChildren(card);
}

// ---------- 页面 1：首次开机 3 步引导向导 ----------
function renderWizardPage(standalone = false) {
  const container = el("div", { className: "main-pane" });

  const headRow = el(
    "div",
    { className: "section-head" },
    el(
      "div",
      {},
      el("h1", { className: "section-title", text: tr("wizard.title") }),
      el("p", { className: "section-sub", text: tr("wizard.subtitle") }),
    ),
    state.auth.authenticated
      ? el("button", {
          type: "button",
          className: "btn secondary sm",
          text: tr("wizard.skipToConsole"),
          onClick: () => navigateTo("bots"),
        })
      : null,
  );

  const stepBar = el(
    "div",
    { className: "wizard-steps" },
    ...[1, 2, 3].map((step) =>
      el("button", {
        type: "button",
        className: `wizard-step-pill ${state.wizardStep === step ? "active" : step < state.wizardStep ? "done" : ""}`,
        text: tr(`wizard.step${step}`),
        disabled: !state.auth.initialized && step > 1,
        onClick: () => {
          if (!state.auth.initialized && step > 1) return;
          state.wizardStep = step;
          renderAll();
        },
      }),
    ),
  );

  const bodyCard = el("section", { className: "glass-card" });

  if (state.wizardStep === 1) {
    const nameInput = el("input", {
      id: "wiz-hub-name",
      type: "text",
      className: "input",
      value: state.auth.hubName || "BotBod Hub",
      placeholder: tr("wizard.hubNamePlaceholder"),
    });
    const passInput = el("input", {
      id: "wiz-pass",
      type: "password",
      className: "input",
      autocomplete: "new-password",
      placeholder: tr("wizard.adminPassPlaceholder"),
    });
    const confirmInput = el("input", {
      id: "wiz-pass-confirm",
      type: "password",
      className: "input",
      autocomplete: "new-password",
      placeholder: tr("wizard.adminPassConfirmPlaceholder"),
    });
    const statusEl = el("p", { className: "status-line", hidden: true });
    const submitBtn = el("button", {
      type: "submit",
      className: "btn",
      text: state.auth.initialized ? tr("wizard.next") : tr("wizard.setupBtn"),
    });

    const form = el(
      "form",
      {
        onSubmit: async (ev) => {
          ev.preventDefault();
          if (state.auth.initialized && !passInput.value) {
            state.wizardStep = 2;
            renderAll();
            return;
          }
          const hubName = nameInput.value.trim();
          const pass = passInput.value;
          const confirmPass = confirmInput.value;
          statusEl.hidden = true;
          if (!hubName) {
            statusEl.hidden = false;
            statusEl.className = "status-line error";
            statusEl.textContent = tr("wizard.hubNameRequired");
            return;
          }
          if (pass.length < 8) {
            statusEl.hidden = false;
            statusEl.className = "status-line error";
            statusEl.textContent = tr("wizard.passTooShort");
            return;
          }
          if (pass !== confirmPass) {
            statusEl.hidden = false;
            statusEl.className = "status-line error";
            statusEl.textContent = tr("wizard.passMismatch");
            return;
          }
          submitBtn.disabled = true;
          try {
            await api.setupHub({
              hub_name: hubName,
              admin_password: pass,
              network_mode: state.wizardNetMode || "lan",
              public_base_url: state.wizardPublicUrl || "",
            });
            passInput.value = "";
            confirmInput.value = "";
            state.auth.initialized = true;
            state.auth.authenticated = true;
            state.auth.hubName = hubName;
            state.activePage = "wizard";
            state.wizardStep = 2;
            showToast(tr("wizard.setupDone"), "ok");
            await refreshAllData({ silent: true });
            streamClient.connect();
            renderAll();
          } catch (err) {
            statusEl.hidden = false;
            statusEl.className = "status-line error";
            statusEl.textContent = tr("common.requestFailed", { error: err.message });
          } finally {
            submitBtn.disabled = false;
          }
        },
      },
      state.auth.initialized
        ? el("p", { className: "muted", text: tr("wizard.alreadyInit") })
        : null,
      el(
        "div",
        { className: "field" },
        el("label", { className: "field-label", for: "wiz-hub-name", text: tr("wizard.hubNameLabel") }),
        nameInput,
        el("p", { className: "field-hint", text: tr("wizard.hubNameHint") }),
      ),
      !state.auth.initialized
        ? [
            el(
              "div",
              { className: "field" },
              el("label", { className: "field-label", for: "wiz-pass", text: tr("wizard.adminPassLabel") }),
              passInput,
            ),
            el(
              "div",
              { className: "field" },
              el("label", { className: "field-label", for: "wiz-pass-confirm", text: tr("wizard.adminPassConfirmLabel") }),
              confirmInput,
            ),
          ]
        : null,
      el("div", { className: "btn-row" }, submitBtn),
      statusEl,
    );
    bodyCard.appendChild(form);
  } else if (state.wizardStep === 2) {
    const modes = [
      { id: "lan", title: tr("wizard.net.lan.title"), desc: tr("wizard.net.lan.desc") },
      { id: "quick_tunnel", title: tr("wizard.net.quick.title"), desc: tr("wizard.net.quick.desc") },
      { id: "named_tunnel", title: tr("wizard.net.fixed.title"), desc: tr("wizard.net.fixed.desc") },
    ];
    const urlInput = el("input", {
      id: "wiz-public-url",
      type: "url",
      className: "input mono",
      value: state.wizardPublicUrl || state.overview.publicBaseUrl || "",
      placeholder: tr("wizard.net.publicUrlPlaceholder"),
    });
    const tokenInput = el("input", {
      id: "wiz-tunnel-token",
      type: "password",
      className: "input mono",
      placeholder: tr("wizard.net.tunnelTokenPlaceholder"),
    });
    const extraBox = el(
      "div",
      { hidden: state.wizardNetMode === "lan" },
      el(
        "div",
        { className: "field" },
        el("label", { className: "field-label", for: "wiz-public-url", text: tr("wizard.net.publicUrlLabel") }),
        urlInput,
      ),
      state.wizardNetMode === "named_tunnel"
        ? el(
            "div",
            { className: "field" },
            el("label", { className: "field-label", for: "wiz-tunnel-token", text: tr("wizard.net.tunnelTokenLabel") }),
            tokenInput,
          )
        : null,
    );
    const statusEl = el("p", { className: "status-line", hidden: true });
    const saveBtn = el("button", { type: "button", className: "btn", text: tr("wizard.net.saveBtn") });

    const choiceGrid = el(
      "div",
      { className: "choice-grid" },
      ...modes.map((m) =>
        el(
          "div",
          {
            className: `choice-card ${state.wizardNetMode === m.id ? "selected" : ""}`,
            role: "radio",
            "aria-checked": String(state.wizardNetMode === m.id),
            tabindex: "0",
            onClick: () => {
              state.wizardNetMode = m.id;
              renderAll();
            },
          },
          el("strong", { text: m.title }),
          el("span", { className: "muted", text: m.desc }),
        ),
      ),
    );

    saveBtn.addEventListener("click", async () => {
      statusEl.hidden = true;
      const publicUrl = urlInput.value.trim();
      if (state.wizardNetMode === "named_tunnel" && (!publicUrl || !validateHubUrl(publicUrl))) {
        statusEl.hidden = false;
        statusEl.className = "status-line error";
        statusEl.textContent = tr("wizard.net.invalidUrl");
        return;
      }
      saveBtn.disabled = true;
      try {
        const payload = {
          mode: state.wizardNetMode,
          public_base_url: state.wizardNetMode === "lan" ? "" : publicUrl,
        };
        if (tokenInput.value.trim()) payload.tunnel_token = tokenInput.value.trim();
        const resp = await api.updateNetwork(payload);
        const netObj = resp.network || resp;
        state.overview.networkMode = netObj.mode || state.wizardNetMode;
        state.overview.publicBaseUrl = netObj.public_base_url ?? payload.public_base_url;
        state.wizardPublicUrl = state.overview.publicBaseUrl;
        showToast(tr("wizard.net.saved"), "ok");
        state.wizardStep = 3;
        await refreshAllData({ silent: true });
        renderAll();
      } catch (err) {
        statusEl.hidden = false;
        statusEl.className = "status-line error";
        statusEl.textContent = tr("common.requestFailed", { error: err.message });
      } finally {
        saveBtn.disabled = false;
      }
    });

    bodyCard.append(
      el("h2", { className: "card-title", text: tr("wizard.netTitle") }),
      el("div", { style: "height: 0.75rem" }),
      choiceGrid,
      extraBox,
      el(
        "div",
        { className: "btn-row" },
        el("button", {
          type: "button",
          className: "btn secondary",
          text: tr("wizard.prev"),
          onClick: () => {
            state.wizardStep = 1;
            renderAll();
          },
        }),
        saveBtn,
      ),
      statusEl,
    );
  } else {
    const textInput = el("textarea", {
      id: "wiz-tts-text",
      className: "textarea",
      value: tr("wizard.ttsTextDefault"),
    });
    const voiceInput = el("input", {
      id: "wiz-tts-voice",
      type: "text",
      className: "input",
      value: state.overview.mediaVoice || "",
      placeholder: tr("wizard.ttsVoicePlaceholder"),
    });
    const audioBox = el("div", { style: "margin: 0.75rem 0;" });
    if (state.wizardTtsUrl) {
      const audioEl = el("audio", { controls: true, src: state.wizardTtsUrl });
      audioBox.appendChild(audioEl);
    }
    const statusEl = el("p", { className: "status-line", hidden: true });
    const testBtn = el("button", { type: "button", className: "btn ok", text: tr("wizard.ttsBtn") });

    testBtn.addEventListener("click", async () => {
      testBtn.disabled = true;
      testBtn.textContent = tr("wizard.ttsTesting");
      statusEl.hidden = true;
      try {
        const chosenVoice = voiceInput.value.trim();
        if (chosenVoice && chosenVoice !== state.overview.mediaVoice) {
          await api.updateMedia({ mode: state.overview.mediaMode || "stub", voice: chosenVoice });
          state.overview.mediaVoice = chosenVoice;
        }
        const res = await api.testTts({
          text: textInput.value.trim() || tr("wizard.ttsTextDefault"),
        });
        let playableUrl = "";
        if (res?.kind === "audio" && res.blob) {
          if (state.wizardTtsUrl.startsWith("blob:")) URL.revokeObjectURL(state.wizardTtsUrl);
          playableUrl = URL.createObjectURL(res.blob);
        } else if (res?.audio_base64) {
          const mime = res.mime_type || "audio/wav";
          playableUrl = `data:${mime};base64,${res.audio_base64}`;
        } else if (res?.audio_url) {
          playableUrl = res.audio_url;
        }
        audioBox.replaceChildren();
        if (playableUrl) {
          state.wizardTtsUrl = playableUrl;
          const player = el("audio", { controls: true, src: playableUrl });
          audioBox.appendChild(player);
          player.play?.().catch(() => {});
        }
        statusEl.hidden = false;
        if (res?.ok === false) {
          statusEl.className = "status-line warn";
          statusEl.textContent = res.detail || tr("wizard.ttsFailed", { error: tr("common.unknown") });
        } else {
          statusEl.className = "status-line ok";
          const extraBytes = typeof res?.byte_length === "number" && res.byte_length > 0 ? ` (${res.byte_length} B)` : "";
          statusEl.textContent = `${res?.detail || res?.message || tr("wizard.ttsOk")}${extraBytes}`;
        }
      } catch (err) {
        statusEl.hidden = false;
        statusEl.className = "status-line error";
        statusEl.textContent = tr("wizard.ttsFailed", { error: err.message });
      } finally {
        testBtn.disabled = false;
        testBtn.textContent = tr("wizard.ttsBtn");
      }
    });

    bodyCard.append(
      el("h2", { className: "card-title", text: tr("wizard.ttsTitle") }),
      el("p", { className: "muted", text: tr("wizard.ttsDesc") }),
      el(
        "div",
        { className: "field" },
        el("label", { className: "field-label", for: "wiz-tts-text", text: tr("wizard.ttsTextLabel") }),
        textInput,
      ),
      el(
        "div",
        { className: "field" },
        el("label", { className: "field-label", for: "wiz-tts-voice", text: tr("wizard.ttsVoiceLabel") }),
        voiceInput,
      ),
      el(
        "div",
        { className: "btn-row" },
        el("button", {
          type: "button",
          className: "btn secondary",
          text: tr("wizard.prev"),
          onClick: () => {
            state.wizardStep = 2;
            renderAll();
          },
        }),
        testBtn,
        el("button", {
          type: "button",
          className: "btn",
          text: tr("wizard.finish"),
          onClick: () => navigateTo("bots"),
        }),
      ),
      audioBox,
      statusEl,
    );
  }

  container.append(headRow, stepBar, bodyCard);
  if (standalone) {
    const wrap = el("div", { style: "width: 100%; max-width: 48rem;" }, container);
    return wrap;
  }
  return container;
}

// ---------- 页面 2：我的 Bot 卡片墙 ----------
function isSecretConfigured(bot, fullPath, currentValue) {
  if (bot.configured_secrets?.includes(fullPath)) return true;
  if (bot.secret_status && bot.secret_status[fullPath]) return true;
  if (currentValue === "***" || currentValue === true || currentValue === "[configured]") return true;
  return false;
}

function getNestedValue(obj, path) {
  let cursor = obj;
  for (const seg of path.split(".")) {
    if (!cursor || typeof cursor !== "object") return undefined;
    cursor = cursor[seg];
  }
  return cursor;
}

function setNestedValue(target, path, value) {
  const parts = path.split(".");
  let cursor = target;
  for (let i = 0; i < parts.length - 1; i++) {
    const seg = parts[i];
    if (!cursor[seg] || typeof cursor[seg] !== "object") cursor[seg] = {};
    cursor = cursor[seg];
  }
  cursor[parts[parts.length - 1]] = value;
}

function flattenSchemaEntries(schema, prefix = "") {
  const props = schema?.properties;
  if (!props || typeof props !== "object") return [];
  const requiredSet = new Set(Array.isArray(schema.required) ? schema.required : []);
  const out = [];
  for (const [key, def] of Object.entries(props)) {
    if (!def || typeof def !== "object") continue;
    const fullPath = prefix ? `${prefix}.${key}` : key;
    if (def.type === "object" && def.properties) {
      out.push(...flattenSchemaEntries(def, fullPath));
    } else {
      out.push({
        key,
        path: fullPath,
        def,
        required: requiredSet.has(key),
        essential: requiredSet.has(key) || ESSENTIAL_SCHEMA_KEYS.has(key),
      });
    }
  }
  return out;
}

function buildSchemaFieldControl(bot, entry, draftBag) {
  const { path, def } = entry;
  const currentVal = getNestedValue(bot.config, path);
  const labelText = def.title || path;
  const hintText = def.description || "";
  const fieldId = `bot-${bot.id}-${path.replace(/[^A-Za-z0-9_-]/g, "_")}`;

  if (def.writeOnly) {
    const configured = isSecretConfigured(bot, path, currentVal);
    let markedClear = false;
    const stateBadge = el("span", {
      className: `secret-state ${configured ? "ok" : ""}`,
      text: configured ? tr("bots.secretConfigured") : tr("bots.secretNotConfigured"),
    });
    const input = el("input", {
      id: fieldId,
      type: "password",
      className: "input mono",
      autocomplete: "off",
      placeholder: configured ? tr("bots.secretPlaceholderSet") : tr("bots.secretPlaceholderEmpty"),
    });
    const clearBtn = configured
      ? el("button", {
          type: "button",
          className: "btn danger sm",
          text: tr("bots.secretClear"),
          onClick: () => {
            markedClear = !markedClear;
            input.value = "";
            input.disabled = markedClear;
            stateBadge.className = `secret-state ${markedClear ? "warn" : "ok"}`;
            stateBadge.textContent = markedClear ? tr("bots.secretWillClear") : tr("bots.secretConfigured");
            clearBtn.textContent = markedClear ? tr("common.cancel") : tr("bots.secretClear");
          },
        })
      : null;

    draftBag.readers.push(() => {
      if (markedClear) {
        draftBag.clearSecrets.push(path);
        return { path, clear: true };
      }
      const typed = input.value;
      if (typed !== "") return { path, value: typed };
      return null;
    });

    return el(
      "div",
      { className: "field" },
      el("div", { className: "field-label" }, el("label", { for: fieldId, text: labelText }), stateBadge),
      el("div", { className: "secret-row" }, input, clearBtn),
      hintText ? el("p", { className: "field-hint", text: hintText }) : null,
    );
  }

  if (Array.isArray(def.enum) && def.enum.length > 0) {
    const select = el(
      "select",
      { id: fieldId, className: "select" },
      ...def.enum.map((opt) => el("option", { value: String(opt), text: String(opt) })),
    );
    select.value = currentVal !== undefined ? String(currentVal) : String(def.default ?? def.enum[0]);
    draftBag.readers.push(() => ({ path, value: select.value }));
    return el(
      "div",
      { className: "field" },
      el("label", { className: "field-label", for: fieldId, text: labelText }),
      select,
      hintText ? el("p", { className: "field-hint", text: hintText }) : null,
    );
  }

  if (def.type === "boolean") {
    const checkbox = el("input", {
      id: fieldId,
      type: "checkbox",
      checked: currentVal !== undefined ? Boolean(currentVal) : Boolean(def.default),
    });
    draftBag.readers.push(() => ({ path, value: checkbox.checked }));
    return el(
      "div",
      { className: "field" },
      el("label", { className: "switch-label", for: fieldId }, checkbox, el("span", { text: labelText })),
      hintText ? el("p", { className: "field-hint", text: hintText }) : null,
    );
  }

  if (def.type === "integer" || def.type === "number") {
    const numInput = el("input", {
      id: fieldId,
      type: "number",
      className: "input mono",
      step: def.type === "integer" ? "1" : "any",
      min: def.minimum !== undefined ? String(def.minimum) : undefined,
      max: def.maximum !== undefined ? String(def.maximum) : undefined,
      value: currentVal !== undefined ? String(currentVal) : def.default !== undefined ? String(def.default) : "",
    });
    draftBag.readers.push(() => {
      const raw = numInput.value.trim();
      if (raw === "") return null;
      const parsed = def.type === "integer" ? Number.parseInt(raw, 10) : Number.parseFloat(raw);
      return Number.isFinite(parsed) ? { path, value: parsed } : null;
    });
    return el(
      "div",
      { className: "field" },
      el("label", { className: "field-label", for: fieldId, text: labelText }),
      numInput,
      hintText ? el("p", { className: "field-hint", text: hintText }) : null,
    );
  }

  if (def.type === "array") {
    const arrText = Array.isArray(currentVal) ? currentVal.join("\n") : "";
    const area = el("textarea", {
      id: fieldId,
      className: "textarea mono",
      value: arrText,
      placeholder: tr("bots.arrayPlaceholder"),
    });
    draftBag.readers.push(() => {
      const items = area.value
        .split(/[\n,]/)
        .map((s) => s.trim())
        .filter(Boolean);
      return { path, value: items };
    });
    return el(
      "div",
      { className: "field" },
      el("label", { className: "field-label", for: fieldId, text: labelText }),
      area,
      hintText ? el("p", { className: "field-hint", text: hintText }) : null,
    );
  }

  const textInput = el("input", {
    id: fieldId,
    type: "text",
    className: "input mono",
    value: currentVal !== undefined ? String(currentVal) : def.default !== undefined ? String(def.default) : "",
  });
  draftBag.readers.push(() => {
    const val = textInput.value.trim();
    return val === "" && currentVal === undefined ? null : { path, value: val };
  });
  return el(
    "div",
    { className: "field" },
    el("label", { className: "field-label", for: fieldId, text: labelText }),
    textInput,
    hintText ? el("p", { className: "field-hint", text: hintText }) : null,
  );
}

function openMcpTokenModal(bot, resp) {
  const tokenVal = resp.token || resp.access_token || "";
  const mcpUrl = resp.mcp_url || state.overview.mcpBaseUrl || `${window.location.origin}/mcp`;
  const scopes = Array.isArray(resp.scopes) ? resp.scopes.join(", ") : resp.scopes || "physical.read physical.act";

  const copyTokenBtn = el("button", {
    type: "button",
    className: "btn sm",
    text: tr("common.copy"),
    onClick: () => copyText(tokenVal, copyTokenBtn),
  });
  const copyUrlBtn = el("button", {
    type: "button",
    className: "btn secondary sm",
    text: tr("common.copy"),
    onClick: () => copyText(mcpUrl, copyUrlBtn),
  });

  openModal(
    el(
      "div",
      { className: "modal-card" },
      el(
        "div",
        { className: "modal-head" },
        el(
          "div",
          {},
          el("h2", { className: "card-title", text: `${tr("bots.mcpTokenTitle")} · ${bot.display_name}` }),
          el("p", { className: "status-line warn", text: tr("bots.mcpTokenWarn") }),
        ),
        el("button", { type: "button", className: "btn ghost sm", text: tr("common.close"), onClick: closeModal }),
      ),
      el(
        "div",
        { className: "field" },
        el("span", { className: "field-label", text: tr("bots.mcpTokenLabel") }),
        el("div", { className: "copy-box" }, el("code", { text: tokenVal }), copyTokenBtn),
      ),
      el(
        "div",
        { className: "field" },
        el("span", { className: "field-label", text: tr("bots.mcpEndpointLabel") }),
        el("div", { className: "copy-box" }, el("code", { text: mcpUrl }), copyUrlBtn),
      ),
      el(
        "div",
        { className: "field" },
        el("span", { className: "field-label", text: tr("bots.mcpScopesLabel") }),
        el("code", { text: scopes }),
      ),
      el(
        "div",
        { className: "btn-row" },
        el("button", { type: "button", className: "btn", text: tr("common.close"), onClick: closeModal }),
      ),
    ),
  );
}

function buildBotCard(bot) {
  const isDefault = state.routing.default_bot_id === bot.id;
  const baseOrigin = state.overview.publicBaseUrl || window.location.origin;
  const callbackUrl = bot.callback_url || `${baseOrigin.replace(/\/+$/, "")}/adapters/${bot.id}/webhook`;
  const mcpUrl = bot.mcp_url || state.overview.mcpBaseUrl || `${baseOrigin.replace(/\/+$/, "")}/mcp`;
  const entries = flattenSchemaEntries(bot.config_schema);
  const essentialEntries = entries.filter((e) => e.essential);
  const advancedEntries = entries.filter((e) => !e.essential);
  const draftBag = { readers: [], clearSecrets: [] };

  const enableCheckbox = el("input", { type: "checkbox", checked: bot.enabled });
  const defaultCheckbox = el("input", { type: "checkbox", checked: isDefault });

  const testState = state.botTests[bot.id] || null;
  const testBadge = el("span", {
    className: `tag ${testState ? (testState.ok ? "ok" : "danger") : ""}`,
    hidden: !testState,
    text: testState
      ? testState.ok
        ? testState.latency_ms !== undefined
          ? tr("bots.testOk", { latency: testState.latency_ms })
          : tr("bots.testOkSimple")
        : tr("bots.testFail", { reason: testState.reason || tr("common.unknown") })
      : "",
  });

  const copyCbBtn = el("button", {
    type: "button",
    className: "btn ghost sm",
    text: tr("common.copy"),
    onClick: () => copyText(callbackUrl, copyCbBtn),
  });
  const copyMcpBtn = el("button", {
    type: "button",
    className: "btn ghost sm",
    text: tr("common.copy"),
    onClick: () => copyText(mcpUrl, copyMcpBtn),
  });

  const testBtn = el("button", {
    type: "button",
    className: "btn secondary sm",
    text: tr("bots.testBtn"),
    onClick: async () => {
      testBtn.disabled = true;
      testBtn.textContent = tr("bots.testing");
      try {
        const res = await api.testBot(bot.id);
        state.botTests[bot.id] = {
          ok: res.ok !== false,
          latency_ms: res.latency_ms,
          reason: res.message || res.detail || "",
        };
      } catch (err) {
        state.botTests[bot.id] = { ok: false, reason: err.message };
      } finally {
        renderAll();
      }
    },
  });

  const mcpTokenBtn = el("button", {
    type: "button",
    className: "btn ghost sm",
    text: tr("bots.mcpTokenBtn"),
    onClick: async () => {
      mcpTokenBtn.disabled = true;
      try {
        const res = await api.createBotMcpToken(bot.id);
        openMcpTokenModal(bot, res);
      } catch (err) {
        showToast(tr("common.requestFailed", { error: err.message }), "error");
      } finally {
        mcpTokenBtn.disabled = false;
      }
    },
  });

  const saveBtn = el("button", {
    type: "button",
    className: "btn sm",
    text: tr("common.save"),
    onClick: async () => {
      saveBtn.disabled = true;
      saveBtn.textContent = tr("common.saving");
      try {
        draftBag.clearSecrets = [];
        const config = {};
        for (const readField of draftBag.readers) {
          const item = readField();
          if (!item) continue;
          if (item.clear) setNestedValue(config, item.path, null);
          else setNestedValue(config, item.path, item.value);
        }
        const res = await api.updateBot(bot.id, {
          enabled: enableCheckbox.checked,
          config,
          clear_secrets: draftBag.clearSecrets,
          make_default: defaultCheckbox.checked,
        });
        if (res?.error) {
          showToast(res.error, "warn");
        } else {
          showToast(tr("bots.saveSuccess", { name: bot.display_name }), "ok");
        }
        await refreshAllData();
      } catch (err) {
        showToast(tr("common.requestFailed", { error: err.message }), "error");
      } finally {
        saveBtn.disabled = false;
        saveBtn.textContent = tr("common.save");
      }
    },
  });

  const essentialBlock = el(
    "div",
    {},
    essentialEntries.length > 0
      ? el("div", { className: "endpoint-label", style: "margin-bottom:0.45rem;", text: tr("bots.requiredSection") })
      : null,
    ...essentialEntries.map((entry) => buildSchemaFieldControl(bot, entry, draftBag)),
  );

  const advancedBlock =
    advancedEntries.length > 0
      ? el(
          "details",
          { className: "advanced-box" },
          el("summary", { text: tr("bots.advancedSection", { count: advancedEntries.length }) }),
          ...advancedEntries.map((entry) => buildSchemaFieldControl(bot, entry, draftBag)),
        )
      : null;

  const deleteCustomBtn = bot.is_custom
    ? el("button", {
        type: "button",
        className: "btn danger sm",
        text: tr("bots.deleteBtn"),
        onClick: () => {
          const confirmDelBtn = el("button", {
            type: "button",
            className: "btn danger",
            text: tr("bots.deleteBtn"),
            onClick: async () => {
              confirmDelBtn.disabled = true;
              try {
                await api.deleteBot(bot.id);
                closeModal();
                showToast(tr("bots.deleted", { name: bot.display_name }), "ok");
                await refreshAllData();
              } catch (err) {
                showToast(tr("common.requestFailed", { error: err.message }), "error");
                confirmDelBtn.disabled = false;
              }
            },
          });
          openModal(
            el(
              "div",
              { className: "modal-card", style: "max-width: 28rem;" },
              el("h2", { className: "card-title", text: tr("bots.deleteBtn") }),
              el("p", { className: "muted", text: tr("bots.deleteConfirm", { name: bot.display_name }) }),
              el(
                "div",
                { className: "btn-row", style: "margin-top: 1rem;" },
                el("button", { type: "button", className: "btn secondary", text: tr("common.cancel"), onClick: closeModal }),
                confirmDelBtn,
              ),
            ),
          );
        },
      })
    : null;

  return el(
    "article",
    { className: `glass-card bot-card ${isDefault ? "is-default" : ""}` },
    el(
      "div",
      { className: "card-head" },
      el(
        "div",
        {},
        el("h2", { className: "card-title", text: bot.display_name }),
        el(
          "div",
          { className: "card-meta" },
          el("span", { className: "tag", text: bot.id }),
          bot.is_custom ? el("span", { className: "tag ok", text: tr("bots.customBadge") }) : null,
          bot.maturity ? el("span", { className: "tag violet", text: bot.maturity }) : null,
          isDefault ? el("span", { className: "tag accent", text: tr("bots.defaultBadge") }) : null,
          testBadge,
        ),
      ),
      el("label", { className: "switch-label" }, enableCheckbox, el("span", { text: tr("bots.enableSwitch") })),
    ),
    bot.description ? el("p", { className: "muted", style: "margin:0;", text: bot.description }) : null,
    el(
      "div",
      { className: "endpoint-group" },
      el("span", { className: "endpoint-label", text: tr("bots.callbackUrl") }),
      el("div", { className: "copy-box" }, el("code", { text: callbackUrl }), copyCbBtn),
      el("span", { className: "endpoint-label", text: tr("bots.mcpUrl") }),
      el("div", { className: "copy-box" }, el("code", { text: mcpUrl }), copyMcpBtn),
    ),
    essentialBlock,
    advancedBlock,
    el(
      "div",
      { className: "switch-row" },
      el("label", { className: "switch-label" }, defaultCheckbox, el("span", { text: tr("bots.setDefault") })),
    ),
    el("div", { className: "btn-row" }, saveBtn, testBtn, mcpTokenBtn, deleteCustomBtn),
  );
}

function buildRoutingCard() {
  const defaultSelect = el(
    "select",
    { id: "routing-default-bot", className: "select" },
    el("option", { value: "", text: tr("common.none") }),
    ...state.bots.map((b) => el("option", { value: b.id, text: `${b.display_name} (${b.id})` })),
  );
  defaultSelect.value = state.routing.default_bot_id || "";

  const rowsWrap = el("div");
  const rowsData = Object.entries(state.routing.aliases || {}).map(([alias, botId]) => ({ alias, botId }));

  const redrawRows = () => {
    rowsWrap.replaceChildren();
    if (rowsData.length === 0) {
      rowsWrap.appendChild(el("p", { className: "muted", text: tr("bots.routingEmpty") }));
      return;
    }
    rowsData.forEach((row, idx) => {
      const aliasInput = el("input", {
        type: "text",
        className: "input",
        value: row.alias,
        placeholder: tr("bots.routingAliasPlaceholder"),
        onInput: () => {
          row.alias = aliasInput.value;
        },
      });
      const botSelect = el(
        "select",
        {
          className: "select",
          onChange: () => {
            row.botId = botSelect.value;
          },
        },
        ...state.bots.map((b) => el("option", { value: b.id, text: `${b.display_name} (${b.id})` })),
      );
      botSelect.value = row.botId || state.bots[0]?.id || "";
      row.botId = botSelect.value;
      const delBtn = el("button", {
        type: "button",
        className: "btn danger sm",
        text: tr("common.delete"),
        onClick: () => {
          rowsData.splice(idx, 1);
          redrawRows();
        },
      });
      rowsWrap.appendChild(el("div", { className: "alias-row" }, aliasInput, botSelect, delBtn));
    });
  };
  redrawRows();

  const addBtn = el("button", {
    type: "button",
    className: "btn secondary sm",
    text: tr("bots.routingAdd"),
    onClick: () => {
      rowsData.push({ alias: "", botId: state.bots[0]?.id || "" });
      redrawRows();
    },
  });

  const saveBtn = el("button", {
    type: "button",
    className: "btn",
    text: tr("bots.routingSave"),
    onClick: async () => {
      saveBtn.disabled = true;
      try {
        const aliases = {};
        const voiceAliasesByBot = {};
        for (const r of rowsData) {
          const k = r.alias.trim();
          if (k && r.botId) {
            aliases[k] = r.botId;
            if (!voiceAliasesByBot[r.botId]) voiceAliasesByBot[r.botId] = [];
            if (!voiceAliasesByBot[r.botId].includes(k)) voiceAliasesByBot[r.botId].push(k);
          }
        }
        await api.updateRouting({
          default_bot_id: defaultSelect.value || null,
          voice_aliases: voiceAliasesByBot,
        });
        state.routing = { default_bot_id: defaultSelect.value, aliases };
        showToast(tr("bots.routingSaved"), "ok");
        await refreshAllData();
      } catch (err) {
        showToast(tr("common.requestFailed", { error: err.message }), "error");
      } finally {
        saveBtn.disabled = false;
      }
    },
  });

  return el(
    "section",
    { className: "glass-card" },
    el("h2", { className: "card-title", text: tr("bots.routingTitle") }),
    el("p", { className: "muted", text: tr("bots.routingSubtitle") }),
    el(
      "div",
      { className: "field", style: "max-width: 24rem;" },
      el("label", { className: "field-label", for: "routing-default-bot", text: tr("bots.routingDefaultLabel") }),
      defaultSelect,
    ),
    rowsWrap,
    el("div", { className: "btn-row", style: "margin-top: 0.75rem;" }, addBtn, saveBtn),
  );
}

function buildTunnelAndOnboardingCard() {
  const t = state.tunnel || {};
  const publicUrl = t.public_base_url || state.overview.publicBaseUrl || "";
  const effectiveUrl = publicUrl || t.lan_url || window.location.origin;
  const mdnsUrl = t.mdns_url || t.mdns?.mdns_url || "http://botbod.local:8080";
  const mcpUrl = t.mcp_url || state.overview.mcpBaseUrl || `${effectiveUrl.replace(/\/+$/, "")}/mcp`;
  const isRunning = Boolean(t.running);
  const hasError = t.state === "error" || Boolean(t.last_error);

  const statusKey = isRunning
    ? "tunnel.statusRunning"
    : publicUrl
      ? "tunnel.statusConfigured"
      : hasError
        ? "tunnel.statusError"
        : "tunnel.statusLan";
  const statusTagClass = isRunning || publicUrl ? "ok" : hasError ? "danger" : "";

  const copyEffectiveBtn = el("button", {
    type: "button",
    className: "btn ghost sm",
    text: tr("common.copy"),
    onClick: () => copyText(effectiveUrl, copyEffectiveBtn),
  });
  const copyMdnsBtn = el("button", {
    type: "button",
    className: "btn ghost sm",
    text: tr("common.copy"),
    onClick: () => copyText(mdnsUrl, copyMdnsBtn),
  });
  const copyMcpBtn = el("button", {
    type: "button",
    className: "btn ghost sm",
    text: tr("common.copy"),
    onClick: () => copyText(mcpUrl, copyMcpBtn),
  });

  const tunnelMsgEl = el("p", {
    className: `status-line ${hasError ? "error" : ""}`,
    hidden: !t.last_error,
    text: t.last_error || "",
  });

  const startQuickBtn = el("button", {
    type: "button",
    className: "btn",
    text: tr("tunnel.startQuickBtn"),
    onClick: async () => {
      startQuickBtn.disabled = true;
      startQuickBtn.textContent = tr("tunnel.starting");
      tunnelMsgEl.hidden = true;
      try {
        const res = await api.startTunnel({ mode: "quick_tunnel" });
        state.tunnel = res;
        if (res.ok === false || res.state === "error") {
          const errText = res.last_error || tr("tunnel.statusError");
          tunnelMsgEl.hidden = false;
          tunnelMsgEl.className = "status-line error";
          tunnelMsgEl.textContent = errText;
          showToast(errText, "warn");
        } else if (res.public_base_url) {
          state.overview.publicBaseUrl = res.public_base_url;
          state.overview.networkMode = "quick_tunnel";
          state.onboarding.bundle = null;
          showToast(tr("tunnel.startedOk", { url: res.public_base_url }), "ok");
        }
        await refreshAllData();
      } catch (err) {
        tunnelMsgEl.hidden = false;
        tunnelMsgEl.className = "status-line error";
        tunnelMsgEl.textContent = tr("common.requestFailed", { error: err.message });
      } finally {
        startQuickBtn.disabled = false;
        startQuickBtn.textContent = tr("tunnel.startQuickBtn");
      }
    },
  });

  const stopTunnelBtn = el("button", {
    type: "button",
    className: "btn secondary",
    text: tr("tunnel.stopBtn"),
    disabled: !isRunning && !publicUrl,
    onClick: async () => {
      stopTunnelBtn.disabled = true;
      stopTunnelBtn.textContent = tr("tunnel.stopping");
      try {
        const res = await api.stopTunnel({ reset_to_lan: true });
        state.tunnel = res;
        state.overview.publicBaseUrl = "";
        state.overview.networkMode = "lan";
        state.onboarding.bundle = null;
        showToast(tr("tunnel.stoppedOk"), "ok");
        await refreshAllData();
      } catch (err) {
        showToast(tr("common.requestFailed", { error: err.message }), "error");
      } finally {
        stopTunnelBtn.disabled = false;
        stopTunnelBtn.textContent = tr("tunnel.stopBtn");
      }
    },
  });

  const fixedUrlInput = el("input", {
    type: "url",
    className: "input mono",
    value: publicUrl,
    placeholder: tr("wizard.net.publicUrlPlaceholder"),
  });
  const fixedTokenInput = el("input", {
    type: "password",
    className: "input mono",
    placeholder: tr("wizard.net.tunnelTokenPlaceholder"),
  });
  const startFixedBtn = el("button", {
    type: "button",
    className: "btn secondary sm",
    text: tr("tunnel.startFixedBtn"),
    onClick: async () => {
      const cleanUrl = fixedUrlInput.value.trim();
      if (!cleanUrl || !validateHubUrl(cleanUrl)) {
        tunnelMsgEl.hidden = false;
        tunnelMsgEl.className = "status-line error";
        tunnelMsgEl.textContent = tr("wizard.net.invalidUrl");
        return;
      }
      startFixedBtn.disabled = true;
      tunnelMsgEl.hidden = true;
      try {
        const payload = { mode: "named_tunnel", public_base_url: cleanUrl };
        if (fixedTokenInput.value.trim()) payload.tunnel_token = fixedTokenInput.value.trim();
        const res = await api.startTunnel(payload);
        state.tunnel = res;
        if (res.ok === false || res.state === "error") {
          const errText = res.last_error || tr("tunnel.statusError");
          tunnelMsgEl.hidden = false;
          tunnelMsgEl.className = "status-line error";
          tunnelMsgEl.textContent = errText;
          showToast(errText, "warn");
        } else {
          state.onboarding.bundle = null;
          showToast(tr("tunnel.startedOk", { url: res.public_base_url || cleanUrl }), "ok");
        }
        await refreshAllData();
      } catch (err) {
        tunnelMsgEl.hidden = false;
        tunnelMsgEl.className = "status-line error";
        tunnelMsgEl.textContent = tr("common.requestFailed", { error: err.message });
      } finally {
        startFixedBtn.disabled = false;
      }
    },
  });

  const copyInstallBtn = t.install_hint
    ? el("button", {
        type: "button",
        className: "btn ghost sm",
        text: tr("common.copy"),
        onClick: () => copyText(t.install_hint, copyInstallBtn),
      })
    : null;

  const missingCloudflaredBox =
    t.cloudflared_available === false && t.install_hint
      ? el(
          "div",
          { className: "field", style: "margin-top:0.6rem;" },
          el("p", { className: "status-line warn", text: tr("tunnel.missingBinary") }),
          el("div", { className: "copy-box" }, el("code", { text: t.install_hint }), copyInstallBtn),
        )
      : null;

  // 右栏：一键生成并复制 Bot 接入话术
  const targets = ["grok", "openclaw", "claude", "generic_mcp"];
  const bundleHost = el("div");
  const tokenModeSelect = el(
    "select",
    {
      className: "select",
      onChange: () => {
        state.onboarding.tokenMode = tokenModeSelect.value;
        state.onboarding.bundle = null;
        renderOnboardingResult();
      },
    },
    el("option", { value: "static", text: tr("tunnel.tokenModeStatic") }),
    el("option", { value: "jwt", text: tr("tunnel.tokenModeJwt") }),
  );
  tokenModeSelect.value = state.onboarding.tokenMode || "static";

  const renderOnboardingResult = () => {
    bundleHost.replaceChildren();
    const b = state.onboarding.bundle;
    if (!b) return;
    const copyAuthBtn = el("button", {
      type: "button",
      className: "btn ghost sm",
      text: tr("common.copy"),
      onClick: () => copyText(b.auth_header, copyAuthBtn),
    });
    const copySnippetBtn = el("button", {
      type: "button",
      className: "btn secondary sm",
      text: tr("tunnel.copySnippet"),
      onClick: () => copyText(b.config_snippet, copySnippetBtn),
    });
    const copyPromptBtn = el("button", {
      type: "button",
      className: "btn sm",
      text: tr("tunnel.copyAllPrompt"),
      onClick: () => copyText(b.prompt_text, copyPromptBtn),
    });
    bundleHost.append(
      !b.is_public_url ? el("p", { className: "status-line warn", text: tr("tunnel.lanWarn") }) : null,
      el(
        "div",
        { className: "field", style: "margin-top:0.65rem;" },
        el("span", { className: "field-label", text: tr("tunnel.authHeaderLabel") }),
        el("div", { className: "copy-box" }, el("code", { text: b.auth_header }), copyAuthBtn),
      ),
      el(
        "div",
        { className: "field" },
        el("div", { className: "section-head" }, el("span", { className: "field-label", text: b.snippet_label || tr("tunnel.snippetLabel") }), copySnippetBtn),
        el("pre", { className: "code-block", text: b.config_snippet }),
      ),
      el(
        "div",
        { className: "field" },
        el("div", { className: "section-head" }, el("span", { className: "field-label", text: tr("tunnel.promptLabel") }), copyPromptBtn),
        el("pre", { className: "code-block", text: b.prompt_text }),
      ),
      Array.isArray(b.steps) && b.steps.length > 0
        ? el(
            "div",
            { className: "step-log", style: "margin-top:0.55rem;" },
            el("strong", { text: tr("tunnel.stepsTitle") }),
            ...b.steps.map((line) => el("div", { text: line })),
          )
        : null,
    );
  };

  const fetchOnboarding = async (rotateStatic = false) => {
    genPromptBtn.disabled = true;
    genPromptBtn.textContent = tr("tunnel.generating");
    try {
      const res = await api.createMcpOnboarding({
        target: state.onboarding.target || "grok",
        token_mode: state.onboarding.tokenMode || "static",
        rotate_static: rotateStatic,
      });
      state.onboarding.bundle = res;
      renderOnboardingResult();
    } catch (err) {
      showToast(tr("common.requestFailed", { error: err.message }), "error");
    } finally {
      genPromptBtn.disabled = false;
      genPromptBtn.textContent = tr("tunnel.generateBtn");
    }
  };

  const genPromptBtn = el("button", {
    type: "button",
    className: "btn sm",
    text: tr("tunnel.generateBtn"),
    onClick: () => fetchOnboarding(false),
  });
  const rotateBtn = el("button", {
    type: "button",
    className: "btn ghost sm",
    text: tr("tunnel.rotateBtn"),
    onClick: () => fetchOnboarding(true),
  });

  const targetRow = el(
    "div",
    { className: "preset-row" },
    ...targets.map((tg) =>
      el("button", {
        type: "button",
        className: `btn sm ${state.onboarding.target === tg ? "" : "secondary"}`,
        text: tr(`tunnel.target.${tg}`),
        onClick: () => {
          state.onboarding.target = tg;
          state.onboarding.bundle = null;
          renderAll();
        },
      }),
    ),
  );

  renderOnboardingResult();

  return el(
    "section",
    { className: "glass-card" },
    el(
      "div",
      { className: "section-head" },
      el(
        "div",
        {},
        el("h2", { className: "card-title", text: tr("tunnel.cardTitle") }),
        el("p", { className: "muted", style: "margin:0.25rem 0 0;", text: tr("tunnel.cardSub") }),
      ),
      el("span", { className: `tag ${statusTagClass}`, text: tr(statusKey) }),
    ),
    el(
      "div",
      { className: "tunnel-grid", style: "margin-top:0.85rem;" },
      el(
        "div",
        {},
        el(
          "div",
          { className: "field" },
          el("span", { className: "field-label", text: tr("tunnel.publicUrlLabel") }),
          el("div", { className: "copy-box" }, el("code", { text: effectiveUrl }), copyEffectiveBtn),
        ),
        el(
          "div",
          { className: "field" },
          el("span", { className: "field-label", text: tr("tunnel.mdnsUrlLabel") }),
          el("div", { className: "copy-box" }, el("code", { text: mdnsUrl }), copyMdnsBtn),
        ),
        el(
          "div",
          { className: "field" },
          el("span", { className: "field-label", text: tr("tunnel.mcpUrlLabel") }),
          el("div", { className: "copy-box" }, el("code", { text: mcpUrl }), copyMcpBtn),
        ),
        el("div", { className: "btn-row" }, startQuickBtn, stopTunnelBtn),
        missingCloudflaredBox,
        el(
          "details",
          { className: "advanced-box", style: "margin-top:0.75rem;" },
          el("summary", { text: tr("tunnel.fixedToggle") }),
          el("div", { className: "field" }, el("span", { className: "field-label", text: tr("wizard.net.publicUrlLabel") }), fixedUrlInput),
          el("div", { className: "field" }, el("span", { className: "field-label", text: tr("wizard.net.tunnelTokenLabel") }), fixedTokenInput),
          el("div", { className: "btn-row" }, startFixedBtn),
        ),
        tunnelMsgEl,
      ),
      el(
        "div",
        {},
        el("span", { className: "field-label", text: tr("tunnel.onboardTitle") }),
        targetRow,
        el("div", { className: "field" }, tokenModeSelect),
        el("div", { className: "btn-row" }, genPromptBtn, rotateBtn),
        bundleHost,
      ),
    ),
  );
}

function openAddBotModal() {
  const templates = state.botTemplates.length > 0
    ? state.botTemplates
    : state.bots
        .filter((b) => !b.is_custom && b.id !== "local-companion")
        .map((b) => ({
          template_id: b.id,
          display_name: b.display_name,
          description: b.description || "",
          config_schema: b.config_schema || { properties: {} },
        }));

  let selectedTplId = templates[0]?.template_id || "generic-webhook";
  let draftBag = { readers: [], clearSecrets: [] };

  const tplSelect = el(
    "select",
    {
      id: "add-bot-template",
      className: "select",
      onChange: () => {
        selectedTplId = tplSelect.value;
        redrawSchemaForm();
      },
    },
    ...templates.map((tpl) =>
      el("option", { value: tpl.template_id, text: `${tpl.display_name} (${tpl.template_id})` }),
    ),
  );
  tplSelect.value = selectedTplId;

  const idInput = el("input", {
    id: "add-bot-id",
    type: "text",
    className: "input mono",
    placeholder: tr("bots.addIdPlaceholder"),
  });
  const nameInput = el("input", {
    id: "add-bot-name",
    type: "text",
    className: "input",
    placeholder: tr("bots.addNamePlaceholder"),
  });
  const descInput = el("input", {
    id: "add-bot-desc",
    type: "text",
    className: "input",
    placeholder: tr("bots.addDescPlaceholder"),
  });
  const defaultCheck = el("input", { type: "checkbox", checked: false });
  const schemaHost = el("div");
  const statusEl = el("p", { className: "status-line", hidden: true });

  const redrawSchemaForm = () => {
    schemaHost.replaceChildren();
    draftBag = { readers: [], clearSecrets: [] };
    const tpl = templates.find((item) => item.template_id === selectedTplId);
    if (!tpl) return;
    if (tpl.description) {
      schemaHost.appendChild(el("p", { className: "field-hint", style: "margin-bottom:0.75rem;", text: tpl.description }));
    }
    const fakeBot = {
      id: `new-${selectedTplId}`,
      config: {},
      configured_secrets: [],
      secret_status: {},
    };
    const entries = flattenSchemaEntries(tpl.config_schema);
    const essential = entries.filter((e) => e.essential);
    const advanced = entries.filter((e) => !e.essential);
    for (const entry of essential) {
      schemaHost.appendChild(buildSchemaFieldControl(fakeBot, entry, draftBag));
    }
    if (advanced.length > 0) {
      schemaHost.appendChild(
        el(
          "details",
          { className: "advanced-box" },
          el("summary", { text: tr("bots.advancedSection", { count: advanced.length }) }),
          ...advanced.map((entry) => buildSchemaFieldControl(fakeBot, entry, draftBag)),
        ),
      );
    }
  };
  redrawSchemaForm();

  const submitBtn = el("button", {
    type: "button",
    className: "btn",
    text: tr("bots.addSubmitBtn"),
    onClick: async () => {
      statusEl.hidden = true;
      const botId = idInput.value.trim().toLowerCase();
      if (!/^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$/.test(botId)) {
        statusEl.hidden = false;
        statusEl.className = "status-line error";
        statusEl.textContent = tr("bots.addIdInvalid");
        idInput.focus();
        return;
      }
      const displayName = nameInput.value.trim() || botId;
      const config = {};
      for (const reader of draftBag.readers) {
        const item = reader();
        if (item && !item.clear) setNestedValue(config, item.path, item.value);
      }
      submitBtn.disabled = true;
      submitBtn.textContent = tr("common.saving");
      try {
        const res = await api.createBot({
          bot_id: botId,
          template_id: selectedTplId,
          display_name: displayName,
          description: descInput.value.trim(),
          enabled: true,
          config,
          make_default: defaultCheck.checked,
        });
        closeModal();
        if (res?.error) {
          showToast(res.error, "warn");
        } else {
          showToast(tr("bots.addCreated", { name: displayName }), "ok");
        }
        await refreshAllData();
      } catch (err) {
        statusEl.hidden = false;
        statusEl.className = "status-line error";
        statusEl.textContent = tr("common.requestFailed", { error: err.message });
      } finally {
        submitBtn.disabled = false;
        submitBtn.textContent = tr("bots.addSubmitBtn");
      }
    },
  });

  openModal(
    el(
      "div",
      { className: "modal-card" },
      el(
        "div",
        { className: "modal-head" },
        el("div", {}, el("h2", { className: "card-title", text: tr("bots.addTitle") }), el("p", { className: "muted", text: tr("bots.addSub") })),
        el("button", { type: "button", className: "btn ghost sm", text: tr("common.close"), onClick: closeModal }),
      ),
      el("div", { className: "field" }, el("label", { className: "field-label", for: "add-bot-template", text: tr("bots.addTemplateLabel") }), tplSelect),
      el(
        "div",
        { className: "policy-grid" },
        el("div", { className: "field" }, el("label", { className: "field-label", for: "add-bot-id", text: tr("bots.addIdLabel") }), idInput),
        el("div", { className: "field" }, el("label", { className: "field-label", for: "add-bot-name", text: tr("bots.addNameLabel") }), nameInput),
      ),
      el("div", { className: "field" }, el("label", { className: "field-label", for: "add-bot-desc", text: tr("bots.addDescLabel") }), descInput),
      schemaHost,
      el("div", { className: "switch-row", style: "margin:0.65rem 0;" }, el("label", { className: "switch-label" }, defaultCheck, el("span", { text: tr("bots.setDefault") }))),
      el("div", { className: "btn-row" }, el("button", { type: "button", className: "btn secondary", text: tr("common.cancel"), onClick: closeModal }), submitBtn),
      statusEl,
    ),
  );
}

function renderBotsPage() {
  const wrap = el("div", { className: "main-pane" });
  wrap.appendChild(
    el(
      "div",
      { className: "section-head" },
      el(
        "div",
        {},
        el("h1", { className: "section-title", text: tr("bots.title") }),
        el("p", { className: "section-sub", text: tr("bots.subtitle") }),
      ),
      el(
        "div",
        { className: "btn-row" },
        el("span", { className: "pill accent", text: tr("bots.count", { count: state.bots.length }) }),
        el("button", {
          type: "button",
          className: "btn",
          text: tr("bots.addBtn"),
          onClick: () => openAddBotModal(),
        }),
      ),
    ),
  );

  wrap.appendChild(buildTunnelAndOnboardingCard());

  if (state.bots.length === 0) {
    wrap.appendChild(el("div", { className: "glass-card empty-box", text: tr("bots.empty") }));
  } else {
    wrap.appendChild(el("div", { className: "card-grid" }, ...state.bots.map(buildBotCard)));
  }
  wrap.appendChild(buildRoutingCard());
  return wrap;
}

// ---------- 页面 3：我的硬件设备 + 三路添加弹窗 + 串口五项调参 ----------
function openSerialTuneModal() {
  const statusEl = el("p", { className: "status-line", hidden: true });
  const deviceLine = el("p", { className: "muted", hidden: true });
  const formWrap = el("div", { hidden: true });

  const inputs = {
    brightness: el("input", { type: "range", min: "10", max: "100", step: "1", value: "80" }),
    sleep: el("input", { type: "number", className: "input mono", min: "0", max: "3600", step: "1", value: "60" }),
    volume: el("input", { type: "range", min: "0", max: "100", step: "1", value: "70" }),
    speaker: el("input", { type: "checkbox", checked: true }),
    mic_gain: el("input", { type: "range", min: "0", max: "36", step: "1", value: "18" }),
  };
  const outs = {
    brightness: el("span", { className: "tag", text: "80%" }),
    volume: el("span", { className: "tag", text: "70%" }),
    mic_gain: el("span", { className: "tag", text: "18 dB" }),
  };
  inputs.brightness.addEventListener("input", () => {
    outs.brightness.textContent = `${inputs.brightness.value}%`;
  });
  inputs.volume.addEventListener("input", () => {
    outs.volume.textContent = `${inputs.volume.value}%`;
  });
  inputs.mic_gain.addEventListener("input", () => {
    outs.mic_gain.textContent = `${inputs.mic_gain.value} dB`;
  });

  const fillFromStatus = (st) => {
    const dev = st?.device || {};
    inputs.brightness.value = String(dev.brightness ?? 80);
    outs.brightness.textContent = `${inputs.brightness.value}%`;
    inputs.sleep.value = String(dev.sleep ?? 60);
    inputs.volume.value = String(dev.volume ?? 70);
    outs.volume.textContent = `${inputs.volume.value}%`;
    inputs.speaker.checked = Boolean(dev.speaker);
    inputs.mic_gain.value = String(dev.mic_gain ?? 18);
    outs.mic_gain.textContent = `${inputs.mic_gain.value} dB`;
    deviceLine.hidden = false;
    deviceLine.textContent = tr("tune.connected", {
      info: `${st?.board || tr("common.unknown")} · ${dev.name || tr("common.unknown")} · ${dev.fw || ""}`,
    });
    formWrap.hidden = false;
  };

  const closeActive = async () => {
    const s = state.activeTuneSession;
    state.activeTuneSession = null;
    if (s) await s.close().catch(() => {});
  };

  const connectBtn = el("button", {
    type: "button",
    className: "btn",
    text: tr("tune.connect"),
    onClick: async () => {
      if (state.activeTuneSession) {
        await closeActive();
        connectBtn.textContent = tr("tune.connect");
        formWrap.hidden = true;
        deviceLine.hidden = true;
        return;
      }
      if (!navigator.serial?.requestPort) {
        statusEl.hidden = false;
        statusEl.className = "status-line error";
        statusEl.textContent = tr("provision.usbNoSerial");
        return;
      }
      let port;
      try {
        port = await navigator.serial.requestPort();
      } catch {
        return;
      }
      connectBtn.disabled = true;
      statusEl.hidden = true;
      try {
        const session = new DeviceSettingsSession(port, {
          onDisconnect: () => {
            if (state.activeTuneSession === session) {
              state.activeTuneSession = null;
              connectBtn.textContent = tr("tune.connect");
              formWrap.hidden = true;
            }
          },
        });
        state.activeTuneSession = session;
        const st = await session.connect();
        fillFromStatus(st);
        connectBtn.textContent = tr("tune.disconnect");
      } catch (err) {
        await closeActive();
        statusEl.hidden = false;
        statusEl.className = "status-line error";
        statusEl.textContent = err.message;
      } finally {
        connectBtn.disabled = false;
      }
    },
  });

  const saveBtn = el("button", {
    type: "button",
    className: "btn ok",
    text: tr("tune.save"),
    onClick: async () => {
      const session = state.activeTuneSession;
      if (!session) return;
      saveBtn.disabled = true;
      statusEl.hidden = true;
      try {
        let latest = null;
        latest = await session.set("brightness", Number.parseInt(inputs.brightness.value, 10));
        latest = await session.set("sleep", Number.parseInt(inputs.sleep.value, 10));
        latest = await session.set("volume", Number.parseInt(inputs.volume.value, 10));
        latest = await session.set("speaker", inputs.speaker.checked);
        latest = await session.set("mic_gain", Number.parseInt(inputs.mic_gain.value, 10));
        if (latest) fillFromStatus(latest);
        statusEl.hidden = false;
        statusEl.className = "status-line ok";
        statusEl.textContent = tr("tune.saved");
      } catch (err) {
        statusEl.hidden = false;
        statusEl.className = "status-line error";
        statusEl.textContent = err.message;
      } finally {
        saveBtn.disabled = false;
      }
    },
  });

  formWrap.append(
    el("div", { className: "field" }, el("div", { className: "field-label" }, el("span", { text: tr("tune.brightness") }), outs.brightness), inputs.brightness),
    el("div", { className: "field" }, el("span", { className: "field-label", text: tr("tune.sleep") }), inputs.sleep),
    el("div", { className: "field" }, el("div", { className: "field-label" }, el("span", { text: tr("tune.volume") }), outs.volume), inputs.volume),
    el("div", { className: "field" }, el("label", { className: "switch-label" }, inputs.speaker, el("span", { text: tr("tune.speaker") }))),
    el("div", { className: "field" }, el("div", { className: "field-label" }, el("span", { text: tr("tune.micGain") }), outs.mic_gain), inputs.mic_gain),
    el("div", { className: "btn-row" }, saveBtn),
  );

  openModal(
    el(
      "div",
      { className: "modal-card" },
      el(
        "div",
        { className: "modal-head" },
        el("div", {}, el("h2", { className: "card-title", text: tr("tune.title") }), el("p", { className: "muted", text: tr("tune.desc") })),
        el("button", {
          type: "button",
          className: "btn ghost sm",
          text: tr("common.close"),
          onClick: async () => {
            await closeActive();
            closeModal();
          },
        }),
      ),
      el("div", { className: "btn-row", style: "margin-bottom:0.75rem;" }, connectBtn),
      deviceLine,
      formWrap,
      statusEl,
    ),
    async () => {
      await closeActive();
    },
  );
}

function openAddDeviceModal() {
  let activeTab = "usb";
  const bodyHost = el("div");

  const tabButtons = {
    usb: el("button", { type: "button", className: "tab-btn active", text: tr("provision.tab.usb") }),
    bbpLite: el("button", { type: "button", className: "tab-btn", text: tr("provision.tab.bbpLite") }),
    ble: el("button", { type: "button", className: "tab-btn", text: tr("provision.tab.ble") }),
    softap: el("button", { type: "button", className: "tab-btn", text: tr("provision.tab.softap") }),
  };

  const makeBotSelect = (id) =>
    el(
      "select",
      { id, className: "select" },
      el("option", { value: "", text: tr("devices.defaultBotInherit") }),
      ...state.bots.map((b) => el("option", { value: b.id, text: `${b.display_name} (${b.id})` })),
    );

  const renderTab = () => {
    for (const [k, btn] of Object.entries(tabButtons)) {
      btn.className = `tab-btn ${activeTab === k ? "active" : ""}`;
    }
    bodyHost.replaceChildren();

    if (activeTab === "usb") {
      const nameInput = el("input", {
        id: "prov-usb-name",
        type: "text",
        className: "input",
        placeholder: tr("provision.namePlaceholder"),
      });
      const boardSelect = el(
        "select",
        { id: "prov-usb-board", className: "select" },
        ...(state.boards.length > 0
          ? state.boards.map((b) => el("option", { value: b.board, text: b.name }))
          : [el("option", { value: "devkit", text: "ESP32 DevKit" })]),
      );
      const botSelect = makeBotSelect("prov-usb-bot");
      const ssidInput = el("input", {
        id: "prov-wifi-ssid",
        type: "text",
        className: "input",
        autocomplete: "off",
        placeholder: tr("provision.wifiSsidPlaceholder"),
      });
      const passInput = el("input", {
        id: "prov-wifi-pass",
        type: "password",
        className: "input",
        autocomplete: "off",
        placeholder: tr("provision.wifiPassPlaceholder"),
      });
      const autoConnCheck = el("input", { type: "checkbox", checked: true });
      const progressBox = el("div", { className: "step-log", hidden: true });
      const statusEl = el("p", { className: "status-line", hidden: true });
      const actionBtn = el("button", {
        type: "button",
        className: "btn",
        text: tr("provision.usbActionBtn"),
      });

      const appendStep = (line) => {
        progressBox.hidden = false;
        progressBox.appendChild(el("div", { text: line }));
      };

      actionBtn.addEventListener("click", async () => {
        statusEl.hidden = true;
        progressBox.replaceChildren();
        progressBox.hidden = true;

        if (!navigator.serial?.requestPort) {
          statusEl.hidden = false;
          statusEl.className = "status-line error";
          statusEl.textContent = tr("provision.usbNoSerial");
          return;
        }
        const wifiSsid = ssidInput.value;
        const wifiPassword = passInput.value;
        if (wifiSsid && !validateWifiSsid(wifiSsid)) {
          statusEl.hidden = false;
          statusEl.className = "status-line error";
          statusEl.textContent = tr("provision.wifiInvalidSsid");
          return;
        }
        if (wifiPassword && !validateWifiPassword(wifiPassword)) {
          statusEl.hidden = false;
          statusEl.className = "status-line error";
          statusEl.textContent = tr("provision.wifiInvalidPass");
          return;
        }

        const displayName = nameInput.value.trim() || boardSelect.options[boardSelect.selectedIndex]?.text || "BotBod Device";
        const selectedBoard = state.boards.find((b) => b.board === boardSelect.value);
        actionBtn.disabled = true;
        actionBtn.textContent = tr("provision.usbBusy");
        try {
          appendStep(tr("provision.usbStep2"));
          const filters = parseUsbFilters(selectedBoard);
          let port;
          try {
            port = await navigator.serial.requestPort(filters.length ? { filters } : {});
          } catch {
            statusEl.hidden = false;
            statusEl.className = "status-line warn";
            statusEl.textContent = tr("provision.usbCancelled");
            return;
          }

          // 优先读取设备串口 @status 中的真实 node_id，防止与中枢铸造的 bbsdk_ 绑定设备标识错位导致 401
          const probed = await probeSerialStatus(port, { timeoutMs: 2500 }).catch(() => null);
          const probedNodeId =
            probed && typeof probed.node_id === "string" && validateDeviceId(probed.node_id.trim())
              ? probed.node_id.trim()
              : "";

          appendStep(tr("provision.usbStep1"));
          const prov = await api.provisionDevice({
            device_id: probedNodeId || undefined,
            device_name: displayName,
            board_id: boardSelect.value,
            default_bot_id: botSelect.value || undefined,
            mode: "usb_serial",
          });
          const token = prov.sdk_token || prov.token || prov.device_token;
          const hubUrl = prov.hub_url || state.overview.publicBaseUrl || window.location.origin;
          const boundDeviceId =
            (typeof prov.device_id === "string" && validateDeviceId(prov.device_id.trim())
              ? prov.device_id.trim()
              : probedNodeId) || "";

          appendStep(tr("provision.usbStep3"));
          await sendProvisioning(port, {
            deviceId: boundDeviceId,
            hubUrl: validateHubUrl(hubUrl) ? hubUrl : "",
            token,
            wifiSsid,
            wifiPassword,
            autoConnectWifi: autoConnCheck.checked && Boolean(wifiSsid),
          });
          passInput.value = "";
          statusEl.hidden = false;
          statusEl.className = "status-line ok";
          statusEl.textContent = tr("provision.usbDone", { name: displayName });
          showToast(tr("provision.usbDone", { name: displayName }), "ok");
          await refreshAllData({ silent: true });
          renderAll();
        } catch (err) {
          statusEl.hidden = false;
          statusEl.className = "status-line error";
          statusEl.textContent = err.message;
        } finally {
          actionBtn.disabled = false;
          actionBtn.textContent = tr("provision.usbActionBtn");
        }
      });

      bodyHost.append(
        el("div", { className: "field" }, el("label", { className: "field-label", for: "prov-usb-name", text: tr("provision.nameLabel") }), nameInput),
        el("div", { className: "field" }, el("label", { className: "field-label", for: "prov-usb-board", text: tr("provision.boardLabel") }), boardSelect),
        el("div", { className: "field" }, el("label", { className: "field-label", for: "prov-usb-bot", text: tr("provision.botLabel") }), botSelect),
        el("div", { className: "field" }, el("label", { className: "field-label", for: "prov-wifi-ssid", text: tr("provision.wifiSsidLabel") }), ssidInput),
        el("div", { className: "field" }, el("label", { className: "field-label", for: "prov-wifi-pass", text: tr("provision.wifiPassLabel") }), passInput),
        el("div", { className: "field" }, el("label", { className: "switch-label" }, autoConnCheck, el("span", { text: tr("provision.autoConnectLabel") }))),
        el("div", { className: "btn-row" }, actionBtn),
        progressBox,
        statusEl,
        el("div", { className: "sidebar-divider", style: "margin: 1rem 0;" }),
        el("p", { className: "muted", style: "margin:0 0 0.6rem;", text: tr("provision.usbFooterHint") }),
        el(
          "div",
          { className: "btn-row" },
          el("a", { className: "btn secondary sm", href: "./index.html", text: tr("devices.flasherBtn") }),
          el("button", {
            type: "button",
            className: "btn ghost sm",
            text: tr("devices.serialTuneBtn"),
            onClick: () => openSerialTuneModal(),
          }),
        ),
      );
    } else if (activeTab === "bbpLite") {
      const nameInput = el("input", {
        id: "prov-bbp-name",
        type: "text",
        className: "input",
        placeholder: tr("provision.namePlaceholder"),
      });
      const deviceIdInput = el("input", {
        id: "prov-bbp-device-id",
        type: "text",
        className: "input",
        placeholder: tr("provision.bbpLiteDeviceIdPlaceholder"),
      });
      const botSelect = makeBotSelect("prov-bbp-bot");
      const resultHost = el("div");
      const statusEl = el("p", { className: "status-line", hidden: true });
      const genBtn = el("button", {
        type: "button",
        className: "btn",
        text: tr("provision.bbpLiteBtn"),
        onClick: async () => {
          genBtn.disabled = true;
          statusEl.hidden = true;
          try {
            const res = await api.provisionDevice({
              device_name: nameInput.value.trim() || "BBP-Lite Device",
              device_id: deviceIdInput.value.trim() || undefined,
              default_bot_id: botSelect.value || undefined,
              mode: "bbp_lite",
            });
            const wsUrl =
              res.bbp_lite_ws_url ||
              res.ws_url ||
              `${(state.overview.publicBaseUrl || window.location.origin).replace(/^http/i, "ws")}/ws/bbp-lite/v1`;
            const boundDeviceId = res.device_id || "";
            const token = res.bbp_lite_token || res.device_token || res.token || "";
            const copyWsBtn = el("button", {
              type: "button",
              className: "btn sm",
              text: tr("common.copy"),
              onClick: () => copyText(wsUrl, copyWsBtn),
            });
            const copyIdBtn = el("button", {
              type: "button",
              className: "btn secondary sm",
              text: tr("common.copy"),
              onClick: () => copyText(boundDeviceId, copyIdBtn),
            });
            const copyTokenBtn = el("button", {
              type: "button",
              className: "btn secondary sm",
              text: tr("common.copy"),
              onClick: () => copyText(token, copyTokenBtn),
            });
            resultHost.replaceChildren(
              el("div", { className: "field", style: "margin-top:0.85rem;" }, el("span", { className: "field-label", text: tr("provision.bbpLiteWsLabel") }), el("div", { className: "copy-box" }, el("code", { text: wsUrl }), copyWsBtn)),
              el("div", { className: "field" }, el("span", { className: "field-label", text: tr("provision.bbpLiteBoundIdLabel") }), el("div", { className: "copy-box" }, el("code", { text: boundDeviceId }), copyIdBtn)),
              el("div", { className: "field" }, el("span", { className: "field-label", text: tr("provision.bbpLiteTokenLabel") }), el("div", { className: "copy-box" }, el("code", { text: token }), copyTokenBtn)),
              el("p", { className: "muted", text: tr("provision.bbpLiteSteps") }),
            );
            await refreshAllData({ silent: true });
            renderAll();
          } catch (err) {
            statusEl.hidden = false;
            statusEl.className = "status-line error";
            statusEl.textContent = tr("common.requestFailed", { error: err.message });
          } finally {
            genBtn.disabled = false;
          }
        },
      });
      bodyHost.append(
        el("p", { className: "muted", text: tr("provision.bbpLiteDesc") }),
        el("div", { className: "field" }, el("label", { className: "field-label", for: "prov-bbp-name", text: tr("provision.nameLabel") }), nameInput),
        el("div", { className: "field" }, el("label", { className: "field-label", for: "prov-bbp-device-id", text: tr("provision.bbpLiteDeviceIdLabel") }), deviceIdInput),
        el("div", { className: "field" }, el("label", { className: "field-label", for: "prov-bbp-bot", text: tr("provision.botLabel") }), botSelect),
        el("div", { className: "btn-row" }, genBtn),
        resultHost,
        statusEl,
      );
    } else if (activeTab === "ble") {
      const nameInput = el("input", {
        id: "prov-ble-name",
        type: "text",
        className: "input",
        placeholder: tr("provision.namePlaceholder"),
      });
      const botSelect = makeBotSelect("prov-ble-bot");
      const resultHost = el("div");
      const statusEl = el("p", { className: "status-line", hidden: true });
      const genBtn = el("button", {
        type: "button",
        className: "btn",
        text: tr("provision.bleBtn"),
        onClick: async () => {
          genBtn.disabled = true;
          statusEl.hidden = true;
          try {
            const res = await api.provisionDevice({
              device_name: nameInput.value.trim() || "BLE Pendant",
              default_bot_id: botSelect.value || undefined,
              mode: "ble_companion",
            });
            const code = res.pairing_code || res.short_code || (res.sdk_token ? res.sdk_token.slice(-6).toUpperCase() : "000000");
            const qrPayload =
              res.ble_pairing_qr_payload ||
              res.qr_payload ||
              JSON.stringify({
                v: 1,
                hub_url: state.overview.publicBaseUrl || window.location.origin,
                device_id: res.device_id || res.node_id || "",
                pair_token: res.sdk_token || code,
              });
            const copyQrBtn = el("button", {
              type: "button",
              className: "btn sm",
              text: tr("common.copy"),
              onClick: () => copyText(qrPayload, copyQrBtn),
            });
            resultHost.replaceChildren(
              el(
                "div",
                { className: "qr-preview" },
                el("span", { className: "endpoint-label", text: tr("provision.bleCodeLabel") }),
                el("div", { className: "qr-code-big", text: code }),
                renderPayloadMatrixCanvas(qrPayload),
              ),
              el("div", { className: "field" }, el("span", { className: "field-label", text: tr("provision.bleQrLabel") }), el("div", { className: "copy-box" }, el("code", { text: qrPayload }), copyQrBtn)),
              el(
                "div",
                { className: "step-log" },
                el("strong", { text: tr("provision.bleStepsTitle") }),
                el("div", { text: tr("provision.bleStep1") }),
                el("div", { text: tr("provision.bleStep2") }),
                el("div", { text: tr("provision.bleStep3") }),
              ),
            );
            await refreshAllData({ silent: true });
            renderAll();
          } catch (err) {
            statusEl.hidden = false;
            statusEl.className = "status-line error";
            statusEl.textContent = tr("common.requestFailed", { error: err.message });
          } finally {
            genBtn.disabled = false;
          }
        },
      });
      bodyHost.append(
        el("p", { className: "muted", text: tr("provision.bleDesc") }),
        el("div", { className: "field" }, el("label", { className: "field-label", for: "prov-ble-name", text: tr("provision.nameLabel") }), nameInput),
        el("div", { className: "field" }, el("label", { className: "field-label", for: "prov-ble-bot", text: tr("provision.botLabel") }), botSelect),
        el("div", { className: "btn-row" }, genBtn),
        resultHost,
        statusEl,
      );
    } else {
      const nameInput = el("input", {
        id: "prov-softap-name",
        type: "text",
        className: "input",
        placeholder: tr("provision.namePlaceholder"),
      });
      const deviceIdInput = el("input", {
        id: "prov-softap-device-id",
        type: "text",
        className: "input mono",
        placeholder: tr("provision.bbpLiteDeviceIdPlaceholder"),
      });
      const botSelect = makeBotSelect("prov-softap-bot");
      const resultHost = el("div");
      const statusEl = el("p", { className: "status-line", hidden: true });
      const genBtn = el("button", {
        type: "button",
        className: "btn",
        text: tr("provision.softapBtn"),
        onClick: async () => {
          genBtn.disabled = true;
          statusEl.hidden = true;
          try {
            const res = await api.provisionDevice({
              device_name: nameInput.value.trim() || "BotBod Wi-Fi Device",
              device_id: deviceIdInput.value.trim() || undefined,
              default_bot_id: botSelect.value || undefined,
              mode: "wifi_softap",
            });
            const hotspot = `${res.ap_ssid_prefix || "BotBod-Setup-"}XXXX`;
            const portalUrl = res.portal_url || "http://192.168.4.1";
            const mdnsUrl = res.mdns_url || "http://botbod.local:8080";
            const boundDeviceId = res.device_id || "";
            const token = res.sdk_token || "";
            const copyPortalBtn = el("button", {
              type: "button",
              className: "btn ghost sm",
              text: tr("common.copy"),
              onClick: () => copyText(portalUrl, copyPortalBtn),
            });
            const copyMdnsBtn = el("button", {
              type: "button",
              className: "btn ghost sm",
              text: tr("common.copy"),
              onClick: () => copyText(mdnsUrl, copyMdnsBtn),
            });
            const copyDevIdBtn = el("button", {
              type: "button",
              className: "btn secondary sm",
              text: tr("common.copy"),
              onClick: () => copyText(boundDeviceId, copyDevIdBtn),
            });
            const copyTokBtn = el("button", {
              type: "button",
              className: "btn sm",
              text: tr("common.copy"),
              onClick: () => copyText(token, copyTokBtn),
            });
            resultHost.replaceChildren(
              el("div", { className: "field", style: "margin-top:0.85rem;" }, el("span", { className: "field-label", text: tr("provision.softapHotspotLabel") }), el("code", { text: hotspot })),
              el("div", { className: "field" }, el("span", { className: "field-label", text: tr("provision.softapPortalLabel") }), el("div", { className: "copy-box" }, el("code", { text: portalUrl }), copyPortalBtn)),
              el("div", { className: "field" }, el("span", { className: "field-label", text: tr("provision.softapMdnsLabel") }), el("div", { className: "copy-box" }, el("code", { text: mdnsUrl }), copyMdnsBtn)),
              el("div", { className: "field" }, el("span", { className: "field-label", text: tr("provision.softapDeviceIdLabel") }), el("div", { className: "copy-box" }, el("code", { text: boundDeviceId }), copyDevIdBtn)),
              el("div", { className: "field" }, el("span", { className: "field-label", text: tr("provision.softapTokenLabel") }), el("div", { className: "copy-box" }, el("code", { text: token }), copyTokBtn)),
              el(
                "div",
                { className: "step-log" },
                el("strong", { text: tr("provision.softapStepsTitle") }),
                el("div", { text: tr("provision.softapStep1") }),
                el("div", { text: tr("provision.softapStep2") }),
                el("div", { text: tr("provision.softapStep3") }),
              ),
            );
            await refreshAllData({ silent: true });
            renderAll();
          } catch (err) {
            statusEl.hidden = false;
            statusEl.className = "status-line error";
            statusEl.textContent = tr("common.requestFailed", { error: err.message });
          } finally {
            genBtn.disabled = false;
          }
        },
      });
      bodyHost.append(
        el("p", { className: "muted", text: tr("provision.softapDesc") }),
        el("div", { className: "field" }, el("label", { className: "field-label", for: "prov-softap-name", text: tr("provision.nameLabel") }), nameInput),
        el("div", { className: "field" }, el("label", { className: "field-label", for: "prov-softap-device-id", text: tr("provision.bbpLiteDeviceIdLabel") }), deviceIdInput),
        el("div", { className: "field" }, el("label", { className: "field-label", for: "prov-softap-bot", text: tr("provision.botLabel") }), botSelect),
        el("div", { className: "btn-row" }, genBtn),
        resultHost,
        statusEl,
      );
    }
  };

  for (const [key, btn] of Object.entries(tabButtons)) {
    btn.addEventListener("click", () => {
      activeTab = key;
      renderTab();
    });
  }
  renderTab();

  openModal(
    el(
      "div",
      { className: "modal-card" },
      el(
        "div",
        { className: "modal-head" },
        el("div", {}, el("h2", { className: "card-title", text: tr("provision.title") }), el("p", { className: "muted", text: tr("provision.subtitle") })),
        el("button", { type: "button", className: "btn ghost sm", text: tr("common.close"), onClick: closeModal }),
      ),
      el("div", { className: "tab-strip four-col" }, tabButtons.usb, tabButtons.bbpLite, tabButtons.ble, tabButtons.softap),
      bodyHost,
    ),
  );
}

function openUnbindConfirmModal(device) {
  const confirmBtn = el("button", {
    type: "button",
    className: "btn danger",
    text: tr("devices.unbindBtn"),
    onClick: async () => {
      confirmBtn.disabled = true;
      try {
        await api.deleteDevice(device.node_id);
        closeModal();
        showToast(tr("devices.unbound", { name: device.display_name }), "ok");
        await refreshAllData();
      } catch (err) {
        showToast(tr("common.requestFailed", { error: err.message }), "error");
        confirmBtn.disabled = false;
      }
    },
  });
  openModal(
    el(
      "div",
      { className: "modal-card", style: "max-width: 28rem;" },
      el("h2", { className: "card-title", text: tr("devices.unbindBtn") }),
      el("p", { className: "muted", text: tr("devices.unbindConfirm", { name: device.display_name }) }),
      el(
        "div",
        { className: "btn-row", style: "margin-top: 1rem;" },
        el("button", { type: "button", className: "btn secondary", text: tr("common.cancel"), onClick: closeModal }),
        confirmBtn,
      ),
    ),
  );
}

function buildDeviceCard(device) {
  const channelKey = `devices.channel.${device.channel}`;
  const channelLabel = tr(channelKey) === channelKey ? device.channel : tr(channelKey);

  const botSelect = el(
    "select",
    { className: "select" },
    el("option", { value: "", text: tr("devices.defaultBotInherit") }),
    ...state.bots.map((b) => el("option", { value: b.id, text: `${b.display_name} (${b.id})` })),
  );
  botSelect.value = device.default_bot_id || "";

  const cameraCheckbox = el("input", { type: "checkbox", checked: device.camera_authorized });
  const dndCheckbox = el("input", { type: "checkbox", checked: device.dnd_active });

  const savePatch = async (patch) => {
    try {
      await api.updateDevice(device.node_id, patch);
      showToast(tr("devices.updated", { name: device.display_name }), "ok");
      await refreshAllData();
    } catch (err) {
      showToast(tr("common.requestFailed", { error: err.message }), "error");
      renderAll();
    }
  };

  botSelect.addEventListener("change", () => {
    if (botSelect.value) savePatch({ active_bot_id: botSelect.value });
  });
  cameraCheckbox.addEventListener("change", () => savePatch({ camera_authorized: cameraCheckbox.checked }));
  dndCheckbox.addEventListener("change", () => savePatch({ dnd_enabled: dndCheckbox.checked }));

  return el(
    "article",
    { className: "glass-card device-card" },
    el(
      "div",
      { className: "card-head" },
      el(
        "div",
        {},
        el("h2", { className: "card-title", text: device.display_name }),
        el(
          "div",
          { className: "card-meta" },
          el("span", {
            className: `tag ${device.online ? "ok" : device.pending_activation ? "warn" : ""}`,
            text: tr(
              device.online
                ? "common.online"
                : device.pending_activation
                  ? "common.pendingActivation"
                  : "common.offline",
            ),
          }),
          el("span", { className: "tag accent", text: channelLabel }),
          el("span", { className: "tag", text: device.node_id }),
          !device.pending_activation
            ? el("span", { className: "tag", text: `${tr("devices.firmware")}: ${device.firmware_version}` })
            : null,
          device.battery_pct !== undefined && device.battery_pct !== null
            ? el("span", { className: "tag", text: `${tr("devices.battery")}: ${device.battery_pct}%` })
            : null,
        ),
      ),
      el("button", {
        type: "button",
        className: "btn danger sm",
        text: tr("devices.unbindBtn"),
        onClick: () => openUnbindConfirmModal(device),
      }),
    ),
    el("div", { className: "field", style: "margin-bottom:0.2rem;" }, el("span", { className: "field-label", text: tr("devices.defaultBot") }), botSelect),
    el(
      "div",
      { className: "switch-row" },
      el("label", { className: "switch-label" }, cameraCheckbox, el("span", { text: tr("devices.cameraAuth") })),
    ),
    el(
      "div",
      { className: "switch-row" },
      el("label", { className: "switch-label" }, dndCheckbox, el("span", { text: tr("devices.dndSwitch") })),
    ),
  );
}

function renderDevicesPage() {
  const wrap = el("div", { className: "main-pane" });
  wrap.appendChild(
    el(
      "div",
      { className: "section-head" },
      el("div", {}, el("h1", { className: "section-title", text: tr("devices.title") }), el("p", { className: "section-sub", text: tr("devices.subtitle") })),
      el(
        "div",
        { className: "btn-row" },
        el("button", { type: "button", className: "btn secondary sm", text: tr("devices.serialTuneBtn"), onClick: () => openSerialTuneModal() }),
        el("a", { className: "btn ghost sm", href: "./index.html", text: tr("devices.flasherBtn") }),
        el("button", { type: "button", className: "btn", text: tr("devices.addBtn"), onClick: () => openAddDeviceModal() }),
      ),
    ),
  );

  if (state.devices.length === 0) {
    wrap.appendChild(
      el(
        "section",
        { className: "glass-card empty-box" },
        el("h2", { className: "card-title", text: tr("devices.emptyTitle") }),
        el("p", { className: "muted", text: tr("devices.emptyDesc") }),
        el("button", { type: "button", className: "btn", text: tr("devices.addBtn"), onClick: () => openAddDeviceModal() }),
      ),
    );
  } else {
    wrap.appendChild(el("div", { className: "card-grid" }, ...state.devices.map(buildDeviceCard)));
  }
  return wrap;
}

// ---------- 页面 3.5：开源语音引擎切换与一键真机试听 ----------
function renderVoicePage() {
  const wrap = el("div", { className: "main-pane" });
  const m = state.media || {};
  const caps = m.capabilities && typeof m.capabilities === "object" ? m.capabilities : {};
  const onlineDevices =
    Array.isArray(m.online_devices) && m.online_devices.length > 0
      ? m.online_devices
      : state.devices.filter((d) => d.online);

  wrap.appendChild(
    el(
      "div",
      { className: "section-head" },
      el("div", {}, el("h1", { className: "section-title", text: tr("voice.title") }), el("p", { className: "section-sub", text: tr("voice.subtitle") })),
    ),
  );

  const cloudProviders = new Set(["gemini", "aliyun-bailian", "openai", "xai"]);
  const sttOptions = [
    "gemini",
    "aliyun-bailian",
    "openai",
    "xai",
    "faster-whisper",
    "openai-compatible",
    "deterministic-local",
    "http-legacy",
  ];
  const ttsOptions = [
    "gemini",
    "aliyun-bailian",
    "openai",
    "xai",
    "edge-tts",
    "system-local",
    "piper",
    "openai-compatible",
    "deterministic-local",
    "http-legacy",
  ];
  const cloudPresets =
    m.cloud_presets && typeof m.cloud_presets === "object"
      ? m.cloud_presets
      : {
          gemini: {
            stt_engine: "gemini",
            tts_engine: "gemini",
            stt_api_base: "https://generativelanguage.googleapis.com/v1beta",
            tts_api_base: "https://generativelanguage.googleapis.com/v1beta",
            stt_model: "gemini-3.5-transcribe",
            tts_model: "gemini-3.8-flash-lite-tts",
            tts_voice: "Kore",
            voices: ["Kore", "Puck", "Charon", "Aoede", "Fenrir"],
          },
          "aliyun-bailian": {
            stt_engine: "aliyun-bailian",
            tts_engine: "aliyun-bailian",
            stt_api_base: "https://dashscope.aliyuncs.com/api/v1",
            tts_api_base: "https://dashscope.aliyuncs.com/api/v1",
            stt_model: "qwen-audio-3.1-asr-flash-message",
            tts_model: "qwen-audio-3.1-tts-flash",
            tts_voice: "longanhuan_v3.1",
            voices: ["longanhuan_v3.1", "longxiaochun_v3.1", "Cherry", "Ethan"],
          },
          openai: {
            stt_engine: "openai",
            tts_engine: "openai",
            stt_api_base: "https://api.openai.com/v1",
            tts_api_base: "https://api.openai.com/v1",
            stt_model: "gpt-transcribe",
            tts_model: "gpt-4o-mini-tts",
            tts_voice: "marin",
            voices: ["marin", "cedar", "coral", "alloy", "nova", "sage"],
          },
          xai: {
            stt_engine: "xai",
            tts_engine: "xai",
            stt_api_base: "https://api.x.ai/v1",
            tts_api_base: "https://api.x.ai/v1",
            stt_model: "grok-voice-transcribe-2.0",
            tts_model: "grok-tts",
            tts_voice: "eve",
            voices: ["eve", "ara", "rex", "sal", "leo"],
          },
        };

  const sharedApiKeyInput = el("input", {
    id: "voice-shared-api-key",
    type: "password",
    className: "input mono",
    autocomplete: "off",
    placeholder: m.api_key_configured ? tr("bots.secretPlaceholderSet") : tr("bots.secretPlaceholderEmpty"),
  });
  const sharedApiKeyBox = el(
    "div",
    { className: "field", style: "margin-top: 0.75rem;" },
    el("label", { className: "field-label", for: "voice-shared-api-key", text: tr("voice.sharedApiKeyLabel") }),
    sharedApiKeyInput,
    el("p", { className: "field-hint", text: tr("voice.sharedApiKeyHint") }),
  );

  const sttSelect = el(
    "select",
    { id: "voice-stt-engine", className: "select" },
    ...sttOptions.map((opt) => el("option", { value: opt, text: opt })),
  );
  sttSelect.value = sttOptions.includes(m.stt_engine) ? m.stt_engine : "faster-whisper";

  const whisperModelSelect = el(
    "select",
    { id: "voice-whisper-model", className: "select" },
    ...["tiny", "base", "small", "medium", "large-v3-turbo"].map((opt) => el("option", { value: opt, text: opt })),
  );
  whisperModelSelect.value = m.whisper_model || "small";

  const whisperDeviceSelect = el(
    "select",
    { id: "voice-whisper-device", className: "select" },
    ...["auto", "cpu", "cuda"].map((opt) => el("option", { value: opt, text: opt })),
  );
  whisperDeviceSelect.value = m.whisper_device || "auto";

  const whisperComputeSelect = el(
    "select",
    { id: "voice-whisper-compute", className: "select" },
    ...["int8", "float16", "float32", "default"].map((opt) => el("option", { value: opt, text: opt })),
  );
  whisperComputeSelect.value = m.whisper_compute_type || "int8";

  const uiLang = language();
  const defaultSttLang = uiLang === "zh-CN" ? "zh" : uiLang === "ja" ? "ja" : "en";
  const defaultEdgeVoice =
    uiLang === "zh-CN"
      ? "zh-CN-XiaoxiaoNeural"
      : uiLang === "ja"
        ? "ja-JP-NanamiNeural"
        : "en-US-AriaNeural";
  const sttLangInput = el("input", {
    id: "voice-stt-lang",
    type: "text",
    className: "input mono",
    value: m.stt_language || defaultSttLang,
    placeholder: "zh / en / ja / auto",
  });
  const sttApiBaseInput = el("input", {
    id: "voice-stt-api-base",
    type: "url",
    className: "input mono",
    value: m.stt_api_base || "",
    placeholder: "http://127.0.0.1:8000/v1",
  });
  const sttModelInput = el("input", {
    id: "voice-stt-model",
    type: "text",
    className: "input mono",
    value: m.stt_model || "whisper-1",
  });
  const sttApiKeyInput = el("input", {
    id: "voice-stt-api-key",
    type: "password",
    className: "input mono",
    autocomplete: "off",
    placeholder: m.stt_api_key_configured ? tr("bots.secretPlaceholderSet") : tr("bots.secretPlaceholderEmpty"),
  });
  const sttLegacyUrlInput = el("input", {
    id: "voice-stt-legacy-url",
    type: "url",
    className: "input mono",
    value: m.stt_url || "",
    placeholder: "http://127.0.0.1:9000/stt/transcribe",
  });

  const ttsSelect = el(
    "select",
    { id: "voice-tts-engine", className: "select" },
    ...ttsOptions.map((opt) => el("option", { value: opt, text: opt })),
  );
  ttsSelect.value = ttsOptions.includes(m.tts_engine) ? m.tts_engine : "edge-tts";

  const ttsVoiceInput = el("input", {
    id: "voice-tts-voice",
    type: "text",
    className: "input mono",
    value: m.tts_voice || m.voice || defaultEdgeVoice,
    placeholder: defaultEdgeVoice,
  });
  const piperPathInput = el("input", {
    id: "voice-piper-path",
    type: "text",
    className: "input mono",
    value: m.piper_model_path || "",
    placeholder: "/models/zh_CN-huayan-medium.onnx",
  });
  const ttsApiBaseInput = el("input", {
    id: "voice-tts-api-base",
    type: "url",
    className: "input mono",
    value: m.tts_api_base || "",
    placeholder: "http://127.0.0.1:8880/v1",
  });
  const ttsModelInput = el("input", {
    id: "voice-tts-model",
    type: "text",
    className: "input mono",
    value: m.tts_model || "tts-1",
  });
  const ttsApiKeyInput = el("input", {
    id: "voice-tts-api-key",
    type: "password",
    className: "input mono",
    autocomplete: "off",
    placeholder: m.tts_api_key_configured ? tr("bots.secretPlaceholderSet") : tr("bots.secretPlaceholderEmpty"),
  });
  const ttsLegacyUrlInput = el("input", {
    id: "voice-tts-legacy-url",
    type: "url",
    className: "input mono",
    value: m.tts_url || "",
    placeholder: "http://127.0.0.1:9000/tts/synthesize",
  });
  const autoTtsCheck = el("input", {
    id: "voice-auto-tts",
    type: "checkbox",
    checked: Boolean(m.auto_tts_on_bot_reply),
  });

  const whisperBox = el(
    "div",
    {},
    el("div", { className: "field" }, el("label", { className: "field-label", for: "voice-whisper-model", text: tr("voice.whisperModelLabel") }), whisperModelSelect),
    el("div", { className: "field" }, el("label", { className: "field-label", for: "voice-whisper-device", text: tr("voice.whisperDeviceLabel") }), whisperDeviceSelect),
    el("div", { className: "field" }, el("label", { className: "field-label", for: "voice-whisper-compute", text: tr("voice.whisperComputeLabel") }), whisperComputeSelect),
    el("div", { className: "field" }, el("label", { className: "field-label", for: "voice-stt-lang", text: tr("voice.sttLangLabel") }), sttLangInput),
  );
  const sttOpenAiBox = el(
    "div",
    {},
    el("div", { className: "field" }, el("label", { className: "field-label", for: "voice-stt-api-base", text: tr("voice.sttApiBaseLabel") }), sttApiBaseInput),
    el("div", { className: "field" }, el("label", { className: "field-label", for: "voice-stt-model", text: tr("voice.sttModelLabel") }), sttModelInput),
    el("div", { className: "field" }, el("label", { className: "field-label", for: "voice-stt-api-key", text: tr("voice.sttApiKeyLabel") }), sttApiKeyInput),
  );
  const sttLegacyBox = el(
    "div",
    { className: "field" },
    el("label", { className: "field-label", for: "voice-stt-legacy-url", text: tr("voice.sttLegacyUrlLabel") }),
    sttLegacyUrlInput,
  );

  const voicePresetChips = el("div", { className: "preset-row" });
  const renderVoicePresetChips = () => {
    voicePresetChips.replaceChildren();
    const curTts = ttsSelect.value;
    const presetVoices =
      cloudPresets[curTts] && Array.isArray(cloudPresets[curTts].voices)
        ? cloudPresets[curTts].voices
        : ["zh-CN-XiaoxiaoNeural", "zh-CN-YunxiNeural", "en-US-AriaNeural", "ja-JP-NanamiNeural"];
    for (const vid of presetVoices) {
      voicePresetChips.appendChild(
        el("button", {
          type: "button",
          className: "btn ghost sm",
          text: vid,
          onClick: () => {
            ttsVoiceInput.value = vid;
          },
        }),
      );
    }
  };
  const piperBox = el(
    "div",
    { className: "field" },
    el("label", { className: "field-label", for: "voice-piper-path", text: tr("voice.piperModelLabel") }),
    piperPathInput,
  );
  const ttsOpenAiBox = el(
    "div",
    {},
    el("div", { className: "field" }, el("label", { className: "field-label", for: "voice-tts-api-base", text: tr("voice.ttsApiBaseLabel") }), ttsApiBaseInput),
    el("div", { className: "field" }, el("label", { className: "field-label", for: "voice-tts-model", text: tr("voice.ttsModelLabel") }), ttsModelInput),
    el("div", { className: "field" }, el("label", { className: "field-label", for: "voice-tts-api-key", text: tr("voice.ttsApiKeyLabel") }), ttsApiKeyInput),
  );
  const ttsLegacyBox = el(
    "div",
    { className: "field" },
    el("label", { className: "field-label", for: "voice-tts-legacy-url", text: tr("voice.ttsLegacyUrlLabel") }),
    ttsLegacyUrlInput,
  );

  const syncEngineVisibility = () => {
    const isSttCloudApi = sttSelect.value === "openai-compatible" || cloudProviders.has(sttSelect.value);
    const isTtsCloudApi = ttsSelect.value === "openai-compatible" || cloudProviders.has(ttsSelect.value);
    sharedApiKeyBox.hidden = !(cloudProviders.has(sttSelect.value) || cloudProviders.has(ttsSelect.value));
    whisperBox.hidden = sttSelect.value !== "faster-whisper";
    sttOpenAiBox.hidden = !isSttCloudApi;
    sttLegacyBox.hidden = sttSelect.value !== "http-legacy";
    piperBox.hidden = ttsSelect.value !== "piper";
    ttsOpenAiBox.hidden = !isTtsCloudApi;
    ttsLegacyBox.hidden = ttsSelect.value !== "http-legacy";
    renderVoicePresetChips();
  };
  sttSelect.addEventListener("change", () => {
    const p = cloudPresets[sttSelect.value];
    if (p) {
      sttApiBaseInput.value = p.stt_api_base || "";
      sttModelInput.value = p.stt_model || "";
    }
    syncEngineVisibility();
  });
  ttsSelect.addEventListener("change", () => {
    const p = cloudPresets[ttsSelect.value];
    if (p) {
      ttsApiBaseInput.value = p.tts_api_base || "";
      ttsModelInput.value = p.tts_model || "";
      if (p.tts_voice) ttsVoiceInput.value = p.tts_voice;
    }
    syncEngineVisibility();
  });
  syncEngineVisibility();

  const applyPreset = (preset) => {
    sttSelect.value = preset.stt;
    ttsSelect.value = preset.tts;
    if (preset.sttApiBase !== undefined) sttApiBaseInput.value = preset.sttApiBase;
    if (preset.sttModel !== undefined) sttModelInput.value = preset.sttModel;
    if (preset.ttsApiBase !== undefined) ttsApiBaseInput.value = preset.ttsApiBase;
    if (preset.ttsModel !== undefined) ttsModelInput.value = preset.ttsModel;
    if (preset.voice) ttsVoiceInput.value = preset.voice;
    if (preset.autoTts !== undefined) autoTtsCheck.checked = preset.autoTts;
    syncEngineVisibility();
  };

  const applyCloudPreset = (providerId) => {
    const p = cloudPresets[providerId];
    if (!p) return;
    applyPreset({
      stt: p.stt_engine || providerId,
      tts: p.tts_engine || providerId,
      sttApiBase: p.stt_api_base || "",
      sttModel: p.stt_model || "",
      ttsApiBase: p.tts_api_base || "",
      ttsModel: p.tts_model || "",
      voice: p.tts_voice || "",
      autoTts: true,
    });
    sharedApiKeyInput.focus();
  };

  const localBackendName = caps.system_local_tts_backend ? ` (${caps.system_local_tts_backend})` : "";
  const capList = [
    { key: "faster-whisper", ok: Boolean(caps.faster_whisper_installed) },
    { key: "edge-tts", ok: Boolean(caps.edge_tts_installed) },
    { key: "ffmpeg", ok: Boolean(caps.ffmpeg_available) },
    {
      key: `system-local${localBackendName}`,
      ok: Boolean(caps.system_tts_available ?? caps.system_local_tts_backend),
    },
  ];

  const saveStatusEl = el("p", { className: "status-line", hidden: true });
  const saveVoiceBtn = el("button", {
    type: "button",
    className: "btn",
    text: tr("voice.saveBtn"),
    onClick: async () => {
      saveVoiceBtn.disabled = true;
      saveVoiceBtn.textContent = tr("common.saving");
      saveStatusEl.hidden = true;
      try {
        const payload = {
          stt_engine: sttSelect.value,
          tts_engine: ttsSelect.value,
          whisper_model: whisperModelSelect.value,
          whisper_device: whisperDeviceSelect.value,
          whisper_compute_type: whisperComputeSelect.value,
          stt_language: sttLangInput.value.trim() || defaultSttLang,
          stt_api_base: sttApiBaseInput.value.trim(),
          stt_model: sttModelInput.value.trim() || "whisper-1",
          stt_url: sttSelect.value === "http-legacy" ? sttLegacyUrlInput.value.trim() : "",
          tts_voice: ttsVoiceInput.value.trim(),
          piper_model_path: piperPathInput.value.trim(),
          tts_api_base: ttsApiBaseInput.value.trim(),
          tts_model: ttsModelInput.value.trim() || "tts-1",
          tts_url: ttsSelect.value === "http-legacy" ? ttsLegacyUrlInput.value.trim() : "",
          auto_tts_on_bot_reply: autoTtsCheck.checked,
        };
        if (sharedApiKeyInput.value.trim()) payload.api_key = sharedApiKeyInput.value.trim();
        if (sttApiKeyInput.value.trim()) payload.stt_api_key = sttApiKeyInput.value.trim();
        if (ttsApiKeyInput.value.trim()) payload.tts_api_key = ttsApiKeyInput.value.trim();
        const res = await api.updateMedia(payload);
        if (res?.media) state.media = res.media;
        sharedApiKeyInput.value = "";
        sttApiKeyInput.value = "";
        ttsApiKeyInput.value = "";
        showToast(tr("voice.savedOk"), "ok");
        await refreshAllData();
      } catch (err) {
        saveStatusEl.hidden = false;
        saveStatusEl.className = "status-line error";
        saveStatusEl.textContent = tr("common.requestFailed", { error: err.message });
      } finally {
        saveVoiceBtn.disabled = false;
        saveVoiceBtn.textContent = tr("voice.saveBtn");
      }
    },
  });

  const configCard = el(
    "section",
    { className: "glass-card" },
    el("span", { className: "field-label", text: tr("voice.presetsTitle") }),
    el(
      "div",
      { className: "preset-row" },
      el("button", { type: "button", className: "btn sm", text: tr("voice.preset.gemini"), onClick: () => applyCloudPreset("gemini") }),
      el("button", { type: "button", className: "btn sm", text: tr("voice.preset.bailian"), onClick: () => applyCloudPreset("aliyun-bailian") }),
      el("button", { type: "button", className: "btn sm", text: tr("voice.preset.openaiCloud"), onClick: () => applyCloudPreset("openai") }),
      el("button", { type: "button", className: "btn sm", text: tr("voice.preset.xai"), onClick: () => applyCloudPreset("xai") }),
      el("button", { type: "button", className: "btn secondary sm", text: tr("voice.preset.recommended"), onClick: () => applyPreset({ stt: "faster-whisper", tts: "edge-tts", voice: defaultEdgeVoice, autoTts: true }) }),
      el("button", { type: "button", className: "btn secondary sm", text: tr("voice.preset.offline"), onClick: () => applyPreset({ stt: "faster-whisper", tts: "system-local", autoTts: true }) }),
      el("button", { type: "button", className: "btn secondary sm", text: tr("voice.preset.openai"), onClick: () => applyPreset({ stt: "openai-compatible", tts: "openai-compatible", autoTts: true }) }),
      el("button", { type: "button", className: "btn ghost sm", text: tr("voice.preset.stub"), onClick: () => applyPreset({ stt: "deterministic-local", tts: "deterministic-local", autoTts: true }) }),
    ),
    sharedApiKeyBox,
    el("span", { className: "field-label", text: tr("voice.capsTitle") }),
    el(
      "div",
      { className: "cap-row" },
      ...capList.map((c) =>
        el("span", {
          className: `tag ${c.ok ? "ok" : "warn"}`,
          text: `${c.key}: ${c.ok ? tr("voice.capReady") : tr("voice.capMissing")}`,
        }),
      ),
    ),
    el("div", { className: "sidebar-divider", style: "margin: 1rem 0;" }),
    el(
      "div",
      { className: "voice-grid" },
      el(
        "div",
        {},
        el("h2", { className: "card-title", style: "margin-bottom:0.65rem;", text: tr("voice.sttSection") }),
        el("div", { className: "field" }, el("label", { className: "field-label", for: "voice-stt-engine", text: tr("voice.sttEngineLabel") }), sttSelect),
        whisperBox,
        sttOpenAiBox,
        sttLegacyBox,
      ),
      el(
        "div",
        {},
        el("h2", { className: "card-title", style: "margin-bottom:0.65rem;", text: tr("voice.ttsSection") }),
        el("div", { className: "field" }, el("label", { className: "field-label", for: "voice-tts-engine", text: tr("voice.ttsEngineLabel") }), ttsSelect),
        el("div", { className: "field" }, el("label", { className: "field-label", for: "voice-tts-voice", text: tr("voice.ttsVoiceLabel") }), ttsVoiceInput, el("p", { className: "field-hint", text: tr("voice.ttsVoicePresets") }), voicePresetChips),
        piperBox,
        ttsOpenAiBox,
        ttsLegacyBox,
      ),
    ),
    el("div", { className: "switch-row", style: "margin: 0.75rem 0;" }, el("label", { className: "switch-label", for: "voice-auto-tts" }, autoTtsCheck, el("span", { text: tr("voice.autoTtsLabel") }))),
    el("div", { className: "btn-row" }, saveVoiceBtn),
    saveStatusEl,
  );

  // 一键试听卡片（网页 + 在线物理硬件）
  const targetSelect = el(
    "select",
    {
      id: "voice-test-target",
      className: "select",
      onChange: () => {
        state.voiceTest.target = targetSelect.value;
        deviceRow.hidden = targetSelect.value === "browser";
      },
    },
    el("option", { value: "browser", text: tr("voice.testTarget.browser") }),
    el("option", { value: "device", text: tr("voice.testTarget.device") }),
    el("option", { value: "both", text: tr("voice.testTarget.both") }),
  );
  targetSelect.value = state.voiceTest.target || (onlineDevices.length > 0 ? "both" : "browser");

  const deviceSelect = el(
    "select",
    {
      id: "voice-test-device",
      className: "select",
      disabled: onlineDevices.length === 0,
      onChange: () => {
        state.voiceTest.nodeId = deviceSelect.value;
      },
    },
    ...(onlineDevices.length > 0
      ? onlineDevices.map((d) =>
          el("option", { value: d.node_id, text: `${d.display_name || d.node_id} (${d.node_id})` }),
        )
      : [el("option", { value: "", text: tr("voice.testNoOnlineDevice") })]),
  );
  if (state.voiceTest.nodeId && onlineDevices.some((d) => d.node_id === state.voiceTest.nodeId)) {
    deviceSelect.value = state.voiceTest.nodeId;
  } else if (onlineDevices.length > 0) {
    deviceSelect.value = onlineDevices[0].node_id;
    state.voiceTest.nodeId = onlineDevices[0].node_id;
  }

  const volLabel = el("span", {
    className: "field-label",
    text: tr("voice.testVolumeLabel", { volume: state.voiceTest.volumePct }),
  });
  const volRange = el("input", {
    type: "range",
    min: "0",
    max: "100",
    step: "5",
    value: String(state.voiceTest.volumePct),
    onInput: () => {
      state.voiceTest.volumePct = Number.parseInt(volRange.value, 10);
      volLabel.textContent = tr("voice.testVolumeLabel", { volume: state.voiceTest.volumePct });
    },
  });
  const deviceRow = el(
    "div",
    { className: "policy-grid", hidden: targetSelect.value === "browser" },
    el("div", { className: "field" }, el("label", { className: "field-label", for: "voice-test-device", text: tr("voice.testDeviceLabel") }), deviceSelect),
    el("div", { className: "field" }, volLabel, volRange),
  );

  const testTextInput = el("textarea", {
    id: "voice-test-text",
    className: "textarea",
    value: state.voiceTest.text || tr("wizard.ttsTextDefault"),
  });
  const audioBox = el("div", { style: "margin: 0.75rem 0;" });
  if (state.voiceTest.audioUrl) {
    audioBox.appendChild(el("audio", { controls: true, src: state.voiceTest.audioUrl }));
  }
  const testStatusEl = el("p", {
    className: `status-line ${state.voiceTest.lastStatus ? state.voiceTest.lastStatus.kind : ""}`,
    hidden: !state.voiceTest.lastStatus,
    text: state.voiceTest.lastStatus?.text || "",
  });

  const runTestBtn = el("button", {
    type: "button",
    className: "btn ok",
    text: tr("voice.testBtn"),
    onClick: async () => {
      runTestBtn.disabled = true;
      runTestBtn.textContent = tr("voice.testing");
      testStatusEl.hidden = true;
      state.voiceTest.text = testTextInput.value.trim() || tr("wizard.ttsTextDefault");
      try {
        const res = await api.testTts({
          text: state.voiceTest.text,
          target: targetSelect.value,
          node_id: targetSelect.value === "browser" ? undefined : deviceSelect.value || undefined,
          voice_id: ttsVoiceInput.value.trim() || undefined,
          volume_pct: state.voiceTest.volumePct,
        });
        let playableUrl = "";
        if (res?.kind === "audio" && res.blob) {
          if (state.voiceTest.audioUrl.startsWith("blob:")) URL.revokeObjectURL(state.voiceTest.audioUrl);
          playableUrl = URL.createObjectURL(res.blob);
        } else if (res?.audio_base64) {
          playableUrl = `data:${res.mime_type || "audio/wav"};base64,${res.audio_base64}`;
        }
        audioBox.replaceChildren();
        if (playableUrl) {
          state.voiceTest.audioUrl = playableUrl;
          const player = el("audio", { controls: true, src: playableUrl });
          audioBox.appendChild(player);
          player.play?.().catch(() => {});
        }
        const okFlag = res?.ok !== false;
        let msgText = res?.detail || tr("wizard.ttsOk");
        if (okFlag && res?.device_delivery?.node_id && targetSelect.value === "device") {
          msgText = tr("voice.testDeviceDone", {
            nodeId: res.device_delivery.node_id,
            volume: res.device_delivery.applied_volume_pct ?? state.voiceTest.volumePct,
          });
        }
        state.voiceTest.lastStatus = { kind: okFlag ? "ok" : "warn", text: msgText };
        testStatusEl.hidden = false;
        testStatusEl.className = `status-line ${okFlag ? "ok" : "warn"}`;
        testStatusEl.textContent = msgText;
      } catch (err) {
        state.voiceTest.lastStatus = { kind: "error", text: tr("wizard.ttsFailed", { error: err.message }) };
        testStatusEl.hidden = false;
        testStatusEl.className = "status-line error";
        testStatusEl.textContent = state.voiceTest.lastStatus.text;
      } finally {
        runTestBtn.disabled = false;
        runTestBtn.textContent = tr("voice.testBtn");
      }
    },
  });

  const testCard = el(
    "section",
    { className: "glass-card" },
    el("h2", { className: "card-title", text: tr("voice.testTitle") }),
    el("p", { className: "muted", text: tr("voice.testDesc") }),
    el("div", { className: "field", style: "max-width: 24rem;" }, el("label", { className: "field-label", for: "voice-test-target", text: tr("voice.testTargetLabel") }), targetSelect),
    deviceRow,
    el("div", { className: "field" }, el("label", { className: "field-label", for: "voice-test-text", text: tr("voice.testTextLabel") }), testTextInput),
    el("div", { className: "btn-row" }, runTestBtn),
    audioBox,
    testStatusEl,
  );

  wrap.append(configCard, testCard);
  return wrap;
}

// ---------- 页面 4：安全主权与防篡改审计 ----------
function renderSecurityPage() {
  const wrap = el("div", { className: "main-pane" });
  wrap.appendChild(
    el(
      "div",
      { className: "section-head" },
      el("div", {}, el("h1", { className: "section-title", text: tr("security.title") }), el("p", { className: "section-sub", text: tr("security.subtitle") })),
    ),
  );

  // 待审批提醒横幅
  if (state.policy.pending_approvals.length > 0) {
    const banner = el(
      "div",
      { className: "alert-banner" },
      el("span", { text: tr("security.pendingBanner", { count: state.policy.pending_approvals.length }) }),
      el(
        "div",
        { className: "btn-row" },
        ...state.policy.pending_approvals.slice(0, 4).map((item) =>
          el("span", { className: "tag warn", text: item.command || item.approval_id || item.id || "pending" }),
        ),
      ),
    );
    wrap.appendChild(banner);
  }

  // 安全策略编辑卡片
  const dndCheck = el("input", { type: "checkbox", checked: state.policy.dnd_enabled });
  const startInput = el("input", { type: "time", className: "input mono", value: state.policy.dnd_start });
  const endInput = el("input", { type: "time", className: "input mono", value: state.policy.dnd_end });
  const timeoutValLabel = el("span", { text: tr("security.approvalTimeout", { seconds: state.policy.approval_timeout_s }) });
  const timeoutRange = el("input", {
    type: "range",
    min: "10",
    max: "300",
    step: "5",
    value: String(state.policy.approval_timeout_s),
    onInput: () => {
      timeoutValLabel.textContent = tr("security.approvalTimeout", { seconds: timeoutRange.value });
    },
  });
  const volValLabel = el("span", { text: tr("security.maxVolume", { volume: state.policy.max_volume_pct }) });
  const volRange = el("input", {
    type: "range",
    min: "0",
    max: "100",
    step: "5",
    value: String(state.policy.max_volume_pct),
    onInput: () => {
      volValLabel.textContent = tr("security.maxVolume", { volume: volRange.value });
    },
  });

  const authorizedSet = new Set(state.policy.camera_authorized_nodes);
  const cameraChecks = [];
  const cameraHost =
    state.devices.length === 0
      ? el("p", { className: "muted", text: tr("security.noDevicesForCamera") })
      : el(
          "div",
          { className: "check-grid" },
          ...state.devices.map((d) => {
            const cb = el("input", {
              type: "checkbox",
              checked: authorizedSet.has(d.node_id) || d.camera_authorized,
            });
            cameraChecks.push({ nodeId: d.node_id, cb });
            return el("label", { className: "check-tile" }, cb, el("span", { text: `${d.display_name} (${d.node_id})` }));
          }),
        );

  const savePolicyBtn = el("button", {
    type: "button",
    className: "btn",
    text: tr("common.save"),
    onClick: async () => {
      savePolicyBtn.disabled = true;
      try {
        const nodes = cameraChecks.filter((c) => c.cb.checked).map((c) => c.nodeId);
        await api.updateSecurityPolicy({
          dnd_enabled: dndCheck.checked,
          quiet_hours: {
            enabled: dndCheck.checked,
            start: startInput.value,
            end: endInput.value,
          },
          approval_timeout_s: Number.parseInt(timeoutRange.value, 10),
          camera_authorized_nodes: nodes,
          require_physical_for_high_risk: state.policy.require_physical_for_high_risk !== false,
        });
        showToast(tr("security.policySaved"), "ok");
        await refreshAllData();
      } catch (err) {
        showToast(tr("common.requestFailed", { error: err.message }), "error");
      } finally {
        savePolicyBtn.disabled = false;
      }
    },
  });

  wrap.appendChild(
    el(
      "section",
      { className: "glass-card" },
      el("h2", { className: "card-title", text: tr("security.policyTitle") }),
      el("div", { style: "height: 0.7rem;" }),
      el(
        "div",
        { className: "policy-grid" },
        el(
          "div",
          {},
          el("div", { className: "field" }, el("label", { className: "switch-label" }, dndCheck, el("span", { text: tr("security.dndEnabled") }))),
          el(
            "div",
            { className: "policy-grid" },
            el("div", { className: "field" }, el("span", { className: "field-label", text: tr("security.dndStart") }), startInput),
            el("div", { className: "field" }, el("span", { className: "field-label", text: tr("security.dndEnd") }), endInput),
          ),
        ),
        el(
          "div",
          {},
          el("div", { className: "field" }, el("div", { className: "field-label" }, timeoutValLabel), timeoutRange),
          el("div", { className: "field" }, el("div", { className: "field-label" }, volValLabel), volRange),
        ),
      ),
      el(
        "div",
        { className: "field" },
        el("span", { className: "field-label", text: tr("security.cameraWhitelist") }),
        el("p", { className: "field-hint", text: tr("security.cameraWhitelistHint") }),
        cameraHost,
      ),
      el("div", { className: "btn-row" }, savePolicyBtn),
    ),
  );

  // 防篡改审计流水卡片
  const verifyResultEl = el("p", {
    className: `status-line ${state.auditVerify ? (state.auditVerify.ok ? "ok" : "error") : ""}`,
    hidden: !state.auditVerify,
    text: state.auditVerify
      ? state.auditVerify.ok
        ? tr("security.verifyOk", { count: state.auditVerify.row_count ?? state.auditEntries.length })
        : tr("security.verifyFail", {
            line: state.auditVerify.fail_line ?? "?",
            reason: state.auditVerify.reason || state.auditVerify.message || tr("common.unknown"),
          })
      : "",
  });

  const verifyBtn = el("button", {
    type: "button",
    className: "btn ok sm",
    text: tr("security.verifyBtn"),
    onClick: async () => {
      verifyBtn.disabled = true;
      verifyBtn.textContent = tr("security.verifying");
      try {
        const res = await api.verifySecurityAudit();
        state.auditVerify = {
          ok: Boolean(res.ok ?? res.passed),
          row_count: res.checked_entries ?? res.row_count ?? state.auditEntries.length,
          fail_line: res.fail_line ?? "?",
          reason: res.detail || res.reason || res.message || "",
        };
      } catch (err) {
        state.auditVerify = { ok: false, fail_line: "?", reason: err.message };
      } finally {
        renderAll();
      }
    },
  });

  const decisionSelect = el(
    "select",
    {
      className: "select",
      "aria-label": tr("security.filterDecision"),
      onChange: () => {
        state.auditFilterDecision = decisionSelect.value;
        renderAll();
      },
    },
    el("option", { value: "", text: tr("security.filterAll") }),
    el("option", { value: "allow", text: tr("security.filterAllow") }),
    el("option", { value: "confirm", text: tr("security.filterConfirm") }),
    el("option", { value: "block", text: tr("security.filterBlock") }),
  );
  decisionSelect.value = state.auditFilterDecision;

  const queryInput = el("input", {
    type: "search",
    className: "input",
    value: state.auditFilterQuery,
    placeholder: tr("security.filterSearch"),
    onInput: () => {
      state.auditFilterQuery = queryInput.value;
      renderAuditRowsInto(tbody);
    },
  });

  const tbody = el("tbody");
  const renderAuditRowsInto = (targetBody) => {
    targetBody.replaceChildren();
    const q = state.auditFilterQuery.trim().toLowerCase();
    const dec = state.auditFilterDecision.trim().toLowerCase();
    const filtered = state.auditEntries.filter((row) => {
      const finalVal = String(row.final || "").toLowerCase();
      if (dec && finalVal !== dec) return false;
      if (!q) return true;
      const hay = `${row.command || ""} ${row.reason || ""} ${JSON.stringify(row.params_summary || "")}`.toLowerCase();
      return hay.includes(q);
    });
    if (filtered.length === 0) {
      targetBody.appendChild(el("tr", {}, el("td", { colspan: "6", className: "muted", text: tr("security.auditEmpty") })));
      return;
    }
    for (const row of filtered) {
      const finalVal = String(row.final || "allow").toLowerCase();
      const tagKind = finalVal === "block" ? "danger" : finalVal === "confirm" ? "warn" : "ok";
      const hashFull = row.hash || row.entry_hash || "";
      const summaryStr =
        typeof row.params_summary === "string" ? row.params_summary : JSON.stringify(row.params_summary || {});
      targetBody.appendChild(
        el(
          "tr",
          {},
          el("td", { className: "mono", text: formatTime(row.ts) }),
          el("td", { className: "mono", text: row.command || "--" }),
          el("td", { className: "mono", text: summaryStr }),
          el("td", {}, el("span", { className: `tag ${tagKind}`, text: finalVal })),
          el("td", { text: row.reason || "" }),
          el("td", { className: "mono", title: hashFull, text: formatShortHash(hashFull) }),
        ),
      );
    }
  };
  renderAuditRowsInto(tbody);

  wrap.appendChild(
    el(
      "section",
      { className: "glass-card" },
      el(
        "div",
        { className: "section-head" },
        el("h2", { className: "card-title", text: tr("security.auditTitle") }),
        el("div", { className: "btn-row" }, verifyBtn),
      ),
      verifyResultEl,
      el("div", { className: "filter-bar", style: "margin-top:0.75rem;" }, decisionSelect, queryInput),
      el(
        "div",
        { className: "table-wrap" },
        el(
          "table",
          { className: "audit-table" },
          el(
            "thead",
            {},
            el(
              "tr",
              {},
              el("th", { text: tr("security.colTime") }),
              el("th", { text: tr("security.colCommand") }),
              el("th", { text: tr("security.colSummary") }),
              el("th", { text: tr("security.colDecision") }),
              el("th", { text: tr("security.colReason") }),
              el("th", { text: tr("security.colHash") }),
            ),
          ),
          tbody,
        ),
      ),
    ),
  );

  return wrap;
}

// ---------- 页面 5：实时对话流与一键健康体检 ----------
function updateWsStatusBadge() {
  const badge = byId("ws-status-pill");
  if (!badge) return;
  const st = state.streamStatus;
  if (st.state === "connected") {
    badge.className = "tag ok";
    badge.textContent = tr("stream.ws.connected");
  } else if (st.state === "reconnecting") {
    badge.className = "tag warn";
    badge.textContent = tr("stream.ws.reconnecting", { attempt: st.attempt || 1 });
  } else if (st.state === "connecting") {
    badge.className = "tag accent";
    badge.textContent = tr("stream.ws.connecting");
  } else {
    badge.className = "tag";
    badge.textContent = tr("stream.ws.disconnected");
  }
}

function renderStreamFeedOnly() {
  const feed = byId("console-chat-feed");
  if (!feed) return;
  feed.replaceChildren();
  const list = state.streamEvents.filter(
    (ev) => !state.streamDeviceFilter || ev.node_id === state.streamDeviceFilter,
  );
  if (list.length === 0) {
    feed.appendChild(el("div", { className: "empty-box", text: tr("stream.empty") }));
    return;
  }
  for (const ev of list) {
    const role = ["user", "route", "bot", "tool", "system"].includes(ev.role) ? ev.role : "system";
    const metaParts = [
      el("span", { className: `tag ${role === "tool" ? "violet" : role === "bot" ? "accent" : ""}`, text: tr(`stream.role.${role}`) }),
      ev.device_name ? el("span", { text: ev.device_name }) : null,
      ev.bot_id ? el("span", { className: "tag", text: ev.bot_id }) : null,
      ev.tool_name ? el("code", { text: ev.tool_name }) : null,
      el("span", { text: formatTime(ev.ts) }),
    ];
    feed.appendChild(
      el(
        "div",
        { className: `chat-item role-${role}` },
        el("div", { className: "chat-meta" }, ...metaParts),
        el("p", { className: "chat-body", text: ev.text || "--" }),
      ),
    );
  }
  feed.scrollTop = feed.scrollHeight;
}

function resolveDiagFixTab(item) {
  const explicit = item.action_tab || item.fix_tab || item.target_page || "";
  if (["wizard", "bots", "devices", "voice", "security", "stream"].includes(explicit)) return explicit;
  const key = String(item.id || item.key || "").toLowerCase();
  if (key.includes("tts") || key.includes("media") || key.includes("voice")) return "voice";
  if (key.includes("tunnel") || key.includes("network") || key.includes("secret")) return "wizard";
  if (key.includes("bot") || key.includes("adapter")) return "bots";
  if (key.includes("device") || key.includes("hardware")) return "devices";
  if (key.includes("audit") || key.includes("security")) return "security";
  return "";
}

function renderStreamPage() {
  const wrap = el("div", { className: "main-pane" });
  wrap.appendChild(
    el(
      "div",
      { className: "section-head" },
      el("div", {}, el("h1", { className: "section-title", text: tr("stream.title") }), el("p", { className: "section-sub", text: tr("stream.subtitle") })),
    ),
  );

  const devSelect = el(
    "select",
    {
      className: "select",
      style: "width:auto; min-width: 150px;",
      onChange: () => {
        state.streamDeviceFilter = devSelect.value;
        renderStreamFeedOnly();
      },
    },
    el("option", { value: "", text: tr("stream.filterDevice") }),
    ...state.devices.map((d) => el("option", { value: d.node_id, text: d.display_name })),
  );
  devSelect.value = state.streamDeviceFilter;

  const wsPill = el("span", { id: "ws-status-pill", className: "tag", text: tr("stream.ws.disconnected") });
  const chatFeed = el("div", { id: "console-chat-feed", className: "chat-feed" });

  const liveCard = el(
    "section",
    { className: "glass-card" },
    el(
      "div",
      { className: "section-head" },
      el("div", { className: "btn-row" }, el("h2", { className: "card-title", text: tr("stream.liveTitle") }), wsPill),
      el(
        "div",
        { className: "btn-row" },
        devSelect,
        el("button", {
          type: "button",
          className: "btn ghost sm",
          text: tr("stream.clearView"),
          onClick: () => {
            state.streamEvents = [];
            renderStreamFeedOnly();
          },
        }),
      ),
    ),
    chatFeed,
  );

  const diagBtn = el("button", {
    type: "button",
    className: "btn sm",
    text: tr("stream.diagBtn"),
    onClick: async () => {
      diagBtn.disabled = true;
      diagBtn.textContent = tr("stream.diagRunning");
      try {
        const res = await api.runDiagnostics();
        const checks = Array.isArray(res) ? res : Array.isArray(res?.checks) ? res.checks : Array.isArray(res?.items) ? res.items : [];
        state.diagnostics = checks;
        state.diagnosticsRan = true;
      } catch (err) {
        showToast(tr("common.requestFailed", { error: err.message }), "error");
      } finally {
        renderAll();
      }
    },
  });

  const okCount = state.diagnostics.filter((c) => c.status === "pass" || c.status === "ok" || c.ok === true).length;
  const warnCount = state.diagnostics.filter((c) => c.status === "warn" || c.status === "warning").length;
  const errCount = state.diagnostics.filter((c) => c.status === "fail" || c.status === "error" || c.ok === false).length;

  const diagBody = state.diagnosticsRan
    ? el(
        "div",
        { className: "diag-list" },
        el("p", { className: "muted", style: "margin:0;", text: tr("stream.diagSummary", { ok: okCount, warn: warnCount, error: errCount }) }),
        ...state.diagnostics.map((item) => {
          const st =
            item.status === "fail" || item.status === "error" || item.ok === false
              ? "error"
              : item.status === "warn" || item.status === "warning"
                ? "warn"
                : "ok";
          const fixTab = st !== "ok" ? resolveDiagFixTab(item) : "";
          return el(
            "div",
            { className: "diag-item" },
            el(
              "div",
              { className: "diag-head" },
              el("strong", { text: item.name || item.title || item.id }),
              el("span", { className: `tag ${st === "error" ? "danger" : st}`, text: tr(`stream.diag.${st}`) }),
            ),
            el("span", { className: "muted", text: item.summary || item.message || item.detail || "" }),
            fixTab
              ? el(
                  "div",
                  { className: "btn-row" },
                  el("button", {
                    type: "button",
                    className: "btn ghost sm",
                    text: tr("stream.diagFix"),
                    onClick: () => {
                      if (fixTab === "wizard") {
                        state.wizardStep = String(item.id || "").includes("tts") ? 3 : 2;
                      }
                      navigateTo(fixTab);
                    },
                  }),
                )
              : null,
          );
        }),
      )
    : el("div", { className: "empty-box", text: tr("stream.diagEmpty") });

  const diagCard = el(
    "section",
    { className: "glass-card" },
    el("div", { className: "section-head" }, el("h2", { className: "card-title", text: tr("stream.diagTitle") }), diagBtn),
    diagBody,
  );

  wrap.appendChild(el("div", { className: "stream-layout" }, liveCard, diagCard));
  queueMicrotask(() => {
    updateWsStatusBadge();
    renderStreamFeedOnly();
  });
  return wrap;
}

// ---------- 模态框与主渲染调度 ----------
let modalCleanup = null;

function openModal(contentNode, onClose = null) {
  const root = byId("modal-root");
  if (!root) return;
  modalCleanup = onClose;
  root.replaceChildren(contentNode);
  root.hidden = false;
}

function closeModal() {
  const root = byId("modal-root");
  if (!root || root.hidden) return;
  const cleanup = modalCleanup;
  modalCleanup = null;
  root.hidden = true;
  root.replaceChildren();
  if (typeof cleanup === "function") cleanup();
}

function navigateTo(page) {
  state.activePage = page;
  renderAll();
}

function renderAll() {
  translateConsole(document);
  renderTopbar();

  const boot = byId("boot-screen");
  const authScreen = byId("auth-screen");
  const shell = byId("console-shell");
  const main = byId("console-main");

  boot.hidden = true;

  if (!state.auth.initialized) {
    shell.hidden = true;
    authScreen.hidden = false;
    authScreen.replaceChildren(renderWizardPage(true));
    return;
  }

  if (!state.auth.authenticated) {
    shell.hidden = true;
    authScreen.hidden = false;
    renderAuthScreen();
    return;
  }

  authScreen.hidden = true;
  shell.hidden = false;

  for (const btn of document.querySelectorAll("#console-nav [data-page]")) {
    btn.classList.toggle("active", btn.dataset.page === state.activePage);
  }

  if (state.activePage === "wizard") main.replaceChildren(renderWizardPage(false));
  else if (state.activePage === "bots") main.replaceChildren(renderBotsPage());
  else if (state.activePage === "devices") main.replaceChildren(renderDevicesPage());
  else if (state.activePage === "voice") main.replaceChildren(renderVoicePage());
  else if (state.activePage === "security") main.replaceChildren(renderSecurityPage());
  else main.replaceChildren(renderStreamPage());
}

// ---------- 顶部全局事件与启动流程 ----------
function bindGlobalControls() {
  for (const btn of document.querySelectorAll("[data-console-lang]")) {
    btn.addEventListener("click", () => {
      setLanguage(btn.dataset.consoleLang, {
        storage: KNOWN_STORAGE,
        history: window.history,
        location: window.location,
      });
      const activeLang = language();
      setFlasherLanguage(activeLang);
      streamClient.setLang(activeLang);
      state.onboarding.bundle = null;
      renderAll();
      if (state.auth.authenticated) {
        void refreshAllData();
      }
    });
  }

  for (const btn of document.querySelectorAll("#console-nav [data-page]")) {
    btn.addEventListener("click", () => navigateTo(btn.dataset.page));
  }

  byId("pill-health")?.addEventListener("click", () => navigateTo("stream"));
  byId("pill-devices")?.addEventListener("click", () => navigateTo("devices"));
  byId("pill-callback")?.addEventListener("click", () => {
    if (state.overview.publicBaseUrl) {
      copyText(state.overview.publicBaseUrl);
    } else {
      state.wizardStep = 2;
      navigateTo("wizard");
    }
  });

  byId("pill-dnd")?.addEventListener("click", async () => {
    const next = !state.overview.dndEnabled;
    try {
      await api.updateSecurityPolicy({ dnd_enabled: next });
      state.overview.dndEnabled = next;
      state.policy.dnd_enabled = next;
      renderTopbar();
      if (state.activePage === "security") renderAll();
      showToast(tr(next ? "top.dnd.on" : "top.dnd.off"), "ok", 1800);
    } catch (err) {
      showToast(tr("common.requestFailed", { error: err.message }), "error");
    }
  });

  byId("btn-top-refresh")?.addEventListener("click", () => refreshAllData());
  byId("btn-top-logout")?.addEventListener("click", async () => {
    try {
      await api.logout();
    } catch {
      // 无论远端是否已失效，均立即清理本地界面登录态。
    }
    state.auth.authenticated = false;
    streamClient.disconnect();
    closeModal();
    showToast(tr("auth.logoutDone"), "ok");
    renderAll();
  });

  byId("modal-root")?.addEventListener("click", (ev) => {
    if (ev.target === byId("modal-root")) closeModal();
  });
  window.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") closeModal();
  });
  window.addEventListener("pagehide", () => {
    streamClient.disconnect();
    state.activeTuneSession?.close?.().catch(() => {});
  });
}

async function bootConsole() {
  initLanguage({
    storage: KNOWN_STORAGE,
    languages: navigator.languages || (navigator.language ? [navigator.language] : []),
    search: window.location?.search ?? "",
  });
  setFlasherLanguage(language());
  translateConsole(document);
  bindGlobalControls();

  try {
    const status = await api.getAuthStatus();
    state.auth.initialized = Boolean(status.initialized ?? status.setup_completed ?? !status.needs_setup);
    state.auth.authenticated = Boolean(status.authenticated ?? status.logged_in);
    if (status.hub_name) state.auth.hubName = status.hub_name;

    if (!state.auth.initialized) {
      state.wizardStep = 1;
      renderAll();
      return;
    }
    if (state.auth.authenticated) {
      await refreshAllData({ silent: true });
      streamClient.connect();
    }
    renderAll();
  } catch (err) {
    const bootMsg = byId("boot-message");
    if (bootMsg) {
      bootMsg.className = "status-line error";
      bootMsg.textContent = tr("common.requestFailed", { error: err.message });
    }
  }
}

bootConsole();
