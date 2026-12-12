import { useEffect, useMemo, useRef, useState } from "react";
import { HugeiconsIcon } from "@hugeicons/react";
import {
  Alert02Icon,
  CheckmarkCircle02Icon,
  CpuIcon,
  Delete02Icon,
  Mic01Icon,
  PlayIcon,
  SparklesIcon,
  VoiceIcon,
  VolumeHighIcon,
} from "@hugeicons/core-free-icons";
import {
  GlassActionButton,
  GlassButton,
  GlassTabs,
} from "@/components/liquid-glass";
import { GlassInput } from "@/components/liquid-glass/glass-input";
import { GlassSelect } from "@/components/liquid-glass/glass-select";
import { Switch } from "@/components/liquid-glass/controls/Switch";
import { RangeSlider } from "@/components/liquid-glass/controls/RangeSlider";
import { toast } from "@/components/liquid-glass/glass-toast";
import {
  PageHeader,
  SectionHeading,
  SettingRow,
  StatusDotLabel,
  SurfacePanel,
} from "@/components/PanelPrimitives";
import { useConsoleStore } from "@/lib/useConsoleStore";
import { playAudioBase64, type TestTtsResponse } from "@/lib/consoleBridge";
import { cn } from "@/lib/utils";

type TestTarget = "browser" | "device" | "both";

interface VoicePreset {
  id: string;
  labelKey: string;
  shortLabelKey: string;
  stt: string;
  tts: string;
  voice?: string;
  autoTts: boolean;
}

const VOICE_PRESETS: readonly VoicePreset[] = [
  {
    id: "recommended",
    labelKey: "voice.preset.recommended",
    shortLabelKey: "voice.presetShortFree",
    stt: "faster-whisper",
    tts: "edge-tts",
    voice: "auto",
    autoTts: true,
  },
  {
    id: "offline",
    labelKey: "voice.preset.offline",
    shortLabelKey: "voice.presetShortOffline",
    stt: "faster-whisper",
    tts: "system-local",
    autoTts: true,
  },
  {
    id: "openai",
    labelKey: "voice.preset.openai",
    shortLabelKey: "voice.presetShortOpenAi",
    stt: "openai-compatible",
    tts: "openai-compatible",
    autoTts: true,
  },
  {
    id: "stub",
    labelKey: "voice.preset.stub",
    shortLabelKey: "voice.presetShortStub",
    stt: "deterministic-local",
    tts: "deterministic-local",
    autoTts: true,
  },
];

const QUICK_VOICES = [
  "auto",
  "zh-CN-XiaoxiaoNeural",
  "zh-CN-YunxiNeural",
  "en-US-AriaNeural",
  "en-US-JennyNeural",
  "ja-JP-NanamiNeural",
] as const;

const STT_ENGINE_KEYS = [
  { value: "faster-whisper", labelKey: "voice.sttOptWhisper" },
  { value: "openai-compatible", labelKey: "voice.sttOptOpenAi" },
  { value: "http-legacy", labelKey: "voice.sttOptHttp" },
  { value: "deterministic-local", labelKey: "voice.sttOptStub" },
] as const;

const TTS_ENGINE_KEYS = [
  { value: "edge-tts", labelKey: "voice.ttsOptEdge" },
  { value: "system-local", labelKey: "voice.ttsOptLocal" },
  { value: "openai-compatible", labelKey: "voice.ttsOptOpenAi" },
  { value: "http-legacy", labelKey: "voice.ttsOptHttp" },
  { value: "deterministic-local", labelKey: "voice.ttsOptStub" },
] as const;

const WHISPER_MODEL_OPTIONS = [
  { value: "tiny", label: "tiny" },
  { value: "base", label: "base" },
  { value: "small", label: "small" },
  { value: "medium", label: "medium" },
  { value: "large-v3", label: "large-v3" },
];

const WHISPER_DEVICE_OPTIONS = [
  { value: "auto", label: "auto" },
  { value: "cpu", label: "cpu" },
  { value: "cuda", label: "cuda" },
];

const WHISPER_COMPUTE_OPTIONS = [
  { value: "int8", label: "int8" },
  { value: "float16", label: "float16" },
  { value: "float32", label: "float32" },
];

const STT_LANG_KEYS = [
  { value: "auto", labelKey: "voice.langOptAuto" },
  { value: "zh", labelKey: "voice.langOptZh" },
  { value: "en", labelKey: "voice.langOptEn" },
  { value: "ja", labelKey: "voice.langOptJa" },
] as const;

interface ExtendedTestTtsResponse extends TestTtsResponse {
  device_delivery?: {
    delivered?: boolean;
    node_id?: string;
    applied_volume_pct?: number;
  };
}

export function VoicePage() {
  const { api, media, refreshAll, t } = useConsoleStore();

  // STT 配置态
  const [sttEngine, setSttEngine] = useState("faster-whisper");
  const [whisperModel, setWhisperModel] = useState("small");
  const [whisperDevice, setWhisperDevice] = useState("auto");
  const [whisperCompute, setWhisperCompute] = useState("int8");
  const [sttLanguage, setSttLanguage] = useState("auto");
  const [sttApiBase, setSttApiBase] = useState("");
  const [sttModel, setSttModel] = useState("whisper-1");
  const [sttApiKey, setSttApiKey] = useState("");
  const [clearSttKey, setClearSttKey] = useState(false);
  const [sttLegacyUrl, setSttLegacyUrl] = useState("");

  // TTS 配置态
  const [ttsEngine, setTtsEngine] = useState("edge-tts");
  const [ttsVoice, setTtsVoice] = useState("auto");
  const [piperModelPath, setPiperModelPath] = useState("");
  const [ttsApiBase, setTtsApiBase] = useState("");
  const [ttsModel, setTtsModel] = useState("tts-1");
  const [ttsApiKey, setTtsApiKey] = useState("");
  const [clearTtsKey, setClearTtsKey] = useState(false);
  const [ttsLegacyUrl, setTtsLegacyUrl] = useState("");
  const [autoTts, setAutoTts] = useState(true);

  // 一键语音试听态
  const [testTarget, setTestTarget] = useState<TestTarget>("browser");
  const [testNodeId, setTestNodeId] = useState("");
  const [testVolume, setTestVolume] = useState(75);
  const [testText, setTestText] = useState("");
  const [testing, setTesting] = useState(false);
  const [audioBlobUrl, setAudioBlobUrl] = useState("");
  const [lastBase64Audio, setLastBase64Audio] = useState<{
    data: string;
    mimeType: string;
  } | null>(null);
  const [testStatus, setTestStatus] = useState<{
    tone: "ok" | "warn" | "error";
    text: string;
  } | null>(null);

  const blobUrlRef = useRef("");
  const audioPlayerRef = useRef<HTMLAudioElement | null>(null);
  const initializedRef = useRef(false);

  // 同步中枢当前语音引擎配置
  useEffect(() => {
    if (!media) return;
    setSttEngine(media.stt_engine || "faster-whisper");
    setWhisperModel(media.whisper_model || "small");
    setWhisperDevice(media.whisper_device || "auto");
    setWhisperCompute(media.whisper_compute_type || "int8");
    setSttLanguage(media.stt_language || "auto");
    setSttApiBase(media.stt_api_base || "");
    setSttModel(media.stt_model || "whisper-1");
    setSttLegacyUrl(media.stt_url || "");

    setTtsEngine(media.tts_engine || "edge-tts");
    setTtsVoice(media.tts_voice || media.voice || "auto");
    setPiperModelPath(media.piper_model_path || "");
    setTtsApiBase(media.tts_api_base || "");
    setTtsModel(media.tts_model || "tts-1");
    setTtsLegacyUrl(media.tts_url || "");
    setAutoTts(Boolean(media.auto_tts_on_bot_reply));

    setSttApiKey("");
    setTtsApiKey("");
    setClearSttKey(false);
    setClearTtsKey(false);

    if (!initializedRef.current) {
      initializedRef.current = true;
      if (media.online_devices && media.online_devices.length > 0) {
        setTestTarget("both");
        setTestNodeId(media.online_devices[0].node_id);
      }
    }
  }, [media]);

  const lastDefaultSampleRef = useRef("");

  // 默认填入本地化试听文案；若用户未手动改动，切语言时自动跟随新语种刷新
  useEffect(() => {
    const nextDefault = t("wizard.ttsTextDefault");
    setTestText((prev) => {
      const prevDefault = lastDefaultSampleRef.current;
      lastDefaultSampleRef.current = nextDefault;
      if (!prev || prev === prevDefault) return nextDefault;
      return prev;
    });
  }, [t]);

  // 在线硬件列表变化时自动同步默认选中节点
  const onlineDevices = useMemo(() => media?.online_devices || [], [media]);
  useEffect(() => {
    if (onlineDevices.length === 0) {
      setTestNodeId("");
      return;
    }
    setTestNodeId((prev) =>
      onlineDevices.some((d) => d.node_id === prev) ? prev : onlineDevices[0].node_id,
    );
  }, [onlineDevices]);

  // 组件卸载时释放已创建的音频 Blob URL
  useEffect(() => {
    return () => {
      if (blobUrlRef.current) {
        URL.revokeObjectURL(blobUrlRef.current);
        blobUrlRef.current = "";
      }
    };
  }, []);

  const sttEngineOptions = useMemo(
    () => STT_ENGINE_KEYS.map((item) => ({ value: item.value, label: t(item.labelKey) })),
    [t],
  );

  const ttsEngineOptions = useMemo(
    () => TTS_ENGINE_KEYS.map((item) => ({ value: item.value, label: t(item.labelKey) })),
    [t],
  );

  const sttLangOptions = useMemo(() => {
    const base = STT_LANG_KEYS.map((item) => ({
      value: item.value,
      label: t(item.labelKey),
    }));
    if (!sttLanguage || base.some((o) => o.value === sttLanguage)) {
      return base;
    }
    return [...base, { value: sttLanguage, label: sttLanguage }];
  }, [sttLanguage, t]);

  const deviceOptions = useMemo(
    () =>
      onlineDevices.length > 0
        ? onlineDevices.map((d) => ({
            value: d.node_id,
            label: d.display_name ? `${d.display_name} (${d.node_id})` : d.node_id,
          }))
        : [{ value: "", label: t("voice.testNoOnlineDevice"), disabled: true }],
    [onlineDevices, t],
  );

  const capabilities = useMemo(() => {
    const caps = media?.capabilities;
    const localBackend = caps?.system_local_tts_backend || "";
    return [
      {
        id: "ffmpeg",
        name: "FFmpeg",
        detail: caps?.ffmpeg_path || "",
        ready: Boolean(caps?.ffmpeg_available),
      },
      {
        id: "faster-whisper",
        name: "faster-whisper",
        detail: "",
        ready: Boolean(caps?.faster_whisper_installed),
      },
      {
        id: "edge-tts",
        name: "edge-tts",
        detail: "",
        ready: Boolean(caps?.edge_tts_installed),
      },
      {
        id: "system-local",
        name: t("voice.localTtsName"),
        detail: localBackend || "system-local",
        ready: Boolean(caps?.system_tts_available ?? localBackend),
      },
    ];
  }, [media, t]);

  const applyPreset = (preset: VoicePreset) => {
    setSttEngine(preset.stt);
    setTtsEngine(preset.tts);
    if (preset.voice) setTtsVoice(preset.voice);
    setAutoTts(preset.autoTts);
    toast.info(t(preset.labelKey));
  };

  // 保存并热生效
  const handleSaveMedia = async () => {
    const clearSecrets: string[] = [];
    if (clearSttKey) clearSecrets.push("stt_api_key");
    if (clearTtsKey) clearSecrets.push("tts_api_key");
    if (clearSttKey && clearTtsKey && media?.api_key_configured) {
      clearSecrets.push("api_key");
    }

    const payload: Record<string, unknown> = {
      stt_engine: sttEngine,
      tts_engine: ttsEngine,
      whisper_model: whisperModel,
      whisper_device: whisperDevice,
      whisper_compute_type: whisperCompute,
      stt_language: sttLanguage.trim() || "auto",
      stt_api_base: sttApiBase.trim(),
      stt_model: sttModel.trim() || "whisper-1",
      stt_url: sttEngine === "http-legacy" ? sttLegacyUrl.trim() : "",
      tts_voice: ttsVoice.trim(),
      piper_model_path: piperModelPath.trim(),
      tts_api_base: ttsApiBase.trim(),
      tts_model: ttsModel.trim() || "tts-1",
      tts_url: ttsEngine === "http-legacy" ? ttsLegacyUrl.trim() : "",
      auto_tts_on_bot_reply: autoTts,
    };

    if (clearSecrets.length > 0) {
      payload.clear_secrets = clearSecrets;
    }
    if (sttApiKey.trim()) {
      payload.stt_api_key = sttApiKey.trim();
    }
    if (ttsApiKey.trim()) {
      payload.tts_api_key = ttsApiKey.trim();
    }

    try {
      await api.updateMedia(payload);
      setSttApiKey("");
      setTtsApiKey("");
      setClearSttKey(false);
      setClearTtsKey(false);
      await refreshAll(true);
      toast.success(t("voice.savedOk"));
    } catch (err) {
      toast.error(
        err instanceof Error
          ? err.message
          : t("common.requestFailed", { error: "" }),
      );
      throw err;
    }
  };

  // 一键语音试听（支持网页 Blob / Base64 与在线真机下发）
  const handleTestTts = async () => {
    const cleanText = testText.trim() || t("wizard.ttsTextDefault");
    setTesting(true);
    setTestStatus(null);
    try {
      const res = (await api.testTts({
        text: cleanText,
        target: testTarget,
        node_id: testTarget === "browser" ? undefined : testNodeId || undefined,
        voice_id: ttsVoice.trim() || undefined,
        volume_pct: Math.round(testVolume),
      })) as ExtendedTestTtsResponse;

      // 重播前释放旧的二进制 Blob URL
      if (blobUrlRef.current) {
        URL.revokeObjectURL(blobUrlRef.current);
        blobUrlRef.current = "";
      }

      if (res.blob) {
        const nextUrl = URL.createObjectURL(res.blob);
        blobUrlRef.current = nextUrl;
        setAudioBlobUrl(nextUrl);
        setLastBase64Audio(null);
        requestAnimationFrame(() => {
          void audioPlayerRef.current?.play().catch(() => {});
        });
      } else if (res.audio_base64) {
        const mimeType = res.mime_type || "audio/wav";
        setAudioBlobUrl("");
        setLastBase64Audio({ data: res.audio_base64, mimeType });
        playAudioBase64(res.audio_base64, mimeType);
      } else {
        setAudioBlobUrl("");
        setLastBase64Audio(null);
      }

      const okFlag = res.ok !== false;
      const deliveredNodeId = res.device_delivery?.node_id || res.device_node_id || "";
      const appliedVol = res.device_delivery?.applied_volume_pct ?? Math.round(testVolume);

      let message = res.detail || t("wizard.ttsOk");
      if (okFlag && deliveredNodeId && testTarget === "device") {
        message = t("voice.testDeviceDone", {
          nodeId: deliveredNodeId,
          volume: appliedVol,
        });
      }

      setTestStatus({ tone: okFlag ? "ok" : "warn", text: message });
      if (okFlag) {
        toast.success(message);
      } else {
        toast.error(message);
      }
    } catch (err) {
      const errMsg = t("wizard.ttsFailed", {
        error: err instanceof Error ? err.message : "",
      });
      setTestStatus({ tone: "error", text: errMsg });
      toast.error(errMsg);
    } finally {
      setTesting(false);
    }
  };

  const sttSecretSaved = Boolean(media?.stt_api_key_configured);
  const ttsSecretSaved = Boolean(media?.tts_api_key_configured);

  return (
    <div className="space-y-6">
      <PageHeader
        title={t("voice.title")}
        description={t("voice.subtitle")}
        action={
          <GlassActionButton
            size="md"
            material="tinted"
            className="bg-slate-900 text-white dark:bg-sky-500 dark:text-white"
            pendingLabel={t("common.saving")}
            successLabel={t("common.saved")}
            errorLabel={t("common.retry")}
            resetAfter={2000}
            onAction={handleSaveMedia}
          >
            {t("voice.saveBtn")}
          </GlassActionButton>
        }
      />

      {/* 顶部双栏：一键场景预设 + 宿主机语音依赖就绪态 */}
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <SurfacePanel className="flex flex-col justify-between">
          <SectionHeading
            title={t("voice.presetsTitle")}
            description={t("voice.presetsDesc")}
          />
          <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
            {VOICE_PRESETS.map((preset) => {
              const active = sttEngine === preset.stt && ttsEngine === preset.tts;
              return (
                <GlassButton
                  key={preset.id}
                  size="md"
                  material="tinted"
                  title={t(preset.labelKey)}
                  className={cn(
                    "w-full justify-start",
                    active
                      ? "bg-sky-500/15 text-sky-900 ring-1 ring-sky-500/35 dark:bg-sky-400/20 dark:text-sky-100"
                      : "bg-slate-900/5 text-slate-800 dark:bg-white/10 dark:text-slate-100",
                  )}
                  icon={<HugeiconsIcon icon={SparklesIcon} />}
                  iconPosition="start"
                  onClick={() => applyPreset(preset)}
                >
                  <span>{t(preset.shortLabelKey)}</span>
                </GlassButton>
              );
            })}
          </div>
        </SurfacePanel>

        <SurfacePanel>
          <SectionHeading
            title={t("voice.capsTitle")}
            description={t("voice.capsDesc")}
          />
          <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
            {capabilities.map((cap) => (
              <div
                key={cap.id}
                className="flex items-center justify-between gap-3 rounded-2xl border border-slate-900/[0.07] bg-white/55 px-4 py-3 dark:border-white/[0.08] dark:bg-white/[0.03]"
              >
                <div className="min-w-0">
                  <div className="truncate text-sm font-medium text-slate-900 dark:text-slate-100">
                    {cap.name}
                  </div>
                  {cap.detail ? (
                    <div className="truncate font-mono text-[11px] text-slate-500 dark:text-slate-400">
                      {cap.detail}
                    </div>
                  ) : null}
                </div>
                <StatusDotLabel
                  tone={cap.ready ? "ok" : "warn"}
                  label={cap.ready ? t("voice.capReady") : t("voice.capMissing")}
                />
              </div>
            ))}
          </div>
        </SurfacePanel>
      </div>

      {/* 双栏详细配置面板（左 STT，右 TTS）+ 底部自动语音播报开关 */}
      <SurfacePanel>
        <div className="grid grid-cols-1 gap-8 lg:grid-cols-2">
          {/* 左栏：STT 语音识别 */}
          <div className="space-y-5">
            <div className="flex items-center gap-2.5">
              <div className="flex size-8 items-center justify-center rounded-xl bg-sky-500/10 text-sky-600 dark:bg-sky-400/15 dark:text-sky-400">
                <HugeiconsIcon icon={Mic01Icon} className="size-4" />
              </div>
              <h2 className="text-[17px] font-semibold tracking-[-0.015em] text-slate-900 dark:text-slate-100">
                {t("voice.sttSection")}
              </h2>
            </div>

            <GlassSelect
              label={t("voice.sttEngineLabel")}
              className="w-full"
              value={sttEngine}
              onValueChange={(next) => setSttEngine(next ?? "faster-whisper")}
              options={sttEngineOptions}
            />

            {sttEngine === "faster-whisper" ? (
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                <GlassSelect
                  label={t("voice.whisperModelLabel")}
                  className="w-full"
                  value={whisperModel}
                  onValueChange={(next) => setWhisperModel(next ?? "small")}
                  options={WHISPER_MODEL_OPTIONS}
                />
                <GlassSelect
                  label={t("voice.whisperDeviceLabel")}
                  className="w-full"
                  value={whisperDevice}
                  onValueChange={(next) => setWhisperDevice(next ?? "auto")}
                  options={WHISPER_DEVICE_OPTIONS}
                />
                <GlassSelect
                  label={t("voice.whisperComputeLabel")}
                  className="w-full"
                  value={whisperCompute}
                  onValueChange={(next) => setWhisperCompute(next ?? "int8")}
                  options={WHISPER_COMPUTE_OPTIONS}
                />
                <GlassSelect
                  label={t("voice.sttLangLabel")}
                  className="w-full"
                  value={sttLanguage}
                  onValueChange={(next) => setSttLanguage(next ?? "zh")}
                  options={sttLangOptions}
                />
              </div>
            ) : null}

            {sttEngine === "openai-compatible" ? (
              <div className="space-y-4">
                <div className="flex flex-col gap-2">
                  <label
                    htmlFor="voice-stt-api-base"
                    className="text-sm font-medium text-neutral-900 dark:text-white"
                  >
                    {t("voice.sttApiBaseLabel")}
                  </label>
                  <GlassInput
                    id="voice-stt-api-base"
                    size="lg"
                    type="url"
                    className="w-full"
                    inputClassName="font-mono"
                    value={sttApiBase}
                    onValueChange={setSttApiBase}
                    placeholder="http://127.0.0.1:8000/v1"
                    clearLabel={t("common.clear")}
                  />
                </div>

                <div className="flex flex-col gap-2">
                  <label
                    htmlFor="voice-stt-model"
                    className="text-sm font-medium text-neutral-900 dark:text-white"
                  >
                    {t("voice.sttModelLabel")}
                  </label>
                  <GlassInput
                    id="voice-stt-model"
                    size="lg"
                    className="w-full"
                    inputClassName="font-mono"
                    value={sttModel}
                    onValueChange={setSttModel}
                    placeholder="whisper-1"
                    clearLabel={t("common.clear")}
                  />
                </div>

                <div className="space-y-2">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <label
                      htmlFor="voice-stt-api-key"
                      className="text-sm font-medium text-neutral-900 dark:text-white"
                    >
                      {t("voice.sttApiKeyLabel")}
                    </label>
                    <div className="flex items-center gap-2.5">
                      <StatusDotLabel
                        tone={clearSttKey ? "warn" : sttSecretSaved ? "ok" : "neutral"}
                        label={
                          clearSttKey
                            ? t("bots.secretWillClear")
                            : sttSecretSaved
                              ? t("bots.secretConfigured")
                              : t("bots.secretNotConfigured")
                        }
                      />
                      {sttSecretSaved ? (
                        <GlassButton
                          size="sm"
                          material="tinted"
                          className="bg-slate-900/5 text-slate-800 dark:bg-white/10 dark:text-slate-100"
                          icon={<HugeiconsIcon icon={Delete02Icon} />}
                          iconPosition="start"
                          onClick={() => setClearSttKey((prev) => !prev)}
                        >
                          {clearSttKey ? t("common.cancel") : t("bots.secretClear")}
                        </GlassButton>
                      ) : null}
                    </div>
                  </div>
                  <GlassInput
                    id="voice-stt-api-key"
                    size="lg"
                    type="password"
                    autoComplete="off"
                    className="w-full"
                    inputClassName="font-mono"
                    value={sttApiKey}
                    onValueChange={(val) => {
                      setSttApiKey(val);
                      if (val.trim()) setClearSttKey(false);
                    }}
                    placeholder={
                      sttSecretSaved
                        ? t("bots.secretPlaceholderSet")
                        : t("bots.secretPlaceholderEmpty")
                    }
                    clearLabel={t("common.clear")}
                  />
                </div>
              </div>
            ) : null}

            {sttEngine === "http-legacy" ? (
              <div className="space-y-4">
                <div className="flex flex-col gap-2">
                  <label
                    htmlFor="voice-stt-legacy-url"
                    className="text-sm font-medium text-neutral-900 dark:text-white"
                  >
                    {t("voice.sttLegacyUrlLabel")}
                  </label>
                  <GlassInput
                    id="voice-stt-legacy-url"
                    size="lg"
                    type="url"
                    className="w-full"
                    inputClassName="font-mono"
                    value={sttLegacyUrl}
                    onValueChange={setSttLegacyUrl}
                    placeholder="http://127.0.0.1:9000/stt/transcribe"
                    clearLabel={t("common.clear")}
                  />
                </div>

                <div className="space-y-2">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <label
                      htmlFor="voice-stt-legacy-key"
                      className="text-sm font-medium text-neutral-900 dark:text-white"
                    >
                      {t("voice.sttApiKeyLabel")}
                    </label>
                    <div className="flex items-center gap-2.5">
                      <StatusDotLabel
                        tone={clearSttKey ? "warn" : sttSecretSaved ? "ok" : "neutral"}
                        label={
                          clearSttKey
                            ? t("bots.secretWillClear")
                            : sttSecretSaved
                              ? t("bots.secretConfigured")
                              : t("bots.secretNotConfigured")
                        }
                      />
                      {sttSecretSaved ? (
                        <GlassButton
                          size="sm"
                          material="tinted"
                          className="bg-slate-900/5 text-slate-800 dark:bg-white/10 dark:text-slate-100"
                          icon={<HugeiconsIcon icon={Delete02Icon} />}
                          iconPosition="start"
                          onClick={() => setClearSttKey((prev) => !prev)}
                        >
                          {clearSttKey ? t("common.cancel") : t("bots.secretClear")}
                        </GlassButton>
                      ) : null}
                    </div>
                  </div>
                  <GlassInput
                    id="voice-stt-legacy-key"
                    size="lg"
                    type="password"
                    autoComplete="off"
                    className="w-full"
                    inputClassName="font-mono"
                    value={sttApiKey}
                    onValueChange={(val) => {
                      setSttApiKey(val);
                      if (val.trim()) setClearSttKey(false);
                    }}
                    placeholder={
                      sttSecretSaved
                        ? t("bots.secretPlaceholderSet")
                        : t("bots.secretPlaceholderEmpty")
                    }
                    clearLabel={t("common.clear")}
                  />
                </div>
              </div>
            ) : null}

            {sttEngine === "deterministic-local" ? (
              <div className="rounded-2xl border border-slate-900/[0.07] bg-white/45 px-4 py-3.5 text-sm text-slate-600 dark:border-white/[0.08] dark:bg-white/[0.02] dark:text-slate-400">
                {t("voice.stubSttNote")}
              </div>
            ) : null}
          </div>

          {/* 右栏：TTS 语音合成 */}
          <div className="space-y-5 lg:border-l lg:border-slate-900/[0.07] lg:pl-8 dark:lg:border-white/[0.08]">
            <div className="flex items-center gap-2.5">
              <div className="flex size-8 items-center justify-center rounded-xl bg-sky-500/10 text-sky-600 dark:bg-sky-400/15 dark:text-sky-400">
                <HugeiconsIcon icon={VolumeHighIcon} className="size-4" />
              </div>
              <h2 className="text-[17px] font-semibold tracking-[-0.015em] text-slate-900 dark:text-slate-100">
                {t("voice.ttsSection")}
              </h2>
            </div>

            <GlassSelect
              label={t("voice.ttsEngineLabel")}
              className="w-full"
              value={ttsEngine}
              onValueChange={(next) => setTtsEngine(next ?? "edge-tts")}
              options={ttsEngineOptions}
            />

            {/* 音色输入与常用音色快捷填入 */}
            <div className="space-y-2.5">
              <label
                htmlFor="voice-tts-voice"
                className="text-sm font-medium text-neutral-900 dark:text-white"
              >
                {t("voice.ttsVoiceLabel")}
              </label>
              <GlassInput
                id="voice-tts-voice"
                size="lg"
                className="w-full"
                inputClassName="font-mono"
                value={ttsVoice}
                onValueChange={setTtsVoice}
                placeholder="zh-CN-XiaoxiaoNeural"
                clearLabel={t("common.clear")}
              />
              <div className="space-y-1.5 pt-0.5">
                <div className="text-xs text-slate-500 dark:text-slate-400">
                  {t("voice.ttsVoicePresets")}
                </div>
                <div className="flex flex-wrap gap-2">
                  {QUICK_VOICES.map((vid) => (
                    <GlassButton
                      key={vid}
                      size="sm"
                      material="tinted"
                      className={cn(
                        "font-mono text-xs",
                        ttsVoice === vid
                          ? "bg-sky-500/15 text-sky-900 ring-1 ring-sky-500/35 dark:bg-sky-400/20 dark:text-sky-100"
                          : "bg-slate-900/5 text-slate-700 dark:bg-white/10 dark:text-slate-200",
                      )}
                      onClick={() => setTtsVoice(vid)}
                    >
                      {vid}
                    </GlassButton>
                  ))}
                </div>
              </div>
            </div>

            {ttsEngine === "system-local" ? (
              <div className="flex flex-col gap-2">
                <label
                  htmlFor="voice-piper-path"
                  className="text-sm font-medium text-neutral-900 dark:text-white"
                >
                  {t("voice.piperModelLabel")}
                </label>
                <GlassInput
                  id="voice-piper-path"
                  size="lg"
                  className="w-full"
                  inputClassName="font-mono"
                  value={piperModelPath}
                  onValueChange={setPiperModelPath}
                  placeholder="/models/zh_CN-huayan-medium.onnx"
                  clearLabel={t("common.clear")}
                />
              </div>
            ) : null}

            {ttsEngine === "openai-compatible" ? (
              <div className="space-y-4">
                <div className="flex flex-col gap-2">
                  <label
                    htmlFor="voice-tts-api-base"
                    className="text-sm font-medium text-neutral-900 dark:text-white"
                  >
                    {t("voice.ttsApiBaseLabel")}
                  </label>
                  <GlassInput
                    id="voice-tts-api-base"
                    size="lg"
                    type="url"
                    className="w-full"
                    inputClassName="font-mono"
                    value={ttsApiBase}
                    onValueChange={setTtsApiBase}
                    placeholder="http://127.0.0.1:8880/v1"
                    clearLabel={t("common.clear")}
                  />
                </div>

                <div className="flex flex-col gap-2">
                  <label
                    htmlFor="voice-tts-model"
                    className="text-sm font-medium text-neutral-900 dark:text-white"
                  >
                    {t("voice.ttsModelLabel")}
                  </label>
                  <GlassInput
                    id="voice-tts-model"
                    size="lg"
                    className="w-full"
                    inputClassName="font-mono"
                    value={ttsModel}
                    onValueChange={setTtsModel}
                    placeholder="tts-1"
                    clearLabel={t("common.clear")}
                  />
                </div>

                <div className="space-y-2">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <label
                      htmlFor="voice-tts-api-key"
                      className="text-sm font-medium text-neutral-900 dark:text-white"
                    >
                      {t("voice.ttsApiKeyLabel")}
                    </label>
                    <div className="flex items-center gap-2.5">
                      <StatusDotLabel
                        tone={clearTtsKey ? "warn" : ttsSecretSaved ? "ok" : "neutral"}
                        label={
                          clearTtsKey
                            ? t("bots.secretWillClear")
                            : ttsSecretSaved
                              ? t("bots.secretConfigured")
                              : t("bots.secretNotConfigured")
                        }
                      />
                      {ttsSecretSaved ? (
                        <GlassButton
                          size="sm"
                          material="tinted"
                          className="bg-slate-900/5 text-slate-800 dark:bg-white/10 dark:text-slate-100"
                          icon={<HugeiconsIcon icon={Delete02Icon} />}
                          iconPosition="start"
                          onClick={() => setClearTtsKey((prev) => !prev)}
                        >
                          {clearTtsKey ? t("common.cancel") : t("bots.secretClear")}
                        </GlassButton>
                      ) : null}
                    </div>
                  </div>
                  <GlassInput
                    id="voice-tts-api-key"
                    size="lg"
                    type="password"
                    autoComplete="off"
                    className="w-full"
                    inputClassName="font-mono"
                    value={ttsApiKey}
                    onValueChange={(val) => {
                      setTtsApiKey(val);
                      if (val.trim()) setClearTtsKey(false);
                    }}
                    placeholder={
                      ttsSecretSaved
                        ? t("bots.secretPlaceholderSet")
                        : t("bots.secretPlaceholderEmpty")
                    }
                    clearLabel={t("common.clear")}
                  />
                </div>
              </div>
            ) : null}

            {ttsEngine === "http-legacy" ? (
              <div className="space-y-4">
                <div className="flex flex-col gap-2">
                  <label
                    htmlFor="voice-tts-legacy-url"
                    className="text-sm font-medium text-neutral-900 dark:text-white"
                  >
                    {t("voice.ttsLegacyUrlLabel")}
                  </label>
                  <GlassInput
                    id="voice-tts-legacy-url"
                    size="lg"
                    type="url"
                    className="w-full"
                    inputClassName="font-mono"
                    value={ttsLegacyUrl}
                    onValueChange={setTtsLegacyUrl}
                    placeholder="http://127.0.0.1:9000/tts/synthesize"
                    clearLabel={t("common.clear")}
                  />
                </div>

                <div className="space-y-2">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <label
                      htmlFor="voice-tts-legacy-key"
                      className="text-sm font-medium text-neutral-900 dark:text-white"
                    >
                      {t("voice.ttsApiKeyLabel")}
                    </label>
                    <div className="flex items-center gap-2.5">
                      <StatusDotLabel
                        tone={clearTtsKey ? "warn" : ttsSecretSaved ? "ok" : "neutral"}
                        label={
                          clearTtsKey
                            ? t("bots.secretWillClear")
                            : ttsSecretSaved
                              ? t("bots.secretConfigured")
                              : t("bots.secretNotConfigured")
                        }
                      />
                      {ttsSecretSaved ? (
                        <GlassButton
                          size="sm"
                          material="tinted"
                          className="bg-slate-900/5 text-slate-800 dark:bg-white/10 dark:text-slate-100"
                          icon={<HugeiconsIcon icon={Delete02Icon} />}
                          iconPosition="start"
                          onClick={() => setClearTtsKey((prev) => !prev)}
                        >
                          {clearTtsKey ? t("common.cancel") : t("bots.secretClear")}
                        </GlassButton>
                      ) : null}
                    </div>
                  </div>
                  <GlassInput
                    id="voice-tts-legacy-key"
                    size="lg"
                    type="password"
                    autoComplete="off"
                    className="w-full"
                    inputClassName="font-mono"
                    value={ttsApiKey}
                    onValueChange={(val) => {
                      setTtsApiKey(val);
                      if (val.trim()) setClearTtsKey(false);
                    }}
                    placeholder={
                      ttsSecretSaved
                        ? t("bots.secretPlaceholderSet")
                        : t("bots.secretPlaceholderEmpty")
                    }
                    clearLabel={t("common.clear")}
                  />
                </div>
              </div>
            ) : null}
          </div>
        </div>

        {/* 底部通栏：Bot 文字回复自动转语音播报给硬件 */}
        <div className="mt-6 border-t border-slate-900/[0.07] pt-3 dark:border-white/[0.08]">
          <SettingRow
            label={t("voice.autoTtsLabel")}
            description={t("voice.autoTtsDesc")}
          >
            <Switch
              checked={autoTts}
              onChange={setAutoTts}
              label=""
              size="md"
              color="#0284c7"
            />
          </SettingRow>
        </div>
      </SurfacePanel>

      {/* 一键语音试听（网页 / 物理硬件）面板 */}
      <SurfacePanel>
        <SectionHeading title={t("voice.testTitle")} description={t("voice.testDesc")} />

        <div className="space-y-5">
          <div className="overflow-x-auto pb-1">
            <GlassTabs<TestTarget>
              aria-label={t("voice.testTargetLabel")}
              size="md"
              value={testTarget}
              onValueChange={setTestTarget}
              options={[
                {
                  value: "browser",
                  label: t("voice.testTarget.browser"),
                  icon: <HugeiconsIcon icon={VolumeHighIcon} />,
                },
                {
                  value: "device",
                  label: t("voice.testTarget.device"),
                  icon: <HugeiconsIcon icon={CpuIcon} />,
                },
                {
                  value: "both",
                  label: t("voice.testTarget.both"),
                  icon: <HugeiconsIcon icon={VoiceIcon} />,
                },
              ]}
            />
          </div>

          {testTarget !== "browser" ? (
            <div className="grid grid-cols-1 items-end gap-5 rounded-2xl border border-slate-900/[0.07] bg-white/50 p-4 md:grid-cols-2 dark:border-white/[0.08] dark:bg-white/[0.02]">
              <GlassSelect
                label={t("voice.testDeviceLabel")}
                className="w-full"
                disabled={onlineDevices.length === 0}
                value={testNodeId}
                onValueChange={(next) => setTestNodeId(next ?? "")}
                options={deviceOptions}
              />

              <div className="pb-1">
                <RangeSlider
                  label={t("voice.testVolumeLabel", { volume: Math.round(testVolume) })}
                  min={10}
                  max={100}
                  step={1}
                  showValue
                  color="#0284c7"
                  value={testVolume}
                  onChange={(val) => setTestVolume(Math.round(val))}
                />
              </div>
            </div>
          ) : null}

          <div className="flex flex-col gap-3 sm:flex-row sm:items-end">
            <div className="flex min-w-0 flex-1 flex-col gap-2">
              <label
                htmlFor="voice-test-text"
                className="text-sm font-medium text-neutral-900 dark:text-white"
              >
                {t("voice.testTextLabel")}
              </label>
              <GlassInput
                id="voice-test-text"
                size="lg"
                className="w-full"
                value={testText}
                onValueChange={setTestText}
                placeholder={t("wizard.ttsTextDefault")}
                clearLabel={t("common.clear")}
              />
            </div>

            <GlassButton
              size="lg"
              material="tinted"
              className="bg-slate-900/5 text-slate-900 dark:bg-white/10 dark:text-slate-100"
              icon={<HugeiconsIcon icon={PlayIcon} />}
              iconPosition="start"
              disabled={testing}
              onClick={() => void handleTestTts()}
            >
              {testing ? t("voice.testing") : t("voice.testBtn")}
            </GlassButton>
          </div>

          {audioBlobUrl ? (
            <div className="rounded-2xl border border-slate-900/[0.08] bg-white/60 p-3.5 dark:border-white/[0.08] dark:bg-white/[0.03]">
              <audio
                ref={audioPlayerRef}
                controls
                src={audioBlobUrl}
                className="h-10 w-full"
              />
            </div>
          ) : null}

          {!audioBlobUrl && lastBase64Audio ? (
            <div className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-slate-900/[0.08] bg-white/60 px-4 py-3 dark:border-white/[0.08] dark:bg-white/[0.03]">
              <StatusDotLabel tone="ok" label={t("voice.browserAudioPlayed")} />
              <GlassButton
                size="sm"
                material="tinted"
                className="bg-slate-900/5 text-slate-800 dark:bg-white/10 dark:text-slate-100"
                icon={<HugeiconsIcon icon={PlayIcon} />}
                iconPosition="start"
                onClick={() =>
                  playAudioBase64(lastBase64Audio.data, lastBase64Audio.mimeType)
                }
              >
                {t("voice.replayAudioBtn")}
              </GlassButton>
            </div>
          ) : null}

          {testStatus ? (
            <div
              className={cn(
                "flex items-center gap-2.5 rounded-2xl px-4 py-3 text-sm font-medium",
                testStatus.tone === "ok"
                  ? "bg-emerald-500/10 text-emerald-700 dark:text-emerald-300"
                  : testStatus.tone === "warn"
                    ? "bg-amber-500/10 text-amber-700 dark:text-amber-300"
                    : "bg-rose-500/10 text-rose-700 dark:text-rose-300",
              )}
            >
              <HugeiconsIcon
                icon={testStatus.tone === "ok" ? CheckmarkCircle02Icon : Alert02Icon}
                className="size-4 shrink-0"
              />
              <span>{testStatus.text}</span>
            </div>
          ) : null}
        </div>
      </SurfacePanel>
    </div>
  );
}
