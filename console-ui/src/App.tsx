import { HugeiconsIcon } from "@hugeicons/react";
import { RefreshIcon, SparklesIcon } from "@hugeicons/core-free-icons";
import { GlassButton, GlassCard, setGlassTempo } from "@/components/liquid-glass";
import { GlassToaster } from "@/components/liquid-glass/glass-toast";
import { AppShell } from "@/components/AppShell";
import { AuthView } from "@/components/AuthView";
import { ConsoleProvider, useConsoleStore } from "@/lib/useConsoleStore";
import { BotsPage } from "@/pages/BotsPage";
import { CompanionPage } from "@/pages/CompanionPage";
import { DevicesPage } from "@/pages/DevicesPage";
import { SecurityPage } from "@/pages/SecurityPage";
import { StreamPage } from "@/pages/StreamPage";
import { VoicePage } from "@/pages/VoicePage";
import { WizardPage } from "@/pages/WizardPage";

// 控制台作为高频工具，统一采用干脆利落的快速节奏
setGlassTempo("quick");

function ConsoleRouter() {
  const { booting, bootError, bootstrap, page, t } = useConsoleStore();

  if (booting) {
    return (
      <div className="bb-ambient-canvas flex min-h-dvh items-center justify-center px-6">
        <GlassCard className="flex items-center gap-3.5 px-7 py-5" blur={8}>
          <div className="flex h-9 w-9 items-center justify-center rounded-2xl bg-slate-900 text-white dark:bg-white dark:text-slate-900">
            <HugeiconsIcon icon={SparklesIcon} className="size-4 animate-pulse" />
          </div>
          <span className="text-sm font-medium text-slate-800 dark:text-slate-100">
            {t("app.loading")}
          </span>
        </GlassCard>
      </div>
    );
  }

  if (bootError) {
    return (
      <div className="bb-ambient-canvas flex min-h-dvh items-center justify-center px-6">
        <GlassCard className="w-full max-w-md space-y-4 p-7 text-center" blur={8}>
          <div className="text-lg font-semibold text-slate-900 dark:text-white">
            {t("top.health.error")}
          </div>
          <p className="text-sm text-slate-600 dark:text-slate-300">{bootError}</p>
          <div className="flex justify-center pt-1">
            <GlassButton
              size="md"
              material="tinted"
              className="bg-slate-900 text-white dark:bg-sky-500 dark:text-white"
              icon={<HugeiconsIcon icon={RefreshIcon} />}
              onClick={() => window.location.reload()}
            >
              {t("common.retry")}
            </GlassButton>
          </div>
        </GlassCard>
      </div>
    );
  }

  if (!bootstrap?.initialized || !bootstrap?.authenticated) {
    return <AuthView />;
  }

  return (
    <AppShell>
      {page === "wizard" ? <WizardPage /> : null}
      {page === "bots" ? <BotsPage /> : null}
      {page === "devices" ? <DevicesPage /> : null}
      {page === "companion" ? <CompanionPage /> : null}
      {page === "voice" ? <VoicePage /> : null}
      {page === "security" ? <SecurityPage /> : null}
      {page === "stream" ? <StreamPage /> : null}
    </AppShell>
  );
}

function ConsoleToaster() {
  const { t } = useConsoleStore();
  return (
    <GlassToaster
      side="top"
      align="end"
      gather={false}
      labels={{ less: t("common.collapse"), clear: t("common.clear") }}
    />
  );
}

export function App() {
  return (
    <ConsoleProvider>
      <ConsoleRouter />
      <ConsoleToaster />
    </ConsoleProvider>
  );
}

export default App;
