/*
 * Copyright (c) BotBod Contributors
 * BotBod voice.session 全双工实时语音通话纯 C11 状态机、播报期防回声门控与瞬时打断屏蔽核
 * 零堆分配、零硬件耦合，支持主机侧 ASan/UBSan 穷举验证与微雪 1.75C 实机共用
 * SPDX-License-Identifier: Apache-2.0
 */

#include "botbod_core.h"

#include <stdio.h>
#include <string.h>

static void vs_copy_str(char *dst, size_t cap, const char *src) {
    if (!dst || cap == 0u) {
        return;
    }
    if (!src || !src[0]) {
        dst[0] = '\0';
        return;
    }
    size_t n = strlen(src);
    if (n >= cap) {
        n = cap - 1u;
    }
    memcpy(dst, src, n);
    dst[n] = '\0';
}

static void vs_clear_active_fields(botbod_voice_session_sm_t *sm) {
    sm->state = BOTBOD_VS_IDLE;
    sm->session_id[0] = '\0';
    sm->bot_id[0] = '\0';
    sm->opened_req_ms = 0ULL;
    sm->active_since_ms = 0ULL;
    sm->last_generation_id = 0u;
    sm->downlink_was_active = false;
    sm->echo_gate_until_ms = 0ULL;
    sm->echo_gated_now = false;
    sm->awaiting_barge_ack = false;
    sm->barge_sent_ms = 0ULL;
}

void botbod_vs_reset(botbod_voice_session_sm_t *sm, bool clear_hub_rejected) {
    if (!sm) {
        return;
    }
    if (clear_hub_rejected) {
        /* 彻底初始化或新连接复位：直接整块清零，严禁读取可能尚未初始化的字段 */
        memset(sm, 0, sizeof(*sm));
        sm->sample_rate_hz = 16000u;
        sm->frame_ms = 20u;
        return;
    }
    bool keep_rejected = sm->hub_rejected;
    uint32_t keep_seq = sm->session_seq;
    memset(sm, 0, sizeof(*sm));
    sm->session_seq = keep_seq;
    sm->sample_rate_hz = 16000u;
    sm->frame_ms = 20u;
    sm->hub_rejected = keep_rejected;
}

bool botbod_vs_can_start(const botbod_voice_session_sm_t *sm,
                         bool ws_connected,
                         bool bot_realtime_voice) {
    if (!sm) {
        return false;
    }
    return ws_connected && bot_realtime_voice && !sm->hub_rejected;
}

bool botbod_vs_begin_open(botbod_voice_session_sm_t *sm,
                          const char *bot_id,
                          uint64_t now_ms,
                          char *out_sid,
                          size_t sid_cap) {
    if (!sm) {
        return false;
    }
    vs_clear_active_fields(sm);
    sm->session_seq++;
    if (sm->session_seq == 0u) {
        sm->session_seq = 1u;
    }
    snprintf(sm->session_id, sizeof(sm->session_id), "vs-%lu", (unsigned long)sm->session_seq);
    vs_copy_str(sm->bot_id, sizeof(sm->bot_id), bot_id);
    sm->sample_rate_hz = 16000u;
    sm->frame_ms = 20u;
    sm->state = BOTBOD_VS_OPENING;
    sm->opened_req_ms = now_ms;
    sm->active_since_ms = 0ULL;
    if (out_sid && sid_cap > 0u) {
        vs_copy_str(out_sid, sid_cap, sm->session_id);
    }
    return true;
}

bool botbod_vs_on_opened(botbod_voice_session_sm_t *sm,
                         const char *session_id,
                         const char *reason,
                         uint32_t sample_rate_hz,
                         uint8_t frame_ms,
                         uint64_t now_ms,
                         bool *out_was_barge_ack) {
    if (out_was_barge_ack) {
        *out_was_barge_ack = false;
    }
    if (!sm || sm->state == BOTBOD_VS_IDLE || !session_id || !session_id[0]) {
        return false;
    }
    if (strcmp(sm->session_id, session_id) != 0) {
        return false;
    }
    if (sample_rate_hz == 16000u || sample_rate_hz == 24000u || sample_rate_hz == 48000u) {
        sm->sample_rate_hz = sample_rate_hz;
    }
    if (frame_ms == 10u || frame_ms == 20u || frame_ms == 40u) {
        sm->frame_ms = frame_ms;
    }
    bool is_barge_ack = (reason && strcmp(reason, "barge_in_acknowledged") == 0);
    if (is_barge_ack) {
        /* 收到网关按 TCP 顺序回发的打断确认屏障：此后的下行帧均属新一轮对话，立即放行 */
        sm->awaiting_barge_ack = false;
        sm->barge_sent_ms = 0ULL;
        if (out_was_barge_ack) {
            *out_was_barge_ack = true;
        }
    }
    if (sm->state == BOTBOD_VS_OPENING) {
        sm->state = BOTBOD_VS_ACTIVE;
        sm->active_since_ms = now_ms;
        sm->downlink_was_active = false;
        sm->echo_gate_until_ms = 0ULL;
        sm->echo_gated_now = false;
    }
    return true;
}

bool botbod_vs_on_upstream_barge_in(botbod_voice_session_sm_t *sm,
                                    const char *session_id,
                                    uint32_t generation_id,
                                    uint64_t now_ms) {
    if (!sm || sm->state == BOTBOD_VS_IDLE || !session_id || !session_id[0]) {
        return false;
    }
    if (strcmp(sm->session_id, session_id) != 0) {
        return false;
    }
    if (generation_id > 0u && generation_id <= sm->last_generation_id) {
        return false;
    }
    if (generation_id > 0u) {
        sm->last_generation_id = generation_id;
    }
    sm->upstream_barge_count++;
    sm->downlink_was_active = false;
    sm->echo_gate_until_ms = now_ms + BOTBOD_VS_ECHO_TAIL_BARGE_MS;
    sm->echo_gated_now = true;
    return true;
}

bool botbod_vs_trigger_local_barge_in(botbod_voice_session_sm_t *sm,
                                      uint64_t now_ms,
                                      char *out_sid,
                                      size_t sid_cap) {
    if (!sm || sm->state != BOTBOD_VS_ACTIVE || sm->session_id[0] == '\0') {
        return false;
    }
    /* 按键瞬时打断：立即架设下行旧帧屏蔽屏障，并将防回声尾窗压至极短 80 ms 硬件余音窗口 */
    sm->awaiting_barge_ack = true;
    sm->barge_sent_ms = now_ms;
    sm->downlink_was_active = false;
    sm->echo_gate_until_ms = now_ms + BOTBOD_VS_ECHO_TAIL_BARGE_MS;
    sm->echo_gated_now = true;
    sm->barge_in_count++;
    if (out_sid && sid_cap > 0u) {
        vs_copy_str(out_sid, sid_cap, sm->session_id);
    }
    return true;
}

bool botbod_vs_allow_downlink_audio(botbod_voice_session_sm_t *sm,
                                    uint64_t now_ms) {
    if (!sm || sm->state == BOTBOD_VS_IDLE) {
        return true;
    }
    if (sm->state == BOTBOD_VS_OPENING) {
        /* 握手尚未收到 opened 前一律屏蔽旧单回合/旧会话残留滞后下行音频帧 */
        sm->rx_dropped_barge_frames++;
        return false;
    }
    if (!sm->awaiting_barge_ack) {
        return true;
    }
    if (now_ms >= sm->barge_sent_ms &&
        (now_ms - sm->barge_sent_ms) >= BOTBOD_VS_BARGE_ACK_TIMEOUT_MS) {
        /* 兜底超时释放，防止异常网关未回 barge_in_acknowledged 造成永久静音 */
        sm->awaiting_barge_ack = false;
        sm->barge_sent_ms = 0ULL;
        return true;
    }
    sm->rx_dropped_barge_frames++;
    return false;
}

void botbod_vs_note_downlink_audio_rx(botbod_voice_session_sm_t *sm,
                                      uint64_t now_ms) {
    if (!sm || sm->state != BOTBOD_VS_ACTIVE) {
        return;
    }
    sm->downlink_was_active = true;
    uint64_t until = now_ms + BOTBOD_VS_ECHO_TAIL_NORMAL_MS;
    if (until > sm->echo_gate_until_ms) {
        sm->echo_gate_until_ms = until;
    }
    sm->echo_gated_now = true;
}

bool botbod_vs_eval_uplink_echo_gate(botbod_voice_session_sm_t *sm,
                                     bool rx_audio_queued,
                                     int64_t last_spk_write_ms,
                                     bool speaker_enabled,
                                     int volume_pct,
                                     uint64_t now_ms) {
    if (!sm || sm->state != BOTBOD_VS_ACTIVE) {
        if (sm) {
            sm->echo_gated_now = false;
        }
        return false;
    }
    /* 扬声器物理静音或音量为 0 时不存在声学回声泄漏，直接放行上行采音 */
    if (!speaker_enabled || volume_pct <= 0) {
        sm->downlink_was_active = false;
        sm->echo_gate_until_ms = 0ULL;
        sm->echo_gated_now = false;
        sm->uplink_sent_frames++;
        return true;
    }
    /* 若异常网关长期未回 barge_in_acknowledged 且无下行音频到达，按 1200 ms 兜底同步解除等待屏障 */
    if (sm->awaiting_barge_ack && now_ms >= sm->barge_sent_ms &&
        (now_ms - sm->barge_sent_ms) >= BOTBOD_VS_BARGE_ACK_TIMEOUT_MS) {
        sm->awaiting_barge_ack = false;
        sm->barge_sent_ms = 0ULL;
    }
    /* 若刚触发按键打断且正等下行回执：仅遵守极短 80 ms 余音尾窗，过期立即放行用户抢话人声 */
    if (sm->awaiting_barge_ack) {
        if (sm->echo_gate_until_ms > 0ULL && now_ms < sm->echo_gate_until_ms) {
            sm->echo_gated_now = true;
            sm->echo_gated_frames++;
            return false;
        }
        sm->downlink_was_active = false;
        sm->echo_gate_until_ms = 0ULL;
        sm->echo_gated_now = false;
        sm->uplink_sent_frames++;
        return true;
    }
    /* 正常播报期间：仅当队列仍有真实待播音频，或本轮有效播报曾发声且未过 last_spk_write_ms + 280 ms 时门控；
     * 使用物理发声时间戳作为固定锚点，杜绝布尔窗口自我滚雪球成 560 ms，也不受打断前残留旧 I2S 帧反推干扰 */
    if (rx_audio_queued) {
        sm->downlink_was_active = true;
        uint64_t until = now_ms + BOTBOD_VS_ECHO_TAIL_NORMAL_MS;
        if (until > sm->echo_gate_until_ms) {
            sm->echo_gate_until_ms = until;
        }
    }
    if (sm->downlink_was_active && last_spk_write_ms >= 0) {
        uint64_t spk_until = (uint64_t)last_spk_write_ms + BOTBOD_VS_ECHO_TAIL_NORMAL_MS;
        if (spk_until > sm->echo_gate_until_ms) {
            sm->echo_gate_until_ms = spk_until;
        }
    }
    if (rx_audio_queued || (sm->echo_gate_until_ms > 0ULL && now_ms < sm->echo_gate_until_ms)) {
        sm->echo_gated_now = true;
        sm->echo_gated_frames++;
        return false;
    }
    sm->downlink_was_active = false;
    sm->echo_gate_until_ms = 0ULL;
    sm->echo_gated_now = false;
    sm->uplink_sent_frames++;
    return true;
}

bool botbod_vs_close(botbod_voice_session_sm_t *sm,
                     char *out_sid,
                     size_t sid_cap) {
    if (!sm || sm->state == BOTBOD_VS_IDLE) {
        if (out_sid && sid_cap > 0u) {
            out_sid[0] = '\0';
        }
        return false;
    }
    if (out_sid && sid_cap > 0u) {
        vs_copy_str(out_sid, sid_cap, sm->session_id);
    }
    vs_clear_active_fields(sm);
    return true;
}

bool botbod_vs_on_remote_closed_or_error(botbod_voice_session_sm_t *sm,
                                        const char *session_id,
                                        bool is_error,
                                        bool is_protocol_unsupported) {
    if (!sm) {
        return false;
    }
    if (is_protocol_unsupported) {
        sm->hub_rejected = true;
    }
    if (sm->state == BOTBOD_VS_IDLE) {
        return is_protocol_unsupported;
    }
    if (session_id && session_id[0] != '\0' && strcmp(sm->session_id, session_id) != 0) {
        return false;
    }
    (void)is_error;
    vs_clear_active_fields(sm);
    return true;
}

bool botbod_vs_check_timeout(botbod_voice_session_sm_t *sm,
                             uint64_t now_ms,
                             bool *out_was_opening_timeout) {
    if (out_was_opening_timeout) {
        *out_was_opening_timeout = false;
    }
    if (!sm || sm->state == BOTBOD_VS_IDLE) {
        return false;
    }
    if (sm->state == BOTBOD_VS_OPENING) {
        if (now_ms >= sm->opened_req_ms &&
            (now_ms - sm->opened_req_ms) >= BOTBOD_VS_OPEN_TIMEOUT_MS) {
            if (out_was_opening_timeout) {
                *out_was_opening_timeout = true;
            }
            return true;
        }
        return false;
    }
    if (sm->state == BOTBOD_VS_ACTIVE) {
        if (now_ms >= sm->active_since_ms &&
            (now_ms - sm->active_since_ms) >= BOTBOD_VS_MAX_DURATION_MS) {
            return true;
        }
    }
    return false;
}

botbod_pwr_home_action_t botbod_vs_decide_home_pwr_action(
    const botbod_voice_session_sm_t *sm,
    bool turn_talking,
    bool rx_playing,
    bool ws_connected,
    bool bot_realtime_voice,
    bool mic_muted) {
    if (sm && sm->state == BOTBOD_VS_OPENING) {
        return BOTBOD_PWR_ACT_CLOSE_VOICE_SESSION;
    }
    if (sm && sm->state == BOTBOD_VS_ACTIVE) {
        /* 实时通话中 AI 正在播报 -> 短按按键瞬时打断；安静聆听期 -> 短按优雅挂断 */
        return rx_playing ? BOTBOD_PWR_ACT_BARGE_IN_VOICE_SESSION
                          : BOTBOD_PWR_ACT_CLOSE_VOICE_SESSION;
    }
    /* 空闲态：保留单回合播报态停声，或按能力选择开启实时语音通话 / 传统单回合对话 */
    if (!turn_talking && rx_playing) {
        return BOTBOD_PWR_ACT_STOP_TURN_PLAYOUT;
    }
    if (!turn_talking) {
        if (mic_muted) {
            return BOTBOD_PWR_ACT_NONE;
        }
        if (botbod_vs_can_start(sm, ws_connected, bot_realtime_voice)) {
            return BOTBOD_PWR_ACT_OPEN_VOICE_SESSION;
        }
        return BOTBOD_PWR_ACT_START_TURN;
    }
    return BOTBOD_PWR_ACT_END_TURN;
}
