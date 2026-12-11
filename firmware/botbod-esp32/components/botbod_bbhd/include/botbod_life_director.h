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
    bool override_is_speech_cue;
    int64_t override_started_ms;

    /* 物理互动冷却与连招历史 */
    int64_t last_interact_ms;
    int64_t last_pet_ms;
    uint8_t pet_combo_count;
    uint16_t last_pet_clip;
    int64_t last_startle_ms;
    uint8_t last_startle_reason;
    int64_t last_speech_cue_ms;
    uint8_t speech_emotion;
    uint8_t speech_pace;
    uint16_t last_base_state;

    /* 统计遥测（供串口诊断与单元测试核验多样性） */
    uint32_t total_blinks;
    uint32_t double_blinks;
    uint32_t idle_act_count;
    uint32_t work_sub_count;
    uint32_t pet_count;
    uint32_t startle_count;
    uint32_t flip_count;
    uint32_t speech_cue_count;
    uint32_t clip_play_counts[BOTBOD_BBDV_MAX_CLIPS];
} botbod_life_director_t;

/* 语境情绪与起手手势（由中枢 avatar.cue 驱动或自动语义推断） */
typedef enum {
    BOTBOD_EMO_NEUTRAL = 0u,
    BOTBOD_EMO_HAPPY = 1u,
    BOTBOD_EMO_EXCITED = 2u,
    BOTBOD_EMO_CURIOUS = 3u,
    BOTBOD_EMO_THINKING = 4u,
    BOTBOD_EMO_SHY = 5u,
    BOTBOD_EMO_SURPRISED = 6u,
    BOTBOD_EMO_ALERT = 7u,
    BOTBOD_EMO_COMFORT = 8u,
} botbod_speech_emotion_t;

typedef enum {
    BOTBOD_GEST_NONE = 0u,
    BOTBOD_GEST_WAVE = 1u,
    BOTBOD_GEST_CELEBRATE = 2u,
    BOTBOD_GEST_CURIOUS = 3u,
    BOTBOD_GEST_STRETCH = 4u,
    BOTBOD_GEST_BOUNCE = 5u,
    BOTBOD_GEST_PET = 6u,
    BOTBOD_GEST_STARTLE = 7u,
    BOTBOD_GEST_PONDER = 8u,
    BOTBOD_GEST_BLINK = 9u,
} botbod_speech_gesture_t;

typedef enum {
    BOTBOD_PACE_CALM = 0u,
    BOTBOD_PACE_NORMAL = 1u,
    BOTBOD_PACE_LIVELY = 2u,
} botbod_speech_pace_t;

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

/* 返回当前覆盖动作是否源自语境播报起手反应（允许循环类降级剪辑播完 1 圈自动收尾） */
bool botbod_life_director_override_is_speech_cue(const botbod_life_director_t *d);

/* 语境驱动：收到中枢 avatar.cue 时按当前剪辑能力选定起手表情反应（自动兼容 8 剪辑与 16 剪辑包） */
bool botbod_life_director_on_speech_cue(botbod_life_director_t *d,
                                        uint8_t emotion,
                                        uint8_t gesture,
                                        uint8_t pace,
                                        int64_t now_ms,
                                        uint16_t *out_clip);

/* 字符串解析辅助：将 avatar.cue 字段映射为标准枚举值 */
uint8_t botbod_life_director_parse_emotion(const char *s);
uint8_t botbod_life_director_parse_gesture(const char *s);
uint8_t botbod_life_director_parse_pace(const char *s);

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

/*
 * 默认待机「清晰实体呼吸 + 枢纽静息留白」步进调度器（纯 C11、零分配、彻底零虚影）：
 * - 不再对帧间做半透明线性像素插值（杜绝高对比条纹衫/轮廓拖出双影虚影）；
 * - 按剪辑实际有效帧数与容器帧率，将短循环待机（如 65 帧 1.07s、97 帧 1.60s）
 *   保持 1:1 清晰 60 FPS 实体起伏，同时在逐像素对齐的正中枢纽帧 F_0 自动补足静息留白，
 *   使完整呼吸节律稳定落在 3.60s/圈（59.3Hz 真机约 3.64s），并让 56%~70% 待机时间
 *   直接停在枢纽帧 F_0 上，实现语音/摸头/眨眼 0 延迟、0 叠化、0 虚影无缝起势；
 * - 若待机素材原速已 >= 3.4s/圈，自动保持原速连续播放不做额外留白。
 */
#define BOTBOD_IDLE_TARGET_CYCLE_MS 3600u
#define BOTBOD_IDLE_MIN_CYCLE_MS    3400u

typedef struct {
    uint32_t cycle_steps;        /* 一圈唯一源步数（SEAMLESS_LOOP 为 frame_count-1，否则 frame_count） */
    uint32_t target_cycle_ticks; /* 目标单圈输出显示帧数（60fps 下为 216 帧） */
    uint32_t hold_ticks;         /* 每圈在枢纽帧 F_0 安稳静息留白的显示拍数 */
    uint32_t hold_rem;           /* 当前枢纽静息留白剩余拍数 */
    uint32_t cycle_ms;           /* 折算单圈名义周期（毫秒） */
    uint32_t hold_ms;            /* 单圈枢纽静息留白名义时长（毫秒） */
    bool active;                 /* 是否启用枢纽静息留白节律 */
    bool in_hub_hold;            /* 当前是否正稳停于枢纽帧 F_0 静息留白期 */
} botbod_idle_pacer_t;

/* 初始化待机枢纽留白步进器（支持 60fps/30fps 与无缝闭环/普通循环剪辑） */
void botbod_idle_pacer_init(botbod_idle_pacer_t *p,
                            uint32_t clip_frame_count,
                            bool seamless_loop,
                            uint16_t clip_fps);

/* 重置当前循环相位进入完整枢纽静息留白期（用于动作结束平滑落回 F_0） */
void botbod_idle_pacer_reset_cycle(botbod_idle_pacer_t *p);

/* 一轮清晰呼吸起伏抵达尾帧 F_0 后进入下一轮完整静息留白 */
void botbod_idle_pacer_enter_hub_hold(botbod_idle_pacer_t *p);

/*
 * 推进 1 个显示周期：
 * - 返回 false：处于枢纽帧 F_0 静息留白期（零解码纯单槽复用前端帧），*out_w32 恒为 32；
 * - 返回 true：离开留白期并按原速 60 FPS 推进下一清晰实体帧，*out_w32 恒为 32。
 */
bool botbod_idle_pacer_next_tick(botbod_idle_pacer_t *p, uint8_t *out_w32);

/* 返回当前是否稳停于枢纽帧 F_0 静息留白期 */
bool botbod_idle_pacer_in_hub_hold(const botbod_idle_pacer_t *p);

/* 兼容查询：零虚影单槽模式恒无帧间半透明混色中间态，恒返回 false */
bool botbod_idle_pacer_in_mid_blend(const botbod_idle_pacer_t *p);

/* 兼容查询：零虚影单槽模式恒输出纯净单槽整帧，恒返回 32 */
uint8_t botbod_idle_pacer_current_w32(const botbod_idle_pacer_t *p);

/* 计算同步回退路径下每个待机源帧的步进毫秒间隔 */
uint32_t botbod_idle_pacer_step_interval_ms(uint32_t clip_frame_count,
                                            bool seamless_loop,
                                            uint16_t clip_fps);

/*
 * 说话态「声画包络同步 + 从容语速」步进调度器（纯 C11、零分配、彻底零虚影）：
 * - 解决 61 帧说话循环在 60 FPS 下 1 秒狂抽的问题，按实时音频音量包络与语境节奏档位
 *   以清晰整数源帧稳态推进（约 1.6~2.6 秒/圈）；
 * - 句间换气/静音超过 180 ms 且抵达枢纽首帧 F_0 时自动安稳停稳，不再空嘴瞎比划；
 * - 同步输出一阶低通平滑的轻量声强垂直韵律（<= 1.5 px），出声生动、静音归零。
 */
typedef struct {
    uint8_t pace;              /* 0=calm, 1=normal, 2=lively */
    uint32_t phase_q8;         /* Q8 相位累加器，满 256 推进 1 个清晰整数源帧 */
    uint32_t silence_ms;       /* 连续低于阈值的静音毫秒累计 */
    uint32_t loop_pause_ms;    /* 每完成一圈后的自然呼吸短停顿剩余毫秒 */
    bool speaking_voiced;      /* 经施密特滞回滤波后的当前是否有声状态 */
    bool holding_at_hub;       /* 当前是否因静音/呼吸停顿稳停于枢纽帧 F_0 */
    float env_smooth;          /* 一阶平滑音频包络 (0.0 ~ 1.0) */
    uint32_t voice_phase_ms;   /* 声强微韵律相位毫秒计数 */
} botbod_speak_pacer_t;

void botbod_speak_pacer_init(botbod_speak_pacer_t *p, uint8_t pace);
void botbod_speak_pacer_reset(botbod_speak_pacer_t *p);
void botbod_speak_pacer_set_pace(botbod_speak_pacer_t *p, uint8_t pace);
void botbod_speak_pacer_on_loop_end(botbod_speak_pacer_t *p);

/*
 * 推进 1 个显示拍（约 16~28 ms）：
 * - 返回 true：应前进 1 个源帧（清晰单槽整数帧）；
 * - 返回 false：保持当前清晰帧（静音停稳于枢纽帧或舒缓降速等待），零像素混色虚影。
 */
bool botbod_speak_pacer_next_tick(botbod_speak_pacer_t *p,
                                  uint32_t dt_ms,
                                  float audio_level,
                                  bool audio_playing,
                                  bool at_hub_frame);

/* 返回当前声强微韵律垂直位移（Q8 亚像素，幅度严格 <= 1.5 px，静音平滑归零） */
int botbod_speak_pacer_get_voice_offset_q8(const botbod_speak_pacer_t *p);

#ifdef __cplusplus
}
#endif
