/*
 * Copyright (c) BotBod Contributors
 * BotBod SF32LB52 60 FPS 角色播控引擎实现
 * - 完整复刻微雪 1.75C 标杆体验：唯一全局中立基准（idle #30）、三段式起势/闭环/收势、
 *   8 帧物理隔离双槽实时叠化（含二次打断重入保护）、微呼吸平滑归零与 0.65s 回气余韵、
 *   3.4~5.6s 自然眨眼、四段点击连招与 180°/360° 翻转二段大招。
 * SPDX-License-Identifier: Apache-2.0
 */

#include "botbod_sf32_player.h"

#include <math.h>
#include <string.h>

static const uint8_t k_xfade_w32[BOTBOD_SF32_XFADE_FRAMES] = {
    4u, 7u, 11u, 16u, 22u, 27u, 30u, 32u,
};

static inline int16_t round_q8_px(int32_t q8) {
    return (int16_t)((q8 >= 0) ? ((q8 + 128) / 256) : ((q8 - 128) / 256));
}

static uint32_t next_blink_interval_ms(botbod_sf32_player_t *pl) {
    pl->blink_rng = pl->blink_rng * 1664525u + 1013904223u;
    return 3400u + ((pl->blink_rng >> 16) % 2200u);
}

static inline bool is_flip_phase1(const botbod_sf32_player_t *pl, int64_t now_ms,
                                  int64_t *out_age_ms) {
    int64_t age = now_ms - pl->flip_fx_start_ms;
    if (age >= 0 && age < 1100LL) {
        if (out_age_ms) *out_age_ms = age;
        return true;
    }
    return false;
}

static inline bool clip_is_three_stage(const botbod_sf32_bbdv_clip_t *c) {
    return c != NULL &&
           ((c->flags & BOTBOD_SF32_BBDV_CLIP_THREE_STAGE) != 0u) &&
           ((c->flags & BOTBOD_SF32_BBDV_CLIP_SEAMLESS_LOOP) != 0u) &&
           (c->loop_start_rel >= 1u) &&
           (c->loop_end_rel >= (uint32_t)c->loop_start_rel + 2u) &&
           ((uint32_t)c->loop_end_rel + 1u < c->frame_count);
}

static int32_t step_breath_q8(botbod_sf32_player_t *pl, int64_t now_ms,
                              bool is_idle_still, bool fast_zero) {
    if (is_idle_still) {
        if (!pl->breath_in_idle) {
            pl->breath_in_idle = true;
            pl->breath_phase_start_ms = now_ms;
            pl->breath_decay_from_q8 = 0;
            if (pl->last_major_state != 0u && pl->last_major_state != 6u) {
                pl->afterglow_start_ms = now_ms;
                pl->next_blink_ms = now_ms + 550LL;
                pl->last_major_state = 0u;
            }
        }
        int64_t dt_ms = now_ms - pl->breath_phase_start_ms;
        if (dt_ms < 0) dt_ms = 0;
        float phase = (float)dt_ms * (6.2831853f / 3200.0f);
        float amp_px = 1.90f;
        float sigh_px = 0.0f;
        int64_t ag_ms = now_ms - pl->afterglow_start_ms;
        if (ag_ms >= 0 && ag_ms < 650LL) {
            float u = (float)ag_ms / 650.0f;
            amp_px = 1.90f + 0.65f * 0.5f * (1.0f + cosf(3.14159265f * u));
            sigh_px = 0.55f * sinf(3.14159265f * u);
        }
        int32_t target = (int32_t)lrintf((amp_px * sinf(phase) + sigh_px) * 256.0f);
        int32_t delta = target - pl->breath_cur_q8;
        if (delta > 64) {
            target = pl->breath_cur_q8 + 64;
        } else if (delta < -64) {
            target = pl->breath_cur_q8 - 64;
        }
        pl->breath_cur_q8 = target;
        return target;
    }

    if (pl->breath_in_idle) {
        pl->breath_in_idle = false;
        pl->breath_decay_start_ms = now_ms;
        pl->breath_decay_from_q8 = pl->breath_cur_q8;
    }
    if (pl->breath_decay_from_q8 != 0) {
        int64_t dur = fast_zero ? 80LL : 150LL;
        int64_t d_ms = now_ms - pl->breath_decay_start_ms;
        if (d_ms >= 0 && d_ms < dur) {
            float t = (float)d_ms / (float)dur;
            float s = 1.0f - t * t * (3.0f - 2.0f * t);
            pl->breath_cur_q8 = (int32_t)lrintf((float)pl->breath_decay_from_q8 * s);
        } else {
            pl->breath_cur_q8 = 0;
            pl->breath_decay_from_q8 = 0;
        }
    } else {
        pl->breath_cur_q8 = 0;
    }
    return pl->breath_cur_q8;
}

static uint16_t resolve_want_state(botbod_sf32_player_t *pl, int64_t now_ms) {
    uint16_t target = pl->approval_override ? 4u : (uint16_t)pl->mood_state;
    if (target > 5u) target = 0u;

    if (pl->demo_mode) {
        static const uint16_t k_demo_seq[6] = {0u, 1u, 2u, 3u, 4u, 5u};
        uint64_t elapsed = (now_ms >= pl->demo_start_ms) ? (uint64_t)(now_ms - pl->demo_start_ms) : 0ULL;
        target = k_demo_seq[(elapsed / 2600ULL) % 6u];
    } else if (target != 4u) {
        int64_t flip_age = now_ms - pl->flip_fx_start_ms;
        if (flip_age >= 0 && flip_age < 1100LL) {
            target = 0u;
        } else if (flip_age >= 1100LL && flip_age < 2500LL) {
            target = 5u;
        } else if (now_ms - pl->combo_ts_ms < 2100LL) {
            uint8_t stg = pl->combo_stage;
            target = (stg == 1u) ? 1u : ((stg == 2u) ? 2u : ((stg == 3u) ? 3u : 5u));
        }
    }

    uint16_t eff = target;
    if (pl->oneshot_done_state != 0xFFFFu) {
        if (target == pl->oneshot_done_state) {
            eff = 0u;
        } else {
            pl->oneshot_done_state = 0xFFFFu;
        }
    }
    return eff;
}

static uint32_t compute_pose_rel_frame(const botbod_sf32_player_t *pl,
                                       const botbod_sf32_bbdv_clip_t *pose_clip,
                                       int64_t now_ms) {
    uint32_t max_rel = (pose_clip->frame_count > 1u) ? (pose_clip->frame_count - 1u) : 0u;
    uint32_t center_rel = max_rel / 2u;
    float norm = 0.0f;
    int64_t flip_age = 0;
    if (pl->demo_mode) {
        norm = 0.92f * sinf((float)(uint32_t)now_ms * 0.0032f);
    } else if (is_flip_phase1(pl, now_ms, &flip_age)) {
        if (flip_age >= 1060LL) {
            norm = 0.0f;
        } else {
            float p = (float)flip_age / 1060.0f;
            if (p < 0.0f) p = 0.0f;
            if (p > 1.0f) p = 1.0f;
            float env = expf(-0.95f * p) * 0.5f * (1.0f + cosf(3.14159265f * p));
            norm = env * sinf(5.0f * 3.14159265f * p);
        }
    }
    if (norm < -1.0f) norm = -1.0f;
    if (norm > 1.0f) norm = 1.0f;
    int rel = (int)lrintf((float)center_rel + norm * (float)center_rel);
    if (rel < 0) rel = 0;
    if ((uint32_t)rel > max_rel) rel = (int)max_rel;
    return (uint32_t)rel;
}

bool botbod_sf32_player_init(botbod_sf32_player_t *pl,
                             const uint8_t *xip_base, size_t xip_size,
                             botbod_sf32_bbdv_frame_t *frame_table_buf, size_t max_frames,
                             uint16_t *slot0_rgb565, uint16_t *slot1_rgb565,
                             uint16_t slot_stride_px, int64_t now_ms) {
    if (!pl || !xip_base || !frame_table_buf || !slot0_rgb565 || !slot1_rgb565) {
        return false;
    }
    memset(pl, 0, sizeof(*pl));
    if (!botbod_sf32_bbdv_open_xip(xip_base, xip_size, &pl->hdr, frame_table_buf, max_frames)) {
        return false;
    }
    if (slot_stride_px < pl->hdr.width) {
        return false;
    }
    pl->xip_base = xip_base;
    pl->xip_size = xip_size;
    pl->frames = frame_table_buf;
    pl->max_frames = max_frames;
    pl->slots[0] = slot0_rgb565;
    pl->slots[1] = slot1_rgb565;
    pl->slot_w = pl->hdr.width;
    pl->slot_h = pl->hdr.height;
    pl->slot_stride = slot_stride_px;
    pl->slot_fidx[0] = 0xFFFFFFFFu;
    pl->slot_fidx[1] = 0xFFFFFFFFu;
    pl->front_slot = 0u;
    pl->active_state = 0xFFFFu;
    pl->oneshot_done_state = 0xFFFFu;
    pl->queued_state = 0xFFFFu;
    pl->need_keyframe = true;
    pl->blink_rng = 0x5A17C391u;
    pl->next_blink_ms = now_ms + 2400LL;
    pl->flip_fx_start_ms = now_ms - 100000LL;
    pl->tap_ts_ms = now_ms - 100000LL;
    pl->combo_ts_ms = now_ms - 100000LL;
    pl->afterglow_start_ms = now_ms - 100000LL;
    pl->ready = true;
    return true;
}

void botbod_sf32_player_set_mood(botbod_sf32_player_t *pl, uint8_t mood_state) {
    if (!pl) return;
    pl->mood_state = mood_state;
}

void botbod_sf32_player_set_demo(botbod_sf32_player_t *pl, bool enabled, int64_t now_ms) {
    if (!pl) return;
    pl->demo_mode = enabled;
    if (enabled) {
        pl->demo_start_ms = now_ms;
    }
}

void botbod_sf32_player_set_approval(botbod_sf32_player_t *pl, bool active) {
    if (!pl) return;
    if (!pl->approval_override && active) {
        pl->interrupt_seq++;
    }
    pl->approval_override = active;
}

void botbod_sf32_player_trigger_tap(botbod_sf32_player_t *pl, int16_t x, int16_t y, int64_t now_ms) {
    if (!pl) return;
    uint8_t next_stage = 1u;
    if (now_ms - pl->combo_ts_ms < 2800LL) {
        next_stage = (uint8_t)((pl->combo_stage % 4u) + 1u);
    }
    pl->tap_x = x;
    pl->tap_y = y;
    pl->tap_ts_ms = now_ms;
    pl->combo_stage = next_stage;
    pl->combo_ts_ms = now_ms;
    pl->oneshot_done_state = 0xFFFFu;
    pl->interrupt_seq++;
}

void botbod_sf32_player_trigger_flip_fx(botbod_sf32_player_t *pl, int64_t now_ms) {
    if (!pl) return;
    pl->flip_fx_start_ms = now_ms;
    pl->tap_x = (int16_t)(pl->slot_w / 2u);
    pl->tap_y = (int16_t)(pl->slot_h / 2u);
    pl->tap_ts_ms = now_ms;
    pl->combo_stage = 4u;
    pl->oneshot_done_state = 0xFFFFu;
    pl->interrupt_seq++;
}

bool botbod_sf32_player_step(botbod_sf32_player_t *pl, int64_t now_ms,
                             botbod_sf32_render_out_t *out) {
    if (!pl || !pl->ready || !out) {
        return false;
    }
    memset(out, 0, sizeof(*out));
    out->blend_slot = -1;
    out->blend_w32 = 32u;

    uint16_t want_state = resolve_want_state(pl, now_ms);
    bool urgent_interrupt = (pl->interrupt_seq != pl->seen_interrupt_seq);
    pl->seen_interrupt_seq = pl->interrupt_seq;

    bool can_xfade = !pl->need_keyframe && (pl->slot_fidx[pl->front_slot] != 0xFFFFFFFFu);

    const botbod_sf32_bbdv_clip_t *idle_clip = botbod_sf32_bbdv_find_clip(&pl->hdr, 0u);
    uint32_t idle_center_fidx =
        (idle_clip && (idle_clip->flags & BOTBOD_SF32_BBDV_CLIP_POSE_AXIS) != 0u)
            ? (idle_clip->start_frame +
               ((idle_clip->frame_count > 1u) ? ((idle_clip->frame_count - 1u) / 2u) : 0u))
            : (idle_clip ? idle_clip->start_frame : 0u);

    uint16_t eff_state = want_state;
    bool start_xfade = false;
    bool outro_just_finished = false;
    bool prev_valid = !pl->need_keyframe && (pl->active_state != 0xFFFFu);
    uint16_t prev_state = pl->active_state;
    uint32_t prev_frame = pl->cur_frame;
    int32_t prev_breath_q8 = pl->breath_cur_q8;

    if (prev_valid) {
        const botbod_sf32_bbdv_clip_t *prev_clip = botbod_sf32_bbdv_find_clip(&pl->hdr, prev_state);
        if (prev_state != want_state) {
            if (prev_clip && clip_is_three_stage(prev_clip)) {
                uint32_t rel = (prev_frame >= prev_clip->start_frame)
                                   ? (prev_frame - prev_clip->start_frame)
                                   : 0u;
                bool graceful_exit = !urgent_interrupt && (want_state == 0u || pl->demo_mode);
                if (rel + 1u >= prev_clip->frame_count) {
                    pl->exiting_to_outro = false;
                    pl->queued_state = 0xFFFFu;
                    outro_just_finished = true;
                } else if (graceful_exit && rel >= 3u) {
                    pl->exiting_to_outro = true;
                    pl->queued_state = want_state;
                    eff_state = prev_state;
                } else {
                    pl->exiting_to_outro = false;
                    pl->queued_state = 0xFFFFu;
                    if (can_xfade && rel > 0u) {
                        start_xfade = true;
                    }
                }
            } else if (prev_state == 5u && prev_clip &&
                       (prev_clip->flags & BOTBOD_SF32_BBDV_CLIP_LOOP) == 0u) {
                uint32_t rel = (prev_frame >= prev_clip->start_frame)
                                   ? (prev_frame - prev_clip->start_frame)
                                   : 0u;
                if (rel + 1u >= prev_clip->frame_count) {
                    outro_just_finished = true;
                } else if (!urgent_interrupt && want_state == 0u) {
                    eff_state = prev_state;
                } else if (can_xfade && rel > 0u) {
                    start_xfade = true;
                }
            } else if (prev_state == 6u) {
                bool at_neutral = (prev_clip != NULL) &&
                                  (prev_frame == prev_clip->start_frame ||
                                   prev_frame + 1u >= prev_clip->start_frame + prev_clip->frame_count);
                if (want_state != 0u && can_xfade && !at_neutral) {
                    start_xfade = true;
                }
            } else if (prev_state == 0u) {
                if (can_xfade && prev_frame != idle_center_fidx) {
                    start_xfade = true;
                }
            } else if (can_xfade) {
                start_xfade = true;
            }
        } else {
            if (prev_clip && clip_is_three_stage(prev_clip)) {
                uint32_t rel = (prev_frame >= prev_clip->start_frame)
                                   ? (prev_frame - prev_clip->start_frame)
                                   : 0u;
                if (rel > prev_clip->loop_end_rel && rel + 3u < prev_clip->frame_count && can_xfade) {
                    pl->exiting_to_outro = false;
                    pl->queued_state = 0xFFFFu;
                    pl->active_state = 0xFFFFu;
                    start_xfade = true;
                } else {
                    pl->exiting_to_outro = false;
                    pl->queued_state = 0xFFFFu;
                }
            } else {
                pl->exiting_to_outro = false;
                pl->queued_state = 0xFFFFu;
            }
        }
    } else {
        pl->exiting_to_outro = false;
        pl->queued_state = 0xFFFFu;
    }

    const botbod_sf32_bbdv_clip_t *clip = botbod_sf32_bbdv_find_clip(&pl->hdr, eff_state);
    if (!clip) {
        return false;
    }

    bool is_pose_axis_mode = false;
    bool state_changed = false;
    bool reuse_front = false;
    int32_t off_y_q8 = 0;

    if (eff_state == 0u && (clip->flags & BOTBOD_SF32_BBDV_CLIP_POSE_AXIS) != 0u) {
        is_pose_axis_mode = true;
        bool flip_p1 = is_flip_phase1(pl, now_ms, NULL);
        if (flip_p1) {
            pl->last_major_state = 5u;
        }
        off_y_q8 = step_breath_q8(pl, now_ms, !pl->demo_mode && !flip_p1, true);
        uint32_t target_rel = compute_pose_rel_frame(pl, clip, now_ms);
        const botbod_sf32_bbdv_clip_t *blink_clip = botbod_sf32_bbdv_find_clip(&pl->hdr, 6u);

        if (pl->need_keyframe || flip_p1 || start_xfade || outro_just_finished) {
            pl->blink_active = false;
        }
        if (pl->blink_active) {
            if (!blink_clip || pl->demo_mode || flip_p1 || pl->xfade_active) {
                pl->blink_active = false;
                pl->next_blink_ms = now_ms + 2200LL;
            }
        } else if (blink_clip && !pl->demo_mode && !flip_p1 && !pl->xfade_active && !start_xfade) {
            if (now_ms >= pl->next_blink_ms) {
                pl->blink_active = true;
            }
        }

        if (pl->blink_active && blink_clip) {
            if (pl->active_state != blink_clip->state_id) {
                pl->active_state = blink_clip->state_id;
                pl->cur_frame = blink_clip->start_frame;
                pl->need_keyframe = false;
                state_changed = true;
            } else if (pl->cur_frame + 1u < blink_clip->start_frame + blink_clip->frame_count) {
                pl->cur_frame++;
                state_changed = false;
            } else {
                pl->blink_active = false;
                pl->next_blink_ms = now_ms + (int64_t)next_blink_interval_ms(pl);
                pl->active_state = clip->state_id;
                pl->cur_frame = clip->start_frame + target_rel;
                state_changed = true;
            }
        } else {
            uint32_t target_fidx = clip->start_frame + target_rel;
            bool front_exact = !pl->need_keyframe && !start_xfade &&
                               (pl->slot_fidx[pl->front_slot] == target_fidx);
            state_changed = pl->need_keyframe || start_xfade ||
                            (pl->active_state != clip->state_id) || !front_exact;
            pl->active_state = clip->state_id;
            pl->cur_frame = target_fidx;
            pl->need_keyframe = false;
            reuse_front = front_exact;
        }
    } else {
        pl->blink_active = false;
        pl->last_major_state = clip->state_id;
        off_y_q8 = step_breath_q8(pl, now_ms, false, false);
        state_changed = pl->need_keyframe || start_xfade || (pl->active_state != clip->state_id);
        if (state_changed) {
            pl->active_state = clip->state_id;
            pl->cur_frame = clip->start_frame;
            pl->need_keyframe = false;
        } else {
            uint32_t clip_end = clip->start_frame + clip->frame_count;
            uint32_t rel = (pl->cur_frame >= clip->start_frame)
                               ? (pl->cur_frame - clip->start_frame)
                               : 0u;
            if (clip_is_three_stage(clip)) {
                if (rel == clip->loop_start_rel && pl->exiting_to_outro) {
                    pl->cur_frame = clip->start_frame + clip->loop_end_rel + 1u;
                } else if (rel < clip->loop_end_rel) {
                    pl->cur_frame++;
                } else if (rel == clip->loop_end_rel) {
                    if (pl->exiting_to_outro) {
                        pl->cur_frame++;
                    } else {
                        pl->cur_frame = clip->start_frame + clip->loop_start_rel + 1u;
                    }
                } else if (pl->cur_frame + 1u < clip_end) {
                    pl->cur_frame++;
                } else {
                    uint16_t next_st = (pl->queued_state != 0xFFFFu) ? pl->queued_state : want_state;
                    pl->exiting_to_outro = false;
                    pl->queued_state = 0xFFFFu;
                    const botbod_sf32_bbdv_clip_t *next_clip =
                        botbod_sf32_bbdv_find_clip(&pl->hdr, next_st);
                    if (next_clip) {
                        pl->active_state = next_clip->state_id;
                        if (next_st == 0u &&
                            (next_clip->flags & BOTBOD_SF32_BBDV_CLIP_POSE_AXIS) != 0u) {
                            pl->cur_frame = next_clip->start_frame +
                                            compute_pose_rel_frame(pl, next_clip, now_ms);
                            off_y_q8 = step_breath_q8(pl, now_ms, !pl->demo_mode, true);
                            is_pose_axis_mode = true;
                        } else {
                            pl->cur_frame = next_clip->start_frame;
                        }
                        state_changed = true;
                    }
                }
            } else if (pl->cur_frame + 1u < clip_end) {
                pl->cur_frame++;
            } else if ((clip->flags & BOTBOD_SF32_BBDV_CLIP_LOOP) != 0u) {
                if ((clip->flags & BOTBOD_SF32_BBDV_CLIP_SEAMLESS_LOOP) != 0u &&
                    clip->frame_count >= 3u) {
                    pl->cur_frame = clip->start_frame + 1u;
                } else {
                    pl->cur_frame = clip->start_frame;
                }
            } else {
                pl->oneshot_done_state = clip->state_id;
                if (idle_clip) {
                    pl->active_state = idle_clip->state_id;
                    if ((idle_clip->flags & BOTBOD_SF32_BBDV_CLIP_POSE_AXIS) != 0u) {
                        pl->cur_frame = idle_clip->start_frame +
                                        compute_pose_rel_frame(pl, idle_clip, now_ms);
                        off_y_q8 = step_breath_q8(pl, now_ms, !pl->demo_mode, true);
                        is_pose_axis_mode = true;
                    } else {
                        pl->cur_frame = idle_clip->start_frame;
                    }
                    state_changed = true;
                }
            }
        }
    }

    /* 物理隔离双槽 8 帧实时叠化（含前半程二次打断重入保护） */
    if (start_xfade && can_xfade) {
        if (pl->xfade_active && pl->xfade_step <= 3u && pl->xfade_old_slot < 2u &&
            pl->slot_fidx[pl->xfade_old_slot] != 0xFFFFFFFFu) {
            /* 保留已冻结旧槽不动，新动作从低权重平滑切入 */
        } else {
            pl->xfade_old_slot = pl->front_slot;
            pl->xfade_old_off_y_q8 = prev_breath_q8;
        }
        pl->xfade_active = true;
        pl->xfade_step = 0u;
        if (!is_pose_axis_mode) {
            pl->breath_in_idle = false;
            pl->breath_decay_from_q8 = 0;
            pl->breath_cur_q8 = 0;
            off_y_q8 = 0;
        }
    }

    uint8_t target_slot = pl->front_slot;
    if (pl->xfade_active) {
        target_slot = (uint8_t)(1u - pl->xfade_old_slot);
    }

    const botbod_sf32_bbdv_frame_t *fd = &pl->frames[pl->cur_frame];
    bool is_kf = (fd->flags & BOTBOD_SF32_BBDV_FRAME_KEYFRAME) != 0u;

    /* 若目标槽位并非上一帧且本次要解差分帧，先补齐当前槽位的起始关键帧（极少见保护） */
    if (!reuse_front) {
        if (!is_kf && pl->slot_fidx[target_slot] == 0xFFFFFFFFu) {
            const botbod_sf32_bbdv_clip_t *c_now =
                botbod_sf32_bbdv_find_clip(&pl->hdr, pl->active_state);
            if (c_now) {
                const botbod_sf32_bbdv_frame_t *kfd = &pl->frames[c_now->start_frame];
                (void)botbod_sf32_bbdv_decode_frame(
                    pl->xip_base + kfd->data_offset, kfd->data_bytes, kfd->flags,
                    false, kfd->data_crc32,
                    pl->slots[target_slot], pl->slot_w, pl->slot_h, pl->slot_stride);
                pl->slot_fidx[target_slot] = c_now->start_frame;
            }
        }
        bool ok = botbod_sf32_bbdv_decode_frame(
            pl->xip_base + fd->data_offset, fd->data_bytes, fd->flags,
            false, fd->data_crc32,
            pl->slots[target_slot], pl->slot_w, pl->slot_h, pl->slot_stride);
        if (!ok) {
            pl->need_keyframe = true;
            return false;
        }
        pl->slot_fidx[target_slot] = pl->cur_frame;
        pl->front_slot = target_slot;
        pl->decoded_frames++;
        out->slot_updated = true;
    } else {
        pl->skipped_frames++;
        out->slot_updated = false;
    }

    if (pl->xfade_active) {
        uint8_t w32 = k_xfade_w32[pl->xfade_step < BOTBOD_SF32_XFADE_FRAMES
                                      ? pl->xfade_step
                                      : (BOTBOD_SF32_XFADE_FRAMES - 1u)];
        out->blend_slot = (int8_t)pl->xfade_old_slot;
        out->blend_off_y_px = round_q8_px(pl->xfade_old_off_y_q8);
        out->blend_w32 = w32;
        pl->xfade_step++;
        if (pl->xfade_step >= BOTBOD_SF32_XFADE_FRAMES || w32 >= 32u) {
            pl->xfade_active = false;
            pl->xfade_step = 0u;
        }
    }

    out->valid = true;
    out->full_redraw = state_changed || is_kf || (out->blend_slot >= 0);
    out->front_slot = pl->front_slot;
    out->front_off_y_q8 = off_y_q8;
    out->front_off_y_px = round_q8_px(off_y_q8);
    out->active_state = pl->active_state;
    out->active_frame = pl->cur_frame;
    out->combo_stage = (now_ms - pl->combo_ts_ms <= 2200LL) ? pl->combo_stage : 0u;
    int64_t tap_age = now_ms - pl->tap_ts_ms;
    if (tap_age >= 0 && tap_age < 680LL) {
        out->tap_fx_active = true;
        out->tap_x = pl->tap_x;
        out->tap_y = pl->tap_y;
        out->tap_age_ms = (uint32_t)tap_age;
    }
    return true;
}

static inline uint16_t blend_rgb565_w32(uint16_t old_px, uint16_t cur_px, uint32_t w32) {
    if (old_px == cur_px) return cur_px;
    uint32_t iw = 32u - w32;
    /* 32-bit 通道打包单次乘加：g|r|b 展开到 0x07E0F81F 掩码一次完成三通道融合 */
    uint32_t a = ((uint32_t)old_px | ((uint32_t)old_px << 16)) & 0x07E0F81Fu;
    uint32_t b = ((uint32_t)cur_px | ((uint32_t)cur_px << 16)) & 0x07E0F81Fu;
    uint32_t m = ((a * iw + b * w32) >> 5) & 0x07E0F81Fu;
    return (uint16_t)(m | (m >> 16));
}

void botbod_sf32_blend_rgb565_rows(uint16_t *dst_fb, uint16_t dst_w, uint16_t dst_h,
                                   uint16_t dst_x0, int16_t dst_y_center,
                                   const uint16_t *cur_slot, int16_t cur_off_y,
                                   const uint16_t *old_slot, int16_t old_off_y,
                                   uint16_t src_w, uint16_t src_h, uint16_t src_stride,
                                   uint8_t w32) {
    if (!dst_fb || !cur_slot || dst_x0 >= dst_w) return;
    uint16_t copy_w = src_w;
    if ((uint32_t)dst_x0 + copy_w > dst_w) {
        copy_w = (uint16_t)(dst_w - dst_x0);
    }

    int cur_y0 = (int)dst_y_center + (int)cur_off_y;
    int old_y0 = (int)dst_y_center + (int)old_off_y;
    bool do_blend = (old_slot != NULL && w32 < 32u);

    for (int y = 0; y < (int)dst_h; ++y) {
        uint16_t *drow = dst_fb + (size_t)y * dst_w;
        int cy = y - cur_y0;
        int oy = y - old_y0;
        bool has_c = (cy >= 0 && cy < (int)src_h);
        bool has_o = do_blend && (oy >= 0 && oy < (int)src_h);

        if (!has_c && !has_o) {
            memset(drow, 0, (size_t)dst_w * sizeof(uint16_t));
            continue;
        }
        if (dst_x0 > 0u) {
            memset(drow, 0, (size_t)dst_x0 * sizeof(uint16_t));
        }
        if ((uint32_t)dst_x0 + copy_w < dst_w) {
            memset(drow + dst_x0 + copy_w, 0,
                   (size_t)(dst_w - dst_x0 - copy_w) * sizeof(uint16_t));
        }

        uint16_t *dp = drow + dst_x0;
        if (!do_blend) {
            memcpy(dp, cur_slot + (size_t)cy * src_stride, (size_t)copy_w * sizeof(uint16_t));
        } else if (has_c && has_o) {
            const uint16_t *cp = cur_slot + (size_t)cy * src_stride;
            const uint16_t *op = old_slot + (size_t)oy * src_stride;
            for (uint16_t x = 0u; x < copy_w; ++x) {
                dp[x] = blend_rgb565_w32(op[x], cp[x], w32);
            }
        } else if (has_c) {
            const uint16_t *cp = cur_slot + (size_t)cy * src_stride;
            for (uint16_t x = 0u; x < copy_w; ++x) {
                dp[x] = blend_rgb565_w32(0u, cp[x], w32);
            }
        } else {
            const uint16_t *op = old_slot + (size_t)oy * src_stride;
            for (uint16_t x = 0u; x < copy_w; ++x) {
                dp[x] = blend_rgb565_w32(op[x], 0u, w32);
            }
        }
    }
}
