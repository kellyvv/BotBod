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
  i18n,
  type ConsoleApiClient,
  type DeviceItem,
  type WardrobeAutoRulesData,
  type WardrobeCatalogData,
  type WardrobeJobItem,
  type WardrobeOutfitMeta,
  type WardrobeState,
} from "@/lib/consoleBridge";

interface WardrobeModalProps {
  api: ConsoleApiClient;
  device: DeviceItem | null;
  onClose: () => void;
}

const DEFAULT_WARDROBE: WardrobeState = {
  outfit_id: "default",
  outfit_name: "原版软绒白",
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

const PROMPT_IDEAS_ZH = [
  "宇航员太空服",
  "红色锦绣汉服",
  "复古侦探风衣",
  "赛博霓虹机甲",
  "星空魔法师斗篷",
];

const PROMPT_IDEAS_EN = [
  "Astronaut spacesuit",
  "Red embroidered hanfu",
  "Vintage detective trench coat",
  "Cyber neon armor",
  "Starry wizard cloak",
];

function OutfitPortrait({
  outfit,
  sizeClass = "size-24",
  active = false,
}: {
  outfit: WardrobeOutfitMeta | null;
  sizeClass?: string;
  active?: boolean;
}) {
  const [imgFailed, setImgFailed] = useState(false);

  useEffect(() => {
    setImgFailed(false);
  }, [outfit?.id, outfit?.cover_url]);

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
          alt={outfit.name_zh}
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
          <span className="px-2 leading-tight">{outfit?.name_zh || "60 FPS"}</span>
        </div>
      )}
    </div>
  );
}

export function WardrobeModal({ api, device, onClose }: WardrobeModalProps) {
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
  const isEn = i18n.current() === "en";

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
          const msg = err instanceof Error ? err.message : "加载全身衣橱目录失败";
          setFeedback({ tone: "error", text: msg });
        }
      } finally {
        if (!silent) setLoading(false);
      }
    },
    [api, nodeId],
  );

  useEffect(() => {
    if (!nodeId) return;
    setFeedback(null);
    void refreshAll(false);
  }, [nodeId, reloadTick, refreshAll]);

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
      if (!outfit.ready) {
        setFeedback({
          tone: "error",
          text: isEn
            ? "Outfit media stream is not ready yet."
            : `「${outfit.name_zh}」60 FPS 实体流包尚未就绪`,
        });
        return;
      }
      if (!liveOnline) {
        setFeedback({
          tone: "error",
          text: isEn
            ? "Device is offline. Connect over Wi-Fi to trigger wireless transform."
            : "设备当前离线，请先确保微雪圆屏已连上局域网中枢后再一键无线变身。",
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
        const msg = isEn
          ? `Wireless transform started: ${outfit.name_en}`
          : `已下发魔法变身：正在通过 Wi-Fi 为设备换上「${outfit.name_zh}」`;
        setFeedback({ tone: "ok", text: msg });
        toast.success(msg);
      } catch (err) {
        const msg = err instanceof Error ? err.message : "无线换装推送失败";
        setFeedback({ tone: "error", text: msg });
      } finally {
        setBusyKey(null);
      }
    },
    [api, isEn, liveOnline, nodeId],
  );

  const handleSelectEffect = useCallback(
    async (effectId: string) => {
      if (!nodeId) return;
      if (!liveOnline) {
        setFeedback({
          tone: "error",
          text: isEn ? "Device is offline." : "设备离线，上线后可即时叠加氛围粒子。",
        });
        return;
      }
      setBusyKey(`fx:${effectId}`);
      setFeedback(null);
      try {
        const res = await api.updateDeviceWardrobe(nodeId, { effect: effectId });
        if (res.wardrobe) setWardrobe(res.wardrobe);
        setSummary(res.summary || "");
        toast.success(res.summary || (isEn ? "Atmosphere updated" : "氛围粒子已更新"));
      } catch (err) {
        const msg = err instanceof Error ? err.message : "氛围粒子切换失败";
        setFeedback({ tone: "error", text: msg });
      } finally {
        setBusyKey(null);
      }
    },
    [api, isEn, liveOnline, nodeId],
  );

  const handleResetDefault = useCallback(async () => {
    if (!nodeId || !liveOnline) return;
    setBusyKey("reset");
    setFeedback(null);
    try {
      const res = await api.updateDeviceWardrobe(nodeId, { clear_all: true });
      if (res.wardrobe) setWardrobe(res.wardrobe);
      setSummary(res.summary || "");
      const msg = isEn ? "Switching back to Classic Plush" : "正在无损切回 16 剪辑原版软绒白";
      setFeedback({ tone: "ok", text: msg });
      toast.success(msg);
    } catch (err) {
      const msg = err instanceof Error ? err.message : "恢复原版造型失败";
      setFeedback({ tone: "error", text: msg });
    } finally {
      setBusyKey(null);
    }
  }, [api, isEn, liveOnline, nodeId]);

  const handleSubmitCustom = useCallback(
    async (promptOverride?: string) => {
      const raw = (promptOverride ?? customPrompt).trim();
      if (raw.length < 2) {
        setFeedback({
          tone: "error",
          text: isEn ? "Please describe the outfit (at least 2 chars)." : "请输入至少 2 个字的服装描述（如：宇航员太空服）",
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
        const msg = isEn
          ? `AI Studio started crafting "${res.job.name_en}". It will wirelessly push once ready.`
          : `已启动 AI 衣帽间定制「${res.job.name_zh}」，做好后将自动入库并无线推送设备亮相！`;
        setFeedback({ tone: "ok", text: msg });
        toast.success(msg);
      } catch (err) {
        const msg = err instanceof Error ? err.message : "启动 AI 定制新衣失败";
        setFeedback({ tone: "error", text: msg });
      } finally {
        setBusyKey(null);
      }
    },
    [api, customPrompt, isEn, nodeId],
  );

  const handleDeleteCustom = useCallback(
    async (outfit: WardrobeOutfitMeta) => {
      if (!outfit.is_custom) return;
      setBusyKey(`del:${outfit.id}`);
      try {
        await api.deleteCustomWardrobe(outfit.id);
        await refreshAll(true);
        toast.success(isEn ? "Custom outfit deleted" : `已移出自定义套装「${outfit.name_zh}」`);
      } catch (err) {
        const msg = err instanceof Error ? err.message : "删除套装失败";
        setFeedback({ tone: "error", text: msg });
      } finally {
        setBusyKey(null);
      }
    },
    [api, isEn, refreshAll],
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
            ? isEn
              ? `Auto wardrobe rule applied to ${appliedCount} device(s).`
              : `自动穿搭规则已生效，已向 ${appliedCount} 台设备触发无线换装`
            : isEn
              ? "Auto rules saved (current outfit already matches)."
              : "自动穿搭规则已保存（当前造型已符合规则）"
          : isEn
            ? "Auto wardrobe rules updated."
            : "自动穿搭规则已同步至设备";
        setFeedback({ tone: "ok", text: msg });
        if (applyNow) toast.success(msg);
      } catch (err) {
        const msg = err instanceof Error ? err.message : "更新自动穿搭规则失败";
        setFeedback({ tone: "error", text: msg });
      } finally {
        setBusyKey(null);
      }
    },
    [api, autoRules, isEn],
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
              <span>
                {isEn ? "My Wardrobe · 60 FPS Full-Body Studio" : "我的衣橱 · 60 FPS 全身一体化变装"}
              </span>
              {device ? (
                <span className="rounded-full bg-slate-900/5 px-2.5 py-0.5 text-xs font-normal text-slate-600 dark:bg-white/10 dark:text-slate-300">
                  {device.display_name || device.node_id}
                </span>
              ) : null}
            </GlassDialogTitle>
            <GlassDialogDescription className="mt-0! text-xs leading-relaxed">
              {isEn
                ? "True 3D full-body 60 FPS outfits streamed wirelessly over Wi-Fi with zero 2D sticker look—plus on-demand AI tailoring."
                : "影视级 3D 全身一体化 60 FPS 活体穿搭，经 Wi-Fi 无线流式写入并伴随 60 FPS 魔法星光变身转场亮相，告别扁平贴纸感。"}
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
            <span>{isEn ? "Refresh" : "刷新状态"}</span>
          </GlassButton>
        </div>

        {/* 中间独立可滚动内容区（严守 GlassDialogContent 内部滚动约束） */}
        <div className="min-h-0 flex-1 space-y-4 overflow-y-auto pr-1">

          {loading && !catalog ? (
            <div className="py-14 text-center text-sm text-slate-500 dark:text-slate-400">
              {isEn ? "Loading full-body wardrobe catalog…" : "正在加载全身衣橱目录与设备状态…"}
            </div>
          ) : !catalog ? (
            <div className="space-y-3 py-10 text-center text-sm text-slate-500 dark:text-slate-400">
              <div>{isEn ? "Unable to load wardrobe catalog." : "暂未获取到衣橱目录。"}</div>
              <GlassButton size="sm" material="tinted" onClick={() => setReloadTick((v) => v + 1)}>
                {isEn ? "Retry" : "重新加载"}
              </GlassButton>
            </div>
          ) : (
            <>
              {/* 当前穿戴总览卡 + 氛围粒子快捷条 */}
              <div className="grid grid-cols-1 gap-4 rounded-2xl border border-slate-900/10 bg-white/55 p-4 dark:border-white/10 dark:bg-white/[0.03] md:grid-cols-[120px_1fr]">
                <OutfitPortrait outfit={currentOutfit} sizeClass="size-24" active />
                <div className="flex flex-col justify-between gap-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <div className="flex items-center gap-2">
                        <span className="text-base font-semibold text-slate-900 dark:text-white">
                          {isEn
                            ? currentOutfit?.name_en || wardrobe.outfit_name
                            : currentOutfit?.name_zh || wardrobe.outfit_name}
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
                              ? isEn
                                ? `Transforming ${wardrobe.progress_pct}%`
                                : `魔法变身中 ${wardrobe.progress_pct}%`
                              : isEn
                                ? "Online · Ready"
                                : "在线 · 可秒换"
                            : isEn
                              ? "Offline"
                              : "设备离线"}
                        </span>
                      </div>
                      <p className="mt-1 text-xs text-slate-600 dark:text-slate-400">
                        {summary || currentOutfit?.description_zh}
                      </p>
                    </div>
                    <GlassButton
                      size="sm"
                      material="clear"
                      disabled={busyKey !== null || !liveOnline || wardrobe.outfit_id === "default"}
                      onClick={() => void handleResetDefault()}
                    >
                      {isEn ? "Back to Original" : "切回原版软绒白"}
                    </GlassButton>
                  </div>

                  {/* 极简纯程序化氛围粒子条 */}
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="mr-1 text-[11px] font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
                      {isEn ? "Atmosphere:" : "氛围粒子:"}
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
                          <span>{isEn ? fx.name_en : fx.name_zh}</span>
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
                    {isEn
                      ? `Full-Body 60 FPS Outfits (${catalog.outfits.length})`
                      : `全身 60 FPS 穿搭库（共 ${catalog.outfits.length} 套）`}
                  </div>
                  <div className="text-[11px] text-slate-500 dark:text-slate-400">
                    {isEn
                      ? 'Voice: "Wear French mime" / "Put on yellow raincoat" / "Switch to pajamas"'
                      : "语音口令示例：“穿法式默剧装” · “下雨了换小黄雨衣” · “晚上换睡衣” · “换回原版”"}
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
                            title={isEn ? "Delete custom outfit" : "删除该自定义套装"}
                            disabled={busyKey !== null}
                            onClick={() => void handleDeleteCustom(outfit)}
                            className="absolute right-2.5 top-2.5 rounded-full p-1 text-slate-400 hover:bg-rose-500/15 hover:text-rose-500"
                          >
                            <HugeiconsIcon icon={Delete02Icon} className="size-3.5" />
                          </button>
                        ) : null}

                        <div>
                          <OutfitPortrait outfit={outfit} sizeClass="size-28" active={isActive} />
                          <div className="mt-3 text-center">
                            <div className="flex items-center justify-center gap-1.5">
                              <span
                                className="size-2 rounded-full"
                                style={{ backgroundColor: outfit.accent }}
                              />
                              <span className="text-sm font-semibold text-slate-900 dark:text-white">
                                {isEn ? outfit.name_en : outfit.name_zh}
                              </span>
                            </div>
                            <div className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
                              {outfit.clip_count} {isEn ? "clips" : "剪辑"} · 60 FPS
                              {outfit.size_mb > 0 ? ` · ${outfit.size_mb.toFixed(1)} MB` : ""}
                            </div>
                            <p className="mt-1.5 line-clamp-2 min-h-[2.25rem] text-[11px] leading-relaxed text-slate-600 dark:text-slate-300">
                              {outfit.description_zh}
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
                              ? isEn
                                ? "Streaming…"
                                : "推送变身中…"
                              : isActive
                                ? isEn
                                  ? "Wearing · Re-apply"
                                  : "当前穿戴 · 重新同步"
                                : outfit.ready
                                  ? isEn
                                    ? "Magic Transform"
                                    : "一键魔法变身"
                                  : isEn
                                    ? "Not Packed"
                                    : "未就绪"}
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
                    <span>{isEn ? "AI Infinite Tailoring Studio" : "AI 无限衣橱工坊 · 现做新衣"}</span>
                  </div>
                  <p className="text-xs text-slate-600 dark:text-slate-400">
                    {isEn
                      ? "Describe any outfit—Hub locks face proportions, renders 60 FPS clips, packs BBDV01, and wirelessly transforms your device."
                      : "输入任意全身造型描述（也可直接语音说“帮我做一套宇航员太空服”），中枢后台锁脸定妆、渲染 60 FPS 动作并自动推送亮相。"}
                  </p>
                  <div className="flex gap-2">
                    <input
                      type="text"
                      value={customPrompt}
                      maxLength={120}
                      placeholder={
                        isEn
                          ? "e.g. Astronaut spacesuit / Red hanfu…"
                          : "输入想要的新造型，如：宇航员太空服、红色汉服…"
                      }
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
                        ? isEn
                          ? "Starting…"
                          : "提交中…"
                        : isEn
                          ? "Tailor Now"
                          : "AI 定制新衣"}
                    </GlassButton>
                  </div>

                  {/* 快捷灵感胶囊 */}
                  <div className="flex flex-wrap gap-1.5">
                    {(isEn ? PROMPT_IDEAS_EN : PROMPT_IDEAS_ZH).map((idea) => (
                      <button
                        key={idea}
                        type="button"
                        disabled={busyKey !== null}
                        onClick={() => setCustomPrompt(idea)}
                        className="rounded-full border border-purple-500/25 bg-purple-500/10 px-2.5 py-0.5 text-[11px] text-purple-700 transition hover:bg-purple-500/20 dark:text-purple-200"
                      >
                        + {idea}
                      </button>
                    ))}
                  </div>

                  {/* 定制任务进度列表 */}
                  {jobs.length > 0 ? (
                    <div className="space-y-2 pt-1">
                      <div className="text-[11px] font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
                        {isEn ? "Recent Tailoring Jobs" : "最近定制任务"}
                      </div>
                      <div className="max-h-36 space-y-2 overflow-y-auto pr-1">
                        {jobs.slice(0, 5).map((job) => (
                          <div
                            key={job.job_id}
                            className="rounded-xl border border-slate-900/10 bg-white/70 p-2.5 text-xs dark:border-white/10 dark:bg-black/25"
                          >
                            <div className="flex items-center justify-between gap-2">
                              <span className="font-medium text-slate-900 dark:text-white">
                                {isEn ? job.name_en : job.name_zh}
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
                                  ? isEn
                                    ? "Ready"
                                    : "已入库"
                                  : job.status === "failed"
                                    ? isEn
                                      ? "Failed"
                                      : "失败"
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
                              {job.error || job.detail || (isEn ? job.stage_label_en : job.stage_label_zh)}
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
                      {isEn ? "Auto Outfit Scheduler" : "每日 / 昼夜 / 天气自动换装"}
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
                      <span>{autoRules.auto_enabled ? (isEn ? "Enabled" : "已开启") : isEn ? "Off" : "已关闭"}</span>
                    </label>
                  </div>

                  <div className="space-y-2 text-xs text-slate-700 dark:text-slate-300">
                    <label className="flex cursor-pointer items-center justify-between rounded-xl border border-slate-900/10 bg-white/60 px-3 py-2 dark:border-white/10 dark:bg-black/20">
                      <span>{isEn ? "Daily Outfit Rotation" : "每日穿搭自动轮换"}</span>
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
                        {isEn
                          ? `Day/Night (${autoRules.night_start_hour}:00–${autoRules.night_end_hour}:00 Pajamas)`
                          : `昼夜联动（${autoRules.night_start_hour}:00–${autoRules.night_end_hour}:00 自动星空睡衣）`}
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
                        <span>{isEn ? "Weather-Linked Outfit (Rain → Raincoat)" : "天气联动（雨天自动小黄雨衣 + 细雨）"}</span>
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
                          {isEn ? "Current Weather:" : "当前天气:"}
                        </span>
                        {(
                          catalog.weather_options || [
                            { id: "clear", name_zh: "晴朗", name_en: "Clear" },
                            { id: "cloudy", name_zh: "多云", name_en: "Cloudy" },
                            { id: "rain", name_zh: "小雨", name_en: "Rain" },
                            { id: "storm", name_zh: "雷阵雨", name_en: "Storm" },
                            { id: "snow", name_zh: "下雪", name_en: "Snow" },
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
                            {isEn ? w.name_en : w.name_zh}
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
                      {isEn ? "Evaluate & Apply Now" : "立即按规则评估换装"}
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
          <GlassDialogClose variant="quiet">{isEn ? "Done" : "完成"}</GlassDialogClose>
        </GlassDialogFooter>
      </GlassDialogContent>
    </GlassDialog>
  );
}
