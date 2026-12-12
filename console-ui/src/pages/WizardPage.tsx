import { useEffect, useRef, useState } from "react";
import { HugeiconsIcon } from "@hugeicons/react";
import {
  ArrowRight01Icon,
  BotIcon,
  CloudIcon,
  CpuIcon,
  Key01Icon,
  Link01Icon,
  RefreshIcon,
  Shield01Icon,
  SparklesIcon,
  Wifi01Icon,
} from "@hugeicons/core-free-icons";
import {
  GlassActionButton,
  GlassButton,
  GlassCard,
  GlassTabs,
} from "@/components/liquid-glass";
import { GlassInput } from "@/components/liquid-glass/glass-input";
import { GlassSelect } from "@/components/liquid-glass/glass-select";
import { Switch } from "@/components/liquid-glass/controls/Switch";
import { toast } from "@/components/liquid-glass/glass-toast";
import {
  CopyableBlock,
  PageHeader,
  SectionHeading,
  SettingRow,
  StatusDotLabel,
  SurfacePanel,
} from "@/components/PanelPrimitives";
import { useConsoleStore } from "@/lib/useConsoleStore";
import type { McpOnboardingBundle } from "@/lib/consoleBridge";

type NetMode = "lan" | "quick_tunnel" | "named_tunnel";
type OnboardTarget =
  | "grok"
  | "openclaw"
  | "claude"
  | "claude_channel"
  | "chatgpt"
  | "openai_dots"
  | "generic_mcp";
type TokenMode = "static" | "jwt";

export function WizardPage() {
  const { api, overview, tunnel, botsData, refreshAll, setPage, t } = useConsoleStore();

  // 网络与公网隧道配置态
  const [netMode, setNetMode] = useState<NetMode>(
    tunnel?.mode || overview?.network?.mode || "lan",
  );
  const [publicUrl, setPublicUrl] = useState(
    tunnel?.public_base_url || overview?.network?.public_base_url || "",
  );
  const [tunnelToken, setTunnelToken] = useState("");
  const [remoteConsole, setRemoteConsole] = useState(
    Boolean(tunnel?.remote_console_enabled ?? overview?.network?.remote_console_enabled),
  );
  const [tunnelBusy, setTunnelBusy] = useState(false);

  // 一键复制 Bot 接入话术态
  const [target, setTarget] = useState<OnboardTarget>("grok");
  const [tokenMode, setTokenMode] = useState<TokenMode>("static");
  const [selectedBotId, setSelectedBotId] = useState("");
  const [bundle, setBundle] = useState<McpOnboardingBundle | null>(null);
  const [bundleLoading, setBundleLoading] = useState(false);
  const didInitDefaultBotRef = useRef(false);

  useEffect(() => {
    if (tunnel) {
      setNetMode(tunnel.mode);
      if (tunnel.public_base_url) setPublicUrl(tunnel.public_base_url);
      if (typeof tunnel.remote_console_enabled === "boolean") {
        setRemoteConsole(tunnel.remote_console_enabled);
      }
    }
  }, [tunnel]);

  useEffect(() => {
    // 仅在首次拿到 Bot 列表时设置初始默认项，避免切换至尚未建卡的目标平台时被回写覆盖
    if (!didInitDefaultBotRef.current && botsData?.bots?.length) {
      didInitDefaultBotRef.current = true;
      setSelectedBotId((prev) => prev || botsData.default_bot_id || botsData.bots[0].bot_id);
    }
  }, [botsData]);

  const effectivePublicUrl =
    tunnel?.public_base_url ||
    overview?.network?.public_base_url ||
    tunnel?.endpoints?.base_url ||
    overview?.network?.local_base_url ||
    window.location.origin;

  const mdnsUrl =
    tunnel?.mdns?.mdns_url ||
    overview?.network?.mdns_url ||
    tunnel?.endpoints?.mdns_url ||
    "";

  const mcpUrl =
    tunnel?.endpoints?.mcp_url ||
    overview?.mcp_url ||
    `${effectivePublicUrl.replace(/\/+$/, "")}/mcp`;

  const isTunnelRunning = Boolean(tunnel?.running || overview?.network?.tunnel_running);
  const cloudflaredReady = Boolean(
    tunnel?.cloudflared_available ?? overview?.network?.cloudflared_available ?? true,
  );

  const resolveBotForTarget = (nextTarget: OnboardTarget): string => {
    const botsList = botsData?.bots || [];
    if (nextTarget === "claude_channel") {
      const hit = botsList.find(
        (b) => b.recipe_id === "claude-channel" || b.bot_id === "claude-channel",
      );
      return hit ? hit.bot_id : "";
    }
    if (nextTarget === "chatgpt") {
      const hit = botsList.find(
        (b) => b.recipe_id === "chatgpt-mcp" || b.bot_id === "chatgpt-mcp",
      );
      return hit ? hit.bot_id : "";
    }
    if (nextTarget === "openai_dots") {
      const hit = botsList.find(
        (b) => b.recipe_id === "openai-dots-mcp" || b.bot_id === "openai-dots-mcp",
      );
      return hit ? hit.bot_id : "";
    }
    if (nextTarget === "grok") {
      const hit = botsList.find(
        (b) => b.recipe_id === "grok-mcp" || b.bot_id === "grok-bot" || b.bot_id === "grok-mcp",
      );
      return hit ? hit.bot_id : "";
    }
    return selectedBotId;
  };

  const generateOnboarding = async (opts?: {
    nextTarget?: OnboardTarget;
    nextTokenMode?: TokenMode;
    nextBotId?: string;
    rotate?: boolean;
  }) => {
    setBundleLoading(true);
    try {
      const effBotId =
        opts && "nextBotId" in opts ? opts.nextBotId : selectedBotId;
      const res = await api.createMcpOnboarding({
        target: opts?.nextTarget ?? target,
        token_mode: opts?.nextTokenMode ?? tokenMode,
        bot_id: effBotId || undefined,
        rotate_static: Boolean(opts?.rotate),
      });
      setBundle(res);
      if (opts?.rotate) {
        toast.success(t("tunnel.rotateBtn"));
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : t("common.requestFailed", { error: "" }));
    } finally {
      setBundleLoading(false);
    }
  };

  useEffect(() => {
    // 首次进入开机向导时静默拉取默认平台的接入话术，确保开箱即见
    if (!bundle && overview) {
      void generateOnboarding();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [Boolean(overview)]);

  const handlePrimaryTunnelAction = async () => {
    if (netMode === "lan") {
      await api.updateNetwork({
        mode: "lan",
        public_base_url: "",
        remote_console_enabled: remoteConsole,
      });
      await refreshAll(true);
      toast.success(t("wizard.net.saved"));
      void generateOnboarding();
      return;
    }

    if (netMode === "named_tunnel") {
      const cleanUrl = publicUrl.trim();
      if (!/^https?:\/\//i.test(cleanUrl)) {
        toast.error(t("wizard.net.invalidUrl"));
        throw new Error(t("wizard.net.invalidUrl"));
      }
      const res = await api.startTunnel({
        mode: "named_tunnel",
        public_base_url: cleanUrl,
        tunnel_token: tunnelToken.trim() || undefined,
      });
      setTunnelToken("");
      await refreshAll(true);
      toast.success(t("tunnel.startedOk", { url: res.endpoints?.base_url || cleanUrl }));
      void generateOnboarding();
      return;
    }

    // quick_tunnel：免注册一键开启临时 HTTPS 公网隧道
    const res = await api.startTunnel({ mode: "quick_tunnel", wait_timeout_s: 25 });
    await refreshAll(true);
    const liveUrl = res.tunnel?.public_base_url || res.endpoints?.base_url || "";
    toast.success(t("tunnel.startedOk", { url: liveUrl || "HTTPS" }));
    void generateOnboarding();
  };

  const handleStopTunnel = async () => {
    setTunnelBusy(true);
    try {
      await api.stopTunnel({ reset_to_lan: true });
      setNetMode("lan");
      await refreshAll(true);
      toast.success(t("tunnel.stoppedOk"));
      void generateOnboarding();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : t("common.requestFailed", { error: "" }));
    } finally {
      setTunnelBusy(false);
    }
  };

  const handleSaveRemoteToggle = async (next: boolean) => {
    setRemoteConsole(next);
    try {
      await api.updateNetwork({
        mode: netMode,
        public_base_url: publicUrl.trim(),
        remote_console_enabled: next,
      });
      await refreshAll(true);
      toast.success(t("common.saved"));
    } catch (err) {
      toast.error(err instanceof Error ? err.message : t("common.requestFailed", { error: "" }));
    }
  };

  const baseBotOptions = (botsData?.bots || []).map((b) => ({
    value: b.bot_id,
    label: b.display_name || b.bot_id,
  }));
  const activeBundleBotId = bundle?.bot_id || "";
  const botOptions =
    activeBundleBotId && !baseBotOptions.some((o) => o.value === activeBundleBotId)
      ? [
          { value: activeBundleBotId, label: t("wizard.botDefaultSuffix", { botId: activeBundleBotId }) },
          ...baseBotOptions,
        ]
      : baseBotOptions;
  const displayedBotId = selectedBotId || activeBundleBotId;

  const tunnelStatusTone = isTunnelRunning
    ? "ok"
    : tunnel?.last_error
      ? "error"
      : effectivePublicUrl.startsWith("https://")
        ? "info"
        : "neutral";

  const tunnelStatusText = isTunnelRunning
    ? t("tunnel.statusRunning")
    : tunnel?.last_error
      ? t("tunnel.statusError")
      : effectivePublicUrl.startsWith("https://")
        ? t("tunnel.statusConfigured")
        : t("tunnel.statusLan");

  return (
    <div className="space-y-6">
      <PageHeader
        title={t("nav.wizard")}
        description={t("tunnel.cardSub")}
        action={
          <GlassActionButton
            size="md"
            material="tinted"
            className="bg-slate-900 text-white dark:bg-sky-500 dark:text-white"
            pendingLabel={t("tunnel.starting")}
            successLabel={t("common.saved")}
            errorLabel={t("common.retry")}
            resetAfter={2200}
            onAction={handlePrimaryTunnelAction}
          >
            {netMode === "quick_tunnel"
              ? t("tunnel.startQuickBtn")
              : netMode === "named_tunnel"
                ? t("tunnel.startFixedBtn")
                : t("common.save")}
          </GlassActionButton>
        }
      />

      {/* 顶部三枚聚焦液态玻璃概览卡：展示核心实况并可一键直达 */}
      <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
        <GlassCard className="flex flex-col justify-between gap-3 p-5" blur={6}>
          <div className="flex items-center justify-between">
            <span className="text-[13px] font-medium text-slate-600 dark:text-slate-300">
              {t("nav.bots")}
            </span>
            <HugeiconsIcon icon={BotIcon} className="size-4 text-sky-600 dark:text-sky-400" />
          </div>
          <div className="flex items-baseline justify-between gap-2">
            <div className="text-2xl font-semibold tracking-tight text-slate-900 tabular-nums dark:text-white">
              {overview ? `${overview.counts.bots_enabled} / ${overview.counts.bots_total}` : "—"}
            </div>
            <button
              type="button"
              onClick={() => setPage("bots")}
              className="inline-flex cursor-pointer items-center gap-1 text-xs font-medium text-sky-700 hover:underline dark:text-sky-300"
            >
              <span>{t("wizard.actionManage")}</span>
              <HugeiconsIcon icon={ArrowRight01Icon} className="size-3.5" />
            </button>
          </div>
        </GlassCard>

        <GlassCard className="flex flex-col justify-between gap-3 p-5" blur={6}>
          <div className="flex items-center justify-between">
            <span className="text-[13px] font-medium text-slate-600 dark:text-slate-300">
              {t("nav.devices")}
            </span>
            <HugeiconsIcon icon={CpuIcon} className="size-4 text-emerald-600 dark:text-emerald-400" />
          </div>
          <div className="flex items-baseline justify-between gap-2">
            <div className="text-2xl font-semibold tracking-tight text-slate-900 tabular-nums dark:text-white">
              {overview
                ? `${overview.counts.devices_online} / ${overview.counts.devices_total}`
                : "—"}
            </div>
            <button
              type="button"
              onClick={() => setPage("devices")}
              className="inline-flex cursor-pointer items-center gap-1 text-xs font-medium text-sky-700 hover:underline dark:text-sky-300"
            >
              <span>{t("wizard.actionProvision")}</span>
              <HugeiconsIcon icon={ArrowRight01Icon} className="size-3.5" />
            </button>
          </div>
        </GlassCard>

        <GlassCard className="flex flex-col justify-between gap-3 p-5" blur={6}>
          <div className="flex items-center justify-between">
            <span className="text-[13px] font-medium text-slate-600 dark:text-slate-300">
              {t("wizard.actionNetwork")}
            </span>
            <HugeiconsIcon icon={CloudIcon} className="size-4 text-indigo-600 dark:text-indigo-400" />
          </div>
          <div className="flex items-center justify-between gap-2">
            <StatusDotLabel tone={tunnelStatusTone} label={tunnelStatusText} />
            <button
              type="button"
              onClick={() => setPage("stream")}
              className="inline-flex cursor-pointer items-center gap-1 text-xs font-medium text-sky-700 hover:underline dark:text-sky-300"
            >
              <span>{t("wizard.actionDiagnose")}</span>
              <HugeiconsIcon icon={ArrowRight01Icon} className="size-3.5" />
            </button>
          </div>
        </GlassCard>
      </div>

      {/* 区块一：网络接入模式与一键公网隧道 */}
      <SurfacePanel className="space-y-5">
        <SectionHeading
          title={t("wizard.netTitle")}
          description={
            netMode === "lan"
              ? t("wizard.net.lan.desc")
              : netMode === "quick_tunnel"
                ? t("wizard.net.quick.desc")
                : t("wizard.net.fixed.desc")
          }
          trailing={
            isTunnelRunning ? (
              <GlassButton
                size="sm"
                material="tinted"
                className="bg-rose-500/12 text-rose-700 dark:bg-rose-500/20 dark:text-rose-200"
                disabled={tunnelBusy}
                onClick={() => void handleStopTunnel()}
              >
                {tunnelBusy ? t("tunnel.stopping") : t("tunnel.stopBtn")}
              </GlassButton>
            ) : null
          }
        />

        <GlassTabs<NetMode>
          aria-label={t("wizard.netTitle")}
          size="md"
          value={netMode}
          onValueChange={setNetMode}
          options={[
            {
              value: "lan",
              label: t("wizard.net.lan.title"),
              icon: <HugeiconsIcon icon={Shield01Icon} />,
            },
            {
              value: "quick_tunnel",
              label: t("wizard.net.quick.title"),
              icon: <HugeiconsIcon icon={SparklesIcon} />,
            },
            {
              value: "named_tunnel",
              label: t("wizard.net.fixed.title"),
              icon: <HugeiconsIcon icon={CloudIcon} />,
            },
          ]}
        />

        {netMode === "named_tunnel" ? (
          <div className="grid grid-cols-1 gap-4 pt-1 md:grid-cols-2">
            <label className="space-y-1.5">
              <span className="text-[13px] font-medium text-slate-700 dark:text-slate-300">
                {t("wizard.net.publicUrlLabel")}
              </span>
              <GlassInput
                size="md"
                className="w-full"
                value={publicUrl}
                onValueChange={setPublicUrl}
                placeholder={t("wizard.net.publicUrlPlaceholder")}
                start={<HugeiconsIcon icon={Link01Icon} />}
                clearLabel={t("common.clear")}
              />
            </label>
            <label className="space-y-1.5">
              <span className="text-[13px] font-medium text-slate-700 dark:text-slate-300">
                {t("wizard.net.tunnelTokenLabel")}
              </span>
              <GlassInput
                size="md"
                type="password"
                className="w-full"
                value={tunnelToken}
                onValueChange={setTunnelToken}
                placeholder={
                  tunnel?.tunnel_token_configured
                    ? t("bots.secretPlaceholderSet")
                    : t("wizard.net.tunnelTokenPlaceholder")
                }
                start={<HugeiconsIcon icon={Key01Icon} />}
                clearLabel={t("common.clear")}
              />
            </label>
          </div>
        ) : null}

        {!cloudflaredReady && netMode !== "lan" ? (
          <div className="space-y-2 rounded-2xl border border-amber-500/25 bg-amber-500/[0.08] p-4">
            <div className="text-[13px] font-medium text-amber-800 dark:text-amber-200">
              {t("tunnel.missingBinary")}
            </div>
            <CopyableBlock
              value={tunnel?.install_hint || "brew install cloudflared"}
              copyTextLabel={t("common.copy")}
              copiedLabel={t("common.copied")}
            />
          </div>
        ) : null}

        {tunnel?.last_error ? (
          <div className="rounded-2xl border border-rose-500/25 bg-rose-500/[0.08] px-4 py-3 text-[13px] text-rose-700 dark:text-rose-200">
            {tunnel.last_error}
          </div>
        ) : null}

        {/* 三个关键只读地址统一整齐排布 */}
        <div className="grid grid-cols-1 gap-4 pt-1 lg:grid-cols-3">
          <CopyableBlock
            label={t("tunnel.publicUrlLabel")}
            value={effectivePublicUrl}
            copyTextLabel={t("common.copy")}
            copiedLabel={t("common.copied")}
          />
          <CopyableBlock
            label={t("tunnel.mcpUrlLabel")}
            value={mcpUrl}
            copyTextLabel={t("common.copy")}
            copiedLabel={t("common.copied")}
          />
          <CopyableBlock
            label={t("tunnel.mdnsUrlLabel")}
            value={mdnsUrl || tunnel?.endpoints?.lan_url || effectivePublicUrl}
            copyTextLabel={t("common.copy")}
            copiedLabel={t("common.copied")}
          />
        </div>

        <SettingRow
          label={t("wizard.remoteConsoleLabel")}
          description={t("wizard.remoteConsoleDesc")}
          className="pt-2"
        >
          <Switch
            checked={remoteConsole}
            onChange={(val) => void handleSaveRemoteToggle(val)}
            label=""
            size="sm"
            color="#0284c7"
          />
        </SettingRow>
      </SurfacePanel>

      {/* 区块二：一键复制 Bot 接入话术（四平台开箱模板） */}
      <SurfacePanel className="space-y-5">
        <SectionHeading
          title={t("tunnel.onboardTitle")}
          description={t("wizard.mcpOnboardingDesc")}
          trailing={
            <div className="flex flex-wrap items-center gap-2">
              {tokenMode === "static" ? (
                <GlassButton
                  size="sm"
                  material="tinted"
                  className="bg-slate-900/5 text-slate-800 dark:bg-white/10 dark:text-slate-100"
                  disabled={bundleLoading}
                  icon={<HugeiconsIcon icon={Key01Icon} />}
                  iconPosition="start"
                  onClick={() => void generateOnboarding({ rotate: true })}
                >
                  {t("tunnel.rotateBtn")}
                </GlassButton>
              ) : null}
              <GlassButton
                size="sm"
                material="tinted"
                className="bg-slate-900/5 text-slate-800 dark:bg-white/10 dark:text-slate-100"
                disabled={bundleLoading}
                icon={<HugeiconsIcon icon={RefreshIcon} />}
                iconPosition="start"
                onClick={() => void generateOnboarding()}
              >
                {bundleLoading ? t("tunnel.generating") : t("tunnel.generateBtn")}
              </GlassButton>
            </div>
          }
        />

        <div className="w-full overflow-x-auto pb-1">
          <GlassTabs<OnboardTarget>
            aria-label={t("tunnel.onboardTitle")}
            size="md"
            value={target}
            onValueChange={(next) => {
              setTarget(next);
              const matchedBot = resolveBotForTarget(next);
              setSelectedBotId(matchedBot);
              void generateOnboarding({ nextTarget: next, nextBotId: matchedBot });
            }}
            options={[
              { value: "grok", label: t("tunnel.target.grok") },
              { value: "openclaw", label: t("tunnel.target.openclaw") },
              { value: "claude", label: t("tunnel.target.claude") },
              { value: "claude_channel", label: t("wizard.targetClaudeChannel") },
              { value: "chatgpt", label: t("wizard.targetChatgptInbox") },
              { value: "openai_dots", label: "OpenAI Dots (MCP 2.0)" },
              { value: "generic_mcp", label: t("tunnel.target.generic_mcp") },
            ]}
          />
        </div>

        <div className="grid grid-cols-1 items-end gap-4 md:grid-cols-2">
          <GlassSelect
            label={t("wizard.tokenModeLabel")}
            className="w-full"
            value={tokenMode}
            onValueChange={(val) => {
              const next = (val === "jwt" ? "jwt" : "static") as TokenMode;
              setTokenMode(next);
              void generateOnboarding({ nextTokenMode: next });
            }}
            options={[
              { value: "static", label: t("tunnel.tokenModeStatic") },
              { value: "jwt", label: t("tunnel.tokenModeJwt") },
            ]}
          />

          <GlassSelect
            label={t("bots.routingBotLabel")}
            className="w-full"
            value={displayedBotId}
            onValueChange={(val) => {
              const next = val || "";
              setSelectedBotId(next);
              void generateOnboarding({ nextBotId: next });
            }}
            options={
              botOptions.length > 0 ? botOptions : [{ value: "grok", label: "Grok Bot" }]
            }
          />
        </div>

        {bundle && !bundle.is_public_url ? (
          <div className="flex items-center gap-2.5 rounded-2xl border border-amber-500/25 bg-amber-500/[0.08] px-4 py-3 text-[13px] text-amber-800 dark:text-amber-200">
            <HugeiconsIcon icon={Wifi01Icon} className="size-4 shrink-0" />
            <span>{t("tunnel.lanWarn")}</span>
          </div>
        ) : null}

        {bundle ? (
          <div className="space-y-4 pt-1">
            <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
              <CopyableBlock
                label={t("tunnel.authHeaderLabel")}
                value={bundle.auth_header}
                copyTextLabel={t("common.copy")}
                copiedLabel={t("common.copied")}
              />
              {target === "openai_dots" ? (
                <CopyableBlock
                  label={t("wizard.mcpEventsEndpointLabel")}
                  value={bundle.mcp_url}
                  copyTextLabel={t("common.copy")}
                  copiedLabel={t("common.copied")}
                />
              ) : bundle.channel_mcp_url ? (
                <CopyableBlock
                  label={t("wizard.mcpChannelEndpointLabel")}
                  value={bundle.channel_mcp_url}
                  copyTextLabel={t("common.copy")}
                  copiedLabel={t("common.copied")}
                />
              ) : null}
            </div>

            <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
              <CopyableBlock
                label={bundle.snippet_label || t("tunnel.snippetLabel")}
                value={bundle.config_snippet}
                multiline
                copyTextLabel={t("tunnel.copySnippet")}
                copiedLabel={t("common.copied")}
              />
              <CopyableBlock
                label={t("tunnel.promptLabel")}
                value={bundle.prompt_text}
                multiline
                copyTextLabel={t("tunnel.copyAllPrompt")}
                copiedLabel={t("common.copied")}
              />
            </div>

            {bundle.steps?.length ? (
              <div className="rounded-2xl border border-slate-900/[0.06] bg-white/50 px-5 py-4 dark:border-white/[0.08] dark:bg-white/[0.03]">
                <div className="mb-2 text-[13px] font-semibold text-slate-800 dark:text-slate-100">
                  {t("tunnel.stepsTitle")}
                </div>
                <ol className="list-decimal space-y-1.5 pl-4 text-[13px] leading-relaxed text-slate-600 dark:text-slate-300">
                  {bundle.steps.map((step, idx) => (
                    <li key={idx}>{step}</li>
                  ))}
                </ol>
              </div>
            ) : null}
          </div>
        ) : null}
      </SurfacePanel>
    </div>
  );
}
