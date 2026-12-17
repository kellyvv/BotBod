import { useEffect, useMemo, useRef, useState } from "react";
import { HugeiconsIcon } from "@hugeicons/react";
import {
  ArrowRight01Icon,
  BotIcon,
  CheckmarkCircle02Icon,
  CpuIcon,
  Link01Icon,
  RefreshIcon,
  SparklesIcon,
  Wrench01Icon,
} from "@hugeicons/core-free-icons";
import {
  GlassActionButton,
  GlassButton,
  GlassCard,
} from "@/components/liquid-glass";
import { COHESION, getGlassEngine } from "@/components/liquid-glass/engine";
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
  playAudioBase64,
  type BotTemplateItem,
  type DiscoveredBotCandidateItem,
  type GreetBotResponse,
  type NorthbridgeCatalogData,
  type NorthbridgeRecipeField,
  type NorthbridgeRecipeItem,
  type RemoteAssistantItem,
  type SniffUrlResponse,
} from "@/lib/consoleBridge";
import { useConsoleStore } from "@/lib/useConsoleStore";
import { cn } from "@/lib/utils";

interface NorthbridgeAddBotDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  existingBotIds: string[];
  catalog?: NorthbridgeCatalogData;
  legacyTemplates: BotTemplateItem[];
}

function makeUniqueBotId(base: string, existing: Set<string>): string {
  const clean = (base || "custom-bot")
    .toLowerCase()
    .replace(/[^a-z0-9-]+/g, "-")
    .replace(/^-+|-+$/g, "");
  const root = clean.length >= 3 ? clean.slice(0, 56) : `${clean || "bot"}-agent`;
  if (!existing.has(root)) return root;
  for (let i = 2; i <= 99; i += 1) {
    const candidate = `${root}-${i}`;
    if (!existing.has(candidate)) return candidate;
  }
  return `${root}-${Date.now().toString(36).slice(-4)}`;
}

export function NorthbridgeAddBotDialog({
  open,
  onOpenChange,
  existingBotIds,
  catalog,
  legacyTemplates,
}: NorthbridgeAddBotDialogProps) {
  const { api, lang, refreshAll, t } = useConsoleStore();
  const existingSet = useMemo(() => new Set(existingBotIds), [existingBotIds]);
  const scrollContainerRef = useRef<HTMLDivElement>(null);
  // 同步互斥锁：阻断同一事件循环或 React 重渲染前的极速双击与交替点击并发提交
  const submittingRef = useRef(false);

  const [step, setStep] = useState<"browse" | "configure" | "legacy">("browse");
  const [localCatalog, setLocalCatalog] = useState<NorthbridgeCatalogData | undefined>(catalog);
  const [activeCategory, setActiveCategory] = useState<string>("all");

  // 本机自动发现状态
  const [discovering, setDiscovering] = useState(false);
  const [discovered, setDiscovered] = useState<DiscoveredBotCandidateItem[]>([]);

  // Paste Anything 智能嗅探状态
  const [sniffUrl, setSniffUrl] = useState("");
  const [sniffApiKey, setSniffApiKey] = useState("");
  const [sniffing, setSniffing] = useState(false);
  const [sniffResult, setSniffResult] = useState<SniffUrlResponse | null>(null);

  // 已选配方配置状态
  const [selectedRecipe, setSelectedRecipe] = useState<NorthbridgeRecipeItem | null>(null);
  const [botId, setBotId] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [description, setDescription] = useState("");
  const [makeDefault, setMakeDefault] = useState(false);
  const [formValues, setFormValues] = useState<Record<string, unknown>>({});
  const [detectedModels, setDetectedModels] = useState<string[]>([]);
  const [showAdvanced, setShowAdvanced] = useState(false);

  // 凭据拉取远端账号下已有助手 / 模型列表状态
  const [remoteFetching, setRemoteFetching] = useState(false);
  const [remoteItems, setRemoteItems] = useState<RemoteAssistantItem[]>([]);
  const [remoteHint, setRemoteHint] = useState<string | null>(null);
  const [remoteOk, setRemoteOk] = useState(true);
  const [remoteWorkspaceId, setRemoteWorkspaceId] = useState("");

  // 一键打招呼验收反馈与提交互斥态
  const [greetResult, setGreetResult] = useState<GreetBotResponse | null>(null);
  const [createdBotId, setCreatedBotId] = useState<string | null>(null);
  const [botReady, setBotReady] = useState(false);
  const [savingOnly, setSavingOnly] = useState(false);
  const [greeting, setGreeting] = useState(false);

  // 传统底层模板兼容态
  const [legacyTplId, setLegacyTplId] = useState("");
  const [legacyConfig, setLegacyConfig] = useState<Record<string, unknown>>({});

  useEffect(() => {
    if (catalog) setLocalCatalog(catalog);
  }, [catalog]);

  useEffect(() => {
    if (!open) return;
    setStep("browse");
    setSniffResult(null);
    setGreetResult(null);
    setCreatedBotId(null);
    setBotReady(false);
    setSavingOnly(false);
    setGreeting(false);
    submittingRef.current = false;
    setShowAdvanced(false);

    // 若外部未附带配方目录，或语言切换后重新打开，主动按当前语言拉取最新配方目录
    if (!catalog) {
      void api
        .getNorthbridgeRecipes()
        .then((res) => setLocalCatalog(res))
        .catch(() => {});
    }

    // 打开弹窗即后台静默扫描本机 CLI 与本地端口服务
    setDiscovering(true);
    void api
      .discoverLocalBots()
      .then((res) => setDiscovered(res.candidates || []))
      .catch(() => setDiscovered([]))
      .finally(() => setDiscovering(false));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, lang]);

  // 弹窗打开期间暂停跨按钮液态融桥，防止窄屏下弹窗底部按钮与背后被遮罩覆盖的页面卡片按钮重叠时发生融桥破形；关闭或卸载时原样恢复
  useEffect(() => {
    if (!open) return;
    const prevCohesion = COHESION.on;
    COHESION.on = false;
    getGlassEngine()?.wake();
    return () => {
      COHESION.on = prevCohesion;
      getGlassEngine()?.wake();
    };
  }, [open]);

  // 切换浏览、配置或传统模板步骤时复位内部滚动位置，避免沿用上一步滚动偏移导致表单顶部字段被卷出视口
  useEffect(() => {
    if (!open) return;
    if (scrollContainerRef.current) {
      scrollContainerRef.current.scrollTop = 0;
    }
  }, [open, step, selectedRecipe?.id]);

  useEffect(() => {
    if (!legacyTplId && legacyTemplates.length > 0) {
      setLegacyTplId(legacyTemplates[0].template_id);
    }
  }, [legacyTemplates, legacyTplId]);

  const recipes = localCatalog?.recipes || [];
  const categories = localCatalog?.categories || [];

  const filteredRecipes = useMemo(() => {
    if (activeCategory === "all") return recipes;
    return recipes.filter((r) => r.category === activeCategory);
  }, [recipes, activeCategory]);

  const selectRecipeForConfig = (
    recipe: NorthbridgeRecipeItem,
    opts?: {
      displayName?: string;
      suggestedId?: string;
      prefill?: Record<string, unknown>;
      models?: string[];
      description?: string;
    },
  ) => {
    const initialVals: Record<string, unknown> = {};
    for (const field of recipe.fields || []) {
      if (field.default !== undefined && field.default !== null) {
        initialVals[field.key] = field.default;
      }
    }
    if (opts?.prefill) {
      for (const [k, v] of Object.entries(opts.prefill)) {
        if (v !== undefined && v !== null && v !== "") {
          initialVals[k] = v;
        }
      }
    }
    setSelectedRecipe(recipe);
    setBotId(makeUniqueBotId(opts?.suggestedId || recipe.suggested_bot_id || recipe.id, existingSet));
    setDisplayName(opts?.displayName || recipe.name);
    setDescription(opts?.description || recipe.description || "");
    setFormValues(initialVals);
    setDetectedModels(opts?.models || []);
    setRemoteItems([]);
    setRemoteHint(null);
    setRemoteOk(true);
    setRemoteWorkspaceId("");
    setMakeDefault(existingBotIds.length === 0);
    setShowAdvanced(false);
    setGreetResult(null);
    setCreatedBotId(null);
    setBotReady(false);
    setStep("configure");
  };

  const handleRunDiscover = async () => {
    setDiscovering(true);
    try {
      const res = await api.discoverLocalBots();
      setDiscovered(res.candidates || []);
      toast.success(
        res.count > 0 ? t("nb.discoverFoundToast", { count: res.count }) : t("nb.discoverNoneToast"),
      );
    } catch (err) {
      toast.error(err instanceof Error ? err.message : t("nb.discoverFailedToast"));
    } finally {
      setDiscovering(false);
    }
  };

  const handleSniffUrl = async () => {
    const cleaned = sniffUrl.trim();
    if (!/^https?:\/\//i.test(cleaned)) {
      toast.error(t("nb.sniffInvalidUrl"));
      return;
    }
    setSniffing(true);
    try {
      const res = await api.sniffBotUrl({
        url: cleaned,
        api_key: sniffApiKey.trim() || undefined,
      });
      setSniffResult(res);
      const matched = recipes.find((r) => r.id === res.recipe_id);
      if (matched) {
        toast.success(res.summary || t("nb.sniffMatchedToast", { name: matched.name }));
        selectRecipeForConfig(matched, {
          displayName: res.display_name || matched.name,
          suggestedId: res.suggested_bot_id || matched.suggested_bot_id,
          prefill: res.prefill,
          models: res.models || [],
          description: res.agent_card?.description || matched.description,
        });
      } else {
        toast.info(res.summary || t("nb.sniffFallbackToast"));
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : t("nb.sniffFailedToast"));
    } finally {
      setSniffing(false);
    }
  };

  const handleSelectDiscovered = (cand: DiscoveredBotCandidateItem) => {
    const matched = recipes.find((r) => r.id === cand.recipe_id);
    if (!matched) {
      toast.error(t("nb.recipeMissingToast", { id: cand.recipe_id }));
      return;
    }
    selectRecipeForConfig(matched, {
      displayName: cand.display_name,
      suggestedId: cand.suggested_bot_id,
      prefill: cand.prefill,
      models: cand.models || [],
      description: cand.description,
    });
  };

  const submitRecipeBot = async ({ runGreet }: { runGreet: boolean }) => {
    if (!selectedRecipe) return;
    const cleanId = botId.trim().toLowerCase();
    if (!/^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$/.test(cleanId)) {
      toast.error(t("nb.botIdInvalid"));
      throw new Error("invalid bot_id");
    }

    // 校验必填项（已创建后的二次更新允许保留已保存的 writeOnly 秘密字段）
    for (const field of selectedRecipe.fields || []) {
      if (!field.required) continue;
      if (createdBotId && field.secret) continue;
      const val = formValues[field.key];
      if (val === undefined || val === null || String(val).trim() === "") {
        toast.error(t("nb.requiredMissing", { label: field.label }));
        throw new Error(`missing required field: ${field.key}`);
      }
    }

    const cleanConfig: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(formValues)) {
      if (typeof v === "number" && !Number.isFinite(v)) continue;
      if (v !== "" && v !== undefined && v !== null) {
        cleanConfig[k] = v;
      }
    }

    // 首次创建走 createBot；已创建后用户修改表单再重试时走 updateBot 热更新配置，避免重复报错或沿用旧错误配置
    let targetId = createdBotId;
    if (!targetId) {
      const created = (await api.createBot({
        bot_id: cleanId,
        recipe_id: selectedRecipe.id,
        display_name: displayName.trim() || selectedRecipe.name,
        description: description.trim() || selectedRecipe.description,
        enabled: true,
        config: cleanConfig,
        make_default: makeDefault,
      })) as { ok?: boolean; error?: string | null };
      targetId = cleanId;
      setCreatedBotId(cleanId);
      await refreshAll(true);
      if (created && created.ok === false) {
        const errMsg = created.error || t("nb.reloadFailed");
        setBotReady(false);
        toast.error(errMsg);
        if (runGreet) {
          setGreetResult({
            ok: false,
            bot_id: cleanId,
            latency_ms: 0,
            reply_text: "",
            detail: errMsg,
          });
        }
        throw new Error("bot_reload_failed");
      }
      setBotReady(true);
    } else {
      const updated = (await api.updateBot(targetId, {
        enabled: true,
        config: cleanConfig,
        make_default: makeDefault,
      })) as { ok?: boolean; error?: string | null };
      await refreshAll(true);
      if (updated && updated.ok === false) {
        const errMsg = updated.error || t("nb.updateReloadFailed");
        setBotReady(false);
        toast.error(errMsg);
        if (runGreet) {
          setGreetResult({
            ok: false,
            bot_id: targetId,
            latency_ms: 0,
            reply_text: "",
            detail: errMsg,
          });
        }
        throw new Error("bot_reload_failed");
      }
      setBotReady(true);
    }

    if (!runGreet) {
      toast.success(t("nb.connectedToast", { name: displayName.trim() || selectedRecipe.name }));
      onOpenChange(false);
      return;
    }

    // 执行一键打招呼端到端真实语音验收闭环
    const res = await api.greetBot(targetId, { speak_on_device: true });
    setGreetResult(res);
    if (res.ok) {
      if (res.tts?.audio_base64) {
        playAudioBase64(res.tts.audio_base64, res.tts.mime_type || "audio/wav");
      }
      toast.success(res.detail || t("nb.greetSuccessToast"));
    } else {
      toast.error(res.detail || t("nb.greetNoReplyToast"));
      throw new Error("bot_greet_failed");
    }
  };

  const handleSaveOnly = async () => {
    if (submittingRef.current || savingOnly || greeting) return;
    submittingRef.current = true;
    setSavingOnly(true);
    try {
      await submitRecipeBot({ runGreet: false });
    } catch (err) {
      const msg = err instanceof Error ? err.message : "";
      if (
        msg !== "invalid bot_id" &&
        !msg.startsWith("missing required field:") &&
        msg !== "bot_reload_failed"
      ) {
        toast.error(msg || t("nb.saveFailedToast"));
      }
    } finally {
      submittingRef.current = false;
      setSavingOnly(false);
    }
  };

  const handleConnectAndGreet = async () => {
    if (submittingRef.current || savingOnly || greeting) {
      throw new Error("submission_in_progress");
    }
    submittingRef.current = true;
    setGreeting(true);
    try {
      await submitRecipeBot({ runGreet: true });
    } catch (err) {
      const msg = err instanceof Error ? err.message : "";
      if (
        msg !== "invalid bot_id" &&
        !msg.startsWith("missing required field:") &&
        msg !== "bot_reload_failed" &&
        msg !== "bot_greet_failed" &&
        msg !== "submission_in_progress"
      ) {
        toast.error(msg || t("nb.connectFailedToast"));
      }
      throw err;
    } finally {
      submittingRef.current = false;
      setGreeting(false);
    }
  };

  const handleSubmitLegacy = async () => {
    if (submittingRef.current) {
      throw new Error("submission_in_progress");
    }
    const cleanId = botId.trim().toLowerCase();
    if (!/^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$/.test(cleanId)) {
      toast.error(t("bots.addIdInvalid"));
      throw new Error("invalid legacy bot_id");
    }
    const cleanConfig: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(legacyConfig)) {
      if (v !== "" && v !== undefined) cleanConfig[k] = v;
    }
    submittingRef.current = true;
    try {
      await api.createBot({
        bot_id: cleanId,
        template_id: legacyTplId || legacyTemplates[0]?.template_id || "generic-webhook",
        display_name: displayName.trim() || cleanId,
        description: description.trim(),
        enabled: true,
        config: cleanConfig,
        make_default: makeDefault,
      });
      await refreshAll(true);
      toast.success(t("bots.addCreated", { name: displayName.trim() || cleanId }));
      onOpenChange(false);
    } finally {
      submittingRef.current = false;
    }
  };

  const renderRecipeField = (field: NorthbridgeRecipeField) => {
    const val = formValues[field.key];
    if (field.type === "boolean") {
      return (
        <div
          key={field.key}
          className="flex items-center justify-between gap-4 rounded-2xl border border-slate-900/[0.06] bg-white/50 px-4 py-3 dark:border-white/[0.08] dark:bg-white/[0.03]"
        >
          <div className="min-w-0">
            <div className="text-[13px] font-medium text-slate-900 dark:text-slate-100">
              {field.label}
            </div>
            {field.description ? (
              <div className="text-xs text-slate-500 dark:text-slate-400">{field.description}</div>
            ) : null}
          </div>
          <Switch
            checked={Boolean(val)}
            onChange={(next) => setFormValues((prev) => ({ ...prev, [field.key]: next }))}
            label=""
            size="sm"
            color="#0284c7"
          />
        </div>
      );
    }

    if (Array.isArray(field.enum) && field.enum.length > 0) {
      return (
        <div key={field.key} className="space-y-1">
          <GlassSelect
            label={`${field.label}${field.required ? " *" : ""}`}
            className="w-full"
            value={String(val ?? field.default ?? field.enum[0])}
            onValueChange={(next) => setFormValues((prev) => ({ ...prev, [field.key]: next ?? "" }))}
            options={field.enum.map((opt) => ({ value: opt, label: opt }))}
          />
          {field.description ? (
            <p className="text-xs text-slate-500 dark:text-slate-400">{field.description}</p>
          ) : null}
        </div>
      );
    }

    return (
      <div key={field.key} className="space-y-1.5">
        <div className="flex items-center justify-between gap-2">
          <span className="text-[13px] font-medium text-slate-800 dark:text-slate-200">
            {field.label}
            {field.required ? <span className="ml-1 text-rose-500">*</span> : null}
          </span>
          {field.secret ? (
            <span className="text-[11px] text-slate-400">{t("nb.secretEncryptedHint")}</span>
          ) : null}
        </div>
        <GlassInput
          size="md"
          material="clear"
          type={
            field.secret
              ? "password"
              : field.type === "integer" || field.type === "number"
                ? "number"
                : "text"
          }
          className="w-full min-w-0"
          value={val === undefined || val === null ? "" : String(val)}
          onValueChange={(next) =>
            setFormValues((prev) => {
              if (field.type === "integer" || field.type === "number") {
                if (next === "") return { ...prev, [field.key]: "" };
                const num = Number(next);
                return { ...prev, [field.key]: Number.isFinite(num) ? num : "" };
              }
              return { ...prev, [field.key]: next };
            })
          }
          placeholder={field.placeholder || field.description || ""}
          clearLabel={t("common.clear")}
        />
        {field.key === "model" && detectedModels.length > 0 ? (
          <div className="flex flex-wrap gap-1.5 pt-1">
            {detectedModels.slice(0, 8).map((m) => (
              <button
                key={m}
                type="button"
                onClick={() => setFormValues((prev) => ({ ...prev, model: m }))}
                className={cn(
                  "cursor-pointer rounded-full px-2.5 py-0.5 font-mono text-[11px] transition-colors",
                  String(val || "") === m
                    ? "bg-sky-600 text-white"
                    : "bg-slate-900/[0.06] text-slate-700 hover:bg-sky-500/15 dark:bg-white/10 dark:text-slate-200",
                )}
              >
                {m}
              </button>
            ))}
          </div>
        ) : null}
        {field.description ? (
          <p className="text-xs leading-snug text-slate-500 dark:text-slate-400">
            {field.description}
          </p>
        ) : null}
      </div>
    );
  };

  const canFetchRemoteAssistants = Boolean(
    selectedRecipe &&
      [
        "coze-api",
        "openclaw",
        "openai-compatible",
        "ollama",
        "open-webui",
        "fastgpt",
        "gemini-direct",
      ].includes(selectedRecipe.id),
  );

  const handleFetchRemoteAssistants = async () => {
    if (!selectedRecipe) return;
    setRemoteFetching(true);
    setRemoteHint(null);
    try {
      const baseUrl = String(
        formValues.base_url || formValues.api_base || formValues.api_base_url || "",
      ).trim();
      const apiKey = String(
        formValues.api_key ||
          formValues.token ||
          formValues.access_token ||
          formValues.auth_token ||
          "",
      ).trim();
      const res = await api.listRemoteAssistants({
        recipe_id: selectedRecipe.id,
        base_url: baseUrl || undefined,
        api_key: apiKey || undefined,
        workspace_id: remoteWorkspaceId.trim() || undefined,
      });
      setRemoteItems(res.items || []);
      setRemoteHint(res.detail || null);
      setRemoteOk(Boolean(res.ok));
      if (res.ok && res.supported && (res.items || []).length > 0) {
        if (res.target_field === "model") {
          setDetectedModels((res.items || []).map((item) => item.id));
        }
        toast.success(res.detail);
      } else if (!res.ok) {
        toast.error(res.detail || t("nb.remoteFetchFailed"));
      } else {
        toast.info(res.detail || t("nb.remoteManualFallback"));
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : t("nb.remoteFetchFailed");
      setRemoteOk(false);
      setRemoteHint(msg);
      toast.error(msg);
    } finally {
      setRemoteFetching(false);
    }
  };

  const handlePickRemoteAssistant = (item: RemoteAssistantItem) => {
    if (!selectedRecipe) return;
    const targetField =
      item.target_field || (selectedRecipe.id === "coze-api" ? "coze_bot_id" : "model");
    setFormValues((prev) => ({ ...prev, [targetField]: item.id }));
    if (item.name && (!displayName.trim() || displayName.trim() === selectedRecipe.name)) {
      setDisplayName(item.name);
    }
    if (item.suggested_bot_id && !createdBotId) {
      setBotId(makeUniqueBotId(item.suggested_bot_id, existingSet));
    }
    toast.success(t("nb.remotePickedToast", { name: item.name || item.id }));
  };

  const primaryFields = (selectedRecipe?.fields || []).filter((f) => !f.advanced);
  const advancedFields = (selectedRecipe?.fields || []).filter((f) => f.advanced);
  const activeLegacyTpl =
    legacyTemplates.find((item) => item.template_id === legacyTplId) || legacyTemplates[0];

  return (
    <GlassDialog open={open} onOpenChange={onOpenChange}>
      <GlassDialogContent className="w-[min(820px,calc(100vw-1.5rem))] max-w-none px-3.5 py-5 sm:px-4 sm:py-6">
        <div className="flex max-h-[calc(88dvh-2.5rem)] min-w-0 flex-col gap-4">
          {/* 弹窗头部：显式抵消描述默认负上边距，保持舒展清晰的垂直呼吸感 */}
          <div className="shrink-0 space-y-2 px-2.5 pt-1.5">
            <GlassDialogTitle className="flex items-center gap-2.5 text-left text-lg leading-snug sm:text-xl">
              <HugeiconsIcon
                icon={SparklesIcon}
                className="size-5 shrink-0 text-sky-600 dark:text-sky-400"
              />
              <span className="min-w-0">
                {step === "browse"
                  ? t("nb.titleBrowse")
                  : step === "configure" && selectedRecipe
                    ? t("nb.titleConfigure", { name: selectedRecipe.name })
                    : t("nb.titleLegacy")}
              </span>
            </GlassDialogTitle>
            <GlassDialogDescription className="mt-0! text-left text-[13.5px] leading-relaxed sm:text-sm">
              {step === "browse"
                ? t("nb.descBrowse")
                : step === "configure" && selectedRecipe
                  ? selectedRecipe.description
                  : t("nb.descLegacy")}
            </GlassDialogDescription>
          </div>

          {/* 内部独立滚动容器：外层仅纵向滚动，内层通过 overflow-x-clip 裁切 WebGL 阴影外扩，彻底消除 scrollWidth 横向溢出 */}
          <div
            ref={scrollContainerRef}
            className="bb-scroll min-h-0 min-w-0 flex-1 overflow-x-hidden overflow-y-auto"
          >
            <div className="min-w-0 overflow-x-clip px-2.5 py-1">
            {/* 视图一：自动发现 + 智能 URL 嗅探 + 配方市场墙 */}
            {step === "browse" ? (
              <div className="min-w-0 space-y-5">
                {/* 1. 本机与局域网现成 Bot 自动发现（底色置于兄弟装饰层，避免液态玻璃误采样半透明天蓝） */}
                <div className="relative rounded-2xl border border-sky-500/20 p-4 dark:border-sky-400/20">
                  <div
                    aria-hidden
                    className="pointer-events-none absolute inset-0 rounded-[inherit] bg-sky-500/[0.05] dark:bg-sky-400/[0.06]"
                  />
                  <div className="relative min-w-0">
                    <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                      <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-[13px] font-semibold text-slate-900 dark:text-white">
                        <HugeiconsIcon
                          icon={CpuIcon}
                          className="size-4 shrink-0 text-sky-600 dark:text-sky-400"
                        />
                        <span>{t("nb.discoverTitle")}</span>
                        <span className="shrink-0 whitespace-nowrap rounded-full bg-sky-500/15 px-2 py-0.5 text-[11px] font-medium text-sky-700 dark:text-sky-300">
                          {discovering
                            ? t("nb.discoverScanning")
                            : t("nb.discoverReadyCount", { count: discovered.length })}
                        </span>
                      </div>
                      <GlassButton
                        size="sm"
                        material="tinted"
                        className="shrink-0 bg-slate-900/[0.07] text-slate-800 hover:bg-slate-900/[0.12] dark:bg-white/[0.12] dark:text-slate-100 dark:hover:bg-white/[0.18]"
                        disabled={discovering}
                        icon={<HugeiconsIcon icon={RefreshIcon} />}
                        iconPosition="start"
                        onClick={() => void handleRunDiscover()}
                      >
                        {t("nb.discoverRescan")}
                      </GlassButton>
                    </div>

                    {discovered.length === 0 ? (
                      <p className="text-xs text-slate-600 dark:text-slate-400">
                        {discovering ? t("nb.discoverScanningHint") : t("nb.discoverEmptyHint")}
                      </p>
                    ) : (
                      <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                        {discovered.map((cand) => (
                          <button
                            key={cand.id}
                            type="button"
                            onClick={() => handleSelectDiscovered(cand)}
                            className="group flex min-w-0 cursor-pointer items-center justify-between gap-3 rounded-2xl border border-slate-900/[0.07] bg-white/80 px-3.5 py-3 text-left transition-all hover:border-sky-500/40 hover:bg-white dark:border-white/[0.09] dark:bg-white/[0.05] dark:hover:bg-white/[0.09]"
                          >
                            <div className="min-w-0 space-y-0.5">
                              <div className="flex items-center gap-2">
                                <span className="truncate text-[13px] font-semibold text-slate-900 dark:text-white">
                                  {cand.display_name}
                                </span>
                                <span className="shrink-0 whitespace-nowrap rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10px] font-semibold text-emerald-700 dark:text-emerald-300">
                                  {cand.driver_label}
                                </span>
                              </div>
                              <div className="truncate text-[11px] text-slate-500 dark:text-slate-400">
                                {cand.detected_detail}
                              </div>
                            </div>
                            <span className="inline-flex shrink-0 items-center gap-1 text-xs font-semibold text-sky-700 group-hover:translate-x-0.5 dark:text-sky-300">
                              {t("nb.discoverAdopt")}
                              <HugeiconsIcon icon={ArrowRight01Icon} className="size-3.5" />
                            </span>
                          </button>
                        ))}
                      </div>
                    )}
                  </div>
                </div>

                {/* 2. 智能地址嗅探栏（底色置于兄弟装饰层，避免暗色模式误判浅底导致输入框反白发灰） */}
                <div className="relative rounded-2xl border border-slate-900/[0.08] p-4 dark:border-white/[0.09]">
                  <div
                    aria-hidden
                    className="pointer-events-none absolute inset-0 rounded-[inherit] bg-white/60 dark:bg-white/[0.03]"
                  />
                  <div className="relative min-w-0 space-y-2.5">
                    <div className="flex items-center gap-2 text-[13px] font-semibold text-slate-900 dark:text-white">
                      <HugeiconsIcon
                        icon={Link01Icon}
                        className="size-4 shrink-0 text-indigo-600 dark:text-indigo-400"
                      />
                      <span>{t("nb.sniffTitle")}</span>
                    </div>
                    <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-[minmax(0,1fr)_180px_auto]">
                      <GlassInput
                        size="md"
                        material="clear"
                        className="w-full min-w-0"
                        value={sniffUrl}
                        onValueChange={setSniffUrl}
                        placeholder={t("nb.sniffUrlPlaceholder")}
                        clearLabel={t("common.clear")}
                      />
                      <GlassInput
                        size="md"
                        material="clear"
                        type="password"
                        className="w-full min-w-0"
                        value={sniffApiKey}
                        onValueChange={setSniffApiKey}
                        placeholder={t("nb.sniffKeyPlaceholder")}
                        clearLabel={t("common.clear")}
                      />
                      <GlassButton
                        size="md"
                        material="tinted"
                        className="w-full bg-slate-900 text-white sm:w-auto dark:bg-sky-500 dark:text-white"
                        disabled={sniffing || !sniffUrl.trim()}
                        onClick={() => void handleSniffUrl()}
                      >
                        {sniffing ? t("nb.sniffRunning") : t("nb.sniffBtn")}
                      </GlassButton>
                    </div>
                    {sniffResult ? (
                      <p className="text-xs text-sky-700 dark:text-sky-300">{sniffResult.summary}</p>
                    ) : null}
                  </div>
                </div>

                {/* 3. 按场景分组的精选配方市场墙 */}
                <div className="min-w-0 space-y-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="text-[13px] font-semibold text-slate-900 dark:text-white">
                      {t("nb.marketTitle", { count: recipes.length })}
                    </div>
                    <button
                      type="button"
                      onClick={() => {
                        setBotId(makeUniqueBotId("my-custom-bot", existingSet));
                        setDisplayName("");
                        setDescription("");
                        setLegacyConfig({});
                        setStep("legacy");
                      }}
                      className="cursor-pointer text-xs font-medium text-slate-500 hover:text-sky-700 hover:underline dark:text-slate-400 dark:hover:text-sky-300"
                    >
                      {t("nb.useLegacyLink")}
                    </button>
                  </div>

                  <div className="flex flex-wrap gap-1.5">
                    <button
                      type="button"
                      onClick={() => setActiveCategory("all")}
                      className={cn(
                        "cursor-pointer rounded-full px-3 py-1 text-xs font-medium transition-colors",
                        activeCategory === "all"
                          ? "bg-slate-900 text-white dark:bg-sky-500 dark:text-white"
                          : "bg-slate-900/[0.06] text-slate-700 hover:bg-slate-900/[0.1] dark:bg-white/10 dark:text-slate-300",
                      )}
                    >
                      {t("nb.categoryAll", { count: recipes.length })}
                    </button>
                    {categories.map((cat) => (
                      <button
                        key={cat.id}
                        type="button"
                        onClick={() => setActiveCategory(cat.id)}
                        className={cn(
                          "cursor-pointer rounded-full px-3 py-1 text-xs font-medium transition-colors",
                          activeCategory === cat.id
                            ? "bg-slate-900 text-white dark:bg-sky-500 dark:text-white"
                            : "bg-slate-900/[0.06] text-slate-700 hover:bg-slate-900/[0.1] dark:bg-white/10 dark:text-slate-300",
                        )}
                      >
                        {cat.title}
                      </button>
                    ))}
                  </div>

                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
                    {filteredRecipes.map((recipe) => (
                      <button
                        key={recipe.id}
                        type="button"
                        onClick={() => selectRecipeForConfig(recipe)}
                        className="group flex min-w-0 cursor-pointer flex-col justify-between gap-2.5 rounded-2xl border border-slate-900/[0.08] bg-white/70 p-4 text-left transition-all hover:border-sky-500/40 hover:bg-white hover:shadow-sm dark:border-white/[0.09] dark:bg-white/[0.04] dark:hover:bg-white/[0.08]"
                      >
                        <div className="min-w-0 space-y-1.5">
                          <div className="flex items-start justify-between gap-2">
                            <span className="min-w-0 break-words text-[14px] font-semibold text-slate-900 dark:text-white">
                              {recipe.name}
                            </span>
                            <span className="shrink-0 whitespace-nowrap rounded-full bg-sky-500/12 px-2 py-0.5 text-[10px] font-semibold text-sky-700 dark:bg-sky-400/20 dark:text-sky-300">
                              {recipe.driver_label}
                            </span>
                          </div>
                          <p className="line-clamp-2 text-xs leading-relaxed text-slate-600 dark:text-slate-300">
                            {recipe.description}
                          </p>
                        </div>
                        <div className="flex flex-wrap gap-1 pt-0.5">
                          {(recipe.tags || []).slice(0, 3).map((tag) => (
                            <span
                              key={tag}
                              className="rounded-md bg-slate-900/[0.05] px-1.5 py-0.5 text-[10px] text-slate-500 dark:bg-white/[0.08] dark:text-slate-400"
                            >
                              {tag}
                            </span>
                          ))}
                        </div>
                      </button>
                    ))}
                  </div>
                </div>
              </div>
            ) : null}

            {/* 视图二：极简 1～2 字段填表 + 一键打招呼端到端闭环 */}
            {step === "configure" && selectedRecipe ? (
              <div className="min-w-0 space-y-4">
                <div className="flex flex-wrap items-center justify-between gap-2 rounded-2xl border border-slate-900/[0.07] bg-white/55 px-4 py-3 dark:border-white/[0.08] dark:bg-white/[0.03]">
                  <div className="flex min-w-0 flex-wrap items-center gap-2">
                    <HugeiconsIcon
                      icon={BotIcon}
                      className="size-4 shrink-0 text-sky-600 dark:text-sky-400"
                    />
                    <span className="text-sm font-semibold text-slate-900 dark:text-white">
                      {selectedRecipe.name}
                    </span>
                    <span className="shrink-0 whitespace-nowrap rounded-full bg-sky-500/15 px-2.5 py-0.5 text-[11px] font-semibold text-sky-700 dark:text-sky-300">
                      {selectedRecipe.driver_label}
                    </span>
                  </div>
                  <button
                    type="button"
                    disabled={savingOnly || greeting}
                    onClick={() => {
                      setCreatedBotId(null);
                      setBotReady(false);
                      setGreetResult(null);
                      setSavingOnly(false);
                      setGreeting(false);
                      submittingRef.current = false;
                      setStep("browse");
                    }}
                    className="shrink-0 cursor-pointer text-xs font-medium text-sky-700 hover:underline disabled:cursor-not-allowed disabled:opacity-40 dark:text-sky-300"
                  >
                    {t("nb.changeRecipe")}
                  </button>
                </div>

                {selectedRecipe.onboarding_hint ? (
                  <div className="rounded-2xl border border-amber-500/25 bg-amber-500/[0.08] px-4 py-3 text-xs leading-relaxed text-amber-800 dark:text-amber-200">
                    {selectedRecipe.onboarding_hint}
                  </div>
                ) : null}

                {sniffResult?.agent_card?.skills?.length ? (
                  <GlassCard className="space-y-2 p-3.5" blur={6}>
                    <div className="text-xs font-semibold text-slate-800 dark:text-slate-200">
                      {t("nb.a2aSkillsTitle", { count: sniffResult.agent_card.skills.length })}
                    </div>
                    <div className="flex flex-wrap gap-1.5">
                      {sniffResult.agent_card.skills.slice(0, 8).map((s) => (
                        <span
                          key={s.id || s.name}
                          className="rounded-full bg-indigo-500/12 px-2.5 py-0.5 text-[11px] font-medium text-indigo-700 dark:text-indigo-300"
                        >
                          {s.name}
                        </span>
                      ))}
                    </div>
                  </GlassCard>
                ) : null}

                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                  <label className="block min-w-0 space-y-1.5">
                    <span className="block text-[13px] font-medium text-slate-700 dark:text-slate-300">
                      {t("nb.displayNameLabel")}
                    </span>
                    <GlassInput
                      size="md"
                      material="clear"
                      className="w-full min-w-0"
                      value={displayName}
                      onValueChange={setDisplayName}
                      placeholder={selectedRecipe.name}
                      clearLabel={t("common.clear")}
                    />
                  </label>
                  <label className="block min-w-0 space-y-1.5">
                    <span className="block text-[13px] font-medium text-slate-700 dark:text-slate-300">
                      {t("nb.botIdLabel")}
                    </span>
                    <GlassInput
                      size="md"
                      material="clear"
                      className="w-full min-w-0"
                      value={botId}
                      onValueChange={setBotId}
                      placeholder={selectedRecipe.suggested_bot_id}
                      clearLabel={t("common.clear")}
                    />
                  </label>
                </div>

                {/* 核心极简必填字段 */}
                {primaryFields.length > 0 ? (
                  <div className="space-y-3.5 border-t border-slate-900/[0.07] pt-3.5 dark:border-white/[0.08]">
                    {primaryFields.map((field) => renderRecipeField(field))}
                  </div>
                ) : null}

                {/* 填写凭据后一键拉取远端账号下已有助手 / 模型列表并点选填充 */}
                {canFetchRemoteAssistants ? (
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
                        disabled={remoteFetching}
                        onClick={() => void handleFetchRemoteAssistants()}
                      >
                        {remoteFetching ? t("nb.remoteFetching") : t("nb.remoteFetchBtn")}
                      </GlassButton>
                    </div>
                    {selectedRecipe.id === "coze-api" ? (
                      <GlassInput
                        size="sm"
                        material="clear"
                        className="w-full"
                        value={remoteWorkspaceId}
                        onValueChange={setRemoteWorkspaceId}
                        placeholder={t("nb.remoteWorkspacePlaceholder")}
                        clearLabel={t("common.clear")}
                      />
                    ) : null}
                    {remoteHint ? (
                      <p
                        className={cn(
                          "rounded-xl px-2.5 py-1.5 text-xs",
                          remoteOk
                            ? "text-slate-700 dark:text-slate-300"
                            : "border border-rose-500/25 bg-rose-500/[0.08] text-rose-700 dark:text-rose-200",
                        )}
                      >
                        {remoteHint}
                      </p>
                    ) : null}
                    {remoteItems.length > 0 ? (
                      <div className="grid max-h-44 grid-cols-1 gap-1.5 overflow-y-auto sm:grid-cols-2">
                        {remoteItems.map((item) => {
                          const targetField =
                            item.target_field ||
                            (selectedRecipe.id === "coze-api" ? "coze_bot_id" : "model");
                          const selected = String(formValues[targetField] || "") === item.id;
                          return (
                            <button
                              key={`${item.workspace_id || ""}:${item.id}`}
                              type="button"
                              onClick={() => handlePickRemoteAssistant(item)}
                              className={cn(
                                "cursor-pointer rounded-xl border px-3 py-2 text-left transition-colors",
                                selected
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
                              {item.description ? (
                                <div className="truncate text-[10.5px] text-slate-500 dark:text-slate-400">
                                  {item.description}
                                </div>
                              ) : null}
                            </button>
                          );
                        })}
                      </div>
                    ) : null}
                  </div>
                ) : selectedRecipe.driver === "http-declarative" ? (
                  <p className="rounded-xl border border-slate-900/[0.07] bg-white/50 px-3.5 py-2 text-xs text-slate-600 dark:border-white/[0.08] dark:bg-white/[0.03] dark:text-slate-400">
                    {t("nb.remoteManualFallback")}
                  </p>
                ) : null}

                {/* 设为默认主力 Bot */}
                <div className="flex items-center justify-between gap-4 rounded-2xl border border-slate-900/[0.06] bg-white/50 px-4 py-3 dark:border-white/[0.08] dark:bg-white/[0.03]">
                  <div className="min-w-0">
                    <div className="text-[13px] font-medium text-slate-900 dark:text-slate-100">
                      {t("nb.makeDefaultTitle")}
                    </div>
                    <div className="text-xs text-slate-500 dark:text-slate-400">
                      {t("nb.makeDefaultDesc")}
                    </div>
                  </div>
                  <Switch
                    checked={makeDefault}
                    onChange={setMakeDefault}
                    label=""
                    size="sm"
                    color="#0284c7"
                  />
                </div>

                {/* 折叠高级选项 */}
                {advancedFields.length > 0 ? (
                  <div className="space-y-3 border-t border-slate-900/[0.07] pt-3 dark:border-white/[0.08]">
                    <button
                      type="button"
                      onClick={() => setShowAdvanced((v) => !v)}
                      className="inline-flex cursor-pointer items-center gap-2 text-xs font-medium text-sky-700 hover:underline dark:text-sky-300"
                    >
                      <HugeiconsIcon icon={Wrench01Icon} className="size-3.5" />
                      <span>
                        {t("nb.advancedParams", { count: advancedFields.length })} (
                        {showAdvanced ? t("common.collapse") : t("common.expand")})
                      </span>
                    </button>
                    {showAdvanced ? (
                      <div className="space-y-3.5 pt-1">
                        {advancedFields.map((field) => renderRecipeField(field))}
                      </div>
                    ) : null}
                  </div>
                ) : null}

                {/* 打招呼语音验收结果卡片 */}
                {greetResult ? (
                  <div
                    className={cn(
                      "space-y-1.5 rounded-2xl border px-4 py-3 text-xs",
                      greetResult.ok
                        ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-800 dark:text-emerald-200"
                        : "border-rose-500/30 bg-rose-500/10 text-rose-800 dark:text-rose-200",
                    )}
                  >
                    <div className="flex items-center gap-1.5 font-semibold">
                      <HugeiconsIcon icon={CheckmarkCircle02Icon} className="size-4 shrink-0" />
                      <span className="min-w-0 break-words">{greetResult.detail}</span>
                    </div>
                    {greetResult.reply_text ? (
                      <p className="break-words rounded-xl bg-white/60 px-3 py-2 text-[13px] text-slate-900 dark:bg-black/20 dark:text-slate-100">
                        {t("bots.greetReply", { text: greetResult.reply_text })}
                      </p>
                    ) : null}
                  </div>
                ) : null}
              </div>
            ) : null}

            {/* 视图三：传统底层模板兼容入口 */}
            {step === "legacy" ? (
              <div className="min-w-0 space-y-4">
                <div className="flex justify-end">
                  <button
                    type="button"
                    onClick={() => setStep("browse")}
                    className="cursor-pointer text-xs font-medium text-sky-700 hover:underline dark:text-sky-300"
                  >
                    {t("nb.backToMarket")}
                  </button>
                </div>
                <GlassSelect
                  label={t("bots.addTemplateLabel")}
                  className="w-full"
                  value={legacyTplId}
                  onValueChange={(val) => {
                    setLegacyTplId(val || "");
                    setLegacyConfig({});
                  }}
                  options={legacyTemplates.map((item) => ({
                    value: item.template_id,
                    label: item.display_name || item.template_id,
                  }))}
                />
                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                  <label className="block min-w-0 space-y-1.5">
                    <span className="block text-[13px] font-medium text-slate-700 dark:text-slate-300">
                      {t("bots.addIdLabel")}
                    </span>
                    <GlassInput
                      size="md"
                      material="clear"
                      className="w-full min-w-0"
                      value={botId}
                      onValueChange={setBotId}
                      placeholder={t("bots.addIdPlaceholder")}
                      clearLabel={t("common.clear")}
                    />
                  </label>
                  <label className="block min-w-0 space-y-1.5">
                    <span className="block text-[13px] font-medium text-slate-700 dark:text-slate-300">
                      {t("bots.addNameLabel")}
                    </span>
                    <GlassInput
                      size="md"
                      material="clear"
                      className="w-full min-w-0"
                      value={displayName}
                      onValueChange={setDisplayName}
                      placeholder={t("bots.addNamePlaceholder")}
                      clearLabel={t("common.clear")}
                    />
                  </label>
                </div>
                {activeLegacyTpl?.config_schema?.properties ? (
                  <div className="space-y-3 border-t border-slate-900/[0.07] pt-3 dark:border-white/[0.08]">
                    {Object.entries(activeLegacyTpl.config_schema.properties).map(([k, prop]) => (
                      <div key={k} className="space-y-1">
                        <span className="font-mono text-xs font-medium text-slate-700 dark:text-slate-300">
                          {k}
                        </span>
                        <GlassInput
                          size="md"
                          material="clear"
                          type={prop.writeOnly ? "password" : "text"}
                          className="w-full min-w-0"
                          value={String(legacyConfig[k] ?? "")}
                          onValueChange={(v) => setLegacyConfig((prev) => ({ ...prev, [k]: v }))}
                          placeholder={prop.description || ""}
                          clearLabel={t("common.clear")}
                        />
                      </div>
                    ))}
                  </div>
                ) : null}
              </div>
            ) : null}
            </div>
          </div>

          {/* 底部按钮行：单弹窗至多一个主 GlassActionButton，桌面单行对齐、移动端主操作置顶且次级与取消并排省出表单视野 */}
          <GlassDialogFooter
            stack={false}
            className={cn(
              "mx-0! mt-0! shrink-0 flex-col-reverse items-stretch gap-2.5 border-t border-slate-900/[0.06] px-2.5 pt-3.5 dark:border-white/[0.08] sm:flex-row sm:items-center [&>*]:basis-auto! [&>*]:grow-0!",
              step === "browse" ? "sm:justify-end" : "sm:justify-between",
            )}
          >
            {step === "configure" && selectedRecipe ? (
              <>
                <div className="flex items-center gap-2.5 sm:contents">
                  <GlassDialogClose
                    variant="quiet"
                    className="h-10! flex-1 px-4 text-sm sm:flex-none sm:px-5"
                    disabled={savingOnly || greeting}
                  >
                    {createdBotId && botReady ? t("common.close") : t("common.cancel")}
                  </GlassDialogClose>
                  {!(createdBotId && botReady) ? (
                    <GlassButton
                      size="md"
                      material="tinted"
                      className="flex-1 bg-slate-900/[0.07] text-slate-800 hover:bg-slate-900/[0.12] sm:ml-auto sm:flex-none dark:bg-white/[0.12] dark:text-slate-100 dark:hover:bg-white/[0.18]"
                      disabled={savingOnly || greeting}
                      aria-busy={savingOnly}
                      icon={
                        savingOnly ? (
                          <svg
                            viewBox="0 0 24 24"
                            fill="none"
                            stroke="currentColor"
                            strokeWidth="2.4"
                            strokeLinecap="round"
                            className="animate-spin"
                            aria-hidden
                          >
                            <path d="M21 12a9 9 0 1 1-6.22-8.56" />
                          </svg>
                        ) : undefined
                      }
                      iconPosition="start"
                      onClick={() => void handleSaveOnly()}
                    >
                      {savingOnly ? t("nb.saveOnlySaving") : t("nb.saveOnlyBtn")}
                    </GlassButton>
                  ) : null}
                </div>
                <GlassActionButton
                  size="md"
                  material="tinted"
                  className="w-full justify-center bg-slate-900 text-white sm:w-auto dark:bg-sky-500 dark:text-white"
                  disabled={savingOnly}
                  pendingLabel={t("nb.connectGreetPending")}
                  successLabel={t("nb.connectGreetSuccess")}
                  errorLabel={t("nb.connectGreetError")}
                  resetAfter={1800}
                  onAction={handleConnectAndGreet}
                >
                  {createdBotId && botReady ? t("nb.connectGreetAgain") : t("nb.connectGreetBtn")}
                </GlassActionButton>
              </>
            ) : (
              <>
                <GlassDialogClose
                  variant="quiet"
                  className="h-10! w-full px-5 text-sm sm:w-auto"
                >
                  {t("common.cancel")}
                </GlassDialogClose>
                {step === "legacy" ? (
                  <GlassActionButton
                    size="md"
                    material="tinted"
                    className="w-full justify-center bg-slate-900 text-white sm:w-auto dark:bg-sky-500 dark:text-white"
                    pendingLabel={t("common.saving")}
                    successLabel={t("common.saved")}
                    errorLabel={t("common.retry")}
                    resetAfter={1200}
                    onAction={handleSubmitLegacy}
                  >
                    {t("bots.addSubmitBtn")}
                  </GlassActionButton>
                ) : null}
              </>
            )}
          </GlassDialogFooter>
        </div>
      </GlassDialogContent>
    </GlassDialog>
  );
}
