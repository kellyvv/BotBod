import { useEffect, useMemo, useState } from "react";
import { HugeiconsIcon } from "@hugeicons/react";
import {
  Alert02Icon,
  Camera01Icon,
  CheckmarkCircle02Icon,
  LockIcon,
  Search01Icon,
  Shield01Icon,
} from "@hugeicons/core-free-icons";
import {
  GlassActionButton,
  GlassButton,
  GlassCard,
  GlassSlideToConfirm,
  GlassTabs,
} from "@/components/liquid-glass";
import { GlassInput } from "@/components/liquid-glass/glass-input";
import { Checkbox } from "@/components/liquid-glass/controls/Checkbox";
import { RangeSlider } from "@/components/liquid-glass/controls/RangeSlider";
import { Switch } from "@/components/liquid-glass/controls/Switch";
import { toast } from "@/components/liquid-glass/glass-toast";
import {
  PageHeader,
  SectionHeading,
  SettingRow,
  StatusDotLabel,
  SurfacePanel,
} from "@/components/PanelPrimitives";
import { formatTimeMs, type AuditEntryItem } from "@/lib/consoleBridge";
import { useConsoleStore } from "@/lib/useConsoleStore";
import { cn } from "@/lib/utils";

type DecisionFilter = "all" | "allow" | "confirm" | "block";

interface VerifyState {
  ok: boolean;
  checkedCount: number;
  detail: string;
  verifiedAtMs: number;
}

/** 将审计条目的时间字段（毫秒时间戳或 ISO 时间串）统一转为可展示时间文本 */
function resolveAuditTimeMs(entry: AuditEntryItem): number | null {
  if (typeof entry.ts_ms === "number" && Number.isFinite(entry.ts_ms)) {
    return entry.ts_ms;
  }
  const rawTs = (entry as unknown as Record<string, unknown>).ts;
  if (typeof rawTs === "number" && Number.isFinite(rawTs)) {
    return rawTs > 1e12 ? rawTs : rawTs * 1000;
  }
  if (typeof rawTs === "string" && rawTs.trim()) {
    const parsed = Date.parse(rawTs);
    if (!Number.isNaN(parsed)) return parsed;
  }
  return null;
}

/** 统一读取审计条目的策略裁决结果 */
function resolveAuditDecision(entry: AuditEntryItem): "allow" | "confirm" | "block" {
  const raw = String(entry.final || entry.decision || "allow")
    .trim()
    .toLowerCase();
  if (raw === "block" || raw === "deny") return "block";
  if (raw === "confirm" || raw === "pending") return "confirm";
  return "allow";
}

/** 统一读取审计条目的哈希指纹（兼容 entry_hash 与 hash） */
function resolveAuditHash(entry: AuditEntryItem): string {
  if (typeof entry.entry_hash === "string" && entry.entry_hash.trim()) {
    return entry.entry_hash.trim();
  }
  const rawHash = (entry as unknown as Record<string, unknown>).hash;
  return typeof rawHash === "string" ? rawHash.trim() : "";
}

/** 将参数摘要序列化为紧凑单行文本 */
function formatParamsSummary(summary: AuditEntryItem["params_summary"]): string {
  if (!summary) return "—";
  if (typeof summary === "string") return summary || "—";
  const keys = Object.keys(summary);
  if (keys.length === 0) return "—";
  try {
    return JSON.stringify(summary);
  } catch {
    return "—";
  }
}

function clampTimeout(value: number | undefined): number {
  const num = Number(value ?? 60);
  if (!Number.isFinite(num)) return 60;
  return Math.min(120, Math.max(10, Math.round(num)));
}

export function SecurityPage() {
  const { api, security, devices, auditEntries, theme, refreshAll, t } = useConsoleStore();

  // 安全策略表单本地状态
  const [dndEnabled, setDndEnabled] = useState<boolean>(Boolean(security?.dnd_enabled));
  const [quietEnabled, setQuietEnabled] = useState<boolean>(
    Boolean(security?.quiet_hours?.enabled),
  );
  const [quietStart, setQuietStart] = useState<string>(security?.quiet_hours?.start || "23:00");
  const [quietEnd, setQuietEnd] = useState<string>(security?.quiet_hours?.end || "07:00");
  const [requirePhysical, setRequirePhysical] = useState<boolean>(
    security?.require_physical_for_high_risk !== false,
  );
  const [approvalTimeout, setApprovalTimeout] = useState<number>(
    clampTimeout(security?.approval_timeout_s),
  );
  const [cameraNodes, setCameraNodes] = useState<string[]>(
    Array.isArray(security?.camera_authorized_nodes) ? [...security.camera_authorized_nodes] : [],
  );

  // 哈希链核验与审计筛选状态
  const [verifying, setVerifying] = useState(false);
  const [verifyResult, setVerifyResult] = useState<VerifyState | null>(null);
  const [decisionFilter, setDecisionFilter] = useState<DecisionFilter>("all");
  const [searchQuery, setSearchQuery] = useState("");

  useEffect(() => {
    if (!security) return;
    setDndEnabled(Boolean(security.dnd_enabled));
    setQuietEnabled(Boolean(security.quiet_hours?.enabled));
    setQuietStart(security.quiet_hours?.start || "23:00");
    setQuietEnd(security.quiet_hours?.end || "07:00");
    setRequirePhysical(security.require_physical_for_high_risk !== false);
    setApprovalTimeout(clampTimeout(security.approval_timeout_s));
    setCameraNodes(
      Array.isArray(security.camera_authorized_nodes) ? [...security.camera_authorized_nodes] : [],
    );
  }, [security]);

  const pendingApprovals = useMemo(
    () => (Array.isArray(security?.pending_approvals) ? security.pending_approvals : []),
    [security],
  );

  const cameraNodeSet = useMemo(() => new Set(cameraNodes), [cameraNodes]);

  const toggleCameraNode = (nodeId: string, checked: boolean) => {
    setCameraNodes((prev) => {
      const next = new Set(prev);
      if (checked) {
        next.add(nodeId);
      } else {
        next.delete(nodeId);
      }
      return Array.from(next);
    });
  };

  /** 保存当前安全主权策略 */
  const handleSavePolicy = async () => {
    await api.updateSecurityPolicy({
      dnd_enabled: dndEnabled,
      quiet_hours: {
        enabled: quietEnabled,
        start: quietStart || "23:00",
        end: quietEnd || "07:00",
      },
      approval_timeout_s: clampTimeout(approvalTimeout),
      camera_authorized_nodes: cameraNodes,
      require_physical_for_high_risk: requirePhysical,
    });
    await refreshAll(true);
    toast.success(t("security.policySaved"));
  };

  /** 应急滑动冻结：立即开启全局免打扰、清空摄像头临时授权并强制实体确认 */
  const handleEmergencyFreeze = async () => {
    await api.updateSecurityPolicy({
      dnd_enabled: true,
      quiet_hours: {
        enabled: quietEnabled,
        start: quietStart || "23:00",
        end: quietEnd || "07:00",
      },
      approval_timeout_s: clampTimeout(approvalTimeout),
      camera_authorized_nodes: [],
      require_physical_for_high_risk: true,
    });
    setDndEnabled(true);
    setCameraNodes([]);
    setRequirePhysical(true);
    await refreshAll(true);
    toast.success(t("security.emergencyDone"));
  };

  /** 一键校验防篡改审计哈希链 */
  const handleVerifyChain = async () => {
    setVerifying(true);
    try {
      const res = await api.verifySecurityAudit();
      const isOk = Boolean(res.ok && res.valid !== false);
      const checkedCount = Number(
        res.checked_entries ?? res.checked ?? res.entries_checked ?? auditEntries.length ?? 0,
      );
      const detail =
        res.detail ||
        (isOk
          ? t("security.verifyOk", { count: checkedCount })
          : t("security.auditTampered"));

      setVerifyResult({
        ok: isOk,
        checkedCount,
        detail,
        verifiedAtMs: Date.now(),
      });

      if (isOk) {
        toast.success(t("security.verifyOk", { count: checkedCount }));
      } else {
        toast.error(detail);
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : t("common.unknown");
      setVerifyResult({
        ok: false,
        checkedCount: 0,
        detail: msg,
        verifiedAtMs: Date.now(),
      });
      toast.error(t("common.requestFailed", { error: msg }));
    } finally {
      setVerifying(false);
    }
  };

  /** 按裁决与关键词过滤审计记录 */
  const filteredAudit = useMemo(() => {
    const keyword = searchQuery.trim().toLowerCase();
    return auditEntries.filter((entry) => {
      const decision = resolveAuditDecision(entry);
      if (decisionFilter !== "all" && decision !== decisionFilter) {
        return false;
      }
      if (!keyword) return true;
      const summaryText = formatParamsSummary(entry.params_summary);
      const haystack = `${entry.command || ""} ${entry.reason || ""} ${summaryText}`.toLowerCase();
      return haystack.includes(keyword);
    });
  }, [auditEntries, decisionFilter, searchQuery]);

  const decisionCounts = useMemo(() => {
    let allow = 0;
    let confirm = 0;
    let block = 0;
    for (const entry of auditEntries) {
      const dec = resolveAuditDecision(entry);
      if (dec === "block") block += 1;
      else if (dec === "confirm") confirm += 1;
      else allow += 1;
    }
    return { total: auditEntries.length, allow, confirm, block };
  }, [auditEntries]);

  return (
    <div className="space-y-6">
      <PageHeader
        title={t("security.title")}
        description={t("security.subtitle")}
        action={
          <GlassActionButton
            size="md"
            material="tinted"
            className="bg-slate-900 text-white dark:bg-sky-500 dark:text-white"
            pendingLabel={t("common.saving")}
            successLabel={t("common.saved")}
            errorLabel={t("common.retry")}
            resetAfter={2200}
            onAction={handleSavePolicy}
            onActionError={(err) => {
              const msg = err instanceof Error ? err.message : t("common.unknown");
              toast.error(t("common.requestFailed", { error: msg }));
            }}
          >
            {t("common.save")}
          </GlassActionButton>
        }
      />

      {/* 待确认高危物理操作提醒卡：有挂起审批时在顶部醒目呈现 */}
      {pendingApprovals.length > 0 ? (
        <GlassCard
          blur={6}
          className="border border-amber-500/35 bg-amber-50/75 p-5 dark:border-amber-400/30 dark:bg-amber-950/35"
        >
          <div className="flex flex-wrap items-start justify-between gap-4">
            <div className="flex min-w-0 items-start gap-3">
              <div className="mt-0.5 flex size-9 shrink-0 items-center justify-center rounded-2xl bg-amber-500/15 text-amber-600 dark:bg-amber-400/15 dark:text-amber-300">
                <HugeiconsIcon icon={Alert02Icon} size={18} />
              </div>
              <div className="min-w-0 space-y-1">
                <div className="text-[15px] font-semibold text-amber-950 dark:text-amber-100">
                  {t("security.pendingBanner", { count: pendingApprovals.length })}
                </div>
                <p className="text-[13px] leading-relaxed text-amber-800/90 dark:text-amber-200/80">
                  {t("security.pendingNote")}
                </p>
              </div>
            </div>
            <StatusDotLabel
              tone="warn"
              label={t("security.pendingCountLabel", { count: pendingApprovals.length })}
            />
          </div>

          <div className="mt-4 grid grid-cols-1 gap-3 md:grid-cols-2">
            {pendingApprovals.map((item) => {
              const extraCommand = (item as unknown as Record<string, unknown>).command;
              const titleText =
                item.title ||
                (typeof extraCommand === "string" && extraCommand) ||
                t("security.pendingDefaultAction");
              return (
                <div
                  key={item.approval_id}
                  className="flex flex-col justify-between gap-2 rounded-2xl border border-amber-500/20 bg-white/75 px-4 py-3 dark:border-amber-400/20 dark:bg-slate-950/45"
                >
                  <div className="flex items-center justify-between gap-3">
                    <span className="truncate text-sm font-semibold text-slate-900 dark:text-slate-100">
                      {titleText}
                    </span>
                    <code className="shrink-0 rounded-lg bg-amber-500/10 px-2 py-0.5 font-mono text-[11px] font-medium text-amber-800 dark:text-amber-200">
                      {item.approval_id}
                    </code>
                  </div>
                  {item.summary ? (
                    <p className="line-clamp-2 text-[13px] leading-snug text-slate-600 dark:text-slate-300">
                      {item.summary}
                    </p>
                  ) : null}
                  <div className="flex items-center justify-between pt-0.5 text-xs text-amber-700 dark:text-amber-300">
                    <span>{t("security.pendingWaitStatus")}</span>
                    <span className="tabular-nums">
                      {t("security.pendingTimeout", { seconds: approvalTimeout })}
                    </span>
                  </div>
                </div>
              );
            })}
          </div>
        </GlassCard>
      ) : null}

      {/* 面板 1：物理边界与安静时段策略 */}
      <SurfacePanel className="space-y-6">
        <SectionHeading
          title={t("security.policyTitle")}
          description={t("security.policyDesc")}
          trailing={
            <StatusDotLabel
              tone={dndEnabled ? "warn" : "ok"}
              label={dndEnabled ? t("top.dnd.on") : t("top.dnd.off")}
            />
          }
        />

        <div className="divide-y divide-slate-900/[0.06] dark:divide-white/[0.07]">
          {/* 全局免打扰 */}
          <SettingRow
            label={t("security.dndEnabled")}
            description={t("security.dndDesc")}
            className="border-b-0 pt-1"
          >
            <Switch
              checked={dndEnabled}
              onChange={setDndEnabled}
              color="#0284c7"
              theme={theme}
              label=""
            />
          </SettingRow>

          {/* 夜间静默时段与起止时间 */}
          <div className="space-y-3 py-3.5">
            <div className="flex flex-wrap items-center justify-between gap-4">
              <div className="min-w-0 flex-1 space-y-0.5">
                <div className="text-sm font-medium text-slate-900 dark:text-slate-100">
                  {t("security.quietHoursTitle")}
                </div>
                <div className="text-[13px] leading-snug text-slate-500 dark:text-slate-400">
                  {t("security.quietHoursDesc")}
                </div>
              </div>
              <div className="flex shrink-0 items-center gap-3">
                <span className="font-mono text-xs tabular-nums text-slate-500 dark:text-slate-400">
                  {quietStart} — {quietEnd}
                </span>
                <Switch
                  checked={quietEnabled}
                  onChange={setQuietEnabled}
                  color="#0284c7"
                  theme={theme}
                  label=""
                />
              </div>
            </div>

            <div
              className={cn(
                "grid grid-cols-1 gap-4 rounded-2xl border border-slate-900/[0.06] bg-white/55 p-4 transition-opacity sm:grid-cols-2 dark:border-white/[0.08] dark:bg-white/[0.03]",
                quietEnabled ? "opacity-100" : "opacity-65",
              )}
            >
              <label className="flex flex-col gap-1.5">
                <span className="text-[13px] font-medium text-slate-700 dark:text-slate-300">
                  {t("security.dndStart")}
                </span>
                <input
                  type="time"
                  value={quietStart}
                  onChange={(e) => setQuietStart(e.target.value)}
                  className="h-10 w-full rounded-full border border-slate-900/12 bg-white/85 px-4 font-mono text-sm tabular-nums text-slate-900 outline-none transition focus:border-sky-500 focus:ring-2 focus:ring-sky-500/25 dark:border-white/15 dark:bg-slate-900/70 dark:text-slate-100"
                />
              </label>

              <label className="flex flex-col gap-1.5">
                <span className="text-[13px] font-medium text-slate-700 dark:text-slate-300">
                  {t("security.dndEnd")}
                </span>
                <input
                  type="time"
                  value={quietEnd}
                  onChange={(e) => setQuietEnd(e.target.value)}
                  className="h-10 w-full rounded-full border border-slate-900/12 bg-white/85 px-4 font-mono text-sm tabular-nums text-slate-900 outline-none transition focus:border-sky-500 focus:ring-2 focus:ring-sky-500/25 dark:border-white/15 dark:bg-slate-900/70 dark:text-slate-100"
                />
              </label>
            </div>
          </div>

          {/* 高风险物理操作强制实体确认 */}
          <SettingRow
            label={t("security.highRiskLabel")}
            description={t("security.highRiskDesc")}
            className="border-b-0"
          >
            <Switch
              checked={requirePhysical}
              onChange={setRequirePhysical}
              color="#0284c7"
              theme={theme}
              label=""
            />
          </SettingRow>

          {/* 高危审批等待超时滑块 */}
          <div className="space-y-3 py-4">
            <div className="flex flex-wrap items-baseline justify-between gap-2">
              <div className="space-y-0.5">
                <div className="text-sm font-medium text-slate-900 dark:text-slate-100">
                  {t("security.approvalTimeout", { seconds: approvalTimeout })}
                </div>
                <div className="text-[13px] text-slate-500 dark:text-slate-400">
                  {t("security.approvalTimeoutDesc")}
                </div>
              </div>
              <span className="rounded-full bg-sky-500/10 px-3 py-1 font-mono text-sm font-semibold tabular-nums text-sky-700 dark:bg-sky-400/15 dark:text-sky-300">
                {approvalTimeout}s
              </span>
            </div>

            <div className="pt-1">
              <RangeSlider
                value={approvalTimeout}
                onChange={(val) => setApprovalTimeout(clampTimeout(val))}
                min={10}
                max={120}
                step={1}
                color="#0284c7"
                theme={theme}
                label=""
                showValue={false}
              />
              <div className="mt-1 flex max-w-md justify-between px-1 font-mono text-[11px] tabular-nums text-slate-400 dark:text-slate-500">
                <span>10s</span>
                <span>60s</span>
                <span>120s</span>
              </div>
            </div>
          </div>
        </div>

        {/* 摄像头物理授权白名单 */}
        <div className="space-y-3.5 border-t border-slate-900/[0.06] pt-5 dark:border-white/[0.07]">
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div className="flex items-start gap-2.5">
              <span className="mt-0.5 flex size-8 shrink-0 items-center justify-center rounded-xl bg-sky-500/10 text-sky-600 dark:bg-sky-400/15 dark:text-sky-300">
                <HugeiconsIcon icon={Camera01Icon} size={16} />
              </span>
              <div className="space-y-0.5">
                <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
                  {t("security.cameraWhitelist")}
                </h3>
                <p className="text-[13px] leading-snug text-slate-500 dark:text-slate-400">
                  {t("security.cameraWhitelistHint")}
                </p>
              </div>
            </div>
            <span className="rounded-full border border-slate-900/[0.08] bg-white/60 px-3 py-1 text-xs font-medium tabular-nums text-slate-600 dark:border-white/10 dark:bg-white/[0.05] dark:text-slate-300">
              {t("security.cameraAuthorizedCount", {
                authorized: cameraNodes.length,
                total: devices.length,
              })}
            </span>
          </div>

          {devices.length === 0 ? (
            <div className="rounded-2xl border border-dashed border-slate-900/15 bg-white/40 px-5 py-6 text-center text-sm text-slate-500 dark:border-white/15 dark:bg-white/[0.02] dark:text-slate-400">
              {t("security.noDevicesForCamera")}
            </div>
          ) : (
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
              {devices.map((dev) => {
                const checked = cameraNodeSet.has(dev.node_id);
                return (
                  <div
                    key={dev.node_id}
                    className={cn(
                      "flex items-start justify-between gap-3 rounded-2xl border px-4 py-3.5 transition-colors",
                      checked
                        ? "border-sky-500/35 bg-sky-50/55 dark:border-sky-400/35 dark:bg-sky-950/25"
                        : "border-slate-900/[0.07] bg-white/55 dark:border-white/[0.08] dark:bg-white/[0.03]",
                    )}
                  >
                    <div className="min-w-0 flex-1">
                      <Checkbox
                        checked={checked}
                        onChange={(next) => toggleCameraNode(dev.node_id, next)}
                        color="#0284c7"
                        theme={theme}
                        label={dev.display_name || dev.node_id}
                        description={dev.node_id}
                      />
                    </div>
                    <div className="shrink-0 pt-0.5">
                      <StatusDotLabel
                        tone={dev.online ? "ok" : "neutral"}
                        label={dev.online ? t("common.online") : t("common.offline")}
                      />
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>

        {/* 底部应急冻结 / 全静音滑动确认条 */}
        <div className="rounded-2xl border border-rose-500/20 bg-rose-50/50 p-4 sm:p-5 dark:border-rose-400/20 dark:bg-rose-950/20">
          <div className="flex flex-col gap-4 lg:flex-row lg:items-center lg:justify-between">
            <div className="min-w-0 space-y-1">
              <div className="flex items-center gap-2 text-sm font-semibold text-rose-900 dark:text-rose-200">
                <HugeiconsIcon icon={LockIcon} size={16} />
                <span>{t("security.emergencyTitle")}</span>
              </div>
              <p className="text-[13px] leading-relaxed text-rose-800/80 dark:text-rose-200/75">
                {t("security.emergencyDesc")}
              </p>
            </div>
            <div className="w-full shrink-0 lg:w-[340px]">
              <GlassSlideToConfirm
                size="md"
                hint
                shimmer
                resetAfter={3200}
                fillClassName="bg-rose-600 text-white dark:bg-rose-500 dark:text-white"
                icon={<HugeiconsIcon icon={LockIcon} size={16} />}
                pendingLabel={t("security.emergencyPending")}
                successLabel={t("security.emergencySuccess")}
                errorLabel={t("security.emergencyError")}
                onConfirm={handleEmergencyFreeze}
                onConfirmError={(err) => {
                  const msg = err instanceof Error ? err.message : t("common.unknown");
                  toast.error(t("common.requestFailed", { error: msg }));
                }}
              >
                {t("security.emergencySliderText")}
              </GlassSlideToConfirm>
            </div>
          </div>
        </div>
      </SurfacePanel>

      {/* 面板 2：防篡改哈希链审计流水 */}
      <SurfacePanel className="space-y-5">
        <SectionHeading
          title={t("security.auditTitle")}
          description={t("security.auditSectionDesc")}
          trailing={
            <GlassButton
              size="sm"
              material="clear"
              icon={<HugeiconsIcon icon={Shield01Icon} />}
              iconPosition="start"
              disabled={verifying}
              onClick={() => void handleVerifyChain()}
            >
              {verifying ? t("security.verifying") : t("security.verifyBtn")}
            </GlassButton>
          }
        />

        {/* 哈希链校验结果条 */}
        {verifyResult ? (
          <div
            className={cn(
              "flex flex-wrap items-center justify-between gap-3 rounded-2xl border px-4 py-3 text-sm",
              verifyResult.ok
                ? "border-emerald-500/25 bg-emerald-50/75 text-emerald-900 dark:border-emerald-400/25 dark:bg-emerald-950/30 dark:text-emerald-200"
                : "border-rose-500/30 bg-rose-50/80 text-rose-900 dark:border-rose-400/30 dark:bg-rose-950/35 dark:text-rose-200",
            )}
          >
            <div className="flex min-w-0 items-center gap-2.5">
              <HugeiconsIcon
                icon={verifyResult.ok ? CheckmarkCircle02Icon : Alert02Icon}
                size={18}
                className="shrink-0"
              />
              <div className="min-w-0">
                <span className="font-semibold">
                  {verifyResult.ok
                    ? t("security.verifyOk", { count: verifyResult.checkedCount })
                    : t("security.auditIntegrityError")}
                </span>
                {verifyResult.detail ? (
                  <span className="ml-2 text-[13px] opacity-85">· {verifyResult.detail}</span>
                ) : null}
              </div>
            </div>
            <span className="shrink-0 font-mono text-xs tabular-nums opacity-75">
              {t("security.auditVerifiedAt", { time: formatTimeMs(verifyResult.verifiedAtMs) })}
            </span>
          </div>
        ) : null}

        {/* 裁决标签与关键词搜索筛选栏 */}
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="max-w-full overflow-x-auto pb-0.5">
            <GlassTabs<DecisionFilter>
              aria-label={t("security.filterDecision")}
              size="sm"
              value={decisionFilter}
              onValueChange={setDecisionFilter}
              options={[
                { value: "all", label: t("security.filterAllCount", { count: decisionCounts.total }) },
                { value: "allow", label: `allow (${decisionCounts.allow})` },
                { value: "confirm", label: `confirm (${decisionCounts.confirm})` },
                { value: "block", label: `block (${decisionCounts.block})` },
              ]}
            />
          </div>

          <GlassInput
            size="sm"
            className="w-full sm:w-72"
            value={searchQuery}
            onValueChange={setSearchQuery}
            placeholder={t("security.filterSearch")}
            clearLabel={t("common.clear")}
            aria-label={t("security.filterSearch")}
            start={<HugeiconsIcon icon={Search01Icon} />}
          />
        </div>

        {/* 清爽响应式审计流水表 */}
        <div className="bb-scroll overflow-x-auto rounded-2xl border border-slate-900/[0.07] bg-white/50 dark:border-white/[0.08] dark:bg-black/20">
          <table className="w-full min-w-[760px] border-collapse text-left text-[13px]">
            <thead>
              <tr className="border-b border-slate-900/[0.07] bg-slate-950/[0.025] text-xs font-semibold text-slate-500 dark:border-white/[0.08] dark:bg-white/[0.03] dark:text-slate-400">
                <th className="whitespace-nowrap px-4 py-3">{t("security.colTime")}</th>
                <th className="whitespace-nowrap px-4 py-3">{t("security.colCommand")}</th>
                <th className="whitespace-nowrap px-4 py-3">{t("security.colSummary")}</th>
                <th className="whitespace-nowrap px-4 py-3">{t("security.colDecision")}</th>
                <th className="whitespace-nowrap px-4 py-3">{t("security.colReason")}</th>
                <th className="whitespace-nowrap px-4 py-3">{t("security.colHash")}</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-900/[0.05] dark:divide-white/[0.06]">
              {filteredAudit.length === 0 ? (
                <tr>
                  <td
                    colSpan={6}
                    className="px-4 py-10 text-center text-sm text-slate-500 dark:text-slate-400"
                  >
                    {t("security.auditEmpty")}
                  </td>
                </tr>
              ) : (
                filteredAudit.map((entry, idx) => {
                  const tsMs = resolveAuditTimeMs(entry);
                  const decision = resolveAuditDecision(entry);
                  const tone =
                    decision === "block" ? "error" : decision === "confirm" ? "warn" : "ok";
                  const fullHash = resolveAuditHash(entry);
                  const shortHash = fullHash
                    ? fullHash.length > 14
                      ? `${fullHash.slice(0, 14)}…`
                      : fullHash
                    : "—";
                  const paramsText = formatParamsSummary(entry.params_summary);
                  const rowKey = `${entry.seq ?? idx}-${fullHash || entry.command}-${tsMs ?? idx}`;

                  return (
                    <tr
                      key={rowKey}
                      className="transition-colors hover:bg-slate-900/[0.025] dark:hover:bg-white/[0.03]"
                    >
                      <td className="whitespace-nowrap px-4 py-3 font-mono text-xs tabular-nums text-slate-500 dark:text-slate-400">
                        {formatTimeMs(tsMs)}
                      </td>
                      <td className="whitespace-nowrap px-4 py-3 font-mono text-[13px] font-medium text-slate-900 dark:text-slate-100">
                        {entry.command || "—"}
                      </td>
                      <td
                        className="max-w-[230px] truncate px-4 py-3 font-mono text-xs text-slate-600 dark:text-slate-300"
                        title={paramsText}
                      >
                        {paramsText}
                      </td>
                      <td className="whitespace-nowrap px-4 py-3">
                        <StatusDotLabel tone={tone} label={decision} />
                      </td>
                      <td
                        className="max-w-[260px] truncate px-4 py-3 text-slate-700 dark:text-slate-300"
                        title={entry.reason || ""}
                      >
                        {entry.reason || "—"}
                      </td>
                      <td
                        className="whitespace-nowrap px-4 py-3 font-mono text-xs text-slate-500 dark:text-slate-400"
                        title={fullHash || undefined}
                      >
                        {shortHash}
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-slate-500 dark:text-slate-400">
          <span className="tabular-nums">
            {t("security.auditShowingCount", {
              visible: filteredAudit.length,
              total: auditEntries.length,
            })}
          </span>
          <span>{t("security.auditVerifyHint", { btn: t("security.verifyBtn") })}</span>
        </div>
      </SurfacePanel>
    </div>
  );
}
