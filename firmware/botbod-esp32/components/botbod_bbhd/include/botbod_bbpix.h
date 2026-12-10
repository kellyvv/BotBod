/*
 * Copyright (c) BotBod Contributors
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define BOTBOD_BBPIX_MAGIC "BBPIX01\0"
#define BOTBOD_BBPIX_MAGIC_LEN 8u
#define BOTBOD_BBPIX_HEADER_BYTES 64u
#define BOTBOD_BBPIX_MAX_PACK_BYTES 65536u
#define BOTBOD_BBPIX_MIN_EDGE 16u
#define BOTBOD_BBPIX_MAX_EDGE 160u
#define BOTBOD_BBPIX_MAX_PALETTE 64u

typedef struct {
    uint16_t width;
    uint16_t height;
    uint16_t palette_count;
    uint16_t flags;
    uint32_t capabilities;
    uint8_t source_sha256[32];
    const uint8_t *palette_le;
    const uint8_t *indices;
    const uint8_t *alpha;
} botbod_bbpix_pack_t;

bool botbod_bbpix_parse(const uint8_t *data, size_t size,
                        botbod_bbpix_pack_t *out);

/* 60 FPS 像素风活态微动效与触控涟漪扩展参数（独立结构体，100% 保持原 ABI 兼容） */
typedef struct {
    float audio_level;     /* 0..1 实时音频/麦克风能量 */
    bool tap_active;       /* 是否存在活跃触控像素涟漪 */
    uint16_t tap_x;        /* 触点 X 坐标（0..465） */
    uint16_t tap_y;        /* 触点 Y 坐标（0..465） */
    uint32_t tap_age_ms;   /* 距上次轻点毫秒数（< 800 ms 有效） */
    uint8_t combo_stage;   /* 0=无, 1..4=四段互动连招 */
    uint32_t combo_age_ms; /* 当前连招阶段持续毫秒数 */
} botbod_bbpix_interact_t;

/* 将 BBPIX01 像素形象居中缩放并按 Alpha 混合渲染到 RGB565 目标画布 */
void botbod_bbpix_render_rgb565(const botbod_bbpix_pack_t *pack,
                                uint16_t *dst_rgb565,
                                uint16_t dst_w,
                                uint16_t dst_h,
                                uint16_t bg_rgb565,
                                uint32_t time_ms,
                                uint8_t mood_state);

typedef void (*botbod_bbpix_yield_fn)(void);
void botbod_bbpix_set_yield_hook(botbod_bbpix_yield_fn hook);
void botbod_bbpix_reset_cache(void);

/* 扩展版 60 FPS 活态像素动画渲染：支持亚像素垂直偏移 q8、动态眨眼、心情微动效、星光粒子与触控涟漪 */
void botbod_bbpix_render_rgb565_ex(const botbod_bbpix_pack_t *pack,
                                   uint16_t *dst_rgb565,
                                   uint16_t dst_w,
                                   uint16_t dst_h,
                                   uint16_t bg_rgb565,
                                   uint32_t time_ms,
                                   uint8_t mood_state,
                                   const botbod_bbpix_interact_t *interact,
                                   int *out_offset_y_q8);

#ifdef __cplusplus
}
#endif
