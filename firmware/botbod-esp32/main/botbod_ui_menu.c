/*
 * Copyright (c) BotBod Contributors
 * 微雪 1.75C 466x466 圆屏 Muse Charm 架构级界面系统（P0+P1+P2 全量实现）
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
#include "botbod_i18n.h"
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

/* ---------------- Muse Charm 设计系统色板与六色动态主题 ---------------- */
#define UI_COL_BG           0x000000u /* 纯黑 AMOLED 底色，与圆屏玻璃盖板融为一体 */
#define UI_COL_CARD         0x16171Cu /* 一级目录与独立药丸暗炭灰底 */
#define UI_COL_CARD_PRESS   0x24262Eu /* 按压微提亮暗炭灰 */
#define UI_COL_CARD_ACTIVE  0x20222Au /* 选中项柔和亮炭底 */
#define UI_COL_TRACK        0x14151Au /* 滑块暗灰底槽（凸显亮色前景胶囊） */
#define UI_COL_ARC_TRACK    0x1E2028u /* 倒计时弧暗底轨道 */
#define UI_COL_LINE         0x262832u /* 极克制分组细分隔线 */
#define UI_COL_SW_BORDER    0x525563u /* 空心胶囊开关关闭态描边 */
#define UI_COL_SW_KNOB_OFF  0x8E92A0u /* 空心胶囊开关关闭态灰白圆球 */
#define UI_COL_ICE_CARD     0xDDE8F5u /* Muse Charm 同款护眼防 OLED 溢光柔冷冰白回复气泡底 */
#define UI_COL_ICE_USER     0xD2E1F4u /* 历史对话用户气泡淡冰蓝底 */
#define UI_COL_ICE_TEXT     0x0B0E14u /* 柔冷白气泡高对比纯墨黑文字 */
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
    bb_str_id_t name_id;
} botbod_theme_spec_t;

#define BOTBOD_THEME_COUNT 6
static const botbod_theme_spec_t k_themes[BOTBOD_THEME_COUNT] = {
    {0xF4C430u, 0xB87716u, 0x16130Au, 0x2B2410u, BB_STR_THEME_AMBER},
    {0xA78BFAu, 0x6D4CC9u, 0x151124u, 0x241D38u, BB_STR_THEME_VIOLET},
    {0x68A4FFu, 0x356EC9u, 0x0E1624u, 0x17243Au, BB_STR_THEME_SKY},
    {0xF472B6u, 0xBE3B82u, 0x220F1Au, 0x351928u, BB_STR_THEME_ROSE},
    {0x58D65Cu, 0x2D9634u, 0x0D1F0Fu, 0x162E18u, BB_STR_THEME_MINT},
    {0xB8C2D4u, 0x768196u, 0x13161Cu, 0x22262Eu, BB_STR_THEME_SILVER},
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
    SETTINGS_SUB_WARDROBE = 5, /* 三级无卡片纯黑：衣橱穿搭与氛围粒子 */
} ui_settings_subpage_t;

static ui_overlay_view_t s_active_overlay_view = UI_VIEW_NONE;
static ui_overlay_view_t s_overlay_closing_view = UI_VIEW_NONE;
static ui_settings_subpage_t s_settings_subpage = SETTINGS_SUB_ROOT;
static lv_obj_t *s_settings_exiting_list = NULL;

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
static lv_obj_t *s_reply_top_chrome = NULL; /* 回复态顶部状态占位（视觉由硬件极光柔光晕直出） */
static lv_obj_t *s_reply_glow_bar = NULL;
static lv_obj_t *s_reply_dots[3] = {NULL, NULL, NULL};
static bool s_reply_card_mode = false;      /* 逻辑态：true=柔冷白回复气泡已开启 */
static bool s_sub_render_card_mode = false; /* 渲染态：当前正在显示/淡出的是回复气泡(true)还是无框短词(false) */
static bool s_thinking_auto_shown = false;
static float s_reply_audio_env = 0.0f;
static uint8_t s_reply_audio_last_q8 = 0u;
static bool s_reply_chrome_dirty = false;
static int32_t s_home_shift_y = 0;          /* 当前实际精灵构图垂直偏移（整数像素） */
static int32_t s_home_shift_prev_y = 0;     /* 上一帧已提交构图偏移（用于脏带并集清零拖尾） */
static int32_t s_home_shift_cur_q8 = 0;     /* 当前平滑插值 Q8 位置 */
static int32_t s_home_shift_start_q8 = 0;   /* 本段三次缓动起点 Q8 */
static int32_t s_home_shift_target_y = 0;   /* 目标构图偏移（常态/思考态恒定 0） */
static uint64_t s_home_shift_start_ms = 0;  /* 本段缓动起始时间 */
static uint32_t s_home_shift_dur_ms = 280u; /* 本段缓动总时长（毫秒） */
static bool s_home_shift_animating = false;

/* 回复态底部小精灵平滑微缩托底状态（256=100%原大快路径，113≈44%底部居中完整露脸托着气泡） */
#define UI_AVATAR_MINI_SCALE_Q8 113u
#define UI_AVATAR_MINI_CY       358
#define UI_AVATAR_FULL_CY       233
#define UI_REPLY_MAX_PAGES      4u
#define UI_REPLY_CARD_W         362
#define UI_REPLY_CARD_PAD_H     20
#define UI_REPLY_CARD_PAD_V     18
#define UI_REPLY_CARD_RADIUS    34
#define UI_REPLY_CARD_MIN_H     106
#define UI_REPLY_CARD_MAX_H     196
#define UI_REPLY_CARD_TOP_MIN   68
#define UI_REPLY_CARD_BOT_MAX   260
static uint16_t s_avatar_mini_scale_q8 = 256u;
static uint16_t s_avatar_mini_prev_scale_q8 = 256u;
static uint16_t s_avatar_mini_start_scale_q8 = 256u;
static uint16_t s_avatar_mini_target_scale_q8 = 256u;
static int32_t s_avatar_mini_cy = UI_AVATAR_FULL_CY;
static int32_t s_avatar_mini_start_cy = UI_AVATAR_FULL_CY;
static int32_t s_avatar_mini_target_cy = UI_AVATAR_FULL_CY;
static uint64_t s_avatar_mini_start_ms = 0;
static uint32_t s_avatar_mini_dur_ms = 280u;
static bool s_avatar_mini_animating = false;

/* 回复气泡三次缓动淡入/上浮、多页语义分页与页间柔切状态 */
static uint8_t s_sub_opa = 0u;              /* 当前字幕/回复卡透明度 0..255 */
static uint8_t s_sub_start_opa = 0u;        /* 本段透明度缓动起点 */
static uint8_t s_sub_target_opa = 0u;       /* 目标透明度 */
static int32_t s_sub_dy = 0;                /* 当前垂直滑移偏移（入场+18->0，退场0->-10） */
static int32_t s_sub_prev_dy = 0;           /* 上一帧垂直滑移偏移（合并脏带清零残影） */
static int32_t s_sub_start_dy = 0;          /* 本段滑移缓动起点 */
static int32_t s_sub_target_dy = 0;         /* 目标滑移偏移 */
static uint64_t s_sub_anim_start_ms = 0;    /* 本段气泡动画起始时间 */
static uint32_t s_sub_anim_dur_ms = 260u;   /* 本段气泡动画总时长 */
static uint64_t s_sub_opa_last_ms = 0;      /* 上次透明度步进时间戳 */
static bool s_sub_hiding = false;           /* 正在平滑淡出收尾中 */
static bool s_sub_opa_dirty = false;        /* 字幕透明度或滑移变化待刷标记 */
static uint8_t s_chrome_opa = 0u;           /* 顶部弧形呼吸柔光晕透明度 0..255 */
static uint8_t s_chrome_target_opa = 0u;    /* 顶部弧形呼吸柔光晕目标透明度 */
static int32_t s_reply_card_base_y = 104;   /* 当前页回复卡在圆屏中上区的精确居中基线 Y */
static char s_reply_raw_text[640] = "";     /* 最近一次清洗后的回复全文（用于流式更新防抖） */
static char s_reply_pages[UI_REPLY_MAX_PAGES][280]; /* 语义分页后的各页换行文本 */
static uint16_t s_reply_page_dur_ms[UI_REPLY_MAX_PAGES] = {0}; /* 各页按语速估算的停留时长 */
static uint8_t s_reply_page_count = 0u;     /* 当前回复总页数（1..4） */
static uint8_t s_reply_page_idx = 0u;       /* 当前展示页下标（0..page_count-1） */
static uint64_t s_reply_page_enter_ms = 0;  /* 当前页显现时间戳 */
static int8_t s_reply_pending_page = -1;    /* >=0 表示页间柔和淡切目标页 */
static bool s_prev_talking_state = false;   /* 上一拍语音监听态（检测停录下降沿做防抖） */
static uint64_t s_talk_ended_ms = 0;        /* 最近一次结束监听时间戳 */
static uint64_t s_thinking_wait_start_ms = 0; /* 刚停录进思考态防抖起点 */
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
    BENCH_WARDROBE = 11,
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
static bool s_modal_anim_closing = false;
static uint8_t s_modal_close_prog_q8 = 0u;
static lv_obj_t *s_modal_closing_overlay = NULL;
static lv_obj_t *s_modal_closing_card = NULL;

/* 位图合成器 PSRAM 快照缓冲池（扩容至 1536 px 高度，满 16 个智能体零溢出降帧） */
#define UI_COMP_LIST_MAX_H 1536
#define UI_COMP_PILL_MAX_W 260
#define UI_COMP_PILL_MAX_H 48
#define UI_COMP_SUB_MAX_W  368
#define UI_COMP_SUB_MAX_H  220
typedef enum {
    COMP_NONE = 0,
    COMP_SWIPE = 1,
    COMP_LIST_SETTINGS = 2,
    COMP_LIST_BOTS = 3,
    COMP_TRANSITION = 4,
} ui_comp_mode_t;
static ui_comp_mode_t s_comp_mode = COMP_NONE;
/* 全屏 60 FPS 硬件双条带转场状态（复用 s_comp_buf_a=起点帧 / s_comp_buf_b=终点帧） */
static botbod_disp_trans_kind_t s_hw_trans_kind = BOTBOD_TRANS_SLIDE_UP;
static uint8_t s_hw_trans_prog_q8 = 0u;
static bool s_hw_trans_active = false;
static bool s_hw_trans_closing_overlay = false;
static uint8_t s_hw_trans_anim_token = 0u;
/* LVGL 回退路径：叠加面板直切（如快捷面板→录音笔记）期间保留旧面板防底层主页闪现 */
static ui_overlay_view_t s_overlay_prev_under = UI_VIEW_NONE;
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
static lv_obj_t *s_sub_wardrobe_list = NULL;  /* 三级：衣橱穿搭 */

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
static lv_obj_t *s_lbl_sub_wardrobe_hdr = NULL;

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
static lv_obj_t *s_lbl_mic_mute = NULL;
static lv_obj_t *s_lbl_mic_mute_sub = NULL;
static lv_obj_t *s_sw_mic_mute = NULL;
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
static lv_obj_t *s_ico_wardrobe = NULL;
static lv_obj_t *s_lbl_wardrobe_title = NULL;
static lv_obj_t *s_btn_wardrobe_lbl = NULL;
static lv_obj_t *s_wd_custom_row = NULL;
static lv_obj_t *s_ico_wd_custom = NULL;
static lv_obj_t *s_lbl_wd_custom_k = NULL;
static lv_obj_t *s_lbl_wd_custom_v = NULL;
static lv_obj_t *s_wd_outfit_box = NULL;
static lv_obj_t *s_wd_outfit_chks[BOTBOD_WARDROBE_CATALOG_MAX] = {NULL};
static size_t s_wd_outfit_cnt = 0u;
static uint32_t s_wd_seen_rev = 0u;
static char s_wd_seen_outfit_id[BOTBOD_OUTFIT_ID_MAX] = "";
static bool s_wd_seen_lang_en = false;
static lv_obj_t *s_ico_wd_fx = NULL;
static lv_obj_t *s_lbl_wd_fx_k = NULL;
static lv_obj_t *s_lbl_wd_fx_v = NULL;
static lv_obj_t *s_sw_wd_auto = NULL;
static lv_obj_t *s_lbl_wd_auto = NULL;
static lv_obj_t *s_lbl_wd_auto_sub = NULL;
static atomic_bool s_goto_home_transform_pending = ATOMIC_VAR_INIT(false);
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
static lv_obj_t *s_slide_col = NULL;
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
static char s_pending_subtitle[640] = "";
static bool s_subtitle_dirty = false;
static botbod_proactive_notice_t s_proactive_notice;
static bool s_proactive_dirty = false;
static bool s_proactive_pill_shown = false;
static uint32_t s_sc_seen_notice_badge = 0u;
static char s_sc_seen_notice_title[BOTBOD_TITLE_MAX + 1] = "";
static atomic_bool s_reply_hold_after_stop_pending = ATOMIC_VAR_INIT(false);
static bool s_reply_manual_hold = false;
static atomic_bool s_settings_dirty = ATOMIC_VAR_INIT(false);
static atomic_bool s_on_home_page = ATOMIC_VAR_INIT(true);
static atomic_bool s_back_btn_pending = ATOMIC_VAR_INIT(false);
static char s_seen_approval_id[BOTBOD_UUID_LEN + 1] = "";
static uint32_t s_seen_approval_ver = 0u;
static bool s_seen_approval_submitting = false;
static char s_press_approval_id[BOTBOD_UUID_LEN + 1] = "";
static uint32_t s_press_approval_ver = 0u;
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
    botbod_lang_t parsed = BOTBOD_LANG_ZH_CN;
    if (botbod_i18n_parse_code(botbod_app_get_lang(), &parsed)) {
        return parsed == BOTBOD_LANG_EN;
    }
    return botbod_i18n_get_lang() == BOTBOD_LANG_EN;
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

/* 面向屏幕标签的 UTF-8 安全清洗：按完整码点边界截断，剔除非法字节、控制符、零宽/变体选择符与无字形非 BMP 符号。
 * append_ellipsis 为真且源串超长截断时，自动在末尾安全回退并补加水平省略号“…”（U+2026）。 */
static size_t ui_sanitize_display_text(char *dst, size_t cap, const char *src,
                                       bool allow_newline, bool append_ellipsis) {
    if (!dst || cap == 0u) {
        return 0u;
    }
    if (!src) {
        dst[0] = '\0';
        return 0u;
    }
    size_t max_len = cap - 1u;
    size_t out = 0u;
    bool truncated = false;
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
                truncated = true;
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
            truncated = true;
            break;
        }
        memcpy(dst + out, p, seq);
        out += seq;
        p += seq;
    }

    if (truncated && append_ellipsis && max_len >= 6u) {
        size_t target = max_len - 3u;
        while (out > target) {
            out--;
            while (out > 0u && (((unsigned char)dst[out] & 0xC0u) == 0x80u)) {
                out--;
            }
        }
        /* 若回退后尾随孤立停顿逗号/顿号或空格，顺手收净避免出现“，…” */
        while (out > 0u) {
            if (dst[out - 1u] == ' ' || dst[out - 1u] == ',' || dst[out - 1u] == ';') {
                out--;
            } else if (out >= 3u &&
                       (unsigned char)dst[out - 3u] == 0xEFu &&
                       (unsigned char)dst[out - 2u] == 0xBCu &&
                       ((unsigned char)dst[out - 1u] == 0x8Cu || (unsigned char)dst[out - 1u] == 0x9Bu)) {
                out -= 3u;
            } else if (out >= 3u &&
                       (unsigned char)dst[out - 3u] == 0xE3u &&
                       (unsigned char)dst[out - 2u] == 0x80u &&
                       (unsigned char)dst[out - 1u] == 0x81u) {
                out -= 3u;
            } else {
                break;
            }
        }
        dst[out++] = (char)0xE2u;
        dst[out++] = (char)0x80u;
        dst[out++] = (char)0xA6u;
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
    lv_obj_set_style_max_height(tl, 30, 0);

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
    lv_obj_set_style_max_height(tl, 30, 0);

    lv_obj_t *sl = make_label(col, sub, font_16(), UI_COL_SUBTEXT);
    lv_obj_set_width(sl, lv_pct(100));
    lv_label_set_long_mode(sl, LV_LABEL_LONG_MODE_DOTS);
    lv_obj_set_style_max_height(sl, 22, 0);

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

/* Muse Charm 粗药丸滑块：暗底槽 #14151A + 48px 最小圆头前景胶囊底座 + 左端反色高对比图标 */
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
    if (sec <= 0) {
        snprintf(out, cap, "%s", bb_tr(BB_STR_SLEEP_NEVER));
    } else if (sec < 60) {
        snprintf(out, cap, bb_tr(BB_STR_SLEEP_SEC_FMT), sec);
    } else {
        snprintf(out, cap, bb_tr(BB_STR_SLEEP_MIN_FMT), sec / 60);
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
    const char *bbdv_id = botbod_avatar_get_bbdv_pack_id();
    if (pack_id && strcmp(pack_id, "botbod-pixel") == 0) {
        snprintf(out, cap, "%s", bb_tr(BB_STR_AVATAR_PIXEL));
    } else if (pack_id && strcmp(pack_id, "bod-capsule-3d") == 0) {
        snprintf(out, cap, "%s", bb_tr(BB_STR_AVATAR_BOD3D));
    } else if (bbdv_id && strcmp(bbdv_id, "jolly-sprite") == 0) {
        snprintf(out, cap, "%s", bb_tr(BB_STR_AVATAR_JOLLY_LIVE));
    } else if (bbdv_id && strcmp(bbdv_id, "mochi-plush") == 0) {
        snprintf(out, cap, "%s", bb_tr(BB_STR_AVATAR_MOCHI_60));
    } else if (bbdv_id && strcmp(bbdv_id, "lumi-axolotl") == 0) {
        snprintf(out, cap, "%s", bb_tr(BB_STR_AVATAR_LUMI_60));
    } else if (bbdv_id && strcmp(bbdv_id, "starling-fluff") == 0) {
        snprintf(out, cap, "%s", bb_tr(BB_STR_AVATAR_STARLING_60));
    } else if (bbdv_id && bbdv_id[0] != '\0' && strcmp(bbdv_id, "bod-capsule-3d") != 0) {
        char safe_id[20];
        ui_sanitize_display_text(safe_id, sizeof(safe_id), bbdv_id, false, false);
        snprintf(out, cap, bb_tr(BB_STR_AVATAR_CUSTOM_60_FMT), safe_id);
        botbod_utf8_trim_tail_inplace(out, cap);
    } else {
        snprintf(out, cap, "%s", bb_tr(BB_STR_AVATAR_STARLING_HD));
    }
}

static void format_lang_value(char *out, size_t cap) {
    snprintf(out, cap, "%s", botbod_i18n_get_native_name(botbod_i18n_get_lang()));
}

static void format_qspi_value(char *out, size_t cap) {
    uint32_t mhz = botbod_disp_get_qspi_mhz();
    snprintf(out, cap, "%s", bb_tr(mhz >= 80u ? BB_STR_QSPI_80_DESC : BB_STR_QSPI_40_DESC));
}

/* ---------------- 60 FPS 位图合成灵动岛与模态弹窗弹簧动效 ---------------- */

static bool ui_comp_ensure_pill_buf(void);
static void ui_comp_release_pill_buf(void);
static int current_tile_index(void);
static void open_overlay_view_ex_locked(ui_overlay_view_t view, bool animated);
static void open_overlay_view_locked(ui_overlay_view_t view);
static void close_overlay_view_ex_locked(bool animated);
static void close_overlay_view_locked(void);
static void set_settings_subpage_ex_locked(ui_settings_subpage_t sub, bool animated);
static void set_settings_subpage_locked(ui_settings_subpage_t sub);
static void hide_reply_card_ex_locked(bool immediate);
static void hide_reply_card_locked(void);
static void apply_home_subtitle_presentation_locked(const char *text, bool is_reply_card);
static void sync_home_canvas_pos_locked(void);

static void anim_set_y_cb(void *var, int32_t v) {
    lv_obj_set_y((lv_obj_t *)var, v);
}

static void anim_set_translate_y_cb(void *var, int32_t v) {
    lv_obj_set_style_translate_y((lv_obj_t *)var, v, 0);
}

static void anim_set_translate_x_cb(void *var, int32_t v) {
    lv_obj_set_style_translate_x((lv_obj_t *)var, v, 0);
}

static void anim_set_opa_cb(void *var, int32_t v) {
    if (v < 0) v = 0;
    if (v > 255) v = 255;
    lv_obj_set_style_opa((lv_obj_t *)var, (lv_opa_t)v, 0);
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

static void sync_island_visibility_locked(void);
static lv_obj_t *tile_obj_by_index(int idx);
static void set_home_shift_target_locked(int32_t target_y, uint32_t dur_ms, uint64_t now_ms);

static void modal_anim_set_dy_cb(void *var, int32_t v) {
    (void)var;
    s_modal_anim_dy = v;
    if (s_modal_anim_overlay) {
        lv_obj_invalidate(s_modal_anim_overlay);
    }
    kick_refresh_now();
}

static void modal_close_prog_cb(void *var, int32_t v) {
    (void)var;
    if (v < 0) v = 0;
    if (v > 255) v = 255;
    s_modal_close_prog_q8 = (uint8_t)v;
    if (s_modal_anim_overlay) {
        lv_obj_invalidate(s_modal_anim_overlay);
    }
    kick_refresh_now();
}

static void hw_trans_set_prog_cb(void *var, int32_t v) {
    (void)var;
    if (v < 0) v = 0;
    if (v > 255) v = 255;
    s_hw_trans_prog_q8 = (uint8_t)v;
    if (lv_screen_active()) {
        lv_obj_invalidate(lv_screen_active());
    }
    kick_refresh_now();
}

static void stop_hw_transition_locked(bool invalidate_screen) {
    if (!s_hw_trans_active && s_comp_mode != COMP_TRANSITION) {
        return;
    }
    bool was_closing_ov = s_hw_trans_closing_overlay;
    lv_anim_delete(&s_hw_trans_anim_token, hw_trans_set_prog_cb);
    s_hw_trans_active = false;
    s_hw_trans_closing_overlay = false;
    s_hw_trans_prog_q8 = 0u;
    if (s_comp_mode == COMP_TRANSITION) {
        s_comp_mode = COMP_NONE;
    }
    s_comp_swipe_left_idx = -1;
    s_comp_swipe_right_idx = -1;
    s_comp_list_ready = false;
    s_pill_bg_page = -1;
    if (was_closing_ov && s_active_overlay_view == UI_VIEW_NONE) {
        s_comp_home_force_full = true;
        botbod_avatar_set_worker_paused(s_active_page_idx != 0);
        update_page_indicators_locked(s_active_page_idx);
        sync_island_visibility_locked();
    }
    if (invalidate_screen && lv_screen_active()) {
        lv_obj_invalidate(lv_screen_active());
        kick_refresh_now();
    }
}

static void hw_trans_done_cb(lv_anim_t *a) {
    (void)a;
    stop_hw_transition_locked(true);
}

static void start_hw_transition_locked(botbod_disp_trans_kind_t kind, uint32_t dur_ms,
                                       bool closing_overlay) {
    stop_hw_transition_locked(false);
    s_hw_trans_kind = kind;
    s_hw_trans_prog_q8 = 0u;
    s_hw_trans_active = true;
    s_hw_trans_closing_overlay = closing_overlay;
    s_comp_mode = COMP_TRANSITION;
    s_comp_swipe_left_idx = -1;
    s_comp_swipe_right_idx = -1;
    s_comp_list_ready = false;
    s_pill_bg_page = -1;

    lv_anim_t a;
    lv_anim_init(&a);
    lv_anim_set_var(&a, &s_hw_trans_anim_token);
    lv_anim_set_values(&a, 0, 255);
    lv_anim_set_duration(&a, dur_ms);
    lv_anim_set_path_cb(&a, closing_overlay ? lv_anim_path_ease_in_out : lv_anim_path_ease_out);
    lv_anim_set_exec_cb(&a, hw_trans_set_prog_cb);
    lv_anim_set_completed_cb(&a, hw_trans_done_cb);
    lv_anim_start(&a);
    if (lv_screen_active()) {
        lv_obj_invalidate(lv_screen_active());
    }
    kick_refresh_now();
}

static void stop_modal_anim_locked(bool invalidate_overlay) {
    lv_obj_t *ov = s_modal_anim_overlay;
    bool was_closing = s_modal_anim_closing;
    if (s_modal_anim_card) {
        lv_anim_delete(s_modal_anim_card, modal_anim_set_dy_cb);
        lv_anim_delete(s_modal_anim_card, modal_close_prog_cb);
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
    s_modal_anim_closing = false;
    s_modal_close_prog_q8 = 0u;
    s_modal_snapped = false;
    s_modal_first_frame = false;
    s_modal_text_dirty = false;
    s_modal_anim_finishing = false;
    s_modal_anim_overlay = NULL;
    s_modal_anim_card = NULL;
    s_modal_anim_arc = NULL;
    s_modal_anim_dy = 0;
    s_modal_prev_dy = 0;
    if (was_closing && ov) {
        lv_obj_add_flag(ov, LV_OBJ_FLAG_HIDDEN);
        s_comp_home_force_full = true;
        update_on_home_atomic_locked();
        if (!s_reply_card_mode && !s_thinking_auto_shown && s_home_shift_y != 0) {
            uint64_t now_ms = (uint64_t)(esp_timer_get_time() / 1000LL);
            set_home_shift_target_locked(0, 260u, now_ms);
        }
        if (lv_screen_active()) {
            lv_obj_invalidate(lv_screen_active());
        }
        kick_refresh_now();
        return;
    }
    if (invalidate_overlay && ov && !lv_obj_has_flag(ov, LV_OBJ_FLAG_HIDDEN)) {
        lv_obj_invalidate(ov);
        kick_refresh_now();
    }
}

static void modal_close_hw_done_cb(lv_anim_t *a) {
    (void)a;
    stop_modal_anim_locked(false);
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
    } else if (s_proactive_pill_shown &&
               s_active_page_idx == 0 && !s_tile_scrolling &&
               s_comp_mode == COMP_NONE && s_active_overlay_view == UI_VIEW_NONE &&
               !s_reply_card_mode && !s_thinking_auto_shown && !botbod_ui_has_approval()) {
        lv_obj_remove_flag(s_top_pill, LV_OBJ_FLAG_HIDDEN);
    } else {
        s_proactive_pill_shown = false;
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
        int32_t step = (int32_t)((dt_ms * 255ULL + 95ULL) / 190ULL);
        if (step < 1) step = 1;
        int32_t next_opa = (int32_t)s_voice_arc_opa + step;
        s_voice_arc_opa = (next_opa >= 255) ? 255u : (uint8_t)next_opa;
    } else {
        uint32_t fade_out_ms = s_reply_card_mode ? 85u : 190u;
        int32_t step = (int32_t)((dt_ms * 255ULL + (fade_out_ms / 2u)) / (uint64_t)fade_out_ms);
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
        sync_home_canvas_pos_locked();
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
    s_proactive_pill_shown = false;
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

static void cancel_modal_pop_out_locked(void) {
    lv_obj_t *ov = s_modal_closing_overlay;
    lv_obj_t *card = s_modal_closing_card;
    s_modal_closing_overlay = NULL;
    s_modal_closing_card = NULL;
    if (ov) {
        lv_anim_delete(ov, anim_set_opa_cb);
        lv_obj_set_style_opa(ov, LV_OPA_COVER, 0);
    }
    if (card) {
        lv_anim_delete(card, anim_set_translate_y_cb);
        lv_obj_set_style_translate_y(card, 0, 0);
    }
}

static void modal_pop_out_done_cb(lv_anim_t *a) {
    lv_obj_t *ov = (lv_obj_t *)a->var;
    lv_obj_t *card = (ov == s_modal_closing_overlay) ? s_modal_closing_card : NULL;
    if (ov == s_modal_closing_overlay) {
        s_modal_closing_overlay = NULL;
        s_modal_closing_card = NULL;
    }
    if (card) {
        lv_anim_delete(card, anim_set_translate_y_cb);
        lv_obj_set_style_translate_y(card, 0, 0);
    }
    if (ov) {
        lv_obj_add_flag(ov, LV_OBJ_FLAG_HIDDEN);
        lv_obj_set_style_opa(ov, LV_OPA_COVER, 0);
    }
    s_comp_home_force_full = true;
    update_on_home_atomic_locked();
    if (!s_reply_card_mode && !s_thinking_auto_shown && s_home_shift_y != 0) {
        uint64_t now_ms = (uint64_t)(esp_timer_get_time() / 1000LL);
        set_home_shift_target_locked(0, 260u, now_ms);
    }
    if (lv_screen_active()) {
        lv_obj_invalidate(lv_screen_active());
    }
    kick_refresh_now();
}

static bool capture_tile_snapshot_locked(int idx, uint16_t *dst);

static void animate_modal_pop_out(lv_obj_t *overlay, lv_obj_t *card, bool immediate) {
    stop_hw_transition_locked(false);
    stop_modal_anim_locked(false);
    if (!overlay) {
        return;
    }
    if (s_modal_closing_overlay && s_modal_closing_overlay != overlay) {
        lv_obj_t *old_ov = s_modal_closing_overlay;
        cancel_modal_pop_out_locked();
        lv_obj_add_flag(old_ov, LV_OBJ_FLAG_HIDDEN);
    }
    if (immediate || !card || lv_obj_has_flag(overlay, LV_OBJ_FLAG_HIDDEN)) {
        if (s_modal_closing_overlay == overlay) {
            cancel_modal_pop_out_locked();
        } else {
            lv_anim_delete(overlay, anim_set_opa_cb);
            lv_obj_set_style_opa(overlay, LV_OPA_COVER, 0);
            if (card) {
                lv_anim_delete(card, anim_set_translate_y_cb);
                lv_obj_set_style_translate_y(card, 0, 0);
            }
        }
        lv_obj_add_flag(overlay, LV_OBJ_FLAG_HIDDEN);
        s_comp_home_force_full = true;
        update_on_home_atomic_locked();
        if (!s_reply_card_mode && !s_thinking_auto_shown && s_home_shift_y != 0) {
            uint64_t now_ms = (uint64_t)(esp_timer_get_time() / 1000LL);
            set_home_shift_target_locked(0, immediate ? 0u : 260u, now_ms);
        }
        if (lv_screen_active()) lv_obj_invalidate(lv_screen_active());
        kick_refresh_now();
        return;
    }

    /* 真机 60 FPS 硬件双条带退场：卡片下滑淡出与底层背景提亮由 128 位 PIE 并发直出，彻底告别 LVGL 全屏软混掉帧 */
    if (s_comp_buf_a && s_comp_buf_b && s_canvas_w > 0 && s_canvas_h > 0) {
        int32_t w = (int32_t)s_canvas_w;
        int32_t h = (int32_t)s_canvas_h;
        lv_obj_align(card, LV_ALIGN_CENTER, 0, 0);
        int32_t cx = 0, cy = 0, cw = 0, ch = 0;
        bool ok_card = botbod_disp_snapshot_obj(card, s_comp_buf_b, w, h, &cx, &cy, &cw, &ch);
        bool ok_bg = false;
        if (ok_card) {
            if (s_active_page_idx == 0) {
                ok_bg = capture_tile_snapshot_locked(0, s_comp_buf_a);
            } else {
                lv_obj_t *bg_tile = tile_obj_by_index(s_active_page_idx);
                ok_bg = bg_tile && botbod_disp_snapshot_tile(bg_tile, s_comp_buf_a, w, h, s_dot_bar);
            }
        }
        if (ok_card && ok_bg) {
            s_comp_mode = COMP_NONE;
            s_tile_scrolling = false;
            s_comp_swipe_left_idx = -1;
            s_comp_swipe_right_idx = -1;
            s_comp_list_ready = false;
            s_pill_bg_page = -1;
            s_modal_anim_overlay = overlay;
            s_modal_anim_card = card;
            s_modal_anim_arc = NULL;
            s_modal_card_x = cx;
            s_modal_card_base_y = cy;
            s_modal_card_w = cw;
            s_modal_card_h = ch;
            s_modal_snapped = true;
            s_modal_anim_closing = true;
            s_modal_close_prog_q8 = 0u;
            s_modal_anim_active = true;

            lv_anim_t ac_hw;
            lv_anim_init(&ac_hw);
            lv_anim_set_var(&ac_hw, card);
            lv_anim_set_values(&ac_hw, 0, 255);
            lv_anim_set_duration(&ac_hw, 180);
            lv_anim_set_path_cb(&ac_hw, lv_anim_path_ease_in);
            lv_anim_set_exec_cb(&ac_hw, modal_close_prog_cb);
            lv_anim_set_completed_cb(&ac_hw, modal_close_hw_done_cb);
            lv_anim_start(&ac_hw);
            lv_obj_invalidate(overlay);
            kick_refresh_now();
            return;
        }
    }

    lv_anim_delete(overlay, anim_set_opa_cb);
    lv_anim_delete(card, anim_set_translate_y_cb);
    s_modal_closing_overlay = overlay;
    s_modal_closing_card = card;

    int32_t cur_opa = (int32_t)lv_obj_get_style_opa(overlay, LV_PART_MAIN);
    int32_t cur_ty = lv_obj_get_style_translate_y(card, LV_PART_MAIN);

    lv_anim_t ac;
    lv_anim_init(&ac);
    lv_anim_set_var(&ac, card);
    lv_anim_set_values(&ac, cur_ty, 26);
    lv_anim_set_duration(&ac, 180);
    lv_anim_set_path_cb(&ac, lv_anim_path_ease_in);
    lv_anim_set_exec_cb(&ac, anim_set_translate_y_cb);
    lv_anim_start(&ac);

    lv_anim_t ao;
    lv_anim_init(&ao);
    lv_anim_set_var(&ao, overlay);
    lv_anim_set_values(&ao, cur_opa, 0);
    lv_anim_set_duration(&ao, 180);
    lv_anim_set_path_cb(&ao, lv_anim_path_ease_in);
    lv_anim_set_exec_cb(&ao, anim_set_opa_cb);
    lv_anim_set_completed_cb(&ao, modal_pop_out_done_cb);
    lv_anim_start(&ao);
    kick_refresh_now();
}

static void animate_modal_pop_in(lv_obj_t *overlay, lv_obj_t *card, lv_obj_t *arc) {
    if (!card) return;
    stop_hw_transition_locked(false);
    if (s_modal_closing_overlay) {
        lv_obj_t *prev_ov = s_modal_closing_overlay;
        cancel_modal_pop_out_locked();
        if (prev_ov != overlay) {
            lv_obj_add_flag(prev_ov, LV_OBJ_FLAG_HIDDEN);
        }
    }
    if (overlay) {
        lv_obj_set_style_opa(overlay, LV_OPA_COVER, 0);
    }
    lv_obj_set_style_translate_y(card, 0, 0);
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
            sync_home_canvas_pos_locked();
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
    /* 主页快照同步叠加实时变装与氛围粒子，彻底消除横滑、开面板与弹窗退场时配饰 1 帧闪消 */
    if (idx == 0 && ok) {
        int32_t wd_shift = s_home_shift_y + ui_round_q8_to_px(s_last_canvas_offset_y_q8);
        uint64_t now_ms = (uint64_t)(esp_timer_get_time() / 1000LL);
        if (botbod_wardrobe_prepare_frame(wd_shift, now_ms)) {
            botbod_wardrobe_overlay_stripe(dst, (int32_t)s_canvas_w, 0, (int32_t)s_canvas_h - 1);
        }
    }
    return ok;
}

static bool ui_compositor_render_cb(void) {
    const int32_t w = (int32_t)s_canvas_w;
    const int32_t h = (int32_t)s_canvas_h;
    if (w <= 0 || h <= 0) {
        return false;
    }

    /* 0. 60 FPS 硬件双条带全屏转场（快捷面板/历史对话/笔记卡/滑条/设置一二级视差推拉）最高优先直出 */
    if (s_comp_mode == COMP_TRANSITION && s_hw_trans_active && s_comp_buf_a && s_comp_buf_b) {
        return botbod_disp_present_transition(s_comp_buf_a, s_comp_buf_b,
                                              s_hw_trans_kind, s_hw_trans_prog_q8);
    }

    /* LVGL 软渲染退场期或静态全屏功能视图交由 LVGL 渲染，杜绝合成器抢屏硬切 */
    if (s_active_overlay_view != UI_VIEW_NONE || s_overlay_closing_view != UI_VIEW_NONE ||
        s_modal_closing_overlay != NULL) {
        return false;
    }

    /* 1. 审批弹窗 / 80 MHz 试运行弹窗 60 FPS 双程（入场弹簧弹入 + 退场下滑淡出提亮）硬件双条带直出 */
    if (s_modal_anim_active && s_modal_anim_overlay && s_modal_anim_card &&
        !lv_obj_has_flag(s_modal_anim_overlay, LV_OBJ_FLAG_HIDDEN) &&
        s_comp_buf_a && s_comp_buf_b) {
        if (s_modal_anim_closing && s_modal_snapped) {
            int32_t dy = ((int32_t)s_modal_close_prog_q8 * 28 + 128) >> 8;
            uint8_t card_opa = (uint8_t)(255u - s_modal_close_prog_q8);
            uint8_t bg_dim_q8 = (uint8_t)(((255u - (uint32_t)s_modal_close_prog_q8) * 192u + 128u) >> 8);
            return botbod_disp_present_modal_ex(s_comp_buf_a, s_comp_buf_b,
                                                s_modal_card_x, s_modal_card_base_y + dy,
                                                s_modal_card_w, s_modal_card_h,
                                                34, card_opa, bg_dim_q8, 0, h - 1);
        }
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
        if ((s_reply_card_mode || s_chrome_opa > 0u) && s_reply_chrome_dirty) {
            if (10 < req_y0) req_y0 = 10;
            if (65 > req_y1) req_y1 = 65;
        }
        bool pill_vis = (s_top_pill && !lv_obj_has_flag(s_top_pill, LV_OBJ_FLAG_HIDDEN));
        bool sub_vis = (s_subtitle_bar && !lv_obj_has_flag(s_subtitle_bar, LV_OBJ_FLAG_HIDDEN) &&
                        (s_sub_opa > 0u || s_sub_target_opa > 0u));
        int32_t draw_pill_y = s_pill_anim_active ? s_pill_anim_y : s_comp_pill_y;
        if (pill_vis) {
            if (!ui_comp_ensure_pill_buf()) {
                return false;
            }
            if (s_comp_pill_dirty || s_comp_pill_w <= 0) {
                snapshot_top_pill_at_y_locked(
                    s_island_expanded ? 34 : (s_proactive_pill_shown ? 26 : 22));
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
            botbod_disp_set_home_sub_mode(s_sub_render_card_mode ? 1u : 0u);
            botbod_disp_set_home_sub_opa(s_sub_opa);
            botbod_disp_set_home_sub_dy(s_sub_render_card_mode ? s_sub_dy : 0);
            if (s_comp_sub_dirty) {
                /* 离屏快照须按满不透明度与零滑移基线采样清晰源图，淡入上浮与页间柔切统一由硬件合成器直出 */
                int32_t old_sy0 = s_comp_sub_y + (s_sub_render_card_mode ? s_sub_prev_dy : 0);
                int32_t old_sh = s_comp_sub_h;
                lv_opa_t saved_sub_opa = lv_obj_get_style_opa(s_subtitle_bar, LV_PART_MAIN);
                if (saved_sub_opa != LV_OPA_COVER) {
                    lv_obj_set_style_opa(s_subtitle_bar, LV_OPA_COVER, 0);
                }
                if (s_sub_render_card_mode) {
                    lv_obj_align(s_subtitle_bar, LV_ALIGN_TOP_MID, 0, s_reply_card_base_y);
                }
                bool snap_ok = botbod_disp_snapshot_obj(s_subtitle_bar, s_comp_sub_buf,
                                                        UI_COMP_SUB_MAX_W, UI_COMP_SUB_MAX_H,
                                                        &s_comp_sub_x, &s_comp_sub_y,
                                                        &s_comp_sub_w, &s_comp_sub_h);
                if (saved_sub_opa != LV_OPA_COVER) {
                    lv_obj_set_style_opa(s_subtitle_bar, saved_sub_opa, 0);
                }
                if (snap_ok) {
                    s_comp_sub_dirty = false;
                    int32_t cur_sy = s_comp_sub_y + (s_sub_render_card_mode ? s_sub_dy : 0);
                    int32_t dy_min = cur_sy;
                    int32_t dy_max = cur_sy + s_comp_sub_h - 1;
                    if (old_sh > 0) {
                        if (old_sy0 < dy_min) dy_min = old_sy0;
                        if (old_sy0 + old_sh - 1 > dy_max) dy_max = old_sy0 + old_sh - 1;
                    }
                    if (dy_min < req_y0) req_y0 = dy_min;
                    if (dy_max > req_y1) req_y1 = dy_max;
                }
            }
            if ((s_sub_opa_dirty || s_sub_dy != s_sub_prev_dy) && s_comp_sub_w > 0 && s_comp_sub_h > 0) {
                int32_t dy_a = s_comp_sub_y + (s_sub_render_card_mode ? s_sub_prev_dy : 0);
                int32_t dy_b = s_comp_sub_y + (s_sub_render_card_mode ? s_sub_dy : 0);
                int32_t dy_min = (dy_a < dy_b ? dy_a : dy_b) - 2;
                int32_t dy_max = (dy_a > dy_b ? dy_a : dy_b) + s_comp_sub_h + 1;
                if (dy_min < req_y0) req_y0 = dy_min;
                if (dy_max > req_y1) req_y1 = dy_max;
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
        int32_t wd_y0 = 0, wd_y1 = -1;
        int32_t wd_dirty_shift = s_home_shift_y + ui_round_q8_to_px(s_last_canvas_offset_y_q8);
        if (botbod_wardrobe_get_dirty_y_bounds(wd_dirty_shift, &wd_y0, &wd_y1)) {
            if (wd_y0 < req_y0) req_y0 = wd_y0;
            if (wd_y1 > req_y1) req_y1 = wd_y1;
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
            s_home_shift_prev_y = s_home_shift_y;
            s_avatar_mini_prev_scale_q8 = s_avatar_mini_scale_q8;
            s_sub_prev_dy = s_sub_dy;
            s_sub_opa_dirty = false;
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
        bool ok = botbod_disp_present_bg_pill(
            s_comp_buf_a, py0, py1,
            s_comp_pill_buf, s_comp_pill_x, s_pill_anim_y, s_comp_pill_w, s_comp_pill_h);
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
        if (is_settings && s_settings_exiting_list != NULL) {
            return false;
        }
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
    stop_hw_transition_locked(false);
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
    stop_hw_transition_locked(false);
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

static void sync_home_canvas_pos_locked(void) {
    if (s_canvas) {
        int32_t py = s_home_shift_y + ui_round_q8_to_px(s_last_canvas_offset_y_q8);
        lv_obj_align(s_canvas, LV_ALIGN_CENTER, 0, py);
    }
}

static void set_home_shift_target_locked(int32_t target_y, uint32_t dur_ms, uint64_t now_ms) {
    if (dur_ms == 0u) {
        bool changed = (s_home_shift_y != target_y || s_home_shift_prev_y != target_y ||
                        s_home_shift_target_y != target_y || s_home_shift_animating);
        s_home_shift_animating = false;
        s_home_shift_target_y = target_y;
        s_home_shift_start_q8 = target_y * 256;
        s_home_shift_cur_q8 = target_y * 256;
        s_home_shift_y = target_y;
        s_home_shift_prev_y = target_y;
        botbod_disp_set_home_compose_shift(target_y);
        if (changed) {
            sync_home_canvas_pos_locked();
            s_comp_home_force_full = true;
        }
        return;
    }
    int32_t target_q8 = target_y * 256;
    if (s_home_shift_target_y == target_y && s_home_shift_cur_q8 == target_q8 && !s_home_shift_animating) {
        return;
    }
    if (s_home_shift_target_y == target_y && s_home_shift_animating) {
        return;
    }
    s_home_shift_start_q8 = s_home_shift_cur_q8;
    s_home_shift_target_y = target_y;
    s_home_shift_start_ms = now_ms;
    s_home_shift_dur_ms = dur_ms;
    s_home_shift_animating = true;
}

static void set_home_avatar_mini_target_locked(uint16_t target_scale_q8, int32_t target_cy,
                                               uint32_t dur_ms, uint64_t now_ms) {
    if (target_scale_q8 < 64u) target_scale_q8 = 64u;
    if (target_scale_q8 > 256u) target_scale_q8 = 256u;
    if (dur_ms == 0u) {
        bool changed = (s_avatar_mini_scale_q8 != target_scale_q8 ||
                        s_avatar_mini_prev_scale_q8 != target_scale_q8 ||
                        s_avatar_mini_cy != target_cy ||
                        s_avatar_mini_animating);
        s_avatar_mini_animating = false;
        s_avatar_mini_scale_q8 = target_scale_q8;
        s_avatar_mini_prev_scale_q8 = target_scale_q8;
        s_avatar_mini_start_scale_q8 = target_scale_q8;
        s_avatar_mini_target_scale_q8 = target_scale_q8;
        s_avatar_mini_cy = target_cy;
        s_avatar_mini_start_cy = target_cy;
        s_avatar_mini_target_cy = target_cy;
        botbod_disp_set_home_avatar_mini(target_scale_q8, target_cy);
        if (changed) {
            s_comp_home_force_full = true;
        }
        return;
    }
    if (s_avatar_mini_target_scale_q8 == target_scale_q8 &&
        s_avatar_mini_target_cy == target_cy &&
        ((s_avatar_mini_scale_q8 == target_scale_q8 && s_avatar_mini_cy == target_cy && !s_avatar_mini_animating) ||
         s_avatar_mini_animating)) {
        return;
    }
    s_avatar_mini_start_scale_q8 = s_avatar_mini_scale_q8;
    s_avatar_mini_target_scale_q8 = target_scale_q8;
    s_avatar_mini_start_cy = s_avatar_mini_cy;
    s_avatar_mini_target_cy = target_cy;
    s_avatar_mini_start_ms = now_ms;
    s_avatar_mini_dur_ms = dur_ms;
    s_avatar_mini_animating = true;
}

static void start_sub_anim_locked(uint8_t target_opa, int32_t target_dy,
                                  uint32_t dur_ms, uint64_t now_ms) {
    s_sub_start_opa = s_sub_opa;
    s_sub_target_opa = target_opa;
    s_sub_start_dy = s_sub_dy;
    s_sub_target_dy = target_dy;
    s_sub_anim_start_ms = now_ms;
    s_sub_anim_dur_ms = (dur_ms > 0u) ? dur_ms : 1u;
    s_sub_opa_last_ms = now_ms;
    s_sub_opa_dirty = true;
}

static void apply_reply_page_visual_locked(uint8_t page_idx, uint64_t now_ms);

static void finish_hide_reply_card_locked(void) {
    s_sub_hiding = false;
    s_sub_opa = 0u;
    s_sub_start_opa = 0u;
    s_sub_target_opa = 0u;
    s_sub_dy = 0;
    s_sub_prev_dy = 0;
    s_sub_start_dy = 0;
    s_sub_target_dy = 0;
    s_sub_opa_dirty = false;
    s_chrome_opa = 0u;
    s_chrome_target_opa = 0u;
    s_sub_render_card_mode = false;
    s_reply_chrome_dirty = false;
    s_reply_raw_text[0] = '\0';
    s_reply_page_count = 0u;
    s_reply_page_idx = 0u;
    s_reply_page_enter_ms = 0;
    s_reply_pending_page = -1;
    s_reply_manual_hold = false;
    botbod_disp_set_home_sub_opa(0u);
    botbod_disp_set_home_sub_dy(0);
    botbod_disp_set_home_reply_chrome(false, 0u);
    botbod_disp_set_home_reply_chrome_opa(0u);
    botbod_disp_set_home_reply_pages(0u, 1u);
    if (s_subtitle_bar) {
        lv_obj_add_flag(s_subtitle_bar, LV_OBJ_FLAG_HIDDEN);
        lv_obj_set_style_opa(s_subtitle_bar, LV_OPA_COVER, 0);
    }
    if (s_subtitle_label) lv_label_set_text(s_subtitle_label, "");
    if (s_reply_top_chrome) {
        lv_obj_add_flag(s_reply_top_chrome, LV_OBJ_FLAG_HIDDEN);
        lv_obj_set_style_opa(s_reply_top_chrome, LV_OPA_COVER, 0);
    }
    ui_comp_release_sub_buf();
    s_comp_home_force_full = true;
    if (s_tile_home) {
        lv_obj_invalidate(s_tile_home);
        kick_refresh_now();
    }
}

/* 主页构图位移 + 底部精灵微缩托底 + 回复气泡三次缓动上浮/页间柔切 + 顶部呼吸柔光晕步进器 */
static bool step_home_compose_anim_locked(uint64_t now_ms) {
    bool changed = false;

    /* 1. 精灵构图垂直偏移平滑三次缓出（常态/思考态保持 0） */
    if (s_home_shift_animating) {
        uint64_t elapsed = (now_ms >= s_home_shift_start_ms) ? (now_ms - s_home_shift_start_ms) : 0ULL;
        int32_t target_q8 = s_home_shift_target_y * 256;
        int32_t next_q8 = target_q8;
        if (s_home_shift_dur_ms > 0u && elapsed < (uint64_t)s_home_shift_dur_ms) {
            uint32_t t_q10 = (uint32_t)((elapsed * 1024ULL) / (uint64_t)s_home_shift_dur_ms);
            if (t_q10 > 1024u) t_q10 = 1024u;
            uint32_t inv = 1024u - t_q10;
            uint32_t inv2 = (inv * inv) >> 10;
            uint32_t inv3 = (inv2 * inv) >> 10;
            uint32_t ease_q10 = 1024u - inv3;
            int32_t delta_q8 = target_q8 - s_home_shift_start_q8;
            next_q8 = s_home_shift_start_q8 + (int32_t)(((int64_t)delta_q8 * (int64_t)ease_q10) >> 10);
        } else {
            s_home_shift_animating = false;
            next_q8 = target_q8;
        }
        s_home_shift_cur_q8 = next_q8;
        int32_t next_px = ui_round_q8_to_px(next_q8);
        if (next_px != s_home_shift_y) {
            s_home_shift_y = next_px;
            botbod_disp_set_home_compose_shift(s_home_shift_y);
#ifndef ESP_PLATFORM
            sync_home_canvas_pos_locked();
#else
            if (!s_home_shift_animating) {
                sync_home_canvas_pos_locked();
            }
#endif
            changed = true;
        } else if (!s_home_shift_animating) {
#ifdef ESP_PLATFORM
            sync_home_canvas_pos_locked();
#endif
        }
    }

    /* 2. 双向错峰防撞：回复卡淡入前等待右上角声波 85ms 速退清零，期间顺延起点保持完整 280ms 缓动 */
    uint64_t dt_ms = (s_sub_opa_last_ms > 0 && now_ms > s_sub_opa_last_ms)
                         ? (now_ms - s_sub_opa_last_ms)
                         : 16ULL;
    if (dt_ms > 64ULL) dt_ms = 64ULL;
    s_sub_opa_last_ms = now_ms;

    bool wait_arc_clear = (s_reply_card_mode && !s_sub_hiding &&
                           s_sub_target_opa > 0u && s_sub_opa == 0u &&
                           s_voice_arc_opa > 0u);
    if (wait_arc_clear) {
        s_sub_anim_start_ms = now_ms;
        if (s_avatar_mini_animating && s_avatar_mini_target_scale_q8 < 256u) {
            s_avatar_mini_start_ms = now_ms;
        }
    }

    /* 3. 底部小精灵平滑微缩托底三次缓出（280ms 入场微缩至 44% 立于底部，260ms 退场丝滑放大归位） */
    if (!wait_arc_clear && s_avatar_mini_animating) {
        uint64_t elapsed = (now_ms >= s_avatar_mini_start_ms) ? (now_ms - s_avatar_mini_start_ms) : 0ULL;
        uint16_t next_scale = s_avatar_mini_target_scale_q8;
        int32_t next_cy = s_avatar_mini_target_cy;
        if (s_avatar_mini_dur_ms > 0u && elapsed < (uint64_t)s_avatar_mini_dur_ms) {
            uint32_t t_q10 = (uint32_t)((elapsed * 1024ULL) / (uint64_t)s_avatar_mini_dur_ms);
            if (t_q10 > 1024u) t_q10 = 1024u;
            uint32_t inv = 1024u - t_q10;
            uint32_t inv2 = (inv * inv) >> 10;
            uint32_t inv3 = (inv2 * inv) >> 10;
            uint32_t ease_q10 = 1024u - inv3;
            int32_t d_scale = (int32_t)s_avatar_mini_target_scale_q8 - (int32_t)s_avatar_mini_start_scale_q8;
            int32_t d_cy = s_avatar_mini_target_cy - s_avatar_mini_start_cy;
            next_scale = (uint16_t)((int32_t)s_avatar_mini_start_scale_q8 +
                                    (int32_t)(((int64_t)d_scale * (int64_t)ease_q10) >> 10));
            next_cy = s_avatar_mini_start_cy +
                      (int32_t)(((int64_t)d_cy * (int64_t)ease_q10) >> 10);
        } else {
            s_avatar_mini_animating = false;
        }
        if (next_scale != s_avatar_mini_scale_q8 || next_cy != s_avatar_mini_cy) {
            s_avatar_mini_scale_q8 = next_scale;
            s_avatar_mini_cy = next_cy;
            botbod_disp_set_home_avatar_mini(s_avatar_mini_scale_q8, s_avatar_mini_cy);
            s_comp_home_force_full = true;
            changed = true;
        }
    }

    /* 4. 字幕/回复气泡三次缓出淡入上浮、退场上收与多页间柔切（100ms 轻淡出 + 切页 + 160ms 轻淡入） */
    if (!wait_arc_clear && (s_sub_opa != s_sub_target_opa || s_sub_dy != s_sub_target_dy)) {
        uint64_t elapsed = (now_ms >= s_sub_anim_start_ms) ? (now_ms - s_sub_anim_start_ms) : 0ULL;
        uint32_t dur = s_sub_anim_dur_ms ? s_sub_anim_dur_ms : 220u;
        uint8_t next_opa = s_sub_target_opa;
        int32_t next_dy = s_sub_target_dy;
        if (elapsed < (uint64_t)dur) {
            uint32_t t_q10 = (uint32_t)((elapsed * 1024ULL) / (uint64_t)dur);
            if (t_q10 > 1024u) t_q10 = 1024u;
            uint32_t inv = 1024u - t_q10;
            uint32_t inv2 = (inv * inv) >> 10;
            uint32_t inv3 = (inv2 * inv) >> 10;
            uint32_t ease_q10 = 1024u - inv3;
            int32_t d_opa = (int32_t)s_sub_target_opa - (int32_t)s_sub_start_opa;
            int32_t d_dy = s_sub_target_dy - s_sub_start_dy;
            int32_t cur_opa = (int32_t)s_sub_start_opa +
                              (int32_t)(((int64_t)d_opa * (int64_t)ease_q10) >> 10);
            if (cur_opa < 0) cur_opa = 0;
            if (cur_opa > 255) cur_opa = 255;
            next_opa = (uint8_t)cur_opa;
            next_dy = s_sub_start_dy + (int32_t)(((int64_t)d_dy * (int64_t)ease_q10) >> 10);
        }
        if (next_opa != s_sub_opa || next_dy != s_sub_dy) {
            s_sub_opa = next_opa;
            s_sub_dy = next_dy;
            botbod_disp_set_home_sub_opa(s_sub_opa);
            botbod_disp_set_home_sub_dy(s_sub_render_card_mode ? s_sub_dy : 0);
#ifndef ESP_PLATFORM
            if (s_subtitle_bar && !lv_obj_has_flag(s_subtitle_bar, LV_OBJ_FLAG_HIDDEN)) {
                lv_obj_set_style_opa(s_subtitle_bar, s_sub_opa, 0);
                if (s_sub_render_card_mode) {
                    lv_obj_align(s_subtitle_bar, LV_ALIGN_TOP_MID, 0, s_reply_card_base_y + s_sub_dy);
                }
            }
#endif
            s_sub_opa_dirty = true;
            changed = true;
        }
    }

    /* 4B. 多页柔切中点：旧页淡到波谷瞬间切换新页文字并开启 160ms 轻柔上浮淡入，小精灵与顶光纹丝不动 */
    if (!wait_arc_clear && s_reply_card_mode && !s_sub_hiding &&
        s_reply_pending_page >= 0 && s_sub_opa <= s_sub_target_opa + 2u) {
        uint8_t dst_pg = (uint8_t)s_reply_pending_page;
        s_reply_pending_page = -1;
        if (dst_pg < s_reply_page_count) {
            apply_reply_page_visual_locked(dst_pg, now_ms);
            s_sub_dy = 8;
            botbod_disp_set_home_sub_dy(s_sub_dy);
            start_sub_anim_locked(255u, 0, 160u, now_ms);
#ifndef ESP_PLATFORM
            if (s_subtitle_bar) {
                lv_obj_align(s_subtitle_bar, LV_ALIGN_TOP_MID, 0, s_reply_card_base_y + s_sub_dy);
            }
#endif
            changed = true;
        }
    }

    /* 5. 顶部弧形呼吸柔光晕与分页点平滑淡入（240ms）/淡出（180ms） */
    if (!wait_arc_clear && s_chrome_opa != s_chrome_target_opa) {
        uint32_t dur = (s_chrome_target_opa > s_chrome_opa) ? 240u : 180u;
        int32_t step = (int32_t)((dt_ms * 255ULL + (dur / 2u)) / (uint64_t)dur);
        if (step < 1) step = 1;
        int32_t next_opa = (s_chrome_target_opa > s_chrome_opa)
                               ? ((int32_t)s_chrome_opa + step)
                               : ((int32_t)s_chrome_opa - step);
        if (s_chrome_target_opa > s_chrome_opa && next_opa > (int32_t)s_chrome_target_opa) {
            next_opa = (int32_t)s_chrome_target_opa;
        } else if (s_chrome_target_opa < s_chrome_opa && next_opa < (int32_t)s_chrome_target_opa) {
            next_opa = (int32_t)s_chrome_target_opa;
        }
        s_chrome_opa = (uint8_t)next_opa;
        botbod_disp_set_home_reply_chrome_opa(s_chrome_opa);
        if (s_chrome_opa == 0u && s_chrome_target_opa == 0u) {
            botbod_disp_set_home_reply_chrome(false, 0u);
            if (s_reply_top_chrome) {
                lv_obj_add_flag(s_reply_top_chrome, LV_OBJ_FLAG_HIDDEN);
            }
        }
        s_reply_chrome_dirty = true;
        changed = true;
    }

    if (s_sub_hiding && s_sub_opa == 0u && s_chrome_opa == 0u) {
        finish_hide_reply_card_locked();
        changed = true;
    }
    return changed;
}

/* 清除回复卡/思考短词逻辑与视图并立即恢复原大精灵（专供高危审批弹入背景快照防缩略残留） */
static void clear_reply_card_keep_shift_locked(void) {
    uint64_t now_ms = (uint64_t)(esp_timer_get_time() / 1000LL);
    s_sub_auto_hide_ms = 0;
    s_reply_card_mode = false;
    s_thinking_auto_shown = false;
    s_thinking_wait_start_ms = 0;
    s_reply_audio_env = 0.0f;
    s_reply_audio_last_q8 = 0u;
    set_home_avatar_mini_target_locked(256u, UI_AVATAR_FULL_CY, 0u, now_ms);
    finish_hide_reply_card_locked();
}

static void hide_reply_card_ex_locked(bool immediate) {
    s_sub_auto_hide_ms = 0;
    s_reply_card_mode = false;
    s_thinking_auto_shown = false;
    s_thinking_wait_start_ms = 0;
    s_reply_audio_env = 0.0f;
    s_reply_audio_last_q8 = 0u;
    s_reply_pending_page = -1;
    s_reply_manual_hold = false;
    uint64_t now_ms = (uint64_t)(esp_timer_get_time() / 1000LL);
    if (immediate) {
        set_home_shift_target_locked(0, 0u, now_ms);
        set_home_avatar_mini_target_locked(256u, UI_AVATAR_FULL_CY, 0u, now_ms);
        finish_hide_reply_card_locked();
        return;
    }
    set_home_shift_target_locked(0, 260u, now_ms);
    bool fast_yield_to_arc = s_sub_render_card_mode &&
                             (s_voice_arc_target_mode != BOTBOD_VOICE_ARC_MODE_NONE);
    set_home_avatar_mini_target_locked(256u, UI_AVATAR_FULL_CY, fast_yield_to_arc ? 220u : 260u, now_ms);
    bool bar_vis = (s_subtitle_bar && !lv_obj_has_flag(s_subtitle_bar, LV_OBJ_FLAG_HIDDEN) && s_sub_opa > 0u);
    bool chr_vis = (s_chrome_opa > 0u || (s_reply_top_chrome && !lv_obj_has_flag(s_reply_top_chrome, LV_OBJ_FLAG_HIDDEN)));
    if (bar_vis || chr_vis) {
        s_chrome_target_opa = 0u;
        s_sub_hiding = true;
        start_sub_anim_locked(0u, s_sub_render_card_mode ? -10 : 0,
                              fast_yield_to_arc ? 100u : 200u, now_ms);
        kick_refresh_now();
    } else {
        finish_hide_reply_card_locked();
    }
}

static void hide_reply_card_locked(void) {
    hide_reply_card_ex_locked(false);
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
    stop_hw_transition_locked(false);
    if (s_active_overlay_view != UI_VIEW_NONE || s_overlay_closing_view != UI_VIEW_NONE) {
        close_overlay_view_ex_locked(false);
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
    if (s_proactive_pill_shown && atomic_load(&s_on_home_page)) {
        botbod_proactive_notice_t cur;
        bool has_notice = botbod_ui_menu_get_proactive_notice(&cur);
        botbod_ui_menu_clear_proactive_badge();
        s_proactive_pill_shown = false;
        if (s_top_pill) {
            lv_obj_add_flag(s_top_pill, LV_OBJ_FLAG_HIDDEN);
        }
        s_comp_home_force_full = true;
        if (has_notice) {
            /* 用户在圆屏点按待阅胶囊即主动向中枢回传用户已阅确认，闭环 user_ack */
            ESP_LOGI(TAG, "用户点击圆屏待阅胶囊，回传已阅确认 notice=%s", cur.notice_id);
            botbod_net_send_proactive_notice_ack(
                &cur, ui_is_en() ? "Read on screen" : "已在圆屏查看");
        }
        if (has_notice && (cur.title[0] != '\0' || cur.summary[0] != '\0')) {
            char detail[BOTBOD_TITLE_MAX + BOTBOD_SUMMARY_MAX + 8];
            if (cur.title[0] != '\0' && cur.summary[0] != '\0') {
                snprintf(detail, sizeof(detail), "%s\n%s", cur.title, cur.summary);
            } else {
                (void)botbod_utf8_copy(detail, sizeof(detail),
                                       cur.summary[0] ? cur.summary : cur.title);
            }
            botbod_utf8_trim_tail_inplace(detail, sizeof(detail));
            s_thinking_auto_shown = false;
            s_reply_manual_hold = true;
            apply_home_subtitle_presentation_locked(detail, true);
            uint64_t now_ms = (uint64_t)(esp_timer_get_time() / 1000LL);
            s_sub_auto_hide_ms = now_ms + 12000ULL;
        }
        kick_refresh_now();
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
    botbod_ui_show_toast(bb_tr(on ? BB_STR_TOAST_SPEAKER_ON : BB_STR_TOAST_SPEAKER_OFF));
}

static void on_mic_mute_toggled_cb(lv_event_t *e) {
    if (s_syncing_widgets) return;
    botbod_app_poke_activity();
    lv_obj_t *sw = lv_event_get_target(e);
    bool muted = lv_obj_has_state(sw, LV_STATE_CHECKED);
    s_comp_snap_settings_dirty = true;
    botbod_app_apply_setting_mic_muted(muted);
    botbod_ui_show_toast(bb_tr(muted ? BB_STR_TOAST_MIC_MUTED : BB_STR_TOAST_MIC_UNMUTED));
}

static void on_dnd_toggled_cb(lv_event_t *e) {
    if (s_syncing_widgets) return;
    botbod_app_poke_activity();
    lv_obj_t *sw = lv_event_get_target(e);
    bool on = lv_obj_has_state(sw, LV_STATE_CHECKED);
    s_comp_snap_settings_dirty = true;
    botbod_app_apply_setting_dnd(on);
    botbod_ui_show_toast(bb_tr(on ? BB_STR_TOAST_DND_ON : BB_STR_TOAST_DND_OFF));
}

static void on_demo_toggled_cb(lv_event_t *e) {
    if (s_syncing_widgets) return;
    botbod_app_poke_activity();
    lv_obj_t *sw = lv_event_get_target(e);
    bool on = lv_obj_has_state(sw, LV_STATE_CHECKED);
    s_comp_snap_settings_dirty = true;
    botbod_avatar_set_demo_mode(on);
    botbod_ui_show_toast(bb_tr(on ? BB_STR_TOAST_DEMO_ON : BB_STR_TOAST_DEMO_OFF));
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

    /* 3. 四枚空心胶囊开关开启态主色 */
    lv_obj_t *sws[4] = {s_sw_speaker, s_sw_mic_mute, s_sw_dnd, s_sw_demo};
    for (int i = 0; i < 4; ++i) {
        if (!sws[i]) continue;
        lv_obj_set_style_bg_color(sws[i], lv_color_hex(accent), LV_PART_MAIN | LV_STATE_CHECKED);
        lv_obj_set_style_border_color(sws[i], lv_color_hex(accent), LV_PART_MAIN | LV_STATE_CHECKED);
    }

    /* 4. 五档屏幕超时、曲面主题色滚轮与当前主题名称副标题实时同步 */
    update_sleep_dots_locked(botbod_app_get_sleep_sec());
    update_theme_wheel_locked();
    if (s_lbl_theme_sub) {
        int ti = (s_theme_idx >= 0 && s_theme_idx < BOTBOD_THEME_COUNT) ? s_theme_idx : 0;
        char tbuf[48];
        snprintf(tbuf, sizeof(tbuf), bb_tr(BB_STR_THEME_COLOR_FMT), bb_tr(k_themes[ti].name_id));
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
    recolor_icon(s_ico_wardrobe, accent);
    recolor_icon(s_ico_wd_custom, accent);
    recolor_icon(s_ico_wd_fx, accent);
    for (size_t wi = 0u; wi < s_wd_outfit_cnt && wi < BOTBOD_WARDROBE_CATALOG_MAX; ++wi) {
        recolor_icon(s_wd_outfit_chks[wi], accent);
    }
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
    snprintf(toast, sizeof(toast), bb_tr(BB_STR_TOAST_THEME_FMT), bb_tr(k_themes[idx].name_id));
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
        botbod_ui_show_toast(bb_tr(BB_STR_TOAST_AVATAR_BOD3D));
    } else if (strcmp(next_pack, "botbod-pixel") == 0) {
        botbod_ui_show_toast(bb_tr(BB_STR_TOAST_AVATAR_PIXEL));
    } else if (bbdv_id && strcmp(bbdv_id, "jolly-sprite") == 0) {
        botbod_ui_show_toast(bb_tr(BB_STR_TOAST_AVATAR_JOLLY));
    } else if (bbdv_id && strcmp(bbdv_id, "mochi-plush") == 0) {
        botbod_ui_show_toast(bb_tr(BB_STR_TOAST_AVATAR_MOCHI));
    } else if (bbdv_id && strcmp(bbdv_id, "lumi-axolotl") == 0) {
        botbod_ui_show_toast(bb_tr(BB_STR_TOAST_AVATAR_LUMI));
    } else if (bbdv_id && strcmp(bbdv_id, "starling-fluff") == 0) {
        botbod_ui_show_toast(bb_tr(BB_STR_TOAST_AVATAR_STARLING_60));
    } else if (bbdv_id && bbdv_id[0] != '\0' && strcmp(bbdv_id, "bod-capsule-3d") != 0) {
        char safe_id[18];
        char toast[64];
        ui_sanitize_display_text(safe_id, sizeof(safe_id), bbdv_id, false, false);
        snprintf(toast, sizeof(toast), bb_tr(BB_STR_TOAST_AVATAR_CUSTOM_FMT), safe_id);
        botbod_utf8_trim_tail_inplace(toast, sizeof(toast));
        botbod_ui_show_toast(toast);
    } else {
        botbod_ui_show_toast(bb_tr(BB_STR_TOAST_AVATAR_STARLING_HD));
    }
}

static void on_lang_toggle_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    botbod_lang_t next = botbod_i18n_next_lang(botbod_i18n_get_lang());
    const char *next_lang = botbod_i18n_get_code(next);
    s_comp_snap_settings_dirty = true;
    s_comp_snap_bots_dirty = true;
    botbod_app_apply_setting_lang(next_lang);
    botbod_ui_show_toast(bb_tr_lang(BB_STR_LANG_SWITCHED_TOAST, next));
}

static void on_qspi_toggle_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    if (botbod_disp_get_qspi_mhz() >= 80u) {
        botbod_ui_show_toast(bb_tr(BB_STR_TOAST_QSPI_REVERTING));
        botbod_disp_revert_40mhz();
    } else {
        botbod_ui_show_toast(bb_tr(BB_STR_TOAST_QSPI_TRYING_80));
        botbod_disp_request_trial_80mhz();
    }
}

static void on_trial_keep_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    if (botbod_disp_confirm_80mhz()) {
        s_trial_deadline_ms = 0;
        animate_modal_pop_out(s_trial_overlay, s_trial_card, false);
        botbod_ui_menu_sync_settings();
        botbod_ui_show_toast(bb_tr(BB_STR_TOAST_QSPI_SAVED_80));
    }
}

static void on_trial_revert_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    if (s_trial_reverted) return;
    s_trial_reverted = true;
    animate_modal_pop_out(s_trial_overlay, s_trial_card, false);
    botbod_ui_show_toast(bb_tr(BB_STR_TOAST_QSPI_REVERTING));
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

static void open_slide_confirm_ex_locked(bool is_reset, bool animated);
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
        /* 按下瞬间锁定当前展示卡片的审批编号与版本，松手时只允许作用于同一张卡 */
        snprintf(s_press_approval_id, sizeof(s_press_approval_id), "%s", s_seen_approval_id);
        s_press_approval_ver = s_seen_approval_ver;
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
    if (!botbod_net_is_ws_connected()) {
        botbod_ui_show_toast(bb_tr(BB_STR_TOAST_APPROVAL_OFFLINE));
        return;
    }
    if (s_press_approval_id[0] == '\0' || s_press_approval_ver == 0u ||
        strcmp(s_press_approval_id, s_seen_approval_id) != 0 ||
        s_press_approval_ver != s_seen_approval_ver) {
        return;
    }
    int opt_idx = (int)(intptr_t)lv_event_get_user_data(e);
    uint64_t click_ms = (uint64_t)(esp_timer_get_time() / 1000LL);
    memset(s_ui_touch_decided, 0, sizeof(*s_ui_touch_decided));
    if (botbod_ui_begin_submit_bound(s_press_approval_id, s_press_approval_ver,
                                     opt_idx, click_ms, s_ui_touch_decided)) {
        ESP_LOGI(TAG, "圆屏触摸提交高危审批等待中枢确认 option=%d (%s, ver=%u)",
                 opt_idx, s_ui_touch_decided->approval_id,
                 (unsigned)s_ui_touch_decided->card_version);
        botbod_net_send_approval_choice(s_ui_touch_decided, opt_idx, false, true);
        botbod_ui_show_toast(bb_tr(BB_STR_TOAST_APPROVAL_SUBMITTING));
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

static bool is_cjk_pause_punct(uint32_t cp) {
    switch (cp) {
        case 0x3002u: /* 。 */
        case 0xFF0Cu: /* ， */
        case 0xFF01u: /* ！ */
        case 0xFF1Fu: /* ？ */
        case 0xFF1Bu: /* ； */
        case 0xFF1Au: /* ： */
        case 0x3001u: /* 、 */
        case ',':
        case ';':
        case '!':
        case '?':
            return true;
        default:
            return false;
    }
}

static bool is_cjk_char(uint32_t cp) {
    return (cp >= 0x4E00u && cp <= 0x9FFFu) ||
           (cp >= 0x3400u && cp <= 0x4DBFu) ||
           (cp >= 0xF900u && cp <= 0xFAFFu);
}

static int32_t measure_text_line_w_ex(const char *s, size_t len, const lv_font_t *font,
                                      int32_t letter_space) {
    if (!s || len == 0u || !font) return 0;
    int32_t w = 0;
    size_t i = 0u;
    bool first = true;
    while (i < len) {
        size_t cb = 0u;
        uint32_t cp = utf8_decode_one(s + i, &cb);
        if (cb == 0u || i + cb > len) break;
        uint32_t next_cp = (i + cb < len) ? utf8_decode_one(s + i + cb, NULL) : 0u;
        if (!first) w += letter_space;
        w += (int32_t)lv_font_get_glyph_width(font, cp, next_cp);
        first = false;
        i += cb;
    }
    return w;
}

/* 增强版中文语义优先 + 两行均衡 + 标点/空格防孤尾 + 避头标点 + 英文防破词智能折行重排（支持字距与长文分页） */
static void format_cjk_kinsoku_wrap_ex(const char *src, const lv_font_t *font,
                                       int32_t max_w, int32_t letter_space,
                                       char *out, size_t cap) {
    if (!out || cap == 0u) return;
    out[0] = '\0';
    if (!src || src[0] == '\0') return;

    char clean[640];
    size_t total = ui_sanitize_display_text(clean, sizeof(clean), src, true, true);
    if (total == 0u) {
        out[0] = '\0';
        return;
    }
    if (!font || max_w <= 24) {
        (void)botbod_utf8_copy(out, cap, clean);
        return;
    }

    lv_text_attributes_t attr;
    lv_text_attributes_init(&attr);
    attr.max_width = max_w;
    attr.letter_space = letter_space;
    attr.line_space = 0;
    attr.text_flags = LV_TEXT_FLAG_NONE;

    size_t out_len = 0u;
    for (size_t pos = 0; pos < total;) {
        /* 统计到下一个显式换行或文末的本自然段边界 */
        size_t para_end = pos;
        while (para_end < total && clean[para_end] != '\n') {
            para_end++;
        }

        uint32_t step = lv_text_get_next_line(clean + pos, (uint32_t)(total - pos), font, NULL, &attr);
        if (step == 0u) break;
        size_t line_end = pos + (size_t)step;
        size_t cut_end = line_end;
        bool forced_break = false;

        if (line_end < para_end) {
            /* 0. 短段两行均衡断行：若本自然段刚好拆成 2 行且尾行显著偏短（如 13 字 + 2 字“醒我”），
             *    将断行目标精准收敛至总宽的一半，优先停在停顿标点或中英/空格自然边界，避免行尾劈词。 */
            size_t rem_para = para_end - line_end;
            uint32_t next_step = lv_text_get_next_line(clean + line_end, (uint32_t)rem_para, font, NULL, &attr);
            size_t line1_chars = count_non_punct_chars(clean + pos, line_end - pos);
            size_t line2_chars = count_non_punct_chars(clean + line_end, rem_para);
            if (next_step == rem_para && line1_chars >= 7u && line2_chars >= 1u && line2_chars <= 5u) {
                int32_t full_w = measure_text_line_w_ex(clean + pos, para_end - pos, font, letter_space);
                int32_t target_w = (full_w + 1) / 2;
                if (target_w > max_w) target_w = max_w;
                size_t best_cut = 0u;
                int32_t best_score = 1000000;
                int32_t acc_w = 0;
                size_t cur = pos;
                bool first_g = true;
                while (cur < line_end) {
                    size_t cb = 0u;
                    uint32_t cp = utf8_decode_one(clean + cur, &cb);
                    if (cb == 0u || cur + cb > line_end) break;
                    size_t nxt = cur + cb;
                    uint32_t nxt_cp = (nxt < para_end) ? utf8_decode_one(clean + nxt, NULL) : 0u;
                    if (!first_g) acc_w += letter_space;
                    acc_w += (int32_t)lv_font_get_glyph_width(font, cp, nxt_cp);
                    first_g = false;
                    cur = nxt;
                    if (cur <= pos || cur >= para_end) continue;
                    /* 禁止在避头标点前或英文单词内部断行 */
                    if (is_cjk_no_line_start(nxt_cp)) continue;
                    if (is_ascii_word_char(cp) && is_ascii_word_char(nxt_cp)) continue;
                    int32_t right_w = full_w - acc_w;
                    if (acc_w > max_w || right_w > max_w) continue;
                    int32_t diff = acc_w > target_w ? (acc_w - target_w) : (target_w - acc_w);
                    /* 停顿标点后大幅加分、空格或中英边界适度加分、避免“的/在/把”悬在行尾 */
                    if (is_cjk_pause_punct(cp)) {
                        diff -= 48;
                    } else if (cp == ' ') {
                        diff -= 20;
                    } else if (is_cjk_char(cp) != is_cjk_char(nxt_cp)) {
                        diff -= 10;
                    } else if (cp == 0x7684u || cp == 0x5728u || cp == 0x628Au) {
                        diff += 18;
                    }
                    if (diff < best_score) {
                        best_score = diff;
                        best_cut = cur;
                    }
                }
                if (best_cut > pos && best_cut < line_end) {
                    cut_end = best_cut;
                    forced_break = true;
                }
            }
        }

        if (!forced_break && line_end < total && clean[line_end - 1u] != '\n' && clean[line_end - 1u] != '\r') {
            uint32_t next_cp = utf8_decode_one(clean + line_end, NULL);

            /* 1. 标点后防孤尾字断行：行过 40% 宽处存在停顿标点且其后仅拖 1~3 字（如“验证，所有模”“设置，操作”），
             *    提前在标点后干净断行，彻底杜绝把下一分句短词劈成两半。 */
            {
                int32_t line_w = measure_text_line_w_ex(clean + pos, line_end - pos, font, letter_space);
                int32_t acc_w = 0;
                size_t cur = pos;
                size_t last_punct_end = 0u;
                int32_t last_punct_w = 0;
                size_t last_space_end = 0u;
                int32_t last_space_w = 0;
                bool first_g = true;
                while (cur < line_end) {
                    size_t cb = 0u;
                    uint32_t cp = utf8_decode_one(clean + cur, &cb);
                    if (cb == 0u || cur + cb > line_end) break;
                    uint32_t nxt_cp = (cur + cb < line_end) ? utf8_decode_one(clean + cur + cb, NULL) : 0u;
                    if (!first_g) acc_w += letter_space;
                    acc_w += (int32_t)lv_font_get_glyph_width(font, cp, nxt_cp);
                    first_g = false;
                    cur += cb;
                    if (is_cjk_pause_punct(cp) && cur < line_end) {
                        last_punct_end = cur;
                        last_punct_w = acc_w;
                    } else if (cp == ' ' && cur < line_end) {
                        last_space_end = cur;
                        last_space_w = acc_w;
                    }
                }
                if (last_punct_end > pos) {
                    size_t tail_chars = count_non_punct_chars(clean + last_punct_end, line_end - last_punct_end);
                    /* 若紧跟行尾的下一字符是避头标点（说明一个短语只差 1 字就收尾却被硬劈），放宽至 5 字提前停在前一标点 */
                    uint32_t next_after_end = (line_end < total) ? utf8_decode_one(clean + line_end, NULL) : 0u;
                    bool next_is_stop = is_cjk_no_line_start(next_after_end);
                    size_t max_tail = next_is_stop ? 5u : 4u;
                    int32_t min_pct = (tail_chars >= 4u) ? 45 : 40;
                    if (tail_chars >= 1u && tail_chars <= max_tail && last_punct_w * 100 >= line_w * min_pct) {
                        cut_end = last_punct_end;
                        forced_break = true;
                    }
                }
                /* 1B. 空格后防短汉字孤尾：如“ESP32-S3 QSPI 80 MHz 已完”将“已完”带入下行与“成”汇合 */
                if (!forced_break && last_space_end > pos && last_space_w * 100 >= line_w * 50) {
                    size_t tail_chars = count_non_punct_chars(clean + last_space_end, line_end - last_space_end);
                    uint32_t tail_first = utf8_decode_one(clean + last_space_end, NULL);
                    if (tail_chars >= 1u && tail_chars <= 2u && is_cjk_char(tail_first)) {
                        cut_end = last_space_end;
                        forced_break = true;
                    }
                }
            }

            /* 2. 避头标点保护：下行首为标点时将前一个字符一并带入下行 */
            if (!forced_break && is_cjk_no_line_start(next_cp)) {
                size_t cur = pos;
                size_t last_start = pos;
                uint32_t last_cp = 0u;
                while (cur < line_end) {
                    size_t cb = 0u;
                    uint32_t cp = utf8_decode_one(clean + cur, &cb);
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
            /* 3. 英文词/数字串防腰斩：行尾与下行首同属 ASCII 词字符时整词回退至上一词边界 */
            else if (!forced_break && is_ascii_word_char(next_cp)) {
                size_t cur = pos;
                size_t last_word_start = pos;
                bool tail_is_word = false;
                while (cur < line_end) {
                    size_t cb = 0u;
                    uint32_t cp = utf8_decode_one(clean + cur, &cb);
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
            /* 4. 末尾孤字防掉行保护：若剩余为最后一行且仅剩 1~2 个字，从本行尾拉 1~2 个汉字平衡 */
            if (!forced_break && line_end < para_end) {
                const char *rem = clean + line_end;
                size_t rem_len = para_end - line_end;
                uint32_t rem_step = lv_text_get_next_line(rem, (uint32_t)rem_len, font, NULL, &attr);
                size_t rem_chars = count_non_punct_chars(rem, rem_len);
                if (rem_step == rem_len && rem_chars == 1u) {
                    size_t cur = pos;
                    size_t prev2 = pos, prev1 = pos;
                    size_t char_n = 0u;
                    while (cur < line_end) {
                        size_t cb = 0u;
                        (void)utf8_decode_one(clean + cur, &cb);
                        if (cb == 0u || cur + cb > line_end) break;
                        prev2 = prev1;
                        prev1 = cur;
                        char_n++;
                        cur += cb;
                    }
                    if (char_n >= 5u && prev2 > pos) {
                        size_t pull_pos = prev2;
                        if (!is_ascii_word_char(utf8_decode_one(clean + pull_pos, NULL)) &&
                            !is_cjk_no_line_start(utf8_decode_one(clean + pull_pos, NULL))) {
                            cut_end = pull_pos;
                            forced_break = true;
                        } else if (prev1 > pos &&
                                   !is_ascii_word_char(utf8_decode_one(clean + prev1, NULL)) &&
                                   !is_cjk_no_line_start(utf8_decode_one(clean + prev1, NULL))) {
                            cut_end = prev1;
                            forced_break = true;
                        }
                    }
                }
            }
        }

        size_t copy_end = cut_end;
        bool had_explicit_nl = false;
        while (copy_end > pos && (clean[copy_end - 1u] == '\n' || clean[copy_end - 1u] == '\r')) {
            if (clean[copy_end - 1u] == '\n') had_explicit_nl = true;
            copy_end--;
        }
        /* 自动折行后去掉行尾半角空格，使居中文本绝对水平对称 */
        if (!had_explicit_nl && cut_end < total) {
            while (copy_end > pos && clean[copy_end - 1u] == ' ') {
                copy_end--;
            }
        }

        size_t seg_len = copy_end - pos;
        size_t avail = (cap > out_len + 1u) ? (cap - 1u - out_len) : 0u;
        bool clipped = false;
        if (seg_len > avail) {
            size_t safe_len = 0u;
            while (safe_len < avail) {
                size_t cb = 0u;
                (void)utf8_decode_one(clean + pos + safe_len, &cb);
                if (cb == 0u || safe_len + cb > avail) break;
                safe_len += cb;
            }
            seg_len = safe_len;
            clipped = true;
        }
        if (seg_len > 0u) {
            memcpy(out + out_len, clean + pos, seg_len);
            out_len += seg_len;
        }
        if (clipped) break;

        /* 每一行均显式输出换行符，锁定与控件内宽一致的断行结果，避免 LVGL 二次吞字造成劈词 */
        if (cut_end < total && (seg_len > 0u || had_explicit_nl)) {
            if (out_len + 1u < cap) {
                out[out_len++] = '\n';
            } else {
                break;
            }
        }
        if (cut_end <= pos) break;
        pos = cut_end;
        if (!had_explicit_nl) {
            while (pos < total && clean[pos] == ' ') {
                pos++;
            }
        }
    }
    out[out_len] = '\0';
}

static void format_cjk_kinsoku_wrap(const char *src, const lv_font_t *font,
                                    int32_t max_w, char *out, size_t cap) {
    format_cjk_kinsoku_wrap_ex(src, font, max_w, 0, out, cap);
}

/* 判断一行结尾是否为句末强停顿标点，用于在均衡拆页时优先保留完整语义句 */
static bool line_ends_with_sentence_stop(const char *s, size_t len) {
    if (!s || len == 0u) return false;
    size_t i = 0u;
    uint32_t last_cp = 0u;
    while (i < len) {
        size_t cb = 0u;
        uint32_t cp = utf8_decode_one(s + i, &cb);
        if (cb == 0u || i + cb > len) break;
        if (cp != ' ' && cp != '\t' && cp != '\r' && cp != '\n') {
            last_cp = cp;
        }
        i += cb;
    }
    return last_cp == 0x3002u || last_cp == 0xFF01u || last_cp == 0xFF1Fu ||
           last_cp == '.' || last_cp == '!' || last_cp == '?';
}

/* 按页面非空字符语速估算自然朗读停留时长（2.4s..6.5s） */
static uint16_t estimate_reply_page_ms(const char *page_txt) {
    if (!page_txt || page_txt[0] == '\0') return 2600u;
    uint32_t ms = 900u;
    size_t i = 0u;
    while (page_txt[i] != '\0') {
        size_t cb = 0u;
        uint32_t cp = utf8_decode_one(page_txt + i, &cb);
        if (cb == 0u) break;
        if (is_cjk_char(cp)) {
            ms += 220u;
        } else if (cp > 0x20u) {
            ms += 68u;
        }
        i += cb;
    }
    if (ms < 2400u) ms = 2400u;
    if (ms > 6500u) ms = 6500u;
    return (uint16_t)ms;
}

/* 统计换行文本的行数 */
static size_t count_wrapped_lines(const char *wrapped) {
    if (!wrapped || wrapped[0] == '\0') return 0u;
    size_t lines = 1u;
    for (const char *p = wrapped; *p != '\0'; ++p) {
        if (*p == '\n') lines++;
    }
    return lines;
}

/* 查找 clean_text[pos..] 中下一处完整句尾（支持中文句号与英文非小数句点）的字节结束位置 */
static size_t find_next_sentence_end(const char *s, size_t pos, size_t total_len) {
    size_t i = pos;
    while (i < total_len) {
        size_t cb = 0u;
        uint32_t cp = utf8_decode_one(s + i, &cb);
        if (cb == 0u) break;
        size_t next = i + cb;
        bool is_cjk_stop = (cp == 0x3002u || cp == 0xFF01u || cp == 0xFF1Fu);
        bool is_en_stop = false;
        if (cp == '.' || cp == '!' || cp == '?') {
            bool prev_digit = (i > pos && s[i - 1u] >= '0' && s[i - 1u] <= '9');
            bool next_digit = (next < total_len && s[next] >= '0' && s[next] <= '9');
            bool next_sep = (next >= total_len || s[next] == ' ' || s[next] == '\t' || s[next] == '\n');
            if (!(prev_digit && next_digit) && next_sep) {
                is_en_stop = true;
            }
        }
        if (is_cjk_stop || is_en_stop) {
            /* 吸收紧随句末的右引号/右括号 */
            while (next < total_len) {
                size_t cb2 = 0u;
                uint32_t cp2 = utf8_decode_one(s + next, &cb2);
                if (cb2 == 0u) break;
                if (cp2 == '"' || cp2 == '\'' || cp2 == ')' || cp2 == 0x201Du || cp2 == 0x300Du || cp2 == 0xFF09u) {
                    next += cb2;
                } else {
                    break;
                }
            }
            return next;
        }
        i = next;
    }
    return total_len;
}

/* 中英自然语义均衡分页引擎：优先按完整句边界分页，杜绝句尾拖泥带水、孤行与 ... 截断 */
static void build_reply_pages_locked(const char *clean_text) {
    const int32_t max_w = UI_REPLY_CARD_W - UI_REPLY_CARD_PAD_H * 2 - 2;
    char wrapped[768];
    format_cjk_kinsoku_wrap_ex(clean_text, font_22(), max_w, 1, wrapped, sizeof(wrapped));
    const char *line_ptrs[20];
    size_t line_lens[20];
    size_t line_cnt = 0u;
    const char *p = wrapped;
    while (*p != '\0' && line_cnt < 20u) {
        const char *nl = strchr(p, '\n');
        size_t seg = nl ? (size_t)(nl - p) : strlen(p);
        line_ptrs[line_cnt] = p;
        line_lens[line_cnt] = seg;
        line_cnt++;
        if (!nl) break;
        p = nl + 1;
    }
    if (line_cnt == 0u) {
        s_reply_pages[0][0] = '\0';
        s_reply_page_dur_ms[0] = 2600u;
        s_reply_page_count = 1u;
        return;
    }

    /* 超过 4 行且原文含多句时，优先按完整句边界贪心装页（每页 2..4 行），彻底消除中英文跨页断句 */
    if (line_cnt > 4u && clean_text && clean_text[0] != '\0') {
        size_t total_len = strlen(clean_text);
        size_t s_beg[16];
        size_t s_end[16];
        size_t s_cnt = 0u;
        size_t cursor = 0u;
        while (cursor < total_len && s_cnt < 16u) {
            while (cursor < total_len &&
                   (clean_text[cursor] == ' ' || clean_text[cursor] == '\t' || clean_text[cursor] == '\n')) {
                cursor++;
            }
            if (cursor >= total_len) break;
            size_t end_p = find_next_sentence_end(clean_text, cursor, total_len);
            if (end_p <= cursor) break;
            s_beg[s_cnt] = cursor;
            s_end[s_cnt] = end_p;
            s_cnt++;
            cursor = end_p;
        }
        if (s_cnt >= 2u) {
            char cand_pages[UI_REPLY_MAX_PAGES][280];
            uint8_t cand_cnt = 0u;
            bool sentence_split_ok = true;
            size_t si = 0u;
            while (si < s_cnt && cand_cnt < UI_REPLY_MAX_PAGES) {
                char seg_raw[384];
                char seg_wrap[280];
                char best_wrap[280];
                best_wrap[0] = '\0';
                size_t best_end_si = si;
                size_t raw_len = 0u;
                for (size_t sj = si; sj < s_cnt; ++sj) {
                    size_t slen = s_end[sj] - s_beg[sj];
                    size_t need_sp = (sj > si && ((unsigned char)clean_text[s_beg[sj]]) < 0x80u) ? 1u : 0u;
                    if (raw_len + need_sp + slen >= sizeof(seg_raw)) break;
                    if (need_sp) seg_raw[raw_len++] = ' ';
                    memcpy(seg_raw + raw_len, clean_text + s_beg[sj], slen);
                    raw_len += slen;
                    seg_raw[raw_len] = '\0';
                    format_cjk_kinsoku_wrap_ex(seg_raw, font_22(), max_w, 1, seg_wrap, sizeof(seg_wrap));
                    size_t lnum = count_wrapped_lines(seg_wrap);
                    if (lnum <= 4u) {
                        memcpy(best_wrap, seg_wrap, sizeof(best_wrap));
                        best_wrap[sizeof(best_wrap) - 1u] = '\0';
                        best_end_si = sj + 1u;
                    } else {
                        break;
                    }
                }
                if (best_end_si == si) {
                    /* 单句本身超过 4 行，回退下方均衡行分页逻辑 */
                    sentence_split_ok = false;
                    break;
                }
                memcpy(cand_pages[cand_cnt], best_wrap, sizeof(cand_pages[cand_cnt]));
                cand_pages[cand_cnt][sizeof(cand_pages[cand_cnt]) - 1u] = '\0';
                cand_cnt++;
                si = best_end_si;
            }
            if (sentence_split_ok && si == s_cnt && cand_cnt >= 2u && cand_cnt <= UI_REPLY_MAX_PAGES) {
                for (uint8_t pg = 0u; pg < cand_cnt; ++pg) {
                    memcpy(s_reply_pages[pg], cand_pages[pg], sizeof(s_reply_pages[pg]));
                    s_reply_pages[pg][sizeof(s_reply_pages[pg]) - 1u] = '\0';
                    s_reply_page_dur_ms[pg] = estimate_reply_page_ms(s_reply_pages[pg]);
                }
                s_reply_page_count = cand_cnt;
                return;
            }
        }
    }

    size_t page_end_lines[UI_REPLY_MAX_PAGES];
    uint8_t pages = 0u;
    if (line_cnt <= 4u) {
        page_end_lines[0] = line_cnt;
        pages = 1u;
    } else if (line_cnt <= 8u) {
        /* 5~8 行均衡拆 2 页（如 5->3+2, 6->3+3, 7->4+3, 8->4+4），若边界相邻行恰为完整句尾则优先停在句末 */
        size_t split = (line_cnt + 1u) / 2u;
        if (split < 2u) split = 2u;
        if (split > 4u) split = 4u;
        if (line_cnt == 5u && line_ends_with_sentence_stop(line_ptrs[1], line_lens[1])) {
            split = 2u;
        } else if (line_cnt == 6u && line_ends_with_sentence_stop(line_ptrs[1], line_lens[1]) &&
                   !line_ends_with_sentence_stop(line_ptrs[2], line_lens[2])) {
            split = 2u;
        } else if (line_cnt == 7u && line_ends_with_sentence_stop(line_ptrs[2], line_lens[2]) &&
                   !line_ends_with_sentence_stop(line_ptrs[3], line_lens[3])) {
            split = 3u;
        }
        page_end_lines[0] = split;
        page_end_lines[1] = line_cnt;
        pages = 2u;
    } else {
        size_t cur = 0u;
        while (cur < line_cnt && pages < UI_REPLY_MAX_PAGES) {
            size_t rem_lines = line_cnt - cur;
            uint8_t rem_pages = (uint8_t)(UI_REPLY_MAX_PAGES - pages);
            size_t take;
            if (pages + 1u == UI_REPLY_MAX_PAGES) {
                take = (rem_lines > 4u) ? 4u : rem_lines;
            } else if (rem_lines <= 4u) {
                take = rem_lines;
            } else {
                take = (rem_lines + (size_t)rem_pages - 1u) / (size_t)rem_pages;
                if (take < 3u) take = 3u;
                if (take > 4u) take = 4u;
                if (take == 4u && rem_lines >= 6u &&
                    line_ends_with_sentence_stop(line_ptrs[cur + 2u], line_lens[cur + 2u]) &&
                    !line_ends_with_sentence_stop(line_ptrs[cur + 3u], line_lens[cur + 3u])) {
                    take = 3u;
                }
            }
            cur += take;
            page_end_lines[pages++] = cur;
        }
    }

    size_t start_l = 0u;
    for (uint8_t pg = 0u; pg < pages; ++pg) {
        size_t end_l = page_end_lines[pg];
        char *dst = s_reply_pages[pg];
        size_t cap = sizeof(s_reply_pages[pg]);
        size_t out_n = 0u;
        for (size_t l = start_l; l < end_l; ++l) {
            if (l > start_l && out_n + 1u < cap) {
                dst[out_n++] = '\n';
            }
            size_t copy_n = line_lens[l];
            if (out_n + copy_n >= cap) {
                copy_n = (cap > out_n + 1u) ? (cap - 1u - out_n) : 0u;
            }
            if (copy_n > 0u) {
                memcpy(dst + out_n, line_ptrs[l], copy_n);
                out_n += copy_n;
            }
        }
        dst[out_n] = '\0';
        s_reply_page_dur_ms[pg] = estimate_reply_page_ms(dst);
        start_l = end_l;
    }
    s_reply_page_count = pages;
}

static void apply_reply_page_visual_locked(uint8_t page_idx, uint64_t now_ms) {
    if (!s_subtitle_bar || !s_subtitle_label || s_reply_page_count == 0u) return;
    if (page_idx >= s_reply_page_count) page_idx = (uint8_t)(s_reply_page_count - 1u);
    s_reply_page_idx = page_idx;
    s_reply_page_enter_ms = now_ms;

    lv_obj_set_width(s_subtitle_bar, UI_REPLY_CARD_W);
    lv_obj_set_style_min_height(s_subtitle_bar, UI_REPLY_CARD_MIN_H, 0);
    lv_obj_set_style_max_height(s_subtitle_bar, UI_REPLY_CARD_MAX_H, 0);
    lv_obj_set_style_bg_color(s_subtitle_bar, lv_color_hex(UI_COL_ICE_CARD), 0);
    lv_obj_set_style_bg_opa(s_subtitle_bar, LV_OPA_COVER, 0);
    lv_obj_set_style_radius(s_subtitle_bar, UI_REPLY_CARD_RADIUS, 0);
    lv_obj_set_style_pad_hor(s_subtitle_bar, UI_REPLY_CARD_PAD_H, 0);
    lv_obj_set_style_pad_ver(s_subtitle_bar, UI_REPLY_CARD_PAD_V, 0);

    lv_obj_set_style_text_font(s_subtitle_label, font_22(), 0);
    lv_obj_set_style_text_color(s_subtitle_label, lv_color_hex(UI_COL_ICE_TEXT), 0);
    lv_obj_set_style_text_line_space(s_subtitle_label, 7, 0);
    lv_obj_set_style_text_letter_space(s_subtitle_label, 1, 0);
    lv_obj_set_style_max_height(s_subtitle_label, UI_REPLY_CARD_MAX_H - UI_REPLY_CARD_PAD_V * 2, 0);
    lv_label_set_long_mode(s_subtitle_label, LV_LABEL_LONG_MODE_WRAP);
    lv_label_set_text(s_subtitle_label, s_reply_pages[page_idx]);

    /* 精确测量本页气泡实际高度，垂直居中于圆屏中上部 [72, 266] 黄金阅读区，与底部微缩精灵留足呼吸缝 */
    lv_obj_update_layout(s_subtitle_bar);
    int32_t card_h = lv_obj_get_height(s_subtitle_bar);
    if (card_h < UI_REPLY_CARD_MIN_H) card_h = UI_REPLY_CARD_MIN_H;
    if (card_h > UI_REPLY_CARD_MAX_H) card_h = UI_REPLY_CARD_MAX_H;
    int32_t band_h = UI_REPLY_CARD_BOT_MAX - UI_REPLY_CARD_TOP_MIN;
    int32_t base_y = UI_REPLY_CARD_TOP_MIN + (band_h - card_h) / 2;
    if (base_y < UI_REPLY_CARD_TOP_MIN) base_y = UI_REPLY_CARD_TOP_MIN;
    if (base_y + card_h > UI_REPLY_CARD_BOT_MAX) base_y = UI_REPLY_CARD_BOT_MAX - card_h;
    s_reply_card_base_y = base_y;
    lv_obj_align(s_subtitle_bar, LV_ALIGN_TOP_MID, 0, base_y + s_sub_dy);

    botbod_disp_set_home_reply_pages(s_reply_page_idx, s_reply_page_count);
    s_reply_chrome_dirty = true;
    s_comp_sub_dirty = true;
    s_sub_opa_dirty = true;
}

static void trigger_reply_next_page_locked(uint8_t next_page, uint64_t now_ms) {
    if (!s_reply_card_mode || s_sub_hiding || next_page >= s_reply_page_count) return;
    s_reply_pending_page = (int8_t)next_page;
    start_sub_anim_locked(28u, -5, 100u, now_ms);
    kick_refresh_now();
}

/* ---------------- 构建主页（精灵 + 思考无框短词 + Muse 原版 22px 柔冷白回复气泡 + 顶部极光柔光晕） ---------------- */

static void on_reply_card_clicked_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    uint64_t now_ms = (uint64_t)(esp_timer_get_time() / 1000LL);
    if (s_reply_card_mode && !s_sub_hiding &&
        s_reply_page_count > 1u && (uint8_t)(s_reply_page_idx + 1u) < s_reply_page_count &&
        s_reply_pending_page < 0) {
        trigger_reply_next_page_locked((uint8_t)(s_reply_page_idx + 1u), now_ms);
        if (s_reply_manual_hold) {
            s_sub_auto_hide_ms = now_ms + 10000ULL;
        }
        return;
    }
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

    /* 回复态顶部状态容器（实际视觉由硬件双条带与仿真器同源极光呼吸柔光晕直出，LVGL 子件保持透明不叠加旧细棒） */
    s_reply_top_chrome = lv_obj_create(tile);
    lv_obj_remove_style_all(s_reply_top_chrome);
    lv_obj_set_size(s_reply_top_chrome, 200, 28);
    lv_obj_align(s_reply_top_chrome, LV_ALIGN_TOP_MID, 0, 22);
    lv_obj_set_style_opa(s_reply_top_chrome, LV_OPA_TRANSP, 0);
    lv_obj_remove_flag(s_reply_top_chrome, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_add_flag(s_reply_top_chrome, LV_OBJ_FLAG_HIDDEN);
    s_reply_glow_bar = NULL;
    for (int i = 0; i < 3; ++i) {
        s_reply_dots[i] = NULL;
    }

    /* 双模式字幕/回复气泡容器：
     * - 思考态：底部无框纯白 18px 短词（透明底，精灵稳居原大原位）；
     * - 回复态：Muse Charm 原版 22px 锐利大字 + 柔冷白 #DDE8F5 r=34 宽大气泡（垂直居中于中上区），底部小精灵丝滑微缩至 44% 完整托底。 */
    s_subtitle_bar = lv_obj_create(tile);
    lv_obj_remove_style_all(s_subtitle_bar);
    lv_obj_set_width(s_subtitle_bar, UI_REPLY_CARD_W);
    lv_obj_set_height(s_subtitle_bar, LV_SIZE_CONTENT);
    lv_obj_set_style_min_height(s_subtitle_bar, UI_REPLY_CARD_MIN_H, 0);
    lv_obj_set_style_max_height(s_subtitle_bar, UI_REPLY_CARD_MAX_H, 0);
    lv_obj_align(s_subtitle_bar, LV_ALIGN_TOP_MID, 0, 104);
    lv_obj_set_style_bg_color(s_subtitle_bar, lv_color_hex(UI_COL_ICE_CARD), 0);
    lv_obj_set_style_bg_opa(s_subtitle_bar, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(s_subtitle_bar, 0, 0);
    lv_obj_set_style_radius(s_subtitle_bar, UI_REPLY_CARD_RADIUS, 0);
    lv_obj_set_style_pad_hor(s_subtitle_bar, UI_REPLY_CARD_PAD_H, 0);
    lv_obj_set_style_pad_ver(s_subtitle_bar, UI_REPLY_CARD_PAD_V, 0);
    lv_obj_add_flag(s_subtitle_bar, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_HIDDEN);
    lv_obj_remove_flag(s_subtitle_bar, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_add_event_cb(s_subtitle_bar, on_reply_card_clicked_cb, LV_EVENT_CLICKED, NULL);

    s_subtitle_label = make_label(s_subtitle_bar, "", font_22(), UI_COL_ICE_TEXT);
    lv_obj_set_width(s_subtitle_label, lv_pct(100));
    lv_obj_set_style_max_height(s_subtitle_label, UI_REPLY_CARD_MAX_H - UI_REPLY_CARD_PAD_V * 2, 0);
    lv_obj_set_style_text_line_space(s_subtitle_label, 7, 0);
    lv_obj_set_style_text_letter_space(s_subtitle_label, 1, 0);
    lv_obj_center(s_subtitle_label);
    lv_label_set_long_mode(s_subtitle_label, LV_LABEL_LONG_MODE_WRAP);
    lv_obj_set_style_text_align(s_subtitle_label, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_remove_flag(s_subtitle_label, LV_OBJ_FLAG_CLICKABLE);
}

static void apply_home_subtitle_presentation_locked(const char *text, bool is_reply_card) {
    if (!s_subtitle_bar || !s_subtitle_label) return;
    uint64_t now_ms = (uint64_t)(esp_timer_get_time() / 1000LL);
    bool was_hidden = lv_obj_has_flag(s_subtitle_bar, LV_OBJ_FLAG_HIDDEN) || s_sub_hiding;
    bool mode_changed = was_hidden || (s_sub_render_card_mode != is_reply_card);
    int32_t old_sub_y = s_comp_sub_y;
    int32_t old_sub_h = s_comp_sub_h;

    if (is_reply_card) {
        char clean[640];
        size_t clean_len = ui_sanitize_display_text(clean, sizeof(clean), text, true, true);
        if (clean_len == 0u) {
            hide_reply_card_locked();
            return;
        }
        /* 防重播闪烁：TURN_DONE 重推完全一致的终稿文本时保持当前页与动效稳定不重闪 */
        if (!mode_changed && strcmp(clean, s_reply_raw_text) == 0) {
            return;
        }
        size_t old_len = strlen(s_reply_raw_text);
        bool is_stream_append = (!mode_changed && old_len > 0u && clean_len > old_len &&
                                 strncmp(clean, s_reply_raw_text, old_len) == 0);
        uint8_t keep_page = is_stream_append ? s_reply_page_idx : 0u;
        (void)botbod_utf8_copy(s_reply_raw_text, sizeof(s_reply_raw_text), clean);

        s_reply_card_mode = true;
        s_sub_render_card_mode = true;
        s_sub_hiding = false;
        s_reply_pending_page = -1;

        build_reply_pages_locked(s_reply_raw_text);
        if (keep_page >= s_reply_page_count) {
            keep_page = (uint8_t)(s_reply_page_count - 1u);
        }
        if (mode_changed) {
            s_sub_dy = 18;
            s_sub_prev_dy = 18;
            botbod_disp_set_home_sub_dy(s_sub_dy);
        }
        apply_reply_page_visual_locked(keep_page, now_ms);
        lv_obj_set_style_shadow_width(s_subtitle_bar, 0, 0);
        lv_obj_add_flag(s_subtitle_bar, LV_OBJ_FLAG_CLICKABLE);
        if (s_reply_top_chrome && lv_obj_has_flag(s_reply_top_chrome, LV_OBJ_FLAG_HIDDEN)) {
            s_chrome_opa = 0u;
            lv_obj_remove_flag(s_reply_top_chrome, LV_OBJ_FLAG_HIDDEN);
        }
        s_chrome_target_opa = 255u;
        set_home_shift_target_locked(0, 0u, now_ms);
        set_home_avatar_mini_target_locked(UI_AVATAR_MINI_SCALE_Q8, UI_AVATAR_MINI_CY, 280u, now_ms);
        botbod_disp_set_home_reply_chrome(true, s_reply_audio_last_q8);
        botbod_disp_set_home_reply_chrome_opa(s_chrome_opa);
        s_reply_chrome_dirty = true;
        botbod_disp_set_home_sub_mode(1u);
    } else {
        /* 思考态底部无框纯白 18px 短词（零背景框，稳落于精灵脚底纯黑月牙区，底层精灵稳守 100% 原大零位移） */
        s_reply_card_mode = false;
        s_sub_render_card_mode = false;
        s_sub_hiding = false;
        s_reply_raw_text[0] = '\0';
        s_reply_page_count = 0u;
        s_reply_page_idx = 0u;
        s_reply_pending_page = -1;
        s_sub_dy = 0;
        s_sub_prev_dy = 0;
        botbod_disp_set_home_sub_dy(0);
        botbod_disp_set_home_reply_pages(0u, 1u);

        char wrapped[160];
        format_cjk_kinsoku_wrap(text, font_18(), 220, wrapped, sizeof(wrapped));
        lv_obj_set_width(s_subtitle_bar, 240);
        lv_obj_set_style_min_height(s_subtitle_bar, 0, 0);
        lv_obj_set_style_max_height(s_subtitle_bar, 40, 0);
        lv_obj_set_style_bg_opa(s_subtitle_bar, LV_OPA_TRANSP, 0);
        lv_obj_set_style_radius(s_subtitle_bar, 0, 0);
        lv_obj_set_style_pad_hor(s_subtitle_bar, 8, 0);
        lv_obj_set_style_pad_ver(s_subtitle_bar, 2, 0);
        lv_obj_align(s_subtitle_bar, LV_ALIGN_BOTTOM_MID, 0, -22);
        lv_obj_set_style_text_font(s_subtitle_label, font_18(), 0);
        lv_obj_set_style_text_line_space(s_subtitle_label, 2, 0);
        lv_obj_set_style_text_letter_space(s_subtitle_label, 0, 0);
        lv_obj_set_style_max_height(s_subtitle_label, 36, 0);
        lv_obj_set_style_text_color(s_subtitle_label, lv_color_hex(UI_COL_TEXT), 0);
        lv_label_set_long_mode(s_subtitle_label, LV_LABEL_LONG_MODE_DOTS);
        lv_label_set_text(s_subtitle_label, wrapped);
        lv_obj_remove_flag(s_subtitle_bar, LV_OBJ_FLAG_CLICKABLE);
        s_chrome_target_opa = 0u;
        set_home_shift_target_locked(0, 0u, now_ms);
        set_home_avatar_mini_target_locked(256u, UI_AVATAR_FULL_CY, 260u, now_ms);
        botbod_disp_set_home_sub_mode(0u);
    }
    if (mode_changed) {
        /* 首次显现或模式切换时从 0 柔和淡入并轻柔上浮，杜绝单帧突兀硬闪 */
        s_sub_opa = 0u;
        lv_obj_set_style_opa(s_subtitle_bar, 0u, 0);
        botbod_disp_set_home_sub_opa(0u);
        start_sub_anim_locked(255u, 0, is_reply_card ? 260u : 220u, now_ms);
        if (old_sub_h > 0) {
            int32_t oy0 = old_sub_y;
            int32_t oy1 = old_sub_y + old_sub_h - 1;
            if (oy0 < 0) oy0 = 0;
            if (oy1 >= (int32_t)s_canvas_h) oy1 = (int32_t)s_canvas_h - 1;
            if (!s_comp_home_avatar_dirty || oy0 < s_comp_home_y0) s_comp_home_y0 = oy0;
            if (!s_comp_home_avatar_dirty || oy1 > s_comp_home_y1) s_comp_home_y1 = oy1;
            s_comp_home_avatar_dirty = true;
        }
    } else if (s_sub_opa < 255u && s_reply_pending_page < 0) {
        start_sub_anim_locked(255u, 0, 180u, now_ms);
    }
    s_sub_opa_dirty = true;
    lv_obj_remove_flag(s_subtitle_bar, LV_OBJ_FLAG_HIDDEN);
    s_comp_sub_dirty = true;
    kick_refresh_now();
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
    lv_obj_set_style_max_height(sl, 22, 0);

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
    /* P1-6：306px 偶对称安全宽（x0=80 与硬件合成器严格对齐）+ 顶 58 / 底 74 留白 */
    lv_obj_set_style_pad_top(list, 58, 0);
    lv_obj_set_style_pad_bottom(list, 74, 0);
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

static void settings_subpage_exit_done_cb(lv_anim_t *a) {
    lv_obj_t *old_list = (lv_obj_t *)a->var;
    if (old_list) {
        lv_anim_delete(old_list, anim_set_translate_x_cb);
        lv_anim_delete(old_list, anim_set_opa_cb);
        lv_obj_add_flag(old_list, LV_OBJ_FLAG_HIDDEN);
        lv_obj_set_style_translate_x(old_list, 0, 0);
        lv_obj_set_style_opa(old_list, LV_OPA_COVER, 0);
    }
    if (s_settings_exiting_list == old_list) {
        s_settings_exiting_list = NULL;
    }
    s_comp_snap_settings_dirty = true;
    s_comp_list_ready = false;
}

static void set_settings_subpage_ex_locked(ui_settings_subpage_t sub, bool animated) {
    stop_hw_transition_locked(false);
    ui_settings_subpage_t prev_sub = s_settings_subpage;
    lv_obj_t *lists[6] = {
        s_settings_root_list,
        s_sub_conn_list,
        s_sub_display_list,
        s_sub_personal_list,
        s_sub_device_list,
        s_sub_wardrobe_list,
    };
    lv_obj_t *old_list = (prev_sub >= SETTINGS_SUB_ROOT && (int)prev_sub < 6) ? lists[(int)prev_sub] : NULL;
    lv_obj_t *new_list = (sub >= SETTINGS_SUB_ROOT && (int)sub < 6) ? lists[(int)sub] : NULL;

    /* 先彻底清理所有列表残余平移动画，严防快速连点卡死或叠影 */
    for (int i = 0; i < 6; ++i) {
        if (!lists[i]) continue;
        lv_anim_delete(lists[i], anim_set_translate_x_cb);
        lv_anim_delete(lists[i], anim_set_opa_cb);
        lv_obj_set_style_translate_x(lists[i], 0, 0);
        lv_obj_set_style_opa(lists[i], LV_OPA_COVER, 0);
    }
    s_settings_exiting_list = NULL;
    s_settings_subpage = sub;

    bool do_anim = animated && old_list && new_list && (old_list != new_list) &&
                   !lv_obj_has_flag(old_list, LV_OBJ_FLAG_HIDDEN);
    bool entering_sub = ((int)sub > (int)prev_sub);

    /* 优先走 60 FPS 硬件双条带视差推拉（复用双页 PSRAM 快照与 128 位 PIE，零 LVGL 双列表透明软混卡顿） */
    bool hw_snap_from = false;
    if (do_anim && s_comp_buf_a && s_comp_buf_b && s_tile_settings &&
        s_active_page_idx == 1 && s_active_overlay_view == UI_VIEW_NONE &&
        s_canvas_w > 0 && s_canvas_h > 0) {
        hw_snap_from = botbod_disp_snapshot_tile(s_tile_settings, s_comp_buf_a,
                                                 (int32_t)s_canvas_w, (int32_t)s_canvas_h, s_dot_bar);
    }

    for (int i = 0; i < 6; ++i) {
        if (!lists[i]) continue;
        if (lists[i] == new_list) {
            lv_obj_remove_flag(lists[i], LV_OBJ_FLAG_HIDDEN);
            lv_obj_scroll_to_y(lists[i], 0, LV_ANIM_OFF);
            s_settings_list = lists[i];
        } else if (do_anim && !hw_snap_from && lists[i] == old_list) {
            /* 保留退场页在 LVGL 回退过渡期间可见，动画完成后由回调自动隐藏并复原 */
            lv_obj_remove_flag(lists[i], LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_add_flag(lists[i], LV_OBJ_FLAG_HIDDEN);
        }
    }

    bool hw_started = false;
    if (hw_snap_from && s_tile_settings) {
        bool hw_snap_to = botbod_disp_snapshot_tile(s_tile_settings, s_comp_buf_b,
                                                    (int32_t)s_canvas_w, (int32_t)s_canvas_h, s_dot_bar);
        if (hw_snap_to) {
            start_hw_transition_locked(entering_sub ? BOTBOD_TRANS_PUSH_LEFT : BOTBOD_TRANS_POP_RIGHT,
                                       220u, false);
            hw_started = true;
        }
    }

    if (do_anim && !hw_started) {
        if (old_list) lv_obj_remove_flag(old_list, LV_OBJ_FLAG_HIDDEN);
        int32_t in_from_x = entering_sub ? 116 : -84;
        int32_t out_to_x = entering_sub ? -64 : 116;
        s_settings_exiting_list = old_list;
        lv_obj_move_foreground(new_list);

        lv_obj_set_style_translate_x(new_list, in_from_x, 0);
        lv_obj_set_style_opa(new_list, 0, 0);

        lv_anim_t ax_in;
        lv_anim_init(&ax_in);
        lv_anim_set_var(&ax_in, new_list);
        lv_anim_set_values(&ax_in, in_from_x, 0);
        lv_anim_set_duration(&ax_in, 220);
        lv_anim_set_path_cb(&ax_in, lv_anim_path_ease_out);
        lv_anim_set_exec_cb(&ax_in, anim_set_translate_x_cb);
        lv_anim_start(&ax_in);

        lv_anim_t ao_in;
        lv_anim_init(&ao_in);
        lv_anim_set_var(&ao_in, new_list);
        lv_anim_set_values(&ao_in, 0, 255);
        lv_anim_set_duration(&ao_in, 180);
        lv_anim_set_path_cb(&ao_in, lv_anim_path_ease_out);
        lv_anim_set_exec_cb(&ao_in, anim_set_opa_cb);
        lv_anim_start(&ao_in);

        lv_anim_t ax_out;
        lv_anim_init(&ax_out);
        lv_anim_set_var(&ax_out, old_list);
        lv_anim_set_values(&ax_out, 0, out_to_x);
        lv_anim_set_duration(&ax_out, 190);
        lv_anim_set_path_cb(&ax_out, lv_anim_path_ease_in);
        lv_anim_set_exec_cb(&ax_out, anim_set_translate_x_cb);
        lv_anim_start(&ax_out);

        lv_anim_t ao_out;
        lv_anim_init(&ao_out);
        lv_anim_set_var(&ao_out, old_list);
        lv_anim_set_values(&ao_out, 255, 0);
        lv_anim_set_duration(&ao_out, 180);
        lv_anim_set_path_cb(&ao_out, lv_anim_path_ease_in);
        lv_anim_set_exec_cb(&ao_out, anim_set_opa_cb);
        lv_anim_set_completed_cb(&ao_out, settings_subpage_exit_done_cb);
        lv_anim_start(&ao_out);
    }

    s_comp_snap_settings_dirty = true;
    s_comp_list_ready = false;
    s_comp_list_overflow[1] = false;
    if (s_tile_settings) {
        lv_obj_invalidate(s_tile_settings);
    }
    kick_refresh_now();
}

static void set_settings_subpage_locked(ui_settings_subpage_t sub) {
    set_settings_subpage_ex_locked(sub, true);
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

static void on_open_wardrobe_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    set_settings_subpage_locked(SETTINGS_SUB_WARDROBE);
}

static void on_wardrobe_back_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    set_settings_subpage_locked(SETTINGS_SUB_PERSONAL);
}

static void on_wd_outfit_clicked_cb(lv_event_t *e) {
    size_t idx = (size_t)(uintptr_t)lv_event_get_user_data(e);
    botbod_app_poke_activity();
    botbod_wardrobe_outfit_entry_t entry;
    if (!botbod_wardrobe_get_catalog_entry(idx, &entry)) {
        return;
    }
    const char *cur_id = botbod_wardrobe_get_outfit_id();
    bool en = ui_is_en();
    if (cur_id && strcmp(cur_id, entry.id) == 0) {
        botbod_ui_show_toast(bb_tr(BB_STR_TOAST_WARDROBE_ALREADY));
        return;
    }
    if (!entry.ready) {
        botbod_ui_show_toast(bb_tr(BB_STR_TOAST_WARDROBE_CRAFTING));
        return;
    }
    if (!botbod_net_is_ws_connected()) {
        botbod_ui_show_toast(bb_tr(BB_STR_TOAST_WARDROBE_NEED_HUB));
        return;
    }
    botbod_net_request_outfit_select(entry.id);
    char msg[80];
    snprintf(msg, sizeof(msg), bb_tr(BB_STR_TOAST_WARDROBE_SWITCHING_FMT),
             en ? entry.name_en : entry.name_zh);
    botbod_ui_show_toast(msg);
    set_settings_subpage_ex_locked(SETTINGS_SUB_ROOT, false);
    goto_page_index(0, LV_ANIM_ON);
}

static void on_wd_fx_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    botbod_wardrobe_cycle_effect(true);
    botbod_wardrobe_state_t st;
    botbod_wardrobe_get_state(&st);
    botbod_net_request_wardrobe_effect(botbod_wardrobe_effect_slug(st.effect));
    botbod_ui_menu_sync_settings();
}

static void on_wd_auto_toggled_cb(lv_event_t *e) {
    if (s_syncing_widgets) return;
    lv_obj_t *sw = lv_event_get_target_obj(e);
    bool on = sw && lv_obj_has_state(sw, LV_STATE_CHECKED);
    botbod_app_poke_activity();
    botbod_wardrobe_set_auto_enabled(on, true);
    botbod_net_request_wardrobe_auto(on);
    botbod_ui_menu_sync_settings();
}

static void rebuild_wardrobe_outfits_locked(void) {
    if (!s_wd_outfit_box) return;
    lv_obj_clean(s_wd_outfit_box);
    memset(s_wd_outfit_chks, 0, sizeof(s_wd_outfit_chks));
    bool en = ui_is_en();
    const char *cur_id = botbod_wardrobe_get_outfit_id();
    size_t cnt = botbod_wardrobe_get_catalog_count();
    if (cnt > BOTBOD_WARDROBE_CATALOG_MAX) cnt = BOTBOD_WARDROBE_CATALOG_MAX;
    s_wd_outfit_cnt = cnt;

    for (size_t i = 0u; i < cnt; ++i) {
        botbod_wardrobe_outfit_entry_t entry;
        if (!botbod_wardrobe_get_catalog_entry(i, &entry)) continue;
        bool active = (cur_id && strcmp(cur_id, entry.id) == 0);

        lv_obj_t *row = lv_button_create(s_wd_outfit_box);
        lv_obj_remove_style_all(row);
        lv_obj_set_width(row, lv_pct(100));
        lv_obj_set_height(row, LV_SIZE_CONTENT);
        lv_obj_set_style_min_height(row, 54, 0);
        lv_obj_set_style_radius(row, 18, 0);
        lv_obj_set_style_bg_color(row, lv_color_hex(active ? 0x1A1E28u : 0x111319u), 0);
        lv_obj_set_style_bg_opa(row, LV_OPA_COVER, 0);
        lv_obj_set_style_pad_hor(row, 14, 0);
        lv_obj_set_style_pad_ver(row, 9, 0);
        lv_obj_set_style_pad_column(row, 12, 0);
        lv_obj_set_flex_flow(row, LV_FLEX_FLOW_ROW);
        lv_obj_set_flex_align(row, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
        lv_obj_remove_flag(row, LV_OBJ_FLAG_SCROLLABLE);
        lv_obj_add_event_cb(row, on_wd_outfit_clicked_cb, LV_EVENT_CLICKED, (void *)(uintptr_t)i);

        /* 左侧套装专属主题色圆珠标 */
        lv_obj_t *swatch = make_dot(row, 16, entry.accent_hex ? entry.accent_hex : ui_accent());
        lv_obj_set_style_border_width(swatch, active ? 2 : 0, 0);
        lv_obj_set_style_border_color(swatch, lv_color_hex(0xFFFFFFu), 0);

        lv_obj_t *col = lv_obj_create(row);
        lv_obj_remove_style_all(col);
        lv_obj_set_flex_grow(col, 1);
        lv_obj_set_height(col, LV_SIZE_CONTENT);
        lv_obj_set_flex_flow(col, LV_FLEX_FLOW_COLUMN);
        lv_obj_set_style_pad_row(col, 2, 0);
        lv_obj_remove_flag(col, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);

        const char *title = en ? entry.name_en : entry.name_zh;
        lv_obj_t *lbl_k = make_label(col, title[0] ? title : entry.id, font_18(), UI_COL_TEXT);
        lv_label_set_long_mode(lbl_k, LV_LABEL_LONG_MODE_DOTS);
        lv_obj_set_width(lbl_k, lv_pct(100));

        const char *sub = active
                              ? bb_tr(BB_STR_WD_ITEM_WORN)
                              : (!entry.ready ? bb_tr(BB_STR_WD_ITEM_CRAFTING)
                                              : (entry.is_custom ? bb_tr(BB_STR_WD_ITEM_AI_TAP)
                                                                 : bb_tr(BB_STR_WD_ITEM_TAP)));
        lv_obj_t *lbl_v = make_label(col, sub, font_16(), active ? ui_accent() : UI_COL_SUBTEXT);
        lv_label_set_long_mode(lbl_v, LV_LABEL_LONG_MODE_DOTS);
        lv_obj_set_width(lbl_v, lv_pct(100));

        lv_obj_t *chk = make_icon(row, &botbod_icon_check, ui_accent());
        if (!active) {
            lv_obj_add_flag(chk, LV_OBJ_FLAG_HIDDEN);
        }
        s_wd_outfit_chks[i] = chk;
    }
    s_wd_seen_rev = botbod_wardrobe_get_catalog_rev();
    snprintf(s_wd_seen_outfit_id, sizeof(s_wd_seen_outfit_id), "%s", cur_id ? cur_id : "");
    s_wd_seen_lang_en = en;
}

static void build_settings_tile(lv_obj_t *tile, const botbod_round_layout_t *layout) {
    lv_obj_set_style_bg_opa(tile, LV_OPA_TRANSP, 0);
    lv_obj_set_style_pad_all(tile, 0, 0);
    lv_obj_remove_flag(tile, LV_OBJ_FLAG_SCROLLABLE);

    int32_t list_w = s_comp_list_w;
    int32_t scr_h = (int32_t)layout->screen_h;

    /* === A. 一级 SETTINGS 主目录（52px 药丸 + 6px 行距 + 顶 50px 留白，5 项在一屏安全区内 100% 舒展可见） === */
    s_settings_root_list = make_scroll_column(tile, list_w, scr_h, 6);
    lv_obj_set_style_pad_top(s_settings_root_list, 50, 0);
    lv_obj_set_style_pad_bottom(s_settings_root_list, 66, 0);
    s_lbl_settings_hdr = make_label(s_settings_root_list, bb_tr(BB_STR_SETTINGS_HDR), font_16(), UI_COL_EYEBROW);
    lv_obj_set_style_text_letter_space(s_lbl_settings_hdr, 5, 0);
    lv_obj_set_style_pad_bottom(s_lbl_settings_hdr, 4, 0);

    (void)make_root_dir_pill(s_settings_root_list, &botbod_icon_wifi, bb_tr(BB_STR_ROOT_CONNECTIVITY),
                             &s_ico_root_conn, &s_lbl_root_conn,
                             on_open_subpage_cb, (void *)(intptr_t)SETTINGS_SUB_CONN);
    (void)make_root_dir_pill(s_settings_root_list, &botbod_icon_sun, bb_tr(BB_STR_ROOT_DISPLAY_SOUND),
                             &s_ico_root_disp, &s_lbl_root_disp,
                             on_open_subpage_cb, (void *)(intptr_t)SETTINGS_SUB_DISPLAY);
    (void)make_root_dir_pill(s_settings_root_list, &botbod_icon_sparkle, bb_tr(BB_STR_ROOT_PERSONALIZE),
                             &s_ico_root_pers, &s_lbl_root_pers,
                             on_open_subpage_cb, (void *)(intptr_t)SETTINGS_SUB_PERSONAL);
    (void)make_root_dir_pill(s_settings_root_list, &botbod_icon_sliders, bb_tr(BB_STR_ROOT_DEVICE),
                             &s_ico_root_dev, &s_lbl_root_dev,
                             on_open_subpage_cb, (void *)(intptr_t)SETTINGS_SUB_DEVICE);
    (void)make_root_dir_pill(s_settings_root_list, &botbod_icon_avatar, bb_tr(BB_STR_ROOT_AGENTS),
                             &s_ico_root_agents, &s_lbl_root_agents,
                             on_open_subpage_cb, (void *)(intptr_t)99);

    /* === B. 二级纯黑无卡片子页 1：连接（Connectivity，紧凑留白确保前 4 项含设备节点首屏 100% 清晰可见） === */
    s_sub_conn_list = make_scroll_column(tile, list_w, scr_h, 4);
    lv_obj_set_style_pad_top(s_sub_conn_list, 50, 0);
    lv_obj_set_style_pad_bottom(s_sub_conn_list, 68, 0);
    s_lbl_sub_conn_hdr = make_subpage_back_header(s_sub_conn_list, bb_tr(BB_STR_SUB_CONNECTIVITY_HDR), on_subpage_back_cb);
    lv_obj_t *conn_r1 = make_flat_icon_row(s_sub_conn_list, &botbod_icon_wifi, ui_accent(),
                                           "Wi-Fi", "-",
                                           &s_ico_conn_wifi, &s_lbl_conn_wifi_k, &s_lbl_conn_wifi_v, false, NULL);
    lv_obj_t *conn_r2 = make_flat_icon_row(s_sub_conn_list, &botbod_icon_link, ui_accent(),
                                           bb_tr(BB_STR_CONN_HUB_LINK), "-",
                                           &s_ico_conn_hub, &s_lbl_conn_hub_k, &s_lbl_conn_hub_v, false, NULL);
    lv_obj_t *conn_r3 = make_flat_icon_row(s_sub_conn_list, NULL, 0u,
                                           bb_tr(BB_STR_CONN_HUB_URL), "-",
                                           NULL, &s_lbl_conn_url_k, &s_lbl_conn_url_v, false, NULL);
    lv_obj_t *conn_r4 = make_flat_icon_row(s_sub_conn_list, NULL, 0u,
                                           bb_tr(BB_STR_CONN_NODE_ID), "-",
                                           NULL, &s_lbl_conn_node_k, &s_lbl_conn_node_v, false, NULL);
    lv_obj_t *conn_rows[4] = {conn_r1, conn_r2, conn_r3, conn_r4};
    for (int ci = 0; ci < 4; ++ci) {
        lv_obj_set_style_pad_top(conn_rows[ci], 5, 0);
        lv_obj_set_style_pad_bottom(conn_rows[ci], 5, 0);
        lv_obj_set_style_min_height(conn_rows[ci], 46, 0);
    }
    s_sw_dnd = make_switch_row(s_sub_conn_list, bb_tr(BB_STR_DND), bb_tr(BB_STR_DND_SUB),
                               &s_lbl_dnd, &s_lbl_dnd_sub,
                               botbod_app_get_dnd(), on_dnd_toggled_cb);

    /* === C. 二级纯黑无卡片子页 2：显示与声音（Display & Sound） === */
    s_sub_display_list = make_scroll_column(tile, list_w, scr_h, 10);
    s_lbl_sub_disp_hdr = make_subpage_back_header(s_sub_display_list, bb_tr(BB_STR_SUB_DISPLAY_HDR), on_subpage_back_cb);

    char vbuf[24];
    int br = botbod_board_get_brightness();
    snprintf(vbuf, sizeof(vbuf), "%d%%", br);
    /* P1-3：亮度滑块采用官方同款紧凑半实心对比圆标 botbod_icon_contrast */
    s_slider_brightness = make_filled_slider_row(
        s_sub_display_list, &botbod_icon_contrast, 10, 100, br, bb_tr(BB_STR_BRIGHTNESS), vbuf,
        &s_cap_brightness, &s_ico_brightness, &s_lbl_brightness_name, &s_lbl_brightness_val,
        on_brightness_changed_cb);

    int vol = botbod_board_get_volume();
    snprintf(vbuf, sizeof(vbuf), "%d%%", vol);
    s_slider_volume = make_filled_slider_row(
        s_sub_display_list, &botbod_icon_volume, 0, 100, vol, bb_tr(BB_STR_VOLUME), vbuf,
        &s_cap_volume, &s_ico_volume, &s_lbl_volume_name, &s_lbl_volume_val,
        on_volume_changed_cb);

    int mg = botbod_board_get_mic_gain();
    snprintf(vbuf, sizeof(vbuf), "%d dB", mg);
    s_slider_mic = make_filled_slider_row(
        s_sub_display_list, &botbod_icon_mic, 0, 36, mg, bb_tr(BB_STR_MIC_GAIN), vbuf,
        &s_cap_mic, &s_ico_mic, &s_lbl_mic_name, &s_lbl_mic_val,
        on_mic_changed_cb);

    s_sw_speaker = make_switch_row(
        s_sub_display_list, bb_tr(BB_STR_SPEAKER), bb_tr(BB_STR_SPEAKER_SUB),
        &s_lbl_speaker, &s_lbl_speaker_sub,
        botbod_board_get_speaker_enabled(), on_speaker_toggled_cb);

    s_sw_mic_mute = make_switch_row(
        s_sub_display_list, bb_tr(BB_STR_MIC_MUTE), bb_tr(BB_STR_MIC_MUTE_SUB),
        &s_lbl_mic_mute, &s_lbl_mic_mute_sub,
        botbod_app_get_mic_muted(), on_mic_mute_toggled_cb);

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

    s_lbl_sleep_hdr = make_label(slp_box, bb_tr(BB_STR_SCREEN_TIMEOUT), font_22(), UI_COL_TEXT);
    s_lbl_sleep_sub = make_label(slp_box, bb_tr(BB_STR_SCREEN_TIMEOUT_SUB), font_16(), UI_COL_SUBTEXT);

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
                             bb_tr(BB_STR_DISPLAY_BUS), qspi_txt,
                             &s_ico_qspi, &s_lbl_qspi_title, &s_btn_qspi_lbl,
                             true, on_qspi_toggle_cb);

    /* === D. 二级纯黑无卡片子页 3：个性化（Personalization，移除冗余二级眉标保持底部零挤压） === */
    s_sub_personal_list = make_scroll_column(tile, list_w, scr_h, 10);
    s_lbl_sub_pers_hdr = make_subpage_back_header(s_sub_personal_list, bb_tr(BB_STR_SUB_PERSONALIZE_HDR), on_subpage_back_cb);

    lv_obj_t *th_box = lv_obj_create(s_sub_personal_list);
    lv_obj_remove_style_all(th_box);
    lv_obj_set_width(th_box, lv_pct(100));
    lv_obj_set_height(th_box, LV_SIZE_CONTENT);
    lv_obj_set_style_pad_hor(th_box, 8, 0);
    lv_obj_set_style_pad_ver(th_box, 2, 0);
    lv_obj_set_style_pad_row(th_box, 4, 0);
    lv_obj_set_flex_flow(th_box, LV_FLEX_FLOW_COLUMN);
    lv_obj_remove_flag(th_box, LV_OBJ_FLAG_SCROLLABLE);

    s_lbl_theme_hdr = make_label(th_box, bb_tr(BB_STR_THEME_HDR), font_22(), UI_COL_TEXT);
    s_lbl_theme_sub = make_label(th_box, bb_tr(BB_STR_THEME_SUB_DEFAULT), font_16(), UI_COL_SUBTEXT);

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
                             bb_tr(BB_STR_AVATAR), av_txt,
                             &s_ico_avatar, &s_lbl_avatar_title, &s_btn_avatar_lbl,
                             true, on_avatar_toggle_cb);

    char wd_sum[64];
    botbod_wardrobe_format_summary(wd_sum, sizeof(wd_sum), ui_is_en());
    (void)make_flat_icon_row(s_sub_personal_list, &botbod_icon_sparkle, ui_accent(),
                             bb_tr(BB_STR_WARDROBE), wd_sum,
                             &s_ico_wardrobe, &s_lbl_wardrobe_title, &s_btn_wardrobe_lbl,
                             true, on_open_wardrobe_cb);

    s_sw_demo = make_switch_row(
        s_sub_personal_list, bb_tr(BB_STR_DEMO), bb_tr(BB_STR_DEMO_SUB),
        &s_lbl_demo, &s_lbl_demo_sub,
        botbod_avatar_is_demo_mode(), on_demo_toggled_cb);

    char lang_txt[48];
    format_lang_value(lang_txt, sizeof(lang_txt));
    (void)make_flat_icon_row(s_sub_personal_list, &botbod_icon_globe, ui_accent(),
                             bb_tr(BB_STR_LANGUAGE), lang_txt,
                             &s_ico_lang, &s_lbl_lang_title, &s_btn_lang_lbl,
                             true, on_lang_toggle_cb);

    /* === E. 二级纯黑无卡片子页 4：设备（Device） === */
    s_sub_device_list = make_scroll_column(tile, list_w, scr_h, 10);
    s_lbl_sub_dev_hdr = make_subpage_back_header(s_sub_device_list, bb_tr(BB_STR_SUB_DEVICE_HDR), on_subpage_back_cb);

    (void)make_flat_icon_row(s_sub_device_list, &botbod_icon_sliders, ui_accent(),
                             bb_tr(BB_STR_ABOUT_DEVICE), "v0.3.0 · 80MHz",
                             &s_ico_dev_fw, &s_lbl_dev_fw_k, &s_lbl_dev_fw_v, false, NULL);

    /* 电源重启（主题色实心电源线标 + 纯白标题 -> 进入滑动确认条） */
    (void)make_flat_icon_row(s_sub_device_list, &botbod_icon_power, ui_accent(),
                             bb_tr(BB_STR_POWER), bb_tr(BB_STR_POWER_SUB),
                             &s_ico_reboot, &s_btn_reboot_lbl, &s_btn_reboot_sub,
                             true, on_reboot_clicked_cb);

    /* P1-7：重置设备采用与电源一致的主题色饱满实心垃圾桶图标 + 纯白标题 -> 进入滑动确认条 */
    (void)make_flat_icon_row(s_sub_device_list, &botbod_icon_trash, ui_accent(),
                             bb_tr(BB_STR_RESET_DEVICE), bb_tr(BB_STR_RESET_DEVICE_SUB),
                             &s_ico_reset, &s_btn_reset_lbl, &s_btn_reset_sub,
                             true, on_reset_clicked_cb);

    /* === F. 三级纯黑无卡片子页 5：衣橱穿搭（中枢同步全身套装列表 + AI 定制进度 + 氛围粒子 + 自动穿搭） === */
    s_sub_wardrobe_list = make_scroll_column(tile, list_w, scr_h, 8);
    s_lbl_sub_wardrobe_hdr = make_subpage_back_header(s_sub_wardrobe_list, bb_tr(BB_STR_SUB_WARDROBE_HDR), on_wardrobe_back_cb);

    botbod_wardrobe_state_t wd_init;
    botbod_wardrobe_get_state(&wd_init);
    bool wd_en = ui_is_en();

    /* AI 定制新衣实时进度行（空闲时自动隐藏） */
    s_wd_custom_row = make_flat_icon_row(s_sub_wardrobe_list, &botbod_icon_sparkle, ui_accent(),
                                         bb_tr(BB_STR_WD_AI_STUDIO), "",
                                         &s_ico_wd_custom, &s_lbl_wd_custom_k, &s_lbl_wd_custom_v,
                                         false, NULL);
    lv_obj_add_flag(s_wd_custom_row, LV_OBJ_FLAG_HIDDEN);

    /* 中枢同步的全身一体化套装列表容器 */
    s_wd_outfit_box = lv_obj_create(s_sub_wardrobe_list);
    lv_obj_remove_style_all(s_wd_outfit_box);
    lv_obj_set_width(s_wd_outfit_box, lv_pct(100));
    lv_obj_set_height(s_wd_outfit_box, LV_SIZE_CONTENT);
    lv_obj_set_flex_flow(s_wd_outfit_box, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_style_pad_row(s_wd_outfit_box, 8, 0);
    lv_obj_remove_flag(s_wd_outfit_box, LV_OBJ_FLAG_SCROLLABLE);
    rebuild_wardrobe_outfits_locked();

    /* 可选纯程序化氛围粒子 + 自动穿搭开关 */
    (void)make_flat_icon_row(s_sub_wardrobe_list, &botbod_icon_sun, ui_accent(),
                             bb_tr(BB_STR_WD_ATMOSPHERE), botbod_wardrobe_effect_label(wd_init.effect, wd_en),
                             &s_ico_wd_fx, &s_lbl_wd_fx_k, &s_lbl_wd_fx_v,
                             true, on_wd_fx_cb);
    s_sw_wd_auto = make_switch_row(s_sub_wardrobe_list, bb_tr(BB_STR_WD_AUTO), bb_tr(BB_STR_WD_AUTO_SUB),
                                   &s_lbl_wd_auto, &s_lbl_wd_auto_sub,
                                   wd_init.auto_enabled, on_wd_auto_toggled_cb);

    set_settings_subpage_ex_locked(SETTINGS_SUB_ROOT, false);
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
        char bname_clean[BOTBOD_DISPLAY_NAME_MAX + 1] = "";
        botbod_ui_get_bot_at(i, bid, sizeof(bid), bname, sizeof(bname));
        ui_sanitize_display_text(bname_clean, sizeof(bname_clean), bname, false, true);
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
        lv_obj_t *lbl = make_label(btn, bname_clean[0] ? bname_clean : bid, font_18(), UI_COL_TEXT);
        lv_label_set_long_mode(lbl, LV_LABEL_LONG_MODE_DOTS);
        lv_obj_set_style_max_height(lbl, 26, 0);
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
    lv_obj_set_style_max_height(vl, 22, 0);
    lv_obj_set_style_text_align(vl, LV_TEXT_ALIGN_RIGHT, 0);
    lv_obj_set_flex_grow(vl, 1);

    if (out_dot) *out_dot = dot;
    if (out_k) *out_k = kl;
    if (out_v) *out_v = vl;
    return row;
}

/* 长值字段专用上下双行左对齐状态行（标签在上、完整满宽值在下，彻底杜绝 Wi-Fi 热点名与中枢地址左右撞车和杂乱折行） */
static lv_obj_t *make_info_stacked_row(lv_obj_t *parent, const lv_image_dsc_t *icon_dsc,
                                       const char *k_txt, const char *v_txt,
                                       lv_obj_t **out_ico, lv_obj_t **out_k, lv_obj_t **out_v) {
    lv_obj_t *box = lv_obj_create(parent);
    lv_obj_remove_style_all(box);
    lv_obj_set_width(box, lv_pct(100));
    lv_obj_set_height(box, LV_SIZE_CONTENT);
    lv_obj_set_flex_flow(box, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_flex_align(box, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_START);
    lv_obj_set_style_pad_row(box, 2, 0);
    lv_obj_remove_flag(box, LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *hdr = lv_obj_create(box);
    lv_obj_remove_style_all(hdr);
    lv_obj_set_width(hdr, lv_pct(100));
    lv_obj_set_height(hdr, LV_SIZE_CONTENT);
    lv_obj_set_flex_flow(hdr, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(hdr, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_style_pad_column(hdr, 8, 0);
    lv_obj_remove_flag(hdr, LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *ico = NULL;
    if (icon_dsc) {
        ico = make_icon(hdr, icon_dsc, ui_accent());
    }
    lv_obj_t *kl = make_label(hdr, k_txt, font_16(), UI_COL_SUBTEXT);

    lv_obj_t *vl = make_label(box, v_txt, font_16(), UI_COL_TEXT);
    lv_obj_set_width(vl, lv_pct(100));
    lv_label_set_long_mode(vl, LV_LABEL_LONG_MODE_DOTS);
    lv_obj_set_style_max_height(vl, 22, 0);
    lv_obj_set_style_text_align(vl, LV_TEXT_ALIGN_LEFT, 0);

    if (out_ico) *out_ico = ico;
    if (out_k) *out_k = kl;
    if (out_v) *out_v = vl;
    return box;
}

static void build_bots_and_info_tile(lv_obj_t *tile, const botbod_round_layout_t *layout) {
    lv_obj_set_style_bg_opa(tile, LV_OPA_TRANSP, 0);
    lv_obj_set_style_pad_all(tile, 0, 0);
    lv_obj_remove_flag(tile, LV_OBJ_FLAG_SCROLLABLE);

    int32_t list_w = s_comp_list_w;
    lv_obj_t *list = make_scroll_column(tile, list_w, (int32_t)layout->screen_h, 10);
    s_bots_list = list;

    s_lbl_bots_hdr = make_label(list, bb_tr(BB_STR_AGENTS_HDR), font_16(), UI_COL_EYEBROW);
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

    s_lbl_info_hdr = make_section_eyebrow(list, bb_tr(BB_STR_DEVICE_STATUS_HDR));

    lv_obj_t *info_card = lv_obj_create(list);
    lv_obj_remove_style_all(info_card);
    lv_obj_set_width(info_card, lv_pct(100));
    lv_obj_set_height(info_card, LV_SIZE_CONTENT);
    lv_obj_set_style_bg_color(info_card, lv_color_hex(UI_COL_CARD), 0);
    lv_obj_set_style_bg_opa(info_card, LV_OPA_COVER, 0);
    lv_obj_set_style_radius(info_card, 26, 0);
    lv_obj_set_style_pad_hor(info_card, 12, 0);
    lv_obj_set_style_pad_ver(info_card, 12, 0);
    lv_obj_set_style_pad_row(info_card, 7, 0);
    lv_obj_set_flex_flow(info_card, LV_FLEX_FLOW_COLUMN);
    lv_obj_remove_flag(info_card, LV_OBJ_FLAG_SCROLLABLE);

    /* 长值字段（Wi-Fi 热点/地址）采用清晰的上下双行满宽左对齐，彻底杜绝左右撞车与参差折行 */
    make_info_stacked_row(info_card, &botbod_icon_wifi, "Wi-Fi", "-",
                          &s_ico_info_wifi, &s_info_k_wifi, &s_info_v_wifi);
    make_info_kv_row(info_card, UI_COL_DIM, bb_tr(BB_STR_INFO_HUB), "-", &s_info_dot_hub, &s_info_k_hub, &s_info_v_hub);
    make_info_kv_row(info_card, 0u, bb_tr(BB_STR_INFO_NODE), "-", NULL, &s_info_k_node, &s_info_v_node);
    make_info_stacked_row(info_card, NULL, bb_tr(BB_STR_INFO_URL), "-", NULL, &s_info_k_url, &s_info_v_url);
    make_info_kv_row(info_card, 0u, bb_tr(BB_STR_INFO_FW), "-", NULL, &s_info_k_fw, &s_info_v_fw);

    lv_obj_t *btn_back = make_capsule_row(list, true);
    lv_obj_set_height(btn_back, 48);
    lv_obj_set_style_radius(btn_back, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_flex_align(btn_back, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    s_btn_bots_home_lbl = make_label(btn_back, bb_tr(BB_STR_BACK_TO_HOME), font_18(), UI_COL_SUBTEXT);
    lv_obj_add_event_cb(btn_back, on_goto_home_cb, LV_EVENT_CLICKED, NULL);

    add_vertical_fade_masks(tile, list_w);
}

/* ---------------- P2-1：主页上滑「快捷控制面板」 ---------------- */

static void on_sc_btn_agents_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    if (s_tileview) {
        s_active_page_idx = 2;
        s_comp_mode = COMP_NONE;
        s_tile_scrolling = false;
        lv_tileview_set_tile_by_index(s_tileview, 2u, 0, LV_ANIM_OFF);
    }
    close_overlay_view_ex_locked(true);
}

static void on_sc_btn_notes_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    open_overlay_view_ex_locked(UI_VIEW_NOTES, true);
}

static void on_sc_btn_settings_cb(lv_event_t *e) {
    (void)e;
    botbod_app_poke_activity();
    set_settings_subpage_ex_locked(SETTINGS_SUB_ROOT, false);
    if (s_tileview) {
        s_active_page_idx = 1;
        s_comp_mode = COMP_NONE;
        s_tile_scrolling = false;
        lv_tileview_set_tile_by_index(s_tileview, 1u, 0, LV_ANIM_OFF);
    }
    close_overlay_view_ex_locked(true);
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

        lv_obj_t *el = make_label(empty_card, bb_tr(BB_STR_CHATS_EMPTY),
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

        char wrapped[320];
        format_cjk_kinsoku_wrap(ent->text, font_18(), 260, wrapped, sizeof(wrapped));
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
    lv_obj_set_style_pad_top(s_chats_list, 54, 0);
    lv_obj_set_style_pad_bottom(s_chats_list, 74, 0);
    lv_obj_set_style_pad_hor(s_chats_list, 4, 0);
    lv_obj_set_style_pad_row(s_chats_list, 12, 0);
    lv_obj_set_flex_flow(s_chats_list, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_flex_align(s_chats_list, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_scroll_dir(s_chats_list, LV_DIR_VER);
    lv_obj_set_scrollbar_mode(s_chats_list, LV_SCROLLBAR_MODE_OFF);
    lv_obj_remove_flag(s_chats_list, LV_OBJ_FLAG_SCROLL_CHAIN_VER);
    lv_obj_add_event_cb(s_chats_list, on_any_touch_activity_cb, LV_EVENT_SCROLL, NULL);

    s_chats_hdr = make_subpage_back_header(s_chats_list, bb_tr(BB_STR_CHATS_HDR), on_overlay_close_cb);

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
    uint32_t sec = s_notes_elapsed_sec;
    if (s_notes_recording && now_ms > s_notes_start_ms) {
        sec = (uint32_t)((now_ms - s_notes_start_ms) / 1000ULL);
        s_notes_elapsed_sec = sec;
    }
    uint32_t mins = (sec / 60u) % 100u;
    uint32_t rem_s = sec % 60u;

    if (s_notes_state_lbl) {
        lv_label_set_text(s_notes_state_lbl,
                          bb_tr(s_notes_recording ? BB_STR_NOTES_RECORDING : BB_STR_NOTES_READY));
    }
    if (s_notes_timer_lbl) {
        lv_label_set_text_fmt(s_notes_timer_lbl, bb_tr(BB_STR_NOTES_TIMER_FMT),
                              (unsigned)mins, (unsigned)rem_s);
    }
    if (s_notes_btn_lbl) {
        lv_label_set_text(s_notes_btn_lbl,
                          bb_tr(s_notes_recording ? BB_STR_NOTES_STOP : BB_STR_NOTES_START));
    }
    if (s_notes_hint_lbl) {
        lv_label_set_text(s_notes_hint_lbl, bb_tr(BB_STR_NOTES_HINT));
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
        botbod_ui_show_toast(bb_tr(BB_STR_TOAST_NOTE_STARTED));
    } else {
        s_notes_recording = false;
        botbod_app_set_talking_from_ui(false);
        char note_entry[96];
        snprintf(note_entry, sizeof(note_entry), bb_tr(BB_STR_TOAST_NOTE_SAVED_FMT),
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

    /* 上半区双大圆（左：深同色圆含 5 点/声波；右：纯黑圆含原生 56x56 超采样高清角色徽标） */
    lv_obj_t *orbs_row = lv_obj_create(s_notes_card);
    lv_obj_remove_style_all(orbs_row);
    lv_obj_set_size(orbs_row, 268, 126);
    lv_obj_align(orbs_row, LV_ALIGN_TOP_MID, 0, 64);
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
    /* 原生 56x56 8倍超采样高清角色徽标（零软件缩放模糊，边缘针尖级锐利） */
    s_notes_avatar_ico = make_icon(right_orb, &botbod_icon_avatar_lg, ui_accent());
    lv_obj_center(s_notes_avatar_ico);

    /* 中间状态 + 计时行（放宽至 356px 并收紧字距，确保英文 RECORDING 01 MIN 14 SEC 舒展不裁切） */
    lv_obj_t *mid_row = lv_obj_create(s_notes_card);
    lv_obj_remove_style_all(mid_row);
    lv_obj_set_size(mid_row, 356, 40);
    lv_obj_align(mid_row, LV_ALIGN_TOP_MID, 0, 208);
    lv_obj_set_flex_flow(mid_row, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(mid_row, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_style_pad_column(mid_row, 12, 0);
    lv_obj_remove_flag(mid_row, LV_OBJ_FLAG_SCROLLABLE | LV_OBJ_FLAG_CLICKABLE);

    s_notes_state_lbl = make_label(mid_row, bb_tr(BB_STR_NOTES_READY), font_16(), ui_on_accent());
    lv_obj_set_style_text_letter_space(s_notes_state_lbl, 1, 0);
    s_notes_timer_lbl = make_label(mid_row, bb_tr(BB_STR_NOTES_TIMER_ZERO), font_22(), ui_on_accent());

    /* 底部深主题色大圆角胶囊按钮 Start / Stop */
    s_notes_btn = lv_button_create(s_notes_card);
    lv_obj_remove_style_all(s_notes_btn);
    lv_obj_set_size(s_notes_btn, 244, 58);
    lv_obj_align(s_notes_btn, LV_ALIGN_TOP_MID, 0, 262);
    lv_obj_set_style_radius(s_notes_btn, LV_RADIUS_CIRCLE, 0);
    apply_press_feedback(s_notes_btn, ui_deep_accent(), ui_on_accent());
    lv_obj_add_event_cb(s_notes_btn, on_notes_toggle_btn_cb, LV_EVENT_CLICKED, NULL);
    s_notes_btn_lbl = make_label(s_notes_btn, bb_tr(BB_STR_NOTES_START), font_22(), UI_COL_TEXT);
    lv_obj_center(s_notes_btn_lbl);

    s_notes_hint_lbl = make_label(s_notes_card, bb_tr(BB_STR_NOTES_HINT), font_16(), ui_on_accent());
    lv_obj_set_style_text_opa(s_notes_hint_lbl, 185, 0);
    lv_obj_align(s_notes_hint_lbl, LV_ALIGN_BOTTOM_MID, 0, -56);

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
        botbod_ui_show_toast(bb_tr(BB_STR_TOAST_PAIRING_CLEARED));
    } else {
        s_reboot_confirm_until_ms = 0;
        botbod_ui_show_toast(bb_tr(BB_STR_TOAST_REBOOTING));
        botbod_net_request_restart();
    }
}

static void open_slide_confirm_ex_locked(bool is_reset, bool animated) {
    s_slide_is_reset = is_reset;
    s_slide_knob_x = UI_SLIDE_MIN_X;
    s_slide_dragging = false;

    if (s_slide_title) {
        lv_label_set_text(s_slide_title, bb_tr(is_reset ? BB_STR_RESET_DEVICE : BB_STR_POWER));
    }
    if (s_slide_sub) {
        lv_label_set_text(s_slide_sub, bb_tr(is_reset ? BB_STR_SLIDE_RESET_SUB : BB_STR_SLIDE_REBOOT_SUB));
    }
    if (s_slide_hint) {
        lv_label_set_text(s_slide_hint, bb_tr(is_reset ? BB_STR_SLIDE_TO_RESET : BB_STR_SLIDE_TO_REBOOT));
    }
    if (s_slide_cancel_lbl) {
        lv_label_set_text(s_slide_cancel_lbl, bb_tr(BB_STR_CANCEL));
    }
    if (s_slide_knob) {
        lv_anim_delete(s_slide_knob, slide_knob_set_x_cb);
        lv_obj_set_x(s_slide_knob, UI_SLIDE_MIN_X);
    }
    apply_slide_confirm_theme_locked();
    open_overlay_view_ex_locked(UI_VIEW_SLIDE_CONFIRM, animated);
}

static void open_slide_confirm_locked(bool is_reset) {
    open_slide_confirm_ex_locked(is_reset, true);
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
                        lv_label_set_text(s_slide_hint, bb_tr(BB_STR_TAP_AGAIN_RESET));
                    }
                } else {
                    if (now < s_reboot_confirm_until_ms) {
                        trigger_slide_confirmed_action_locked();
                        return;
                    }
                    s_reboot_confirm_until_ms = now + 4000ULL;
                    if (s_slide_hint) {
                        lv_label_set_text(s_slide_hint, bb_tr(BB_STR_TAP_AGAIN_REBOOT));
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
    s_slide_col = col;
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

    s_slide_title = make_label(col, bb_tr(BB_STR_POWER), font_28(), UI_COL_TEXT);
    s_slide_sub = make_label(col, bb_tr(BB_STR_SLIDE_REBOOT_SUB), font_16(), UI_COL_SUBTEXT);
    lv_obj_set_style_text_align(s_slide_sub, LV_TEXT_ALIGN_CENTER, 0);

    /* 粗圆角滑动确认轨道 + 高亮圆形滑块 */
    s_slide_track = lv_obj_create(col);
    lv_obj_remove_style_all(s_slide_track);
    lv_obj_set_size(s_slide_track, UI_SLIDE_TRACK_W, UI_SLIDE_TRACK_H);
    lv_obj_set_style_radius(s_slide_track, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(s_slide_track, lv_color_hex(0x1C1E26u), 0);
    lv_obj_set_style_bg_opa(s_slide_track, LV_OPA_COVER, 0);
    lv_obj_remove_flag(s_slide_track, LV_OBJ_FLAG_SCROLLABLE);

    s_slide_hint = make_label(s_slide_track, bb_tr(BB_STR_SLIDE_TO_REBOOT), font_18(), UI_COL_SUBTEXT);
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
    s_slide_cancel_lbl = make_label(btn_cancel, bb_tr(BB_STR_CANCEL), font_18(), UI_COL_SUBTEXT);
    lv_obj_center(s_slide_cancel_lbl);
    lv_obj_add_event_cb(btn_cancel, on_overlay_close_cb, LV_EVENT_CLICKED, NULL);
}

/* ---------------- 全屏叠加功能视图统一调度（60 FPS 平滑滑入/淡入与退场闭环） ---------------- */

static lv_obj_t *overlay_panel_by_view(ui_overlay_view_t view) {
    switch (view) {
        case UI_VIEW_SHORTCUTS:
            return s_shortcuts_panel;
        case UI_VIEW_CHATS:
            return s_chats_panel;
        case UI_VIEW_NOTES:
            return s_notes_panel;
        case UI_VIEW_SLIDE_CONFIRM:
            return s_slide_panel;
        default:
            return NULL;
    }
}

static void overlay_reset_visuals_locked(ui_overlay_view_t view) {
    lv_obj_t *panel = overlay_panel_by_view(view);
    if (panel) {
        lv_anim_delete(panel, anim_set_translate_y_cb);
        lv_anim_delete(panel, anim_set_opa_cb);
        lv_obj_set_style_translate_y(panel, 0, 0);
        lv_obj_set_style_opa(panel, LV_OPA_COVER, 0);
    }
    if (view == UI_VIEW_NOTES && s_notes_card) {
        lv_anim_delete(s_notes_card, anim_set_translate_y_cb);
        lv_obj_set_style_translate_y(s_notes_card, 0, 0);
    } else if (view == UI_VIEW_SLIDE_CONFIRM && s_slide_col) {
        lv_anim_delete(s_slide_col, anim_set_translate_y_cb);
        lv_obj_set_style_translate_y(s_slide_col, 0, 0);
    }
}

static void overlay_close_done_cb(lv_anim_t *a) {
    lv_obj_t *panel = (lv_obj_t *)a->var;
    ui_overlay_view_t done_view = UI_VIEW_NONE;
    if (panel == s_shortcuts_panel) done_view = UI_VIEW_SHORTCUTS;
    else if (panel == s_chats_panel) done_view = UI_VIEW_CHATS;
    else if (panel == s_notes_panel) done_view = UI_VIEW_NOTES;
    else if (panel == s_slide_panel) done_view = UI_VIEW_SLIDE_CONFIRM;

    if (done_view != UI_VIEW_NONE && s_active_overlay_view != done_view) {
        overlay_reset_visuals_locked(done_view);
        if (panel) {
            lv_obj_add_flag(panel, LV_OBJ_FLAG_HIDDEN);
        }
    }
    if (s_overlay_closing_view == done_view) {
        s_overlay_closing_view = UI_VIEW_NONE;
    }
    if (s_active_overlay_view == UI_VIEW_NONE && s_overlay_closing_view == UI_VIEW_NONE) {
        s_comp_home_force_full = true;
        botbod_avatar_set_worker_paused(s_active_page_idx != 0);
        update_page_indicators_locked(s_active_page_idx);
        sync_island_visibility_locked();
        if (s_tileview) {
            lv_obj_invalidate(s_tileview);
        }
        kick_refresh_now();
    }
}

static void overlay_open_done_cb(lv_anim_t *a) {
    (void)a;
    if (s_overlay_prev_under != UI_VIEW_NONE && s_overlay_prev_under != s_active_overlay_view) {
        lv_obj_t *old_p = overlay_panel_by_view(s_overlay_prev_under);
        overlay_reset_visuals_locked(s_overlay_prev_under);
        if (old_p) {
            lv_obj_add_flag(old_p, LV_OBJ_FLAG_HIDDEN);
        }
    }
    s_overlay_prev_under = UI_VIEW_NONE;
}

static bool capture_visual_screen_locked(uint16_t *dst) {
    if (!dst || s_canvas_w == 0 || s_canvas_h == 0) {
        return false;
    }
    int32_t w = (int32_t)s_canvas_w;
    int32_t h = (int32_t)s_canvas_h;
    if (s_active_overlay_view != UI_VIEW_NONE) {
        lv_obj_t *p = overlay_panel_by_view(s_active_overlay_view);
        return p && botbod_disp_snapshot_tile(p, dst, w, h, NULL);
    }
    if (s_active_page_idx == 0) {
        return capture_tile_snapshot_locked(0, dst);
    }
    lv_obj_t *tile = tile_obj_by_index(s_active_page_idx);
    return tile && botbod_disp_snapshot_tile(tile, dst, w, h, s_dot_bar);
}

static void open_overlay_view_ex_locked(ui_overlay_view_t view, bool animated) {
    stop_hw_transition_locked(false);
    ui_overlay_view_t prev_view = s_active_overlay_view;
    bool hw_snap_from = false;
    if (animated && s_comp_buf_a && s_comp_buf_b && s_canvas_w > 0 && s_canvas_h > 0) {
        hw_snap_from = capture_visual_screen_locked(s_comp_buf_a);
    }

    /* 若从旧叠加面板直切新叠加面板（如快捷面板→录音笔记卡）且走 LVGL 回退路径，
     * 保留旧面板作底直到新面板淡入完成再隐藏，彻底杜绝闪现底层主页精灵！ */
    bool keep_prev_under = animated && !hw_snap_from && (prev_view != UI_VIEW_NONE) && (prev_view != view);
    ui_overlay_view_t all_views[4] = {
        UI_VIEW_SHORTCUTS, UI_VIEW_CHATS, UI_VIEW_NOTES, UI_VIEW_SLIDE_CONFIRM
    };
    for (int i = 0; i < 4; ++i) {
        overlay_reset_visuals_locked(all_views[i]);
        lv_obj_t *p = overlay_panel_by_view(all_views[i]);
        if (p && all_views[i] != view && !(keep_prev_under && all_views[i] == prev_view)) {
            lv_obj_add_flag(p, LV_OBJ_FLAG_HIDDEN);
        }
    }
    s_overlay_prev_under = keep_prev_under ? prev_view : UI_VIEW_NONE;
    s_overlay_closing_view = UI_VIEW_NONE;
    s_active_overlay_view = view;
    s_comp_mode = COMP_NONE;
    s_tile_scrolling = false;
    botbod_avatar_set_worker_paused(true);
    if (s_voice_arc_opa > 0u || s_voice_arc_base) {
        voice_arc_release_locked();
    }

    lv_obj_t *new_panel = overlay_panel_by_view(view);
    if (view == UI_VIEW_SHORTCUTS && s_shortcuts_panel) {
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
            char bot_clean[BOTBOD_DISPLAY_NAME_MAX + 1] = "";
            botbod_ui_get_active_bot(NULL, 0, bot_name, sizeof(bot_name));
            ui_sanitize_display_text(bot_clean, sizeof(bot_clean), bot_name, false, true);
            lv_label_set_text(s_sc_status_lbl, bot_clean[0] ? bot_clean : "BotBod");
        }
        lv_obj_remove_flag(s_shortcuts_panel, LV_OBJ_FLAG_HIDDEN);
    } else if (view == UI_VIEW_CHATS && s_chats_panel) {
        if (s_chats_hdr) lv_label_set_text(s_chats_hdr, bb_tr(BB_STR_CHATS_HDR));
        rebuild_chats_view_locked();
        if (s_chats_list) lv_obj_scroll_to_y(s_chats_list, 0, LV_ANIM_OFF);
        lv_obj_remove_flag(s_chats_panel, LV_OBJ_FLAG_HIDDEN);
    } else if (view == UI_VIEW_NOTES && s_notes_panel) {
        uint64_t now_ms = (uint64_t)(esp_timer_get_time() / 1000LL);
        apply_notes_theme_locked();
        update_notes_visuals_locked(now_ms);
        lv_obj_remove_flag(s_notes_panel, LV_OBJ_FLAG_HIDDEN);
    } else if (view == UI_VIEW_SLIDE_CONFIRM && s_slide_panel) {
        lv_obj_remove_flag(s_slide_panel, LV_OBJ_FLAG_HIDDEN);
    }

    if (new_panel) {
        lv_obj_move_foreground(new_panel);
    }

    bool hw_started = false;
    if (hw_snap_from && new_panel) {
        bool hw_snap_to = botbod_disp_snapshot_tile(new_panel, s_comp_buf_b,
                                                    (int32_t)s_canvas_w, (int32_t)s_canvas_h, NULL);
        if (hw_snap_to) {
            botbod_disp_trans_kind_t kind = BOTBOD_TRANS_FADE_LIFT;
            if (view == UI_VIEW_SHORTCUTS) kind = BOTBOD_TRANS_SLIDE_UP;
            else if (view == UI_VIEW_CHATS) kind = BOTBOD_TRANS_SLIDE_DOWN;
            start_hw_transition_locked(kind, 230u, false);
            hw_started = true;
        }
    }

    if (animated && !hw_started && new_panel) {
        if (view == UI_VIEW_SHORTCUTS || view == UI_VIEW_CHATS) {
            int32_t from_ty = (view == UI_VIEW_SHORTCUTS) ? 136 : -136;
            lv_obj_set_style_translate_y(new_panel, from_ty, 0);
            lv_obj_set_style_opa(new_panel, 0, 0);
            lv_anim_t ay;
            lv_anim_init(&ay);
            lv_anim_set_var(&ay, new_panel);
            lv_anim_set_values(&ay, from_ty, 0);
            lv_anim_set_duration(&ay, 240);
            lv_anim_set_path_cb(&ay, lv_anim_path_ease_out);
            lv_anim_set_exec_cb(&ay, anim_set_translate_y_cb);
            lv_anim_start(&ay);

            lv_anim_t ao;
            lv_anim_init(&ao);
            lv_anim_set_var(&ao, new_panel);
            lv_anim_set_values(&ao, 0, 255);
            lv_anim_set_duration(&ao, 180);
            lv_anim_set_path_cb(&ao, lv_anim_path_ease_out);
            lv_anim_set_exec_cb(&ao, anim_set_opa_cb);
            lv_anim_set_completed_cb(&ao, overlay_open_done_cb);
            lv_anim_start(&ao);
        } else {
            lv_obj_set_style_opa(new_panel, 0, 0);
            lv_anim_t ao;
            lv_anim_init(&ao);
            lv_anim_set_var(&ao, new_panel);
            lv_anim_set_values(&ao, 0, 255);
            lv_anim_set_duration(&ao, 210);
            lv_anim_set_path_cb(&ao, lv_anim_path_ease_out);
            lv_anim_set_exec_cb(&ao, anim_set_opa_cb);
            lv_anim_set_completed_cb(&ao, overlay_open_done_cb);
            lv_anim_start(&ao);
            lv_obj_t *inner = (view == UI_VIEW_NOTES) ? s_notes_card : s_slide_col;
            if (inner) {
                int32_t dy = (view == UI_VIEW_NOTES) ? 34 : 28;
                lv_obj_set_style_translate_y(inner, dy, 0);
                lv_anim_t ay;
                lv_anim_init(&ay);
                lv_anim_set_var(&ay, inner);
                lv_anim_set_values(&ay, dy, 0);
                lv_anim_set_duration(&ay, 230);
                lv_anim_set_path_cb(&ay, lv_anim_path_ease_out);
                lv_anim_set_exec_cb(&ay, anim_set_translate_y_cb);
                lv_anim_start(&ay);
            }
        }
    }

    sync_island_visibility_locked();
    if (lv_screen_active()) {
        lv_obj_invalidate(lv_screen_active());
    }
    kick_refresh_now();
}

static void open_overlay_view_locked(ui_overlay_view_t view) {
    open_overlay_view_ex_locked(view, true);
}

static void close_overlay_view_ex_locked(bool animated) {
    stop_hw_transition_locked(false);
    if (s_overlay_prev_under != UI_VIEW_NONE) {
        lv_obj_t *old_u = overlay_panel_by_view(s_overlay_prev_under);
        overlay_reset_visuals_locked(s_overlay_prev_under);
        if (old_u) lv_obj_add_flag(old_u, LV_OBJ_FLAG_HIDDEN);
        s_overlay_prev_under = UI_VIEW_NONE;
    }
    if (s_notes_recording) {
        s_notes_recording = false;
        botbod_app_set_talking_from_ui(false);
        if (s_notes_elapsed_sec >= 1u) {
            char note_entry[96];
            snprintf(note_entry, sizeof(note_entry), bb_tr(BB_STR_TOAST_NOTE_SAVED_FMT),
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

    ui_overlay_view_t closing = s_active_overlay_view;
    lv_obj_t *panel = overlay_panel_by_view(closing);

    /* 真机 60 FPS 硬件双条带平滑退场：在隐藏旧面板前拍下起止双帧，全程 128 位 PIE 直出零掉帧 */
    if (animated && closing != UI_VIEW_NONE && panel && !lv_obj_has_flag(panel, LV_OBJ_FLAG_HIDDEN) &&
        s_comp_buf_a && s_comp_buf_b && s_canvas_w > 0 && s_canvas_h > 0) {
        int32_t w = (int32_t)s_canvas_w;
        int32_t h = (int32_t)s_canvas_h;
        bool ok_from = botbod_disp_snapshot_tile(panel, s_comp_buf_a, w, h, NULL);
        if (ok_from) {
            ui_overlay_view_t all_views[4] = {
                UI_VIEW_SHORTCUTS, UI_VIEW_CHATS, UI_VIEW_NOTES, UI_VIEW_SLIDE_CONFIRM
            };
            for (int i = 0; i < 4; ++i) {
                overlay_reset_visuals_locked(all_views[i]);
                lv_obj_t *p = overlay_panel_by_view(all_views[i]);
                if (p) lv_obj_add_flag(p, LV_OBJ_FLAG_HIDDEN);
            }
            s_active_overlay_view = UI_VIEW_NONE;
            s_overlay_closing_view = UI_VIEW_NONE;
            update_page_indicators_locked(s_active_page_idx);
            sync_island_visibility_locked();
            bool ok_to = capture_visual_screen_locked(s_comp_buf_b);
            if (ok_to) {
                botbod_disp_trans_kind_t exit_kind = BOTBOD_TRANS_FADE_DROP;
                if (closing == UI_VIEW_SHORTCUTS) exit_kind = BOTBOD_TRANS_EXIT_DOWN;
                else if (closing == UI_VIEW_CHATS) exit_kind = BOTBOD_TRANS_EXIT_UP;
                botbod_avatar_set_worker_paused(true);
                start_hw_transition_locked(exit_kind, 210u, true);
                return;
            }
            /* 极罕见目标快照失败：直接完成恢复，绝不卡死 */
            s_comp_home_force_full = true;
            botbod_avatar_set_worker_paused(s_active_page_idx != 0);
            if (s_tileview) lv_obj_invalidate(s_tileview);
            kick_refresh_now();
            return;
        }
    }

    s_active_overlay_view = UI_VIEW_NONE;
    if (!animated || closing == UI_VIEW_NONE || !panel || lv_obj_has_flag(panel, LV_OBJ_FLAG_HIDDEN)) {
        ui_overlay_view_t all_views[4] = {
            UI_VIEW_SHORTCUTS, UI_VIEW_CHATS, UI_VIEW_NOTES, UI_VIEW_SLIDE_CONFIRM
        };
        for (int i = 0; i < 4; ++i) {
            overlay_reset_visuals_locked(all_views[i]);
            lv_obj_t *p = overlay_panel_by_view(all_views[i]);
            if (p) lv_obj_add_flag(p, LV_OBJ_FLAG_HIDDEN);
        }
        s_overlay_closing_view = UI_VIEW_NONE;
        s_comp_home_force_full = true;
        botbod_avatar_set_worker_paused(s_active_page_idx != 0);
        update_page_indicators_locked(s_active_page_idx);
        sync_island_visibility_locked();
        if (s_tileview) {
            lv_obj_invalidate(s_tileview);
        }
        kick_refresh_now();
        return;
    }

    /* 清理旧退场，仅保留当前面板走 200 ms 原路反向平滑退场，完成后由回调隐藏并交还硬件合成器 */
    if (s_overlay_closing_view != UI_VIEW_NONE && s_overlay_closing_view != closing) {
        lv_obj_t *old_p = overlay_panel_by_view(s_overlay_closing_view);
        overlay_reset_visuals_locked(s_overlay_closing_view);
        if (old_p) lv_obj_add_flag(old_p, LV_OBJ_FLAG_HIDDEN);
    }
    s_overlay_closing_view = closing;
    lv_anim_delete(panel, anim_set_translate_y_cb);
    lv_anim_delete(panel, anim_set_opa_cb);
    int32_t cur_opa = (int32_t)lv_obj_get_style_opa(panel, LV_PART_MAIN);
    int32_t cur_ty = lv_obj_get_style_translate_y(panel, LV_PART_MAIN);

    if (closing == UI_VIEW_SHORTCUTS || closing == UI_VIEW_CHATS) {
        int32_t to_ty = (closing == UI_VIEW_SHORTCUTS) ? 136 : -136;
        lv_anim_t ay;
        lv_anim_init(&ay);
        lv_anim_set_var(&ay, panel);
        lv_anim_set_values(&ay, cur_ty, to_ty);
        lv_anim_set_duration(&ay, 200);
        lv_anim_set_path_cb(&ay, lv_anim_path_ease_in);
        lv_anim_set_exec_cb(&ay, anim_set_translate_y_cb);
        lv_anim_start(&ay);
    } else if (closing == UI_VIEW_NOTES && s_notes_card) {
        lv_anim_delete(s_notes_card, anim_set_translate_y_cb);
        int32_t c_ty = lv_obj_get_style_translate_y(s_notes_card, LV_PART_MAIN);
        lv_anim_t ay;
        lv_anim_init(&ay);
        lv_anim_set_var(&ay, s_notes_card);
        lv_anim_set_values(&ay, c_ty, 30);
        lv_anim_set_duration(&ay, 190);
        lv_anim_set_path_cb(&ay, lv_anim_path_ease_in);
        lv_anim_set_exec_cb(&ay, anim_set_translate_y_cb);
        lv_anim_start(&ay);
    } else if (closing == UI_VIEW_SLIDE_CONFIRM && s_slide_col) {
        lv_anim_delete(s_slide_col, anim_set_translate_y_cb);
        int32_t c_ty = lv_obj_get_style_translate_y(s_slide_col, LV_PART_MAIN);
        lv_anim_t ay;
        lv_anim_init(&ay);
        lv_anim_set_var(&ay, s_slide_col);
        lv_anim_set_values(&ay, c_ty, 26);
        lv_anim_set_duration(&ay, 190);
        lv_anim_set_path_cb(&ay, lv_anim_path_ease_in);
        lv_anim_set_exec_cb(&ay, anim_set_translate_y_cb);
        lv_anim_start(&ay);
    }

    lv_anim_t ao;
    lv_anim_init(&ao);
    lv_anim_set_var(&ao, panel);
    lv_anim_set_values(&ao, cur_opa, 0);
    lv_anim_set_duration(&ao, 200);
    lv_anim_set_path_cb(&ao, lv_anim_path_ease_in);
    lv_anim_set_exec_cb(&ao, anim_set_opa_cb);
    lv_anim_set_completed_cb(&ao, overlay_close_done_cb);
    lv_anim_start(&ao);

    update_page_indicators_locked(s_active_page_idx);
    sync_island_visibility_locked();
    kick_refresh_now();
}

static void close_overlay_view_locked(void) {
    close_overlay_view_ex_locked(true);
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
    lv_obj_set_ext_click_area(s_top_pill, 18);
    lv_obj_add_event_cb(s_top_pill, on_top_pill_clicked_cb, LV_EVENT_CLICKED, NULL);

    s_status_dot = make_dot(s_top_pill, 8, ui_accent());
    s_top_pill_label = make_label(s_top_pill, "BotBod", font_16(), UI_COL_TEXT);
    lv_label_set_long_mode(s_top_pill_label, LV_LABEL_LONG_MODE_DOTS);
    lv_obj_set_height(s_top_pill_label, 22);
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
    char trial_ttl[48];
    snprintf(trial_ttl, sizeof(trial_ttl), bb_tr(BB_STR_TRIAL_80_TITLE_FMT), 15);
    s_trial_ttl_lbl = make_label(s_trial_badge, trial_ttl, font_16(), ui_accent());

    s_trial_desc_lbl = make_label(
        s_trial_card,
        bb_tr(BB_STR_TRIAL_80_DESC),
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
    s_trial_keep_lbl = make_label(s_trial_keep_btn, bb_tr(BB_STR_TRIAL_80_KEEP), font_18(), ui_on_accent());
    lv_obj_center(s_trial_keep_lbl);
    lv_obj_add_event_cb(s_trial_keep_btn, on_trial_keep_cb, LV_EVENT_CLICKED, NULL);

    lv_obj_t *btn_rev = lv_button_create(trial_btns);
    lv_obj_remove_style_all(btn_rev);
    lv_obj_set_width(btn_rev, lv_pct(100));
    lv_obj_set_height(btn_rev, 42);
    lv_obj_set_style_radius(btn_rev, LV_RADIUS_CIRCLE, 0);
    apply_press_feedback(btn_rev, 0x242630u, 0x323542u);
    s_trial_rev_lbl = make_label(btn_rev, bb_tr(BB_STR_TRIAL_80_REVERT), font_16(), UI_COL_SUBTEXT);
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
    botbod_lang_t lang = en ? BOTBOD_LANG_EN : BOTBOD_LANG_ZH_CN;
    if (risk && strcmp(risk, "high") == 0) return bb_tr_lang(BB_STR_RISK_HIGH, lang);
    if (risk && strcmp(risk, "medium") == 0) return bb_tr_lang(BB_STR_RISK_MEDIUM, lang);
    return bb_tr_lang(BB_STR_RISK_CONFIRM, lang);
}

static void localize_approval_option(const char *raw, int idx, int total, bool en,
                                     char *out, size_t cap) {
    botbod_lang_t lang = en ? BOTBOD_LANG_EN : BOTBOD_LANG_ZH_CN;
    if (!raw || !raw[0]) {
        snprintf(out, cap, "%s", bb_tr_lang((idx == 0) ? BB_STR_APPROVE : BB_STR_DENY, lang));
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
    /* 清理旧式按键后缀如 " [BOOT]" / " [PWR]" 让触摸按钮文案更纯净，并严守 UTF-8 码点边界 */
    const char *brk = strstr(raw, " [");
    if (brk && brk > raw) {
        size_t prefix_len = (size_t)(brk - raw);
        size_t limit_cap = (prefix_len + 1u < cap) ? (prefix_len + 1u) : cap;
        (void)ui_sanitize_display_text(out, limit_cap, raw, false, false);
        return;
    }
    (void)total;
    (void)ui_sanitize_display_text(out, cap, raw, false, true);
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
        char sum_buf[288];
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

    if (item->submitting) {
        /* 已提交裁决，等待中枢回执期间禁止重复操作并展示提交中状态 */
        lv_obj_t *sub_lbl = make_label(btn_box, bb_tr(BB_STR_TOAST_APPROVAL_SUBMITTING),
                                       font_18(), ui_accent());
        lv_obj_set_width(sub_lbl, lv_pct(100));
        lv_obj_set_style_text_align(sub_lbl, LV_TEXT_ALIGN_CENTER, 0);
        lv_obj_scroll_to_y(s_approval_card, 0, LV_ANIM_OFF);
        return;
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
        lv_obj_set_style_max_height(blbl, compact ? 22 : 26, 0);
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
    if (s_lbl_settings_hdr) lv_label_set_text(s_lbl_settings_hdr, bb_tr(BB_STR_SETTINGS_HDR));
    if (s_lbl_root_conn) lv_label_set_text(s_lbl_root_conn, bb_tr(BB_STR_ROOT_CONNECTIVITY));
    if (s_lbl_root_disp) lv_label_set_text(s_lbl_root_disp, bb_tr(BB_STR_ROOT_DISPLAY_SOUND));
    if (s_lbl_root_pers) lv_label_set_text(s_lbl_root_pers, bb_tr(BB_STR_ROOT_PERSONALIZE));
    if (s_lbl_root_dev) lv_label_set_text(s_lbl_root_dev, bb_tr(BB_STR_ROOT_DEVICE));
    if (s_lbl_root_agents) lv_label_set_text(s_lbl_root_agents, bb_tr(BB_STR_ROOT_AGENTS));

    /* 2. 二级子页顶部返回标题 */
    if (s_lbl_sub_conn_hdr) lv_label_set_text(s_lbl_sub_conn_hdr, bb_tr(BB_STR_SUB_CONNECTIVITY_HDR));
    if (s_lbl_sub_disp_hdr) lv_label_set_text(s_lbl_sub_disp_hdr, bb_tr(BB_STR_SUB_DISPLAY_HDR));
    if (s_lbl_sub_pers_hdr) lv_label_set_text(s_lbl_sub_pers_hdr, bb_tr(BB_STR_SUB_PERSONALIZE_HDR));
    if (s_lbl_sub_dev_hdr) lv_label_set_text(s_lbl_sub_dev_hdr, bb_tr(BB_STR_SUB_DEVICE_HDR));
    if (s_lbl_sub_wardrobe_hdr) lv_label_set_text(s_lbl_sub_wardrobe_hdr, bb_tr(BB_STR_SUB_WARDROBE_HDR));

    /* 3. 显示与声音子页 */
    char vbuf[64];
    int br = botbod_board_get_brightness();
    if (s_slider_brightness) lv_slider_set_value(s_slider_brightness, br, LV_ANIM_OFF);
    if (s_lbl_brightness_name) lv_label_set_text(s_lbl_brightness_name, bb_tr(BB_STR_BRIGHTNESS));
    if (s_lbl_brightness_val) {
        snprintf(vbuf, sizeof(vbuf), "%d%%", br);
        lv_label_set_text(s_lbl_brightness_val, vbuf);
    }

    int vol = botbod_board_get_volume();
    if (s_slider_volume) lv_slider_set_value(s_slider_volume, vol, LV_ANIM_OFF);
    if (s_lbl_volume_name) lv_label_set_text(s_lbl_volume_name, bb_tr(BB_STR_VOLUME));
    if (s_lbl_volume_val) {
        snprintf(vbuf, sizeof(vbuf), "%d%%", vol);
        lv_label_set_text(s_lbl_volume_val, vbuf);
    }

    int mg = botbod_board_get_mic_gain();
    if (s_slider_mic) lv_slider_set_value(s_slider_mic, mg, LV_ANIM_OFF);
    if (s_lbl_mic_name) lv_label_set_text(s_lbl_mic_name, bb_tr(BB_STR_MIC_GAIN));
    if (s_lbl_mic_val) {
        snprintf(vbuf, sizeof(vbuf), "%d dB", mg);
        lv_label_set_text(s_lbl_mic_val, vbuf);
    }

    if (s_lbl_speaker) lv_label_set_text(s_lbl_speaker, bb_tr(BB_STR_SPEAKER));
    if (s_lbl_speaker_sub) lv_label_set_text(s_lbl_speaker_sub, bb_tr(BB_STR_SPEAKER_SUB));
    if (s_sw_speaker) {
        if (botbod_board_get_speaker_enabled()) lv_obj_add_state(s_sw_speaker, LV_STATE_CHECKED);
        else lv_obj_remove_state(s_sw_speaker, LV_STATE_CHECKED);
    }

    if (s_lbl_mic_mute) lv_label_set_text(s_lbl_mic_mute, bb_tr(BB_STR_MIC_MUTE));
    if (s_lbl_mic_mute_sub) lv_label_set_text(s_lbl_mic_mute_sub, bb_tr(BB_STR_MIC_MUTE_SUB));
    if (s_sw_mic_mute) {
        if (botbod_app_get_mic_muted()) lv_obj_add_state(s_sw_mic_mute, LV_STATE_CHECKED);
        else lv_obj_remove_state(s_sw_mic_mute, LV_STATE_CHECKED);
    }

    if (s_lbl_sleep_hdr) lv_label_set_text(s_lbl_sleep_hdr, bb_tr(BB_STR_SCREEN_TIMEOUT));
    if (s_lbl_sleep_sub) lv_label_set_text(s_lbl_sleep_sub, bb_tr(BB_STR_SCREEN_TIMEOUT_SUB));
    update_sleep_dots_locked(botbod_app_get_sleep_sec());

    if (s_lbl_qspi_title) lv_label_set_text(s_lbl_qspi_title, bb_tr(BB_STR_DISPLAY_BUS));
    if (s_btn_qspi_lbl) {
        format_qspi_value(vbuf, sizeof(vbuf));
        lv_label_set_text(s_btn_qspi_lbl, vbuf);
    }

    /* 4. 连接子页 */
    if (s_lbl_conn_wifi_k) lv_label_set_text(s_lbl_conn_wifi_k, "Wi-Fi");
    if (s_lbl_conn_hub_k) lv_label_set_text(s_lbl_conn_hub_k, bb_tr(BB_STR_CONN_HUB_LINK));
    if (s_lbl_conn_url_k) lv_label_set_text(s_lbl_conn_url_k, bb_tr(BB_STR_CONN_HUB_URL));
    if (s_lbl_conn_node_k) lv_label_set_text(s_lbl_conn_node_k, bb_tr(BB_STR_CONN_NODE_ID));
    if (s_lbl_dnd) lv_label_set_text(s_lbl_dnd, bb_tr(BB_STR_DND));
    if (s_lbl_dnd_sub) lv_label_set_text(s_lbl_dnd_sub, bb_tr(BB_STR_DND_SUB));
    if (s_sw_dnd) {
        if (botbod_app_get_dnd()) lv_obj_add_state(s_sw_dnd, LV_STATE_CHECKED);
        else lv_obj_remove_state(s_sw_dnd, LV_STATE_CHECKED);
    }

    /* 5. 个性化子页 */
    if (s_lbl_theme_hdr) lv_label_set_text(s_lbl_theme_hdr, bb_tr(BB_STR_THEME_HDR));
    if (s_lbl_theme_sub) {
        int ti = (s_theme_idx >= 0 && s_theme_idx < BOTBOD_THEME_COUNT) ? s_theme_idx : 0;
        snprintf(vbuf, sizeof(vbuf), bb_tr(BB_STR_THEME_COLOR_FMT), bb_tr(k_themes[ti].name_id));
        lv_label_set_text(s_lbl_theme_sub, vbuf);
    }
    update_theme_wheel_locked();

    if (s_lbl_avatar_title) lv_label_set_text(s_lbl_avatar_title, bb_tr(BB_STR_AVATAR));
    if (s_btn_avatar_lbl) {
        format_avatar_value(botbod_avatar_get_pack(), vbuf, sizeof(vbuf));
        lv_label_set_text(s_btn_avatar_lbl, vbuf);
    }
    if (s_lbl_wardrobe_title) lv_label_set_text(s_lbl_wardrobe_title, bb_tr(BB_STR_WARDROBE));
    if (s_btn_wardrobe_lbl) {
        botbod_wardrobe_format_summary(vbuf, sizeof(vbuf), en);
        lv_label_set_text(s_btn_wardrobe_lbl, vbuf);
    }
    botbod_wardrobe_state_t wd_cur;
    botbod_wardrobe_get_state(&wd_cur);
    char wd_custom[BOTBOD_OUTFIT_NAME_MAX] = "";
    botbod_wardrobe_get_custom_status(wd_custom, sizeof(wd_custom), en);
    if (s_wd_custom_row) {
        if (wd_custom[0] != '\0') {
            lv_obj_remove_flag(s_wd_custom_row, LV_OBJ_FLAG_HIDDEN);
            if (s_lbl_wd_custom_k) lv_label_set_text(s_lbl_wd_custom_k, bb_tr(BB_STR_WD_AI_STUDIO));
            if (s_lbl_wd_custom_v) lv_label_set_text(s_lbl_wd_custom_v, wd_custom);
        } else {
            lv_obj_add_flag(s_wd_custom_row, LV_OBJ_FLAG_HIDDEN);
        }
    }
    if (s_wd_seen_rev != botbod_wardrobe_get_catalog_rev() ||
        strcmp(s_wd_seen_outfit_id, wd_cur.outfit_id) != 0 ||
        s_wd_seen_lang_en != en) {
        rebuild_wardrobe_outfits_locked();
    }
    if (s_lbl_wd_fx_k) lv_label_set_text(s_lbl_wd_fx_k, bb_tr(BB_STR_WD_ATMOSPHERE));
    if (s_lbl_wd_fx_v) lv_label_set_text(s_lbl_wd_fx_v, botbod_wardrobe_effect_label(wd_cur.effect, en));
    if (s_lbl_wd_auto) lv_label_set_text(s_lbl_wd_auto, bb_tr(BB_STR_WD_AUTO));
    if (s_lbl_wd_auto_sub) {
        lv_label_set_text(s_lbl_wd_auto_sub, bb_tr(BB_STR_WD_AUTO_SUB));
    }
    if (s_sw_wd_auto) {
        if (wd_cur.auto_enabled) lv_obj_add_state(s_sw_wd_auto, LV_STATE_CHECKED);
        else lv_obj_remove_state(s_sw_wd_auto, LV_STATE_CHECKED);
    }
    if (s_lbl_demo) lv_label_set_text(s_lbl_demo, bb_tr(BB_STR_DEMO));
    if (s_lbl_demo_sub) lv_label_set_text(s_lbl_demo_sub, bb_tr(BB_STR_DEMO_SUB));
    if (s_sw_demo) {
        if (botbod_avatar_is_demo_mode()) lv_obj_add_state(s_sw_demo, LV_STATE_CHECKED);
        else lv_obj_remove_state(s_sw_demo, LV_STATE_CHECKED);
    }
    if (s_lbl_lang_title) lv_label_set_text(s_lbl_lang_title, bb_tr(BB_STR_LANGUAGE));
    if (s_btn_lang_lbl) {
        format_lang_value(vbuf, sizeof(vbuf));
        lv_label_set_text(s_btn_lang_lbl, vbuf);
    }

    /* 6. 设备子页 */
    if (s_lbl_dev_fw_k) lv_label_set_text(s_lbl_dev_fw_k, bb_tr(BB_STR_ABOUT_DEVICE));
    if (s_btn_reboot_lbl) lv_label_set_text(s_btn_reboot_lbl, bb_tr(BB_STR_POWER));
    if (s_btn_reboot_sub) lv_label_set_text(s_btn_reboot_sub, bb_tr(BB_STR_POWER_SUB));
    if (s_btn_reset_lbl) lv_label_set_text(s_btn_reset_lbl, bb_tr(BB_STR_RESET_DEVICE));
    if (s_btn_reset_sub) lv_label_set_text(s_btn_reset_sub, bb_tr(BB_STR_RESET_DEVICE_SUB));

    /* 7. 智能体与设备状态页（Page 2） */
    if (s_lbl_bots_hdr) lv_label_set_text(s_lbl_bots_hdr, bb_tr(BB_STR_AGENTS_HDR));
    if (s_lbl_info_hdr) lv_label_set_text(s_lbl_info_hdr, bb_tr(BB_STR_DEVICE_STATUS_HDR));
    if (s_info_k_wifi) lv_label_set_text(s_info_k_wifi, "Wi-Fi");
    if (s_info_k_hub) lv_label_set_text(s_info_k_hub, bb_tr(BB_STR_INFO_HUB));
    if (s_info_k_node) lv_label_set_text(s_info_k_node, bb_tr(BB_STR_INFO_NODE));
    if (s_info_k_url) lv_label_set_text(s_info_k_url, bb_tr(BB_STR_INFO_URL));
    if (s_info_k_fw) lv_label_set_text(s_info_k_fw, bb_tr(BB_STR_INFO_FW));
    if (s_btn_bots_home_lbl) lv_label_set_text(s_btn_bots_home_lbl, bb_tr(BB_STR_BACK_TO_HOME));

    /* 8. P2 视图与 80 MHz 弹窗多语言实时联动 */
    if (s_chats_hdr) lv_label_set_text(s_chats_hdr, bb_tr(BB_STR_CHATS_HDR));
    if (s_notes_hint_lbl) lv_label_set_text(s_notes_hint_lbl, bb_tr(BB_STR_NOTES_HINT));
    if (s_trial_desc_lbl) lv_label_set_text(s_trial_desc_lbl, bb_tr(BB_STR_TRIAL_80_DESC));
    if (s_trial_keep_lbl) lv_label_set_text(s_trial_keep_lbl, bb_tr(BB_STR_TRIAL_80_KEEP));
    if (s_trial_rev_lbl) lv_label_set_text(s_trial_rev_lbl, bb_tr(BB_STR_TRIAL_80_REVERT));
    if (s_slide_title) {
        lv_label_set_text(s_slide_title, bb_tr(s_slide_is_reset ? BB_STR_RESET_DEVICE : BB_STR_POWER));
    }
    if (s_slide_sub) {
        lv_label_set_text(s_slide_sub, bb_tr(s_slide_is_reset ? BB_STR_SLIDE_RESET_SUB : BB_STR_SLIDE_REBOOT_SUB));
    }
    if (s_slide_hint) {
        lv_label_set_text(s_slide_hint, bb_tr(s_slide_is_reset ? BB_STR_SLIDE_TO_RESET : BB_STR_SLIDE_TO_REBOOT));
    }
    if (s_slide_cancel_lbl) lv_label_set_text(s_slide_cancel_lbl, bb_tr(BB_STR_CANCEL));
    if (s_active_overlay_view == UI_VIEW_CHATS) {
        rebuild_chats_view_locked();
    } else if (s_active_overlay_view == UI_VIEW_NOTES) {
        update_notes_visuals_locked((uint64_t)(esp_timer_get_time() / 1000LL));
    }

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

    if (s_active_overlay_view != UI_VIEW_NONE || s_overlay_closing_view != UI_VIEW_NONE ||
        s_hw_trans_active) {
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
    /* 双向错峰防撞：回复卡淡入前等声波 85ms 速退，重新按启语音时声波也等回复卡 100ms 速退清零后再柔和淡入 */
    bool sub_blocking_arc = s_reply_card_mode || (s_sub_render_card_mode && s_sub_opa > 0u);
    bool arc_changed = voice_arc_step_locked(now_ms, !overlay_open && !sub_blocking_arc);
    bool wd_anim_changed = botbod_wardrobe_tick(now_ms);
    if (!overlay_open && (wd_anim_changed || botbod_wardrobe_has_active_effect() ||
                          botbod_wardrobe_has_pending_dirty())) {
        arc_changed = true;
    }
    bool compose_anim_changed = !overlay_open && step_home_compose_anim_locked(now_ms);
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
#ifndef ESP_PLATFORM
            sync_home_canvas_pos_locked();
#endif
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
            botbod_board_get_audio_level(),
            botbod_app_is_talking() ||
            (botbod_net_is_voice_session_open() && !botbod_net_is_voice_session_echo_gated()),
            &off_q8, dirty_rects, 8, &full_redraw);
        if (off_q8 != s_last_canvas_offset_y_q8) {
            s_last_canvas_offset_y_q8 = off_q8;
            sync_home_canvas_pos_locked();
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

    if (need_present && y0 <= y1) {
        if (s_avatar_mini_scale_q8 < 256u) {
            int32_t my0 = s_avatar_mini_cy + (((y0 - 233) * (int32_t)s_avatar_mini_scale_q8) >> 8) - 2;
            int32_t my1 = s_avatar_mini_cy + (((y1 - 233) * (int32_t)s_avatar_mini_scale_q8) >> 8) + 2;
            if (my0 < 0) my0 = 0;
            if (my1 >= (int32_t)s_canvas_h) my1 = (int32_t)s_canvas_h - 1;
            y0 = my0;
            y1 = my1;
        } else if (s_home_shift_y != 0) {
            y0 += s_home_shift_y;
            y1 += s_home_shift_y;
            if (y0 < 0) y0 = 0;
            if (y1 >= (int32_t)s_canvas_h) y1 = (int32_t)s_canvas_h - 1;
        }
    }

    /* 精灵构图垂直平滑过渡或微缩托底过渡期间：全包络合并清零上下沿残影 */
    bool mini_moved = (s_avatar_mini_scale_q8 != s_avatar_mini_prev_scale_q8) || s_avatar_mini_animating;
    bool shift_moved = (s_home_shift_y != s_home_shift_prev_y) || mini_moved;
    if (mini_moved) {
        y0 = 0;
        y1 = (int32_t)s_canvas_h - 1;
        s_comp_home_force_full = true;
    } else if (shift_moved) {
        int32_t by0 = 0, by1 = (int32_t)s_canvas_h - 1;
        if (!botbod_avatar_get_active_y_bounds(&by0, &by1)) {
            by0 = 0;
            by1 = (int32_t)s_canvas_h - 1;
        }
        int32_t min_s = (s_home_shift_y < s_home_shift_prev_y) ? s_home_shift_y : s_home_shift_prev_y;
        int32_t max_s = (s_home_shift_y > s_home_shift_prev_y) ? s_home_shift_y : s_home_shift_prev_y;
        int32_t sy0 = by0 + min_s - 2;
        int32_t sy1 = by1 + max_s + 2;
        if (sy0 < 0) sy0 = 0;
        if (sy1 >= (int32_t)s_canvas_h) sy1 = (int32_t)s_canvas_h - 1;
        if (sy0 < y0) y0 = sy0;
        if (sy1 > y1) y1 = sy1;
    }

    /* 后台 60 FPS 精灵工作线程稳定出帧期间（<28ms），构图平移/淡入淡出/声波统一搭乘精灵主帧锁相合发，
     * 严防单 TE 周期内抢发双帧撞扫描线导致撕裂；线程静置或主机仿真时立即独发保持 60 FPS 丝滑 */
    bool allow_aux_solo = true;
    if (!need_present && !s_comp_home_force_full &&
        botbod_avatar_is_worker_running() &&
        s_last_worker_frame_ms > 0 && now_ms >= s_last_worker_frame_ms &&
        (now_ms - s_last_worker_frame_ms) < 28ULL) {
        allow_aux_solo = false;
    }

    if (need_present || ((compose_anim_changed || shift_moved || arc_changed) && allow_aux_solo) ||
        s_comp_home_force_full) {
        if ((need_present || shift_moved) && y0 <= y1) {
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
    /* 306 px 偶对称圆屏安全宽（466 屏下精确居中 x0=80 偶数，与硬件合成器 dst_x0&~1 零偏差绝不跳动） */
    s_comp_list_w = 306;
    s_comp_list_x0 = (((int32_t)w - s_comp_list_w) / 2) & ~1;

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
        (void)ui_sanitize_display_text(s_pending_subtitle, sizeof(s_pending_subtitle), text, true, true);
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
    char clean[256];
    if (ui_sanitize_display_text(clean, sizeof(clean), text, true, true) == 0u) {
        return;
    }
    sub_lock();
    if (s_chat_hist) {
        /* 避免连续完全重复刷入历史记录 */
        if (s_chat_hist_count > 0 &&
            s_chat_hist[s_chat_hist_count - 1].is_user == is_user &&
            strcmp(s_chat_hist[s_chat_hist_count - 1].text, clean) == 0) {
            sub_unlock();
            return;
        }
        if (s_chat_hist_count >= BOTBOD_CHAT_HIST_CAP) {
            memmove(&s_chat_hist[0], &s_chat_hist[1],
                    (BOTBOD_CHAT_HIST_CAP - 1) * sizeof(botbod_chat_entry_t));
            s_chat_hist_count = BOTBOD_CHAT_HIST_CAP - 1;
        }
        s_chat_hist[s_chat_hist_count].is_user = is_user;
        (void)botbod_utf8_copy(s_chat_hist[s_chat_hist_count].text,
                               sizeof(s_chat_hist[s_chat_hist_count].text), clean);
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

/* 无线换装启动时由后台安全请求切回主页，全屏呈现 60 FPS 魔法星光变身转场 */
void botbod_ui_menu_goto_home_for_transform(void) {
    atomic_store(&s_goto_home_transform_pending, true);
    botbod_disp_wake_lvgl();
}

/* 用户主动按停声键打断播报时，保留圆屏当前回复摘要与已读位置，不隐藏也不自动乱翻页 */
void botbod_ui_menu_keep_reply_summary_on_stop(void) {
    atomic_store(&s_reply_hold_after_stop_pending, true);
    botbod_disp_wake_lvgl();
}

/* 更新主动消息轻量待阅计数与最新待办摘要；wake_ui=false（夜间休眠免打扰）绝不唤醒屏幕或强刷 */
void botbod_ui_menu_set_proactive_notice(const botbod_proactive_notice_t *notice, bool wake_ui) {
    sub_lock();
    if (notice) {
        s_proactive_notice = *notice;
        s_proactive_notice.unread = (s_proactive_notice.badge_count > 0u);
    } else {
        memset(&s_proactive_notice, 0, sizeof(s_proactive_notice));
    }
    s_proactive_dirty = true;
    sub_unlock();
    if (wake_ui) {
        botbod_disp_wake_lvgl();
    }
}

bool botbod_ui_menu_get_proactive_notice(botbod_proactive_notice_t *out) {
    if (!out) {
        return false;
    }
    sub_lock();
    *out = s_proactive_notice;
    bool has = (s_proactive_notice.unread ||
                s_proactive_notice.notice_id[0] != '\0' ||
                s_proactive_notice.title[0] != '\0' ||
                s_proactive_notice.summary[0] != '\0');
    sub_unlock();
    return has;
}

uint32_t botbod_ui_menu_get_proactive_badge_count(void) {
    uint32_t cnt = 0u;
    sub_lock();
    cnt = s_proactive_notice.badge_count;
    sub_unlock();
    return cnt;
}

void botbod_ui_menu_clear_proactive_badge(void) {
    sub_lock();
    s_proactive_notice.badge_count = 0u;
    s_proactive_notice.unread = false;
    s_proactive_dirty = true;
    sub_unlock();
}

/* 主页常态顶栏轻量待阅徽标同步（休眠期间静默跳过，亮屏无干扰展示，点按展开最新摘要） */
static void sync_proactive_badge_pill_locked(bool asleep) {
    if (asleep || !s_top_pill || !s_top_pill_label) {
        return;
    }
    botbod_proactive_notice_t snap;
    bool dirty = false;
    sub_lock();
    snap = s_proactive_notice;
    dirty = s_proactive_dirty;
    s_proactive_dirty = false;
    sub_unlock();

    bool want_badge = (snap.badge_count > 0u &&
                       s_active_page_idx == 0 && !s_tile_scrolling &&
                       s_comp_mode == COMP_NONE && s_active_overlay_view == UI_VIEW_NONE &&
                       !s_reply_card_mode && !s_thinking_auto_shown &&
                       !s_island_expanded && !s_pill_anim_active &&
                       !botbod_ui_has_approval());
    if (want_badge) {
        if (!s_proactive_pill_shown || dirty) {
            char badge_txt[32];
            if (ui_is_en()) {
                snprintf(badge_txt, sizeof(badge_txt), "%lu Unread", (unsigned long)snap.badge_count);
            } else {
                snprintf(badge_txt, sizeof(badge_txt), "待阅 %lu", (unsigned long)snap.badge_count);
            }
            uint32_t dot_col = (strcmp(snap.urgency, "critical") == 0 ||
                                strcmp(snap.urgency, "high") == 0)
                                   ? UI_COL_DANGER
                                   : ui_accent();
            if (s_status_dot) {
                lv_obj_set_style_bg_color(s_status_dot, lv_color_hex(dot_col), 0);
            }
            lv_label_set_text(s_top_pill_label, badge_txt);
            int32_t tw = measure_island_width_for_text(badge_txt, 96, 180);
            lv_obj_set_width(s_top_pill, tw);
            lv_obj_set_style_border_width(s_top_pill, 0, 0);
            lv_obj_align(s_top_pill, LV_ALIGN_TOP_MID, 0, 26);
            lv_obj_remove_flag(s_top_pill, LV_OBJ_FLAG_HIDDEN);
            lv_obj_add_flag(s_top_pill, LV_OBJ_FLAG_CLICKABLE);
            lv_obj_move_foreground(s_top_pill);
            s_proactive_pill_shown = true;
            s_comp_pill_dirty = true;
            s_comp_home_force_full = true;
            kick_refresh_now();
        }
    } else if (s_proactive_pill_shown) {
        s_proactive_pill_shown = false;
        if (!s_island_expanded && !s_pill_anim_active) {
            lv_obj_add_flag(s_top_pill, LV_OBJ_FLAG_HIDDEN);
            s_comp_home_force_full = true;
            kick_refresh_now();
        }
    }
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
        snprintf(wifi_str, sizeof(wifi_str), "%s", bb_tr(BB_STR_STATE_CONNECTED));
    } else if (softap_on) {
        char safe_ssid[40];
        ui_sanitize_display_text(safe_ssid, sizeof(safe_ssid), botbod_softap_get_ssid(), false, false);
        snprintf(wifi_str, sizeof(wifi_str), "%s · 192.168.4.1", safe_ssid);
        botbod_utf8_trim_tail_inplace(wifi_str, sizeof(wifi_str));
    } else {
        snprintf(wifi_str, sizeof(wifi_str), "%s", bb_tr(BB_STR_STATE_OFFLINE));
    }

    const char *hub_str = ws_ok ? bb_tr(BB_STR_STATE_ONLINE)
                                : (softap_on ? bb_tr(BB_STR_STATE_PORTAL_READY)
                                             : bb_tr(BB_STR_STATE_DISCONNECTED));
    uint32_t hub_dot_col = ws_ok ? UI_COL_SUCCESS : (softap_on ? ui_accent() : UI_COL_DIM);

    char fw_str[64];
    snprintf(fw_str, sizeof(fw_str), "v%s · %uMHz", fw_ver ? fw_ver : "0.3.0", (unsigned)qspi_mhz);

    char sig[384];
    snprintf(sig, sizeof(sig), "%d|%d|%d|%s|%s|%s|%s",
             en ? 1 : 0, wifi_ok ? 1 : 0, ws_ok ? 1 : 0,
             wifi_str, hub_str, hub_url, fw_str);
    if (strcmp(sig, s_last_info_sig) == 0) {
        return;
    }
    snprintf(s_last_info_sig, sizeof(s_last_info_sig), "%s", sig);

    char safe_node[BOTBOD_NODE_ID_MAX + 1] = "";
    char safe_url[BOTBOD_HUB_URL_MAX] = "";
    ui_sanitize_display_text(safe_node, sizeof(safe_node), (node_id && node_id[0]) ? node_id : "-", false, false);
    ui_sanitize_display_text(safe_url, sizeof(safe_url),
                             hub_url[0] ? hub_url : (softap_on ? "http://192.168.4.1" : "-"), false, false);

    /* 同步 Page 2 状态卡 */
    if (s_info_v_wifi) lv_label_set_text(s_info_v_wifi, wifi_str);
    if (s_info_v_hub) lv_label_set_text(s_info_v_hub, hub_str);
    if (s_info_dot_hub) lv_obj_set_style_bg_color(s_info_dot_hub, lv_color_hex(hub_dot_col), 0);
    if (s_info_v_node) lv_label_set_text(s_info_v_node, safe_node[0] ? safe_node : "-");
    if (s_info_v_url) lv_label_set_text(s_info_v_url, safe_url[0] ? safe_url : "-");
    if (s_info_v_fw) lv_label_set_text(s_info_v_fw, fw_str);

    /* 同步二级连接子页与设备子页 */
    if (s_lbl_conn_wifi_v) lv_label_set_text(s_lbl_conn_wifi_v, wifi_str);
    if (s_lbl_conn_hub_v) lv_label_set_text(s_lbl_conn_hub_v, hub_str);
    if (s_lbl_conn_url_v) lv_label_set_text(s_lbl_conn_url_v, hub_url[0] ? safe_url : (softap_on ? "192.168.4.1" : "-"));
    if (s_lbl_conn_node_v) lv_label_set_text(s_lbl_conn_node_v, safe_node[0] ? safe_node : "-");
    if (s_lbl_dev_fw_v) lv_label_set_text(s_lbl_dev_fw_v, fw_str);

    /* 同步快捷面板 Wi-Fi 图标 */
    if (s_sc_ico_wifi) {
        recolor_icon(s_sc_ico_wifi, wifi_ok ? UI_COL_TEXT : UI_COL_DIM);
    }
    s_comp_snap_settings_dirty = true;
    s_comp_snap_bots_dirty = true;
}

void botbod_ui_menu_tick(uint64_t now_ms, bool asleep) {
    /* 0. 消费无线魔法变身切回主页请求（高危审批弹窗期间绝不打断审批） */
    if (atomic_exchange(&s_goto_home_transform_pending, false)) {
        if (!botbod_ui_has_approval()) {
            close_overlay_view_ex_locked(false);
            set_settings_subpage_ex_locked(SETTINGS_SUB_ROOT, false);
            goto_page_index(0, LV_ANIM_OFF);
            s_comp_home_force_full = true;
        }
    }

    /* 1. 消费非主页短按 PWR 分层返回事件（80 MHz 弹窗优先安全回退 40 MHz） */
    if (atomic_exchange(&s_back_btn_pending, false)) {
        botbod_app_poke_activity();
        if (s_trial_overlay && !lv_obj_has_flag(s_trial_overlay, LV_OBJ_FLAG_HIDDEN)) {
            on_trial_revert_cb(NULL);
        } else if (s_active_overlay_view != UI_VIEW_NONE) {
            close_overlay_view_locked();
        } else if (s_active_page_idx == 1 && s_settings_subpage == SETTINGS_SUB_WARDROBE) {
            set_settings_subpage_locked(SETTINGS_SUB_PERSONAL);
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
        botbod_lang_t parsed = BOTBOD_LANG_ZH_CN;
        if (botbod_i18n_parse_code(cur_lang, &parsed)) {
            botbod_i18n_set_lang(parsed);
        }
        s_approval_relocalize_pending = true;
        s_seen_bots_rev = 0;
        s_sc_seen_notice_badge = 0xFFFFFFFFu;
        sub_lock();
        s_proactive_dirty = true;
        sub_unlock();
        sync_settings_widgets_locked();
    } else if (atomic_exchange(&s_settings_dirty, false)) {
        sync_settings_widgets_locked();
    }

    /* 4. 实时刷新快捷面板大字时钟、轻量待阅提示与全主题色录音笔记计时/声波 */
    if (s_active_overlay_view == UI_VIEW_SHORTCUTS && s_sc_clock_lbl) {
        char clk[16] = "08:53";
        (void)botbod_app_get_clock_str(clk, sizeof(clk));
        if (strcmp(clk, s_last_clock_str) != 0) {
            snprintf(s_last_clock_str, sizeof(s_last_clock_str), "%s", clk);
            lv_label_set_text(s_sc_clock_lbl, clk);
        }
        if (s_sc_status_lbl) {
            botbod_proactive_notice_t pn;
            (void)botbod_ui_menu_get_proactive_notice(&pn);
            if (pn.badge_count != s_sc_seen_notice_badge ||
                strcmp(pn.title, s_sc_seen_notice_title) != 0) {
                s_sc_seen_notice_badge = pn.badge_count;
                (void)botbod_utf8_copy(s_sc_seen_notice_title, sizeof(s_sc_seen_notice_title), pn.title);
                if (pn.badge_count > 0u) {
                    char sc_txt[64];
                    char clean_t[40];
                    ui_sanitize_display_text(clean_t, sizeof(clean_t), pn.title, false, true);
                    if (clean_t[0] != '\0') {
                        snprintf(sc_txt, sizeof(sc_txt), ui_is_en() ? "%lu · %s" : "待阅 %lu · %s",
                                 (unsigned long)pn.badge_count, clean_t);
                    } else {
                        snprintf(sc_txt, sizeof(sc_txt), ui_is_en() ? "%lu Unread" : "待阅 %lu",
                                 (unsigned long)pn.badge_count);
                    }
                    botbod_utf8_trim_tail_inplace(sc_txt, sizeof(sc_txt));
                    lv_label_set_text(s_sc_status_lbl, sc_txt);
                } else {
                    lv_label_set_text(s_sc_status_lbl, "");
                }
            }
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

    /* 5. 消费跨线程字幕 / 回复文本（Muse 原版 22px 语义分页柔冷白气泡 + 随语速自动柔切翻页 + 播完静留 2.4s 退场） */
    bool has_sub_update = false;
    char sub_copy[640] = "";
    sub_lock();
    if (s_subtitle_dirty) {
        (void)botbod_utf8_copy(sub_copy, sizeof(sub_copy), s_pending_subtitle);
        s_subtitle_dirty = false;
        has_sub_update = true;
    }
    sub_unlock();

    /* 5A. 消费用户停声保留摘要请求：锁定当前已读页并延长静留阅读窗口，绝不瞬间收起 */
    if (atomic_exchange(&s_reply_hold_after_stop_pending, false)) {
        if (s_reply_card_mode && !s_sub_hiding) {
            s_reply_manual_hold = true;
            uint64_t hold_until = now_ms + 12000ULL;
            if (s_sub_auto_hide_ms < hold_until) {
                s_sub_auto_hide_ms = hold_until;
            }
            s_reply_chrome_dirty = true;
            kick_refresh_now();
        }
    }

    if (has_sub_update) {
        if (sub_copy[0] != '\0') {
            s_thinking_auto_shown = false;
            s_reply_manual_hold = false;
            apply_home_subtitle_presentation_locked(sub_copy, true);
            uint32_t hold_ms = (s_reply_page_count > 0u) ? s_reply_page_dur_ms[s_reply_page_idx] : 3800u;
            if (hold_ms < 3600u) hold_ms = 3600u;
            s_sub_auto_hide_ms = now_ms + (uint64_t)hold_ms;
        } else {
            hide_reply_card_locked();
        }
    } else if (s_reply_card_mode && !s_sub_hiding && s_reply_pending_page < 0 && s_reply_page_count > 0u) {
        if (!s_reply_manual_hold && (uint8_t)(s_reply_page_idx + 1u) < s_reply_page_count) {
            /* 优先以硬件音频采样时钟驱动多页字幕翻页（欠载重缓冲暂停，播报中按实际已播样本推进）；
             * 仅在纯文本无播音场景回退墙钟节奏 */
            botbod_audio_playout_progress_t play_prog;
            bool has_play_prog = botbod_net_get_playout_progress(&play_prog);
            bool audio_driven = (has_play_prog && play_prog.playing && play_prog.sample_rate_hz > 0u);
            if (audio_driven) {
                if (!play_prog.rebuffering && play_prog.played_samples > 0u) {
                    uint32_t page_dur_u32[sizeof(s_reply_page_dur_ms) / sizeof(s_reply_page_dur_ms[0])];
                    uint8_t safe_pages = s_reply_page_count;
                    if (safe_pages > (uint8_t)(sizeof(page_dur_u32) / sizeof(page_dur_u32[0]))) {
                        safe_pages = (uint8_t)(sizeof(page_dur_u32) / sizeof(page_dur_u32[0]));
                    }
                    for (uint8_t pi = 0u; pi < safe_pages; ++pi) {
                        page_dur_u32[pi] = (uint32_t)s_reply_page_dur_ms[pi];
                    }
                    uint8_t clock_page = botbod_subtitle_page_for_playout(
                        play_prog.played_samples,
                        play_prog.sample_rate_hz,
                        page_dur_u32,
                        safe_pages,
                        s_reply_page_idx);
                    if (clock_page > s_reply_page_idx && clock_page < safe_pages) {
                        uint8_t next_page = (uint8_t)(s_reply_page_idx + 1u);
                        trigger_reply_next_page_locked(next_page, now_ms);
                        uint32_t next_hold = s_reply_page_dur_ms[next_page];
                        if (next_hold < 3200u) next_hold = 3200u;
                        s_sub_auto_hide_ms = now_ms + (uint64_t)next_hold;
                    }
                }
            } else {
                uint32_t page_dur = s_reply_page_dur_ms[s_reply_page_idx];
                if (page_dur < 2400u) page_dur = 2400u;
                if (s_reply_page_enter_ms > 0 && now_ms >= s_reply_page_enter_ms + (uint64_t)page_dur) {
                    trigger_reply_next_page_locked((uint8_t)(s_reply_page_idx + 1u), now_ms);
                    uint32_t next_hold = s_reply_page_dur_ms[s_reply_page_idx + 1u];
                    if (next_hold < 3200u) next_hold = 3200u;
                    s_sub_auto_hide_ms = now_ms + (uint64_t)next_hold;
                }
            }
        } else {
            /* 末页或停声静留页：语音播报期间持续保持静留窗口，播完或停声静留满后从容退场 */
            if (botbod_app_get_mood() == 3u) {
                if (s_sub_auto_hide_ms < now_ms + 2400ULL) {
                    s_sub_auto_hide_ms = now_ms + 2400ULL;
                }
            } else if (s_sub_auto_hide_ms > 0 && now_ms >= s_sub_auto_hide_ms && !botbod_app_is_talking()) {
                hide_reply_card_locked();
            }
        }
    } else if (s_sub_auto_hide_ms > 0 && now_ms >= s_sub_auto_hide_ms &&
               !botbod_app_is_talking() && botbod_app_get_mood() != 3u) {
        hide_reply_card_locked();
    }

    /* 6. P2-3 思考态自动底部无框纯白短词 & P1-2 右上角贴边主题色声波双胶囊状态驱动 */
    uint8_t cur_mood = botbod_app_get_mood();
    bool is_talking_now = botbod_app_is_talking();
    bool vs_active_now = botbod_net_is_voice_session_active();
    bool vs_echo_gated_now = botbod_net_is_voice_session_echo_gated();
    bool is_listening_now = is_talking_now || (vs_active_now && !vs_echo_gated_now && cur_mood != 3u);
    if (s_prev_talking_state && !is_talking_now) {
        s_talk_ended_ms = now_ms;
    }
    s_prev_talking_state = is_talking_now;

    if (s_voice_arc_force_muted ||
        botbod_app_get_mic_muted() ||
        (cur_mood == 3u && !botbod_board_get_speaker_enabled())) {
        s_voice_arc_target_mode = BOTBOD_VOICE_ARC_MODE_MUTED;
    } else if (cur_mood == 3u || s_bench_mode == BENCH_VOICE) {
        s_voice_arc_target_mode = BOTBOD_VOICE_ARC_MODE_SPEAK;
    } else if (is_listening_now || cur_mood == 1u) {
        s_voice_arc_target_mode = BOTBOD_VOICE_ARC_MODE_LISTEN;
    } else {
        s_voice_arc_target_mode = BOTBOD_VOICE_ARC_MODE_NONE;
    }

    if (is_listening_now && s_reply_card_mode) {
        /* 再次开启语音监听或实时通话切回聆听时自动平滑淡出旧回复卡并让精灵柔顺回中 */
        s_thinking_wait_start_ms = 0;
        hide_reply_card_locked();
    } else if (cur_mood == 2u && !is_talking_now && !vs_active_now && !s_reply_card_mode && !s_sub_hiding &&
               atomic_load(&s_on_home_page) && s_active_overlay_view == UI_VIEW_NONE &&
               s_overlay_closing_view == UI_VIEW_NONE && !s_hw_trans_active) {
        if (!s_thinking_auto_shown) {
            /* 刚结束语音按停进入思考态时增加 130ms 防抖并等右上角声波淡出过半：
             * 若空录秒回待机则精灵原地稳住绝不上下抽搐；正常思考则顺着声波退去优雅上浮 -34px */
            bool just_ended_talk = (s_talk_ended_ms > 0 && now_ms >= s_talk_ended_ms &&
                                    (now_ms - s_talk_ended_ms) < 500ULL);
            bool ready_for_thinking = true;
            if (just_ended_talk) {
                if (s_thinking_wait_start_ms == 0) {
                    s_thinking_wait_start_ms = now_ms;
                }
                if ((now_ms - s_thinking_wait_start_ms) < 130ULL || s_voice_arc_opa > 96u) {
                    ready_for_thinking = false;
                }
            }
            if (ready_for_thinking) {
                s_thinking_wait_start_ms = 0;
                s_thinking_auto_shown = true;
                apply_home_subtitle_presentation_locked(bb_tr(BB_STR_THINKING), false);
                s_sub_auto_hide_ms = 0;
            }
        }
    } else {
        s_thinking_wait_start_ms = 0;
        if (s_thinking_auto_shown && (cur_mood != 2u || is_talking_now || vs_active_now)) {
            hide_reply_card_locked();
        }
    }

    /* 7. P0-6 修复 4 秒二次轻点确认超时复原（严禁跳回旧版 Reboot Device / Unpair 文案） */
    if (s_reboot_confirm_until_ms > 0 && now_ms >= s_reboot_confirm_until_ms) {
        s_reboot_confirm_until_ms = 0;
        if (s_active_overlay_view == UI_VIEW_SLIDE_CONFIRM && !s_slide_is_reset && s_slide_hint) {
            lv_label_set_text(s_slide_hint, bb_tr(BB_STR_SLIDE_TO_REBOOT));
        }
    }
    if (s_reset_confirm_until_ms > 0 && now_ms >= s_reset_confirm_until_ms) {
        s_reset_confirm_until_ms = 0;
        if (s_active_overlay_view == UI_VIEW_SLIDE_CONFIRM && s_slide_is_reset && s_slide_hint) {
            lv_label_set_text(s_slide_hint, bb_tr(BB_STR_SLIDE_TO_RESET));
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
        (void)botbod_utf8_copy(s_seen_active_bot, sizeof(s_seen_active_bot), active_bid);
        char clean_bname[BOTBOD_DISPLAY_NAME_MAX + 1] = "";
        ui_sanitize_display_text(clean_bname, sizeof(clean_bname), active_bname, false, true);
        (void)botbod_utf8_copy(s_island_normal_text, sizeof(s_island_normal_text),
                               clean_bname[0] ? clean_bname : "BotBod");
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
            char toast_clean[BOTBOD_DISPLAY_NAME_MAX + 32];
            ui_sanitize_display_text(toast_clean, sizeof(toast_clean),
                                     s_ui_tick_snap->toast_text, false, true);
            if (toast_clean[0] != '\0') {
                show_toast_animated(toast_clean, ui_accent(), now_ms);
            }
        }
    }
    if (s_toast_visible && s_toast_hide_ms > 0 && now_ms >= s_toast_hide_ms && !s_pill_anim_hiding) {
        hide_toast_animated();
    }
    sync_proactive_badge_pill_locked(asleep);

    /* 10. 高危审批浮层同步 */
    if (s_ui_tick_snap->has_approval) {
        const botbod_ui_approval_item_t *ap = &s_ui_tick_snap->current;
        int64_t remain_ms = (ap->deadline_ms > now_ms) ? (int64_t)(ap->deadline_ms - now_ms) : 0LL;
        int64_t remain_s = (remain_ms + 999LL) / 1000LL;
        bool is_new = (strcmp(ap->approval_id, s_seen_approval_id) != 0 ||
                       ap->card_version != s_seen_approval_ver);
        if (is_new || s_approval_relocalize_pending ||
            ap->submitting != s_seen_approval_submitting ||
            strcmp(ap->risk_level, s_seen_risk) != 0 ||
            strcmp(ap->bot_id, s_seen_bot) != 0) {
            snprintf(s_seen_approval_id, sizeof(s_seen_approval_id), "%s", ap->approval_id);
            s_seen_approval_ver = ap->card_version;
            s_seen_approval_submitting = ap->submitting;
            snprintf(s_seen_risk, sizeof(s_seen_risk), "%s", ap->risk_level);
            snprintf(s_seen_bot, sizeof(s_seen_bot), "%s", ap->bot_id);
            s_approval_total_ms = (ap->ttl_seconds > 0) ? ((int64_t)ap->ttl_seconds * 1000LL) : 30000LL;
            s_seen_remain_s = remain_s;
            s_approval_relocalize_pending = false;

            if (s_active_overlay_view != UI_VIEW_NONE || s_overlay_closing_view != UI_VIEW_NONE ||
                s_hw_trans_active) {
                close_overlay_view_ex_locked(false);
            }
            if (s_reply_card_mode || s_thinking_auto_shown || s_sub_hiding) {
                /* 保留当前精灵构图位移拍入弹窗压暗背景（退场后再平滑归零），彻底消除审批弹入瞬间精灵 1 帧硬跳 */
                if (s_comp_buf_a && s_comp_buf_b && s_active_page_idx == 0) {
                    clear_reply_card_keep_shift_locked();
                } else {
                    hide_reply_card_ex_locked(true);
                }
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
        s_seen_approval_ver = 0u;
        s_seen_approval_submitting = false;
        s_press_approval_id[0] = '\0';
        s_press_approval_ver = 0u;
        s_seen_remain_s = -1;
        botbod_avatar_set_approval(false);
        animate_modal_pop_out(s_overlay, s_approval_card, false);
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
                snprintf(tb, sizeof(tb), bb_tr(BB_STR_TRIAL_80_TITLE_FMT), rem_s);
                lv_label_set_text(s_trial_ttl_lbl, tb);
                if (s_modal_anim_active) {
                    s_modal_text_dirty = true;
                }
            }
        }
        if (rem_ms <= 0 && !s_trial_reverted) {
            s_trial_reverted = true;
            animate_modal_pop_out(s_trial_overlay, s_trial_card, false);
            /* botbod_disp_revert_40mhz 内部已触发异步安全重启，避免重复调用 */
            botbod_disp_revert_40mhz();
        }
    }
}

/* ---------------- 仿真器与自动化测试专用受控调试接口 ---------------- */

void botbod_ui_menu_debug_goto_page(int page_index, bool animated) {
    stop_hw_transition_locked(false);
    if (s_active_overlay_view != UI_VIEW_NONE || s_overlay_closing_view != UI_VIEW_NONE) {
        close_overlay_view_ex_locked(false);
    }
    if (page_index == 1) {
        set_settings_subpage_ex_locked(SETTINGS_SUB_ROOT, false);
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
        close_overlay_view_ex_locked(false);
        hide_reply_card_ex_locked(true);
        goto_page_index(0, LV_ANIM_OFF);
    } else if (strcmp(view_name, "shortcuts") == 0) {
        goto_page_index(0, LV_ANIM_OFF);
        open_overlay_view_ex_locked(UI_VIEW_SHORTCUTS, false);
    } else if (strcmp(view_name, "chats") == 0) {
        goto_page_index(0, LV_ANIM_OFF);
        open_overlay_view_ex_locked(UI_VIEW_CHATS, false);
    } else if (strcmp(view_name, "notes") == 0) {
        s_notes_recording = false;
        s_notes_elapsed_sec = 0;
        open_overlay_view_ex_locked(UI_VIEW_NOTES, false);
    } else if (strcmp(view_name, "notes_rec") == 0) {
        s_notes_recording = true;
        s_notes_start_ms = (uint64_t)(esp_timer_get_time() / 1000LL) - 74000ULL;
        s_notes_elapsed_sec = 74;
        open_overlay_view_ex_locked(UI_VIEW_NOTES, false);
    } else if (strcmp(view_name, "slide_reboot") == 0) {
        open_slide_confirm_ex_locked(false, false);
    } else if (strcmp(view_name, "slide_reset") == 0) {
        open_slide_confirm_ex_locked(true, false);
    } else if (strcmp(view_name, "settings_root") == 0) {
        close_overlay_view_ex_locked(false);
        goto_page_index(1, LV_ANIM_OFF);
        set_settings_subpage_ex_locked(SETTINGS_SUB_ROOT, false);
    } else if (strcmp(view_name, "settings_conn") == 0) {
        close_overlay_view_ex_locked(false);
        goto_page_index(1, LV_ANIM_OFF);
        set_settings_subpage_ex_locked(SETTINGS_SUB_CONN, false);
    } else if (strcmp(view_name, "settings_display") == 0) {
        close_overlay_view_ex_locked(false);
        goto_page_index(1, LV_ANIM_OFF);
        set_settings_subpage_ex_locked(SETTINGS_SUB_DISPLAY, false);
    } else if (strcmp(view_name, "settings_personal") == 0) {
        close_overlay_view_ex_locked(false);
        goto_page_index(1, LV_ANIM_OFF);
        set_settings_subpage_ex_locked(SETTINGS_SUB_PERSONAL, false);
    } else if (strcmp(view_name, "settings_device") == 0) {
        close_overlay_view_ex_locked(false);
        goto_page_index(1, LV_ANIM_OFF);
        set_settings_subpage_ex_locked(SETTINGS_SUB_DEVICE, false);
    } else if (strcmp(view_name, "settings_wardrobe") == 0) {
        close_overlay_view_ex_locked(false);
        goto_page_index(1, LV_ANIM_OFF);
        set_settings_subpage_ex_locked(SETTINGS_SUB_WARDROBE, false);
    } else if (strcmp(view_name, "voice_muted") == 0) {
        close_overlay_view_ex_locked(false);
        hide_reply_card_ex_locked(true);
        goto_page_index(0, LV_ANIM_OFF);
        s_voice_arc_force_muted = true;
    } else if (strcmp(view_name, "thinking") == 0) {
        close_overlay_view_ex_locked(false);
        hide_reply_card_ex_locked(true);
        goto_page_index(0, LV_ANIM_OFF);
        s_thinking_auto_shown = true;
        apply_home_subtitle_presentation_locked(bb_tr(BB_STR_THINKING), false);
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
    hide_reply_card_ex_locked(true);
    if (done_mode == BENCH_MODAL) {
        botbod_ui_core_reset();
        animate_modal_pop_out(s_overlay, s_approval_card, true);
    } else if (done_mode == BENCH_VOICE) {
        botbod_app_set_mood(0u);
        voice_arc_release_locked();
    } else if (done_mode == BENCH_WARDROBE) {
        botbod_wardrobe_set_bench_override(false);
    }
    if (s_bench_saved_pack) {
        s_bench_saved_pack = false;
        botbod_avatar_set_demo_mode(s_bench_prev_demo);
        if (s_bench_prev_pack[0]) {
            botbod_avatar_set_pack(s_bench_prev_pack);
        }
    }
    set_settings_subpage_ex_locked(SETTINGS_SUB_ROOT, false);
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
        case BENCH_WARDROBE:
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
                botbod_ui_show_toast(bb_tr((s_bench_tick % 90u < 45u) ? BB_STR_TOAST_BENCH_SMOOTH
                                                                      : BB_STR_TOAST_BENCH_CONNECTED));
            }
            break;
        }
        case BENCH_MODAL: {
            if ((s_bench_tick % 55u) == 1u) {
                botbod_ui_approval_item_t ap;
                memset(&ap, 0, sizeof(ap));
                snprintf(ap.approval_id, sizeof(ap.approval_id), "bench-%u", (unsigned)s_bench_tick);
                snprintf(ap.bot_id, sizeof(ap.bot_id), "BotBod");
                snprintf(ap.risk_level, sizeof(ap.risk_level), "high");
                snprintf(ap.title, sizeof(ap.title), "%s", bb_tr(BB_STR_BENCH_MODAL_TITLE));
                snprintf(ap.summary, sizeof(ap.summary), "%s", bb_tr(BB_STR_BENCH_MODAL_SUMMARY));
                ap.ttl_seconds = 30;
                ap.deadline_ms = (uint64_t)(esp_timer_get_time() / 1000LL) + 30000ULL;
                ap.option_count = 2;
                snprintf(ap.options[0], sizeof(ap.options[0]), "%s", bb_tr(BB_STR_APPROVE));
                snprintf(ap.options[1], sizeof(ap.options[1]), "%s", bb_tr(BB_STR_DENY));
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
                    bb_tr(use_card ? BB_STR_BENCH_VOICE_SAMPLE : BB_STR_THINKING),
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
    else if (strcmp(scene, "wardrobe") == 0) mode = BENCH_WARDROBE;
    else return false;

    if (!botbod_disp_lock(1000)) {
        return false;
    }
    if (s_bench_timer) {
        lv_timer_delete(s_bench_timer);
        s_bench_timer = NULL;
    }
    stop_hw_transition_locked(false);
    if (s_active_overlay_view != UI_VIEW_NONE || s_overlay_closing_view != UI_VIEW_NONE) {
        close_overlay_view_ex_locked(false);
    }
    if (s_bench_mode == BENCH_MODAL || (s_overlay && !lv_obj_has_flag(s_overlay, LV_OBJ_FLAG_HIDDEN))) {
        botbod_ui_core_reset();
        s_seen_approval_id[0] = '\0';
        s_seen_remain_s = -1;
        animate_modal_pop_out(s_overlay, s_approval_card, true);
        botbod_avatar_set_approval(false);
    }
    hide_reply_card_ex_locked(true);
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
        set_settings_subpage_ex_locked(SETTINGS_SUB_DISPLAY, false);
        s_comp_snap_settings_dirty = true;
    } else if (mode == BENCH_SWIPE) {
        goto_page_index(0, LV_ANIM_OFF);
        s_comp_snap_settings_dirty = true;
        s_comp_snap_bots_dirty = true;
    } else {
        goto_page_index(0, LV_ANIM_OFF);
        botbod_wardrobe_set_bench_override(mode == BENCH_WARDROBE);
        botbod_avatar_set_demo_mode((mode == BENCH_EXPR || mode == BENCH_WARDROBE) ? true : s_bench_prev_demo);
        if (mode == BENCH_PIXEL) {
            botbod_avatar_set_pack("botbod-pixel");
        } else if (mode == BENCH_BOD3D || mode == BENCH_WARDROBE) {
            botbod_avatar_set_pack("starling-fluff");
        }
    }

    s_bench_timer = lv_timer_create(bench_timer_cb, 16, NULL);
    botbod_disp_unlock();
    return true;
}
