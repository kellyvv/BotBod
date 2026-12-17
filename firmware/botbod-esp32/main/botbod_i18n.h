/*
 * Copyright (c) BotBod Contributors
 * BotBod ESP32-S3 固件可扩展多语言架构（键值词典 + BCP-47 归一化 + 自动回退）
 *
 * 新增语言仅需三步：
 *   1. 在 botbod_lang_t 中追加语言枚举值；
 *   2. 在 botbod_i18n.c 的元数据表与 k_i18n_table 中补充对应列；
 *   3. 运行 scripts/check_i18n.py 验证全枚举非空与占位符一致。
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include <stdbool.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

/* 固件支持语言枚举（可扩展，不限于中英二元） */
typedef enum {
    BOTBOD_LANG_ZH_CN = 0,
    BOTBOD_LANG_EN = 1,
    BOTBOD_LANG_COUNT
} botbod_lang_t;

/* 编译期出厂默认语言（可通过 -DBOTBOD_DEFAULT_LANG_INIT=BOTBOD_LANG_EN 覆写） */
#ifndef BOTBOD_DEFAULT_LANG_INIT
#define BOTBOD_DEFAULT_LANG_INIT BOTBOD_LANG_ZH_CN
#endif

/* 固件面向用户的全部界面与提示词条键 */
typedef enum {
    /* 主题配色名称 */
    BB_STR_THEME_AMBER = 0,
    BB_STR_THEME_VIOLET,
    BB_STR_THEME_SKY,
    BB_STR_THEME_ROSE,
    BB_STR_THEME_MINT,
    BB_STR_THEME_SILVER,

    /* 自动熄屏与时间格式 */
    BB_STR_SLEEP_NEVER,
    BB_STR_SLEEP_SEC_FMT,
    BB_STR_SLEEP_MIN_FMT,

    /* 外观形象名称 */
    BB_STR_AVATAR_PIXEL,
    BB_STR_AVATAR_BOD3D,
    BB_STR_AVATAR_JOLLY_LIVE,
    BB_STR_AVATAR_MOCHI_60,
    BB_STR_AVATAR_LUMI_60,
    BB_STR_AVATAR_STARLING_60,
    BB_STR_AVATAR_CUSTOM_60_FMT,
    BB_STR_AVATAR_STARLING_HD,

    /* 刷新率与语言显示 */
    BB_STR_QSPI_80_DESC,
    BB_STR_QSPI_40_DESC,
    BB_STR_LANG_SWITCHED_TOAST,

    /* 开关与操作提示 Toast */
    BB_STR_TOAST_SPEAKER_ON,
    BB_STR_TOAST_SPEAKER_OFF,
    BB_STR_TOAST_MIC_MUTED,
    BB_STR_TOAST_MIC_UNMUTED,
    BB_STR_TOAST_DND_ON,
    BB_STR_TOAST_DND_OFF,
    BB_STR_TOAST_DEMO_ON,
    BB_STR_TOAST_DEMO_OFF,
    BB_STR_TOAST_THEME_FMT,
    BB_STR_TOAST_AVATAR_BOD3D,
    BB_STR_TOAST_AVATAR_PIXEL,
    BB_STR_TOAST_AVATAR_JOLLY,
    BB_STR_TOAST_AVATAR_MOCHI,
    BB_STR_TOAST_AVATAR_LUMI,
    BB_STR_TOAST_AVATAR_STARLING_60,
    BB_STR_TOAST_AVATAR_CUSTOM_FMT,
    BB_STR_TOAST_AVATAR_STARLING_HD,
    BB_STR_TOAST_QSPI_REVERTING,
    BB_STR_TOAST_QSPI_TRYING_80,
    BB_STR_TOAST_QSPI_SAVED_80,
    BB_STR_TOAST_APPROVAL_SUBMITTING,
    BB_STR_TOAST_APPROVAL_OFFLINE,
    BB_STR_TOAST_APPROVAL_APPROVED,
    BB_STR_TOAST_APPROVAL_DEFERRED,
    BB_STR_TOAST_APPROVAL_DENIED,
    BB_STR_TOAST_BTN_APPROVED,
    BB_STR_TOAST_BTN_DENIED,
    BB_STR_TOAST_PAIRING_CLEARED,
    BB_STR_TOAST_REBOOTING,
    BB_STR_TOAST_NOTE_STARTED,
    BB_STR_TOAST_NOTE_SAVED_FMT,
    BB_STR_TOAST_LIVE_VOICE_ON,
    BB_STR_TOAST_LIVE_VOICE_OFF,
    BB_STR_TOAST_WARDROBE_ALREADY,
    BB_STR_TOAST_WARDROBE_CRAFTING,
    BB_STR_TOAST_WARDROBE_NEED_HUB,
    BB_STR_TOAST_WARDROBE_SWITCHING_FMT,
    BB_STR_TOAST_WARDROBE_ABORT_FALLBACK,
    BB_STR_TOAST_WARDROBE_ABORT_KEEP,
    BB_STR_TOAST_BENCH_SMOOTH,
    BB_STR_TOAST_BENCH_CONNECTED,

    /* 一级设置主目录与二级子页标题 */
    BB_STR_SETTINGS_HDR,
    BB_STR_ROOT_CONNECTIVITY,
    BB_STR_ROOT_DISPLAY_SOUND,
    BB_STR_ROOT_PERSONALIZE,
    BB_STR_ROOT_DEVICE,
    BB_STR_ROOT_AGENTS,
    BB_STR_SUB_CONNECTIVITY_HDR,
    BB_STR_SUB_DISPLAY_HDR,
    BB_STR_SUB_PERSONALIZE_HDR,
    BB_STR_SUB_DEVICE_HDR,
    BB_STR_SUB_WARDROBE_HDR,

    /* 显示与声音子页 */
    BB_STR_BRIGHTNESS,
    BB_STR_VOLUME,
    BB_STR_MIC_GAIN,
    BB_STR_MIC_MUTE,
    BB_STR_MIC_MUTE_SUB,
    BB_STR_SPEAKER,
    BB_STR_SPEAKER_SUB,
    BB_STR_SCREEN_TIMEOUT,
    BB_STR_SCREEN_TIMEOUT_SUB,
    BB_STR_DISPLAY_BUS,

    /* 连接子页 */
    BB_STR_CONN_HUB_LINK,
    BB_STR_CONN_HUB_URL,
    BB_STR_CONN_NODE_ID,
    BB_STR_DND,
    BB_STR_DND_SUB,
    BB_STR_STATE_CONNECTED,
    BB_STR_STATE_OFFLINE,
    BB_STR_STATE_ONLINE,
    BB_STR_STATE_PORTAL_READY,
    BB_STR_STATE_DISCONNECTED,

    /* 个性化与衣橱穿搭子页 */
    BB_STR_THEME_HDR,
    BB_STR_THEME_SUB_DEFAULT,
    BB_STR_THEME_COLOR_FMT,
    BB_STR_AVATAR,
    BB_STR_WARDROBE,
    BB_STR_WD_AI_STUDIO,
    BB_STR_WD_ATMOSPHERE,
    BB_STR_WD_AUTO,
    BB_STR_WD_AUTO_SUB,
    BB_STR_WD_ITEM_WORN,
    BB_STR_WD_ITEM_CRAFTING,
    BB_STR_WD_ITEM_AI_TAP,
    BB_STR_WD_ITEM_TAP,
    BB_STR_WD_TRANSFORMING_FMT,
    BB_STR_DEMO,
    BB_STR_DEMO_SUB,
    BB_STR_LANGUAGE,

    /* 设备子页 */
    BB_STR_ABOUT_DEVICE,
    BB_STR_POWER,
    BB_STR_POWER_SUB,
    BB_STR_RESET_DEVICE,
    BB_STR_RESET_DEVICE_SUB,

    /* 智能体与设备状态页 */
    BB_STR_AGENTS_HDR,
    BB_STR_DEVICE_STATUS_HDR,
    BB_STR_INFO_HUB,
    BB_STR_INFO_NODE,
    BB_STR_INFO_URL,
    BB_STR_INFO_FW,
    BB_STR_BACK_TO_HOME,

    /* 历史对话页 */
    BB_STR_CHATS_HDR,
    BB_STR_CHATS_EMPTY,

    /* 录音笔记卡 */
    BB_STR_NOTES_RECORDING,
    BB_STR_NOTES_READY,
    BB_STR_NOTES_TIMER_FMT,
    BB_STR_NOTES_TIMER_ZERO,
    BB_STR_NOTES_STOP,
    BB_STR_NOTES_START,
    BB_STR_NOTES_HINT,

    /* 电源重启 / 重置设备滑动确认 */
    BB_STR_SLIDE_RESET_SUB,
    BB_STR_SLIDE_REBOOT_SUB,
    BB_STR_SLIDE_TO_RESET,
    BB_STR_SLIDE_TO_REBOOT,
    BB_STR_TAP_AGAIN_RESET,
    BB_STR_TAP_AGAIN_REBOOT,
    BB_STR_CANCEL,

    /* 80 MHz 试运行弹窗 */
    BB_STR_TRIAL_80_TITLE_FMT,
    BB_STR_TRIAL_80_DESC,
    BB_STR_TRIAL_80_KEEP,
    BB_STR_TRIAL_80_REVERT,

    /* 高危审批与状态 */
    BB_STR_RISK_HIGH,
    BB_STR_RISK_MEDIUM,
    BB_STR_RISK_CONFIRM,
    BB_STR_APPROVE,
    BB_STR_DENY,

    /* 主页思考态与错误兜底提示 */
    BB_STR_THINKING,
    BB_STR_ERR_BOT_UNAVAILABLE,
    BB_STR_ERR_VOICE_STT,
    BB_STR_ERR_HUB_GENERIC,

    /* 基准压测示例文案 */
    BB_STR_BENCH_MODAL_TITLE,
    BB_STR_BENCH_MODAL_SUMMARY,
    BB_STR_BENCH_VOICE_SAMPLE,

    /* 手机 SoftAP 配网保存反馈 */
    BB_STR_PORTAL_SAVED_TITLE,
    BB_STR_PORTAL_SAVED_BODY,

    BB_STR_COUNT
} bb_str_id_t;

/* 解析并归一化语言码（动态遍历语言注册表，支持 zh/zh-CN/zh_CN/en/en-US 等），非法返回 false */
bool botbod_i18n_parse_code(const char *code, botbod_lang_t *out_lang);

/* 按 RFC 9110 Accept-Language 权重解析最佳语言；非支持外语按国际兜底返回 BOTBOD_LANG_EN */
botbod_lang_t botbod_i18n_match_accept_language(const char *header, botbod_lang_t fallback);

/* 设置 / 获取当前激活语言 */
void botbod_i18n_set_lang(botbod_lang_t lang);
botbod_lang_t botbod_i18n_get_lang(void);

/* 获取协议短码（"zh" / "en"）、标准 BCP-47 码（"zh-CN" / "en"）及语言原生名 */
const char *botbod_i18n_get_code(botbod_lang_t lang);
const char *botbod_i18n_get_bcp47(botbod_lang_t lang);
const char *botbod_i18n_get_native_name(botbod_lang_t lang);

/* 按注册顺序循环切换下一种语言 */
botbod_lang_t botbod_i18n_next_lang(botbod_lang_t cur);

/* 按指定语言或当前语言查词条（缺失时依次回退英文与简体中文，永不返回 NULL） */
const char *bb_tr_lang(bb_str_id_t id, botbod_lang_t lang);
const char *bb_tr(bb_str_id_t id);

#ifdef __cplusplus
}
#endif
