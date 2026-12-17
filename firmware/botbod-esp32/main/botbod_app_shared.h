/*
 * Copyright (c) BotBod Contributors
 * BotBod 固件模块间内部共享接口声明
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include "botbod_core.h"
#include "botbod_wardrobe.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* 串口控制台 */
void botbod_serial_console_start(void);

/* 网络与 BBP-Lite/1.0 客户端 */
void botbod_net_prepare_prov_early(void);
void botbod_net_bbp_init(void);
void botbod_net_send_approval_decision(const botbod_ui_approval_item_t *item,
                                       bool approve, bool timed_out,
                                       bool from_touch);
void botbod_net_send_approval_choice(const botbod_ui_approval_item_t *item,
                                     int option_idx, bool timed_out,
                                     bool from_touch);
void botbod_net_send_bot_switch(const char *target_bot_id);
void botbod_net_notify_outfit_install_done(const char *outfit_id, bool ok,
                                           const char *current_outfit_id,
                                           const char *pack_id, uint32_t elapsed_ms,
                                           const char *err_msg);
void botbod_net_request_outfit_select(const char *outfit_id);
void botbod_net_request_wardrobe_auto(bool enabled);
void botbod_net_request_wardrobe_effect(const char *effect_slug);
void botbod_net_begin_voice_turn(void);
void botbod_net_push_voice_pcm(const int16_t *pcm, size_t samples, bool eos);
void botbod_net_end_voice_turn(void);
void botbod_net_clear_voice_tx_queue(void);
/* voice.session 全双工实时语音通话接口（短按进通话 + 播报期防回声门控 + 按键瞬时打断） */
bool botbod_net_can_start_voice_session(void);
bool botbod_net_is_voice_session_active(void);
bool botbod_net_is_voice_session_open(void);
bool botbod_net_is_voice_session_echo_gated(void);
botbod_pwr_home_action_t botbod_net_decide_home_pwr_action(bool turn_talking, bool mic_muted);
bool botbod_net_open_voice_session(void);
bool botbod_net_barge_in_voice_session(const char *reason);
void botbod_net_close_voice_session(const char *reason);
bool botbod_net_voice_session_eval_uplink(bool *out_echo_gated);
void botbod_net_voice_session_poll_timeout(void);
bool botbod_net_handle_voice_serial_cmd(const char *line, char *reply_buf, size_t reply_cap);
void botbod_net_clear_pairing_and_reconnect(void);
void botbod_net_request_restart(void);
void botbod_net_kick_activate(void);
bool botbod_net_is_wifi_connected(void);
bool botbod_net_is_ws_connected(void);
bool botbod_net_is_voice_tx_busy(void);
typedef struct {
    bool playing;
    bool rebuffering;
    uint32_t generation;
    uint32_t played_samples;
    uint32_t buffer_ms;
    uint32_t sample_rate_hz;
    uint32_t underruns;
    uint32_t prebuf_ms;
    uint32_t rebuf_ms;
    bool short_eos_immediate;
    char message_id[64];
} botbod_audio_playout_progress_t;

bool botbod_net_is_audio_rx_playing(void);
void botbod_net_stop_audio_playback(void);
void botbod_net_stop_audio_with_receipt(bool by_user);
uint32_t botbod_net_get_audio_rx_buffered_ms(void);
uint32_t botbod_net_get_audio_prebuf_ms(void);
bool botbod_net_get_playout_progress(botbod_audio_playout_progress_t *out);
void botbod_net_send_proactive_notice_ack(const botbod_proactive_notice_t *notice,
                                          const char *ack_text);
bool botbod_net_is_provisioned(void);
const char *botbod_net_get_node_id(void);
const char *botbod_net_get_fw_version(void);
void botbod_net_get_hub_url(char *out, size_t cap);
bool botbod_net_nvs_get_int(const char *key, int default_val, int *out_val);
bool botbod_net_nvs_set_int(const char *key, int val);
bool botbod_net_nvs_get_str(const char *key, char *out, size_t cap);
bool botbod_net_nvs_set_str(const char *key, const char *val);

/* 1.0 局域网 mDNS 自动发现与免插线手机 SoftAP 配网门户 */
bool botbod_softap_discover_hub_mdns(char *out_url, size_t cap);
bool botbod_softap_portal_start(void);
void botbod_softap_portal_stop(void);
bool botbod_softap_portal_is_active(void);
const char *botbod_softap_get_ssid(void);
void botbod_softap_notify_wifi_got_ip(void);
void botbod_softap_poll_auto_stop(void);

/* 466x466 超清 BBHD01（JPEG SIMD）与 BBPIX01 自主形象双引擎 */
typedef struct {
    uint16_t x0;
    uint16_t y0;
    uint16_t x1;
    uint16_t y1;
} botbod_avatar_rect_t;

void botbod_avatar_init(const char *saved_pack_id);
void botbod_avatar_prewarm_all_states(void);
bool botbod_avatar_set_pack(const char *pack_id);
const char *botbod_avatar_get_pack(void);
bool botbod_avatar_is_hd_ready(void);
bool botbod_avatar_is_3d_ready(void);
bool botbod_avatar_is_bbdv_ready(void);
const char *botbod_avatar_get_bbdv_pack_id(void);
bool botbod_avatar_is_starling_60fps_active(void);
bool botbod_avatar_get_active_y_bounds(int32_t *out_y0, int32_t *out_y1);
bool botbod_avatar_get_track_state(botbod_avatar_track_state_t *out);
bool botbod_avatar_get_tap_fx_state(int16_t *out_x, int16_t *out_y,
                                    uint32_t *out_age_ms, uint8_t *out_combo_stage);
void botbod_avatar_trigger_happy(void);
void botbod_avatar_trigger_tap(int16_t x, int16_t y);
void botbod_avatar_trigger_pet(int16_t x, int16_t y, bool is_rub);
bool botbod_avatar_trigger_startle(uint8_t reason);
bool botbod_avatar_supports_sound_startle(void);
void botbod_avatar_trigger_flip_fx(void);
void botbod_avatar_on_speech_cue(const char *emotion, const char *gesture, const char *pace);
void botbod_avatar_set_bench_active(bool active);
bool botbod_avatar_handle_serial_cmd(const char *line, char *reply_buf, size_t reply_cap);
uint8_t botbod_avatar_get_combo_stage(void);

/* 板载六轴陀螺仪与加速度计（QMI8658）180°/360° 翻转检测引擎 */
typedef struct {
    bool ready;
    float ax_g;
    float ay_g;
    float az_g;
    float gx_dps;
    float gy_dps;
    float gz_dps;
    float rot_xy_deg;       /* 当前追踪窗口内翻面净旋转角（度） */
    float rot_z_deg;        /* 当前追踪窗口内平面净旋转角（度） */
    bool facedown_armed;    /* 是否已翻扣 180° 等待翻回正面完成 360° 触发 */
    uint32_t still_ms;      /* 连续平稳时长（毫秒） */
    uint32_t flip_count;    /* 累计 180°/360° 翻转触发次数 */
} botbod_imu_state_t;

bool botbod_imu_init(void);
bool botbod_imu_is_ready(void);
void botbod_imu_set_sleep(bool asleep);
void botbod_imu_poll(void);
bool botbod_imu_get_state(botbod_imu_state_t *out);
bool botbod_imu_handle_serial_cmd(const char *line, char *reply_buf, size_t reply_cap);
void botbod_avatar_set_demo_mode(bool enabled);
bool botbod_avatar_is_demo_mode(void);
void botbod_avatar_set_approval(bool active);
void botbod_avatar_start_worker_core0(uint16_t *front_buf, uint16_t w, uint16_t h);
bool botbod_avatar_is_worker_running(void);
void botbod_avatar_set_worker_paused(bool paused);
bool botbod_avatar_media_suspend_for_flash(void);
bool botbod_avatar_media_reload_with_xfade(void);
void botbod_avatar_media_resume_after_abort(void);
bool botbod_avatar_lock_frame(uint32_t timeout_ms);
void botbod_avatar_unlock_frame(void);
bool botbod_avatar_needs_frame_lock(void);
bool botbod_avatar_is_beam_chase_active(void);
uint32_t botbod_avatar_get_worker_stack_min(void);
void botbod_avatar_on_display_frame_done(void);
void botbod_avatar_mark_display_read(const uint16_t *buf, bool reading);
void botbod_avatar_update_display_read_y(const uint16_t *buf, uint32_t next_safe_y);
bool botbod_avatar_acquire_latest_frame(uint16_t **out_front_buf,
                                        int *out_offset_y,
                                        botbod_avatar_rect_t *out_rects, size_t max_rects,
                                        size_t *out_rect_cnt, bool *out_full_redraw);
bool botbod_avatar_acquire_latest_frame_q8(uint16_t **out_front_buf,
                                           int *out_offset_y_q8,
                                           botbod_avatar_rect_t *out_rects, size_t max_rects,
                                           size_t *out_rect_cnt, bool *out_full_redraw);
bool botbod_avatar_acquire_latest_frame_blend_q8(uint16_t **out_front_buf,
                                                 int *out_offset_y_q8,
                                                 uint16_t **out_blend_buf,
                                                 int *out_blend_offset_y_q8,
                                                 uint8_t *out_blend_w32,
                                                 botbod_avatar_rect_t *out_rects, size_t max_rects,
                                                 size_t *out_rect_cnt, bool *out_full_redraw);
void botbod_avatar_get_3d_stats(uint32_t *out_frames, uint32_t *out_avg_read_us,
                                uint32_t *out_avg_dec_us, uint32_t *out_total_bytes);
void botbod_avatar_render_frame(uint16_t *dst_rgb565, uint16_t w, uint16_t h,
                                uint32_t time_ms, uint8_t mood_state,
                                float audio_level, bool speaking_live,
                                int *out_offset_y);
void botbod_avatar_render_frame_dirty(uint16_t *dst_rgb565, uint16_t w, uint16_t h,
                                      uint32_t time_ms, uint8_t mood_state,
                                      float audio_level, bool speaking_live,
                                      int *out_offset_y,
                                      uint16_t *out_dx0, uint16_t *out_dy0,
                                      uint16_t *out_dx1, uint16_t *out_dy1,
                                      bool *out_dirty_valid, bool *out_full_redraw);
size_t botbod_avatar_render_frame_dirty_rects(uint16_t *dst_rgb565, uint16_t w, uint16_t h,
                                              uint32_t time_ms, uint8_t mood_state,
                                              float audio_level, bool speaking_live,
                                              int *out_offset_y,
                                              botbod_avatar_rect_t *out_rects,
                                              size_t max_rects,
                                              bool *out_full_redraw);
size_t botbod_avatar_render_frame_dirty_rects_q8(uint16_t *dst_rgb565, uint16_t w, uint16_t h,
                                                 uint32_t time_ms, uint8_t mood_state,
                                                 float audio_level, bool speaking_live,
                                                 int *out_offset_y_q8,
                                                 botbod_avatar_rect_t *out_rects,
                                                 size_t max_rects,
                                                 bool *out_full_redraw);

/* 本机圆屏多页 UI、分层设置、快捷面板、历史对话与录音笔记 */
void botbod_ui_menu_init(uint16_t *front_canvas_buf, uint16_t w, uint16_t h);
void botbod_ui_menu_tick(uint64_t now_ms, bool asleep);
void botbod_ui_menu_set_subtitle(const char *text);
void botbod_ui_menu_record_chat(bool is_user, const char *text);
void botbod_ui_menu_sync_settings(void);
bool botbod_ui_menu_is_main_page(void);
bool botbod_ui_menu_handle_back_button(void);
void botbod_ui_menu_on_imu_flip(void);
void botbod_ui_menu_goto_home_for_transform(void);
void botbod_ui_menu_keep_reply_summary_on_stop(void);
void botbod_ui_menu_set_proactive_notice(const botbod_proactive_notice_t *notice, bool wake_ui);
bool botbod_ui_menu_get_proactive_notice(botbod_proactive_notice_t *out);
uint32_t botbod_ui_menu_get_proactive_badge_count(void);
void botbod_ui_menu_clear_proactive_badge(void);

/* 界面仿真与自动化测试专用受控页面切换扩展接口（避免 sim_main 脆弱猜测内部控件树） */
#define BOTBOD_UI_HAS_DEBUG_API 1
void botbod_ui_menu_debug_goto_page(int page_index, bool animated);
void botbod_ui_menu_debug_scroll_to(int page_index, int scroll_y, bool animated);
void botbod_ui_menu_debug_open_view(const char *view_name);
void botbod_ui_menu_debug_set_theme(int theme_idx);

/* 全局应用状态与电源休眠联动 */
void botbod_app_set_mood(uint8_t mood_state);
uint8_t botbod_app_get_mood(void);
bool botbod_app_is_talking(void);
void botbod_app_set_talking_from_ui(bool active);
void botbod_app_show_subtitle(const char *text);
bool botbod_app_get_clock_str(char *out, size_t cap);
void botbod_app_poke_activity(void);
void botbod_app_set_sleep_sec(int sec);
int botbod_app_get_sleep_sec(void);
void botbod_app_apply_setting_brightness(int pct);
void botbod_app_apply_setting_sleep(int sec);
void botbod_app_apply_setting_volume(int pct);
void botbod_app_apply_setting_speaker(bool enabled);
void botbod_app_apply_setting_mic_gain(int db);
bool botbod_app_get_mic_muted(void);
void botbod_app_set_mic_muted(bool muted);
void botbod_app_apply_setting_mic_muted(bool muted);
void botbod_app_get_mic_gate_counters(uint32_t *out_capture_frames,
                                      uint32_t *out_ambient_probes,
                                      uint32_t *out_uplink_frames);
bool botbod_app_apply_setting_avatar(const char *pack_id);
bool botbod_app_get_dnd(void);
void botbod_app_set_dnd(bool enabled);
void botbod_app_apply_setting_dnd(bool enabled);
const char *botbod_app_get_lang(void);
bool botbod_app_set_lang(const char *lang);
bool botbod_app_apply_setting_lang(const char *lang);
void botbod_net_report_lang(const char *bcp47_lang);
uint32_t botbod_app_get_input_stack_min(void);
void botbod_app_get_sound_probe_stats(float *out_rms, float *out_peak, float *out_floor);

#ifdef __cplusplus
}
#endif
