#include "bbp_lite/bbp_types.h"

#include <string.h>

const char *bbp_err_str(bbp_err_t err) {
    switch (err) {
    case BBP_OK:
        return "成功";
    case BBP_ERR_INVALID_ARG:
        return "无效参数或空指针";
    case BBP_ERR_BUFFER_TOO_SMALL:
        return "缓冲区容量不足";
    case BBP_ERR_INVALID_JSON:
        return "非法或截断 JSON";
    case BBP_ERR_SCHEMA_MISMATCH:
        return "协议契约字段或范围校验失败";
    case BBP_ERR_UTF8_TOO_LONG:
        return "字符串超出 UTF-8 字节预算";
    case BBP_ERR_INVALID_MAGIC:
        return "音频帧头魔数错误";
    case BBP_ERR_INVALID_FRAME:
        return "音频帧头或长度字段非法";
    case BBP_ERR_QUEUE_FULL:
        return "离线队列已满并拒绝覆盖";
    case BBP_ERR_QUEUE_EMPTY:
        return "离线队列为空";
    case BBP_ERR_NOT_IN_FLIGHT:
        return "队头未处于待确认态";
    case BBP_ERR_ALREADY_IN_FLIGHT:
        return "已有未确认队头挂起";
    case BBP_ERR_INTERNAL:
        return "内部逻辑错误";
    default:
        return "未知错误码";
    }
}

bool bbp_terminal_state_is_valid(bbp_terminal_state_t state) {
    return (int)state >= (int)BBP_STATE_IDLE && (int)state <= (int)BBP_STATE_OFFLINE;
}

const char *bbp_terminal_state_to_str(bbp_terminal_state_t state) {
    switch (state) {
    case BBP_STATE_IDLE:
        return "idle";
    case BBP_STATE_LISTENING:
        return "listening";
    case BBP_STATE_THINKING:
        return "thinking";
    case BBP_STATE_RESPONDING:
        return "responding";
    case BBP_STATE_SPEAKING:
        return "speaking";
    case BBP_STATE_WAITING_APPROVAL:
        return "waiting_approval";
    case BBP_STATE_ERROR:
        return "error";
    case BBP_STATE_OFFLINE:
        return "offline";
    default:
        return "unknown";
    }
}

bbp_err_t bbp_terminal_state_from_str(const char *str, size_t len, bbp_terminal_state_t *out_state) {
    if (str == NULL || out_state == NULL) {
        return BBP_ERR_INVALID_ARG;
    }
    if (len == 4U && memcmp(str, "idle", 4U) == 0) {
        *out_state = BBP_STATE_IDLE;
        return BBP_OK;
    }
    if (len == 9U && memcmp(str, "listening", 9U) == 0) {
        *out_state = BBP_STATE_LISTENING;
        return BBP_OK;
    }
    if (len == 8U && memcmp(str, "thinking", 8U) == 0) {
        *out_state = BBP_STATE_THINKING;
        return BBP_OK;
    }
    if (len == 10U && memcmp(str, "responding", 10U) == 0) {
        *out_state = BBP_STATE_RESPONDING;
        return BBP_OK;
    }
    if (len == 8U && memcmp(str, "speaking", 8U) == 0) {
        *out_state = BBP_STATE_SPEAKING;
        return BBP_OK;
    }
    if (len == 16U && memcmp(str, "waiting_approval", 16U) == 0) {
        *out_state = BBP_STATE_WAITING_APPROVAL;
        return BBP_OK;
    }
    if (len == 5U && memcmp(str, "error", 5U) == 0) {
        *out_state = BBP_STATE_ERROR;
        return BBP_OK;
    }
    if (len == 7U && memcmp(str, "offline", 7U) == 0) {
        *out_state = BBP_STATE_OFFLINE;
        return BBP_OK;
    }
    return BBP_ERR_SCHEMA_MISMATCH;
}

bbp_err_t bbp_utf8_validate(const char *str, size_t byte_len, size_t *out_codepoints) {
    size_t i = 0U;
    size_t cps = 0U;

    if (str == NULL) {
        return BBP_ERR_INVALID_ARG;
    }

    while (i < byte_len) {
        uint8_t b0 = (uint8_t)str[i];
        if (b0 <= 0x7FU) {
            i += 1U;
            cps += 1U;
        } else if (b0 >= 0xC2U && b0 <= 0xDFU) {
            if (i + 1U >= byte_len) {
                return BBP_ERR_INVALID_JSON;
            }
            uint8_t b1 = (uint8_t)str[i + 1U];
            if (b1 < 0x80U || b1 > 0xBFU) {
                return BBP_ERR_INVALID_JSON;
            }
            i += 2U;
            cps += 1U;
        } else if (b0 >= 0xE0U && b0 <= 0xEFU) {
            if (i + 2U >= byte_len) {
                return BBP_ERR_INVALID_JSON;
            }
            uint8_t b1 = (uint8_t)str[i + 1U];
            uint8_t b2 = (uint8_t)str[i + 2U];
            if (b2 < 0x80U || b2 > 0xBFU) {
                return BBP_ERR_INVALID_JSON;
            }
            if (b0 == 0xE0U) {
                if (b1 < 0xA0U || b1 > 0xBFU) {
                    return BBP_ERR_INVALID_JSON;
                }
            } else if (b0 == 0xEDU) {
                /* 拒绝 UTF-16 代理码点区间 U+D800..U+DFFF */
                if (b1 < 0x80U || b1 > 0x9FU) {
                    return BBP_ERR_INVALID_JSON;
                }
            } else {
                if (b1 < 0x80U || b1 > 0xBFU) {
                    return BBP_ERR_INVALID_JSON;
                }
            }
            i += 3U;
            cps += 1U;
        } else if (b0 >= 0xF0U && b0 <= 0xF4U) {
            if (i + 3U >= byte_len) {
                return BBP_ERR_INVALID_JSON;
            }
            uint8_t b1 = (uint8_t)str[i + 1U];
            uint8_t b2 = (uint8_t)str[i + 2U];
            uint8_t b3 = (uint8_t)str[i + 3U];
            if (b2 < 0x80U || b2 > 0xBFU || b3 < 0x80U || b3 > 0xBFU) {
                return BBP_ERR_INVALID_JSON;
            }
            if (b0 == 0xF0U) {
                if (b1 < 0x90U || b1 > 0xBFU) {
                    return BBP_ERR_INVALID_JSON;
                }
            } else if (b0 == 0xF4U) {
                if (b1 < 0x80U || b1 > 0x8FU) {
                    return BBP_ERR_INVALID_JSON;
                }
            } else {
                if (b1 < 0x80U || b1 > 0xBFU) {
                    return BBP_ERR_INVALID_JSON;
                }
            }
            i += 4U;
            cps += 1U;
        } else {
            return BBP_ERR_INVALID_JSON;
        }
    }

    if (out_codepoints != NULL) {
        *out_codepoints = cps;
    }
    return BBP_OK;
}
