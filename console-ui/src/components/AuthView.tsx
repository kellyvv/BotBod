import { useState, type FormEvent } from "react";
import { HugeiconsIcon } from "@hugeicons/react";
import {
  Key01Icon,
  LockIcon,
  Moon02Icon,
  SparklesIcon,
  Sun03Icon,
  Wifi01Icon,
} from "@hugeicons/core-free-icons";
import {
  GlassActionButton,
  GlassButton,
  GlassCard,
  GlassTabs,
} from "@/components/liquid-glass";
import { GlassInput } from "@/components/liquid-glass/glass-input";
import { toast } from "@/components/liquid-glass/glass-toast";
import { useConsoleStore } from "@/lib/useConsoleStore";
import type { ConsoleLang } from "@/lib/consoleBridge";

const LANG_OPTIONS = [
  { value: "zh-CN" as const, label: "中文" },
  { value: "en" as const, label: "EN" },
  { value: "ja" as const, label: "日本語" },
];

export function AuthView() {
  const { api, bootstrap, lang, setLang, theme, toggleTheme, t, onAuthComplete, setPage } =
    useConsoleStore();
  const isSetup = !bootstrap?.initialized;

  // 管理员登录表单态
  const [password, setPassword] = useState("");
  const [loginError, setLoginError] = useState("");

  // 首次开机初始化表单态
  const [hubName, setHubName] = useState(bootstrap?.hub_name || t("auth.defaultHubName"));
  const [adminPass, setAdminPass] = useState("");
  const [confirmPass, setConfirmPass] = useState("");
  const [netMode, setNetMode] = useState<"lan" | "quick_tunnel" | "named_tunnel">("lan");
  const [publicUrl, setPublicUrl] = useState("");
  const [setupError, setSetupError] = useState("");

  const handleLogin = async () => {
    const clean = password.trim();
    if (!clean) {
      setLoginError(t("auth.passwordRequired"));
      throw new Error(t("auth.passwordRequired"));
    }
    setLoginError("");
    try {
      await api.login(clean);
      setPassword("");
      await onAuthComplete();
    } catch (err) {
      const msg = err instanceof Error ? err.message : t("common.requestFailed", { error: "" });
      setLoginError(msg);
      toast.error(msg);
      throw err;
    }
  };

  const handleSetup = async () => {
    const name = hubName.trim();
    if (!name) {
      setSetupError(t("wizard.hubNameRequired"));
      throw new Error(t("wizard.hubNameRequired"));
    }
    if (adminPass.length < 8) {
      setSetupError(t("wizard.passTooShort"));
      throw new Error(t("wizard.passTooShort"));
    }
    if (adminPass !== confirmPass) {
      setSetupError(t("wizard.passMismatch"));
      throw new Error(t("wizard.passMismatch"));
    }
    if (netMode === "named_tunnel" && !/^https?:\/\//i.test(publicUrl.trim())) {
      setSetupError(t("wizard.net.invalidUrl"));
      throw new Error(t("wizard.net.invalidUrl"));
    }
    setSetupError("");
    try {
      await api.setupHub({
        hub_name: name,
        admin_password: adminPass,
        network_mode: netMode,
        public_base_url: netMode === "named_tunnel" ? publicUrl.trim() : "",
      });
      toast.success(t("wizard.setupDone"));
      setPage("wizard");
      await onAuthComplete();
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      setSetupError(msg);
      toast.error(msg);
      throw err;
    }
  };

  const onFormSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (isSetup) {
      void handleSetup().catch(() => {});
    } else {
      void handleLogin().catch(() => {});
    }
  };

  return (
    <div className="bb-ambient-canvas relative flex min-h-dvh flex-col justify-between overflow-x-hidden px-5 py-6 sm:px-8">
      {/* 顶部克制工具栏：品牌标识与主题/语言切换 */}
      <header className="mx-auto flex w-full max-w-5xl items-center justify-between gap-4">
        <div className="flex items-center gap-3">
          <div className="flex h-10 w-10 items-center justify-center rounded-2xl bg-slate-900 text-white shadow-md dark:bg-white dark:text-slate-900">
            <HugeiconsIcon icon={SparklesIcon} className="size-5" />
          </div>
          <div>
            <div className="text-[15px] font-semibold tracking-[-0.015em] text-slate-900 dark:text-white">
              BotBod
            </div>
            <div className="text-xs text-slate-500 dark:text-slate-400">
              {bootstrap?.version ? `v${bootstrap.version}` : t("auth.badge")}
            </div>
          </div>
        </div>

        <div className="flex items-center gap-2.5">
          <GlassTabs<ConsoleLang>
            aria-label={t("lang.label")}
            size="sm"
            options={LANG_OPTIONS}
            value={lang}
            onValueChange={setLang}
          />
          <GlassButton
            size="md"
            material="clear"
            className="w-10 !px-0"
            aria-label={theme === "dark" ? t("top.themeLight") : t("top.themeDark")}
            icon={<HugeiconsIcon icon={theme === "dark" ? Sun03Icon : Moon02Icon} />}
            onClick={toggleTheme}
          />
        </div>
      </header>

      {/* 中央液态玻璃卡片 */}
      <main className="mx-auto my-8 flex w-full max-w-[460px] flex-1 flex-col justify-center">
        <GlassCard className="w-full p-7 sm:p-9" blur={8}>
          <form onSubmit={onFormSubmit} className="space-y-6">
            <div className="space-y-2">
              <div className="inline-flex h-11 w-11 items-center justify-center rounded-2xl bg-sky-500/12 text-sky-600 dark:bg-sky-400/15 dark:text-sky-300">
                <HugeiconsIcon icon={isSetup ? SparklesIcon : LockIcon} className="size-5" />
              </div>
              <h1 className="text-[26px] font-semibold tracking-[-0.025em] text-slate-900 dark:text-white">
                {isSetup ? t("wizard.title") : t("auth.lockTitle")}
              </h1>
              <p className="text-sm leading-relaxed text-slate-600 dark:text-slate-300">
                {isSetup ? t("wizard.subtitle") : t("auth.lockSubtitle")}
              </p>
            </div>

            {isSetup ? (
              <div className="space-y-4">
                <label className="block space-y-1.5">
                  <span className="text-[13px] font-medium text-slate-700 dark:text-slate-200">
                    {t("wizard.hubNameLabel")}
                  </span>
                  <GlassInput
                    size="md"
                    className="w-full"
                    value={hubName}
                    onValueChange={setHubName}
                    placeholder={t("wizard.hubNamePlaceholder")}
                    clearLabel={t("common.clear")}
                    required
                  />
                </label>

                <label className="block space-y-1.5">
                  <span className="text-[13px] font-medium text-slate-700 dark:text-slate-200">
                    {t("wizard.adminPassLabel")}
                  </span>
                  <GlassInput
                    size="md"
                    type="password"
                    className="w-full"
                    value={adminPass}
                    onValueChange={setAdminPass}
                    placeholder={t("wizard.adminPassPlaceholder")}
                    start={<HugeiconsIcon icon={Key01Icon} />}
                    clearLabel={t("common.clear")}
                    autoComplete="new-password"
                    required
                  />
                </label>

                <label className="block space-y-1.5">
                  <span className="text-[13px] font-medium text-slate-700 dark:text-slate-200">
                    {t("wizard.adminPassConfirmLabel")}
                  </span>
                  <GlassInput
                    size="md"
                    type="password"
                    className="w-full"
                    value={confirmPass}
                    onValueChange={setConfirmPass}
                    placeholder={t("wizard.adminPassConfirmPlaceholder")}
                    start={<HugeiconsIcon icon={Key01Icon} />}
                    clearLabel={t("common.clear")}
                    autoComplete="new-password"
                    required
                  />
                </label>

                <div className="space-y-2 pt-1">
                  <div className="text-[13px] font-medium text-slate-700 dark:text-slate-200">
                    {t("wizard.netTitle")}
                  </div>
                  <GlassTabs<"lan" | "quick_tunnel" | "named_tunnel">
                    aria-label={t("wizard.netTitle")}
                    size="sm"
                    className="w-full justify-between"
                    value={netMode}
                    onValueChange={setNetMode}
                    options={[
                      { value: "lan", label: t("wizard.net.lanShort") },
                      { value: "quick_tunnel", label: t("wizard.net.quickShort") },
                      { value: "named_tunnel", label: t("wizard.net.namedShort") },
                    ]}
                  />
                </div>

                {netMode === "named_tunnel" ? (
                  <label className="block space-y-1.5">
                    <span className="text-[13px] font-medium text-slate-700 dark:text-slate-200">
                      {t("wizard.net.publicUrlLabel")}
                    </span>
                    <GlassInput
                      size="md"
                      className="w-full"
                      value={publicUrl}
                      onValueChange={setPublicUrl}
                      placeholder={t("wizard.net.publicUrlPlaceholder")}
                      start={<HugeiconsIcon icon={Wifi01Icon} />}
                      clearLabel={t("common.clear")}
                    />
                  </label>
                ) : null}

                {setupError ? (
                  <p className="rounded-2xl bg-rose-500/10 px-3.5 py-2.5 text-[13px] text-rose-600 dark:text-rose-300">
                    {setupError}
                  </p>
                ) : null}

                <div className="pt-2">
                  <GlassActionButton
                    type="submit"
                    size="lg"
                    material="tinted"
                    className="w-full justify-center bg-slate-900 text-white dark:bg-sky-500 dark:text-white"
                    pendingLabel={t("common.saving")}
                    successLabel={t("common.saved")}
                    errorLabel={t("common.retry")}
                    resetAfter={1800}
                    onAction={handleSetup}
                  >
                    {t("wizard.setupBtn")}
                  </GlassActionButton>
                </div>
              </div>
            ) : (
              <div className="space-y-4">
                <label className="block space-y-1.5">
                  <span className="text-[13px] font-medium text-slate-700 dark:text-slate-200">
                    {t("auth.passwordLabel")}
                  </span>
                  <GlassInput
                    size="lg"
                    type="password"
                    className="w-full"
                    value={password}
                    onValueChange={setPassword}
                    placeholder={t("auth.passwordPlaceholder")}
                    start={<HugeiconsIcon icon={Key01Icon} />}
                    clearLabel={t("common.clear")}
                    autoComplete="current-password"
                    autoFocus
                    required
                  />
                </label>

                {loginError ? (
                  <p className="rounded-2xl bg-rose-500/10 px-3.5 py-2.5 text-[13px] text-rose-600 dark:text-rose-300">
                    {loginError}
                  </p>
                ) : null}

                <div className="pt-1">
                  <GlassActionButton
                    type="submit"
                    size="lg"
                    material="tinted"
                    className="w-full justify-center bg-slate-900 text-white dark:bg-sky-500 dark:text-white"
                    pendingLabel={t("auth.loggingIn")}
                    successLabel={t("common.saved")}
                    errorLabel={t("common.retry")}
                    resetAfter={1200}
                    onAction={handleLogin}
                  >
                    {t("auth.loginBtn")}
                  </GlassActionButton>
                </div>
              </div>
            )}
          </form>
        </GlassCard>
      </main>

      {/* 底部极简说明 */}
      <footer className="mx-auto flex w-full max-w-5xl items-center justify-between text-xs text-slate-500 dark:text-slate-400">
        <span>{t("auth.badge")}</span>
        <a
          href="./flasher"
          className="transition-colors hover:text-slate-900 dark:hover:text-white"
        >
          {t("app.flasherLink")}
        </a>
      </footer>
    </div>
  );
}
