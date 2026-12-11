#ifndef BBP_LITE_CODEC_H
#define BBP_LITE_CODEC_H

#include "bbp_audio.h"
#include "bbp_types.h"

#ifdef __cplusplus
extern "C" {
#endif

/* 六组共 16 种控制原语枚举 */
typedef enum {
    BBP_MSG_DEVICE_MANIFEST = 0,
    BBP_MSG_TURN_START,
    BBP_MSG_TURN_AUDIO,
    BBP_MSG_TURN_TEXT,
    BBP_MSG_TURN_END,
    BBP_MSG_TURN_CANCEL,
    BBP_MSG_TURN_ACK,
    BBP_MSG_TURN_DELTA,
    BBP_MSG_TURN_DONE,
    BBP_MSG_BOT_SWITCH,
    BBP_MSG_UI_CARD,
    BBP_MSG_UI_STATE,
    BBP_MSG_APPROVAL_REQUEST,
    BBP_MSG_APPROVAL_DECISION,
    BBP_MSG_DEVICE_INVOKE,
    BBP_MSG_DEVICE_RESULT,
    BBP_MSG_TYPE_COUNT
} bbp_msg_type_t;

typedef enum {
    BBP_MODALITY_VOICE = 0,
    BBP_MODALITY_TEXT,
    BBP_MODALITY_MIXED
} bbp_modality_t;

typedef enum {
    BBP_ROLE_USER = 0,
    BBP_ROLE_SYSTEM
} bbp_text_role_t;

typedef enum {
    BBP_TURN_END_BUTTON_RELEASED = 0,
    BBP_TURN_END_VAD_EOS,
    BBP_TURN_END_COMPLETE
} bbp_turn_end_reason_t;

typedef enum {
    BBP_CANCEL_USER_INTERRUPT = 0,
    BBP_CANCEL_ABORT,
    BBP_CANCEL_TIMEOUT
} bbp_cancel_reason_t;

typedef enum {
    BBP_FINISH_COMPLETED = 0,
    BBP_FINISH_CANCELLED,
    BBP_FINISH_ERROR
} bbp_finish_reason_t;

typedef enum {
    BBP_SWITCH_REQUEST = 0,
    BBP_SWITCH_RESULT
} bbp_switch_direction_t;

typedef enum {
    BBP_SCREEN_NONE = 0,
    BBP_SCREEN_ROUND,
    BBP_SCREEN_RECT,
    BBP_SCREEN_EPD
} bbp_screen_shape_t;

typedef enum {
    BBP_URGENCY_LOW = 0,
    BBP_URGENCY_NORMAL,
    BBP_URGENCY_HIGH
} bbp_urgency_t;

typedef enum {
    BBP_UI_SHOWN = 0,
    BBP_UI_DISMISSED,
    BBP_UI_EXPIRED,
    BBP_UI_INTERACTED,
    BBP_UI_IDLE
} bbp_ui_lifecycle_t;

typedef enum {
    BBP_RISK_LOW = 0,
    BBP_RISK_MEDIUM,
    BBP_RISK_HIGH,
    BBP_RISK_CRITICAL
} bbp_risk_level_t;

typedef enum {
    BBP_DECISION_APPROVE = 0,
    BBP_DECISION_DENY,
    BBP_DECISION_TIMEOUT,
    BBP_DECISION_CANCELLED
} bbp_approval_decision_t;

typedef enum {
    BBP_SOURCE_PHYSICAL_BUTTON = 0,
    BBP_SOURCE_TOUCH_SCREEN,
    BBP_SOURCE_TIMEOUT_FAIL_CLOSED
} bbp_decision_source_t;

typedef struct {
    char code[BBP_ERROR_CODE_MAX_LEN * 4U + 1U];
    char message[BBP_ERROR_MSG_MAX_LEN * 4U + 1U];
} bbp_error_info_t;

typedef struct {
    bbp_audio_codec_t codecs[3];
    size_t codec_count;
    uint32_t sample_rates[4];
    size_t sample_rate_count;
    uint8_t frame_ms;
} bbp_manifest_audio_t;

typedef struct {
    bool has_screen;
    bool has_shape;
    bbp_screen_shape_t shape;
    bool has_width;
    uint32_t width;
    bool has_height;
    uint32_t height;
    bool has_touch;
    bool touch;
} bbp_manifest_screen_t;

typedef struct {
    bool buttons;
    bool sensors;
    bool camera;
    bool offline_queue;
} bbp_manifest_caps_t;

/* 1. device.manifest */
typedef struct {
    char node_id[BBP_NODE_ID_MAX_LEN * 4U + 1U];
    char model_id[BBP_MODEL_ID_MAX_LEN + 1U];
    char display_name[BBP_DISPLAY_NAME_MAX_LEN * 4U + 1U];
    char firmware_version[BBP_FW_VERSION_MAX_LEN * 4U + 1U];
    bool has_active_bot_id;
    char active_bot_id[BBP_BOT_ID_MAX_LEN + 1U];
    bbp_manifest_audio_t audio;
    bool has_screen;
    bbp_manifest_screen_t screen;
    bbp_manifest_caps_t capabilities;
    bool has_guide;
    char guide[BBP_GUIDE_MAX_UTF8_BYTES + 1U];
} bbp_device_manifest_t;

/* 2. turn.start */
typedef struct {
    char turn_id[BBP_TURN_ID_MAX_LEN * 4U + 1U];
    bool has_bot_id;
    char bot_id[BBP_BOT_ID_MAX_LEN + 1U];
    bbp_modality_t modality;
    bool has_codec;
    bbp_audio_codec_t codec;
    bool has_sample_rate;
    uint32_t sample_rate;
    bool has_offline_queued;
    bool offline_queued;
    bool has_queued_at_ms;
    uint64_t queued_at_ms;
} bbp_turn_start_t;

/* 3. turn.audio */
typedef struct {
    char turn_id[BBP_TURN_ID_MAX_LEN * 4U + 1U];
    uint64_t seq;
    bbp_audio_codec_t encoding;
    bool has_data_b64;
    char data_b64[BBP_TURN_AUDIO_B64_BUF_SIZE];
} bbp_turn_audio_t;

/* 4. turn.text */
typedef struct {
    char turn_id[BBP_TURN_ID_MAX_LEN * 4U + 1U];
    char text[BBP_TURN_TEXT_BUF_SIZE];
    bbp_text_role_t role;
} bbp_turn_text_t;

/* 5. turn.end */
typedef struct {
    char turn_id[BBP_TURN_ID_MAX_LEN * 4U + 1U];
    bbp_turn_end_reason_t reason;
    uint64_t total_audio_frames;
} bbp_turn_end_t;

/* 6. turn.cancel */
typedef struct {
    char turn_id[BBP_TURN_ID_MAX_LEN * 4U + 1U];
    bbp_cancel_reason_t reason;
} bbp_turn_cancel_t;

/* 7. turn.ack */
typedef struct {
    char turn_id[BBP_TURN_ID_MAX_LEN * 4U + 1U];
    bool accepted;
    char task_id[BBP_TASK_ID_MAX_LEN * 4U + 1U];
    bbp_terminal_state_t state;
    char bot_id[BBP_BOT_ID_MAX_LEN + 1U];
} bbp_turn_ack_t;

/* 8. turn.delta */
typedef struct {
    char turn_id[BBP_TURN_ID_MAX_LEN * 4U + 1U];
    char text_delta[BBP_TURN_DELTA_BUF_SIZE];
    bool final_chunk;
} bbp_turn_delta_t;

/* 9. turn.done */
typedef struct {
    char turn_id[BBP_TURN_ID_MAX_LEN * 4U + 1U];
    bool has_final_text;
    char final_text[BBP_FINAL_TEXT_BUF_SIZE];
    bbp_finish_reason_t finish_reason;
    bool has_error;
    bbp_error_info_t error;
} bbp_turn_done_t;

/* 10. bot.switch */
typedef struct {
    bbp_switch_direction_t direction;
    bool has_target_bot_id;
    char target_bot_id[BBP_BOT_ID_MAX_LEN + 1U];
    bool has_ok;
    bool ok;
    bool has_active_bot_id;
    char active_bot_id[BBP_BOT_ID_MAX_LEN + 1U];
    bool has_previous_bot_id;
    char previous_bot_id[BBP_BOT_ID_MAX_LEN + 1U];
    bool has_error;
    char error[BBP_ERROR_MSG_MAX_LEN * 4U + 1U];
} bbp_bot_switch_t;

/* 11. ui.card */
typedef struct {
    char action_id[BBP_ACTION_ID_MAX_LEN * 4U + 1U];
    char label[BBP_LABEL_MAX_UTF8_BYTES + 1U];
} bbp_ui_action_t;

typedef struct {
    char card_id[BBP_CARD_ID_MAX_LEN * 4U + 1U];
    char title[128U * 4U + 1U];
    char body[2048U * 4U + 1U];
    bbp_urgency_t urgency;
    uint32_t ttl_seconds;
    bool has_actions;
    bbp_ui_action_t actions[BBP_UI_CARD_MAX_ACTIONS];
    size_t action_count;
} bbp_ui_card_t;

/* 12. ui.state */
typedef struct {
    bool has_card_id;
    char card_id[BBP_CARD_ID_MAX_LEN * 4U + 1U];
    bool has_widget_id;
    char widget_id[BBP_WIDGET_ID_MAX_LEN * 4U + 1U];
    bbp_ui_lifecycle_t state;
    bool has_selected_action_id;
    char selected_action_id[BBP_ACTION_ID_MAX_LEN * 4U + 1U];
} bbp_ui_state_t;

/* 13. approval.request */
typedef struct {
    char approval_id[BBP_UUID_STR_LEN + 1U];
    char interaction_id[BBP_UUID_STR_LEN + 1U];
    char nonce_token[BBP_NONCE_MAX_LEN * 4U + 1U];
    char bot_id[BBP_BOT_ID_MAX_LEN + 1U];
    char action[128U * 4U + 1U];
    char title[96U * 4U + 1U];
    char summary[512U * 4U + 1U];
    bbp_risk_level_t risk_level;
    uint32_t ttl_seconds;
    uint64_t expires_at_ms;
    bool has_options;
    char options[BBP_APPROVAL_MAX_OPTIONS][BBP_OPTION_MAX_UTF8_BYTES + 1U];
    size_t option_count;
} bbp_approval_request_t;

/* 14. approval.decision */
typedef struct {
    char approval_id[BBP_UUID_STR_LEN + 1U];
    char interaction_id[BBP_UUID_STR_LEN + 1U];
    char nonce_token[BBP_NONCE_MAX_LEN * 4U + 1U];
    bbp_approval_decision_t decision;
    bbp_decision_source_t source;
    uint64_t decided_at_ms;
} bbp_approval_decision_t_msg;

/* 15. device.invoke */
typedef struct {
    char invoke_id[BBP_ID_MAX_LEN * 4U + 1U];
    char command[129];
    char params_json[BBP_RAW_JSON_BUF_SIZE];
    uint32_t timeout_ms;
} bbp_device_invoke_t;

/* 16. device.result */
typedef struct {
    char invoke_id[BBP_ID_MAX_LEN * 4U + 1U];
    bool ok;
    bool has_payload;
    char payload_json[BBP_RAW_JSON_BUF_SIZE];
    bool has_error;
    bbp_error_info_t error;
} bbp_device_result_t;

/* 通用 BBP-Lite/1.0 顶层信封结构（注意结构体体积较大，严禁在协议库内部栈分配） */
typedef struct {
    char version[8];
    bbp_msg_type_t type;
    char id[BBP_ID_MAX_LEN + 1U];
    uint64_t ts;
    uint64_t seq;
    union {
        bbp_device_manifest_t device_manifest;
        bbp_turn_start_t turn_start;
        bbp_turn_audio_t turn_audio;
        bbp_turn_text_t turn_text;
        bbp_turn_end_t turn_end;
        bbp_turn_cancel_t turn_cancel;
        bbp_turn_ack_t turn_ack;
        bbp_turn_delta_t turn_delta;
        bbp_turn_done_t turn_done;
        bbp_bot_switch_t bot_switch;
        bbp_ui_card_t ui_card;
        bbp_ui_state_t ui_state;
        bbp_approval_request_t approval_request;
        bbp_approval_decision_t_msg approval_decision;
        bbp_device_invoke_t device_invoke;
        bbp_device_result_t device_result;
    } payload;
} bbp_envelope_t;

/* 初始化信封默认值 */
void bbp_envelope_init(bbp_envelope_t *env, bbp_msg_type_t type);

/* 校验信封结构体是否符合全部契约与 UTF-8 字节限制 */
bbp_err_t bbp_envelope_validate(const bbp_envelope_t *env);

/* 将信封结构体编码为单行合法 UTF-8 JSON 字符串 */
bbp_err_t bbp_envelope_encode(const bbp_envelope_t *env,
                              char *out_buf,
                              size_t out_cap,
                              size_t *out_len);

/* 从 UTF-8 JSON 文本解析并严格校验信封结构体（支持任意键序与忽略未知字段） */
bbp_err_t bbp_envelope_decode(const char *json_buf,
                              size_t json_len,
                              bbp_envelope_t *out_env);

/* 校验 bot_id 是否符合协议正则 ^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$ */
bool bbp_validate_bot_id(const char *bot_id);

/* 消息类型枚举合法性校验与线格式字符串双向转换 */
bool bbp_msg_type_is_valid(bbp_msg_type_t type);
const char *bbp_msg_type_to_str(bbp_msg_type_t type);
bbp_err_t bbp_msg_type_from_str(const char *str, size_t len, bbp_msg_type_t *out_type);

#ifdef __cplusplus
}
#endif

#endif /* BBP_LITE_CODEC_H */
