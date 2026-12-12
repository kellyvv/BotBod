/*
 * Copyright (c) BotBod Contributors
 * BotBod 高性能条带直出显示管线、双沿 TE 锁相防撕裂、实时遥测与 80 MHz 试运行接口
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "driver/gpio.h"
#include "esp_err.h"
#include "esp_lcd_panel_io.h"
#include "esp_lcd_panel_ops.h"
#include "esp_lcd_touch.h"
#include "lvgl.h"

#ifdef __cplusplus
extern "C" {
#endif

/* 内部 DMA 零拷贝双条带缓冲规格：466 x 32 x 2 = 29,824 B（双块共 59,648 B） */
#define BOTBOD_DISP_STRIPE_H 32u
#define BOTBOD_DISP_HOR_RES  466u
#define BOTBOD_DISP_VER_RES  466u
#define BOTBOD_DISP_STRIPE_BYTES (BOTBOD_DISP_HOR_RES * BOTBOD_DISP_STRIPE_H * 2u)

/* 显示管线初始化参数 */
typedef struct {
    esp_lcd_panel_handle_t panel;
    esp_lcd_panel_io_handle_t panel_io;
    esp_lcd_touch_handle_t touch;
    gpio_num_t te_gpio;
    uint16_t hor_res;
    uint16_t ver_res;
    uint32_t qspi_hz;
    bool te_available;
    bool qspi_trial_active;
} botbod_disp_config_t;

/* 自主条带直出显示管线生命周期与锁接口 */
esp_err_t botbod_disp_init(const botbod_disp_config_t *cfg);
lv_display_t *botbod_disp_get_display(void);
lv_indev_t *botbod_disp_get_indev(void);
bool botbod_disp_lock(uint32_t timeout_ms);
void botbod_disp_unlock(void);
uint32_t botbod_disp_get_qspi_mhz(void);
bool botbod_disp_is_trial_80mhz(void);
bool botbod_disp_is_near_te_blank(void);
bool botbod_disp_request_trial_80mhz(void);
bool botbod_disp_confirm_80mhz(void);
bool botbod_disp_revert_40mhz(void);
void botbod_disp_wait_dma_idle(void);
void botbod_disp_set_sleep(bool asleep);

/* 性能遥测公共接口 */
void botbod_perf_init(const char *mode_name, uint32_t qspi_mhz);
void botbod_perf_reset(void);
void botbod_perf_set_te_metrics(uint32_t period_us, uint32_t blank_us, uint32_t edge_count);
void botbod_perf_record_frame(uint32_t render_us, uint32_t swap_us,
                              uint32_t te_wait_us, uint32_t tx_us,
                              uint32_t frame_bytes, bool fast_60hz,
                              bool tear_risk);

/* 串口扩展命令处理（>perf / >perf reset / >perf bench=... / >disp.qspi...） */
bool botbod_disp_handle_serial_cmd(const char *line, char *reply_buf, size_t reply_cap);

/* 界面自动化基准测试场景钩子（在 botbod_ui_menu.c 实现） */
bool botbod_ui_menu_start_bench(const char *scene);

/* 位图合成器（模拟显卡）：横滑与列表滚动期间基于 PSRAM 快照 + 128 位 PIE 矢量直拼内部 DMA 双条带 */
typedef bool (*botbod_disp_compositor_fn)(void);
void botbod_disp_set_compositor(botbod_disp_compositor_fn fn);
bool botbod_disp_is_psram_busy(void);
bool botbod_disp_is_xfade_active(void);
bool botbod_disp_is_flash_window_safe(void);
bool botbod_disp_is_flash_always_safe(void);
void botbod_disp_wake_lvgl(void);
void botbod_disp_register_frame_timer(lv_timer_t *timer);
bool botbod_disp_snapshot_tile(lv_obj_t *tile, uint16_t *dst_rgb565,
                               int32_t w, int32_t h, lv_obj_t *extra_overlay);
bool botbod_disp_snapshot_obj(lv_obj_t *obj, uint16_t *dst_rgb565,
                              int32_t max_w, int32_t max_h,
                              int32_t *out_x, int32_t *out_y,
                              int32_t *out_w, int32_t *out_h);
bool botbod_disp_snapshot_list_scroll(lv_obj_t *list, uint16_t *dst_rgb565,
                                      int32_t w, int32_t max_h, int32_t *out_content_h);
bool botbod_disp_snapshot_modal_bg(lv_obj_t *bg_tile,
                                   const uint16_t *home_canvas_buf,
                                   int32_t home_offset_y_q8,
                                   lv_obj_t *arc_obj,
                                   lv_obj_t *extra_overlay,
                                   uint16_t *dst_rgb565,
                                   int32_t w, int32_t h);
bool botbod_disp_present_home_blend_q8(const uint16_t *avatar_buf, int32_t offset_y_q8,
                                       const uint16_t *blend_buf, int32_t blend_offset_y_q8,
                                       uint8_t blend_w32,
                                       int32_t req_y0, int32_t req_y1,
                                       const uint16_t *pill_buf, int32_t pill_x, int32_t pill_y,
                                       int32_t pill_w, int32_t pill_h,
                                       const uint16_t *sub_buf, int32_t sub_x, int32_t sub_y,
                                       int32_t sub_w, int32_t sub_h);
bool botbod_disp_present_home_q8(const uint16_t *avatar_buf, int32_t offset_y_q8,
                                 int32_t req_y0, int32_t req_y1,
                                 const uint16_t *pill_buf, int32_t pill_x, int32_t pill_y,
                                 int32_t pill_w, int32_t pill_h,
                                 const uint16_t *sub_buf, int32_t sub_x, int32_t sub_y,
                                 int32_t sub_w, int32_t sub_h);
bool botbod_disp_present_home(const uint16_t *avatar_buf, int32_t offset_y,
                              int32_t req_y0, int32_t req_y1,
                              const uint16_t *pill_buf, int32_t pill_x, int32_t pill_y,
                              int32_t pill_w, int32_t pill_h,
                              const uint16_t *sub_buf, int32_t sub_x, int32_t sub_y,
                              int32_t sub_w, int32_t sub_h);
bool botbod_disp_present_bg_pill(const uint16_t *bg_buf,
                                 int32_t req_y0, int32_t req_y1,
                                 const uint16_t *pill_buf, int32_t pill_x, int32_t pill_y,
                                 int32_t pill_w, int32_t pill_h);
bool botbod_disp_present_modal(const uint16_t *bg_buf, const uint16_t *card_buf,
                               int32_t card_x, int32_t card_y,
                               int32_t card_w, int32_t card_h,
                               int32_t card_radius,
                               int32_t req_y0, int32_t req_y1);
bool botbod_disp_present_modal_ex(const uint16_t *bg_buf, const uint16_t *card_buf,
                                  int32_t card_x, int32_t card_y,
                                  int32_t card_w, int32_t card_h,
                                  int32_t card_radius,
                                  uint8_t card_opa, uint8_t bg_dim_q8,
                                  int32_t req_y0, int32_t req_y1);
/* 全屏 60 FPS 硬件双条带转场类型（复用合成器双页 PSRAM 快照与 128 位 PIE 引擎，零额外内存分配） */
typedef enum {
    BOTBOD_TRANS_SLIDE_UP = 0,
    BOTBOD_TRANS_SLIDE_DOWN = 1,
    BOTBOD_TRANS_EXIT_DOWN = 2,
    BOTBOD_TRANS_EXIT_UP = 3,
    BOTBOD_TRANS_PUSH_LEFT = 4,
    BOTBOD_TRANS_POP_RIGHT = 5,
    BOTBOD_TRANS_FADE_LIFT = 6,
    BOTBOD_TRANS_FADE_DROP = 7,
} botbod_disp_trans_kind_t;
bool botbod_disp_present_transition(const uint16_t *from_buf, const uint16_t *to_buf,
                                    botbod_disp_trans_kind_t kind, uint8_t prog_q8);
bool botbod_disp_present_swipe(const uint16_t *page_left, const uint16_t *page_right,
                               int32_t split_x, int32_t left_src_x,
                               int32_t dot_page_idx, int32_t dot_frac_q8);
bool botbod_disp_present_list(const uint16_t *strip_buf, int32_t strip_w, int32_t strip_h,
                              int32_t dst_x0, int32_t scroll_y, int32_t dot_page_idx);
void botbod_disp_set_comp_pill_overlay(const uint16_t *pill_buf,
                                       int32_t pill_x, int32_t pill_y,
                                       int32_t pill_w, int32_t pill_h);
void botbod_disp_set_home_voice_arc(const uint32_t *argb8888,
                                    int32_t x, int32_t y,
                                    int32_t w, int32_t h,
                                    uint8_t opa,
                                    const uint8_t *row_x0,
                                    const uint8_t *row_x1);
void botbod_disp_set_theme_accent(uint32_t hex_rgb);
/* 主页字幕/回复卡叠加模式：0 = 无框纯白思考短词（透明底叠加），1 = 柔冷白 r=34 圆角实心回复卡直出 */
void botbod_disp_set_home_sub_mode(uint8_t mode);
/* 主页字幕/回复卡平滑透明度（0..255，255 走零开销 128 位矢量直出，中间值硬件平滑淡入淡出） */
void botbod_disp_set_home_sub_opa(uint8_t opa);
/* 主页字幕/回复卡硬件条带垂直滑移偏移（入场轻柔上浮 / 退场轻柔上收，零重绘开销） */
void botbod_disp_set_home_sub_dy(int32_t dy);
/* 主页精灵硬件合成垂直构图偏移（常态 0，支持 60 FPS 逐帧平滑插值） */
void botbod_disp_set_home_compose_shift(int32_t shift_y);
/* 主页回复态底部小精灵等比微缩托底合成控制（scale_q8=256 走 1:1 零开销快路径；<256 启用 2x2 盒滤高清微缩） */
void botbod_disp_set_home_avatar_mini(uint16_t scale_q8, int32_t center_y);
/* 主页回复态顶部弧形呼吸柔光晕（随实时语音电平律动）硬件条带直出控制 */
void botbod_disp_set_home_reply_chrome(bool visible, uint8_t audio_lvl_q8);
/* 主页回复态顶部弧形呼吸柔光晕与分页圆点透明度（0..255，平滑淡入淡出） */
void botbod_disp_set_home_reply_chrome_opa(uint8_t opa);
/* 主页回复态顶部分页指示点控制（page_count <= 1 隐藏冗余假点，2..4 页精准点亮当前页） */
void botbod_disp_set_home_reply_pages(uint8_t page_idx, uint8_t page_count);

#ifdef __cplusplus
}
#endif
