import { useState, type ReactNode } from "react";
import { HugeiconsIcon } from "@hugeicons/react";
import { Copy01Icon, Tick02Icon } from "@hugeicons/core-free-icons";
import { GlassButton } from "@/components/liquid-glass";
import { toast } from "@/components/liquid-glass/glass-toast";
import { copyToClipboard, i18n } from "@/lib/consoleBridge";
import { cn } from "@/lib/utils";

/** 遵循 Liquid Glass 整屏规则：页面大区块使用克制素雅平面面板，将玻璃质感聚焦于交互控件 */
export function SurfacePanel({
  children,
  className,
}: {
  children: ReactNode;
  className?: string;
}) {
  return (
    <section
      className={cn(
        "bb-panel rounded-3xl p-6 shadow-[0_12px_36px_-20px_rgba(15,23,42,0.16)] dark:shadow-[0_18px_48px_-24px_rgba(0,0,0,0.55)]",
        className,
      )}
    >
      {children}
    </section>
  );
}

/** 页面顶部标题栏：直接以 H1 开篇，右侧放唯一主操作，杜绝眉标与装饰胶囊 */
export function PageHeader({
  title,
  description,
  action,
}: {
  title: string;
  description?: string;
  action?: ReactNode;
}) {
  return (
    <div className="mb-6 flex flex-wrap items-end justify-between gap-4">
      <div className="min-w-0 space-y-1">
        <h1 className="text-[28px] font-semibold tracking-[-0.025em] text-slate-900 dark:text-slate-50">
          {title}
        </h1>
        {description ? (
          <p className="max-w-2xl text-sm leading-relaxed text-slate-600 dark:text-slate-400">
            {description}
          </p>
        ) : null}
      </div>
      {action ? <div className="flex shrink-0 items-center gap-2.5">{action}</div> : null}
    </div>
  );
}

/** 面板内分区标题：字号与间距保持统一三档体系 */
export function SectionHeading({
  title,
  description,
  trailing,
}: {
  title: string;
  description?: string;
  trailing?: ReactNode;
}) {
  return (
    <div className="mb-5 flex flex-wrap items-start justify-between gap-3">
      <div className="min-w-0 space-y-1">
        <h2 className="text-[17px] font-semibold tracking-[-0.015em] text-slate-900 dark:text-slate-100">
          {title}
        </h2>
        {description ? (
          <p className="text-sm text-slate-600 dark:text-slate-400">{description}</p>
        ) : null}
      </div>
      {trailing ? <div className="flex shrink-0 items-center gap-2">{trailing}</div> : null}
    </div>
  );
}

/** 严格左右两端对齐的设置行：标签贴左、值或控件贴右 */
export function SettingRow({
  label,
  description,
  children,
  className,
}: {
  label: string;
  description?: string;
  children: ReactNode;
  className?: string;
}) {
  return (
    <div
      className={cn(
        "flex flex-wrap items-center justify-between gap-4 border-b border-slate-900/[0.06] py-3.5 last:border-b-0 dark:border-white/[0.07]",
        className,
      )}
    >
      <div className="min-w-0 flex-1 space-y-0.5">
        <div className="text-sm font-medium text-slate-900 dark:text-slate-100">{label}</div>
        {description ? (
          <div className="text-[13px] leading-snug text-slate-500 dark:text-slate-400">
            {description}
          </div>
        ) : null}
      </div>
      <div className="flex shrink-0 items-center gap-2.5">{children}</div>
    </div>
  );
}

/** 极简语义状态文本：避免满屏堆砌彩色徽章，仅用微小色点传递真实运行态 */
export function StatusDotLabel({
  tone = "neutral",
  label,
}: {
  tone?: "ok" | "warn" | "error" | "info" | "neutral";
  label: string;
}) {
  const dotClass =
    tone === "ok"
      ? "bg-emerald-500"
      : tone === "warn"
        ? "bg-amber-500"
        : tone === "error"
          ? "bg-rose-500"
          : tone === "info"
            ? "bg-sky-500"
            : "bg-slate-400 dark:bg-slate-500";
  return (
    <span className="inline-flex items-center gap-2 text-[13px] font-medium text-slate-700 dark:text-slate-300">
      <span className={cn("h-2 w-2 shrink-0 rounded-full", dotClass)} aria-hidden="true" />
      <span className="truncate">{label}</span>
    </span>
  );
}

/** 带玻璃复制按钮的只读代码块（用于 MCP 端点、接入话术、令牌回显） */
export function CopyableBlock({
  label,
  value,
  multiline = false,
  copyTextLabel,
  copiedLabel,
}: {
  label?: string;
  value: string;
  multiline?: boolean;
  copyTextLabel?: string;
  copiedLabel?: string;
}) {
  const [copied, setCopied] = useState(false);
  const resolvedCopyLabel = copyTextLabel ?? i18n.tr("common.copy");
  const resolvedCopiedLabel = copiedLabel ?? i18n.tr("common.copied");

  const handleCopy = async () => {
    const ok = await copyToClipboard(value);
    if (ok) {
      setCopied(true);
      toast.success(resolvedCopiedLabel);
      setTimeout(() => setCopied(false), 1800);
    }
  };

  return (
    <div className="space-y-1.5">
      {label ? (
        <div className="flex items-center justify-between gap-2">
          <span className="text-[13px] font-medium text-slate-600 dark:text-slate-400">
            {label}
          </span>
          <GlassButton
            size="sm"
            material="tinted"
            className="bg-slate-900/5 text-slate-800 dark:bg-white/10 dark:text-slate-100"
            icon={<HugeiconsIcon icon={copied ? Tick02Icon : Copy01Icon} />}
            iconPosition="start"
            onClick={handleCopy}
          >
            {copied ? resolvedCopiedLabel : resolvedCopyLabel}
          </GlassButton>
        </div>
      ) : null}
      <div className="relative rounded-2xl border border-slate-900/[0.08] bg-slate-950/[0.035] px-4 py-3 dark:border-white/[0.08] dark:bg-black/30">
        {multiline ? (
          <pre className="bb-scroll max-h-60 overflow-auto whitespace-pre-wrap break-all font-mono text-[13px] leading-relaxed text-slate-800 dark:text-slate-200">
            {value}
          </pre>
        ) : (
          <div className="flex items-center justify-between gap-3">
            <code className="truncate font-mono text-[13px] text-slate-800 dark:text-slate-200">
              {value}
            </code>
            {!label ? (
              <GlassButton
                size="sm"
                material="tinted"
                className="w-8 shrink-0 !px-0 bg-slate-900/5 text-slate-800 dark:bg-white/10 dark:text-slate-100"
                aria-label={resolvedCopyLabel}
                icon={<HugeiconsIcon icon={copied ? Tick02Icon : Copy01Icon} />}
                onClick={handleCopy}
              />
            ) : null}
          </div>
        )}
      </div>
    </div>
  );
}
