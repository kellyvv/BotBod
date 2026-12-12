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
    char id[BOTBOD_BOT_ID_MAX + 1];
    char display_name[BOTBOD_DISPLAY_NAME_MAX + 1];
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
bool botbod_ui_has_approval(void);
bool botbod_ui_update_bots(const botbod_ui_bot_entry_t *bots, size_t count,
                           const char *active_bot_id);
bool botbod_ui_set_active_bot(const char *bot_id, const char *display_name);
bool botbod_ui_cycle_next_bot(char *out_bot_id, size_t id_cap);
void botbod_ui_show_toast(const char *text);
bool botbod_ui_enqueue_approval(const botbod_ui_approval_item_t *item);
bool botbod_ui_decide_current(int option_index,
                              botbod_ui_approval_item_t *out_decided);
bool botbod_ui_resolve_approval_by_id(const char *approval_id);
size_t botbod_ui_expire_timeouts(uint64_t now_ms,
                                 botbod_ui_approval_item_t *out_expired,
                                 size_t max_expired);
uint32_t botbod_ui_filter_buttons(uint32_t raw_events, int *out_button_option,
                                  botbod_ui_approval_item_t *out_decided);
void botbod_ui_get_snapshot(botbod_ui_snapshot_t *out);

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

#ifdef __cplusplus
}
#endif
