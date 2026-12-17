/*
 * Copyright (c) BotBod Contributors
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* 串口配网与端点长度上限 */
#define BOTBOD_HUB_URL_MAX 256
#define BOTBOD_HOST_MAX 255
#define BOTBOD_TOKEN_MAX 64
#define BOTBOD_SSID_MAX 32
#define BOTBOD_PASS_MAX 64
#define BOTBOD_SERIAL_REPLY_MAX 1024
#define BOTBOD_NODE_ID_MAX 128
#define BOTBOD_BOT_ID_MAX 64
#define BOTBOD_DISPLAY_NAME_MAX 64
#define BOTBOD_ACTION_MAX 128
#define BOTBOD_TITLE_MAX 96
#define BOTBOD_SUMMARY_MAX 256
#define BOTBOD_UUID_LEN 36
#define BOTBOD_NONCE_MAX 128
#define BOTBOD_OPTIONS_MAX 8
#define BOTBOD_OPTION_BYTES_MAX 191
#define BOTBOD_APPROVAL_QUEUE_CAP 4
#define BOTBOD_AVATAR_PACK_MAX 32
#define BOTBOD_MAX_BOTS 16u

/* 实体按键边沿位掩码 */
#define BOTBOD_BTN_TALK_PRESS   (1u << 0)
#define BOTBOD_BTN_TALK_RELEASE (1u << 1)
#define BOTBOD_BTN_AUX_PRESS    (1u << 2)
#define BOTBOD_BTN_AUX_RELEASE  (1u << 3)

/* 串口配网与自激活依赖注入操作表（实机对接原生 NVS/Wi-Fi/HTTP/外设，主机测试可注入桩） */
typedef struct {
    bool (*nvs_get_str)(const char *key, char *out, size_t cap);
    bool (*nvs_set_str)(const char *key, const char *val);
    bool (*nvs_erase_key)(const char *key);
    bool (*is_provisioned)(void);
    bool (*clear_pairing)(void);
    bool (*set_token_pair)(const char *access_token, const char *refresh_token,
                           int64_t expires_in_s);
    void (*apply_wifi)(const char *ssid, const char *pass);
    bool (*wifi_is_connected)(void);
    bool (*ws_is_connected)(void);
    const char *(*node_id)(void);
    bool (*on_device_id_set)(const char *device_id);
    const char *(*firmware_version)(void);
    const char *(*board_id)(void);
    int (*mint_device_token)(const char *hub_url, const char *sdk_token,
                             const char *device_id,
                             char *out_access, size_t access_cap,
                             char *out_refresh, size_t refresh_cap,
                             int64_t *out_expires_in_s);
    void (*request_restart)(void);
    void (*kick_activate)(void);
    void (*wake_device)(void);
    /* 五大持久化硬件调参（严格对齐 web/device-settings.js） */
    void (*on_brightness_set)(int pct);
    int (*on_brightness_get)(void);
    void (*on_sleep_set)(int seconds);
    int (*on_sleep_get)(void);
    void (*on_volume_set)(int pct);
    int (*on_volume_get)(void);
    void (*on_speaker_set)(bool enabled);
    bool (*on_speaker_get)(void);
    void (*on_mic_gain_set)(int db);
    int (*on_mic_gain_get)(void);
    /* 形象外观包热切换与审批联动 */
    bool (*on_avatar_pack_set)(const char *pack_id);
    const char *(*on_avatar_pack_get)(void);
    bool (*on_avatar_hd_ready)(void);
    void (*on_avatar_approval_set)(bool active);
    /* 夜间免打扰与双语界面持久化扩展设置 */
    void (*on_dnd_set)(bool enabled);
    bool (*on_dnd_get)(void);
    bool (*on_lang_set)(const char *lang);
    const char *(*on_lang_get)(void);
    /* 1.0 局域网 mDNS 中枢自动发现与免插线手机 SoftAP 配网回调（可选） */
    bool (*discover_hub_mdns)(char *out_url, size_t cap);
    bool (*start_softap_portal)(void);
    void (*stop_softap_portal)(void);
    bool (*is_softap_active)(void);
    /* 当前已安装全身穿搭 ID 回调（可选，供 @status 实时回传） */
    const char *(*on_outfit_id_get)(void);
    /* 独立硬件关麦开关回调（可选，区别于麦克风增益 0 dB） */
    void (*on_mic_mute_set)(bool muted);
    bool (*on_mic_mute_get)(void);
} botbod_prov_ops_t;

typedef enum {
    BOTBOD_ACT_IDLE = 0,
    BOTBOD_ACT_WAIT_WIFI = 1,
    BOTBOD_ACT_MINT_OK = 2,
    BOTBOD_ACT_RETRY_BACKOFF = 3,
    BOTBOD_ACT_AUTH_STOPPED = 4
} botbod_activate_result_t;

typedef struct {
    bool used;
    bool decided;
    bool timed_out;
    bool submitting;
    uint32_t card_version;
    int submitted_option;
    char approval_id[BOTBOD_UUID_LEN + 1];
    char interaction_id[BOTBOD_UUID_LEN + 1];
    char nonce_token[BOTBOD_NONCE_MAX + 1];
    char bot_id[BOTBOD_BOT_ID_MAX + 1];
    char action[BOTBOD_ACTION_MAX + 1];
    char title[BOTBOD_TITLE_MAX + 1];
    char summary[BOTBOD_SUMMARY_MAX + 1];
    char risk_level[16];
    int ttl_seconds;
    uint64_t deadline_ms;
    bool has_remote_options;
    size_t option_count;
    char options[BOTBOD_OPTIONS_MAX][BOTBOD_OPTION_BYTES_MAX + 1];
} botbod_ui_approval_item_t;

typedef struct {
    bool nvs_ok;
    bool config_migrated_cleanly;
    bool board_ok;
    bool first_frame_ok;
    bool ui_menu_ok;
    bool input_task_ok;
} botbod_boot_health_t;

typedef struct {
    char id[BOTBOD_BOT_ID_MAX + 1];
    char display_name[BOTBOD_DISPLAY_NAME_MAX + 1];
    bool realtime_voice;
} botbod_ui_bot_entry_t;

typedef struct {
    char active_bot_id[BOTBOD_BOT_ID_MAX + 1];
    char active_bot_display[BOTBOD_DISPLAY_NAME_MAX + 1];
    bool has_approval;
    botbod_ui_approval_item_t current;
    size_t queue_len;
    char toast_text[BOTBOD_DISPLAY_NAME_MAX + 32];
    uint32_t toast_seq;
    uint32_t bots_rev;
} botbod_ui_snapshot_t;

typedef struct {
    uint16_t screen_w;
    uint16_t screen_h;
    uint16_t safe_circle_diam;
    uint16_t safe_square_edge;
    uint16_t safe_square_x;
    uint16_t safe_square_y;
} botbod_round_layout_t;

/* ---------------- UTF-8 码点边界安全拷贝与截断原语（零堆分配） ---------------- */
size_t botbod_utf8_copy(char *dst, size_t cap, const char *src);
size_t botbod_utf8_trim_tail_inplace(char *buf, size_t max_bytes);

/* ---------------- 串口配网与自激活纯 C 接口 ---------------- */
void botbod_prov_early_init(void);
void botbod_prov_set_ops(const botbod_prov_ops_t *ops);
void botbod_prov_reset_state(void);

bool botbod_validate_bbsdk_token(const char *token);
bool botbod_validate_device_id(const char *device_id);
bool botbod_normalize_hub_url(const char *raw_url, char *out_url, size_t url_cap,
                              char *out_host, size_t host_cap);
bool botbod_build_bbp_ws_url(const char *hub_url, char *out_ws_url, size_t cap);
void botbod_token_fingerprint(const char *secret, unsigned *out_len,
                              char out_hex[9]);
bool botbod_serial_handle_line(const char *line, char *reply_buf,
                               size_t reply_cap);
bool botbod_serial_handle_oversize_line(const char *prefix, char *reply_buf,
                                        size_t reply_cap);
botbod_activate_result_t botbod_activate_step(uint32_t *out_backoff_ms);

/* ---------------- 令牌 HTTP 状态码解析与 WSS 断连/刷新退避纯 C 策略 ---------------- */
typedef enum {
    BOTBOD_REFRESH_ACT_NONE = 0,
    BOTBOD_REFRESH_ACT_UPDATED = 1,       /* HTTP 200 且访问/刷新令牌对均非空 */
    BOTBOD_REFRESH_ACT_CLEAR_AUTH = 2,    /* 401/403 明确失效或缺刷新令牌，清空令牌并停止重连 */
    BOTBOD_REFRESH_ACT_RETRY_BACKOFF = 3, /* 网络抖动/超时/5xx/畸形 200，按退避延后重试 */
} botbod_refresh_action_t;

typedef struct {
    bool auth_stopped;           /* 明确鉴权失效后停止自动建连，直至写入新凭据或手动复位 */
    bool refresh_needed;         /* 需要执行一次令牌刷新（401/403 拒绝或连续握手异常触发） */
    bool refresh_auth_rejected;  /* 本次待刷新是否由明确 401/403 握手拒绝触发 */
    uint8_t ws_backoff_idx;      /* WSS 重连指数退避档位（2/4/8/15/30/60 秒） */
    uint8_t refresh_backoff_idx; /* 令牌刷新指数退避档位（15/30/60/120/300 秒） */
    uint64_t ws_next_ms;         /* 下次允许建立 WSS 的单调时间戳（ms） */
    uint64_t refresh_next_ms;    /* 下次允许请求刷新端点的单调时间戳（ms，不可被 forced 穿透） */
    uint64_t token_expires_ms;   /* 当前访问令牌预估到期单调时间戳（ms，0 表示未设置） */
} botbod_net_retry_t;

int botbod_http_resolve_status(bool perform_ok, bool headers_complete, int raw_status);
void botbod_net_retry_init(botbod_net_retry_t *st);
void botbod_net_retry_on_token_pair(botbod_net_retry_t *st, uint64_t now_ms, int64_t expires_in_s);
void botbod_net_retry_on_pairing_cleared(botbod_net_retry_t *st, bool keep_auth_stopped);
void botbod_net_retry_on_wifi_got_ip(botbod_net_retry_t *st);
void botbod_net_retry_on_ws_connected(botbod_net_retry_t *st);
void botbod_net_retry_on_ws_closed(botbod_net_retry_t *st,
                                   uint64_t now_ms,
                                   int http_status,
                                   bool stable_session,
                                   bool is_handshake_err,
                                   int consec_errors);
bool botbod_net_retry_should_refresh(const botbod_net_retry_t *st,
                                     uint64_t now_ms,
                                     bool *out_forced,
                                     bool *out_auth_rejected);
botbod_refresh_action_t botbod_net_retry_on_refresh_result(botbod_net_retry_t *st,
                                                           uint64_t now_ms,
                                                           int http_status,
                                                           bool has_valid_pair,
                                                           int64_t expires_in_s,
                                                           bool missing_refresh_token,
                                                           bool was_auth_rejected);
bool botbod_net_retry_can_connect_ws(const botbod_net_retry_t *st, uint64_t now_ms);
uint32_t botbod_net_retry_next_wait_ms(const botbod_net_retry_t *st,
                                       uint64_t now_ms,
                                       bool wifi_connected,
                                       bool provisioned,
                                       bool ws_running,
                                       uint32_t activate_backoff_ms,
                                       bool softap_active);

/* ---------------- 圆屏审批与多智能体 UI 纯 C 状态机接口 ---------------- */
void botbod_ui_early_init(void);
void botbod_ui_core_reset(void);
void botbod_ui_compute_round_layout(uint16_t width, uint16_t height,
                                    botbod_round_layout_t *out);
void botbod_ui_set_lang_en(bool is_en);
bool botbod_ui_is_lang_en(void);
size_t botbod_ui_get_bot_count(void);
bool botbod_ui_get_bot_at(size_t index, char *out_id, size_t id_cap,
                          char *out_name, size_t name_cap);
bool botbod_ui_get_active_bot(char *out_id, size_t id_cap,
                              char *out_name, size_t name_cap);
bool botbod_ui_active_bot_supports_realtime_voice(void);
bool botbod_ui_get_bot_realtime_voice(const char *bot_id);
bool botbod_ui_has_approval(void);
bool botbod_ui_update_bots(const botbod_ui_bot_entry_t *bots, size_t count,
                           const char *active_bot_id);
bool botbod_ui_set_active_bot(const char *bot_id, const char *display_name);
bool botbod_ui_cycle_next_bot(char *out_bot_id, size_t id_cap);
void botbod_ui_show_toast(const char *text);
bool botbod_ui_enqueue_approval(const botbod_ui_approval_item_t *item);
bool botbod_ui_decide_current(int option_index,
                              botbod_ui_approval_item_t *out_decided);
bool botbod_ui_decide_bound(const char *approval_id, uint32_t card_version,
                            int option_index, uint64_t now_ms,
                            botbod_ui_approval_item_t *out_decided);
bool botbod_ui_begin_submit_bound(const char *approval_id, uint32_t card_version,
                                  int option_index, uint64_t now_ms,
                                  botbod_ui_approval_item_t *out_decided);
bool botbod_ui_resolve_approval_by_id(const char *approval_id);
bool botbod_ui_revoke_approval_by_id(const char *approval_id);
bool botbod_ui_revoke_submitting_approval(void);
size_t botbod_ui_expire_timeouts(uint64_t now_ms,
                                 botbod_ui_approval_item_t *out_expired,
                                 size_t max_expired);
uint32_t botbod_ui_filter_buttons(uint32_t raw_events, int *out_button_option,
                                  botbod_ui_approval_item_t *out_decided);
uint32_t botbod_ui_filter_buttons_at(uint32_t raw_events, uint64_t now_ms,
                                     bool defer_pop, int *out_button_option,
                                     botbod_ui_approval_item_t *out_decided);
void botbod_ui_get_snapshot(botbod_ui_snapshot_t *out);
bool botbod_boot_self_check_ready(const botbod_boot_health_t *health);

/* ---------------- WebSocket 文本/二进制多片帧重组器（零堆分配） ---------------- */
typedef enum {
    BOTBOD_WS_REASM_INCOMPLETE = 0,
    BOTBOD_WS_REASM_COMPLETE   = 1,
    BOTBOD_WS_REASM_IGNORED    = 2,
    BOTBOD_WS_REASM_DROPPED    = 3
} botbod_ws_reasm_status_t;

typedef struct {
    uint8_t *buf;
    size_t cap;
    size_t msg_len;
    size_t frame_base_offset;
    size_t frame_expected_off;
    size_t frame_payload_len;
    uint8_t msg_opcode;
    bool frame_fin;
    bool in_message;
    bool in_frame;
    bool drop_until_fin;
} botbod_ws_reasm_t;

typedef struct {
    uint8_t opcode;
    const uint8_t *data;
    size_t len;
} botbod_ws_reasm_msg_t;

bool botbod_ws_reasm_init(botbod_ws_reasm_t *r, uint8_t *buf, size_t cap);
void botbod_ws_reasm_reset(botbod_ws_reasm_t *r);
botbod_ws_reasm_status_t botbod_ws_reasm_feed(botbod_ws_reasm_t *r,
                                              uint8_t op_code,
                                              bool fin,
                                              int payload_len,
                                              int payload_offset,
                                              const uint8_t *data,
                                              int data_len,
                                              botbod_ws_reasm_msg_t *out_msg);

/* ---------------- 局域网 mDNS 自动发现纯 C 核心（零堆分配） ---------------- */
#define BOTBOD_MDNS_TYPE_A   1u
#define BOTBOD_MDNS_TYPE_PTR 12u
#define BOTBOD_MDNS_TYPE_TXT 16u
#define BOTBOD_MDNS_TYPE_SRV 33u
#define BOTBOD_MDNS_DEFAULT_HOST "botbod.local"
#define BOTBOD_MDNS_DEFAULT_PORT 8080u

typedef struct {
    bool found;
    char ipv4[16];
    uint16_t port;
    char hostname[BOTBOD_HOST_MAX + 1];
    char hub_url[BOTBOD_HUB_URL_MAX];
} botbod_mdns_result_t;

size_t botbod_mdns_build_query(const char *qname, uint16_t qtype,
                               uint8_t *out_buf, size_t cap);
bool botbod_mdns_parse_response(const uint8_t *pkt, size_t len,
                                botbod_mdns_result_t *out);
bool botbod_mdns_format_fallback_url(const char *hostname, uint16_t port,
                                     char *out_url, size_t cap);

/* ---------------- 免插线手机 SoftAP 配网门户纯 C 核心（零堆分配） ---------------- */
typedef struct {
    char ssid[BOTBOD_SSID_MAX + 1];
    char password[BOTBOD_PASS_MAX + 1];
    char hub_url[BOTBOD_HUB_URL_MAX];
    char sdk_token[BOTBOD_TOKEN_MAX];
    char device_id[BOTBOD_NODE_ID_MAX + 1];
    bool hub_auto;
} botbod_portal_form_t;

size_t botbod_portal_render_html(const char *node_id, const char *ap_ssid,
                                 const char *current_hub,
                                 char *out_buf, size_t cap);
size_t botbod_portal_render_html_lang(const char *node_id, const char *ap_ssid,
                                      const char *current_hub, bool is_en,
                                      char *out_buf, size_t cap);
bool botbod_portal_parse_urlencoded(const char *body, size_t len,
                                    botbod_portal_form_t *out,
                                    char *err_buf, size_t err_cap);
bool botbod_portal_parse_urlencoded_lang(const char *body, size_t len, bool is_en,
                                         botbod_portal_form_t *out,
                                         char *err_buf, size_t err_cap);
void botbod_portal_wipe_form(botbod_portal_form_t *form);
bool botbod_portal_apply_form(const botbod_portal_form_t *form,
                              char *err_buf, size_t err_cap);
bool botbod_portal_apply_form_lang(const botbod_portal_form_t *form, bool is_en,
                                   char *err_buf, size_t err_cap);

/* ---------------- 第二阶段自适应下行音频预缓冲与主动消息静默策略核心 ---------------- */
#define BOTBOD_AUDIO_PREBUF_MIN_MS  120u
#define BOTBOD_AUDIO_PREBUF_DEF_MS  240u
#define BOTBOD_AUDIO_PREBUF_MAX_MS  560u
#define BOTBOD_AUDIO_REBUF_MIN_MS   80u
#define BOTBOD_AUDIO_REBUF_DEF_MS   180u
#define BOTBOD_AUDIO_REBUF_MAX_MS   560u
#define BOTBOD_NOTICE_ID_MAX        64
#define BOTBOD_NOTICE_CATEGORY_MAX  24
#define BOTBOD_NOTICE_URGENCY_MAX   16

typedef struct {
    uint32_t prebuf_ms;
    uint32_t rebuf_ms;
    bool short_eos_immediate;
    uint32_t generation;
} botbod_audio_prebuf_cfg_t;

typedef struct {
    uint32_t badge_count;
    uint32_t generation;
    bool unread;
    bool silent_only;
    bool wake_screen;
    char notice_id[BOTBOD_NOTICE_ID_MAX + 1];
    char job_id[BOTBOD_NOTICE_ID_MAX + 1];
    char command_id[BOTBOD_NOTICE_ID_MAX + 1];
    char category[BOTBOD_NOTICE_CATEGORY_MAX + 1];
    char urgency[BOTBOD_NOTICE_URGENCY_MAX + 1];
    char title[BOTBOD_TITLE_MAX + 1];
    char summary[BOTBOD_SUMMARY_MAX + 1];
} botbod_proactive_notice_t;

typedef struct {
    bool allow_audio;
    bool allow_wake_screen;
    bool record_badge;
    const char *ui_state;
} botbod_proactive_policy_t;

typedef struct {
    bool user_stopped;
    uint32_t stopped_gen;
    bool saw_eos_after_stop;
    uint64_t stop_ts_ms;
    char stopped_id[64];
} botbod_audio_rx_gate_t;

void botbod_audio_normalize_config(uint32_t raw_prebuf_ms,
                                   bool has_rebuf_ms, uint32_t raw_rebuf_ms,
                                   bool has_short_eos, bool short_eos_immediate,
                                   bool has_generation, uint32_t generation,
                                   botbod_audio_prebuf_cfg_t *io_cfg);
bool botbod_audio_is_wan_ws_url(const char *ws_url);
void botbod_audio_select_default_profile(const char *ws_url,
                                         botbod_audio_prebuf_cfg_t *out_cfg);
bool botbod_audio_escalate_on_underrun(botbod_audio_prebuf_cfg_t *io_cfg);
bool botbod_audio_should_start_playout(size_t avail_samples,
                                       bool rebuffering,
                                       bool eos_seen,
                                       uint64_t age_ms,
                                       uint32_t sample_rate_hz,
                                       const botbod_audio_prebuf_cfg_t *cfg);
void botbod_proactive_eval_policy(const botbod_proactive_notice_t *notice,
                                  bool local_dnd,
                                  bool screen_asleep,
                                  botbod_proactive_policy_t *out);
void botbod_audio_rx_gate_reset(botbod_audio_rx_gate_t *gate);
void botbod_audio_rx_gate_on_user_stop(botbod_audio_rx_gate_t *gate,
                                       uint32_t cur_gen,
                                       uint64_t now_ms);
void botbod_audio_rx_gate_on_user_stop_id(botbod_audio_rx_gate_t *gate,
                                          uint32_t cur_gen,
                                          const char *stream_id,
                                          uint64_t now_ms);
bool botbod_audio_rx_gate_is_stopped_stream(const botbod_audio_rx_gate_t *gate,
                                            const char *stream_id);
void botbod_audio_rx_gate_on_new_stream(botbod_audio_rx_gate_t *gate,
                                        uint32_t new_gen);
bool botbod_audio_rx_gate_on_new_stream_id(botbod_audio_rx_gate_t *gate,
                                           uint32_t new_gen,
                                           const char *stream_id);
bool botbod_audio_rx_gate_allow_frame(botbod_audio_rx_gate_t *gate,
                                      uint32_t cur_gen,
                                      bool eos_flag,
                                      uint64_t now_ms);
uint8_t botbod_subtitle_page_for_playout(uint32_t played_samples,
                                         uint32_t sample_rate_hz,
                                         const uint32_t *page_dur_ms,
                                         uint8_t page_count,
                                         uint8_t current_page);

/* ---------------- voice.session 全双工实时语音通话状态机与防回声/打断门控 ---------------- */
#define BOTBOD_VS_SESSION_ID_MAX         64u
#define BOTBOD_VS_OPEN_TIMEOUT_MS        5000ULL
#define BOTBOD_VS_MAX_DURATION_MS        (30ULL * 60ULL * 1000ULL)
#define BOTBOD_VS_ECHO_TAIL_NORMAL_MS    280ULL
#define BOTBOD_VS_ECHO_TAIL_BARGE_MS     80ULL
#define BOTBOD_VS_BARGE_ACK_TIMEOUT_MS   1200ULL

typedef enum {
    BOTBOD_VS_IDLE = 0,
    BOTBOD_VS_OPENING = 1,
    BOTBOD_VS_ACTIVE = 2
} botbod_voice_session_state_t;

typedef enum {
    BOTBOD_PWR_ACT_NONE = 0,
    BOTBOD_PWR_ACT_STOP_TURN_PLAYOUT = 1,
    BOTBOD_PWR_ACT_START_TURN = 2,
    BOTBOD_PWR_ACT_END_TURN = 3,
    BOTBOD_PWR_ACT_OPEN_VOICE_SESSION = 4,
    BOTBOD_PWR_ACT_BARGE_IN_VOICE_SESSION = 5,
    BOTBOD_PWR_ACT_CLOSE_VOICE_SESSION = 6
} botbod_pwr_home_action_t;

typedef struct {
    botbod_voice_session_state_t state;
    char session_id[BOTBOD_VS_SESSION_ID_MAX];
    char bot_id[BOTBOD_BOT_ID_MAX + 1];
    uint32_t session_seq;
    uint32_t sample_rate_hz;
    uint8_t frame_ms;
    uint64_t opened_req_ms;
    uint64_t active_since_ms;
    uint32_t last_generation_id;
    bool hub_rejected;
    /* 播报期防回声门控状态 */
    bool downlink_was_active;
    uint64_t echo_gate_until_ms;
    bool echo_gated_now;
    uint32_t echo_gated_frames;
    uint32_t uplink_sent_frames;
    /* 本端/云端瞬时打断下行屏蔽屏障 */
    bool awaiting_barge_ack;
    uint64_t barge_sent_ms;
    uint32_t barge_in_count;
    uint32_t upstream_barge_count;
    uint32_t rx_dropped_barge_frames;
} botbod_voice_session_sm_t;

void botbod_vs_reset(botbod_voice_session_sm_t *sm, bool clear_hub_rejected);
bool botbod_vs_can_start(const botbod_voice_session_sm_t *sm,
                         bool ws_connected,
                         bool bot_realtime_voice);
bool botbod_vs_begin_open(botbod_voice_session_sm_t *sm,
                          const char *bot_id,
                          uint64_t now_ms,
                          char *out_sid,
                          size_t sid_cap);
bool botbod_vs_on_opened(botbod_voice_session_sm_t *sm,
                         const char *session_id,
                         const char *reason,
                         uint32_t sample_rate_hz,
                         uint8_t frame_ms,
                         uint64_t now_ms,
                         bool *out_was_barge_ack);
bool botbod_vs_on_upstream_barge_in(botbod_voice_session_sm_t *sm,
                                    const char *session_id,
                                    uint32_t generation_id,
                                    uint64_t now_ms);
bool botbod_vs_trigger_local_barge_in(botbod_voice_session_sm_t *sm,
                                      uint64_t now_ms,
                                      char *out_sid,
                                      size_t sid_cap);
bool botbod_vs_allow_downlink_audio(botbod_voice_session_sm_t *sm,
                                    uint64_t now_ms);
void botbod_vs_note_downlink_audio_rx(botbod_voice_session_sm_t *sm,
                                      uint64_t now_ms);
bool botbod_vs_eval_uplink_echo_gate(botbod_voice_session_sm_t *sm,
                                     bool rx_audio_queued,
                                     int64_t last_spk_write_ms,
                                     bool speaker_enabled,
                                     int volume_pct,
                                     uint64_t now_ms);
bool botbod_vs_close(botbod_voice_session_sm_t *sm,
                     char *out_sid,
                     size_t sid_cap);
bool botbod_vs_on_remote_closed_or_error(botbod_voice_session_sm_t *sm,
                                        const char *session_id,
                                        bool is_error,
                                        bool is_protocol_unsupported);
bool botbod_vs_check_timeout(botbod_voice_session_sm_t *sm,
                             uint64_t now_ms,
                             bool *out_was_opening_timeout);
botbod_pwr_home_action_t botbod_vs_decide_home_pwr_action(
    const botbod_voice_session_sm_t *sm,
    bool turn_talking,
    bool rx_playing,
    bool ws_connected,
    bool bot_realtime_voice,
    bool mic_muted);

#ifdef __cplusplus
}
#endif
