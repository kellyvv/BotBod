/*
 * Copyright (c) BotBod Contributors
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 */

#include "botbod_bbhd_engine.h"

#include <math.h>
#include <string.h>

#ifdef ESP_PLATFORM
#include "esp_heap_caps.h"
#else
#include <stdlib.h>
#endif

/* ---------------- 60 FPS 稀疏差分热区边表（零修改公开结构体 ABI，ESP32 全驻留 PSRAM） ---------------- */

typedef struct {
    uint16_t base_px;
    uint16_t layer_px;
} bbhd_diff_pair_t;

typedef struct {
    const botbod_bbhd_engine_t *eng;
    const uint16_t *layer_rgb565;
    const uint16_t *base_rgb565;
    uint32_t *spans; /* 打包 (y:10 | x0:10 | len:12)，4 字节/段 */
    bbhd_diff_pair_t *pairs;
    uint32_t span_count;
    uint32_t pair_count;
} bbhd_sparse_diff_t;

#define BBHD_MAX_FX_RECTS 112u

typedef struct {
    uint16_t x0;
    uint16_t y0;
    uint16_t x1;
    uint16_t y1;
} bbhd_small_rect_t;

typedef struct {
    bbhd_small_rect_t *rects;
    uint8_t count;
} bbhd_fx_rect_list_t;

typedef struct {
    const botbod_bbhd_surface_state_t *surf;
    const uint16_t *dst_ptr;
    uint8_t base_idx;
    uint8_t layer_cnt;
    uint8_t layers[3];
    bool all_sparse;
    bool fx_list_valid;
    bbhd_fx_rect_list_t fx_list;
} bbhd_surf_sparse_track_t;

/* 两张基准底图（BASE_MASTER <-> BASE_WAKING）双向差异跨度表（仅存 4B/span ~12KB，零 pairs 占用，热切流量砍 74%） */
typedef struct {
    const botbod_bbhd_engine_t *eng;
    const uint16_t *base0;
    const uint16_t *base1;
    uint16_t height;
    uint32_t *spans;
    uint32_t span_count;
} bbhd_base_diff_spans_t;

static bbhd_small_rect_t *s_fx_rect_pool = NULL;
static bbhd_fx_rect_list_t s_scratch_fx_list;
static bbhd_fx_rect_list_t *s_cur_fx_list = NULL;
static bbhd_base_diff_spans_t s_base_diff;

static inline void bbhd_fx_list_add(uint16_t x0, uint16_t y0, uint16_t x1, uint16_t y1) {
    bbhd_fx_rect_list_t *fl = s_cur_fx_list;
    if (!fl || !fl->rects || x0 >= x1 || y0 >= y1) {
        return;
    }
    /* 若新小框已被现有框完全包含（如内层星核落在外层星核内），直接跳过避免重复复原 */
    for (uint8_t i = 0u; i < fl->count; ++i) {
        const bbhd_small_rect_t *r = &fl->rects[i];
        if (x0 >= r->x0 && y0 >= r->y0 && x1 <= r->x1 && y1 <= r->y1) {
            return;
        }
    }
    if (fl->count < BBHD_MAX_FX_RECTS) {
        bbhd_small_rect_t *r = &fl->rects[fl->count++];
        r->x0 = x0;
        r->y0 = y0;
        r->x1 = x1;
        r->y1 = y1;
    } else {
        bbhd_small_rect_t *last = &fl->rects[BBHD_MAX_FX_RECTS - 1u];
        if (x0 < last->x0) last->x0 = x0;
        if (y0 < last->y0) last->y0 = y0;
        if (x1 > last->x1) last->x1 = x1;
        if (y1 > last->y1) last->y1 = y1;
    }
}

#define BBHD_PACK_SPAN(y, x0, len) \
    ((((uint32_t)(y) & 0x3FFu) << 22) | (((uint32_t)(x0) & 0x3FFu) << 12) | ((uint32_t)(len) & 0xFFFu))
#define BBHD_SPAN_Y(s)   ((uint16_t)(((s) >> 22) & 0x3FFu))
#define BBHD_SPAN_X0(s)  ((uint16_t)(((s) >> 12) & 0x3FFu))
#define BBHD_SPAN_LEN(s) ((uint16_t)((s) & 0xFFFu))

static bbhd_sparse_diff_t s_sparse_diffs[BOTBOD_BBHD_LAYER_COUNT];
static bbhd_surf_sparse_track_t s_surf_tracks[2];

static void *bbhd_aux_alloc(size_t count, size_t elem_size) {
    if (count == 0u || elem_size == 0u) {
        return NULL;
    }
#ifdef ESP_PLATFORM
    return heap_caps_aligned_calloc(16u, count, elem_size,
                                    MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
#else
    return calloc(count, elem_size);
#endif
}

static void bbhd_aux_free(void *ptr) {
    if (!ptr) {
        return;
    }
#ifdef ESP_PLATFORM
    heap_caps_free(ptr);
#else
    free(ptr);
#endif
}

static bbhd_small_rect_t *bbhd_fx_pool_slot(size_t slot_idx) {
    if (slot_idx >= 3u) {
        return NULL;
    }
    if (!s_fx_rect_pool) {
        s_fx_rect_pool = (bbhd_small_rect_t *)bbhd_aux_alloc(
            3u * BBHD_MAX_FX_RECTS, sizeof(bbhd_small_rect_t));
    }
    if (!s_fx_rect_pool) {
        return NULL;
    }
    return s_fx_rect_pool + slot_idx * BBHD_MAX_FX_RECTS;
}

static void bbhd_surf_track_invalidate_all(void) {
    memset(s_surf_tracks, 0, sizeof(s_surf_tracks));
}

static void bbhd_surf_track_invalidate(const botbod_bbhd_surface_state_t *surf) {
    if (!surf) {
        return;
    }
    for (size_t i = 0; i < 2u; ++i) {
        if (s_surf_tracks[i].surf == surf) {
            memset(&s_surf_tracks[i], 0, sizeof(s_surf_tracks[i]));
        }
    }
}

static bbhd_surf_sparse_track_t *bbhd_surf_track_get(const botbod_bbhd_surface_state_t *surf) {
    if (!surf) {
        return NULL;
    }
    for (size_t i = 0; i < 2u; ++i) {
        if (s_surf_tracks[i].surf == surf) {
            return &s_surf_tracks[i];
        }
    }
    for (size_t i = 0; i < 2u; ++i) {
        if (s_surf_tracks[i].surf == NULL) {
            s_surf_tracks[i].surf = surf;
            return &s_surf_tracks[i];
        }
    }
    memset(&s_surf_tracks[0], 0, sizeof(s_surf_tracks[0]));
    s_surf_tracks[0].surf = surf;
    return &s_surf_tracks[0];
}

static void bbhd_base_diff_free(void) {
    if (s_base_diff.spans) {
        bbhd_aux_free(s_base_diff.spans);
    }
    memset(&s_base_diff, 0, sizeof(s_base_diff));
}

static void bbhd_build_base_diff_spans(botbod_bbhd_engine_t *eng) {
    if (!eng) {
        return;
    }
    const uint16_t *b0 = eng->layers[BOTBOD_BBHD_LAYER_BASE_MASTER].rgb565;
    uint16_t *b1 = eng->layers[BOTBOD_BBHD_LAYER_BASE_WAKING].rgb565;
    if (!b0 || !b1 || eng->width == 0u || eng->height == 0u) {
        return;
    }
    bbhd_base_diff_free();
    const uint16_t w = eng->width;
    const uint16_t h = eng->height;

    /* 仅在按需热缓存路径对 BASE_WAKING 做 ±1 LSB 噪点归一化（归并静止毛发噪点，热切流量暴降 74%） */
    for (uint16_t y = 0u; y < h; ++y) {
        const uint16_t *r0 = b0 + (size_t)y * w;
        uint16_t *r1 = b1 + (size_t)y * w;
        for (uint16_t x = 0u; x < w; ++x) {
            uint16_t a = r0[x];
            uint16_t b = r1[x];
            if (a == b) continue;
            int dr = (int)(a >> 11) - (int)(b >> 11);
            int dg = (int)((a >> 5) & 63u) - (int)((b >> 5) & 63u);
            int db = (int)(a & 31u) - (int)(b & 31u);
            if (dr >= -1 && dr <= 1 && dg >= -2 && dg <= 2 && db >= -1 && db <= 1) {
                r1[x] = a;
            }
        }
    }

    /* 第一遍统计合并间隙<=4 后的差异跨度数 */
    uint32_t sc = 0u;
    for (uint16_t y = 0u; y < h; ++y) {
        const uint16_t *r0 = b0 + (size_t)y * w;
        const uint16_t *r1 = b1 + (size_t)y * w;
        uint16_t x = 0u;
        while (x < w) {
            if (r0[x] == r1[x]) {
                x++;
                continue;
            }
            uint16_t ex = (uint16_t)(x + 1u);
            x++;
            while (x < w) {
                if (r0[x] != r1[x]) {
                    ex = (uint16_t)(x + 1u);
                    x++;
                } else {
                    uint16_t look = 1u;
                    while (look <= 4u && (uint32_t)x + look < w && r0[x + look] == r1[x + look]) {
                        look++;
                    }
                    if (look <= 4u && (uint32_t)x + look < w) {
                        x = (uint16_t)(x + look + 1u);
                        ex = x;
                    } else {
                        break;
                    }
                }
            }
            (void)ex;
            sc++;
        }
    }
    if (sc == 0u) {
        return;
    }
    uint32_t *spans = (uint32_t *)bbhd_aux_alloc(sc, sizeof(uint32_t));
    if (!spans) {
        return;
    }
    uint32_t si = 0u;
    for (uint16_t y = 0u; y < h; ++y) {
        const uint16_t *r0 = b0 + (size_t)y * w;
        const uint16_t *r1 = b1 + (size_t)y * w;
        uint16_t x = 0u;
        while (x < w) {
            if (r0[x] == r1[x]) {
                x++;
                continue;
            }
            uint16_t sx = x;
            uint16_t ex = (uint16_t)(x + 1u);
            x++;
            while (x < w) {
                if (r0[x] != r1[x]) {
                    ex = (uint16_t)(x + 1u);
                    x++;
                } else {
                    uint16_t look = 1u;
                    while (look <= 4u && (uint32_t)x + look < w && r0[x + look] == r1[x + look]) {
                        look++;
                    }
                    if (look <= 4u && (uint32_t)x + look < w) {
                        x = (uint16_t)(x + look + 1u);
                        ex = x;
                    } else {
                        break;
                    }
                }
            }
            spans[si++] = BBHD_PACK_SPAN(y, sx, (uint16_t)(ex - sx));
        }
    }
    s_base_diff.eng = eng;
    s_base_diff.base0 = b0;
    s_base_diff.base1 = b1;
    s_base_diff.height = h;
    s_base_diff.spans = spans;
    s_base_diff.span_count = si;
}

static void bbhd_sparse_free_slot(uint16_t lid) {
    if (lid >= BOTBOD_BBHD_LAYER_COUNT) {
        return;
    }
    bbhd_sparse_diff_t *sd = &s_sparse_diffs[lid];
    if (sd->spans) {
        bbhd_aux_free(sd->spans);
    }
    if (sd->pairs) {
        bbhd_aux_free(sd->pairs);
    }
    memset(sd, 0, sizeof(*sd));
}

static void bbhd_sparse_free_for_eng(const botbod_bbhd_engine_t *eng) {
    if (!eng) {
        return;
    }
    for (uint16_t lid = 0; lid < BOTBOD_BBHD_LAYER_COUNT; ++lid) {
        if (s_sparse_diffs[lid].eng == eng) {
            bbhd_sparse_free_slot(lid);
        }
    }
    if (s_base_diff.eng == eng) {
        bbhd_base_diff_free();
    }
    bbhd_surf_track_invalidate_all();
    bool any_active = (s_base_diff.eng != NULL);
    for (uint16_t lid = 0; !any_active && lid < BOTBOD_BBHD_LAYER_COUNT; ++lid) {
        if (s_sparse_diffs[lid].eng != NULL) {
            any_active = true;
        }
    }
    if (!any_active && s_fx_rect_pool != NULL) {
        bbhd_aux_free(s_fx_rect_pool);
        s_fx_rect_pool = NULL;
        s_scratch_fx_list.rects = NULL;
        s_scratch_fx_list.count = 0u;
    }
}

static const bbhd_sparse_diff_t *bbhd_sparse_get(const botbod_bbhd_engine_t *eng,
                                                 uint16_t lid,
                                                 const uint16_t *base_px) {
    if (!eng || !base_px || lid >= BOTBOD_BBHD_LAYER_COUNT) {
        return NULL;
    }
    const bbhd_sparse_diff_t *sd = &s_sparse_diffs[lid];
    if (sd->eng == eng && sd->layer_rgb565 == eng->layers[lid].rgb565 &&
        sd->base_rgb565 == base_px && sd->spans != NULL && sd->pairs != NULL &&
        sd->span_count > 0u) {
        return sd;
    }
    return NULL;
}

static void bbhd_build_layer_sparse_diff(const botbod_bbhd_engine_t *eng,
                                         uint16_t lid, uint16_t base_lid) {
    if (!eng || lid < 2u || lid >= BOTBOD_BBHD_LAYER_COUNT ||
        base_lid >= BOTBOD_BBHD_LAYER_COUNT) {
        return;
    }
    bbhd_sparse_free_slot(lid);
    const botbod_bbhd_decoded_layer_t *slot = &eng->layers[lid];
    const uint16_t *base_px = eng->layers[base_lid].rgb565;
    if (!slot->rgb565 || !base_px || slot->w == 0u || slot->h == 0u) {
        return;
    }
    const uint16_t full_w = eng->width;
    const uint16_t lw = slot->w;
    const uint16_t lh = slot->h;

    /* 第一遍统计合并间隙<=2 后的跨度数与像素对总数 */
    uint32_t span_cnt = 0u;
    uint32_t pair_cnt = 0u;
    for (uint16_t ry = 0u; ry < lh; ++ry) {
        const uint16_t *brow = base_px + (size_t)(slot->y + ry) * full_w + slot->x;
        const uint16_t *srow = slot->rgb565 + (size_t)ry * lw;
        uint16_t rx = 0u;
        while (rx < lw) {
            if (brow[rx] == srow[rx]) {
                rx++;
                continue;
            }
            uint16_t sx = rx;
            uint16_t ex = (uint16_t)(rx + 1u);
            rx++;
            while (rx < lw) {
                if (brow[rx] != srow[rx]) {
                    ex = (uint16_t)(rx + 1u);
                    rx++;
                } else if (rx + 1u < lw && brow[rx + 1u] != srow[rx + 1u]) {
                    ex = (uint16_t)(rx + 2u);
                    rx += 2u;
                } else if (rx + 2u < lw && brow[rx + 2u] != srow[rx + 2u]) {
                    ex = (uint16_t)(rx + 3u);
                    rx += 3u;
                } else {
                    break;
                }
            }
            span_cnt++;
            pair_cnt += (uint32_t)(ex - sx);
        }
    }

    size_t area = (size_t)lw * (size_t)lh;
    if (span_cnt == 0u || pair_cnt == 0u || (size_t)pair_cnt > (area * 6u) / 10u) {
        return;
    }

    uint32_t *spans = (uint32_t *)bbhd_aux_alloc(span_cnt, sizeof(uint32_t));
    bbhd_diff_pair_t *pairs = (bbhd_diff_pair_t *)bbhd_aux_alloc(pair_cnt, sizeof(bbhd_diff_pair_t));
    if (!spans || !pairs) {
        bbhd_aux_free(spans);
        bbhd_aux_free(pairs);
        return;
    }

    /* 第二遍紧凑写入跨度与相邻 (base_px, layer_px) 对，便于单流顺序读 */
    uint32_t si = 0u;
    uint32_t pi = 0u;
    for (uint16_t ry = 0u; ry < lh; ++ry) {
        uint16_t abs_y = (uint16_t)(slot->y + ry);
        const uint16_t *brow = base_px + (size_t)abs_y * full_w + slot->x;
        const uint16_t *srow = slot->rgb565 + (size_t)ry * lw;
        uint16_t rx = 0u;
        while (rx < lw) {
            if (brow[rx] == srow[rx]) {
                rx++;
                continue;
            }
            uint16_t sx = rx;
            uint16_t ex = (uint16_t)(rx + 1u);
            rx++;
            while (rx < lw) {
                if (brow[rx] != srow[rx]) {
                    ex = (uint16_t)(rx + 1u);
                    rx++;
                } else if (rx + 1u < lw && brow[rx + 1u] != srow[rx + 1u]) {
                    ex = (uint16_t)(rx + 2u);
                    rx += 2u;
                } else if (rx + 2u < lw && brow[rx + 2u] != srow[rx + 2u]) {
                    ex = (uint16_t)(rx + 3u);
                    rx += 3u;
                } else {
                    break;
                }
            }
            uint16_t len = (uint16_t)(ex - sx);
            spans[si++] = BBHD_PACK_SPAN(abs_y, (uint16_t)(slot->x + sx), len);
            for (uint16_t k = 0u; k < len; ++k) {
                pairs[pi].base_px = brow[sx + k];
                pairs[pi].layer_px = srow[sx + k];
                pi++;
            }
        }
    }

    bbhd_sparse_diff_t *sd = &s_sparse_diffs[lid];
    sd->eng = eng;
    sd->layer_rgb565 = slot->rgb565;
    sd->base_rgb565 = base_px;
    sd->spans = spans;
    sd->pairs = pairs;
    sd->span_count = si;
    sd->pair_count = pi;
}

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

static uint16_t read_u16_le(const uint8_t *p) {
    return (uint16_t)((uint16_t)p[0] | ((uint16_t)p[1] << 8));
}

static uint32_t read_u32_le(const uint8_t *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) |
           ((uint32_t)p[3] << 24);
}

uint32_t botbod_bbhd_crc32(const void *data, size_t size) {
    const uint8_t *p = (const uint8_t *)data;
    uint32_t crc = ~0u;
    for (size_t i = 0; i < size; i++) {
        crc ^= p[i];
        for (int b = 0; b < 8; b++) {
            crc = (crc >> 1) ^ (0xedb88320u & (0u - (crc & 1u)));
        }
    }
    return ~crc;
}

bool botbod_bbhd_is_magic(const uint8_t *data, size_t size) {
    return data != NULL && size >= BOTBOD_BBHD_HEADER_BYTES &&
           memcmp(data, BOTBOD_BBHD_MAGIC, BOTBOD_BBHD_MAGIC_LEN) == 0;
}

bool botbod_bbhd_parse_pack(const uint8_t *data, size_t size,
                            botbod_bbhd_pack_t *out) {
    if (!data || !out || size < BOTBOD_BBHD_HEADER_BYTES ||
        size > BOTBOD_BBHD_MAX_PACK_BYTES) {
        return false;
    }
    if (!botbod_bbhd_is_magic(data, size)) {
        return false;
    }
    if (read_u32_le(data + 8) != size) {
        return false;
    }
    if (botbod_bbhd_crc32(data, 60u) != read_u32_le(data + 60)) {
        return false;
    }
    if (botbod_bbhd_crc32(data + BOTBOD_BBHD_HEADER_BYTES,
                          size - BOTBOD_BBHD_HEADER_BYTES) !=
        read_u32_le(data + 24)) {
        return false;
    }

    uint16_t width = read_u16_le(data + 12);
    uint16_t height = read_u16_le(data + 14);
    uint16_t fps = read_u16_le(data + 16);
    uint16_t layer_count = read_u16_le(data + 18);
    uint32_t coverage = read_u32_le(data + 20);

    if (width == 0 || height == 0 || width > BOTBOD_BBHD_MAX_EDGE ||
        height > BOTBOD_BBHD_MAX_EDGE || fps < 1u ||
        fps > BOTBOD_BBHD_MAX_FPS || layer_count == 0 ||
        layer_count > BOTBOD_BBHD_MAX_LAYERS) {
        return false;
    }

    botbod_bbhd_pack_t parsed;
    memset(&parsed, 0, sizeof(parsed));
    parsed.data = data;
    parsed.size = size;
    parsed.width = width;
    parsed.height = height;
    parsed.fps = fps;
    parsed.layer_count = layer_count;
    parsed.coverage = coverage;
    memcpy(parsed.source_sha256, data + 28, sizeof(parsed.source_sha256));

    uint32_t seen_layers = 0;
    size_t off = BOTBOD_BBHD_HEADER_BYTES;
    for (uint16_t i = 0; i < layer_count; i++) {
        if (size - off < BOTBOD_BBHD_LAYER_HDR_BYTES) {
            return false;
        }
        uint16_t lid = read_u16_le(data + off);
        uint16_t flags = read_u16_le(data + off + 2);
        uint16_t x = read_u16_le(data + off + 4);
        uint16_t y = read_u16_le(data + off + 6);
        uint16_t w = read_u16_le(data + off + 8);
        uint16_t h = read_u16_le(data + off + 10);
        uint32_t wbytes = read_u32_le(data + off + 12);
        uint32_t wcrc = read_u32_le(data + off + 16);
        uint32_t reserved = read_u32_le(data + off + 20);
        off += BOTBOD_BBHD_LAYER_HDR_BYTES;

        if (lid >= BOTBOD_BBHD_LAYER_COUNT || reserved != 0u || w == 0 ||
            h == 0 || (uint32_t)x + w > width || (uint32_t)y + h > height ||
            wbytes < 12u || wbytes > size - off) {
            return false;
        }
        if ((seen_layers & (1u << lid)) != 0u) {
            return false;
        }
        if ((flags & BOTBOD_BBHD_FLAG_BASE_FULL) != 0u &&
            (x != 0 || y != 0 || w != width || h != height)) {
            return false;
        }
        if (botbod_bbhd_crc32(data + off, wbytes) != wcrc) {
            return false;
        }

        seen_layers |= (1u << lid);
        parsed.layers[i].layer_id = lid;
        parsed.layers[i].flags = flags;
        parsed.layers[i].x = x;
        parsed.layers[i].y = y;
        parsed.layers[i].w = w;
        parsed.layers[i].h = h;
        parsed.layers[i].webp_offset = (uint32_t)off;
        parsed.layers[i].webp_bytes = wbytes;
        parsed.layers[i].webp_crc32 = wcrc;
        off += wbytes;
    }

    /* 至少必须包含完整基准底图 BASE_MASTER */
    if (off != size ||
        (seen_layers & (1u << BOTBOD_BBHD_LAYER_BASE_MASTER)) == 0u) {
        return false;
    }

    *out = parsed;
    return true;
}

bool botbod_bbhd_engine_load(botbod_bbhd_engine_t *eng,
                             const botbod_bbhd_pack_t *pack,
                             botbod_bbhd_webp_decode_fn decode_fn,
                             botbod_bbhd_buffer_free_fn free_fn,
                             void *user_ctx) {
    if (!eng || !pack || !pack->data || !decode_fn || !free_fn) {
        return false;
    }
    botbod_bbhd_engine_unload(eng, free_fn, user_ctx);

    eng->width = pack->width;
    eng->height = pack->height;
    eng->fps = pack->fps;
    eng->coverage = pack->coverage;

    for (uint16_t i = 0; i < pack->layer_count; i++) {
        const botbod_bbhd_layer_desc_t *desc = &pack->layers[i];
        uint16_t *decoded = NULL;
        if (!decode_fn(pack->data + desc->webp_offset, desc->webp_bytes,
                       desc->w, desc->h, &decoded, user_ctx) ||
            decoded == NULL) {
            botbod_bbhd_engine_unload(eng, free_fn, user_ctx);
            return false;
        }
        botbod_bbhd_decoded_layer_t *slot = &eng->layers[desc->layer_id];
        slot->x = desc->x;
        slot->y = desc->y;
        slot->w = desc->w;
        slot->h = desc->h;
        slot->rgb565 = decoded;
    }

    if (!eng->layers[BOTBOD_BBHD_LAYER_BASE_MASTER].rgb565) {
        botbod_bbhd_engine_unload(eng, free_fn, user_ctx);
        return false;
    }
    eng->loaded = true;
    eng->smooth_level = 0.0f;
    eng->quiet_ms = 0u;
    eng->heard_voice = false;
    eng->last_time_ms = 0u;
    eng->last_state = BOTBOD_BBHD_STATE_IDLE;
    return true;
}

static const botbod_bbhd_layer_desc_t *find_pack_layer(
    const botbod_bbhd_pack_t *pack, uint16_t layer_id) {
    if (!pack) {
        return NULL;
    }
    for (uint16_t i = 0; i < pack->layer_count; i++) {
        if (pack->layers[i].layer_id == layer_id) {
            return &pack->layers[i];
        }
    }
    return NULL;
}

static size_t layer_buf_bytes(const botbod_bbhd_decoded_layer_t *slot) {
    if (!slot || !slot->rgb565) {
        return 0u;
    }
    return (size_t)slot->w * (size_t)slot->h * sizeof(uint16_t);
}

static void evict_single_layer(botbod_bbhd_engine_t *eng, uint16_t lid) {
    if (!eng || lid >= BOTBOD_BBHD_LAYER_COUNT) {
        return;
    }
    botbod_bbhd_decoded_layer_t *slot = &eng->layers[lid];
    if (s_sparse_diffs[lid].eng == eng) {
        bbhd_sparse_free_slot(lid);
    }
    /* 若底图被淘汰，必须同步失效所有依赖该底图的稀疏表与双底图差异表，防止悬空基准指针 */
    if (slot->rgb565 &&
        (lid == BOTBOD_BBHD_LAYER_BASE_MASTER || lid == BOTBOD_BBHD_LAYER_BASE_WAKING)) {
        for (uint16_t k = 2u; k < BOTBOD_BBHD_LAYER_COUNT; ++k) {
            if (s_sparse_diffs[k].eng == eng && s_sparse_diffs[k].base_rgb565 == slot->rgb565) {
                bbhd_sparse_free_slot(k);
            }
        }
        if (s_base_diff.eng == eng) {
            bbhd_base_diff_free();
        }
    }
    bbhd_surf_track_invalidate_all();
    if (slot->rgb565) {
        size_t bytes = layer_buf_bytes(slot);
        if (eng->free_fn) {
            eng->free_fn(slot->rgb565, eng->user_ctx);
        }
        if (eng->cache_used_bytes >= bytes) {
            eng->cache_used_bytes -= bytes;
        } else {
            eng->cache_used_bytes = 0u;
        }
    }
    memset(slot, 0, sizeof(*slot));
}

static uint32_t state_required_layer_mask(const botbod_bbhd_pack_t *pack,
                                          botbod_bbhd_state_t state) {
    switch (state) {
        case BOTBOD_BBHD_STATE_WAKING: {
            uint32_t m = 0u;
            if (find_pack_layer(pack, BOTBOD_BBHD_LAYER_BASE_WAKING)) {
                m |= (1u << BOTBOD_BBHD_LAYER_BASE_WAKING);
                if (find_pack_layer(pack, BOTBOD_BBHD_LAYER_WAKING_BLINK_HALF)) {
                    m |= (1u << BOTBOD_BBHD_LAYER_WAKING_BLINK_HALF);
                }
                if (find_pack_layer(pack, BOTBOD_BBHD_LAYER_WAKING_BLINK)) {
                    m |= (1u << BOTBOD_BBHD_LAYER_WAKING_BLINK);
                }
            } else {
                m |= (1u << BOTBOD_BBHD_LAYER_BASE_MASTER) |
                     (1u << BOTBOD_BBHD_LAYER_BLINK_HALF) |
                     (1u << BOTBOD_BBHD_LAYER_BLINK);
            }
            return m;
        }
        case BOTBOD_BBHD_STATE_WORKING:
            return (1u << BOTBOD_BBHD_LAYER_BASE_MASTER) |
                   (1u << BOTBOD_BBHD_LAYER_WORK_LEFT) |
                   (1u << BOTBOD_BBHD_LAYER_WORK_RIGHT) |
                   (1u << BOTBOD_BBHD_LAYER_BLINK_HALF) |
                   (1u << BOTBOD_BBHD_LAYER_BLINK);
        case BOTBOD_BBHD_STATE_SPEAKING:
            return (1u << BOTBOD_BBHD_LAYER_BASE_MASTER) |
                   (1u << BOTBOD_BBHD_LAYER_SMILE_DEEP) |
                   (1u << BOTBOD_BBHD_LAYER_SPEAK_OH) |
                   (1u << BOTBOD_BBHD_LAYER_SPEAK_AH) |
                   (1u << BOTBOD_BBHD_LAYER_BLINK_HALF) |
                   (1u << BOTBOD_BBHD_LAYER_BLINK);
        case BOTBOD_BBHD_STATE_APPROVAL:
            return (1u << BOTBOD_BBHD_LAYER_BASE_MASTER) |
                   (1u << BOTBOD_BBHD_LAYER_APPROVAL);
        case BOTBOD_BBHD_STATE_CELEBRATE:
            return (1u << BOTBOD_BBHD_LAYER_BASE_MASTER) |
                   (1u << BOTBOD_BBHD_LAYER_SMILE_DEEP) |
                   (1u << BOTBOD_BBHD_LAYER_BLINK_HALF) |
                   (1u << BOTBOD_BBHD_LAYER_CELEBRATE);
        default:
            return (1u << BOTBOD_BBHD_LAYER_BASE_MASTER) |
                   (1u << BOTBOD_BBHD_LAYER_SMILE_DEEP) |
                   (1u << BOTBOD_BBHD_LAYER_BLINK_HALF) |
                   (1u << BOTBOD_BBHD_LAYER_BLINK);
    }
}

bool botbod_bbhd_engine_attach(botbod_bbhd_engine_t *eng,
                               const botbod_bbhd_pack_t *pack,
                               botbod_bbhd_webp_decode_fn decode_fn,
                               botbod_bbhd_buffer_free_fn free_fn,
                               void *user_ctx, size_t cache_budget_bytes) {
    if (!eng || !pack || !pack->data || !decode_fn || !free_fn) {
        return false;
    }
    botbod_bbhd_engine_unload(eng, free_fn, user_ctx);

    eng->width = pack->width;
    eng->height = pack->height;
    eng->fps = pack->fps;
    eng->coverage = pack->coverage;
    eng->on_demand = true;
    eng->pack = pack;
    eng->decode_fn = decode_fn;
    eng->free_fn = free_fn;
    eng->user_ctx = user_ctx;
    eng->cache_budget_bytes =
        (cache_budget_bytes > 0u) ? cache_budget_bytes : (960u * 1024u);
    eng->cache_used_bytes = 0u;
    eng->loaded = true;
    eng->smooth_level = 0.0f;
    eng->quiet_ms = 0u;
    eng->heard_voice = false;
    eng->last_time_ms = 0u;
    eng->last_state = BOTBOD_BBHD_STATE_IDLE;

    /* 启动瞬间仅解码待机态所需图层（~656 KB），实现 0.2s 秒亮首帧 */
    if (!botbod_bbhd_engine_prepare_state(eng, BOTBOD_BBHD_STATE_IDLE)) {
        botbod_bbhd_engine_unload(eng, free_fn, user_ctx);
        return false;
    }
    return true;
}

bool botbod_bbhd_engine_prepare_state(botbod_bbhd_engine_t *eng,
                                      botbod_bbhd_state_t state) {
    if (!eng || !eng->loaded) {
        return false;
    }
    if (!eng->on_demand) {
        return true;
    }
    if (!eng->pack || !eng->decode_fn || !eng->free_fn) {
        return false;
    }

    uint32_t need_mask = state_required_layer_mask(eng->pack, state);

    /* 先计算本状态缺失图层所需总字节 */
    size_t missing_bytes = 0u;
    for (uint16_t lid = 0; lid < BOTBOD_BBHD_LAYER_COUNT; lid++) {
        if ((need_mask & (1u << lid)) == 0u || eng->layers[lid].rgb565) {
            continue;
        }
        const botbod_bbhd_layer_desc_t *desc = find_pack_layer(eng->pack, lid);
        if (desc) {
            missing_bytes += (size_t)desc->w * (size_t)desc->h * sizeof(uint16_t);
        }
    }
    if (missing_bytes == 0u) {
        return true;
    }

    /* 若即将超出预算，优先淘汰不在本状态掩码中的非活跃热区（先大图后小图） */
    if (eng->cache_used_bytes + missing_bytes > eng->cache_budget_bytes) {
        for (int pass = 0; pass < 2; pass++) {
            for (uint16_t lid = 0; lid < BOTBOD_BBHD_LAYER_COUNT; lid++) {
                if ((need_mask & (1u << lid)) != 0u || !eng->layers[lid].rgb565) {
                    continue;
                }
                bool is_big =
                    (lid == BOTBOD_BBHD_LAYER_BASE_MASTER ||
                     lid == BOTBOD_BBHD_LAYER_BASE_WAKING ||
                     lid == BOTBOD_BBHD_LAYER_CELEBRATE ||
                     lid == BOTBOD_BBHD_LAYER_APPROVAL);
                if ((pass == 0 && !is_big) || (pass == 1 && is_big)) {
                    continue;
                }
                evict_single_layer(eng, lid);
                if (eng->cache_used_bytes + missing_bytes <=
                    eng->cache_budget_bytes) {
                    break;
                }
            }
            if (eng->cache_used_bytes + missing_bytes <=
                eng->cache_budget_bytes) {
                break;
            }
        }
    }

    /* 逐一解码本状态缺失图层 */
    for (uint16_t lid = 0; lid < BOTBOD_BBHD_LAYER_COUNT; lid++) {
        if ((need_mask & (1u << lid)) == 0u || eng->layers[lid].rgb565) {
            continue;
        }
        const botbod_bbhd_layer_desc_t *desc = find_pack_layer(eng->pack, lid);
        if (!desc) {
            continue;
        }
        uint16_t *decoded = NULL;
        if (!eng->decode_fn(eng->pack->data + desc->webp_offset,
                            desc->webp_bytes, desc->w, desc->h, &decoded,
                            eng->user_ctx) ||
            decoded == NULL) {
            /* 若因碎片或外部波动首次失败，强清所有非必需层再重试一次 */
            for (uint16_t ev = 0; ev < BOTBOD_BBHD_LAYER_COUNT; ev++) {
                if ((need_mask & (1u << ev)) == 0u && eng->layers[ev].rgb565) {
                    evict_single_layer(eng, ev);
                }
            }
            if (!eng->decode_fn(eng->pack->data + desc->webp_offset,
                                desc->webp_bytes, desc->w, desc->h, &decoded,
                                eng->user_ctx) ||
                decoded == NULL) {
                return false;
            }
        }
        botbod_bbhd_decoded_layer_t *slot = &eng->layers[lid];
        slot->x = desc->x;
        slot->y = desc->y;
        slot->w = desc->w;
        slot->h = desc->h;
        slot->rgb565 = decoded;
        eng->cache_used_bytes +=
            (size_t)desc->w * (size_t)desc->h * sizeof(uint16_t);

        if ((lid == BOTBOD_BBHD_LAYER_BASE_MASTER || lid == BOTBOD_BBHD_LAYER_BASE_WAKING) &&
            eng->layers[BOTBOD_BBHD_LAYER_BASE_MASTER].rgb565 != NULL &&
            eng->layers[BOTBOD_BBHD_LAYER_BASE_WAKING].rgb565 != NULL) {
            bbhd_build_base_diff_spans(eng);
        }

        /* 对非底图热区做肉眼零差异的 JPEG ±1 LSB 噪点归一化并构建紧致稀疏差分表：
         * 将静止绒毛噪点归并到底图值后，仅记录约 17%~30% 真实差异像素对，60 FPS 渲染流量暴降 80%。 */
        if (lid >= 2u) {
            uint16_t base_lid =
                (lid == BOTBOD_BBHD_LAYER_WAKING_BLINK ||
                 lid == BOTBOD_BBHD_LAYER_WAKING_BLINK_HALF)
                    ? (uint16_t)BOTBOD_BBHD_LAYER_BASE_WAKING
                    : (uint16_t)BOTBOD_BBHD_LAYER_BASE_MASTER;
            const uint16_t *base_m = eng->layers[base_lid].rgb565;
            if (base_m != NULL) {
                uint16_t full_w = eng->width;
                for (uint16_t ry = 0u; ry < desc->h; ++ry) {
                    const uint16_t *brow = base_m + (size_t)(desc->y + ry) * full_w + desc->x;
                    uint16_t *srow = decoded + (size_t)ry * desc->w;
                    for (uint16_t rx = 0u; rx < desc->w; ++rx) {
                        uint16_t b = brow[rx];
                        uint16_t s = srow[rx];
                        if (b == s) continue;
                        int dr = (int)(b >> 11) - (int)(s >> 11);
                        int dg = (int)((b >> 5) & 63u) - (int)((s >> 5) & 63u);
                        int db = (int)(b & 31u) - (int)(s & 31u);
                        if (dr >= -1 && dr <= 1 && dg >= -2 && dg <= 2 && db >= -1 && db <= 1) {
                            srow[rx] = b;
                        }
                    }
                }
                /* 为全部活跃动效热区构建稀疏表（仅跳过静态弹窗背景 APPROVAL 省回 121 KB，保 psram_free >= 1.30 MiB） */
                if (lid != BOTBOD_BBHD_LAYER_APPROVAL) {
                    bbhd_build_layer_sparse_diff(eng, lid, base_lid);
                }
            }
        }
    }

    uint16_t base_id =
        (state == BOTBOD_BBHD_STATE_WAKING &&
         find_pack_layer(eng->pack, BOTBOD_BBHD_LAYER_BASE_WAKING))
            ? (uint16_t)BOTBOD_BBHD_LAYER_BASE_WAKING
            : (uint16_t)BOTBOD_BBHD_LAYER_BASE_MASTER;
    return eng->layers[base_id].rgb565 != NULL;
}

void botbod_bbhd_engine_unload(botbod_bbhd_engine_t *eng,
                               botbod_bbhd_buffer_free_fn free_fn,
                               void *user_ctx) {
    if (!eng) {
        return;
    }
    botbod_bbhd_buffer_free_fn eff_free = free_fn ? free_fn : eng->free_fn;
    void *eff_ctx = free_fn ? user_ctx : eng->user_ctx;
    bbhd_sparse_free_for_eng(eng);
    for (size_t i = 0; i < BOTBOD_BBHD_LAYER_COUNT; i++) {
        if (eng->layers[i].rgb565 && eff_free) {
            eff_free(eng->layers[i].rgb565, eff_ctx);
        }
        memset(&eng->layers[i], 0, sizeof(eng->layers[i]));
    }
    eng->loaded = false;
    eng->on_demand = false;
    eng->pack = NULL;
    eng->decode_fn = NULL;
    eng->free_fn = NULL;
    eng->user_ctx = NULL;
    eng->cache_budget_bytes = 0u;
    eng->cache_used_bytes = 0u;
    eng->width = 0;
    eng->height = 0;
    eng->fps = 0;
    eng->coverage = 0;
}

void botbod_bbhd_surface_reset(botbod_bbhd_surface_state_t *surf,
                               uint16_t width, uint16_t height, uint16_t fps) {
    if (!surf) {
        return;
    }
    memset(surf, 0, sizeof(*surf));
    surf->width = width;
    surf->height = height;
    surf->fps = fps;
    surf->prev_single_layer = 0xFFu;
    bbhd_surf_track_invalidate(surf);
}

/* ---------------- 极速 RGB565 脏矩形局部合成与 30 FPS 物理光效 ---------------- */

static inline void rect_union(botbod_bbhd_rect_t *r, uint16_t x0, uint16_t y0,
                              uint16_t x1, uint16_t y1) {
    if (x0 >= x1 || y0 >= y1) {
        return;
    }
    if (!r->valid) {
        r->x0 = x0;
        r->y0 = y0;
        r->x1 = x1;
        r->y1 = y1;
        r->valid = true;
    } else {
        if (x0 < r->x0) r->x0 = x0;
        if (y0 < r->y0) r->y0 = y0;
        if (x1 > r->x1) r->x1 = x1;
        if (y1 > r->y1) r->y1 = y1;
    }
}

/* 5 位快速 SWAR RGB565 无除法混合（fraction: 0..32，单次 32 位运算同时混完 R/G/B 三通道） */
static inline uint16_t rgb565_blend32(uint16_t a, uint16_t b, unsigned f) {
    unsigned inv = 32u - f;
    uint32_t ax = ((uint32_t)a | ((uint32_t)a << 16)) & 0x07E0F81Fu;
    uint32_t bx = ((uint32_t)b | ((uint32_t)b << 16)) & 0x07E0F81Fu;
    uint32_t res = ((ax * inv + bx * f) >> 5) & 0x07E0F81Fu;
    return (uint16_t)(res | (res >> 16));
}

/* 饱和加法叠加光效（绝不溢出色道串色） */
static inline uint16_t rgb565_add_sat(uint16_t dst, unsigned dr, unsigned dg,
                                      unsigned db) {
    unsigned r = (dst >> 11) + dr;
    unsigned g = ((dst >> 5) & 63u) + dg;
    unsigned b = (dst & 31u) + db;
    if (r > 31u) r = 31u;
    if (g > 63u) g = 63u;
    if (b > 31u) b = 31u;
    return (uint16_t)((r << 11) | (g << 5) | b);
}

static inline bool rect_intersect(const botbod_bbhd_rect_t *a,
                                  const botbod_bbhd_rect_t *b,
                                  botbod_bbhd_rect_t *out) {
    if (!a || !b || !a->valid || !b->valid) {
        return false;
    }
    uint16_t x0 = a->x0 > b->x0 ? a->x0 : b->x0;
    uint16_t y0 = a->y0 > b->y0 ? a->y0 : b->y0;
    uint16_t x1 = a->x1 < b->x1 ? a->x1 : b->x1;
    uint16_t y1 = a->y1 < b->y1 ? a->y1 : b->y1;
    if (x0 >= x1 || y0 >= y1) {
        return false;
    }
    if (out) {
        out->x0 = x0;
        out->y0 = y0;
        out->x1 = x1;
        out->y1 = y1;
        out->valid = true;
    }
    return true;
}

/* 可选双核 PSRAM 总线礼让回调（主机单测为 NULL 零开销；按真实像素字节配额每 4 KB 精准礼让，避免小粒子框反复空等） */
static botbod_bbhd_yield_fn s_bbhd_yield_hook = NULL;
static uint32_t s_bbhd_yield_budget_bytes = 0u;

void botbod_bbhd_set_yield_hook(botbod_bbhd_yield_fn hook) {
    s_bbhd_yield_hook = hook;
    s_bbhd_yield_budget_bytes = 0u;
}

static inline void bbhd_maybe_yield(void) {
    botbod_bbhd_yield_fn fn = s_bbhd_yield_hook;
    if (fn) {
        fn();
    }
}

static inline void bbhd_yield_account(uint32_t bytes) {
    botbod_bbhd_yield_fn fn = s_bbhd_yield_hook;
    if (!fn) {
        return;
    }
    s_bbhd_yield_budget_bytes += bytes;
    if (s_bbhd_yield_budget_bytes >= 2560u) {
        s_bbhd_yield_budget_bytes = 0u;
        fn();
    }
}

static void restore_rect_from_base(uint16_t *dst, const uint16_t *base,
                                   uint16_t stride, const botbod_bbhd_rect_t *r) {
    if (!r || !r->valid) {
        return;
    }
    size_t row_bytes = (size_t)(r->x1 - r->x0) * sizeof(uint16_t);
    for (uint16_t y = r->y0; y < r->y1; y++) {
        bbhd_yield_account((uint32_t)row_bytes);
        size_t off = (size_t)y * stride + r->x0;
        memcpy(dst + off, base + off, row_bytes);
    }
}

/* 按行高速拷贝无缝预融合热区（支持可选裁剪窗，用于增量光效复原） */
static void blit_layer_copy_clipped(uint16_t *dst, uint16_t stride,
                                    const botbod_bbhd_decoded_layer_t *layer,
                                    const botbod_bbhd_rect_t *clip,
                                    botbod_bbhd_rect_t *dirty_out) {
    if (!layer || !layer->rgb565) {
        return;
    }
    botbod_bbhd_rect_t lr = {
        .x0 = layer->x,
        .y0 = layer->y,
        .x1 = (uint16_t)(layer->x + layer->w),
        .y1 = (uint16_t)(layer->y + layer->h),
        .valid = true,
    };
    botbod_bbhd_rect_t box = lr;
    if (clip && !rect_intersect(&lr, clip, &box)) {
        return;
    }
    size_t row_bytes = (size_t)(box.x1 - box.x0) * sizeof(uint16_t);
    uint16_t sx_off = (uint16_t)(box.x0 - layer->x);
    for (uint16_t y = box.y0; y < box.y1; y++) {
        bbhd_yield_account((uint32_t)row_bytes);
        uint16_t ry = (uint16_t)(y - layer->y);
        memcpy(dst + (size_t)y * stride + box.x0,
               layer->rgb565 + (size_t)ry * layer->w + sx_off, row_bytes);
    }
    if (dirty_out) {
        rect_union(dirty_out, box.x0, box.y0, box.x1, box.y1);
    }
}

#if defined(__GNUC__) && !defined(__clang__)
#define BBHD_HOT_O3 __attribute__((optimize("O3")))
#else
#define BBHD_HOT_O3
#endif

/* 内部 SRAM 双行滚转缓冲（768 B 静态 16B 对齐，完整覆盖最大 173px 径向辉光且省 512 B 内部 DMA） */
#define BBHD_LINE_CHUNK 192u
static uint16_t __attribute__((aligned(16))) s_bbhd_line_a[BBHD_LINE_CHUNK];
static uint16_t __attribute__((aligned(16))) s_bbhd_line_b[BBHD_LINE_CHUNK];

/* 一步底图直融快路径：内部 SRAM 行缓冲消除 3 路 PSRAM 缓存互踢，32 位跳过 82% 静止绒毛；
 * 当 skip_unchanged=true（同层渐变且无旧残影）时，仅回写本行真实差异跨度 [min_x..max_x]，省 65% PSRAM 写流量。 */
static BBHD_HOT_O3 void blit_layer_blend_from_base_fast(
    uint16_t *__restrict dst, const uint16_t *__restrict base, uint16_t stride,
    const botbod_bbhd_decoded_layer_t *layer, unsigned alpha32, bool skip_unchanged,
    botbod_bbhd_rect_t *dirty_out) {
    if (!layer || !layer->rgb565 || alpha32 == 0u) {
        return;
    }
    if (alpha32 >= 32u) {
        blit_layer_copy_clipped(dst, stride, layer, NULL, dirty_out);
        return;
    }
    uint16_t x0 = layer->x;
    uint16_t y0 = layer->y;
    uint16_t bw = layer->w;
    uint16_t bh = layer->h;
    uint16_t *__restrict b_sram = s_bbhd_line_a;
    uint16_t *__restrict s_sram = s_bbhd_line_b;
    for (uint16_t ry = 0u; ry < bh; ry++) {
        bbhd_yield_account((uint32_t)bw * 2u);
        size_t row_off = (size_t)(y0 + ry) * stride + x0;
        uint16_t *__restrict drow = dst + row_off;
        const uint16_t *__restrict brow = base + row_off;
        const uint16_t *__restrict srow = layer->rgb565 + (size_t)ry * bw;

        uint16_t col = 0u;
        while (col < bw) {
            uint32_t rem_col = (uint32_t)(bw - col);
            uint16_t chunk = (uint16_t)((rem_col > (uint32_t)BBHD_LINE_CHUNK) ? (uint32_t)BBHD_LINE_CHUNK : rem_col);
            memcpy(b_sram, brow + col, (size_t)chunk * sizeof(uint16_t));
            memcpy(s_sram, srow + col, (size_t)chunk * sizeof(uint16_t));

            uint16_t min_dx = chunk;
            uint16_t max_dx = 0u;
            uint16_t rx = 0u;
            for (; rx + 2u <= chunk; rx += 2u) {
                uint32_t b32 = *(const uint32_t *)(b_sram + rx);
                uint32_t s32 = *(const uint32_t *)(s_sram + rx);
                if (s32 != b32) {
                    if (rx < min_dx) min_dx = rx;
                    max_dx = (uint16_t)(rx + 2u);
                    uint16_t b0 = (uint16_t)(b32 & 0xFFFFu);
                    uint16_t s0 = (uint16_t)(s32 & 0xFFFFu);
                    uint16_t b1 = (uint16_t)(b32 >> 16);
                    uint16_t s1 = (uint16_t)(s32 >> 16);
                    uint16_t o0 = (s0 == b0) ? b0 : rgb565_blend32(b0, s0, alpha32);
                    uint16_t o1 = (s1 == b1) ? b1 : rgb565_blend32(b1, s1, alpha32);
                    *(uint32_t *)(b_sram + rx) = (uint32_t)o0 | ((uint32_t)o1 << 16);
                }
            }
            if (rx < chunk) {
                uint16_t b = b_sram[rx];
                uint16_t s = s_sram[rx];
                if (s != b) {
                    if (rx < min_dx) min_dx = rx;
                    max_dx = (uint16_t)(rx + 1u);
                    b_sram[rx] = rgb565_blend32(b, s, alpha32);
                }
            }
            if (!skip_unchanged) {
                memcpy(drow + col, b_sram, (size_t)chunk * sizeof(uint16_t));
            } else if (min_dx < max_dx) {
                memcpy(drow + col + min_dx, b_sram + min_dx,
                       (size_t)(max_dx - min_dx) * sizeof(uint16_t));
            }
            col = (uint16_t)(col + chunk);
        }
    }
    if (dirty_out) {
        rect_union(dirty_out, x0, y0, (uint16_t)(x0 + bw), (uint16_t)(y0 + bh));
    }
}

/* 极速稀疏复原：仅将上帧某稀疏层真实修改过的像素精准写回底图值（流量砍掉 80%+） */
static BBHD_HOT_O3 void restore_layer_sparse_to_base(uint16_t *__restrict dst,
                                                     uint16_t stride,
                                                     const bbhd_sparse_diff_t *sd) {
    if (!sd || !sd->spans || !sd->pairs) {
        return;
    }
    const uint32_t *spans = sd->spans;
    const bbhd_diff_pair_t *p = sd->pairs;
    const uint32_t sc = sd->span_count;
    for (uint32_t si = 0u; si < sc; ++si) {
        uint32_t sp = spans[si];
        uint16_t y = BBHD_SPAN_Y(sp);
        uint16_t x0 = BBHD_SPAN_X0(sp);
        uint16_t len = BBHD_SPAN_LEN(sp);
        bbhd_yield_account((uint32_t)len * 4u);
        uint16_t *__restrict d = dst + (size_t)y * stride + x0;
        for (uint16_t k = 0u; k < len; ++k) {
            d[k] = p[k].base_px;
        }
        p += len;
    }
}

/* 极速稀疏单流底图直融：顺序读紧致 (base_px, layer_px) 对，仅写 17%~30% 真实变动像素 */
static BBHD_HOT_O3 void blit_layer_sparse_from_base(uint16_t *__restrict dst,
                                                    uint16_t stride,
                                                    const botbod_bbhd_decoded_layer_t *layer,
                                                    const bbhd_sparse_diff_t *sd,
                                                    unsigned alpha32,
                                                    botbod_bbhd_rect_t *dirty_out) {
    if (!layer || !sd || !sd->spans || !sd->pairs || alpha32 == 0u) {
        return;
    }
    const uint32_t *spans = sd->spans;
    const bbhd_diff_pair_t *p = sd->pairs;
    const uint32_t sc = sd->span_count;
    if (alpha32 >= 32u) {
        for (uint32_t si = 0u; si < sc; ++si) {
            uint32_t sp = spans[si];
            uint16_t y = BBHD_SPAN_Y(sp);
            uint16_t x0 = BBHD_SPAN_X0(sp);
            uint16_t len = BBHD_SPAN_LEN(sp);
            bbhd_yield_account((uint32_t)len * 4u);
            uint16_t *__restrict d = dst + (size_t)y * stride + x0;
            for (uint16_t k = 0u; k < len; ++k) {
                d[k] = p[k].layer_px;
            }
            p += len;
        }
    } else {
        for (uint32_t si = 0u; si < sc; ++si) {
            uint32_t sp = spans[si];
            uint16_t y = BBHD_SPAN_Y(sp);
            uint16_t x0 = BBHD_SPAN_X0(sp);
            uint16_t len = BBHD_SPAN_LEN(sp);
            bbhd_yield_account((uint32_t)len * 4u);
            uint16_t *__restrict d = dst + (size_t)y * stride + x0;
            for (uint16_t k = 0u; k < len; ++k) {
                uint16_t b = p[k].base_px;
                uint16_t s = p[k].layer_px;
                d[k] = (b == s) ? b : rgb565_blend32(b, s, alpha32);
            }
            p += len;
        }
    }
    if (dirty_out) {
        rect_union(dirty_out, layer->x, layer->y,
                   (uint16_t)(layer->x + layer->w),
                   (uint16_t)(layer->y + layer->h));
    }
}

/* 100% 逐像素等价的双稀疏层精确叠加：在仅含单稀疏层 la 的 dst 上叠加稀疏层 lb，绝无嘴角/眼缘残影 */
static BBHD_HOT_O3 void blit_layer_sparse_overlay_on_single(
    uint16_t *__restrict dst, uint16_t stride,
    const botbod_bbhd_decoded_layer_t *lb, const bbhd_sparse_diff_t *sd_b, unsigned alpha_b,
    const botbod_bbhd_decoded_layer_t *la, const bbhd_sparse_diff_t *sd_a,
    botbod_bbhd_rect_t *dirty_out) {
    if (!lb || !sd_b || !la || !sd_a || alpha_b == 0u) {
        return;
    }
    /* 子集 I：所有 lb != base 的差异像素（严格跳过合并进来的 layer_px == base_px 间隙，防二次混合） */
    const uint32_t *spans_b = sd_b->spans;
    const bbhd_diff_pair_t *pb = sd_b->pairs;
    const uint32_t sc_b = sd_b->span_count;
    if (alpha_b >= 32u) {
        for (uint32_t si = 0u; si < sc_b; ++si) {
            uint32_t sp = spans_b[si];
            uint16_t y = BBHD_SPAN_Y(sp);
            uint16_t x0 = BBHD_SPAN_X0(sp);
            uint16_t len = BBHD_SPAN_LEN(sp);
            bbhd_yield_account((uint32_t)len * 4u);
            uint16_t *__restrict d = dst + (size_t)y * stride + x0;
            for (uint16_t k = 0u; k < len; ++k) {
                uint16_t s = pb[k].layer_px;
                if (s != pb[k].base_px) {
                    d[k] = s;
                }
            }
            pb += len;
        }
    } else {
        for (uint32_t si = 0u; si < sc_b; ++si) {
            uint32_t sp = spans_b[si];
            uint16_t y = BBHD_SPAN_Y(sp);
            uint16_t x0 = BBHD_SPAN_X0(sp);
            uint16_t len = BBHD_SPAN_LEN(sp);
            bbhd_yield_account((uint32_t)len * 4u);
            uint16_t *__restrict d = dst + (size_t)y * stride + x0;
            for (uint16_t k = 0u; k < len; ++k) {
                uint16_t s = pb[k].layer_px;
                if (s != pb[k].base_px) {
                    uint16_t cur = d[k];
                    if (cur != s) {
                        d[k] = rgb565_blend32(cur, s, alpha_b);
                    }
                }
            }
            pb += len;
        }
    }

    /* 子集 II：la 已修改且落在 lb 矩形内、但在 lb 中等于 base_px 的像素（精确向底图淡出，零重影） */
    const uint16_t bx0 = lb->x;
    const uint16_t by0 = lb->y;
    const uint16_t bx1 = (uint16_t)(lb->x + lb->w);
    const uint16_t by1 = (uint16_t)(lb->y + lb->h);
    const uint16_t bw = lb->w;
    const uint16_t *lb_px = lb->rgb565;

    const uint32_t *spans_a = sd_a->spans;
    const bbhd_diff_pair_t *pa = sd_a->pairs;
    const uint32_t sc_a = sd_a->span_count;
    for (uint32_t si = 0u; si < sc_a; ++si) {
        uint32_t sp = spans_a[si];
        uint16_t y = BBHD_SPAN_Y(sp);
        uint16_t x0 = BBHD_SPAN_X0(sp);
        uint16_t len = BBHD_SPAN_LEN(sp);
        if (y >= by0 && y < by1) {
            uint16_t x1 = (uint16_t)(x0 + len);
            if (x1 > bx0 && x0 < bx1) {
                uint16_t cx0 = (x0 > bx0) ? x0 : bx0;
                uint16_t cx1 = (x1 < bx1) ? x1 : bx1;
                uint16_t *__restrict drow = dst + (size_t)y * stride;
                const uint16_t *__restrict lb_row = lb_px + (size_t)(y - by0) * bw;
                for (uint16_t x = cx0; x < cx1; ++x) {
                    const bbhd_diff_pair_t pair = pa[x - x0];
                    if (pair.layer_px == pair.base_px) {
                        continue;
                    }
                    if (lb_row[x - bx0] == pair.base_px) {
                        if (alpha_b >= 32u) {
                            drow[x] = pair.base_px;
                        } else {
                            uint16_t cur = drow[x];
                            if (cur != pair.base_px) {
                                drow[x] = rgb565_blend32(cur, pair.base_px, alpha_b);
                            }
                        }
                    }
                }
            }
        }
        pa += len;
    }

    if (dirty_out) {
        rect_union(dirty_out, bx0, by0, bx1, by1);
    }
}

/* 温和微调混合热区（内部 SRAM 行缓冲 + 32 位相同像素零写回跳过） */
static BBHD_HOT_O3 void blit_layer_blend_clipped(uint16_t *__restrict dst, uint16_t stride,
                                                 const botbod_bbhd_decoded_layer_t *layer,
                                                 unsigned alpha32,
                                                 const botbod_bbhd_rect_t *clip,
                                                 botbod_bbhd_rect_t *dirty_out) {
    if (!layer || !layer->rgb565 || alpha32 == 0u) {
        return;
    }
    if (alpha32 >= 32u) {
        blit_layer_copy_clipped(dst, stride, layer, clip, dirty_out);
        return;
    }
    botbod_bbhd_rect_t lr = {
        .x0 = layer->x,
        .y0 = layer->y,
        .x1 = (uint16_t)(layer->x + layer->w),
        .y1 = (uint16_t)(layer->y + layer->h),
        .valid = true,
    };
    botbod_bbhd_rect_t box = lr;
    if (clip && !rect_intersect(&lr, clip, &box)) {
        return;
    }
    uint16_t sx_off = (uint16_t)(box.x0 - layer->x);
    uint16_t bw = (uint16_t)(box.x1 - box.x0);
    uint16_t *__restrict d_sram = s_bbhd_line_a;
    uint16_t *__restrict s_sram = s_bbhd_line_b;
    for (uint16_t y = box.y0; y < box.y1; y++) {
        bbhd_yield_account((uint32_t)bw * 2u);
        uint16_t ry = (uint16_t)(y - layer->y);
        uint16_t *__restrict drow = dst + (size_t)y * stride + box.x0;
        const uint16_t *__restrict srow = layer->rgb565 + (size_t)ry * layer->w + sx_off;
        uint16_t col = 0u;
        while (col < bw) {
            uint32_t rem_col = (uint32_t)(bw - col);
            uint16_t chunk = (uint16_t)((rem_col > (uint32_t)BBHD_LINE_CHUNK) ? (uint32_t)BBHD_LINE_CHUNK : rem_col);
            memcpy(d_sram, drow + col, (size_t)chunk * sizeof(uint16_t));
            memcpy(s_sram, srow + col, (size_t)chunk * sizeof(uint16_t));
            bool row_changed = false;
            uint16_t rx = 0u;
            for (; rx + 2u <= chunk; rx += 2u) {
                uint32_t d32 = *(const uint32_t *)(d_sram + rx);
                uint32_t s32 = *(const uint32_t *)(s_sram + rx);
                if (s32 != d32) {
                    row_changed = true;
                    uint16_t d0 = (uint16_t)(d32 & 0xFFFFu);
                    uint16_t s0 = (uint16_t)(s32 & 0xFFFFu);
                    uint16_t d1 = (uint16_t)(d32 >> 16);
                    uint16_t s1 = (uint16_t)(s32 >> 16);
                    uint16_t o0 = (s0 == d0) ? d0 : rgb565_blend32(d0, s0, alpha32);
                    uint16_t o1 = (s1 == d1) ? d1 : rgb565_blend32(d1, s1, alpha32);
                    *(uint32_t *)(d_sram + rx) = (uint32_t)o0 | ((uint32_t)o1 << 16);
                }
            }
            if (rx < chunk) {
                uint16_t s = s_sram[rx];
                uint16_t d = d_sram[rx];
                if (s != d) {
                    row_changed = true;
                    d_sram[rx] = rgb565_blend32(d, s, alpha32);
                }
            }
            if (row_changed) {
                memcpy(drow + col, d_sram, (size_t)chunk * sizeof(uint16_t));
            }
            col = (uint16_t)(col + chunk);
        }
    }
    if (dirty_out) {
        rect_union(dirty_out, box.x0, box.y0, box.x1, box.y1);
    }
}

/* 在局部圆心 (cx, cy) 叠加柔和径向呼吸辉光（纯定点无除法内循环，-O3 极速合成） */
static BBHD_HOT_O3 void add_radial_glow(uint16_t *dst, uint16_t width, uint16_t height,
                            int cx, int cy, int radius, float intensity,
                            uint8_t cr, uint8_t cg, uint8_t cb,
                            botbod_bbhd_rect_t *dirty_out) {
    if (radius <= 0 || intensity <= 0.01f) {
        return;
    }
    int x0 = cx - radius;
    int y0 = cy - radius;
    int x1 = cx + radius + 1;
    int y1 = cy + radius + 1;
    if (x0 < 0) x0 = 0;
    if (y0 < 0) y0 = 0;
    if (x1 > (int)width) x1 = (int)width;
    if (y1 > (int)height) y1 = (int)height;
    if (x0 >= x1 || y0 >= y1) {
        return;
    }

    int r2 = radius * radius;
    uint32_t inv_r2_q16 = (256u * 65536u + (uint32_t)(r2 / 2)) / (uint32_t)r2;
    float r5_scale = (cr / 255.0f) * 31.0f * intensity;
    float g6_scale = (cg / 255.0f) * 63.0f * intensity;
    float b5_scale = (cb / 255.0f) * 31.0f * intensity;
    int r5_q8 = (int)(r5_scale * 256.0f + 0.5f);
    int g6_q8 = (int)(g6_scale * 256.0f + 0.5f);
    int b5_q8 = (int)(b5_scale * 256.0f + 0.5f);

    /* 圆屏外环安全守护：绝不往 r >= 0.92 的纯黑边缘写辉光 */
    int half = (int)width / 2;
    int safe_r2 = (int)((float)half * 0.92f * (float)half * 0.92f);

    /* 逐行突发拷贝至内部 SRAM 缓冲计算辉光后再写回 PSRAM，消除 20,000 次散乱 PSRAM 读改写（耗时 6ms -> 0.7ms） */
    int span = x1 - x0;
    bool use_sram = (span > 0 && span <= (int)BBHD_LINE_CHUNK);
    int mod_x0 = x1, mod_y0 = y1, mod_x1 = x0, mod_y1 = y0;
    for (int y = y0; y < y1; y++) {
        bbhd_yield_account((uint32_t)span * 2u);
        int dy = y - cy;
        int dy2 = dy * dy;
        int sy = y - half;
        int sy2 = sy * sy;
        uint16_t *row_psram = dst + (size_t)y * width + x0;
        uint16_t *row = use_sram ? s_bbhd_line_a : row_psram;
        if (use_sram) {
            memcpy(row, row_psram, (size_t)span * sizeof(uint16_t));
        }
        int r_min = span, r_max = 0;
        for (int i = 0; i < span; i++) {
            int x = x0 + i;
            int dx = x - cx;
            int d2 = dx * dx + dy2;
            if (d2 >= r2) {
                continue;
            }
            int sx = x - half;
            if (sx * sx + sy2 >= safe_r2) {
                continue;
            }
            /* 二次衰减曲线：((r2 - d2) / r2)^2，纯乘法移位零除法 */
            uint32_t lin = ((uint32_t)(r2 - d2) * inv_r2_q16) >> 16;
            if (lin > 256u) {
                lin = 256u;
            }
            uint32_t fall = (lin * lin) >> 8; /* 0..256 */
            if (fall < 6u) {
                continue;
            }
            unsigned dr = (unsigned)((r5_q8 * (int)fall) >> 16);
            unsigned dg = (unsigned)((g6_q8 * (int)fall) >> 16);
            unsigned db = (unsigned)((b5_q8 * (int)fall) >> 16);
            if (dr || dg || db) {
                row[i] = rgb565_add_sat(row[i], dr, dg, db);
                if (i < r_min) r_min = i;
                r_max = i + 1;
            }
        }
        if (r_min < r_max) {
            if (use_sram) {
                memcpy(row_psram + r_min, row + r_min, (size_t)(r_max - r_min) * sizeof(uint16_t));
            }
            if (x0 + r_min < mod_x0) mod_x0 = x0 + r_min;
            if (x0 + r_max > mod_x1) mod_x1 = x0 + r_max;
            if (y < mod_y0) mod_y0 = y;
            mod_y1 = y + 1;
        }
    }
    if (mod_x0 < mod_x1 && mod_y0 < mod_y1) {
        rect_union(dirty_out, (uint16_t)mod_x0, (uint16_t)mod_y0,
                   (uint16_t)mod_x1, (uint16_t)mod_y1);
        bbhd_fx_list_add((uint16_t)mod_x0, (uint16_t)mod_y0,
                         (uint16_t)mod_x1, (uint16_t)mod_y1);
    }
}

/* 在局部圆心 (cx, cy) 柔和径向着色（-O3 + 内部 SRAM 行缓冲，浅奶白毛发上绝不过曝发白） */
static BBHD_HOT_O3 void add_radial_tint(uint16_t *dst, uint16_t width, uint16_t height,
                            int cx, int cy, int radius, float max_alpha,
                            uint8_t cr, uint8_t cg, uint8_t cb,
                            botbod_bbhd_rect_t *dirty_out) {
    if (radius <= 0 || max_alpha <= 0.02f) {
        return;
    }
    if (max_alpha > 0.85f) {
        max_alpha = 0.85f;
    }
    int x0 = cx - radius;
    int y0 = cy - radius;
    int x1 = cx + radius + 1;
    int y1 = cy + radius + 1;
    if (x0 < 0) x0 = 0;
    if (y0 < 0) y0 = 0;
    if (x1 > (int)width) x1 = (int)width;
    if (y1 > (int)height) y1 = (int)height;
    if (x0 >= x1 || y0 >= y1) {
        return;
    }

    uint16_t target_px = (uint16_t)(((uint16_t)(cr & 0xF8u) << 8) |
                                    ((uint16_t)(cg & 0xFCu) << 3) |
                                    ((uint16_t)cb >> 3));
    int r2 = radius * radius;
    uint32_t inv_r2_q16 = (256u * 65536u + (uint32_t)(r2 / 2)) / (uint32_t)r2;
    uint32_t alpha_q8 = (uint32_t)(max_alpha * 32.0f * 256.0f + 0.5f);
    int half = (int)width / 2;
    int safe_r2 = (int)((float)half * 0.92f * (float)half * 0.92f);
    int span = x1 - x0;
    bool use_sram = (span <= (int)BBHD_LINE_CHUNK);

    int mod_x0 = x1, mod_y0 = y1, mod_x1 = x0, mod_y1 = y0;
    for (int y = y0; y < y1; y++) {
        bbhd_yield_account((uint32_t)span * 2u);
        int dy = y - cy;
        int dy2 = dy * dy;
        int sy = y - half;
        int sy2 = sy * sy;
        uint16_t *row_psram = dst + (size_t)y * width + x0;
        uint16_t *row = use_sram ? s_bbhd_line_a : row_psram;
        if (use_sram) {
            memcpy(row, row_psram, (size_t)span * sizeof(uint16_t));
        }
        int r_min = span, r_max = 0;
        for (int i = 0; i < span; i++) {
            int x = x0 + i;
            int dx = x - cx;
            int d2 = dx * dx + dy2;
            if (d2 >= r2) {
                continue;
            }
            int sx = x - half;
            if (sx * sx + sy2 >= safe_r2) {
                continue;
            }
            uint16_t bg = row[i];
            if (bg == 0u) {
                continue;
            }
            uint32_t lin = ((uint32_t)(r2 - d2) * inv_r2_q16) >> 16;
            if (lin > 256u) {
                lin = 256u;
            }
            uint32_t fall = (lin * lin) >> 8; /* 0..256 */
            unsigned f32 = (unsigned)((alpha_q8 * fall) >> 16);
            if (f32 > 0u) {
                if (f32 > 32u) {
                    f32 = 32u;
                }
                row[i] = rgb565_blend32(bg, target_px, f32);
                if (i < r_min) r_min = i;
                r_max = i + 1;
            }
        }
        if (r_min < r_max) {
            if (use_sram) {
                memcpy(row_psram + r_min, row + r_min, (size_t)(r_max - r_min) * sizeof(uint16_t));
            }
            if (x0 + r_min < mod_x0) mod_x0 = x0 + r_min;
            if (x0 + r_max > mod_x1) mod_x1 = x0 + r_max;
            if (y < mod_y0) mod_y0 = y;
            mod_y1 = y + 1;
        }
    }
    if (mod_x0 < mod_x1 && mod_y0 < mod_y1) {
        rect_union(dirty_out, (uint16_t)mod_x0, (uint16_t)mod_y0,
                   (uint16_t)mod_x1, (uint16_t)mod_y1);
        bbhd_fx_list_add((uint16_t)mod_x0, (uint16_t)mod_y0,
                         (uint16_t)mod_x1, (uint16_t)mod_y1);
    }
}

/* 在局部圆环绘制 60 FPS 丝滑旋转星光点（-O3 纯查表定点衰减，零内层浮点） */
static BBHD_HOT_O3 void add_sparkle_dot(uint16_t *dst, uint16_t width, uint16_t height,
                            int cx, int cy, int rad, float alpha,
                            uint8_t cr, uint8_t cg, uint8_t cb,
                            botbod_bbhd_rect_t *dirty_out) {
    if (rad < 1 || rad > 8 || alpha <= 0.02f) {
        return;
    }
    int half = (int)width / 2;
    int safe_r2 = (int)((float)half * 0.92f * (float)half * 0.92f);
    int sx = cx - half;
    int sy = cy - half;
    if (sx * sx + sy * sy >= safe_r2) {
        return;
    }

    int x0 = cx - rad;
    int y0 = cy - rad;
    int x1 = cx + rad + 1;
    int y1 = cy + rad + 1;
    if (x0 < 0) x0 = 0;
    if (y0 < 0) y0 = 0;
    if (x1 > (int)width) x1 = (int)width;
    if (y1 > (int)height) y1 = (int)height;
    if (x0 >= x1 || y0 >= y1) {
        return;
    }

    float r5 = (cr / 255.0f) * 31.0f * alpha;
    float g6 = (cg / 255.0f) * 63.0f * alpha;
    float b5 = (cb / 255.0f) * 31.0f * alpha;
    int max_m = rad + 1;
    uint8_t dr_lut[10], dg_lut[10], db_lut[10];
    for (int m = 0; m < max_m; m++) {
        float w = 1.0f - (float)m / (float)max_m;
        w *= w;
        dr_lut[m] = (uint8_t)(r5 * w + 0.5f);
        dg_lut[m] = (uint8_t)(g6 * w + 0.5f);
        db_lut[m] = (uint8_t)(b5 * w + 0.5f);
    }

    for (int y = y0; y < y1; y++) {
        int ay = y > cy ? (y - cy) : (cy - y);
        uint16_t *row = dst + (size_t)y * width;
        for (int x = x0; x < x1; x++) {
            int ax = x > cx ? (x - cx) : (cx - x);
            /* 精致四角星芒形状：轴向亮、对角快速衰减 */
            int metric = (ax == 0 || ay == 0) ? (ax + ay) : (ax + ay + 1);
            if (metric >= max_m) {
                continue;
            }
            unsigned dr = dr_lut[metric];
            unsigned dg = dg_lut[metric];
            unsigned db = db_lut[metric];
            if (dr || dg || db) {
                row[x] = rgb565_add_sat(row[x], dr, dg, db);
            }
        }
    }
    rect_union(dirty_out, (uint16_t)x0, (uint16_t)y0, (uint16_t)x1,
               (uint16_t)y1);
    bbhd_fx_list_add((uint16_t)x0, (uint16_t)y0, (uint16_t)x1, (uint16_t)y1);
}

/* 绘制高危审批态或连招爆发态 60 FPS 旋转双层琥珀金魔法星环（叠加在星核周围） */
static void add_approval_orbit_ring(uint16_t *dst, uint16_t width,
                                    uint16_t height, int cx, int cy,
                                    float angle_rad, float pulse,
                                    float radius_scale,
                                    botbod_bbhd_rect_t *dirty_out) {
    const float r_outer = (float)width * 0.132f * radius_scale;
    const float r_inner = (float)width * 0.095f * radius_scale;

    /* 外圈 18 颗连续流光节点 + 6 颗高亮星芒顶点 */
    for (int i = 0; i < 18; i++) {
        float a = angle_rad + (float)i * (float)(2.0 * M_PI / 18.0);
        int px = cx + (int)lroundf(cosf(a) * r_outer);
        int py = cy + (int)lroundf(sinf(a) * r_outer);
        bool major = (i % 3 == 0);
        float glow = (major ? 0.85f : 0.42f) * (0.78f + 0.22f * pulse);
        add_sparkle_dot(dst, width, height, px, py, major ? 4 : 2, glow, 255,
                        205, 86, dirty_out);
    }

    /* 内圈反向旋转 12 颗暖金微粒 */
    for (int i = 0; i < 12; i++) {
        float a = -angle_rad * 1.35f + (float)i * (float)(2.0 * M_PI / 12.0);
        int px = cx + (int)lroundf(cosf(a) * r_inner);
        int py = cy + (int)lroundf(sinf(a) * r_inner);
        add_sparkle_dot(dst, width, height, px, py, 2,
                        0.50f * (0.75f + 0.25f * pulse), 255, 228, 130,
                        dirty_out);
    }
}

/* 60 FPS 倾听/说话实时声波律动光弧（随音量能量扩散的 3 层对称星弧） */
static void add_soundwave_arcs(uint16_t *dst, uint16_t width, uint16_t height,
                               int cx, int cy, float t_sec, float energy,
                               uint8_t cr, uint8_t cg, uint8_t cb,
                               botbod_bbhd_rect_t *dirty_out) {
    float eff = energy;
    if (eff < 0.08f) eff = 0.08f;
    if (eff > 1.0f) eff = 1.0f;

    for (int wave = 0; wave < 3; ++wave) {
        float p = fmodf(t_sec * (1.25f + 0.65f * eff) + (float)wave * 0.333f, 1.0f);
        float fade = sinf(p * (float)M_PI) * (0.35f + 0.65f * eff);
        if (fade < 0.06f) continue;

        float rad = (float)width * (0.092f + (0.075f + 0.045f * eff) * p);
        float half_span = 0.58f + 0.34f * eff; /* 弧度半角，随音量张开 */
        const int segs = 9;
        for (int side = -1; side <= 1; side += 2) {
            float center_ang = (side < 0) ? (float)M_PI : 0.0f;
            for (int k = 0; k < segs; ++k) {
                float u = ((float)k / (float)(segs - 1) - 0.5f) * 2.0f; /* -1..1 */
                float ang = center_ang + u * half_span;
                int px = cx + (int)lroundf(cosf(ang) * rad);
                int py = cy + (int)lroundf(sinf(ang) * rad * 0.72f);
                float edge_w = 1.0f - 0.50f * (u * u);
                int dot_r = (k == segs / 2 && eff > 0.35f) ? 4 : ((k == 3 || k == 5) ? 3 : 2);
                add_sparkle_dot(dst, width, height, px, py, dot_r,
                                fade * edge_w * 0.94f, cr, cg, cb, dirty_out);
            }
        }
    }
}

/* 60 FPS 指尖点击四散星芒粒子涟漪（在任意触点即时绽放，自动受圆屏安全区保护） */
static void add_tap_magic_burst(uint16_t *dst, uint16_t width, uint16_t height,
                                int tx, int ty, uint32_t age_ms,
                                uint8_t combo_stage,
                                botbod_bbhd_rect_t *dirty_out) {
    if (age_ms >= 750u) {
        return;
    }
    float p = (float)age_ms / 750.0f;
    float ease_out = 1.0f - (1.0f - p) * (1.0f - p);
    float fade = (p < 0.16f) ? (p / 0.16f) : (1.0f - (p - 0.16f) / 0.84f);
    if (fade <= 0.02f) {
        return;
    }

    /* 触点中心瞬时光晕（前 320 ms 快速亮起回落） */
    if (p < 0.45f) {
        float c_env = sinf((p / 0.45f) * (float)M_PI);
        uint8_t cr = (combo_stage >= 3u) ? 255u : 165u;
        uint8_t cg = (combo_stage >= 3u) ? 215u : 240u;
        uint8_t cb = (combo_stage >= 3u) ? 115u : 255u;
        add_radial_glow(dst, width, height, tx, ty,
                        (int)((float)width * (0.045f + 0.055f * ease_out)),
                        0.42f * c_env, cr, cg, cb, dirty_out);
    }

    /* 扩散星芒涟漪环（12 颗环状流光点） */
    float ring_r = (float)width * (0.032f + 0.165f * ease_out);
    for (int i = 0; i < 12; ++i) {
        float ang = (float)i * (float)(2.0 * M_PI / 12.0) + p * 0.85f;
        int px = tx + (int)lroundf(cosf(ang) * ring_r);
        int py = ty + (int)lroundf(sinf(ang) * ring_r);
        bool gold = ((i + combo_stage) % 2 == 0);
        add_sparkle_dot(dst, width, height, px, py,
                        (i % 3 == 0 && p < 0.55f) ? 3 : 2,
                        fade * 0.78f,
                        gold ? 255u : 135u, gold ? 222u : 242u, gold ? 128u : 255u,
                        dirty_out);
    }

    /* 10 颗四散飞溅星芒（带不同初速度与轻微下落弧线） */
    for (int i = 0; i < 10; ++i) {
        float base_a = (float)i * (float)(2.0 * M_PI / 10.0) + 0.31f + (float)combo_stage * 0.4f;
        float spd = 0.75f + 0.45f * (float)(i % 3);
        float dist = (float)width * (0.025f + 0.185f * spd * ease_out);
        int px = tx + (int)lroundf(cosf(base_a) * dist);
        int py = ty + (int)lroundf(sinf(base_a) * dist + (float)height * 0.045f * p * p);
        bool warm = (i % 3 == 0) || (combo_stage == 4u);
        int dot_r = (p < 0.40f && (i % 2 == 0)) ? 4 : 2;
        add_sparkle_dot(dst, width, height, px, py, dot_r,
                        fade * 0.92f,
                        warm ? 255u : 175u, warm ? 195u : 246u, warm ? 140u : 255u,
                        dirty_out);
    }
}

/* 60 FPS 双眸星光微颤（仅在睁眼态叠加，随视线方向微调） */
static void add_eye_sparkle_shimmer(uint16_t *dst, uint16_t width, uint16_t height,
                                    float t_sec, int gaze_dx,
                                    botbod_bbhd_rect_t *dirty_out) {
    /* 依据 Starling 466P 圆形安全区左右眼中心，取上内侧高光星点坐标 */
    int lx = (int)lroundf((float)width * 0.362f) + gaze_dx;
    int ly = (int)lroundf((float)height * 0.436f);
    int rx = (int)lroundf((float)width * 0.636f) + gaze_dx;
    int ry = (int)lroundf((float)height * 0.438f);

    float tw1 = 0.5f + 0.5f * sinf(t_sec * 4.4f);
    float tw2 = 0.5f + 0.5f * sinf(t_sec * 4.4f + 1.15f);
    int dy_j = (int)lroundf(sinf(t_sec * 2.1f) * 1.0f);

    add_sparkle_dot(dst, width, height, lx, ly + dy_j, 2, 0.24f + 0.28f * tw1,
                    225, 250, 255, dirty_out);
    add_sparkle_dot(dst, width, height, rx, ry + dy_j, 2, 0.24f + 0.28f * tw2,
                    225, 250, 255, dirty_out);
}

static inline float bbhd_smoothstep01(float u) {
    if (u <= 0.0f) return 0.0f;
    if (u >= 1.0f) return 1.0f;
    return u * u * (3.0f - 2.0f * u);
}

/* 单次非对称平滑眨眼窗口曲线（0.0=全睁 .. 1.0=全闭） */
static float eval_blink_pulse(uint32_t dt, uint32_t close_ms,
                              uint32_t hold_ms, uint32_t open_ms) {
    if (dt < close_ms) {
        return bbhd_smoothstep01((float)dt / (float)close_ms);
    }
    if (dt < close_ms + hold_ms) {
        return 1.0f;
    }
    if (dt < close_ms + hold_ms + open_ms) {
        float u = (float)(dt - close_ms - hold_ms) / (float)open_ms;
        return 1.0f - bbhd_smoothstep01(u);
    }
    return 0.0f;
}

/* 60 FPS 连续自然眨眼进度（0.0=全睁 .. 1.0=全闭，含俏皮双连眨，每 16.8ms 平滑递进） */
static float compute_natural_blink_progress(uint32_t state_ms, uint32_t seed_salt) {
    static const uint32_t k_periods[6] = {2650u, 4150u, 3250u, 5050u, 2900u, 3750u};
    const uint32_t total_cycle = 21750u;
    uint32_t t = (state_ms + seed_salt) % total_cycle;
    uint32_t seg = 0u;
    while (seg < 5u && t >= k_periods[seg]) {
        t -= k_periods[seg];
        seg++;
    }
    uint32_t trig = 1080u + (seg * 137u) % 420u;
    if (t >= trig) {
        uint32_t dt = t - trig;
        /* 快速平滑闭眼 52ms -> 全闭停顿 44ms -> 柔和回睁 86ms */
        float p1 = eval_blink_pulse(dt, 52u, 44u, 86u);
        if (p1 > 0.0f) return p1;
        /* 第 1、4 周期触发间隔约 225ms 的俏皮双连眨 */
        if ((seg == 1u || seg == 4u) && dt >= 225u) {
            return eval_blink_pulse(dt - 225u, 46u, 38u, 76u);
        }
    }
    return 0.0f;
}

/* 将连续眨眼进度 bp (0..1) 映射至三层合成槽：0..0.5 线性混入半闭眼，0.5..1.0 半闭眼向全闭眼线性过渡 */
static void apply_continuous_blink_layers(const botbod_bbhd_engine_t *eng,
                                          bool waking_base, float bp,
                                          uint8_t *io_face_b, uint8_t *io_alpha_b,
                                          uint8_t *io_face_c, uint8_t *io_alpha_c) {
    if (bp <= 0.015f) {
        return;
    }
    uint8_t half_id = (waking_base && eng->layers[BOTBOD_BBHD_LAYER_WAKING_BLINK_HALF].rgb565)
                          ? (uint8_t)BOTBOD_BBHD_LAYER_WAKING_BLINK_HALF
                          : (uint8_t)BOTBOD_BBHD_LAYER_BLINK_HALF;
    uint8_t full_id = (waking_base && eng->layers[BOTBOD_BBHD_LAYER_WAKING_BLINK].rgb565)
                          ? (uint8_t)BOTBOD_BBHD_LAYER_WAKING_BLINK
                          : (uint8_t)BOTBOD_BBHD_LAYER_BLINK;
    if (bp <= 0.5f) {
        unsigned a = (unsigned)lroundf(bp * 2.0f * 32.0f);
        if (a > 32u) a = 32u;
        if (a > 0u) {
            if (*io_face_b == 0xFFu) {
                *io_face_b = half_id;
                *io_alpha_b = (uint8_t)a;
            } else {
                *io_face_c = half_id;
                *io_alpha_c = (uint8_t)a;
            }
        }
    } else {
        unsigned a = (unsigned)lroundf((bp - 0.5f) * 2.0f * 32.0f);
        if (a > 32u) a = 32u;
        *io_face_b = half_id;
        *io_alpha_b = 32u;
        if (a > 0u) {
            *io_face_c = full_id;
            *io_alpha_c = (uint8_t)a;
        }
    }
}

/* 31 位零碰撞精确打包三层静态面部签名（1b base + 3*(4b layer + 6b alpha) = 31 bit） */
static inline uint32_t pack_face_sig3(uint8_t want_base,
                                      uint8_t fa, uint8_t aa,
                                      uint8_t fb, uint8_t ab,
                                      uint8_t fc, uint8_t ac) {
    uint32_t b = (uint32_t)(want_base & 1u);
    uint32_t la = (fa == 0xFFu) ? 15u : (uint32_t)(fa & 15u);
    uint32_t lb = (fb == 0xFFu) ? 15u : (uint32_t)(fb & 15u);
    uint32_t lc = (fc == 0xFFu) ? 15u : (uint32_t)(fc & 15u);
    return (b << 30) |
           (la << 26) | ((uint32_t)(aa & 63u) << 20) |
           (lb << 16) | ((uint32_t)(ab & 63u) << 10) |
           (lc << 6) | (uint32_t)(ac & 63u);
}

bool botbod_bbhd_engine_render_frame_q8(botbod_bbhd_engine_t *eng,
                                        botbod_bbhd_surface_state_t *surf,
                                        uint16_t *dst_rgb565,
                                        const botbod_bbhd_pose_t *pose,
                                        const botbod_bbhd_interact_t *interact,
                                        int *out_offset_y_q8) {
    if (!eng || !eng->loaded || !surf || !dst_rgb565 || !pose) {
        return false;
    }
    if (eng->on_demand &&
        !botbod_bbhd_engine_prepare_state(eng, pose->state)) {
        return false;
    }

    const uint16_t w = eng->width;
    const uint16_t h = eng->height;
    const bool combo_active_early =
        (interact != NULL && interact->combo_stage >= 1u && interact->combo_stage <= 4u &&
         interact->combo_age_ms < 2200u);
    const uint8_t want_base =
        (!combo_active_early && pose->state == BOTBOD_BBHD_STATE_WAKING &&
         eng->layers[BOTBOD_BBHD_LAYER_BASE_WAKING].rgb565 != NULL)
            ? (uint8_t)BOTBOD_BBHD_LAYER_BASE_WAKING
            : (uint8_t)BOTBOD_BBHD_LAYER_BASE_MASTER;
    const uint16_t *base_px = eng->layers[want_base].rgb565;
    if (!base_px) {
        return false;
    }

    /* 1. 更新 60 FPS 实时音频平滑包络（用于说话真实对口型与倾听/说话声波光弧） */
    uint32_t dt_ms = 16u;
    if (eng->last_time_ms > 0u && pose->time_ms >= eng->last_time_ms) {
        uint32_t raw_dt = pose->time_ms - eng->last_time_ms;
        dt_ms = raw_dt > 120u ? 120u : (raw_dt == 0u ? 1u : raw_dt);
    }
    eng->last_time_ms = pose->time_ms;
    if (pose->state != eng->last_state) {
        eng->last_state = pose->state;
        eng->heard_voice = false;
        eng->quiet_ms = 0u;
    }
    float clamped_lvl = pose->audio_level;
    if (clamped_lvl < 0.0f) clamped_lvl = 0.0f;
    if (clamped_lvl > 1.0f) clamped_lvl = 1.0f;
    float alpha = (float)dt_ms * 0.018f;
    if (alpha > 1.0f) alpha = 1.0f;
    eng->smooth_level += (clamped_lvl - eng->smooth_level) * alpha;
    if (pose->state == BOTBOD_BBHD_STATE_SPEAKING && pose->speaking_live) {
        if (clamped_lvl > 0.045f) {
            eng->heard_voice = true;
            eng->quiet_ms = 0u;
        } else {
            eng->quiet_ms += dt_ms;
        }
    }

    /* 2. 计算 60 FPS 连续三层五官混合参数与亚像素垂直呼吸偏移 offset_y_px */
    const int star_cx = (int)lroundf((float)w * 0.497f);
    const int star_cy = (int)lroundf((float)h * 0.776f);
    const float t_sec = (float)pose->time_ms * 0.001f;
    const float st_sec = (float)pose->state_ms * 0.001f;
    float offset_y_px = 0.0f;

    uint8_t face_a = 0xFFu, face_a_alpha = 0u;
    uint8_t face_b = 0xFFu, face_b_alpha = 0u;
    uint8_t face_c = 0xFFu, face_c_alpha = 0u;
    float speak_visual_energy = 0.0f;
    float blink_progress = 0.0f;
    int gaze_dx = 0;

    /* 指尖连招交互判定（审批高危态优先，不被轻拍覆盖） */
    bool combo_active = (interact != NULL &&
                         interact->combo_stage >= 1u &&
                         interact->combo_stage <= 4u &&
                         interact->combo_age_ms < 2200u &&
                         pose->state != BOTBOD_BBHD_STATE_APPROVAL);

    if (combo_active) {
        uint32_t cms = interact->combo_age_ms;
        if (interact->combo_stage == 1u) {
            /* 第 1 段连招：双颊暖粉腮红深笑（前 140ms 连续淡入、末 260ms 连续淡出）+ 亚像素欢快点头 */
            float env_in = (cms < 140u) ? bbhd_smoothstep01((float)cms / 140.0f) : 1.0f;
            float env_out = (cms > 1940u) ? (1.0f - bbhd_smoothstep01((float)(cms - 1940u) / 260.0f)) : 1.0f;
            unsigned sa = (unsigned)lroundf(env_in * env_out * 32.0f);
            if (sa > 0u) {
                face_a = (uint8_t)BOTBOD_BBHD_LAYER_SMILE_DEEP;
                face_a_alpha = (uint8_t)sa;
            }
            if (cms < 520u) {
                float p = (float)cms / 520.0f;
                offset_y_px = -sinf(p * (float)M_PI * 2.0f) * (1.0f - p) * 4.5f;
            } else {
                offset_y_px = sinf(t_sec * (float)(2.0 * M_PI / 3.2)) * 2.2f;
            }
            blink_progress = compute_natural_blink_progress(cms, 300u);
            apply_continuous_blink_layers(eng, false, blink_progress,
                                          &face_b, &face_b_alpha, &face_c, &face_c_alpha);
        } else if (interact->combo_stage == 2u) {
            /* 第 2 段连招：全程 60 FPS 连续眨眼过桥左右好奇回眸，零硬切重影 */
            bool has_wl = (eng->layers[BOTBOD_BBHD_LAYER_WORK_LEFT].rgb565 != NULL);
            bool has_wr = (eng->layers[BOTBOD_BBHD_LAYER_WORK_RIGHT].rgb565 != NULL);
            if (cms < 160u) {
                /* 0..160ms：自然闭眼至 75ms 谷底切入左看再平滑睁开 */
                blink_progress = eval_blink_pulse(cms, 60u, 30u, 70u);
                if (cms >= 75u && has_wl) {
                    face_a = (uint8_t)BOTBOD_BBHD_LAYER_WORK_LEFT;
                    face_a_alpha = 32u;
                    gaze_dx = -9;
                }
                offset_y_px = -2.0f * bbhd_smoothstep01((float)cms / 160.0f);
            } else if (cms < 880u) {
                if (has_wl) {
                    face_a = (uint8_t)BOTBOD_BBHD_LAYER_WORK_LEFT;
                    face_a_alpha = 32u;
                    gaze_dx = -9;
                }
                offset_y_px = -2.0f + sinf((float)cms * 0.005f) * 0.8f;
            } else if (cms < 1050u) {
                /* 880..1050ms：连续眨眼过桥从左看无痕切换右看 */
                uint32_t dt = cms - 880u;
                blink_progress = eval_blink_pulse(dt, 60u, 35u, 75u);
                if (dt < 80u && has_wl) {
                    face_a = (uint8_t)BOTBOD_BBHD_LAYER_WORK_LEFT;
                    face_a_alpha = 32u;
                    gaze_dx = -9;
                } else if (dt >= 80u && has_wr) {
                    face_a = (uint8_t)BOTBOD_BBHD_LAYER_WORK_RIGHT;
                    face_a_alpha = 32u;
                    gaze_dx = 9;
                }
                offset_y_px = -2.0f;
            } else if (cms < 1820u) {
                if (has_wr) {
                    face_a = (uint8_t)BOTBOD_BBHD_LAYER_WORK_RIGHT;
                    face_a_alpha = 32u;
                    gaze_dx = 9;
                }
                offset_y_px = -2.0f + sinf((float)cms * 0.005f) * 0.8f;
            } else if (cms < 1990u) {
                /* 1820..1990ms：连续眨眼过桥从右看切回微笑 */
                uint32_t dt = cms - 1820u;
                blink_progress = eval_blink_pulse(dt, 60u, 35u, 75u);
                if (dt < 80u && has_wr) {
                    face_a = (uint8_t)BOTBOD_BBHD_LAYER_WORK_RIGHT;
                    face_a_alpha = 32u;
                    gaze_dx = 9;
                } else if (dt >= 80u) {
                    face_a = (uint8_t)BOTBOD_BBHD_LAYER_SMILE_DEEP;
                    face_a_alpha = 22u;
                }
                offset_y_px = -2.0f * (1.0f - bbhd_smoothstep01((float)dt / 170.0f));
            } else {
                float fout = 1.0f - bbhd_smoothstep01((float)(cms - 1990u) / 210.0f);
                unsigned sa = (unsigned)lroundf(fout * 22.0f);
                if (sa > 0u) {
                    face_a = (uint8_t)BOTBOD_BBHD_LAYER_SMILE_DEEP;
                    face_a_alpha = (uint8_t)sa;
                }
                offset_y_px = 0.0f;
            }
            apply_continuous_blink_layers(eng, false, blink_progress,
                                          &face_b, &face_b_alpha, &face_c, &face_c_alpha);
        } else if (interact->combo_stage == 3u) {
            /* 第 3 段连招：月牙弯眼大笑连续淡入淡出 + 亚像素蓄力弹性高跳 */
            bool has_cel = (eng->layers[BOTBOD_BBHD_LAYER_CELEBRATE].rgb565 != NULL);
            if (cms < 140u) {
                float u = bbhd_smoothstep01((float)cms / 140.0f);
                face_a = (uint8_t)BOTBOD_BBHD_LAYER_SMILE_DEEP;
                face_a_alpha = 32u;
                if (has_cel) {
                    unsigned ca = (unsigned)lroundf(u * 32.0f);
                    if (ca > 0u) {
                        face_b = (uint8_t)BOTBOD_BBHD_LAYER_CELEBRATE;
                        face_b_alpha = (uint8_t)ca;
                    }
                }
                offset_y_px = 3.2f * sinf(u * (float)M_PI);
            } else if (cms < 1520u && has_cel) {
                face_a = (uint8_t)BOTBOD_BBHD_LAYER_CELEBRATE;
                face_a_alpha = 32u;
                float p = (float)(cms - 140u) / 1380.0f;
                float hop = (p < 0.65f)
                                ? sinf((p / 0.65f) * (float)M_PI) * 10.5f
                                : sinf(((p - 0.65f) / 0.35f) * (float)M_PI) * 4.5f;
                offset_y_px = -hop;
            } else {
                float u = bbhd_smoothstep01((float)(cms - 1520u) / 160.0f);
                face_a = (uint8_t)BOTBOD_BBHD_LAYER_SMILE_DEEP;
                face_a_alpha = 32u;
                if (has_cel && u < 1.0f) {
                    unsigned ca = (unsigned)lroundf((1.0f - u) * 32.0f);
                    if (ca > 0u) {
                        face_b = (uint8_t)BOTBOD_BBHD_LAYER_CELEBRATE;
                        face_b_alpha = (uint8_t)ca;
                    }
                }
                offset_y_px = 0.0f;
            }
        } else {
            /* 第 4 段连招：双层金色魔法星环爆发 + 连续淡入月牙欢笑亚像素悬浮 */
            bool has_cel = (eng->layers[BOTBOD_BBHD_LAYER_CELEBRATE].rgb565 != NULL);
            if (cms < 1750u && has_cel) {
                float fin = (cms < 120u) ? bbhd_smoothstep01((float)cms / 120.0f) : 1.0f;
                float fout = (cms > 1590u) ? (1.0f - bbhd_smoothstep01((float)(cms - 1590u) / 160.0f)) : 1.0f;
                unsigned ca = (unsigned)lroundf(fin * fout * 32.0f);
                face_a = (uint8_t)BOTBOD_BBHD_LAYER_SMILE_DEEP;
                face_a_alpha = 32u;
                if (ca >= 32u) {
                    face_a = (uint8_t)BOTBOD_BBHD_LAYER_CELEBRATE;
                    face_a_alpha = 32u;
                } else if (ca > 0u) {
                    face_b = (uint8_t)BOTBOD_BBHD_LAYER_CELEBRATE;
                    face_b_alpha = (uint8_t)ca;
                }
                float p = (float)cms / 1750.0f;
                offset_y_px = -(sinf(p * (float)M_PI) * 7.5f +
                                sinf(p * (float)M_PI * 4.0f) * 1.5f);
            } else {
                float fout = 1.0f - bbhd_smoothstep01((float)(cms - 1750u) / 450.0f);
                unsigned sa = (unsigned)lroundf(fout * 32.0f);
                if (sa > 0u) {
                    face_a = (uint8_t)BOTBOD_BBHD_LAYER_SMILE_DEEP;
                    face_a_alpha = (uint8_t)sa;
                }
                offset_y_px = 0.0f;
            }
        }
    } else {
        switch (pose->state) {
            case BOTBOD_BBHD_STATE_IDLE: {
                /* 60 FPS 亚像素温柔呼吸（±3.2 px 连续曲线，彻底消除 270ms 跳 1 像素步进感） */
                float breath_sin = sinf(t_sec * (float)(2.0 * M_PI / 3.2) - 0.5f);
                offset_y_px = breath_sin * 3.2f;

                /* 16.8 秒大周期：在 60 FPS 连续眨眼掩护下好奇左右张望回眸 */
                uint32_t glance_ph = pose->state_ms % 16800u;
                bool has_work_l = (eng->layers[BOTBOD_BBHD_LAYER_WORK_LEFT].rgb565 != NULL);
                bool has_work_r = (eng->layers[BOTBOD_BBHD_LAYER_WORK_RIGHT].rgb565 != NULL);

                if (has_work_l && glance_ph >= 4200u && glance_ph < 5960u) {
                    uint32_t dt = glance_ph - 4200u;
                    if (dt < 170u) {
                        blink_progress = eval_blink_pulse(dt, 60u, 35u, 75u);
                        if (dt >= 80u) {
                            face_a = (uint8_t)BOTBOD_BBHD_LAYER_WORK_LEFT;
                            face_a_alpha = 32u;
                            gaze_dx = -9;
                        }
                    } else if (dt < 1590u) {
                        face_a = (uint8_t)BOTBOD_BBHD_LAYER_WORK_LEFT;
                        face_a_alpha = 32u;
                        gaze_dx = -9;
                    } else {
                        uint32_t d2 = dt - 1590u;
                        blink_progress = eval_blink_pulse(d2, 60u, 35u, 75u);
                        if (d2 < 80u) {
                            face_a = (uint8_t)BOTBOD_BBHD_LAYER_WORK_LEFT;
                            face_a_alpha = 32u;
                            gaze_dx = -9;
                        }
                    }
                    apply_continuous_blink_layers(eng, false, blink_progress,
                                                  &face_b, &face_b_alpha, &face_c, &face_c_alpha);
                } else if (has_work_r && glance_ph >= 11600u && glance_ph < 13360u) {
                    uint32_t dt = glance_ph - 11600u;
                    if (dt < 170u) {
                        blink_progress = eval_blink_pulse(dt, 60u, 35u, 75u);
                        if (dt >= 80u) {
                            face_a = (uint8_t)BOTBOD_BBHD_LAYER_WORK_RIGHT;
                            face_a_alpha = 32u;
                            gaze_dx = 9;
                        }
                    } else if (dt < 1590u) {
                        face_a = (uint8_t)BOTBOD_BBHD_LAYER_WORK_RIGHT;
                        face_a_alpha = 32u;
                        gaze_dx = 9;
                    } else {
                        uint32_t d2 = dt - 1590u;
                        blink_progress = eval_blink_pulse(d2, 60u, 35u, 75u);
                        if (d2 < 80u) {
                            face_a = (uint8_t)BOTBOD_BBHD_LAYER_WORK_RIGHT;
                            face_a_alpha = 32u;
                            gaze_dx = 9;
                        }
                    }
                    apply_continuous_blink_layers(eng, false, blink_progress,
                                                  &face_b, &face_b_alpha, &face_c, &face_c_alpha);
                } else {
                    /* 取消 6 阶微笑量化：32 级满精度每帧连续微笑呼吸（0..28 逐级丝滑流动） */
                    float smile_w =
                        0.5f + 0.5f * sinf(st_sec * (float)(2.0 * M_PI / 3.2) - 0.8f);
                    unsigned smile_a = (unsigned)lroundf(smile_w * 28.0f);
                    if (smile_a > 0u) {
                        face_a = (uint8_t)BOTBOD_BBHD_LAYER_SMILE_DEEP;
                        face_a_alpha = (uint8_t)smile_a;
                    }
                    blink_progress = compute_natural_blink_progress(pose->state_ms, 0u);
                    apply_continuous_blink_layers(eng, false, blink_progress,
                                                  &face_b, &face_b_alpha, &face_c, &face_c_alpha);
                }
                break;
            }

            case BOTBOD_BBHD_STATE_WAKING: {
                offset_y_px = -1.2f + sinf(st_sec * (float)(2.0 * M_PI / 1.8)) * 1.8f;
                blink_progress = compute_natural_blink_progress(pose->state_ms, 1900u);
                apply_continuous_blink_layers(eng, true, blink_progress,
                                              &face_b, &face_b_alpha, &face_c, &face_c_alpha);
                break;
            }

            case BOTBOD_BBHD_STATE_WORKING: {
                /* 3.2 秒思考周期：全程 60 FPS 连续眨眼过桥左右凝眸切换，零双瞳重影、零硬切 */
                offset_y_px = sinf(st_sec * (float)(2.0 * M_PI / 3.2)) * 2.2f;
                uint32_t ph = pose->state_ms % 3200u;
                bool has_wl = (eng->layers[BOTBOD_BBHD_LAYER_WORK_LEFT].rgb565 != NULL);
                bool has_wr = (eng->layers[BOTBOD_BBHD_LAYER_WORK_RIGHT].rgb565 != NULL);
                if (ph < 1410u) {
                    if (has_wl) {
                        face_a = (uint8_t)BOTBOD_BBHD_LAYER_WORK_LEFT;
                        face_a_alpha = 32u;
                        gaze_dx = -9;
                    }
                } else if (ph < 1590u) {
                    uint32_t dt = ph - 1410u;
                    blink_progress = eval_blink_pulse(dt, 62u, 40u, 78u);
                    if (dt < 82u && has_wl) {
                        face_a = (uint8_t)BOTBOD_BBHD_LAYER_WORK_LEFT;
                        face_a_alpha = 32u;
                        gaze_dx = -9;
                    } else if (dt >= 82u && has_wr) {
                        face_a = (uint8_t)BOTBOD_BBHD_LAYER_WORK_RIGHT;
                        face_a_alpha = 32u;
                        gaze_dx = 9;
                    }
                } else if (ph < 3010u) {
                    if (has_wr) {
                        face_a = (uint8_t)BOTBOD_BBHD_LAYER_WORK_RIGHT;
                        face_a_alpha = 32u;
                        gaze_dx = 9;
                    }
                } else {
                    uint32_t dt = ph - 3010u;
                    blink_progress = eval_blink_pulse(dt, 62u, 40u, 78u);
                    if (dt < 82u && has_wr) {
                        face_a = (uint8_t)BOTBOD_BBHD_LAYER_WORK_RIGHT;
                        face_a_alpha = 32u;
                        gaze_dx = 9;
                    } else if (dt >= 82u && has_wl) {
                        face_a = (uint8_t)BOTBOD_BBHD_LAYER_WORK_LEFT;
                        face_a_alpha = 32u;
                        gaze_dx = -9;
                    }
                }
                apply_continuous_blink_layers(eng, false, blink_progress,
                                              &face_b, &face_b_alpha, &face_c, &face_c_alpha);
                break;
            }

            case BOTBOD_BBHD_STATE_SPEAKING: {
                /* 60 FPS 全连续帧间口型插值（SMILE_DEEP <-> SPEAK_OH <-> SPEAK_AH 32 级丝滑 Morph） */
                bool use_live = pose->speaking_live && eng->heard_voice;
                float mouth_open = 0.0f; /* 0.0=SMILE_DEEP, 1.0=SPEAK_OH, 2.0=SPEAK_AH */
                if (use_live) {
                    if (eng->quiet_ms > 240u || eng->smooth_level < 0.04f) {
                        mouth_open = 0.08f;
                        speak_visual_energy = 0.12f;
                    } else {
                        float syl_mod = 0.82f + 0.18f * sinf(st_sec * 18.0f);
                        float norm = eng->smooth_level * 2.6f * syl_mod;
                        if (norm > 2.0f) norm = 2.0f;
                        mouth_open = norm;
                        speak_visual_energy = eng->smooth_level;
                    }
                } else {
                    /* 多谐波抑扬顿挫连续韵律函数，彻底替代原 160~260ms 阶梯硬切 */
                    float th = st_sec * (float)(2.0 * M_PI / 1.8);
                    float wave = 0.92f + 0.56f * sinf(3.0f * th) +
                                 0.34f * sinf(5.0f * th + 0.7f) +
                                 0.18f * cosf(7.0f * th - 0.4f);
                    if (wave < 0.0f) wave = 0.0f;
                    if (wave > 2.0f) wave = 2.0f;
                    mouth_open = wave;
                    speak_visual_energy = 0.12f + 0.42f * wave;
                }
                offset_y_px = -speak_visual_energy * 2.6f *
                              (0.5f + 0.5f * sinf(st_sec * 11.0f));
                if (mouth_open <= 1.0f) {
                    face_a = (uint8_t)BOTBOD_BBHD_LAYER_SMILE_DEEP;
                    face_a_alpha = 32u;
                    unsigned oa = (unsigned)lroundf(mouth_open * 32.0f);
                    if (oa >= 32u) {
                        face_a = (uint8_t)BOTBOD_BBHD_LAYER_SPEAK_OH;
                        face_a_alpha = 32u;
                    } else if (oa > 0u) {
                        face_b = (uint8_t)BOTBOD_BBHD_LAYER_SPEAK_OH;
                        face_b_alpha = (uint8_t)oa;
                    }
                } else {
                    face_a = (uint8_t)BOTBOD_BBHD_LAYER_SPEAK_OH;
                    face_a_alpha = 32u;
                    unsigned aa = (unsigned)lroundf((mouth_open - 1.0f) * 32.0f);
                    if (aa >= 32u) {
                        face_a = (uint8_t)BOTBOD_BBHD_LAYER_SPEAK_AH;
                        face_a_alpha = 32u;
                    } else if (aa > 0u) {
                        face_b = (uint8_t)BOTBOD_BBHD_LAYER_SPEAK_AH;
                        face_b_alpha = (uint8_t)aa;
                    }
                }
                blink_progress = compute_natural_blink_progress(pose->state_ms, 740u);
                apply_continuous_blink_layers(eng, false, blink_progress,
                                              &face_b, &face_b_alpha, &face_c, &face_c_alpha);
                break;
            }

            case BOTBOD_BBHD_STATE_APPROVAL: {
                float fin = (pose->state_ms < 120u)
                                ? bbhd_smoothstep01((float)pose->state_ms / 120.0f)
                                : 1.0f;
                face_a = (uint8_t)BOTBOD_BBHD_LAYER_APPROVAL;
                face_a_alpha = (uint8_t)lroundf(fin * 32.0f);
                if (face_a_alpha == 0u) face_a_alpha = 1u;
                offset_y_px = sinf(st_sec * (float)(2.0 * M_PI / 1.8)) * 1.4f;
                break;
            }

            case BOTBOD_BBHD_STATE_CELEBRATE: {
                uint32_t ms = pose->state_ms;
                bool has_cel = (eng->layers[BOTBOD_BBHD_LAYER_CELEBRATE].rgb565 != NULL);
                if (ms < 132u) {
                    float u = bbhd_smoothstep01((float)ms / 132.0f);
                    face_a = (uint8_t)BOTBOD_BBHD_LAYER_SMILE_DEEP;
                    face_a_alpha = 32u;
                    if (has_cel) {
                        unsigned ca = (unsigned)lroundf(u * 32.0f);
                        if (ca > 0u) {
                            face_b = (uint8_t)BOTBOD_BBHD_LAYER_CELEBRATE;
                            face_b_alpha = (uint8_t)ca;
                        }
                    }
                    offset_y_px = 2.4f * sinf(u * (float)M_PI);
                } else if (ms < 1420u && has_cel) {
                    face_a = (uint8_t)BOTBOD_BBHD_LAYER_CELEBRATE;
                    face_a_alpha = 32u;
                    float p = (float)(ms - 132u) / 1288.0f;
                    offset_y_px = -sinf(p * (float)M_PI) * 9.0f;
                } else {
                    float u = bbhd_smoothstep01((float)(ms - 1420u) / 150.0f);
                    face_a = (uint8_t)BOTBOD_BBHD_LAYER_SMILE_DEEP;
                    face_a_alpha = 32u;
                    if (has_cel && u < 1.0f) {
                        unsigned ca = (unsigned)lroundf((1.0f - u) * 32.0f);
                        if (ca > 0u) {
                            face_b = (uint8_t)BOTBOD_BBHD_LAYER_CELEBRATE;
                            face_b_alpha = (uint8_t)ca;
                        }
                    }
                    offset_y_px = 0.0f;
                }
                break;
            }

            default:
                break;
        }
    }

    /* 按需缓存兜底防线：任何所选热区图层尚未驻留内存时自动回退无叠加，绝不空指针解引用或错位高光 */
    if (face_a != 0xFFu &&
        (face_a >= (uint8_t)BOTBOD_BBHD_LAYER_COUNT || eng->layers[face_a].rgb565 == NULL)) {
        face_a = 0xFFu;
        face_a_alpha = 0u;
        gaze_dx = 0;
    }
    if (face_b != 0xFFu &&
        (face_b >= (uint8_t)BOTBOD_BBHD_LAYER_COUNT || eng->layers[face_b].rgb565 == NULL)) {
        face_b = 0xFFu;
        face_b_alpha = 0u;
    }
    if (face_c != 0xFFu &&
        (face_c >= (uint8_t)BOTBOD_BBHD_LAYER_COUNT || eng->layers[face_c].rgb565 == NULL)) {
        face_c = 0xFFu;
        face_c_alpha = 0u;
    }

    uint32_t new_face_sig = pack_face_sig3(want_base,
                                           face_a, face_a_alpha,
                                           face_b, face_b_alpha,
                                           face_c, face_c_alpha);

    botbod_bbhd_rect_t new_face_dirty;
    botbod_bbhd_rect_t new_fx_dirty;
    botbod_bbhd_rect_t new_eye_dirty;
    memset(&new_face_dirty, 0, sizeof(new_face_dirty));
    memset(&new_fx_dirty, 0, sizeof(new_fx_dirty));
    memset(&new_eye_dirty, 0, sizeof(new_eye_dirty));

    /* 3. 双轨增量复原与三层 60 FPS 连续面部合成（稀疏差分全闭环，逐比特严格等价于空白底图全量重绘） */
    bbhd_surf_sparse_track_t *track = bbhd_surf_track_get(surf);
    const bbhd_sparse_diff_t *sd_a =
        (face_a != 0xFFu && face_a_alpha > 0u) ? bbhd_sparse_get(eng, face_a, base_px) : NULL;
    const bbhd_sparse_diff_t *sd_b =
        (face_b != 0xFFu && face_b_alpha > 0u) ? bbhd_sparse_get(eng, face_b, base_px) : NULL;
    const bbhd_sparse_diff_t *sd_c =
        (face_c != 0xFFu && face_c_alpha > 0u) ? bbhd_sparse_get(eng, face_c, base_px) : NULL;

    bool need_retrack = true;
    if (!surf->base_seeded || surf->active_base_idx != want_base ||
        surf->width != w || surf->height != h) {
        /* 若已铺底且仅在 BASE_MASTER <-> BASE_WAKING 间热切，利用双向稀疏跨度表仅拷贝 ~115KB 真实差异段 */
        bool fast_base_swap =
            (surf->base_seeded && surf->width == w && surf->height == h &&
             surf->active_base_idx != want_base &&
             s_base_diff.eng == eng && s_base_diff.height == h &&
             s_base_diff.spans != NULL && s_base_diff.span_count > 0u &&
             s_base_diff.base0 == eng->layers[BOTBOD_BBHD_LAYER_BASE_MASTER].rgb565 &&
             s_base_diff.base1 == eng->layers[BOTBOD_BBHD_LAYER_BASE_WAKING].rgb565);
        const uint16_t *old_base_px =
            (fast_base_swap && surf->active_base_idx < BOTBOD_BBHD_LAYER_COUNT)
                ? eng->layers[surf->active_base_idx].rgb565
                : NULL;
        if (fast_base_swap && old_base_px != NULL) {
            /* 1. 先按精确小脏块与旧面部将 dst 完整恢复到旧底图（仅几十 KB） */
            if (surf->eye_fx_dirty.valid) {
                restore_rect_from_base(dst_rgb565, old_base_px, w, &surf->eye_fx_dirty);
            }
            if (track != NULL && track->fx_list_valid && track->fx_list.rects != NULL &&
                track->dst_ptr == dst_rgb565 && track->base_idx == surf->active_base_idx) {
                for (uint8_t fi = 0u; fi < track->fx_list.count; ++fi) {
                    const bbhd_small_rect_t *sr = &track->fx_list.rects[fi];
                    botbod_bbhd_rect_t fr = {sr->x0, sr->y0, sr->x1, sr->y1, true};
                    restore_rect_from_base(dst_rgb565, old_base_px, w, &fr);
                }
            } else if (surf->fx_dirty.valid) {
                restore_rect_from_base(dst_rgb565, old_base_px, w, &surf->fx_dirty);
            }
            bool old_sp_ok = (track != NULL && track->all_sparse &&
                              track->dst_ptr == dst_rgb565 && track->base_idx == surf->active_base_idx);
            if (old_sp_ok) {
                for (uint8_t ti = 0u; ti < track->layer_cnt; ++ti) {
                    if (!bbhd_sparse_get(eng, track->layers[ti], old_base_px)) {
                        old_sp_ok = false;
                        break;
                    }
                }
            }
            if (old_sp_ok) {
                for (uint8_t ti = 0u; ti < track->layer_cnt; ++ti) {
                    const bbhd_sparse_diff_t *psd = bbhd_sparse_get(eng, track->layers[ti], old_base_px);
                    if (psd) {
                        restore_layer_sparse_to_base(dst_rgb565, w, psd);
                    }
                }
            } else if (surf->face_dirty.valid) {
                restore_rect_from_base(dst_rgb565, old_base_px, w, &surf->face_dirty);
            }
            /* 2. 仅拷贝新旧底图存在差异的稀疏水平跨度（约 115 KB，较整屏 424 KB 砍掉 73%！） */
            const uint32_t *bsp = s_base_diff.spans;
            const uint32_t bsc = s_base_diff.span_count;
            for (uint32_t si = 0u; si < bsc; ++si) {
                uint32_t sp = bsp[si];
                uint16_t y = BBHD_SPAN_Y(sp);
                uint16_t x0 = BBHD_SPAN_X0(sp);
                uint16_t len = BBHD_SPAN_LEN(sp);
                bbhd_yield_account((uint32_t)len * 2u);
                size_t off = (size_t)y * w + x0;
                memcpy(dst_rgb565 + off, base_px + off, (size_t)len * sizeof(uint16_t));
            }
        } else {
            size_t row_bytes = (size_t)w * sizeof(uint16_t);
            for (uint16_t y = 0; y < h; y += 16u) {
                bbhd_maybe_yield();
                uint32_t rem_y = (uint32_t)(h - y);
                uint16_t lines = (uint16_t)((rem_y > 16u) ? 16u : rem_y);
                memcpy(dst_rgb565 + (size_t)y * w, base_px + (size_t)y * w,
                       (size_t)lines * row_bytes);
            }
        }
        surf->width = w;
        surf->height = h;
        surf->fps = eng->fps;
        surf->active_base_idx = want_base;
        surf->base_seeded = true;
        surf->prev_single_layer = 0xFFu;
        if (face_a != 0xFFu && face_a_alpha > 0u) {
            if (sd_a) {
                blit_layer_sparse_from_base(dst_rgb565, w, &eng->layers[face_a], sd_a,
                                            face_a_alpha, &new_face_dirty);
            } else {
                blit_layer_blend_clipped(dst_rgb565, w, &eng->layers[face_a],
                                         face_a_alpha, NULL, &new_face_dirty);
            }
        }
        if (face_b != 0xFFu && face_b_alpha > 0u) {
            if (sd_b && face_a == 0xFFu) {
                blit_layer_sparse_from_base(dst_rgb565, w, &eng->layers[face_b], sd_b,
                                            face_b_alpha, &new_face_dirty);
            } else if (sd_b && sd_a) {
                blit_layer_sparse_overlay_on_single(dst_rgb565, w,
                                                    &eng->layers[face_b], sd_b, face_b_alpha,
                                                    &eng->layers[face_a], sd_a, &new_face_dirty);
            } else {
                blit_layer_blend_clipped(dst_rgb565, w, &eng->layers[face_b],
                                         face_b_alpha, NULL, &new_face_dirty);
            }
        }
        if (face_c != 0xFFu && face_c_alpha > 0u) {
            blit_layer_blend_clipped(dst_rgb565, w, &eng->layers[face_c],
                                     face_c_alpha, NULL, &new_face_dirty);
        }
    } else if (surf->face_sig == new_face_sig) {
        /* 极速快路径：面部热区签名完全一致时，逐块复原独立眼部微脏区与精确粒子小脏块列表，彻底杜绝 251KB 巨框！ */
        bool use_fx_list = (track != NULL && track->fx_list_valid &&
                            track->fx_list.rects != NULL &&
                            track->dst_ptr == dst_rgb565 && track->base_idx == want_base);
        if (surf->eye_fx_dirty.valid) {
            const botbod_bbhd_rect_t *fr = &surf->eye_fx_dirty;
            restore_rect_from_base(dst_rgb565, base_px, w, fr);
            if (face_a != 0xFFu && face_a_alpha > 0u) {
                blit_layer_blend_clipped(dst_rgb565, w, &eng->layers[face_a], face_a_alpha, fr, NULL);
            }
            if (face_b != 0xFFu && face_b_alpha > 0u) {
                blit_layer_blend_clipped(dst_rgb565, w, &eng->layers[face_b], face_b_alpha, fr, NULL);
            }
            if (face_c != 0xFFu && face_c_alpha > 0u) {
                blit_layer_blend_clipped(dst_rgb565, w, &eng->layers[face_c], face_c_alpha, fr, NULL);
            }
        }
        if (use_fx_list) {
            const botbod_bbhd_decoded_layer_t *la_full =
                (face_a != 0xFFu && face_a_alpha >= 32u && eng->layers[face_a].rgb565 != NULL)
                    ? &eng->layers[face_a]
                    : NULL;
            for (uint8_t fi = 0u; fi < track->fx_list.count; ++fi) {
                const bbhd_small_rect_t *sr = &track->fx_list.rects[fi];
                botbod_bbhd_rect_t fr = {sr->x0, sr->y0, sr->x1, sr->y1, true};
                bool covered_by_full_a =
                    (la_full != NULL &&
                     sr->x0 >= la_full->x && sr->y0 >= la_full->y &&
                     sr->x1 <= (uint16_t)(la_full->x + la_full->w) &&
                     sr->y1 <= (uint16_t)(la_full->y + la_full->h));
                if (!covered_by_full_a) {
                    restore_rect_from_base(dst_rgb565, base_px, w, &fr);
                }
                if (face_a != 0xFFu && face_a_alpha > 0u) {
                    blit_layer_blend_clipped(dst_rgb565, w, &eng->layers[face_a], face_a_alpha, &fr, NULL);
                }
                if (face_b != 0xFFu && face_b_alpha > 0u) {
                    blit_layer_blend_clipped(dst_rgb565, w, &eng->layers[face_b], face_b_alpha, &fr, NULL);
                }
                if (face_c != 0xFFu && face_c_alpha > 0u) {
                    blit_layer_blend_clipped(dst_rgb565, w, &eng->layers[face_c], face_c_alpha, &fr, NULL);
                }
            }
        } else if (surf->fx_dirty.valid) {
            const botbod_bbhd_rect_t *fr = &surf->fx_dirty;
            restore_rect_from_base(dst_rgb565, base_px, w, fr);
            if (face_a != 0xFFu && face_a_alpha > 0u) {
                blit_layer_blend_clipped(dst_rgb565, w, &eng->layers[face_a], face_a_alpha, fr, NULL);
            }
            if (face_b != 0xFFu && face_b_alpha > 0u) {
                blit_layer_blend_clipped(dst_rgb565, w, &eng->layers[face_b], face_b_alpha, fr, NULL);
            }
            if (face_c != 0xFFu && face_c_alpha > 0u) {
                blit_layer_blend_clipped(dst_rgb565, w, &eng->layers[face_c], face_c_alpha, fr, NULL);
            }
        }
        new_face_dirty = surf->face_dirty;
        need_retrack = false;
    } else {
        /* 面部连续变化帧：优先按精确小脏块列表复原光效（省 87% 流量），再走全稀疏差分复原与单流绘制 */
        if (surf->eye_fx_dirty.valid) {
            restore_rect_from_base(dst_rgb565, base_px, w, &surf->eye_fx_dirty);
        }
        if (track != NULL && track->fx_list_valid && track->fx_list.rects != NULL &&
            track->dst_ptr == dst_rgb565 && track->base_idx == want_base) {
            for (uint8_t fi = 0u; fi < track->fx_list.count; ++fi) {
                const bbhd_small_rect_t *sr = &track->fx_list.rects[fi];
                botbod_bbhd_rect_t fr = {sr->x0, sr->y0, sr->x1, sr->y1, true};
                restore_rect_from_base(dst_rgb565, base_px, w, &fr);
            }
        } else if (surf->fx_dirty.valid) {
            restore_rect_from_base(dst_rgb565, base_px, w, &surf->fx_dirty);
        }

        bool track_ok = (track != NULL && track->all_sparse &&
                         track->dst_ptr == dst_rgb565 && track->base_idx == want_base);
        if (track_ok) {
            for (uint8_t ti = 0u; ti < track->layer_cnt; ++ti) {
                if (!bbhd_sparse_get(eng, track->layers[ti], base_px)) {
                    track_ok = false;
                    break;
                }
            }
        }

        if (track_ok) {
            /* 若本帧 face_a 可走稀疏直融，则免复原上帧同层 face_a（零冗余写回），仅复原其余上帧稀疏层 */
            uint8_t skip_restore_lid = (sd_a != NULL) ? face_a : 0xFFu;
            for (uint8_t ti = 0u; ti < track->layer_cnt; ++ti) {
                uint8_t plid = track->layers[ti];
                if (plid == skip_restore_lid) {
                    continue;
                }
                const bbhd_sparse_diff_t *psd = bbhd_sparse_get(eng, plid, base_px);
                if (psd) {
                    restore_layer_sparse_to_base(dst_rgb565, w, psd);
                }
            }
            if (face_a != 0xFFu && face_a_alpha > 0u) {
                if (sd_a) {
                    blit_layer_sparse_from_base(dst_rgb565, w, &eng->layers[face_a], sd_a,
                                                face_a_alpha, &new_face_dirty);
                } else {
                    blit_layer_blend_clipped(dst_rgb565, w, &eng->layers[face_a],
                                             face_a_alpha, NULL, &new_face_dirty);
                }
            }
        } else {
            bool direct_face_a = false;
            if (face_a != 0xFFu && face_a_alpha > 0u) {
                const botbod_bbhd_decoded_layer_t *la = &eng->layers[face_a];
                if (la->rgb565 &&
                    (!surf->face_dirty.valid ||
                     (surf->face_dirty.x0 >= la->x && surf->face_dirty.y0 >= la->y &&
                      surf->face_dirty.x1 <= (uint16_t)(la->x + la->w) &&
                      surf->face_dirty.y1 <= (uint16_t)(la->y + la->h)))) {
                    direct_face_a = true;
                }
            }
            if (direct_face_a) {
                bool skip_same = (surf->prev_single_layer == face_a);
                blit_layer_blend_from_base_fast(dst_rgb565, base_px, w, &eng->layers[face_a],
                                                face_a_alpha, skip_same, &new_face_dirty);
            } else {
                if (surf->face_dirty.valid) {
                    restore_rect_from_base(dst_rgb565, base_px, w, &surf->face_dirty);
                }
                if (face_a != 0xFFu && face_a_alpha > 0u) {
                    if (sd_a) {
                        blit_layer_sparse_from_base(dst_rgb565, w, &eng->layers[face_a], sd_a,
                                                    face_a_alpha, &new_face_dirty);
                    } else {
                        blit_layer_blend_clipped(dst_rgb565, w, &eng->layers[face_a],
                                                 face_a_alpha, NULL, &new_face_dirty);
                    }
                }
            }
        }

        if (face_b != 0xFFu && face_b_alpha > 0u) {
            if (sd_b && face_a == 0xFFu) {
                blit_layer_sparse_from_base(dst_rgb565, w, &eng->layers[face_b], sd_b,
                                            face_b_alpha, &new_face_dirty);
            } else if (sd_b && sd_a) {
                blit_layer_sparse_overlay_on_single(dst_rgb565, w,
                                                    &eng->layers[face_b], sd_b, face_b_alpha,
                                                    &eng->layers[face_a], sd_a, &new_face_dirty);
            } else {
                blit_layer_blend_clipped(dst_rgb565, w, &eng->layers[face_b],
                                         face_b_alpha, NULL, &new_face_dirty);
            }
        }
        if (face_c != 0xFFu && face_c_alpha > 0u) {
            blit_layer_blend_clipped(dst_rgb565, w, &eng->layers[face_c],
                                     face_c_alpha, NULL, &new_face_dirty);
        }
    }

    if (need_retrack && track != NULL) {
        track->dst_ptr = dst_rgb565;
        track->base_idx = want_base;
        track->layer_cnt = 0u;
        bool all_sp = true;
        if (face_a != 0xFFu && face_a_alpha > 0u) {
            track->layers[track->layer_cnt++] = face_a;
            if (!sd_a) all_sp = false;
        }
        if (face_b != 0xFFu && face_b_alpha > 0u) {
            track->layers[track->layer_cnt++] = face_b;
            if (!sd_b) all_sp = false;
        }
        if (face_c != 0xFFu && face_c_alpha > 0u) {
            track->layers[track->layer_cnt++] = face_c;
            if (!sd_c) all_sp = false;
        }
        track->all_sparse = all_sp;
    }

    /* 4. 叠加 60 FPS 实时生命力与物理光效（眼部微光独立归入 eye_fx_dirty，其余光效逐块记入 fx_list） */
    s_cur_fx_list = NULL;
    bool eyes_open = (blink_progress <= 0.08f &&
                      face_a != (uint8_t)BOTBOD_BBHD_LAYER_CELEBRATE &&
                      face_b != (uint8_t)BOTBOD_BBHD_LAYER_CELEBRATE);
    if (eyes_open && pose->state != BOTBOD_BBHD_STATE_APPROVAL) {
        add_eye_sparkle_shimmer(dst_rgb565, w, h, t_sec, gaze_dx, &new_eye_dirty);
    }

    s_scratch_fx_list.rects = bbhd_fx_pool_slot(0u);
    s_scratch_fx_list.count = 0u;
    s_cur_fx_list = (s_scratch_fx_list.rects != NULL) ? &s_scratch_fx_list : NULL;

    if (combo_active) {
        float cp = (float)interact->combo_age_ms / 2200.0f;
        float c_env = sinf(cp * (float)M_PI);
        if (interact->combo_stage == 1u) {
            /* 第 1 拍：双颊通透暖粉腮红（柔和 Alpha 着色绝不过曝发白）+ 暖金星核微亮 */
            int lcx = (int)lroundf((float)w * 0.288f);
            int rcx = (int)lroundf((float)w * 0.712f);
            int cy_cheek = (int)lroundf((float)h * 0.562f);
            int cheek_r = (int)lroundf((float)w * 0.088f);
            add_radial_tint(dst_rgb565, w, h, lcx, cy_cheek, cheek_r,
                            0.44f * c_env, 255, 102, 136, &new_fx_dirty);
            add_radial_tint(dst_rgb565, w, h, rcx, cy_cheek, cheek_r,
                            0.44f * c_env, 255, 102, 136, &new_fx_dirty);
            add_radial_glow(dst_rgb565, w, h, star_cx, star_cy,
                            (int)(w * 0.135f), 0.24f + 0.16f * c_env,
                            255, 196, 172, &new_fx_dirty);
        } else if (interact->combo_stage == 2u) {
            /* 第 2 拍：好奇打量双脉冲星核 + 环绕星尘 */
            float pulse = 0.5f + 0.5f * sinf(t_sec * 6.5f);
            add_radial_glow(dst_rgb565, w, h, star_cx, star_cy,
                            (int)(w * 0.140f), 0.22f + 0.18f * pulse,
                            110, 232, 255, &new_fx_dirty);
            for (int i = 0; i < 6; ++i) {
                float a = t_sec * 2.8f + (float)i * (float)(M_PI / 3.0);
                float rr = (float)w * (0.092f + 0.024f * pulse);
                int sx = star_cx + (int)lroundf(cosf(a) * rr);
                int sy = star_cy + (int)lroundf(sinf(a) * rr * 0.75f);
                add_sparkle_dot(dst_rgb565, w, h, sx, sy, 2, 0.72f * c_env,
                                165, 245, 255, &new_fx_dirty);
            }
        } else if (interact->combo_stage == 3u) {
            /* 第 3 拍：月牙弯眼大笑 + 欢呼飞舞星芒 */
            add_radial_glow(dst_rgb565, w, h, star_cx, star_cy,
                            (int)(w * 0.165f), 0.34f * c_env,
                            255, 224, 132, &new_fx_dirty);
            for (int i = 0; i < 14; ++i) {
                float ang = (float)i * (float)(2.0 * M_PI / 14.0) + cp * 0.9f;
                float dist = (float)w * (0.10f + 0.25f * cp);
                int sx = star_cx + (int)lroundf(cosf(ang) * dist);
                int sy = star_cy - (int)lroundf((float)h * 0.06f * c_env) +
                         (int)lroundf(sinf(ang) * dist * 0.72f);
                bool gold = (i % 2 == 0);
                add_sparkle_dot(dst_rgb565, w, h, sx, sy, (i % 3 == 0) ? 4 : 3,
                                0.88f * c_env, gold ? 255 : 150,
                                gold ? 218 : 245, gold ? 110 : 255, &new_fx_dirty);
            }
        } else {
            /* 第 4 拍：双层金色魔法星环爆发 + 灿烂礼花 */
            float pulse = 0.5f + 0.5f * sinf(t_sec * 8.0f);
            float r_scale = 0.92f + 0.36f * sinf(cp * (float)M_PI);
            add_radial_glow(dst_rgb565, w, h, star_cx, star_cy,
                            (int)(w * 0.185f), 0.36f * (0.4f + 0.6f * c_env),
                            255, 210, 96, &new_fx_dirty);
            add_approval_orbit_ring(dst_rgb565, w, h, star_cx, star_cy,
                                    t_sec * 3.4f, pulse, r_scale, &new_fx_dirty);
            for (int i = 0; i < 16; ++i) {
                float ang = (float)i * (float)(2.0 * M_PI / 16.0) - cp * 1.1f;
                float dist = (float)w * (0.14f + 0.26f * cp);
                int sx = star_cx + (int)lroundf(cosf(ang) * dist);
                int sy = star_cy + (int)lroundf(sinf(ang) * dist * 0.78f);
                bool gold = (i % 3 != 0);
                add_sparkle_dot(dst_rgb565, w, h, sx, sy, (i % 2 == 0) ? 4 : 2,
                                0.92f * c_env, gold ? 255 : 150,
                                gold ? 218 : 244, gold ? 96 : 255, &new_fx_dirty);
            }
        }
    } else {
        switch (pose->state) {
            case BOTBOD_BBHD_STATE_IDLE: {
                /* 多层次呼吸星核：外层冰蓝柔晕 + 内层青白高光核（双相位立体呼吸） */
                float breath_out = sinf(t_sec * (float)(2.0 * M_PI / 3.2));
                float breath_in = sinf(t_sec * (float)(2.0 * M_PI / 3.2) + 0.65f);
                float glow_out = 0.13f + 0.14f * (0.5f + 0.5f * breath_out);
                float glow_in = 0.16f + 0.18f * (0.5f + 0.5f * breath_in);
                add_radial_glow(dst_rgb565, w, h, star_cx, star_cy,
                                (int)(w * 0.136f), glow_out, 118, 220, 255,
                                &new_fx_dirty);
                add_radial_glow(dst_rgb565, w, h, star_cx, star_cy,
                                (int)(w * 0.064f), glow_in, 218, 250, 255,
                                &new_fx_dirty);
                /* 7 颗交错冰蓝与浅香槟金的浮游星尘 */
                for (int i = 0; i < 7; i++) {
                    float spd = 0.34f + 0.06f * (float)(i % 3);
                    float p = fmodf(st_sec * spd + (float)i * 0.1428f, 1.0f);
                    float a = sinf(p * (float)M_PI);
                    float sway_r = (float)w * (0.095f + 0.025f * (float)(i % 3));
                    int sx = star_cx +
                             (int)lroundf(sinf((float)i * 1.95f + p * 3.4f) * sway_r);
                    int sy = star_cy + (int)lroundf((0.03f - p * 0.145f) * (float)h);
                    bool warm = (i == 2 || i == 5);
                    add_sparkle_dot(dst_rgb565, w, h, sx, sy, (i % 3 == 0) ? 3 : 2,
                                    (warm ? 0.56f : 0.64f) * a,
                                    warm ? 255 : 175, warm ? 226 : 242,
                                    warm ? 155 : 255, &new_fx_dirty);
                }
                break;
            }

            case BOTBOD_BBHD_STATE_WAKING: {
                float pulse =
                    0.5f + 0.5f * sinf(st_sec * (float)(2.0 * M_PI / 1.5));
                float live_boost = eng->smooth_level * 0.34f;
                add_radial_glow(
                    dst_rgb565, w, h, star_cx, star_cy,
                    (int)(w * (0.14f + 0.03f * pulse + live_boost * 0.05f)),
                    0.24f + 0.16f * pulse + live_boost, 96, 232, 255,
                    &new_fx_dirty);
                /* 倾听态 60 FPS 实时声波律动光弧 */
                add_soundwave_arcs(dst_rgb565, w, h, star_cx, star_cy,
                                   st_sec, 0.28f + eng->smooth_level * 0.72f,
                                   112, 238, 255, &new_fx_dirty);
                for (int i = 0; i < 6; i++) {
                    float a = st_sec * 2.6f + (float)i * (float)(M_PI / 3.0);
                    float rad =
                        (float)w * (0.085f + 0.028f * pulse + live_boost * 0.04f);
                    int sx = star_cx + (int)lroundf(cosf(a) * rad);
                    int sy = star_cy + (int)lroundf(sinf(a) * rad);
                    add_sparkle_dot(dst_rgb565, w, h, sx, sy, 2,
                                    0.55f + 0.35f * pulse, 150, 245, 255,
                                    &new_fx_dirty);
                }
                /* 高翘右耳尖星尘 */
                int ear_x = (int)lroundf((float)w * 0.785f);
                int ear_y = (int)lroundf((float)h * 0.255f);
                add_sparkle_dot(dst_rgb565, w, h, ear_x, ear_y, 3,
                                0.45f + 0.45f * pulse, 195, 248, 255,
                                &new_fx_dirty);
                break;
            }

            case BOTBOD_BBHD_STATE_WORKING: {
                float swirl =
                    0.5f + 0.5f * sinf(st_sec * (float)(2.0 * M_PI / 1.6));
                add_radial_glow(dst_rgb565, w, h, star_cx, star_cy,
                                (int)(w * 0.145f), 0.28f + 0.16f * swirl, 152, 132,
                                255, &new_fx_dirty);
                for (int i = 0; i < 8; i++) {
                    float p = fmodf(st_sec * 0.625f + (float)i * 0.125f, 1.0f);
                    float a = st_sec * 2.2f + (float)i * (float)(M_PI / 4.0);
                    float rad = (float)w * (0.065f + 0.085f * p);
                    int sx = star_cx + (int)lroundf(cosf(a) * rad);
                    int sy = star_cy - (int)lroundf(p * (float)h * 0.13f) +
                             (int)lroundf(sinf(a) * rad * 0.45f);
                    float fade = sinf(p * (float)M_PI);
                    add_sparkle_dot(dst_rgb565, w, h, sx, sy, (i % 2 == 0) ? 3 : 2,
                                    0.75f * fade, 196, 178, 255, &new_fx_dirty);
                }
                break;
            }

            case BOTBOD_BBHD_STATE_SPEAKING: {
                add_radial_glow(dst_rgb565, w, h, star_cx, star_cy,
                                (int)(w * (0.12f + 0.045f * speak_visual_energy)),
                                0.18f + 0.28f * speak_visual_energy, 118, 238, 255,
                                &new_fx_dirty);
                /* 说话态 60 FPS 随音量实时起伏的青绿声波光弧 */
                add_soundwave_arcs(dst_rgb565, w, h, star_cx, star_cy,
                                   st_sec, speak_visual_energy,
                                   96, 245, 224, &new_fx_dirty);
                break;
            }

            case BOTBOD_BBHD_STATE_APPROVAL: {
                float pulse =
                    0.5f + 0.5f * sinf(st_sec * (float)(2.0 * M_PI / 1.2));
                add_radial_glow(dst_rgb565, w, h, star_cx, star_cy,
                                (int)(w * 0.165f), 0.22f + 0.18f * pulse, 255, 186,
                                56, &new_fx_dirty);
                add_approval_orbit_ring(dst_rgb565, w, h, star_cx, star_cy,
                                        st_sec * 1.85f, pulse, 1.0f, &new_fx_dirty);
                break;
            }

            case BOTBOD_BBHD_STATE_CELEBRATE: {
                uint32_t ms = pose->state_ms;
                if (ms >= 132u && ms < 1420u) {
                    float p = (float)(ms - 132u) / 1288.0f;
                    float hop = sinf(p * (float)M_PI);
                    add_radial_glow(dst_rgb565, w, h, star_cx, star_cy,
                                    (int)(w * 0.18f), 0.34f * (0.4f + 0.6f * hop),
                                    255, 224, 128, &new_fx_dirty);
                    for (int i = 0; i < 14; i++) {
                        float ang =
                            (float)i * (float)(2.0 * M_PI / 14.0) + p * 0.55f;
                        float dist = (float)w * (0.11f + 0.27f * p);
                        int sx = star_cx + (int)lroundf(cosf(ang) * dist);
                        int sy = star_cy - (int)lroundf((float)h * 0.08f * hop) +
                                 (int)lroundf(sinf(ang) * dist * 0.72f);
                        float fade = sinf(p * (float)M_PI);
                        bool gold = (i % 2 == 0);
                        add_sparkle_dot(dst_rgb565, w, h, sx, sy,
                                        (i % 3 == 0) ? 4 : 3, 0.90f * fade,
                                        gold ? 255 : 155, gold ? 220 : 245,
                                        gold ? 110 : 255, &new_fx_dirty);
                    }
                }
                break;
            }

            default:
                break;
        }
    }

    /* 指尖点击星芒粒子涟漪（在任意状态即时绽放） */
    if (interact && interact->tap_active && interact->tap_age_ms < 750u) {
        add_tap_magic_burst(dst_rgb565, w, h,
                            (int)interact->tap_x, (int)interact->tap_y,
                            interact->tap_age_ms, interact->combo_stage,
                            &new_fx_dirty);
    }

    /* 轻拍抚摸反馈叠加暖粉金色星尘 */
    if (!combo_active && pose->happy > 0.08f && pose->state != BOTBOD_BBHD_STATE_CELEBRATE) {
        add_radial_glow(dst_rgb565, w, h, star_cx, star_cy, (int)(w * 0.14f),
                        0.28f * pose->happy, 255, 210, 155, &new_fx_dirty);
    }
    s_cur_fx_list = NULL;
    if (track != NULL) {
        track->dst_ptr = dst_rgb565;
        track->base_idx = want_base;
        size_t slot_idx = (size_t)(track - s_surf_tracks);
        bbhd_small_rect_t *dst_rects = bbhd_fx_pool_slot(slot_idx + 1u);
        if (dst_rects != NULL && s_scratch_fx_list.rects != NULL) {
            if (s_scratch_fx_list.count > 0u) {
                memcpy(dst_rects, s_scratch_fx_list.rects,
                       (size_t)s_scratch_fx_list.count * sizeof(bbhd_small_rect_t));
            }
            track->fx_list.rects = dst_rects;
            track->fx_list.count = s_scratch_fx_list.count;
            track->fx_list_valid = true;
        } else {
            track->fx_list.rects = NULL;
            track->fx_list.count = 0u;
            track->fx_list_valid = false;
        }
    }

    surf->face_sig = new_face_sig;
    surf->face_dirty = new_face_dirty;
    surf->fx_dirty = new_fx_dirty;
    surf->eye_fx_dirty = new_eye_dirty;
    surf->prev_single_layer =
        (face_a != 0xFFu && face_a_alpha > 0u &&
         (face_b == 0xFFu || face_b_alpha == 0u) &&
         (face_c == 0xFFu || face_c_alpha == 0u))
            ? face_a
            : 0xFFu;
    memset(&surf->dirty, 0, sizeof(surf->dirty));
    if (new_face_dirty.valid) {
        rect_union(&surf->dirty, new_face_dirty.x0, new_face_dirty.y0,
                   new_face_dirty.x1, new_face_dirty.y1);
    }
    if (new_fx_dirty.valid) {
        rect_union(&surf->dirty, new_fx_dirty.x0, new_fx_dirty.y0,
                   new_fx_dirty.x1, new_fx_dirty.y1);
    }
    if (new_eye_dirty.valid) {
        rect_union(&surf->dirty, new_eye_dirty.x0, new_eye_dirty.y0,
                   new_eye_dirty.x1, new_eye_dirty.y1);
    }
    if (out_offset_y_q8) {
        *out_offset_y_q8 = (int)lroundf(offset_y_px * 256.0f);
    }
    return true;
}

bool botbod_bbhd_engine_render_frame_ex(botbod_bbhd_engine_t *eng,
                                        botbod_bbhd_surface_state_t *surf,
                                        uint16_t *dst_rgb565,
                                        const botbod_bbhd_pose_t *pose,
                                        const botbod_bbhd_interact_t *interact,
                                        int *out_offset_y) {
    int q8 = 0;
    bool ok = botbod_bbhd_engine_render_frame_q8(eng, surf, dst_rgb565,
                                                 pose, interact, &q8);
    if (ok && out_offset_y) {
        *out_offset_y = (q8 >= 0) ? ((q8 + 128) / 256) : ((q8 - 128) / 256);
    }
    return ok;
}

bool botbod_bbhd_engine_render_frame(botbod_bbhd_engine_t *eng,
                                     botbod_bbhd_surface_state_t *surf,
                                     uint16_t *dst_rgb565,
                                     const botbod_bbhd_pose_t *pose,
                                     int *out_offset_y) {
    return botbod_bbhd_engine_render_frame_ex(eng, surf, dst_rgb565, pose, NULL, out_offset_y);
}
