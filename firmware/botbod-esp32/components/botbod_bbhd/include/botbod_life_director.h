/*
 * Copyright (c) BotBod Contributors
 * BotBod 活体精灵「生命行为导演状态机」纯 C11 核心引擎
 *
 * 设计要点：
 * - 零动态内存分配、零平台耦合，支持 ESP32-S3 固件直接运行与主机侧 C11+ASan/UBSan 确定性/统计回归；
 * - 兼容 7 态既有老角色包（自动降级保持原逻辑零回归）与 14~24 槽位活体精灵扩展包；
 * - 驱动安静微呼吸基座、泊松非均匀单眨/双连眨、冷却防重复与空闲时长演化的破待机小动作池、
 *   多通道物理互动反馈（轻摸/揉脸、声响/晃动惊觉、180°/360° 翻转眩晕回神）以及工作态无痕子动作插播。
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include "botbod_bbdv.h"

#include <stdbool.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define BOTBOD_DIRECTOR_NONE 0xFFFFu

/* 物理惊觉来源类型 */
typedef enum {
    BOTBOD_STARTLE_NONE = 0u,
    BOTBOD_STARTLE_SHAKE = 1u,
    BOTBOD_STARTLE_SOUND = 2u,
    BOTBOD_STARTLE_MANUAL = 3u,
} botbod_startle_reason_t;

/* 行为覆盖优先级（数字越大优先级越高，可打断低优先级动作） */
typedef enum {
    BOTBOD_DIR_PRIO_NONE = 0u,
    BOTBOD_DIR_PRIO_SPONTANEOUS = 1u, /* 眨眼 / 破待机小动作 / 工作态插播 */
    BOTBOD_DIR_PRIO_PET = 2u,         /* 主页轻摸 / 揉脸触控 */
    BOTBOD_DIR_PRIO_STARTLE = 3u,     /* 声响 / 机身晃动惊觉 */
    BOTBOD_DIR_PRIO_FLIP = 4u,        /* 180°/360° 陀螺仪翻转眩晕 */
    BOTBOD_DIR_PRIO_MANUAL = 5u,      /* 调试显式强制点播 */
} botbod_director_prio_t;

typedef struct {
    uint32_t available_clip_mask;
    bool idle_is_pose_axis;
    uint32_t rng_state;

    /* 眨眼与双连眨排程 */
    int64_t next_blink_ms;
    bool double_blink_pending;

    /* 待机与破待机小动作池状态 */
    int64_t idle_since_ms;
    int64_t next_idle_act_ms;
    uint16_t last_idle_clips[2];
    int64_t clip_last_played_ms[BOTBOD_BBDV_MAX_CLIPS];

    /* 工作态无痕子动作插播状态 */
    uint32_t work_loop_count;
    uint32_t next_work_sub_loops;
    uint16_t last_work_sub_clip;

    /* 当前单次导演覆盖动作 */
    uint16_t active_override_clip;
    uint8_t override_priority;
    bool override_from_working;
    int64_t override_started_ms;

    /* 物理互动冷却与连招历史 */
    int64_t last_interact_ms;
    int64_t last_pet_ms;
    uint8_t pet_combo_count;
    uint16_t last_pet_clip;
    int64_t last_startle_ms;
    uint8_t last_startle_reason;
    uint16_t last_base_state;

    /* 统计遥测（供串口诊断与单元测试核验多样性） */
    uint32_t total_blinks;
    uint32_t double_blinks;
    uint32_t idle_act_count;
    uint32_t work_sub_count;
    uint32_t pet_count;
    uint32_t startle_count;
    uint32_t flip_count;
    uint32_t clip_play_counts[BOTBOD_BBDV_MAX_CLIPS];
} botbod_life_director_t;

/* 初始化导演状态机（按实际 BBDV 剪辑掩码自动判定是否启用活体扩展行为） */
void botbod_life_director_init(botbod_life_director_t *d,
                               uint32_t available_clip_mask,
                               bool idle_is_pose_axis,
                               uint32_t seed,
                               int64_t now_ms);

/* 返回当前媒体包是否具备扩展活体动作槽位（state_id >= 7） */
bool botbod_life_director_is_enhanced(const botbod_life_director_t *d);

/* 查询指定槽位是否存在于当前媒体包 */
bool botbod_life_director_has_clip(const botbod_life_director_t *d, uint16_t clip_id);

/* 外部基础状态变更通知（0=idle, 1=waking, 2=working, 3=speaking, 4=approval, 5=celebrate） */
void botbod_life_director_on_base_state(botbod_life_director_t *d,
                                        uint16_t base_state,
                                        int64_t now_ms);

/* 物理互动：主页轻摸或揉脸触控（返回 true 表示导演已选定立即响应的扩展/组合槽位） */
bool botbod_life_director_on_pet(botbod_life_director_t *d,
                                 bool is_rub,
                                 int64_t now_ms,
                                 uint16_t *out_clip);

/* 物理互动：声响或机身晃动惊觉（带冷却防误触，返回 true 表示已排入惊觉槽位） */
bool botbod_life_director_on_startle(botbod_life_director_t *d,
                                     uint8_t reason,
                                     int64_t now_ms,
                                     uint16_t *out_clip);

/* 物理互动：180°/360° 陀螺仪翻转（有 flip_dizzy 槽位时返回 true 并排入眩晕回神动作） */
bool botbod_life_director_on_flip(botbod_life_director_t *d,
                                  int64_t now_ms,
                                  uint16_t *out_clip);

/* 调试点播：强制触发指定槽位（仅对已存在槽位生效） */
bool botbod_life_director_force_clip(botbod_life_director_t *d,
                                     uint16_t clip_id,
                                     int64_t now_ms);

/* 清空当前活跃导演覆盖动作（例如紧急审批、切页、切外观或演示接管时） */
void botbod_life_director_clear_override(botbod_life_director_t *d, int64_t now_ms);

/* 获取当前待执行的活跃覆盖槽位（无覆盖时返回 BOTBOD_DIRECTOR_NONE） */
uint16_t botbod_life_director_peek_override(const botbod_life_director_t *d);

/* 返回当前覆盖动作是否源自工作态无痕插播 */
bool botbod_life_director_override_is_work_sub(const botbod_life_director_t *d);

/*
 * 待机枢纽边界决策：在 idle 循环回到首/尾枢纽帧时调用，决定下一段是继续微呼吸(0)、
 * 触发自然单眨/双连眨(6)，还是从破待机小动作池(7..10)按动态权重与冷却抽取一个变化动作。
 */
uint16_t botbod_life_director_on_idle_boundary(botbod_life_director_t *d,
                                               int64_t now_ms,
                                               bool allow_spontaneous);

/*
 * 工作态核心循环尾帧决策：在 working 三段式核心循环播至 loop_end_rel 且无退场意图时调用，
 * 决定继续敲电脑(2)还是无痕插播工作子动作（14 喝咖啡 / 15 思索灵感）。
 */
uint16_t botbod_life_director_on_working_loop_end(botbod_life_director_t *d,
                                                  int64_t now_ms,
                                                  bool allow_spontaneous);

/* 单次覆盖剪辑播完末帧时回调，用于更新冷却账本、双连眨二段与收尾余韵眨眼排程 */
void botbod_life_director_on_clip_finished(botbod_life_director_t *d,
                                           uint16_t clip_id,
                                           int64_t now_ms);

#ifdef __cplusplus
}
#endif
