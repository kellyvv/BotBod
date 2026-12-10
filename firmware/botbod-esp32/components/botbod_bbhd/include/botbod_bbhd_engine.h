/*
 * Copyright (c) BotBod Contributors
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 */

#pragma once

/*
 * BotBod BBHD01「466x466 点对点视网膜超清底图 + 30 FPS 局部热区丝滑引擎」
 *
 * 设计目标：
 * - 彻底绕开 ESP32-S3 全屏 H.264 软解 7..15 FPS 的算力瓶颈；
 * - 基准底图与各微表情局部热区均以 466x466 原生视网膜分辨率静态 WebP 存盘，
 *   开机一次性解压至 8 MB 八线 PSRAM；
 * - 运行期仅对脏矩形做最小化 memcpy 复原与热区覆写，并叠加 30 FPS 实时程序化
 *   星核呼吸光晕、实时音频对口型、旋转金光魔法星环与绽放星尘粒子，单帧纯 CPU
 *   耗时低于 2 ms，通话与倾听期间全程 30 FPS 不断帧。
 */

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define BOTBOD_BBHD_MAGIC "BBHD01\0"
#define BOTBOD_BBHD_MAGIC_LEN 8u
#define BOTBOD_BBHD_HEADER_BYTES 64u
#define BOTBOD_BBHD_LAYER_HDR_BYTES 24u
#define BOTBOD_BBHD_MAX_PACK_BYTES (1024u * 1024u)
#define BOTBOD_BBHD_MAX_EDGE 466u
#define BOTBOD_BBHD_MAX_LAYERS 16u
#define BOTBOD_BBHD_MAX_FPS 60u

/* 热区图层标识（对应 Starling 全部解剖学微表情与状态基底） */
typedef enum {
    BOTBOD_BBHD_LAYER_BASE_MASTER = 0,
    BOTBOD_BBHD_LAYER_BASE_WAKING = 1,
    BOTBOD_BBHD_LAYER_SMILE_DEEP = 2,
    BOTBOD_BBHD_LAYER_BLINK_HALF = 3,
    BOTBOD_BBHD_LAYER_BLINK = 4,
    BOTBOD_BBHD_LAYER_WORK_LEFT = 5,
    BOTBOD_BBHD_LAYER_WORK_RIGHT = 6,
    BOTBOD_BBHD_LAYER_SPEAK_OH = 7,
    BOTBOD_BBHD_LAYER_SPEAK_AH = 8,
    BOTBOD_BBHD_LAYER_APPROVAL = 9,
    BOTBOD_BBHD_LAYER_CELEBRATE = 10,
    BOTBOD_BBHD_LAYER_WAKING_BLINK_HALF = 11,
    BOTBOD_BBHD_LAYER_WAKING_BLINK = 12,
    BOTBOD_BBHD_LAYER_COUNT = 13
} botbod_bbhd_layer_id_t;

#define BOTBOD_BBHD_FLAG_BASE_FULL (1u << 0)

/* 与 botbod_motion_clip_t 对齐的 6 态演艺模式 */
typedef enum {
    BOTBOD_BBHD_STATE_IDLE = 0,
    BOTBOD_BBHD_STATE_WAKING = 1,
    BOTBOD_BBHD_STATE_WORKING = 2,
    BOTBOD_BBHD_STATE_SPEAKING = 3,
    BOTBOD_BBHD_STATE_APPROVAL = 4,
    BOTBOD_BBHD_STATE_CELEBRATE = 5,
    BOTBOD_BBHD_STATE_COUNT = 6
} botbod_bbhd_state_t;

typedef struct {
    uint16_t layer_id;
    uint16_t flags;
    uint16_t x;
    uint16_t y;
    uint16_t w;
    uint16_t h;
    uint32_t webp_offset;
    uint32_t webp_bytes;
    uint32_t webp_crc32;
} botbod_bbhd_layer_desc_t;

typedef struct {
    const uint8_t *data;
    size_t size;
    uint16_t width;
    uint16_t height;
    uint16_t fps;
    uint16_t layer_count;
    uint32_t coverage;
    uint8_t source_sha256[32];
    botbod_bbhd_layer_desc_t layers[BOTBOD_BBHD_MAX_LAYERS];
} botbod_bbhd_pack_t;

typedef struct {
    uint16_t x;
    uint16_t y;
    uint16_t w;
    uint16_t h;
    uint16_t *rgb565; /* 已解码的紧凑 RGB565 缓冲（尺寸 w * h） */
} botbod_bbhd_decoded_layer_t;

typedef struct {
    uint16_t x0;
    uint16_t y0;
    uint16_t x1;
    uint16_t y1;
    bool valid;
} botbod_bbhd_rect_t;

/* 实时驱动姿态（30 FPS 逐帧输入） */
typedef struct {
    botbod_bbhd_state_t state;
    uint32_t time_ms;      /* 全局单调毫秒时间戳 */
    uint32_t state_ms;     /* 当前状态持续毫秒数 */
    float audio_level;     /* 0..1 实时语音/麦克风能量 */
    bool speaking_live;    /* true 表示真实音频驱动口型，false 表示静音字幕或预览节奏 */
    float happy;           /* 0..1 抚摸/轻拍反馈 */
} botbod_bbhd_pose_t;

/* 每一路可独立持有的 466x466 缓冲双轨脏矩形追踪器 */
typedef struct {
    uint16_t width;
    uint16_t height;
    uint16_t fps;
    uint8_t active_base_idx; /* 当前帧缓存的基准底图（0=MASTER, 1=WAKING） */
    bool base_seeded;        /* 该帧缓存是否已拷贝过整张基准底图 */
    uint32_t face_sig;       /* 当前静态面部热区签名（相同时免重绘整张脸） */
    botbod_bbhd_rect_t dirty;        /* 总脏区包络（兼容旧接口） */
    botbod_bbhd_rect_t face_dirty;   /* 仅静态面部/姿态热区包络 */
    botbod_bbhd_rect_t fx_dirty;     /* 仅 60 FPS 星核/星环/星尘动态光效包络 */
    botbod_bbhd_rect_t eye_fx_dirty; /* 独立的眼部高光微脏区（避免与胸口星核合并成 156KB 巨框） */
    uint8_t prev_single_layer;       /* 上帧若仅绘制单层面部热区则记录其层号，否则 0xFF */
} botbod_bbhd_surface_state_t;

/* 外部注入的 WebP -> RGB565 解码回调（ESP32 上对接 avatar_webp_decode，主机侧对接测试或 Pillow/libwebp） */
typedef bool (*botbod_bbhd_webp_decode_fn)(const uint8_t *webp_data,
                                           size_t webp_bytes,
                                           uint16_t expected_w,
                                           uint16_t expected_h,
                                           uint16_t **out_rgb565,
                                           void *user_ctx);
typedef void (*botbod_bbhd_buffer_free_fn)(uint16_t *buf, void *user_ctx);

/* 整套图层集与按需热缓存控制器（只读共享给双缓冲表面） */
typedef struct {
    uint16_t width;
    uint16_t height;
    uint16_t fps;
    uint32_t coverage;
    botbod_bbhd_decoded_layer_t layers[BOTBOD_BBHD_LAYER_COUNT];
    bool loaded;
    /* 按需热缓存字段（适配 8 MB PSRAM 实板，任意状态活跃图层 <= 800 KB） */
    bool on_demand;
    const botbod_bbhd_pack_t *pack;
    botbod_bbhd_webp_decode_fn decode_fn;
    botbod_bbhd_buffer_free_fn free_fn;
    void *user_ctx;
    size_t cache_budget_bytes;
    size_t cache_used_bytes;
    /* 30 FPS 说话平滑包络状态 */
    float smooth_level;
    uint32_t quiet_ms;
    bool heard_voice;
    uint32_t last_time_ms;
    botbod_bbhd_state_t last_state;
} botbod_bbhd_engine_t;

/* 计算标准 IEEE CRC32 */
uint32_t botbod_bbhd_crc32(const void *data, size_t size);

/* 快速检测是否为 BBHD01 容器魔数 */
bool botbod_bbhd_is_magic(const uint8_t *data, size_t size);

/* 完整校验并解析 BBHD01 二进制容器（含头部 CRC、载荷 CRC、逐层边界与 CRC） */
bool botbod_bbhd_parse_pack(const uint8_t *data, size_t size,
                            botbod_bbhd_pack_t *out);

/* 使用回调将 BBHD01 全部图层一次性解码驻留至引擎（失败时自动回滚释放） */
bool botbod_bbhd_engine_load(botbod_bbhd_engine_t *eng,
                             const botbod_bbhd_pack_t *pack,
                             botbod_bbhd_webp_decode_fn decode_fn,
                             botbod_bbhd_buffer_free_fn free_fn,
                             void *user_ctx);

/* 绑定 BBHD01 容器为按状态按需热缓存模式：仅在预算内驻留当前状态所需热区，
 * 超出 cache_budget_bytes 时自动淘汰非活跃热区，显著降低 PSRAM 峰值并秒出首帧。 */
bool botbod_bbhd_engine_attach(botbod_bbhd_engine_t *eng,
                               const botbod_bbhd_pack_t *pack,
                               botbod_bbhd_webp_decode_fn decode_fn,
                               botbod_bbhd_buffer_free_fn free_fn,
                               void *user_ctx, size_t cache_budget_bytes);

/* 确保指定状态所需图层全部就绪（按需模式自动淘汰非当前状态图层并解码缺口） */
bool botbod_bbhd_engine_prepare_state(botbod_bbhd_engine_t *eng,
                                      botbod_bbhd_state_t state);

/* 释放引擎中全部已解码图层缓冲 */
void botbod_bbhd_engine_unload(botbod_bbhd_engine_t *eng,
                               botbod_bbhd_buffer_free_fn free_fn,
                               void *user_ctx);

/* 重置单个 466x466 帧表面的脏区追踪状态（强制下次写入重新铺底） */
void botbod_bbhd_surface_reset(botbod_bbhd_surface_state_t *surf,
                               uint16_t width, uint16_t height, uint16_t fps);

/* 可选双核总线礼让钩子：双缓冲并行渲染写 PSRAM 时按行自动礼让 Core 1 显示条带读取 */
typedef void (*botbod_bbhd_yield_fn)(void);
void botbod_bbhd_set_yield_hook(botbod_bbhd_yield_fn hook);

/*
 * 渲染单帧至 466x466 RGB565 目标缓冲：
 * - 自动维护脏矩形最小化恢复，仅覆盖变化热区并叠加 60 FPS 程序化星核/星环/星尘/声波光效；
 * - 可同时输出建议的垂直呼吸整图整数行偏移 out_offset_y（点对点零缩放，保持视网膜锐利度）。
 */
bool botbod_bbhd_engine_render_frame(botbod_bbhd_engine_t *eng,
                                     botbod_bbhd_surface_state_t *surf,
                                     uint16_t *dst_rgb565,
                                     const botbod_bbhd_pose_t *pose,
                                     int *out_offset_y);

/* 60 FPS 指尖魔法互动与连招扩展状态（独立结构体，100% 保持原有 ABI 与 ctypes 兼容） */
typedef struct {
    bool tap_active;          /* 是否存在活跃的指尖星芒粒子涟漪 */
    uint16_t tap_x;           /* 触点 X 坐标（0..465） */
    uint16_t tap_y;           /* 触点 Y 坐标（0..465） */
    uint32_t tap_age_ms;      /* 距上次轻点经过的毫秒数（< 750 ms 有效） */
    uint8_t combo_stage;      /* 0=无, 1=暖粉腮红深笑, 2=好奇左右打量, 3=月牙弯眼大笑弹跳, 4=双层金色魔法星环爆发 */
    uint32_t combo_age_ms;    /* 当前连招阶段持续毫秒数 */
} botbod_bbhd_interact_t;

/* 扩展版 60 FPS 渲染接口：叠加指尖星芒涟漪与多段互动连招 */
bool botbod_bbhd_engine_render_frame_ex(botbod_bbhd_engine_t *eng,
                                        botbod_bbhd_surface_state_t *surf,
                                        uint16_t *dst_rgb565,
                                        const botbod_bbhd_pose_t *pose,
                                        const botbod_bbhd_interact_t *interact,
                                        int *out_offset_y);

/* 扩展版 60 FPS 全连续亚像素渲染接口：输出 8 位定点垂直呼吸偏移 out_offset_y_q8（256 = 1.0 px） */
bool botbod_bbhd_engine_render_frame_q8(botbod_bbhd_engine_t *eng,
                                        botbod_bbhd_surface_state_t *surf,
                                        uint16_t *dst_rgb565,
                                        const botbod_bbhd_pose_t *pose,
                                        const botbod_bbhd_interact_t *interact,
                                        int *out_offset_y_q8);

#ifdef __cplusplus
}
#endif
