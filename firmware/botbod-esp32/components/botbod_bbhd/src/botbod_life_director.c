/*
 * Copyright (c) BotBod Contributors
 * BotBod 活体精灵「生命行为导演状态机」纯 C11 实现
 * SPDX-License-Identifier: Apache-2.0
 */

#include "botbod_life_director.h"

#include <string.h>

static uint32_t dir_next_u32(botbod_life_director_t *d) {
    uint32_t x = d->rng_state;
    if (x == 0u) {
        x = 0x6D2B79F5u;
    }
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    d->rng_state = x;
    return x;
}

static uint32_t dir_rand_range(botbod_life_director_t *d, uint32_t lo, uint32_t hi) {
    if (hi <= lo) {
        return lo;
    }
    return lo + (dir_next_u32(d) % (hi - lo + 1u));
}

/* 近似泊松/非均匀间隔采样：3.2 ~ 7.2 秒疏朗自然眨眼，保留克制安静的桌面陪伴节律 */
static int64_t dir_sample_blink_interval_ms(botbod_life_director_t *d) {
    uint32_t r = dir_next_u32(d) % 100u;
    if (r < 20u) {
        return (int64_t)dir_rand_range(d, 3200u, 4200u);
    }
    if (r < 78u) {
        return (int64_t)dir_rand_range(d, 4200u, 5800u);
    }
    return (int64_t)dir_rand_range(d, 5800u, 7200u);
}

static int64_t dir_sample_idle_act_interval_ms(botbod_life_director_t *d, int64_t now_ms) {
    int64_t since_interact = now_ms - d->last_interact_ms;
    bool fresh_interact = (d->last_interact_ms > 0) && (since_interact >= 0) && (since_interact < 30000LL);
    uint32_t r = dir_next_u32(d) % 100u;
    if (fresh_interact) {
        /* 刚与主人互动后的活跃余韵期：克制留白，约 12 ~ 22 秒触发一次小变化 */
        if (r < 60u) {
            return (int64_t)dir_rand_range(d, 12000u, 17500u);
        }
        return (int64_t)dir_rand_range(d, 17500u, 22000u);
    }
    /* 常规静置待机：长留白非均匀 22 ~ 45 秒，避免高频抢戏与机械定时感 */
    if (r < 25u) {
        return (int64_t)dir_rand_range(d, 22000u, 28000u);
    }
    if (r < 78u) {
        return (int64_t)dir_rand_range(d, 28000u, 37500u);
    }
    return (int64_t)dir_rand_range(d, 37500u, 45000u);
}

static uint32_t dir_sample_work_sub_loops(botbod_life_director_t *d, bool first_turn) {
    if (first_turn) {
        /* 刚进入工作态 2~3 圈（约 4~6 秒）即插播首次提神/思索变化，立显生命感 */
        return dir_rand_range(d, 2u, 3u);
    }
    return dir_rand_range(d, 2u, 5u);
}

static void dir_record_play(botbod_life_director_t *d, uint16_t clip_id) {
    if (clip_id < BOTBOD_BBDV_MAX_CLIPS) {
        d->clip_play_counts[clip_id]++;
    }
}

bool botbod_life_director_has_clip(const botbod_life_director_t *d, uint16_t clip_id) {
    if (!d || clip_id >= BOTBOD_BBDV_MAX_CLIPS) {
        return false;
    }
    return (d->available_clip_mask & (1u << clip_id)) != 0u;
}

bool botbod_life_director_is_enhanced(const botbod_life_director_t *d) {
    if (!d) {
        return false;
    }
    return (d->available_clip_mask >> 7) != 0u;
}

void botbod_life_director_init(botbod_life_director_t *d,
                               uint32_t available_clip_mask,
                               bool idle_is_pose_axis,
                               uint32_t seed,
                               int64_t now_ms) {
    if (!d) {
        return;
    }
    memset(d, 0, sizeof(*d));
    d->available_clip_mask = available_clip_mask & ((1u << BOTBOD_BBDV_MAX_CLIPS) - 1u);
    d->idle_is_pose_axis = idle_is_pose_axis;
    d->rng_state = (seed != 0u) ? seed : 0x5A17C391u;
    d->idle_since_ms = now_ms;
    d->last_idle_clips[0] = BOTBOD_DIRECTOR_NONE;
    d->last_idle_clips[1] = BOTBOD_DIRECTOR_NONE;
    d->last_work_sub_clip = BOTBOD_DIRECTOR_NONE;
    d->last_pet_clip = BOTBOD_DIRECTOR_NONE;
    d->active_override_clip = BOTBOD_DIRECTOR_NONE;
    d->override_priority = (uint8_t)BOTBOD_DIR_PRIO_NONE;
    d->override_from_working = false;
    d->override_is_speech_cue = false;
    d->last_interact_ms = -100000LL;
    d->last_pet_ms = -100000LL;
    d->last_startle_ms = -100000LL;
    d->last_speech_cue_ms = -100000LL;
    d->speech_emotion = (uint8_t)BOTBOD_EMO_NEUTRAL;
    d->speech_pace = (uint8_t)BOTBOD_PACE_CALM;
    for (uint32_t i = 0u; i < BOTBOD_BBDV_MAX_CLIPS; ++i) {
        d->clip_last_played_ms[i] = -100000LL;
    }
    d->next_blink_ms = now_ms + (int64_t)dir_rand_range(d, 3200u, 5400u);
    d->next_idle_act_ms = now_ms + (int64_t)dir_rand_range(d, 22000u, 34000u);
    d->next_work_sub_loops = dir_sample_work_sub_loops(d, true);
}

void botbod_life_director_clear_override(botbod_life_director_t *d, int64_t now_ms) {
    if (!d) {
        return;
    }
    d->active_override_clip = BOTBOD_DIRECTOR_NONE;
    d->override_priority = (uint8_t)BOTBOD_DIR_PRIO_NONE;
    d->override_from_working = false;
    d->override_is_speech_cue = false;
    d->double_blink_pending = false;
    d->override_started_ms = now_ms;
}

uint16_t botbod_life_director_peek_override(const botbod_life_director_t *d) {
    if (!d) {
        return BOTBOD_DIRECTOR_NONE;
    }
    return d->active_override_clip;
}

bool botbod_life_director_override_is_work_sub(const botbod_life_director_t *d) {
    if (!d || d->active_override_clip == BOTBOD_DIRECTOR_NONE) {
        return false;
    }
    return d->override_from_working;
}

bool botbod_life_director_override_is_speech_cue(const botbod_life_director_t *d) {
    if (!d || d->active_override_clip == BOTBOD_DIRECTOR_NONE) {
        return false;
    }
    return d->override_is_speech_cue;
}

void botbod_life_director_on_base_state(botbod_life_director_t *d,
                                        uint16_t base_state,
                                        int64_t now_ms) {
    if (!d) {
        return;
    }
    if (base_state == d->last_base_state) {
        return;
    }
    uint16_t prev = d->last_base_state;
    d->last_base_state = base_state;

    if (base_state == (uint16_t)BOTBOD_BBDV_CLIP_APPROVAL) {
        /* 高危审批强抢占：清掉一切低优先级自发与互动覆盖 */
        botbod_life_director_clear_override(d, now_ms);
        return;
    }
    if (base_state == (uint16_t)BOTBOD_BBDV_CLIP_WORKING) {
        d->work_loop_count = 0u;
        d->next_work_sub_loops = dir_sample_work_sub_loops(d, true);
        /* 主动进入工作/思考态时清除自发、摸头与惊觉覆盖（保留调试点播与翻转眩晕），杜绝语音提交被低优互动卡滞 */
        if (d->override_priority <= (uint8_t)BOTBOD_DIR_PRIO_STARTLE) {
            botbod_life_director_clear_override(d, now_ms);
        }
        return;
    }
    if (base_state == (uint16_t)BOTBOD_BBDV_CLIP_IDLE) {
        d->idle_since_ms = now_ms;
        if (prev != (uint16_t)BOTBOD_BBDV_CLIP_IDLE) {
            /* 刚结束活跃态退回待机：顺势安排柔和回气眨眼，延后破待机动作避免立刻抢戏 */
            d->double_blink_pending = false;
            d->next_blink_ms = now_ms + (int64_t)dir_rand_range(d, 550u, 950u);
            d->next_idle_act_ms = now_ms + dir_sample_idle_act_interval_ms(d, now_ms);
        }
        /* 若当前正播放工作态无痕子动作（喝咖啡/思索），切回待机时不强行腰斩：
         * 保留 override_from_working 让子动作顺滑收尾回到 working 枢纽帧，再经由三段式 Outro 摘耳机优雅退场。 */
        return;
    }
    /* 主动语音交互（唤醒/发言）及时清除摸头与惊觉覆盖，避免用户按下语音键后被撒娇/惊觉死占 1~2 秒再突兀硬切；
     * 但进入 SPEAKING 态时保留刚由 avatar.cue 排入的语境起手反应，待其优雅播完 1 圈再顺滑接续播报主态。 */
    if (base_state == (uint16_t)BOTBOD_BBDV_CLIP_WAKING) {
        if (d->override_priority <= (uint8_t)BOTBOD_DIR_PRIO_STARTLE) {
            botbod_life_director_clear_override(d, now_ms);
        }
        return;
    }
    if (base_state == (uint16_t)BOTBOD_BBDV_CLIP_SPEAKING) {
        if (!d->override_is_speech_cue && d->override_priority <= (uint8_t)BOTBOD_DIR_PRIO_STARTLE) {
            botbod_life_director_clear_override(d, now_ms);
        }
        return;
    }
    /* 其他常规活跃态（欢呼等）清掉自发覆盖 */
    if (d->override_priority <= (uint8_t)BOTBOD_DIR_PRIO_SPONTANEOUS) {
        botbod_life_director_clear_override(d, now_ms);
    }
}

static uint16_t dir_pick_weighted_clip(botbod_life_director_t *d,
                                       const uint16_t *cands,
                                       const uint32_t *weights,
                                       size_t count) {
    uint32_t total = 0u;
    for (size_t i = 0u; i < count; ++i) {
        total += weights[i];
    }
    if (total == 0u) {
        return BOTBOD_DIRECTOR_NONE;
    }
    uint32_t r = dir_next_u32(d) % total;
    uint32_t acc = 0u;
    for (size_t i = 0u; i < count; ++i) {
        acc += weights[i];
        if (r < acc) {
            return cands[i];
        }
    }
    return cands[count - 1u];
}

bool botbod_life_director_on_pet(botbod_life_director_t *d,
                                 bool is_rub,
                                 int64_t now_ms,
                                 uint16_t *out_clip) {
    if (!d || !botbod_life_director_is_enhanced(d)) {
        return false;
    }
    /* 翻转眩晕或调试点播进行中不轻易被轻摸打断；惊觉超过 700ms 后允许轻摸安抚 */
    if (d->active_override_clip != BOTBOD_DIRECTOR_NONE) {
        if (d->override_priority >= (uint8_t)BOTBOD_DIR_PRIO_FLIP) {
            return false;
        }
        if (d->override_priority == (uint8_t)BOTBOD_DIR_PRIO_STARTLE &&
            (now_ms - d->override_started_ms) < 700LL) {
            return false;
        }
    }

    /* 混入时间戳低位熵增强真机自然变化 */
    d->rng_state ^= (uint32_t)(now_ms * 2654435761ULL);

    if (now_ms - d->last_pet_ms < 3600LL) {
        d->pet_combo_count = (uint8_t)((d->pet_combo_count % 4u) + 1u);
    } else {
        d->pet_combo_count = 1u;
    }
    d->last_pet_ms = now_ms;
    d->last_interact_ms = now_ms;
    d->idle_since_ms = now_ms;

    uint16_t chosen = BOTBOD_DIRECTOR_NONE;
    if (d->pet_combo_count == 4u &&
        botbod_life_director_has_clip(d, (uint16_t)BOTBOD_BBDV_CLIP_CELEBRATE)) {
        /* 4 连摸或 4 连揉触发大开心欢呼彩蛋 */
        chosen = (uint16_t)BOTBOD_BBDV_CLIP_CELEBRATE;
    } else if (is_rub && d->pet_combo_count == 1u &&
               botbod_life_director_has_clip(d, (uint16_t)BOTBOD_BBDV_CLIP_TOUCH_PET)) {
        /* 首次轻揉脸颊直觉给予最亲昵的撒娇享受动作 */
        chosen = (uint16_t)BOTBOD_BBDV_CLIP_TOUCH_PET;
    } else if (is_rub) {
        /* 连续轻揉（第 2~3 次）：保持亲昵基调的同时动态混入摇摆/招手，避免反复揉脸机械单一 */
        static const uint16_t k_rub_pool[3] = {
            (uint16_t)BOTBOD_BBDV_CLIP_TOUCH_PET,
            (uint16_t)BOTBOD_BBDV_CLIP_IDLE_BOUNCE,
            (uint16_t)BOTBOD_BBDV_CLIP_IDLE_WAVE,
        };
        static const uint32_t k_rub_w[3] = {46u, 30u, 24u};
        uint16_t cands[3];
        uint32_t w[3];
        size_t n = 0u;
        for (size_t i = 0u; i < 3u; ++i) {
            if (!botbod_life_director_has_clip(d, k_rub_pool[i])) {
                continue;
            }
            cands[n] = k_rub_pool[i];
            w[n] = k_rub_w[i];
            n++;
        }
        /* 连续轻揉只要可用动作 >= 2，严格禁止与上一拍相同，保证越揉越有变化 */
        if (n >= 2u && d->last_pet_clip != BOTBOD_DIRECTOR_NONE) {
            for (size_t i = 0u; i < n; ++i) {
                if (cands[i] == d->last_pet_clip) {
                    w[i] = 0u;
                }
            }
        }
        chosen = dir_pick_weighted_clip(d, cands, w, n);
    } else if (d->pet_combo_count == 1u &&
               botbod_life_director_has_clip(d, (uint16_t)BOTBOD_BBDV_CLIP_TOUCH_PET)) {
        /* 首次轻摸：78% 羞涩撒娇，22% 惊喜小变奏（招手或摇摆），兼顾直觉反馈与灵动变化 */
        uint16_t cands[3];
        uint32_t w[3];
        size_t n = 0u;
        cands[n] = (uint16_t)BOTBOD_BBDV_CLIP_TOUCH_PET;
        w[n++] = (d->last_pet_clip == (uint16_t)BOTBOD_BBDV_CLIP_TOUCH_PET) ? 55u : 80u;
        if (botbod_life_director_has_clip(d, (uint16_t)BOTBOD_BBDV_CLIP_IDLE_WAVE)) {
            cands[n] = (uint16_t)BOTBOD_BBDV_CLIP_IDLE_WAVE;
            w[n++] = 14u;
        }
        if (botbod_life_director_has_clip(d, (uint16_t)BOTBOD_BBDV_CLIP_IDLE_BOUNCE)) {
            cands[n] = (uint16_t)BOTBOD_BBDV_CLIP_IDLE_BOUNCE;
            w[n++] = 14u;
        }
        chosen = dir_pick_weighted_clip(d, cands, w, n);
    } else {
        /* 第 2~3 次连续轻点：在撒娇/招手/摇摆/好奇间防重复切换，越摸越有变化 */
        static const uint16_t k_pet_pool[4] = {
            (uint16_t)BOTBOD_BBDV_CLIP_TOUCH_PET,
            (uint16_t)BOTBOD_BBDV_CLIP_IDLE_BOUNCE,
            (uint16_t)BOTBOD_BBDV_CLIP_IDLE_WAVE,
            (uint16_t)BOTBOD_BBDV_CLIP_IDLE_CURIOUS,
        };
        static const uint32_t k_base_w[4] = {44u, 28u, 28u, 16u};
        uint16_t cands[4];
        uint32_t w[4];
        size_t n = 0u;
        for (size_t i = 0u; i < 4u; ++i) {
            if (!botbod_life_director_has_clip(d, k_pet_pool[i])) {
                continue;
            }
            cands[n] = k_pet_pool[i];
            w[n] = (k_pet_pool[i] == d->last_pet_clip) ? 6u : k_base_w[i];
            n++;
        }
        chosen = dir_pick_weighted_clip(d, cands, w, n);
    }

    if (chosen == BOTBOD_DIRECTOR_NONE) {
        return false;
    }
    d->active_override_clip = chosen;
    d->override_priority = (uint8_t)BOTBOD_DIR_PRIO_PET;
    d->override_from_working = false;
    d->override_is_speech_cue = false;
    d->override_started_ms = now_ms;
    d->double_blink_pending = false;
    d->last_pet_clip = chosen;
    d->pet_count++;
    dir_record_play(d, chosen);
    if (out_clip) {
        *out_clip = chosen;
    }
    return true;
}

bool botbod_life_director_on_startle(botbod_life_director_t *d,
                                     uint8_t reason,
                                     int64_t now_ms,
                                     uint16_t *out_clip) {
    if (!d || !botbod_life_director_has_clip(d, (uint16_t)BOTBOD_BBDV_CLIP_ALERT_STARTLE)) {
        return false;
    }
    if (d->last_base_state == (uint16_t)BOTBOD_BBDV_CLIP_APPROVAL) {
        return false;
    }
    if (d->active_override_clip != BOTBOD_DIRECTOR_NONE &&
        d->override_priority >= (uint8_t)BOTBOD_DIR_PRIO_STARTLE) {
        return false;
    }
    if (reason != (uint8_t)BOTBOD_STARTLE_MANUAL && (now_ms - d->last_startle_ms) < 3500LL) {
        return false;
    }

    d->rng_state ^= (uint32_t)(now_ms * 1140071481ULL) ^ ((uint32_t)reason << 8);
    d->active_override_clip = (uint16_t)BOTBOD_BBDV_CLIP_ALERT_STARTLE;
    d->override_priority = (uint8_t)BOTBOD_DIR_PRIO_STARTLE;
    d->override_from_working = false;
    d->override_is_speech_cue = false;
    d->override_started_ms = now_ms;
    d->double_blink_pending = false;
    d->last_startle_ms = now_ms;
    d->last_startle_reason = reason;
    d->last_interact_ms = now_ms;
    d->idle_since_ms = now_ms;
    d->startle_count++;
    dir_record_play(d, (uint16_t)BOTBOD_BBDV_CLIP_ALERT_STARTLE);
    if (out_clip) {
        *out_clip = (uint16_t)BOTBOD_BBDV_CLIP_ALERT_STARTLE;
    }
    return true;
}

bool botbod_life_director_on_flip(botbod_life_director_t *d,
                                  int64_t now_ms,
                                  uint16_t *out_clip) {
    if (!d || !botbod_life_director_has_clip(d, (uint16_t)BOTBOD_BBDV_CLIP_FLIP_DIZZY)) {
        return false;
    }
    if (d->last_base_state == (uint16_t)BOTBOD_BBDV_CLIP_APPROVAL) {
        return false;
    }
    d->rng_state ^= (uint32_t)(now_ms * 2246822519ULL);
    d->active_override_clip = (uint16_t)BOTBOD_BBDV_CLIP_FLIP_DIZZY;
    d->override_priority = (uint8_t)BOTBOD_DIR_PRIO_FLIP;
    d->override_from_working = false;
    d->override_is_speech_cue = false;
    d->override_started_ms = now_ms;
    d->double_blink_pending = false;
    d->last_interact_ms = now_ms;
    d->idle_since_ms = now_ms;
    d->flip_count++;
    dir_record_play(d, (uint16_t)BOTBOD_BBDV_CLIP_FLIP_DIZZY);
    if (out_clip) {
        *out_clip = (uint16_t)BOTBOD_BBDV_CLIP_FLIP_DIZZY;
    }
    return true;
}

bool botbod_life_director_force_clip(botbod_life_director_t *d,
                                     uint16_t clip_id,
                                     int64_t now_ms) {
    if (!d || !botbod_life_director_has_clip(d, clip_id)) {
        return false;
    }
    d->active_override_clip = clip_id;
    d->override_priority = (uint8_t)BOTBOD_DIR_PRIO_MANUAL;
    d->override_from_working =
        (clip_id == (uint16_t)BOTBOD_BBDV_CLIP_WORK_COFFEE ||
         clip_id == (uint16_t)BOTBOD_BBDV_CLIP_WORK_PONDER);
    d->override_is_speech_cue = false;
    d->override_started_ms = now_ms;
    d->double_blink_pending = false;
    dir_record_play(d, clip_id);
    return true;
}

static bool dir_str_eq_ci(const char *a, const char *b) {
    if (!a || !b) {
        return false;
    }
    while (*a && *b) {
        char ca = *a++;
        char cb = *b++;
        if (ca >= 'A' && ca <= 'Z') ca = (char)(ca - 'A' + 'a');
        if (cb >= 'A' && cb <= 'Z') cb = (char)(cb - 'A' + 'a');
        if (ca != cb) {
            return false;
        }
    }
    return (*a == '\0' && *b == '\0');
}

uint8_t botbod_life_director_parse_emotion(const char *s) {
    if (!s || !s[0]) return (uint8_t)BOTBOD_EMO_NEUTRAL;
    if (dir_str_eq_ci(s, "happy") || dir_str_eq_ci(s, "cheerful") || dir_str_eq_ci(s, "joy")) {
        return (uint8_t)BOTBOD_EMO_HAPPY;
    }
    if (dir_str_eq_ci(s, "excited") || dir_str_eq_ci(s, "celebrate")) {
        return (uint8_t)BOTBOD_EMO_EXCITED;
    }
    if (dir_str_eq_ci(s, "curious") || dir_str_eq_ci(s, "question") || dir_str_eq_ci(s, "confused")) {
        return (uint8_t)BOTBOD_EMO_CURIOUS;
    }
    if (dir_str_eq_ci(s, "thinking") || dir_str_eq_ci(s, "ponder")) {
        return (uint8_t)BOTBOD_EMO_THINKING;
    }
    if (dir_str_eq_ci(s, "shy") || dir_str_eq_ci(s, "bashful") || dir_str_eq_ci(s, "blush")) {
        return (uint8_t)BOTBOD_EMO_SHY;
    }
    if (dir_str_eq_ci(s, "surprised") || dir_str_eq_ci(s, "wow") || dir_str_eq_ci(s, "amazed")) {
        return (uint8_t)BOTBOD_EMO_SURPRISED;
    }
    if (dir_str_eq_ci(s, "alert") || dir_str_eq_ci(s, "warn") || dir_str_eq_ci(s, "warning") ||
        dir_str_eq_ci(s, "urgent")) {
        return (uint8_t)BOTBOD_EMO_ALERT;
    }
    if (dir_str_eq_ci(s, "comfort") || dir_str_eq_ci(s, "warm") || dir_str_eq_ci(s, "gentle")) {
        return (uint8_t)BOTBOD_EMO_COMFORT;
    }
    return (uint8_t)BOTBOD_EMO_NEUTRAL;
}

uint8_t botbod_life_director_parse_gesture(const char *s) {
    if (!s || !s[0]) return (uint8_t)BOTBOD_GEST_NONE;
    if (dir_str_eq_ci(s, "wave")) return (uint8_t)BOTBOD_GEST_WAVE;
    if (dir_str_eq_ci(s, "celebrate")) return (uint8_t)BOTBOD_GEST_CELEBRATE;
    if (dir_str_eq_ci(s, "curious")) return (uint8_t)BOTBOD_GEST_CURIOUS;
    if (dir_str_eq_ci(s, "stretch")) return (uint8_t)BOTBOD_GEST_STRETCH;
    if (dir_str_eq_ci(s, "bounce")) return (uint8_t)BOTBOD_GEST_BOUNCE;
    if (dir_str_eq_ci(s, "pet")) return (uint8_t)BOTBOD_GEST_PET;
    if (dir_str_eq_ci(s, "startle")) return (uint8_t)BOTBOD_GEST_STARTLE;
    if (dir_str_eq_ci(s, "ponder")) return (uint8_t)BOTBOD_GEST_PONDER;
    if (dir_str_eq_ci(s, "blink")) return (uint8_t)BOTBOD_GEST_BLINK;
    return (uint8_t)BOTBOD_GEST_NONE;
}

uint8_t botbod_life_director_parse_pace(const char *s) {
    if (!s || !s[0]) return (uint8_t)BOTBOD_PACE_CALM;
    if (dir_str_eq_ci(s, "lively") || dir_str_eq_ci(s, "fast")) return (uint8_t)BOTBOD_PACE_LIVELY;
    if (dir_str_eq_ci(s, "normal") || dir_str_eq_ci(s, "medium")) return (uint8_t)BOTBOD_PACE_NORMAL;
    return (uint8_t)BOTBOD_PACE_CALM;
}

static uint16_t dir_pick_first_available(const botbod_life_director_t *d,
                                         const uint16_t *prefs,
                                         size_t count) {
    for (size_t i = 0u; i < count; ++i) {
        if (botbod_life_director_has_clip(d, prefs[i])) {
            return prefs[i];
        }
    }
    return BOTBOD_DIRECTOR_NONE;
}

bool botbod_life_director_on_speech_cue(botbod_life_director_t *d,
                                        uint8_t emotion,
                                        uint8_t gesture,
                                        uint8_t pace,
                                        int64_t now_ms,
                                        uint16_t *out_clip) {
    if (!d) {
        return false;
    }
    d->speech_emotion = emotion;
    d->speech_pace = (pace <= (uint8_t)BOTBOD_PACE_LIVELY) ? pace : (uint8_t)BOTBOD_PACE_CALM;
    d->last_interact_ms = now_ms;

    if (d->last_base_state == (uint16_t)BOTBOD_BBDV_CLIP_APPROVAL) {
        return false;
    }
    if (d->active_override_clip != BOTBOD_DIRECTOR_NONE &&
        d->override_priority >= (uint8_t)BOTBOD_DIR_PRIO_FLIP) {
        return false;
    }
    if ((now_ms - d->last_speech_cue_ms) >= 0 && (now_ms - d->last_speech_cue_ms) < 400LL) {
        return false;
    }

    /* 若未指定具体手势，按语境情绪推导默认起手动作（中性日常播报直接从容讲话不硬插大动作） */
    uint8_t eff_gest = gesture;
    if (eff_gest == (uint8_t)BOTBOD_GEST_NONE) {
        switch ((botbod_speech_emotion_t)emotion) {
        case BOTBOD_EMO_HAPPY:
            eff_gest = (uint8_t)BOTBOD_GEST_WAVE;
            break;
        case BOTBOD_EMO_EXCITED:
            eff_gest = (uint8_t)BOTBOD_GEST_CELEBRATE;
            break;
        case BOTBOD_EMO_CURIOUS:
            eff_gest = (uint8_t)BOTBOD_GEST_CURIOUS;
            break;
        case BOTBOD_EMO_THINKING:
            eff_gest = (uint8_t)BOTBOD_GEST_PONDER;
            break;
        case BOTBOD_EMO_SHY:
        case BOTBOD_EMO_COMFORT:
            eff_gest = (uint8_t)BOTBOD_GEST_PET;
            break;
        case BOTBOD_EMO_SURPRISED:
        case BOTBOD_EMO_ALERT:
            eff_gest = (uint8_t)BOTBOD_GEST_STARTLE;
            break;
        case BOTBOD_EMO_NEUTRAL:
        default:
            eff_gest = (uint8_t)BOTBOD_GEST_NONE;
            break;
        }
    }

    uint16_t chosen = BOTBOD_DIRECTOR_NONE;
    switch ((botbod_speech_gesture_t)eff_gest) {
    case BOTBOD_GEST_CELEBRATE: {
        static const uint16_t k_p[] = {
            (uint16_t)BOTBOD_BBDV_CLIP_CELEBRATE,
            (uint16_t)BOTBOD_BBDV_CLIP_IDLE_BOUNCE,
        };
        chosen = dir_pick_first_available(d, k_p, sizeof(k_p) / sizeof(k_p[0]));
        break;
    }
    case BOTBOD_GEST_WAVE: {
        static const uint16_t k_p[] = {
            (uint16_t)BOTBOD_BBDV_CLIP_IDLE_WAVE,
            (uint16_t)BOTBOD_BBDV_CLIP_TOUCH_PET,
            (uint16_t)BOTBOD_BBDV_CLIP_CELEBRATE,
        };
        chosen = dir_pick_first_available(d, k_p, sizeof(k_p) / sizeof(k_p[0]));
        break;
    }
    case BOTBOD_GEST_CURIOUS: {
        static const uint16_t k_p[] = {
            (uint16_t)BOTBOD_BBDV_CLIP_IDLE_CURIOUS,
            (uint16_t)BOTBOD_BBDV_CLIP_WAKING,
        };
        chosen = dir_pick_first_available(d, k_p, sizeof(k_p) / sizeof(k_p[0]));
        break;
    }
    case BOTBOD_GEST_STRETCH: {
        static const uint16_t k_p[] = {
            (uint16_t)BOTBOD_BBDV_CLIP_IDLE_STRETCH,
            (uint16_t)BOTBOD_BBDV_CLIP_IDLE_BOUNCE,
        };
        chosen = dir_pick_first_available(d, k_p, sizeof(k_p) / sizeof(k_p[0]));
        break;
    }
    case BOTBOD_GEST_BOUNCE: {
        static const uint16_t k_p[] = {
            (uint16_t)BOTBOD_BBDV_CLIP_IDLE_BOUNCE,
            (uint16_t)BOTBOD_BBDV_CLIP_CELEBRATE,
        };
        chosen = dir_pick_first_available(d, k_p, sizeof(k_p) / sizeof(k_p[0]));
        break;
    }
    case BOTBOD_GEST_PET: {
        static const uint16_t k_p[] = {
            (uint16_t)BOTBOD_BBDV_CLIP_TOUCH_PET,
            (uint16_t)BOTBOD_BBDV_CLIP_IDLE_WAVE,
        };
        chosen = dir_pick_first_available(d, k_p, sizeof(k_p) / sizeof(k_p[0]));
        break;
    }
    case BOTBOD_GEST_STARTLE: {
        static const uint16_t k_p[] = {
            (uint16_t)BOTBOD_BBDV_CLIP_ALERT_STARTLE,
            (uint16_t)BOTBOD_BBDV_CLIP_WAKING,
        };
        chosen = dir_pick_first_available(d, k_p, sizeof(k_p) / sizeof(k_p[0]));
        break;
    }
    case BOTBOD_GEST_PONDER: {
        static const uint16_t k_p[] = {
            (uint16_t)BOTBOD_BBDV_CLIP_WORK_PONDER,
            (uint16_t)BOTBOD_BBDV_CLIP_WORKING,
        };
        chosen = dir_pick_first_available(d, k_p, sizeof(k_p) / sizeof(k_p[0]));
        break;
    }
    case BOTBOD_GEST_BLINK: {
        static const uint16_t k_p[] = {
            (uint16_t)BOTBOD_BBDV_CLIP_IDLE_BLINK,
        };
        chosen = dir_pick_first_available(d, k_p, sizeof(k_p) / sizeof(k_p[0]));
        break;
    }
    case BOTBOD_GEST_NONE:
    default:
        break;
    }

    if (chosen == BOTBOD_DIRECTOR_NONE) {
        return false;
    }
    d->active_override_clip = chosen;
    d->override_priority = (uint8_t)BOTBOD_DIR_PRIO_STARTLE;
    d->override_from_working = false;
    d->override_is_speech_cue = true;
    d->override_started_ms = now_ms;
    d->last_speech_cue_ms = now_ms;
    d->double_blink_pending = false;
    d->speech_cue_count++;
    dir_record_play(d, chosen);
    if (out_clip) {
        *out_clip = chosen;
    }
    return true;
}

uint16_t botbod_life_director_on_idle_boundary(botbod_life_director_t *d,
                                               int64_t now_ms,
                                               bool allow_spontaneous) {
    if (!d) {
        return (uint16_t)BOTBOD_BBDV_CLIP_IDLE;
    }
    if (d->active_override_clip != BOTBOD_DIRECTOR_NONE) {
        return d->active_override_clip;
    }
    if (!allow_spontaneous) {
        return (uint16_t)BOTBOD_BBDV_CLIP_IDLE;
    }

    /* 1. 优先响应自然眨眼与 12% 概率双连眨（仅需约 0.4s，绝不拖泥带水） */
    bool has_blink = botbod_life_director_has_clip(d, (uint16_t)BOTBOD_BBDV_CLIP_IDLE_BLINK);
    if (has_blink && now_ms >= d->next_blink_ms) {
        if (!d->double_blink_pending) {
            /* 12% 概率安排双连眨第二下，克制自然 */
            d->double_blink_pending = ((dir_next_u32(d) % 100u) < 12u);
        } else {
            d->double_blink_pending = false;
            d->double_blinks++;
        }
        d->active_override_clip = (uint16_t)BOTBOD_BBDV_CLIP_IDLE_BLINK;
        d->override_priority = (uint8_t)BOTBOD_DIR_PRIO_SPONTANEOUS;
        d->override_from_working = false;
        d->override_started_ms = now_ms;
        d->total_blinks++;
        dir_record_play(d, (uint16_t)BOTBOD_BBDV_CLIP_IDLE_BLINK);
        return (uint16_t)BOTBOD_BBDV_CLIP_IDLE_BLINK;
    }

    /* 2. 破待机小动作池（仅在存在至少一个 7..10 破待机槽位时启用，彻底移出欢呼避免 8 剪辑变装包无故欢呼） */
    if (!botbod_life_director_is_enhanced(d) || now_ms < d->next_idle_act_ms) {
        return (uint16_t)BOTBOD_BBDV_CLIP_IDLE;
    }

    bool has_idle_act_slot =
        botbod_life_director_has_clip(d, (uint16_t)BOTBOD_BBDV_CLIP_IDLE_WAVE) ||
        botbod_life_director_has_clip(d, (uint16_t)BOTBOD_BBDV_CLIP_IDLE_CURIOUS) ||
        botbod_life_director_has_clip(d, (uint16_t)BOTBOD_BBDV_CLIP_IDLE_STRETCH) ||
        botbod_life_director_has_clip(d, (uint16_t)BOTBOD_BBDV_CLIP_IDLE_BOUNCE);
    if (!has_idle_act_slot) {
        /* 缺少 idle_wave/curious/stretch/bounce 的 8 剪辑变装包静置时专注慢呼吸 + 自然眨眼 */
        d->next_idle_act_ms = now_ms + 30000LL;
        return (uint16_t)BOTBOD_BBDV_CLIP_IDLE;
    }

    static const uint16_t k_pool[5] = {
        (uint16_t)BOTBOD_BBDV_CLIP_IDLE_WAVE,
        (uint16_t)BOTBOD_BBDV_CLIP_IDLE_CURIOUS,
        (uint16_t)BOTBOD_BBDV_CLIP_IDLE_STRETCH,
        (uint16_t)BOTBOD_BBDV_CLIP_IDLE_BOUNCE,
        (uint16_t)BOTBOD_BBDV_CLIP_TOUCH_PET,
    };

    int64_t idle_dur_ms = now_ms - d->idle_since_ms;
    if (idle_dur_ms < 0) {
        idle_dur_ms = 0;
    }
    int64_t interact_age_ms = now_ms - d->last_interact_ms;
    bool fresh_interact = (d->last_interact_ms > 0) && (interact_age_ms >= 0) && (interact_age_ms < 30000LL);

    uint16_t cands[5];
    uint32_t weights[5];
    size_t cand_n = 0u;

    for (size_t i = 0u; i < 5u; ++i) {
        uint16_t cid = k_pool[i];
        if (!botbod_life_director_has_clip(d, cid)) {
            continue;
        }
        if (cid == (uint16_t)BOTBOD_BBDV_CLIP_TOUCH_PET && !fresh_interact) {
            /* 撒娇动作仅在刚与主人互动完的余韵期作为稀缺回味加入破待机池 */
            continue;
        }
        /* 基础动态权重随空闲时长自然演化 */
        uint32_t w = 24u;
        if (cid == (uint16_t)BOTBOD_BBDV_CLIP_IDLE_WAVE) {
            w = (idle_dur_ms < 20000LL) ? 34u : ((idle_dur_ms < 60000LL) ? 22u : 14u);
        } else if (cid == (uint16_t)BOTBOD_BBDV_CLIP_IDLE_CURIOUS) {
            w = (idle_dur_ms < 20000LL) ? 24u : ((idle_dur_ms < 60000LL) ? 36u : 26u);
        } else if (cid == (uint16_t)BOTBOD_BBDV_CLIP_IDLE_STRETCH) {
            /* 空闲越久越容易伸个懒腰打哈欠 */
            w = (idle_dur_ms < 20000LL) ? 10u : ((idle_dur_ms < 60000LL) ? 24u : 56u);
        } else if (cid == (uint16_t)BOTBOD_BBDV_CLIP_IDLE_BOUNCE) {
            w = (idle_dur_ms < 20000LL) ? 32u : ((idle_dur_ms < 60000LL) ? 28u : 18u);
        } else if (cid == (uint16_t)BOTBOD_BBDV_CLIP_TOUCH_PET) {
            w = 6u;
        }

        /* 冷却与久违/从未播过的新鲜加成（防止尚未出场的动作被久违动作反向排挤） */
        int64_t last_ms = d->clip_last_played_ms[cid];
        if (last_ms < 0) {
            w = (w * 9u) / 5u;
        } else {
            int64_t age = now_ms - last_ms;
            if (age >= 0) {
                if (age < 25000LL) {
                    w = (w + 3u) / 4u;
                } else if (age > 45000LL) {
                    w = (w * 9u) / 5u;
                }
            }
        }
        /* 上上次播过的动作温和降权，鼓励四处探索不同动作 */
        if (cid == d->last_idle_clips[1]) {
            w = (w + 1u) / 2u;
        }
        if (w == 0u) {
            w = 1u;
        }
        cands[cand_n] = cid;
        weights[cand_n] = w;
        cand_n++;
    }

    if (cand_n == 0u) {
        d->next_idle_act_ms = now_ms + 10000LL;
        return (uint16_t)BOTBOD_BBDV_CLIP_IDLE;
    }

    /* 只要可用动作 >= 2 个，严格禁止与上一次刚播完的破待机动作相同 */
    if (cand_n >= 2u && d->last_idle_clips[0] != BOTBOD_DIRECTOR_NONE) {
        uint32_t non_repeat_sum = 0u;
        for (size_t i = 0u; i < cand_n; ++i) {
            if (cands[i] != d->last_idle_clips[0]) {
                non_repeat_sum += weights[i];
            }
        }
        if (non_repeat_sum > 0u) {
            for (size_t i = 0u; i < cand_n; ++i) {
                if (cands[i] == d->last_idle_clips[0]) {
                    weights[i] = 0u;
                }
            }
        }
    }

    uint16_t chosen = dir_pick_weighted_clip(d, cands, weights, cand_n);
    if (chosen == BOTBOD_DIRECTOR_NONE) {
        return (uint16_t)BOTBOD_BBDV_CLIP_IDLE;
    }

    d->last_idle_clips[1] = d->last_idle_clips[0];
    d->last_idle_clips[0] = chosen;
    d->active_override_clip = chosen;
    d->override_priority = (uint8_t)BOTBOD_DIR_PRIO_SPONTANEOUS;
    d->override_from_working = false;
    d->override_started_ms = now_ms;
    d->idle_act_count++;
    dir_record_play(d, chosen);
    return chosen;
}

uint16_t botbod_life_director_on_working_loop_end(botbod_life_director_t *d,
                                                  int64_t now_ms,
                                                  bool allow_spontaneous) {
    if (!d || !allow_spontaneous) {
        return (uint16_t)BOTBOD_BBDV_CLIP_WORKING;
    }
    if (d->active_override_clip != BOTBOD_DIRECTOR_NONE) {
        return d->active_override_clip;
    }
    bool has_coffee = botbod_life_director_has_clip(d, (uint16_t)BOTBOD_BBDV_CLIP_WORK_COFFEE);
    bool has_ponder = botbod_life_director_has_clip(d, (uint16_t)BOTBOD_BBDV_CLIP_WORK_PONDER);
    if (!has_coffee && !has_ponder) {
        return (uint16_t)BOTBOD_BBDV_CLIP_WORKING;
    }

    d->work_loop_count++;
    if (d->work_loop_count < d->next_work_sub_loops) {
        return (uint16_t)BOTBOD_BBDV_CLIP_WORKING;
    }

    uint16_t cands[2];
    uint32_t weights[2];
    size_t n = 0u;
    d->rng_state ^= (uint32_t)((uint64_t)now_ms * 2654435761ULL);
    if (has_coffee) {
        cands[n] = (uint16_t)BOTBOD_BBDV_CLIP_WORK_COFFEE;
        weights[n++] = (d->last_work_sub_clip == (uint16_t)BOTBOD_BBDV_CLIP_WORK_COFFEE && has_ponder) ? 10u : 90u;
    }
    if (has_ponder) {
        cands[n] = (uint16_t)BOTBOD_BBDV_CLIP_WORK_PONDER;
        weights[n++] = (d->last_work_sub_clip == (uint16_t)BOTBOD_BBDV_CLIP_WORK_PONDER && has_coffee) ? 10u : 90u;
    }
    uint16_t chosen = dir_pick_weighted_clip(d, cands, weights, n);
    if (chosen == BOTBOD_DIRECTOR_NONE) {
        return (uint16_t)BOTBOD_BBDV_CLIP_WORKING;
    }

    d->work_loop_count = 0u;
    d->next_work_sub_loops = dir_sample_work_sub_loops(d, false);
    d->last_work_sub_clip = chosen;
    d->active_override_clip = chosen;
    d->override_priority = (uint8_t)BOTBOD_DIR_PRIO_SPONTANEOUS;
    d->override_from_working = true;
    d->override_started_ms = now_ms;
    d->work_sub_count++;
    dir_record_play(d, chosen);
    return chosen;
}

void botbod_life_director_on_clip_finished(botbod_life_director_t *d,
                                           uint16_t clip_id,
                                           int64_t now_ms) {
    if (!d) {
        return;
    }
    if (clip_id < BOTBOD_BBDV_MAX_CLIPS) {
        d->clip_last_played_ms[clip_id] = now_ms;
    }
    if (d->active_override_clip == clip_id) {
        d->active_override_clip = BOTBOD_DIRECTOR_NONE;
        d->override_priority = (uint8_t)BOTBOD_DIR_PRIO_NONE;
        d->override_from_working = false;
        d->override_is_speech_cue = false;
    }

    if (clip_id == (uint16_t)BOTBOD_BBDV_CLIP_IDLE_BLINK) {
        if (d->double_blink_pending) {
            /* 双连眨第二下：仅隔 160~280ms 紧接再眨一次 */
            d->next_blink_ms = now_ms + (int64_t)dir_rand_range(d, 160u, 280u);
        } else {
            d->next_blink_ms = now_ms + dir_sample_blink_interval_ms(d);
        }
    } else if (clip_id == (uint16_t)BOTBOD_BBDV_CLIP_WORK_COFFEE ||
               clip_id == (uint16_t)BOTBOD_BBDV_CLIP_WORK_PONDER) {
        /* 工作态子动作播完不打扰待机计时 */
    } else {
        /* 破待机或互动大动作播完：约 0.55~0.95s 安排一次温柔收尾眨眼，并刷新下次泊松破待机间隔 */
        d->double_blink_pending = false;
        d->next_blink_ms = now_ms + (int64_t)dir_rand_range(d, 550u, 950u);
        d->next_idle_act_ms = now_ms + dir_sample_idle_act_interval_ms(d, now_ms);
    }
}

/* ---------------- 默认待机「清晰实体呼吸 + 枢纽静息留白」调度器实现 ---------------- */

static uint32_t idle_pacer_effective_fps(uint16_t clip_fps) {
    if (clip_fps < 1u || clip_fps > BOTBOD_BBDV_MAX_FPS) {
        return 60u;
    }
    return (uint32_t)clip_fps;
}

static uint32_t idle_pacer_cycle_steps(uint32_t clip_frame_count, bool seamless_loop) {
    if (seamless_loop && clip_frame_count >= 3u) {
        return clip_frame_count - 1u;
    }
    return clip_frame_count;
}

void botbod_idle_pacer_init(botbod_idle_pacer_t *p,
                            uint32_t clip_frame_count,
                            bool seamless_loop,
                            uint16_t clip_fps) {
    if (!p) {
        return;
    }
    memset(p, 0, sizeof(*p));
    uint32_t fps = idle_pacer_effective_fps(clip_fps);
    uint32_t steps = idle_pacer_cycle_steps(clip_frame_count, seamless_loop);
    p->cycle_steps = steps;
    if (steps <= 1u) {
        p->target_cycle_ticks = steps;
        p->cycle_ms = (steps == 1u) ? (1000u / fps) : 0u;
        p->hold_ticks = 0u;
        p->hold_ms = 0u;
        p->active = false;
        p->in_hub_hold = false;
        return;
    }

    uint32_t native_ms = (steps * 1000u + (fps / 2u)) / fps;
    if (native_ms >= BOTBOD_IDLE_MIN_CYCLE_MS) {
        p->target_cycle_ticks = steps;
        p->cycle_ms = native_ms;
        p->hold_ticks = 0u;
        p->hold_ms = 0u;
        p->active = false;
        p->in_hub_hold = false;
        return;
    }

    uint32_t target_ticks = (BOTBOD_IDLE_TARGET_CYCLE_MS * fps + 500u) / 1000u;
    if (target_ticks <= steps) {
        p->target_cycle_ticks = steps;
        p->cycle_ms = native_ms;
        p->hold_ticks = 0u;
        p->hold_ms = 0u;
        p->active = false;
        p->in_hub_hold = false;
        return;
    }

    p->target_cycle_ticks = target_ticks;
    p->hold_ticks = target_ticks - steps;
    p->hold_rem = p->hold_ticks / 2u;
    p->cycle_ms = (target_ticks * 1000u + (fps / 2u)) / fps;
    p->hold_ms = (p->hold_ticks * 1000u + (fps / 2u)) / fps;
    p->active = true;
    p->in_hub_hold = (p->hold_rem > 0u);
}

void botbod_idle_pacer_reset_cycle(botbod_idle_pacer_t *p) {
    if (!p) {
        return;
    }
    if (p->active && p->hold_ticks > 0u) {
        p->hold_rem = p->hold_ticks;
        p->in_hub_hold = true;
    } else {
        p->hold_rem = 0u;
        p->in_hub_hold = false;
    }
}

void botbod_idle_pacer_enter_hub_hold(botbod_idle_pacer_t *p) {
    botbod_idle_pacer_reset_cycle(p);
}

bool botbod_idle_pacer_next_tick(botbod_idle_pacer_t *p, uint8_t *out_w32) {
    if (out_w32) {
        *out_w32 = 32u;
    }
    if (!p || !p->active || p->cycle_steps <= 1u) {
        return true;
    }
    if (p->hold_rem > 0u) {
        p->hold_rem--;
        p->in_hub_hold = true;
        return false;
    }
    p->in_hub_hold = false;
    return true;
}

bool botbod_idle_pacer_in_hub_hold(const botbod_idle_pacer_t *p) {
    if (!p || !p->active) {
        return false;
    }
    return p->in_hub_hold;
}

bool botbod_idle_pacer_in_mid_blend(const botbod_idle_pacer_t *p) {
    (void)p;
    return false;
}

uint8_t botbod_idle_pacer_current_w32(const botbod_idle_pacer_t *p) {
    (void)p;
    return 32u;
}

uint32_t botbod_idle_pacer_step_interval_ms(uint32_t clip_frame_count,
                                            bool seamless_loop,
                                            uint16_t clip_fps) {
    (void)clip_frame_count;
    (void)seamless_loop;
    uint32_t fps = idle_pacer_effective_fps(clip_fps);
    uint32_t base_ms = 1000u / fps;
    return (base_ms > 0u) ? base_ms : 16u;
}

/* ---------------- 说话态「声画包络同步 + 从容语速」调度器实现 ---------------- */

void botbod_speak_pacer_init(botbod_speak_pacer_t *p, uint8_t pace) {
    if (!p) {
        return;
    }
    memset(p, 0, sizeof(*p));
    p->pace = (pace <= (uint8_t)BOTBOD_PACE_LIVELY) ? pace : (uint8_t)BOTBOD_PACE_CALM;
    p->holding_at_hub = true;
}

void botbod_speak_pacer_reset(botbod_speak_pacer_t *p) {
    if (!p) {
        return;
    }
    uint8_t saved_pace = p->pace;
    memset(p, 0, sizeof(*p));
    p->pace = saved_pace;
    p->holding_at_hub = true;
}

void botbod_speak_pacer_set_pace(botbod_speak_pacer_t *p, uint8_t pace) {
    if (!p) {
        return;
    }
    p->pace = (pace <= (uint8_t)BOTBOD_PACE_LIVELY) ? pace : (uint8_t)BOTBOD_PACE_CALM;
}

void botbod_speak_pacer_on_loop_end(botbod_speak_pacer_t *p) {
    if (!p) {
        return;
    }
    /* 每完成一圈动作后在枢纽帧 F_0 插入短暂自然呼吸留白，彻底消除机械永动循环感 */
    if (p->pace == (uint8_t)BOTBOD_PACE_LIVELY) {
        p->loop_pause_ms = 90u;
    } else if (p->pace == (uint8_t)BOTBOD_PACE_NORMAL) {
        p->loop_pause_ms = 160u;
    } else {
        p->loop_pause_ms = 240u;
    }
    p->phase_q8 = 0u;
}

bool botbod_speak_pacer_next_tick(botbod_speak_pacer_t *p,
                                  uint32_t dt_ms,
                                  float audio_level,
                                  bool audio_playing,
                                  bool at_hub_frame) {
    if (!p) {
        return true;
    }
    if (dt_ms < 4u) dt_ms = 4u;
    if (dt_ms > 60u) dt_ms = 60u;

    if (audio_level < 0.0f) audio_level = 0.0f;
    if (audio_level > 1.0f) audio_level = 1.0f;
    float target_env = audio_playing ? audio_level : 0.0f;

    /* 一阶攻击快、回落利落包络平滑，精准贴合中文短句起音与 200ms 级换气停顿 */
    float alpha = (target_env > p->env_smooth) ? 0.38f : 0.26f;
    p->env_smooth += alpha * (target_env - p->env_smooth);
    if (p->env_smooth < 0.004f) {
        p->env_smooth = 0.0f;
    }

    /* 施密特滞回声活检测：避免背景底噪引起抖动，同时确保句间 200ms 停顿敏捷收稳 */
    if (audio_playing) {
        if (p->speaking_voiced) {
            if (p->env_smooth < 0.045f || (target_env < 0.025f && p->env_smooth < 0.09f)) {
                p->speaking_voiced = false;
            }
        } else {
            if (p->env_smooth >= 0.055f || target_env >= 0.065f) {
                p->speaking_voiced = true;
            }
        }
    } else {
        p->speaking_voiced = false;
    }

    if (p->speaking_voiced) {
        p->silence_ms = 0u;
        p->voice_phase_ms = (p->voice_phase_ms + dt_ms) % 640u;
    } else {
        if (p->silence_ms < 10000u) {
            p->silence_ms += dt_ms;
        }
    }

    /* 句间换气静音 >= 180 ms（或音频尚未开播）：抵达枢纽首帧 F_0 后安稳静候，不空嘴瞎比划 */
    if (!p->speaking_voiced && (!audio_playing || p->silence_ms >= 180u)) {
        if (at_hub_frame) {
            p->holding_at_hub = true;
            p->phase_q8 = 0u;
            return false;
        }
        /* 若动作正播在半途，温和收势走回枢纽首帧 F_0 再停稳（约 24 源帧/秒） */
        p->holding_at_hub = false;
        p->phase_q8 += (24u * dt_ms * 256u) / 1000u;
        if (p->phase_q8 >= 256u) {
            p->phase_q8 -= 256u;
            if (p->phase_q8 >= 256u) {
                p->phase_q8 = 0u;
            }
            return true;
        }
        return false;
    }

    /* 每圈结束后的短呼吸停顿（仅停于枢纽首帧 F_0，遇强音可微幅缩短） */
    if (at_hub_frame && p->loop_pause_ms > 0u) {
        uint32_t dec = (p->env_smooth > 0.35f) ? ((dt_ms * 3u) / 2u) : dt_ms;
        if (dec >= p->loop_pause_ms) {
            p->loop_pause_ms = 0u;
        } else {
            p->loop_pause_ms -= dec;
            p->holding_at_hub = true;
            return false;
        }
    }

    /* 出声期间按语境档位 + 实时音量包络折算目标源帧率（从容自然，彻底告别 60 FPS 1 秒狂抽） */
    p->holding_at_hub = false;
    uint32_t base_fps = 22u;
    uint32_t gain_fps = 10u;
    if (p->pace == (uint8_t)BOTBOD_PACE_LIVELY) {
        base_fps = 30u;
        gain_fps = 14u;
    } else if (p->pace == (uint8_t)BOTBOD_PACE_NORMAL) {
        base_fps = 26u;
        gain_fps = 12u;
    }
    uint32_t eff_fps = base_fps + (uint32_t)(p->env_smooth * (float)gain_fps + 0.5f);
    p->phase_q8 += (eff_fps * dt_ms * 256u) / 1000u;
    if (p->phase_q8 >= 256u) {
        p->phase_q8 -= 256u;
        if (p->phase_q8 >= 256u) {
            p->phase_q8 = 0u;
        }
        return true;
    }
    return false;
}

int botbod_speak_pacer_get_voice_offset_q8(const botbod_speak_pacer_t *p) {
    if (!p || p->env_smooth <= 0.02f) {
        return 0;
    }
    /* 纯整数对称三角波（周期 640 ms），最大垂直微韵律幅度 <= 1.5 px (384 Q8)，零浮点库依赖 */
    uint32_t ph = p->voice_phase_ms % 640u;
    int32_t tri_q8 = 0; /* -256 .. +256 */
    if (ph < 160u) {
        tri_q8 = (int32_t)((ph * 256u) / 160u);
    } else if (ph < 480u) {
        tri_q8 = 256 - (int32_t)(((ph - 160u) * 512u) / 320u);
    } else {
        tri_q8 = -256 + (int32_t)(((ph - 480u) * 256u) / 160u);
    }
    /* 1.5 px = 384 Q8 */
    int32_t amp_q8 = (int32_t)(p->env_smooth * 384.0f);
    if (amp_q8 > 384) amp_q8 = 384;
    return (int)((tri_q8 * amp_q8) / 256);
}
