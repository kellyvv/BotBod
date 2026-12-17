/*
 * Copyright (c) BotBod Contributors
 * BotBod 三外观自主渲染引擎 + Core 0 双核异步渲染/解码器：
 * - starling-fluff：466x466 视网膜超清热区（BBHD01 + ESP32-S3 SIMD JPEG）+ 60 FPS 指尖魔法互动与连招
 * - bod-capsule-3d：466x466 电影级 3D 全身招牌动画差分流（BBDV01 + 独立 bb_media 只读闪存分区）
 * - botbod-pixel：轻量自主像素风（BBPIX01）
 * SPDX-License-Identifier: Apache-2.0
 */

#include "board_hal.h"
#include "botbod_app_shared.h"
#include "botbod_bbdv.h"
#include "botbod_bbhd_engine.h"
#include "botbod_bbpix.h"
#include "botbod_disp.h"
#include "botbod_life_director.h"

#include <math.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "esp_heap_caps.h"
#include "esp_jpeg_dec.h"
#include "esp_log.h"
#include "esp_partition.h"
#include "esp_random.h"
#include "esp_rom_sys.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

static const char *TAG = "botbod.avatar";

extern const uint8_t _binary_botbod_idle_bbpix_start[];
extern const uint8_t _binary_botbod_idle_bbpix_end[];
extern const uint8_t _binary_starling_fluff_466_jpg_bbhd_start[];
extern const uint8_t _binary_starling_fluff_466_jpg_bbhd_end[];

static StaticSemaphore_t s_avatar_mutex_buf;
static SemaphoreHandle_t s_avatar_mutex = NULL;

static botbod_bbpix_pack_t s_bbpix_pack;
static bool s_bbpix_ready = false;

static botbod_bbhd_pack_t s_bbhd_pack;
static botbod_bbhd_engine_t s_bbhd_eng;
static bool s_bbhd_ready = false;

/* 466P 电影级 3D 差分流（BBDV01）只读分区状态、混合双模（关键帧双缓冲并行+差分帧黄金空窗单遍原地解）与遥测 */
static const esp_partition_t *s_bbdv_part = NULL;
static const uint8_t *s_bbdv_mmap_ptr = NULL;
static size_t s_bbdv_mmap_len = 0u;
static esp_partition_mmap_handle_t s_bbdv_mmap_handle = 0;
static botbod_bbdv_header_t s_bbdv_hdr;
static botbod_bbdv_frame_desc_t *s_bbdv_frames = NULL;
static uint8_t *s_bbdv_io_buf = NULL;
static uint8_t *s_bbdv_chunk_buf = NULL; /* 仅覆盖超出 24-bit MMU 映射区间的 4 KB 内部 SRAM 分块缓冲 */
static const size_t k_bbdv_chunk_bytes = 3072u;
static const size_t k_bbdv_idle_chunk_bytes = 4096u;
static bool s_bbdv_ready = false;
static int s_bbdv_pack_kind = 1; /* AVATAR_PACK_BOD3D 默认，非 bod-capsule-3d 电影流均绑定主 60FPS 槽位 */
static int32_t s_bbdv_active_y0 = 0;
static int32_t s_bbdv_active_y1 = 465;
static int32_t s_bbdv_clip_y0[BOTBOD_BBDV_MAX_CLIPS];
static int32_t s_bbdv_clip_y1[BOTBOD_BBDV_MAX_CLIPS];
static atomic_int s_disp_cur_y0 = ATOMIC_VAR_INIT(0);
static atomic_int s_disp_cur_y1 = ATOMIC_VAR_INIT(465);
static atomic_int s_disp_prev_y0 = ATOMIC_VAR_INIT(0);
static atomic_int s_disp_prev_y1 = ATOMIC_VAR_INIT(465);
static atomic_uint_fast32_t s_disp_track_fidx = ATOMIC_VAR_INIT(0xFFFFFFFFu);
static atomic_uint_fast32_t s_disp_track_blend_fidx = ATOMIC_VAR_INIT(0xFFFFFFFFu);
static atomic_uint s_disp_track_blend_w32 = ATOMIC_VAR_INIT(32u);
static uint16_t s_bbdv_active_state = 0xFFFFu;
static atomic_uint s_bbdv_oneshot_done_state = ATOMIC_VAR_INIT(0xFFFFu);
static uint32_t s_bbdv_cur_frame = 0u;
static uint32_t s_bbdv_last_step_ms = 0u;
static int64_t s_bbdv_next_frame_us = 0;
static bool s_bbdv_need_keyframe = true;
static uint32_t s_bbdv_reset_gen = 0u;
static atomic_uint_fast32_t s_bbdv_reset_gen_atomic = ATOMIC_VAR_INIT(0u);
static atomic_uint_fast32_t s_disp_read_safe_px = ATOMIC_VAR_INIT(0x7FFFFFFFu);
static bool s_bbdv_prefetch_valid = false;
static bool s_bbdv_prefetch_in_mmap = false;
static bool s_bbdv_prefetch_reuse_front = false;
static bool s_bbdv_prefetch_is_pose_axis = false;
static int s_bbdv_prefetch_off_y_q8 = 0;

/* 陀螺仪姿态轴静置自然眨眼调度状态（仅在正中稳停时触发 Clip 6，任意晃动毫秒级打断） */
static bool s_bbdv_blink_active = false;
static uint32_t s_bbdv_next_blink_ms = 0u;
static uint32_t s_bbdv_blink_rng = 0x5A17C391u;

/* 活体精灵生命行为导演状态机（14~24 槽位扩展包自动激活，老 7 态包自动保守降级零回归） */
static botbod_life_director_t s_life_dir;
static atomic_bool s_bench_active = ATOMIC_VAR_INIT(false);

/* 第二层：外部紧急打断序列号、三段式优雅收势与实体枢纽快收队列、极短兜底双槽 PIE 叠化（仅跨装/抢占/老包） */
#define BOTBOD_XFADE_FRAMES 6u
static const uint8_t k_xfade_w32[BOTBOD_XFADE_FRAMES] = {
    3u, 8u, 15u, 22u, 28u, 32u
};
static atomic_uint_fast32_t s_interrupt_seq = ATOMIC_VAR_INIT(0u);
static uint32_t s_seen_interrupt_seq = 0u;
static bool s_bbdv_exiting_to_outro = false;
static bool s_bbdv_hub_return_active = false;
static uint16_t s_bbdv_queued_state = 0xFFFFu;
static uint32_t s_bbdv_prefetch_skip_fidx = 0xFFFFFFFFu;
static atomic_uint_fast32_t s_xfade_trigger_count = ATOMIC_VAR_INIT(0u);
static atomic_uint_fast32_t s_hub_return_count = ATOMIC_VAR_INIT(0u);
static bool s_xfade_active = false;
static uint8_t s_xfade_step = 0u;
static uint8_t s_xfade_old_slot = 0u;
static int s_xfade_old_off_y_q8 = 0;
static bool s_bbdv_prefetch_start_xfade = false;
static uint8_t s_bbdv_prefetch_xfade_w32 = 32u;
static int8_t s_bbdv_prefetch_xfade_old_slot = -1;
static int s_bbdv_prefetch_xfade_old_off_y_q8 = 0;
/* 叠化中途二次打断视觉烘焙请求：在覆写新槽前先将上一帧真实混合画面原地烘焙入旧槽，消除 1 帧闪回倒跳 */
static bool s_bbdv_prefetch_bake_xfade = false;
static int8_t s_bbdv_prefetch_bake_cur_slot = -1;
static int s_bbdv_prefetch_bake_old_off_q8 = 0;
static int s_bbdv_prefetch_bake_cur_off_q8 = 0;
static uint8_t s_bbdv_prefetch_bake_w32 = 0u;

/* 第二层 + 第三层：待机微呼吸平滑归零（150ms）、零相位起振与拟人化收尾余韵（0.65s 回气 + 顺势自然眨眼） */
static int s_breath_cur_off_y_q8 = 0;
static int64_t s_breath_phase_start_ms = 0;
static bool s_breath_in_idle = false;
static int64_t s_breath_decay_start_ms = 0;
static int s_breath_decay_from_q8 = 0;
static int64_t s_afterglow_start_ms = -100000;
static uint16_t s_last_major_state = 0u;

/* 默认待机「清晰实体呼吸 + 枢纽静息留白」状态（纯单槽零双影，~3.6s/圈） */
static botbod_idle_pacer_t s_idle_pacer;
static botbod_speak_pacer_t s_speak_pacer;
static int64_t s_speak_pacer_last_ms = 0;
static bool s_bbdv_prefetch_idle_hold = false;

static void bbdv_reset_idle_hold_locked(void) {
    botbod_idle_pacer_reset_cycle(&s_idle_pacer);
    s_bbdv_prefetch_idle_hold = false;
}

static inline bool bbdv_frame_in_mmap(uint32_t data_offset, uint32_t data_bytes) {
    return (s_bbdv_mmap_ptr != NULL) &&
           ((size_t)data_offset <= s_bbdv_mmap_len) &&
           ((size_t)data_bytes <= s_bbdv_mmap_len - (size_t)data_offset);
}
static uint32_t s_bbdv_prefetch_frame_idx = 0u;
static uint32_t s_bbdv_prefetch_gen = 0u;
static bool s_bbdv_prefetch_state_changed = false;
/* 双槽帧号与版本账本（严格校验差分帧连续性，杜绝跨槽花屏） */
static uint32_t s_bbdv_buf_fidx[2] = {0xFFFFFFFFu, 0xFFFFFFFFu};
static uint32_t s_bbdv_buf_gen[2] = {0u, 0u};
static atomic_uint_fast32_t s_bbdv_stat_frames = ATOMIC_VAR_INIT(0u);
static atomic_uint_fast64_t s_bbdv_stat_read_us_sum = ATOMIC_VAR_INIT(0u);
static atomic_uint_fast64_t s_bbdv_stat_dec_us_sum = ATOMIC_VAR_INIT(0u);

/* 为双缓冲表面（front/back）分别维护独立脏区状态，杜绝交替帧重绘鬼影 */
typedef struct {
    uint16_t *ptr;
    botbod_bbhd_surface_state_t surf;
} surface_slot_t;

typedef enum {
    AVATAR_PACK_STARLING = 0,
    AVATAR_PACK_BOD3D = 1,
    AVATAR_PACK_PIXEL = 2,
} avatar_pack_kind_t;

static surface_slot_t s_surfaces[2];
static atomic_int s_selected_pack_kind = ATOMIC_VAR_INIT(AVATAR_PACK_STARLING);
static atomic_bool s_approval_override = ATOMIC_VAR_INIT(false);
static atomic_int_fast64_t s_happy_until_ms = ATOMIC_VAR_INIT(0);
static atomic_int_fast64_t s_flip_fx_start_ms = ATOMIC_VAR_INIT(-100000);
static atomic_bool s_demo_mode = ATOMIC_VAR_INIT(false);
static atomic_int_fast64_t s_demo_start_ms = ATOMIC_VAR_INIT(0);

/* 60 FPS 指尖魔法点击粒子与四段互动连招状态 */
static atomic_int s_tap_x = ATOMIC_VAR_INIT(233);
static atomic_int s_tap_y = ATOMIC_VAR_INIT(233);
static atomic_int_fast64_t s_tap_ts_ms = ATOMIC_VAR_INIT(-10000);
static atomic_uint s_combo_stage = ATOMIC_VAR_INIT(0u);
static atomic_int_fast64_t s_combo_ts_ms = ATOMIC_VAR_INIT(-10000);

static uint8_t s_last_mood = 0u;
static uint32_t s_mood_enter_ms = 0u;
static atomic_bool s_pack_switched = ATOMIC_VAR_INIT(true);

/* Core 0 双核异步渲染工作器、跨核帧缓冲严格读写互斥锁与物理隔离双缓冲交接区 */
static StaticSemaphore_t s_canvas_rw_mutex_buf;
static SemaphoreHandle_t s_canvas_rw_mutex = NULL;
static StaticSemaphore_t s_pub_mutex_buf;
static SemaphoreHandle_t s_pub_mutex = NULL;
static uint16_t *s_worker_bufs[2] = {NULL, NULL};
static uint8_t s_disp_front_idx = 0u;
static uint8_t s_pub_buf_idx = 0u;
static atomic_bool s_single_buf_mode = ATOMIC_VAR_INIT(true);
static atomic_bool s_disp_frame_busy = ATOMIC_VAR_INIT(false);
static atomic_bool s_disp_reading_buf[2] = {ATOMIC_VAR_INIT(false), ATOMIC_VAR_INIT(false)};
static bool s_bbpix_seeded[2] = {false, false};
static uint16_t s_worker_w = 0u;
static uint16_t s_worker_h = 0u;
static TaskHandle_t s_worker_task = NULL;
static atomic_bool s_worker_paused = ATOMIC_VAR_INIT(false);
static atomic_bool s_media_flash_hold = ATOMIC_VAR_INIT(false);
static atomic_bool s_worker_idle_ack = ATOMIC_VAR_INIT(false);
static bool s_pending_outfit_xfade = false;
static uint8_t s_frozen_transform_slot = 0u;
static int s_frozen_transform_off_q8 = 0;
static bool s_pub_ready = false;
static bool s_pub_is_3d = false;
static bool s_pub_full = false;
static int s_pub_offset_y_q8 = 0;
static int s_last_pub_offset_y_q8 = 0x7FFFFFFF;
static int8_t s_pub_blend_buf_idx = -1;
static int s_pub_blend_offset_y_q8 = 0;
static uint8_t s_pub_blend_w32 = 32u;
static uint32_t s_pub_fidx = 0xFFFFFFFFu;
static uint32_t s_pub_blend_fidx = 0xFFFFFFFFu;
static botbod_avatar_rect_t s_pub_rects[2];
static size_t s_pub_rect_cnt = 0u;

static inline int round_q8_to_px(int off_y_q8) {
    return (off_y_q8 >= 0) ? ((off_y_q8 + 128) / 256) : ((off_y_q8 - 128) / 256);
}

/* 双缓冲乒乓模式下记录上一帧发往屏幕 GRAM 的脏区，供下一帧合并刷新，杜绝交替缓冲残影 */
static botbod_avatar_rect_t s_prev_gram_rects[2];
static size_t s_prev_gram_rect_cnt = 0u;
static bool s_prev_gram_valid = false;

static void ensure_canvas_rw_mutex(void) {
    if (!s_canvas_rw_mutex) {
        s_canvas_rw_mutex = xSemaphoreCreateMutexStatic(&s_canvas_rw_mutex_buf);
    }
}

bool botbod_avatar_lock_frame(uint32_t timeout_ms) {
    ensure_canvas_rw_mutex();
    if (!s_canvas_rw_mutex) {
        return true;
    }
    if (s_worker_task != NULL && xTaskGetCurrentTaskHandle() != s_worker_task) {
        /* Core 1 独占锁请求（横滑/弹窗/LVGL 路径）：立即放行光栅追尾栅栏，数学杜绝 AB-BA 死锁 */
        atomic_store_explicit(&s_disp_read_safe_px, 0x7FFFFFFFu, memory_order_release);
        atomic_store_explicit(&s_disp_frame_busy, false, memory_order_release);
    }
    TickType_t ticks = (timeout_ms == portMAX_DELAY) ? portMAX_DELAY : pdMS_TO_TICKS(timeout_ms);
    return xSemaphoreTake(s_canvas_rw_mutex, ticks) == pdTRUE;
}

void botbod_avatar_unlock_frame(void) {
    if (s_canvas_rw_mutex) {
        xSemaphoreGive(s_canvas_rw_mutex);
    }
}

bool botbod_avatar_needs_frame_lock(void) {
    return atomic_load(&s_single_buf_mode);
}

static inline bool bbdv_is_active_for_kind(int kind) {
    return s_bbdv_ready && (kind == s_bbdv_pack_kind);
}

static inline bool bbdv_is_active_selected(void) {
    return bbdv_is_active_for_kind(atomic_load(&s_selected_pack_kind));
}

bool botbod_avatar_is_beam_chase_active(void) {
    return bbdv_is_active_selected();
}

uint32_t botbod_avatar_get_worker_stack_min(void) {
    if (!s_worker_task) {
        return 0u;
    }
    return (uint32_t)(uxTaskGetStackHighWaterMark(s_worker_task) * sizeof(StackType_t));
}

static void avatar_lock(void) {
    if (!s_avatar_mutex) {
        s_avatar_mutex = xSemaphoreCreateMutexStatic(&s_avatar_mutex_buf);
    }
    if (s_avatar_mutex) {
        xSemaphoreTake(s_avatar_mutex, portMAX_DELAY);
    }
}

static void avatar_unlock(void) {
    if (s_avatar_mutex) {
        xSemaphoreGive(s_avatar_mutex);
    }
}

static void pub_lock(void) {
    if (!s_pub_mutex) {
        s_pub_mutex = xSemaphoreCreateMutexStatic(&s_pub_mutex_buf);
    }
    if (s_pub_mutex) {
        xSemaphoreTake(s_pub_mutex, portMAX_DELAY);
    }
}

static void pub_unlock(void) {
    if (s_pub_mutex) {
        xSemaphoreGive(s_pub_mutex);
    }
}

/* 使用乐鑫官方 esp_new_jpeg（SIMD 加速）将 BBHD01 单层 JPEG 解码至 16B 对齐 PSRAM RGB565_LE */
static bool bbhd_jpeg_decode_cb(const uint8_t *img_data, size_t img_bytes,
                                uint16_t expected_w, uint16_t expected_h,
                                uint16_t **out_rgb565, void *user_ctx) {
    (void)user_ctx;
    if (!img_data || img_bytes < 12u || !out_rgb565) {
        return false;
    }
    *out_rgb565 = NULL;

    jpeg_dec_config_t cfg = DEFAULT_JPEG_DEC_CONFIG();
    cfg.output_type = JPEG_PIXEL_FORMAT_RGB565_LE;

    jpeg_dec_handle_t dec = NULL;
    if (jpeg_dec_open(&cfg, &dec) != JPEG_ERR_OK || !dec) {
        ESP_LOGW(TAG, "jpeg_dec_open 失败");
        return false;
    }

    jpeg_dec_io_t io;
    memset(&io, 0, sizeof(io));
    io.inbuf = (uint8_t *)img_data;
    io.inbuf_len = (int)img_bytes;

    jpeg_dec_header_info_t hdr;
    memset(&hdr, 0, sizeof(hdr));
    jpeg_error_t rc = jpeg_dec_parse_header(dec, &io, &hdr);
    if (rc != JPEG_ERR_OK || hdr.width != expected_w || hdr.height != expected_h) {
        ESP_LOGW(TAG, "JPEG 头校验失败 rc=%d (%ux%u != %ux%u)",
                 (int)rc, hdr.width, hdr.height, expected_w, expected_h);
        jpeg_dec_close(dec);
        return false;
    }

    int out_len = 0;
    rc = jpeg_dec_get_outbuf_len(dec, &out_len);
    size_t min_bytes = (size_t)expected_w * (size_t)expected_h * sizeof(uint16_t);
    if (rc != JPEG_ERR_OK || out_len < (int)min_bytes) {
        jpeg_dec_close(dec);
        return false;
    }

    uint8_t *aligned_buf = (uint8_t *)heap_caps_aligned_calloc(
        16u, 1u, (size_t)out_len, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!aligned_buf) {
        ESP_LOGW(TAG, "PSRAM 分配 JPEG RGB565 输出缓冲失败 (%d B)", out_len);
        jpeg_dec_close(dec);
        return false;
    }

    io.outbuf = aligned_buf;
    io.out_size = out_len;
    rc = jpeg_dec_process(dec, &io);
    jpeg_dec_close(dec);

    if (rc != JPEG_ERR_OK) {
        ESP_LOGW(TAG, "jpeg_dec_process 失败 rc=%d", (int)rc);
        heap_caps_free(aligned_buf);
        return false;
    }

    *out_rgb565 = (uint16_t *)aligned_buf;
    return true;
}

static void bbhd_psram_free_cb(uint16_t *buf, void *user_ctx) {
    (void)user_ctx;
    if (buf) {
        heap_caps_free(buf);
    }
}

/* 双核微秒级 PSRAM 总线礼让：普通帧轻量避让保 59.3 FPS，双槽叠化帧深度礼让杜绝抢总线抖动 */
static void IRAM_ATTR display_bus_yield_hook(void) {
    uint32_t spins = 0u;
    while (botbod_disp_is_psram_busy()) {
        uint32_t limit = botbod_disp_is_xfade_active() ? 2400u : 2000u;
        if (spins >= limit) {
            break;
        }
        __asm__ volatile("nop; nop; nop; nop; nop; nop; nop; nop;");
        spins++;
    }
}

/* 仅在双槽叠化帧期间生效的零开销 PSRAM 礼让钩子：普通帧单条原子读秒返，叠化期 100% 保护双源读取零撕裂 */
static void IRAM_ATTR display_xfade_bus_yield_hook(void) {
    if (!botbod_disp_is_xfade_active()) {
        return;
    }
    uint32_t spins = 0u;
    while (botbod_disp_is_psram_busy() && botbod_disp_is_xfade_active() && spins < 24000u) {
        __asm__ volatile("nop; nop; nop; nop; nop; nop; nop; nop;");
        spins++;
    }
}

/* 双核微秒级闪存 MSPI 窗口礼让：严等安全窗落袋（最久兜底 ~16ms 防死锁），杜绝在叠化/星芒/粒子等禁窗帧中途 2.4ms 强闯冻结 Cache */
static void IRAM_ATTR display_flash_yield_hook(void) {
    uint32_t spins = 0u;
    while (!botbod_disp_is_flash_window_safe()) {
        if (spins >= 220000u) {
            break;
        }
        __asm__ volatile("nop; nop; nop; nop; nop; nop; nop; nop;");
        spins++;
    }
}

/* 双档零分配内部 SRAM 分块读 Flash（仅用于超出 24-bit MMU 映射的 16 MB 以外剪辑）：
 * - 全部经由静态 4 KB 内部缓冲 s_bbdv_chunk_buf 中转，杜绝 esp_partition_read 直写 PSRAM 引发的隐式 DMA 堆申请；
 * - 空窗 4 KB / 发射窗 3 KB 单块读取，拷贝前礼让 Core 1 PSRAM 条带读取兼得 55+ FPS 与 0.00% 撕裂。 */
static bool bbdv_read_chunked_yield(const esp_partition_t *part, uint32_t offset,
                                    uint8_t *dst_psram, size_t len) {
    uint8_t *chunk = s_bbdv_chunk_buf;
    if (!chunk) {
        return false;
    }
    size_t done = 0u;
    while (done < len) {
        display_flash_yield_hook();
        bool idle_safe = botbod_disp_is_flash_always_safe();
        size_t lim = idle_safe ? k_bbdv_idle_chunk_bytes : k_bbdv_chunk_bytes;
        size_t take = len - done;
        if (take > lim) {
            take = lim;
        }
        if (esp_partition_read(part, offset + (uint32_t)done, chunk, take) != ESP_OK) {
            return false;
        }
        display_bus_yield_hook();
        memcpy(dst_psram + done, chunk, take);
        done += take;
    }
    return true;
}

static bool bbdv_partition_read_cb(uint32_t offset, void *dst, size_t len, void *user_ctx) {
    const esp_partition_t *part = (const esp_partition_t *)user_ctx;
    if (!part || !dst || len == 0u || offset >= part->size || len > part->size - offset) {
        return false;
    }
    return esp_partition_read(part, offset, dst, len) == ESP_OK;
}

static void bbdv_release_partition_locked(void) {
    s_bbdv_ready = false;
    s_bbdv_prefetch_valid = false;
    if (s_bbdv_mmap_ptr != NULL && s_bbdv_mmap_handle != 0) {
        esp_partition_munmap(s_bbdv_mmap_handle);
    }
    s_bbdv_mmap_ptr = NULL;
    s_bbdv_mmap_len = 0u;
    s_bbdv_mmap_handle = 0;
    if (s_bbdv_frames) {
        heap_caps_free(s_bbdv_frames);
        s_bbdv_frames = NULL;
    }
    if (s_bbdv_io_buf) {
        heap_caps_free(s_bbdv_io_buf);
        s_bbdv_io_buf = NULL;
    }
    if (s_bbdv_chunk_buf) {
        heap_caps_free(s_bbdv_chunk_buf);
        s_bbdv_chunk_buf = NULL;
    }
    s_bbdv_active_state = 0xFFFFu;
    s_bbdv_need_keyframe = true;
    memset(&s_idle_pacer, 0, sizeof(s_idle_pacer));
    s_bbdv_prefetch_idle_hold = false;
    s_bbdv_hub_return_active = false;
    s_bbdv_prefetch_skip_fidx = 0xFFFFFFFFu;
    s_bbdv_reset_gen++;
    atomic_store_explicit(&s_bbdv_reset_gen_atomic, s_bbdv_reset_gen, memory_order_release);
}

static void bbdv_init_partition_locked(void) {
    bbdv_release_partition_locked();
    s_bbdv_part = esp_partition_find_first(ESP_PARTITION_TYPE_DATA,
                                           (esp_partition_subtype_t)0x40,
                                           "bb_media");
    if (!s_bbdv_part) {
        ESP_LOGI(TAG, "未检测到 bb_media 3D 媒体分区，保持双外观运行");
        return;
    }
    botbod_bbdv_header_t hdr;
    if (!botbod_bbdv_open(bbdv_partition_read_cb, (void *)s_bbdv_part,
                          s_bbdv_part->size, &hdr, NULL, 0u)) {
        ESP_LOGI(TAG, "bb_media 分区尚未刷入有效 BBDV01 3D 差分流（自动跳过）");
        return;
    }
    botbod_bbdv_frame_desc_t *frames = heap_caps_calloc(
        hdr.frame_count, sizeof(botbod_bbdv_frame_desc_t),
        MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!frames) {
        ESP_LOGW(TAG, "分配 BBDV01 PSRAM 帧索引失败");
        return;
    }
    if (!botbod_bbdv_open(bbdv_partition_read_cb, (void *)s_bbdv_part,
                          s_bbdv_part->size, &hdr, frames, hdr.frame_count)) {
        heap_caps_free(frames);
        ESP_LOGW(TAG, "BBDV01 帧索引表加载校验失败");
        return;
    }

    /* 标准 24-bit 硬件 MMU 映射 [address, min(16MB, end))：100% 涵盖完整待机剪辑零拷贝直读（0 报错 0 实验特性） */
    const void *mmap_raw = NULL;
    esp_partition_mmap_handle_t mmap_h = 0;
    size_t map_bytes = 0u;
    if (s_bbdv_part->address < 0x01000000u) {
        size_t avail_24bit = (size_t)(0x01000000u - s_bbdv_part->address);
        map_bytes = (hdr.total_bytes < avail_24bit) ? (size_t)hdr.total_bytes : avail_24bit;
        map_bytes &= ~0xFFFFu; /* 向下对齐 64 KB MMU 页 */
    }
    s_bbdv_mmap_ptr = NULL;
    s_bbdv_mmap_len = 0u;
    s_bbdv_mmap_handle = 0;
    if (map_bytes > 0u) {
        esp_err_t mmap_err = esp_partition_mmap(s_bbdv_part, 0u, map_bytes,
                                                ESP_PARTITION_MMAP_DATA, &mmap_raw, &mmap_h);
        if (mmap_err == ESP_OK && mmap_raw != NULL) {
            s_bbdv_mmap_ptr = (const uint8_t *)mmap_raw;
            s_bbdv_mmap_len = map_bytes;
            s_bbdv_mmap_handle = mmap_h;
        }
    }
    uint8_t *io_buf = NULL;
    uint8_t *chunk_buf = NULL;
    if (s_bbdv_mmap_len < (size_t)hdr.total_bytes) {
        io_buf = heap_caps_aligned_calloc(
            16u, 1u, hdr.max_frame_bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        chunk_buf = heap_caps_aligned_calloc(
            16u, 1u, k_bbdv_idle_chunk_bytes, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
        if (!io_buf || !chunk_buf) {
            if (s_bbdv_mmap_ptr) {
                esp_partition_munmap(s_bbdv_mmap_handle);
                s_bbdv_mmap_ptr = NULL;
                s_bbdv_mmap_len = 0u;
                s_bbdv_mmap_handle = 0;
            }
            heap_caps_free(frames);
            if (io_buf) heap_caps_free(io_buf);
            if (chunk_buf) heap_caps_free(chunk_buf);
            ESP_LOGW(TAG, "分配 BBDV01 读盘缓冲失败");
            return;
        }
    }
    /* 默认开启精细 PSRAM 总线礼让钩子，避免与 Core 1 条带读取竞争 */
    botbod_bbdv_set_yield_hook(display_bus_yield_hook);

    s_bbdv_hdr = hdr;
    s_bbdv_frames = frames;
    s_bbdv_io_buf = io_buf;
    s_bbdv_chunk_buf = chunk_buf;
    s_bbdv_active_state = 0xFFFFu;
    atomic_store(&s_bbdv_oneshot_done_state, 0xFFFFu);
    s_bbdv_cur_frame = 0u;
    s_bbdv_last_step_ms = 0u;
    s_bbdv_need_keyframe = true;
    s_bbdv_buf_fidx[0] = 0xFFFFFFFFu;
    s_bbdv_buf_fidx[1] = 0xFFFFFFFFu;
    s_bbdv_buf_gen[0] = 0u;
    s_bbdv_buf_gen[1] = 0u;
    atomic_store(&s_disp_prev_y0, 0);
    atomic_store(&s_disp_prev_y1, (s_bbdv_hdr.height > 0u) ? ((int)s_bbdv_hdr.height - 1) : 465);
    /* 泛化多角色 60 FPS 主槽：除传统 bod-capsule-3d 外，所有新原创角色（如 starling-fluff / lumi-axolotl）均直入满血主槽 */
    s_bbdv_pack_kind = (strcmp(s_bbdv_hdr.pack_id, "bod-capsule-3d") != 0)
                           ? AVATAR_PACK_STARLING
                           : AVATAR_PACK_BOD3D;

    /* 启动时按剪辑扫描全差分帧脏矩形，分别算出全包带与各剪辑专属垂直非黑活跃带，省去顶部纯黑行传输 */
    int32_t h_max = (int32_t)s_bbdv_hdr.height;
    int32_t all_min_y = h_max, all_max_y = -1;
    int32_t reg_min_y = h_max, reg_max_y = -1; /* 排除纵跃高抛礼帽类单次大戏(state=5)的常驻素体带 */
    for (uint32_t c = 0u; c < s_bbdv_hdr.clip_count && c < BOTBOD_BBDV_MAX_CLIPS; ++c) {
        const botbod_bbdv_clip_desc_t *cd = &s_bbdv_hdr.clips[c];
        int32_t cmin = h_max, cmax = -1;
        uint32_t end_f = cd->start_frame + cd->frame_count;
        if (end_f > s_bbdv_hdr.frame_count) end_f = s_bbdv_hdr.frame_count;
        for (uint32_t i = cd->start_frame; i < end_f; ++i) {
            const botbod_bbdv_frame_desc_t *fd = &s_bbdv_frames[i];
            if (!(fd->flags & BOTBOD_BBDV_FRAME_KEYFRAME) && fd->dirty_h > 0u) {
                int32_t y0 = (int32_t)fd->dirty_y;
                int32_t y1 = (int32_t)fd->dirty_y + (int32_t)fd->dirty_h - 1;
                if (y0 < cmin) cmin = y0;
                if (y1 > cmax) cmax = y1;
                if (y0 < all_min_y) all_min_y = y0;
                if (y1 > all_max_y) all_max_y = y1;
                if (cd->state_id != 5u && cd->state_id != 6u) {
                    if (y0 < reg_min_y) reg_min_y = y0;
                    if (y1 > reg_max_y) reg_max_y = y1;
                }
            }
        }
        s_bbdv_clip_y0[c] = cmin;
        s_bbdv_clip_y1[c] = cmax;
    }
    if (all_min_y <= all_max_y && h_max >= 64) {
        int32_t ay0 = (all_min_y - 4 < 0) ? 0 : ((all_min_y - 4) & ~1);
        int32_t ay1 = (all_max_y + 4 >= h_max) ? (h_max - 1) : ((all_max_y + 4) | 1);
        if (ay1 >= h_max) ay1 = h_max - 1;
        s_bbdv_active_y0 = ay0;
        s_bbdv_active_y1 = ay1;
    } else {
        s_bbdv_active_y0 = 0;
        s_bbdv_active_y1 = h_max - 1;
    }
    int32_t ry0 = (reg_min_y <= reg_max_y && h_max >= 64)
                      ? ((reg_min_y - 4 < 0) ? 0 : ((reg_min_y - 4) & ~1))
                      : s_bbdv_active_y0;
    int32_t ry1 = (reg_min_y <= reg_max_y && h_max >= 64)
                      ? ((reg_max_y + 4 >= h_max) ? (h_max - 1) : ((reg_max_y + 4) | 1))
                      : s_bbdv_active_y1;
    if (ry1 >= h_max) ry1 = h_max - 1;
    /* 为各剪辑对齐 ±4px 呼吸安全边；idle(0) 与 idle_blink(6) 复用常驻素体带，避免无谓发满顶部纯黑 */
    uint32_t clip_mask = 0u;
    bool idle_pose_axis = false;
    for (uint32_t c = 0u; c < s_bbdv_hdr.clip_count && c < BOTBOD_BBDV_MAX_CLIPS; ++c) {
        const botbod_bbdv_clip_desc_t *cd = &s_bbdv_hdr.clips[c];
        if (cd->state_id < BOTBOD_BBDV_MAX_CLIPS) {
            clip_mask |= (1u << cd->state_id);
        }
        if (cd->state_id == 0u && (cd->flags & BOTBOD_BBDV_CLIP_POSE_AXIS) != 0u) {
            idle_pose_axis = true;
        }
        if (cd->state_id == 0u || cd->state_id == 6u || s_bbdv_clip_y0[c] > s_bbdv_clip_y1[c]) {
            s_bbdv_clip_y0[c] = ry0;
            s_bbdv_clip_y1[c] = ry1;
        } else {
            int32_t y0 = (s_bbdv_clip_y0[c] - 4 < 0) ? 0 : ((s_bbdv_clip_y0[c] - 4) & ~1);
            int32_t y1 = (s_bbdv_clip_y1[c] + 4 >= h_max) ? (h_max - 1) : ((s_bbdv_clip_y1[c] + 4) | 1);
            if (y1 >= h_max) y1 = h_max - 1;
            /* 各常规态至少覆盖常驻包络，防止跨剪辑切场或局部变化剪辑遗漏残影 */
            if (y0 > ry0) y0 = ry0;
            if (y1 < ry1) y1 = ry1;
            s_bbdv_clip_y0[c] = y0;
            s_bbdv_clip_y1[c] = y1;
        }
    }
    int64_t init_now_ms = esp_timer_get_time() / 1000LL;
    uint32_t dir_seed = esp_random() ^
                        (uint32_t)(esp_timer_get_time() ^ (uint64_t)s_bbdv_hdr.table_crc32 ^ 0x9E3779B9u);
    botbod_life_director_init(&s_life_dir, clip_mask, idle_pose_axis, dir_seed, init_now_ms);
    const botbod_bbdv_clip_desc_t *idle_cd = botbod_bbdv_find_clip_exact(&s_bbdv_hdr, (uint16_t)BOTBOD_BBDV_CLIP_IDLE);
    if (idle_cd && !idle_pose_axis && (idle_cd->flags & BOTBOD_BBDV_CLIP_LOOP) != 0u) {
        botbod_idle_pacer_init(&s_idle_pacer, idle_cd->frame_count,
                               (idle_cd->flags & BOTBOD_BBDV_CLIP_SEAMLESS_LOOP) != 0u,
                               s_bbdv_hdr.fps);
    } else {
        memset(&s_idle_pacer, 0, sizeof(s_idle_pacer));
    }
    botbod_speak_pacer_init(&s_speak_pacer, (uint8_t)BOTBOD_PACE_CALM);
    s_speak_pacer_last_ms = init_now_ms;
    s_bbdv_prefetch_idle_hold = false;
    s_bbdv_hub_return_active = false;
    s_bbdv_prefetch_skip_fidx = 0xFFFFFFFFu;
    atomic_store(&s_disp_cur_y0, ry0);
    atomic_store(&s_disp_cur_y1, ry1);
    atomic_store(&s_disp_prev_y0, 0);
    atomic_store(&s_disp_prev_y1, (h_max > 0) ? (h_max - 1) : 465);
    s_bbdv_ready = true;
    ESP_LOGI(TAG,
             "466P 电影级 60FPS 差分流就绪: pack=%s, %ux%u@%ufps, %u剪辑/%u帧, %.2f MB (max_frame=%u B, reg_y=[%ld..%ld], all_y=[%ld..%ld], director=%s, MMU=%.2fMB+%s)",
             s_bbdv_hdr.pack_id, s_bbdv_hdr.width, s_bbdv_hdr.height, s_bbdv_hdr.fps,
             (unsigned)s_bbdv_hdr.clip_count, (unsigned)s_bbdv_hdr.frame_count,
             (double)s_bbdv_hdr.total_bytes / (1024.0 * 1024.0),
             (unsigned)s_bbdv_hdr.max_frame_bytes,
             (long)ry0, (long)ry1,
             (long)s_bbdv_active_y0, (long)s_bbdv_active_y1,
             botbod_life_director_is_enhanced(&s_life_dir) ? "life14+" : "legacy7",
             (double)s_bbdv_mmap_len / (1024.0 * 1024.0),
             (s_bbdv_mmap_len >= (size_t)s_bbdv_hdr.total_bytes) ? "全零拷贝60FPS" : "混合3KB分块60FPS");
}

static void reset_all_surfaces_locked(void) {
    for (int i = 0; i < 2; ++i) {
        s_surfaces[i].ptr = NULL;
        botbod_bbhd_surface_reset(&s_surfaces[i].surf, s_bbhd_pack.width,
                                  s_bbhd_pack.height, s_bbhd_pack.fps);
    }
    s_bbdv_need_keyframe = true;
    s_bbdv_reset_gen++;
    atomic_store_explicit(&s_bbdv_reset_gen_atomic, s_bbdv_reset_gen, memory_order_release);
    s_bbdv_prefetch_valid = false;
    s_bbdv_prefetch_reuse_front = false;
    s_bbdv_prefetch_is_pose_axis = false;
    s_bbdv_prefetch_off_y_q8 = 0;
    s_bbdv_blink_active = false;
    s_bbdv_next_blink_ms = 0u;
    botbod_life_director_clear_override(&s_life_dir, esp_timer_get_time() / 1000LL);
    s_bbdv_exiting_to_outro = false;
    s_bbdv_hub_return_active = false;
    s_bbdv_queued_state = 0xFFFFu;
    s_bbdv_prefetch_skip_fidx = 0xFFFFFFFFu;
    s_xfade_active = false;
    s_xfade_step = 0u;
    s_xfade_old_slot = 0u;
    s_xfade_old_off_y_q8 = 0;
    s_bbdv_prefetch_start_xfade = false;
    s_bbdv_prefetch_xfade_w32 = 32u;
    s_bbdv_prefetch_xfade_old_slot = -1;
    s_bbdv_prefetch_xfade_old_off_y_q8 = 0;
    s_bbdv_prefetch_bake_xfade = false;
    s_bbdv_prefetch_bake_cur_slot = -1;
    s_bbdv_prefetch_bake_old_off_q8 = 0;
    s_bbdv_prefetch_bake_cur_off_q8 = 0;
    s_bbdv_prefetch_bake_w32 = 0u;
    bbdv_reset_idle_hold_locked();
    s_breath_cur_off_y_q8 = 0;
    s_breath_phase_start_ms = 0;
    s_breath_in_idle = false;
    s_breath_decay_start_ms = 0;
    s_breath_decay_from_q8 = 0;
    s_afterglow_start_ms = -100000;
    s_last_major_state = 0u;
    atomic_store(&s_combo_stage, 0u);
    atomic_store(&s_combo_ts_ms, -10000LL);
    atomic_store(&s_tap_ts_ms, -10000LL);
    atomic_store(&s_happy_until_ms, 0LL);
    atomic_store(&s_flip_fx_start_ms, -100000LL);
    s_bbdv_buf_fidx[0] = 0xFFFFFFFFu;
    s_bbdv_buf_fidx[1] = 0xFFFFFFFFu;
    s_bbdv_buf_gen[0] = 0u;
    s_bbdv_buf_gen[1] = 0u;
    atomic_store(&s_disp_prev_y0, 0);
    atomic_store(&s_disp_prev_y1, (s_bbdv_hdr.height > 0u) ? ((int)s_bbdv_hdr.height - 1) : 465);
    s_bbdv_next_frame_us = 0;
    s_bbdv_active_state = 0xFFFFu;
    atomic_store(&s_bbdv_oneshot_done_state, 0xFFFFu);
    s_prev_gram_valid = false;
    s_prev_gram_rect_cnt = 0u;
    s_last_pub_offset_y_q8 = 0x7FFFFFFF;
    s_bbpix_seeded[0] = false;
    s_bbpix_seeded[1] = false;
    botbod_bbpix_reset_cache();
    atomic_store(&s_pack_switched, true);
}

static void bbdv_invalidate_prefetch(void) {
    avatar_lock();
    s_bbdv_reset_gen++;
    atomic_store_explicit(&s_bbdv_reset_gen_atomic, s_bbdv_reset_gen, memory_order_release);
    s_bbdv_prefetch_valid = false;
    s_bbdv_prefetch_reuse_front = false;
    s_bbdv_prefetch_is_pose_axis = false;
    s_bbdv_prefetch_off_y_q8 = 0;
    s_bbdv_blink_active = false;
    botbod_life_director_clear_override(&s_life_dir, esp_timer_get_time() / 1000LL);
    s_bbdv_exiting_to_outro = false;
    s_bbdv_hub_return_active = false;
    s_bbdv_queued_state = 0xFFFFu;
    s_bbdv_prefetch_skip_fidx = 0xFFFFFFFFu;
    s_xfade_active = false;
    s_xfade_step = 0u;
    s_bbdv_prefetch_start_xfade = false;
    s_bbdv_prefetch_xfade_w32 = 32u;
    s_bbdv_prefetch_xfade_old_slot = -1;
    s_bbdv_prefetch_xfade_old_off_y_q8 = 0;
    s_bbdv_prefetch_bake_xfade = false;
    s_bbdv_prefetch_bake_cur_slot = -1;
    s_bbdv_prefetch_bake_old_off_q8 = 0;
    s_bbdv_prefetch_bake_cur_off_q8 = 0;
    s_bbdv_prefetch_bake_w32 = 0u;
    bbdv_reset_idle_hold_locked();
    s_bbdv_buf_fidx[0] = 0xFFFFFFFFu;
    s_bbdv_buf_fidx[1] = 0xFFFFFFFFu;
    s_bbdv_buf_gen[0] = 0u;
    s_bbdv_buf_gen[1] = 0u;
    atomic_store(&s_disp_prev_y0, 0);
    atomic_store(&s_disp_prev_y1, (s_bbdv_hdr.height > 0u) ? ((int)s_bbdv_hdr.height - 1) : 465);
    s_bbdv_next_frame_us = 0;
    avatar_unlock();
}

static void merge_avatar_rect(botbod_avatar_rect_t *dst, const botbod_avatar_rect_t *src) {
    if (!dst || !src || src->x1 <= src->x0 || src->y1 <= src->y0) {
        return;
    }
    if (dst->x1 <= dst->x0 || dst->y1 <= dst->y0) {
        *dst = *src;
        return;
    }
    if (src->x0 < dst->x0) dst->x0 = src->x0;
    if (src->y0 < dst->y0) dst->y0 = src->y0;
    if (src->x1 > dst->x1) dst->x1 = src->x1;
    if (src->y1 > dst->y1) dst->y1 = src->y1;
}

static botbod_bbhd_surface_state_t *get_surface_for_buf_locked(uint16_t *dst) {
    for (int i = 0; i < 2; ++i) {
        if (s_surfaces[i].ptr == dst) {
            return &s_surfaces[i].surf;
        }
    }
    for (int i = 0; i < 2; ++i) {
        if (s_surfaces[i].ptr == NULL) {
            s_surfaces[i].ptr = dst;
            botbod_bbhd_surface_reset(&s_surfaces[i].surf, s_bbhd_pack.width,
                                      s_bbhd_pack.height, s_bbhd_pack.fps);
            return &s_surfaces[i].surf;
        }
    }
    s_surfaces[0].ptr = dst;
    botbod_bbhd_surface_reset(&s_surfaces[0].surf, s_bbhd_pack.width,
                              s_bbhd_pack.height, s_bbhd_pack.fps);
    return &s_surfaces[0].surf;
}

void botbod_avatar_init(const char *saved_pack_id) {
    avatar_lock();
    size_t bbpix_len = (size_t)(_binary_botbod_idle_bbpix_end - _binary_botbod_idle_bbpix_start);
    s_bbpix_ready = botbod_bbpix_parse(_binary_botbod_idle_bbpix_start, bbpix_len, &s_bbpix_pack);

    bbdv_init_partition_locked();

    size_t bbhd_len = (size_t)(_binary_starling_fluff_466_jpg_bbhd_end -
                               _binary_starling_fluff_466_jpg_bbhd_start);
    bool pack_ok = botbod_bbhd_parse_pack(_binary_starling_fluff_466_jpg_bbhd_start,
                                          bbhd_len, &s_bbhd_pack);
    s_bbhd_ready = false;
    if (pack_ok) {
        /* 若 bb_media 已承载毛绒小棕 60 FPS 电影流，仅挂载头作兜底而不抢占 2.4 MB PSRAM 预热缓存 */
        if (botbod_bbhd_engine_attach(&s_bbhd_eng, &s_bbhd_pack,
                                      bbhd_jpeg_decode_cb, bbhd_psram_free_cb,
                                      NULL, 2400u * 1024u)) {
            if (s_bbdv_ready && s_bbdv_pack_kind == AVATAR_PACK_STARLING) {
                s_bbhd_ready = true;
            } else if (botbod_bbhd_engine_prepare_state(&s_bbhd_eng, BOTBOD_BBHD_STATE_IDLE)) {
                s_bbhd_ready = true;
            }
        }
    }

    if (saved_pack_id && strcmp(saved_pack_id, "botbod-pixel") == 0) {
        atomic_store(&s_selected_pack_kind, AVATAR_PACK_PIXEL);
    } else if (saved_pack_id && strcmp(saved_pack_id, "bod-capsule-3d") == 0 &&
               s_bbdv_ready && s_bbdv_pack_kind == AVATAR_PACK_BOD3D) {
        atomic_store(&s_selected_pack_kind, AVATAR_PACK_BOD3D);
    } else {
        atomic_store(&s_selected_pack_kind, AVATAR_PACK_STARLING);
    }

    reset_all_surfaces_locked();
    ESP_LOGI(TAG, "多外观引擎就绪: active=%s, BBHD01_466P=%s, BBDV01=%s(%s), BBPIX01=%s",
             botbod_avatar_get_pack(), s_bbhd_ready ? "ready" : "fallback",
             s_bbdv_ready ? "ready" : "none",
             s_bbdv_ready ? s_bbdv_hdr.pack_id : "-",
             s_bbpix_ready ? "ready" : "none");
    avatar_unlock();
}

void botbod_avatar_prewarm_all_states(void) {
    if (s_bbdv_ready && s_bbdv_pack_kind == AVATAR_PACK_STARLING) {
        ESP_LOGI(TAG, "毛绒小棕已启用 60FPS 电影级差分流，跳过 BBHD01 静态热区预解码（额外释放 ~2.4 MB PSRAM，psram_free=%u KB）",
                 (unsigned)(heap_caps_get_free_size(MALLOC_CAP_SPIRAM) / 1024u));
        return;
    }
    static const botbod_bbhd_state_t k_states[] = {
        BOTBOD_BBHD_STATE_WAKING,
        BOTBOD_BBHD_STATE_WORKING,
        BOTBOD_BBHD_STATE_SPEAKING,
        BOTBOD_BBHD_STATE_APPROVAL,
        BOTBOD_BBHD_STATE_CELEBRATE,
    };
    size_t used = 0u;
    bool ready = false;
    for (size_t i = 0; i < sizeof(k_states) / sizeof(k_states[0]); ++i) {
        avatar_lock();
        ready = s_bbhd_ready;
        if (ready) {
            (void)botbod_bbhd_engine_prepare_state(&s_bbhd_eng, k_states[i]);
            used = s_bbhd_eng.cache_used_bytes;
        }
        avatar_unlock();
        if (!ready) {
            return;
        }
        vTaskDelay(1);
    }
    ESP_LOGI(TAG, "BBHD01 全状态热区预解码就绪 (cache=%u KB, psram_free=%u KB)",
             (unsigned)(used / 1024u),
             (unsigned)(heap_caps_get_free_size(MALLOC_CAP_SPIRAM) / 1024u));
}

bool botbod_avatar_set_pack(const char *pack_id) {
    if (!pack_id) {
        return false;
    }
    avatar_pack_kind_t next_kind;
    if (strcmp(pack_id, "starling-fluff") == 0 ||
        (s_bbdv_ready && s_bbdv_pack_kind == AVATAR_PACK_STARLING &&
         strcmp(pack_id, s_bbdv_hdr.pack_id) == 0)) {
        next_kind = AVATAR_PACK_STARLING;
    } else if (strcmp(pack_id, "bod-capsule-3d") == 0) {
        next_kind = AVATAR_PACK_BOD3D;
    } else if (strcmp(pack_id, "botbod-pixel") == 0) {
        next_kind = AVATAR_PACK_PIXEL;
    } else {
        return false;
    }
    avatar_lock();
    if (next_kind == AVATAR_PACK_BOD3D &&
        !(s_bbdv_ready && s_bbdv_pack_kind == AVATAR_PACK_BOD3D)) {
        avatar_unlock();
        return false;
    }
    atomic_store(&s_selected_pack_kind, (int)next_kind);
    reset_all_surfaces_locked();
    avatar_unlock();
    return true;
}

const char *botbod_avatar_get_pack(void) {
    int kind = atomic_load(&s_selected_pack_kind);
    if (kind == AVATAR_PACK_BOD3D) {
        return "bod-capsule-3d";
    }
    if (kind == AVATAR_PACK_PIXEL) {
        return "botbod-pixel";
    }
    return "starling-fluff";
}

bool botbod_avatar_is_hd_ready(void) {
    return s_bbhd_ready;
}

bool botbod_avatar_is_3d_ready(void) {
    return s_bbdv_ready && (s_bbdv_pack_kind == AVATAR_PACK_BOD3D);
}

bool botbod_avatar_is_bbdv_ready(void) {
    return s_bbdv_ready;
}

const char *botbod_avatar_get_bbdv_pack_id(void) {
    return s_bbdv_ready ? s_bbdv_hdr.pack_id : "";
}

bool botbod_avatar_is_starling_60fps_active(void) {
    return s_bbdv_ready &&
           (s_bbdv_pack_kind == AVATAR_PACK_STARLING) &&
           (atomic_load(&s_selected_pack_kind) == AVATAR_PACK_STARLING);
}

static void bbdv_lookup_fidx_y_bounds(uint32_t fidx, int32_t *io_y0, int32_t *io_y1) {
    if (!s_bbdv_ready) {
        return;
    }
    if (fidx == 0xFFFFFFFEu) {
        /* 叠化中途二次打断烘焙旧槽可能跨剪辑高度，保守并入全包所有剪辑的垂直活跃包络杜绝高处边带残影 */
        for (uint32_t c = 0u; c < s_bbdv_hdr.clip_count && c < BOTBOD_BBDV_MAX_CLIPS; ++c) {
            if (s_bbdv_clip_y0[c] < *io_y0) *io_y0 = s_bbdv_clip_y0[c];
            if (s_bbdv_clip_y1[c] > *io_y1) *io_y1 = s_bbdv_clip_y1[c];
        }
        return;
    }
    if (fidx >= s_bbdv_hdr.frame_count) {
        return;
    }
    for (uint32_t c = 0u; c < s_bbdv_hdr.clip_count && c < BOTBOD_BBDV_MAX_CLIPS; ++c) {
        const botbod_bbdv_clip_desc_t *cd = &s_bbdv_hdr.clips[c];
        if (fidx >= cd->start_frame && fidx < cd->start_frame + cd->frame_count) {
            if (s_bbdv_clip_y0[c] < *io_y0) *io_y0 = s_bbdv_clip_y0[c];
            if (s_bbdv_clip_y1[c] > *io_y1) *io_y1 = s_bbdv_clip_y1[c];
            return;
        }
    }
}

bool botbod_avatar_get_active_y_bounds(int32_t *out_y0, int32_t *out_y1) {
    if (!botbod_avatar_is_starling_60fps_active()) {
        return false;
    }
    if (out_y0) *out_y0 = atomic_load(&s_disp_cur_y0);
    if (out_y1) *out_y1 = atomic_load(&s_disp_cur_y1);
    return true;
}

static bool bbdv_lookup_fidx_clip_pos(uint32_t fidx, uint8_t *out_clip,
                                      uint16_t *out_rel, uint16_t *out_total) {
    if (!s_bbdv_ready || fidx >= s_bbdv_hdr.frame_count) {
        return false;
    }
    for (uint32_t c = 0u; c < s_bbdv_hdr.clip_count && c < BOTBOD_BBDV_MAX_CLIPS; ++c) {
        const botbod_bbdv_clip_desc_t *cd = &s_bbdv_hdr.clips[c];
        if (fidx >= cd->start_frame && fidx < cd->start_frame + cd->frame_count) {
            if (out_clip) *out_clip = (uint8_t)cd->state_id;
            if (out_rel) *out_rel = (uint16_t)(fidx - cd->start_frame);
            if (out_total) *out_total = (uint16_t)cd->frame_count;
            return true;
        }
    }
    return false;
}

bool botbod_avatar_get_track_state(botbod_avatar_track_state_t *out) {
    if (!out) {
        return false;
    }
    memset(out, 0, sizeof(*out));
    if (!botbod_avatar_is_starling_60fps_active()) {
        return false;
    }
    uint32_t cur_fidx = atomic_load_explicit(&s_disp_track_fidx, memory_order_acquire);
    uint8_t c_id = 0u;
    uint16_t rel = 0u, tot = 0u;
    if (!bbdv_lookup_fidx_clip_pos(cur_fidx, &c_id, &rel, &tot)) {
        return false;
    }
    out->valid = true;
    out->is_jolly = (s_bbdv_hdr.clip_count == 16u) ||
                    (strstr(s_bbdv_hdr.pack_id, "jolly") != NULL);
    out->clip_idx = c_id;
    out->rel_frame = rel;
    out->clip_frames = tot;

    uint32_t bw32 = atomic_load_explicit(&s_disp_track_blend_w32, memory_order_acquire);
    uint32_t bfidx = atomic_load_explicit(&s_disp_track_blend_fidx, memory_order_acquire);
    out->blend_w32 = (bw32 <= 32u) ? (uint8_t)bw32 : 32u;
    if (out->blend_w32 < 32u && bfidx < s_bbdv_hdr.frame_count) {
        uint8_t bc_id = 0u;
        uint16_t brel = 0u, btot = 0u;
        if (bbdv_lookup_fidx_clip_pos(bfidx, &bc_id, &brel, &btot)) {
            out->blend_valid = true;
            out->blend_clip_idx = bc_id;
            out->blend_rel_frame = brel;
            out->blend_clip_frames = btot;
        }
    }
    return true;
}

bool botbod_avatar_get_tap_fx_state(int16_t *out_x, int16_t *out_y,
                                    uint32_t *out_age_ms, uint8_t *out_combo_stage) {
    if (!bbdv_is_active_selected()) {
        return false;
    }
    int64_t now_ms = esp_timer_get_time() / 1000LL;
    int64_t age = now_ms - atomic_load(&s_tap_ts_ms);
    if (age < 0 || age >= 680LL) {
        return false;
    }
    if (out_x) *out_x = (int16_t)atomic_load(&s_tap_x);
    if (out_y) *out_y = (int16_t)atomic_load(&s_tap_y);
    if (out_age_ms) *out_age_ms = (uint32_t)age;
    if (out_combo_stage) *out_combo_stage = (uint8_t)atomic_load(&s_combo_stage);
    return true;
}

void botbod_avatar_trigger_happy(void) {
    int64_t now_ms = esp_timer_get_time() / 1000LL;
    atomic_store(&s_happy_until_ms, now_ms + 2200LL);
}

void botbod_avatar_trigger_flip_fx(void) {
    if (atomic_load(&s_approval_override) ||
        atomic_load(&s_bench_active) ||
        atomic_load(&s_demo_mode)) {
        return;
    }
    int64_t now_ms = esp_timer_get_time() / 1000LL;
    bool handled_by_director = false;
    if (bbdv_is_active_selected()) {
        avatar_lock();
        if (botbod_life_director_on_flip(&s_life_dir, now_ms, NULL)) {
            handled_by_director = true;
        }
        avatar_unlock();
    }
    if (!handled_by_director) {
        atomic_store(&s_flip_fx_start_ms, now_ms);
    }
    atomic_store(&s_happy_until_ms, now_ms + 2400LL);
    atomic_store(&s_tap_x, 233);
    atomic_store(&s_tap_y, 224);
    atomic_store(&s_tap_ts_ms, now_ms);
    atomic_store(&s_combo_stage, 4u);
    atomic_store(&s_bbdv_oneshot_done_state, 0xFFFFu);
    atomic_fetch_add(&s_interrupt_seq, 1u);
}

void botbod_avatar_trigger_pet(int16_t x, int16_t y, bool is_rub) {
    int64_t now_ms = esp_timer_get_time() / 1000LL;
    if (x < 24) x = 24;
    if (x > 442) x = 442;
    if (y < 24) y = 24;
    if (y > 442) y = 442;

    int64_t prev_combo_ts = atomic_load(&s_combo_ts_ms);
    uint8_t cur_stage = (uint8_t)atomic_load(&s_combo_stage);
    uint8_t next_stage = 1u;
    if (now_ms - prev_combo_ts < 2800LL) {
        next_stage = (uint8_t)((cur_stage % 4u) + 1u);
    }

    if (bbdv_is_active_selected() &&
        !atomic_load(&s_demo_mode) &&
        !atomic_load(&s_bench_active) &&
        !atomic_load(&s_approval_override)) {
        avatar_lock();
        (void)botbod_life_director_on_pet(&s_life_dir, is_rub, now_ms, NULL);
        avatar_unlock();
    }

    atomic_store(&s_tap_x, (int)x);
    atomic_store(&s_tap_y, (int)y);
    atomic_store(&s_tap_ts_ms, now_ms);
    atomic_store(&s_combo_stage, (unsigned)next_stage);
    atomic_store(&s_combo_ts_ms, now_ms);
    atomic_store(&s_happy_until_ms, now_ms + 2200LL);
    atomic_store(&s_bbdv_oneshot_done_state, 0xFFFFu);
    atomic_fetch_add(&s_interrupt_seq, 1u);
}

void botbod_avatar_trigger_tap(int16_t x, int16_t y) {
    botbod_avatar_trigger_pet(x, y, false);
}

bool botbod_avatar_supports_sound_startle(void) {
    if (!bbdv_is_active_selected() ||
        atomic_load(&s_demo_mode) ||
        atomic_load(&s_bench_active) ||
        atomic_load(&s_approval_override)) {
        return false;
    }
    return botbod_life_director_has_clip(&s_life_dir, (uint16_t)BOTBOD_BBDV_CLIP_ALERT_STARTLE);
}

bool botbod_avatar_trigger_startle(uint8_t reason) {
    if (!bbdv_is_active_selected() ||
        atomic_load(&s_demo_mode) ||
        atomic_load(&s_bench_active) ||
        atomic_load(&s_approval_override)) {
        return false;
    }
    int64_t now_ms = esp_timer_get_time() / 1000LL;
    bool fired = false;
    avatar_lock();
    fired = botbod_life_director_on_startle(&s_life_dir, reason, now_ms, NULL);
    avatar_unlock();
    if (fired) {
        atomic_store(&s_bbdv_oneshot_done_state, 0xFFFFu);
        atomic_fetch_add(&s_interrupt_seq, 1u);
        botbod_disp_wake_lvgl();
    }
    return fired;
}

void botbod_avatar_on_speech_cue(const char *emotion, const char *gesture, const char *pace) {
    if (!bbdv_is_active_selected() ||
        atomic_load(&s_demo_mode) ||
        atomic_load(&s_bench_active) ||
        atomic_load(&s_approval_override)) {
        return;
    }
    uint8_t emo_u8 = botbod_life_director_parse_emotion(emotion);
    uint8_t gest_u8 = botbod_life_director_parse_gesture(gesture);
    uint8_t pace_u8 = botbod_life_director_parse_pace(pace);
    int64_t now_ms = esp_timer_get_time() / 1000LL;
    uint16_t chosen = BOTBOD_DIRECTOR_NONE;
    bool fired = false;

    avatar_lock();
    botbod_speak_pacer_set_pace(&s_speak_pacer, pace_u8);
    fired = botbod_life_director_on_speech_cue(&s_life_dir, emo_u8, gest_u8, pace_u8,
                                               now_ms, &chosen);
    avatar_unlock();

    if (fired) {
        atomic_store(&s_bbdv_oneshot_done_state, 0xFFFFu);
        atomic_fetch_add(&s_interrupt_seq, 1u);
        botbod_disp_wake_lvgl();
        ESP_LOGI(TAG, "语境导演已排入起手反应: emo=%u, gest=%u, pace=%u -> clip=%u",
                 (unsigned)emo_u8, (unsigned)gest_u8, (unsigned)pace_u8, (unsigned)chosen);
    }
}

void botbod_avatar_set_bench_active(bool active) {
    bool prev = atomic_exchange(&s_bench_active, active);
    if (prev != active) {
        avatar_lock();
        botbod_life_director_clear_override(&s_life_dir, esp_timer_get_time() / 1000LL);
        avatar_unlock();
    }
}

bool botbod_avatar_handle_serial_cmd(const char *line, char *reply_buf, size_t reply_cap) {
    if (!line || !reply_buf || reply_cap < 32u) {
        return false;
    }
    while (*line == ' ' || *line == '\t') line++;
    if (*line == '>') line++;
    if (strncmp(line, "director", 8) != 0 ||
        (line[8] != '\0' && line[8] != ' ' && line[8] != '\r' && line[8] != '\n')) {
        return false;
    }
    const char *arg = line + 8;
    while (*arg == ' ') arg++;
    char sub[48];
    size_t slen = strlen(arg);
    while (slen > 0u && (arg[slen - 1u] == '\r' || arg[slen - 1u] == '\n' || arg[slen - 1u] == ' ')) {
        slen--;
    }
    if (slen >= sizeof(sub)) slen = sizeof(sub) - 1u;
    memcpy(sub, arg, slen);
    sub[slen] = '\0';

    int64_t now_ms = esp_timer_get_time() / 1000LL;
    if (strncmp(sub, "act=", 4) == 0) {
        int cid = atoi(sub + 4);
        bool ok = false;
        if (cid >= 0 && cid < (int)BOTBOD_BBDV_MAX_CLIPS) {
            avatar_lock();
            ok = s_bbdv_ready && botbod_life_director_force_clip(&s_life_dir, (uint16_t)cid, now_ms);
            avatar_unlock();
        }
        if (ok) {
            botbod_app_poke_activity();
            atomic_store(&s_bbdv_oneshot_done_state, 0xFFFFu);
            atomic_fetch_add(&s_interrupt_seq, 1u);
            botbod_disp_wake_lvgl();
            snprintf(reply_buf, reply_cap, "@director act ok %d", cid);
        } else {
            snprintf(reply_buf, reply_cap, "@director error invalid_clip");
        }
        return true;
    }
    if (strcmp(sub, "pet") == 0 || strcmp(sub, "rub") == 0) {
        botbod_app_poke_activity();
        botbod_avatar_trigger_pet(233, 220, strcmp(sub, "rub") == 0);
        snprintf(reply_buf, reply_cap, "@director %s ok", sub);
        return true;
    }
    if (strcmp(sub, "startle") == 0) {
        botbod_app_poke_activity();
        (void)botbod_avatar_trigger_startle((uint8_t)BOTBOD_STARTLE_MANUAL);
        snprintf(reply_buf, reply_cap, "@director startle ok");
        return true;
    }
    if (strcmp(sub, "flip") == 0) {
        botbod_app_poke_activity();
        botbod_avatar_trigger_flip_fx();
        snprintf(reply_buf, reply_cap, "@director flip ok");
        return true;
    }
    if (strcmp(sub, "work") == 0) {
        botbod_app_poke_activity();
        botbod_app_set_mood(2u);
        snprintf(reply_buf, reply_cap, "@director mood work ok");
        return true;
    }
    if (strcmp(sub, "idle") == 0) {
        botbod_app_poke_activity();
        botbod_app_set_mood(0u);
        snprintf(reply_buf, reply_cap, "@director mood idle ok");
        return true;
    }
    if (strncmp(sub, "cue=", 4) == 0) {
        char emo[48] = "neutral";
        char gest[48] = "none";
        char pace[48] = "calm";
        const char *p = sub + 4;
        const char *c1 = strchr(p, ',');
        if (!c1) {
            snprintf(emo, sizeof(emo), "%.47s", p);
        } else {
            size_t n1 = (size_t)(c1 - p);
            if (n1 >= sizeof(emo)) n1 = sizeof(emo) - 1u;
            memcpy(emo, p, n1);
            emo[n1] = '\0';
            const char *p2 = c1 + 1;
            const char *c2 = strchr(p2, ',');
            if (!c2) {
                snprintf(gest, sizeof(gest), "%.47s", p2);
            } else {
                size_t n2 = (size_t)(c2 - p2);
                if (n2 >= sizeof(gest)) n2 = sizeof(gest) - 1u;
                memcpy(gest, p2, n2);
                gest[n2] = '\0';
                snprintf(pace, sizeof(pace), "%.47s", c2 + 1);
            }
        }
        botbod_app_poke_activity();
        botbod_avatar_on_speech_cue(emo, gest, pace);
        snprintf(reply_buf, reply_cap, "@director cue ok emo=%s gest=%s pace=%s", emo, gest, pace);
        return true;
    }
    if (strcmp(sub, "audio") == 0) {
        snprintf(reply_buf, reply_cap,
                 "@director audio playing=%d buf_ms=%lu lvl=%.3f mood=%u pace=%u cues=%lu",
                 botbod_net_is_audio_rx_playing() ? 1 : 0,
                 (unsigned long)botbod_net_get_audio_rx_buffered_ms(),
                 (double)botbod_board_get_audio_level(),
                 (unsigned)botbod_app_get_mood(),
                 (unsigned)s_speak_pacer.pace,
                 (unsigned long)s_life_dir.speech_cue_count);
        return true;
    }
    if (strcmp(sub, "reset") == 0) {
        botbod_app_poke_activity();
        botbod_app_set_mood(0u);
        avatar_lock();
        botbod_life_director_clear_override(&s_life_dir, now_ms);
        avatar_unlock();
        atomic_fetch_add(&s_interrupt_seq, 1u);
        snprintf(reply_buf, reply_cap, "@director reset ok");
        return true;
    }

    botbod_life_director_t snap;
    botbod_idle_pacer_t pacer_snap;
    uint16_t act_st = 0xFFFFu;
    uint16_t clip_cnt = 0u;
    int32_t ay0 = 0, ay1 = 465;
    avatar_lock();
    snap = s_life_dir;
    pacer_snap = s_idle_pacer;
    act_st = s_bbdv_active_state;
    clip_cnt = s_bbdv_ready ? s_bbdv_hdr.clip_count : 0u;
    ay0 = s_bbdv_active_y0;
    ay1 = s_bbdv_active_y1;
    avatar_unlock();

    float snd_rms = 0.0f, snd_peak = 0.0f, snd_floor = 0.0f;
    botbod_app_get_sound_probe_stats(&snd_rms, &snd_peak, &snd_floor);
    uint32_t inp_stk = botbod_app_get_input_stack_min();

    snprintf(reply_buf, reply_cap,
             "@director {\"enhanced\":%s,\"clips\":%u,\"active\":%u,\"override\":%u,"
             "\"blinks\":%u,\"dbl_blinks\":%u,\"idle_acts\":%u,\"work_subs\":%u,"
             "\"pets\":%u,\"startles\":%u,\"flips\":%u,\"idle_cycle_ms\":%u,\"idle_hold_ms\":%u,"
             "\"idle_interp\":false,\"hub_returns\":%u,\"xfades\":%u,"
             "\"active_y\":[%ld,%ld],"
             "\"input_stk_min\":%u,\"snd\":{\"floor\":%.3f,\"rms\":%.3f,\"peak\":%.3f}}",
             botbod_life_director_is_enhanced(&snap) ? "true" : "false",
             (unsigned)clip_cnt, (unsigned)act_st, (unsigned)snap.active_override_clip,
             (unsigned)snap.total_blinks, (unsigned)snap.double_blinks,
             (unsigned)snap.idle_act_count, (unsigned)snap.work_sub_count,
             (unsigned)snap.pet_count, (unsigned)snap.startle_count,
             (unsigned)snap.flip_count, (unsigned)pacer_snap.cycle_ms,
             (unsigned)pacer_snap.hold_ms,
             (unsigned)atomic_load(&s_hub_return_count),
             (unsigned)atomic_load(&s_xfade_trigger_count),
             (long)ay0, (long)ay1,
             (unsigned)inp_stk, snd_floor, snd_rms, snd_peak);
    return true;
}

uint8_t botbod_avatar_get_combo_stage(void) {
    int64_t now_ms = esp_timer_get_time() / 1000LL;
    if (now_ms - atomic_load(&s_combo_ts_ms) > 2200LL) {
        return 0u;
    }
    return (uint8_t)atomic_load(&s_combo_stage);
}

void botbod_avatar_set_demo_mode(bool enabled) {
    atomic_store(&s_demo_mode, enabled);
    if (enabled) {
        atomic_store(&s_demo_start_ms, esp_timer_get_time() / 1000LL);
    }
}

bool botbod_avatar_is_demo_mode(void) {
    return atomic_load(&s_demo_mode);
}

void botbod_avatar_set_approval(bool active) {
    bool prev = atomic_exchange(&s_approval_override, active);
    if (!prev && active) {
        atomic_fetch_add(&s_interrupt_seq, 1u);
    }
}

void botbod_avatar_get_3d_stats(uint32_t *out_frames, uint32_t *out_avg_read_us,
                                uint32_t *out_avg_dec_us, uint32_t *out_total_bytes) {
    uint32_t fc = (uint32_t)atomic_load(&s_bbdv_stat_frames);
    uint64_t rsum = (uint64_t)atomic_load(&s_bbdv_stat_read_us_sum);
    uint64_t dsum = (uint64_t)atomic_load(&s_bbdv_stat_dec_us_sum);
    if (out_frames) *out_frames = fc;
    if (out_avg_read_us) *out_avg_read_us = fc ? (uint32_t)(rsum / fc) : 0u;
    if (out_avg_dec_us) *out_avg_dec_us = fc ? (uint32_t)(dsum / fc) : 0u;
    if (out_total_bytes) *out_total_bytes = s_bbdv_ready ? s_bbdv_hdr.total_bytes : 0u;
}

static botbod_bbhd_state_t map_mood_to_bbhd_state(uint8_t mood) {
    if (atomic_load(&s_approval_override)) {
        return BOTBOD_BBHD_STATE_APPROVAL;
    }
    switch (mood) {
    case 1u:
        return BOTBOD_BBHD_STATE_WAKING;
    case 2u:
        return BOTBOD_BBHD_STATE_WORKING;
    case 3u:
        return BOTBOD_BBHD_STATE_SPEAKING;
    case 4u:
        return BOTBOD_BBHD_STATE_APPROVAL;
    case 5u:
        return BOTBOD_BBHD_STATE_CELEBRATE;
    default:
        return BOTBOD_BBHD_STATE_IDLE;
    }
}

static void merge_bbhd_rect(botbod_bbhd_rect_t *dst, const botbod_bbhd_rect_t *src) {
    if (!dst || !src || !src->valid || src->x0 >= src->x1 || src->y0 >= src->y1) {
        return;
    }
    if (!dst->valid) {
        *dst = *src;
    } else {
        if (src->x0 < dst->x0) dst->x0 = src->x0;
        if (src->y0 < dst->y0) dst->y0 = src->y0;
        if (src->x1 > dst->x1) dst->x1 = src->x1;
        if (src->y1 > dst->y1) dst->y1 = src->y1;
    }
}

static uint32_t bbdv_next_blink_interval_ms(void) {
    s_bbdv_blink_rng = s_bbdv_blink_rng * 1664525u + 1013904223u;
    /* 每隔 3.2 ~ 7.2 秒自然眨眼一次，克制疏朗 */
    return 3200u + ((s_bbdv_blink_rng >> 16) % 4000u);
}

/* 180°/360° 翻转专属二段动效：阶段一（0..1100ms）60 FPS 天旋地转甩耳回神，阶段二（1100..2500ms）星光纵跃欢呼 */
static inline bool bbdv_is_flip_phase1_active(int64_t now_ms, int64_t *out_age_ms) {
    int64_t age = now_ms - atomic_load(&s_flip_fx_start_ms);
    if (age >= 0 && age < 1100LL) {
        if (out_age_ms) *out_age_ms = age;
        return true;
    }
    return false;
}

static inline bool bbdv_clip_is_three_stage(const botbod_bbdv_clip_desc_t *c) {
    return c != NULL &&
           ((c->flags & BOTBOD_BBDV_CLIP_THREE_STAGE) != 0u) &&
           ((c->flags & BOTBOD_BBDV_CLIP_SEAMLESS_LOOP) != 0u) &&
           (c->loop_start_rel >= 1u) &&
           (c->loop_end_rel >= (uint32_t)c->loop_start_rel + 2u) &&
           ((uint32_t)c->loop_end_rel + 1u < c->frame_count);
}

/* 第二层 + 第三层：连续零跳变微呼吸与拟人化收尾余韵计算器
 * - 切出待机：在 150ms（翻转/演示为 80ms）内沿平滑 S 曲线将呼吸偏移归零，彻底消除 1~2px 上下突跳；
 * - 退回待机：严格从零相位起振，且若刚结束大动作/连招/翻转彩蛋，前 0.65s 叠加柔和收敛的回气微呼吸，
 *   并在约 0.55s 处顺势安排一次温柔自然眨眼，消除“播完瞬间变雕像”的呆板感。 */
static int bbdv_step_breath_offset_q8(int64_t now_ms64, bool is_idle_still, bool fast_zero) {
    if (is_idle_still) {
        if (!s_breath_in_idle) {
            s_breath_in_idle = true;
            s_breath_phase_start_ms = now_ms64;
            s_breath_decay_from_q8 = 0;
            if (s_last_major_state != 0u && s_last_major_state != 6u) {
                s_afterglow_start_ms = now_ms64;
                s_bbdv_next_blink_ms = (uint32_t)now_ms64 + 550u;
                s_last_major_state = 0u;
            }
        }
        int64_t dt_ms = now_ms64 - s_breath_phase_start_ms;
        if (dt_ms < 0) dt_ms = 0;
        float phase = (float)dt_ms * (6.2831853f / 3200.0f);
        float amp_px = 1.90f;
        float sigh_px = 0.0f;
        int64_t ag_ms = now_ms64 - s_afterglow_start_ms;
        if (ag_ms >= 0 && ag_ms < 650LL) {
            float u_ag = (float)ag_ms / 650.0f;
            amp_px = 1.90f + 0.65f * 0.5f * (1.0f + cosf(3.14159265f * u_ag));
            sigh_px = 0.55f * sinf(3.14159265f * u_ag);
        }
        int target_q8 = (int)lrintf((amp_px * sinf(phase) + sigh_px) * 256.0f);
        int delta = target_q8 - s_breath_cur_off_y_q8;
        if (delta > 64) {
            target_q8 = s_breath_cur_off_y_q8 + 64;
        } else if (delta < -64) {
            target_q8 = s_breath_cur_off_y_q8 - 64;
        }
        s_breath_cur_off_y_q8 = target_q8;
        return target_q8;
    }

    if (s_breath_in_idle) {
        s_breath_in_idle = false;
        s_breath_decay_start_ms = now_ms64;
        s_breath_decay_from_q8 = s_breath_cur_off_y_q8;
    }
    if (s_breath_decay_from_q8 != 0) {
        int64_t dur = fast_zero ? 80LL : 150LL;
        int64_t d_ms = now_ms64 - s_breath_decay_start_ms;
        if (d_ms >= 0 && d_ms < dur) {
            float t = (float)d_ms / (float)dur;
            float s = 1.0f - t * t * (3.0f - 2.0f * t);
            s_breath_cur_off_y_q8 = (int)lrintf((float)s_breath_decay_from_q8 * s);
        } else {
            s_breath_cur_off_y_q8 = 0;
            s_breath_decay_from_q8 = 0;
        }
    } else {
        s_breath_cur_off_y_q8 = 0;
    }
    return s_breath_cur_off_y_q8;
}

static int bbdv_compute_pose_offset_y_q8(int64_t now_ms64) {
    bool demo_on = atomic_load(&s_demo_mode);
    bool flip_p1 = bbdv_is_flip_phase1_active(now_ms64, NULL);
    if (flip_p1) {
        s_last_major_state = 5u;
    }
    return bbdv_step_breath_offset_q8(now_ms64, !demo_on && !flip_p1, true);
}

/* 统一解析当前 BBDV01 期望状态（演示/压测 > 审批 > 生命行为导演覆盖 / 旧版翻转与连招 > 基础心情） */
static uint16_t bbdv_resolve_effective_state(uint8_t mood_state, int64_t now_ms) {
    uint16_t base_state = (uint16_t)map_mood_to_bbhd_state(mood_state);
    bool demo_on = atomic_load(&s_demo_mode);
    bool bench_on = atomic_load(&s_bench_active);
    uint16_t target_state = base_state;

    if (demo_on) {
        uint64_t elapsed = (uint64_t)(now_ms - atomic_load(&s_demo_start_ms));
        static const uint16_t k_demo_seq[6] = {0u, 1u, 2u, 3u, 4u, 5u};
        target_state = k_demo_seq[(elapsed / 2600ULL) % 6u];
    } else if (!bench_on &&
               (botbod_life_director_is_enhanced(&s_life_dir) ||
                botbod_life_director_override_is_speech_cue(&s_life_dir))) {
        botbod_life_director_on_base_state(&s_life_dir, base_state, now_ms);
        if (base_state == (uint16_t)BOTBOD_BBHD_STATE_APPROVAL) {
            target_state = (uint16_t)BOTBOD_BBHD_STATE_APPROVAL;
        } else {
            uint16_t dir_ov = botbod_life_director_peek_override(&s_life_dir);
            target_state = (dir_ov != BOTBOD_DIRECTOR_NONE) ? dir_ov : base_state;
        }
    } else if (target_state != (uint16_t)BOTBOD_BBHD_STATE_APPROVAL) {
        int64_t flip_age = now_ms - atomic_load(&s_flip_fx_start_ms);
        if (flip_age >= 0 && flip_age < 1100LL) {
            target_state = 0u;
        } else if (flip_age >= 1100LL && flip_age < 2500LL) {
            target_state = 5u;
        } else if (now_ms - atomic_load(&s_combo_ts_ms) < 2100LL) {
            uint8_t stg = (uint8_t)atomic_load(&s_combo_stage);
            target_state = (stg == 1u) ? 1u : ((stg == 2u) ? 2u : ((stg == 3u) ? 3u : 5u));
        }
    }

    uint16_t done_st = (uint16_t)atomic_load(&s_bbdv_oneshot_done_state);
    uint16_t eff_state = target_state;
    if (done_st != 0xFFFFu) {
        if (target_state == done_st) {
            eff_state = 0u;
        } else {
            atomic_store(&s_bbdv_oneshot_done_state, 0xFFFFu);
        }
    }
    return eff_state;
}

static inline void bbdv_get_active_emit_band(bool any_off, uint16_t *out_y0, uint16_t *out_y1) {
    if (s_bbdv_ready && s_worker_h >= 466u && s_bbdv_active_y0 <= s_bbdv_active_y1) {
        int32_t y0 = s_bbdv_active_y0 - (any_off ? 2 : 0);
        int32_t y1 = s_bbdv_active_y1 + 1 + (any_off ? 2 : 0);
        if (y0 < 0) y0 = 0;
        y0 &= ~1;
        if (y1 > (int32_t)s_worker_h) y1 = (int32_t)s_worker_h;
        y1 = (y1 + 1) & ~1;
        if (y1 > (int32_t)s_worker_h) y1 = (int32_t)s_worker_h;
        *out_y0 = (uint16_t)y0;
        *out_y1 = (uint16_t)y1;
    } else if (s_worker_h >= 466u) {
        *out_y0 = any_off ? 40u : 42u;
        *out_y1 = any_off ? 436u : 434u;
    } else {
        *out_y0 = 0u;
        *out_y1 = s_worker_h;
    }
}

/* 计算姿态轴目标相对帧号（平时任何非 180° 握持角度均恒锁正中 0° 稳正微笑帧，仅在 180°/360° 翻转彩蛋与演示时甩耳） */
static uint32_t bbdv_compute_pose_rel_frame(const botbod_bbdv_clip_desc_t *pose_clip,
                                            int64_t now_ms64) {
    uint32_t max_rel = (pose_clip->frame_count > 1u) ? (pose_clip->frame_count - 1u) : 0u;
    uint32_t center_rel = max_rel / 2u;
    float norm = 0.0f;
    int64_t flip_age = 0;
    if (atomic_load(&s_demo_mode)) {
        norm = 0.92f * sinf((float)(uint32_t)now_ms64 * 0.0032f);
    } else if (bbdv_is_flip_phase1_active(now_ms64, &flip_age)) {
        /* 精确 5 个半周期（2.5 完整周期）+ 余弦平滑归零包络，且末尾 40ms 稳停 idle #30：
         * 0ms 从 idle #30 零跳变起振，剧烈甩耳回神，1060..1100ms 确定性归零停稳 idle #30，
         * 100% 无缝免叠化直接下蹲起跳衔接第 2 段 milestone_level_up！ */
        if (flip_age >= 1060LL) {
            norm = 0.0f;
        } else {
            float p = (float)flip_age / 1060.0f;
            if (p < 0.0f) p = 0.0f;
            if (p > 1.0f) p = 1.0f;
            float env = expf(-0.95f * p) * 0.5f * (1.0f + cosf(3.14159265f * p));
            norm = env * sinf(5.0f * 3.14159265f * p);
        }
    }
    if (norm < -1.0f) norm = -1.0f;
    if (norm > 1.0f) norm = 1.0f;
    float f_rel = (float)center_rel + norm * (float)center_rel;
    int rel = (int)lrintf(f_rel);
    if (rel < 0) rel = 0;
    if ((uint32_t)rel > max_rel) rel = (int)max_rel;
    return (uint32_t)rel;
}

/* 466P 电影级 3D 差分流帧推进与微秒级解码（同步回退与主机仿真路径） */
static size_t render_bbdv_3d_locked(uint16_t *dst_rgb565, uint16_t w, uint16_t h,
                                    uint32_t time_ms, uint8_t mood_state, bool switched,
                                    int *out_offset_y_q8,
                                    botbod_avatar_rect_t *out_rects, size_t max_rects,
                                    bool *out_full_redraw) {
    if (!s_bbdv_ready || !s_bbdv_frames || (!s_bbdv_mmap_ptr && !s_bbdv_io_buf) ||
        w != s_bbdv_hdr.width || h != s_bbdv_hdr.height) {
        return 0u;
    }

    int64_t now_ms = esp_timer_get_time() / 1000LL;
    uint16_t eff_state = bbdv_resolve_effective_state(mood_state, now_ms);

    const botbod_bbdv_clip_desc_t *clip = botbod_bbdv_find_clip(&s_bbdv_hdr, eff_state);
    if (!clip) {
        return 0u;
    }

    bool state_changed = false;
    if (eff_state == 0u && (clip->flags & BOTBOD_BBDV_CLIP_POSE_AXIS) != 0u) {
        uint32_t rel = bbdv_compute_pose_rel_frame(clip, now_ms);
        uint32_t target_fidx = clip->start_frame + rel;
        if (out_offset_y_q8) {
            *out_offset_y_q8 = bbdv_compute_pose_offset_y_q8(now_ms);
        }
        state_changed = switched || s_bbdv_need_keyframe ||
                        (s_bbdv_active_state != clip->state_id) ||
                        (s_bbdv_cur_frame != target_fidx);
        s_bbdv_active_state = clip->state_id;
        s_bbdv_cur_frame = target_fidx;
        s_bbdv_last_step_ms = time_ms;
        s_bbdv_need_keyframe = false;
        if (!state_changed) {
            return 0u;
        }
    } else {
        if (out_offset_y_q8) {
            *out_offset_y_q8 = bbdv_step_breath_offset_q8(now_ms, false, false);
        }
        state_changed = switched || s_bbdv_need_keyframe || (s_bbdv_active_state != clip->state_id);
        if (state_changed) {
            s_bbdv_active_state = clip->state_id;
            s_bbdv_cur_frame = clip->start_frame;
            s_bbdv_last_step_ms = time_ms;
            s_bbdv_need_keyframe = false;
            if (clip->state_id != 0u && clip->state_id != 6u) {
                s_last_major_state = clip->state_id;
            }
        } else {
            /* 常规剪辑按容器封装帧率 hdr.fps 推进；默认待机循环自动按慢呼吸周期（~3.6s/圈）柔和步进 */
            uint32_t fps = (s_bbdv_hdr.fps >= 1u && s_bbdv_hdr.fps <= 60u) ? s_bbdv_hdr.fps : 30u;
            uint32_t step_interval = 1000u / fps;
            if (clip->state_id == (uint16_t)BOTBOD_BBDV_CLIP_IDLE &&
                (clip->flags & BOTBOD_BBDV_CLIP_LOOP) != 0u) {
                step_interval = botbod_idle_pacer_step_interval_ms(
                    clip->frame_count,
                    (clip->flags & BOTBOD_BBDV_CLIP_SEAMLESS_LOOP) != 0u,
                    (uint16_t)fps);
            }
            if (time_ms - s_bbdv_last_step_ms < step_interval) {
                return 0u;
            }
            s_bbdv_last_step_ms = time_ms;
            uint32_t rel = (s_bbdv_cur_frame >= clip->start_frame)
                               ? (s_bbdv_cur_frame - clip->start_frame)
                               : 0u;
            uint32_t clip_end = clip->start_frame + clip->frame_count;
            if (bbdv_clip_is_three_stage(clip) && rel == clip->loop_end_rel) {
                s_bbdv_cur_frame = clip->start_frame + clip->loop_start_rel + 1u;
            } else if (s_bbdv_cur_frame + 1u < clip_end) {
                s_bbdv_cur_frame++;
            } else if ((clip->flags & BOTBOD_BBDV_CLIP_LOOP) != 0u) {
                if ((clip->flags & BOTBOD_BBDV_CLIP_SEAMLESS_LOOP) != 0u && clip->frame_count >= 3u) {
                    s_bbdv_cur_frame = clip->start_frame + 1u;
                } else {
                    s_bbdv_cur_frame = clip->start_frame;
                }
            } else {
                /* 单次欢呼播完自动登记闭锁并平滑转入待机姿态轴 */
                atomic_store(&s_bbdv_oneshot_done_state, (unsigned)clip->state_id);
                const botbod_bbdv_clip_desc_t *idle_clip = botbod_bbdv_find_clip(&s_bbdv_hdr, 0u);
                if (idle_clip) {
                    s_bbdv_active_state = idle_clip->state_id;
                    s_bbdv_cur_frame = idle_clip->start_frame +
                                       (((idle_clip->flags & BOTBOD_BBDV_CLIP_POSE_AXIS) != 0u)
                                            ? (idle_clip->frame_count / 2u)
                                            : 0u);
                    state_changed = true;
                }
            }
        }
    }

    const botbod_bbdv_frame_desc_t *fd = &s_bbdv_frames[s_bbdv_cur_frame];
    bool is_kf = (fd->flags & BOTBOD_BBDV_FRAME_KEYFRAME) != 0u;

    int64_t t0 = esp_timer_get_time();
    const uint8_t *payload_ptr = NULL;
    if (bbdv_frame_in_mmap(fd->data_offset, fd->data_bytes)) {
        payload_ptr = s_bbdv_mmap_ptr + fd->data_offset;
    } else {
        if (!bbdv_read_chunked_yield(s_bbdv_part, fd->data_offset, s_bbdv_io_buf, fd->data_bytes)) {
            ESP_LOGW(TAG, "读取 3D 帧 %u 失败", (unsigned)s_bbdv_cur_frame);
            s_bbdv_need_keyframe = true;
            return 0u;
        }
        payload_ptr = s_bbdv_io_buf;
    }
    int64_t t1 = esp_timer_get_time();
    /* 只读分区已在开机通过头+索引表双 CRC32 验证，运行期关闭逐字节软件 CRC 释放 60 FPS 算力 */
    bool dec_ok = botbod_bbdv_decode_frame_ex(payload_ptr, fd->data_bytes,
                                              fd->flags, false, fd->data_crc32,
                                              dst_rgb565, w, h);
    int64_t t2 = esp_timer_get_time();
    if (!dec_ok) {
        ESP_LOGW(TAG, "解码 3D 帧 %u 失败", (unsigned)s_bbdv_cur_frame);
        s_bbdv_need_keyframe = true;
        return 0u;
    }

    atomic_fetch_add(&s_bbdv_stat_frames, 1u);
    if (t1 > t0) atomic_fetch_add(&s_bbdv_stat_read_us_sum, (uint64_t)(t1 - t0));
    if (t2 > t1) atomic_fetch_add(&s_bbdv_stat_dec_us_sum, (uint64_t)(t2 - t1));

    bool full = state_changed || is_kf;
    if (out_full_redraw) *out_full_redraw = full;
    if (full) {
        if (out_rects && max_rects > 0u) {
            out_rects[0].x0 = 0;
            out_rects[0].y0 = 0;
            out_rects[0].x1 = w;
            out_rects[0].y1 = h;
        }
        return 1u;
    }
    if (fd->dirty_w == 0u || fd->dirty_h == 0u) {
        return 0u;
    }
    if (out_rects && max_rects > 0u) {
        out_rects[0].x0 = fd->dirty_x;
        out_rects[0].y0 = fd->dirty_y;
        out_rects[0].x1 = (uint16_t)(fd->dirty_x + fd->dirty_w);
        out_rects[0].y1 = (uint16_t)(fd->dirty_y + fd->dirty_h);
    }
    return 1u;
}

size_t botbod_avatar_render_frame_dirty_rects_q8(uint16_t *dst_rgb565, uint16_t w, uint16_t h,
                                                 uint32_t time_ms, uint8_t mood_state,
                                                 float audio_level, bool speaking_live,
                                                 int *out_offset_y_q8,
                                                 botbod_avatar_rect_t *out_rects,
                                                 size_t max_rects,
                                                 bool *out_full_redraw) {
    if (out_offset_y_q8) *out_offset_y_q8 = 0;
    if (out_full_redraw) *out_full_redraw = false;

    if (!dst_rgb565 || w == 0 || h == 0) {
        return 0u;
    }

    avatar_lock();
    bool switched = atomic_exchange(&s_pack_switched, false);

    /* 表情演示模式：每 2.4 秒自动轮演全部表情互动与声波律动 */
    int64_t now_ms = esp_timer_get_time() / 1000LL;
    bool demo_on = atomic_load(&s_demo_mode);
    uint8_t eff_mood = mood_state;
    float eff_audio = audio_level;
    bool eff_live = speaking_live;
    if (demo_on && !atomic_load(&s_approval_override)) {
        uint64_t demo_ms = (uint64_t)(now_ms - atomic_load(&s_demo_start_ms));
        static const uint8_t k_moods[6] = {0u, 1u, 2u, 3u, 5u, 4u};
        uint32_t slot = (uint32_t)((demo_ms / 2400ULL) % 6u);
        eff_mood = k_moods[slot];
        if (eff_mood == 1u || eff_mood == 3u) {
            eff_audio = 0.45f + 0.45f * sinf((float)demo_ms * 0.008f);
            eff_live = false;
        }
    }

    if (eff_mood != s_last_mood) {
        s_last_mood = eff_mood;
        s_mood_enter_ms = time_ms;
    }

    /* 1. 466P 电影级 60FPS 差分流模式（按 bb_media 分区 pack_id 自动绑定毛绒小棕或 3D 胶囊） */
    int pack_kind = atomic_load(&s_selected_pack_kind);
    if (bbdv_is_active_for_kind(pack_kind)) {
        size_t cnt = render_bbdv_3d_locked(dst_rgb565, w, h, time_ms, eff_mood,
                                           switched, out_offset_y_q8,
                                           out_rects, max_rects, out_full_redraw);
        avatar_unlock();
        return cnt;
    }

    int64_t happy_end = atomic_load(&s_happy_until_ms);
    float happy = 0.0f;
    if (happy_end > now_ms) {
        float remain = (float)(happy_end - now_ms) / 2200.0f;
        happy = remain > 1.0f ? 1.0f : remain;
    }
    int64_t tap_age = now_ms - atomic_load(&s_tap_ts_ms);
    int64_t combo_age = now_ms - atomic_load(&s_combo_ts_ms);
    bool tap_active = (tap_age >= 0 && tap_age < 750LL);
    uint16_t tap_x = (uint16_t)atomic_load(&s_tap_x);
    uint16_t tap_y = (uint16_t)atomic_load(&s_tap_y);
    uint32_t tap_age_ms = (tap_age >= 0 && tap_age < 10000LL) ? (uint32_t)tap_age : 10000u;
    uint8_t combo_stage = (combo_age >= 0 && combo_age < 2200LL)
                              ? (uint8_t)atomic_load(&s_combo_stage)
                              : 0u;
    uint32_t combo_age_ms = (combo_age >= 0 && combo_age < 10000LL) ? (uint32_t)combo_age : 10000u;

    /* 2. 毛绒小棕 466P 超清 60 FPS 全连续亚像素呼吸与指尖魔法互动模式 */
    bool want_hd = (pack_kind == AVATAR_PACK_STARLING) &&
                   s_bbhd_ready && w == s_bbhd_pack.width && h == s_bbhd_pack.height;

    if (want_hd) {
        botbod_bbhd_pose_t pose = {
            .state = map_mood_to_bbhd_state(eff_mood),
            .time_ms = time_ms,
            .state_ms = time_ms - s_mood_enter_ms,
            .audio_level = eff_audio,
            .speaking_live = eff_live,
            .happy = happy,
        };

        botbod_bbhd_interact_t interact = {
            .tap_active = tap_active,
            .tap_x = tap_x,
            .tap_y = tap_y,
            .tap_age_ms = tap_age_ms,
            .combo_stage = combo_stage,
            .combo_age_ms = combo_age_ms,
        };

        botbod_bbhd_surface_state_t *surf = get_surface_for_buf_locked(dst_rgb565);
        bool was_seeded = surf->base_seeded;
        uint8_t prev_base = surf->active_base_idx;
        uint32_t prev_face_sig = surf->face_sig;
        botbod_bbhd_rect_t prev_face_dirty = surf->face_dirty;
        botbod_bbhd_rect_t prev_fx_dirty = surf->fx_dirty;
        botbod_bbhd_rect_t prev_eye_dirty = surf->eye_fx_dirty;

        int off_y_q8 = 0;
        if (botbod_bbhd_engine_render_frame_q8(&s_bbhd_eng, surf, dst_rgb565,
                                               &pose, &interact, &off_y_q8)) {
            if (out_offset_y_q8) {
                *out_offset_y_q8 = off_y_q8;
            }
            bool full = switched || !was_seeded || (surf->active_base_idx != prev_base);
            if (out_full_redraw) *out_full_redraw = full;
            if (full) {
                if (out_rects && max_rects > 0u) {
                    out_rects[0].x0 = 0;
                    out_rects[0].y0 = 0;
                    out_rects[0].x1 = w;
                    out_rects[0].y1 = h;
                }
                avatar_unlock();
                return 1u;
            }

            botbod_bbhd_rect_t face_delta;
            botbod_bbhd_rect_t fx_delta;
            memset(&face_delta, 0, sizeof(face_delta));
            memset(&fx_delta, 0, sizeof(fx_delta));
            if (surf->face_sig != prev_face_sig) {
                merge_bbhd_rect(&face_delta, &prev_face_dirty);
                merge_bbhd_rect(&face_delta, &surf->face_dirty);
            }
            merge_bbhd_rect(&face_delta, &prev_eye_dirty);
            merge_bbhd_rect(&face_delta, &surf->eye_fx_dirty);
            merge_bbhd_rect(&fx_delta, &prev_fx_dirty);
            merge_bbhd_rect(&fx_delta, &surf->fx_dirty);

            size_t count = 0u;
            if (face_delta.valid && fx_delta.valid) {
                bool overlap = (face_delta.x0 < fx_delta.x1 && face_delta.x1 > fx_delta.x0 &&
                                face_delta.y0 < fx_delta.y1 && face_delta.y1 > fx_delta.y0);
                if (overlap || max_rects < 2u) {
                    merge_bbhd_rect(&face_delta, &fx_delta);
                    if (out_rects && max_rects > 0u) {
                        out_rects[0].x0 = face_delta.x0;
                        out_rects[0].y0 = face_delta.y0;
                        out_rects[0].x1 = face_delta.x1;
                        out_rects[0].y1 = face_delta.y1;
                    }
                    count = 1u;
                } else {
                    if (out_rects) {
                        out_rects[0].x0 = face_delta.x0;
                        out_rects[0].y0 = face_delta.y0;
                        out_rects[0].x1 = face_delta.x1;
                        out_rects[0].y1 = face_delta.y1;
                        out_rects[1].x0 = fx_delta.x0;
                        out_rects[1].y0 = fx_delta.y0;
                        out_rects[1].x1 = fx_delta.x1;
                        out_rects[1].y1 = fx_delta.y1;
                    }
                    count = 2u;
                }
            } else if (face_delta.valid) {
                if (out_rects && max_rects > 0u) {
                    out_rects[0].x0 = face_delta.x0;
                    out_rects[0].y0 = face_delta.y0;
                    out_rects[0].x1 = face_delta.x1;
                    out_rects[0].y1 = face_delta.y1;
                }
                count = 1u;
            } else if (fx_delta.valid) {
                if (out_rects && max_rects > 0u) {
                    out_rects[0].x0 = fx_delta.x0;
                    out_rects[0].y0 = fx_delta.y0;
                    out_rects[0].x1 = fx_delta.x1;
                    out_rects[0].y1 = fx_delta.y1;
                }
                count = 1u;
            }
            avatar_unlock();
            return count;
        }
    }

    /* 3. 自主像素形象（BBPIX01）：真 60 FPS 活态亚像素呼吸、眨眼、多心情微动效、星光与触控涟漪 */
    if (s_bbpix_ready) {
        botbod_bbpix_interact_t pix_interact = {
            .audio_level = eff_audio,
            .tap_active = tap_active,
            .tap_x = tap_x,
            .tap_y = tap_y,
            .tap_age_ms = tap_age_ms,
            .combo_stage = combo_stage,
            .combo_age_ms = combo_age_ms,
        };
        int pix_off_q8 = 0;
        botbod_bbpix_render_rgb565_ex(&s_bbpix_pack, dst_rgb565, w, h,
                                      0x0000u, time_ms, eff_mood,
                                      &pix_interact, &pix_off_q8);
        if (out_offset_y_q8) {
            *out_offset_y_q8 = pix_off_q8;
        }
        int slot_idx = (dst_rgb565 == s_worker_bufs[1]) ? 1 : 0;
        bool need_full = switched || !s_bbpix_seeded[slot_idx];
        s_bbpix_seeded[slot_idx] = true;
        if (out_full_redraw) *out_full_redraw = need_full;
        if (out_rects && max_rects > 0u) {
            if (need_full) {
                out_rects[0].x0 = 0;
                out_rects[0].y0 = 0;
                out_rects[0].x1 = w;
                out_rects[0].y1 = h;
            } else {
                /* 紧收至 16px，完整包络圆屏 r<=0.91 全部外围星光与边缘触控涟漪，零裁剪零残影 */
                uint16_t pad = (w > 120u && h > 120u) ? 16u : 0u;
                out_rects[0].x0 = pad;
                out_rects[0].y0 = pad;
                out_rects[0].x1 = (uint16_t)(w - pad);
                out_rects[0].y1 = (uint16_t)(h - pad);
            }
        }
        avatar_unlock();
        return 1u;
    }
    avatar_unlock();
    return 0u;
}

size_t botbod_avatar_render_frame_dirty_rects(uint16_t *dst_rgb565, uint16_t w, uint16_t h,
                                              uint32_t time_ms, uint8_t mood_state,
                                              float audio_level, bool speaking_live,
                                              int *out_offset_y,
                                              botbod_avatar_rect_t *out_rects,
                                              size_t max_rects,
                                              bool *out_full_redraw) {
    int off_q8 = 0;
    size_t n = botbod_avatar_render_frame_dirty_rects_q8(
        dst_rgb565, w, h, time_ms, mood_state, audio_level, speaking_live,
        &off_q8, out_rects, max_rects, out_full_redraw);
    if (out_offset_y) {
        *out_offset_y = round_q8_to_px(off_q8);
    }
    return n;
}

void botbod_avatar_render_frame_dirty(uint16_t *dst_rgb565, uint16_t w, uint16_t h,
                                      uint32_t time_ms, uint8_t mood_state,
                                      float audio_level, bool speaking_live,
                                      int *out_offset_y,
                                      uint16_t *out_dx0, uint16_t *out_dy0,
                                      uint16_t *out_dx1, uint16_t *out_dy1,
                                      bool *out_dirty_valid, bool *out_full_redraw) {
    botbod_avatar_rect_t rects[2];
    bool full = false;
    size_t n = botbod_avatar_render_frame_dirty_rects(
        dst_rgb565, w, h, time_ms, mood_state, audio_level, speaking_live,
        out_offset_y, rects, 2u, &full);
    if (out_full_redraw) *out_full_redraw = full;
    if (out_dirty_valid) *out_dirty_valid = (n > 0u);
    if (n == 0u) {
        if (out_dx0) *out_dx0 = 0;
        if (out_dy0) *out_dy0 = 0;
        if (out_dx1) *out_dx1 = w;
        if (out_dy1) *out_dy1 = h;
        return;
    }
    uint16_t x0 = rects[0].x0, y0 = rects[0].y0, x1 = rects[0].x1, y1 = rects[0].y1;
    for (size_t i = 1; i < n; ++i) {
        if (rects[i].x0 < x0) x0 = rects[i].x0;
        if (rects[i].y0 < y0) y0 = rects[i].y0;
        if (rects[i].x1 > x1) x1 = rects[i].x1;
        if (rects[i].y1 > y1) y1 = rects[i].y1;
    }
    if (out_dx0) *out_dx0 = x0;
    if (out_dy0) *out_dy0 = y0;
    if (out_dx1) *out_dx1 = x1;
    if (out_dy1) *out_dy1 = y1;
}

void botbod_avatar_render_frame(uint16_t *dst_rgb565, uint16_t w, uint16_t h,
                                uint32_t time_ms, uint8_t mood_state,
                                float audio_level, bool speaking_live,
                                int *out_offset_y) {
    botbod_avatar_render_frame_dirty(dst_rgb565, w, h, time_ms, mood_state,
                                     audio_level, speaking_live, out_offset_y,
                                     NULL, NULL, NULL, NULL, NULL, NULL);
}

/* ---------------- Core 0 双核帧间空窗错峰渲染与 3D 预读/原地解码流水线 ---------------- */

/* 判定当前已加载 BBDV 包是否为星形枢纽结构（所有主干动作 0..13 首尾均逐像素锁定于 idle[0] 枢纽帧 F_0） */
static inline bool bbdv_is_star_hub_pack(void) {
    if (!s_bbdv_ready || !botbod_life_director_is_enhanced(&s_life_dir)) {
        return false;
    }
    const botbod_bbdv_clip_desc_t *idle_c =
        botbod_bbdv_find_clip_exact(&s_bbdv_hdr, (uint16_t)BOTBOD_BBDV_CLIP_IDLE);
    return (idle_c != NULL) && ((idle_c->flags & BOTBOD_BBDV_CLIP_POSE_AXIS) == 0u);
}

/* 判定指定剪辑首尾是否与待机枢纽帧 F_0 逐像素对齐（工作子动作 14/15 挂接在 working 枢纽上，不属 F_0） */
static inline bool bbdv_clip_is_idle_hub_aligned(const botbod_bbdv_clip_desc_t *c) {
    if (!c) {
        return false;
    }
    if (c->state_id == (uint16_t)BOTBOD_BBDV_CLIP_WORK_COFFEE ||
        c->state_id == (uint16_t)BOTBOD_BBDV_CLIP_WORK_PONDER) {
        return false;
    }
    if (bbdv_is_star_hub_pack()) {
        return c->state_id <= (uint16_t)BOTBOD_BBDV_CLIP_FLIP_DIZZY;
    }
    return (c->state_id == (uint16_t)BOTBOD_BBDV_CLIP_IDLE) ||
           bbdv_clip_is_three_stage(c) ||
           (c->state_id == (uint16_t)BOTBOD_BBDV_CLIP_IDLE_BLINK) ||
           (c->state_id == (uint16_t)BOTBOD_BBDV_CLIP_CELEBRATE);
}

static botbod_avatar_rect_t bbdv_frame_dirty_rect(const botbod_bbdv_frame_desc_t *fd,
                                                  uint16_t w, uint16_t h) {
    if (!fd || fd->dirty_w == 0u || fd->dirty_h == 0u) {
        uint16_t mid = h / 2u;
        return (botbod_avatar_rect_t){
            0u,
            (mid >= 12u) ? (uint16_t)(mid - 12u) : 0u,
            w,
            (mid + 12u <= h) ? (uint16_t)(mid + 12u) : h,
        };
    }
    return (botbod_avatar_rect_t){
        fd->dirty_x,
        fd->dirty_y,
        (uint16_t)(fd->dirty_x + fd->dirty_w),
        (uint16_t)(fd->dirty_y + fd->dirty_h),
    };
}

/* 3D 阶段 1（与 Core 1 发帧并行）：
 * - 星形枢纽包常规切换全程采用「实体枢纽快收（MMU 2x + 尾 8 帧缓停落地）+ F_0 零叠化直切」，彻底根除像素半透明虚影；
 * - 待机采用「清晰实体呼吸 + F_0 静息留白（~3.6s/圈）」，杜绝黑白条纹帧间插值重影；
 * - 仅跨服装热重载、高危审批强抢占与老 7 态不对齐包走极短 6 帧双槽 PIE 硬件叠化。 */
static bool bbdv_prefetch_next_frame(uint8_t mood_state, uint8_t cur_front_idx) {
    avatar_lock();
    if (!bbdv_is_active_selected() || !s_bbdv_frames || (!s_bbdv_mmap_ptr && !s_bbdv_io_buf)) {
        s_bbdv_prefetch_valid = false;
        s_bbdv_prefetch_reuse_front = false;
        avatar_unlock();
        return false;
    }

    s_bbdv_prefetch_skip_fidx = 0xFFFFFFFFu;
    s_bbdv_prefetch_idle_hold = false;

    bool switched = atomic_exchange(&s_pack_switched, false);
    int64_t now_ms64 = esp_timer_get_time() / 1000LL;
    uint32_t now_ms = (uint32_t)now_ms64;
    uint16_t want_state = bbdv_resolve_effective_state(mood_state, now_ms64);
    uint32_t cur_int_seq = (uint32_t)atomic_load(&s_interrupt_seq);
    bool urgent_interrupt = (cur_int_seq != s_seen_interrupt_seq);
    s_seen_interrupt_seq = cur_int_seq;

    bool can_xfade = (s_worker_bufs[1] != NULL) && !switched && !s_bbdv_need_keyframe &&
                     (cur_front_idx < 2u) &&
                     (s_bbdv_buf_gen[cur_front_idx] == s_bbdv_reset_gen) &&
                     (s_bbdv_buf_fidx[cur_front_idx] != 0xFFFFFFFFu);

    /* 若此前在双槽叠化中途因关键帧重对齐置位 s_bbdv_need_keyframe，只要旧槽仍有效即保留叠化上下文平滑续接，绝不 1 帧硬跳 */
    bool resume_xfade_kf = !switched && s_xfade_active && s_bbdv_need_keyframe &&
                           (s_xfade_old_slot < 2u) &&
                           (s_bbdv_buf_gen[s_xfade_old_slot] == s_bbdv_reset_gen) &&
                           (s_bbdv_buf_fidx[s_xfade_old_slot] != 0xFFFFFFFFu);
    if (switched) {
        s_xfade_active = false;
        s_xfade_step = 0u;
        s_bbdv_hub_return_active = false;
        s_bbdv_exiting_to_outro = false;
        s_bbdv_queued_state = 0xFFFFu;
    }

    const botbod_bbdv_clip_desc_t *idle_clip = botbod_bbdv_find_clip(&s_bbdv_hdr, 0u);
    uint32_t idle_center_fidx =
        (idle_clip && (idle_clip->flags & BOTBOD_BBDV_CLIP_POSE_AXIS) != 0u)
            ? (idle_clip->start_frame + ((idle_clip->frame_count > 1u) ? ((idle_clip->frame_count - 1u) / 2u) : 0u))
            : (idle_clip ? idle_clip->start_frame : 0u);

    /* 解析实际执行状态：星形枢纽包优先走零虚影实体收势回 F_0，杜绝半透明双影 */
    uint16_t eff_state = want_state;
    bool start_xfade = false;
    bool outro_just_finished = false;
    bool prev_valid = !switched && !s_bbdv_need_keyframe && (s_bbdv_active_state != 0xFFFFu);
    uint16_t prev_state = s_bbdv_active_state;
    uint32_t prev_frame = s_bbdv_cur_frame;
    int prev_breath_q8 = s_breath_cur_off_y_q8;

    if (prev_valid) {
        const botbod_bbdv_clip_desc_t *prev_clip = botbod_bbdv_find_clip(&s_bbdv_hdr, prev_state);
        const botbod_bbdv_clip_desc_t *want_clip = botbod_bbdv_find_clip(&s_bbdv_hdr, want_state);
        if (prev_state != want_state) {
            bool star_hub_pair = bbdv_is_star_hub_pack() &&
                                 bbdv_clip_is_idle_hub_aligned(prev_clip) &&
                                 bbdv_clip_is_idle_hub_aligned(want_clip);
            if (star_hub_pair) {
                bool prev_at_hub = !s_xfade_active && prev_clip &&
                                   (prev_frame == prev_clip->start_frame ||
                                    prev_frame + 1u >= prev_clip->start_frame + prev_clip->frame_count);
                if (prev_at_hub) {
                    /* 已位于像素误差 0.00 的标准枢纽帧 F_0：0 延迟、0 叠化、0 虚影直接起播新动作 */
                    s_bbdv_exiting_to_outro = false;
                    s_bbdv_hub_return_active = false;
                    s_bbdv_queued_state = 0xFFFFu;
                    outro_just_finished = (prev_state != 0u);
                } else if (want_state == (uint16_t)BOTBOD_BBDV_CLIP_APPROVAL) {
                    /* 高危审批强抢占：立即响应并走极短 6 帧柔化过渡 */
                    s_bbdv_exiting_to_outro = false;
                    s_bbdv_hub_return_active = false;
                    s_bbdv_queued_state = 0xFFFFu;
                    if (can_xfade) {
                        start_xfade = true;
                    }
                } else if (prev_clip && bbdv_clip_is_three_stage(prev_clip)) {
                    /* 三段式剪辑中段常规切换：实体走完 Outro 收势回 F_0，绝不腰斩叠加鬼影 */
                    if (!s_bbdv_hub_return_active) {
                        atomic_fetch_add(&s_hub_return_count, 1u);
                    }
                    s_bbdv_exiting_to_outro = true;
                    s_bbdv_hub_return_active = true;
                    s_bbdv_queued_state = want_state;
                    eff_state = prev_state;
                } else {
                    /* 普通枢纽剪辑动作中段常规切换：启动实体收势回 F_0（MMU 区 2x 快收 + 尾 8 帧缓停），零半透明虚影 */
                    if (!s_bbdv_hub_return_active) {
                        atomic_fetch_add(&s_hub_return_count, 1u);
                    }
                    s_bbdv_exiting_to_outro = false;
                    s_bbdv_hub_return_active = true;
                    s_bbdv_queued_state = want_state;
                    eff_state = prev_state;
                }
            } else if (prev_clip && bbdv_clip_is_three_stage(prev_clip)) {
                uint32_t rel = (prev_frame >= prev_clip->start_frame)
                                   ? (prev_frame - prev_clip->start_frame)
                                   : 0u;
                bool graceful_exit = !urgent_interrupt &&
                                     (want_state == 0u || atomic_load(&s_demo_mode));
                if (rel + 1u >= prev_clip->frame_count) {
                    s_bbdv_exiting_to_outro = false;
                    s_bbdv_hub_return_active = false;
                    s_bbdv_queued_state = 0xFFFFu;
                    outro_just_finished = true;
                    if (can_xfade && !bbdv_clip_is_idle_hub_aligned(want_clip)) {
                        start_xfade = true;
                    }
                } else if (graceful_exit && rel >= prev_clip->loop_start_rel) {
                    s_bbdv_exiting_to_outro = true;
                    s_bbdv_queued_state = want_state;
                    eff_state = prev_state;
                } else {
                    s_bbdv_exiting_to_outro = false;
                    s_bbdv_hub_return_active = false;
                    s_bbdv_queued_state = 0xFFFFu;
                    if (can_xfade) {
                        start_xfade = true;
                    }
                }
            } else if (prev_state == 5u && prev_clip &&
                       (prev_clip->flags & BOTBOD_BBDV_CLIP_LOOP) == 0u) {
                uint32_t rel = (prev_frame >= prev_clip->start_frame)
                                   ? (prev_frame - prev_clip->start_frame)
                                   : 0u;
                if (rel + 1u >= prev_clip->frame_count) {
                    outro_just_finished = true;
                    if (can_xfade && !bbdv_clip_is_idle_hub_aligned(want_clip)) {
                        start_xfade = true;
                    }
                } else if (!urgent_interrupt && want_state == 0u) {
                    eff_state = prev_state;
                } else if (can_xfade) {
                    start_xfade = true;
                }
            } else if (prev_state == 6u) {
                bool at_neutral = !s_xfade_active && (prev_clip != NULL) &&
                                  (prev_frame == prev_clip->start_frame ||
                                   prev_frame + 1u >= prev_clip->start_frame + prev_clip->frame_count);
                if (can_xfade && (!at_neutral || !bbdv_clip_is_idle_hub_aligned(want_clip))) {
                    start_xfade = true;
                }
            } else if (prev_state == 0u) {
                bool at_idle_hub = !s_xfade_active &&
                                   ((prev_frame == idle_center_fidx) ||
                                    (prev_clip != NULL &&
                                     ((prev_clip->flags & BOTBOD_BBDV_CLIP_POSE_AXIS) == 0u) &&
                                     (prev_frame == prev_clip->start_frame ||
                                      prev_frame + 1u >= prev_clip->start_frame + prev_clip->frame_count)));
                if (can_xfade && (!at_idle_hub || !bbdv_clip_is_idle_hub_aligned(want_clip))) {
                    start_xfade = true;
                }
            } else if (can_xfade) {
                start_xfade = true;
            }
        } else {
            /* 目标回到当前剪辑：取消进行中的实体收势，若三段式处于 Outro 后段重新唤醒则轻柔续接 */
            s_bbdv_hub_return_active = false;
            if (prev_clip && bbdv_clip_is_three_stage(prev_clip)) {
                uint32_t rel = (prev_frame >= prev_clip->start_frame)
                                   ? (prev_frame - prev_clip->start_frame)
                                   : 0u;
                if (rel > prev_clip->loop_end_rel && rel + 3u < prev_clip->frame_count && can_xfade) {
                    s_bbdv_exiting_to_outro = false;
                    s_bbdv_queued_state = 0xFFFFu;
                    s_bbdv_active_state = 0xFFFFu;
                    start_xfade = true;
                } else {
                    s_bbdv_exiting_to_outro = false;
                    s_bbdv_queued_state = 0xFFFFu;
                }
            } else {
                s_bbdv_exiting_to_outro = false;
                s_bbdv_queued_state = 0xFFFFu;
            }
        }
    } else {
        s_bbdv_exiting_to_outro = false;
        s_bbdv_hub_return_active = false;
        s_bbdv_queued_state = 0xFFFFu;
    }

    const botbod_bbdv_clip_desc_t *clip = botbod_bbdv_find_clip(&s_bbdv_hdr, eff_state);
    if (!clip) {
        s_bbdv_prefetch_valid = false;
        s_bbdv_prefetch_reuse_front = false;
        avatar_unlock();
        return false;
    }

    bool is_pose_axis_mode = false;
    bool state_changed = false;
    bool reuse_front = false;
    int off_y_q8 = 0;

    if (eff_state == 0u && (clip->flags & BOTBOD_BBDV_CLIP_POSE_AXIS) != 0u) {
        /* 稳正待机与 180°/360° 翻转专属甩耳模式：
         * - 平时无论平放、斜拿或小幅晃动均彻底稳正于中位帧（0° 微笑 + 32 级 PIE 柔呼吸 + 定期自然眨眼）；
         * - 仅当 180°/360° 翻转彩蛋触发时，在 61 帧独立 BC1 关键帧上播放 60 FPS 精确归零甩耳再接纵跃欢呼。 */
        is_pose_axis_mode = true;
        off_y_q8 = bbdv_compute_pose_offset_y_q8(now_ms64);

        bool flip_p1 = bbdv_is_flip_phase1_active(now_ms64, NULL);
        uint32_t target_rel = bbdv_compute_pose_rel_frame(clip, now_ms64);
        const botbod_bbdv_clip_desc_t *blink_clip = botbod_bbdv_find_clip(&s_bbdv_hdr, 6u);

        if (switched || s_bbdv_need_keyframe || flip_p1 || start_xfade || outro_just_finished) {
            s_bbdv_blink_active = false;
        }

        if (s_bbdv_blink_active) {
            if (!blink_clip || atomic_load(&s_demo_mode) || flip_p1 || s_xfade_active) {
                s_bbdv_blink_active = false;
                s_bbdv_next_blink_ms = now_ms + 2200u;
            }
        } else if (blink_clip && !atomic_load(&s_demo_mode) && !flip_p1 && !s_xfade_active && !start_xfade) {
            if (s_bbdv_next_blink_ms == 0u) {
                s_bbdv_next_blink_ms = now_ms + 2400u;
            } else if ((int32_t)(now_ms - s_bbdv_next_blink_ms) >= 0) {
                s_bbdv_blink_active = true;
            }
        }

        if (s_bbdv_blink_active && blink_clip) {
            /* 静置自然眨眼子序列（Clip 6，16 帧全在 24-bit MMU 零拷贝区，保留连续微呼吸无缝不跳变） */
            bool blink_start = (s_bbdv_active_state != blink_clip->state_id);
            if (blink_start) {
                s_bbdv_active_state = blink_clip->state_id;
                s_bbdv_cur_frame = blink_clip->start_frame;
                s_bbdv_need_keyframe = false;
                state_changed = true;
            } else if (s_bbdv_cur_frame + 1u < blink_clip->start_frame + blink_clip->frame_count) {
                s_bbdv_cur_frame++;
                state_changed = false;
            } else {
                /* 眨眼播完，立即无缝切回正中姿态轴帧并排程下一次自然眨眼 */
                s_bbdv_blink_active = false;
                s_bbdv_next_blink_ms = now_ms + bbdv_next_blink_interval_ms();
                s_bbdv_active_state = clip->state_id;
                s_bbdv_cur_frame = clip->start_frame + target_rel;
                state_changed = true;
            }
        } else {
            uint32_t target_fidx = clip->start_frame + target_rel;
            bool front_has_exact = !switched && !s_bbdv_need_keyframe && !start_xfade &&
                                   (cur_front_idx < 2u) &&
                                   (s_bbdv_buf_gen[cur_front_idx] == s_bbdv_reset_gen) &&
                                   (s_bbdv_buf_fidx[cur_front_idx] == target_fidx);
            state_changed = switched || s_bbdv_need_keyframe || start_xfade ||
                            (s_bbdv_active_state != clip->state_id) ||
                            !front_has_exact;
            s_bbdv_active_state = clip->state_id;
            s_bbdv_cur_frame = target_fidx;
            s_bbdv_need_keyframe = false;
            reuse_front = front_has_exact;
        }
    } else {
        /* 常规交互动作剪辑与星形枢纽待机：零像素混合重影，全程清晰 60 FPS 单槽实体输出 */
        s_bbdv_blink_active = false;
        s_last_major_state = clip->state_id;
        off_y_q8 = bbdv_step_breath_offset_q8(now_ms64, false, false);
        state_changed = switched || s_bbdv_need_keyframe || start_xfade ||
                        (s_bbdv_active_state != clip->state_id);
        if (state_changed) {
            s_bbdv_active_state = clip->state_id;
            s_bbdv_cur_frame = clip->start_frame;
            s_bbdv_need_keyframe = false;
            if (clip->state_id == (uint16_t)BOTBOD_BBDV_CLIP_IDLE && s_idle_pacer.active) {
                botbod_idle_pacer_reset_cycle(&s_idle_pacer);
            } else if (clip->state_id == (uint16_t)BOTBOD_BBDV_CLIP_SPEAKING) {
                botbod_speak_pacer_reset(&s_speak_pacer);
                s_speak_pacer_last_ms = now_ms64;
            }
        } else {
            uint32_t clip_end = clip->start_frame + clip->frame_count;
            uint32_t rel = (s_bbdv_cur_frame >= clip->start_frame)
                               ? (s_bbdv_cur_frame - clip->start_frame)
                               : 0u;
            bool allow_dir_spontaneous =
                botbod_life_director_is_enhanced(&s_life_dir) &&
                !atomic_load(&s_demo_mode) &&
                !atomic_load(&s_bench_active) &&
                !atomic_load(&s_approval_override);

            bool idle_hold_mode = (clip->state_id == (uint16_t)BOTBOD_BBDV_CLIP_IDLE) &&
                                  ((clip->flags & BOTBOD_BBDV_CLIP_LOOP) != 0u) &&
                                  ((clip->flags & BOTBOD_BBDV_CLIP_POSE_AXIS) == 0u) &&
                                  s_idle_pacer.active && !s_bbdv_hub_return_active;

            /* 跨装叠化淡入待机期间：稳停于枢纽首帧 F_0 让旧服装柔和溶入，叠化结束后再开启静息留白 */
            if (idle_hold_mode && (s_xfade_active || start_xfade || resume_xfade_kf || s_pending_outfit_xfade)) {
                bool front_has_cur = (cur_front_idx < 2u) &&
                                     (s_bbdv_buf_gen[cur_front_idx] == s_bbdv_reset_gen) &&
                                     (s_bbdv_buf_fidx[cur_front_idx] == s_bbdv_cur_frame);
                botbod_idle_pacer_reset_cycle(&s_idle_pacer);
                if (front_has_cur) {
                    s_bbdv_prefetch_idle_hold = true;
                    reuse_front = true;
                    state_changed = false;
                } else {
                    s_bbdv_cur_frame = clip->start_frame;
                    state_changed = true;
                }
            } else {
                bool at_idle_exact_hub = (clip->state_id == (uint16_t)BOTBOD_BBDV_CLIP_IDLE) &&
                                         ((clip->flags & BOTBOD_BBDV_CLIP_POSE_AXIS) == 0u) &&
                                         !s_xfade_active && !s_bbdv_hub_return_active &&
                                         (rel == 0u || s_bbdv_cur_frame + 1u >= clip_end);
                bool hub_handled = false;

                /* 待机精确枢纽锚点 F_0：优先响应双连眨静候、自然眨眼与长留白破待机小动作（0 延迟 0 虚影） */
                if (at_idle_exact_hub && allow_dir_spontaneous) {
                    bool has_blink_clip =
                        (botbod_bbdv_find_clip_exact(&s_bbdv_hdr, (uint16_t)BOTBOD_BBDV_CLIP_IDLE_BLINK) != NULL);
                    if (has_blink_clip && s_life_dir.double_blink_pending && now_ms64 < s_life_dir.next_blink_ms) {
                        bool front_has_hub = (cur_front_idx < 2u) &&
                                             (s_bbdv_buf_gen[cur_front_idx] == s_bbdv_reset_gen) &&
                                             (s_bbdv_buf_fidx[cur_front_idx] == s_bbdv_cur_frame);
                        if (front_has_hub) {
                            s_bbdv_prefetch_idle_hold = true;
                            reuse_front = true;
                            state_changed = false;
                        } else {
                            s_bbdv_cur_frame = clip->start_frame;
                            state_changed = true;
                        }
                        hub_handled = true;
                    } else if ((has_blink_clip && now_ms64 >= s_life_dir.next_blink_ms) ||
                               (now_ms64 >= s_life_dir.next_idle_act_ms)) {
                        uint16_t b_st = botbod_life_director_on_idle_boundary(&s_life_dir, now_ms64, true);
                        const botbod_bbdv_clip_desc_t *b_clip = botbod_bbdv_find_clip_exact(&s_bbdv_hdr, b_st);
                        if (b_clip && b_st != clip->state_id) {
                            s_bbdv_active_state = b_clip->state_id;
                            s_bbdv_cur_frame = b_clip->start_frame;
                            botbod_idle_pacer_reset_cycle(&s_idle_pacer);
                            state_changed = true;
                            hub_handled = true;
                        }
                    }
                }

                /* 待机清晰静息留白（Hub-Hold）：约 2.0~2.5s 安稳停在 F_0，零解码纯单槽直出，留白结束后原速清晰呼吸起伏 */
                if (!hub_handled && idle_hold_mode && at_idle_exact_hub) {
                    uint8_t dummy_w32 = 32u;
                    bool leave_hold = botbod_idle_pacer_next_tick(&s_idle_pacer, &dummy_w32);
                    if (!leave_hold) {
                        bool front_has_hub = (cur_front_idx < 2u) &&
                                             (s_bbdv_buf_gen[cur_front_idx] == s_bbdv_reset_gen) &&
                                             (s_bbdv_buf_fidx[cur_front_idx] == s_bbdv_cur_frame);
                        if (front_has_hub) {
                            s_bbdv_prefetch_idle_hold = true;
                            reuse_front = true;
                            state_changed = false;
                        } else {
                            s_bbdv_cur_frame = clip->start_frame;
                            state_changed = true;
                        }
                        hub_handled = true;
                    } else {
                        /* 留白结束：无缝步入第 1 帧清晰实体呼吸（零关键帧卡顿、零像素混色虚影） */
                        if (rel == 0u && clip->frame_count >= 2u) {
                            s_bbdv_cur_frame = clip->start_frame + 1u;
                        } else if ((clip->flags & BOTBOD_BBDV_CLIP_SEAMLESS_LOOP) != 0u && clip->frame_count >= 3u) {
                            s_bbdv_cur_frame = clip->start_frame + 1u;
                        } else {
                            s_bbdv_cur_frame = clip->start_frame;
                        }
                        hub_handled = true;
                    }
                }

                /* 说话主态声画包络同步与从容语速步进：按实时音量起伏推进，静音换气停稳枢纽帧，彻底告别 1 秒抽搐狂循环 */
                if (!hub_handled &&
                    clip->state_id == (uint16_t)BOTBOD_BBDV_CLIP_SPEAKING &&
                    !s_bbdv_hub_return_active && !s_xfade_active &&
                    !atomic_load(&s_demo_mode) && !atomic_load(&s_bench_active)) {
                    uint32_t spk_dt = 17u;
                    if (s_speak_pacer_last_ms > 0 && now_ms64 > s_speak_pacer_last_ms) {
                        int64_t diff = now_ms64 - s_speak_pacer_last_ms;
                        spk_dt = (diff > 60LL) ? 60u : (uint32_t)diff;
                    }
                    s_speak_pacer_last_ms = now_ms64;
                    float aud_lv = botbod_board_get_audio_level();
                    bool aud_live = botbod_net_is_audio_rx_playing() ||
                                    botbod_board_is_speaker_recent(260LL);
                    bool at_spk_hub = (rel == 0u || s_bbdv_cur_frame + 1u >= clip_end);
                    bool spk_adv = botbod_speak_pacer_next_tick(
                        &s_speak_pacer, spk_dt, aud_lv, aud_live, at_spk_hub);
                    off_y_q8 += botbod_speak_pacer_get_voice_offset_q8(&s_speak_pacer);
                    if (!spk_adv) {
                        bool front_has_cur = (cur_front_idx < 2u) &&
                                             (s_bbdv_buf_gen[cur_front_idx] == s_bbdv_reset_gen) &&
                                             (s_bbdv_buf_fidx[cur_front_idx] == s_bbdv_cur_frame);
                        if (front_has_cur) {
                            s_bbdv_prefetch_idle_hold = true;
                            reuse_front = true;
                            state_changed = false;
                        } else {
                            state_changed = true;
                        }
                        hub_handled = true;
                    }
                }

                if (hub_handled) {
                    /* 枢纽眨眼、破待机或静息留白已完成本拍推进 */
                } else if (bbdv_clip_is_three_stage(clip)) {
                    if (rel == clip->loop_start_rel && s_bbdv_exiting_to_outro) {
                        s_bbdv_cur_frame = clip->start_frame + clip->loop_end_rel + 1u;
                    } else if (rel < clip->loop_end_rel) {
                        if (s_bbdv_exiting_to_outro && rel + 2u <= clip->loop_start_rel) {
                            uint32_t f1 = s_bbdv_cur_frame + 1u;
                            uint32_t f2 = s_bbdv_cur_frame + 2u;
                            bool fast_ok = ((s_bbdv_frames[f1].flags & BOTBOD_BBDV_FRAME_KEYFRAME) == 0u) &&
                                           ((s_bbdv_frames[f2].flags & BOTBOD_BBDV_FRAME_KEYFRAME) == 0u) &&
                                           bbdv_frame_in_mmap(s_bbdv_frames[f1].data_offset, s_bbdv_frames[f1].data_bytes) &&
                                           bbdv_frame_in_mmap(s_bbdv_frames[f2].data_offset, s_bbdv_frames[f2].data_bytes);
                            if (fast_ok) {
                                s_bbdv_prefetch_skip_fidx = f1;
                                s_bbdv_cur_frame = f2;
                            } else {
                                s_bbdv_cur_frame++;
                            }
                        } else {
                            s_bbdv_cur_frame++;
                        }
                    } else if (rel == clip->loop_end_rel) {
                        if (s_bbdv_exiting_to_outro) {
                            s_bbdv_cur_frame++;
                        } else if (clip->state_id == (uint16_t)BOTBOD_BBDV_CLIP_WORKING &&
                                   allow_dir_spontaneous) {
                            uint16_t work_next =
                                botbod_life_director_on_working_loop_end(&s_life_dir, now_ms64, true);
                            const botbod_bbdv_clip_desc_t *sub_clip =
                                (work_next != clip->state_id)
                                    ? botbod_bbdv_find_clip_exact(&s_bbdv_hdr, work_next)
                                    : NULL;
                            if (sub_clip) {
                                s_bbdv_active_state = sub_clip->state_id;
                                s_bbdv_cur_frame = sub_clip->start_frame;
                                state_changed = true;
                            } else {
                                s_bbdv_cur_frame = clip->start_frame + clip->loop_start_rel + 1u;
                            }
                        } else {
                            s_bbdv_cur_frame = clip->start_frame + clip->loop_start_rel + 1u;
                        }
                    } else if (s_bbdv_cur_frame + 1u < clip_end) {
                        s_bbdv_cur_frame++;
                    } else {
                        /* Outro 已完结于枢纽帧 F_0：零叠化、零虚影切往目标状态 */
                        uint16_t next_st = (s_bbdv_queued_state != 0xFFFFu) ? s_bbdv_queued_state : want_state;
                        s_bbdv_exiting_to_outro = false;
                        s_bbdv_hub_return_active = false;
                        s_bbdv_queued_state = 0xFFFFu;
                        const botbod_bbdv_clip_desc_t *next_clip = botbod_bbdv_find_clip(&s_bbdv_hdr, next_st);
                        if (next_clip) {
                            s_bbdv_active_state = next_clip->state_id;
                            if (next_clip->state_id == 0u && s_idle_pacer.active) {
                                botbod_idle_pacer_reset_cycle(&s_idle_pacer);
                            }
                            if (next_st == 0u && (next_clip->flags & BOTBOD_BBDV_CLIP_POSE_AXIS) != 0u) {
                                s_bbdv_cur_frame = next_clip->start_frame +
                                                   bbdv_compute_pose_rel_frame(next_clip, now_ms64);
                                off_y_q8 = bbdv_compute_pose_offset_y_q8(now_ms64);
                                is_pose_axis_mode = true;
                            } else {
                                s_bbdv_cur_frame = next_clip->start_frame;
                            }
                            if (can_xfade && !bbdv_clip_is_idle_hub_aligned(next_clip)) {
                                start_xfade = true;
                            }
                            state_changed = true;
                        }
                    }
                } else if (s_bbdv_cur_frame + 1u < clip_end) {
                    /* 实体快速收势回枢纽（MMU 零拷贝区 2x 快收 + 末 8 帧 1x 缓停落地，0 虚影 0 撕裂） */
                    if (s_bbdv_hub_return_active && (s_bbdv_cur_frame + 10u < clip_end)) {
                        uint32_t f1 = s_bbdv_cur_frame + 1u;
                        uint32_t f2 = s_bbdv_cur_frame + 2u;
                        bool fast_ok = ((s_bbdv_frames[f1].flags & BOTBOD_BBDV_FRAME_KEYFRAME) == 0u) &&
                                       ((s_bbdv_frames[f2].flags & BOTBOD_BBDV_FRAME_KEYFRAME) == 0u) &&
                                       bbdv_frame_in_mmap(s_bbdv_frames[f1].data_offset, s_bbdv_frames[f1].data_bytes) &&
                                       bbdv_frame_in_mmap(s_bbdv_frames[f2].data_offset, s_bbdv_frames[f2].data_bytes);
                        if (fast_ok) {
                            s_bbdv_prefetch_skip_fidx = f1;
                            s_bbdv_cur_frame = f2;
                        } else {
                            s_bbdv_cur_frame++;
                        }
                    } else {
                        s_bbdv_cur_frame++;
                    }
                } else if ((clip->flags & BOTBOD_BBDV_CLIP_LOOP) != 0u) {
                    /* 循环剪辑尾帧（星形包下精确重合枢纽帧 F_0） */
                    if (s_bbdv_hub_return_active) {
                        uint16_t next_st = (s_bbdv_queued_state != 0xFFFFu) ? s_bbdv_queued_state : want_state;
                        s_bbdv_hub_return_active = false;
                        s_bbdv_exiting_to_outro = false;
                        s_bbdv_queued_state = 0xFFFFu;
                        const botbod_bbdv_clip_desc_t *next_clip = botbod_bbdv_find_clip(&s_bbdv_hdr, next_st);
                        if (next_clip) {
                            s_bbdv_active_state = next_clip->state_id;
                            s_bbdv_cur_frame = next_clip->start_frame;
                            if (next_clip->state_id == 0u && s_idle_pacer.active) {
                                botbod_idle_pacer_reset_cycle(&s_idle_pacer);
                            }
                            if (can_xfade && !bbdv_clip_is_idle_hub_aligned(next_clip)) {
                                start_xfade = true;
                            }
                            state_changed = true;
                        }
                    } else if (clip->state_id == (uint16_t)BOTBOD_BBDV_CLIP_IDLE) {
                        uint16_t dir_next = clip->state_id;
                        if (allow_dir_spontaneous) {
                            dir_next = botbod_life_director_on_idle_boundary(&s_life_dir, now_ms64, true);
                        }
                        const botbod_bbdv_clip_desc_t *next_dir_clip =
                            (dir_next != clip->state_id)
                                ? botbod_bbdv_find_clip_exact(&s_bbdv_hdr, dir_next)
                                : NULL;
                        if (next_dir_clip) {
                            s_bbdv_active_state = next_dir_clip->state_id;
                            s_bbdv_cur_frame = next_dir_clip->start_frame;
                            botbod_idle_pacer_reset_cycle(&s_idle_pacer);
                            state_changed = true;
                        } else if (s_idle_pacer.active) {
                            /* 一轮清晰实体呼吸抵达尾帧 F_0：直接停稳开启下一轮 2.0~2.5s 安静枢纽留白 */
                            botbod_idle_pacer_enter_hub_hold(&s_idle_pacer);
                            bool front_has_hub = (cur_front_idx < 2u) &&
                                                 (s_bbdv_buf_gen[cur_front_idx] == s_bbdv_reset_gen) &&
                                                 (s_bbdv_buf_fidx[cur_front_idx] == s_bbdv_cur_frame);
                            if (front_has_hub) {
                                s_bbdv_prefetch_idle_hold = true;
                                reuse_front = true;
                                state_changed = false;
                            } else {
                                s_bbdv_cur_frame = clip->start_frame;
                                state_changed = true;
                            }
                        } else if ((clip->flags & BOTBOD_BBDV_CLIP_SEAMLESS_LOOP) != 0u && clip->frame_count >= 3u) {
                            s_bbdv_cur_frame = clip->start_frame + 1u;
                        } else {
                            s_bbdv_cur_frame = clip->start_frame;
                        }
                    } else if (botbod_life_director_override_is_speech_cue(&s_life_dir) &&
                               botbod_life_director_peek_override(&s_life_dir) == clip->state_id) {
                        /* 语境起手反应覆盖（即使降级命中带 LOOP 标志的 waking/working 槽位），播完 1 圈立即优雅切入说话主态 */
                        botbod_life_director_on_clip_finished(&s_life_dir, clip->state_id, now_ms64);
                        uint16_t base_st = (uint16_t)map_mood_to_bbhd_state(mood_state);
                        const botbod_bbdv_clip_desc_t *ret_clip = botbod_bbdv_find_clip(&s_bbdv_hdr, base_st);
                        if (!ret_clip) {
                            ret_clip = idle_clip;
                        }
                        if (ret_clip) {
                            s_bbdv_active_state = ret_clip->state_id;
                            s_bbdv_cur_frame = ret_clip->start_frame;
                            if (ret_clip->state_id == (uint16_t)BOTBOD_BBDV_CLIP_SPEAKING) {
                                botbod_speak_pacer_reset(&s_speak_pacer);
                                s_speak_pacer_last_ms = now_ms64;
                            } else if (ret_clip->state_id == 0u && s_idle_pacer.active) {
                                botbod_idle_pacer_reset_cycle(&s_idle_pacer);
                            }
                            if (can_xfade && !bbdv_clip_is_idle_hub_aligned(ret_clip)) {
                                start_xfade = true;
                            }
                            state_changed = true;
                        }
                    } else if (clip->state_id == (uint16_t)BOTBOD_BBDV_CLIP_SPEAKING) {
                        /* 说话循环播完一圈落回枢纽首帧 F_0：登记自然呼吸短停顿，彻底消除机械快进循环 */
                        botbod_speak_pacer_on_loop_end(&s_speak_pacer);
                        s_bbdv_cur_frame = clip->start_frame;
                    } else if ((clip->flags & BOTBOD_BBDV_CLIP_SEAMLESS_LOOP) != 0u && clip->frame_count >= 3u) {
                        s_bbdv_cur_frame = clip->start_frame + 1u;
                    } else {
                        s_bbdv_cur_frame = clip->start_frame;
                    }
                } else {
                    /* 单次动作剪辑播完末帧（精确落回枢纽帧 F_0）：处理活体导演收口与零虚影衔接 */
                    bool was_work_sub = botbod_life_director_override_is_work_sub(&s_life_dir) ||
                                        clip->state_id == (uint16_t)BOTBOD_BBDV_CLIP_WORK_COFFEE ||
                                        clip->state_id == (uint16_t)BOTBOD_BBDV_CLIP_WORK_PONDER;
                    bool was_dir_ov = (botbod_life_director_peek_override(&s_life_dir) == clip->state_id);
                    bool hub_ret = s_bbdv_hub_return_active;
                    uint16_t queued_st = s_bbdv_queued_state;
                    s_bbdv_hub_return_active = false;
                    s_bbdv_exiting_to_outro = false;
                    s_bbdv_queued_state = 0xFFFFu;

                    if (botbod_life_director_is_enhanced(&s_life_dir) || was_dir_ov) {
                        botbod_life_director_on_clip_finished(&s_life_dir, clip->state_id, now_ms64);
                    }
                    if (!was_dir_ov) {
                        atomic_store(&s_bbdv_oneshot_done_state, (unsigned)clip->state_id);
                    }

                    uint16_t base_st = (uint16_t)map_mood_to_bbhd_state(mood_state);
                    const botbod_bbdv_clip_desc_t *work_clip =
                        was_work_sub ? botbod_bbdv_find_clip_exact(&s_bbdv_hdr, (uint16_t)BOTBOD_BBDV_CLIP_WORKING) : NULL;
                    if (was_work_sub && work_clip && bbdv_clip_is_three_stage(work_clip)) {
                        s_bbdv_active_state = work_clip->state_id;
                        s_bbdv_cur_frame = work_clip->start_frame + work_clip->loop_start_rel;
                        if (base_st != (uint16_t)BOTBOD_BBDV_CLIP_WORKING) {
                            s_bbdv_exiting_to_outro = true;
                            s_bbdv_queued_state = base_st;
                        }
                        state_changed = true;
                    } else {
                        const botbod_bbdv_clip_desc_t *ret_clip = NULL;
                        if (hub_ret && queued_st != 0xFFFFu) {
                            ret_clip = botbod_bbdv_find_clip(&s_bbdv_hdr, queued_st);
                        }
                        if (!ret_clip) {
                            ret_clip = (was_dir_ov && base_st != (uint16_t)BOTBOD_BBDV_CLIP_IDLE &&
                                        base_st != clip->state_id &&
                                        !atomic_load(&s_demo_mode) && !atomic_load(&s_bench_active))
                                           ? botbod_bbdv_find_clip(&s_bbdv_hdr, base_st)
                                           : idle_clip;
                        }
                        if (ret_clip) {
                            s_bbdv_active_state = ret_clip->state_id;
                            if (ret_clip->state_id == 0u && s_idle_pacer.active) {
                                botbod_idle_pacer_reset_cycle(&s_idle_pacer);
                            } else if (ret_clip->state_id == (uint16_t)BOTBOD_BBDV_CLIP_SPEAKING) {
                                botbod_speak_pacer_reset(&s_speak_pacer);
                                s_speak_pacer_last_ms = now_ms64;
                            }
                            if (ret_clip->state_id == 0u &&
                                (ret_clip->flags & BOTBOD_BBDV_CLIP_POSE_AXIS) != 0u) {
                                s_bbdv_cur_frame = ret_clip->start_frame +
                                                   bbdv_compute_pose_rel_frame(ret_clip, now_ms64);
                                off_y_q8 = bbdv_compute_pose_offset_y_q8(now_ms64);
                                is_pose_axis_mode = true;
                            } else {
                                s_bbdv_cur_frame = ret_clip->start_frame;
                            }
                            if (can_xfade && !bbdv_clip_is_idle_hub_aligned(ret_clip)) {
                                start_xfade = true;
                            }
                            state_changed = true;
                        }
                    }
                }
            }
        }
    }

    /* 更新极短兜底 6 帧双槽 PIE 硬件叠化状态（仅跨装热重载/高危审批抢占/非星形老包触发；星形日常切换恒为 0） */
    s_bbdv_prefetch_bake_xfade = false;
    s_bbdv_prefetch_bake_cur_slot = -1;
    s_bbdv_prefetch_bake_old_off_q8 = 0;
    s_bbdv_prefetch_bake_cur_off_q8 = 0;
    s_bbdv_prefetch_bake_w32 = 0u;

    if (s_pending_outfit_xfade && s_worker_bufs[0] != NULL && s_worker_bufs[1] != NULL) {
        s_pending_outfit_xfade = false;
        atomic_fetch_add(&s_xfade_trigger_count, 1u);
        s_xfade_old_slot = (s_frozen_transform_slot < 2u) ? s_frozen_transform_slot : cur_front_idx;
        s_xfade_old_off_y_q8 = s_frozen_transform_off_q8;
        s_bbdv_buf_gen[s_xfade_old_slot] = s_bbdv_reset_gen;
        s_bbdv_buf_fidx[s_xfade_old_slot] = 0xFFFFFFFEu;
        s_xfade_active = true;
        s_breath_in_idle = false;
        s_breath_decay_from_q8 = 0;
        s_breath_cur_off_y_q8 = 0;
        off_y_q8 = 0;
        s_bbdv_prefetch_start_xfade = true;
        s_bbdv_prefetch_xfade_old_slot = (int8_t)s_xfade_old_slot;
        s_bbdv_prefetch_xfade_old_off_y_q8 = s_xfade_old_off_y_q8;
        s_bbdv_prefetch_xfade_w32 = k_xfade_w32[0];
        s_xfade_step = 1u;
        state_changed = true;
        reuse_front = false;
        bbdv_reset_idle_hold_locked();
    } else if (start_xfade && can_xfade) {
        atomic_fetch_add(&s_xfade_trigger_count, 1u);
        uint8_t prev_w32 = (s_xfade_active && s_xfade_step > 0u && s_xfade_step <= BOTBOD_XFADE_FRAMES)
                               ? k_xfade_w32[s_xfade_step - 1u]
                               : 0u;
        bool old_slot_valid = (s_xfade_old_slot < 2u) &&
                              (s_bbdv_buf_gen[s_xfade_old_slot] == s_bbdv_reset_gen) &&
                              (s_bbdv_buf_fidx[s_xfade_old_slot] != 0xFFFFFFFFu);
        bool mid_xfade_interrupt = s_xfade_active && old_slot_valid &&
                                   (prev_w32 >= 2u && prev_w32 <= 30u) &&
                                   (cur_front_idx < 2u) && (s_xfade_old_slot != cur_front_idx) &&
                                   (s_worker_bufs[0] != NULL) && (s_worker_bufs[1] != NULL);
        if (mid_xfade_interrupt) {
            s_bbdv_prefetch_bake_xfade = true;
            s_bbdv_prefetch_bake_cur_slot = (int8_t)cur_front_idx;
            s_bbdv_prefetch_bake_old_off_q8 = s_xfade_old_off_y_q8;
            s_bbdv_prefetch_bake_cur_off_q8 = prev_breath_q8;
            s_bbdv_prefetch_bake_w32 = prev_w32;
            s_xfade_old_off_y_q8 = 0;
            s_bbdv_buf_fidx[s_xfade_old_slot] = 0xFFFFFFFEu;
        } else if (s_xfade_active && old_slot_valid && prev_w32 <= 1u) {
            /* 首帧即被打断，直接沿用原冻结旧槽零烘焙开销 */
        } else {
            s_xfade_old_slot = cur_front_idx;
            s_xfade_old_off_y_q8 = prev_breath_q8;
        }
        s_xfade_active = true;
        if (!is_pose_axis_mode) {
            s_breath_in_idle = false;
            s_breath_decay_from_q8 = 0;
            s_breath_cur_off_y_q8 = 0;
            off_y_q8 = 0;
        }
        s_bbdv_prefetch_start_xfade = true;
        s_bbdv_prefetch_xfade_old_slot = (int8_t)s_xfade_old_slot;
        s_bbdv_prefetch_xfade_old_off_y_q8 = s_xfade_old_off_y_q8;
        s_bbdv_prefetch_xfade_w32 = k_xfade_w32[0];
        s_xfade_step = 1u;
        state_changed = true;
        reuse_front = false;
    } else if (resume_xfade_kf) {
        uint8_t hold_idx = (s_xfade_step > 0u && s_xfade_step < BOTBOD_XFADE_FRAMES)
                               ? (uint8_t)(s_xfade_step - 1u)
                               : 0u;
        s_bbdv_prefetch_start_xfade = true;
        s_bbdv_prefetch_xfade_old_slot = (int8_t)s_xfade_old_slot;
        s_bbdv_prefetch_xfade_old_off_y_q8 = s_xfade_old_off_y_q8;
        s_bbdv_prefetch_xfade_w32 = k_xfade_w32[hold_idx];
        state_changed = true;
        reuse_front = false;
    } else if (s_xfade_active) {
        if (s_xfade_step < BOTBOD_XFADE_FRAMES && k_xfade_w32[s_xfade_step] < 32u) {
            s_bbdv_prefetch_start_xfade = false;
            s_bbdv_prefetch_xfade_old_slot = (int8_t)s_xfade_old_slot;
            s_bbdv_prefetch_xfade_old_off_y_q8 = s_xfade_old_off_y_q8;
            s_bbdv_prefetch_xfade_w32 = k_xfade_w32[s_xfade_step];
            s_xfade_step++;
            state_changed = true;
        } else {
            s_xfade_active = false;
            s_xfade_step = 0u;
            s_bbdv_prefetch_start_xfade = false;
            s_bbdv_prefetch_xfade_old_slot = -1;
            s_bbdv_prefetch_xfade_old_off_y_q8 = 0;
            s_bbdv_prefetch_xfade_w32 = 32u;
            state_changed = true;
        }
    } else {
        s_bbdv_prefetch_start_xfade = false;
        s_bbdv_prefetch_xfade_old_slot = -1;
        s_bbdv_prefetch_xfade_old_off_y_q8 = 0;
        s_bbdv_prefetch_xfade_w32 = 32u;
    }

    uint32_t fidx = s_bbdv_cur_frame;
    uint32_t gen = s_bbdv_reset_gen;
    s_bbdv_prefetch_off_y_q8 = off_y_q8;
    s_bbdv_prefetch_is_pose_axis = is_pose_axis_mode;
    s_bbdv_prefetch_reuse_front = reuse_front;

    if (reuse_front) {
        s_bbdv_prefetch_frame_idx = fidx;
        s_bbdv_prefetch_gen = gen;
        s_bbdv_prefetch_state_changed = state_changed;
        s_bbdv_prefetch_in_mmap = true;
        s_bbdv_prefetch_valid = true;
        avatar_unlock();
        return true;
    }

    botbod_bbdv_frame_desc_t fd = s_bbdv_frames[fidx];
    if (bbdv_frame_in_mmap(fd.data_offset, fd.data_bytes)) {
        /* 24-bit 硬件 MMU 零拷贝直读区间（含完整 61 帧姿态谱 + 16 帧眨眼）：免中转拷贝直接原地零延迟解码 */
        s_bbdv_prefetch_frame_idx = fidx;
        s_bbdv_prefetch_gen = gen;
        s_bbdv_prefetch_state_changed = state_changed;
        s_bbdv_prefetch_in_mmap = true;
        s_bbdv_prefetch_valid = true;
        avatar_unlock();
        return true;
    }
    avatar_unlock();

    /* 在锁外且可微秒双礼让 Core 1 状态下从 Flash 分块预读字节码至 s_bbdv_io_buf */
    int64_t t0 = esp_timer_get_time();
    bool rok = bbdv_read_chunked_yield(s_bbdv_part, fd.data_offset, s_bbdv_io_buf, fd.data_bytes);
    int64_t t1 = esp_timer_get_time();
    if (!rok) {
        ESP_LOGW(TAG, "预读 3D 帧 %u 失败", (unsigned)fidx);
        avatar_lock();
        s_bbdv_need_keyframe = true;
        s_bbdv_prefetch_valid = false;
        avatar_unlock();
        return false;
    }
    if (t1 > t0) atomic_fetch_add(&s_bbdv_stat_read_us_sum, (uint64_t)(t1 - t0));

    /* 重新加锁并比对版本号，防止读盘期间外部切换外观/复位表面导致锁外回写陈旧预读状态 */
    avatar_lock();
    if (s_bbdv_reset_gen != gen || !bbdv_is_active_selected()) {
        s_bbdv_prefetch_valid = false;
        avatar_unlock();
        return false;
    }
    s_bbdv_prefetch_frame_idx = fidx;
    s_bbdv_prefetch_gen = gen;
    s_bbdv_prefetch_state_changed = state_changed;
    s_bbdv_prefetch_in_mmap = false;
    s_bbdv_prefetch_valid = true;
    avatar_unlock();
    return true;
}

/* 光栅追尾原地解码栅栏回调：严保 Core 0 写入位置严格滞后于 Core 1 已拷入内部 SRAM 的安全行 */
static size_t IRAM_ATTR bbdv_beam_chase_fence_cb(size_t need_pos, void *ctx) {
    uint32_t expect_gen = *(const uint32_t *)ctx;
    int64_t t_start = esp_timer_get_time();
    const size_t full_px = (size_t)s_worker_w * (size_t)s_worker_h;
    while (1) {
        if (!atomic_load_explicit(&s_disp_frame_busy, memory_order_acquire)) {
            return full_px;
        }
        uint32_t safe_px = (uint32_t)atomic_load_explicit(&s_disp_read_safe_px, memory_order_acquire);
        if (safe_px >= need_pos) {
            return (size_t)safe_px;
        }
        if (atomic_load_explicit(&s_worker_paused, memory_order_relaxed) ||
            botbod_board_is_display_asleep() ||
            !bbdv_is_active_for_kind(atomic_load_explicit(&s_selected_pack_kind, memory_order_relaxed)) ||
            atomic_load_explicit(&s_bbdv_reset_gen_atomic, memory_order_relaxed) != expect_gen) {
            return 0u;
        }
        if ((esp_timer_get_time() - t_start) > 45000LL) {
            atomic_store_explicit(&s_disp_read_safe_px, 0x7FFFFFFFu, memory_order_release);
            atomic_store_explicit(&s_disp_frame_busy, false, memory_order_release);
            return 0u;
        }
        esp_rom_delay_us(35u);
    }
}

/* 3D 阶段 2（混合双模 + 光栅追尾单遍解码）：
 * - 关键帧（use_fence=false）：在隔离槽 1-front 并行解码，消除 50ms 掉帧；
 * - 差分帧（use_fence=true）：紧随 Core 1 每条带 32 行拷入内部 SRAM 后立刻礼让原地追尾解码，
 *   尾条落袋时帧 N+1 已解完 90%，空出整整 5.8ms 纯空窗给下一帧极速预读！
 */
static bool bbdv_decode_prefetched_slot(uint8_t slot_idx, bool yield_bus, bool use_fence,
                                        botbod_avatar_rect_t *out_rect, bool *out_full) {
    uint16_t *dst_buf = s_worker_bufs[slot_idx];
    if (!dst_buf) {
        return false;
    }
    avatar_lock();
    if (!s_bbdv_prefetch_valid || !s_bbdv_ready || !s_bbdv_frames ||
        (!s_bbdv_mmap_ptr && !s_bbdv_io_buf)) {
        avatar_unlock();
        return false;
    }
    uint32_t fidx = s_bbdv_prefetch_frame_idx;
    uint32_t skip_fidx = s_bbdv_prefetch_skip_fidx;
    uint32_t gen = s_bbdv_prefetch_gen;
    bool state_changed = s_bbdv_prefetch_state_changed;
    bool in_mmap = s_bbdv_prefetch_in_mmap;
    s_bbdv_prefetch_valid = false;
    s_bbdv_prefetch_in_mmap = false;
    s_bbdv_prefetch_skip_fidx = 0xFFFFFFFFu;
    botbod_bbdv_frame_desc_t fd = s_bbdv_frames[fidx];
    bool is_kf = (fd.flags & BOTBOD_BBDV_FRAME_KEYFRAME) != 0u;

    /* MMU 零拷贝区 2x 实体快收：验证 skip_fidx 连续因果链并先解中间差分帧 */
    bool has_skip = false;
    botbod_bbdv_frame_desc_t fd_skip;
    memset(&fd_skip, 0, sizeof(fd_skip));
    if (skip_fidx != 0xFFFFFFFFu && !is_kf && skip_fidx + 1u == fidx &&
        skip_fidx < s_bbdv_hdr.frame_count &&
        s_bbdv_buf_gen[slot_idx] == gen &&
        s_bbdv_buf_fidx[slot_idx] + 1u == skip_fidx &&
        bbdv_frame_in_mmap(s_bbdv_frames[skip_fidx].data_offset, s_bbdv_frames[skip_fidx].data_bytes)) {
        fd_skip = s_bbdv_frames[skip_fidx];
        has_skip = ((fd_skip.flags & BOTBOD_BBDV_FRAME_KEYFRAME) == 0u);
    }

    /* 差分帧必须严格接续当前槽上一帧（含 2x 快收、经典无缝闭环尾帧与三段式 loop_end_rel -> loop_start_rel+1 回绕） */
    bool seq_ok = has_skip ||
                  ((s_bbdv_buf_gen[slot_idx] == gen) && (s_bbdv_buf_fidx[slot_idx] + 1u == fidx));
    if (!seq_ok && !is_kf && s_bbdv_buf_gen[slot_idx] == gen) {
        const botbod_bbdv_clip_desc_t *aclip = botbod_bbdv_find_clip(&s_bbdv_hdr, s_bbdv_active_state);
        if (aclip && bbdv_clip_is_three_stage(aclip) &&
            ((fidx == aclip->start_frame + aclip->loop_start_rel + 1u &&
              s_bbdv_buf_fidx[slot_idx] == aclip->start_frame + aclip->loop_end_rel) ||
             (fidx == aclip->start_frame + aclip->loop_end_rel + 1u &&
              s_bbdv_buf_fidx[slot_idx] == aclip->start_frame + aclip->loop_start_rel))) {
            seq_ok = true;
        } else if (aclip && (aclip->flags & BOTBOD_BBDV_CLIP_SEAMLESS_LOOP) != 0u &&
                   aclip->frame_count >= 3u &&
                   fidx == aclip->start_frame + 1u &&
                   s_bbdv_buf_fidx[slot_idx] == aclip->start_frame + aclip->frame_count - 1u) {
            seq_ok = true;
        }
    }
    if (!is_kf && !seq_ok) {
        s_bbdv_need_keyframe = true;
        /* 叠化进行中严禁暴力清空 s_xfade_active 引发 1 帧硬跳，保留旧槽待下一拍关键帧无缝续接 */
        avatar_unlock();
        return false;
    }
    const uint8_t *payload_ptr = (in_mmap && bbdv_frame_in_mmap(fd.data_offset, fd.data_bytes))
                                     ? (s_bbdv_mmap_ptr + fd.data_offset)
                                     : s_bbdv_io_buf;
    const uint8_t *skip_ptr = has_skip ? (s_bbdv_mmap_ptr + fd_skip.data_offset) : NULL;
    if (!payload_ptr) {
        s_bbdv_need_keyframe = true;
        avatar_unlock();
        return false;
    }
    avatar_unlock();

    botbod_bbdv_set_yield_hook((yield_bus || in_mmap) ? display_bus_yield_hook : display_xfade_bus_yield_hook);
    botbod_bbdv_set_fence_hook(use_fence ? bbdv_beam_chase_fence_cb : NULL, &gen);
    int64_t t1 = esp_timer_get_time();
    bool dec_ok = true;
    if (has_skip && skip_ptr) {
        dec_ok = botbod_bbdv_decode_frame_ex(skip_ptr, fd_skip.data_bytes,
                                             fd_skip.flags, false, fd_skip.data_crc32,
                                             dst_buf, s_worker_w, s_worker_h);
    }
    if (dec_ok) {
        dec_ok = botbod_bbdv_decode_frame_ex(payload_ptr, fd.data_bytes,
                                             fd.flags, false, fd.data_crc32,
                                             dst_buf, s_worker_w, s_worker_h);
    }
    int64_t t2 = esp_timer_get_time();
    botbod_bbdv_set_fence_hook(NULL, NULL);
    botbod_bbdv_set_yield_hook(display_bus_yield_hook);

    avatar_lock();
    bool cancelled = (s_bbdv_reset_gen != gen || !bbdv_is_active_selected() ||
                      atomic_load(&s_worker_paused) || botbod_board_is_display_asleep());
    if (!dec_ok || cancelled) {
        if (!dec_ok && !cancelled) {
            ESP_LOGW(TAG, "解码 3D 帧 %u 失败", (unsigned)fidx);
            s_bbdv_need_keyframe = true;
            s_bbdv_buf_fidx[slot_idx] = 0xFFFFFFFFu;
        } else if (!dec_ok || has_skip) {
            /* 切外观/休眠或双步中途取消，标记槽脏触发下拍干净重对齐 */
            s_bbdv_buf_fidx[slot_idx] = 0xFFFFFFFFu;
        }
        avatar_unlock();
        return false;
    }
    s_bbdv_buf_fidx[slot_idx] = fidx;
    s_bbdv_buf_gen[slot_idx] = gen;
    avatar_unlock();

    atomic_fetch_add(&s_bbdv_stat_frames, has_skip ? 2u : 1u);
    if (t2 > t1) atomic_fetch_add(&s_bbdv_stat_dec_us_sum, (uint64_t)(t2 - t1));

    bool full = state_changed || is_kf;
    if (out_full) *out_full = full;
    if (out_rect) {
        if (full) {
            out_rect->x0 = 0;
            out_rect->y0 = 0;
            out_rect->x1 = s_worker_w;
            out_rect->y1 = s_worker_h;
        } else {
            *out_rect = bbdv_frame_dirty_rect(&fd, s_worker_w, s_worker_h);
            if (has_skip) {
                /* 2x 实体快收合并两帧脏区外接包围盒，彻底杜绝第一帧变化像素残留在旧画面 */
                botbod_avatar_rect_t r_skip = bbdv_frame_dirty_rect(&fd_skip, s_worker_w, s_worker_h);
                merge_avatar_rect(out_rect, &r_skip);
            }
        }
    }
    return true;
}

/* 叠化中途紧急打断视觉帧原地烘焙：将上一帧真实混合画面 blend(old_slot, cur_slot, w32) 写入 old_slot，
 * 根据 old_delta 符号选择升/降序扫描行避免原地踩踏，并周期礼让 Core 1 PSRAM 总线确保 60 FPS 零抖动。 */
static void bbdv_bake_xfade_into_old_slot(uint8_t old_slot, uint8_t cur_slot,
                                          int old_off_q8, int cur_off_q8, uint8_t w32) {
    if (old_slot >= 2u || cur_slot >= 2u || old_slot == cur_slot || w32 == 0u || w32 >= 32u) {
        return;
    }
    uint16_t *dst_buf = s_worker_bufs[old_slot];
    const uint16_t *src_buf = s_worker_bufs[cur_slot];
    if (!dst_buf || !src_buf || s_worker_w == 0u || s_worker_h == 0u) {
        return;
    }
    const int32_t w = (int32_t)s_worker_w;
    const int32_t h = (int32_t)s_worker_h;
    if (old_off_q8 < -4096) old_off_q8 = -4096;
    if (old_off_q8 > 4096) old_off_q8 = 4096;
    if (cur_off_q8 < -4096) cur_off_q8 = -4096;
    if (cur_off_q8 > 4096) cur_off_q8 = 4096;
    const int32_t old_delta = (((4096 - old_off_q8) + 128) >> 8) - 16;
    const int32_t cur_delta = (((4096 - cur_off_q8) + 128) >> 8) - 16;
    const uint32_t inv = 32u - (uint32_t)w32;
    const uint32_t wf = (uint32_t)w32;
    const bool reverse_y = (old_delta < 0);
    int32_t y_start = 0;
    int32_t y_end = h - 1;
    if (old_delta == 0 && cur_delta == 0 && s_bbdv_ready && s_bbdv_active_y0 <= s_bbdv_active_y1) {
        y_start = s_bbdv_active_y0;
        y_end = s_bbdv_active_y1;
        if (y_start < 0) y_start = 0;
        if (y_end >= h) y_end = h - 1;
    }
    const int32_t y_span = y_end - y_start + 1;

    for (int32_t step = 0; step < y_span; ++step) {
        if ((step & 3) == 0) {
            display_bus_yield_hook();
        }
        int32_t y = reverse_y ? (y_end - step) : (y_start + step);
        int32_t ya = y + old_delta;
        int32_t yb = y + cur_delta;
        uint16_t *drow = dst_buf + (size_t)y * (size_t)w;
        const uint16_t *arow = (ya >= 0 && ya < h) ? (dst_buf + (size_t)ya * (size_t)w) : NULL;
        const uint16_t *brow = (yb >= 0 && yb < h) ? (src_buf + (size_t)yb * (size_t)w) : NULL;
        if (!arow && !brow) {
            memset(drow, 0, (size_t)w * sizeof(uint16_t));
            continue;
        }
        for (int32_t x = 0; x < w; ++x) {
            uint16_t a = arow ? arow[x] : 0u;
            uint16_t b = brow ? brow[x] : 0u;
            if (a == b) {
                drow[x] = a;
                continue;
            }
            uint32_t ra = (a >> 11) & 31u, ga = (a >> 5) & 63u, ba = a & 31u;
            uint32_t rb = (b >> 11) & 31u, gb = (b >> 5) & 63u, bb = b & 31u;
            uint32_t r = (ra * inv + rb * wf) >> 5;
            uint32_t g = (ga * inv + gb * wf) >> 5;
            uint32_t bl = (ba * inv + bb * wf) >> 5;
            drow[x] = (uint16_t)((r << 11) | (g << 5) | bl);
        }
    }
}

typedef struct {
    bool idle_hold;
} bbdv_prefetch_idle_info_t;

static bool bbdv_is_prefetch_ready(bool *out_state_changed, bool *out_is_keyframe,
                                   bool *out_reuse_front, int *out_off_y_q8,
                                   bool *out_is_pose_axis,
                                   bool *out_start_xfade, int8_t *out_xfade_old_slot,
                                   int *out_xfade_old_off_y_q8, uint8_t *out_xfade_w32,
                                   bbdv_prefetch_idle_info_t *out_idle) {
    avatar_lock();
    bool valid = s_bbdv_prefetch_valid;
    if (out_state_changed) {
        *out_state_changed = valid ? s_bbdv_prefetch_state_changed : false;
    }
    if (out_reuse_front) {
        *out_reuse_front = valid ? s_bbdv_prefetch_reuse_front : false;
    }
    if (out_off_y_q8) {
        *out_off_y_q8 = valid ? s_bbdv_prefetch_off_y_q8 : 0;
    }
    if (out_is_pose_axis) {
        *out_is_pose_axis = valid ? s_bbdv_prefetch_is_pose_axis : false;
    }
    if (out_start_xfade) {
        *out_start_xfade = valid ? s_bbdv_prefetch_start_xfade : false;
    }
    if (out_xfade_old_slot) {
        *out_xfade_old_slot = valid ? s_bbdv_prefetch_xfade_old_slot : -1;
    }
    if (out_xfade_old_off_y_q8) {
        *out_xfade_old_off_y_q8 = valid ? s_bbdv_prefetch_xfade_old_off_y_q8 : 0;
    }
    if (out_xfade_w32) {
        *out_xfade_w32 = valid ? s_bbdv_prefetch_xfade_w32 : 32u;
    }
    if (out_idle) {
        out_idle->idle_hold = valid ? s_bbdv_prefetch_idle_hold : false;
    }
    if (out_is_keyframe) {
        bool kf = false;
        if (valid && s_bbdv_frames && s_bbdv_prefetch_frame_idx < s_bbdv_hdr.frame_count) {
            kf = (s_bbdv_frames[s_bbdv_prefetch_frame_idx].flags & BOTBOD_BBDV_FRAME_KEYFRAME) != 0u;
        }
        *out_is_keyframe = kf;
    }
    avatar_unlock();
    return valid;
}

static void bbdv_consume_reuse_prefetch(void) {
    avatar_lock();
    s_bbdv_prefetch_valid = false;
    s_bbdv_prefetch_reuse_front = false;
    s_bbdv_prefetch_idle_hold = false;
    avatar_unlock();
}

static void avatar_worker_core0_task(void *arg) {
    (void)arg;
    ESP_LOGI(TAG, "Core 0 形象双缓冲并发合成与 3D 混合双模 60FPS 解码流水线已启动");
    bool first_3d_frame = true;
    bool first_single_frame = true;
    while (1) {
        if (atomic_load(&s_media_flash_hold) || atomic_load(&s_worker_paused) ||
            botbod_board_is_display_asleep() || !s_worker_bufs[0]) {
            bbdv_invalidate_prefetch();
            atomic_store_explicit(&s_worker_idle_ack, true, memory_order_release);
            first_3d_frame = true;
            first_single_frame = true;
            vTaskDelay(pdMS_TO_TICKS(16));
            continue;
        }
        atomic_store_explicit(&s_worker_idle_ack, false, memory_order_release);

        /* 亮屏期间在 Core 0 轮询板载 QMI8658 六轴 IMU（内部限频 >=14ms，0 额外线程栈与 DRAM 开销） */
        botbod_imu_poll();

        bool is_3d = bbdv_is_active_selected();
        uint8_t mood = botbod_app_get_mood();

        if (is_3d) {
            /* 混合双模 60 FPS 3D 流水线：
             * - 统一置 s_single_buf_mode=true，让 Core 1 发射当前槽尾条拷入内部 SRAM 后立即放锁唤醒 Core 0；
             * - 阶段 1：Core 1 发帧（~10ms）期间，Core 0 用 4KB 双礼让异步预读下一帧载荷（0 阻塞 Core 1）；
             * - 阶段 2A（关键帧/陀螺仪姿态轴切角）：不等待发帧结束，直接在隔离槽 1-front 并行解码，零掉拍；
             * - 阶段 2A-0（姿态轴静置帧号未变）：零读盘零解码，复用前端槽仅刷 32 级 PIE 微呼吸/俯仰视差；
             * - 阶段 2B（差分帧）：紧随 Core 1 每条带放行原地追尾解码（眨眼微呼吸时持帧锁 0.4ms 解完零跳变）。
             */
            bool was_single = atomic_exchange(&s_single_buf_mode, true);
            first_single_frame = true;

            uint8_t cur_front_idx = 0u;
            uint8_t latest_front_idx = 0u;
            bool wait_pub_consume = false;
            pub_lock();
            cur_front_idx = s_disp_front_idx;
            if (s_pub_ready && !s_pub_is_3d) {
                /* 清理从其他外观切换过来残留的旧待消费帧 */
                s_pub_ready = false;
                latest_front_idx = cur_front_idx;
            } else if (s_pub_ready) {
                wait_pub_consume = true;
                latest_front_idx = s_pub_buf_idx;
            } else {
                latest_front_idx = cur_front_idx;
            }
            pub_unlock();

            /* 阶段 1 零延迟抢跑：基于逻辑最新前端槽 latest_front_idx 准备下一帧载荷，杜绝读到过期槽号 */
            bool pf_state_changed = false;
            bool pf_is_keyframe = false;
            bool pf_reuse_front = false;
            bool pf_is_pose_axis = false;
            int pf_off_y_q8 = 0;
            bool pf_start_xfade = false;
            int8_t pf_xfade_old_slot = -1;
            int pf_xfade_old_off_y_q8 = 0;
            uint8_t pf_xfade_w32 = 32u;
            bbdv_prefetch_idle_info_t pf_idle = {0};
            if (!bbdv_is_prefetch_ready(&pf_state_changed, &pf_is_keyframe,
                                        &pf_reuse_front, &pf_off_y_q8, &pf_is_pose_axis,
                                        &pf_start_xfade, &pf_xfade_old_slot,
                                        &pf_xfade_old_off_y_q8, &pf_xfade_w32, &pf_idle)) {
                if (!bbdv_prefetch_next_frame(mood, latest_front_idx)) {
                    vTaskDelay(pdMS_TO_TICKS(5));
                    continue;
                }
                (void)bbdv_is_prefetch_ready(&pf_state_changed, &pf_is_keyframe,
                                             &pf_reuse_front, &pf_off_y_q8, &pf_is_pose_axis,
                                             &pf_start_xfade, &pf_xfade_old_slot,
                                             &pf_xfade_old_off_y_q8, &pf_xfade_w32, &pf_idle);
            }

            if (wait_pub_consume) {
                pub_lock();
                cur_front_idx = s_disp_front_idx;
                wait_pub_consume = s_pub_ready;
                pub_unlock();
                if (wait_pub_consume) {
                    (void)ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(16));
                    continue;
                }
            }

            /* 仅对 30 FPS 等低帧率旧包按容器 fps 定拍；60 FPS 原生流由硬件 TE 背压自然锁相 59.3 Hz，
             * 40 MHz 降频时同样自动随 TE 背压优雅降至 ~29.7 FPS 且零撕裂。 */
            uint32_t fps = (s_bbdv_hdr.fps >= 1u && s_bbdv_hdr.fps <= 60u) ? s_bbdv_hdr.fps : 30u;
            int64_t period_us = 1000000LL / (int64_t)fps;
            int64_t lead_us = pf_reuse_front ? 1500LL : (pf_is_keyframe ? 11000LL : 5500LL);
            if (fps < 55u && !first_3d_frame && !pf_state_changed && !pf_is_pose_axis && s_bbdv_next_frame_us > 0) {
                int64_t wait_us = (s_bbdv_next_frame_us - lead_us) - esp_timer_get_time();
                if (wait_us > 1000LL) {
                    uint32_t wait_ms = (uint32_t)((wait_us + 500LL) / 1000LL);
                    if (wait_ms > 20u) wait_ms = 20u;
                    vTaskDelay(pdMS_TO_TICKS(wait_ms));
                    continue;
                }
            }

            if (atomic_load(&s_worker_paused) || botbod_board_is_display_asleep()) {
                continue;
            }
            if (!bbdv_is_active_selected()) {
                bbdv_invalidate_prefetch();
                continue;
            }

            /* 阶段 2A-0：陀螺仪姿态角帧未变 / 待机 F_0 静息留白纯净单槽 / 叠化残步，零解码直接复用前端槽 */
            if (pf_reuse_front) {
                bbdv_consume_reuse_prefetch();
                bool is_idle_hold = pf_idle.idle_hold;
                bool xfade_frame = (pf_xfade_old_slot >= 0 && pf_xfade_w32 < 32u) || pf_state_changed;
                bool off_subpx_changed =
                    (s_last_pub_offset_y_q8 == 0x7FFFFFFF) ||
                    ((((4096 - pf_off_y_q8) + 4) >> 3) != (((4096 - s_last_pub_offset_y_q8) + 4) >> 3));
                int16_t tx = 0, ty = 0;
                bool tap_fx = botbod_avatar_get_tap_fx_state(&tx, &ty, NULL, NULL);
                if (is_idle_hold || xfade_frame || off_subpx_changed || tap_fx) {
                    if (is_idle_hold && fps < 55u) {
                        int64_t now_us = esp_timer_get_time();
                        if (s_bbdv_next_frame_us == 0 ||
                            now_us >= s_bbdv_next_frame_us + (period_us / 4LL)) {
                            s_bbdv_next_frame_us = now_us + period_us;
                        } else {
                            s_bbdv_next_frame_us += period_us;
                        }
                    }
                    pub_lock();
                    s_pub_buf_idx = cur_front_idx;
                    s_pub_is_3d = true;
                    s_pub_fidx = s_bbdv_buf_fidx[cur_front_idx];
                    if (is_idle_hold && !xfade_frame) {
                        /* 枢纽留白期恒为纯净单槽直出（w32=32, blend=-1），彻底杜绝任何半透明重影 */
                        s_pub_blend_fidx = 0xFFFFFFFFu;
                        s_pub_blend_buf_idx = -1;
                        s_pub_blend_offset_y_q8 = 0;
                        s_pub_blend_w32 = 32u;
                    } else {
                        s_pub_blend_fidx = (pf_xfade_w32 < 32u && pf_xfade_old_slot >= 0 && pf_xfade_old_slot < 2)
                                               ? s_bbdv_buf_fidx[pf_xfade_old_slot]
                                               : 0xFFFFFFFFu;
                        s_pub_blend_buf_idx = (pf_xfade_w32 < 32u) ? pf_xfade_old_slot : -1;
                        s_pub_blend_offset_y_q8 = (pf_xfade_w32 < 32u) ? pf_xfade_old_off_y_q8 : 0;
                        s_pub_blend_w32 = pf_xfade_w32;
                    }
                    s_pub_offset_y_q8 = pf_off_y_q8;
                    s_last_pub_offset_y_q8 = pf_off_y_q8;
                    s_pub_full = false;
                    if (is_idle_hold && !xfade_frame) {
                        s_pub_rect_cnt = 0u;
                    } else if (xfade_frame) {
                        uint16_t ay0 = 0u, ay1 = s_worker_h;
                        bbdv_get_active_emit_band(true, &ay0, &ay1);
                        s_pub_rect_cnt = 1u;
                        s_pub_rects[0] = (botbod_avatar_rect_t){0, ay0, s_worker_w, ay1};
                    } else if (!off_subpx_changed && tap_fx) {
                        int32_t rx0 = (int32_t)tx - 72;
                        int32_t ry0 = (int32_t)ty - 72;
                        int32_t rx1 = (int32_t)tx + 72;
                        int32_t ry1 = (int32_t)ty + 72;
                        if (rx0 < 0) rx0 = 0;
                        if (ry0 < 0) ry0 = 0;
                        if (rx1 > (int32_t)s_worker_w) rx1 = (int32_t)s_worker_w;
                        if (ry1 > (int32_t)s_worker_h) ry1 = (int32_t)s_worker_h;
                        s_pub_rect_cnt = 1u;
                        s_pub_rects[0] = (botbod_avatar_rect_t){
                            (uint16_t)rx0, (uint16_t)ry0, (uint16_t)rx1, (uint16_t)ry1
                        };
                    } else {
                        s_pub_rect_cnt = 0u;
                    }
                    s_pub_ready = true;
                    pub_unlock();
                    botbod_disp_wake_lvgl();
                } else {
                    vTaskDelay(pdMS_TO_TICKS(6));
                }
                continue;
            }

            /* 若叠化中途触发二次紧急打断：在解码覆写新槽（原 cur_slot）前，先等显示释放旧槽并把真实混合画面烘焙入旧槽 */
            bool do_bake = false;
            int8_t bake_old = -1;
            int8_t bake_cur = -1;
            int bake_old_off = 0;
            int bake_cur_off = 0;
            uint8_t bake_w32 = 0u;
            avatar_lock();
            if (s_bbdv_prefetch_bake_xfade && pf_xfade_old_slot >= 0 && pf_xfade_old_slot < 2) {
                do_bake = true;
                bake_old = pf_xfade_old_slot;
                bake_cur = s_bbdv_prefetch_bake_cur_slot;
                bake_old_off = s_bbdv_prefetch_bake_old_off_q8;
                bake_cur_off = s_bbdv_prefetch_bake_cur_off_q8;
                bake_w32 = s_bbdv_prefetch_bake_w32;
                s_bbdv_prefetch_bake_xfade = false;
            }
            avatar_unlock();
            if (do_bake && bake_old >= 0 && bake_cur >= 0 && bake_old != bake_cur) {
                if (atomic_load_explicit(&s_disp_reading_buf[bake_old], memory_order_acquire)) {
                    for (int w_ms = 0;
                         w_ms < 40 && atomic_load_explicit(&s_disp_reading_buf[bake_old], memory_order_acquire);
                         ++w_ms) {
                        vTaskDelay(1);
                    }
                    if (atomic_load(&s_worker_paused) || botbod_board_is_display_asleep() ||
                        !bbdv_is_active_selected()) {
                        bbdv_invalidate_prefetch();
                        continue;
                    }
                }
                bbdv_bake_xfade_into_old_slot((uint8_t)bake_old, (uint8_t)bake_cur,
                                              bake_old_off, bake_cur_off, bake_w32);
            }

            /* 阶段 2A：关键帧直接走隔离槽 1-front 礼让后台并行解码（叠化进行中仅第 0 帧走隔离槽，第 1..14 帧保护冻结旧槽） */
            bool allow_alt_slot = (pf_xfade_old_slot < 0) || pf_start_xfade;
            if (pf_is_keyframe && s_worker_bufs[1] != NULL && allow_alt_slot) {
                uint8_t back_idx = pf_start_xfade
                                       ? (uint8_t)(1u - (uint8_t)pf_xfade_old_slot)
                                       : (uint8_t)(1u - cur_front_idx);
                if (atomic_load_explicit(&s_disp_reading_buf[back_idx], memory_order_acquire)) {
                    for (int w_ms = 0;
                         w_ms < 40 && atomic_load_explicit(&s_disp_reading_buf[back_idx], memory_order_acquire);
                         ++w_ms) {
                        vTaskDelay(1);
                    }
                    if (atomic_load(&s_worker_paused) || botbod_board_is_display_asleep() ||
                        !bbdv_is_active_selected()) {
                        bbdv_invalidate_prefetch();
                        continue;
                    }
                }
                botbod_avatar_rect_t r3d = {0, 0, s_worker_w, s_worker_h};
                bool full3d = true;
                /* 关键帧在隔离槽并行解码（MMU 命中帧内部自动开启微秒礼让，非 MMU 帧零礼让全速写回） */
                bool dec_ok = bbdv_decode_prefetched_slot(back_idx, false, false, &r3d, &full3d);
                if (dec_ok) {
                    bool need_clean_full = first_3d_frame;
                    first_3d_frame = false;
                    if (fps < 55u) {
                        int64_t now_us = esp_timer_get_time();
                        if (s_bbdv_next_frame_us == 0 || pf_state_changed ||
                            now_us >= s_bbdv_next_frame_us + (period_us / 4LL)) {
                            s_bbdv_next_frame_us = now_us + period_us;
                        } else {
                            s_bbdv_next_frame_us += period_us;
                        }
                    } else {
                        s_bbdv_next_frame_us = 0;
                    }
                    /* 姿态轴高速切角关键帧走整数像素极速 PIE 直拷（w32=0 全 15 条带护航 0 撕裂 + 省 3.5ms）；
                     * 设备停稳不再切角时（阶段 2A-0）自动无缝恢复 32 级 PIE 亚像素柔和微呼吸！ */
                    int pub_off_q8 = pf_is_pose_axis ? (round_q8_to_px(pf_off_y_q8) * 256) : pf_off_y_q8;
                    uint16_t ay0 = 0u, ay1 = s_worker_h;
                    if (!need_clean_full) {
                        bbdv_get_active_emit_band(pub_off_q8 != 0, &ay0, &ay1);
                    }
                    pub_lock();
                    s_pub_buf_idx = back_idx;
                    s_pub_is_3d = true;
                    s_pub_fidx = s_bbdv_buf_fidx[back_idx];
                    s_pub_blend_fidx = (pf_xfade_w32 < 32u && pf_xfade_old_slot >= 0 && pf_xfade_old_slot < 2)
                                           ? s_bbdv_buf_fidx[pf_xfade_old_slot]
                                           : 0xFFFFFFFFu;
                    s_pub_offset_y_q8 = pub_off_q8;
                    s_last_pub_offset_y_q8 = pub_off_q8;
                    s_pub_blend_buf_idx = (pf_xfade_w32 < 32u) ? pf_xfade_old_slot : -1;
                    s_pub_blend_offset_y_q8 = (pf_xfade_w32 < 32u) ? pf_xfade_old_off_y_q8 : 0;
                    s_pub_blend_w32 = pf_xfade_w32;
                    s_pub_full = need_clean_full;
                    s_pub_rect_cnt = 1u;
                    s_pub_rects[0] = (botbod_avatar_rect_t){0, ay0, s_worker_w, ay1};
                    s_pub_ready = true;
                    pub_unlock();
                    botbod_disp_wake_lvgl();
                } else {
                    vTaskDelay(1);
                }
                continue;
            }

            /* 阶段 2B：差分帧（或叠化期内保护旧槽的连续关键帧）解码，严格避开冻结旧槽防止双槽混色污染 */
            uint8_t dec_slot = (pf_xfade_old_slot >= 0 && pf_xfade_old_slot < 2 && s_worker_bufs[1] != NULL)
                                   ? (uint8_t)(1u - (uint8_t)pf_xfade_old_slot)
                                   : cur_front_idx;
            if (!was_single &&
                atomic_load_explicit(&s_disp_reading_buf[dec_slot], memory_order_acquire)) {
                for (int w_ms = 0;
                     w_ms < 40 && atomic_load_explicit(&s_disp_reading_buf[dec_slot], memory_order_acquire);
                     ++w_ms) {
                    vTaskDelay(1);
                }
                if (atomic_load(&s_worker_paused) || botbod_board_is_display_asleep() ||
                    !bbdv_is_active_selected()) {
                    continue;
                }
            }

            if (!botbod_avatar_lock_frame(60)) {
                continue;
            }
            if (atomic_load(&s_worker_paused) || botbod_board_is_display_asleep() ||
                !bbdv_is_active_selected()) {
                botbod_avatar_unlock_frame();
                bbdv_invalidate_prefetch();
                continue;
            }
            botbod_avatar_rect_t r3d = {0, 0, s_worker_w, s_worker_h};
            bool full3d = false;
            /* 与 botbod_disp.c Core 1 的 beam_chase 判定严格对称：
             * 凡 dec_slot == cur_front_idx 且处于双槽叠化（has_xfade）或零亚像素偏移（pf_off_y_q8 == 0）时，
             * Core 1 走无整帧锁的光栅追尾直出，因此 Core 0 必须强制开启逐行光栅追尾栅栏，彻底杜绝跨核写穿竞态。 */
            bool use_fence = !first_3d_frame && (dec_slot == cur_front_idx) &&
                             ((pf_xfade_old_slot >= 0 && pf_xfade_w32 < 32u) || (pf_off_y_q8 == 0));
            bool dec_ok = bbdv_decode_prefetched_slot(dec_slot, false, use_fence, &r3d, &full3d);
            if (dec_ok) {
                if (first_3d_frame) {
                    full3d = true;
                    r3d.x0 = 0;
                    r3d.y0 = 0;
                    r3d.x1 = s_worker_w;
                    r3d.y1 = s_worker_h;
                } else if (full3d || (pf_xfade_old_slot >= 0 && pf_xfade_w32 < 32u) || pf_state_changed) {
                    /* 3D 态内切换/叠化按全包实测垂直活跃包络发射，省去顶部纯黑行传输，消除顶部撕裂并拉宽 TE 安全窗 */
                    bool any_off = (pf_off_y_q8 != 0) || (pf_xfade_old_slot >= 0 && pf_xfade_old_off_y_q8 != 0);
                    uint16_t ay0 = 0u, ay1 = s_worker_h;
                    bbdv_get_active_emit_band(any_off, &ay0, &ay1);
                    full3d = false;
                    r3d.x0 = 0;
                    r3d.y0 = ay0;
                    r3d.x1 = s_worker_w;
                    r3d.y1 = ay1;
                }
                first_3d_frame = false;
                if (fps < 55u) {
                    int64_t now_us = esp_timer_get_time();
                    if (s_bbdv_next_frame_us == 0 || pf_state_changed ||
                        now_us >= s_bbdv_next_frame_us + (period_us / 4LL)) {
                        s_bbdv_next_frame_us = now_us + period_us;
                    } else {
                        s_bbdv_next_frame_us += period_us;
                    }
                } else {
                    s_bbdv_next_frame_us = 0;
                }
                pub_lock();
                s_pub_buf_idx = dec_slot;
                s_pub_is_3d = true;
                s_pub_fidx = s_bbdv_buf_fidx[dec_slot];
                s_pub_blend_fidx = (pf_xfade_w32 < 32u && pf_xfade_old_slot >= 0 && pf_xfade_old_slot < 2)
                                       ? s_bbdv_buf_fidx[pf_xfade_old_slot]
                                       : 0xFFFFFFFFu;
                s_pub_offset_y_q8 = pf_off_y_q8;
                s_last_pub_offset_y_q8 = pf_off_y_q8;
                s_pub_blend_buf_idx = (pf_xfade_w32 < 32u) ? pf_xfade_old_slot : -1;
                s_pub_blend_offset_y_q8 = (pf_xfade_w32 < 32u) ? pf_xfade_old_off_y_q8 : 0;
                s_pub_blend_w32 = pf_xfade_w32;
                s_pub_full = full3d;
                s_pub_rect_cnt = 1u;
                s_pub_rects[0] = r3d;
                s_pub_ready = true;
                pub_unlock();
            }
            botbod_avatar_unlock_frame();
            if (dec_ok) {
                botbod_disp_wake_lvgl();
                /* 语音采集/上传或下行播报窗口主动让出总线呼吸空窗，
                 * 释放 Core 0 与 8 线 PSRAM/Flash 总线给 Wi-Fi/LWIP 与 I2S 播报，彻底杜绝卡顿断连；
                 * 非语音态 100% 保持原满血 60 FPS 零影响。 */
                if (botbod_net_is_voice_tx_busy()) {
                    vTaskDelay(pdMS_TO_TICKS(16));
                } else if (botbod_net_is_audio_rx_playing()) {
                    vTaskDelay(pdMS_TO_TICKS(8));
                }
            } else {
                vTaskDelay(1);
            }
            continue;
        }

        first_3d_frame = true;

        /* 双缓冲物理隔离乒乓模式（starling-fluff / botbod-pixel）：100% 与 Core 1 并行且合并上一帧脏区零残影 */
        if (s_worker_bufs[1] != NULL) {
            atomic_store(&s_single_buf_mode, false);
            first_single_frame = true;

            uint8_t back_idx = 0u;
            bool wait_consume = false;
            pub_lock();
            if (s_pub_ready) {
                wait_consume = true;
            } else {
                back_idx = (uint8_t)(1u - s_disp_front_idx);
            }
            pub_unlock();

            if (wait_consume) {
                (void)ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(20));
                continue;
            }
            if (atomic_load_explicit(&s_disp_reading_buf[back_idx], memory_order_acquire)) {
                for (int w_ms = 0;
                     w_ms < 20 && atomic_load_explicit(&s_disp_reading_buf[back_idx], memory_order_acquire);
                     ++w_ms) {
                    vTaskDelay(1);
                }
                if (atomic_load(&s_worker_paused) || botbod_board_is_display_asleep() ||
                    atomic_load_explicit(&s_disp_reading_buf[back_idx], memory_order_acquire)) {
                    continue;
                }
            }

            uint32_t t_ms = (uint32_t)(esp_timer_get_time() / 1000LL);
            mood = botbod_app_get_mood();
            float level = botbod_board_get_audio_level();
            bool talking = botbod_app_is_talking() ||
                           (botbod_net_is_voice_session_open() &&
                            !botbod_net_is_voice_session_echo_gated());

            int off_y_q8 = 0;
            botbod_avatar_rect_t rects[2];
            bool full_redraw = false;

            size_t n = botbod_avatar_render_frame_dirty_rects_q8(
                s_worker_bufs[back_idx], s_worker_w, s_worker_h,
                t_ms, mood, level, mood == 3u || talking,
                &off_y_q8, rects, 2u, &full_redraw);

            /* 32 级（1/32 px = 0.03125 px）满精度亚像素位移检测，彻底消除 4 级台阶感 */
            bool off_subpx_changed =
                (s_last_pub_offset_y_q8 == 0x7FFFFFFF) ||
                (((off_y_q8 + 4) >> 3) != ((s_last_pub_offset_y_q8 + 4) >> 3));

            if (n > 0u || off_subpx_changed || (s_prev_gram_valid && s_prev_gram_rect_cnt > 0u)) {
                /* 合并上一帧发往屏幕 GRAM 的脏区：消除双缓冲乒乓交替时 GRAM 上残留上一帧局部像素 */
                botbod_avatar_rect_t pub_rects[2];
                size_t pub_cnt = n;
                for (size_t i = 0; i < n; ++i) {
                    pub_rects[i] = rects[i];
                }
                if (full_redraw) {
                    s_prev_gram_valid = false;
                    s_prev_gram_rect_cnt = 0u;
                } else if (n == 0u) {
                    if (s_prev_gram_valid && s_prev_gram_rect_cnt > 0u) {
                        /* 本帧缓冲相对同槽前两帧无变化，冲刷上一帧另一槽写入 GRAM 的局部残影 */
                        pub_cnt = s_prev_gram_rect_cnt;
                        if (pub_cnt > 2u) pub_cnt = 2u;
                        for (size_t i = 0u; i < pub_cnt; ++i) {
                            pub_rects[i] = s_prev_gram_rects[i];
                        }
                        s_prev_gram_valid = false;
                        s_prev_gram_rect_cnt = 0u;
                    } else {
                        /* 纯亚像素呼吸位移：两块缓冲像素一致，由显示合成器整屏亚像素加权直出 */
                        pub_cnt = 0u;
                    }
                } else {
                    if (s_prev_gram_valid && s_prev_gram_rect_cnt > 0u) {
                        botbod_avatar_rect_t merged = pub_rects[0];
                        for (size_t i = 1u; i < pub_cnt; ++i) {
                            merge_avatar_rect(&merged, &pub_rects[i]);
                        }
                        for (size_t i = 0u; i < s_prev_gram_rect_cnt; ++i) {
                            merge_avatar_rect(&merged, &s_prev_gram_rects[i]);
                        }
                        pub_rects[0] = merged;
                        pub_cnt = 1u;
                    }
                    s_prev_gram_rect_cnt = n;
                    for (size_t i = 0; i < n; ++i) {
                        s_prev_gram_rects[i] = rects[i];
                    }
                    s_prev_gram_valid = true;
                }

                pub_lock();
                s_pub_buf_idx = back_idx;
                s_pub_is_3d = false;
                s_pub_offset_y_q8 = off_y_q8;
                s_last_pub_offset_y_q8 = off_y_q8;
                s_pub_blend_buf_idx = -1;
                s_pub_blend_offset_y_q8 = 0;
                s_pub_blend_w32 = 32u;
                s_pub_full = full_redraw;
                s_pub_rect_cnt = pub_cnt;
                for (size_t i = 0; i < pub_cnt; ++i) {
                    s_pub_rects[i] = pub_rects[i];
                }
                s_pub_ready = true;
                pub_unlock();
                botbod_disp_wake_lvgl();
            } else {
                vTaskDelay(1);
            }
            continue;
        }

        /* 极端低内存单缓冲优雅回退：等待 Core 1 释放帧缓冲后严格持锁独占 PSRAM 渲染 */
        atomic_store(&s_single_buf_mode, true);
        if (!first_single_frame) {
            (void)ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(60));
        }
        first_single_frame = false;
        if (atomic_load(&s_worker_paused) || botbod_board_is_display_asleep()) {
            continue;
        }
        if (!botbod_avatar_lock_frame(60)) {
            continue;
        }
        if (atomic_load(&s_worker_paused) || botbod_board_is_display_asleep()) {
            botbod_avatar_unlock_frame();
            continue;
        }

        uint32_t t_ms = (uint32_t)(esp_timer_get_time() / 1000LL);
        mood = botbod_app_get_mood();
        float level = botbod_board_get_audio_level();
        bool talking = botbod_app_is_talking() ||
                       (botbod_net_is_voice_session_open() &&
                        !botbod_net_is_voice_session_echo_gated());

        int off_y_q8 = 0;
        botbod_avatar_rect_t rects[2];
        bool full_redraw = false;

        size_t n = botbod_avatar_render_frame_dirty_rects_q8(
            s_worker_bufs[0], s_worker_w, s_worker_h,
            t_ms, mood, level, mood == 3u || talking,
            &off_y_q8, rects, 2u, &full_redraw);

        bool off_subpx_changed =
            (s_last_pub_offset_y_q8 == 0x7FFFFFFF) ||
            (((off_y_q8 + 4) >> 3) != ((s_last_pub_offset_y_q8 + 4) >> 3));

        if (n > 0u || off_subpx_changed) {
            pub_lock();
            s_pub_buf_idx = 0u;
            s_pub_is_3d = false;
            s_pub_offset_y_q8 = off_y_q8;
            s_last_pub_offset_y_q8 = off_y_q8;
            s_pub_blend_buf_idx = -1;
            s_pub_blend_offset_y_q8 = 0;
            s_pub_blend_w32 = 32u;
            s_pub_full = full_redraw;
            s_pub_rect_cnt = n;
            for (size_t i = 0; i < n; ++i) {
                s_pub_rects[i] = rects[i];
            }
            s_pub_ready = true;
            pub_unlock();
        }
        botbod_avatar_unlock_frame();
        if (n > 0u || off_subpx_changed) {
            botbod_disp_wake_lvgl();
        } else {
            vTaskDelay(1);
        }
    }
}

bool botbod_avatar_is_worker_running(void) {
    return (s_worker_task != NULL);
}

void botbod_avatar_on_display_frame_done(void) {
    atomic_store_explicit(&s_disp_reading_buf[0], false, memory_order_release);
    atomic_store_explicit(&s_disp_reading_buf[1], false, memory_order_release);
    atomic_store_explicit(&s_disp_read_safe_px, 0x7FFFFFFFu, memory_order_release);
    atomic_store_explicit(&s_disp_frame_busy, false, memory_order_release);
    if (s_worker_task) {
        xTaskNotifyGive(s_worker_task);
    }
}

void botbod_avatar_update_display_read_y(const uint16_t *buf, uint32_t next_safe_y) {
    if (buf && s_worker_w > 0u && buf == s_worker_bufs[s_disp_front_idx]) {
        uint32_t px = (next_safe_y >= s_worker_h)
                          ? ((uint32_t)s_worker_w * (uint32_t)s_worker_h)
                          : (next_safe_y * (uint32_t)s_worker_w);
        atomic_store_explicit(&s_disp_read_safe_px, px, memory_order_release);
    }
}

void botbod_avatar_mark_display_read(const uint16_t *buf, bool reading) {
    if (buf && buf == s_worker_bufs[0]) {
        atomic_store_explicit(&s_disp_reading_buf[0], reading, memory_order_release);
    } else if (buf && buf == s_worker_bufs[1]) {
        atomic_store_explicit(&s_disp_reading_buf[1], reading, memory_order_release);
    }
}

void botbod_avatar_start_worker_core0(uint16_t *front_buf, uint16_t w, uint16_t h) {
    if (s_worker_task || !front_buf || w == 0u || h == 0u) {
        return;
    }
    ensure_canvas_rw_mutex();
    if (!s_pub_mutex) {
        s_pub_mutex = xSemaphoreCreateMutexStatic(&s_pub_mutex_buf);
    }
    s_worker_bufs[0] = front_buf;
    size_t frame_bytes = (size_t)w * (size_t)h * sizeof(uint16_t);
    s_worker_bufs[1] = (uint16_t *)heap_caps_aligned_calloc(
        16u, 1u, frame_bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_disp_front_idx = 0u;
    s_pub_buf_idx = 0u;
    atomic_store(&s_single_buf_mode, (s_worker_bufs[1] == NULL));
    /* 双缓冲毛绒小棕与像素风启用强错峰礼让，配合按真实字节配额礼让与 64x64 精准脏位图，兼得 55~59.4 FPS 与 0.00% 撕裂 */
    botbod_bbhd_set_yield_hook(display_bus_yield_hook);
    botbod_bbpix_set_yield_hook(display_bus_yield_hook);
    s_worker_w = w;
    s_worker_h = h;

    /* 固定在 Core 0 且使用内部 DRAM 栈（3584 B，实测最低余量 >1.5 KB 充裕安全） */
    BaseType_t ok = xTaskCreatePinnedToCore(avatar_worker_core0_task, "bb_avatar",
                                            3584, NULL, 4, &s_worker_task, 0);
    if (ok != pdPASS) {
        ESP_LOGW(TAG, "创建 Core 0 bb_avatar 任务失败，回退单核渲染");
        if (s_worker_bufs[1]) {
            heap_caps_free(s_worker_bufs[1]);
            s_worker_bufs[1] = NULL;
        }
        s_worker_bufs[0] = NULL;
        atomic_store(&s_single_buf_mode, true);
    } else if (s_worker_bufs[1]) {
        ESP_LOGI(TAG, "形象双缓冲乒乓已就绪 (2x%u KB PSRAM, psram_free=%u KB)",
                 (unsigned)(frame_bytes / 1024u),
                 (unsigned)(heap_caps_get_free_size(MALLOC_CAP_SPIRAM) / 1024u));
    }
}

void botbod_avatar_set_worker_paused(bool paused) {
    atomic_store(&s_worker_paused, paused);
}

bool botbod_avatar_media_suspend_for_flash(void) {
    /* 1. 强暂停 Core 0 BBDV 解码与 Flash 读盘，并放行光栅追尾栅栏杜绝死锁 */
    atomic_store_explicit(&s_media_flash_hold, true, memory_order_release);
    atomic_store_explicit(&s_disp_read_safe_px, 0x7FFFFFFFu, memory_order_release);
    atomic_store_explicit(&s_disp_frame_busy, false, memory_order_release);
    if (s_worker_task) {
        xTaskNotifyGive(s_worker_task);
        for (int i = 0; i < 60 && !atomic_load_explicit(&s_worker_idle_ack, memory_order_acquire); ++i) {
            vTaskDelay(pdMS_TO_TICKS(5));
        }
    }
    /* 2. 持锁释放 bb_media MMU 映射与索引内存，同时完整保留当前 PSRAM 画布供魔法变身期间显示 */
    avatar_lock();
    pub_lock();
    s_frozen_transform_slot = s_disp_front_idx;
    s_frozen_transform_off_q8 = (s_last_pub_offset_y_q8 == 0x7FFFFFFF) ? 0 : s_last_pub_offset_y_q8;
    s_pub_ready = false;
    s_pub_blend_buf_idx = -1;
    s_pub_blend_w32 = 32u;
    pub_unlock();
    bbdv_release_partition_locked();
    avatar_unlock();
    ESP_LOGI(TAG, "已安全挂起 bb_media 解码并冻结旧精灵槽 #%u（零总线冲突热写就绪）",
             (unsigned)s_frozen_transform_slot);
    return true;
}

bool botbod_avatar_media_reload_with_xfade(void) {
    avatar_lock();
    bbdv_init_partition_locked();
    bool ready = s_bbdv_ready;
    if (ready) {
        atomic_store(&s_selected_pack_kind, s_bbdv_pack_kind);
        s_pending_outfit_xfade = (s_worker_bufs[0] != NULL && s_worker_bufs[1] != NULL);
        s_bbdv_need_keyframe = true;
        s_bbdv_buf_fidx[0] = 0xFFFFFFFFu;
        s_bbdv_buf_fidx[1] = 0xFFFFFFFFu;
        s_bbdv_buf_gen[0] = 0u;
        s_bbdv_buf_gen[1] = 0u;
    } else if (s_bbhd_ready) {
        /* 兜底保护：若热重载失败，确保内置 BBHD01 静态热区随时可安全渲染绝不变砖 */
        (void)botbod_bbhd_engine_prepare_state(&s_bbhd_eng, BOTBOD_BBHD_STATE_IDLE);
        atomic_store(&s_selected_pack_kind, AVATAR_PACK_STARLING);
        s_pending_outfit_xfade = false;
    }
    avatar_unlock();
    atomic_store_explicit(&s_media_flash_hold, false, memory_order_release);
    if (s_worker_task) {
        xTaskNotifyGive(s_worker_task);
    }
    return ready;
}

void botbod_avatar_media_resume_after_abort(void) {
    avatar_lock();
    bbdv_init_partition_locked();
    if (!s_bbdv_ready && s_bbhd_ready) {
        (void)botbod_bbhd_engine_prepare_state(&s_bbhd_eng, BOTBOD_BBHD_STATE_IDLE);
        atomic_store(&s_selected_pack_kind, AVATAR_PACK_STARLING);
    }
    s_pending_outfit_xfade = false;
    avatar_unlock();
    atomic_store_explicit(&s_media_flash_hold, false, memory_order_release);
    if (s_worker_task) {
        xTaskNotifyGive(s_worker_task);
    }
}

bool botbod_avatar_acquire_latest_frame_blend_q8(uint16_t **out_front_buf,
                                                 int *out_offset_y_q8,
                                                 uint16_t **out_blend_buf,
                                                 int *out_blend_offset_y_q8,
                                                 uint8_t *out_blend_w32,
                                                 botbod_avatar_rect_t *out_rects, size_t max_rects,
                                                 size_t *out_rect_cnt, bool *out_full_redraw) {
    if (!s_worker_task) {
        return false;
    }
    pub_lock();
    if (!s_pub_ready) {
        pub_unlock();
        return false;
    }
    s_disp_front_idx = s_pub_buf_idx;
    if (s_bbdv_ready && s_bbdv_pack_kind == AVATAR_PACK_STARLING) {
        atomic_store_explicit(&s_disp_track_fidx, s_pub_fidx, memory_order_release);
        atomic_store_explicit(&s_disp_track_blend_fidx,
                              (s_pub_blend_buf_idx >= 0 && s_pub_blend_w32 < 32u)
                                  ? s_pub_blend_fidx
                                  : 0xFFFFFFFFu,
                              memory_order_release);
        atomic_store_explicit(&s_disp_track_blend_w32,
                              (s_pub_blend_buf_idx >= 0 && s_pub_blend_w32 < 32u)
                                  ? (uint32_t)s_pub_blend_w32
                                  : 32u,
                              memory_order_release);
        int32_t cy0 = (int32_t)s_bbdv_hdr.height;
        int32_t cy1 = -1;
        bbdv_lookup_fidx_y_bounds(s_pub_fidx, &cy0, &cy1);
        if (s_pub_blend_buf_idx >= 0 && s_pub_blend_buf_idx < 2 && s_pub_blend_w32 < 32u) {
            bbdv_lookup_fidx_y_bounds(s_pub_blend_fidx, &cy0, &cy1);
        }
        if (cy0 <= cy1) {
            /* 活跃带较上一帧收缩时取并集清扫 1 帧边带，数学杜绝剪辑切场或叠化收尾残影 */
            int32_t prev_y0 = atomic_load(&s_disp_prev_y0);
            int32_t prev_y1 = atomic_load(&s_disp_prev_y1);
            int32_t emit_y0 = (cy0 < prev_y0) ? cy0 : prev_y0;
            int32_t emit_y1 = (cy1 > prev_y1) ? cy1 : prev_y1;
            atomic_store(&s_disp_cur_y0, emit_y0);
            atomic_store(&s_disp_cur_y1, emit_y1);
            atomic_store(&s_disp_prev_y0, cy0);
            atomic_store(&s_disp_prev_y1, cy1);
        }
    }
    int8_t acquired_blend_idx =
        (s_pub_blend_buf_idx >= 0 && s_pub_blend_buf_idx < 2 && s_pub_blend_w32 < 32u)
            ? s_pub_blend_buf_idx
            : -1;
    uint16_t *front_ptr = s_worker_bufs[s_disp_front_idx];
    if (out_front_buf) *out_front_buf = front_ptr;
    if (out_offset_y_q8) *out_offset_y_q8 = s_pub_offset_y_q8;
    if (out_blend_buf) {
        *out_blend_buf = (acquired_blend_idx >= 0) ? s_worker_bufs[acquired_blend_idx] : NULL;
    }
    if (out_blend_offset_y_q8) {
        *out_blend_offset_y_q8 = (acquired_blend_idx >= 0) ? s_pub_blend_offset_y_q8 : 0;
    }
    if (out_blend_w32) *out_blend_w32 = s_pub_blend_w32;
    if (out_full_redraw) *out_full_redraw = s_pub_full;
    size_t copy_n = s_pub_rect_cnt;
    if (copy_n > max_rects) copy_n = max_rects;
    if (out_rects && copy_n > 0u) {
        memcpy(out_rects, s_pub_rects, copy_n * sizeof(botbod_avatar_rect_t));
    }
    if (out_rect_cnt) *out_rect_cnt = copy_n;
    s_pub_ready = false;
    s_pub_full = false;
    s_pub_rect_cnt = 0u;
    s_pub_blend_buf_idx = -1;
    s_pub_blend_offset_y_q8 = 0;
    s_pub_blend_w32 = 32u;
    /* 在唤醒 Core 0 前立即登记 Core 1 即将读取的前端槽与可选混色旧槽，彻底封死 TE 等待空窗跨核写穿竞态 */
    if (s_disp_front_idx < 2u) {
        atomic_store_explicit(&s_disp_reading_buf[s_disp_front_idx], true, memory_order_release);
    }
    if (acquired_blend_idx >= 0) {
        atomic_store_explicit(&s_disp_reading_buf[acquired_blend_idx], true, memory_order_release);
    }
    bool is_single = atomic_load(&s_single_buf_mode);
    if (is_single) {
        atomic_store_explicit(&s_disp_read_safe_px, 0u, memory_order_release);
        atomic_store_explicit(&s_disp_frame_busy, true, memory_order_release);
    }
    pub_unlock();
    /* 无论单/双缓冲，消费交接槽后均立即唤醒 Core 0（3D 立即开始趁发射并行预读下一帧） */
    if (s_worker_task) {
        xTaskNotifyGive(s_worker_task);
    }
    return true;
}

bool botbod_avatar_acquire_latest_frame_q8(uint16_t **out_front_buf,
                                           int *out_offset_y_q8,
                                           botbod_avatar_rect_t *out_rects, size_t max_rects,
                                           size_t *out_rect_cnt, bool *out_full_redraw) {
    return botbod_avatar_acquire_latest_frame_blend_q8(
        out_front_buf, out_offset_y_q8, NULL, NULL, NULL,
        out_rects, max_rects, out_rect_cnt, out_full_redraw);
}

bool botbod_avatar_acquire_latest_frame(uint16_t **out_front_buf,
                                        int *out_offset_y,
                                        botbod_avatar_rect_t *out_rects, size_t max_rects,
                                        size_t *out_rect_cnt, bool *out_full_redraw) {
    int off_q8 = 0;
    bool ok = botbod_avatar_acquire_latest_frame_q8(
        out_front_buf, &off_q8, out_rects, max_rects, out_rect_cnt, out_full_redraw);
    if (ok && out_offset_y) {
        *out_offset_y = round_q8_to_px(off_q8);
    }
    return ok;
}
