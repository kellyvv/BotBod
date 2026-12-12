/*
 * Copyright (c) BotBod Contributors
 * BotBod 全身一体化 60 FPS 衣橱、无线安全热写 bb_media 与纯内存魔法星光变身引擎实现
 * SPDX-License-Identifier: Apache-2.0
 */

#include "botbod_wardrobe.h"
#include "botbod_i18n.h"

#include "botbod_app_shared.h"
#ifdef ESP_PLATFORM
#include "botbod_bbdv.h"
#endif

#ifndef BOTBOD_BBDV_HEADER_BYTES
#define BOTBOD_BBDV_HEADER_BYTES 64u
#endif

#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef ESP_PLATFORM
#include "esp_attr.h"
#include "esp_crt_bundle.h"
#include "esp_heap_caps.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_partition.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/portmacro.h"
#include "freertos/task.h"
static const char *TAG = "botbod.wardrobe";
static portMUX_TYPE s_wd_mux = portMUX_INITIALIZER_UNLOCKED;
#define WD_LOCK()   portENTER_CRITICAL(&s_wd_mux)
#define WD_UNLOCK() portEXIT_CRITICAL(&s_wd_mux)
#else
#define WD_LOCK()   ((void)0)
#define WD_UNLOCK() ((void)0)
#endif

/* ---------------------------------------------------------------------------
 * 常量与内部结构定义（零 2D 挂件位图资源，纯内存 60 FPS 渲染）
 * --------------------------------------------------------------------------- */

#define WD_DISP_W            466
#define WD_DISP_H            466
#define WD_DISP_CX           233
#define WD_DISP_CY           233
#define WD_CIRCLE_R2         (231 * 231)
#define WD_FX_BAND_Y0        36
#define WD_FX_BAND_Y1        428
#define WD_MAGIC_RING_R      192

#define WD_FADE_MS           260u
#define WD_BURST_DUR_MS      720u
#define WD_ERROR_DUR_MS      520u
#define WD_MAX_PARTICLES     28u
#define WD_MAX_MAGIC_STARS   48u

#define WD_NVS_KEY_OUTFIT_ID   "bb_outfit_id"
#define WD_NVS_KEY_OUTFIT_NAME "bb_outfit_nm"
#define WD_NVS_KEY_EFFECT      "bb_wd_fx"
#define WD_NVS_KEY_AUTO        "bb_wd_auto"

/* 氛围粒子平滑淡入淡出状态 */
typedef struct {
    uint8_t target;
    uint8_t displayed;
    uint16_t alpha_q8;
} wd_fx_anim_t;

/* 单颗纯程序化氛围粒子 */
typedef struct {
    uint8_t kind;
    uint8_t size;
    uint8_t opa_w32;
    uint8_t phase;
    uint8_t inside;
    int16_t x;
    int16_t y;
    int16_t y0;
    int16_t y1;
    uint16_t color_main;
    uint16_t color_hi;
} wd_particle_t;

/* 单颗魔法变身星芒/流光光点 */
typedef struct {
    int16_t x;
    int16_t y;
    int16_t y0;
    int16_t y1;
    uint8_t radius;
    uint8_t kind;    /* 0=柔光星珠，1=十字星芒，2=斜十字星芒 */
    uint8_t opa_w32; /* 0..32 */
    uint16_t col_core;
    uint16_t col_glow;
} wd_magic_star_t;

/* 帧级纯内存预计算上下文（帧初计算一次，条带直出阶段零动态分配只读消费） */
typedef struct {
    bool any_effect;
    bool transform_active;
    uint8_t transform_phase;
    uint8_t progress_pct;
    uint16_t arc_end_deg;     /* 外缘魔法进度弧终点角度 0..360 */
    uint8_t arc_opa_w32;      /* 外缘魔法进度弧不透明度 0..32 */
    uint16_t ring_r;          /* 绽放星辉波环半径（0 表示不绘） */
    uint8_t ring_opa_w32;     /* 绽放星辉波环不透明度 */
    uint16_t ring_col;
    int32_t bounds_y0;
    int32_t bounds_y1;
    uint8_t particle_cnt;
    wd_particle_t particles[WD_MAX_PARTICLES];
    uint8_t star_cnt;
    wd_magic_star_t stars[WD_MAX_MAGIC_STARS];
} wd_frame_ctx_t;

static char s_outfit_id[BOTBOD_OUTFIT_ID_MAX] = "default";
static char s_outfit_name[BOTBOD_OUTFIT_NAME_MAX] = "原版默认";
static wd_fx_anim_t s_anim_fx = {0, 0, 0};
static bool s_auto_enabled = false;
static bool s_initialized = false;
static uint64_t s_last_tick_ms = 0u;
static bool s_dirty_clear_pending = false;
static bool s_prev_had_layers = false;

/* 魔法星光变身状态 */
static uint8_t s_tf_phase = (uint8_t)BOTBOD_TRANSFORM_IDLE;
static uint8_t s_tf_progress = 0u;
static uint64_t s_tf_phase_start_ms = 0u;
static uint64_t s_tf_begin_ms = 0u;
static char s_tf_target_name[BOTBOD_OUTFIT_NAME_MAX] = "";
static bool s_installing = false;

/* 压测临时接管状态（不污染用户 NVS） */
static bool s_bench_override = false;
static uint8_t s_bench_saved_fx = 0u;
static uint64_t s_bench_start_ms = 0u;

/* 中枢同步的全身服装目录缓存（默认预置 4 套首发清单） */
static botbod_wardrobe_outfit_entry_t s_catalog[BOTBOD_WARDROBE_CATALOG_MAX];
static size_t s_catalog_cnt = 0u;
static char s_custom_status_zh[BOTBOD_OUTFIT_NAME_MAX] = "";
static char s_custom_status_en[BOTBOD_OUTFIT_NAME_MAX] = "";
static uint32_t s_catalog_rev = 1u;

static wd_frame_ctx_t s_fctx;

#ifdef ESP_PLATFORM
static botbod_outfit_install_req_t s_install_req;
static TaskHandle_t s_install_task = NULL;
#endif

/* ---------------------------------------------------------------------------
 * 辅助工具：安全字符串复制、定点三角与 SWAR RGB565 极速混色
 * --------------------------------------------------------------------------- */

static void wd_copy_str(char *dst, size_t cap, const char *src) {
    if (!dst || cap == 0u) return;
    if (!src) {
        dst[0] = '\0';
        return;
    }
    size_t n = strlen(src);
    if (n >= cap) n = cap - 1u;
    memcpy(dst, src, n);
    dst[n] = '\0';
}

static void wd_append_json_escaped(char *dst, size_t cap, size_t *pos, const char *src) {
    if (!dst || !pos || *pos >= cap) return;
    if (!src) return;
    for (const unsigned char *p = (const unsigned char *)src; *p && *pos + 1u < cap; ++p) {
        unsigned char c = *p;
        if (c == '"' || c == '\\') {
            if (*pos + 2u >= cap) break;
            dst[(*pos)++] = '\\';
            dst[(*pos)++] = (char)c;
        } else if (c == '\n') {
            if (*pos + 2u >= cap) break;
            dst[(*pos)++] = '\\';
            dst[(*pos)++] = 'n';
        } else if (c == '\r') {
            if (*pos + 2u >= cap) break;
            dst[(*pos)++] = '\\';
            dst[(*pos)++] = 'r';
        } else if (c == '\t') {
            if (*pos + 2u >= cap) break;
            dst[(*pos)++] = '\\';
            dst[(*pos)++] = 't';
        } else if (c < 0x20u) {
            if (*pos + 6u >= cap) break;
            int w = snprintf(dst + *pos, cap - *pos, "\\u%04x", (unsigned)c);
            if (w > 0) *pos += (size_t)w;
        } else {
            dst[(*pos)++] = (char)c;
        }
    }
    dst[*pos] = '\0';
}

static bool wd_str_ieq(const char *a, const char *b) {
    if (!a || !b) return false;
    while (*a && *b) {
        if (tolower((unsigned char)*a) != tolower((unsigned char)*b)) {
            return false;
        }
        ++a;
        ++b;
    }
    return (*a == '\0' && *b == '\0');
}

static inline uint32_t wd_isqrt(uint32_t n) {
    /* 纯整数开方（零浮点依赖，专供 60 FPS 条带圆环快速跨度计算） */
    uint32_t res = 0u;
    uint32_t bit = 1u << 16; /* 覆盖最大 r^2 <= 233^2 = 54289 */
    while (bit > n) {
        bit >>= 2;
    }
    while (bit != 0u) {
        if (n >= res + bit) {
            n -= res + bit;
            res = (res >> 1) + bit;
        } else {
            res >>= 1;
        }
        bit >>= 2;
    }
    return res;
}

static inline uint16_t wd_rgb565(uint8_t r, uint8_t g, uint8_t b) {
    return (uint16_t)((((uint16_t)r & 0xF8u) << 8) |
                      (((uint16_t)g & 0xFCu) << 3) |
                      (((uint16_t)b) >> 3));
}

static inline uint16_t wd_blend_rgb565_w32(uint16_t dst, uint16_t src, uint32_t w32) {
    if (w32 >= 32u) return src;
    if (w32 == 0u) return dst;
    uint32_t inv = 32u - w32;
    uint32_t d = ((uint32_t)dst | ((uint32_t)dst << 16)) & 0x07E0F81Fu;
    uint32_t s = ((uint32_t)src | ((uint32_t)src << 16)) & 0x07E0F81Fu;
    uint32_t r = ((d * inv + s * w32) >> 5) & 0x07E0F81Fu;
    return (uint16_t)(r | (r >> 16));
}

static inline uint16_t wd_add_rgb565_w32(uint16_t dst, uint16_t src, uint32_t w32) {
    if (w32 == 0u) return dst;
    uint32_t dr = (dst >> 11) & 31u;
    uint32_t dg = (dst >> 5) & 63u;
    uint32_t db = dst & 31u;
    uint32_t sr = (src >> 11) & 31u;
    uint32_t sg = (src >> 5) & 63u;
    uint32_t sb = src & 31u;
    uint32_t r = dr + ((sr * w32) >> 5);
    uint32_t g = dg + ((sg * w32) >> 5);
    uint32_t b = db + ((sb * w32) >> 5);
    if (r > 31u) r = 31u;
    if (g > 63u) g = 63u;
    if (b > 31u) b = 31u;
    return (uint16_t)((r << 11) | (g << 5) | b);
}

static inline uint8_t wd_smoothstep_q8(uint16_t x_q8) {
    if (x_q8 == 0u) return 0u;
    if (x_q8 >= 256u) return 255u;
    uint32_t t = (uint32_t)x_q8;
    uint32_t num = t * t * (768u - 2u * t);
    uint32_t res = (num + (1u << 15)) >> 16;
    if (res > 255u) res = 255u;
    return (uint8_t)res;
}

static inline int32_t wd_sin_q8(int32_t deg_mod360) {
    int32_t a = deg_mod360 % 360;
    if (a < 0) a += 360;
    int32_t sign = 1;
    if (a >= 180) {
        a -= 180;
        sign = -1;
    }
    if (a > 90) {
        a = 180 - a;
    }
    int32_t p = a * (180 - a);
    int32_t s = (256 * 4 * p) / (40500 - p);
    if (s > 256) s = 256;
    return sign * s;
}

static inline int32_t wd_cos_q8(int32_t deg_mod360) {
    return wd_sin_q8(deg_mod360 + 90);
}

static inline bool wd_in_circle(int32_t x, int32_t y) {
    int32_t dx = x - WD_DISP_CX;
    int32_t dy = y - WD_DISP_CY;
    return (dx * dx + dy * dy) <= WD_CIRCLE_R2;
}

static uint64_t wd_now_ms(void) {
#ifdef ESP_PLATFORM
    return (uint64_t)(esp_timer_get_time() / 1000LL);
#else
    return s_last_tick_ms;
#endif
}

/* ---------------------------------------------------------------------------
 * 纯 C 流式 SHA-256（FIPS 180-4 标准实现，零外部依赖）
 * --------------------------------------------------------------------------- */

static const uint32_t k_sha256_k[64] = {
    0x428a2f98u, 0x71374491u, 0xb5c0fbcfu, 0xe9b5dba5u, 0x3956c25bu, 0x59f111f1u, 0x923f82a4u, 0xab1c5ed5u,
    0xd807aa98u, 0x12835b01u, 0x243185beu, 0x550c7dc3u, 0x72be5d74u, 0x80deb1feu, 0x9bdc06a7u, 0xc19bf174u,
    0xe49b69c1u, 0xefbe4786u, 0x0fc19dc6u, 0x240ca1ccu, 0x2de92c6fu, 0x4a7484aau, 0x5cb0a9dcu, 0x76f988dau,
    0x983e5152u, 0xa831c66du, 0xb00327c8u, 0xbf597fc7u, 0xc6e00bf3u, 0xd5a79147u, 0x06ca6351u, 0x14292967u,
    0x27b70a85u, 0x2e1b2138u, 0x4d2c6dfcu, 0x53380d13u, 0x650a7354u, 0x766a0abbu, 0x81c2c92eu, 0x92722c85u,
    0xa2bfe8a1u, 0xa81a664bu, 0xc24b8b70u, 0xc76c51a3u, 0xd192e819u, 0xd6990624u, 0xf40e3585u, 0x106aa070u,
    0x19a4c116u, 0x1e376c08u, 0x2748774cu, 0x34b0bcb5u, 0x391c0cb3u, 0x4ed8aa4au, 0x5b9cca4fu, 0x682e6ff3u,
    0x748f82eeu, 0x78a5636fu, 0x84c87814u, 0x8cc70208u, 0x90befffau, 0xa4506cebu, 0xbef9a3f7u, 0xc67178f2u,
};

static inline uint32_t sha_rotr(uint32_t x, uint32_t n) {
    return (x >> n) | (x << (32u - n));
}

static void wd_sha256_transform(botbod_wd_sha256_t *ctx, const uint8_t block[64]) {
    uint32_t m[64];
    for (int i = 0; i < 16; ++i) {
        m[i] = ((uint32_t)block[i * 4] << 24) |
               ((uint32_t)block[i * 4 + 1] << 16) |
               ((uint32_t)block[i * 4 + 2] << 8) |
               ((uint32_t)block[i * 4 + 3]);
    }
    for (int i = 16; i < 64; ++i) {
        uint32_t s0 = sha_rotr(m[i - 15], 7u) ^ sha_rotr(m[i - 15], 18u) ^ (m[i - 15] >> 3);
        uint32_t s1 = sha_rotr(m[i - 2], 17u) ^ sha_rotr(m[i - 2], 19u) ^ (m[i - 2] >> 10);
        m[i] = m[i - 16] + s0 + m[i - 7] + s1;
    }
    uint32_t a = ctx->state[0], b = ctx->state[1], c = ctx->state[2], d = ctx->state[3];
    uint32_t e = ctx->state[4], f = ctx->state[5], g = ctx->state[6], h = ctx->state[7];
    for (int i = 0; i < 64; ++i) {
        uint32_t s1 = sha_rotr(e, 6u) ^ sha_rotr(e, 11u) ^ sha_rotr(e, 25u);
        uint32_t ch = (e & f) ^ ((~e) & g);
        uint32_t t1 = h + s1 + ch + k_sha256_k[i] + m[i];
        uint32_t s0 = sha_rotr(a, 2u) ^ sha_rotr(a, 13u) ^ sha_rotr(a, 22u);
        uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
        uint32_t t2 = s0 + maj;
        h = g; g = f; f = e; e = d + t1;
        d = c; c = b; b = a; a = t1 + t2;
    }
    ctx->state[0] += a; ctx->state[1] += b; ctx->state[2] += c; ctx->state[3] += d;
    ctx->state[4] += e; ctx->state[5] += f; ctx->state[6] += g; ctx->state[7] += h;
}

void botbod_wd_sha256_init(botbod_wd_sha256_t *ctx) {
    if (!ctx) return;
    ctx->datalen = 0u;
    ctx->bitlen = 0u;
    ctx->state[0] = 0x6a09e667u;
    ctx->state[1] = 0xbb67ae85u;
    ctx->state[2] = 0x3c6ef372u;
    ctx->state[3] = 0xa54ff53au;
    ctx->state[4] = 0x510e527fu;
    ctx->state[5] = 0x9b05688cu;
    ctx->state[6] = 0x1f83d9abu;
    ctx->state[7] = 0x5be0cd19u;
}

void botbod_wd_sha256_update(botbod_wd_sha256_t *ctx, const uint8_t *buf, size_t len) {
    if (!ctx || !buf || len == 0u) return;
    for (size_t i = 0u; i < len; ++i) {
        ctx->data[ctx->datalen++] = buf[i];
        if (ctx->datalen == 64u) {
            wd_sha256_transform(ctx, ctx->data);
            ctx->bitlen += 512ULL;
            ctx->datalen = 0u;
        }
    }
}

void botbod_wd_sha256_final_hex(botbod_wd_sha256_t *ctx, char out_hex[65]) {
    if (!ctx || !out_hex) return;
    size_t i = ctx->datalen;
    if (ctx->datalen < 56u) {
        ctx->data[i++] = 0x80u;
        while (i < 56u) ctx->data[i++] = 0x00u;
    } else {
        ctx->data[i++] = 0x80u;
        while (i < 64u) ctx->data[i++] = 0x00u;
        wd_sha256_transform(ctx, ctx->data);
        memset(ctx->data, 0, 56u);
    }
    ctx->bitlen += (uint64_t)ctx->datalen * 8ULL;
    for (int k = 0; k < 8; ++k) {
        ctx->data[63 - k] = (uint8_t)((ctx->bitlen >> (k * 8)) & 0xFFu);
    }
    wd_sha256_transform(ctx, ctx->data);

    static const char k_hex[] = "0123456789abcdef";
    for (int k = 0; k < 8; ++k) {
        uint32_t v = ctx->state[k];
        out_hex[k * 8 + 0] = k_hex[(v >> 28) & 0xFu];
        out_hex[k * 8 + 1] = k_hex[(v >> 24) & 0xFu];
        out_hex[k * 8 + 2] = k_hex[(v >> 20) & 0xFu];
        out_hex[k * 8 + 3] = k_hex[(v >> 16) & 0xFu];
        out_hex[k * 8 + 4] = k_hex[(v >> 12) & 0xFu];
        out_hex[k * 8 + 5] = k_hex[(v >> 8) & 0xFu];
        out_hex[k * 8 + 6] = k_hex[(v >> 4) & 0xFu];
        out_hex[k * 8 + 7] = k_hex[v & 0xFu];
    }
    out_hex[64] = '\0';
}

/* ---------------------------------------------------------------------------
 * 氛围粒子枚举解析与默认全身套装目录
 * --------------------------------------------------------------------------- */

const char *botbod_wardrobe_effect_slug(uint8_t id) {
    static const char *const k_names[BOTBOD_WD_FX_COUNT] = {
        "none", "snow", "rain", "sparkles", "sakura", "bubbles"
    };
    return (id < BOTBOD_WD_FX_COUNT) ? k_names[id] : "none";
}

const char *botbod_wardrobe_effect_label(uint8_t id, bool en) {
    static const char *const k_zh[BOTBOD_WD_FX_COUNT] = {
        "关闭", "微雪", "细雨", "星光", "樱花", "气泡"
    };
    static const char *const k_en[BOTBOD_WD_FX_COUNT] = {
        "Off", "Snow", "Rain", "Sparkles", "Sakura", "Bubbles"
    };
    if (id >= BOTBOD_WD_FX_COUNT) id = 0u;
    return en ? k_en[id] : k_zh[id];
}

bool botbod_wardrobe_parse_effect(const char *s, uint8_t *out_id) {
    if (!s || !out_id) return false;
    if (wd_str_ieq(s, "none") || wd_str_ieq(s, "off") || wd_str_ieq(s, "clear") || wd_str_ieq(s, "0")) {
        *out_id = BOTBOD_WD_FX_NONE;
        return true;
    }
    if (wd_str_ieq(s, "snow") || wd_str_ieq(s, "snowfall") || wd_str_ieq(s, "1")) {
        *out_id = BOTBOD_WD_FX_SNOW;
        return true;
    }
    if (wd_str_ieq(s, "rain") || wd_str_ieq(s, "drizzle") || wd_str_ieq(s, "raindrops") || wd_str_ieq(s, "2")) {
        *out_id = BOTBOD_WD_FX_RAIN;
        return true;
    }
    if (wd_str_ieq(s, "sparkles") || wd_str_ieq(s, "sparkle") || wd_str_ieq(s, "stars") || wd_str_ieq(s, "3")) {
        *out_id = BOTBOD_WD_FX_SPARKLES;
        return true;
    }
    if (wd_str_ieq(s, "sakura") || wd_str_ieq(s, "cherry_blossom") || wd_str_ieq(s, "4")) {
        *out_id = BOTBOD_WD_FX_SAKURA;
        return true;
    }
    if (wd_str_ieq(s, "bubbles") || wd_str_ieq(s, "bubble") || wd_str_ieq(s, "5")) {
        *out_id = BOTBOD_WD_FX_BUBBLES;
        return true;
    }
    return false;
}

static void wd_seed_default_catalog_locked(void) {
    static const struct {
        const char *id;
        const char *zh;
        const char *en;
        uint32_t accent;
    } k_defaults[4] = {
        {"default", "原版默认", "Original", 0xE7D6BCu},
        {"french_mime", "法式默剧装", "French Mime", 0x9F2B42u},
        {"raincoat", "亮黄小雨衣", "Sunny Raincoat", 0xEAB308u},
        {"pajamas", "星空连体睡衣", "Starry Pajamas", 0x60A5FAu},
    };
    memset(s_catalog, 0, sizeof(s_catalog));
    s_catalog_cnt = 4u;
    for (size_t i = 0u; i < 4u; ++i) {
        wd_copy_str(s_catalog[i].id, sizeof(s_catalog[i].id), k_defaults[i].id);
        wd_copy_str(s_catalog[i].name_zh, sizeof(s_catalog[i].name_zh), k_defaults[i].zh);
        wd_copy_str(s_catalog[i].name_en, sizeof(s_catalog[i].name_en), k_defaults[i].en);
        s_catalog[i].accent_hex = k_defaults[i].accent;
        s_catalog[i].ready = true;
        s_catalog[i].is_custom = false;
    }
}

#ifdef ESP_PLATFORM
static const char *wd_infer_builtin_outfit_from_pack(const char *pack_id) {
    if (!pack_id || !pack_id[0]) return NULL;
    if (strcmp(pack_id, "jolly-sprite") == 0) return "default";
    if (strcmp(pack_id, "jolly-mime") == 0) return "french_mime";
    if (strcmp(pack_id, "jolly-rain") == 0) return "raincoat";
    if (strcmp(pack_id, "jolly-pajamas") == 0) return "pajamas";
    return NULL;
}
#endif

static const char *wd_lookup_catalog_name_locked(const char *outfit_id, bool en) {
    if (!outfit_id || !outfit_id[0]) return en ? "Original" : "原版默认";
    for (size_t i = 0u; i < s_catalog_cnt; ++i) {
        if (strcmp(s_catalog[i].id, outfit_id) == 0) {
            return en ? s_catalog[i].name_en : s_catalog[i].name_zh;
        }
    }
    if (strcmp(outfit_id, s_outfit_id) == 0 && s_outfit_name[0]) {
        return s_outfit_name;
    }
    return outfit_id;
}

/* ---------------------------------------------------------------------------
 * 生命周期与 NVS 持久化
 * --------------------------------------------------------------------------- */

static void wd_persist_state(void) {
#ifdef ESP_PLATFORM
    char oid[BOTBOD_OUTFIT_ID_MAX];
    char oname[BOTBOD_OUTFIT_NAME_MAX];
    int fx = 0;
    int auto_v = 0;
    WD_LOCK();
    wd_copy_str(oid, sizeof(oid), s_outfit_id);
    wd_copy_str(oname, sizeof(oname), s_outfit_name);
    fx = (int)s_anim_fx.target;
    auto_v = s_auto_enabled ? 1 : 0;
    WD_UNLOCK();
    botbod_net_nvs_set_str(WD_NVS_KEY_OUTFIT_ID, oid);
    botbod_net_nvs_set_str(WD_NVS_KEY_OUTFIT_NAME, oname);
    botbod_net_nvs_set_int(WD_NVS_KEY_EFFECT, fx);
    botbod_net_nvs_set_int(WD_NVS_KEY_AUTO, auto_v);
#endif
}

void botbod_wardrobe_init(void) {
    WD_LOCK();
    wd_seed_default_catalog_locked();
    WD_UNLOCK();

    char saved_oid[BOTBOD_OUTFIT_ID_MAX] = "";
    char saved_name[BOTBOD_OUTFIT_NAME_MAX] = "";
    int saved_fx = 0;
    int saved_auto = 0;
#ifdef ESP_PLATFORM
    (void)botbod_net_nvs_get_str(WD_NVS_KEY_OUTFIT_ID, saved_oid, sizeof(saved_oid));
    (void)botbod_net_nvs_get_str(WD_NVS_KEY_OUTFIT_NAME, saved_name, sizeof(saved_name));
    (void)botbod_net_nvs_get_int(WD_NVS_KEY_EFFECT, 0, &saved_fx);
    (void)botbod_net_nvs_get_int(WD_NVS_KEY_AUTO, 0, &saved_auto);
    /* 启动与 bb_media 分区真实包体交叉校准：杜绝断电/刷回原版后 NVS 残留谎报旧套装 */
    const char *pack = botbod_avatar_get_bbdv_pack_id();
    if (!pack || !pack[0]) {
        /* bb_media 未就绪（回退内置保底渲染），必须上报 default 而非陈旧 NVS 套装 */
        wd_copy_str(saved_oid, sizeof(saved_oid), "default");
        saved_name[0] = '\0';
    } else {
        const char *builtin_oid = wd_infer_builtin_outfit_from_pack(pack);
        if (builtin_oid && strcmp(saved_oid, builtin_oid) != 0) {
            wd_copy_str(saved_oid, sizeof(saved_oid), builtin_oid);
            saved_name[0] = '\0';
        } else if (!saved_oid[0]) {
            wd_copy_str(saved_oid, sizeof(saved_oid), "default");
        }
    }
#endif
    if (!saved_oid[0]) {
        wd_copy_str(saved_oid, sizeof(saved_oid), "default");
    }
    if (saved_fx < 0 || saved_fx >= (int)BOTBOD_WD_FX_COUNT) {
        saved_fx = 0;
    }

    WD_LOCK();
    wd_copy_str(s_outfit_id, sizeof(s_outfit_id), saved_oid);
    if (saved_name[0]) {
        wd_copy_str(s_outfit_name, sizeof(s_outfit_name), saved_name);
    } else {
        wd_copy_str(s_outfit_name, sizeof(s_outfit_name),
                    wd_lookup_catalog_name_locked(s_outfit_id, false));
    }
    s_anim_fx.target = (uint8_t)saved_fx;
    s_anim_fx.displayed = (uint8_t)saved_fx;
    s_anim_fx.alpha_q8 = (saved_fx != 0) ? 256u : 0u;
    s_auto_enabled = (saved_auto != 0);
    s_tf_phase = (uint8_t)BOTBOD_TRANSFORM_IDLE;
    s_tf_progress = 0u;
    s_installing = false;
    s_dirty_clear_pending = false;
    s_prev_had_layers = false;
    s_initialized = true;
    WD_UNLOCK();
}

void botbod_wardrobe_get_state(botbod_wardrobe_state_t *out) {
    if (!out) return;
    memset(out, 0, sizeof(*out));
    WD_LOCK();
    wd_copy_str(out->outfit_id, sizeof(out->outfit_id), s_outfit_id);
    wd_copy_str(out->outfit_name, sizeof(out->outfit_name), s_outfit_name);
    out->effect = s_anim_fx.target;
    out->auto_enabled = s_auto_enabled;
    out->installing = s_installing;
    out->transform_phase = s_tf_phase;
    out->progress_pct = s_tf_progress;
    WD_UNLOCK();
}

const char *botbod_wardrobe_get_outfit_id(void) {
    static char s_oid_snap[BOTBOD_OUTFIT_ID_MAX];
    WD_LOCK();
    wd_copy_str(s_oid_snap, sizeof(s_oid_snap), s_outfit_id[0] ? s_outfit_id : "default");
    WD_UNLOCK();
    return s_oid_snap;
}

const char *botbod_wardrobe_get_outfit_name(bool en) {
    static char s_name_snap[2][BOTBOD_OUTFIT_NAME_MAX];
    char *dst = s_name_snap[en ? 1 : 0];
    WD_LOCK();
    const char *nm = wd_lookup_catalog_name_locked(s_outfit_id, en);
    wd_copy_str(dst, BOTBOD_OUTFIT_NAME_MAX, nm);
    WD_UNLOCK();
    return dst;
}

void botbod_wardrobe_set_installed_outfit(const char *outfit_id,
                                          const char *outfit_name,
                                          bool persist) {
    if (!outfit_id || !outfit_id[0]) return;
    WD_LOCK();
    wd_copy_str(s_outfit_id, sizeof(s_outfit_id), outfit_id);
    if (outfit_name && outfit_name[0]) {
        wd_copy_str(s_outfit_name, sizeof(s_outfit_name), outfit_name);
    } else {
        wd_copy_str(s_outfit_name, sizeof(s_outfit_name),
                    wd_lookup_catalog_name_locked(outfit_id, false));
    }
    s_catalog_rev++;
    WD_UNLOCK();
    if (persist) {
        wd_persist_state();
    }
}

bool botbod_wardrobe_set_effect(uint8_t effect_id, bool persist, bool animate) {
    if (effect_id >= BOTBOD_WD_FX_COUNT) {
        return false;
    }
    WD_LOCK();
    s_anim_fx.target = effect_id;
    if (!animate) {
        s_anim_fx.displayed = effect_id;
        s_anim_fx.alpha_q8 = (effect_id != 0u) ? 256u : 0u;
        s_dirty_clear_pending = true;
    }
    WD_UNLOCK();
    if (persist) {
        wd_persist_state();
    }
    return true;
}

bool botbod_wardrobe_apply_effect_str(const char *effect_str, bool clear_all,
                                      bool persist, bool animate) {
    if (clear_all) {
        return botbod_wardrobe_set_effect(BOTBOD_WD_FX_NONE, persist, animate);
    }
    if (!effect_str) {
        return true;
    }
    uint8_t id = 0u;
    if (!botbod_wardrobe_parse_effect(effect_str, &id)) {
        return false;
    }
    return botbod_wardrobe_set_effect(id, persist, animate);
}

void botbod_wardrobe_cycle_effect(bool persist) {
    uint8_t next = 0u;
    WD_LOCK();
    next = (uint8_t)((s_anim_fx.target + 1u) % BOTBOD_WD_FX_COUNT);
    WD_UNLOCK();
    (void)botbod_wardrobe_set_effect(next, persist, true);
}

void botbod_wardrobe_clear(bool persist, bool animate) {
    (void)botbod_wardrobe_set_effect(BOTBOD_WD_FX_NONE, persist, animate);
}

/* ---------------------------------------------------------------------------
 * 中枢衣橱目录同步与自动穿搭开关
 * --------------------------------------------------------------------------- */

void botbod_wardrobe_sync_catalog(const botbod_wardrobe_outfit_entry_t *entries,
                                  size_t count,
                                  const char *custom_status_zh,
                                  const char *custom_status_en,
                                  bool auto_enabled) {
    WD_LOCK();
    if (entries && count > 0u) {
        if (count > BOTBOD_WARDROBE_CATALOG_MAX) {
            count = BOTBOD_WARDROBE_CATALOG_MAX;
        }
        memcpy(s_catalog, entries, count * sizeof(botbod_wardrobe_outfit_entry_t));
        s_catalog_cnt = count;
    }
    if (custom_status_zh) {
        wd_copy_str(s_custom_status_zh, sizeof(s_custom_status_zh), custom_status_zh);
    }
    if (custom_status_en) {
        wd_copy_str(s_custom_status_en, sizeof(s_custom_status_en), custom_status_en);
    }
    s_auto_enabled = auto_enabled;
    s_catalog_rev++;
    WD_UNLOCK();
}

size_t botbod_wardrobe_get_catalog_count(void) {
    WD_LOCK();
    size_t n = s_catalog_cnt;
    WD_UNLOCK();
    return n;
}

bool botbod_wardrobe_get_catalog_entry(size_t idx, botbod_wardrobe_outfit_entry_t *out) {
    if (!out) return false;
    bool ok = false;
    WD_LOCK();
    if (idx < s_catalog_cnt) {
        *out = s_catalog[idx];
        ok = true;
    }
    WD_UNLOCK();
    return ok;
}

void botbod_wardrobe_get_custom_status(char *out, size_t cap, bool en) {
    if (!out || cap == 0u) return;
    WD_LOCK();
    const char *src = en ? s_custom_status_en : s_custom_status_zh;
    wd_copy_str(out, cap, src);
    WD_UNLOCK();
}

bool botbod_wardrobe_get_auto_enabled(void) {
    WD_LOCK();
    bool v = s_auto_enabled;
    WD_UNLOCK();
    return v;
}

void botbod_wardrobe_set_auto_enabled(bool enabled, bool persist) {
    WD_LOCK();
    s_auto_enabled = enabled;
    s_catalog_rev++;
    WD_UNLOCK();
    if (persist) {
        wd_persist_state();
    }
}

uint32_t botbod_wardrobe_get_catalog_rev(void) {
    WD_LOCK();
    uint32_t r = s_catalog_rev;
    WD_UNLOCK();
    return r;
}

/* ---------------------------------------------------------------------------
 * 魔法星光变身状态机控制
 * --------------------------------------------------------------------------- */

void botbod_wardrobe_transform_begin(const char *target_outfit_name, uint64_t now_ms) {
    WD_LOCK();
    s_tf_phase = (uint8_t)BOTBOD_TRANSFORM_WEAVING;
    s_tf_progress = 2u;
    s_tf_phase_start_ms = now_ms;
    s_tf_begin_ms = now_ms;
    wd_copy_str(s_tf_target_name, sizeof(s_tf_target_name),
                (target_outfit_name && target_outfit_name[0]) ? target_outfit_name : "");
    s_dirty_clear_pending = true;
    WD_UNLOCK();
}

void botbod_wardrobe_transform_set_progress(uint8_t pct, uint64_t now_ms) {
    if (pct > 100u) pct = 100u;
    WD_LOCK();
    if (s_tf_phase == (uint8_t)BOTBOD_TRANSFORM_WEAVING) {
        s_tf_progress = pct;
        if (s_tf_phase_start_ms == 0u) {
            s_tf_phase_start_ms = now_ms;
        }
    }
    WD_UNLOCK();
}

void botbod_wardrobe_transform_trigger_burst(uint64_t now_ms) {
    WD_LOCK();
    s_tf_phase = (uint8_t)BOTBOD_TRANSFORM_BURST;
    s_tf_progress = 100u;
    s_tf_phase_start_ms = now_ms;
    s_dirty_clear_pending = true;
    WD_UNLOCK();
}

void botbod_wardrobe_transform_fail(uint64_t now_ms) {
    WD_LOCK();
    s_tf_phase = (uint8_t)BOTBOD_TRANSFORM_ERROR;
    s_tf_phase_start_ms = now_ms;
    s_dirty_clear_pending = true;
    WD_UNLOCK();
}

void botbod_wardrobe_transform_reset(void) {
    WD_LOCK();
    s_tf_phase = (uint8_t)BOTBOD_TRANSFORM_IDLE;
    s_tf_progress = 0u;
    s_tf_phase_start_ms = 0u;
    s_dirty_clear_pending = true;
    WD_UNLOCK();
}

botbod_transform_phase_t botbod_wardrobe_get_transform_phase(void) {
    WD_LOCK();
    uint8_t p = s_tf_phase;
    WD_UNLOCK();
    return (botbod_transform_phase_t)p;
}

uint8_t botbod_wardrobe_get_transform_progress(void) {
    WD_LOCK();
    uint8_t p = s_tf_progress;
    WD_UNLOCK();
    return p;
}

void botbod_wardrobe_set_bench_override(bool active) {
    WD_LOCK();
    if (active && !s_bench_override) {
        s_bench_saved_fx = s_anim_fx.target;
        s_bench_override = true;
        s_bench_start_ms = wd_now_ms();
        s_anim_fx.target = BOTBOD_WD_FX_SPARKLES;
        s_anim_fx.displayed = BOTBOD_WD_FX_SPARKLES;
        s_anim_fx.alpha_q8 = 256u;
        s_tf_phase = (uint8_t)BOTBOD_TRANSFORM_WEAVING;
        s_tf_progress = 55u;
        s_tf_phase_start_ms = s_bench_start_ms;
        s_dirty_clear_pending = true;
    } else if (!active && s_bench_override) {
        s_bench_override = false;
        s_anim_fx.target = s_bench_saved_fx;
        s_anim_fx.displayed = s_bench_saved_fx;
        s_anim_fx.alpha_q8 = (s_bench_saved_fx != 0u) ? 256u : 0u;
        if (!s_installing) {
            s_tf_phase = (uint8_t)BOTBOD_TRANSFORM_IDLE;
            s_tf_progress = 0u;
        }
        s_dirty_clear_pending = true;
    }
    WD_UNLOCK();
}

/* ---------------------------------------------------------------------------
 * 无线换装安全红线校验与后台流式热写 bb_media（严禁触碰 NVS / 引导 / App）
 * --------------------------------------------------------------------------- */

static bool wd_is_valid_id_str(const char *s, size_t max_len) {
    if (!s || !s[0]) return false;
    size_t len = strlen(s);
    if (len == 0u || len >= max_len) return false;
    for (size_t i = 0u; i < len; ++i) {
        unsigned char c = (unsigned char)s[i];
        bool ok = isalnum(c) || c == '_' || c == '-';
        if (!ok) return false;
    }
    return true;
}

static bool wd_is_valid_sha256_hex(const char *s) {
    if (!s || strlen(s) != BOTBOD_OUTFIT_SHA256_HEX_LEN) return false;
    for (size_t i = 0u; i < BOTBOD_OUTFIT_SHA256_HEX_LEN; ++i) {
        if (!isxdigit((unsigned char)s[i])) return false;
    }
    return true;
}

bool botbod_wardrobe_validate_media_partition(const char *label,
                                              uint32_t address,
                                              uint32_t size_bytes) {
    if (!label || strcmp(label, "bb_media") != 0) {
        return false;
    }
    /* 严格锁定微雪 1.75C bb_media 分区边界，数学杜绝触碰 NVS [0x11000, 0x1D000) 或 App 槽位 */
    if (address != BOTBOD_MEDIA_PART_ADDR) {
        return false;
    }
    if (size_bytes == 0u || size_bytes > BOTBOD_MEDIA_PART_MAX_BYTES) {
        return false;
    }
    return true;
}

bool botbod_wardrobe_validate_install_req(const botbod_outfit_install_req_t *req,
                                          char *err_buf, size_t err_cap) {
    if (!req) {
        wd_copy_str(err_buf, err_cap, "安装请求为空");
        return false;
    }
    if (!wd_is_valid_id_str(req->outfit_id, BOTBOD_OUTFIT_ID_MAX)) {
        wd_copy_str(err_buf, err_cap, "outfit_id 非法");
        return false;
    }
    if (strncmp(req->url, "http://", 7) != 0 && strncmp(req->url, "https://", 8) != 0) {
        wd_copy_str(err_buf, err_cap, "仅允许 http/https 受控下载地址");
        return false;
    }
    for (const char *p = req->url; *p; ++p) {
        unsigned char c = (unsigned char)*p;
        if (c < 0x21u || c == 0x7Fu) {
            wd_copy_str(err_buf, err_cap, "下载地址包含非法控制字符");
            return false;
        }
    }
    if (req->size_bytes < BOTBOD_BBDV_HEADER_BYTES ||
        req->size_bytes > BOTBOD_MEDIA_PART_MAX_BYTES) {
        wd_copy_str(err_buf, err_cap, "媒体包体积超出 bb_media 19 MiB 安全上限");
        return false;
    }
    if (!wd_is_valid_sha256_hex(req->sha256_hex)) {
        wd_copy_str(err_buf, err_cap, "缺少合法 64 位 SHA-256 校验值");
        return false;
    }
    return true;
}

bool botbod_wardrobe_is_installing(void) {
    WD_LOCK();
    bool v = s_installing;
    WD_UNLOCK();
    return v;
}

#ifdef ESP_PLATFORM
static void outfit_install_task(void *arg) {
    (void)arg;
    botbod_outfit_install_req_t req;
    WD_LOCK();
    req = s_install_req;
    WD_UNLOCK();

    uint64_t t_start = wd_now_ms();
    char err_msg[96] = "";
    char final_pack_id[24] = "";
    bool ok = false;
    bool flash_suspended = false;
    bool flash_touched = false;
    bool wifi_ps_disabled = false;

    botbod_app_poke_activity();
    botbod_ui_menu_goto_home_for_transform();
    botbod_wardrobe_transform_begin(req.outfit_name, t_start);

    /* 临时关闭 Wi-Fi Modem Sleep 省电，释放全速局域网吞吐并防止擦写期 TCP 退避 */
    if (esp_wifi_set_ps(WIFI_PS_NONE) == ESP_OK) {
        wifi_ps_disabled = true;
    }

    /* 1. 查找并硬核校验 bb_media 唯一目标分区 */
    const esp_partition_t *part = esp_partition_find_first(
        ESP_PARTITION_TYPE_DATA, (esp_partition_subtype_t)0x40, "bb_media");
    if (!part || !botbod_wardrobe_validate_media_partition(part->label, part->address, part->size) ||
        req.size_bytes > part->size) {
        wd_copy_str(err_msg, sizeof(err_msg), "bb_media 分区校验失败，已阻断写入");
        goto cleanup;
    }

    /* 2. 建立受控 HTTP 下载流（禁自动重定向，8 KiB 内部缓冲给 Wi-Fi DMA 留足余量 + 12s 超时） */
    esp_http_client_config_t hcfg;
    memset(&hcfg, 0, sizeof(hcfg));
    hcfg.url = req.url;
    hcfg.method = HTTP_METHOD_GET;
    hcfg.timeout_ms = 12000;
    hcfg.buffer_size = 8192;
    hcfg.keep_alive_enable = false;
    hcfg.disable_auto_redirect = true;
    hcfg.crt_bundle_attach = esp_crt_bundle_attach;

    esp_http_client_handle_t cli = esp_http_client_init(&hcfg);
    if (!cli) {
        wd_copy_str(err_msg, sizeof(err_msg), "初始化 HTTP 下载客户端失败");
        goto cleanup;
    }

    esp_err_t open_err = esp_http_client_open(cli, 0);
    if (open_err != ESP_OK) {
        snprintf(err_msg, sizeof(err_msg), "连接衣橱流失败: %s", esp_err_to_name(open_err));
        esp_http_client_cleanup(cli);
        goto cleanup;
    }

    int64_t content_len = esp_http_client_fetch_headers(cli);
    int status_code = esp_http_client_get_status_code(cli);
    if (status_code != 200) {
        snprintf(err_msg, sizeof(err_msg), "HTTP 状态异常: %d", status_code);
        esp_http_client_close(cli);
        esp_http_client_cleanup(cli);
        goto cleanup;
    }
    if (content_len > 0 && (uint64_t)content_len != (uint64_t)req.size_bytes) {
        snprintf(err_msg, sizeof(err_msg), "流长度不匹配: %lld != %u",
                 (long long)content_len, (unsigned)req.size_bytes);
        esp_http_client_close(cli);
        esp_http_client_cleanup(cli);
        goto cleanup;
    }

    /* 3. 先读取首 64 字节执行 BBDV01 魔数头预检，通过前绝不擦除 Flash */
    uint8_t hdr_buf[BOTBOD_BBDV_HEADER_BYTES];
    size_t hdr_got = 0u;
    int hdr_retry = 0;
    while (hdr_got < sizeof(hdr_buf)) {
        int r = esp_http_client_read(cli, (char *)(hdr_buf + hdr_got),
                                     (int)(sizeof(hdr_buf) - hdr_got));
        if (r == -ESP_ERR_HTTP_EAGAIN || r == 0) {
            if (++hdr_retry > 10) break;
            vTaskDelay(pdMS_TO_TICKS(20));
            continue;
        }
        if (r < 0) break;
        hdr_retry = 0;
        hdr_got += (size_t)r;
    }
    botbod_bbdv_header_t hdr;
    if (hdr_got != sizeof(hdr_buf) || !botbod_bbdv_parse_header(hdr_buf, &hdr) ||
        hdr.total_bytes != req.size_bytes ||
        hdr.width != BOTBOD_BBDV_MAX_EDGE || hdr.height != BOTBOD_BBDV_MAX_EDGE) {
        wd_copy_str(err_msg, sizeof(err_msg), "BBDV01 魔数头或包长预检失败");
        esp_http_client_close(cli);
        esp_http_client_cleanup(cli);
        goto cleanup;
    }
    char candidate_pack_id[24] = "";
    wd_copy_str(candidate_pack_id, sizeof(candidate_pack_id), hdr.pack_id);

    /* 4. 暂停 Core 0 BBDV 解码器并解除 MMU 映射，冻结当前精灵画布进 PSRAM */
    if (!botbod_avatar_media_suspend_for_flash()) {
        wd_copy_str(err_msg, sizeof(err_msg), "无法安全挂起媒体解码器");
        esp_http_client_close(cli);
        esp_http_client_cleanup(cli);
        goto cleanup;
    }
    flash_suspended = true;

    /* 4 KiB 内部 DRAM 扇区写缓冲：单次写仅暂停 Cache ~5ms，严守 Wi-Fi Block ACK 与 DMA 池安全红线 */
    const size_t io_buf_cap = 4096u;
    uint8_t *io_buf = (uint8_t *)heap_caps_malloc(io_buf_cap, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    if (!io_buf) {
        wd_copy_str(err_msg, sizeof(err_msg), "内部写入缓冲分配失败");
        esp_http_client_close(cli);
        esp_http_client_cleanup(cli);
        goto cleanup;
    }

    botbod_wd_sha256_t sha;
    botbod_wd_sha256_init(&sha);
    botbod_wd_sha256_update(&sha, hdr_buf, sizeof(hdr_buf));

    memcpy(io_buf, hdr_buf, sizeof(hdr_buf));
    size_t buf_fill = sizeof(hdr_buf);
    uint32_t written = 0u;
    uint32_t erased_end = 0u;
    uint32_t next_log_at = 512u * 1024u;
    const uint32_t erase_step = 65536u;
    int eagain_streak = 0;
    uint64_t stat_read_us = 0u;
    uint64_t stat_erase_us = 0u;
    uint64_t stat_write_us = 0u;
    uint32_t stat_eagain_cnt = 0u;

    while (written + buf_fill < req.size_bytes) {
        size_t need = io_buf_cap - buf_fill;
        uint32_t rem = req.size_bytes - (written + (uint32_t)buf_fill);
        if (need > rem) need = rem;

        int64_t tr0 = esp_timer_get_time();
        int r = esp_http_client_read(cli, (char *)(io_buf + buf_fill), (int)need);
        stat_read_us += (uint64_t)(esp_timer_get_time() - tr0);
        if (r == -ESP_ERR_HTTP_EAGAIN) {
            stat_eagain_cnt++;
            if (++eagain_streak > 4) {
                wd_copy_str(err_msg, sizeof(err_msg), "无线流接收超时");
                break;
            }
            vTaskDelay(pdMS_TO_TICKS(40));
            continue;
        }
        if (r < 0) {
            snprintf(err_msg, sizeof(err_msg), "无线流读取中断 (%d)", r);
            break;
        }
        if (r == 0) {
            if (esp_http_client_is_complete_data_received(cli)) {
                break;
            }
            if (++eagain_streak > 8) {
                wd_copy_str(err_msg, sizeof(err_msg), "无线流对端提前断开");
                break;
            }
            vTaskDelay(pdMS_TO_TICKS(20));
            continue;
        }
        eagain_streak = 0;
        botbod_wd_sha256_update(&sha, io_buf + buf_fill, (size_t)r);
        buf_fill += (size_t)r;

        if (buf_fill == io_buf_cap || (written + (uint32_t)buf_fill) == req.size_bytes) {
            uint32_t write_end = written + (uint32_t)buf_fill;
            while (erased_end < write_end) {
                uint32_t e_len = erase_step;
                if (erased_end + e_len > part->size) {
                    e_len = (part->size - erased_end) & ~4095u;
                }
                if (e_len == 0u) {
                    wd_copy_str(err_msg, sizeof(err_msg), "擦除越界已阻断");
                    break;
                }
                int64_t te0 = esp_timer_get_time();
                esp_err_t er = esp_partition_erase_range(part, erased_end, e_len);
                stat_erase_us += (uint64_t)(esp_timer_get_time() - te0);
                if (er != ESP_OK) {
                    snprintf(err_msg, sizeof(err_msg), "擦除 bb_media 失败: %s", esp_err_to_name(er));
                    break;
                }
                flash_touched = true;
                erased_end += e_len;
                botbod_app_poke_activity();
                vTaskDelay(1); /* 擦除 64 KiB 后让步给 Wi-Fi 收包与 Core 1 60 FPS 魔法动画 */
            }
            if (err_msg[0] != '\0') break;

            int64_t tw0 = esp_timer_get_time();
            esp_err_t wr = esp_partition_write(part, written, io_buf, buf_fill);
            stat_write_us += (uint64_t)(esp_timer_get_time() - tw0);
            if (wr != ESP_OK) {
                snprintf(err_msg, sizeof(err_msg), "写入 bb_media 失败: %s", esp_err_to_name(wr));
                break;
            }
            flash_touched = true;
            written += (uint32_t)buf_fill;
            buf_fill = 0u;

            uint8_t pct = (uint8_t)(((uint64_t)written * 96ULL) / (uint64_t)req.size_bytes);
            if (pct < 2u) pct = 2u;
            botbod_wardrobe_transform_set_progress(pct, wd_now_ms());
            if ((written & 0xFFFFu) == 0u) {
                botbod_app_poke_activity();
                vTaskDelay(1);
            }
            if (written >= next_log_at) {
                ESP_LOGI(TAG, "无线换装进度: %s %u%% (%u/%u B, total=%u ms, rd=%u er=%u wr=%u ea=%u)",
                         req.outfit_id, (unsigned)pct, (unsigned)written,
                         (unsigned)req.size_bytes, (unsigned)(wd_now_ms() - t_start),
                         (unsigned)(stat_read_us / 1000u), (unsigned)(stat_erase_us / 1000u),
                         (unsigned)(stat_write_us / 1000u), (unsigned)stat_eagain_cnt);
                next_log_at += 2u * 1024u * 1024u;
            }
        }
    }

    heap_caps_free(io_buf);
    esp_http_client_close(cli);
    esp_http_client_cleanup(cli);

    if (err_msg[0] != '\0' || written != req.size_bytes) {
        if (err_msg[0] == '\0') {
            snprintf(err_msg, sizeof(err_msg), "写入字节不足: %u/%u",
                     (unsigned)written, (unsigned)req.size_bytes);
        }
        if (flash_touched) {
            (void)esp_partition_erase_range(part, 0u, 4096u);
        }
        goto cleanup;
    }

    /* 5. 整包 SHA-256 严格一致校验 */
    char actual_sha[65];
    botbod_wd_sha256_final_hex(&sha, actual_sha);
    if (!wd_str_ieq(actual_sha, req.sha256_hex)) {
        wd_copy_str(err_msg, sizeof(err_msg), "整包 SHA-256 校验不一致，已安全清零魔数");
        (void)esp_partition_erase_range(part, 0u, 4096u);
        goto cleanup;
    }

    botbod_wardrobe_transform_set_progress(99u, wd_now_ms());

    /* 6. 热重载 bb_media 并触发星芒绽放 + 15 帧硬件双槽叠化亮相！ */
    if (!botbod_avatar_media_reload_with_xfade()) {
        wd_copy_str(err_msg, sizeof(err_msg), "BBDV01 索引 CRC 复核失败，已回退内置保底渲染");
        (void)esp_partition_erase_range(part, 0u, 4096u);
        botbod_avatar_media_resume_after_abort();
        flash_suspended = false;
        goto cleanup;
    }
    flash_suspended = false;
    wd_copy_str(final_pack_id, sizeof(final_pack_id), candidate_pack_id);

    botbod_wardrobe_set_installed_outfit(req.outfit_id, req.outfit_name, true);
    if (req.effect_override >= 0 && req.effect_override < (int8_t)BOTBOD_WD_FX_COUNT) {
        (void)botbod_wardrobe_set_effect((uint8_t)req.effect_override, true, true);
    }
    botbod_wardrobe_transform_trigger_burst(wd_now_ms());
    botbod_ui_menu_sync_settings();
    ok = true;

cleanup:
    if (wifi_ps_disabled) {
        (void)esp_wifi_set_ps(WIFI_PS_MIN_MODEM);
    }
    if (flash_suspended) {
        botbod_avatar_media_resume_after_abort();
    }
    uint32_t elapsed = (uint32_t)(wd_now_ms() - t_start);
    if (!ok) {
        ESP_LOGW(TAG, "无线换装失败 (%s): %s", req.outfit_id, err_msg);
        if (flash_touched) {
            /* 已触盘清零魔数并安全回退内置原版保底渲染，同步校正 NVS 与本机状态避免谎报旧套装 */
            botbod_wardrobe_set_installed_outfit("default", "原版默认", true);
            botbod_ui_menu_sync_settings();
            botbod_ui_show_toast(bb_tr(BB_STR_TOAST_WARDROBE_ABORT_FALLBACK));
            final_pack_id[0] = '\0';
        } else {
            /* 未触碰 Flash，原套装完好无损 */
            const char *cur_pk = botbod_avatar_get_bbdv_pack_id();
            wd_copy_str(final_pack_id, sizeof(final_pack_id), cur_pk ? cur_pk : "");
            botbod_ui_show_toast(bb_tr(BB_STR_TOAST_WARDROBE_ABORT_KEEP));
        }
        botbod_wardrobe_transform_fail(wd_now_ms());
    } else {
        ESP_LOGI(TAG, "无线换装成功: outfit=%s, pack=%s, %u B, 耗时 %u ms",
                 req.outfit_id, final_pack_id, (unsigned)req.size_bytes, (unsigned)elapsed);
    }

    char cur_oid_now[BOTBOD_OUTFIT_ID_MAX];
    WD_LOCK();
    wd_copy_str(cur_oid_now, sizeof(cur_oid_now), s_outfit_id[0] ? s_outfit_id : "default");
    s_installing = false;
    s_install_task = NULL;
    WD_UNLOCK();

    botbod_net_notify_outfit_install_done(req.outfit_id, ok, cur_oid_now, final_pack_id, elapsed,
                                          ok ? "" : err_msg);
    vTaskDelete(NULL);
}
#endif

bool botbod_wardrobe_start_install(const botbod_outfit_install_req_t *req,
                                   char *err_buf, size_t err_cap) {
    if (!botbod_wardrobe_validate_install_req(req, err_buf, err_cap)) {
        return false;
    }
    WD_LOCK();
    if (s_installing) {
        WD_UNLOCK();
        wd_copy_str(err_buf, err_cap, "正在魔法换装中，请稍候");
        return false;
    }
    s_installing = true;
#ifdef ESP_PLATFORM
    s_install_req = *req;
#endif
    WD_UNLOCK();

#ifdef ESP_PLATFORM
    /* 写 Flash 期间 SPI Cache 会暂停，换装任务栈必须位于内部 DRAM 且留足 10 KB 应对云端 HTTPS TLS 握手 */
    BaseType_t res = xTaskCreate(outfit_install_task, "bb_wd_ota", 10240, NULL, 3, &s_install_task);
    if (res != pdPASS) {
        WD_LOCK();
        s_installing = false;
        s_install_task = NULL;
        WD_UNLOCK();
        wd_copy_str(err_buf, err_cap, "创建无线换装任务失败");
        return false;
    }
#else
    botbod_wardrobe_transform_begin(req->outfit_name, wd_now_ms());
#endif
    return true;
}

/* ---------------------------------------------------------------------------
 * 摘要、JSON 格式化与状态机步进
 * --------------------------------------------------------------------------- */

void botbod_wardrobe_format_summary(char *out, size_t cap, bool en) {
    if (!out || cap == 0u) return;
    WD_LOCK();
    const char *oname = wd_lookup_catalog_name_locked(s_outfit_id, en);
    uint8_t fx = s_anim_fx.target;
    bool inst = s_installing;
    uint8_t pct = s_tf_progress;
    char cstat[BOTBOD_OUTFIT_NAME_MAX];
    wd_copy_str(cstat, sizeof(cstat), en ? s_custom_status_en : s_custom_status_zh);
    WD_UNLOCK();

    if (inst) {
        snprintf(out, cap, bb_tr_lang(BB_STR_WD_TRANSFORMING_FMT,
                                      en ? BOTBOD_LANG_EN : BOTBOD_LANG_ZH_CN),
                 (unsigned)pct);
        return;
    }
    if (cstat[0]) {
        wd_copy_str(out, cap, cstat);
        return;
    }
    if (fx != BOTBOD_WD_FX_NONE) {
        snprintf(out, cap, "%s · %s", oname, botbod_wardrobe_effect_label(fx, en));
    } else {
        wd_copy_str(out, cap, oname);
    }
}

void botbod_wardrobe_format_json(char *out, size_t cap) {
    if (!out || cap == 0u) return;
    botbod_wardrobe_state_t st;
    botbod_wardrobe_get_state(&st);
    const char *pack_id = "";
#ifdef ESP_PLATFORM
    pack_id = botbod_avatar_get_bbdv_pack_id();
#endif
    char esc_oid[BOTBOD_OUTFIT_ID_MAX * 2u];
    char esc_name[BOTBOD_OUTFIT_NAME_MAX * 2u];
    char esc_pack[64];
    size_t p1 = 0u, p2 = 0u, p3 = 0u;
    esc_oid[0] = '\0';
    esc_name[0] = '\0';
    esc_pack[0] = '\0';
    wd_append_json_escaped(esc_oid, sizeof(esc_oid), &p1, st.outfit_id[0] ? st.outfit_id : "default");
    wd_append_json_escaped(esc_name, sizeof(esc_name), &p2, st.outfit_name);
    wd_append_json_escaped(esc_pack, sizeof(esc_pack), &p3, pack_id ? pack_id : "");

    snprintf(out, cap,
             "{\"outfit_id\":\"%s\",\"outfit_name\":\"%s\",\"pack_id\":\"%s\","
             "\"effect\":\"%s\",\"auto_enabled\":%s,\"installing\":%s,\"progress_pct\":%u}",
             esc_oid,
             esc_name,
             esc_pack,
             botbod_wardrobe_effect_slug(st.effect),
             st.auto_enabled ? "true" : "false",
             st.installing ? "true" : "false",
             (unsigned)st.progress_pct);
}

static bool wd_step_fx_anim(wd_fx_anim_t *slot, uint32_t dt_ms) {
    bool changed = false;
    uint16_t step = (uint16_t)((dt_ms * 256u + WD_FADE_MS / 2u) / WD_FADE_MS);
    if (step == 0u) step = 1u;
    if (slot->displayed == slot->target) {
        if (slot->target != 0u && slot->alpha_q8 < 256u) {
            slot->alpha_q8 = (slot->alpha_q8 + step >= 256u) ? 256u : (uint16_t)(slot->alpha_q8 + step);
            changed = true;
        } else if (slot->target == 0u && slot->alpha_q8 > 0u) {
            slot->alpha_q8 = (slot->alpha_q8 <= step) ? 0u : (uint16_t)(slot->alpha_q8 - step);
            changed = true;
        }
    } else {
        if (slot->displayed == 0u) {
            slot->displayed = slot->target;
            slot->alpha_q8 = (step >= 256u) ? 256u : step;
            changed = true;
        } else if (slot->alpha_q8 > step) {
            slot->alpha_q8 = (uint16_t)(slot->alpha_q8 - step);
            changed = true;
        } else {
            slot->alpha_q8 = 0u;
            slot->displayed = slot->target;
            changed = true;
        }
    }
    return changed;
}

bool botbod_wardrobe_tick(uint64_t now_ms) {
    uint32_t dt_ms = 16u;
    if (s_last_tick_ms != 0u && now_ms > s_last_tick_ms) {
        uint64_t diff = now_ms - s_last_tick_ms;
        dt_ms = (diff > 80u) ? 80u : (uint32_t)diff;
    }
    s_last_tick_ms = now_ms;

    bool changed = false;
    WD_LOCK();
    if (wd_step_fx_anim(&s_anim_fx, dt_ms)) {
        changed = true;
    }
    if (s_bench_override) {
        /* 压测期间以 3 秒一轮平滑循环魔法编织 -> 星芒绽放，不触碰 Flash */
        uint64_t el = (now_ms >= s_bench_start_ms) ? (now_ms - s_bench_start_ms) : 0u;
        uint32_t cyc = (uint32_t)(el % 3000u);
        if (cyc < 2280u) {
            s_tf_phase = (uint8_t)BOTBOD_TRANSFORM_WEAVING;
            s_tf_progress = (uint8_t)((cyc * 100u) / 2280u);
        } else {
            if (s_tf_phase != (uint8_t)BOTBOD_TRANSFORM_BURST) {
                s_tf_phase = (uint8_t)BOTBOD_TRANSFORM_BURST;
                s_tf_phase_start_ms = now_ms;
            }
            s_tf_progress = 100u;
        }
        changed = true;
    } else if (s_tf_phase == (uint8_t)BOTBOD_TRANSFORM_BURST) {
        uint64_t age = (now_ms >= s_tf_phase_start_ms) ? (now_ms - s_tf_phase_start_ms) : 0u;
        if (age >= WD_BURST_DUR_MS) {
            s_tf_phase = (uint8_t)BOTBOD_TRANSFORM_IDLE;
            s_tf_progress = 0u;
            s_dirty_clear_pending = true;
        }
        changed = true;
    } else if (s_tf_phase == (uint8_t)BOTBOD_TRANSFORM_ERROR) {
        uint64_t age = (now_ms >= s_tf_phase_start_ms) ? (now_ms - s_tf_phase_start_ms) : 0u;
        if (age >= WD_ERROR_DUR_MS) {
            s_tf_phase = (uint8_t)BOTBOD_TRANSFORM_IDLE;
            s_tf_progress = 0u;
            s_dirty_clear_pending = true;
        }
        changed = true;
    } else if (s_tf_phase == (uint8_t)BOTBOD_TRANSFORM_WEAVING) {
        changed = true;
    }
    WD_UNLOCK();
    return changed;
}

bool botbod_wardrobe_has_active_layers(void) {
    WD_LOCK();
    bool active = (s_anim_fx.displayed != 0u && s_anim_fx.alpha_q8 > 0u) ||
                  (s_anim_fx.target != 0u) ||
                  (s_tf_phase != (uint8_t)BOTBOD_TRANSFORM_IDLE);
    WD_UNLOCK();
    return active;
}

bool botbod_wardrobe_has_active_effect(void) {
    return botbod_wardrobe_has_active_layers();
}

bool botbod_wardrobe_has_pending_dirty(void) {
    WD_LOCK();
    bool d = s_dirty_clear_pending;
    WD_UNLOCK();
    return d;
}

bool botbod_wardrobe_is_animating(void) {
    WD_LOCK();
    bool anim = (s_anim_fx.displayed != s_anim_fx.target) ||
                (s_anim_fx.target != 0u && s_anim_fx.alpha_q8 < 256u) ||
                (s_anim_fx.target == 0u && s_anim_fx.alpha_q8 > 0u) ||
                (s_tf_phase != (uint8_t)BOTBOD_TRANSFORM_IDLE);
    WD_UNLOCK();
    return anim;
}

/* ---------------------------------------------------------------------------
 * 纯内存 60 FPS 氛围粒子 + 魔法星光/光带编织变身 帧初预计算与条带渲染
 * --------------------------------------------------------------------------- */

static void wd_prepare_particles(uint8_t kind, uint8_t fx_opa_q8, uint64_t now_ms) {
    s_fctx.particle_cnt = 0u;
    if (kind == BOTBOD_WD_FX_NONE || fx_opa_q8 == 0u) {
        return;
    }
    uint8_t count = 22u;
    if (kind == BOTBOD_WD_FX_RAIN) count = 26u;
    else if (kind == BOTBOD_WD_FX_BUBBLES) count = 16u;
    else if (kind == BOTBOD_WD_FX_SPARKLES) count = 20u;
    else if (kind == BOTBOD_WD_FX_SAKURA) count = 18u;
    if (count > WD_MAX_PARTICLES) count = WD_MAX_PARTICLES;

    uint32_t t_ms = (uint32_t)now_ms;
    for (uint8_t i = 0u; i < count; ++i) {
        uint32_t h1 = (uint32_t)(i + 1u) * 2654435761u;
        uint32_t h2 = (uint32_t)(i + 17u) * 2246822519u;
        wd_particle_t *p = &s_fctx.particles[s_fctx.particle_cnt];
        p->kind = kind;

        if (kind == BOTBOD_WD_FX_SNOW) {
            uint32_t spd = 28u + (h1 & 31u);
            int32_t y_span = (WD_FX_BAND_Y1 - WD_FX_BAND_Y0);
            int32_t y = WD_FX_BAND_Y0 + (int32_t)((((uint64_t)t_ms * spd) / 1000ULL + (h2 % (uint32_t)y_span)) % (uint32_t)y_span);
            int32_t base_x = 34 + (int32_t)(h1 % 398u);
            int32_t sway = (wd_sin_q8((int32_t)((t_ms / 18u + (h2 & 255u)) % 360u)) * 12) >> 8;
            p->x = (int16_t)(base_x + sway);
            p->y = (int16_t)y;
            p->size = (uint8_t)(2u + (h1 % 3u));
            p->opa_w32 = (uint8_t)((((16u + (h2 & 12u)) * fx_opa_q8) + 128u) >> 8);
            p->color_main = wd_rgb565(228, 240, 255);
            p->color_hi = wd_rgb565(255, 255, 255);
            p->phase = (uint8_t)(h2 & 255u);
        } else if (kind == BOTBOD_WD_FX_RAIN) {
            uint32_t spd = 195u + (h1 & 95u);
            int32_t y_span = (WD_FX_BAND_Y1 - WD_FX_BAND_Y0);
            int32_t y = WD_FX_BAND_Y0 + (int32_t)((((uint64_t)t_ms * spd) / 1000ULL + (h2 % (uint32_t)y_span)) % (uint32_t)y_span);
            int32_t base_x = 40 + (int32_t)(h1 % 386u);
            p->x = (int16_t)base_x;
            p->y = (int16_t)y;
            p->size = (uint8_t)(6u + (h1 % 5u)); /* 雨丝半长 */
            p->opa_w32 = (uint8_t)((((13u + (h2 & 10u)) * fx_opa_q8) + 128u) >> 8);
            p->color_main = wd_rgb565(135, 206, 255);
            p->color_hi = wd_rgb565(220, 245, 255);
            p->phase = (uint8_t)(h2 & 255u);
        } else if (kind == BOTBOD_WD_FX_SPARKLES) {
            int32_t ang = (int32_t)((h1 % 360u) + (t_ms / 48u)) % 360;
            int32_t rad = 112 + (int32_t)(h2 % 94u);
            p->x = (int16_t)(WD_DISP_CX + ((wd_cos_q8(ang) * rad) >> 8));
            p->y = (int16_t)(WD_DISP_CY + ((wd_sin_q8(ang) * rad) >> 8));
            int32_t tw = wd_sin_q8((int32_t)((t_ms / 5u + (h2 % 360u)) % 360u));
            uint32_t tw_u = (tw > 0) ? (uint32_t)tw : 0u;
            p->size = (uint8_t)(3u + ((tw_u * 4u) >> 8));
            p->opa_w32 = (uint8_t)((((6u + ((tw_u * 24u) >> 8)) * fx_opa_q8) + 128u) >> 8);
            p->color_main = ((i & 1u) == 0u) ? wd_rgb565(255, 224, 128) : wd_rgb565(168, 232, 255);
            p->color_hi = wd_rgb565(255, 255, 244);
            p->phase = (uint8_t)(tw_u & 255u);
        } else if (kind == BOTBOD_WD_FX_SAKURA) {
            uint32_t spd = 34u + (h1 & 23u);
            int32_t y_span = (WD_FX_BAND_Y1 - WD_FX_BAND_Y0);
            int32_t y = WD_FX_BAND_Y0 + (int32_t)((((uint64_t)t_ms * spd) / 1000ULL + (h2 % (uint32_t)y_span)) % (uint32_t)y_span);
            int32_t base_x = 36 + (int32_t)(h1 % 394u);
            int32_t sway = (wd_sin_q8((int32_t)((t_ms / 14u + (h2 & 255u)) % 360u)) * 18) >> 8;
            p->x = (int16_t)(base_x + sway);
            p->y = (int16_t)y;
            p->size = (uint8_t)(3u + (h1 % 3u));
            p->opa_w32 = (uint8_t)((((18u + (h2 & 10u)) * fx_opa_q8) + 128u) >> 8);
            p->color_main = wd_rgb565(255, 168, 206);
            p->color_hi = wd_rgb565(255, 224, 238);
            p->phase = (uint8_t)((t_ms / 10u + h2) & 255u);
        } else { /* BUBBLES */
            uint32_t spd = 30u + (h1 & 27u);
            int32_t y_span = (WD_FX_BAND_Y1 - WD_FX_BAND_Y0);
            int32_t y = WD_FX_BAND_Y1 - (int32_t)((((uint64_t)t_ms * spd) / 1000ULL + (h2 % (uint32_t)y_span)) % (uint32_t)y_span);
            int32_t base_x = 40 + (int32_t)(h1 % 386u);
            int32_t sway = (wd_sin_q8((int32_t)((t_ms / 18u + (h2 & 255u)) % 360u)) * 10) >> 8;
            p->x = (int16_t)(base_x + sway);
            p->y = (int16_t)y;
            p->size = (uint8_t)(5u + (h1 % 5u));
            p->opa_w32 = (uint8_t)((((14u + (h2 & 8u)) * fx_opa_q8) + 128u) >> 8);
            p->color_main = wd_rgb565(120, 228, 255);
            p->color_hi = wd_rgb565(235, 250, 255);
            p->phase = (uint8_t)(h2 & 255u);
        }

        int32_t dx = p->x - WD_DISP_CX;
        int32_t dy = p->y - WD_DISP_CY;
        int32_t max_r = 229 - (int32_t)p->size;
        if (dx * dx + dy * dy > 231 * 231) {
            continue;
        }
        p->inside = (dx * dx + dy * dy <= max_r * max_r) ? 1u : 0u;
        p->y0 = (int16_t)(p->y - (int32_t)p->size);
        p->y1 = (int16_t)(p->y + (int32_t)p->size);
        if (p->y0 < 0) p->y0 = 0;
        if (p->y1 >= WD_DISP_H) p->y1 = WD_DISP_H - 1;
        if (p->y0 < s_fctx.bounds_y0) s_fctx.bounds_y0 = p->y0;
        if (p->y1 > s_fctx.bounds_y1) s_fctx.bounds_y1 = p->y1;
        s_fctx.particle_cnt++;
    }
}

static void wd_push_magic_star(int32_t x, int32_t y, uint8_t radius, uint8_t kind,
                               uint8_t opa_w32, uint16_t col_core, uint16_t col_glow) {
    if (s_fctx.star_cnt >= WD_MAX_MAGIC_STARS || opa_w32 == 0u) return;
    if (!wd_in_circle(x, y)) return;
    wd_magic_star_t *st = &s_fctx.stars[s_fctx.star_cnt++];
    st->x = (int16_t)x;
    st->y = (int16_t)y;
    st->radius = radius;
    st->kind = kind;
    st->opa_w32 = (opa_w32 > 32u) ? 32u : opa_w32;
    st->col_core = col_core;
    st->col_glow = col_glow;
    int32_t y0 = y - (int32_t)radius;
    int32_t y1 = y + (int32_t)radius;
    if (y0 < 0) y0 = 0;
    if (y1 >= WD_DISP_H) y1 = WD_DISP_H - 1;
    st->y0 = (int16_t)y0;
    st->y1 = (int16_t)y1;
    if (y0 < s_fctx.bounds_y0) s_fctx.bounds_y0 = y0;
    if (y1 > s_fctx.bounds_y1) s_fctx.bounds_y1 = y1;
}

static void wd_prepare_transform(uint8_t phase, uint8_t pct, uint64_t phase_start_ms,
                                 uint64_t begin_ms, uint64_t now_ms) {
    s_fctx.star_cnt = 0u;
    s_fctx.arc_end_deg = 0u;
    s_fctx.arc_opa_w32 = 0u;
    s_fctx.ring_r = 0u;
    s_fctx.ring_opa_w32 = 0u;
    s_fctx.transform_active = false;
    s_fctx.transform_phase = phase;
    s_fctx.progress_pct = pct;

    if (phase == (uint8_t)BOTBOD_TRANSFORM_IDLE) {
        return;
    }
    s_fctx.transform_active = true;

    const uint16_t col_gold_core = wd_rgb565(255, 250, 224);
    const uint16_t col_gold_glow = wd_rgb565(255, 206, 86);
    const uint16_t col_cyan_core = wd_rgb565(232, 252, 255);
    const uint16_t col_cyan_glow = wd_rgb565(102, 214, 255);
    const uint16_t col_rose_glow = wd_rgb565(255, 132, 168);

    uint32_t t_ms = (uint32_t)((now_ms >= begin_ms) ? (now_ms - begin_ms) : now_ms);

    if (phase == (uint8_t)BOTBOD_TRANSFORM_WEAVING) {
        /* 1. 外缘魔法星光进度弧：0..360°（半径 192 紧贴精灵并与 60 FPS 脏区对齐） */
        uint16_t deg = (uint16_t)(((uint32_t)pct * 360u) / 100u);
        if (deg < 18u) deg = 18u;
        s_fctx.arc_end_deg = deg;
        s_fctx.arc_opa_w32 = 25u;
        s_fctx.bounds_y0 = WD_DISP_CY - WD_MAGIC_RING_R - 8;
        s_fctx.bounds_y1 = WD_DISP_CY + WD_MAGIC_RING_R + 8;

        /* 进度弧亮头星珠 */
        int32_t head_ang = (int32_t)deg - 90;
        int32_t hx = WD_DISP_CX + ((wd_cos_q8(head_ang) * WD_MAGIC_RING_R) >> 8);
        int32_t hy = WD_DISP_CY + ((wd_sin_q8(head_ang) * WD_MAGIC_RING_R) >> 8);
        wd_push_magic_star(hx, hy, 7u, 1u, 32u, col_gold_core, col_gold_glow);

        /* 2. 双螺旋魔法星光织带：24 枚星辉节点绕精灵轮廓由下而上旋织 */
        int32_t weave_top = 385 - (int32_t)(((uint32_t)pct * 295u) / 100u);
        for (int i = 0; i < 24; ++i) {
            int strand = i & 1;
            int idx = i >> 1; /* 0..11 */
            int32_t ang = (int32_t)((t_ms / 4u) + (uint32_t)idx * 32u + (uint32_t)strand * 180u) % 360;
            int32_t y = 386 - idx * 27;
            /* 随进度微微波动，未织到顶部区域亮度渐弱营造从脚底往上织衣感 */
            int32_t dist_to_front = y - weave_top;
            uint8_t opa = 26u;
            if (dist_to_front < -40) {
                opa = 8u;
            } else if (dist_to_front < 0) {
                opa = (uint8_t)(26 + (dist_to_front * 18) / 40);
            } else if (dist_to_front < 36) {
                opa = 32u; /* 编织锋面最璀璨 */
            }
            /* 前景半弧更亮、背面半弧更柔，形成真实 3D 环绕透视 */
            int32_t depth_sin = wd_sin_q8(ang);
            if (depth_sin < 0) {
                opa = (uint8_t)((opa * 5u) / 10u);
            }
            int32_t rx = 122 + ((wd_sin_q8(idx * 26 + (int32_t)(t_ms / 12u)) * 16) >> 8);
            int32_t x = WD_DISP_CX + ((wd_cos_q8(ang) * rx) >> 8);
            int32_t yy = y + ((depth_sin * 12) >> 8);
            uint8_t r = (dist_to_front >= -12 && dist_to_front < 36) ? 7u : 5u;
            wd_push_magic_star(x, yy, r, (idx % 3 == 0) ? 1u : 0u, opa,
                               strand ? col_cyan_core : col_gold_core,
                               strand ? col_cyan_glow : col_gold_glow);
        }

        /* 3. 14 颗绕身漂浮闪烁的细碎四角星芒 */
        for (int i = 0; i < 14; ++i) {
            uint32_t h1 = (uint32_t)(i + 3u) * 2654435761u;
            uint32_t h2 = (uint32_t)(i + 29u) * 2246822519u;
            int32_t ang = (int32_t)((h1 % 360u) + (t_ms / 15u)) % 360;
            int32_t rad = 112 + (int32_t)(h2 % 70u);
            int32_t x = WD_DISP_CX + ((wd_cos_q8(ang) * rad) >> 8);
            int32_t y = WD_DISP_CY + ((wd_sin_q8(ang) * rad) >> 8) - (int32_t)((t_ms / 24u + h1) % 30u) + 15;
            if (y < WD_FX_BAND_Y0 + 6) y = WD_FX_BAND_Y0 + 6;
            if (y > WD_FX_BAND_Y1 - 6) y = WD_FX_BAND_Y1 - 6;
            int32_t tw = wd_sin_q8((int32_t)((t_ms / 3u + (h2 % 360u)) % 360u));
            uint8_t opa = (tw > 0) ? (uint8_t)(8u + ((uint32_t)tw * 22u >> 8)) : 6u;
            wd_push_magic_star(x, y, (uint8_t)(4u + (i % 3)), 1u, opa,
                               (i & 1) ? col_cyan_core : col_gold_core,
                               (i & 1) ? col_cyan_glow : col_gold_glow);
        }
    } else if (phase == (uint8_t)BOTBOD_TRANSFORM_BURST) {
        uint64_t age = (now_ms >= phase_start_ms) ? (now_ms - phase_start_ms) : 0u;
        if (age > WD_BURST_DUR_MS) age = WD_BURST_DUR_MS;
        uint32_t p_q8 = (uint32_t)((age * 256ULL) / WD_BURST_DUR_MS); /* 0..256 */
        uint32_t ease = wd_smoothstep_q8((uint16_t)p_q8);

        /* 星辉扩散波环：柔和金辉张开消隐，不抢新穿搭主视觉 */
        if (p_q8 < 180u) {
            s_fctx.ring_r = (uint16_t)(42u + ((ease * 150u) >> 8));
            uint32_t fade = (p_q8 < 48u) ? ((p_q8 * 20u) / 48u) : (((180u - p_q8) * 20u) / 132u);
            s_fctx.ring_opa_w32 = (uint8_t)fade;
            s_fctx.ring_col = col_gold_glow;
            s_fctx.bounds_y0 = WD_FX_BAND_Y0;
            s_fctx.bounds_y1 = WD_FX_BAND_Y1;
        }

        /* 28 颗星芒从精灵周身四散绽放飘落 */
        uint32_t inv_q8 = 256u - p_q8;
        for (int i = 0; i < 28; ++i) {
            uint32_t h1 = (uint32_t)(i + 5u) * 2654435761u;
            int32_t ang = (int32_t)((i * 360) / 28 + (int32_t)(h1 % 11u));
            int32_t rad = 46 + (int32_t)((ease * (126u + (h1 % 26u))) >> 8);
            int32_t x = WD_DISP_CX + ((wd_cos_q8(ang) * rad) >> 8);
            int32_t y = WD_DISP_CY + ((wd_sin_q8(ang) * rad) >> 8) + (int32_t)((p_q8 * 14u) >> 8);
            uint8_t opa = (uint8_t)((inv_q8 * 28u) >> 8);
            uint8_t r = (uint8_t)(4u + ((inv_q8 * 4u) >> 8));
            wd_push_magic_star(x, y, r, (i % 2 == 0) ? 1u : 2u, opa,
                               (i % 3 == 0) ? col_cyan_core : col_gold_core,
                               (i % 3 == 0) ? col_cyan_glow : col_gold_glow);
        }
    } else if (phase == (uint8_t)BOTBOD_TRANSFORM_ERROR) {
        uint64_t age = (now_ms >= phase_start_ms) ? (now_ms - phase_start_ms) : 0u;
        if (age > WD_ERROR_DUR_MS) age = WD_ERROR_DUR_MS;
        uint32_t inv = 256u - (uint32_t)((age * 256ULL) / WD_ERROR_DUR_MS);
        s_fctx.ring_r = WD_MAGIC_RING_R;
        s_fctx.ring_opa_w32 = (uint8_t)((inv * 20u) >> 8);
        s_fctx.ring_col = col_rose_glow;
        s_fctx.bounds_y0 = WD_FX_BAND_Y0;
        s_fctx.bounds_y1 = WD_FX_BAND_Y1;
    }
}

bool botbod_wardrobe_prepare_frame(int32_t avatar_shift_y, uint64_t now_ms) {
    (void)avatar_shift_y;
    (void)botbod_wardrobe_tick(now_ms);

    uint8_t fx_disp = 0u;
    uint16_t fx_alpha_q8 = 0u;
    uint8_t tf_phase = 0u;
    uint8_t tf_pct = 0u;
    uint64_t tf_pstart = 0u;
    uint64_t tf_begin = 0u;

    WD_LOCK();
    fx_disp = s_anim_fx.displayed;
    fx_alpha_q8 = s_anim_fx.alpha_q8;
    tf_phase = s_tf_phase;
    tf_pct = s_tf_progress;
    tf_pstart = s_tf_phase_start_ms;
    tf_begin = s_tf_begin_ms;
    s_dirty_clear_pending = false;
    WD_UNLOCK();

    memset(&s_fctx, 0, sizeof(s_fctx));
    s_fctx.bounds_y0 = WD_DISP_H;
    s_fctx.bounds_y1 = -1;

    uint8_t fx_opa = (fx_disp != 0u) ? wd_smoothstep_q8(fx_alpha_q8) : 0u;
    if (fx_opa > 0u) {
        s_fctx.any_effect = true;
        wd_prepare_particles(fx_disp, fx_opa, now_ms);
    }
    if (tf_phase != (uint8_t)BOTBOD_TRANSFORM_IDLE) {
        wd_prepare_transform(tf_phase, tf_pct, tf_pstart, tf_begin, now_ms);
    }

    bool active = s_fctx.any_effect || s_fctx.transform_active;
    WD_LOCK();
    s_prev_had_layers = active;
    WD_UNLOCK();
    return active;
}

bool botbod_wardrobe_get_dirty_y_bounds(int32_t avatar_shift_y,
                                        int32_t *out_y0, int32_t *out_y1) {
    (void)avatar_shift_y;
    if (!out_y0 || !out_y1) return false;
    bool active = botbod_wardrobe_has_active_layers();
    WD_LOCK();
    bool prev_had = s_prev_had_layers;
    WD_UNLOCK();
    bool need_clear = botbod_wardrobe_has_pending_dirty() || prev_had;
    if (!active && !need_clear) {
        return false;
    }
    /* 紧凑对齐 60 FPS 精灵活跃垂直带 [32..434]，保证零残影且省下 14% QSPI 传输时间 */
    *out_y0 = WD_FX_BAND_Y0 - 4;
    *out_y1 = WD_FX_BAND_Y1 + 4;
    return true;
}

bool botbod_wardrobe_stripe_needs_overlay(int32_t y0, int32_t y1) {
    if (!s_fctx.any_effect && !s_fctx.transform_active) {
        return false;
    }
    if (s_fctx.bounds_y0 > s_fctx.bounds_y1) {
        return false;
    }
    return !(y1 < s_fctx.bounds_y0 || y0 > s_fctx.bounds_y1);
}

static void wd_draw_pixel_add(uint16_t *dst_stripe, int32_t w, int32_t y0, int32_t y1,
                              int32_t x, int32_t y, uint16_t col, uint32_t w32, bool check_circle) {
    if (y < y0 || y > y1 || x < 0 || x >= w || w32 == 0u) return;
    if (check_circle && !wd_in_circle(x, y)) return;
    uint16_t *px = &dst_stripe[(size_t)(y - y0) * (size_t)w + (size_t)x];
    *px = wd_add_rgb565_w32(*px, col, w32);
}

static void wd_draw_magic_star_in_stripe(uint16_t *dst_stripe, int32_t w, int32_t y0, int32_t y1,
                                         const wd_magic_star_t *st) {
    if (y1 < st->y0 || y0 > st->y1) return;
    int32_t r = (int32_t)st->radius;
    int32_t r2 = r * r;
    int32_t ry0 = (st->y - r < y0) ? y0 : (st->y - r);
    int32_t ry1 = (st->y + r > y1) ? y1 : (st->y + r);

    /* 1. 柔和中心星核光晕 */
    int32_t core_r = (r > 3) ? (r / 2 + 1) : r;
    int32_t core_r2 = core_r * core_r;
    for (int32_t sy = ry0; sy <= ry1; ++sy) {
        int32_t dy = sy - st->y;
        int32_t dy2 = dy * dy;
        if (dy2 > core_r2) continue;
        uint16_t *row = dst_stripe + (size_t)(sy - y0) * (size_t)w;
        int32_t x_lo = (st->x - core_r < 0) ? 0 : (st->x - core_r);
        int32_t x_hi = (st->x + core_r >= w) ? (w - 1) : (st->x + core_r);
        for (int32_t sx = x_lo; sx <= x_hi; ++sx) {
            int32_t dx = sx - st->x;
            int32_t d2 = dx * dx + dy2;
            if (d2 > core_r2) continue;
            uint32_t falloff = (uint32_t)((core_r2 - d2) * 32) / (uint32_t)(core_r2 > 0 ? core_r2 : 1);
            uint32_t w32 = (falloff * st->opa_w32) >> 5;
            uint16_t col = (d2 * 3 <= core_r2) ? st->col_core : st->col_glow;
            row[sx] = wd_add_rgb565_w32(row[sx], col, w32);
        }
    }

    /* 2. 四角锐利星芒光棘（十字或 45° 斜十字） */
    if (st->kind == 1u && r >= 4) {
        for (int32_t k = -r; k <= r; ++k) {
            int32_t ak = (k < 0) ? -k : k;
            uint32_t w32 = ((uint32_t)(r - ak + 1) * st->opa_w32) / (uint32_t)(r + 1);
            uint16_t col = (ak <= 2) ? st->col_core : st->col_glow;
            wd_draw_pixel_add(dst_stripe, w, y0, y1, st->x + k, st->y, col, w32, true);
            wd_draw_pixel_add(dst_stripe, w, y0, y1, st->x, st->y + k, col, w32, true);
        }
    } else if (st->kind == 2u && r >= 4) {
        int32_t dr = (r * 3) / 4;
        for (int32_t k = -dr; k <= dr; ++k) {
            int32_t ak = (k < 0) ? -k : k;
            uint32_t w32 = ((uint32_t)(dr - ak + 1) * st->opa_w32) / (uint32_t)(dr + 1);
            uint16_t col = (ak <= 2) ? st->col_core : st->col_glow;
            wd_draw_pixel_add(dst_stripe, w, y0, y1, st->x + k, st->y + k, col, w32, true);
            wd_draw_pixel_add(dst_stripe, w, y0, y1, st->x + k, st->y - k, col, w32, true);
        }
    }
    (void)r2;
}

static void wd_draw_circle_ring_in_stripe(uint16_t *dst_stripe, int32_t w, int32_t y0, int32_t y1,
                                          int32_t radius, int32_t half_thick,
                                          uint16_t col, uint8_t opa_w32,
                                          bool draw_track, uint16_t track_col, uint8_t track_opa_w32,
                                          bool use_arc_limit, uint16_t arc_end_deg) {
    if (radius <= 0 || (opa_w32 == 0u && (!draw_track || track_opa_w32 == 0u))) return;
    int32_t r_in = radius - half_thick;
    int32_t r_out = radius + half_thick;
    if (r_in < 1) r_in = 1;
    int32_t r_in2 = r_in * r_in;
    int32_t r_out2 = r_out * r_out;

    int32_t sy0 = WD_DISP_CY - r_out;
    int32_t sy1 = WD_DISP_CY + r_out;
    if (sy0 < y0) sy0 = y0;
    if (sy1 > y1) sy1 = y1;
    if (sy0 > sy1) return;

    /* 纯整数 2D 叉乘终点单位向量（零 atan2f / 零浮点，12 点方向顺时针计数） */
    const bool limit_arc = use_arc_limit && (arc_end_deg < 360u);
    const bool arc_le_180 = (arc_end_deg <= 180u);
    const int32_t end_x = limit_arc ? wd_sin_q8((int32_t)arc_end_deg) : 0;
    const int32_t end_y = limit_arc ? -wd_cos_q8((int32_t)arc_end_deg) : -256;

    for (int32_t sy = sy0; sy <= sy1; ++sy) {
        int32_t dy = sy - WD_DISP_CY;
        int32_t dy2 = dy * dy;
        if (dy2 > r_out2) continue;
        int32_t x_out = (int32_t)wd_isqrt((uint32_t)(r_out2 - dy2));
        int32_t x_in = (dy2 < r_in2) ? (int32_t)wd_isqrt((uint32_t)(r_in2 - dy2)) : 0;
        uint16_t *row = dst_stripe + (size_t)(sy - y0) * (size_t)w;

        /* 仅扫描左右两段细弧并单次同时完成轨道与前景，彻底避免重复扫描 */
        int32_t spans[2][2] = {
            {WD_DISP_CX - x_out, WD_DISP_CX - x_in},
            {WD_DISP_CX + x_in, WD_DISP_CX + x_out},
        };
        for (int s = 0; s < 2; ++s) {
            int32_t sx0 = spans[s][0];
            int32_t sx1 = spans[s][1];
            if (sx0 < 0) sx0 = 0;
            if (sx1 >= w) sx1 = w - 1;
            for (int32_t sx = sx0; sx <= sx1; ++sx) {
                int32_t dx = sx - WD_DISP_CX;
                int32_t d2 = dx * dx + dy2;
                if (d2 < r_in2 || d2 > r_out2) continue;
                bool in_fg = true;
                if (limit_arc) {
                    int32_t cross = dx * end_y - dy * end_x;
                    in_fg = arc_le_180 ? (dx >= 0 && cross >= 0) : (dx >= 0 || cross >= 0);
                }
                if (in_fg && opa_w32 > 0u) {
                    row[sx] = wd_add_rgb565_w32(row[sx], col, opa_w32);
                } else if (draw_track && track_opa_w32 > 0u) {
                    row[sx] = wd_add_rgb565_w32(row[sx], track_col, track_opa_w32);
                }
            }
        }
    }
}

void botbod_wardrobe_overlay_stripe(uint16_t *dst_stripe, int32_t w,
                                    int32_t y0, int32_t y1) {
    if (!dst_stripe || w <= 0 || y0 > y1) return;

    /* 1. 极简纯程序化氛围粒子层 */
    if (s_fctx.any_effect && s_fctx.particle_cnt > 0u) {
        for (uint8_t i = 0u; i < s_fctx.particle_cnt; ++i) {
            const wd_particle_t *p = &s_fctx.particles[i];
            if (y1 < p->y0 || y0 > p->y1 || p->opa_w32 == 0u) continue;
            bool chk = (p->inside == 0u);
            if (p->kind == BOTBOD_WD_FX_RAIN) {
                int32_t half = (int32_t)p->size;
                for (int32_t k = -half; k <= half; ++k) {
                    int32_t rx = p->x - (k >> 2);
                    int32_t ry = p->y + k;
                    uint32_t w32 = (k > 0) ? p->opa_w32 : (uint32_t)((p->opa_w32 * (half + k + 1)) / (half + 1));
                    uint16_t c = (k >= half - 1) ? p->color_hi : p->color_main;
                    wd_draw_pixel_add(dst_stripe, w, y0, y1, rx, ry, c, w32, chk);
                }
            } else if (p->kind == BOTBOD_WD_FX_SPARKLES) {
                wd_magic_star_t tmp;
                tmp.x = p->x;
                tmp.y = p->y;
                tmp.y0 = p->y0;
                tmp.y1 = p->y1;
                tmp.radius = p->size;
                tmp.kind = 1u;
                tmp.opa_w32 = p->opa_w32;
                tmp.col_core = p->color_hi;
                tmp.col_glow = p->color_main;
                wd_draw_magic_star_in_stripe(dst_stripe, w, y0, y1, &tmp);
            } else if (p->kind == BOTBOD_WD_FX_BUBBLES) {
                int32_t r = (int32_t)p->size;
                int32_t r2 = r * r;
                int32_t ri2 = (r - 2 > 0) ? (r - 2) * (r - 2) : 0;
                int32_t sy0 = (p->y - r < y0) ? y0 : (p->y - r);
                int32_t sy1 = (p->y + r > y1) ? y1 : (p->y + r);
                for (int32_t sy = sy0; sy <= sy1; ++sy) {
                    int32_t dy = sy - p->y;
                    uint16_t *row = dst_stripe + (size_t)(sy - y0) * (size_t)w;
                    int32_t x0 = (p->x - r < 0) ? 0 : (p->x - r);
                    int32_t x1 = (p->x + r >= w) ? (w - 1) : (p->x + r);
                    for (int32_t sx = x0; sx <= x1; ++sx) {
                        int32_t dx = sx - p->x;
                        int32_t d2 = dx * dx + dy * dy;
                        if (d2 > r2 || d2 < ri2) continue;
                        if (chk && !wd_in_circle(sx, sy)) continue;
                        uint16_t c = (dx < 0 && dy < 0) ? p->color_hi : p->color_main;
                        row[sx] = wd_add_rgb565_w32(row[sx], c, p->opa_w32);
                    }
                }
            } else {
                /* SNOW / SAKURA：柔和圆点/花瓣微粒 */
                int32_t r = (int32_t)p->size;
                int32_t r2 = r * r;
                int32_t sy0 = (p->y - r < y0) ? y0 : (p->y - r);
                int32_t sy1 = (p->y + r > y1) ? y1 : (p->y + r);
                for (int32_t sy = sy0; sy <= sy1; ++sy) {
                    int32_t dy = sy - p->y;
                    uint16_t *row = dst_stripe + (size_t)(sy - y0) * (size_t)w;
                    int32_t x0 = (p->x - r < 0) ? 0 : (p->x - r);
                    int32_t x1 = (p->x + r >= w) ? (w - 1) : (p->x + r);
                    for (int32_t sx = x0; sx <= x1; ++sx) {
                        int32_t dx = sx - p->x;
                        int32_t d2 = dx * dx + dy * dy;
                        if (d2 > r2) continue;
                        if (chk && !wd_in_circle(sx, sy)) continue;
                        uint32_t w32 = (uint32_t)((r2 - d2 + 1) * p->opa_w32) / (uint32_t)(r2 + 1);
                        row[sx] = wd_blend_rgb565_w32(row[sx], (d2 <= 1) ? p->color_hi : p->color_main, w32);
                    }
                }
            }
        }
    }

    /* 2. 60 FPS 纯内存「魔法星光/光带编织变身」层 */
    if (s_fctx.transform_active) {
        if (s_fctx.arc_opa_w32 > 0u) {
            /* 单次扫描合并绘制底层淡轨 + 金色星辉进度弧（零浮点极速路径） */
            wd_draw_circle_ring_in_stripe(dst_stripe, w, y0, y1, WD_MAGIC_RING_R, 2,
                                          wd_rgb565(255, 216, 108), s_fctx.arc_opa_w32,
                                          true, wd_rgb565(68, 86, 118), 7u,
                                          true, s_fctx.arc_end_deg);
        }
        if (s_fctx.ring_r > 0u && s_fctx.ring_opa_w32 > 0u) {
            wd_draw_circle_ring_in_stripe(dst_stripe, w, y0, y1, (int32_t)s_fctx.ring_r, 2,
                                          s_fctx.ring_col, s_fctx.ring_opa_w32,
                                          false, 0u, 0u, false, 360u);
        }
        for (uint8_t i = 0u; i < s_fctx.star_cnt; ++i) {
            wd_draw_magic_star_in_stripe(dst_stripe, w, y0, y1, &s_fctx.stars[i]);
        }
    }
}

uint32_t botbod_wardrobe_estimate_frame_us(void) {
    uint32_t us = 0u;
    if (s_fctx.any_effect) {
        us += 240u;
    }
    if (s_fctx.transform_active) {
        us += 520u;
    }
    return us;
}

/* ---------------------------------------------------------------------------
 * 串口调试命令处理（支持查询、氛围粒子、魔法变身演示与无线安装实测）
 * --------------------------------------------------------------------------- */

bool botbod_wardrobe_handle_serial_cmd(const char *line, char *reply_buf, size_t reply_cap) {
    if (!line || !reply_buf || reply_cap < 32u) return false;
    if (line[0] == '>') line++;
    if (strncmp(line, "wardrobe", 8) != 0 ||
        (line[8] != '\0' && line[8] != ' ' && line[8] != '\t')) {
        return false;
    }

    const char *p = line + 8;
    while (*p == ' ' || *p == '\t') ++p;

    if (*p == '\0') {
        char wd_json[256];
        botbod_wardrobe_format_json(wd_json, sizeof(wd_json));
        snprintf(reply_buf, reply_cap, "@wardrobe %s", wd_json);
        return true;
    }

    if (strncmp(p, "install ", 8) == 0) {
        /* 串口实测无线安装命令：>wardrobe install <outfit_id> <url> <size_bytes> <sha256> */
        botbod_outfit_install_req_t req;
        memset(&req, 0, sizeof(req));
        req.effect_override = -1;
        unsigned long sz = 0;
        int n = sscanf(p + 8, "%47s %383s %lu %64s",
                       req.outfit_id, req.url, &sz, req.sha256_hex);
        req.size_bytes = (uint32_t)sz;
        wd_copy_str(req.outfit_name, sizeof(req.outfit_name), req.outfit_id);
        char err[96] = "";
        if (n != 4 || !botbod_wardrobe_start_install(&req, err, sizeof(err))) {
            snprintf(reply_buf, reply_cap, "@wardrobe {\"ok\":false,\"error\":\"%s\"}",
                     err[0] ? err : "install 参数格式应为: install <id> <url> <size> <sha256>");
            return true;
        }
        snprintf(reply_buf, reply_cap,
                 "@wardrobe {\"ok\":true,\"status\":\"installing\",\"outfit_id\":\"%s\"}",
                 req.outfit_id);
        return true;
    }

    if (strcmp(p, "transform_demo") == 0) {
        botbod_wardrobe_transform_begin("演示变身", wd_now_ms());
        botbod_wardrobe_transform_set_progress(62u, wd_now_ms());
        snprintf(reply_buf, reply_cap, "@wardrobe {\"ok\":true,\"transform\":\"weaving\"}");
        return true;
    }
    if (strcmp(p, "transform_burst") == 0) {
        botbod_wardrobe_transform_trigger_burst(wd_now_ms());
        snprintf(reply_buf, reply_cap, "@wardrobe {\"ok\":true,\"transform\":\"burst\"}");
        return true;
    }
    if (strcmp(p, "transform_stop") == 0) {
        botbod_wardrobe_transform_reset();
        snprintf(reply_buf, reply_cap, "@wardrobe {\"ok\":true,\"transform\":\"idle\"}");
        return true;
    }

    /* 轻量键值解析：effect=<slug> / clear / auto=0|1 / persist=0|1 / instant=0|1 */
    char buf[256];
    wd_copy_str(buf, sizeof(buf), p);
    bool persist = false;
    bool animate = true;
    bool clear_all = false;
    const char *fx_val = NULL;
    int auto_set = -1;

    char *cursor = buf;
    while (*cursor != '\0') {
        while (*cursor == ' ' || *cursor == '\t') {
            cursor++;
        }
        if (*cursor == '\0') {
            break;
        }
        char *tok = cursor;
        while (*cursor != '\0' && *cursor != ' ' && *cursor != '\t') {
            cursor++;
        }
        if (*cursor != '\0') {
            *cursor++ = '\0';
        }
        if (wd_str_ieq(tok, "clear")) {
            clear_all = true;
        } else if (strncmp(tok, "effect=", 7) == 0) {
            fx_val = tok + 7;
        } else if (strncmp(tok, "auto=", 5) == 0) {
            auto_set = (strcmp(tok + 5, "1") == 0 || wd_str_ieq(tok + 5, "true")) ? 1 : 0;
        } else if (strncmp(tok, "persist=", 8) == 0) {
            persist = (strcmp(tok + 8, "1") == 0 || wd_str_ieq(tok + 8, "true"));
        } else if (strncmp(tok, "instant=", 8) == 0) {
            animate = !(strcmp(tok + 8, "1") == 0 || wd_str_ieq(tok + 8, "true"));
        } else {
            snprintf(reply_buf, reply_cap, "@wardrobe {\"ok\":false,\"error\":\"unknown_token\"}");
            return true;
        }
    }

    if (auto_set >= 0) {
        botbod_wardrobe_set_auto_enabled(auto_set != 0, persist);
    }
    if (clear_all || fx_val != NULL) {
        if (!botbod_wardrobe_apply_effect_str(fx_val, clear_all, persist, animate)) {
            snprintf(reply_buf, reply_cap, "@wardrobe {\"ok\":false,\"error\":\"invalid_effect\"}");
            return true;
        }
    }

    char wd_json[256];
    botbod_wardrobe_format_json(wd_json, sizeof(wd_json));
    snprintf(reply_buf, reply_cap, "@wardrobe {\"ok\":true,\"wardrobe\":%s}", wd_json);
    return true;
}
