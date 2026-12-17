import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { toast } from "@/components/liquid-glass/glass-toast";
import {
  createConsoleApi,
  createConsoleStream,
  i18n,
  type AuditEntryItem,
  type BootstrapStatus,
  type BotsResponse,
  type ConsoleApiClient,
  type ConsoleLang,
  type ConsolePage,
  type DeviceItem,
  type DiagnosticsResponse,
  type MediaConfigView,
  type OverviewData,
  type SecurityPolicyData,
  type StreamEventItem,
  type TunnelStatusData,
} from "@/lib/consoleBridge";

export type ThemeMode = "light" | "dark";

interface ConsoleStoreValue {
  api: ConsoleApiClient;
  lang: ConsoleLang;
  setLang: (next: ConsoleLang) => void;
  t: (key: string, params?: Record<string, unknown>) => string;
  theme: ThemeMode;
  toggleTheme: () => void;
  booting: boolean;
  bootError: string;
  bootstrap: BootstrapStatus | null;
  page: ConsolePage;
  setPage: (p: ConsolePage) => void;
  overview: OverviewData | null;
  tunnel: TunnelStatusData | null;
  botsData: BotsResponse | null;
  devices: DeviceItem[];
  media: MediaConfigView | null;
  security: SecurityPolicyData | null;
  auditEntries: AuditEntryItem[];
  streamEvents: StreamEventItem[];
  streamState: string;
  diagnostics: DiagnosticsResponse | null;
  refreshing: boolean;
  refreshAll: (silent?: boolean) => Promise<void>;
  refreshAudit: (filters?: {
    bot_id?: string;
    node_id?: string;
    final?: string;
    limit?: number;
  }) => Promise<void>;
  runDiagnostics: () => Promise<DiagnosticsResponse | null>;
  onAuthComplete: () => Promise<void>;
  logout: () => Promise<void>;
}

const ConsoleContext = createContext<ConsoleStoreValue | null>(null);

const THEME_STORAGE_KEY = "botbod-console-theme";

function detectInitialTheme(): ThemeMode {
  if (typeof window === "undefined") return "light";
  try {
    const saved = window.localStorage.getItem(THEME_STORAGE_KEY);
    if (saved === "light" || saved === "dark") return saved;
  } catch {
    // 忽略存储异常
  }
  return window.matchMedia?.("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

export function ConsoleProvider({ children }: { children: ReactNode }) {
  const [lang, setLangState] = useState<ConsoleLang>(() => i18n.init());
  const [theme, setTheme] = useState<ThemeMode>(detectInitialTheme);
  const [booting, setBooting] = useState(true);
  const [bootError, setBootError] = useState("");
  const [bootstrap, setBootstrap] = useState<BootstrapStatus | null>(null);
  const [page, setPage] = useState<ConsolePage>("bots");

  const [overview, setOverview] = useState<OverviewData | null>(null);
  const [tunnel, setTunnel] = useState<TunnelStatusData | null>(null);
  const [botsData, setBotsData] = useState<BotsResponse | null>(null);
  const [devices, setDevices] = useState<DeviceItem[]>([]);
  const [media, setMedia] = useState<MediaConfigView | null>(null);
  const [security, setSecurity] = useState<SecurityPolicyData | null>(null);
  const [auditEntries, setAuditEntries] = useState<AuditEntryItem[]>([]);
  const [streamEvents, setStreamEvents] = useState<StreamEventItem[]>([]);
  const [streamState, setStreamState] = useState("disconnected");
  const [diagnostics, setDiagnostics] = useState<DiagnosticsResponse | null>(null);
  const [refreshing, setRefreshing] = useState(false);

  const streamRef = useRef<ReturnType<typeof createConsoleStream> | null>(null);
  const authenticatedRef = useRef(false);

  useEffect(() => {
    authenticatedRef.current = Boolean(bootstrap?.initialized && bootstrap?.authenticated);
  }, [bootstrap?.initialized, bootstrap?.authenticated]);

  useEffect(() => {
    document.documentElement.classList.toggle("dark", theme === "dark");
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, theme);
    } catch {
      // 忽略存储受限
    }
  }, [theme]);

  useEffect(() => {
    document.documentElement.lang = lang;
    document.title = i18n.tr("app.title");
  }, [lang]);

  const toggleTheme = useCallback(() => {
    setTheme((prev) => (prev === "dark" ? "light" : "dark"));
  }, []);

  const t = useCallback(
    (key: string, params?: Record<string, unknown>) => {
      void lang;
      return i18n.tr(key, params);
    },
    [lang],
  );

  const api = useMemo(
    () =>
      createConsoleApi({
        onUnauthorized: () => {
          streamRef.current?.disconnect();
          setBootstrap((prev) => (prev ? { ...prev, authenticated: false } : prev));
        },
      }),
    [],
  );

  const refreshAudit = useCallback(
    async (filters?: { bot_id?: string; node_id?: string; final?: string; limit?: number }) => {
      try {
        const res = await api.getSecurityAudit({ limit: 50, ...filters });
        setAuditEntries(Array.isArray(res.entries) ? res.entries : []);
      } catch {
        // 静默跳过权限未就绪
      }
    },
    [api],
  );

  const refreshAll = useCallback(
    async (silent = false) => {
      if (!silent) setRefreshing(true);
      try {
        // 使用 Promise.allSettled 独立刷新各面板模块，单模块异常绝不阻塞其他模块数据更新
        const [ovRes, tunRes, botsRes, devsRes, medRes, secRes, audRes, histRes] =
          await Promise.allSettled([
            api.getOverview(),
            api.getTunnelStatus(),
            api.getBots(),
            api.getDevices(),
            api.getMedia(),
            api.getSecurityPolicy(),
            api.getSecurityAudit({ limit: 50 }),
            api.getStreamHistory({ limit: 80 }),
          ]);
        const errors: string[] = [];
        if (ovRes.status === "fulfilled") {
          setOverview(ovRes.value);
        } else {
          errors.push(ovRes.reason instanceof Error ? ovRes.reason.message : String(ovRes.reason));
        }
        if (tunRes.status === "fulfilled") {
          setTunnel(tunRes.value);
        } else {
          errors.push(tunRes.reason instanceof Error ? tunRes.reason.message : String(tunRes.reason));
        }
        if (botsRes.status === "fulfilled") {
          setBotsData(botsRes.value);
        } else {
          errors.push(botsRes.reason instanceof Error ? botsRes.reason.message : String(botsRes.reason));
        }
        if (devsRes.status === "fulfilled") {
          setDevices(Array.isArray(devsRes.value.devices) ? devsRes.value.devices : []);
        } else {
          errors.push(devsRes.reason instanceof Error ? devsRes.reason.message : String(devsRes.reason));
        }
        if (medRes.status === "fulfilled") {
          setMedia(medRes.value);
        } else {
          errors.push(medRes.reason instanceof Error ? medRes.reason.message : String(medRes.reason));
        }
        if (secRes.status === "fulfilled") {
          setSecurity(secRes.value);
        } else {
          errors.push(secRes.reason instanceof Error ? secRes.reason.message : String(secRes.reason));
        }
        if (audRes.status === "fulfilled") {
          setAuditEntries(Array.isArray(audRes.value.entries) ? audRes.value.entries : []);
        } else {
          errors.push(audRes.reason instanceof Error ? audRes.reason.message : String(audRes.reason));
        }
        if (histRes.status === "fulfilled") {
          setStreamEvents(Array.isArray(histRes.value.events) ? histRes.value.events : []);
        } else {
          errors.push(histRes.reason instanceof Error ? histRes.reason.message : String(histRes.reason));
        }
        if (!silent && errors.length > 0) {
          toast.error(errors[0] || i18n.tr("common.loadFailed"));
        }
      } finally {
        if (!silent) setRefreshing(false);
      }
    },
    [api],
  );

  const setLang = useCallback(
    (next: ConsoleLang) => {
      const applied = i18n.set(next);
      setLangState(applied);
      // 不断连 WebSocket，直接发送切语控制帧即时更新实时事件推送语种
      streamRef.current?.setLang(applied);
      // 切语言仅静默刷新服务端本地化文案字段，绝不触发整页 boot() 闪烁或断流重连 WebSocket
      if (authenticatedRef.current) {
        void refreshAll(true);
      }
    },
    [refreshAll],
  );

  const connectStream = useCallback(() => {
    if (!streamRef.current) {
      const eventFingerprint = (ev: StreamEventItem) =>
        ev.id || `${ev.ts_ms ?? ""}:${ev.type}:${ev.title ?? ""}:${ev.summary ?? ""}`;
      streamRef.current = createConsoleStream({
        getLanguage: () => i18n.current(),
        onStatus: (st) => setStreamState(st.state),
        onEvent: (ev) => {
          setStreamEvents((prev) => {
            const fp = eventFingerprint(ev);
            if (prev.some((item) => eventFingerprint(item) === fp)) {
              return prev;
            }
            return [ev, ...prev].slice(0, 120);
          });
        },
      });
    }
    streamRef.current.connect();
  }, []);

  const boot = useCallback(async () => {
    setBooting(true);
    setBootError("");
    try {
      const status = await api.getAuthStatus();
      setBootstrap(status);
      if (status.initialized && status.authenticated) {
        await refreshAll(true);
        connectStream();
      }
    } catch (err) {
      setBootError(err instanceof Error ? err.message : i18n.tr("common.connectFailed"));
    } finally {
      setBooting(false);
    }
  }, [api, connectStream, refreshAll]);

  useEffect(() => {
    void boot();
    return () => {
      streamRef.current?.disconnect();
    };
  }, [boot]);

  const onAuthComplete = useCallback(async () => {
    const status = await api.getAuthStatus();
    setBootstrap(status);
    if (status.initialized && status.authenticated) {
      await refreshAll(true);
      connectStream();
    }
  }, [api, connectStream, refreshAll]);

  const logout = useCallback(async () => {
    try {
      await api.logout();
    } catch {
      // 即使后端会话已失效也清理本地态
    }
    streamRef.current?.disconnect();
    setBootstrap((prev) => (prev ? { ...prev, authenticated: false } : prev));
    toast.info(i18n.tr("auth.loggedOut"));
  }, [api]);

  const runDiagnostics = useCallback(async () => {
    const res = await api.runDiagnostics();
    setDiagnostics(res);
    return res;
  }, [api]);

  const value: ConsoleStoreValue = {
    api,
    lang,
    setLang,
    t,
    theme,
    toggleTheme,
    booting,
    bootError,
    bootstrap,
    page,
    setPage,
    overview,
    tunnel,
    botsData,
    devices,
    media,
    security,
    auditEntries,
    streamEvents,
    streamState,
    diagnostics,
    refreshing,
    refreshAll,
    refreshAudit,
    runDiagnostics,
    onAuthComplete,
    logout,
  };

  return <ConsoleContext.Provider value={value}>{children}</ConsoleContext.Provider>;
}

export function useConsoleStore(): ConsoleStoreValue {
  const ctx = useContext(ConsoleContext);
  if (!ctx) throw new Error("useConsoleStore must be used inside ConsoleProvider");
  return ctx;
}
