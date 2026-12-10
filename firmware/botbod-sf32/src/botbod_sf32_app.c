/*
 * Copyright (c) BotBod Contributors
 * BotBod 立创·黄山派（SF32LB52-ULP / sf32lb52-lchspi-ulp）纯自主 60 FPS 原生固件主程序
 * - 显示：CO5300 1.85" 390x450 QSPI AMOLED + 硬件 TE 垂直同步 + 双显存异步 DMA 推屏；
 * - 动画：XIP 零拷贝读取 16 MB Flash 内的 388x388 BBDV01 60 FPS BC1 差分流（三段式无缝衔接 + 8 帧双槽叠化 + 微呼吸 + 自然眨眼）；
 * - 交互：FT6146 电容触控（单击四段连招、狂点双槽叠化、横滑切演示、右缘上下滑调亮度）+ 双物理按键；
 * - 传感：板载 LSM6DS3TR-C 六轴 IMU 180°/360° 翻转二段彩蛋；
 * - 串口：1000000 波特率 MSH 命令（botbod status / tap / flip / demo / bright / bench）。
 * SPDX-License-Identifier: Apache-2.0
 */

#include <rtthread.h>
#include <rtdevice.h>
#include "board.h"
#include "bf0_hal.h"
#include "drv_epic.h"
#include "drv_gpio.h"
#include "drv_io.h"
#include "drv_lcd.h"
#include "drv_touch.h"
#include "mem_section.h"

#ifdef USING_PARTITION_TABLE
#include "ptab.h"
#endif

#include "botbod_bbdv_codec.h"
#include "botbod_sf32_imu.h"
#include "botbod_sf32_player.h"

#include <math.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define BOTBOD_SF32_VERSION "0.1.0"

#ifndef BOTBOD_MEDIA_REGION_START_ADDR
#define BOTBOD_MEDIA_REGION_START_ADDR 0x12400000u
#endif
#ifndef BOTBOD_MEDIA_REGION_SIZE
#define BOTBOD_MEDIA_REGION_SIZE 0x00BC0000u
#endif

/* 390x450 屏幕居中放置 388x388 角色帧，活动更新带偶对齐至 [24..425]（402 行） */
#define BOTBOD_SCR_W       LCD_HOR_RES_MAX
#define BOTBOD_SCR_H       LCD_VER_RES_MAX
#define BOTBOD_AVATAR_MAX  388u
#define BOTBOD_BAND_Y0     24u
#define BOTBOD_BAND_Y1     425u

/* 全部大块帧缓冲与工作槽静态分配于 8 MB OPI-PSRAM（64 字节缓存行对齐） */
L2_NON_RET_BSS_SECT_BEGIN(botbod_psram_fb)
L2_NON_RET_BSS_SECT(botbod_psram_fb, ALIGN(64) static uint16_t s_slot_buf[2][BOTBOD_AVATAR_MAX * BOTBOD_AVATAR_MAX]);
L2_NON_RET_BSS_SECT(botbod_psram_fb, ALIGN(64) static uint16_t s_disp_fb[2][BOTBOD_SCR_W * BOTBOD_SCR_H]);
L2_NON_RET_BSS_SECT(botbod_psram_fb, static botbod_sf32_bbdv_frame_t s_frame_table[BOTBOD_SF32_BBDV_MAX_FRAMES]);
L2_NON_RET_BSS_SECT_END

/* 核心运行状态 */
static rt_device_t s_lcd_dev = RT_NULL;
static rt_device_t s_touch_dev = RT_NULL;
static struct rt_i2c_bus_device *s_imu_bus = RT_NULL;
static uint8_t s_imu_addr = 0u;
static uint8_t s_imu_who = 0u;
static struct rt_semaphore s_lcd_tx_sem;
static bool s_lcd_ready = false;
static bool s_lcd_asleep = false;
static uint8_t s_brightness = 85u;
static uint8_t s_disp_back_idx = 0u;
static bool s_first_full_flushed = false;

static volatile uint32_t s_touch_irq_cnt = 0u;
static bool s_touch_pressed = false;
static int16_t s_touch_down_x = 0;
static int16_t s_touch_down_y = 0;
static int16_t s_touch_last_x = 0;
static int16_t s_touch_last_y = 0;
static int64_t s_touch_down_ms = 0;
static bool s_touch_drag_bright = false;
static uint8_t s_touch_bright_base = 85u;
static bool s_touch_long_fired = false;
static bool s_wake_swallow_touch = false;

static botbod_sf32_player_t s_player;
static botbod_sf32_imu_engine_t s_imu_eng;
static bool s_imu_ready = false;
static bool s_media_ready = false;

/* 跨线程/串口安全事件标志（零锁单字节原子更新） */
static volatile uint32_t s_cmd_tap_cnt = 0u;
static volatile uint32_t s_cmd_flip_cnt = 0u;
static volatile int s_cmd_demo_req = -1;
static volatile int s_cmd_bright_req = -1;
static volatile int s_cmd_sleep_req = -1;
static volatile uint32_t s_cmd_mood_req = 0xFFFFFFFFu;
static volatile bool s_bench_active = false;
static int64_t s_bench_end_ms = 0;
static uint32_t s_bench_frames = 0u;
static uint64_t s_bench_dec_us = 0ULL;
static uint64_t s_bench_comp_us = 0ULL;
static uint64_t s_bench_wait_us = 0ULL;

/* 实时滑动遥测统计 */
static uint32_t s_stat_fps_x10 = 0u;
static uint32_t s_stat_dec_us = 0u;
static uint32_t s_stat_comp_us = 0u;
static uint32_t s_stat_wait_us = 0u;
static uint32_t s_stat_total_frames = 0u;
static uint32_t s_hclk_mhz = 240u;

/* ===================== 计时与缓存辅助 ===================== */

static void dwt_cycle_init(void) {
    CoreDebug->DEMCR |= CoreDebug_DEMCR_TRCENA_Msk;
    DWT->CYCCNT = 0u;
    DWT->CTRL |= DWT_CTRL_CYCCNTENA_Msk;
    uint32_t hz = HAL_RCC_GetHCLKFreq(CORE_ID_HCPU);
    if (hz >= 1000000u) {
        s_hclk_mhz = hz / 1000000u;
    }
}

static inline uint32_t dwt_now_cyc(void) {
    return DWT->CYCCNT;
}

static inline uint32_t cyc_to_us(uint32_t delta_cyc) {
    return delta_cyc / s_hclk_mhz;
}

static int64_t now_ms64(void) {
    static uint32_t s_last_ms32 = 0u;
    static uint64_t s_high_ms = 0ULL;
    uint32_t cur = (uint32_t)rt_tick_get_millisecond();
    if (cur < s_last_ms32) {
        s_high_ms += (1ULL << 32);
    }
    s_last_ms32 = cur;
    return (int64_t)(s_high_ms + (uint64_t)cur);
}

/* ===================== LCD 与硬件推屏 ===================== */

static rt_err_t lcd_tx_done_cb(rt_device_t dev, void *buffer) {
    (void)dev;
    (void)buffer;
    rt_sem_release(&s_lcd_tx_sem);
    return RT_EOK;
}

static void lcd_set_brightness_hw(uint8_t pct) {
    if (pct < 10u) pct = 10u;
    if (pct > 100u) pct = 100u;
    s_brightness = pct;
    if (s_lcd_ready && !s_lcd_asleep) {
        uint8_t val = pct;
        rt_device_control(s_lcd_dev, RTGRAPHIC_CTRL_SET_BRIGHTNESS, &val);
    }
}

static void lcd_set_sleep_hw(bool asleep) {
    if (!s_lcd_ready || s_lcd_asleep == asleep) return;
    s_lcd_asleep = asleep;
    if (asleep) {
        uint8_t zero = 0u;
        rt_device_control(s_lcd_dev, RTGRAPHIC_CTRL_SET_BRIGHTNESS, &zero);
        rt_device_control(s_lcd_dev, RTGRAPHIC_CTRL_POWEROFF, RT_NULL);
    } else {
        rt_device_control(s_lcd_dev, RTGRAPHIC_CTRL_POWERON, RT_NULL);
        uint8_t val = s_brightness;
        rt_device_control(s_lcd_dev, RTGRAPHIC_CTRL_SET_BRIGHTNESS, &val);
        s_first_full_flushed = false;
        botbod_sf32_imu_engine_reset(&s_imu_eng, now_ms64(), false);
    }
}

static bool lcd_init_hw(void) {
    s_lcd_dev = rt_device_find("lcd");
    if (!s_lcd_dev) {
        rt_kprintf("[botbod] 未找到 lcd 设备\n");
        return false;
    }
    if (rt_device_open(s_lcd_dev, RT_DEVICE_OFLAG_RDWR) != RT_EOK) {
        rt_kprintf("[botbod] 打开 lcd 设备失败\n");
        return false;
    }

    struct rt_device_graphic_info info;
    rt_memset(&info, 0, sizeof(info));
    rt_device_control(s_lcd_dev, RTGRAPHIC_CTRL_GET_INFO, &info);

    uint16_t fmt = RTGRAPHIC_PIXEL_FORMAT_RGB565;
    rt_device_control(s_lcd_dev, RTGRAPHIC_CTRL_SET_BUF_FORMAT, &fmt);
    rt_sem_init(&s_lcd_tx_sem, "bb_lcd", 1, RT_IPC_FLAG_FIFO);
    rt_device_set_tx_complete(s_lcd_dev, lcd_tx_done_cb);

    s_lcd_ready = true;
    lcd_set_brightness_hw(s_brightness);

    rt_kprintf("[botbod] LCD 就绪: %ux%u bpp=%u align=%u bright=%u%%\n",
               (unsigned)info.width, (unsigned)info.height,
               (unsigned)info.bits_per_pixel, (unsigned)info.draw_align,
               (unsigned)s_brightness);
    return true;
}

static uint32_t lcd_submit_async_band(uint16_t *fb, uint16_t y0, uint16_t y1,
                                      bool use_te, bool need_dcache_clean) {
    if (!s_lcd_ready || s_lcd_asleep) return 0u;
    /* 严格保证 CO5300 偶数起点与奇数终点对齐 */
    y0 = (uint16_t)(y0 & ~1u);
    if ((y1 & 1u) == 0u && y1 + 1u < BOTBOD_SCR_H) y1++;
    if (y1 >= BOTBOD_SCR_H) y1 = (uint16_t)(BOTBOD_SCR_H - 1u);

    uint16_t *band_ptr = fb + (size_t)y0 * BOTBOD_SCR_W;
    if (need_dcache_clean) {
        uint32_t band_bytes = (uint32_t)(y1 - y0 + 1u) * BOTBOD_SCR_W * sizeof(uint16_t);
        mpu_dcache_clean(band_ptr, band_bytes);
    }

    uint32_t t0 = dwt_now_cyc();
    rt_err_t err = rt_sem_take(&s_lcd_tx_sem, rt_tick_from_millisecond(500));
    uint32_t wait_us = cyc_to_us(dwt_now_cyc() - t0);
    if (err != RT_EOK) {
        rt_kprintf("[botbod] LCD 异步推屏等待超时\n");
        rt_sem_release(&s_lcd_tx_sem);
        return wait_us;
    }

    uint8_t te_flag = use_te ? 1u : 0u;
    rt_device_control(s_lcd_dev, RTGRAPHIC_CTRL_SET_NEXT_TE, &te_flag);
    rt_device_set_tx_complete(s_lcd_dev, lcd_tx_done_cb);

    lcd_flush_info_t flush;
    rt_memset(&flush, 0, sizeof(flush));
    flush.cmpr_rate = 0u;
    flush.color_format = RTGRAPHIC_PIXEL_FORMAT_RGB565;
    flush.pixel = (uint8_t *)band_ptr;
    flush.window.x0 = 0;
    flush.window.y0 = (int16_t)y0;
    flush.window.x1 = (int16_t)(BOTBOD_SCR_W - 1u);
    flush.window.y1 = (int16_t)y1;
    flush.pixel_area = flush.window;

    err = rt_device_control(s_lcd_dev, SF_GRAPHIC_CTRL_LCDC_FLUSH, &flush);
    if (err != RT_EOK) {
        rt_sem_release(&s_lcd_tx_sem);
        /* 回退到同步 draw_rect */
        struct rt_device_graphic_ops *ops = rt_graphix_ops(s_lcd_dev);
        if (ops && ops->set_window && ops->draw_rect) {
            ops->set_window(0, (int)y0, (int)(BOTBOD_SCR_W - 1u), (int)y1);
            ops->draw_rect((const char *)band_ptr, 0, (int)y0, (int)(BOTBOD_SCR_W - 1u), (int)y1);
        }
    }
    return wait_us;
}

/* 在无媒体包时绘制高对比度动态待机环（验证 60 FPS 点屏、触控与亮度均正常） */
static void draw_fallback_ring(uint16_t *fb, int64_t t_ms) {
    memset(fb, 0, (size_t)BOTBOD_SCR_W * BOTBOD_SCR_H * sizeof(uint16_t));
    const int cx = BOTBOD_SCR_W / 2;
    const int cy = BOTBOD_SCR_H / 2;
    float pulse = 1.0f + 0.08f * sinf((float)(uint32_t)t_ms * 0.004f);
    int r_out = (int)(110.0f * pulse);
    int r_in = r_out - 14;
    int r_out2 = r_out * r_out;
    int r_in2 = r_in * r_in;

    for (int y = cy - r_out - 2; y <= cy + r_out + 2; ++y) {
        if (y < 0 || y >= (int)BOTBOD_SCR_H) continue;
        int dy = y - cy;
        int dy2 = dy * dy;
        uint16_t *row = fb + (size_t)y * BOTBOD_SCR_W;
        for (int x = cx - r_out - 2; x <= cx + r_out + 2; ++x) {
            if (x < 0 || x >= (int)BOTBOD_SCR_W) continue;
            int dx = x - cx;
            int d2 = dx * dx + dy2;
            if (d2 <= r_out2 && d2 >= r_in2) {
                /* 琥珀金环 */
                row[x] = 0xFD64u;
            }
        }
    }
}

/* 指尖魔法波纹叠加（轻量高效，680 ms 淡出） */
static void draw_tap_ripple(uint16_t *fb, int16_t tx, int16_t ty, uint32_t age_ms, uint8_t stage) {
    if (age_ms >= 680u) return;
    float p = (float)age_ms / 680.0f;
    int rad = (int)(14.0f + 56.0f * p);
    uint8_t alpha = (uint8_t)((1.0f - p) * (1.0f - p) * 28.0f);
    if (alpha < 2u) return;

    static const uint16_t k_stage_col[5] = {0xFFE0u, 0x67FFu, 0xFD64u, 0xF81Fu, 0xFFE6u};
    uint16_t col = k_stage_col[stage <= 4u ? stage : 4u];

    int r_out = rad + 2;
    int r_in = (rad > 2) ? (rad - 2) : 0;
    int r_out2 = r_out * r_out;
    int r_in2 = r_in * r_in;

    int y0 = (ty - r_out < (int)BOTBOD_BAND_Y0) ? (int)BOTBOD_BAND_Y0 : (ty - r_out);
    int y1 = (ty + r_out > (int)BOTBOD_BAND_Y1) ? (int)BOTBOD_BAND_Y1 : (ty + r_out);
    int x0 = (tx - r_out < 0) ? 0 : (tx - r_out);
    int x1 = (tx + r_out >= (int)BOTBOD_SCR_W) ? ((int)BOTBOD_SCR_W - 1) : (tx + r_out);

    uint32_t c_pack = ((uint32_t)col | ((uint32_t)col << 16)) & 0x07E0F81Fu;
    uint32_t iw = 32u - alpha;
    /* EPIC 硬件刚写入 PSRAM 后，先失效目标行 D-Cache 再做 CPU 叠加并清理写回 */
    uint16_t *r_base = fb + (size_t)y0 * BOTBOD_SCR_W;
    uint32_t r_bytes = (uint32_t)(y1 - y0 + 1) * BOTBOD_SCR_W * sizeof(uint16_t);
    mpu_dcache_invalidate(r_base, r_bytes);
    for (int y = y0; y <= y1; ++y) {
        int dy = y - ty;
        int dy2 = dy * dy;
        uint16_t *row = fb + (size_t)y * BOTBOD_SCR_W;
        for (int x = x0; x <= x1; ++x) {
            int dx = x - tx;
            int d2 = dx * dx + dy2;
            if (d2 <= r_out2 && d2 >= r_in2) {
                uint16_t bg = row[x];
                uint32_t b_pack = ((uint32_t)bg | ((uint32_t)bg << 16)) & 0x07E0F81Fu;
                uint32_t m = ((b_pack * iw + c_pack * alpha) >> 5) & 0x07E0F81Fu;
                row[x] = (uint16_t)(m | (m >> 16));
            }
        }
    }
    mpu_dcache_clean(r_base, r_bytes);
}

/* 使用 SF32LB52 EPIC 2.5D 硬件 GPU 完成单槽居中搬运或双槽 8 帧硬件 Alpha 叠化 */
static bool epic_compose_band(uint16_t *dst_fb,
                              const uint16_t *cur_slot, int16_t cur_off_y,
                              const uint16_t *old_slot, int16_t old_off_y,
                              uint16_t src_w, uint16_t src_h, uint8_t w32) {
    const uint16_t band_h = (uint16_t)(BOTBOD_BAND_Y1 - BOTBOD_BAND_Y0 + 1u);
    const int16_t x0 = (int16_t)((BOTBOD_SCR_W - src_w) / 2u);
    const int16_t y_base = (int16_t)((BOTBOD_SCR_H - src_h) / 2u) - (int16_t)BOTBOD_BAND_Y0;

    EPIC_LayerConfigTypeDef layers[2];
    uint8_t layer_cnt = 0u;
    bool do_blend = (old_slot != NULL && w32 < 32u);

    if (do_blend) {
        HAL_EPIC_LayerConfigInit(&layers[0]);
        layers[0].data = (uint8_t *)old_slot;
        layers[0].color_mode = EPIC_COLOR_RGB565;
        layers[0].width = src_w;
        layers[0].height = src_h;
        layers[0].total_width = src_w;
        layers[0].x_offset = x0;
        layers[0].y_offset = (int16_t)(y_base + old_off_y);
        layers[0].color_en = false;
        layers[0].alpha = 255u;
        layers[0].ax_mode = ALPHA_BLEND_RGBCOLOR;

        HAL_EPIC_LayerConfigInit(&layers[1]);
        layers[1].data = (uint8_t *)cur_slot;
        layers[1].color_mode = EPIC_COLOR_RGB565;
        layers[1].width = src_w;
        layers[1].height = src_h;
        layers[1].total_width = src_w;
        layers[1].x_offset = x0;
        layers[1].y_offset = (int16_t)(y_base + cur_off_y);
        layers[1].color_en = false;
        layers[1].alpha = (uint8_t)(((uint32_t)w32 * 255u + 16u) / 32u);
        layers[1].ax_mode = ALPHA_BLEND_RGBCOLOR;
        layer_cnt = 2u;
    } else {
        HAL_EPIC_LayerConfigInit(&layers[0]);
        layers[0].data = (uint8_t *)cur_slot;
        layers[0].color_mode = EPIC_COLOR_RGB565;
        layers[0].width = src_w;
        layers[0].height = src_h;
        layers[0].total_width = src_w;
        layers[0].x_offset = x0;
        layers[0].y_offset = (int16_t)(y_base + cur_off_y);
        layers[0].color_en = false;
        layers[0].alpha = 255u;
        layers[0].ax_mode = ALPHA_BLEND_RGBCOLOR;
        layer_cnt = 1u;
    }

    EPIC_LayerConfigTypeDef out_layer;
    HAL_EPIC_LayerConfigInit(&out_layer);
    out_layer.data = (uint8_t *)(dst_fb + (size_t)BOTBOD_BAND_Y0 * BOTBOD_SCR_W);
    out_layer.color_mode = EPIC_COLOR_RGB565;
    out_layer.width = BOTBOD_SCR_W;
    out_layer.height = band_h;
    out_layer.total_width = BOTBOD_SCR_W;
    out_layer.x_offset = 0;
    out_layer.y_offset = 0;
    out_layer.color_en = true;
    out_layer.color_r = 0u;
    out_layer.color_g = 0u;
    out_layer.color_b = 0u;
    out_layer.alpha = 255u;

    if (drv_epic_blend(layers, layer_cnt, &out_layer, NULL) != RT_EOK) {
        return false;
    }
    drv_epic_wait_done();
    return true;
}

/* ===================== FT6146 触控驱动 ===================== */

static rt_err_t touch_rx_cb(rt_device_t dev, rt_size_t size) {
    (void)dev;
    (void)size;
    s_touch_irq_cnt++;
    return RT_EOK;
}

static void touch_init_hw(void) {
    s_touch_dev = rt_device_find("touch");
    if (!s_touch_dev) {
        rt_kprintf("[botbod] 未找到 touch 设备\n");
        return;
    }
    if (rt_device_open(s_touch_dev, RT_DEVICE_FLAG_RDONLY) != RT_EOK) {
        rt_kprintf("[botbod] 打开 touch 设备失败\n");
        s_touch_dev = RT_NULL;
        return;
    }
    s_touch_dev->rx_indicate = touch_rx_cb;
    rt_kprintf("[botbod] FT6146 触控就绪\n");
}

static void touch_poll(int64_t now_ms) {
    if (!s_touch_dev) return;
    struct touch_message msg;
    int guard = 0;
    while (s_touch_irq_cnt > 0u && guard < 16) {
        guard++;
        s_touch_irq_cnt--;
        rt_memset(&msg, 0, sizeof(msg));
        if (rt_device_read(s_touch_dev, 0, &msg, 1) <= 0) {
            break;
        }
        if (msg.event == TOUCH_EVENT_DOWN || msg.event == TOUCH_EVENT_MOVE) {
            int16_t x = (int16_t)msg.x;
            int16_t y = (int16_t)msg.y;
            if (!s_touch_pressed) {
                s_touch_pressed = true;
                s_touch_down_x = x;
                s_touch_down_y = y;
                s_touch_last_x = x;
                s_touch_last_y = y;
                s_touch_down_ms = now_ms;
                s_touch_long_fired = false;
                s_touch_drag_bright = (x >= (int16_t)(BOTBOD_SCR_W - 60u));
                s_touch_bright_base = s_brightness;
                if (s_lcd_asleep) {
                    /* 息屏首触仅唤醒亮屏，绝不穿透误触主页连招 */
                    lcd_set_sleep_hw(false);
                    s_wake_swallow_touch = true;
                } else {
                    s_wake_swallow_touch = false;
                }
            } else {
                s_touch_last_x = x;
                s_touch_last_y = y;
                if (!s_wake_swallow_touch && s_touch_drag_bright) {
                    int dy = s_touch_down_y - y;
                    if (dy > 16 || dy < -16) {
                        int target = (int)s_touch_bright_base + dy / 3;
                        if (target < 10) target = 10;
                        if (target > 100) target = 100;
                        lcd_set_brightness_hw((uint8_t)target);
                    }
                }
            }
        } else if (msg.event == TOUCH_EVENT_UP) {
            if (s_touch_pressed && !s_wake_swallow_touch) {
                int dx = s_touch_last_x - s_touch_down_x;
                int dy = s_touch_last_y - s_touch_down_y;
                int64_t dur = now_ms - s_touch_down_ms;
                int adx = dx >= 0 ? dx : -dx;
                int ady = dy >= 0 ? dy : -dy;
                if (!s_touch_long_fired) {
                    if (adx > 75 && adx > ady * 2) {
                        /* 横滑切换自动演示模式 */
                        botbod_sf32_player_set_demo(&s_player, !s_player.demo_mode, now_ms);
                        rt_kprintf("[botbod] 横滑切换演示模式: %s\n",
                                   s_player.demo_mode ? "开启" : "关闭");
                    } else if (adx < 32 && ady < 32 && dur < 500LL) {
                        /* 单击触发四段连招 + 指尖波纹 */
                        if (s_player.demo_mode) {
                            botbod_sf32_player_set_demo(&s_player, false, now_ms);
                        }
                        botbod_sf32_player_trigger_tap(&s_player, s_touch_last_x, s_touch_last_y, now_ms);
                    }
                }
            }
            s_touch_pressed = false;
            s_wake_swallow_touch = false;
        }
    }

    /* 长按（非拖拽）> 750ms 切换演示模式 */
    if (s_touch_pressed && !s_wake_swallow_touch && !s_touch_long_fired) {
        int adx = s_touch_last_x - s_touch_down_x;
        int ady = s_touch_last_y - s_touch_down_y;
        if (adx < 0) adx = -adx;
        if (ady < 0) ady = -ady;
        if (adx < 24 && ady < 24 && (now_ms - s_touch_down_ms) >= 750LL) {
            s_touch_long_fired = true;
            botbod_sf32_player_set_demo(&s_player, !s_player.demo_mode, now_ms);
            rt_kprintf("[botbod] 长按切换演示模式: %s\n",
                       s_player.demo_mode ? "开启" : "关闭");
        }
    }
}

/* ===================== LSM6DS3TR-C 六轴 IMU（直连 I2C 寄存器，零堆分配） ===================== */

#define LSM6_REG_WHO_AM_I 0x0Fu
#define LSM6_REG_CTRL1_XL 0x10u
#define LSM6_REG_CTRL2_G  0x11u
#define LSM6_REG_CTRL3_C  0x12u
#define LSM6_REG_OUTX_L_G 0x22u

/* CTRL1_XL=0x5C (208Hz, ±8g -> 0.244 mg/LSB), CTRL2_G=0x54 (208Hz, ±500dps -> 17.5 mdps/LSB) */
#define LSM6_ACC_SCALE_G   (0.000244f)
#define LSM6_GYR_SCALE_DPS (0.017500f)

static bool lsm6_i2c_read(struct rt_i2c_bus_device *bus, uint8_t addr,
                          uint8_t reg, uint8_t *dst, uint16_t len) {
    struct rt_i2c_msg msgs[2];
    msgs[0].addr = addr;
    msgs[0].flags = RT_I2C_WR;
    msgs[0].buf = &reg;
    msgs[0].len = 1u;
    msgs[1].addr = addr;
    msgs[1].flags = RT_I2C_RD;
    msgs[1].buf = dst;
    msgs[1].len = len;
    return rt_i2c_transfer(bus, msgs, 2) == 2;
}

static bool lsm6_i2c_write(struct rt_i2c_bus_device *bus, uint8_t addr,
                           uint8_t reg, uint8_t val) {
    uint8_t buf[2] = {reg, val};
    struct rt_i2c_msg msg;
    msg.addr = addr;
    msg.flags = RT_I2C_WR;
    msg.buf = buf;
    msg.len = 2u;
    return rt_i2c_transfer(bus, &msg, 1) == 1;
}

static void imu_init_hw(int64_t now_ms) {
    botbod_sf32_imu_engine_init(&s_imu_eng, now_ms);
    /* 立创黄山派板载传感器电源（PA30/PA38）与专用 I2C3 总线（PA40=SCL, PA39=SDA），与触摸屏 I2C1 物理隔离 */
    BSP_GPIO_Set(30, 1, 1);
    BSP_GPIO_Set(38, 1, 1);
    HAL_PIN_Set(PAD_PA40, I2C3_SCL, PIN_PULLUP, 1);
    HAL_PIN_Set(PAD_PA39, I2C3_SDA, PIN_PULLUP, 1);
    rt_thread_mdelay(20);

    static const uint8_t k_addrs[2] = {0x6Au, 0x6Bu};
    struct rt_i2c_bus_device *bus = (struct rt_i2c_bus_device *)rt_device_find("i2c3");
    if (!bus) {
        rt_kprintf("[botbod] 未找到 i2c3 总线，IMU 翻转彩蛋降级禁用\n");
        return;
    }

    for (size_t a = 0u; a < 2u && !s_imu_ready; ++a) {
        uint8_t who = 0u;
        if (!lsm6_i2c_read(bus, k_addrs[a], LSM6_REG_WHO_AM_I, &who, 1u)) {
            continue;
        }
        if (who == 0x6Au || who == 0x69u || who == 0x6Cu) {
            /* BDU=1 + IF_INC=1, 加速度 ±8g @ 208Hz, 陀螺仪 ±500dps @ 208Hz */
            if (lsm6_i2c_write(bus, k_addrs[a], LSM6_REG_CTRL3_C, 0x44u) &&
                lsm6_i2c_write(bus, k_addrs[a], LSM6_REG_CTRL1_XL, 0x5Cu) &&
                lsm6_i2c_write(bus, k_addrs[a], LSM6_REG_CTRL2_G, 0x54u)) {
                s_imu_bus = bus;
                s_imu_addr = k_addrs[a];
                s_imu_who = who;
                s_imu_ready = true;
                rt_kprintf("[botbod] LSM6DS3TR-C 六轴 IMU 就绪 (i2c3 addr=0x%02X who=0x%02X)\n",
                           (unsigned)s_imu_addr, (unsigned)s_imu_who);
            }
        }
    }
    if (!s_imu_ready) {
        rt_kprintf("[botbod] i2c3 未探测到 LSM6DS3TR-C (0x6A/0x6B)，IMU 翻转彩蛋降级禁用\n");
    }
}

static void imu_poll(int64_t now_ms) {
    static int64_t s_last_imu_ms = 0;
    if (!s_imu_ready || !s_imu_bus || s_lcd_asleep) return;
    if (now_ms - s_last_imu_ms < 16LL) return;
    s_last_imu_ms = now_ms;

    uint8_t raw[12];
    if (!lsm6_i2c_read(s_imu_bus, s_imu_addr, LSM6_REG_OUTX_L_G, raw, sizeof(raw))) {
        return;
    }

    int16_t gx_i = (int16_t)((uint16_t)raw[0] | ((uint16_t)raw[1] << 8));
    int16_t gy_i = (int16_t)((uint16_t)raw[2] | ((uint16_t)raw[3] << 8));
    int16_t gz_i = (int16_t)((uint16_t)raw[4] | ((uint16_t)raw[5] << 8));
    int16_t ax_i = (int16_t)((uint16_t)raw[6] | ((uint16_t)raw[7] << 8));
    int16_t ay_i = (int16_t)((uint16_t)raw[8] | ((uint16_t)raw[9] << 8));
    int16_t az_i = (int16_t)((uint16_t)raw[10] | ((uint16_t)raw[11] << 8));

    /* 黄山派 LSM6DS3TR-C 贴装于主板背面（正面朝上平放时原始 az ≈ -1g），绕 X 轴旋转 180° 对齐屏幕正面右手系 */
    float ax_g = (float)ax_i * LSM6_ACC_SCALE_G;
    float ay_g = -(float)ay_i * LSM6_ACC_SCALE_G;
    float az_g = -(float)az_i * LSM6_ACC_SCALE_G;
    float gx_dps = (float)gx_i * LSM6_GYR_SCALE_DPS;
    float gy_dps = -(float)gy_i * LSM6_GYR_SCALE_DPS;
    float gz_dps = -(float)gz_i * LSM6_GYR_SCALE_DPS;

    if (botbod_sf32_imu_engine_step(&s_imu_eng, now_ms, ax_g, ay_g, az_g,
                                    gx_dps, gy_dps, gz_dps)) {
        rt_kprintf("[botbod] 检测到 %s 180°/360° 翻转，触发 60 FPS 二段彩蛋 (count=%u)\n",
                   s_imu_eng.last_trigger_kind, (unsigned)s_imu_eng.flip_count);
        if (s_player.demo_mode) {
            botbod_sf32_player_set_demo(&s_player, false, now_ms);
        }
        botbod_sf32_player_trigger_flip_fx(&s_player, now_ms);
    }
}

/* ===================== 物理按键（KEY1 PA34 / KEY2 PA43） ===================== */

static void keys_init_hw(void) {
#ifdef BSP_KEY1_PIN
    rt_pin_mode(BSP_KEY1_PIN, PIN_MODE_INPUT);
#endif
#ifdef BSP_KEY2_PIN
    rt_pin_mode(BSP_KEY2_PIN, PIN_MODE_INPUT);
#endif
}

static void keys_poll(int64_t now_ms) {
    static bool s_k1_down = false;
    static int64_t s_k1_ts = 0;
    static bool s_k2_down = false;
    static int64_t s_k2_ts = 0;
    static bool s_k2_long = false;

#ifdef BSP_KEY1_PIN
    bool k1 = (rt_pin_read(BSP_KEY1_PIN) == PIN_HIGH);
    if (k1 && !s_k1_down) {
        s_k1_down = true;
        s_k1_ts = now_ms;
    } else if (!k1 && s_k1_down) {
        s_k1_down = false;
        int64_t dur = now_ms - s_k1_ts;
        if (dur >= 30LL && dur < 1500LL) {
            lcd_set_sleep_hw(!s_lcd_asleep);
            rt_kprintf("[botbod] KEY1 切换显示休眠: %s\n", s_lcd_asleep ? "息屏" : "亮屏");
        }
    }
#endif

#ifdef BSP_KEY2_PIN
    bool k2 = (rt_pin_read(BSP_KEY2_PIN) == PIN_HIGH);
    if (k2 && !s_k2_down) {
        s_k2_down = true;
        s_k2_ts = now_ms;
        s_k2_long = false;
    } else if (k2 && s_k2_down && !s_k2_long && (now_ms - s_k2_ts) >= 700LL) {
        s_k2_long = true;
        if (s_lcd_asleep) lcd_set_sleep_hw(false);
        botbod_sf32_player_set_demo(&s_player, !s_player.demo_mode, now_ms);
        rt_kprintf("[botbod] KEY2 长按切换演示模式: %s\n",
                   s_player.demo_mode ? "开启" : "关闭");
    } else if (!k2 && s_k2_down) {
        s_k2_down = false;
        if (!s_k2_long && (now_ms - s_k2_ts) >= 30LL) {
            if (s_lcd_asleep) {
                lcd_set_sleep_hw(false);
            } else {
                if (s_player.demo_mode) {
                    botbod_sf32_player_set_demo(&s_player, false, now_ms);
                }
                botbod_sf32_player_trigger_tap(&s_player, (int16_t)(BOTBOD_SCR_W / 2u),
                                               (int16_t)(BOTBOD_SCR_H / 2u), now_ms);
            }
        }
    }
#endif
}

/* ===================== MSH 串口验收与调试命令 ===================== */

static void botbod_print_status_json(void) {
    rt_kprintf("@botbod {\"ver\":\"%s\",\"board\":\"sf32lb52-lchspi-ulp\",\"scr\":[%u,%u],",
               BOTBOD_SF32_VERSION, (unsigned)BOTBOD_SCR_W, (unsigned)BOTBOD_SCR_H);
    rt_kprintf("\"media\":%s,\"pack\":\"%s\",\"frames\":%u,\"fps\":%u.%u,",
               s_media_ready ? "true" : "false",
               s_media_ready ? s_player.hdr.pack_id : "none",
               s_media_ready ? (unsigned)s_player.hdr.frame_count : 0u,
               (unsigned)(s_stat_fps_x10 / 10u), (unsigned)(s_stat_fps_x10 % 10u));
    rt_kprintf("\"dec_us\":%u,\"comp_us\":%u,\"wait_us\":%u,\"state\":%u,\"bright\":%u,",
               (unsigned)s_stat_dec_us, (unsigned)s_stat_comp_us, (unsigned)s_stat_wait_us,
               (unsigned)s_player.active_state, (unsigned)s_brightness);
    rt_kprintf("\"imu\":%s,\"ax\":%d,\"ay\":%d,\"az\":%d,\"flips\":%u}\n",
               s_imu_ready ? "true" : "false",
               (int)(s_imu_eng.ax_g * 1000.0f), (int)(s_imu_eng.ay_g * 1000.0f),
               (int)(s_imu_eng.az_g * 1000.0f), (unsigned)s_imu_eng.flip_count);
}

static int cmd_botbod(int argc, char **argv) {
    if (argc < 2 || strcmp(argv[1], "status") == 0) {
        botbod_print_status_json();
        return 0;
    }
    if (strcmp(argv[1], "tap") == 0) {
        s_cmd_tap_cnt++;
        rt_kprintf("@botbod tap ok\n");
        return 0;
    }
    if (strcmp(argv[1], "flip") == 0) {
        s_cmd_flip_cnt++;
        rt_kprintf("@botbod flip ok\n");
        return 0;
    }
    if (strcmp(argv[1], "demo") == 0) {
        if (argc >= 3 && strcmp(argv[2], "on") == 0) {
            s_cmd_demo_req = 1;
        } else if (argc >= 3 && strcmp(argv[2], "off") == 0) {
            s_cmd_demo_req = 0;
        } else {
            s_cmd_demo_req = s_player.demo_mode ? 0 : 1;
        }
        rt_kprintf("@botbod demo req=%d\n", s_cmd_demo_req);
        return 0;
    }
    if (strcmp(argv[1], "bright") == 0 && argc >= 3) {
        int val = atoi(argv[2]);
        if (val < 10) val = 10;
        if (val > 100) val = 100;
        s_cmd_bright_req = val;
        rt_kprintf("@botbod bright=%d\n", val);
        return 0;
    }
    if (strcmp(argv[1], "sleep") == 0 && argc >= 3) {
        s_cmd_sleep_req = (strcmp(argv[2], "on") == 0) ? 1 : 0;
        rt_kprintf("@botbod sleep=%d\n", s_cmd_sleep_req);
        return 0;
    }
    if (strcmp(argv[1], "mood") == 0 && argc >= 3) {
        s_cmd_mood_req = (uint32_t)atoi(argv[2]);
        rt_kprintf("@botbod mood=%u\n", (unsigned)s_cmd_mood_req);
        return 0;
    }
    if (strcmp(argv[1], "bench") == 0) {
        int sec = (argc >= 3) ? atoi(argv[2]) : 3;
        if (sec < 1) sec = 1;
        if (sec > 15) sec = 15;
        s_bench_frames = 0u;
        s_bench_dec_us = 0ULL;
        s_bench_comp_us = 0ULL;
        s_bench_wait_us = 0ULL;
        s_bench_end_ms = now_ms64() + (int64_t)sec * 1000LL;
        s_bench_active = true;
        rt_kprintf("@botbod bench start sec=%d\n", sec);
        return 0;
    }
    rt_kprintf("用法: botbod [status|tap|flip|demo [on|off]|bright <10..100>|sleep <on|off>|mood <0..5>|bench [sec]]\n");
    return 0;
}
MSH_CMD_EXPORT_ALIAS(cmd_botbod, botbod, BotBod SF32 60FPS 状态与交互验收命令);

/* ===================== 主入口与 60 FPS 渲染主循环 ===================== */

int main(void) {
    dwt_cycle_init();
    int64_t boot_ms = now_ms64();

    rt_kprintf("\n=== BotBod SF32LB52-ULP 原生 60 FPS 固件 v%s 启动 (HCLK=%u MHz) ===\n",
               BOTBOD_SF32_VERSION, (unsigned)s_hclk_mhz);

    /* 清零双显示缓冲与双工作槽 */
    memset(s_disp_fb, 0, sizeof(s_disp_fb));
    memset(s_slot_buf, 0, sizeof(s_slot_buf));

    /* 1. 初始化 EPIC 硬件 GPU、LCD（CO5300 390x450 QSPI + TE）、FT6146 触控、按键与 LSM6DS3TR-C 六轴 IMU */
    drv_gpu_open();
    lcd_init_hw();
    touch_init_hw();
    keys_init_hw();
    imu_init_hw(boot_ms);

    /* 2. 直接通过 XIP 映射打开 16 MB Flash 中的 BBDV01 60 FPS 媒体分区 */
    const uint8_t *media_ptr = (const uint8_t *)(uintptr_t)BOTBOD_MEDIA_REGION_START_ADDR;
    s_media_ready = botbod_sf32_player_init(
        &s_player, media_ptr, BOTBOD_MEDIA_REGION_SIZE,
        s_frame_table, BOTBOD_SF32_BBDV_MAX_FRAMES,
        s_slot_buf[0], s_slot_buf[1], BOTBOD_AVATAR_MAX, now_ms64());

    if (s_media_ready) {
        rt_kprintf("[botbod] BBDV01 XIP 媒体流就绪: pack=%s %ux%u @%uFPS clips=%u frames=%u size=%u B\n",
                   s_player.hdr.pack_id, (unsigned)s_player.hdr.width,
                   (unsigned)s_player.hdr.height, (unsigned)s_player.hdr.fps,
                   (unsigned)s_player.hdr.clip_count, (unsigned)s_player.hdr.frame_count,
                   (unsigned)s_player.hdr.total_bytes);
    } else {
        rt_kprintf("[botbod] 媒体分区 0x%08X 尚未烧录有效 BBDV01 包，进入动态自检环模式\n",
                   (unsigned)BOTBOD_MEDIA_REGION_START_ADDR);
    }

    botbod_print_status_json();

    /* 3. 60 FPS 主循环（解码合成与 LCDC 异步 DMA 推屏双缓冲重叠并行） */
    uint32_t seen_tap = 0u;
    uint32_t seen_flip = 0u;
    int64_t win_start_ms = now_ms64();
    uint32_t win_frames = 0u;
    uint64_t win_dec_us = 0ULL;
    uint64_t win_comp_us = 0ULL;
    uint64_t win_wait_us = 0ULL;

    while (1) {
        int64_t t_now = now_ms64();

        /* 消费来自 MSH 串口的控制指令 */
        if (s_cmd_bright_req >= 0) {
            lcd_set_brightness_hw((uint8_t)s_cmd_bright_req);
            s_cmd_bright_req = -1;
        }
        if (s_cmd_sleep_req >= 0) {
            lcd_set_sleep_hw(s_cmd_sleep_req != 0);
            s_cmd_sleep_req = -1;
        }
        if (s_cmd_demo_req >= 0) {
            botbod_sf32_player_set_demo(&s_player, s_cmd_demo_req != 0, t_now);
            s_cmd_demo_req = -1;
        }
        if (s_cmd_mood_req != 0xFFFFFFFFu) {
            botbod_sf32_player_set_mood(&s_player, (uint8_t)s_cmd_mood_req);
            s_cmd_mood_req = 0xFFFFFFFFu;
        }
        if (s_cmd_tap_cnt != seen_tap) {
            seen_tap = s_cmd_tap_cnt;
            if (s_lcd_asleep) lcd_set_sleep_hw(false);
            if (s_player.demo_mode) botbod_sf32_player_set_demo(&s_player, false, t_now);
            botbod_sf32_player_trigger_tap(&s_player, (int16_t)(BOTBOD_SCR_W / 2u),
                                           (int16_t)(BOTBOD_SCR_H / 2u), t_now);
        }
        if (s_cmd_flip_cnt != seen_flip) {
            seen_flip = s_cmd_flip_cnt;
            if (s_lcd_asleep) lcd_set_sleep_hw(false);
            if (s_player.demo_mode) botbod_sf32_player_set_demo(&s_player, false, t_now);
            botbod_sf32_player_trigger_flip_fx(&s_player, t_now);
        }

        /* 轮询物理按键、触控与六轴 IMU */
        keys_poll(t_now);
        touch_poll(t_now);
        imu_poll(t_now);

        if (!s_lcd_ready || s_lcd_asleep) {
            rt_thread_mdelay(20);
            continue;
        }

        uint16_t *dst_fb = s_disp_fb[s_disp_back_idx];
        uint32_t dec_us = 0u;
        uint32_t comp_us = 0u;
        bool need_clean = true;

        if (s_media_ready) {
            botbod_sf32_render_out_t r;
            uint32_t c0 = dwt_now_cyc();
            bool ok = botbod_sf32_player_step(&s_player, t_now, &r);
            if (ok && r.valid && r.slot_updated) {
                mpu_dcache_clean(s_player.slots[r.front_slot],
                                 (uint32_t)s_player.slot_w * s_player.slot_h * sizeof(uint16_t));
            }
            dec_us = cyc_to_us(dwt_now_cyc() - c0);

            if (ok && r.valid) {
                uint32_t c1 = dwt_now_cyc();
                const uint16_t *cur_p = s_player.slots[r.front_slot];
                const uint16_t *old_p = (r.blend_slot >= 0) ? s_player.slots[r.blend_slot] : NULL;

                /* 优先交由 SF32LB52 EPIC 2.5D 硬件 GPU 零 CPU 拷贝完成搬运与 8 帧双槽 Alpha 叠化 */
                if (epic_compose_band(dst_fb, cur_p, r.front_off_y_px,
                                      old_p, r.blend_off_y_px,
                                      s_player.slot_w, s_player.slot_h, r.blend_w32)) {
                    need_clean = false;
                } else {
                    uint16_t x0 = (uint16_t)((BOTBOD_SCR_W - s_player.slot_w) / 2u);
                    int16_t y_center = (int16_t)((BOTBOD_SCR_H - s_player.slot_h) / 2u);
                    uint16_t band_h = (uint16_t)(BOTBOD_BAND_Y1 - BOTBOD_BAND_Y0 + 1u);
                    botbod_sf32_blend_rgb565_rows(
                        dst_fb + (size_t)BOTBOD_BAND_Y0 * BOTBOD_SCR_W,
                        BOTBOD_SCR_W, band_h, x0, (int16_t)(y_center - (int16_t)BOTBOD_BAND_Y0),
                        cur_p, r.front_off_y_px,
                        old_p, r.blend_off_y_px,
                        s_player.slot_w, s_player.slot_h, s_player.slot_stride,
                        r.blend_w32);
                    need_clean = true;
                }

                if (r.tap_fx_active) {
                    draw_tap_ripple(dst_fb, r.tap_x, r.tap_y, r.tap_age_ms, r.combo_stage);
                }
                comp_us = cyc_to_us(dwt_now_cyc() - c1);
            }
        } else {
            uint32_t c1 = dwt_now_cyc();
            draw_fallback_ring(dst_fb, t_now);
            comp_us = cyc_to_us(dwt_now_cyc() - c1);
            need_clean = true;
        }

        uint32_t wait_us = 0u;
        if (!s_first_full_flushed) {
            mpu_dcache_clean(dst_fb, sizeof(s_disp_fb[0]));
            wait_us = lcd_submit_async_band(dst_fb, 0u, (uint16_t)(BOTBOD_SCR_H - 1u), true, false);
            s_first_full_flushed = true;
        } else {
            wait_us = lcd_submit_async_band(dst_fb, BOTBOD_BAND_Y0, BOTBOD_BAND_Y1, true, need_clean);
        }
        s_disp_back_idx ^= 1u;

        /* 统计真实帧率与分阶段微秒耗时 */
        s_stat_total_frames++;
        win_frames++;
        win_dec_us += dec_us;
        win_comp_us += comp_us;
        win_wait_us += wait_us;

        if (s_bench_active) {
            s_bench_frames++;
            s_bench_dec_us += dec_us;
            s_bench_comp_us += comp_us;
            s_bench_wait_us += wait_us;
            int64_t t_after = now_ms64();
            if (t_after >= s_bench_end_ms) {
                s_bench_active = false;
                uint32_t bf = s_bench_frames ? s_bench_frames : 1u;
                rt_kprintf("@botbod_bench {\"frames\":%u,\"fps\":%u.%u,\"dec_us\":%u,\"comp_us\":%u,\"wait_us\":%u,\"state\":%u}\n",
                           (unsigned)s_bench_frames,
                           (unsigned)(s_stat_fps_x10 / 10u), (unsigned)(s_stat_fps_x10 % 10u),
                           (unsigned)(s_bench_dec_us / bf),
                           (unsigned)(s_bench_comp_us / bf),
                           (unsigned)(s_bench_wait_us / bf),
                           (unsigned)s_player.active_state);
            }
        }

        int64_t t_end = now_ms64();
        int64_t win_dt = t_end - win_start_ms;
        if (win_dt >= 1000LL) {
            s_stat_fps_x10 = (uint32_t)((win_frames * 10000ULL) / (uint64_t)win_dt);
            s_stat_dec_us = win_frames ? (uint32_t)(win_dec_us / win_frames) : 0u;
            s_stat_comp_us = win_frames ? (uint32_t)(win_comp_us / win_frames) : 0u;
            s_stat_wait_us = win_frames ? (uint32_t)(win_wait_us / win_frames) : 0u;
            win_start_ms = t_end;
            win_frames = 0u;
            win_dec_us = 0ULL;
            win_comp_us = 0ULL;
            win_wait_us = 0ULL;
        }

        /* 给低优先级 MSH/触摸后台线程留 1 tick 呼吸窗口（仅在单帧余量充裕时让出） */
        if (dec_us + comp_us + wait_us < 12000u) {
            rt_thread_yield();
        }
    }
    return 0;
}
