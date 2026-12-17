/*
 * Copyright (c) BotBod Contributors
 * BotBod 纯自主 ESP32-S3 原生固件主程序（零 MUSE 依赖、零链接器 --wrap 补丁）
 * 完整支持 466x466 超清星椋鸟 BBHD01、完整圆屏本机设置中心、五大 NVS 调参、休眠唤醒与 OTA 防回滚
 * SPDX-License-Identifier: Apache-2.0
 */

#include "board_hal.h"
#include "botbod_app_shared.h"
#include "botbod_core.h"
#include "botbod_disp.h"
#include "botbod_i18n.h"

#include <stdatomic.h>
#include <stdio.h>
#include <string.h>
#include <time.h>

#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_ota_ops.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/idf_additions.h"
#include "freertos/task.h"
#include "lvgl.h"
#include "nvs_flash.h"

static const char *TAG = "botbod.main";

static atomic_uint s_mood_state = ATOMIC_VAR_INIT(0u);
static atomic_bool s_talking = ATOMIC_VAR_INIT(false);
static atomic_int s_ui_talk_cmd = ATOMIC_VAR_INIT(0); /* 1=UI请求开录，-1=UI请求停录 */
static atomic_int s_sleep_sec = ATOMIC_VAR_INIT(300);
static atomic_bool s_dnd_enabled = ATOMIC_VAR_INIT(false);
static atomic_bool s_mic_muted = ATOMIC_VAR_INIT(false);
static atomic_bool s_lang_en = ATOMIC_VAR_INIT(false);
static atomic_uint s_mic_capture_frames = ATOMIC_VAR_INIT(0u);
static atomic_uint s_mic_ambient_probes = ATOMIC_VAR_INIT(0u);
static atomic_uint s_mic_uplink_frames = ATOMIC_VAR_INIT(0u);
static atomic_int_fast64_t s_last_activity_ms = ATOMIC_VAR_INIT(0);

static uint16_t *s_canvas_buf = NULL;
static TaskHandle_t s_input_task = NULL;
static atomic_int s_snd_rms_milli = ATOMIC_VAR_INIT(0);
static atomic_int s_snd_peak_milli = ATOMIC_VAR_INIT(0);
static atomic_int s_snd_floor_milli = ATOMIC_VAR_INIT(60);
/* 将单实例硬件输入任务的大尺寸审批临时缓冲区置于 PSRAM，彻底避免任务栈溢出 */
static botbod_ui_approval_item_t *s_ui_expired_buf = NULL;
static botbod_ui_approval_item_t *s_ui_decided_buf = NULL;

static uint64_t now_ms(void) {
    return (uint64_t)(esp_timer_get_time() / 1000LL);
}

void botbod_app_set_mood(uint8_t mood_state) {
    atomic_store(&s_mood_state, (unsigned)mood_state);
}

uint8_t botbod_app_get_mood(void) {
    return (uint8_t)atomic_load(&s_mood_state);
}

bool botbod_app_is_talking(void) {
    return atomic_load(&s_talking);
}

void botbod_app_set_talking_from_ui(bool active) {
    atomic_store(&s_ui_talk_cmd, active ? 1 : -1);
}

void botbod_app_show_subtitle(const char *text) {
    botbod_ui_menu_set_subtitle(text);
}

bool botbod_app_get_clock_str(char *out, size_t cap) {
    if (!out || cap < 6u) {
        return false;
    }
    time_t now_s = time(NULL);
    struct tm tm_buf;
    if (now_s > 1700000000L && localtime_r(&now_s, &tm_buf) != NULL) {
        snprintf(out, cap, "%02d:%02d", tm_buf.tm_hour, tm_buf.tm_min);
        return true;
    }
    uint64_t up_sec = now_ms() / 1000ULL;
    uint32_t mins = (uint32_t)((up_sec / 60ULL) % 60ULL);
    uint32_t secs = (uint32_t)(up_sec % 60ULL);
    snprintf(out, cap, "%02u:%02u", (unsigned)mins, (unsigned)secs);
    return false;
}

void botbod_app_poke_activity(void) {
    atomic_store(&s_last_activity_ms, (int64_t)now_ms());
    if (botbod_board_is_display_asleep()) {
        botbod_board_set_display_sleep(false);
    }
}

void botbod_app_set_sleep_sec(int sec) {
    if (sec < 0) sec = 0;
    if (sec > 3600) sec = 3600;
    atomic_store(&s_sleep_sec, sec);
}

int botbod_app_get_sleep_sec(void) {
    return atomic_load(&s_sleep_sec);
}

void botbod_app_apply_setting_brightness(int pct) {
    if (pct < 10) pct = 10;
    if (pct > 100) pct = 100;
    botbod_board_set_brightness(pct);
    botbod_net_nvs_set_int("bb_bright", pct);
    botbod_ui_menu_sync_settings();
}

void botbod_app_apply_setting_sleep(int sec) {
    if (sec < 0) sec = 0;
    if (sec > 3600) sec = 3600;
    botbod_app_set_sleep_sec(sec);
    botbod_net_nvs_set_int("bb_sleep", sec);
    botbod_app_poke_activity();
    botbod_ui_menu_sync_settings();
}

void botbod_app_apply_setting_volume(int pct) {
    if (pct < 0) pct = 0;
    if (pct > 100) pct = 100;
    botbod_board_set_volume(pct);
    botbod_net_nvs_set_int("bb_volume", pct);
    botbod_ui_menu_sync_settings();
}

void botbod_app_apply_setting_speaker(bool enabled) {
    botbod_board_set_speaker_enabled(enabled);
    botbod_net_nvs_set_int("bb_speaker", enabled ? 1 : 0);
    botbod_ui_menu_sync_settings();
}

void botbod_app_apply_setting_mic_gain(int db) {
    if (db < 0) db = 0;
    if (db > 36) db = 36;
    botbod_board_set_mic_gain(db);
    botbod_net_nvs_set_int("bb_mic_gain", db);
    botbod_ui_menu_sync_settings();
}

bool botbod_app_get_mic_muted(void) {
    return atomic_load(&s_mic_muted);
}

void botbod_app_set_mic_muted(bool muted) {
    atomic_store(&s_mic_muted, muted);
    botbod_board_set_mic_muted(muted);
    if (muted) {
        if (atomic_exchange(&s_talking, false)) {
            atomic_store(&s_ui_talk_cmd, -1);
        }
        /* 关麦立即清空上行待发音频帧，杜绝旧帧继续发送 */
        botbod_net_clear_voice_tx_queue();
    }
}

void botbod_app_apply_setting_mic_muted(bool muted) {
    botbod_app_set_mic_muted(muted);
    botbod_net_nvs_set_int("bb_mic_mute", muted ? 1 : 0);
    botbod_ui_menu_sync_settings();
}

void botbod_app_get_mic_gate_counters(uint32_t *out_capture_frames,
                                      uint32_t *out_ambient_probes,
                                      uint32_t *out_uplink_frames) {
    if (out_capture_frames) *out_capture_frames = (uint32_t)atomic_load(&s_mic_capture_frames);
    if (out_ambient_probes) *out_ambient_probes = (uint32_t)atomic_load(&s_mic_ambient_probes);
    if (out_uplink_frames) *out_uplink_frames = (uint32_t)atomic_load(&s_mic_uplink_frames);
}

bool botbod_app_apply_setting_avatar(const char *pack_id) {
    if (!botbod_avatar_set_pack(pack_id)) {
        return false;
    }
    botbod_net_nvs_set_str("bb_avatar", pack_id);
    botbod_ui_menu_sync_settings();
    return true;
}

bool botbod_app_get_dnd(void) {
    return atomic_load(&s_dnd_enabled);
}

void botbod_app_set_dnd(bool enabled) {
    atomic_store(&s_dnd_enabled, enabled);
}

void botbod_app_apply_setting_dnd(bool enabled) {
    botbod_app_set_dnd(enabled);
    botbod_net_nvs_set_int("bb_dnd", enabled ? 1 : 0);
    botbod_ui_menu_sync_settings();
}

const char *botbod_app_get_lang(void) {
    return botbod_i18n_get_code(botbod_i18n_get_lang());
}

bool botbod_app_set_lang(const char *lang) {
    botbod_lang_t parsed = BOTBOD_LANG_ZH_CN;
    if (!botbod_i18n_parse_code(lang, &parsed)) {
        return false;
    }
    bool is_en = (parsed == BOTBOD_LANG_EN);
    atomic_store(&s_lang_en, is_en);
    botbod_i18n_set_lang(parsed);
    botbod_ui_set_lang_en(is_en);
    return true;
}

bool botbod_app_apply_setting_lang(const char *lang) {
    if (!botbod_app_set_lang(lang)) {
        return false;
    }
    botbod_net_nvs_set_str("bb_lang", botbod_app_get_lang());
    botbod_ui_menu_sync_settings();
    /* 实时向已连接中枢上报设备语言变更，打通设备与中枢双向多语言闭环 */
    botbod_net_report_lang(botbod_i18n_get_bcp47(botbod_i18n_get_lang()));
    return true;
}

uint32_t botbod_app_get_input_stack_min(void) {
    if (!s_input_task) {
        return 0u;
    }
    return (uint32_t)(uxTaskGetStackHighWaterMark(s_input_task) * sizeof(StackType_t));
}

void botbod_app_get_sound_probe_stats(float *out_rms, float *out_peak, float *out_floor) {
    if (out_rms) *out_rms = (float)atomic_load(&s_snd_rms_milli) / 1000.0f;
    if (out_peak) *out_peak = (float)atomic_load(&s_snd_peak_milli) / 1000.0f;
    if (out_floor) *out_floor = (float)atomic_load(&s_snd_floor_milli) / 1000.0f;
}

static void load_persisted_settings(void) {
    int br = 80, slp = 300, vol = 75, spk = 1, mg = 24, dnd = 0, mic_mute = 0;
    botbod_net_nvs_get_int("bb_bright", 80, &br);
    botbod_net_nvs_get_int("bb_sleep", 300, &slp);
    botbod_net_nvs_get_int("bb_volume", 75, &vol);
    botbod_net_nvs_get_int("bb_speaker", 1, &spk);
    botbod_net_nvs_get_int("bb_mic_gain", 24, &mg);
    botbod_net_nvs_get_int("bb_dnd", 0, &dnd);
    botbod_net_nvs_get_int("bb_mic_mute", 0, &mic_mute);

    botbod_board_set_brightness(br);
    botbod_app_set_sleep_sec(slp);
    botbod_board_set_volume(vol);
    botbod_board_set_speaker_enabled(spk != 0);
    botbod_board_set_mic_gain(mg);
    botbod_app_set_mic_muted(mic_mute != 0);
    atomic_store(&s_dnd_enabled, dnd != 0);

    char saved_lang[16] = "";
    botbod_lang_t init_lang = BOTBOD_DEFAULT_LANG_INIT;
    if (botbod_net_nvs_get_str("bb_lang", saved_lang, sizeof(saved_lang))) {
        (void)botbod_i18n_parse_code(saved_lang, &init_lang);
    }
    atomic_store(&s_lang_en, init_lang == BOTBOD_LANG_EN);
    botbod_i18n_set_lang(init_lang);
    botbod_ui_set_lang_en(init_lang == BOTBOD_LANG_EN);

    char saved_avatar[BOTBOD_AVATAR_PACK_MAX] = "";
    botbod_net_nvs_get_str("bb_avatar", saved_avatar, sizeof(saved_avatar));
    botbod_avatar_init(saved_avatar[0] ? saved_avatar : "starling-fluff");
    botbod_wardrobe_init();
}

static void ui_and_input_task(void *arg) {
    (void)arg;
    bool talking = false;
    bool prev_vs_active = false;
    uint64_t vs_off_home_since_ms = 0ULL;
    static int16_t pcm_chunk[320];
    uint64_t last_talk_toggle_ms = 0ULL;
    uint64_t talk_start_ms = 0ULL;
    uint32_t talk_frames = 0u;
    int32_t talk_peak_abs = 0;
    uint64_t last_sound_probe_ms = 0ULL;
    uint64_t last_sound_startle_ms = 0ULL;
    uint32_t sound_warmup_cnt = 0u;
    float sound_rms_floor = 0.05f;
    float sound_peak_floor = 0.14f;

    ESP_LOGI(TAG, "ui_and_input_task 物理按键与音频交互任务已启动（渲染已迁入 LVGL 原生定时器）");

    while (1) {
        uint64_t t_ms = now_ms();

        /* 1. 审批超时自动故障闭锁拒绝 */
        if (s_ui_expired_buf) {
            size_t exp_n = botbod_ui_expire_timeouts(t_ms, s_ui_expired_buf,
                                                     BOTBOD_APPROVAL_QUEUE_CAP);
            for (size_t i = 0; i < exp_n; ++i) {
                botbod_net_send_approval_decision(&s_ui_expired_buf[i], false, true, false);
            }
        }

        /* 2. 物理按键轮询：先唤醒休眠，审批态抢占为允许/拒绝，常规态为点按切换持续监听与切 Bot */
        uint32_t raw_btn = botbod_board_poll_buttons();
        if (raw_btn != 0u) {
            bool was_asleep = botbod_board_is_display_asleep();
            botbod_app_poke_activity();
            if (!was_asleep) {
                int btn_opt = -1;
                if (s_ui_decided_buf) {
                    memset(s_ui_decided_buf, 0, sizeof(*s_ui_decided_buf));
                }
                bool ws_online = botbod_net_is_ws_connected();
                uint32_t filtered = raw_btn;
                if (botbod_ui_has_approval() && !ws_online) {
                    /* 断线期间拦截审批按键，严禁本地提交或落入普通录音逻辑 */
                    if (raw_btn & (BOTBOD_BTN_AUX_PRESS | BOTBOD_BTN_TALK_PRESS)) {
                        botbod_ui_show_toast(bb_tr(BB_STR_TOAST_APPROVAL_OFFLINE));
                    }
                    filtered = 0u;
                } else {
                    filtered = botbod_ui_filter_buttons_at(raw_btn, t_ms, true, &btn_opt, s_ui_decided_buf);
                }
                if (btn_opt >= 0 && s_ui_decided_buf) {
                    if (talking) {
                        talking = false;
                        atomic_store(&s_talking, false);
                        botbod_net_end_voice_turn();
                    }
                    if (botbod_net_is_voice_session_active()) {
                        botbod_net_close_voice_session("approval_preempt");
                    }
                    botbod_net_send_approval_choice(s_ui_decided_buf, btn_opt, false, false);
                    botbod_ui_show_toast(bb_tr(BB_STR_TOAST_APPROVAL_SUBMITTING));
                    ESP_LOGI(TAG, "实体按键已提交审批等待中枢回执 (%s, opt=%d, ver=%u, label=%s)",
                             s_ui_decided_buf->approval_id, btn_opt,
                             (unsigned)s_ui_decided_buf->card_version,
                             bb_tr(btn_opt == 0 ? BB_STR_TOAST_BTN_APPROVED
                                                : BB_STR_TOAST_BTN_DENIED));
                }
                /* 点按上方 PWR 键（200 ms 防抖）：
                 * - 非主页子界面（含录音笔记卡、设置、智能体、快捷面板、历史对话、滑动确认条与 80 MHz 弹窗）：
                 *   无论是否正在录音或实时通话，一律先安全终止会话再逐层返回上一页/主页，绝不后台偷录；
                 * - 主页实时语音通话态（voice.session 活跃）：
                 *   AI 播报期短按触发按键瞬时打断（秒停清队 + 下发 barge_in + 切回聆听）；
                 *   安静聆听期或建连中短按优雅挂断实时语音通话；
                 * - 主页单回合播报态（botbod_net_is_audio_rx_playing() 为真）：立即本地停声清队保留回复摘要；
                 * - 主页空闲态：若当前智能体支持 realtime_voice 且中枢在线，短按直接进入 voice.session 实时通话；
                 *   否则按既有单回合对话开关监听并提交给中枢（100% 兼容旧云端与非实时智能体）。 */
                if ((filtered & BOTBOD_BTN_TALK_PRESS) &&
                    (last_talk_toggle_ms == 0ULL || (t_ms - last_talk_toggle_ms) >= 200ULL)) {
                    last_talk_toggle_ms = t_ms;
                    if (!botbod_ui_menu_is_main_page()) {
                        if (talking) {
                            talking = false;
                            atomic_store(&s_talking, false);
                            botbod_net_end_voice_turn();
                            if (!botbod_ui_has_approval()) {
                                botbod_app_set_mood(0u);
                            }
                        }
                        if (botbod_net_is_voice_session_active()) {
                            botbod_net_close_voice_session("leave_home");
                            if (!botbod_ui_has_approval()) {
                                botbod_app_set_mood(0u);
                            }
                        }
                        (void)botbod_ui_menu_handle_back_button();
                        ESP_LOGI(TAG, "非主页短按 PWR 键：已安全收尾并返回上一页/主页（不开启后台录音）");
                    } else if (botbod_net_is_voice_session_active()) {
                        botbod_pwr_home_action_t act =
                            botbod_net_decide_home_pwr_action(talking, botbod_app_get_mic_muted());
                        if (act == BOTBOD_PWR_ACT_BARGE_IN_VOICE_SESSION) {
                            if (botbod_net_barge_in_voice_session("button_barge_in")) {
                                if (!botbod_ui_has_approval()) {
                                    botbod_app_set_mood(1u);
                                }
                                ESP_LOGI(TAG, "实时语音播报期短按 PWR 键：已瞬时打断停播并切回聆听");
                            }
                        } else if (act == BOTBOD_PWR_ACT_CLOSE_VOICE_SESSION) {
                            botbod_net_close_voice_session("user_hangup");
                            if (!botbod_ui_has_approval()) {
                                botbod_app_set_mood(0u);
                            }
                            botbod_ui_show_toast(bb_tr(BB_STR_TOAST_LIVE_VOICE_OFF));
                            ESP_LOGI(TAG, "实时语音聆听期短按 PWR 键：已挂断 voice.session 实时通话");
                        }
                    } else if (!talking && botbod_net_is_audio_rx_playing()) {
                        botbod_net_stop_audio_with_receipt(true);
                        if (!botbod_ui_has_approval() && botbod_app_get_mood() == 3u) {
                            botbod_app_set_mood(0u);
                        }
                        botbod_ui_menu_keep_reply_summary_on_stop();
                        ESP_LOGI(TAG, "播报态短按 PWR 键：已本地停声清队并上报已播采样点，保留回复摘要（未启动录音）");
                    } else if (!talking) {
                        bool mic_muted_now = botbod_app_get_mic_muted();
                        botbod_pwr_home_action_t act =
                            botbod_net_decide_home_pwr_action(false, mic_muted_now);
                        if (act == BOTBOD_PWR_ACT_NONE) {
                            botbod_ui_show_toast(bb_tr(BB_STR_TOAST_MIC_MUTED));
                            ESP_LOGI(TAG, "关麦状态下已拦截 PWR 开启语音请求");
                        } else if (act == BOTBOD_PWR_ACT_OPEN_VOICE_SESSION) {
                            if (botbod_net_open_voice_session()) {
                                botbod_app_set_mood(1u);
                                ESP_LOGI(TAG, "主页短按 PWR 键：已发起 voice.session 实时语音通话握手");
                            }
                        } else {
                            talking = true;
                            atomic_store(&s_talking, true);
                            talk_start_ms = t_ms;
                            talk_frames = 0u;
                            talk_peak_abs = 0;
                            botbod_app_set_mood(1u);
                            botbod_net_begin_voice_turn();
                            ESP_LOGI(TAG, "点按切换：已开启单回合持续监听 (ws=%d)",
                                     botbod_net_is_ws_connected() ? 1 : 0);
                        }
                    } else {
                        talking = false;
                        atomic_store(&s_talking, false);
                        botbod_net_end_voice_turn();
                        /* 在线连接中枢时切入戴耳机工作态等待回复；离线本机试音关闭后直接丝滑归回活体待机 */
                        botbod_app_set_mood(botbod_net_is_ws_connected() ? 2u : 0u);
                        ESP_LOGI(TAG, "点按切换：已关闭监听并提交回合 (dur=%llums, frames=%u, peak=%d, ws=%d)",
                                 (unsigned long long)(t_ms - talk_start_ms),
                                 (unsigned)talk_frames, (int)talk_peak_abs,
                                 botbod_net_is_ws_connected() ? 1 : 0);
                    }
                }
                if (filtered & BOTBOD_BTN_AUX_PRESS) {
                    if (talking) {
                        talking = false;
                        atomic_store(&s_talking, false);
                        botbod_net_end_voice_turn();
                        botbod_app_set_mood(0u);
                    }
                    if (botbod_net_is_voice_session_active()) {
                        botbod_net_close_voice_session("bot_switch");
                        botbod_app_set_mood(0u);
                    }
                    char next_bot[BOTBOD_BOT_ID_MAX + 1] = "";
                    if (botbod_ui_cycle_next_bot(next_bot, sizeof(next_bot))) {
                        botbod_net_send_bot_switch(next_bot);
                    }
                }
            }
        }

        /* 2B. 消费来自界面（如全主题色录音笔记卡）发起的安全启停采音请求 */
        int ui_cmd = atomic_exchange(&s_ui_talk_cmd, 0);
        if (ui_cmd > 0 && !talking) {
            if (botbod_app_get_mic_muted()) {
                botbod_ui_show_toast(bb_tr(BB_STR_TOAST_MIC_MUTED));
                ESP_LOGI(TAG, "关麦状态下已拦截语音笔记开录请求");
            } else {
                if (botbod_net_is_voice_session_active()) {
                    botbod_net_close_voice_session("voice_note");
                }
                talking = true;
                atomic_store(&s_talking, true);
                talk_start_ms = t_ms;
                talk_frames = 0u;
                talk_peak_abs = 0;
                botbod_app_set_mood(1u);
                botbod_net_begin_voice_turn();
                ESP_LOGI(TAG, "界面触发：已开启语音笔记录音采集");
            }
        } else if (ui_cmd < 0 && talking) {
            talking = false;
            atomic_store(&s_talking, false);
            if (botbod_app_get_mic_muted()) {
                botbod_net_clear_voice_tx_queue();
            } else {
                botbod_net_end_voice_turn();
            }
            /* 高危审批抢占期间绝不覆写 mood=4；常规语音笔记停录归回待机避免主页误冒思考态 */
            if (!botbod_ui_has_approval()) {
                botbod_app_set_mood(0u);
            }
            ESP_LOGI(TAG, "界面触发：已停止语音笔记录音并提交 (dur=%llums, frames=%u)",
                     (unsigned long long)(t_ms - talk_start_ms), (unsigned)talk_frames);
        }

        /* 2C. 关麦开关一旦生效，立即中断在途采音/实时通话并清空待发帧 */
        if (talking && botbod_app_get_mic_muted()) {
            talking = false;
            atomic_store(&s_talking, false);
            botbod_net_clear_voice_tx_queue();
            if (!botbod_ui_has_approval()) {
                botbod_app_set_mood(0u);
            }
            ESP_LOGI(TAG, "关麦开关生效：已终止持续监听并清理待发音频帧");
        }
        if (botbod_net_is_voice_session_active() && botbod_app_get_mic_muted()) {
            botbod_net_close_voice_session("mic_muted");
            if (!botbod_ui_has_approval()) {
                botbod_app_set_mood(0u);
            }
            ESP_LOGI(TAG, "关麦开关生效：已挂断实时语音通话并清理待发音频帧");
        }
        if (botbod_net_is_voice_session_active() && botbod_ui_has_approval()) {
            botbod_net_close_voice_session("approval_preempt");
            ESP_LOGI(TAG, "高危审批抢占生效：已安全挂断实时语音通话");
        }

        /* 2D. 实时语音通话握手超时/安全时长上限、断连后态回收与触屏离主页防后台偷录守护 */
        botbod_net_voice_session_poll_timeout();
        bool vs_active_now = botbod_net_is_voice_session_active();
        bool vs_on_home_now = botbod_ui_menu_is_main_page();
        if (vs_active_now) {
            if (!vs_on_home_now) {
                if (vs_off_home_since_ms == 0ULL) {
                    vs_off_home_since_ms = t_ms;
                } else if (t_ms >= vs_off_home_since_ms &&
                           (t_ms - vs_off_home_since_ms) >= 300ULL) {
                    /* 触屏切离主页满 300 ms（过滤轻微误滑回弹）：自动优雅挂断，杜绝子页后台偷录 */
                    botbod_net_close_voice_session("leave_home");
                    if (!botbod_ui_has_approval()) {
                        botbod_app_set_mood(0u);
                    }
                    botbod_ui_show_toast(bb_tr(BB_STR_TOAST_LIVE_VOICE_OFF));
                    vs_off_home_since_ms = 0ULL;
                    vs_active_now = false;
                    ESP_LOGI(TAG, "触屏离开主页：已自动挂断 voice.session 实时通话（防后台偷录）");
                }
            } else {
                vs_off_home_since_ms = 0ULL;
            }
        } else {
            vs_off_home_since_ms = 0ULL;
        }
        if (prev_vs_active && !vs_active_now && !talking) {
            if (!botbod_ui_has_approval() && botbod_app_get_mood() == 1u) {
                botbod_app_set_mood(0u);
            }
        }
        prev_vs_active = vs_active_now;

        /* 3. 实时语音通话采音与播报期防回声门控 / 单回合持续监听实时采音 */
        if (vs_active_now && !botbod_app_get_mic_muted()) {
            botbod_app_poke_activity();
            bool echo_gated = false;
            bool allow_uplink = vs_on_home_now &&
                                botbod_net_voice_session_eval_uplink(&echo_gated);
            if (allow_uplink) {
                if (!botbod_ui_has_approval() && !botbod_net_is_audio_rx_playing() &&
                    botbod_app_get_mood() != 1u && botbod_app_get_mood() != 4u) {
                    botbod_app_set_mood(1u);
                }
                int n = botbod_board_audio_read(pcm_chunk, 320u);
                if (n > 0 && !botbod_app_get_mic_muted()) {
                    atomic_fetch_add(&s_mic_capture_frames, 1u);
                    /* 读完 I2S 阻塞 20 ms 后二次复核门控与主页态，防止阻塞期间 AI 开播或切页漏帧 */
                    if (botbod_ui_menu_is_main_page() &&
                        !botbod_net_is_voice_session_echo_gated() &&
                        botbod_net_is_voice_session_open()) {
                        botbod_net_push_voice_pcm(pcm_chunk, (size_t)n, false);
                        atomic_fetch_add(&s_mic_uplink_frames, 1u);
                    }
                    taskYIELD();
                } else {
                    vTaskDelay(pdMS_TO_TICKS(10));
                }
            } else {
                /* 播报防回声门控、尾窗消散期或握手等待期：静默排空 I2S RX 硬件 DMA，
                 * 绝不改写对口型音量，也不送入上行队列，杜绝恢复瞬间吐出陈旧扬声器回声 */
                int drained = botbod_board_audio_drain_rx(pcm_chunk, 320u);
                if (drained > 0) {
                    taskYIELD();
                } else {
                    vTaskDelay(pdMS_TO_TICKS(10));
                }
            }
            sound_warmup_cnt = 0u;
            continue;
        } else if (talking && !botbod_app_get_mic_muted()) {
            if ((t_ms - talk_start_ms) >= 60000ULL) {
                talking = false;
                atomic_store(&s_talking, false);
                botbod_net_end_voice_turn();
                if (!botbod_ui_has_approval()) {
                    botbod_app_set_mood(botbod_net_is_ws_connected() ? 2u : 0u);
                }
                ESP_LOGW(TAG, "单轮持续监听已达 60s 安全上限，自动关闭并提交 (frames=%u, peak=%d)",
                         (unsigned)talk_frames, (int)talk_peak_abs);
                continue;
            }
            botbod_app_poke_activity();
            int n = botbod_board_audio_read(pcm_chunk, 320u);
            if (n > 0 && !botbod_app_get_mic_muted()) {
                for (int i = 0; i < n; ++i) {
                    int32_t av = (pcm_chunk[i] < 0) ? -(int32_t)pcm_chunk[i] : (int32_t)pcm_chunk[i];
                    if (av > talk_peak_abs) talk_peak_abs = av;
                }
                talk_frames++;
                atomic_fetch_add(&s_mic_capture_frames, 1u);
                botbod_net_push_voice_pcm(pcm_chunk, (size_t)n, false);
                atomic_fetch_add(&s_mic_uplink_frames, 1u);
                taskYIELD();
            } else {
                /* 麦克风异常或暂未就绪时短暂让出 CPU，避免空转饿死其他任务且始终保持按键可立即关闭 */
                vTaskDelay(pdMS_TO_TICKS(10));
            }
            sound_warmup_cnt = 0u;
            continue;
        } else if (!botbod_app_get_mic_muted() &&
                   !botbod_board_is_display_asleep() &&
                   !botbod_app_get_dnd() &&
                   !botbod_ui_has_approval() &&
                   !botbod_disp_is_trial_80mhz() &&
                   !botbod_board_is_speaker_recent(1000LL) &&
                   botbod_ui_menu_is_main_page() &&
                   botbod_avatar_supports_sound_startle() &&
                   (t_ms - last_sound_probe_ms) >= 45ULL) {
            last_sound_probe_ms = t_ms;
            float rms = 0.0f;
            float peak = 0.0f;
            int n = botbod_board_audio_probe_ambient(pcm_chunk, 256u, &rms, &peak);
            if (n > 0 && !botbod_app_get_mic_muted()) {
                atomic_fetch_add(&s_mic_ambient_probes, 1u);
                atomic_store(&s_snd_rms_milli, (int)(rms * 1000.0f));
                atomic_store(&s_snd_peak_milli, (int)(peak * 1000.0f));
                if (sound_warmup_cnt < 12u) {
                    sound_rms_floor = sound_rms_floor * 0.78f + rms * 0.22f;
                    sound_peak_floor = sound_peak_floor * 0.78f + peak * 0.22f;
                    if (sound_rms_floor < 0.012f) sound_rms_floor = 0.012f;
                    if (sound_peak_floor < 0.025f) sound_peak_floor = 0.025f;
                    sound_warmup_cnt++;
                } else {
                    float peak_th = sound_peak_floor * 3.4f;
                    if (peak_th < 0.22f) peak_th = 0.22f;
                    float rms_th = sound_rms_floor * 2.8f;
                    if (rms_th < 0.045f) rms_th = 0.045f;
                    float loud_rms_th = sound_rms_floor * 3.6f;
                    if (loud_rms_th < 0.18f) loud_rms_th = 0.18f;
                    bool impulse_hit = (peak >= peak_th && rms >= rms_th) || (rms >= loud_rms_th);
                    if (impulse_hit && (t_ms - last_sound_startle_ms) >= 5500ULL) {
                        last_sound_startle_ms = t_ms;
                        if (botbod_avatar_trigger_startle(2u)) {
                            botbod_app_poke_activity();
                        }
                    } else {
                        /* 慢速自适应跟踪环境底噪与常态峰值，防止嘈杂房间持续误惊觉 */
                        sound_rms_floor = sound_rms_floor * 0.95f + rms * 0.05f;
                        sound_peak_floor = sound_peak_floor * 0.95f + peak * 0.05f;
                        if (sound_rms_floor < 0.012f) sound_rms_floor = 0.012f;
                        if (sound_rms_floor > 0.22f) sound_rms_floor = 0.22f;
                        if (sound_peak_floor < 0.025f) sound_peak_floor = 0.025f;
                        if (sound_peak_floor > 0.36f) sound_peak_floor = 0.36f;
                    }
                }
                atomic_store(&s_snd_floor_milli, (int)(sound_rms_floor * 1000.0f));
            }
        }

        /* 4. 空闲自动熄屏休眠判定（审批等待、80 MHz 试运行安全确认或通话期间不熄屏） */
        int slp_s = botbod_app_get_sleep_sec();
        if (slp_s > 0 && !talking && !vs_active_now &&
            !botbod_ui_has_approval() && !botbod_disp_is_trial_80mhz()) {
            int64_t idle_ms = (int64_t)t_ms - atomic_load(&s_last_activity_ms);
            if (idle_ms >= (int64_t)slp_s * 1000LL && !botbod_board_is_display_asleep()) {
                botbod_board_set_display_sleep(true);
            }
        }

        vTaskDelay(pdMS_TO_TICKS(talking ? 15 : 25));
    }
}

void app_main(void) {
    botbod_boot_health_t boot_health;
    memset(&boot_health, 0, sizeof(boot_health));
    boot_health.config_migrated_cleanly = true;

    esp_err_t nvs_err = nvs_flash_init();
    if (nvs_err == ESP_ERR_NVS_NO_FREE_PAGES || nvs_err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_LOGE(TAG, "NVS 配置分区异常或版本不兼容 (%s)，拒绝静默当作正常启动确认升级",
                 esp_err_to_name(nvs_err));
        boot_health.config_migrated_cleanly = false;
        /* 若当前正处于待验证 OTA 槽，保持未确认状态避免擦除用户 NVS 后锁死新版本 */
        const esp_partition_t *running = esp_ota_get_running_partition();
        esp_ota_img_states_t ota_state = ESP_OTA_IMG_UNDEFINED;
        bool pending_ota = (running &&
                            esp_ota_get_state_partition(running, &ota_state) == ESP_OK &&
                            ota_state == ESP_OTA_IMG_PENDING_VERIFY);
        if (!pending_ota) {
            if (nvs_flash_erase() == ESP_OK) {
                nvs_err = nvs_flash_init();
            }
        }
    }
    boot_health.nvs_ok = (nvs_err == ESP_OK);
    if (!boot_health.nvs_ok) {
        ESP_LOGE(TAG, "NVS 初始化失败 (%s)，保留 OTA 回滚保护", esp_err_to_name(nvs_err));
    }

    botbod_prov_early_init();
    botbod_ui_early_init();
    botbod_ui_core_reset();
    /* 在打开串口控制台前提前加载 node_id/hub_url 并注册配网操作表，杜绝开机竞态回退默认值 */
    botbod_net_prepare_prov_early();
    atomic_store(&s_last_activity_ms, (int64_t)now_ms());

    s_ui_expired_buf = heap_caps_calloc(BOTBOD_APPROVAL_QUEUE_CAP,
                                        sizeof(botbod_ui_approval_item_t),
                                        MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_ui_decided_buf = heap_caps_calloc(1, sizeof(botbod_ui_approval_item_t),
                                        MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);

    if (botbod_board_init() == ESP_OK) {
        boot_health.board_ok = true;
        load_persisted_settings();

        const botbod_board_info_t *bi = botbod_board_info();
        size_t canvas_bytes = (size_t)bi->screen_w * (size_t)bi->screen_h * sizeof(uint16_t);
        s_canvas_buf = heap_caps_aligned_calloc(16u, 1u, canvas_bytes,
                                                MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);

        if (s_canvas_buf) {
            int off_y = 0;
            botbod_avatar_render_frame(s_canvas_buf, bi->screen_w, bi->screen_h,
                                       0u, 0u, 0.0f, false, &off_y);
            boot_health.first_frame_ok = true;
        }
        botbod_ui_menu_init(s_canvas_buf, bi->screen_w, bi->screen_h);
        boot_health.ui_menu_ok = (botbod_board_display() != NULL);
    }

    BaseType_t ui_ok = xTaskCreate(ui_and_input_task, "bb_input", 5120, NULL, 4, &s_input_task);
    boot_health.input_task_ok = (ui_ok == pdPASS && s_input_task != NULL);
    if (!boot_health.input_task_ok) {
        ESP_LOGE(TAG, "创建 bb_input 硬件交互任务失败！");
    }

    botbod_serial_console_start();
    botbod_net_bbp_init();
    botbod_avatar_prewarm_all_states();
    if (s_canvas_buf) {
        const botbod_board_info_t *bi = botbod_board_info();
        botbod_avatar_start_worker_core0(s_canvas_buf, bi->screen_w, bi->screen_h);
    }

    /* 仅当本地配置、迁移、硬件、首帧、界面与输入任务全部通过自检后才确认 OTA 有效；云端暂不可达不阻断本地确认 */
    if (botbod_boot_self_check_ready(&boot_health)) {
        esp_err_t ota_err = esp_ota_mark_app_valid_cancel_rollback();
        if (ota_err != ESP_OK && ota_err != ESP_ERR_OTA_ROLLBACK_INVALID_STATE) {
            ESP_LOGW(TAG, "OTA 有效状态确认返回: %s", esp_err_to_name(ota_err));
        }
    } else {
        ESP_LOGE(TAG,
                 "本地启动自检未全部通过 (nvs=%d, mig=%d, board=%d, frame=%d, ui=%d, input=%d)，"
                 "拒绝确认 OTA 升级并保留回滚至旧版本能力",
                 boot_health.nvs_ok ? 1 : 0,
                 boot_health.config_migrated_cleanly ? 1 : 0,
                 boot_health.board_ok ? 1 : 0,
                 boot_health.first_frame_ok ? 1 : 0,
                 boot_health.ui_menu_ok ? 1 : 0,
                 boot_health.input_task_ok ? 1 : 0);
    }

    ESP_LOGI(TAG, "BotBod 微雪 1.75C 原生固件启动完毕 (dma_free=%u, psram_free=%u)",
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_DMA),
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM));
}
