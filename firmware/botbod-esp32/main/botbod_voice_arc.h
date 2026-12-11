/*
 * Copyright (c) BotBod Contributors
 * 微雪 1.75C 466x466 圆屏右上角贴弧主题色声波双胶囊渲染器（Muse Charm 设计语言）
 * - 高饱和近实心主题色短粗弯胶囊 + 等宽独立大圆标，外推贴近圆弧边缘避免压盖角色主体
 * - 8 根紧凑纯白圆头短柱，低电平/静默时自然收敛为 8 颗精致圆点阵；支持聆听/回复/静音斜杠麦克风三态
 * - 零字体依赖、纯 C11 亚像素 SDF 抗锯齿绘制，叉积扇区判定 + 256 级查表混色 + 紧凑跨度表
 * - 支持运行时随 6 色主题实时重建 256 级混色查表与静态底图
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include <math.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#ifdef __cplusplus
extern "C" {
#endif

/* 局部 ARGB8888 缓冲锚定在 466x466 圆屏右上贴边区域（x=296..457, y=26..217，仅 124 KB） */
#define BOTBOD_VOICE_ARC_X       296
#define BOTBOD_VOICE_ARC_Y       26
#define BOTBOD_VOICE_ARC_W       162
#define BOTBOD_VOICE_ARC_H       192
#define BOTBOD_VOICE_ARC_BARS    8

/* 语音弧形指示模式 */
#define BOTBOD_VOICE_ARC_MODE_NONE   0u
#define BOTBOD_VOICE_ARC_MODE_LISTEN 1u /* 持续监听：主题色弯胶囊（声波/静默点阵）+ 纯白麦克风圆标 */
#define BOTBOD_VOICE_ARC_MODE_SPEAK  2u /* 语音回复：主题色弯胶囊（声波）+ 纯白小喇叭圆标 */
#define BOTBOD_VOICE_ARC_MODE_MUTED  3u /* 静音/免打扰提示：圆点阵弯胶囊 + 带斜杠静音麦克风圆标 */

/* 静态几何参数（相对 466x466 圆屏圆心 (233, 233)，轨道外推至 204.5 px 避免压盖精灵） */
#define BOTBOD_VA_SCREEN_CX      233.0f
#define BOTBOD_VA_SCREEN_CY      233.0f
#define BOTBOD_VA_ORBIT_R        204.5f
#define BOTBOD_VA_CAP_HALF_W     20.0f
#define BOTBOD_VA_DOT_R          20.0f
#define BOTBOD_VA_DEG2RAD        0.017453292519943295f

/* 短粗饱满弯曲胶囊起止角与等宽大圆标中心角（屏幕坐标：0 度朝右，-90 度朝上） */
#define BOTBOD_VA_ARC_A0_RAD     (-60.0f * BOTBOD_VA_DEG2RAD)
#define BOTBOD_VA_ARC_A1_RAD     (-28.0f * BOTBOD_VA_DEG2RAD)
#define BOTBOD_VA_DOT_ANG_RAD    (-13.5f * BOTBOD_VA_DEG2RAD)

/* 8 根径向声波短柱 / 静默圆点阵角度排布（-55.5 度到 -32.5 度，紧凑均匀分布） */
#define BOTBOD_VA_BAR_A0_RAD     (-55.5f * BOTBOD_VA_DEG2RAD)
#define BOTBOD_VA_BAR_STEP_RAD   (3.2857143f * BOTBOD_VA_DEG2RAD)

/* 高饱和实心主题色主体透明度（内部纯实零底透且命中硬件直写快路径，外缘 1.5 px 保留亚像素平滑抗锯齿） */
#define BOTBOD_VA_PILL_A         255u

static inline float botbod_va_clampf(float v, float lo, float hi) {
    return (v < lo) ? lo : ((v > hi) ? hi : v);
}

static inline uint32_t botbod_va_pack_argb(uint8_t a, uint8_t r, uint8_t g, uint8_t b) {
    return ((uint32_t)a << 24) | ((uint32_t)r << 16) | ((uint32_t)g << 8) | (uint32_t)b;
}

/* 对极亮主题色做微幅饱和沉稳调校，确保内部纯白声波柱/圆点阵与图标在全 6 色主题下高对比锐利 */
static inline void botbod_va_theme_rgb(uint32_t theme_hex, uint8_t *out_r, uint8_t *out_g, uint8_t *out_b) {
    uint32_t r = (theme_hex >> 16) & 0xFFu;
    uint32_t g = (theme_hex >> 8) & 0xFFu;
    uint32_t b = theme_hex & 0xFFu;
    /* 亮度过高（如琥珀金/薄荷绿/雾银灰）时柔和压低 ~14% 明度，使纯白图形更加醒目通透 */
    uint32_t luma = (r * 77u + g * 150u + b * 29u) >> 8;
    if (luma > 168u) {
        r = (r * 218u) >> 8;
        g = (g * 214u) >> 8;
        b = (b * 218u) >> 8;
    }
    if (out_r) *out_r = (uint8_t)r;
    if (out_g) *out_g = (uint8_t)g;
    if (out_b) *out_b = (uint8_t)b;
}

static inline float botbod_va_sd_segment(float px, float py,
                                         float ax, float ay,
                                         float bx, float by) {
    float pax = px - ax;
    float pay = py - ay;
    float bax = bx - ax;
    float bay = by - ay;
    float denom = bax * bax + bay * bay;
    float h = (denom > 1e-6f) ? botbod_va_clampf((pax * bax + pay * bay) / denom, 0.0f, 1.0f) : 0.0f;
    float dx = pax - bax * h;
    float dy = pay - bay * h;
    return sqrtf(dx * dx + dy * dy);
}

/* 标准 Porter-Duff Source-Over 纯白叠色（用于静态底图预渲染与查表初始化） */
static inline uint32_t botbod_va_over_white_exact(uint32_t dst_argb, uint32_t sa) {
    if (sa == 0u) {
        return dst_argb;
    }
    const uint32_t sr = 255u, sg = 255u, sb = 255u;
    if (sa >= 255u) {
        return botbod_va_pack_argb(255u, (uint8_t)sr, (uint8_t)sg, (uint8_t)sb);
    }
    uint32_t da = (dst_argb >> 24) & 0xFFu;
    if (da == 0u) {
        return botbod_va_pack_argb((uint8_t)sa, (uint8_t)sr, (uint8_t)sg, (uint8_t)sb);
    }
    uint32_t dr = (dst_argb >> 16) & 0xFFu;
    uint32_t dg = (dst_argb >> 8) & 0xFFu;
    uint32_t db = dst_argb & 0xFFu;
    uint32_t inv_sa = 255u - sa;
    uint32_t out_a = sa + ((da * inv_sa + 127u) / 255u);
    if (out_a == 0u) {
        return 0u;
    }
    uint32_t out_r = (sr * sa + ((dr * da * inv_sa + 127u) / 255u) + (out_a >> 1)) / out_a;
    uint32_t out_g = (sg * sa + ((dg * da * inv_sa + 127u) / 255u) + (out_a >> 1)) / out_a;
    uint32_t out_b = (sb * sa + ((db * da * inv_sa + 127u) / 255u) + (out_a >> 1)) / out_a;
    if (out_r > 255u) out_r = 255u;
    if (out_g > 255u) out_g = 255u;
    if (out_b > 255u) out_b = 255u;
    if (out_a > 255u) out_a = 255u;
    return botbod_va_pack_argb((uint8_t)out_a, (uint8_t)out_r, (uint8_t)out_g, (uint8_t)out_b);
}

static inline uint32_t botbod_va_over_white(uint32_t dst_argb, float cov) {
    if (cov <= 0.002f) {
        return dst_argb;
    }
    uint32_t sa = (uint32_t)(botbod_va_clampf(cov, 0.0f, 1.0f) * 255.0f + 0.5f);
    return botbod_va_over_white_exact(dst_argb, sa);
}

/* 声波条静态几何与动态主题 256 级叠白查表（仅占 ~1.2 KB 内部 RAM） */
typedef struct {
    bool geom_inited;
    uint32_t cached_theme_hex;
    uint8_t pill_r;
    uint8_t pill_g;
    uint8_t pill_b;
    uint32_t pill_argb;
    uint32_t pill_white_lut[256];
    float bar_cx[BOTBOD_VOICE_ARC_BARS];
    float bar_cy[BOTBOD_VOICE_ARC_BARS];
    float bar_ux[BOTBOD_VOICE_ARC_BARS];
    float bar_uy[BOTBOD_VOICE_ARC_BARS];
    int16_t box_x0[BOTBOD_VOICE_ARC_BARS];
    int16_t box_y0[BOTBOD_VOICE_ARC_BARS];
    int16_t box_x1[BOTBOD_VOICE_ARC_BARS];
    int16_t box_y1[BOTBOD_VOICE_ARC_BARS];
} botbod_va_lut_t;

static inline const botbod_va_lut_t *botbod_va_get_lut(uint32_t theme_hex) {
    static botbod_va_lut_t s_lut;
    if (!s_lut.geom_inited) {
        const float max_hl = 10.6f; /* 最大径向半长 2.3 + 7.8 + 余量 */
        const float bar_ht = 2.35f;
        for (int i = 0; i < BOTBOD_VOICE_ARC_BARS; ++i) {
            float ang = BOTBOD_VA_BAR_A0_RAD + (float)i * BOTBOD_VA_BAR_STEP_RAD;
            float ca = cosf(ang);
            float sa = sinf(ang);
            s_lut.bar_ux[i] = ca;
            s_lut.bar_uy[i] = sa;
            float cx = BOTBOD_VA_SCREEN_CX + BOTBOD_VA_ORBIT_R * ca;
            float cy = BOTBOD_VA_SCREEN_CY + BOTBOD_VA_ORBIT_R * sa;
            s_lut.bar_cx[i] = cx;
            s_lut.bar_cy[i] = cy;

            float hx = fabsf(ca) * max_hl + fabsf(sa) * bar_ht + 2.0f;
            float hy = fabsf(sa) * max_hl + fabsf(ca) * bar_ht + 2.0f;
            int x0 = (int)floorf(cx - hx) - BOTBOD_VOICE_ARC_X;
            int y0 = (int)floorf(cy - hy) - BOTBOD_VOICE_ARC_Y;
            int x1 = (int)ceilf(cx + hx) - BOTBOD_VOICE_ARC_X;
            int y1 = (int)ceilf(cy + hy) - BOTBOD_VOICE_ARC_Y;
            if (x0 < 0) x0 = 0;
            if (y0 < 0) y0 = 0;
            if (x1 >= BOTBOD_VOICE_ARC_W) x1 = BOTBOD_VOICE_ARC_W - 1;
            if (y1 >= BOTBOD_VOICE_ARC_H) y1 = BOTBOD_VOICE_ARC_H - 1;
            s_lut.box_x0[i] = (int16_t)x0;
            s_lut.box_y0[i] = (int16_t)y0;
            s_lut.box_x1[i] = (int16_t)x1;
            s_lut.box_y1[i] = (int16_t)y1;
        }
        s_lut.cached_theme_hex = 0xFFFFFFFFu;
        s_lut.geom_inited = true;
    }
    if (s_lut.cached_theme_hex != theme_hex) {
        s_lut.cached_theme_hex = theme_hex;
        botbod_va_theme_rgb(theme_hex, &s_lut.pill_r, &s_lut.pill_g, &s_lut.pill_b);
        s_lut.pill_argb = botbod_va_pack_argb(BOTBOD_VA_PILL_A, s_lut.pill_r,
                                              s_lut.pill_g, s_lut.pill_b);
        for (uint32_t sa = 0u; sa < 256u; ++sa) {
            s_lut.pill_white_lut[sa] = botbod_va_over_white_exact(s_lut.pill_argb, sa);
        }
    }
    return &s_lut;
}

/* 极简纯白抗锯齿麦克风图标 SDF（相对等宽大圆标中心 (lx, ly)） */
static inline float botbod_va_sd_mic_icon(float lx, float ly) {
    float d_head = botbod_va_sd_segment(lx, ly, 0.0f, -6.4f, 0.0f, -0.8f) - 3.35f;
    float uy = ly + 0.8f;
    float d_arc = 1e6f;
    if (uy >= 0.0f) {
        d_arc = fabsf(sqrtf(lx * lx + uy * uy) - 6.0f) - 1.1f;
    } else {
        float d_ear_l = botbod_va_sd_segment(lx, ly, -6.0f, -0.8f, -6.0f, -1.8f) - 1.1f;
        float d_ear_r = botbod_va_sd_segment(lx, ly, 6.0f, -0.8f, 6.0f, -1.8f) - 1.1f;
        d_arc = (d_ear_l < d_ear_r) ? d_ear_l : d_ear_r;
    }
    float d_stem = botbod_va_sd_segment(lx, ly, 0.0f, 5.2f, 0.0f, 9.0f) - 1.1f;
    float d_base = botbod_va_sd_segment(lx, ly, -3.7f, 9.0f, 3.7f, 9.0f) - 1.1f;

    float d = d_head;
    if (d_arc < d) d = d_arc;
    if (d_stem < d) d = d_stem;
    if (d_base < d) d = d_base;
    return d;
}

/* 静音斜杠麦克风图标 SDF（先在麦克风上切出清晰隔断缝，再叠绘斜杠，100% 复刻官方静音标） */
static inline float botbod_va_sd_mic_muted_icon(float lx, float ly) {
    float d_mic = botbod_va_sd_mic_icon(lx, ly);
    float d_slash = botbod_va_sd_segment(lx, ly, -7.8f, -7.8f, 7.8f, 7.8f) - 1.2f;
    /* 在斜杠上方平行偏移留出细微隔断缝，使斜杠穿过咪头时极具层次感 */
    float d_cut = botbod_va_sd_segment(lx, ly, -8.2f, -6.1f, 7.2f, 9.3f) - 1.55f;
    float d_mic_cut = (d_mic > -d_cut) ? d_mic : -d_cut;
    return (d_slash < d_mic_cut) ? d_slash : d_mic_cut;
}

/* 极简纯白抗锯齿小喇叭图标 SDF（零 atan2f，相对大圆标中心 (lx, ly)） */
static inline float botbod_va_sd_speaker_icon(float lx, float ly) {
    float d = 1e6f;
    float bx = fabsf(lx + 6.4f) - 1.5f;
    float by = fabsf(ly) - 2.3f;
    float ox = (bx > 0.0f) ? bx : 0.0f;
    float oy = (by > 0.0f) ? by : 0.0f;
    float d_box = sqrtf(ox * ox + oy * oy) +
                  ((bx > by) ? (bx < 0.0f ? bx : 0.0f) : (by < 0.0f ? by : 0.0f)) - 0.85f;
    if (d_box < d) d = d_box;

    if (lx >= -5.6f && lx <= 1.8f && fabsf(ly) <= 8.0f) {
        float t = botbod_va_clampf((lx + 4.8f) / 5.4f, 0.0f, 1.0f);
        float half_h = 2.7f + t * 3.9f;
        float dx_l = -4.8f - lx;
        float dx_r = lx - 0.6f;
        float dy_edge = (fabsf(ly) - half_h) * 0.82f;
        float d_cone = dx_l;
        if (dx_r > d_cone) d_cone = dx_r;
        if (dy_edge > d_cone) d_cone = dy_edge;
        d_cone -= 0.78f;
        if (d_cone < d) d = d_cone;
    }

    float wx = lx - 0.8f;
    float wy = ly;
    float abs_wy = fabsf(wy);
    const float cos44 = 0.71933980f;
    const float sin44 = 0.69465837f;
    const float tan44 = 0.96568877f;
    const bool in_sector = (wx > 0.0f && abs_wy <= wx * tan44);
    float wr = in_sector ? sqrtf(wx * wx + wy * wy) : 0.0f;
    const float radii[2] = {4.9f, 8.4f};
    for (int i = 0; i < 2; ++i) {
        float r0 = radii[i];
        float da;
        if (in_sector) {
            da = fabsf(wr - r0) - 1.05f;
        } else {
            float ex = r0 * cos44;
            float ey = (wy >= 0.0f) ? (r0 * sin44) : (-r0 * sin44);
            da = sqrtf((wx - ex) * (wx - ex) + (wy - ey) * (wy - ey)) - 1.05f;
        }
        if (da < d) d = da;
    }
    return d;
}

static inline float botbod_va_sd_mode_icon(uint8_t mode, float lx, float ly) {
    if (mode == BOTBOD_VOICE_ARC_MODE_SPEAK) {
        return botbod_va_sd_speaker_icon(lx, ly);
    }
    if (mode == BOTBOD_VOICE_ARC_MODE_MUTED) {
        return botbod_va_sd_mic_muted_icon(lx, ly);
    }
    return botbod_va_sd_mic_icon(lx, ly);
}

/* 一次性预渲染静态底图：高饱和主题色弯曲短粗胶囊 + 等宽独立大圆标 + 纯白矢量图标，
 * 并同步产出 192 行紧凑非透明跨度表（row_x0/row_x1）供硬件直出跳过透明像素 */
static inline void botbod_voice_arc_render_base(uint32_t *base_argb, uint8_t mode,
                                                uint32_t theme_hex,
                                                uint8_t *row_x0, uint8_t *row_x1) {
    if (!base_argb) {
        return;
    }
    const botbod_va_lut_t *lut = botbod_va_get_lut(theme_hex);
    memset(base_argb, 0, (size_t)BOTBOD_VOICE_ARC_W * (size_t)BOTBOD_VOICE_ARC_H * sizeof(uint32_t));
    if (row_x0 && row_x1) {
        for (int y = 0; y < BOTBOD_VOICE_ARC_H; ++y) {
            row_x0[y] = (uint8_t)BOTBOD_VOICE_ARC_W;
            row_x1[y] = 0u;
        }
    }

    const float c0 = cosf(BOTBOD_VA_ARC_A0_RAD);
    const float s0 = sinf(BOTBOD_VA_ARC_A0_RAD);
    const float c1 = cosf(BOTBOD_VA_ARC_A1_RAD);
    const float s1 = sinf(BOTBOD_VA_ARC_A1_RAD);
    const float end0_x = BOTBOD_VA_SCREEN_CX + BOTBOD_VA_ORBIT_R * c0;
    const float end0_y = BOTBOD_VA_SCREEN_CY + BOTBOD_VA_ORBIT_R * s0;
    const float end1_x = BOTBOD_VA_SCREEN_CX + BOTBOD_VA_ORBIT_R * c1;
    const float end1_y = BOTBOD_VA_SCREEN_CY + BOTBOD_VA_ORBIT_R * s1;
    const float dot_cx = BOTBOD_VA_SCREEN_CX + BOTBOD_VA_ORBIT_R * cosf(BOTBOD_VA_DOT_ANG_RAD);
    const float dot_cy = BOTBOD_VA_SCREEN_CY + BOTBOD_VA_ORBIT_R * sinf(BOTBOD_VA_DOT_ANG_RAD);

    const float pill_alpha = (float)BOTBOD_VA_PILL_A;
    const uint8_t pr = lut->pill_r;
    const uint8_t pg = lut->pill_g;
    const uint8_t pb = lut->pill_b;
    const float r_min = BOTBOD_VA_ORBIT_R - BOTBOD_VA_CAP_HALF_W - 1.5f;
    const float r_max = BOTBOD_VA_ORBIT_R + BOTBOD_VA_CAP_HALF_W + 1.5f;
    const float r_min_sq = r_min * r_min;
    const float r_max_sq = r_max * r_max;
    const float cap_max_sq = (BOTBOD_VA_CAP_HALF_W + 1.5f) * (BOTBOD_VA_CAP_HALF_W + 1.5f);

    /* 1. 绘制短粗饱满弯曲胶囊 */
    int arc_y0 = 0;
    int arc_y1 = (int)ceilf(end1_y + BOTBOD_VA_CAP_HALF_W + 2.0f) - BOTBOD_VOICE_ARC_Y;
    if (arc_y1 >= BOTBOD_VOICE_ARC_H) arc_y1 = BOTBOD_VOICE_ARC_H - 1;
    for (int y = arc_y0; y <= arc_y1; ++y) {
        float py = (float)(BOTBOD_VOICE_ARC_Y + y) + 0.5f;
        float dy = py - BOTBOD_VA_SCREEN_CY;
        float dy2 = dy * dy;
        float e0y = py - end0_y;
        float e1y = py - end1_y;
        float e0y2 = e0y * e0y;
        float e1y2 = e1y * e1y;
        uint32_t *row = base_argb + (size_t)y * (size_t)BOTBOD_VOICE_ARC_W;

        for (int x = 0; x < BOTBOD_VOICE_ARC_W; ++x) {
            float px = (float)(BOTBOD_VOICE_ARC_X + x) + 0.5f;
            float dx = px - BOTBOD_VA_SCREEN_CX;
            float r2 = dx * dx + dy2;
            if (r2 < r_min_sq || r2 > r_max_sq) {
                continue;
            }
            float d_arc;
            if ((c0 * dy - s0 * dx) >= 0.0f && (c1 * dy - s1 * dx) <= 0.0f) {
                d_arc = fabsf(sqrtf(r2) - BOTBOD_VA_ORBIT_R) - BOTBOD_VA_CAP_HALF_W;
            } else {
                float e0x = px - end0_x;
                float e1x = px - end1_x;
                float d0_sq = e0x * e0x + e0y2;
                float d1_sq = e1x * e1x + e1y2;
                float min_sq = (d0_sq < d1_sq) ? d0_sq : d1_sq;
                if (min_sq > cap_max_sq) {
                    continue;
                }
                d_arc = sqrtf(min_sq) - BOTBOD_VA_CAP_HALF_W;
            }
            if (d_arc >= 0.65f) {
                continue;
            }
            float cov_bg = botbod_va_clampf((0.65f - d_arc) / 1.3f, 0.0f, 1.0f);
            uint8_t a_bg = (uint8_t)(cov_bg * pill_alpha + 0.5f);
            if (a_bg == 0u) {
                continue;
            }
            row[x] = botbod_va_pack_argb(a_bg, pr, pg, pb);
            if (row_x0 && row_x1) {
                if ((uint8_t)x < row_x0[y]) row_x0[y] = (uint8_t)x;
                if ((uint8_t)(x + 1) > row_x1[y]) row_x1[y] = (uint8_t)(x + 1);
            }
        }
    }

    /* 2. 绘制右下等宽独立大圆标 + 纯白矢量图标 */
    int dot_x0 = (int)floorf(dot_cx - BOTBOD_VA_DOT_R - 2.0f) - BOTBOD_VOICE_ARC_X;
    int dot_y0 = (int)floorf(dot_cy - BOTBOD_VA_DOT_R - 2.0f) - BOTBOD_VOICE_ARC_Y;
    int dot_x1 = (int)ceilf(dot_cx + BOTBOD_VA_DOT_R + 2.0f) - BOTBOD_VOICE_ARC_X;
    int dot_y1 = (int)ceilf(dot_cy + BOTBOD_VA_DOT_R + 2.0f) - BOTBOD_VOICE_ARC_Y;
    if (dot_x0 < 0) dot_x0 = 0;
    if (dot_y0 < 0) dot_y0 = 0;
    if (dot_x1 >= BOTBOD_VOICE_ARC_W) dot_x1 = BOTBOD_VOICE_ARC_W - 1;
    if (dot_y1 >= BOTBOD_VOICE_ARC_H) dot_y1 = BOTBOD_VOICE_ARC_H - 1;
    const float dot_max_sq = (BOTBOD_VA_DOT_R + 1.5f) * (BOTBOD_VA_DOT_R + 1.5f);

    for (int y = dot_y0; y <= dot_y1; ++y) {
        float py = (float)(BOTBOD_VOICE_ARC_Y + y) + 0.5f;
        float ly = py - dot_cy;
        float ly2 = ly * ly;
        uint32_t *row = base_argb + (size_t)y * (size_t)BOTBOD_VOICE_ARC_W;

        for (int x = dot_x0; x <= dot_x1; ++x) {
            float px = (float)(BOTBOD_VOICE_ARC_X + x) + 0.5f;
            float lx = px - dot_cx;
            float d2 = lx * lx + ly2;
            if (d2 > dot_max_sq) {
                continue;
            }
            float d_dot = sqrtf(d2) - BOTBOD_VA_DOT_R;
            if (d_dot >= 0.65f) {
                continue;
            }
            float cov_bg = botbod_va_clampf((0.65f - d_dot) / 1.3f, 0.0f, 1.0f);
            uint8_t a_bg = (uint8_t)(cov_bg * pill_alpha + 0.5f);
            if (a_bg == 0u) {
                continue;
            }
            uint32_t col = botbod_va_pack_argb(a_bg, pr, pg, pb);
            if (fabsf(lx) <= 12.0f && fabsf(ly) <= 12.0f) {
                float d_icon = botbod_va_sd_mode_icon(mode, lx, ly);
                if (d_icon < 0.6f) {
                    float cov_icon = botbod_va_clampf((0.6f - d_icon) / 1.2f, 0.0f, 1.0f);
                    col = botbod_va_over_white(col, cov_icon);
                }
            }
            row[x] = col;
            if (row_x0 && row_x1) {
                if ((uint8_t)x < row_x0[y]) row_x0[y] = (uint8_t)x;
                if ((uint8_t)(x + 1) > row_x1[y]) row_x1[y] = (uint8_t)(x + 1);
            }
        }
    }
}

/* 仅重绘右下等宽独立大圆标内的纯白图标（聆听/回复/静音三态瞬切，< 0.2 ms） */
static inline void botbod_voice_arc_update_dot_icon(uint32_t *base_argb, uint32_t *out_argb,
                                                    uint8_t mode, uint32_t theme_hex) {
    if (!base_argb || !out_argb) {
        return;
    }
    const botbod_va_lut_t *lut = botbod_va_get_lut(theme_hex);
    const float dot_cx = BOTBOD_VA_SCREEN_CX + BOTBOD_VA_ORBIT_R * cosf(BOTBOD_VA_DOT_ANG_RAD);
    const float dot_cy = BOTBOD_VA_SCREEN_CY + BOTBOD_VA_ORBIT_R * sinf(BOTBOD_VA_DOT_ANG_RAD);
    const float pill_alpha = (float)BOTBOD_VA_PILL_A;
    const uint8_t pr = lut->pill_r;
    const uint8_t pg = lut->pill_g;
    const uint8_t pb = lut->pill_b;
    int dot_x0 = (int)floorf(dot_cx - BOTBOD_VA_DOT_R - 2.0f) - BOTBOD_VOICE_ARC_X;
    int dot_y0 = (int)floorf(dot_cy - BOTBOD_VA_DOT_R - 2.0f) - BOTBOD_VOICE_ARC_Y;
    int dot_x1 = (int)ceilf(dot_cx + BOTBOD_VA_DOT_R + 2.0f) - BOTBOD_VOICE_ARC_X;
    int dot_y1 = (int)ceilf(dot_cy + BOTBOD_VA_DOT_R + 2.0f) - BOTBOD_VOICE_ARC_Y;
    if (dot_x0 < 0) dot_x0 = 0;
    if (dot_y0 < 0) dot_y0 = 0;
    if (dot_x1 >= BOTBOD_VOICE_ARC_W) dot_x1 = BOTBOD_VOICE_ARC_W - 1;
    if (dot_y1 >= BOTBOD_VOICE_ARC_H) dot_y1 = BOTBOD_VOICE_ARC_H - 1;
    const float dot_max_sq = (BOTBOD_VA_DOT_R + 1.5f) * (BOTBOD_VA_DOT_R + 1.5f);

    for (int y = dot_y0; y <= dot_y1; ++y) {
        float py = (float)(BOTBOD_VOICE_ARC_Y + y) + 0.5f;
        float ly = py - dot_cy;
        float ly2 = ly * ly;
        uint32_t *brow = base_argb + (size_t)y * (size_t)BOTBOD_VOICE_ARC_W;
        uint32_t *orow = out_argb + (size_t)y * (size_t)BOTBOD_VOICE_ARC_W;
        for (int x = dot_x0; x <= dot_x1; ++x) {
            float px = (float)(BOTBOD_VOICE_ARC_X + x) + 0.5f;
            float lx = px - dot_cx;
            float d2 = lx * lx + ly2;
            if (d2 > dot_max_sq) {
                continue;
            }
            float d_dot = sqrtf(d2) - BOTBOD_VA_DOT_R;
            if (d_dot >= 0.65f) {
                continue;
            }
            float cov_bg = botbod_va_clampf((0.65f - d_dot) / 1.3f, 0.0f, 1.0f);
            uint8_t a_bg = (uint8_t)(cov_bg * pill_alpha + 0.5f);
            if (a_bg == 0u) {
                continue;
            }
            uint32_t col = botbod_va_pack_argb(a_bg, pr, pg, pb);
            if (fabsf(lx) <= 12.0f && fabsf(ly) <= 12.0f) {
                float d_icon = botbod_va_sd_mode_icon(mode, lx, ly);
                if (d_icon < 0.6f) {
                    float cov_icon = botbod_va_clampf((0.6f - d_icon) / 1.2f, 0.0f, 1.0f);
                    col = botbod_va_over_white(col, cov_icon);
                }
            }
            brow[x] = col;
            orow[x] = col;
        }
    }
}

/* 60 FPS 动态局部刷新：8 根紧凑短柱，当 bar_norm[i] <= 0.08 时自然收敛为 8 颗精致纯白圆点阵 */
static inline void botbod_voice_arc_render_bars(const uint32_t *base_argb,
                                                uint32_t *out_argb,
                                                const float bar_norm[BOTBOD_VOICE_ARC_BARS],
                                                uint32_t theme_hex) {
    if (!base_argb || !out_argb || !bar_norm) {
        return;
    }
    const botbod_va_lut_t *lut = botbod_va_get_lut(theme_hex);
    const float bar_ht = 2.35f; /* 全宽 4.7 px，静默时呈直径 4.7 px 饱满圆点 */
    const float bar_outer = bar_ht + 0.65f;
    const uint32_t pill_argb = lut->pill_argb;

    /* 第一遍：还原各声波柱紧致小框底色 */
    for (int i = 0; i < BOTBOD_VOICE_ARC_BARS; ++i) {
        int x0 = lut->box_x0[i];
        int y0 = lut->box_y0[i];
        int x1 = lut->box_x1[i];
        int y1 = lut->box_y1[i];
        size_t copy_bytes = (size_t)(x1 - x0 + 1) * sizeof(uint32_t);
        for (int y = y0; y <= y1; ++y) {
            size_t off = (size_t)y * (size_t)BOTBOD_VOICE_ARC_W + (size_t)x0;
            memcpy(out_argb + off, base_argb + off, copy_bytes);
        }
    }

    /* 第二遍：按电平绘制紧致声波短柱（静默时 seg_hl == 0 自然呈现纯白圆点阵） */
    for (int i = 0; i < BOTBOD_VOICE_ARC_BARS; ++i) {
        float n = botbod_va_clampf(bar_norm[i], 0.0f, 1.0f);
        float seg_hl = (n <= 0.08f) ? 0.0f : ((n - 0.08f) / 0.92f) * 7.6f;
        float total_hl = bar_ht + seg_hl; /* 径向全高 4.7 px（圆点） .. 19.9 px（饱满短柱） */
        float dr_limit = total_hl + 0.65f;

        float cx = lut->bar_cx[i];
        float cy = lut->bar_cy[i];
        float ux = lut->bar_ux[i];
        float uy = lut->bar_uy[i];

        float hx = fabsf(ux) * dr_limit + fabsf(uy) * bar_outer + 0.6f;
        float hy = fabsf(uy) * dr_limit + fabsf(ux) * bar_outer + 0.6f;
        int x0 = (int)floorf(cx - hx) - BOTBOD_VOICE_ARC_X;
        int y0 = (int)floorf(cy - hy) - BOTBOD_VOICE_ARC_Y;
        int x1 = (int)ceilf(cx + hx) - BOTBOD_VOICE_ARC_X;
        int y1 = (int)ceilf(cy + hy) - BOTBOD_VOICE_ARC_Y;
        if (x0 < lut->box_x0[i]) x0 = lut->box_x0[i];
        if (y0 < lut->box_y0[i]) y0 = lut->box_y0[i];
        if (x1 > lut->box_x1[i]) x1 = lut->box_x1[i];
        if (y1 > lut->box_y1[i]) y1 = lut->box_y1[i];

        for (int y = y0; y <= y1; ++y) {
            float dy = ((float)(BOTBOD_VOICE_ARC_Y + y) + 0.5f) - cy;
            float base_dr = dy * uy;
            float base_dt = dy * ux;
            uint32_t *drow = out_argb + (size_t)y * (size_t)BOTBOD_VOICE_ARC_W;

            for (int x = x0; x <= x1; ++x) {
                float dx = ((float)(BOTBOD_VOICE_ARC_X + x) + 0.5f) - cx;
                float dt = fabsf(base_dt - dx * uy);
                if (dt >= bar_outer) {
                    continue;
                }
                float dr = fabsf(dx * ux + base_dr);
                if (dr >= dr_limit) {
                    continue;
                }
                float d;
                if (dr <= seg_hl) {
                    d = dt - bar_ht;
                } else {
                    float adr = dr - seg_hl;
                    d = sqrtf(adr * adr + dt * dt) - bar_ht;
                }
                if (d >= 0.6f) {
                    continue;
                }
                uint32_t bg = drow[x];
                if ((bg >> 24) == 0u) {
                    continue;
                }
                uint32_t sa;
                if (d <= -0.6f) {
                    sa = 255u;
                } else {
                    sa = (uint32_t)(((0.6f - d) * 212.5f) + 0.5f);
                    if (sa > 255u) sa = 255u;
                }
                if (bg == pill_argb) {
                    drow[x] = lut->pill_white_lut[sa];
                } else if (sa >= 255u) {
                    drow[x] = lut->pill_white_lut[255u];
                } else {
                    drow[x] = botbod_va_over_white_exact(bg, sa);
                }
            }
        }
    }
}

#ifdef __cplusplus
}
#endif
