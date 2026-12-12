import { useMemo, useState } from "react";
import { HugeiconsIcon } from "@hugeicons/react";
import {
  Activity01Icon,
  Alert02Icon,
  ArrowRight01Icon,
  Cancel01Icon,
  CheckmarkCircle02Icon,
  RefreshIcon,
  SparklesIcon,
  Wrench01Icon,
} from "@hugeicons/core-free-icons";
import {
  GlassActionButton,
  GlassButton,
  GlassCard,
  GlassTabs,
} from "@/components/liquid-glass";
import { GlassSelect } from "@/components/liquid-glass/glass-select";
import { toast } from "@/components/liquid-glass/glass-toast";
import {
  PageHeader,
  SectionHeading,
  StatusDotLabel,
  SurfacePanel,
} from "@/components/PanelPrimitives";
import {
  formatTimeMs,
  type ConsolePage,
  type DiagnosticCheckItem,
  type StreamEventItem,
} from "@/lib/consoleBridge";
import { useConsoleStore } from "@/lib/useConsoleStore";
import { cn } from "@/lib/utils";

type StreamCategory = "all" | "conversation" | "route" | "tool" | "system";
type StatusTone = "ok" | "warn" | "error" | "info" | "neutral";

const ALL_DEVICES_VALUE = "__all__";
const VALID_PAGES = new Set<ConsolePage>([
  "wizard",
  "bots",
  "devices",
  "voice",
  "security",
  "stream",
]);

/** 读取实时事件的毫秒时间戳（兼容 ts_ms、timestamp_ms 与 ts） */
function resolveEventTimeMs(ev: StreamEventItem): number | null {
  if (typeof ev.ts_ms === "number" && Number.isFinite(ev.ts_ms)) {
    return ev.ts_ms;
  }
  const extra = ev as unknown as Record<string, unknown>;
  if (typeof extra.timestamp_ms === "number" && Number.isFinite(extra.timestamp_ms)) {
    return extra.timestamp_ms;
  }
  if (typeof extra.ts === "number" && Number.isFinite(extra.ts)) {
    return extra.ts > 1e12 ? extra.ts : extra.ts * 1000;
  }
  if (typeof extra.ts === "string" && extra.ts.trim()) {
    const parsed = Date.parse(extra.ts);
    if (!Number.isNaN(parsed)) return parsed;
  }
  return null;
}

/** 根据事件类型与原始事件名归纳所属筛选分组与语义色点 */
function classifyEvent(
  ev: StreamEventItem,
  t: (key: string, params?: Record<string, unknown>) => string,
): {
  category: Exclude<StreamCategory, "all">;
  roleLabel: string;
  tone: StatusTone;
} {
  const extra = ev as unknown as Record<string, unknown>;
  const type = String(ev.type || "").toLowerCase();
  const rawType = String(extra.raw_event_type || "").toLowerCase();
  const role = String(extra.role || "").toLowerCase();

  // 工具调用与高危物理审批
  if (
    type === "tool" ||
    type === "approval" ||
    role === "tool" ||
    rawType === "device_invoke" ||
    rawType.startsWith("approval_")
  ) {
    return { category: "tool", roleLabel: t("stream.role.tool"), tone: "warn" };
  }

  // 智能路由与 Bot 切换
  if (type === "route" || role === "route" || rawType === "bot_switched") {
    return { category: "route", roleLabel: t("stream.role.route"), tone: "info" };
  }

  // 硬件语音输入
  if (
    type === "user" ||
    role === "user" ||
    rawType === "turn_dispatched" ||
    rawType === "stt_result"
  ) {
    return { category: "conversation", roleLabel: t("stream.role.user"), tone: "info" };
  }

  // Bot 对话回复
  if (
    type === "turn" ||
    role === "bot" ||
    rawType === "reply_chunk" ||
    rawType === "reply_final" ||
    rawType === "tts_audio" ||
    rawType === "text_delta" ||
    rawType === "assistant_card"
  ) {
    return { category: "conversation", roleLabel: t("stream.role.bot"), tone: "ok" };
  }

  // 来自控制面的 Bot 配置或路由更新事件
  if (type === "bot") {
    return { category: "route", roleLabel: t("stream.role.route"), tone: "info" };
  }

  // 其余统一归入设备与系统事件
  return {
    category: "system",
    roleLabel: type === "device" ? t("stream.roleDevice") : t("stream.role.system"),
    tone: type === "device" ? "ok" : "neutral",
  };
}

/** 解析体检项对应的修复跳转页面 */
function resolveActionPage(item: DiagnosticCheckItem): ConsolePage | null {
  if (item.action_tab && VALID_PAGES.has(item.action_tab)) {
    return item.action_tab;
  }
  const key = String(item.id || "").toLowerCase();
  if (key.includes("voice") || key.includes("media") || key.includes("tts")) return "voice";
  if (key.includes("network") || key.includes("tunnel") || key.includes("secret")) return "wizard";
  if (key.includes("bot") || key.includes("adapter")) return "bots";
  if (key.includes("device") || key.includes("hardware")) return "devices";
  if (key.includes("audit") || key.includes("security")) return "security";
  return null;
}

const DIAG_DIMENSION_KEYS = [
  "stream.diagItem1",
  "stream.diagItem2",
  "stream.diagItem3",
  "stream.diagItem4",
  "stream.diagItem5",
  "stream.diagItem6",
] as const;

export function StreamPage() {
  const {
    devices,
    streamEvents,
    streamState,
    diagnostics,
    runDiagnostics,
    setPage,
    t,
  } = useConsoleStore();

  const [categoryFilter, setCategoryFilter] = useState<StreamCategory>("all");
  const [deviceFilter, setDeviceFilter] = useState<string>(ALL_DEVICES_VALUE);
  const [clearedEvents, setClearedEvents] = useState<Set<StreamEventItem>>(() => new Set());
  const [diagRunning, setDiagRunning] = useState(false);

  // 构建设备 ID 到展示名的快速索引
  const deviceNameMap = useMemo(() => {
    const map = new Map<string, string>();
    for (const dev of devices) {
      map.set(dev.node_id, dev.display_name || dev.node_id);
    }
    return map;
  }, [devices]);

  // 汇总设备下拉选项（已绑定设备 + 流中出现过的临时节点 ID）
  const deviceOptions = useMemo(() => {
    const seen = new Set<string>();
    const list: Array<{ value: string; label: string }> = [
      { value: ALL_DEVICES_VALUE, label: t("stream.filterDevice") },
    ];
    for (const dev of devices) {
      if (!dev.node_id || seen.has(dev.node_id)) continue;
      seen.add(dev.node_id);
      list.push({
        value: dev.node_id,
        label: dev.display_name || dev.node_id,
      });
    }
    for (const ev of streamEvents) {
      if (ev.node_id && !seen.has(ev.node_id)) {
        seen.add(ev.node_id);
        list.push({ value: ev.node_id, label: ev.node_id });
      }
    }
    return list;
  }, [devices, streamEvents, t]);

  // 过滤未清空的事件列表
  const activeEvents = useMemo(
    () => streamEvents.filter((ev) => !clearedEvents.has(ev)),
    [streamEvents, clearedEvents],
  );

  // 按类型与设备筛选后的可见事件流
  const visibleEvents = useMemo(() => {
    return activeEvents.filter((ev) => {
      if (deviceFilter !== ALL_DEVICES_VALUE && ev.node_id !== deviceFilter) {
        return false;
      }
      if (categoryFilter === "all") return true;
      return classifyEvent(ev, t).category === categoryFilter;
    });
  }, [activeEvents, categoryFilter, deviceFilter, t]);

  /** 清空当前视图（仅隐藏已有事件快照，新到达的实时事件继续立即显示） */
  const handleClearView = () => {
    setClearedEvents((prev) => {
      const next = new Set(prev);
      for (const ev of streamEvents) {
        next.add(ev);
      }
      return next;
    });
    toast.info(t("stream.viewCleared"));
  };

  /** 执行一键 6 项全面健康体检 */
  const handleRunDiagnostics = async () => {
    setDiagRunning(true);
    try {
      const res = await runDiagnostics();
      if (res && Array.isArray(res.checks)) {
        const passCnt = res.checks.filter((c) => c.status === "pass").length;
        const warnCnt = res.checks.filter((c) => c.status === "warn").length;
        const failCnt = res.checks.filter((c) => c.status === "fail").length;
        toast.success(
          t("stream.diagSummary", { ok: passCnt, warn: warnCnt, error: failCnt }),
        );
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : t("common.unknown");
      toast.error(t("common.requestFailed", { error: msg }));
      throw err;
    } finally {
      setDiagRunning(false);
    }
  };

  // WebSocket 状态映射
  const wsStatus = useMemo<{ tone: StatusTone; label: string }>(() => {
    if (streamState === "connected") {
      return { tone: "ok", label: t("stream.ws.connected") };
    }
    if (streamState === "connecting") {
      return { tone: "info", label: t("stream.ws.connecting") };
    }
    if (streamState === "reconnecting") {
      return { tone: "warn", label: t("stream.ws.reconnecting", { attempt: 1 }) };
    }
    return { tone: "neutral", label: t("stream.ws.disconnected") };
  }, [streamState, t]);

  // 体检统计汇总
  const diagStats = useMemo(() => {
    const checks = diagnostics?.checks ?? [];
    let pass = 0;
    let warn = 0;
    let fail = 0;
    for (const item of checks) {
      if (item.status === "fail") fail += 1;
      else if (item.status === "warn") warn += 1;
      else pass += 1;
    }
    return { checks, pass, warn, fail };
  }, [diagnostics]);

  const hasActiveFilter = categoryFilter !== "all" || deviceFilter !== ALL_DEVICES_VALUE;

  return (
    <div className="space-y-6">
      <PageHeader
        title={t("stream.title")}
        description={t("stream.subtitle")}
        action={
          <GlassActionButton
            size="md"
            material="tinted"
            className="bg-slate-900 text-white dark:bg-sky-500 dark:text-white"
            pendingLabel={t("stream.diagRunning")}
            successLabel={t("stream.diagDone")}
            errorLabel={t("common.retry")}
            resetAfter={2200}
            onAction={handleRunDiagnostics}
          >
            {t("stream.diagBtn")}
          </GlassActionButton>
        }
      />

      {/* 主次分明的 12 栏双区布局：左 7 栏实时流 + 右 5 栏 6 项深度体检 */}
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-12 lg:items-start">
        {/* 左侧：实时对话与事件流 */}
        <SurfacePanel className="flex flex-col gap-5 lg:col-span-7">
          <SectionHeading
            title={t("stream.liveTitle")}
            description={t("stream.feedDesc")}
            trailing={
              <div className="flex flex-wrap items-center gap-3">
                <StatusDotLabel tone={wsStatus.tone} label={wsStatus.label} />
                <GlassButton
                  size="sm"
                  material="clear"
                  icon={<HugeiconsIcon icon={Cancel01Icon} />}
                  iconPosition="start"
                  disabled={activeEvents.length === 0}
                  onClick={handleClearView}
                >
                  {t("stream.clearView")}
                </GlassButton>
              </div>
            }
          />

          {/* 筛选栏：事件类型标签 + 按设备下拉选择（双侧顶部标题与底部控件精准对齐） */}
          <div className="flex flex-wrap items-end justify-between gap-4">
            <div className="max-w-full space-y-2 overflow-x-auto pb-0.5">
              <div className="text-sm font-medium text-neutral-900 dark:text-white">
                {t("stream.filterCategoryLabel")}
              </div>
              <GlassTabs<StreamCategory>
                aria-label={t("stream.filterCategoryAria")}
                size="md"
                value={categoryFilter}
                onValueChange={setCategoryFilter}
                options={[
                  { value: "all", label: t("stream.filterAll") },
                  { value: "conversation", label: t("stream.filterConversation") },
                  { value: "route", label: t("stream.filterRoute") },
                  { value: "tool", label: t("stream.filterTool") },
                  { value: "system", label: t("stream.filterSystem") },
                ]}
              />
            </div>

            <GlassSelect
              label={t("stream.filterDeviceLabel")}
              className="w-full shrink-0 sm:w-52"
              value={deviceFilter}
              onValueChange={(next) => setDeviceFilter(next || ALL_DEVICES_VALUE)}
              options={deviceOptions}
            />
          </div>

          {/* 独立滚动时间线列表 */}
          <div className="bb-scroll max-h-[560px] space-y-3 overflow-y-auto pr-1">
            {visibleEvents.length === 0 ? (
              <div className="flex flex-col items-center justify-center gap-3 rounded-2xl border border-dashed border-slate-900/15 bg-white/45 px-6 py-12 text-center dark:border-white/15 dark:bg-white/[0.02]">
                <div className="flex size-11 items-center justify-center rounded-2xl bg-sky-500/10 text-sky-600 dark:bg-sky-400/15 dark:text-sky-300">
                  <HugeiconsIcon icon={Activity01Icon} size={20} />
                </div>
                <p className="max-w-md text-sm leading-relaxed text-slate-600 dark:text-slate-400">
                  {hasActiveFilter ? t("stream.filterEmpty") : t("stream.empty")}
                </p>
                {hasActiveFilter ? (
                  <GlassButton
                    size="sm"
                    material="clear"
                    onClick={() => {
                      setCategoryFilter("all");
                      setDeviceFilter(ALL_DEVICES_VALUE);
                    }}
                  >
                    {t("stream.resetFilters")}
                  </GlassButton>
                ) : null}
              </div>
            ) : (
              <ol className="relative space-y-3 before:absolute before:top-3 before:bottom-3 before:left-[11px] before:w-px before:bg-slate-900/10 dark:before:bg-white/10">
                {visibleEvents.map((ev, index) => {
                  const meta = classifyEvent(ev, t);
                  const tsMs = resolveEventTimeMs(ev);
                  const extra = ev as unknown as Record<string, unknown>;
                  const titleText =
                    ev.title ||
                    (typeof extra.raw_event_type === "string" ? extra.raw_event_type : "") ||
                    meta.roleLabel;
                  const summaryText =
                    ev.summary ||
                    (typeof extra.text === "string" ? extra.text : "") ||
                    "";
                  const deviceLabel = ev.node_id
                    ? deviceNameMap.get(ev.node_id) || ev.node_id
                    : "";
                  const dotRingClass =
                    meta.tone === "ok"
                      ? "bg-emerald-500 ring-emerald-500/20"
                      : meta.tone === "warn"
                        ? "bg-amber-500 ring-amber-500/20"
                        : meta.tone === "error"
                          ? "bg-rose-500 ring-rose-500/20"
                          : meta.tone === "info"
                            ? "bg-sky-500 ring-sky-500/20"
                            : "bg-slate-400 ring-slate-400/20";

                  return (
                    <li
                      key={ev.id || `${tsMs ?? index}-${ev.type}-${index}`}
                      className="relative pl-7"
                    >
                      <span
                        aria-hidden="true"
                        className={cn(
                          "absolute top-4 left-[7px] size-2.5 rounded-full ring-4",
                          dotRingClass,
                        )}
                      />
                      <div className="rounded-2xl border border-slate-900/[0.07] bg-white/65 px-4 py-3.5 transition-colors hover:bg-white/85 dark:border-white/[0.08] dark:bg-white/[0.04] dark:hover:bg-white/[0.06]">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <StatusDotLabel tone={meta.tone} label={meta.roleLabel} />
                          <span className="font-mono text-xs tabular-nums text-slate-500 dark:text-slate-400">
                            {formatTimeMs(tsMs)}
                          </span>
                        </div>

                        <div className="mt-1.5 text-sm font-semibold text-slate-900 dark:text-slate-100">
                          {titleText}
                        </div>

                        {summaryText ? (
                          <p className="mt-1 break-words text-[13px] leading-relaxed text-slate-600 dark:text-slate-300">
                            {summaryText}
                          </p>
                        ) : null}

                        {deviceLabel || ev.bot_id ? (
                          <div className="mt-2.5 flex flex-wrap items-center gap-2">
                            {deviceLabel ? (
                              <span className="inline-flex items-center rounded-full border border-slate-900/[0.08] bg-slate-950/[0.03] px-2.5 py-0.5 text-[11px] font-medium text-slate-600 dark:border-white/10 dark:bg-white/[0.05] dark:text-slate-300">
                                {t("stream.devicePrefix", { label: deviceLabel })}
                              </span>
                            ) : null}
                            {ev.bot_id ? (
                              <span className="inline-flex items-center rounded-full border border-sky-500/20 bg-sky-500/10 px-2.5 py-0.5 font-mono text-[11px] font-medium text-sky-700 dark:border-sky-400/25 dark:bg-sky-400/15 dark:text-sky-300">
                                Bot: {ev.bot_id}
                              </span>
                            ) : null}
                          </div>
                        ) : null}
                      </div>
                    </li>
                  );
                })}
              </ol>
            )}
          </div>

          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-900/[0.06] pt-3 text-xs text-slate-500 dark:border-white/[0.07] dark:text-slate-400">
            <span className="tabular-nums">
              {t("stream.viewCount", {
                visible: visibleEvents.length,
                total: activeEvents.length,
              })}
            </span>
            <span>{t("stream.redactedNotice")}</span>
          </div>
        </SurfacePanel>

        {/* 右侧：一键 6 项健康体检 */}
        <SurfacePanel className="space-y-5 lg:col-span-5">
          <SectionHeading
            title={t("stream.diagTitle")}
            description={t("stream.diagDesc")}
            trailing={
              diagnostics ? (
                <GlassButton
                  size="sm"
                  material="clear"
                  icon={<HugeiconsIcon icon={RefreshIcon} />}
                  iconPosition="start"
                  disabled={diagRunning}
                  onClick={() => void handleRunDiagnostics()}
                >
                  {t("common.refresh")}
                </GlassButton>
              ) : undefined
            }
          />

          {!diagnostics ? (
            <GlassCard blur={6} className="space-y-4 p-5">
              <div className="flex items-start gap-3">
                <div className="flex size-10 shrink-0 items-center justify-center rounded-2xl bg-sky-500/12 text-sky-600 dark:bg-sky-400/15 dark:text-sky-300">
                  <HugeiconsIcon icon={SparklesIcon} size={19} />
                </div>
                <div className="min-w-0 space-y-1">
                  <div className="text-[15px] font-semibold text-slate-900 dark:text-slate-100">
                    {t("stream.diagReadyTitle")}
                  </div>
                  <p className="text-[13px] leading-relaxed text-slate-600 dark:text-slate-400">
                    {t("stream.diagEmpty")}
                  </p>
                </div>
              </div>

              <ul className="grid grid-cols-1 gap-2 border-t border-slate-900/[0.06] pt-3.5 text-[13px] text-slate-600 sm:grid-cols-2 lg:grid-cols-1 dark:border-white/[0.08] dark:text-slate-300">
                {DIAG_DIMENSION_KEYS.map((key, idx) => (
                  <li key={key} className="flex items-center gap-2.5">
                    <span className="flex size-5 shrink-0 items-center justify-center rounded-full bg-slate-900/[0.06] font-mono text-[11px] font-semibold tabular-nums text-slate-500 dark:bg-white/10 dark:text-slate-300">
                      {idx + 1}
                    </span>
                    <span>{t(key)}</span>
                  </li>
                ))}
              </ul>
            </GlassCard>
          ) : (
            <div className="space-y-4">
              {/* 顶部汇总统计条 */}
              <div className="grid grid-cols-3 gap-2.5">
                <div className="rounded-2xl border border-emerald-500/20 bg-emerald-50/70 px-3.5 py-2.5 dark:border-emerald-400/20 dark:bg-emerald-950/25">
                  <div className="flex items-center gap-1.5 text-xs font-medium text-emerald-700 dark:text-emerald-300">
                    <HugeiconsIcon icon={CheckmarkCircle02Icon} size={14} />
                    <span>{t("stream.diag.ok")}</span>
                  </div>
                  <div className="mt-1 font-mono text-xl font-semibold tabular-nums text-emerald-900 dark:text-emerald-100">
                    {diagStats.pass}
                  </div>
                </div>

                <div className="rounded-2xl border border-amber-500/25 bg-amber-50/70 px-3.5 py-2.5 dark:border-amber-400/25 dark:bg-amber-950/25">
                  <div className="flex items-center gap-1.5 text-xs font-medium text-amber-700 dark:text-amber-300">
                    <HugeiconsIcon icon={Alert02Icon} size={14} />
                    <span>{t("stream.diag.warn")}</span>
                  </div>
                  <div className="mt-1 font-mono text-xl font-semibold tabular-nums text-amber-900 dark:text-amber-100">
                    {diagStats.warn}
                  </div>
                </div>

                <div className="rounded-2xl border border-rose-500/25 bg-rose-50/70 px-3.5 py-2.5 dark:border-rose-400/25 dark:bg-rose-950/25">
                  <div className="flex items-center gap-1.5 text-xs font-medium text-rose-700 dark:text-rose-300">
                    <HugeiconsIcon icon={Wrench01Icon} size={14} />
                    <span>{t("stream.diag.error")}</span>
                  </div>
                  <div className="mt-1 font-mono text-xl font-semibold tabular-nums text-rose-900 dark:text-rose-100">
                    {diagStats.fail}
                  </div>
                </div>
              </div>

              <p className="text-xs text-slate-500 dark:text-slate-400">
                {t("stream.diagSummary", {
                  ok: diagStats.pass,
                  warn: diagStats.warn,
                  error: diagStats.fail,
                })}
              </p>

              {/* 逐项检查卡片 */}
              <div className="space-y-3">
                {diagStats.checks.map((item) => {
                  const isFail = item.status === "fail";
                  const isWarn = item.status === "warn";
                  const tone: StatusTone = isFail ? "error" : isWarn ? "warn" : "ok";
                  const statusLabel = isFail
                    ? t("stream.diag.error")
                    : isWarn
                      ? t("stream.diag.warn")
                      : t("stream.diag.ok");
                  const actionTab = resolveActionPage(item);
                  const needsFix = isFail || isWarn;

                  return (
                    <div
                      key={item.id}
                      className={cn(
                        "rounded-2xl border p-4 transition-colors",
                        isFail
                          ? "border-rose-500/25 bg-rose-50/45 dark:border-rose-400/25 dark:bg-rose-950/20"
                          : isWarn
                            ? "border-amber-500/25 bg-amber-50/45 dark:border-amber-400/25 dark:bg-amber-950/20"
                            : "border-slate-900/[0.07] bg-white/60 dark:border-white/[0.08] dark:bg-white/[0.03]",
                      )}
                    >
                      <div className="flex items-start justify-between gap-3">
                        <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
                          {item.title}
                        </h3>
                        <div className="shrink-0">
                          <StatusDotLabel tone={tone} label={statusLabel} />
                        </div>
                      </div>

                      <p className="mt-1.5 text-[13px] leading-relaxed text-slate-600 dark:text-slate-300">
                        {item.summary}
                      </p>

                      {actionTab ? (
                        <div className="mt-3 flex justify-end">
                          <GlassButton
                            size="sm"
                            material={needsFix ? "tinted" : "clear"}
                            className={
                              needsFix
                                ? "bg-slate-900/90 text-white dark:bg-white/15 dark:text-white"
                                : undefined
                            }
                            icon={<HugeiconsIcon icon={ArrowRight01Icon} />}
                            iconPosition="end"
                            onClick={() => setPage(actionTab)}
                          >
                            {needsFix ? t("stream.diagFix") : t("stream.diagGotoConfig")}
                          </GlassButton>
                        </div>
                      ) : null}
                    </div>
                  );
                })}
              </div>
            </div>
          )}
        </SurfacePanel>
      </div>
    </div>
  );
}
