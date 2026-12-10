/*
 * Copyright (c) BotBod Contributors
 * BotBod BBDV01 466P 电影级 3D 差分流解析与微秒级解码器实现
 * SPDX-License-Identifier: Apache-2.0
 */

#include "botbod_bbdv.h"
#include "botbod_bbhd_engine.h"

#include <stdlib.h>
#include <string.h>

#ifdef ESP_PLATFORM
#include "esp_attr.h"
#define BBDV_HOT_ATTR IRAM_ATTR
#else
#define BBDV_HOT_ATTR
#endif

static botbod_bbdv_yield_fn s_bbdv_yield_hook = NULL;
static botbod_bbdv_fence_fn s_bbdv_fence_hook = NULL;
static void *s_bbdv_fence_ctx = NULL;

void botbod_bbdv_set_yield_hook(botbod_bbdv_yield_fn fn) {
    s_bbdv_yield_hook = fn;
}

void botbod_bbdv_set_fence_hook(botbod_bbdv_fence_fn fn, void *ctx) {
    s_bbdv_fence_hook = fn;
    s_bbdv_fence_ctx = ctx;
}

static inline uint16_t bbdv_u16_le(const uint8_t *p) {
    return (uint16_t)((uint16_t)p[0] | ((uint16_t)p[1] << 8));
}

static inline uint32_t bbdv_u32_le(const uint8_t *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

bool botbod_bbdv_parse_header(const uint8_t header_buf[BOTBOD_BBDV_HEADER_BYTES],
                              botbod_bbdv_header_t *out_hdr) {
    if (!header_buf || !out_hdr) {
        return false;
    }
    if (memcmp(header_buf, BOTBOD_BBDV_MAGIC, BOTBOD_BBDV_MAGIC_LEN) != 0) {
        return false;
    }
    uint32_t want_hcrc = bbdv_u32_le(header_buf + 60);
    if (botbod_bbhd_crc32(header_buf, 60u) != want_hcrc) {
        return false;
    }

    uint32_t total_bytes = bbdv_u32_le(header_buf + 8);
    uint16_t width = bbdv_u16_le(header_buf + 12);
    uint16_t height = bbdv_u16_le(header_buf + 14);
    uint16_t fps = bbdv_u16_le(header_buf + 16);
    uint16_t clip_count = bbdv_u16_le(header_buf + 18);
    uint32_t frame_count = bbdv_u32_le(header_buf + 20);
    uint32_t max_frame_bytes = bbdv_u32_le(header_buf + 24);
    uint32_t frame_table_offset = bbdv_u32_le(header_buf + 28);
    uint32_t data_offset = bbdv_u32_le(header_buf + 32);
    uint32_t table_crc32 = bbdv_u32_le(header_buf + 36);
    uint32_t reserved_tail = bbdv_u32_le(header_buf + 56);

    if (reserved_tail != 0u) {
        return false;
    }
    if (width == 0u || height == 0u || width > BOTBOD_BBDV_MAX_EDGE ||
        height > BOTBOD_BBDV_MAX_EDGE || fps < 1u || fps > BOTBOD_BBDV_MAX_FPS) {
        return false;
    }
    if (clip_count == 0u || clip_count > BOTBOD_BBDV_MAX_CLIPS) {
        return false;
    }
    if (frame_count == 0u || frame_count > BOTBOD_BBDV_MAX_FRAMES) {
        return false;
    }
    if (max_frame_bytes == 0u || max_frame_bytes > BOTBOD_BBDV_MAX_FRAME_BYTES) {
        return false;
    }
    uint32_t expect_ft_off = BOTBOD_BBDV_HEADER_BYTES + (uint32_t)clip_count * BOTBOD_BBDV_CLIP_DESC_BYTES;
    uint32_t expect_data_off = expect_ft_off + frame_count * BOTBOD_BBDV_FRAME_DESC_BYTES;
    if (frame_table_offset != expect_ft_off || data_offset != expect_data_off) {
        return false;
    }
    if (total_bytes <= data_offset || total_bytes > BOTBOD_BBDV_MAX_PACK_BYTES) {
        return false;
    }

    memset(out_hdr, 0, sizeof(*out_hdr));
    out_hdr->total_bytes = total_bytes;
    out_hdr->width = width;
    out_hdr->height = height;
    out_hdr->fps = fps;
    out_hdr->clip_count = clip_count;
    out_hdr->frame_count = frame_count;
    out_hdr->max_frame_bytes = max_frame_bytes;
    out_hdr->frame_table_offset = frame_table_offset;
    out_hdr->data_offset = data_offset;
    out_hdr->table_crc32 = table_crc32;
    memcpy(out_hdr->pack_id, header_buf + 40, 16u);
    out_hdr->pack_id[16] = '\0';
    return true;
}

static uint32_t crc32_update(uint32_t crc_state, const uint8_t *data, size_t size) {
    uint32_t crc = crc_state;
    for (size_t i = 0; i < size; ++i) {
        crc ^= data[i];
        for (int b = 0; b < 8; ++b) {
            crc = (crc >> 1) ^ (0xedb88320u & (0u - (crc & 1u)));
        }
    }
    return crc;
}

bool botbod_bbdv_open(botbod_bbdv_read_fn read_fn, void *user_ctx,
                      size_t source_size,
                      botbod_bbdv_header_t *out_hdr,
                      botbod_bbdv_frame_desc_t *out_frames,
                      size_t max_frames) {
    if (!read_fn || !out_hdr || source_size < BOTBOD_BBDV_HEADER_BYTES) {
        return false;
    }
    uint8_t hbuf[BOTBOD_BBDV_HEADER_BYTES];
    if (!read_fn(0u, hbuf, sizeof(hbuf), user_ctx)) {
        return false;
    }
    if (!botbod_bbdv_parse_header(hbuf, out_hdr)) {
        return false;
    }
    if (out_hdr->total_bytes > source_size) {
        return false;
    }
    if (out_frames && max_frames < out_hdr->frame_count) {
        return false;
    }

    uint32_t crc_acc = ~0u;

    /* 读取并校验剪辑表 */
    uint8_t cbuf[BOTBOD_BBDV_MAX_CLIPS * BOTBOD_BBDV_CLIP_DESC_BYTES];
    size_t clip_table_bytes = (size_t)out_hdr->clip_count * BOTBOD_BBDV_CLIP_DESC_BYTES;
    if (!read_fn(BOTBOD_BBDV_HEADER_BYTES, cbuf, clip_table_bytes, user_ctx)) {
        return false;
    }
    crc_acc = crc32_update(crc_acc, cbuf, clip_table_bytes);
    for (uint16_t i = 0; i < out_hdr->clip_count; ++i) {
        const uint8_t *p = cbuf + (size_t)i * BOTBOD_BBDV_CLIP_DESC_BYTES;
        uint16_t st = bbdv_u16_le(p + 0);
        uint16_t fl = bbdv_u16_le(p + 2);
        uint32_t sf = bbdv_u32_le(p + 4);
        uint32_t fc = bbdv_u32_le(p + 8);
        uint16_t loop_s = 0u;
        uint16_t loop_e = 0u;
        if (fc == 0u || sf >= out_hdr->frame_count || fc > out_hdr->frame_count - sf) {
            return false;
        }
        if ((fl & BOTBOD_BBDV_CLIP_THREE_STAGE) != 0u) {
            loop_s = bbdv_u16_le(p + 12);
            loop_e = bbdv_u16_le(p + 14);
            if ((fl & BOTBOD_BBDV_CLIP_LOOP) == 0u ||
                (fl & BOTBOD_BBDV_CLIP_SEAMLESS_LOOP) == 0u ||
                loop_s < 1u ||
                loop_e < (uint32_t)loop_s + 2u ||
                (uint32_t)loop_e + 1u >= fc) {
                return false;
            }
        } else {
            uint32_t rs = bbdv_u32_le(p + 12);
            if (rs != 0u) {
                return false;
            }
        }
        out_hdr->clips[i].state_id = st;
        out_hdr->clips[i].flags = fl;
        out_hdr->clips[i].start_frame = sf;
        out_hdr->clips[i].frame_count = fc;
        out_hdr->clips[i].loop_start_rel = loop_s;
        out_hdr->clips[i].loop_end_rel = loop_e;
    }

    /* 分块读取并校验全部帧索引项（低栈占用，零额外堆分配） */
    uint8_t fchunk[16u * BOTBOD_BBDV_FRAME_DESC_BYTES];
    uint32_t done = 0u;
    while (done < out_hdr->frame_count) {
        uint32_t batch = out_hdr->frame_count - done;
        if (batch > 16u) batch = 16u;
        size_t bytes = (size_t)batch * BOTBOD_BBDV_FRAME_DESC_BYTES;
        uint32_t off = out_hdr->frame_table_offset + done * BOTBOD_BBDV_FRAME_DESC_BYTES;
        if (!read_fn(off, fchunk, bytes, user_ctx)) {
            return false;
        }
        crc_acc = crc32_update(crc_acc, fchunk, bytes);
        for (uint32_t j = 0; j < batch; ++j) {
            const uint8_t *p = fchunk + (size_t)j * BOTBOD_BBDV_FRAME_DESC_BYTES;
            uint32_t doff = bbdv_u32_le(p + 0);
            uint32_t dbytes = bbdv_u32_le(p + 4);
            uint32_t dcrc = bbdv_u32_le(p + 8);
            uint16_t fl = bbdv_u16_le(p + 12);
            uint16_t dx = bbdv_u16_le(p + 14);
            uint16_t dy = bbdv_u16_le(p + 16);
            uint16_t dw = bbdv_u16_le(p + 18);
            uint16_t dh = bbdv_u16_le(p + 20);
            uint16_t rs = bbdv_u16_le(p + 22);
            if (rs != 0u || dbytes == 0u || dbytes > out_hdr->max_frame_bytes ||
                doff < out_hdr->data_offset || doff >= out_hdr->total_bytes ||
                dbytes > out_hdr->total_bytes - doff) {
                return false;
            }
            if ((uint32_t)dx + dw > out_hdr->width || (uint32_t)dy + dh > out_hdr->height) {
                return false;
            }
            /* 无论 out_frames 是否为空，均校验每个剪辑的第 0 帧必须是关键帧（保障任意切态零依赖起播） */
            uint32_t fidx = done + j;
            for (uint16_t c = 0; c < out_hdr->clip_count; ++c) {
                if (out_hdr->clips[c].start_frame == fidx &&
                    (fl & BOTBOD_BBDV_FRAME_KEYFRAME) == 0u) {
                    return false;
                }
            }
            if (out_frames) {
                botbod_bbdv_frame_desc_t *fd = &out_frames[fidx];
                fd->data_offset = doff;
                fd->data_bytes = dbytes;
                fd->data_crc32 = dcrc;
                fd->flags = fl;
                fd->dirty_x = dx;
                fd->dirty_y = dy;
                fd->dirty_w = dw;
                fd->dirty_h = dh;
            }
        }
        done += batch;
    }

    if ((~crc_acc) != out_hdr->table_crc32) {
        return false;
    }
    return true;
}

const botbod_bbdv_clip_desc_t *botbod_bbdv_find_clip_exact(const botbod_bbdv_header_t *hdr,
                                                           uint16_t state_id) {
    if (!hdr || hdr->clip_count == 0u) {
        return NULL;
    }
    uint16_t limit = hdr->clip_count;
    if (limit > BOTBOD_BBDV_MAX_CLIPS) {
        limit = BOTBOD_BBDV_MAX_CLIPS;
    }
    for (uint16_t i = 0; i < limit; ++i) {
        if (hdr->clips[i].state_id == state_id) {
            return &hdr->clips[i];
        }
    }
    return NULL;
}

const botbod_bbdv_clip_desc_t *botbod_bbdv_find_clip(const botbod_bbdv_header_t *hdr,
                                                     uint16_t state_id) {
    const botbod_bbdv_clip_desc_t *exact = botbod_bbdv_find_clip_exact(hdr, state_id);
    if (exact) {
        return exact;
    }
    if (!hdr || hdr->clip_count == 0u) {
        return NULL;
    }
    return &hdr->clips[0];
}

/* 高速同行合并纯黑清零：按连续同行块直接整段 memset 4 条扫描线，彻底消除逐块跨行缓存抖动与除法 */
static inline void BBDV_HOT_ATTR bbdv_bc1_zero_blocks_fast(uint16_t *dst, uint16_t width,
                                                           uint16_t height,
                                                           size_t *io_bx, size_t *io_by,
                                                           size_t bw, size_t count) {
    size_t bx = *io_bx;
    size_t by = *io_by;
    while (count > 0u) {
        size_t rem_row = bw - bx;
        size_t run = (count < rem_row) ? count : rem_row;
        size_t x0 = bx << 2;
        size_t y0 = by << 2;
        size_t span_px = run << 2;
        if (x0 + span_px > (size_t)width) {
            span_px = (size_t)width - x0;
        }
        size_t rh = (size_t)height - y0;
        if (rh > 4u) rh = 4u;
        size_t span_bytes = span_px * sizeof(uint16_t);
        uint16_t *row = dst + y0 * (size_t)width + x0;
        for (size_t ly = 0u; ly < rh; ++ly) {
            memset(row, 0, span_bytes);
            row += width;
        }
        bx += run;
        if (bx >= bw) {
            bx = 0u;
            by++;
        }
        count -= run;
    }
    *io_bx = bx;
    *io_by = by;
}

static inline void BBDV_HOT_ATTR bbdv_bc1_advance_coord(size_t *io_bx, size_t *io_by,
                                                        size_t bw, size_t count) {
    size_t nx = *io_bx + count;
    if (nx < bw) {
        *io_bx = nx;
    } else {
        *io_by += nx / bw;
        *io_bx = nx % bw;
    }
}

static bool BBDV_HOT_ATTR bbdv_decode_bc1_frame(const uint8_t *payload, size_t payload_bytes,
                                                bool is_keyframe, uint16_t *dst_rgb565,
                                                uint16_t width, uint16_t height) {
    const size_t bw = ((size_t)width + 3u) >> 2;
    const size_t bh = ((size_t)height + 3u) >> 2;
    const size_t total_blocks = bw * bh;
    const size_t total_px = (size_t)width * (size_t)height;

    const uint8_t *src = payload;
    const uint8_t *end = payload + payload_bytes;
    size_t blk_pos = 0u;
    size_t cur_bx = 0u;
    size_t cur_by = 0u;
    uint32_t blk_yield_acc = 0u;
    botbod_bbdv_yield_fn yield_fn = s_bbdv_yield_hook;
    botbod_bbdv_fence_fn fence_fn = s_bbdv_fence_hook;
    void *fence_ctx = s_bbdv_fence_ctx;
    size_t safe_pos = fence_fn ? 0u : total_px;

    while (src < end) {
        uint8_t op = *src++;
        if (op < 0x80u) {
            /* BLK_SKIP: 1..128 个 4x4 块（关键帧同行高速清零，差分帧跳过保留原画布） */
            size_t n = (size_t)op + 1u;
            if (n > total_blocks - blk_pos) {
                return false;
            }
            if (is_keyframe) {
                size_t end_by = cur_by + (cur_bx + n - 1u) / bw;
                size_t need_px = ((end_by << 2) + 4u) * (size_t)width;
                if (need_px > total_px) need_px = total_px;
                while (need_px > safe_pos) {
                    safe_pos = fence_fn(need_px, fence_ctx);
                    if (safe_pos == 0u) return false;
                }
                if (yield_fn) yield_fn();
                bbdv_bc1_zero_blocks_fast(dst_rgb565, width, height, &cur_bx, &cur_by, bw, n);
            } else {
                bbdv_bc1_advance_coord(&cur_bx, &cur_by, bw, n);
            }
            blk_pos += n;
        } else if (op < 0xC0u) {
            /* BLK_ZERO: 1..64 个 4x4 块强制清纯黑（用于主体移开后复原纯黑背景） */
            size_t n = (size_t)(op & 0x3Fu) + 1u;
            if (n > total_blocks - blk_pos) {
                return false;
            }
            size_t end_by = cur_by + (cur_bx + n - 1u) / bw;
            size_t need_px = ((end_by << 2) + 4u) * (size_t)width;
            if (need_px > total_px) need_px = total_px;
            while (need_px > safe_pos) {
                safe_pos = fence_fn(need_px, fence_ctx);
                if (safe_pos == 0u) return false;
            }
            if (yield_fn) yield_fn();
            bbdv_bc1_zero_blocks_fast(dst_rgb565, width, height, &cur_bx, &cur_by, bw, n);
            blk_pos += n;
        } else if (op < 0xFFu) {
            /* BLK_BC1: 1..63 个连续 8 字节 4 色 RGB565 块 */
            size_t n = (size_t)(op & 0x3Fu) + 1u;
            size_t need_bytes = n * 8u;
            if ((size_t)(end - src) < need_bytes || n > total_blocks - blk_pos) {
                return false;
            }
            size_t end_by = cur_by + (cur_bx + n - 1u) / bw;
            size_t need_px = ((end_by << 2) + 4u) * (size_t)width;
            if (need_px > total_px) need_px = total_px;
            while (need_px > safe_pos) {
                safe_pos = fence_fn(need_px, fence_ctx);
                if (safe_pos == 0u) return false;
            }
            for (size_t i = 0u; i < n; ++i) {
                /* 按真实写块数每 16 块精准礼让一次（512B 粒度），彻底杜绝长连续写撞慢 Core 1 */
                if (yield_fn && ((++blk_yield_acc & 15u) == 0u)) {
                    yield_fn();
                }
                uint16_t c0 = (uint16_t)((uint16_t)src[0] | ((uint16_t)src[1] << 8));
                uint16_t c1 = (uint16_t)((uint16_t)src[2] | ((uint16_t)src[3] << 8));
                uint32_t bits = (uint32_t)src[4] |
                                ((uint32_t)src[5] << 8) |
                                ((uint32_t)src[6] << 16) |
                                ((uint32_t)src[7] << 24);
                src += 8;

                uint32_t r0 = (c0 >> 11) & 31u;
                uint32_t g0 = (c0 >> 5) & 63u;
                uint32_t b0 = c0 & 31u;
                uint32_t r1 = (c1 >> 11) & 31u;
                uint32_t g1 = (c1 >> 5) & 63u;
                uint32_t b1 = c1 & 31u;

                /* 0..190 值域内 ((x * 21846u) >> 16) 与 x/3 逐整数精确相等，零硬件除法开销 */
                uint32_t r2 = ((2u * r0 + r1 + 1u) * 21846u) >> 16;
                uint32_t g2 = ((2u * g0 + g1 + 1u) * 21846u) >> 16;
                uint32_t b2 = ((2u * b0 + b1 + 1u) * 21846u) >> 16;
                uint32_t r3 = ((r0 + 2u * r1 + 1u) * 21846u) >> 16;
                uint32_t g3 = ((g0 + 2u * g1 + 1u) * 21846u) >> 16;
                uint32_t b3 = ((b0 + 2u * b1 + 1u) * 21846u) >> 16;

                uint16_t pal[4];
                pal[0] = c0;
                pal[1] = c1;
                pal[2] = (uint16_t)((r2 << 11) | (g2 << 5) | b2);
                pal[3] = (uint16_t)((r3 << 11) | (g3 << 5) | b3);

                size_t bx = cur_bx << 2;
                size_t by = cur_by << 2;
                uint16_t *row = dst_rgb565 + by * (size_t)width + bx;
                if (bx + 4u <= (size_t)width && by + 4u <= (size_t)height) {
                    if ((((uintptr_t)row) & 3u) == 0u) {
                        for (size_t ly = 0u; ly < 4u; ++ly) {
                            uint32_t p01 = (uint32_t)pal[bits & 3u] |
                                           ((uint32_t)pal[(bits >> 2) & 3u] << 16);
                            uint32_t p23 = (uint32_t)pal[(bits >> 4) & 3u] |
                                           ((uint32_t)pal[(bits >> 6) & 3u] << 16);
                            uint32_t *r32 = (uint32_t *)row;
                            r32[0] = p01;
                            r32[1] = p23;
                            bits >>= 8;
                            row += width;
                        }
                    } else {
                        for (size_t ly = 0u; ly < 4u; ++ly) {
                            row[0] = pal[bits & 3u];
                            row[1] = pal[(bits >> 2) & 3u];
                            row[2] = pal[(bits >> 4) & 3u];
                            row[3] = pal[(bits >> 6) & 3u];
                            bits >>= 8;
                            row += width;
                        }
                    }
                } else {
                    size_t rw = (size_t)width - bx;
                    if (rw > 4u) rw = 4u;
                    size_t rh = (size_t)height - by;
                    if (rh > 4u) rh = 4u;
                    for (size_t ly = 0u; ly < rh; ++ly) {
                        uint32_t rb = bits;
                        for (size_t lx = 0u; lx < rw; ++lx) {
                            row[lx] = pal[rb & 3u];
                            rb >>= 2;
                        }
                        bits >>= 8;
                        row += width;
                    }
                }
                cur_bx++;
                if (cur_bx >= bw) {
                    cur_bx = 0u;
                    cur_by++;
                }
            }
            blk_pos += n;
        } else {
            /* BLK_EXT_SKIP: 1..65535 块长跳过 */
            if ((size_t)(end - src) < 2u) {
                return false;
            }
            size_t n = (size_t)((uint16_t)src[0] | ((uint16_t)src[1] << 8));
            src += 2;
            if (n == 0u || n > total_blocks - blk_pos) {
                return false;
            }
            if (is_keyframe) {
                size_t end_by = cur_by + (cur_bx + n - 1u) / bw;
                size_t need_px = ((end_by << 2) + 4u) * (size_t)width;
                if (need_px > total_px) need_px = total_px;
                while (need_px > safe_pos) {
                    safe_pos = fence_fn(need_px, fence_ctx);
                    if (safe_pos == 0u) return false;
                }
                if (yield_fn) yield_fn();
                bbdv_bc1_zero_blocks_fast(dst_rgb565, width, height, &cur_bx, &cur_by, bw, n);
            } else {
                bbdv_bc1_advance_coord(&cur_bx, &cur_by, bw, n);
            }
            blk_pos += n;
        }
    }

    return (blk_pos == total_blocks);
}

bool BBDV_HOT_ATTR botbod_bbdv_decode_frame_ex(const uint8_t *payload, size_t payload_bytes,
                                               uint16_t frame_flags, bool verify_crc, uint32_t expected_crc,
                                               uint16_t *dst_rgb565, uint16_t width, uint16_t height) {
    if (!payload || payload_bytes == 0u || !dst_rgb565 ||
        width == 0u || height == 0u ||
        width > BOTBOD_BBDV_MAX_EDGE || height > BOTBOD_BBDV_MAX_EDGE) {
        return false;
    }
    if (verify_crc && botbod_bbhd_crc32(payload, payload_bytes) != expected_crc) {
        return false;
    }
    bool is_keyframe = (frame_flags & BOTBOD_BBDV_FRAME_KEYFRAME) != 0u;
    if ((frame_flags & BOTBOD_BBDV_FRAME_BC1) != 0u) {
        return bbdv_decode_bc1_frame(payload, payload_bytes, is_keyframe, dst_rgb565, width, height);
    }

    const size_t total_px = (size_t)width * (size_t)height;
    const uint8_t *src = payload;
    const uint8_t *end = payload + payload_bytes;
    size_t pos = 0u;
    uint32_t op_cnt = 0u;
    botbod_bbdv_yield_fn yield_fn = s_bbdv_yield_hook;
    botbod_bbdv_fence_fn fence_fn = s_bbdv_fence_hook;
    void *fence_ctx = s_bbdv_fence_ctx;
    size_t safe_pos = fence_fn ? 0u : total_px;

    while (src < end) {
        if (yield_fn && ((++op_cnt & 127u) == 0u)) {
            yield_fn();
        }
        uint8_t op = *src++;
        if (op < 0x80u) {
            /* SKIP: 1..128 像素 */
            size_t n = (size_t)op + 1u;
            if (n > total_px - pos) {
                return false;
            }
            if (is_keyframe) {
                while (pos + n > safe_pos) {
                    safe_pos = fence_fn(pos + n, fence_ctx);
                    if (safe_pos == 0u) return false;
                }
                uint16_t *d = dst_rgb565 + pos;
                if (n <= 12u) {
                    for (size_t k = 0u; k < n; ++k) d[k] = 0u;
                } else {
                    memset(d, 0, n * sizeof(uint16_t));
                }
            }
            pos += n;
        } else if (op < 0xC0u) {
            /* RUN: 1..64 个相同 RGB565 像素（32-bit 8 像素展开写入加速 PSRAM 突发） */
            size_t n = (size_t)(op & 0x3Fu) + 1u;
            if ((size_t)(end - src) < 2u || n > total_px - pos) {
                return false;
            }
            while (pos + n > safe_pos) {
                safe_pos = fence_fn(pos + n, fence_ctx);
                if (safe_pos == 0u) return false;
            }
            uint16_t c = (uint16_t)((uint16_t)src[0] | ((uint16_t)src[1] << 8));
            src += 2;
            uint16_t *d = dst_rgb565 + pos;
            if (c == 0u) {
                if (n <= 12u) {
                    for (size_t k = 0u; k < n; ++k) d[k] = 0u;
                } else {
                    memset(d, 0, n * sizeof(uint16_t));
                }
            } else {
                uint32_t c32 = (uint32_t)c | ((uint32_t)c << 16);
                size_t k = 0u;
                if ((((uintptr_t)d) & 3u) != 0u && k < n) {
                    d[k++] = c;
                }
                for (; k + 8u <= n; k += 8u) {
                    uint32_t *d32 = (uint32_t *)(d + k);
                    d32[0] = c32;
                    d32[1] = c32;
                    d32[2] = c32;
                    d32[3] = c32;
                }
                for (; k + 2u <= n; k += 2u) {
                    *(uint32_t *)(d + k) = c32;
                }
                if (k < n) {
                    d[k] = c;
                }
            }
            pos += n;
        } else if (op < 0xFFu) {
            /* LIT: 1..63 个原始 RGB565_LE 像素（小段内联拷贝消除海量 libc memcpy 函数调用开销） */
            size_t n = (size_t)(op & 0x3Fu) + 1u;
            size_t need_bytes = n * sizeof(uint16_t);
            if ((size_t)(end - src) < need_bytes || n > total_px - pos) {
                return false;
            }
            while (pos + n > safe_pos) {
                safe_pos = fence_fn(pos + n, fence_ctx);
                if (safe_pos == 0u) return false;
            }
            uint16_t *d = dst_rgb565 + pos;
            if (n <= 16u) {
                const uint8_t *s = src;
                size_t k = 0u;
                if ((((uintptr_t)d) & 3u) != 0u && k < n) {
                    d[k++] = (uint16_t)((uint16_t)s[0] | ((uint16_t)s[1] << 8));
                    s += 2;
                }
                for (; k + 2u <= n; k += 2u) {
                    uint32_t v32 = (uint32_t)s[0] |
                                   ((uint32_t)s[1] << 8) |
                                   ((uint32_t)s[2] << 16) |
                                   ((uint32_t)s[3] << 24);
                    *(uint32_t *)(d + k) = v32;
                    s += 4;
                }
                if (k < n) {
                    d[k] = (uint16_t)((uint16_t)s[0] | ((uint16_t)s[1] << 8));
                }
            } else {
                memcpy(d, src, need_bytes);
            }
            src += need_bytes;
            pos += n;
        } else {
            /* EXT_SKIP: 1..65535 像素长跳过 */
            if ((size_t)(end - src) < 2u) {
                return false;
            }
            size_t n = (size_t)((uint16_t)src[0] | ((uint16_t)src[1] << 8));
            src += 2;
            if (n == 0u || n > total_px - pos) {
                return false;
            }
            if (is_keyframe) {
                while (pos + n > safe_pos) {
                    safe_pos = fence_fn(pos + n, fence_ctx);
                    if (safe_pos == 0u) return false;
                }
                memset(dst_rgb565 + pos, 0, n * sizeof(uint16_t));
            }
            pos += n;
        }
    }

    return (pos == total_px);
}

bool BBDV_HOT_ATTR botbod_bbdv_decode_frame(const uint8_t *payload, size_t payload_bytes,
                                            bool is_keyframe, bool verify_crc, uint32_t expected_crc,
                                            uint16_t *dst_rgb565, uint16_t width, uint16_t height) {
    return botbod_bbdv_decode_frame_ex(payload, payload_bytes,
                                       is_keyframe ? BOTBOD_BBDV_FRAME_KEYFRAME : 0u,
                                       verify_crc, expected_crc, dst_rgb565, width, height);
}
