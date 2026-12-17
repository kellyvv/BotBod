/*
 * Copyright (c) BotBod Contributors
 * BotBod 高性能条带直出显示管线实现：
 * - 两块内部 DMA SRAM 条带缓冲（466 x 32 x 2 = 29,824 B），渲染直写内部内存、QSPI DMA 零拷贝直发
 * - 渲染与 DMA 发送双缓冲真并行（发第 N 条时渲染第 N+1 条）
 * - 32 位展开内部 SRAM 字节序原位翻转
 * - GPIO13 双沿中断实测 TE 扫描周期与消隐脉宽，首条精准对齐消隐起点
 * - 双写入节奏：预计传输 < 0.85 个扫描周期走 60 帧快跑模式；否则走 30 帧追扫逐条节流模式
 * - 实时物理扫描线交叉检测（统计撕裂风险帧）与 >perf 串口诊断接口
 * SPDX-License-Identifier: Apache-2.0
 */

#include "botbod_disp.h"
#include "board_hal.h"
#include "botbod_app_shared.h"
#include "botbod_wardrobe.h"

#include <inttypes.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "driver/gpio.h"
#include "esp_attr.h"
#include "esp_check.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_rom_sys.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "lvgl_private.h"
#include "botbod_blend_s3.h"

static const char *TAG = "botbod.disp";

#define BOTBOD_PERF_SAMPLE_CAP 256u
#define BOTBOD_TE_DEFAULT_PERIOD_US 16667u
#define BOTBOD_TE_DEFAULT_BLANK_US  500u
#define BOTBOD_CHASE_MARGIN_LINES   16

/* ---------------- 性能遥测状态（大样本数组卸载至 PSRAM，节省内部 DRAM） ---------------- */
typedef struct {
    char mode[24];
    uint32_t qspi_mhz;
    int64_t window_start_us;
    int64_t last_frame_us;
    uint32_t frame_count;
    uint64_t render_us_sum;
    uint64_t swap_us_sum;
    uint64_t te_wait_us_sum;
    uint64_t tx_us_sum;
    uint64_t bytes_sum;
    uint32_t tear_risk_frames;
    uint32_t fast60_frames;
    uint32_t paced30_frames;
    uint32_t te_period_us;
    uint32_t te_blank_us;
    uint32_t te_edges;
    uint32_t sample_count;
    uint32_t sample_head;
    uint32_t max_interval_us;
    int64_t last_present_us;
    uint32_t present_count;
    uint32_t present_head;
    uint32_t present_max_us;
} botbod_perf_state_t;

static botbod_perf_state_t s_perf;
static uint32_t *s_perf_samples = NULL;   /* PSRAM: BOTBOD_PERF_SAMPLE_CAP * 4 B */
static uint32_t *s_perf_sorted = NULL;    /* PSRAM: BOTBOD_PERF_SAMPLE_CAP * 4 B */
static uint32_t *s_present_samples = NULL;/* PSRAM: BOTBOD_PERF_SAMPLE_CAP * 4 B */
static portMUX_TYPE s_perf_mux = portMUX_INITIALIZER_UNLOCKED;

/* ---------------- TE 双沿中断与锁相状态 ---------------- */
typedef struct {
    gpio_num_t gpio;
    bool enabled;
    portMUX_TYPE mux;
    SemaphoreHandle_t blank_sem;
    int64_t last_edge_us;
    int64_t last_blank_start_us;
    int64_t last_scan_start_us;
    uint32_t blank_seq;
    uint32_t period_us;
    uint32_t blank_us;
    uint32_t edge_count;
    int8_t blank_level; /* -1 未锁相, 0 低电平消隐, 1 高电平消隐 */
} botbod_te_state_t;

static botbod_te_state_t s_te = {
    .gpio = GPIO_NUM_NC,
    .enabled = false,
    .mux = portMUX_INITIALIZER_UNLOCKED,
    .blank_sem = NULL,
    .period_us = BOTBOD_TE_DEFAULT_PERIOD_US,
    .blank_us = BOTBOD_TE_DEFAULT_BLANK_US,
    .blank_level = -1,
};

/* ---------------- 条带直出管线与 LVGL 任务上下文 ---------------- */
static esp_lcd_panel_handle_t s_panel = NULL;
static esp_lcd_panel_io_handle_t s_panel_io = NULL;
static esp_lcd_touch_handle_t s_touch = NULL;
static lv_display_t *s_lv_disp = NULL;
static lv_indev_t *s_lv_indev = NULL;
static uint8_t *s_stripe_buf[2] = {NULL, NULL};
static uint16_t s_hor_res = BOTBOD_DISP_HOR_RES;
static uint16_t s_ver_res = BOTBOD_DISP_VER_RES;
static uint32_t s_qspi_hz = 40u * 1000u * 1000u;
static bool s_trial_80mhz = false;

static SemaphoreHandle_t s_lv_mutex = NULL;
static SemaphoreHandle_t s_dma_done_sem = NULL;
static SemaphoreHandle_t s_touch_sem = NULL;
static TaskHandle_t s_lvgl_task = NULL;
static bool s_touch_pressed = false;
static bool s_touch_swallow_wakeup = false;
static atomic_bool s_touch_irq_pending = ATOMIC_VAR_INIT(false);
static lv_timer_t *s_frame_wake_timer = NULL;
static atomic_bool s_frame_wake_pending = ATOMIC_VAR_INIT(false);
static atomic_uint s_dma_stale_completions = ATOMIC_VAR_INIT(0u);
static lv_point_t s_touch_last_pt = {0, 0};
static botbod_disp_compositor_fn s_compositor_cb = NULL;
static volatile bool s_compositor_dma_mode = false;
static atomic_bool s_disp_asleep = ATOMIC_VAR_INIT(false);

/* 当前帧与在飞条带遥测上下文 */
#define BOTBOD_DISP_MAX_TRACE_STRIPES 20u

typedef struct {
    int16_t x1, y1, x2, y2;
    uint32_t render_us;
    uint32_t fwait_us;
    uint32_t swap_us;
    uint32_t te_us;
    uint32_t tx_us;
    uint8_t tear;
} botbod_stripe_trace_t;

typedef struct {
    bool active;
    bool fast_60hz;
    bool tear_risk;
    uint32_t est_bytes;
    uint32_t actual_bytes;
    uint16_t y_min;
    uint16_t y_max;
    uint32_t stripe_idx;
    int64_t frame_te_base_us;
    int64_t first_tx_start_us;
    uint32_t last_used_te_seq;
    int64_t render_seg_start_us;
    uint32_t render_us;
    uint32_t flush_wait_us;
    uint32_t prev_flush_wait_us;
    uint32_t swap_us;
    uint32_t te_wait_us;
    uint32_t tx_us;
    uint32_t end_wait_us;

    /* 自适应每 KB 墙钟耗时估算，用于辅助 60/30 模式防追尾决策 */
    uint32_t ema_wall_per_kb_us;
    bool avatar_frame_locked;

    /* 在飞 DMA 条带参数（跨任务与 SPI 完成中断共享） */
    volatile bool dma_inflight;
    int32_t inflight_y1;
    int32_t inflight_y2;
    int64_t inflight_start_us;
    uint32_t inflight_trace_idx;

    botbod_stripe_trace_t cur_stripes[BOTBOD_DISP_MAX_TRACE_STRIPES];
    uint32_t cur_stripe_cnt;
} botbod_frame_ctx_t;

static botbod_frame_ctx_t s_fctx;
static botbod_stripe_trace_t *s_last_stripes = NULL; /* PSRAM: 卸载调试快照，省内部 DRAM */
static uint32_t s_last_stripe_cnt = 0u;
static bool s_last_frame_fast60 = false;

/* ---------------- 性能遥测实现 ---------------- */

static int cmp_u32(const void *a, const void *b) {
    uint32_t va = *(const uint32_t *)a;
    uint32_t vb = *(const uint32_t *)b;
    return (va > vb) - (va < vb);
}

static void ensure_perf_psram_bufs(void) {
    if (!s_perf_samples) {
        s_perf_samples = heap_caps_calloc(BOTBOD_PERF_SAMPLE_CAP, sizeof(uint32_t),
                                          MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    }
    if (!s_perf_sorted) {
        s_perf_sorted = heap_caps_calloc(BOTBOD_PERF_SAMPLE_CAP, sizeof(uint32_t),
                                         MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    }
    if (!s_present_samples) {
        s_present_samples = heap_caps_calloc(BOTBOD_PERF_SAMPLE_CAP, sizeof(uint32_t),
                                             MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    }
    if (!s_last_stripes) {
        s_last_stripes = heap_caps_calloc(BOTBOD_DISP_MAX_TRACE_STRIPES, sizeof(botbod_stripe_trace_t),
                                          MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    }
}

void botbod_perf_init(const char *mode_name, uint32_t qspi_mhz) {
    ensure_perf_psram_bufs();
    portENTER_CRITICAL(&s_perf_mux);
    memset(&s_perf, 0, sizeof(s_perf));
    snprintf(s_perf.mode, sizeof(s_perf.mode), "%s", mode_name ? mode_name : "unknown");
    s_perf.qspi_mhz = qspi_mhz;
    s_perf.window_start_us = esp_timer_get_time();
    portEXIT_CRITICAL(&s_perf_mux);
}

void botbod_perf_reset(void) {
    portENTER_CRITICAL(&s_perf_mux);
    char saved_mode[24];
    uint32_t saved_mhz = s_perf.qspi_mhz;
    uint32_t saved_te_p = s_perf.te_period_us;
    uint32_t saved_te_b = s_perf.te_blank_us;
    uint32_t saved_te_e = s_perf.te_edges;
    memcpy(saved_mode, s_perf.mode, sizeof(saved_mode));
    memset(&s_perf, 0, sizeof(s_perf));
    memcpy(s_perf.mode, saved_mode, sizeof(saved_mode));
    s_perf.qspi_mhz = saved_mhz;
    s_perf.te_period_us = saved_te_p;
    s_perf.te_blank_us = saved_te_b;
    s_perf.te_edges = saved_te_e;
    s_perf.window_start_us = esp_timer_get_time();
    portEXIT_CRITICAL(&s_perf_mux);
}

void botbod_perf_set_te_metrics(uint32_t period_us, uint32_t blank_us, uint32_t edge_count) {
    portENTER_CRITICAL(&s_perf_mux);
    s_perf.te_period_us = period_us;
    s_perf.te_blank_us = blank_us;
    s_perf.te_edges = edge_count;
    portEXIT_CRITICAL(&s_perf_mux);
}

static void record_present_ts(int64_t present_us) {
    if (present_us <= 0 || atomic_load(&s_disp_asleep)) {
        return;
    }
    portENTER_CRITICAL(&s_perf_mux);
    if (s_perf.last_present_us > 0) {
        /* 严格单调守卫：时间倒退或同周期重复样本直接忽略，绝不覆写 last_present_us */
        if (present_us <= s_perf.last_present_us) {
            portEXIT_CRITICAL(&s_perf_mux);
            return;
        }
        int64_t dt = present_us - s_perf.last_present_us;
        /* 放宽至 30 秒，避免 >=2 秒的真实冻结尖峰被静默吞掉；休眠唤醒会主动调用 botbod_perf_reset() */
        if (dt > 0 && dt < 30000000LL) {
            uint32_t dt_u32 = (uint32_t)dt;
            if (s_present_samples) {
                s_present_samples[s_perf.present_head] = dt_u32;
                s_perf.present_head = (s_perf.present_head + 1u) % BOTBOD_PERF_SAMPLE_CAP;
                if (s_perf.present_count < BOTBOD_PERF_SAMPLE_CAP) {
                    s_perf.present_count++;
                }
            }
            if (dt_u32 > s_perf.present_max_us) {
                s_perf.present_max_us = dt_u32;
            }
        }
    }
    s_perf.last_present_us = present_us;
    portEXIT_CRITICAL(&s_perf_mux);
}

void botbod_perf_record_frame(uint32_t render_us, uint32_t swap_us,
                              uint32_t te_wait_us, uint32_t tx_us,
                              uint32_t frame_bytes, bool fast_60hz,
                              bool tear_risk) {
    if (atomic_load(&s_disp_asleep)) {
        return;
    }
    int64_t now_us = esp_timer_get_time();
    portENTER_CRITICAL(&s_perf_mux);
    if (s_perf.frame_count == 0u) {
        s_perf.window_start_us = now_us;
        s_perf.last_frame_us = now_us;
    } else if (s_perf.last_frame_us > 0) {
        if (now_us > s_perf.last_frame_us) {
            int64_t dt = now_us - s_perf.last_frame_us;
            /* 放宽至 30 秒，避免 >=2 秒的真实冻结尖峰被静默吞掉；休眠唤醒会主动调用 botbod_perf_reset() */
            if (dt < 30000000LL) {
                uint32_t dt_u32 = (uint32_t)dt;
                if (s_perf_samples) {
                    s_perf_samples[s_perf.sample_head] = dt_u32;
                    s_perf.sample_head = (s_perf.sample_head + 1u) % BOTBOD_PERF_SAMPLE_CAP;
                    if (s_perf.sample_count < BOTBOD_PERF_SAMPLE_CAP) {
                        s_perf.sample_count++;
                    }
                }
                if (dt_u32 > s_perf.max_interval_us) {
                    s_perf.max_interval_us = dt_u32;
                }
            }
            s_perf.last_frame_us = now_us;
        }
    } else {
        s_perf.last_frame_us = now_us;
    }
    s_perf.frame_count++;
    s_perf.render_us_sum += render_us;
    s_perf.swap_us_sum += swap_us;
    s_perf.te_wait_us_sum += te_wait_us;
    s_perf.tx_us_sum += tx_us;
    s_perf.bytes_sum += frame_bytes;
    if (fast_60hz) {
        s_perf.fast60_frames++;
    } else {
        s_perf.paced30_frames++;
    }
    if (tear_risk) {
        s_perf.tear_risk_frames++;
    }
    portEXIT_CRITICAL(&s_perf_mux);
}

/* ---------------- TE 双沿中断与物理扫描线几何模型 ---------------- */

static void IRAM_ATTR te_gpio_isr(void *arg) {
    (void)arg;
    int64_t now_us = esp_timer_get_time();
    int lvl = gpio_get_level(s_te.gpio);
    bool give_blank = false;

    portENTER_CRITICAL_ISR(&s_te.mux);
    s_te.edge_count++;
    if (s_te.last_edge_us > 0) {
        int64_t dur = now_us - s_te.last_edge_us;
        if (dur >= 50LL && dur <= 4500LL) {
            /* 刚刚结束的短脉冲是垂直消隐期（V-blank），此刻进入有效扫描起点 */
            s_te.blank_level = (int8_t)(!lvl);
            s_te.last_scan_start_us = now_us;
            if (s_te.blank_us == BOTBOD_TE_DEFAULT_BLANK_US && s_te.edge_count <= 8u) {
                s_te.blank_us = (uint32_t)dur;
            } else {
                s_te.blank_us = (s_te.blank_us * 3u + (uint32_t)dur) / 4u;
            }
        } else if (dur >= 8000LL && dur <= 26000LL) {
            /* 刚刚结束的长电平是有效扫描期，此刻到达垂直消隐起点 */
            s_te.blank_level = (int8_t)lvl;
            if (s_te.last_blank_start_us > 0) {
                int64_t period = now_us - s_te.last_blank_start_us;
                if (period >= 12000LL && period <= 24000LL) {
                    if (s_te.period_us == BOTBOD_TE_DEFAULT_PERIOD_US && s_te.edge_count <= 8u) {
                        s_te.period_us = (uint32_t)period;
                    } else {
                        s_te.period_us = (s_te.period_us * 3u + (uint32_t)period) / 4u;
                    }
                }
            }
            s_te.last_blank_start_us = now_us;
            s_te.blank_seq++;
            give_blank = true;
        }
    }
    s_te.last_edge_us = now_us;
    portEXIT_CRITICAL_ISR(&s_te.mux);

    if (give_blank && s_te.blank_sem) {
        BaseType_t woken = pdFALSE;
        xSemaphoreGiveFromISR(s_te.blank_sem, &woken);
        if (woken == pdTRUE) {
            portYIELD_FROM_ISR();
        }
    }
}

/* 读取当前锁相的 TE 参数快照 */
static inline void te_read_snapshot(int64_t *out_blank_us_ts, uint32_t *out_seq,
                                    uint32_t *out_period_us, uint32_t *out_blank_dur_us) {
    portENTER_CRITICAL(&s_te.mux);
    *out_blank_us_ts = s_te.last_blank_start_us;
    *out_seq = s_te.blank_seq;
    *out_period_us = s_te.period_us ? s_te.period_us : BOTBOD_TE_DEFAULT_PERIOD_US;
    *out_blank_dur_us = s_te.blank_us ? s_te.blank_us : BOTBOD_TE_DEFAULT_BLANK_US;
    portEXIT_CRITICAL(&s_te.mux);
}

/* 在 ISR 中判定一条带 [y1, y2] 在 [t0_us, t1_us] 写入期间是否与扫描线交叉或破坏帧级相位不变量 */
static bool IRAM_ATTR check_stripe_tear_isr(int32_t y1, int32_t y2,
                                            int64_t t0_us, int64_t t1_us,
                                            int64_t frame_te_base_us,
                                            bool fast_60hz) {
    if (!s_te.enabled || s_te.last_blank_start_us <= 0 || t1_us <= t0_us) {
        return false;
    }
    int64_t base_us;
    uint32_t period_us, blank_us;
    portENTER_CRITICAL_ISR(&s_te.mux);
    base_us = s_te.last_blank_start_us;
    period_us = s_te.period_us ? s_te.period_us : BOTBOD_TE_DEFAULT_PERIOD_US;
    blank_us = s_te.blank_us ? s_te.blank_us : BOTBOD_TE_DEFAULT_BLANK_US;
    portEXIT_CRITICAL_ISR(&s_te.mux);

    if (period_us <= blank_us + 1000u) {
        return false;
    }
    uint32_t active_us = period_us - blank_us;

    /*
     * 1. 单条带线性光栅写入与物理扫描线交叉检测：
     *    CO5300 GRAM 写入在 [t0_us, t1_us] 内按光栅顺序从 y1 线性推进至 y2；
     *    物理扫描线在有效扫描期 [c_scan_s, c_scan_e] 内从 0 线性推进至 s_ver_res - 1。
     *    当且仅当两者位置差 wy(t) - sy(t) 在交集区间内穿越 0（留 ±4 行安全裕度防 ISR 抖动）时发生视觉撕裂。
     */
    int64_t cyc_base = base_us;
    while (cyc_base > t0_us) {
        cyc_base -= (int64_t)period_us;
    }
    while (cyc_base + (int64_t)period_us <= t0_us) {
        cyc_base += (int64_t)period_us;
    }
    int64_t tx_span = t1_us - t0_us;
    int32_t y_span = y2 - y1;
    for (int cycle = 0; cycle < 3; ++cycle) {
        int64_t c_scan_s = cyc_base + (int64_t)cycle * (int64_t)period_us + (int64_t)blank_us;
        int64_t c_scan_e = cyc_base + (int64_t)(cycle + 1) * (int64_t)period_us;
        int64_t ov_s = (t0_us > c_scan_s) ? t0_us : c_scan_s;
        int64_t ov_e = (t1_us < c_scan_e) ? t1_us : c_scan_e;
        if (ov_s < ov_e) {
            int32_t sy_s = (int32_t)(((ov_s - c_scan_s) * (int64_t)s_ver_res) / (int64_t)active_us);
            int32_t sy_e = (int32_t)(((ov_e - c_scan_s) * (int64_t)s_ver_res) / (int64_t)active_us);
            int32_t wy_s = y1 + (int32_t)(((ov_s - t0_us) * (int64_t)y_span) / tx_span);
            int32_t wy_e = y1 + (int32_t)(((ov_e - t0_us) * (int64_t)y_span) / tx_span);
            int32_t d_s = wy_s - sy_s;
            int32_t d_e = wy_e - sy_e;
            int32_t d_min = (d_s < d_e) ? d_s : d_e;
            int32_t d_max = (d_s > d_e) ? d_s : d_e;
            if (d_min <= 4 && d_max >= -4) {
                return true;
            }
        }
        if (c_scan_e >= t1_us) {
            break;
        }
    }

    /*
     * 2. 帧级跨周期相位不变量检测（堵死渲染间隙被扫描线反超却漏报撕裂的盲区）：
     * - 60 帧快跑模式（当期呈现）：首行起写时刻须早于当期扫描线抵达 y1，
     *   且末行写完时刻须早于当期扫描线抵达 y2（确保整条始终跑在扫描线前方）；
     * - 30 帧追扫模式（下期呈现）：开始时刻必须晚于周期 0 扫描线越过 y2，
     *   且完成时刻必须早于周期 1 扫描线抵达 y1。
     */
    if (frame_te_base_us > 0) {
        if (fast_60hz) {
            int64_t t_c0_reach_y1 = frame_te_base_us + (int64_t)blank_us +
                                    ((int64_t)y1 * (int64_t)active_us) / (int64_t)s_ver_res;
            int64_t t_c0_reach_y2 = frame_te_base_us + (int64_t)blank_us +
                                    ((int64_t)y2 * (int64_t)active_us) / (int64_t)s_ver_res;
            if (t0_us > t_c0_reach_y1 + 40LL || t1_us > t_c0_reach_y2) {
                return true;
            }
        } else {
            int64_t t_c0_pass = frame_te_base_us + (int64_t)blank_us +
                                (((int64_t)y2 + 1LL) * (int64_t)active_us) / (int64_t)s_ver_res;
            int64_t t_c1_reach = frame_te_base_us + (int64_t)period_us + (int64_t)blank_us +
                                 ((int64_t)y1 * (int64_t)active_us) / (int64_t)s_ver_res;
            if (t0_us < t_c0_pass || t1_us > t_c1_reach) {
                return true;
            }
        }
    }
    return false;
}

/* ---------------- 内部 SRAM 128 位 PIE 向量高速 RGB565 字节序翻转与 LVGL 混合加速（常驻 IRAM） ---------------- */

static bool s_pie_swap_ok = true;
static bool s_pie_copy_ok = true;
static bool s_pie_blend32_ok = false;
static bool s_pie_blend32_swap_ok = false;

static void IRAM_ATTR swap_rgb565_scalar(uint8_t *buf, size_t pixel_count) {
    uint16_t *p16 = (uint16_t *)buf;
    size_t i = 0;
    if (((uintptr_t)p16 & 3u) != 0u && i < pixel_count) {
        uint16_t v = p16[0];
        p16[0] = (uint16_t)((v << 8) | (v >> 8));
        i = 1u;
    }
    uint32_t *p32 = (uint32_t *)(p16 + i);
    size_t n32 = (pixel_count - i) >> 1;
    size_t j = 0;
    for (; j + 4u <= n32; j += 4u) {
        uint32_t v0 = p32[j + 0u];
        uint32_t v1 = p32[j + 1u];
        uint32_t v2 = p32[j + 2u];
        uint32_t v3 = p32[j + 3u];
        p32[j + 0u] = ((v0 & 0x00FF00FFu) << 8) | ((v0 >> 8) & 0x00FF00FFu);
        p32[j + 1u] = ((v1 & 0x00FF00FFu) << 8) | ((v1 >> 8) & 0x00FF00FFu);
        p32[j + 2u] = ((v2 & 0x00FF00FFu) << 8) | ((v2 >> 8) & 0x00FF00FFu);
        p32[j + 3u] = ((v3 & 0x00FF00FFu) << 8) | ((v3 >> 8) & 0x00FF00FFu);
    }
    for (; j < n32; ++j) {
        uint32_t v = p32[j];
        p32[j] = ((v & 0x00FF00FFu) << 8) | ((v >> 8) & 0x00FF00FFu);
    }
    size_t rem_idx = i + (n32 << 1);
    if (rem_idx < pixel_count) {
        uint16_t v = p16[rem_idx];
        p16[rem_idx] = (uint16_t)((v << 8) | (v >> 8));
    }
}

/* 所有含 loopnez 与 PIE 矢量指令的汇编均封装为 noinline 叶子函数：
 * - 隔离硬件零开销循环寄存器（LBEG/LEND/LCOUNT）与协处理器 q0..q3，显式声明 "cc", "memory" 破坏；
 * - Xtensa ESP32-S3 工具链不将 q0..q3 与 SAR_BYTE 暴露为 GCC 破坏名，由 FreeRTOS PIE 协处理器惰性上下文切换跨任务保护 q 寄存器，
 *   非对齐拷贝函数显式通过 rur.sar_byte / wur.sar_byte 保存恢复 SAR_BYTE。 */
static __attribute__((noinline)) void IRAM_ATTR swap_rgb565_pie_aligned32(uint8_t *buf, size_t blocks32) {
#if CONFIG_IDF_TARGET_ESP32S3
    uint8_t *src = buf;
    uint8_t *dst = buf;
    __asm__ __volatile__(
        "loopnez %[cnt], 1f\n\t"
        "ee.vld.128.ip q0, %[src], 16\n\t"
        "ee.vld.128.ip q1, %[src], 16\n\t"
        "ee.vunzip.8 q0, q1\n\t"
        "ee.vzip.8 q1, q0\n\t"
        "ee.vst.128.ip q1, %[dst], 16\n\t"
        "ee.vst.128.ip q0, %[dst], 16\n\t"
        "1:\n\t"
        : [src] "+r"(src), [dst] "+r"(dst)
        : [cnt] "r"(blocks32)
        : "cc", "memory");
#else
    swap_rgb565_scalar(buf, blocks32 * 16u);
#endif
}

static void IRAM_ATTR swap_rgb565_sram_fast(uint8_t *buf, size_t pixel_count) {
    if (!s_pie_swap_ok || pixel_count < 32u) {
        swap_rgb565_scalar(buf, pixel_count);
        return;
    }
    uint16_t *p16 = (uint16_t *)buf;
    size_t lead = 0u;
    while (lead < pixel_count && (((uintptr_t)(p16 + lead)) & 15u) != 0u) {
        uint16_t v = p16[lead];
        p16[lead] = (uint16_t)((v << 8) | (v >> 8));
        lead++;
    }
    size_t rem = pixel_count - lead;
    size_t blocks32 = rem >> 4;
    if (blocks32 > 0u) {
        swap_rgb565_pie_aligned32((uint8_t *)(p16 + lead), blocks32);
        lead += blocks32 << 4;
    }
    if (lead < pixel_count) {
        swap_rgb565_scalar((uint8_t *)(p16 + lead), pixel_count - lead);
    }
}

#if CONFIG_IDF_TARGET_ESP32S3
static __attribute__((noinline)) void IRAM_ATTR pie_fill_aligned64(uint8_t *d, const void *pat_ptr, size_t cnt64) {
    __asm__ __volatile__(
        "ee.vld.128.ip q0, %[p], 0\n\t"
        "loopnez %[cnt], 1f\n\t"
        "ee.vst.128.ip q0, %[d], 16\n\t"
        "ee.vst.128.ip q0, %[d], 16\n\t"
        "ee.vst.128.ip q0, %[d], 16\n\t"
        "ee.vst.128.ip q0, %[d], 16\n\t"
        "1:\n\t"
        : [d] "+r"(d)
        : [p] "r"(pat_ptr), [cnt] "r"(cnt64)
        : "cc", "memory");
}

static __attribute__((noinline)) void IRAM_ATTR pie_fill_aligned16(uint8_t *d, const void *pat_ptr, size_t cnt16) {
    __asm__ __volatile__(
        "ee.vld.128.ip q0, %[p], 0\n\t"
        "loopnez %[cnt], 1f\n\t"
        "ee.vst.128.ip q0, %[d], 16\n\t"
        "1:\n\t"
        : [d] "+r"(d)
        : [p] "r"(pat_ptr), [cnt] "r"(cnt16)
        : "cc", "memory");
}

static __attribute__((noinline)) void IRAM_ATTR pie_copy_aligned64(uint8_t *d, const uint8_t *s, size_t cnt64) {
    __asm__ __volatile__(
        "loopnez %[cnt], 1f\n\t"
        "ee.vld.128.ip q0, %[s], 16\n\t"
        "ee.vld.128.ip q1, %[s], 16\n\t"
        "ee.vld.128.ip q2, %[s], 16\n\t"
        "ee.vld.128.ip q3, %[s], 16\n\t"
        "ee.vst.128.ip q0, %[d], 16\n\t"
        "ee.vst.128.ip q1, %[d], 16\n\t"
        "ee.vst.128.ip q2, %[d], 16\n\t"
        "ee.vst.128.ip q3, %[d], 16\n\t"
        "1:\n\t"
        : [s] "+r"(s), [d] "+r"(d)
        : [cnt] "r"(cnt64)
        : "cc", "memory");
}

static __attribute__((noinline)) void IRAM_ATTR pie_copy_aligned16(uint8_t *d, const uint8_t *s, size_t cnt16) {
    __asm__ __volatile__(
        "loopnez %[cnt], 1f\n\t"
        "ee.vld.128.ip q0, %[s], 16\n\t"
        "ee.vst.128.ip q0, %[d], 16\n\t"
        "1:\n\t"
        : [s] "+r"(s), [d] "+r"(d)
        : [cnt] "r"(cnt16)
        : "cc", "memory");
}

/* 128 位非对齐源 -> 16 字节对齐目标高速矢量拷贝（每次迭代 32 字节，显式保存恢复 SAR_BYTE，绝不越界读末尾） */
static __attribute__((noinline)) void IRAM_ATTR pie_copy_unaligned32(uint8_t *d, const uint8_t *s, size_t blocks32) {
    uint32_t saved_sar = 0u;
    __asm__ __volatile__(
        "rur.sar_byte %[sar]\n\t"
        "ee.ld.128.usar.ip q0, %[s], 16\n\t"
        "loopnez %[cnt], 1f\n\t"
        "ee.vld.128.ip q1, %[s], 16\n\t"
        "ee.src.q q2, q0, q1\n\t"
        "ee.vst.128.ip q2, %[d], 16\n\t"
        "ee.vld.128.ip q0, %[s], 16\n\t"
        "ee.src.q q2, q1, q0\n\t"
        "ee.vst.128.ip q2, %[d], 16\n\t"
        "1:\n\t"
        "wur.sar_byte %[sar]\n\t"
        : [s] "+r"(s), [d] "+r"(d), [sar] "=&r"(saved_sar)
        : [cnt] "r"(blocks32)
        : "cc", "memory");
}
#endif

/* 上电逐字节自检 PIE 字节序翻转与非对齐 128 位矢量拷贝，任何不匹配立即自动降级防止花屏 */
#if CONFIG_IDF_TARGET_ESP32S3
/* ESP32-S3 128 位 PIE 硬件 8 像素并发 32 级精准 RGB565 线性插值（支持 dst == row_a 原地覆写，全部指针须 16B 对齐）：
 * - 利用代数恒等式 a + (((b - a) * w) >> 5) == (a*(32-w) + b*w) >> 5 将三通道乘法由 6 次减半至 3 次；
 * - R/G 掩码常驻 q5/q6 寄存器，循环内仅 30 条矢量指令（约 3.7 周期/像素），显式保存/恢复 SAR 寄存器。 */
static __attribute__((noinline)) void IRAM_ATTR pie_blend32_aligned16(
    uint16_t *dst, const uint16_t *row_a, const uint16_t *row_b,
    size_t blocks8, uint32_t w32) {
    static const DRAM_ATTR uint16_t __attribute__((aligned(16))) k_masks[3][8] = {
        {0x7C00u, 0x7C00u, 0x7C00u, 0x7C00u, 0x7C00u, 0x7C00u, 0x7C00u, 0x7C00u},
        {0x07E0u, 0x07E0u, 0x07E0u, 0x07E0u, 0x07E0u, 0x07E0u, 0x07E0u, 0x07E0u},
        {0x001Fu, 0x001Fu, 0x001Fu, 0x001Fu, 0x001Fu, 0x001Fu, 0x001Fu, 0x001Fu},
    };
    uint16_t w16 = (uint16_t)w32;
    const uint16_t *wp = &w16;
    const uint16_t *mp = &k_masks[0][0];
    uint32_t saved_sar = 0u;
    __asm__ __volatile__(
        "rsr.sar %[sar]\n\t"
        "ee.vld.128.ip q5, %[mp], 16\n\t"
        "ee.vld.128.ip q6, %[mp], 16\n\t"
        "ee.vldbc.16.ip q7, %[wp], 0\n\t"
        "loopnez %[cnt], 1f\n\t"
        "ee.vld.128.ip q0, %[ra], 16\n\t"
        "ee.vld.128.ip q1, %[rb], 16\n\t"
        /* R 通道：右移 1 位并掩码 0x7C00 归入非负有符号域 [0, 31744]，零溢出单次有符号乘法再左移 1 位 */
        "ssai 1\n\t"
        "ee.vsr.32 q3, q0\n\t"
        "ee.vsr.32 q4, q1\n\t"
        "ee.andq q3, q3, q5\n\t"
        "ee.andq q4, q4, q5\n\t"
        "ee.vsubs.s16 q4, q4, q3\n\t"
        "ssai 5\n\t"
        "ee.vmul.s16 q4, q4, q7\n\t"
        "ee.vadds.s16 q2, q3, q4\n\t"
        "ee.andq q2, q2, q5\n\t"
        "ssai 1\n\t"
        "ee.vsl.32 q2, q2\n\t"
        /* G 通道：掩码 0x07E0 天然非负 [0, 2016]，单次有符号乘法直接对齐 bit 5..10 */
        "ee.andq q3, q0, q6\n\t"
        "ee.andq q4, q1, q6\n\t"
        "ee.vsubs.s16 q4, q4, q3\n\t"
        "ssai 5\n\t"
        "ee.vmul.s16 q4, q4, q7\n\t"
        "ee.vadds.s16 q3, q3, q4\n\t"
        "ee.andq q3, q3, q6\n\t"
        "ee.vld.128.ip q4, %[mp], 0\n\t"
        "ee.orq q2, q2, q3\n\t"
        /* B 通道：复用 SAR=5，结果天然落于 [0, 31] 零串道 */
        "ee.andq q0, q0, q4\n\t"
        "ee.andq q1, q1, q4\n\t"
        "ee.vsubs.s16 q1, q1, q0\n\t"
        "ee.vmul.s16 q1, q1, q7\n\t"
        "ee.vadds.s16 q0, q0, q1\n\t"
        "ee.orq q2, q2, q0\n\t"
        "ee.vst.128.ip q2, %[dst], 16\n\t"
        "1:\n\t"
        "wsr.sar %[sar]\n\t"
        : [dst] "+r"(dst), [ra] "+r"(row_a), [rb] "+r"(row_b),
          [wp] "+r"(wp), [mp] "+r"(mp), [sar] "=&r"(saved_sar)
        : [cnt] "r"(blocks8), "m"(w16)
        : "cc", "memory");
}

/* 融合大端字节序翻转的 128 位 PIE 32 级 RGB565 硬件混色：
 * 末尾仅附加 2 条单周期 vunzip.8/vzip.8 指令直出 CO5300 RGB565_BE，彻底省去整条带二次字节序翻转！ */
static __attribute__((noinline)) void IRAM_ATTR pie_blend32_swap_aligned16(
    uint16_t *dst, const uint16_t *row_a, const uint16_t *row_b,
    size_t blocks8, uint32_t w32) {
    static const DRAM_ATTR uint16_t __attribute__((aligned(16))) k_masks[3][8] = {
        {0x7C00u, 0x7C00u, 0x7C00u, 0x7C00u, 0x7C00u, 0x7C00u, 0x7C00u, 0x7C00u},
        {0x07E0u, 0x07E0u, 0x07E0u, 0x07E0u, 0x07E0u, 0x07E0u, 0x07E0u, 0x07E0u},
        {0x001Fu, 0x001Fu, 0x001Fu, 0x001Fu, 0x001Fu, 0x001Fu, 0x001Fu, 0x001Fu},
    };
    uint16_t w16 = (uint16_t)w32;
    const uint16_t *wp = &w16;
    const uint16_t *mp = &k_masks[0][0];
    uint32_t saved_sar = 0u;
    __asm__ __volatile__(
        "rsr.sar %[sar]\n\t"
        "ee.vld.128.ip q5, %[mp], 16\n\t"
        "ee.vld.128.ip q6, %[mp], 16\n\t"
        "ee.vldbc.16.ip q7, %[wp], 0\n\t"
        "loopnez %[cnt], 1f\n\t"
        "ee.vld.128.ip q0, %[ra], 16\n\t"
        "ee.vld.128.ip q1, %[rb], 16\n\t"
        "ssai 1\n\t"
        "ee.vsr.32 q3, q0\n\t"
        "ee.vsr.32 q4, q1\n\t"
        "ee.andq q3, q3, q5\n\t"
        "ee.andq q4, q4, q5\n\t"
        "ee.vsubs.s16 q4, q4, q3\n\t"
        "ssai 5\n\t"
        "ee.vmul.s16 q4, q4, q7\n\t"
        "ee.vadds.s16 q2, q3, q4\n\t"
        "ee.andq q2, q2, q5\n\t"
        "ssai 1\n\t"
        "ee.vsl.32 q2, q2\n\t"
        "ee.andq q3, q0, q6\n\t"
        "ee.andq q4, q1, q6\n\t"
        "ee.vsubs.s16 q4, q4, q3\n\t"
        "ssai 5\n\t"
        "ee.vmul.s16 q4, q4, q7\n\t"
        "ee.vadds.s16 q3, q3, q4\n\t"
        "ee.andq q3, q3, q6\n\t"
        "ee.vld.128.ip q4, %[mp], 0\n\t"
        "ee.orq q2, q2, q3\n\t"
        "ee.andq q0, q0, q4\n\t"
        "ee.andq q1, q1, q4\n\t"
        "ee.vsubs.s16 q1, q1, q0\n\t"
        "ee.vmul.s16 q1, q1, q7\n\t"
        "ee.vadds.s16 q0, q0, q1\n\t"
        "ee.orq q2, q2, q0\n\t"
        "ee.vunzip.8 q2, q3\n\t"
        "ee.vzip.8 q3, q2\n\t"
        "ee.vst.128.ip q3, %[dst], 16\n\t"
        "1:\n\t"
        "wsr.sar %[sar]\n\t"
        : [dst] "+r"(dst), [ra] "+r"(row_a), [rb] "+r"(row_b),
          [wp] "+r"(wp), [mp] "+r"(mp), [sar] "=&r"(saved_sar)
        : [cnt] "r"(blocks8), "m"(w16)
        : "cc", "memory");
}
#endif

static void selftest_pie_swap(void) {
    uint8_t __attribute__((aligned(16))) pie_buf[64];
    uint8_t __attribute__((aligned(16))) ref_buf[64];
    for (size_t i = 0; i < sizeof(pie_buf); ++i) {
        pie_buf[i] = (uint8_t)(i * 37u + 13u);
        ref_buf[i] = pie_buf[i];
    }
    swap_rgb565_pie_aligned32(pie_buf, 2u);
    swap_rgb565_scalar(ref_buf, 32u);
    if (memcmp(pie_buf, ref_buf, sizeof(pie_buf)) == 0) {
        s_pie_swap_ok = true;
        ESP_LOGI(TAG, "ESP32-S3 128位 PIE 向量字节序翻转自检通过");
    } else {
        s_pie_swap_ok = false;
        ESP_LOGW(TAG, "ESP32-S3 PIE 翻转自检不匹配，已自动回退标量翻转");
    }

#if CONFIG_IDF_TARGET_ESP32S3
    uint8_t __attribute__((aligned(16))) src_test[128];
    uint8_t __attribute__((aligned(16))) dst_test[128];
    for (size_t i = 0; i < sizeof(src_test); ++i) {
        src_test[i] = (uint8_t)((i * 53u + 7u) ^ 0x5Au);
    }
    bool copy_ok = true;
    for (size_t ofs = 0; ofs < 16u; ++ofs) {
        memset(dst_test, 0xCC, sizeof(dst_test));
        pie_copy_unaligned32(dst_test, src_test + ofs, 2u); /* 64 字节 */
        if (memcmp(dst_test, src_test + ofs, 64u) != 0 || dst_test[64] != 0xCCu) {
            copy_ok = false;
            break;
        }
    }
    s_pie_copy_ok = copy_ok;
    if (copy_ok) {
        ESP_LOGI(TAG, "ESP32-S3 128位 PIE 非对齐矢量拷贝全16偏移自检通过");
    } else {
        ESP_LOGW(TAG, "ESP32-S3 PIE 非对齐拷贝自检不匹配，已自动回退标准 memcpy");
    }

    /* 128 位 PIE 32 级 RGB565 矢量混色全 31 档逐比特自检（含原地覆写测试） */
    static const uint16_t __attribute__((aligned(16))) ta[16] = {
        0x0000u, 0xFFFFu, 0xF800u, 0x07E0u, 0x001Fu, 0x8410u, 0xC618u, 0x3186u,
        0xE71Cu, 0x2945u, 0xF81Fu, 0xFFE0u, 0x07FFu, 0x1234u, 0xABCDu, 0x7BEFu,
    };
    static const uint16_t __attribute__((aligned(16))) tb[16] = {
        0xFFFFu, 0xFFFFu, 0x0000u, 0xF800u, 0xFFE0u, 0x001Fu, 0x1234u, 0xFEDCu,
        0x07E0u, 0xF800u, 0x0000u, 0x001Fu, 0xF800u, 0x5678u, 0x0000u, 0xFFFFu,
    };
    uint16_t __attribute__((aligned(16))) tout[16];
    uint16_t __attribute__((aligned(16))) tswap[16];
    bool blend_ok = true;
    bool blend_swap_ok = true;
    for (uint32_t w = 1u; w <= 31u && (blend_ok || blend_swap_ok); ++w) {
        memcpy(tout, ta, sizeof(ta));
        pie_blend32_aligned16(tout, tout, tb, 2u, w);
        memcpy(tswap, ta, sizeof(ta));
        pie_blend32_swap_aligned16(tswap, tswap, tb, 2u, w);
        uint32_t inv = 32u - w;
        for (int i = 0; i < 16; ++i) {
            uint32_t ra = (ta[i] >> 11) & 31u, ga = (ta[i] >> 5) & 63u, ba = ta[i] & 31u;
            uint32_t rb = (tb[i] >> 11) & 31u, gb = (tb[i] >> 5) & 63u, bb = tb[i] & 31u;
            uint16_t exp = (uint16_t)((((ra * inv + rb * w) >> 5) << 11) |
                                      (((ga * inv + gb * w) >> 5) << 5) |
                                      ((ba * inv + bb * w) >> 5));
            uint16_t exp_be = (uint16_t)((exp << 8) | (exp >> 8));
            if (tout[i] != exp) {
                blend_ok = false;
            }
            if (tswap[i] != exp_be) {
                blend_swap_ok = false;
            }
        }
    }
    s_pie_blend32_ok = blend_ok;
    s_pie_blend32_swap_ok = blend_swap_ok;
    if (blend_ok && blend_swap_ok) {
        ESP_LOGI(TAG, "ESP32-S3 128位 PIE 32级矢量混色及融合大端直出全31档自检通过");
    } else if (blend_ok) {
        ESP_LOGW(TAG, "ESP32-S3 PIE 融合大端混色自检不匹配，降级为分离混色+翻转");
    } else {
        ESP_LOGW(TAG, "ESP32-S3 PIE 32级矢量混色自检不匹配，已自动回退标量路径");
    }
#else
    s_pie_copy_ok = false;
    s_pie_blend32_ok = false;
    s_pie_blend32_swap_ok = false;
#endif
}

/* SWAR 无分支 5-bit RGB565 混色：预展开 fg_x = (fg | (fg << 16)) & 0x07E0F81F */
static inline uint16_t IRAM_ATTR mix_rgb565_swar(uint32_t fg_x, uint16_t bg, uint8_t opa) {
    uint32_t a5 = ((uint32_t)opa + 4u) >> 3; /* 0..32 */
    uint32_t bg_x = ((uint32_t)bg | ((uint32_t)bg << 16)) & 0x07E0F81Fu;
    uint32_t res = ((fg_x * a5 + bg_x * (32u - a5)) >> 5) & 0x07E0F81Fu;
    return (uint16_t)(res | (res >> 16));
}

lv_result_t IRAM_ATTR botbod_s3_color_fill_rgb565(const lv_draw_sw_blend_fill_dsc_t *dsc) {
    int32_t w = dsc->dest_w;
    int32_t h = dsc->dest_h;
    if (w <= 0 || h <= 0) {
        return LV_RESULT_OK;
    }
    uint16_t c16 = lv_color_to_u16(dsc->color);
    uint32_t c32 = (uint32_t)c16 | ((uint32_t)c16 << 16);
    uint8_t *row = (uint8_t *)dsc->dest_buf;
    int32_t stride = dsc->dest_stride;

#if CONFIG_IDF_TARGET_ESP32S3
    uint32_t __attribute__((aligned(16))) pat[4] = {c32, c32, c32, c32};
    for (int32_t y = 0; y < h; ++y) {
        uint16_t *p = (uint16_t *)row;
        int32_t rem = w;
        while (rem > 0 && (((uintptr_t)p) & 15u) != 0u) {
            *p++ = c16;
            rem--;
        }
        int32_t cnt64 = rem >> 5;
        if (cnt64 > 0) {
            pie_fill_aligned64((uint8_t *)p, pat, (size_t)cnt64);
            p += cnt64 << 5;
            rem &= 31;
        }
        int32_t cnt16 = rem >> 3;
        if (cnt16 > 0) {
            pie_fill_aligned16((uint8_t *)p, pat, (size_t)cnt16);
            p += cnt16 << 3;
            rem &= 7;
        }
        while (rem > 0) {
            *p++ = c16;
            rem--;
        }
        row += stride;
    }
#else
    for (int32_t y = 0; y < h; ++y) {
        uint16_t *p = (uint16_t *)row;
        for (int32_t x = 0; x < w; ++x) {
            p[x] = c16;
        }
        row += stride;
    }
#endif
    return LV_RESULT_OK;
}

lv_result_t IRAM_ATTR botbod_s3_color_fill_rgb565_opa(const lv_draw_sw_blend_fill_dsc_t *dsc) {
    int32_t w = dsc->dest_w;
    int32_t h = dsc->dest_h;
    if (w <= 0 || h <= 0) {
        return LV_RESULT_OK;
    }
    uint8_t opa = dsc->opa;
    if (opa <= LV_OPA_MIN) {
        return LV_RESULT_OK;
    }
    uint16_t c16 = lv_color_to_u16(dsc->color);
    uint32_t fg_x = ((uint32_t)c16 | ((uint32_t)c16 << 16)) & 0x07E0F81Fu;
    uint32_t a5 = ((uint32_t)opa + 4u) >> 3;
    uint32_t fg_scaled = fg_x * a5;
    uint32_t inv_a5 = 32u - a5;

    uint8_t *row = (uint8_t *)dsc->dest_buf;
    int32_t stride = dsc->dest_stride;
    uint16_t last_bg = 0u;
    uint16_t last_out = (uint16_t)(((fg_scaled >> 5) & 0x07E0F81Fu) | (((fg_scaled >> 5) & 0x07E0F81Fu) >> 16));

    if (c16 == 0u) {
        /* 纯黑 75% (>>2) / 50% (>>1) 32位双像素零乘法移位快路径（10倍速提速渐隐遮罩） */
        if (inv_a5 == 8u || inv_a5 == 16u) {
            const uint32_t sh = (inv_a5 == 8u) ? 2u : 1u;
            const uint32_t m16 = (inv_a5 == 8u) ? 0x39E7u : 0x7BEFu;
            const uint32_t m32 = (inv_a5 == 8u) ? 0x39E739E7u : 0x7BEF7BEFu;
            for (int32_t y = 0; y < h; ++y) {
                uint16_t *p = (uint16_t *)row;
                int32_t x = 0;
                if (x < w && (((uintptr_t)(p + x)) & 3u) != 0u) {
                    uint16_t bg = p[x];
                    if (bg != 0u) p[x] = (uint16_t)((bg >> sh) & m16);
                    x++;
                }
                for (; x + 4 <= w; x += 4) {
                    uint32_t v0 = *(const uint32_t *)(p + x);
                    uint32_t v1 = *(const uint32_t *)(p + x + 2);
                    if (v0 != 0u) *(uint32_t *)(p + x) = (v0 >> sh) & m32;
                    if (v1 != 0u) *(uint32_t *)(p + x + 2) = (v1 >> sh) & m32;
                }
                for (; x + 2 <= w; x += 2) {
                    uint32_t v0 = *(const uint32_t *)(p + x);
                    if (v0 != 0u) *(uint32_t *)(p + x) = (v0 >> sh) & m32;
                }
                if (x < w) {
                    uint16_t bg = p[x];
                    if (bg != 0u) p[x] = (uint16_t)((bg >> sh) & m16);
                }
                row += stride;
            }
            return LV_RESULT_OK;
        }
        /* 其余纯黑半透明遮罩快速路径：纯黑背景像素直接跳过，无需任何计算或写回 */
        for (int32_t y = 0; y < h; ++y) {
            uint16_t *p = (uint16_t *)row;
            int32_t x = 0;
            if (x < w && (((uintptr_t)(p + x)) & 3u) != 0u) {
                uint16_t bg = p[x];
                if (bg != 0u) {
                    if (bg != last_bg) {
                        last_bg = bg;
                        uint32_t bg_x = ((uint32_t)bg | ((uint32_t)bg << 16)) & 0x07E0F81Fu;
                        uint32_t res = ((bg_x * inv_a5) >> 5) & 0x07E0F81Fu;
                        last_out = (uint16_t)(res | (res >> 16));
                    }
                    p[x] = last_out;
                }
                x++;
            }
            for (; x + 2 <= w; x += 2) {
                if (*(const uint32_t *)(p + x) == 0u) {
                    continue;
                }
                uint16_t b0 = p[x];
                if (b0 != 0u) {
                    if (b0 != last_bg) {
                        last_bg = b0;
                        uint32_t bg_x = ((uint32_t)b0 | ((uint32_t)b0 << 16)) & 0x07E0F81Fu;
                        uint32_t res = ((bg_x * inv_a5) >> 5) & 0x07E0F81Fu;
                        last_out = (uint16_t)(res | (res >> 16));
                    }
                    p[x] = last_out;
                }
                uint16_t b1 = p[x + 1];
                if (b1 != 0u) {
                    if (b1 != last_bg) {
                        last_bg = b1;
                        uint32_t bg_x = ((uint32_t)b1 | ((uint32_t)b1 << 16)) & 0x07E0F81Fu;
                        uint32_t res = ((bg_x * inv_a5) >> 5) & 0x07E0F81Fu;
                        last_out = (uint16_t)(res | (res >> 16));
                    }
                    p[x + 1] = last_out;
                }
            }
            if (x < w) {
                uint16_t bg = p[x];
                if (bg != 0u) {
                    if (bg != last_bg) {
                        last_bg = bg;
                        uint32_t bg_x = ((uint32_t)bg | ((uint32_t)bg << 16)) & 0x07E0F81Fu;
                        uint32_t res = ((bg_x * inv_a5) >> 5) & 0x07E0F81Fu;
                        last_out = (uint16_t)(res | (res >> 16));
                    }
                    p[x] = last_out;
                }
            }
            row += stride;
        }
        return LV_RESULT_OK;
    }

    for (int32_t y = 0; y < h; ++y) {
        uint16_t *p = (uint16_t *)row;
        for (int32_t x = 0; x < w; ++x) {
            uint16_t bg = p[x];
            if (bg == last_bg) {
                p[x] = last_out;
            } else {
                last_bg = bg;
                uint32_t bg_x = ((uint32_t)bg | ((uint32_t)bg << 16)) & 0x07E0F81Fu;
                uint32_t res = ((fg_scaled + bg_x * inv_a5) >> 5) & 0x07E0F81Fu;
                last_out = (uint16_t)(res | (res >> 16));
                p[x] = last_out;
            }
        }
        row += stride;
    }
    return LV_RESULT_OK;
}

lv_result_t IRAM_ATTR botbod_s3_color_fill_rgb565_mask(const lv_draw_sw_blend_fill_dsc_t *dsc) {
    int32_t w = dsc->dest_w;
    int32_t h = dsc->dest_h;
    if (w <= 0 || h <= 0) {
        return LV_RESULT_OK;
    }
    uint16_t c16 = lv_color_to_u16(dsc->color);
    uint32_t c32 = (uint32_t)c16 | ((uint32_t)c16 << 16);
    uint32_t fg_x = ((uint32_t)c16 | ((uint32_t)c16 << 16)) & 0x07E0F81Fu;
    uint8_t *row = (uint8_t *)dsc->dest_buf;
    int32_t dest_stride = dsc->dest_stride;
    const lv_opa_t *mask = dsc->mask_buf;
    int32_t mask_stride = dsc->mask_stride;

    for (int32_t y = 0; y < h; ++y) {
        uint16_t *dst = (uint16_t *)row;
        int32_t x = 0;
        /* 先对齐 mask 至 4 字节，便于 4 像素一拍跳过全透明/32位合并写全不透明 */
        while (x < w && (((uintptr_t)(mask + x)) & 3u) != 0u) {
            uint8_t m = mask[x];
            if (m >= LV_OPA_MAX) {
                dst[x] = c16;
            } else if (m > LV_OPA_MIN) {
                dst[x] = mix_rgb565_swar(fg_x, dst[x], m);
            }
            x++;
        }
        for (; x + 4 <= w; x += 4) {
            uint32_t m4 = *(const uint32_t *)(mask + x);
            if (m4 == 0u) {
                continue;
            }
            if (m4 == 0xFFFFFFFFu) {
                /* 圆角矩形主体连续全不透明段 32 位展开连刷（兼容 2B/4B 任意水平滑动对齐） */
                int32_t run_end = x + 4;
                while (run_end + 4 <= w && *(const uint32_t *)(mask + run_end) == 0xFFFFFFFFu) {
                    run_end += 4;
                }
                int32_t p = x;
                if ((((uintptr_t)(dst + p)) & 3u) != 0u) {
                    dst[p++] = c16;
                }
                while (p + 8 <= run_end) {
                    uint32_t *d32 = (uint32_t *)(dst + p);
                    d32[0] = c32;
                    d32[1] = c32;
                    d32[2] = c32;
                    d32[3] = c32;
                    p += 8;
                }
                while (p + 2 <= run_end) {
                    *(uint32_t *)(dst + p) = c32;
                    p += 2;
                }
                if (p < run_end) {
                    dst[p] = c16;
                }
                x = run_end - 4;
                continue;
            }
            if (c16 == 0u && (m4 == 0xC0C0C0C0u || m4 == 0x80808080u)) {
                /* LVGL 9 圆角半透明黑底条将 opa=192/128 预填进 mask_buf：任意对齐均直通 32 位双像素移位快路径 */
                const uint32_t sh = (m4 == 0xC0C0C0C0u) ? 2u : 1u;
                const uint32_t m16 = (m4 == 0xC0C0C0C0u) ? 0x39E7u : 0x7BEFu;
                const uint32_t m32 = (m4 == 0xC0C0C0C0u) ? 0x39E739E7u : 0x7BEF7BEFu;
                const uint32_t target_m4 = m4;
                int32_t run_end = x + 4;
                while (run_end + 4 <= w && *(const uint32_t *)(mask + run_end) == target_m4) {
                    run_end += 4;
                }
                int32_t p = x;
                if ((((uintptr_t)(dst + p)) & 3u) != 0u) {
                    uint16_t b0 = dst[p];
                    if (b0 != 0u) dst[p] = (uint16_t)((b0 >> sh) & m16);
                    p++;
                }
                while (p + 4 <= run_end) {
                    uint32_t v0 = *(const uint32_t *)(dst + p);
                    uint32_t v1 = *(const uint32_t *)(dst + p + 2);
                    if (v0 != 0u) *(uint32_t *)(dst + p) = (v0 >> sh) & m32;
                    if (v1 != 0u) *(uint32_t *)(dst + p + 2) = (v1 >> sh) & m32;
                    p += 4;
                }
                while (p + 2 <= run_end) {
                    uint32_t v0 = *(const uint32_t *)(dst + p);
                    if (v0 != 0u) *(uint32_t *)(dst + p) = (v0 >> sh) & m32;
                    p += 2;
                }
                if (p < run_end) {
                    uint16_t b0 = dst[p];
                    if (b0 != 0u) dst[p] = (uint16_t)((b0 >> sh) & m16);
                }
                x = run_end - 4;
                continue;
            }
            uint8_t m0 = (uint8_t)(m4);
            uint8_t m1 = (uint8_t)(m4 >> 8);
            uint8_t m2 = (uint8_t)(m4 >> 16);
            uint8_t m3 = (uint8_t)(m4 >> 24);
            if (m0 >= LV_OPA_MAX) dst[x + 0] = c16;
            else if (m0 > LV_OPA_MIN) dst[x + 0] = mix_rgb565_swar(fg_x, dst[x + 0], m0);
            if (m1 >= LV_OPA_MAX) dst[x + 1] = c16;
            else if (m1 > LV_OPA_MIN) dst[x + 1] = mix_rgb565_swar(fg_x, dst[x + 1], m1);
            if (m2 >= LV_OPA_MAX) dst[x + 2] = c16;
            else if (m2 > LV_OPA_MIN) dst[x + 2] = mix_rgb565_swar(fg_x, dst[x + 2], m2);
            if (m3 >= LV_OPA_MAX) dst[x + 3] = c16;
            else if (m3 > LV_OPA_MIN) dst[x + 3] = mix_rgb565_swar(fg_x, dst[x + 3], m3);
        }
        for (; x < w; ++x) {
            uint8_t m = mask[x];
            if (m >= LV_OPA_MAX) {
                dst[x] = c16;
            } else if (m > LV_OPA_MIN) {
                dst[x] = mix_rgb565_swar(fg_x, dst[x], m);
            }
        }
        row += dest_stride;
        mask += mask_stride;
    }
    return LV_RESULT_OK;
}

lv_result_t IRAM_ATTR botbod_s3_color_fill_rgb565_mask_opa(const lv_draw_sw_blend_fill_dsc_t *dsc) {
    int32_t w = dsc->dest_w;
    int32_t h = dsc->dest_h;
    if (w <= 0 || h <= 0) {
        return LV_RESULT_OK;
    }
    uint8_t opa = dsc->opa;
    if (opa <= LV_OPA_MIN) {
        return LV_RESULT_OK;
    }
    uint16_t c16 = lv_color_to_u16(dsc->color);
    uint32_t fg_x = ((uint32_t)c16 | ((uint32_t)c16 << 16)) & 0x07E0F81Fu;
    uint32_t opa_scale = (uint32_t)opa;
    uint32_t full_a5 = (opa_scale + 4u) >> 3;
    uint32_t full_fg = fg_x * full_a5;
    uint32_t full_inv = 32u - full_a5;

    uint8_t *row = (uint8_t *)dsc->dest_buf;
    int32_t dest_stride = dsc->dest_stride;
    const lv_opa_t *mask = dsc->mask_buf;
    int32_t mask_stride = dsc->mask_stride;

    for (int32_t y = 0; y < h; ++y) {
        uint16_t *dst = (uint16_t *)row;
        int32_t x = 0;
        while (x < w && (((uintptr_t)(mask + x)) & 3u) != 0u) {
            uint8_t m = mask[x];
            if (m > LV_OPA_MIN) {
                uint8_t eff = (uint8_t)((m * opa_scale) >> 8);
                if (eff > LV_OPA_MIN) dst[x] = mix_rgb565_swar(fg_x, dst[x], eff);
            }
            x++;
        }
        for (; x + 4 <= w; x += 4) {
            uint32_t m4 = *(const uint32_t *)(mask + x);
            if (m4 == 0u) continue;
            if (m4 == 0xFFFFFFFFu) {
                if (c16 == 0u && (full_inv == 8u || full_inv == 16u)) {
                    /* 纯黑圆角半透明底条（如字幕底条）75%/50% 双像素零乘法移位快路径 */
                    const uint32_t sh = (full_inv == 8u) ? 2u : 1u;
                    const uint32_t m16 = (full_inv == 8u) ? 0x39E7u : 0x7BEFu;
                    const uint32_t m32 = (full_inv == 8u) ? 0x39E739E7u : 0x7BEF7BEFu;
                    if ((((uintptr_t)(dst + x)) & 3u) == 0u) {
                        do {
                            uint32_t v0 = *(const uint32_t *)(dst + x);
                            uint32_t v1 = *(const uint32_t *)(dst + x + 2);
                            if (v0 != 0u) *(uint32_t *)(dst + x) = (v0 >> sh) & m32;
                            if (v1 != 0u) *(uint32_t *)(dst + x + 2) = (v1 >> sh) & m32;
                            x += 4;
                        } while (x + 4 <= w && *(const uint32_t *)(mask + x) == 0xFFFFFFFFu);
                        x -= 4;
                    } else {
                        uint16_t b0 = dst[x + 0];
                        uint32_t v1 = *(const uint32_t *)(dst + x + 1);
                        uint16_t b3 = dst[x + 3];
                        if (b0 != 0u) dst[x + 0] = (uint16_t)((b0 >> sh) & m16);
                        if (v1 != 0u) *(uint32_t *)(dst + x + 1) = (v1 >> sh) & m32;
                        if (b3 != 0u) dst[x + 3] = (uint16_t)((b3 >> sh) & m16);
                    }
                    continue;
                }
                /* 零分支 4 像素展开 SWAR 混色（纯黑半透叠纯黑底零写回跳过） */
                uint32_t b0 = dst[x + 0];
                uint32_t b1 = dst[x + 1];
                uint32_t b2 = dst[x + 2];
                uint32_t b3 = dst[x + 3];
                if (c16 == 0u && (b0 | b1 | b2 | b3) == 0u) {
                    continue;
                }
                uint32_t r0 = ((full_fg + (((b0 | (b0 << 16)) & 0x07E0F81Fu) * full_inv)) >> 5) & 0x07E0F81Fu;
                uint32_t r1 = ((full_fg + (((b1 | (b1 << 16)) & 0x07E0F81Fu) * full_inv)) >> 5) & 0x07E0F81Fu;
                uint32_t r2 = ((full_fg + (((b2 | (b2 << 16)) & 0x07E0F81Fu) * full_inv)) >> 5) & 0x07E0F81Fu;
                uint32_t r3 = ((full_fg + (((b3 | (b3 << 16)) & 0x07E0F81Fu) * full_inv)) >> 5) & 0x07E0F81Fu;
                dst[x + 0] = (uint16_t)(r0 | (r0 >> 16));
                dst[x + 1] = (uint16_t)(r1 | (r1 >> 16));
                dst[x + 2] = (uint16_t)(r2 | (r2 >> 16));
                dst[x + 3] = (uint16_t)(r3 | (r3 >> 16));
                continue;
            }
            for (int k = 0; k < 4; ++k) {
                uint8_t m = (uint8_t)(m4 >> (k * 8));
                if (m > LV_OPA_MIN) {
                    uint8_t eff = (uint8_t)((m * opa_scale) >> 8);
                    if (eff > LV_OPA_MIN) dst[x + k] = mix_rgb565_swar(fg_x, dst[x + k], eff);
                }
            }
        }
        for (; x < w; ++x) {
            uint8_t m = mask[x];
            if (m > LV_OPA_MIN) {
                uint8_t eff = (uint8_t)((m * opa_scale) >> 8);
                if (eff > LV_OPA_MIN) dst[x] = mix_rgb565_swar(fg_x, dst[x], eff);
            }
        }
        row += dest_stride;
        mask += mask_stride;
    }
    return LV_RESULT_OK;
}

/* IRAM 128 位 PIE 通用高速行拷贝（支持任意源/目标 16B 对齐与非对齐偏移，供 LVGL 与位图合成器共用） */
static void IRAM_ATTR pie_copy_bytes_fast(uint8_t *dst, const uint8_t *src, size_t bytes) {
#if CONFIG_IDF_TARGET_ESP32S3
    if (bytes >= 64u) {
        const uint8_t *s = src;
        uint8_t *d = dst;
        size_t rem = bytes;
        if ((((uintptr_t)d ^ (uintptr_t)s) & 15u) == 0u) {
            while (rem > 0u && (((uintptr_t)d) & 15u) != 0u) {
                *d++ = *s++;
                rem--;
            }
            size_t cnt64 = rem >> 6;
            if (cnt64 > 0u) {
                pie_copy_aligned64(d, s, cnt64);
                d += cnt64 << 6;
                s += cnt64 << 6;
                rem &= 63u;
            }
            size_t cnt16 = rem >> 4;
            if (cnt16 > 0u) {
                pie_copy_aligned16(d, s, cnt16);
                d += cnt16 << 4;
                s += cnt16 << 4;
                rem &= 15u;
            }
            if (rem > 0u) {
                memcpy(d, s, rem);
            }
            return;
        }
        if (s_pie_copy_ok) {
            while (rem > 0u && (((uintptr_t)d) & 15u) != 0u) {
                *d++ = *s++;
                rem--;
            }
            if (rem >= 48u) {
                size_t blocks32 = (rem - 16u) >> 5;
                if (blocks32 > 0u) {
                    pie_copy_unaligned32(d, s, blocks32);
                    size_t done = blocks32 << 5;
                    d += done;
                    s += done;
                    rem -= done;
                }
            }
            if (rem > 0u) {
                memcpy(d, s, rem);
            }
            return;
        }
    }
#endif
    memcpy(dst, src, bytes);
}

lv_result_t IRAM_ATTR botbod_s3_rgb565_copy(const lv_draw_sw_blend_image_dsc_t *dsc) {
    int32_t w = dsc->dest_w;
    int32_t h = dsc->dest_h;
    if (w <= 0 || h <= 0) {
        return LV_RESULT_OK;
    }
    uint8_t *dst_row = (uint8_t *)dsc->dest_buf;
    const uint8_t *src_row = (const uint8_t *)dsc->src_buf;
    int32_t dst_stride = dsc->dest_stride;
    int32_t src_stride = dsc->src_stride;
    size_t line_bytes = (size_t)w * 2u;

    for (int32_t y = 0; y < h; ++y) {
        pie_copy_bytes_fast(dst_row, src_row, line_bytes);
        dst_row += dst_stride;
        src_row += src_stride;
    }
    return LV_RESULT_OK;
}

/* ---------------- SPI DMA 完成中断回调与同步等待 ---------------- */

static bool IRAM_ATTR disp_on_color_trans_done(esp_lcd_panel_io_handle_t panel_io,
                                               esp_lcd_panel_io_event_data_t *edata,
                                               void *user_ctx) {
    (void)panel_io;
    (void)edata;
    (void)user_ctx;

    int64_t done_us = esp_timer_get_time();
    /* 若此前发生过 DMA 50ms 超时复位，优先吸收迟到的旧事务中断，绝不误杀新事务 */
    unsigned stale = atomic_load_explicit(&s_dma_stale_completions, memory_order_relaxed);
    while (stale > 0u) {
        if (atomic_compare_exchange_weak_explicit(&s_dma_stale_completions, &stale, stale - 1u,
                                                  memory_order_acq_rel, memory_order_relaxed)) {
            return false;
        }
    }
    bool was_inflight = s_fctx.dma_inflight;
    if (was_inflight) {
        int64_t dt = done_us - s_fctx.inflight_start_us;
        if (dt > 0) {
            s_fctx.tx_us += (uint32_t)dt;
        }
        bool overlapped = check_stripe_tear_isr(s_fctx.inflight_y1, s_fctx.inflight_y2,
                                                s_fctx.inflight_start_us, done_us,
                                                s_fctx.frame_te_base_us, s_fctx.fast_60hz);
        if (overlapped) {
            s_fctx.tear_risk = true;
        }
        if (s_fctx.inflight_trace_idx < BOTBOD_DISP_MAX_TRACE_STRIPES) {
            s_fctx.cur_stripes[s_fctx.inflight_trace_idx].tx_us = (dt > 0) ? (uint32_t)dt : 0u;
            s_fctx.cur_stripes[s_fctx.inflight_trace_idx].tear = overlapped ? 1u : 0u;
        }
        s_fctx.dma_inflight = false;
    }

    if (was_inflight && s_lv_disp && !s_compositor_dma_mode) {
        lv_display_flush_ready(s_lv_disp);
    }

    BaseType_t woken = pdFALSE;
    if (was_inflight && s_dma_done_sem) {
        xSemaphoreGiveFromISR(s_dma_done_sem, &woken);
    }
    return (woken == pdTRUE);
}

static void disp_flush_wait_cb(lv_display_t *disp) {
    int64_t tw0 = esp_timer_get_time();
    while (disp->flushing) {
        if (xSemaphoreTake(s_dma_done_sem, pdMS_TO_TICKS(50)) != pdTRUE) {
            if (disp->flushing) {
                ESP_LOGW(TAG, "等待 QSPI DMA 完成超时，安全复位在飞事务状态避免卡死或迟到 ISR 污染");
                if (s_fctx.dma_inflight) {
                    atomic_fetch_add_explicit(&s_dma_stale_completions, 1u, memory_order_acq_rel);
                    s_fctx.dma_inflight = false;
                }
                s_fctx.tear_risk = true;
                (void)xSemaphoreTake(s_dma_done_sem, 0);
                lv_display_flush_ready(disp);
            }
            break;
        }
    }
    int64_t tw1 = esp_timer_get_time();
    if (tw1 > tw0) {
        s_fctx.flush_wait_us += (uint32_t)(tw1 - tw0);
    }
}

/* 微秒级精准等待：长间隔让出 CPU，短尾精确到 10us 级 */
static void wait_until_us(int64_t target_us) {
    while (1) {
        int64_t rem = target_us - esp_timer_get_time();
        if (rem <= 0) {
            break;
        }
        if (rem > 1500LL) {
            vTaskDelay(1);
        } else {
            esp_rom_delay_us((uint32_t)rem);
            break;
        }
    }
}

static atomic_bool s_psram_busy = ATOMIC_VAR_INIT(false);
static atomic_bool s_xfade_frame_active = ATOMIC_VAR_INIT(false);
static atomic_bool s_flash_always_safe = ATOMIC_VAR_INIT(true);
static atomic_uint_fast32_t s_flash_window_until_us32 = ATOMIC_VAR_INIT(0u);

/* 等到下一个 TE 消隐起点（60 帧模式用严格两端领先判定，既保 60 Hz 又保 0 撕裂） */
static void align_frame_start_to_te(bool fast_60hz, uint16_t y_min, uint16_t y_max,
                                    uint32_t first_stripe_tx_us, uint32_t est_wall_us) {
    if (!s_te.enabled || !s_te.blank_sem) {
        s_fctx.frame_te_base_us = esp_timer_get_time();
        return;
    }

    int64_t t_wait0 = esp_timer_get_time();
    int64_t blank_ts = 0;
    uint32_t seq = 0, period_us = 0, blank_us = 0;
    te_read_snapshot(&blank_ts, &seq, &period_us, &blank_us);
    uint32_t active_us = (period_us > blank_us + 1000u) ? (period_us - blank_us) : (period_us - 500u);

    int64_t age = (blank_ts > 0) ? (t_wait0 - blank_ts) : (int64_t)period_us;
    bool fresh_cycle = (seq != s_fctx.last_used_te_seq) && (blank_ts > 0) && (age >= 0);

    if (fast_60hz) {
        /*
         * 60 帧快跑模式严格两端领先防撕裂判定（支持 80 MHz 整屏 y_min=0 消隐内起跑）：
         * - 起点安全：此刻开始发首条时，扫描线尚未抵达 y_min（留 140 us 余量给 SPI 命令头）；
         * - 首条终点安全：首条 32 行写完时，扫描线尚未抵达 y_first_end；
         * - 整帧终点安全：整帧写完时，扫描线尚未抵达 y_max。
         */
        int32_t y_first_end = (int32_t)y_min + (int32_t)BOTBOD_DISP_STRIPE_H - 1;
        if (y_first_end > (int32_t)y_max) {
            y_first_end = (int32_t)y_max;
        }
        int64_t scan_reach_ymin = (int64_t)blank_us +
                                  ((int64_t)y_min * (int64_t)active_us) / (int64_t)s_ver_res;
        int64_t scan_reach_first_end = (int64_t)blank_us +
                                       ((int64_t)y_first_end * (int64_t)active_us) / (int64_t)s_ver_res;
        int64_t scan_reach_ymax = (int64_t)blank_us +
                                  ((int64_t)y_max * (int64_t)active_us) / (int64_t)s_ver_res;
        bool start_safe = (age + 140LL < scan_reach_ymin);
        bool first_end_safe = (age + (int64_t)first_stripe_tx_us + 200LL < scan_reach_first_end);
        bool end_safe = (age + (int64_t)est_wall_us + 500LL < scan_reach_ymax);
        if (fresh_cycle && start_safe && first_end_safe && end_safe) {
            s_fctx.frame_te_base_us = blank_ts;
            s_fctx.last_used_te_seq = seq;
            return;
        }
    } else {
        /*
         * 30 帧追扫模式物理起跑判定：
         * 首条本就必须等到扫描线越过 y_min + stripe_h + margin（约 2.3ms）才能发射，
         * 因此只要本周期尚未使用且当前尚未晚于首条合法起跑点超过 1.2ms（即完全没迟到！），
         * 直接承接当前周期立即起跑，锁死 2 个 TE 周期（29.7 FPS, <=34ms）且 0% 撕裂！
         */
        int32_t first_guard = (int32_t)y_min + (int32_t)BOTBOD_DISP_STRIPE_H + BOTBOD_CHASE_MARGIN_LINES;
        if (first_guard > (int32_t)s_ver_res) first_guard = (int32_t)s_ver_res;
        int64_t chase_start_us = (int64_t)blank_us +
                                 ((int64_t)first_guard * (int64_t)active_us) / (int64_t)s_ver_res;
        if (fresh_cycle && age <= chase_start_us + 2600LL) {
            s_fctx.frame_te_base_us = blank_ts;
            s_fctx.last_used_te_seq = seq;
            return;
        }
    }

    /* 清除陈旧信号量后阻塞等待下一次消隐起点中断；若离下次消隐 > 460us，开放闪存安全窗白捡 ~2.5ms 预读带宽 */
    (void)xSemaphoreTake(s_te.blank_sem, 0);
    int64_t rem_to_next = (blank_ts > 0 && period_us > 4000u)
                              ? ((blank_ts + (int64_t)period_us) - esp_timer_get_time())
                              : 0LL;
    if (!atomic_load_explicit(&s_flash_always_safe, memory_order_acquire) &&
        rem_to_next > 460LL && rem_to_next < (int64_t)period_us) {
        uint32_t te_until = (uint32_t)(blank_ts + (int64_t)period_us - 340LL);
        if (te_until == 0u) te_until = 1u;
        atomic_store_explicit(&s_flash_window_until_us32, te_until, memory_order_release);
    }
    if (xSemaphoreTake(s_te.blank_sem, pdMS_TO_TICKS(28)) == pdTRUE) {
        atomic_store_explicit(&s_flash_window_until_us32, 0u, memory_order_release);
        te_read_snapshot(&blank_ts, &seq, &period_us, &blank_us);
        s_fctx.frame_te_base_us = blank_ts;
        s_fctx.last_used_te_seq = seq;
    } else {
        atomic_store_explicit(&s_flash_window_until_us32, 0u, memory_order_release);
        s_fctx.frame_te_base_us = esp_timer_get_time();
    }

    int64_t wdt = esp_timer_get_time() - t_wait0;
    if (wdt > 0) {
        s_fctx.te_wait_us += (uint32_t)wdt;
    }
}

/* ---------------- LVGL 9 显示事件与条带刷屏回调 ---------------- */

/* CO5300 必需的 2 像素偶起奇终对齐 */
static void disp_rounder_event_cb(lv_event_t *e) {
    lv_area_t *area = (lv_area_t *)lv_event_get_param(e);
    if (!area) {
        return;
    }
    area->x1 = (area->x1 >> 1) << 1;
    area->y1 = (area->y1 >> 1) << 1;
    area->x2 = ((area->x2 >> 1) << 1) + 1;
    area->y2 = ((area->y2 >> 1) << 1) + 1;
    if (area->x2 >= (int32_t)s_hor_res) {
        area->x2 = (int32_t)s_hor_res - 1;
    }
    if (area->y2 >= (int32_t)s_ver_res) {
        area->y2 = (int32_t)s_ver_res - 1;
    }
}

static void disp_render_start_cb(lv_event_t *e) {
    lv_display_t *disp = lv_event_get_target(e);
    if (!disp) {
        return;
    }

    uint32_t total_bytes = 0u;
    uint32_t ymin_first_bytes = 0u;
    uint16_t y_min = s_ver_res;
    uint16_t y_max = 0u;
    for (uint32_t i = 0; i < disp->inv_p; ++i) {
        if (disp->inv_area_joined[i]) {
            continue;
        }
        const lv_area_t *a = &disp->inv_areas[i];
        int32_t w = a->x2 - a->x1 + 1;
        int32_t h = a->y2 - a->y1 + 1;
        if (w > 0 && h > 0) {
            total_bytes += (uint32_t)w * (uint32_t)h * 2u;
            if (a->y1 >= 0 && (uint16_t)a->y1 < y_min) {
                y_min = (uint16_t)a->y1;
                int32_t fh = h > (int32_t)BOTBOD_DISP_STRIPE_H ? (int32_t)BOTBOD_DISP_STRIPE_H : h;
                ymin_first_bytes = (uint32_t)w * (uint32_t)fh * 2u;
                if (ymin_first_bytes > BOTBOD_DISP_STRIPE_BYTES) {
                    ymin_first_bytes = BOTBOD_DISP_STRIPE_BYTES;
                }
            }
            if (a->y2 >= 0 && (uint16_t)a->y2 > y_max) y_max = (uint16_t)a->y2;
        }
    }
    if (y_min > y_max) {
        y_min = 0u;
        y_max = (uint16_t)(s_ver_res - 1u);
    }

    int64_t blank_ts = 0;
    uint32_t seq = 0, period_us = 0, blank_us = 0;
    te_read_snapshot(&blank_ts, &seq, &period_us, &blank_us);

    /* 实际 QSPI 有效传输时间（计入条带 SPI 头约 1.22x 实测系数）：80 MHz 整屏约 13.2 ms < 0.88*16.8 ms */
    uint32_t qhz = s_qspi_hz ? s_qspi_hz : 40000000u;
    uint64_t est_tx_us = ((uint64_t)total_bytes * 2440000ULL) / (uint64_t)qhz;
    /* 同时结合历史实测有效吞吐估算整帧墙钟耗时，避免渲染慢于扫描线时误选 60 帧快跑被追尾 */
    uint32_t def_per_kb = (qhz >= 70000000u) ? 33u : 64u;
    uint32_t per_kb = s_fctx.ema_wall_per_kb_us ? s_fctx.ema_wall_per_kb_us : def_per_kb;
    uint64_t est_wall_us = ((uint64_t)(total_bytes + 1023u) / 1024ULL) * (uint64_t)per_kb;
    if (est_wall_us < est_tx_us) {
        est_wall_us = est_tx_us;
    }
    uint32_t active_us = (period_us > blank_us + 1000u) ? (period_us - blank_us) : (period_us - 500u);
    int32_t y_first_end = (int32_t)y_min + (int32_t)BOTBOD_DISP_STRIPE_H - 1;
    if (y_first_end > (int32_t)y_max) {
        y_first_end = (int32_t)y_max;
    }
    int64_t scan_reach_first_end = (int64_t)blank_us +
                                   ((int64_t)y_first_end * (int64_t)active_us) / (int64_t)s_ver_res;
    uint32_t first_stripe_bytes = ymin_first_bytes ? ymin_first_bytes
                                                   : (total_bytes < BOTBOD_DISP_STRIPE_BYTES ? total_bytes : BOTBOD_DISP_STRIPE_BYTES);
    uint64_t first_tx_us = ((uint64_t)first_stripe_bytes * 2440000ULL) / (uint64_t)qhz + 180ULL;
    bool fast_60 = (est_tx_us * 100ULL < (uint64_t)period_us * 88ULL) &&
                   (est_wall_us * 100ULL < (uint64_t)period_us * 88ULL) &&
                   ((int64_t)first_tx_us + 200LL < scan_reach_first_end);

    uint32_t saved_seq = s_fctx.last_used_te_seq;
    uint32_t saved_ema = s_fctx.ema_wall_per_kb_us;
    memset(&s_fctx, 0, sizeof(s_fctx));
    s_fctx.last_used_te_seq = saved_seq;
    s_fctx.ema_wall_per_kb_us = saved_ema;
    s_fctx.active = true;
    s_fctx.fast_60hz = fast_60;
    s_fctx.est_bytes = total_bytes;
    s_fctx.y_min = y_min;
    s_fctx.y_max = y_max;
    s_fctx.render_seg_start_us = esp_timer_get_time();
    if (botbod_ui_menu_is_main_page() && botbod_avatar_needs_frame_lock()) {
        s_fctx.avatar_frame_locked = botbod_avatar_lock_frame(20);
    }
}

static void disp_render_ready_cb(lv_event_t *e) {
    (void)e;
    if (!s_fctx.active) {
        return;
    }

    /* 等待尾条 DMA 落屏，保证本帧传输时间、撕裂检测与外部亮度命令均严格串行无竞态 */
    uint32_t wait_before_tail = s_fctx.flush_wait_us;
    if (s_lv_disp) {
        disp_flush_wait_cb(s_lv_disp);
    }
    s_fctx.end_wait_us = s_fctx.flush_wait_us - wait_before_tail;
    if (s_fctx.avatar_frame_locked) {
        s_fctx.avatar_frame_locked = false;
        botbod_avatar_unlock_frame();
    }

    int64_t frame_done_us = esp_timer_get_time();
    /* 仅扣除条带间的 DMA 等待（wait_before_tail），得到精确的纯 CPU 渲染耗时 */
    uint32_t pure_render_us = (s_fctx.render_us > wait_before_tail)
                                  ? (s_fctx.render_us - wait_before_tail)
                                  : 0u;

    /* 更新精确的不含 TE 等待的有效帧发射到落屏耗时/KB 滑动均值（first_tx_start_us -> frame_done_us） */
    if (s_fctx.actual_bytes >= 32768u && s_fctx.first_tx_start_us > 0) {
        int64_t active_span = frame_done_us - s_fctx.first_tx_start_us;
        if (active_span > 500LL && active_span < 80000LL) {
            uint32_t sample_kb = (uint32_t)(((uint64_t)active_span * 1024ULL) /
                                            (uint64_t)s_fctx.actual_bytes);
            if (sample_kb >= 20u && sample_kb <= 200u) {
                s_fctx.ema_wall_per_kb_us = s_fctx.ema_wall_per_kb_us
                                                ? ((s_fctx.ema_wall_per_kb_us * 3u + sample_kb) / 4u)
                                                : sample_kb;
            }
        }
    }

    int64_t blank_ts = 0;
    uint32_t seq = 0, period_us = 0, blank_us = 0;
    te_read_snapshot(&blank_ts, &seq, &period_us, &blank_us);
    botbod_perf_set_te_metrics(period_us, blank_us, s_te.edge_count);

    if (s_fctx.actual_bytes > 0u) {
        portENTER_CRITICAL(&s_perf_mux);
        uint32_t n = s_fctx.cur_stripe_cnt;
        if (n > BOTBOD_DISP_MAX_TRACE_STRIPES) n = BOTBOD_DISP_MAX_TRACE_STRIPES;
        if (s_last_stripes && n > 0u) {
            memcpy(s_last_stripes, s_fctx.cur_stripes, n * sizeof(botbod_stripe_trace_t));
        }
        s_last_stripe_cnt = n;
        s_last_frame_fast60 = s_fctx.fast_60hz;
        portEXIT_CRITICAL(&s_perf_mux);
        botbod_perf_record_frame(pure_render_us, s_fctx.swap_us,
                                 s_fctx.te_wait_us, s_fctx.tx_us,
                                 s_fctx.actual_bytes, s_fctx.fast_60hz,
                                 s_fctx.tear_risk);
        /* 同步记录物理面板呈现时刻（按实际 TE 扫描周期对齐：快跑模式在当期呈现，追扫模式在写入完成后的下一 TE 周期呈现） */
        int64_t present_ts = frame_done_us;
        if (s_te.enabled && s_fctx.frame_te_base_us > 0 && period_us >= 10000u) {
            if (s_fctx.fast_60hz) {
                present_ts = s_fctx.frame_te_base_us;
            } else {
                int64_t elapsed = frame_done_us - s_fctx.frame_te_base_us;
                int64_t cycles = (elapsed > 0) ? (elapsed / (int64_t)period_us + 1LL) : 1LL;
                present_ts = s_fctx.frame_te_base_us + cycles * (int64_t)period_us;
            }
        }
        record_present_ts(present_ts);
        /* 消除 LVGL 10ms 刷新定时器与 16.8ms TE 之间的拍频失步：本帧长于 10ms 时立即准许下一轮脏区检查 */
        if (s_lv_disp && s_fctx.frame_te_base_us > 0 &&
            (frame_done_us - s_fctx.frame_te_base_us) >= 4000LL) {
            lv_timer_t *rt = lv_display_get_refr_timer(s_lv_disp);
            if (rt) {
                lv_timer_ready(rt);
            }
        }
    }
    s_fctx.active = false;
    botbod_avatar_on_display_frame_done();
}

static void disp_flush_cb(lv_display_t *disp, const lv_area_t *area, uint8_t *px_map) {
    if (atomic_load(&s_disp_asleep)) {
        lv_display_flush_ready(disp);
        return;
    }
    int64_t t_enter = esp_timer_get_time();
    uint32_t seg_fwait = s_fctx.flush_wait_us - s_fctx.prev_flush_wait_us;
    s_fctx.prev_flush_wait_us = s_fctx.flush_wait_us;
    uint32_t seg_total = (s_fctx.render_seg_start_us > 0 && t_enter > s_fctx.render_seg_start_us)
                             ? (uint32_t)(t_enter - s_fctx.render_seg_start_us)
                             : 0u;
    s_fctx.render_us += seg_total;
    uint32_t seg_pure_render = (seg_total > seg_fwait) ? (seg_total - seg_fwait) : 0u;
    uint32_t prev_te = s_fctx.te_wait_us;

    int32_t w = area->x2 - area->x1 + 1;
    int32_t h = area->y2 - area->y1 + 1;
    if (w <= 0 || h <= 0 || !s_panel) {
        lv_display_flush_ready(disp);
        s_fctx.render_seg_start_us = esp_timer_get_time();
        return;
    }

    /* 防御性步幅紧凑打包（当前 STRIDE_ALIGN=1 默认零拷贝跳过） */
    size_t row_bytes = (size_t)w * 2u;
    size_t src_stride = disp->buf_act ? disp->buf_act->header.stride : row_bytes;
    if (src_stride > row_bytes) {
        uint8_t *src = px_map + src_stride;
        uint8_t *dst = px_map + row_bytes;
        for (int32_t y = 1; y < h; ++y) {
            memmove(dst, src, row_bytes);
            src += src_stride;
            dst += row_bytes;
        }
    }

    /* 1. 在内部 SRAM 上对 <=30 KB 条带执行原位 32 位展开字节序翻转 */
    int64_t t_swap0 = esp_timer_get_time();
    size_t pixels = (size_t)w * (size_t)h;
    swap_rgb565_sram_fast(px_map, pixels);
    int64_t t_swap1 = esp_timer_get_time();
    s_fctx.swap_us += (uint32_t)(t_swap1 - t_swap0);
    s_fctx.actual_bytes += (uint32_t)(pixels * 2u);

    /* 2. TE 首条消隐对齐与双模式写入节奏控制 */
    uint32_t stripe_tx_us = (uint32_t)(((uint64_t)(pixels * 2u) * 2000000ULL) /
                                       (uint64_t)(s_qspi_hz ? s_qspi_hz : 40000000u)) + 200u;
    uint32_t est_tx_us = (uint32_t)(((uint64_t)s_fctx.est_bytes * 2000000ULL) /
                                    (uint64_t)(s_qspi_hz ? s_qspi_hz : 40000000u));
    uint32_t per_kb = s_fctx.ema_wall_per_kb_us ? s_fctx.ema_wall_per_kb_us : 80u;
    uint32_t est_wall_us = (uint32_t)(((uint64_t)(s_fctx.est_bytes + 1023u) / 1024ULL) * per_kb);
    if (est_wall_us < est_tx_us) {
        est_wall_us = est_tx_us;
    }
    if (s_fctx.stripe_idx == 0u) {
        align_frame_start_to_te(s_fctx.fast_60hz, s_fctx.y_min, s_fctx.y_max,
                                stripe_tx_us, est_wall_us);
    }

    if (!s_fctx.fast_60hz && s_te.enabled) {
        /*
         * 30 帧追扫模式（紧跟在周期 0 扫描线后面写并逐条节流）：
         * 确保本条底边 y2 + margin 已被周期 0 扫描线越过后再发 DMA，
         * 既绝不撞上前方的周期 0 扫描线，又在周期 1 扫描线追上之前完成整帧！
         */
        int64_t blank_ts = 0;
        uint32_t seq = 0, period_us = 0, blank_us = 0;
        te_read_snapshot(&blank_ts, &seq, &period_us, &blank_us);
        uint32_t active_us = (period_us > blank_us + 1000u) ? (period_us - blank_us) : (period_us - 500u);

        int32_t guard_y = area->y2 + BOTBOD_CHASE_MARGIN_LINES;
        if (guard_y > (int32_t)s_ver_res) {
            guard_y = (int32_t)s_ver_res;
        }
        int64_t target_us = s_fctx.frame_te_base_us + (int64_t)blank_us +
                            ((int64_t)guard_y * (int64_t)active_us) / (int64_t)s_ver_res;
        int64_t now_us = esp_timer_get_time();
        if (now_us < target_us && (target_us - now_us) < (int64_t)period_us) {
            wait_until_us(target_us);
            int64_t wdt = esp_timer_get_time() - now_us;
            if (wdt > 0) {
                s_fctx.te_wait_us += (uint32_t)wdt;
            }
        }
    }
    s_fctx.stripe_idx++;

    /* 3. 提交 QSPI DMA 异步传输并立即返回，让 LVGL 并行渲染下一条带到另一块内部缓冲 */
    uint32_t tidx = s_fctx.cur_stripe_cnt;
    if (tidx < BOTBOD_DISP_MAX_TRACE_STRIPES) {
        botbod_stripe_trace_t *tr = &s_fctx.cur_stripes[tidx];
        tr->x1 = (int16_t)area->x1;
        tr->y1 = (int16_t)area->y1;
        tr->x2 = (int16_t)area->x2;
        tr->y2 = (int16_t)area->y2;
        tr->render_us = seg_pure_render;
        tr->fwait_us = seg_fwait;
        tr->swap_us = (uint32_t)(t_swap1 - t_swap0);
        tr->te_us = s_fctx.te_wait_us - prev_te;
        tr->tx_us = 0u;
        tr->tear = 0u;
        s_fctx.cur_stripe_cnt = tidx + 1u;
    }
    (void)xSemaphoreTake(s_dma_done_sem, 0);
    s_fctx.inflight_y1 = area->y1;
    s_fctx.inflight_y2 = area->y2;
    s_fctx.inflight_trace_idx = tidx;
    s_fctx.inflight_start_us = esp_timer_get_time();
    if (s_fctx.first_tx_start_us == 0) {
        s_fctx.first_tx_start_us = s_fctx.inflight_start_us;
    }
    s_fctx.dma_inflight = true;

    esp_err_t ret = esp_lcd_panel_draw_bitmap(s_panel, area->x1, area->y1,
                                              area->x2 + 1, area->y2 + 1, px_map);
    if (ret != ESP_OK) {
        ESP_LOGE(TAG, "条带 DMA 发送失败 (%s)", esp_err_to_name(ret));
        s_fctx.dma_inflight = false;
        xSemaphoreGive(s_dma_done_sem);
        lv_display_flush_ready(disp);
    }

    s_fctx.render_seg_start_us = esp_timer_get_time();
}

/* ---------------- 位图合成器（模拟显卡）：离屏快照捕获 + 内部 DMA 双条带 PIE 矢量直出 ---------------- */

static void disp_refr_start_cb(lv_event_t *e) {
    lv_display_t *disp = lv_event_get_target(e);
    if (!disp || disp->inv_p == 0u) {
        return;
    }
    if (atomic_load(&s_disp_asleep)) {
        /* 硬件面板已进入 Sleep In 低功耗休眠，跳过全部刷屏绘制直至唤醒整屏重绘 */
        disp->inv_p = 0u;
        return;
    }
    if (!s_compositor_cb) {
        return;
    }
    /* 先刷新活动屏与顶层待决布局，杜绝合成器直出清零 inv_p 后由 lv_obj_update_layout 补脏触发二次 LVGL 软渲染 */
    if (disp->act_scr) {
        lv_obj_update_layout(disp->act_scr);
    }
    if (disp->top_layer) {
        lv_obj_update_layout(disp->top_layer);
    }
    if (s_compositor_cb()) {
        /* 合成器已以硬件级 60 帧双条带流水线完成本帧直出，跳过冗余 LVGL 树软渲染 */
        disp->inv_p = 0u;
    }
}

#define BOTBOD_SUB_SPARSE_CAP 16384u
#define BOTBOD_SUB_SPARSE_MAX_H 128
typedef struct {
    uint16_t x;
    uint16_t px;
} botbod_sub_sparse_px_t;
static botbod_sub_sparse_px_t *s_sub_sparse = NULL;
static uint16_t s_sub_row_off[BOTBOD_SUB_SPARSE_MAX_H + 1];
static const uint16_t *s_sub_sparse_src = NULL;
static int32_t s_sub_sparse_w = 0;
static int32_t s_sub_sparse_h = 0;
static bool s_sub_sparse_valid = false;
static uint32_t s_theme_accent_hex = 0xF4C430u;
static uint8_t s_home_sub_mode = 1u; /* 0 = 无框纯白思考短词，1 = 柔冷白 r=34 实心大圆角回复卡 */
static uint8_t s_home_sub_opa = 255u; /* 0..255 字幕/回复卡透明度，255 走原 128 位矢量极速直出 */
static int32_t s_home_sub_dy = 0; /* 回复卡入场/退场垂直滑移偏移（零重拍快照） */
static int32_t s_home_compose_shift_y = 0; /* 硬件直出精灵垂直构图偏移（支持 60 FPS 平滑插值） */
static uint16_t s_home_avatar_scale_q8 = 256u; /* 主页精灵微缩比例 Q8（256=100%原大快路径，113≈44%底部托底） */
static int32_t s_home_avatar_cy = 233; /* 主页微缩精灵垂直视觉中心（常态 233，回复态底部托底 358） */
static bool s_home_reply_chrome_vis = false;
static uint8_t s_home_reply_audio_q8 = 0u;
static uint8_t s_home_reply_chrome_opa = 255u;
static uint8_t s_home_reply_page_idx = 0u;
static uint8_t s_home_reply_page_count = 1u;

void botbod_disp_set_theme_accent(uint32_t hex_rgb) {
    s_theme_accent_hex = hex_rgb & 0xFFFFFFu;
}

void botbod_disp_set_home_sub_mode(uint8_t mode) {
    s_home_sub_mode = mode;
}

void botbod_disp_set_home_sub_opa(uint8_t opa) {
    s_home_sub_opa = opa;
}

void botbod_disp_set_home_sub_dy(int32_t dy) {
    if (dy < -48) dy = -48;
    if (dy > 48) dy = 48;
    s_home_sub_dy = dy;
}

void botbod_disp_set_home_compose_shift(int32_t shift_y) {
    if (shift_y < -96) shift_y = -96;
    if (shift_y > 180) shift_y = 180;
    s_home_compose_shift_y = shift_y;
}

void botbod_disp_set_home_avatar_mini(uint16_t scale_q8, int32_t center_y) {
    if (scale_q8 < 64u) scale_q8 = 64u;
    if (scale_q8 > 256u) scale_q8 = 256u;
    if (center_y < 120) center_y = 120;
    if (center_y > 420) center_y = 420;
    s_home_avatar_scale_q8 = scale_q8;
    s_home_avatar_cy = center_y;
}

void botbod_disp_set_home_reply_chrome(bool visible, uint8_t audio_lvl_q8) {
    s_home_reply_chrome_vis = visible;
    s_home_reply_audio_q8 = audio_lvl_q8;
}

void botbod_disp_set_home_reply_chrome_opa(uint8_t opa) {
    s_home_reply_chrome_opa = opa;
}

void botbod_disp_set_home_reply_pages(uint8_t page_idx, uint8_t page_count) {
    if (page_count < 1u) page_count = 1u;
    if (page_count > 4u) page_count = 4u;
    if (page_idx >= page_count) page_idx = (uint8_t)(page_count - 1u);
    s_home_reply_page_idx = page_idx;
    s_home_reply_page_count = page_count;
}

void botbod_disp_set_compositor(botbod_disp_compositor_fn fn) {
    s_compositor_cb = fn;
}

bool IRAM_ATTR botbod_disp_is_psram_busy(void) {
    return atomic_load_explicit(&s_psram_busy, memory_order_acquire);
}

bool IRAM_ATTR botbod_disp_is_xfade_active(void) {
    return atomic_load_explicit(&s_xfade_frame_active, memory_order_acquire);
}

bool IRAM_ATTR botbod_disp_is_flash_always_safe(void) {
    return atomic_load_explicit(&s_flash_always_safe, memory_order_acquire);
}

bool IRAM_ATTR botbod_disp_is_flash_window_safe(void) {
    if (atomic_load_explicit(&s_flash_always_safe, memory_order_acquire)) {
        return true;
    }
    uint32_t until32 = atomic_load_explicit(&s_flash_window_until_us32, memory_order_acquire);
    if (until32 == 0u) {
        return false;
    }
    uint32_t now32 = (uint32_t)esp_timer_get_time();
    return ((int32_t)(until32 - now32)) > 0;
}

void botbod_disp_register_frame_timer(lv_timer_t *timer) {
    s_frame_wake_timer = timer;
}

void botbod_disp_wake_lvgl(void) {
    atomic_store_explicit(&s_frame_wake_pending, true, memory_order_release);
    if (s_lvgl_task) {
        xTaskNotifyGive(s_lvgl_task);
    }
}

static void wait_compositor_dma_idle(void) {
    while (s_fctx.dma_inflight) {
        if (xSemaphoreTake(s_dma_done_sem, pdMS_TO_TICKS(50)) != pdTRUE) {
            if (s_fctx.dma_inflight) {
                ESP_LOGW(TAG, "合成器等待 QSPI DMA 完成超时，安全复位在飞事务状态");
                atomic_fetch_add_explicit(&s_dma_stale_completions, 1u, memory_order_acq_rel);
                s_fctx.dma_inflight = false;
                s_fctx.tear_risk = true;
                (void)xSemaphoreTake(s_dma_done_sem, 0);
            }
            break;
        }
    }
}

void botbod_disp_wait_dma_idle(void) {
    wait_compositor_dma_idle();
    if (s_lv_disp && s_lv_disp->flushing) {
        disp_flush_wait_cb(s_lv_disp);
    }
}

void botbod_disp_set_sleep(bool asleep) {
    atomic_store(&s_disp_asleep, asleep);
    if (asleep) {
        s_touch_pressed = false;
        s_touch_swallow_wakeup = false;
        atomic_store(&s_touch_irq_pending, false);
        if (s_touch_sem) {
            (void)xSemaphoreTake(s_touch_sem, 0);
        }
        if (s_te.enabled && s_te.gpio != GPIO_NUM_NC) {
            (void)gpio_intr_disable(s_te.gpio);
            if (s_te.blank_sem) {
                (void)xSemaphoreTake(s_te.blank_sem, 0);
            }
        }
        if (s_lv_disp) {
            lv_timer_t *rt = lv_display_get_refr_timer(s_lv_disp);
            if (rt) {
                lv_timer_set_period(rt, 80u);
            }
        }
        if (s_lv_indev) {
            lv_timer_t *it = lv_indev_get_read_timer(s_lv_indev);
            if (it) {
                lv_timer_set_period(it, 50u);
            }
        }
        return;
    }

    if (s_te.enabled && s_te.gpio != GPIO_NUM_NC) {
        portENTER_CRITICAL(&s_te.mux);
        s_te.last_edge_us = 0;
        s_te.last_blank_start_us = 0;
        s_te.last_scan_start_us = 0;
        portEXIT_CRITICAL(&s_te.mux);
        if (s_te.blank_sem) {
            (void)xSemaphoreTake(s_te.blank_sem, 0);
        }
        (void)gpio_intr_enable(s_te.gpio);
    }
    if (s_lv_indev) {
        lv_timer_t *it = lv_indev_get_read_timer(s_lv_indev);
        if (it) {
            lv_timer_set_period(it, 10u);
            lv_timer_ready(it);
        }
    }
    if (s_lv_disp) {
        lv_timer_t *rt = lv_display_get_refr_timer(s_lv_disp);
        if (rt) {
            lv_timer_set_period(rt, 10u);
            lv_timer_ready(rt);
        }
        lv_obj_t *scr = lv_display_get_screen_active(s_lv_disp);
        if (scr) {
            lv_obj_invalidate(scr);
        }
    }
    botbod_perf_reset();
    botbod_disp_wake_lvgl();
}

static uint16_t IRAM_ATTR rgb888_to_rgb565_le(uint32_t hex) {
    uint16_t r = (uint16_t)((hex >> 16) & 0xFFu);
    uint16_t g = (uint16_t)((hex >> 8) & 0xFFu);
    uint16_t b = (uint16_t)(hex & 0xFFu);
    return (uint16_t)(((r & 0xF8u) << 8) | ((g & 0xFCu) << 3) | (b >> 3));
}

static uint16_t IRAM_ATTR lerp_rgb565_q8(uint32_t hex_a, uint32_t hex_b, int32_t t_q8) {
    if (t_q8 <= 0) return rgb888_to_rgb565_le(hex_a);
    if (t_q8 >= 256) return rgb888_to_rgb565_le(hex_b);
    uint32_t inv = (uint32_t)(256 - t_q8);
    uint32_t r = (((hex_a >> 16) & 0xFFu) * inv + ((hex_b >> 16) & 0xFFu) * (uint32_t)t_q8) >> 8;
    uint32_t g = (((hex_a >> 8) & 0xFFu) * inv + ((hex_b >> 8) & 0xFFu) * (uint32_t)t_q8) >> 8;
    uint32_t b = ((hex_a & 0xFFu) * inv + (hex_b & 0xFFu) * (uint32_t)t_q8) >> 8;
    return (uint16_t)(((r & 0xF8u) << 8) | ((g & 0xFCu) << 3) | (b >> 3));
}

/* 在内部 SRAM 条带中直接绘制底部三页弹性拉伸指示点（与 dot_bar 像素级对齐：y=440..446，居中） */
static void draw_page_dots_in_stripe(uint16_t *stripe, int32_t stripe_x0,
                                     int32_t stripe_w, int32_t stripe_y0,
                                     int32_t stripe_y1,
                                     int32_t page_idx, int32_t frac_q8) {
    const int32_t dot_y0 = 440;
    const int32_t dot_y1 = 446;
    if (stripe_y1 < dot_y0 || stripe_y0 > dot_y1) {
        return;
    }
    if (page_idx < 0) page_idx = 0;
    if (page_idx > 2) page_idx = 2;
    if (frac_q8 < 0) frac_q8 = 0;
    if (frac_q8 > 256) frac_q8 = 256;

    int32_t widths[3] = {7, 7, 7};
    uint16_t colors[3];
    const uint32_t col_dim = 0x484B56u;
    const uint32_t col_act = s_theme_accent_hex;
    for (int i = 0; i < 3; ++i) {
        int32_t w_q8 = 0;
        if (i == page_idx) {
            w_q8 = 256 - frac_q8;
        } else if (i == page_idx + 1) {
            w_q8 = frac_q8;
        }
        widths[i] = 7 + ((15 * w_q8 + 128) >> 8); /* 7..22 px 弹性拉伸 */
        colors[i] = lerp_rgb565_q8(col_dim, col_act, w_q8);
    }

    const int32_t gap = 8;
    int32_t total_w = widths[0] + widths[1] + widths[2] + gap * 2;
    int32_t cur_x = ((int32_t)s_hor_res - total_w) / 2;

    int32_t draw_y0 = (stripe_y0 > dot_y0) ? stripe_y0 : dot_y0;
    int32_t draw_y1 = (stripe_y1 < dot_y1) ? stripe_y1 : dot_y1;

    for (int i = 0; i < 3; ++i) {
        int32_t dx0 = cur_x;
        int32_t dx1 = cur_x + widths[i] - 1;
        uint16_t col = colors[i];
        for (int32_t y = draw_y0; y <= draw_y1; ++y) {
            /* 7px 高胶囊圆角（首末行左右各缩 2px，次末行缩 1px） */
            int32_t ly = y - dot_y0;
            int32_t trim = (ly == 0 || ly == 6) ? 2 : ((ly == 1 || ly == 5) ? 1 : 0);
            int32_t rx0 = dx0 + trim;
            int32_t rx1 = dx1 - trim;
            if (rx0 < stripe_x0) rx0 = stripe_x0;
            if (rx1 >= stripe_x0 + stripe_w) rx1 = stripe_x0 + stripe_w - 1;
            if (rx0 <= rx1) {
                uint16_t *row = stripe + (size_t)(y - stripe_y0) * (size_t)stripe_w;
                for (int32_t x = rx0; x <= rx1; ++x) {
                    row[x - stripe_x0] = col;
                }
            }
        }
        cur_x += widths[i] + gap;
    }
}

static uint16_t s_reply_glow_lut[256];
static uint32_t s_reply_glow_lut_hex = 0xFFFFFFFFu;

static void ensure_reply_glow_lut(uint32_t accent_hex) {
    if (s_reply_glow_lut_hex == accent_hex) {
        return;
    }
    const uint32_t base_r = (accent_hex >> 16) & 0xFFu;
    const uint32_t base_g = (accent_hex >> 8) & 0xFFu;
    const uint32_t base_b = accent_hex & 0xFFu;
    s_reply_glow_lut[0] = 0u;
    for (uint32_t w_q8 = 1u; w_q8 < 256u; ++w_q8) {
        uint32_t hi = (w_q8 > 148u) ? ((w_q8 - 148u) * 118u) >> 8 : 0u;
        uint32_t r8 = ((base_r * w_q8) >> 8) + hi;
        uint32_t g8 = ((base_g * w_q8) >> 8) + hi;
        uint32_t b8 = ((base_b * w_q8) >> 8) + hi;
        if (r8 > 255u) r8 = 255u;
        if (g8 > 255u) g8 = 255u;
        if (b8 > 255u) b8 = 255u;
        s_reply_glow_lut[w_q8] = (uint16_t)(((r8 >> 3) << 11) | ((g8 >> 2) << 5) | (b8 >> 3));
    }
    s_reply_glow_lut_hex = accent_hex;
}

static inline uint16_t IRAM_ATTR add_sat_rgb565_px(uint16_t dst, uint16_t add_px) {
    uint32_t dr = ((uint32_t)(dst >> 11) & 31u) + ((uint32_t)(add_px >> 11) & 31u);
    uint32_t dg = ((uint32_t)(dst >> 5) & 63u) + ((uint32_t)(add_px >> 5) & 63u);
    uint32_t db = ((uint32_t)dst & 31u) + ((uint32_t)add_px & 31u);
    if (dr > 31u) dr = 31u;
    if (dg > 63u) dg = 63u;
    if (db > 31u) db = 31u;
    return (uint16_t)((dr << 11) | (dg << 5) | db);
}

/* 在内部 SRAM 条带中直接绘制 Muse Charm 原版顶部弧形呼吸柔光晕（IRAM 零乘法查表镜像绘制 < 140us）与真实分页圆点 */
static void IRAM_ATTR draw_reply_chrome_in_stripe(uint16_t *stripe, int32_t stripe_w,
                                                  int32_t stripe_y0, int32_t stripe_y1) {
    /* y = 10..65（共 56 行）：上区柔和极光雾晕，亮脊聚焦于 y=44..47 呼应下方气泡顶弧，向下 y=48..60 柔顺融黑 */
    static const uint8_t k_glow_vy[56] = {
          0,   2,   5,   8,  11,  15,  19,  23,  27,  32,  37,  42,  47,  52,  58,  64,
         70,  76,  83,  90,  97, 105, 113, 122, 132, 143, 155, 168, 182, 196, 210, 224,
        236, 246, 253, 255, 248, 232, 208, 178, 146, 114,  86,  62,  42,  27,  16,   8,
          3,   1,   0,   0,   0,   0,   0,   0,
    };
    static const uint8_t k_glow_max_rx[56] = {
         42,  47,  51,  56,  59,  63,  66,  69,  72,  75,  78,  81,  83,  86,  88,  91,
         93,  95,  97,  99, 101, 103, 105, 107, 109, 111, 113, 114, 116, 118, 119, 121,
        122, 124, 126, 127, 128, 130, 131, 133, 134, 135, 137, 138, 139, 141, 142, 143,
        144, 146, 147, 148, 149, 150, 151, 152,
    };
    static const uint8_t k_hermite_q8[257] = {
        255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 254, 254, 254, 254, 253, 253,
        253, 252, 252, 251, 251, 251, 250, 250, 249, 249, 248, 248, 247, 246, 246, 245,
        245, 244, 243, 242, 242, 241, 240, 239, 239, 238, 237, 236, 235, 235, 234, 233,
        232, 231, 230, 229, 228, 227, 226, 225, 224, 223, 222, 221, 220, 219, 218, 217,
        216, 214, 213, 212, 211, 210, 209, 207, 206, 205, 204, 202, 201, 200, 199, 197,
        196, 195, 194, 192, 191, 190, 188, 187, 186, 184, 183, 181, 180, 179, 177, 176,
        175, 173, 172, 170, 169, 167, 166, 165, 163, 162, 160, 159, 157, 156, 154, 153,
        151, 150, 148, 147, 145, 144, 142, 141, 139, 138, 136, 135, 133, 132, 130, 129,
        128, 126, 125, 123, 122, 120, 119, 117, 116, 114, 113, 111, 110, 108, 107, 105,
        104, 102, 101,  99,  98,  96,  95,  93,  92,  90,  89,  88,  86,  85,  83,  82,
         81,  79,  78,  76,  75,  74,  72,  71,  69,  68,  67,  65,  64,  63,  61,  60,
         59,  58,  56,  55,  54,  53,  51,  50,  49,  48,  46,  45,  44,  43,  42,  41,
         40,  38,  37,  36,  35,  34,  33,  32,  31,  30,  29,  28,  27,  26,  25,  24,
         23,  22,  21,  20,  20,  19,  18,  17,  16,  16,  15,  14,  13,  13,  12,  11,
         11,  10,   9,   9,   8,   7,   7,   6,   6,   5,   5,   4,   4,   4,   3,   3,
          2,   2,   2,   1,   1,   1,   1,   0,   0,   0,   0,   0,   0,   0,   0,   0,
          0,
    };
    uint8_t opa = s_home_reply_chrome_opa;
    if (!s_home_reply_chrome_vis || opa == 0u || stripe_y1 < 10 || stripe_y0 > 65) {
        return;
    }
    ensure_reply_glow_lut(s_theme_accent_hex);

    const int32_t cx = stripe_w / 2;
    const uint32_t audio_q8 = (uint32_t)s_home_reply_audio_q8;
    const int32_t target_rx = 112 + (int32_t)((42u * audio_q8) >> 8);
    const uint32_t breath_q8 = 214u + ((32u * audio_q8) >> 8);
    const uint32_t master_q8 = (breath_q8 * (uint32_t)opa) >> 8;
    const uint16_t *lut = s_reply_glow_lut;

    /* 1. 顶部弧形极光呼吸柔光晕：左右镜像半程循环 + 256 级预计算 RGB565 LUT，零通道乘法 */
    int32_t gy0 = (stripe_y0 > 10) ? stripe_y0 : 10;
    int32_t gy1 = (stripe_y1 < 65) ? stripe_y1 : 65;
    for (int32_t y = gy0; y <= gy1; ++y) {
        uint32_t vy = (uint32_t)k_glow_vy[y - 10];
        if (vy == 0u) {
            continue;
        }
        uint32_t row_gain = (vy * master_q8) >> 8;
        if (row_gain < 3u) {
            continue;
        }
        int32_t row_rx = (int32_t)k_glow_max_rx[y - 10];
        if (target_rx < row_rx) {
            row_rx = target_rx;
        }
        if (row_rx < 12) {
            continue;
        }
        if (row_rx > cx) {
            row_rx = cx;
        }
        uint16_t *row = stripe + (size_t)(y - stripe_y0) * (size_t)stripe_w;
        const uint32_t inv_rx_q16 = (256u << 16) / (uint32_t)row_rx;
        /* 中心点 dx = 0 */
        {
            uint16_t px0 = lut[row_gain];
            if (px0 != 0u) {
                uint16_t d = row[cx];
                row[cx] = (d == 0u) ? px0 : add_sat_rgb565_px(d, px0);
            }
        }
        uint32_t step_q16 = inv_rx_q16;
        for (int32_t dx = 1; dx <= row_rx; ++dx) {
            uint32_t step = step_q16 >> 16;
            step_q16 += inv_rx_q16;
            if (step >= 256u) {
                break;
            }
            uint32_t w_q8 = (row_gain * (uint32_t)k_hermite_q8[step]) >> 8;
            if (w_q8 < 3u) {
                break;
            }
            uint16_t px = lut[w_q8];
            if (px == 0u) {
                continue;
            }
            uint16_t dl = row[cx - dx];
            uint16_t dr = row[cx + dx];
            row[cx - dx] = (dl == 0u) ? px : add_sat_rgb565_px(dl, px);
            row[cx + dx] = (dr == 0u) ? px : add_sat_rgb565_px(dr, px);
        }
    }

    /* 2. 顶部真实分页指示点：仅多页（page_count > 1）时在柔光晕上方 y=22..28 精致显现，单页零假点 */
    uint8_t page_cnt = s_home_reply_page_count;
    if (page_cnt > 1u && stripe_y1 >= 22 && stripe_y0 <= 28) {
        if (page_cnt > 4u) page_cnt = 4u;
        uint8_t cur_pg = s_home_reply_page_idx;
        if (cur_pg >= page_cnt) cur_pg = (uint8_t)(page_cnt - 1u);
        const uint16_t col_act = rgb888_to_rgb565_le(0xF6F9FFu);
        const uint16_t col_dim = rgb888_to_rgb565_le(0x7D8A9Eu);
        const uint32_t act_x = ((uint32_t)col_act | ((uint32_t)col_act << 16)) & 0x07E0F81Fu;
        const uint32_t dim_x = ((uint32_t)col_dim | ((uint32_t)col_dim << 16)) & 0x07E0F81Fu;
        const int32_t gap = 7;
        int32_t total_w = 0;
        for (uint8_t i = 0u; i < page_cnt; ++i) {
            total_w += (i == cur_pg) ? 15 : 7;
            if (i + 1u < page_cnt) total_w += gap;
        }
        int32_t px = (stripe_w - total_w) / 2;
        int32_t ry0 = (stripe_y0 > 22) ? stripe_y0 : 22;
        int32_t ry1 = (stripe_y1 < 28) ? stripe_y1 : 28;
        for (uint8_t i = 0u; i < page_cnt; ++i) {
            bool is_cur = (i == cur_pg);
            int32_t dw = is_cur ? 15 : 7;
            uint16_t col = is_cur ? col_act : col_dim;
            uint32_t col_x = is_cur ? act_x : dim_x;
            for (int32_t y = ry0; y <= ry1; ++y) {
                int32_t ly = y - 22;
                int32_t trim = (ly == 0 || ly == 6) ? 2 : ((ly == 1 || ly == 5) ? 1 : 0);
                int32_t x0 = px + trim;
                int32_t x1 = px + dw - 1 - trim;
                if (x0 < 0) x0 = 0;
                if (x1 >= stripe_w) x1 = stripe_w - 1;
                uint16_t *row = stripe + (size_t)(y - stripe_y0) * (size_t)stripe_w;
                if (opa >= 250u && is_cur) {
                    for (int32_t x = x0; x <= x1; ++x) {
                        row[x] = col;
                    }
                } else {
                    uint8_t dot_opa = is_cur ? opa : (uint8_t)(((uint32_t)opa * 196u) >> 8);
                    for (int32_t x = x0; x <= x1; ++x) {
                        row[x] = mix_rgb565_swar(col_x, row[x], dot_opa);
                    }
                }
            }
            px += dw + gap;
        }
    }
}

/* 32 位双像素零乘法纯黑半透明渐隐（shift=2 为 75% 黑遮罩，shift=1 为 50% 黑遮罩） */
static void IRAM_ATTR darken_row_shift(uint16_t *row, int32_t w, uint32_t shift) {
    const uint16_t m16 = (shift == 2u) ? 0x39E7u : 0x7BEFu;
    const uint32_t m32 = (shift == 2u) ? 0x39E739E7u : 0x7BEF7BEFu;
    int32_t x = 0;
    if (x < w && (((uintptr_t)(row + x)) & 3u) != 0u) {
        uint16_t v = row[x];
        if (v != 0u) row[x] = (uint16_t)((v >> shift) & m16);
        x++;
    }
    for (; x + 4 <= w; x += 4) {
        uint32_t v0 = *(const uint32_t *)(row + x);
        uint32_t v1 = *(const uint32_t *)(row + x + 2);
        if (v0 != 0u) *(uint32_t *)(row + x) = (v0 >> shift) & m32;
        if (v1 != 0u) *(uint32_t *)(row + x + 2) = (v1 >> shift) & m32;
    }
    for (; x + 2 <= w; x += 2) {
        uint32_t v0 = *(const uint32_t *)(row + x);
        if (v0 != 0u) *(uint32_t *)(row + x) = (v0 >> shift) & m32;
    }
    if (x < w) {
        uint16_t v = row[x];
        if (v != 0u) row[x] = (uint16_t)((v >> shift) & m16);
    }
}

/* 逐行 256 级平滑亮度保留压暗（keep_q8 ∈ [0..256]，0=纯黑，256=原色，彻底消除 2 档硬切断层） */
static void IRAM_ATTR darken_row_scale_q8(uint16_t *row, int32_t w, uint32_t keep_q8) {
    if (keep_q8 >= 255u) {
        return;
    }
    if (keep_q8 == 0u) {
        memset(row, 0, (size_t)w * sizeof(uint16_t));
        return;
    }
    for (int32_t x = 0; x < w; ++x) {
        uint16_t v = row[x];
        if (v == 0u) {
            continue;
        }
        uint32_t r = ((uint32_t)(v >> 11) * keep_q8) >> 8;
        uint32_t g = (((uint32_t)(v >> 5) & 0x3Fu) * keep_q8) >> 8;
        uint32_t b = (((uint32_t)v & 0x1Fu) * keep_q8) >> 8;
        row[x] = (uint16_t)((r << 11) | (g << 5) | b);
    }
}

/* 离屏渲染单个 Tile（支持可选叠画顶层灵动岛胶囊）至 16B 对齐 PSRAM RGB565 缓冲 */
bool botbod_disp_snapshot_tile(lv_obj_t *tile, uint16_t *dst_rgb565,
                               int32_t w, int32_t h, lv_obj_t *extra_overlay) {
    if (!tile || !dst_rgb565 || w <= 0 || h <= 0 || !s_lv_disp) {
        return false;
    }
    wait_compositor_dma_idle();

    lv_display_enable_invalidation(s_lv_disp, false);
    lv_obj_update_layout(tile);

    lv_area_t tile_area;
    lv_obj_get_coords(tile, &tile_area);

    size_t buf_bytes = (size_t)w * (size_t)h * sizeof(uint16_t);
    memset(dst_rgb565, 0, buf_bytes);

    lv_draw_buf_t draw_buf;
    lv_draw_buf_init(&draw_buf, (uint32_t)w, (uint32_t)h, LV_COLOR_FORMAT_RGB565,
                     (uint32_t)w * 2u, dst_rgb565, (uint32_t)buf_bytes);

    lv_layer_t layer;
    lv_layer_init(&layer);
    layer.draw_buf = &draw_buf;
    layer.buf_area.x1 = tile_area.x1;
    layer.buf_area.y1 = tile_area.y1;
    layer.buf_area.x2 = tile_area.x1 + w - 1;
    layer.buf_area.y2 = tile_area.y1 + h - 1;
    layer.color_format = LV_COLOR_FORMAT_RGB565;
    layer._clip_area = layer.buf_area;
    layer.phy_clip_area = layer.buf_area;

    lv_display_t *disp_old = lv_refr_get_disp_refreshing();
    lv_layer_t *layer_old = s_lv_disp->layer_head;
    s_lv_disp->layer_head = &layer;
    lv_refr_set_disp_refreshing(s_lv_disp);

    lv_obj_redraw(&layer, tile);
    layer.all_tasks_added = true;
    while (layer.draw_task_head) {
        lv_draw_dispatch_wait_for_request();
        lv_draw_dispatch();
    }

    if (extra_overlay && !lv_obj_has_flag(extra_overlay, LV_OBJ_FLAG_HIDDEN)) {
        lv_obj_update_layout(extra_overlay);
        lv_layer_init(&layer);
        layer.draw_buf = &draw_buf;
        layer.buf_area.x1 = 0;
        layer.buf_area.y1 = 0;
        layer.buf_area.x2 = w - 1;
        layer.buf_area.y2 = h - 1;
        layer.color_format = LV_COLOR_FORMAT_RGB565;
        layer._clip_area = layer.buf_area;
        layer.phy_clip_area = layer.buf_area;
        s_lv_disp->layer_head = &layer;
        lv_obj_redraw(&layer, extra_overlay);
        layer.all_tasks_added = true;
        while (layer.draw_task_head) {
            lv_draw_dispatch_wait_for_request();
            lv_draw_dispatch();
        }
    }

    s_lv_disp->layer_head = layer_old;
    lv_refr_set_disp_refreshing(disp_old);
    lv_display_enable_invalidation(s_lv_disp, true);
    return true;
}

/* 离屏渲染单个小控件（灵动岛状态胶囊 / 纯黑底字幕文字层）至 PSRAM RGB565 缓存 */
bool botbod_disp_snapshot_obj(lv_obj_t *obj, uint16_t *dst_rgb565,
                              int32_t max_w, int32_t max_h,
                              int32_t *out_x, int32_t *out_y,
                              int32_t *out_w, int32_t *out_h) {
    if (!obj || !dst_rgb565 || max_w <= 0 || max_h <= 0 || !s_lv_disp ||
        lv_obj_has_flag(obj, LV_OBJ_FLAG_HIDDEN)) {
        return false;
    }
    wait_compositor_dma_idle();

    lv_display_enable_invalidation(s_lv_disp, false);
    lv_obj_update_layout(obj);

    lv_area_t ca;
    lv_obj_get_coords(obj, &ca);
    int32_t w = ca.x2 - ca.x1 + 1;
    int32_t h = ca.y2 - ca.y1 + 1;
    if (w <= 0 || h <= 0 || w > max_w || h > max_h) {
        lv_display_enable_invalidation(s_lv_disp, true);
        return false;
    }

    size_t buf_bytes = (size_t)w * (size_t)h * sizeof(uint16_t);
    memset(dst_rgb565, 0, buf_bytes);

    lv_draw_buf_t draw_buf;
    lv_draw_buf_init(&draw_buf, (uint32_t)w, (uint32_t)h, LV_COLOR_FORMAT_RGB565,
                     (uint32_t)w * 2u, dst_rgb565, (uint32_t)buf_bytes);

    lv_layer_t layer;
    lv_layer_init(&layer);
    layer.draw_buf = &draw_buf;
    layer.buf_area = ca;
    layer.color_format = LV_COLOR_FORMAT_RGB565;
    layer._clip_area = ca;
    layer.phy_clip_area = ca;

    lv_display_t *disp_old = lv_refr_get_disp_refreshing();
    lv_layer_t *layer_old = s_lv_disp->layer_head;
    s_lv_disp->layer_head = &layer;
    lv_refr_set_disp_refreshing(s_lv_disp);

    lv_obj_redraw(&layer, obj);
    layer.all_tasks_added = true;
    while (layer.draw_task_head) {
        lv_draw_dispatch_wait_for_request();
        lv_draw_dispatch();
    }

    s_lv_disp->layer_head = layer_old;
    lv_refr_set_disp_refreshing(disp_old);
    lv_display_enable_invalidation(s_lv_disp, true);

    if (dst_rgb565 == s_sub_sparse_src) {
        s_sub_sparse_valid = false;
    }
    if (out_x) *out_x = ca.x1;
    if (out_y) *out_y = ca.y1;
    if (out_w) *out_w = w;
    if (out_h) *out_h = h;
    return true;
}

/* 离屏将整个垂直滚动列表全部子项铺平渲染至 PSRAM 长卷 RGB565 缓冲 */
bool botbod_disp_snapshot_list_scroll(lv_obj_t *list, uint16_t *dst_rgb565,
                                      int32_t w, int32_t max_h, int32_t *out_content_h) {
    if (!list || !dst_rgb565 || w <= 0 || max_h <= 0 || !s_lv_disp) {
        return false;
    }
    wait_compositor_dma_idle();

    lv_display_enable_invalidation(s_lv_disp, false);
    lv_obj_update_layout(list);

    lv_area_t list_area;
    lv_obj_get_coords(list, &list_area);
    int32_t cur_sy = lv_obj_get_scroll_y(list);
    int32_t pad_bottom = lv_obj_get_style_pad_bottom(list, LV_PART_MAIN);
    int32_t origin_y = list_area.y1 - cur_sy;

    int32_t max_y2 = origin_y + (int32_t)s_ver_res;
    uint32_t child_cnt = lv_obj_get_child_count(list);
    for (uint32_t i = 0; i < child_cnt; ++i) {
        lv_obj_t *ch = lv_obj_get_child(list, (int32_t)i);
        if (!ch || lv_obj_has_flag(ch, LV_OBJ_FLAG_HIDDEN)) continue;
        lv_area_t ca;
        lv_obj_get_coords(ch, &ca);
        if (ca.y2 + pad_bottom + 2 > max_y2) {
            max_y2 = ca.y2 + pad_bottom + 2;
        }
    }
    int32_t content_h = max_y2 - origin_y + 1;
    if (content_h < (int32_t)s_ver_res) content_h = (int32_t)s_ver_res;
    content_h = (content_h + 1) & ~1;
    if (content_h > max_h) {
        /* 超长列表（如智能体数量极多）绝不截断涂黑底部按钮，优雅回退常规 LVGL 滚动渲染 */
        lv_display_enable_invalidation(s_lv_disp, true);
        return false;
    }

    size_t buf_bytes = (size_t)w * (size_t)content_h * sizeof(uint16_t);
    memset(dst_rgb565, 0, buf_bytes);

    lv_draw_buf_t draw_buf;
    lv_draw_buf_init(&draw_buf, (uint32_t)w, (uint32_t)content_h, LV_COLOR_FORMAT_RGB565,
                     (uint32_t)w * 2u, dst_rgb565, (uint32_t)buf_bytes);

    lv_layer_t layer;
    lv_layer_init(&layer);
    layer.draw_buf = &draw_buf;
    layer.buf_area.x1 = list_area.x1;
    layer.buf_area.y1 = origin_y;
    layer.buf_area.x2 = list_area.x1 + w - 1;
    layer.buf_area.y2 = origin_y + content_h - 1;
    layer.color_format = LV_COLOR_FORMAT_RGB565;
    layer._clip_area = layer.buf_area;
    layer.phy_clip_area = layer.buf_area;

    lv_display_t *disp_old = lv_refr_get_disp_refreshing();
    lv_layer_t *layer_old = s_lv_disp->layer_head;
    s_lv_disp->layer_head = &layer;
    lv_refr_set_disp_refreshing(s_lv_disp);

    for (uint32_t i = 0; i < child_cnt; ++i) {
        lv_obj_t *ch = lv_obj_get_child(list, (int32_t)i);
        if (!ch || lv_obj_has_flag(ch, LV_OBJ_FLAG_HIDDEN)) continue;
        lv_obj_redraw(&layer, ch);
    }
    layer.all_tasks_added = true;
    while (layer.draw_task_head) {
        lv_draw_dispatch_wait_for_request();
        lv_draw_dispatch();
    }

    s_lv_disp->layer_head = layer_old;
    lv_refr_set_disp_refreshing(disp_old);
    lv_display_enable_invalidation(s_lv_disp, true);

    if (out_content_h) {
        *out_content_h = content_h;
    }
    return true;
}

/* 合成器统一帧结束记账与 TE 呈现统计 */
static void finish_compositor_frame(uint32_t pure_render_us, bool notify_avatar_worker) {
    wait_compositor_dma_idle();
    s_compositor_dma_mode = false;

    int64_t frame_done_us = esp_timer_get_time();
    int64_t blank_ts = 0;
    uint32_t seq = 0, period_us = 0, blank_us = 0;
    te_read_snapshot(&blank_ts, &seq, &period_us, &blank_us);
    botbod_perf_set_te_metrics(period_us, blank_us, s_te.edge_count);

    if (s_fctx.actual_bytes > 0u) {
        portENTER_CRITICAL(&s_perf_mux);
        uint32_t n = s_fctx.cur_stripe_cnt;
        if (n > BOTBOD_DISP_MAX_TRACE_STRIPES) n = BOTBOD_DISP_MAX_TRACE_STRIPES;
        if (s_last_stripes && n > 0u) {
            memcpy(s_last_stripes, s_fctx.cur_stripes, n * sizeof(botbod_stripe_trace_t));
        }
        s_last_stripe_cnt = n;
        s_last_frame_fast60 = s_fctx.fast_60hz;
        portEXIT_CRITICAL(&s_perf_mux);

        botbod_perf_record_frame(pure_render_us, s_fctx.swap_us,
                                 s_fctx.te_wait_us, s_fctx.tx_us,
                                 s_fctx.actual_bytes, s_fctx.fast_60hz,
                                 s_fctx.tear_risk);

        int64_t present_ts = frame_done_us;
        if (s_te.enabled && s_fctx.frame_te_base_us > 0 && period_us >= 10000u) {
            if (s_fctx.fast_60hz) {
                present_ts = s_fctx.frame_te_base_us;
            } else {
                int64_t elapsed = frame_done_us - s_fctx.frame_te_base_us;
                int64_t cycles = (elapsed > 0) ? (elapsed / (int64_t)period_us + 1LL) : 1LL;
                present_ts = s_fctx.frame_te_base_us + cycles * (int64_t)period_us;
            }
        }
        record_present_ts(present_ts);
        if (s_lv_disp && s_fctx.frame_te_base_us > 0 &&
            (frame_done_us - s_fctx.frame_te_base_us) >= 4000LL) {
            lv_timer_t *rt = lv_display_get_refr_timer(s_lv_disp);
            if (rt) {
                lv_timer_ready(rt);
            }
        }
    }
    s_fctx.active = false;
    if (notify_avatar_worker) {
        botbod_avatar_on_display_frame_done();
    }
}

/* r=20 胶囊、r=12 字幕、r=26 弹窗、r=28 冰白回复卡与 r=34 模态卡片精确几何内缩查表 */
static const uint8_t k_pill_r20_trim[20] = {
    16, 13, 11, 9, 8, 7, 6, 5, 4, 3, 3, 2, 2, 2, 1, 1, 1, 1, 1, 1,
};
static const uint8_t k_sub_r12_trim[12] = {
    9, 7, 5, 4, 3, 2, 2, 1, 1, 1, 1, 1,
};
static const uint8_t k_modal_r26_trim[26] = {
    21, 18, 15, 13, 12, 11, 9, 8, 7, 6, 6, 5, 4,
    4,  3,  3,  2,  2,  2,  1, 1, 1, 1, 1, 1, 1,
};
static const uint8_t k_card_r28_trim[28] = {
    23, 19, 17, 15, 13, 12, 11, 9, 8, 7, 7, 6, 5, 5,
    4,  3,  3,  3,  2,  2,  2,  1, 1, 1, 1, 1, 1, 1,
};
static const uint8_t k_modal_r34_trim[34] = {
    29, 25, 22, 19, 18, 16, 15, 13, 12, 11, 10, 9, 8, 7, 7, 6, 5,
    5,  4,  4,  3,  3,  3,  2,  2,  2,  1,  1,  1, 1, 1, 1, 1, 1,
};

/* 1 行全零只读边界行 + 466P 圆屏可视弦宽静态查表（全部驻留 Flash .rodata，0 B 内部 DRAM 占用）
 * 以及 2 行 16B 对齐内部 SRAM PIE 滚转行缓冲（1,920 B，支撑 128 位硬件 8 像素并发 32 级混色） */
static const uint16_t __attribute__((aligned(16))) s_zero_row[BOTBOD_DISP_HOR_RES] = {0};
static uint16_t __attribute__((aligned(16))) s_pie_row[2][480];
static const uint8_t k_circle_xpad[BOTBOD_DISP_VER_RES] = {
    200, 200, 192, 188, 180, 176, 172, 168, 164, 160, 156, 152, 152, 148, 144, 140,
    140, 136, 136, 132, 128, 128, 124, 124, 120, 120, 116, 116, 112, 112, 108, 108,
    108, 104, 104, 100, 100, 100,  96,  96,  92,  92,  92,  88,  88,  88,  84,  84,
     84,  80,  80,  80,  76,  76,  76,  72,  72,  72,  72,  68,  68,  68,  64,  64,
     64,  64,  60,  60,  60,  60,  56,  56,  56,  56,  52,  52,  52,  52,  52,  48,
     48,  48,  48,  44,  44,  44,  44,  44,  40,  40,  40,  40,  40,  36,  36,  36,
     36,  36,  36,  32,  32,  32,  32,  32,  28,  28,  28,  28,  28,  28,  28,  24,
     24,  24,  24,  24,  24,  20,  20,  20,  20,  20,  20,  20,  20,  16,  16,  16,
     16,  16,  16,  16,  16,  12,  12,  12,  12,  12,  12,  12,  12,   8,   8,   8,
      8,   8,   8,   8,   8,   8,   8,   4,   4,   4,   4,   4,   4,   4,   4,   4,
      4,   4,   4,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,
      0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,
      0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,
      0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,
      0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,
      0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,
      0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,
      0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,
      0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,
      4,   4,   4,   4,   4,   4,   4,   4,   4,   4,   4,   4,   8,   8,   8,   8,
      8,   8,   8,   8,   8,   8,  12,  12,  12,  12,  12,  12,  12,  12,  16,  16,
     16,  16,  16,  16,  16,  16,  20,  20,  20,  20,  20,  20,  20,  20,  24,  24,
     24,  24,  24,  24,  28,  28,  28,  28,  28,  28,  28,  32,  32,  32,  32,  32,
     36,  36,  36,  36,  36,  36,  40,  40,  40,  40,  40,  44,  44,  44,  44,  44,
     48,  48,  48,  48,  52,  52,  52,  52,  52,  56,  56,  56,  56,  60,  60,  60,
     60,  64,  64,  64,  64,  68,  68,  68,  72,  72,  72,  72,  76,  76,  76,  80,
     80,  80,  84,  84,  84,  88,  88,  88,  92,  92,  92,  96,  96, 100, 100, 100,
    104, 104, 108, 108, 108, 112, 112, 116, 116, 120, 120, 124, 124, 128, 128, 132,
    136, 136, 140, 140, 144, 148, 152, 152, 156, 160, 164, 168, 172, 176, 180, 188,
    192, 200,
};

/* 横滑与列表滚动期间可选叠画的顶层 Toast / 语音胶囊位图参数（确保顶着 Toast 交互依然全程 60 FPS） */
static const uint16_t *s_comp_ov_pill_buf = NULL;
static int32_t s_comp_ov_pill_x = 0;
static int32_t s_comp_ov_pill_y = 0;
static int32_t s_comp_ov_pill_w = 0;
static int32_t s_comp_ov_pill_h = 0;

void botbod_disp_set_comp_pill_overlay(const uint16_t *pill_buf,
                                       int32_t pill_x, int32_t pill_y,
                                       int32_t pill_w, int32_t pill_h) {
    s_comp_ov_pill_buf = pill_buf;
    s_comp_ov_pill_x = pill_x;
    s_comp_ov_pill_y = pill_y;
    s_comp_ov_pill_w = pill_w;
    s_comp_ov_pill_h = pill_h;
}

/* 主页右上角贴弧磨砂声波双胶囊（ARGB8888 局部缓冲 + 行紧凑非透明跨度 + 全局透明度，零文字语音指示） */
static const uint32_t *s_home_arc_buf = NULL;
static const uint8_t *s_home_arc_row_x0 = NULL;
static const uint8_t *s_home_arc_row_x1 = NULL;
static int32_t s_home_arc_x = 0;
static int32_t s_home_arc_y = 0;
static int32_t s_home_arc_w = 0;
static int32_t s_home_arc_h = 0;
static uint8_t s_home_arc_opa = 0u;

void botbod_disp_set_home_voice_arc(const uint32_t *argb8888,
                                    int32_t x, int32_t y,
                                    int32_t w, int32_t h,
                                    uint8_t opa,
                                    const uint8_t *row_x0,
                                    const uint8_t *row_x1) {
    s_home_arc_buf = argb8888;
    s_home_arc_x = x;
    s_home_arc_y = y;
    s_home_arc_w = w;
    s_home_arc_h = h;
    s_home_arc_opa = opa;
    s_home_arc_row_x0 = row_x0;
    s_home_arc_row_x1 = row_x1;
}

/* 内部 SRAM 单行突发拉取缓冲（672 B，0 栈占用），消除声波叠加逐像素 PSRAM 零散读延迟 */
static DRAM_ATTR uint32_t s_arc_row_tmp[168] __attribute__((aligned(16)));

static inline void IRAM_ATTR overlay_voice_arc_row_fast(uint16_t *drow, int32_t w, int32_t sy,
                                                        const uint32_t *arc_buf,
                                                        int32_t arc_x, int32_t arc_y,
                                                        int32_t arc_w, int32_t arc_h,
                                                        uint8_t opa,
                                                        const uint8_t *row_x0,
                                                        const uint8_t *row_x1) {
    if (!arc_buf || arc_w <= 0 || arc_h <= 0 || opa == 0u || sy < arc_y || sy >= arc_y + arc_h) {
        return;
    }
    int32_t ry = sy - arc_y;
    int32_t lx0 = 0;
    int32_t lx1 = arc_w;
    if (row_x0 && row_x1) {
        lx0 = (int32_t)row_x0[ry];
        lx1 = (int32_t)row_x1[ry];
        if (lx0 >= lx1) {
            return;
        }
        if (lx1 > arc_w) {
            lx1 = arc_w;
        }
    }
    int32_t x_start = arc_x + lx0;
    int32_t x_end = arc_x + lx1;
    if (x_start < 0) {
        lx0 -= x_start;
        x_start = 0;
    }
    if (x_end > w) {
        x_end = w;
    }
    if (x_end <= x_start) {
        return;
    }
    /* 紧凑跨度一次性突发拉入内部 SRAM，实心主体命中 sa==255 零混合直写快路径（每条带耗时 < 150 us） */
    const uint32_t *psram_src = arc_buf + (size_t)ry * (size_t)arc_w + (size_t)lx0;
    uint16_t *dptr = drow + x_start;
    int32_t count = x_end - x_start;
    const uint32_t *sptr = psram_src;
    if (count <= (int32_t)(sizeof(s_arc_row_tmp) / sizeof(s_arc_row_tmp[0]))) {
        pie_copy_bytes_fast((uint8_t *)s_arc_row_tmp, (const uint8_t *)psram_src,
                            (size_t)count * sizeof(uint32_t));
        sptr = s_arc_row_tmp;
    }
    const uint32_t g_opa = (uint32_t)opa;
    const bool full_opa = (g_opa >= 255u);

    if (full_opa) {
        for (int32_t i = 0; i < count; ++i) {
            uint32_t px = sptr[i];
            uint32_t sa = px >> 24;
            if (sa == 0u) {
                continue;
            }
            uint32_t src565 = ((px >> 8) & 0xF800u) | ((px >> 5) & 0x07E0u) | ((px >> 3) & 0x001Fu);
            if (sa == 255u) {
                dptr[i] = (uint16_t)src565;
                continue;
            }
            uint32_t w32 = (sa + 4u) >> 3;
            if (w32 == 0u) {
                continue;
            }
            if (w32 >= 32u) {
                dptr[i] = (uint16_t)src565;
                continue;
            }
            uint32_t bg = (uint32_t)dptr[i];
            uint32_t sx = (src565 | (src565 << 16)) & 0x07E0F81Fu;
            uint32_t dx = (bg | (bg << 16)) & 0x07E0F81Fu;
            uint32_t res = ((dx * (32u - w32) + sx * w32) >> 5) & 0x07E0F81Fu;
            dptr[i] = (uint16_t)(res | (res >> 16));
        }
        return;
    }

    /* 淡入/淡出阶段采用无分支 SWAR 5-bit 三通道并发混色，比逐通道拆包快 2 倍以上，压低过渡期峰值 */
    for (int32_t i = 0; i < count; ++i) {
        uint32_t px = sptr[i];
        uint32_t sa = px >> 24;
        if (sa == 0u) {
            continue;
        }
        uint32_t w32 = (sa * g_opa + 1024u) >> 11;
        if (w32 == 0u) {
            continue;
        }
        uint32_t src565 = ((px >> 8) & 0xF800u) | ((px >> 5) & 0x07E0u) | ((px >> 3) & 0x001Fu);
        if (w32 >= 32u) {
            dptr[i] = (uint16_t)src565;
            continue;
        }
        uint32_t bg = (uint32_t)dptr[i];
        uint32_t sx = (src565 | (src565 << 16)) & 0x07E0F81Fu;
        uint32_t dx = (bg | (bg << 16)) & 0x07E0F81Fu;
        uint32_t res = ((dx * (32u - w32) + sx * w32) >> 5) & 0x07E0F81Fu;
        dptr[i] = (uint16_t)(res | (res >> 16));
    }
}

static inline void IRAM_ATTR overlay_pill_row_fast(uint16_t *drow, int32_t stripe_x0, int32_t stripe_w,
                                                   int32_t sy,
                                                   const uint16_t *pill_buf, int32_t pill_x, int32_t pill_y,
                                                   int32_t pill_w, int32_t pill_h) {
    if (!pill_buf || pill_w <= 0 || pill_h <= 0 || sy < pill_y || sy >= pill_y + pill_h) {
        return;
    }
    int32_t py = sy - pill_y;
    int32_t trim = 0;
    if (py < 20) {
        trim = k_pill_r20_trim[py];
    } else if (pill_h - 1 - py < 20) {
        trim = k_pill_r20_trim[pill_h - 1 - py];
    }
    int32_t x_start = pill_x + trim;
    int32_t x_end = pill_x + pill_w - trim;
    if (x_start < stripe_x0) x_start = stripe_x0;
    if (x_end > stripe_x0 + stripe_w) x_end = stripe_x0 + stripe_w;
    if (x_end <= x_start) {
        return;
    }
    const uint16_t *prow = pill_buf + (size_t)py * (size_t)pill_w;
    if (trim > 0) {
        while (x_start < x_end && prow[x_start - pill_x] == 0u) {
            x_start++;
        }
        while (x_end > x_start && prow[x_end - 1 - pill_x] == 0u) {
            x_end--;
        }
    }
    if (x_end > x_start) {
        const uint8_t *psrc = (const uint8_t *)(prow + (size_t)(x_start - pill_x));
        pie_copy_bytes_fast((uint8_t *)(drow + (x_start - stripe_x0)), psrc,
                            (size_t)(x_end - x_start) * sizeof(uint16_t));
    }
}

#if CONFIG_IDF_TARGET_ESP32S3
static inline void IRAM_ATTR load_pie_row_span(uint16_t *dst16_aligned,
                                               const uint16_t *avatar_buf,
                                               int32_t src_y, int32_t x0, int32_t span,
                                               int32_t w, int32_t h) {
    if (src_y < 0 || src_y >= h) {
        memset(dst16_aligned, 0, (size_t)span * sizeof(uint16_t));
    } else {
        const uint8_t *srow = (const uint8_t *)(avatar_buf + (size_t)src_y * (size_t)w + (size_t)x0);
        pie_copy_bytes_fast((uint8_t *)dst16_aligned, srow, (size_t)span * sizeof(uint16_t));
    }
}
#endif

/* 32 位双像素零乘法、零借位/溢出、纯白无损恒等的 RGB565 精确二分加权原语：
 * - AVG2_CEIL: ((x | y) - (((x ^ y) & 0xF7DEF7DEu) >> 1))（双像素 4 条单周期指令，精确向上舍入）
 * - HALF2:     ((x >> 1) & 0x7BEF7BEFu)（双像素 2 条指令，配合预计算实现每步仅 3 条指令迭代） */
#define BOTBOD_AVG2_CEIL(x, y) (((x) | (y)) - ((((x) ^ (y)) & 0xF7DEF7DEu) >> 1))
#define BOTBOD_HALF2(x)        (((x) >> 1) & 0x7BEF7BEFu)

static inline uint32_t blend2_d3(uint32_t a, uint32_t b, uint32_t m3) {
    uint32_t ah = BOTBOD_HALF2(a);
    uint32_t dh = ah ^ BOTBOD_HALF2(b);
    uint32_t r = BOTBOD_AVG2_CEIL(a, b);
    r = BOTBOD_HALF2(r) + (ah ^ (dh & m3));
    return BOTBOD_AVG2_CEIL(r, a);
}

static inline uint32_t blend2_d4(uint32_t a, uint32_t b, uint32_t m2, uint32_t m3) {
    uint32_t ah = BOTBOD_HALF2(a);
    uint32_t dh = ah ^ BOTBOD_HALF2(b);
    uint32_t r = BOTBOD_AVG2_CEIL(a, b);
    r = BOTBOD_HALF2(r) + (ah ^ (dh & m2));
    r = BOTBOD_HALF2(r) + (ah ^ (dh & m3));
    return BOTBOD_AVG2_CEIL(r, a);
}

static inline uint32_t blend2_d5(uint32_t a, uint32_t b, uint32_t m1, uint32_t m2, uint32_t m3) {
    uint32_t ah = BOTBOD_HALF2(a);
    uint32_t dh = ah ^ BOTBOD_HALF2(b);
    uint32_t r = BOTBOD_AVG2_CEIL(a, b);
    r = BOTBOD_HALF2(r) + (ah ^ (dh & m1));
    r = BOTBOD_HALF2(r) + (ah ^ (dh & m2));
    r = BOTBOD_HALF2(r) + (ah ^ (dh & m3));
    return BOTBOD_AVG2_CEIL(r, a);
}

/* 满精度 32 级（w32 = 1..31）零乘法双像素 SWAR 亚像素垂直线性加权（ESP32-S3 常态由 PIE 接管，留驻 Flash 释放 3.7 KB 内部 DMA 堆） */
static __attribute__((optimize("O3"))) void
blend_rows_rgb565_w32_span(uint16_t *__restrict dst,
                           const uint16_t *__restrict row_a,
                           const uint16_t *__restrict row_b,
                           int32_t x0, int32_t x1, uint32_t w32) {
    if (w32 > 16u) {
        const uint16_t *__restrict tmp = row_a;
        row_a = row_b;
        row_b = tmp;
        w32 = 32u - w32;
    }
    int32_t x = x0;
    const bool aligned4 = ((((uintptr_t)(dst + x) | (uintptr_t)(row_a + x) | (uintptr_t)(row_b + x)) & 3u) == 0u);

    if (w32 == 16u) {
        if (aligned4) {
            for (; x + 8 <= x1; x += 8) {
                uint32_t a0 = *(const uint32_t *)(row_a + x);
                uint32_t b0 = *(const uint32_t *)(row_b + x);
                uint32_t a1 = *(const uint32_t *)(row_a + x + 2);
                uint32_t b1 = *(const uint32_t *)(row_b + x + 2);
                uint32_t a2 = *(const uint32_t *)(row_a + x + 4);
                uint32_t b2 = *(const uint32_t *)(row_b + x + 4);
                uint32_t a3 = *(const uint32_t *)(row_a + x + 6);
                uint32_t b3 = *(const uint32_t *)(row_b + x + 6);
                *(uint32_t *)(dst + x) = BOTBOD_AVG2_CEIL(a0, b0);
                *(uint32_t *)(dst + x + 2) = BOTBOD_AVG2_CEIL(a1, b1);
                *(uint32_t *)(dst + x + 4) = BOTBOD_AVG2_CEIL(a2, b2);
                *(uint32_t *)(dst + x + 6) = BOTBOD_AVG2_CEIL(a3, b3);
            }
            for (; x + 2 <= x1; x += 2) {
                *(uint32_t *)(dst + x) = BOTBOD_AVG2_CEIL(*(const uint32_t *)(row_a + x),
                                                          *(const uint32_t *)(row_b + x));
            }
        }
        for (; x < x1; ++x) {
            dst[x] = (uint16_t)BOTBOD_AVG2_CEIL((uint32_t)row_a[x], (uint32_t)row_b[x]);
        }
        return;
    }

    if (w32 == 8u) {
        if (aligned4) {
            for (; x + 8 <= x1; x += 8) {
                uint32_t a0 = *(const uint32_t *)(row_a + x);
                uint32_t b0 = *(const uint32_t *)(row_b + x);
                uint32_t a1 = *(const uint32_t *)(row_a + x + 2);
                uint32_t b1 = *(const uint32_t *)(row_b + x + 2);
                uint32_t a2 = *(const uint32_t *)(row_a + x + 4);
                uint32_t b2 = *(const uint32_t *)(row_b + x + 4);
                uint32_t a3 = *(const uint32_t *)(row_a + x + 6);
                uint32_t b3 = *(const uint32_t *)(row_b + x + 6);
                *(uint32_t *)(dst + x) = BOTBOD_AVG2_CEIL(BOTBOD_AVG2_CEIL(a0, b0), a0);
                *(uint32_t *)(dst + x + 2) = BOTBOD_AVG2_CEIL(BOTBOD_AVG2_CEIL(a1, b1), a1);
                *(uint32_t *)(dst + x + 4) = BOTBOD_AVG2_CEIL(BOTBOD_AVG2_CEIL(a2, b2), a2);
                *(uint32_t *)(dst + x + 6) = BOTBOD_AVG2_CEIL(BOTBOD_AVG2_CEIL(a3, b3), a3);
            }
            for (; x + 2 <= x1; x += 2) {
                uint32_t a0 = *(const uint32_t *)(row_a + x);
                uint32_t b0 = *(const uint32_t *)(row_b + x);
                *(uint32_t *)(dst + x) = BOTBOD_AVG2_CEIL(BOTBOD_AVG2_CEIL(a0, b0), a0);
            }
        }
        for (; x < x1; ++x) {
            uint32_t a0 = (uint32_t)row_a[x];
            uint32_t b0 = (uint32_t)row_b[x];
            dst[x] = (uint16_t)BOTBOD_AVG2_CEIL(BOTBOD_AVG2_CEIL(a0, b0), a0);
        }
        return;
    }

    if ((w32 & 7u) == 4u) {
        const uint32_t m3 = (w32 & 8u) ? 0xFFFFFFFFu : 0u;
        if (aligned4) {
            for (; x + 8 <= x1; x += 8) {
                *(uint32_t *)(dst + x) = blend2_d3(*(const uint32_t *)(row_a + x), *(const uint32_t *)(row_b + x), m3);
                *(uint32_t *)(dst + x + 2) = blend2_d3(*(const uint32_t *)(row_a + x + 2), *(const uint32_t *)(row_b + x + 2), m3);
                *(uint32_t *)(dst + x + 4) = blend2_d3(*(const uint32_t *)(row_a + x + 4), *(const uint32_t *)(row_b + x + 4), m3);
                *(uint32_t *)(dst + x + 6) = blend2_d3(*(const uint32_t *)(row_a + x + 6), *(const uint32_t *)(row_b + x + 6), m3);
            }
            for (; x + 2 <= x1; x += 2) {
                *(uint32_t *)(dst + x) = blend2_d3(*(const uint32_t *)(row_a + x), *(const uint32_t *)(row_b + x), m3);
            }
        }
        for (; x < x1; ++x) {
            dst[x] = (uint16_t)blend2_d3((uint32_t)row_a[x], (uint32_t)row_b[x], m3 & 0xFFFFu);
        }
        return;
    }

    if ((w32 & 3u) == 2u) {
        const uint32_t m2 = (w32 & 4u) ? 0xFFFFFFFFu : 0u;
        const uint32_t m3 = (w32 & 8u) ? 0xFFFFFFFFu : 0u;
        if (aligned4) {
            for (; x + 8 <= x1; x += 8) {
                *(uint32_t *)(dst + x) = blend2_d4(*(const uint32_t *)(row_a + x), *(const uint32_t *)(row_b + x), m2, m3);
                *(uint32_t *)(dst + x + 2) = blend2_d4(*(const uint32_t *)(row_a + x + 2), *(const uint32_t *)(row_b + x + 2), m2, m3);
                *(uint32_t *)(dst + x + 4) = blend2_d4(*(const uint32_t *)(row_a + x + 4), *(const uint32_t *)(row_b + x + 4), m2, m3);
                *(uint32_t *)(dst + x + 6) = blend2_d4(*(const uint32_t *)(row_a + x + 6), *(const uint32_t *)(row_b + x + 6), m2, m3);
            }
            for (; x + 2 <= x1; x += 2) {
                *(uint32_t *)(dst + x) = blend2_d4(*(const uint32_t *)(row_a + x), *(const uint32_t *)(row_b + x), m2, m3);
            }
        }
        for (; x < x1; ++x) {
            dst[x] = (uint16_t)blend2_d4((uint32_t)row_a[x], (uint32_t)row_b[x], m2 & 0xFFFFu, m3 & 0xFFFFu);
        }
        return;
    }

    const uint32_t m1 = (w32 & 2u) ? 0xFFFFFFFFu : 0u;
    const uint32_t m2 = (w32 & 4u) ? 0xFFFFFFFFu : 0u;
    const uint32_t m3 = (w32 & 8u) ? 0xFFFFFFFFu : 0u;
    if (aligned4) {
        for (; x + 8 <= x1; x += 8) {
            *(uint32_t *)(dst + x) = blend2_d5(*(const uint32_t *)(row_a + x), *(const uint32_t *)(row_b + x), m1, m2, m3);
            *(uint32_t *)(dst + x + 2) = blend2_d5(*(const uint32_t *)(row_a + x + 2), *(const uint32_t *)(row_b + x + 2), m1, m2, m3);
            *(uint32_t *)(dst + x + 4) = blend2_d5(*(const uint32_t *)(row_a + x + 4), *(const uint32_t *)(row_b + x + 4), m1, m2, m3);
            *(uint32_t *)(dst + x + 6) = blend2_d5(*(const uint32_t *)(row_a + x + 6), *(const uint32_t *)(row_b + x + 6), m1, m2, m3);
        }
        for (; x + 2 <= x1; x += 2) {
            *(uint32_t *)(dst + x) = blend2_d5(*(const uint32_t *)(row_a + x), *(const uint32_t *)(row_b + x), m1, m2, m3);
        }
    }
    for (; x < x1; ++x) {
        dst[x] = (uint16_t)blend2_d5((uint32_t)row_a[x], (uint32_t)row_b[x], m1 & 0xFFFFu, m2 & 0xFFFFu, m3 & 0xFFFFu);
    }
}

/* 原地安全 32 级 RGB565 混色（与 pie_blend32_aligned16 逐比特一致，无 restrict 冲突，供尾部零头与标量回退使用） */
static void blend_inplace_rgb565_w32(uint16_t *dst, const uint16_t *src,
                                     size_t count, uint32_t w32) {
    uint32_t inv = 32u - w32;
    for (size_t i = 0; i < count; ++i) {
        uint16_t a = dst[i];
        uint16_t b = src[i];
        if (a == b) continue;
        uint32_t ra = (a >> 11) & 31u, ga = (a >> 5) & 63u, ba = a & 31u;
        uint32_t rb = (b >> 11) & 31u, gb = (b >> 5) & 63u, bb = b & 31u;
        uint32_t r = (ra * inv + rb * w32) >> 5;
        uint32_t g = (ga * inv + gb * w32) >> 5;
        uint32_t bl = (ba * inv + bb * w32) >> 5;
        dst[i] = (uint16_t)((r << 11) | (g << 5) | bl);
    }
}

/* 离线合成模态弹窗 75% 压暗背景 + 外缘倒计时圆弧快照（复用合成器 PSRAM 池，零额外常驻内存） */
bool botbod_disp_snapshot_modal_bg(lv_obj_t *bg_tile,
                                   const uint16_t *home_canvas_buf,
                                   int32_t home_offset_y_q8,
                                   lv_obj_t *arc_obj,
                                   lv_obj_t *extra_overlay,
                                   uint16_t *dst_rgb565,
                                   int32_t w, int32_t h) {
    if (!dst_rgb565 || w <= 0 || h <= 0 || w > (int32_t)BOTBOD_DISP_HOR_RES || !s_lv_disp) {
        return false;
    }
    wait_compositor_dma_idle();

    if (home_canvas_buf) {
        int32_t off_q8 = home_offset_y_q8;
        if (off_q8 < -4096) off_q8 = -4096;
        if (off_q8 > 4096) off_q8 = 4096;
        int32_t shifted = 4096 - off_q8;
        int32_t base_delta = (shifted >> 8) - 16 - s_home_compose_shift_y;
        uint32_t w32 = (uint32_t)(((shifted & 255) + 4) >> 3);
        if (w32 == 32u) {
            base_delta += 1;
            w32 = 0u;
        }
        bool locked_frame = false;
        if (botbod_avatar_needs_frame_lock()) {
            locked_frame = botbod_avatar_lock_frame(40);
            if (!locked_frame) {
                return false;
            }
        }
        botbod_avatar_mark_display_read(home_canvas_buf, true);
        if (w32 == 0u) {
            for (int32_t y = 0; y < h; ++y) {
                uint16_t *drow = dst_rgb565 + (size_t)y * (size_t)w;
                int32_t sy = y + base_delta;
                if (sy < 0 || sy >= h) {
                    memset(drow, 0, (size_t)w * sizeof(uint16_t));
                } else {
                    pie_copy_bytes_fast((uint8_t *)drow,
                                        (const uint8_t *)(home_canvas_buf + (size_t)sy * (size_t)w),
                                        (size_t)w * sizeof(uint16_t));
                }
            }
        } else {
            for (int32_t y = 0; y < h; ++y) {
                int32_t ya = y + base_delta;
                int32_t yb = ya + 1;
                const uint16_t *ra = (ya >= 0 && ya < h) ? (home_canvas_buf + (size_t)ya * (size_t)w) : s_zero_row;
                const uint16_t *rb = (yb >= 0 && yb < h) ? (home_canvas_buf + (size_t)yb * (size_t)w) : s_zero_row;
                uint16_t *drow = dst_rgb565 + (size_t)y * (size_t)w;
                blend_rows_rgb565_w32_span(drow, ra, rb, 0, w, w32);
            }
        }
        botbod_avatar_mark_display_read(home_canvas_buf, false);
        if (locked_frame) {
            botbod_avatar_unlock_frame();
        }
        /* 先在未压暗主页快照上叠加当前实时穿搭与氛围粒子，再统一 75% 压暗，防止弹窗瞬间变装闪消 */
        if (botbod_wardrobe_prepare_frame(-base_delta, (uint64_t)(esp_timer_get_time() / 1000LL))) {
            botbod_wardrobe_overlay_stripe(dst_rgb565, w, 0, h - 1);
        }
        for (int32_t y = 0; y < h; ++y) {
            darken_row_shift(dst_rgb565 + (size_t)y * (size_t)w, w, 2u);
        }
    } else if (bg_tile) {
        if (!botbod_disp_snapshot_tile(bg_tile, dst_rgb565, w, h, extra_overlay)) {
            return false;
        }
        for (int32_t y = 0; y < h; ++y) {
            darken_row_shift(dst_rgb565 + (size_t)y * (size_t)w, w, 2u);
        }
    } else {
        memset(dst_rgb565, 0, (size_t)w * (size_t)h * sizeof(uint16_t));
    }

    if (arc_obj && !lv_obj_has_flag(arc_obj, LV_OBJ_FLAG_HIDDEN)) {
        lv_display_enable_invalidation(s_lv_disp, false);
        lv_obj_update_layout(arc_obj);

        size_t buf_bytes = (size_t)w * (size_t)h * sizeof(uint16_t);
        lv_draw_buf_t draw_buf;
        lv_draw_buf_init(&draw_buf, (uint32_t)w, (uint32_t)h, LV_COLOR_FORMAT_RGB565,
                         (uint32_t)w * 2u, dst_rgb565, (uint32_t)buf_bytes);

        lv_layer_t layer;
        lv_layer_init(&layer);
        layer.draw_buf = &draw_buf;
        layer.buf_area.x1 = 0;
        layer.buf_area.y1 = 0;
        layer.buf_area.x2 = w - 1;
        layer.buf_area.y2 = h - 1;
        layer.color_format = LV_COLOR_FORMAT_RGB565;
        layer._clip_area = layer.buf_area;
        layer.phy_clip_area = layer.buf_area;

        lv_display_t *disp_old = lv_refr_get_disp_refreshing();
        lv_layer_t *layer_old = s_lv_disp->layer_head;
        s_lv_disp->layer_head = &layer;
        lv_refr_set_disp_refreshing(s_lv_disp);

        lv_obj_redraw(&layer, arc_obj);
        layer.all_tasks_added = true;
        while (layer.draw_task_head) {
            lv_draw_dispatch_wait_for_request();
            lv_draw_dispatch();
        }

        s_lv_disp->layer_head = layer_old;
        lv_refr_set_disp_refreshing(disp_old);
        lv_display_enable_invalidation(s_lv_disp, true);
    }
    return true;
}

/* 抗锯齿纯白字幕像素预乘混合至已压暗底条：支持 0..255 平滑淡入淡出，95% 透明黑像素瞬间跳过 */
static inline void IRAM_ATTR blend_sub_text_row(uint16_t *dst, const uint16_t *src, int32_t w, uint8_t opa) {
    if (opa == 0u) return;
    const bool full = (opa >= 250u);
    for (int32_t x = 0; x < w; ++x) {
        uint16_t s = src[x];
        if (s == 0u) continue;
        uint32_t a = (uint32_t)(s >> 11); /* 纯白抗锯齿字形的 5-bit 覆盖率 (0..31) */
        if (!full) {
            a = (a * (uint32_t)opa) >> 8;
            if (a == 0u) continue;
        }
        if (a >= 29u && full) {
            dst[x] = s;
        } else {
            uint16_t d = dst[x];
            uint32_t inv = 31u - a;
            uint32_t dr = ((uint32_t)(d >> 11) * inv) >> 5;
            uint32_t dg = ((uint32_t)((d >> 5) & 0x3Fu) * inv) >> 5;
            uint32_t db = ((uint32_t)(d & 0x1Fu) * inv) >> 5;
            uint32_t sr = a;
            uint32_t sg = full ? ((uint32_t)(s >> 5) & 0x3Fu) : ((((uint32_t)(s >> 5) & 0x3Fu) * (uint32_t)opa) >> 8);
            uint32_t sb = full ? ((uint32_t)(s & 0x1Fu)) : ((((uint32_t)(s & 0x1Fu)) * (uint32_t)opa) >> 8);
            uint32_t r = dr + sr;
            uint32_t g = dg + sg;
            uint32_t b = db + sb;
            if (r > 31u) r = 31u;
            if (g > 63u) g = 63u;
            if (b > 31u) b = 31u;
            dst[x] = (uint16_t)((r << 11) | (g << 5) | b);
        }
    }
}

/* 将纯黑底抗锯齿思考短词离屏图压缩为紧凑非零像素表（扩容至 16384 点 / 128 行，彻底杜绝溢出灰雾） */
static void prepare_sub_sparse_table(const uint16_t *sub_buf, int32_t sub_w, int32_t sub_h) {
    if (!sub_buf || sub_w <= 0 || sub_h <= 0 || sub_h > BOTBOD_SUB_SPARSE_MAX_H) {
        s_sub_sparse_valid = false;
        return;
    }
    if (s_sub_sparse_valid && s_sub_sparse_src == sub_buf &&
        s_sub_sparse_w == sub_w && s_sub_sparse_h == sub_h) {
        return;
    }
    if (!s_sub_sparse) {
        s_sub_sparse = heap_caps_calloc(BOTBOD_SUB_SPARSE_CAP, sizeof(botbod_sub_sparse_px_t),
                                        MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!s_sub_sparse) {
            s_sub_sparse_valid = false;
            return;
        }
    }
    uint32_t cnt = 0u;
    for (int32_t by = 0; by < sub_h; ++by) {
        s_sub_row_off[by] = (uint16_t)cnt;
        const uint16_t *row = sub_buf + (size_t)by * (size_t)sub_w;
        for (int32_t x = 0; x < sub_w; ++x) {
            uint16_t px = row[x];
            if ((px >> 11) >= 2u) {
                if (cnt >= BOTBOD_SUB_SPARSE_CAP) {
                    s_sub_sparse_valid = false;
                    return;
                }
                s_sub_sparse[cnt].x = (uint16_t)x;
                s_sub_sparse[cnt].px = px;
                cnt++;
            }
        }
    }
    s_sub_row_off[sub_h] = (uint16_t)cnt;
    s_sub_sparse_src = sub_buf;
    s_sub_sparse_w = sub_w;
    s_sub_sparse_h = sub_h;
    s_sub_sparse_valid = true;
}

static inline void IRAM_ATTR blend_sub_sparse_row(uint16_t *drow, int32_t sub_x,
                                                  int32_t clip_x0, int32_t clip_x1,
                                                  int32_t by, uint8_t opa) {
    if (opa == 0u) return;
    uint16_t i0 = s_sub_row_off[by];
    uint16_t i1 = s_sub_row_off[by + 1];
    if (i0 == i1) return;
    const bool full = (opa >= 250u);
    /* 将本行稀疏非零字形点一次性突发拉入内部 SRAM，彻底消除 PSRAM 逐点随机读缓存抖动 */
    botbod_sub_sparse_px_t local_pts[128];
    uint16_t cur = i0;
    while (cur < i1) {
        uint16_t cnt = (uint16_t)(i1 - cur);
        if (cnt > 128u) cnt = 128u;
        pie_copy_bytes_fast((uint8_t *)local_pts, (const uint8_t *)(s_sub_sparse + cur),
                            (size_t)cnt * sizeof(botbod_sub_sparse_px_t));
        for (uint16_t k = 0; k < cnt; ++k) {
            int32_t sx = sub_x + (int32_t)local_pts[k].x;
            if (sx < clip_x0 || sx >= clip_x1) continue;
            uint16_t s = local_pts[k].px;
            uint32_t a = (uint32_t)(s >> 11);
            if (!full) {
                a = (a * (uint32_t)opa) >> 8;
                if (a == 0u) continue;
            }
            if (a >= 29u && full) {
                drow[sx] = s;
            } else {
                uint16_t d = drow[sx];
                uint32_t inv = 31u - a;
                uint32_t dr = ((uint32_t)(d >> 11) * inv) >> 5;
                uint32_t dg = ((uint32_t)((d >> 5) & 0x3Fu) * inv) >> 5;
                uint32_t db = ((uint32_t)(d & 0x1Fu) * inv) >> 5;
                uint32_t sr = a;
                uint32_t sg = full ? ((uint32_t)(s >> 5) & 0x3Fu)
                                   : ((((uint32_t)(s >> 5) & 0x3Fu) * (uint32_t)opa) >> 8);
                uint32_t sb = full ? ((uint32_t)(s & 0x1Fu))
                                   : ((((uint32_t)(s & 0x1Fu)) * (uint32_t)opa) >> 8);
                uint32_t r = dr + sr;
                uint32_t g = dg + sg;
                uint32_t b = db + sb;
                if (r > 31u) r = 31u;
                if (g > 63u) g = 63u;
                if (b > 31u) b = 31u;
                drow[sx] = (uint16_t)((r << 11) | (g << 5) | b);
            }
        }
        cur = (uint16_t)(cur + cnt);
    }
}

/* 128 位 PIE 硬件 8 像素并发 32 级混色（复用空闲 16B 对齐内部 SRAM s_pie_row[0..1]，0 栈占用，比标量快 ~8 倍） */
static inline void IRAM_ATTR blend_row_sram_w32_fast(uint16_t *dst, const uint16_t *src_psram,
                                                     int32_t count, uint32_t w32) {
#if CONFIG_IDF_TARGET_ESP32S3
    if (s_pie_blend32_ok && count > 0 && count <= 472) {
        size_t bytes = (size_t)count * sizeof(uint16_t);
        size_t blocks8 = (size_t)((count + 7) >> 3);
        pie_copy_bytes_fast((uint8_t *)s_pie_row[1], (const uint8_t *)src_psram, bytes);
        if ((((uintptr_t)dst) & 15u) == 0u && ((count & 7) == 0)) {
            /* 16B 对齐整块原地零拷贝 8 像素并发硬件混色 */
            pie_blend32_aligned16(dst, dst, s_pie_row[1], blocks8, w32);
            return;
        }
        /* 内部 SRAM 偶对齐行极速 32 位 4 字展开拉取与写回，避开库函数调用开销 */
        if ((((uintptr_t)dst) & 3u) == 0u) {
            const uint32_t *d32_in = (const uint32_t *)dst;
            uint32_t *s32_a = (uint32_t *)s_pie_row[0];
            int32_t n32 = count >> 1;
            int32_t k = 0;
            for (; k + 4 <= n32; k += 4) {
                s32_a[k + 0] = d32_in[k + 0];
                s32_a[k + 1] = d32_in[k + 1];
                s32_a[k + 2] = d32_in[k + 2];
                s32_a[k + 3] = d32_in[k + 3];
            }
            for (; k < n32; ++k) s32_a[k] = d32_in[k];
            if ((count & 1) != 0) s_pie_row[0][count - 1] = dst[count - 1];
            pie_blend32_aligned16(s_pie_row[0], s_pie_row[0], s_pie_row[1], blocks8, w32);
            uint32_t *d32_out = (uint32_t *)dst;
            k = 0;
            for (; k + 4 <= n32; k += 4) {
                d32_out[k + 0] = s32_a[k + 0];
                d32_out[k + 1] = s32_a[k + 1];
                d32_out[k + 2] = s32_a[k + 2];
                d32_out[k + 3] = s32_a[k + 3];
            }
            for (; k < n32; ++k) d32_out[k] = s32_a[k];
            if ((count & 1) != 0) dst[count - 1] = s_pie_row[0][count - 1];
        } else {
            memcpy(s_pie_row[0], dst, bytes);
            pie_blend32_aligned16(s_pie_row[0], s_pie_row[0], s_pie_row[1], blocks8, w32);
            memcpy(dst, s_pie_row[0], bytes);
        }
        return;
    }
#endif
    uint16_t __attribute__((aligned(16))) tmp_sram[320];
    const uint32_t inv = 32u - w32;
    int32_t pos = 0;
    while (pos < count) {
        int32_t chunk = count - pos;
        if (chunk > 320) chunk = 320;
        pie_copy_bytes_fast((uint8_t *)tmp_sram, (const uint8_t *)(src_psram + pos),
                            (size_t)chunk * sizeof(uint16_t));
        uint16_t *d = dst + pos;
        for (int32_t i = 0; i < chunk; ++i) {
            uint32_t a = d[i];
            uint32_t b = tmp_sram[i];
            uint32_t ax = (a | (a << 16)) & 0x07E0F81Fu;
            uint32_t bx = (b | (b << 16)) & 0x07E0F81Fu;
            uint32_t res = ((ax * inv + bx * w32) >> 5) & 0x07E0F81Fu;
            d[i] = (uint16_t)(res | (res >> 16));
        }
        pos += chunk;
    }
}

/* 无乘法无进位溢出 RGB565 双像素精确均值，供底部小精灵 2x2 盒滤高清微缩使用 */
static inline uint16_t IRAM_ATTR avg2_rgb565(uint16_t a, uint16_t b) {
    return (uint16_t)((a & b) + (((a ^ b) & 0xF7DEu) >> 1));
}

/* 60 FPS 双条带底部小精灵等比高清微缩合成（IRAM 纯 32 位定点数 + 活跃行跳过 + 单行水平 2 点抗锯齿，< 550us/条带）：
 * - scale_q8 < 256 时启用，支持无缝过渡到 44% 底部居中托底；
 * - 跳过精灵上下纯黑非活跃行，只做单行 16B 对齐内部 SRAM 突发 + 水平 2 点精确抗锯齿，稳守 80 MHz 60 FPS 零撕裂；
 * - 双槽叠化期间先在内部 SRAM 完成 32 级叠化再水平 2 点平均，保持说话动作无缝衔接。 */
static void IRAM_ATTR render_mini_avatar_stripe(uint16_t *dst_stripe, int32_t w, int32_t h,
                                                int32_t y0, int32_t sh,
                                                const uint16_t *avatar_buf, int32_t cur_delta,
                                                const uint16_t *blend_buf, int32_t old_delta,
                                                uint8_t blend_w32, bool has_xfade,
                                                uint16_t scale_q8, int32_t dst_cy,
                                                int32_t act_y0, int32_t act_y1) {
    const size_t row_bytes = (size_t)w * sizeof(uint16_t);
    const int32_t dst_cx = w / 2;
    const int32_t src_cx = w / 2;
    const int32_t src_cy = h / 2;
    const uint32_t inv_q16 = (256u << 16) / (uint32_t)scale_q8;
    const int32_t half_w = ((w / 2) * (int32_t)scale_q8) >> 8;
    const int32_t half_h = ((h / 2) * (int32_t)scale_q8) >> 8;
    int32_t dst_x0 = dst_cx - half_w;
    int32_t dst_x1 = dst_cx + half_w - 1;
    if (dst_x0 < 0) dst_x0 = 0;
    if (dst_x1 >= w) dst_x1 = w - 1;
    const int32_t dst_y0 = dst_cy - half_h;
    const int32_t dst_y1 = dst_cy + half_h - 1;
    const bool use_havg = (scale_q8 <= 216u);
    const int32_t w_last = w - 2;

    /* 预计算水平 32 位定点数起点与源列突发范围（全在 [0, w-1] 安全界内，消灭内层像素越界判断） */
    int32_t init_sx_q16 = (src_cx << 16) + (dst_x0 - dst_cx) * (int32_t)inv_q16;
    while (dst_x0 <= dst_x1 && init_sx_q16 < 0) {
        dst_x0++;
        init_sx_q16 += (int32_t)inv_q16;
    }
    while (dst_x1 >= dst_x0) {
        int32_t end_sx = (src_cx << 16) + (dst_x1 - dst_cx) * (int32_t)inv_q16;
        if ((end_sx >> 16) < w) {
            break;
        }
        dst_x1--;
    }
    const uint32_t start_sx_q16 = (uint32_t)init_sx_q16;

    /* 整条带都不在微缩精灵范围内时一步清零直返 */
    if (y0 + sh - 1 < dst_y0 || y0 > dst_y1 || dst_x0 > dst_x1) {
        memset(dst_stripe, 0, (size_t)sh * row_bytes);
        return;
    }

    /* 源行水平裁剪突发：按圆屏弦宽剔除左右纯黑边，同时对齐 16B，大幅缩减 PSRAM 读带宽 */
    const int32_t src_copy_x0 = (int32_t)(start_sx_q16 >> 16) & ~7;
    int32_t max_sx = (int32_t)(((uint32_t)(dst_x1 - dst_x0) * inv_q16 + start_sx_q16) >> 16) + 2;
    if (max_sx > w) max_sx = w;
    const int32_t src_copy_x1 = (max_sx + 7) & ~7;
    const int32_t clamped_x1 = (src_copy_x1 > w) ? w : src_copy_x1;
    const size_t copy_bytes = (size_t)(clamped_x1 - src_copy_x0) * sizeof(uint16_t);

    for (int32_t ly = 0; ly < sh; ++ly) {
        int32_t sy = y0 + ly;
        uint16_t *drow = dst_stripe + (size_t)ly * (size_t)w;
        if (sy < dst_y0 || sy > dst_y1) {
            memset(drow, 0, row_bytes);
            continue;
        }
        int32_t src_y_cur = src_cy + (((sy - dst_cy) * (int32_t)inv_q16) >> 16) + cur_delta;
        if (src_y_cur < act_y0 || src_y_cur > act_y1 || src_y_cur < 0 || src_y_cur >= h) {
            memset(drow, 0, row_bytes);
            continue;
        }

        if (dst_x0 > 0) {
            memset(drow, 0, (size_t)dst_x0 * sizeof(uint16_t));
        }
        if (dst_x1 + 1 < w) {
            memset(drow + dst_x1 + 1, 0, (size_t)(w - 1 - dst_x1) * sizeof(uint16_t));
        }

        /* 根据本源行圆屏可视弦宽再收紧 PSRAM 拷贝长度，避开纯黑圆角 */
        int32_t pad = (w == (int32_t)BOTBOD_DISP_HOR_RES && h == (int32_t)BOTBOD_DISP_VER_RES)
                          ? ((int32_t)k_circle_xpad[src_y_cur] & ~7)
                          : 0;
        int32_t rx0 = (pad > src_copy_x0) ? pad : src_copy_x0;
        int32_t rx1 = ((w - pad) < clamped_x1) ? (w - pad) : clamped_x1;
        if (rx0 >= rx1) {
            memset(drow + dst_x0, 0, (size_t)(dst_x1 - dst_x0 + 1) * sizeof(uint16_t));
            continue;
        }
        size_t rbytes = (size_t)(rx1 - rx0) * sizeof(uint16_t);
        if (rx0 > src_copy_x0) {
            memset(s_pie_row[0] + src_copy_x0, 0, (size_t)(rx0 - src_copy_x0) * sizeof(uint16_t));
        }
        if (rx1 < clamped_x1) {
            memset(s_pie_row[0] + rx1, 0, (size_t)(clamped_x1 - rx1) * sizeof(uint16_t));
        }
        pie_copy_bytes_fast((uint8_t *)(s_pie_row[0] + rx0),
                            (const uint8_t *)(avatar_buf + (size_t)src_y_cur * (size_t)w + (size_t)rx0),
                            rbytes);

        const uint16_t *srow = s_pie_row[0];
        if (has_xfade) {
            int32_t src_y_old = src_cy + (((sy - dst_cy) * (int32_t)inv_q16) >> 16) + old_delta;
            if (src_y_old >= 0 && src_y_old < h) {
                pie_copy_bytes_fast((uint8_t *)(s_pie_row[1] + src_copy_x0),
                                    (const uint8_t *)(blend_buf + (size_t)src_y_old * (size_t)w + (size_t)src_copy_x0),
                                    copy_bytes);
            } else {
                memset(s_pie_row[1] + src_copy_x0, 0, copy_bytes);
            }
            blend_inplace_rgb565_w32(s_pie_row[1] + src_copy_x0, s_pie_row[0] + src_copy_x0,
                                     (size_t)(clamped_x1 - src_copy_x0), blend_w32);
            srow = s_pie_row[1];
        }

        uint32_t sx_q16 = start_sx_q16;
        if (use_havg) {
            for (int32_t x = dst_x0; x <= dst_x1; ++x) {
                int32_t sx = (int32_t)(sx_q16 >> 16);
                sx_q16 += inv_q16;
                uint16_t p0 = srow[sx];
                uint16_t p1 = (sx <= w_last) ? srow[sx + 1] : p0;
                drow[x] = ((p0 | p1) == 0u) ? 0u : avg2_rgb565(p0, p1);
            }
        } else {
            for (int32_t x = dst_x0; x <= dst_x1; ++x) {
                uint32_t sx = sx_q16 >> 16;
                sx_q16 += inv_q16;
                drow[x] = srow[sx];
            }
        }
    }
}

/* 主页字幕/回复卡统一行叠加：
 * - mode == 1（柔冷白 r=34 大圆角回复卡）：按 k_modal_r34_trim 裁剪外角并保留 LVGL 离屏抗锯齿像素，全不透明走 128 位矢量极速直出，过渡期走内部 SRAM 突发 + SWAR 极速混色；
 * - mode == 0（思考态无框纯白短词）：不绘制黑底框，直接将透明底抗锯齿纯白字按 s_home_sub_opa 丝滑叠于精灵下方。 */
static inline void IRAM_ATTR overlay_home_sub_row_fast(uint16_t *drow, int32_t w, int32_t sy,
                                                       const uint16_t *sub_buf,
                                                       int32_t sub_x, int32_t sub_y,
                                                       int32_t sub_w, int32_t sub_h) {
    uint8_t opa = s_home_sub_opa;
    if (opa == 0u || !sub_buf || sub_w <= 0 || sub_h <= 0 || sy < sub_y || sy >= sub_y + sub_h) {
        return;
    }
    int32_t by = sy - sub_y;
    if (s_home_sub_mode != 0u) {
        int32_t trim = 0;
        if (sub_h >= 68) {
            if (by < 34) {
                trim = (int32_t)k_modal_r34_trim[by];
            } else if (sub_h - 1 - by < 34) {
                trim = (int32_t)k_modal_r34_trim[sub_h - 1 - by];
            }
        } else if (sub_h >= 56) {
            if (by < 28) {
                trim = (int32_t)k_card_r28_trim[by];
            } else if (sub_h - 1 - by < 28) {
                trim = (int32_t)k_card_r28_trim[sub_h - 1 - by];
            }
        }
        /* 向外放宽 1px 以保留 LVGL 离屏圆角抗锯齿灰阶，再跳过外侧纯黑像素，实现圆角零锯齿 */
        if (trim > 0) {
            trim -= 1;
        }
        int32_t x_start = sub_x + trim;
        int32_t x_end = sub_x + sub_w - trim;
        if (x_start < 0) x_start = 0;
        if (x_end > w) x_end = w;
        if (x_end <= x_start) {
            return;
        }
        const uint16_t *crow = sub_buf + (size_t)by * (size_t)sub_w;
        if (trim > 0 || by < 34 || (sub_h - 1 - by) < 34) {
            while (x_start < x_end && crow[x_start - sub_x] == 0u) {
                x_start++;
            }
            while (x_end > x_start && crow[x_end - 1 - sub_x] == 0u) {
                x_end--;
            }
        }
        if (x_end > x_start) {
            const uint16_t *csrc16 = crow + (size_t)(x_start - sub_x);
            if (opa >= 250u) {
                pie_copy_bytes_fast((uint8_t *)(drow + x_start), (const uint8_t *)csrc16,
                                    (size_t)(x_end - x_start) * sizeof(uint16_t));
            } else {
                uint32_t w32 = ((uint32_t)opa + 4u) >> 3;
                if (w32 > 31u) w32 = 31u;
                if (w32 > 0u) {
                    blend_row_sram_w32_fast(drow + x_start, csrc16, x_end - x_start, w32);
                }
            }
        }
        return;
    }

    int32_t x_start = sub_x;
    int32_t x_end = sub_x + sub_w;
    if (x_start < 0) x_start = 0;
    if (x_end > w) x_end = w;
    if (x_end <= x_start) {
        return;
    }
    if (s_sub_sparse_valid) {
        blend_sub_sparse_row(drow, sub_x, x_start, x_end, by, opa);
    } else {
        const uint16_t *tsrc = sub_buf + (size_t)by * (size_t)sub_w + (size_t)(x_start - sub_x);
        blend_sub_text_row(drow + x_start, tsrc, x_end - x_start, opa);
    }
}

/* RGB565 饱和加法：在内部 SRAM 发送条带上零污染叠绘 60 FPS 指尖星芒与魔法光环（永不改写 avatar_buf） */
static inline uint16_t IRAM_ATTR add_sat_rgb565(uint16_t dst, uint32_t ar5, uint32_t ag6, uint32_t ab5) {
    uint32_t r = ((uint32_t)(dst >> 11) & 31u) + ar5;
    uint32_t g = ((uint32_t)(dst >> 5) & 63u) + ag6;
    uint32_t b = ((uint32_t)dst & 31u) + ab5;
    if (r > 31u) r = 31u;
    if (g > 63u) g = 63u;
    if (b > 31u) b = 31u;
    return (uint16_t)((r << 11) | (g << 5) | b);
}

static void IRAM_ATTR overlay_tap_fx_row_fast(uint16_t *drow, int32_t w, int32_t sy,
                                              int32_t tx, int32_t ty,
                                              uint32_t age_ms, uint8_t combo_stage) {
    static const int16_t k_dir_x[6] = {256, 128, -128, -256, -128, 128};
    static const int16_t k_dir_y[6] = {0, 222, 222, 0, -222, -222};
    static const uint8_t k_pal[4][3] = {
        {14, 58, 31}, /* 1段：冰青星辉 */
        {20, 50, 31}, /* 2段：星云紫青 */
        {18, 62, 27}, /* 3段：薄荷流光 */
        {31, 54, 14}, /* 4段：欢呼暖金 */
    };
    int32_t dy = sy - ty;
    if (dy < -66 || dy > 66 || age_ms >= 680u) {
        return;
    }
    /* 进度 p ∈ [0, 256]，亮度 fade ∈ [0, 256] 平滑二次渐隐 */
    uint32_t p = (age_ms * 256u) / 680u;
    uint32_t inv = 256u - p;
    uint32_t fade = (inv * inv) >> 8;
    if (fade < 8u) {
        return;
    }
    const uint8_t *col = k_pal[(combo_stage > 0u ? (combo_stage - 1u) : 0u) & 3u];

    /* 1. 双层扩散光晕涟漪圆环（纯整数平方距离，零 sqrt） */
    int32_t r1 = 10 + (int32_t)((52u * p) >> 8);
    int32_t r2 = 6 + (int32_t)((34u * p) >> 8);
    int32_t dy2 = dy * dy;
    int32_t r1_out = r1 + 3;
    if (dy2 <= r1_out * r1_out) {
        int32_t r1_sq = r1 * r1;
        int32_t r2_sq = r2 * r2;
        int32_t band1 = (r1 * 5) + 12;
        int32_t band2 = (r2 * 4) + 10;
        int32_t x0 = tx - r1_out;
        int32_t x1 = tx + r1_out;
        if (x0 < 0) x0 = 0;
        if (x1 >= w) x1 = w - 1;
        /* 将环带倒数权重外提至行级预计算，彻底消除内层像素循环中的双 32 位整数除法（提速 ~6 倍） */
        const uint32_t mul1 = (fade << 8) / (uint32_t)band1;
        const uint32_t mul2 = (fade << 7) / (uint32_t)band2;
        const int32_t r1_hi = r1_sq + band1;
        const int32_t r2_lo = r2_sq - band2;
        for (int32_t x = x0; x <= x1; ++x) {
            int32_t dx = x - tx;
            int32_t d2 = dx * dx + dy2;
            if (d2 >= r1_hi || d2 <= r2_lo) {
                continue;
            }
            uint32_t gain = 0u;
            int32_t e1 = d2 - r1_sq;
            if (e1 < 0) e1 = -e1;
            if (e1 < band1) {
                gain = ((uint32_t)(band1 - e1) * mul1) >> 8;
            }
            int32_t e2 = d2 - r2_sq;
            if (e2 < 0) e2 = -e2;
            if (e2 < band2) {
                uint32_t g2 = ((uint32_t)(band2 - e2) * mul2) >> 8;
                if (g2 > gain) gain = g2;
            }
            if (gain > 12u) {
                drow[x] = add_sat_rgb565(drow[x],
                                         ((uint32_t)col[0] * gain) >> 8,
                                         ((uint32_t)col[1] * gain) >> 8,
                                         ((uint32_t)col[2] * gain) >> 8);
            }
        }
    }

    /* 2. 6 颗随半径向外优雅绽放的四芒微小星芒微粒 */
    int32_t sp_r = 12 + (int32_t)((46u * p) >> 8);
    int32_t arm = 2 + (int32_t)((3u * inv) >> 8);
    for (int k = 0; k < 6; ++k) {
        int32_t sx = tx + ((k_dir_x[k] * sp_r) >> 8);
        int32_t py = ty + ((k_dir_y[k] * sp_r) >> 8);
        int32_t sdy = sy - py;
        if (sdy < -arm || sdy > arm) {
            continue;
        }
        int32_t span_x = (sdy == 0) ? arm : ((sdy == -1 || sdy == 1) ? 1 : 0);
        for (int32_t sdx = -span_x; sdx <= span_x; ++sdx) {
            int32_t px = sx + sdx;
            if (px < 0 || px >= w) continue;
            int32_t dist1 = (sdx < 0 ? -sdx : sdx) + (sdy < 0 ? -sdy : sdy);
            uint32_t g = (dist1 == 0) ? fade : ((fade * (uint32_t)(arm + 1 - dist1)) / (uint32_t)(arm + 1));
            drow[px] = add_sat_rgb565(drow[px],
                                      ((uint32_t)col[0] * g) >> 8,
                                      ((uint32_t)col[1] * g) >> 8,
                                      ((uint32_t)col[2] * g) >> 8);
        }
    }
}

/* 非主页背景直出时屏蔽主页实时衣橱与粒子，杜绝跨页泄漏 */
static bool s_suppress_home_wardrobe = false;

/* 主页 60 FPS 硬件双条带直出（Q8 亚像素平滑 + 双槽 32 级 PIE 实时叠化）：
 * - 当 blend_buf 非空且 blend_w32 ∈ [1..31] 时，利用现成 128 位 PIE 硬件 32 级混色引擎与 s_pie_row[2]，
 *   将旧槽 blend_buf 与新槽 avatar_buf 按权重 blend_w32/32 实时逐条带叠化直出（0 额外 PSRAM/DRAM 分配）；
 * - 常规单槽模式走 2 行内部 SRAM 滚转线性加权 + 零污染指尖星芒 + 顶部滑入胶囊 + 稀疏字幕。 */
bool botbod_disp_present_home_blend_q8(const uint16_t *avatar_buf, int32_t offset_y_q8,
                                       const uint16_t *blend_buf, int32_t blend_offset_y_q8,
                                       uint8_t blend_w32,
                                       int32_t req_y0, int32_t req_y1,
                                       const uint16_t *pill_buf, int32_t pill_x, int32_t pill_y,
                                       int32_t pill_w, int32_t pill_h,
                                       const uint16_t *sub_buf, int32_t sub_x, int32_t sub_y,
                                       int32_t sub_w, int32_t sub_h) {
    if (!avatar_buf || !s_panel || !s_stripe_buf[0] || !s_stripe_buf[1]) {
        return false;
    }
    const int32_t w = (int32_t)s_hor_res;
    const int32_t h = (int32_t)s_ver_res;
    if (w > (int32_t)BOTBOD_DISP_HOR_RES) {
        return false;
    }
    if (offset_y_q8 < -4096) offset_y_q8 = -4096;
    if (offset_y_q8 > 4096) offset_y_q8 = 4096;
    if (blend_offset_y_q8 < -4096) blend_offset_y_q8 = -4096;
    if (blend_offset_y_q8 > 4096) blend_offset_y_q8 = 4096;

    const bool has_xfade = (blend_buf != NULL && blend_buf != avatar_buf &&
                            blend_w32 >= 1u && blend_w32 <= 31u);

    /* 精确分解 floor(-offset_y_q8 / 256) 与 0..31 满精度亚像素权重，并叠加构图垂直偏移 s_home_compose_shift_y */
    int32_t shifted = 4096 - offset_y_q8;
    int32_t base_delta = (shifted >> 8) - 16 - s_home_compose_shift_y;
    uint32_t w32 = (uint32_t)(((shifted & 255) + 4) >> 3);
    if (w32 == 32u) {
        base_delta += 1;
        w32 = 0u;
    }
    int32_t xfade_cur_delta = (((4096 - offset_y_q8) + 128) >> 8) - 16 - s_home_compose_shift_y;
    int32_t xfade_old_delta = (((4096 - blend_offset_y_q8) + 128) >> 8) - 16 - s_home_compose_shift_y;
    const int32_t wd_avatar_shift_y = -(has_xfade ? xfade_cur_delta : base_delta);
    const bool wardrobe_active =
        (!s_suppress_home_wardrobe) &&
        botbod_wardrobe_prepare_frame(wd_avatar_shift_y, (uint64_t)(esp_timer_get_time() / 1000LL));

    /* CO5300 要求偶行对齐，并将垂直发射窗口钳位在 [0, h-1] */
    if (req_y0 < 0) req_y0 = 0;
    if (req_y1 >= h) req_y1 = h - 1;
    req_y0 &= ~1;
    req_y1 |= 1;
    if (req_y1 >= h) req_y1 = h - 1;
    if (req_y0 > req_y1) {
        req_y0 = 0;
        req_y1 = h - 1;
    }
    const int32_t req_h = req_y1 - req_y0 + 1;

    if (s_home_sub_mode == 0u && sub_buf && sub_w > 0 && sub_h > 0) {
        prepare_sub_sparse_table(sub_buf, sub_w, sub_h);
    }

    wait_compositor_dma_idle();

    int64_t blank_ts = 0;
    uint32_t seq = 0, period_us = 0, blank_us = 0;
    te_read_snapshot(&blank_ts, &seq, &period_us, &blank_us);
    uint32_t active_us = (period_us > blank_us + 1000u) ? (period_us - blank_us) : (period_us - 500u);
    uint32_t qhz = s_qspi_hz ? s_qspi_hz : 40000000u;
    uint32_t total_bytes = (uint32_t)w * (uint32_t)req_h * 2u;
    uint32_t first_lines = (req_h < (int32_t)BOTBOD_DISP_STRIPE_H) ? (uint32_t)req_h : BOTBOD_DISP_STRIPE_H;
    const bool has_voice_arc = (s_home_arc_buf && s_home_arc_opa > 0u && s_home_arc_w > 0 && s_home_arc_h > 0);
    const bool has_sub_ov = (sub_buf && sub_w > 0 && sub_h > 0 && s_home_sub_opa > 0u);
    const bool has_sub_fade = has_sub_ov && (s_home_sub_opa < 250u);
    const bool has_chrome_ov = (s_home_reply_chrome_vis && s_home_reply_chrome_opa > 0u);
    const uint16_t mini_scale_q8 = s_home_avatar_scale_q8;
    const int32_t mini_cy = s_home_avatar_cy;
    const bool mini_active = (mini_scale_q8 < 256u);
    int32_t mini_act_y0 = 0, mini_act_y1 = h - 1;
    if (mini_active) {
        if (!botbod_avatar_get_active_y_bounds(&mini_act_y0, &mini_act_y1)) {
            mini_act_y0 = 0;
            mini_act_y1 = h - 1;
        }
    }
    const int32_t sub_draw_y = sub_y + ((s_home_sub_mode != 0u) ? s_home_sub_dy : 0);
    int16_t tap_fx_x = 0, tap_fx_y = 0;
    uint32_t tap_fx_age = 0u;
    uint8_t tap_fx_combo = 0u;
    bool tap_fx_active = botbod_avatar_get_tap_fx_state(&tap_fx_x, &tap_fx_y, &tap_fx_age, &tap_fx_combo);
    uint64_t est_tx_us = ((uint64_t)total_bytes * 2440000ULL) / (uint64_t)qhz;
    if (mini_active) {
        est_tx_us += has_xfade ? 1100ULL : 550ULL;
    } else if (has_xfade) {
        /* 双槽 1D 融合大端 PIE 混色留足 +2000us 墙钟裕量（仍远小于 80 MHz 60 Hz 门限），含叠层时 +2400us 稳保 0.00% 撕裂 */
        est_tx_us += (has_voice_arc || has_sub_ov || has_chrome_ov || tap_fx_active) ? 2400ULL : 2000ULL;
    }
    if (has_voice_arc) {
        /* 内部 SRAM 行突发 + SWAR 并发混色后，声波双胶囊整帧额外墙钟 < 450us */
        est_tx_us += 450ULL;
    }
    if (has_sub_ov) {
        /* 128 位 PIE 8 像素并发混色 + 稀疏点内部 SRAM 突发后，卡片淡入淡出额外耗时已降至 < 500us */
        est_tx_us += has_sub_fade ? 550ULL : 350ULL;
    }
    if (has_chrome_ov) {
        est_tx_us += 180ULL;
    }
    if (tap_fx_active) {
        est_tx_us += 280ULL;
    }
    if (wardrobe_active) {
        uint64_t wd_us = (uint64_t)botbod_wardrobe_estimate_frame_us();
        est_tx_us += wd_us;
        if (has_xfade) {
            /* 13~14 条满载纯程序化粒子/变身叠加双槽 PIE 混色按实测每条 ~780us 对齐至 920us 安全下限，
             * 兼得 80 MHz 慢呼吸 + 氛围粒子 60 FPS 不抽搐与 40 MHz 降频零撕裂 */
            uint64_t stripes = (uint64_t)((req_h + (int32_t)BOTBOD_DISP_STRIPE_H - 1) / (int32_t)BOTBOD_DISP_STRIPE_H);
            uint64_t xfade_cpu_us = stripes * 920ULL + wd_us;
            if (xfade_cpu_us > est_tx_us) {
                est_tx_us = xfade_cpu_us;
            }
        }
    }
    uint64_t first_tx_us = ((uint64_t)w * first_lines * 2ULL * 2440000ULL) / (uint64_t)qhz +
                           ((qhz >= 60000000u) ? 80ULL : 180ULL);
    int64_t scan_reach_first = (int64_t)blank_us +
                               ((int64_t)(req_y0 + (int32_t)first_lines - 1) * (int64_t)active_us) / (int64_t)h;
    bool fast_60 = (est_tx_us * 100ULL < (uint64_t)period_us * 88ULL) &&
                   ((int64_t)first_tx_us + 200LL < scan_reach_first);

    /*
     * 跨核零撕裂策略：
     * - 双缓冲乒乓模式（毛绒小棕/3D双载荷/像素）：Core 1 与 Core 0 物理隔离，零锁并发直接拷贝；
     * - 单缓冲回退模式：先无锁让出 TE 空窗至距消隐 950us，再持锁拷贝，尾条入内部 DMA 后立即放锁。
     */
    bool need_frame_lock = botbod_avatar_needs_frame_lock();
    uint32_t pre_te_wait_us = 0u;
    if (need_frame_lock && fast_60 && s_te.enabled && s_te.last_blank_start_us > 0) {
        int64_t now_us = esp_timer_get_time();
        int64_t age = (blank_ts > 0) ? (now_us - blank_ts) : (int64_t)period_us;
        bool fresh_cycle = (seq != s_fctx.last_used_te_seq) && (blank_ts > 0) && (age >= 0);
        int32_t y_first_end = req_y0 + (int32_t)first_lines - 1;
        if (y_first_end > req_y1) y_first_end = req_y1;
        int64_t scan_ymin = (int64_t)blank_us + ((int64_t)req_y0 * (int64_t)active_us) / (int64_t)h;
        int64_t scan_fend = (int64_t)blank_us + ((int64_t)y_first_end * (int64_t)active_us) / (int64_t)h;
        int64_t scan_ymax = (int64_t)blank_us + ((int64_t)req_y1 * (int64_t)active_us) / (int64_t)h;
        int64_t first_prep_us = has_xfade ? 500LL : (wardrobe_active ? 650LL : 0LL);
        bool can_use_cur = fresh_cycle &&
                           (age + first_prep_us + 140LL < scan_ymin) &&
                           (age + first_prep_us + (int64_t)first_tx_us + 200LL < scan_fend) &&
                           (age + first_prep_us + (int64_t)est_tx_us + 500LL < scan_ymax);
        if (!can_use_cur && period_us > 4000u) {
            int64_t next_blank_us = blank_ts + (int64_t)period_us;
            int64_t rem_us = next_blank_us - now_us;
            int64_t wake_lead = has_xfade ? 1150LL : ((has_voice_arc || has_sub_fade) ? 980LL : (has_sub_ov ? 760LL : 520LL));
            if (tap_fx_active && wake_lead < 760LL) {
                wake_lead = 760LL;
            }
            if (wardrobe_active && wake_lead < 1080LL) {
                wake_lead = 1080LL;
            }
            int64_t flash_close_lead = wake_lead + (has_xfade ? 520LL : 340LL);
            if (rem_us > (wake_lead + 160LL) && rem_us < (int64_t)period_us) {
                /* TE 等待纯空窗保持 always_safe=true 让 Core 0 用 4KB 静态内部缓冲满速预读，至起飞前提前 240us 关闸零撞车 */
                if (rem_us > (flash_close_lead + 220LL)) {
                    atomic_store_explicit(&s_flash_window_until_us32, 0u, memory_order_release);
                    atomic_store_explicit(&s_flash_always_safe, true, memory_order_release);
                    wait_until_us(next_blank_us - flash_close_lead);
                }
                atomic_store_explicit(&s_flash_window_until_us32, 0u, memory_order_release);
                atomic_store_explicit(&s_flash_always_safe, false, memory_order_release);
                wait_until_us(next_blank_us - wake_lead);
                int64_t wdt = esp_timer_get_time() - now_us;
                if (wdt > 0) {
                    pre_te_wait_us = (uint32_t)wdt;
                }
            }
        }
    }

    atomic_store_explicit(&s_flash_window_until_us32, 0u, memory_order_release);
    atomic_store_explicit(&s_flash_always_safe, false, memory_order_release);
    if (has_xfade) {
        atomic_store_explicit(&s_xfade_frame_active, true, memory_order_release);
    }

    /* 3D 整数行直出（含构图垂直平移 base_delta=-128/+34/0）均走精确行级光栅追尾栅栏，
     * 避免思考态/回复态回退整帧互斥锁导致 Core 0 与 Core 1 串行腰斩为 30 FPS */
    const int32_t chase_delta = has_xfade ? xfade_cur_delta : base_delta;
    bool beam_chase = need_frame_lock &&
                      (mini_active || has_xfade || (w32 == 0u)) &&
                      botbod_avatar_is_beam_chase_active();
    bool frame_locked = false;
    if (need_frame_lock && !beam_chase) {
        frame_locked = botbod_avatar_lock_frame(20);
        if (!frame_locked) {
            if (has_xfade) {
                atomic_store_explicit(&s_xfade_frame_active, false, memory_order_release);
            }
            atomic_store_explicit(&s_flash_always_safe, true, memory_order_release);
            botbod_avatar_on_display_frame_done();
            return false;
        }
    }
    /* 无论双缓冲还是单缓冲均显式登记 Core 1 正在读 avatar_buf（与可选 blend_buf），并按源坐标放行跳过区 */
    bool reading_marked = true;
    botbod_avatar_mark_display_read(avatar_buf, true);
    if (has_xfade) {
        botbod_avatar_mark_display_read(blend_buf, true);
    }
    if (beam_chase) {
        int32_t init_safe_y = mini_active ? 0 : (req_y0 + chase_delta);
        if (init_safe_y < 0) init_safe_y = 0;
        if (init_safe_y > h) init_safe_y = h;
        botbod_avatar_update_display_read_y(avatar_buf, (uint32_t)init_safe_y);
    }

    uint32_t saved_seq = s_fctx.last_used_te_seq;
    uint32_t saved_ema = s_fctx.ema_wall_per_kb_us;
    memset(&s_fctx, 0, sizeof(s_fctx));
    s_fctx.last_used_te_seq = saved_seq;
    s_fctx.ema_wall_per_kb_us = saved_ema;
    s_fctx.te_wait_us = pre_te_wait_us;
    s_fctx.active = true;
    s_fctx.fast_60hz = fast_60;
    s_fctx.est_bytes = total_bytes;
    s_fctx.y_min = (uint16_t)req_y0;
    s_fctx.y_max = (uint16_t)req_y1;
    s_compositor_dma_mode = true;

    const size_t row_bytes = (size_t)w * 2u;
    uint32_t pure_render_us = 0u;
    int cur_buf = 0;

    for (int32_t y0 = req_y0; y0 <= req_y1; y0 += (int32_t)BOTBOD_DISP_STRIPE_H) {
        int32_t y1 = y0 + (int32_t)BOTBOD_DISP_STRIPE_H - 1;
        if (y1 > req_y1) y1 = req_y1;
        int32_t sh = y1 - y0 + 1;
        uint16_t *dst_stripe = (uint16_t *)s_stripe_buf[cur_buf];

        /* 首条带与尾 4 条窄圆弧条带裕量充裕开放给 Core 0 连续冲刺；双槽叠化与微缩托底期间保护读带防 PSRAM 争抢 */
        const bool protect_bus = has_xfade || mini_active || (w32 == 0u) || (y0 >= 32 && y0 < 352);
        if (protect_bus) {
            atomic_store_explicit(&s_psram_busy, true, memory_order_release);
        }
        int64_t tr0 = esp_timer_get_time();

        int32_t stripe_pad = 0;
        if (!has_xfade && w32 != 0u && w == (int32_t)BOTBOD_DISP_HOR_RES && h == (int32_t)BOTBOD_DISP_VER_RES) {
            /* 取本条带上下两端的最小圆屏黑边，确保覆盖本条带内所有可视圆弧像素且零切边 */
            uint8_t p0 = k_circle_xpad[y0];
            uint8_t p1 = k_circle_xpad[y1];
            stripe_pad = (p0 < p1) ? (int32_t)p0 : (int32_t)p1;
            if (y0 < 233 && y1 >= 233) {
                stripe_pad = 0;
            }
        }
        int32_t span_x0 = stripe_pad & ~1;
        int32_t span_x1 = (w - span_x0);
        int32_t span = span_x1 - span_x0;

#if CONFIG_IDF_TARGET_ESP32S3
        const bool use_pie32 = (!has_xfade && w32 != 0u && s_pie_blend32_ok && span > 0 && span <= 480);
        int roll_slot = 0;
        size_t blocks8 = (size_t)((span + 7) >> 3);
        if (use_pie32) {
            load_pie_row_span(s_pie_row[0], avatar_buf, y0 + base_delta, span_x0, span, w, h);
        }
#endif

        bool stripe_swapped = false;
        if (mini_active) {
            /* 回复态底部小精灵高清微缩合成（2x2 盒滤降采样 + 可选双槽叠化，完整露脸托底零盖头） */
            const bool wardrobe_hit =
                wardrobe_active && botbod_wardrobe_stripe_needs_overlay(y0, y1);
            const bool tap_hit =
                tap_fx_active && (y1 >= (int32_t)tap_fx_y - 68) && (y0 <= (int32_t)tap_fx_y + 68);
            const bool pill_hit =
                (pill_buf && pill_w > 0 && pill_h > 0 && y1 >= pill_y && y0 < pill_y + pill_h);
            const bool arc_hit =
                (s_home_arc_buf && s_home_arc_opa > 0u && s_home_arc_w > 0 && s_home_arc_h > 0 &&
                 y1 >= s_home_arc_y && y0 < s_home_arc_y + s_home_arc_h);
            const bool sub_hit =
                (has_sub_ov && y1 >= sub_draw_y && y0 < sub_draw_y + sub_h);
            const bool chrome_hit = (has_chrome_ov && y1 >= 10 && y0 <= 65);
            const bool has_overlays = wardrobe_hit || tap_hit || pill_hit || arc_hit || sub_hit || chrome_hit;

            render_mini_avatar_stripe(dst_stripe, w, h, y0, sh,
                                      avatar_buf, has_xfade ? xfade_cur_delta : base_delta,
                                      blend_buf, xfade_old_delta, blend_w32, has_xfade,
                                      mini_scale_q8, mini_cy, mini_act_y0, mini_act_y1);
            if (has_overlays) {
                if (wardrobe_hit) {
                    botbod_wardrobe_overlay_stripe(dst_stripe, w, y0, y1);
                }
                if (tap_hit || pill_hit || arc_hit || sub_hit) {
                    for (int32_t ly = 0; ly < sh; ++ly) {
                        int32_t sy = y0 + ly;
                        uint16_t *drow = dst_stripe + (size_t)ly * (size_t)w;
                        if (tap_hit) {
                            overlay_tap_fx_row_fast(drow, w, sy, tap_fx_x, tap_fx_y, tap_fx_age, tap_fx_combo);
                        }
                        if (pill_hit) {
                            overlay_pill_row_fast(drow, 0, w, sy, pill_buf, pill_x, pill_y, pill_w, pill_h);
                        }
                        if (arc_hit) {
                            overlay_voice_arc_row_fast(drow, w, sy, s_home_arc_buf, s_home_arc_x, s_home_arc_y,
                                                       s_home_arc_w, s_home_arc_h, s_home_arc_opa,
                                                       s_home_arc_row_x0, s_home_arc_row_x1);
                        }
                        if (sub_hit) {
                            overlay_home_sub_row_fast(drow, w, sy, sub_buf, sub_x, sub_draw_y, sub_w, sub_h);
                        }
                    }
                }
                if (chrome_hit) {
                    draw_reply_chrome_in_stripe(dst_stripe, w, y0, y1);
                }
            }
        } else if (has_xfade) {
            /* 两趟 1D 整条带零跳页大突发 + 128 位 PIE 硬件原地 32 级混色（0 额外 RAM）：
             * - 无叠层时直接调用 pie_blend32_swap_aligned16 一步直出大端 RGB565_BE，彻底免除条带二次字节序翻转；
             * - 存在指尖涟漪/顶栏胶囊/字幕叠层时调用 pie_blend32_aligned16，叠加后再统一翻转为大端字节序。 */
            const bool old_in_bounds = (y0 + xfade_old_delta >= 0 && y1 + xfade_old_delta < h);
            const bool cur_in_bounds = (y0 + xfade_cur_delta >= 0 && y1 + xfade_cur_delta < h);
            const bool wardrobe_hit =
                wardrobe_active && botbod_wardrobe_stripe_needs_overlay(y0, y1);
            const bool tap_hit =
                tap_fx_active && (y1 >= (int32_t)tap_fx_y - 68) && (y0 <= (int32_t)tap_fx_y + 68);
            const bool pill_hit =
                (pill_buf && pill_w > 0 && pill_h > 0 && y1 >= pill_y && y0 < pill_y + pill_h);
            const bool arc_hit =
                (s_home_arc_buf && s_home_arc_opa > 0u && s_home_arc_w > 0 && s_home_arc_h > 0 &&
                 y1 >= s_home_arc_y && y0 < s_home_arc_y + s_home_arc_h);
            const bool sub_hit =
                (has_sub_ov && y1 >= sub_draw_y && y0 < sub_draw_y + sub_h);
            const bool chrome_hit = (has_chrome_ov && y1 >= 10 && y0 <= 65);
            const bool has_overlays = wardrobe_hit || tap_hit || pill_hit || arc_hit || sub_hit || chrome_hit;
            const size_t stripe_bytes = (size_t)sh * row_bytes;
            const size_t total_px = (size_t)sh * (size_t)w;

            if (old_in_bounds) {
                const uint8_t *old_base = (const uint8_t *)(blend_buf + (size_t)(y0 + xfade_old_delta) * (size_t)w);
                pie_copy_bytes_fast((uint8_t *)dst_stripe, old_base, stripe_bytes);
            } else {
                for (int32_t ly = 0; ly < sh; ++ly) {
                    int32_t ya = y0 + ly + xfade_old_delta;
                    uint16_t *drow = dst_stripe + (size_t)ly * (size_t)w;
                    if (ya < 0 || ya >= h) {
                        memset(drow, 0, row_bytes);
                    } else {
                        pie_copy_bytes_fast((uint8_t *)drow, (const uint8_t *)(blend_buf + (size_t)ya * (size_t)w), row_bytes);
                    }
                }
            }

#if CONFIG_IDF_TARGET_ESP32S3
            if (cur_in_bounds && ((!has_overlays && s_pie_blend32_swap_ok) || s_pie_blend32_ok)) {
                const bool use_fused_swap = (!has_overlays && s_pie_blend32_swap_ok);
                uint16_t *tmp_chunk = &s_pie_row[0][0];
                const uint16_t *cur_base = avatar_buf + (size_t)(y0 + xfade_cur_delta) * (size_t)w;
                size_t pos = 0u;
                while (pos + 8u <= total_px) {
                    size_t chunk_px = total_px - pos;
                    if (chunk_px > 960u) {
                        chunk_px = 960u;
                    }
                    chunk_px &= ~(size_t)7u;
                    pie_copy_bytes_fast((uint8_t *)tmp_chunk, (const uint8_t *)(cur_base + pos), chunk_px * sizeof(uint16_t));
                    if (use_fused_swap) {
                        pie_blend32_swap_aligned16(dst_stripe + pos, dst_stripe + pos, tmp_chunk, chunk_px >> 3, blend_w32);
                    } else {
                        pie_blend32_aligned16(dst_stripe + pos, dst_stripe + pos, tmp_chunk, chunk_px >> 3, blend_w32);
                    }
                    pos += chunk_px;
                }
                if (pos < total_px) {
                    size_t rem_px = total_px - pos;
                    memcpy(tmp_chunk, cur_base + pos, rem_px * sizeof(uint16_t));
                    blend_inplace_rgb565_w32(dst_stripe + pos, tmp_chunk, rem_px, blend_w32);
                    if (use_fused_swap) {
                        swap_rgb565_scalar((uint8_t *)(dst_stripe + pos), rem_px);
                    }
                }
                stripe_swapped = use_fused_swap;
            } else
#endif
            {
                for (int32_t ly = 0; ly < sh; ++ly) {
                    int32_t yb = y0 + ly + xfade_cur_delta;
                    uint16_t *drow = dst_stripe + (size_t)ly * (size_t)w;
                    const uint16_t *rb = (yb >= 0 && yb < h) ? (avatar_buf + (size_t)yb * (size_t)w) : s_zero_row;
                    blend_inplace_rgb565_w32(drow, rb, (size_t)w, blend_w32);
                }
            }

            if (has_overlays) {
                if (wardrobe_hit) {
                    botbod_wardrobe_overlay_stripe(dst_stripe, w, y0, y1);
                }
                if (tap_hit || pill_hit || arc_hit || sub_hit) {
                    for (int32_t ly = 0; ly < sh; ++ly) {
                        int32_t sy = y0 + ly;
                        uint16_t *drow = dst_stripe + (size_t)ly * (size_t)w;
                        if (tap_fx_active) {
                            overlay_tap_fx_row_fast(drow, w, sy, tap_fx_x, tap_fx_y, tap_fx_age, tap_fx_combo);
                        }
                        overlay_pill_row_fast(drow, 0, w, sy, pill_buf, pill_x, pill_y, pill_w, pill_h);
                        overlay_voice_arc_row_fast(drow, w, sy, s_home_arc_buf, s_home_arc_x, s_home_arc_y,
                                                   s_home_arc_w, s_home_arc_h, s_home_arc_opa,
                                                   s_home_arc_row_x0, s_home_arc_row_x1);
                        if (sub_hit) {
                            overlay_home_sub_row_fast(drow, w, sy, sub_buf, sub_x, sub_draw_y, sub_w, sub_h);
                        }
                    }
                }
                if (chrome_hit) {
                    draw_reply_chrome_in_stripe(dst_stripe, w, y0, y1);
                }
            }
        } else {
            /* 两趟零跳页条带构建：先整条带突发拷完 avatar_buf（消除与叠层交替切页的 PSRAM 抖动），再做叠层混色 */
            const bool wardrobe_hit =
                wardrobe_active && botbod_wardrobe_stripe_needs_overlay(y0, y1);
            const bool tap_hit =
                tap_fx_active && (y1 >= (int32_t)tap_fx_y - 68) && (y0 <= (int32_t)tap_fx_y + 68);
            const bool pill_hit =
                (pill_buf && pill_w > 0 && pill_h > 0 && y1 >= pill_y && y0 < pill_y + pill_h);
            const bool arc_hit =
                (s_home_arc_buf && s_home_arc_opa > 0u && s_home_arc_w > 0 && s_home_arc_h > 0 &&
                 y1 >= s_home_arc_y && y0 < s_home_arc_y + s_home_arc_h);
            const bool sub_hit =
                (has_sub_ov && y1 >= sub_draw_y && y0 < sub_draw_y + sub_h);
            const bool chrome_hit = (has_chrome_ov && y1 >= 10 && y0 <= 65);
            const bool has_overlays = wardrobe_hit || tap_hit || pill_hit || arc_hit || sub_hit || chrome_hit;

            if (w32 == 0u && (y0 + base_delta >= 0) && (y1 + base_delta < h)) {
                const uint8_t *src_base = (const uint8_t *)(avatar_buf + (size_t)(y0 + base_delta) * (size_t)w);
                pie_copy_bytes_fast((uint8_t *)dst_stripe, src_base, (size_t)sh * row_bytes);
            } else {
                for (int32_t ly = 0; ly < sh; ++ly) {
                    int32_t sy = y0 + ly;
                    uint16_t *drow = dst_stripe + (size_t)ly * (size_t)w;
                    if (w32 == 0u) {
                        int32_t src_y = sy + base_delta;
                        if (src_y < 0 || src_y >= h) {
                            memset(drow, 0, row_bytes);
                        } else {
                            const uint8_t *srow = (const uint8_t *)(avatar_buf + (size_t)src_y * (size_t)w);
                            pie_copy_bytes_fast((uint8_t *)drow, srow, row_bytes);
                        }
                    } else {
                        if (span_x0 > 0) {
                            memset(drow, 0, (size_t)span_x0 * sizeof(uint16_t));
                            memset(drow + span_x1, 0, (size_t)(w - span_x1) * sizeof(uint16_t));
                        }
#if CONFIG_IDF_TARGET_ESP32S3
                        if (use_pie32) {
                            int next_slot = roll_slot ^ 1;
                            load_pie_row_span(s_pie_row[next_slot], avatar_buf, sy + base_delta + 1,
                                              span_x0, span, w, h);
                            uint16_t *dst_out = drow + span_x0;
                            if ((((uintptr_t)dst_out) & 15u) == 0u && (span_x0 + (int32_t)(blocks8 << 3) <= w)) {
                                /* 16B 对齐行零拷贝直写内部 DMA 条带 */
                                pie_blend32_aligned16(dst_out, s_pie_row[roll_slot],
                                                      s_pie_row[next_slot], blocks8, w32);
                            } else {
                                pie_blend32_aligned16(s_pie_row[roll_slot], s_pie_row[roll_slot],
                                                      s_pie_row[next_slot], blocks8, w32);
                                /* 4B 对齐内部 SRAM 极速 4 字展开写回，免函数调用与 SAR 现场开销 */
                                uint32_t *d32 = (uint32_t *)dst_out;
                                const uint32_t *s32 = (const uint32_t *)s_pie_row[roll_slot];
                                int32_t n32 = span >> 1;
                                int32_t k = 0;
                                for (; k + 4 <= n32; k += 4) {
                                    d32[k + 0] = s32[k + 0];
                                    d32[k + 1] = s32[k + 1];
                                    d32[k + 2] = s32[k + 2];
                                    d32[k + 3] = s32[k + 3];
                                }
                                for (; k < n32; ++k) {
                                    d32[k] = s32[k];
                                }
                                if ((span & 1) != 0) {
                                    dst_out[span - 1] = s_pie_row[roll_slot][span - 1];
                                }
                            }
                            roll_slot = next_slot;
                        } else
#endif
                        {
                            int32_t ya = sy + base_delta;
                            int32_t yb = ya + 1;
                            const uint16_t *ra = (ya >= 0 && ya < h) ? (avatar_buf + (size_t)ya * (size_t)w) : s_zero_row;
                            const uint16_t *rb = (yb >= 0 && yb < h) ? (avatar_buf + (size_t)yb * (size_t)w) : s_zero_row;
                            blend_rows_rgb565_w32_span(drow, ra, rb, span_x0, span_x1, w32);
                        }
                    }
                }
            }

            if (has_overlays) {
                if (wardrobe_hit) {
                    botbod_wardrobe_overlay_stripe(dst_stripe, w, y0, y1);
                }
                if (tap_hit || pill_hit || arc_hit || sub_hit) {
                    for (int32_t ly = 0; ly < sh; ++ly) {
                        int32_t sy = y0 + ly;
                        uint16_t *drow = dst_stripe + (size_t)ly * (size_t)w;
                        /* 60 FPS 零参考帧污染指尖星芒涟漪叠加（仅当 BBDV01 电影流播放且命中包围盒时执行，<35us） */
                        if (tap_hit) {
                            overlay_tap_fx_row_fast(drow, w, sy, tap_fx_x, tap_fx_y, tap_fx_age, tap_fx_combo);
                        }
                        /* 顶部胶囊（Toast / 系统提示）叠加：支持 pill_y < 0 顶部滑入裁剪 + 精确 r=20 圆角外角跳过 */
                        if (pill_hit) {
                            overlay_pill_row_fast(drow, 0, w, sy, pill_buf, pill_x, pill_y, pill_w, pill_h);
                        }
                        /* 右上角贴弧磨砂声波双胶囊叠加（零文字语音聆听/回复指示） */
                        if (arc_hit) {
                            overlay_voice_arc_row_fast(drow, w, sy, s_home_arc_buf, s_home_arc_x, s_home_arc_y,
                                                       s_home_arc_w, s_home_arc_h, s_home_arc_opa,
                                                       s_home_arc_row_x0, s_home_arc_row_x1);
                        }
                        /* 底部思考短词（无框纯白）或柔冷白 r=34 大圆角回复卡叠加 */
                        if (sub_hit) {
                            overlay_home_sub_row_fast(drow, w, sy, sub_buf, sub_x, sub_draw_y, sub_w, sub_h);
                        }
                    }
                }
                if (chrome_hit) {
                    draw_reply_chrome_in_stripe(dst_stripe, w, y0, y1);
                }
            }
        }
        /* 主页采用无文字无指示点纯净全屏显示（仅在横滑与设置/智能体页绘制页面指示点） */
        int64_t tr1 = esp_timer_get_time();
        /* 条带 PSRAM 读取完毕，立即释放总线给 Core 0 利用接下来 DMA 传输期工作，并推进光栅追尾安全行号！ */
        atomic_store_explicit(&s_psram_busy, false, memory_order_release);
        bool tail_flash_pending = (y1 >= req_y1);
        if (beam_chase) {
            int32_t next_safe_y;
            if (tail_flash_pending) {
                next_safe_y = h;
            } else if (mini_active) {
                uint32_t inv_q16 = (256u << 16) / (uint32_t)mini_scale_q8;
                int32_t mapped = (h / 2) + (int32_t)(((int64_t)(y1 + 1 - mini_cy) * (int64_t)inv_q16) >> 16) + chase_delta - 4;
                next_safe_y = (mapped > 0) ? mapped : 0;
            } else {
                next_safe_y = y1 + 1 + chase_delta;
            }
            if (next_safe_y < 0) next_safe_y = 0;
            if (next_safe_y > h) next_safe_y = h;
            botbod_avatar_update_display_read_y(avatar_buf, (uint32_t)next_safe_y);
        }
        /* 尾条已全部拷入内部 DMA SRAM：立刻解除读标记并放锁/放行唤醒 Core 0；
         * 而 s_flash_always_safe 推迟至尾条 draw_bitmap 之后再开，避免闪存读盘阻塞尾条 swap！ */
        if (tail_flash_pending) {
            if (has_xfade) {
                atomic_store_explicit(&s_xfade_frame_active, false, memory_order_release);
            }
            if (reading_marked) {
                reading_marked = false;
                botbod_avatar_mark_display_read(avatar_buf, false);
                if (has_xfade) {
                    botbod_avatar_mark_display_read(blend_buf, false);
                }
            }
            if (frame_locked) {
                frame_locked = false;
                botbod_avatar_unlock_frame();
                botbod_avatar_on_display_frame_done();
            } else if (beam_chase) {
                beam_chase = false;
                botbod_avatar_on_display_frame_done();
            }
        }
        uint32_t seg_r = (tr1 > tr0) ? (uint32_t)(tr1 - tr0) : 0u;
        pure_render_us += seg_r;

        size_t pixels = (size_t)w * (size_t)sh;
        if (!stripe_swapped) {
            swap_rgb565_sram_fast((uint8_t *)dst_stripe, pixels);
        }
        int64_t ts1 = esp_timer_get_time();
        uint32_t seg_sw = (!stripe_swapped && ts1 > tr1) ? (uint32_t)(ts1 - tr1) : 0u;
        s_fctx.swap_us += seg_sw;
        s_fctx.actual_bytes += (uint32_t)(pixels * 2u);

        uint32_t prev_te = s_fctx.te_wait_us;
        if (s_fctx.stripe_idx == 0u) {
            align_frame_start_to_te(fast_60, (uint16_t)req_y0, (uint16_t)req_y1,
                                    (uint32_t)first_tx_us, (uint32_t)est_tx_us);
        } else {
            /* 仅在非叠化帧的 DMA 传输空窗开放 Core 0 3KB Flash 预读；双槽叠化与变装叠层期间均禁开，防止总线抢占引发撕裂 */
            if (!has_xfade && s_fctx.dma_inflight && y1 < req_y1) {
                if (!wardrobe_active && !tap_fx_active) {
                    int32_t inf_h = s_fctx.inflight_y2 - s_fctx.inflight_y1 + 1;
                    uint32_t inf_tx = (inf_h > 0)
                                          ? (uint32_t)(((uint64_t)w * (uint64_t)inf_h * 2ULL * 2440000ULL) / (uint64_t)qhz)
                                          : 0u;
                    if (inf_tx > 250u) {
                        uint32_t safe_until = (uint32_t)(s_fctx.inflight_start_us + (int64_t)(inf_tx - 210u));
                        if (safe_until == 0u) safe_until = 1u;
                        atomic_store_explicit(&s_flash_window_until_us32, safe_until, memory_order_release);
                    }
                }
            }
            wait_compositor_dma_idle();
            atomic_store_explicit(&s_flash_window_until_us32, 0u, memory_order_release);
        }
        if (!fast_60 && s_te.enabled) {
            te_read_snapshot(&blank_ts, &seq, &period_us, &blank_us);
            active_us = (period_us > blank_us + 1000u) ? (period_us - blank_us) : (period_us - 500u);
            int32_t guard_y = y1 + BOTBOD_CHASE_MARGIN_LINES;
            if (guard_y > h) guard_y = h;
            int64_t target_us = s_fctx.frame_te_base_us + (int64_t)blank_us +
                                ((int64_t)guard_y * (int64_t)active_us) / (int64_t)h;
            int64_t now_us = esp_timer_get_time();
            if (now_us < target_us && (target_us - now_us) < (int64_t)period_us) {
                wait_until_us(target_us);
                int64_t wdt = esp_timer_get_time() - now_us;
                if (wdt > 0) s_fctx.te_wait_us += (uint32_t)wdt;
            }
        }
        s_fctx.stripe_idx++;

        uint32_t tidx = s_fctx.cur_stripe_cnt;
        if (tidx < BOTBOD_DISP_MAX_TRACE_STRIPES) {
            botbod_stripe_trace_t *tr = &s_fctx.cur_stripes[tidx];
            tr->x1 = 0;
            tr->y1 = (int16_t)y0;
            tr->x2 = (int16_t)(w - 1);
            tr->y2 = (int16_t)y1;
            tr->render_us = seg_r;
            tr->fwait_us = 0u;
            tr->swap_us = seg_sw;
            tr->te_us = s_fctx.te_wait_us - prev_te;
            tr->tx_us = 0u;
            tr->tear = 0u;
            s_fctx.cur_stripe_cnt = tidx + 1u;
        }
        (void)xSemaphoreTake(s_dma_done_sem, 0);
        s_fctx.inflight_y1 = y0;
        s_fctx.inflight_y2 = y1;
        s_fctx.inflight_trace_idx = tidx;
        s_fctx.inflight_start_us = esp_timer_get_time();
        if (s_fctx.first_tx_start_us == 0) {
            s_fctx.first_tx_start_us = s_fctx.inflight_start_us;
        }
        s_fctx.dma_inflight = true;

        esp_err_t ret = esp_lcd_panel_draw_bitmap(s_panel, 0, y0, w, y1 + 1, dst_stripe);
        if (ret != ESP_OK) {
            s_fctx.dma_inflight = false;
            xSemaphoreGive(s_dma_done_sem);
        }
        if (tail_flash_pending) {
            atomic_store_explicit(&s_flash_window_until_us32, 0u, memory_order_release);
            atomic_store_explicit(&s_flash_always_safe, true, memory_order_release);
        }
        cur_buf ^= 1;
    }

    if (has_xfade) {
        atomic_store_explicit(&s_xfade_frame_active, false, memory_order_release);
    }
    atomic_store_explicit(&s_flash_window_until_us32, 0u, memory_order_release);
    atomic_store_explicit(&s_flash_always_safe, true, memory_order_release);
    if (reading_marked) {
        reading_marked = false;
        botbod_avatar_mark_display_read(avatar_buf, false);
        if (has_xfade) {
            botbod_avatar_mark_display_read(blend_buf, false);
        }
    }
    if (frame_locked) {
        frame_locked = false;
        botbod_avatar_unlock_frame();
        botbod_avatar_on_display_frame_done();
    } else if (beam_chase) {
        beam_chase = false;
        botbod_avatar_update_display_read_y(avatar_buf, (uint32_t)h);
        botbod_avatar_on_display_frame_done();
    }
    finish_compositor_frame(pure_render_us, false);
    return true;
}

bool botbod_disp_present_home_q8(const uint16_t *avatar_buf, int32_t offset_y_q8,
                                 int32_t req_y0, int32_t req_y1,
                                 const uint16_t *pill_buf, int32_t pill_x, int32_t pill_y,
                                 int32_t pill_w, int32_t pill_h,
                                 const uint16_t *sub_buf, int32_t sub_x, int32_t sub_y,
                                 int32_t sub_w, int32_t sub_h) {
    return botbod_disp_present_home_blend_q8(avatar_buf, offset_y_q8, NULL, 0, 32u,
                                             req_y0, req_y1,
                                             pill_buf, pill_x, pill_y, pill_w, pill_h,
                                             sub_buf, sub_x, sub_y, sub_w, sub_h);
}

bool botbod_disp_present_home(const uint16_t *avatar_buf, int32_t offset_y,
                              int32_t req_y0, int32_t req_y1,
                              const uint16_t *pill_buf, int32_t pill_x, int32_t pill_y,
                              int32_t pill_w, int32_t pill_h,
                              const uint16_t *sub_buf, int32_t sub_x, int32_t sub_y,
                              int32_t sub_w, int32_t sub_h) {
    return botbod_disp_present_home_q8(avatar_buf, offset_y * 256, req_y0, req_y1,
                                       pill_buf, pill_x, pill_y, pill_w, pill_h,
                                       sub_buf, sub_x, sub_y, sub_w, sub_h);
}

/* 非主页纯净背景 + 顶部胶囊 60 FPS 直出：严格屏蔽主页构图偏移、微缩托底、声波双胶囊与顶栏柔光晕，彻底杜绝跨页泄漏 */
bool botbod_disp_present_bg_pill(const uint16_t *bg_buf,
                                 int32_t req_y0, int32_t req_y1,
                                 const uint16_t *pill_buf, int32_t pill_x, int32_t pill_y,
                                 int32_t pill_w, int32_t pill_h) {
    int32_t saved_shift = s_home_compose_shift_y;
    uint16_t saved_mini_scale = s_home_avatar_scale_q8;
    int32_t saved_mini_cy = s_home_avatar_cy;
    uint8_t saved_arc_opa = s_home_arc_opa;
    bool saved_chrome_vis = s_home_reply_chrome_vis;
    uint8_t saved_chrome_opa = s_home_reply_chrome_opa;
    uint8_t saved_sub_opa = s_home_sub_opa;
    int32_t saved_sub_dy = s_home_sub_dy;
    bool saved_wd_sup = s_suppress_home_wardrobe;
    s_home_compose_shift_y = 0;
    s_home_avatar_scale_q8 = 256u;
    s_home_avatar_cy = 233;
    s_home_arc_opa = 0u;
    s_home_reply_chrome_vis = false;
    s_home_reply_chrome_opa = 0u;
    s_home_sub_opa = 0u;
    s_home_sub_dy = 0;
    s_suppress_home_wardrobe = true;
    bool ok = botbod_disp_present_home_blend_q8(bg_buf, 0, NULL, 0, 32u,
                                                req_y0, req_y1,
                                                pill_buf, pill_x, pill_y, pill_w, pill_h,
                                                NULL, 0, 0, 0, 0);
    s_home_compose_shift_y = saved_shift;
    s_home_avatar_scale_q8 = saved_mini_scale;
    s_home_avatar_cy = saved_mini_cy;
    s_home_arc_opa = saved_arc_opa;
    s_home_reply_chrome_vis = saved_chrome_vis;
    s_home_reply_chrome_opa = saved_chrome_opa;
    s_home_sub_opa = saved_sub_opa;
    s_home_sub_dy = saved_sub_dy;
    s_suppress_home_wardrobe = saved_wd_sup;
    return ok;
}

/* 顶层模态弹窗（高危审批卡 / 80 MHz 试运行框）60 FPS 双程入场/退场硬件双条带直出合成器 */
bool botbod_disp_present_modal_ex(const uint16_t *bg_buf, const uint16_t *card_buf,
                                  int32_t card_x, int32_t card_y,
                                  int32_t card_w, int32_t card_h,
                                  int32_t card_radius,
                                  uint8_t card_opa, uint8_t bg_dim_q8,
                                  int32_t req_y0, int32_t req_y1) {
    if (!bg_buf || !card_buf || card_w <= 0 || card_h <= 0 ||
        !s_panel || !s_stripe_buf[0] || !s_stripe_buf[1]) {
        return false;
    }
    const int32_t w = (int32_t)s_hor_res;
    const int32_t h = (int32_t)s_ver_res;

    if (req_y0 < 0) req_y0 = 0;
    if (req_y1 >= h) req_y1 = h - 1;
    req_y0 &= ~1;
    req_y1 |= 1;
    if (req_y1 >= h) req_y1 = h - 1;
    if (req_y0 > req_y1) {
        req_y0 = 0;
        req_y1 = h - 1;
    }
    const int32_t req_h = req_y1 - req_y0 + 1;
    const uint32_t card_w32 = (card_opa >= 250u) ? 32u : (((uint32_t)card_opa * 32u + 128u) >> 8);
    const uint32_t dim_w32 = (bg_dim_q8 <= 4u) ? 0u : (((uint32_t)bg_dim_q8 * 32u + 128u) >> 8);

    wait_compositor_dma_idle();

    int64_t blank_ts = 0;
    uint32_t seq = 0, period_us = 0, blank_us = 0;
    te_read_snapshot(&blank_ts, &seq, &period_us, &blank_us);
    uint32_t active_us = (period_us > blank_us + 1000u) ? (period_us - blank_us) : (period_us - 500u);
    uint32_t qhz = s_qspi_hz ? s_qspi_hz : 40000000u;
    uint32_t total_bytes = (uint32_t)w * (uint32_t)req_h * 2u;
    uint32_t first_lines = (req_h < (int32_t)BOTBOD_DISP_STRIPE_H) ? (uint32_t)req_h : BOTBOD_DISP_STRIPE_H;
    uint64_t est_tx_us = ((uint64_t)total_bytes * 2440000ULL) / (uint64_t)qhz;
    if (dim_w32 > 0u || (card_w32 > 0u && card_w32 < 32u)) {
        est_tx_us += 900ULL;
    }
    uint64_t first_tx_us = ((uint64_t)w * first_lines * 2ULL * 2440000ULL) / (uint64_t)qhz +
                           ((qhz >= 60000000u) ? 80ULL : 180ULL);
    int64_t scan_reach_first = (int64_t)blank_us +
                               ((int64_t)(req_y0 + (int32_t)first_lines - 1) * (int64_t)active_us) / (int64_t)h;
    bool fast_60 = (est_tx_us * 100ULL < (uint64_t)period_us * 88ULL) &&
                   ((int64_t)first_tx_us + 200LL < scan_reach_first);

    uint32_t saved_seq = s_fctx.last_used_te_seq;
    uint32_t saved_ema = s_fctx.ema_wall_per_kb_us;
    memset(&s_fctx, 0, sizeof(s_fctx));
    s_fctx.last_used_te_seq = saved_seq;
    s_fctx.ema_wall_per_kb_us = saved_ema;
    s_fctx.active = true;
    s_fctx.fast_60hz = fast_60;
    s_fctx.est_bytes = total_bytes;
    s_fctx.y_min = (uint16_t)req_y0;
    s_fctx.y_max = (uint16_t)req_y1;
    s_compositor_dma_mode = true;

    const size_t row_bytes = (size_t)w * 2u;
    uint32_t pure_render_us = 0u;
    int cur_buf = 0;

    for (int32_t y0 = req_y0; y0 <= req_y1; y0 += (int32_t)BOTBOD_DISP_STRIPE_H) {
        int32_t y1 = y0 + (int32_t)BOTBOD_DISP_STRIPE_H - 1;
        if (y1 > req_y1) y1 = req_y1;
        int32_t sh = y1 - y0 + 1;
        uint16_t *dst_stripe = (uint16_t *)s_stripe_buf[cur_buf];

        int64_t tr0 = esp_timer_get_time();
        for (int32_t ly = 0; ly < sh; ++ly) {
            int32_t sy = y0 + ly;
            uint16_t *drow = dst_stripe + (size_t)ly * (size_t)w;
            const uint16_t *bg_row = bg_buf + (size_t)sy * (size_t)w;

            if (card_w32 > 0u && sy >= card_y && sy < card_y + card_h) {
                int32_t cy = sy - card_y;
                int32_t trim = 0;
                if (card_radius >= 30) {
                    if (cy < 34) trim = k_modal_r34_trim[cy];
                    else if (card_h - 1 - cy < 34) trim = k_modal_r34_trim[card_h - 1 - cy];
                } else if (card_radius >= 27) {
                    if (cy < 28) trim = k_card_r28_trim[cy];
                    else if (card_h - 1 - cy < 28) trim = k_card_r28_trim[card_h - 1 - cy];
                } else if (card_radius >= 24) {
                    if (cy < 26) trim = k_modal_r26_trim[cy];
                    else if (card_h - 1 - cy < 26) trim = k_modal_r26_trim[card_h - 1 - cy];
                } else if (card_radius >= 16) {
                    if (cy < 20) trim = k_pill_r20_trim[cy];
                    else if (card_h - 1 - cy < 20) trim = k_pill_r20_trim[card_h - 1 - cy];
                } else if (card_radius >= 8) {
                    if (cy < 12) trim = k_sub_r12_trim[cy];
                    else if (card_h - 1 - cy < 12) trim = k_sub_r12_trim[card_h - 1 - cy];
                }
                int32_t x_start = card_x + trim;
                int32_t x_end = card_x + card_w - trim;
                if (x_start < 0) x_start = 0;
                if (x_end > w) x_end = w;
                const uint16_t *crow = card_buf + (size_t)cy * (size_t)card_w;
                if (x_end > x_start && trim > 0) {
                    while (x_start < x_end && crow[x_start - card_x] == 0u) {
                        x_start++;
                    }
                    while (x_end > x_start && crow[x_end - 1 - card_x] == 0u) {
                        x_end--;
                    }
                }
                if (x_end > x_start) {
                    if (card_w32 >= 32u) {
                        /* 全不透明卡片三段无重叠拷贝（仅对两侧背景按需压暗），零额外开销 */
                        if (x_start > 0) {
                            pie_copy_bytes_fast((uint8_t *)drow, (const uint8_t *)bg_row,
                                                (size_t)x_start * sizeof(uint16_t));
                            if (dim_w32 > 0u) {
                                blend_row_sram_w32_fast(drow, s_zero_row, x_start, dim_w32);
                            }
                        }
                        const uint8_t *csrc = (const uint8_t *)(crow + (size_t)(x_start - card_x));
                        pie_copy_bytes_fast((uint8_t *)(drow + x_start), csrc,
                                            (size_t)(x_end - x_start) * sizeof(uint16_t));
                        if (x_end < w) {
                            pie_copy_bytes_fast((uint8_t *)(drow + x_end),
                                                (const uint8_t *)(bg_row + x_end),
                                                (size_t)(w - x_end) * sizeof(uint16_t));
                            if (dim_w32 > 0u) {
                                blend_row_sram_w32_fast(drow + x_end, s_zero_row, w - x_end, dim_w32);
                            }
                        }
                    } else {
                        /* 半透明淡入/淡出：整行背景先同步压暗/亮回，再 128 位 PIE 将卡片混入圆角区间 */
                        pie_copy_bytes_fast((uint8_t *)drow, (const uint8_t *)bg_row, row_bytes);
                        if (dim_w32 > 0u) {
                            blend_row_sram_w32_fast(drow, s_zero_row, w, dim_w32);
                        }
                        blend_row_sram_w32_fast(drow + x_start,
                                                crow + (size_t)(x_start - card_x),
                                                x_end - x_start, card_w32);
                    }
                } else {
                    pie_copy_bytes_fast((uint8_t *)drow, (const uint8_t *)bg_row, row_bytes);
                    if (dim_w32 > 0u) {
                        blend_row_sram_w32_fast(drow, s_zero_row, w, dim_w32);
                    }
                }
            } else {
                pie_copy_bytes_fast((uint8_t *)drow, (const uint8_t *)bg_row, row_bytes);
                if (dim_w32 > 0u) {
                    blend_row_sram_w32_fast(drow, s_zero_row, w, dim_w32);
                }
            }
        }
        int64_t tr1 = esp_timer_get_time();
        uint32_t seg_r = (tr1 > tr0) ? (uint32_t)(tr1 - tr0) : 0u;
        pure_render_us += seg_r;

        size_t pixels = (size_t)w * (size_t)sh;
        swap_rgb565_sram_fast((uint8_t *)dst_stripe, pixels);
        int64_t ts1 = esp_timer_get_time();
        uint32_t seg_sw = (ts1 > tr1) ? (uint32_t)(ts1 - tr1) : 0u;
        s_fctx.swap_us += seg_sw;
        s_fctx.actual_bytes += (uint32_t)(pixels * 2u);

        uint32_t prev_te = s_fctx.te_wait_us;
        if (s_fctx.stripe_idx == 0u) {
            align_frame_start_to_te(fast_60, (uint16_t)req_y0, (uint16_t)req_y1,
                                    (uint32_t)first_tx_us, (uint32_t)est_tx_us);
        } else {
            wait_compositor_dma_idle();
        }
        if (!fast_60 && s_te.enabled) {
            te_read_snapshot(&blank_ts, &seq, &period_us, &blank_us);
            active_us = (period_us > blank_us + 1000u) ? (period_us - blank_us) : (period_us - 500u);
            int32_t guard_y = y1 + BOTBOD_CHASE_MARGIN_LINES;
            if (guard_y > h) guard_y = h;
            int64_t target_us = s_fctx.frame_te_base_us + (int64_t)blank_us +
                                ((int64_t)guard_y * (int64_t)active_us) / (int64_t)h;
            int64_t now_us = esp_timer_get_time();
            if (now_us < target_us && (target_us - now_us) < (int64_t)period_us) {
                wait_until_us(target_us);
                int64_t wdt = esp_timer_get_time() - now_us;
                if (wdt > 0) s_fctx.te_wait_us += (uint32_t)wdt;
            }
        }
        s_fctx.stripe_idx++;

        uint32_t tidx = s_fctx.cur_stripe_cnt;
        if (tidx < BOTBOD_DISP_MAX_TRACE_STRIPES) {
            botbod_stripe_trace_t *tr = &s_fctx.cur_stripes[tidx];
            tr->x1 = 0;
            tr->y1 = (int16_t)y0;
            tr->x2 = (int16_t)(w - 1);
            tr->y2 = (int16_t)y1;
            tr->render_us = seg_r;
            tr->fwait_us = 0u;
            tr->swap_us = seg_sw;
            tr->te_us = s_fctx.te_wait_us - prev_te;
            tr->tx_us = 0u;
            tr->tear = 0u;
            s_fctx.cur_stripe_cnt = tidx + 1u;
        }
        (void)xSemaphoreTake(s_dma_done_sem, 0);
        s_fctx.inflight_y1 = y0;
        s_fctx.inflight_y2 = y1;
        s_fctx.inflight_trace_idx = tidx;
        s_fctx.inflight_start_us = esp_timer_get_time();
        if (s_fctx.first_tx_start_us == 0) {
            s_fctx.first_tx_start_us = s_fctx.inflight_start_us;
        }
        s_fctx.dma_inflight = true;

        esp_err_t ret = esp_lcd_panel_draw_bitmap(s_panel, 0, y0, w, y1 + 1, dst_stripe);
        if (ret != ESP_OK) {
            s_fctx.dma_inflight = false;
            xSemaphoreGive(s_dma_done_sem);
        }
        cur_buf ^= 1;
    }

    finish_compositor_frame(pure_render_us, false);
    return true;
}

bool botbod_disp_present_modal(const uint16_t *bg_buf, const uint16_t *card_buf,
                               int32_t card_x, int32_t card_y,
                               int32_t card_w, int32_t card_h,
                               int32_t card_radius,
                               int32_t req_y0, int32_t req_y1) {
    return botbod_disp_present_modal_ex(bg_buf, card_buf, card_x, card_y, card_w, card_h,
                                        card_radius, 255u, 0u, req_y0, req_y1);
}

/* 全屏 60 FPS 硬件双条带转场合成器（上滑快捷面板 / 下滑历史对话 / 笔记与滑条淡入淡出 / 设置一二级子页视差推拉）：
 * 完全复用现成双页 PSRAM 快照池与 128 位 PIE 引擎，彻底告别 LVGL 466x466 全屏离屏透明软混低帧跳动！ */
bool botbod_disp_present_transition(const uint16_t *from_buf, const uint16_t *to_buf,
                                    botbod_disp_trans_kind_t kind, uint8_t prog_q8) {
    if (!from_buf || !to_buf || !s_panel || !s_stripe_buf[0] || !s_stripe_buf[1]) {
        return false;
    }
    const int32_t w = (int32_t)s_hor_res;
    const int32_t h = (int32_t)s_ver_res;
    if (w <= 0 || h <= 0 || w > (int32_t)BOTBOD_DISP_HOR_RES) {
        return false;
    }

    wait_compositor_dma_idle();

    int64_t blank_ts = 0;
    uint32_t seq = 0, period_us = 0, blank_us = 0;
    te_read_snapshot(&blank_ts, &seq, &period_us, &blank_us);
    uint32_t active_us = (period_us > blank_us + 1000u) ? (period_us - blank_us) : (period_us - 500u);
    uint32_t qhz = s_qspi_hz ? s_qspi_hz : 40000000u;
    uint32_t total_bytes = (uint32_t)w * (uint32_t)h * 2u;
    uint64_t est_tx_us = ((uint64_t)total_bytes * 2440000ULL) / (uint64_t)qhz + 950ULL;
    uint64_t first_tx_us = ((uint64_t)BOTBOD_DISP_STRIPE_BYTES * 2440000ULL) / (uint64_t)qhz + 180ULL;
    int64_t scan_reach_first = (int64_t)blank_us +
                               ((int64_t)(BOTBOD_DISP_STRIPE_H - 1u) * (int64_t)active_us) / (int64_t)h;
    bool fast_60 = (est_tx_us * 100ULL < (uint64_t)period_us * 88ULL) &&
                   ((int64_t)first_tx_us + 200LL < scan_reach_first);

    uint32_t saved_seq = s_fctx.last_used_te_seq;
    uint32_t saved_ema = s_fctx.ema_wall_per_kb_us;
    memset(&s_fctx, 0, sizeof(s_fctx));
    s_fctx.last_used_te_seq = saved_seq;
    s_fctx.ema_wall_per_kb_us = saved_ema;
    s_fctx.active = true;
    s_fctx.fast_60hz = fast_60;
    s_fctx.est_bytes = total_bytes;
    s_fctx.y_min = 0u;
    s_fctx.y_max = (uint16_t)(h - 1);
    s_compositor_dma_mode = true;

    const size_t row_bytes = (size_t)w * 2u;
    const int32_t p = (int32_t)prog_q8;
    const int32_t inv_p = 255 - p;
    uint32_t pure_render_us = 0u;
    int cur_buf = 0;

    /* 预计算各转场模式的几何边界与 32 级 PIE 权重 */
    int32_t split_y = 0;
    int32_t split_x = 0;
    int32_t par_x = 0;
    int32_t lift_dy = 0;
    uint32_t dim_w32 = 0u;
    uint32_t fade_w32 = 0u;

    switch (kind) {
        case BOTBOD_TRANS_SLIDE_UP:
            split_y = h - ((p * h + 128) >> 8);
            if (split_y < 0) split_y = 0;
            if (split_y > h) split_y = h;
            dim_w32 = (uint32_t)((p * 16) >> 8);
            break;
        case BOTBOD_TRANS_EXIT_DOWN:
            split_y = (p * h + 128) >> 8;
            if (split_y < 0) split_y = 0;
            if (split_y > h) split_y = h;
            dim_w32 = (uint32_t)((inv_p * 16) >> 8);
            break;
        case BOTBOD_TRANS_SLIDE_DOWN:
            split_y = (p * h + 128) >> 8;
            if (split_y < 0) split_y = 0;
            if (split_y > h) split_y = h;
            dim_w32 = (uint32_t)((p * 16) >> 8);
            break;
        case BOTBOD_TRANS_EXIT_UP:
            split_y = h - ((p * h + 128) >> 8);
            if (split_y < 0) split_y = 0;
            if (split_y > h) split_y = h;
            dim_w32 = (uint32_t)((inv_p * 16) >> 8);
            break;
        case BOTBOD_TRANS_PUSH_LEFT:
            split_x = (w - ((p * w + 128) >> 8)) & ~1;
            if (split_x < 0) split_x = 0;
            if (split_x > w) split_x = w;
            par_x = (p * w) >> 10;
            if (par_x + split_x > w) par_x = w - split_x;
            dim_w32 = (uint32_t)((p * 18) >> 8);
            break;
        case BOTBOD_TRANS_POP_RIGHT:
            split_x = ((p * w + 128) >> 8) & ~1;
            if (split_x < 0) split_x = 0;
            if (split_x > w) split_x = w;
            par_x = (inv_p * w) >> 10;
            if (par_x + split_x > w) par_x = w - split_x;
            dim_w32 = (uint32_t)((inv_p * 18) >> 8);
            break;
        case BOTBOD_TRANS_FADE_LIFT:
            fade_w32 = (p >= 251) ? 32u : (uint32_t)((p * 32 + 128) >> 8);
            lift_dy = (inv_p * 28 + 128) >> 8;
            break;
        case BOTBOD_TRANS_FADE_DROP:
            fade_w32 = (p >= 251) ? 0u : (uint32_t)((inv_p * 32 + 128) >> 8);
            lift_dy = (p * 28 + 128) >> 8;
            break;
        default:
            break;
    }

    for (int32_t y0 = 0; y0 < h; y0 += (int32_t)BOTBOD_DISP_STRIPE_H) {
        int32_t y1 = y0 + (int32_t)BOTBOD_DISP_STRIPE_H - 1;
        if (y1 >= h) y1 = h - 1;
        int32_t sh = y1 - y0 + 1;
        uint16_t *dst_stripe = (uint16_t *)s_stripe_buf[cur_buf];

        int64_t tr0 = esp_timer_get_time();
        for (int32_t ly = 0; ly < sh; ++ly) {
            int32_t sy = y0 + ly;
            uint16_t *drow = dst_stripe + (size_t)ly * (size_t)w;
            switch (kind) {
                case BOTBOD_TRANS_SLIDE_UP:
                    if (sy < split_y) {
                        pie_copy_bytes_fast((uint8_t *)drow,
                                            (const uint8_t *)(from_buf + (size_t)sy * (size_t)w),
                                            row_bytes);
                        if (dim_w32 > 0u) {
                            blend_row_sram_w32_fast(drow, s_zero_row, w, dim_w32);
                        }
                    } else {
                        int32_t ty = sy - split_y;
                        pie_copy_bytes_fast((uint8_t *)drow,
                                            (const uint8_t *)(to_buf + (size_t)ty * (size_t)w),
                                            row_bytes);
                    }
                    break;
                case BOTBOD_TRANS_EXIT_DOWN:
                    if (sy < split_y) {
                        pie_copy_bytes_fast((uint8_t *)drow,
                                            (const uint8_t *)(to_buf + (size_t)sy * (size_t)w),
                                            row_bytes);
                        if (dim_w32 > 0u) {
                            blend_row_sram_w32_fast(drow, s_zero_row, w, dim_w32);
                        }
                    } else {
                        int32_t fy = sy - split_y;
                        pie_copy_bytes_fast((uint8_t *)drow,
                                            (const uint8_t *)(from_buf + (size_t)fy * (size_t)w),
                                            row_bytes);
                    }
                    break;
                case BOTBOD_TRANS_SLIDE_DOWN:
                    if (sy < split_y) {
                        int32_t ty = sy + (h - split_y);
                        pie_copy_bytes_fast((uint8_t *)drow,
                                            (const uint8_t *)(to_buf + (size_t)ty * (size_t)w),
                                            row_bytes);
                    } else {
                        pie_copy_bytes_fast((uint8_t *)drow,
                                            (const uint8_t *)(from_buf + (size_t)sy * (size_t)w),
                                            row_bytes);
                        if (dim_w32 > 0u) {
                            blend_row_sram_w32_fast(drow, s_zero_row, w, dim_w32);
                        }
                    }
                    break;
                case BOTBOD_TRANS_EXIT_UP:
                    if (sy < split_y) {
                        int32_t fy = sy + (h - split_y);
                        pie_copy_bytes_fast((uint8_t *)drow,
                                            (const uint8_t *)(from_buf + (size_t)fy * (size_t)w),
                                            row_bytes);
                    } else {
                        pie_copy_bytes_fast((uint8_t *)drow,
                                            (const uint8_t *)(to_buf + (size_t)sy * (size_t)w),
                                            row_bytes);
                        if (dim_w32 > 0u) {
                            blend_row_sram_w32_fast(drow, s_zero_row, w, dim_w32);
                        }
                    }
                    break;
                case BOTBOD_TRANS_PUSH_LEFT:
                    if (split_x > 0) {
                        pie_copy_bytes_fast((uint8_t *)drow,
                                            (const uint8_t *)(from_buf + (size_t)sy * (size_t)w + par_x),
                                            (size_t)split_x * sizeof(uint16_t));
                        if (dim_w32 > 0u) {
                            blend_row_sram_w32_fast(drow, s_zero_row, split_x, dim_w32);
                        }
                    }
                    if (split_x < w) {
                        pie_copy_bytes_fast((uint8_t *)(drow + split_x),
                                            (const uint8_t *)(to_buf + (size_t)sy * (size_t)w),
                                            (size_t)(w - split_x) * sizeof(uint16_t));
                    }
                    break;
                case BOTBOD_TRANS_POP_RIGHT:
                    if (split_x > 0) {
                        pie_copy_bytes_fast((uint8_t *)drow,
                                            (const uint8_t *)(to_buf + (size_t)sy * (size_t)w + par_x),
                                            (size_t)split_x * sizeof(uint16_t));
                        if (dim_w32 > 0u) {
                            blend_row_sram_w32_fast(drow, s_zero_row, split_x, dim_w32);
                        }
                    }
                    if (split_x < w) {
                        pie_copy_bytes_fast((uint8_t *)(drow + split_x),
                                            (const uint8_t *)(from_buf + (size_t)sy * (size_t)w),
                                            (size_t)(w - split_x) * sizeof(uint16_t));
                    }
                    break;
                case BOTBOD_TRANS_FADE_LIFT: {
                    int32_t ty = sy - lift_dy;
                    if (fade_w32 >= 32u && ty >= 0 && ty < h) {
                        pie_copy_bytes_fast((uint8_t *)drow,
                                            (const uint8_t *)(to_buf + (size_t)ty * (size_t)w),
                                            row_bytes);
                    } else {
                        pie_copy_bytes_fast((uint8_t *)drow,
                                            (const uint8_t *)(from_buf + (size_t)sy * (size_t)w),
                                            row_bytes);
                        if (fade_w32 > 0u && ty >= 0 && ty < h) {
                            blend_row_sram_w32_fast(drow, to_buf + (size_t)ty * (size_t)w, w, fade_w32);
                        }
                    }
                    break;
                }
                case BOTBOD_TRANS_FADE_DROP: {
                    int32_t fy = sy - lift_dy;
                    pie_copy_bytes_fast((uint8_t *)drow,
                                        (const uint8_t *)(to_buf + (size_t)sy * (size_t)w),
                                        row_bytes);
                    if (fade_w32 >= 32u && fy >= 0 && fy < h) {
                        pie_copy_bytes_fast((uint8_t *)drow,
                                            (const uint8_t *)(from_buf + (size_t)fy * (size_t)w),
                                            row_bytes);
                    } else if (fade_w32 > 0u && fy >= 0 && fy < h) {
                        blend_row_sram_w32_fast(drow, from_buf + (size_t)fy * (size_t)w, w, fade_w32);
                    }
                    break;
                }
                default:
                    pie_copy_bytes_fast((uint8_t *)drow,
                                        (const uint8_t *)(to_buf + (size_t)sy * (size_t)w),
                                        row_bytes);
                    break;
            }
        }
        int64_t tr1 = esp_timer_get_time();
        uint32_t seg_r = (tr1 > tr0) ? (uint32_t)(tr1 - tr0) : 0u;
        pure_render_us += seg_r;

        size_t pixels = (size_t)w * (size_t)sh;
        swap_rgb565_sram_fast((uint8_t *)dst_stripe, pixels);
        int64_t ts1 = esp_timer_get_time();
        uint32_t seg_sw = (ts1 > tr1) ? (uint32_t)(ts1 - tr1) : 0u;
        s_fctx.swap_us += seg_sw;
        s_fctx.actual_bytes += (uint32_t)(pixels * 2u);

        uint32_t prev_te = s_fctx.te_wait_us;
        if (s_fctx.stripe_idx == 0u) {
            align_frame_start_to_te(fast_60, 0u, (uint16_t)(h - 1),
                                    (uint32_t)first_tx_us, (uint32_t)est_tx_us);
        } else {
            wait_compositor_dma_idle();
        }
        if (!fast_60 && s_te.enabled) {
            te_read_snapshot(&blank_ts, &seq, &period_us, &blank_us);
            active_us = (period_us > blank_us + 1000u) ? (period_us - blank_us) : (period_us - 500u);
            int32_t guard_y = y1 + BOTBOD_CHASE_MARGIN_LINES;
            if (guard_y > h) guard_y = h;
            int64_t target_us = s_fctx.frame_te_base_us + (int64_t)blank_us +
                                ((int64_t)guard_y * (int64_t)active_us) / (int64_t)h;
            int64_t now_us = esp_timer_get_time();
            if (now_us < target_us && (target_us - now_us) < (int64_t)period_us) {
                wait_until_us(target_us);
                int64_t wdt = esp_timer_get_time() - now_us;
                if (wdt > 0) s_fctx.te_wait_us += (uint32_t)wdt;
            }
        }
        s_fctx.stripe_idx++;

        uint32_t tidx = s_fctx.cur_stripe_cnt;
        if (tidx < BOTBOD_DISP_MAX_TRACE_STRIPES) {
            botbod_stripe_trace_t *tr = &s_fctx.cur_stripes[tidx];
            tr->x1 = 0;
            tr->y1 = (int16_t)y0;
            tr->x2 = (int16_t)(w - 1);
            tr->y2 = (int16_t)y1;
            tr->render_us = seg_r;
            tr->fwait_us = 0u;
            tr->swap_us = seg_sw;
            tr->te_us = s_fctx.te_wait_us - prev_te;
            tr->tx_us = 0u;
            tr->tear = 0u;
            s_fctx.cur_stripe_cnt = tidx + 1u;
        }
        (void)xSemaphoreTake(s_dma_done_sem, 0);
        s_fctx.inflight_y1 = y0;
        s_fctx.inflight_y2 = y1;
        s_fctx.inflight_trace_idx = tidx;
        s_fctx.inflight_start_us = esp_timer_get_time();
        if (s_fctx.first_tx_start_us == 0) {
            s_fctx.first_tx_start_us = s_fctx.inflight_start_us;
        }
        s_fctx.dma_inflight = true;

        esp_err_t ret = esp_lcd_panel_draw_bitmap(s_panel, 0, y0, w, y1 + 1, dst_stripe);
        if (ret != ESP_OK) {
            s_fctx.dma_inflight = false;
            xSemaphoreGive(s_dma_done_sem);
        }
        cur_buf ^= 1;
    }

    finish_compositor_frame(pure_render_us, false);
    return true;
}

/* 横滑双页硬件双条带直出：128 位 PIE 拼接 PSRAM 左右页面快照 -> 内部 DMA 双条带真并行发送 */
bool botbod_disp_present_swipe(const uint16_t *page_left, const uint16_t *page_right,
                               int32_t split_x, int32_t left_src_x,
                               int32_t dot_page_idx, int32_t dot_frac_q8) {
    if (!page_left || !page_right || !s_panel || !s_stripe_buf[0] || !s_stripe_buf[1]) {
        return false;
    }
    const int32_t w = (int32_t)s_hor_res;
    const int32_t h = (int32_t)s_ver_res;
    if (split_x < 0) split_x = 0;
    if (split_x > w) split_x = w;
    if (left_src_x < 0) left_src_x = 0;
    if (left_src_x > w) left_src_x = w;

    wait_compositor_dma_idle();

    int64_t blank_ts = 0;
    uint32_t seq = 0, period_us = 0, blank_us = 0;
    te_read_snapshot(&blank_ts, &seq, &period_us, &blank_us);
    uint32_t active_us = (period_us > blank_us + 1000u) ? (period_us - blank_us) : (period_us - 500u);
    uint32_t qhz = s_qspi_hz ? s_qspi_hz : 40000000u;
    uint32_t total_bytes = (uint32_t)w * (uint32_t)h * 2u;
    uint64_t est_tx_us = ((uint64_t)total_bytes * 2440000ULL) / (uint64_t)qhz;
    uint64_t first_tx_us = ((uint64_t)BOTBOD_DISP_STRIPE_BYTES * 2440000ULL) / (uint64_t)qhz + 180ULL;
    int64_t scan_reach_first = (int64_t)blank_us +
                               ((int64_t)(BOTBOD_DISP_STRIPE_H - 1u) * (int64_t)active_us) / (int64_t)h;
    bool fast_60 = (est_tx_us * 100ULL < (uint64_t)period_us * 88ULL) &&
                   ((int64_t)first_tx_us + 200LL < scan_reach_first);

    uint32_t saved_seq = s_fctx.last_used_te_seq;
    uint32_t saved_ema = s_fctx.ema_wall_per_kb_us;
    memset(&s_fctx, 0, sizeof(s_fctx));
    s_fctx.last_used_te_seq = saved_seq;
    s_fctx.ema_wall_per_kb_us = saved_ema;
    s_fctx.active = true;
    s_fctx.fast_60hz = fast_60;
    s_fctx.est_bytes = total_bytes;
    s_fctx.y_min = 0u;
    s_fctx.y_max = (uint16_t)(h - 1);
    s_compositor_dma_mode = true;

    const size_t left_bytes = (size_t)split_x * 2u;
    const size_t right_bytes = (size_t)(w - split_x) * 2u;
    uint32_t pure_render_us = 0u;
    int cur_buf = 0;

    for (int32_t y0 = 0; y0 < h; y0 += (int32_t)BOTBOD_DISP_STRIPE_H) {
        int32_t y1 = y0 + (int32_t)BOTBOD_DISP_STRIPE_H - 1;
        if (y1 >= h) y1 = h - 1;
        int32_t sh = y1 - y0 + 1;
        uint16_t *dst_stripe = (uint16_t *)s_stripe_buf[cur_buf];

        int64_t tr0 = esp_timer_get_time();
        for (int32_t ly = 0; ly < sh; ++ly) {
            int32_t sy = y0 + ly;
            uint8_t *drow = (uint8_t *)(dst_stripe + (size_t)ly * (size_t)w);
            if (left_bytes > 0u) {
                const uint8_t *s_l = (const uint8_t *)(page_left + (size_t)sy * (size_t)w + left_src_x);
                pie_copy_bytes_fast(drow, s_l, left_bytes);
            }
            if (right_bytes > 0u) {
                const uint8_t *s_r = (const uint8_t *)(page_right + (size_t)sy * (size_t)w);
                pie_copy_bytes_fast(drow + left_bytes, s_r, right_bytes);
            }
            if (s_comp_ov_pill_buf) {
                overlay_pill_row_fast((uint16_t *)drow, 0, w, sy,
                                      s_comp_ov_pill_buf, s_comp_ov_pill_x, s_comp_ov_pill_y,
                                      s_comp_ov_pill_w, s_comp_ov_pill_h);
            }
        }
        draw_page_dots_in_stripe(dst_stripe, 0, w, y0, y1, dot_page_idx, dot_frac_q8);
        int64_t tr1 = esp_timer_get_time();
        uint32_t seg_r = (tr1 > tr0) ? (uint32_t)(tr1 - tr0) : 0u;
        pure_render_us += seg_r;

        size_t pixels = (size_t)w * (size_t)sh;
        swap_rgb565_sram_fast((uint8_t *)dst_stripe, pixels);
        int64_t ts1 = esp_timer_get_time();
        uint32_t seg_sw = (ts1 > tr1) ? (uint32_t)(ts1 - tr1) : 0u;
        s_fctx.swap_us += seg_sw;
        s_fctx.actual_bytes += (uint32_t)(pixels * 2u);

        uint32_t prev_te = s_fctx.te_wait_us;
        if (s_fctx.stripe_idx == 0u) {
            align_frame_start_to_te(fast_60, 0u, (uint16_t)(h - 1),
                                    (uint32_t)first_tx_us, (uint32_t)est_tx_us);
        } else {
            wait_compositor_dma_idle();
        }
        if (!fast_60 && s_te.enabled) {
            te_read_snapshot(&blank_ts, &seq, &period_us, &blank_us);
            active_us = (period_us > blank_us + 1000u) ? (period_us - blank_us) : (period_us - 500u);
            int32_t guard_y = y1 + BOTBOD_CHASE_MARGIN_LINES;
            if (guard_y > h) guard_y = h;
            int64_t target_us = s_fctx.frame_te_base_us + (int64_t)blank_us +
                                ((int64_t)guard_y * (int64_t)active_us) / (int64_t)h;
            int64_t now_us = esp_timer_get_time();
            if (now_us < target_us && (target_us - now_us) < (int64_t)period_us) {
                wait_until_us(target_us);
                int64_t wdt = esp_timer_get_time() - now_us;
                if (wdt > 0) s_fctx.te_wait_us += (uint32_t)wdt;
            }
        }
        s_fctx.stripe_idx++;

        uint32_t tidx = s_fctx.cur_stripe_cnt;
        if (tidx < BOTBOD_DISP_MAX_TRACE_STRIPES) {
            botbod_stripe_trace_t *tr = &s_fctx.cur_stripes[tidx];
            tr->x1 = 0;
            tr->y1 = (int16_t)y0;
            tr->x2 = (int16_t)(w - 1);
            tr->y2 = (int16_t)y1;
            tr->render_us = seg_r;
            tr->fwait_us = 0u;
            tr->swap_us = seg_sw;
            tr->te_us = s_fctx.te_wait_us - prev_te;
            tr->tx_us = 0u;
            tr->tear = 0u;
            s_fctx.cur_stripe_cnt = tidx + 1u;
        }
        (void)xSemaphoreTake(s_dma_done_sem, 0);
        s_fctx.inflight_y1 = y0;
        s_fctx.inflight_y2 = y1;
        s_fctx.inflight_trace_idx = tidx;
        s_fctx.inflight_start_us = esp_timer_get_time();
        if (s_fctx.first_tx_start_us == 0) {
            s_fctx.first_tx_start_us = s_fctx.inflight_start_us;
        }
        s_fctx.dma_inflight = true;

        esp_err_t ret = esp_lcd_panel_draw_bitmap(s_panel, 0, y0, w, y1 + 1, dst_stripe);
        if (ret != ESP_OK) {
            s_fctx.dma_inflight = false;
            xSemaphoreGive(s_dma_done_sem);
        }
        cur_buf ^= 1;
    }

    finish_compositor_frame(pure_render_us, true);
    return true;
}

/* 垂直滚动列表硬件双条带直出：PSRAM 长卷快照 -> PIE 拷贝 + 32 位双像素移位渐隐遮罩 + 指示点 */
bool botbod_disp_present_list(const uint16_t *strip_buf, int32_t strip_w, int32_t strip_h,
                              int32_t dst_x0, int32_t scroll_y, int32_t dot_page_idx) {
    if (!strip_buf || strip_w <= 0 || strip_h <= 0 || !s_panel || !s_stripe_buf[0] || !s_stripe_buf[1]) {
        return false;
    }
    const int32_t w = strip_w & ~1;
    const int32_t x0 = dst_x0 & ~1;
    const int32_t h = (int32_t)s_ver_res;
    if (w <= 0 || x0 < 0 || x0 + w > (int32_t)s_hor_res) {
        return false;
    }

    wait_compositor_dma_idle();

    int64_t blank_ts = 0;
    uint32_t seq = 0, period_us = 0, blank_us = 0;
    te_read_snapshot(&blank_ts, &seq, &period_us, &blank_us);
    uint32_t active_us = (period_us > blank_us + 1000u) ? (period_us - blank_us) : (period_us - 500u);
    uint32_t qhz = s_qspi_hz ? s_qspi_hz : 40000000u;
    uint32_t total_bytes = (uint32_t)w * (uint32_t)h * 2u;
    uint32_t first_bytes = (uint32_t)w * BOTBOD_DISP_STRIPE_H * 2u;
    uint64_t est_tx_us = ((uint64_t)total_bytes * 2440000ULL) / (uint64_t)qhz;
    uint64_t first_tx_us = ((uint64_t)first_bytes * 2440000ULL) / (uint64_t)qhz + 180ULL;
    int64_t scan_reach_first = (int64_t)blank_us +
                               ((int64_t)(BOTBOD_DISP_STRIPE_H - 1u) * (int64_t)active_us) / (int64_t)h;
    bool fast_60 = (est_tx_us * 100ULL < (uint64_t)period_us * 88ULL) &&
                   ((int64_t)first_tx_us + 200LL < scan_reach_first);

    uint32_t saved_seq = s_fctx.last_used_te_seq;
    uint32_t saved_ema = s_fctx.ema_wall_per_kb_us;
    memset(&s_fctx, 0, sizeof(s_fctx));
    s_fctx.last_used_te_seq = saved_seq;
    s_fctx.ema_wall_per_kb_us = saved_ema;
    s_fctx.active = true;
    s_fctx.fast_60hz = fast_60;
    s_fctx.est_bytes = total_bytes;
    s_fctx.y_min = 0u;
    s_fctx.y_max = (uint16_t)(h - 1);
    s_compositor_dma_mode = true;

    const size_t row_bytes = (size_t)w * 2u;
    uint32_t pure_render_us = 0u;
    int cur_buf = 0;

    for (int32_t y0 = 0; y0 < h; y0 += (int32_t)BOTBOD_DISP_STRIPE_H) {
        int32_t y1 = y0 + (int32_t)BOTBOD_DISP_STRIPE_H - 1;
        if (y1 >= h) y1 = h - 1;
        int32_t sh = y1 - y0 + 1;
        uint16_t *dst_stripe = (uint16_t *)s_stripe_buf[cur_buf];

        int64_t tr0 = esp_timer_get_time();
        for (int32_t ly = 0; ly < sh; ++ly) {
            int32_t sy = y0 + ly;
            int32_t src_y = sy + scroll_y;
            uint16_t *drow = dst_stripe + (size_t)ly * (size_t)w;
            if (sy < 32 || sy >= h - 44 || src_y < 0 || src_y >= strip_h) {
                memset(drow, 0, row_bytes);
            } else {
                const uint8_t *srow = (const uint8_t *)(strip_buf + (size_t)src_y * (size_t)strip_w);
                pie_copy_bytes_fast((uint8_t *)drow, srow, row_bytes);
                /* 顶部 [32..56) 与底部 [h-76..h-44) 二次平滑纯黑渐隐，与界面 add_vertical_fade_masks 100% 同步 */
                if (sy < 56) {
                    uint32_t t = (uint32_t)(sy - 32);
                    uint32_t keep_q8 = (t * t * 256u) / (24u * 24u);
                    darken_row_scale_q8(drow, w, keep_q8);
                } else if (sy >= h - 76) {
                    uint32_t t = (uint32_t)((h - 44) - sy);
                    uint32_t keep_q8 = (t * t * 256u) / (32u * 32u);
                    darken_row_scale_q8(drow, w, keep_q8);
                }
            }
            if (s_comp_ov_pill_buf) {
                overlay_pill_row_fast(drow, x0, w, sy,
                                      s_comp_ov_pill_buf, s_comp_ov_pill_x, s_comp_ov_pill_y,
                                      s_comp_ov_pill_w, s_comp_ov_pill_h);
            }
        }
        draw_page_dots_in_stripe(dst_stripe, x0, w, y0, y1, dot_page_idx, 0);
        int64_t tr1 = esp_timer_get_time();
        uint32_t seg_r = (tr1 > tr0) ? (uint32_t)(tr1 - tr0) : 0u;
        pure_render_us += seg_r;

        size_t pixels = (size_t)w * (size_t)sh;
        swap_rgb565_sram_fast((uint8_t *)dst_stripe, pixels);
        int64_t ts1 = esp_timer_get_time();
        uint32_t seg_sw = (ts1 > tr1) ? (uint32_t)(ts1 - tr1) : 0u;
        s_fctx.swap_us += seg_sw;
        s_fctx.actual_bytes += (uint32_t)(pixels * 2u);

        uint32_t prev_te = s_fctx.te_wait_us;
        if (s_fctx.stripe_idx == 0u) {
            align_frame_start_to_te(fast_60, 0u, (uint16_t)(h - 1),
                                    (uint32_t)first_tx_us, (uint32_t)est_tx_us);
        } else {
            wait_compositor_dma_idle();
        }
        if (!fast_60 && s_te.enabled) {
            te_read_snapshot(&blank_ts, &seq, &period_us, &blank_us);
            active_us = (period_us > blank_us + 1000u) ? (period_us - blank_us) : (period_us - 500u);
            int32_t guard_y = y1 + BOTBOD_CHASE_MARGIN_LINES;
            if (guard_y > h) guard_y = h;
            int64_t target_us = s_fctx.frame_te_base_us + (int64_t)blank_us +
                                ((int64_t)guard_y * (int64_t)active_us) / (int64_t)h;
            int64_t now_us = esp_timer_get_time();
            if (now_us < target_us && (target_us - now_us) < (int64_t)period_us) {
                wait_until_us(target_us);
                int64_t wdt = esp_timer_get_time() - now_us;
                if (wdt > 0) s_fctx.te_wait_us += (uint32_t)wdt;
            }
        }
        s_fctx.stripe_idx++;

        uint32_t tidx = s_fctx.cur_stripe_cnt;
        if (tidx < BOTBOD_DISP_MAX_TRACE_STRIPES) {
            botbod_stripe_trace_t *tr = &s_fctx.cur_stripes[tidx];
            tr->x1 = (int16_t)x0;
            tr->y1 = (int16_t)y0;
            tr->x2 = (int16_t)(x0 + w - 1);
            tr->y2 = (int16_t)y1;
            tr->render_us = seg_r;
            tr->fwait_us = 0u;
            tr->swap_us = seg_sw;
            tr->te_us = s_fctx.te_wait_us - prev_te;
            tr->tx_us = 0u;
            tr->tear = 0u;
            s_fctx.cur_stripe_cnt = tidx + 1u;
        }
        (void)xSemaphoreTake(s_dma_done_sem, 0);
        s_fctx.inflight_y1 = y0;
        s_fctx.inflight_y2 = y1;
        s_fctx.inflight_trace_idx = tidx;
        s_fctx.inflight_start_us = esp_timer_get_time();
        if (s_fctx.first_tx_start_us == 0) {
            s_fctx.first_tx_start_us = s_fctx.inflight_start_us;
        }
        s_fctx.dma_inflight = true;

        esp_err_t ret = esp_lcd_panel_draw_bitmap(s_panel, x0, y0, x0 + w, y1 + 1, dst_stripe);
        if (ret != ESP_OK) {
            s_fctx.dma_inflight = false;
            xSemaphoreGive(s_dma_done_sem);
        }
        cur_buf ^= 1;
    }

    finish_compositor_frame(pure_render_us, true);
    return true;
}

/* ---------------- 电容触摸中断与 LVGL 指针输入 ---------------- */

static void IRAM_ATTR disp_touch_isr_cb(esp_lcd_touch_handle_t tp) {
    (void)tp;
    BaseType_t woken = pdFALSE;
    atomic_store_explicit(&s_touch_irq_pending, true, memory_order_release);
    if (s_touch_sem) {
        xSemaphoreGiveFromISR(s_touch_sem, &woken);
    }
    if (s_lvgl_task) {
        vTaskNotifyGiveFromISR(s_lvgl_task, &woken);
    }
    if (woken == pdTRUE) {
        portYIELD_FROM_ISR();
    }
}

static void disp_touch_read_cb(lv_indev_t *indev, lv_indev_data_t *data) {
    (void)indev;
    if (!s_touch) {
        data->state = LV_INDEV_STATE_RELEASED;
        return;
    }

    bool with_irq = (s_touch->config.int_gpio_num != GPIO_NUM_NC);
    bool irq_fired = atomic_exchange_explicit(&s_touch_irq_pending, false, memory_order_acq_rel);
    bool should_read = !with_irq || s_touch_pressed || s_touch_swallow_wakeup || irq_fired ||
                       (s_touch_sem && xSemaphoreTake(s_touch_sem, 0) == pdTRUE);

    if (should_read) {
        esp_lcd_touch_point_data_t pts[1] = {0};
        uint8_t cnt = 0;
        esp_err_t rd_err = esp_lcd_touch_read_data(s_touch);
        esp_err_t gt_err = (rd_err == ESP_OK)
                               ? esp_lcd_touch_get_data(s_touch, pts, &cnt, 1)
                               : rd_err;
        if (gt_err == ESP_OK && cnt > 0) {
            s_touch_last_pt.x = (lv_coord_t)pts[0].x;
            s_touch_last_pt.y = (lv_coord_t)pts[0].y;
            if (botbod_board_is_display_asleep()) {
                /* 熄屏态触点按下仅负责亮屏唤醒并锁存吞触至明确抬指，杜绝黑屏盲戳直击底层按钮 */
                s_touch_swallow_wakeup = true;
                botbod_app_poke_activity();
            } else if (!s_touch_pressed) {
                botbod_app_poke_activity();
            }
            s_touch_pressed = true;
        } else if (gt_err == ESP_OK) {
            /* 仅当 I2C 明确读取成功且触点数归零时解除吞触锁存，防止总线偶发 NACK 导致未抬指提前穿透 */
            s_touch_pressed = false;
            s_touch_swallow_wakeup = false;
        } else {
            /* I2C 偶发失败：保留 s_touch_swallow_wakeup 锁存并上报松开态，下拍继续轮询确认抬指 */
            s_touch_pressed = false;
        }
    }

    data->point = s_touch_last_pt;
    data->state = (s_touch_pressed && !s_touch_swallow_wakeup)
                      ? LV_INDEV_STATE_PRESSED
                      : LV_INDEV_STATE_RELEASED;
}

/* ---------------- LVGL 时钟源与 Core 1 专用渲染任务 ---------------- */

static uint32_t disp_lv_tick_cb(void) {
    return (uint32_t)(esp_timer_get_time() / 1000LL);
}

static void disp_lvgl_task(void *arg) {
    (void)arg;
    uint32_t zero_burst = 0u;
    while (1) {
        uint32_t next_ms = 10u;
        if (botbod_disp_lock(portMAX_DELAY)) {
            /* 触摸中断到达时立即置就绪输入定时器，杜绝休眠 50ms/常态 10ms 定时器周期跳过首触秒醒 */
            if (s_lv_indev && atomic_load_explicit(&s_touch_irq_pending, memory_order_acquire)) {
                lv_timer_t *it = lv_indev_get_read_timer(s_lv_indev);
                if (it) {
                    lv_timer_ready(it);
                }
            }
            /* Core 0 新帧发布唤醒时立即置就绪拉帧定时器，彻底消除 0~1ms 毫秒刻度量化白等 */
            if (s_frame_wake_timer &&
                atomic_exchange_explicit(&s_frame_wake_pending, false, memory_order_acq_rel)) {
                lv_timer_ready(s_frame_wake_timer);
            }
            next_ms = lv_timer_handler();
            botbod_disp_unlock();
        }
        bool asleep = atomic_load(&s_disp_asleep) || botbod_board_is_display_asleep();
        if (asleep) {
            zero_burst = 0u;
            if (next_ms < 50u) {
                next_ms = 50u;
            } else if (next_ms > 80u) {
                next_ms = 80u;
            }
            /* 低功耗休眠期降至 50~80ms 节奏，触摸中断仍通过 vTaskNotifyGiveFromISR 秒醒 */
            ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(next_ms));
            continue;
        }
        if (next_ms == 0u && zero_burst < 2u) {
            zero_burst++;
            taskYIELD();
            continue;
        }
        zero_burst = 0u;
        if (next_ms > 10u) {
            next_ms = 10u;
        } else if (next_ms < 1u) {
            next_ms = 1u;
        }
        ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(next_ms));
    }
}

/* ---------------- 公开生命周期与锁接口 ---------------- */

void *botbod_lv_psram_alloc(size_t size) {
    void *p = heap_caps_aligned_calloc(16u, 1u, size, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!p) {
        ESP_LOGE(TAG, "LVGL PSRAM TLSF 池分配失败 (%u B)", (unsigned)size);
    }
    return p;
}

esp_err_t botbod_disp_init(const botbod_disp_config_t *cfg) {
    ESP_RETURN_ON_FALSE(cfg && cfg->panel && cfg->panel_io, ESP_ERR_INVALID_ARG,
                        TAG, "显示管线初始化参数无效");

    s_panel = cfg->panel;
    s_panel_io = cfg->panel_io;
    s_touch = cfg->touch;
    s_hor_res = cfg->hor_res ? cfg->hor_res : BOTBOD_DISP_HOR_RES;
    s_ver_res = cfg->ver_res ? cfg->ver_res : BOTBOD_DISP_VER_RES;
    s_qspi_hz = cfg->qspi_hz ? cfg->qspi_hz : (40u * 1000u * 1000u);
    s_trial_80mhz = cfg->qspi_trial_active;

    /* 1. 分配两块内部 DMA SRAM 条带缓冲（每块 466x32x2 = 29,824 B） */
    selftest_pie_swap();
    const size_t stripe_bytes = (size_t)s_hor_res * BOTBOD_DISP_STRIPE_H * sizeof(uint16_t);
    s_stripe_buf[0] = heap_caps_aligned_calloc(32u, 1u, stripe_bytes,
                                               MALLOC_CAP_INTERNAL | MALLOC_CAP_DMA);
    s_stripe_buf[1] = heap_caps_aligned_calloc(32u, 1u, stripe_bytes,
                                               MALLOC_CAP_INTERNAL | MALLOC_CAP_DMA);
    if (!s_stripe_buf[0] || !s_stripe_buf[1]) {
        ESP_LOGE(TAG, "内部 DMA 条带双缓冲分配失败 (%u B x 2)", (unsigned)stripe_bytes);
        if (s_stripe_buf[0]) {
            heap_caps_free(s_stripe_buf[0]);
            s_stripe_buf[0] = NULL;
        }
        if (s_stripe_buf[1]) {
            heap_caps_free(s_stripe_buf[1]);
            s_stripe_buf[1] = NULL;
        }
        return ESP_ERR_NO_MEM;
    }

    s_lv_mutex = xSemaphoreCreateRecursiveMutex();
    s_dma_done_sem = xSemaphoreCreateBinary();
    if (!s_lv_mutex || !s_dma_done_sem) {
        ESP_LOGE(TAG, "创建显示管线同步原语失败");
        if (s_lv_mutex) {
            vSemaphoreDelete(s_lv_mutex);
            s_lv_mutex = NULL;
        }
        if (s_dma_done_sem) {
            vSemaphoreDelete(s_dma_done_sem);
            s_dma_done_sem = NULL;
        }
        heap_caps_free(s_stripe_buf[0]);
        heap_caps_free(s_stripe_buf[1]);
        s_stripe_buf[0] = NULL;
        s_stripe_buf[1] = NULL;
        return ESP_ERR_NO_MEM;
    }

    /* 2. 注册 QSPI DMA 完成中断回调 */
    const esp_lcd_panel_io_callbacks_t io_cbs = {
        .on_color_trans_done = disp_on_color_trans_done,
    };
    esp_err_t reg_err = esp_lcd_panel_io_register_event_callbacks(s_panel_io, &io_cbs, NULL);
    if (reg_err != ESP_OK) {
        ESP_LOGE(TAG, "注册 QSPI 完成回调失败 (%s)", esp_err_to_name(reg_err));
        goto err_init_cleanup;
    }

    /* 3. 先挂触摸中断（若存在，由 esp_lcd_touch 统一安装 ISR 服务），再挂 TE 双沿中断，避免重复安装告警 */
    if (s_touch) {
        s_touch_sem = xSemaphoreCreateBinary();
        if (s_touch_sem) {
            xSemaphoreGive(s_touch_sem);
        }
        if (s_touch->config.int_gpio_num != GPIO_NUM_NC) {
            esp_lcd_touch_register_interrupt_callback(s_touch, disp_touch_isr_cb);
        }
    }

    s_te.gpio = cfg->te_gpio;
    s_te.enabled = false;
    s_te.period_us = BOTBOD_TE_DEFAULT_PERIOD_US;
    s_te.blank_us = BOTBOD_TE_DEFAULT_BLANK_US;
    s_te.blank_level = -1;
    s_te.edge_count = 0u;
    s_te.last_edge_us = 0;
    s_te.last_blank_start_us = 0;
    s_te.blank_seq = 0u;

    if (cfg->te_available && cfg->te_gpio != GPIO_NUM_NC) {
        s_te.blank_sem = xSemaphoreCreateBinary();
        const gpio_config_t te_cfg = {
            .pin_bit_mask = 1ULL << cfg->te_gpio,
            .mode = GPIO_MODE_INPUT,
            .pull_up_en = GPIO_PULLUP_ENABLE,
            .pull_down_en = GPIO_PULLDOWN_DISABLE,
            .intr_type = GPIO_INTR_ANYEDGE,
        };
        if (s_te.blank_sem && gpio_config(&te_cfg) == ESP_OK) {
            esp_err_t add_err = gpio_isr_handler_add(cfg->te_gpio, te_gpio_isr, NULL);
            if (add_err == ESP_ERR_INVALID_STATE) {
                (void)gpio_install_isr_service(ESP_INTR_FLAG_LOWMED);
                add_err = gpio_isr_handler_add(cfg->te_gpio, te_gpio_isr, NULL);
            }
            if (add_err == ESP_OK) {
                s_te.enabled = true;
                /* 预热 60ms 收集 3~4 个双沿，上电即完成扫描周期与消隐脉宽精准标定 */
                vTaskDelay(pdMS_TO_TICKS(60));
                int64_t bts = 0;
                uint32_t seq = 0, per = 0, blk = 0;
                te_read_snapshot(&bts, &seq, &per, &blk);
                ESP_LOGI(TAG, "TE 双沿锁相就绪 GPIO%d: period=%" PRIu32 "us, blank=%" PRIu32 "us, edges=%" PRIu32,
                         (int)cfg->te_gpio, per, blk, s_te.edge_count);
                botbod_perf_init("stripe_sram", s_qspi_hz / 1000000u);
                botbod_perf_set_te_metrics(per, blk, s_te.edge_count);
            } else {
                ESP_LOGW(TAG, "TE 双沿中断注册失败 (%s)，降级为无同步直出", esp_err_to_name(add_err));
                botbod_perf_init("stripe_sram", s_qspi_hz / 1000000u);
            }
        } else {
            ESP_LOGW(TAG, "TE 引脚配置失败，降级为无同步直出");
            botbod_perf_init("stripe_sram", s_qspi_hz / 1000000u);
        }
    } else {
        botbod_perf_init("stripe_sram", s_qspi_hz / 1000000u);
    }

    /* 4. 初始化原生 LVGL 9.5 显示对象（内置 512KB PSRAM O(1) 无锁 TLSF 池 + 条带双缓冲） */
    lv_init();
    lv_tick_set_cb(disp_lv_tick_cb);

    s_lv_disp = lv_display_create(s_hor_res, s_ver_res);
    if (!s_lv_disp) {
        ESP_LOGE(TAG, "创建 LVGL 显示对象失败");
        reg_err = ESP_ERR_NO_MEM;
        goto err_init_cleanup;
    }
    lv_display_set_color_format(s_lv_disp, LV_COLOR_FORMAT_RGB565);
    lv_display_set_buffers(s_lv_disp, s_stripe_buf[0], s_stripe_buf[1],
                           stripe_bytes, LV_DISPLAY_RENDER_MODE_PARTIAL);
    lv_display_set_flush_cb(s_lv_disp, disp_flush_cb);
    lv_display_set_flush_wait_cb(s_lv_disp, disp_flush_wait_cb);
    lv_display_add_event_cb(s_lv_disp, disp_rounder_event_cb, LV_EVENT_INVALIDATE_AREA, NULL);
    lv_display_add_event_cb(s_lv_disp, disp_refr_start_cb, LV_EVENT_REFR_START, NULL);
    lv_display_add_event_cb(s_lv_disp, disp_render_start_cb, LV_EVENT_RENDER_START, NULL);
    lv_display_add_event_cb(s_lv_disp, disp_render_ready_cb, LV_EVENT_RENDER_READY, NULL);

    lv_timer_t *refr_timer = lv_display_get_refr_timer(s_lv_disp);
    if (refr_timer) {
        lv_timer_set_period(refr_timer, 10u);
    }

    /* 5. 注册 CST9217 电容触摸指针设备（10ms 采样周期 + 中断秒醒） */
    if (s_touch) {
        s_lv_indev = lv_indev_create();
        if (s_lv_indev) {
            lv_indev_set_type(s_lv_indev, LV_INDEV_TYPE_POINTER);
            lv_indev_set_display(s_lv_indev, s_lv_disp);
            lv_indev_set_read_cb(s_lv_indev, disp_touch_read_cb);
            lv_indev_set_scroll_limit(s_lv_indev, 6);
            lv_indev_set_scroll_throw(s_lv_indev, 16);
            lv_timer_t *rd_t = lv_indev_get_read_timer(s_lv_indev);
            if (rd_t) {
                lv_timer_set_period(rd_t, 10u);
            }
        }
    }

    /* 6. 启动 Core 1 高优先级 LVGL 渲染与触控任务（10KB 内部 DRAM 栈：显著提升安全裕量且仍保 dma_free >= 70KB） */
    BaseType_t ok = xTaskCreatePinnedToCore(disp_lvgl_task, "bb_lvgl", 10240, NULL,
                                            5, &s_lvgl_task, 1);
    if (ok != pdPASS) {
        ESP_LOGE(TAG, "创建 bb_lvgl 任务失败");
        reg_err = ESP_ERR_NO_MEM;
        goto err_init_cleanup;
    }

    ESP_LOGI(TAG,
             "条带直出显示管线就绪 (%ux%u, 2x%uB 内部DMA, QSPI=%" PRIu32 "MHz, TE=%s, dma_free=%u)",
             s_hor_res, s_ver_res, (unsigned)stripe_bytes, s_qspi_hz / 1000000u,
             s_te.enabled ? "双沿锁相" : "关闭",
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_DMA));
    return ESP_OK;

err_init_cleanup:
    if (s_te.enabled && s_te.gpio != GPIO_NUM_NC) {
        (void)gpio_isr_handler_remove(s_te.gpio);
        s_te.enabled = false;
    }
    if (s_te.blank_sem) {
        vSemaphoreDelete(s_te.blank_sem);
        s_te.blank_sem = NULL;
    }
    if (s_touch_sem) {
        vSemaphoreDelete(s_touch_sem);
        s_touch_sem = NULL;
    }
    if (s_lv_mutex) {
        vSemaphoreDelete(s_lv_mutex);
        s_lv_mutex = NULL;
    }
    if (s_dma_done_sem) {
        vSemaphoreDelete(s_dma_done_sem);
        s_dma_done_sem = NULL;
    }
    if (s_stripe_buf[0]) {
        heap_caps_free(s_stripe_buf[0]);
        s_stripe_buf[0] = NULL;
    }
    if (s_stripe_buf[1]) {
        heap_caps_free(s_stripe_buf[1]);
        s_stripe_buf[1] = NULL;
    }
    return reg_err;
}

lv_display_t *botbod_disp_get_display(void) {
    return s_lv_disp;
}

lv_indev_t *botbod_disp_get_indev(void) {
    return s_lv_indev;
}

bool botbod_disp_lock(uint32_t timeout_ms) {
    if (!s_lv_mutex) {
        return false;
    }
    TickType_t ticks = (timeout_ms == portMAX_DELAY) ? portMAX_DELAY : pdMS_TO_TICKS(timeout_ms);
    return xSemaphoreTakeRecursive(s_lv_mutex, ticks) == pdTRUE;
}

void botbod_disp_unlock(void) {
    if (s_lv_mutex) {
        xSemaphoreGiveRecursive(s_lv_mutex);
    }
}

uint32_t botbod_disp_get_qspi_mhz(void) {
    return s_qspi_hz / 1000000u;
}

bool botbod_disp_is_trial_80mhz(void) {
    return s_trial_80mhz;
}

bool botbod_disp_is_near_te_blank(void) {
    if (!s_te.enabled || s_te.last_blank_start_us <= 0) {
        return true;
    }
    int64_t blank_ts = 0;
    uint32_t seq = 0, period_us = 0, blank_us = 0;
    te_read_snapshot(&blank_ts, &seq, &period_us, &blank_us);
    int64_t age = esp_timer_get_time() - blank_ts;
    if (age < 0) {
        return true;
    }
    int64_t rem = (int64_t)period_us - age;
    /* 位于当前消隐起点后 950us 内（顶部呼吸灯 y=36 领先扫描线 1.9ms），或距下一次消隐 < 2.2ms */
    return (age <= 950LL) || (rem <= 2200LL);
}

bool botbod_disp_request_trial_80mhz(void) {
    /* 兜底防线：试运行不提前写 80，只置试运行标记；重启初始化面板前会先把频率写回 40 再以 80 启动 */
    bool ok1 = botbod_net_nvs_set_int("bb_qspi_mhz", 40);
    bool ok2 = botbod_net_nvs_set_int("bb_qspi_trial", 1);
    if (ok1 && ok2) {
        ESP_LOGI(TAG, "已登记 80 MHz 高频试运行标记，即将异步重启进入 15 秒安全确认");
        botbod_net_request_restart();
        return true;
    }
    return false;
}

bool botbod_disp_confirm_80mhz(void) {
    if ((s_qspi_hz / 1000000u) < 80u) {
        return false;
    }
    bool ok1 = botbod_net_nvs_set_int("bb_qspi_mhz", 80);
    bool ok2 = botbod_net_nvs_set_int("bb_qspi_trial", 0);
    if (ok1 && ok2) {
        s_trial_80mhz = false;
        ESP_LOGI(TAG, "用户已确认保留 80 MHz 显示总线频率并落盘 NVS");
        return true;
    }
    return false;
}

bool botbod_disp_revert_40mhz(void) {
    s_trial_80mhz = false;
    (void)botbod_net_nvs_set_int("bb_qspi_mhz", 40);
    (void)botbod_net_nvs_set_int("bb_qspi_trial", 0);
    ESP_LOGI(TAG, "正在恢复 40 MHz 标准显示总线频率并异步重启");
    botbod_net_request_restart();
    return true;
}

/* ---------------- >perf 串口诊断指令格式化与分发 ---------------- */

static void format_perf_json(char *reply_buf, size_t reply_cap) {
    botbod_perf_state_t snap;

    portENTER_CRITICAL(&s_perf_mux);
    snap = s_perf;
    uint32_t sc = snap.sample_count;
    if (sc > BOTBOD_PERF_SAMPLE_CAP) sc = BOTBOD_PERF_SAMPLE_CAP;
    if (sc > 0u && s_perf_samples && s_perf_sorted) {
        memcpy(s_perf_sorted, s_perf_samples, sc * sizeof(uint32_t));
    } else {
        sc = 0u;
    }
    portEXIT_CRITICAL(&s_perf_mux);

    /* 实时合并最新 TE 边沿计数与锁相周期，确保休眠期 >perf 也能真实反映 TE 中断已停止增长 */
    if (s_te.enabled) {
        int64_t live_bts = 0;
        uint32_t live_seq = 0, live_per = 0, live_blk = 0;
        te_read_snapshot(&live_bts, &live_seq, &live_per, &live_blk);
        portENTER_CRITICAL(&s_te.mux);
        uint32_t live_edges = s_te.edge_count;
        portEXIT_CRITICAL(&s_te.mux);
        snap.te_period_us = live_per;
        snap.te_blank_us = live_blk;
        snap.te_edges = live_edges;
    }

    int64_t now_us = esp_timer_get_time();
    int64_t span_us = (snap.frame_count > 1u && snap.last_frame_us > snap.window_start_us)
                          ? (snap.last_frame_us - snap.window_start_us)
                          : (now_us - snap.window_start_us);
    if (span_us < 1000LL) {
        span_us = 1000LL;
    }
    double fps = 0.0;
    if (snap.frame_count > 1u && snap.last_frame_us > snap.window_start_us) {
        fps = (double)(snap.frame_count - 1u) * 1000000.0 / (double)span_us;
    } else if (snap.frame_count == 1u) {
        fps = 1000000.0 / (double)span_us;
    }

    uint32_t p50_us = 0u, p95_us = 0u, max_us = snap.max_interval_us;
    uint32_t le34_cnt = 0u;
    if (sc > 0u && s_perf_sorted) {
        qsort(s_perf_sorted, sc, sizeof(uint32_t), cmp_u32);
        p50_us = s_perf_sorted[sc / 2u];
        uint32_t idx95 = (uint32_t)(((uint64_t)(sc - 1u) * 95ULL) / 100ULL);
        p95_us = s_perf_sorted[idx95];
        for (uint32_t i = 0; i < sc; ++i) {
            if (s_perf_sorted[i] <= 34000u) {
                le34_cnt++;
            }
        }
    }
    double le34_pct = sc > 0u ? ((double)le34_cnt * 100.0 / (double)sc) : 0.0;

    /* 物理面板 TE 呈现帧间隔分位数统计（与尾条落屏 dt_ms 双口径透明并行汇报） */
    uint32_t pc = snap.present_count;
    if (pc > BOTBOD_PERF_SAMPLE_CAP) pc = BOTBOD_PERF_SAMPLE_CAP;
    uint32_t pp50_us = 0u, pp95_us = 0u, pmax_us = snap.present_max_us;
    uint32_t ple34_cnt = 0u;
    if (pc > 0u && s_present_samples && s_perf_sorted) {
        portENTER_CRITICAL(&s_perf_mux);
        memcpy(s_perf_sorted, s_present_samples, pc * sizeof(uint32_t));
        portEXIT_CRITICAL(&s_perf_mux);
        qsort(s_perf_sorted, pc, sizeof(uint32_t), cmp_u32);
        pp50_us = s_perf_sorted[pc / 2u];
        uint32_t pidx95 = (uint32_t)(((uint64_t)(pc - 1u) * 95ULL) / 100ULL);
        pp95_us = s_perf_sorted[pidx95];
        for (uint32_t i = 0; i < pc; ++i) {
            if (s_perf_sorted[i] <= 34000u) {
                ple34_cnt++;
            }
        }
    }
    double ple34_pct = pc > 0u ? ((double)ple34_cnt * 100.0 / (double)pc) : 0.0;

    uint32_t fc = snap.frame_count ? snap.frame_count : 1u;
    uint32_t avg_render = (uint32_t)(snap.render_us_sum / fc);
    uint32_t avg_swap = (uint32_t)(snap.swap_us_sum / fc);
    uint32_t avg_te = (uint32_t)(snap.te_wait_us_sum / fc);
    uint32_t avg_tx = (uint32_t)(snap.tx_us_sum / fc);
    uint32_t avg_bytes = (uint32_t)(snap.bytes_sum / fc);
    double tear_pct = snap.frame_count ? ((double)snap.tear_risk_frames * 100.0 / (double)snap.frame_count) : 0.0;

    size_t dma_free = heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_DMA);
    size_t int_free = heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    size_t dma_min = heap_caps_get_minimum_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_DMA);
    size_t psram_free = heap_caps_get_free_size(MALLOC_CAP_SPIRAM);
    unsigned lvgl_stk_free = s_lvgl_task ? (unsigned)(uxTaskGetStackHighWaterMark(s_lvgl_task) * sizeof(StackType_t)) : 0u;
    unsigned avatar_stk_free = (unsigned)botbod_avatar_get_worker_stack_min();

    snprintf(reply_buf, reply_cap,
             "@perf {\"mode\":\"%s\",\"qspi_mhz\":%" PRIu32 ",\"frames\":%" PRIu32 ","
             "\"win_ms\":%" PRIu32 ",\"fps\":%.2f,"
             "\"dt_ms\":{\"p50\":%.2f,\"p95\":%.2f,\"max\":%.2f,\"le34_pct\":%.1f},"
             "\"present_ms\":{\"p50\":%.2f,\"p95\":%.2f,\"max\":%.2f,\"le34_pct\":%.1f},"
             "\"avg_us\":{\"render\":%" PRIu32 ",\"swap\":%" PRIu32 ",\"te_wait\":%" PRIu32 ",\"tx\":%" PRIu32 "},"
             "\"avg_bytes\":%" PRIu32 ",\"fast60\":%" PRIu32 ",\"paced30\":%" PRIu32 ","
             "\"tear_risk\":%" PRIu32 ",\"tear_pct\":%.2f,"
             "\"te\":{\"period_us\":%" PRIu32 ",\"blank_us\":%" PRIu32 ",\"edges\":%" PRIu32 "},"
             "\"heap\":{\"dma_free\":%u,\"int_free\":%u,\"dma_min\":%u,\"psram_free\":%u,\"lvgl_stk_min\":%u,\"avatar_stk_min\":%u}}",
             snap.mode, snap.qspi_mhz, snap.frame_count,
             (uint32_t)(span_us / 1000LL), fps,
             (double)p50_us / 1000.0, (double)p95_us / 1000.0, (double)max_us / 1000.0, le34_pct,
             (double)pp50_us / 1000.0, (double)pp95_us / 1000.0, (double)pmax_us / 1000.0, ple34_pct,
             avg_render, avg_swap, avg_te, avg_tx,
             avg_bytes, snap.fast60_frames, snap.paced30_frames,
             snap.tear_risk_frames, tear_pct,
             snap.te_period_us, snap.te_blank_us, snap.te_edges,
             (unsigned)dma_free, (unsigned)int_free, (unsigned)dma_min, (unsigned)psram_free,
             lvgl_stk_free, avatar_stk_free);
}

bool botbod_disp_handle_serial_cmd(const char *line, char *reply_buf, size_t reply_cap) {
    if (!line || !reply_buf || reply_cap < 32u) {
        return false;
    }
    while (*line == ' ' || *line == '\t') {
        line++;
    }
    if (*line == '>') {
        line++;
    }
    char cmd[128];
    size_t len = strlen(line);
    while (len > 0 && (line[len - 1] == '\r' || line[len - 1] == '\n' ||
                       line[len - 1] == ' ' || line[len - 1] == '\t')) {
        len--;
    }
    if (len == 0) {
        return false;
    }
    if (len >= sizeof(cmd)) {
        if (strncmp(line, "disp.qspi", 9) == 0) {
            snprintf(reply_buf, reply_cap, "@disp.qspi error invalid_arg");
            return true;
        }
        if (strncmp(line, "perf bench=", 11) == 0) {
            snprintf(reply_buf, reply_cap, "@perf bench error unknown_scene");
            return true;
        }
        return false;
    }
    memcpy(cmd, line, len);
    cmd[len] = '\0';

    if (strcmp(cmd, "perf") == 0 || strcmp(cmd, "perf status") == 0) {
        format_perf_json(reply_buf, reply_cap);
        return true;
    }
    if (strcmp(cmd, "perf 3d") == 0) {
        uint32_t fcnt = 0u, rd_us = 0u, dec_us = 0u, tbytes = 0u;
        botbod_avatar_get_3d_stats(&fcnt, &rd_us, &dec_us, &tbytes);
        snprintf(reply_buf, reply_cap,
                 "@perf.3d {\"ready\":%s,\"bbdv_pack\":\"%s\",\"active\":\"%s\",\"frames\":%" PRIu32 ","
                 "\"avg_read_us\":%" PRIu32 ",\"avg_decode_us\":%" PRIu32 ",\"total_bytes\":%" PRIu32 "}",
                 botbod_avatar_is_bbdv_ready() ? "true" : "false",
                 botbod_avatar_get_bbdv_pack_id(),
                 botbod_avatar_get_pack(), fcnt, rd_us, dec_us, tbytes);
        return true;
    }
    if (strcmp(cmd, "perf stripes") == 0) {
        botbod_stripe_trace_t snap[BOTBOD_DISP_MAX_TRACE_STRIPES];
        uint32_t n = 0u;
        bool f60 = false;
        portENTER_CRITICAL(&s_perf_mux);
        n = s_last_stripe_cnt;
        if (n > BOTBOD_DISP_MAX_TRACE_STRIPES) n = BOTBOD_DISP_MAX_TRACE_STRIPES;
        if (s_last_stripes && n > 0u) {
            memcpy(snap, s_last_stripes, n * sizeof(botbod_stripe_trace_t));
        } else {
            n = 0u;
        }
        f60 = s_last_frame_fast60;
        portEXIT_CRITICAL(&s_perf_mux);
        size_t pos = (size_t)snprintf(reply_buf, reply_cap, "@stripes m=%s n=%" PRIu32,
                                      f60 ? "60" : "30", n);
        for (uint32_t i = 0; i < n && pos + 48u < reply_cap; ++i) {
            pos += (size_t)snprintf(reply_buf + pos, reply_cap - pos,
                                    " [%d,%d..%d,%d:r=%" PRIu32 ",fw=%" PRIu32 ",sw=%" PRIu32 ",te=%" PRIu32 ",tx=%" PRIu32 ",T=%u]",
                                    snap[i].x1, snap[i].y1, snap[i].x2, snap[i].y2,
                                    snap[i].render_us, snap[i].fwait_us,
                                    snap[i].swap_us, snap[i].te_us,
                                    snap[i].tx_us, (unsigned)snap[i].tear);
        }
        return true;
    }
    if (strcmp(cmd, "perf reset") == 0) {
        botbod_perf_reset();
        snprintf(reply_buf, reply_cap, "@perf reset ok");
        return true;
    }
    if (strncmp(cmd, "perf bench=", 11) == 0) {
        const char *scene = cmd + 11;
        botbod_app_poke_activity();
        if (botbod_ui_menu_start_bench(scene)) {
            botbod_perf_reset();
            snprintf(reply_buf, reply_cap, "@perf bench ok %s", scene);
        } else if (strcmp(scene, "bod3d") == 0) {
            snprintf(reply_buf, reply_cap, "@perf bench error bod3d_not_ready");
        } else {
            snprintf(reply_buf, reply_cap, "@perf bench error unknown_scene");
        }
        return true;
    }
    if (strcmp(cmd, "disp.qspi") == 0 || strcmp(cmd, "disp.qspi status") == 0) {
        int nvs_mhz = 40;
        int nvs_trial = 0;
        botbod_net_nvs_get_int("bb_qspi_mhz", 40, &nvs_mhz);
        botbod_net_nvs_get_int("bb_qspi_trial", 0, &nvs_trial);
        snprintf(reply_buf, reply_cap,
                 "@disp.qspi {\"mhz\":%" PRIu32 ",\"trial\":%s,\"nvs_mhz\":%d,\"nvs_trial\":%d}",
                 botbod_disp_get_qspi_mhz(),
                 botbod_disp_is_trial_80mhz() ? "true" : "false",
                 nvs_mhz, nvs_trial);
        return true;
    }
    if (strcmp(cmd, "disp.qspi=80") == 0) {
        if (botbod_disp_request_trial_80mhz()) {
            snprintf(reply_buf, reply_cap, "@disp.qspi trial_80mhz_rebooting");
        } else {
            snprintf(reply_buf, reply_cap, "@disp.qspi error nvs_failed");
        }
        return true;
    }
    if (strcmp(cmd, "disp.qspi=40") == 0) {
        botbod_disp_revert_40mhz();
        snprintf(reply_buf, reply_cap, "@disp.qspi revert_40mhz_rebooting");
        return true;
    }
    if (strcmp(cmd, "disp.qspi.confirm") == 0) {
        if (botbod_disp_confirm_80mhz()) {
            snprintf(reply_buf, reply_cap, "@disp.qspi confirmed_80mhz");
        } else {
            snprintf(reply_buf, reply_cap, "@disp.qspi error not_at_80mhz");
        }
        return true;
    }
    if (strncmp(cmd, "disp.qspi", 9) == 0) {
        snprintf(reply_buf, reply_cap, "@disp.qspi error invalid_arg");
        return true;
    }
    return false;
}
