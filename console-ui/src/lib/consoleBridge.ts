// 复用经过完整单元测试验证的原生控制台接口、三语词表与串口配网协议模块

import * as rawApi from "../../../web/console-api.js";
import * as rawI18n from "../../../web/console-i18n.js";
import * as rawProv from "../../../web/botbod-provisioning.js";
import * as rawDevSettings from "../../../web/device-settings.js";
import * as rawPacedSerial from "../../../web/paced-serial.js";

export type ConsoleLang = "zh-CN" | "en" | "ja";
export type ConsolePage = "wizard" | "bots" | "devices" | "voice" | "security" | "stream";

export interface ConsoleApiClient {
  getCsrfToken: () => string;
  setCsrfToken: (token: string) => void;
  getAuthStatus: () => Promise<BootstrapStatus>;
  setupHub: (payload: {
    hub_name: string;
    admin_password: string;
    network_mode?: string;
    public_base_url?: string;
  }) => Promise<Record<string, unknown>>;
  login: (password: string) => Promise<Record<string, unknown>>;
  logout: () => Promise<Record<string, unknown>>;
  getOverview: () => Promise<OverviewData>;
  getTunnelStatus: () => Promise<TunnelStatusData>;
  startTunnel: (payload?: {
    mode?: string;
    public_base_url?: string;
    tunnel_token?: string;
    wait_timeout_s?: number;
  }) => Promise<TunnelActionResponse>;
  stopTunnel: (payload?: { reset_to_lan?: boolean }) => Promise<TunnelActionResponse>;
  createMcpOnboarding: (payload?: {
    target?: string;
    token_mode?: string;
    bot_id?: string;
    rotate_static?: boolean;
    ttl_s?: number;
  }) => Promise<McpOnboardingBundle>;
  updateNetwork: (payload: {
    mode: string;
    public_base_url?: string;
    tunnel_token?: string;
    remote_console_enabled?: boolean;
  }) => Promise<Record<string, unknown>>;
  getMedia: () => Promise<MediaConfigView>;
  updateMedia: (payload: Record<string, unknown>) => Promise<{ ok: boolean; media: MediaConfigView }>;
  testTts: (payload?: {
    text?: string;
    target?: "browser" | "device" | "both";
    node_id?: string;
    voice_id?: string;
    volume_pct?: number;
  }) => Promise<TestTtsResponse>;
  getNorthbridgeRecipes: () => Promise<NorthbridgeCatalogData>;
  discoverLocalBots: () => Promise<LocalDiscoveryResponse>;
  sniffBotUrl: (payload: { url: string; api_key?: string }) => Promise<SniffUrlResponse>;
  getBots: () => Promise<BotsResponse>;
  createBot: (payload: {
    bot_id: string;
    template_id?: string;
    recipe_id?: string;
    display_name: string;
    description?: string;
    enabled?: boolean;
    config?: Record<string, unknown>;
    make_default?: boolean;
  }) => Promise<Record<string, unknown>>;
  deleteBot: (botId: string) => Promise<Record<string, unknown>>;
  updateBot: (
    botId: string,
    payload: {
      enabled?: boolean;
      config?: Record<string, unknown>;
      make_default?: boolean;
      clear_secrets?: string[];
    },
  ) => Promise<Record<string, unknown>>;
  testBot: (botId: string) => Promise<{ ok: boolean; detail?: string; latency_ms?: number }>;
  greetBot: (
    botId: string,
    payload?: {
      prompt?: string;
      speak_on_device?: boolean;
      node_id?: string;
      timeout_s?: number;
    },
  ) => Promise<GreetBotResponse>;
  createBotMcpToken: (botId: string) => Promise<{
    ok: boolean;
    bot_id: string;
    mcp_url: string;
    access_token: string;
    expires_in: number;
  }>;
  updateRouting: (payload: {
    default_bot_id?: string;
    voice_aliases?: Record<string, string[]>;
  }) => Promise<Record<string, unknown>>;
  getDevices: () => Promise<{ devices: DeviceItem[] }>;
  provisionDevice: (payload: {
    device_name: string;
    mode: "usb_serial" | "bbp_lite" | "ble_companion" | "wifi_softap";
    board_id?: string;
    device_id?: string;
    default_bot_id?: string;
  }) => Promise<ProvisionResult>;
  updateDevice: (
    nodeId: string,
    payload: {
      active_bot_id?: string;
      dnd_enabled?: boolean;
      camera_authorized?: boolean;
    },
  ) => Promise<Record<string, unknown>>;
  deleteDevice: (nodeId: string) => Promise<Record<string, unknown>>;
  getWardrobeCatalog: () => Promise<WardrobeCatalogData>;
  getDeviceWardrobe: (nodeId: string) => Promise<DeviceWardrobeResponse>;
  updateDeviceWardrobe: (
    nodeId: string,
    payload: {
      outfit_id?: string;
      custom_prompt?: string;
      effect?: string;
      auto_enabled?: boolean;
      clear_all?: boolean;
    },
  ) => Promise<DeviceWardrobeResponse>;
  submitCustomWardrobe: (payload: {
    prompt: string;
    name_zh?: string;
    name_en?: string;
    node_id?: string;
    auto_install?: boolean;
  }) => Promise<{ ok: boolean; job: WardrobeJobItem; summary: string }>;
  getWardrobeJobs: () => Promise<{ ok: boolean; jobs: WardrobeJobItem[] }>;
  deleteCustomWardrobe: (outfitId: string) => Promise<{ ok: boolean; deleted: string }>;
  getWardrobeAutoRules: () => Promise<{ ok: boolean; auto_rules: WardrobeAutoRulesData }>;
  updateWardrobeAutoRules: (
    payload: Partial<WardrobeAutoRulesData> & { apply_now?: boolean },
  ) => Promise<{
    ok: boolean;
    auto_rules: WardrobeAutoRulesData;
    applied_nodes?: Array<{
      node_id: string;
      outfit_id: string;
      effect: string;
      reason_code: string;
      reason_zh: string;
    }>;
  }>;
  getSecurityPolicy: () => Promise<SecurityPolicyData>;
  updateSecurityPolicy: (payload: {
    dnd_enabled?: boolean;
    quiet_hours?: { enabled: boolean; start: string; end: string };
    approval_timeout_s?: number;
    camera_authorized_nodes?: string[];
    require_physical_for_high_risk?: boolean;
  }) => Promise<{ ok: boolean; policy: SecurityPolicyData }>;
  getSecurityAudit: (params?: {
    limit?: number;
    offset?: number;
    bot_id?: string;
    node_id?: string;
    final?: string;
  }) => Promise<AuditListResponse>;
  verifySecurityAudit: () => Promise<AuditVerifyResponse>;
  getStreamHistory: (params?: { limit?: number }) => Promise<{ events?: StreamEventItem[] }>;
  runDiagnostics: () => Promise<DiagnosticsResponse>;
}

export interface BootstrapStatus {
  initialized: boolean;
  authenticated: boolean;
  hub_name?: string;
  version?: string;
  auto_bootstrapped?: boolean;
  remote_console_enabled?: boolean;
  csrf_token?: string;
}

export interface MdnsInfo {
  enabled: boolean;
  active: boolean;
  hostname: string;
  service_type: string;
  ipv4: string;
  port: number;
  mdns_url: string;
  lan_url: string;
  detail: string;
}

export interface NetworkEndpoints {
  base_url: string;
  local_base_url: string;
  lan_url: string;
  mdns_url: string;
  mcp_url: string;
  public_base_url?: string;
}

export interface TunnelStatusData {
  mode: "lan" | "quick_tunnel" | "named_tunnel";
  state: string;
  managed_process?: boolean;
  running: boolean;
  pid?: number | null;
  public_base_url: string;
  local_target_url?: string;
  cloudflared_available: boolean;
  cloudflared_path?: string;
  install_hint: string;
  started_at_ms?: number | null;
  last_error?: string;
  endpoints: NetworkEndpoints;
  mdns: MdnsInfo;
  remote_console_enabled?: boolean;
  tunnel_token_configured?: boolean;
}

export interface TunnelActionResponse {
  ok: boolean;
  state?: string;
  detail?: string;
  tunnel?: TunnelStatusData;
  endpoints?: NetworkEndpoints;
}

export interface OverviewData {
  hub_name: string;
  version: string;
  initialized: boolean;
  health: string;
  mcp_url: string;
  network: {
    mode: "lan" | "quick_tunnel" | "named_tunnel";
    public_base_url: string;
    local_base_url: string;
    lan_url: string;
    mdns_url: string;
    tunnel_status: string;
    tunnel_running: boolean;
    cloudflared_available: boolean;
    tunnel_token_configured: boolean;
    remote_console_enabled: boolean;
    mdns: MdnsInfo;
  };
  counts: {
    bots_enabled: number;
    bots_total: number;
    devices_online: number;
    devices_total: number;
    pending_approvals: number;
  };
  dnd_enabled: boolean;
  default_bot_id: string | null;
  media: MediaConfigView;
}

export interface McpOnboardingBundle {
  ok: boolean;
  target: string;
  bot_id: string;
  token_mode: string;
  token: string;
  expires_in: number | null;
  mcp_url: string;
  channel_mcp_url?: string;
  channel_bridge_cmd?: string;
  webhook_url: string;
  auth_header: string;
  is_public_url: boolean;
  snippet_label: string;
  config_snippet: string;
  prompt_text: string;
  steps: string[];
}

export interface SchemaProperty {
  type?: string;
  title?: string;
  enum?: string[];
  default?: unknown;
  description?: string;
  placeholder?: string;
  writeOnly?: boolean;
  x_advanced?: boolean;
  minimum?: number;
  maximum?: number;
}

export interface NorthbridgeDriverItem {
  id: string;
  name: string;
  short_label: string;
  description: string;
}

export interface NorthbridgeCategoryItem {
  id: string;
  title: string;
  subtitle: string;
}

export interface NorthbridgeRecipeField {
  key: string;
  label: string;
  type: "string" | "integer" | "number" | "boolean" | "array";
  default?: unknown;
  required?: boolean;
  secret?: boolean;
  description?: string;
  placeholder?: string;
  enum?: string[] | null;
  advanced?: boolean;
}

export interface NorthbridgeRecipeItem {
  id: string;
  name: string;
  driver: string;
  driver_label: string;
  description: string;
  icon: string;
  category: string;
  tags: string[];
  preset?: string;
  suggested_bot_id: string;
  requires_public_url: boolean;
  priority: number;
  onboarding_hint?: string;
  fields: NorthbridgeRecipeField[];
  defaults?: Record<string, unknown>;
  config_schema: {
    properties?: Record<string, SchemaProperty>;
    required?: string[];
  };
}

export interface NorthbridgeCatalogData {
  drivers: NorthbridgeDriverItem[];
  categories: NorthbridgeCategoryItem[];
  recipes: NorthbridgeRecipeItem[];
}

export interface DiscoveredBotCandidateItem {
  id: string;
  recipe_id: string;
  driver: string;
  driver_label: string;
  kind: "cli" | "local_service";
  display_name: string;
  description: string;
  detected_detail: string;
  suggested_bot_id: string;
  prefill: Record<string, unknown>;
  models: string[];
}

export interface LocalDiscoveryResponse {
  ok: boolean;
  count: number;
  candidates: DiscoveredBotCandidateItem[];
}

export interface SniffUrlResponse {
  ok: boolean;
  detected: boolean;
  protocol: string;
  recipe_id: string;
  driver: string;
  driver_label: string;
  display_name: string;
  suggested_bot_id: string;
  confidence: string;
  summary: string;
  prefill: Record<string, unknown>;
  models: string[];
  agent_card?: {
    name: string;
    description: string;
    version: string;
    streaming: boolean;
    skills: Array<{ id: string; name: string; description: string }>;
  };
}

export interface GreetBotResponse {
  ok: boolean;
  bot_id: string;
  latency_ms?: number;
  reply_text?: string;
  detail?: string;
  tts?: TestTtsResponse | null;
}

export interface BotCardItem {
  bot_id: string;
  display_name: string;
  description: string;
  version: string;
  maturity: string;
  is_custom: boolean;
  template_id: string | null;
  recipe_id?: string | null;
  driver?: string | null;
  driver_label?: string;
  enabled: boolean;
  loaded: boolean;
  is_default: boolean;
  capabilities: Record<string, boolean>;
  config_schema: {
    properties?: Record<string, SchemaProperty>;
    required?: string[];
  };
  configured_values: Record<string, unknown>;
  secret_fields_configured: string[];
  auto_endpoints: {
    webhook_url: string;
    events_url: string;
    mcp_url: string;
    mcp_channel_url?: string;
    oauth_token_available: boolean;
  };
  health: {
    ok: boolean;
    detail: string;
  };
}

export interface BotTemplateItem {
  template_id: string;
  display_name: string;
  description: string;
  config_schema: {
    properties?: Record<string, SchemaProperty>;
    required?: string[];
  };
}

export interface BotsResponse {
  default_bot_id: string | null;
  voice_aliases: Record<string, string[]>;
  bots: BotCardItem[];
  templates: BotTemplateItem[];
  northbridge?: NorthbridgeCatalogData;
}

export interface DeviceItem {
  node_id: string;
  display_name: string;
  transport: string;
  online: boolean;
  pending_activation: boolean;
  active_bot_id: string | null;
  firmware_version: string;
  dnd_enabled: boolean;
  camera_authorized: boolean;
  battery_pct: number | null;
  last_seen_ms: number | null;
  capabilities: Record<string, unknown>;
}

export interface ProvisionResult {
  ok?: boolean;
  device_id: string;
  device_name: string;
  mode: string;
  sdk_token?: string;
  access_token?: string;
  hub_url: string;
  bbp_lite_ws_url?: string;
  bbp_lite_token?: string;
  pairing_code?: string;
  ble_pairing_qr_payload?: string;
  portal_url?: string;
  ap_ssid_prefix?: string;
  recommended_hub_url?: string;
  mdns_url?: string;
  lan_url?: string;
  expires_in?: number;
}

export interface BoardCatalogItem {
  id: string;
  name: string;
  chip?: string;
}

export interface WardrobeState {
  outfit_id: string;
  outfit_name: string;
  effect: string;
  auto_enabled: boolean;
  installing: boolean;
  progress_pct: number;
  pack_id?: string;
}

export interface WardrobeOutfitMeta {
  id: string;
  name_zh: string;
  name_en: string;
  description_zh: string;
  description_en?: string;
  accent: string;
  accent_hex: number;
  pack_id: string;
  clip_count: number;
  frame_count: number;
  size_bytes: number;
  size_mb: number;
  sha256: string;
  is_builtin: boolean;
  is_custom: boolean;
  ready: boolean;
  has_cover: boolean;
  cover_url: string | null;
  default_effect: string;
  tags: string[];
  prompt?: string;
  created_at_ms?: number;
}

export interface WardrobeEffectMeta {
  id: string;
  name_zh: string;
  name_en: string;
  accent: string;
}

export interface WardrobeWeatherOption {
  id: string;
  name_zh: string;
  name_en: string;
}

export interface WardrobeJobItem {
  job_id: string;
  prompt: string;
  outfit_id: string;
  name_zh: string;
  name_en: string;
  node_id: string | null;
  auto_install: boolean;
  status:
    | "queued"
    | "generating_cover"
    | "generating_clips"
    | "packing_bbdv"
    | "installing"
    | "completed"
    | "failed";
  progress_pct: number;
  stage_label?: string;
  stage_label_zh: string;
  stage_label_en: string;
  detail: string;
  detail_zh?: string;
  detail_en?: string;
  error: string;
  error_zh?: string;
  error_en?: string;
  result_outfit_id: string | null;
  created_at_ms: number;
  updated_at_ms: number;
}

export interface WardrobeAutoRulesData {
  auto_enabled: boolean;
  daily_enabled: boolean;
  day_night_enabled: boolean;
  weather_enabled: boolean;
  current_weather: string;
  night_start_hour: number;
  night_end_hour: number;
  day_outfit_id: string;
  night_outfit_id: string;
  rain_outfit_id: string;
  snow_outfit_id: string;
  daily_pool: string[];
  updated_at_ms?: number;
}

export interface WardrobeCatalogData {
  ok?: boolean;
  outfits: WardrobeOutfitMeta[];
  effects: WardrobeEffectMeta[];
  weather_options?: WardrobeWeatherOption[];
  auto_rules: WardrobeAutoRulesData;
  jobs: WardrobeJobItem[];
}

export interface DeviceWardrobeResponse {
  ok?: boolean;
  applied?: boolean;
  mode?: string;
  node_id: string;
  online?: boolean;
  wardrobe: WardrobeState;
  job_id?: string | null;
  job?: WardrobeJobItem;
  summary: string;
  source?: string;
  audit_entry_hash?: string;
}

export interface MediaCapabilities {
  ffmpeg_available: boolean;
  ffmpeg_path?: string;
  faster_whisper_installed: boolean;
  edge_tts_installed: boolean;
  system_tts_available?: boolean;
  system_local_tts_backend?: string;
}

export interface MediaConfigView {
  mode: string;
  stub_enabled: boolean;
  stt_engine: string;
  tts_engine: string;
  whisper_model: string;
  whisper_device: string;
  whisper_compute_type: string;
  stt_language: string;
  stt_api_base: string;
  stt_model: string;
  tts_voice: string;
  voice: string;
  tts_api_base: string;
  tts_model: string;
  piper_model_path: string;
  auto_tts_on_bot_reply: boolean;
  stt_url: string;
  tts_url: string;
  api_key_configured: boolean;
  stt_api_key_configured: boolean;
  tts_api_key_configured: boolean;
  capabilities: MediaCapabilities;
  online_devices: Array<{ node_id: string; display_name: string; transport: string }>;
}

export interface TestTtsResponse {
  ok?: boolean;
  kind?: "audio";
  blob?: Blob | null;
  contentType?: string;
  target?: string;
  byte_length?: number;
  audio_base64?: string;
  mime_type?: string;
  mode?: string;
  detail?: string;
  device_delivered?: boolean;
  device_node_id?: string;
}

export interface SecurityPolicyData {
  dnd_enabled: boolean;
  quiet_hours: { enabled: boolean; start: string; end: string };
  approval_timeout_s: number;
  camera_authorized_nodes: string[];
  require_physical_for_high_risk: boolean;
  pending_approvals: Array<{ approval_id: string; title?: string; summary?: string }>;
}

export interface AuditEntryItem {
  seq?: number;
  ts_ms?: number;
  command: string;
  params_summary?: Record<string, unknown>;
  node_id?: string | null;
  bot_id?: string | null;
  decision?: string;
  final?: string;
  reason?: string;
  entry_hash?: string;
}

export interface AuditListResponse {
  entries: AuditEntryItem[];
  total?: number;
}

export interface AuditVerifyResponse {
  ok: boolean;
  valid?: boolean;
  checked_entries?: number;
  checked?: number;
  entries_checked?: number;
  detail?: string;
}

export interface StreamEventItem {
  id?: string;
  ts_ms?: number;
  type: string;
  title?: string;
  summary?: string;
  node_id?: string;
  bot_id?: string;
}

export interface DiagnosticCheckItem {
  id: string;
  title: string;
  status: "pass" | "warn" | "fail";
  summary: string;
  action_tab?: ConsolePage;
}

export interface DiagnosticsResponse {
  ok: boolean;
  checks: DiagnosticCheckItem[];
}

export function createConsoleApi(opts: {
  baseUrl?: string;
  onUnauthorized?: (err: unknown) => void;
  onCsrfUpdate?: (token: string) => void;
}): ConsoleApiClient {
  return (rawApi.createConsoleApi as unknown as (o: typeof opts) => ConsoleApiClient)(opts);
}

export function createConsoleStream(opts: {
  getLanguage?: () => ConsoleLang;
  onEvent?: (ev: StreamEventItem) => void;
  onStatus?: (st: { state: string; attempt: number; delayMs?: number }) => void;
}): {
  connect: () => void;
  disconnect: () => void;
  setLang: (lang: ConsoleLang) => boolean;
  getState: () => string;
} {
  return (
    rawApi.createConsoleStream as unknown as (o: typeof opts) => {
      connect: () => void;
      disconnect: () => void;
      setLang: (lang: ConsoleLang) => boolean;
      getState: () => string;
    }
  )(opts);
}

export const i18n = {
  init: (): ConsoleLang =>
    (rawI18n.initLanguage as unknown as (o: Record<string, unknown>) => ConsoleLang)({
      storage: typeof window !== "undefined" ? window.localStorage : undefined,
      languages:
        typeof navigator !== "undefined"
          ? [...(navigator.languages || (navigator.language ? [navigator.language] : []))]
          : [],
      search: typeof window !== "undefined" ? window.location.search : "",
    }),
  set: (lang: ConsoleLang): ConsoleLang =>
    (rawI18n.setLanguage as unknown as (l: string, o: Record<string, unknown>) => ConsoleLang)(
      lang,
      {
        storage: typeof window !== "undefined" ? window.localStorage : undefined,
        history: typeof window !== "undefined" ? window.history : undefined,
        location: typeof window !== "undefined" ? window.location : undefined,
      },
    ),
  current: (): ConsoleLang => rawI18n.language() as ConsoleLang,
  tr: (key: string, params?: Record<string, unknown>): string =>
    (rawI18n.tr as unknown as (k: string, p?: Record<string, unknown>) => string)(key, params || {}),
  has: (key: string): boolean => Boolean(rawI18n.hasString(key)),
};

export const serialProv = {
  isBotBodToken: rawProv.isBotBodToken as unknown as (tok: string) => boolean,
  validateWifiSsid: rawProv.validateWifiSsid as unknown as (s: string) => boolean,
  validateWifiPassword: rawProv.validateWifiPassword as unknown as (p: string) => boolean,
  validateHubUrl: rawProv.validateHubUrl as unknown as (u: string) => boolean,
  validateDeviceId: rawProv.validateDeviceId as unknown as (id: string) => boolean,
  probeSerialStatus: rawProv.probeSerialStatus as unknown as (
    port: unknown,
    opts?: Record<string, unknown>,
  ) => Promise<Record<string, unknown> | null>,
  sendProvisioning: rawProv.sendProvisioning as unknown as (
    port: unknown,
    payload: Record<string, unknown>,
    opts?: Record<string, unknown>,
  ) => Promise<unknown>,
  DeviceSettingsSession: rawDevSettings.DeviceSettingsSession as unknown as new (
    port: unknown,
    opts?: Record<string, unknown>,
  ) => {
    connect: (opts?: Record<string, unknown>) => Promise<Record<string, unknown>>;
    query: (timeout?: number) => Promise<Record<string, unknown>>;
    set: (key: string, val: unknown) => Promise<Record<string, unknown>>;
    close: () => Promise<void>;
  },
  installPacedSerial: rawPacedSerial.installPacedSerial as unknown as (cls: unknown) => void,
};

export async function loadBoardsCatalog(): Promise<BoardCatalogItem[]> {
  try {
    const resp = await fetch("./boards.json", { credentials: "same-origin" });
    if (!resp.ok) return [];
    const data = (await resp.json()) as { boards?: BoardCatalogItem[] } | BoardCatalogItem[];
    if (Array.isArray(data)) return data;
    return Array.isArray(data.boards) ? data.boards : [];
  } catch {
    return [];
  }
}

export async function copyToClipboard(text: string): Promise<boolean> {
  if (!text) return false;
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // 降级到临时选区复制
  }
  try {
    const area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(area);
    return ok;
  } catch {
    return false;
  }
}

export function playAudioBase64(base64: string, mimeType = "audio/wav"): void {
  const bin = atob(base64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i += 1) {
    bytes[i] = bin.charCodeAt(i);
  }
  const blob = new Blob([bytes], { type: mimeType });
  const url = URL.createObjectURL(blob);
  const audio = new Audio(url);
  audio.onended = () => URL.revokeObjectURL(url);
  audio.onerror = () => URL.revokeObjectURL(url);
  void audio.play();
}

export function formatTimeMs(tsMs?: number | null): string {
  if (!tsMs) return "—";
  try {
    return new Date(tsMs).toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  } catch {
    return "—";
  }
}
