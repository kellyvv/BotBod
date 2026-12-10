/*
 * Copyright (c) BotBod Contributors
 * BotBod BBDV01「466x466 电影级 3D 全身招牌动画微秒级差分流」解析与解码器
 *
 * 设计要点：
 * - 专为 ESP32-S3 + 32 MB Flash + 8 MB Octal PSRAM + 80 MHz QSPI 60 FPS 显示管线设计；
 * - 面向小端 RGB565 像素单元的极简操作码（SKIP / RUN / LIT / EXT_SKIP），零动态分配、
 *   零复杂词典，单帧 466x466 差分解码耗时仅 0.5~2.0 ms；
 * - 每帧自带精确偶对齐脏矩形包围盒与 IEEE CRC32，支持独立只读 Flash 分区流式读取与主机侧 C11 复核。
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define BOTBOD_BBDV_MAGIC            "BBDV01\0"
#define BOTBOD_BBDV_MAGIC_LEN        8u
#define BOTBOD_BBDV_HEADER_BYTES     64u
#define BOTBOD_BBDV_CLIP_DESC_BYTES  16u
#define BOTBOD_BBDV_FRAME_DESC_BYTES 24u
#define BOTBOD_BBDV_MAX_CLIPS        24u
#define BOTBOD_BBDV_MAX_FRAMES       4096u
#define BOTBOD_BBDV_MAX_EDGE         466u
#define BOTBOD_BBDV_MAX_FPS          60u
#define BOTBOD_BBDV_MAX_PACK_BYTES   (19u * 1024u * 1024u)
#define BOTBOD_BBDV_MAX_FRAME_BYTES  (512u * 1024u)

#define BOTBOD_BBDV_CLIP_LOOP          (1u << 0)
/* 无缝闭环循环标记：尾帧为 F_{N-1}->F_0 差分帧，播完后画布已精确等于 F_0，循环直跳 start_frame+1 零关键帧卡顿 */
#define BOTBOD_BBDV_CLIP_SEAMLESS_LOOP (1u << 1)
/* 连续姿态轴标记：剪辑内全部帧为独立关键帧，按陀螺仪/物理倾角双向 60 FPS 任意随机寻帧（中位帧为正中 0°） */
#define BOTBOD_BBDV_CLIP_POSE_AXIS     (1u << 2)
/* 三段式起势/核心循环/收势标记：剪辑描述符偏移 +12 携带 loop_start_rel 与 loop_end_rel（16 字节布局零破坏） */
#define BOTBOD_BBDV_CLIP_THREE_STAGE   (1u << 3)
#define BOTBOD_BBDV_FRAME_KEYFRAME     (1u << 0)
/* BC1 4x4 块级差分超清流帧标记（4 色 RGB565 线性插值块，每 16 像素仅 8 字节，画质 >37.5 dB 且零沙斑） */
#define BOTBOD_BBDV_FRAME_BC1          (1u << 1)

/* 标准 BBDV01 剪辑槽位语义定义（0..6 兼容既有全部老角色，7..15 为活体精灵多变动作与互动扩展槽，16..23 预留） */
typedef enum {
    BOTBOD_BBDV_CLIP_IDLE = 0u,
    BOTBOD_BBDV_CLIP_WAKING = 1u,
    BOTBOD_BBDV_CLIP_WORKING = 2u,
    BOTBOD_BBDV_CLIP_SPEAKING = 3u,
    BOTBOD_BBDV_CLIP_APPROVAL = 4u,
    BOTBOD_BBDV_CLIP_CELEBRATE = 5u,
    BOTBOD_BBDV_CLIP_IDLE_BLINK = 6u,
    BOTBOD_BBDV_CLIP_IDLE_WAVE = 7u,
    BOTBOD_BBDV_CLIP_IDLE_CURIOUS = 8u,
    BOTBOD_BBDV_CLIP_IDLE_STRETCH = 9u,
    BOTBOD_BBDV_CLIP_IDLE_BOUNCE = 10u,
    BOTBOD_BBDV_CLIP_TOUCH_PET = 11u,
    BOTBOD_BBDV_CLIP_ALERT_STARTLE = 12u,
    BOTBOD_BBDV_CLIP_FLIP_DIZZY = 13u,
    BOTBOD_BBDV_CLIP_WORK_COFFEE = 14u,
    BOTBOD_BBDV_CLIP_WORK_PONDER = 15u,
} botbod_bbdv_clip_id_t;

typedef struct {
    uint16_t state_id;
    uint16_t flags;
    uint32_t start_frame;
    uint32_t frame_count;
    uint16_t loop_start_rel;
    uint16_t loop_end_rel;
} botbod_bbdv_clip_desc_t;

typedef struct {
    uint32_t data_offset;
    uint32_t data_bytes;
    uint32_t data_crc32;
    uint16_t flags;
    uint16_t dirty_x;
    uint16_t dirty_y;
    uint16_t dirty_w;
    uint16_t dirty_h;
} botbod_bbdv_frame_desc_t;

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
    botbod_bbdv_clip_desc_t clips[BOTBOD_BBDV_MAX_CLIPS];
} botbod_bbdv_header_t;

/* 抽象只读数据源回调（ESP32-S3 接 esp_partition_read，主机侧接内存缓冲或文件） */
typedef bool (*botbod_bbdv_read_fn)(uint32_t offset, void *dst, size_t len, void *user_ctx);

/* 可选双核总线礼让回调（真机 Core 0 解码期间遇 Core 1 显示拷贝时微秒级礼让 PSRAM） */
typedef void (*botbod_bbdv_yield_fn)(void);
void botbod_bbdv_set_yield_hook(botbod_bbdv_yield_fn fn);

/* 可选光栅追尾栅栏回调：原地解码写像素 [pos, pos+n) 前返回 Core 1 已读完的安全像素上限（返回 0 表示中止） */
typedef size_t (*botbod_bbdv_fence_fn)(size_t need_pos, void *ctx);
void botbod_bbdv_set_fence_hook(botbod_bbdv_fence_fn fn, void *ctx);

/* 校验并解析 64 字节容器头（含魔数、尺寸上限与头部 CRC32） */
bool botbod_bbdv_parse_header(const uint8_t header_buf[BOTBOD_BBDV_HEADER_BYTES],
                              botbod_bbdv_header_t *out_hdr);

/* 通过只读回调完整解析头部、剪辑表并校验索引表 CRC32，同时可选将帧索引表加载至调用方缓冲 */
bool botbod_bbdv_open(botbod_bbdv_read_fn read_fn, void *user_ctx,
                      size_t source_size,
                      botbod_bbdv_header_t *out_hdr,
                      botbod_bbdv_frame_desc_t *out_frames,
                      size_t max_frames);

/* 按状态 ID 精确查找对应剪辑描述（找不到时返回 NULL） */
const botbod_bbdv_clip_desc_t *botbod_bbdv_find_clip_exact(const botbod_bbdv_header_t *hdr,
                                                           uint16_t state_id);

/* 按状态 ID 查找对应剪辑描述（找不到时回退到第 0 个剪辑） */
const botbod_bbdv_clip_desc_t *botbod_bbdv_find_clip(const botbod_bbdv_header_t *hdr,
                                                     uint16_t state_id);

/*
 * 微秒级解码单帧至 466x466 RGB565_LE 帧缓冲（兼容像素差分帧与 BC1 4x4 块级超清流帧）：
 * - BOTBOD_BBDV_FRAME_KEYFRAME：跳过区间写入纯黑 0x0000，输出完整画面；
 * - 否则：跳过区间保留原画布，仅增量覆写变化像素/块；
 * - BOTBOD_BBDV_FRAME_BC1：使用 4x4 块级 4 色 RGB565 极速解码器；
 * - 若 verify_crc == true，解码前先核对 payload CRC32。
 */
bool botbod_bbdv_decode_frame_ex(const uint8_t *payload, size_t payload_bytes,
                                 uint16_t frame_flags, bool verify_crc, uint32_t expected_crc,
                                 uint16_t *dst_rgb565, uint16_t width, uint16_t height);

/* 兼容旧接口：解码单帧（关键帧或差分像素帧）至 466x466 RGB565_LE 帧缓冲 */
bool botbod_bbdv_decode_frame(const uint8_t *payload, size_t payload_bytes,
                              bool is_keyframe, bool verify_crc, uint32_t expected_crc,
                              uint16_t *dst_rgb565, uint16_t width, uint16_t height);

#ifdef __cplusplus
}
#endif
