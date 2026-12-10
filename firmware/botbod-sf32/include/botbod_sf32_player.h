/*
 * Copyright (c) BotBod Contributors
 * BotBod SF32LB52 60 FPS 角色播控引擎（三段式无缝衔接、双槽 8 帧叠化、微呼吸、眨眼、连招与翻转彩蛋）
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include "botbod_bbdv_codec.h"

#include <stdbool.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define BOTBOD_SF32_XFADE_FRAMES 8u

/* 对外输出的渲染快照：由显示层用 EPIC 硬件 2D 或双槽混合推屏 */
typedef struct {
    bool valid;
    bool slot_updated;      /* 本步是否有新帧解码写入当前槽位 */
    bool full_redraw;       /* 是否需要刷新全画面 */
    uint8_t front_slot;     /* 主画面槽位索引（0 或 1） */
    int16_t front_off_y_px; /* 主画面呼吸偏移（整像素） */
    int32_t front_off_y_q8; /* 主画面亚像素呼吸偏移（Q8） */
    int8_t blend_slot;      /* 叠化旧槽索引（-1 表示无叠化） */
    int16_t blend_off_y_px; /* 叠化旧槽偏移 */
    uint8_t blend_w32;      /* 新槽混合权重 1..32（32 表示纯新槽） */
    uint16_t active_state;  /* 当前播放状态（0=idle,1..4=活跃态,5=欢呼,6=眨眼） */
    uint32_t active_frame;  /* 当前全局帧号 */
    uint8_t combo_stage;    /* 当前连招阶段（0..4） */
    bool tap_fx_active;     /* 指尖触控波纹特效是否激活 */
    int16_t tap_x;
    int16_t tap_y;
    uint32_t tap_age_ms;
} botbod_sf32_render_out_t;

typedef struct {
    const uint8_t *xip_base;
    size_t xip_size;
    botbod_sf32_bbdv_header_t hdr;
    botbod_sf32_bbdv_frame_t *frames;
    size_t max_frames;
    bool ready;

    uint16_t *slots[2];
    uint16_t slot_w;
    uint16_t slot_h;
    uint16_t slot_stride;
    uint32_t slot_fidx[2];
    uint8_t front_slot;

    uint8_t mood_state;
    bool approval_override;
    bool demo_mode;
    int64_t demo_start_ms;

    uint16_t active_state;
    uint32_t cur_frame;
    uint16_t oneshot_done_state;
    bool need_keyframe;

    bool exiting_to_outro;
    uint16_t queued_state;

    bool blink_active;
    int64_t next_blink_ms;
    uint32_t blink_rng;

    /* 8 帧双槽实时叠化状态 */
    bool xfade_active;
    uint8_t xfade_step;
    uint8_t xfade_old_slot;
    int32_t xfade_old_off_y_q8;

    /* 连续零跳变微呼吸与收尾余韵 */
    int32_t breath_cur_q8;
    int64_t breath_phase_start_ms;
    bool breath_in_idle;
    int64_t breath_decay_start_ms;
    int32_t breath_decay_from_q8;
    int64_t afterglow_start_ms;
    uint16_t last_major_state;

    /* 点击连招与 180°/360° 翻转彩蛋 */
    uint32_t interrupt_seq;
    uint32_t seen_interrupt_seq;
    int64_t flip_fx_start_ms;
    int16_t tap_x;
    int16_t tap_y;
    int64_t tap_ts_ms;
    uint8_t combo_stage;
    int64_t combo_ts_ms;

    /* 统计遥测 */
    uint32_t decoded_frames;
    uint32_t skipped_frames;
} botbod_sf32_player_t;

bool botbod_sf32_player_init(botbod_sf32_player_t *pl,
                             const uint8_t *xip_base, size_t xip_size,
                             botbod_sf32_bbdv_frame_t *frame_table_buf, size_t max_frames,
                             uint16_t *slot0_rgb565, uint16_t *slot1_rgb565,
                             uint16_t slot_stride_px, int64_t now_ms);

void botbod_sf32_player_set_mood(botbod_sf32_player_t *pl, uint8_t mood_state);
void botbod_sf32_player_set_demo(botbod_sf32_player_t *pl, bool enabled, int64_t now_ms);
void botbod_sf32_player_set_approval(botbod_sf32_player_t *pl, bool active);
void botbod_sf32_player_trigger_tap(botbod_sf32_player_t *pl, int16_t x, int16_t y, int64_t now_ms);
void botbod_sf32_player_trigger_flip_fx(botbod_sf32_player_t *pl, int64_t now_ms);

/* 推进 1 个 60 FPS 渲染节拍，按需解码下一帧并生成显示层渲染快照 */
bool botbod_sf32_player_step(botbod_sf32_player_t *pl, int64_t now_ms,
                             botbod_sf32_render_out_t *out);

/*
 * 极速双槽 RGB565 5-bit 线性叠化（支持主机测试与无 EPIC 路径）：
 * dst = old * (32 - w32) / 32 + cur * w32 / 32，支持上下带呼吸偏移对齐合成到目标画布。
 */
void botbod_sf32_blend_rgb565_rows(uint16_t *dst_fb, uint16_t dst_w, uint16_t dst_h,
                                   uint16_t dst_x0, int16_t dst_y_center,
                                   const uint16_t *cur_slot, int16_t cur_off_y,
                                   const uint16_t *old_slot, int16_t old_off_y,
                                   uint16_t src_w, uint16_t src_h, uint16_t src_stride,
                                   uint8_t w32);

#ifdef __cplusplus
}
#endif
