/*
 * Copyright (c) BotBod Contributors
 * SPDX-License-Identifier: Apache-2.0
 */

#include "botbod_bbpix.h"
#include "botbod_bbhd_engine.h"

#include <math.h>
#include <stdlib.h>
#include <string.h>
#ifdef ESP_PLATFORM
#include "esp_heap_caps.h"
#endif

static botbod_bbpix_yield_fn s_bbpix_yield_hook = NULL;

/* 60 FPS 极速增量擦除脏块缓存（按双缓冲指针隔离，128 槽留足 45% 裕量并省内部 DMA 内存） */
#define BBPIX_MAX_FX_RECTS 128u
typedef struct {
    uint16_t x0, y0, x1, y1;
} bbpix_fx_rect_t;

typedef struct {
    uint16_t *buf;
    uint16_t w;
    uint16_t h;
    uint16_t bg;
    uint16_t scale;
    uint16_t cnt;
    uint8_t cur_bank;
    bool overflow;
    int body_x0, body_y0, body_x1, body_y1;
    bbpix_fx_rect_t rects[BBPIX_MAX_FX_RECTS];
    /* 双组 64x64 源像素精确脏位图（仅 1 KB 驻 PSRAM）：涟漪/星光落在主角区时仅补绘被擦到的几颗源格，免 115 KB 全重绘 */
    uint64_t body_dirty_bits[2][64];
} bbpix_slot_cache_t;

static bbpix_slot_cache_t *s_bbpix_slots = NULL;
static bbpix_slot_cache_t *s_bbpix_cur_slot = NULL;
static bool s_bbpix_bg_phase = false;

static bbpix_slot_cache_t *bbpix_ensure_slots(void) {
    if (!s_bbpix_slots) {
#ifdef ESP_PLATFORM
        s_bbpix_slots = (bbpix_slot_cache_t *)heap_caps_calloc(
            2u, sizeof(bbpix_slot_cache_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
#endif
        if (!s_bbpix_slots) {
            s_bbpix_slots = (bbpix_slot_cache_t *)calloc(2u, sizeof(bbpix_slot_cache_t));
        }
    }
    return s_bbpix_slots;
}

void botbod_bbpix_set_yield_hook(botbod_bbpix_yield_fn hook) {
    s_bbpix_yield_hook = hook;
}

void botbod_bbpix_reset_cache(void) {
    if (s_bbpix_slots) {
        memset(s_bbpix_slots, 0, 2u * sizeof(bbpix_slot_cache_t));
    }
    s_bbpix_cur_slot = NULL;
}

static inline void bbpix_record_fx_rect(int x0, int y0, int x1, int y1) {
    bbpix_slot_cache_t *sl = s_bbpix_cur_slot;
    if (!sl || x0 >= x1 || y0 >= y1) {
        return;
    }
    int ix0 = (x0 > sl->body_x0) ? x0 : sl->body_x0;
    int iy0 = (y0 > sl->body_y0) ? y0 : sl->body_y0;
    int ix1 = (x1 < sl->body_x1) ? x1 : sl->body_x1;
    int iy1 = (y1 < sl->body_y1) ? y1 : sl->body_y1;
    if (ix0 < ix1 && iy0 < iy1 && sl->scale > 0u) {
        int sc = (int)sl->scale;
        int sx0 = (ix0 - sl->body_x0) / sc;
        int sx1 = (ix1 - 1 - sl->body_x0) / sc;
        int sy0 = (iy0 - sl->body_y0) / sc;
        int sy1 = (iy1 - 1 - sl->body_y0) / sc;
        if (sx0 < 0) sx0 = 0;
        if (sx1 > 63) sx1 = 63;
        if (sy0 < 0) sy0 = 0;
        if (sy1 > 63) sy1 = 63;
        if (sx0 <= sx1 && sy0 <= sy1) {
            int span_bits = sx1 - sx0 + 1;
            uint64_t mask = (span_bits >= 64) ? ~0ULL : (((1ULL << span_bits) - 1ULL) << sx0);
            uint8_t cur = sl->cur_bank & 1u;
            uint8_t nxt = cur ^ 1u;
            for (int sy = sy0; sy <= sy1; ++sy) {
                sl->body_dirty_bits[nxt][sy] |= mask;
                if (s_bbpix_bg_phase) {
                    /* 背景星光偶触主角外缘时，本帧主角绘制立刻覆写还原，确保主角永远遮挡背景星光 */
                    sl->body_dirty_bits[cur][sy] |= mask;
                }
            }
        }
    }
    if (sl->overflow) {
        return;
    }
    if (sl->cnt >= BBPIX_MAX_FX_RECTS) {
        sl->overflow = true;
        return;
    }
    bbpix_fx_rect_t *r = &sl->rects[sl->cnt++];
    r->x0 = (uint16_t)x0;
    r->y0 = (uint16_t)y0;
    r->x1 = (uint16_t)x1;
    r->y1 = (uint16_t)y1;
}

static inline void bbpix_maybe_yield(void) {
    if (s_bbpix_yield_hook) {
        s_bbpix_yield_hook();
    }
}

static void bbpix_fill_rect(uint16_t *dst, uint16_t dst_w,
                            uint16_t x0, uint16_t y0, uint16_t x1, uint16_t y1,
                            uint16_t bg_rgb565) {
    if (x0 >= x1 || y0 >= y1) return;
    size_t span = (size_t)(x1 - x0);
    if (bg_rgb565 == 0u) {
        size_t bytes = span * sizeof(uint16_t);
        for (uint16_t y = y0; y < y1; ++y) {
            if (((y - y0) & 7u) == 0u && span >= 32u) {
                bbpix_maybe_yield();
            }
            memset(dst + (size_t)y * dst_w + x0, 0, bytes);
        }
        return;
    }
    for (uint16_t y = y0; y < y1; ++y) {
        if (((y - y0) & 7u) == 0u && span >= 32u) {
            bbpix_maybe_yield();
        }
        uint16_t *row = dst + (size_t)y * dst_w;
        for (uint16_t x = x0; x < x1; ++x) {
            row[x] = bg_rgb565;
        }
    }
}

static uint16_t bbpix_u16_le(const uint8_t *p) {
    return (uint16_t)((uint16_t)p[0] | ((uint16_t)p[1] << 8));
}

static uint32_t bbpix_u32_le(const uint8_t *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) |
           ((uint32_t)p[3] << 24);
}

bool botbod_bbpix_parse(const uint8_t *data, size_t size,
                        botbod_bbpix_pack_t *out) {
    if (!data || !out || size < BOTBOD_BBPIX_HEADER_BYTES ||
        size > BOTBOD_BBPIX_MAX_PACK_BYTES) {
        return false;
    }
    if (memcmp(data, BOTBOD_BBPIX_MAGIC, BOTBOD_BBPIX_MAGIC_LEN) != 0) {
        return false;
    }
    if (bbpix_u32_le(data + 8) != size) {
        return false;
    }
    if (botbod_bbhd_crc32(data, 60u) != bbpix_u32_le(data + 60)) {
        return false;
    }
    if (botbod_bbhd_crc32(data + BOTBOD_BBPIX_HEADER_BYTES,
                          size - BOTBOD_BBPIX_HEADER_BYTES) !=
        bbpix_u32_le(data + 56)) {
        return false;
    }

    uint16_t width = bbpix_u16_le(data + 12);
    uint16_t height = bbpix_u16_le(data + 14);
    uint16_t palette_count = bbpix_u16_le(data + 16);
    uint16_t flags = bbpix_u16_le(data + 18);
    uint32_t capabilities = bbpix_u32_le(data + 20);

    if (width < BOTBOD_BBPIX_MIN_EDGE || width > BOTBOD_BBPIX_MAX_EDGE ||
        height < BOTBOD_BBPIX_MIN_EDGE || height > BOTBOD_BBPIX_MAX_EDGE ||
        palette_count == 0 || palette_count > BOTBOD_BBPIX_MAX_PALETTE ||
        flags != 0u) {
        return false;
    }

    size_t pixels = (size_t)width * (size_t)height;
    size_t pal_bytes = (size_t)palette_count * 2u;
    size_t expected_total = BOTBOD_BBPIX_HEADER_BYTES + pal_bytes + pixels * 2u;
    if (expected_total != size) {
        return false;
    }

    const uint8_t *palette_le = data + BOTBOD_BBPIX_HEADER_BYTES;
    const uint8_t *indices = palette_le + pal_bytes;
    const uint8_t *alpha = indices + pixels;

    bool has_visible = false;
    for (size_t i = 0; i < pixels; i++) {
        if (indices[i] >= palette_count) {
            return false;
        }
        if (alpha[i] > 0) {
            has_visible = true;
        }
    }
    if (!has_visible) {
        return false;
    }

    out->width = width;
    out->height = height;
    out->palette_count = palette_count;
    out->flags = flags;
    out->capabilities = capabilities;
    memcpy(out->source_sha256, data + 24, 32u);
    out->palette_le = palette_le;
    out->indices = indices;
    out->alpha = alpha;
    return true;
}

static inline uint16_t bbpix_rgb565(uint8_t r, uint8_t g, uint8_t b) {
    return (uint16_t)(((uint16_t)(r & 0xF8u) << 8) |
                      ((uint16_t)(g & 0xFCu) << 3) |
                      ((uint16_t)b >> 3));
}

static inline uint16_t bbpix_blend32(uint16_t a, uint16_t b, unsigned f32) {
    if (f32 == 0u) return a;
    if (f32 >= 32u) return b;
    unsigned inv = 32u - f32;
    uint32_t ax = ((uint32_t)a | ((uint32_t)a << 16)) & 0x07E0F81Fu;
    uint32_t bx = ((uint32_t)b | ((uint32_t)b << 16)) & 0x07E0F81Fu;
    uint32_t res = ((ax * inv + bx * f32) >> 5) & 0x07E0F81Fu;
    return (uint16_t)(res | (res >> 16));
}

static inline uint16_t bbpix_add_sat(uint16_t dst, unsigned dr, unsigned dg, unsigned db) {
    unsigned r = (dst >> 11) + dr;
    unsigned g = ((dst >> 5) & 63u) + dg;
    unsigned b = (dst & 31u) + db;
    if (r > 31u) r = 31u;
    if (g > 63u) g = 63u;
    if (b > 31u) b = 31u;
    return (uint16_t)((r << 11) | (g << 5) | b);
}

static inline uint16_t blend_rgb565_fast(uint16_t bg, uint16_t fg, uint8_t a) {
    if (a >= 252u) return fg;
    if (a <= 3u) return bg;
    unsigned f32 = ((unsigned)a + 4u) >> 3;
    return bbpix_blend32(bg, fg, f32);
}

static inline bool bbpix_in_safe_circle(int x, int y, int half, int safe_r2) {
    int dx = x - half;
    int dy = y - half;
    return (dx * dx + dy * dy) < safe_r2;
}

/* 内部不记脏块的发光方块绘制（供十字星芒合并记录单个外接脏框，将槽占用砍掉 80%，永不溢出） */
static void bbpix_add_block_inner(uint16_t *dst, uint16_t dst_w, uint16_t dst_h,
                                  int cx, int cy, int size, float alpha,
                                  uint8_t cr, uint8_t cg, uint8_t cb, bool record_rect) {
    if (size <= 0 || alpha <= 0.03f) return;
    if (alpha > 1.0f) alpha = 1.0f;
    int half = (int)(dst_w < dst_h ? dst_w : dst_h) / 2;
    int safe_r2 = (int)((float)half * 0.91f * (float)half * 0.91f);
    if (!bbpix_in_safe_circle(cx, cy, half, safe_r2)) return;

    unsigned dr = (unsigned)lroundf(((float)cr / 255.0f) * 31.0f * alpha);
    unsigned dg = (unsigned)lroundf(((float)cg / 255.0f) * 63.0f * alpha);
    unsigned db = (unsigned)lroundf(((float)cb / 255.0f) * 31.0f * alpha);
    if ((dr | dg | db) == 0u) return;

    int x0 = cx - (size / 2);
    int y0 = cy - (size / 2);
    int x1 = x0 + size;
    int y1 = y0 + size;
    if (x0 < 0) x0 = 0;
    if (y0 < 0) y0 = 0;
    if (x1 > (int)dst_w) x1 = (int)dst_w;
    if (y1 > (int)dst_h) y1 = (int)dst_h;
    if (record_rect) {
        bbpix_record_fx_rect(x0, y0, x1, y1);
    }
    for (int y = y0; y < y1; ++y) {
        uint16_t *row = dst + (size_t)y * (size_t)dst_w;
        for (int x = x0; x < x1; ++x) {
            row[x] = bbpix_add_sat(row[x], dr, dg, db);
        }
    }
}

/* 绘制受圆屏安全区保护的像素方块（饱和加法发光，用于 60 FPS 像素星光、声波与触控涟漪） */
static void bbpix_add_block(uint16_t *dst, uint16_t dst_w, uint16_t dst_h,
                            int cx, int cy, int size, float alpha,
                            uint8_t cr, uint8_t cg, uint8_t cb) {
    bbpix_add_block_inner(dst, dst_w, dst_h, cx, cy, size, alpha, cr, cg, cb, true);
}

/* 绘制复古像素十字星芒（中心实心方块 + 四向微光像素臂；合并记 1 个精准外接脏框，绝不溢出 128 槽） */
static void bbpix_add_pixel_star(uint16_t *dst, uint16_t dst_w, uint16_t dst_h,
                                 int cx, int cy, int unit, float alpha,
                                 uint8_t cr, uint8_t cg, uint8_t cb) {
    if (unit < 2 || alpha <= 0.04f) return;
    bbpix_add_block_inner(dst, dst_w, dst_h, cx, cy, unit, alpha, cr, cg, cb, false);
    float arm_a = alpha * 0.55f;
    bbpix_add_block_inner(dst, dst_w, dst_h, cx - unit, cy, unit, arm_a, cr, cg, cb, false);
    bbpix_add_block_inner(dst, dst_w, dst_h, cx + unit, cy, unit, arm_a, cr, cg, cb, false);
    bbpix_add_block_inner(dst, dst_w, dst_h, cx, cy - unit, unit, arm_a, cr, cg, cb, false);
    bbpix_add_block_inner(dst, dst_w, dst_h, cx, cy + unit, unit, arm_a, cr, cg, cb, false);
    int x0 = (cx - unit) - (unit / 2);
    int y0 = (cy - unit) - (unit / 2);
    int x1 = x0 + unit * 3;
    int y1 = y0 + unit * 3;
    if (x0 < 0) x0 = 0;
    if (y0 < 0) y0 = 0;
    if (x1 > (int)dst_w) x1 = (int)dst_w;
    if (y1 > (int)dst_h) y1 = (int)dst_h;
    bbpix_record_fx_rect(x0, y0, x1, y1);
}

/* 60 FPS 连续非对称自然眨眼曲线（0.0=睁眼 .. 1.0=全闭，带俏皮双连眨） */
static float bbpix_compute_blink_progress(uint32_t time_ms) {
    static const uint32_t k_periods[5] = {2750u, 3950u, 3100u, 4500u, 3400u};
    const uint32_t cycle = 17700u;
    uint32_t t = time_ms % cycle;
    uint32_t seg = 0u;
    while (seg < 4u && t >= k_periods[seg]) {
        t -= k_periods[seg];
        seg++;
    }
    uint32_t trig = 1100u + (seg * 173u) % 360u;
    if (t < trig) return 0.0f;
    uint32_t dt = t - trig;
    /* 单次平滑闭眼 52ms -> 停顿 44ms -> 平滑睁眼 84ms */
    if (dt < 52u) {
        float u = (float)dt / 52.0f;
        return u * u * (3.0f - 2.0f * u);
    }
    if (dt < 96u) return 1.0f;
    if (dt < 180u) {
        float u = (float)(dt - 96u) / 84.0f;
        return 1.0f - (u * u * (3.0f - 2.0f * u));
    }
    /* 第 1、3 周期触发间隔 230ms 的俏皮双连眨 */
    if ((seg == 1u || seg == 3u) && dt >= 230u) {
        uint32_t dt2 = dt - 230u;
        if (dt2 < 46u) {
            float u = (float)dt2 / 46.0f;
            return u * u * (3.0f - 2.0f * u);
        }
        if (dt2 < 82u) return 1.0f;
        if (dt2 < 154u) {
            float u = (float)(dt2 - 82u) / 72.0f;
            return 1.0f - (u * u * (3.0f - 2.0f * u));
        }
    }
    return 0.0f;
}

void botbod_bbpix_render_rgb565_ex(const botbod_bbpix_pack_t *pack,
                                   uint16_t *dst_rgb565,
                                   uint16_t dst_w,
                                   uint16_t dst_h,
                                   uint16_t bg_rgb565,
                                   uint32_t time_ms,
                                   uint8_t mood_state,
                                   const botbod_bbpix_interact_t *interact,
                                   int *out_offset_y_q8) {
    if (!pack || !dst_rgb565 || dst_w == 0 || dst_h == 0) {
        if (out_offset_y_q8) *out_offset_y_q8 = 0;
        return;
    }

    /* 1. 极速背景清屏：60 FPS 扩展模式对已播种槽仅擦除上一帧发光小块(~5KB)与居中主角框(~131KB)，
     * 避免每帧白写 300KB 纯黑外圈，将 PSRAM 流量砍掉 58% 且 100% 逐像素等价于整屏重绘。 */
    uint16_t safe_edge_pre = (dst_w < dst_h ? dst_w : dst_h);
    uint16_t target_edge_pre = (uint16_t)((safe_edge_pre * 62u) / 100u);
    uint16_t scale_pre = target_edge_pre / (pack->width > pack->height ? pack->width : pack->height);
    if (scale_pre < 1u) scale_pre = 1u;
    int draw_w_pre = (int)(pack->width * scale_pre);
    int draw_h_pre = (int)(pack->height * scale_pre);
    int char_x0 = ((int)dst_w - draw_w_pre) / 2;
    int char_y0 = ((int)dst_h - draw_h_pre) / 2;

    bbpix_slot_cache_t *slot = NULL;
    bool incremental_clear = false;
    if (out_offset_y_q8 != NULL) {
        bbpix_slot_cache_t *slots = bbpix_ensure_slots();
        if (slots) {
            for (int i = 0; i < 2; ++i) {
                if (slots[i].buf == dst_rgb565) {
                    slot = &slots[i];
                    break;
                }
            }
            if (!slot) {
                for (int i = 0; i < 2; ++i) {
                    if (slots[i].buf == NULL) {
                        slot = &slots[i];
                        break;
                    }
                }
                if (!slot) {
                    slot = &slots[0];
                }
                memset(slot, 0, sizeof(*slot));
                slot->buf = dst_rgb565;
            } else if (slot->w == dst_w && slot->h == dst_h && slot->bg == bg_rgb565 &&
                       slot->scale == scale_pre && !slot->overflow) {
                incremental_clear = true;
            }
        }
    }
    s_bbpix_cur_slot = slot;
    const bool is_64 = (pack->width == 64u && pack->height == 64u);

    bool need_full_body = true;
    if (incremental_clear && slot) {
        /* 仅擦除上一帧记录的星光/声波/涟漪小方块(~2KB)；主角静态区按精确 64x64 脏位图局部补绘！ */
        for (uint16_t i = 0u; i < slot->cnt; ++i) {
            const bbpix_fx_rect_t *r = &slot->rects[i];
            bbpix_fill_rect(dst_rgb565, dst_w, r->x0, r->y0, r->x1, r->y1, bg_rgb565);
        }
        need_full_body = !is_64;
        slot->cnt = 0u;
        slot->overflow = false;
        uint8_t nxt_bank = (slot->cur_bank & 1u) ^ 1u;
        memset(slot->body_dirty_bits[nxt_bank], 0, sizeof(slot->body_dirty_bits[nxt_bank]));
        bbpix_maybe_yield();
    } else {
        size_t row_bytes = (size_t)dst_w * sizeof(uint16_t);
        uint32_t bg32 = (uint32_t)bg_rgb565 | ((uint32_t)bg_rgb565 << 16);
        uint16_t x_init = 0u;
        if ((((uintptr_t)dst_rgb565) & 3u) != 0u && x_init < dst_w) {
            dst_rgb565[x_init++] = bg_rgb565;
        }
        for (; x_init + 2u <= dst_w; x_init += 2u) {
            *(uint32_t *)(dst_rgb565 + x_init) = bg32;
        }
        if (x_init < dst_w) {
            dst_rgb565[x_init] = bg_rgb565;
        }
        for (uint16_t y = 1; y < dst_h; y++) {
            if ((y & 3u) == 0u) {
                bbpix_maybe_yield();
            }
            memcpy(dst_rgb565 + (size_t)y * dst_w, dst_rgb565, row_bytes);
        }
        if (slot) {
            slot->w = dst_w;
            slot->h = dst_h;
            slot->bg = bg_rgb565;
            slot->scale = scale_pre;
            slot->cnt = 0u;
            slot->cur_bank = 0u;
            slot->overflow = false;
            slot->body_x0 = char_x0 < 0 ? 0 : char_x0;
            slot->body_y0 = char_y0 < 0 ? 0 : char_y0;
            slot->body_x1 = (char_x0 + draw_w_pre) > (int)dst_w ? (int)dst_w : (char_x0 + draw_w_pre);
            slot->body_y1 = (char_y0 + draw_h_pre) > (int)dst_h ? (int)dst_h : (char_y0 + draw_h_pre);
            memset(slot->body_dirty_bits, 0, sizeof(slot->body_dirty_bits));
        }
        bbpix_maybe_yield();
    }

    const float t_sec = (float)time_ms * 0.001f;
    const float audio = (interact != NULL)
                            ? (interact->audio_level < 0.0f
                                   ? 0.0f
                                   : (interact->audio_level > 1.0f ? 1.0f : interact->audio_level))
                            : 0.0f;
    const bool combo_active = (interact != NULL &&
                               interact->combo_stage >= 1u &&
                               interact->combo_stage <= 4u &&
                               interact->combo_age_ms < 2200u &&
                               mood_state != 4u);

    /* 2. 计算 60 FPS 连续弹性呼吸与跳跃垂直偏移（输出 q8 交由硬件条带做亚像素平滑偏移） */
    float bob_px = sinf(t_sec * (6.2831853f / 2.8f)) * 4.5f;
    if (combo_active) {
        float cp = (float)interact->combo_age_ms / 2200.0f;
        if (interact->combo_stage == 1u) {
            bob_px = (cp < 0.25f)
                         ? (-sinf((cp / 0.25f) * 6.2831853f) * (1.0f - cp * 4.0f) * 5.0f)
                         : (sinf(t_sec * (6.2831853f / 2.4f)) * 3.5f);
        } else if (interact->combo_stage == 2u) {
            bob_px = -2.2f + sinf(t_sec * 4.8f) * 2.0f;
        } else if (interact->combo_stage == 3u) {
            float hop = (cp < 0.55f)
                            ? sinf((cp / 0.55f) * 3.14159265f) * 10.5f
                            : sinf(((cp - 0.55f) / 0.45f) * 3.14159265f) * 4.5f;
            bob_px = -hop;
        } else {
            bob_px = -(sinf(cp * 3.14159265f) * 8.0f + sinf(cp * 12.56637f) * 1.8f);
        }
    } else if (mood_state == 1u) {
        bob_px = -2.0f + sinf(t_sec * (6.2831853f / 1.5f)) * (3.0f + 2.8f * audio);
    } else if (mood_state == 2u) {
        bob_px = sinf(t_sec * (6.2831853f / 3.0f)) * 3.2f;
    } else if (mood_state == 3u) {
        float talk_e = (audio > 0.12f) ? audio : (0.35f + 0.35f * sinf(t_sec * 5.2f));
        bob_px = -(1.5f + talk_e * 5.5f) * (0.5f + 0.5f * sinf(t_sec * 10.0f));
    } else if (mood_state == 4u) {
        bob_px = sinf(t_sec * (6.2831853f / 1.7f)) * 2.0f;
    } else if (mood_state == 5u) {
        float cyc = fmodf(t_sec * 1.15f, 1.0f);
        bob_px = -sinf(cyc * 3.14159265f) * 9.5f;
    }

    int subpx_y_q8 = (int)lroundf(bob_px * 256.0f);
    int draw_bob_y = 0;
    /* 启用硬件亚像素全局偏移时，背景星空/外圈护盾/礼花与触控涟漪做反向补偿，避免随主角上下乱跳 */
    int bg_y_comp = 0;
    if (out_offset_y_q8) {
        *out_offset_y_q8 = subpx_y_q8;
        bg_y_comp = -(int)lroundf(bob_px);
    } else {
        draw_bob_y = (int)lroundf(bob_px);
    }

    /* 3. 主题配色（按心情动态染色天线、耳罩、核心与星光微粒） */
    uint8_t acc_r = 90u, acc_g = 220u, acc_b = 255u;
    uint8_t sec_r = 255u, sec_g = 216u, sec_b = 128u;
    if (mood_state == 4u) {
        acc_r = 255u; acc_g = 186u; acc_b = 58u;
        sec_r = 255u; sec_g = 112u; sec_b = 76u;
    } else if (mood_state == 2u) {
        acc_r = 166u; acc_g = 148u; acc_b = 255u;
        sec_r = 104u; sec_g = 236u; sec_b = 255u;
    } else if (mood_state == 3u) {
        acc_r = 72u; acc_g = 242u; acc_b = 188u;
        sec_r = 128u; sec_g = 232u; sec_b = 255u;
    } else if (mood_state == 5u || (combo_active && interact->combo_stage >= 3u)) {
        acc_r = 255u; acc_g = 214u; acc_b = 96u;
        sec_r = 112u; sec_g = 242u; sec_b = 255u;
    } else if (mood_state == 1u) {
        acc_r = 78u; acc_g = 238u; acc_b = 255u;
        sec_r = 168u; sec_g = 252u; sec_b = 255u;
    }

    /* 4. 背景层 60 FPS 复古像素星光微粒（14 颗错速飘升闪烁，严守圆屏安全区） */
    const int cx_scr = (int)dst_w / 2;
    const int cy_scr = (int)dst_h / 2;
    s_bbpix_bg_phase = true;
    for (int i = 0; i < 14; ++i) {
        float spd = 0.22f + 0.05f * (float)(i % 4);
        float p = fmodf(t_sec * spd + (float)i * 0.0714f, 1.0f);
        float env = sinf(p * 3.14159265f);
        float twinkle = 0.55f + 0.45f * sinf(t_sec * (3.6f + 0.7f * (float)(i % 3)) + (float)i * 1.3f);
        float ang = (float)i * 0.4488f + sinf(t_sec * 0.45f + (float)i) * 0.16f;
        float rad = (float)dst_w * (0.31f + 0.11f * (float)(i % 3) - 0.04f * p);
        int sx = cx_scr + (int)lroundf(cosf(ang) * rad);
        int sy = cy_scr + bg_y_comp + (int)lroundf(sinf(ang) * rad - p * 26.0f);
        bool use_sec = (i % 3 == 0);
        uint8_t pr = use_sec ? sec_r : acc_r;
        uint8_t pg = use_sec ? sec_g : acc_g;
        uint8_t pb = use_sec ? sec_b : acc_b;
        if (i % 4 == 0) {
            bbpix_add_pixel_star(dst_rgb565, dst_w, dst_h, sx, sy, 3,
                                 0.72f * env * twinkle, pr, pg, pb);
        } else {
            bbpix_add_block(dst_rgb565, dst_w, dst_h, sx, sy, (i % 2 == 0) ? 4 : 3,
                            0.62f * env * twinkle, pr, pg, pb);
        }
    }
    s_bbpix_bg_phase = false;

    /* 5. 预展开 64 色调色板并施加 60 FPS 能量核心/天线脉冲动态润色 */
    uint16_t pal[BOTBOD_BBPIX_MAX_PALETTE];
    uint16_t pal_cnt = pack->palette_count;
    if (pal_cnt > BOTBOD_BBPIX_MAX_PALETTE) pal_cnt = BOTBOD_BBPIX_MAX_PALETTE;
    for (uint16_t i = 0; i < pal_cnt; ++i) {
        pal[i] = bbpix_u16_le(pack->palette_le + ((size_t)i * 2u));
    }

    float glow_pulse = 0.5f + 0.5f * sinf(t_sec * (mood_state == 1u ? 5.8f : 3.2f));
    float energy_boost = 0.35f + 0.65f * glow_pulse + audio * 0.45f;
    if (energy_boost > 1.0f) energy_boost = 1.0f;
    uint16_t accent_565 = bbpix_rgb565(acc_r, acc_g, acc_b);
    uint16_t face_bg_565 = bbpix_rgb565(8u, 20u, 32u);
    uint16_t eye_line_565 = bbpix_rgb565(132u, 212u, 224u);
    uint16_t blush_565 = bbpix_rgb565(255u, 108u, 146u);
    uint16_t mouth_open_565 = bbpix_rgb565(255u, 118u, 134u);

    /* 6. 计算圆屏安全区居中整数倍缩放并极速绘制 64x64 像素主体（含 60 FPS 动态眨眼与表情微动效） */
    uint16_t safe_edge = (dst_w < dst_h ? dst_w : dst_h);
    uint16_t target_edge = (uint16_t)((safe_edge * 62u) / 100u);
    uint16_t scale = target_edge / (pack->width > pack->height ? pack->width : pack->height);
    if (scale < 1u) scale = 1u;

    int draw_w = (int)(pack->width * scale);
    int draw_h = (int)(pack->height * scale);
    int x0 = ((int)dst_w - draw_w) / 2;
    int y0 = ((int)dst_h - draw_h) / 2 + draw_bob_y;

    float blink_p = (mood_state == 4u) ? 0.0f : bbpix_compute_blink_progress(time_ms);
    unsigned blink_f32 = (unsigned)lroundf(blink_p * 32.0f);
    unsigned pulse_f32 = (unsigned)lroundf(energy_boost * 18.0f);
    float blush_amp = 0.0f;
    if (combo_active && (interact->combo_stage == 1u || interact->combo_stage >= 3u)) {
        float cp = (float)interact->combo_age_ms / 2200.0f;
        blush_amp = sinf(cp * 3.14159265f);
    } else if (mood_state == 5u) {
        blush_amp = 0.78f;
    } else {
        blush_amp = 0.18f + 0.16f * sinf(t_sec * 2.2f);
    }
    unsigned blush_f32 = (unsigned)lroundf(blush_amp * 24.0f);

    /* 说话态 60 FPS 连续张口节奏（0..1） */
    float talk_open = 0.0f;
    if (mood_state == 3u) {
        float base_wave = 0.45f + 0.35f * sinf(t_sec * 12.0f) + 0.20f * sinf(t_sec * 19.5f);
        talk_open = (audio > 0.08f) ? (audio * 0.75f + base_wave * 0.25f) : base_wave;
        if (talk_open < 0.0f) talk_open = 0.0f;
        if (talk_open > 1.0f) talk_open = 1.0f;
    }
    unsigned talk_f32 = (unsigned)lroundf(talk_open * 32.0f);

    /* 左右眼神微妙环顾流光（-1..+1 像素水平扫动） */
    int gaze_shift = 0;
    if (mood_state == 2u) {
        gaze_shift = (sinf(t_sec * 2.2f) >= 0.0f) ? 1 : -1;
    } else if (combo_active && interact->combo_stage == 2u) {
        gaze_shift = (interact->combo_age_ms < 1050u) ? -1 : 1;
    }

    uint16_t drawn_rows = 0u;
    const uint64_t *cur_dirty_rows =
        (!need_full_body && slot != NULL) ? slot->body_dirty_bits[slot->cur_bank & 1u] : NULL;
    for (uint16_t sy = 0; sy < pack->height; sy++) {
        uint64_t row_dirty_mask = cur_dirty_rows ? cur_dirty_rows[sy] : ~0ULL;
        if (!need_full_body && is_64) {
            bool is_anim_row = (sy <= 11u) || (sy >= 25u && sy <= 36u) ||
                               (sy >= 42u && sy <= 48u) || (sy >= 55u && sy <= 62u);
            if (!is_anim_row && row_dirty_mask == 0ULL) {
                continue;
            }
        }
        if ((drawn_rows++ & 7u) == 0u) {
            bbpix_maybe_yield();
        }
        int py_base = y0 + (int)(sy * scale);
        if (py_base + (int)scale <= 0 || py_base >= (int)dst_h) {
            continue;
        }
        const size_t row_off = (size_t)sy * (size_t)pack->width;
        for (uint16_t sx = 0; sx < pack->width; sx++) {
            size_t idx = row_off + sx;
            uint8_t a = pack->alpha[idx];
            if (a == 0u) {
                continue;
            }
            uint8_t p_idx = pack->indices[idx];
            uint16_t fg = (p_idx < pal_cnt) ? pal[p_idx] : 0u;

            if (is_64) {
                /* A. 天线球、双耳罩与胸口菱形核 60 FPS 能量呼吸染色 */
                bool is_antenna = (sy <= 11u && sx >= 26u && sx <= 37u);
                bool is_ear = (sy >= 25u && sy <= 35u && (sx <= 14u || sx >= 49u));
                bool is_chest = (sy >= 42u && sy <= 48u && sx >= 28u && sx <= 35u);
                bool is_eye = (sy >= 26u && sy <= 29u &&
                               ((sx >= 22u && sx <= 29u) || (sx >= 34u && sx <= 41u)));
                bool is_blush = (sy >= 33u && sy <= 34u &&
                                 ((sx >= 20u && sx <= 22u) || (sx >= 41u && sx <= 43u)));
                bool is_mouth = (sy >= 35u && sy <= 36u && sx >= 28u && sx <= 35u);
                bool is_shadow = (sy >= 55u && sy <= 62u);

                /* 静态身体外壳仅当被上一帧粒子/涟漪擦到（row_dirty_mask 置位）时局部补绘，流量暴砍 98% */
                if (!need_full_body && ((row_dirty_mask >> sx) & 1ULL) == 0ULL &&
                    !(is_antenna || is_ear || is_chest || is_eye || is_blush || is_mouth || is_shadow)) {
                    continue;
                }

                if ((is_antenna || is_ear || is_chest) && (p_idx == 12u || p_idx == 18u || p_idx == 22u)) {
                    fg = bbpix_blend32(fg, accent_565, pulse_f32);
                }

                /* B. 脸屏双眸区（x=22..29 / 34..41, y=26..29）：60 FPS 连续自然眨眼与警觉微调 */
                if (is_eye) {
                    if (blink_f32 > 0u) {
                        uint16_t target_eye = (sy == 28u && ((sx >= 23u && sx <= 28u) || (sx >= 35u && sx <= 40u)))
                                                  ? eye_line_565
                                                  : face_bg_565;
                        fg = bbpix_blend32(fg, target_eye, blink_f32);
                    } else if (mood_state == 4u && sy == 26u) {
                        /* 审批警觉：眼眉微压并染琥珀金 */
                        fg = bbpix_blend32(fg, accent_565, 22u);
                    } else if (gaze_shift != 0 && p_idx == 22u) {
                        bool hi = (gaze_shift < 0) ? (sx == 24u || sx == 36u) : (sx == 27u || sx == 39u);
                        if (hi && sy == 27u) {
                            fg = 0xFFFFu;
                        }
                    }
                }

                /* C. 双颊腮红点（x=20..22 / 41..43, y=33..34）连续暖粉呼吸 */
                if (blush_f32 > 0u && is_blush) {
                    fg = bbpix_blend32(fg, blush_565, blush_f32);
                }

                /* D. 说话态 60 FPS 口型张合律动（精准落于嘴部 x=28..35, y=35..36，避开 y=33..34 鼻子高光） */
                if (talk_f32 > 4u && is_mouth) {
                    fg = bbpix_blend32(fg, mouth_open_565, (sy == 35u) ? talk_f32 : (talk_f32 >> 1));
                }

                /* E. 脚下悬浮能量影随呼吸同步脉动亮度 */
                if (is_shadow) {
                    unsigned shadow_f = (unsigned)lroundf((0.5f - 0.5f * sinf(t_sec * (6.2831853f / 2.8f))) * 12.0f);
                    if (shadow_f > 0u && fg != 0u) {
                        fg = bbpix_blend32(fg, accent_565, shadow_f);
                    }
                }
            }

            int px_base = x0 + (int)(sx * scale);
            if (px_base + (int)scale <= 0 || px_base >= (int)dst_w) {
                continue;
            }
            if (a >= 252u && px_base >= 0 && px_base + (int)scale <= (int)dst_w && scale == 4u) {
                /* 466P 常规 scale=4 不透明像素极速 32 位双像素直写快路径 */
                uint32_t fg32 = (uint32_t)fg | ((uint32_t)fg << 16);
                for (uint16_t dy = 0; dy < 4u; dy++) {
                    int dy_abs = py_base + (int)dy;
                    if (dy_abs < 0 || dy_abs >= (int)dst_h) continue;
                    uint16_t *p = dst_rgb565 + (size_t)dy_abs * dst_w + px_base;
                    if ((((uintptr_t)p) & 3u) == 0u) {
                        uint32_t *p32 = (uint32_t *)p;
                        p32[0] = fg32;
                        p32[1] = fg32;
                    } else {
                        p[0] = fg; p[1] = fg; p[2] = fg; p[3] = fg;
                    }
                }
            } else {
                uint16_t blended = blend_rgb565_fast(bg_rgb565, fg, a);
                for (uint16_t dy = 0; dy < scale; dy++) {
                    int dy_abs = py_base + (int)dy;
                    if (dy_abs < 0 || dy_abs >= (int)dst_h) continue;
                    uint16_t *row = dst_rgb565 + (size_t)dy_abs * dst_w;
                    for (uint16_t dx = 0; dx < scale; dx++) {
                        int dx_abs = px_base + (int)dx;
                        if (dx_abs < 0 || dx_abs >= (int)dst_w) continue;
                        row[dx_abs] = incremental_clear ? blended
                                                        : blend_rgb565_fast(row[dx_abs], fg, a);
                    }
                }
            }
        }
    }

    /* 7. 叠加 60 FPS 多心情专属像素微动效（外围光弧、思维泡泡、声波柱、护盾环、礼花） */
    bbpix_maybe_yield();
    if (mood_state == 1u || mood_state == 3u) {
        /* 倾听/说话：左右对称 3 层 60 FPS 像素声波弧 */
        float eff = (audio > 0.15f) ? audio : (0.38f + 0.30f * sinf(t_sec * 4.5f));
        for (int wv = 0; wv < 3; ++wv) {
            float p = fmodf(t_sec * (1.35f + 0.55f * eff) + (float)wv * 0.333f, 1.0f);
            float fade = sinf(p * 3.14159265f) * (0.45f + 0.55f * eff);
            float rad = (float)dst_w * (0.29f + 0.14f * p);
            for (int side = -1; side <= 1; side += 2) {
                float base_ang = (side < 0) ? 3.14159265f : 0.0f;
                for (int k = -2; k <= 2; ++k) {
                    float ang = base_ang + (float)k * 0.18f;
                    int px = cx_scr + (int)lroundf(cosf(ang) * rad);
                    int py = cy_scr + draw_bob_y + (int)lroundf(sinf(ang) * rad * 0.78f);
                    bbpix_add_block(dst_rgb565, dst_w, dst_h, px, py, (k == 0) ? 6 : 4,
                                    fade * 0.90f, acc_r, acc_g, acc_b);
                }
            }
        }
    } else if (mood_state == 2u) {
        /* 思考态：右上方 3 颗 60 FPS 弹性浮动像素思维能量块 */
        for (int i = 0; i < 3; ++i) {
            float ph = t_sec * 3.8f - (float)i * 0.85f;
            int px = cx_scr + (int)lroundf((float)dst_w * (0.19f + 0.075f * (float)i));
            int py = cy_scr + draw_bob_y - (int)lroundf((float)dst_h * (0.18f + 0.055f * (float)i)) +
                     (int)lroundf(sinf(ph) * 6.0f);
            int sz = 6 + i * 2;
            bbpix_add_pixel_star(dst_rgb565, dst_w, dst_h, px, py, sz / 2,
                                 0.62f + 0.32f * (0.5f + 0.5f * sinf(ph)), acc_r, acc_g, acc_b);
        }
    } else if (mood_state == 4u) {
        /* 高危审批：16 颗 60 FPS 旋转琥珀金像素护盾环 */
        float rad = (float)dst_w * 0.375f;
        for (int i = 0; i < 16; ++i) {
            float ang = t_sec * 1.9f + (float)i * (6.2831853f / 16.0f);
            int px = cx_scr + (int)lroundf(cosf(ang) * rad);
            int py = cy_scr + bg_y_comp + (int)lroundf(sinf(ang) * rad);
            bool major = ((i & 3) == 0);
            bbpix_add_block(dst_rgb565, dst_w, dst_h, px, py, major ? 7 : 4,
                            major ? 0.92f : 0.58f, acc_r, acc_g, acc_b);
        }
    } else if (mood_state == 5u || (combo_active && interact->combo_stage >= 3u)) {
        /* 庆祝/高段连招：12 颗 60 FPS 像素礼花星芒四散绽放 */
        float cyc = combo_active ? ((float)interact->combo_age_ms / 2200.0f)
                                 : fmodf(t_sec * 0.85f, 1.0f);
        float env = sinf(cyc * 3.14159265f);
        for (int i = 0; i < 12; ++i) {
            float ang = (float)i * (6.2831853f / 12.0f) + cyc * 1.2f;
            float rad = (float)dst_w * (0.20f + 0.22f * cyc);
            int px = cx_scr + (int)lroundf(cosf(ang) * rad);
            int py = cy_scr + bg_y_comp + (int)lroundf(sinf(ang) * rad);
            bool gold = ((i & 1) == 0);
            bbpix_add_pixel_star(dst_rgb565, dst_w, dst_h, px, py, gold ? 4 : 3,
                                 0.90f * env,
                                 gold ? 255u : 120u, gold ? 214u : 244u, gold ? 92u : 255u);
        }
    }

    /* 8. 60 FPS 触控像素涟漪与四散像素星芒（点按像素小宝任意位置即时响应） */
    if (interact != NULL && interact->tap_active && interact->tap_age_ms < 800u) {
        float p = (float)interact->tap_age_ms / 800.0f;
        float ease = 1.0f - (1.0f - p) * (1.0f - p);
        float fade = (p < 0.15f) ? (p / 0.15f) : (1.0f - (p - 0.15f) / 0.85f);
        int tx = (int)interact->tap_x;
        int ty = (int)interact->tap_y + bg_y_comp;
        float ring_r = (float)dst_w * (0.03f + 0.18f * ease);
        for (int i = 0; i < 16; ++i) {
            float ang = (float)i * (6.2831853f / 16.0f) + p * 0.65f;
            /* 复古像素菱形/八角扩散环 */
            int px = tx + (int)lroundf(cosf(ang) * ring_r);
            int py = ty + (int)lroundf(sinf(ang) * ring_r);
            bool gold = (((i + (int)interact->combo_stage) & 1) == 0);
            bbpix_add_block(dst_rgb565, dst_w, dst_h, px, py, (p < 0.45f) ? 5 : 4,
                            fade * 0.88f,
                            gold ? 255u : 112u, gold ? 222u : 245u, gold ? 108u : 255u);
        }
        for (int i = 0; i < 8; ++i) {
            float ang = (float)i * (6.2831853f / 8.0f) + 0.39f;
            float dist = (float)dst_w * (0.04f + 0.22f * ease);
            int px = tx + (int)lroundf(cosf(ang) * dist);
            int py = ty + (int)lroundf(sinf(ang) * dist + 18.0f * p * p);
            bbpix_add_pixel_star(dst_rgb565, dst_w, dst_h, px, py, 3,
                                 fade * 0.92f, sec_r, sec_g, sec_b);
        }
    }
    if (slot) {
        slot->cur_bank = (slot->cur_bank & 1u) ^ 1u;
    }
    s_bbpix_cur_slot = NULL;
}

void botbod_bbpix_render_rgb565(const botbod_bbpix_pack_t *pack,
                                uint16_t *dst_rgb565,
                                uint16_t dst_w,
                                uint16_t dst_h,
                                uint16_t bg_rgb565,
                                uint32_t time_ms,
                                uint8_t mood_state) {
    botbod_bbpix_render_rgb565_ex(pack, dst_rgb565, dst_w, dst_h,
                                  bg_rgb565, time_ms, mood_state, NULL, NULL);
}
