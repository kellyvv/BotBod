/*
 * Copyright (c) BotBod Contributors
 * BotBod SF32LB52 纯自主 BBDV01 60 FPS 差分流解析与 BC1 解码器接口
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define BOTBOD_SF32_BBDV_MAGIC            "BBDV01\0"
#define BOTBOD_SF32_BBDV_MAGIC_LEN        8u
#define BOTBOD_SF32_BBDV_HEADER_BYTES     64u
#define BOTBOD_SF32_BBDV_CLIP_DESC_BYTES  16u
#define BOTBOD_SF32_BBDV_FRAME_DESC_BYTES 24u
#define BOTBOD_SF32_BBDV_MAX_CLIPS        8u
#define BOTBOD_SF32_BBDV_MAX_FRAMES       2048u
#define BOTBOD_SF32_BBDV_MAX_EDGE         466u
#define BOTBOD_SF32_BBDV_MAX_FPS          60u
#define BOTBOD_SF32_BBDV_MAX_PACK_BYTES   (19u * 1024u * 1024u)
#define BOTBOD_SF32_BBDV_MAX_FRAME_BYTES  (512u * 1024u)

#define BOTBOD_SF32_BBDV_CLIP_LOOP          (1u << 0)
#define BOTBOD_SF32_BBDV_CLIP_SEAMLESS_LOOP (1u << 1)
#define BOTBOD_SF32_BBDV_CLIP_POSE_AXIS     (1u << 2)
#define BOTBOD_SF32_BBDV_CLIP_THREE_STAGE   (1u << 3)
#define BOTBOD_SF32_BBDV_FRAME_KEYFRAME     (1u << 0)
#define BOTBOD_SF32_BBDV_FRAME_BC1          (1u << 1)

typedef struct {
    uint16_t state_id;
    uint16_t flags;
    uint32_t start_frame;
    uint32_t frame_count;
    uint16_t loop_start_rel;
    uint16_t loop_end_rel;
} botbod_sf32_bbdv_clip_t;

typedef struct {
    uint32_t data_offset;
    uint32_t data_bytes;
    uint32_t data_crc32;
    uint16_t flags;
    uint16_t dirty_x;
    uint16_t dirty_y;
    uint16_t dirty_w;
    uint16_t dirty_h;
} botbod_sf32_bbdv_frame_t;

typedef struct {
    uint32_t total_bytes;
    uint16_t width;
    uint16_t height;
    uint16_t fps;
    uint16_t clip_count;
    uint32_t frame_count;
    uint32_t max_frame_bytes;
    uint32_t frame_table_offset;
    uint32_t data_offset;
    uint32_t table_crc32;
    char pack_id[17];
    botbod_sf32_bbdv_clip_t clips[BOTBOD_SF32_BBDV_MAX_CLIPS];
} botbod_sf32_bbdv_header_t;

/* 标准 IEEE CRC32 计算 */
uint32_t botbod_sf32_crc32(const uint8_t *data, size_t size);

/* 解析并校验 64 字节 BBDV01 容器头 */
bool botbod_sf32_bbdv_parse_header(const uint8_t header_buf[BOTBOD_SF32_BBDV_HEADER_BYTES],
                                   botbod_sf32_bbdv_header_t *out_hdr);

/* 直接从内存映射（XIP NOR Flash）打开并校验 BBDV01 容器头、剪辑表与帧索引表 */
bool botbod_sf32_bbdv_open_xip(const uint8_t *xip_base, size_t region_size,
                               botbod_sf32_bbdv_header_t *out_hdr,
                               botbod_sf32_bbdv_frame_t *out_frames,
                               size_t max_frames);

/* 按状态标识查找对应剪辑描述符（找不到时回退到第 0 个剪辑） */
const botbod_sf32_bbdv_clip_t *botbod_sf32_bbdv_find_clip(const botbod_sf32_bbdv_header_t *hdr,
                                                          uint16_t state_id);

/*
 * 高速解码单帧至小端 RGB565 帧缓冲（兼容像素差分帧与 BC1 4x4 块级超清流帧）：
 * - stride_px >= width，便于直接解码至目标屏幕或离屏工作槽；
 * - verify_crc 为 true 时解码前核对帧载荷 CRC32。
 */
bool botbod_sf32_bbdv_decode_frame(const uint8_t *payload, size_t payload_bytes,
                                   uint16_t frame_flags, bool verify_crc, uint32_t expected_crc,
                                   uint16_t *dst_rgb565, uint16_t width, uint16_t height,
                                   uint16_t stride_px);

#ifdef __cplusplus
}
#endif
