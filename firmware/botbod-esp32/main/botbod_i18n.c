/*
 * Copyright (c) BotBod Contributors
 * BotBod ESP32-S3 固件多语言统一词典表与解析回退实现
 * SPDX-License-Identifier: Apache-2.0
 */

#include "botbod_i18n.h"

#include <ctype.h>
#include <stdatomic.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

typedef struct {
    const char *short_code;  /* BBP-Lite 与 NVS 兼容短码（"zh" / "en"） */
    const char *bcp47_code;  /* 标准 BCP-47 代码（"zh-CN" / "en"） */
    const char *native_name; /* 语言自身展示名（"简体中文" / "English"） */
} botbod_lang_meta_t;

static const botbod_lang_meta_t k_lang_meta[BOTBOD_LANG_COUNT] = {
    [BOTBOD_LANG_ZH_CN] = {"zh", "zh-CN", "简体中文"},
    [BOTBOD_LANG_EN]    = {"en", "en",    "English"},
};

static atomic_int s_cur_lang = ATOMIC_VAR_INIT((int)BOTBOD_DEFAULT_LANG_INIT);

/* 固件全量多语言词典表：所有词条集中托管，新增语言只需追加一列并跑 scripts/check_i18n.py */
static const char *const k_i18n_table[BOTBOD_LANG_COUNT][BB_STR_COUNT] = {
    [BOTBOD_LANG_ZH_CN] = {
        [BB_STR_THEME_AMBER]              = "琥珀金",
        [BB_STR_THEME_VIOLET]             = "紫罗兰",
        [BB_STR_THEME_SKY]                = "晴空蓝",
        [BB_STR_THEME_ROSE]               = "珊瑚粉",
        [BB_STR_THEME_MINT]               = "翡翠绿",
        [BB_STR_THEME_SILVER]             = "雾银灰",

        [BB_STR_SLEEP_NEVER]              = "永不",
        [BB_STR_SLEEP_SEC_FMT]            = "%d 秒",
        [BB_STR_SLEEP_MIN_FMT]            = "%d 分钟",

        [BB_STR_AVATAR_PIXEL]             = "BotBod 像素风",
        [BB_STR_AVATAR_BOD3D]             = "胶囊灵体 3D",
        [BB_STR_AVATAR_JOLLY_LIVE]        = "Jolly 活体精灵 60FPS",
        [BB_STR_AVATAR_MOCHI_60]          = "Mochi 466P 电影",
        [BB_STR_AVATAR_LUMI_60]           = "Lumi 466P 电影",
        [BB_STR_AVATAR_STARLING_60]       = "星椋鸟 466P 电影",
        [BB_STR_AVATAR_CUSTOM_60_FMT]     = "%s 电影",
        [BB_STR_AVATAR_STARLING_HD]       = "星椋鸟 466P 超清",

        [BB_STR_QSPI_80_DESC]             = "80 MHz 高频 · 60FPS",
        [BB_STR_QSPI_40_DESC]             = "40 MHz 标准 · 点此试跑 80",
        [BB_STR_LANG_SWITCHED_TOAST]      = "已切换为简体中文",

        [BB_STR_TOAST_SPEAKER_ON]         = "扬声器已开启",
        [BB_STR_TOAST_SPEAKER_OFF]        = "扬声器已静音",
        [BB_STR_TOAST_MIC_MUTED]          = "麦克风已关闭",
        [BB_STR_TOAST_MIC_UNMUTED]        = "麦克风已开启",
        [BB_STR_TOAST_DND_ON]             = "已开启夜间免打扰",
        [BB_STR_TOAST_DND_OFF]            = "已关闭夜间免打扰",
        [BB_STR_TOAST_DEMO_ON]            = "已开启表情互动演示",
        [BB_STR_TOAST_DEMO_OFF]           = "已关闭表情互动演示",
        [BB_STR_TOAST_THEME_FMT]          = "主题已切换：%s",
        [BB_STR_TOAST_AVATAR_BOD3D]       = "已切至胶囊灵体 3D 电影",
        [BB_STR_TOAST_AVATAR_PIXEL]       = "已切至 BotBod 像素风",
        [BB_STR_TOAST_AVATAR_JOLLY]       = "已切至 Jolly 活体精灵",
        [BB_STR_TOAST_AVATAR_MOCHI]       = "已切至 Mochi 466P 电影",
        [BB_STR_TOAST_AVATAR_LUMI]        = "已切至 Lumi 466P 电影",
        [BB_STR_TOAST_AVATAR_STARLING_60] = "已切至星椋鸟 466P 电影",
        [BB_STR_TOAST_AVATAR_CUSTOM_FMT]  = "已切至 %s 电影",
        [BB_STR_TOAST_AVATAR_STARLING_HD] = "已切至星椋鸟 466P 超清",
        [BB_STR_TOAST_QSPI_REVERTING]     = "正在恢复 40 MHz...",
        [BB_STR_TOAST_QSPI_TRYING_80]     = "即将以 80 MHz 试运行重启...",
        [BB_STR_TOAST_QSPI_SAVED_80]      = "已保留 80 MHz 高频模式",
        [BB_STR_TOAST_APPROVAL_SUBMITTING] = "正在提交审批...",
        [BB_STR_TOAST_APPROVAL_OFFLINE]   = "连接已断开，暂无法提交",
        [BB_STR_TOAST_APPROVAL_APPROVED]  = "已允许执行",
        [BB_STR_TOAST_APPROVAL_DEFERRED]  = "已暂缓执行",
        [BB_STR_TOAST_APPROVAL_DENIED]    = "已拒绝执行",
        [BB_STR_TOAST_BTN_APPROVED]       = "按键允许执行",
        [BB_STR_TOAST_BTN_DENIED]         = "按键拒绝执行",
        [BB_STR_TOAST_PAIRING_CLEARED]    = "已清除配网凭证",
        [BB_STR_TOAST_REBOOTING]          = "正在重启设备...",
        [BB_STR_TOAST_NOTE_STARTED]       = "语音笔记已开始录音",
        [BB_STR_TOAST_NOTE_SAVED_FMT]     = "已保存语音笔记（%02u:%02u）",
        [BB_STR_TOAST_LIVE_VOICE_ON]      = "实时语音已开启",
        [BB_STR_TOAST_LIVE_VOICE_OFF]     = "实时语音已结束",
        [BB_STR_TOAST_WARDROBE_ALREADY]   = "当前已穿着该套装",
        [BB_STR_TOAST_WARDROBE_CRAFTING]  = "新装正在定制中...",
        [BB_STR_TOAST_WARDROBE_NEED_HUB]  = "请先连接中枢以无线换装",
        [BB_STR_TOAST_WARDROBE_SWITCHING_FMT] = "正在无线变身：%s",
        [BB_STR_TOAST_WARDROBE_ABORT_FALLBACK] = "换装中断，已安全回退原版",
        [BB_STR_TOAST_WARDROBE_ABORT_KEEP] = "换装取消，保持当前穿搭",
        [BB_STR_TOAST_BENCH_SMOOTH]       = "80 MHz 丝滑压测",
        [BB_STR_TOAST_BENCH_CONNECTED]    = "已连接中枢服务",

        [BB_STR_SETTINGS_HDR]             = "设置",
        [BB_STR_ROOT_CONNECTIVITY]        = "连接",
        [BB_STR_ROOT_DISPLAY_SOUND]       = "显示与声音",
        [BB_STR_ROOT_PERSONALIZE]         = "个性化",
        [BB_STR_ROOT_DEVICE]              = "设备",
        [BB_STR_ROOT_AGENTS]              = "智能体",
        [BB_STR_SUB_CONNECTIVITY_HDR]     = "连接",
        [BB_STR_SUB_DISPLAY_HDR]          = "显示与声音",
        [BB_STR_SUB_PERSONALIZE_HDR]      = "个性化",
        [BB_STR_SUB_DEVICE_HDR]           = "设备",
        [BB_STR_SUB_WARDROBE_HDR]         = "衣橱穿搭",

        [BB_STR_BRIGHTNESS]               = "屏幕亮度",
        [BB_STR_VOLUME]                   = "扬声器音量",
        [BB_STR_MIC_GAIN]                 = "麦克风增益",
        [BB_STR_MIC_MUTE]                 = "关闭麦克风",
        [BB_STR_MIC_MUTE_SUB]             = "关闭录音、笔记与环境探测",
        [BB_STR_SPEAKER]                  = "扬声器输出",
        [BB_STR_SPEAKER_SUB]              = "开启语音播报与提示音",
        [BB_STR_SCREEN_TIMEOUT]           = "自动熄屏",
        [BB_STR_SCREEN_TIMEOUT_SUB]       = "设置屏幕保持点亮时长",
        [BB_STR_DISPLAY_BUS]              = "显示频率",

        [BB_STR_CONN_HUB_LINK]            = "中枢服务",
        [BB_STR_CONN_HUB_URL]             = "中枢地址",
        [BB_STR_CONN_NODE_ID]             = "设备节点",
        [BB_STR_DND]                      = "夜间免打扰",
        [BB_STR_DND_SUB]                  = "静默模式关闭主动提醒",
        [BB_STR_STATE_CONNECTED]          = "已连接",
        [BB_STR_STATE_OFFLINE]            = "未连接",
        [BB_STR_STATE_ONLINE]             = "在线",
        [BB_STR_STATE_PORTAL_READY]       = "等待配网",
        [BB_STR_STATE_DISCONNECTED]       = "未连接",

        [BB_STR_THEME_HDR]                = "主题配色",
        [BB_STR_THEME_SUB_DEFAULT]        = "定制你的设备主题风格",
        [BB_STR_THEME_COLOR_FMT]          = "当前配色：%s",
        [BB_STR_AVATAR]                   = "外观形象",
        [BB_STR_WARDROBE]                 = "衣橱穿搭",
        [BB_STR_WD_AI_STUDIO]             = "AI 定制工坊",
        [BB_STR_WD_ATMOSPHERE]            = "氛围粒子",
        [BB_STR_WD_AUTO]                  = "自动穿搭",
        [BB_STR_WD_AUTO_SUB]              = "随每日/昼夜与天气自动换装",
        [BB_STR_WD_ITEM_WORN]             = "当前穿戴",
        [BB_STR_WD_ITEM_CRAFTING]         = "AI 定制中...",
        [BB_STR_WD_ITEM_AI_TAP]           = "AI 定制 · 轻触变身",
        [BB_STR_WD_ITEM_TAP]              = "轻触无线变身",
        [BB_STR_WD_TRANSFORMING_FMT]      = "魔法换装中 %u%%",
        [BB_STR_DEMO]                     = "表情互动演示",
        [BB_STR_DEMO_SUB]                 = "自动轮播活体精灵动作",
        [BB_STR_LANGUAGE]                 = "界面语言",

        [BB_STR_ABOUT_DEVICE]             = "关于本机",
        [BB_STR_POWER]                    = "电源重启",
        [BB_STR_POWER_SUB]                = "重新启动本机设备",
        [BB_STR_RESET_DEVICE]             = "重置设备",
        [BB_STR_RESET_DEVICE_SUB]         = "解除配对与令牌",

        [BB_STR_AGENTS_HDR]               = "智能体",
        [BB_STR_DEVICE_STATUS_HDR]        = "设备状态",
        [BB_STR_INFO_HUB]                 = "中枢",
        [BB_STR_INFO_NODE]                = "节点",
        [BB_STR_INFO_URL]                 = "地址",
        [BB_STR_INFO_FW]                  = "固件",
        [BB_STR_BACK_TO_HOME]             = "返回主页",

        [BB_STR_CHATS_HDR]                = "历史对话",
        [BB_STR_CHATS_EMPTY]              = "暂无历史对话。\n点按上方按键即可开始交流。",

        [BB_STR_NOTES_RECORDING]          = "录音中",
        [BB_STR_NOTES_READY]              = "就绪",
        [BB_STR_NOTES_TIMER_FMT]          = "%02u 分  %02u 秒",
        [BB_STR_NOTES_TIMER_ZERO]         = "00 分  00 秒",
        [BB_STR_NOTES_STOP]               = "结束保存",
        [BB_STR_NOTES_START]              = "开始记录",
        [BB_STR_NOTES_HINT]               = "翻转控录 · 短按上键返回",

        [BB_STR_SLIDE_RESET_SUB]          = "清除配网凭证与令牌",
        [BB_STR_SLIDE_REBOOT_SUB]         = "立即重新启动本机设备",
        [BB_STR_SLIDE_TO_RESET]           = "向右滑动重置",
        [BB_STR_SLIDE_TO_REBOOT]          = "向右滑动重启",
        [BB_STR_TAP_AGAIN_RESET]          = "再点一次确认重置",
        [BB_STR_TAP_AGAIN_REBOOT]         = "再点一次确认重启",
        [BB_STR_CANCEL]                   = "取消",

        [BB_STR_TRIAL_80_TITLE_FMT]       = "80 MHz 试运行 · %ds",
        [BB_STR_TRIAL_80_DESC]            = "如果屏幕画面清晰正常、无花屏异常，请点下方保留高频显示；超时将自动安全回退 40 MHz。",
        [BB_STR_TRIAL_80_KEEP]            = "保留 80 MHz",
        [BB_STR_TRIAL_80_REVERT]          = "回退 40 MHz",

        [BB_STR_RISK_HIGH]                = "高危审批",
        [BB_STR_RISK_MEDIUM]              = "中危确认",
        [BB_STR_RISK_CONFIRM]             = "操作确认",
        [BB_STR_APPROVE]                  = "允许执行",
        [BB_STR_DENY]                     = "拒绝执行",

        [BB_STR_THINKING]                 = "思考中...",
        [BB_STR_ERR_BOT_UNAVAILABLE]      = "当前智能体未启用，请检查控制台",
        [BB_STR_ERR_VOICE_STT]            = "语音识别失败，请检查语音配置",
        [BB_STR_ERR_HUB_GENERIC]          = "中枢处理失败，请查看控制台",

        [BB_STR_BENCH_MODAL_TITLE]        = "80 MHz 弹窗压测",
        [BB_STR_BENCH_MODAL_SUMMARY]      = "验证 r=34 精准圆角与 60 FPS 弹簧弹入零撕裂。",
        [BB_STR_BENCH_VOICE_SAMPLE]       = "已检查生产数据库备份状态，服务运行正常，等待指令。",

        [BB_STR_PORTAL_SAVED_TITLE]       = "配网已保存",
        [BB_STR_PORTAL_SAVED_BODY]        = "设备正在连接您填写的 Wi-Fi 并自动通过局域网 mDNS 发现 BotBod 中枢。连接成功后本热点将自动关闭。",
    },
    [BOTBOD_LANG_EN] = {
        [BB_STR_THEME_AMBER]              = "Amber",
        [BB_STR_THEME_VIOLET]             = "Violet",
        [BB_STR_THEME_SKY]                = "Sky",
        [BB_STR_THEME_ROSE]               = "Rose",
        [BB_STR_THEME_MINT]               = "Mint",
        [BB_STR_THEME_SILVER]             = "Silver",

        [BB_STR_SLEEP_NEVER]              = "Never",
        [BB_STR_SLEEP_SEC_FMT]            = "%ds",
        [BB_STR_SLEEP_MIN_FMT]            = "%d min",

        [BB_STR_AVATAR_PIXEL]             = "BotBod Pixel",
        [BB_STR_AVATAR_BOD3D]             = "Bod 3D 466P",
        [BB_STR_AVATAR_JOLLY_LIVE]        = "Jolly 60FPS Live",
        [BB_STR_AVATAR_MOCHI_60]          = "Mochi 60FPS",
        [BB_STR_AVATAR_LUMI_60]           = "Lumi 60FPS",
        [BB_STR_AVATAR_STARLING_60]       = "Starling 60FPS",
        [BB_STR_AVATAR_CUSTOM_60_FMT]     = "%s 60FPS",
        [BB_STR_AVATAR_STARLING_HD]       = "Starling 466P HD",

        [BB_STR_QSPI_80_DESC]             = "80 MHz · Smooth 60FPS",
        [BB_STR_QSPI_40_DESC]             = "40 MHz · Tap to Try 80",
        [BB_STR_LANG_SWITCHED_TOAST]      = "Switched to English",

        [BB_STR_TOAST_SPEAKER_ON]         = "Speaker On",
        [BB_STR_TOAST_SPEAKER_OFF]        = "Speaker Muted",
        [BB_STR_TOAST_MIC_MUTED]          = "Microphone Muted",
        [BB_STR_TOAST_MIC_UNMUTED]        = "Microphone On",
        [BB_STR_TOAST_DND_ON]             = "Do Not Disturb On",
        [BB_STR_TOAST_DND_OFF]            = "Do Not Disturb Off",
        [BB_STR_TOAST_DEMO_ON]            = "Motion Demo On",
        [BB_STR_TOAST_DEMO_OFF]           = "Motion Demo Off",
        [BB_STR_TOAST_THEME_FMT]          = "Theme: %s",
        [BB_STR_TOAST_AVATAR_BOD3D]       = "Avatar: Bod 3D 466P",
        [BB_STR_TOAST_AVATAR_PIXEL]       = "Avatar: BotBod Pixel",
        [BB_STR_TOAST_AVATAR_JOLLY]       = "Avatar: Jolly 60FPS",
        [BB_STR_TOAST_AVATAR_MOCHI]       = "Avatar: Mochi 60FPS",
        [BB_STR_TOAST_AVATAR_LUMI]        = "Avatar: Lumi 60FPS",
        [BB_STR_TOAST_AVATAR_STARLING_60] = "Avatar: Starling 60FPS",
        [BB_STR_TOAST_AVATAR_CUSTOM_FMT]  = "Avatar: %s 60FPS",
        [BB_STR_TOAST_AVATAR_STARLING_HD] = "Avatar: Starling 466P HD",
        [BB_STR_TOAST_QSPI_REVERTING]     = "Reverting to 40 MHz...",
        [BB_STR_TOAST_QSPI_TRYING_80]     = "Trying 80 MHz...",
        [BB_STR_TOAST_QSPI_SAVED_80]      = "80 MHz Saved",
        [BB_STR_TOAST_APPROVAL_SUBMITTING] = "Submitting approval...",
        [BB_STR_TOAST_APPROVAL_OFFLINE]   = "Offline, cannot submit",
        [BB_STR_TOAST_APPROVAL_APPROVED]  = "Action Approved",
        [BB_STR_TOAST_APPROVAL_DEFERRED]  = "Action Deferred",
        [BB_STR_TOAST_APPROVAL_DENIED]    = "Action Denied",
        [BB_STR_TOAST_BTN_APPROVED]       = "Approved via Button",
        [BB_STR_TOAST_BTN_DENIED]         = "Denied via Button",
        [BB_STR_TOAST_PAIRING_CLEARED]    = "Pairing credentials cleared",
        [BB_STR_TOAST_REBOOTING]          = "Rebooting device...",
        [BB_STR_TOAST_NOTE_STARTED]       = "Voice Note Started",
        [BB_STR_TOAST_NOTE_SAVED_FMT]     = "Voice note saved (%02u:%02u)",
        [BB_STR_TOAST_LIVE_VOICE_ON]      = "Live Voice On",
        [BB_STR_TOAST_LIVE_VOICE_OFF]     = "Live Voice Ended",
        [BB_STR_TOAST_WARDROBE_ALREADY]   = "Already wearing this look",
        [BB_STR_TOAST_WARDROBE_CRAFTING]  = "Outfit still crafting...",
        [BB_STR_TOAST_WARDROBE_NEED_HUB]  = "Connect Hub to switch outfit",
        [BB_STR_TOAST_WARDROBE_SWITCHING_FMT] = "Switching: %s",
        [BB_STR_TOAST_WARDROBE_ABORT_FALLBACK] = "Transform failed, reverted to Original",
        [BB_STR_TOAST_WARDROBE_ABORT_KEEP] = "Transform canceled, keeping look",
        [BB_STR_TOAST_BENCH_SMOOTH]       = "80 MHz Stress Test",
        [BB_STR_TOAST_BENCH_CONNECTED]    = "Hub Connected",

        [BB_STR_SETTINGS_HDR]             = "SETTINGS",
        [BB_STR_ROOT_CONNECTIVITY]        = "Connectivity",
        [BB_STR_ROOT_DISPLAY_SOUND]       = "Display & Sound",
        [BB_STR_ROOT_PERSONALIZE]         = "Personalize",
        [BB_STR_ROOT_DEVICE]              = "Device",
        [BB_STR_ROOT_AGENTS]              = "Agents",
        [BB_STR_SUB_CONNECTIVITY_HDR]     = "CONNECTIVITY",
        [BB_STR_SUB_DISPLAY_HDR]          = "DISPLAY",
        [BB_STR_SUB_PERSONALIZE_HDR]      = "PERSONALIZE",
        [BB_STR_SUB_DEVICE_HDR]           = "DEVICE",
        [BB_STR_SUB_WARDROBE_HDR]         = "WARDROBE",

        [BB_STR_BRIGHTNESS]               = "Brightness",
        [BB_STR_VOLUME]                   = "Volume",
        [BB_STR_MIC_GAIN]                 = "Mic Gain",
        [BB_STR_MIC_MUTE]                 = "Mute Microphone",
        [BB_STR_MIC_MUTE_SUB]             = "Block voice & ambient capture",
        [BB_STR_SPEAKER]                  = "Speaker",
        [BB_STR_SPEAKER_SUB]              = "Voice playback & chimes",
        [BB_STR_SCREEN_TIMEOUT]           = "Screen Timeout",
        [BB_STR_SCREEN_TIMEOUT_SUB]       = "Keep screen awake duration",
        [BB_STR_DISPLAY_BUS]              = "Display Bus",

        [BB_STR_CONN_HUB_LINK]            = "Hub Link",
        [BB_STR_CONN_HUB_URL]             = "Hub URL",
        [BB_STR_CONN_NODE_ID]             = "Node ID",
        [BB_STR_DND]                      = "Do Not Disturb",
        [BB_STR_DND_SUB]                  = "Silence proactive alerts",
        [BB_STR_STATE_CONNECTED]          = "Connected",
        [BB_STR_STATE_OFFLINE]            = "Offline",
        [BB_STR_STATE_ONLINE]             = "Online",
        [BB_STR_STATE_PORTAL_READY]       = "Portal Ready",
        [BB_STR_STATE_DISCONNECTED]       = "Disconnected",

        [BB_STR_THEME_HDR]                = "Theme",
        [BB_STR_THEME_SUB_DEFAULT]        = "Customize your device style",
        [BB_STR_THEME_COLOR_FMT]          = "Color: %s",
        [BB_STR_AVATAR]                   = "Avatar",
        [BB_STR_WARDROBE]                 = "Wardrobe",
        [BB_STR_WD_AI_STUDIO]             = "AI Studio",
        [BB_STR_WD_ATMOSPHERE]            = "Atmosphere",
        [BB_STR_WD_AUTO]                  = "Auto Wardrobe",
        [BB_STR_WD_AUTO_SUB]              = "Switch by time & weather",
        [BB_STR_WD_ITEM_WORN]             = "Currently worn",
        [BB_STR_WD_ITEM_CRAFTING]         = "Crafting...",
        [BB_STR_WD_ITEM_AI_TAP]           = "AI Custom · Tap to wear",
        [BB_STR_WD_ITEM_TAP]              = "Tap for wireless transform",
        [BB_STR_WD_TRANSFORMING_FMT]      = "Transforming %u%%",
        [BB_STR_DEMO]                     = "Motion Demo",
        [BB_STR_DEMO_SUB]                 = "Auto-cycle live avatar moods",
        [BB_STR_LANGUAGE]                 = "Language",

        [BB_STR_ABOUT_DEVICE]             = "About Device",
        [BB_STR_POWER]                    = "Power",
        [BB_STR_POWER_SUB]                = "Restart this device",
        [BB_STR_RESET_DEVICE]             = "Reset Device",
        [BB_STR_RESET_DEVICE_SUB]         = "Unpair & clear tokens",

        [BB_STR_AGENTS_HDR]               = "AGENTS",
        [BB_STR_DEVICE_STATUS_HDR]        = "DEVICE STATUS",
        [BB_STR_INFO_HUB]                 = "Hub",
        [BB_STR_INFO_NODE]                = "Node",
        [BB_STR_INFO_URL]                 = "URL",
        [BB_STR_INFO_FW]                  = "FW",
        [BB_STR_BACK_TO_HOME]             = "Back to Home",

        [BB_STR_CHATS_HDR]                = "PAST CHATS",
        [BB_STR_CHATS_EMPTY]              = "No chats yet.\nPress the top button to talk.",

        [BB_STR_NOTES_RECORDING]          = "RECORDING",
        [BB_STR_NOTES_READY]              = "READY",
        [BB_STR_NOTES_TIMER_FMT]          = "%02u MIN  %02u SEC",
        [BB_STR_NOTES_TIMER_ZERO]         = "00 MIN  00 SEC",
        [BB_STR_NOTES_STOP]               = "Stop",
        [BB_STR_NOTES_START]              = "Start",
        [BB_STR_NOTES_HINT]               = "Flip to record · PWR back",

        [BB_STR_SLIDE_RESET_SUB]          = "Clear pairing & access tokens",
        [BB_STR_SLIDE_REBOOT_SUB]         = "Restart your device now",
        [BB_STR_SLIDE_TO_RESET]           = "Slide to Reset",
        [BB_STR_SLIDE_TO_REBOOT]          = "Slide to Reboot",
        [BB_STR_TAP_AGAIN_RESET]          = "Tap Again to Reset",
        [BB_STR_TAP_AGAIN_REBOOT]         = "Tap Again to Reboot",
        [BB_STR_CANCEL]                   = "Cancel",

        [BB_STR_TRIAL_80_TITLE_FMT]       = "80 MHz Trial · %ds",
        [BB_STR_TRIAL_80_DESC]            = "If the screen looks clean with no artifacts, keep 80 MHz. Reverts to 40 MHz on timeout.",
        [BB_STR_TRIAL_80_KEEP]            = "Keep 80 MHz",
        [BB_STR_TRIAL_80_REVERT]          = "Revert 40 MHz",

        [BB_STR_RISK_HIGH]                = "HIGH RISK",
        [BB_STR_RISK_MEDIUM]              = "MEDIUM RISK",
        [BB_STR_RISK_CONFIRM]             = "CONFIRM",
        [BB_STR_APPROVE]                  = "Approve",
        [BB_STR_DENY]                     = "Deny",

        [BB_STR_THINKING]                 = "Thinking...",
        [BB_STR_ERR_BOT_UNAVAILABLE]      = "Bot unavailable, check console",
        [BB_STR_ERR_VOICE_STT]            = "Voice STT failed, check API key",
        [BB_STR_ERR_HUB_GENERIC]          = "Hub error, check console",

        [BB_STR_BENCH_MODAL_TITLE]        = "80 MHz Modal Test",
        [BB_STR_BENCH_MODAL_SUMMARY]      = "Verifying r=34 rounded corners & 60 FPS spring animation.",
        [BB_STR_BENCH_VOICE_SAMPLE]       = "Production database backups look healthy. Ready for your next command.",

        [BB_STR_PORTAL_SAVED_TITLE]       = "Setup Saved",
        [BB_STR_PORTAL_SAVED_BODY]        = "Connecting to your Wi-Fi and discovering your BotBod Hub via mDNS. This hotspot will close automatically once connected.",
    },
};

/* 判断语言标签是否与目标码大小写不敏感匹配（将 '-' 与 '_' 视为等价分隔符） */
static bool lang_tag_exact_ieq(const char *tag, size_t tag_len, const char *ref) {
    if (!tag || !ref) return false;
    size_t i = 0u;
    while (i < tag_len && ref[i] != '\0') {
        unsigned char a = (unsigned char)tag[i];
        unsigned char b = (unsigned char)ref[i];
        if (a == '_') a = '-';
        if (b == '_') b = '-';
        if (tolower(a) != tolower(b)) {
            return false;
        }
        i++;
    }
    return i == tag_len && ref[i] == '\0';
}

static bool lang_tag_prefix_ieq(const char *tag, size_t tag_len, const char *prefix) {
    if (!tag || !prefix) return false;
    size_t i = 0u;
    while (prefix[i] != '\0') {
        if (i >= tag_len) return false;
        unsigned char a = (unsigned char)tag[i];
        unsigned char b = (unsigned char)prefix[i];
        if (a == '_') a = '-';
        if (b == '_') b = '-';
        if (tolower(a) != tolower(b)) {
            return false;
        }
        i++;
    }
    if (i == tag_len) return true;
    return (tag[i] == '-' || tag[i] == '_');
}

bool botbod_i18n_parse_code(const char *code, botbod_lang_t *out_lang) {
    if (!code || code[0] == '\0') {
        return false;
    }
    while (*code == ' ' || *code == '\t') {
        code++;
    }
    size_t len = strlen(code);
    while (len > 0u && (code[len - 1u] == ' ' || code[len - 1u] == '\t' ||
                        code[len - 1u] == '\r' || code[len - 1u] == '\n')) {
        len--;
    }
    if (len == 0u) {
        return false;
    }

    /* 第一轮：优先精确匹配 k_lang_meta 中的标准 BCP-47 代码或短码 */
    for (int i = 0; i < (int)BOTBOD_LANG_COUNT; ++i) {
        if (lang_tag_exact_ieq(code, len, k_lang_meta[i].bcp47_code) ||
            lang_tag_exact_ieq(code, len, k_lang_meta[i].short_code)) {
            if (out_lang) {
                *out_lang = (botbod_lang_t)i;
            }
            return true;
        }
    }

    /* 第二轮：按主语种前缀匹配（兼容 zh-Hans / en-US / en_GB 等地区变体，新增语言自动生效） */
    for (int i = 0; i < (int)BOTBOD_LANG_COUNT; ++i) {
        if (lang_tag_prefix_ieq(code, len, k_lang_meta[i].short_code) ||
            lang_tag_prefix_ieq(code, len, k_lang_meta[i].bcp47_code)) {
            if (out_lang) {
                *out_lang = (botbod_lang_t)i;
            }
            return true;
        }
    }
    return false;
}

/* 解析 RFC 9110 q 权重（0.000 ~ 1.000），返回 0..1000 的整型千分比，非法返回 -1 */
static int parse_q_milli(const char *s, size_t len) {
    while (len > 0u && (*s == ' ' || *s == '\t')) {
        s++;
        len--;
    }
    while (len > 0u && (s[len - 1u] == ' ' || s[len - 1u] == '\t')) {
        len--;
    }
    if (len == 0u) {
        return -1;
    }
    if (s[0] != '0' && s[0] != '1') {
        return -1;
    }
    int whole = s[0] - '0';
    if (len == 1u) {
        return whole * 1000;
    }
    if (s[1] != '.') {
        return -1;
    }
    size_t frac_len = len - 2u;
    if (frac_len == 0u || frac_len > 3u) {
        return -1;
    }
    int frac = 0;
    int scale = 100;
    for (size_t i = 0u; i < frac_len; ++i) {
        if (s[2u + i] < '0' || s[2u + i] > '9') {
            return -1;
        }
        frac += (s[2u + i] - '0') * scale;
        scale /= 10;
    }
    int total = whole * 1000 + frac;
    return (total <= 1000) ? total : -1;
}

botbod_lang_t botbod_i18n_match_accept_language(const char *header, botbod_lang_t fallback) {
    if (fallback < 0 || fallback >= BOTBOD_LANG_COUNT) {
        fallback = BOTBOD_LANG_EN;
    }
    if (!header || header[0] == '\0') {
        return fallback;
    }

    bool has_explicit_tag = false;
    bool has_rejected_lang = false;
    bool rejected[BOTBOD_LANG_COUNT];
    int lang_best_q[BOTBOD_LANG_COUNT];
    int lang_first_order[BOTBOD_LANG_COUNT];
    for (int i = 0; i < (int)BOTBOD_LANG_COUNT; ++i) {
        rejected[i] = false;
        lang_best_q[i] = -1;
        lang_first_order[i] = 0;
    }
    int order_seq = 0;

    const char *p = header;
    while (*p != '\0') {
        order_seq++;
        const char *seg_start = p;
        while (*p != '\0' && *p != ',') {
            p++;
        }
        size_t seg_len = (size_t)(p - seg_start);
        if (*p == ',') {
            p++;
        }

        /* 拆分语言标签与可选分号参数（如 ;q=0.8） */
        const char *semi = memchr(seg_start, ';', seg_len);
        size_t tag_len = semi ? (size_t)(semi - seg_start) : seg_len;
        const char *tag_ptr = seg_start;
        while (tag_len > 0u && (*tag_ptr == ' ' || *tag_ptr == '\t')) {
            tag_ptr++;
            tag_len--;
        }
        while (tag_len > 0u && (tag_ptr[tag_len - 1u] == ' ' || tag_ptr[tag_len - 1u] == '\t')) {
            tag_len--;
        }
        if (tag_len == 0u || (tag_len == 1u && tag_ptr[0] == '*')) {
            continue;
        }

        int q_milli = 1000;
        bool q_valid = true;
        if (semi) {
            const char *param = semi + 1;
            const char *seg_end = seg_start + seg_len;
            while (param < seg_end) {
                const char *p_end = memchr(param, ';', (size_t)(seg_end - param));
                if (!p_end) {
                    p_end = seg_end;
                }
                const char *k = param;
                while (k < p_end && (*k == ' ' || *k == '\t')) {
                    k++;
                }
                if (k + 1 < p_end && (k[0] == 'q' || k[0] == 'Q')) {
                    const char *eq = k + 1;
                    while (eq < p_end && (*eq == ' ' || *eq == '\t')) {
                        eq++;
                    }
                    if (eq < p_end && *eq == '=') {
                        q_milli = parse_q_milli(eq + 1, (size_t)(p_end - (eq + 1)));
                        if (q_milli < 0) {
                            q_valid = false;
                        }
                        break;
                    }
                }
                param = (p_end < seg_end) ? (p_end + 1) : seg_end;
            }
        }
        if (!q_valid) {
            continue;
        }

        char tag_buf[32];
        if (tag_len >= sizeof(tag_buf)) {
            if (q_milli > 0) {
                has_explicit_tag = true;
            }
            continue;
        }
        memcpy(tag_buf, tag_ptr, tag_len);
        tag_buf[tag_len] = '\0';

        botbod_lang_t parsed = BOTBOD_LANG_EN;
        bool is_supported = botbod_i18n_parse_code(tag_buf, &parsed);
        if (q_milli <= 0) {
            if (is_supported) {
                rejected[parsed] = true;
                has_rejected_lang = true;
            }
            continue;
        }

        has_explicit_tag = true;
        if (is_supported) {
            if (q_milli > lang_best_q[parsed]) {
                lang_best_q[parsed] = q_milli;
                lang_first_order[parsed] = order_seq;
            }
        }
    }

    bool matched = false;
    int best_q = -1;
    int best_order = 0;
    botbod_lang_t best_lang = BOTBOD_LANG_EN;
    for (int i = 0; i < (int)BOTBOD_LANG_COUNT; ++i) {
        if (rejected[i] || lang_best_q[i] <= 0) {
            continue;
        }
        if (!matched || lang_best_q[i] > best_q ||
            (lang_best_q[i] == best_q && lang_first_order[i] < best_order)) {
            matched = true;
            best_q = lang_best_q[i];
            best_order = lang_first_order[i];
            best_lang = (botbod_lang_t)i;
        }
    }

    if (matched) {
        return best_lang;
    }
    /* 若客户端通过 q=0 显式拒绝了某个受支持语言，优先回退到未被拒绝的国际英文或其他受支持语言 */
    if (has_rejected_lang) {
        if (!rejected[BOTBOD_LANG_EN]) {
            return BOTBOD_LANG_EN;
        }
        for (int i = 0; i < (int)BOTBOD_LANG_COUNT; ++i) {
            if (!rejected[i]) {
                return (botbod_lang_t)i;
            }
        }
    }
    /* 客户端携带了明确的非支持外语（如 fr-FR/de/ja）时，按国际兜底契约统一回退英文 */
    if (has_explicit_tag) {
        return BOTBOD_LANG_EN;
    }
    return fallback;
}

void botbod_i18n_set_lang(botbod_lang_t lang) {
    if (lang < 0 || lang >= BOTBOD_LANG_COUNT) {
        lang = BOTBOD_LANG_EN;
    }
    atomic_store(&s_cur_lang, (int)lang);
}

botbod_lang_t botbod_i18n_get_lang(void) {
    int v = atomic_load(&s_cur_lang);
    if (v < 0 || v >= (int)BOTBOD_LANG_COUNT) {
        return BOTBOD_LANG_EN;
    }
    return (botbod_lang_t)v;
}

const char *botbod_i18n_get_code(botbod_lang_t lang) {
    if (lang < 0 || lang >= BOTBOD_LANG_COUNT) {
        lang = BOTBOD_LANG_EN;
    }
    return k_lang_meta[lang].short_code;
}

const char *botbod_i18n_get_bcp47(botbod_lang_t lang) {
    if (lang < 0 || lang >= BOTBOD_LANG_COUNT) {
        lang = BOTBOD_LANG_EN;
    }
    return k_lang_meta[lang].bcp47_code;
}

const char *botbod_i18n_get_native_name(botbod_lang_t lang) {
    if (lang < 0 || lang >= BOTBOD_LANG_COUNT) {
        lang = BOTBOD_LANG_EN;
    }
    return k_lang_meta[lang].native_name;
}

botbod_lang_t botbod_i18n_next_lang(botbod_lang_t cur) {
    if (cur < 0 || cur >= BOTBOD_LANG_COUNT) {
        return BOTBOD_LANG_EN;
    }
    return (botbod_lang_t)(((int)cur + 1) % (int)BOTBOD_LANG_COUNT);
}

const char *bb_tr_lang(bb_str_id_t id, botbod_lang_t lang) {
    if (id < 0 || id >= BB_STR_COUNT) {
        return "";
    }
    if (lang >= 0 && lang < BOTBOD_LANG_COUNT) {
        const char *s = k_i18n_table[lang][id];
        if (s && s[0] != '\0') {
            return s;
        }
    }
    /* 未命中时优先回退国际英文，再回退简体中文 */
    const char *en = k_i18n_table[BOTBOD_LANG_EN][id];
    if (en && en[0] != '\0') {
        return en;
    }
    const char *zh = k_i18n_table[BOTBOD_LANG_ZH_CN][id];
    return zh ? zh : "";
}

const char *bb_tr(bb_str_id_t id) {
    return bb_tr_lang(id, botbod_i18n_get_lang());
}
