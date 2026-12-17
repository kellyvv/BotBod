import { useCallback, useEffect, useMemo, useState } from "react";
import { HugeiconsIcon } from "@hugeicons/react";
import {
  Add01Icon,
  CheckmarkCircle02Icon,
  Delete02Icon,
  Download01Icon,
  PauseIcon,
  PlayIcon,
  RefreshIcon,
  SparklesIcon,
} from "@hugeicons/core-free-icons";
import { GlassButton, GlassTabs } from "@/components/liquid-glass";
import { GlassInput } from "@/components/liquid-glass/glass-input";
import { Switch } from "@/components/liquid-glass/controls/Switch";
import { toast } from "@/components/liquid-glass/glass-toast";
import {
  PageHeader,
  SectionHeading,
  SettingRow,
  StatusDotLabel,
  SurfacePanel,
} from "@/components/PanelPrimitives";
import type {
  AutomationRuleItem,
  CollaborationDivergenceItem,
  CollaborationMissingRoleItem,
  CollaborationSessionItem,
  ControlIntentResultData,
  DeviceGrantItem,
  EvolutionOverviewData,
  FollowupReportData,
  RulePreviewBranch,
  RulePreviewData,
} from "@/lib/consoleBridge";
import { useConsoleStore } from "@/lib/useConsoleStore";

type CompanionTab = "profile" | "jobs" | "rules" | "memory" | "collab";
type TranslateFn = (key: string, params?: Record<string, unknown>) => string;

function errText(err: unknown, fallback: string): string {
  return err instanceof Error && err.message ? err.message : fallback;
}

function getRuleBranchLabel(branchKey: string, br: RulePreviewBranch, t: TranslateFn): string {
  if (branchKey === "day_success") return t("companion.rules.branch.day_success");
  if (branchKey === "day_failure") return t("companion.rules.branch.day_failure");
  if (branchKey === "night_quiet") return t("companion.rules.branch.night_quiet");
  return br.branch || branchKey;
}

function formatRuleBranchAction(br: RulePreviewBranch, t: TranslateFn): string {
  const flags: string[] = [];
  if (br.will_speak) flags.push(t("companion.rules.action.speak"));
  if (br.will_display) {
    flags.push(
      br.badge_only ? t("companion.rules.action.badgeOnly") : t("companion.rules.action.display"),
    );
  }
  if (br.wake_screen) flags.push(t("companion.rules.action.wakeScreen"));
  if (flags.length === 0) flags.push(t("companion.rules.action.silent"));
  return flags.join(" · ");
}

function formatDivergenceItem(
  item: CollaborationDivergenceItem | string,
  t: TranslateFn,
): string {
  if (typeof item === "string") return item;
  if (item.type === "omission_or_gap") {
    const who = [item.reported_by, item.role].filter(Boolean).join("/");
    const prefix = t("companion.collab.omissionPrefix");
    return `${who ? `[${who}] ${prefix}: ` : `${prefix}: `}${item.statement || item.topic || ""}`;
  }
  const positions = Array.isArray(item.positions)
    ? item.positions
        .map((pos) => `${pos.bot_id || ""}(${pos.role || ""}): ${pos.statement || ""}`)
        .filter(Boolean)
        .join(" vs ")
    : "";
  if (positions) return `${item.topic ? `${item.topic} — ` : ""}${positions}`;
  return item.statement || item.topic || t("companion.collab.divergenceFallback");
}

function formatMissingRoleItem(
  item: CollaborationMissingRoleItem | string,
  t: TranslateFn,
): string {
  if (typeof item === "string") return item;
  const who = [item.bot_id, item.role].filter(Boolean).join("/");
  const detail = item.reason || item.status || t("companion.collab.missingFallback");
  return who ? `${who}: ${detail}` : detail;
}

export function CompanionPage() {
  const { api, devices, botsData, theme, t } = useConsoleStore();
  const [tab, setTab] = useState<CompanionTab>("profile");
  const [loading, setLoading] = useState(false);
  const [data, setData] = useState<EvolutionOverviewData | null>(null);

  // 伙伴档案表单
  const [displayName, setDisplayName] = useState("");
  const [personaStyle, setPersonaStyle] = useState("");
  const [voicePref, setVoicePref] = useState("");
  const [quietStart, setQuietStart] = useState("22");
  const [quietEnd, setQuietEnd] = useState("7");
  const [proactiveEnabled, setProactiveEnabled] = useState(true);
  const [savingProfile, setSavingProfile] = useState(false);
  const [savingGrantNode, setSavingGrantNode] = useState<string | null>(null);

  // 主动消息联调
  const [noticeNode, setNoticeNode] = useState("");
  const [noticeTitle, setNoticeTitle] = useState("");
  const [noticeSummary, setNoticeSummary] = useState("");
  const [noticeHour, setNoticeHour] = useState("");
  const [sendingNotice, setSendingNotice] = useState(false);

  // 专注计时与远程构建
  const [focusPurpose, setFocusPurpose] = useState("");
  const [focusMinutes, setFocusMinutes] = useState("25");
  const [buildProject, setBuildProject] = useState("botbod");
  const [buildNumber, setBuildNumber] = useState("101");
  const [buildOutcome, setBuildOutcome] = useState<"succeeded" | "failed">("failed");
  const [buildErrorReason, setBuildErrorReason] = useState("");
  const [handoffTarget, setHandoffTarget] = useState("");
  const [followupQuery, setFollowupQuery] = useState("");
  const [followupBot, setFollowupBot] = useState("");
  const [followupResult, setFollowupResult] = useState<FollowupReportData | null>(null);

  // 规则与四句指令边界
  const [ruleText, setRuleText] = useState("");
  const [rulePreview, setRulePreview] = useState<RulePreviewData | null>(null);
  const [intentInput, setIntentInput] = useState("");
  const [intentResult, setIntentResult] = useState<ControlIntentResultData | null>(null);

  // 长期记忆
  const [memCategory, setMemCategory] = useState<"preference" | "fact" | "relationship">(
    "preference",
  );
  const [memKey, setMemKey] = useState("");
  const [memContent, setMemContent] = useState("");
  const [memConfirmNow, setMemConfirmNow] = useState(true);

  // 受控多方协作
  const [collabGoal, setCollabGoal] = useState("");
  const [collabSummary, setCollabSummary] = useState("");
  const [collabRolesText, setCollabRolesText] = useState("");
  const [collabFollowupMap, setCollabFollowupMap] = useState<Record<string, string>>({});
  const [collabFollowupBotMap, setCollabFollowupBotMap] = useState<Record<string, string>>({});
  const [collabFollowupOut, setCollabFollowupOut] = useState<Record<string, string>>({});

  const defaultNodeId = useMemo(
    () => noticeNode || devices[0]?.node_id || data?.playout_nodes[0]?.node_id || "screen-1",
    [noticeNode, devices, data],
  );
  const defaultBotId = useMemo(
    () => followupBot || botsData?.default_bot_id || botsData?.bots[0]?.bot_id || "default-bot",
    [followupBot, botsData],
  );

  const loadOverview = useCallback(
    async (silent = false) => {
      if (!silent) setLoading(true);
      try {
        const res = await api.getEvolutionOverview();
        setData(res);
        setDisplayName(res.profile.display_name || "");
        setPersonaStyle(res.profile.persona_style || "");
        setVoicePref(res.profile.voice_pref || "");
        setProactiveEnabled(Boolean(res.profile.proactive_enabled));
        setQuietStart(
          res.profile.quiet_start_hour !== null && res.profile.quiet_start_hour !== undefined
            ? String(res.profile.quiet_start_hour)
            : "",
        );
        setQuietEnd(
          res.profile.quiet_end_hour !== null && res.profile.quiet_end_hour !== undefined
            ? String(res.profile.quiet_end_hour)
            : "",
        );
      } catch (err) {
        if (!silent) toast.error(errText(err, t("common.loadFailed")));
      } finally {
        if (!silent) setLoading(false);
      }
    },
    [api, t],
  );

  useEffect(() => {
    void loadOverview(false);
  }, [loadOverview]);

  const tabOptions = useMemo(
    () => [
      { value: "profile" as const, label: t("companion.tab.profile") },
      { value: "jobs" as const, label: t("companion.tab.jobs") },
      { value: "rules" as const, label: t("companion.tab.rules") },
      { value: "memory" as const, label: t("companion.tab.memory") },
      { value: "collab" as const, label: t("companion.tab.collab") },
    ],
    [t],
  );

  // 保存伙伴档案
  const handleSaveProfile = async () => {
    setSavingProfile(true);
    try {
      const qsTrim = quietStart.trim();
      const qeTrim = quietEnd.trim();
      const clearQuiet = qsTrim === "" && qeTrim === "";
      await api.updateCompanionProfile({
        display_name: displayName.trim() || undefined,
        persona_style: personaStyle.trim() || undefined,
        voice_pref: voicePref.trim() || undefined,
        proactive_enabled: proactiveEnabled,
        clear_quiet_hours: clearQuiet,
        quiet_start_hour: clearQuiet ? undefined : Number(qsTrim),
        quiet_end_hour: clearQuiet ? undefined : Number(qeTrim),
      });
      toast.success(t("companion.profile.saved"));
      await loadOverview(true);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    } finally {
      setSavingProfile(false);
    }
  };

  // 下发缓冲档位
  const handlePushBuffer = async (nodeId: string, prebufMs: 120 | 240 | 560) => {
    try {
      await api.setPlayoutBuffer({ node_id: nodeId, prebuf_ms: prebufMs, reason: "console" });
      toast.success(t("companion.playout.updated", { ms: prebufMs, node: nodeId }));
      await loadOverview(true);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    }
  };

  // 发送主动通知
  const handleSendNotice = async () => {
    if (!noticeTitle.trim() || !noticeSummary.trim()) return;
    setSendingNotice(true);
    try {
      const hourVal = noticeHour.trim() === "" ? null : Number(noticeHour.trim());
      const res = await api.sendProactiveNotice({
        node_id: defaultNodeId,
        title: noticeTitle.trim(),
        summary: noticeSummary.trim(),
        category: "proactive",
        hour_24: Number.isFinite(hourVal as number) ? hourVal : null,
      });
      toast.success(
        t("companion.notice.sent", {
          silent: String(res.notice.silent_only),
          wake: String(res.notice.wake_screen),
        }),
      );
      await loadOverview(true);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    } finally {
      setSendingNotice(false);
    }
  };

  // 专注计时
  const handleStartFocus = async () => {
    try {
      const minutes = Math.max(1, Math.min(240, Number(focusMinutes) || 25));
      await api.startFocusSession({
        node_id: defaultNodeId,
        duration_sec: minutes * 60,
        purpose: focusPurpose.trim() || "focus",
      });
      toast.success(t("companion.jobs.focusStarted"));
      await loadOverview(true);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    }
  };

  const handleCompleteFocus = async (sessionId: string) => {
    try {
      const res = await api.completeFocusSession(sessionId);
      toast.success(t("companion.jobs.focusCompleted", { summary: res.result.summary_text || "" }));
      await loadOverview(true);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    }
  };

  // 构建观察与结果回执
  const handleCreateWatch = async () => {
    try {
      const botIds = (botsData?.bots || []).map((b) => b.bot_id);
      const res = await api.createBuildWatch({
        project: buildProject.trim() || "botbod",
        build_number: buildNumber.trim() || "1",
        target_node_id: defaultNodeId,
        require_confirm: false,
        allowed_followup_bots: botIds.length > 0 ? botIds : [defaultBotId],
      });
      toast.success(t("companion.jobs.watchCreated", { id: res.result.job?.job_id || "" }));
      await loadOverview(true);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    }
  };

  const handleIngestBuild = async () => {
    try {
      const res = await api.ingestBuildEvent({
        source: "console",
        source_event_id: `console-${Date.now()}`,
        project: buildProject.trim() || "botbod",
        build_number: buildNumber.trim() || "1",
        outcome: buildOutcome,
        error_reason: buildOutcome === "failed" ? buildErrorReason.trim() : "",
        target_node_id: defaultNodeId,
      });
      toast.success(t("companion.jobs.eventIngested", { count: res.rule_matches.length }));
      await loadOverview(true);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    }
  };

  const handleAckJob = async (jobId: string) => {
    try {
      await api.ackJob(jobId, { ack_text: "ok", ack_node_id: defaultNodeId });
      await loadOverview(true);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    }
  };

  const handleCancelJob = async (jobId: string) => {
    try {
      await api.cancelJob(jobId);
      await loadOverview(true);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    }
  };

  const handleHandoffJob = async (jobId: string) => {
    const target = handoffTarget.trim() || defaultNodeId;
    try {
      await api.handoffJob(jobId, { new_node_id: target });
      await loadOverview(true);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    }
  };

  const handleQueryFollowup = async () => {
    if (!followupQuery.trim()) return;
    try {
      const res = await api.queryJobFollowup({
        query: followupQuery.trim(),
        bot_id: defaultBotId,
        node_id: defaultNodeId,
      });
      setFollowupResult(res.followup);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    }
  };

  // 规则预演、保存与四句指令边界
  const handleCompileRule = async () => {
    if (!ruleText.trim()) return;
    try {
      const res = await api.compileRule({ natural_text: ruleText.trim() });
      setRulePreview(res.preview);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    }
  };

  const handleSaveRule = async () => {
    if (!ruleText.trim()) return;
    try {
      await api.saveRule({ natural_text: ruleText.trim(), activate: true });
      toast.success(t("companion.rules.saved"));
      setRulePreview(null);
      setRuleText("");
      await loadOverview(true);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    }
  };

  const handleToggleRule = async (rule: AutomationRuleItem) => {
    try {
      const action = rule.status === "active" ? "pause" : "resume";
      await api.toggleRule(rule.rule_id, action);
      await loadOverview(true);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    }
  };

  const handleDeleteRule = async (ruleId: string) => {
    try {
      await api.deleteRule(ruleId);
      await loadOverview(true);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    }
  };

  const handleClassifyIntent = async () => {
    if (!intentInput.trim()) return;
    try {
      const res = await api.classifyControlIntent({ utterance: intentInput.trim() });
      setIntentResult(res.intent);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    }
  };

  // 长期记忆管理
  const handleAddMemory = async () => {
    if (!memContent.trim()) return;
    try {
      await api.proposeLongMemory({
        category: memCategory,
        key_name: memKey.trim(),
        content: memContent.trim(),
        confirm_immediately: memConfirmNow,
      });
      setMemKey("");
      setMemContent("");
      await loadOverview(true);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    }
  };

  const handleConfirmMemory = async (memoryId: string) => {
    try {
      await api.confirmLongMemory(memoryId);
      await loadOverview(true);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    }
  };

  const handleDeleteMemory = async (memoryId: string) => {
    try {
      const res = await api.deleteLongMemory(memoryId);
      toast.success(
        t("companion.memory.deletedPaused", { count: res.receipt.paused_rule_ids.length }),
      );
      await loadOverview(true);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    }
  };

  const handleExportMemories = async () => {
    try {
      const res = await api.exportLongMemories();
      const blob = new Blob([JSON.stringify(res.export, null, 2)], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = "botbod-long-memories.json";
      anchor.click();
      URL.revokeObjectURL(url);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    }
  };

  // 受控多方协作
  const handleProposeCollab = async () => {
    if (!collabGoal.trim()) return;
    const parsedRoles = collabRolesText
      .split("\n")
      .map((line) => line.trim())
      .filter(Boolean)
      .map((line) => {
        const [bot_id = "", role = "", ...rest] = line.split(",");
        return {
          bot_id: bot_id.trim(),
          role: role.trim() || "reviewer",
          instruction: rest.join(",").trim() || collabGoal.trim(),
        };
      })
      .filter((r) => r.bot_id);
    if (parsedRoles.length === 0) return;
    try {
      await api.proposeCollaboration({
        goal: collabGoal.trim(),
        shared_summary: collabSummary.trim() || collabGoal.trim(),
        roles: parsedRoles,
        node_id: defaultNodeId,
      });
      setCollabGoal("");
      setCollabSummary("");
      setCollabRolesText("");
      await loadOverview(true);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    }
  };

  const handleApproveCollab = async (sess: CollaborationSessionItem, approved: boolean) => {
    try {
      await api.approveCollaboration(sess.collab_id, {
        approval_id: sess.approval_id,
        approved,
      });
      await loadOverview(true);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    }
  };

  const handleFollowupCollab = async (sess: CollaborationSessionItem) => {
    const question = (collabFollowupMap[sess.collab_id] || "").trim();
    const targetBot = collabFollowupBotMap[sess.collab_id] || sess.roles[0]?.bot_id;
    if (!question || !targetBot) return;
    try {
      const res = await api.followupCollaboration(sess.collab_id, {
        target_bot_id: targetBot,
        question,
      });
      setCollabFollowupOut((prev) => ({
        ...prev,
        [sess.collab_id]: JSON.stringify(res.followup, null, 2),
      }));
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    }
  };

  const mergedDeviceGrants = useMemo(() => {
    const grantMap = new Map<string, DeviceGrantItem>();
    for (const g of data?.device_grants || []) {
      grantMap.set(g.node_id, g);
    }
    const items: Array<{
      node_id: string;
      display_name: string;
      online: boolean;
      can_speak: boolean;
      can_display: boolean;
      can_approve: boolean;
      can_handoff: boolean;
    }> = [];
    const seen = new Set<string>();
    for (const dev of devices) {
      seen.add(dev.node_id);
      const existing = grantMap.get(dev.node_id);
      items.push({
        node_id: dev.node_id,
        display_name: dev.display_name || dev.node_id,
        online: Boolean(dev.online),
        can_speak: existing ? existing.can_speak : true,
        can_display: existing ? existing.can_display : true,
        can_approve: existing ? existing.can_approve : true,
        can_handoff: existing ? existing.can_handoff : true,
      });
    }
    for (const [nodeId, existing] of grantMap.entries()) {
      if (seen.has(nodeId)) continue;
      items.push({
        node_id: nodeId,
        display_name: nodeId,
        online: false,
        can_speak: existing.can_speak,
        can_display: existing.can_display,
        can_approve: existing.can_approve,
        can_handoff: existing.can_handoff,
      });
    }
    return items;
  }, [data?.device_grants, devices]);

  const handleToggleDeviceGrant = async (
    nodeId: string,
    field: "can_speak" | "can_display" | "can_approve" | "can_handoff",
    nextVal: boolean,
  ) => {
    setSavingGrantNode(nodeId);
    try {
      await api.updateDeviceGrant(nodeId, { [field]: nextVal });
      toast.success(t("companion.grants.saved", { node: nodeId }));
      await loadOverview(true);
    } catch (err) {
      toast.error(errText(err, t("common.loadFailed")));
    } finally {
      setSavingGrantNode(null);
    }
  };

  return (
    <div className="space-y-6">
      <PageHeader
        title={t("companion.title")}
        description={t("companion.desc")}
        action={
          <GlassButton
            size="md"
            material="clear"
            disabled={loading}
            icon={
              <HugeiconsIcon icon={RefreshIcon} className={loading ? "animate-spin" : undefined} />
            }
            onClick={() => void loadOverview(false)}
          >
            {t("companion.refresh")}
          </GlassButton>
        }
      />

      <GlassTabs<CompanionTab>
        aria-label={t("companion.title")}
        size="md"
        options={tabOptions}
        value={tab}
        onValueChange={setTab}
      />

      {tab === "profile" ? (
        <div className="space-y-6">
          <SurfacePanel>
            <SectionHeading
              title={t("companion.profile.heading")}
              description={t("companion.profile.desc")}
              trailing={
                <GlassButton
                  size="sm"
                  material="tinted"
                  className="bg-slate-900 text-white dark:bg-sky-500 dark:text-white"
                  disabled={savingProfile}
                  onClick={() => void handleSaveProfile()}
                >
                  {t("companion.profile.save")}
                </GlassButton>
              }
            />
            <SettingRow label={t("companion.profile.name")}>
              <GlassInput
                size="sm"
                className="w-56"
                value={displayName}
                onValueChange={setDisplayName}
              />
            </SettingRow>
            <SettingRow label={t("companion.profile.style")}>
              <GlassInput
                size="sm"
                className="w-56"
                value={personaStyle}
                onValueChange={setPersonaStyle}
              />
            </SettingRow>
            <SettingRow label={t("companion.profile.voicePref")}>
              <GlassInput
                size="sm"
                className="w-56"
                value={voicePref}
                onValueChange={setVoicePref}
              />
            </SettingRow>
            <SettingRow label={t("companion.profile.quietStart")}>
              <GlassInput
                size="sm"
                className="w-28"
                value={quietStart}
                onValueChange={setQuietStart}
              />
            </SettingRow>
            <SettingRow label={t("companion.profile.quietEnd")}>
              <GlassInput
                size="sm"
                className="w-28"
                value={quietEnd}
                onValueChange={setQuietEnd}
              />
            </SettingRow>
            <SettingRow label={t("companion.profile.proactive")}>
              <Switch
                checked={proactiveEnabled}
                onChange={setProactiveEnabled}
                label={t("companion.profile.proactive")}
                theme={theme}
                size="sm"
              />
            </SettingRow>
          </SurfacePanel>

          <SurfacePanel>
            <SectionHeading
              title={t("companion.playout.heading")}
              description={t("companion.playout.desc")}
            />
            {!data || data.playout_nodes.length === 0 ? (
              <p className="text-sm text-slate-500 dark:text-slate-400">
                {t("companion.playout.empty")}
              </p>
            ) : (
              <div className="divide-y divide-slate-900/[0.06] dark:divide-white/[0.08]">
                {data.playout_nodes.map((node) => (
                  <div
                    key={node.node_id}
                    className="flex flex-wrap items-center justify-between gap-4 py-3.5"
                  >
                    <div className="min-w-0 space-y-1">
                      <div className="flex items-center gap-2.5">
                        <span className="font-medium text-slate-900 dark:text-slate-100">
                          {node.display_name || node.node_id}
                        </span>
                        <StatusDotLabel
                          tone={node.online ? "ok" : "neutral"}
                          label={node.node_id}
                        />
                      </div>
                      <p className="font-mono text-xs text-slate-500 dark:text-slate-400">
                        {t("companion.playout.meta", {
                          prebuf: node.prebuf_ms,
                          gen: node.playout?.generation ?? 0,
                          samples: node.playout?.played_samples ?? 0,
                          underruns: node.playout?.underruns ?? 0,
                        })}
                      </p>
                    </div>
                    <div className="flex flex-wrap items-center gap-2">
                      <GlassButton
                        size="sm"
                        material="clear"
                        onClick={() => void handlePushBuffer(node.node_id, 120)}
                      >
                        {t("companion.playout.tierFast")}
                      </GlassButton>
                      <GlassButton
                        size="sm"
                        material="clear"
                        onClick={() => void handlePushBuffer(node.node_id, 240)}
                      >
                        {t("companion.playout.tierBalanced")}
                      </GlassButton>
                      <GlassButton
                        size="sm"
                        material="clear"
                        onClick={() => void handlePushBuffer(node.node_id, 560)}
                      >
                        {t("companion.playout.tierWeak")}
                      </GlassButton>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </SurfacePanel>

          <SurfacePanel>
            <SectionHeading
              title={t("companion.grants.heading")}
              description={t("companion.grants.desc")}
            />
            {mergedDeviceGrants.length === 0 ? (
              <p className="text-sm text-slate-500 dark:text-slate-400">
                {t("companion.grants.empty")}
              </p>
            ) : (
              <div className="divide-y divide-slate-900/[0.06] dark:divide-white/[0.08]">
                {mergedDeviceGrants.map((item) => (
                  <div key={item.node_id} className="space-y-3 py-3.5">
                    <div className="flex items-center gap-2.5">
                      <span className="font-medium text-slate-900 dark:text-slate-100">
                        {item.display_name}
                      </span>
                      <StatusDotLabel
                        tone={item.online ? "ok" : "neutral"}
                        label={item.node_id}
                      />
                    </div>
                    <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
                      <div className="flex items-center justify-between gap-2 rounded-xl bg-slate-900/[0.03] px-3 py-2 text-xs dark:bg-white/[0.04]">
                        <span>{t("companion.grants.canSpeak")}</span>
                        <Switch
                          checked={item.can_speak}
                          disabled={savingGrantNode === item.node_id}
                          onChange={(val) =>
                            void handleToggleDeviceGrant(item.node_id, "can_speak", val)
                          }
                          label={`${item.node_id} ${t("companion.grants.canSpeak")}`}
                          theme={theme}
                          size="sm"
                        />
                      </div>
                      <div className="flex items-center justify-between gap-2 rounded-xl bg-slate-900/[0.03] px-3 py-2 text-xs dark:bg-white/[0.04]">
                        <span>{t("companion.grants.canDisplay")}</span>
                        <Switch
                          checked={item.can_display}
                          disabled={savingGrantNode === item.node_id}
                          onChange={(val) =>
                            void handleToggleDeviceGrant(item.node_id, "can_display", val)
                          }
                          label={`${item.node_id} ${t("companion.grants.canDisplay")}`}
                          theme={theme}
                          size="sm"
                        />
                      </div>
                      <div className="flex items-center justify-between gap-2 rounded-xl bg-slate-900/[0.03] px-3 py-2 text-xs dark:bg-white/[0.04]">
                        <span>{t("companion.grants.canApprove")}</span>
                        <Switch
                          checked={item.can_approve}
                          disabled={savingGrantNode === item.node_id}
                          onChange={(val) =>
                            void handleToggleDeviceGrant(item.node_id, "can_approve", val)
                          }
                          label={`${item.node_id} ${t("companion.grants.canApprove")}`}
                          theme={theme}
                          size="sm"
                        />
                      </div>
                      <div className="flex items-center justify-between gap-2 rounded-xl bg-slate-900/[0.03] px-3 py-2 text-xs dark:bg-white/[0.04]">
                        <span>{t("companion.grants.canHandoff")}</span>
                        <Switch
                          checked={item.can_handoff}
                          disabled={savingGrantNode === item.node_id}
                          onChange={(val) =>
                            void handleToggleDeviceGrant(item.node_id, "can_handoff", val)
                          }
                          label={`${item.node_id} ${t("companion.grants.canHandoff")}`}
                          theme={theme}
                          size="sm"
                        />
                      </div>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </SurfacePanel>

          <SurfacePanel>
            <SectionHeading
              title={t("companion.notice.heading")}
              description={t("companion.notice.desc")}
            />
            <div className="grid gap-3 sm:grid-cols-2">
              <GlassInput
                size="sm"
                placeholder={t("companion.notice.node")}
                value={noticeNode}
                onValueChange={setNoticeNode}
              />
              <GlassInput
                size="sm"
                placeholder={t("companion.notice.hour")}
                value={noticeHour}
                onValueChange={setNoticeHour}
              />
              <GlassInput
                size="sm"
                placeholder={t("companion.notice.title")}
                value={noticeTitle}
                onValueChange={setNoticeTitle}
              />
              <GlassInput
                size="sm"
                placeholder={t("companion.notice.summary")}
                value={noticeSummary}
                onValueChange={setNoticeSummary}
              />
            </div>
            <div className="mt-4">
              <GlassButton
                size="sm"
                material="tinted"
                className="bg-slate-900 text-white dark:bg-sky-500 dark:text-white"
                disabled={sendingNotice}
                onClick={() => void handleSendNotice()}
              >
                {t("companion.notice.send")}
              </GlassButton>
            </div>
          </SurfacePanel>
        </div>
      ) : null}

      {tab === "jobs" ? (
        <div className="space-y-6">
          <SurfacePanel>
            <SectionHeading
              title={t("companion.jobs.focusHeading")}
              description={t("companion.jobs.focusDesc")}
            />
            <div className="flex flex-wrap items-center gap-3">
              <GlassInput
                size="sm"
                className="min-w-48 flex-1"
                placeholder={t("companion.jobs.focusPurpose")}
                value={focusPurpose}
                onValueChange={setFocusPurpose}
              />
              <GlassInput
                size="sm"
                className="w-28"
                placeholder={t("companion.jobs.focusMinutes")}
                value={focusMinutes}
                onValueChange={setFocusMinutes}
              />
              <GlassButton
                size="sm"
                material="tinted"
                className="bg-slate-900 text-white dark:bg-sky-500 dark:text-white"
                icon={<HugeiconsIcon icon={PlayIcon} />}
                onClick={() => void handleStartFocus()}
              >
                {t("companion.jobs.focusStart")}
              </GlassButton>
            </div>
            {data && data.focus_sessions.length > 0 ? (
              <div className="mt-4 space-y-2">
                {data.focus_sessions.map((fs) => (
                  <div
                    key={fs.session_id}
                    className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-slate-900/[0.07] bg-white/50 px-4 py-2.5 text-sm dark:border-white/[0.08] dark:bg-white/[0.03]"
                  >
                    <div className="min-w-0">
                      <span className="font-medium text-slate-900 dark:text-slate-100">
                        {fs.purpose}
                      </span>
                      <span className="ml-2 font-mono text-xs text-slate-500">
                        {fs.node_id} · {fs.status}
                      </span>
                    </div>
                    {fs.status === "active" ? (
                      <GlassButton
                        size="sm"
                        material="clear"
                        onClick={() => void handleCompleteFocus(fs.session_id)}
                      >
                        {t("companion.jobs.focusComplete")}
                      </GlassButton>
                    ) : null}
                  </div>
                ))}
              </div>
            ) : null}
          </SurfacePanel>

          <SurfacePanel>
            <SectionHeading
              title={t("companion.jobs.buildHeading")}
              description={t("companion.jobs.buildDesc")}
            />
            <div className="grid gap-3 sm:grid-cols-3">
              <GlassInput
                size="sm"
                placeholder={t("companion.jobs.project")}
                value={buildProject}
                onValueChange={setBuildProject}
              />
              <GlassInput
                size="sm"
                placeholder={t("companion.jobs.buildNumber")}
                value={buildNumber}
                onValueChange={setBuildNumber}
              />
              <GlassInput
                size="sm"
                placeholder={t("companion.jobs.errorReason")}
                value={buildErrorReason}
                onValueChange={setBuildErrorReason}
              />
            </div>
            <div className="mt-4 flex flex-wrap items-center gap-2.5">
              <GlassTabs<"succeeded" | "failed">
                aria-label={t("companion.jobs.outcome")}
                size="sm"
                options={[
                  { value: "succeeded", label: t("companion.jobs.outcomeSuccess") },
                  { value: "failed", label: t("companion.jobs.outcomeFailed") },
                ]}
                value={buildOutcome}
                onValueChange={setBuildOutcome}
              />
              <GlassButton size="sm" material="clear" onClick={() => void handleCreateWatch()}>
                {t("companion.jobs.createWatch")}
              </GlassButton>
              <GlassButton
                size="sm"
                material="tinted"
                className="bg-slate-900 text-white dark:bg-sky-500 dark:text-white"
                onClick={() => void handleIngestBuild()}
              >
                {t("companion.jobs.ingestEvent")}
              </GlassButton>
            </div>
          </SurfacePanel>

          <SurfacePanel>
            <SectionHeading
              title={t("companion.jobs.listHeading")}
              trailing={
                <GlassInput
                  size="sm"
                  className="w-40"
                  placeholder={t("companion.jobs.handoffTarget")}
                  value={handoffTarget}
                  onValueChange={setHandoffTarget}
                />
              }
            />
            {!data || data.jobs.length === 0 ? (
              <p className="text-sm text-slate-500 dark:text-slate-400">
                {t("companion.jobs.empty")}
              </p>
            ) : (
              <div className="space-y-3">
                {data.jobs.map((job) => (
                  <div
                    key={job.job_id}
                    className="rounded-2xl border border-slate-900/[0.07] bg-white/50 p-4 dark:border-white/[0.08] dark:bg-white/[0.03]"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2.5">
                        <span className="font-medium text-slate-900 dark:text-slate-100">
                          {job.purpose || job.job_id}
                        </span>
                        <span className="font-mono text-xs text-slate-500">
                          {job.status} · v{job.version} · {job.target_node_id}
                        </span>
                      </div>
                      <div className="flex flex-wrap items-center gap-2">
                        {!job.user_ack?.acknowledged ? (
                          <GlassButton
                            size="sm"
                            material="clear"
                            onClick={() => void handleAckJob(job.job_id)}
                          >
                            {t("companion.jobs.btnAck")}
                          </GlassButton>
                        ) : null}
                        <GlassButton
                          size="sm"
                          material="clear"
                          onClick={() => void handleHandoffJob(job.job_id)}
                        >
                          {t("companion.jobs.btnHandoff")}
                        </GlassButton>
                        <GlassButton
                          size="sm"
                          material="clear"
                          onClick={() => void handleCancelJob(job.job_id)}
                        >
                          {t("companion.jobs.btnCancel")}
                        </GlassButton>
                      </div>
                    </div>
                    <div className="mt-3 grid gap-2 text-xs sm:grid-cols-3">
                      <div className="rounded-xl bg-slate-900/[0.03] p-2.5 dark:bg-white/[0.04]">
                        <div className="font-medium text-slate-500">
                          {t("companion.jobs.factSource")}
                        </div>
                        <div className="mt-1 text-slate-800 dark:text-slate-200">
                          {job.task_fact?.status} · {job.task_fact?.summary}
                        </div>
                      </div>
                      <div className="rounded-xl bg-slate-900/[0.03] p-2.5 dark:bg-white/[0.04]">
                        <div className="font-medium text-slate-500">
                          {t("companion.jobs.factNotify")}
                        </div>
                        <div className="mt-1 text-slate-800 dark:text-slate-200">
                          {job.notify_fact?.delivery_state} · {job.notify_fact?.summary}
                        </div>
                      </div>
                      <div className="rounded-xl bg-slate-900/[0.03] p-2.5 dark:bg-white/[0.04]">
                        <div className="font-medium text-slate-500">
                          {t("companion.jobs.factAck")}
                        </div>
                        <div className="mt-1 text-slate-800 dark:text-slate-200">
                          {job.user_ack?.acknowledged
                            ? t("companion.jobs.acked")
                            : t("companion.jobs.unacked")}
                        </div>
                      </div>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </SurfacePanel>

          <SurfacePanel>
            <SectionHeading title={t("companion.jobs.followupHeading")} />
            <div className="flex flex-wrap items-center gap-3">
              <GlassInput
                size="sm"
                className="min-w-48 flex-1"
                placeholder={t("companion.jobs.followupQuery")}
                value={followupQuery}
                onValueChange={setFollowupQuery}
              />
              <GlassInput
                size="sm"
                className="w-40"
                placeholder={t("companion.jobs.followupBot")}
                value={followupBot}
                onValueChange={setFollowupBot}
              />
              <GlassButton size="sm" material="clear" onClick={() => void handleQueryFollowup()}>
                {t("companion.jobs.followupBtn")}
              </GlassButton>
            </div>
            {followupResult ? (
              <pre className="mt-3 overflow-x-auto rounded-2xl bg-slate-900/[0.04] p-3 font-mono text-xs text-slate-700 dark:bg-white/[0.05] dark:text-slate-200">
                {JSON.stringify(followupResult, null, 2)}
              </pre>
            ) : null}
          </SurfacePanel>
        </div>
      ) : null}

      {tab === "rules" ? (
        <div className="space-y-6">
          <SurfacePanel>
            <SectionHeading
              title={t("companion.rules.heading")}
              description={t("companion.rules.desc")}
            />
            <div className="space-y-3">
              <GlassInput
                size="md"
                placeholder={t("companion.rules.inputPlaceholder")}
                value={ruleText}
                onValueChange={setRuleText}
              />
              <div className="flex flex-wrap items-center gap-2.5">
                <GlassButton
                  size="sm"
                  material="clear"
                  icon={<HugeiconsIcon icon={SparklesIcon} />}
                  onClick={() => void handleCompileRule()}
                >
                  {t("companion.rules.previewBtn")}
                </GlassButton>
                <GlassButton
                  size="sm"
                  material="tinted"
                  className="bg-slate-900 text-white dark:bg-sky-500 dark:text-white"
                  icon={<HugeiconsIcon icon={CheckmarkCircle02Icon} />}
                  onClick={() => void handleSaveRule()}
                >
                  {t("companion.rules.saveBtn")}
                </GlassButton>
              </div>
            </div>
            {rulePreview ? (
              <div className="mt-4 space-y-2">
                <div className="text-xs font-semibold text-slate-600 dark:text-slate-300">
                  {t("companion.rules.previewHeading")} · {rulePreview.trigger_type}
                </div>
                <div className="grid gap-2.5 sm:grid-cols-3">
                  {Object.entries(rulePreview.branches || {}).map(([branchKey, br]) => (
                    <div
                      key={branchKey}
                      className="rounded-2xl border border-slate-900/[0.07] bg-white/60 p-3 text-xs dark:border-white/[0.08] dark:bg-white/[0.04]"
                    >
                      <div className="font-semibold text-slate-900 dark:text-slate-100">
                        {getRuleBranchLabel(branchKey, br, t)}
                      </div>
                      <div className="mt-1 font-mono text-slate-600 dark:text-slate-300">
                        {formatRuleBranchAction(br, t)}
                      </div>
                      {br.display_text ? (
                        <div className="mt-1 text-slate-700 dark:text-slate-200">
                          {br.display_text}
                        </div>
                      ) : null}
                      {br.explanation ? (
                        <div className="mt-1 text-slate-500">{br.explanation}</div>
                      ) : null}
                    </div>
                  ))}
                </div>
              </div>
            ) : null}
          </SurfacePanel>

          <SurfacePanel>
            <SectionHeading title={t("companion.rules.listHeading")} />
            {!data || data.rules.length === 0 ? (
              <p className="text-sm text-slate-500 dark:text-slate-400">
                {t("companion.rules.empty")}
              </p>
            ) : (
              <div className="space-y-2.5">
                {data.rules.map((rule) => (
                  <div
                    key={rule.rule_id}
                    className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-slate-900/[0.07] bg-white/50 p-3.5 dark:border-white/[0.08] dark:bg-white/[0.03]"
                  >
                    <div className="min-w-0 space-y-0.5">
                      <div className="flex items-center gap-2">
                        <span className="font-medium text-slate-900 dark:text-slate-100">
                          {rule.name || rule.rule_id}
                        </span>
                        <StatusDotLabel
                          tone={rule.status === "active" ? "ok" : "warn"}
                          label={`${rule.trigger_type} · ${rule.status} · v${rule.version}`}
                        />
                      </div>
                      <p className="text-xs text-slate-600 dark:text-slate-400">
                        {rule.natural_text}
                      </p>
                    </div>
                    <div className="flex items-center gap-2">
                      <GlassButton
                        size="sm"
                        material="clear"
                        icon={<HugeiconsIcon icon={rule.status === "active" ? PauseIcon : PlayIcon} />}
                        onClick={() => void handleToggleRule(rule)}
                      >
                        {rule.status === "active"
                          ? t("companion.rules.pause")
                          : t("companion.rules.resume")}
                      </GlassButton>
                      <GlassButton
                        size="sm"
                        material="clear"
                        icon={<HugeiconsIcon icon={Delete02Icon} />}
                        onClick={() => void handleDeleteRule(rule.rule_id)}
                      >
                        {t("companion.rules.delete")}
                      </GlassButton>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </SurfacePanel>

          <SurfacePanel>
            <SectionHeading title={t("companion.rules.intentHeading")} />
            <div className="flex flex-wrap items-center gap-3">
              <GlassInput
                size="sm"
                className="min-w-60 flex-1"
                placeholder={t("companion.rules.intentPlaceholder")}
                value={intentInput}
                onValueChange={setIntentInput}
              />
              <GlassButton size="sm" material="clear" onClick={() => void handleClassifyIntent()}>
                {t("companion.rules.intentBtn")}
              </GlassButton>
            </div>
            {intentResult ? (
              <pre className="mt-3 overflow-x-auto rounded-2xl bg-slate-900/[0.04] p-3 font-mono text-xs text-slate-700 dark:bg-white/[0.05] dark:text-slate-200">
                {JSON.stringify(intentResult, null, 2)}
              </pre>
            ) : null}
          </SurfacePanel>
        </div>
      ) : null}

      {tab === "memory" ? (
        <div className="space-y-6">
          <SurfacePanel>
            <SectionHeading
              title={t("companion.memory.heading")}
              description={t("companion.memory.desc")}
              trailing={
                <GlassButton
                  size="sm"
                  material="clear"
                  icon={<HugeiconsIcon icon={Download01Icon} />}
                  onClick={() => void handleExportMemories()}
                >
                  {t("companion.memory.exportBtn")}
                </GlassButton>
              }
            />
            <div className="space-y-3">
              <GlassTabs<"preference" | "fact" | "relationship">
                aria-label={t("companion.memory.category")}
                size="sm"
                options={[
                  { value: "preference", label: t("companion.memory.catPreference") },
                  { value: "fact", label: t("companion.memory.catFact") },
                  { value: "relationship", label: t("companion.memory.catRelationship") },
                ]}
                value={memCategory}
                onValueChange={setMemCategory}
              />
              <div className="grid gap-3 sm:grid-cols-3">
                <GlassInput
                  size="sm"
                  placeholder={t("companion.memory.keyName")}
                  value={memKey}
                  onValueChange={setMemKey}
                />
                <GlassInput
                  size="sm"
                  className="sm:col-span-2"
                  placeholder={t("companion.memory.content")}
                  value={memContent}
                  onValueChange={setMemContent}
                />
              </div>
              <div className="flex flex-wrap items-center justify-between gap-3">
                <Switch
                  checked={memConfirmNow}
                  onChange={setMemConfirmNow}
                  label={t("companion.memory.confirmNow")}
                  theme={theme}
                  size="sm"
                />
                <GlassButton
                  size="sm"
                  material="tinted"
                  className="bg-slate-900 text-white dark:bg-sky-500 dark:text-white"
                  icon={<HugeiconsIcon icon={Add01Icon} />}
                  onClick={() => void handleAddMemory()}
                >
                  {t("companion.memory.addBtn")}
                </GlassButton>
              </div>
            </div>
            <div className="mt-5 space-y-2.5">
              {!data || data.memories.length === 0 ? (
                <p className="text-sm text-slate-500 dark:text-slate-400">
                  {t("companion.memory.empty")}
                </p>
              ) : (
                data.memories.map((mem) => (
                  <div
                    key={mem.memory_id}
                    className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-slate-900/[0.07] bg-white/50 p-3.5 dark:border-white/[0.08] dark:bg-white/[0.03]"
                  >
                    <div className="min-w-0 space-y-0.5">
                      <div className="flex items-center gap-2">
                        <span className="font-mono text-xs text-slate-500">
                          {mem.category} · {mem.key_name || mem.memory_id}
                        </span>
                        <StatusDotLabel
                          tone={mem.confirmed_by_user ? "ok" : "warn"}
                          label={
                            mem.confirmed_by_user
                              ? t("companion.memory.confirmed")
                              : t("companion.memory.pending")
                          }
                        />
                      </div>
                      <p className="text-sm text-slate-800 dark:text-slate-200">{mem.content}</p>
                    </div>
                    <div className="flex items-center gap-2">
                      {!mem.confirmed_by_user ? (
                        <GlassButton
                          size="sm"
                          material="clear"
                          onClick={() => void handleConfirmMemory(mem.memory_id)}
                        >
                          {t("companion.memory.btnConfirm")}
                        </GlassButton>
                      ) : null}
                      <GlassButton
                        size="sm"
                        material="clear"
                        icon={<HugeiconsIcon icon={Delete02Icon} />}
                        onClick={() => void handleDeleteMemory(mem.memory_id)}
                      >
                        {t("companion.memory.btnDelete")}
                      </GlassButton>
                    </div>
                  </div>
                ))
              )}
            </div>
          </SurfacePanel>
        </div>
      ) : null}

      {tab === "collab" ? (
        <div className="space-y-6">
          <SurfacePanel>
            <SectionHeading
              title={t("companion.collab.heading")}
              description={t("companion.collab.desc")}
            />
            <div className="space-y-3">
              <GlassInput
                size="sm"
                placeholder={t("companion.collab.goal")}
                value={collabGoal}
                onValueChange={setCollabGoal}
              />
              <GlassInput
                size="sm"
                placeholder={t("companion.collab.summary")}
                value={collabSummary}
                onValueChange={setCollabSummary}
              />
              <textarea
                rows={3}
                className="w-full rounded-2xl border border-slate-900/10 bg-white/70 p-3 font-mono text-xs text-slate-800 outline-none focus:ring-2 focus:ring-sky-500 dark:border-white/10 dark:bg-white/[0.04] dark:text-slate-100"
                placeholder={t("companion.collab.roles")}
                value={collabRolesText}
                onChange={(e) => setCollabRolesText(e.target.value)}
              />
              <GlassButton
                size="sm"
                material="tinted"
                className="bg-slate-900 text-white dark:bg-sky-500 dark:text-white"
                onClick={() => void handleProposeCollab()}
              >
                {t("companion.collab.proposeBtn")}
              </GlassButton>
            </div>
            <div className="mt-5 space-y-3">
              {!data || data.collaborations.length === 0 ? (
                <p className="text-sm text-slate-500 dark:text-slate-400">
                  {t("companion.collab.empty")}
                </p>
              ) : (
                data.collaborations.map((sess) => (
                  <div
                    key={sess.collab_id}
                    className="rounded-2xl border border-slate-900/[0.07] bg-white/50 p-4 dark:border-white/[0.08] dark:bg-white/[0.03]"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div>
                        <div className="font-medium text-slate-900 dark:text-slate-100">
                          {sess.goal}
                        </div>
                        <div className="font-mono text-xs text-slate-500">
                          {sess.collab_id} · {sess.status}
                        </div>
                      </div>
                      {sess.status === "pending_approval" ? (
                        <div className="flex items-center gap-2">
                          <GlassButton
                            size="sm"
                            material="tinted"
                            className="bg-slate-900 text-white dark:bg-sky-500 dark:text-white"
                            onClick={() => void handleApproveCollab(sess, true)}
                          >
                            {t("companion.collab.approveBtn")}
                          </GlassButton>
                          <GlassButton
                            size="sm"
                            material="clear"
                            onClick={() => void handleApproveCollab(sess, false)}
                          >
                            {t("companion.collab.rejectBtn")}
                          </GlassButton>
                        </div>
                      ) : null}
                    </div>
                    {sess.status !== "pending_approval" &&
                    sess.synthesis &&
                    Object.keys(sess.synthesis).length > 0 ? (
                      <div className="mt-3 grid gap-2 text-xs sm:grid-cols-3">
                        <div className="rounded-xl bg-emerald-500/[0.07] p-2.5">
                          <div className="font-semibold">{t("companion.collab.consensus")}</div>
                          <div className="mt-1">
                            {(sess.synthesis.consensus || []).join(" / ") || "—"}
                          </div>
                        </div>
                        <div className="rounded-xl bg-amber-500/[0.07] p-2.5">
                          <div className="font-semibold">{t("companion.collab.divergences")}</div>
                          <div className="mt-1 space-y-1">
                            {(sess.synthesis.divergences || []).length > 0
                              ? (sess.synthesis.divergences || []).map((divItem, idx) => (
                                  <div key={idx}>{formatDivergenceItem(divItem, t)}</div>
                                ))
                              : "—"}
                          </div>
                        </div>
                        <div className="rounded-xl bg-rose-500/[0.07] p-2.5">
                          <div className="font-semibold">{t("companion.collab.missing")}</div>
                          <div className="mt-1 space-y-1">
                            {(sess.synthesis.missing_roles || []).length > 0
                              ? (sess.synthesis.missing_roles || []).map((missItem, idx) => (
                                  <div key={idx}>{formatMissingRoleItem(missItem, t)}</div>
                                ))
                              : "—"}
                          </div>
                        </div>
                      </div>
                    ) : null}
                    {sess.status === "completed" || sess.status === "partial" ? (
                      <div className="mt-3 space-y-2">
                        <div className="flex flex-wrap items-center gap-2">
                          {sess.roles.length > 0 ? (
                            <select
                              aria-label={t("companion.collab.followupTargetAria")}
                              className="h-8 rounded-xl border border-slate-900/10 bg-white/80 px-2.5 text-xs text-slate-800 outline-none focus:ring-2 focus:ring-sky-500 dark:border-white/10 dark:bg-slate-900/60 dark:text-slate-100"
                              value={collabFollowupBotMap[sess.collab_id] || sess.roles[0]?.bot_id || ""}
                              onChange={(e) =>
                                setCollabFollowupBotMap((prev) => ({
                                  ...prev,
                                  [sess.collab_id]: e.target.value,
                                }))
                              }
                            >
                              {sess.roles.map((r) => (
                                <option key={r.bot_id} value={r.bot_id}>
                                  {r.bot_id} ({r.role})
                                </option>
                              ))}
                            </select>
                          ) : null}
                          <GlassInput
                            size="sm"
                            className="min-w-48 flex-1"
                            placeholder={t("companion.collab.followupQuestion")}
                            value={collabFollowupMap[sess.collab_id] || ""}
                            onValueChange={(val) =>
                              setCollabFollowupMap((prev) => ({ ...prev, [sess.collab_id]: val }))
                            }
                          />
                          <GlassButton
                            size="sm"
                            material="clear"
                            onClick={() => void handleFollowupCollab(sess)}
                          >
                            {t("companion.collab.followupBtn")}
                          </GlassButton>
                        </div>
                        {collabFollowupOut[sess.collab_id] ? (
                          <pre className="overflow-x-auto rounded-xl bg-slate-900/[0.04] p-2.5 font-mono text-xs dark:bg-white/[0.05]">
                            {collabFollowupOut[sess.collab_id]}
                          </pre>
                        ) : null}
                      </div>
                    ) : null}
                  </div>
                ))
              )}
            </div>
          </SurfacePanel>
        </div>
      ) : null}
    </div>
  );
}
