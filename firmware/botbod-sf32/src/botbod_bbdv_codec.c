/*
 * Copyright (c) BotBod Contributors
 * BotBod SF32LB52 纯自主 BBDV01 60 FPS 差分流解析与 BC1 4x4 块级解码器实现
 * - 零动态内存分配、零硬件除法，针对 ARM Cortex-M33 + 16 MB XIP NOR Flash + 8 MB OPI-PSRAM 优化；
 * - 支持直接按 XIP 指针零拷贝读取全量帧流。
 * SPDX-License-Identifier: Apache-2.0
 */

#include "botbod_bbdv_codec.h"

#include <string.h>

static inline uint16_t rd_u16_le(const uint8_t *p) {
    return (uint16_t)((uint16_t)p[0] | ((uint16_t)p[1] << 8));
}

static inline uint32_t rd_u32_le(const uint8_t *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static uint32_t crc32_update(uint32_t crc_state, const uint8_t *data, size_t size) {
    uint32_t crc = crc_state;
    for (size_t i = 0u; i < size; ++i) {
        crc ^= data[i];
        for (int b = 0; b < 8; ++b) {
            crc = (crc >> 1) ^ (0xedb88320u & (0u - (crc & 1u)));
        }
    }
    return crc;
}

uint32_t botbod_sf32_crc32(const uint8_t *data, size_t size) {
    if (!data && size > 0u) {
        return 0u;
    }
    return ~crc32_update(~0u, data, size);
}

bool botbod_sf32_bbdv_parse_header(const uint8_t header_buf[BOTBOD_SF32_BBDV_HEADER_BYTES],
                                   botbod_sf32_bbdv_header_t *out_hdr) {
    if (!header_buf || !out_hdr) {
        return false;
    }
    if (memcmp(header_buf, BOTBOD_SF32_BBDV_MAGIC, BOTBOD_SF32_BBDV_MAGIC_LEN) != 0) {
        return false;
    }
    uint32_t want_hcrc = rd_u32_le(header_buf + 60);
    if (botbod_sf32_crc32(header_buf, 60u) != want_hcrc) {
        return false;
    }

    uint32_t total_bytes = rd_u32_le(header_buf + 8);
    uint16_t width = rd_u16_le(header_buf + 12);
    uint16_t height = rd_u16_le(header_buf + 14);
    uint16_t fps = rd_u16_le(header_buf + 16);
    uint16_t clip_count = rd_u16_le(header_buf + 18);
    uint32_t frame_count = rd_u32_le(header_buf + 20);
    uint32_t max_frame_bytes = rd_u32_le(header_buf + 24);
    uint32_t frame_table_offset = rd_u32_le(header_buf + 28);
    uint32_t data_offset = rd_u32_le(header_buf + 32);
    uint32_t table_crc32 = rd_u32_le(header_buf + 36);
    uint32_t reserved_tail = rd_u32_le(header_buf + 56);

    if (reserved_tail != 0u) {
        return false;
    }
    if (width == 0u || height == 0u || width > BOTBOD_SF32_BBDV_MAX_EDGE ||
        height > BOTBOD_SF32_BBDV_MAX_EDGE || fps < 1u || fps > BOTBOD_SF32_BBDV_MAX_FPS) {
        return false;
    }
    if (clip_count == 0u || clip_count > BOTBOD_SF32_BBDV_MAX_CLIPS) {
        return false;
    }
    if (frame_count == 0u || frame_count > BOTBOD_SF32_BBDV_MAX_FRAMES) {
        return false;
    }
    if (max_frame_bytes == 0u || max_frame_bytes > BOTBOD_SF32_BBDV_MAX_FRAME_BYTES) {
        return false;
    }

    uint32_t expect_ft_off =
        BOTBOD_SF32_BBDV_HEADER_BYTES + (uint32_t)clip_count * BOTBOD_SF32_BBDV_CLIP_DESC_BYTES;
    uint32_t expect_data_off = expect_ft_off + frame_count * BOTBOD_SF32_BBDV_FRAME_DESC_BYTES;
    if (frame_table_offset != expect_ft_off || data_offset != expect_data_off) {
        return false;
    }
    if (total_bytes <= data_offset || total_bytes > BOTBOD_SF32_BBDV_MAX_PACK_BYTES) {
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

bool botbod_sf32_bbdv_open_xip(const uint8_t *xip_base, size_t region_size,
                               botbod_sf32_bbdv_header_t *out_hdr,
                               botbod_sf32_bbdv_frame_t *out_frames,
                               size_t max_frames) {
    if (!xip_base || !out_hdr || region_size < BOTBOD_SF32_BBDV_HEADER_BYTES) {
        return false;
    }
    if (!botbod_sf32_bbdv_parse_header(xip_base, out_hdr)) {
        return false;
    }
    if (out_hdr->total_bytes > region_size) {
        return false;
    }
    if (out_frames && max_frames < out_hdr->frame_count) {
        return false;
    }

    size_t table_bytes = (size_t)(out_hdr->data_offset - BOTBOD_SF32_BBDV_HEADER_BYTES);
    uint32_t got_crc = botbod_sf32_crc32(xip_base + BOTBOD_SF32_BBDV_HEADER_BYTES, table_bytes);
    if (got_crc != out_hdr->table_crc32) {
        return false;
    }

    const uint8_t *cp = xip_base + BOTBOD_SF32_BBDV_HEADER_BYTES;
    for (uint16_t i = 0u; i < out_hdr->clip_count; ++i) {
        const uint8_t *p = cp + (size_t)i * BOTBOD_SF32_BBDV_CLIP_DESC_BYTES;
        uint16_t st = rd_u16_le(p + 0);
        uint16_t fl = rd_u16_le(p + 2);
        uint32_t sf = rd_u32_le(p + 4);
        uint32_t fc = rd_u32_le(p + 8);
        uint16_t loop_s = 0u;
        uint16_t loop_e = 0u;
        if (fc == 0u || sf >= out_hdr->frame_count || fc > out_hdr->frame_count - sf) {
            return false;
        }
        if ((fl & BOTBOD_SF32_BBDV_CLIP_THREE_STAGE) != 0u) {
            loop_s = rd_u16_le(p + 12);
            loop_e = rd_u16_le(p + 14);
            if ((fl & BOTBOD_SF32_BBDV_CLIP_LOOP) == 0u ||
                (fl & BOTBOD_SF32_BBDV_CLIP_SEAMLESS_LOOP) == 0u ||
                loop_s < 1u ||
                loop_e < (uint32_t)loop_s + 2u ||
                (uint32_t)loop_e + 1u >= fc) {
                return false;
            }
        } else if (rd_u32_le(p + 12) != 0u) {
            return false;
        }
        out_hdr->clips[i].state_id = st;
        out_hdr->clips[i].flags = fl;
        out_hdr->clips[i].start_frame = sf;
        out_hdr->clips[i].frame_count = fc;
        out_hdr->clips[i].loop_start_rel = loop_s;
        out_hdr->clips[i].loop_end_rel = loop_e;
    }

    const uint8_t *fp = xip_base + out_hdr->frame_table_offset;
    for (uint32_t fidx = 0u; fidx < out_hdr->frame_count; ++fidx) {
        const uint8_t *p = fp + (size_t)fidx * BOTBOD_SF32_BBDV_FRAME_DESC_BYTES;
        uint32_t doff = rd_u32_le(p + 0);
        uint32_t dbytes = rd_u32_le(p + 4);
        uint32_t dcrc = rd_u32_le(p + 8);
        uint16_t fl = rd_u16_le(p + 12);
        uint16_t dx = rd_u16_le(p + 14);
        uint16_t dy = rd_u16_le(p + 16);
        uint16_t dw = rd_u16_le(p + 18);
        uint16_t dh = rd_u16_le(p + 20);
        uint16_t rs = rd_u16_le(p + 22);
        if (rs != 0u || dbytes == 0u || dbytes > out_hdr->max_frame_bytes ||
            doff < out_hdr->data_offset || doff >= out_hdr->total_bytes ||
            dbytes > out_hdr->total_bytes - doff) {
            return false;
        }
        if ((uint32_t)dx + dw > out_hdr->width || (uint32_t)dy + dh > out_hdr->height) {
            return false;
        }
        for (uint16_t c = 0u; c < out_hdr->clip_count; ++c) {
            if (out_hdr->clips[c].start_frame == fidx &&
                (fl & BOTBOD_SF32_BBDV_FRAME_KEYFRAME) == 0u) {
                return false;
            }
        }
        if (out_frames) {
            out_frames[fidx].data_offset = doff;
            out_frames[fidx].data_bytes = dbytes;
            out_frames[fidx].data_crc32 = dcrc;
            out_frames[fidx].flags = fl;
            out_frames[fidx].dirty_x = dx;
            out_frames[fidx].dirty_y = dy;
            out_frames[fidx].dirty_w = dw;
            out_frames[fidx].dirty_h = dh;
        }
    }
    return true;
}

const botbod_sf32_bbdv_clip_t *botbod_sf32_bbdv_find_clip(const botbod_sf32_bbdv_header_t *hdr,
                                                          uint16_t state_id) {
    if (!hdr || hdr->clip_count == 0u) {
        return NULL;
    }
    for (uint16_t i = 0u; i < hdr->clip_count; ++i) {
        if (hdr->clips[i].state_id == state_id) {
            return &hdr->clips[i];
        }
    }
    return &hdr->clips[0];
}

static inline void bc1_zero_blocks_fast(uint16_t *dst, uint16_t width, uint16_t height,
                                        uint16_t stride_px, size_t *io_bx, size_t *io_by,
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
        uint16_t *row = dst + y0 * (size_t)stride_px + x0;
        for (size_t ly = 0u; ly < rh; ++ly) {
            memset(row, 0, span_bytes);
            row += stride_px;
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

static inline void bc1_advance_coord(size_t *io_bx, size_t *io_by, size_t bw, size_t count) {
    size_t nx = *io_bx + count;
    if (nx < bw) {
        *io_bx = nx;
    } else {
        *io_by += nx / bw;
        *io_bx = nx % bw;
    }
}

static bool decode_bc1_frame(const uint8_t *payload, size_t payload_bytes,
                             bool is_keyframe, uint16_t *dst_rgb565,
                             uint16_t width, uint16_t height, uint16_t stride_px) {
    const size_t bw = ((size_t)width + 3u) >> 2;
    const size_t bh = ((size_t)height + 3u) >> 2;
    const size_t total_blocks = bw * bh;

    const uint8_t *src = payload;
    const uint8_t *end = payload + payload_bytes;
    size_t blk_pos = 0u;
    size_t cur_bx = 0u;
    size_t cur_by = 0u;

    while (src < end) {
        uint8_t op = *src++;
        if (op < 0x80u) {
            size_t n = (size_t)op + 1u;
            if (n > total_blocks - blk_pos) {
                return false;
            }
            if (is_keyframe) {
                bc1_zero_blocks_fast(dst_rgb565, width, height, stride_px, &cur_bx, &cur_by, bw, n);
            } else {
                bc1_advance_coord(&cur_bx, &cur_by, bw, n);
            }
            blk_pos += n;
        } else if (op < 0xC0u) {
            size_t n = (size_t)(op & 0x3Fu) + 1u;
            if (n > total_blocks - blk_pos) {
                return false;
            }
            bc1_zero_blocks_fast(dst_rgb565, width, height, stride_px, &cur_bx, &cur_by, bw, n);
            blk_pos += n;
        } else if (op < 0xFFu) {
            size_t n = (size_t)(op & 0x3Fu) + 1u;
            size_t need_bytes = n * 8u;
            if ((size_t)(end - src) < need_bytes || n > total_blocks - blk_pos) {
                return false;
            }
            for (size_t i = 0u; i < n; ++i) {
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

                /* 0..190 值域内 ((x * 21846u) >> 16) 与 x/3 逐整数精确相等 */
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
                uint16_t *row = dst_rgb565 + by * (size_t)stride_px + bx;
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
                            row += stride_px;
                        }
                    } else {
                        for (size_t ly = 0u; ly < 4u; ++ly) {
                            row[0] = pal[bits & 3u];
                            row[1] = pal[(bits >> 2) & 3u];
                            row[2] = pal[(bits >> 4) & 3u];
                            row[3] = pal[(bits >> 6) & 3u];
                            bits >>= 8;
                            row += stride_px;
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
                        row += stride_px;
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
            if ((size_t)(end - src) < 2u) {
                return false;
            }
            size_t n = (size_t)((uint16_t)src[0] | ((uint16_t)src[1] << 8));
            src += 2;
            if (n == 0u || n > total_blocks - blk_pos) {
                return false;
            }
            if (is_keyframe) {
                bc1_zero_blocks_fast(dst_rgb565, width, height, stride_px, &cur_bx, &cur_by, bw, n);
            } else {
                bc1_advance_coord(&cur_bx, &cur_by, bw, n);
            }
            blk_pos += n;
        }
    }

    return (blk_pos == total_blocks);
}

static inline void rle_write_span_zero(uint16_t *dst, uint16_t width, uint16_t stride_px,
                                       size_t pos, size_t count) {
    if (stride_px == width) {
        memset(dst + pos, 0, count * sizeof(uint16_t));
        return;
    }
    size_t y = pos / width;
    size_t x = pos % width;
    while (count > 0u) {
        size_t run = (size_t)width - x;
        if (run > count) run = count;
        memset(dst + y * (size_t)stride_px + x, 0, run * sizeof(uint16_t));
        count -= run;
        x = 0u;
        y++;
    }
}

bool botbod_sf32_bbdv_decode_frame(const uint8_t *payload, size_t payload_bytes,
                                   uint16_t frame_flags, bool verify_crc, uint32_t expected_crc,
                                   uint16_t *dst_rgb565, uint16_t width, uint16_t height,
                                   uint16_t stride_px) {
    if (!payload || payload_bytes == 0u || !dst_rgb565 ||
        width == 0u || height == 0u || stride_px < width ||
        width > BOTBOD_SF32_BBDV_MAX_EDGE || height > BOTBOD_SF32_BBDV_MAX_EDGE) {
        return false;
    }
    if (verify_crc && botbod_sf32_crc32(payload, payload_bytes) != expected_crc) {
        return false;
    }
    bool is_keyframe = (frame_flags & BOTBOD_SF32_BBDV_FRAME_KEYFRAME) != 0u;
    if ((frame_flags & BOTBOD_SF32_BBDV_FRAME_BC1) != 0u) {
        return decode_bc1_frame(payload, payload_bytes, is_keyframe, dst_rgb565, width, height,
                                stride_px);
    }

    const size_t total_px = (size_t)width * (size_t)height;
    const uint8_t *src = payload;
    const uint8_t *end = payload + payload_bytes;
    size_t pos = 0u;

    while (src < end) {
        uint8_t op = *src++;
        if (op < 0x80u) {
            size_t n = (size_t)op + 1u;
            if (n > total_px - pos) return false;
            if (is_keyframe) {
                rle_write_span_zero(dst_rgb565, width, stride_px, pos, n);
            }
            pos += n;
        } else if (op < 0xC0u) {
            size_t n = (size_t)(op & 0x3Fu) + 1u;
            if ((size_t)(end - src) < 2u || n > total_px - pos) return false;
            uint16_t c = (uint16_t)((uint16_t)src[0] | ((uint16_t)src[1] << 8));
            src += 2;
            if (stride_px == width) {
                uint16_t *d = dst_rgb565 + pos;
                for (size_t k = 0u; k < n; ++k) d[k] = c;
            } else {
                for (size_t k = 0u; k < n; ++k) {
                    size_t p = pos + k;
                    dst_rgb565[(p / width) * (size_t)stride_px + (p % width)] = c;
                }
            }
            pos += n;
        } else if (op < 0xFFu) {
            size_t n = (size_t)(op & 0x3Fu) + 1u;
            size_t need = n * 2u;
            if ((size_t)(end - src) < need || n > total_px - pos) return false;
            if (stride_px == width) {
                memcpy(dst_rgb565 + pos, src, need);
            } else {
                for (size_t k = 0u; k < n; ++k) {
                    size_t p = pos + k;
                    dst_rgb565[(p / width) * (size_t)stride_px + (p % width)] =
                        (uint16_t)((uint16_t)src[k * 2u] | ((uint16_t)src[k * 2u + 1u] << 8));
                }
            }
            src += need;
            pos += n;
        } else {
            if ((size_t)(end - src) < 2u) return false;
            size_t n = (size_t)((uint16_t)src[0] | ((uint16_t)src[1] << 8));
            src += 2;
            if (n == 0u || n > total_px - pos) return false;
            if (is_keyframe) {
                rle_write_span_zero(dst_rgb565, width, stride_px, pos, n);
            }
            pos += n;
        }
    }
    return (pos == total_px);
}
