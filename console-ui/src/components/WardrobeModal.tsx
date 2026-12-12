import { useCallback, useEffect, useMemo, useState } from "react";
import { HugeiconsIcon } from "@hugeicons/react";
import {
  Alert02Icon,
  CheckmarkCircle02Icon,
  Delete02Icon,
  MagicWand01Icon,
  RefreshIcon,
  SparklesIcon,
} from "@hugeicons/core-free-icons";
import { GlassButton } from "@/components/liquid-glass";
import {
  GlassDialog,
  GlassDialogClose,
  GlassDialogContent,
  GlassDialogDescription,
  GlassDialogFooter,
  GlassDialogTitle,
} from "@/components/liquid-glass/glass-dialog";
import { toast } from "@/components/liquid-glass/glass-toast";
import {
  type ConsoleApiClient,
  type DeviceItem,
  type WardrobeAutoRulesData,
  type WardrobeCatalogData,
  type WardrobeJobItem,
  type WardrobeOutfitMeta,
  type WardrobeState,
} from "@/lib/consoleBridge";
import { useConsoleStore } from "@/lib/useConsoleStore";

interface WardrobeModalProps {
  api: ConsoleApiClient;
  device: DeviceItem | null;
  onClose: () => void;
}

const DEFAULT_WARDROBE: WardrobeState = {
  outfit_id: "default",
  outfit_name: "Classic Plush",
  effect: "none",
  auto_enabled: false,
  installing: false,
  progress_pct: 0,
  pack_id: "jolly-sprite",
};

const DEFAULT_AUTO_RULES: WardrobeAutoRulesData = {
  auto_enabled: false,
  daily_enabled: false,
  day_night_enabled: true,
  weather_enabled: true,
  current_weather: "clear",
  night_start_hour: 21,
  night_end_hour: 7,
  day_outfit_id: "default",
  night_outfit_id: "pajamas",
  rain_outfit_id: "raincoat",
  snow_outfit_id: "french_mime",
  daily_pool: ["default", "french_mime", "raincoat"],
};

const PROMPT_IDEA_KEYS = [
  "wardrobe.idea1",
  "wardrobe.idea2",
  "wardrobe.idea3",
  "wardrobe.idea4",
  "wardrobe.idea5",
] as const;

function OutfitPortrait({
  outfit,
  isZh,
  sizeClass = "size-24",
  active = false,
}: {
  outfit: WardrobeOutfitMeta | null;
  isZh: boolean;
  sizeClass?: string;
  active?: boolean;
}) {
  const [imgFailed, setImgFailed] = useState(false);

  useEffect(() => {
    setImgFailed(false);
  }, [outfit?.id, outfit?.cover_url]);

  const outfitLabel = isZh
    ? outfit?.name_zh || outfit?.name_en || "60 FPS"
    : outfit?.name_en || outfit?.name_zh || "60 FPS";

  return (
    <div
      className={`relative mx-auto flex shrink-0 items-center justify-center overflow-hidden rounded-full bg-black shadow-xl ${sizeClass} ${
        active
          ? "ring-2 ring-amber-400 ring-offset-2 ring-offset-slate-900/10 dark:ring-offset-slate-950"
          : "ring-1 ring-white/15"
      }`}
    >
      {outfit?.cover_url && !imgFailed ? (
        <img
          src={outfit.cover_url}
          alt={outfitLabel}
          className="size-full object-cover"
          onError={() => setImgFailed(true)}
        />
      ) : (
        <div
          className="flex size-full flex-col items-center justify-center gap-1 text-center text-xs font-medium text-white/80"
          style={{
            background: `radial-gradient(circle at 50% 35%, ${outfit?.accent || "#334155"}44, #000000 72%)`,
          }}
        >
          <span
            className="size-3 rounded-full"
            style={{ backgroundColor: outfit?.accent || "#e2e8f0" }}
          />
          <span className="px-2 leading-tight">{outfitLabel}</span>
        </div>
      )}
    </div>
  );
}

export function WardrobeModal({ api, device, onClose }: WardrobeModalProps) {
  const { lang, t } = useConsoleStore();
  const isZh = lang === "zh-CN";
  const [catalog, setCatalog] = useState<WardrobeCatalogData | null>(null);
  const [wardrobe, setWardrobe] = useState<WardrobeState>(DEFAULT_WARDROBE);
  const [autoRules, setAutoRules] = useState<WardrobeAutoRulesData>(DEFAULT_AUTO_RULES);
  const [jobs, setJobs] = useState<WardrobeJobItem[]>([]);
  const [summary, setSummary] = useState("");
  const [liveOnline, setLiveOnline] = useState(false);
  const [loading, setLoading] = useState(false);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [customPrompt, setCustomPrompt] = useState("");
  const [reloadTick, setReloadTick] = useState(0);
  const [feedback, setFeedback] = useState<{ tone: "ok" | "error"; text: string } | null>(null);

  const nodeId = device?.node_id ?? null;
  const pickOutfitName = useCallback(
    (o: { name_zh?: string; name_en?: string } | null | undefined, fallback = "") =>
      isZh ? o?.name_zh || o?.name_en || fallback : o?.name_en || o?.name_zh || fallback,
    [isZh],
  );
  const pickOutfitDesc = useCallback(
    (o: WardrobeOutfitMeta | null | undefined) =>
      isZh ? o?.description_zh || o?.description_en || "" : o?.description_en || o?.description_zh || "",
    [isZh],
  );

  const hasActiveJobs = useMemo(
    () =>
      jobs.some(
        (j) =>
          j.status === "queued" ||
          j.status === "generating_cover" ||
          j.status === "generating_clips" ||
          j.status === "packing_bbdv" ||
          j.status === "installing",
      ),
    [jobs],
  );

  useEffect(() => {
    setLiveOnline(Boolean(device?.online));
  }, [device?.online, nodeId]);

  const refreshAll = useCallback(
    async (silent = false) => {
      if (!nodeId) return;
      if (!silent) setLoading(true);
      try {
        const [cat, cur] = await Promise.all([
          api.getWardrobeCatalog(),
          api.getDeviceWardrobe(nodeId),
        ]);
        setCatalog(cat);
        setJobs(cat.jobs || []);
        if (cat.auto_rules) setAutoRules(cat.auto_rules);
        setWardrobe(cur.wardrobe || DEFAULT_WARDROBE);
        setSummary(cur.summary || "");
        if (typeof cur.online === "boolean") {
          setLiveOnline(cur.online);
        }
      } catch (err) {
        if (!silent) {
          const msg = err instanceof Error ? err.message : t("wardrobe.loadFailed");
          setFeedback({ tone: "error", text: msg });
        }
      } finally {
        if (!silent) setLoading(false);
      }
    },
    [api, nodeId, t],
  );

  useEffect(() => {
    if (!nodeId) return;
    setFeedback(null);
    void refreshAll(false);
  }, [nodeId, reloadTick, lang, refreshAll]);

  // 有进行中的 AI 定制任务或设备无线换装中时，每 2.5 秒轻量轮询实时进度
  useEffect(() => {
    if (!nodeId || (!hasActiveJobs && !wardrobe.installing)) return;
    const timer = window.setInterval(() => {
      void refreshAll(true);
    }, 2500);
    return () => window.clearInterval(timer);
  }, [nodeId, hasActiveJobs, wardrobe.installing, refreshAll]);

  const currentOutfit = useMemo(() => {
    const list = catalog?.outfits || [];
    return list.find((o) => o.id === wardrobe.outfit_id) || list[0] || null;
  }, [catalog?.outfits, wardrobe.outfit_id]);

  const handleInstallOutfit = useCallback(
    async (outfit: WardrobeOutfitMeta) => {
      if (!nodeId) return;
      const outfitName = pickOutfitName(outfit, outfit.id);
      if (!outfit.ready) {
        setFeedback({
          tone: "error",
          text: t("wardrobe.errNotReady", { name: outfitName }),
        });
        return;
      }
      if (!liveOnline) {
        setFeedback({
          tone: "error",
          text: t("wardrobe.errOfflineTransform"),
        });
        return;
      }
      setBusyKey(`outfit:${outfit.id}`);
      setFeedback(null);
      try {
        const res = await api.updateDeviceWardrobe(nodeId, {
          outfit_id: outfit.id,
          effect: outfit.default_effect,
        });
        if (res.wardrobe) setWardrobe(res.wardrobe);
        setSummary(res.summary || "");
        const msg = t("wardrobe.okTransformStarted", { name: outfitName });
        setFeedback({ tone: "ok", text: msg });
        toast.success(msg);
      } catch (err) {
        const msg = err instanceof Error ? err.message : t("wardrobe.errTransformFailed");
        setFeedback({ tone: "error", text: msg });
      } finally {
        setBusyKey(null);
      }
    },
    [api, liveOnline, nodeId, pickOutfitName, t],
  );

  const handleSelectEffect = useCallback(
    async (effectId: string) => {
      if (!nodeId) return;
      if (!liveOnline) {
        setFeedback({
          tone: "error",
          text: t("wardrobe.errOfflineEffect"),
        });
        return;
      }
      setBusyKey(`fx:${effectId}`);
      setFeedback(null);
      try {
        const res = await api.updateDeviceWardrobe(nodeId, { effect: effectId });
        if (res.wardrobe) setWardrobe(res.wardrobe);
        setSummary(res.summary || "");
        toast.success(res.summary || t("wardrobe.okEffectUpdated"));
      } catch (err) {
        const msg = err instanceof Error ? err.message : t("wardrobe.errEffectFailed");
        setFeedback({ tone: "error", text: msg });
      } finally {
        setBusyKey(null);
      }
    },
    [api, liveOnline, nodeId, t],
  );

  const handleResetDefault = useCallback(async () => {
    if (!nodeId || !liveOnline) return;
    setBusyKey("reset");
    setFeedback(null);
    try {
      const res = await api.updateDeviceWardrobe(nodeId, { clear_all: true });
      if (res.wardrobe) setWardrobe(res.wardrobe);
      setSummary(res.summary || "");
      const msg = t("wardrobe.okResetting");
      setFeedback({ tone: "ok", text: msg });
      toast.success(msg);
    } catch (err) {
      const msg = err instanceof Error ? err.message : t("wardrobe.errResetFailed");
      setFeedback({ tone: "error", text: msg });
    } finally {
      setBusyKey(null);
    }
  }, [api, liveOnline, nodeId, t]);

  const handleSubmitCustom = useCallback(
    async (promptOverride?: string) => {
      const raw = (promptOverride ?? customPrompt).trim();
      if (raw.length < 2) {
        setFeedback({
          tone: "error",
          text: t("wardrobe.errPromptShort"),
        });
        return;
      }
      setBusyKey("custom");
      setFeedback(null);
      try {
        const res = await api.submitCustomWardrobe({
          prompt: raw,
          node_id: nodeId || undefined,
          auto_install: true,
        });
        setCustomPrompt("");
        setJobs((prev) => [res.job, ...prev.filter((j) => j.job_id !== res.job.job_id)]);
        const jobName = pickOutfitName(res.job, raw);
        const msg = t("wardrobe.okCustomStarted", { name: jobName });
        setFeedback({ tone: "ok", text: msg });
        toast.success(msg);
      } catch (err) {
        const msg = err instanceof Error ? err.message : t("wardrobe.errCustomFailed");
        setFeedback({ tone: "error", text: msg });
      } finally {
        setBusyKey(null);
      }
    },
    [api, customPrompt, nodeId, pickOutfitName, t],
  );

  const handleDeleteCustom = useCallback(
    async (outfit: WardrobeOutfitMeta) => {
      if (!outfit.is_custom) return;
      setBusyKey(`del:${outfit.id}`);
      try {
        await api.deleteCustomWardrobe(outfit.id);
        await refreshAll(true);
        toast.success(t("wardrobe.okDeleted", { name: pickOutfitName(outfit, outfit.id) }));
      } catch (err) {
        const msg = err instanceof Error ? err.message : t("wardrobe.errDeleteFailed");
        setFeedback({ tone: "error", text: msg });
      } finally {
        setBusyKey(null);
      }
    },
    [api, pickOutfitName, refreshAll, t],
  );

  const handleSaveAutoRules = useCallback(
    async (patch: Partial<WardrobeAutoRulesData>, applyNow = false) => {
      const nextRules = { ...autoRules, ...patch };
      setAutoRules(nextRules);
      setBusyKey("auto");
      setFeedback(null);
      try {
        const res = await api.updateWardrobeAutoRules({ ...patch, apply_now: applyNow });
        if (res.auto_rules) setAutoRules(res.auto_rules);
        const appliedCount = res.applied_nodes?.length || 0;
        const msg = applyNow
          ? appliedCount > 0
            ? t("wardrobe.okAutoApplied", { count: appliedCount })
            : t("wardrobe.okAutoSavedMatch")
          : t("wardrobe.okAutoUpdated");
        setFeedback({ tone: "ok", text: msg });
        if (applyNow) toast.success(msg);
      } catch (err) {
        const msg = err instanceof Error ? err.message : t("wardrobe.errAutoRulesFailed");
        setFeedback({ tone: "error", text: msg });
      } finally {
        setBusyKey(null);
      }
    },
    [api, autoRules, t],
  );

  return (
    <GlassDialog
      open={Boolean(device)}
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <GlassDialogContent className="w-[min(980px,calc(100vw-2rem))] max-w-none max-h-[90dvh] gap-3 p-6">
        {/* 顶部固定标题栏 */}
        <div className="flex shrink-0 flex-wrap items-start justify-between gap-3">
          <div className="min-w-0 flex-1 space-y-1.5">
            <GlassDialogTitle className="flex flex-wrap items-center gap-2 leading-snug">
              <HugeiconsIcon icon={SparklesIcon} className="size-5 shrink-0 text-amber-500" />
              <span>{t("wardrobe.title")}</span>
              {device ? (
                <span className="rounded-full bg-slate-900/5 px-2.5 py-0.5 text-xs font-normal text-slate-600 dark:bg-white/10 dark:text-slate-300">
                  {device.display_name || device.node_id}
                </span>
              ) : null}
            </GlassDialogTitle>
            <GlassDialogDescription className="mt-0! text-xs leading-relaxed">
              {t("wardrobe.subtitle")}
            </GlassDialogDescription>
          </div>
          <GlassButton
            size="sm"
            material="clear"
            className="shrink-0 whitespace-nowrap"
            disabled={loading}
            onClick={() => setReloadTick((v) => v + 1)}
          >
            <HugeiconsIcon icon={RefreshIcon} className="size-3.5" />
            <span>{t("wardrobe.refreshBtn")}</span>
          </GlassButton>
        </div>

        {/* 中间独立可滚动内容区（严守 GlassDialogContent 内部滚动约束） */}
        <div className="min-h-0 flex-1 space-y-4 overflow-y-auto pr-1">

          {loading && !catalog ? (
            <div className="py-14 text-center text-sm text-slate-500 dark:text-slate-400">
              {t("wardrobe.loading")}
            </div>
          ) : !catalog ? (
            <div className="space-y-3 py-10 text-center text-sm text-slate-500 dark:text-slate-400">
              <div>{t("wardrobe.loadEmpty")}</div>
              <GlassButton size="sm" material="tinted" onClick={() => setReloadTick((v) => v + 1)}>
                {t("wardrobe.reloadBtn")}
              </GlassButton>
            </div>
          ) : (
            <>
              {/* 当前穿戴总览卡 + 氛围粒子快捷条 */}
              <div className="grid grid-cols-1 gap-4 rounded-2xl border border-slate-900/10 bg-white/55 p-4 dark:border-white/10 dark:bg-white/[0.03] md:grid-cols-[120px_1fr]">
                <OutfitPortrait outfit={currentOutfit} isZh={isZh} sizeClass="size-24" active />
                <div className="flex flex-col justify-between gap-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <div className="flex items-center gap-2">
                        <span className="text-base font-semibold text-slate-900 dark:text-white">
                          {pickOutfitName(
                            currentOutfit,
                            wardrobe.outfit_name || t("wardrobe.defaultOutfitName"),
                          )}
                        </span>
                        <span
                          className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${
                            liveOnline
                              ? "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300"
                              : "bg-slate-500/15 text-slate-600 dark:text-slate-400"
                          }`}
                        >
                          {liveOnline
                            ? wardrobe.installing
                              ? t("wardrobe.statusTransforming", { pct: wardrobe.progress_pct })
                              : t("wardrobe.statusOnlineReady")
                            : t("wardrobe.statusOffline")}
                        </span>
                      </div>
                      <p className="mt-1 text-xs text-slate-600 dark:text-slate-400">
                        {summary || pickOutfitDesc(currentOutfit)}
                      </p>
                    </div>
                    <GlassButton
                      size="sm"
                      material="clear"
                      disabled={busyKey !== null || !liveOnline || wardrobe.outfit_id === "default"}
                      onClick={() => void handleResetDefault()}
                    >
                      {t("wardrobe.resetBtn")}
                    </GlassButton>
                  </div>

                  {/* 极简纯程序化氛围粒子条 */}
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="mr-1 text-[11px] font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
                      {t("wardrobe.atmosphereLabel")}
                    </span>
                    {catalog.effects.map((fx) => {
                      const active = wardrobe.effect === fx.id;
                      return (
                        <button
                          key={fx.id}
                          type="button"
                          disabled={busyKey !== null || !liveOnline}
                          onClick={() => void handleSelectEffect(fx.id)}
                          className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs transition ${
                            active
                              ? "border-amber-500 bg-amber-500/15 font-semibold text-amber-800 dark:text-amber-200"
                              : "border-slate-900/10 bg-white/70 text-slate-700 hover:border-amber-400/50 dark:border-white/10 dark:bg-white/[0.04] dark:text-slate-200"
                          }`}
                        >
                          <span
                            className="size-2 rounded-full"
                            style={{ backgroundColor: fx.accent }}
                          />
                          <span>{pickOutfitName(fx, fx.id)}</span>
                        </button>
                      );
                    })}
                  </div>
                </div>
              </div>

              {/* 全身穿搭大片卡片网格 */}
              <div className="space-y-2.5">
                <div className="flex items-center justify-between">
                  <div className="text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
                    {t("wardrobe.outfitsHeader", { count: catalog.outfits.length })}
                  </div>
                  <div className="text-[11px] text-slate-500 dark:text-slate-400">
                    {t("wardrobe.voiceExamples")}
                  </div>
                </div>

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
                  {catalog.outfits.map((outfit) => {
                    const isActive = wardrobe.outfit_id === outfit.id;
                    const isPushing = busyKey === `outfit:${outfit.id}`;
                    return (
                      <div
                        key={outfit.id}
                        className={`group relative flex flex-col justify-between rounded-2xl border p-3.5 transition ${
                          isActive
                            ? "border-amber-500/80 bg-amber-500/[0.08] shadow-md"
                            : "border-slate-900/10 bg-white/60 hover:border-amber-400/50 dark:border-white/10 dark:bg-white/[0.03]"
                        }`}
                      >
                        {outfit.is_custom ? (
                          <button
                            type="button"
                            title={t("wardrobe.deleteCustomTitle")}
                            disabled={busyKey !== null}
                            onClick={() => void handleDeleteCustom(outfit)}
                            className="absolute right-2.5 top-2.5 rounded-full p-1 text-slate-400 hover:bg-rose-500/15 hover:text-rose-500"
                          >
                            <HugeiconsIcon icon={Delete02Icon} className="size-3.5" />
                          </button>
                        ) : null}

                        <div>
                          <OutfitPortrait
                            outfit={outfit}
                            isZh={isZh}
                            sizeClass="size-28"
                            active={isActive}
                          />
                          <div className="mt-3 text-center">
                            <div className="flex items-center justify-center gap-1.5">
                              <span
                                className="size-2 rounded-full"
                                style={{ backgroundColor: outfit.accent }}
                              />
                              <span className="text-sm font-semibold text-slate-900 dark:text-white">
                                {pickOutfitName(outfit, outfit.id)}
                              </span>
                            </div>
                            <div className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
                              {outfit.clip_count} {t("wardrobe.clipsUnit")} · 60 FPS
                              {outfit.size_mb > 0 ? ` · ${outfit.size_mb.toFixed(1)} MB` : ""}
                            </div>
                            <p className="mt-1.5 line-clamp-2 min-h-[2.25rem] text-[11px] leading-relaxed text-slate-600 dark:text-slate-300">
                              {pickOutfitDesc(outfit)}
                            </p>
                          </div>
                        </div>

                        <div className="mt-3">
                          <GlassButton
                            size="sm"
                            material={isActive ? "clear" : "tinted"}
                            className="w-full justify-center whitespace-nowrap"
                            disabled={busyKey !== null || !outfit.ready || !liveOnline}
                            onClick={() => void handleInstallOutfit(outfit)}
                          >
                            {isPushing
                              ? t("wardrobe.btnStreaming")
                              : isActive
                                ? t("wardrobe.btnWearingReapply")
                                : outfit.ready
                                  ? t("wardrobe.btnTransform")
                                  : t("wardrobe.btnNotPacked")}
                          </GlassButton>
                        </div>
                      </div>
                    );
                  })}
                </div>
              </div>

              {/* AI 无限衣橱工坊 + 自动穿搭规则双栏 */}
              <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
                {/* 左侧：AI 定制新衣工坊 */}
                <div className="space-y-3 rounded-2xl border border-slate-900/10 bg-white/55 p-4 dark:border-white/10 dark:bg-white/[0.03]">
                  <div className="flex items-center gap-2 text-sm font-semibold text-slate-900 dark:text-white">
                    <HugeiconsIcon icon={MagicWand01Icon} className="size-4 text-purple-500" />
                    <span>{t("wardrobe.studioTitle")}</span>
                  </div>
                  <p className="text-xs text-slate-600 dark:text-slate-400">
                    {t("wardrobe.studioDesc")}
                  </p>
                  <div className="flex gap-2">
                    <input
                      type="text"
                      value={customPrompt}
                      maxLength={120}
                      placeholder={t("wardrobe.studioPlaceholder")}
                      onChange={(e) => setCustomPrompt(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" && busyKey === null) {
                          void handleSubmitCustom();
                        }
                      }}
                      className="min-w-0 flex-1 rounded-xl border border-slate-900/15 bg-white/80 px-3 py-2 text-xs text-slate-900 outline-none focus:border-purple-500 dark:border-white/15 dark:bg-black/30 dark:text-white"
                    />
                    <GlassButton
                      size="sm"
                      material="tinted"
                      disabled={busyKey !== null || customPrompt.trim().length < 2}
                      onClick={() => void handleSubmitCustom()}
                    >
                      {busyKey === "custom"
                        ? t("wardrobe.studioStarting")
                        : t("wardrobe.studioSubmit")}
                    </GlassButton>
                  </div>

                  {/* 快捷灵感胶囊 */}
                  <div className="flex flex-wrap gap-1.5">
                    {PROMPT_IDEA_KEYS.map((ideaKey) => {
                      const idea = t(ideaKey);
                      return (
                        <button
                          key={ideaKey}
                          type="button"
                          disabled={busyKey !== null}
                          onClick={() => setCustomPrompt(idea)}
                          className="rounded-full border border-purple-500/25 bg-purple-500/10 px-2.5 py-0.5 text-[11px] text-purple-700 transition hover:bg-purple-500/20 dark:text-purple-200"
                        >
                          + {idea}
                        </button>
                      );
                    })}
                  </div>

                  {/* 定制任务进度列表 */}
                  {jobs.length > 0 ? (
                    <div className="space-y-2 pt-1">
                      <div className="text-[11px] font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
                        {t("wardrobe.recentJobsTitle")}
                      </div>
                      <div className="max-h-36 space-y-2 overflow-y-auto pr-1">
                        {jobs.slice(0, 5).map((job) => (
                          <div
                            key={job.job_id}
                            className="rounded-xl border border-slate-900/10 bg-white/70 p-2.5 text-xs dark:border-white/10 dark:bg-black/25"
                          >
                            <div className="flex items-center justify-between gap-2">
                              <span className="font-medium text-slate-900 dark:text-white">
                                {pickOutfitName(job, job.outfit_id)}
                              </span>
                              <span
                                className={`text-[11px] font-semibold ${
                                  job.status === "completed"
                                    ? "text-emerald-600 dark:text-emerald-400"
                                    : job.status === "failed"
                                      ? "text-rose-600 dark:text-rose-400"
                                      : "text-purple-600 dark:text-purple-300"
                                }`}
                              >
                                {job.status === "completed"
                                  ? t("wardrobe.jobReady")
                                  : job.status === "failed"
                                    ? t("wardrobe.jobFailed")
                                    : `${job.progress_pct}%`}
                              </span>
                            </div>
                            <div className="mt-1 h-1.5 w-full overflow-hidden rounded-full bg-slate-200 dark:bg-white/10">
                              <div
                                className={`h-full rounded-full transition-all duration-300 ${
                                  job.status === "failed"
                                    ? "bg-rose-500"
                                    : job.status === "completed"
                                      ? "bg-emerald-500"
                                      : "bg-gradient-to-r from-purple-500 to-amber-400"
                                }`}
                                style={{ width: `${Math.max(4, job.progress_pct)}%` }}
                              />
                            </div>
                            <div className="mt-1 truncate text-[11px] text-slate-500 dark:text-slate-400">
                              {(isZh ? job.error : job.error_en || job.error) ||
                                (isZh ? job.detail : job.detail_en || job.detail) ||
                                (isZh ? job.stage_label_zh : job.stage_label_en)}
                            </div>
                          </div>
                        ))}
                      </div>
                    </div>
                  ) : null}
                </div>

                {/* 右侧：每日 / 昼夜 / 天气自动换装规则 */}
                <div className="space-y-3 rounded-2xl border border-slate-900/10 bg-white/55 p-4 dark:border-white/10 dark:bg-white/[0.03]">
                  <div className="flex items-center justify-between">
                    <span className="text-sm font-semibold text-slate-900 dark:text-white">
                      {t("wardrobe.autoTitle")}
                    </span>
                    <label className="inline-flex cursor-pointer items-center gap-2 text-xs font-medium text-slate-700 dark:text-slate-200">
                      <input
                        type="checkbox"
                        checked={autoRules.auto_enabled}
                        disabled={busyKey !== null}
                        onChange={(e) =>
                          void handleSaveAutoRules({ auto_enabled: e.target.checked }, false)
                        }
                        className="size-4 accent-amber-500"
                      />
                      <span>
                        {autoRules.auto_enabled ? t("wardrobe.autoEnabled") : t("wardrobe.autoOff")}
                      </span>
                    </label>
                  </div>

                  <div className="space-y-2 text-xs text-slate-700 dark:text-slate-300">
                    <label className="flex cursor-pointer items-center justify-between rounded-xl border border-slate-900/10 bg-white/60 px-3 py-2 dark:border-white/10 dark:bg-black/20">
                      <span>{t("wardrobe.autoDaily")}</span>
                      <input
                        type="checkbox"
                        checked={autoRules.daily_enabled}
                        disabled={busyKey !== null}
                        onChange={(e) =>
                          void handleSaveAutoRules({ daily_enabled: e.target.checked }, false)
                        }
                        className="size-4 accent-amber-500"
                      />
                    </label>

                    <label className="flex cursor-pointer items-center justify-between rounded-xl border border-slate-900/10 bg-white/60 px-3 py-2 dark:border-white/10 dark:bg-black/20">
                      <span>
                        {t("wardrobe.autoDayNight", {
                          start: autoRules.night_start_hour,
                          end: autoRules.night_end_hour,
                        })}
                      </span>
                      <input
                        type="checkbox"
                        checked={autoRules.day_night_enabled}
                        disabled={busyKey !== null}
                        onChange={(e) =>
                          void handleSaveAutoRules({ day_night_enabled: e.target.checked }, false)
                        }
                        className="size-4 accent-amber-500"
                      />
                    </label>

                    <div className="rounded-xl border border-slate-900/10 bg-white/60 p-3 dark:border-white/10 dark:bg-black/20">
                      <label className="flex cursor-pointer items-center justify-between">
                        <span>{t("wardrobe.autoWeather")}</span>
                        <input
                          type="checkbox"
                          checked={autoRules.weather_enabled}
                          disabled={busyKey !== null}
                          onChange={(e) =>
                            void handleSaveAutoRules({ weather_enabled: e.target.checked }, false)
                          }
                          className="size-4 accent-amber-500"
                        />
                      </label>
                      <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
                        <span className="text-[11px] text-slate-500 dark:text-slate-400">
                          {t("wardrobe.autoWeatherCurrent")}
                        </span>
                        {(
                          catalog.weather_options || [
                            { id: "clear", name_zh: t("wardrobe.weatherClear"), name_en: t("wardrobe.weatherClear") },
                            { id: "cloudy", name_zh: t("wardrobe.weatherCloudy"), name_en: t("wardrobe.weatherCloudy") },
                            { id: "rain", name_zh: t("wardrobe.weatherRain"), name_en: t("wardrobe.weatherRain") },
                            { id: "storm", name_zh: t("wardrobe.weatherStorm"), name_en: t("wardrobe.weatherStorm") },
                            { id: "snow", name_zh: t("wardrobe.weatherSnow"), name_en: t("wardrobe.weatherSnow") },
                          ]
                        ).map((w) => (
                          <button
                            key={w.id}
                            type="button"
                            disabled={busyKey !== null}
                            onClick={() =>
                              void handleSaveAutoRules(
                                { current_weather: w.id },
                                autoRules.auto_enabled,
                              )
                            }
                            className={`rounded-full border px-2 py-0.5 text-[11px] transition ${
                              autoRules.current_weather === w.id
                                ? "border-sky-500 bg-sky-500/15 font-semibold text-sky-700 dark:text-sky-200"
                                : "border-slate-900/10 bg-white/70 text-slate-600 dark:border-white/10 dark:bg-white/[0.04] dark:text-slate-300"
                            }`}
                          >
                            {pickOutfitName(w, w.id)}
                          </button>
                        ))}
                      </div>
                    </div>
                  </div>

                  <div className="flex justify-end">
                    <GlassButton
                      size="sm"
                      material="clear"
                      disabled={busyKey !== null || !autoRules.auto_enabled}
                      onClick={() => void handleSaveAutoRules({}, true)}
                    >
                      {t("wardrobe.autoApplyNow")}
                    </GlassButton>
                  </div>
                </div>
              </div>
            </>
          )}

          {feedback ? (
            <div
              className={`flex items-center gap-2 rounded-xl border px-3 py-2 text-xs ${
                feedback.tone === "ok"
                  ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300"
                  : "border-rose-500/30 bg-rose-500/10 text-rose-700 dark:text-rose-300"
              }`}
            >
              <HugeiconsIcon
                icon={feedback.tone === "ok" ? CheckmarkCircle02Icon : Alert02Icon}
                className="size-4 shrink-0"
              />
              <span>{feedback.text}</span>
            </div>
          ) : null}
        </div>

        <GlassDialogFooter className="shrink-0">
          <GlassDialogClose variant="quiet">{t("wardrobe.doneBtn")}</GlassDialogClose>
        </GlassDialogFooter>
      </GlassDialogContent>
    </GlassDialog>
  );
}
