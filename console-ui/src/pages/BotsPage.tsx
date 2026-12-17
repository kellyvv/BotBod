import { useEffect, useState } from "react";
import { HugeiconsIcon } from "@hugeicons/react";
import {
  Add01Icon,
  BotIcon,
  CheckmarkCircle02Icon,
  Delete02Icon,
  Key01Icon,
  Settings02Icon,
  SparklesIcon,
  Wrench01Icon,
} from "@hugeicons/core-free-icons";
import {
  GlassActionButton,
  GlassButton,
  GlassCard,
} from "@/components/liquid-glass";
import {
  GlassDialog,
  GlassDialogClose,
  GlassDialogContent,
  GlassDialogDescription,
  GlassDialogFooter,
  GlassDialogTitle,
} from "@/components/liquid-glass/glass-dialog";
import { GlassInput } from "@/components/liquid-glass/glass-input";
import { GlassSelect } from "@/components/liquid-glass/glass-select";
import { Switch } from "@/components/liquid-glass/controls/Switch";
import { toast } from "@/components/liquid-glass/glass-toast";
import {
  CopyableBlock,
  PageHeader,
  SectionHeading,
  StatusDotLabel,
  SurfacePanel,
} from "@/components/PanelPrimitives";
import { NorthbridgeAddBotDialog } from "@/components/NorthbridgeAddBotDialog";
import { useConsoleStore } from "@/lib/useConsoleStore";
import {
  playAudioBase64,
  type BotCardItem,
  type RemoteAssistantItem,
  type SchemaProperty,
} from "@/lib/consoleBridge";
import { cn } from "@/lib/utils";

interface AliasRow {
  id: string;
  alias: string;
  botId: string;
}

const ESSENTIAL_KEYS = new Set([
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

function renderSchemaFields({
  properties,
  required,
  values,
  secretConfigured,
  clearSecrets,
  onChange,
  onToggleClearSecret,
  t,
}: {
  properties: Record<string, SchemaProperty>;
  required: string[];
  values: Record<string, unknown>;
  secretConfigured: Set<string>;
  clearSecrets: Set<string>;
  onChange: (key: string, val: unknown) => void;
  onToggleClearSecret: (key: string) => void;
  t: (key: string, params?: Record<string, unknown>) => string;
}) {
  const entries = Object.entries(properties);
  const reqSet = new Set(required);

  return entries.map(([key, schema]) => {
    const isReq = reqSet.has(key);
    const isSecret = Boolean(schema.writeOnly);
    const isSavedSecret = secretConfigured.has(key);
    const markedClear = clearSecrets.has(key);
    const val = values[key];

    if (schema.type === "boolean") {
      return (
        <div
          key={key}
          className="flex items-center justify-between gap-4 rounded-2xl border border-slate-900/[0.06] bg-white/50 px-4 py-3 dark:border-white/[0.08] dark:bg-white/[0.03]"
        >
          <div className="min-w-0">
            <div className="font-mono text-[13px] font-medium text-slate-900 dark:text-slate-100">
              {key}
            </div>
            {schema.description ? (
              <div className="text-xs text-slate-500 dark:text-slate-400">{schema.description}</div>
            ) : null}
          </div>
          <Switch
            checked={Boolean(val)}
            onChange={(next) => onChange(key, next)}
            label=""
            size="sm"
            color="#0284c7"
          />
        </div>
      );
    }

    if (Array.isArray(schema.enum) && schema.enum.length > 0) {
      return (
        <div key={key} className="space-y-1">
          <GlassSelect
            label={`${key}${isReq ? " *" : ""}`}
            className="w-full"
            value={String(val ?? schema.default ?? schema.enum[0])}
            onValueChange={(next) => onChange(key, next ?? "")}
            options={schema.enum.map((opt) => ({ value: opt, label: opt }))}
          />
          {schema.description ? (
            <p className="text-xs text-slate-500 dark:text-slate-400">{schema.description}</p>
          ) : null}
        </div>
      );
    }

    return (
      <div key={key} className="space-y-1.5">
        <div className="flex items-center justify-between gap-2">
          <span className="font-mono text-[13px] font-medium text-slate-800 dark:text-slate-200">
            {key}
            {isReq ? <span className="ml-1 text-rose-500">*</span> : null}
          </span>
          {isSecret ? (
            <div className="flex items-center gap-2 text-xs">
              <span
                className={
                  markedClear
                    ? "text-rose-600 dark:text-rose-300"
                    : isSavedSecret
                      ? "text-emerald-600 dark:text-emerald-400"
                      : "text-slate-400"
                }
              >
                {markedClear
                  ? t("bots.secretWillClear")
                  : isSavedSecret
                    ? t("bots.secretConfigured")
                    : t("bots.secretNotConfigured")}
              </span>
              {isSavedSecret ? (
                <button
                  type="button"
                  onClick={() => onToggleClearSecret(key)}
                  className="cursor-pointer font-medium text-sky-700 hover:underline dark:text-sky-300"
                >
                  {markedClear ? t("common.cancel") : t("bots.secretClear")}
                </button>
              ) : null}
            </div>
          ) : null}
        </div>

        <GlassInput
          size="md"
          type={isSecret ? "password" : schema.type === "integer" || schema.type === "number" ? "number" : "text"}
          className="w-full"
          value={
            Array.isArray(val)
              ? val.join(", ")
              : val === undefined || val === null
                ? ""
                : String(val)
          }
          onValueChange={(text) => {
            if (schema.type === "integer" || schema.type === "number") {
              onChange(key, text === "" ? "" : Number(text));
            } else if (schema.type === "array") {
              onChange(
                key,
                text
                  .split(/[\n,]+/)
                  .map((item) => item.trim())
                  .filter(Boolean),
              );
            } else {
              onChange(key, text);
            }
          }}
          placeholder={
            isSecret
              ? isSavedSecret
                ? t("bots.secretPlaceholderSet")
                : t("bots.secretPlaceholderEmpty")
              : schema.type === "array"
                ? t("bots.arrayPlaceholder")
                : schema.description || ""
          }
          clearLabel={t("common.clear")}
        />
        {schema.description ? (
          <p className="text-xs leading-snug text-slate-500 dark:text-slate-400">
            {schema.description}
          </p>
        ) : null}
      </div>
    );
  });
}

export function BotsPage() {
  const { api, botsData, refreshAll, t } = useConsoleStore();
  const bots = botsData?.bots || [];
  const templates = botsData?.templates || [];

  // Bot 详情配置对话框态
  const [editingBot, setEditingBot] = useState<BotCardItem | null>(null);
  const [editEnabled, setEditEnabled] = useState(true);
  const [editMakeDefault, setEditMakeDefault] = useState(false);
  const [editValues, setEditValues] = useState<Record<string, unknown>>({});
  const [clearSecrets, setClearSecrets] = useState<Set<string>>(new Set());
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [editRemoteFetching, setEditRemoteFetching] = useState(false);
  const [editRemoteItems, setEditRemoteItems] = useState<RemoteAssistantItem[]>([]);
  const [editRemoteHint, setEditRemoteHint] = useState<string | null>(null);
  const [editRemoteOk, setEditRemoteOk] = useState(true);
  const [editRemoteWorkspace, setEditRemoteWorkspace] = useState("");
  const [testingBotId, setTestingBotId] = useState<string | null>(null);
  const [greetingBotId, setGreetingBotId] = useState<string | null>(null);
  const [testFeedback, setTestFeedback] = useState<Record<string, { ok: boolean; text: string }>>(
    {},
  );
  const [mcpTokenDialog, setMcpTokenDialog] = useState<{
    botId: string;
    mcpUrl: string;
    token: string;
    expiresIn: number;
  } | null>(null);
  const [deletingBot, setDeletingBot] = useState<BotCardItem | null>(null);

  // 智能嗅探与配方市场新增 Bot 对话框态
  const [addOpen, setAddOpen] = useState(false);

  // 语音别名路由态
  const [defaultBotId, setDefaultBotId] = useState(botsData?.default_bot_id || "");
  const [aliasRows, setAliasRows] = useState<AliasRow[]>([]);
  const [routingSaving, setRoutingSaving] = useState(false);

  useEffect(() => {
    if (!botsData) return;
    setDefaultBotId(botsData.default_bot_id || "");
    const nextRows: AliasRow[] = [];
    for (const [botId, aliases] of Object.entries(botsData.voice_aliases || {})) {
      for (const alias of aliases || []) {
        nextRows.push({
          id: `${botId}:${alias}:${nextRows.length}`,
          alias,
          botId,
        });
      }
    }
    setAliasRows(nextRows);
  }, [botsData]);

  const openBotEditor = (bot: BotCardItem) => {
    setEditingBot(bot);
    setEditEnabled(bot.enabled);
    setEditMakeDefault(bot.is_default);
    const merged: Record<string, unknown> = {};
    for (const [k, prop] of Object.entries(bot.config_schema?.properties || {})) {
      if (prop.writeOnly) {
        merged[k] = "";
      } else if (bot.configured_values && k in bot.configured_values) {
        merged[k] = bot.configured_values[k];
      } else if (prop.default !== undefined) {
        merged[k] = prop.default;
      }
    }
    setEditValues(merged);
    setClearSecrets(new Set());
    setShowAdvanced(false);
    setEditRemoteItems([]);
    setEditRemoteHint(null);
    setEditRemoteOk(true);
    setEditRemoteWorkspace("");
  };

  const handleFetchEditRemoteAssistants = async () => {
    if (!editingBot) return;
    setEditRemoteFetching(true);
    setEditRemoteHint(null);
    try {
      const baseUrl = String(
        editValues.base_url || editValues.api_base || editValues.api_base_url || "",
      ).trim();
      const apiKey = String(
        editValues.api_key ||
          editValues.token ||
          editValues.access_token ||
          editValues.auth_token ||
          "",
      ).trim();
      const res = await api.listRemoteAssistants({
        recipe_id: editingBot.recipe_id || editingBot.template_id || editingBot.bot_id,
        bot_id: editingBot.bot_id,
        base_url: baseUrl || undefined,
        api_key: apiKey || undefined,
        workspace_id: editRemoteWorkspace.trim() || undefined,
      });
      setEditRemoteItems(res.items || []);
      setEditRemoteHint(res.detail || null);
      setEditRemoteOk(Boolean(res.ok));
      if (res.ok && res.supported && (res.items || []).length > 0) {
        toast.success(res.detail);
      } else if (!res.ok) {
        toast.error(res.detail || t("nb.remoteFetchFailed"));
      } else {
        toast.info(res.detail || t("nb.remoteManualFallback"));
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : t("nb.remoteFetchFailed");
      setEditRemoteOk(false);
      setEditRemoteHint(msg);
      toast.error(msg);
    } finally {
      setEditRemoteFetching(false);
    }
  };

  const handleSaveBot = async () => {
    if (!editingBot) return;
    const props = editingBot.config_schema?.properties || {};
    const payloadConfig: Record<string, unknown> = {};
    for (const [k, prop] of Object.entries(props)) {
      const val = editValues[k];
      if (prop.writeOnly) {
        if (typeof val === "string" && val.trim() !== "") {
          payloadConfig[k] = val.trim();
        }
      } else if (val !== "" && val !== undefined) {
        payloadConfig[k] = val;
      }
    }
    try {
      await api.updateBot(editingBot.bot_id, {
        enabled: editEnabled,
        make_default: editMakeDefault,
        config: payloadConfig,
        clear_secrets: [...clearSecrets],
      });
      await refreshAll(true);
      toast.success(t("bots.saveSuccess", { name: editingBot.display_name || editingBot.bot_id }));
      setEditingBot(null);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : t("common.requestFailed", { error: "" }));
      throw err;
    }
  };

  const handleToggleQuickEnable = async (bot: BotCardItem, next: boolean) => {
    try {
      await api.updateBot(bot.bot_id, { enabled: next });
      await refreshAll(true);
      toast.success(
        `${bot.display_name || bot.bot_id} · ${next ? t("common.enabled") : t("common.disabled")}`,
      );
    } catch (err) {
      toast.error(err instanceof Error ? err.message : t("common.requestFailed", { error: "" }));
    }
  };

  const handleTestBot = async (bot: BotCardItem) => {
    setTestingBotId(bot.bot_id);
    try {
      const res = await api.testBot(bot.bot_id);
      const ok = Boolean(res.ok);
      const text = ok
        ? res.latency_ms !== undefined
          ? t("bots.testOk", { latency: Math.round(res.latency_ms) })
          : t("bots.testOkSimple")
        : t("bots.testFail", { reason: res.detail || t("common.unknown") });
      setTestFeedback((prev) => ({ ...prev, [bot.bot_id]: { ok, text } }));
      if (ok) toast.success(`${bot.display_name}：${text}`);
      else toast.error(`${bot.display_name}：${text}`);
      await refreshAll(true);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      setTestFeedback((prev) => ({
        ...prev,
        [bot.bot_id]: { ok: false, text: t("bots.testFail", { reason: msg }) },
      }));
      toast.error(msg);
    } finally {
      setTestingBotId(null);
    }
  };

  const handleGreetBot = async (bot: BotCardItem) => {
    setGreetingBotId(bot.bot_id);
    try {
      const res = await api.greetBot(bot.bot_id, { speak_on_device: true });
      const ok = Boolean(res.ok);
      const text = ok
        ? res.reply_text
          ? t("bots.greetReply", { text: res.reply_text.slice(0, 60) })
          : res.detail || t("bots.greetDone")
        : res.detail || t("bots.greetFailed");
      setTestFeedback((prev) => ({ ...prev, [bot.bot_id]: { ok, text } }));
      if (ok) {
        if (res.tts?.audio_base64) {
          playAudioBase64(res.tts.audio_base64, res.tts.mime_type || "audio/wav");
        }
        toast.success(`${bot.display_name}: ${text}`);
      } else {
        toast.error(`${bot.display_name}: ${text}`);
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      setTestFeedback((prev) => ({ ...prev, [bot.bot_id]: { ok: false, text: msg } }));
      toast.error(msg);
    } finally {
      setGreetingBotId(null);
    }
  };

  const handleIssueMcpToken = async (bot: BotCardItem) => {
    try {
      const res = await api.createBotMcpToken(bot.bot_id);
      setMcpTokenDialog({
        botId: res.bot_id || bot.bot_id,
        mcpUrl: res.mcp_url || bot.auto_endpoints?.mcp_url || "",
        token: res.access_token,
        expiresIn: res.expires_in,
      });
    } catch (err) {
      toast.error(err instanceof Error ? err.message : t("common.requestFailed", { error: "" }));
    }
  };

  const handleConfirmDelete = async () => {
    if (!deletingBot) return;
    try {
      await api.deleteBot(deletingBot.bot_id);
      await refreshAll(true);
      toast.success(t("bots.deleted", { name: deletingBot.display_name || deletingBot.bot_id }));
      setDeletingBot(null);
      if (editingBot?.bot_id === deletingBot.bot_id) setEditingBot(null);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : t("common.requestFailed", { error: "" }));
    }
  };

  const handleSaveRouting = async () => {
    setRoutingSaving(true);
    try {
      const grouped: Record<string, string[]> = {};
      for (const row of aliasRows) {
        const cleanAlias = row.alias.trim();
        if (!cleanAlias || !row.botId) continue;
        if (!grouped[row.botId]) grouped[row.botId] = [];
        if (!grouped[row.botId].includes(cleanAlias)) {
          grouped[row.botId].push(cleanAlias);
        }
      }
      await api.updateRouting({
        default_bot_id: defaultBotId || undefined,
        voice_aliases: grouped,
      });
      await refreshAll(true);
      toast.success(t("bots.routingSaved"));
    } catch (err) {
      toast.error(err instanceof Error ? err.message : t("common.requestFailed", { error: "" }));
    } finally {
      setRoutingSaving(false);
    }
  };

  const editingProps = editingBot?.config_schema?.properties || {};
  const editingRequired = editingBot?.config_schema?.required || [];
  const canFetchEditRemote = Boolean(
    editingBot &&
      (editingBot.recipe_id === "coze-api" ||
        editingBot.recipe_id === "openclaw" ||
        editingBot.recipe_id === "openai-compatible" ||
        editingBot.recipe_id === "ollama" ||
        editingBot.recipe_id === "open-webui" ||
        editingBot.recipe_id === "fastgpt" ||
        editingBot.recipe_id === "gemini-direct" ||
        editingBot.bot_id === "coze" ||
        editingBot.template_id === "coze" ||
        "coze_bot_id" in editingProps ||
        "model" in editingProps),
  );
  const isEditCoze = Boolean(
    editingBot &&
      (editingBot.recipe_id === "coze-api" ||
        editingBot.bot_id === "coze" ||
        editingBot.template_id === "coze" ||
        "coze_bot_id" in editingProps),
  );
  const essentialProps: Record<string, SchemaProperty> = {};
  const advancedProps: Record<string, SchemaProperty> = {};
  for (const [k, prop] of Object.entries(editingProps)) {
    if (prop.x_advanced) {
      advancedProps[k] = prop;
    } else if (editingBot?.recipe_id || editingRequired.includes(k) || ESSENTIAL_KEYS.has(k)) {
      essentialProps[k] = prop;
    } else {
      advancedProps[k] = prop;
    }
  }
  const advancedCount = Object.keys(advancedProps).length;

  return (
    <div className="space-y-6">
      <PageHeader
        title={t("bots.title")}
        description={t("bots.subtitle")}
        action={
          <GlassActionButton
            size="md"
            material="tinted"
            className="bg-slate-900 text-white dark:bg-sky-500 dark:text-white"
            icon={<HugeiconsIcon icon={Add01Icon} />}
            onAction={() => {
              setAddOpen(true);
              return Promise.resolve();
            }}
            resetAfter={300}
          >
            {t("bots.addBtn").replace(/^\+\s*/, "")}
          </GlassActionButton>
        }
      />

      {/* Bot 卡片墙：大气双栏/三栏呼吸感网格 */}
      {bots.length === 0 ? (
        <SurfacePanel className="py-14 text-center">
          <p className="text-sm text-slate-600 dark:text-slate-400">{t("bots.empty")}</p>
        </SurfacePanel>
      ) : (
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
          {bots.map((bot) => {
            const fb = testFeedback[bot.bot_id];
            const availStatus = !bot.enabled
              ? "disabled"
              : bot.health?.availability_status || (bot.loaded ? "loaded" : "unconfigured");
            const isLocalOnlyOffline =
              bot.deployment_scope === "local_only" &&
              (!bot.health?.ok ||
                availStatus === "disabled" ||
                availStatus === "error" ||
                availStatus === "unconfigured" ||
                availStatus === "degraded");
            const healthTone: "ok" | "warn" | "error" | "neutral" = isLocalOnlyOffline
              ? availStatus === "error"
                ? "error"
                : "warn"
              : availStatus === "disabled" || availStatus === "loaded"
                ? "neutral"
                : availStatus === "verified" || availStatus === "reachable"
                  ? "ok"
                  : availStatus === "error"
                    ? "error"
                    : "warn";
            const statusLabel = isLocalOnlyOffline
              ? t("bots.localOfflineStatus")
              : availStatus === "disabled"
                ? t("common.disabled")
                : availStatus === "verified"
                  ? t("bots.avail.verified")
                  : availStatus === "reachable"
                    ? t("bots.avail.reachable")
                    : availStatus === "loaded"
                      ? t("bots.avail.loaded")
                      : availStatus === "stale"
                        ? t("bots.avail.stale")
                        : availStatus === "unconfigured"
                          ? t("bots.avail.unconfigured")
                          : availStatus === "degraded"
                            ? t("bots.avail.degraded")
                            : availStatus === "error"
                              ? bot.health?.detail || t("bots.avail.error")
                              : bot.health?.detail || t("bots.pendingConfig");
            return (
              <article
                key={bot.bot_id}
                className={cn(
                  "bb-panel flex flex-col justify-between gap-4 rounded-3xl p-5 transition-shadow hover:shadow-[0_18px_40px_-24px_rgba(15,23,42,0.28)]",
                  bot.is_default && "ring-1 ring-sky-500/40 dark:ring-sky-400/40",
                )}
              >
                <div className="space-y-3">
                  <div className="flex items-start justify-between gap-3">
                    <div className="min-w-0 space-y-1">
                      <div className="flex items-center gap-2">
                        <h3 className="truncate text-[16px] font-semibold tracking-[-0.015em] text-slate-900 dark:text-white">
                          {bot.display_name || bot.bot_id}
                        </h3>
                        {bot.is_default ? (
                          <span className="shrink-0 rounded-full bg-sky-500/14 px-2.5 py-0.5 text-[11px] font-semibold text-sky-700 dark:bg-sky-400/20 dark:text-sky-300">
                            {t("bots.primaryBadge")}
                          </span>
                        ) : null}
                      </div>
                      <div className="flex flex-wrap items-center gap-1.5 font-mono text-xs text-slate-500 dark:text-slate-400">
                        <span>{bot.bot_id}</span>
                        {bot.driver_label ? (
                          <span className="rounded-full bg-indigo-500/12 px-2 py-0.5 font-sans text-[11px] font-medium text-indigo-700 dark:bg-indigo-400/20 dark:text-indigo-300">
                            {bot.driver_label}
                          </span>
                        ) : null}
                        {bot.is_custom && !bot.recipe_id ? (
                          <span className="rounded-full bg-slate-900/[0.06] px-2 py-0.5 font-sans text-[11px] dark:bg-white/10">
                            {t("bots.customBadge")}
                          </span>
                        ) : null}
                        {bot.deployment_scope ? (
                          <span
                            title={
                              bot.deployment_scope_hint ||
                              (bot.deployment_scope === "local_only"
                                ? t("bots.scope.localOnlyHint")
                                : bot.deployment_scope === "lan"
                                  ? t("bots.scope.lanHint")
                                  : t("bots.scope.cloudHint"))
                            }
                            className={cn(
                              "rounded-full px-2 py-0.5 font-sans text-[11px] font-medium",
                              bot.deployment_scope === "cloud"
                                ? "bg-emerald-500/14 text-emerald-700 dark:bg-emerald-400/20 dark:text-emerald-300"
                                : bot.deployment_scope === "lan"
                                  ? "bg-sky-500/14 text-sky-700 dark:bg-sky-400/20 dark:text-sky-300"
                                  : "bg-amber-500/16 text-amber-800 dark:bg-amber-400/20 dark:text-amber-200",
                            )}
                          >
                            {bot.deployment_scope === "cloud"
                              ? t("bots.scope.cloud")
                              : bot.deployment_scope === "lan"
                                ? t("bots.scope.lan")
                                : t("bots.scope.local_only")}
                          </span>
                        ) : null}
                      </div>
                    </div>

                    <Switch
                      checked={bot.enabled}
                      onChange={(next) => void handleToggleQuickEnable(bot, next)}
                      label=""
                      size="sm"
                      color="#0284c7"
                    />
                  </div>

                  <p className="line-clamp-2 min-h-[40px] text-[13px] leading-relaxed text-slate-600 dark:text-slate-300">
                    {bot.description || t("bots.defaultDesc")}
                  </p>

                  {bot.deployment_scope === "local_only" ? (
                    <div className="rounded-xl border border-amber-500/25 bg-amber-500/[0.08] px-3 py-1.5 text-[11.5px] leading-snug text-amber-800 dark:text-amber-200">
                      {isLocalOnlyOffline || availStatus === "loaded"
                        ? t("bots.localOfflineWarn")
                        : t("bots.scope.localOnlyHint")}
                    </div>
                  ) : null}

                  <div className="flex items-center justify-between gap-2 pt-0.5">
                    <StatusDotLabel tone={healthTone} label={statusLabel} />
                  </div>

                  {fb ? (
                    <div
                      className={cn(
                        "rounded-xl px-3 py-2 text-xs",
                        fb.ok
                          ? "bg-emerald-500/10 text-emerald-700 dark:text-emerald-300"
                          : "bg-rose-500/10 text-rose-700 dark:text-rose-300",
                      )}
                    >
                      {fb.text}
                    </div>
                  ) : null}
                </div>

                {/* 卡片底部清晰动作栏 */}
                <div className="flex items-center justify-between gap-2 border-t border-slate-900/[0.06] pt-3.5 dark:border-white/[0.08]">
                  <GlassButton
                    size="sm"
                    material="tinted"
                    className="bg-slate-900/5 text-slate-800 dark:bg-white/10 dark:text-slate-100"
                    icon={<HugeiconsIcon icon={Settings02Icon} />}
                    iconPosition="start"
                    onClick={() => openBotEditor(bot)}
                  >
                    {t("bots.configBtn")}
                  </GlassButton>

                  <div className="flex items-center gap-2">
                    {bot.enabled ? (
                      <GlassButton
                        size="sm"
                        material="tinted"
                        className="bg-sky-500/12 text-sky-800 dark:bg-sky-400/20 dark:text-sky-200"
                        disabled={greetingBotId === bot.bot_id}
                        icon={<HugeiconsIcon icon={SparklesIcon} />}
                        iconPosition="start"
                        onClick={() => void handleGreetBot(bot)}
                      >
                        {greetingBotId === bot.bot_id ? t("bots.greetingBtn") : t("bots.greetBtn")}
                      </GlassButton>
                    ) : null}
                    <GlassButton
                      size="sm"
                      material="tinted"
                      className="bg-slate-900/5 text-slate-800 dark:bg-white/10 dark:text-slate-100"
                      disabled={testingBotId === bot.bot_id}
                      icon={<HugeiconsIcon icon={CheckmarkCircle02Icon} />}
                      iconPosition="start"
                      onClick={() => void handleTestBot(bot)}
                    >
                      {testingBotId === bot.bot_id ? t("bots.testing") : t("bots.testShortBtn")}
                    </GlassButton>
                    {bot.is_custom ? (
                      <GlassButton
                        size="sm"
                        material="tinted"
                        className="w-8 !px-0 bg-rose-500/10 text-rose-600 dark:bg-rose-500/15 dark:text-rose-300"
                        aria-label={t("bots.deleteBtn")}
                        icon={<HugeiconsIcon icon={Delete02Icon} />}
                        onClick={() => setDeletingBot(bot)}
                      />
                    ) : null}
                  </div>
                </div>
              </article>
            );
          })}
        </div>
      )}

      {/* 自然语言语音点名别名路由 */}
      <SurfacePanel className="space-y-5">
        <SectionHeading
          title={t("bots.routingTitle")}
          description={t("bots.routingSubtitle")}
          trailing={
            <GlassButton
              size="md"
              material="tinted"
              className="bg-slate-900/5 text-slate-800 dark:bg-white/10 dark:text-slate-100"
              disabled={routingSaving}
              onClick={() => void handleSaveRouting()}
            >
              {routingSaving ? t("common.saving") : t("bots.routingSave")}
            </GlassButton>
          }
        />

        <div className="max-w-md">
          <GlassSelect
            label={t("bots.routingDefaultLabel")}
            className="w-full"
            value={defaultBotId}
            onValueChange={(val) => setDefaultBotId(val || "")}
            options={bots.map((b) => ({
              value: b.bot_id,
              label: b.display_name || b.bot_id,
            }))}
          />
        </div>

        <div className="space-y-3 pt-1">
          {aliasRows.length === 0 ? (
            <p className="text-sm text-slate-500 dark:text-slate-400">{t("bots.routingEmpty")}</p>
          ) : (
            aliasRows.map((row) => (
              <div
                key={row.id}
                className="grid grid-cols-1 items-end gap-3 sm:grid-cols-[minmax(0,1fr)_240px_auto]"
              >
                <GlassInput
                  size="lg"
                  className="w-full"
                  value={row.alias}
                  onValueChange={(val) =>
                    setAliasRows((prev) =>
                      prev.map((item) => (item.id === row.id ? { ...item, alias: val } : item)),
                    )
                  }
                  placeholder={t("bots.routingAliasPlaceholder")}
                  clearLabel={t("common.clear")}
                />
                <GlassSelect
                  label={t("bots.routingBotLabel")}
                  className="w-full"
                  value={row.botId}
                  onValueChange={(val) =>
                    setAliasRows((prev) =>
                      prev.map((item) =>
                        item.id === row.id ? { ...item, botId: val || "" } : item,
                      ),
                    )
                  }
                  options={bots.map((b) => ({
                    value: b.bot_id,
                    label: b.display_name || b.bot_id,
                  }))}
                />
                <GlassButton
                  size="lg"
                  material="tinted"
                  className="w-12 !px-0 bg-rose-500/10 text-rose-600 dark:bg-rose-500/15 dark:text-rose-300"
                  aria-label={t("common.delete")}
                  icon={<HugeiconsIcon icon={Delete02Icon} />}
                  onClick={() => setAliasRows((prev) => prev.filter((item) => item.id !== row.id))}
                />
              </div>
            ))
          )}

          <div className="pt-1">
            <GlassButton
              size="sm"
              material="tinted"
              className="bg-slate-900/5 text-slate-800 dark:bg-white/10 dark:text-slate-100"
              icon={<HugeiconsIcon icon={Add01Icon} />}
              iconPosition="start"
              onClick={() =>
                setAliasRows((prev) => [
                  ...prev,
                  {
                    id: `new-${Date.now()}-${prev.length}`,
                    alias: "",
                    botId: defaultBotId || bots[0]?.bot_id || "",
                  },
                ])
              }
            >
              {t("bots.routingAdd")}
            </GlassButton>
          </div>
        </div>
      </SurfacePanel>

      {/* Bot 详情配置对话框 */}
      <GlassDialog
        open={Boolean(editingBot)}
        onOpenChange={(open) => {
          if (!open) setEditingBot(null);
        }}
      >
        <GlassDialogContent className="max-h-[86vh] w-[min(640px,94vw)] max-w-none overflow-y-auto p-6">
          {editingBot ? (
            <div className="space-y-5">
              <div className="space-y-1">
                <GlassDialogTitle className="flex items-center gap-2 text-left text-xl">
                  <HugeiconsIcon icon={BotIcon} className="size-5 text-sky-600 dark:text-sky-400" />
                  <span>{editingBot.display_name || editingBot.bot_id}</span>
                </GlassDialogTitle>
                <GlassDialogDescription className="text-left">
                  {editingBot.description}
                </GlassDialogDescription>
              </div>

              {/* 自动回调与 MCP 地址 */}
              <div className="space-y-3">
                <CopyableBlock
                  label={t("bots.callbackUrl")}
                  value={editingBot.auto_endpoints?.webhook_url || ""}
                  copyTextLabel={t("common.copy")}
                  copiedLabel={t("common.copied")}
                />
                <CopyableBlock
                  label={t("bots.mcpUrl")}
                  value={editingBot.auto_endpoints?.mcp_url || ""}
                  copyTextLabel={t("common.copy")}
                  copiedLabel={t("common.copied")}
                />
                {editingBot.auto_endpoints?.mcp_channel_url ? (
                  <CopyableBlock
                    label={t("bots.mcpInboxUrlLabel")}
                    value={editingBot.auto_endpoints.mcp_channel_url}
                    copyTextLabel={t("common.copy")}
                    copiedLabel={t("common.copied")}
                  />
                ) : null}
              </div>

              {/* 启用、设为默认与一次性令牌快捷行 */}
              <div className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-slate-900/[0.07] bg-white/50 px-4 py-3 dark:border-white/[0.08] dark:bg-white/[0.04]">
                <div className="flex flex-wrap items-center gap-5">
                  <Switch
                    checked={editEnabled}
                    onChange={setEditEnabled}
                    label={t("bots.enableSwitch")}
                    size="sm"
                    color="#0284c7"
                  />
                  <Switch
                    checked={editMakeDefault}
                    onChange={setEditMakeDefault}
                    label={t("bots.setDefault")}
                    size="sm"
                    color="#0284c7"
                  />
                </div>
                {editingBot.auto_endpoints?.oauth_token_available ? (
                  <GlassButton
                    size="sm"
                    material="tinted"
                    className="bg-slate-900/5 text-slate-800 dark:bg-white/10 dark:text-slate-100"
                    icon={<HugeiconsIcon icon={Key01Icon} />}
                    iconPosition="start"
                    onClick={() => void handleIssueMcpToken(editingBot)}
                  >
                    {t("bots.mcpTokenBtn")}
                  </GlassButton>
                ) : null}
              </div>

              {/* 核心字段 */}
              {canFetchEditRemote ? (
                <div className="space-y-2.5 rounded-2xl border border-sky-500/20 bg-sky-500/[0.05] p-3.5 dark:border-sky-400/20 dark:bg-sky-400/[0.06]">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="min-w-0">
                      <div className="text-[12.5px] font-semibold text-slate-900 dark:text-white">
                        {t("nb.remoteFetchTitle")}
                      </div>
                      <p className="text-[11.5px] text-slate-600 dark:text-slate-400">
                        {t("nb.remoteFetchDesc")}
                      </p>
                    </div>
                    <GlassButton
                      size="sm"
                      material="tinted"
                      className="shrink-0 bg-slate-900 text-white dark:bg-sky-500 dark:text-white"
                      disabled={editRemoteFetching}
                      onClick={() => void handleFetchEditRemoteAssistants()}
                    >
                      {editRemoteFetching ? t("nb.remoteFetching") : t("nb.remoteFetchBtn")}
                    </GlassButton>
                  </div>
                  {isEditCoze ? (
                    <GlassInput
                      size="sm"
                      material="clear"
                      className="w-full"
                      value={editRemoteWorkspace}
                      onValueChange={setEditRemoteWorkspace}
                      placeholder={t("nb.remoteWorkspacePlaceholder")}
                      clearLabel={t("common.clear")}
                    />
                  ) : null}
                  {editRemoteHint ? (
                    <p
                      className={cn(
                        "rounded-xl px-2.5 py-1.5 text-xs",
                        editRemoteOk
                          ? "text-slate-700 dark:text-slate-300"
                          : "border border-rose-500/25 bg-rose-500/[0.08] text-rose-700 dark:text-rose-200",
                      )}
                    >
                      {editRemoteHint}
                    </p>
                  ) : null}
                  {editRemoteItems.length > 0 ? (
                    <div className="grid max-h-44 grid-cols-1 gap-1.5 overflow-y-auto sm:grid-cols-2">
                      {editRemoteItems.map((item) => {
                        const rawTarget = item.target_field || "";
                        const targetField =
                          rawTarget && rawTarget in editingProps
                            ? rawTarget
                            : "coze_bot_id" in editingProps
                              ? "coze_bot_id"
                              : "bot_id" in editingProps
                                ? "bot_id"
                                : "model";
                        const active = String(editValues[targetField] || "") === item.id;
                        return (
                          <button
                            key={`${item.workspace_id || ""}:${item.id}`}
                            type="button"
                            onClick={() => {
                              setEditValues((prev) => ({ ...prev, [targetField]: item.id }));
                              toast.success(t("nb.remotePickedToast", { name: item.name || item.id }));
                            }}
                            className={cn(
                              "cursor-pointer rounded-xl border px-3 py-2 text-left transition-colors",
                              active
                                ? "border-sky-500 bg-sky-500/15 text-sky-900 dark:text-sky-100"
                                : "border-slate-900/[0.08] bg-white/80 hover:border-sky-500/40 dark:border-white/[0.1] dark:bg-white/[0.05]",
                            )}
                          >
                            <div className="truncate text-xs font-semibold text-slate-900 dark:text-white">
                              {item.name || item.id}
                            </div>
                            <div className="truncate font-mono text-[10.5px] text-slate-500 dark:text-slate-400">
                              {item.id}
                              {item.workspace_name ? ` · ${item.workspace_name}` : ""}
                            </div>
                          </button>
                        );
                      })}
                    </div>
                  ) : null}
                </div>
              ) : null}

              {Object.keys(essentialProps).length > 0 ? (
                <div className="space-y-4">
                  <div className="text-[13px] font-semibold text-slate-800 dark:text-slate-200">
                    {t("bots.requiredSection")}
                  </div>
                  {renderSchemaFields({
                    properties: essentialProps,
                    required: editingRequired,
                    values: editValues,
                    secretConfigured: new Set(editingBot.secret_fields_configured || []),
                    clearSecrets,
                    onChange: (k, v) => setEditValues((prev) => ({ ...prev, [k]: v })),
                    onToggleClearSecret: (k) =>
                      setClearSecrets((prev) => {
                        const next = new Set(prev);
                        if (next.has(k)) next.delete(k);
                        else next.add(k);
                        return next;
                      }),
                    t,
                  })}
                </div>
              ) : null}

              {/* 高级参数折叠区 */}
              {advancedCount > 0 ? (
                <div className="space-y-3 border-t border-slate-900/[0.07] pt-3 dark:border-white/[0.08]">
                  <button
                    type="button"
                    onClick={() => setShowAdvanced((v) => !v)}
                    className="inline-flex cursor-pointer items-center gap-2 text-[13px] font-medium text-sky-700 hover:underline dark:text-sky-300"
                  >
                    <HugeiconsIcon icon={Wrench01Icon} className="size-4" />
                    <span>
                      {t("bots.advancedSection", { count: advancedCount })} (
                      {showAdvanced ? t("common.collapse") : t("common.expand")})
                    </span>
                  </button>
                  {showAdvanced ? (
                    <div className="space-y-4 pt-1">
                      {renderSchemaFields({
                        properties: advancedProps,
                        required: editingRequired,
                        values: editValues,
                        secretConfigured: new Set(editingBot.secret_fields_configured || []),
                        clearSecrets,
                        onChange: (k, v) => setEditValues((prev) => ({ ...prev, [k]: v })),
                        onToggleClearSecret: (k) =>
                          setClearSecrets((prev) => {
                            const next = new Set(prev);
                            if (next.has(k)) next.delete(k);
                            else next.add(k);
                            return next;
                          }),
                        t,
                      })}
                    </div>
                  ) : null}
                </div>
              ) : null}

              <GlassDialogFooter className="pt-2">
                <GlassDialogClose variant="quiet">{t("common.cancel")}</GlassDialogClose>
                <GlassActionButton
                  size="md"
                  material="tinted"
                  className="bg-slate-900 text-white dark:bg-sky-500 dark:text-white"
                  pendingLabel={t("common.saving")}
                  successLabel={t("common.saved")}
                  errorLabel={t("common.retry")}
                  resetAfter={1200}
                  onAction={handleSaveBot}
                >
                  {t("common.save")}
                </GlassActionButton>
              </GlassDialogFooter>
            </div>
          ) : null}
        </GlassDialogContent>
      </GlassDialog>

      {/* 下一代北桥：智能嗅探 + 本机自动发现 + 精选配方市场一键接入弹窗 */}
      <NorthbridgeAddBotDialog
        open={addOpen}
        onOpenChange={setAddOpen}
        existingBotIds={bots.map((b) => b.bot_id)}
        catalog={botsData?.northbridge}
        legacyTemplates={templates}
      />

      {/* 一次性 MCP 令牌弹窗 */}
      <GlassDialog
        open={Boolean(mcpTokenDialog)}
        onOpenChange={(open) => {
          if (!open) setMcpTokenDialog(null);
        }}
      >
        <GlassDialogContent className="w-[min(540px,92vw)] max-w-none p-6">
          {mcpTokenDialog ? (
            <div className="space-y-4">
              <GlassDialogTitle className="text-left text-lg">
                {t("bots.mcpTokenTitle")}
              </GlassDialogTitle>
              <GlassDialogDescription className="text-left">
                {t("bots.mcpTokenWarn")}
              </GlassDialogDescription>
              <GlassCard className="space-y-3 p-4" blur={6}>
                <CopyableBlock
                  label={t("bots.mcpEndpointLabel")}
                  value={mcpTokenDialog.mcpUrl}
                  copyTextLabel={t("common.copy")}
                  copiedLabel={t("common.copied")}
                />
                <CopyableBlock
                  label={t("bots.mcpTokenLabel")}
                  value={mcpTokenDialog.token}
                  copyTextLabel={t("common.copy")}
                  copiedLabel={t("common.copied")}
                />
              </GlassCard>
              <GlassDialogFooter>
                <GlassDialogClose variant="solid">{t("common.close")}</GlassDialogClose>
              </GlassDialogFooter>
            </div>
          ) : null}
        </GlassDialogContent>
      </GlassDialog>

      {/* 删除自定义 Bot 确认弹窗 */}
      <GlassDialog
        alert
        open={Boolean(deletingBot)}
        onOpenChange={(open) => {
          if (!open) setDeletingBot(null);
        }}
      >
        <GlassDialogContent>
          <GlassDialogTitle>{t("bots.deleteBtn")}</GlassDialogTitle>
          <GlassDialogDescription>
            {deletingBot
              ? t("bots.deleteConfirm", { name: deletingBot.display_name || deletingBot.bot_id })
              : ""}
          </GlassDialogDescription>
          <GlassDialogFooter>
            <GlassDialogClose variant="quiet">{t("common.cancel")}</GlassDialogClose>
            <GlassDialogClose variant="destructive" onClick={() => void handleConfirmDelete()}>
              {t("common.delete")}
            </GlassDialogClose>
          </GlassDialogFooter>
        </GlassDialogContent>
      </GlassDialog>
    </div>
  );
}
