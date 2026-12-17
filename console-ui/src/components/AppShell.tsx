import { useState, type ReactNode } from "react";
import { HugeiconsIcon } from "@hugeicons/react";
import {
  Activity01Icon,
  ArrowUpRight01Icon,
  BotIcon,
  Cancel01Icon,
  Clock01Icon,
  CpuIcon,
  FlashIcon,
  Logout01Icon,
  Menu01Icon,
  Moon02Icon,
  Notification01Icon,
  NotificationOff01Icon,
  RefreshIcon,
  Shield01Icon,
  SparklesIcon,
  Sun03Icon,
  VoiceIcon,
} from "@hugeicons/core-free-icons";
import {
  GlassButton,
  GlassButtonGroup,
  GlassButtonGroupItem,
  GlassButtonGroupSeparator,
  GlassTabs,
} from "@/components/liquid-glass";
import { toast } from "@/components/liquid-glass/glass-toast";
import { StatusDotLabel } from "@/components/PanelPrimitives";
import { useConsoleStore } from "@/lib/useConsoleStore";
import type { ConsoleLang, ConsolePage } from "@/lib/consoleBridge";
import { cn } from "@/lib/utils";

const LANG_OPTIONS = [
  { value: "zh-CN" as const, label: "中文" },
  { value: "en" as const, label: "EN" },
  { value: "ja" as const, label: "日本語" },
];

interface NavItemDef {
  id: ConsolePage;
  labelKey: string;
  icon: typeof SparklesIcon;
}

const NAV_ITEMS: NavItemDef[] = [
  { id: "wizard", labelKey: "nav.wizard", icon: SparklesIcon },
  { id: "bots", labelKey: "nav.bots", icon: BotIcon },
  { id: "devices", labelKey: "nav.devices", icon: CpuIcon },
  { id: "companion", labelKey: "nav.companion", icon: Clock01Icon },
  { id: "voice", labelKey: "nav.voice", icon: VoiceIcon },
  { id: "security", labelKey: "nav.security", icon: Shield01Icon },
  { id: "stream", labelKey: "nav.stream", icon: Activity01Icon },
];

export function AppShell({ children }: { children: ReactNode }) {
  const {
    api,
    bootstrap,
    overview,
    security,
    page,
    setPage,
    lang,
    setLang,
    theme,
    toggleTheme,
    refreshing,
    refreshAll,
    logout,
    t,
  } = useConsoleStore();
  const [mobileNavOpen, setMobileNavOpen] = useState(false);
  const [dndBusy, setDndBusy] = useState(false);

  const hubName = overview?.hub_name || bootstrap?.hub_name || "BotBod Hub";
  // 概览接口缺失或失败时必须如实显示未知态，禁止默认伪造健康 ok
  const health = overview?.health || "unknown";
  const healthTone =
    health === "ok"
      ? "ok"
      : health === "warn"
        ? "warn"
        : health === "error"
          ? "error"
          : "neutral";
  const healthLabel =
    health === "ok"
      ? t("top.health.ok")
      : health === "warn"
        ? t("top.health.warn")
        : health === "error"
          ? t("top.health.error")
          : t("top.health.unknown");
  const dndEnabled = Boolean(security?.dnd_enabled ?? overview?.dnd_enabled);
  const pendingCount = overview?.counts?.pending_approvals ?? security?.pending_approvals?.length ?? 0;

  const badgeTextFor = (id: ConsolePage): string | null => {
    if (!overview) return null;
    if (id === "bots") {
      return `${overview.counts.bots_enabled}/${overview.counts.bots_total}`;
    }
    if (id === "devices") {
      return `${overview.counts.devices_online}/${overview.counts.devices_total}`;
    }
    if (id === "security" && pendingCount > 0) {
      return String(pendingCount);
    }
    return null;
  };

  const toggleDnd = async () => {
    if (dndBusy) return;
    setDndBusy(true);
    try {
      await api.updateSecurityPolicy({ dnd_enabled: !dndEnabled });
      await refreshAll(true);
      toast.success(!dndEnabled ? t("top.dnd.on") : t("top.dnd.off"));
    } catch (err) {
      toast.error(err instanceof Error ? err.message : t("common.requestFailed", { error: "" }));
    } finally {
      setDndBusy(false);
    }
  };

  const handleSelectPage = (next: ConsolePage) => {
    setPage(next);
    setMobileNavOpen(false);
  };

  const navContent = (
    <div className="flex h-full flex-col justify-between gap-4 p-3.5">
      <nav aria-label={t("nav.label")} className="space-y-1">
        {NAV_ITEMS.map((item) => {
          const active = page === item.id;
          const meta = badgeTextFor(item.id);
          const hasAlert = item.id === "security" && pendingCount > 0;
          return (
            <button
              key={item.id}
              type="button"
              onClick={() => handleSelectPage(item.id)}
              aria-current={active ? "page" : undefined}
              className={cn(
                "group flex w-full cursor-pointer items-center justify-between gap-2.5 rounded-2xl px-3.5 py-2.5 text-left text-sm font-medium transition-all outline-none focus-visible:ring-2 focus-visible:ring-sky-500",
                active
                  ? "bg-slate-900 text-white shadow-[0_8px_20px_-10px_rgba(15,23,42,0.55)] dark:bg-white dark:text-slate-900"
                  : "text-slate-700 hover:bg-slate-900/[0.055] hover:text-slate-950 dark:text-slate-300 dark:hover:bg-white/[0.07] dark:hover:text-white",
              )}
            >
              <span className="flex min-w-0 items-center gap-3">
                <HugeiconsIcon
                  icon={item.icon}
                  className={cn(
                    "size-[18px] shrink-0 transition-opacity",
                    active ? "opacity-100" : "opacity-70 group-hover:opacity-100",
                  )}
                />
                <span className="truncate">{t(item.labelKey)}</span>
              </span>
              {meta ? (
                <span
                  className={cn(
                    "shrink-0 rounded-full px-2 py-0.5 font-mono text-[11px] font-semibold tabular-nums",
                    hasAlert
                      ? "bg-amber-500 text-white"
                      : active
                        ? "bg-white/18 text-white dark:bg-slate-900/12 dark:text-slate-900"
                        : "bg-slate-900/[0.06] text-slate-600 dark:bg-white/10 dark:text-slate-300",
                  )}
                >
                  {meta}
                </span>
              ) : null}
            </button>
          );
        })}
      </nav>

      {/* 侧栏底部安静的工具区：刷机台与 60 FPS 角色画廊入口及中枢运行态 */}
      <div className="space-y-2 border-t border-slate-900/[0.07] pt-3.5 dark:border-white/[0.08]">
        <a
          href="./flasher"
          className="flex items-center justify-between gap-2 rounded-2xl border border-slate-900/[0.07] bg-white/55 px-3.5 py-2.5 text-[13px] font-medium text-slate-700 transition-colors hover:bg-white/85 hover:text-slate-950 dark:border-white/[0.08] dark:bg-white/[0.04] dark:text-slate-200 dark:hover:bg-white/[0.08]"
        >
          <span className="flex items-center gap-2.5">
            <HugeiconsIcon icon={FlashIcon} className="size-4 text-sky-600 dark:text-sky-400" />
            <span>{t("app.flasherLink")}</span>
          </span>
          <HugeiconsIcon icon={ArrowUpRight01Icon} className="size-3.5 opacity-60" />
        </a>

        <a
          href="./avatars.html"
          className="flex items-center justify-between gap-2 rounded-2xl border border-slate-900/[0.07] bg-white/55 px-3.5 py-2.5 text-[13px] font-medium text-slate-700 transition-colors hover:bg-white/85 hover:text-slate-950 dark:border-white/[0.08] dark:bg-white/[0.04] dark:text-slate-200 dark:hover:bg-white/[0.08]"
        >
          <span className="flex items-center gap-2.5">
            <HugeiconsIcon icon={SparklesIcon} className="size-4 text-amber-500 dark:text-amber-400" />
            <span>{t("app.avatarGalleryLink")}</span>
          </span>
          <HugeiconsIcon icon={ArrowUpRight01Icon} className="size-3.5 opacity-60" />
        </a>

        <div className="flex items-center justify-between px-2 text-xs text-slate-500 dark:text-slate-400">
          <span className="truncate">
            {overview?.network?.tunnel_running
              ? t("top.callback.public")
              : overview?.network?.public_base_url
                ? t("top.callback.public")
                : t("top.callback.lan")}
          </span>
          <span className="font-mono tabular-nums">
            v{overview?.version || bootstrap?.version || "1.0"}
          </span>
        </div>
      </div>
    </div>
  );

  return (
    <div className="bb-ambient-canvas grid h-dvh grid-rows-[auto_minmax(0,1fr)] overflow-hidden">
      {/* 单行大气顶栏 */}
      <header className="z-30 flex h-16 shrink-0 items-center justify-between gap-4 border-b border-slate-900/[0.06] bg-white/55 px-4 backdrop-blur-xl sm:px-6 dark:border-white/[0.08] dark:bg-slate-950/55">
        <div className="flex min-w-0 items-center gap-3">
          <GlassButton
            size="sm"
            material="clear"
            className="w-8 !px-0 lg:hidden"
            aria-label={mobileNavOpen ? t("common.close") : t("nav.label")}
            icon={<HugeiconsIcon icon={mobileNavOpen ? Cancel01Icon : Menu01Icon} />}
            onClick={() => setMobileNavOpen((v) => !v)}
          />
          <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-2xl bg-slate-900 text-white shadow-sm dark:bg-white dark:text-slate-900">
            <HugeiconsIcon icon={SparklesIcon} className="size-[18px]" />
          </div>
          <div className="flex min-w-0 items-center gap-3">
            <span className="truncate text-[15px] font-semibold tracking-[-0.015em] text-slate-900 dark:text-white">
              {hubName}
            </span>
            <span className="hidden h-4 w-px bg-slate-900/12 sm:inline-block dark:bg-white/15" />
            <div className="hidden sm:block">
              <StatusDotLabel tone={healthTone} label={healthLabel} />
            </div>
          </div>
        </div>

        {/* 右侧玻璃控制簇：行高统一，关联操作编组 */}
        <div className="flex shrink-0 items-center gap-2.5">
          <div className="hidden md:block">
            <GlassTabs<ConsoleLang>
              aria-label={t("lang.label")}
              size="sm"
              options={LANG_OPTIONS}
              value={lang}
              onValueChange={setLang}
            />
          </div>

          <GlassButtonGroup size="md" material="clear" aria-label={t("top.quickActions")}>
            <GlassButtonGroupItem
              aria-label={dndEnabled ? t("top.dnd.on") : t("top.dnd.off")}
              reveal={dndEnabled ? t("top.dnd.on") : t("top.dnd.off")}
              disabled={dndBusy}
              onClick={() => void toggleDnd()}
            >
              <HugeiconsIcon icon={dndEnabled ? NotificationOff01Icon : Notification01Icon} />
            </GlassButtonGroupItem>
            <GlassButtonGroupItem
              aria-label={t("top.refresh")}
              reveal={t("top.refresh")}
              disabled={refreshing}
              onClick={() => void refreshAll(false)}
            >
              <HugeiconsIcon
                icon={RefreshIcon}
                className={refreshing ? "animate-spin" : undefined}
              />
            </GlassButtonGroupItem>
            <GlassButtonGroupItem
              aria-label={theme === "dark" ? t("top.themeLight") : t("top.themeDark")}
              onClick={toggleTheme}
            >
              <HugeiconsIcon icon={theme === "dark" ? Sun03Icon : Moon02Icon} />
            </GlassButtonGroupItem>
            <GlassButtonGroupSeparator />
            <GlassButtonGroupItem
              aria-label={t("top.logout")}
              reveal={t("top.logout")}
              onClick={() => void logout()}
            >
              <HugeiconsIcon icon={Logout01Icon} />
            </GlassButtonGroupItem>
          </GlassButtonGroup>
        </div>
      </header>

      {/* 主工作区：左侧固定素雅导航 + 右侧独立内滚动舞台 */}
      <div className="relative grid min-h-0 grid-cols-1 lg:grid-cols-[248px_minmax(0,1fr)]">
        {/* 桌面端固定侧栏 */}
        <aside className="hidden min-h-0 overflow-y-auto border-r border-slate-900/[0.06] bg-white/40 backdrop-blur-md lg:block dark:border-white/[0.07] dark:bg-slate-950/35">
          {navContent}
        </aside>

        {/* 移动端抽屉导航：使用高不透明实底磨砂面板杜绝背后文字穿透 */}
        {mobileNavOpen ? (
          <div className="fixed inset-x-0 bottom-0 top-16 z-50 flex lg:hidden">
            <div className="flex h-full w-72 max-w-[82vw] flex-col overflow-y-auto border-r border-slate-900/10 bg-white/96 shadow-2xl backdrop-blur-2xl dark:border-white/10 dark:bg-slate-950/96">
              <div className="border-b border-slate-900/[0.06] p-3.5 md:hidden dark:border-white/[0.08]">
                <GlassTabs<ConsoleLang>
                  aria-label={t("lang.label")}
                  size="sm"
                  className="w-full justify-between"
                  options={LANG_OPTIONS}
                  value={lang}
                  onValueChange={setLang}
                />
              </div>
              <div className="flex-1">{navContent}</div>
            </div>
            <button
              type="button"
              aria-label={t("common.close")}
              className="flex-1 bg-slate-950/45 backdrop-blur-sm"
              onClick={() => setMobileNavOpen(false)}
            />
          </div>
        ) : null}

        {/* 主内容滚动视口 */}
        <main className="bb-scroll min-h-0 overflow-x-hidden overflow-y-auto px-4 py-6 sm:px-8 sm:py-8">
          <div className="mx-auto w-full max-w-[1140px] pb-10">{children}</div>
        </main>
      </div>
    </div>
  );
}
