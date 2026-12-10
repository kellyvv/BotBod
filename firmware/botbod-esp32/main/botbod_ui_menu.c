/*
 * Copyright (c) BotBod Contributors
 * 微雪 1.75C 466x466 圆屏现代有机界面系统（P0+P1+P2 全量实现）
 * - 纯黑 AMOLED 圆屏美学 + 六色动态主题全链路热联动
 * - 上滑快捷控制面板（精灵上半身 + 40px 实时时钟 + 3 枚主题色有机异形大按钮）
 * - 下滑历史对话页（居中堆叠浅冰白大圆角黑字气泡卡）
 * - 思考无框纯白短词 + 回复态顶部主题微光/分页点/浅冰白回复卡/缩略精灵
 * - 分层设置主目录（深炭灰单行无副标药丸卡）→ 二级纯黑无卡片双行子页
 * - 全主题色录音笔记卡（支持 QMI8658 翻转手势控录）+ 电源/重置滑动确认条
 * - 硬件双条带 60 FPS 位图合成器（38 级平滑渐隐、r=34/r=28 精准圆角、动态主题声波双胶囊）
 * SPDX-License-Identifier: Apache-2.0
 */

#include "board_hal.h"
#include "botbod_app_shared.h"
#include "botbod_core.h"
#include "botbod_disp.h"
#include "botbod_ui_icons.h"
#include "botbod_voice_arc.h"

#include <math.h>
#include <stdatomic.h>
#include <stdio.h>
#include <string.h>

#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "lvgl.h"
#include "lvgl_private.h"

static const char *TAG = "botbod.ui.menu";

/* ---------------- BotBod 圆屏设计系统色板与六色动态主题 ---------------- */
#define UI_COL_BG           0x000000u /* 纯黑 AMOLED 底色，与圆屏玻璃盖板融为一体 */
#define UI_COL_CARD         0x16171Cu /* 一级目录与独立药丸暗炭灰底 */
#define UI_COL_CARD_PRESS   0x24262Eu /* 按压微提亮暗炭灰 */
#define UI_COL_CARD_ACTIVE  0x20222Au /* 选中项柔和亮炭底 */
#define UI_COL_TRACK        0x14151Au /* 滑块暗灰底槽（凸显亮色前景胶囊） */
#define UI_COL_ARC_TRACK    0x1E2028u /* 倒计时弧暗底轨道 */
#define UI_COL_LINE         0x262832u /* 极克制分组细分隔线 */
#define UI_COL_SW_BORDER    0x525563u /* 空心胶囊开关关闭态描边 */
#define UI_COL_SW_KNOB_OFF  0x8E92A0u /* 空心胶囊开关关闭态灰白圆球 */
#define UI_COL_ICE_CARD     0xECF1F8u /* 官方同款浅冰白回复卡与历史对话气泡底 */
#define UI_COL_ICE_USER     0xDCE6F4u /* 历史对话用户气泡淡冰蓝底 */
#define UI_COL_ICE_TEXT     0x111318u /* 浅冰白卡片高对比纯黑墨水字 */
#define UI_COL_PRIMARY      0xF4C430u /* 默认主色：琥珀金 */
#define UI_COL_GOLD         0xF4C430u /* 琥珀金 */
#define UI_COL_DANGER       0xFF5C6Cu /* 柔和警示红 */
#define UI_COL_SUCCESS      0x34C77Bu /* 柔和翡翠绿（对齐整体色系） */
#define UI_COL_TEXT         0xFFFFFFu /* 纯白高对比主文字 */
#define UI_COL_EYEBROW      0xD5D8E2u /* 全大写宽字距眉标浅雾白 */
#define UI_COL_SUBTEXT      0x969AA6u /* 温柔浅雾灰副标题与状态值 */
#define UI_COL_DIM          0x484B56u /* 暗灰未选中圆点与图标 */

typedef struct {
    uint32_t accent;      /* 主题高亮主色 */
    uint32_t deep_accent; /* 同色系深压色（录音笔记按钮/内圆/按压态） */
    uint32_t on_accent;   /* 主题色块内部的反色深炭字/图标色 */
    uint32_t soft_bg;     /* 主题微染暗底 */
    const char *name_zh;
    const char *name_en;
} botbod_theme_spec_t;

#define BOTBOD_THEME_COUNT 6
static const botbod_theme_spec_t k_themes[BOTBOD_THEME_COUNT] = {
    {0xF4C430u, 0xB87716u, 0x16130Au, 0x2B2410u, "琥珀金", "Amber"},
    {0xA78BFAu, 0x6D4CC9u, 0x151124u, 0x241D38u, "紫罗兰", "Violet"},
    {0x68A4FFu, 0x356EC9u, 0x0E1624u, 0x17243Au, "晴空蓝", "Sky"},
    {0xF472B6u, 0xBE3B82u, 0x220F1Au, 0x351928u, "珊瑚粉", "Rose"},
    {0x58D65Cu, 0x2D9634u, 0x0D1F0Fu, 0x162E18u, "翡翠绿", "Mint"},
    {0xB8C2D4u, 0x768196u, 0x13161Cu, 0x22262Eu, "雾银灰", "Silver"},
};
static int s_theme_idx = 0;

static inline uint32_t ui_accent(void) {
    int i = (s_theme_idx >= 0 && s_theme_idx < BOTBOD_THEME_COUNT) ? s_theme_idx : 0;
    return k_themes[i].accent;
}
static inline uint32_t ui_deep_accent(void) {
    int i = (s_theme_idx >= 0 && s_theme_idx < BOTBOD_THEME_COUNT) ? s_theme_idx : 0;
    return k_themes[i].deep_accent;
}
static inline uint32_t ui_on_accent(void) {
    int i = (s_theme_idx >= 0 && s_theme_idx < BOTBOD_THEME_COUNT) ? s_theme_idx : 0;
    return k_themes[i].on_accent;
}
static inline uint32_t ui_accent_soft(void) {
    int i = (s_theme_idx >= 0 && s_theme_idx < BOTBOD_THEME_COUNT) ? s_theme_idx : 0;
    return k_themes[i].soft_bg;
}

/* 16 / 18 / 22 / 28 px 4-bpp RLE+XOR 全量中文字库 + 40 px 8-bpp 大字时钟数字字库（botbod_font_zh.c） */
extern const lv_font_t botbod_font_zh_16;
extern const lv_font_t botbod_font_zh_18;
extern const lv_font_t botbod_font_zh_22;
extern const lv_font_t botbod_font_zh_28;
extern const lv_font_t botbod_font_clock_40;

static inline const lv_font_t *font_16(void) { return &botbod_font_zh_16; }
static inline const lv_font_t *font_18(void) { return &botbod_font_zh_18; }
static inline const lv_font_t *font_22(void) { return &botbod_font_zh_22; }
static inline const lv_font_t *font_28(void) { return &botbod_font_zh_28; }
static inline const lv_font_t *font_clock_40(void) { return &botbod_font_clock_40; }

/* ---------------- 全屏叠加功能视图与分层设置子页枚举 ---------------- */
typedef enum {
    UI_VIEW_NONE = 0,
    UI_VIEW_SHORTCUTS = 1,     /* 主页上滑：快捷控制面板 */
    UI_VIEW_CHATS = 2,         /* 主页下滑：历史对话气泡页 */
    UI_VIEW_NOTES = 3,         /* 全主题色录音笔记卡 */
    UI_VIEW_SLIDE_CONFIRM = 4, /* 电源/重置官方同款滑动确认条 */
} ui_overlay_view_t;

typedef enum {
    SETTINGS_SUB_ROOT = 0,     /* 一级 SETTINGS 目录（深炭灰单行无副标药丸卡） */
    SETTINGS_SUB_CONN = 1,     /* 二级无卡片纯黑：连接与网络 */
    SETTINGS_SUB_DISPLAY = 2,  /* 二级无卡片纯黑：显示与声音 */
    SETTINGS_SUB_PERSONAL = 3, /* 二级无卡片纯黑：个性化与主题 */
    SETTINGS_SUB_DEVICE = 4,   /* 二级无卡片纯黑：设备与电源重置 */
} ui_settings_subpage_t;

static ui_overlay_view_t s_active_overlay_view = UI_VIEW_NONE;
static ui_settings_subpage_t s_settings_subpage = SETTINGS_SUB_ROOT;

/* ---------------- 三页横滑与全局指示点 ---------------- */
static lv_obj_t *s_tileview = NULL;
static lv_obj_t *s_tile_home = NULL;
static lv_obj_t *s_tile_settings = NULL;
static lv_obj_t *s_tile_bots = NULL;
static lv_obj_t *s_dot_bar = NULL;
static lv_obj_t *s_page_dots[3] = {NULL, NULL, NULL};
static int s_active_page_idx = 0;

/* 主页：466x466 形象画布 + 灵动岛 Toast + 思考无框短词 / 浅冰白大圆角回复卡 */
static lv_obj_t *s_canvas = NULL;
static uint16_t *s_canvas_buf = NULL;
static uint16_t *s_canvas_blend_buf = NULL;
static int s_canvas_blend_off_y_q8 = 0;
static uint8_t s_canvas_blend_w32 = 32u;
static uint16_t s_canvas_w = 0;
static uint16_t s_canvas_h = 0;
static int s_last_canvas_offset_y_q8 = 0;
static lv_obj_t *s_top_pill = NULL;
static lv_obj_t *s_status_dot = NULL;
static lv_obj_t *s_top_pill_label = NULL;
static lv_obj_t *s_subtitle_bar = NULL;     /* 兼容浅冰白回复卡与思考无框短词双模式容器 */
static lv_obj_t *s_subtitle_label = NULL;
static lv_obj_t *s_reply_top_chrome = NULL; /* 回复态顶部主题微光 + 分页点 */
static lv_obj_t *s_reply_glow_bar = NULL;
static lv_obj_t *s_reply_dots[3] = {NULL, NULL, NULL};
static bool s_reply_card_mode = false;      /* true=浅冰白回复卡，false=无框纯白思考短词 */
static bool s_thinking_auto_shown = false;
static float s_reply_audio_env = 0.0f;
static uint8_t s_reply_audio_last_q8 = 0u;
static bool s_reply_chrome_dirty = false;
static int32_t s_home_shift_y = 0;
static uint64_t s_last_worker_frame_ms = 0;
static lv_timer_t *s_frame_timer = NULL;
static uint32_t s_base_dot_color = UI_COL_PRIMARY;
static bool s_tile_scrolling = false;
static uint64_t s_sub_auto_hide_ms = 0;

/* 主页右上角贴弧主题色声波双胶囊 */
#ifndef ESP_PLATFORM
static lv_obj_t *s_voice_arc_canvas = NULL;
#endif
static uint32_t *s_voice_arc_base = NULL;
static uint32_t *s_voice_arc_draw = NULL;
static uint8_t s_voice_arc_row_x0[BOTBOD_VOICE_ARC_H];
static uint8_t s_voice_arc_row_x1[BOTBOD_VOICE_ARC_H];
static uint8_t s_voice_arc_mode = BOTBOD_VOICE_ARC_MODE_NONE;
static uint8_t s_voice_arc_target_mode = BOTBOD_VOICE_ARC_MODE_NONE;
static uint32_t s_voice_arc_rendered_theme = 0xFFFFFFFFu;
static uint8_t s_voice_arc_opa = 0u;
static float s_voice_arc_env = 0.0f;
static float s_voice_arc_bars[BOTBOD_VOICE_ARC_BARS] = {0};
static uint64_t s_voice_arc_last_ms = 0;
static bool s_voice_arc_dirty = false;
static bool s_voice_arc_prev_vis = false;
static bool s_voice_arc_force_muted = false;

static inline int ui_round_q8_to_px(int off_y_q8) {
    return (off_y_q8 >= 0) ? ((off_y_q8 + 128) / 256) : ((off_y_q8 - 128) / 256);
}

/* 串口自动化性能压测模式 */
typedef enum {
    BENCH_NONE = 0,
    BENCH_IDLE = 1,
    BENCH_SWIPE = 2,
    BENCH_LIST = 3,
    BENCH_SLIDER = 4,
    BENCH_EXPR = 5,
    BENCH_BOD3D = 6,
    BENCH_PIXEL = 7,
    BENCH_TOAST = 8,
    BENCH_MODAL = 9,
    BENCH_VOICE = 10,
} botbod_bench_mode_t;
static botbod_bench_mode_t s_bench_mode = BENCH_NONE;
static char s_island_normal_text[BOTBOD_DISPLAY_NAME_MAX + 16] = "BotBod";
static bool s_island_expanded = false;

/* 顶层 Toast 60 FPS 位图快照弹簧动效状态 */
static bool s_pill_anim_active = false;
static bool s_pill_anim_hiding = false;
static int32_t s_pill_anim_y = -48;
static int32_t s_pill_prev_y = -48;
static int s_pill_bg_page = -1;

/* 顶层模态弹窗 60 FPS 位图快照弹簧弹入状态 */
static bool s_modal_anim_active = false;
static lv_obj_t *s_modal_anim_overlay = NULL;
static lv_obj_t *s_modal_anim_card = NULL;
static lv_obj_t *s_modal_anim_arc = NULL;
static int32_t s_modal_card_x = 0;
static int32_t s_modal_card_base_y = 0;
static int32_t s_modal_card_w = 0;
static int32_t s_modal_card_h = 0;
static int32_t s_modal_anim_dy = 0;
static int32_t s_modal_prev_dy = 0;
static bool s_modal_snapped = false;
static bool s_modal_first_frame = false;
static bool s_modal_text_dirty = false;
static bool s_modal_anim_finishing = false;

/* 位图合成器 PSRAM 快照缓冲池（扩容至 1536 px 高度，满 16 个智能体零溢出降帧） */
#define UI_COMP_LIST_MAX_H 1536
#define UI_COMP_PILL_MAX_W 260
#define UI_COMP_PILL_MAX_H 48
#define UI_COMP_SUB_MAX_W  320
#define UI_COMP_SUB_MAX_H  172
typedef enum {
    COMP_NONE = 0,
    COMP_SWIPE = 1,
    COMP_LIST_SETTINGS = 2,
    COMP_LIST_BOTS = 3,
} ui_comp_mode_t;
static ui_comp_mode_t s_comp_mode = COMP_NONE;
static uint16_t *s_comp_buf_a = NULL;
static uint16_t *s_comp_buf_b = NULL;
static uint16_t *s_comp_pill_buf = NULL;
static uint16_t *s_comp_sub_buf = NULL;
static int32_t s_comp_pill_x = 0, s_comp_pill_y = 0, s_comp_pill_w = 0, s_comp_pill_h = 0;
static int32_t s_comp_sub_x = 0, s_comp_sub_y = 0, s_comp_sub_w = 0, s_comp_sub_h = 0;
static bool s_comp_pill_dirty = true;
static bool s_comp_sub_dirty = true;
static bool s_comp_home_force_full = true;
static bool s_comp_home_avatar_dirty = false;
static bool s_prev_asleep = false;
static int32_t s_comp_home_y0 = 0;
static int32_t s_comp_home_y1 = 465;
static int s_comp_swipe_left_idx = -1;
static int s_comp_swipe_right_idx = -1;
static bool s_comp_snap_settings_dirty = true;
static bool s_comp_snap_bots_dirty = true;
static bool s_comp_list_overflow[3] = {false, false, false};
static bool s_comp_list_ready = false;
static int32_t s_comp_list_w = 306;
static int32_t s_comp_list_x0 = 80;
static int32_t s_comp_list_h = 466;
static int s_comp_list_page = -1;
static bool s_dots_inited = false;
static char s_bench_prev_pack[BOTBOD_AVATAR_PACK_MAX] = "";
static bool s_bench_prev_demo = false;
static bool s_bench_saved_pack = false;

/* ---------------- 分层设置中心控件指针 ---------------- */
#define BOTBOD_SLEEP_STOPS 5
static lv_obj_t *s_settings_list = NULL;      /* 动态指向当前活跃的 Page 1 列表容器 */
static lv_obj_t *s_settings_root_list = NULL; /* 一级目录列表 */
static lv_obj_t *s_sub_conn_list = NULL;      /* 二级：连接 */
static lv_obj_t *s_sub_display_list = NULL;   /* 二级：显示与声音 */
static lv_obj_t *s_sub_personal_list = NULL;  /* 二级：个性化 */
static lv_obj_t *s_sub_device_list = NULL;    /* 二级：设备 */

static lv_obj_t *s_lbl_settings_hdr = NULL;
static lv_obj_t *s_ico_root_conn = NULL;
static lv_obj_t *s_lbl_root_conn = NULL;
static lv_obj_t *s_ico_root_disp = NULL;
static lv_obj_t *s_lbl_root_disp = NULL;
static lv_obj_t *s_ico_root_pers = NULL;
static lv_obj_t *s_lbl_root_pers = NULL;
static lv_obj_t *s_ico_root_dev = NULL;
static lv_obj_t *s_lbl_root_dev = NULL;
static lv_obj_t *s_ico_root_agents = NULL;
static lv_obj_t *s_lbl_root_agents = NULL;

static lv_obj_t *s_lbl_sub_conn_hdr = NULL;
static lv_obj_t *s_lbl_sub_disp_hdr = NULL;
static lv_obj_t *s_lbl_sub_pers_hdr = NULL;
static lv_obj_t *s_lbl_sub_dev_hdr = NULL;

/* 显示与声音子页控件 */
static lv_obj_t *s_slider_brightness = NULL;
static lv_obj_t *s_cap_brightness = NULL;
static lv_obj_t *s_ico_brightness = NULL;
static lv_obj_t *s_lbl_brightness_name = NULL;
static lv_obj_t *s_lbl_brightness_val = NULL;
static lv_obj_t *s_slider_volume = NULL;
static lv_obj_t *s_cap_volume = NULL;
static lv_obj_t *s_ico_volume = NULL;
static lv_obj_t *s_lbl_volume_name = NULL;
static lv_obj_t *s_lbl_volume_val = NULL;
static lv_obj_t *s_slider_mic = NULL;
static lv_obj_t *s_cap_mic = NULL;
static lv_obj_t *s_ico_mic = NULL;
static lv_obj_t *s_lbl_mic_name = NULL;
static lv_obj_t *s_lbl_mic_val = NULL;
static lv_obj_t *s_lbl_speaker = NULL;
static lv_obj_t *s_lbl_speaker_sub = NULL;
static lv_obj_t *s_sw_speaker = NULL;
static lv_obj_t *s_lbl_sleep_hdr = NULL;
static lv_obj_t *s_lbl_sleep_sub = NULL;
static lv_obj_t *s_sleep_dots[BOTBOD_SLEEP_STOPS] = {NULL};
static lv_obj_t *s_sleep_val_lbls[BOTBOD_SLEEP_STOPS] = {NULL};
static lv_obj_t *s_ico_qspi = NULL;
static lv_obj_t *s_lbl_qspi_title = NULL;
static lv_obj_t *s_btn_qspi_lbl = NULL;

/* 连接子页控件 */
static lv_obj_t *s_ico_conn_wifi = NULL;
static lv_obj_t *s_lbl_conn_wifi_k = NULL;
static lv_obj_t *s_lbl_conn_wifi_v = NULL;
static lv_obj_t *s_ico_conn_hub = NULL;
static lv_obj_t *s_lbl_conn_hub_k = NULL;
static lv_obj_t *s_lbl_conn_hub_v = NULL;
static lv_obj_t *s_lbl_conn_url_k = NULL;
static lv_obj_t *s_lbl_conn_url_v = NULL;
static lv_obj_t *s_lbl_conn_node_k = NULL;
static lv_obj_t *s_lbl_conn_node_v = NULL;
static lv_obj_t *s_lbl_dnd = NULL;
static lv_obj_t *s_lbl_dnd_sub = NULL;
static lv_obj_t *s_sw_dnd = NULL;

/* 个性化子页控件 */
static lv_obj_t *s_lbl_theme_hdr = NULL;
static lv_obj_t *s_lbl_theme_sub = NULL;
static lv_obj_t *s_theme_slots[BOTBOD_THEME_COUNT] = {NULL};
static lv_obj_t *s_theme_swatches[BOTBOD_THEME_COUNT] = {NULL};
static lv_obj_t *s_theme_orbs[BOTBOD_THEME_COUNT] = {NULL};
static lv_obj_t *s_ico_avatar = NULL;
static lv_obj_t *s_lbl_avatar_title = NULL;
static lv_obj_t *s_btn_avatar_lbl = NULL;
static lv_obj_t *s_lbl_demo = NULL;
static lv_obj_t *s_lbl_demo_sub = NULL;
static lv_obj_t *s_sw_demo = NULL;
static lv_obj_t *s_ico_lang = NULL;
static lv_obj_t *s_lbl_lang_title = NULL;
static lv_obj_t *s_btn_lang_lbl = NULL;

/* 设备子页控件 */
static lv_obj_t *s_ico_dev_fw = NULL;
static lv_obj_t *s_lbl_dev_fw_k = NULL;
static lv_obj_t *s_lbl_dev_fw_v = NULL;
static lv_obj_t *s_ico_reboot = NULL;
static lv_obj_t *s_btn_reboot_lbl = NULL;
static lv_obj_t *s_btn_reboot_sub = NULL;
static lv_obj_t *s_ico_reset = NULL;
static lv_obj_t *s_btn_reset_lbl = NULL;
static lv_obj_t *s_btn_reset_sub = NULL;

static bool s_syncing_widgets = false;

/* ---------------- 智能体与连接速览页（Page 2）控件 ---------------- */
#define BOTBOD_UI_MAX_BOT_BTNS 16
static lv_obj_t *s_bots_list = NULL;
static lv_obj_t *s_lbl_bots_hdr = NULL;
static lv_obj_t *s_bot_list_box = NULL;
static lv_obj_t *s_bot_btns[BOTBOD_UI_MAX_BOT_BTNS];
static lv_obj_t *s_bot_icons[BOTBOD_UI_MAX_BOT_BTNS];
static lv_obj_t *s_bot_checks[BOTBOD_UI_MAX_BOT_BTNS];
static size_t s_bot_btn_count = 0;
static uint32_t s_seen_bots_rev = 0;
static lv_obj_t *s_lbl_info_hdr = NULL;
static lv_obj_t *s_ico_info_wifi = NULL;
static lv_obj_t *s_info_k_node = NULL;
static lv_obj_t *s_info_v_node = NULL;
static lv_obj_t *s_info_k_wifi = NULL;
static lv_obj_t *s_info_v_wifi = NULL;
static lv_obj_t *s_info_k_hub = NULL;
static lv_obj_t *s_info_v_hub = NULL;
static lv_obj_t *s_info_dot_hub = NULL;
static lv_obj_t *s_info_k_url = NULL;
static lv_obj_t *s_info_v_url = NULL;
static lv_obj_t *s_info_k_fw = NULL;
static lv_obj_t *s_info_v_fw = NULL;
static lv_obj_t *s_btn_bots_home_lbl = NULL;
static uint64_t s_reset_confirm_until_ms = 0;
static uint64_t s_reboot_confirm_until_ms = 0;
static char s_last_info_sig[384] = "";

/* ---------------- P2 全新架构视图控件 ---------------- */
/* 1. 主页上滑：快捷控制面板 */
static lv_obj_t *s_shortcuts_panel = NULL;
static lv_obj_t *s_sc_avatar_canvas = NULL;
static lv_obj_t *s_sc_clock_lbl = NULL;
static lv_obj_t *s_sc_ico_batt = NULL;
static lv_obj_t *s_sc_ico_wifi = NULL;
static lv_obj_t *s_sc_status_lbl = NULL;
static lv_obj_t *s_sc_btn_bg[3] = {NULL, NULL, NULL};
static lv_obj_t *s_sc_btn_ico[3] = {NULL, NULL, NULL};
static char s_last_clock_str[16] = "";

/* 2. 主页下滑：历史对话气泡页 */
#define BOTBOD_CHAT_HIST_CAP 12
typedef struct {
    bool is_user;
    char text[256];
} botbod_chat_entry_t;
static botbod_chat_entry_t *s_chat_hist = NULL;
static size_t s_chat_hist_count = 0;
static uint32_t s_chat_hist_rev = 0;
static uint32_t s_chat_seen_rev = 0xFFFFFFFFu;
static lv_obj_t *s_chats_panel = NULL;
static lv_obj_t *s_chats_list = NULL;
static lv_obj_t *s_chats_hdr = NULL;
static lv_obj_t *s_chats_body = NULL;

/* 3. 全主题色录音笔记卡 */
static lv_obj_t *s_notes_panel = NULL;
static lv_obj_t *s_notes_card = NULL;
static lv_obj_t *s_notes_left_orb = NULL;
static lv_obj_t *s_notes_dots[5] = {NULL};
static lv_obj_t *s_notes_avatar_ico = NULL;
static lv_obj_t *s_notes_state_lbl = NULL;
static lv_obj_t *s_notes_timer_lbl = NULL;
static lv_obj_t *s_notes_btn = NULL;
static lv_obj_t *s_notes_btn_lbl = NULL;
static lv_obj_t *s_notes_hint_lbl = NULL;
static bool s_notes_recording = false;
static uint64_t s_notes_start_ms = 0;
static uint32_t s_notes_elapsed_sec = 0;
static atomic_bool s_notes_flip_pending = ATOMIC_VAR_INIT(false);

/* 4. 电源/重置官方同款滑动确认条 */
static lv_obj_t *s_slide_panel = NULL;
static lv_obj_t *s_slide_ico = NULL;
static lv_obj_t *s_slide_title = NULL;
static lv_obj_t *s_slide_sub = NULL;
static lv_obj_t *s_slide_track = NULL;
static lv_obj_t *s_slide_hint = NULL;
static lv_obj_t *s_slide_knob = NULL;
static lv_obj_t *s_slide_knob_ico = NULL;
static lv_obj_t *s_slide_cancel_lbl = NULL;
static bool s_slide_is_reset = false; /* false=电源重启，true=重置设备 */
static int32_t s_slide_drag_start_x = 0;
static int32_t s_slide_knob_x = 4;
static bool s_slide_dragging = false;

/* ---------------- 顶层审批弹窗与 80 MHz 试运行弹窗 ---------------- */
static bool s_toast_visible = false;
static lv_obj_t *s_overlay = NULL;
static lv_obj_t *s_approval_arc = NULL;
static lv_obj_t *s_approval_card = NULL;
static lv_obj_t *s_approval_ttl_lbl = NULL;
static int64_t s_approval_total_ms = 30000LL;

static lv_obj_t *s_trial_overlay = NULL;
static lv_obj_t *s_trial_arc = NULL;
static lv_obj_t *s_trial_card = NULL;
static lv_obj_t *s_trial_badge = NULL;
static lv_obj_t *s_trial_ttl_lbl = NULL;
static lv_obj_t *s_trial_desc_lbl = NULL;
static lv_obj_t *s_trial_keep_btn = NULL;
static lv_obj_t *s_trial_keep_lbl = NULL;
static lv_obj_t *s_trial_rev_lbl = NULL;
static uint64_t s_trial_deadline_ms = 0;
static int s_trial_last_sec = -1;
static bool s_trial_reverted = false;
static bool s_approval_relocalize_pending = false;

/* ---------------- 跨线程状态同步缓存 ---------------- */
static StaticSemaphore_t s_sub_mutex_buf;
static SemaphoreHandle_t s_sub_mutex = NULL;
static char s_pending_subtitle[256] = "";
static bool s_subtitle_dirty = false;
static atomic_bool s_settings_dirty = ATOMIC_VAR_INIT(false);
static atomic_bool s_on_home_page = ATOMIC_VAR_INIT(true);
static atomic_bool s_back_btn_pending = ATOMIC_VAR_INIT(false);
static char s_seen_approval_id[BOTBOD_UUID_LEN + 1] = "";
static int64_t s_seen_remain_s = -1;
static char s_seen_risk[16] = "";
static char s_seen_bot[BOTBOD_BOT_ID_MAX + 1] = "";
static uint32_t s_seen_toast_seq = 0;
static uint64_t s_toast_hide_ms = 0;
static uint64_t s_last_info_refresh_ms = 0;
static char s_seen_active_bot[BOTBOD_BOT_ID_MAX + 1] = "";
static char s_seen_lang[8] = "";
static botbod_ui_snapshot_t *s_ui_tick_snap = NULL;
static botbod_ui_approval_item_t *s_ui_touch_decided = NULL;

/* 防拖动误触状态 */
static lv_point_t s_press_pt;
static bool s_dragged = false;

/* 休眠五档离散圆点表（30s / 1min / 3min / 5min / 永不） */
static const int k_sleep_presets[BOTBOD_SLEEP_STOPS] = {30, 60, 180, 300, 0};

/* 共享静态样式表 + 平滑过渡 + 顶部/底部纯黑平滑渐变描述 */
static bool s_styles_inited = false;
static lv_style_t s_st_card;
static lv_style_t s_st_card_press;
static lv_style_t s_st_flat_row;
static lv_style_t s_st_flat_press;
static lv_style_t s_st_lbl_16;
static lv_style_t s_st_lbl_18;
static lv_style_t s_st_lbl_22;
static lv_style_t s_st_lbl_28;
static lv_style_t s_st_dot;
static lv_grad_dsc_t s_grad_fade_top;
static lv_grad_dsc_t s_grad_fade_bot;
static lv_style_transition_dsc_t s_tr_smooth;
static const lv_style_prop_t k_tr_props[] = {
    LV_STYLE_BG_COLOR,
    LV_STYLE_BORDER_COLOR,
    LV_STYLE_BORDER_WIDTH,
    LV_STYLE_TEXT_COLOR,
    0,
};

static void init_shared_styles_once(void) {
    if (s_styles_inited) return;
    s_styles_inited = true;

    lv_style_transition_dsc_init(&s_tr_smooth, k_tr_props, lv_anim_path_ease_out, 150, 0, NULL);

    lv_style_init(&s_st_card);
    lv_style_set_radius(&s_st_card, 28);
    lv_style_set_bg_color(&s_st_card, lv_color_hex(UI_COL_CARD));
    lv_style_set_bg_opa(&s_st_card, LV_OPA_COVER);
    lv_style_set_border_width(&s_st_card, 0);
    lv_style_set_pad_left(&s_st_card, 18);
    lv_style_set_pad_right(&s_st_card, 18);
    lv_style_set_pad_top(&s_st_card, 10);
    lv_style_set_pad_bottom(&s_st_card, 10);
    lv_style_set_pad_column(&s_st_card, 14);
    lv_style_set_transition(&s_st_card, &s_tr_smooth);

    lv_style_init(&s_st_card_press);
    lv_style_set_bg_color(&s_st_card_press, lv_color_hex(UI_COL_CARD_PRESS));
    lv_style_set_bg_opa(&s_st_card_press, LV_OPA_COVER);

    /* 二级子页纯黑无卡片透明行样式（仅按压时柔亮反馈） */
    lv_style_init(&s_st_flat_row);
    lv_style_set_radius(&s_st_flat_row, 20);
    lv_style_set_bg_color(&s_st_flat_row, lv_color_hex(UI_COL_BG));
    lv_style_set_bg_opa(&s_st_flat_row, LV_OPA_TRANSP);
    lv_style_set_border_width(&s_st_flat_row, 0);
    lv_style_set_pad_left(&s_st_flat_row, 8);
    lv_style_set_pad_right(&s_st_flat_row, 8);
    lv_style_set_pad_top(&s_st_flat_row, 9);
    lv_style_set_pad_bottom(&s_st_flat_row, 9);
    lv_style_set_pad_column(&s_st_flat_row, 14);
    lv_style_set_transition(&s_st_flat_row, &s_tr_smooth);

    lv_style_init(&s_st_flat_press);
    lv_style_set_bg_color(&s_st_flat_press, lv_color_hex(UI_COL_CARD));
    lv_style_set_bg_opa(&s_st_flat_press, LV_OPA_COVER);

    lv_style_init(&s_st_lbl_16);
    lv_style_set_text_font(&s_st_lbl_16, font_16());
    lv_style_set_text_color(&s_st_lbl_16, lv_color_hex(UI_COL_SUBTEXT));

    lv_style_init(&s_st_lbl_18);
    lv_style_set_text_font(&s_st_lbl_18, font_18());
    lv_style_set_text_color(&s_st_lbl_18, lv_color_hex(UI_COL_TEXT));

    lv_style_init(&s_st_lbl_22);
    lv_style_set_text_font(&s_st_lbl_22, font_22());
    lv_style_set_text_color(&s_st_lbl_22, lv_color_hex(UI_COL_TEXT));

    lv_style_init(&s_st_lbl_28);
    lv_style_set_text_font(&s_st_lbl_28, font_28());
    lv_style_set_text_color(&s_st_lbl_28, lv_color_hex(UI_COL_TEXT));

    lv_style_init(&s_st_dot);
    lv_style_set_radius(&s_st_dot, LV_RADIUS_CIRCLE);
    lv_style_set_bg_opa(&s_st_dot, LV_OPA_COVER);
    lv_style_set_transition(&s_st_dot, &s_tr_smooth);

    /* LVGL 9 逐像素平滑纯黑垂直渐隐渐变描述（与硬件合成器 38 级二次曲线 100% 同步） */
    memset(&s_grad_fade_top, 0, sizeof(s_grad_fade_top));
    s_grad_fade_top.dir = LV_GRAD_DIR_VER;
    s_grad_fade_top.stops_count = 2;
    s_grad_fade_top.stops[0].color = lv_color_hex(UI_COL_BG);
    s_grad_fade_top.stops[0].opa = LV_OPA_COVER;
    s_grad_fade_top.stops[0].frac = 0;
    s_grad_fade_top.stops[1].color = lv_color_hex(UI_COL_BG);
    s_grad_fade_top.stops[1].opa = LV_OPA_TRANSP;
    s_grad_fade_top.stops[1].frac = 255;

    memset(&s_grad_fade_bot, 0, sizeof(s_grad_fade_bot));
    s_grad_fade_bot.dir = LV_GRAD_DIR_VER;
    s_grad_fade_bot.stops_count = 2;
    s_grad_fade_bot.stops[0].color = lv_color_hex(UI_COL_BG);
    s_grad_fade_bot.stops[0].opa = LV_OPA_TRANSP;
    s_grad_fade_bot.stops[0].frac = 0;
    s_grad_fade_bot.stops[1].color = lv_color_hex(UI_COL_BG);
    s_grad_fade_bot.stops[1].opa = LV_OPA_COVER;
    s_grad_fade_bot.stops[1].frac = 255;
}

/* ---------------- 基础辅助与公共样式构造 ---------------- */

static bool ui_is_en(void) {
    return strcmp(botbod_app_get_lang(), "en") == 0;
}

static void sub_lock(void) {
    if (!s_sub_mutex) {
        s_sub_mutex = xSemaphoreCreateMutexStatic(&s_sub_mutex_buf);
    }
    if (s_sub_mutex) {
        xSemaphoreTake(s_sub_mutex, portMAX_DELAY);
    }
}

static void sub_unlock(void) {
    if (s_sub_mutex) {
        xSemaphoreGive(s_sub_mutex);
    }
}

static void kick_refresh_now(void) {
    lv_display_t *disp = botbod_disp_get_display();
    if (disp) {
        lv_timer_t *rt = lv_display_get_refr_timer(disp);
        if (rt) {
            lv_timer_ready(rt);
        }
    }
}

static void update_on_home_atomic_locked(void) {
    bool is_home = (s_active_page_idx == 0) &&
                   (s_active_overlay_view == UI_VIEW_NONE) &&
                   !s_tile_scrolling &&
                   (!s_overlay || lv_obj_has_flag(s_overlay, LV_OBJ_FLAG_HIDDEN)) &&
                   (!s_trial_overlay || lv_obj_has_flag(s_trial_overlay, LV_OBJ_FLAG_HIDDEN));
    atomic_store(&s_on_home_page, is_home);
}

/* 面向屏幕标签的 UTF-8 安全清洗：按完整码点边界截断，剔除非法字节、控制符、零宽/变体选择符与无字形非 BMP 符号 */
static size_t ui_sanitize_display_text(char *dst, size_t cap, const char *src, bool allow_newline) {
    if (!dst || cap == 0u) {
        return 0u;
    }
    if (!src) {
        dst[0] = '\0';
        return 0u;
    }
    size_t max_len = cap - 1u;
    size_t out = 0u;
    const unsigned char *p = (const unsigned char *)src;
    while (*p != 0u) {
        unsigned char b0 = p[0];
        uint32_t cp = 0u;
        size_t seq = 0u;
        if (b0 < 0x80u) {
            cp = b0;
            seq = 1u;
        } else if (b0 >= 0xC2u && b0 <= 0xDFu && (p[1] & 0xC0u) == 0x80u) {
            cp = ((uint32_t)(b0 & 0x1Fu) << 6) | (uint32_t)(p[1] & 0x3Fu);
            seq = 2u;
        } else if (b0 >= 0xE0u && b0 <= 0xEFu && (p[1] & 0xC0u) == 0x80u &&
                   (p[2] & 0xC0u) == 0x80u) {
            if ((b0 == 0xE0u && p[1] < 0xA0u) || (b0 == 0xEDu && p[1] >= 0xA0u)) {
                p++;
                continue;
            }
            cp = ((uint32_t)(b0 & 0x0Fu) << 12) | ((uint32_t)(p[1] & 0x3Fu) << 6) |
                 (uint32_t)(p[2] & 0x3Fu);
            seq = 3u;
        } else if (b0 >= 0xF0u && b0 <= 0xF4u && (p[1] & 0xC0u) == 0x80u &&
                   (p[2] & 0xC0u) == 0x80u && (p[3] & 0xC0u) == 0x80u) {
            /* 跳过非 BMP 4 字节符号（如 Emoji），避免 16-bit 静态字库渲染成缺字方块 */
            p += 4u;
            continue;
        } else {
            /* 跳过非法/残缺 UTF-8 单字节 */
            p++;
            continue;
        }

        if (cp == '\r') {
            p += seq;
            continue;
        }
        if (cp == '\n') {
            if (!allow_newline) {
                if (out > 0u && dst[out - 1u] != ' ' && out + 1u <= max_len) {
                    dst[out++] = ' ';
                }
                p += seq;
                continue;
            }
        } else if (cp == '\t' || cp == 0x00A0u || cp == 0x3000u) {
            /* 制表符、不间断空格与全角空格规整为标准半角空格 */
            if (out + 1u > max_len) {
                break;
            }
            dst[out++] = ' ';
            p += seq;
            continue;
        } else if (cp < 0x20u || cp == 0x7Fu ||
                   (cp >= 0x200Bu && cp <= 0x200Fu) ||
                   cp == 0x2060u || cp == 0xFE0Eu || cp == 0xFE0Fu || cp == 0xFEFFu) {
            /* 剔除控制符、零宽空格与 Emoji 变体选择符 */
            p += seq;
            continue;
        }

        if (out + seq > max_len) {
            break;
        }
        memcpy(dst + out, p, seq);
        out += seq;
        p += seq;
    }
    dst[out] = '\0';
    return out;
}

static lv_obj_t *make_label(lv_obj_t *parent, const char *text,
                            const lv_font_t *font, uint32_t hex_color) {
    lv_obj_t *lbl = lv_label_create(parent);
    lv_obj_remove_style_all(lbl);
    if (font == font_16()) {
        lv_obj_add_style(lbl, &s_st_lbl_16, 0);
        if (hex_color != UI_COL_SUBTEXT) {
            lv_obj_set_style_text_color(lbl, lv_color_hex(hex_color), 0);
        }
    } else if (font == font_18()) {
        lv_obj_add_style(lbl, &s_st_lbl_18, 0);
        if (hex_color != UI_COL_TEXT) {
            lv_obj_set_style_text_color(lbl, lv_color_hex(hex_color), 0);
        }
    } else if (font == font_22()) {
        lv_obj_add_style(lbl, &s_st_lbl_22, 0);
        if (hex_color != UI_COL_TEXT) {
            lv_obj_set_style_text_color(lbl, lv_color_hex(hex_color), 0);
        }
    } else if (font == font_28()) {
        lv_obj_add_style(lbl, &s_st_lbl_28, 0);
        if (hex_color != UI_COL_TEXT) {
            lv_obj_set_style_text_color(lbl, lv_color_hex(hex_color), 0);
        }
    } else {
        lv_obj_set_style_text_font(lbl, font, 0);
        lv_obj_set_style_text_color(lbl, lv_color_hex(hex_color), 0);
    }
    lv_label_set_text(lbl, text ? text : "");
    return lbl;
}

static lv_obj_t *make_icon(lv_obj_t *parent, const lv_image_dsc_t *dsc, uint32_t hex_color) {
    lv_obj_t *img = lv_image_create(parent);
    lv_obj_remove_style_all(img);
    lv_image_set_src(img, dsc);
    lv_obj_set_style_image_recolor(img, lv_color_hex(hex_color), 0);
    lv_obj_set_style_image_recolor_opa(img, LV_OPA_COVER, 0);
    lv_obj_remove_flag(img, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);
    return img;
}

static void recolor_icon(lv_obj_t *img, uint32_t hex_color) {
    if (img) {
        lv_obj_set_style_image_recolor(img, lv_color_hex(hex_color), 0);
    }
}

static lv_obj_t *make_section_eyebrow(lv_obj_t *parent, const char *text) {
    lv_obj_t *box = lv_obj_create(parent);
    lv_obj_remove_style_all(box);
    lv_obj_set_width(box, lv_pct(100));
    lv_obj_set_height(box, LV_SIZE_CONTENT);
    lv_obj_set_style_pad_top(box, 6, 0);
    lv_obj_set_style_pad_hor(box, 6, 0);
    lv_obj_set_style_pad_row(box, 7, 0);
    lv_obj_set_flex_flow(box, LV_FLEX_FLOW_COLUMN);
    lv_obj_remove_flag(box, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *lbl = make_label(box, text, font_16(), UI_COL_EYEBROW);
    lv_obj_set_style_text_letter_space(lbl, 4, 0);

    lv_obj_t *line = lv_obj_create(box);
    lv_obj_remove_style_all(line);
    lv_obj_set_size(line, lv_pct(100), 1);
    lv_obj_set_style_bg_color(line, lv_color_hex(UI_COL_LINE), 0);
    lv_obj_set_style_bg_opa(line, LV_OPA_COVER, 0);
    lv_obj_remove_flag(line, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);
    return lbl;
}

static lv_obj_t *make_dot(lv_obj_t *parent, int32_t size, uint32_t hex_color) {
    lv_obj_t *dot = lv_obj_create(parent);
    lv_obj_remove_style_all(dot);
    lv_obj_add_style(dot, &s_st_dot, 0);
    lv_obj_set_size(dot, size, size);
    lv_obj_set_style_bg_color(dot, lv_color_hex(hex_color), 0);
    lv_obj_remove_flag(dot, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);
    return dot;
}

static void apply_press_feedback(lv_obj_t *btn, uint32_t normal_bg, uint32_t press_bg) {
    lv_obj_set_style_bg_color(btn, lv_color_hex(normal_bg), LV_PART_MAIN);
    lv_obj_set_style_bg_opa(btn, LV_OPA_COVER, LV_PART_MAIN);
    lv_obj_set_style_bg_color(btn, lv_color_hex(press_bg), LV_PART_MAIN | LV_STATE_PRESSED);
}

static lv_obj_t *make_capsule_row(lv_obj_t *parent, bool clickable) {
    lv_obj_t *row = clickable ? lv_button_create(parent) : lv_obj_create(parent);
    lv_obj_remove_style_all(row);
    lv_obj_add_style(row, &s_st_card, LV_PART_MAIN);
    if (clickable) {
        lv_obj_add_style(row, &s_st_card_press, LV_PART_MAIN | LV_STATE_PRESSED);
    }
    lv_obj_set_width(row, lv_pct(100));
    lv_obj_set_height(row, 60);
    lv_obj_set_flex_flow(row, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(row, LV_FLEX_ALIGN_SPACE_BETWEEN, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_remove_flag(row, LV_OBJ_FLAG_SCROLLABLE);
    return row;
}

/* 一级设置目录专用：深炭灰单行无副标全圆角药丸卡（52px 高度使 5 项在 466P 安全区内 100% 舒展可见零腰斩） */
static lv_obj_t *make_root_dir_pill(lv_obj_t *parent, const lv_image_dsc_t *icon_dsc,
                                    const char *title,
                                    lv_obj_t **out_icon, lv_obj_t **out_title,
                                    lv_event_cb_t cb, void *user_data) {
    lv_obj_t *btn = lv_button_create(parent);
    lv_obj_remove_style_all(btn);
    lv_obj_add_style(btn, &s_st_card, LV_PART_MAIN);
    lv_obj_add_style(btn, &s_st_card_press, LV_PART_MAIN | LV_STATE_PRESSED);
    lv_obj_set_width(btn, lv_pct(100));
    lv_obj_set_height(btn, 52);
    lv_obj_set_style_radius(btn, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_pad_hor(btn, 20, 0);
    lv_obj_set_style_pad_ver(btn, 8, 0);
    lv_obj_set_style_pad_column(btn, 14, 0);
    lv_obj_set_flex_flow(btn, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(btn, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_remove_flag(btn, LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *ico = make_icon(btn, icon_dsc, ui_accent());
    lv_obj_t *tl = make_label(btn, title, font_22(), UI_COL_TEXT);
    lv_obj_set_flex_grow(tl, 1);
    lv_label_set_long_mode(tl, LV_LABEL_LONG_MODE_DOTS);

    if (cb) lv_obj_add_event_cb(btn, cb, LV_EVENT_CLICKED, user_data);
    if (out_icon) *out_icon = ico;
    if (out_title) *out_title = tl;
    return btn;
}

/* 二级子页纯黑底无卡片双行透明列表项（复刻官方 Connectivity / Power / Reset 实拍） */
static lv_obj_t *make_flat_icon_row(lv_obj_t *parent, const lv_image_dsc_t *icon_dsc,
                                    uint32_t icon_hex, const char *title, const char *sub,
                                    lv_obj_t **out_icon, lv_obj_t **out_title, lv_obj_t **out_sub,
                                    bool clickable, lv_event_cb_t cb) {
    lv_obj_t *row = clickable ? lv_button_create(parent) : lv_obj_create(parent);
    lv_obj_remove_style_all(row);
    lv_obj_add_style(row, &s_st_flat_row, LV_PART_MAIN);
    if (clickable) {
        lv_obj_add_style(row, &s_st_flat_press, LV_PART_MAIN | LV_STATE_PRESSED);
    }
    lv_obj_set_width(row, lv_pct(100));
    lv_obj_set_height(row, LV_SIZE_CONTENT);
    lv_obj_set_style_min_height(row, 54, 0);
    lv_obj_set_flex_flow(row, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(row, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_remove_flag(row, LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *ico = NULL;
    if (icon_dsc) {
        ico = make_icon(row, icon_dsc, icon_hex);
    }
    lv_obj_t *col = lv_obj_create(row);
    lv_obj_remove_style_all(col);
    lv_obj_set_height(col, LV_SIZE_CONTENT);
    lv_obj_set_flex_grow(col, 1);
    lv_obj_set_flex_flow(col, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_style_pad_row(col, 2, 0);
    lv_obj_remove_flag(col, LV_OBJ_FLAG_SCROLLABLE | LV_OBJ_FLAG_CLICKABLE);

    lv_obj_t *tl = make_label(col, title, font_22(), UI_COL_TEXT);
    lv_obj_set_width(tl, lv_pct(100));
    lv_label_set_long_mode(tl, LV_LABEL_LONG_MODE_DOTS);

    lv_obj_t *sl = make_label(col, sub, font_16(), UI_COL_SUBTEXT);
    lv_obj_set_width(sl, lv_pct(100));
    lv_label_set_long_mode(sl, LV_LABEL_LONG_MODE_DOTS);

    if (clickable && cb) {
        lv_obj_add_event_cb(row, cb, LV_EVENT_CLICKED, NULL);
    }
    if (out_icon) *out_icon = ico;
    if (out_title) *out_title = tl;
    if (out_sub) *out_sub = sl;
    return row;
}

/* 二级子页顶部轻点返回眉标行（左箭头 + 宽字距标题，点击返回一级目录） */
static lv_obj_t *make_subpage_back_header(lv_obj_t *parent, const char *title,
                                          lv_event_cb_t back_cb) {
    lv_obj_t *btn = lv_button_create(parent);
    lv_obj_remove_style_all(btn);
    lv_obj_set_width(btn, lv_pct(100));
    lv_obj_set_height(btn, 32);
    lv_obj_set_style_radius(btn, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_opa(btn, LV_OPA_TRANSP, 0);
    lv_obj_set_style_bg_color(btn, lv_color_hex(UI_COL_CARD), LV_PART_MAIN | LV_STATE_PRESSED);
    lv_obj_set_style_bg_opa(btn, LV_OPA_COVER, LV_PART_MAIN | LV_STATE_PRESSED);
    lv_obj_set_flex_flow(btn, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(btn, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_style_pad_column(btn, 6, 0);
    lv_obj_remove_flag(btn, LV_OBJ_FLAG_SCROLLABLE);

    (void)make_icon(btn, &botbod_icon_back, UI_COL_SUBTEXT);
    lv_obj_t *lbl = make_label(btn, title, font_16(), UI_COL_EYEBROW);
    lv_obj_set_style_text_letter_space(lbl, 4, 0);
    lv_obj_remove_flag(lbl, LV_OBJ_FLAG_CLICKABLE);
    if (back_cb) {
        lv_obj_add_event_cb(btn, back_cb, LV_EVENT_CLICKED, NULL);
    }
    return lbl;
}

/* 粗药丸滑块自定义绘制回调：强制前景胶囊最小宽 48 px，彻底杜绝 0%~10% 低值时左端反色图标隐身 */
static void on_slider_draw_task_cb(lv_event_t *e) {
    lv_draw_task_t *task = lv_event_get_draw_task(e);
    if (!task || task->type != LV_DRAW_TASK_TYPE_FILL) {
        return;
    }
    lv_draw_dsc_base_t *base = (lv_draw_dsc_base_t *)task->draw_dsc;
    if (!base || base->part != LV_PART_INDICATOR) {
        return;
    }
    lv_obj_t *sl = lv_event_get_target(e);
    lv_area_t coords;
    lv_obj_get_coords(sl, &coords);
    int32_t min_x2 = coords.x1 + 47;
    if (min_x2 > coords.x2) {
        min_x2 = coords.x2;
    }
    if (task->area.x2 < min_x2) {
        task->area.x2 = min_x2;
        if (task->_real_area.x2 < min_x2) {
            task->_real_area.x2 = min_x2;
        }
    }
}

static void on_slider_visual_cb(lv_event_t *e) {
    lv_obj_t *sl = lv_event_get_target(e);
    lv_event_code_t code = lv_event_get_code(e);
    uint32_t accent = ui_accent();
    lv_obj_t *val_lbl = NULL;
    if (sl == s_slider_brightness) {
        val_lbl = s_lbl_brightness_val;
    } else if (sl == s_slider_volume) {
        val_lbl = s_lbl_volume_val;
    } else if (sl == s_slider_mic) {
        val_lbl = s_lbl_mic_val;
    }
    if (code == LV_EVENT_PRESSED) {
        if (val_lbl) {
            lv_obj_set_style_text_color(val_lbl, lv_color_hex(accent), 0);
        }
    } else if (code == LV_EVENT_RELEASED || code == LV_EVENT_PRESS_LOST) {
        if (val_lbl) {
            lv_obj_set_style_text_color(val_lbl, lv_color_hex(UI_COL_SUBTEXT), 0);
        }
        s_comp_snap_settings_dirty = true;
    }
}

/* 圆屏粗药丸滑块：暗底槽 #14151A + 48px 最小圆头前景胶囊底座 + 左端反色高对比图标 */
static lv_obj_t *make_filled_slider_row(lv_obj_t *parent, const lv_image_dsc_t *icon_dsc,
                                        int32_t min_v, int32_t max_v, int32_t init_v,
                                        const char *title_txt, const char *val_txt,
                                        lv_obj_t **out_cap, lv_obj_t **out_icon,
                                        lv_obj_t **out_name_lbl, lv_obj_t **out_val_lbl,
                                        lv_event_cb_t cb) {
    lv_obj_t *wrap = lv_obj_create(parent);
    lv_obj_remove_style_all(wrap);
    lv_obj_set_width(wrap, lv_pct(100));
    lv_obj_set_height(wrap, LV_SIZE_CONTENT);
    lv_obj_set_style_pad_hor(wrap, 8, 0);
    lv_obj_set_style_pad_ver(wrap, 4, 0);
    lv_obj_set_style_pad_row(wrap, 8, 0);
    lv_obj_set_flex_flow(wrap, LV_FLEX_FLOW_COLUMN);
    lv_obj_remove_flag(wrap, LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *hdr = lv_obj_create(wrap);
    lv_obj_remove_style_all(hdr);
    lv_obj_set_width(hdr, lv_pct(100));
    lv_obj_set_height(hdr, LV_SIZE_CONTENT);
    lv_obj_set_flex_flow(hdr, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(hdr, LV_FLEX_ALIGN_SPACE_BETWEEN, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_remove_flag(hdr, LV_OBJ_FLAG_SCROLLABLE | LV_OBJ_FLAG_CLICKABLE);

    lv_obj_t *name_lbl = make_label(hdr, title_txt, font_22(), UI_COL_TEXT);
    lv_obj_t *val_lbl = make_label(hdr, val_txt, font_16(), UI_COL_SUBTEXT);

    lv_obj_t *sl = lv_slider_create(wrap);
    lv_obj_remove_style_all(sl);
    lv_obj_set_size(sl, lv_pct(100), 48);
    lv_slider_set_range(sl, min_v, max_v);
    lv_slider_set_value(sl, init_v, LV_ANIM_OFF);
    lv_obj_set_style_radius(sl, LV_RADIUS_CIRCLE, LV_PART_MAIN);
    lv_obj_set_style_bg_color(sl, lv_color_hex(UI_COL_TRACK), LV_PART_MAIN);
    lv_obj_set_style_bg_opa(sl, LV_OPA_COVER, LV_PART_MAIN);
    lv_obj_set_style_radius(sl, LV_RADIUS_CIRCLE, LV_PART_INDICATOR);
    lv_obj_set_style_bg_color(sl, lv_color_hex(ui_accent()), LV_PART_INDICATOR);
    lv_obj_set_style_bg_opa(sl, LV_OPA_COVER, LV_PART_INDICATOR);
    lv_obj_set_style_bg_opa(sl, LV_OPA_TRANSP, LV_PART_KNOB);
    lv_obj_set_style_pad_all(sl, -24, LV_PART_KNOB);
    lv_obj_set_style_transform_width(sl, -24, LV_PART_KNOB);
    lv_obj_set_style_transform_height(sl, -24, LV_PART_KNOB);
    lv_obj_add_flag(sl, LV_OBJ_FLAG_SEND_DRAW_TASK_EVENTS);
    lv_obj_add_event_cb(sl, on_slider_draw_task_cb, LV_EVENT_DRAW_TASK_ADDED, NULL);
    lv_obj_add_event_cb(sl, on_slider_visual_cb, LV_EVENT_PRESSED, NULL);
    lv_obj_add_event_cb(sl, on_slider_visual_cb, LV_EVENT_RELEASED, NULL);
    lv_obj_add_event_cb(sl, on_slider_visual_cb, LV_EVENT_PRESS_LOST, NULL);
    lv_obj_add_event_cb(sl, cb, LV_EVENT_VALUE_CHANGED, NULL);
    lv_obj_add_event_cb(sl, cb, LV_EVENT_RELEASED, NULL);

    /* 左端 48x48 圆形最小胶囊底座：即使值归零（0%）也能稳稳托住反色图标，零隐身零接缝 */
    lv_obj_t *cap = lv_obj_create(sl);
    lv_obj_remove_style_all(cap);
    lv_obj_set_size(cap, 48, 48);
    lv_obj_align(cap, LV_ALIGN_LEFT_MID, 0, 0);
    lv_obj_set_style_radius(cap, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(cap, lv_color_hex(ui_accent()), 0);
    lv_obj_set_style_bg_opa(cap, LV_OPA_COVER, 0);
    lv_obj_remove_flag(cap, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *ico = make_icon(cap, icon_dsc, ui_on_accent());
    lv_obj_center(ico);

    if (out_cap) *out_cap = cap;
    if (out_icon) *out_icon = ico;
    if (out_name_lbl) *out_name_lbl = name_lbl;
    if (out_val_lbl) *out_val_lbl = val_lbl;
    return sl;
}

/* 平滑无断层纯黑垂直渐隐遮罩（与硬件合成器 100% 同步：顶部 32px 纯黑 + 24px 渐变；底部 44px 纯黑 + 32px 渐变） */
static void add_vertical_fade_masks(lv_obj_t *tile, int32_t list_w) {
    int32_t mask_w = (list_w + 1) & ~1;

    lv_obj_t *top_solid = lv_obj_create(tile);
    lv_obj_remove_style_all(top_solid);
    lv_obj_set_size(top_solid, mask_w, 32);
    lv_obj_align(top_solid, LV_ALIGN_TOP_MID, 0, 0);
    lv_obj_set_style_bg_color(top_solid, lv_color_hex(UI_COL_BG), 0);
    lv_obj_set_style_bg_opa(top_solid, LV_OPA_COVER, 0);
    lv_obj_remove_flag(top_solid, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *top_grad = lv_obj_create(tile);
    lv_obj_remove_style_all(top_grad);
    lv_obj_set_size(top_grad, mask_w, 24);
    lv_obj_align(top_grad, LV_ALIGN_TOP_MID, 0, 32);
    lv_obj_set_style_bg_opa(top_grad, LV_OPA_COVER, 0);
    lv_obj_set_style_bg_grad(top_grad, &s_grad_fade_top, 0);
    lv_obj_remove_flag(top_grad, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *bot_solid = lv_obj_create(tile);
    lv_obj_remove_style_all(bot_solid);
    lv_obj_set_size(bot_solid, mask_w, 44);
    lv_obj_align(bot_solid, LV_ALIGN_BOTTOM_MID, 0, 0);
    lv_obj_set_style_bg_color(bot_solid, lv_color_hex(UI_COL_BG), 0);
    lv_obj_set_style_bg_opa(bot_solid, LV_OPA_COVER, 0);
    lv_obj_remove_flag(bot_solid, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *bot_grad = lv_obj_create(tile);
    lv_obj_remove_style_all(bot_grad);
    lv_obj_set_size(bot_grad, mask_w, 32);
    lv_obj_align(bot_grad, LV_ALIGN_BOTTOM_MID, 0, -44);
    lv_obj_set_style_bg_opa(bot_grad, LV_OPA_COVER, 0);
    lv_obj_set_style_bg_grad(bot_grad, &s_grad_fade_bot, 0);
    lv_obj_remove_flag(bot_grad, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);
}

static void anim_set_w_cb(void *var, int32_t v) {
    lv_obj_set_width((lv_obj_t *)var, v);
}

static void update_page_indicators_locked(int page_idx) {
    if (page_idx < 0) page_idx = 0;
    if (page_idx > 2) page_idx = 2;
    bool use_anim = s_dots_inited && (s_bench_mode == BENCH_NONE) && (page_idx != s_active_page_idx);
    s_active_page_idx = page_idx;
    for (int i = 0; i < 3; ++i) {
        if (!s_page_dots[i]) continue;
        bool active = (i == page_idx);
        int32_t target_w = active ? 22 : 7;
        lv_anim_delete(s_page_dots[i], anim_set_w_cb);
        if (use_anim) {
            int32_t cur_w = lv_obj_get_width(s_page_dots[i]);
            if (cur_w <= 0) cur_w = active ? 7 : 22;
            lv_anim_t a;
            lv_anim_init(&a);
            lv_anim_set_var(&a, s_page_dots[i]);
            lv_anim_set_values(&a, cur_w, target_w);
            lv_anim_set_duration(&a, 180);
            lv_anim_set_path_cb(&a, lv_anim_path_overshoot);
            lv_anim_set_exec_cb(&a, anim_set_w_cb);
            lv_anim_start(&a);
        } else {
            lv_obj_set_size(s_page_dots[i], target_w, 7);
        }
        lv_obj_set_style_bg_color(s_page_dots[i],
                                  lv_color_hex(active ? ui_accent() : UI_COL_DIM), 0);
    }
    s_dots_inited = true;
    if (s_dot_bar) {
        if ((page_idx == 0 && !s_tile_scrolling) || s_active_overlay_view != UI_VIEW_NONE) {
            lv_obj_add_flag(s_dot_bar, LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_remove_flag(s_dot_bar, LV_OBJ_FLAG_HIDDEN);
        }
    }
}

/* ---------------- 文案格式化 ---------------- */

static void format_sleep_short(int sec, char *out, size_t cap) {
    bool en = ui_is_en();
    if (sec <= 0) {
        snprintf(out, cap, en ? "Never" : "永不");
    } else if (sec < 60) {
        snprintf(out, cap, en ? "%ds" : "%d 秒", sec);
    } else {
        snprintf(out, cap, en ? "%d min" : "%d 分钟", sec / 60);
    }
}

static int find_sleep_stop_index(int sec) {
    if (sec <= 0) return BOTBOD_SLEEP_STOPS - 1;
    int best_idx = 0;
    int best_diff = 1000000;
    for (int i = 0; i < BOTBOD_SLEEP_STOPS - 1; ++i) {
        int d = k_sleep_presets[i] - sec;
        if (d < 0) d = -d;
        if (d < best_diff) {
            best_diff = d;
            best_idx = i;
        }
    }
    return best_idx;
}

static void format_avatar_value(const char *pack_id, char *out, size_t cap) {
    bool en = ui_is_en();
    const char *bbdv_id = botbod_avatar_get_bbdv_pack_id();
    if (pack_id && strcmp(pack_id, "botbod-pixel") == 0) {
        snprintf(out, cap, en ? "BotBod Pixel" : "BotBod 像素风");
    } else if (pack_id && strcmp(pack_id, "bod-capsule-3d") == 0) {
        snprintf(out, cap, en ? "Bod 3D 466P" : "胶囊灵体 3D");
    } else if (bbdv_id && strcmp(bbdv_id, "jolly-sprite") == 0) {
        snprintf(out, cap, en ? "Jolly 60FPS Live" : "Jolly 活体精灵 60FPS");
    } else if (bbdv_id && strcmp(bbdv_id, "mochi-plush") == 0) {
        snprintf(out, cap, en ? "Mochi 60FPS" : "Mochi 466P 电影");
    } else if (bbdv_id && strcmp(bbdv_id, "lumi-axolotl") == 0) {
        snprintf(out, cap, en ? "Lumi 60FPS" : "Lumi 466P 电影");
    } else if (bbdv_id && strcmp(bbdv_id, "starling-fluff") == 0) {
        snprintf(out, cap, en ? "Starling 60FPS" : "星椋鸟 466P 电影");
    } else if (bbdv_id && bbdv_id[0] != '\0' && strcmp(bbdv_id, "bod-capsule-3d") != 0) {
        char safe_id[20];
        ui_sanitize_display_text(safe_id, sizeof(safe_id), bbdv_id, false);
        snprintf(out, cap, en ? "%s 60FPS" : "%s 电影", safe_id);
        botbod_utf8_trim_tail_inplace(out, cap);
    } else {
        snprintf(out, cap, en ? "Starling 466P HD" : "星椋鸟 466P 超清");
    }
}

static void format_lang_value(char *out, size_t cap) {
    snprintf(out, cap, ui_is_en() ? "English" : "简体中文");
}

static void format_qspi_value(char *out, size_t cap) {
    uint32_t mhz = botbod_disp_get_qspi_mhz();
    if (ui_is_en()) {
        snprintf(out, cap, mhz >= 80u ? "80 MHz · Smooth 60FPS" : "40 MHz · Tap to Try 80");
    } else {
        snprintf(out, cap, mhz >= 80u ? "80 MHz 高频 · 60FPS" : "40 MHz 标准 · 点此试跑 80");
    }
}

/* ---------------- 60 FPS 位图合成灵动岛与模态弹窗弹簧动效 ---------------- */

static bool ui_comp_ensure_pill_buf(void);
static void ui_comp_release_pill_buf(void);
static int current_tile_index(void);
static void open_overlay_view_locked(ui_overlay_view_t view);
static void close_overlay_view_locked(void);
static void set_settings_subpage_locked(ui_settings_subpage_t sub);

static void anim_set_y_cb(void *var, int32_t v) {
    lv_obj_set_y((lv_obj_t *)var, v);
}

static void pill_anim_set_y_cb(void *var, int32_t v) {
    lv_obj_t *obj = (lv_obj_t *)var;
    s_pill_anim_y = v;
    s_comp_pill_y = v;
    if (obj && (!s_comp_pill_buf || s_comp_pill_dirty)) {
        lv_obj_set_y(obj, v);
    }
    if (atomic_load(&s_on_home_page) && s_canvas) {
        lv_obj_invalidate(s_canvas);
    } else if (s_tileview) {
        lv_obj_invalidate(s_tileview);
    }
    kick_refresh_now();
}

static void pill_show_done_cb(lv_anim_t *a) {
    (void)a;
    s_pill_anim_active = false;
    s_pill_anim_hiding = false;
    s_pill_bg_page = -1;
    if (s_top_pill) {
        lv_obj_align(s_top_pill, LV_ALIGN_TOP_MID, 0, s_pill_anim_y);
    }
    if (!atomic_load(&s_on_home_page) && s_tileview) {
        lv_obj_invalidate(s_tileview);
    }
}

static void modal_anim_set_dy_cb(void *var, int32_t v) {
    (void)var;
    s_modal_anim_dy = v;
    if (s_modal_anim_overlay) {
        lv_obj_invalidate(s_modal_anim_overlay);
    }
    kick_refresh_now();
}

static void stop_modal_anim_locked(bool invalidate_overlay) {
    lv_obj_t *ov = s_modal_anim_overlay;
    if (s_modal_anim_card) {
        lv_anim_delete(s_modal_anim_card, modal_anim_set_dy_cb);
        lv_anim_delete(s_modal_anim_card, anim_set_y_cb);
        lv_obj_align(s_modal_anim_card, LV_ALIGN_CENTER, 0, 0);
    }
    if (s_modal_snapped) {
        s_comp_swipe_left_idx = -1;
        s_comp_swipe_right_idx = -1;
        s_comp_list_ready = false;
        s_pill_bg_page = -1;
    }
    s_modal_anim_active = false;
    s_modal_snapped = false;
    s_modal_first_frame = false;
    s_modal_text_dirty = false;
    s_modal_anim_finishing = false;
    s_modal_anim_overlay = NULL;
    s_modal_anim_card = NULL;
    s_modal_anim_arc = NULL;
    s_modal_anim_dy = 0;
    s_modal_prev_dy = 0;
    if (invalidate_overlay && ov && !lv_obj_has_flag(ov, LV_OBJ_FLAG_HIDDEN)) {
        lv_obj_invalidate(ov);
        kick_refresh_now();
    }
}

static void modal_anim_done_cb(lv_anim_t *a) {
    (void)a;
    if (s_modal_snapped && !s_modal_text_dirty) {
        if (s_modal_prev_dy == 0) {
            stop_modal_anim_locked(false);
            return;
        }
        s_modal_anim_dy = 0;
        s_modal_anim_finishing = true;
        if (s_modal_anim_overlay) {
            lv_obj_invalidate(s_modal_anim_overlay);
        }
        kick_refresh_now();
        return;
    }
    stop_modal_anim_locked(true);
}

static int32_t measure_island_width_for_text(const char *text, int32_t min_w, int32_t max_w) {
    lv_point_t sz = {0, 0};
    lv_text_get_size(&sz, text ? text : "", font_18(), 0, 0, max_w - 54, LV_TEXT_FLAG_NONE);
    int32_t w = sz.x + 54;
    if (w < min_w) w = min_w;
    if (w > max_w) w = max_w;
    return w;
}

static void sync_island_visibility_locked(void) {
    update_on_home_atomic_locked();
    if (s_dot_bar) {
        if ((s_active_page_idx == 0 && !s_tile_scrolling && s_comp_mode == COMP_NONE) ||
            s_active_overlay_view != UI_VIEW_NONE) {
            lv_obj_add_flag(s_dot_bar, LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_remove_flag(s_dot_bar, LV_OBJ_FLAG_HIDDEN);
        }
    }
    if (!s_top_pill) return;
    if (s_island_expanded || s_pill_anim_active) {
        lv_obj_remove_flag(s_top_pill, LV_OBJ_FLAG_HIDDEN);
    } else {
        lv_obj_add_flag(s_top_pill, LV_OBJ_FLAG_HIDDEN);
    }
}

static bool voice_arc_ensure_bufs_locked(void) {
    size_t bytes = (size_t)BOTBOD_VOICE_ARC_W * (size_t)BOTBOD_VOICE_ARC_H * sizeof(uint32_t);
    if (!s_voice_arc_base) {
        s_voice_arc_base = heap_caps_aligned_calloc(16, 1, bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    }
    if (!s_voice_arc_draw) {
        s_voice_arc_draw = heap_caps_aligned_calloc(16, 1, bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    }
    if (!s_voice_arc_base || !s_voice_arc_draw) {
        if (s_voice_arc_base) {
            heap_caps_free(s_voice_arc_base);
            s_voice_arc_base = NULL;
        }
        if (s_voice_arc_draw) {
            heap_caps_free(s_voice_arc_draw);
            s_voice_arc_draw = NULL;
        }
        return false;
    }
    return true;
}

static void voice_arc_release_locked(void) {
    botbod_disp_set_home_voice_arc(NULL, 0, 0, 0, 0, 0u, NULL, NULL);
#ifndef ESP_PLATFORM
    if (s_voice_arc_canvas) {
        lv_obj_add_flag(s_voice_arc_canvas, LV_OBJ_FLAG_HIDDEN);
    }
#endif
    if (s_voice_arc_base) {
        heap_caps_free(s_voice_arc_base);
        s_voice_arc_base = NULL;
    }
    if (s_voice_arc_draw) {
        heap_caps_free(s_voice_arc_draw);
        s_voice_arc_draw = NULL;
    }
    s_voice_arc_mode = BOTBOD_VOICE_ARC_MODE_NONE;
    s_voice_arc_rendered_theme = 0xFFFFFFFFu;
    s_voice_arc_opa = 0u;
    s_voice_arc_env = 0.0f;
    s_voice_arc_dirty = false;
}

/* 60 FPS 驱动右上角贴弧主题色声波双胶囊（8 根短柱 / 静默圆点阵 / 静音斜杠麦克风，随主题实时变色） */
static bool voice_arc_step_locked(uint64_t now_ms, bool allow_visible) {
    uint8_t target = allow_visible ? s_voice_arc_target_mode : BOTBOD_VOICE_ARC_MODE_NONE;
    if (target == BOTBOD_VOICE_ARC_MODE_NONE && s_voice_arc_opa == 0u) {
        if (s_voice_arc_base || s_voice_arc_draw) {
            voice_arc_release_locked();
        }
        return false;
    }

    uint64_t dt_ms = (s_voice_arc_last_ms > 0 && now_ms > s_voice_arc_last_ms)
                         ? (now_ms - s_voice_arc_last_ms)
                         : 16ULL;
    if (dt_ms > 80ULL) dt_ms = 80ULL;
    s_voice_arc_last_ms = now_ms;

    uint32_t theme_hex = ui_accent();
    if (target != BOTBOD_VOICE_ARC_MODE_NONE) {
        if (!voice_arc_ensure_bufs_locked()) {
            return false;
        }
        bool theme_changed = (s_voice_arc_rendered_theme != theme_hex);
        if (s_voice_arc_mode != target || theme_changed) {
            bool need_full_base = (s_voice_arc_mode == BOTBOD_VOICE_ARC_MODE_NONE) || theme_changed;
            s_voice_arc_mode = target;
            s_voice_arc_rendered_theme = theme_hex;
            if (need_full_base) {
                botbod_voice_arc_render_base(s_voice_arc_base, target, theme_hex,
                                             s_voice_arc_row_x0, s_voice_arc_row_x1);
                memcpy(s_voice_arc_draw, s_voice_arc_base,
                       (size_t)BOTBOD_VOICE_ARC_W * (size_t)BOTBOD_VOICE_ARC_H * sizeof(uint32_t));
            } else {
                botbod_voice_arc_update_dot_icon(s_voice_arc_base, s_voice_arc_draw,
                                                 target, theme_hex);
            }
#ifndef ESP_PLATFORM
            if (s_voice_arc_canvas) {
                lv_canvas_set_buffer(s_voice_arc_canvas, s_voice_arc_draw,
                                     BOTBOD_VOICE_ARC_W, BOTBOD_VOICE_ARC_H,
                                     LV_COLOR_FORMAT_ARGB8888);
            }
#endif
        }
        int32_t step = (int32_t)((dt_ms * 255ULL + 65ULL) / 130ULL);
        if (step < 1) step = 1;
        int32_t next_opa = (int32_t)s_voice_arc_opa + step;
        s_voice_arc_opa = (next_opa >= 255) ? 255u : (uint8_t)next_opa;
    } else {
        int32_t step = (int32_t)((dt_ms * 255ULL + 65ULL) / 130ULL);
        if (step < 1) step = 1;
        int32_t next_opa = (int32_t)s_voice_arc_opa - step;
        if (next_opa <= 0) {
            voice_arc_release_locked();
            s_voice_arc_dirty = true;
            return true;
        }
        s_voice_arc_opa = (uint8_t)next_opa;
    }

    if (!s_voice_arc_base || !s_voice_arc_draw) {
        return false;
    }

    float raw_lvl = botbod_board_get_audio_level();
    if (s_bench_mode == BENCH_VOICE) {
        float bt = (float)(now_ms % 10000ULL) * 0.001f;
        raw_lvl = 0.24f + 0.62f * (0.5f + 0.5f * sinf(bt * 6.4f)) * (0.65f + 0.35f * sinf(bt * 2.9f));
    }
    if (s_voice_arc_mode == BOTBOD_VOICE_ARC_MODE_MUTED) {
        raw_lvl = 0.0f;
    }
    if (raw_lvl < 0.0f) raw_lvl = 0.0f;
    if (raw_lvl > 1.0f) raw_lvl = 1.0f;

    /* 静默低电平自然收敛至圆点阵态（bar_norm <= 0.08），人声响起即丝滑拉长成 8 根紧凑短柱 */
    float lifted = (raw_lvl < 0.03f) ? 0.0f : sqrtf(raw_lvl);
    float alpha = (lifted > s_voice_arc_env) ? 0.45f : 0.20f;
    s_voice_arc_env += (lifted - s_voice_arc_env) * alpha;

    static const float k_arch[BOTBOD_VOICE_ARC_BARS] = {
        0.42f, 0.66f, 0.88f, 1.00f, 1.00f, 0.88f, 0.66f, 0.42f
    };
    static const float k_freq[BOTBOD_VOICE_ARC_BARS] = {
        4.5f, 5.9f, 7.2f, 8.3f, 7.6f, 8.7f, 6.4f, 5.1f
    };
    static const float k_phase[BOTBOD_VOICE_ARC_BARS] = {
        0.0f, 0.85f, 1.75f, 2.65f, 0.45f, 1.55f, 2.45f, 3.35f
    };
    float t_sec = (float)(now_ms % 60000ULL) * 0.001f;
    bool silent_dots = (s_voice_arc_env < 0.06f) || (s_voice_arc_mode == BOTBOD_VOICE_ARC_MODE_MUTED);
    for (int i = 0; i < BOTBOD_VOICE_ARC_BARS; ++i) {
        float target_bar;
        if (silent_dots) {
            target_bar = 0.0f;
        } else {
            float w1 = 0.5f + 0.5f * sinf(t_sec * k_freq[i] + k_phase[i]);
            float w2 = 0.5f + 0.5f * sinf(t_sec * (k_freq[i] * 0.57f) + k_phase[i] * 1.7f);
            float mod = 0.58f + 0.42f * (0.65f * w1 + 0.35f * w2);
            target_bar = 0.12f + k_arch[i] * s_voice_arc_env * 0.88f * mod;
            if (target_bar > 1.0f) target_bar = 1.0f;
        }
        s_voice_arc_bars[i] += (target_bar - s_voice_arc_bars[i]) * 0.48f;
    }

    botbod_voice_arc_render_bars(s_voice_arc_base, s_voice_arc_draw, s_voice_arc_bars, theme_hex);
    botbod_disp_set_home_voice_arc(s_voice_arc_draw,
                                   BOTBOD_VOICE_ARC_X, BOTBOD_VOICE_ARC_Y,
                                   BOTBOD_VOICE_ARC_W, BOTBOD_VOICE_ARC_H,
                                   s_voice_arc_opa,
                                   s_voice_arc_row_x0, s_voice_arc_row_x1);

#ifndef ESP_PLATFORM
    if (s_voice_arc_canvas) {
        lv_obj_remove_flag(s_voice_arc_canvas, LV_OBJ_FLAG_HIDDEN);
        lv_obj_set_style_opa(s_voice_arc_canvas, s_voice_arc_opa, 0);
        lv_obj_invalidate(s_voice_arc_canvas);
    }
#endif
    s_voice_arc_dirty = true;
    return true;
}

static void snapshot_top_pill_at_y_locked(int32_t snap_y) {
    if (!s_top_pill || lv_obj_has_flag(s_top_pill, LV_OBJ_FLAG_HIDDEN)) {
        return;
    }
    if (!ui_comp_ensure_pill_buf()) {
        s_comp_pill_dirty = true;
        return;
    }
    int32_t saved_y = lv_obj_get_y(s_top_pill);
    lv_obj_align(s_top_pill, LV_ALIGN_TOP_MID, 0, snap_y);
    int32_t px = 0, py = 0, pw = 0, ph = 0;
    if (botbod_disp_snapshot_obj(s_top_pill, s_comp_pill_buf,
                                 UI_COMP_PILL_MAX_W, UI_COMP_PILL_MAX_H,
                                 &px, &py, &pw, &ph)) {
        s_comp_pill_x = px;
        s_comp_pill_y = saved_y;
        s_comp_pill_w = pw;
        s_comp_pill_h = ph;
        s_comp_pill_dirty = false;
    } else {
        s_comp_pill_dirty = true;
    }
    lv_obj_align(s_top_pill, LV_ALIGN_TOP_MID, 0, saved_y);
}

static void island_collapse_done_cb(lv_anim_t *a) {
    (void)a;
    s_island_expanded = false;
    s_toast_visible = false;
    s_pill_anim_active = false;
    s_pill_anim_hiding = false;
    s_pill_anim_y = -48;
    s_pill_prev_y = -48;
    s_pill_bg_page = -1;
    if (!s_top_pill) return;
    if (s_top_pill_label) {
        lv_label_set_text(s_top_pill_label, s_island_normal_text);
    }
    lv_obj_set_width(s_top_pill, LV_SIZE_CONTENT);
    lv_obj_set_style_border_width(s_top_pill, 0, 0);
    lv_obj_align(s_top_pill, LV_ALIGN_TOP_MID, 0, 22);
    if (s_canvas) {
        lv_obj_align(s_canvas, LV_ALIGN_CENTER, 0, ui_round_q8_to_px(s_last_canvas_offset_y_q8));
    }
    s_comp_pill_dirty = true;
    s_comp_home_force_full = true;
    ui_comp_release_pill_buf();
    sync_island_visibility_locked();
    if (atomic_load(&s_on_home_page) && s_canvas) {
        lv_obj_invalidate(s_canvas);
        kick_refresh_now();
    } else if (s_tileview) {
        lv_obj_invalidate(s_tileview);
        kick_refresh_now();
    }
}

static void show_toast_animated(const char *text, uint32_t dot_hex, uint64_t now_ms) {
    if (!s_top_pill || !s_top_pill_label || !text || !text[0]) return;
    lv_anim_delete(s_top_pill, anim_set_y_cb);
    lv_anim_delete(s_top_pill, anim_set_w_cb);
    lv_anim_delete(s_top_pill, pill_anim_set_y_cb);

    bool was_hidden = lv_obj_has_flag(s_top_pill, LV_OBJ_FLAG_HIDDEN);
    int32_t start_y = was_hidden ? -44 : (s_pill_anim_active ? s_pill_anim_y : lv_obj_get_y(s_top_pill));
    int32_t target_w = measure_island_width_for_text(text, 132, 244);

    if (s_status_dot) {
        lv_obj_set_style_bg_color(s_status_dot, lv_color_hex(dot_hex), 0);
    }
    lv_obj_set_style_border_width(s_top_pill, 0, 0);
    lv_label_set_text(s_top_pill_label, text);
    lv_obj_remove_flag(s_top_pill, LV_OBJ_FLAG_HIDDEN);
    lv_obj_set_width(s_top_pill, target_w);
    lv_obj_align(s_top_pill, LV_ALIGN_TOP_MID, 0, start_y);
    s_comp_pill_dirty = true;

    s_island_expanded = true;
    s_toast_visible = true;
    s_pill_anim_active = true;
    s_pill_anim_hiding = false;
    s_pill_anim_y = start_y;
    s_pill_prev_y = start_y;
    s_comp_pill_y = start_y;
    s_pill_bg_page = -1;
    s_toast_hide_ms = now_ms + 2400ULL;

    lv_anim_t ay;
    lv_anim_init(&ay);
    lv_anim_set_var(&ay, s_top_pill);
    lv_anim_set_values(&ay, start_y, 34);
    lv_anim_set_duration(&ay, 200);
    lv_anim_set_path_cb(&ay, lv_anim_path_overshoot);
    lv_anim_set_exec_cb(&ay, pill_anim_set_y_cb);
    lv_anim_set_completed_cb(&ay, pill_show_done_cb);
    lv_anim_start(&ay);
    kick_refresh_now();
}

static void hide_toast_animated(void) {
    if (!s_top_pill || !s_toast_visible) return;
    lv_anim_delete(s_top_pill, anim_set_y_cb);
    lv_anim_delete(s_top_pill, anim_set_w_cb);
    lv_anim_delete(s_top_pill, pill_anim_set_y_cb);

    int32_t cur_y = s_pill_anim_active ? s_pill_anim_y : lv_obj_get_y(s_top_pill);
    if (!s_comp_pill_buf || s_comp_pill_w <= 0) {
        s_comp_pill_dirty = true;
    }
    s_pill_anim_active = true;
    s_pill_anim_hiding = true;
    s_pill_anim_y = cur_y;
    s_pill_prev_y = cur_y;
    s_comp_pill_y = cur_y;
    s_pill_bg_page = -1;

    lv_anim_t ay;
    lv_anim_init(&ay);
    lv_anim_set_var(&ay, s_top_pill);
    lv_anim_set_values(&ay, cur_y, -48);
    lv_anim_set_duration(&ay, 160);
    lv_anim_set_path_cb(&ay, lv_anim_path_ease_in);
    lv_anim_set_exec_cb(&ay, pill_anim_set_y_cb);
    lv_anim_set_completed_cb(&ay, island_collapse_done_cb);
    lv_anim_start(&ay);
    kick_refresh_now();
}

static void animate_modal_pop_in(lv_obj_t *overlay, lv_obj_t *card, lv_obj_t *arc) {
    if (!card) return;
    stop_modal_anim_locked(false);
    if (s_comp_mode != COMP_NONE || s_tile_scrolling) {
        s_comp_mode = COMP_NONE;
        s_tile_scrolling = false;
        botbod_disp_set_comp_pill_overlay(NULL, 0, 0, 0, 0);
    }

    if (overlay && s_comp_buf_a && s_comp_buf_b) {
        lv_obj_align(card, LV_ALIGN_CENTER, 0, 0);
        s_modal_anim_overlay = overlay;
        s_modal_anim_card = card;
        s_modal_anim_arc = arc;
        s_modal_anim_dy = 28;
        s_modal_prev_dy = 28;
        s_modal_snapped = false;
        s_modal_first_frame = true;
        s_modal_text_dirty = false;
        s_modal_anim_finishing = false;
        s_modal_anim_active = true;

        lv_anim_t a;
        lv_anim_init(&a);
        lv_anim_set_var(&a, card);
        lv_anim_set_values(&a, 28, 0);
        lv_anim_set_duration(&a, 220);
        lv_anim_set_path_cb(&a, lv_anim_path_overshoot);
        lv_anim_set_exec_cb(&a, modal_anim_set_dy_cb);
        lv_anim_set_completed_cb(&a, modal_anim_done_cb);
        lv_anim_start(&a);
        kick_refresh_now();
        return;
    }

    lv_obj_align(card, LV_ALIGN_CENTER, 0, 28);
    lv_anim_t a;
    lv_anim_init(&a);
    lv_anim_set_var(&a, card);
    lv_anim_set_values(&a, 28, 0);
    lv_anim_set_duration(&a, 200);
    lv_anim_set_path_cb(&a, lv_anim_path_overshoot);
    lv_anim_set_exec_cb(&a, anim_set_y_cb);
    lv_anim_start(&a);
}

/* ---------------- 位图合成器：PSRAM 快照池管理与 60 帧硬件直出 ---------------- */

static lv_obj_t *tile_obj_by_index(int idx) {
    if (idx == 1) return s_tile_settings;
    if (idx == 2) return s_tile_bots;
    return s_tile_home;
}

static bool ui_comp_ensure_pill_buf(void) {
    if (!s_comp_pill_buf) {
        size_t bytes = (size_t)UI_COMP_PILL_MAX_W * (size_t)UI_COMP_PILL_MAX_H * sizeof(uint16_t);
        s_comp_pill_buf = heap_caps_aligned_calloc(16, 1, bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    }
    return s_comp_pill_buf != NULL;
}

static void ui_comp_release_pill_buf(void) {
    if (s_comp_pill_buf) {
        heap_caps_free(s_comp_pill_buf);
        s_comp_pill_buf = NULL;
    }
    s_comp_pill_w = 0;
    s_comp_pill_h = 0;
    s_comp_pill_dirty = true;
}

static bool ui_comp_ensure_sub_buf(void) {
    if (!s_comp_sub_buf) {
        size_t bytes = (size_t)UI_COMP_SUB_MAX_W * (size_t)UI_COMP_SUB_MAX_H * sizeof(uint16_t);
        s_comp_sub_buf = heap_caps_aligned_calloc(16, 1, bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    }
    return s_comp_sub_buf != NULL;
}

static void ui_comp_release_sub_buf(void) {
    if (s_comp_sub_buf) {
        heap_caps_free(s_comp_sub_buf);
        s_comp_sub_buf = NULL;
    }
    s_comp_sub_w = 0;
    s_comp_sub_h = 0;
    s_comp_sub_dirty = true;
}

static void ui_comp_alloc_buffers(uint16_t w, uint16_t h, int32_t list_w) {
    size_t page_bytes = (size_t)w * (size_t)h * sizeof(uint16_t);
    size_t strip_bytes = (size_t)list_w * (size_t)UI_COMP_LIST_MAX_H * sizeof(uint16_t);
    size_t buf_b_bytes = (strip_bytes > page_bytes) ? strip_bytes : page_bytes;
    if (!s_comp_buf_a) {
        s_comp_buf_a = heap_caps_aligned_calloc(16, 1, page_bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    }
    if (!s_comp_buf_b) {
        s_comp_buf_b = heap_caps_aligned_calloc(16, 1, buf_b_bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    }
    if (!s_comp_buf_a || !s_comp_buf_b) {
        ESP_LOGW(TAG, "合成器 PSRAM 快照池分配不足，将自动退回常规 LVGL 渲染");
    } else {
        ESP_LOGI(TAG, "位图合成器就绪：A=%uKB B=%uKB (list_w=%d, max_h=%d)",
                 (unsigned)(page_bytes / 1024u), (unsigned)(buf_b_bytes / 1024u),
                 (int)list_w, (int)UI_COMP_LIST_MAX_H);
    }
}

static bool capture_tile_snapshot_locked(int idx, uint16_t *dst) {
    lv_obj_t *tile = tile_obj_by_index(idx);
    if (!tile || !dst || s_canvas_w == 0 || s_canvas_h == 0) {
        return false;
    }
    bool locked_frame = false;
    bool marked_read = false;
    if (idx == 0) {
        if (s_canvas) {
            lv_obj_align(s_canvas, LV_ALIGN_CENTER, 0, ui_round_q8_to_px(s_last_canvas_offset_y_q8));
        }
        if (botbod_avatar_needs_frame_lock()) {
            locked_frame = botbod_avatar_lock_frame(40);
            if (!locked_frame) {
                return false;
            }
        }
        botbod_avatar_mark_display_read(s_canvas_buf, true);
        marked_read = true;
    }
    bool ok = botbod_disp_snapshot_tile(tile, dst, (int32_t)s_canvas_w, (int32_t)s_canvas_h, NULL);
    if (marked_read) {
        botbod_avatar_mark_display_read(s_canvas_buf, false);
    }
    if (locked_frame) {
        botbod_avatar_unlock_frame();
    }
    return ok;
}

static bool ui_compositor_render_cb(void) {
    const int32_t w = (int32_t)s_canvas_w;
    const int32_t h = (int32_t)s_canvas_h;
    if (w <= 0 || h <= 0) {
        return false;
    }

    /* 全屏功能视图（快捷面板 / 历史对话 / 录音笔记 / 滑动确认条）激活时交由 LVGL 精准渲染 */
    if (s_active_overlay_view != UI_VIEW_NONE) {
        return false;
    }

    /* 1. 审批弹窗 / 80 MHz 试运行弹窗 60 FPS 弹簧弹入硬件双条带直出（精确 r=34 圆角裁剪） */
    if (s_modal_anim_active && s_modal_anim_overlay && s_modal_anim_card &&
        !lv_obj_has_flag(s_modal_anim_overlay, LV_OBJ_FLAG_HIDDEN) &&
        s_comp_buf_a && s_comp_buf_b) {
        if (!s_modal_snapped) {
            lv_obj_align(s_modal_anim_card, LV_ALIGN_CENTER, 0, 0);
            int32_t cx = 0, cy = 0, cw = 0, ch = 0;
            bool ok_card = botbod_disp_snapshot_obj(s_modal_anim_card, s_comp_buf_b,
                                                    w, h, &cx, &cy, &cw, &ch);
            bool ok_bg = false;
            if (ok_card) {
                const uint16_t *home_buf = (s_active_page_idx == 0) ? s_canvas_buf : NULL;
                lv_obj_t *bg_tile = home_buf ? NULL : tile_obj_by_index(s_active_page_idx);
                lv_obj_t *bg_extra = home_buf ? NULL : s_dot_bar;
                ok_bg = botbod_disp_snapshot_modal_bg(bg_tile, home_buf, s_last_canvas_offset_y_q8,
                                                      s_modal_anim_arc, bg_extra,
                                                      s_comp_buf_a, w, h);
            }
            if (!ok_card || !ok_bg) {
                stop_modal_anim_locked(false);
                return false;
            }
            s_comp_swipe_left_idx = -1;
            s_comp_swipe_right_idx = -1;
            s_comp_list_ready = false;
            s_pill_bg_page = -1;
            s_modal_card_x = cx;
            s_modal_card_base_y = cy;
            s_modal_card_w = cw;
            s_modal_card_h = ch;
            s_modal_snapped = true;
        }
        int32_t cur_y = s_modal_card_base_y + s_modal_anim_dy;
        int32_t prev_y = s_modal_card_base_y + s_modal_prev_dy;
        int32_t req_y0 = 0;
        int32_t req_y1 = h - 1;
        if (!s_modal_first_frame) {
            req_y0 = (cur_y < prev_y ? cur_y : prev_y) - 2;
            req_y1 = (cur_y > prev_y ? cur_y : prev_y) + s_modal_card_h + 1;
            if (req_y0 < 0) req_y0 = 0;
            if (req_y1 >= h) req_y1 = h - 1;
        }
        /* P0 修复：同步传参 34 匹配 s_approval_card / s_trial_card 真实 r=34 圆角，消除 26~33 行肩部黑边锯齿 */
        bool ok = botbod_disp_present_modal(s_comp_buf_a, s_comp_buf_b,
                                            s_modal_card_x, cur_y,
                                            s_modal_card_w, s_modal_card_h,
                                            34, req_y0, req_y1);
        if (ok) {
            s_modal_prev_dy = s_modal_anim_dy;
            s_modal_first_frame = false;
            if (s_modal_anim_finishing) {
                bool need_redraw = s_modal_text_dirty;
                stop_modal_anim_locked(need_redraw);
            }
        }
        return ok;
    }

    if (s_overlay && !lv_obj_has_flag(s_overlay, LV_OBJ_FLAG_HIDDEN)) {
        return false;
    }
    if (s_trial_overlay && !lv_obj_has_flag(s_trial_overlay, LV_OBJ_FLAG_HIDDEN)) {
        return false;
    }

    /* 2. 主页常态硬件 60 FPS 位图直出（含思考无框短词、浅冰白 r=28 回复卡、顶部动态微光条与底部精灵陪伴） */
    if (s_comp_mode == COMP_NONE && atomic_load(&s_on_home_page) && !s_tile_scrolling &&
        s_canvas_buf &&
        s_tileview && lv_obj_get_scroll_x(s_tileview) == 0 && !lv_obj_is_scrolling(s_tileview)) {
        int32_t req_y0 = h;
        int32_t req_y1 = -1;
        if (s_comp_home_force_full) {
            req_y0 = 0;
            req_y1 = h - 1;
        } else if (s_comp_home_avatar_dirty) {
            req_y0 = s_comp_home_y0;
            req_y1 = s_comp_home_y1;
        }
        if (s_reply_card_mode && s_reply_chrome_dirty) {
            if (26 < req_y0) req_y0 = 26;
            if (48 > req_y1) req_y1 = 48;
        }
        bool pill_vis = (s_top_pill && !lv_obj_has_flag(s_top_pill, LV_OBJ_FLAG_HIDDEN));
        bool sub_vis = (s_subtitle_bar && !lv_obj_has_flag(s_subtitle_bar, LV_OBJ_FLAG_HIDDEN));
        int32_t draw_pill_y = s_pill_anim_active ? s_pill_anim_y : s_comp_pill_y;
        if (pill_vis) {
            if (!ui_comp_ensure_pill_buf()) {
                return false;
            }
            if (s_comp_pill_dirty || s_comp_pill_w <= 0) {
                snapshot_top_pill_at_y_locked(s_island_expanded ? 34 : 22);
                if (s_comp_pill_dirty) {
                    return false;
                }
                draw_pill_y = s_pill_anim_active ? s_pill_anim_y : lv_obj_get_y(s_top_pill);
                s_comp_pill_y = draw_pill_y;
                if (draw_pill_y < req_y0) req_y0 = draw_pill_y;
                if (draw_pill_y + s_comp_pill_h - 1 > req_y1) {
                    req_y1 = draw_pill_y + s_comp_pill_h - 1;
                }
            }
            if (s_pill_anim_active || draw_pill_y != s_pill_prev_y) {
                int32_t py0 = (draw_pill_y < s_pill_prev_y ? draw_pill_y : s_pill_prev_y) - 2;
                int32_t py1 = (draw_pill_y > s_pill_prev_y ? draw_pill_y : s_pill_prev_y) + s_comp_pill_h + 1;
                if (py0 < 0) py0 = 0;
                if (py1 >= h) py1 = h - 1;
                if (py0 < req_y0) req_y0 = py0;
                if (py1 > req_y1) req_y1 = py1;
            }
        } else if (s_comp_pill_buf) {
            ui_comp_release_pill_buf();
        }
        if (sub_vis) {
            if (!ui_comp_ensure_sub_buf()) {
                return false;
            }
            botbod_disp_set_home_sub_mode(s_reply_card_mode ? 1u : 0u);
            if (s_comp_sub_dirty) {
                if (botbod_disp_snapshot_obj(s_subtitle_bar, s_comp_sub_buf,
                                             UI_COMP_SUB_MAX_W, UI_COMP_SUB_MAX_H,
                                             &s_comp_sub_x, &s_comp_sub_y,
                                             &s_comp_sub_w, &s_comp_sub_h)) {
                    s_comp_sub_dirty = false;
                    if (s_comp_sub_y < req_y0) req_y0 = s_comp_sub_y;
                    if (s_comp_sub_y + s_comp_sub_h - 1 > req_y1) {
                        req_y1 = s_comp_sub_y + s_comp_sub_h - 1;
                    }
                }
            }
        } else if (s_comp_sub_buf) {
            ui_comp_release_sub_buf();
        }
        bool cur_arc_vis = (s_voice_arc_draw != NULL && s_voice_arc_opa > 0u);
        if (cur_arc_vis || s_voice_arc_prev_vis || s_voice_arc_dirty) {
            if (BOTBOD_VOICE_ARC_Y < req_y0) req_y0 = BOTBOD_VOICE_ARC_Y;
            if (BOTBOD_VOICE_ARC_Y + BOTBOD_VOICE_ARC_H - 1 > req_y1) {
                req_y1 = BOTBOD_VOICE_ARC_Y + BOTBOD_VOICE_ARC_H - 1;
            }
        }
        static bool s_prev_tap_fx = false;
        static int16_t s_prev_tap_y = 233;
        int16_t cur_tap_x = 0, cur_tap_y = 0;
        uint32_t cur_tap_age = 0u;
        uint8_t cur_tap_combo = 0u;
        bool cur_tap_fx = botbod_avatar_get_tap_fx_state(&cur_tap_x, &cur_tap_y,
                                                         &cur_tap_age, &cur_tap_combo);
        if (cur_tap_fx || s_prev_tap_fx) {
            int32_t ty_min = cur_tap_fx ? (cur_tap_y - 68) : (s_prev_tap_y - 68);
            int32_t ty_max = cur_tap_fx ? (cur_tap_y + 68) : (s_prev_tap_y + 68);
            if (cur_tap_fx && s_prev_tap_fx) {
                if (s_prev_tap_y - 68 < ty_min) ty_min = s_prev_tap_y - 68;
                if (s_prev_tap_y + 68 > ty_max) ty_max = s_prev_tap_y + 68;
            }
            if (ty_min < req_y0) req_y0 = ty_min;
            if (ty_max > req_y1) req_y1 = ty_max;
        }
        if (req_y0 > req_y1) {
            req_y0 = 0;
            req_y1 = h - 1;
        }
        if (req_y0 < 0) req_y0 = 0;
        if (req_y1 >= h) req_y1 = h - 1;
        bool ok = botbod_disp_present_home_blend_q8(
            s_canvas_buf, s_last_canvas_offset_y_q8,
            s_canvas_blend_buf, s_canvas_blend_off_y_q8, s_canvas_blend_w32,
            req_y0, req_y1,
            (pill_vis && s_comp_pill_buf && s_comp_pill_w > 0) ? s_comp_pill_buf : NULL,
            s_comp_pill_x, draw_pill_y, pill_vis ? s_comp_pill_w : 0, pill_vis ? s_comp_pill_h : 0,
            (sub_vis && s_comp_sub_buf && s_comp_sub_w > 0) ? s_comp_sub_buf : NULL,
            s_comp_sub_x, s_comp_sub_y, sub_vis ? s_comp_sub_w : 0, sub_vis ? s_comp_sub_h : 0);
        if (ok) {
            s_comp_home_force_full = false;
            s_comp_home_avatar_dirty = false;
            if (s_canvas_blend_w32 >= 32u) {
                s_canvas_blend_buf = NULL;
            }
            s_prev_tap_fx = cur_tap_fx;
            if (cur_tap_fx) {
                s_prev_tap_y = cur_tap_y;
            }
            s_voice_arc_prev_vis = cur_arc_vis;
            s_voice_arc_dirty = false;
            s_reply_chrome_dirty = false;
            if (pill_vis) {
                s_pill_prev_y = draw_pill_y;
            }
        }
        return ok;
    }

    /* 3. 设置页 / 智能体页上的 Toast 60 FPS 顶部滑入/滑出硬件合成 */
    if (s_comp_mode == COMP_NONE && !atomic_load(&s_on_home_page) && !s_tile_scrolling &&
        s_pill_anim_active && s_top_pill && !lv_obj_has_flag(s_top_pill, LV_OBJ_FLAG_HIDDEN) &&
        s_comp_buf_a && s_tileview && !lv_obj_is_scrolling(s_tileview)) {
        if (!ui_comp_ensure_pill_buf()) {
            return false;
        }
        if (s_comp_pill_dirty || s_comp_pill_w <= 0) {
            snapshot_top_pill_at_y_locked(s_island_expanded ? 34 : 22);
            if (s_comp_pill_dirty || s_comp_pill_w <= 0) {
                return false;
            }
        }
        int cur_page = current_tile_index();
        bool bg_dirty = (s_pill_bg_page != cur_page) ||
                        (cur_page == 1 && s_comp_snap_settings_dirty) ||
                        (cur_page == 2 && s_comp_snap_bots_dirty);
        if (bg_dirty) {
            lv_obj_add_flag(s_top_pill, LV_OBJ_FLAG_HIDDEN);
            lv_obj_t *bg_tile = tile_obj_by_index(cur_page);
            bool snapped = bg_tile && botbod_disp_snapshot_tile(bg_tile, s_comp_buf_a, w, h, s_dot_bar);
            lv_obj_remove_flag(s_top_pill, LV_OBJ_FLAG_HIDDEN);
            if (!snapped) {
                return false;
            }
            s_comp_swipe_left_idx = -1;
            s_pill_bg_page = cur_page;
            if (cur_page == 1) s_comp_snap_settings_dirty = false;
            if (cur_page == 2) s_comp_snap_bots_dirty = false;
        }
        int32_t py0 = bg_dirty ? 0 : ((s_pill_anim_y < s_pill_prev_y ? s_pill_anim_y : s_pill_prev_y) - 2);
        int32_t py1 = bg_dirty ? (h - 1) : ((s_pill_anim_y > s_pill_prev_y ? s_pill_anim_y : s_pill_prev_y) + s_comp_pill_h + 1);
        if (py0 < 0) py0 = 0;
        if (py1 >= h) py1 = h - 1;
        if (py0 > py1) {
            py0 = 0;
            py1 = 95;
        }
        bool ok = botbod_disp_present_home_q8(
            s_comp_buf_a, 0, py0, py1,
            s_comp_pill_buf, s_comp_pill_x, s_pill_anim_y, s_comp_pill_w, s_comp_pill_h,
            NULL, 0, 0, 0, 0);
        if (ok) {
            s_pill_prev_y = s_pill_anim_y;
        }
        return ok;
    }

    if (s_comp_mode == COMP_NONE || !s_comp_buf_a || !s_comp_buf_b) {
        return false;
    }

    bool comp_pill_vis = (s_top_pill && !lv_obj_has_flag(s_top_pill, LV_OBJ_FLAG_HIDDEN));
    if (comp_pill_vis) {
        if (!ui_comp_ensure_pill_buf()) {
            return false;
        }
        if (s_comp_pill_dirty || s_comp_pill_w <= 0) {
            snapshot_top_pill_at_y_locked(s_island_expanded ? 34 : 22);
            if (s_comp_pill_dirty || s_comp_pill_w <= 0) {
                return false;
            }
        }
        int32_t draw_pill_y = s_pill_anim_active ? s_pill_anim_y : lv_obj_get_y(s_top_pill);
        s_comp_pill_y = draw_pill_y;
        s_pill_prev_y = draw_pill_y;
        botbod_disp_set_comp_pill_overlay(s_comp_pill_buf, s_comp_pill_x, draw_pill_y,
                                          s_comp_pill_w, s_comp_pill_h);
    } else {
        botbod_disp_set_comp_pill_overlay(NULL, 0, 0, 0, 0);
    }

    if (s_comp_mode == COMP_SWIPE && s_tileview) {
        int32_t sx = lv_obj_get_scroll_x(s_tileview);
        if (sx < 0) sx = 0;
        if (sx > w * 2) sx = w * 2;
        int left_idx = (int)(sx / w);
        if (left_idx > 1) left_idx = 1;
        int right_idx = left_idx + 1;
        int32_t offset = sx - left_idx * w;
        if (offset < 0) offset = 0;
        if (offset > w) offset = w;

        bool left_dirty = (left_idx == 1 && s_comp_snap_settings_dirty) ||
                          (left_idx == 2 && s_comp_snap_bots_dirty);
        bool right_dirty = (right_idx == 1 && s_comp_snap_settings_dirty) ||
                           (right_idx == 2 && s_comp_snap_bots_dirty);
        size_t page_bytes = (size_t)w * (size_t)s_canvas_h * sizeof(uint16_t);

        if (s_comp_swipe_left_idx != left_idx && s_comp_swipe_right_idx == left_idx && !left_dirty) {
            memcpy(s_comp_buf_a, s_comp_buf_b, page_bytes);
            s_comp_swipe_left_idx = left_idx;
            s_comp_swipe_right_idx = -1;
        } else if (s_comp_swipe_right_idx != right_idx && s_comp_swipe_left_idx == right_idx && !right_dirty) {
            s_comp_list_ready = false;
            memcpy(s_comp_buf_b, s_comp_buf_a, page_bytes);
            s_comp_swipe_right_idx = right_idx;
            s_comp_swipe_left_idx = -1;
        }

        bool need_left = (s_comp_swipe_left_idx != left_idx) || left_dirty;
        bool need_right = (s_comp_swipe_right_idx != right_idx) || right_dirty;

        if (need_left) {
            if (!capture_tile_snapshot_locked(left_idx, s_comp_buf_a)) {
                return false;
            }
            s_comp_swipe_left_idx = left_idx;
            if (left_idx == 1) s_comp_snap_settings_dirty = false;
            if (left_idx == 2) s_comp_snap_bots_dirty = false;
        }
        if (need_right) {
            s_comp_list_ready = false;
            if (!capture_tile_snapshot_locked(right_idx, s_comp_buf_b)) {
                return false;
            }
            s_comp_swipe_right_idx = right_idx;
            if (right_idx == 1) s_comp_snap_settings_dirty = false;
            if (right_idx == 2) s_comp_snap_bots_dirty = false;
        }

        int32_t frac_q8 = (offset * 256) / w;
        return botbod_disp_present_swipe(s_comp_buf_a, s_comp_buf_b,
                                         w - offset, offset,
                                         left_idx, frac_q8);
    }

    if (s_comp_mode == COMP_LIST_SETTINGS || s_comp_mode == COMP_LIST_BOTS) {
        bool is_settings = (s_comp_mode == COMP_LIST_SETTINGS);
        lv_obj_t *list = is_settings ? s_settings_list : s_bots_list;
        int page_idx = is_settings ? 1 : 2;
        bool *dirty = is_settings ? &s_comp_snap_settings_dirty : &s_comp_snap_bots_dirty;
        if (!list) {
            return false;
        }
        if (*dirty) {
            s_comp_list_overflow[page_idx] = false;
        }
        if (s_comp_list_overflow[page_idx]) {
            return false;
        }
        if (!s_comp_list_ready || s_comp_list_page != page_idx || *dirty) {
            s_comp_swipe_left_idx = -1;
            s_comp_swipe_right_idx = -1;
            int32_t ch = 0;
            if (!botbod_disp_snapshot_list_scroll(list, s_comp_buf_b,
                                                  s_comp_list_w, UI_COMP_LIST_MAX_H, &ch)) {
                s_comp_list_overflow[page_idx] = true;
                *dirty = false;
                return false;
            }
            s_comp_list_h = ch;
            s_comp_list_page = page_idx;
            s_comp_list_ready = true;
            *dirty = false;
        }
        int32_t sy = lv_obj_get_scroll_y(list);
        return botbod_disp_present_list(s_comp_buf_b, s_comp_list_w, s_comp_list_h,
                                        s_comp_list_x0, sy, page_idx);
    }
    return false;
}

/* ---------------- 交互事件与上下手势路由 ---------------- */

static void on_any_touch_activity_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
}

/* 主页触摸：区分轻点/揉脸（小幅往返或轻按）、上滑快捷面板、下滑历史对话与左滑设置 */
static int16_t s_pet_start_x = 0;
static int16_t s_pet_start_y = 0;
static int16_t s_pet_last_x = 0;
static int16_t s_pet_last_y = 0;
static int32_t s_pet_path_px = 0;
static int64_t s_pet_press_ms = 0;
static bool s_pet_rub_fired = false;
static bool s_vertical_gesture_fired = false;

static void on_home_touch_press_cb(lv_event_t *e) {
    botbod_app_poke_activity();
    lv_event_code_t code = lv_event_get_code(e);
    lv_indev_t *indev = lv_event_get_indev(e);
    lv_point_t pt = {(int32_t)(s_canvas_w / 2u), (int32_t)(s_canvas_h / 2u)};
    if (indev) {
        lv_indev_get_point(indev, &pt);
    }
    if (code == LV_EVENT_PRESSED) {
        s_pet_start_x = (int16_t)pt.x;
        s_pet_start_y = (int16_t)pt.y;
        s_pet_last_x = (int16_t)pt.x;
        s_pet_last_y = (int16_t)pt.y;
        s_pet_path_px = 0;
        s_pet_press_ms = esp_timer_get_time() / 1000LL;
        s_pet_rub_fired = false;
        s_vertical_gesture_fired = false;
    } else if (code == LV_EVENT_PRESSING) {
        if (s_vertical_gesture_fired || s_tile_scrolling || !s_tileview ||
            lv_obj_get_scroll_x(s_tileview) != 0) {
            return;
        }
        int32_t step = (pt.x > s_pet_last_x ? pt.x - s_pet_last_x : s_pet_last_x - pt.x) +
                       (pt.y > s_pet_last_y ? pt.y - s_pet_last_y : s_pet_last_y - pt.y);
        s_pet_path_px += step;
        s_pet_last_x = (int16_t)pt.x;
        s_pet_last_y = (int16_t)pt.y;

        int32_t dx = pt.x - s_pet_start_x;
        int32_t dy = pt.y - s_pet_start_y;
        int32_t abs_dx = dx < 0 ? -dx : dx;
        int32_t abs_dy = dy < 0 ? -dy : dy;
        int64_t now_ms = esp_timer_get_time() / 1000LL;
        int64_t hold_ms = now_ms - s_pet_press_ms;

        /* 优先识别明确的单向纵向手势（附加直线度约束防止快速揉脸误触）：上滑快捷面板，下滑历史对话 */
        if (!s_pet_rub_fired && abs_dy >= 52 && abs_dy > (abs_dx * 3) / 2 &&
            s_pet_path_px <= abs_dy * 2 + 24) {
            s_vertical_gesture_fired = true;
            if (dy < 0) {
                open_overlay_view_locked(UI_VIEW_SHORTCUTS);
            } else {
                open_overlay_view_locked(UI_VIEW_CHATS);
            }
            return;
        }

        /* 单向水平拖动留给三页横滑翻页 */
        bool horizontal_swipe_intent = (abs_dx > 18 && abs_dx > abs_dy * 2 && s_pet_path_px < abs_dx * 2 + 12);
        if (horizontal_swipe_intent) {
            return;
        }
        /* 小幅往返揉搓或静止长按触发活体精灵揉脸撒娇 */
        bool is_rub_motion = (s_pet_path_px >= 32 && abs_dx <= 34 && abs_dy <= 42 &&
                              s_pet_path_px >= abs_dy * 2 + 12);
        bool is_gentle_hold = (hold_ms >= 380LL && abs_dx <= 16 && abs_dy <= 16);
        if (!s_pet_rub_fired && ((hold_ms >= 200LL && is_rub_motion) || is_gentle_hold)) {
            s_pet_rub_fired = true;
            s_pet_press_ms = now_ms;
            s_pet_path_px = 0;
            botbod_avatar_trigger_pet((int16_t)pt.x, (int16_t)pt.y, true);
            kick_refresh_now();
        } else if (s_pet_rub_fired && hold_ms >= 1900LL && s_pet_path_px >= 36 && abs_dx <= 44) {
            s_pet_press_ms = now_ms;
            s_pet_path_px = 0;
            botbod_avatar_trigger_pet((int16_t)pt.x, (int16_t)pt.y, true);
            kick_refresh_now();
        }
    } else if (code == LV_EVENT_RELEASED || code == LV_EVENT_PRESS_LOST) {
        s_pet_rub_fired = false;
        if (code == LV_EVENT_PRESS_LOST) {
            s_vertical_gesture_fired = false;
        }
    }
}

static int current_tile_index(void) {
    if (!s_tileview) return 0;
    lv_obj_t *act = lv_tileview_get_tile_active(s_tileview);
    if (act == s_tile_settings) return 1;
    if (act == s_tile_bots) return 2;
    return 0;
}

/* P0 修复：清除列表按压高亮态时，绝不破坏三条滑块数值标签的颜色与 Flex 对齐布局 */
static void clear_list_pressed_visuals_locked(lv_obj_t *list) {
    if (!list) return;
    uint32_t cnt = lv_obj_get_child_count(list);
    for (uint32_t i = 0; i < cnt; ++i) {
        lv_obj_t *ch = lv_obj_get_child(list, (int32_t)i);
        if (!ch) continue;
        lv_obj_remove_state(ch, LV_STATE_PRESSED);
        uint32_t gcnt = lv_obj_get_child_count(ch);
        for (uint32_t j = 0; j < gcnt; ++j) {
            lv_obj_t *gc = lv_obj_get_child(ch, (int32_t)j);
            if (gc) lv_obj_remove_state(gc, LV_STATE_PRESSED);
        }
    }
    if (list == s_sub_display_list) {
        lv_obj_t *lbls[3] = {s_lbl_brightness_val, s_lbl_volume_val, s_lbl_mic_val};
        for (int k = 0; k < 3; ++k) {
            if (lbls[k]) {
                lv_obj_set_style_text_color(lbls[k], lv_color_hex(UI_COL_SUBTEXT), 0);
            }
        }
    }
}

static void on_list_scroll_begin_cb(lv_event_t *e) {
    botbod_app_poke_activity();
    lv_obj_t *list = lv_event_get_target(e);
    clear_list_pressed_visuals_locked(list);
    if (list == s_settings_list) {
        s_comp_mode = COMP_LIST_SETTINGS;
    } else if (list == s_bots_list) {
        s_comp_mode = COMP_LIST_BOTS;
    }
}

static void on_list_scroll_end_cb(lv_event_t *e) {
    if (s_bench_mode == BENCH_LIST) {
        return;
    }
    lv_obj_t *list = lv_event_get_target(e);
    if ((list == s_settings_list && s_comp_mode == COMP_LIST_SETTINGS) ||
        (list == s_bots_list && s_comp_mode == COMP_LIST_BOTS)) {
        s_comp_mode = COMP_NONE;
    }
    if (list && s_comp_mode == COMP_NONE) {
        lv_obj_invalidate(lv_obj_get_parent(list));
    }
}

static void on_tile_scroll_begin_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    if (s_bench_mode == BENCH_SWIPE && s_comp_mode == COMP_SWIPE) {
        return;
    }
    s_tile_scrolling = true;
    botbod_avatar_set_worker_paused(true);
    s_comp_swipe_left_idx = -1;
    s_comp_swipe_right_idx = -1;
    s_comp_mode = COMP_SWIPE;
    sync_island_visibility_locked();
}

static void on_tile_scroll_end_cb(lv_event_t *e) {
    (void)e;
    if (s_bench_mode == BENCH_SWIPE) {
        return;
    }
    s_tile_scrolling = false;
    if (s_comp_mode == COMP_SWIPE) {
        s_comp_mode = COMP_NONE;
    }
    int idx = current_tile_index();
    s_active_page_idx = idx;
    if (idx == 0) s_comp_home_force_full = true;
    botbod_avatar_set_worker_paused(idx != 0 || s_active_overlay_view != UI_VIEW_NONE);
    update_page_indicators_locked(idx);
    sync_island_visibility_locked();
    if (s_tileview && s_comp_mode == COMP_NONE) {
        lv_obj_invalidate(s_tileview);
    }
}

static void on_tile_changed_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    int idx = current_tile_index();
    s_active_page_idx = idx;
    if (idx == 0) s_comp_home_force_full = true;
    if (!s_tile_scrolling) {
        botbod_avatar_set_worker_paused(idx != 0 || s_active_overlay_view != UI_VIEW_NONE);
    }
    update_page_indicators_locked(idx);
    sync_island_visibility_locked();
}

static void hide_reply_card_locked(void) {
    s_sub_auto_hide_ms = 0;
    s_reply_card_mode = false;
    s_thinking_auto_shown = false;
    s_reply_audio_env = 0.0f;
    s_reply_audio_last_q8 = 0u;
    s_reply_chrome_dirty = false;
    s_home_shift_y = 0;
    botbod_disp_set_home_compose_shift(0);
    botbod_disp_set_home_reply_chrome(false, 0u);
    if (s_subtitle_bar) lv_obj_add_flag(s_subtitle_bar, LV_OBJ_FLAG_HIDDEN);
    if (s_subtitle_label) lv_label_set_text(s_subtitle_label, "");
    if (s_reply_top_chrome) lv_obj_add_flag(s_reply_top_chrome, LV_OBJ_FLAG_HIDDEN);
    if (s_canvas) lv_obj_align(s_canvas, LV_ALIGN_CENTER, 0, ui_round_q8_to_px(s_last_canvas_offset_y_q8));
    ui_comp_release_sub_buf();
    s_comp_home_force_full = true;
    if (s_tile_home) {
        lv_obj_invalidate(s_tile_home);
        kick_refresh_now();
    }
}

static void on_avatar_clicked_cb(lv_event_t *e) {
    botbod_app_poke_activity();
    if (s_vertical_gesture_fired) {
        s_vertical_gesture_fired = false;
        return;
    }
    if (s_pet_rub_fired) {
        s_pet_rub_fired = false;
        return;
    }
    if (s_reply_card_mode && s_subtitle_bar && !lv_obj_has_flag(s_subtitle_bar, LV_OBJ_FLAG_HIDDEN)) {
        hide_reply_card_locked();
        return;
    }
    int16_t tx = (int16_t)(s_canvas_w / 2u);
    int16_t ty = (int16_t)(s_canvas_h / 2u);
    lv_indev_t *indev = lv_event_get_indev(e);
    if (indev) {
        lv_point_t pt = {tx, ty};
        lv_indev_get_point(indev, &pt);
        tx = (int16_t)pt.x;
        ty = (int16_t)pt.y;
    }
    botbod_avatar_trigger_pet(tx, ty, false);
    kick_refresh_now();
}

static void goto_page_index(int idx, lv_anim_enable_t anim) {
    if (!s_tileview) return;
    if (idx < 0) idx = 0;
    if (idx > 2) idx = 2;
    if (s_active_overlay_view != UI_VIEW_NONE) {
        close_overlay_view_locked();
    }
    int32_t target_x = idx * (int32_t)(s_canvas_w ? s_canvas_w : 466u);
    int32_t cur_x = lv_obj_get_scroll_x(s_tileview);
    if (anim == LV_ANIM_ON && cur_x != target_x) {
        s_tile_scrolling = true;
        botbod_avatar_set_worker_paused(true);
        s_active_page_idx = idx;
        update_on_home_atomic_locked();
        if (idx == 0) s_comp_home_force_full = true;
        update_page_indicators_locked(idx);
        sync_island_visibility_locked();
        lv_tileview_set_tile_by_index(s_tileview, (uint32_t)idx, 0, LV_ANIM_ON);
        if (lv_obj_is_scrolling(s_tileview)) {
            return;
        }
    }
    s_active_page_idx = idx;
    if (idx == 0) s_comp_home_force_full = true;
    botbod_avatar_set_worker_paused(idx != 0);
    s_comp_mode = COMP_NONE;
    s_tile_scrolling = false;
    update_on_home_atomic_locked();
    update_page_indicators_locked(idx);
    sync_island_visibility_locked();
    lv_tileview_set_tile_by_index(s_tileview, (uint32_t)idx, 0, LV_ANIM_OFF);
}

static void on_goto_home_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    goto_page_index(0, LV_ANIM_ON);
}

static void on_top_pill_clicked_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    if (s_island_expanded) {
        s_toast_hide_ms = 0;
        hide_toast_animated();
        return;
    }
    if (atomic_load(&s_on_home_page)) {
        goto_page_index(2, LV_ANIM_ON);
    }
}

static void on_page_dots_clicked_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    goto_page_index((s_active_page_idx + 1) % 3, LV_ANIM_ON);
}

static void on_brightness_changed_cb(lv_event_t *e) {
    if (s_syncing_widgets) return;
    botbod_app_poke_activity();
    lv_obj_t *sl = lv_event_get_target(e);
    int pct = (int)lv_slider_get_value(sl);
    if (s_lbl_brightness_val) {
        lv_label_set_text_fmt(s_lbl_brightness_val, "%d%%", pct);
    }
    if (lv_event_get_code(e) == LV_EVENT_RELEASED) {
        botbod_app_apply_setting_brightness(pct);
    } else {
        botbod_board_set_brightness(pct);
    }
}

static void on_volume_changed_cb(lv_event_t *e) {
    if (s_syncing_widgets) return;
    botbod_app_poke_activity();
    lv_obj_t *sl = lv_event_get_target(e);
    int pct = (int)lv_slider_get_value(sl);
    if (s_lbl_volume_val) {
        lv_label_set_text_fmt(s_lbl_volume_val, "%d%%", pct);
    }
    if (lv_event_get_code(e) == LV_EVENT_RELEASED) {
        botbod_app_apply_setting_volume(pct);
    } else {
        botbod_board_set_volume(pct);
    }
}

static void on_mic_changed_cb(lv_event_t *e) {
    if (s_syncing_widgets) return;
    botbod_app_poke_activity();
    lv_obj_t *sl = lv_event_get_target(e);
    int db = (int)lv_slider_get_value(sl);
    if (s_lbl_mic_val) {
        lv_label_set_text_fmt(s_lbl_mic_val, "%d dB", db);
    }
    if (lv_event_get_code(e) == LV_EVENT_RELEASED) {
        botbod_app_apply_setting_mic_gain(db);
    } else {
        botbod_board_set_mic_gain(db);
    }
}

static void on_speaker_toggled_cb(lv_event_t *e) {
    if (s_syncing_widgets) return;
    botbod_app_poke_activity();
    lv_obj_t *sw = lv_event_get_target(e);
    bool on = lv_obj_has_state(sw, LV_STATE_CHECKED);
    s_comp_snap_settings_dirty = true;
    botbod_app_apply_setting_speaker(on);
    botbod_ui_show_toast(ui_is_en() ? (on ? "Speaker ON" : "Speaker Muted")
                                    : (on ? "扬声器已开启" : "扬声器已静音"));
}

static void on_dnd_toggled_cb(lv_event_t *e) {
    if (s_syncing_widgets) return;
    botbod_app_poke_activity();
    lv_obj_t *sw = lv_event_get_target(e);
    bool on = lv_obj_has_state(sw, LV_STATE_CHECKED);
    s_comp_snap_settings_dirty = true;
    botbod_app_apply_setting_dnd(on);
    botbod_ui_show_toast(ui_is_en() ? (on ? "Night DND ON" : "Night DND OFF")
                                    : (on ? "已开启夜间免打扰" : "已关闭夜间免打扰"));
}

static void on_demo_toggled_cb(lv_event_t *e) {
    if (s_syncing_widgets) return;
    botbod_app_poke_activity();
    lv_obj_t *sw = lv_event_get_target(e);
    bool on = lv_obj_has_state(sw, LV_STATE_CHECKED);
    s_comp_snap_settings_dirty = true;
    botbod_avatar_set_demo_mode(on);
    botbod_ui_show_toast(ui_is_en() ? (on ? "Expression Demo ON" : "Expression Demo OFF")
                                    : (on ? "已开启表情互动演示" : "已关闭表情互动演示"));
}

/* P1-4：五档自动熄屏重构（选中球 54px、未选点 7px、下方时长亮白） */
static void update_sleep_dots_locked(int cur_sec) {
    int sel = find_sleep_stop_index(cur_sec);
    uint32_t accent = ui_accent();
    for (int i = 0; i < BOTBOD_SLEEP_STOPS; ++i) {
        bool active = (i == sel);
        if (s_sleep_dots[i]) {
            int32_t sz = active ? 54 : 7;
            lv_obj_set_size(s_sleep_dots[i], sz, sz);
            lv_obj_set_style_bg_color(s_sleep_dots[i],
                                      lv_color_hex(active ? accent : UI_COL_DIM), 0);
        }
        if (s_sleep_val_lbls[i]) {
            char buf[24];
            format_sleep_short(k_sleep_presets[i], buf, sizeof(buf));
            lv_label_set_text(s_sleep_val_lbls[i], buf);
            lv_obj_set_style_text_color(s_sleep_val_lbls[i], lv_color_hex(UI_COL_TEXT), 0);
            if (active) {
                lv_obj_remove_flag(s_sleep_val_lbls[i], LV_OBJ_FLAG_HIDDEN);
            } else {
                lv_obj_add_flag(s_sleep_val_lbls[i], LV_OBJ_FLAG_HIDDEN);
            }
        }
    }
}

/* P1-5：曲面滚轮主题选择器（选中项始终位于视觉中心放大 52px / 内芯 42px 带 3px 白环，显著大于旁球绝不缩芯） */
static void update_theme_wheel_locked(void) {
    static const int32_t k_slot_outer[BOTBOD_THEME_COUNT] = {20, 32, 52, 34, 24, 18};
    static const int32_t k_slot_inner[BOTBOD_THEME_COUNT] = {20, 32, 42, 34, 24, 18};
    static const int32_t k_slot_y_ofs[BOTBOD_THEME_COUNT] = {-6, -2, 0, -2, -4, -7};

    for (int slot = 0; slot < BOTBOD_THEME_COUNT; ++slot) {
        int theme_i = (s_theme_idx - 2 + slot + BOTBOD_THEME_COUNT) % BOTBOD_THEME_COUNT;
        bool is_center = (slot == 2);
        if (s_theme_swatches[slot]) {
            int32_t ow = k_slot_outer[slot];
            lv_obj_set_size(s_theme_swatches[slot], ow, ow);
            lv_obj_set_style_border_width(s_theme_swatches[slot], is_center ? 3 : 0, 0);
            lv_obj_set_style_border_color(s_theme_swatches[slot], lv_color_hex(UI_COL_TEXT), 0);
            lv_obj_set_style_bg_color(s_theme_swatches[slot],
                                      lv_color_hex(is_center ? UI_COL_BG : k_themes[theme_i].accent), 0);
            lv_obj_align(s_theme_swatches[slot], LV_ALIGN_CENTER, 0, k_slot_y_ofs[slot]);
            lv_obj_set_user_data(s_theme_swatches[slot], (void *)(intptr_t)theme_i);
        }
        if (s_theme_orbs[slot]) {
            int32_t iw = k_slot_inner[slot];
            lv_obj_set_size(s_theme_orbs[slot], iw, iw);
            lv_obj_set_style_bg_color(s_theme_orbs[slot], lv_color_hex(k_themes[theme_i].accent), 0);
            lv_obj_center(s_theme_orbs[slot]);
        }
    }
}

static void apply_notes_theme_locked(void);
static void apply_slide_confirm_theme_locked(void);

/* P0-7 全覆盖：全部 7 处+新增架构控件的主题色实时联动 */
static void apply_theme_locked(void) {
    uint32_t accent = ui_accent();
    uint32_t on_acc = ui_on_accent();
    uint32_t soft = ui_accent_soft();
    uint32_t deep = ui_deep_accent();

    /* 1. 硬件合成器分页指示点主题色同步 */
    botbod_disp_set_theme_accent(accent);
    s_base_dot_color = accent;

    /* 2. 三条粗药丸滑条 + 48px 最小圆头底座 + 内嵌反色图标 */
    if (s_slider_brightness) lv_obj_set_style_bg_color(s_slider_brightness, lv_color_hex(accent), LV_PART_INDICATOR);
    if (s_slider_volume) lv_obj_set_style_bg_color(s_slider_volume, lv_color_hex(accent), LV_PART_INDICATOR);
    if (s_slider_mic) lv_obj_set_style_bg_color(s_slider_mic, lv_color_hex(accent), LV_PART_INDICATOR);
    if (s_cap_brightness) lv_obj_set_style_bg_color(s_cap_brightness, lv_color_hex(accent), 0);
    if (s_cap_volume) lv_obj_set_style_bg_color(s_cap_volume, lv_color_hex(accent), 0);
    if (s_cap_mic) lv_obj_set_style_bg_color(s_cap_mic, lv_color_hex(accent), 0);
    recolor_icon(s_ico_brightness, on_acc);
    recolor_icon(s_ico_volume, on_acc);
    recolor_icon(s_ico_mic, on_acc);

    /* 3. 三枚空心胶囊开关开启态主色 */
    lv_obj_t *sws[3] = {s_sw_speaker, s_sw_dnd, s_sw_demo};
    for (int i = 0; i < 3; ++i) {
        if (!sws[i]) continue;
        lv_obj_set_style_bg_color(sws[i], lv_color_hex(accent), LV_PART_MAIN | LV_STATE_CHECKED);
        lv_obj_set_style_border_color(sws[i], lv_color_hex(accent), LV_PART_MAIN | LV_STATE_CHECKED);
    }

    /* 4. 五档屏幕超时、曲面主题色滚轮与当前主题名称副标题实时同步 */
    update_sleep_dots_locked(botbod_app_get_sleep_sec());
    update_theme_wheel_locked();
    if (s_lbl_theme_sub) {
        bool en = ui_is_en();
        int ti = (s_theme_idx >= 0 && s_theme_idx < BOTBOD_THEME_COUNT) ? s_theme_idx : 0;
        char tbuf[48];
        snprintf(tbuf, sizeof(tbuf), en ? "Color: %s" : "当前配色：%s",
                 en ? k_themes[ti].name_en : k_themes[ti].name_zh);
        lv_label_set_text(s_lbl_theme_sub, tbuf);
    }
    if (s_status_dot) {
        lv_obj_set_style_bg_color(s_status_dot, lv_color_hex(accent), 0);
    }

    /* 5. 一级设置目录、二级子页与设备页全部图标（含 Wi-Fi 与实心垃圾桶重置图标） */
    recolor_icon(s_ico_root_conn, accent);
    recolor_icon(s_ico_root_disp, accent);
    recolor_icon(s_ico_root_pers, accent);
    recolor_icon(s_ico_root_dev, accent);
    recolor_icon(s_ico_root_agents, accent);
    recolor_icon(s_ico_avatar, accent);
    recolor_icon(s_ico_lang, accent);
    recolor_icon(s_ico_qspi, accent);
    recolor_icon(s_ico_dev_fw, accent);
    recolor_icon(s_ico_reboot, accent);
    recolor_icon(s_ico_reset, accent);
    recolor_icon(s_ico_conn_wifi, accent);
    recolor_icon(s_ico_conn_hub, accent);
    recolor_icon(s_ico_info_wifi, accent);

    /* 6. 80 MHz 试运行弹窗接入当前主题色 */
    if (s_trial_arc) {
        lv_obj_set_style_arc_color(s_trial_arc, lv_color_hex(accent), LV_PART_INDICATOR);
    }
    if (s_trial_badge) {
        lv_obj_set_style_bg_color(s_trial_badge, lv_color_hex(soft), 0);
    }
    if (s_trial_ttl_lbl) {
        lv_obj_set_style_text_color(s_trial_ttl_lbl, lv_color_hex(accent), 0);
    }
    if (s_trial_keep_btn) {
        apply_press_feedback(s_trial_keep_btn, accent, deep);
    }
    if (s_trial_keep_lbl) {
        lv_obj_set_style_text_color(s_trial_keep_lbl, lv_color_hex(on_acc), 0);
    }

    /* 7. 回复态顶部微光条、快捷面板 3 枚主题色异形大按钮、录音笔记卡、滑动确认条与声波双胶囊 */
    if (s_reply_glow_bar) {
        lv_obj_set_style_bg_color(s_reply_glow_bar, lv_color_hex(accent), 0);
    }
    if (s_reply_dots[0]) {
        lv_obj_set_style_bg_color(s_reply_dots[0], lv_color_hex(accent), 0);
    }
    for (int i = 0; i < 3; ++i) {
        recolor_icon(s_sc_btn_bg[i], accent);
        recolor_icon(s_sc_btn_ico[i], on_acc);
    }
    apply_notes_theme_locked();
    apply_slide_confirm_theme_locked();

    /* 标记声波双胶囊、状态卡与审批滚动条同步刷新 */
    s_voice_arc_rendered_theme = 0xFFFFFFFFu;
    s_last_info_sig[0] = '\0';
    if (s_approval_card) {
        lv_obj_set_style_bg_color(s_approval_card, lv_color_hex(accent), LV_PART_SCROLLBAR);
    }
    if (s_seen_approval_id[0] != '\0') {
        s_approval_relocalize_pending = true;
    }

    update_page_indicators_locked(s_active_page_idx);
    s_seen_active_bot[0] = '\0';
    s_comp_snap_settings_dirty = true;
    s_comp_snap_bots_dirty = true;
    s_comp_home_force_full = true;
}

static void on_sleep_stop_clicked_cb(lv_event_t *e) {
    botbod_app_poke_activity();
    int idx = (int)(intptr_t)lv_event_get_user_data(e);
    if (idx < 0 || idx >= BOTBOD_SLEEP_STOPS) return;
    int sec = k_sleep_presets[idx];
    s_comp_snap_settings_dirty = true;
    botbod_app_apply_setting_sleep(sec);
    update_sleep_dots_locked(sec);
}

static void on_theme_swatch_clicked_cb(lv_event_t *e) {
    botbod_app_poke_activity();
    lv_obj_t *btn = lv_event_get_target(e);
    int idx = (int)(intptr_t)lv_obj_get_user_data(btn);
    if (idx < 0 || idx >= BOTBOD_THEME_COUNT || idx == s_theme_idx) return;
    s_theme_idx = idx;
    (void)botbod_net_nvs_set_int("bb_theme", s_theme_idx);
    apply_theme_locked();
    char toast[48];
    snprintf(toast, sizeof(toast), ui_is_en() ? "Theme: %s" : "主题已切换：%s",
             ui_is_en() ? k_themes[idx].name_en : k_themes[idx].name_zh);
    botbod_ui_show_toast(toast);
}

static void on_avatar_toggle_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    const char *cur = botbod_avatar_get_pack();
    const char *next_pack = "starling-fluff";
    if (cur && strcmp(cur, "starling-fluff") == 0) {
        next_pack = botbod_avatar_is_3d_ready() ? "bod-capsule-3d" : "botbod-pixel";
    } else if (cur && strcmp(cur, "bod-capsule-3d") == 0) {
        next_pack = "botbod-pixel";
    } else {
        next_pack = "starling-fluff";
    }
    s_comp_snap_settings_dirty = true;
    botbod_app_apply_setting_avatar(next_pack);
    if (s_btn_avatar_lbl) {
        char buf[64];
        format_avatar_value(next_pack, buf, sizeof(buf));
        lv_label_set_text(s_btn_avatar_lbl, buf);
    }
    const char *bbdv_id = botbod_avatar_get_bbdv_pack_id();
    if (strcmp(next_pack, "bod-capsule-3d") == 0) {
        botbod_ui_show_toast(ui_is_en() ? "Avatar: Bod 3D 466P" : "已切至胶囊灵体 3D 电影");
    } else if (strcmp(next_pack, "botbod-pixel") == 0) {
        botbod_ui_show_toast(ui_is_en() ? "Avatar: BotBod Pixel" : "已切至 BotBod 像素风");
    } else if (bbdv_id && strcmp(bbdv_id, "jolly-sprite") == 0) {
        botbod_ui_show_toast(ui_is_en() ? "Avatar: Jolly 60FPS" : "已切至 Jolly 活体精灵");
    } else if (bbdv_id && strcmp(bbdv_id, "mochi-plush") == 0) {
        botbod_ui_show_toast(ui_is_en() ? "Avatar: Mochi 60FPS" : "已切至 Mochi 466P 电影");
    } else if (bbdv_id && strcmp(bbdv_id, "lumi-axolotl") == 0) {
        botbod_ui_show_toast(ui_is_en() ? "Avatar: Lumi 60FPS" : "已切至 Lumi 466P 电影");
    } else if (bbdv_id && strcmp(bbdv_id, "starling-fluff") == 0) {
        botbod_ui_show_toast(ui_is_en() ? "Avatar: Starling 60FPS" : "已切至星椋鸟 466P 电影");
    } else if (bbdv_id && bbdv_id[0] != '\0' && strcmp(bbdv_id, "bod-capsule-3d") != 0) {
        char safe_id[18];
        char toast[64];
        ui_sanitize_display_text(safe_id, sizeof(safe_id), bbdv_id, false);
        snprintf(toast, sizeof(toast), ui_is_en() ? "Avatar: %s 60FPS" : "已切至 %s 电影", safe_id);
        botbod_utf8_trim_tail_inplace(toast, sizeof(toast));
        botbod_ui_show_toast(toast);
    } else {
        botbod_ui_show_toast(ui_is_en() ? "Avatar: Starling 466P HD" : "已切至星椋鸟 466P 超清");
    }
}

static void on_lang_toggle_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    const char *next_lang = ui_is_en() ? "zh" : "en";
    s_comp_snap_settings_dirty = true;
    s_comp_snap_bots_dirty = true;
    botbod_app_apply_setting_lang(next_lang);
    botbod_ui_show_toast(strcmp(next_lang, "en") == 0 ? "Switched to English" : "已切换为简体中文");
}

static void on_qspi_toggle_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    if (botbod_disp_get_qspi_mhz() >= 80u) {
        botbod_ui_show_toast(ui_is_en() ? "Reverting to 40 MHz..." : "正在恢复 40 MHz...");
        botbod_disp_revert_40mhz();
    } else {
        botbod_ui_show_toast(ui_is_en() ? "Trying 80 MHz..." : "即将以 80 MHz 试运行重启...");
        botbod_disp_request_trial_80mhz();
    }
}

static void on_trial_keep_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    if (botbod_disp_confirm_80mhz()) {
        stop_modal_anim_locked(false);
        if (s_trial_overlay) {
            lv_obj_add_flag(s_trial_overlay, LV_OBJ_FLAG_HIDDEN);
        }
        s_trial_deadline_ms = 0;
        s_comp_home_force_full = true;
        update_on_home_atomic_locked();
        botbod_ui_menu_sync_settings();
        botbod_ui_show_toast(ui_is_en() ? "80 MHz Saved" : "已保留 80 MHz 高频模式");
    }
}

static void on_trial_revert_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    if (s_trial_reverted) return;
    s_trial_reverted = true;
    stop_modal_anim_locked(false);
    if (s_trial_overlay) {
        lv_obj_add_flag(s_trial_overlay, LV_OBJ_FLAG_HIDDEN);
    }
    s_comp_home_force_full = true;
    update_on_home_atomic_locked();
    botbod_ui_show_toast(ui_is_en() ? "Reverting to 40 MHz..." : "正在恢复 40 MHz...");
    botbod_disp_revert_40mhz();
}

static void on_bot_select_cb(lv_event_t *e) {
    botbod_app_poke_activity();
    size_t idx = (size_t)(uintptr_t)lv_event_get_user_data(e);
    char bid[BOTBOD_BOT_ID_MAX + 1] = "";
    char bname[BOTBOD_DISPLAY_NAME_MAX + 1] = "";
    if (botbod_ui_get_bot_at(idx, bid, sizeof(bid), bname, sizeof(bname))) {
        botbod_ui_set_active_bot(bid, bname);
        botbod_net_send_bot_switch(bid);
    }
}

static void open_slide_confirm_locked(bool is_reset);

static void on_reboot_clicked_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    open_slide_confirm_locked(false);
}

static void on_reset_clicked_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    open_slide_confirm_locked(true);
}

static void on_approval_touch_cb(lv_event_t *e) {
    lv_event_code_t code = lv_event_get_code(e);
    if (code != LV_EVENT_PRESSED && code != LV_EVENT_PRESSING && code != LV_EVENT_CLICKED) {
        return;
    }
    botbod_app_poke_activity();
    lv_indev_t *indev = lv_event_get_indev(e);
    if (code == LV_EVENT_PRESSED) {
        s_dragged = false;
        if (indev) lv_indev_get_point(indev, &s_press_pt);
        return;
    }
    if (code == LV_EVENT_PRESSING && indev) {
        lv_point_t pt;
        lv_indev_get_point(indev, &pt);
        int dx = pt.x - s_press_pt.x;
        int dy = pt.y - s_press_pt.y;
        if (dx * dx + dy * dy > 100) s_dragged = true;
        return;
    }
    if (code != LV_EVENT_CLICKED || s_dragged || !s_ui_touch_decided) {
        return;
    }
    int opt_idx = (int)(intptr_t)lv_event_get_user_data(e);
    memset(s_ui_touch_decided, 0, sizeof(*s_ui_touch_decided));
    if (botbod_ui_decide_current(opt_idx, s_ui_touch_decided)) {
        ESP_LOGI(TAG, "圆屏触摸提交高危审批裁决 option=%d (%s)", opt_idx, s_ui_touch_decided->approval_id);
        botbod_net_send_approval_choice(s_ui_touch_decided, opt_idx, false, true);
        bool is_approve = (opt_idx == 0);
        bool is_neutral = (s_ui_touch_decided->option_count > 2u &&
                           opt_idx > 0 &&
                           (size_t)opt_idx + 1u < s_ui_touch_decided->option_count);
        botbod_app_set_mood(is_approve ? 5u : 0u);
        if (is_approve) {
            botbod_ui_show_toast(ui_is_en() ? "Action Approved" : "已允许执行");
        } else if (is_neutral) {
            const char *opt_lbl = s_ui_touch_decided->options[opt_idx];
            if (opt_lbl && opt_lbl[0] != '\0') {
                botbod_ui_show_toast(opt_lbl);
            } else {
                botbod_ui_show_toast(ui_is_en() ? "Action Deferred" : "已暂缓执行");
            }
        } else {
            botbod_ui_show_toast(ui_is_en() ? "Action Denied" : "已拒绝执行");
        }
    }
}

/* ---------------- 中文防孤字与防英文破词排版引擎 ---------------- */

static uint32_t utf8_decode_one(const char *s, size_t *out_bytes) {
    const unsigned char *p = (const unsigned char *)s;
    if (!p || p[0] == '\0') {
        if (out_bytes) *out_bytes = 0u;
        return 0u;
    }
    if (p[0] < 0x80u) {
        if (out_bytes) *out_bytes = 1u;
        return p[0];
    }
    if ((p[0] & 0xE0u) == 0xC0u && (p[1] & 0xC0u) == 0x80u) {
        if (out_bytes) *out_bytes = 2u;
        return ((uint32_t)(p[0] & 0x1Fu) << 6) | (uint32_t)(p[1] & 0x3Fu);
    }
    if ((p[0] & 0xF0u) == 0xE0u && (p[1] & 0xC0u) == 0x80u && (p[2] & 0xC0u) == 0x80u) {
        if (out_bytes) *out_bytes = 3u;
        return ((uint32_t)(p[0] & 0x0Fu) << 12) | ((uint32_t)(p[1] & 0x3Fu) << 6) |
               (uint32_t)(p[2] & 0x3Fu);
    }
    if ((p[0] & 0xF8u) == 0xF0u && (p[1] & 0xC0u) == 0x80u &&
        (p[2] & 0xC0u) == 0x80u && (p[3] & 0xC0u) == 0x80u) {
        if (out_bytes) *out_bytes = 4u;
        return ((uint32_t)(p[0] & 0x07u) << 18) | ((uint32_t)(p[1] & 0x3Fu) << 12) |
               ((uint32_t)(p[2] & 0x3Fu) << 6) | (uint32_t)(p[3] & 0x3Fu);
    }
    if (out_bytes) *out_bytes = 1u;
    return p[0];
}

static bool is_cjk_no_line_start(uint32_t cp) {
    switch (cp) {
        case 0x3002u: /* 。 */
        case 0xFF0Cu: /* ， */
        case 0xFF01u: /* ！ */
        case 0xFF1Fu: /* ？ */
        case 0xFF1Bu: /* ； */
        case 0xFF1Au: /* ： */
        case 0x3001u: /* 、 */
        case 0x201Du: /* ” */
        case 0x2019u: /* ’ */
        case 0xFF09u: /* ） */
        case 0x3011u: /* 】 */
        case 0x300Bu: /* 》 */
        case 0x2026u: /* … */
        case '.':
        case ',':
        case '!':
        case '?':
        case ';':
        case ':':
        case ')':
        case ']':
            return true;
        default:
            return false;
    }
}

static bool is_ascii_word_char(uint32_t cp) {
    return (cp >= '0' && cp <= '9') ||
           (cp >= 'A' && cp <= 'Z') ||
           (cp >= 'a' && cp <= 'z') ||
           cp == '-' || cp == '_' || cp == '.';
}

static size_t count_non_punct_chars(const char *s, size_t len) {
    size_t cnt = 0u;
    size_t i = 0u;
    while (i < len) {
        size_t cb = 0u;
        uint32_t cp = utf8_decode_one(s + i, &cb);
        if (cb == 0u || i + cb > len) break;
        if (cp != ' ' && cp != '\t' && cp != '\n' && cp != '\r' && !is_cjk_no_line_start(cp)) {
            cnt++;
        }
        i += cb;
    }
    return cnt;
}

/* 增强版中文避头标点 + 末尾防孤字 + 英文/数字防破词智能折行重排 */
static void format_cjk_kinsoku_wrap(const char *src, const lv_font_t *font,
                                    int32_t max_w, char *out, size_t cap) {
    if (!out || cap == 0u) return;
    out[0] = '\0';
    if (!src || src[0] == '\0') return;
    if (!font || max_w <= 24) {
        snprintf(out, cap, "%s", src);
        return;
    }

    size_t total = strlen(src);
    lv_text_attributes_t attr;
    lv_text_attributes_init(&attr);
    attr.max_width = max_w;
    attr.letter_space = 0;
    attr.line_space = 0;
    attr.text_flags = LV_TEXT_FLAG_NONE;

    size_t out_len = 0u;
    for (size_t pos = 0; pos < total;) {
        uint32_t step = lv_text_get_next_line(src + pos, (uint32_t)(total - pos), font, NULL, &attr);
        if (step == 0u) break;
        size_t line_end = pos + (size_t)step;
        size_t cut_end = line_end;
        bool forced_break = false;

        if (line_end < total && src[line_end - 1u] != '\n' && src[line_end - 1u] != '\r') {
            uint32_t next_cp = utf8_decode_one(src + line_end, NULL);

            /* 1. 避头标点保护：下行首为标点时将前一个字符一并带入下行 */
            if (is_cjk_no_line_start(next_cp)) {
                size_t cur = pos;
                size_t last_start = pos;
                uint32_t last_cp = 0u;
                while (cur < line_end) {
                    size_t cb = 0u;
                    uint32_t cp = utf8_decode_one(src + cur, &cb);
                    if (cb == 0u || cur + cb > line_end) break;
                    last_start = cur;
                    last_cp = cp;
                    cur += cb;
                }
                if (last_start > pos && last_cp != ' ' && last_cp != '\t' &&
                    !is_cjk_no_line_start(last_cp)) {
                    cut_end = last_start;
                    forced_break = true;
                }
            }
            /* 2. 英文词/数字串防腰斩：行尾与下行首同属 ASCII 词字符时整词回退至上一词边界 */
            else if (is_ascii_word_char(next_cp)) {
                size_t cur = pos;
                size_t last_word_start = pos;
                bool tail_is_word = false;
                while (cur < line_end) {
                    size_t cb = 0u;
                    uint32_t cp = utf8_decode_one(src + cur, &cb);
                    if (cb == 0u || cur + cb > line_end) break;
                    if (!is_ascii_word_char(cp)) {
                        last_word_start = cur + cb;
                        tail_is_word = false;
                    } else {
                        tail_is_word = true;
                    }
                    cur += cb;
                }
                if (tail_is_word && last_word_start > pos && (line_end - last_word_start) <= 14u) {
                    cut_end = last_word_start;
                    forced_break = true;
                }
            }
            /* 3. 末尾孤字防掉行保护：若剩余全是最后一行且仅剩 1 个孤立字（含尾标点），则从本行拉 1~2 字下去平衡 */
            if (!forced_break) {
                const char *rem = src + line_end;
                size_t rem_len = total - line_end;
                if (memchr(rem, '\n', rem_len) == NULL) {
                    uint32_t rem_step = lv_text_get_next_line(rem, (uint32_t)rem_len, font, NULL, &attr);
                    if (rem_step == rem_len && count_non_punct_chars(rem, rem_len) == 1u) {
                        size_t cur = pos;
                        size_t prev2 = pos, prev1 = pos;
                        size_t char_n = 0u;
                        while (cur < line_end) {
                            size_t cb = 0u;
                            (void)utf8_decode_one(src + cur, &cb);
                            if (cb == 0u || cur + cb > line_end) break;
                            prev2 = prev1;
                            prev1 = cur;
                            char_n++;
                            cur += cb;
                        }
                        if (char_n >= 5u && prev2 > pos) {
                            size_t pull_pos = prev2;
                            if (!is_ascii_word_char(utf8_decode_one(src + pull_pos, NULL)) &&
                                !is_cjk_no_line_start(utf8_decode_one(src + pull_pos, NULL))) {
                                cut_end = pull_pos;
                                forced_break = true;
                            } else if (prev1 > pos &&
                                       !is_ascii_word_char(utf8_decode_one(src + prev1, NULL)) &&
                                       !is_cjk_no_line_start(utf8_decode_one(src + prev1, NULL))) {
                                cut_end = prev1;
                                forced_break = true;
                            }
                        }
                    }
                }
            }
        }

        size_t copy_end = cut_end;
        bool had_explicit_nl = false;
        while (copy_end > pos && (src[copy_end - 1u] == '\n' || src[copy_end - 1u] == '\r')) {
            if (src[copy_end - 1u] == '\n') had_explicit_nl = true;
            copy_end--;
        }

        size_t seg_len = copy_end - pos;
        size_t avail = (cap > out_len + 1u) ? (cap - 1u - out_len) : 0u;
        bool clipped = false;
        if (seg_len > avail) {
            size_t safe_len = 0u;
            while (safe_len < avail) {
                size_t cb = 0u;
                (void)utf8_decode_one(src + pos + safe_len, &cb);
                if (cb == 0u || safe_len + cb > avail) break;
                safe_len += cb;
            }
            seg_len = safe_len;
            clipped = true;
        }
        if (seg_len > 0u) {
            memcpy(out + out_len, src + pos, seg_len);
            out_len += seg_len;
        }
        if (clipped) break;

        if ((forced_break || had_explicit_nl) && cut_end < total) {
            if (out_len + 1u < cap) {
                out[out_len++] = '\n';
            } else {
                break;
            }
        }
        pos = cut_end;
    }
    out[out_len] = '\0';
}

/* ---------------- 构建主页（精灵 + 思考无框短词 + 浅冰白回复卡 + 顶部主题微光） ---------------- */

static void on_reply_card_clicked_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    hide_reply_card_locked();
}

static void build_home_tile(lv_obj_t *tile, uint16_t *front_canvas_buf,
                            uint16_t w, uint16_t h,
                            const botbod_round_layout_t *layout) {
    (void)layout;
    lv_obj_set_style_bg_opa(tile, LV_OPA_TRANSP, 0);
    lv_obj_set_style_pad_all(tile, 0, 0);
    lv_obj_remove_flag(tile, LV_OBJ_FLAG_SCROLLABLE);

    if (front_canvas_buf) {
        s_canvas_buf = front_canvas_buf;
        s_canvas_w = w;
        s_canvas_h = h;
        s_canvas = lv_canvas_create(tile);
        lv_canvas_set_buffer(s_canvas, front_canvas_buf, w, h, LV_COLOR_FORMAT_RGB565);
        lv_obj_center(s_canvas);
        lv_obj_add_flag(s_canvas, LV_OBJ_FLAG_CLICKABLE);
        lv_obj_add_event_cb(s_canvas, on_home_touch_press_cb, LV_EVENT_PRESSED, NULL);
        lv_obj_add_event_cb(s_canvas, on_home_touch_press_cb, LV_EVENT_PRESSING, NULL);
        lv_obj_add_event_cb(s_canvas, on_home_touch_press_cb, LV_EVENT_RELEASED, NULL);
        lv_obj_add_event_cb(s_canvas, on_home_touch_press_cb, LV_EVENT_PRESS_LOST, NULL);
        lv_obj_add_event_cb(s_canvas, on_avatar_clicked_cb, LV_EVENT_SHORT_CLICKED, NULL);
    }

#ifndef ESP_PLATFORM
    s_voice_arc_canvas = lv_canvas_create(tile);
    lv_obj_set_pos(s_voice_arc_canvas, BOTBOD_VOICE_ARC_X, BOTBOD_VOICE_ARC_Y);
    lv_obj_set_size(s_voice_arc_canvas, BOTBOD_VOICE_ARC_W, BOTBOD_VOICE_ARC_H);
    lv_obj_remove_flag(s_voice_arc_canvas, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_add_flag(s_voice_arc_canvas, LV_OBJ_FLAG_HIDDEN);
#endif

    /* 回复态顶部主题微光 + 分页点组合（常态隐藏，浅冰白回复卡浮现时亮起） */
    s_reply_top_chrome = lv_obj_create(tile);
    lv_obj_remove_style_all(s_reply_top_chrome);
    lv_obj_set_size(s_reply_top_chrome, 200, 36);
    lv_obj_align(s_reply_top_chrome, LV_ALIGN_TOP_MID, 0, 26);
    lv_obj_set_flex_flow(s_reply_top_chrome, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_flex_align(s_reply_top_chrome, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_style_pad_row(s_reply_top_chrome, 10, 0);
    lv_obj_remove_flag(s_reply_top_chrome, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_add_flag(s_reply_top_chrome, LV_OBJ_FLAG_HIDDEN);

    s_reply_glow_bar = lv_obj_create(s_reply_top_chrome);
    lv_obj_remove_style_all(s_reply_glow_bar);
    lv_obj_set_size(s_reply_glow_bar, 118, 4);
    lv_obj_set_style_radius(s_reply_glow_bar, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(s_reply_glow_bar, lv_color_hex(ui_accent()), 0);
    lv_obj_set_style_bg_opa(s_reply_glow_bar, 210, 0);
    lv_obj_remove_flag(s_reply_glow_bar, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *rdots = lv_obj_create(s_reply_top_chrome);
    lv_obj_remove_style_all(rdots);
    lv_obj_set_size(rdots, LV_SIZE_CONTENT, 8);
    lv_obj_set_flex_flow(rdots, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(rdots, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_style_pad_column(rdots, 7, 0);
    lv_obj_remove_flag(rdots, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);
    for (int i = 0; i < 3; ++i) {
        s_reply_dots[i] = make_dot(rdots, i == 0 ? 7 : 5, i == 0 ? ui_accent() : UI_COL_DIM);
    }

    /* 双模式字幕/回复卡容器：
     * - 思考态：底部无框纯白短词（透明底，居中纯白字，硬件精灵上移 -34px）；
     * - 回复态：浅冰白 #ECF1F8 超大圆角 r=28 卡片（安全宽 296px 绝不贴圆弧）+ 居中纯黑 #111318 文字 + 底部精灵陪伴。 */
    s_subtitle_bar = lv_obj_create(tile);
    lv_obj_remove_style_all(s_subtitle_bar);
    lv_obj_set_width(s_subtitle_bar, 296);
    lv_obj_set_height(s_subtitle_bar, LV_SIZE_CONTENT);
    lv_obj_set_style_max_height(s_subtitle_bar, 162, 0);
    lv_obj_align(s_subtitle_bar, LV_ALIGN_TOP_MID, 0, 74);
    lv_obj_set_style_bg_color(s_subtitle_bar, lv_color_hex(UI_COL_ICE_CARD), 0);
    lv_obj_set_style_bg_opa(s_subtitle_bar, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(s_subtitle_bar, 0, 0);
    lv_obj_set_style_radius(s_subtitle_bar, 28, 0);
    lv_obj_set_style_pad_hor(s_subtitle_bar, 18, 0);
    lv_obj_set_style_pad_ver(s_subtitle_bar, 14, 0);
    lv_obj_add_flag(s_subtitle_bar, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_HIDDEN);
    lv_obj_remove_flag(s_subtitle_bar, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_add_event_cb(s_subtitle_bar, on_reply_card_clicked_cb, LV_EVENT_CLICKED, NULL);

    s_subtitle_label = make_label(s_subtitle_bar, "", font_18(), UI_COL_ICE_TEXT);
    lv_obj_set_width(s_subtitle_label, lv_pct(100));
    lv_obj_set_style_max_height(s_subtitle_label, 134, 0);
    lv_obj_set_style_text_line_space(s_subtitle_label, 4, 0);
    lv_obj_center(s_subtitle_label);
    lv_label_set_long_mode(s_subtitle_label, LV_LABEL_LONG_MODE_DOTS);
    lv_obj_set_style_text_align(s_subtitle_label, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_remove_flag(s_subtitle_label, LV_OBJ_FLAG_CLICKABLE);
}

static void apply_home_subtitle_presentation_locked(const char *text, bool is_reply_card) {
    if (!s_subtitle_bar || !s_subtitle_label) return;
    s_reply_card_mode = is_reply_card;
    char wrapped[240];
    format_cjk_kinsoku_wrap(text, font_18(), is_reply_card ? 260 : 244, wrapped, sizeof(wrapped));
    lv_label_set_text(s_subtitle_label, wrapped);

    if (is_reply_card) {
        /* 浅冰白大圆角黑字回复卡 + 顶部主题微光（随语音电平律动）与分页点 + 底部缩略精灵下移留白陪伴（全程 60 FPS 硬件直出） */
        lv_obj_set_width(s_subtitle_bar, 296);
        lv_obj_set_style_max_height(s_subtitle_bar, 162, 0);
        lv_obj_set_style_bg_color(s_subtitle_bar, lv_color_hex(UI_COL_ICE_CARD), 0);
        lv_obj_set_style_bg_opa(s_subtitle_bar, LV_OPA_COVER, 0);
        lv_obj_set_style_radius(s_subtitle_bar, 28, 0);
        lv_obj_set_style_pad_hor(s_subtitle_bar, 18, 0);
        lv_obj_set_style_pad_ver(s_subtitle_bar, 14, 0);
        lv_obj_align(s_subtitle_bar, LV_ALIGN_TOP_MID, 0, 74);
        lv_obj_set_style_text_color(s_subtitle_label, lv_color_hex(UI_COL_ICE_TEXT), 0);
        lv_obj_set_style_shadow_width(s_subtitle_bar, 0, 0);
        lv_obj_add_flag(s_subtitle_bar, LV_OBJ_FLAG_CLICKABLE);
        if (s_reply_top_chrome) lv_obj_remove_flag(s_reply_top_chrome, LV_OBJ_FLAG_HIDDEN);
        if (s_canvas) lv_obj_align(s_canvas, LV_ALIGN_CENTER, 0, 128);
        s_home_shift_y = 128;
        botbod_disp_set_home_compose_shift(128);
        botbod_disp_set_home_reply_chrome(true, s_reply_audio_last_q8);
        s_reply_chrome_dirty = true;
        botbod_disp_set_home_sub_mode(1u);
    } else {
        /* 思考态底部无框纯白短词（零背景框，硬件直出同步将精灵轻盈上移 -34px 留出底部纯黑月牙弧保障高对比度） */
        lv_obj_set_width(s_subtitle_bar, 240);
        lv_obj_set_style_max_height(s_subtitle_bar, 40, 0);
        lv_obj_set_style_bg_opa(s_subtitle_bar, LV_OPA_TRANSP, 0);
        lv_obj_set_style_radius(s_subtitle_bar, 0, 0);
        lv_obj_set_style_pad_hor(s_subtitle_bar, 8, 0);
        lv_obj_set_style_pad_ver(s_subtitle_bar, 2, 0);
        lv_obj_align(s_subtitle_bar, LV_ALIGN_BOTTOM_MID, 0, -22);
        lv_obj_set_style_text_color(s_subtitle_label, lv_color_hex(UI_COL_TEXT), 0);
        lv_obj_remove_flag(s_subtitle_bar, LV_OBJ_FLAG_CLICKABLE);
        if (s_reply_top_chrome) lv_obj_add_flag(s_reply_top_chrome, LV_OBJ_FLAG_HIDDEN);
        if (s_canvas) lv_obj_align(s_canvas, LV_ALIGN_CENTER, 0, -34);
        s_home_shift_y = -34;
        botbod_disp_set_home_compose_shift(-34);
        botbod_disp_set_home_reply_chrome(false, 0u);
        botbod_disp_set_home_sub_mode(0u);
    }
    lv_obj_remove_flag(s_subtitle_bar, LV_OBJ_FLAG_HIDDEN);
    s_comp_sub_dirty = true;
    s_comp_home_force_full = true;
}

/* ---------------- 空心胶囊开关与纯黑双行开关行 ---------------- */

static void style_switch_modern(lv_obj_t *sw, uint32_t active_hex) {
    lv_obj_remove_style_all(sw);
    lv_obj_set_size(sw, 54, 32);
    lv_obj_set_style_radius(sw, LV_RADIUS_CIRCLE, LV_PART_MAIN);
    lv_obj_set_style_bg_color(sw, lv_color_hex(UI_COL_BG), LV_PART_MAIN);
    lv_obj_set_style_bg_opa(sw, LV_OPA_COVER, LV_PART_MAIN);
    lv_obj_set_style_border_width(sw, 2, LV_PART_MAIN);
    lv_obj_set_style_border_color(sw, lv_color_hex(UI_COL_SW_BORDER), LV_PART_MAIN);

    lv_obj_set_style_bg_color(sw, lv_color_hex(active_hex), LV_PART_MAIN | LV_STATE_CHECKED);
    lv_obj_set_style_border_color(sw, lv_color_hex(active_hex), LV_PART_MAIN | LV_STATE_CHECKED);
    lv_obj_set_style_bg_opa(sw, LV_OPA_TRANSP, LV_PART_INDICATOR);

    lv_obj_set_style_radius(sw, LV_RADIUS_CIRCLE, LV_PART_KNOB);
    lv_obj_set_style_bg_color(sw, lv_color_hex(UI_COL_SW_KNOB_OFF), LV_PART_KNOB);
    lv_obj_set_style_bg_color(sw, lv_color_hex(UI_COL_TEXT), LV_PART_KNOB | LV_STATE_CHECKED);
    lv_obj_set_style_bg_opa(sw, LV_OPA_COVER, LV_PART_KNOB);
    lv_obj_set_style_pad_all(sw, -5, LV_PART_KNOB);
}

static lv_obj_t *make_switch_row(lv_obj_t *parent, const char *title, const char *sub,
                                 lv_obj_t **out_title, lv_obj_t **out_sub,
                                 bool checked, lv_event_cb_t cb) {
    lv_obj_t *row = lv_obj_create(parent);
    lv_obj_remove_style_all(row);
    lv_obj_set_width(row, lv_pct(100));
    lv_obj_set_height(row, LV_SIZE_CONTENT);
    lv_obj_set_style_pad_hor(row, 8, 0);
    lv_obj_set_style_pad_ver(row, 6, 0);
    lv_obj_set_style_pad_column(row, 12, 0);
    lv_obj_set_flex_flow(row, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(row, LV_FLEX_ALIGN_SPACE_BETWEEN, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_remove_flag(row, LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *col = lv_obj_create(row);
    lv_obj_remove_style_all(col);
    lv_obj_set_height(col, LV_SIZE_CONTENT);
    lv_obj_set_flex_grow(col, 1);
    lv_obj_set_flex_flow(col, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_style_pad_row(col, 2, 0);
    lv_obj_remove_flag(col, LV_OBJ_FLAG_SCROLLABLE | LV_OBJ_FLAG_CLICKABLE);

    lv_obj_t *tl = make_label(col, title, font_22(), UI_COL_TEXT);
    lv_obj_t *sl = make_label(col, sub, font_16(), UI_COL_SUBTEXT);
    lv_obj_set_width(sl, lv_pct(100));
    lv_label_set_long_mode(sl, LV_LABEL_LONG_MODE_DOTS);

    lv_obj_t *sw = lv_switch_create(row);
    style_switch_modern(sw, ui_accent());
    if (checked) lv_obj_add_state(sw, LV_STATE_CHECKED);
    lv_obj_add_event_cb(sw, cb, LV_EVENT_VALUE_CHANGED, NULL);

    if (out_title) *out_title = tl;
    if (out_sub) *out_sub = sl;
    return sw;
}

/* ---------------- 分层设置中心（一级 SETTINGS 药丸目录 -> 二级纯黑无卡片子页） ---------------- */

static lv_obj_t *make_scroll_column(lv_obj_t *parent, int32_t list_w, int32_t screen_h, int32_t pad_row) {
    lv_obj_t *list = lv_obj_create(parent);
    lv_obj_remove_style_all(list);
    lv_obj_set_size(list, list_w, screen_h);
    lv_obj_center(list);
    lv_obj_set_style_bg_opa(list, LV_OPA_TRANSP, 0);
    /* P1-6：收窄至 304px 圆屏弦宽零裁切安全宽 + 顶 64 / 底 86 留白，彻底消除 7 页圆弧硬削残字 */
    lv_obj_set_style_pad_top(list, 64, 0);
    lv_obj_set_style_pad_bottom(list, 86, 0);
    lv_obj_set_style_pad_hor(list, 4, 0);
    lv_obj_set_style_pad_row(list, pad_row, 0);
    lv_obj_set_flex_flow(list, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_flex_align(list, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_scroll_dir(list, LV_DIR_VER);
    lv_obj_set_scrollbar_mode(list, LV_SCROLLBAR_MODE_OFF);
    lv_obj_remove_flag(list, LV_OBJ_FLAG_SCROLL_CHAIN_VER);
    lv_obj_add_event_cb(list, on_any_touch_activity_cb, LV_EVENT_SCROLL, NULL);
    lv_obj_add_event_cb(list, on_list_scroll_begin_cb, LV_EVENT_SCROLL_BEGIN, NULL);
    lv_obj_add_event_cb(list, on_list_scroll_end_cb, LV_EVENT_SCROLL_END, NULL);
    return list;
}

static void set_settings_subpage_locked(ui_settings_subpage_t sub) {
    s_settings_subpage = sub;
    lv_obj_t *lists[5] = {
        s_settings_root_list,
        s_sub_conn_list,
        s_sub_display_list,
        s_sub_personal_list,
        s_sub_device_list,
    };
    for (int i = 0; i < 5; ++i) {
        if (!lists[i]) continue;
        if (i == (int)sub) {
            lv_obj_remove_flag(lists[i], LV_OBJ_FLAG_HIDDEN);
            lv_obj_scroll_to_y(lists[i], 0, LV_ANIM_OFF);
            s_settings_list = lists[i];
        } else {
            lv_obj_add_flag(lists[i], LV_OBJ_FLAG_HIDDEN);
        }
    }
    s_comp_snap_settings_dirty = true;
    s_comp_list_ready = false;
    s_comp_list_overflow[1] = false;
    if (s_tile_settings) {
        lv_obj_invalidate(s_tile_settings);
    }
}

static void on_open_subpage_cb(lv_event_t *e) {
    botbod_app_poke_activity();
    int sub = (int)(intptr_t)lv_event_get_user_data(e);
    if (sub == 99) {
        goto_page_index(2, LV_ANIM_ON);
        return;
    }
    set_settings_subpage_locked((ui_settings_subpage_t)sub);
}

static void on_subpage_back_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    set_settings_subpage_locked(SETTINGS_SUB_ROOT);
}

static void build_settings_tile(lv_obj_t *tile, const botbod_round_layout_t *layout) {
    lv_obj_set_style_bg_opa(tile, LV_OPA_TRANSP, 0);
    lv_obj_set_style_pad_all(tile, 0, 0);
    lv_obj_remove_flag(tile, LV_OBJ_FLAG_SCROLLABLE);

    int32_t list_w = s_comp_list_w;
    int32_t scr_h = (int32_t)layout->screen_h;

    /* === A. 一级 SETTINGS 主目录（深炭灰单行无副标全圆角药丸卡） === */
    s_settings_root_list = make_scroll_column(tile, list_w, scr_h, 10);
    s_lbl_settings_hdr = make_label(s_settings_root_list, "设置", font_16(), UI_COL_EYEBROW);
    lv_obj_set_style_text_letter_space(s_lbl_settings_hdr, 5, 0);
    lv_obj_set_style_pad_bottom(s_lbl_settings_hdr, 6, 0);

    (void)make_root_dir_pill(s_settings_root_list, &botbod_icon_wifi, "连接",
                             &s_ico_root_conn, &s_lbl_root_conn,
                             on_open_subpage_cb, (void *)(intptr_t)SETTINGS_SUB_CONN);
    (void)make_root_dir_pill(s_settings_root_list, &botbod_icon_sun, "显示与声音",
                             &s_ico_root_disp, &s_lbl_root_disp,
                             on_open_subpage_cb, (void *)(intptr_t)SETTINGS_SUB_DISPLAY);
    (void)make_root_dir_pill(s_settings_root_list, &botbod_icon_sparkle, "个性化",
                             &s_ico_root_pers, &s_lbl_root_pers,
                             on_open_subpage_cb, (void *)(intptr_t)SETTINGS_SUB_PERSONAL);
    (void)make_root_dir_pill(s_settings_root_list, &botbod_icon_sliders, "设备",
                             &s_ico_root_dev, &s_lbl_root_dev,
                             on_open_subpage_cb, (void *)(intptr_t)SETTINGS_SUB_DEVICE);
    (void)make_root_dir_pill(s_settings_root_list, &botbod_icon_avatar, "智能体",
                             &s_ico_root_agents, &s_lbl_root_agents,
                             on_open_subpage_cb, (void *)(intptr_t)99);

    /* === B. 二级纯黑无卡片子页 1：连接（Connectivity） === */
    s_sub_conn_list = make_scroll_column(tile, list_w, scr_h, 8);
    s_lbl_sub_conn_hdr = make_subpage_back_header(s_sub_conn_list, "连接", on_subpage_back_cb);
    (void)make_flat_icon_row(s_sub_conn_list, &botbod_icon_wifi, ui_accent(),
                             "Wi-Fi", "-",
                             &s_ico_conn_wifi, &s_lbl_conn_wifi_k, &s_lbl_conn_wifi_v, false, NULL);
    (void)make_flat_icon_row(s_sub_conn_list, &botbod_icon_link, ui_accent(),
                             "中枢服务", "-",
                             &s_ico_conn_hub, &s_lbl_conn_hub_k, &s_lbl_conn_hub_v, false, NULL);
    (void)make_flat_icon_row(s_sub_conn_list, NULL, 0u,
                             "中枢地址", "-",
                             NULL, &s_lbl_conn_url_k, &s_lbl_conn_url_v, false, NULL);
    (void)make_flat_icon_row(s_sub_conn_list, NULL, 0u,
                             "设备节点", "-",
                             NULL, &s_lbl_conn_node_k, &s_lbl_conn_node_v, false, NULL);
    s_sw_dnd = make_switch_row(s_sub_conn_list, "夜间免打扰", "静默模式关闭主动提醒",
                               &s_lbl_dnd, &s_lbl_dnd_sub,
                               botbod_app_get_dnd(), on_dnd_toggled_cb);

    /* === C. 二级纯黑无卡片子页 2：显示与声音（Display & Sound） === */
    s_sub_display_list = make_scroll_column(tile, list_w, scr_h, 10);
    s_lbl_sub_disp_hdr = make_subpage_back_header(s_sub_display_list, "显示与声音", on_subpage_back_cb);

    char vbuf[24];
    int br = botbod_board_get_brightness();
    snprintf(vbuf, sizeof(vbuf), "%d%%", br);
    /* P1-3：亮度滑块采用官方同款紧凑半实心对比圆标 botbod_icon_contrast */
    s_slider_brightness = make_filled_slider_row(
        s_sub_display_list, &botbod_icon_contrast, 10, 100, br, "屏幕亮度", vbuf,
        &s_cap_brightness, &s_ico_brightness, &s_lbl_brightness_name, &s_lbl_brightness_val,
        on_brightness_changed_cb);

    int vol = botbod_board_get_volume();
    snprintf(vbuf, sizeof(vbuf), "%d%%", vol);
    s_slider_volume = make_filled_slider_row(
        s_sub_display_list, &botbod_icon_volume, 0, 100, vol, "扬声器音量", vbuf,
        &s_cap_volume, &s_ico_volume, &s_lbl_volume_name, &s_lbl_volume_val,
        on_volume_changed_cb);

    int mg = botbod_board_get_mic_gain();
    snprintf(vbuf, sizeof(vbuf), "%d dB", mg);
    s_slider_mic = make_filled_slider_row(
        s_sub_display_list, &botbod_icon_mic, 0, 36, mg, "麦克风增益", vbuf,
        &s_cap_mic, &s_ico_mic, &s_lbl_mic_name, &s_lbl_mic_val,
        on_mic_changed_cb);

    s_sw_speaker = make_switch_row(
        s_sub_display_list, "扬声器输出", "开启语音播报与提示音",
        &s_lbl_speaker, &s_lbl_speaker_sub,
        botbod_board_get_speaker_enabled(), on_speaker_toggled_cb);

    /* P1-4：五档自动熄屏（54px 选中大球 + 7px 精致小点 + 下方纯白亮字时长） */
    lv_obj_t *slp_box = lv_obj_create(s_sub_display_list);
    lv_obj_remove_style_all(slp_box);
    lv_obj_set_width(slp_box, lv_pct(100));
    lv_obj_set_height(slp_box, LV_SIZE_CONTENT);
    lv_obj_set_style_pad_hor(slp_box, 8, 0);
    lv_obj_set_style_pad_ver(slp_box, 4, 0);
    lv_obj_set_style_pad_row(slp_box, 4, 0);
    lv_obj_set_flex_flow(slp_box, LV_FLEX_FLOW_COLUMN);
    lv_obj_remove_flag(slp_box, LV_OBJ_FLAG_SCROLLABLE);

    s_lbl_sleep_hdr = make_label(slp_box, "自动熄屏", font_22(), UI_COL_TEXT);
    s_lbl_sleep_sub = make_label(slp_box, "设置屏幕保持点亮时长", font_16(), UI_COL_SUBTEXT);

    lv_obj_t *slp_row = lv_obj_create(slp_box);
    lv_obj_remove_style_all(slp_row);
    lv_obj_set_width(slp_row, lv_pct(100));
    lv_obj_set_height(slp_row, 84);
    lv_obj_set_style_pad_top(slp_row, 4, 0);
    lv_obj_set_flex_flow(slp_row, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(slp_row, LV_FLEX_ALIGN_SPACE_BETWEEN, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_CENTER);
    lv_obj_remove_flag(slp_row, LV_OBJ_FLAG_SCROLLABLE);

    for (int i = 0; i < BOTBOD_SLEEP_STOPS; ++i) {
        lv_obj_t *cell = lv_button_create(slp_row);
        lv_obj_remove_style_all(cell);
        lv_obj_set_size(cell, 54, 80);
        lv_obj_set_flex_flow(cell, LV_FLEX_FLOW_COLUMN);
        lv_obj_set_flex_align(cell, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
        lv_obj_set_style_pad_row(cell, 6, 0);
        lv_obj_add_event_cb(cell, on_sleep_stop_clicked_cb, LV_EVENT_CLICKED, (void *)(intptr_t)i);

        lv_obj_t *slot = lv_obj_create(cell);
        lv_obj_remove_style_all(slot);
        lv_obj_set_size(slot, 54, 54);
        lv_obj_remove_flag(slot, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);

        lv_obj_t *dot = make_dot(slot, 7, UI_COL_DIM);
        lv_obj_center(dot);
        s_sleep_dots[i] = dot;

        lv_obj_t *vl = make_label(cell, "", font_16(), UI_COL_TEXT);
        lv_obj_remove_flag(vl, LV_OBJ_FLAG_CLICKABLE);
        s_sleep_val_lbls[i] = vl;
    }
    update_sleep_dots_locked(botbod_app_get_sleep_sec());

    char qspi_txt[64];
    format_qspi_value(qspi_txt, sizeof(qspi_txt));
    (void)make_flat_icon_row(s_sub_display_list, &botbod_icon_bolt, ui_accent(),
                             "显示频率", qspi_txt,
                             &s_ico_qspi, &s_lbl_qspi_title, &s_btn_qspi_lbl,
                             true, on_qspi_toggle_cb);

    /* === D. 二级纯黑无卡片子页 3：个性化（Personalization，移除冗余二级眉标保持底部零挤压） === */
    s_sub_personal_list = make_scroll_column(tile, list_w, scr_h, 10);
    s_lbl_sub_pers_hdr = make_subpage_back_header(s_sub_personal_list, "个性化", on_subpage_back_cb);

    lv_obj_t *th_box = lv_obj_create(s_sub_personal_list);
    lv_obj_remove_style_all(th_box);
    lv_obj_set_width(th_box, lv_pct(100));
    lv_obj_set_height(th_box, LV_SIZE_CONTENT);
    lv_obj_set_style_pad_hor(th_box, 8, 0);
    lv_obj_set_style_pad_ver(th_box, 2, 0);
    lv_obj_set_style_pad_row(th_box, 4, 0);
    lv_obj_set_flex_flow(th_box, LV_FLEX_FLOW_COLUMN);
    lv_obj_remove_flag(th_box, LV_OBJ_FLAG_SCROLLABLE);

    s_lbl_theme_hdr = make_label(th_box, "主题配色", font_22(), UI_COL_TEXT);
    s_lbl_theme_sub = make_label(th_box, "定制你的设备主题风格", font_16(), UI_COL_SUBTEXT);

    /* P1-5：曲面滚轮主题选择器（居中放大 48px 带白环绝不缩芯，两侧递减缩放） */
    lv_obj_t *th_row = lv_obj_create(th_box);
    lv_obj_remove_style_all(th_row);
    lv_obj_set_width(th_row, lv_pct(100));
    lv_obj_set_height(th_row, 62);
    lv_obj_set_style_pad_top(th_row, 6, 0);
    lv_obj_set_flex_flow(th_row, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(th_row, LV_FLEX_ALIGN_SPACE_BETWEEN, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_remove_flag(th_row, LV_OBJ_FLAG_SCROLLABLE);

    for (int i = 0; i < BOTBOD_THEME_COUNT; ++i) {
        lv_obj_t *slot = lv_obj_create(th_row);
        lv_obj_remove_style_all(slot);
        lv_obj_set_size(slot, i == 2 ? 54 : 38, 56);
        lv_obj_remove_flag(slot, LV_OBJ_FLAG_SCROLLABLE | LV_OBJ_FLAG_CLICKABLE);
        s_theme_slots[i] = slot;

        lv_obj_t *sw_btn = lv_button_create(slot);
        lv_obj_remove_style_all(sw_btn);
        lv_obj_set_style_radius(sw_btn, LV_RADIUS_CIRCLE, 0);
        lv_obj_set_style_bg_opa(sw_btn, LV_OPA_COVER, 0);
        lv_obj_add_event_cb(sw_btn, on_theme_swatch_clicked_cb, LV_EVENT_CLICKED, NULL);
        s_theme_swatches[i] = sw_btn;

        lv_obj_t *orb = lv_obj_create(sw_btn);
        lv_obj_remove_style_all(orb);
        lv_obj_set_style_radius(orb, LV_RADIUS_CIRCLE, 0);
        lv_obj_set_style_bg_opa(orb, LV_OPA_COVER, 0);
        lv_obj_remove_flag(orb, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);
        s_theme_orbs[i] = orb;
    }
    update_theme_wheel_locked();

    char av_txt[64];
    format_avatar_value(botbod_avatar_get_pack(), av_txt, sizeof(av_txt));
    (void)make_flat_icon_row(s_sub_personal_list, &botbod_icon_avatar, ui_accent(),
                             "外观形象", av_txt,
                             &s_ico_avatar, &s_lbl_avatar_title, &s_btn_avatar_lbl,
                             true, on_avatar_toggle_cb);

    s_sw_demo = make_switch_row(
        s_sub_personal_list, "表情互动演示", "自动轮播活体精灵动作",
        &s_lbl_demo, &s_lbl_demo_sub,
        botbod_avatar_is_demo_mode(), on_demo_toggled_cb);

    char lang_txt[48];
    format_lang_value(lang_txt, sizeof(lang_txt));
    (void)make_flat_icon_row(s_sub_personal_list, &botbod_icon_globe, ui_accent(),
                             "界面语言", lang_txt,
                             &s_ico_lang, &s_lbl_lang_title, &s_btn_lang_lbl,
                             true, on_lang_toggle_cb);

    /* === E. 二级纯黑无卡片子页 4：设备（Device） === */
    s_sub_device_list = make_scroll_column(tile, list_w, scr_h, 10);
    s_lbl_sub_dev_hdr = make_subpage_back_header(s_sub_device_list, "设备", on_subpage_back_cb);

    (void)make_flat_icon_row(s_sub_device_list, &botbod_icon_sliders, ui_accent(),
                             "关于本机", "v0.2.0 · 80MHz",
                             &s_ico_dev_fw, &s_lbl_dev_fw_k, &s_lbl_dev_fw_v, false, NULL);

    /* 电源重启（主题色实心电源线标 + 纯白标题 -> 进入滑动确认条） */
    (void)make_flat_icon_row(s_sub_device_list, &botbod_icon_power, ui_accent(),
                             "电源重启", "重新启动本机设备",
                             &s_ico_reboot, &s_btn_reboot_lbl, &s_btn_reboot_sub,
                             true, on_reboot_clicked_cb);

    /* P1-7：重置设备采用与电源一致的主题色饱满实心垃圾桶图标 + 纯白标题 -> 进入滑动确认条 */
    (void)make_flat_icon_row(s_sub_device_list, &botbod_icon_trash, ui_accent(),
                             "重置设备", "解除配对与令牌",
                             &s_ico_reset, &s_btn_reset_lbl, &s_btn_reset_sub,
                             true, on_reset_clicked_cb);

    set_settings_subpage_locked(SETTINGS_SUB_ROOT);
    add_vertical_fade_masks(tile, list_w);
}

/* ---------------- 智能体与连接速览页（Page 2） ---------------- */

static void rebuild_bot_buttons_locked(void) {
    if (!s_bot_list_box) {
        return;
    }
    lv_obj_clean(s_bot_list_box);
    memset(s_bot_btns, 0, sizeof(s_bot_btns));
    memset(s_bot_icons, 0, sizeof(s_bot_icons));
    memset(s_bot_checks, 0, sizeof(s_bot_checks));
    size_t n = botbod_ui_get_bot_count();
    if (n > BOTBOD_UI_MAX_BOT_BTNS) {
        n = BOTBOD_UI_MAX_BOT_BTNS;
    }
    s_bot_btn_count = n;
    for (size_t i = 0; i < n; ++i) {
        char bid[BOTBOD_BOT_ID_MAX + 1] = "";
        char bname[BOTBOD_DISPLAY_NAME_MAX + 1] = "";
        botbod_ui_get_bot_at(i, bid, sizeof(bid), bname, sizeof(bname));
        lv_obj_t *btn = lv_button_create(s_bot_list_box);
        lv_obj_remove_style_all(btn);
        lv_obj_add_style(btn, &s_st_card, LV_PART_MAIN);
        lv_obj_add_style(btn, &s_st_card_press, LV_PART_MAIN | LV_STATE_PRESSED);
        lv_obj_set_width(btn, lv_pct(100));
        lv_obj_set_height(btn, 56);
        lv_obj_set_style_radius(btn, LV_RADIUS_CIRCLE, 0);
        lv_obj_set_flex_flow(btn, LV_FLEX_FLOW_ROW);
        lv_obj_set_flex_align(btn, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);

        lv_obj_t *ico = make_icon(btn, &botbod_icon_avatar, UI_COL_DIM);
        lv_obj_t *lbl = make_label(btn, bname, font_18(), UI_COL_TEXT);
        lv_label_set_long_mode(lbl, LV_LABEL_LONG_MODE_DOTS);
        lv_obj_set_flex_grow(lbl, 1);
        lv_obj_t *chk = make_icon(btn, &botbod_icon_check, ui_accent());
        lv_obj_add_flag(chk, LV_OBJ_FLAG_HIDDEN);

        lv_obj_add_event_cb(btn, on_bot_select_cb, LV_EVENT_CLICKED, (void *)(uintptr_t)i);
        s_bot_btns[i] = btn;
        s_bot_icons[i] = ico;
        s_bot_checks[i] = chk;
    }
    s_comp_list_overflow[2] = false;
}

static lv_obj_t *make_info_kv_row(lv_obj_t *parent, uint32_t dot_hex,
                                  const char *k_txt, const char *v_txt,
                                  lv_obj_t **out_dot, lv_obj_t **out_k, lv_obj_t **out_v) {
    lv_obj_t *row = lv_obj_create(parent);
    lv_obj_remove_style_all(row);
    lv_obj_set_width(row, lv_pct(100));
    lv_obj_set_height(row, LV_SIZE_CONTENT);
    lv_obj_set_flex_flow(row, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(row, LV_FLEX_ALIGN_SPACE_BETWEEN, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_style_pad_column(row, 8, 0);
    lv_obj_remove_flag(row, LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *left = lv_obj_create(row);
    lv_obj_remove_style_all(left);
    lv_obj_set_size(left, LV_SIZE_CONTENT, LV_SIZE_CONTENT);
    lv_obj_set_flex_flow(left, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(left, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_style_pad_column(left, 8, 0);
    lv_obj_remove_flag(left, LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *dot = NULL;
    if (dot_hex != 0u) {
        dot = make_dot(left, 7, dot_hex);
    }
    lv_obj_t *kl = make_label(left, k_txt, font_16(), UI_COL_SUBTEXT);
    lv_obj_t *vl = make_label(row, v_txt, font_16(), UI_COL_TEXT);
    lv_label_set_long_mode(vl, LV_LABEL_LONG_MODE_DOTS);
    lv_obj_set_style_text_align(vl, LV_TEXT_ALIGN_RIGHT, 0);
    lv_obj_set_flex_grow(vl, 1);

    if (out_dot) *out_dot = dot;
    if (out_k) *out_k = kl;
    if (out_v) *out_v = vl;
    return row;
}

static void build_bots_and_info_tile(lv_obj_t *tile, const botbod_round_layout_t *layout) {
    lv_obj_set_style_bg_opa(tile, LV_OPA_TRANSP, 0);
    lv_obj_set_style_pad_all(tile, 0, 0);
    lv_obj_remove_flag(tile, LV_OBJ_FLAG_SCROLLABLE);

    int32_t list_w = s_comp_list_w;
    lv_obj_t *list = make_scroll_column(tile, list_w, (int32_t)layout->screen_h, 10);
    s_bots_list = list;

    s_lbl_bots_hdr = make_label(list, "智能体", font_16(), UI_COL_EYEBROW);
    lv_obj_set_style_text_letter_space(s_lbl_bots_hdr, 5, 0);
    lv_obj_set_style_pad_bottom(s_lbl_bots_hdr, 4, 0);

    s_bot_list_box = lv_obj_create(list);
    lv_obj_remove_style_all(s_bot_list_box);
    lv_obj_set_width(s_bot_list_box, lv_pct(100));
    lv_obj_set_height(s_bot_list_box, LV_SIZE_CONTENT);
    lv_obj_set_flex_flow(s_bot_list_box, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_style_pad_row(s_bot_list_box, 8, 0);
    lv_obj_remove_flag(s_bot_list_box, LV_OBJ_FLAG_SCROLLABLE);
    rebuild_bot_buttons_locked();

    s_lbl_info_hdr = make_section_eyebrow(list, "设备状态");

    lv_obj_t *info_card = lv_obj_create(list);
    lv_obj_remove_style_all(info_card);
    lv_obj_set_width(info_card, lv_pct(100));
    lv_obj_set_height(info_card, LV_SIZE_CONTENT);
    lv_obj_set_style_bg_color(info_card, lv_color_hex(UI_COL_CARD), 0);
    lv_obj_set_style_bg_opa(info_card, LV_OPA_COVER, 0);
    lv_obj_set_style_radius(info_card, 26, 0);
    lv_obj_set_style_pad_hor(info_card, 16, 0);
    lv_obj_set_style_pad_ver(info_card, 14, 0);
    lv_obj_set_style_pad_row(info_card, 8, 0);
    lv_obj_set_flex_flow(info_card, LV_FLEX_FLOW_COLUMN);
    lv_obj_remove_flag(info_card, LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *wifi_row = lv_obj_create(info_card);
    lv_obj_remove_style_all(wifi_row);
    lv_obj_set_width(wifi_row, lv_pct(100));
    lv_obj_set_height(wifi_row, LV_SIZE_CONTENT);
    lv_obj_set_flex_flow(wifi_row, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(wifi_row, LV_FLEX_ALIGN_SPACE_BETWEEN, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_style_pad_column(wifi_row, 8, 0);
    lv_obj_remove_flag(wifi_row, LV_OBJ_FLAG_SCROLLABLE);
    s_ico_info_wifi = make_icon(wifi_row, &botbod_icon_wifi, ui_accent());
    s_info_k_wifi = make_label(wifi_row, "Wi-Fi", font_16(), UI_COL_SUBTEXT);
    s_info_v_wifi = make_label(wifi_row, "-", font_16(), UI_COL_TEXT);
    lv_label_set_long_mode(s_info_v_wifi, LV_LABEL_LONG_MODE_DOTS);
    lv_obj_set_style_text_align(s_info_v_wifi, LV_TEXT_ALIGN_RIGHT, 0);
    lv_obj_set_flex_grow(s_info_v_wifi, 1);

    make_info_kv_row(info_card, UI_COL_DIM, "中枢", "-", &s_info_dot_hub, &s_info_k_hub, &s_info_v_hub);
    make_info_kv_row(info_card, 0u, "节点", "-", NULL, &s_info_k_node, &s_info_v_node);
    make_info_kv_row(info_card, 0u, "地址", "-", NULL, &s_info_k_url, &s_info_v_url);
    make_info_kv_row(info_card, 0u, "固件", "-", NULL, &s_info_k_fw, &s_info_v_fw);

    lv_obj_t *btn_back = make_capsule_row(list, true);
    lv_obj_set_height(btn_back, 48);
    lv_obj_set_style_radius(btn_back, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_flex_align(btn_back, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    s_btn_bots_home_lbl = make_label(btn_back, "返回主页", font_18(), UI_COL_SUBTEXT);
    lv_obj_add_event_cb(btn_back, on_goto_home_cb, LV_EVENT_CLICKED, NULL);

    add_vertical_fade_masks(tile, list_w);
}

/* ---------------- P2-1：主页上滑「快捷控制面板」 ---------------- */

static void on_sc_btn_agents_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    close_overlay_view_locked();
    goto_page_index(2, LV_ANIM_OFF);
}

static void on_sc_btn_notes_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    open_overlay_view_locked(UI_VIEW_NOTES);
}

static void on_sc_btn_settings_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    set_settings_subpage_locked(SETTINGS_SUB_ROOT);
    close_overlay_view_locked();
    goto_page_index(1, LV_ANIM_OFF);
}

static void on_overlay_close_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    close_overlay_view_locked();
}

static int16_t s_ov_swipe_y0 = 0;
static bool s_ov_swipe_fired = false;
static void on_shortcuts_gesture_cb(lv_event_t *e) {
    lv_event_code_t code = lv_event_get_code(e);
    lv_indev_t *indev = lv_event_get_indev(e);
    lv_point_t pt = {233, 233};
    if (indev) lv_indev_get_point(indev, &pt);
    if (code == LV_EVENT_PRESSED) {
        s_ov_swipe_y0 = (int16_t)pt.y;
        s_ov_swipe_fired = false;
    } else if (code == LV_EVENT_PRESSING) {
        if (!s_ov_swipe_fired && (int32_t)pt.y - (int32_t)s_ov_swipe_y0 >= 56) {
            s_ov_swipe_fired = true;
            close_overlay_view_locked();
        }
    } else if (code == LV_EVENT_RELEASED || code == LV_EVENT_PRESS_LOST) {
        s_ov_swipe_fired = false;
    }
}

static void on_shortcuts_av_clicked_cb(lv_event_t *e) {
    (void)e;
    if (s_ov_swipe_fired) {
        s_ov_swipe_fired = false;
        return;
    }
    botbod_app_poke_activity();
    close_overlay_view_locked();
}

static void build_shortcuts_panel(lv_obj_t *parent) {
    s_shortcuts_panel = lv_obj_create(parent);
    lv_obj_remove_style_all(s_shortcuts_panel);
    lv_obj_set_size(s_shortcuts_panel, lv_pct(100), lv_pct(100));
    lv_obj_set_style_bg_color(s_shortcuts_panel, lv_color_hex(UI_COL_BG), 0);
    lv_obj_set_style_bg_opa(s_shortcuts_panel, LV_OPA_COVER, 0);
    lv_obj_add_flag(s_shortcuts_panel, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_HIDDEN);
    lv_obj_remove_flag(s_shortcuts_panel, LV_OBJ_FLAG_SCROLLABLE | LV_OBJ_FLAG_GESTURE_BUBBLE);
    lv_obj_add_event_cb(s_shortcuts_panel, on_shortcuts_gesture_cb, LV_EVENT_PRESSED, NULL);
    lv_obj_add_event_cb(s_shortcuts_panel, on_shortcuts_gesture_cb, LV_EVENT_PRESSING, NULL);
    lv_obj_add_event_cb(s_shortcuts_panel, on_shortcuts_gesture_cb, LV_EVENT_RELEASED, NULL);
    lv_obj_add_event_cb(s_shortcuts_panel, on_shortcuts_gesture_cb, LV_EVENT_PRESS_LOST, NULL);

    /* 顶部精灵露上半身裁切窗（支持轻点或下拉直接关闭快捷面板，零拷贝复用 s_canvas_buf） */
    lv_obj_t *av_clip = lv_obj_create(s_shortcuts_panel);
    lv_obj_remove_style_all(av_clip);
    lv_obj_set_size(av_clip, 466, 206);
    lv_obj_align(av_clip, LV_ALIGN_TOP_MID, 0, 0);
    lv_obj_set_style_clip_corner(av_clip, true, 0);
    lv_obj_remove_flag(av_clip, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_add_flag(av_clip, LV_OBJ_FLAG_CLICKABLE);
    lv_obj_add_event_cb(av_clip, on_shortcuts_gesture_cb, LV_EVENT_PRESSED, NULL);
    lv_obj_add_event_cb(av_clip, on_shortcuts_gesture_cb, LV_EVENT_PRESSING, NULL);
    lv_obj_add_event_cb(av_clip, on_shortcuts_gesture_cb, LV_EVENT_RELEASED, NULL);
    lv_obj_add_event_cb(av_clip, on_shortcuts_gesture_cb, LV_EVENT_PRESS_LOST, NULL);
    lv_obj_add_event_cb(av_clip, on_shortcuts_av_clicked_cb, LV_EVENT_SHORT_CLICKED, NULL);

    if (s_canvas_buf && s_canvas_w > 0 && s_canvas_h > 0) {
        s_sc_avatar_canvas = lv_canvas_create(av_clip);
        lv_canvas_set_buffer(s_sc_avatar_canvas, s_canvas_buf, s_canvas_w, s_canvas_h, LV_COLOR_FORMAT_RGB565);
        lv_obj_align(s_sc_avatar_canvas, LV_ALIGN_TOP_MID, 0, -54);
        lv_obj_remove_flag(s_sc_avatar_canvas, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);
    }

    lv_obj_t *av_fade = lv_obj_create(av_clip);
    lv_obj_remove_style_all(av_fade);
    lv_obj_set_size(av_fade, 466, 42);
    lv_obj_align(av_fade, LV_ALIGN_BOTTOM_MID, 0, 0);
    lv_obj_set_style_bg_opa(av_fade, LV_OPA_COVER, 0);
    lv_obj_set_style_bg_grad(av_fade, &s_grad_fade_bot, 0);
    lv_obj_remove_flag(av_fade, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);

    /* 中间状态栏：电池图标 + 40px 平切几何数字实时时钟 + Wi-Fi 图标（100% 复刻官图 8:53 布局） */
    lv_obj_t *stat_row = lv_obj_create(s_shortcuts_panel);
    lv_obj_remove_style_all(stat_row);
    lv_obj_set_size(stat_row, 260, 48);
    lv_obj_align(stat_row, LV_ALIGN_TOP_MID, 0, 198);
    lv_obj_set_flex_flow(stat_row, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(stat_row, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_style_pad_column(stat_row, 18, 0);
    lv_obj_remove_flag(stat_row, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);

    s_sc_ico_batt = make_icon(stat_row, &botbod_icon_battery, UI_COL_TEXT);
    s_sc_clock_lbl = make_label(stat_row, "08:53", font_clock_40(), UI_COL_TEXT);
    s_sc_ico_wifi = make_icon(stat_row, &botbod_icon_wifi, UI_COL_TEXT);

    s_sc_status_lbl = make_label(s_shortcuts_panel, "", font_16(), UI_COL_SUBTEXT);
    lv_obj_align(s_sc_status_lbl, LV_ALIGN_TOP_MID, 0, 248);

    /* 底部 3 枚官方同款高饱和主题色有机异形大按钮（左：云朵方智能体，中：正圆语音笔记，右：三叶花设置） */
    lv_obj_t *btn_row = lv_obj_create(s_shortcuts_panel);
    lv_obj_remove_style_all(btn_row);
    lv_obj_set_size(btn_row, 280, 96);
    lv_obj_align(btn_row, LV_ALIGN_TOP_MID, 0, 276);
    lv_obj_set_flex_flow(btn_row, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(btn_row, LV_FLEX_ALIGN_SPACE_BETWEEN, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_remove_flag(btn_row, LV_OBJ_FLAG_SCROLLABLE);

    const lv_image_dsc_t *shapes[3] = {
        &botbod_shape_squircle,
        &botbod_shape_circle,
        &botbod_shape_clover,
    };
    const lv_image_dsc_t *icons[3] = {
        &botbod_icon_avatar,
        &botbod_icon_note,
        &botbod_icon_sliders,
    };
    lv_event_cb_t cbs[3] = {
        on_sc_btn_agents_cb,
        on_sc_btn_notes_cb,
        on_sc_btn_settings_cb,
    };
    int32_t szs[3] = {78, 84, 78};
    for (int i = 0; i < 3; ++i) {
        lv_obj_t *b = lv_button_create(btn_row);
        lv_obj_remove_style_all(b);
        lv_obj_set_size(b, szs[i], szs[i]);
        lv_obj_set_style_bg_opa(b, LV_OPA_TRANSP, 0);
        lv_obj_set_style_opa(b, LV_OPA_80, LV_PART_MAIN | LV_STATE_PRESSED);
        lv_obj_remove_flag(b, LV_OBJ_FLAG_SCROLLABLE);
        lv_obj_add_event_cb(b, cbs[i], LV_EVENT_CLICKED, NULL);

        s_sc_btn_bg[i] = make_icon(b, shapes[i], ui_accent());
        lv_obj_center(s_sc_btn_bg[i]);

        s_sc_btn_ico[i] = make_icon(b, icons[i], ui_on_accent());
        lv_obj_center(s_sc_btn_ico[i]);
    }

    /* 底部极简下拉返回抓手条 */
    lv_obj_t *grab = lv_button_create(s_shortcuts_panel);
    lv_obj_remove_style_all(grab);
    lv_obj_set_size(grab, 92, 28);
    lv_obj_align(grab, LV_ALIGN_BOTTOM_MID, 0, -24);
    lv_obj_add_event_cb(grab, on_overlay_close_cb, LV_EVENT_CLICKED, NULL);
    lv_obj_t *bar = lv_obj_create(grab);
    lv_obj_remove_style_all(bar);
    lv_obj_set_size(bar, 48, 5);
    lv_obj_center(bar);
    lv_obj_set_style_radius(bar, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(bar, lv_color_hex(UI_COL_DIM), 0);
    lv_obj_set_style_bg_opa(bar, LV_OPA_COVER, 0);
    lv_obj_remove_flag(bar, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);
}

/* ---------------- P2-2：主页下滑「历史对话页」（浅冰白超大圆角黑字气泡堆叠） ---------------- */

static void rebuild_chats_view_locked(void) {
    if (!s_chats_body) return;
    lv_obj_clean(s_chats_body);
    bool en = ui_is_en();

    sub_lock();
    size_t n = s_chat_hist_count;
    s_chat_seen_rev = s_chat_hist_rev;
    if (n == 0u || !s_chat_hist) {
        sub_unlock();
        lv_obj_t *empty_card = lv_obj_create(s_chats_body);
        lv_obj_remove_style_all(empty_card);
        lv_obj_set_width(empty_card, lv_pct(100));
        lv_obj_set_height(empty_card, LV_SIZE_CONTENT);
        lv_obj_set_style_bg_color(empty_card, lv_color_hex(UI_COL_CARD), 0);
        lv_obj_set_style_bg_opa(empty_card, LV_OPA_COVER, 0);
        lv_obj_set_style_radius(empty_card, 28, 0);
        lv_obj_set_style_pad_hor(empty_card, 18, 0);
        lv_obj_set_style_pad_ver(empty_card, 18, 0);
        lv_obj_remove_flag(empty_card, LV_OBJ_FLAG_SCROLLABLE);

        lv_obj_t *el = make_label(empty_card,
                                  en ? "No chats yet.\nPress the top button to talk."
                                     : "暂无历史对话。\n点按上方按键即可开始交流。",
                                  font_18(), UI_COL_SUBTEXT);
        lv_obj_set_width(el, lv_pct(100));
        lv_label_set_long_mode(el, LV_LABEL_LONG_MODE_WRAP);
        lv_obj_set_style_text_align(el, LV_TEXT_ALIGN_CENTER, 0);
        lv_obj_set_style_text_line_space(el, 4, 0);
        return;
    }

    /* 复制到临时静态缓存快速释放锁，按最新在前居中堆叠浅冰白大圆角气泡 */
    static botbod_chat_entry_t s_snap_chats[BOTBOD_CHAT_HIST_CAP];
    if (n > BOTBOD_CHAT_HIST_CAP) n = BOTBOD_CHAT_HIST_CAP;
    memcpy(s_snap_chats, s_chat_hist, n * sizeof(botbod_chat_entry_t));
    sub_unlock();

    for (size_t k = 0; k < n; ++k) {
        const botbod_chat_entry_t *ent = &s_snap_chats[n - 1u - k];
        lv_obj_t *bubble = lv_obj_create(s_chats_body);
        lv_obj_remove_style_all(bubble);
        lv_obj_set_width(bubble, lv_pct(100));
        lv_obj_set_height(bubble, LV_SIZE_CONTENT);
        lv_obj_set_style_bg_color(bubble, lv_color_hex(ent->is_user ? UI_COL_ICE_USER : UI_COL_ICE_CARD), 0);
        lv_obj_set_style_bg_opa(bubble, LV_OPA_COVER, 0);
        lv_obj_set_style_radius(bubble, 30, 0);
        lv_obj_set_style_pad_hor(bubble, 18, 0);
        lv_obj_set_style_pad_ver(bubble, 14, 0);
        lv_obj_remove_flag(bubble, LV_OBJ_FLAG_SCROLLABLE);

        char wrapped[240];
        format_cjk_kinsoku_wrap(ent->text, font_18(), 262, wrapped, sizeof(wrapped));
        lv_obj_t *bl = make_label(bubble, wrapped, font_18(), UI_COL_ICE_TEXT);
        lv_obj_set_width(bl, lv_pct(100));
        lv_label_set_long_mode(bl, LV_LABEL_LONG_MODE_WRAP);
        lv_obj_set_style_text_align(bl, LV_TEXT_ALIGN_CENTER, 0);
        lv_obj_set_style_text_line_space(bl, 3, 0);
    }
}

static void build_chats_panel(lv_obj_t *parent, const botbod_round_layout_t *layout) {
    s_chats_panel = lv_obj_create(parent);
    lv_obj_remove_style_all(s_chats_panel);
    lv_obj_set_size(s_chats_panel, lv_pct(100), lv_pct(100));
    lv_obj_set_style_bg_color(s_chats_panel, lv_color_hex(UI_COL_BG), 0);
    lv_obj_set_style_bg_opa(s_chats_panel, LV_OPA_COVER, 0);
    lv_obj_add_flag(s_chats_panel, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_HIDDEN);
    lv_obj_remove_flag(s_chats_panel, LV_OBJ_FLAG_SCROLLABLE | LV_OBJ_FLAG_GESTURE_BUBBLE);

    int32_t list_w = s_comp_list_w;
    s_chats_list = lv_obj_create(s_chats_panel);
    lv_obj_remove_style_all(s_chats_list);
    lv_obj_set_size(s_chats_list, list_w, (int32_t)layout->screen_h);
    lv_obj_center(s_chats_list);
    lv_obj_set_style_bg_opa(s_chats_list, LV_OPA_TRANSP, 0);
    lv_obj_set_style_pad_top(s_chats_list, 64, 0);
    lv_obj_set_style_pad_bottom(s_chats_list, 86, 0);
    lv_obj_set_style_pad_hor(s_chats_list, 4, 0);
    lv_obj_set_style_pad_row(s_chats_list, 12, 0);
    lv_obj_set_flex_flow(s_chats_list, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_flex_align(s_chats_list, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_scroll_dir(s_chats_list, LV_DIR_VER);
    lv_obj_set_scrollbar_mode(s_chats_list, LV_SCROLLBAR_MODE_OFF);
    lv_obj_remove_flag(s_chats_list, LV_OBJ_FLAG_SCROLL_CHAIN_VER);
    lv_obj_add_event_cb(s_chats_list, on_any_touch_activity_cb, LV_EVENT_SCROLL, NULL);

    s_chats_hdr = make_subpage_back_header(s_chats_list, "历史对话", on_overlay_close_cb);

    s_chats_body = lv_obj_create(s_chats_list);
    lv_obj_remove_style_all(s_chats_body);
    lv_obj_set_width(s_chats_body, lv_pct(100));
    lv_obj_set_height(s_chats_body, LV_SIZE_CONTENT);
    lv_obj_set_flex_flow(s_chats_body, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_style_pad_row(s_chats_body, 12, 0);
    lv_obj_remove_flag(s_chats_body, LV_OBJ_FLAG_SCROLLABLE);

    add_vertical_fade_masks(s_chats_panel, list_w);
    rebuild_chats_view_locked();
}

/* ---------------- P2-5A：全主题色「录音笔记卡」（对标实拍图 + QMI8658 翻转手势控录） ---------------- */

static void update_notes_visuals_locked(uint64_t now_ms) {
    bool en = ui_is_en();
    uint32_t sec = s_notes_elapsed_sec;
    if (s_notes_recording && now_ms > s_notes_start_ms) {
        sec = (uint32_t)((now_ms - s_notes_start_ms) / 1000ULL);
        s_notes_elapsed_sec = sec;
    }
    uint32_t mins = (sec / 60u) % 100u;
    uint32_t rem_s = sec % 60u;

    if (s_notes_state_lbl) {
        lv_label_set_text(s_notes_state_lbl,
                          s_notes_recording ? (en ? "RECORDING" : "录音中")
                                            : (en ? "READY" : "就绪"));
    }
    if (s_notes_timer_lbl) {
        lv_label_set_text_fmt(s_notes_timer_lbl,
                              en ? "%02u MIN  %02u SEC" : "%02u 分  %02u 秒",
                              (unsigned)mins, (unsigned)rem_s);
    }
    if (s_notes_btn_lbl) {
        lv_label_set_text(s_notes_btn_lbl,
                          s_notes_recording ? (en ? "Stop" : "结束保存")
                                            : (en ? "Start" : "开始记录"));
    }
    if (s_notes_hint_lbl) {
        lv_label_set_text(s_notes_hint_lbl,
                          en ? "Flip to record · PWR back" : "翻转控录 · 短按上键返回");
    }

    /* 左大圆内 5 颗点：就绪时呈 5 颗经典黑圆点；录音时动态跳动为声波短柱 */
    float lvl = s_notes_recording ? botbod_board_get_audio_level() : 0.0f;
    float t = (float)(now_ms % 10000ULL) * 0.004f;
    for (int i = 0; i < 5; ++i) {
        if (!s_notes_dots[i]) continue;
        int32_t h = 11;
        if (s_notes_recording) {
            float wave = 0.35f + 0.65f * fabsf(sinf(t + (float)i * 0.9f));
            float gain = (lvl > 0.05f) ? sqrtf(lvl) : 0.55f;
            h = 11 + (int32_t)(28.0f * wave * gain);
        }
        lv_obj_set_size(s_notes_dots[i], 11, h);
    }
}

static void apply_notes_theme_locked(void) {
    uint32_t acc = ui_accent();
    uint32_t deep = ui_deep_accent();
    uint32_t on_acc = ui_on_accent();
    if (s_notes_card) {
        lv_obj_set_style_bg_color(s_notes_card, lv_color_hex(acc), 0);
    }
    if (s_notes_left_orb) {
        lv_obj_set_style_bg_color(s_notes_left_orb, lv_color_hex(deep), 0);
    }
    for (int i = 0; i < 5; ++i) {
        if (s_notes_dots[i]) {
            lv_obj_set_style_bg_color(s_notes_dots[i], lv_color_hex(on_acc), 0);
        }
    }
    recolor_icon(s_notes_avatar_ico, acc);
    if (s_notes_state_lbl) lv_obj_set_style_text_color(s_notes_state_lbl, lv_color_hex(on_acc), 0);
    if (s_notes_timer_lbl) lv_obj_set_style_text_color(s_notes_timer_lbl, lv_color_hex(on_acc), 0);
    if (s_notes_hint_lbl) lv_obj_set_style_text_color(s_notes_hint_lbl, lv_color_hex(on_acc), 0);
    if (s_notes_btn) apply_press_feedback(s_notes_btn, deep, on_acc);
}

static void toggle_notes_recording_locked(uint64_t now_ms) {
    if (!s_notes_recording) {
        s_notes_recording = true;
        s_notes_start_ms = now_ms;
        s_notes_elapsed_sec = 0;
        botbod_app_set_talking_from_ui(true);
        botbod_ui_show_toast(ui_is_en() ? "Voice Note Started" : "语音笔记已开始录音");
    } else {
        s_notes_recording = false;
        botbod_app_set_talking_from_ui(false);
        char note_entry[96];
        snprintf(note_entry, sizeof(note_entry),
                 ui_is_en() ? "Voice note saved (%02u:%02u)" : "已保存语音笔记（%02u:%02u）",
                 (unsigned)(s_notes_elapsed_sec / 60u), (unsigned)(s_notes_elapsed_sec % 60u));
        botbod_ui_menu_record_chat(true, note_entry);
        botbod_ui_show_toast(note_entry);
    }
    update_notes_visuals_locked(now_ms);
}

static void on_notes_toggle_btn_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    uint64_t now_ms = (uint64_t)(esp_timer_get_time() / 1000LL);
    toggle_notes_recording_locked(now_ms);
}

static void build_notes_panel(lv_obj_t *parent) {
    s_notes_panel = lv_obj_create(parent);
    lv_obj_remove_style_all(s_notes_panel);
    lv_obj_set_size(s_notes_panel, lv_pct(100), lv_pct(100));
    lv_obj_set_style_bg_color(s_notes_panel, lv_color_hex(UI_COL_BG), 0);
    lv_obj_set_style_bg_opa(s_notes_panel, LV_OPA_COVER, 0);
    lv_obj_add_flag(s_notes_panel, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_HIDDEN);
    lv_obj_remove_flag(s_notes_panel, LV_OBJ_FLAG_SCROLLABLE | LV_OBJ_FLAG_GESTURE_BUBBLE);

    /* 紧贴纯圆屏的全主题色圆形大卡（100% 复刻官方实拍黄色录音笔记卡） */
    s_notes_card = lv_obj_create(s_notes_panel);
    lv_obj_remove_style_all(s_notes_card);
    lv_obj_set_size(s_notes_card, 434, 434);
    lv_obj_center(s_notes_card);
    lv_obj_set_style_radius(s_notes_card, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(s_notes_card, lv_color_hex(ui_accent()), 0);
    lv_obj_set_style_bg_opa(s_notes_card, LV_OPA_COVER, 0);
    lv_obj_remove_flag(s_notes_card, LV_OBJ_FLAG_SCROLLABLE);

    /* 上半区双大圆（左：深同色圆含 5 点/声波；右：纯黑圆含角色徽章） */
    lv_obj_t *orbs_row = lv_obj_create(s_notes_card);
    lv_obj_remove_style_all(orbs_row);
    lv_obj_set_size(orbs_row, 268, 126);
    lv_obj_align(orbs_row, LV_ALIGN_TOP_MID, 0, 74);
    lv_obj_set_flex_flow(orbs_row, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(orbs_row, LV_FLEX_ALIGN_SPACE_BETWEEN, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_remove_flag(orbs_row, LV_OBJ_FLAG_SCROLLABLE);

    s_notes_left_orb = lv_obj_create(orbs_row);
    lv_obj_remove_style_all(s_notes_left_orb);
    lv_obj_set_size(s_notes_left_orb, 122, 122);
    lv_obj_set_style_radius(s_notes_left_orb, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(s_notes_left_orb, lv_color_hex(ui_deep_accent()), 0);
    lv_obj_set_style_bg_opa(s_notes_left_orb, 90, 0);
    lv_obj_set_flex_flow(s_notes_left_orb, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(s_notes_left_orb, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_style_pad_column(s_notes_left_orb, 6, 0);
    lv_obj_remove_flag(s_notes_left_orb, LV_OBJ_FLAG_SCROLLABLE | LV_OBJ_FLAG_CLICKABLE);
    for (int i = 0; i < 5; ++i) {
        s_notes_dots[i] = lv_obj_create(s_notes_left_orb);
        lv_obj_remove_style_all(s_notes_dots[i]);
        lv_obj_set_size(s_notes_dots[i], 11, 11);
        lv_obj_set_style_radius(s_notes_dots[i], LV_RADIUS_CIRCLE, 0);
        lv_obj_set_style_bg_color(s_notes_dots[i], lv_color_hex(ui_on_accent()), 0);
        lv_obj_set_style_bg_opa(s_notes_dots[i], LV_OPA_COVER, 0);
        lv_obj_remove_flag(s_notes_dots[i], LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);
    }

    lv_obj_t *right_orb = lv_button_create(orbs_row);
    lv_obj_remove_style_all(right_orb);
    lv_obj_set_size(right_orb, 122, 122);
    lv_obj_set_style_radius(right_orb, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(right_orb, lv_color_hex(UI_COL_BG), 0);
    lv_obj_set_style_bg_opa(right_orb, LV_OPA_COVER, 0);
    lv_obj_remove_flag(right_orb, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_add_event_cb(right_orb, on_overlay_close_cb, LV_EVENT_CLICKED, NULL);
    s_notes_avatar_ico = make_icon(right_orb, &botbod_icon_avatar, ui_accent());
    lv_obj_set_style_transform_pivot_x(s_notes_avatar_ico, 12, 0);
    lv_obj_set_style_transform_pivot_y(s_notes_avatar_ico, 12, 0);
    lv_obj_set_style_transform_scale(s_notes_avatar_ico, 512, 0); /* 2x 居中放大至 48x48 */
    lv_obj_center(s_notes_avatar_ico);

    /* 中间状态 + 计时行 */
    lv_obj_t *mid_row = lv_obj_create(s_notes_card);
    lv_obj_remove_style_all(mid_row);
    lv_obj_set_size(mid_row, 290, 38);
    lv_obj_align(mid_row, LV_ALIGN_TOP_MID, 0, 224);
    lv_obj_set_flex_flow(mid_row, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(mid_row, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_style_pad_column(mid_row, 16, 0);
    lv_obj_remove_flag(mid_row, LV_OBJ_FLAG_SCROLLABLE | LV_OBJ_FLAG_CLICKABLE);

    s_notes_state_lbl = make_label(mid_row, "就绪", font_16(), ui_on_accent());
    lv_obj_set_style_text_letter_space(s_notes_state_lbl, 3, 0);
    s_notes_timer_lbl = make_label(mid_row, "00 分  00 秒", font_22(), ui_on_accent());

    /* 底部深主题色大圆角胶囊按钮 Start / Stop */
    s_notes_btn = lv_button_create(s_notes_card);
    lv_obj_remove_style_all(s_notes_btn);
    lv_obj_set_size(s_notes_btn, 250, 62);
    lv_obj_align(s_notes_btn, LV_ALIGN_TOP_MID, 0, 282);
    lv_obj_set_style_radius(s_notes_btn, LV_RADIUS_CIRCLE, 0);
    apply_press_feedback(s_notes_btn, ui_deep_accent(), ui_on_accent());
    lv_obj_add_event_cb(s_notes_btn, on_notes_toggle_btn_cb, LV_EVENT_CLICKED, NULL);
    s_notes_btn_lbl = make_label(s_notes_btn, "开始记录", font_22(), UI_COL_TEXT);
    lv_obj_center(s_notes_btn_lbl);

    s_notes_hint_lbl = make_label(s_notes_card, "翻转控录 · 短按上键返回", font_16(), ui_on_accent());
    lv_obj_set_style_text_opa(s_notes_hint_lbl, 175, 0);
    lv_obj_align(s_notes_hint_lbl, LV_ALIGN_BOTTOM_MID, 0, -42);

    apply_notes_theme_locked();
}

/* ---------------- P2-5B：电源/重置官方同款滑动确认条（Slide to Reboot / Reset） ---------------- */

#define UI_SLIDE_TRACK_W 288
#define UI_SLIDE_TRACK_H 62
#define UI_SLIDE_KNOB_SZ 54
#define UI_SLIDE_MIN_X   4
#define UI_SLIDE_MAX_X   (UI_SLIDE_TRACK_W - UI_SLIDE_KNOB_SZ - 4)

static void slide_knob_set_x_cb(void *var, int32_t v) {
    s_slide_knob_x = v;
    lv_obj_set_x((lv_obj_t *)var, v);
}

static void apply_slide_confirm_theme_locked(void) {
    uint32_t col = s_slide_is_reset ? UI_COL_DANGER : ui_accent();
    uint32_t on_col = s_slide_is_reset ? UI_COL_TEXT : ui_on_accent();
    if (s_slide_ico) {
        lv_image_set_src(s_slide_ico, s_slide_is_reset ? &botbod_icon_trash : &botbod_icon_power);
        recolor_icon(s_slide_ico, col);
    }
    if (s_slide_knob) {
        lv_obj_set_style_bg_color(s_slide_knob, lv_color_hex(col), 0);
    }
    if (s_slide_knob_ico) {
        recolor_icon(s_slide_knob_ico, on_col);
    }
}

static void trigger_slide_confirmed_action_locked(void) {
    bool is_reset = s_slide_is_reset;
    close_overlay_view_locked();
    if (is_reset) {
        s_reset_confirm_until_ms = 0;
        s_comp_snap_bots_dirty = true;
        botbod_net_clear_pairing_and_reconnect();
        botbod_ui_show_toast(ui_is_en() ? "Pairing credentials cleared" : "已清除配网凭证");
    } else {
        s_reboot_confirm_until_ms = 0;
        botbod_ui_show_toast(ui_is_en() ? "Rebooting device..." : "正在重启设备...");
        botbod_net_request_restart();
    }
}

static void open_slide_confirm_locked(bool is_reset) {
    s_slide_is_reset = is_reset;
    s_slide_knob_x = UI_SLIDE_MIN_X;
    s_slide_dragging = false;
    bool en = ui_is_en();

    if (s_slide_title) {
        lv_label_set_text(s_slide_title,
                          is_reset ? (en ? "Reset Device" : "重置设备")
                                   : (en ? "Power" : "电源重启"));
    }
    if (s_slide_sub) {
        lv_label_set_text(s_slide_sub,
                          is_reset ? (en ? "Clear pairing & access tokens" : "清除配网凭证与令牌")
                                   : (en ? "Restart your device now" : "立即重新启动本机设备"));
    }
    if (s_slide_hint) {
        lv_label_set_text(s_slide_hint,
                          is_reset ? (en ? "Slide to Reset" : "向右滑动重置")
                                   : (en ? "Slide to Reboot" : "向右滑动重启"));
    }
    if (s_slide_cancel_lbl) {
        lv_label_set_text(s_slide_cancel_lbl, en ? "Cancel" : "取消");
    }
    if (s_slide_knob) {
        lv_anim_delete(s_slide_knob, slide_knob_set_x_cb);
        lv_obj_set_x(s_slide_knob, UI_SLIDE_MIN_X);
    }
    apply_slide_confirm_theme_locked();
    open_overlay_view_locked(UI_VIEW_SLIDE_CONFIRM);
}

static void on_slide_knob_event_cb(lv_event_t *e) {
    lv_event_code_t code = lv_event_get_code(e);
    lv_indev_t *indev = lv_event_get_indev(e);
    lv_point_t pt = {0, 0};
    if (indev) lv_indev_get_point(indev, &pt);

    if (code == LV_EVENT_PRESSED) {
        botbod_app_poke_activity();
        lv_anim_delete(s_slide_knob, slide_knob_set_x_cb);
        s_slide_drag_start_x = pt.x - s_slide_knob_x;
        s_slide_dragging = true;
    } else if (code == LV_EVENT_PRESSING && s_slide_dragging) {
        int32_t nx = pt.x - s_slide_drag_start_x;
        if (nx < UI_SLIDE_MIN_X) nx = UI_SLIDE_MIN_X;
        if (nx > UI_SLIDE_MAX_X) nx = UI_SLIDE_MAX_X;
        s_slide_knob_x = nx;
        lv_obj_set_x(s_slide_knob, nx);
    } else if (code == LV_EVENT_RELEASED || code == LV_EVENT_PRESS_LOST) {
        if (!s_slide_dragging) return;
        s_slide_dragging = false;
        int32_t threshold = UI_SLIDE_MIN_X + ((UI_SLIDE_MAX_X - UI_SLIDE_MIN_X) * 82) / 100;
        if (s_slide_knob_x >= threshold) {
            trigger_slide_confirmed_action_locked();
        } else {
            /* 若仅轻点未拖动，支持 4 秒内二次点击兜底提示并自动弹簧回弹归零 */
            uint64_t now = (uint64_t)(esp_timer_get_time() / 1000LL);
            if (s_slide_knob_x <= UI_SLIDE_MIN_X + 8) {
                if (s_slide_is_reset) {
                    if (now < s_reset_confirm_until_ms) {
                        trigger_slide_confirmed_action_locked();
                        return;
                    }
                    s_reset_confirm_until_ms = now + 4000ULL;
                    if (s_slide_hint) {
                        lv_label_set_text(s_slide_hint,
                                          ui_is_en() ? "Tap Again to Reset" : "再点一次确认重置");
                    }
                } else {
                    if (now < s_reboot_confirm_until_ms) {
                        trigger_slide_confirmed_action_locked();
                        return;
                    }
                    s_reboot_confirm_until_ms = now + 4000ULL;
                    if (s_slide_hint) {
                        lv_label_set_text(s_slide_hint,
                                          ui_is_en() ? "Tap Again to Reboot" : "再点一次确认重启");
                    }
                }
            }
            lv_anim_t a;
            lv_anim_init(&a);
            lv_anim_set_var(&a, s_slide_knob);
            lv_anim_set_values(&a, s_slide_knob_x, UI_SLIDE_MIN_X);
            lv_anim_set_duration(&a, 220);
            lv_anim_set_path_cb(&a, lv_anim_path_overshoot);
            lv_anim_set_exec_cb(&a, slide_knob_set_x_cb);
            lv_anim_start(&a);
        }
    }
}

static void build_slide_confirm_panel(lv_obj_t *parent) {
    s_slide_panel = lv_obj_create(parent);
    lv_obj_remove_style_all(s_slide_panel);
    lv_obj_set_size(s_slide_panel, lv_pct(100), lv_pct(100));
    lv_obj_set_style_bg_color(s_slide_panel, lv_color_hex(UI_COL_BG), 0);
    lv_obj_set_style_bg_opa(s_slide_panel, LV_OPA_COVER, 0);
    lv_obj_add_flag(s_slide_panel, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_HIDDEN);
    lv_obj_remove_flag(s_slide_panel, LV_OBJ_FLAG_SCROLLABLE | LV_OBJ_FLAG_GESTURE_BUBBLE);

    lv_obj_t *col = lv_obj_create(s_slide_panel);
    lv_obj_remove_style_all(col);
    lv_obj_set_size(col, 316, 336);
    lv_obj_center(col);
    lv_obj_set_flex_flow(col, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_flex_align(col, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_style_pad_row(col, 14, 0);
    lv_obj_remove_flag(col, LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *ico_box = lv_obj_create(col);
    lv_obj_remove_style_all(ico_box);
    lv_obj_set_size(ico_box, 58, 58);
    lv_obj_set_style_radius(ico_box, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(ico_box, lv_color_hex(UI_COL_CARD), 0);
    lv_obj_set_style_bg_opa(ico_box, LV_OPA_COVER, 0);
    lv_obj_remove_flag(ico_box, LV_OBJ_FLAG_SCROLLABLE | LV_OBJ_FLAG_CLICKABLE);
    s_slide_ico = make_icon(ico_box, &botbod_icon_power, ui_accent());
    lv_obj_center(s_slide_ico);

    s_slide_title = make_label(col, "电源重启", font_28(), UI_COL_TEXT);
    s_slide_sub = make_label(col, "立即重新启动本机设备", font_16(), UI_COL_SUBTEXT);
    lv_obj_set_style_text_align(s_slide_sub, LV_TEXT_ALIGN_CENTER, 0);

    /* 粗圆角滑动确认轨道 + 高亮圆形滑块 */
    s_slide_track = lv_obj_create(col);
    lv_obj_remove_style_all(s_slide_track);
    lv_obj_set_size(s_slide_track, UI_SLIDE_TRACK_W, UI_SLIDE_TRACK_H);
    lv_obj_set_style_radius(s_slide_track, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(s_slide_track, lv_color_hex(0x1C1E26u), 0);
    lv_obj_set_style_bg_opa(s_slide_track, LV_OPA_COVER, 0);
    lv_obj_remove_flag(s_slide_track, LV_OBJ_FLAG_SCROLLABLE);

    s_slide_hint = make_label(s_slide_track, "向右滑动重启", font_18(), UI_COL_SUBTEXT);
    lv_obj_align(s_slide_hint, LV_ALIGN_CENTER, 20, 0);

    s_slide_knob = lv_button_create(s_slide_track);
    lv_obj_remove_style_all(s_slide_knob);
    lv_obj_set_size(s_slide_knob, UI_SLIDE_KNOB_SZ, UI_SLIDE_KNOB_SZ);
    lv_obj_align(s_slide_knob, LV_ALIGN_LEFT_MID, UI_SLIDE_MIN_X, 0);
    lv_obj_set_style_radius(s_slide_knob, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(s_slide_knob, lv_color_hex(ui_accent()), 0);
    lv_obj_set_style_bg_opa(s_slide_knob, LV_OPA_COVER, 0);
    lv_obj_remove_flag(s_slide_knob, LV_OBJ_FLAG_SCROLLABLE | LV_OBJ_FLAG_GESTURE_BUBBLE);
    lv_obj_add_event_cb(s_slide_knob, on_slide_knob_event_cb, LV_EVENT_PRESSED, NULL);
    lv_obj_add_event_cb(s_slide_knob, on_slide_knob_event_cb, LV_EVENT_PRESSING, NULL);
    lv_obj_add_event_cb(s_slide_knob, on_slide_knob_event_cb, LV_EVENT_RELEASED, NULL);
    lv_obj_add_event_cb(s_slide_knob, on_slide_knob_event_cb, LV_EVENT_PRESS_LOST, NULL);

    s_slide_knob_ico = make_icon(s_slide_knob, &botbod_icon_chevron, ui_on_accent());
    lv_obj_center(s_slide_knob_ico);

    lv_obj_t *btn_cancel = lv_button_create(col);
    lv_obj_remove_style_all(btn_cancel);
    lv_obj_set_size(btn_cancel, 136, 44);
    lv_obj_set_style_radius(btn_cancel, LV_RADIUS_CIRCLE, 0);
    apply_press_feedback(btn_cancel, UI_COL_CARD, UI_COL_CARD_PRESS);
    s_slide_cancel_lbl = make_label(btn_cancel, "取消", font_18(), UI_COL_SUBTEXT);
    lv_obj_center(s_slide_cancel_lbl);
    lv_obj_add_event_cb(btn_cancel, on_overlay_close_cb, LV_EVENT_CLICKED, NULL);
}

/* ---------------- 全屏叠加功能视图统一调度 ---------------- */

static void open_overlay_view_locked(ui_overlay_view_t view) {
    s_active_overlay_view = view;
    s_comp_mode = COMP_NONE;
    s_tile_scrolling = false;
    botbod_avatar_set_worker_paused(true);
    if (s_voice_arc_opa > 0u || s_voice_arc_base) {
        voice_arc_release_locked();
    }

    if (s_shortcuts_panel) {
        if (view == UI_VIEW_SHORTCUTS) {
            if (s_sc_avatar_canvas && s_canvas_buf && s_canvas_w > 0 && s_canvas_h > 0) {
                lv_canvas_set_buffer(s_sc_avatar_canvas, s_canvas_buf, s_canvas_w, s_canvas_h,
                                     LV_COLOR_FORMAT_RGB565);
            }
            char clk[16] = "08:53";
            (void)botbod_app_get_clock_str(clk, sizeof(clk));
            if (s_sc_clock_lbl) lv_label_set_text(s_sc_clock_lbl, clk);
            recolor_icon(s_sc_ico_wifi, botbod_net_is_wifi_connected() ? UI_COL_TEXT : UI_COL_DIM);
            if (s_sc_status_lbl) {
                char bot_name[BOTBOD_DISPLAY_NAME_MAX + 1] = "";
                botbod_ui_get_active_bot(NULL, 0, bot_name, sizeof(bot_name));
                lv_label_set_text(s_sc_status_lbl, bot_name[0] ? bot_name : "BotBod");
            }
            lv_obj_remove_flag(s_shortcuts_panel, LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_add_flag(s_shortcuts_panel, LV_OBJ_FLAG_HIDDEN);
        }
    }
    if (s_chats_panel) {
        if (view == UI_VIEW_CHATS) {
            if (s_chats_hdr) lv_label_set_text(s_chats_hdr, ui_is_en() ? "PAST CHATS" : "历史对话");
            rebuild_chats_view_locked();
            if (s_chats_list) lv_obj_scroll_to_y(s_chats_list, 0, LV_ANIM_OFF);
            lv_obj_remove_flag(s_chats_panel, LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_add_flag(s_chats_panel, LV_OBJ_FLAG_HIDDEN);
        }
    }
    if (s_notes_panel) {
        if (view == UI_VIEW_NOTES) {
            uint64_t now_ms = (uint64_t)(esp_timer_get_time() / 1000LL);
            apply_notes_theme_locked();
            update_notes_visuals_locked(now_ms);
            lv_obj_remove_flag(s_notes_panel, LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_add_flag(s_notes_panel, LV_OBJ_FLAG_HIDDEN);
        }
    }
    if (s_slide_panel) {
        if (view == UI_VIEW_SLIDE_CONFIRM) {
            lv_obj_remove_flag(s_slide_panel, LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_add_flag(s_slide_panel, LV_OBJ_FLAG_HIDDEN);
        }
    }
    sync_island_visibility_locked();
    if (lv_screen_active()) {
        lv_obj_invalidate(lv_screen_active());
    }
    kick_refresh_now();
}

static void close_overlay_view_locked(void) {
    if (s_notes_recording) {
        s_notes_recording = false;
        botbod_app_set_talking_from_ui(false);
        if (s_notes_elapsed_sec >= 1u) {
            char note_entry[96];
            snprintf(note_entry, sizeof(note_entry),
                     ui_is_en() ? "Voice note saved (%02u:%02u)" : "已保存语音笔记（%02u:%02u）",
                     (unsigned)(s_notes_elapsed_sec / 60u), (unsigned)(s_notes_elapsed_sec % 60u));
            botbod_ui_menu_record_chat(true, note_entry);
            if (!botbod_ui_has_approval()) {
                botbod_ui_show_toast(note_entry);
            }
        }
    }
    if (s_slide_knob) {
        lv_anim_delete(s_slide_knob, slide_knob_set_x_cb);
        lv_obj_set_x(s_slide_knob, UI_SLIDE_MIN_X);
    }
    s_slide_knob_x = UI_SLIDE_MIN_X;
    s_slide_dragging = false;
    s_active_overlay_view = UI_VIEW_NONE;
    if (s_shortcuts_panel) lv_obj_add_flag(s_shortcuts_panel, LV_OBJ_FLAG_HIDDEN);
    if (s_chats_panel) lv_obj_add_flag(s_chats_panel, LV_OBJ_FLAG_HIDDEN);
    if (s_notes_panel) lv_obj_add_flag(s_notes_panel, LV_OBJ_FLAG_HIDDEN);
    if (s_slide_panel) lv_obj_add_flag(s_slide_panel, LV_OBJ_FLAG_HIDDEN);
    s_comp_home_force_full = true;
    botbod_avatar_set_worker_paused(s_active_page_idx != 0);
    update_page_indicators_locked(s_active_page_idx);
    sync_island_visibility_locked();
    if (s_tileview) {
        lv_obj_invalidate(s_tileview);
    }
    kick_refresh_now();
}


/* ---------------- 顶层浮层：分页点、Toast、高危审批、80MHz 试运行与四大 P2 视图 ---------------- */

/* P1-8：外圈倒计时弧内缩至 452x452（距 466 物理圆边留 7 px 安全余量，彻底避开盖板黑边吃边） */
static lv_obj_t *make_edge_countdown_arc(lv_obj_t *parent, uint32_t color_hex) {
    lv_obj_t *arc = lv_arc_create(parent);
    lv_obj_remove_style_all(arc);
    lv_obj_set_size(arc, 452, 452);
    lv_obj_center(arc);
    lv_arc_set_bg_angles(arc, 0, 360);
    lv_arc_set_rotation(arc, 270);
    lv_arc_set_range(arc, 0, 1000);
    lv_arc_set_value(arc, 1000);
    lv_obj_set_style_arc_width(arc, 6, LV_PART_MAIN);
    lv_obj_set_style_arc_color(arc, lv_color_hex(UI_COL_ARC_TRACK), LV_PART_MAIN);
    lv_obj_set_style_arc_opa(arc, LV_OPA_COVER, LV_PART_MAIN);
    lv_obj_set_style_arc_width(arc, 6, LV_PART_INDICATOR);
    lv_obj_set_style_arc_color(arc, lv_color_hex(color_hex), LV_PART_INDICATOR);
    lv_obj_set_style_arc_opa(arc, LV_OPA_COVER, LV_PART_INDICATOR);
    lv_obj_set_style_arc_rounded(arc, true, LV_PART_INDICATOR);
    lv_obj_remove_flag(arc, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);
    return arc;
}

static void build_top_overlays(const botbod_round_layout_t *layout) {
    lv_obj_t *top = lv_layer_top();

    /* 1. 底部极简 3 点分页指示（主页常态隐藏，滑动或非主页显现，接入动态主题色） */
    s_dot_bar = lv_obj_create(top);
    lv_obj_remove_style_all(s_dot_bar);
    lv_obj_set_size(s_dot_bar, 68, 18);
    lv_obj_align(s_dot_bar, LV_ALIGN_BOTTOM_MID, 0, -14);
    lv_obj_set_flex_flow(s_dot_bar, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(s_dot_bar, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_style_pad_column(s_dot_bar, 8, 0);
    lv_obj_add_flag(s_dot_bar, LV_OBJ_FLAG_CLICKABLE);
    lv_obj_remove_flag(s_dot_bar, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_add_event_cb(s_dot_bar, on_page_dots_clicked_cb, LV_EVENT_CLICKED, NULL);
    for (int i = 0; i < 3; ++i) {
        s_page_dots[i] = make_dot(s_dot_bar, (i == 0) ? 18 : 6, (i == 0) ? ui_accent() : UI_COL_DIM);
    }

    /* 2. P2 全屏叠加功能视图（置于模态审批与 Toast 之下，保证安全弹窗永远最高优先级） */
    build_shortcuts_panel(top);
    build_chats_panel(top, layout);
    build_notes_panel(top);
    build_slide_confirm_panel(top);

    /* 3. 顶栏灵动岛 Toast 胶囊 */
    s_top_pill = lv_button_create(top);
    lv_obj_remove_style_all(s_top_pill);
    lv_obj_set_height(s_top_pill, 34);
    lv_obj_set_width(s_top_pill, LV_SIZE_CONTENT);
    lv_obj_set_style_max_width(s_top_pill, 248, 0);
    lv_obj_align(s_top_pill, LV_ALIGN_TOP_MID, 0, 22);
    lv_obj_set_style_radius(s_top_pill, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(s_top_pill, lv_color_hex(UI_COL_CARD), 0);
    lv_obj_set_style_bg_opa(s_top_pill, LV_OPA_COVER, 0);
    lv_obj_set_style_pad_hor(s_top_pill, 14, 0);
    lv_obj_set_style_pad_ver(s_top_pill, 5, 0);
    lv_obj_set_style_pad_column(s_top_pill, 8, 0);
    lv_obj_set_flex_flow(s_top_pill, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(s_top_pill, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_remove_flag(s_top_pill, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_add_flag(s_top_pill, LV_OBJ_FLAG_HIDDEN);
    lv_obj_add_event_cb(s_top_pill, on_top_pill_clicked_cb, LV_EVENT_CLICKED, NULL);

    s_status_dot = make_dot(s_top_pill, 8, ui_accent());
    s_top_pill_label = make_label(s_top_pill, "BotBod", font_16(), UI_COL_TEXT);
    lv_label_set_long_mode(s_top_pill_label, LV_LABEL_LONG_MODE_DOTS);
    lv_obj_set_style_max_width(s_top_pill_label, 206, 0);

    /* 4. 高危审批模态弹窗浮层（r=34 精确匹配硬件合成器查表 + 452px 外圈倒计时弧） */
    s_overlay = lv_obj_create(top);
    lv_obj_remove_style_all(s_overlay);
    lv_obj_set_size(s_overlay, lv_pct(100), lv_pct(100));
    lv_obj_set_style_bg_color(s_overlay, lv_color_hex(UI_COL_BG), 0);
    lv_obj_set_style_bg_opa(s_overlay, 224, 0);
    lv_obj_add_flag(s_overlay, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_HIDDEN);
    lv_obj_remove_flag(s_overlay, LV_OBJ_FLAG_SCROLLABLE);

    s_approval_arc = make_edge_countdown_arc(s_overlay, UI_COL_DANGER);

    s_approval_card = lv_obj_create(s_overlay);
    lv_obj_remove_style_all(s_approval_card);
    lv_obj_set_size(s_approval_card, 308, 306);
    lv_obj_center(s_approval_card);
    lv_obj_set_style_bg_color(s_approval_card, lv_color_hex(UI_COL_CARD), 0);
    lv_obj_set_style_bg_opa(s_approval_card, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(s_approval_card, 0, 0);
    lv_obj_set_style_radius(s_approval_card, 34, 0);
    lv_obj_set_style_pad_left(s_approval_card, 18, 0);
    lv_obj_set_style_pad_right(s_approval_card, 18, 0);
    lv_obj_set_style_pad_top(s_approval_card, 16, 0);
    lv_obj_set_style_pad_bottom(s_approval_card, 16, 0);
    lv_obj_set_style_pad_row(s_approval_card, 8, 0);
    lv_obj_set_flex_flow(s_approval_card, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_flex_align(s_approval_card, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_scroll_dir(s_approval_card, LV_DIR_VER);
    lv_obj_set_scrollbar_mode(s_approval_card, LV_SCROLLBAR_MODE_AUTO);
    lv_obj_set_style_width(s_approval_card, 3, LV_PART_SCROLLBAR);
    lv_obj_set_style_pad_right(s_approval_card, 4, LV_PART_SCROLLBAR);
    lv_obj_set_style_bg_color(s_approval_card, lv_color_hex(ui_accent()), LV_PART_SCROLLBAR);
    lv_obj_set_style_bg_opa(s_approval_card, 185, LV_PART_SCROLLBAR);
    lv_obj_set_style_radius(s_approval_card, LV_RADIUS_CIRCLE, LV_PART_SCROLLBAR);

    /* 5. 80 MHz 高频试运行确认弹窗（全面接入当前主题色 + 452px 安全外径倒计时弧） */
    s_trial_overlay = lv_obj_create(top);
    lv_obj_remove_style_all(s_trial_overlay);
    lv_obj_set_size(s_trial_overlay, lv_pct(100), lv_pct(100));
    lv_obj_set_style_bg_color(s_trial_overlay, lv_color_hex(UI_COL_BG), 0);
    lv_obj_set_style_bg_opa(s_trial_overlay, 224, 0);
    lv_obj_add_flag(s_trial_overlay, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_HIDDEN);
    lv_obj_remove_flag(s_trial_overlay, LV_OBJ_FLAG_SCROLLABLE);

    s_trial_arc = make_edge_countdown_arc(s_trial_overlay, ui_accent());

    s_trial_card = lv_obj_create(s_trial_overlay);
    lv_obj_remove_style_all(s_trial_card);
    lv_obj_set_size(s_trial_card, 304, 286);
    lv_obj_center(s_trial_card);
    lv_obj_set_style_bg_color(s_trial_card, lv_color_hex(UI_COL_CARD), 0);
    lv_obj_set_style_bg_opa(s_trial_card, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(s_trial_card, 0, 0);
    lv_obj_set_style_radius(s_trial_card, 34, 0);
    lv_obj_set_style_pad_hor(s_trial_card, 20, 0);
    lv_obj_set_style_pad_ver(s_trial_card, 18, 0);
    lv_obj_set_style_pad_row(s_trial_card, 12, 0);
    lv_obj_set_flex_flow(s_trial_card, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_flex_align(s_trial_card, LV_FLEX_ALIGN_SPACE_BETWEEN, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_remove_flag(s_trial_card, LV_OBJ_FLAG_SCROLLABLE);

    s_trial_badge = lv_obj_create(s_trial_card);
    lv_obj_remove_style_all(s_trial_badge);
    lv_obj_set_size(s_trial_badge, LV_SIZE_CONTENT, 30);
    lv_obj_set_style_radius(s_trial_badge, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(s_trial_badge, lv_color_hex(ui_accent_soft()), 0);
    lv_obj_set_style_bg_opa(s_trial_badge, LV_OPA_COVER, 0);
    lv_obj_set_style_pad_hor(s_trial_badge, 14, 0);
    lv_obj_set_flex_flow(s_trial_badge, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(s_trial_badge, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_remove_flag(s_trial_badge, LV_OBJ_FLAG_SCROLLABLE | LV_OBJ_FLAG_CLICKABLE);
    s_trial_ttl_lbl = make_label(s_trial_badge, "80 MHz 试运行 · 15s", font_16(), ui_accent());

    s_trial_desc_lbl = make_label(
        s_trial_card,
        "如果屏幕画面清晰正常、无花屏异常，请点下方保留高频显示；超时将自动安全回退 40 MHz。",
        font_16(), UI_COL_TEXT);
    lv_obj_set_width(s_trial_desc_lbl, lv_pct(100));
    lv_obj_set_style_text_align(s_trial_desc_lbl, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_line_space(s_trial_desc_lbl, 4, 0);
    lv_label_set_long_mode(s_trial_desc_lbl, LV_LABEL_LONG_MODE_WRAP);

    lv_obj_t *trial_btns = lv_obj_create(s_trial_card);
    lv_obj_remove_style_all(trial_btns);
    lv_obj_set_width(trial_btns, lv_pct(100));
    lv_obj_set_height(trial_btns, LV_SIZE_CONTENT);
    lv_obj_set_flex_flow(trial_btns, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_style_pad_row(trial_btns, 8, 0);
    lv_obj_remove_flag(trial_btns, LV_OBJ_FLAG_SCROLLABLE);

    s_trial_keep_btn = lv_button_create(trial_btns);
    lv_obj_remove_style_all(s_trial_keep_btn);
    lv_obj_set_width(s_trial_keep_btn, lv_pct(100));
    lv_obj_set_height(s_trial_keep_btn, 46);
    lv_obj_set_style_radius(s_trial_keep_btn, LV_RADIUS_CIRCLE, 0);
    apply_press_feedback(s_trial_keep_btn, ui_accent(), ui_deep_accent());
    s_trial_keep_lbl = make_label(s_trial_keep_btn, "保留 80 MHz", font_18(), ui_on_accent());
    lv_obj_center(s_trial_keep_lbl);
    lv_obj_add_event_cb(s_trial_keep_btn, on_trial_keep_cb, LV_EVENT_CLICKED, NULL);

    lv_obj_t *btn_rev = lv_button_create(trial_btns);
    lv_obj_remove_style_all(btn_rev);
    lv_obj_set_width(btn_rev, lv_pct(100));
    lv_obj_set_height(btn_rev, 42);
    lv_obj_set_style_radius(btn_rev, LV_RADIUS_CIRCLE, 0);
    apply_press_feedback(btn_rev, 0x242630u, 0x323542u);
    s_trial_rev_lbl = make_label(btn_rev, "回退 40 MHz", font_16(), UI_COL_SUBTEXT);
    lv_obj_center(s_trial_rev_lbl);
    lv_obj_add_event_cb(btn_rev, on_trial_revert_cb, LV_EVENT_CLICKED, NULL);
}

/* ---------------- 高危审批弹窗动态构建（四选项首眼可见 + 柔和配色 + 主题联动） ---------------- */

static uint32_t risk_color(const char *risk) {
    if (!risk) return ui_accent();
    if (strcmp(risk, "high") == 0) return UI_COL_DANGER;
    if (strcmp(risk, "medium") == 0) return UI_COL_GOLD;
    return ui_accent();
}

static const char *risk_badge_text(const char *risk, bool en) {
    if (risk && strcmp(risk, "high") == 0) return en ? "HIGH RISK" : "高危审批";
    if (risk && strcmp(risk, "medium") == 0) return en ? "MEDIUM RISK" : "中危确认";
    return en ? "CONFIRM" : "操作确认";
}

static void localize_approval_option(const char *raw, int idx, int total, bool en,
                                     char *out, size_t cap) {
    if (!raw || !raw[0]) {
        snprintf(out, cap, "%s", (idx == 0) ? (en ? "Approve" : "允许执行")
                                            : (en ? "Deny" : "拒绝执行"));
        return;
    }
    if (en) {
        if (strstr(raw, "允许") != NULL) {
            snprintf(out, cap, "Approve");
            return;
        }
        if (strstr(raw, "拒绝") != NULL) {
            snprintf(out, cap, "Deny");
            return;
        }
        if (strstr(raw, "暂停") != NULL) {
            snprintf(out, cap, "Pause");
            return;
        }
    }
    /* 清理旧式按键后缀如 " [BOOT]" / " [PWR]" 让触摸按钮文案更纯净 */
    const char *brk = strstr(raw, " [");
    if (brk && brk > raw) {
        size_t n = (size_t)(brk - raw);
        if (n >= cap) n = cap - 1;
        memcpy(out, raw, n);
        out[n] = '\0';
        return;
    }
    (void)total;
    snprintf(out, cap, "%s", raw);
}

static void render_approval_card_locked(const botbod_ui_approval_item_t *item, int64_t remain_s) {
    if (!s_approval_card || !item) return;
    lv_obj_clean(s_approval_card);
    s_approval_ttl_lbl = NULL;

    bool en = ui_is_en();
    uint32_t rcol = risk_color(item->risk_level);
    int opt_n = item->option_count;
    if (opt_n < 2) opt_n = 2;
    if (opt_n > BOTBOD_OPTIONS_MAX) opt_n = BOTBOD_OPTIONS_MAX;
    bool compact = (opt_n >= 4);

    /* 四选项模式采用紧凑间距与按钮高度，确保兜底“拒绝”项首眼 100% 可见，且滚动条绝不压盖正文 */
    lv_obj_set_size(s_approval_card, 308, compact ? 314 : 302);
    lv_obj_set_style_pad_top(s_approval_card, compact ? 12 : 16, 0);
    lv_obj_set_style_pad_bottom(s_approval_card, compact ? 12 : 16, 0);
    lv_obj_set_style_pad_left(s_approval_card, 18, 0);
    lv_obj_set_style_pad_right(s_approval_card, 20, 0);
    lv_obj_set_style_pad_row(s_approval_card, compact ? 5 : 8, 0);
    lv_obj_set_style_bg_color(s_approval_card, lv_color_hex(ui_accent()), LV_PART_SCROLLBAR);
    if (s_approval_arc) {
        lv_obj_set_style_arc_color(s_approval_arc, lv_color_hex(rcol), LV_PART_INDICATOR);
    }

    /* 顶部风险徽章 + 剩余倒计时 */
    lv_obj_t *hdr = lv_obj_create(s_approval_card);
    lv_obj_remove_style_all(hdr);
    lv_obj_set_width(hdr, lv_pct(100));
    lv_obj_set_height(hdr, LV_SIZE_CONTENT);
    lv_obj_set_flex_flow(hdr, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(hdr, LV_FLEX_ALIGN_SPACE_BETWEEN, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_remove_flag(hdr, LV_OBJ_FLAG_SCROLLABLE | LV_OBJ_FLAG_CLICKABLE);

    lv_obj_t *badge = lv_obj_create(hdr);
    lv_obj_remove_style_all(badge);
    lv_obj_set_size(badge, LV_SIZE_CONTENT, 24);
    lv_obj_set_style_radius(badge, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(badge, lv_color_hex(rcol), 0);
    lv_obj_set_style_bg_opa(badge, 46, 0);
    lv_obj_set_style_pad_hor(badge, 10, 0);
    lv_obj_set_flex_flow(badge, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(badge, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_remove_flag(badge, LV_OBJ_FLAG_SCROLLABLE | LV_OBJ_FLAG_CLICKABLE);
    (void)make_label(badge, risk_badge_text(item->risk_level, en), font_16(), rcol);

    char ttl_txt[24];
    snprintf(ttl_txt, sizeof(ttl_txt), "%lds", (long)(remain_s > 0 ? remain_s : 0));
    s_approval_ttl_lbl = make_label(hdr, ttl_txt, font_16(), rcol);

    /* 标题（禁则折行防孤字） */
    char title_buf[192];
    format_cjk_kinsoku_wrap(item->title[0] ? item->title : item->action,
                            compact ? font_18() : font_22(), 266,
                            title_buf, sizeof(title_buf));
    lv_obj_t *tlbl = make_label(s_approval_card, title_buf,
                                compact ? font_18() : font_22(), UI_COL_TEXT);
    lv_obj_set_width(tlbl, lv_pct(100));
    lv_obj_set_style_text_align(tlbl, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_line_space(tlbl, 2, 0);
    lv_label_set_long_mode(tlbl, LV_LABEL_LONG_MODE_DOTS);
    lv_obj_set_style_max_height(tlbl, compact ? 52 : 66, 0);

    /* 摘要说明 */
    if (item->summary[0] != '\0') {
        char sum_buf[256];
        format_cjk_kinsoku_wrap(item->summary, font_16(), 266, sum_buf, sizeof(sum_buf));
        lv_obj_t *slbl = make_label(s_approval_card, sum_buf, font_16(), UI_COL_SUBTEXT);
        lv_obj_set_width(slbl, lv_pct(100));
        lv_obj_set_style_text_align(slbl, LV_TEXT_ALIGN_CENTER, 0);
        lv_obj_set_style_text_line_space(slbl, 2, 0);
        lv_label_set_long_mode(slbl, LV_LABEL_LONG_MODE_DOTS);
        lv_obj_set_style_max_height(slbl, compact ? 76 : 84, 0);
    }

    /* 选项按钮区：2 项并排双胶囊；3 项纵向排布；4 项采用 2×2 网格确保全部 4 项（含拒绝）首眼完整可见 */
    lv_obj_t *btn_box = lv_obj_create(s_approval_card);
    lv_obj_remove_style_all(btn_box);
    lv_obj_set_width(btn_box, lv_pct(100));
    lv_obj_set_height(btn_box, LV_SIZE_CONTENT);
    lv_obj_set_style_pad_top(btn_box, compact ? 2 : 4, 0);
    lv_obj_remove_flag(btn_box, LV_OBJ_FLAG_SCROLLABLE);

    if (opt_n == 2) {
        lv_obj_set_flex_flow(btn_box, LV_FLEX_FLOW_ROW);
        lv_obj_set_flex_align(btn_box, LV_FLEX_ALIGN_SPACE_BETWEEN, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
        lv_obj_set_style_pad_column(btn_box, 10, 0);
    } else if (opt_n == 4) {
        lv_obj_set_flex_flow(btn_box, LV_FLEX_FLOW_ROW_WRAP);
        lv_obj_set_flex_align(btn_box, LV_FLEX_ALIGN_SPACE_BETWEEN, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_START);
        lv_obj_set_style_pad_column(btn_box, 8, 0);
        lv_obj_set_style_pad_row(btn_box, 8, 0);
    } else {
        lv_obj_set_flex_flow(btn_box, LV_FLEX_FLOW_COLUMN);
        lv_obj_set_style_pad_row(btn_box, 7, 0);
    }

    for (int i = 0; i < opt_n; ++i) {
        char opt_txt[64];
        localize_approval_option(item->options[i], i, opt_n, en, opt_txt, sizeof(opt_txt));
        bool is_approve = (i == 0);
        bool is_deny = (i == opt_n - 1);

        lv_obj_t *btn = lv_button_create(btn_box);
        lv_obj_remove_style_all(btn);
        if (opt_n == 2) {
            lv_obj_set_flex_grow(btn, 1);
            lv_obj_set_height(btn, 46);
        } else if (opt_n == 4) {
            lv_obj_set_size(btn, 130, 44);
        } else {
            lv_obj_set_width(btn, lv_pct(100));
            lv_obj_set_height(btn, 40);
        }
        lv_obj_set_style_radius(btn, LV_RADIUS_CIRCLE, 0);

        uint32_t bg = 0x262834u;
        uint32_t bg_p = 0x343746u;
        uint32_t fg = UI_COL_TEXT;
        if (is_approve) {
            bg = UI_COL_SUCCESS;
            bg_p = 0x259A5Du;
            fg = 0x0A1A11u;
        } else if (is_deny) {
            bg = 0x351C22u;
            bg_p = 0x4E2730u;
            fg = UI_COL_DANGER;
        }
        apply_press_feedback(btn, bg, bg_p);
        lv_obj_t *blbl = make_label(btn, opt_txt, compact ? font_16() : font_18(), fg);
        lv_label_set_long_mode(blbl, LV_LABEL_LONG_MODE_DOTS);
        lv_obj_set_style_max_width(blbl, (opt_n == 4) ? 116 : 220, 0);
        lv_obj_center(blbl);
        lv_obj_add_event_cb(btn, on_approval_touch_cb, LV_EVENT_PRESSED, (void *)(intptr_t)i);
        lv_obj_add_event_cb(btn, on_approval_touch_cb, LV_EVENT_PRESSING, (void *)(intptr_t)i);
        lv_obj_add_event_cb(btn, on_approval_touch_cb, LV_EVENT_CLICKED, (void *)(intptr_t)i);
    }
    lv_obj_scroll_to_y(s_approval_card, 0, LV_ANIM_OFF);
}

/* ---------------- 全界面中英双语与控件数值同步 ---------------- */

static void sync_settings_widgets_locked(void) {
    s_syncing_widgets = true;
    bool en = ui_is_en();

    /* 1. 一级 SETTINGS 主目录 */
    if (s_lbl_settings_hdr) lv_label_set_text(s_lbl_settings_hdr, en ? "SETTINGS" : "设置");
    if (s_lbl_root_conn) lv_label_set_text(s_lbl_root_conn, en ? "Connectivity" : "连接");
    if (s_lbl_root_disp) lv_label_set_text(s_lbl_root_disp, en ? "Display & Sound" : "显示与声音");
    if (s_lbl_root_pers) lv_label_set_text(s_lbl_root_pers, en ? "Personalize" : "个性化");
    if (s_lbl_root_dev) lv_label_set_text(s_lbl_root_dev, en ? "Device" : "设备");
    if (s_lbl_root_agents) lv_label_set_text(s_lbl_root_agents, en ? "Agents" : "智能体");

    /* 2. 二级子页顶部返回标题 */
    if (s_lbl_sub_conn_hdr) lv_label_set_text(s_lbl_sub_conn_hdr, en ? "CONNECTIVITY" : "连接");
    if (s_lbl_sub_disp_hdr) lv_label_set_text(s_lbl_sub_disp_hdr, en ? "DISPLAY" : "显示与声音");
    if (s_lbl_sub_pers_hdr) lv_label_set_text(s_lbl_sub_pers_hdr, en ? "PERSONALIZE" : "个性化");
    if (s_lbl_sub_dev_hdr) lv_label_set_text(s_lbl_sub_dev_hdr, en ? "DEVICE" : "设备");

    /* 3. 显示与声音子页 */
    char vbuf[64];
    int br = botbod_board_get_brightness();
    if (s_slider_brightness) lv_slider_set_value(s_slider_brightness, br, LV_ANIM_OFF);
    if (s_lbl_brightness_name) lv_label_set_text(s_lbl_brightness_name, en ? "Brightness" : "屏幕亮度");
    if (s_lbl_brightness_val) {
        snprintf(vbuf, sizeof(vbuf), "%d%%", br);
        lv_label_set_text(s_lbl_brightness_val, vbuf);
    }

    int vol = botbod_board_get_volume();
    if (s_slider_volume) lv_slider_set_value(s_slider_volume, vol, LV_ANIM_OFF);
    if (s_lbl_volume_name) lv_label_set_text(s_lbl_volume_name, en ? "Volume" : "扬声器音量");
    if (s_lbl_volume_val) {
        snprintf(vbuf, sizeof(vbuf), "%d%%", vol);
        lv_label_set_text(s_lbl_volume_val, vbuf);
    }

    int mg = botbod_board_get_mic_gain();
    if (s_slider_mic) lv_slider_set_value(s_slider_mic, mg, LV_ANIM_OFF);
    if (s_lbl_mic_name) lv_label_set_text(s_lbl_mic_name, en ? "Mic Gain" : "麦克风增益");
    if (s_lbl_mic_val) {
        snprintf(vbuf, sizeof(vbuf), "%d dB", mg);
        lv_label_set_text(s_lbl_mic_val, vbuf);
    }

    if (s_lbl_speaker) lv_label_set_text(s_lbl_speaker, en ? "Speaker" : "扬声器输出");
    if (s_lbl_speaker_sub) lv_label_set_text(s_lbl_speaker_sub, en ? "Voice playback & chimes" : "开启语音播报与提示音");
    if (s_sw_speaker) {
        if (botbod_board_get_speaker_enabled()) lv_obj_add_state(s_sw_speaker, LV_STATE_CHECKED);
        else lv_obj_remove_state(s_sw_speaker, LV_STATE_CHECKED);
    }

    if (s_lbl_sleep_hdr) lv_label_set_text(s_lbl_sleep_hdr, en ? "Screen Timeout" : "自动熄屏");
    if (s_lbl_sleep_sub) lv_label_set_text(s_lbl_sleep_sub, en ? "Keep screen awake duration" : "设置屏幕保持点亮时长");
    update_sleep_dots_locked(botbod_app_get_sleep_sec());

    if (s_lbl_qspi_title) lv_label_set_text(s_lbl_qspi_title, en ? "Display Bus" : "显示频率");
    if (s_btn_qspi_lbl) {
        format_qspi_value(vbuf, sizeof(vbuf));
        lv_label_set_text(s_btn_qspi_lbl, vbuf);
    }

    /* 4. 连接子页 */
    if (s_lbl_conn_wifi_k) lv_label_set_text(s_lbl_conn_wifi_k, "Wi-Fi");
    if (s_lbl_conn_hub_k) lv_label_set_text(s_lbl_conn_hub_k, en ? "Hub Link" : "中枢服务");
    if (s_lbl_conn_url_k) lv_label_set_text(s_lbl_conn_url_k, en ? "Hub URL" : "中枢地址");
    if (s_lbl_conn_node_k) lv_label_set_text(s_lbl_conn_node_k, en ? "Node ID" : "设备节点");
    if (s_lbl_dnd) lv_label_set_text(s_lbl_dnd, en ? "Do Not Disturb" : "夜间免打扰");
    if (s_lbl_dnd_sub) lv_label_set_text(s_lbl_dnd_sub, en ? "Silence proactive alerts" : "静默模式关闭主动提醒");
    if (s_sw_dnd) {
        if (botbod_app_get_dnd()) lv_obj_add_state(s_sw_dnd, LV_STATE_CHECKED);
        else lv_obj_remove_state(s_sw_dnd, LV_STATE_CHECKED);
    }

    /* 5. 个性化子页 */
    if (s_lbl_theme_hdr) lv_label_set_text(s_lbl_theme_hdr, en ? "Theme" : "主题配色");
    if (s_lbl_theme_sub) {
        int ti = (s_theme_idx >= 0 && s_theme_idx < BOTBOD_THEME_COUNT) ? s_theme_idx : 0;
        snprintf(vbuf, sizeof(vbuf), en ? "Color: %s" : "当前配色：%s",
                 en ? k_themes[ti].name_en : k_themes[ti].name_zh);
        lv_label_set_text(s_lbl_theme_sub, vbuf);
    }
    update_theme_wheel_locked();

    if (s_lbl_avatar_title) lv_label_set_text(s_lbl_avatar_title, en ? "Avatar" : "外观形象");
    if (s_btn_avatar_lbl) {
        format_avatar_value(botbod_avatar_get_pack(), vbuf, sizeof(vbuf));
        lv_label_set_text(s_btn_avatar_lbl, vbuf);
    }
    if (s_lbl_demo) lv_label_set_text(s_lbl_demo, en ? "Motion Demo" : "表情互动演示");
    if (s_lbl_demo_sub) lv_label_set_text(s_lbl_demo_sub, en ? "Auto-cycle live avatar moods" : "自动轮播活体精灵动作");
    if (s_sw_demo) {
        if (botbod_avatar_is_demo_mode()) lv_obj_add_state(s_sw_demo, LV_STATE_CHECKED);
        else lv_obj_remove_state(s_sw_demo, LV_STATE_CHECKED);
    }
    if (s_lbl_lang_title) lv_label_set_text(s_lbl_lang_title, en ? "Language" : "界面语言");
    if (s_btn_lang_lbl) {
        format_lang_value(vbuf, sizeof(vbuf));
        lv_label_set_text(s_btn_lang_lbl, vbuf);
    }

    /* 6. 设备子页 */
    if (s_lbl_dev_fw_k) lv_label_set_text(s_lbl_dev_fw_k, en ? "About Device" : "关于本机");
    if (s_btn_reboot_lbl) lv_label_set_text(s_btn_reboot_lbl, en ? "Power" : "电源重启");
    if (s_btn_reboot_sub) lv_label_set_text(s_btn_reboot_sub, en ? "Restart this device" : "重新启动本机设备");
    if (s_btn_reset_lbl) lv_label_set_text(s_btn_reset_lbl, en ? "Reset Device" : "重置设备");
    if (s_btn_reset_sub) lv_label_set_text(s_btn_reset_sub, en ? "Unpair & clear tokens" : "解除配对与令牌");

    /* 7. 智能体与设备状态页（Page 2） */
    if (s_lbl_bots_hdr) lv_label_set_text(s_lbl_bots_hdr, en ? "AGENTS" : "智能体");
    if (s_lbl_info_hdr) lv_label_set_text(s_lbl_info_hdr, en ? "DEVICE STATUS" : "设备状态");
    if (s_info_k_wifi) lv_label_set_text(s_info_k_wifi, "Wi-Fi");
    if (s_info_k_hub) lv_label_set_text(s_info_k_hub, en ? "Hub" : "中枢");
    if (s_info_k_node) lv_label_set_text(s_info_k_node, en ? "Node" : "节点");
    if (s_info_k_url) lv_label_set_text(s_info_k_url, en ? "URL" : "地址");
    if (s_info_k_fw) lv_label_set_text(s_info_k_fw, en ? "FW" : "固件");
    if (s_btn_bots_home_lbl) lv_label_set_text(s_btn_bots_home_lbl, en ? "Back to Home" : "返回主页");

    /* 8. P2 视图与 80 MHz 弹窗双语文案 */
    if (s_chats_hdr) lv_label_set_text(s_chats_hdr, en ? "PAST CHATS" : "历史对话");
    if (s_notes_hint_lbl) {
        lv_label_set_text(s_notes_hint_lbl,
                          en ? "Flip to record · PWR back" : "翻转控录 · 短按上键返回");
    }
    if (s_trial_desc_lbl) {
        lv_label_set_text(s_trial_desc_lbl,
                          en ? "If the screen looks clean with no artifacts, keep 80 MHz. Reverts to 40 MHz on timeout."
                             : "如果屏幕画面清晰正常、无花屏异常，请点下方保留高频显示；超时将自动安全回退 40 MHz。");
    }
    if (s_trial_keep_lbl) lv_label_set_text(s_trial_keep_lbl, en ? "Keep 80 MHz" : "保留 80 MHz");
    if (s_trial_rev_lbl) lv_label_set_text(s_trial_rev_lbl, en ? "Revert 40 MHz" : "回退 40 MHz");

    s_last_info_sig[0] = '\0';
    s_comp_snap_settings_dirty = true;
    s_comp_snap_bots_dirty = true;
    s_syncing_widgets = false;
}

/* ---------------- 60 FPS 活体精灵与声波帧驱动定时器 ---------------- */

static void ui_menu_frame_timer_cb(lv_timer_t *timer) {
    (void)timer;
    uint64_t now_ms = (uint64_t)(esp_timer_get_time() / 1000LL);
    bool asleep = botbod_board_is_display_asleep();
    botbod_ui_menu_tick(now_ms, asleep);

    if (asleep) {
        s_prev_asleep = true;
        return;
    }
    if (s_prev_asleep) {
        s_prev_asleep = false;
        s_comp_home_force_full = true;
        if (lv_screen_active()) {
            lv_obj_invalidate(lv_screen_active());
        }
    }

    if (s_active_overlay_view != UI_VIEW_NONE) {
        return;
    }

    if (!s_canvas || !s_canvas_buf || s_canvas_w == 0 || s_canvas_h == 0) {
        return;
    }
    if (!atomic_load(&s_on_home_page) || s_tile_scrolling) {
        return;
    }

    bool overlay_open = (s_overlay && !lv_obj_has_flag(s_overlay, LV_OBJ_FLAG_HIDDEN)) ||
                        (s_trial_overlay && !lv_obj_has_flag(s_trial_overlay, LV_OBJ_FLAG_HIDDEN));
    /* 浅冰白回复卡激活态由顶部主题微光条承载 60 FPS 实时声波电平律动，右上角声波自动避让零压盖 */
    bool arc_changed = voice_arc_step_locked(now_ms, !overlay_open && !s_reply_card_mode);
    if (!overlay_open && s_reply_card_mode) {
        float rl = botbod_board_get_audio_level();
        if (s_bench_mode == BENCH_VOICE) {
            float bt = (float)(now_ms % 10000ULL) * 0.001f;
            rl = 0.25f + 0.65f * (0.5f + 0.5f * sinf(bt * 6.8f));
        }
        if (rl < 0.0f) rl = 0.0f;
        if (rl > 1.0f) rl = 1.0f;
        float lifted = (rl < 0.03f) ? 0.0f : sqrtf(rl);
        s_reply_audio_env += (lifted - s_reply_audio_env) * 0.35f;
        uint8_t lvl_q8 = (uint8_t)(s_reply_audio_env * 255.0f + 0.5f);
        if (lvl_q8 != s_reply_audio_last_q8) {
            s_reply_audio_last_q8 = lvl_q8;
            botbod_disp_set_home_reply_chrome(true, lvl_q8);
#ifndef ESP_PLATFORM
            if (s_reply_glow_bar) {
                lv_obj_set_width(s_reply_glow_bar, 96 + ((56 * (int32_t)lvl_q8) >> 8));
            }
#endif
            s_reply_chrome_dirty = true;
            arc_changed = true;
        }
    }

    uint16_t *new_front = NULL;
    int new_off_q8 = s_last_canvas_offset_y_q8;
    uint16_t *new_blend = NULL;
    int new_blend_off_q8 = 0;
    uint8_t new_blend_w32 = 32u;
    botbod_avatar_rect_t dirty_rects[8];
    size_t rect_cnt = 0;
    bool full_redraw = false;

    bool got_worker = botbod_avatar_acquire_latest_frame_blend_q8(
        &new_front, &new_off_q8,
        &new_blend, &new_blend_off_q8, &new_blend_w32,
        dirty_rects, 8, &rect_cnt, &full_redraw);

    bool need_present = false;
    int32_t y0 = (int32_t)s_canvas_h;
    int32_t y1 = -1;

    if (got_worker && new_front) {
        s_last_worker_frame_ms = now_ms;
        if (new_front != s_canvas_buf) {
            s_canvas_buf = new_front;
            lv_canvas_set_buffer(s_canvas, s_canvas_buf, s_canvas_w, s_canvas_h, LV_COLOR_FORMAT_RGB565);
            if (s_sc_avatar_canvas) {
                lv_canvas_set_buffer(s_sc_avatar_canvas, s_canvas_buf, s_canvas_w, s_canvas_h, LV_COLOR_FORMAT_RGB565);
            }
        }
        s_canvas_blend_buf = new_blend;
        s_canvas_blend_off_y_q8 = new_blend_off_q8;
        s_canvas_blend_w32 = new_blend_w32;
        if (new_off_q8 != s_last_canvas_offset_y_q8) {
            s_last_canvas_offset_y_q8 = new_off_q8;
            if (!s_reply_card_mode && !s_thinking_auto_shown) {
                lv_obj_align(s_canvas, LV_ALIGN_CENTER, 0, ui_round_q8_to_px(new_off_q8));
            }
            full_redraw = true;
        }
        need_present = true;
        if (full_redraw || rect_cnt == 0) {
            int32_t by0 = 0, by1 = (int32_t)s_canvas_h - 1;
            if (botbod_avatar_get_active_y_bounds(&by0, &by1)) {
                y0 = by0;
                y1 = by1;
            } else {
                y0 = 0;
                y1 = (int32_t)s_canvas_h - 1;
            }
        } else {
            for (size_t i = 0; i < rect_cnt; ++i) {
                if ((int32_t)dirty_rects[i].y0 < y0) y0 = (int32_t)dirty_rects[i].y0;
                if ((int32_t)dirty_rects[i].y1 > y1) y1 = (int32_t)dirty_rects[i].y1;
            }
        }
    } else if (!botbod_avatar_is_worker_running()) {
        int off_q8 = s_last_canvas_offset_y_q8;
        size_t n = botbod_avatar_render_frame_dirty_rects_q8(
            s_canvas_buf, s_canvas_w, s_canvas_h,
            (uint32_t)now_ms, botbod_app_get_mood(),
            botbod_board_get_audio_level(), botbod_app_is_talking(),
            &off_q8, dirty_rects, 8, &full_redraw);
        if (off_q8 != s_last_canvas_offset_y_q8) {
            s_last_canvas_offset_y_q8 = off_q8;
            if (!s_reply_card_mode && !s_thinking_auto_shown) {
                lv_obj_align(s_canvas, LV_ALIGN_CENTER, 0, ui_round_q8_to_px(off_q8));
            }
            full_redraw = true;
        }
        if (n > 0 || full_redraw) {
            need_present = true;
            if (full_redraw || n == 0) {
                y0 = 0;
                y1 = (int32_t)s_canvas_h - 1;
            } else {
                for (size_t i = 0; i < n; ++i) {
                    if ((int32_t)dirty_rects[i].y0 < y0) y0 = (int32_t)dirty_rects[i].y0;
                    if ((int32_t)dirty_rects[i].y1 > y1) y1 = (int32_t)dirty_rects[i].y1;
                }
            }
        }
    }

    if (need_present && y0 <= y1 && s_home_shift_y != 0) {
        y0 += s_home_shift_y;
        y1 += s_home_shift_y;
        if (y0 < 0) y0 = 0;
        if (y1 >= (int32_t)s_canvas_h) y1 = (int32_t)s_canvas_h - 1;
    }

    /* 后台 60 FPS 精灵工作线程运转期间，声波与顶栏微光律动严格搭乘精灵主帧一起发射，杜绝空档发小条抢占 TE 致帧率腰斩 */
    bool allow_arc_solo = true;
    if (!need_present && !s_comp_home_force_full && botbod_avatar_is_worker_running() &&
        s_last_worker_frame_ms > 0 && now_ms >= s_last_worker_frame_ms &&
        (now_ms - s_last_worker_frame_ms) < 28ULL) {
        allow_arc_solo = false;
    }

    if (need_present || (arc_changed && allow_arc_solo) || s_comp_home_force_full) {
        if (need_present && y0 <= y1) {
            if (!s_comp_home_avatar_dirty || y0 < s_comp_home_y0) s_comp_home_y0 = y0;
            if (!s_comp_home_avatar_dirty || y1 > s_comp_home_y1) s_comp_home_y1 = y1;
            s_comp_home_avatar_dirty = true;
        }
        lv_obj_invalidate(s_canvas);
        kick_refresh_now();
    }
}

/* ---------------- 初始化入口 ---------------- */

void botbod_ui_menu_init(uint16_t *front_canvas_buf, uint16_t w, uint16_t h) {
    if (!botbod_board_display_lock(portMAX_DELAY)) {
        ESP_LOGE(TAG, "初始化界面获取显示互斥锁失败，中止构建以避免双核竞态");
        return;
    }

    init_shared_styles_once();

    /* 1. 恢复持久化主题色（0~5，默认 0=琥珀金） */
    int saved_theme = 0;
    if (botbod_net_nvs_get_int("bb_theme", 0, &saved_theme) &&
        saved_theme >= 0 && saved_theme < BOTBOD_THEME_COUNT) {
        s_theme_idx = saved_theme;
    } else {
        s_theme_idx = 0;
    }

    /* 2. 分配历史对话循环缓冲（优先放 PSRAM，避免占用片内 SRAM） */
    if (!s_chat_hist) {
        size_t bytes = (size_t)BOTBOD_CHAT_HIST_CAP * sizeof(botbod_chat_entry_t);
        s_chat_hist = heap_caps_calloc(1, bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!s_chat_hist) {
            s_chat_hist = calloc(1, bytes);
        }
    }
    if (!s_ui_tick_snap) {
        s_ui_tick_snap = heap_caps_calloc(1, sizeof(botbod_ui_snapshot_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!s_ui_tick_snap) {
            s_ui_tick_snap = calloc(1, sizeof(botbod_ui_snapshot_t));
        }
    }
    if (!s_ui_touch_decided) {
        s_ui_touch_decided = heap_caps_calloc(1, sizeof(botbod_ui_approval_item_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!s_ui_touch_decided) {
            s_ui_touch_decided = calloc(1, sizeof(botbod_ui_approval_item_t));
        }
    }

    botbod_round_layout_t layout;
    botbod_ui_compute_round_layout(w, h, &layout);
    /* 304 px 圆屏弦宽零裁切安全宽（居中偏移 81 px），与 466 px 纯圆屏上下圆弧数学严丝合缝 */
    s_comp_list_w = 304;
    s_comp_list_x0 = ((int32_t)w - s_comp_list_w) / 2;

    lv_obj_t *scr = lv_screen_active();
    lv_obj_remove_style_all(scr);
    lv_obj_set_style_bg_color(scr, lv_color_hex(UI_COL_BG), 0);
    lv_obj_set_style_bg_opa(scr, LV_OPA_COVER, 0);
    lv_obj_remove_flag(scr, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_add_event_cb(scr, on_any_touch_activity_cb, LV_EVENT_PRESSED, NULL);

    /* 3. 三页横滑核心容器（Page 0 主页 / Page 1 分层设置 / Page 2 智能体与状态） */
    s_tileview = lv_tileview_create(scr);
    lv_obj_remove_style_all(s_tileview);
    lv_obj_set_size(s_tileview, w, h);
    lv_obj_set_style_bg_color(s_tileview, lv_color_hex(UI_COL_BG), 0);
    lv_obj_set_style_bg_opa(s_tileview, LV_OPA_COVER, 0);
    lv_obj_set_scrollbar_mode(s_tileview, LV_SCROLLBAR_MODE_OFF);
    lv_obj_add_event_cb(s_tileview, on_tile_scroll_begin_cb, LV_EVENT_SCROLL_BEGIN, NULL);
    lv_obj_add_event_cb(s_tileview, on_tile_scroll_end_cb, LV_EVENT_SCROLL_END, NULL);
    lv_obj_add_event_cb(s_tileview, on_tile_changed_cb, LV_EVENT_VALUE_CHANGED, NULL);

    s_tile_home = lv_tileview_add_tile(s_tileview, 0, 0, LV_DIR_RIGHT);
    s_tile_settings = lv_tileview_add_tile(s_tileview, 1, 0, LV_DIR_LEFT | LV_DIR_RIGHT);
    s_tile_bots = lv_tileview_add_tile(s_tileview, 2, 0, LV_DIR_LEFT);

    build_home_tile(s_tile_home, front_canvas_buf, w, h, &layout);
    build_settings_tile(s_tile_settings, &layout);
    build_bots_and_info_tile(s_tile_bots, &layout);
    build_top_overlays(&layout);

    /* 4. 分配 60 FPS 位图合成器 PSRAM 快照池并注册硬件双条带直出回调 */
    ui_comp_alloc_buffers(w, h, s_comp_list_w);
    botbod_disp_set_compositor(ui_compositor_render_cb);

    /* 5. 若冷启处于 80 MHz 试运行状态，自动唤起确认弹窗（15 秒超时安全回退） */
    if (botbod_disp_is_trial_80mhz() && s_trial_overlay && s_trial_card) {
        uint64_t now_ms = (uint64_t)(esp_timer_get_time() / 1000LL);
        s_trial_deadline_ms = now_ms + 15000ULL;
        s_trial_last_sec = -1;
        s_trial_reverted = false;
        lv_obj_remove_flag(s_trial_overlay, LV_OBJ_FLAG_HIDDEN);
        animate_modal_pop_in(s_trial_overlay, s_trial_card, s_trial_arc);
    }

    s_active_page_idx = 0;
    s_active_overlay_view = UI_VIEW_NONE;
    s_settings_subpage = SETTINGS_SUB_ROOT;
    apply_theme_locked();
    sync_settings_widgets_locked();
    update_page_indicators_locked(0);
    sync_island_visibility_locked();

    /* 6. 启动 16 ms（62.5 Hz）主界面与精灵帧刷新定时器 */
    if (!s_frame_timer) {
        s_frame_timer = lv_timer_create(ui_menu_frame_timer_cb, 16, NULL);
        botbod_disp_register_frame_timer(s_frame_timer);
    }

    botbod_board_display_unlock();
}

/* ---------------- 跨模块公开接口实现 ---------------- */

void botbod_ui_menu_set_subtitle(const char *text) {
    sub_lock();
    if (text && text[0] != '\0') {
        snprintf(s_pending_subtitle, sizeof(s_pending_subtitle), "%s", text);
    } else {
        s_pending_subtitle[0] = '\0';
    }
    s_subtitle_dirty = true;
    sub_unlock();
}

void botbod_ui_menu_record_chat(bool is_user, const char *text) {
    if (!text || !text[0]) {
        return;
    }
    sub_lock();
    if (s_chat_hist) {
        /* 避免连续完全重复刷入历史记录 */
        if (s_chat_hist_count > 0 &&
            s_chat_hist[s_chat_hist_count - 1].is_user == is_user &&
            strcmp(s_chat_hist[s_chat_hist_count - 1].text, text) == 0) {
            sub_unlock();
            return;
        }
        if (s_chat_hist_count >= BOTBOD_CHAT_HIST_CAP) {
            memmove(&s_chat_hist[0], &s_chat_hist[1],
                    (BOTBOD_CHAT_HIST_CAP - 1) * sizeof(botbod_chat_entry_t));
            s_chat_hist_count = BOTBOD_CHAT_HIST_CAP - 1;
        }
        s_chat_hist[s_chat_hist_count].is_user = is_user;
        snprintf(s_chat_hist[s_chat_hist_count].text,
                 sizeof(s_chat_hist[s_chat_hist_count].text), "%s", text);
        s_chat_hist_count++;
        s_chat_hist_rev++;
    }
    sub_unlock();
}

void botbod_ui_menu_sync_settings(void) {
    atomic_store(&s_settings_dirty, true);
}

bool botbod_ui_menu_is_main_page(void) {
    return atomic_load(&s_on_home_page);
}

/* P0-8：非主页短按上方 PWR 键改为逐层返回（不偷开后台录音） */
bool botbod_ui_menu_handle_back_button(void) {
    if (atomic_load(&s_on_home_page)) {
        return false;
    }
    atomic_store(&s_back_btn_pending, true);
    botbod_disp_wake_lvgl();
    return true;
}

/* P2-5A：QMI8658 翻转手势通知（仅在全主题色录音笔记卡激活时启停录音） */
void botbod_ui_menu_on_imu_flip(void) {
    atomic_store(&s_notes_flip_pending, true);
    botbod_disp_wake_lvgl();
}

/* ---------------- 周期主同步循环（LVGL 显示线程安全） ---------------- */

static void refresh_device_info_locked(uint64_t now_ms) {
    if (now_ms - s_last_info_refresh_ms < 500ULL && s_last_info_sig[0] != '\0') {
        return;
    }
    s_last_info_refresh_ms = now_ms;

    bool en = ui_is_en();
    bool wifi_ok = botbod_net_is_wifi_connected();
    bool ws_ok = botbod_net_is_ws_connected();
    bool softap_on = botbod_softap_portal_is_active();
    const char *node_id = botbod_net_get_node_id();
    const char *fw_ver = botbod_net_get_fw_version();
    char hub_url[BOTBOD_HUB_URL_MAX] = "";
    botbod_net_get_hub_url(hub_url, sizeof(hub_url));
    uint32_t qspi_mhz = botbod_disp_get_qspi_mhz();

    char wifi_str[64];
    if (wifi_ok) {
        snprintf(wifi_str, sizeof(wifi_str), "%s", en ? "Connected" : "已连接");
    } else if (softap_on) {
        snprintf(wifi_str, sizeof(wifi_str), "%s · 192.168.4.1", botbod_softap_get_ssid());
    } else {
        snprintf(wifi_str, sizeof(wifi_str), "%s", en ? "Offline" : "未连接");
    }

    const char *hub_str = ws_ok ? (en ? "Online" : "在线")
                                : (softap_on ? (en ? "Portal Ready" : "等待配网")
                                             : (en ? "Disconnected" : "未连接"));
    uint32_t hub_dot_col = ws_ok ? UI_COL_SUCCESS : (softap_on ? ui_accent() : UI_COL_DIM);

    char fw_str[64];
    snprintf(fw_str, sizeof(fw_str), "v%s · %uMHz", fw_ver ? fw_ver : "0.2.0", (unsigned)qspi_mhz);

    char sig[384];
    snprintf(sig, sizeof(sig), "%d|%d|%d|%s|%s|%s|%s",
             en ? 1 : 0, wifi_ok ? 1 : 0, ws_ok ? 1 : 0,
             wifi_str, hub_str, hub_url, fw_str);
    if (strcmp(sig, s_last_info_sig) == 0) {
        return;
    }
    snprintf(s_last_info_sig, sizeof(s_last_info_sig), "%s", sig);

    /* 同步 Page 2 状态卡 */
    if (s_info_v_wifi) lv_label_set_text(s_info_v_wifi, wifi_str);
    if (s_info_v_hub) lv_label_set_text(s_info_v_hub, hub_str);
    if (s_info_dot_hub) lv_obj_set_style_bg_color(s_info_dot_hub, lv_color_hex(hub_dot_col), 0);
    if (s_info_v_node) lv_label_set_text(s_info_v_node, (node_id && node_id[0]) ? node_id : "-");
    if (s_info_v_url) lv_label_set_text(s_info_v_url, hub_url[0] ? hub_url : (softap_on ? "http://192.168.4.1" : "-"));
    if (s_info_v_fw) lv_label_set_text(s_info_v_fw, fw_str);

    /* 同步二级连接子页与设备子页 */
    if (s_lbl_conn_wifi_v) lv_label_set_text(s_lbl_conn_wifi_v, wifi_str);
    if (s_lbl_conn_hub_v) lv_label_set_text(s_lbl_conn_hub_v, hub_str);
    if (s_lbl_conn_url_v) lv_label_set_text(s_lbl_conn_url_v, hub_url[0] ? hub_url : (softap_on ? "192.168.4.1" : "-"));
    if (s_lbl_conn_node_v) lv_label_set_text(s_lbl_conn_node_v, (node_id && node_id[0]) ? node_id : "-");
    if (s_lbl_dev_fw_v) lv_label_set_text(s_lbl_dev_fw_v, fw_str);

    /* 同步快捷面板 Wi-Fi 图标 */
    if (s_sc_ico_wifi) {
        recolor_icon(s_sc_ico_wifi, wifi_ok ? UI_COL_TEXT : UI_COL_DIM);
    }
    s_comp_snap_settings_dirty = true;
    s_comp_snap_bots_dirty = true;
}

void botbod_ui_menu_tick(uint64_t now_ms, bool asleep) {
    (void)asleep;

    /* 1. 消费非主页短按 PWR 分层返回事件（80 MHz 弹窗优先安全回退 40 MHz） */
    if (atomic_exchange(&s_back_btn_pending, false)) {
        botbod_app_poke_activity();
        if (s_trial_overlay && !lv_obj_has_flag(s_trial_overlay, LV_OBJ_FLAG_HIDDEN)) {
            on_trial_revert_cb(NULL);
        } else if (s_active_overlay_view != UI_VIEW_NONE) {
            close_overlay_view_locked();
        } else if (s_active_page_idx == 1 && s_settings_subpage != SETTINGS_SUB_ROOT) {
            set_settings_subpage_locked(SETTINGS_SUB_ROOT);
        } else if (s_active_page_idx != 0) {
            goto_page_index(0, LV_ANIM_ON);
        } else if (s_reply_card_mode) {
            hide_reply_card_locked();
        }
    }

    /* 2. 消费 QMI8658 翻转手势（录音笔记卡激活时翻转一键启停录音） */
    if (atomic_exchange(&s_notes_flip_pending, false)) {
        if (s_active_overlay_view == UI_VIEW_NOTES) {
            toggle_notes_recording_locked(now_ms);
        }
    }

    /* 3. 同步语言与设置脏标记 */
    const char *cur_lang = botbod_app_get_lang();
    if (strcmp(cur_lang, s_seen_lang) != 0) {
        snprintf(s_seen_lang, sizeof(s_seen_lang), "%s", cur_lang);
        s_approval_relocalize_pending = true;
        s_seen_bots_rev = 0;
        sync_settings_widgets_locked();
    } else if (atomic_exchange(&s_settings_dirty, false)) {
        sync_settings_widgets_locked();
    }

    /* 4. 实时刷新快捷面板大字时钟与全主题色录音笔记计时/声波 */
    if (s_active_overlay_view == UI_VIEW_SHORTCUTS && s_sc_clock_lbl) {
        char clk[16] = "08:53";
        (void)botbod_app_get_clock_str(clk, sizeof(clk));
        if (strcmp(clk, s_last_clock_str) != 0) {
            snprintf(s_last_clock_str, sizeof(s_last_clock_str), "%s", clk);
            lv_label_set_text(s_sc_clock_lbl, clk);
        }
    } else if (s_active_overlay_view == UI_VIEW_NOTES) {
        /* 若外部物理按键或异常已终止底层采音，超过 400 ms 同步宽限后自动同步停止计时防假录音 */
        if (s_notes_recording && now_ms > s_notes_start_ms + 400ULL && !botbod_app_is_talking()) {
            s_notes_recording = false;
        }
        update_notes_visuals_locked(now_ms);
    } else if (s_active_overlay_view == UI_VIEW_CHATS && s_chat_seen_rev != s_chat_hist_rev) {
        rebuild_chats_view_locked();
    }

    /* 5. 消费跨线程字幕 / 回复文本（自动按浅冰白回复卡展示，清空时恢复纯净精灵） */
    bool has_sub_update = false;
    char sub_copy[192] = "";
    sub_lock();
    if (s_subtitle_dirty) {
        snprintf(sub_copy, sizeof(sub_copy), "%s", s_pending_subtitle);
        s_subtitle_dirty = false;
        has_sub_update = true;
    }
    sub_unlock();

    if (has_sub_update) {
        if (sub_copy[0] != '\0') {
            s_thinking_auto_shown = false;
            apply_home_subtitle_presentation_locked(sub_copy, true);
            s_sub_auto_hide_ms = now_ms + 9000ULL;
        } else {
            hide_reply_card_locked();
        }
    } else if (s_sub_auto_hide_ms > 0 && now_ms >= s_sub_auto_hide_ms &&
               !botbod_app_is_talking() && botbod_app_get_mood() != 3u) {
        hide_reply_card_locked();
    }

    /* 6. P2-3 思考态自动底部无框纯白短词 & P1-2 右上角贴边主题色声波双胶囊状态驱动 */
    uint8_t cur_mood = botbod_app_get_mood();
    bool is_talking_now = botbod_app_is_talking();
    if (s_voice_arc_force_muted ||
        ((is_talking_now || cur_mood == 1u) && botbod_board_get_mic_gain() == 0) ||
        (cur_mood == 3u && !botbod_board_get_speaker_enabled())) {
        s_voice_arc_target_mode = BOTBOD_VOICE_ARC_MODE_MUTED;
    } else if (is_talking_now || cur_mood == 1u) {
        s_voice_arc_target_mode = BOTBOD_VOICE_ARC_MODE_LISTEN;
    } else if (cur_mood == 3u || s_bench_mode == BENCH_VOICE) {
        s_voice_arc_target_mode = BOTBOD_VOICE_ARC_MODE_SPEAK;
    } else {
        s_voice_arc_target_mode = BOTBOD_VOICE_ARC_MODE_NONE;
    }

    if (cur_mood == 2u && !is_talking_now && !s_reply_card_mode &&
        atomic_load(&s_on_home_page) && s_active_overlay_view == UI_VIEW_NONE) {
        if (!s_thinking_auto_shown) {
            s_thinking_auto_shown = true;
            apply_home_subtitle_presentation_locked(ui_is_en() ? "Thinking..." : "思考中...", false);
            s_sub_auto_hide_ms = 0;
        }
    } else if (s_thinking_auto_shown && (cur_mood != 2u || is_talking_now)) {
        hide_reply_card_locked();
    }

    /* 7. P0-6 修复 4 秒二次轻点确认超时复原（严禁跳回旧版 Reboot Device / Unpair 文案） */
    if (s_reboot_confirm_until_ms > 0 && now_ms >= s_reboot_confirm_until_ms) {
        s_reboot_confirm_until_ms = 0;
        if (s_active_overlay_view == UI_VIEW_SLIDE_CONFIRM && !s_slide_is_reset && s_slide_hint) {
            lv_label_set_text(s_slide_hint, ui_is_en() ? "Slide to Reboot" : "向右滑动重启");
        }
    }
    if (s_reset_confirm_until_ms > 0 && now_ms >= s_reset_confirm_until_ms) {
        s_reset_confirm_until_ms = 0;
        if (s_active_overlay_view == UI_VIEW_SLIDE_CONFIRM && s_slide_is_reset && s_slide_hint) {
            lv_label_set_text(s_slide_hint, ui_is_en() ? "Slide to Reset" : "向右滑动重置");
        }
    }

    /* 8. 刷新设备连接状态并拉取核心状态机快照（智能体列表 / Toast / 高危审批队列） */
    refresh_device_info_locked(now_ms);

    if (!s_ui_tick_snap) {
        return;
    }
    botbod_ui_get_snapshot(s_ui_tick_snap);

    uint32_t bots_rev = s_ui_tick_snap->bots_rev;
    if (bots_rev != s_seen_bots_rev) {
        s_seen_bots_rev = bots_rev;
        rebuild_bot_buttons_locked();
        s_seen_active_bot[0] = '\0';
        s_comp_snap_bots_dirty = true;
    }

    char active_bid[BOTBOD_BOT_ID_MAX + 1] = "";
    char active_bname[BOTBOD_DISPLAY_NAME_MAX + 1] = "";
    botbod_ui_get_active_bot(active_bid, sizeof(active_bid), active_bname, sizeof(active_bname));
    if (strcmp(active_bid, s_seen_active_bot) != 0) {
        snprintf(s_seen_active_bot, sizeof(s_seen_active_bot), "%s", active_bid);
        snprintf(s_island_normal_text, sizeof(s_island_normal_text), "%s",
                 active_bname[0] ? active_bname : "BotBod");
        uint32_t acc = ui_accent();
        for (size_t i = 0; i < s_bot_btn_count; ++i) {
            char bid[BOTBOD_BOT_ID_MAX + 1] = "";
            botbod_ui_get_bot_at(i, bid, sizeof(bid), NULL, 0);
            bool is_act = (strcmp(bid, active_bid) == 0);
            if (s_bot_btns[i]) {
                lv_obj_set_style_bg_color(s_bot_btns[i],
                                          lv_color_hex(is_act ? UI_COL_CARD_ACTIVE : UI_COL_CARD), 0);
            }
            if (s_bot_icons[i]) recolor_icon(s_bot_icons[i], is_act ? acc : UI_COL_DIM);
            if (s_bot_checks[i]) {
                recolor_icon(s_bot_checks[i], acc);
                if (is_act) lv_obj_remove_flag(s_bot_checks[i], LV_OBJ_FLAG_HIDDEN);
                else lv_obj_add_flag(s_bot_checks[i], LV_OBJ_FLAG_HIDDEN);
            }
        }
        s_comp_snap_bots_dirty = true;
    }

    /* 9. 消费 Toast 弹窗队列 */
    if (s_ui_tick_snap->toast_seq != s_seen_toast_seq) {
        s_seen_toast_seq = s_ui_tick_snap->toast_seq;
        if (s_ui_tick_snap->toast_text[0] != '\0') {
            show_toast_animated(s_ui_tick_snap->toast_text, ui_accent(), now_ms);
        }
    }
    if (s_toast_visible && s_toast_hide_ms > 0 && now_ms >= s_toast_hide_ms && !s_pill_anim_hiding) {
        hide_toast_animated();
    }

    /* 10. 高危审批浮层同步 */
    if (s_ui_tick_snap->has_approval) {
        const botbod_ui_approval_item_t *ap = &s_ui_tick_snap->current;
        int64_t remain_ms = (ap->deadline_ms > now_ms) ? (int64_t)(ap->deadline_ms - now_ms) : 0LL;
        int64_t remain_s = (remain_ms + 999LL) / 1000LL;
        bool is_new = (strcmp(ap->approval_id, s_seen_approval_id) != 0);
        if (is_new || s_approval_relocalize_pending ||
            strcmp(ap->risk_level, s_seen_risk) != 0 ||
            strcmp(ap->bot_id, s_seen_bot) != 0) {
            snprintf(s_seen_approval_id, sizeof(s_seen_approval_id), "%s", ap->approval_id);
            snprintf(s_seen_risk, sizeof(s_seen_risk), "%s", ap->risk_level);
            snprintf(s_seen_bot, sizeof(s_seen_bot), "%s", ap->bot_id);
            s_approval_total_ms = (ap->ttl_seconds > 0) ? ((int64_t)ap->ttl_seconds * 1000LL) : 30000LL;
            s_seen_remain_s = remain_s;
            s_approval_relocalize_pending = false;

            if (s_active_overlay_view != UI_VIEW_NONE) {
                close_overlay_view_locked();
            }
            if (s_reply_card_mode || s_thinking_auto_shown) {
                hide_reply_card_locked();
            }
            render_approval_card_locked(ap, remain_s);
            if (s_overlay) {
                lv_obj_remove_flag(s_overlay, LV_OBJ_FLAG_HIDDEN);
            }
            botbod_avatar_set_approval(true);
            update_on_home_atomic_locked();
            if (is_new) {
                animate_modal_pop_in(s_overlay, s_approval_card, s_approval_arc);
            }
        } else if (remain_s != s_seen_remain_s) {
            s_seen_remain_s = remain_s;
            if (s_approval_ttl_lbl) {
                char ttl_txt[24];
                snprintf(ttl_txt, sizeof(ttl_txt), "%lds", (long)remain_s);
                lv_label_set_text(s_approval_ttl_lbl, ttl_txt);
                if (s_modal_anim_active) {
                    s_modal_text_dirty = true;
                }
            }
        }
        if (s_approval_arc && s_approval_total_ms > 0) {
            int32_t v = (int32_t)((remain_ms * 1000LL) / s_approval_total_ms);
            if (v < 0) v = 0;
            if (v > 1000) v = 1000;
            lv_arc_set_value(s_approval_arc, v);
        }
    } else if (s_seen_approval_id[0] != '\0') {
        s_seen_approval_id[0] = '\0';
        s_seen_remain_s = -1;
        stop_modal_anim_locked(false);
        if (s_overlay) lv_obj_add_flag(s_overlay, LV_OBJ_FLAG_HIDDEN);
        botbod_avatar_set_approval(false);
        s_comp_home_force_full = true;
        update_on_home_atomic_locked();
        if (lv_screen_active()) lv_obj_invalidate(lv_screen_active());
    }

    /* 11. 80 MHz 试运行倒计时弹窗（15 秒未确认自动安全回退 40 MHz） */
    if (s_trial_overlay && !lv_obj_has_flag(s_trial_overlay, LV_OBJ_FLAG_HIDDEN) &&
        s_trial_deadline_ms > 0) {
        int64_t rem_ms = (s_trial_deadline_ms > now_ms) ? (int64_t)(s_trial_deadline_ms - now_ms) : 0LL;
        int rem_s = (int)((rem_ms + 999LL) / 1000LL);
        if (s_trial_arc) {
            int32_t v = (int32_t)((rem_ms * 1000LL) / 15000LL);
            if (v < 0) v = 0;
            if (v > 1000) v = 1000;
            lv_arc_set_value(s_trial_arc, v);
        }
        if (rem_s != s_trial_last_sec) {
            s_trial_last_sec = rem_s;
            if (s_trial_ttl_lbl) {
                char tb[48];
                snprintf(tb, sizeof(tb),
                         ui_is_en() ? "80 MHz Trial · %ds" : "80 MHz 试运行 · %ds", rem_s);
                lv_label_set_text(s_trial_ttl_lbl, tb);
                if (s_modal_anim_active) {
                    s_modal_text_dirty = true;
                }
            }
        }
        if (rem_ms <= 0 && !s_trial_reverted) {
            s_trial_reverted = true;
            stop_modal_anim_locked(false);
            lv_obj_add_flag(s_trial_overlay, LV_OBJ_FLAG_HIDDEN);
            update_on_home_atomic_locked();
            /* botbod_disp_revert_40mhz 内部已触发异步安全重启，避免重复调用 */
            botbod_disp_revert_40mhz();
        }
    }
}

/* ---------------- 仿真器与自动化测试专用受控调试接口 ---------------- */

void botbod_ui_menu_debug_goto_page(int page_index, bool animated) {
    if (s_active_overlay_view != UI_VIEW_NONE) {
        close_overlay_view_locked();
    }
    if (page_index == 1) {
        set_settings_subpage_locked(SETTINGS_SUB_ROOT);
    }
    goto_page_index(page_index, animated ? LV_ANIM_ON : LV_ANIM_OFF);
}

void botbod_ui_menu_debug_scroll_to(int page_index, int scroll_y, bool animated) {
    lv_obj_t *list = NULL;
    if (page_index == 1) {
        list = s_settings_list;
    } else if (page_index == 2) {
        list = s_bots_list;
    } else if (s_active_overlay_view == UI_VIEW_CHATS) {
        list = s_chats_list;
    }
    if (!list) return;
    lv_obj_scroll_to_y(list, (int32_t)scroll_y, animated ? LV_ANIM_ON : LV_ANIM_OFF);
    lv_obj_update_layout(list);
}

void botbod_ui_menu_debug_set_theme(int theme_idx) {
    if (theme_idx < 0 || theme_idx >= BOTBOD_THEME_COUNT) {
        return;
    }
    s_theme_idx = theme_idx;
    apply_theme_locked();
    sync_settings_widgets_locked();
    if (lv_screen_active()) {
        lv_obj_invalidate(lv_screen_active());
    }
}

void botbod_ui_menu_debug_open_view(const char *view_name) {
    if (!view_name || !view_name[0]) {
        return;
    }
    s_voice_arc_force_muted = false;
    if (strcmp(view_name, "home") == 0) {
        close_overlay_view_locked();
        hide_reply_card_locked();
        goto_page_index(0, LV_ANIM_OFF);
    } else if (strcmp(view_name, "shortcuts") == 0) {
        goto_page_index(0, LV_ANIM_OFF);
        open_overlay_view_locked(UI_VIEW_SHORTCUTS);
    } else if (strcmp(view_name, "chats") == 0) {
        goto_page_index(0, LV_ANIM_OFF);
        open_overlay_view_locked(UI_VIEW_CHATS);
    } else if (strcmp(view_name, "notes") == 0) {
        s_notes_recording = false;
        s_notes_elapsed_sec = 0;
        open_overlay_view_locked(UI_VIEW_NOTES);
    } else if (strcmp(view_name, "notes_rec") == 0) {
        s_notes_recording = true;
        s_notes_start_ms = (uint64_t)(esp_timer_get_time() / 1000LL) - 74000ULL;
        s_notes_elapsed_sec = 74;
        open_overlay_view_locked(UI_VIEW_NOTES);
    } else if (strcmp(view_name, "slide_reboot") == 0) {
        open_slide_confirm_locked(false);
    } else if (strcmp(view_name, "slide_reset") == 0) {
        open_slide_confirm_locked(true);
    } else if (strcmp(view_name, "settings_root") == 0) {
        close_overlay_view_locked();
        goto_page_index(1, LV_ANIM_OFF);
        set_settings_subpage_locked(SETTINGS_SUB_ROOT);
    } else if (strcmp(view_name, "settings_conn") == 0) {
        close_overlay_view_locked();
        goto_page_index(1, LV_ANIM_OFF);
        set_settings_subpage_locked(SETTINGS_SUB_CONN);
    } else if (strcmp(view_name, "settings_display") == 0) {
        close_overlay_view_locked();
        goto_page_index(1, LV_ANIM_OFF);
        set_settings_subpage_locked(SETTINGS_SUB_DISPLAY);
    } else if (strcmp(view_name, "settings_personal") == 0) {
        close_overlay_view_locked();
        goto_page_index(1, LV_ANIM_OFF);
        set_settings_subpage_locked(SETTINGS_SUB_PERSONAL);
    } else if (strcmp(view_name, "settings_device") == 0) {
        close_overlay_view_locked();
        goto_page_index(1, LV_ANIM_OFF);
        set_settings_subpage_locked(SETTINGS_SUB_DEVICE);
    } else if (strcmp(view_name, "voice_muted") == 0) {
        close_overlay_view_locked();
        hide_reply_card_locked();
        goto_page_index(0, LV_ANIM_OFF);
        s_voice_arc_force_muted = true;
    } else if (strcmp(view_name, "thinking") == 0) {
        close_overlay_view_locked();
        hide_reply_card_locked();
        goto_page_index(0, LV_ANIM_OFF);
        s_thinking_auto_shown = true;
        apply_home_subtitle_presentation_locked(ui_is_en() ? "Thinking..." : "思考中...", false);
    }
}

/* ---------------- 串口自动化 80 MHz 性能压测驱动 ---------------- */

static lv_timer_t *s_bench_timer = NULL;
static uint32_t s_bench_tick = 0;

static void stop_bench_locked(void) {
    botbod_bench_mode_t done_mode = s_bench_mode;
    s_bench_mode = BENCH_NONE;
    if (s_bench_timer) {
        lv_timer_delete(s_bench_timer);
        s_bench_timer = NULL;
    }
    s_comp_mode = COMP_NONE;
    s_tile_scrolling = false;
    botbod_disp_set_comp_pill_overlay(NULL, 0, 0, 0, 0);
    botbod_avatar_set_bench_active(false);
    hide_reply_card_locked();
    if (done_mode == BENCH_MODAL) {
        botbod_ui_core_reset();
        stop_modal_anim_locked(false);
        if (s_overlay) lv_obj_add_flag(s_overlay, LV_OBJ_FLAG_HIDDEN);
    } else if (done_mode == BENCH_VOICE) {
        botbod_app_set_mood(0u);
        voice_arc_release_locked();
    }
    if (s_bench_saved_pack) {
        s_bench_saved_pack = false;
        botbod_avatar_set_demo_mode(s_bench_prev_demo);
        if (s_bench_prev_pack[0]) {
            botbod_avatar_set_pack(s_bench_prev_pack);
        }
    }
    set_settings_subpage_locked(SETTINGS_SUB_ROOT);
    goto_page_index(0, LV_ANIM_OFF);
    s_comp_home_force_full = true;
    if (lv_screen_active()) lv_obj_invalidate(lv_screen_active());
}

static void bench_timer_cb(lv_timer_t *t) {
    (void)t;
    s_bench_tick++;

    switch (s_bench_mode) {
        case BENCH_IDLE:
        case BENCH_EXPR:
        case BENCH_BOD3D:
        case BENCH_PIXEL:
            break;
        case BENCH_SWIPE: {
            if (s_tileview && s_canvas_w > 0) {
                float phase = (float)s_bench_tick * 0.09f;
                int32_t max_x = (int32_t)s_canvas_w * 2;
                int32_t sx = (int32_t)((0.5f - 0.5f * cosf(phase)) * (float)max_x);
                s_tile_scrolling = true;
                s_comp_mode = COMP_SWIPE;
                lv_obj_scroll_to_x(s_tileview, sx, LV_ANIM_OFF);
                lv_obj_invalidate(s_tileview);
                kick_refresh_now();
            }
            break;
        }
        case BENCH_LIST: {
            if (s_settings_list) {
                float phase = (float)s_bench_tick * 0.11f;
                int32_t max_y = s_comp_list_h > 466 ? (s_comp_list_h - 466) : 260;
                int32_t sy = (int32_t)((0.5f - 0.5f * cosf(phase)) * (float)max_y);
                s_comp_mode = COMP_LIST_SETTINGS;
                lv_obj_scroll_to_y(s_settings_list, sy, LV_ANIM_OFF);
                lv_obj_invalidate(s_tile_settings);
                kick_refresh_now();
            }
            break;
        }
        case BENCH_SLIDER: {
            if (s_slider_brightness) {
                int v = 10 + (int)((0.5f - 0.5f * cosf((float)s_bench_tick * 0.15f)) * 90.0f);
                lv_slider_set_value(s_slider_brightness, v, LV_ANIM_OFF);
                if (s_lbl_brightness_val) {
                    char vb[16];
                    snprintf(vb, sizeof(vb), "%d%%", v);
                    lv_label_set_text(s_lbl_brightness_val, vb);
                }
                lv_obj_invalidate(s_slider_brightness);
                kick_refresh_now();
            }
            break;
        }
        case BENCH_TOAST: {
            if ((s_bench_tick % 45u) == 1u) {
                botbod_ui_show_toast((s_bench_tick % 90u < 45u) ? "80 MHz 丝滑压测" : "已连接中枢服务");
            }
            break;
        }
        case BENCH_MODAL: {
            if ((s_bench_tick % 55u) == 1u) {
                botbod_ui_approval_item_t ap;
                memset(&ap, 0, sizeof(ap));
                snprintf(ap.approval_id, sizeof(ap.approval_id), "bench-%u", (unsigned)s_bench_tick);
                snprintf(ap.bot_id, sizeof(ap.bot_id), "小椋");
                snprintf(ap.risk_level, sizeof(ap.risk_level), "high");
                snprintf(ap.title, sizeof(ap.title), "80 MHz 弹窗压测");
                snprintf(ap.summary, sizeof(ap.summary), "验证 r=34 精准圆角与 60 FPS 弹簧弹入零撕裂。");
                ap.ttl_seconds = 30;
                ap.deadline_ms = (uint64_t)(esp_timer_get_time() / 1000LL) + 30000ULL;
                ap.option_count = 2;
                snprintf(ap.options[0], sizeof(ap.options[0]), "允许执行");
                snprintf(ap.options[1], sizeof(ap.options[1]), "拒绝执行");
                botbod_ui_core_reset();
                botbod_ui_enqueue_approval(&ap);
            }
            break;
        }
        case BENCH_VOICE: {
            botbod_app_set_mood(3u);
            if ((s_bench_tick % 90u) == 1u) {
                /* 交替压测浅冰白 r=28 回复卡（硬件直出 + 顶部微光律动）与思考短词 + 右上角声波双胶囊 */
                bool use_card = ((s_bench_tick / 90u) & 1u) == 0u;
                apply_home_subtitle_presentation_locked(
                    use_card ? "已检查生产数据库备份状态，服务运行正常，等待指令。" : "思考中...",
                    use_card);
            }
            break;
        }
        default:
            break;
    }
}

bool botbod_ui_menu_start_bench(const char *scene) {
    if (!scene || !scene[0]) {
        return false;
    }
    if (strcmp(scene, "stop") == 0 || strcmp(scene, "off") == 0 || strcmp(scene, "none") == 0) {
        if (!botbod_disp_lock(1000)) {
            return false;
        }
        stop_bench_locked();
        botbod_disp_unlock();
        return true;
    }

    botbod_bench_mode_t mode = BENCH_NONE;
    if (strcmp(scene, "idle") == 0) mode = BENCH_IDLE;
    else if (strcmp(scene, "swipe") == 0) mode = BENCH_SWIPE;
    else if (strcmp(scene, "list") == 0) mode = BENCH_LIST;
    else if (strcmp(scene, "slider") == 0) mode = BENCH_SLIDER;
    else if (strcmp(scene, "expr") == 0) mode = BENCH_EXPR;
    else if (strcmp(scene, "bod3d") == 0) {
        if (!botbod_avatar_is_3d_ready() && !botbod_avatar_is_bbdv_ready()) {
            return false;
        }
        mode = BENCH_BOD3D;
    } else if (strcmp(scene, "pixel") == 0) mode = BENCH_PIXEL;
    else if (strcmp(scene, "toast") == 0) mode = BENCH_TOAST;
    else if (strcmp(scene, "modal") == 0) mode = BENCH_MODAL;
    else if (strcmp(scene, "voice") == 0) mode = BENCH_VOICE;
    else return false;

    if (!botbod_disp_lock(1000)) {
        return false;
    }
    if (s_bench_timer) {
        lv_timer_delete(s_bench_timer);
        s_bench_timer = NULL;
    }
    if (s_active_overlay_view != UI_VIEW_NONE) {
        close_overlay_view_locked();
    }
    if (s_bench_mode == BENCH_MODAL || (s_overlay && !lv_obj_has_flag(s_overlay, LV_OBJ_FLAG_HIDDEN))) {
        botbod_ui_core_reset();
        stop_modal_anim_locked(false);
        s_seen_approval_id[0] = '\0';
        s_seen_remain_s = -1;
        if (s_overlay) lv_obj_add_flag(s_overlay, LV_OBJ_FLAG_HIDDEN);
        botbod_avatar_set_approval(false);
    }
    hide_reply_card_locked();
    s_comp_mode = COMP_NONE;
    s_tile_scrolling = false;
    s_bench_mode = mode;
    s_bench_tick = 0;
    botbod_perf_reset();
    botbod_avatar_set_bench_active(true);

    if (!s_bench_saved_pack) {
        snprintf(s_bench_prev_pack, sizeof(s_bench_prev_pack), "%s", botbod_avatar_get_pack());
        s_bench_prev_demo = botbod_avatar_is_demo_mode();
        s_bench_saved_pack = true;
    }

    if (mode == BENCH_LIST || mode == BENCH_SLIDER) {
        /* 切入二级显示与声音长列表子页，既有充足滚动行程又有亮度滑块 */
        goto_page_index(1, LV_ANIM_OFF);
        set_settings_subpage_locked(SETTINGS_SUB_DISPLAY);
        s_comp_snap_settings_dirty = true;
    } else if (mode == BENCH_SWIPE) {
        goto_page_index(0, LV_ANIM_OFF);
        s_comp_snap_settings_dirty = true;
        s_comp_snap_bots_dirty = true;
    } else {
        goto_page_index(0, LV_ANIM_OFF);
        if (mode == BENCH_EXPR) {
            botbod_avatar_set_demo_mode(true);
        } else if (mode == BENCH_PIXEL) {
            botbod_avatar_set_pack("botbod-pixel");
        } else if (mode == BENCH_BOD3D) {
            botbod_avatar_set_pack("starling-fluff");
        }
    }

    s_bench_timer = lv_timer_create(bench_timer_cb, 16, NULL);
    botbod_disp_unlock();
    return true;
}
