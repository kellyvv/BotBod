import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { HugeiconsIcon } from "@hugeicons/react";
import {
  Alert02Icon,
  BluetoothIcon,
  CheckmarkCircle02Icon,
  CpuIcon,
  Delete02Icon,
  FlashIcon,
  Link01Icon,
  SlidersHorizontalIcon,
  SparklesIcon,
  UsbIcon,
  Wifi01Icon,
} from "@hugeicons/core-free-icons";
import {
  GlassActionButton,
  GlassButton,
  GlassCard,
  GlassTabs,
} from "@/components/liquid-glass";
import {
  GlassDialog,
  GlassDialogClose,
  GlassDialogContent,
  GlassDialogDescription,
  GlassDialogFooter,
  GlassDialogTitle,
} from "@/components/liquid-glass/glass-dialog";
import { GlassInput } from "@/components/liquid-glass/glass-input";
import { GlassSelect } from "@/components/liquid-glass/glass-select";
import { Switch } from "@/components/liquid-glass/controls/Switch";
import { RangeSlider } from "@/components/liquid-glass/controls/RangeSlider";
import { toast } from "@/components/liquid-glass/glass-toast";
import {
  CopyableBlock,
  PageHeader,
  SectionHeading,
  SettingRow,
  StatusDotLabel,
  SurfacePanel,
} from "@/components/PanelPrimitives";
import { WardrobeModal } from "@/components/WardrobeModal";
import { useConsoleStore } from "@/lib/useConsoleStore";
import { cn } from "@/lib/utils";
import {
  formatTimeMs,
  loadBoardsCatalog,
  serialProv,
  type BoardCatalogItem,
  type DeviceItem,
  type ProvisionResult,
} from "@/lib/consoleBridge";

type ProvisionMode = "usb_serial" | "bbp_lite" | "ble_companion" | "wifi_softap";

interface NormalizedBoard {
  id: string;
  name: string;
  usbFilters: Array<{ usbVendorId: number; usbProductId?: number }>;
}

interface SerialPortFilter {
  usbVendorId: number;
  usbProductId?: number;
}

interface WebSerialLike {
  requestPort: (options?: { filters?: SerialPortFilter[] }) => Promise<unknown>;
}

interface DeviceSettingsSessionHandle {
  connect: (opts?: Record<string, unknown>) => Promise<Record<string, unknown>>;
  query: (timeout?: number) => Promise<Record<string, unknown>>;
  set: (key: string, val: unknown) => Promise<Record<string, unknown>>;
  close: () => Promise<void>;
}

interface TuneFormValues {
  brightness: number;
  sleep: number;
  volume: number;
  speaker: boolean;
  mic_gain: number;
}

interface StepLogEntry {
  id: string;
  tone: "info" | "ok" | "error";
  text: string;
}

const DEFAULT_TUNE_VALUES: TuneFormValues = {
  brightness: 80,
  sleep: 300,
  volume: 70,
  speaker: true,
  mic_gain: 18,
};

function getWebSerial(): WebSerialLike | null {
  if (typeof navigator === "undefined") return null;
  const candidate = (navigator as unknown as { serial?: WebSerialLike }).serial;
  return candidate && typeof candidate.requestPort === "function" ? candidate : null;
}

/** 兼容 boards.json 中 board 字段与接口类型中 id 字段 */
function normalizeBoards(raw: BoardCatalogItem[]): NormalizedBoard[] {
  const list: NormalizedBoard[] = [];
  for (const item of raw) {
    const ext = item as BoardCatalogItem & { board?: string; usb?: string[] };
    const id = (ext.board || ext.id || "").trim();
    if (!id) continue;
    const usbFilters: SerialPortFilter[] = [];
    if (Array.isArray(ext.usb)) {
      for (const spec of ext.usb) {
        const parts = String(spec).split(":");
        if (parts.length >= 1) {
          const vid = Number.parseInt(parts[0], 16);
          const pid = parts[1] ? Number.parseInt(parts[1], 16) : Number.NaN;
          if (!Number.isNaN(vid)) {
            usbFilters.push(
              Number.isNaN(pid)
                ? { usbVendorId: vid }
                : { usbVendorId: vid, usbProductId: pid },
            );
          }
        }
      }
    }
    list.push({
      id,
      name: ext.name || id,
      usbFilters,
    });
  }
  return list;
}

/** 从串口 @status 返回结构中提取五项硬件调参当前值与设备摘要 */
function extractTuneFromStatus(status: Record<string, unknown>): {
  values: TuneFormValues;
  info: string;
} {
  const dev = (status.device && typeof status.device === "object"
    ? status.device
    : {}) as Record<string, unknown>;
  const clamp = (val: unknown, min: number, max: number, fallback: number): number => {
    const num = typeof val === "number" ? Math.round(val) : Number.NaN;
    if (Number.isNaN(num)) return fallback;
    return Math.min(max, Math.max(min, num));
  };
  const board = typeof status.board === "string" ? status.board : "";
  const fw = typeof status.firmware === "string" ? status.firmware : "";
  const nodeId = typeof status.node_id === "string" ? status.node_id : "";
  const infoParts = [board, fw, nodeId].filter(Boolean);
  return {
    values: {
      brightness: clamp(dev.brightness, 10, 100, DEFAULT_TUNE_VALUES.brightness),
      sleep: clamp(dev.sleep, 0, 3600, DEFAULT_TUNE_VALUES.sleep),
      volume: clamp(dev.volume, 0, 100, DEFAULT_TUNE_VALUES.volume),
      speaker: typeof dev.speaker === "boolean" ? dev.speaker : DEFAULT_TUNE_VALUES.speaker,
      mic_gain: clamp(dev.mic_gain, 0, 36, DEFAULT_TUNE_VALUES.mic_gain),
    },
    info: infoParts.join(" · ") || "USB Serial",
  };
}

export function DevicesPage() {
  const { api, devices, botsData, overview, refreshAll, t } = useConsoleStore();

  // 设备卡片更新与解绑确认状态
  const [updatingNodeId, setUpdatingNodeId] = useState<string | null>(null);
  const [unbindingDevice, setUnbindingDevice] = useState<DeviceItem | null>(null);
  const [unbindingBusy, setUnbindingBusy] = useState(false);
  const [wardrobeNodeId, setWardrobeNodeId] = useState<string | null>(null);
  const wardrobeDevice = wardrobeNodeId
    ? (devices.find((d) => d.node_id === wardrobeNodeId) ?? null)
    : null;

  // 四通道配网状态
  const [provMode, setProvMode] = useState<ProvisionMode>("usb_serial");
  const [deviceName, setDeviceName] = useState("");
  const [defaultBotId, setDefaultBotId] = useState("");
  const [customDeviceId, setCustomDeviceId] = useState("");

  // USB-C 通道专属状态
  const [boards, setBoards] = useState<NormalizedBoard[]>([]);
  const [boardId, setBoardId] = useState("devkit");
  const [wifiSsid, setWifiSsid] = useState("");
  const [wifiPassword, setWifiPassword] = useState("");
  const [autoConnectWifi, setAutoConnectWifi] = useState(true);
  const [usbLogs, setUsbLogs] = useState<StepLogEntry[]>([]);
  const [usbBanner, setUsbBanner] = useState<{ tone: "ok" | "warn" | "error"; text: string } | null>(
    null,
  );

  // 其余三通道生成结果
  const [bbpLiteResult, setBbpLiteResult] = useState<ProvisionResult | null>(null);
  const [bleResult, setBleResult] = useState<ProvisionResult | null>(null);
  const [softApResult, setSoftApResult] = useState<ProvisionResult | null>(null);
  const [provError, setProvError] = useState("");

  // USB 串口五项基础调参弹窗状态
  const [tuneOpen, setTuneOpen] = useState(false);
  const [tuneConnecting, setTuneConnecting] = useState(false);
  const [tuneConnected, setTuneConnected] = useState(false);
  const [tuneDeviceInfo, setTuneDeviceInfo] = useState("");
  const [tuneValues, setTuneValues] = useState<TuneFormValues>(DEFAULT_TUNE_VALUES);
  const [tuneSaving, setTuneSaving] = useState(false);
  const [tuneFeedback, setTuneFeedback] = useState<{ tone: "ok" | "error"; text: string } | null>(
    null,
  );
  const tuneSessionRef = useRef<DeviceSettingsSessionHandle | null>(null);

  // 加载开发板目录
  useEffect(() => {
    let active = true;
    void loadBoardsCatalog().then((raw) => {
      if (!active) return;
      const list = normalizeBoards(raw);
      if (list.length > 0) {
        setBoards(list);
        setBoardId((prev) => (list.some((b) => b.id === prev) ? prev : list[0].id));
      } else {
        setBoards([{ id: "devkit", name: "Espressif ESP32 DevKit", usbFilters: [] }]);
      }
    });
    return () => {
      active = false;
    };
  }, []);

  const closeTuneSession = useCallback(async () => {
    const active = tuneSessionRef.current;
    tuneSessionRef.current = null;
    setTuneConnected(false);
    setTuneDeviceInfo("");
    if (active) {
      await active.close().catch(() => {});
    }
  }, []);

  // 组件卸载时确保释放串口资源
  useEffect(() => {
    return () => {
      const active = tuneSessionRef.current;
      tuneSessionRef.current = null;
      if (active) {
        void active.close().catch(() => {});
      }
    };
  }, []);

  const botSelectOptions = useMemo(
    () => [
      { value: "", label: t("devices.defaultBotInherit") },
      ...(botsData?.bots || []).map((b) => ({
        value: b.bot_id,
        label: b.display_name ? `${b.display_name} (${b.bot_id})` : b.bot_id,
      })),
    ],
    [botsData, t],
  );

  const boardSelectOptions = useMemo(
    () =>
      boards.length > 0
        ? boards.map((b) => ({ value: b.id, label: b.name }))
        : [{ value: "devkit", label: "Espressif ESP32 DevKit" }],
    [boards],
  );

  const onlineCount = useMemo(() => devices.filter((d) => d.online).length, [devices]);

  const formatChannelLabel = (transport: string): string => {
    const key = `devices.channel.${transport}`;
    const translated = t(key);
    return translated === key ? transport || t("common.unknown") : translated;
  };

  // 更新单台硬件设置（默认 Bot / 授权云端 Bot 矩阵 / 免打扰 / 视觉拍照授权）
  const handlePatchDevice = async (
    dev: DeviceItem,
    patch: {
      active_bot_id?: string;
      allowed_bots?: string[] | null;
      allowed_bots_restricted?: boolean;
      dnd_enabled?: boolean;
      camera_authorized?: boolean;
    },
  ) => {
    setUpdatingNodeId(dev.node_id);
    try {
      await api.updateDevice(dev.node_id, patch);
      await refreshAll(true);
      toast.success(t("devices.updated", { name: dev.display_name || dev.node_id }));
    } catch (err) {
      toast.error(
        err instanceof Error
          ? err.message
          : t("common.requestFailed", { error: "" }),
      );
    } finally {
      setUpdatingNodeId(null);
    }
  };

  // 确认解除硬件绑定
  const handleConfirmUnbind = async () => {
    if (!unbindingDevice) return;
    const target = unbindingDevice;
    setUnbindingBusy(true);
    try {
      await api.deleteDevice(target.node_id);
      setUnbindingDevice(null);
      await refreshAll(true);
      toast.success(t("devices.unbound", { name: target.display_name || target.node_id }));
    } catch (err) {
      toast.error(
        err instanceof Error
          ? err.message
          : t("common.requestFailed", { error: "" }),
      );
    } finally {
      setUnbindingBusy(false);
    }
  };

  const appendUsbLog = (tone: StepLogEntry["tone"], text: string) => {
    setUsbLogs((prev) => [...prev, { id: `${Date.now()}-${prev.length}`, tone, text }]);
  };

  // 统一执行当前所选通道的硬件配网动作
  const handleProvisionAction = async () => {
    setProvError("");

    if (provMode === "usb_serial") {
      setUsbLogs([]);
      setUsbBanner(null);

      const serialApi = getWebSerial();
      if (!serialApi) {
        const msg = t("provision.usbNoSerial");
        setUsbBanner({ tone: "error", text: msg });
        toast.error(msg);
        throw new Error(msg);
      }

      if (wifiSsid && !serialProv.validateWifiSsid(wifiSsid)) {
        const msg = t("provision.wifiInvalidSsid");
        setUsbBanner({ tone: "error", text: msg });
        toast.error(msg);
        throw new Error(msg);
      }
      if (wifiPassword && !serialProv.validateWifiPassword(wifiPassword)) {
        const msg = t("provision.wifiInvalidPass");
        setUsbBanner({ tone: "error", text: msg });
        toast.error(msg);
        throw new Error(msg);
      }

      const selectedBoard = boards.find((b) => b.id === boardId);
      const displayName = deviceName.trim() || selectedBoard?.name || "BotBod Device";

      try {
        // 步骤 1：先向中枢铸造专属 bbsdk_ 设备凭据
        appendUsbLog("info", t("provision.usbStep1"));
        const prov = await api.provisionDevice({
          device_name: displayName,
          mode: "usb_serial",
          board_id: boardId || undefined,
          default_bot_id: defaultBotId || undefined,
        });

        const token = prov.sdk_token || prov.access_token || "";
        const hubUrl =
          prov.hub_url ||
          overview?.network?.public_base_url ||
          overview?.network?.lan_url ||
          window.location.origin;

        // 步骤 2：请求浏览器 Web Serial 端口
        appendUsbLog("info", t("provision.usbStep2"));
        let port: unknown;
        try {
          const filters = selectedBoard?.usbFilters || [];
          port = await serialApi.requestPort(filters.length > 0 ? { filters } : {});
        } catch {
          const cancelMsg = t("provision.usbCancelled");
          appendUsbLog("error", cancelMsg);
          setUsbBanner({ tone: "warn", text: cancelMsg });
          toast.info(cancelMsg);
          throw new Error(cancelMsg);
        }

        // 探测设备当前串口状态（失败静默容错）
        const probed = await serialProv
          .probeSerialStatus(port, { timeoutMs: 2500 })
          .catch(() => null);
        if (probed && typeof probed === "object") {
          const probedBoard = typeof probed.board === "string" ? probed.board : "";
          const probedFw = typeof probed.firmware === "string" ? probed.firmware : "";
          const summary = [probedBoard, probedFw].filter(Boolean).join(" · ");
          if (summary) {
            appendUsbLog("ok", t("devices.usbProbed", { summary }));
          }
        }

        const boundDeviceId =
          typeof prov.device_id === "string" && serialProv.validateDeviceId(prov.device_id.trim())
            ? prov.device_id.trim()
            : "";

        // 步骤 3：安全写入 Wi-Fi、中枢地址、设备标识与令牌，并区分真实串口确认与未确认降级
        appendUsbLog("info", t("provision.usbStep3"));
        const provRes = await serialProv.sendProvisioning(port, {
          deviceId: boundDeviceId,
          hubUrl: serialProv.validateHubUrl(hubUrl) ? hubUrl : "",
          token,
          wifiSsid,
          wifiPassword,
          autoConnectWifi: autoConnectWifi && Boolean(wifiSsid),
        });

        setWifiPassword("");
        if (
          provRes &&
          typeof provRes === "object" &&
          provRes.confirmed === false &&
          Array.isArray(provRes.unconfirmedSteps) &&
          provRes.unconfirmedSteps.length > 0
        ) {
          const warnMsg = t("provision.usbUnconfirmed", {
            steps: provRes.unconfirmedSteps.join(", "),
          });
          appendUsbLog("error", warnMsg);
          setUsbBanner({ tone: "warn", text: warnMsg });
          toast.info(warnMsg);
        } else {
          const doneMsg = t("provision.usbDone", { name: displayName });
          appendUsbLog("ok", doneMsg);
          setUsbBanner({ tone: "ok", text: doneMsg });
          toast.success(doneMsg);
        }
        await refreshAll(true);
      } catch (err) {
        const msg = err instanceof Error ? err.message : t("common.requestFailed", { error: "" });
        if (msg !== t("provision.usbCancelled")) {
          appendUsbLog("error", msg);
          setUsbBanner({ tone: "error", text: msg });
          toast.error(msg);
        }
        throw err;
      }
      return;
    }

    if (provMode === "bbp_lite") {
      const cleanId = customDeviceId.trim();
      if (cleanId && !serialProv.validateDeviceId(cleanId)) {
        const msg = t("devices.invalidIdFormat");
        setProvError(msg);
        toast.error(msg);
        throw new Error(msg);
      }
      try {
        const res = await api.provisionDevice({
          device_name: deviceName.trim() || "BBP-Lite Device",
          mode: "bbp_lite",
          device_id: cleanId || undefined,
          default_bot_id: defaultBotId || undefined,
        });
        setBbpLiteResult(res);
        toast.success(t("common.saved"));
        await refreshAll(true);
      } catch (err) {
        const msg = err instanceof Error ? err.message : t("common.requestFailed", { error: "" });
        setProvError(msg);
        toast.error(msg);
        throw err;
      }
      return;
    }

    if (provMode === "ble_companion") {
      try {
        const res = await api.provisionDevice({
          device_name: deviceName.trim() || "BLE Pendant",
          mode: "ble_companion",
          default_bot_id: defaultBotId || undefined,
        });
        setBleResult(res);
        toast.success(t("common.saved"));
        await refreshAll(true);
      } catch (err) {
        const msg = err instanceof Error ? err.message : t("common.requestFailed", { error: "" });
        setProvError(msg);
        toast.error(msg);
        throw err;
      }
      return;
    }

    // wifi_softap 手机热点免插线配网
    const cleanId = customDeviceId.trim();
    if (cleanId && !serialProv.validateDeviceId(cleanId)) {
      const msg = t("devices.invalidIdFormat");
      setProvError(msg);
      toast.error(msg);
      throw new Error(msg);
    }
    try {
      const res = await api.provisionDevice({
        device_name: deviceName.trim() || "BotBod Wi-Fi Device",
        mode: "wifi_softap",
        device_id: cleanId || undefined,
        default_bot_id: defaultBotId || undefined,
      });
      setSoftApResult(res);
      toast.success(t("common.saved"));
      await refreshAll(true);
    } catch (err) {
      const msg = err instanceof Error ? err.message : t("common.requestFailed", { error: "" });
      setProvError(msg);
      toast.error(msg);
      throw err;
    }
  };

  // USB 串口五项基础调参：连接 / 断开
  const handleToggleTuneConnection = async () => {
    setTuneFeedback(null);
    if (tuneSessionRef.current) {
      await closeTuneSession();
      toast.info(t("tune.disconnect"));
      return;
    }
    const serialApi = getWebSerial();
    if (!serialApi) {
      const msg = t("provision.usbNoSerial");
      setTuneFeedback({ tone: "error", text: msg });
      toast.error(msg);
      return;
    }

    let port: unknown;
    try {
      port = await serialApi.requestPort();
    } catch {
      return;
    }

    setTuneConnecting(true);
    try {
      const session = new serialProv.DeviceSettingsSession(port, {
        onDisconnect: () => {
          if (tuneSessionRef.current === session) {
            tuneSessionRef.current = null;
            setTuneConnected(false);
            setTuneDeviceInfo("");
            toast.info(t("tune.disconnect"));
          }
        },
      });
      tuneSessionRef.current = session;
      const status = await session.connect();
      const parsed = extractTuneFromStatus(status);
      setTuneValues(parsed.values);
      setTuneDeviceInfo(parsed.info);
      setTuneConnected(true);
      toast.success(t("tune.connected", { info: parsed.info }));
    } catch (err) {
      await closeTuneSession();
      const msg = err instanceof Error ? err.message : t("common.requestFailed", { error: "" });
      setTuneFeedback({ tone: "error", text: msg });
      toast.error(msg);
    } finally {
      setTuneConnecting(false);
    }
  };

  // USB 串口五项基础调参：依次写入并回读确认
  const handleSaveTuneValues = async () => {
    const session = tuneSessionRef.current;
    if (!session) return;
    setTuneSaving(true);
    setTuneFeedback(null);
    try {
      let latestStatus: Record<string, unknown> | null = null;
      latestStatus = await session.set("brightness", Math.round(tuneValues.brightness));
      latestStatus = await session.set("sleep", Math.round(tuneValues.sleep));
      latestStatus = await session.set("volume", Math.round(tuneValues.volume));
      latestStatus = await session.set("speaker", Boolean(tuneValues.speaker));
      latestStatus = await session.set("mic_gain", Math.round(tuneValues.mic_gain));
      if (latestStatus) {
        const parsed = extractTuneFromStatus(latestStatus);
        setTuneValues(parsed.values);
        setTuneDeviceInfo(parsed.info);
      }
      const okMsg = t("tune.saved");
      setTuneFeedback({ tone: "ok", text: okMsg });
      toast.success(okMsg);
    } catch (err) {
      const msg = err instanceof Error ? err.message : t("common.requestFailed", { error: "" });
      setTuneFeedback({ tone: "error", text: msg });
      toast.error(msg);
    } finally {
      setTuneSaving(false);
    }
  };

  const primaryProvisionLabel =
    provMode === "usb_serial"
      ? t("provision.usbActionBtn")
      : provMode === "bbp_lite"
        ? t("provision.bbpLiteBtn")
        : provMode === "ble_companion"
          ? t("provision.bleBtn")
          : t("provision.softapBtn");

  const primaryPendingLabel =
    provMode === "usb_serial" ? t("provision.usbBusy") : t("common.loading");

  const resolvedBbpWsUrl = useMemo(() => {
    if (!bbpLiteResult) return "";
    if (bbpLiteResult.bbp_lite_ws_url) return bbpLiteResult.bbp_lite_ws_url;
    const base =
      bbpLiteResult.hub_url ||
      overview?.network?.public_base_url ||
      overview?.network?.lan_url ||
      window.location.origin;
    return `${base.replace(/^http/i, "ws").replace(/\/+$/, "")}/ws/bbp-lite/v1`;
  }, [bbpLiteResult, overview]);

  const resolvedSoftApHotspot = useMemo(() => {
    if (!softApResult) return "BotBod-Setup-XXXX";
    const prefix = (softApResult.ap_ssid_prefix || "").trim();
    if (!prefix) return "BotBod-Setup-XXXX";
    return prefix.endsWith("XXXX") ? prefix : `${prefix.replace(/-?$/, "-")}XXXX`;
  }, [softApResult]);

  return (
    <div className="space-y-6">
      <PageHeader
        title={t("devices.title")}
        description={t("devices.subtitle")}
        action={
          <>
            <GlassButton
              size="md"
              material="tinted"
              className="bg-slate-900/5 text-slate-800 dark:bg-white/10 dark:text-slate-100"
              icon={<HugeiconsIcon icon={SlidersHorizontalIcon} />}
              iconPosition="start"
              onClick={() => setTuneOpen(true)}
            >
              {t("devices.serialTuneBtn")}
            </GlassButton>
            <GlassButton
              asChild
              size="md"
              material="clear"
              icon={<HugeiconsIcon icon={FlashIcon} />}
              iconPosition="start"
            >
              <a href="./flasher">{t("devices.flasherBtn")}</a>
            </GlassButton>
          </>
        }
      />

      {/* 已绑定硬件列表面板 */}
      <SurfacePanel>
        <SectionHeading
          title={t("devices.boundListTitle")}
          trailing={
            <StatusDotLabel
              tone={onlineCount > 0 ? "ok" : "neutral"}
              label={t("top.devicesOnline", { online: onlineCount, total: devices.length })}
            />
          }
        />

        {devices.length === 0 ? (
          <div className="flex flex-col items-center justify-center rounded-2xl border border-dashed border-slate-900/12 bg-white/40 px-6 py-12 text-center dark:border-white/12 dark:bg-white/[0.02]">
            <div className="mb-3 flex size-12 items-center justify-center rounded-2xl bg-sky-500/10 text-sky-600 dark:bg-sky-400/15 dark:text-sky-400">
              <HugeiconsIcon icon={CpuIcon} className="size-6" />
            </div>
            <h3 className="text-base font-semibold text-slate-900 dark:text-slate-100">
              {t("devices.emptyTitle")}
            </h3>
            <p className="mt-1.5 max-w-lg text-sm leading-relaxed text-slate-600 dark:text-slate-400">
              {t("devices.emptyDesc")}
            </p>
          </div>
        ) : (
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            {devices.map((dev) => {
              const isBusy = updatingNodeId === dev.node_id;
              const statusTone = dev.online
                ? "ok"
                : dev.pending_activation
                  ? "warn"
                  : "neutral";
              const statusLabel = dev.online
                ? t("common.online")
                : dev.pending_activation
                  ? t("common.pendingActivation")
                  : t("common.offline");

              return (
                <article
                  key={dev.node_id}
                  className="flex flex-col justify-between gap-4 rounded-2xl border border-slate-900/[0.08] bg-white/60 p-5 transition-colors dark:border-white/[0.09] dark:bg-white/[0.03]"
                >
                  <div className="flex items-start justify-between gap-3">
                    <div className="min-w-0 space-y-1.5">
                      <div className="flex flex-wrap items-center gap-2.5">
                        <h3 className="truncate text-base font-semibold text-slate-900 dark:text-slate-50">
                          {dev.display_name || dev.node_id}
                        </h3>
                        <StatusDotLabel tone={statusTone} label={statusLabel} />
                      </div>
                      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-slate-500 dark:text-slate-400">
                        <code className="rounded-md bg-slate-900/[0.05] px-1.5 py-0.5 font-mono text-[12px] text-slate-700 dark:bg-white/[0.08] dark:text-slate-300">
                          {dev.node_id}
                        </code>
                        <span>{formatChannelLabel(dev.transport)}</span>
                        {!dev.pending_activation && dev.firmware_version ? (
                          <span>
                            {t("devices.firmware")}:{" "}
                            <span className="font-mono text-slate-700 dark:text-slate-300">
                              {dev.firmware_version}
                            </span>
                          </span>
                        ) : null}
                        {dev.battery_pct !== null && dev.battery_pct !== undefined ? (
                          <span className="tabular-nums">
                            {t("devices.battery")}: {dev.battery_pct}%
                          </span>
                        ) : null}
                        {dev.last_seen_ms ? (
                          <span className="tabular-nums">{formatTimeMs(dev.last_seen_ms)}</span>
                        ) : null}
                      </div>
                    </div>

                    <div className="flex shrink-0 items-center gap-2">
                      <GlassButton
                        size="sm"
                        material="tinted"
                        className="shrink-0 bg-amber-500/12 text-amber-700 dark:bg-amber-400/15 dark:text-amber-300"
                        icon={<HugeiconsIcon icon={SparklesIcon} />}
                        iconPosition="start"
                        onClick={() => setWardrobeNodeId(dev.node_id)}
                      >
                        {t("devices.liveWardrobeBtn")}
                      </GlassButton>
                      <GlassButton
                        size="sm"
                        material="tinted"
                        className="shrink-0 bg-rose-500/10 text-rose-600 dark:bg-rose-500/15 dark:text-rose-300"
                        icon={<HugeiconsIcon icon={Delete02Icon} />}
                        iconPosition="start"
                        onClick={() => setUnbindingDevice(dev)}
                      >
                        {t("devices.unbindBtn")}
                      </GlassButton>
                    </div>
                  </div>

                  <div className="space-y-3 border-t border-slate-900/[0.06] pt-4 dark:border-white/[0.07]">
                    {(() => {
                      const restricted =
                        Boolean(dev.allowed_bots_restricted) ||
                        (Array.isArray(dev.allowed_bots) && dev.allowed_bots.length > 0);
                      const allowedSet = new Set(
                        Array.isArray(dev.allowed_bots) ? dev.allowed_bots : [],
                      );
                      const permittedBots = (botsData?.bots || []).filter(
                        (b) => !restricted || allowedSet.has(b.bot_id),
                      );
                      const deviceBotOptions = restricted
                        ? permittedBots.length > 0
                          ? permittedBots.map((b) => ({
                              value: b.bot_id,
                              label: b.display_name ? `${b.display_name} (${b.bot_id})` : b.bot_id,
                            }))
                          : [{ value: "", label: t("devices.allowedBotsNone") }]
                        : botSelectOptions;
                      return (
                        <GlassSelect
                          label={t("devices.defaultBot")}
                          className="w-full"
                          disabled={isBusy || (restricted && permittedBots.length === 0)}
                          value={dev.active_bot_id || ""}
                          onValueChange={(next) => {
                            const nextVal = next ?? "";
                            if (!nextVal || nextVal === (dev.active_bot_id || "")) return;
                            void handlePatchDevice(dev, { active_bot_id: nextVal });
                          }}
                          options={deviceBotOptions}
                        />
                      );
                    })()}

                    {/* 设备 × 云端 Bot 授权矩阵：支持白名单限制、单 Bot 撤权或恢复全部不限制 */}
                    {(botsData?.bots?.length ?? 0) > 0 && !dev.pending_activation && (
                      <div className="rounded-2xl border border-slate-900/[0.06] bg-white/50 px-4 py-3 dark:border-white/[0.07] dark:bg-white/[0.02]">
                        <div className="mb-2 flex items-center justify-between gap-2">
                          <span className="text-xs font-medium text-slate-600 dark:text-slate-300">
                            {t("devices.allowedBots")}
                          </span>
                          <button
                            type="button"
                            disabled={isBusy}
                            onClick={() =>
                              void handlePatchDevice(dev, {
                                allowed_bots: [],
                                allowed_bots_restricted: false,
                              })
                            }
                            className={cn(
                              "cursor-pointer rounded-full px-2 py-0.5 text-[11px] font-medium transition-colors",
                              !dev.allowed_bots_restricted &&
                                (!dev.allowed_bots || dev.allowed_bots.length === 0)
                                ? "bg-sky-500/15 text-sky-700 dark:bg-sky-400/20 dark:text-sky-300"
                                : "bg-slate-900/[0.05] text-slate-500 hover:text-slate-900 dark:bg-white/10 dark:text-slate-400 dark:hover:text-white",
                            )}
                          >
                            {t("devices.allowedBotsAll")}
                          </button>
                        </div>
                        <div className="flex flex-wrap gap-1.5">
                          {(botsData?.bots || []).map((botItem) => {
                            const restricted =
                              Boolean(dev.allowed_bots_restricted) ||
                              (Array.isArray(dev.allowed_bots) && dev.allowed_bots.length > 0);
                            const currentAllowed = Array.isArray(dev.allowed_bots)
                              ? dev.allowed_bots
                              : [];
                            const isAllowed = !restricted || currentAllowed.includes(botItem.bot_id);
                            return (
                              <button
                                key={botItem.bot_id}
                                type="button"
                                disabled={isBusy}
                                onClick={() => {
                                  const allIds = (botsData?.bots || []).map((x) => x.bot_id);
                                  const base = restricted ? currentAllowed : allIds;
                                  const nextAllowed = isAllowed
                                    ? base.filter((id) => id !== botItem.bot_id)
                                    : Array.from(new Set([...base, botItem.bot_id]));
                                  void handlePatchDevice(dev, {
                                    allowed_bots: nextAllowed,
                                    allowed_bots_restricted: true,
                                  });
                                }}
                                className={cn(
                                  "cursor-pointer rounded-full border px-2.5 py-1 text-xs font-medium transition-all",
                                  isAllowed
                                    ? "border-emerald-500/35 bg-emerald-500/12 text-emerald-700 dark:border-emerald-400/35 dark:bg-emerald-400/15 dark:text-emerald-300"
                                    : "border-slate-900/10 bg-transparent text-slate-400 line-through dark:border-white/10 dark:text-slate-500",
                                )}
                              >
                                {botItem.display_name || botItem.bot_id}
                              </button>
                            );
                          })}
                        </div>
                        {dev.allowed_bots_restricted &&
                          (!dev.allowed_bots || dev.allowed_bots.length === 0) && (
                            <p className="mt-1.5 text-[11px] text-rose-600 dark:text-rose-400">
                              {t("devices.allowedBotsNone")}
                            </p>
                          )}
                      </div>
                    )}

                    <div className="rounded-2xl border border-slate-900/[0.06] bg-white/50 px-4 dark:border-white/[0.07] dark:bg-white/[0.02]">
                      <SettingRow label={t("devices.dndSwitch")} className="py-3">
                        <Switch
                          checked={Boolean(dev.dnd_enabled)}
                          disabled={isBusy}
                          onChange={(next) =>
                            void handlePatchDevice(dev, { dnd_enabled: next })
                          }
                          label=""
                          size="sm"
                          color="#0284c7"
                        />
                      </SettingRow>
                      <SettingRow label={t("devices.cameraAuth")} className="py-3">
                        <Switch
                          checked={Boolean(dev.camera_authorized)}
                          disabled={isBusy}
                          onChange={(next) =>
                            void handlePatchDevice(dev, { camera_authorized: next })
                          }
                          label=""
                          size="sm"
                          color="#0284c7"
                        />
                      </SettingRow>
                    </div>
                  </div>
                </article>
              );
            })}
          </div>
        )}
      </SurfacePanel>

      {/* 添加新硬件 / 四通道配网面板 */}
      <SurfacePanel>
        <SectionHeading title={t("provision.title")} description={t("provision.subtitle")} />

        <div className="mb-6 overflow-x-auto pb-1">
          <GlassTabs<ProvisionMode>
            aria-label={t("provision.title")}
            size="md"
            value={provMode}
            onValueChange={(next) => {
              setProvMode(next);
              setProvError("");
            }}
            options={[
              {
                value: "usb_serial",
                label: t("provision.tab.usb"),
                icon: <HugeiconsIcon icon={UsbIcon} />,
              },
              {
                value: "bbp_lite",
                label: t("provision.tab.bbpLite"),
                icon: <HugeiconsIcon icon={Link01Icon} />,
              },
              {
                value: "ble_companion",
                label: t("provision.tab.ble"),
                icon: <HugeiconsIcon icon={BluetoothIcon} />,
              },
              {
                value: "wifi_softap",
                label: t("provision.tab.softap"),
                icon: <HugeiconsIcon icon={Wifi01Icon} />,
              },
            ]}
          />
        </div>

        <div className="space-y-5">
          {/* 公共输入行：与 48px GlassSelect 保持严格等高对齐 */}
          <div className="grid grid-cols-1 items-end gap-4 md:grid-cols-2">
            <div className="flex flex-col gap-2">
              <label
                htmlFor="prov-device-name"
                className="text-sm font-medium text-neutral-900 dark:text-white"
              >
                {t("provision.nameLabel")}
              </label>
              <GlassInput
                id="prov-device-name"
                size="lg"
                className="w-full"
                value={deviceName}
                onValueChange={setDeviceName}
                placeholder={t("provision.namePlaceholder")}
                clearLabel={t("common.clear")}
              />
            </div>

            <GlassSelect
              label={t("provision.botLabel")}
              className="w-full"
              value={defaultBotId}
              onValueChange={(next) => setDefaultBotId(next ?? "")}
              options={botSelectOptions}
            />
          </div>

          {/* 通道 1：USB-C 插线四合一 */}
          {provMode === "usb_serial" ? (
            <div className="space-y-5">
              <div className="grid grid-cols-1 items-end gap-4 md:grid-cols-3">
                <GlassSelect
                  label={t("provision.boardLabel")}
                  className="w-full"
                  value={boardId}
                  onValueChange={(next) => setBoardId(next ?? "devkit")}
                  options={boardSelectOptions}
                />

                <div className="flex flex-col gap-2">
                  <label
                    htmlFor="prov-wifi-ssid"
                    className="text-sm font-medium text-neutral-900 dark:text-white"
                  >
                    {t("provision.wifiSsidLabel")}
                  </label>
                  <GlassInput
                    id="prov-wifi-ssid"
                    size="lg"
                    className="w-full"
                    autoComplete="off"
                    value={wifiSsid}
                    onValueChange={setWifiSsid}
                    placeholder={t("provision.wifiSsidPlaceholder")}
                    clearLabel={t("common.clear")}
                  />
                </div>

                <div className="flex flex-col gap-2">
                  <label
                    htmlFor="prov-wifi-pass"
                    className="text-sm font-medium text-neutral-900 dark:text-white"
                  >
                    {t("provision.wifiPassLabel")}
                  </label>
                  <GlassInput
                    id="prov-wifi-pass"
                    size="lg"
                    type="password"
                    className="w-full"
                    autoComplete="off"
                    value={wifiPassword}
                    onValueChange={setWifiPassword}
                    placeholder={t("provision.wifiPassPlaceholder")}
                    clearLabel={t("common.clear")}
                  />
                </div>
              </div>

              <div className="rounded-2xl border border-slate-900/[0.06] bg-white/50 px-4 dark:border-white/[0.07] dark:bg-white/[0.02]">
                <SettingRow label={t("provision.autoConnectLabel")}>
                  <Switch
                    checked={autoConnectWifi}
                    onChange={setAutoConnectWifi}
                    label=""
                    size="sm"
                    color="#0284c7"
                  />
                </SettingRow>
              </div>
            </div>
          ) : null}

          {/* 通道 2：BBP-Lite 轻量板直连 */}
          {provMode === "bbp_lite" ? (
            <div className="space-y-4">
              <p className="text-sm leading-relaxed text-slate-600 dark:text-slate-400">
                {t("provision.bbpLiteDesc")}
              </p>
              <div className="flex max-w-xl flex-col gap-2">
                <label
                  htmlFor="prov-bbp-device-id"
                  className="text-sm font-medium text-neutral-900 dark:text-white"
                >
                  {t("provision.bbpLiteDeviceIdLabel")}
                </label>
                <GlassInput
                  id="prov-bbp-device-id"
                  size="lg"
                  className="w-full"
                  inputClassName="font-mono"
                  value={customDeviceId}
                  onValueChange={setCustomDeviceId}
                  placeholder={t("provision.bbpLiteDeviceIdPlaceholder")}
                  clearLabel={t("common.clear")}
                />
              </div>
            </div>
          ) : null}

          {/* 通道 3：户外蓝牙挂件 */}
          {provMode === "ble_companion" ? (
            <p className="text-sm leading-relaxed text-slate-600 dark:text-slate-400">
              {t("provision.bleDesc")}
            </p>
          ) : null}

          {/* 通道 4：手机热点免插线配网 SoftAP */}
          {provMode === "wifi_softap" ? (
            <div className="space-y-4">
              <p className="text-sm leading-relaxed text-slate-600 dark:text-slate-400">
                {t("provision.softapDesc")}
              </p>
              <div className="flex max-w-xl flex-col gap-2">
                <label
                  htmlFor="prov-softap-device-id"
                  className="text-sm font-medium text-neutral-900 dark:text-white"
                >
                  {t("provision.bbpLiteDeviceIdLabel")}
                </label>
                <GlassInput
                  id="prov-softap-device-id"
                  size="lg"
                  className="w-full"
                  inputClassName="font-mono"
                  value={customDeviceId}
                  onValueChange={setCustomDeviceId}
                  placeholder={t("provision.bbpLiteDeviceIdPlaceholder")}
                  clearLabel={t("common.clear")}
                />
              </div>
            </div>
          ) : null}

          {/* 全页唯一主动作按钮 */}
          <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
            <GlassActionButton
              key={provMode}
              size="md"
              material="tinted"
              className="bg-slate-900 text-white dark:bg-sky-500 dark:text-white"
              pendingLabel={primaryPendingLabel}
              successLabel={t("common.saved")}
              errorLabel={t("common.retry")}
              resetAfter={2200}
              onAction={handleProvisionAction}
            >
              {primaryProvisionLabel}
            </GlassActionButton>

            {provMode === "usb_serial" ? (
              <p className="max-w-xl text-xs leading-relaxed text-slate-500 dark:text-slate-400">
                {t("provision.usbFooterHint")}
              </p>
            ) : null}
          </div>

          {provError ? (
            <div className="flex items-start gap-2.5 rounded-2xl border border-rose-500/25 bg-rose-500/8 px-4 py-3 text-sm text-rose-700 dark:text-rose-300">
              <HugeiconsIcon icon={Alert02Icon} className="mt-0.5 size-4 shrink-0" />
              <span>{provError}</span>
            </div>
          ) : null}

          {/* USB-C 分步进度日志与结果回显 */}
          {provMode === "usb_serial" && (usbLogs.length > 0 || usbBanner) ? (
            <div className="space-y-3 rounded-2xl border border-slate-900/[0.08] bg-slate-950/[0.03] p-4 dark:border-white/[0.08] dark:bg-black/25">
              {usbLogs.length > 0 ? (
                <ul className="space-y-2 text-sm">
                  {usbLogs.map((entry) => (
                    <li key={entry.id} className="flex items-start gap-2.5">
                      <span className="mt-0.5 shrink-0">
                        {entry.tone === "ok" ? (
                          <HugeiconsIcon
                            icon={CheckmarkCircle02Icon}
                            className="size-4 text-emerald-500"
                          />
                        ) : entry.tone === "error" ? (
                          <HugeiconsIcon icon={Alert02Icon} className="size-4 text-rose-500" />
                        ) : (
                          <span className="mt-1.5 block size-2 rounded-full bg-sky-500" />
                        )}
                      </span>
                      <span className="text-slate-700 dark:text-slate-200">{entry.text}</span>
                    </li>
                  ))}
                </ul>
              ) : null}

              {usbBanner ? (
                <div
                  className={
                    usbBanner.tone === "ok"
                      ? "rounded-xl bg-emerald-500/10 px-3.5 py-2.5 text-sm font-medium text-emerald-700 dark:text-emerald-300"
                      : usbBanner.tone === "warn"
                        ? "rounded-xl bg-amber-500/10 px-3.5 py-2.5 text-sm font-medium text-amber-700 dark:text-amber-300"
                        : "rounded-xl bg-rose-500/10 px-3.5 py-2.5 text-sm font-medium text-rose-700 dark:text-rose-300"
                  }
                >
                  {usbBanner.text}
                </div>
              ) : null}
            </div>
          ) : null}

          {/* BBP-Lite 凭据回显 */}
          {provMode === "bbp_lite" && bbpLiteResult ? (
            <GlassCard className="space-y-4 p-5" blur={6}>
              <CopyableBlock
                label={t("provision.bbpLiteWsLabel")}
                value={resolvedBbpWsUrl}
                copyTextLabel={t("common.copy")}
                copiedLabel={t("common.copied")}
              />
              <CopyableBlock
                label={t("provision.bbpLiteBoundIdLabel")}
                value={bbpLiteResult.device_id || ""}
                copyTextLabel={t("common.copy")}
                copiedLabel={t("common.copied")}
              />
              <CopyableBlock
                label={t("provision.bbpLiteTokenLabel")}
                value={
                  bbpLiteResult.bbp_lite_token ||
                  bbpLiteResult.sdk_token ||
                  bbpLiteResult.access_token ||
                  ""
                }
                copyTextLabel={t("common.copy")}
                copiedLabel={t("common.copied")}
              />
              <p className="text-sm leading-relaxed text-slate-600 dark:text-slate-300">
                {t("provision.bbpLiteSteps")}
              </p>
            </GlassCard>
          ) : null}

          {/* 户外蓝牙挂件配对码与载荷回显 */}
          {provMode === "ble_companion" && bleResult ? (
            <GlassCard className="space-y-4 p-5" blur={6}>
              <div className="flex flex-col items-start justify-between gap-3 rounded-2xl border border-slate-900/[0.08] bg-white/60 px-5 py-4 sm:flex-row sm:items-center dark:border-white/[0.09] dark:bg-white/[0.04]">
                <div className="space-y-1">
                  <div className="text-xs font-medium text-slate-500 dark:text-slate-400">
                    {t("provision.bleCodeLabel")}
                  </div>
                  <div className="font-mono text-3xl font-bold tracking-[0.22em] text-slate-900 tabular-nums dark:text-white">
                    {bleResult.pairing_code ||
                      (bleResult.sdk_token ? bleResult.sdk_token.slice(-6).toUpperCase() : "000000")}
                  </div>
                </div>
                <StatusDotLabel tone="info" label={bleResult.device_id} />
              </div>

              <CopyableBlock
                label={t("provision.bleQrLabel")}
                multiline
                value={
                  bleResult.ble_pairing_qr_payload ||
                  JSON.stringify({
                    v: 1,
                    hub_url:
                      bleResult.hub_url ||
                      overview?.network?.public_base_url ||
                      window.location.origin,
                    device_id: bleResult.device_id,
                    pair_token: bleResult.sdk_token || bleResult.pairing_code || "",
                  })
                }
                copyTextLabel={t("common.copy")}
                copiedLabel={t("common.copied")}
              />

              <div className="space-y-1.5 rounded-2xl border border-slate-900/[0.07] bg-slate-950/[0.03] px-4 py-3 text-sm text-slate-700 dark:border-white/[0.08] dark:bg-black/25 dark:text-slate-300">
                <div className="font-semibold text-slate-900 dark:text-slate-100">
                  {t("provision.bleStepsTitle")}
                </div>
                <div>{t("provision.bleStep1")}</div>
                <div>{t("provision.bleStep2")}</div>
                <div>{t("provision.bleStep3")}</div>
              </div>
            </GlassCard>
          ) : null}

          {/* SoftAP 手机热点免插线配网凭据回显 */}
          {provMode === "wifi_softap" && softApResult ? (
            <GlassCard className="space-y-4 p-5" blur={6}>
              <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                <CopyableBlock
                  label={t("provision.softapHotspotLabel")}
                  value={resolvedSoftApHotspot}
                  copyTextLabel={t("common.copy")}
                  copiedLabel={t("common.copied")}
                />
                <CopyableBlock
                  label={t("provision.softapPortalLabel")}
                  value={softApResult.portal_url || "http://192.168.4.1"}
                  copyTextLabel={t("common.copy")}
                  copiedLabel={t("common.copied")}
                />
              </div>

              <CopyableBlock
                label={t("provision.softapMdnsLabel")}
                value={softApResult.mdns_url || overview?.network?.mdns_url || "auto"}
                copyTextLabel={t("common.copy")}
                copiedLabel={t("common.copied")}
              />

              <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                <CopyableBlock
                  label={t("provision.softapDeviceIdLabel")}
                  value={softApResult.device_id || ""}
                  copyTextLabel={t("common.copy")}
                  copiedLabel={t("common.copied")}
                />
                <CopyableBlock
                  label={t("provision.softapTokenLabel")}
                  value={softApResult.sdk_token || softApResult.access_token || ""}
                  copyTextLabel={t("common.copy")}
                  copiedLabel={t("common.copied")}
                />
              </div>

              <div className="space-y-1.5 rounded-2xl border border-slate-900/[0.07] bg-slate-950/[0.03] px-4 py-3 text-sm text-slate-700 dark:border-white/[0.08] dark:bg-black/25 dark:text-slate-300">
                <div className="font-semibold text-slate-900 dark:text-slate-100">
                  {t("provision.softapStepsTitle")}
                </div>
                <div>{t("provision.softapStep1")}</div>
                <div>{t("provision.softapStep2")}</div>
                <div>{t("provision.softapStep3")}</div>
              </div>
            </GlassCard>
          ) : null}
        </div>
      </SurfacePanel>

      {/* USB 串口五项基础调参对话框 */}
      <GlassDialog
        open={tuneOpen}
        onOpenChange={(open) => {
          setTuneOpen(open);
          if (!open) {
            setTuneFeedback(null);
            void closeTuneSession();
          }
        }}
      >
        <GlassDialogContent className="w-[min(560px,94vw)] max-w-none p-6">
          <div className="flex max-h-[calc(100dvh-6rem)] flex-col gap-4">
            <div className="space-y-1.5">
              <GlassDialogTitle className="text-left text-lg">{t("tune.title")}</GlassDialogTitle>
              <GlassDialogDescription className="text-left">
                {t("tune.desc")}
              </GlassDialogDescription>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-3">
              <GlassButton
                size="md"
                material="tinted"
                className="bg-slate-900/5 text-slate-800 dark:bg-white/10 dark:text-slate-100"
                icon={<HugeiconsIcon icon={UsbIcon} />}
                iconPosition="start"
                disabled={tuneConnecting}
                onClick={() => void handleToggleTuneConnection()}
              >
                {tuneConnecting
                  ? t("common.loading")
                  : tuneConnected
                    ? t("tune.disconnect")
                    : t("tune.connect")}
              </GlassButton>

              {tuneConnected ? (
                <StatusDotLabel
                  tone="ok"
                  label={t("tune.connected", { info: tuneDeviceInfo })}
                />
              ) : null}
            </div>

            <div className="bb-scroll min-h-0 flex-1 space-y-4 overflow-y-auto pr-1">
              {tuneConnected ? (
                <div className="space-y-4 rounded-2xl border border-slate-900/[0.08] bg-white/55 p-4 dark:border-white/[0.09] dark:bg-white/[0.03]">
                  <RangeSlider
                    label={t("tune.brightness")}
                    min={10}
                    max={100}
                    step={1}
                    showValue
                    color="#0284c7"
                    value={tuneValues.brightness}
                    onChange={(val) =>
                      setTuneValues((prev) => ({ ...prev, brightness: Math.round(val) }))
                    }
                  />

                  <RangeSlider
                    label={t("tune.sleep")}
                    min={0}
                    max={3600}
                    step={1}
                    showValue
                    color="#0284c7"
                    value={tuneValues.sleep}
                    onChange={(val) =>
                      setTuneValues((prev) => ({ ...prev, sleep: Math.round(val) }))
                    }
                  />

                  <RangeSlider
                    label={t("tune.volume")}
                    min={0}
                    max={100}
                    step={1}
                    showValue
                    color="#0284c7"
                    value={tuneValues.volume}
                    onChange={(val) =>
                      setTuneValues((prev) => ({ ...prev, volume: Math.round(val) }))
                    }
                  />

                  <div className="rounded-xl border border-slate-900/[0.06] bg-white/50 px-3.5 dark:border-white/[0.07] dark:bg-white/[0.02]">
                    <SettingRow label={t("tune.speaker")} className="py-2.5">
                      <Switch
                        checked={tuneValues.speaker}
                        onChange={(next) =>
                          setTuneValues((prev) => ({ ...prev, speaker: next }))
                        }
                        label=""
                        size="sm"
                        color="#0284c7"
                      />
                    </SettingRow>
                  </div>

                  <RangeSlider
                    label={t("tune.micGain")}
                    min={0}
                    max={36}
                    step={1}
                    showValue
                    color="#0284c7"
                    value={tuneValues.mic_gain}
                    onChange={(val) =>
                      setTuneValues((prev) => ({ ...prev, mic_gain: Math.round(val) }))
                    }
                  />
                </div>
              ) : (
                <div className="rounded-2xl border border-dashed border-slate-900/12 bg-white/40 px-4 py-8 text-center text-sm text-slate-600 dark:border-white/12 dark:bg-white/[0.02] dark:text-slate-400">
                  {t("tune.connect")}
                </div>
              )}

              {tuneFeedback ? (
                <div
                  className={
                    tuneFeedback.tone === "ok"
                      ? "flex items-center gap-2 rounded-2xl bg-emerald-500/10 px-4 py-3 text-sm font-medium text-emerald-700 dark:text-emerald-300"
                      : "flex items-center gap-2 rounded-2xl bg-rose-500/10 px-4 py-3 text-sm font-medium text-rose-700 dark:text-rose-300"
                  }
                >
                  <HugeiconsIcon
                    icon={tuneFeedback.tone === "ok" ? CheckmarkCircle02Icon : Alert02Icon}
                    className="size-4 shrink-0"
                  />
                  <span>{tuneFeedback.text}</span>
                </div>
              ) : null}
            </div>

            <GlassDialogFooter>
              <GlassDialogClose variant="quiet">{t("common.close")}</GlassDialogClose>
              {tuneConnected ? (
                <GlassButton
                  size="lg"
                  material="tinted"
                  className="bg-slate-900 text-white dark:bg-sky-500 dark:text-white"
                  disabled={tuneSaving}
                  onClick={() => void handleSaveTuneValues()}
                >
                  {tuneSaving ? t("common.saving") : t("tune.save")}
                </GlassButton>
              ) : null}
            </GlassDialogFooter>
          </div>
        </GlassDialogContent>
      </GlassDialog>

      {/* 实时变装衣橱组合预览与一键下发弹窗 */}
      <WardrobeModal
        api={api}
        device={wardrobeDevice}
        onClose={() => setWardrobeNodeId(null)}
      />

      {/* 解除硬件绑定二次确认弹窗 */}
      <GlassDialog
        alert
        open={Boolean(unbindingDevice)}
        onOpenChange={(open) => {
          if (!open && !unbindingBusy) setUnbindingDevice(null);
        }}
      >
        <GlassDialogContent>
          <GlassDialogTitle>{t("devices.unbindBtn")}</GlassDialogTitle>
          <GlassDialogDescription>
            {unbindingDevice
              ? t("devices.unbindConfirm", {
                  name: unbindingDevice.display_name || unbindingDevice.node_id,
                })
              : ""}
          </GlassDialogDescription>
          <GlassDialogFooter>
            <GlassDialogClose variant="quiet" disabled={unbindingBusy}>
              {t("common.cancel")}
            </GlassDialogClose>
            <GlassDialogClose
              variant="destructive"
              disabled={unbindingBusy}
              onClick={() => void handleConfirmUnbind()}
            >
              {t("devices.unbindBtn")}
            </GlassDialogClose>
          </GlassDialogFooter>
        </GlassDialogContent>
      </GlassDialog>
    </div>
  );
}
