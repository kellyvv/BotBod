#include "bbp_lite/bbp_codec.h"
#include "bbp_lite/bbp_json.h"

#include <string.h>

static const char *const k_msg_type_names[BBP_MSG_TYPE_COUNT] = {
    "device.manifest",
    "turn.start",
    "turn.audio",
    "turn.text",
    "turn.end",
    "turn.cancel",
    "turn.ack",
    "turn.delta",
    "turn.done",
    "bot.switch",
    "ui.card",
    "ui.state",
    "approval.request",
    "approval.decision",
    "device.invoke",
    "device.result"
};

bool bbp_msg_type_is_valid(bbp_msg_type_t type) {
    return (int)type >= 0 && type < BBP_MSG_TYPE_COUNT;
}

const char *bbp_msg_type_to_str(bbp_msg_type_t type) {
    if (!bbp_msg_type_is_valid(type)) {
        return "unknown";
    }
    return k_msg_type_names[(size_t)type];
}

bbp_err_t bbp_msg_type_from_str(const char *str, size_t len, bbp_msg_type_t *out_type) {
    size_t i = 0U;

    if (str == NULL || out_type == NULL) {
        return BBP_ERR_INVALID_ARG;
    }
    for (i = 0U; i < (size_t)BBP_MSG_TYPE_COUNT; i++) {
        size_t nlen = strlen(k_msg_type_names[i]);
        if (len == nlen && memcmp(str, k_msg_type_names[i], nlen) == 0) {
            *out_type = (bbp_msg_type_t)i;
            return BBP_OK;
        }
    }
    return BBP_ERR_SCHEMA_MISMATCH;
}

static bool is_ascii_alnum_lower(char ch) {
    return (ch >= 'a' && ch <= 'z') || (ch >= '0' && ch <= '9');
}

static bool is_hex_char(char ch) {
    return (ch >= '0' && ch <= '9') ||
           (ch >= 'a' && ch <= 'f') ||
           (ch >= 'A' && ch <= 'F');
}

static bool validate_id_pattern(const char *s) {
    size_t len = 0U;
    size_t i = 0U;

    if (s == NULL) {
        return false;
    }
    len = strlen(s);
    if (len < 1U || len > BBP_ID_MAX_LEN) {
        return false;
    }
    for (i = 0U; i < len; i++) {
        char c = s[i];
        bool ok = (c >= 'A' && c <= 'Z') ||
                  (c >= 'a' && c <= 'z') ||
                  (c >= '0' && c <= '9') ||
                  c == '_' || c == '-';
        if (!ok) {
            return false;
        }
    }
    return true;
}

static bool validate_bot_id_pattern(const char *s) {
    size_t len = 0U;
    size_t i = 0U;

    if (s == NULL) {
        return false;
    }
    len = strlen(s);
    /* ^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$ */
    if (len < 3U || len > BBP_BOT_ID_MAX_LEN) {
        return false;
    }
    if (!is_ascii_alnum_lower(s[0]) || !is_ascii_alnum_lower(s[len - 1U])) {
        return false;
    }
    for (i = 1U; i + 1U < len; i++) {
        if (!is_ascii_alnum_lower(s[i]) && s[i] != '-') {
            return false;
        }
    }
    return true;
}

bool bbp_validate_bot_id(const char *bot_id) {
    return validate_bot_id_pattern(bot_id);
}

static bool validate_model_id_pattern(const char *s) {
    size_t len = 0U;
    size_t i = 0U;

    if (s == NULL) {
        return false;
    }
    len = strlen(s);
    if (len < 1U || len > BBP_MODEL_ID_MAX_LEN) {
        return false;
    }
    for (i = 0U; i < len; i++) {
        if (!is_ascii_alnum_lower(s[i]) && s[i] != '-') {
            return false;
        }
    }
    return true;
}

static bool validate_uuid4_pattern(const char *s) {
    size_t i = 0U;

    if (s == NULL || strlen(s) != BBP_UUID_STR_LEN) {
        return false;
    }
    for (i = 0U; i < BBP_UUID_STR_LEN; i++) {
        if (i == 8U || i == 13U || i == 18U || i == 23U) {
            if (s[i] != '-') {
                return false;
            }
        } else if (i == 14U) {
            if (s[i] != '4') {
                return false;
            }
        } else if (i == 19U) {
            char c = s[i];
            if (c != '8' && c != '9' && c != 'a' && c != 'b' && c != 'A' && c != 'B') {
                return false;
            }
        } else {
            if (!is_hex_char(s[i])) {
                return false;
            }
        }
    }
    return true;
}

static bool validate_command_pattern(const char *s) {
    size_t len = 0U;
    size_t i = 0U;
    size_t dots = 0U;

    if (s == NULL) {
        return false;
    }
    len = strlen(s);
    if (len < 3U || len > 128U) {
        return false;
    }

    while (i < len) {
        if (!(s[i] >= 'a' && s[i] <= 'z')) {
            return false;
        }
        i += 1U;
        while (i < len && s[i] != '.') {
            char c = s[i];
            if (!((c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_')) {
                return false;
            }
            i += 1U;
        }
        if (i < len && s[i] == '.') {
            dots += 1U;
            i += 1U;
            if (i >= len) {
                return false;
            }
        }
    }
    return dots >= 1U;
}

static bbp_err_t validate_cp_range(const char *s, size_t min_cp, size_t max_cp) {
    size_t byte_len = 0U;
    size_t cp_count = 0U;
    bbp_err_t err = BBP_OK;

    if (s == NULL) {
        return BBP_ERR_INVALID_ARG;
    }
    byte_len = strlen(s);
    err = bbp_utf8_validate(s, byte_len, &cp_count);
    if (err != BBP_OK) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    if (cp_count < min_cp || cp_count > max_cp) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    return BBP_OK;
}

static bbp_err_t validate_utf8_bytes_range(const char *s, size_t min_bytes, size_t max_bytes) {
    size_t byte_len = 0U;
    bbp_err_t err = BBP_OK;

    if (s == NULL) {
        return BBP_ERR_INVALID_ARG;
    }
    byte_len = strlen(s);
    err = bbp_utf8_validate(s, byte_len, NULL);
    if (err != BBP_OK) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    if (byte_len > max_bytes) {
        return BBP_ERR_UTF8_TOO_LONG;
    }
    if (byte_len < min_bytes) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    return BBP_OK;
}

static const char *modality_to_str(bbp_modality_t m) {
    switch (m) {
    case BBP_MODALITY_VOICE:
        return "voice";
    case BBP_MODALITY_TEXT:
        return "text";
    case BBP_MODALITY_MIXED:
        return "mixed";
    default:
        return NULL;
    }
}

static bbp_err_t modality_from_str(const char *s, size_t len, bbp_modality_t *out) {
    if (len == 5U && memcmp(s, "voice", 5U) == 0) {
        *out = BBP_MODALITY_VOICE;
        return BBP_OK;
    }
    if (len == 4U && memcmp(s, "text", 4U) == 0) {
        *out = BBP_MODALITY_TEXT;
        return BBP_OK;
    }
    if (len == 5U && memcmp(s, "mixed", 5U) == 0) {
        *out = BBP_MODALITY_MIXED;
        return BBP_OK;
    }
    return BBP_ERR_SCHEMA_MISMATCH;
}

static const char *role_to_str(bbp_text_role_t r) {
    switch (r) {
    case BBP_ROLE_USER:
        return "user";
    case BBP_ROLE_SYSTEM:
        return "system";
    default:
        return NULL;
    }
}

static bbp_err_t role_from_str(const char *s, size_t len, bbp_text_role_t *out) {
    if (len == 4U && memcmp(s, "user", 4U) == 0) {
        *out = BBP_ROLE_USER;
        return BBP_OK;
    }
    if (len == 6U && memcmp(s, "system", 6U) == 0) {
        *out = BBP_ROLE_SYSTEM;
        return BBP_OK;
    }
    return BBP_ERR_SCHEMA_MISMATCH;
}

static const char *turn_end_reason_to_str(bbp_turn_end_reason_t r) {
    switch (r) {
    case BBP_TURN_END_BUTTON_RELEASED:
        return "button_released";
    case BBP_TURN_END_VAD_EOS:
        return "vad_eos";
    case BBP_TURN_END_COMPLETE:
        return "complete";
    default:
        return NULL;
    }
}

static bbp_err_t turn_end_reason_from_str(const char *s, size_t len, bbp_turn_end_reason_t *out) {
    if (len == 15U && memcmp(s, "button_released", 15U) == 0) {
        *out = BBP_TURN_END_BUTTON_RELEASED;
        return BBP_OK;
    }
    if (len == 7U && memcmp(s, "vad_eos", 7U) == 0) {
        *out = BBP_TURN_END_VAD_EOS;
        return BBP_OK;
    }
    if (len == 8U && memcmp(s, "complete", 8U) == 0) {
        *out = BBP_TURN_END_COMPLETE;
        return BBP_OK;
    }
    return BBP_ERR_SCHEMA_MISMATCH;
}

static const char *cancel_reason_to_str(bbp_cancel_reason_t r) {
    switch (r) {
    case BBP_CANCEL_USER_INTERRUPT:
        return "user_interrupt";
    case BBP_CANCEL_ABORT:
        return "abort";
    case BBP_CANCEL_TIMEOUT:
        return "timeout";
    default:
        return NULL;
    }
}

static bbp_err_t cancel_reason_from_str(const char *s, size_t len, bbp_cancel_reason_t *out) {
    if (len == 14U && memcmp(s, "user_interrupt", 14U) == 0) {
        *out = BBP_CANCEL_USER_INTERRUPT;
        return BBP_OK;
    }
    if (len == 5U && memcmp(s, "abort", 5U) == 0) {
        *out = BBP_CANCEL_ABORT;
        return BBP_OK;
    }
    if (len == 7U && memcmp(s, "timeout", 7U) == 0) {
        *out = BBP_CANCEL_TIMEOUT;
        return BBP_OK;
    }
    return BBP_ERR_SCHEMA_MISMATCH;
}

static const char *finish_reason_to_str(bbp_finish_reason_t r) {
    switch (r) {
    case BBP_FINISH_COMPLETED:
        return "completed";
    case BBP_FINISH_CANCELLED:
        return "cancelled";
    case BBP_FINISH_ERROR:
        return "error";
    default:
        return NULL;
    }
}

static bbp_err_t finish_reason_from_str(const char *s, size_t len, bbp_finish_reason_t *out) {
    if (len == 9U && memcmp(s, "completed", 9U) == 0) {
        *out = BBP_FINISH_COMPLETED;
        return BBP_OK;
    }
    if (len == 9U && memcmp(s, "cancelled", 9U) == 0) {
        *out = BBP_FINISH_CANCELLED;
        return BBP_OK;
    }
    if (len == 5U && memcmp(s, "error", 5U) == 0) {
        *out = BBP_FINISH_ERROR;
        return BBP_OK;
    }
    return BBP_ERR_SCHEMA_MISMATCH;
}

static const char *switch_dir_to_str(bbp_switch_direction_t d) {
    switch (d) {
    case BBP_SWITCH_REQUEST:
        return "request";
    case BBP_SWITCH_RESULT:
        return "result";
    default:
        return NULL;
    }
}

static bbp_err_t switch_dir_from_str(const char *s, size_t len, bbp_switch_direction_t *out) {
    if (len == 7U && memcmp(s, "request", 7U) == 0) {
        *out = BBP_SWITCH_REQUEST;
        return BBP_OK;
    }
    if (len == 6U && memcmp(s, "result", 6U) == 0) {
        *out = BBP_SWITCH_RESULT;
        return BBP_OK;
    }
    return BBP_ERR_SCHEMA_MISMATCH;
}

static const char *screen_shape_to_str(bbp_screen_shape_t s) {
    switch (s) {
    case BBP_SCREEN_NONE:
        return "none";
    case BBP_SCREEN_ROUND:
        return "round";
    case BBP_SCREEN_RECT:
        return "rect";
    case BBP_SCREEN_EPD:
        return "epd";
    default:
        return NULL;
    }
}

static bbp_err_t screen_shape_from_str(const char *s, size_t len, bbp_screen_shape_t *out) {
    if (len == 4U && memcmp(s, "none", 4U) == 0) {
        *out = BBP_SCREEN_NONE;
        return BBP_OK;
    }
    if (len == 5U && memcmp(s, "round", 5U) == 0) {
        *out = BBP_SCREEN_ROUND;
        return BBP_OK;
    }
    if (len == 4U && memcmp(s, "rect", 4U) == 0) {
        *out = BBP_SCREEN_RECT;
        return BBP_OK;
    }
    if (len == 3U && memcmp(s, "epd", 3U) == 0) {
        *out = BBP_SCREEN_EPD;
        return BBP_OK;
    }
    return BBP_ERR_SCHEMA_MISMATCH;
}

static const char *urgency_to_str(bbp_urgency_t u) {
    switch (u) {
    case BBP_URGENCY_LOW:
        return "low";
    case BBP_URGENCY_NORMAL:
        return "normal";
    case BBP_URGENCY_HIGH:
        return "high";
    default:
        return NULL;
    }
}

static bbp_err_t urgency_from_str(const char *s, size_t len, bbp_urgency_t *out) {
    if (len == 3U && memcmp(s, "low", 3U) == 0) {
        *out = BBP_URGENCY_LOW;
        return BBP_OK;
    }
    if (len == 6U && memcmp(s, "normal", 6U) == 0) {
        *out = BBP_URGENCY_NORMAL;
        return BBP_OK;
    }
    if (len == 4U && memcmp(s, "high", 4U) == 0) {
        *out = BBP_URGENCY_HIGH;
        return BBP_OK;
    }
    return BBP_ERR_SCHEMA_MISMATCH;
}

static const char *ui_state_to_str(bbp_ui_lifecycle_t st) {
    switch (st) {
    case BBP_UI_SHOWN:
        return "shown";
    case BBP_UI_DISMISSED:
        return "dismissed";
    case BBP_UI_EXPIRED:
        return "expired";
    case BBP_UI_INTERACTED:
        return "interacted";
    case BBP_UI_IDLE:
        return "idle";
    default:
        return NULL;
    }
}

static bbp_err_t ui_state_from_str(const char *s, size_t len, bbp_ui_lifecycle_t *out) {
    if (len == 5U && memcmp(s, "shown", 5U) == 0) {
        *out = BBP_UI_SHOWN;
        return BBP_OK;
    }
    if (len == 9U && memcmp(s, "dismissed", 9U) == 0) {
        *out = BBP_UI_DISMISSED;
        return BBP_OK;
    }
    if (len == 7U && memcmp(s, "expired", 7U) == 0) {
        *out = BBP_UI_EXPIRED;
        return BBP_OK;
    }
    if (len == 10U && memcmp(s, "interacted", 10U) == 0) {
        *out = BBP_UI_INTERACTED;
        return BBP_OK;
    }
    if (len == 4U && memcmp(s, "idle", 4U) == 0) {
        *out = BBP_UI_IDLE;
        return BBP_OK;
    }
    return BBP_ERR_SCHEMA_MISMATCH;
}

static const char *risk_level_to_str(bbp_risk_level_t r) {
    switch (r) {
    case BBP_RISK_LOW:
        return "low";
    case BBP_RISK_MEDIUM:
        return "medium";
    case BBP_RISK_HIGH:
        return "high";
    case BBP_RISK_CRITICAL:
        return "critical";
    default:
        return NULL;
    }
}

static bbp_err_t risk_level_from_str(const char *s, size_t len, bbp_risk_level_t *out) {
    if (len == 3U && memcmp(s, "low", 3U) == 0) {
        *out = BBP_RISK_LOW;
        return BBP_OK;
    }
    if (len == 6U && memcmp(s, "medium", 6U) == 0) {
        *out = BBP_RISK_MEDIUM;
        return BBP_OK;
    }
    if (len == 4U && memcmp(s, "high", 4U) == 0) {
        *out = BBP_RISK_HIGH;
        return BBP_OK;
    }
    if (len == 8U && memcmp(s, "critical", 8U) == 0) {
        *out = BBP_RISK_CRITICAL;
        return BBP_OK;
    }
    return BBP_ERR_SCHEMA_MISMATCH;
}

static const char *decision_to_str(bbp_approval_decision_t d) {
    switch (d) {
    case BBP_DECISION_APPROVE:
        return "approve";
    case BBP_DECISION_DENY:
        return "deny";
    case BBP_DECISION_TIMEOUT:
        return "timeout";
    case BBP_DECISION_CANCELLED:
        return "cancelled";
    default:
        return NULL;
    }
}

static bbp_err_t decision_from_str(const char *s, size_t len, bbp_approval_decision_t *out) {
    if (len == 7U && memcmp(s, "approve", 7U) == 0) {
        *out = BBP_DECISION_APPROVE;
        return BBP_OK;
    }
    if (len == 4U && memcmp(s, "deny", 4U) == 0) {
        *out = BBP_DECISION_DENY;
        return BBP_OK;
    }
    if (len == 7U && memcmp(s, "timeout", 7U) == 0) {
        *out = BBP_DECISION_TIMEOUT;
        return BBP_OK;
    }
    if (len == 9U && memcmp(s, "cancelled", 9U) == 0) {
        *out = BBP_DECISION_CANCELLED;
        return BBP_OK;
    }
    return BBP_ERR_SCHEMA_MISMATCH;
}

static const char *source_to_str(bbp_decision_source_t s) {
    switch (s) {
    case BBP_SOURCE_PHYSICAL_BUTTON:
        return "physical_button";
    case BBP_SOURCE_TOUCH_SCREEN:
        return "touch_screen";
    case BBP_SOURCE_TIMEOUT_FAIL_CLOSED:
        return "timeout_fail_closed";
    default:
        return NULL;
    }
}

static bbp_err_t source_from_str(const char *s, size_t len, bbp_decision_source_t *out) {
    if (len == 15U && memcmp(s, "physical_button", 15U) == 0) {
        *out = BBP_SOURCE_PHYSICAL_BUTTON;
        return BBP_OK;
    }
    if (len == 12U && memcmp(s, "touch_screen", 12U) == 0) {
        *out = BBP_SOURCE_TOUCH_SCREEN;
        return BBP_OK;
    }
    if (len == 19U && memcmp(s, "timeout_fail_closed", 19U) == 0) {
        *out = BBP_SOURCE_TIMEOUT_FAIL_CLOSED;
        return BBP_OK;
    }
    return BBP_ERR_SCHEMA_MISMATCH;
}

static bool is_valid_sample_rate(uint64_t sr) {
    return sr == 8000ULL || sr == 16000ULL || sr == 24000ULL || sr == 48000ULL;
}

static bool is_valid_frame_ms(uint64_t ms) {
    return ms == 10ULL || ms == 20ULL || ms == 40ULL || ms == 60ULL;
}

void bbp_envelope_init(bbp_envelope_t *env, bbp_msg_type_t type) {
    if (env == NULL) {
        return;
    }
    memset(env, 0, sizeof(*env));
    memcpy(env->version, BBP_PROTOCOL_VERSION, sizeof(BBP_PROTOCOL_VERSION));
    env->type = type;
    if (type == BBP_MSG_DEVICE_INVOKE) {
        memcpy(env->payload.device_invoke.params_json, "{}", 3U);
    } else if (type == BBP_MSG_DEVICE_RESULT) {
        memcpy(env->payload.device_result.payload_json, "{}", 3U);
    }
}

/* ==================== 校验逻辑 ==================== */

static bbp_err_t validate_manifest(const bbp_device_manifest_t *m) {
    size_t i = 0U;
    size_t j = 0U;
    bbp_err_t err = BBP_OK;

    if ((err = validate_cp_range(m->node_id, 1U, BBP_NODE_ID_MAX_LEN)) != BBP_OK) {
        return err;
    }
    if (!validate_model_id_pattern(m->model_id)) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    if ((err = validate_cp_range(m->display_name, 1U, BBP_DISPLAY_NAME_MAX_LEN)) != BBP_OK) {
        return err;
    }
    if ((err = validate_cp_range(m->firmware_version, 1U, BBP_FW_VERSION_MAX_LEN)) != BBP_OK) {
        return err;
    }
    if (m->has_active_bot_id && !validate_bot_id_pattern(m->active_bot_id)) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    if (m->audio.codec_count < 1U || m->audio.codec_count > 3U) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (i = 0U; i < m->audio.codec_count; i++) {
        if (!bbp_audio_codec_is_valid(m->audio.codecs[i])) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        for (j = i + 1U; j < m->audio.codec_count; j++) {
            if (m->audio.codecs[i] == m->audio.codecs[j]) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
        }
    }
    if (m->audio.sample_rate_count < 1U || m->audio.sample_rate_count > 4U) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (i = 0U; i < m->audio.sample_rate_count; i++) {
        if (!is_valid_sample_rate(m->audio.sample_rates[i])) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        for (j = i + 1U; j < m->audio.sample_rate_count; j++) {
            if (m->audio.sample_rates[i] == m->audio.sample_rates[j]) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
        }
    }
    if (!is_valid_frame_ms(m->audio.frame_ms)) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    if (m->has_screen && m->screen.has_shape) {
        if (screen_shape_to_str(m->screen.shape) == NULL) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
    }
    if (m->has_guide) {
        err = validate_utf8_bytes_range(m->guide, 0U, BBP_GUIDE_MAX_UTF8_BYTES);
        if (err != BBP_OK) {
            return err;
        }
    }
    return BBP_OK;
}

bbp_err_t bbp_envelope_validate(const bbp_envelope_t *env) {
    bbp_err_t err = BBP_OK;
    size_t i = 0U;
    size_t j = 0U;

    if (env == NULL) {
        return BBP_ERR_INVALID_ARG;
    }
    if (strcmp(env->version, BBP_PROTOCOL_VERSION) != 0) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    if (!bbp_msg_type_is_valid(env->type)) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    if (!validate_id_pattern(env->id)) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }

    switch (env->type) {
    case BBP_MSG_DEVICE_MANIFEST:
        return validate_manifest(&env->payload.device_manifest);

    case BBP_MSG_TURN_START: {
        const bbp_turn_start_t *p = &env->payload.turn_start;
        if ((err = validate_cp_range(p->turn_id, 1U, BBP_TURN_ID_MAX_LEN)) != BBP_OK) {
            return err;
        }
        if (p->has_bot_id && !validate_bot_id_pattern(p->bot_id)) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        if (modality_to_str(p->modality) == NULL) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        if (p->has_codec && !bbp_audio_codec_is_valid(p->codec)) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        if (p->has_sample_rate && !is_valid_sample_rate(p->sample_rate)) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        return BBP_OK;
    }

    case BBP_MSG_TURN_AUDIO: {
        const bbp_turn_audio_t *p = &env->payload.turn_audio;
        if ((err = validate_cp_range(p->turn_id, 1U, BBP_TURN_ID_MAX_LEN)) != BBP_OK) {
            return err;
        }
        if (!bbp_audio_codec_is_valid(p->encoding)) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        if (p->has_data_b64 && strlen(p->data_b64) == 0U) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        return BBP_OK;
    }

    case BBP_MSG_TURN_TEXT: {
        const bbp_turn_text_t *p = &env->payload.turn_text;
        if ((err = validate_cp_range(p->turn_id, 1U, BBP_TURN_ID_MAX_LEN)) != BBP_OK) {
            return err;
        }
        if ((err = validate_cp_range(p->text, 1U, 16384U)) != BBP_OK) {
            return err;
        }
        if (role_to_str(p->role) == NULL) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        return BBP_OK;
    }

    case BBP_MSG_TURN_END: {
        const bbp_turn_end_t *p = &env->payload.turn_end;
        if ((err = validate_cp_range(p->turn_id, 1U, BBP_TURN_ID_MAX_LEN)) != BBP_OK) {
            return err;
        }
        if (turn_end_reason_to_str(p->reason) == NULL) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        return BBP_OK;
    }

    case BBP_MSG_TURN_CANCEL: {
        const bbp_turn_cancel_t *p = &env->payload.turn_cancel;
        if ((err = validate_cp_range(p->turn_id, 1U, BBP_TURN_ID_MAX_LEN)) != BBP_OK) {
            return err;
        }
        if (cancel_reason_to_str(p->reason) == NULL) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        return BBP_OK;
    }

    case BBP_MSG_TURN_ACK: {
        const bbp_turn_ack_t *p = &env->payload.turn_ack;
        if ((err = validate_cp_range(p->turn_id, 1U, BBP_TURN_ID_MAX_LEN)) != BBP_OK) {
            return err;
        }
        if ((err = validate_cp_range(p->task_id, 1U, BBP_TASK_ID_MAX_LEN)) != BBP_OK) {
            return err;
        }
        if (!bbp_terminal_state_is_valid(p->state)) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        if (!validate_bot_id_pattern(p->bot_id)) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        return BBP_OK;
    }

    case BBP_MSG_TURN_DELTA: {
        const bbp_turn_delta_t *p = &env->payload.turn_delta;
        if ((err = validate_cp_range(p->turn_id, 1U, BBP_TURN_ID_MAX_LEN)) != BBP_OK) {
            return err;
        }
        return bbp_utf8_validate(p->text_delta, strlen(p->text_delta), NULL) == BBP_OK
                   ? BBP_OK
                   : BBP_ERR_SCHEMA_MISMATCH;
    }

    case BBP_MSG_TURN_DONE: {
        const bbp_turn_done_t *p = &env->payload.turn_done;
        if ((err = validate_cp_range(p->turn_id, 1U, BBP_TURN_ID_MAX_LEN)) != BBP_OK) {
            return err;
        }
        if (finish_reason_to_str(p->finish_reason) == NULL) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        if (p->has_final_text) {
            if (bbp_utf8_validate(p->final_text, strlen(p->final_text), NULL) != BBP_OK) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
        }
        if (p->has_error) {
            if (validate_cp_range(p->error.code, 1U, BBP_ERROR_CODE_MAX_LEN) != BBP_OK ||
                validate_cp_range(p->error.message, 1U, BBP_ERROR_MSG_MAX_LEN) != BBP_OK) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
        }
        return BBP_OK;
    }

    case BBP_MSG_BOT_SWITCH: {
        const bbp_bot_switch_t *p = &env->payload.bot_switch;
        if (p->direction == BBP_SWITCH_REQUEST) {
            if (!p->has_target_bot_id || !validate_bot_id_pattern(p->target_bot_id)) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
        } else if (p->direction == BBP_SWITCH_RESULT) {
            if (!p->has_ok) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
            if (p->has_active_bot_id && !validate_bot_id_pattern(p->active_bot_id)) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
            if (p->has_previous_bot_id && !validate_bot_id_pattern(p->previous_bot_id)) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
            if (p->has_error && bbp_utf8_validate(p->error, strlen(p->error), NULL) != BBP_OK) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
        } else {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        return BBP_OK;
    }

    case BBP_MSG_UI_CARD: {
        const bbp_ui_card_t *p = &env->payload.ui_card;
        if ((err = validate_cp_range(p->card_id, 1U, BBP_CARD_ID_MAX_LEN)) != BBP_OK) {
            return err;
        }
        if ((err = validate_cp_range(p->title, 1U, 128U)) != BBP_OK) {
            return err;
        }
        if ((err = validate_cp_range(p->body, 1U, 2048U)) != BBP_OK) {
            return err;
        }
        if (urgency_to_str(p->urgency) == NULL) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        if (p->ttl_seconds < 5U || p->ttl_seconds > 3600U) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        if (p->has_actions) {
            if (p->action_count > BBP_UI_CARD_MAX_ACTIONS) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
            for (i = 0U; i < p->action_count; i++) {
                if ((err = validate_cp_range(p->actions[i].action_id, 1U, BBP_ACTION_ID_MAX_LEN)) != BBP_OK) {
                    return err;
                }
                if ((err = validate_utf8_bytes_range(p->actions[i].label, 1U, BBP_LABEL_MAX_UTF8_BYTES)) != BBP_OK) {
                    return err;
                }
            }
        }
        return BBP_OK;
    }

    case BBP_MSG_UI_STATE: {
        const bbp_ui_state_t *p = &env->payload.ui_state;
        if (!p->has_card_id && !p->has_widget_id) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        if (p->has_card_id && (err = validate_cp_range(p->card_id, 1U, BBP_CARD_ID_MAX_LEN)) != BBP_OK) {
            return err;
        }
        if (p->has_widget_id && (err = validate_cp_range(p->widget_id, 1U, BBP_WIDGET_ID_MAX_LEN)) != BBP_OK) {
            return err;
        }
        if (ui_state_to_str(p->state) == NULL) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        if (p->has_selected_action_id &&
            (err = validate_cp_range(p->selected_action_id, 1U, BBP_ACTION_ID_MAX_LEN)) != BBP_OK) {
            return err;
        }
        return BBP_OK;
    }

    case BBP_MSG_APPROVAL_REQUEST: {
        const bbp_approval_request_t *p = &env->payload.approval_request;
        if (!validate_uuid4_pattern(p->approval_id) || !validate_uuid4_pattern(p->interaction_id)) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        if ((err = validate_cp_range(p->nonce_token, BBP_NONCE_MIN_LEN, BBP_NONCE_MAX_LEN)) != BBP_OK) {
            return err;
        }
        if (!validate_bot_id_pattern(p->bot_id)) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        if ((err = validate_cp_range(p->action, 1U, 128U)) != BBP_OK ||
            (err = validate_cp_range(p->title, 1U, 96U)) != BBP_OK ||
            (err = validate_cp_range(p->summary, 1U, 512U)) != BBP_OK) {
            return err;
        }
        if (risk_level_to_str(p->risk_level) == NULL) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        if (p->ttl_seconds < 5U || p->ttl_seconds > 300U) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        if (p->has_options) {
            if (p->option_count < BBP_APPROVAL_MIN_OPTIONS || p->option_count > BBP_APPROVAL_MAX_OPTIONS) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
            for (i = 0U; i < p->option_count; i++) {
                if ((err = validate_utf8_bytes_range(p->options[i], 1U, BBP_OPTION_MAX_UTF8_BYTES)) != BBP_OK) {
                    return err;
                }
                for (j = i + 1U; j < p->option_count; j++) {
                    if (strcmp(p->options[i], p->options[j]) == 0) {
                        return BBP_ERR_SCHEMA_MISMATCH;
                    }
                }
            }
        }
        return BBP_OK;
    }

    case BBP_MSG_APPROVAL_DECISION: {
        const bbp_approval_decision_t_msg *p = &env->payload.approval_decision;
        if (!validate_uuid4_pattern(p->approval_id) || !validate_uuid4_pattern(p->interaction_id)) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        if ((err = validate_cp_range(p->nonce_token, BBP_NONCE_MIN_LEN, BBP_NONCE_MAX_LEN)) != BBP_OK) {
            return err;
        }
        if (decision_to_str(p->decision) == NULL || source_to_str(p->source) == NULL) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        return BBP_OK;
    }

    case BBP_MSG_DEVICE_INVOKE: {
        const bbp_device_invoke_t *p = &env->payload.device_invoke;
        bbp_json_cursor_t cur;
        if ((err = validate_cp_range(p->invoke_id, 1U, BBP_ID_MAX_LEN)) != BBP_OK) {
            return err;
        }
        if (!validate_command_pattern(p->command)) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        if (p->timeout_ms < 1U || p->timeout_ms > 600000U) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        if (bbp_json_cursor_init(&cur, p->params_json, strlen(p->params_json)) != BBP_OK) {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        /* 从信封内部载荷对象的实际深度 depth=2 起算，保证编解码嵌套深度完全对称 */
        cur.depth = 2U;
        bbp_json_skip_ws(&cur);
        if (cur.pos >= cur.len || cur.src[cur.pos] != '{') {
            return BBP_ERR_SCHEMA_MISMATCH;
        }
        if (bbp_json_skip_value(&cur) != BBP_OK || bbp_json_expect_eof(&cur) != BBP_OK) {
            return BBP_ERR_INVALID_JSON;
        }
        return BBP_OK;
    }

    case BBP_MSG_DEVICE_RESULT: {
        const bbp_device_result_t *p = &env->payload.device_result;
        if ((err = validate_cp_range(p->invoke_id, 1U, BBP_ID_MAX_LEN)) != BBP_OK) {
            return err;
        }
        if (p->ok) {
            bbp_json_cursor_t cur;
            if (!p->has_payload) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
            if (bbp_json_cursor_init(&cur, p->payload_json, strlen(p->payload_json)) != BBP_OK) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
            /* 与解码期深度起点对齐 */
            cur.depth = 2U;
            bbp_json_skip_ws(&cur);
            if (cur.pos >= cur.len || cur.src[cur.pos] != '{') {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
            if (bbp_json_skip_value(&cur) != BBP_OK || bbp_json_expect_eof(&cur) != BBP_OK) {
                return BBP_ERR_INVALID_JSON;
            }
        } else {
            if (!p->has_error) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
            if (validate_cp_range(p->error.code, 1U, BBP_ERROR_CODE_MAX_LEN) != BBP_OK ||
                validate_cp_range(p->error.message, 1U, BBP_ERROR_MSG_MAX_LEN) != BBP_OK) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
        }
        return BBP_OK;
    }

    default:
        return BBP_ERR_SCHEMA_MISMATCH;
    }
}

/* ==================== 编码逻辑 ==================== */

static void encode_manifest(bbp_json_writer_t *w, const bbp_device_manifest_t *m) {
    bool comma = false;
    bool sub_comma = false;
    size_t i = 0U;

    bbp_json_write_char(w, '{');
    bbp_json_write_kv_str(w, "node_id", m->node_id, &comma);
    bbp_json_write_kv_str(w, "model_id", m->model_id, &comma);
    bbp_json_write_kv_str(w, "display_name", m->display_name, &comma);
    bbp_json_write_kv_str(w, "firmware_version", m->firmware_version, &comma);
    if (m->has_active_bot_id) {
        bbp_json_write_kv_str(w, "active_bot_id", m->active_bot_id, &comma);
    }

    bbp_json_write_key(w, "audio", &comma);
    bbp_json_write_char(w, '{');
    sub_comma = false;
    bbp_json_write_key(w, "codecs", &sub_comma);
    bbp_json_write_char(w, '[');
    for (i = 0U; i < m->audio.codec_count; i++) {
        if (i > 0U) {
            bbp_json_write_char(w, ',');
        }
        bbp_json_write_escaped_str(w, bbp_audio_codec_to_str(m->audio.codecs[i]));
    }
    bbp_json_write_char(w, ']');

    bbp_json_write_key(w, "sample_rates", &sub_comma);
    bbp_json_write_char(w, '[');
    for (i = 0U; i < m->audio.sample_rate_count; i++) {
        char num[16];
        uint32_t v = m->audio.sample_rates[i];
        size_t idx = sizeof(num);
        if (i > 0U) {
            bbp_json_write_char(w, ',');
        }
        if (v == 0U) {
            bbp_json_write_char(w, '0');
        } else {
            while (v > 0U && idx > 0U) {
                idx -= 1U;
                num[idx] = (char)('0' + (v % 10U));
                v /= 10U;
            }
            bbp_json_write_raw(w, num + idx, sizeof(num) - idx);
        }
    }
    bbp_json_write_char(w, ']');
    bbp_json_write_kv_u64(w, "frame_ms", m->audio.frame_ms, &sub_comma);
    bbp_json_write_char(w, '}');

    if (m->has_screen) {
        bbp_json_write_key(w, "screen", &comma);
        bbp_json_write_char(w, '{');
        sub_comma = false;
        bbp_json_write_kv_bool(w, "has_screen", m->screen.has_screen, &sub_comma);
        if (m->screen.has_shape) {
            bbp_json_write_kv_str(w, "shape", screen_shape_to_str(m->screen.shape), &sub_comma);
        }
        if (m->screen.has_width) {
            bbp_json_write_kv_u64(w, "width", m->screen.width, &sub_comma);
        }
        if (m->screen.has_height) {
            bbp_json_write_kv_u64(w, "height", m->screen.height, &sub_comma);
        }
        if (m->screen.has_touch) {
            bbp_json_write_kv_bool(w, "touch", m->screen.touch, &sub_comma);
        }
        bbp_json_write_char(w, '}');
    }

    bbp_json_write_key(w, "capabilities", &comma);
    bbp_json_write_char(w, '{');
    sub_comma = false;
    bbp_json_write_kv_bool(w, "buttons", m->capabilities.buttons, &sub_comma);
    bbp_json_write_kv_bool(w, "sensors", m->capabilities.sensors, &sub_comma);
    bbp_json_write_kv_bool(w, "camera", m->capabilities.camera, &sub_comma);
    bbp_json_write_kv_bool(w, "offline_queue", m->capabilities.offline_queue, &sub_comma);
    bbp_json_write_char(w, '}');

    if (m->has_guide) {
        bbp_json_write_kv_str(w, "guide", m->guide, &comma);
    }
    bbp_json_write_char(w, '}');
}

static void encode_error_obj(bbp_json_writer_t *w, const bbp_error_info_t *err_info) {
    bool sub = false;
    bbp_json_write_char(w, '{');
    bbp_json_write_kv_str(w, "code", err_info->code, &sub);
    bbp_json_write_kv_str(w, "message", err_info->message, &sub);
    bbp_json_write_char(w, '}');
}

bbp_err_t bbp_envelope_encode(const bbp_envelope_t *env,
                              char *out_buf,
                              size_t out_cap,
                              size_t *out_len) {
    bbp_err_t err = BBP_OK;
    bbp_json_writer_t w;
    bool top_comma = false;
    bool p_comma = false;

    if (env == NULL || out_buf == NULL || out_cap == 0U) {
        return BBP_ERR_INVALID_ARG;
    }

    err = bbp_envelope_validate(env);
    if (err != BBP_OK) {
        return err;
    }

    err = bbp_json_writer_init(&w, out_buf, out_cap);
    if (err != BBP_OK) {
        return err;
    }

    bbp_json_write_char(&w, '{');
    bbp_json_write_kv_str(&w, "version", env->version, &top_comma);
    bbp_json_write_kv_str(&w, "type", bbp_msg_type_to_str(env->type), &top_comma);
    bbp_json_write_kv_str(&w, "id", env->id, &top_comma);
    bbp_json_write_kv_u64(&w, "ts", env->ts, &top_comma);
    bbp_json_write_kv_u64(&w, "seq", env->seq, &top_comma);
    bbp_json_write_key(&w, "payload", &top_comma);

    switch (env->type) {
    case BBP_MSG_DEVICE_MANIFEST:
        encode_manifest(&w, &env->payload.device_manifest);
        break;

    case BBP_MSG_TURN_START: {
        const bbp_turn_start_t *p = &env->payload.turn_start;
        bbp_json_write_char(&w, '{');
        bbp_json_write_kv_str(&w, "turn_id", p->turn_id, &p_comma);
        if (p->has_bot_id) {
            bbp_json_write_kv_str(&w, "bot_id", p->bot_id, &p_comma);
        }
        bbp_json_write_kv_str(&w, "modality", modality_to_str(p->modality), &p_comma);
        if (p->has_codec) {
            bbp_json_write_kv_str(&w, "codec", bbp_audio_codec_to_str(p->codec), &p_comma);
        }
        if (p->has_sample_rate) {
            bbp_json_write_kv_u64(&w, "sample_rate", p->sample_rate, &p_comma);
        }
        if (p->has_offline_queued) {
            bbp_json_write_kv_bool(&w, "offline_queued", p->offline_queued, &p_comma);
        }
        if (p->has_queued_at_ms) {
            bbp_json_write_kv_u64(&w, "queued_at_ms", p->queued_at_ms, &p_comma);
        }
        bbp_json_write_char(&w, '}');
        break;
    }

    case BBP_MSG_TURN_AUDIO: {
        const bbp_turn_audio_t *p = &env->payload.turn_audio;
        bbp_json_write_char(&w, '{');
        bbp_json_write_kv_str(&w, "turn_id", p->turn_id, &p_comma);
        bbp_json_write_kv_u64(&w, "seq", p->seq, &p_comma);
        bbp_json_write_kv_str(&w, "encoding", bbp_audio_codec_to_str(p->encoding), &p_comma);
        if (p->has_data_b64) {
            bbp_json_write_kv_str(&w, "data_b64", p->data_b64, &p_comma);
        }
        bbp_json_write_char(&w, '}');
        break;
    }

    case BBP_MSG_TURN_TEXT: {
        const bbp_turn_text_t *p = &env->payload.turn_text;
        bbp_json_write_char(&w, '{');
        bbp_json_write_kv_str(&w, "turn_id", p->turn_id, &p_comma);
        bbp_json_write_kv_str(&w, "text", p->text, &p_comma);
        bbp_json_write_kv_str(&w, "role", role_to_str(p->role), &p_comma);
        bbp_json_write_char(&w, '}');
        break;
    }

    case BBP_MSG_TURN_END: {
        const bbp_turn_end_t *p = &env->payload.turn_end;
        bbp_json_write_char(&w, '{');
        bbp_json_write_kv_str(&w, "turn_id", p->turn_id, &p_comma);
        bbp_json_write_kv_str(&w, "reason", turn_end_reason_to_str(p->reason), &p_comma);
        bbp_json_write_kv_u64(&w, "total_audio_frames", p->total_audio_frames, &p_comma);
        bbp_json_write_char(&w, '}');
        break;
    }

    case BBP_MSG_TURN_CANCEL: {
        const bbp_turn_cancel_t *p = &env->payload.turn_cancel;
        bbp_json_write_char(&w, '{');
        bbp_json_write_kv_str(&w, "turn_id", p->turn_id, &p_comma);
        bbp_json_write_kv_str(&w, "reason", cancel_reason_to_str(p->reason), &p_comma);
        bbp_json_write_char(&w, '}');
        break;
    }

    case BBP_MSG_TURN_ACK: {
        const bbp_turn_ack_t *p = &env->payload.turn_ack;
        bbp_json_write_char(&w, '{');
        bbp_json_write_kv_str(&w, "turn_id", p->turn_id, &p_comma);
        bbp_json_write_kv_bool(&w, "accepted", p->accepted, &p_comma);
        bbp_json_write_kv_str(&w, "task_id", p->task_id, &p_comma);
        bbp_json_write_kv_str(&w, "state", bbp_terminal_state_to_str(p->state), &p_comma);
        bbp_json_write_kv_str(&w, "bot_id", p->bot_id, &p_comma);
        bbp_json_write_char(&w, '}');
        break;
    }

    case BBP_MSG_TURN_DELTA: {
        const bbp_turn_delta_t *p = &env->payload.turn_delta;
        bbp_json_write_char(&w, '{');
        bbp_json_write_kv_str(&w, "turn_id", p->turn_id, &p_comma);
        bbp_json_write_kv_str(&w, "text_delta", p->text_delta, &p_comma);
        bbp_json_write_kv_bool(&w, "final_chunk", p->final_chunk, &p_comma);
        bbp_json_write_char(&w, '}');
        break;
    }

    case BBP_MSG_TURN_DONE: {
        const bbp_turn_done_t *p = &env->payload.turn_done;
        bbp_json_write_char(&w, '{');
        bbp_json_write_kv_str(&w, "turn_id", p->turn_id, &p_comma);
        if (p->has_final_text) {
            bbp_json_write_kv_str(&w, "final_text", p->final_text, &p_comma);
        }
        bbp_json_write_kv_str(&w, "finish_reason", finish_reason_to_str(p->finish_reason), &p_comma);
        if (p->has_error) {
            bbp_json_write_key(&w, "error", &p_comma);
            encode_error_obj(&w, &p->error);
        }
        bbp_json_write_char(&w, '}');
        break;
    }

    case BBP_MSG_BOT_SWITCH: {
        const bbp_bot_switch_t *p = &env->payload.bot_switch;
        bbp_json_write_char(&w, '{');
        bbp_json_write_kv_str(&w, "direction", switch_dir_to_str(p->direction), &p_comma);
        if (p->direction == BBP_SWITCH_REQUEST) {
            bbp_json_write_kv_str(&w, "target_bot_id", p->target_bot_id, &p_comma);
        } else {
            bbp_json_write_kv_bool(&w, "ok", p->ok, &p_comma);
            if (p->has_active_bot_id) {
                bbp_json_write_kv_str(&w, "active_bot_id", p->active_bot_id, &p_comma);
            }
            if (p->has_previous_bot_id) {
                bbp_json_write_kv_str(&w, "previous_bot_id", p->previous_bot_id, &p_comma);
            }
            if (p->has_error) {
                bbp_json_write_kv_str(&w, "error", p->error, &p_comma);
            }
        }
        bbp_json_write_char(&w, '}');
        break;
    }

    case BBP_MSG_UI_CARD: {
        const bbp_ui_card_t *p = &env->payload.ui_card;
        size_t i = 0U;
        bbp_json_write_char(&w, '{');
        bbp_json_write_kv_str(&w, "card_id", p->card_id, &p_comma);
        bbp_json_write_kv_str(&w, "title", p->title, &p_comma);
        bbp_json_write_kv_str(&w, "body", p->body, &p_comma);
        bbp_json_write_kv_str(&w, "urgency", urgency_to_str(p->urgency), &p_comma);
        bbp_json_write_kv_u64(&w, "ttl_seconds", p->ttl_seconds, &p_comma);
        if (p->has_actions) {
            bbp_json_write_key(&w, "actions", &p_comma);
            bbp_json_write_char(&w, '[');
            for (i = 0U; i < p->action_count; i++) {
                bool a_comma = false;
                if (i > 0U) {
                    bbp_json_write_char(&w, ',');
                }
                bbp_json_write_char(&w, '{');
                bbp_json_write_kv_str(&w, "action_id", p->actions[i].action_id, &a_comma);
                bbp_json_write_kv_str(&w, "label", p->actions[i].label, &a_comma);
                bbp_json_write_char(&w, '}');
            }
            bbp_json_write_char(&w, ']');
        }
        bbp_json_write_char(&w, '}');
        break;
    }

    case BBP_MSG_UI_STATE: {
        const bbp_ui_state_t *p = &env->payload.ui_state;
        bbp_json_write_char(&w, '{');
        if (p->has_card_id) {
            bbp_json_write_kv_str(&w, "card_id", p->card_id, &p_comma);
        }
        if (p->has_widget_id) {
            bbp_json_write_kv_str(&w, "widget_id", p->widget_id, &p_comma);
        }
        bbp_json_write_kv_str(&w, "state", ui_state_to_str(p->state), &p_comma);
        if (p->has_selected_action_id) {
            bbp_json_write_kv_str(&w, "selected_action_id", p->selected_action_id, &p_comma);
        }
        bbp_json_write_char(&w, '}');
        break;
    }

    case BBP_MSG_APPROVAL_REQUEST: {
        const bbp_approval_request_t *p = &env->payload.approval_request;
        size_t i = 0U;
        bbp_json_write_char(&w, '{');
        bbp_json_write_kv_str(&w, "approval_id", p->approval_id, &p_comma);
        bbp_json_write_kv_str(&w, "interaction_id", p->interaction_id, &p_comma);
        bbp_json_write_kv_str(&w, "nonce_token", p->nonce_token, &p_comma);
        bbp_json_write_kv_str(&w, "bot_id", p->bot_id, &p_comma);
        bbp_json_write_kv_str(&w, "action", p->action, &p_comma);
        bbp_json_write_kv_str(&w, "title", p->title, &p_comma);
        bbp_json_write_kv_str(&w, "summary", p->summary, &p_comma);
        bbp_json_write_kv_str(&w, "risk_level", risk_level_to_str(p->risk_level), &p_comma);
        bbp_json_write_kv_u64(&w, "ttl_seconds", p->ttl_seconds, &p_comma);
        bbp_json_write_kv_u64(&w, "expires_at_ms", p->expires_at_ms, &p_comma);
        if (p->has_options) {
            bbp_json_write_key(&w, "options", &p_comma);
            bbp_json_write_char(&w, '[');
            for (i = 0U; i < p->option_count; i++) {
                if (i > 0U) {
                    bbp_json_write_char(&w, ',');
                }
                bbp_json_write_escaped_str(&w, p->options[i]);
            }
            bbp_json_write_char(&w, ']');
        }
        bbp_json_write_char(&w, '}');
        break;
    }

    case BBP_MSG_APPROVAL_DECISION: {
        const bbp_approval_decision_t_msg *p = &env->payload.approval_decision;
        bbp_json_write_char(&w, '{');
        bbp_json_write_kv_str(&w, "approval_id", p->approval_id, &p_comma);
        bbp_json_write_kv_str(&w, "interaction_id", p->interaction_id, &p_comma);
        bbp_json_write_kv_str(&w, "nonce_token", p->nonce_token, &p_comma);
        bbp_json_write_kv_str(&w, "decision", decision_to_str(p->decision), &p_comma);
        bbp_json_write_kv_str(&w, "source", source_to_str(p->source), &p_comma);
        bbp_json_write_kv_u64(&w, "decided_at_ms", p->decided_at_ms, &p_comma);
        bbp_json_write_char(&w, '}');
        break;
    }

    case BBP_MSG_DEVICE_INVOKE: {
        const bbp_device_invoke_t *p = &env->payload.device_invoke;
        bbp_json_write_char(&w, '{');
        bbp_json_write_kv_str(&w, "invoke_id", p->invoke_id, &p_comma);
        bbp_json_write_kv_str(&w, "command", p->command, &p_comma);
        bbp_json_write_kv_compact_raw(&w, "params", p->params_json, &p_comma);
        bbp_json_write_kv_u64(&w, "timeout_ms", p->timeout_ms, &p_comma);
        bbp_json_write_char(&w, '}');
        break;
    }

    case BBP_MSG_DEVICE_RESULT: {
        const bbp_device_result_t *p = &env->payload.device_result;
        bbp_json_write_char(&w, '{');
        bbp_json_write_kv_str(&w, "invoke_id", p->invoke_id, &p_comma);
        bbp_json_write_kv_bool(&w, "ok", p->ok, &p_comma);
        if (p->has_payload) {
            bbp_json_write_kv_compact_raw(&w, "payload", p->payload_json, &p_comma);
        }
        if (p->has_error) {
            bbp_json_write_key(&w, "error", &p_comma);
            encode_error_obj(&w, &p->error);
        }
        bbp_json_write_char(&w, '}');
        break;
    }

    default:
        return BBP_ERR_SCHEMA_MISMATCH;
    }

    bbp_json_write_char(&w, '}');
    if (w.err != BBP_OK) {
        return w.err;
    }
    if (out_len != NULL) {
        *out_len = w.pos;
    }
    return BBP_OK;
}

/* ==================== 解码逻辑 ==================== */

static bbp_err_t read_key(bbp_json_cursor_t *cur, char key_buf[65], bool *out_too_long) {
    size_t len = 0U;
    bbp_err_t err = bbp_json_read_string(cur, key_buf, 65U, &len);
    if (err == BBP_ERR_BUFFER_TOO_SMALL) {
        *out_too_long = true;
        return BBP_OK;
    }
    *out_too_long = false;
    return err;
}

static bbp_err_t read_str_field(bbp_json_cursor_t *cur,
                                char *out,
                                size_t cap,
                                bool utf8_byte_capped) {
    size_t len = 0U;
    bbp_err_t err = bbp_json_read_string_exact(cur, out, cap, &len);
    if (err == BBP_ERR_BUFFER_TOO_SMALL && utf8_byte_capped) {
        return BBP_ERR_UTF8_TOO_LONG;
    }
    return err;
}

static bbp_err_t expect_obj_enter(bbp_json_cursor_t *cur, bool *out_empty) {
    char ch = '\0';
    bbp_err_t err = BBP_OK;

    if (cur->depth >= BBP_JSON_MAX_DEPTH) {
        return BBP_ERR_INVALID_JSON;
    }
    bbp_json_skip_ws(cur);
    if (cur->pos >= cur->len || cur->src[cur->pos] != '{') {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    cur->depth += 1U;
    cur->pos += 1U;
    err = bbp_json_peek_char(cur, &ch);
    if (err != BBP_OK) {
        return err;
    }
    if (ch == '}') {
        cur->pos += 1U;
        cur->depth -= 1U;
        *out_empty = true;
        return BBP_OK;
    }
    *out_empty = false;
    return BBP_OK;
}

static bbp_err_t obj_step_next(bbp_json_cursor_t *cur, bool *out_done) {
    char ch = '\0';
    bbp_err_t err = bbp_json_peek_char(cur, &ch);
    if (err != BBP_OK) {
        return err;
    }
    if (ch == ',') {
        cur->pos += 1U;
        *out_done = false;
        return BBP_OK;
    }
    if (ch == '}') {
        cur->pos += 1U;
        cur->depth -= 1U;
        *out_done = true;
        return BBP_OK;
    }
    return BBP_ERR_INVALID_JSON;
}

static bbp_err_t expect_arr_enter(bbp_json_cursor_t *cur, bool *out_empty) {
    char ch = '\0';
    bbp_err_t err = BBP_OK;

    if (cur->depth >= BBP_JSON_MAX_DEPTH) {
        return BBP_ERR_INVALID_JSON;
    }
    bbp_json_skip_ws(cur);
    if (cur->pos >= cur->len || cur->src[cur->pos] != '[') {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    cur->depth += 1U;
    cur->pos += 1U;
    err = bbp_json_peek_char(cur, &ch);
    if (err != BBP_OK) {
        return err;
    }
    if (ch == ']') {
        cur->pos += 1U;
        cur->depth -= 1U;
        *out_empty = true;
        return BBP_OK;
    }
    *out_empty = false;
    return BBP_OK;
}

static bbp_err_t arr_step_next(bbp_json_cursor_t *cur, bool *out_done) {
    char ch = '\0';
    bbp_err_t err = bbp_json_peek_char(cur, &ch);
    if (err != BBP_OK) {
        return err;
    }
    if (ch == ',') {
        cur->pos += 1U;
        *out_done = false;
        return BBP_OK;
    }
    if (ch == ']') {
        cur->pos += 1U;
        cur->depth -= 1U;
        *out_done = true;
        return BBP_OK;
    }
    return BBP_ERR_INVALID_JSON;
}

static bbp_err_t decode_error_obj(bbp_json_cursor_t *cur, bbp_error_info_t *out_err) {
    bool empty = false;
    uint32_t req_mask = 0U;
    bbp_err_t err = expect_obj_enter(cur, &empty);
    if (err != BBP_OK) {
        return err;
    }
    if (empty) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (;;) {
        char key[65];
        bool too_long = false;
        bool done = false;

        if ((err = read_key(cur, key, &too_long)) != BBP_OK) {
            return err;
        }
        if ((err = bbp_json_expect_char(cur, ':')) != BBP_OK) {
            return err;
        }
        if (!too_long && strcmp(key, "code") == 0) {
            if ((req_mask & 1U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, out_err->code, sizeof(out_err->code), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 1U;
        } else if (!too_long && strcmp(key, "message") == 0) {
            if ((req_mask & 2U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, out_err->message, sizeof(out_err->message), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 2U;
        } else {
            if ((err = bbp_json_skip_value(cur)) != BBP_OK) {
                return err;
            }
        }
        if ((err = obj_step_next(cur, &done)) != BBP_OK) {
            return err;
        }
        if (done) {
            break;
        }
    }
    return (req_mask == 3U) ? BBP_OK : BBP_ERR_SCHEMA_MISMATCH;
}

static bbp_err_t decode_manifest_audio(bbp_json_cursor_t *cur, bbp_manifest_audio_t *audio) {
    bool empty = false;
    uint32_t req_mask = 0U;
    bbp_err_t err = expect_obj_enter(cur, &empty);
    if (err != BBP_OK) {
        return err;
    }
    if (empty) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (;;) {
        char key[65];
        bool too_long = false;
        bool done = false;

        if ((err = read_key(cur, key, &too_long)) != BBP_OK) {
            return err;
        }
        if ((err = bbp_json_expect_char(cur, ':')) != BBP_OK) {
            return err;
        }
        if (!too_long && strcmp(key, "codecs") == 0) {
            bool arr_empty = false;
            if ((req_mask & 1U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            audio->codec_count = 0U;
            if ((err = expect_arr_enter(cur, &arr_empty)) != BBP_OK) {
                return err;
            }
            if (arr_empty) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
            for (;;) {
                char cstr[16];
                size_t clen = 0U;
                bbp_audio_codec_t codec = BBP_CODEC_OPUS;
                bool arr_done = false;
                if ((err = bbp_json_read_string_exact(cur, cstr, sizeof(cstr), &clen)) != BBP_OK) {
                    return (err == BBP_ERR_BUFFER_TOO_SMALL) ? BBP_ERR_SCHEMA_MISMATCH : err;
                }
                if ((err = bbp_audio_codec_from_str(cstr, clen, &codec)) != BBP_OK) {
                    return err;
                }
                if (audio->codec_count >= 3U) {
                    return BBP_ERR_SCHEMA_MISMATCH;
                }
                audio->codecs[audio->codec_count++] = codec;
                if ((err = arr_step_next(cur, &arr_done)) != BBP_OK) {
                    return err;
                }
                if (arr_done) {
                    break;
                }
            }
            req_mask |= 1U;
        } else if (!too_long && strcmp(key, "sample_rates") == 0) {
            bool arr_empty = false;
            if ((req_mask & 2U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            audio->sample_rate_count = 0U;
            if ((err = expect_arr_enter(cur, &arr_empty)) != BBP_OK) {
                return err;
            }
            if (arr_empty) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
            for (;;) {
                uint64_t sr = 0U;
                bool arr_done = false;
                if ((err = bbp_json_read_u64(cur, &sr)) != BBP_OK) {
                    return err;
                }
                if (!is_valid_sample_rate(sr) || audio->sample_rate_count >= 4U) {
                    return BBP_ERR_SCHEMA_MISMATCH;
                }
                audio->sample_rates[audio->sample_rate_count++] = (uint32_t)sr;
                if ((err = arr_step_next(cur, &arr_done)) != BBP_OK) {
                    return err;
                }
                if (arr_done) {
                    break;
                }
            }
            req_mask |= 2U;
        } else if (!too_long && strcmp(key, "frame_ms") == 0) {
            uint64_t fms = 0U;
            if ((req_mask & 4U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_u64(cur, &fms)) != BBP_OK) {
                return err;
            }
            if (!is_valid_frame_ms(fms)) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
            audio->frame_ms = (uint8_t)fms;
            req_mask |= 4U;
        } else {
            if ((err = bbp_json_skip_value(cur)) != BBP_OK) {
                return err;
            }
        }
        if ((err = obj_step_next(cur, &done)) != BBP_OK) {
            return err;
        }
        if (done) {
            break;
        }
    }
    return (req_mask == 7U) ? BBP_OK : BBP_ERR_SCHEMA_MISMATCH;
}

static bbp_err_t decode_manifest_screen(bbp_json_cursor_t *cur, bbp_manifest_screen_t *scr) {
    bool empty = false;
    uint32_t req_mask = 0U;
    bbp_err_t err = expect_obj_enter(cur, &empty);
    if (err != BBP_OK) {
        return err;
    }
    if (empty) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (;;) {
        char key[65];
        bool too_long = false;
        bool done = false;

        if ((err = read_key(cur, key, &too_long)) != BBP_OK) {
            return err;
        }
        if ((err = bbp_json_expect_char(cur, ':')) != BBP_OK) {
            return err;
        }
        if (!too_long && strcmp(key, "has_screen") == 0) {
            if ((req_mask & 1U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_bool(cur, &scr->has_screen)) != BBP_OK) {
                return err;
            }
            req_mask |= 1U;
        } else if (!too_long && strcmp(key, "shape") == 0) {
            char sbuf[16];
            size_t slen = 0U;
            if (scr->has_shape) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_string_exact(cur, sbuf, sizeof(sbuf), &slen)) != BBP_OK) {
                return (err == BBP_ERR_BUFFER_TOO_SMALL) ? BBP_ERR_SCHEMA_MISMATCH : err;
            }
            if ((err = screen_shape_from_str(sbuf, slen, &scr->shape)) != BBP_OK) {
                return err;
            }
            scr->has_shape = true;
        } else if (!too_long && strcmp(key, "width") == 0) {
            uint64_t v = 0U;
            if (scr->has_width) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_u64(cur, &v)) != BBP_OK) {
                return err;
            }
            if (v > UINT32_MAX) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
            scr->width = (uint32_t)v;
            scr->has_width = true;
        } else if (!too_long && strcmp(key, "height") == 0) {
            uint64_t v = 0U;
            if (scr->has_height) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_u64(cur, &v)) != BBP_OK) {
                return err;
            }
            if (v > UINT32_MAX) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
            scr->height = (uint32_t)v;
            scr->has_height = true;
        } else if (!too_long && strcmp(key, "touch") == 0) {
            if (scr->has_touch) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_bool(cur, &scr->touch)) != BBP_OK) {
                return err;
            }
            scr->has_touch = true;
        } else {
            if ((err = bbp_json_skip_value(cur)) != BBP_OK) {
                return err;
            }
        }
        if ((err = obj_step_next(cur, &done)) != BBP_OK) {
            return err;
        }
        if (done) {
            break;
        }
    }
    return (req_mask == 1U) ? BBP_OK : BBP_ERR_SCHEMA_MISMATCH;
}

static bbp_err_t decode_manifest_caps(bbp_json_cursor_t *cur, bbp_manifest_caps_t *caps) {
    bool empty = false;
    uint32_t req_mask = 0U;
    bbp_err_t err = expect_obj_enter(cur, &empty);
    if (err != BBP_OK) {
        return err;
    }
    if (empty) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (;;) {
        char key[65];
        bool too_long = false;
        bool done = false;

        if ((err = read_key(cur, key, &too_long)) != BBP_OK) {
            return err;
        }
        if ((err = bbp_json_expect_char(cur, ':')) != BBP_OK) {
            return err;
        }
        if (!too_long && strcmp(key, "buttons") == 0) {
            if ((req_mask & 1U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_bool(cur, &caps->buttons)) != BBP_OK) {
                return err;
            }
            req_mask |= 1U;
        } else if (!too_long && strcmp(key, "sensors") == 0) {
            if ((req_mask & 2U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_bool(cur, &caps->sensors)) != BBP_OK) {
                return err;
            }
            req_mask |= 2U;
        } else if (!too_long && strcmp(key, "camera") == 0) {
            if ((req_mask & 4U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_bool(cur, &caps->camera)) != BBP_OK) {
                return err;
            }
            req_mask |= 4U;
        } else if (!too_long && strcmp(key, "offline_queue") == 0) {
            if ((req_mask & 8U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_bool(cur, &caps->offline_queue)) != BBP_OK) {
                return err;
            }
            req_mask |= 8U;
        } else {
            if ((err = bbp_json_skip_value(cur)) != BBP_OK) {
                return err;
            }
        }
        if ((err = obj_step_next(cur, &done)) != BBP_OK) {
            return err;
        }
        if (done) {
            break;
        }
    }
    return (req_mask == 15U) ? BBP_OK : BBP_ERR_SCHEMA_MISMATCH;
}

static bbp_err_t decode_device_manifest(bbp_json_cursor_t *cur, bbp_device_manifest_t *m) {
    bool empty = false;
    uint32_t req_mask = 0U;
    bbp_err_t err = expect_obj_enter(cur, &empty);
    if (err != BBP_OK) {
        return err;
    }
    if (empty) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (;;) {
        char key[65];
        bool too_long = false;
        bool done = false;

        if ((err = read_key(cur, key, &too_long)) != BBP_OK) {
            return err;
        }
        if ((err = bbp_json_expect_char(cur, ':')) != BBP_OK) {
            return err;
        }
        if (!too_long && strcmp(key, "node_id") == 0) {
            if ((req_mask & 1U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, m->node_id, sizeof(m->node_id), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 1U;
        } else if (!too_long && strcmp(key, "model_id") == 0) {
            if ((req_mask & 2U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, m->model_id, sizeof(m->model_id), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 2U;
        } else if (!too_long && strcmp(key, "display_name") == 0) {
            if ((req_mask & 4U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, m->display_name, sizeof(m->display_name), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 4U;
        } else if (!too_long && strcmp(key, "firmware_version") == 0) {
            if ((req_mask & 8U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, m->firmware_version, sizeof(m->firmware_version), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 8U;
        } else if (!too_long && strcmp(key, "active_bot_id") == 0) {
            if (m->has_active_bot_id) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, m->active_bot_id, sizeof(m->active_bot_id), false)) != BBP_OK) {
                return err;
            }
            m->has_active_bot_id = true;
        } else if (!too_long && strcmp(key, "audio") == 0) {
            if ((req_mask & 16U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = decode_manifest_audio(cur, &m->audio)) != BBP_OK) {
                return err;
            }
            req_mask |= 16U;
        } else if (!too_long && strcmp(key, "screen") == 0) {
            if (m->has_screen) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = decode_manifest_screen(cur, &m->screen)) != BBP_OK) {
                return err;
            }
            m->has_screen = true;
        } else if (!too_long && strcmp(key, "capabilities") == 0) {
            if ((req_mask & 32U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = decode_manifest_caps(cur, &m->capabilities)) != BBP_OK) {
                return err;
            }
            req_mask |= 32U;
        } else if (!too_long && strcmp(key, "guide") == 0) {
            if (m->has_guide) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, m->guide, sizeof(m->guide), true)) != BBP_OK) {
                return err;
            }
            m->has_guide = true;
        } else {
            if ((err = bbp_json_skip_value(cur)) != BBP_OK) {
                return err;
            }
        }
        if ((err = obj_step_next(cur, &done)) != BBP_OK) {
            return err;
        }
        if (done) {
            break;
        }
    }
    return (req_mask == 63U) ? BBP_OK : BBP_ERR_SCHEMA_MISMATCH;
}

static bbp_err_t decode_turn_start(bbp_json_cursor_t *cur, bbp_turn_start_t *p) {
    bool empty = false;
    uint32_t req_mask = 0U;
    bbp_err_t err = expect_obj_enter(cur, &empty);
    if (err != BBP_OK) {
        return err;
    }
    if (empty) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (;;) {
        char key[65];
        bool too_long = false;
        bool done = false;

        if ((err = read_key(cur, key, &too_long)) != BBP_OK) {
            return err;
        }
        if ((err = bbp_json_expect_char(cur, ':')) != BBP_OK) {
            return err;
        }
        if (!too_long && strcmp(key, "turn_id") == 0) {
            if ((req_mask & 1U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->turn_id, sizeof(p->turn_id), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 1U;
        } else if (!too_long && strcmp(key, "bot_id") == 0) {
            if (p->has_bot_id) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->bot_id, sizeof(p->bot_id), false)) != BBP_OK) {
                return err;
            }
            p->has_bot_id = true;
        } else if (!too_long && strcmp(key, "modality") == 0) {
            char mbuf[16];
            size_t mlen = 0U;
            if ((req_mask & 2U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_string_exact(cur, mbuf, sizeof(mbuf), &mlen)) != BBP_OK) {
                return (err == BBP_ERR_BUFFER_TOO_SMALL) ? BBP_ERR_SCHEMA_MISMATCH : err;
            }
            if ((err = modality_from_str(mbuf, mlen, &p->modality)) != BBP_OK) {
                return err;
            }
            req_mask |= 2U;
        } else if (!too_long && strcmp(key, "codec") == 0) {
            char cbuf[16];
            size_t clen = 0U;
            if (p->has_codec) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_string_exact(cur, cbuf, sizeof(cbuf), &clen)) != BBP_OK) {
                return (err == BBP_ERR_BUFFER_TOO_SMALL) ? BBP_ERR_SCHEMA_MISMATCH : err;
            }
            if ((err = bbp_audio_codec_from_str(cbuf, clen, &p->codec)) != BBP_OK) {
                return err;
            }
            p->has_codec = true;
        } else if (!too_long && strcmp(key, "sample_rate") == 0) {
            uint64_t sr = 0U;
            if (p->has_sample_rate) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_u64(cur, &sr)) != BBP_OK) {
                return err;
            }
            if (!is_valid_sample_rate(sr)) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
            p->sample_rate = (uint32_t)sr;
            p->has_sample_rate = true;
        } else if (!too_long && strcmp(key, "offline_queued") == 0) {
            if (p->has_offline_queued) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_bool(cur, &p->offline_queued)) != BBP_OK) {
                return err;
            }
            p->has_offline_queued = true;
        } else if (!too_long && strcmp(key, "queued_at_ms") == 0) {
            if (p->has_queued_at_ms) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_u64(cur, &p->queued_at_ms)) != BBP_OK) {
                return err;
            }
            p->has_queued_at_ms = true;
        } else {
            if ((err = bbp_json_skip_value(cur)) != BBP_OK) {
                return err;
            }
        }
        if ((err = obj_step_next(cur, &done)) != BBP_OK) {
            return err;
        }
        if (done) {
            break;
        }
    }
    return (req_mask == 3U) ? BBP_OK : BBP_ERR_SCHEMA_MISMATCH;
}

static bbp_err_t decode_turn_audio(bbp_json_cursor_t *cur, bbp_turn_audio_t *p) {
    bool empty = false;
    uint32_t req_mask = 0U;
    bbp_err_t err = expect_obj_enter(cur, &empty);
    if (err != BBP_OK) {
        return err;
    }
    if (empty) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (;;) {
        char key[65];
        bool too_long = false;
        bool done = false;

        if ((err = read_key(cur, key, &too_long)) != BBP_OK) {
            return err;
        }
        if ((err = bbp_json_expect_char(cur, ':')) != BBP_OK) {
            return err;
        }
        if (!too_long && strcmp(key, "turn_id") == 0) {
            if ((req_mask & 1U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->turn_id, sizeof(p->turn_id), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 1U;
        } else if (!too_long && strcmp(key, "seq") == 0) {
            if ((req_mask & 2U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_u64(cur, &p->seq)) != BBP_OK) {
                return err;
            }
            req_mask |= 2U;
        } else if (!too_long && strcmp(key, "encoding") == 0) {
            char cbuf[16];
            size_t clen = 0U;
            if ((req_mask & 4U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_string_exact(cur, cbuf, sizeof(cbuf), &clen)) != BBP_OK) {
                return (err == BBP_ERR_BUFFER_TOO_SMALL) ? BBP_ERR_SCHEMA_MISMATCH : err;
            }
            if ((err = bbp_audio_codec_from_str(cbuf, clen, &p->encoding)) != BBP_OK) {
                return err;
            }
            req_mask |= 4U;
        } else if (!too_long && strcmp(key, "data_b64") == 0) {
            if (p->has_data_b64) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->data_b64, sizeof(p->data_b64), false)) != BBP_OK) {
                return err;
            }
            p->has_data_b64 = true;
        } else {
            if ((err = bbp_json_skip_value(cur)) != BBP_OK) {
                return err;
            }
        }
        if ((err = obj_step_next(cur, &done)) != BBP_OK) {
            return err;
        }
        if (done) {
            break;
        }
    }
    return (req_mask == 7U) ? BBP_OK : BBP_ERR_SCHEMA_MISMATCH;
}

static bbp_err_t decode_turn_text(bbp_json_cursor_t *cur, bbp_turn_text_t *p) {
    bool empty = false;
    uint32_t req_mask = 0U;
    bbp_err_t err = expect_obj_enter(cur, &empty);
    if (err != BBP_OK) {
        return err;
    }
    if (empty) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (;;) {
        char key[65];
        bool too_long = false;
        bool done = false;

        if ((err = read_key(cur, key, &too_long)) != BBP_OK) {
            return err;
        }
        if ((err = bbp_json_expect_char(cur, ':')) != BBP_OK) {
            return err;
        }
        if (!too_long && strcmp(key, "turn_id") == 0) {
            if ((req_mask & 1U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->turn_id, sizeof(p->turn_id), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 1U;
        } else if (!too_long && strcmp(key, "text") == 0) {
            if ((req_mask & 2U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->text, sizeof(p->text), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 2U;
        } else if (!too_long && strcmp(key, "role") == 0) {
            char rbuf[16];
            size_t rlen = 0U;
            if ((req_mask & 4U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_string_exact(cur, rbuf, sizeof(rbuf), &rlen)) != BBP_OK) {
                return (err == BBP_ERR_BUFFER_TOO_SMALL) ? BBP_ERR_SCHEMA_MISMATCH : err;
            }
            if ((err = role_from_str(rbuf, rlen, &p->role)) != BBP_OK) {
                return err;
            }
            req_mask |= 4U;
        } else {
            if ((err = bbp_json_skip_value(cur)) != BBP_OK) {
                return err;
            }
        }
        if ((err = obj_step_next(cur, &done)) != BBP_OK) {
            return err;
        }
        if (done) {
            break;
        }
    }
    return (req_mask == 7U) ? BBP_OK : BBP_ERR_SCHEMA_MISMATCH;
}

static bbp_err_t decode_turn_end(bbp_json_cursor_t *cur, bbp_turn_end_t *p) {
    bool empty = false;
    uint32_t req_mask = 0U;
    bbp_err_t err = expect_obj_enter(cur, &empty);
    if (err != BBP_OK) {
        return err;
    }
    if (empty) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (;;) {
        char key[65];
        bool too_long = false;
        bool done = false;

        if ((err = read_key(cur, key, &too_long)) != BBP_OK) {
            return err;
        }
        if ((err = bbp_json_expect_char(cur, ':')) != BBP_OK) {
            return err;
        }
        if (!too_long && strcmp(key, "turn_id") == 0) {
            if ((req_mask & 1U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->turn_id, sizeof(p->turn_id), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 1U;
        } else if (!too_long && strcmp(key, "reason") == 0) {
            char rbuf[32];
            size_t rlen = 0U;
            if ((req_mask & 2U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_string_exact(cur, rbuf, sizeof(rbuf), &rlen)) != BBP_OK) {
                return (err == BBP_ERR_BUFFER_TOO_SMALL) ? BBP_ERR_SCHEMA_MISMATCH : err;
            }
            if ((err = turn_end_reason_from_str(rbuf, rlen, &p->reason)) != BBP_OK) {
                return err;
            }
            req_mask |= 2U;
        } else if (!too_long && strcmp(key, "total_audio_frames") == 0) {
            if ((req_mask & 4U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_u64(cur, &p->total_audio_frames)) != BBP_OK) {
                return err;
            }
            req_mask |= 4U;
        } else {
            if ((err = bbp_json_skip_value(cur)) != BBP_OK) {
                return err;
            }
        }
        if ((err = obj_step_next(cur, &done)) != BBP_OK) {
            return err;
        }
        if (done) {
            break;
        }
    }
    return (req_mask == 7U) ? BBP_OK : BBP_ERR_SCHEMA_MISMATCH;
}

static bbp_err_t decode_turn_cancel(bbp_json_cursor_t *cur, bbp_turn_cancel_t *p) {
    bool empty = false;
    uint32_t req_mask = 0U;
    bbp_err_t err = expect_obj_enter(cur, &empty);
    if (err != BBP_OK) {
        return err;
    }
    if (empty) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (;;) {
        char key[65];
        bool too_long = false;
        bool done = false;

        if ((err = read_key(cur, key, &too_long)) != BBP_OK) {
            return err;
        }
        if ((err = bbp_json_expect_char(cur, ':')) != BBP_OK) {
            return err;
        }
        if (!too_long && strcmp(key, "turn_id") == 0) {
            if ((req_mask & 1U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->turn_id, sizeof(p->turn_id), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 1U;
        } else if (!too_long && strcmp(key, "reason") == 0) {
            char rbuf[32];
            size_t rlen = 0U;
            if ((req_mask & 2U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_string_exact(cur, rbuf, sizeof(rbuf), &rlen)) != BBP_OK) {
                return (err == BBP_ERR_BUFFER_TOO_SMALL) ? BBP_ERR_SCHEMA_MISMATCH : err;
            }
            if ((err = cancel_reason_from_str(rbuf, rlen, &p->reason)) != BBP_OK) {
                return err;
            }
            req_mask |= 2U;
        } else {
            if ((err = bbp_json_skip_value(cur)) != BBP_OK) {
                return err;
            }
        }
        if ((err = obj_step_next(cur, &done)) != BBP_OK) {
            return err;
        }
        if (done) {
            break;
        }
    }
    return (req_mask == 3U) ? BBP_OK : BBP_ERR_SCHEMA_MISMATCH;
}

static bbp_err_t decode_turn_ack(bbp_json_cursor_t *cur, bbp_turn_ack_t *p) {
    bool empty = false;
    uint32_t req_mask = 0U;
    bbp_err_t err = expect_obj_enter(cur, &empty);
    if (err != BBP_OK) {
        return err;
    }
    if (empty) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (;;) {
        char key[65];
        bool too_long = false;
        bool done = false;

        if ((err = read_key(cur, key, &too_long)) != BBP_OK) {
            return err;
        }
        if ((err = bbp_json_expect_char(cur, ':')) != BBP_OK) {
            return err;
        }
        if (!too_long && strcmp(key, "turn_id") == 0) {
            if ((req_mask & 1U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->turn_id, sizeof(p->turn_id), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 1U;
        } else if (!too_long && strcmp(key, "accepted") == 0) {
            if ((req_mask & 2U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_bool(cur, &p->accepted)) != BBP_OK) {
                return err;
            }
            req_mask |= 2U;
        } else if (!too_long && strcmp(key, "task_id") == 0) {
            if ((req_mask & 4U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->task_id, sizeof(p->task_id), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 4U;
        } else if (!too_long && strcmp(key, "state") == 0) {
            char sbuf[32];
            size_t slen = 0U;
            if ((req_mask & 8U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_string_exact(cur, sbuf, sizeof(sbuf), &slen)) != BBP_OK) {
                return (err == BBP_ERR_BUFFER_TOO_SMALL) ? BBP_ERR_SCHEMA_MISMATCH : err;
            }
            if ((err = bbp_terminal_state_from_str(sbuf, slen, &p->state)) != BBP_OK) {
                return err;
            }
            req_mask |= 8U;
        } else if (!too_long && strcmp(key, "bot_id") == 0) {
            if ((req_mask & 16U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->bot_id, sizeof(p->bot_id), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 16U;
        } else {
            if ((err = bbp_json_skip_value(cur)) != BBP_OK) {
                return err;
            }
        }
        if ((err = obj_step_next(cur, &done)) != BBP_OK) {
            return err;
        }
        if (done) {
            break;
        }
    }
    return (req_mask == 31U) ? BBP_OK : BBP_ERR_SCHEMA_MISMATCH;
}

static bbp_err_t decode_turn_delta(bbp_json_cursor_t *cur, bbp_turn_delta_t *p) {
    bool empty = false;
    uint32_t req_mask = 0U;
    bbp_err_t err = expect_obj_enter(cur, &empty);
    if (err != BBP_OK) {
        return err;
    }
    if (empty) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (;;) {
        char key[65];
        bool too_long = false;
        bool done = false;

        if ((err = read_key(cur, key, &too_long)) != BBP_OK) {
            return err;
        }
        if ((err = bbp_json_expect_char(cur, ':')) != BBP_OK) {
            return err;
        }
        if (!too_long && strcmp(key, "turn_id") == 0) {
            if ((req_mask & 1U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->turn_id, sizeof(p->turn_id), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 1U;
        } else if (!too_long && strcmp(key, "text_delta") == 0) {
            if ((req_mask & 2U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->text_delta, sizeof(p->text_delta), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 2U;
        } else if (!too_long && strcmp(key, "final_chunk") == 0) {
            if ((req_mask & 4U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_bool(cur, &p->final_chunk)) != BBP_OK) {
                return err;
            }
            req_mask |= 4U;
        } else {
            if ((err = bbp_json_skip_value(cur)) != BBP_OK) {
                return err;
            }
        }
        if ((err = obj_step_next(cur, &done)) != BBP_OK) {
            return err;
        }
        if (done) {
            break;
        }
    }
    return (req_mask == 7U) ? BBP_OK : BBP_ERR_SCHEMA_MISMATCH;
}

static bbp_err_t decode_turn_done(bbp_json_cursor_t *cur, bbp_turn_done_t *p) {
    bool empty = false;
    uint32_t req_mask = 0U;
    bbp_err_t err = expect_obj_enter(cur, &empty);
    if (err != BBP_OK) {
        return err;
    }
    if (empty) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (;;) {
        char key[65];
        bool too_long = false;
        bool done = false;

        if ((err = read_key(cur, key, &too_long)) != BBP_OK) {
            return err;
        }
        if ((err = bbp_json_expect_char(cur, ':')) != BBP_OK) {
            return err;
        }
        if (!too_long && strcmp(key, "turn_id") == 0) {
            if ((req_mask & 1U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->turn_id, sizeof(p->turn_id), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 1U;
        } else if (!too_long && strcmp(key, "final_text") == 0) {
            if (p->has_final_text) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->final_text, sizeof(p->final_text), false)) != BBP_OK) {
                return err;
            }
            p->has_final_text = true;
        } else if (!too_long && strcmp(key, "finish_reason") == 0) {
            char rbuf[24];
            size_t rlen = 0U;
            if ((req_mask & 2U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_string_exact(cur, rbuf, sizeof(rbuf), &rlen)) != BBP_OK) {
                return (err == BBP_ERR_BUFFER_TOO_SMALL) ? BBP_ERR_SCHEMA_MISMATCH : err;
            }
            if ((err = finish_reason_from_str(rbuf, rlen, &p->finish_reason)) != BBP_OK) {
                return err;
            }
            req_mask |= 2U;
        } else if (!too_long && strcmp(key, "error") == 0) {
            if (p->has_error) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = decode_error_obj(cur, &p->error)) != BBP_OK) {
                return err;
            }
            p->has_error = true;
        } else {
            if ((err = bbp_json_skip_value(cur)) != BBP_OK) {
                return err;
            }
        }
        if ((err = obj_step_next(cur, &done)) != BBP_OK) {
            return err;
        }
        if (done) {
            break;
        }
    }
    return (req_mask == 3U) ? BBP_OK : BBP_ERR_SCHEMA_MISMATCH;
}

static bbp_err_t decode_bot_switch(bbp_json_cursor_t *cur, bbp_bot_switch_t *p) {
    bool empty = false;
    uint32_t req_mask = 0U;
    bbp_err_t err = expect_obj_enter(cur, &empty);
    if (err != BBP_OK) {
        return err;
    }
    if (empty) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (;;) {
        char key[65];
        bool too_long = false;
        bool done = false;

        if ((err = read_key(cur, key, &too_long)) != BBP_OK) {
            return err;
        }
        if ((err = bbp_json_expect_char(cur, ':')) != BBP_OK) {
            return err;
        }
        if (!too_long && strcmp(key, "direction") == 0) {
            char dbuf[16];
            size_t dlen = 0U;
            if ((req_mask & 1U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_string_exact(cur, dbuf, sizeof(dbuf), &dlen)) != BBP_OK) {
                return (err == BBP_ERR_BUFFER_TOO_SMALL) ? BBP_ERR_SCHEMA_MISMATCH : err;
            }
            if ((err = switch_dir_from_str(dbuf, dlen, &p->direction)) != BBP_OK) {
                return err;
            }
            req_mask |= 1U;
        } else if (!too_long && strcmp(key, "target_bot_id") == 0) {
            if (p->has_target_bot_id) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->target_bot_id, sizeof(p->target_bot_id), false)) != BBP_OK) {
                return err;
            }
            p->has_target_bot_id = true;
        } else if (!too_long && strcmp(key, "ok") == 0) {
            if (p->has_ok) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_bool(cur, &p->ok)) != BBP_OK) {
                return err;
            }
            p->has_ok = true;
        } else if (!too_long && strcmp(key, "active_bot_id") == 0) {
            if (p->has_active_bot_id) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->active_bot_id, sizeof(p->active_bot_id), false)) != BBP_OK) {
                return err;
            }
            p->has_active_bot_id = true;
        } else if (!too_long && strcmp(key, "previous_bot_id") == 0) {
            if (p->has_previous_bot_id) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->previous_bot_id, sizeof(p->previous_bot_id), false)) != BBP_OK) {
                return err;
            }
            p->has_previous_bot_id = true;
        } else if (!too_long && strcmp(key, "error") == 0) {
            if (p->has_error) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->error, sizeof(p->error), false)) != BBP_OK) {
                return err;
            }
            p->has_error = true;
        } else {
            if ((err = bbp_json_skip_value(cur)) != BBP_OK) {
                return err;
            }
        }
        if ((err = obj_step_next(cur, &done)) != BBP_OK) {
            return err;
        }
        if (done) {
            break;
        }
    }
    return (req_mask == 1U) ? BBP_OK : BBP_ERR_SCHEMA_MISMATCH;
}

static bbp_err_t decode_ui_action(bbp_json_cursor_t *cur, bbp_ui_action_t *act) {
    bool empty = false;
    uint32_t req_mask = 0U;
    bbp_err_t err = expect_obj_enter(cur, &empty);
    if (err != BBP_OK) {
        return err;
    }
    if (empty) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (;;) {
        char key[65];
        bool too_long = false;
        bool done = false;

        if ((err = read_key(cur, key, &too_long)) != BBP_OK) {
            return err;
        }
        if ((err = bbp_json_expect_char(cur, ':')) != BBP_OK) {
            return err;
        }
        if (!too_long && strcmp(key, "action_id") == 0) {
            if ((req_mask & 1U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, act->action_id, sizeof(act->action_id), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 1U;
        } else if (!too_long && strcmp(key, "label") == 0) {
            if ((req_mask & 2U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, act->label, sizeof(act->label), true)) != BBP_OK) {
                return err;
            }
            req_mask |= 2U;
        } else {
            if ((err = bbp_json_skip_value(cur)) != BBP_OK) {
                return err;
            }
        }
        if ((err = obj_step_next(cur, &done)) != BBP_OK) {
            return err;
        }
        if (done) {
            break;
        }
    }
    return (req_mask == 3U) ? BBP_OK : BBP_ERR_SCHEMA_MISMATCH;
}

static bbp_err_t decode_ui_card(bbp_json_cursor_t *cur, bbp_ui_card_t *p) {
    bool empty = false;
    uint32_t req_mask = 0U;
    bbp_err_t err = expect_obj_enter(cur, &empty);
    if (err != BBP_OK) {
        return err;
    }
    if (empty) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (;;) {
        char key[65];
        bool too_long = false;
        bool done = false;

        if ((err = read_key(cur, key, &too_long)) != BBP_OK) {
            return err;
        }
        if ((err = bbp_json_expect_char(cur, ':')) != BBP_OK) {
            return err;
        }
        if (!too_long && strcmp(key, "card_id") == 0) {
            if ((req_mask & 1U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->card_id, sizeof(p->card_id), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 1U;
        } else if (!too_long && strcmp(key, "title") == 0) {
            if ((req_mask & 2U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->title, sizeof(p->title), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 2U;
        } else if (!too_long && strcmp(key, "body") == 0) {
            if ((req_mask & 4U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->body, sizeof(p->body), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 4U;
        } else if (!too_long && strcmp(key, "urgency") == 0) {
            char ubuf[16];
            size_t ulen = 0U;
            if ((req_mask & 8U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_string_exact(cur, ubuf, sizeof(ubuf), &ulen)) != BBP_OK) {
                return (err == BBP_ERR_BUFFER_TOO_SMALL) ? BBP_ERR_SCHEMA_MISMATCH : err;
            }
            if ((err = urgency_from_str(ubuf, ulen, &p->urgency)) != BBP_OK) {
                return err;
            }
            req_mask |= 8U;
        } else if (!too_long && strcmp(key, "ttl_seconds") == 0) {
            uint64_t ttl = 0U;
            if ((req_mask & 16U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_u64(cur, &ttl)) != BBP_OK) {
                return err;
            }
            if (ttl > UINT32_MAX) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
            p->ttl_seconds = (uint32_t)ttl;
            req_mask |= 16U;
        } else if (!too_long && strcmp(key, "actions") == 0) {
            bool arr_empty = false;
            if (p->has_actions) {
                return BBP_ERR_INVALID_JSON;
            }
            p->has_actions = true;
            p->action_count = 0U;
            if ((err = expect_arr_enter(cur, &arr_empty)) != BBP_OK) {
                return err;
            }
            if (!arr_empty) {
                for (;;) {
                    bool arr_done = false;
                    if (p->action_count >= BBP_UI_CARD_MAX_ACTIONS) {
                        return BBP_ERR_SCHEMA_MISMATCH;
                    }
                    if ((err = decode_ui_action(cur, &p->actions[p->action_count])) != BBP_OK) {
                        return err;
                    }
                    p->action_count += 1U;
                    if ((err = arr_step_next(cur, &arr_done)) != BBP_OK) {
                        return err;
                    }
                    if (arr_done) {
                        break;
                    }
                }
            }
        } else {
            if ((err = bbp_json_skip_value(cur)) != BBP_OK) {
                return err;
            }
        }
        if ((err = obj_step_next(cur, &done)) != BBP_OK) {
            return err;
        }
        if (done) {
            break;
        }
    }
    return (req_mask == 31U) ? BBP_OK : BBP_ERR_SCHEMA_MISMATCH;
}

static bbp_err_t decode_ui_state(bbp_json_cursor_t *cur, bbp_ui_state_t *p) {
    bool empty = false;
    uint32_t req_mask = 0U;
    bbp_err_t err = expect_obj_enter(cur, &empty);
    if (err != BBP_OK) {
        return err;
    }
    if (empty) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (;;) {
        char key[65];
        bool too_long = false;
        bool done = false;

        if ((err = read_key(cur, key, &too_long)) != BBP_OK) {
            return err;
        }
        if ((err = bbp_json_expect_char(cur, ':')) != BBP_OK) {
            return err;
        }
        if (!too_long && strcmp(key, "card_id") == 0) {
            if (p->has_card_id) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->card_id, sizeof(p->card_id), false)) != BBP_OK) {
                return err;
            }
            p->has_card_id = true;
        } else if (!too_long && strcmp(key, "widget_id") == 0) {
            if (p->has_widget_id) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->widget_id, sizeof(p->widget_id), false)) != BBP_OK) {
                return err;
            }
            p->has_widget_id = true;
        } else if (!too_long && strcmp(key, "state") == 0) {
            char sbuf[16];
            size_t slen = 0U;
            if ((req_mask & 1U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_string_exact(cur, sbuf, sizeof(sbuf), &slen)) != BBP_OK) {
                return (err == BBP_ERR_BUFFER_TOO_SMALL) ? BBP_ERR_SCHEMA_MISMATCH : err;
            }
            if ((err = ui_state_from_str(sbuf, slen, &p->state)) != BBP_OK) {
                return err;
            }
            req_mask |= 1U;
        } else if (!too_long && strcmp(key, "selected_action_id") == 0) {
            if (p->has_selected_action_id) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->selected_action_id, sizeof(p->selected_action_id), false)) != BBP_OK) {
                return err;
            }
            p->has_selected_action_id = true;
        } else {
            if ((err = bbp_json_skip_value(cur)) != BBP_OK) {
                return err;
            }
        }
        if ((err = obj_step_next(cur, &done)) != BBP_OK) {
            return err;
        }
        if (done) {
            break;
        }
    }
    return (req_mask == 1U) ? BBP_OK : BBP_ERR_SCHEMA_MISMATCH;
}

static bbp_err_t decode_approval_request(bbp_json_cursor_t *cur, bbp_approval_request_t *p) {
    bool empty = false;
    uint32_t req_mask = 0U;
    bbp_err_t err = expect_obj_enter(cur, &empty);
    if (err != BBP_OK) {
        return err;
    }
    if (empty) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (;;) {
        char key[65];
        bool too_long = false;
        bool done = false;

        if ((err = read_key(cur, key, &too_long)) != BBP_OK) {
            return err;
        }
        if ((err = bbp_json_expect_char(cur, ':')) != BBP_OK) {
            return err;
        }
        if (!too_long && strcmp(key, "approval_id") == 0) {
            if ((req_mask & (1U << 0)) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->approval_id, sizeof(p->approval_id), false)) != BBP_OK) {
                return err;
            }
            req_mask |= (1U << 0);
        } else if (!too_long && strcmp(key, "interaction_id") == 0) {
            if ((req_mask & (1U << 1)) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->interaction_id, sizeof(p->interaction_id), false)) != BBP_OK) {
                return err;
            }
            req_mask |= (1U << 1);
        } else if (!too_long && strcmp(key, "nonce_token") == 0) {
            if ((req_mask & (1U << 2)) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->nonce_token, sizeof(p->nonce_token), false)) != BBP_OK) {
                return err;
            }
            req_mask |= (1U << 2);
        } else if (!too_long && strcmp(key, "bot_id") == 0) {
            if ((req_mask & (1U << 3)) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->bot_id, sizeof(p->bot_id), false)) != BBP_OK) {
                return err;
            }
            req_mask |= (1U << 3);
        } else if (!too_long && strcmp(key, "action") == 0) {
            if ((req_mask & (1U << 4)) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->action, sizeof(p->action), false)) != BBP_OK) {
                return err;
            }
            req_mask |= (1U << 4);
        } else if (!too_long && strcmp(key, "title") == 0) {
            if ((req_mask & (1U << 5)) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->title, sizeof(p->title), false)) != BBP_OK) {
                return err;
            }
            req_mask |= (1U << 5);
        } else if (!too_long && strcmp(key, "summary") == 0) {
            if ((req_mask & (1U << 6)) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->summary, sizeof(p->summary), false)) != BBP_OK) {
                return err;
            }
            req_mask |= (1U << 6);
        } else if (!too_long && strcmp(key, "risk_level") == 0) {
            char rbuf[16];
            size_t rlen = 0U;
            if ((req_mask & (1U << 7)) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_string_exact(cur, rbuf, sizeof(rbuf), &rlen)) != BBP_OK) {
                return (err == BBP_ERR_BUFFER_TOO_SMALL) ? BBP_ERR_SCHEMA_MISMATCH : err;
            }
            if ((err = risk_level_from_str(rbuf, rlen, &p->risk_level)) != BBP_OK) {
                return err;
            }
            req_mask |= (1U << 7);
        } else if (!too_long && strcmp(key, "ttl_seconds") == 0) {
            uint64_t ttl = 0U;
            if ((req_mask & (1U << 8)) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_u64(cur, &ttl)) != BBP_OK) {
                return err;
            }
            if (ttl > UINT32_MAX) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
            p->ttl_seconds = (uint32_t)ttl;
            req_mask |= (1U << 8);
        } else if (!too_long && strcmp(key, "expires_at_ms") == 0) {
            if ((req_mask & (1U << 9)) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_u64(cur, &p->expires_at_ms)) != BBP_OK) {
                return err;
            }
            req_mask |= (1U << 9);
        } else if (!too_long && strcmp(key, "options") == 0) {
            bool arr_empty = false;
            if (p->has_options) {
                return BBP_ERR_INVALID_JSON;
            }
            p->has_options = true;
            p->option_count = 0U;
            if ((err = expect_arr_enter(cur, &arr_empty)) != BBP_OK) {
                return err;
            }
            if (arr_empty) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
            for (;;) {
                bool arr_done = false;
                if (p->option_count >= BBP_APPROVAL_MAX_OPTIONS) {
                    return BBP_ERR_SCHEMA_MISMATCH;
                }
                if ((err = read_str_field(cur,
                                          p->options[p->option_count],
                                          sizeof(p->options[p->option_count]),
                                          true)) != BBP_OK) {
                    return err;
                }
                p->option_count += 1U;
                if ((err = arr_step_next(cur, &arr_done)) != BBP_OK) {
                    return err;
                }
                if (arr_done) {
                    break;
                }
            }
        } else {
            if ((err = bbp_json_skip_value(cur)) != BBP_OK) {
                return err;
            }
        }
        if ((err = obj_step_next(cur, &done)) != BBP_OK) {
            return err;
        }
        if (done) {
            break;
        }
    }
    return (req_mask == ((1U << 10) - 1U)) ? BBP_OK : BBP_ERR_SCHEMA_MISMATCH;
}

static bbp_err_t decode_approval_decision(bbp_json_cursor_t *cur, bbp_approval_decision_t_msg *p) {
    bool empty = false;
    uint32_t req_mask = 0U;
    bbp_err_t err = expect_obj_enter(cur, &empty);
    if (err != BBP_OK) {
        return err;
    }
    if (empty) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (;;) {
        char key[65];
        bool too_long = false;
        bool done = false;

        if ((err = read_key(cur, key, &too_long)) != BBP_OK) {
            return err;
        }
        if ((err = bbp_json_expect_char(cur, ':')) != BBP_OK) {
            return err;
        }
        if (!too_long && strcmp(key, "approval_id") == 0) {
            if ((req_mask & (1U << 0)) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->approval_id, sizeof(p->approval_id), false)) != BBP_OK) {
                return err;
            }
            req_mask |= (1U << 0);
        } else if (!too_long && strcmp(key, "interaction_id") == 0) {
            if ((req_mask & (1U << 1)) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->interaction_id, sizeof(p->interaction_id), false)) != BBP_OK) {
                return err;
            }
            req_mask |= (1U << 1);
        } else if (!too_long && strcmp(key, "nonce_token") == 0) {
            if ((req_mask & (1U << 2)) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->nonce_token, sizeof(p->nonce_token), false)) != BBP_OK) {
                return err;
            }
            req_mask |= (1U << 2);
        } else if (!too_long && strcmp(key, "decision") == 0) {
            char dbuf[16];
            size_t dlen = 0U;
            if ((req_mask & (1U << 3)) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_string_exact(cur, dbuf, sizeof(dbuf), &dlen)) != BBP_OK) {
                return (err == BBP_ERR_BUFFER_TOO_SMALL) ? BBP_ERR_SCHEMA_MISMATCH : err;
            }
            if ((err = decision_from_str(dbuf, dlen, &p->decision)) != BBP_OK) {
                return err;
            }
            req_mask |= (1U << 3);
        } else if (!too_long && strcmp(key, "source") == 0) {
            char sbuf[24];
            size_t slen = 0U;
            if ((req_mask & (1U << 4)) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_string_exact(cur, sbuf, sizeof(sbuf), &slen)) != BBP_OK) {
                return (err == BBP_ERR_BUFFER_TOO_SMALL) ? BBP_ERR_SCHEMA_MISMATCH : err;
            }
            if ((err = source_from_str(sbuf, slen, &p->source)) != BBP_OK) {
                return err;
            }
            req_mask |= (1U << 4);
        } else if (!too_long && strcmp(key, "decided_at_ms") == 0) {
            if ((req_mask & (1U << 5)) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_u64(cur, &p->decided_at_ms)) != BBP_OK) {
                return err;
            }
            req_mask |= (1U << 5);
        } else {
            if ((err = bbp_json_skip_value(cur)) != BBP_OK) {
                return err;
            }
        }
        if ((err = obj_step_next(cur, &done)) != BBP_OK) {
            return err;
        }
        if (done) {
            break;
        }
    }
    return (req_mask == ((1U << 6) - 1U)) ? BBP_OK : BBP_ERR_SCHEMA_MISMATCH;
}

static bbp_err_t decode_device_invoke(bbp_json_cursor_t *cur, bbp_device_invoke_t *p) {
    bool empty = false;
    uint32_t req_mask = 0U;
    bbp_err_t err = expect_obj_enter(cur, &empty);
    if (err != BBP_OK) {
        return err;
    }
    if (empty) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (;;) {
        char key[65];
        bool too_long = false;
        bool done = false;

        if ((err = read_key(cur, key, &too_long)) != BBP_OK) {
            return err;
        }
        if ((err = bbp_json_expect_char(cur, ':')) != BBP_OK) {
            return err;
        }
        if (!too_long && strcmp(key, "invoke_id") == 0) {
            if ((req_mask & 1U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->invoke_id, sizeof(p->invoke_id), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 1U;
        } else if (!too_long && strcmp(key, "command") == 0) {
            if ((req_mask & 2U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->command, sizeof(p->command), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 2U;
        } else if (!too_long && strcmp(key, "params") == 0) {
            if ((req_mask & 4U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_raw_object(cur, p->params_json, sizeof(p->params_json), NULL)) != BBP_OK) {
                return err;
            }
            req_mask |= 4U;
        } else if (!too_long && strcmp(key, "timeout_ms") == 0) {
            uint64_t tmo = 0U;
            if ((req_mask & 8U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_u64(cur, &tmo)) != BBP_OK) {
                return err;
            }
            if (tmo > UINT32_MAX) {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
            p->timeout_ms = (uint32_t)tmo;
            req_mask |= 8U;
        } else {
            if ((err = bbp_json_skip_value(cur)) != BBP_OK) {
                return err;
            }
        }
        if ((err = obj_step_next(cur, &done)) != BBP_OK) {
            return err;
        }
        if (done) {
            break;
        }
    }
    return (req_mask == 15U) ? BBP_OK : BBP_ERR_SCHEMA_MISMATCH;
}

static bbp_err_t decode_device_result(bbp_json_cursor_t *cur, bbp_device_result_t *p) {
    bool empty = false;
    uint32_t req_mask = 0U;
    bbp_err_t err = expect_obj_enter(cur, &empty);
    if (err != BBP_OK) {
        return err;
    }
    if (empty) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    for (;;) {
        char key[65];
        bool too_long = false;
        bool done = false;

        if ((err = read_key(cur, key, &too_long)) != BBP_OK) {
            return err;
        }
        if ((err = bbp_json_expect_char(cur, ':')) != BBP_OK) {
            return err;
        }
        if (!too_long && strcmp(key, "invoke_id") == 0) {
            if ((req_mask & 1U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(cur, p->invoke_id, sizeof(p->invoke_id), false)) != BBP_OK) {
                return err;
            }
            req_mask |= 1U;
        } else if (!too_long && strcmp(key, "ok") == 0) {
            if ((req_mask & 2U) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_bool(cur, &p->ok)) != BBP_OK) {
                return err;
            }
            req_mask |= 2U;
        } else if (!too_long && strcmp(key, "payload") == 0) {
            if (p->has_payload) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_raw_object(cur, p->payload_json, sizeof(p->payload_json), NULL)) != BBP_OK) {
                return err;
            }
            p->has_payload = true;
        } else if (!too_long && strcmp(key, "error") == 0) {
            if (p->has_error) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = decode_error_obj(cur, &p->error)) != BBP_OK) {
                return err;
            }
            p->has_error = true;
        } else {
            if ((err = bbp_json_skip_value(cur)) != BBP_OK) {
                return err;
            }
        }
        if ((err = obj_step_next(cur, &done)) != BBP_OK) {
            return err;
        }
        if (done) {
            break;
        }
    }
    return (req_mask == 3U) ? BBP_OK : BBP_ERR_SCHEMA_MISMATCH;
}

bbp_err_t bbp_envelope_decode(const char *json_buf, size_t json_len, bbp_envelope_t *out_env) {
    bbp_json_cursor_t cur;
    bool empty = false;
    uint32_t top_mask = 0U;
    size_t payload_start = 0U;
    size_t payload_end = 0U;
    bbp_err_t err = BBP_OK;

    if (json_buf == NULL || json_len == 0U || out_env == NULL) {
        return BBP_ERR_INVALID_ARG;
    }

    memset(out_env, 0, sizeof(*out_env));
    if ((err = bbp_json_cursor_init(&cur, json_buf, json_len)) != BBP_OK) {
        return err;
    }

    bbp_json_skip_ws(&cur);
    if (cur.pos >= cur.len || cur.src[cur.pos] != '{') {
        return BBP_ERR_INVALID_JSON;
    }
    if ((err = expect_obj_enter(&cur, &empty)) != BBP_OK) {
        return err;
    }
    if (empty) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }

    /* 第一遍扫描顶层 6 键，并记录 payload 对象字节切片以支持任意键顺序 */
    for (;;) {
        char key[65];
        bool too_long = false;
        bool done = false;

        if ((err = read_key(&cur, key, &too_long)) != BBP_OK) {
            return err;
        }
        if ((err = bbp_json_expect_char(&cur, ':')) != BBP_OK) {
            return err;
        }
        if (!too_long && strcmp(key, "version") == 0) {
            if ((top_mask & (1U << 0)) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(&cur, out_env->version, sizeof(out_env->version), false)) != BBP_OK) {
                return err;
            }
            top_mask |= (1U << 0);
        } else if (!too_long && strcmp(key, "type") == 0) {
            char tbuf[32];
            size_t tlen = 0U;
            if ((top_mask & (1U << 1)) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_string_exact(&cur, tbuf, sizeof(tbuf), &tlen)) != BBP_OK) {
                return (err == BBP_ERR_BUFFER_TOO_SMALL) ? BBP_ERR_SCHEMA_MISMATCH : err;
            }
            if ((err = bbp_msg_type_from_str(tbuf, tlen, &out_env->type)) != BBP_OK) {
                return err;
            }
            top_mask |= (1U << 1);
        } else if (!too_long && strcmp(key, "id") == 0) {
            if ((top_mask & (1U << 2)) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = read_str_field(&cur, out_env->id, sizeof(out_env->id), false)) != BBP_OK) {
                return err;
            }
            top_mask |= (1U << 2);
        } else if (!too_long && strcmp(key, "ts") == 0) {
            if ((top_mask & (1U << 3)) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_u64(&cur, &out_env->ts)) != BBP_OK) {
                return err;
            }
            top_mask |= (1U << 3);
        } else if (!too_long && strcmp(key, "seq") == 0) {
            if ((top_mask & (1U << 4)) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            if ((err = bbp_json_read_u64(&cur, &out_env->seq)) != BBP_OK) {
                return err;
            }
            top_mask |= (1U << 4);
        } else if (!too_long && strcmp(key, "payload") == 0) {
            if ((top_mask & (1U << 5)) != 0U) {
                return BBP_ERR_INVALID_JSON;
            }
            bbp_json_skip_ws(&cur);
            if (cur.pos >= cur.len || cur.src[cur.pos] != '{') {
                return BBP_ERR_SCHEMA_MISMATCH;
            }
            payload_start = cur.pos;
            if ((err = bbp_json_skip_value(&cur)) != BBP_OK) {
                return err;
            }
            payload_end = cur.pos;
            top_mask |= (1U << 5);
        } else {
            if ((err = bbp_json_skip_value(&cur)) != BBP_OK) {
                return err;
            }
        }
        if ((err = obj_step_next(&cur, &done)) != BBP_OK) {
            return err;
        }
        if (done) {
            break;
        }
    }

    if ((err = bbp_json_expect_eof(&cur)) != BBP_OK) {
        return err;
    }
    if (top_mask != ((1U << 6) - 1U)) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }
    if (strcmp(out_env->version, BBP_PROTOCOL_VERSION) != 0) {
        return BBP_ERR_SCHEMA_MISMATCH;
    }

    /* 第二遍精确解析 payload 子对象（以 depth=1 起步维持与顶层一致的深度上限） */
    if ((err = bbp_json_cursor_init(&cur, json_buf + payload_start, payload_end - payload_start)) != BBP_OK) {
        return err;
    }
    cur.depth = 1U;

    switch (out_env->type) {
    case BBP_MSG_DEVICE_MANIFEST:
        err = decode_device_manifest(&cur, &out_env->payload.device_manifest);
        break;
    case BBP_MSG_TURN_START:
        err = decode_turn_start(&cur, &out_env->payload.turn_start);
        break;
    case BBP_MSG_TURN_AUDIO:
        err = decode_turn_audio(&cur, &out_env->payload.turn_audio);
        break;
    case BBP_MSG_TURN_TEXT:
        err = decode_turn_text(&cur, &out_env->payload.turn_text);
        break;
    case BBP_MSG_TURN_END:
        err = decode_turn_end(&cur, &out_env->payload.turn_end);
        break;
    case BBP_MSG_TURN_CANCEL:
        err = decode_turn_cancel(&cur, &out_env->payload.turn_cancel);
        break;
    case BBP_MSG_TURN_ACK:
        err = decode_turn_ack(&cur, &out_env->payload.turn_ack);
        break;
    case BBP_MSG_TURN_DELTA:
        err = decode_turn_delta(&cur, &out_env->payload.turn_delta);
        break;
    case BBP_MSG_TURN_DONE:
        err = decode_turn_done(&cur, &out_env->payload.turn_done);
        break;
    case BBP_MSG_BOT_SWITCH:
        err = decode_bot_switch(&cur, &out_env->payload.bot_switch);
        break;
    case BBP_MSG_UI_CARD:
        err = decode_ui_card(&cur, &out_env->payload.ui_card);
        break;
    case BBP_MSG_UI_STATE:
        err = decode_ui_state(&cur, &out_env->payload.ui_state);
        break;
    case BBP_MSG_APPROVAL_REQUEST:
        err = decode_approval_request(&cur, &out_env->payload.approval_request);
        break;
    case BBP_MSG_APPROVAL_DECISION:
        err = decode_approval_decision(&cur, &out_env->payload.approval_decision);
        break;
    case BBP_MSG_DEVICE_INVOKE:
        err = decode_device_invoke(&cur, &out_env->payload.device_invoke);
        break;
    case BBP_MSG_DEVICE_RESULT:
        err = decode_device_result(&cur, &out_env->payload.device_result);
        break;
    default:
        err = BBP_ERR_SCHEMA_MISMATCH;
        break;
    }

    if (err != BBP_OK) {
        return err;
    }
    if ((err = bbp_json_expect_eof(&cur)) != BBP_OK) {
        return err;
    }
    return bbp_envelope_validate(out_env);
}
